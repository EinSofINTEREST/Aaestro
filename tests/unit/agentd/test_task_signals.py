"""Task signals carried on the result — tool failures by code and model switches (#1093).

헬퍼가 아니라 실행 루프 (``execute`` · ``stream``) 를 지난다: 도구 실패는 tool 메트릭이
``failed`` 로 세는 자리에서, 모델 전환은 체인이 fallback 링크를 처음 부르는 자리에서 센다.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace

from prometheus_client import CollectorRegistry

from aaestro.agentd.executor import (
    Executor,
    ExecutorConfig,
    ExecutorServices,
    ModelResponse,
    ToolCall,
)
from aaestro.agentd.models import ModelChains
from aaestro.core.agent import ModelSwitch, ModelUsage, TaskConfig, TaskSignals, TaskStatus
from aaestro.core.events import DoneEvent, ErrorEvent
from aaestro.observability.metrics import Metrics
from tests.fixtures.builders import async_render, make_task
from tests.fixtures.fake_decision import FakeDecisionModel
from tests.fixtures.fake_model import FakeModel, FakeTools, calls, text
from tests.unit.agentd.test_model_fallback import (
    AGENT,
    PROVIDER,
    backup,
    declared,
    rate_limited,
)
from tests.unit.agentd.test_model_fallback import server_error as _server_error
from tests.unit.agentd.test_tool_gate_wiring import FITS, GATED, REJECT, client_of, gate

MARKER = "SIGNAL-MARKER-7f3a"
SKILL, MCP = "search", "mcp__fs__read_file"


def _failing_tools() -> FakeTools:
    return (
        FakeTools()
        .fail(SKILL, ValueError(f"bad query {MARKER}"))
        .fail(MCP, RuntimeError(f"boom {MARKER}"))
    )


def _executor(
    fakes: dict[str, FakeModel],
    tools: FakeTools,
    *,
    fallback: bool = False,
    fallback_name: str = "backup",
) -> Executor:
    """이름으로 FakeModel 을 고르는 실제 체인 — primary 와 (선언하면) fallback ``backup``."""
    config = declared(backup("server_error", name=fallback_name)) if fallback else declared()
    chains = ModelChains(
        agent=AGENT, factory=lambda c: fakes[c.name], metrics=Metrics(registry=CollectorRegistry())
    )

    async def no_sleep(_delay: float) -> None:
        return None

    return Executor(
        agent=AGENT,
        model=chains.for_config(config),
        tools=tools,
        render=async_render(lambda _task: "prompt"),
        config=ExecutorConfig(retry_sleep=no_sleep),
        services=ExecutorServices(chains=chains.for_config),
    )


def _scenario() -> Executor:
    """도구 실패 두 건 (SKILL_001 · MCP_003) 뒤 primary 가 server error → fallback 이 답한다."""
    primary = FakeModel([calls(SKILL, MCP), _server_error()])
    fallback = FakeModel([text("done")])
    return _executor({"primary": primary, "backup": fallback}, _failing_tools(), fallback=True)


EXPECTED = TaskSignals(
    tool_failures={"SKILL_001": 1, "MCP_003": 1},
    model_switches=(ModelSwitch(provider=PROVIDER, name="backup"),),
)


async def test_execute_tool_failures_and_fallback_are_carried_on_the_result():
    result = await _scenario().execute(make_task())

    assert result.status is TaskStatus.COMPLETED
    assert result.signals == EXPECTED


async def test_execute_without_signals_carries_empty_signals():
    executor = _executor({"primary": FakeModel([text("done")])}, FakeTools())

    result = await executor.execute(make_task())

    assert result.signals == TaskSignals()


async def test_execute_fallback_retried_in_one_turn_is_one_switch():
    """같은 턴의 재시도는 한 번만 센다 — fallback 이 rate limit 뒤 답해도 전환은 하나."""
    primary = FakeModel([_server_error()])
    fallback = FakeModel([rate_limited(), text("done")])
    executor = _executor({"primary": primary, "backup": fallback}, FakeTools(), fallback=True)

    result = await executor.execute(make_task())

    assert fallback.turns == 2
    assert result.signals == TaskSignals(
        model_switches=(ModelSwitch(provider=PROVIDER, name="backup"),)
    )


async def test_execute_fallback_in_two_turns_is_two_switches():
    primary = FakeModel([_server_error()])
    fallback = FakeModel([calls("ok"), text("done")])
    executor = _executor({"primary": primary, "backup": fallback}, FakeTools(), fallback=True)

    result = await executor.execute(make_task())

    assert [s.name for s in result.signals.model_switches] == ["backup", "backup"]


async def test_execute_gated_call_is_not_counted():
    model = FakeModel([calls(GATED, SKILL), text("done")])
    executor = Executor(
        agent=AGENT,
        model=model,
        tools=FakeTools().fail(SKILL, ValueError("x")),
        render=async_render(lambda _task: "prompt"),
        services=ExecutorServices(decision=client_of(FakeDecisionModel({FITS: REJECT}))),
    )
    executor.rebind(replace(executor.binding, decision_uses=gate()))

    result = await executor.execute(make_task())

    assert result.signals == TaskSignals(tool_failures={"SKILL_001": 1})


async def test_execute_failed_task_keeps_signals_so_far():
    """도구 실패 뒤 모델이 영구 실패해도 그때까지의 신호가 결과에 실린다."""
    primary = FakeModel([calls(SKILL), _server_error()])
    executor = _executor({"primary": primary}, _failing_tools())

    result = await executor.execute(make_task())

    assert result.status is TaskStatus.FAILED
    assert result.error is not None and result.error.code == "LLM_003"
    assert result.signals == TaskSignals(tool_failures={"SKILL_001": 1})


async def test_execute_timeout_keeps_signals_so_far():
    tools = _failing_tools().script("slow", delay=5)
    primary = FakeModel([calls(SKILL), calls("slow"), text("done")])
    executor = _executor({"primary": primary}, tools)

    result = await executor.execute(make_task(config=TaskConfig(timeout_s=0.2)))

    assert result.error is not None and result.error.code == "TO_001"
    assert result.signals == TaskSignals(tool_failures={"SKILL_001": 1})


async def test_execute_signals_carry_no_tool_message_arguments_or_result():
    call = ModelResponse(
        tool_calls=(
            ToolCall(id="c0", name=SKILL, arguments={"q": MARKER}),
            ToolCall(id="c1", name="fine", arguments={"q": MARKER}),
        ),
        usage=ModelUsage(),
    )
    tools = _failing_tools().script("fine", {"echo": MARKER})
    executor = _executor({"primary": FakeModel([call, text("done")])}, tools)

    result = await executor.execute(make_task())

    assert result.signals == TaskSignals(tool_failures={"SKILL_001": 1})
    assert MARKER not in result.model_dump_json()


async def test_stream_done_event_and_its_result_carry_the_same_signals():
    executor = _scenario()
    task = make_task()

    events = [event async for event in executor.stream(task)]

    done = events[-1]
    assert isinstance(done, DoneEvent)
    assert done.signals == EXPECTED
    # 같은 키의 재호출은 스트림 종료 이벤트로 만든 결과를 기억에서 돌려준다
    assert (await executor.execute(task)).signals == EXPECTED


async def test_stream_error_event_keeps_signals_so_far():
    primary = FakeModel([calls(SKILL), _server_error()])
    executor = _executor({"primary": primary}, _failing_tools())

    events = [event async for event in executor.stream(make_task())]

    error = events[-1]
    assert isinstance(error, ErrorEvent)
    assert error.signals == TaskSignals(tool_failures={"SKILL_001": 1})


async def test_execute_fallback_name_over_the_limit_is_dropped_not_cut():
    """128자를 넘는 이름은 자르지 않고 그 전환을 싣지 않는다 — 실제 모델과 다른 이름이 남지 않게."""
    long_name = "n" * 129
    primary = FakeModel([_server_error()])
    executor = _executor(
        {"primary": primary, long_name: FakeModel([text("done")])},
        FakeTools(),
        fallback=True,
        fallback_name=long_name,
    )

    result = await executor.execute(make_task())

    assert result.status is TaskStatus.COMPLETED
    assert result.signals == TaskSignals()


async def test_stream_timeout_after_a_slow_consumer_keeps_the_failure_it_already_saw():
    """실패 이벤트를 받고 마감을 넘겨 다음을 요청해도 TO_001 이벤트에 그 실패가 실린다."""
    executor = _executor({"primary": FakeModel([calls(SKILL), text("done")])}, _failing_tools())
    events = []

    async for event in executor.stream(make_task(config=TaskConfig(timeout_s=1.0))):
        events.append(event)
        if getattr(event, "error", None) is not None and not isinstance(event, ErrorEvent):
            await asyncio.sleep(1.2)  # 소비자가 마감을 넘겨 다음 이벤트를 요청한다

    error = events[-1]
    assert isinstance(error, ErrorEvent)
    assert error.error.code == "TO_001"
    assert error.signals == TaskSignals(tool_failures={"SKILL_001": 1})
