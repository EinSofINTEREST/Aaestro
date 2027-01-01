"""A2A transport bound to the official SDK.

``PeerTransport`` 뒤에 ``a2a-sdk`` 를 바인딩한다. SDK 는 이 경계 밖으로
새어나가지 않는다 — ``A2AClient`` 는 protobuf 를 알지 못한다.

SDK 의 ``send_message`` 는 protobuf 를 요구하고 **스트림**을 돌려주므로,
여기서 프레임워크 타입과 오가는 변환을 맡는다.
"""

from __future__ import annotations

import asyncio
import json
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import httpx
import structlog
from a2a.client import ClientConfig, ClientFactory
from a2a.client.errors import A2AClientError
from a2a.types import a2a_pb2 as pb
from a2a.utils.errors import A2AError

from aaestro.core.agent import TaskResult
from aaestro.core.body_caps import A2A_BODY_MAX_BYTES, refuse_oversized
from aaestro.core.errors import AaestroError, ErrorCode
from aaestro.core.routing import rendezvous
from aaestro.protocols.a2a.errors import (
    a2a_error,
    peer_failure,
    task_rejected,
    undecidable,
    unreachable,
)

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from a2a.client import Client

    from aaestro.core.agent import TaskRequest

log = structlog.get_logger(__name__)

_CALL_HEADERS: ContextVar[dict[str, str]] = ContextVar("aaestro_a2a_call_headers")
"""이 호출에 실을 헤더 — 태스크마다 따로다. peer 클라이언트는 공유하지만 표는 호출마다 다르다."""


async def apply_call_headers(request: httpx.Request) -> None:
    """httpx 요청 훅 — 지금 태스크의 호출 헤더를 싣는다.

    공유 클라이언트의 헤더를 바꾸면 동시 호출이 서로의 표를 싣는다. 컨텍스트 변수는 태스크마다
    독립이므로 같은 peer 에 동시에 보내도 섞이지 않는다.
    """
    request.headers.update(_CALL_HEADERS.get({}))


TOKEN_HEADER = "x-aaestro-a2a-token"  # noqa: S105 — 헤더 이름이지 값이 아니다
CALLER_HEADER = "x-aaestro-a2a-caller"

STATE_NAMES: dict[int, str] = {
    pb.TaskState.TASK_STATE_SUBMITTED: "submitted",
    pb.TaskState.TASK_STATE_WORKING: "working",
    pb.TaskState.TASK_STATE_COMPLETED: "completed",
    pb.TaskState.TASK_STATE_FAILED: "failed",
    pb.TaskState.TASK_STATE_CANCELED: "canceled",
    pb.TaskState.TASK_STATE_REJECTED: "failed",
}
"""SDK enum → ``map_status`` 가 아는 이름.

``REJECTED`` 를 ``failed`` 로 접는다: 프레임워크의 ``TaskStatus`` 에 거절이
따로 없고, 호출자 입장에서 둘 다 "peer 가 하지 않았다" 이다.
"""


def state_name(state: int) -> str:
    """protobuf 상태를 이름으로 — 미지의 값은 그대로 드러낸다.

    조용히 completed 로 접으면 실패한 위임이 성공으로 보인다.
    """
    known = STATE_NAMES.get(state)
    return known if known is not None else f"unknown-{state}"


