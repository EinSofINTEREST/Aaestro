"""Node output size cap at the state merge (#793).

노드 출력 하나를 state 에 병합하기 전에 직렬화 크기를 잰다 — 상한 (1 MiB) 을 넘으면 병합하지 않고
``GRAPH_003`` (``details.kind: size``) 으로 노드를 실패시킨다.
상한 안의 출력은 지금처럼 그대로 병합한다.
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

import pytest
import structlog
from langgraph.checkpoint.memory import MemorySaver
from structlog.testing import capture_logs

from aaestro.core.agent import TaskRequest, TaskResult
from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.core.topology import NodeSpec
from aaestro.graphs.schemas import ResearchState
from aaestro.orchestrator import builder as builder_module
from aaestro.orchestrator.builder import build_graph
from aaestro.orchestrator.run import RunStatus
from aaestro.orchestrator.state import MAX_NODE_OUTPUT_BYTES, merge_output
from aaestro.orchestrator.submit import RunSubmitter
from tests.fixtures.fake_runtime import FakeRuntime
from tests.fixtures.topologies import make_mission, make_service

LIMIT = MAX_NODE_OUTPUT_BYTES
# {"plan":"<n>"} 의 직렬화 길이는 n + 11 바이트다
ENVELOPE = len('{"plan":""}')
SECRET = "secret-output-value"


def plan_node() -> NodeSpec:
    return NodeSpec(id="planner", agent="agents/planner@0.1.0", output_map={"plan": "output.plan"})


def plan_of(total_bytes: int) -> str:
    """갱신 ``{"plan": …}`` 의 직렬화가 정확히 ``total_bytes`` 가 되는 문자열."""
    return SECRET + "x" * (total_bytes - ENVELOPE - len(SECRET))


def linear_topology(**spec: Any):
    return make_mission(
        nodes=[
            {
                "id": "planner",
                "agent": "agents/planner@0.1.0",
                "input_map": {"query": "state.query"},
                "output_map": {"plan": "output.plan"},
            },
            {
                "id": "researcher",
                "agent": "agents/researcher@0.1.0",
                "input_map": {"plan": "state.plan"},
                "output_map": {"findings": "output.findings"},
            },
        ],
        **spec,
    )


@pytest.fixture(autouse=True)
def fresh_builder_logger(monkeypatch) -> None:
    """``capture_logs`` 가 보게 모듈 로거를 지금 설정으로 다시 묶는다."""
    monkeypatch.setattr(builder_module, "log", structlog.get_logger(builder_module.__name__))


# --- merge_output 경계값 -------------------------------------------------------


@pytest.mark.parametrize("total", [LIMIT - 1, LIMIT], ids=["limit-1", "limit"])
def test_an_update_within_the_limit_is_returned_unchanged(total):
    output = {"plan": plan_of(total)}

    update = merge_output(plan_node(), output, schema=ResearchState)

    assert update == output
    assert update["plan"] is output["plan"]


def test_an_update_one_byte_over_the_limit_fails_with_graph_003_and_no_value():
    with pytest.raises(AaestroError) as exc_info:
        merge_output(plan_node(), {"plan": plan_of(LIMIT + 1)}, schema=ResearchState)

    err = exc_info.value
    assert err.code == ErrorCode.GRAPH_003
    assert err.category is ErrorCategory.GRAPH
    assert err.retryable is False
    assert err.details == {
        "kind": "size",
        "field": "plan",
        "size_bytes": LIMIT + 1,
        "limit": LIMIT,
        "node_id": "planner",
    }
    assert SECRET not in str(err) + repr(err.details)


def test_the_largest_field_is_named():
    node = NodeSpec(
        id="researcher",
        agent="agents/researcher@0.1.0",
        output_map={"plan": "output.plan", "findings": "output.findings"},
    )
    output = {"plan": "short", "findings": ["y" * (LIMIT // 2)] * 3}

    with pytest.raises(AaestroError) as exc_info:
        merge_output(node, output, schema=ResearchState)

    assert exc_info.value.details["field"] == "findings"


def test_multibyte_text_is_counted_in_utf8_bytes():
    # 한 글자 3 바이트 — 글자 수로 재면 상한 안이다
    text = "가" * (LIMIT // 3)
    assert len(text) < LIMIT

    with pytest.raises(AaestroError) as exc_info:
        merge_output(plan_node(), {"plan": text}, schema=None)

    assert exc_info.value.details["size_bytes"] == len(text.encode()) + ENVELOPE


def test_a_value_json_cannot_encode_merges_as_before():
    class Opaque:
        pass

    value = {"plan": Opaque()}
    cyclic: list[Any] = []
    cyclic.append(cyclic)

    assert merge_output(plan_node(), value, schema=None) == value
    assert merge_output(plan_node(), {"plan": cyclic}, schema=None)["plan"] is cyclic


def test_an_unmeasurable_field_does_not_hide_an_oversized_sibling():
    """잴 수 없는 필드 (짝 없는 surrogate) 는 그 필드만 세지 않는다 — 옆 필드는 그대로 잰다."""
    node = NodeSpec(
        id="researcher",
        agent="agents/researcher@0.1.0",
        output_map={"plan": "output.plan", "report": "output.report"},
    )
    output = {"plan": plan_of(LIMIT + 10), "report": json.loads('"\\ud800"')}

    with pytest.raises(AaestroError) as exc_info:
        merge_output(node, output, schema=None)

    assert exc_info.value.code == ErrorCode.GRAPH_003
    assert exc_info.value.details["field"] == "plan"


def test_measuring_one_mebibyte_is_cheap():
    output = {"plan": plan_of(LIMIT)}

    started = time.perf_counter()
    merge_output(plan_node(), output, schema=None)
    elapsed = time.perf_counter() - started

    # 측정은 출력 크기에 비례한다 — 1 MiB 한 번이 수 ms 수준 (넉넉한 상한)
    assert elapsed < 0.5


# --- 그래프 배선 -----------------------------------------------------------------


async def test_an_oversized_agent_output_fails_the_node_and_leaves_the_checkpoint_unmerged():
    checkpointer = MemorySaver()
    config = {"configurable": {"thread_id": "t-size"}}
    runtime = (
        FakeRuntime()
        .script("planner", output={"plan": "P"})
        .script("researcher", output={"findings": [plan_of(LIMIT + 10)]})
    )
    graph = build_graph(linear_topology(), runtime, checkpointer=checkpointer)

    with capture_logs() as logs, pytest.raises(AaestroError) as exc_info:
        await graph.ainvoke({"query": "q", "_run_id": "run-size"}, config)

    assert exc_info.value.code == ErrorCode.GRAPH_003
    assert exc_info.value.details["node_id"] == "researcher"
    snapshot = await graph.aget_state(config)
    assert snapshot.values["plan"] == "P"
    assert not snapshot.values.get("findings")
    assert snapshot.next == ("researcher",)

    line = next(e for e in logs if e["event"] == "node output exceeds state size limit")
    assert line["log_level"] == "error"
    assert line["node_id"] == "researcher"
    assert line["field"] == "findings"
    assert line["size_bytes"] > LIMIT
    assert line["limit"] == LIMIT
    assert line["error_code"] == ErrorCode.GRAPH_003
    assert SECRET not in repr(logs)


class LoopRuntime(FakeRuntime):
    """researcher 의 첫 통과는 상한 안, 다음 통과는 상한을 넘는 출력을 낸다."""

    def __init__(self) -> None:
        super().__init__()
        self.researcher_inputs: list[dict[str, Any]] = []

    async def invoke(self, node: NodeSpec, task: TaskRequest) -> TaskResult:
        self.invoked.append(node.id)
        if node.id == "planner":
            return TaskResult.completed(task, output={"plan": "P"})
        self.researcher_inputs.append(dict(task.input))
        if len(self.researcher_inputs) == 1:
            return TaskResult.completed(task, output={"findings": ["a", "b", "c"]})
        return TaskResult.completed(task, output={"findings": ["d", plan_of(LIMIT + 10)]})


async def test_compaction_does_not_rescue_a_single_oversized_output():
    """병합이 압축보다 먼저다 — 재진입 경계에서 압축이 돌아도 한 노드의 큰 출력은 실패한다."""
    topology = make_mission(
        state={
            "schema": "aaestro.graphs.schemas:ResearchState",
            "compaction": {"findings": {"strategy": "keep_last", "n": 1}},
        },
        nodes=[
            {
                "id": "planner",
                "agent": "agents/planner@0.1.0",
                "input_map": {"query": "state.query"},
                "output_map": {"plan": "output.plan"},
            },
            {
                "id": "researcher",
                "agent": "agents/researcher@0.1.0",
                "input_map": {"findings": "state.findings"},
                "output_map": {"findings": "output.findings"},
            },
        ],
        edges=[
            {"from": "START", "to": "planner"},
            {"from": "planner", "to": "researcher"},
            {
                "from": "researcher",
                "to": "researcher",
                "condition": "aaestro.graphs.conditions:needs_research",
                "max_iterations": 3,
            },
            {
                "from": "researcher",
                "to": "END",
                "condition": "aaestro.graphs.conditions:plan_only",
            },
        ],
    )
    runtime = LoopRuntime()
    sub = RunSubmitter(runtime=runtime, checkpointer=MemorySaver())

    result = await sub.submit(
        topology, {"query": "q", "needs_research": True}, run_id="run-compact"
    )

    # 두 번째 진입 앞에서 압축이 실제로 돌았다 — 첫 통과의 세 건 중 마지막 한 건만 넘어간다
    assert runtime.researcher_inputs[1]["findings"] == ["c"]
    assert not result.ok
    assert result.error is not None
    assert result.error.code == ErrorCode.GRAPH_003
    assert result.error.details["kind"] == "size"


def decision_topology():
    return make_mission(
        state={
            "fields": {
                "query": {"type": "string", "required": True},
                "screen": {"type": "string"},
            }
        },
        nodes=[
            {
                "id": "screen",
                "agent": "agents/planner@0.4.0",
                "decision": {"question": "review.draft_meets_goal", "state": {"q": "state.query"}},
                "output_map": {"screen": "decision.band"},
            },
        ],
        edges=[{"from": "START", "to": "screen"}, {"from": "screen", "to": "END"}],
    )


async def test_an_oversized_decision_output_fails_the_node():
    runtime = FakeRuntime().script("screen", output={"band": plan_of(LIMIT + 10)})

    with pytest.raises(AaestroError) as exc_info:
        await build_graph(decision_topology(), runtime).ainvoke({"query": "q", "_run_id": "r-d"})

    assert exc_info.value.code == ErrorCode.GRAPH_003
    assert exc_info.value.details["field"] == "screen"


async def test_an_oversized_output_held_by_an_after_gate_fails_before_the_gate():
    """보류 출력도 같은 검사를 지난다 — 게이트에 닿기 전에 실패하고 아무것도 보류하지 않는다."""
    checkpointer = MemorySaver()
    config = {"configurable": {"thread_id": "t-held"}}
    topology = make_mission(
        nodes=[
            {
                "id": "planner",
                "agent": "agents/planner@0.1.0",
                "input_map": {"query": "state.query"},
                "output_map": {"plan": "output.plan"},
                "approval": "after",
            },
            {"id": "researcher", "agent": "agents/researcher@0.1.0"},
        ]
    )
    runtime = FakeRuntime().script("planner", output={"plan": plan_of(LIMIT + 10)})
    graph = build_graph(topology, runtime, checkpointer=checkpointer)

    with pytest.raises(AaestroError) as exc_info:
        await graph.ainvoke({"query": "q", "_run_id": "run-held"}, config)

    assert exc_info.value.code == ErrorCode.GRAPH_003
    snapshot = await graph.aget_state(config)
    assert not snapshot.values.get("_approval_pending")
    assert snapshot.values.get("plan") is None
    assert snapshot.next == ("planner",)


async def no_sleep(seconds: float) -> None:
    await asyncio.sleep(0)


async def test_an_oversized_output_fails_the_service_iteration():
    """service 는 기존 규칙 그대로 — 실패한 iteration 이 쌓여 GRAPH_005 로 정지한다."""
    topology = make_service(
        state={"fields": {"notes": {"type": "array"}}},
        service={"idle": {"min_delay_s": 30, "max_delay_s": 600}, "max_failure_streak": 2},
        nodes=[
            {
                "id": "collector",
                "agent": "agents/planner@0.1.0",
                "output_map": {"notes": "output.notes"},
            }
        ],
        edges=[{"from": "START", "to": "collector"}, {"from": "collector", "to": "END"}],
    )
    runtime = FakeRuntime().script("collector", output={"notes": [plan_of(LIMIT + 10)]})
    sub = RunSubmitter(runtime=runtime)

    handle = await sub.start_service(topology, {}, max_iterations=5, sleep=no_sleep)
    await asyncio.wait_for(sub.services[handle.run_id], timeout=60)

    assert handle.status is RunStatus.HALTED
    assert runtime.invoked == ["collector", "collector"]
