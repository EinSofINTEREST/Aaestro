"""The channel gateway's control plane client — six routes only.

채널 게이트웨이의 control plane 클라이언트. 채널 범위 토큰이 닿는 여섯 (배포 목록 · run 제출 ·
run 조회 · 승인 게이트 조회 · 결정 · direct invoke) 만 부른다. CLI 클라이언트
(``aaestro.cli.control``) 와 같은 결로 실패를 옮기지만 cli 는 이 프로세스가 import 하지
않는 패키지라 필요한 최소만 둔다.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from urllib.parse import quote

import httpx
from pydantic import ValidationError

from aaestro.core.agent import CONTROL_OVERHEAD_S, DEFAULT_TASK_TIMEOUT_S
from aaestro.core.errors import (
    AaestroError,
    AaestroErrorPayload,
    ErrorCategory,
    ErrorCode,
    require_encodable,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

DEFAULT_TIMEOUT_S = 10.0
INVOKE_TIMEOUT_S = DEFAULT_TASK_TIMEOUT_S + 2 * CONTROL_OVERHEAD_S
"""direct invoke 대기 — control plane 이 태스크 timeout 위에 여유를 두고 typed 에러를 내므로 그보다
늦게 포기한다 (CLI ``invoke_agent`` 와 같은 계산)."""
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
        timeout_s: Timeout for the list and submit calls.
        invoke_timeout_s: Timeout for a direct invoke.
    """

    def __init__(
        self,
        base_url: str,
        token: str,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        invoke_timeout_s: float = INVOKE_TIMEOUT_S,
    ) -> None:
        self._base = base_url.rstrip("/")
        self._invoke_timeout_s = invoke_timeout_s
        self._client = httpx.AsyncClient(
            base_url=self._base,
            headers={"authorization": f"Bearer {token}"},
            transport=transport,
            timeout=timeout_s,
        )

    async def list_deployments(self) -> list[dict[str, Any]]:
        """``GET /v1/deployments`` — the ``items`` list."""
        body = await self._request("GET", "/v1/deployments")
        items = body.get("items") if isinstance(body, dict) else None
        if not isinstance(items, list):
            raise _malformed()
        return [item for item in items if isinstance(item, dict)]

    async def submit_run(
        self, deployment_id: str, input: Mapping[str, Any], *, run_id: str
    ) -> dict[str, Any]:
        """``POST /v1/runs`` — an existing ``run_id`` comes back as ``GRAPH_006``."""
        body = {"deployment_id": deployment_id, "input": dict(input), "run_id": run_id}
        return _mapping(await self._request("POST", "/v1/runs", body=body))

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

    async def invoke_agent(
        self, name: str, input: Mapping[str, Any], *, deployment: str | None = None
    ) -> dict[str, Any]:
        """``POST /v1/agents/{name}/invoke`` — the control plane issues the task and run ids."""
        return _mapping(
            await self._request(
                "POST",
                # 스키마가 이름을 좁혔어도 경로 조각으로 인코딩한다 — '/' · '?' 로
                # 다른 경로에 닿지 않게
                f"/v1/agents/{quote(name, safe='')}/invoke",
                body={"input": dict(input)},
                params={"deployment": deployment} if deployment is not None else None,
                timeout_s=self._invoke_timeout_s,
            )
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _request(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        params: dict[str, str] | None = None,
        timeout_s: float | None = None,
    ) -> Any:
        extra: dict[str, Any] = {}
        if body is not None:
            # 짝 없는 surrogate 등 — 전송 계층에서 터져 control plane 장애로 읽히지 않게 (VAL_002)
            require_encodable(body, message="control plane request body cannot be encoded")
            extra["json"] = body
        if timeout_s is not None:
            extra["timeout"] = timeout_s
        try:
            response = await self._client.request(method, path, params=params, **extra)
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
        try:
            return response.json()
        except ValueError as err:
            raise _malformed() from err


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
