"""mission run 재개와 임대 — 같은 run 은 하나만 구동하고, 죽은 소유자의 run 은 재개된다 (#723).

mission 도 service 와 같은 임대 (#662) 를 쓴다. 재개는 끝난 run 이거나 소유자의 임대가 만료된
run 을 한 번의 조건부 갱신 (``RunStore.reopen``) 으로 가져온다. 시간은 fake clock 이다 (06 —
실제 sleep 금지).
"""

from __future__ import annotations

import asyncio
import threading
from typing import Any

import pytest
from langgraph.checkpoint.memory import MemorySaver

from aaestro.core.agent import TaskResult
from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.core.topology import GraphMode
from aaestro.orchestrator.run import (
    DEFAULT_RUN_LEASE_S,
    RunHandle,
    RunLease,
    RunManager,
    RunStatus,
    leased,
    stop_holder,
)
from aaestro.orchestrator.runs import RunService
from aaestro.orchestrator.runstore import InMemoryRunStore, RunRecord, RunStore, SqliteRunStore
from aaestro.orchestrator.submit import RunResult, RunSubmitter
from tests.fixtures.topologies import make_mission, make_service
from tests.fixtures.waiting import until
from tests.unit.orchestrator.test_runs import FakeCatalog, FakeDeployments, FakeSubmitter, deployed

MISSION = make_mission()
T0 = 1_000_000.0
STORES = [InMemoryRunStore, SqliteRunStore]


