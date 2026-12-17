"""A resumed run joins the node task its dead owner left running (#743).

임대를 잃은 소유자가 보낸 노드 태스크와 새 소유자의 재실행이 겹쳐 돌지 않아야 한다. 노드
task_id 는 (run, epoch, 입력 출처, 노드, 통과 수) 로 결정적이라 재개가 같은 id 를 보내고, agentd 의
(호출자, task_id) 합류가 둘을 한 실행으로 합친다.

원격은 진짜 합류 경로 (`AgentRuntime.run`) 다 — 실행기만 대역이다. "프로세스" 둘은 저장소와
checkpointer 를 공유하는 `RunSubmitter` 둘이고, 시간은 fake clock 이다 (06 — 실제 sleep 금지).
"""

from __future__ import annotations

import asyncio
import sqlite3
from dataclasses import replace
from typing import Any

import pytest
from langgraph.checkpoint.memory import MemorySaver

from aaestro.agentd.server import AgentRuntime
from aaestro.core.agent import TaskRequest, TaskResult
from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.orchestrator.builder import TASK_SCOPE_KEY, build_graph, node_task_id, task_scope
from aaestro.orchestrator.run import DEFAULT_RUN_LEASE_S, RunLease, RunManager
from aaestro.orchestrator.runstore import InMemoryRunStore, RunRecord, SqliteRunStore
from aaestro.orchestrator.submit import RunSubmitter
from tests.fixtures.topologies import make_mission, make_service

T0 = 1_000_000.0
EXPIRED = T0 + DEFAULT_RUN_LEASE_S + 1
MISSION = make_mission()
STORES = [InMemoryRunStore, SqliteRunStore]


