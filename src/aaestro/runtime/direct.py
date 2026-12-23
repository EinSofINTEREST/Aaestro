"""Direct tasks — a single task sent to a deployed agent outside any graph run.

그래프 run 과 무관하게 배포된 에이전트에 태스크 하나를 보낸다 (02 Direct Requests, #396).
run 저장소 · checkpointer 를 거치지 않는다 — direct 태스크는 어떤 graph run 의 state 도 읽거나
쓰지 않는다 (Direct Request Rules 3). 진행 중 태스크는 이 프로세스 메모리에만 있다: steer 가
그 태스크를 **받은** 레플리카를 찾는 데 쓰고, 끝나면 지운다.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast
from uuid import uuid4

import structlog

from aaestro.core.agent import (
    DIRECT_RUN_PREFIX,
    ModelUsage,
    TaskConfig,
    TaskRequest,
    TaskResult,
    TaskStatus,
    TraceContext,
)
from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.core.events import DoneEvent, ErrorEvent
from aaestro.core.identifiers import new_ulid
from aaestro.core.manifest import NAME_PATTERN

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from aaestro.core.events import TaskEvent
    from aaestro.runtime.control import ControlClient
    from aaestro.runtime.launcher import AgentLauncher

DIRECT_GRAPH = "direct"
"""로그의 ``graph`` — 그래프 밖 태스크 (05 의 ``graph`` 라벨 규칙과 같은 값)."""

NO_TERMINAL_EVENT = "agent stream ended without a terminal event"

log = structlog.get_logger(__name__)


@dataclass(frozen=True)
class DirectTask:
    """A direct task and the replica that takes it.

    direct 태스크 하나와 그것을 받는 레플리카의 클라이언트. steer 는 이 클라이언트로 간다 —
    이름으로 다시 라우팅하면 round-robin 이 다른 레플리카를 고른다.
    """

    request: TaskRequest
    agent: str
    client: ControlClient

    @property
    def run_id(self) -> str:
        """control plane 이 발급한 ``direct-`` run id."""
        return self.request.run_id

    @property
    def task_id(self) -> str:
        """control plane 이 발급한 task id."""
        return self.request.task_id


@dataclass(frozen=True)
class DirectCancelReceipt:
    """Where a direct cancel went and whether it is held for the stream to resend.

    ``held`` 가 True 면 에이전트가 아직 그 태스크를 추적하지 않아 (``NF_001``) 취소를 보관했다 —
    스트림이 업스트림을 열기 전이면 열지 않고, 열었으면 다음 업스트림 이벤트 때 다시 보낸다.
    """

    task_id: str
    agent: str
    held: bool


@dataclass(frozen=True)
class DirectSteerReceipt:
    """Where a direct steer went and whether the agent could take it.

    ``supported`` 가 False 면 그 실행기가 steer 를 지원하지 않아 아무것도 대기되지 않았다.
    """

    task_id: str
    agent: str
    supported: bool


class DirectDispatcher:
    """Sends direct tasks to deployed agents and tracks the ones in flight.

    배포된 에이전트에 direct 태스크를 보내고 진행 중인 것을 추적한다.

    Attributes:
        inflight: ``run_id`` → 진행 중 태스크. ``invoke`` · ``stream`` 이 도는 동안만 있다 —
            넣고 빼는 사이에 await 가 없어 락이 필요 없다. 스트림은 id 를 응답 헤더로 먼저
            알리므로 라우트가 헤더 전에 ``track`` 하고, 응답이 끝날 때 ``release`` 한다.
    """

    def __init__(self, launcher: AgentLauncher) -> None:
        self._launcher = launcher
        self.inflight: dict[str, DirectTask] = {}
        # 스트림 태스크의 run id — 보관한 취소를 다시 보낼 수 있는 것은 스트림뿐이다
        self._streams: set[str] = set()
        # 에이전트가 아직 추적 전이라 보관한 취소 — 태스크 수명 동안만 (release 가 지운다)
        self._held: set[str] = set()
        # 에이전트가 스트림 요청에 답한 태스크 — 그 뒤 보관한 취소는 바로 다시 보낸다
        self._opened: set[str] = set()

    def track(self, task: DirectTask) -> None:
        """Mark a stream task in flight before its ids are announced.

        스트림 태스크를 진행 중으로 올린다 — id 를 알리기 전에. 헤더 뒤의 취소 · steer 가
        ``NF_001`` 이 되지 않게. 짝은 ``release`` 다 (생성기가 시작되지 않아도 응답이 부른다).
        """
        self.inflight[task.run_id] = task
        self._streams.add(task.run_id)

    def close_unstarted(self, task: DirectTask) -> None:
        """Release a stream whose relay never ran, logging its end once.

        응답이 끝날 때 부른다. 중계 생성기가 돌았으면 그쪽이 이미 빼고 종료를 남겼으므로 아무 일도
        없다 — 남아 있으면 생성기가 시작되지 않은 것이다 (헤더를 보내다 끊김).
        """
        if self.inflight.get(task.run_id) is task:
            self.release(task)
            # 시작 시각을 들고 있지 않다 — 시작하지 않은 태스크라 경과는 0 으로 남긴다
            _log_end(task, TaskStatus.CANCELED, ModelUsage(), time.monotonic())

    def release(self, task: DirectTask) -> None:
        """Forget a task and its held cancel — idempotent."""
        if self.inflight.get(task.run_id) is task:
            del self.inflight[task.run_id]
            self._streams.discard(task.run_id)
            self._held.discard(task.run_id)
            self._opened.discard(task.run_id)

    def prepare(
        self,
        agent: str,
        task_input: dict[str, Any],
        config: TaskConfig,
        *,
        deployment: str | None = None,
    ) -> DirectTask:
        """Issue ids and pick the replica — no I/O.

        id 를 발급하고 레플리카를 고릅니다. 호출자는 응답 전에 id 를 알 수 있습니다 (stream 헤더).
        ``deployment`` 를 주면 그 배포의 레플리카만 고릅니다 (#476) — 같은 에이전트를 여러 배포가
        띄우면 생략할 수 없습니다.

        Raises:
            AaestroError: VALIDATION/``VAL_002`` for a malformed agent name; NOT_FOUND/``NF_001``
                if the agent is not deployed here (or not in the named deployment);
                RUNTIME/``RT_010`` if several deployments run it and none is named;
                RUNTIME/``RT_009`` if no replica is ready.
        """
        if not NAME_PATTERN.fullmatch(agent):
            # 경로의 값은 호출자가 고른 문자열이다 — 싣지 않는다
            raise AaestroError(
                category=ErrorCategory.VALIDATION,
                code=ErrorCode.VAL_002,
                message="invalid agent name",
                details={"field": "name"},
            )
        if not self._launcher.replicas_of(agent, deployment=deployment):
            # 지목한 배포 id 는 호출자 문자열이다 — 싣지 않는다
            raise AaestroError(
                category=ErrorCategory.NOT_FOUND,
                code=ErrorCode.NF_001,
                message="agent is not deployed",
                agent=agent,
            )
        client = self._launcher.route(agent, deployment=deployment)
        run_id = f"{DIRECT_RUN_PREFIX}{new_ulid()}"
        request = TaskRequest(
            task_id=str(uuid4()),
            run_id=run_id,
            node_id=None,
            input=task_input,
            config=config,
            trace=TraceContext(trace_id=run_id, graph=None),
        )
        return DirectTask(request=request, agent=agent, client=client)

    async def invoke(self, task: DirectTask) -> TaskResult:
        """Run a direct task synchronously.

        direct 태스크를 동기 실행합니다.

        Raises:
            AaestroError: On transport, timeout, or non-2xx responses — ``ControlClient`` 의 변환.
        """
        started = time.monotonic()
        self.inflight[task.run_id] = task
        try:
            result = await task.client.invoke(task.request)
        except AaestroError:
            _log_end(task, TaskStatus.FAILED, ModelUsage(), started)
            raise
        finally:
            self.release(task)
        _log_end(task, result.status, result.usage, started)
        return result

    async def stream(self, task: DirectTask) -> AsyncGenerator[TaskEvent, None]:
        """Relay a direct task's events.

        direct 태스크의 이벤트를 중계합니다. 업스트림의 ``AaestroError`` 는 종료 이벤트
        ``ErrorEvent`` 하나로 바꿉니다 — 호출자는 이미 응답 헤더를 받았습니다. 이벤트의
        ``task_id`` 는 control plane 이 발급한 값으로 맞춥니다.
        """
        started = time.monotonic()
        status: str = TaskStatus.CANCELED  # 종료 이벤트를 내기 전에 끝나면 소비자가 떠난 것이다
        usage = ModelUsage()
        # ControlClient.stream 은 async generator 다 — 선언 타입이 AsyncIterator 일 뿐이다
        upstream = cast(
            "AsyncGenerator[TaskEvent, None]",
            task.client.stream(task.request, opened=lambda: self._on_opened(task)),
        )
        self.track(task)
        try:
            terminal: DoneEvent | ErrorEvent | None = None
            if task.run_id in self._held:
                # 업스트림을 열기 전에 온 취소 — 열지 않는다 (에이전트에서 시작하지 않는다)
                terminal = DoneEvent(task_id=task.task_id, status=TaskStatus.CANCELED)
            try:
                if terminal is None:
                    async for event in upstream:
                        if isinstance(event, DoneEvent | ErrorEvent):
                            # 종료 이벤트는 하나다 — 그 뒤의 것은 중계하지 않는다 (02 API Rules 6)
                            terminal = event
                            break
                        # 응답을 연 뒤에 보관된 취소 (그 사이 에이전트가 404 로 답했다) — 다시
                        await self._resend_held(task)
                        yield event.model_copy(update={"task_id": task.task_id})
            except AaestroError as err:
                # 깨진 프레임 · 모르는 이벤트도 여기다 — ControlClient 가 RT_002 로 바꿔 온다
                terminal = ErrorEvent(task_id=task.task_id, error=err.payload())
            if terminal is None:
                error = _no_terminal_event(task)
                terminal = ErrorEvent(task_id=task.task_id, error=error.payload())
            # 결과는 닫기 전에 정한다 — 연결을 닫다 난 실패가 받은 결과를 바꾸지 않게
            if isinstance(terminal, DoneEvent):
                status, usage = terminal.status, terminal.usage
            else:
                status, usage = TaskStatus.FAILED, terminal.usage or usage
            await _close(task, upstream)
            yield terminal.model_copy(update={"task_id": task.task_id})
        finally:
            self.release(task)
            try:
                await _close(task, upstream)  # 소비자가 떠난 경우 — 이미 닫혔으면 아무 일도 없다
            finally:
                _log_end(task, status, usage, started)

    async def cancel(self, run_id: str) -> DirectCancelReceipt:
        """Forward a cancel to the replica that took a direct task in flight.

        진행 중 direct 태스크를 받은 레플리카에 취소를 보냅니다 — 다시 라우팅하지 않습니다.
        접수이지 반영이 아닙니다. 스트림인데 에이전트가 ``NF_001`` (아직 추적 전 — 또는 방금
        끝냄) 로 답하면 취소를 보관하고 ``held`` 로 돌려줍니다.

        Raises:
            AaestroError: NOT_FOUND/``NF_001`` if no direct task with this run id is in flight
                here, or the agent's ``NF_001`` for an ``invoke`` task; other agent refusals and
                transport failures pass through ``ControlClient`` unchanged.
        """
        task = self.inflight.get(run_id)
        if task is None:
            raise _not_in_flight()
        try:
            await task.client.cancel(task.task_id)
        except AaestroError as err:
            # invoke 는 보관하지 않는다. 기다리는 사이 스트림이 끝났으면 release 가 _streams 에서
            # 뺐다 — 보관할 태스크가 없으므로 NF_001 그대로
            if err.code != ErrorCode.NF_001 or run_id not in self._streams:
                raise
            self._held.add(run_id)
            log.info(
                "cancel held until the agent tracks the task",
                agent=task.agent,
                graph=DIRECT_GRAPH,
                run_id=run_id,
                task_id=task.task_id,
            )
            if run_id in self._opened:
                # 404 를 기다리는 사이 에이전트가 스트림에 답했다 (응답 직후 재전송은 이미 지났다) —
                # 다음 이벤트를 기다리지 않고 지금 다시 보낸다
                await self._resend_held(task)
            held = run_id in self._held
            return DirectCancelReceipt(task_id=task.task_id, agent=task.agent, held=held)
        _log_forwarded(task)
        return DirectCancelReceipt(task_id=task.task_id, agent=task.agent, held=False)

    async def _on_opened(self, task: DirectTask) -> None:
        """에이전트가 스트림 요청에 답했다 — 표시하고, 보관한 취소가 있으면 다시 보낸다."""
        self._opened.add(task.run_id)
        await self._resend_held(task)

    async def _resend_held(self, task: DirectTask) -> None:
        """보관한 취소가 있으면 다시 보낸다 — 업스트림 응답을 연 직후와 이벤트마다.

        닿으면 표식을 지운다. 또 ``NF_001`` 이면 남긴다 (다음 이벤트에 다시). 그 밖의 실패
        (timeout · 연결) 는 표식을 버리고 WARN 한 번 — 이벤트마다 취소 상한만큼 중계를 막지 않게.
        """
        if task.run_id not in self._held:
            return
        try:
            await task.client.cancel(task.task_id)
        except AaestroError as err:
            if err.code == ErrorCode.NF_001:
                return
            self._held.discard(task.run_id)
            log.warning(
                "held cancel not delivered",
                agent=task.agent,
                graph=DIRECT_GRAPH,
                run_id=task.run_id,
                task_id=task.task_id,
                error_code=str(err.code),
            )
            return
        self._held.discard(task.run_id)
        _log_forwarded(task)

    async def steer(
        self, run_id: str, text: str, *, by: str, steer_id: str | None = None
    ) -> DirectSteerReceipt:
        """Forward an operator instruction to a direct task in flight.

        진행 중 direct 태스크를 받은 레플리카에 운영자 지시를 전달합니다. 접수이지 반영이
        아닙니다.

        Raises:
            AaestroError: NOT_FOUND/``NF_001`` if no direct task with this run id is in flight
                here (끝났거나, 모르거나, 다른 control plane 인스턴스의 것). The agent's own
                refusals pass through ``ControlClient`` unchanged.
        """
        task = self.inflight.get(run_id)
        if task is None:
            raise _not_in_flight()
        supported = await task.client.steer(task.task_id, text, by=by, steer_id=steer_id)
        log.info(
            "steer forwarded to agent",
            agent=task.agent,
            graph=DIRECT_GRAPH,
            run_id=run_id,
            task_id=task.task_id,
            steered_by=by,
            **({"steer_id": steer_id} if steer_id is not None else {}),
            text_chars=len(text),
            supported=supported,
        )
        return DirectSteerReceipt(task_id=task.task_id, agent=task.agent, supported=supported)


def _log_forwarded(task: DirectTask) -> None:
    log.info(
        "cancel forwarded to agent",
        agent=task.agent,
        graph=DIRECT_GRAPH,
        run_id=task.run_id,
        task_id=task.task_id,
    )


def _not_in_flight() -> AaestroError:
    """끝났거나 · 모르거나 · 다른 control plane 인스턴스의 direct 태스크."""
    return AaestroError(
        category=ErrorCategory.NOT_FOUND,
        code=ErrorCode.NF_001,
        # 호출자가 준 run id 는 반사하지 않는다 (02 API Rules 3)
        message="direct task is not in flight",
    )


async def _close(task: DirectTask, upstream: AsyncGenerator[TaskEvent, None]) -> None:
    """업스트림 연결을 닫는다 — 닫기 실패는 결과를 바꾸지 않으므로 WARN 으로만 남긴다.

    ``CancelledError`` · ``GeneratorExit`` 같은 ``BaseException`` 은 그대로 전파한다.
    """
    try:
        await upstream.aclose()
    except Exception as err:
        log.warning(
            "direct task upstream close failed",
            agent=task.agent,
            graph=DIRECT_GRAPH,
            run_id=task.run_id,
            task_id=task.task_id,
            error_type=type(err).__name__,
            **({"error_code": str(err.code)} if isinstance(err, AaestroError) else {}),
        )


def _no_terminal_event(task: DirectTask) -> AaestroError:
    """에이전트 스트림이 종료 이벤트 없이 끝났다 — 깨진 본문 · 프레임은 ControlClient 가 바꾼다."""
    return AaestroError(
        category=ErrorCategory.RUNTIME,
        code=ErrorCode.RT_002,
        message=NO_TERMINAL_EVENT,
        agent=task.agent,
        task_id=task.task_id,
    )


def _log_end(task: DirectTask, status: str, usage: ModelUsage, started: float) -> None:
    # 입력 · 출력 본문은 싣지 않는다 — 크기와 출처만
    log.info(
        "direct task completed",
        agent=task.agent,
        graph=DIRECT_GRAPH,
        run_id=task.run_id,
        task_id=task.task_id,
        status=str(status),
        input_tokens=usage.input_tokens,
        output_tokens=usage.output_tokens,
        duration_ms=int((time.monotonic() - started) * 1000),
    )


__all__ = [
    "DIRECT_GRAPH",
    "DirectCancelReceipt",
    "DirectDispatcher",
    "DirectSteerReceipt",
    "DirectTask",
]