class Clock:
    """주입하는 시계 — 테스트가 시간을 옮긴다."""

    def __init__(self, now: float = T0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class MeetsBeforeTheTransition(SqliteRunStore):
    """재개가 기록을 읽은 직후 (가져오기 직전) 두 재개를 만나게 한다.

    둘 다 "끝난 run" 을 본 뒤에 쓴다 — 확인과 쓰기가 갈라져 있으면 둘 다 구동한다.
    """

    barrier: threading.Barrier | None = None

    def get(self, run_id: str) -> RunRecord | None:
        found = super().get(run_id)
        barrier, self.barrier = self.barrier, None
        if barrier is not None:
            barrier.wait()
        return found


def _service(store: RunStore, owner: str = "me") -> tuple[RunService, FakeSubmitter]:
    submitter = FakeSubmitter(store=store)  # type: ignore[arg-type]
    submitter.manager = RunManager(store=store, lease=RunLease(owner=owner, clock=Clock()))
    runs = RunService(
        catalog=FakeCatalog({MISSION.metadata.name: MISSION}),  # type: ignore[arg-type]
        deployments=FakeDeployments({"dep-1": deployed(MISSION.metadata.name)}),  # type: ignore[arg-type]
        submitter=submitter,  # type: ignore[arg-type]
        store=store,
    )
    return runs, submitter


async def _resume(runs: RunService) -> AaestroError | None:
    try:
        await runs.resume("m-1")
    except AaestroError as err:
        return err
    await asyncio.gather(*runs.drivers.values())
    return None


def _mission(status: str = "failed", *, owner: str = "", lease_until: float = 0.0) -> RunRecord:
    return RunRecord(
        run_id="m-1",
        graph=MISSION.metadata.name,
        mode="mission",
        status=status,
        owner=owner,
        lease_until=lease_until,
    )


def _assert_one_drove(outcomes: list[AaestroError | None], submitters: list[FakeSubmitter]) -> None:
    refused = [err for err in outcomes if err is not None]
    assert len(refused) == 1
    assert refused[0].code == ErrorCode.GRAPH_006
    assert refused[0].category is ErrorCategory.GRAPH
    assert refused[0].details == {"run_id": "m-1", "graph": MISSION.metadata.name}
    assert sorted(len(s.calls) for s in submitters) == [0, 1]


def test_two_connections_resuming_the_same_mission_only_one_drives(tmp_path):
    path = str(tmp_path / "runs.db")
    SqliteRunStore(path=path).upsert(_mission(owner="dead"))
    barrier = threading.Barrier(2, timeout=10)
    stores = [MeetsBeforeTheTransition(path=path) for _ in range(2)]
    pairs = []
    for i, store in enumerate(stores):
        store.barrier = barrier
        pairs.append(_service(store, owner=f"p{i}"))
    outcomes: list[AaestroError | None] = [None, None]

    def resume(i: int) -> None:
        outcomes[i] = asyncio.run(_resume(pairs[i][0]))

    threads = [threading.Thread(target=resume, args=(i,)) for i in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert not any(thread.is_alive() for thread in threads)
    _assert_one_drove(outcomes, [submitter for _, submitter in pairs])


async def test_two_services_on_one_memory_store_resuming_the_same_mission_only_one_drives():
    # 한 이벤트 루프 안의 저장소 — resume 은 가져오기까지 await 가 없어 두 재개가 차례로 시도한다
    store = InMemoryRunStore()
    store.upsert(_mission(owner="dead"))
    pairs = [_service(store, owner="p0"), _service(store, owner="p1")]

    outcomes = list(await asyncio.gather(*(_resume(runs) for runs, _ in pairs)))

    _assert_one_drove(outcomes, [submitter for _, submitter in pairs])


@pytest.mark.parametrize("status", ["running", "draining"])
@pytest.mark.parametrize("holder", ["other", "me"])
@pytest.mark.parametrize("make_store", STORES)
async def test_resuming_a_mission_under_a_live_lease_is_refused(make_store, holder, status):
    # 이 프로세스가 쥔 임대라도 살아 있으면 같다 — 같은 thread 를 두 번 이어 쓰게 된다
    store = make_store()
    store.upsert(_mission(status, owner=holder, lease_until=T0 + 1))
    runs, submitter = _service(store, owner="me")

    err = await _resume(runs)

    assert err is not None and err.code == ErrorCode.GRAPH_006
    assert submitter.calls == []
    found = store.get("m-1")
    assert (found.status, found.owner) == (status, holder)


@pytest.mark.parametrize(
    ("owner", "lease_until"),
    [("dead", T0), ("", 0.0)],
    ids=["expired-lease", "record-from-before-leases"],
)
@pytest.mark.parametrize("make_store", STORES)
async def test_a_running_mission_whose_owner_died_is_resumed(make_store, owner, lease_until):
    store = make_store()
    store.upsert(_mission("running", owner=owner, lease_until=lease_until))
    before = store.get("m-1").transitions
    runs, submitter = _service(store, owner="me")

    err = await _resume(runs)

    assert err is None
    assert submitter.calls == [("resume", "m-1")]
    found = store.get("m-1")
    assert (found.status, found.owner) == ("running", "me")
    assert found.lease_until == T0 + DEFAULT_RUN_LEASE_S
    assert found.transitions == before  # running → running 은 전이가 아니다


@pytest.mark.parametrize("make_store", STORES)
def test_reopen_of_an_ended_mission_counts_the_transition(make_store):
    store = make_store()
    store.upsert(_mission("failed", owner="a", lease_until=T0 + 100))
    store.request_drain("m-1")
    before = store.get("m-1").transitions

    # 끝난 run 은 임대가 남아 있어도 가져온다 — 끝난 run 을 구동하는 소유자는 없다
    assert store.reopen("m-1", "b", T0 + 30, now=T0) is True
    assert store.reopen("m-1", "c", T0 + 30, now=T0) is False

    record = store.get("m-1")
    assert (record.status, record.owner, record.lease_until) == ("running", "b", T0 + 30)
    assert record.transitions == before + 1
    assert record.drain is False  # 앞선 구동의 drain 요청을 이어받으면 재개가 곧바로 멈춘다


@pytest.mark.parametrize("make_store", STORES)
def test_reopen_does_not_touch_a_service_run_or_an_unknown_one(make_store):
    # 소유자 없는 service running 을 만들지 않는다 — service 는 claim 과 새 id 재개가 맡는다
    store = make_store()
    store.upsert(RunRecord(run_id="s-1", graph="g", mode="service", status="halted"))

    assert store.reopen("s-1", "b", T0 + 30, now=T0) is False
    assert store.reopen("nope", "b", T0 + 30, now=T0) is False
    assert (store.get("s-1").status, store.get("s-1").owner) == ("halted", "")


def test_reopen_on_a_broken_connection_raises_stor_003(tmp_path):
    store = SqliteRunStore(path=str(tmp_path / "runs.db"))
    store.close()

    with pytest.raises(AaestroError) as excinfo:
        store.reopen("m-1", "b", T0 + 30, now=T0)

    assert excinfo.value.code == ErrorCode.STOR_003
    assert excinfo.value.details == {"run_id": "m-1"}


class Gate:
    """첫 갱신 주기만 테스트가 열어 준다 — 그 뒤 주기는 오지 않는다 (busy loop 방지)."""

    def __init__(self) -> None:
        self.opened = asyncio.Event()
        self.calls = 0

    async def __call__(self, _delay: float) -> None:
        self.calls += 1
        await (self.opened if self.calls == 1 else asyncio.Event()).wait()


class Blocking:
    """첫 노드에서 테스트가 풀어 줄 때까지 멈춘다 — 구동 중인 mission."""

    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def invoke(self, node: Any, task: Any) -> TaskResult:
        self.started.set()
        await self.release.wait()
        return TaskResult.completed(task, output={})


@pytest.mark.parametrize("make_store", STORES)
async def test_a_driven_mission_renews_its_lease_and_lets_go_when_it_ends(make_store):
    store, clock, gate, runtime = make_store(), Clock(), Gate(), Blocking()
    submitter = RunSubmitter(
        runtime=runtime,
        manager=RunManager(store=store, lease=RunLease(owner="me", clock=clock, sleep=gate)),
        checkpointer=MemorySaver(),
    )
    driving = asyncio.create_task(submitter.submit(MISSION, {"query": "q"}, run_id="m-1"))
    await runtime.started.wait()
    assert store.get("m-1").lease_until == T0 + DEFAULT_RUN_LEASE_S

    clock.now = T0 + 10
    gate.opened.set()
    for _ in range(50):  # 갱신 태스크가 한 주기 돌 때까지 양보한다
        if store.get("m-1").lease_until != T0 + DEFAULT_RUN_LEASE_S:
            break
        await asyncio.sleep(0)
    assert store.get("m-1").lease_until == T0 + 10 + DEFAULT_RUN_LEASE_S

    runtime.release.set()
    result = await driving

    assert result.ok
    found = store.get("m-1")
    assert (found.status, found.owner, found.lease_until) == ("completed", "me", 0.0)


class TakenOver(InMemoryRunStore):
    """다른 프로세스가 임대를 가져간 저장소 — 이 소유자의 갱신은 거절된다."""

    def renew(self, run_id: str, owner: str, lease_until: float) -> bool:
        return False


async def test_a_mission_that_lost_its_lease_stops_without_touching_the_record():
    store, runtime = TakenOver(), Blocking()
    submitter = RunSubmitter(
        runtime=runtime,
        manager=RunManager(store=store, lease=RunLease(owner="me", clock=Clock(), sleep=Gate())),
        checkpointer=MemorySaver(),
    )

    # 갱신이 배선되지 않으면 노드가 영원히 멈춘다 — 매달리지 않고 실패하게
    async with asyncio.timeout(10):
        result = await submitter.submit(MISSION, {"query": "q"}, run_id="m-1")

    assert not result.ok
    assert result.error is not None and result.error.code == ErrorCode.GRAPH_006
    # 끝 기록을 쓰지 않는다 — running 으로 남아 새 소유자의 것이다
    assert store.get("m-1").status == "running"


# --- 재개 준비 중 임대를 잃은 경우 · 쓴 임대 = 핸들 · 제출 공지 (qa 피드백) -------------------


def never_sleep(_delay: float) -> Any:
    """갱신 주기가 오지 않는다 — 시간은 테스트가 옮긴다."""
    return asyncio.Event().wait()


class SlowRead:
    """이어갈 지점을 읽는 사이 ``during`` 이 일어난다 (DB 지연) — 결과는 ``found`` 다."""

    def __init__(self, during: Any, *, found: bool = True) -> None:
        self.during, self.found = during, found
        self.inner = MemorySaver()

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inner, name)

    async def aget_tuple(self, config: Any) -> Any:
        self.during()
        return object() if self.found else None


class Echo:
    async def invoke(self, node: Any, task: Any) -> TaskResult:
        return TaskResult.completed(task, output={})


def started_drivers(runs: RunService) -> list[asyncio.Task[Any]]:
    """`_drive` 가 띄운 태스크 — 응답 기록을 읽는 사이 끝나 ``drivers`` 에서 빠져도 남는다."""
    started: list[asyncio.Task[Any]] = []
    real = runs._drive  # noqa: SLF001

    def drive(run_id: str, driver: Any, *args: Any, **kwargs: Any) -> None:
        real(run_id, driver, *args, **kwargs)
        started.append(runs.drivers[run_id])

    runs._drive = drive  # type: ignore[method-assign]  # noqa: SLF001
    return started


def _driving(store: RunStore, owner: str, clock: Clock, checkpointer: Any) -> RunService:
    submitter = RunSubmitter(
        runtime=Echo(),
        manager=RunManager(
            store=store, lease=RunLease(owner=owner, clock=clock, sleep=never_sleep)
        ),
        checkpointer=checkpointer,
    )
    return RunService(
        catalog=FakeCatalog({MISSION.metadata.name: MISSION}),  # type: ignore[arg-type]
        deployments=FakeDeployments({"dep-1": deployed(MISSION.metadata.name)}),  # type: ignore[arg-type]
        submitter=submitter,
        store=store,
    )


@pytest.mark.parametrize("found", [True, False], ids=["checkpoint", "no-checkpoint"])
@pytest.mark.parametrize("make_store", STORES)
async def test_a_resume_that_lost_its_lease_while_reading_leaves_the_new_owner_alone(
    make_store, found
):
    """A 가 가져온 뒤 읽기가 임대보다 오래 막히고 그 사이 B 가 가져가 구동한다 — A 의 실패가 B 의
    run 을 failed 로 덮으면 C 가 그 끝난 기록을 또 가져가 B · C 가 함께 구동한다."""
    store, clock = make_store(), Clock()
    store.upsert(_mission("failed"))

    def b_takes_over() -> None:
        clock.now = T0 + DEFAULT_RUN_LEASE_S + 1
        assert store.reopen("m-1", "B", clock.now + DEFAULT_RUN_LEASE_S, now=clock.now)

    a = _driving(store, "A", clock, SlowRead(b_takes_over, found=found))
    started = started_drivers(a)
    await a.resume("m-1")
    outcomes = await asyncio.gather(*started, return_exceptions=True)

    assert len(outcomes) == 1 and isinstance(outcomes[0], AaestroError)
    found_record = store.get("m-1")
    assert (found_record.status, found_record.owner) == ("running", "B")
    assert store.reopen("m-1", "C", clock.now + DEFAULT_RUN_LEASE_S, now=clock.now) is False


async def test_a_resume_that_cannot_continue_lets_go_of_its_lease():
    store, clock = InMemoryRunStore(), Clock()
    store.upsert(_mission("failed"))
    a = _driving(store, "A", clock, SlowRead(lambda: None, found=False))

    await a.resume("m-1")
    await asyncio.gather(*a.drivers.values(), return_exceptions=True)

    found = store.get("m-1")
    assert (found.status, found.owner, found.lease_until) == ("failed", "A", 0.0)


class Spy:
    """acquire 가 돌려준 핸들의 임대와 그 순간 저장소의 임대를 남긴다."""

    def __init__(self, manager: RunManager, store: RunStore) -> None:
        self.manager, self.store = manager, store
        self.seen: list[tuple[float, float]] = []
        self._acquire = manager.acquire
        manager.acquire = self  # type: ignore[method-assign]

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        handle = self._acquire(*args, **kwargs)
        self.seen.append((handle.lease_until, self.store.get(handle.run_id).lease_until))
        return handle


async def test_a_resumed_handle_measures_the_lease_the_store_holds():
    store, clock = InMemoryRunStore(), Clock()
    store.upsert(_mission("failed"))

    def slow() -> None:
        clock.now += 12  # 가져온 뒤 핸들을 만들기까지의 시간

    a = _driving(store, "A", clock, SlowRead(slow))
    spy = Spy(a.submitter.manager, store)

    await a.resume("m-1")
    await asyncio.gather(*a.drivers.values(), return_exceptions=True)

    assert spy.seen == [(T0 + DEFAULT_RUN_LEASE_S, T0 + DEFAULT_RUN_LEASE_S)]


async def test_a_submitted_handle_measures_the_lease_the_announcement_wrote():
    store, clock = InMemoryRunStore(), Clock()
    a = _driving(store, "A", clock, MemorySaver())
    spy = Spy(a.submitter.manager, store)

    await a.submit("dep-1", {"query": "q"}, run_id="m-1")
    clock.now += 12  # 공지 뒤 드라이버가 뜨기까지의 시간
    await asyncio.gather(*a.drivers.values())

    assert spy.seen == [(T0 + DEFAULT_RUN_LEASE_S, T0 + DEFAULT_RUN_LEASE_S)]


@pytest.mark.parametrize("make_store", STORES)
async def test_an_announced_mission_cannot_be_taken_before_its_driver_starts(make_store):
    """제출 공지는 처음부터 임대를 쥔다 — 소유자 없는 running 은 만료로 보여 드라이버가 뜨기 전에
    다른 프로세스의 재개가 가져간다."""
    store = make_store()
    runs, submitter = _service(store, owner="me")

    await runs.submit("dep-1", {"query": "q"}, run_id="m-1")

    assert store.reopen("m-1", "other", T0 + 60, now=T0) is False
    assert store.get("m-1").owner == "me"
    submitter.gate.set()
    await asyncio.gather(*runs.drivers.values())


@pytest.mark.parametrize("make_store", STORES)
def test_pinning_overrides_does_not_write_another_owners_record(make_store):
    # 기록의 소유자를 그대로 실어 쓰면 임대를 가져간 다른 프로세스의 기록도 통과한다
    store = make_store()
    store.upsert(RunRecord(run_id="s-1", graph="g", mode="service", status="running", owner="B"))
    runs, _ = _service(store, owner="me")

    runs._pin("s-1", MISSION, {"planner": {"name": "x"}}, "dep-1")

    assert store.get("s-1").model_overrides == {}


# --- 같은 프로세스의 겹친 재개 · 정리 중 상위 취소 (PR #741 리뷰) ----------------------------


def _renewals_fail(store: RunStore) -> None:
    def renew(run_id: str, owner: str, lease_until: float) -> bool:
        raise AaestroError(category=ErrorCategory.STORAGE, code=ErrorCode.STOR_003, message="x")

    store.renew = renew  # type: ignore[method-assign]


class ExpiresOnce:
    """첫 갱신 대기에서 시계를 임대 만료 뒤로 옮긴다 — 그 뒤 대기는 오지 않는다."""

    def __init__(self, clock: Clock) -> None:
        self.clock, self.calls, self.expired = clock, 0, asyncio.Event()

    async def __call__(self, _delay: float) -> None:
        self.calls += 1
        if self.calls > 1:
            await asyncio.Event().wait()
        self.clock.now = T0 + DEFAULT_RUN_LEASE_S + 1
        self.expired.set()


class HeldReads:
    """이어갈 지점 읽기마다 테스트가 풀어 줄 때까지 멈춘다."""

    def __init__(self) -> None:
        self.inner = MemorySaver()
        self.gates: list[asyncio.Event] = []

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inner, name)

    async def aget_tuple(self, config: Any) -> Any:
        gate = asyncio.Event()
        self.gates.append(gate)
        await gate.wait()
        return object()

    async def arrived(self, count: int) -> None:
        for _ in range(50):
            if len(self.gates) >= count:
                return
            await asyncio.sleep(0)
        raise AssertionError("read did not start")


