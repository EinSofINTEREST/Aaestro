"""Unit tests for run submission.

컨테이너 없이 검증한다 — 이 계층의 계약은 슬롯 관리와 결과 확정이지
노드 실행 그 자체가 아니다.
"""

from __future__ import annotations

import asyncio

import pytest
from langgraph.checkpoint.memory import MemorySaver

from aaestro.core.agent import TaskResult
from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.core.topology import GraphMode
from aaestro.orchestrator.run import RunLease, RunManager, RunStatus
from aaestro.orchestrator.runstore import InMemoryRunStore, RunRecord
from aaestro.orchestrator.submit import RunSubmitter, seed_state
from tests.fixtures.topologies import make_mission, make_service


class ScriptedRuntime:
    """노드별 출력을 스크립트하는 런타임 대역."""

    def __init__(self, outputs: dict[str, dict] | None = None) -> None:
        self._outputs = outputs or {}
        self.invoked: list[str] = []

    async def invoke(self, node, task):
        self.invoked.append(node.id)
        return TaskResult.completed(task, output=self._outputs.get(node.id, {}))


class FailOnceRuntime(ScriptedRuntime):
    """지정한 노드가 첫 호출에서만 실패한다 — 재개가 어디서 잇는지 본다."""

    def __init__(self, failing: str) -> None:
        super().__init__()
        self._failing = failing

    async def invoke(self, node, task):
        self.invoked.append(node.id)
        if node.id == self._failing and self.invoked.count(node.id) == 1:
            raise AaestroError(category=ErrorCategory.GRAPH, code="GRAPH_002", message="flaky")
        return TaskResult.completed(task, output={})


class RecordingRuntime:
    """노드가 받은 태스크의 추적 정보를 기록하는 런타임 대역."""

    def __init__(self) -> None:
        self.tasks: list[tuple[str, str, str]] = []

    async def invoke(self, node, task):
        self.tasks.append((node.id, task.run_id, task.trace.trace_id))
        return TaskResult.completed(task, output={})


class FailingRuntime:
    """항상 실패하는 런타임 대역."""

    def __init__(self, code: ErrorCode = ErrorCode.GRAPH_002) -> None:
        self._code = code

    async def invoke(self, node, task):
        raise AaestroError(category=ErrorCategory.GRAPH, code=self._code, message="node failed")


def submitter(runtime=None, **overrides) -> RunSubmitter:
    return RunSubmitter(
        runtime=runtime or ScriptedRuntime(),
        checkpointer=overrides.pop("checkpointer", MemorySaver()),
        **overrides,
    )


# --- mission run ---------------------------------------------------------------


async def test_mission_run_reaches_the_end():
    runtime = ScriptedRuntime({"planner": {"plan": "p"}, "researcher": {"findings": ["f"]}})
    submit = submitter(runtime)

    result = await submit.submit(make_mission(), {"query": "q"})

    assert result.ok
    assert result.status is RunStatus.COMPLETED
    assert runtime.invoked == ["planner", "researcher"]


async def test_only_declared_output_keys_are_merged():
    """노드가 state 전체를 덮어쓰는 패턴은 금지된다 — output_map 에 선언된
    키만 병합된다 (04 State Schema)."""
    runtime = ScriptedRuntime({"planner": {"plan": "three steps", "sneaky": "x"}})

    result = await submitter(runtime).submit(make_mission(), {"query": "q"})

    # fixture 토폴로지는 output_map 을 선언하지 않으므로 아무것도 병합되지 않는다
    assert "sneaky" not in result.state
    assert result.state["query"] == "q"


async def test_declared_output_map_merges_into_state():
    """output_map 을 선언하면 그 키가 state 에 실린다."""
    nodes = [
        {
            "id": "planner",
            "agent": "agents/planner@0.1.0",
            "output_map": {"plan": "output.plan"},
        },
    ]
    topology = make_mission(
        nodes=nodes,
        edges=[{"from": "START", "to": "planner"}, {"from": "planner", "to": "END"}],
    )
    runtime = ScriptedRuntime({"planner": {"plan": "three steps"}})

    result = await submitter(runtime).submit(topology, {"query": "q"})

    assert result.state["plan"] == "three steps"