class Clock:
    def __init__(self, now: float = T0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class Gate:
    """첫 갱신 주기만 테스트가 열어 준다 — 그 뒤 주기는 오지 않는다."""

    def __init__(self) -> None:
        self.opened = asyncio.Event()
        self.calls = 0

    async def __call__(self, _delay: float) -> None:
        self.calls += 1
        await (self.opened if self.calls == 1 else asyncio.Event()).wait()


async def never(_delay: float) -> None:
    await asyncio.Event().wait()


async def no_sleep(_delay: float) -> None:
    """idle backoff 를 즉시 통과시킨다."""


class Executor:
    """agentd 실행기 대역 — 실행을 세고, ``block`` 노드의 ``block_at`` 번째 실행에서 테스트가 풀
    때까지 멈춘다.

    끝난 결과는 키 (호출자, task_id) 로 쥔다 — 실행기의 완료 캐시와 같은 결이다 (성공 · 영구 실패).
    ``fail`` 노드는 처음 실행만 영구 실패한다.
    """

    def __init__(
        self, *, block: str | None = None, block_at: int = 1, fail: str | None = None
    ) -> None:
        self.block, self.block_at, self.fail = block, block_at, fail
        self.executions: list[tuple[str, str]] = []
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.done: dict[Any, TaskResult] = {}

    async def execute(self, task: TaskRequest) -> TaskResult:
        if task.key in self.done:
            return self.done[task.key]
        assert task.node_id is not None
        self.executions.append((task.node_id, task.task_id))
        if task.node_id == self.block and self.ran(task.node_id) == self.block_at:
            self.started.set()
            await self.release.wait()
        if task.node_id == self.fail and self.ran(task.node_id) == 1:
            result = TaskResult.failed(
                task,
                AaestroError(category=ErrorCategory.MODEL, code=ErrorCode.LLM_004, message="bad"),
            )
        else:
            result = TaskResult.completed(task, output={"plan": f"plan-{len(self.executions)}"})
        self.done[task.key] = result
        return result

    def ran(self, node_id: str) -> int:
        return sum(1 for node, _ in self.executions if node == node_id)


class Agentd:
    """노드 런타임 — 진짜 agentd 의 합류 경로를 부른다.

    호출자가 떠나도 서버 쪽 처리는 계속된다: HTTP 핸들러는 클라이언트가 끊었다고 취소되지 않는다
    (임대를 잃어도 원격 cancel 은 보내지 않는다).
    """

    def __init__(self, executor: Executor) -> None:
        self.agent = AgentRuntime(agent="any", executor=executor)
        self.sent: list[tuple[str, str]] = []
        self.handlers: list[asyncio.Future[TaskResult]] = []

    async def invoke(self, node: Any, task: TaskRequest) -> TaskResult:
        assert task.node_id is not None
        self.sent.append((task.node_id, task.task_id))
        handler = asyncio.ensure_future(self.agent.run(task))
        self.handlers.append(handler)
        return await asyncio.shield(handler)

    def ids(self, node_id: str) -> list[str]:
        return [task_id for node, task_id in self.sent if node == node_id]


def process(store: Any, agentd: Agentd, checkpointer: Any, owner: str, clock: Clock, sleep: Any):
    return RunSubmitter(
        runtime=agentd,
        manager=RunManager(store=store, lease=RunLease(owner=owner, clock=clock, sleep=sleep)),
        checkpointer=checkpointer,
    )


async def within(waiting: Any) -> None:
    """배선이 빠져 사건이 오지 않으면 매달리지 않고 실패한다."""
    async with asyncio.timeout(10):
        await waiting


async def until(predicate: Any) -> None:
    """이벤트 루프를 양보하며 조건을 기다린다 — 실제 시간은 흐르지 않는다."""
    for _ in range(200):
        if predicate():
            return
        await asyncio.sleep(0)
    raise AssertionError("condition not reached")


# --- 본 시나리오: 임대를 잃은 소유자의 노드에 재개가 합류한다 --------------------------------


@pytest.mark.parametrize("make_store", STORES)
async def test_a_resumed_mission_joins_the_node_its_dead_owner_left_running(make_store):
    store, clock, checkpointer = make_store(), Clock(), MemorySaver()
    executor = Executor(block="planner")
    agentd = Agentd(executor)
    gate = Gate()
    a = process(store, agentd, checkpointer, "A", clock, gate)
    b = process(store, agentd, checkpointer, "B", clock, never)

    driving = asyncio.create_task(a.submit(MISSION, {"query": "q"}, run_id="m-1"))
    await within(executor.started.wait())
    clock.now = EXPIRED  # A 는 다음 갱신 주기에 스스로 멈춘다 (만료 − margin 을 지났다)
    gate.opened.set()
    lost = await driving
    assert lost.error is not None and lost.error.code == ErrorCode.GRAPH_006

    assert store.reopen("m-1", "B", clock.now + DEFAULT_RUN_LEASE_S, now=clock.now)
    resuming = asyncio.create_task(
        b.resume(MISSION, "m-1", lease_until=clock.now + DEFAULT_RUN_LEASE_S)
    )
    await until(lambda: len(agentd.ids("planner")) == 2)
    executor.release.set()
    result = await resuming

    assert result.ok, result.error
    first, again = agentd.ids("planner")
    assert first == again
    assert executor.ran("planner") == 1
    assert executor.ran("researcher") == 1
    await asyncio.gather(*agentd.handlers)


SERVICE = make_service(
    state={"schema": "aaestro.graphs.schemas:ResearchState"},
    nodes=[
        {
            "id": "watcher",
            "agent": "agents/feed-watcher@0.1.0",
            "output_map": {"plan": "output.plan"},
        },
        {"id": "notifier", "agent": "agents/notifier@0.1.0"},
    ],
)


@pytest.mark.parametrize("make_store", STORES)
async def test_a_claimed_service_run_joins_the_iteration_its_dead_owner_left_running(make_store):
    """A 의 회차 0 이 실패하고 같은 입력의 재시도 (회차 1, 시도 1) 도중 A 가 임대를 잃는다 — B 는
    기록의 (출처, 시도) 로 같은 id 를 내 그 실행에 합류한다."""
    store, clock, checkpointer = make_store(), Clock(), MemorySaver()
    executor = Executor(fail="watcher", block="watcher", block_at=2)
    agentd = Agentd(executor)
    gate = Gate()
    a = process(store, agentd, checkpointer, "A", clock, gate)
    b = process(store, agentd, checkpointer, "B", clock, never)

    await a.start_service(SERVICE, {"query": "q"}, run_id="svc", sleep=no_sleep)
    await within(executor.started.wait())
    record = store.get("svc")
    # 시작 **전에** 남긴 값이다 — 남기지 않으면 기록은 acquire 의 (−1, 0) 이다
    assert (record.iteration, record.origin_iteration, record.origin_attempt) == (1, -1, 1)
    clock.now = EXPIRED
    gate.opened.set()
    await asyncio.gather(*a.services.values())
    assert a.manager.runs["svc"].lease_lost

    resumed = await b.resume_service(SERVICE, "svc", max_iterations=3, sleep=no_sleep)
    await until(lambda: len(agentd.ids("watcher")) == 3)
    executor.release.set()
    await asyncio.gather(*b.services.values())

    failed, retried, again = agentd.ids("watcher")
    assert failed != retried == again
    assert executor.ran("watcher") == 2
    # B 는 회차 2 를 끝까지 돌았다 — 회차 1 은 A 의 것으로 실패 처리됐다
    assert (resumed.iteration, resumed.failure_streak) == (3, 0)
    assert resumed.state["plan"] == "plan-2"
    await asyncio.gather(*agentd.handlers)


# --- 보조: 새 id 가 필요한 재개 · 재시도 ------------------------------------------------


@pytest.mark.parametrize("make_store", STORES)
async def test_reopening_a_failed_mission_runs_the_failed_node_again(make_store):
    """끝난 run 의 재개는 epoch 를 올린다 — 같은 id 면 완료 캐시의 영구 실패를 그대로 돌려받는다."""
    store, clock, checkpointer = make_store(), Clock(), MemorySaver()
    executor = Executor(fail="planner")
    agentd = Agentd(executor)
    a = process(store, agentd, checkpointer, "A", clock, never)

    failed = await a.submit(MISSION, {"query": "q"}, run_id="m-1")
    assert not failed.ok and store.get("m-1").status == "failed"
    assert store.reopen("m-1", "A", clock.now + DEFAULT_RUN_LEASE_S, now=clock.now)
    assert store.get("m-1").epoch == 1
    result = await a.resume(MISSION, "m-1", lease_until=clock.now + DEFAULT_RUN_LEASE_S)

    assert result.ok, result.error
    first, again = agentd.ids("planner")
    assert first != again
    assert executor.ran("planner") == 2


@pytest.mark.parametrize("make_store", STORES)
async def test_a_service_iteration_retried_after_a_failure_gets_new_task_ids(make_store):
    """같은 입력의 재시도는 시도 수가 올라 새 id 다 — 옛 실패 결과에 합류하지 않는다."""
    store, clock, checkpointer = make_store(), Clock(), MemorySaver()
    executor = Executor(fail="watcher")
    agentd = Agentd(executor)
    a = process(store, agentd, checkpointer, "A", clock, never)

    handle = await a.start_service(
        SERVICE, {"query": "q"}, run_id="svc", max_iterations=3, sleep=no_sleep
    )
    await asyncio.gather(*a.services.values())

    failed, retried, next_input = agentd.ids("watcher")
    assert len({failed, retried, next_input}) == 3
    assert executor.ran("watcher") == 3
    assert handle.failure_streak == 0
    record = store.get("svc")
    # 마지막 회차 (2) 는 회차 1 의 출력을 처음 받은 입력이다
    assert (record.origin_iteration, record.origin_attempt) == (1, 0)


class TakenAfterFailure(InMemoryRunStore):
    """실패한 회차 뒤 다음 회차를 열기 전에 다른 프로세스가 run 을 가져간다 — 실패를 겪은 소유자가
    다음 경계에서 기록을 읽는 순간 (drain 확인) 이다. 가져가며 쓴 임대는 이미 만료라 B 가 곧바로
    claim 할 수 있다."""

    def __init__(self, failed: Any, clock: Clock) -> None:
        super().__init__()
        self.failed, self.clock, self.taken = failed, clock, False

    def get(self, run_id: str) -> RunRecord | None:
        if not self.taken and self.failed():
            self.taken = True
            self.clock.now = EXPIRED
            assert self.claim(run_id, "X", EXPIRED, now=EXPIRED)
        return super().get(run_id)


async def test_a_retry_lost_before_its_iteration_starts_is_resumed_with_a_new_task_id():
    """실패 뒤 다음 시도를 기록하기 전에 임대를 잃으면 재개가 실패한 시도의 id 로 캐시된 실패를
    받는다 — 다음 시도는 실패를 겪은 자리에서 기록한다."""
    clock, checkpointer = Clock(), MemorySaver()
    executor = Executor(fail="watcher")
    agentd = Agentd(executor)
    store = TakenAfterFailure(lambda: executor.ran("watcher") == 1, clock)
    a = process(store, agentd, checkpointer, "A", clock, never)
    b = process(store, agentd, checkpointer, "B", clock, never)

    await a.start_service(SERVICE, {"query": "q"}, run_id="svc", sleep=no_sleep)
    async with asyncio.timeout(10):
        await asyncio.gather(*a.services.values())
    assert a.manager.runs["svc"].lease_lost
    record = store.get("svc")
    assert (record.origin_iteration, record.origin_attempt) == (-1, 1)

    resumed = await b.resume_service(SERVICE, "svc", max_iterations=2, sleep=no_sleep)
    async with asyncio.timeout(10):
        await asyncio.gather(*b.services.values())

    failed, retried = agentd.ids("watcher")
    assert failed != retried
    assert executor.ran("watcher") == 2
    assert (resumed.iteration, resumed.failure_streak) == (2, 0)


class AlwaysFails(Executor):
    """모든 실행이 영구 실패한다 — 실패 연속이 쌓이는 것을 본다."""

    async def execute(self, task: TaskRequest) -> TaskResult:
        assert task.node_id is not None
        self.executions.append((task.node_id, task.task_id))
        return TaskResult.failed(
            task, AaestroError(category=ErrorCategory.MODEL, code=ErrorCode.LLM_004, message="bad")
        )


async def test_a_claimed_service_run_keeps_the_failure_streak_of_its_dead_owner():
    """A 가 실패 하나를 쌓고 임대를 잃으면 B 는 그 연속을 잇는다 (#1045)."""
    clock, checkpointer = Clock(), MemorySaver()
    executor = AlwaysFails()
    agentd = Agentd(executor)
    store = TakenAfterFailure(lambda: executor.ran("watcher") == 1, clock)
    a = process(store, agentd, checkpointer, "A", clock, never)
    b = process(store, agentd, checkpointer, "B", clock, never)

    await a.start_service(SERVICE, {"query": "q"}, run_id="svc", sleep=no_sleep)
    async with asyncio.timeout(10):
        await asyncio.gather(*a.services.values())
    assert store.get("svc").failure_streak == 1

    resumed = await b.resume_service(SERVICE, "svc", sleep=no_sleep)
    async with asyncio.timeout(10):
        await asyncio.gather(*b.services.values())

    limit = SERVICE.spec.service.max_failure_streak
    assert resumed.status.value == "halted"
    # A 의 실패 하나 + B 의 (limit − 1) 번 — 0 부터 셌다면 limit 번이다
    assert executor.ran("watcher") == limit
    assert resumed.failure_streak == limit


class LateWriteBeforeClaim(TakenAfterFailure):
    """B 가 기록을 읽은 뒤 claim 하기 전에, 소유자가 기록을 한 번 더 쓴다 (실패 연속이 바뀐다)."""

    def claim(self, run_id: str, owner: str, until: float, *, now: float) -> bool:
        if owner == "B" and self.taken:
            self._records[run_id] = replace(self._records[run_id], failure_streak=3)
        return super().claim(run_id, owner, until, now=now)


async def test_a_claimed_service_run_continues_the_streak_recorded_at_claim_time():
    """읽기와 claim 사이에 기록이 바뀌면 재개는 claim 시점의 값을 잇는다 (#1045)."""
    clock, checkpointer = Clock(), MemorySaver()
    executor = AlwaysFails()
    agentd = Agentd(executor)
    store = LateWriteBeforeClaim(lambda: executor.ran("watcher") == 1, clock)
    a = process(store, agentd, checkpointer, "A", clock, never)
    b = process(store, agentd, checkpointer, "B", clock, never)

    await a.start_service(SERVICE, {"query": "q"}, run_id="svc", sleep=no_sleep)
    async with asyncio.timeout(10):
        await asyncio.gather(*a.services.values())
    assert store.get("svc").failure_streak == 1

    resumed = await b.resume_service(SERVICE, "svc", sleep=no_sleep)
    async with asyncio.timeout(10):
        await asyncio.gather(*b.services.values())

    limit = SERVICE.spec.service.max_failure_streak
    assert resumed.status.value == "halted"
    # 기록은 3 이었다 — A 의 1 + B 의 (limit − 3) 번. 낡은 1 을 이었다면 limit 번이다
    assert executor.ran("watcher") == 1 + limit - 3


async def test_a_resumed_halted_run_counts_failures_from_zero():
    """halted 뒤의 명시적 재개는 실패 연속을 0 부터 센다."""
    clock, checkpointer = Clock(), MemorySaver()
    executor = AlwaysFails()
    sub = RunSubmitter(
        runtime=Agentd(executor),
        manager=RunManager(store=InMemoryRunStore(), lease=RunLease(owner="A", clock=clock)),
        checkpointer=checkpointer,
    )
    halted = await sub.start_service(SERVICE, {"query": "q"}, run_id="svc", sleep=no_sleep)
    async with asyncio.timeout(10):
        await asyncio.gather(*sub.services.values())
    limit = SERVICE.spec.service.max_failure_streak
    assert halted.status.value == "halted" and executor.ran("watcher") == limit

    resumed = await sub.resume_service(SERVICE, "svc", sleep=no_sleep)
    async with asyncio.timeout(10):
        await asyncio.gather(*sub.services.values())

    assert executor.ran("watcher") == 2 * limit
    assert resumed.failure_streak == limit


# --- 키 유도 ---------------------------------------------------------------------------


def test_the_same_node_pass_gets_the_same_task_id():
    assert node_task_id("r", task_scope("x", 0), "n", 0) == node_task_id(
        "r", task_scope("x", 0), "n", 0
    )


@pytest.mark.parametrize(
    "other",
    [
        ("r2", task_scope("x", 0), "n", 0),
        ("r", task_scope("y", 0), "n", 0),
        ("r", task_scope("x", 1), "n", 0),
        ("r", task_scope("x", 0, "0:0"), "n", 0),
        ("r", task_scope("x", 0, "-1:1"), "n", 0),
        ("r", task_scope("x", 0), "m", 0),
        ("r", task_scope("x", 0), "n", 1),
    ],
    ids=["run", "nonce", "epoch", "origin", "attempt", "node", "pass"],
)
def test_each_part_of_the_key_changes_the_task_id(other):
    assert node_task_id("r", task_scope("x", 0), "n", 0) != node_task_id(*other)


class Echo:
    def __init__(self) -> None:
        self.seen: list[str] = []

    async def invoke(self, node: Any, task: TaskRequest) -> TaskResult:
        self.seen.append(task.task_id)
        return TaskResult.completed(task, output={})


async def test_a_graph_node_derives_its_task_id_from_the_scope_the_driver_passes():
    echo = Echo()
    graph = build_graph(MISSION, echo)
    config = {"configurable": {TASK_SCOPE_KEY: task_scope("x", 3, "o")}}
    await graph.ainvoke({"query": "q", "_run_id": "r"}, config)

    assert echo.seen[0] == node_task_id("r", task_scope("x", 3, "o"), "planner", 0)


async def test_graph_runs_without_a_driver_scope_never_share_task_ids():
    """구동기 밖의 직접 ainvoke (``_run_id`` · 범위 없음) 는 서로 합류하지 않는다."""
    echo = Echo()
    for _ in range(2):
        await build_graph(MISSION, echo).ainvoke({"query": "q"})

    assert len(set(echo.seen)) == len(echo.seen) == 4


# --- run nonce — 같은 run id 를 다시 쓰는 run 은 앞선 결과에 합류하지 않는다 -----------------


async def test_a_reused_run_id_without_a_store_runs_its_nodes_again():
    """CLI 두 번 · 저장소 없음 · 같은 run id · 다른 입력 — 두 번째 run 이 첫 run 의 완료 결과를
    받으면 안 된다 (qa 재현)."""
    executor = Executor()
    agentd = Agentd(executor)
    for query in ("first", "second"):
        submitter = RunSubmitter(runtime=agentd, manager=RunManager(), checkpointer=MemorySaver())
        result = await submitter.submit(MISSION, {"query": query}, run_id="nightly")
        assert result.ok, result.error

    first, second = agentd.ids("planner")
    assert first != second
    assert executor.ran("planner") == 2


@pytest.mark.parametrize("make_store", STORES)
async def test_a_reused_run_id_after_the_store_was_reset_runs_its_nodes_again(make_store):
    executor = Executor()
    agentd = Agentd(executor)
    for query in ("first", "second"):
        a = process(make_store(), agentd, MemorySaver(), "A", Clock(), never)
        result = await a.submit(MISSION, {"query": query}, run_id="nightly")
        assert result.ok, result.error

    first, second = agentd.ids("planner")
    assert first != second
    assert executor.ran("planner") == 2


async def test_a_resume_without_a_store_keeps_the_nonce_and_reruns_the_failed_node():
    """저장소가 없으면 이 프로세스의 앞선 핸들이 기록이다 — 같은 nonce, epoch 는 오른다."""
    executor = Executor(fail="planner")
    agentd = Agentd(executor)
    submitter = RunSubmitter(runtime=agentd, manager=RunManager(), checkpointer=MemorySaver())

    assert not (await submitter.submit(MISSION, {"query": "q"}, run_id="m-1")).ok
    nonce = submitter.manager.runs["m-1"].nonce
    result = await submitter.resume(MISSION, "m-1")

    assert result.ok, result.error
    assert submitter.manager.runs["m-1"].nonce == nonce
    assert executor.ran("planner") == 2


@pytest.mark.parametrize("make_store", STORES)
async def test_an_old_mission_record_gets_a_nonce_on_reopen_that_later_resumes_keep(make_store):
    store, clock, checkpointer = make_store(), Clock(), MemorySaver()
    executor = Executor(fail="planner")
    agentd = Agentd(executor)
    a = process(store, agentd, checkpointer, "A", clock, never)
    assert not (await a.submit(MISSION, {"query": "q"}, run_id="m-1")).ok
    _forget_nonce(store, "m-1")

    assert store.reopen("m-1", "A", T0 + 30, now=T0)
    assert (await a.resume(MISSION, "m-1", lease_until=T0 + 30)).ok
    nonce = store.get("m-1").nonce
    assert nonce
    assert store.reopen("m-1", "A", T0 + 30, now=T0)
    await a.resume(MISSION, "m-1", lease_until=T0 + 30)

    assert store.get("m-1").nonce == nonce
    assert a.manager.runs["m-1"].nonce == nonce


@pytest.mark.parametrize("make_store", STORES)
async def test_an_old_service_record_gets_a_nonce_on_claim_that_the_next_owner_keeps(make_store):
    store, clock, checkpointer = make_store(), Clock(), MemorySaver()
    executor = Executor(block="watcher", block_at=2)
    agentd = Agentd(executor)
    a = process(store, agentd, checkpointer, "A", clock, never)
    await a.start_service(SERVICE, {"query": "q"}, run_id="svc", max_iterations=1, sleep=no_sleep)
    await within(asyncio.gather(*a.services.values()))
    _forget_nonce(store, "svc")
    store.upsert(
        RunRecord(
            run_id="svc", graph=SERVICE.metadata.name, mode="service", status="running", owner="A"
        )
    )
    assert store.renew("svc", "A", T0)

    clock.now = EXPIRED
    b = process(store, agentd, checkpointer, "B", clock, Gate())
    await b.resume_service(SERVICE, "svc", sleep=no_sleep)
    await within(executor.started.wait())
    nonce = store.get("svc").nonce
    assert nonce and b.manager.runs["svc"].nonce == nonce

    # B 가 죽은 뒤 C 가 가져가면 같은 nonce · 같은 회차 출처로 B 의 실행에 합류한다
    clock.now = EXPIRED + DEFAULT_RUN_LEASE_S + 1
    c = process(store, agentd, checkpointer, "C", clock, never)
    await c.resume_service(SERVICE, "svc", max_iterations=3, sleep=no_sleep)
    await until(lambda: len(agentd.ids("watcher")) == 3)
    executor.release.set()
    await within(asyncio.gather(*c.services.values()))

    assert store.get("svc").nonce == nonce
    assert agentd.ids("watcher")[1] == agentd.ids("watcher")[2]
    assert executor.ran("watcher") == 2
    for task in [*b.services.values()]:
        task.cancel()
    await asyncio.gather(*b.services.values(), *agentd.handlers, return_exceptions=True)


def _forget_nonce(store: Any, run_id: str) -> None:
    """nonce 열이 생기기 전의 기록으로 되돌린다."""
    if isinstance(store, SqliteRunStore):
        store._conn.execute("UPDATE runs SET nonce = '' WHERE run_id = ?", (run_id,))  # noqa: SLF001
    else:
        record = store.get(run_id)
        store._records[run_id] = RunRecord(**{**record.__dict__, "nonce": ""})  # noqa: SLF001


# --- 저장소 ---------------------------------------------------------------------------


def _mission(status: str, **fields: Any) -> RunRecord:
    return RunRecord(run_id="m-1", graph="g", mode="mission", status=status, **fields)


@pytest.mark.parametrize("make_store", STORES)
def test_reopen_raises_the_epoch_only_for_an_ended_run(make_store):
    store = make_store()
    store.upsert(_mission("running", owner="dead", lease_until=T0))

    assert store.reopen("m-1", "B", T0 + 30, now=T0 + 1)
    assert store.get("m-1").epoch == 0  # 죽은 소유자의 run — 그 실행에 합류해야 한다

    store.upsert(_mission("failed", owner="B"))
    assert store.reopen("m-1", "C", T0 + 30, now=T0 + 1)
    assert store.get("m-1").epoch == 1


@pytest.mark.parametrize("make_store", STORES)
def test_writers_do_not_move_the_epoch_but_record_the_origin(make_store):
    store = make_store()
    store.upsert(_mission("failed", owner="A"))
    assert store.reopen("m-1", "A", T0 + 30, now=T0)

    store.upsert(_mission("running", owner="A", epoch=0, origin_iteration=4, origin_attempt=2))

    record = store.get("m-1")
    assert (record.epoch, record.origin_iteration, record.origin_attempt) == (1, 4, 2)


def test_an_old_database_reads_the_new_columns_as_defaults(tmp_path):
    path = tmp_path / "runs.db"
    with sqlite3.connect(path) as old:
        old.execute(
            "CREATE TABLE runs (run_id TEXT PRIMARY KEY, graph TEXT NOT NULL, "
            "mode TEXT NOT NULL, status TEXT NOT NULL, iteration INTEGER NOT NULL DEFAULT 0, "
            "failure_streak INTEGER NOT NULL DEFAULT 0, drain INTEGER NOT NULL DEFAULT 0, "
            "updated_at TEXT NOT NULL)"
        )
        old.execute(
            "INSERT INTO runs VALUES (?,?,?,?,?,?,?,?)",
            ("m-1", "g", "mission", "failed", 0, 0, 0, "t"),
        )

    reader = SqliteRunStore(path=path, read_only=True)
    record = reader.get("m-1")
    assert (record.epoch, record.origin_iteration, record.origin_attempt) == (0, -1, 0)
    reader.close()

    store = SqliteRunStore(path=path)
    assert store.reopen("m-1", "A", T0 + 30, now=T0)
    assert store.get("m-1").epoch == 1
    store.close()