@pytest.mark.parametrize("make_store", STORES)
async def test_resume_overlapping_in_one_process_first_cleanup_keeps_the_newer_lease(make_store):
    """A 의 읽기가 막힌 사이 갱신 실패로 임대가 만료되고 같은 프로세스의 B 가 다시 가져간다 —
    A 의 정리가 소유자가 같다는 이유로 B 의 임대를 놓으면 다른 프로세스가 같은 thread 를
    가져간다."""
    store, clock, reads = make_store(), Clock(), HeldReads()
    store.upsert(_mission("failed"))
    sleep = ExpiresOnce(clock)
    runs = RunService(
        catalog=FakeCatalog({MISSION.metadata.name: MISSION}),  # type: ignore[arg-type]
        deployments=FakeDeployments({"dep-1": deployed(MISSION.metadata.name)}),  # type: ignore[arg-type]
        submitter=RunSubmitter(
            runtime=Echo(),
            manager=RunManager(store=store, lease=RunLease(owner="A", clock=clock, sleep=sleep)),
            checkpointer=reads,  # type: ignore[arg-type]
        ),
        store=store,
    )
    _renewals_fail(store)
    # resume 은 기록을 스레드에서 다시 읽고 돌아온다 (#996) — 그 사이 드라이버가 끝나
    # ``drivers`` 에서 빠질 수 있다 (임대가 곧바로 만료되는 대역)
    started = started_drivers(runs)

    await runs.resume("m-1")
    first = started[0]
    await reads.arrived(1)
    await sleep.expired.wait()
    await runs.resume("m-1")  # 만료된 임대를 같은 프로세스가 다시 가져간다
    second = started[1]
    newer = store.get("m-1").lease_until
    await reads.arrived(2)
    del store.renew  # 저장소가 회복한다 — 메모리 저장소의 release 도 renew 를 거친다

    reads.gates[0].set()
    (outcome,) = await asyncio.gather(first, return_exceptions=True)

    assert isinstance(outcome, AaestroError) and outcome.code == ErrorCode.GRAPH_006
    found = store.get("m-1")
    assert (found.owner, found.lease_until) == ("A", newer)
    assert newer == T0 + 2 * DEFAULT_RUN_LEASE_S + 1
    second.cancel()
    await asyncio.gather(second, return_exceptions=True)


