"""A decision task that runs out of its deadline answers uncertain, not TO_001 (#912).

칸 대기 · 같은 키 실행의 합류 대기 · 결정 호출 도중 어디서든 태스크 마감이 결정보다 먼저 오면
agentd 는 `completed` + `band: uncertain` 으로 답하고 WARN 과
`aaestro_decision_unavailable_total{reason="timeout"}` 을 남긴다 (02 Decision Tasks 4).
취소 · decision 이 아닌 태스크의 마감은 그대로다.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace

from prometheus_client import CollectorRegistry
from structlog.testing import capture_logs

from aaestro.agentd.executor import Executor, ExecutorServices
from aaestro.agentd.server import AgentRuntime, create_app
from aaestro.agentd.telemetry import ExecutorTelemetry
from aaestro.core.agent import DecisionAsk, TaskConfig, TaskStatus
from aaestro.core.decision import Question, QuestionKind
from aaestro.core.errors import AaestroError, ErrorCategory
from aaestro.decision.client import DecisionClient
from aaestro.decision.uses import BoundQuestion, DecisionUses
from aaestro.observability.metrics import Metrics
from tests.fixtures.builders import async_render, make_task
from tests.fixtures.fake_decision import FakeDecisionModel
from tests.fixtures.fake_model import FakeModel, calls, text
from tests.fixtures.waiting import until
from tests.unit.agentd.test_server import GatedRun, StreamCall, counted, task_payload

QUESTION = "triage.needs_research"
USES = DecisionUses(
    node_questions={
        QUESTION: BoundQuestion(
            question=Question(name=QUESTION, kind=QuestionKind.PREDICATE, ask="needs research"),
            slots=("plan",),
        )
    }
)
UNCERTAIN = {"value": None, "band": "uncertain", "probability": None, "distribution": None}
SHORT = TaskConfig(timeout_s=0.05)
WARNING = "decision task deadline reached, answering uncertain"
# 결정 호출 도중의 마감 — provider 진입 뒤에 루프 시계를 미뤄 태스크 마감 (1초) 만 지나게 한다.
# 결정 호출 자신의 상한 (decision.timeout_s 5초) 은 지나지 않아야 TO_004 경로로 빠지지 않는다
CALL_DEADLINE = TaskConfig(timeout_s=1)
CALL_JUMP_S = 2.0


@contextmanager
def clock_ahead(seconds: float) -> Iterator[None]:
    """루프 시계를 앞으로 민다 — 실제로 기다리지 않고 마감을 지나게 한다 (test_telemetry 선례)."""
    loop = asyncio.get_running_loop()
    real_time = loop.time
    loop.time = lambda: real_time() + seconds  # type: ignore[method-assign]
    try:
        yield
    finally:
        del loop.time


class Blocking(FakeDecisionModel):
    """문이 열릴 때까지 답하지 않는 provider — 결정 호출 도중의 마감을 만든다."""

    def __init__(self) -> None:
        super().__init__({QUESTION: 0.95})
        self.gate = asyncio.Event()
        self.entered = asyncio.Event()

    async def decide(self, state, questions):
        self.entered.set()
        await self.gate.wait()
        return await super().decide(state, questions)


def build(fake: FakeDecisionModel | None, *, max_concurrent_tasks: int = 4):
    metrics = Metrics(registry=CollectorRegistry())
    tools = GatedRun()
    # fake 가 None 이면 결정 클라이언트가 없는 에이전트 (프록시 없는 배포)
    client = (
        None
        if fake is None
        else DecisionClient(
            provider=fake, agent="planner", provider_kind="jev", model="jev-1", metrics=metrics
        )
    )
    executor = Executor(
        agent="planner",
        model=FakeModel([calls("post"), text("done")]),
        tools=tools,
        render=async_render(lambda task: "prompt"),
        services=ExecutorServices(
            decision=client, telemetry=ExecutorTelemetry(metrics, agent="planner")
        ),
    )
    executor.rebind(replace(executor.binding, decision_uses=USES))
    runtime = AgentRuntime(
        agent="planner", executor=executor, max_concurrent_tasks=max_concurrent_tasks
    )
    return runtime, tools, metrics


def decision_task(**overrides):
    base = {
        "task_id": "t-decide",
        "node_id": "screen",
        "input": {"plan": "find sources"},
        "decision": DecisionAsk(question=QUESTION),
        "config": SHORT,
    }
    return make_task(**{**base, **overrides})


def unavailable_timeouts(metrics) -> float:
    labels = {"agent": "planner", "provider": "jev", "reason": "timeout"}
    value = metrics.registry.get_sample_value("aaestro_decision_unavailable_total", labels)
    return value or 0.0


def warnings_of(logs) -> list[dict]:
    return [e for e in logs if e["event"] == WARNING]


async def test_invoke_decision_task_starved_of_a_slot_answers_uncertain():
    fake = FakeDecisionModel({QUESTION: 0.95})
    runtime, tools, metrics = build(fake, max_concurrent_tasks=1)
    first = asyncio.create_task(runtime.run(make_task(task_id="t-first")))
    await until(lambda: tools.started == ["post"])

    with capture_logs() as logs:
        result = await asyncio.wait_for(runtime.run(decision_task()), timeout=5)
    tools.gate.set()
    await asyncio.wait_for(first, timeout=5)

    assert result.status is TaskStatus.COMPLETED
    assert result.output == UNCERTAIN
    assert fake.calls == 0  # 결정 모델에 닿기 전에 마감이 왔다
    [warning] = warnings_of(logs)
    assert (warning["agent"], warning["task_id"]) == ("planner", "t-decide")
    assert (warning["decision_use"], warning["question"]) == ("node", QUESTION)
    assert unavailable_timeouts(metrics) == 1
    assert counted(metrics, "failed") == 0
    assert counted(metrics, "completed") == 2  # 앞선 태스크 + 이 decision 태스크


async def test_stream_decision_task_starved_of_a_slot_ends_with_an_uncertain_done():
    fake = FakeDecisionModel({QUESTION: 0.95})
    runtime, tools, metrics = build(fake, max_concurrent_tasks=1)
    first = asyncio.create_task(runtime.run(make_task(task_id="t-first")))
    await until(lambda: tools.started == ["post"])

    payload = task_payload(
        task_id="t-decide",
        node_id="screen",
        input={"plan": "find sources"},
        decision=DecisionAsk(question=QUESTION),
        config=SHORT,
    )
    with capture_logs() as logs:
        call = StreamCall(create_app(runtime, token="agent-token"), payload, hold=False)
        await asyncio.wait_for(call.running, timeout=5)
    tools.gate.set()
    await asyncio.wait_for(first, timeout=5)

    [done] = call.frames
    assert done["type"] == "done"
    assert done["status"] == TaskStatus.COMPLETED
    assert done["output"] == UNCERTAIN
    assert fake.calls == 0
    assert len(warnings_of(logs)) == 1
    assert unavailable_timeouts(metrics) == 1
    assert counted(metrics, "failed") == 0


async def test_invoke_decision_task_joined_past_its_deadline_answers_uncertain():
    fake = Blocking()
    runtime, _, metrics = build(fake)
    owner = asyncio.create_task(runtime.run(decision_task(config=TaskConfig(timeout_s=60))))
    await asyncio.wait_for(fake.entered.wait(), timeout=5)

    with capture_logs() as logs:
        joined = await asyncio.wait_for(runtime.run(decision_task()), timeout=5)
    fake.gate.set()
    owned = await asyncio.wait_for(owner, timeout=5)

    assert joined.status is TaskStatus.COMPLETED
    assert joined.output == UNCERTAIN
    assert owned.output["band"] == "act"  # 앞선 실행은 끊기지 않았다
    assert fake.calls == 1
    assert len(warnings_of(logs)) == 1
    assert unavailable_timeouts(metrics) == 1


async def test_invoke_decision_task_deadline_during_the_call_answers_uncertain():
    fake = Blocking()
    runtime, _, metrics = build(fake)

    with capture_logs() as logs:
        running = asyncio.create_task(runtime.run(decision_task(config=CALL_DEADLINE)))
        await asyncio.wait_for(fake.entered.wait(), timeout=5)
        with clock_ahead(CALL_JUMP_S):
            result = await asyncio.wait_for(running, timeout=5)

    assert result.status is TaskStatus.COMPLETED
    assert result.output == UNCERTAIN
    assert fake.entered.is_set()  # 결정 호출 도중에 끊겼다
    assert len(warnings_of(logs)) == 1
    assert unavailable_timeouts(metrics) == 1
    assert counted(metrics, "completed") == 1
    assert counted(metrics, "failed") == 0


async def test_stream_decision_task_deadline_during_the_call_ends_with_an_uncertain_done():
    fake = Blocking()
    runtime, _, metrics = build(fake)
    payload = task_payload(
        task_id="t-decide",
        node_id="screen",
        input={"plan": "find sources"},
        decision=DecisionAsk(question=QUESTION),
        config=CALL_DEADLINE,
    )

    with capture_logs() as logs:
        call = StreamCall(create_app(runtime, token="agent-token"), payload, hold=False)
        await asyncio.wait_for(fake.entered.wait(), timeout=5)
        with clock_ahead(CALL_JUMP_S):
            await asyncio.wait_for(call.running, timeout=5)

    [done] = call.frames
    assert done["type"] == "done"
    assert done["output"] == UNCERTAIN
    assert fake.entered.is_set()
    assert len(warnings_of(logs)) == 1
    assert unavailable_timeouts(metrics) == 1
    assert counted(metrics, "failed") == 0


async def test_canceled_decision_task_stays_canceled():
    fake = Blocking()
    runtime, _, metrics = build(fake)
    running = asyncio.create_task(runtime.run(decision_task(config=TaskConfig(timeout_s=60))))
    await asyncio.wait_for(fake.entered.wait(), timeout=5)

    assert runtime.cancel("t-decide") is True
    result = await asyncio.wait_for(running, timeout=5)

    assert result.status is TaskStatus.CANCELED
    assert unavailable_timeouts(metrics) == 0


async def test_non_decision_task_starved_of_a_slot_still_fails_to_001():
    """회귀 — decision 이 아닌 태스크의 칸 대기 마감은 여전히 TO_001 실패다."""
    runtime, tools, metrics = build(FakeDecisionModel({}), max_concurrent_tasks=1)
    first = asyncio.create_task(runtime.run(make_task(task_id="t-first")))
    await until(lambda: tools.started == ["post"])

    result = await asyncio.wait_for(
        runtime.run(make_task(task_id="t-late", config=SHORT)), timeout=5
    )
    tools.gate.set()
    await asyncio.wait_for(first, timeout=5)

    assert result.status is TaskStatus.FAILED
    assert result.error.code == "TO_001"
    assert unavailable_timeouts(metrics) == 0


async def test_stream_decision_task_joined_past_its_deadline_ends_with_an_uncertain_done():
    """stream 은 실행기에서 합류한다 — 그 합류 대기의 마감도 uncertain 이다."""
    fake = Blocking()
    runtime, _, metrics = build(fake)
    owner = asyncio.create_task(runtime.run(decision_task(config=TaskConfig(timeout_s=60))))
    await asyncio.wait_for(fake.entered.wait(), timeout=5)
    payload = task_payload(
        task_id="t-decide",
        node_id="screen",
        input={"plan": "find sources"},
        decision=DecisionAsk(question=QUESTION),
        config=SHORT,
    )

    with capture_logs() as logs:
        call = StreamCall(create_app(runtime, token="agent-token"), payload, hold=False)
        await asyncio.wait_for(call.running, timeout=5)
    fake.gate.set()
    await asyncio.wait_for(owner, timeout=5)

    [done] = call.frames
    assert done["type"] == "done"
    assert done["output"] == UNCERTAIN
    assert fake.calls == 1
    assert len(warnings_of(logs)) == 1
    assert unavailable_timeouts(metrics) == 1


async def test_decision_task_without_a_client_starved_of_a_slot_answers_uncertain_with_a_warning():
    """클라이언트가 없으면 WARN 만 — provider 라벨이 없어 unavailable 메트릭은 세지 않는다."""
    runtime, tools, metrics = build(None, max_concurrent_tasks=1)
    first = asyncio.create_task(runtime.run(make_task(task_id="t-first")))
    await until(lambda: tools.started == ["post"])

    with capture_logs() as logs:
        result = await asyncio.wait_for(runtime.run(decision_task()), timeout=5)
    tools.gate.set()
    await asyncio.wait_for(first, timeout=5)

    assert result.status is TaskStatus.COMPLETED
    assert result.output == UNCERTAIN
    assert len(warnings_of(logs)) == 1
    assert unavailable_timeouts(metrics) == 0
    assert counted(metrics, "completed") == 2


# 완료 캐시 — 마감으로 낸 uncertain 은 남기지 않고, 판정과 provider unavailable 은 남긴다 (#912)
ROOMY = TaskConfig(timeout_s=5)
DOWN = AaestroError(ErrorCategory.DECISION, "DEC_004", "bad answer", retryable=False)


async def test_invoke_retry_after_deadline_during_the_call_decides_again():
    fake = Blocking()
    runtime, _, _ = build(fake)
    running = asyncio.create_task(runtime.run(decision_task(config=CALL_DEADLINE)))
    await asyncio.wait_for(fake.entered.wait(), timeout=5)
    with clock_ahead(CALL_JUMP_S):
        first = await asyncio.wait_for(running, timeout=5)
    fake.gate.set()

    again = await asyncio.wait_for(runtime.run(decision_task(config=ROOMY)), timeout=5)

    assert first.output == UNCERTAIN
    assert fake.calls == 1  # 캐시가 아니라 provider 가 답했다 (끊긴 첫 호출은 세지 않는다)
    assert again.output["band"] == "act"


async def test_stream_retry_after_deadline_during_the_call_decides_again():
    fake = Blocking()
    runtime, _, _ = build(fake)
    app = create_app(runtime, token="agent-token")
    fields = {
        "task_id": "t-decide",
        "node_id": "screen",
        "input": {"plan": "find sources"},
        "decision": DecisionAsk(question=QUESTION),
    }

    call = StreamCall(app, task_payload(**fields, config=CALL_DEADLINE), hold=False)
    await asyncio.wait_for(fake.entered.wait(), timeout=5)
    with clock_ahead(CALL_JUMP_S):
        await asyncio.wait_for(call.running, timeout=5)
    fake.gate.set()
    retry = StreamCall(app, task_payload(**fields, config=ROOMY), hold=False)
    await asyncio.wait_for(retry.running, timeout=5)

    assert call.frames[-1]["output"] == UNCERTAIN
    assert fake.calls == 1
    assert retry.frames[-1]["output"]["band"] == "act"


async def test_retry_after_provider_unavailable_replays_the_cached_uncertain():
    fake = FakeDecisionModel({QUESTION: DOWN})
    runtime, _, _ = build(fake)

    first = await asyncio.wait_for(runtime.run(decision_task(config=ROOMY)), timeout=5)
    again = await asyncio.wait_for(runtime.run(decision_task(config=ROOMY)), timeout=5)

    assert first.output == UNCERTAIN
    assert again.output == UNCERTAIN
    assert fake.calls == 1  # 두 번째는 완료 캐시에서 — provider 를 다시 부르지 않는다


async def test_retry_after_a_decision_replays_the_cached_answer():
    fake = FakeDecisionModel({QUESTION: 0.95})
    runtime, _, _ = build(fake)

    first = await asyncio.wait_for(runtime.run(decision_task(config=ROOMY)), timeout=5)
    again = await asyncio.wait_for(runtime.run(decision_task(config=ROOMY)), timeout=5)

    assert first.output["band"] == again.output["band"] == "act"
    assert fake.calls == 1
