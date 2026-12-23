"""Direct tasks through the runtime (#396).

`DirectDispatcher` — id 발급, 레플리카 라우팅, 진행 중 표, steer 가 태스크를 **받은** 레플리카로
가는지, 끝나면 (완료 · 실패 · 소비자 이탈) 표에서 빠지는지.
"""

from __future__ import annotations

import asyncio

import pytest
from structlog.testing import capture_logs

from aaestro.core.agent import DIRECT_RUN_PREFIX, ModelUsage, TaskConfig, TaskResult, TaskStatus
from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.core.events import DoneEvent, ErrorEvent, TokenEvent
from aaestro.core.identifiers import is_ulid
from aaestro.runtime.direct import DirectDispatcher
from tests.fixtures.keys import ECHO
from tests.fixtures.waiting import reached


class Replica:
    """레플리카 하나의 Control API 대역 — 테스트가 놓아 줄 때까지 태스크를 붙잡는다."""

    def __init__(self, *, supported: bool = True) -> None:
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.closed = False
        self.failure: AaestroError | None = None
        self.supported = supported
        self.tasks: list = []
        self.steers: list[tuple[str, str, str]] = []

    async def invoke(self, task):
        self.tasks.append(task)
        self.started.set()
        await self.release.wait()
        if self.failure is not None:
            raise self.failure
        return TaskResult(
            task_id="agent-chose-this",
            status=TaskStatus.COMPLETED,
            output={"ok": True},
            usage=ModelUsage(input_tokens=3, output_tokens=5),
        )

    async def stream(self, task, *, opened=None):
        self.tasks.append(task)
        if opened is not None:
            await opened()
        try:
            yield TokenEvent(task_id="agent-chose-this", text="hi")
            self.started.set()
            await self.release.wait()
            if self.failure is not None:
                raise self.failure
            yield DoneEvent(task_id="agent-chose-this", usage=ModelUsage(input_tokens=2))
        finally:
            self.closed = True

    async def steer(self, task_id, text, *, by, steer_id=None):
        self.steers.append((task_id, text, by))
        return self.supported


class RoundRobin:
    """launcher 대역 — `route` 가 부를 때마다 다음 레플리카를 고른다."""

    def __init__(self, **replicas: list[Replica]) -> None:
        self._replicas = replicas
        self.unrouted: AaestroError | None = None

    def replicas_of(self, agent, *, deployment=None):
        return list(self._replicas.get(agent, []))

    def route(self, agent, *, deployment=None):
        if self.unrouted is not None:
            raise self.unrouted
        replicas = self._replicas[agent]
        replicas.append(replicas.pop(0))
        return replicas[-1]


def failure(code: ErrorCode = ErrorCode.RT_002) -> AaestroError:
    return AaestroError(category=ErrorCategory.RUNTIME, code=code, message="boom")


def test_prepare_issues_a_direct_run_with_no_node_and_no_graph():
    dispatcher = DirectDispatcher(RoundRobin(planner=[Replica()]))

    first = dispatcher.prepare("planner", {"q": 1}, TaskConfig(max_turns=3))
    second = dispatcher.prepare("planner", {"q": 1}, TaskConfig())

    request = first.request
    assert request.run_id.startswith(DIRECT_RUN_PREFIX)
    assert is_ulid(request.run_id.removeprefix(DIRECT_RUN_PREFIX))
    assert request.node_id is None
    assert request.trace.graph is None
    assert request.trace.trace_id == request.run_id
    assert request.input == {"q": 1}
    assert request.config.max_turns == 3
    assert (first.run_id, first.task_id) != (second.run_id, second.task_id)
    assert dispatcher.inflight == {}  # 준비만으로는 진행 중이 아니다


@pytest.mark.parametrize("name", ["Planner", "plan_ner", "-planner", "", "../planner"])
def test_prepare_with_a_malformed_name_is_val_002_without_the_value(name):
    dispatcher = DirectDispatcher(RoundRobin())

    with pytest.raises(AaestroError) as exc_info:
        dispatcher.prepare(name, {}, TaskConfig())

    assert exc_info.value.code == ErrorCode.VAL_002
    assert exc_info.value.details == {"field": "name"}


def test_prepare_for_an_agent_that_is_not_deployed_is_nf_001():
    dispatcher = DirectDispatcher(RoundRobin(planner=[Replica()]))

    with pytest.raises(AaestroError) as exc_info:
        dispatcher.prepare("writer", {}, TaskConfig())

    assert exc_info.value.code == ErrorCode.NF_001
    assert exc_info.value.message == "agent is not deployed"