async def test_run_id_can_be_supplied():
    """재개하려면 호출자가 run_id 를 알아야 한다."""
    result = await submitter().submit(make_mission(), {"query": "q"}, run_id="run-fixed")

    assert result.run_id == "run-fixed"


async def test_generated_run_ids_are_unique():
    submit = submitter()

    first = await submit.submit(make_mission(), {"query": "q"})
    second = await submit.submit(make_mission(), {"query": "q"})

    assert first.run_id != second.run_id


# --- 실패 경로 ------------------------------------------------------------------


async def test_node_failure_produces_a_failed_result():
    """실패를 예외로 흘리면 호출자가 슬롯 상태를 알 수 없다."""
    result = await submitter(FailingRuntime()).submit(make_mission(), {"query": "q"})

    assert not result.ok
    assert result.status is RunStatus.FAILED
    assert result.error is not None


async def test_failure_carries_the_error_code():
    result = await submitter(FailingRuntime()).submit(make_mission(), {"query": "q"})

    assert result.error is not None
    assert result.error.code == "GRAPH_002"


# --- 슬롯 관리 ------------------------------------------------------------------


async def test_completed_run_releases_its_slot():
    submit = submitter()

    result = await submit.submit(make_mission(), {"query": "q"})

    assert submit.manager.runs[result.run_id].status is RunStatus.COMPLETED
    assert submit.manager.active(GraphMode.MISSION) == 0


async def test_failed_run_also_releases_its_slot():
    """예외 경로에서 놓치면 슬롯이 영원히 점유된 채 남는다."""
    submit = submitter(FailingRuntime())

    result = await submit.submit(make_mission(), {"query": "q"})

    assert submit.manager.active(GraphMode.MISSION) == 0
    assert submit.manager.runs[result.run_id].status is RunStatus.FAILED


async def test_released_status_is_not_left_as_running():
    """handle.status 를 그대로 반납하면 모든 run 이 running 으로 남아 거짓말한다."""
    submit = submitter(FailingRuntime())

    result = await submit.submit(make_mission(), {"query": "q"})

    assert submit.manager.runs[result.run_id].status is not RunStatus.RUNNING


# --- 모드 규칙 ------------------------------------------------------------------


async def test_service_graph_cannot_be_submitted_for_completion():
    """상주 그래프는 완주 개념이 없다."""
    with pytest.raises(AaestroError) as exc_info:
        await submitter().submit(make_service(), {})

    assert exc_info.value.code == "GRAPH_001"


# --- 재개 ----------------------------------------------------------------------


async def test_resume_without_a_checkpointer_is_rejected():
    """조용히 처음부터 다시 돌면 부수효과가 두 번 일어난다."""
    submit = submitter(checkpointer=None)

    with pytest.raises(AaestroError) as exc_info:
        await submit.resume(make_mission(), "run-1")

    assert exc_info.value.code == "STOR_002"


async def test_resume_without_a_checkpoint_is_rejected():
    """이어갈 지점이 없으면 입력 없는 실행이 빈 결과로 "성공" 해 보인다."""
    submit = submitter()

    with pytest.raises(AaestroError) as exc_info:
        await submit.resume(make_mission(), "run-never-started")

    assert exc_info.value.code == "STOR_002"
    assert submit.manager.runs == {}


async def test_resume_continues_from_the_failed_node():
    """완료된 노드가 다시 돌면 그 부수효과가 두 번 일어난다 (#309)."""
    runtime = FailOnceRuntime(failing="researcher")
    submit = submitter(runtime)
    failed = await submit.submit(make_mission(), {"query": "q"}, run_id="run-resume")
    assert not failed.ok

    result = await submit.resume(make_mission(), "run-resume")

    assert result.ok
    assert result.run_id == "run-resume"
    assert runtime.invoked == ["planner", "researcher", "researcher"]
    # 예약 채널은 checkpoint 에서 온다 — 재개가 다시 주입하지 않아도 run 이 이어진다
    assert result.state["_run_id"] == "run-resume"