class SlowToStop:
    """갱신 태스크가 취소된 뒤 멈추기까지 시간이 걸린다 — 그 사이 상위 취소가 들어온다."""

    def __init__(self) -> None:
        self.sleeping, self.stopping = asyncio.Event(), asyncio.Event()

    async def __call__(self, _delay: float) -> None:
        self.sleeping.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.stopping.set()
            await asyncio.Event().wait()  # 상위 취소가 이 대기도 취소한다
            raise


def _held_record(store: RunStore) -> None:
    store.upsert(_mission("running", owner="me", lease_until=T0 + DEFAULT_RUN_LEASE_S))


@pytest.mark.parametrize("make_store", STORES)
async def test_leased_cancel_while_stopping_holder_propagates(make_store):
    store, stopper = make_store(), SlowToStop()
    _held_record(store)
    handle = RunHandle(
        run_id="m-1",
        graph=MISSION.metadata.name,
        mode=MISSION.mode,
        lease_until=T0 + DEFAULT_RUN_LEASE_S,
    )

    async def work() -> str:
        await stopper.sleeping.wait()
        return "done"

    lease = RunLease(owner="me", clock=Clock(), sleep=stopper)
    task = asyncio.create_task(leased(store, lease, handle, work))
    await stopper.stopping.wait()
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task


