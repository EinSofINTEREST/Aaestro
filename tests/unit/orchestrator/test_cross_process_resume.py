"""Resuming a run this process did not start.

`RunStore` 의 docstring 은 "Where run records live so other processes can reach
them" 이라고 말하는데, **읽는 쪽이 없었다** — `RunManager.get` 이 in-process
dict 만 봐서 재시작을 넘는 재개가 `NF_001` 로 실패했다 (#186).

01 은 "프로세스/호스트 재시작 시 마지막 iteration 에서 재개" 를 규정한다.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

import httpx
import pytest
from langgraph.checkpoint.memory import MemorySaver

from aaestro.core.agent import TaskResult
from aaestro.core.errors import AaestroError, ErrorCode
from aaestro.orchestrator.control import create_app
from aaestro.orchestrator.run import GraphMode, RunManager, RunStatus
from aaestro.orchestrator.runstore import RunRecord, SqliteRunStore
from aaestro.orchestrator.submit import RunSubmitter
from tests.fixtures.topologies import make_service


class EchoRuntime:
    """노드를 빈 출력으로 완료시키는 runtime 대역."""

    def __init__(self) -> None:
        self.invoked: list[str] = []

    async def invoke(self, node: Any, task: Any) -> TaskResult:
        self.invoked.append(task.run_id)
        return TaskResult.completed(task, output={})


async def no_sleep(_delay: float) -> None:
    """idle backoff 를 즉시 통과시킨다 — 06 은 실제 sleep 을 금지한다."""


@pytest.fixture
def store_path(tmp_path):
    """두 프로세스가 공유하는 저장소 파일."""
    return str(tmp_path / "runs.db")


def halted_record(run_id: str = "svc", *, iteration: int = 5) -> RunRecord:
    return RunRecord(
        run_id=run_id,
        graph="feed-monitor",
        mode="service",
        status=str(RunStatus.HALTED),
        iteration=iteration,
    )


def restarted(store_path: str) -> RunSubmitter:
    """재시작된 프로세스 — 같은 저장소를 여는 **새** 매니저."""
    return RunSubmitter(
        runtime=EchoRuntime(),
        manager=RunManager(store=SqliteRunStore(path=store_path)),
        checkpointer=MemorySaver(),
    )


def test_a_run_from_another_process_is_found(store_path):
    """#186 — 이 조회가 없어 재시작을 넘는 재개가 전부 NF_001 이었다."""
    SqliteRunStore(path=store_path).upsert(halted_record())

    handle = restarted(store_path).manager.get("svc")

    assert handle.run_id == "svc"
    assert handle.status is RunStatus.HALTED
    assert handle.iteration == 5


def test_an_unknown_run_still_fails(store_path):
    """저장소를 봐도 없으면 없는 것이다 — 조용히 빈 핸들을 만들면 안 된다."""
    with pytest.raises(AaestroError) as excinfo:
        restarted(store_path).manager.get("absent")

    assert excinfo.value.code == ErrorCode.NF_001


def test_a_restored_run_does_not_consume_a_slot(store_path):
    """죽은 프로세스의 run 이 active 로 잡히면 동시 실행 상한을 잠식한다."""
    SqliteRunStore(path=store_path).upsert(
        RunRecord(
            run_id="live", graph="feed-monitor", mode="service", status=str(RunStatus.RUNNING)
        )
    )
    manager = restarted(store_path).manager

    manager.get("live")

    assert manager.active(GraphMode.SERVICE) == 0


def test_a_drain_request_survives_the_restart(store_path):
    """정지 요청이 재시작에서 지워지면 운영자가 다시 눌러야 한다."""
    store = SqliteRunStore(path=store_path)
    store.upsert(halted_record("draining"))
    store.request_drain("draining")

    handle = restarted(store_path).manager.get("draining")

    assert handle.drain_requested


def test_manager_without_a_store_is_unchanged(tmp_path):
    """저장소를 안 물린 배선은 그대로 동작해야 한다."""
    with pytest.raises(AaestroError) as excinfo:
        RunManager().get("svc")

    assert excinfo.value.code == ErrorCode.NF_001