async def test_resuming_a_running_run_is_a_conflict():
    """같은 thread 를 두 실행이 이어 쓰면 checkpoint 가 뒤엉킨다."""
    submit = submitter()
    submit.manager.acquire(make_mission(), run_id="run-live")

    with pytest.raises(AaestroError) as exc_info:
        await submit.resume(make_mission(), "run-live")

    assert exc_info.value.code == "GRAPH_006"


async def test_a_new_submission_cannot_reuse_a_finished_run_id():
    """끝난 run 의 id 로 새로 제출하면 옛 checkpoint 위에 새 실행이 얹힌다 — 재개만 연다."""
    submit = submitter()
    await submit.submit(make_mission(), {"query": "q"}, run_id="run-done")

    with pytest.raises(AaestroError) as exc_info:
        await submit.submit(make_mission(), {"query": "q"}, run_id="run-done")

    assert exc_info.value.code == "GRAPH_006"


# --- #830: 라우터 예외로 실패한 mission run 의 재개 ---------------------------------

ROUTER_STATE = {"fields": {"query": {"type": "string"}, "mode": {"type": "string"}}}
ROUTER_NODES = [
    {"id": "watcher", "agent": "agents/feed-watcher@0.1.0", "output_map": {"mode": "output.mode"}},
    {"id": "notifier", "agent": "agents/notifier@0.1.0"},
]
CONDITION_EDGE = {
    "from": "watcher",
    "to": "notifier",
    "condition": "aaestro.graphs.conditions:has_new_items",
}


def router_topology(*, declared: bool):
    """watcher 의 조건 edge 가 선언식 (일치 없음 → GRAPH_001) 또는 함수 ref 인 mission."""
    edges = [
        {"from": "START", "to": "watcher"},
        {"from": "watcher", "to": "notifier", "condition": 'state.mode == "a"'}
        if declared
        else CONDITION_EDGE,
        {"from": "notifier", "to": "END"},
    ]
    return make_mission(state=ROUTER_STATE, nodes=ROUTER_NODES, edges=edges)


def raise_runtime_error(state):
    raise RuntimeError("router boom")


def raise_graph_004(state):
    raise AaestroError(category=ErrorCategory.GRAPH, code=ErrorCode.GRAPH_004, message="loop")


@pytest.mark.parametrize(
    ("declared", "router"),
    [(True, None), (False, raise_graph_004), (False, raise_runtime_error)],
    ids=["no-edge-matched", "condition-raises-graph-004", "condition-raises-runtime-error"],
)
@pytest.mark.parametrize("with_store", [False, True], ids=["no-store", "store-and-lease"])
async def test_resume_after_router_failure_fails_without_rerunning_nodes(
    monkeypatch, declared, router, with_store
):
    if router is not None:
        monkeypatch.setattr("aaestro.graphs.conditions.has_new_items", router)
    topology = router_topology(declared=declared)
    runtime = ScriptedRuntime({"watcher": {"mode": "c"}})
    # 저장소가 있으면 운영 경로 (`leased`) 로 돈다
    manager = RunManager(store=InMemoryRunStore()) if with_store else None
    submit = submitter(runtime, **({"manager": manager} if manager else {}))
    run_id = f"run-router-{declared}-{router and router.__name__}"
    failed = await submit.submit(topology, {"query": "q"}, run_id=run_id)
    assert failed.status is RunStatus.FAILED
    calls = len(runtime.invoked)

    result = await submit.resume(topology, run_id)

    assert result.status is RunStatus.FAILED
    # checkpoint 의 task.error 는 문자열이라 원래 코드는 복원되지 않는다 — GRAPH_002 로 통일
    assert result.error.code == ErrorCode.GRAPH_002
    assert result.error.details["node_id"] == "watcher"
    assert len(runtime.invoked) == calls  # 노드를 다시 돌리지 않았다
    assert submit.manager.runs[run_id].status is RunStatus.FAILED