class ReadsAfter:
    """갱신 태스크가 대기에 들어간 뒤에 이어갈 지점을 돌려준다."""

    def __init__(self, ready: asyncio.Event) -> None:
        self.ready, self.inner = ready, MemorySaver()

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inner, name)

    async def aget_tuple(self, config: Any) -> Any:
        await self.ready.wait()
        return object()


@pytest.mark.parametrize("make_store", STORES)
async def test_resume_cancel_while_stopping_holder_propagates_without_driving(make_store):
    store, stopper = make_store(), SlowToStop()
    _held_record(store)
    submitter = RunSubmitter(
        runtime=Echo(),
        manager=RunManager(store=store, lease=RunLease(owner="me", clock=Clock(), sleep=stopper)),
        checkpointer=ReadsAfter(stopper.sleeping),  # type: ignore[arg-type]
    )

    task = asyncio.create_task(
        submitter.resume(MISSION, "m-1", lease_until=T0 + DEFAULT_RUN_LEASE_S)
    )
    await stopper.stopping.wait()
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task
    assert "m-1" not in submitter.manager.runs  # 슬롯을 잡지 않았다
    assert store.get("m-1").lease_until == 0.0  # 가져온 임대는 놓았다


async def test_stop_holder_cancel_swallowed_by_the_holder_still_propagates():
    # 주입된 sleep 처럼 holder 가 취소를 삼키고 정상 반환해도 상위 취소는 사라지지 않는다
    stopping = asyncio.Event()

    async def swallowing() -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            stopping.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                return

    holder = asyncio.create_task(swallowing())
    await asyncio.sleep(0)
    handle = RunHandle(run_id="m-1", graph=MISSION.metadata.name, mode=MISSION.mode)
    task = asyncio.create_task(stop_holder(holder, handle))
    await stopping.wait()
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task
    assert holder.done() and not holder.cancelled()


# --- 정리는 갱신 태스크가 미룬 뒤의 만료로 놓는다 (피드백 1) --------------------------------


class Ticking(Clock):
    """읽을 때마다 1초 흐르는 시계 — 갱신이 가져올 때와 다른 만료를 쓴다 (실제 시계처럼)."""

    def __call__(self) -> float:
        self.now += 1
        return self.now


class Renewed:
    """갱신 태스크가 첫 갱신을 마치고 대기에 들어가면 선다 — 그 뒤 주기는 오지 않는다."""

    def __init__(self) -> None:
        self.done = asyncio.Event()

    async def __call__(self, _delay: float) -> None:
        self.done.set()
        await asyncio.Event().wait()


def _saver_after(renewed: Renewed) -> Any:
    """첫 갱신이 끝난 뒤에 읽는 빈 checkpointer — 이어갈 지점이 없어 준비가 실패한다."""

    class AfterRenewal(MemorySaver):  # type: ignore[misc]
        async def aget_tuple(self, config: Any) -> Any:
            await renewed.done.wait()
            return await super().aget_tuple(config)

    return AfterRenewal()


