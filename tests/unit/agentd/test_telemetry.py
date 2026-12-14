"""Agent-execution metric wiring tests.

메트릭은 대시보드·알림이 의존하는 운영 계약이다 — 라벨과 증가 조건을 실제
실행 경로로 검증한다. registry 는 테스트마다 격리한다 (프로세스 전역 오염 금지).
"""

from __future__ import annotations

import asyncio

import pytest
from prometheus_client import CollectorRegistry

from aaestro.agentd.executor import Executor, ExecutorConfig, ExecutorServices
from aaestro.agentd.slots import HELD_SLOT, Slot
from aaestro.agentd.telemetry import ExecutorTelemetry, tool_source
from aaestro.agentd.tools import unknown_tool
from aaestro.core.agent import TaskStatus, TraceContext
from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.core.events import DoneEvent, ErrorEvent
from aaestro.core.tools import UNREGISTERED_TOOL_CODES
from aaestro.observability.metrics import Metrics
from tests.fixtures.builders import async_render, make_task
from tests.fixtures.fake_model import FakeModel, FakeTools, calls, text
from tests.fixtures.waiting import until


def rate_limited() -> AaestroError:
    """provider 가 429 를 낸 상황 — anthropic 어댑터가 내는 것과 같은 모양."""
    return AaestroError(
        category=ErrorCategory.RATE_LIMIT,
        code=ErrorCode.LLM_001,
        message="provider rate limited",
        agent="researcher",
        retryable=True,
    )


MCP_TOOL = "mcp__filesystem__read_file"
SKILL_TOOL = "search"


def make_metrics() -> Metrics:
    """이 테스트만의 registry — 다른 테스트의 카운터와 섞이지 않는다."""
    return Metrics(registry=CollectorRegistry())


def make_executor(
    responses,
    *,
    metrics: Metrics | None = None,
    tools: FakeTools | None = None,
    **config,
) -> tuple[Executor, FakeTools]:
    """계측을 물린(또는 물리지 않은) executor."""
    registry = tools or FakeTools()
    telemetry = (
        None
        if metrics is None
        else ExecutorTelemetry(
            metrics,
            agent="researcher",
            group="research",
            provider="anthropic",
            model="claude-sonnet-5",
        )
    )
    executor = Executor(
        agent="researcher",
        model=FakeModel(responses),
        tools=registry,
        render=async_render(lambda task: f"prompt:{task.template_name}"),
        config=ExecutorConfig(**config) if config else None,
        services=ExecutorServices(telemetry=telemetry),
    )
    return executor, registry


GRAPH_TRACE = TraceContext(trace_id="trace-0001", graph="research-pipeline")
"""그래프 run 이 만든 태스크 — 오케스트레이터가 graph 를 실어 보낸다 (#113)."""


def value(metrics: Metrics, name: str, **labels: str) -> float:
    """해당 라벨 조합의 현재 값 — 미기록이면 0.0."""
    return metrics.registry.get_sample_value(name, labels) or 0.0


# --- 태스크 카운터와 latency -------------------------------------------------


async def test_completed_task_is_counted_with_its_labels():
    metrics = make_metrics()
    executor, _ = make_executor([text("done")], metrics=metrics)

    result = await executor.execute(make_task(trace=GRAPH_TRACE))

    assert result.status is TaskStatus.COMPLETED
    assert (
        value(
            metrics,
            "aaestro_agent_tasks_total",
            agent="researcher",
            group="research",
            graph="research-pipeline",
            status="completed",
        )
        == 1.0
    )


def test_a_canceled_result_from_the_server_is_counted_under_canceled():
    """서버가 합성한 canceled 결과도 태스크 카운터에 든다 (#796)."""
    metrics = make_metrics()
    executor, _ = make_executor([], metrics=metrics)

    executor.record_canceled(make_task(trace=GRAPH_TRACE), duration_s=0.1)

    labels = {"agent": "researcher", "group": "research", "graph": "research-pipeline"}
    assert value(metrics, "aaestro_agent_tasks_total", status="canceled", **labels) == 1.0
    assert value(metrics, "aaestro_agent_task_duration_seconds_count", **labels) == 1.0


