"""Response delivery — hand an inbound A2A answer to the control plane's budget (#372).

연결이 ``response_budget`` 을 선언하면 피호출자는 응답 ``output`` 을 호출자에게 보내기 전에
control plane ``POST /v1/access/a2a/deliver`` 에 넘긴다. 예산 값 · 판정 · 원문 저장은
control plane 이 한다 — 이 모듈은 전달만 한다. 자격은 이 에이전트 자신의 신원이다.

실패는 원본을 보내는 것으로 물러나지 않는다: 예산은 호출자를 지키는 장치라 조용히 우회하지 않는다.
에러는 고정 문구로 만들고 받은 본문 · 원인을 싣지 않는다 — 호출자에게 그대로 가는 결과다.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

import httpx

from aaestro.core.body_caps import DELIVER_BODY_MAX_BYTES, refuse_oversized
from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode

DELIVER_PATH = "/v1/access/a2a/deliver"
"""control plane 라우트 — ``orchestrator.bodies.DELIVER_ROUTE`` 와 같다."""
REQUEST_TIMEOUT_S = 10.0
"""한 번의 전달 상한 — 실행기가 태스크의 남은 마감으로 한 번 더 자른다."""


@dataclass
class ResponseDelivery:
    """Deliver one inbound answer under its connection's budget.

    Attributes:
        agent: 이 에이전트 (피호출자) — 에러의 출처.
        base_url: control plane 주소.
        credential: 이 에이전트의 신원 — control plane 에만 보낸다.
    """

    agent: str
    base_url: str
    credential: str
    http: httpx.AsyncClient | None = None

    async def __call__(
        self, ticket_hash: str, run_id: str, a2a_task_id: str, output: dict[str, Any]
    ) -> dict[str, Any]:
        """The ``output`` to answer with — the original or its budgeted substitute.

        ``ticket_hash`` 는 이 에이전트의 A2A 입구가 확인한 표의 해시다 — 호출자 · 그 배포는 control
        plane 이 그 확인 기록으로 정한다 (#372).

        Raises:
            AaestroError: VALIDATION/``VAL_002`` (``details.kind: budget`` for ``overflow: fail``,
                ``too_large`` before sending),
                FORBIDDEN/``ACC_001`` if the control plane refuses this identity, the ticket
                record or the connection,
                GRAPH/``GRAPH_001`` if it has nowhere to keep the originals,
                NETWORK/``ACC_002`` (retryable) if it cannot be reached or answers otherwise.
        """
        body = {
            "ticket_hash": ticket_hash,
            "run_id": run_id,
            "a2a_task_id": a2a_task_id,
            "output": output,
        }
        # 짝 없는 surrogate 는 응답 인코딩 (``encode_result``) 과 같이 치환한다 — 보내지 못해
        # 실패하지 않게
        content = json.dumps(body, ensure_ascii=False).encode("utf-8", "replace")
        try:
            response = await self._client().post(
                DELIVER_PATH,
                content=content,
                headers=httpx.Headers(
                    {
                        "Authorization": f"Bearer {self.credential}",
                        "Content-Type": "application/json",
                    },
                    encoding="latin-1",
                ),
            )
        except httpx.HTTPError as err:
            raise self._unavailable() from err
        if response.status_code == httpx.codes.OK:
            delivered = _field(response, "output")
            if not isinstance(delivered, dict):
                raise self._unavailable()
            return delivered
        raise self._refused(response)

    async def aclose(self) -> None:
        if self.http is not None:
            await self.http.aclose()

    def _refused(self, response: httpx.Response) -> AaestroError:
        problem = _field(response, "error")
        problem = problem if isinstance(problem, dict) else {}
        code = problem.get("code")
        if code == ErrorCode.ACC_001 or response.status_code in (401, 403):
            return self._error(
                ErrorCategory.FORBIDDEN, ErrorCode.ACC_001, "response delivery refused"
            )
        if code == ErrorCode.VAL_002:
            details = problem.get("details")
            budget = isinstance(details, dict) and details.get("kind") == "budget"
            return self._error(
                ErrorCategory.VALIDATION,
                ErrorCode.VAL_002,
                "response exceeds the declared budget" if budget else "response delivery rejected",
                details={"kind": "budget"} if budget else {},
            )
        if code == ErrorCode.GRAPH_001:
            return self._error(
                ErrorCategory.GRAPH,
                ErrorCode.GRAPH_001,
                "reference delivery has nowhere to keep the originals",
            )
        return self._unavailable()

    def _unavailable(self) -> AaestroError:
        return self._error(
            ErrorCategory.NETWORK,
            ErrorCode.ACC_002,
            "response delivery unavailable",
            retryable=True,
        )

    def _error(
        self,
        category: ErrorCategory,
        code: ErrorCode,
        message: str,
        *,
        retryable: bool = False,
        details: dict[str, Any] | None = None,
    ) -> AaestroError:
        return AaestroError(
            category=category,
            code=code,
            message=message,
            agent=self.agent,
            retryable=retryable,
            details=details,
        )

    def _client(self) -> httpx.AsyncClient:
        if self.http is None:
            self.http = httpx.AsyncClient(
                base_url=self.base_url,
                timeout=REQUEST_TIMEOUT_S,
                event_hooks={
                    "request": [
                        refuse_oversized(
                            DELIVER_BODY_MAX_BYTES,
                            message="response delivery body exceeds the control plane's limit",
                            agent=self.agent,
                        )
                    ]
                },
            )
        return self.http


def _field(response: httpx.Response, key: str) -> Any:
    try:
        found = response.json()
    except ValueError:
        return None
    return found.get(key) if isinstance(found, dict) else None


__all__ = ["DELIVER_PATH", "ResponseDelivery"]