@pytest.mark.parametrize("make_store", STORES)
async def test_resume_failing_after_a_renewal_lets_go_of_the_renewed_lease(make_store):
    store, renewed = make_store(), Renewed()
    store.upsert(_mission("failed"))
    runs = RunService(
        catalog=FakeCatalog({MISSION.metadata.name: MISSION}),  # type: ignore[arg-type]
        deployments=FakeDeployments({"dep-1": deployed(MISSION.metadata.name)}),  # type: ignore[arg-type]
        submitter=RunSubmitter(
            runtime=Echo(),
            manager=RunManager(
                store=store, lease=RunLease(owner="A", clock=Ticking(), sleep=renewed)
            ),
            checkpointer=_saver_after(renewed),
        ),
        store=store,
    )

    reopened: list[float] = []
    real_drive = runs._drive  # noqa: SLF001

    def drive(run_id: str, driver: Any, *args: Any, **kwargs: Any) -> None:
        reopened.append(store.get(run_id).lease_until)  # 가져온 직후 · 구동 전의 임대
        real_drive(run_id, driver, *args, **kwargs)

    runs._drive = drive  # type: ignore[method-assign]  # noqa: SLF001
    started = started_drivers(runs)
    await runs.resume("m-1")
    (outcome,) = await asyncio.gather(*started, return_exceptions=True)

    assert isinstance(outcome, AaestroError) and outcome.code == ErrorCode.STOR_002
    assert renewed.done.is_set()
    found = store.get("m-1")
    assert (found.owner, found.lease_until) == ("A", 0.0)
    assert reopened and reopened[0] != 0.0


SERVICE = make_service(state={"schema": "aaestro.graphs.schemas:ResearchState"})


@pytest.mark.parametrize("make_store", STORES)
async def test_service_claim_failing_after_a_renewal_lets_go_of_the_renewed_lease(make_store):
    store, renewed = make_store(), Renewed()
    store.upsert(
        RunRecord(
            run_id="svc",
            graph=SERVICE.metadata.name,
            mode="service",
            status="running",
            owner="dead",
            lease_until=T0,
        )
    )
    submitter = RunSubmitter(
        runtime=Echo(),
        manager=RunManager(store=store, lease=RunLease(owner="A", clock=Ticking(), sleep=renewed)),
        checkpointer=_saver_after(renewed),
    )

    with pytest.raises(AaestroError) as excinfo:
        await submitter.resume_service(SERVICE, "svc", max_iterations=1)

    assert excinfo.value.code == ErrorCode.STOR_002
    assert renewed.done.is_set()
    found = store.get("svc")
    assert (found.owner, found.lease_until) == ("A", 0.0)


# --- 같은 id 로 겹친 드라이버 · service 태스크의 정리 (피드백 범위 추가) ----------------------


async def test_overlapping_drivers_first_ending_keeps_the_second_cancellable():
    """같은 프로세스의 겹친 재개 — 먼저 끝난 드라이버가 나중 드라이버의 항목을 지우면 그것이
    종료 (`close`) 에서 취소되지 않고 남는다."""
    runs, _ = _service(InMemoryRunStore())
    first_ends = asyncio.Event()

    async def first_driver() -> RunResult:
        await first_ends.wait()
        return RunResult(
            run_id="m-1",
            graph=MISSION.metadata.name,
            mode=GraphMode.MISSION,
            status=RunStatus.COMPLETED,
        )

    async def second_driver() -> RunResult:
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    runs._drive("m-1", first_driver)
    first = runs.drivers["m-1"]
    await asyncio.sleep(0)  # 첫 드라이버가 시작한다
    runs._drive("m-1", second_driver)
    second = runs.drivers["m-1"]
    await asyncio.sleep(0)

    first_ends.set()
    await first

    assert runs.drivers.get("m-1") is second
    await runs.close()
    assert second.cancelled()


class StopsOnRelease:
    """첫 갱신 태스크 (A) 는 취소된 뒤 테스트가 풀어 줄 때까지 멈춘다 — A 의 태스크가 끝나기 전에
    같은 id 의 B 가 뜬다. 그 뒤의 갱신 대기는 그냥 멈춘다."""

    def __init__(self) -> None:
        self.calls = 0
        self.stopping, self.release = asyncio.Event(), asyncio.Event()

    async def __call__(self, _delay: float) -> None:
        self.calls += 1
        if self.calls > 1:
            await asyncio.Event().wait()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.stopping.set()
            await self.release.wait()
            raise


class BlocksWhenAsked:
    """``block`` 이 서면 노드가 멈춘다 — 구동 중인 B."""

    def __init__(self) -> None:
        self.block = False

    async def invoke(self, node: Any, task: Any) -> TaskResult:
        if self.block:
            await asyncio.Event().wait()
        return TaskResult.completed(task, output={})


@pytest.mark.parametrize("make_store", STORES)
async def test_service_task_ending_after_a_same_id_restart_leaves_the_new_run_alone(make_store):
    store, sleep, runtime = make_store(), StopsOnRelease(), BlocksWhenAsked()
    submitter = RunSubmitter(
        runtime=runtime,
        manager=RunManager(store=store, lease=RunLease(owner="me", clock=Clock(), sleep=sleep)),
    )
    state = {"query": "q"}
    await submitter.start_service(SERVICE, state, run_id="svc", max_iterations=1)
    a_task = submitter.services["svc"]
    await sleep.stopping.wait()  # A 의 루프는 끝났고 (STOPPED) 태스크는 정리 중이다

    runtime.block = True
    b = await submitter.start_service(
        SERVICE, state, run_id="svc", resuming=True, lease_until=T0 + DEFAULT_RUN_LEASE_S
    )
    b_task = submitter.services["svc"]
    sleep.release.set()
    await asyncio.gather(a_task, return_exceptions=True)
    for _ in range(5):  # A 의 done-callback 이 돌 때까지 양보한다
        await asyncio.sleep(0)

    assert submitter.services.get("svc") is b_task
    assert submitter.manager.runs["svc"] is b
    assert b.status is RunStatus.RUNNING
    assert store.get("svc").lease_until != 0.0  # B 의 임대를 놓지 않았다
    b_task.cancel()
    await asyncio.gather(b_task, return_exceptions=True)