class PlansThenFails:
    """watcher 가 처음 몇 회차는 plan 을 남기고, 그 뒤로는 실패한다 — halted 로 가는 run."""

    def __init__(self, succeed: int) -> None:
        self.succeed = succeed
        self.calls = 0

    async def invoke(self, node: Any, task: Any) -> TaskResult:
        self.calls += 1
        if self.calls > self.succeed:
            raise AaestroError(category="graph", code="GRAPH_002", message="watcher down")
        return TaskResult.completed(task, output={"plan": f"plan-{self.calls}"})


# 필수 필드(query)가 있는 state — 빈 state 로 재개하면 GRAPH_003 으로 거부된다
REQUIRED_STATE = {"schema": "aaestro.graphs.schemas:ResearchState"}
NODES = [
    {"id": "watcher", "agent": "agents/feed-watcher@0.1.0", "output_map": {"plan": "output.plan"}},
    {"id": "notifier", "agent": "agents/notifier@0.1.0"},
]


def accumulating_service() -> Any:
    """회차마다 plan 을 state 에 남기는 상주 그래프."""
    return make_service(state=REQUIRED_STATE, nodes=NODES)


def process(store_path: str, runtime: Any, checkpointer: Any) -> RunSubmitter:
    """저장소와 **외부** checkpointer 를 공유하는 프로세스 하나."""
    return RunSubmitter(
        runtime=runtime,
        manager=RunManager(store=SqliteRunStore(path=store_path)),
        checkpointer=checkpointer,
    )


async def halted_elsewhere(store_path: str, checkpointer: Any) -> Any:
    """다른 프로세스가 두 회차를 성공한 뒤 실패를 거듭해 halted 로 멈춘 run."""
    topology = accumulating_service()
    first = process(store_path, PlansThenFails(succeed=2), checkpointer)
    handle = await first.start_service(topology, {"query": "q"}, run_id="svc", sleep=no_sleep)
    await first.services[handle.run_id]
    assert handle.status is RunStatus.HALTED
    return topology, handle


async def test_service_resume_continues_past_the_restart(store_path):
    """01 — 재시작 뒤 마지막 iteration **다음**부터, 그 iteration 의 state 로 이어간다 (#310)."""
    checkpointer = MemorySaver()
    topology, halted = await halted_elsewhere(store_path, checkpointer)
    restarted_process = process(store_path, EchoRuntime(), checkpointer)

    handle = await restarted_process.resume_service(
        topology, "svc", max_iterations=halted.iteration + 1, sleep=no_sleep
    )
    await restarted_process.services[handle.run_id]

    # 실패한 회차를 다시 돌리면 부수효과가 겹친다
    assert handle.iteration == halted.iteration + 1
    # 필수 필드와 누적이 checkpoint 에서 왔다 — 빈 state 였다면 GRAPH_003 으로 거부됐다
    assert handle.state["query"] == "q"
    assert handle.state["plan"] == "plan-2"


async def test_a_completed_last_iteration_hands_over_its_output(store_path):
    checkpointer = MemorySaver()
    topology = accumulating_service()
    first = process(store_path, PlansThenFails(succeed=3), checkpointer)
    handle = await first.start_service(
        topology, {"query": "q"}, run_id="svc", max_iterations=3, sleep=no_sleep
    )
    await first.services[handle.run_id]

    state = await first._iteration_state(topology, handle)

    assert state["plan"] == "plan-3"


async def test_a_run_that_left_no_checkpoint_cannot_resume(store_path):
    """이어갈 state 가 없는데 빈 state 로 시작하면 누적이 조용히 사라진다."""
    SqliteRunStore(path=store_path).upsert(halted_record(iteration=5))

    with pytest.raises(AaestroError) as excinfo:
        await restarted(store_path).resume_service(make_service(), "svc", max_iterations=6)

    assert excinfo.value.code == ErrorCode.STOR_002