async def test_a_joined_call_refused_a_rerun_by_drain_is_counted_once():
    """drain 이 막은 재실행은 실행되지 않은 한 단위다 — 합류한 쪽이 canceled 하나로 센다 (#796)."""
    metrics = make_metrics()
    tools = GatedSkill()
    executor, _ = make_executor(
        [calls(SKILL_TOOL), calls(SKILL_TOOL), text("done")], metrics=metrics, tools=tools
    )
    task = make_task(task_id="t-dup", trace=GRAPH_TRACE)
    owner = asyncio.create_task(executor.execute(task))
    await until(lambda: tools.started == [SKILL_TOOL])
    joining = asyncio.create_task(executor.execute(task))
    await asyncio.sleep(0)

    executor.begin_drain()
    owner.cancel()
    with pytest.raises(asyncio.CancelledError):
        await owner
    result = await asyncio.wait_for(joining, timeout=5)

    labels = {"agent": "researcher", "group": "research", "graph": "research-pipeline"}
    assert result.status is TaskStatus.CANCELED
    assert value(metrics, "aaestro_agent_tasks_total", status="canceled", **labels) == 1.0


async def test_a_joined_call_whose_deadline_passes_retaking_its_slot_is_counted_failed_once():
    """합류 뒤 칸을 되잡다 마감이 지난 호출은 실패 한 건이다 (#865)."""
    metrics = make_metrics()
    tools = GatedSkill()
    executor, _ = make_executor([calls(SKILL_TOOL)], metrics=metrics, tools=tools)
    task = make_task(task_id="t-dup", trace=GRAPH_TRACE)
    semaphore = asyncio.Semaphore(1)
    loop = asyncio.get_running_loop()
    holding = asyncio.Event()

    async def joined():
        await semaphore.acquire()
        holding.set()
        slot = Slot(semaphore, loop.time() + 0.05)
        HELD_SLOT.set(slot)
        try:
            return await executor.execute(task)
        finally:
            slot.release()

    owner = asyncio.create_task(executor.execute(task))
    await until(lambda: tools.started == [SKILL_TOOL])
    joining = asyncio.create_task(joined())
    await until(lambda: holding.is_set() and not semaphore.locked())
    await semaphore.acquire()  # 다른 일이 칸을 쥔 채 놓지 않는다
    owner.cancel()
    with pytest.raises(asyncio.CancelledError):
        await owner
    result = await asyncio.wait_for(joining, timeout=5)

    labels = {"agent": "researcher", "group": "research", "graph": "research-pipeline"}
    assert result.error.code == "TO_001"
    assert value(metrics, "aaestro_agent_tasks_total", status="failed", **labels) == 1.0
    assert value(metrics, "aaestro_agent_tasks_total", status="canceled", **labels) == 0.0


class ClockJumpingExecutor(Executor):
    """합류 호출이 앞선 실행의 취소를 본 직후 (drain 확인) 루프 시계를 마감 너머로 민다."""

    jump_s = 0.0
    offset = 0.0

    @property
    def _draining(self) -> bool:
        ClockJumpingExecutor.offset += ClockJumpingExecutor.jump_s
        return False

    @_draining.setter
    def _draining(self, _value: bool) -> None:
        pass