async def test_resume_losing_the_lease_during_the_routing_check_is_refused_not_a_node_failure():
    # 라우팅 실패 확인은 임대 안에서 한다 — 그 사이 남이 가져가면 GRAPH_006 이다 (GRAPH_002 아님)
    topology = router_topology(declared=True)
    checkpointer = MemorySaver()
    store = InMemoryRunStore()
    runtime = ScriptedRuntime({"watcher": {"mode": "c"}})
    first = submitter(runtime, checkpointer=checkpointer, manager=RunManager(store=store))
    failed = await first.submit(topology, {"query": "q"}, run_id="run-router-lease")
    assert failed.status is RunStatus.FAILED

    original = checkpointer.aget_tuple
    reads = 0

    async def stolen(config):
        nonlocal reads
        reads += 1
        # upsert 는 소유자를 못 바꾼다 — 기록을 직접 바꾼다
        if reads == 2:  # 첫 읽기는 resume 의 checkpoint 확인, 둘째가 구동 안의 라우팅 확인이다
            record = store.get("run-router-lease")
            store._records[record.run_id] = RunRecord(
                **{**record.__dict__, "owner": "someone-else"}
            )
        # 양보하는 checkpointer (sqlite · postgres I/O) 를 흉내 낸다 — 코드가 보장하는 양보 아님.
        # 임대 갱신 태스크는 work 가 처음 양보할 때 돌아 소유자가 바뀐 것을 본다
        await asyncio.sleep(0)
        return await original(config)

    checkpointer.aget_tuple = stolen
    lease = RunLease(owner="B")
    until = lease.clock() + lease.duration_s
    assert store.reopen("run-router-lease", "B", until, now=lease.clock())  # B 가 재개를 가져왔다
    second = submitter(
        runtime, checkpointer=checkpointer, manager=RunManager(store=store, lease=lease)
    )

    result = await second.resume(topology, "run-router-lease", lease_until=until)

    assert result.status is RunStatus.FAILED
    assert result.error.code == ErrorCode.GRAPH_006


async def test_resume_losing_the_lease_before_a_non_yielding_routing_check_is_refused():
    # 양보 없는 checkpointer (MemorySaver) — holder 가 돌기 전의 라우팅 실패도 GRAPH_006 (#872)
    topology = router_topology(declared=True)
    checkpointer = MemorySaver()
    store = InMemoryRunStore()
    runtime = ScriptedRuntime({"watcher": {"mode": "c"}})
    first = submitter(runtime, checkpointer=checkpointer, manager=RunManager(store=store))
    failed = await first.submit(topology, {"query": "q"}, run_id="run-router-still")
    assert failed.status is RunStatus.FAILED

    original = checkpointer.aget_tuple
    reads = 0

    async def stolen(config):
        nonlocal reads
        reads += 1
        if reads == 2:  # 구동 안의 라우팅 확인 — 양보 없이 소유자를 바꾼다
            record = store.get("run-router-still")
            store._records[record.run_id] = RunRecord(
                **{**record.__dict__, "owner": "someone-else"}
            )
        return await original(config)

    checkpointer.aget_tuple = stolen
    lease = RunLease(owner="B")
    until = lease.clock() + lease.duration_s
    assert store.reopen("run-router-still", "B", until, now=lease.clock())
    second = submitter(
        runtime, checkpointer=checkpointer, manager=RunManager(store=store, lease=lease)
    )

    result = await second.resume(topology, "run-router-still", lease_until=until)

    assert result.status is RunStatus.FAILED
    assert result.error.code == ErrorCode.GRAPH_006