def test_prepare_without_a_ready_replica_keeps_rt_009():
    launcher = RoundRobin(planner=[Replica()])
    launcher.unrouted = AaestroError(
        category=ErrorCategory.RUNTIME, code=ErrorCode.RT_009, message="x", retryable=True
    )

    with pytest.raises(AaestroError) as exc_info:
        DirectDispatcher(launcher).prepare("planner", {}, TaskConfig())

    assert exc_info.value.code == ErrorCode.RT_009
    assert exc_info.value.retryable


async def test_invoke_is_tracked_while_running_and_steerable():
    replica = Replica()
    dispatcher = DirectDispatcher(RoundRobin(planner=[replica]))
    task = dispatcher.prepare("planner", {}, TaskConfig())

    call = asyncio.create_task(dispatcher.invoke(task))
    await reached(replica.started, call)
    receipt = await dispatcher.steer(task.run_id, "look at 2024", by="alice")
    replica.release.set()
    result = await call

    assert replica.tasks == [task.request]
    assert replica.steers == [(task.task_id, "look at 2024", "alice")]
    assert (receipt.task_id, receipt.agent, receipt.supported) == (task.task_id, "planner", True)
    assert result.status == TaskStatus.COMPLETED
    assert dispatcher.inflight == {}


async def test_a_failed_invoke_leaves_nothing_in_flight():
    replica = Replica()
    replica.failure = failure()
    replica.release.set()
    dispatcher = DirectDispatcher(RoundRobin(planner=[replica]))
    task = dispatcher.prepare("planner", {}, TaskConfig())

    with pytest.raises(AaestroError):
        await dispatcher.invoke(task)

    assert dispatcher.inflight == {}


async def test_steer_reaches_the_replica_that_took_the_stream():
    """이름으로 다시 라우팅하면 round-robin 이 다른 레플리카를 고른다."""
    first, second = Replica(), Replica()
    dispatcher = DirectDispatcher(RoundRobin(planner=[first, second]))
    task = dispatcher.prepare("planner", {}, TaskConfig())
    took, other = (first, second) if task.client is first else (second, first)

    events = dispatcher.stream(task)
    assert isinstance(await anext(events), TokenEvent)
    await dispatcher.steer(task.run_id, "go", by="alice")
    took.release.set()
    rest = [event async for event in events]

    assert took.steers == [(task.task_id, "go", "alice")]
    assert other.steers == []
    assert isinstance(rest[-1], DoneEvent)
    assert dispatcher.inflight == {}


async def test_steer_after_the_task_ended_or_for_an_unknown_run_is_nf_001():
    replica = Replica()
    replica.release.set()
    dispatcher = DirectDispatcher(RoundRobin(planner=[replica]))
    task = dispatcher.prepare("planner", {}, TaskConfig())
    await dispatcher.invoke(task)

    for run_id in (task.run_id, f"{DIRECT_RUN_PREFIX}never"):
        with pytest.raises(AaestroError) as exc_info:
            await dispatcher.steer(run_id, "go", by="alice")
        assert exc_info.value.code == ErrorCode.NF_001
    assert replica.steers == []


async def test_stream_events_carry_the_issued_task_id():
    replica = Replica()
    replica.release.set()
    dispatcher = DirectDispatcher(RoundRobin(planner=[replica]))
    task = dispatcher.prepare("planner", {}, TaskConfig())

    events = [event async for event in dispatcher.stream(task)]

    assert [event.task_id for event in events] == [task.task_id, task.task_id]


async def test_an_upstream_failure_mid_stream_ends_with_one_error_event():
    replica = Replica()
    replica.failure = failure()
    replica.release.set()
    dispatcher = DirectDispatcher(RoundRobin(planner=[replica]))
    task = dispatcher.prepare("planner", {}, TaskConfig())

    events = [event async for event in dispatcher.stream(task)]

    assert isinstance(events[-1], ErrorEvent)
    assert events[-1].error.code == ErrorCode.RT_002
    assert events[-1].task_id == task.task_id
    assert dispatcher.inflight == {}


async def test_a_consumer_that_leaves_clears_the_table_and_closes_the_upstream():
    replica = Replica()
    dispatcher = DirectDispatcher(RoundRobin(planner=[replica]))
    task = dispatcher.prepare("planner", {}, TaskConfig())

    events = dispatcher.stream(task)
    await anext(events)
    assert task.run_id in dispatcher.inflight
    await events.aclose()

    assert dispatcher.inflight == {}
    assert replica.closed


