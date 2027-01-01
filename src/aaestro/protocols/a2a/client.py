"""A2A client — peer delegation and queries.

에이전트가 선언된 peer 에게 위임/질의하는 경로. 파이프라인 데이터 흐름을 A2A 로
구현하는 것은 안티패턴이다 — checkpoint/재개가 불가능해진다 (03 When to Use).
"""

from __future__ import annotations

import asyncio
import dataclasses
import errno
import socket
import time
from contextlib import nullcontext
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Protocol, runtime_checkable

import structlog

from aaestro.core.agent import TaskStatus
from aaestro.core.errors import (
    NETWORK_RETRY,
    AaestroError,
    CircuitBreaker,
    ErrorCategory,
    ErrorCode,
    RetryPolicy,
    require_encodable,
)
from aaestro.observability.circuit import CircuitTelemetry
from aaestro.protocols.a2a.errors import peer_failure, task_rejected, unreachable
from aaestro.protocols.telemetry import STATUS_COMPLETED, STATUS_FAILED, A2aTelemetry
from aaestro.resilience import retrying

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping
    from contextlib import AbstractAsyncContextManager

    from aaestro.core.agent import TaskRequest, TaskResult
    from aaestro.observability.metrics import Metrics
    from aaestro.protocols.a2a.allowlist import Allowlist
    from aaestro.protocols.a2a.tickets import TicketSource

DEFAULT_CALL_TIMEOUT_S = 120.0

A2A_CALL_RETRY = dataclasses.replace(
    NETWORK_RETRY,
    retryable_categories=(*NETWORK_RETRY.retryable_categories, ErrorCategory.A2A),
)
"""peer 호출 재시도 정책 — 05 의 NETWORK_RETRY 백오프에 전송 전 실패 (A2A_001 · A2A_002) 의
카테고리 ``a2a`` 만 더한다. 비재시도 코드 (A2A_003 · 004 · 005) 는 retryable=False 로 걸러진다."""

A2A_TERMINAL_STATES = {
    "completed": TaskStatus.COMPLETED,
    "failed": TaskStatus.FAILED,
    "canceled": TaskStatus.CANCELED,
}
"""A2A 종료 상태 → 내부 TaskStatus."""

A2A_INFLIGHT_STATES = frozenset({"submitted", "working"})
"""아직 끝나지 않은 A2A 상태 — TaskStatus 는 종료 상태만 표현하므로 매핑하지 않는다."""


log = structlog.get_logger(__name__)


def map_status(a2a_status: str) -> TaskStatus | None:
    """Map an A2A task state to the internal status.

    A2A task 상태를 내부 상태로 매핑합니다. ``TaskStatus`` 는 **종료 상태만**
    표현하므로 진행 중(``submitted``/``working``)은 ``None`` 을 돌려줍니다 —
    진행 중을 임의의 종료 상태로 뭉개면 호출자가 완료로 오해합니다.

    Args:
        a2a_status: The A2A-side state name.

    Returns:
        The terminal status, or None while the peer task is still in flight.

    Raises:
        ValueError: If the state is neither in-flight nor a known terminal state
            — 미지의 상태를 조용히 성공/실패로 해석하지 않습니다.
    """
    if a2a_status in A2A_INFLIGHT_STATES:
        return None
    try:
        return A2A_TERMINAL_STATES[a2a_status]
    except KeyError as err:
        raise ValueError(f"unknown a2a task state: {a2a_status}") from err


@runtime_checkable
class PeerTransport(Protocol):
    """Sends one task to a peer agent.

    peer 호출 전송 계약. 실제 A2A SDK 는 이 뒤에 감춰진다.
    """

    async def send(
        self, *, callee: str, task: TaskRequest, token: str, headers: Mapping[str, str]
    ) -> TaskResult:
        """peer 에게 태스크를 보내고 결과를 받는다."""
        ...


# 연결 수립 실패로 보는 errno. EHOSTUNREACH · ENETUNREACH 는 연결 뒤에도 드물게 날 수 있으나
# 감수한다 (#776). ECONNRESET · EPIPE · ETIMEDOUT · ENETDOWN 은 전송 뒤에도 나므로 끊김으로 센다
PRE_CONNECT_ERRNOS = frozenset({errno.ECONNREFUSED, errno.EHOSTUNREACH, errno.ENETUNREACH})