class StealThenFailRuntime:
    """노드가 실패하기 직전에 다른 소유자가 임대를 가져간다 — 다음 갱신 (margin_s) 전이다."""

    def __init__(self, store: InMemoryRunStore, run_id: str) -> None:
        self._store = store
        self._run_id = run_id

    async def invoke(self, node, task):
        record = self._store.get(self._run_id)
        self._store._records[self._run_id] = RunRecord(
            **{**record.__dict__, "owner": "someone-else"}
        )
        raise AaestroError(category=ErrorCategory.GRAPH, code=ErrorCode.GRAPH_002, message="x")


async def _never(_seconds: float) -> None:
    await asyncio.Event().wait()  # 갱신은 첫 한 번뿐 — 다음 주기가 오지 않는다


@pytest.mark.parametrize("lost", [True, False], ids=["lease-taken", "lease-held"])
async def test_node_failure_reports_graph_006_only_when_the_lease_was_taken(lost):
    store = InMemoryRunStore()
    runtime = StealThenFailRuntime(store, "run-node-lease") if lost else FailingRuntime()
    manager = RunManager(store=store, lease=RunLease(owner="A", sleep=_never))

    result = await submitter(runtime, manager=manager).submit(
        make_mission(), {"query": "q"}, run_id="run-node-lease"
    )

    assert result.status is RunStatus.FAILED
    assert result.error.code == (ErrorCode.GRAPH_006 if lost else ErrorCode.GRAPH_002)


class SiblingCancelledRuntime(ScriptedRuntime):
    """classifier 의 첫 호출이 끝나지 않는다 — watcher 의 라우터 예외가 그 형제를 취소한다."""

    async def invoke(self, node, task):
        if node.id == "classifier" and "classifier" not in self.invoked:
            self.invoked.append(node.id)
            await asyncio.Event().wait()
        return await super().invoke(node, task)


async def test_resume_after_router_failure_with_unfinished_sibling_fails():
    # 라우터가 실패한 watcher 는 next 에서 빠지고, 취소된 형제 classifier 만 next 에 남는다
    topology = make_mission(
        state=ROUTER_STATE,
        nodes=[*ROUTER_NODES, {"id": "classifier", "agent": "agents/classifier@0.1.0"}],
        edges=[
            {"from": "START", "to": "watcher"},
            {"from": "START", "to": "classifier"},
            {"from": "watcher", "to": "notifier", "condition": 'state.mode == "a"'},
            {"from": "classifier", "to": "END"},
            {"from": "notifier", "to": "END"},
        ],
    )
    runtime = SiblingCancelledRuntime({"watcher": {"mode": "c"}})
    submit = submitter(runtime)
    failed = await submit.submit(topology, {"query": "q"}, run_id="run-router-fan-out")
    assert failed.status is RunStatus.FAILED
    assert failed.error.code == ErrorCode.GRAPH_001

    result = await submit.resume(topology, "run-router-fan-out")

    # 형제만 다시 돌고 라우팅되지 않은 watcher 갈래를 버린 채 완료하지 않는다
    assert result.status is RunStatus.FAILED
    assert result.error.code == ErrorCode.GRAPH_002
    assert result.error.details["node_id"] == "watcher"
    assert runtime.invoked.count("classifier") == 1


async def test_resume_after_node_failure_with_finished_sibling_retries_the_node():
    # 노드 예외의 watcher 는 next 에 남고, 끝난 형제 classifier 는 error="" 로 tasks 에 남는다
    topology = make_mission(
        state=ROUTER_STATE,
        nodes=[
            {"id": "watcher", "agent": "agents/feed-watcher@0.1.0"},
            {"id": "classifier", "agent": "agents/classifier@0.1.0"},
        ],
        edges=[
            {"from": "START", "to": "watcher"},
            {"from": "START", "to": "classifier"},
            {"from": "watcher", "to": "END"},
            {"from": "classifier", "to": "END"},
        ],
    )
    runtime = FailOnceRuntime("watcher")
    submit = submitter(runtime)
    failed = await submit.submit(topology, {"query": "q"}, run_id="run-node-fan-out")
    assert failed.status is RunStatus.FAILED

    result = await submit.resume(topology, "run-node-fan-out")

    # 끝난 형제를 라우터 실패로 오인해 GRAPH_002 로 거절하지 않는다
    assert result.status is RunStatus.COMPLETED
    assert runtime.invoked.count("watcher") == 2
    assert runtime.invoked.count("classifier") == 1