class FailingFirstRead(HeldReads):
    """첫 읽기만 저장소 오류로 끝난다 — 임대를 잃은 앞선 시도 A 의 읽기.

    임대를 잃으면 준비가 취소되므로 (#1065) A 의 읽기는 그 취소를 저장소 오류로 바꿔 올린다
    (드라이버가 취소를 자기 오류로 바꾸는 경우)."""

    async def aget_tuple(self, config: Any) -> Any:
        gate = asyncio.Event()
        self.gates.append(gate)
        try:
            await gate.wait()
        except asyncio.CancelledError:
            if gate is not self.gates[0]:
                raise
        if gate is self.gates[0]:
            raise AaestroError(
                category=ErrorCategory.STORAGE, code=ErrorCode.STOR_002, message="read failed"
            )
        return object()


@pytest.mark.parametrize("make_store", STORES)
async def test_resume_lost_lease_then_failing_read_leaves_the_newer_record_running(make_store):
    """임대를 잃은 A 의 읽기가 GRAPH_006 이 아닌 오류로 끝나도 드라이버가 B 의 running 기록을
    failed 로 덮지 않는다 — 덮으면 세 번째 재개가 끝난 기록을 가져가 B 와 함께 구동한다."""
    store, clock, reads = make_store(), Clock(), FailingFirstRead()
    store.upsert(_mission("failed"))
    sleep = ExpiresOnce(clock)
    runs = RunService(
        catalog=FakeCatalog({MISSION.metadata.name: MISSION}),  # type: ignore[arg-type]
        deployments=FakeDeployments({"dep-1": deployed(MISSION.metadata.name)}),  # type: ignore[arg-type]
        submitter=RunSubmitter(
            runtime=Echo(),
            manager=RunManager(store=store, lease=RunLease(owner="A", clock=clock, sleep=sleep)),
            checkpointer=reads,  # type: ignore[arg-type]
        ),
        store=store,
    )
    _renewals_fail(store)
    # resume 은 기록을 스레드에서 다시 읽고 돌아온다 (#996) — 그 사이 드라이버가 끝나
    # ``drivers`` 에서 빠질 수 있다 (임대가 곧바로 만료되는 대역)
    started = started_drivers(runs)

    await runs.resume("m-1")
    first = started[0]
    await reads.arrived(1)
    await sleep.expired.wait()
    await runs.resume("m-1")
    second = started[1]
    await reads.arrived(2)
    del store.renew
    reads.gates[0].set()
    (outcome,) = await asyncio.gather(first, return_exceptions=True)

    assert isinstance(outcome, AaestroError) and outcome.code == ErrorCode.GRAPH_006
    assert isinstance(outcome.__cause__, AaestroError)
    assert outcome.__cause__.code == ErrorCode.STOR_002
    found = store.get("m-1")
    assert (found.status, found.owner) == ("running", "A")
    assert store.reopen("m-1", "C", clock.now + DEFAULT_RUN_LEASE_S, now=clock.now) is False
    second.cancel()
    await asyncio.gather(second, return_exceptions=True)


async def test_close_cancels_a_superseded_driver_still_running():
    """같은 id 로 덮어써진 앞선 드라이버도 종료 대상이다 — 빠지면 종료 뒤에 깨어나 정리를 돈다."""
    runs, _ = _service(InMemoryRunStore())

    async def blocked() -> RunResult:
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    runs._drive("m-1", blocked)
    first = runs.drivers["m-1"]
    await asyncio.sleep(0)
    runs._drive("m-1", blocked)
    second = runs.drivers["m-1"]
    await asyncio.sleep(0)

    await runs.close()

    assert first.cancelled() and second.cancelled()
    assert runs.superseded == set()


@pytest.mark.parametrize("make_store", STORES)
async def test_a_failed_resume_cleanup_held_off_the_loop_leaves_a_newer_resume_running(make_store):
    """재개 준비가 실패해 임대를 놓은 뒤 failed 기록이 스레드에서 늦는 사이 (#996) 같은 프로세스의
    새 재개가 그 run 을 다시 가져간다 — 늦은 정리가 새 재개의 running 기록을 failed 로 덮지
    않는다."""
    store, clock, reads = make_store(), Clock(), FailingFirstRead()
    store.upsert(_mission("failed"))
    runs = _driving(store, "A", clock, reads)
    entered, held = threading.Event(), threading.Event()
    real_fail = runs._fail  # noqa: SLF001

    def late_fail(*args: Any) -> None:
        entered.set()
        held.wait(10)
        real_fail(*args)

    runs._fail = late_fail  # type: ignore[method-assign]  # noqa: SLF001
    started = started_drivers(runs)

    await runs.resume("m-1")
    first = started[0]
    await reads.arrived(1)
    reads.gates[0].set()
    assert await asyncio.to_thread(entered.wait, 10)
    await runs.resume("m-1")  # 앞선 시도가 놓은 임대를 다시 가져간다
    second = started[1]
    await reads.arrived(2)
    # 새 시도가 그 사이 끝나 결과를 남겼다 — 늦은 정리가 그 결과를 지우면 GET 이 state 를 잃는다
    newer = RunResult(
        run_id="m-1",
        graph=MISSION.metadata.name,
        mode=GraphMode.MISSION,
        status=RunStatus.COMPLETED,
    )
    runs._remember("m-1", newer)  # noqa: SLF001
    held.set()
    (outcome,) = await asyncio.gather(first, return_exceptions=True)

    assert isinstance(outcome, AaestroError) and outcome.code == ErrorCode.STOR_002
    found = store.get("m-1")
    assert (found.status, found.owner) == ("running", "A")
    assert found.lease_until > 0.0
    assert runs.results.get("m-1") is newer
    second.cancel()
    await asyncio.gather(second, return_exceptions=True)