async def test_resume_still_refuses_a_run_that_is_not_halted(store_path):
    """살아있는 run 을 재개하면 같은 iteration 을 두 벌이 돈다 — 임대가 살아 있는 run (#662)."""
    SqliteRunStore(path=store_path).upsert(
        RunRecord(
            run_id="live",
            graph="feed-monitor",
            mode="service",
            status=str(RunStatus.RUNNING),
            owner="elsewhere",
            lease_until=time.time() + 3600,
        )
    )

    with pytest.raises(AaestroError) as excinfo:
        await restarted(store_path).resume_service(make_service(), "live", max_iterations=1)

    assert excinfo.value.code == ErrorCode.GRAPH_006


# --- #830: 라우터 (조건 edge 평가) 예외로 실패한 회차는 노드 예외와 같이 실패로 본다 ---

ROUTER_FIELDS = {
    "fields": {"query": {"type": "string"}, "mode": {"type": "string"}, "plan": {"type": "string"}}
}
ROUTER_NODES = [
    {
        "id": "watcher",
        "agent": "agents/feed-watcher@0.1.0",
        "output_map": {"mode": "output.mode", "plan": "output.plan"},
    },
    {"id": "notifier", "agent": "agents/notifier@0.1.0"},
]
ROUTE_TO_NOTIFIER = {"from": "watcher", "to": "notifier", "condition": 'state.mode == "a"'}
ROUTE_TO_END = {"from": "watcher", "to": "END", "condition": 'state.mode == "b"'}
ROUTER_OLD_INPUT = {"query": "q", "plan": "P-old", "mode": "x"}


def router_service(*edges: dict[str, Any]) -> Any:
    return make_service(
        state=ROUTER_FIELDS,
        nodes=ROUTER_NODES,
        edges=[{"from": "START", "to": "watcher"}, *edges, {"from": "notifier", "to": "END"}],
    )


class FixedOutput:
    """watcher 가 정해진 출력을 내거나 (output=None 이면) 노드 예외로 실패한다."""

    def __init__(self, output: dict[str, Any] | None) -> None:
        self.output = output

    async def invoke(self, node: Any, task: Any) -> TaskResult:
        if node.id != "watcher":
            return TaskResult.completed(task, output={})
        if self.output is None:
            raise AaestroError(category="graph", code="GRAPH_002", message="watcher down")
        return TaskResult.completed(task, output=self.output)


def boom(_state: Any) -> bool:
    raise RuntimeError("condition blew up")


async def failed_iteration(
    store_path: str, topology: Any, output: dict[str, Any] | None
) -> tuple[RunSubmitter, Any]:
    checkpointer = MemorySaver()
    submitter = process(store_path, FixedOutput(output), checkpointer)
    handle = await submitter.start_service(
        topology, ROUTER_OLD_INPUT, run_id="svc", max_iterations=1, sleep=no_sleep
    )
    await submitter.services[handle.run_id]
    return submitter, handle


ROUTER_FAILURES = {
    "no_edge_matched": (
        router_service(ROUTE_TO_NOTIFIER, ROUTE_TO_END),
        {"mode": "c", "plan": "P-new"},
    ),
    "max_iterations": (
        router_service(
            {
                "from": "watcher",
                "to": "watcher",
                "condition": 'state.mode == "a"',
                "max_iterations": 1,
            },
            ROUTE_TO_END,
        ),
        {"mode": "a", "plan": "P-new"},
    ),
}


@pytest.mark.parametrize("case", sorted(ROUTER_FAILURES))
async def test_resume_point_router_failure_reuses_the_iteration_input(store_path, case):
    topology, output = ROUTER_FAILURES[case]
    submitter, handle = await failed_iteration(store_path, topology, output)

    state, boundary, _ = await submitter._resume_point(topology, handle)

    assert state["plan"] == "P-old"  # 실패한 회차의 부분 출력 (P-new) 이 아니다
    assert boundary is None