async def test_submit_wraps_unexpected_graph_exception_as_internal_failure(monkeypatch):
    class ExplodingGraph:
        async def ainvoke(self, *args, **kwargs):
            raise RuntimeError("router boom")

    monkeypatch.setattr("aaestro.orchestrator.submit.build_graph", lambda *a, **k: ExplodingGraph())

    result = await submitter(ScriptedRuntime()).submit(
        make_mission(), {"query": "q"}, run_id="run-router-boom"
    )

    assert result.status is RunStatus.FAILED
    assert result.error.code == ErrorCode.INTERNAL_001
    assert isinstance(result.error.__cause__, RuntimeError)


# --- run 추적 정보 전파 ---------------------------------------------------------


async def test_nodes_receive_the_actual_run_id():
    """예약 채널을 주입하지 않으면 노드 태스크가 run-unknown 으로 실행되어,
    run_id 하나로 전 계층 로그를 잇는다는 05 의 추적 전제가 깨진다."""
    runtime = RecordingRuntime()

    result = await submitter(runtime).submit(make_mission(), {"query": "q"}, run_id="run-actual")

    assert runtime.tasks
    assert all(run_id == result.run_id for _, run_id, _ in runtime.tasks)


async def test_nodes_receive_a_trace_id():
    runtime = RecordingRuntime()

    await submitter(runtime).submit(make_mission(), {"query": "q"}, run_id="run-traced")

    assert all(trace_id == "run-traced" for _, _, trace_id in runtime.tasks)


def test_seed_state_populates_the_reserved_channels():
    seeded = seed_state({"query": "q"}, run_id="run-1")

    assert seeded["_run_id"] == "run-1"
    assert seeded["_trace_id"] == "run-1"
    assert seeded["query"] == "q"


def test_seed_state_accepts_a_distinct_trace_id():
    """A2A 로 이어지는 trace 는 run 과 다른 id 를 가질 수 있다."""
    seeded = seed_state({}, run_id="run-1", trace_id="trace-9")

    assert seeded["_trace_id"] == "trace-9"


def test_seed_state_does_not_mutate_the_caller_state():
    original = {"query": "q"}

    seed_state(original, run_id="run-1")

    assert original == {"query": "q"}


# --- 초기 state 사전 검증 ------------------------------------------------------


async def test_missing_required_state_is_rejected_before_any_node():
    """검증 없이 제출하면 필수 필드 누락이 첫 노드 실행에서야 드러난다 —
    그때는 이미 슬롯을 점유하고 컨테이너를 호출한 뒤다."""
    runtime = ScriptedRuntime()
    submit = submitter(runtime)

    with pytest.raises(AaestroError) as exc_info:
        await submit.submit(make_mission(), {})

    assert exc_info.value.code == "GRAPH_003"
    assert runtime.invoked == []


async def test_rejected_submission_does_not_consume_a_slot():
    submit = submitter()

    with pytest.raises(AaestroError):
        await submit.submit(make_mission(), {})

    assert submit.manager.active(GraphMode.MISSION) == 0


async def test_rejection_names_the_offending_field():
    """어느 필드가 왜 틀렸는지 알려주지 않으면 운영자가 고칠 수 없다."""
    with pytest.raises(AaestroError) as exc_info:
        await submitter().submit(make_mission(), {})

    fields = [e["field"] for e in exc_info.value.details["errors"]]
    assert "query" in fields


