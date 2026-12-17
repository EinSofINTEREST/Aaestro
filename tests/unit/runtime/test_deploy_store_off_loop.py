"""배포 기록 저장소는 이벤트 루프 밖에서 부른다 (#825).

SQLite 저장소는 잠금을 기다리며 수 초까지 설 수 있다 — 루프에서 부르면 그동안 health · 다른 요청이
모두 선다. 여기서는 루프 스레드에서 불리면 터지는 저장소로 각 경로를 돌리고,
호출이 await 로 쪼개지며 생긴 경합 · 취소 창을 막았는지 본다.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from aaestro.authoring import Author
from aaestro.catalog import Catalog
from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.runtime.deployments import (
    DeploymentManager,
    DeploymentRecord,
    DeploymentStatus,
    InMemoryDeploymentStore,
)
from aaestro.runtime.docker.engine import DockerEngine
from aaestro.runtime.launcher import AgentLauncher
from aaestro.runtime.secret_source import EnvSecretSource
from tests.fixtures.waiting import spin, until
from tests.unit.runtime.test_deployments import (  # noqa: F401 — pytest fixture
    NoSleep,
    Tick,
    TrackingDocker,
    docker,
    healthy,
    running,
    workspace,
)

HANG_GUARD_S = 30  # 정상 경로는 기다리지 않는다 — 막힌 스레드가 테스트를 붙잡지 않게 하는 상한
GUARDED = ("create", "get", "list", "upsert", "drop_names")
"""배포 기록을 읽고 쓰는 메서드 — 이름 표는 `LoopTracedNames` 가 본다."""


class LoopGuardedStore(InMemoryDeploymentStore):
    """기록 메서드가 이벤트 루프 스레드에서 불리면 터진다 — 어느 경로가 루프를 세우는지 드러낸다."""

    def __init__(self) -> None:
        super().__init__()
        self.loop_thread: int | None = None
        self.on_loop: list[str] = []

    def _check(self, method: str) -> None:
        if threading.get_ident() == self.loop_thread:
            self.on_loop.append(method)
            raise AssertionError(f"deployment store {method} called on the event loop thread")

    def create(self, record: DeploymentRecord) -> bool:
        self._check("create")
        return super().create(record)

    def get(self, deployment_id: str) -> DeploymentRecord | None:
        self._check("get")
        return super().get(deployment_id)

    def list(self) -> list[DeploymentRecord]:
        self._check("list")
        return super().list()

    def upsert(self, record: DeploymentRecord) -> None:
        self._check("upsert")
        super().upsert(record)

    def drop_names(self, deployment_id: str) -> None:
        self._check("drop_names")
        super().drop_names(deployment_id)


def manager_on(root: Path, client: TrackingDocker, store) -> DeploymentManager:
    catalog = Catalog.under(root)
    return DeploymentManager(
        catalog=catalog,
        author=Author(catalog=catalog),
        launcher=AgentLauncher(
            engine=DockerEngine(client=client), health_interval_s=10.0, health_sleep=Tick()
        ),
        store=store,
        secrets=EnvSecretSource({"ANTHROPIC_API_KEY": "k"}),
        ready_timeout_s=5.0,
        ready_poll_s=0.0,
        sleep=NoSleep(),
    )


@pytest.fixture
def guarded() -> LoopGuardedStore:
    store = LoopGuardedStore()
    store.loop_thread = threading.get_ident()  # pytest-asyncio 는 테스트 스레드에서 루프를 돌린다
    return store


@pytest.fixture
def manager(workspace, docker, healthy, guarded):  # noqa: F811
    return manager_on(workspace, docker, guarded)


# --- 경로마다 루프 밖 -----------------------------------------------------------


def test_the_guard_trips_on_the_loop_thread(guarded):
    """대역 자체의 확인 — 루프 스레드에서 부르면 터진다 (아래 테스트가 헛돌지 않게)."""
    with pytest.raises(AssertionError):
        guarded.list()


async def test_deploy_records_creation_and_ready_off_the_loop(manager, guarded):
    record = await manager.deploy("two")

    assert record.status == DeploymentStatus.READY
    assert guarded.on_loop == []
    await manager.launcher.stop_all()


async def test_a_failed_deploy_records_failed_off_the_loop(manager, guarded, monkeypatch):
    async def refused(self, manifest, **kwargs):
        raise AaestroError(category=ErrorCategory.RUNTIME, code=ErrorCode.RT_001, message="no")

    monkeypatch.setattr(AgentLauncher, "start", refused)

    with pytest.raises(AaestroError):
        await manager.deploy("two")

    (record,) = await manager.fetch_all()
    assert record.status == DeploymentStatus.FAILED
    assert guarded.on_loop == []


async def test_teardown_records_stopped_off_the_loop(manager, guarded):
    record = await manager.deploy("two")

    stopped = await manager.teardown(record.deployment_id)
    again = await manager.teardown(record.deployment_id)  # 종결된 배포의 이름 표 정리

    assert stopped.status == again.status == DeploymentStatus.STOPPED
    assert guarded.on_loop == []


async def test_fetch_and_fetch_all_read_off_the_loop(manager, guarded):
    record = await manager.deploy("two")

    assert (await manager.fetch(record.deployment_id)).deployment_id == record.deployment_id
    assert [r.deployment_id for r in await manager.fetch_all()] == [record.deployment_id]
    with pytest.raises(AaestroError) as excinfo:
        await manager.fetch("dep-missing")
    assert excinfo.value.code == ErrorCode.NF_001
    assert guarded.on_loop == []
    await manager.launcher.stop_all()


async def test_reattach_reads_and_writes_off_the_loop(workspace, docker, healthy, guarded):  # noqa: F811
    """재시작 뒤 재부착 — 목록 읽기 · READY 갱신 · LOST 쓰기 모두 루프 밖이다."""
    first = manager_on(workspace, docker, guarded)
    kept = await first.deploy("two")
    lost = await first.deploy("two")
    docker.remove(lost.agents[0].container_id)  # 누가 밖에서 지웠다 — 그 배포는 LOST 로 적힌다

    second = manager_on(workspace, docker, guarded)
    touched = {r.deployment_id: r.status for r in await second.reattach()}

    assert touched == {
        kept.deployment_id: DeploymentStatus.READY,
        lost.deployment_id: DeploymentStatus.LOST,
    }
    assert guarded.on_loop == []
    await second.launcher.stop_all()


# --- 경합 · 취소 창 -------------------------------------------------------------


class HeldCreateStore(InMemoryDeploymentStore):
    """`create` 가 풀릴 때까지 스레드에서 선다 — 생성을 기다리는 동안 요청이 끊기는 창."""

    def __init__(self) -> None:
        super().__init__()
        self.entered, self.release = threading.Event(), threading.Event()

    def create(self, record: DeploymentRecord) -> bool:
        self.entered.set()
        self.release.wait(HANG_GUARD_S)
        return super().create(record)


async def test_a_deploy_canceled_while_its_record_is_created_leaves_no_starting(
    workspace,  # noqa: F811
    docker,  # noqa: F811
    healthy,  # noqa: F811
):
    """생성을 기다리다 끊기면 스레드의 생성은 끝까지 간다 — 그 STARTING 을 FAILED 로 닫는다.

    닫지 않으면 기동하지 않은 배포가 STARTING 으로 남아 선언을 붙잡는다 (`in_use`)."""
    store = HeldCreateStore()
    manager = manager_on(workspace, docker, store)
    deploying = asyncio.create_task(manager.deploy("two"))
    await until(store.entered.is_set)

    deploying.cancel()
    await spin(5)
    assert not deploying.done(), "생성이 끝나기 전에 취소가 올라왔다"
    store.release.set()
    with pytest.raises(asyncio.CancelledError):
        await deploying

    (record,) = store.list()
    assert record.status == DeploymentStatus.FAILED
    assert not manager.in_use("graph", "two")
    assert docker.created == []


async def test_a_refresh_does_not_overwrite_a_record_written_while_it_waited(
    workspace,  # noqa: F811
    docker,  # noqa: F811
    healthy,  # noqa: F811
    monkeypatch,
):
    """조회가 읽고 쓰는 사이에 해체가 STOPPED 를 적으면 그것이 이긴다 — 옛 READY 로 덮지 않는다."""
    store = InMemoryDeploymentStore()
    manager = manager_on(workspace, docker, store)
    record = await manager.deploy("two")
    real = manager._refreshed  # noqa: SLF001

    def racing(seen: DeploymentRecord) -> DeploymentRecord | None:
        # 읽은 뒤 · 쓰기 전 — 같은 순간에 해체가 끝났다
        store.upsert(dataclasses.replace(seen, status=DeploymentStatus.STOPPED))
        real(seen)
        return dataclasses.replace(seen, updated_at="refreshed")

    monkeypatch.setattr(manager, "_refreshed", racing)

    answered = await manager.fetch(record.deployment_id)

    assert answered.status == DeploymentStatus.STOPPED
    assert store.get(record.deployment_id).status == DeploymentStatus.STOPPED
    await manager.launcher.stop_all()


class HeldReadyStore(InMemoryDeploymentStore):
    """READY 쓰기 (조건부 ``replace``) 가 풀릴 때까지 스레드에서 선다.

    저장소 잠금을 잡기 **전에** 선다 — 잠금 안에서 서면 그동안의 조회 · 생성까지 함께 막힌다.
    """

    def __init__(self) -> None:
        super().__init__()
        self.entered, self.release = threading.Event(), threading.Event()

    def replace(self, seen: DeploymentRecord, record: DeploymentRecord) -> bool:
        if record.status == DeploymentStatus.READY:
            self.entered.set()
            self.release.wait(HANG_GUARD_S)
        return super().replace(seen, record)


async def test_a_start_canceled_during_its_ready_write_waits_for_the_write(
    workspace,  # noqa: F811
    docker,  # noqa: F811
    healthy,  # noqa: F811
):
    """READY 쓰기를 기다리다 끊겨도 쓰기가 끝난 뒤에 끊긴다 — 해체가 그 뒤에 읽어 정지한다.

    먼저 끊기면 해체가 STARTING 을 읽고 STOPPED 를 적은 뒤 늦은 READY 가 덮는다."""
    store = HeldReadyStore()
    manager = manager_on(workspace, docker, store)
    deploying = asyncio.create_task(manager.deploy("two"))
    await until(store.entered.is_set)
    (starting,) = store.list()

    tearing = asyncio.create_task(manager.teardown(starting.deployment_id))
    await spin(5)
    assert not deploying.done(), "READY 쓰기가 끝나기 전에 기동이 끊겼다"
    store.release.set()

    stopped = await tearing
    with pytest.raises(AaestroError) as excinfo:
        await deploying
    assert excinfo.value.code == ErrorCode.RT_010
    assert stopped.status == DeploymentStatus.STOPPED
    assert store.get(starting.deployment_id).status == DeploymentStatus.STOPPED


class CreatedThenHeldStore(InMemoryDeploymentStore):
    """생성은 커밋하고 돌아오기 전에 선다 — 기록이 보이는데 deploy 는 아직 생성을 기다리는 창."""

    def __init__(self) -> None:
        super().__init__()
        self.entered, self.release = threading.Event(), threading.Event()

    def create(self, record: DeploymentRecord) -> bool:
        created = super().create(record)
        self.entered.set()
        self.release.wait(HANG_GUARD_S)
        return created


async def test_a_teardown_while_the_record_is_being_created_ends_stopped(
    workspace,  # noqa: F811
    docker,  # noqa: F811
    healthy,  # noqa: F811
):
    """생성이 커밋된 뒤 · deploy 가 돌아오기 전에 온 해체도 #907 과 같다 — 기동을 막고 STOPPED.

    막지 않으면 해체가 STARTING 을 STOPPED 로 적은 뒤 deploy 가 기동해 READY 로 덮는다."""
    store = CreatedThenHeldStore()
    manager = manager_on(workspace, docker, store)
    deploying = asyncio.create_task(manager.deploy("two"))
    await until(store.entered.is_set)
    (starting,) = store.list()

    tearing = asyncio.create_task(manager.teardown(starting.deployment_id))
    await spin(5)
    store.release.set()

    stopped = await tearing
    with pytest.raises(AaestroError) as excinfo:
        await deploying
    assert excinfo.value.code == ErrorCode.RT_010
    assert stopped.status == DeploymentStatus.STOPPED
    assert store.get(starting.deployment_id).status == DeploymentStatus.STOPPED
    assert manager.launcher.launched == {}
    assert docker.created == []


class GatedReadStore(InMemoryDeploymentStore):
    """`gated` 를 켜면 `get` 이 허가를 하나씩 받아야 돌아온다 — 조회를 기다리는 해체의 창."""

    def __init__(self) -> None:
        super().__init__()
        self.gated = False
        self.permits = threading.Semaphore(0)

    def get(self, deployment_id: str) -> DeploymentRecord | None:
        if self.gated:
            self.permits.acquire(timeout=HANG_GUARD_S)
        return super().get(deployment_id)


async def test_a_second_teardown_arriving_while_the_first_reads_joins_it(
    workspace,  # noqa: F811
    docker,  # noqa: F811
    healthy,  # noqa: F811
    monkeypatch,
):
    """두 해체가 함께 기록을 읽는 사이 먼저 선 해체가 있으면 늦은 쪽은 합류한다 — 정지는 한 번."""
    store = GatedReadStore()
    manager = manager_on(workspace, docker, store)
    record = await manager.deploy("two")
    stops: list[str] = []
    real_stop = manager._stop  # noqa: SLF001

    async def counted(seen: DeploymentRecord, names):
        stops.append(seen.deployment_id)
        return await real_stop(seen, names)

    monkeypatch.setattr(manager, "_stop", counted)
    store.gated = True
    first = asyncio.create_task(manager.teardown(record.deployment_id))
    second = asyncio.create_task(manager.teardown(record.deployment_id))
    await spin(5)  # 둘 다 조회에서 선다

    store.permits.release()  # 하나만 먼저 읽힌다 — 그 해체가 선다
    await until(lambda: record.deployment_id in manager._teardowns)  # noqa: SLF001
    store.permits.release(10)

    results = await asyncio.gather(first, second)

    assert {r.status for r in results} == {DeploymentStatus.STOPPED}
    assert stops == [record.deployment_id], "늦은 해체가 따로 정지를 돌렸다"


class HoldNextReadStore(InMemoryDeploymentStore):
    """`hold` 를 켠 뒤 첫 `get` 하나만 읽은 채 `release` 까지 선다 — 낡은 조회를 쥔 해체의 창."""

    def __init__(self) -> None:
        super().__init__()
        self.hold = False
        self.entered, self.release = threading.Event(), threading.Event()

    def get(self, deployment_id: str) -> DeploymentRecord | None:
        read = super().get(deployment_id)  # 읽고 나서 선다 — 돌려줄 때는 낡은 기록이다
        if self.hold:
            self.hold = False
            self.entered.set()
            self.release.wait(HANG_GUARD_S)
        return read


async def test_a_teardown_reading_while_another_finished_does_not_stop_again(
    workspace,  # noqa: F811
    docker,  # noqa: F811
    healthy,  # noqa: F811
    monkeypatch,
):
    """늦은 해체가 READY 를 읽고 기다리는 사이 앞선 해체가 끝나면 다시 정지하지 않는다."""
    store = HoldNextReadStore()
    manager = manager_on(workspace, docker, store)
    record = await manager.deploy("two")
    stops: list[str] = []
    real_stop = manager.launcher.stop

    async def counted(name: str, **kwargs):
        stops.append(name)
        return await real_stop(name, **kwargs)

    monkeypatch.setattr(manager.launcher, "stop", counted)
    store.hold = True
    late = asyncio.create_task(manager.teardown(record.deployment_id))
    await until(store.entered.is_set)  # 늦은 해체는 READY 조회에서 선다

    first = await manager.teardown(record.deployment_id)
    stopped_once = list(stops)
    store.release.set()
    second = await late

    assert first.status == second.status == DeploymentStatus.STOPPED
    assert stops == stopped_once, "끝난 배포를 다시 정지했다"


async def test_a_teardown_seeing_a_finished_creation_also_cancels_the_start(
    workspace,  # noqa: F811
    docker,  # noqa: F811
    healthy,  # noqa: F811
    monkeypatch,
):
    """생성 태스크가 끝난 뒤 · deploy 가 돌아오기 전에 해체가 추적표를 읽어도 뒤이은 기동을 끊는다.

    끝난 생성 태스크만 기다리면 deploy 가 그 사이 등록한 기동을 놓쳐, 해체가 STOPPED 를 적은 뒤
    기동이 READY 로 덮고 레플리카가 남는다."""
    store = InMemoryDeploymentStore()
    manager = manager_on(workspace, docker, store)
    real_create = manager._create  # noqa: SLF001
    tearing: list[asyncio.Task[DeploymentRecord]] = []

    async def create_then_teardown(record: DeploymentRecord, *args):
        created = await real_create(record, *args)
        # 해체의 첫 스텝이 이 생성 태스크가 끝난 뒤 · deploy 가 재개하기 전에 돌게 한다
        tearing.append(asyncio.create_task(manager.teardown(record.deployment_id)))
        await asyncio.sleep(0)
        return created

    monkeypatch.setattr(manager, "_create", create_then_teardown)

    deploying = asyncio.create_task(manager.deploy("two"))
    await until(lambda: bool(tearing))
    stopped = await tearing[0]
    outcome = (await asyncio.gather(deploying, return_exceptions=True))[0]

    assert isinstance(outcome, AaestroError), f"기동이 해체 뒤에 끝났다: {outcome!r}"
    assert outcome.code == ErrorCode.RT_010
    assert stopped.status == DeploymentStatus.STOPPED
    assert store.get(stopped.deployment_id).status == DeploymentStatus.STOPPED
    assert manager.launcher.launched == {}
    await manager.launcher.stop_all()


async def test_a_deploy_canceled_after_creation_before_it_resumes_leaves_no_starting(
    workspace,  # noqa: F811
    docker,  # noqa: F811
    healthy,  # noqa: F811
    monkeypatch,
):
    """생성이 끝나고 deploy 가 그 결과를 받기 전에 요청이 끊겨도 STARTING 을 남기지 않는다."""
    store = InMemoryDeploymentStore()
    manager = manager_on(workspace, docker, store)
    real_create = manager._create  # noqa: SLF001
    deploying: list[asyncio.Task[DeploymentRecord]] = []

    async def create_then_cancel(record: DeploymentRecord, *args):
        created = await real_create(record, *args)
        # 생성 태스크가 끝난 직후 · deploy 의 재개보다 먼저 취소가 닿는다
        asyncio.get_running_loop().call_soon(deploying[0].cancel)
        return created

    monkeypatch.setattr(manager, "_create", create_then_cancel)

    deploying.append(asyncio.create_task(manager.deploy("two")))
    with pytest.raises(asyncio.CancelledError):
        await deploying[0]

    (record,) = store.list()
    assert record.status == DeploymentStatus.FAILED
    assert not manager.in_use("graph", "two")
    assert docker.created == []


async def test_a_deploy_does_not_wait_on_executor_threads_held_by_declaration_saves(
    workspace,  # noqa: F811
    docker,  # noqa: F811
    healthy,  # noqa: F811
    monkeypatch,
):
    """선언 잠금을 쥔 배포가 기본 executor 를 기다리지 않는다 — 저장 라우트가 그 worker 를 다 쥔다.

    저장 (`to_thread`) 은 worker 안에서 배포가 쥔 flock 을 기다린다. 배포가 같은 executor 에 일을
    넣으면 빈 worker 를 기다리고 worker 는 배포를 기다리는 교착이다 — 생성은 취소도 받지 않는다.
    flock 대기는 스레드 밖에서 풀 수 없어 테스트가 멈추므로, 배포가 잠금을 놓을 때 열리는
    문으로 대신한다."""
    loop = asyncio.get_running_loop()
    loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
    manager = manager_on(workspace, docker, InMemoryDeploymentStore())
    real_validate, real_locked = Author.validate, Author.declarations_locked
    released = threading.Event()  # 배포가 선언 잠금을 놓으면 열린다 — 저장이 기다리는 flock 의 대역
    saves: list[asyncio.Future[bool]] = []

    @contextlib.contextmanager
    def locked_then_released(self: Author):
        with real_locked(self) as held:
            yield held
        if held:
            released.set()

    def validate_while_a_save_waits(self: Author, *args, **kwargs):
        # 배포가 잠금을 쥔 순간 — 저장 라우트가 하나뿐인 worker 를 잡고 잠금에서 선다
        saves.append(loop.run_in_executor(None, released.wait, HANG_GUARD_S))
        return real_validate(self, *args, **kwargs)

    monkeypatch.setattr(Author, "declarations_locked", locked_then_released)
    monkeypatch.setattr(Author, "validate", validate_while_a_save_waits)

    deploying = asyncio.create_task(manager.deploy("two"))
    try:
        done, _ = await asyncio.wait({deploying}, timeout=5)
    finally:
        released.set()
        await asyncio.gather(deploying, *saves, return_exceptions=True)

    assert deploying in done, "배포가 저장 라우트가 쥔 worker 를 기다렸다"
    assert deploying.result().status == DeploymentStatus.READY
    assert saves[0].result() is True, "저장이 배포의 잠금이 풀리기 전에 끝났다"
    await manager.launcher.stop_all()


async def test_a_deploy_canceled_during_its_ready_write_rolls_back(
    workspace,  # noqa: F811
    docker,  # noqa: F811
    healthy,  # noqa: F811
):
    """READY 쓰기를 기다리다 요청이 끊기면 (해체가 아니라) 쓰기가 끝난 뒤에도 되감는다.

    되감지 않으면 끊긴 배포가 READY 로 남고 컨테이너가 떠 있다 — 기동 중에 끊긴 배포와 결과가
    다르다."""
    store = HeldReadyStore()
    manager = manager_on(workspace, docker, store)
    deploying = asyncio.create_task(manager.deploy("two"))
    await until(store.entered.is_set)

    deploying.cancel()
    await spin(5)
    store.release.set()
    with pytest.raises(asyncio.CancelledError):
        await deploying

    (record,) = store.list()
    assert record.status == DeploymentStatus.FAILED
    assert manager.launcher.launched == {}
    assert running(docker) == []
    assert not manager.in_use("graph", "two")


async def test_a_colliding_deploy_does_not_untrack_the_start_it_collided_with(
    workspace,  # noqa: F811
    docker,  # noqa: F811
    healthy,  # noqa: F811
    monkeypatch,
):
    """같은 id 의 두 번째 배포가 거절돼도 첫 배포의 기동은 추적표에 남는다 — 해체가 그것을 끊는다.

    덮어쓰면 두 번째 배포가 끝나며 항목을 지워, 해체가 기동을 모른 채 늦은 READY 가 남는다."""
    import uuid

    fixed = uuid.UUID("00000000-0000-4000-8000-000000000001")
    monkeypatch.setattr("aaestro.runtime.deployments.uuid.uuid4", lambda: fixed)
    store = HeldReadyStore()
    manager = manager_on(workspace, docker, store)
    first = asyncio.create_task(manager.deploy("two"))
    await until(store.entered.is_set)
    (starting,) = store.list()

    with pytest.raises(AaestroError) as collided:
        await manager.deploy("two")
    assert (collided.value.code, collided.value.retryable) == (ErrorCode.STOR_003, True)
    assert store.get(starting.deployment_id) == starting

    tearing = asyncio.create_task(manager.teardown(starting.deployment_id))
    await spin(5)
    store.release.set()

    stopped = await tearing
    with pytest.raises(AaestroError) as excinfo:
        await first
    assert excinfo.value.code == ErrorCode.RT_010
    assert stopped.status == DeploymentStatus.STOPPED
    assert store.get(starting.deployment_id).status == DeploymentStatus.STOPPED
    assert manager.launcher.launched == {}


# --- 이름 표 · 선언 읽기도 루프 밖 (#996) -----------------------------------------

NAMES_FILE = Path(__file__).resolve().parents[3] / "src/aaestro/runtime/names.py"


class LoopTracedNames(InMemoryDeploymentStore):
    """이름 표를 루프 스레드에서 읽고 쓴 aaestro 함수 이름을 모은다 — 터뜨리지 않는다.

    정리 · 해체 경로 일부 (`finally` · 완료 콜백) 는 await 를 둘 수 없어 루프에서 부른다 — 그 이름만
    허용 집합으로 본다."""

    def __init__(self) -> None:
        super().__init__()
        self.loop_thread = threading.get_ident()
        self.on_loop: set[str] = set()

    def _trace(self) -> None:
        if threading.get_ident() != self.loop_thread:
            return
        frame = sys._getframe(2)  # noqa: SLF001 — 이 메서드와 저장소 메서드를 건너뛴다
        while frame is not None and Path(frame.f_code.co_filename).resolve() == NAMES_FILE:
            frame = frame.f_back
        self.on_loop.add(frame.f_code.co_name if frame is not None else "?")

    def ensure_name(self, row):
        self._trace()
        return super().ensure_name(row)

    def names_of(self, deployment_id: str):
        self._trace()
        return super().names_of(deployment_id)


LOOP_NAME_CALLERS = {"_settling", "_left_behind", "_settle", "release_if_unowned", "sidecar_hosts"}
"""루프에서 이름 표를 만져도 되는 자리 — 정리 · 해체 · 레지스트리의 동기 조회."""


async def test_the_name_table_is_read_and_written_off_the_loop(workspace, docker, healthy):  # noqa: F811
    """사이드카가 있는 배포 · 해체 · 재부착 — 기동 경로의 이름 표 호출이 모두 루프 밖이다."""
    from tests.unit.runtime.test_deployments import with_sidecar

    with_sidecar(workspace)
    store = LoopTracedNames()
    first = manager_on(workspace, docker, store)
    kept = await first.deploy("two")
    gone = await first.deploy("two")
    await first.teardown(gone.deployment_id)

    second = manager_on(workspace, docker, store)
    await second.reattach()

    on_loop = set(store.on_loop)
    assert store.names_of(kept.deployment_id), "이름 표에 행이 없다 — 대역이 헛돌았다"
    assert on_loop <= LOOP_NAME_CALLERS, on_loop - LOOP_NAME_CALLERS
    await second.launcher.stop_all()
    await first.launcher.stop_all()


def threads_of(monkeypatch, owner: object, name: str, seen: list[tuple[str, int]]) -> None:
    real = getattr(owner, name)

    def recorded(*args, **kwargs):
        seen.append((name, threading.get_ident()))
        return real(*args, **kwargs)

    monkeypatch.setattr(owner, name, recorded)


async def test_deploy_reads_declarations_secrets_and_builds_off_the_loop(
    workspace,  # noqa: F811
    docker,  # noqa: F811
    healthy,  # noqa: F811
    monkeypatch,
):
    """카탈로그 · secrets 원천 · 빌드 기록 읽기는 파일 · SQLite I/O 다 — 루프를 세우지 않는다."""
    from tests.unit.runtime.test_deployments import FakeImages

    manager = manager_on(workspace, docker, InMemoryDeploymentStore())
    manager.images = FakeImages(set())
    seen: list[tuple[str, int]] = []
    threads_of(monkeypatch, Catalog, "graph", seen)
    threads_of(monkeypatch, Catalog, "agent", seen)
    threads_of(monkeypatch, DeploymentManager, "_env_for", seen)
    threads_of(monkeypatch, FakeImages, "needs_build", seen)

    record = await manager.deploy("two")

    assert record.status == DeploymentStatus.READY
    assert {name for name, _ in seen} == {"graph", "agent", "_env_for", "needs_build"}
    loop_thread = threading.get_ident()
    assert [name for name, thread in seen if thread == loop_thread] == []
    await manager.launcher.stop_all()
