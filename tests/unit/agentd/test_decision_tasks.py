"""Graph decision node tasks in the executor (#598, 02 Decision Tasks).

``task.decision`` 이 있으면 렌더 · 회상 · 모델 루프 없이 결정 한 번으로 답한다. provider 가 없거나
닿지 않으면 실패가 아니라 ``uncertain`` 이다 (Decision Tasks 4).
"""

from __future__ import annotations

from dataclasses import replace

import pytest
from structlog.testing import capture_logs

from aaestro.agentd.executor import Executor, ExecutorServices
from aaestro.core.agent import DecisionAsk, ModelUsage, TaskStatus
from aaestro.core.decision import Question, QuestionKind
from aaestro.core.errors import AaestroError, ErrorCategory
from aaestro.core.events import DoneEvent
from aaestro.decision.client import DecisionClient
from aaestro.decision.uses import BoundQuestion, DecisionUses
from aaestro.observability.metrics import Metrics
from tests.fixtures.builders import async_render, make_task
from tests.fixtures.fake_decision import FakeDecisionModel
from tests.fixtures.fake_model import FakeModel, FakeTools, text

QUESTION = "triage.needs_research"
USES = DecisionUses(
    node_questions={
        QUESTION: BoundQuestion(
            question=Question(name=QUESTION, kind=QuestionKind.PREDICATE, ask="needs research"),
            slots=("plan",),
        )
    }
)
DOWN = AaestroError(ErrorCategory.DECISION, "DEC_004", "bad answer", retryable=False)
UNCERTAIN = {"value": None, "band": "uncertain", "probability": None, "distribution": None}


def executor(model, *, decision=None, uses=USES) -> Executor:
    built = Executor(
        agent="planner",
        model=model,
        tools=FakeTools(),
        render=async_render(lambda task: "prompt"),
        services=ExecutorServices(decision=decision),
    )
    built.rebind(replace(built.binding, decision_uses=uses))
    return built


def client_of(fake: FakeDecisionModel) -> DecisionClient:
    return DecisionClient(
        provider=fake, agent="planner", provider_kind="jev", model="jev-1", metrics=Metrics()
    )


def decision_task(**overrides):
    base = {
        "node_id": "screen",
        "input": {"plan": "find sources"},
        "decision": DecisionAsk(question=QUESTION),
    }
    return make_task(**{**base, **overrides})


@pytest.mark.parametrize(
    ("probability", "band", "value"),
    [(0.95, "act", True), (0.5, "uncertain", False), (0.05, "reject", False)],
)
async def test_execute_decision_task_answers_with_the_band_without_the_model(
    probability, band, value
):
    model = FakeModel([text("must not run")])
    fake = FakeDecisionModel({QUESTION: probability})

    result = await executor(model, decision=client_of(fake)).execute(decision_task())

    assert result.status is TaskStatus.COMPLETED
    assert result.output["band"] == band
    assert result.output["value"] is value
    assert result.output["probability"] == pytest.approx(probability)
    assert set(result.output) == {"value", "band", "probability", "distribution"}
    assert result.usage == ModelUsage()
    assert model.calls == []
    assert fake.calls == 1
    # state 는 질문의 조각 이름 → 태스크 입력이다
    assert fake.asked == [(QUESTION, '{"plan": "find sources"}')]


async def test_execute_decision_task_provider_failure_is_uncertain_with_one_warning():
    model = FakeModel([text("must not run")])

    with capture_logs() as logs:
        result = await executor(
            model, decision=client_of(FakeDecisionModel({QUESTION: DOWN}))
        ).execute(decision_task())

    assert result.status is TaskStatus.COMPLETED
    assert result.output == UNCERTAIN
    assert model.calls == []
    warnings = [e for e in logs if e["log_level"] == "warning"]
    # DecisionClient 의 unavailable WARN 하나 — 실행기가 같은 사유를 다시 남기지 않는다
    assert [e["event"] for e in warnings] == [
        "decision unavailable, falling back to the original path"
    ]
    assert warnings[0]["decision_use"] == "node"
    assert warnings[0]["question"] == QUESTION


@pytest.mark.parametrize("uses", [USES, None], ids=["no-client", "no-spec-decision"])
async def test_execute_decision_task_without_a_provider_is_uncertain_and_warns(uses):
    model = FakeModel([text("must not run")])

    with capture_logs() as logs:
        result = await executor(model, decision=None, uses=uses).execute(decision_task())

    assert result.status is TaskStatus.COMPLETED
    assert result.output == UNCERTAIN
    assert model.calls == []
    [warning] = [e for e in logs if e["log_level"] == "warning"]
    assert warning["agent"] == "planner"
    assert warning["task_id"] == "task-0001"
    assert warning["decision_use"] == "node"
    assert warning["question"] == QUESTION


async def test_execute_decision_task_unknown_question_fails_mod_001():
    fake = FakeDecisionModel({QUESTION: 0.95})

    result = await executor(FakeModel([text("x")]), decision=client_of(fake)).execute(
        decision_task(decision=DecisionAsk(question="triage.no_such_question"))
    )

    assert result.status is TaskStatus.FAILED
    assert result.error.code == "MOD_001"
    assert "no_such_question" not in str(result.error)
    assert fake.calls == 0


@pytest.mark.parametrize("task_input", [{}, {"plan": "p", "extra": "x"}, {"draft": "p"}])
async def test_execute_decision_task_input_outside_the_slots_fails_mod_004(task_input):
    fake = FakeDecisionModel({QUESTION: 0.95})

    result = await executor(FakeModel([text("x")]), decision=client_of(fake)).execute(
        decision_task(input=task_input)
    )

    assert result.status is TaskStatus.FAILED
    assert result.error.code == "MOD_004"
    assert result.error.details == {"slots": ["plan"]}
    assert fake.calls == 0


async def test_stream_decision_task_ends_with_one_done_event():
    model = FakeModel([text("must not run")])
    fake = FakeDecisionModel({QUESTION: 0.95})

    events = [e async for e in executor(model, decision=client_of(fake)).stream(decision_task())]

    assert len(events) == 1
    assert isinstance(events[0], DoneEvent)
    assert events[0].output["band"] == "act"
    assert model.calls == []


async def test_execute_decision_task_counts_the_node_band():
    client = client_of(FakeDecisionModel({QUESTION: 0.95}))

    await executor(FakeModel([text("x")]), decision=client).execute(decision_task())

    registry = client.metrics.registry  # type: ignore[union-attr]
    labels = {"agent": "planner", "use": "node", "question": QUESTION, "band": "act"}
    assert registry.get_sample_value("aaestro_decision_bands_total", labels) == 1.0


async def test_execute_decision_task_provider_timeout_is_uncertain_with_to_004():
    """provider 의 timeout 은 TO_001 이 아니라 uncertain 이고 사유는 TO_004 다 (#912).

    호출 즉시 TimeoutError 를 내는 provider 는 `asyncio.timeout` 이 만료한 것과 같은 `except
    TimeoutError` 변환을 탄다 — 실제 타이머 없이 같은 경로를 시험한다.
    """

    class TimingOut(FakeDecisionModel):
        async def decide(self, state, questions):
            raise TimeoutError

    client = client_of(TimingOut({}))

    with capture_logs() as logs:
        result = await executor(FakeModel([]), decision=client).execute(decision_task())

    assert result.status is TaskStatus.COMPLETED
    assert result.output == UNCERTAIN
    unavailable = [e for e in logs if e["event"].startswith("decision unavailable")]
    assert [(e["error_code"], e["reason"]) for e in unavailable] == [("TO_004", "timeout")]