async def test_wrong_type_is_also_rejected():
    with pytest.raises(AaestroError) as exc_info:
        await submitter().submit(make_mission(), {"query": "q", "needs_research": "yes-ish"})

    fields = [e["field"] for e in exc_info.value.details["errors"]]
    assert "needs_research" in fields


async def test_valid_state_still_completes():
    runtime = ScriptedRuntime()

    result = await submitter(runtime).submit(make_mission(), {"query": "q"})

    assert result.ok
    assert runtime.invoked


async def test_reserved_channels_survive_pre_validation():
    """validate_state 의 결과를 쓰면 예약 채널이 사라져 추적이 깨진다 —
    검증만 하고 원본을 그대로 넘겨야 한다 (#71 회귀 방지)."""
    runtime = RecordingRuntime()

    await submitter(runtime).submit(make_mission(), {"query": "q"}, run_id="rid-kept")

    assert all(run_id == "rid-kept" for _, run_id, _ in runtime.tasks)


async def test_mode_violation_wins_over_state_problems():
    """service 그래프에 state 문제가 겹치면 진짜 원인(mode 위반)이 가려진다.

    운영자는 "state 를 채우면 되겠구나" 로 오해하고 시간을 버린다.
    """
    from aaestro.core.topology import GraphTopology
    from tests.fixtures.topologies import service_dict

    topology = GraphTopology.model_validate(
        service_dict(state={"schema": "aaestro.graphs.schemas:ResearchState"})
    )

    with pytest.raises(AaestroError) as exc_info:
        await submitter().submit(topology, {})

    assert exc_info.value.code == "GRAPH_001"


# --- 로그 필드 (#412) -----------------------------------------------------------


@pytest.mark.parametrize(
    ("code", "expected"),
    [(ErrorCode.GRAPH_003, "planner->researcher"), (ErrorCode.GRAPH_002, None)],
)
async def test_the_failure_log_names_the_edge_only_for_condition_failures(code, expected):
    from structlog.testing import capture_logs

    class Raising:
        async def invoke(self, node, task):
            raise AaestroError(
                category=ErrorCategory.GRAPH,
                code=code,
                message="x",
                details={"from": "planner", "to": "researcher"},
            )

    with capture_logs() as logs:
        await submitter(Raising()).submit(make_mission(), {"query": "q"})

    failed = next(entry for entry in logs if entry["event"] == "graph run failed")
    assert failed.get("edge") == expected


async def test_mission_run_fails_with_graph_003_when_import_condition_raises(monkeypatch):
    def boom(state):
        raise RuntimeError("boom")

    monkeypatch.setattr("aaestro.graphs.conditions.boom", boom, raising=False)
    topology = make_mission(
        nodes=[
            {"id": "planner", "agent": "agents/planner@0.1.0"},
            {"id": "researcher", "agent": "agents/researcher@0.1.0"},
        ],
        edges=[
            {"from": "START", "to": "planner"},
            {"from": "planner", "to": "researcher", "condition": "aaestro.graphs.conditions:boom"},
            {"from": "planner", "to": "END"},
            {"from": "researcher", "to": "END"},
        ],
    )

    result = await submitter(ScriptedRuntime()).submit(topology, {"query": "q"})

    assert result.status is RunStatus.FAILED
    assert result.error.code == ErrorCode.GRAPH_003
    assert result.error.details["from"] == "planner"
    assert result.error.details["to"] == "researcher"


# --- #845: 병렬 노드의 같은 키 쓰기 — superstep 병합 실패는 GRAPH_003 ----------------------
# 배포 검증은 조건 없는 fan-out 을 거절한다 (#313) — 검증 밖에서 만든 그래프
# (그 검증 전의 run 등) 의 실행 · 재개가 타입 없는 예외로 죽지 않는지 본다