def build_message(task: TaskRequest) -> pb.Message:
    """태스크를 A2A 메시지로 옮긴다.

    입력은 JSON 본문 한 덩이로 싣는다 — peer 가 같은 ``TaskRequest`` 계약을
    쓰므로 구조를 잃지 않는다.
    """
    payload: dict[str, Any] = {
        "task_id": task.task_id,
        "run_id": task.run_id,
        "node_id": task.node_id,
        "input": task.input,
        "trace": task.trace.model_dump(mode="json"),
        # 호출자가 기다리는 시간 — 피호출자는 이것으로 자기 마감을 줄이기만 한다 (#395)
        "config": {"timeout_s": task.config.timeout_s},
    }
    if task.run_unconfirmed:
        # 부정 표식 — 피호출자가 이 run 을 기억 접근에 싣지 않게 한다 (#765)
        payload["run_unconfirmed"] = True
    # task_id 는 **비워 둔다**: 값을 채우면 SDK 가 기존 task 의 후속 메시지로
    # 읽어 아직 없는 task 를 찾다 실패한다. 새 위임은 새 task 다
    return pb.Message(
        message_id=task.task_id,
        role=pb.Role.ROLE_USER,
        parts=[pb.Part(text=json.dumps(payload, ensure_ascii=False))],
    )


def read_output(task: pb.Task) -> dict[str, Any]:
    """peer 의 산출물을 꺼낸다 — JSON 이 아니면 원문을 그대로 싣는다."""
    texts = [
        part.text
        for artifact in task.artifacts
        for part in artifact.parts
        if part.WhichOneof("content") == "text"
    ]
    if not texts:
        return {}
    joined = "".join(texts)
    try:
        loaded = json.loads(joined)
    except json.JSONDecodeError:
        return {"text": joined}
    return loaded if isinstance(loaded, dict) else {"result": loaded}


TRANSIENT_STATUSES = frozenset({408, 429, 503})
"""스트림 요청에서 태스크를 시작하기 전의 거절로 보는 HTTP 상태 — 요청 마감 · 과부하 · 일시 중단."""


def _status_of(err: Exception) -> int | None:
    """카드 실패의 HTTP 상태 — SDK 는 ``status_code``, raw httpx 는 ``response`` 에 둔다."""
    if isinstance(err, httpx.HTTPStatusError):
        return err.response.status_code
    return getattr(err, "status_code", None)


def _client_rejection(caller: str, callee: str, err: Exception, **details: Any) -> AaestroError:
    """SDK 클라이언트 쪽 실패를 영구 거부로 — 사유는 종류 이름과 상태만 싣는다.

    ``str(err)`` 는 peer 의 내부 URL 을 들고 ``reason`` 은 모델에 실린다 (#776 · #792).
    """
    cause = err.__cause__
    status = details.pop("status", None) or _status_of(err)
    if status is None and isinstance(cause, httpx.HTTPStatusError):
        status = _status_of(cause)
    if status is not None:
        details["status"] = status
    # 상태 · 원인 종류는 모델 본문에서 실패를 가르는 단서다 — URL 이 든 문자열은 싣지 않는다
    reason = type(err).__name__
    if cause is not None:
        reason += f" caused by {type(cause).__name__}"
    if status is not None:
        reason += f" (HTTP {status})"
    return task_rejected(caller, callee, reason=reason, **details)


def _card_failure_is_transient(err: Exception) -> bool:
    """AgentCard 를 얻지 못한 실패가 다시 시도하면 달라질 수 있는가."""
    status = _status_of(err)
    if status is not None:
        return status in (408, 429) or status >= 500
    # 스킴 거절은 연결 풀이 연결을 잡기 전에 낸다 — RequestError 계열이지만 다시 보내도 같다 (#1125)
    if isinstance(err, httpx.UnsupportedProtocol) or isinstance(
        err.__cause__, httpx.UnsupportedProtocol
    ):
        return False
    # 상태가 없으면 연결 · 전송 오류만 일시다 — 카드 본문 해석 실패는 다시 받아도 같다
    return isinstance(err, httpx.RequestError) or isinstance(err.__cause__, httpx.RequestError)