async def test_a_joined_call_with_no_time_left_after_owner_cancel_is_counted_failed_once():
    """앞선 실행이 취소돼 다시 보니 마감이 지났다 — remaining<=0 도 실패 한 건 (#865)."""
    metrics = make_metrics()
    tools = GatedSkill()
    executor = ClockJumpingExecutor(
        agent="researcher",
        model=FakeModel([calls(SKILL_TOOL)]),
        tools=tools,
        render=async_render(lambda task: "prompt"),
        services=ExecutorServices(telemetry=ExecutorTelemetry(metrics, agent="researcher")),
    )
    loop = asyncio.get_running_loop()
    real_time = loop.time
    loop.time = lambda: real_time() + ClockJumpingExecutor.offset  # type: ignore[method-assign]
    try:
        task = make_task(task_id="t-dup", trace=GRAPH_TRACE)
        owner = asyncio.create_task(executor.execute(task))
        await until(lambda: tools.started == [SKILL_TOOL])
        joining = asyncio.create_task(executor.execute(task))
        await asyncio.sleep(0)
        ClockJumpingExecutor.jump_s = 3600.0  # 합류 대기가 끝나는 순간부터 시계가 마감 너머다
        owner.cancel()
        with pytest.raises(asyncio.CancelledError):
            await owner
        result = await asyncio.wait_for(joining, timeout=5)
    finally:
        loop.time = real_time  # type: ignore[method-assign]
        ClockJumpingExecutor.jump_s = ClockJumpingExecutor.offset = 0.0

    labels = {"agent": "researcher", "group": "", "graph": "research-pipeline"}
    assert result.error.code == "TO_001"
    assert value(metrics, "aaestro_agent_tasks_total", status="failed", **labels) == 1.0
    assert value(metrics, "aaestro_agent_tasks_total", status="canceled", **labels) == 0.0


class GatedSkill(FakeTools):
    """문이 열릴 때까지 도는 skill."""

    def __init__(self) -> None:
        super().__init__()
        self.gate = asyncio.Event()

    async def call(self, name, arguments, ctx):
        self.started.append(name)
        await self.gate.wait()
        return "ok"


async def test_failed_task_is_counted_under_the_failed_status():
    """AgentHighFailureRate 알림이 이 라벨 조합에 의존한다."""
    metrics = make_metrics()
    tools = FakeTools()
    tools.fail(SKILL_TOOL, RuntimeError("boom"))
    executor, _ = make_executor([calls(SKILL_TOOL)], metrics=metrics, tools=tools)

    result = await executor.execute(make_task(trace=GRAPH_TRACE))

    assert result.status is TaskStatus.FAILED
    assert (
        value(
            metrics,
            "aaestro_agent_tasks_total",
            agent="researcher",
            group="research",
            graph="research-pipeline",
            status="failed",
        )
        == 1.0
    )


async def test_task_duration_is_observed_once_per_task():
    metrics = make_metrics()
    executor, _ = make_executor([text("done")], metrics=metrics)

    await executor.execute(make_task(trace=GRAPH_TRACE))

    assert (
        value(
            metrics,
            "aaestro_agent_task_duration_seconds_count",
            agent="researcher",
            group="research",
            graph="research-pipeline",
        )
        == 1.0
    )


class GatedTools(FakeTools):
    """문이 열릴 때까지 도는 도구 — 같은 키의 둘째 호출이 진행 중 실행에 합류할 창을 만든다."""

    def __init__(self) -> None:
        super().__init__()
        self.gate = asyncio.Event()

    async def call(self, name, arguments, ctx):
        self.started.append(name)
        await self.gate.wait()
        return "ok"


def tasks_counted(metrics: Metrics) -> tuple[float, float]:
    """완료 카운터와 duration 관측 수 — 둘 다 태스크 하나에 한 번이어야 한다."""
    labels = {"agent": "researcher", "group": "research", "graph": "research-pipeline"}
    return (
        value(metrics, "aaestro_agent_tasks_total", status="completed", **labels),
        value(metrics, "aaestro_agent_task_duration_seconds_count", **labels),
    )


async def drain_stream(executor: Executor, task) -> list:
    return [event async for event in executor.stream(task)]