async def test_resume_point_condition_function_raising_reuses_the_iteration_input(
    store_path, monkeypatch
):
    monkeypatch.setattr("aaestro.graphs.conditions.has_new_items", boom)
    topology = make_service(
        state=ROUTER_FIELDS,
        nodes=ROUTER_NODES,
        edges=[
            {"from": "START", "to": "watcher"},
            {
                "from": "watcher",
                "to": "notifier",
                "condition": "aaestro.graphs.conditions:has_new_items",
            },
            {"from": "watcher", "to": "END", "condition": "aaestro.graphs.conditions:idle"},
            {"from": "notifier", "to": "END"},
        ],
    )
    submitter, handle = await failed_iteration(store_path, topology, {"mode": "a", "plan": "P-new"})

    state, boundary, _ = await submitter._resume_point(topology, handle)

    assert state["plan"] == "P-old"
    assert boundary is None


async def test_resume_point_node_exception_reuses_the_iteration_input(store_path):
    topology = router_service(ROUTE_TO_NOTIFIER, ROUTE_TO_END)
    submitter, handle = await failed_iteration(store_path, topology, None)

    state, boundary, _ = await submitter._resume_point(topology, handle)

    assert state["plan"] == "P-old"
    assert boundary is None


async def test_resume_point_completed_iteration_keeps_output_and_boundary(store_path):
    topology = router_service(ROUTE_TO_NOTIFIER, ROUTE_TO_END)
    submitter, handle = await failed_iteration(store_path, topology, {"mode": "b", "plan": "P-new"})

    state, boundary, _ = await submitter._resume_point(topology, handle)

    assert state["plan"] == "P-new"
    assert boundary == 0


class SiblingNeverFinishes(FixedOutput):
    """classifier 가 끝나지 않는다 — watcher 의 라우터 예외가 그 형제를 취소한다."""

    async def invoke(self, node: Any, task: Any) -> TaskResult:
        if node.id == "classifier":
            await asyncio.Event().wait()
        return await super().invoke(node, task)


async def test_resume_point_router_failure_with_unfinished_sibling_reuses_the_iteration_input(
    store_path,
):
    """동작 고정 — #830 회귀 가드가 아니다 (옛 판정에서도 통과한다).

    next 가 비지 않으면 service 재개는 원래부터 회차 입력 경로로 갔다. 라우터가 실패한 watcher 는
    next 에서 빠지고, 취소된 classifier 만 next 에 남는 snapshot 에서 그 동작을 고정한다.
    """
    topology = make_service(
        state=ROUTER_FIELDS,
        nodes=[*ROUTER_NODES, {"id": "classifier", "agent": "agents/classifier@0.1.0"}],
        edges=[
            {"from": "START", "to": "watcher"},
            {"from": "START", "to": "classifier"},
            ROUTE_TO_NOTIFIER,
            ROUTE_TO_END,
            {"from": "classifier", "to": "END"},
            {"from": "notifier", "to": "END"},
        ],
    )
    checkpointer = MemorySaver()
    submitter = process(
        store_path, SiblingNeverFinishes({"mode": "c", "plan": "P-new"}), checkpointer
    )
    handle = await submitter.start_service(
        topology, ROUTER_OLD_INPUT, run_id="svc", max_iterations=1, sleep=no_sleep
    )
    await submitter.services[handle.run_id]

    state, boundary, _ = await submitter._resume_point(topology, handle)

    assert state["plan"] == "P-old"  # 끝난 회차로 보지 않고 같은 입력으로 다시 돈다
    assert boundary is None


class RecordsWatcherInput:
    """watcher 가 받은 plan 입력을 기록하고 정상 완료한다 — 재개 회차가 받은 입력을 직접 본다."""

    def __init__(self) -> None:
        self.plans: list[Any] = []

    async def invoke(self, node: Any, task: Any) -> TaskResult:
        if node.id == "watcher":
            self.plans.append(task.input.get("plan"))
            return TaskResult.completed(task, output={"mode": "b", "plan": "P-resumed"})
        return TaskResult.completed(task, output={})