async def test_the_completion_log_carries_ids_and_tokens_not_the_input():
    replica = Replica()
    replica.release.set()
    dispatcher = DirectDispatcher(RoundRobin(planner=[replica]))
    task = dispatcher.prepare("planner", {"secret": "do-not-log"}, TaskConfig())

    with capture_logs() as logs:
        await dispatcher.invoke(task)

    [line] = [line for line in logs if line["event"] == "direct task completed"]
    assert line["graph"] == "direct"
    assert (line["run_id"], line["task_id"], line["agent"]) == (
        task.run_id,
        task.task_id,
        "planner",
    )
    assert (line["status"], line["input_tokens"], line["output_tokens"]) == ("completed", 3, 5)
    assert isinstance(line["duration_ms"], int)
    assert "do-not-log" not in str(logs)


async def test_a_value_error_of_our_own_is_not_blamed_on_the_agent():
    """계약 밖 응답으로 읽는 것은 파싱 · 검증 실패뿐이다 — 그 밖의 ValueError 는 그대로 올라간다."""
    replica = Replica()
    replica.failure = ValueError("dispatcher bug")  # type: ignore[assignment]
    replica.release.set()
    dispatcher = DirectDispatcher(RoundRobin(planner=[replica]))
    task = dispatcher.prepare("planner", {}, TaskConfig())

    with pytest.raises(ValueError, match="dispatcher bug"):
        await dispatcher.invoke(task)

    assert dispatcher.inflight == {}


# --- 보관한 취소 (#750) -----------------------------------------------------------------


def not_tracked() -> AaestroError:
    return AaestroError(category=ErrorCategory.NOT_FOUND, code=ErrorCode.NF_001, message="nf")


class LateReplica(Replica):
    """취소에 스크립트된 답을 차례로 낸다 (``None`` 은 성공) — 정해진 수의 이벤트 뒤 끝난다."""

    def __init__(self, answers: list[AaestroError | None], events: int = 3) -> None:
        super().__init__()
        self.answers = answers
        self.cancels = 0
        self.events = events
        self.answering = asyncio.Event()  # 있으면 취소 답을 이것이 열릴 때까지 늦춘다
        self.answering.set()
        self.asked = asyncio.Event()

    async def cancel(self, task_id):
        self.cancels += 1
        self.asked.set()
        await self.answering.wait()
        answer = self.answers.pop(0) if self.answers else None
        if answer is not None:
            raise answer

    async def stream(self, task, *, opened=None):
        self.tasks.append(task)
        if opened is not None:
            await opened()
        for _ in range(self.events):
            yield TokenEvent(task_id="x", text="t")
        yield DoneEvent(task_id="x")


async def test_a_held_cancel_and_the_stream_mark_are_gone_once_the_task_ends():
    replica = LateReplica([not_tracked()])
    dispatcher = DirectDispatcher(RoundRobin(planner=[replica]))
    task = dispatcher.prepare("planner", {}, TaskConfig())
    dispatcher.track(task)

    assert (await dispatcher.cancel(task.run_id)).held
    [event async for event in dispatcher.stream(task)]

    assert dispatcher.inflight == {}
    assert dispatcher._held == set() and dispatcher._streams == set()


async def test_a_stream_that_ends_while_the_agent_answers_404_is_nf_001_and_holds_nothing():
    replica = LateReplica([not_tracked()])
    replica.answering.clear()
    dispatcher = DirectDispatcher(RoundRobin(planner=[replica]))
    task = dispatcher.prepare("planner", {}, TaskConfig())
    dispatcher.track(task)

    cancelling = asyncio.create_task(dispatcher.cancel(task.run_id))
    await reached(replica.asked, cancelling)
    dispatcher.release(task)  # 기다리는 사이 스트림이 끝났다
    replica.answering.set()

    with pytest.raises(AaestroError) as exc_info:
        await cancelling
    assert exc_info.value.code == ErrorCode.NF_001
    assert dispatcher._held == set()


async def test_a_delivered_held_cancel_is_not_sent_again_on_later_events():
    # 처음 404 (보관) → 응답을 연 직후 404 → 첫 이벤트에 성공 → 그 뒤 이벤트 둘에는 보내지 않는다
    replica = LateReplica([not_tracked(), not_tracked(), None], events=4)
    dispatcher = DirectDispatcher(RoundRobin(planner=[replica]))
    task = dispatcher.prepare("planner", {}, TaskConfig())
    dispatcher.track(task)

    await dispatcher.cancel(task.run_id)
    dispatcher._held.discard(task.run_id)  # 열기 전 보관은 업스트림을 열지 않는다 — 연 뒤를 보려고
    stream = dispatcher.stream(task)
    first = await anext(stream)  # 업스트림을 열었다 (표식 없음)
    dispatcher._held.add(task.run_id)  # 연 뒤 보관된 취소 — 다음 이벤트부터 다시 보낸다
    rest = [event async for event in stream]

    assert isinstance(first, TokenEvent) and isinstance(rest[-1], DoneEvent)
    assert replica.cancels == 3  # 첫 cancel + 404 하나 + 성공 하나 — 남은 이벤트에는 없다


