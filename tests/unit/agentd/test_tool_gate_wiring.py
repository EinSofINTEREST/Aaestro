"""Tool gate wired into the executor — judge a side-effecting call before it runs (#597).

헬퍼가 아니라 배선을 본다: 게이트는 실제 ``_run_tool`` 앞에서 돈다. 막힌 호출은 실행되지 않고
``gated:`` 결과로 모델에 돌아가며 태스크는 실패하지 않는다 (02 Decision Hooks 3).
"""

from __future__ import annotations

import json
from dataclasses import replace

import pytest
from structlog.testing import capture_logs

from aaestro.agentd.executor import (
    Executor,
    ExecutorServices,
    ModelResponse,
    ToolCall,
    ToolTurn,
)
from aaestro.core.agent import ModelUsage
from aaestro.core.decision import Question, QuestionKind
from aaestro.core.errors import AaestroError, ErrorCategory
from aaestro.decision.client import DecisionClient
from aaestro.decision.uses import BoundQuestion, DecisionUses, ToolGate
from aaestro.observability.metrics import Metrics
from tests.fixtures.builders import async_render, make_task
from tests.fixtures.fake_decision import FakeDecisionModel
from tests.fixtures.fake_model import FakeModel, FakeTools, calls, text

FITS = "triage.tool_call_fits_task"
GATED, FREE = "mcp__mail__send", "fetch_page"
SECRET_ARG = "the-confidential-recipient"
DOWN = AaestroError(ErrorCategory.DECISION, "DEC_004", "bad answer", retryable=False)
ACT, UNCERTAIN, REJECT = 0.95, 0.5, 0.05


def gate(*, uncertain: str = "block", unavailable: str = "allow") -> DecisionUses:
    return DecisionUses(
        tool_gates=(
            ToolGate(
                tools=("mcp__mail__*", "post_*"),
                bound=BoundQuestion(
                    question=Question(name=FITS, kind=QuestionKind.PREDICATE, ask="fits"),
                    slots=("task", "tool_call"),
                ),
                block_uncertain=uncertain == "block",
                block_unavailable=unavailable == "block",
            ),
        )
    )


def client_of(fake: FakeDecisionModel) -> DecisionClient:
    return DecisionClient(
        provider=fake, agent="researcher", provider_kind="jev", model="jev-1", metrics=Metrics()
    )


def call_with_args(name: str) -> ModelResponse:
    return ModelResponse(
        tool_calls=(ToolCall(id="c0", name=name, arguments={"to": SECRET_ARG}),),
        usage=ModelUsage(),
    )


async def run(responses, *, decision, uses, tools=None, task=None):
    model = FakeModel(responses)
    tools = tools or FakeTools().script(GATED, "sent").script(FREE, "page")
    executor = Executor(
        agent="researcher",
        model=model,
        tools=tools,
        render=async_render(lambda task: "prompt"),
        services=ExecutorServices(decision=decision),
    )
    executor.rebind(replace(executor.binding, decision_uses=uses))
    result = await executor.execute(task or make_task())
    turns = [m for _, messages, _ in model.requests for m in messages if isinstance(m, ToolTurn)]
    return result, tools, turns


async def test_reject_skips_the_tool_and_returns_a_gated_error_result():
    fake = FakeDecisionModel({FITS: REJECT})

    with capture_logs() as logs:
        result, tools, turns = await run(
            [call_with_args(GATED), text("done")], decision=client_of(fake), uses=gate()
        )

    assert result.status.value == "completed"
    assert tools.started == []  # 실행되지 않았다
    [outcome] = turns[-1].outcomes
    assert outcome.is_error is True
    assert outcome.content == "gated: tool call judged reject"
    assert fake.calls == 1
    [warn] = [e for e in logs if e["event"] == "tool call gated"]
    assert (warn["tool"], warn["decision_use"], warn["question"]) == (GATED, "tool_gate", FITS)
    assert SECRET_ARG not in json.dumps(logs, default=str)
    assert SECRET_ARG not in outcome.content


async def test_act_runs_the_tool():
    result, tools, turns = await run(
        [calls(GATED), text("done")],
        decision=client_of(FakeDecisionModel({FITS: ACT})),
        uses=gate(),
    )

    assert tools.calls == [GATED]
    [outcome] = turns[-1].outcomes
    assert (outcome.content, outcome.is_error) == ("sent", False)
    assert result.status.value == "completed"


