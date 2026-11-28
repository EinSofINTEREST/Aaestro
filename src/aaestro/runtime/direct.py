"""Direct tasks — a single task sent to a deployed agent outside any graph run.

그래프 run 과 무관하게 배포된 에이전트에 태스크 하나를 보낸다 (02 Direct Requests, #396).
run 저장소 · checkpointer 를 거치지 않는다 — direct 태스크는 어떤 graph run 의 state 도 읽거나
쓰지 않는다 (Direct Request Rules 3). 진행 중 태스크는 이 프로세스 메모리에만 있다: steer 가
그 태스크를 **받은** 레플리카를 찾는 데 쓰고, 끝나면 지운다.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast
from uuid import uuid4

import structlog
from pydantic import ValidationError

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
from aaestro.core.manifest import NAME_PATTERN

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from aaestro.core.events import TaskEvent
    from aaestro.runtime.control import ControlClient
    from aaestro.runtime.launcher import AgentLauncher

DIRECT_GRAPH = "direct"
"""로그의 ``graph`` — 그래프 밖 태스크 (05 의 ``graph`` 라벨 규칙과 같은 값)."""

BROKEN_RESULT = "agent returned a result outside the control api contract"
BROKEN_EVENT = "agent stream sent an event outside the control api contract"
NO_TERMINAL_EVENT = "agent stream ended without a terminal event"

BROKEN_REPLY = (json.JSONDecodeError, UnicodeDecodeError, RecursionError, ValidationError)
"""에이전트의 계약 밖 응답이 ``ControlClient`` 의 파싱 · 검증에서 내는 것 — 깨진 JSON,
UTF-8 이 아닌 ``/invoke`` 본문 (``Response.json`` 은 바이트를 디코드한다), 너무 깊은 중첩
(``json.loads`` · pydantic), 스키마 위반. 그 밖의 예외는 dispatcher 의 결함이라 덮지 않는다."""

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
            넣고 빼는 사이에 await 가 없어 락이 필요 없다.
    """

    def __init__(self, launcher: AgentLauncher) -> None:
        self._launcher = launcher
        self.inflight: dict[str, DirectTask] = {}

    def prepare(self, agent: str, task_input: dict[str, Any], config: TaskConfig) -> DirectTask:
        """Issue ids and pick the replica — no I/O.

        id 를 발급하고 레플리카를 고릅니다. 호출자는 응답 전에 id 를 알 수 있습니다 (stream 헤더).

        Raises:
            AaestroError: VALIDATION/``VAL_002`` for a malformed agent name; NOT_FOUND/``NF_001``
                if the agent is not deployed here; RUNTIME/``RT_009`` if no replica is ready.
        """
        if not NAME_PATTERN.fullmatch(agent):
            # 경로의 값은 호출자가 고른 문자열이다 — 싣지 않는다
            raise AaestroError(
                category=ErrorCategory.VALIDATION,
                code=ErrorCode.VAL_002,
                message="invalid agent name",
                details={"field": "name"},
            )
        if not self._launcher.replicas_of(agent):
            raise AaestroError(
                category=ErrorCategory.NOT_FOUND,
                code=ErrorCode.NF_001,
                message="agent is not deployed",
                agent=agent,
            )
        client = self._launcher.route(agent)
        run_id = f"{DIRECT_RUN_PREFIX}{uuid4().hex}"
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
        except BROKEN_REPLY as err:
            # 계약 밖 응답 (깨진 JSON · TaskResult 검증 실패) — 에이전트는 신뢰 경계 밖이다
            _log_end(task, TaskStatus.FAILED, ModelUsage(), started)
            raise _broken_contract(task, err, BROKEN_RESULT) from None
        finally:
            self.inflight.pop(task.run_id, None)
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
        upstream = cast("AsyncGenerator[TaskEvent, None]", task.client.stream(task.request))
        self.inflight[task.run_id] = task
        try:
            terminal: DoneEvent | ErrorEvent | None = None
            try:
                async for event in upstream:
                    if isinstance(event, DoneEvent | ErrorEvent):
                        # 종료 이벤트는 하나다 — 그 뒤의 것은 중계하지 않는다 (02 API Rules 6)
                        terminal = event
                        break
                    yield event.model_copy(update={"task_id": task.task_id})
            except AaestroError as err:
                terminal = ErrorEvent(task_id=task.task_id, error=err.payload())
            except BROKEN_REPLY as err:
                # 깨진 프레임 · 모르는 이벤트 — 값과 예외 문자열은 싣지 않는다
                error = _broken_contract(task, err, BROKEN_EVENT)
                terminal = ErrorEvent(task_id=task.task_id, error=error.payload())
            if terminal is None:
                error = _broken_contract(task, None, NO_TERMINAL_EVENT)
                terminal = ErrorEvent(task_id=task.task_id, error=error.payload())
            # 결과는 닫기 전에 정한다 — 연결을 닫다 난 실패가 받은 결과를 바꾸지 않게
            if isinstance(terminal, DoneEvent):
                status, usage = terminal.status, terminal.usage
            else:
                status, usage = TaskStatus.FAILED, terminal.usage or usage
            await _close(task, upstream)
            yield terminal.model_copy(update={"task_id": task.task_id})
        finally:
            self.inflight.pop(task.run_id, None)
            try:
                await _close(task, upstream)  # 소비자가 떠난 경우 — 이미 닫혔으면 아무 일도 없다
            finally:
                _log_end(task, status, usage, started)

    async def steer(self, run_id: str, text: str, *, by: str) -> DirectSteerReceipt:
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
            raise AaestroError(
                category=ErrorCategory.NOT_FOUND,
                code=ErrorCode.NF_001,
                message="direct task is not in flight",
                details={"run_id": run_id},
            )
        supported = await task.client.steer(task.task_id, text, by=by)
        log.info(
            "steer forwarded to agent",
            agent=task.agent,
            graph=DIRECT_GRAPH,
            run_id=run_id,
            task_id=task.task_id,
            steered_by=by,
            text_chars=len(text),
            supported=supported,
        )
        return DirectSteerReceipt(task_id=task.task_id, agent=task.agent, supported=supported)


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


def _broken_contract(task: DirectTask, err: Exception | None, message: str) -> AaestroError:
    """에이전트가 Control API 계약 밖으로 답했다 — 종류 이름만 싣는다 (값은 에이전트가 썼다)."""
    return AaestroError(
        category=ErrorCategory.RUNTIME,
        code=ErrorCode.RT_002,
        message=message,
        agent=task.agent,
        task_id=task.task_id,
        details={} if err is None else {"cause": type(err).__name__},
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


__all__ = ["DIRECT_GRAPH", "DirectDispatcher", "DirectSteerReceipt", "DirectTask"]