@dataclass
class SdkPeerTransport:
    """The ``PeerTransport`` implementation backed by ``a2a-sdk``.

    peer 주소는 **runtime 이 주입**합니다 — 에이전트는 자신이 부를 수 있는
    peer 의 주소를 스스로 알아내지 않습니다 (03 Discovery). peer 마다 레플리카 주소 전부가
    오고, 위임 task_id 의 rendezvous 로 레플리카를 고릅니다 (#853) — 같은 위임은 같은
    레플리카로 가서 피호출자의 (호출자, task_id) 합류 · 완료 캐시가 재시도를 합칩니다.
    """

    agent: str
    """이 transport 를 소유한 caller — 에러의 출처 표시에 쓰인다."""

    addresses: Mapping[str, Sequence[str]]
    """peer 이름 → 레플리카 주소들 (레플리카 순서)."""
    timeout_s: float = 120.0
    _clients: dict[tuple[str, str], Client] = field(default_factory=dict, init=False)
    _creating: dict[tuple[str, str], asyncio.Lock] = field(default_factory=dict, init=False)

    def __post_init__(self) -> None:
        # 문자열도 Sequence[str] 라 글자마다 주소로 읽힌다 — 조용히 틀리지 않게 막는다
        if any(isinstance(found, str) for found in self.addresses.values()):
            raise TypeError("peer addresses must be sequences of addresses, not strings")

    def call_headers(self, token: str, headers: Mapping[str, str]) -> dict[str, str]:
        """peer 호출에 실을 헤더.

        caller 이름이 없으면 callee 가 어느 방향인지 확인할 수 없고, token 이
        없으면 이름 주장만 남는다 — 둘 다 있어야 03 의 이중 방어가 성립한다.
        """
        return {TOKEN_HEADER: token, CALLER_HEADER: self.agent, **dict(headers)}

    async def send(
        self, *, callee: str, task: TaskRequest, token: str, headers: Mapping[str, str]
    ) -> TaskResult:
        """Send one task to a peer and await its terminal result.

        peer 에게 태스크를 보내고 종료 상태를 기다립니다.

        Args:
            callee: The peer agent name.
            task: The task to delegate.
            token: The per-edge token the callee verifies.
            headers: Extra headers — trace 전파에 쓰입니다.

        Returns:
            The peer's result.

        Raises:
            AaestroError: A2A/``A2A_002`` if the peer is unreachable,
                ``A2A_003`` if the peer reports failure or the stream ends with no
                terminal state (``details.cutoff`` — whether it started is unknown).
        """
        # 집 레플리카부터 점수 순 — 연결 전 도달 불가 (A2A_002) 일 때만 다음으로 넘어간다.
        # 그 밖의 실패 (끊김 · 거절 · ACC_002) 는 태스크가 이미 닿았을 수 있어 넘어가지 않는다.
        # shortcut: 집에서 끊긴 (cutoff) 위임을 다시 부를 때 집이 A2A_002 면 다음 레플리카가
        # 그 위임을 다시 실행해 겹칠 수 있다 (합류 · 완료 캐시는 레플리카마다다),
        # 겹침이 실제로 보이면 레플리카를 넘는 멱등 키 저장소를 둔다
        candidates = sorted(
            self.addresses.get(callee, ()),
            key=lambda found: rendezvous(task.task_id, found),
            reverse=True,
        )
        if not candidates:
            raise unreachable(self.agent, callee, reason="peer address was not injected")
        for address in candidates[:-1]:
            try:
                return await self._send_to(callee, address, task, token=token, headers=headers)
            except AaestroError as err:
                if err.code != ErrorCode.A2A_002:
                    raise
                log.warning(
                    "a2a peer replica unreachable, trying the next replica",
                    a2a_caller=self.agent,
                    a2a_callee=callee,
                    a2a_task_id=task.task_id,
                    error_code=err.code,
                )
        return await self._send_to(callee, candidates[-1], task, token=token, headers=headers)

    async def _send_to(
        self,
        callee: str,
        address: str,
        task: TaskRequest,
        *,
        token: str,
        headers: Mapping[str, str],
    ) -> TaskResult:
        """레플리카 하나에 보낸다."""
        failure: AaestroError | None = None
        try:
            client = await self._client(callee, address, token=token, headers=headers)
        except (A2AClientError, httpx.HTTPError, httpx.InvalidURL) as err:
            # AgentCard 를 얻지 못했다 — 태스크를 보내기 전이라 일시 장애는 재시도해도 안전하다.
            # 영구 오류 (404 등 · 해석할 수 없는 카드 · 요청을 만들기 전 거절된 주소 — InvalidURL 은
            # HTTPError 계열이 아니다, #1125) 는 다시 받아도 같다 — 비재시도 (#776)
            if _card_failure_is_transient(err):
                failure = unreachable(self.agent, callee, cause=type(err).__name__)
            else:
                failure = _client_rejection(self.agent, callee, err)
        if failure is not None:
            # except 밖에서 올린다 — 안에서 올리면 SDK 예외가 __context__ 로 남는다. 그 예외는
            # 카드 URL 을 들고 원인 사슬은 모델에 실린다 (#792)
            raise failure from failure.__cause__
        # 표는 만료되어 새로 받는다 — 헤더는 이 호출의 것으로, 이 태스크 안에서만 싣는다
        scoped = _CALL_HEADERS.set(self.call_headers(token, headers))
        try:
            return await self._exchange(client, callee, task)
        finally:
            _CALL_HEADERS.reset(scoped)

    async def _exchange(self, client: Client, callee: str, task: TaskRequest) -> TaskResult:
        request = pb.SendMessageRequest(message=build_message(task))

        final: pb.Task | None = None
        try:
            async for response in client.send_message(request):
                if response.WhichOneof("payload") != "task":
                    continue
                final = response.task
                if state_name(final.status.state) not in ("submitted", "working"):
                    break
        except A2AError as err:
            # callee 가 거부한 사유를 그대로 살린다 — 전부 A2A_003 으로 뭉개면
            # allowlist 위반(설정 문제)과 peer 실패(운영 문제)가 구분되지 않는다
            refusal = self._refusal(callee, err)
            # SDK 클라이언트 쪽 실패의 원 예외는 peer 내부 URL 을 든다 — 원인에 두지 않고 정리된
            # 사유 (``refusal.__cause__``) 만 남긴다 (#792)
            raise refusal from (refusal.__cause__ if isinstance(err, A2AClientError) else err)

        return self._result(task, callee, final)

    def _refusal(self, callee: str, err: A2AError) -> AaestroError:
        """peer 가 돌려준 거부를 프레임워크 에러로 옮긴다.

        SDK 는 원격 에러를 문자열로만 실어 오므로 코드 표기를 되읽는다 —
        구조화된 채널이 없다.
        """
        if isinstance(err.__cause__, (httpx.ConnectError, httpx.ConnectTimeout)):
            # SDK 가 httpx 오류를 A2AClientError 로 감싸 원인에 둔다 — 연결을 맺지 못했다면 요청이
            # 나가기 전이라 다시 보내도 안전하다 (#745)
            return unreachable(self.agent, callee, cause=type(err.__cause__).__name__)
        text = str(err)
        for code in (ErrorCode.A2A_004, ErrorCode.A2A_005):
            if f"a2a:{code}" in text:
                return a2a_error(code, text, caller=self.agent, callee=callee, retryable=False)
        if f"network:{ErrorCode.ACC_002}" in text:
            # 피호출자가 레지스트리 판정을 받지 못했다 — 재시도 가능한 장애이지 거부가 아니다
            return undecidable(self.agent, callee)
        if isinstance(err.__cause__, httpx.HTTPStatusError):
            status = err.__cause__.response.status_code
            if status in TRANSIENT_STATUSES:
                # 응답 상태는 본문 전에 온다 — 408 · 429 · 503 은 앱 앞단 (uvicorn) 의 과부하 · 중단
                # 거절이라 태스크가 시작되지 않았다 (#776)
                return unreachable(self.agent, callee, cause="HTTPStatusError", status=status)
            if status < 500:
                # 주소 · 인증 · 요청 문제 — 다시 보내도 같은 답이다. 답이 왔으므로 끊김이 아니다
                return _client_rejection(self.agent, callee, err, status=status)
            # 그 밖의 5xx (500 · 502 · 504) 는 앞단이 실행 중에 낸 것일 수 있다 — 아래 끊김 경로
        # SDK 클라이언트 쪽 실패 (스트림 도중 네트워크 · 타임아웃 · 프레임 해석) 는
        # 시작 여부를 알 수 없는 끊김이다 (#745) — callee 가 답한 거절 (그 밖의 A2AError) 과 구분
        if isinstance(err, A2AClientError):
            return _client_rejection(self.agent, callee, err, cutoff=True)
        return task_rejected(self.agent, callee, reason=text, cutoff=False)

    def _result(self, task: TaskRequest, callee: str, final: pb.Task | None) -> TaskResult:
        """스트림 결과를 프레임워크 표현으로 옮긴다."""
        if final is None or state_name(final.status.state) in ("submitted", "working"):
            # 종료 상태 없이 끝난 스트림을 성공으로 접으면 빈 결과가 state 로 흘러간다. 시작 여부를
            # 알 수 없는 끊김이라 retryable 이면 부수효과가 두 번 날 수 있다 — A2A_003 (#729)
            # cutoff 는 circuit breaker 가 본다 — peer 가 답한 거절이 아니라 끊김이다
            raise task_rejected(self.agent, callee, reason="no terminal task state", cutoff=True)

        name = state_name(final.status.state)
        if name == "completed":
            return TaskResult.completed(task, output=read_output(final))
        peer_error = read_output(final).get("error")
        if isinstance(peer_error, dict):
            # 피호출자가 실어 보낸 사유 — 코드로 대응을 가를 수 있게 그대로 싣는다. 분류
            # (시작 전 거절만 A2A_001) 는 transport 경로와 같은 peer_failure 가 한다.
            # details.started 는 피호출자가 정한 값이라 신뢰할 수 없다 — 자동 재시도 계층이
            # 이 값으로 판단하게 되면 다시 따진다
            raise peer_failure(self.agent, callee, peer_error, state=name)
        raise task_rejected(self.agent, callee, state=name)

    async def _client(
        self, callee: str, address: str, *, token: str, headers: Mapping[str, str]
    ) -> Client:
        """레플리카 (peer, 주소) 별 클라이언트 — SDK 는 그 레플리카 카드의 URL 로 보낸다."""
        key = (callee, address)
        if key in self._clients:
            return self._clients[key]
        # 동시에 처음 부르면 둘이 따로 만들어 하나를 덮어쓴다 — 레플리카마다 한 번만 만든다
        async with self._creating.setdefault(key, asyncio.Lock()):
            if key in self._clients:
                return self._clients[key]
            factory = ClientFactory(ClientConfig(httpx_client=self._new_http(), streaming=True))
            self._clients[key] = await factory.create_from_url(address)
            return self._clients[key]

    def _new_http(self) -> httpx.AsyncClient:
        """peer 하나의 HTTP 클라이언트.

        호출마다 달라지는 것(표·토큰)은 싣지 않는다 — 요청 훅이 호출마다 이 태스크의 것을 싣는다.
        """
        return httpx.AsyncClient(
            timeout=self.timeout_s,
            headers={CALLER_HEADER: self.agent},
            event_hooks={
                "request": [
                    apply_call_headers,
                    refuse_oversized(
                        A2A_BODY_MAX_BYTES,
                        message="a2a request body exceeds the peer's limit",
                        agent=self.agent,
                    ),
                ]
            },
        )

    async def close(self) -> None:
        """열어둔 peer 클라이언트를 정리한다."""
        for client in self._clients.values():
            await client.close()
        self._clients.clear()


__all__ = [
    "CALLER_HEADER",
    "apply_call_headers",
    "STATE_NAMES",
    "TOKEN_HEADER",
    "SdkPeerTransport",
    "build_message",
    "read_output",
    "state_name",
]