@pytest.mark.parametrize(("declared", "runs"), [("block", False), ("allow", True)])
async def test_uncertain_follows_the_gate_declaration(declared, runs):
    _, tools, turns = await run(
        [calls(GATED), text("done")],
        decision=client_of(FakeDecisionModel({FITS: UNCERTAIN})),
        uses=gate(uncertain=declared),
    )

    assert (tools.calls == [GATED]) is runs
    assert turns[-1].outcomes[0].is_error is not runs


class Broken(FakeDecisionModel):
    async def decide(self, state, questions):
        raise RuntimeError("defect")


@pytest.mark.parametrize(
    "decision",
    [None, client_of(FakeDecisionModel({FITS: DOWN})), client_of(Broken({}))],
    ids=["no-provider", "provider-error", "defect"],
)
@pytest.mark.parametrize(("declared", "runs"), [("allow", True), ("block", False)])
async def test_unavailable_follows_the_gate_declaration(decision, declared, runs):
    with capture_logs() as logs:
        result, tools, turns = await run(
            [calls(GATED), text("done")], decision=decision, uses=gate(unavailable=declared)
        )

    assert result.status.value == "completed"
    assert (tools.calls == [GATED]) is runs
    outcome = turns[-1].outcomes[0]
    if runs:
        assert outcome.content == "sent"
        assert any(e["event"] == "tool gate unavailable, running the call" for e in logs)
    else:
        assert (outcome.content, outcome.is_error) == ("gated: decision model unavailable", True)


async def test_unmatched_tool_is_not_judged():
    fake = FakeDecisionModel({FITS: REJECT})

    _, tools, _ = await run([calls(FREE), text("done")], decision=client_of(fake), uses=gate())

    assert tools.calls == [FREE]
    assert fake.calls == 0


async def test_two_blocks_block_later_calls_without_asking():
    fake = FakeDecisionModel({FITS: REJECT})

    result, tools, turns = await run(
        [calls(GATED), calls(GATED), calls(GATED), text("done")],
        decision=client_of(fake),
        uses=gate(),
    )

    assert result.status.value == "completed"
    assert tools.started == []
    assert fake.calls == 2  # 세 번째는 묻지 않는다
    assert turns[-1].outcomes[0].content == "gated: tool blocked repeatedly in this task"


async def test_block_count_is_per_task_not_per_executor():
    fake = FakeDecisionModel({FITS: REJECT})
    model = FakeModel([calls(GATED), calls(GATED), text("a"), calls(GATED), text("b")])
    executor = Executor(
        agent="researcher",
        model=model,
        tools=FakeTools(),
        render=async_render(lambda task: "prompt"),
        services=ExecutorServices(decision=client_of(fake)),
    )
    executor.rebind(replace(executor.binding, decision_uses=gate()))

    await executor.execute(make_task())
    await executor.execute(make_task(task_id="task-0002"))

    assert fake.calls == 3  # 다음 태스크는 다시 묻는다


async def test_parallel_calls_are_each_judged_once():
    fake = FakeDecisionModel({FITS: REJECT})

    _, tools, turns = await run(
        [calls(GATED, "post_note", FREE), text("done")], decision=client_of(fake), uses=gate()
    )

    assert tools.calls == [FREE]
    assert fake.calls == 2
    assert [o.is_error for o in turns[-1].outcomes] == [True, True, False]


async def test_state_carries_only_the_task_input_and_the_call():
    fake = FakeDecisionModel({FITS: ACT})
    task = make_task(input={"query": "send the weekly report"})

    await run(
        [call_with_args(GATED), text("done")], decision=client_of(fake), uses=gate(), task=task
    )

    [(name, state)] = fake.asked
    assert name == FITS
    parsed = json.loads(state)
    assert set(parsed) == {"task", "tool_call"}
    assert json.loads(parsed["task"]) == {"query": "send the weekly report"}
    assert parsed["tool_call"]["name"] == GATED
    assert json.loads(parsed["tool_call"]["arguments"]) == {"to": SECRET_ARG}
    assert "prompt" not in state  # 렌더된 프롬프트는 싣지 않는다


async def test_gate_band_metric_increases_through_the_executor():
    client = client_of(FakeDecisionModel({FITS: REJECT}))

    await run([calls(GATED), text("done")], decision=client, uses=gate())

    labels = {"agent": "researcher", "use": "tool_gate", "question": FITS, "band": "reject"}
    registry = client.metrics.registry  # type: ignore[union-attr]
    assert registry.get_sample_value("aaestro_decision_bands_total", labels) == 1.0