async def test_a_stream_owned_task_is_counted_once():
    """stream 경로도 태스크 메트릭에 남는다 — 빠지면 스트리밍 태스크가 실패율에서 빠진다 (#754)."""
    metrics = make_metrics()
    executor, _ = make_executor([text("done")], metrics=metrics)

    await drain_stream(executor, make_task(trace=GRAPH_TRACE))

    assert tasks_counted(metrics) == (1.0, 1.0)


async def test_a_failed_stream_is_counted_under_the_failed_status():
    metrics = make_metrics()
    executor, _ = make_executor([calls(SKILL_TOOL)], metrics=metrics, max_turns=1)  # LLM_005

    await drain_stream(executor, make_task(trace=GRAPH_TRACE))

    assert (
        value(
            metrics,
            "aaestro_agent_tasks_total",
            agent="researcher",
            group="research",
            graph="research-pipeline",
            status="failed",
        )
        == 1.0
    )


async def test_a_stream_ends_once_even_when_its_consumer_outlives_the_deadline():
    """느린 소비자가 마감을 넘겨도 종료 이벤트와 메트릭은 하나다 (#754, 02 API Rules 6)."""
    metrics = make_metrics()
    executor, _ = make_executor([text("done")], metrics=metrics)
    loop = asyncio.get_running_loop()
    real_time = loop.time
    events = []
    try:
        async for event in executor.stream(make_task(trace=GRAPH_TRACE)):
            events.append(event)
            if isinstance(event, DoneEvent):
                # 종료 이벤트를 받고 마감 너머까지 머문다 — 시계를 밀어 실제로 기다리지 않는다
                loop.time = lambda: real_time() + 3600
    finally:
        # 덮어쓰기 전에 실패했으면 지울 것이 없다 — 원래 실패를 가리지 않게
        if "time" in vars(loop):
            del loop.time

    assert [type(event) for event in events if isinstance(event, DoneEvent | ErrorEvent)] == [
        DoneEvent
    ]
    assert tasks_counted(metrics) == (1.0, 1.0)


@pytest.mark.parametrize(
    ("owner", "joiner"),
    [("execute", "stream"), ("stream", "execute"), ("stream", "stream"), ("execute", "execute")],
)
async def test_a_call_joining_a_running_task_is_not_counted_again(owner, joiner):
    """합류는 실행이 아니다 — 소유 실행만 한 번 센다 (#754)."""
    metrics = make_metrics()
    tools = GatedTools()
    executor, _ = make_executor([calls(SKILL_TOOL), text("done")], metrics=metrics, tools=tools)
    task = make_task(task_id="t-dup", trace=GRAPH_TRACE)

    def start(kind: str) -> asyncio.Task:
        return asyncio.create_task(
            executor.execute(task) if kind == "execute" else drain_stream(executor, task)
        )

    first = start(owner)
    await until(lambda: tools.started == [SKILL_TOOL])
    second = start(joiner)
    # 둘째 호출이 소유 실행의 future 를 기다리기 시작할 때까지 (shield 가 콜백을 건다)
    await until(lambda: bool(executor._running[task.key]._callbacks))
    tools.gate.set()
    await asyncio.gather(first, second)

    assert tools.started == [SKILL_TOOL]
    assert tasks_counted(metrics) == (1.0, 1.0)


# --- 모델 호출과 토큰 --------------------------------------------------------


async def test_model_tokens_are_split_by_direction():
    metrics = make_metrics()
    executor, _ = make_executor([text("done", input_tokens=120, output_tokens=45)], metrics=metrics)

    await executor.execute(make_task(trace=GRAPH_TRACE))

    assert (
        value(
            metrics,
            "aaestro_model_tokens_total",
            agent="researcher",
            model="claude-sonnet-5",
            direction="input",
        )
        == 120.0
    )
    assert (
        value(
            metrics,
            "aaestro_model_tokens_total",
            agent="researcher",
            model="claude-sonnet-5",
            direction="output",
        )
        == 45.0
    )


