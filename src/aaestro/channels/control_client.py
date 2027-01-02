"""The channel gateway's control plane client — eight routes only.

채널 게이트웨이의 control plane 클라이언트. 채널 범위 토큰이 닿는 여덟 (세션 만들기 · 세션
조회 · 세션 메시지 · run 조회 · 승인 게이트 조회 · 결정 (#1166) · run 평가 (#1092) · 인증 확인
(#1215)) 만 부른다.
CLI 클라이언트 (``aaestro.cli.control``) 와 같은 결로 실패를 옮기지만 cli 는 이 프로세스가
import 하지 않는 패키지라 필요한 최소만 둔다.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from urllib.parse import quote

import httpx
from pydantic import ValidationError

from aaestro.core.errors import (
    AaestroError,
    AaestroErrorPayload,
    ErrorCategory,
    ErrorCode,
    require_encodable,
)
from aaestro.core.startup import bearer_headers

if TYPE_CHECKING:
    from collections.abc import Mapping

DEFAULT_TIMEOUT_S = 10.0
GATEWAY_STATUSES = frozenset({502, 503, 504})
REFUSED_STATUSES = frozenset({401, 403})
"""형식 없는 본문의 이 상태는 일시 장애로 본다 — 그 밖의 형식 없는 실패는 CLI 와 같은 비재시도."""


class ControlClient:
    """Async client for the routes a channel token reaches.

    채널 토큰이 닿는 라우트용 클라이언트. 토큰은 헤더에만 있다 — 예외 문자열 · details 에
    싣지 않는다.

    Args:
        base_url: Control plane URL.
        token: Channel-scoped bearer token.
        transport: httpx transport — tests pass ``httpx.MockTransport``.
        timeout_s: Timeout for every call.
    """

    def __init__(
        self,
        base_url: str,
        token: str,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout_s: float = DEFAULT_TIMEOUT_S,
    ) -> None:
        self._base = base_url.rstrip("/")
        self._client = httpx.AsyncClient(
            base_url=self._base,
            headers=bearer_headers(token),
            transport=transport,
            timeout=timeout_s,
        )

    async def create_session(self, target: Mapping[str, Any]) -> dict[str, Any]:
        """``POST /v1/sessions`` — the session view; the channel token reaches its own sessions."""
        return _mapping(await self._request("POST", "/v1/sessions", body={"target": dict(target)}))

    async def get_session(self, session_id: str) -> dict[str, Any]:
        """``GET /v1/sessions/{id}`` — the session view with its ``turns``."""
        return _mapping(await self._request("GET", f"/v1/sessions/{quote(session_id, safe='')}"))

    async def post_message(
        self, session_id: str, text: str, *, message_id: str, followup: str, by: str
    ) -> dict[str, Any]:
        """``POST /v1/sessions/{id}/messages`` — the same ``message_id`` answers with its turn.

        같은 ``message_id`` 는 이미 있는 턴으로 답하므로 다시 보내도 안전하다.
        응답의 ``session_id`` 는 넘겨받은 세션일 수 있다.
        모양 (``session_id`` · ``seq`` · ``result``) 을 확인하고 — 없는 ``run_id`` 는 빈 문자열.
        """
        body = {"text": text, "message_id": message_id, "followup": followup, "by": by}
        path = f"/v1/sessions/{quote(session_id, safe='')}/messages"
        outcome = _mapping(await self._request("POST", path, body=body))
        run_id = outcome.get("run_id") or ""
        seq = outcome.get("seq")
        if not (
            isinstance(outcome.get("session_id"), str)
            and isinstance(seq, int)
            and not isinstance(seq, bool)
            and isinstance(outcome.get("result"), str)
            and isinstance(run_id, str)
        ):
            raise _malformed()
        return {**outcome, "run_id": run_id}

    async def get_run(self, run_id: str) -> dict[str, Any]:
        """``GET /v1/runs/{run_id}`` — the channel token reaches only the runs it submitted."""
        return _mapping(await self._request("GET", f"/v1/runs/{quote(run_id, safe='')}"))

    async def get_gate(self, run_id: str) -> dict[str, Any]:
        """``GET /v1/runs/{run_id}/gate`` — callers read ids only, never its ``state``."""
        return _mapping(await self._request("GET", f"/v1/runs/{quote(run_id, safe='')}/gate"))

    async def decide(self, run_id: str, gate_id: str, verdict: str, by: str) -> dict[str, Any]:
        """``POST /v1/runs/{run_id}/decisions`` — an already decided gate is ``GRAPH_006``."""
        body = {"gate_id": gate_id, "verdict": verdict, "by": by}
        path = f"/v1/runs/{quote(run_id, safe='')}/decisions"
        return _mapping(await self._request("POST", path, body=body))

    async def rate(
        self, run_id: str, rating: str, by: str, comment: str | None = None
    ) -> dict[str, Any]:
        """``POST /v1/runs/{run_id}/feedback`` — not idempotent: every call adds a rating."""
        body = {"rating": rating, "by": by}
        if comment is not None:
            body["comment"] = comment
        path = f"/v1/runs/{quote(run_id, safe='')}/feedback"
        return _mapping(await self._request("POST", path, body=body))

    async def check_auth(self) -> None:
        """``GET /v1/auth`` — succeeds only on 204, so a proxy's 200 page proves nothing.

        다른 트래픽 없이 채널 토큰이 통하는지 확인한다 (401 이 세션 없음인지 토큰 탓인지 가르기).
        """
        response = await self._send("GET", "/v1/auth")
        if response.status_code != httpx.codes.NO_CONTENT:
            raise _malformed()

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _request(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
    ) -> Any:
        response = await self._send(method, path, body=body)
        try:
            return response.json()
        except ValueError as err:
            raise _malformed() from err

    async def _send(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
    ) -> httpx.Response:
        extra: dict[str, Any] = {}
        if body is not None:
            # 짝 없는 surrogate 등 — 전송 계층에서 터져 control plane 장애로 읽히지 않게 (VAL_002)
            require_encodable(body, message="control plane request body cannot be encoded")
            extra["json"] = body
        try:
            response = await self._client.request(method, path, **extra)
        except httpx.TimeoutException as err:
            raise AaestroError(
                category=ErrorCategory.TIMEOUT,
                code=ErrorCode.NET_002,
                message=f"control plane did not answer in time at {self._base}",
                retryable=True,
                details={"url": self._base, "cause": type(err).__name__},
            ) from err
        except httpx.HTTPError as err:
            raise AaestroError(
                category=ErrorCategory.NETWORK,
                code=ErrorCode.NET_001,
                message=f"control plane is unreachable at {self._base}",
                retryable=True,
                details={"url": self._base, "cause": type(err).__name__},
            ) from err
        if response.status_code >= httpx.codes.BAD_REQUEST:
            raise _failed(response)
        return response


def _failed(response: httpx.Response) -> AaestroError:
    """Restore the control plane's typed problem; a formless one is a generic failure.

    봉투 (``{"error": payload}``) 가 맞으면 그 category · code · retryable 을 그대로 옮긴다 —
    재시도와
    ``GRAPH_006`` 판정이 코드에 기댄다. 봉투가 아니면 (프록시 페이지 · 401 의 detail) CLI 와 같은
    일반 실패다.
    """
    status = {"http_status": str(response.status_code)}
    try:
        body = response.json()
        payload = AaestroErrorPayload.model_validate(
            body.get("error") if isinstance(body, dict) else None
        )
    except (ValueError, ValidationError):
        if response.status_code in REFUSED_STATUSES:
            # 인증 거절은 형식 없는 detail 로 온다 — 메시지마다 GRAPH_001 만 남으면 원인을 모른다
            return AaestroError(
                category=ErrorCategory.FORBIDDEN,
                code=ErrorCode.ACC_001,
                message="control plane refused the channel token",
                details=status,
            )
        if response.status_code in GATEWAY_STATUSES:
            # 앞단 프록시 · 기동 중인 control plane — 닿지 못한 것과 같다, 재시도한다
            return AaestroError(
                category=ErrorCategory.NETWORK,
                code=ErrorCode.NET_001,
                message="control plane is unavailable",
                retryable=True,
                details=status,
            )
        return AaestroError(
            category=ErrorCategory.RUNTIME,
            code=ErrorCode.GRAPH_001,
            message="control plane request failed",
            details=status,
        )
    restored = AaestroError.from_payload(payload)
    restored.details = {**restored.details, **status}
    return restored


def _mapping(body: Any) -> dict[str, Any]:
    if not isinstance(body, dict):
        raise _malformed()
    return body


def _malformed() -> AaestroError:
    return AaestroError(
        category=ErrorCategory.RUNTIME,
        code=ErrorCode.GRAPH_001,
        message="control plane response has an unexpected shape",
    )