async def test_a_held_cancel_that_fails_otherwise_is_dropped_with_one_warning():
    timeout = AaestroError(
        category=ErrorCategory.TIMEOUT, code=ErrorCode.NET_002, message="slow", retryable=True
    )
    replica = LateReplica([not_tracked(), timeout], events=3)
    dispatcher = DirectDispatcher(RoundRobin(planner=[replica]))
    task = dispatcher.prepare("planner", {}, TaskConfig())
    dispatcher.track(task)

    await dispatcher.cancel(task.run_id)
    dispatcher._held.discard(task.run_id)
    stream = dispatcher.stream(task)
    await anext(stream)
    dispatcher._held.add(task.run_id)
    with capture_logs() as logs:
        [event async for event in stream]

    assert replica.cancels == 2  # timeout 뒤에는 다시 보내지 않는다
    assert [e["error_code"] for e in logs if e["event"] == "held cancel not delivered"] == [
        "NET_002"
    ]


async def test_release_does_not_drop_another_task_with_the_same_run_id():
    from dataclasses import replace

    dispatcher = DirectDispatcher(RoundRobin(planner=[Replica()]))
    task = dispatcher.prepare("planner", {}, TaskConfig())
    dispatcher.track(task)

    dispatcher.release(replace(task))  # 같은 run id 의 다른 태스크 객체

    assert dispatcher.inflight == {task.run_id: task}


async def test_a_cancel_held_after_the_agent_answered_the_stream_is_resent_at_once():
    """에이전트가 취소를 스트림 요청보다 먼저 처리해 404 — 그 사이 스트림 응답이 와서 응답 직후
    재전송은 이미 지났다. 다음 이벤트를 기다리지 않고 그 자리에서 다시 보낸다."""
    replica = LateReplica([not_tracked(), None], events=3)
    dispatcher = DirectDispatcher(RoundRobin(planner=[replica]))
    task = dispatcher.prepare("planner", {}, TaskConfig())
    dispatcher.track(task)
    stream = dispatcher.stream(task)
    await anext(stream)  # 응답이 왔다 — 보관한 취소가 없어 다시 보낼 것도 없었다

    receipt = await dispatcher.cancel(task.run_id)

    assert replica.cancels == 2 and not receipt.held
    assert dispatcher._held == set()
    await stream.aclose()


# --- 같은 에이전트를 여러 배포가 띄울 때 (#476) ------------------------------------------


async def _echo_in(*deployments: str):
    from aaestro.runtime.docker.engine import DockerEngine
    from aaestro.runtime.launcher import AgentLauncher
    from tests.fixtures.fake_docker import FakeDockerClient
    from tests.unit.runtime.test_replicas import manifest

    launcher = AgentLauncher(engine=DockerEngine(client=FakeDockerClient()))
    for deployment in deployments:
        await launcher.start(manifest(), replica=0, deployment=deployment)
    return launcher


async def test_several_deployments_of_the_agent_need_a_selector():
    dispatcher = DirectDispatcher(await _echo_in("dep-a", "dep-b"))

    with pytest.raises(AaestroError) as caught:
        dispatcher.prepare(ECHO, {}, TaskConfig())

    assert caught.value.code == ErrorCode.RT_010
    assert caught.value.details["deployments"] == ["dep-a", "dep-b"]


async def test_the_selector_picks_that_deployments_replica():
    launcher = await _echo_in("dep-a", "dep-b")
    dispatcher = DirectDispatcher(launcher)

    task = dispatcher.prepare(ECHO, {}, TaskConfig(), deployment="dep-b")

    [expected] = launcher.replicas_of(ECHO, deployment="dep-b")
    assert task.client is expected.client


async def test_a_selected_deployment_without_the_agent_is_nf_001():
    dispatcher = DirectDispatcher(await _echo_in("dep-a", "dep-b"))

    with pytest.raises(AaestroError) as caught:
        dispatcher.prepare(ECHO, {}, TaskConfig(), deployment="dep-zzz")

    assert caught.value.code == ErrorCode.NF_001
    assert "dep-zzz" not in str(caught.value.payload())


async def test_one_deployment_needs_no_selector():
    launcher = await _echo_in("dep-a")

    task = DirectDispatcher(launcher).prepare(ECHO, {}, TaskConfig())

    assert task.client is launcher.replicas_of(ECHO)[0].client
