"""Graph decision nodes routed through a real executor (#598, 04 Decision Nodes).

screen 노드의 태스크만 실제 Executor (DecisionClient + FakeDecisionModel) 로 보낸다 — 그래프가
결정 노드의 답으로 갈라지는 것을 오케스트레이터와 agentd 의 배선 양쪽을 거쳐 본다.
``unavailable`` 은 결정 모델이 없을 때와 같은 길 (LLM 리뷰어) 로 가야 한다 (01 Decision Models 2).
"""

from __future__ import annotations

from dataclasses import replace

import pytest

from aaestro.agentd.executor import Executor, ExecutorServices
from aaestro.core.agent import TaskRequest, TaskResult
from aaestro.core.decision import Question, QuestionKind
from aaestro.core.errors import AaestroError, ErrorCategory
from aaestro.core.topology import GraphTopology, NodeSpec
from aaestro.decision.client import DecisionClient
from aaestro.decision.uses import BoundQuestion, DecisionUses
from aaestro.observability.metrics import Metrics
from aaestro.orchestrator.builder import build_graph
from tests.fixtures.builders import async_render
from tests.fixtures.fake_decision import FakeDecisionModel
from tests.fixtures.fake_model import FakeModel, FakeTools
from tests.fixtures.fake_runtime import FakeRuntime
from tests.fixtures.topologies import mission_dict, service_dict

QUESTION = "review.draft_meets_goal"
DOWN = AaestroError(ErrorCategory.DECISION, "DEC_004", "bad answer", retryable=False)


def review_topology(value_target: str = "verdict") -> GraphTopology:
    """04 Decision Nodes 예시의 모양 — writer → screen → (act) END / (그 밖) reviewer → END.

    ``value_target`` 은 ``decision.value`` 를 받는 필드 — predicate 는 boolean, rating 은 string.
    """
    return GraphTopology.model_validate(review_dict(value_target))


def review_dict(value_target: str) -> dict:
    return mission_dict(
        state={
            "fields": {
                "query": {"type": "string", "required": True},
                "draft": {"type": "string"},
                "screen": {"type": "string"},
                "approved": {"type": "boolean", "default": False},
                # nullable (기본값 · 필수 없음) — unavailable 의 null 을 받는다
                "verdict": {"type": "boolean"},
                "grade": {"type": "string"},
                "confidence": {"type": "number"},
            }
        },
        nodes=[
            {
                "id": "writer",
                "agent": "agents/writer@0.4.0",
                "input_map": {"query": "state.query"},
                "output_map": {"draft": "output.draft"},
            },
            {
                "id": "screen",
                "agent": "agents/planner@0.4.0",
                "decision": {
                    "question": QUESTION,
                    "state": {"query": "state.query", "draft": "state.draft"},
                },
                "output_map": {
                    "screen": "decision.band",
                    value_target: "decision.value",
                    "confidence": "decision.probability",
                },
            },
            {
                "id": "reviewer",
                "agent": "agents/planner@0.4.0",
                "input_map": {"query": "state.query", "draft": "state.draft"},
                "output_map": {"approved": "output.approved"},
            },
        ],
        edges=[
            {"from": "START", "to": "writer"},
            {"from": "writer", "to": "screen"},
            {"from": "screen", "to": "END", "condition": 'state.screen == "act"'},
            {"from": "screen", "to": "reviewer"},
            {"from": "reviewer", "to": "END"},
        ],
    )


TOPOLOGY = review_topology()
PREDICATE = Question(name=QUESTION, kind=QuestionKind.PREDICATE, ask="meets goal")
RATING = Question(
    name=QUESTION,
    kind=QuestionKind.RATING,
    ask="how well does the draft meet the goal",
    options=("unusable", "weak", "acceptable", "strong"),
    act_level="acceptable",
)


class AgentdRuntime(FakeRuntime):
    """screen 태스크는 실제 실행기로, 나머지는 스크립트된 출력으로 답한다."""

    def __init__(self, executor: Executor) -> None:
        super().__init__()
        self._executor = executor

    async def invoke(self, node: NodeSpec, task: TaskRequest) -> TaskResult:
        if node.id != "screen":
            return await super().invoke(node, task)
        self.invoked.append(node.id)
        self.tasks.append(task)
        return await self._executor.execute(task)


def planner_executor(
    answer: float | tuple[float, ...] | AaestroError, question: Question = PREDICATE
) -> tuple[Executor, FakeModel]:
    model = FakeModel([])
    client = DecisionClient(
        provider=FakeDecisionModel({QUESTION: answer}),
        agent="planner",
        provider_kind="jev",
        model="jev-1",
        metrics=Metrics(),
    )
    executor = Executor(
        agent="planner",
        model=model,
        tools=FakeTools(),
        render=async_render(lambda task: "prompt"),
        services=ExecutorServices(decision=client),
    )
    uses = DecisionUses(
        node_questions={
            QUESTION: BoundQuestion(
                question=question,
                slots=("query", "draft"),
            )
        }
    )
    executor.rebind(replace(executor.binding, decision_uses=uses))
    return executor, model


@pytest.mark.parametrize(
    ("answer", "screen", "path"),
    [
        (0.95, "act", ["writer", "screen"]),
        (0.5, "uncertain", ["writer", "screen", "reviewer"]),
        (DOWN, "uncertain", ["writer", "screen", "reviewer"]),
    ],
    ids=["act-ends", "uncertain-reviews", "unavailable-reviews"],
)
async def test_decision_node_band_routes_the_graph(answer, screen, path):
    executor, model = planner_executor(answer)
    runtime = (
        AgentdRuntime(executor)
        .script("writer", output={"draft": "D"})
        .script("reviewer", output={"approved": True})
    )

    final = await build_graph(TOPOLOGY, runtime).ainvoke({"query": "q"})

    assert runtime.invoked == path
    assert final["screen"] == screen
    assert model.calls == []