def _failed_before_connect(err: OSError) -> bool:
    return isinstance(err, (ConnectionRefusedError, socket.gaierror)) or (
        err.errno in PRE_CONNECT_ERRNOS
    )


def _check_encodable(caller: str, callee: str, task: TaskRequest) -> None:
    """보낼 수 없는 입력 (짝 없는 surrogate · NaN · JSON 이 아닌 값) 을 전송 전에 거절한다.

    전송 중에 터지면 시작 여부를 알 수 없는 끊김 (A2A_003 cutoff) 으로 읽혀 멀쩡한 peer 의
    breaker 가 센다. 결정 · MCP · Control API 와 같은 규칙 (``require_encodable``) 이다.
    """
    # 원인 문자열은 받은 값을 든다 — 필드 이름과 사유 종류만 남긴다 (03 A2A Client Rules 8)
    require_encodable(
        task.input,
        message=f"a2a task input is not encodable: {callee}",
        agent=caller,
        details={"field": "input", "a2a_caller": caller, "a2a_callee": callee},
    )


def _unreachable_reason(err: AaestroError) -> str | None:
    if err.code != ErrorCode.A2A_002:
        return None
    reason = err.details.get("reason", err.details.get("cause"))
    return reason if isinstance(reason, str) else None


@dataclass
class A2AClient:
    """One agent's outbound A2A calls.

    에이전트 하나의 A2A 호출. allowlist 와 depth limit 이 caller 측 방어다.
    """

    agent: str
    allowlist: Allowlist
    transport: PeerTransport
    timeout_s: float = DEFAULT_CALL_TIMEOUT_S
    retry: RetryPolicy | None = None
    """도달 실패 재시도 정책 (05 Retry Layering — caller 가 재시도 주체다).
    미주입 시 재시도하지 않는다 — 조립하는 쪽이 켠다."""
    retry_sleep: Callable[[float], Awaitable[None]] | None = None
    """06 은 시간 의존 로직이 테스트에서 실제로 자는 것을 금지한다."""
    clock: Callable[[], float] = time.monotonic
    """재시도 마감을 재는 시계 — 테스트가 fake clock 을 넣는다."""
    breakers: dict[str, CircuitBreaker] = field(default_factory=dict)
    # 주입 지점은 하나다 — telemetry 와 metrics 를 따로 받으면 한쪽만 주입됐을 때
    # 계측이 조용히 반쪽이 되거나 서로 다른 registry 로 흩어진다
    metrics: Metrics | None = None
    tickets: TicketSource | None = None
    """레지스트리 모드의 신원 증명 — 있으면 per-edge token 대신 피호출자 하나에만 쓰는 표."""
    reachable: tuple[str, ...] | None = None
    """실제로 보낼 수 있는 peer (연결이 선언되고 주소가 주입된 것) — 조립하는 쪽이 계산해 넘긴다.
    None 이면 연결 선언 전체다 (주소 표가 없는 대역용)."""
    display_names: Mapping[str, str] = field(default_factory=dict)
    """peer 키 → 무력화된 표시 이름 (#1134) — ``ask_peer`` 설명에만 쓴다. 호출은 키로만."""
    while_waiting: Callable[[], AbstractAsyncContextManager[None]] | None = None
    """peer 의 답을 기다리는 동안 감쌀 문맥 — agentd 는 여기서 실행 칸을 빌려준다 (#416).
    칸을 쥔 채 기다리면 양방향 위임 (A → B → A) 이 서로의 칸을 기다리다 교착한다."""
    _telemetry: A2aTelemetry | None = field(default=None, init=False)

    def __post_init__(self) -> None:
        if self.metrics is not None:
            self._telemetry = A2aTelemetry(self.metrics, caller=self.agent)

    def peers(self) -> tuple[str, ...]:
        """Peers this agent may call.

        부를 수 있는 peer 목록 — 에이전트는 주소를 직접 알지 못합니다.
        ``reachable`` 가 주어지면 그것입니다 — 보낼 수 없는 peer 를 모델에 광고하면
        한 턴이 낭비됩니다.
        """
        if self.reachable is not None:
            return self.reachable
        return self.allowlist.peers_of(self.agent)

    def _breaker(self, callee: str) -> CircuitBreaker:
        """peer 별 circuit breaker — 죽은 peer 를 계속 두드리지 않는다."""
        if callee not in self.breakers:
            target = f"a2a:{callee}"
            observer = CircuitTelemetry(self.metrics, target=target) if self.metrics else None
            self.breakers[callee] = CircuitBreaker(
                target=target,
                open_category=ErrorCategory.A2A,
                open_code=ErrorCode.A2A_002,
                on_transition=observer.observe if observer else None,
            )
        return self.breakers[callee]

    async def call(self, callee: str, task: TaskRequest) -> TaskResult:
        """Delegate a task to a declared peer.

        선언된 peer 에게 태스크를 위임합니다. 호출 방향은 배선의 문제이며,
        같은 그룹이라도 선언이 없으면 거부됩니다 (group neutrality).

        Args:
            callee: The peer agent name.
            task: The task to delegate — its trace carries the delegation depth.

        Returns:
            The peer's result.

        Raises:
            AaestroError: A2A/``A2A_004`` if the direction is not declared,
                ``A2A_005`` if the chain is too deep, ``A2A_002`` if the peer is
                unreachable, ``A2A_003`` if the peer rejected the task.
        """
        # 칸을 다시 잡지 못한 마감 초과 (TO_001) 가 peer 의 실패로 세지지 않게 바깥에서 감싼다
        async with self.while_waiting() if self.while_waiting else nullcontext():
            return await self._call(callee, task)

    async def _call(self, callee: str, task: TaskRequest) -> TaskResult:
        # caller 측 방어 — 선언과 깊이를 먼저 본다.
        # 거부도 호출 시도다: 카운터에서 빼면 allowlist 위반이 관측되지 않는다
        try:
            self.allowlist.check_call(self.agent, callee, task.trace)
        except AaestroError:
            self._record(callee, status=STATUS_FAILED)
            raise

        try:
            _check_encodable(self.agent, callee, task)
        except AaestroError:
            self._record(callee, status=STATUS_FAILED)
            raise

        breaker = self._breaker(callee)
        if not breaker.can_attempt():
            # 시도 없이 거절해도 다른 실패 경로와 같은 로그가 남아야 운영자가 원인을 가른다
            err = unreachable(self.agent, callee, reason="circuit open")
            log.warning(
                "a2a call failed",
                a2a_caller=self.agent,
                a2a_callee=callee,
                a2a_task_id=task.task_id,
                error_code=err.code,
                reason=_unreachable_reason(err),
                duration_ms=0,
            )
            self._record(callee, status=STATUS_FAILED)
            raise err

        # 위임 체인이 이어지도록 trace 를 자식으로 넘긴다 — run 전체가 단일 trace
        # 마감은 이 호출이 기다리는 시간을 넘지 않는다 — 넘으면 포기한 뒤에도 피호출자가 돈다 (#395)
        delegated = task.model_copy(
            update={
                "trace": task.trace.child(span_id=task.task_id),
                "config": task.config.model_copy(
                    update={"timeout_s": min(task.config.timeout_s, self.timeout_s)}
                ),
            }
        )

        started = time.monotonic()
        ticket_failures: list[AaestroError] = []
        try:
            result = await self._attempt(callee, delegated, ticket_failures)
        except AaestroError as err:
            # A2A_003 은 peer 가 살아서 "그 태스크는 못 한다" 고 답한 것이다.
            # 이를 실패로 세면 멀쩡한 peer 가 도달 불가(A2A_002)로 차단된다
            # 단, 종결 상태 없이 끊긴 응답 (details.cutoff) 은 답이 아니라 끊김이라 센다 (#729)
            # 표 발급 실패는 레지스트리 장애라 peer 의 breaker 에 세지 않는다
            # VALIDATION 은 보내기 전 거절 (본문 상한) 이라 peer 에 닿지도 않았다 (#1263)
            peer_fault = err.category is not ErrorCategory.VALIDATION and (
                err.code != ErrorCode.A2A_003 or err.details.get("cutoff")
            )
            if peer_fault and not (ticket_failures and ticket_failures[-1] is err):
                breaker.record_failure()
            log.error(
                "a2a call failed",
                a2a_caller=self.agent,
                a2a_callee=callee,
                a2a_task_id=task.task_id,
                error_code=err.code,
                # A2A_002 사유는 고정 문구 · 예외 종류 이름 — A2A_003 의 reason 은 peer 글일 수 있다
                reason=_unreachable_reason(err),
                duration_ms=int((time.monotonic() - started) * 1000),
            )
            self._record(callee, status=STATUS_FAILED)
            raise
        except Exception:
            breaker.record_failure()
            log.error(
                "a2a call failed",
                a2a_caller=self.agent,
                a2a_callee=callee,
                a2a_task_id=task.task_id,
                duration_ms=int((time.monotonic() - started) * 1000),
            )
            self._record(callee, status=STATUS_FAILED)
            raise

        breaker.record_success()
        log.info(
            "a2a call completed",
            a2a_caller=self.agent,
            a2a_callee=callee,
            a2a_task_id=task.task_id,
            status=result.status,
            duration_ms=int((time.monotonic() - started) * 1000),
        )
        self._record(callee, status=STATUS_COMPLETED)
        return result

    async def _credentials(self, callee: str) -> tuple[str, dict[str, str]]:
        """피호출자에게 내밀 증명 — 레지스트리 모드면 표, 아니면 per-edge token.

        표를 못 받은 것은 호출 실패다 — 피호출자까지 가 봐야 거부된다.
        """
        if self.tickets is None:
            return self.allowlist.token_for(self.agent, callee), {}
        from aaestro.protocols.a2a.tickets import TICKET_HEADER

        return "", {TICKET_HEADER: await self.tickets.ticket_for(callee)}

    async def _attempt(
        self, callee: str, task: TaskRequest, ticket_failures: list[AaestroError]
    ) -> TaskResult:
        """Send once, retrying only what the policy allows.

        정책이 허용하는 실패만 재시도하며 보냅니다.

        **위임은 부수효과를 낳는다** (05 Rules 5): 재시도가 같은 a2a task_id 를
        유지해야 callee 의 멱등 처리가 걸린다 — 그래서 `task` 를 다시 만들지
        않고 그대로 넘긴다.

        `A2A_003` 은 재시도하지 않는다 — peer 가 **살아서** "그 태스크는 못
        한다" 고 답한 것이라, 다시 보내도 같은 답이 온다 (retryable=False).

        재시도는 위임한 마감 (``task.config.timeout_s``) 안에서만 한다 — 재시도한 시도는 남은
        시간으로 기다리고 그 마감을 피호출자에 싣는다. 표는 시도마다 다시 받는다 — 표 발급
        실패도 전송 전 실패라 같은 정책으로 재시도한다 (``ticket_failures`` 에 남긴다).
        """
        deadline = self.clock() + task.config.timeout_s
        attempts = 0
        last_failure: AaestroError | None = None

        def remaining() -> float:
            return deadline - self.clock()

        async def send() -> TaskResult:
            nonlocal last_failure
            try:
                return await send_once()
            except AaestroError as err:
                last_failure = err
                raise

        async def send_once() -> TaskResult:
            nonlocal attempts
            attempts += 1
            try:
                token, headers = await self._credentials(callee)
            except AaestroError as err:
                ticket_failures.append(err)
                raise
            if attempts == 1:
                return await self._send(callee, task, token, headers, timeout_s=self.timeout_s)
            left = remaining()
            if left <= 0 and last_failure is not None:
                # 대기 · 표 발급이 마감을 넘겼다 — timeout 0 으로 보내면 보내지 않은 실패가
                # 시작 여부를 모르는 끊김 (A2A_003 cutoff) 으로 바뀐다. 직전 실패를 그대로 올린다
                raise last_failure
            # 재시도는 전송 전 실패 뒤라 피호출자가 시작하지 않았다 — 같은 task_id 로 마감만 줄인다
            shortened = task.model_copy(
                update={
                    "config": task.config.model_copy(
                        update={"timeout_s": min(task.config.timeout_s, left)}
                    )
                }
            )
            return await self._send(
                callee, shortened, token, headers, timeout_s=min(self.timeout_s, left)
            )

        if self.retry is None:
            return await send()

        return await retrying(
            self.retry,
            send,
            remaining,
            sleep=self.retry_sleep,
            a2a_caller=self.agent,
            a2a_callee=callee,
            a2a_task_id=task.task_id,
        )

    def _record(self, callee: str, *, status: str) -> None:
        """peer 호출을 메트릭에 남긴다 — telemetry 미주입 시 무동작."""
        if self._telemetry is not None:
            self._telemetry.call_finished(callee=callee, status=status)

    async def _send(
        self,
        callee: str,
        task: TaskRequest,
        token: str,
        headers: Mapping[str, str],
        *,
        timeout_s: float,
    ) -> TaskResult:
        """전송 예외를 A2A 코드로 변환한다."""
        try:
            result = await asyncio.wait_for(
                self.transport.send(callee=callee, task=task, token=token, headers=headers),
                timeout=timeout_s,
            )
        except TimeoutError:
            # 전송 전 (연결) 인지 뒤인지 가를 수 없는 마감 — 이미 시작됐을 수 있어 재시도하지 않고
            # 끊김 (cutoff) 으로 센다 (#745)
            rejected = task_rejected(
                self.agent, callee, reason="call timeout", timeout_s=timeout_s, cutoff=True
            )
            raise rejected from rejected.__cause__
        except OSError as err:
            if not _failed_before_connect(err):
                # 연결 뒤에도 날 수 있는 오류 (reset · broken pipe) — 전송 뒤일 수 있다 (#776)
                rejected = task_rejected(self.agent, callee, reason=type(err).__name__, cutoff=True)
                raise rejected from rejected.__cause__
            # 연결을 맺기 전의 실패 — 요청이 나가지 않았다
            raise unreachable(self.agent, callee, reason=type(err).__name__) from None
        except AaestroError:
            # transport 가 이미 분류했다 — 피호출자의 A2A_004 를 A2A_001 로 뭉개면 회수(설정)와
            # 제출 실패(운영)가 구분되지 않는다
            raise
        except Exception as err:
            # transport 가 분류하지 못한 실패 (SSE 프레임 해석 등) 는 전송 뒤일 수 있다 (#745)
            # 원 예외는 peer URL 을 들 수 있고 원인은 모델에 실린다 — 정리된 사유만 남긴다 (#792)
            rejected = task_rejected(self.agent, callee, reason=type(err).__name__, cutoff=True)
            raise rejected from rejected.__cause__

        if result.status is TaskStatus.FAILED:
            raise peer_failure(self.agent, callee, result.error, a2a_task_id=task.task_id)
        if result.status is TaskStatus.CANCELED:
            # 피호출자 실행이 취소로 끝났다 — 빈 결과를 성공으로 넘기면 모델이 답을 받은 줄
            # 안다. 부수효과가 났는지 알 수 없어 재시도하지 않는다 (SDK 경로 ``_result`` 와 같은
            # 분류, #420)
            raise task_rejected(
                self.agent, callee, state=TaskStatus.CANCELED.value, a2a_task_id=task.task_id
            )
        return result


@dataclass
class A2AServer:
    """The callee-side guard for inbound peer calls.

    수신 측 방어. caller 가 자기 이름을 주장하는 것만으로는 부족하므로
    runtime 이 발급한 per-edge token 을 검증한다.
    """

    agent: str
    allowlist: Allowlist

    def authorize(self, caller: str, token: str) -> None:
        """Verify an inbound call.

        수신 호출을 검증합니다.

        Args:
            caller: The claimed calling agent.
            token: The presented per-edge token.

        Raises:
            AaestroError: A2A/``A2A_004`` if the direction is undeclared or the
                token does not match.
        """
        self.allowlist.verify(caller, self.agent, token)
        log.debug("a2a call authorized", a2a_caller=caller, a2a_callee=self.agent)


__all__ = [
    "A2A_CALL_RETRY",
    "A2A_INFLIGHT_STATES",
    "A2A_TERMINAL_STATES",
    "DEFAULT_CALL_TIMEOUT_S",
    "A2AClient",
    "A2AServer",
    "PeerTransport",
    "map_status",
]
