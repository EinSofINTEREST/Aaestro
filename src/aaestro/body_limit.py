"""Request body size cap shared by every HTTP surface (control plane, agentd, memory, egress, A2A).

본문 상한과 "읽어 버린 뒤 거절" 을 맡는 ASGI 미들웨어 하나 (:class:`BodyCap`, #1263). 받지 않은
본문을 남기고 연결을 닫으면 커널이 RST 를 보내 클라이언트는 거절 대신 끊김을 본다 — 그래서 넘친
본문은 한도까지 읽어 버린 뒤 거절한다. 거절은 예외로 올리고 응답의 모양은 각 앱이 정한다: FastAPI
앱은 기존 ``HTTPException`` 핸들러가 typed 413 · 400 을, A2A 포트는 HTTP 200 + JSON-RPC -32600 을
낸다.
"""

from __future__ import annotations

import asyncio
import contextlib
from typing import TYPE_CHECKING, NoReturn

from fastapi import HTTPException
from starlette.datastructures import Headers

from aaestro.http_errors import FRAMEWORK_BODY_PARSE_DETAIL

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from starlette.types import ASGIApp, Message, Receive, Scope, Send

DRAIN_MAX_BYTES = 16 * 1024 * 1024
"""상한을 넘긴 뒤 더 읽어 버리는 양의 한도 — 총 수신량은 ``상한 + min(상한, 이 값)`` 까지다."""
DRAIN_TIMEOUT_S = 5.0
"""버리기 시작한 뒤의 시간 한도 — 상한 안의 본문을 읽는 시간에는 걸지 않는다."""


# fastapi 의 HTTPException 이어야 한다 — FastAPI 는 본문을 읽다 난 다른 예외를 400 으로 바꾼다
class BodyTooLarge(HTTPException):  # noqa: N818 — 거절의 이름
    """The body passed the cap — 413, closing the connection."""

    def __init__(self) -> None:
        # 본문이 남았을 수 있는 응답 — 연결을 남기면 서버가 남은 본문을 끝까지 받는다 (#744)
        super().__init__(413, "request body too large", {"connection": "close"})


class BodyCutOff(HTTPException):  # noqa: N818 — 거절의 이름
    """The client hung up mid-body — 400, the same as a body that could not be read."""

    def __init__(self) -> None:
        super().__init__(400, FRAMEWORK_BODY_PARSE_DETAIL)


def declared_over(declared: str, limit: int) -> bool:
    """``Content-Length`` 가 상한을 넘는가 — 없거나 숫자가 아니면 읽으며 센다."""
    # 자리 수를 먼저 본다 — 아주 긴 숫자를 int() 로 바꾸다 예외가 나지 않게
    digits = declared.lstrip("0")  # 앞의 0 은 자리 수에 세지 않는다
    # ASCII 숫자만 — ``str.isdigit()`` 은 ``²`` 같은 문자도 받아 ``int()`` 가 실패한다
    return (
        declared.isascii()
        and declared.isdigit()
        and (len(digits) > len(str(limit)) or int(digits or "0") > limit)
    )


class BodyCap:
    """ASGI middleware that caps the request body and drains an oversized one before refusing.

    앱이 본문을 읽는 ``receive`` 를 감싼다. 인증 미들웨어와 ``ErrorBoundary`` 보다 **안쪽** (먼저
    ``add_middleware``) 에 붙인다 — 예외가 앱의 핸들러에 닿고, 자격 없는 요청은 ``receive`` 를
    부르지 않으므로 본문을 읽지 않는다.

    한계: 버리는 동안 상한 안에서 이미 받은 조각은 앱의 ``Request.body()`` 가 쥔다 — 요청당 최대
    상한 + 넘긴 조각 하나이고, 버린 조각은 쌓이지 않는다.

    Args:
        limit: The cap in bytes, or a function of the scope. 첫 ``receive`` 때 정한다 — 라우트가
            매칭된 뒤라 ``scope["route"]`` 로 가를 수 있다.
        drain_if: Whether an oversized request deserves draining — 넘친 요청에서만 부른다. 거짓이면
            더 읽지 않고 거절한다. 없으면 늘 버린다.

    Raises:
        BodyTooLarge: from ``receive`` — 선언 길이 또는 누적이 상한을 넘었다.
        BodyCutOff: from ``receive`` — 본문이 끝나기 전에 끊겼다.
    """

    def __init__(
        self,
        app: ASGIApp,
        *,
        limit: int | Callable[[Scope], int],
        drain_if: Callable[[Scope], Awaitable[bool]] | None = None,
    ) -> None:
        self.app = app
        self.limit = limit
        self.drain_if = drain_if

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            receive = _CappedReceive(self, scope, receive)
        await self.app(scope, receive, send)


class _CappedReceive:
    """요청 하나의 ``receive`` — 받은 양을 세고 넘치면 거절한다."""

    def __init__(self, cap: BodyCap, scope: Scope, receive: Receive) -> None:
        self._cap = cap
        self._scope = scope
        self._receive = receive
        self._limit: int | None = None
        self._received = 0
        self._complete = False
        self._over = False

    async def __call__(self) -> Message:
        if self._over:
            raise BodyTooLarge
        if self._complete:
            # 본문 뒤의 receive 는 끊김 감시다 (SSE) — 그대로 흘린다
            return await self._receive()
        if self._limit is None:
            limit = self._cap.limit
            self._limit = limit(self._scope) if callable(limit) else limit
            if self._declared_over(self._limit):
                await self._refuse(self._limit)
        message = await self._take()
        if self._received > self._limit:
            await self._refuse(self._limit)
        return message

    def _declared_over(self, limit: int) -> bool:
        return declared_over(Headers(scope=self._scope).get("content-length", ""), limit)

    async def _take(self) -> Message:
        message = await self._receive()
        if message["type"] != "http.request":
            raise BodyCutOff
        self._received += len(message.get("body", b""))
        self._complete = not message.get("more_body", False)
        return message

    async def _refuse(self, limit: int) -> NoReturn:
        self._over = True
        ceiling = limit + min(limit, DRAIN_MAX_BYTES)
        worth_draining = (
            not self._complete and self._received <= ceiling and not self._declared_over(ceiling)
        )
        drain_if = self._cap.drain_if
        if worth_draining and (drain_if is None or await drain_if(self._scope)):
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(DRAIN_TIMEOUT_S):
                    while not self._complete and self._received <= ceiling:
                        await self._take()
        raise BodyTooLarge


__all__ = [
    "DRAIN_MAX_BYTES",
    "DRAIN_TIMEOUT_S",
    "BodyCap",
    "BodyCutOff",
    "BodyTooLarge",
    "declared_over",
]