async def test_unavailable_decision_leaves_none_in_nullable_fields_and_takes_the_default_edge():
    """unavailable 의 null 은 nullable 필드에 None 으로 남고 노드는 실패하지 않는다."""
    executor, _ = planner_executor(DOWN)
    runtime = (
        AgentdRuntime(executor)
        .script("writer", output={"draft": "D"})
        .script("reviewer", output={"approved": True})
    )

    final = await build_graph(TOPOLOGY, runtime).ainvoke({"query": "q"})

    assert runtime.invoked == ["writer", "screen", "reviewer"]
    assert final["verdict"] is None
    assert final["confidence"] is None


async def test_act_decision_fills_the_nullable_fields():
    executor, _ = planner_executor(0.95)
    runtime = AgentdRuntime(executor).script("writer", output={"draft": "D"})

    final = await build_graph(TOPOLOGY, runtime).ainvoke({"query": "q"})

    assert final["verdict"] is True
    assert final["confidence"] == pytest.approx(0.95)


async def test_rating_decision_fills_a_string_field_on_the_act_path():
    """rating 의 value 는 등급 이름이다 — string 필드에 채워지고 act 로 끝난다."""
    executor, _ = planner_executor((0.0, 0.1, 0.2, 0.7), RATING)
    runtime = AgentdRuntime(executor).script("writer", output={"draft": "D"})

    final = await build_graph(review_topology("grade"), runtime).ainvoke({"query": "q"})

    assert runtime.invoked == ["writer", "screen"]
    assert final["screen"] == "act"
    assert final["grade"] == "strong"
    assert final["confidence"] == pytest.approx(0.9)


# --- 태스크 timeout 기본값 (#912) ------------------------------------------------------------


async def _timeouts(topology: GraphTopology, **build: float) -> dict[str, float]:
    runtime = (
        FakeRuntime()
        .script("writer", output={"draft": "D"})
        .script("screen", output={"band": "act", "value": True, "probability": 0.9})
    )
    await build_graph(topology, runtime, **build).ainvoke({"query": "q"})
    return {t.node_id: t.config.timeout_s for t in runtime.tasks}


async def test_decision_node_timeout_defaults_to_twice_the_decision_budget():
    timeouts = await _timeouts(TOPOLOGY)

    assert timeouts["screen"] == 10.0
    # 일반 노드는 그대로다
    assert timeouts["writer"] == 300.0


async def test_decision_node_timeout_follows_the_configured_decision_budget():
    assert (await _timeouts(TOPOLOGY, decision_timeout_s=7.0))["screen"] == 14.0


async def test_decision_node_declared_timeout_wins():
    raw = review_dict("verdict")
    next(n for n in raw["spec"]["nodes"] if n["id"] == "screen")["timeout_s"] = 3.0

    assert (await _timeouts(GraphTopology.model_validate(raw)))["screen"] == 3.0


# --- 설정값이 RunSubmitter 를 지나 노드 태스크에 닿는다 (#912) ---------------------------------

SCREEN_OUTPUT = {"band": "act", "value": True, "probability": 0.9}


def screen_runtime() -> FakeRuntime:
    return (
        FakeRuntime()
        .script("writer", output={"draft": "D"})
        .script("planner", output=SCREEN_OUTPUT)
        .script("screen", output=SCREEN_OUTPUT)
    )


async def test_a_submitted_mission_gives_decision_nodes_twice_the_configured_budget():
    from langgraph.checkpoint.memory import MemorySaver

    from aaestro.orchestrator.submit import RunSubmitter

    runtime = screen_runtime()
    submitter = RunSubmitter(runtime=runtime, checkpointer=MemorySaver(), decision_timeout_s=7.0)

    await submitter.submit(TOPOLOGY, {"query": "q"}, run_id="m-1")

    assert {t.node_id: t.config.timeout_s for t in runtime.tasks}["screen"] == 14.0


async def test_a_started_service_gives_decision_nodes_twice_the_configured_budget():
    import asyncio

    from langgraph.checkpoint.memory import MemorySaver

    from aaestro.orchestrator.submit import RunSubmitter

    topology = GraphTopology.model_validate(
        service_dict(
            state={"fields": {"query": {"type": "string"}, "screen": {"type": "string"}}},
            nodes=[
                {
                    "id": "screen",
                    "agent": "agents/planner@0.4.0",
                    "decision": {"question": QUESTION, "state": {"query": "state.query"}},
                    "output_map": {"screen": "decision.band"},
                }
            ],
            edges=[{"from": "START", "to": "screen"}, {"from": "screen", "to": "END"}],
        )
    )
    runtime = screen_runtime()
    submitter = RunSubmitter(runtime=runtime, checkpointer=MemorySaver(), decision_timeout_s=7.0)

    async def no_sleep(_: float) -> None:
        return None

    handle = await submitter.start_service(
        topology, {"query": "q"}, run_id="s-1", max_iterations=1, sleep=no_sleep
    )
    await asyncio.wait_for(submitter.services[handle.run_id], timeout=10)

    assert runtime.tasks[0].config.timeout_s == 14.0
