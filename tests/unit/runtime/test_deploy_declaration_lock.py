"""선언 저장과 배포가 같은 잠금으로 직렬화된다 — 검증한 선언이 마운트되는 선언이다 (#849).

저장이 확인 (`in_use`) 을 지나 쓰기 전에 멈춘 동안 배포가 선언을 읽으면, 배포는 옛 선언을 검증하고
저장은 그 뒤에 새 선언을 쓴다. 잠금이 있으면 둘 중 하나로만 끝난다: 저장이 먼저면 배포가 저장 뒤의
선언으로 검증하고, 배포가 먼저면 저장이 `in_use` 로 거절된다.
"""

from __future__ import annotations

import asyncio
import threading
from pathlib import Path
from typing import Any

import pytest
from structlog.testing import capture_logs

from aaestro.authoring import Author
from aaestro.catalog import Catalog
from aaestro.core.errors import AaestroError, ErrorCode
from aaestro.core.topology import GraphTopology
from aaestro.materials import InMemoryMaterialStore, Materials
from aaestro.runtime.deployments import (
    DECLARATION_LOCK_POLL_S,
    DECLARATION_LOCK_WARN_S,
    DeploymentRecord,
    InMemoryDeploymentStore,
)
from aaestro.runtime.images import BuildRecord
from aaestro.runtime.spec import DEFAULT_BASE_IMAGE
from tests.fixtures.waiting import until
from tests.unit.runtime.test_deployments import (  # noqa: F401 — pytest fixture
    built,
    docker,
    healthy,
    image_of,
    manager,
    workspace,
)

HANG_GUARD_S = 30  # 정상 경로는 기다리지 않는다 — 잠금이 없을 때 걸리지 않게 하는 상한일 뿐이다
CUT_IN_WAIT_S = 0.2  # 재료 요청이 끼어들 틈 — 잠금이 있으면 이만큼 기다린 뒤 배포가 이어진다
DOCKERFILE = "FROM aaestro/agent-base:0.1.0\n"


def bumped(root: Path, version: str) -> GraphTopology:
    topology = Catalog.under(root).graph("two")
    return topology.model_copy(
        update={"metadata": topology.metadata.model_copy(update={"version": version})}
    )


async def test_a_deploy_during_a_save_validates_the_saved_declaration(
    manager,  # noqa: F811
    workspace,  # noqa: F811
    monkeypatch,
):
    """저장이 쓰기 전에 멈춘 동안 온 배포는 잠금에서 기다리고, 저장 뒤의 선언을 읽는다."""
    in_write, release = threading.Event(), threading.Event()
    real_write = Author._write

    def paused_write(path: Path, model: Any) -> Path:
        in_write.set()
        release.wait(HANG_GUARD_S)
        return real_write(path, model)

    monkeypatch.setattr(Author, "_write", staticmethod(paused_write))
    refused: list[bool] = []
    real_try = Author.declarations_locked

    def observed_try(self: Author) -> Any:
        held = real_try(self)
        refused.append(True)  # 배포가 잠금을 물었다
        return held

    monkeypatch.setattr(Author, "declarations_locked", observed_try)
    saving = threading.Thread(
        target=Author(catalog=Catalog.under(workspace)).save_graph,
        args=("two", bumped(workspace, "1.1.0")),
    )
    saving.start()
    try:
        assert in_write.wait(HANG_GUARD_S)
        deploying = asyncio.create_task(manager.deploy("two"))
        # 잠금이 없으면 배포가 먼저 끝난다 — 어느 쪽이든 판정은 아래 단언이 한다
        await until(lambda: deploying.done() or len(refused) >= 2)
    finally:
        release.set()
        saving.join(HANG_GUARD_S)

    record = await deploying
    try:
        assert Catalog.under(workspace).graph("two").metadata.version == "1.1.0"
        assert record.version == "1.1.0"  # 검증한 선언 == 디스크의 선언
    finally:
        await manager.launcher.stop_all()


class ProbingStore(InMemoryDeploymentStore):
    """기록을 만드는 순간 다른 스레드가 선언 잠금을 잡을 수 있는지 본다."""

    def __init__(self, author: Author) -> None:
        super().__init__()
        self.author = author
        self.free_at_create: list[bool] = []

    def create(self, record: DeploymentRecord) -> bool:
        def probe() -> None:
            with self.author.declarations_locked() as held:
                self.free_at_create.append(held)

        thread = threading.Thread(target=probe)
        thread.start()
        thread.join(HANG_GUARD_S)
        return super().create(record)


async def test_a_save_after_the_deploy_read_the_declaration_is_refused(manager, workspace):  # noqa: F811
    """배포는 선언을 읽고 기록이 생길 때까지 잠금을 쥔다 — 그 뒤의 저장은 배포 중 거절이다."""
    store = ProbingStore(manager.author)
    manager.store = store

    record = await manager.deploy("two")
    try:
        # 다른 스레드의 저장은 기록이 생기기 전에 끼어들 수 없다
        assert store.free_at_create == [False]
        with pytest.raises(AaestroError) as excinfo:
            Author(catalog=Catalog.under(workspace), in_use=manager.in_use).save_graph(
                "two", bumped(workspace, "1.1.0")
            )
        assert excinfo.value.code == ErrorCode.VAL_002
        assert Catalog.under(workspace).graph("two").metadata.version == record.version
    finally:
        await manager.launcher.stop_all()