async def test_resume_service_after_router_failure_feeds_the_iteration_input(store_path):
    watcher_with_input = {**ROUTER_NODES[0], "input_map": {"plan": "state.plan"}}
    topology = make_service(
        state=ROUTER_FIELDS,
        nodes=[watcher_with_input, ROUTER_NODES[1]],
        edges=[
            {"from": "START", "to": "watcher"},
            ROUTE_TO_NOTIFIER,
            ROUTE_TO_END,
            {"from": "notifier", "to": "END"},
        ],
        service={
            "idle": {"min_delay_s": 30, "max_delay_s": 600},
            "max_failure_streak": 1,
        },
    )
    checkpointer = MemorySaver()
    first = process(store_path, FixedOutput({"mode": "c", "plan": "P-new"}), checkpointer)
    handle = await first.start_service(topology, ROUTER_OLD_INPUT, run_id="svc", sleep=no_sleep)
    await first.services[handle.run_id]
    assert handle.status is RunStatus.HALTED  # 라우터 예외 한 번이 실제로 run 을 정지시켰다
    runtime = RecordsWatcherInput()

    second = process(store_path, runtime, checkpointer)
    resumed = await second.resume_service(
        topology, "svc", max_iterations=handle.iteration + 1, sleep=no_sleep
    )
    await second.services[resumed.run_id]

    assert runtime.plans == ["P-old"]  # 실패한 회차의 부분 출력 (P-new) 이 아니라 그 입력


# --- 제출 주체를 잇는 재개 (#1080) ------------------------------------------------


async def channel_halted(store_path: str, checkpointer: Any) -> Any:
    topology = accumulating_service()
    first = process(store_path, PlansThenFails(succeed=2), checkpointer)
    handle = await first.start_service(
        topology, {"query": "q"}, run_id="svc", sleep=no_sleep, submitted_by="channel"
    )
    await first.services[handle.run_id]
    assert handle.status is RunStatus.HALTED
    return topology, first


@pytest.mark.parametrize("where", ["restarted", "same-process"])
async def test_a_halted_channel_service_resumes_as_a_channel_run(store_path, where):
    """halted 재개는 새 id 의 첫 기록을 쓴다 — 거기에 원래 제출 주체가 실려야 채널이 잇는다."""
    checkpointer = MemorySaver()
    topology, first = await channel_halted(store_path, checkpointer)
    resumer = first if where == "same-process" else process(store_path, EchoRuntime(), checkpointer)
    if where == "same-process":
        resumer.runtime = EchoRuntime()

    handle = await resumer.resume_service(
        topology, "svc", max_iterations=handle_limit(store_path), sleep=no_sleep
    )
    await resumer.services[handle.run_id]

    assert handle.run_id != "svc"
    store = SqliteRunStore(path=store_path)
    try:
        assert store.get(handle.run_id).submitted_by == "channel"
        app = create_app(store, token="control", channel_token="channel")
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://cp"
        ) as c:
            response = await c.get(
                f"/v1/runs/{handle.run_id}", headers={"authorization": "Bearer channel"}
            )
        assert response.status_code == 200, response.text
    finally:
        store.close()


@pytest.mark.parametrize("where", ["restarted", "same-process"])
async def test_a_halted_session_service_resumes_under_the_same_session(store_path, where):
    """halted 재개의 새 id 첫 기록이 세션을 잇지 않으면 세션이 그 run 을 잃는다 (#1164)."""
    checkpointer = MemorySaver()
    topology = accumulating_service()
    first = process(store_path, PlansThenFails(succeed=2), checkpointer)
    halted = await first.start_service(
        topology, {"query": "q"}, run_id="svc", sleep=no_sleep, session_id="sess-1"
    )
    await first.services[halted.run_id]
    assert halted.status is RunStatus.HALTED
    resumer = first if where == "same-process" else process(store_path, EchoRuntime(), checkpointer)
    resumer.runtime = EchoRuntime()

    handle = await resumer.resume_service(
        topology, "svc", max_iterations=handle_limit(store_path), sleep=no_sleep
    )
    await resumer.services[handle.run_id]

    assert handle.run_id != "svc"
    store = SqliteRunStore(path=store_path)
    try:
        assert store.get("svc").session_id == "sess-1"
        assert store.get(handle.run_id).session_id == "sess-1"
    finally:
        store.close()


def handle_limit(store_path: str) -> int:
    store = SqliteRunStore(path=store_path)
    try:
        return store.get("svc").iteration + 1
    finally:
        store.close()
