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

from aaestro.authoring import Author
from aaestro.catalog import Catalog
from aaestro.core.errors import AaestroError, ErrorCode
from aaestro.core.topology import GraphTopology
from aaestro.runtime.deployments import DeploymentRecord, InMemoryDeploymentStore
from tests.fixtures.waiting import until
from tests.unit.runtime.test_deployments import (  # noqa: F401 — pytest fixture
    docker,
    healthy,
    manager,
    workspace,
)

HANG_GUARD_S = 30  # 정상 경로는 기다리지 않는다 — 잠금이 없을 때 걸리지 않게 하는 상한일 뿐이다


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
