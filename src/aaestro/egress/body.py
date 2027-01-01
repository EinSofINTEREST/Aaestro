"""Request body reading for the egress proxy: cap, then drain before refusing.

이그레스 프록시의 요청 본문 읽기 (#1243). 상한을 넘은 본문은 한도까지 읽어 버린 뒤 413 을 낸다 —
받지 않은 본문을 남기고 연결을 닫으면 클라이언트는 413 대신 끊김을 본다.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator

from fastapi import Request
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.requests import ClientDisconnect

from aaestro.body_limit import BodyTooLarge, collect_capped, declared_over, too_large
from aaestro.http_errors import FRAMEWORK_BODY_PARSE_DETAIL

DRAIN_FACTOR = 2
"""버리는 것까지 합친 총 수신량의 한도 — 상한의 배수."""
DRAIN_TIMEOUT_S = 5.0
"""버리기 시작한 뒤의 시간 한도 — 상한 안의 본문을 읽는 시간에는 걸지 않는다."""


async def read_or_drain(request: Request, limit: int) -> bytes:
    """Read the body, or discard an oversized one (bounded) so the client can see the 413.

    Raises:
        StarletteHTTPException: 413 — 선언 길이 또는 누적이 상한을 넘었다. 400 — 받다가 끊겼다.
    """
    ceiling = limit * DRAIN_FACTOR
    declared = request.headers.get("content-length", "")
    if declared_over(declared, ceiling):
        raise too_large()
    received = 0

    async def counted() -> AsyncIterator[bytes]:
        nonlocal received
        async for chunk in request.stream():
            received += len(chunk)
            yield chunk

    chunks = counted()
    try:
        if not declared_over(declared, limit):
            try:
                return await collect_capped(chunks, limit)
            except BodyTooLarge:
                pass  # 버리기는 이 절 밖에서 — 예외가 살아 있으면 모은 조각도 메모리에 남는다
        async with asyncio.timeout(DRAIN_TIMEOUT_S):
            while received <= ceiling and await anext(chunks, None) is not None:
                pass
    except TimeoutError:
        pass  # 한도까지 버렸다 — 남은 본문을 두고 거절한다
    except ClientDisconnect:
        # 끊긴 요청 — read_capped 와 같은 400 으로 끝낸다
        raise StarletteHTTPException(400, detail=FRAMEWORK_BODY_PARSE_DETAIL) from None
    raise too_large()