SAME_KEY_STATE = {"fields": {"query": {"type": "string"}, "plan": {"type": "string"}}}
SAME_KEY_NODES = [
    {"id": "watcher", "agent": "agents/feed-watcher@0.1.0", "output_map": {"plan": "output.plan"}},
    {"id": "notifier", "agent": "agents/notifier@0.1.0", "output_map": {"plan": "output.plan"}},
]
SAME_KEY_EDGES = [
    {"from": "START", "to": "watcher"},
    {"from": "START", "to": "notifier"},
    {"from": "watcher", "to": "END"},
    {"from": "notifier", "to": "END"},
]


class SecretPlanRuntime:
    """두 노드가 같은 키에 서로 다른 값을 쓴다 — 값이 에러에 실리면 안 된다."""

    async def invoke(self, node, task):
        return TaskResult.completed(task, output={"plan": f"secret-{node.id}"})


def assert_merge_failure(err: AaestroError) -> None:
    assert err.code == ErrorCode.GRAPH_003
    assert err.category is ErrorCategory.GRAPH
    assert not err.retryable
    assert type(err.__cause__).__name__ == "InvalidUpdateError"  # 원인 체인 보존
    assert err.details["cause"] == "InvalidUpdateError"
    assert "secret" not in repr(err.details)
    assert "secret" not in err.message


@pytest.mark.parametrize("with_store", [False, True], ids=["no-store", "store-and-lease"])
async def test_parallel_same_key_write_fails_with_graph_003_and_so_does_the_resume(with_store):
    topology = make_mission(state=SAME_KEY_STATE, nodes=SAME_KEY_NODES, edges=SAME_KEY_EDGES)
    manager = RunManager(store=InMemoryRunStore()) if with_store else None
    submit = submitter(SecretPlanRuntime(), **({"manager": manager} if manager else {}))

    failed = await submit.submit(topology, {"query": "q"}, run_id="run-same-key")

    assert failed.status is RunStatus.FAILED
    assert_merge_failure(failed.error)

    resumed = await submit.resume(topology, "run-same-key")

    assert resumed.status is RunStatus.FAILED
    assert_merge_failure(resumed.error)


async def test_parallel_same_key_service_iteration_and_resume_fail_with_graph_003():
    topology = make_service(
        state=SAME_KEY_STATE,
        nodes=SAME_KEY_NODES,
        edges=SAME_KEY_EDGES,
        service={"idle": {"min_delay_s": 1, "max_delay_s": 2}, "max_failure_streak": 1},
    )
    submit = submitter(SecretPlanRuntime(), manager=RunManager(store=InMemoryRunStore()))
    handle = await submit.start_service(topology, {"query": "q"}, run_id="svc-same-key")
    await submit.services[handle.run_id]

    assert handle.status is RunStatus.HALTED
    assert_merge_failure(handle.error.__cause__)

    with pytest.raises(AaestroError) as exc_info:
        await submit.resume_service(topology, "svc-same-key", max_iterations=1)

    assert_merge_failure(exc_info.value)


async def test_parallel_same_key_service_checkpoint_listing_and_fork_fail_with_graph_003():
    # 회차를 세는 읽기가 남은 쓰기를 다시 적용한다 — STOR_002 (저장소 장애) 로 보이면 안 된다
    topology = make_service(
        state=SAME_KEY_STATE,
        nodes=SAME_KEY_NODES,
        edges=SAME_KEY_EDGES,
        service={"idle": {"min_delay_s": 1, "max_delay_s": 2}, "max_failure_streak": 1},
    )
    submit = submitter(SecretPlanRuntime(), manager=RunManager(store=InMemoryRunStore()))
    handle = await submit.start_service(topology, {"query": "q"}, run_id="svc-same-key-list")
    await submit.services[handle.run_id]

    with pytest.raises(AaestroError) as listed:
        await submit.checkpoints(topology, "svc-same-key-list", iteration=0)
    with pytest.raises(AaestroError) as forked:
        await submit.fork_point(topology, "svc-same-key-list", "any-checkpoint", {}, iteration=0)

    assert_merge_failure(listed.value)
    assert_merge_failure(forked.value)