async def test_each_model_turn_is_counted():
    """tool 을 한 번 부르면 모델은 두 턴 돈다."""
    metrics = make_metrics()
    executor, _ = make_executor([calls(SKILL_TOOL), text("done")], metrics=metrics)

    await executor.execute(make_task(trace=GRAPH_TRACE))

    assert (
        value(
            metrics,
            "aaestro_model_requests_total",
            agent="researcher",
            provider="anthropic",
            model="claude-sonnet-5",
            status="completed",
            fallback_index="0",
        )
        == 2.0
    )


async def test_model_failure_is_counted_before_it_propagates():
    """provider 장애가 요청 카운터에 남지 않으면 ModelRateLimited 류 알림이 침묵한다."""
    metrics = make_metrics()
    executor, _ = make_executor([RuntimeError("provider down")], metrics=metrics)

    await executor.execute(make_task(trace=GRAPH_TRACE))

    assert (
        value(
            metrics,
            "aaestro_model_requests_total",
            agent="researcher",
            provider="anthropic",
            model="claude-sonnet-5",
            status="failed",
            fallback_index="0",
        )
        == 1.0
    )


async def test_rate_limit_is_counted_under_its_own_status():
    """`ModelRateLimited` 알림은 **이 값으로** 필터한다.

    failed 로 뭉개면 알림이 영원히 침묵한다 — 05 status 표가 명시적으로
    경고하는 상황이다.
    """
    metrics = make_metrics()
    executor, _ = make_executor([rate_limited()], metrics=metrics)

    await executor.execute(make_task(trace=GRAPH_TRACE))

    assert (
        value(
            metrics,
            "aaestro_model_requests_total",
            agent="researcher",
            provider="anthropic",
            model="claude-sonnet-5",
            status="rate_limited",
            fallback_index="0",
        )
        == 1.0
    )


async def test_rate_limit_does_not_also_count_as_failed():
    """두 번 세면 실패율 알림이 rate limit 때마다 함께 울린다."""
    metrics = make_metrics()
    executor, _ = make_executor([rate_limited()], metrics=metrics)

    await executor.execute(make_task(trace=GRAPH_TRACE))

    assert (
        value(
            metrics,
            "aaestro_model_requests_total",
            agent="researcher",
            provider="anthropic",
            model="claude-sonnet-5",
            status="failed",
            fallback_index="0",
        )
        == 0.0
    )


# --- tool 호출 ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("tool", "expected_source"),
    [(SKILL_TOOL, "skillset"), (MCP_TOOL, "mcp")],
)
def test_tool_source_is_read_from_the_namespace(tool, expected_source):
    assert tool_source(tool) == expected_source


async def test_skillset_and_mcp_tools_are_counted_separately():
    metrics = make_metrics()
    executor, _ = make_executor([calls(SKILL_TOOL, MCP_TOOL), text("done")], metrics=metrics)

    await executor.execute(make_task(trace=GRAPH_TRACE))

    assert (
        value(
            metrics,
            "aaestro_tool_calls_total",
            agent="researcher",
            source="skillset",
            tool=SKILL_TOOL,
            status="completed",
        )
        == 1.0
    )
    assert (
        value(
            metrics,
            "aaestro_tool_calls_total",
            agent="researcher",
            source="mcp",
            tool=MCP_TOOL,
            status="completed",
        )
        == 1.0
    )


async def test_failed_tool_is_counted_as_failed():
    metrics = make_metrics()
    tools = FakeTools()
    tools.fail(MCP_TOOL, RuntimeError("transport lost"))
    executor, _ = make_executor([calls(MCP_TOOL), text("done")], metrics=metrics, tools=tools)

    await executor.execute(make_task(trace=GRAPH_TRACE))

    assert (
        value(
            metrics,
            "aaestro_tool_calls_total",
            agent="researcher",
            source="mcp",
            tool=MCP_TOOL,
            status="failed",
        )
        == 1.0
    )


