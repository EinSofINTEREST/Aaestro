"""Node feedback signals in the reserved ``_feedback`` channel (#1088).

그래프가 ``spec.feedback`` 을 선언하면 노드마다 시도 수와 재시도된 실패의 코드가 checkpoint 에
남는다. 선언하지 않은 그래프와 에이전트에 가는 입력은 그대로여야 한다.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest
from langgraph.checkpoint.memory import MemorySaver

from aaestro.core.agent import TaskResult
from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.core.topology import GraphTopology
from aaestro.orchestrator import builder as builder_module
from aaestro.orchestrator.builder import FEEDBACK_KEY, build_graph
from aaestro.orchestrator.submit import RunSubmitter
from tests.fixtures.topologies import make_mission, mission_dict
from tests.unit.orchestrator.test_approval_gate import (
    NODES,
    RecordingRuntime,
    durable_saver,
    process,
    settle,
)

FEEDBACK = {"signals": ["retries", "errors"]}


@pytest.fixture(autouse=True)
def _instant_node_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    """RunSubmitter 는 재시도 대기를 주입받지 않는다 — 실제 sleep 금지 (06) 라 대기를 0 으로."""
    instant = replace(builder_module.NODE_RETRY, initial_delay_s=0, max_delay_s=0, jitter=False)
    monkeypatch.setattr(builder_module, "NODE_RETRY", instant)


def _topology(*, feedback: dict[str, Any] | None = FEEDBACK) -> GraphTopology:
    """planner 가 ``retry: 1`` 을 선언한 선형 mission 토폴로지."""
    raw = mission_dict()
    raw["spec"]["nodes"][0]["retry"] = 1
    if feedback is not None:
        raw["spec"]["feedback"] = feedback
    return GraphTopology.model_validate(raw)


class FlakyRuntime:
    """노드별로 앞의 몇 번을 지정한 에러로 실패한 뒤 성공한다."""

    def __init__(self, failures: dict[str, list[AaestroError]] | None = None) -> None:
        self._failures = {node: list(errors) for node, errors in (failures or {}).items()}
        self.inputs: list[tuple[str, dict[str, Any]]] = []

    async def invoke(self, node: Any, task: Any) -> TaskResult:
        self.inputs.append((node.id, dict(task.input)))
        pending = self._failures.get(node.id)
        if pending:
            raise pending.pop(0)
        return TaskResult.completed(task, output={})


def _network_error() -> AaestroError:
    return AaestroError(
        category=ErrorCategory.NETWORK,
        code=ErrorCode.NET_001,
        message="runtime unreachable",
        retryable=True,
    )


def _permanent_error() -> AaestroError:
    return AaestroError(
        category=ErrorCategory.GRAPH,
        code=ErrorCode.GRAPH_002,
        message="node failed",
        retryable=False,
    )


def _submitter(runtime: Any, checkpointer: MemorySaver) -> RunSubmitter:
    return RunSubmitter(runtime=runtime, checkpointer=checkpointer)


async def _checkpoint_values(checkpointer: MemorySaver, run_id: str) -> dict[str, Any]:
    saved = await checkpointer.aget_tuple({"configurable": {"thread_id": run_id}})
    assert saved is not None
    return dict(saved.checkpoint["channel_values"])


async def test_node_runner_retried_node_records_attempts_and_first_failure_code():
    """첫 시도의 재시도 가능한 실패와 두 번째 성공이 노드 신호로 남는다."""
    checkpointer = MemorySaver()
    runtime = FlakyRuntime({"planner": [_network_error()]})

    result = await _submitter(runtime, checkpointer).submit(
        _topology(), {"query": "q"}, run_id="r1"
    )

    assert result.ok
    values = await _checkpoint_values(checkpointer, "r1")
    assert values[FEEDBACK_KEY] == {
        "planner": {"attempts": 2, "error_codes": ["NET_001"]},
        "researcher": {"attempts": 1, "error_codes": []},
    }


async def test_resume_same_thread_keeps_attempts_from_before_the_interruption():
    """끊긴 run 을 같은 thread 로 재개하면 앞선 통과의 신호를 잇는다."""
    checkpointer = MemorySaver()
    runtime = FlakyRuntime({"planner": [_network_error()], "researcher": [_permanent_error()]})
    submit = _submitter(runtime, checkpointer)
    failed = await submit.submit(_topology(), {"query": "q"}, run_id="r2")
    assert not failed.ok

    resumed = await submit.resume(_topology(), "r2")

    assert resumed.ok
    values = await _checkpoint_values(checkpointer, "r2")
    # planner 는 재개가 다시 돌리지 않는다 — 재개 전 시도 수 2 가 그대로 남는다
    assert values[FEEDBACK_KEY]["planner"] == {"attempts": 2, "error_codes": ["NET_001"]}
    assert values[FEEDBACK_KEY]["researcher"] == {"attempts": 1, "error_codes": []}


async def test_submit_completed_run_result_state_hides_feedback_channel():
    """노드 신호는 checkpoint 에만 남는다 — 끝난 run 의 결과 state 로 내보내지 않는다."""
    checkpointer = MemorySaver()

    result = await _submitter(FlakyRuntime(), checkpointer).submit(
        _topology(), {"query": "q"}, run_id="r3"
    )

    assert result.ok
    assert FEEDBACK_KEY not in result.state
    assert FEEDBACK_KEY in await _checkpoint_values(checkpointer, "r3")


async def test_build_graph_without_feedback_declaration_has_no_feedback_channel():
    checkpointer = MemorySaver()
    config = {"configurable": {"thread_id": "t"}}
    graph = build_graph(_topology(feedback=None), FlakyRuntime(), checkpointer=checkpointer)

    final = await graph.ainvoke({"query": "q", "_run_id": "r"}, config)

    assert FEEDBACK_KEY not in final
    assert FEEDBACK_KEY not in (await graph.aget_state(config)).values


async def test_build_graph_feedback_declaration_leaves_node_input_unchanged():
    """선언 여부와 무관하게 에이전트에 가는 노드 입력은 같다."""
    declared, plain = FlakyRuntime(), FlakyRuntime()

    await build_graph(_topology(), declared).ainvoke({"query": "q", "_run_id": "r"})
    await build_graph(_topology(feedback=None), plain).ainvoke({"query": "q", "_run_id": "r"})

    assert declared.inputs == plain.inputs
    assert all(FEEDBACK_KEY not in task_input for _, task_input in declared.inputs)


async def test_max_iterations_exceeded_checkpoint_keeps_pass_counts_at_the_limit():
    """``GRAPH_004`` 로 끝난 run 의 반복 수 · 한도 도달은 ``_iterations`` 로 읽는다."""
    limit = 2
    topology = make_mission(
        nodes=[
            {
                "id": "planner",
                "agent": "agents/planner@0.1.0",
                "output_map": {"needs_research": "output.needs_research"},
            },
            {"id": "researcher", "agent": "agents/researcher@0.1.0"},
        ],
        edges=[
            {"from": "START", "to": "planner"},
            {
                "from": "planner",
                "to": "researcher",
                "condition": "aaestro.graphs.conditions:needs_research",
            },
            {"from": "planner", "to": "END", "condition": "aaestro.graphs.conditions:plan_only"},
            {
                "from": "researcher",
                "to": "planner",
                "condition": "aaestro.graphs.conditions:needs_research",
                "max_iterations": limit,
            },
            {"from": "researcher", "to": "END", "condition": "aaestro.graphs.conditions:plan_only"},
        ],
        feedback=FEEDBACK,
    )

    class LoopingRuntime(FlakyRuntime):
        async def invoke(self, node: Any, task: Any) -> TaskResult:
            await super().invoke(node, task)
            return TaskResult.completed(task, output={"needs_research": True})

    checkpointer = MemorySaver()
    config = {"configurable": {"thread_id": "loop"}, "recursion_limit": 50}
    graph = build_graph(topology, LoopingRuntime(), checkpointer=checkpointer)

    with pytest.raises(AaestroError) as exc_info:
        await graph.ainvoke({"query": "q", "_run_id": "loop"}, config)

    assert exc_info.value.code == ErrorCode.GRAPH_004
    values = (await graph.aget_state(config)).values
    assert values["_iterations"]["researcher"] == limit
    assert values[FEEDBACK_KEY]["researcher"] == {"attempts": limit, "error_codes": []}


async def test_edge_condition_does_not_see_feedback_channel():
    """조건은 ``_feedback`` 을 읽지 못한다 — 없는 키처럼 거짓이라 기본 edge 로 간다."""
    raw = mission_dict(
        edges=[
            {"from": "START", "to": "planner"},
            {"from": "planner", "to": "researcher", "condition": "state._feedback"},
            {"from": "planner", "to": "END"},
            {"from": "researcher", "to": "END"},
        ],
        feedback=FEEDBACK,
    )
    runtime = FlakyRuntime()

    await build_graph(GraphTopology.model_validate(raw), runtime).ainvoke(
        {"query": "q", "_run_id": "r"}
    )

    # 신호를 읽었다면 planner 뒤 채널이 차 있어 researcher 로 갔다
    assert [node for node, _ in runtime.inputs] == ["planner"]


# --- 승인 게이트와 함께 (#1001 · #1002) -----------------------------------------------


class FlakyRecordingRuntime(RecordingRuntime):
    """지정한 노드의 첫 호출만 재시도 가능한 실패로 끝낸다."""

    def __init__(self, flaky: str) -> None:
        super().__init__()
        self._pending = {flaky}

    async def invoke(self, node: Any, task: Any) -> TaskResult:
        if node.id in self._pending:
            self._pending.discard(node.id)
            self.calls.append((node.id, task.task_id, dict(task.input)))
            raise _network_error()
        return await super().invoke(node, task)


@pytest.mark.parametrize(("kind", "node_index"), [("before", 1), ("after", 0)])
async def test_approval_gate_resume_counts_attempts_exactly_once(tmp_path, kind, node_index):
    """게이트에서 멈췄다 approve 로 이어도 시도 수는 정확히 한 번 센다."""
    nodes = [dict(node) for node in NODES]
    nodes[node_index] |= {"approval": kind, "retry": 1}
    node_id = nodes[node_index]["id"]
    runtime = FlakyRecordingRuntime(node_id)
    saver = durable_saver()
    runs = process(
        str(tmp_path / "runs.db"),
        saver,
        make_mission(nodes=nodes, feedback=FEEDBACK),
        runtime,
    )
    record = await runs.submit("dep-1", {"query": "q"})
    await settle(runs)
    gate = runs.store.get(record.run_id).gate
    assert gate is not None and gate.kind == kind

    await runs.decide(record.run_id, gate.gate_id, "approve", by="alice")
    await settle(runs)

    assert runs.store.get(record.run_id).status == "completed"
    values = await _checkpoint_values(saver, record.run_id)
    assert values[FEEDBACK_KEY][node_id] == {"attempts": 2, "error_codes": ["NET_001"]}