class CuttingImages:
    """배포가 재료를 처음 물을 때 (`_check_images`) 다른 스레드의 재료 요청을 끼워 넣는다 (#849).

    `needs_build` 는 재료 저장소를 그대로 읽는다 — 기록 뒤 `_provision` 이 다시 물을 때
    끼어든 요청이 보인다. 잠금이 있으면 요청은 배포의 기록까지 막혔다가 배포 중으로 거절된다.
    """

    def __init__(self, materials: InMemoryMaterialStore, cut_in: Any) -> None:
        self.materials = materials
        self.cut_in = cut_in
        self.outcome: list[object] = []
        self.thread: threading.Thread | None = None

    def needs_build(self, agent: str, version: str) -> bool:
        if agent == "alpha" and self.thread is None:
            done = threading.Event()

            def run() -> None:
                try:
                    self.outcome.append(self.cut_in())
                except AaestroError as err:
                    self.outcome.append(err.code)
                done.set()

            self.thread = threading.Thread(target=run)
            self.thread.start()
            done.wait(CUT_IN_WAIT_S)
        found = self.materials.get(agent, version)
        return bool(found and found.files)

    def record_of(self, agent: str, version: str) -> BuildRecord | None:
        return built(agent) if agent == "alpha" else None


async def deploy_with_cut_in(manager, materials, cut_in):  # noqa: F811
    images = CuttingImages(materials, cut_in)
    manager.images = images
    record = await manager.deploy("two")
    assert images.thread is not None
    images.thread.join(HANG_GUARD_S)
    return record, images.outcome


async def test_a_materials_delete_cannot_cut_between_the_image_check_and_the_record(
    manager,  # noqa: F811
    workspace,  # noqa: F811
    docker,  # noqa: F811
):
    """(a) 검사가 본 재료를 삭제가 지우면 커스텀 에이전트가 base 이미지로 뜬다 — 삭제는 거절된다."""
    materials = InMemoryMaterialStore()
    materials.put(Materials(agent="alpha", version="0.1.0", files={"Dockerfile": DOCKERFILE}))
    author = Author(catalog=Catalog.under(workspace), materials=materials, in_use=manager.in_use)

    _, outcome = await deploy_with_cut_in(
        manager, materials, lambda: author.delete_materials("alpha")
    )
    try:
        assert image_of(docker, "alpha") == "aaestro/agent-alpha:0.1.0", "검사와 다른 이미지로 떴다"
        assert outcome == [ErrorCode.VAL_002]
        kept = materials.get("alpha", "0.1.0")
        assert kept is not None and kept.files, "거절된 삭제가 재료를 지웠다"
    finally:
        await manager.launcher.stop_all()


async def test_a_first_materials_save_cannot_cut_between_the_image_check_and_the_record(
    manager,  # noqa: F811
    workspace,  # noqa: F811
    docker,  # noqa: F811
):
    """(b) 검사가 재료 없음을 본 뒤 첫 저장이 끼면 굽지 않은 태그로 뜬다 — 저장은 거절된다."""
    materials = InMemoryMaterialStore()
    author = Author(catalog=Catalog.under(workspace), materials=materials, in_use=manager.in_use)

    _, outcome = await deploy_with_cut_in(
        manager, materials, lambda: author.save_materials("alpha", {"Dockerfile": DOCKERFILE})
    )
    try:
        assert image_of(docker, "alpha") == DEFAULT_BASE_IMAGE, (
            "굽지 않은 태그로 떴다 (RT_012 우회)"
        )
        assert outcome == [ErrorCode.VAL_002]
        assert materials.get("alpha", "0.1.0") is None
    finally:
        await manager.launcher.stop_all()


async def test_a_long_wait_for_the_declaration_lock_warns_once(manager):  # noqa: F811
    """다른 쪽이 잠금을 오래 쥐면 배포는 실패하지 않고 기다리되, WARN 을 한 번만 남긴다."""
    threshold = round(DECLARATION_LOCK_WARN_S / DECLARATION_LOCK_POLL_S)
    holder = manager.author.declarations_locked()
    assert holder.__enter__()
    polls = 0

    async def counting_sleep(delay: float) -> None:
        nonlocal polls
        if delay == DECLARATION_LOCK_POLL_S:
            polls += 1
            if polls == threshold * 3:  # 임계를 넘겨 한참 기다린 뒤에 놓는다
                holder.__exit__(None, None, None)
        await asyncio.sleep(0)

    manager.sleep = counting_sleep
    with capture_logs() as logs:
        record = await asyncio.wait_for(manager.deploy("two"), HANG_GUARD_S)
    try:
        warned = [e for e in logs if e["event"] == "deploy waiting for the declaration store lock"]
        assert len(warned) == 1
        assert warned[0]["log_level"] == "warning"
        assert warned[0]["graph"] == "two"
        assert warned[0]["waited_ms"] == round(DECLARATION_LOCK_WARN_S * 1000)
        assert record.graph == "two"
    finally:
        await manager.launcher.stop_all()
