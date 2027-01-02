"""A2A server side — inbound peer calls.

에이전트 컨테이너가 노출하는 A2A 수신부. **allowlist 검증이 SDK 경로 위에서
실제로 일어나는 곳**이다: caller 가 자기 이름을 주장하는 것만으로는 부족하므로
runtime 이 발급한 per-edge token 을 함께 검증한다 (03 Enforcement 이중 방어).
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Final, NoReturn

import structlog
from a2a.helpers.proto_helpers import get_message_text
from a2a.server.agent_execution import AgentExecutor
from a2a.server.agent_execution.active_task import TERMINAL_TASK_STATES
from a2a.server.jsonrpc_models import JSONParseError
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.request_handlers.response_helpers import build_error_response
from a2a.server.tasks import TaskStore
from a2a.types import a2a_pb2 as pb
from a2a.utils.errors import (
    JSON_RPC_ERROR_CODE_MAP,
    A2AError,
    InvalidParamsError,
    InvalidRequestError,
    UnsupportedOperationError,
)
from starlette.requests import Request

from aaestro.body_limit import BodyCutOff, BodyTooLarge
from aaestro.core.agent import (
    DIRECT_RUN_PREFIX,
    TaskConfig,
    TaskRequest,
    TaskResult,
    TaskStatus,
    TraceContext,
)
from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.core.identifiers import MAX_IDENTIFIER_CHARS, identifier_problem
from aaestro.protocols.a2a.errors import depth_exceeded, not_allowed, undecidable
from aaestro.protocols.a2a.sdk import CALLER_HEADER, TOKEN_HEADER
from aaestro.protocols.telemetry import A2aRefusal

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping

    from aaestro.access.client import AccessClient
    from aaestro.protocols.a2a.client import A2AServer
    from aaestro.protocols.telemetry import A2aInboundTelemetry

    InboundHandler = Callable[[TaskRequest], Awaitable[TaskResult]]
    # (확인한 표의 해시, run id, a2a task id, output) → 전달할 output
    ResponseDeliver = Callable[[str, str, str, dict[str, Any]], Awaitable[dict[str, Any]]]

_STATE_OF = {
    TaskStatus.COMPLETED: pb.TaskState.TASK_STATE_COMPLETED,
    TaskStatus.FAILED: pb.TaskState.TASK_STATE_FAILED,
    TaskStatus.CANCELED: pb.TaskState.TASK_STATE_CANCELED,
}
"""내부 상태 → SDK enum. ``sdk.STATE_NAMES`` 의 역방향이다."""

DEFAULT_MAX_DEPTH = 3
"""위임 체인 깊이 상한 — 초과 시 ``A2A_005`` (03 Rule 5)."""


log = structlog.get_logger(__name__)


VERIFIED_CALLER_STATE = "aaestro_verified_caller"
"""요청 입구가 확인한 호출자를 실행기에 넘기는 자리 — SDK 의 호출 컨텍스트 상태."""


VERIFIED_TICKET_STATE = "aaestro_verified_ticket"
"""입구가 레지스트리로 확인한 표의 해시 — 응답 전달이 이것으로 호출자를 가리킨다 (#372)."""


def _verified_caller(context: Any) -> str | None:
    state = getattr(context, "state", None) or {}
    found = state.get(VERIFIED_CALLER_STATE)
    return found if isinstance(found, str) else None


def _verified_ticket(context: Any) -> str | None:
    state = getattr(context, "state", None) or {}
    found = state.get(VERIFIED_TICKET_STATE)
    return found if isinstance(found, str) else None


def headers_of(context: Any) -> Mapping[str, str]:
    """수신 컨텍스트에서 헤더를 꺼낸다 — SDK 가 ``state`` 에 실어 준다."""
    state = getattr(context, "state", None) or {}
    headers = state.get("headers") or {}
    return {str(key).lower(): str(value) for key, value in headers.items()}


def read_task(text: str) -> TaskRequest:
    """Decode a peer's message body into a ``TaskRequest``.

    peer 가 보낸 본문을 ``TaskRequest`` 로 되돌립니다. 본문은 **untrusted input** 이라 계약에
    맞지 않으면 거절하고, 거절 사유에는 **필드 이름과 사유 종류만** 싣습니다 — 받은 값은 싣지
    않습니다. 거절하는 이유가 그 값이 로그와 응답에 그대로 실리면 안 되기 때문입니다.

    본문의 ``caller`` 는 읽지 않습니다 — 호출자는 수신 입구가 확인한 값만 씁니다. ``config`` 는
    ``timeout_s`` 하나만 읽고 그것도 피호출자의 기본 상한을 **줄이기만** 합니다 (``_config``).
    run 참여도 같은 결입니다 — 긍정 주장 (``caller_in_run``) 은 읽지 않고 레지스트리에 묻지만,
    부정 표식 ``run_unconfirmed`` 는 기억 범위를 좁히기만 하므로 읽습니다 (#765).

    Raises:
        AaestroError: VALIDATION/``VAL_001`` if a required field is missing,
            ``VAL_002`` if the body or a field is malformed.
    """
    try:
        payload = json.loads(text)
    except (ValueError, RecursionError):
        # 원인 체인을 끊는다 — JSONDecodeError 는 본문 원문을 ``doc`` 으로 쥐고 있다.
        # 너무 깊은 중첩은 RecursionError 라 ValueError 로 잡히지 않는다 (#773)
        raise _malformed("body", "not_json") from None
    if not isinstance(payload, dict):
        raise _malformed("body", "not_object")
    return TaskRequest(
        task_id=_required(payload, "task_id"),
        run_id=_required(payload, "run_id"),
        node_id=_optional(payload, "node_id"),
        input=_input(payload.get("input")),
        config=_config(payload.get("config")),
        trace=_trace(payload.get("trace")),
        run_unconfirmed=_flag(payload, "run_unconfirmed"),
    )


def _flag(payload: Mapping[str, Any], field: str) -> bool:
    # 형제 필드처럼 null 은 없음이다
    found = payload.get(field)
    if found is None:
        return False
    if not isinstance(found, bool):
        raise _malformed(field, "not_boolean")
    return found


def _identifier(found: object, field: str) -> str:
    """peer 가 고른 식별자를 **성질로** 검증한다 — 규칙은 ``core.identifiers`` 하나다."""
    problem = identifier_problem(found)
    if problem is not None or not isinstance(found, str):
        raise _malformed(field, problem.value if problem is not None else "not_string")
    return found


def _required(payload: Mapping[str, Any], field: str, *, within: str = "") -> str:
    found = payload.get(field)
    if found is None:
        raise _malformed(within + field, "missing", code=ErrorCode.VAL_001)
    return _identifier(found, within + field)


def _optional(payload: Mapping[str, Any], field: str, *, within: str = "") -> str | None:
    found = payload.get(field)
    return None if found is None else _identifier(found, within + field)


def _input(found: object) -> dict[str, Any]:
    if found is None:
        return {}
    if not isinstance(found, dict):
        raise _malformed("input", "not_object")
    try:
        # 짝 없는 surrogate (JSON 의 "\\ud800" escape) 는 UTF-8 로 쓸 수 없다 — 통과시키면 결과를
        # 싣는 자리에서 UnicodeEncodeError 가 나 -32603 · ERROR 가 된다 (#792). 키도 같이 걸린다
        json.dumps(found, ensure_ascii=False).encode()
    except UnicodeEncodeError:
        raise _malformed("input", "invalid_text") from None
    except RecursionError:
        raise _malformed("body", "not_json") from None
    return dict(found)


def _config(found: object) -> TaskConfig:
    """호출자가 기다리는 시간으로 마감을 줄인다 — 늘리지는 못한다 (#395).

    호출자가 포기한 뒤에도 태스크가 피호출자의 기본 상한까지 돌면 아무도 받지 않는 결과에 모델
    비용을 쓴다. 그 밖의 상한(turn · tool)은 피호출자가 정한다.
    """
    default = TaskConfig()
    if found is None:
        return default
    if not isinstance(found, dict):
        raise _malformed("config", "not_object")
    timeout = found.get("timeout_s")
    if timeout is None:
        return default
    # bool 은 int 다 — True 를 1초로 읽지 않는다
    if isinstance(timeout, bool) or not isinstance(timeout, int | float):
        raise _malformed("config.timeout_s", "not_number")
    try:
        seconds = float(timeout)
    except OverflowError:
        # float 로 담을 수 없는 거대한 정수 — isfinite 가 OverflowError 로 새지 않게 먼저 바꾼다
        raise _malformed("config.timeout_s", "not_number") from None
    if not math.isfinite(seconds) or seconds <= 0:
        raise _malformed("config.timeout_s", "not_positive")
    return TaskConfig(timeout_s=min(seconds, default.timeout_s))


def _trace(found: object) -> TraceContext:
    """trace 를 필드별로 되읽는다 — 모델 검증에 맡기면 실패 메시지가 받은 값을 되비춘다."""
    if found is None or found == {}:
        return TraceContext(trace_id="unknown")
    if not isinstance(found, dict):
        raise _malformed("trace", "not_object")
    depth = found.get("depth", 0)
    # bool 은 int 다 — True 를 깊이 1 로 읽지 않는다
    if not isinstance(depth, int) or isinstance(depth, bool):
        raise _malformed("trace.depth", "not_integer")
    if depth < 0:
        # 음수 깊이는 수신 측 상한 검사(A2A_005)를 그 크기만큼 미룬다
        raise _malformed("trace.depth", "negative")
    return TraceContext(
        trace_id=_required(found, "trace_id", within="trace."),
        span_id=_optional(found, "span_id", within="trace."),
        depth=depth,
        graph=_optional(found, "graph", within="trace."),
    )


UNVERIFIED_CALLER: Final = "unknown"
"""수신 거절의 에러에 싣는 호출자 — 헤더가 주장한 이름은 확인되지 않은 값이라 싣지 않는다 (#773)."""


def _unverified_refusal(callee: str, reason: str, **details: Any) -> AaestroError:
    """수신 측 거부 (``A2A_004``) — 피호출자에 귀속하고 확인되지 않은 이름을 싣지 않는다."""
    return not_allowed(UNVERIFIED_CALLER, callee, owner=callee, reason=reason, **details)


def _malformed(field: str, reason: str, *, code: ErrorCode = ErrorCode.VAL_002) -> AaestroError:
    return AaestroError(
        category=ErrorCategory.VALIDATION,
        code=code,
        message="a2a task body is missing a field or malformed",
        details={"field": field, "reason": reason},
    )


class _Refused(Exception):  # noqa: N818 — 판정을 끊는 내부 신호
    """자격 판정의 거절 — 세고 남기는 데 필요한 것까지 들고, 기록할지는 잡는 쪽이 정한다."""

    def __init__(
        self,
        reason: A2aRefusal,
        error: AaestroError,
        *,
        event: str | None = None,
        **fields: str,
    ) -> None:
        super().__init__()
        self.reason = reason
        self.error = error
        self.event = event
        self.fields = fields


@dataclass
class InboundGuard:
    """Verifies inbound peer calls before they reach the executor.

    수신 호출을 실행 앞단에서 검증합니다. 검증을 통과하지 못한 호출은
    **에이전트 코드에 닿지 않습니다**.
    """

    server: A2AServer
    max_depth: int = DEFAULT_MAX_DEPTH
    verifier: AccessClient | None = None
    """레지스트리 모드 — 있으면 호출마다 받은 표를 **자기 신원으로** 레지스트리에 확인한다.
    per-edge token 은 그래프의 모든 에이전트가 같은 서명 키로 만들 수 있어 경계가 아니다."""
    telemetry: A2aInboundTelemetry | None = None
    """거절을 센다 — 없으면 세지 않는다 (프로토콜 계층은 메트릭 없이도 온전히 동작한다)."""
    _misconfigured_logged: bool = field(default=False, init=False, repr=False)
    """``misconfigured`` ERROR 를 이미 남겼는가 — 판정이 다시 통하면 내린다 (#773)."""

    def refused(self, reason: A2aRefusal) -> None:
        """거절 하나를 기록한다 — 사유는 닫힌 집합이고 요청이 보낸 값은 싣지 않는다."""
        if self.telemetry is not None:
            self.telemetry.refused(reason)

    def check_task(
        self, headers: Mapping[str, str], task: TaskRequest, verified: str | None = None
    ) -> str:
        """What the executor checks once the body is decoded — returns the verified caller.

        레지스트리 모드에서는 표를 이미 요청 입구에서 확인했다(``admit`` → ``verified``) — 여기서는
        깊이만 본다. 입구를 거치지 않은 레지스트리 모드 호출은 확인된 호출자가 없으니 거부한다.
        """
        if self.verifier is None:
            return self.check(headers, task)
        if verified is None:
            self.refused(A2aRefusal.NO_CREDENTIAL)
            raise _unverified_refusal(self.server.agent, "no ticket")
        self._check_depth(verified, task)
        return verified

    async def admit(self, headers: Mapping[str, str]) -> str:
        """Authorize one inbound call — the verified caller name (``admit_verified``)."""
        caller, _ = await self.admit_verified(headers)
        return caller

    async def admit_verified(self, headers: Mapping[str, str]) -> tuple[str, str | None]:
        """Authorize one inbound call by its credential — before the SDK starts the task.

        SDK 가 태스크 실행을 시작한 뒤에 await 하고 거부하면 호출자는 거부 사유 대신 끝나지 않은
        스트림을 본다 — 그래서 레지스트리 확인은 실행 전에 한다. per-edge token 모드도 여기서
        가른다: 실행기에서야 거부하면 SDK 가 자격 없는 요청마다 태스크를 만들고 본문을 쥔다 (#414).

        Returns:
            The verified caller name and, in registry mode, the hash of the verified ticket
            (``None`` in token mode).

        Raises:
            AaestroError: A2A/``A2A_004`` if the call is not allowed, ``ACC_002`` (retryable) if the
            registry could not be reached to decide.
        """
        if self.verifier is None:
            return self._token_caller(headers), None
        from aaestro.access.client import ticket_hash
        from aaestro.protocols.a2a.tickets import TICKET_HEADER

        try:
            caller = await self._judge_ticket(self.verifier, headers)
        except _Refused as refused:
            self.refused(refused.reason)
            if refused.reason is A2aRefusal.MISCONFIGURED:
                self._report_misconfigured(refused.fields["decision_source"])
            elif refused.event is not None:
                log.info(
                    refused.event,
                    a2a_callee=self.server.agent,
                    decision="deny",
                    **refused.fields,
                )
            raise refused.error from None
        return caller, ticket_hash(headers.get(TICKET_HEADER, ""))

    async def recognizes(self, headers: Mapping[str, str]) -> bool:
        """Whether the credential names a caller this agent accepts — a refusal is not recorded.

        ``admit_verified`` 와 같은 판정이되 거절을 세지도 남기지도 않는다: 넘친 본문을 읽어 버릴지만
        가르고 그 요청의 거절은 ``malformed`` 하나로 센다 (#1263).
        """
        try:
            if self.verifier is None:
                self._judge_token(headers)
            else:
                await self._judge_ticket(self.verifier, headers)
        except _Refused:
            return False
        return True

    async def _judge_ticket(self, verifier: AccessClient, headers: Mapping[str, str]) -> str:
        """표로 확인한 호출자 — 거절의 집계 · 로그는 부르는 쪽이 한다 (``_Refused``)."""
        from aaestro.access.client import DecisionSource
        from aaestro.protocols.a2a.tickets import MAX_TICKET_CHARS, TICKET_HEADER

        # 헤더의 이름 주장은 표와 대조하는 데만 쓴다 — 에러에는 싣지 않는다 (확인되지 않은 값, #773)
        claimed = headers.get(CALLER_HEADER, "")
        ticket = headers.get(TICKET_HEADER, "")
        callee = self.server.agent
        if not ticket:
            raise _Refused(A2aRefusal.NO_CREDENTIAL, _unverified_refusal(callee, "no ticket"))
        if len(ticket) > MAX_TICKET_CHARS:
            # 레지스트리가 400 으로 거절할 표 — 묻지 않는다 (호출자가 고른 값이 장애로 읽히지 않게)
            raise _Refused(A2aRefusal.MALFORMED, _unverified_refusal(callee, "malformed ticket"))
        verdict = await verifier.verify_ticket(ticket)
        source = verdict.source.value
        if not verdict.allowed or verdict.agent is None:
            refusal = _unverified_refusal(callee, verdict.decided_by)
            if verdict.rejected:
                raise _Refused(A2aRefusal.MISCONFIGURED, refusal, decision_source=source)
            reason = A2aRefusal.DENIED
            if verdict.source is DecisionSource.UNREACHABLE:
                # 판정 불가는 호출자가 다시 시도할 수 있는 장애다 — 거부 (A2A_004) 와 코드를 가른다
                reason, refusal = A2aRefusal.UNREACHABLE, undecidable(UNVERIFIED_CALLER, callee)
            # 헤더의 이름 주장은 싣지 않는다 — 확인되지 않은 이름이다 (형제 거절 로그와 같은 결)
            raise _Refused(
                reason,
                refusal,
                event="a2a inbound denied by registry",
                decided_by=verdict.decided_by,
                decision_source=source,
            )
        if claimed not in ("", "unknown", verdict.agent):
            # 표는 다른 호출자의 것이다 — 이름 주장이 표와 어긋나면 누구의 호출인지 믿을 수 없다.
            # 진단에는 레지스트리가 확인한 표의 주인만 남긴다 — 헤더의 이름은 확인되지 않았다
            raise _Refused(
                A2aRefusal.DENIED,
                _unverified_refusal(callee, "caller mismatch", ticket_agent=verdict.agent),
                event="a2a inbound denied, caller claim does not match the ticket",
                ticket_agent=verdict.agent,
                decision_source=source,
            )
        if verdict.source is DecisionSource.FRESH:
            # 레지스트리가 방금 우리 자격으로 확인해 줬다 — 다음 misconfigured 는 다시 ERROR 다.
            # 캐시 적중은 우리 자격을 다시 쓴 것이 아니라 증거가 아니다. 어느 경로가 물었든 여기서
            # 내린다 — 뒤의 요청은 이 판정의 캐시만 보므로 미루면 아무도 내리지 못한다
            self._misconfigured_logged = False
        return verdict.agent

    async def caller_in_run(
        self, headers: Mapping[str, str], task: TaskRequest, caller: str
    ) -> bool:
        """Whether the registry confirms the verified caller is a node of the task's run (#765).

        위임 태스크의 run id 는 호출자가 고른 값이다 — 레지스트리가 표의 주인의 그 run 참여를
        확인해야 기억 접근이 그 run 을 싣는다. 거절이 아니다: 아니거나 판정할 수 없으면 run 없이
        진행한다. 토큰 모드 (verifier 없음) 는 호출자를 레지스트리로 확인하지 않았으므로 늘
        거짓이다.
        """
        from aaestro.protocols.a2a.tickets import TICKET_HEADER

        if self.verifier is None or task.run_id.startswith(DIRECT_RUN_PREFIX):
            return False
        if task.run_unconfirmed:
            # 체인의 앞에서 확인되지 않은 run (부정 표식) 은 묻지 않는다 — 답과 무관하게 싣지 않는다
            self._without_run(task, caller, reason="unconfirmed_upstream")
            return False
        node, source = await self.verifier.caller_run_participation(
            headers.get(TICKET_HEADER, ""), caller, task.run_id
        )
        if not node:
            self._without_run(task, caller, reason="not_in_run", decision_source=source.value)
        return node

    def _without_run(self, task: TaskRequest, caller: str, **fields: str) -> None:
        log.info(
            "a2a inbound task runs without its run",
            a2a_caller=caller,
            a2a_callee=self.server.agent,
            a2a_task_id=task.task_id,
            run_id=task.run_id,
            **fields,
        )

    def _report_misconfigured(self, source: str) -> None:
        """레지스트리가 우리 자격을 거절했다 — 운영자가 고칠 설정이라 ERROR, 상태가 바뀔 때 한 번만.

        아무 표나 실은 요청마다 ERROR 를 남기면 호출자가 로그를 부풀린다 (#773) — 반복은 메트릭
        (``misconfigured``) 이 센다. 레지스트리가 새로 확인한 (``FRESH``) 통과가 있으면 다음
        거절을 다시 알린다 (``admit``).
        """
        fields = {
            "a2a_callee": self.server.agent,
            "decision_source": source,
            "error_code": ErrorCode.A2A_004.value,
        }
        message = "a2a inbound undecidable, registry rejected the callee credential"
        if self._misconfigured_logged:
            log.debug(message, **fields)
            return
        self._misconfigured_logged = True
        log.error(message, **fields)

    def screen(self, headers: Mapping[str, str], text: str, caller: str) -> TaskRequest:
        """What the request entrance checks after the credential — the body and the depth.

        입구가 자격 다음에 보는 것 — 본문과 깊이. 실행기 (``read`` · ``check_task``) 와 같은 검사다.
        """
        task = self.read(text, caller)
        self.check_task(headers, task, caller)
        return task

    def read(self, text: str, verified: str | None) -> TaskRequest:
        """Decode the body — a malformed one is counted, logged and re-raised.

        본문을 태스크로 되돌린다 — 계약에 맞지 않으면 세고 남기고 거절한다.
        """
        try:
            return read_task(text)
        except AaestroError as err:
            self.refused(A2aRefusal.MALFORMED)
            fields: dict[str, Any] = {
                "a2a_callee": self.server.agent,
                "error_code": err.code,
                "field": err.details.get("field"),
                "reason": err.details.get("reason"),
            }
            if verified is not None:
                # 확인된 호출자만 남긴다 — 헤더의 주장은 길이도 내용도 확인되지 않았고, 그것을
                # 적으면 남의 이름으로 우리 로그가 오염된다
                fields["a2a_caller"] = verified
            log.warning("a2a inbound task rejected", **fields)
            raise

    def _check_depth(self, caller: str, task: TaskRequest) -> None:
        # 깊이 검사는 **수신 측에서도** 한다: caller 가 자기 depth 를 정직하게
        # 실었다고 믿으면 순환 위임을 caller 하나가 뚫을 수 있다
        if task.trace.depth > self.max_depth:
            self.refused(A2aRefusal.TOO_DEEP)
            raise depth_exceeded(
                caller, self.server.agent, depth=task.trace.depth, limit=self.max_depth
            )

    def check(self, headers: Mapping[str, str], task: TaskRequest) -> str:
        """Authorize one inbound call.

        수신 호출 하나를 검증합니다.

        Args:
            headers: Inbound headers — caller 이름과 per-edge token 을 담습니다.
            task: The decoded task — its trace carries the delegation depth.

        Returns:
            The verified caller name.

        Raises:
            AaestroError: A2A/``A2A_004`` if the caller is undeclared or the
                token does not match, ``A2A_005`` if the chain is too deep.
        """
        caller = self._token_caller(headers)
        self._check_depth(caller, task)

        log.debug(
            "a2a inbound authorized",
            a2a_caller=caller,
            a2a_callee=self.server.agent,
            a2a_task_id=task.task_id,
        )
        return caller

    def _token_caller(self, headers: Mapping[str, str]) -> str:
        """per-edge token 으로 확인한 호출자 — 입구(``admit``)와 실행기(``check``)의 같은 판정."""
        try:
            return self._judge_token(headers)
        except _Refused as refused:
            self.refused(refused.reason)
            raise refused.error from None

    def _judge_token(self, headers: Mapping[str, str]) -> str:
        """per-edge token 의 판정만 — 집계는 부르는 쪽이 한다 (``_Refused``)."""
        caller = headers.get(CALLER_HEADER, "")
        token = headers.get(TOKEN_HEADER, "")
        if not caller or not token:
            # 헤더가 없으면 방향을 확인할 방법이 없다 — 이름만 주장하는 호출과 같다
            raise _Refused(
                A2aRefusal.NO_CREDENTIAL, _unverified_refusal(self.server.agent, "no token")
            )
        if not token.isascii():
            # 발급한 토큰은 hex 다 — compare_digest 는 비 ASCII str 에 TypeError 를 낸다
            raise _Refused(
                A2aRefusal.DENIED, _unverified_refusal(self.server.agent, "invalid edge token")
            )
        try:
            self.server.authorize(caller, token)
        except AaestroError as err:
            raise _Refused(A2aRefusal.DENIED, err) from err
        return caller


class GuardedExecutor(AgentExecutor):
    """The SDK-side executor that runs one inbound peer task.

    SDK 경로 위에 검증을 얹습니다 — allowlist·token·depth 를 통과하지 못한
    호출은 에이전트 코드에 닿지 않습니다.
    """

    def __init__(
        self,
        guard: InboundGuard,
        invoke: InboundHandler,
        *,
        deliver: ResponseDeliver | None = None,
        budgeted: frozenset[str] = frozenset(),
    ) -> None:
        self._guard = guard
        self._invoke = invoke
        # 연결이 응답 예산을 선언한 호출자 — 예산 값은 control plane 만 안다 (#372)
        self._deliver = deliver
        self._budgeted = budgeted

    async def execute(self, context: Any, event_queue: Any) -> None:
        """수신 태스크 하나를 검증하고 실행한다."""
        # 마감은 수신 확인 (run 참여 조회) 시간도 포함한다 — 전달이 남은 시간보다 오래 기다리지 않게
        started = asyncio.get_running_loop().time()
        call = context.call_context
        task = self._read(context, call)
        caller = self._guard.check_task(headers_of(call), task, _verified_caller(call))
        # 호출자를 태스크에 싣는다 — 본문의 주장이 아니라 입구가 확인한 이름이다 (레지스트리
        # 모드는 표의 주인, 토큰 모드는 공유 서명 키로 확인한 헤더 — ``TaskKey``).
        # 실행기의 태스크별 상태도 이 이름으로 갈린다 (``TaskRequest.key``): task_id 는 peer 가
        # 고른 그대로 두고, Control API 로 온 태스크의 결과 · 상태와 섞이지 않게 한다 (#400)
        in_run = await self._guard.caller_in_run(headers_of(call), task, caller)
        task = task.model_copy(update={"caller": caller, "caller_in_run": in_run})

        try:
            result = await self._invoke(task)
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if current is not None and current.cancelling():
                # SDK 가 이 실행을 끊는 중이다 (레지스트리 종료) — 그쪽이 정리한다
                raise
            # 에이전트 안에서 새어 나온 취소 — SDK producer 는 이것을 삼키고 종결 상태 없이 끝나
            # 태스크가 본문을 든 채 ActiveTaskRegistry 에 남고 호출자는 답을 못 받는다 (#420)
            result = TaskResult.canceled(task)
        result = await self._delivered(task, result, started, _verified_ticket(call))
        fields: dict[str, Any] = {
            "a2a_callee": self._guard.server.agent,
            "a2a_task_id": task.task_id,
            "status": result.status.value,
            "duration_ms": int((asyncio.get_running_loop().time() - started) * 1000),
        }
        if self._guard.verifier is not None:
            # 레지스트리가 확인한 표의 주인만 — 토큰 모드의 이름은 사칭될 수 있다 (03 Rule 1)
            fields["a2a_caller"] = caller
        # 어느 레플리카가 위임을 받았는지 운영자가 센다 (#853) — 03 Observability
        log.info("a2a inbound task completed", **fields)
        await event_queue.enqueue_event(
            pb.Task(
                # id 는 **서버가 정한 것**을 쓴다 — 우리 내부 id 로 답하면
                # TaskManager 가 다른 task 의 이벤트로 보고 거절한다
                id=context.task_id,
                context_id=context.context_id,
                status=pb.TaskStatus(state=_STATE_OF[result.status]),
                artifacts=[pb.Artifact(parts=[pb.Part(text=encode_result(result))])],
            )
        )

    async def _delivered(
        self, task: TaskRequest, result: TaskResult, started: float, ticket: str | None
    ) -> TaskResult:
        """Hand a completed answer to the control plane's budget when the connection declares one.

        확인된 호출자 (레지스트리 모드) 만 — 토큰 모드의 호출자 이름은 사칭될 수 있다.
        전달이 실패하면 원본을 보내지 않고 태스크를 실패로 끝낸다. 마감은 태스크의 남은 시간이다.
        ``ticket`` 은 입구가 확인한 표의 해시다 — control plane 이 그 확인 기록으로 호출자를 정한다.
        """
        if (
            self._deliver is None
            or result.status is not TaskStatus.COMPLETED
            or self._guard.verifier is None
            or task.caller not in self._budgeted
        ):
            return result
        if ticket is None:
            # 입구를 거치지 않은 태스크 — 원본을 보내지 않는다 (전달이 실패한 것과 같다)
            return TaskResult.failed(
                task,
                AaestroError(
                    category=ErrorCategory.FORBIDDEN,
                    code=ErrorCode.ACC_001,
                    message="response delivery refused",
                    task_id=task.task_id,
                ),
                usage=result.usage,
            )
        remaining = task.config.timeout_s - (asyncio.get_running_loop().time() - started)
        try:
            async with asyncio.timeout(max(remaining, 0)):
                output = await self._deliver(ticket, task.run_id, task.task_id, result.output)
        except TimeoutError:
            return TaskResult.failed(
                task,
                AaestroError(
                    category=ErrorCategory.TIMEOUT,
                    code=ErrorCode.TO_001,
                    message="task timed out delivering its response",
                    task_id=task.task_id,
                    retryable=True,
                ),
                usage=result.usage,
            )
        except AaestroError as err:
            return TaskResult.failed(task, err, usage=result.usage)
        return result.model_copy(update={"output": output})

    def _read(self, context: Any, call: Any) -> TaskRequest:
        """본문을 태스크로 되돌린다 — 입구 (``_admit``) 가 이미 같은 검사로 걸렀다."""
        return self._guard.read(context.get_user_input(), _verified_caller(call))

    async def cancel(self, context: Any, event_queue: Any) -> None:
        """취소는 상위 계층이 관리한다 — 여기서는 no-op."""


class RunningTaskStore(TaskStore):
    """Holds a task only while it runs — a finished task is dropped instead of stored.

    조회·목록·구독·취소와 기존 태스크에 잇는 메시지를 전부 거절하므로 끝난 태스크를 다시 읽는
    경로가 없다. SDK 기본 store 는 그것을 지우지 않아 요청 수만큼 쌓인다 (#414, 02 Statelessness).
    SDK 는 실행 중에 자기 사본으로 일하고 store 를 다시 읽지 않는다 — 종결 상태를 저장하지 않아도
    응답은 같다. 응답 뒤에 지우는 방식은 호출자가 끊은 뒤 끝난 태스크를 놓친다.
    """

    def __init__(self) -> None:
        self._running: dict[str, pb.Task] = {}

    def __len__(self) -> int:
        return len(self._running)

    async def save(self, task: pb.Task, context: Any) -> None:
        if task.status.state in TERMINAL_TASK_STATES:
            self._running.pop(task.id, None)
            return
        self._running[task.id] = _copy_of(task)

    async def get(self, task_id: str, context: Any) -> pb.Task | None:
        held = self._running.get(task_id)
        return None if held is None else _copy_of(held)

    async def list(self, params: Any, context: Any) -> NoReturn:
        raise UnsupportedOperationError

    async def delete(self, task_id: str, context: Any) -> None:
        self._running.pop(task_id, None)


def _copy_of(task: pb.Task) -> pb.Task:
    # SDK 는 저장한 뒤에도 같은 객체를 고친다 — 사본이 아니면 종결 상태가 store 로 새어 들어온다
    copy = pb.Task()
    copy.CopyFrom(task)
    return copy


class GuardedRequestHandler(DefaultRequestHandler):
    """The SDK request handler — only new-task sends are admitted, everything else is refused.

    SDK 핸들러는 태스크 조회·목록·구독·취소·push 설정을 **호출자 확인 없이** 연다 (#414).
    프레임워크 클라이언트는 새 태스크를 보내는 두 요청만 쓰므로 그 둘만 검사를 거쳐 열고,
    나머지는 전부 거절합니다 — 태스크 저장소에 닿기 전에, 누가 물었든 같은 응답으로.
    SDK 의 ``on_*`` 는 **전부 여기서 재정의**합니다: 재정의가 빠진 메서드는 SDK 기본 구현으로
    열립니다 (구조 테스트가 전수 대조한다).

    태스크 store 는 주입받지 않습니다 — 읽는 창구를 닫았으므로 끝난 태스크를 쥐는 store 를
    끼우면 쌓이기만 합니다 (``RunningTaskStore``).
    """

    def __init__(self, *, guard: InboundGuard, **kwargs: Any) -> None:
        super().__init__(task_store=RunningTaskStore(), **kwargs)
        self._guard = guard

    async def on_message_send(self, params: Any, context: Any) -> Any:
        await self._admit(params, context)
        return await super().on_message_send(params, context)

    async def on_message_send_stream(self, params: Any, context: Any) -> AsyncGenerator[Any]:
        await self._admit(params, context)
        async for event in super().on_message_send_stream(params, context):
            yield event

    async def on_get_task(self, params: Any, context: Any) -> NoReturn:
        raise self._refused("get_task")

    async def on_list_tasks(self, params: Any, context: Any) -> NoReturn:
        raise self._refused("list_tasks")

    async def on_cancel_task(self, params: Any, context: Any) -> NoReturn:
        raise self._refused("cancel_task")

    async def on_subscribe_to_task(self, params: Any, context: Any) -> AsyncGenerator[Any]:
        raise self._refused("subscribe_to_task")
        # SDK 는 스트림의 첫 이벤트를 당겨 실행 전 오류를 받는다 — async generator 여야 한다
        yield

    async def on_create_task_push_notification_config(self, params: Any, context: Any) -> NoReturn:
        raise self._refused("create_task_push_notification_config")

    async def on_get_task_push_notification_config(self, params: Any, context: Any) -> NoReturn:
        raise self._refused("get_task_push_notification_config")

    async def on_list_task_push_notification_configs(self, params: Any, context: Any) -> NoReturn:
        raise self._refused("list_task_push_notification_configs")

    async def on_delete_task_push_notification_config(self, params: Any, context: Any) -> NoReturn:
        raise self._refused("delete_task_push_notification_config")

    async def on_get_extended_agent_card(self, params: Any, context: Any) -> NoReturn:
        raise self._refused("get_extended_agent_card")

    def _refused(self, operation: str) -> A2AError:
        """The one answer every unopened request gets.

        응답은 태스크가 있든 없든, 자격이 있든 없든 같다 — 다르면 그 차이가 존재 여부를 알려 준다.
        요청이 보낸 값(task id · 헤더 주장)은 메시지에도 로그에도 싣지 않는다.
        """
        # 호출자를 확인하지 않고 거절하므로 a2a_caller 는 없다 — 헤더의 주장을 적으면
        # 위조된 이름이 로그에 남는다. 요청마다 한 줄이라 DEBUG 다 — 집계는 메트릭이 한다
        self._guard.refused(A2aRefusal.UNSUPPORTED)
        log.debug("a2a request refused", a2a_callee=self._guard.server.agent, operation=operation)
        return UnsupportedOperationError()

    async def _admit(self, params: Any, context: Any) -> None:
        """거부를 SDK 오류로 옮긴다 — 실행 전 오류는 SDK 가 오류 응답으로만 실어 보낸다.

        사유(``a2a:A2A_004`` 표기)를 메시지에 남겨야 호출자가 설정 문제와 peer 실패를 가른다.
        메시지는 코드와 피호출자 이름만 싣는다 — guard 의 에러는 헤더가 주장한 호출자 이름을 싣고,
        그 값은 확인되지 않았다 (#744). 내부 오류 (-32603) 가 아닌 코드로 답한다 — SDK 는 -32603 을
        스트리밍 요청마다 ERROR 로 남긴다. 처리된 거절이고 집계는 메트릭이 한다.
        """
        if params.message.task_id:
            # 기존 태스크에 잇는 메시지는 SDK 가 호출자 확인 전에 그 태스크를 찾아 "없음" 과
            # "이미 끝남" 을 다르게 답한다 — 조회와 같은 창구다. 새 위임은 늘 새 태스크다
            raise self._refused("message_send_to_existing_task")
        headers = headers_of(context)
        try:
            caller, ticket = await self._guard.admit_verified(headers)
            # 본문 · 깊이도 실행 전에 본다 — 실행기에서 거절하면 SDK 가 내부 오류 (-32603) 로 답하고
            # 요청마다 ERROR · traceback 을 남긴다 (#773). 실행기는 같은 검사를 다시 한다 (통과한다)
            self._guard.screen(headers, get_message_text(params.message), caller)
        except AaestroError as err:
            refusal = (
                f"[{err.category}:{err.code}] a2a call not admitted by {self._guard.server.agent}"
            )
            raise UnsupportedOperationError(message=refusal) from err
        state = getattr(context, "state", None)
        if state is not None:
            state[VERIFIED_CALLER_STATE] = caller
            state[VERIFIED_TICKET_STATE] = ticket


SDK_REFUSALS: Final[Mapping[int, A2aRefusal]] = MappingProxyType(
    {
        -32700: A2aRefusal.MALFORMED,  # 해석할 수 없는 JSON
        -32600: A2aRefusal.MALFORMED,  # JSON-RPC 요청 모양이 아니다
        -32602: A2aRefusal.MALFORMED,  # params 가 메서드의 메시지로 해석되지 않는다
        -32009: A2aRefusal.MALFORMED,  # 틀린 ``A2A-Version``
        -32601: A2aRefusal.UNSUPPORTED,  # 없는 메서드
    }
)
"""SDK 가 JSON-RPC 오류로 답한 거절 코드 → 사유 (#724) — 응답 코드로 세므로 guard 를 지난 뒤
SDK 가 낸 같은 코드 (예: -32602) 도 든다.

guard 의 거절은 이 코드를 내지 않는다 (``_refused`` · ``_admit`` 은 -32004) — 두 번 세지 않는다.
"""

_ERROR_OF: Final = {code: error for error, code in JSON_RPC_ERROR_CODE_MAP.items()}


class SdkRefusalCounter:
    """Counts the JSON-RPC errors the SDK answers before the guard sees the request.

    SDK 디스패처가 guard 앞에서 거절한 요청을 셉니다 (#724). SDK 를 고치지 않으려 응답의
    JSON-RPC 오류 코드를 읽습니다. 해석할 수 없는 본문은 SDK 에 넘기지 않고 여기서 답합니다 —
    SDK 는 그 경우 요청마다 traceback 을 stderr 에 직접 쓰고 (``traceback.print_exc``), 깨진
    UTF-8 · 너무 깊은 중첩은 내부 오류 (ERROR + traceback) 로 답합니다. 응답에 되실을 수 없는
    ``id`` (#1277) 와 짝 없는 surrogate 가 든 ``params`` · 배치 (#1296) 도
    여기서 거절합니다. SDK 의 거절은 ``data`` · ``message`` 에 받은 값을 되싣으므로 판정 (코드) 만
    남기고 코드마다 고정된 오류로 바꿔 내보냅니다 (#1304). 바깥의 ``BodyCap`` 이 올린 상한
    초과도 여기서 JSON-RPC 거절로 바꿉니다.
    """

    def __init__(self, app: Any, *, guard: InboundGuard, path: str = "/") -> None:
        self._app = app
        self._guard = guard
        self._path = path

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http" or scope["method"] != "POST" or scope["path"] != self._path:
            await self._app(scope, receive, send)
            return
        try:
            body = await Request(scope, receive).body()
        except BodyTooLarge:
            await self._too_large(send)
            return
        except BodyCutOff:
            # 클라이언트가 본문을 다 보내기 전에 끊었다 — 거절이 아니고 답할 상대도 없다
            return
        try:
            request = json.loads(body)
        except (ValueError, RecursionError):
            # 원인 문자열을 싣지 않는다 — 깨진 UTF-8 의 메시지는 받은 바이트를 되비춘다
            await self._answer(send, build_error_response(None, JSONParseError()))
            self._counted(-32700)
            return
        if isinstance(request, list):
            # SDK 도 배치를 이 코드로 거절하지만 원소를 먼저 만든다 — 원소의 params 가 surrogate 든
            # 문자열이면 그 오류를 되싣다 -32603 · ERROR 가 된다 (#1296)
            error = InvalidRequestError(message="Batch requests are not supported")
            await self._answer(send, build_error_response(None, error))
            self._counted(-32600)
            return
        if not _id_is_returnable(request):
            # SDK 는 받은 id 를 응답에 되실어 500 이 된다 — 태스크를 돌리기 전에 거절한다 (#1277)
            error = InvalidRequestError(message="request id is not encodable")
            await self._answer(send, build_error_response(None, error))
            self._counted(-32600)
            return
        request_id = request.get("id") if isinstance(request, dict) else None
        # SDK 처럼 문자열 · 정수 id 만 되싣는다
        returned = request_id if isinstance(request_id, str | int) else None
        if not _params_are_encodable(request):
            # SDK 는 params 오류에 받은 값을 되실어, 그 값이 surrogate 면 -32603 · ERROR 가 된다.
            # params 안의 다른 자리는 SDK 도 -32602 라 모든 자리를 그 코드로 답한다 (#1296)
            await self._answer(send, build_error_response(returned, InvalidParamsError()))
            self._counted(-32602)
            return
        replayed = False

        async def replay() -> Any:
            nonlocal replayed
            if replayed:
                return await receive()
            replayed = True
            return {"type": "http.request", "body": body, "more_body": False}

        is_json = False
        held: list[Any] = []

        async def observe(message: Any) -> None:
            nonlocal is_json
            if message["type"] == "http.response.start":
                headers = dict(message.get("headers") or [])
                is_json = headers.get(b"content-type", b"").startswith(b"application/json")
            if not is_json:
                # 스트림 (SSE) 은 담지 않는다 — 실행 전 거절은 늘 한 덩어리 JSON 응답이다
                await send(message)
                return
            held.append(message)
            if message["type"] == "http.response.start" or message.get("more_body", False):
                return
            code = _error_code(b"".join(found.get("body", b"") for found in held))
            if code is not None and code in SDK_REFUSALS:
                self._counted(code)
                await self._answer(send, build_error_response(returned, _ERROR_OF[code]()))
                return
            for found in held:
                await send(found)

        await self._app(scope, replay, observe)

    async def _too_large(self, send: Any) -> None:
        error = InvalidRequestError(message="request body too large")
        await self._answer(send, build_error_response(None, error), close=True)
        self._counted(-32600)

    def _counted(self, code: int) -> None:
        self._guard.refused(SDK_REFUSALS[code])
        # 요청마다 한 줄이라 DEBUG 다 — 집계는 메트릭이 한다 (형제 ``_refused`` 와 같은 결)
        log.debug(
            "a2a request refused by sdk", a2a_callee=self._guard.server.agent, jsonrpc_code=code
        )

    @staticmethod
    async def _answer(send: Any, payload: dict[str, Any], *, close: bool = False) -> None:
        # SDK 의 JSON-RPC 오류 응답과 같은 모양 — HTTP 200 + JSON 본문
        content = json.dumps(payload).encode("utf-8")
        headers = [
            (b"content-type", b"application/json"),
            (b"content-length", str(len(content)).encode("ascii")),
        ]
        if close:
            # 본문을 다 읽지 않은 응답 — 연결을 남기면 서버가 남은 본문을 끝까지 받는다
            headers.append((b"connection", b"close"))
        await send({"type": "http.response.start", "status": 200, "headers": headers})
        await send({"type": "http.response.body", "body": content})


def _id_is_returnable(request: Any) -> bool:
    """요청 ``id`` 를 응답에 실을 수 있나 — 짝 없는 surrogate 는 UTF-8 로 쓸 수 없다."""
    request_id = request.get("id") if isinstance(request, dict) else None
    if isinstance(request_id, str):
        try:
            request_id.encode("utf-8")
        except UnicodeEncodeError:
            return False
    return True


def _params_are_encodable(request: Any) -> bool:
    """``params`` 어디에도 짝 없는 surrogate 가 없나 — 키도 같이 본다."""
    params = request.get("params") if isinstance(request, dict) else None
    try:
        json.dumps(params, ensure_ascii=False).encode()
    except UnicodeEncodeError:
        return False
    return True


def _error_code(body: bytes) -> int | None:
    """JSON-RPC 응답의 오류 코드 — 성공 응답이거나 해석되지 않으면 None."""
    if b'"error"' not in body:
        return None
    try:
        found = json.loads(body)
    except (ValueError, RecursionError):
        return None
    error = found.get("error") if isinstance(found, dict) else None
    code = error.get("code") if isinstance(error, dict) else None
    return code if isinstance(code, int) else None


_SDK_CLIENT_ERROR_MESSAGES: Final = frozenset(
    {"Failed to validate base JSON-RPC request", "Failed to parse request params"}
)
"""SDK 가 요청의 잘못 (-32600 · -32602) 에 ``logger.exception`` 으로 남기는 메시지."""

SDK_REFUSAL_LOGGERS: Final = ("a2a.server.routes.jsonrpc_dispatcher", "a2a.utils.version_validator")


class SdkClientErrorFilter(logging.Filter):
    """Drops the SDK's per-request logs for requests it refused — real internal errors stay.

    SDK 가 요청의 잘못으로 거절할 때 요청마다 남기는 로그를 버립니다 (#724). 처리된 거절이라
    ERROR 가 아니고, 집계는 ``aaestro_a2a_refusals_total`` 이 합니다. -32602 의 로그는 params
    해석 오류 문자열 — 요청이 보낸 값 — 을 싣습니다. 내부 오류 (``Unhandled exception``, -32603
    응답) 의 ERROR 는 그대로 둡니다.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        if record.levelno < logging.ERROR:
            # 이 두 로거의 WARNING 은 클라이언트 오류 응답 한 줄 (-32603 은 ERROR 로 남는다)
            return False
        return record.msg not in _SDK_CLIENT_ERROR_MESSAGES


_SDK_CLIENT_ERRORS = SdkClientErrorFilter()


def quiet_sdk_client_errors() -> None:
    """SDK 거절 로그 필터를 단다 — 같은 인스턴스라 여러 번 불러도 하나다."""
    for name in SDK_REFUSAL_LOGGERS:
        logging.getLogger(name).addFilter(_SDK_CLIENT_ERRORS)


def encode_result(result: TaskResult) -> str:
    """결과를 peer 가 읽을 본문으로 — ``read_output`` 의 짝.

    실패면 구조화 에러를 싣는다 — 상태만 보내면 호출자는 "실패했다" 만 알고 **왜**(예: 권한
    에이전트의 ``ACC_003`` 거절)를 모른다. 에러 payload 는 호출자에게 보여도 되는 계약 표현이다.
    """
    body = (
        {"error": result.error.model_dump(mode="json")}
        if result.error is not None
        else result.output
    )
    text = json.dumps(body, ensure_ascii=False)
    try:
        text.encode()
    except UnicodeEncodeError:
        # 출력의 짝 없는 surrogate — 되살려 보내면 호출자의 다음 모델 호출이 터진다. 치환한다 (#792)
        return text.encode("utf-8", "replace").decode()
    return text


__all__ = [
    "DEFAULT_MAX_DEPTH",
    "MAX_IDENTIFIER_CHARS",
    "GuardedExecutor",
    "GuardedRequestHandler",
    "InboundGuard",
    "RunningTaskStore",
    "SdkClientErrorFilter",
    "SdkRefusalCounter",
    "encode_result",
    "headers_of",
    "quiet_sdk_client_errors",
    "read_task",
]