class LaterReadsFail(HeldReads):
    """첫 읽기 (나중 재개 B) 는 선다 — 그 뒤의 읽기 (늦게 뜬 앞선 재개 A) 는 곧바로 오류다."""

    async def aget_tuple(self, config: Any) -> Any:
        if self.gates:
            raise AaestroError(
                category=ErrorCategory.STORAGE, code=ErrorCode.STOR_002, message="read failed"
            )
        return await super().aget_tuple(config)


@pytest.mark.parametrize("make_store", STORES)
async def test_a_resume_dispatched_after_a_newer_resume_took_the_run_leaves_it_running(make_store):
    """A 가 가져온 뒤 구동을 띄우기 전에 멈춘 사이 (루프 정지) 임대가 지나 B 가 다시 가져간다 —
    늦게 뜬 A 의 실패가 B 의 running 기록을 failed 로 덮지 않는다 (재개 횟수는 가져올 때 잰다)."""
    store, clock, reads = make_store(), Clock(), LaterReadsFail()
    store.upsert(_mission("failed"))  # 배포가 빈 옛 기록 — 재개가 가져온 뒤 배포를 채운다
    runs = _driving(store, "A", clock, reads)
    started = started_drivers(runs)
    entered, held = threading.Event(), threading.Event()
    real_pin = runs._pin  # noqa: SLF001

    def pin(*args: Any, **kwargs: Any) -> None:
        if not entered.is_set():  # A 의 것만 세운다 — 가져온 뒤 · 띄우기 전
            entered.set()
            held.wait(10)
        real_pin(*args, **kwargs)

    runs._pin = pin  # type: ignore[method-assign]  # noqa: SLF001

    a = asyncio.ensure_future(runs.resume("m-1"))
    try:
        assert await asyncio.to_thread(entered.wait, 10)
        clock.now = T0 + DEFAULT_RUN_LEASE_S + 1
        await runs.resume("m-1")  # B
        await reads.arrived(1)
    finally:
        held.set()
    await a
    b, late_a = started
    (outcome,) = await asyncio.gather(late_a, return_exceptions=True)

    assert isinstance(outcome, AaestroError) and outcome.code == ErrorCode.STOR_002
    found = store.get("m-1")
    assert found.status == "running"
    b.cancel()
    await asyncio.gather(b, return_exceptions=True)


class WatchedLock:
    """`_handover` 대역 — 다른 스레드가 쥔 동안 잡으려 하면 ``contended`` 가 선다."""

    def __init__(self) -> None:
        self.inner, self.contended = threading.Lock(), threading.Event()

    def __enter__(self) -> None:
        if not self.inner.acquire(blocking=False):
            self.contended.set()
            self.inner.acquire()

    def __exit__(self, *_exc: object) -> None:
        self.inner.release()


@pytest.mark.parametrize("make_store", STORES)
async def test_a_late_pin_does_not_revive_a_run_a_newer_resume_finished(make_store):
    """A 가 가져온 뒤 배포를 채우는 사이 (읽기와 쓰기 사이) 임대가 지나 같은 프로세스의 B 가 다시
    가져가 끝낸다 — A 가 읽어 둔 running 기록을 그대로 쓰면 끝난 run 이 되살아난다 (#996 리뷰)."""
    store = make_store()
    store.upsert(_mission("failed"))  # 배포가 빈 옛 기록 — 재개가 가져온 뒤 배포를 채운다
    runs, submitter = _service(store, owner="A")
    clock = submitter.manager.lease.clock
    lock = runs._handover = WatchedLock()  # type: ignore[assignment]  # noqa: SLF001
    entered, held, finished = threading.Event(), threading.Event(), threading.Event()
    real_upsert, real_reopen = store.upsert, store.reopen

    def upsert(record: RunRecord) -> bool:
        if record.deployment_id and not entered.is_set():  # A 의 배포 채우기 — 읽은 뒤 · 쓰기 전
            entered.set()
            held.wait(10)
        return real_upsert(record)

    def reopen(*args: Any, **kwargs: Any) -> bool:
        took = real_reopen(*args, **kwargs)
        if took and entered.is_set():  # B 가 가져가 끝까지 돈다 (구동은 대역이 줄인다)
            assert real_upsert(RunRecord(**{**store.get("m-1").__dict__, "status": "completed"}))
            finished.set()
        return took

    store.upsert, store.reopen = upsert, reopen  # type: ignore[method-assign]
    a = asyncio.ensure_future(runs.resume("m-1"))
    try:
        assert await asyncio.to_thread(entered.wait, 10)
        clock.now = T0 + DEFAULT_RUN_LEASE_S + 1
        b = asyncio.ensure_future(runs.resume("m-1"))
        # B 가 가져가 끝냈거나 (A 가 락 밖에서 쓴다) A 의 쓰기를 기다린다 (락 안에서 쓴다)
        await until(lambda: finished.is_set() or lock.contended.is_set())
    finally:
        held.set()
    await asyncio.gather(a, b)
    await asyncio.gather(*runs.drivers.values())

    assert store.get("m-1").status == "completed"