async def test_timed_out_tool_is_counted_as_failed():
    """tool timeout 은 흔한 실패 모드다 — 카운터에서 빠지면 안 된다."""
    metrics = make_metrics()
    tools = FakeTools()
    tools.script(SKILL_TOOL, delay=10.0)
    executor, _ = make_executor(
        [calls(SKILL_TOOL), text("done")], metrics=metrics, tools=tools, tool_timeout_s=0.01
    )

    await executor.execute(make_task(trace=GRAPH_TRACE))

    assert (
        value(
            metrics,
            "aaestro_tool_calls_total",
            agent="researcher",
            source="skillset",
            tool=SKILL_TOOL,
            status="failed",
        )
        == 1.0
    )


async def test_unserializable_result_is_counted_as_failed():
    """결과를 실을 수 없으면 도구 실패다 — completed 로 세면 실패가 메트릭에서 사라진다."""
    metrics = make_metrics()
    tools = FakeTools()
    tools.script(SKILL_TOOL, result={(1, 2): 3})
    executor, _ = make_executor([calls(SKILL_TOOL), text("done")], metrics=metrics, tools=tools)

    result = await executor.execute(make_task(trace=GRAPH_TRACE))

    assert result.status is TaskStatus.COMPLETED
    labels = {"agent": "researcher", "source": "skillset", "tool": SKILL_TOOL}
    assert value(metrics, "aaestro_tool_calls_total", status="failed", **labels) == 1.0
    assert value(metrics, "aaestro_tool_calls_total", status="completed", **labels) == 0.0


async def test_result_whose_str_raises_is_counted_as_failed():
    class Unprintable:
        def __str__(self) -> str:
            raise RuntimeError("cannot print")

    metrics = make_metrics()
    tools = FakeTools()
    tools.script(SKILL_TOOL, result={"value": Unprintable()})
    executor, _ = make_executor([calls(SKILL_TOOL), text("done")], metrics=metrics, tools=tools)

    await executor.execute(make_task(trace=GRAPH_TRACE))

    labels = {"agent": "researcher", "source": "skillset", "tool": SKILL_TOOL}
    assert value(metrics, "aaestro_tool_calls_total", status="failed", **labels) == 1.0
    assert value(metrics, "aaestro_tool_calls_total", status="completed", **labels) == 0.0


# --- 계측은 선택적이다 ------------------------------------------------------


async def test_execution_works_without_any_metrics():
    """메트릭을 주입하지 않아도 전 경로가 무오류로 동작해야 한다."""
    tools = FakeTools()
    tools.fail(SKILL_TOOL, RuntimeError("boom"))
    executor, _ = make_executor([calls(SKILL_TOOL), text("done")], tools=tools)

    result = await executor.execute(make_task(trace=GRAPH_TRACE))

    # 도구 실패는 모델에 돌아가고 태스크는 모델의 답으로 끝난다 (#546)
    assert result.status is TaskStatus.COMPLETED


async def test_streaming_without_metrics_still_streams():
    executor, _ = make_executor([text("done")])

    events = [event async for event in executor.stream(make_task())]

    assert events


async def test_sibling_tools_are_counted_when_one_fails():
    """한 tool 이 실패해 나머지가 취소되면 그 시도는 카운터에서 사라진다."""
    metrics = make_metrics()
    tools = FakeTools()
    tools.fail(SKILL_TOOL, RuntimeError("boom"))
    tools.script(MCP_TOOL, delay=0.05)
    executor, _ = make_executor(
        [calls(SKILL_TOOL, MCP_TOOL), text("done")], metrics=metrics, tools=tools
    )

    await executor.execute(make_task(trace=GRAPH_TRACE))

    recorded = value(
        metrics,
        "aaestro_tool_calls_total",
        agent="researcher",
        source="mcp",
        tool=MCP_TOOL,
        status="completed",
    )
    assert recorded == 1.0


# --- graph 라벨 (#113) ---------------------------------------------------------


async def test_direct_requests_are_labelled_direct():
    """빈 문자열이면 '그래프 없음'과 '라벨을 못 채움'이 구분되지 않는다."""
    metrics = make_metrics()
    executor, _ = make_executor([text("done")], metrics=metrics)

    await executor.execute(make_task(node_id=None))

    assert (
        value(
            metrics,
            "aaestro_agent_tasks_total",
            agent="researcher",
            group="research",
            graph="direct",
            status="completed",
        )
        == 1.0
    )


async def test_the_graph_label_is_never_empty():
    """빈 라벨은 대시보드의 그래프별 집계를 무의미하게 만든다 (#113)."""
    metrics = make_metrics()
    executor, _ = make_executor([text("done")], metrics=metrics)

    await executor.execute(make_task())

    assert (
        value(
            metrics,
            "aaestro_agent_tasks_total",
            agent="researcher",
            group="research",
            graph="",
            status="completed",
        )
        == 0.0
    )


async def test_behaviour_does_not_depend_on_the_graph_name():
    """02 Rule 6 — 에이전트는 배선을 가정하지 않는다. 라벨로만 쓴다."""
    one, _ = make_executor([text("done")])
    other, _ = make_executor([text("done")])

    mine = await one.execute(make_task(trace=TraceContext(trace_id="t", graph="research-pipeline")))
    theirs = await other.execute(make_task(trace=TraceContext(trace_id="t", graph="feed-monitor")))

    assert mine.output == theirs.output
    assert mine.status == theirs.status


async def test_unregistered_tool_is_counted_under_the_fixed_unknown_label():
    """모델이 지어낸 이름이 시계열을 만들지 않는다 (#336) — 로그가 아니라 라벨만 접는다."""
    invented = "mcp__ghost__invented_by_model"
    metrics = make_metrics()
    tools = FakeTools()
    tools.fail(
        invented,
        AaestroError(category=ErrorCategory.MCP, code=ErrorCode.MCP_002, message="unknown tool"),
    )
    executor, _ = make_executor([calls(invented), text("done")], metrics=metrics, tools=tools)

    await executor.execute(make_task(trace=GRAPH_TRACE))

    labels = {"agent": "researcher", "source": "mcp", "status": "failed"}
    assert value(metrics, "aaestro_tool_calls_total", tool="unknown", **labels) == 1.0
    assert value(metrics, "aaestro_tool_calls_total", tool=invented, **labels) == 0.0


async def test_unregistered_skill_tool_is_counted_under_the_fixed_unknown_label():
    """skillset 쪽 미등록 경로 (MOD_001) 도 접는다 — 집합에서 MOD_001 을 빼면 실패해야 한다."""
    invented = "invented_by_model"
    metrics = make_metrics()
    tools = FakeTools()
    tools.fail(invented, unknown_tool(invented, "researcher"))
    executor, _ = make_executor([calls(invented), text("done")], metrics=metrics, tools=tools)

    await executor.execute(make_task(trace=GRAPH_TRACE))

    labels = {"agent": "researcher", "source": "skillset", "status": "failed"}
    assert value(metrics, "aaestro_tool_calls_total", tool="unknown", **labels) == 1.0
    assert value(metrics, "aaestro_tool_calls_total", tool=invented, **labels) == 0.0


@pytest.mark.parametrize("name", ["invented_by_model", "mcp__ghost__invented_by_model"])
def test_real_unknown_tool_code_is_in_the_unregistered_set(name):
    """판정 집합이 실제 unknown_tool 이 내는 코드와 갈라지면 라벨 방어가 조용히 풀린다."""
    assert unknown_tool(name, "researcher").code in UNREGISTERED_TOOL_CODES
