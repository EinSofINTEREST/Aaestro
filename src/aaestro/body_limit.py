"""Request body size cap shared by every HTTP surface (control plane, agentd, memory, egress, A2A).

본문을 읽기 **전에** 상한을 본다 — 선언된 ``Content-Length`` 가 넘으면 한 바이트도 읽지 않고,
chunked 는 누적이 상한을 넘기는 청크에서 멈춘다. 이 모듈은 판정 (``declared_over`` ·
``collect_capped``) 만 공용으로 두고 응답은 각자 정한다: control plane · agentd · Memory Service 는
``read_capped`` 가 413 (typed ``VAL_002`` 로 옮겨지는 ``StarletteHTTPException``) 을, 이그레스
프록시는 남은 본문을 버린 뒤 같은 413 을, A2A 포트는 HTTP 200 + JSON-RPC -32600 을 낸다.
"""

from __future__ import annotations

from collections.abc import AsyncIterable

from fastapi import Request
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.requests import ClientDisconnect

from aaestro.http_errors import FRAMEWORK_BODY_PARSE_DETAIL

EGRESS_PROVIDER_BODY_MAX_BYTES = 16 * 1024 * 1024
"""이그레스 프록시의 모델 · 결정 provider 중계 본문 상한 (#1243) — 긴 대화 · 첨부를 싣는다.

agentd 가 보내기 전에 같은 값으로 잰다. agentd 이미지에는 ``egress`` 가 없어 여기 둔다."""
EGRESS_MCP_BODY_MAX_BYTES = 4 * 1024 * 1024
"""이그레스 프록시의 원격 MCP 본문 상한 (#1243) — agentd Control API 본문 상한과 같은 크기."""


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


class BodyTooLarge(Exception):  # noqa: N818 — 읽기를 끊는 내부 신호
    """누적한 본문이 상한을 넘었다."""


def too_large() -> StarletteHTTPException:
    # 본문을 다 읽지 않은 응답 — 연결을 남기면 서버가 남은 본문을 끝까지 받는다 (#744 와 같은 이유)
    return StarletteHTTPException(
        status_code=413, detail="request body too large", headers={"connection": "close"}
    )


async def collect_capped(chunks: AsyncIterable[bytes], limit: int) -> bytes:
    """Join ``chunks``, stopping at the chunk that pushes the total past ``limit``.

    청크를 모으되 누적이 상한을 넘는 청크에서 멈춘다 — 나머지는 읽지 않는다. Starlette
    ``Request.stream()`` 과 ASGI ``receive`` 루프 (A2A 미들웨어) 가 같은 판정을 쓴다.

    Raises:
        BodyTooLarge: 누적이 ``limit`` 를 넘었다.
    """
    parts: list[bytes] = []
    size = 0
    async for chunk in chunks:
        size += len(chunk)
        if size > limit:
            raise BodyTooLarge
        parts.append(chunk)
    return b"".join(parts)


async def read_capped(request: Request, limit: int) -> bytes:
    """Read the whole body, stopping as soon as it exceeds ``limit``.

    읽은 본문은 FastAPI 가 같은 ``request.body()`` 로 다시 쓰도록 되돌려 둔다.

    Raises:
        StarletteHTTPException: 413 — 선언 길이 또는 누적이 상한을 넘었다. 400 — 읽다가 끊겼다.
    """
    if declared_over(request.headers.get("content-length", ""), limit):
        raise too_large()
    try:
        data = await collect_capped(request.stream(), limit)
    except BodyTooLarge:
        raise too_large() from None
    except ClientDisconnect:
        # 끊긴 요청 — 답할 상대가 없다. 500 · traceback 대신 본문 해독 실패와 같은 400 으로 끝낸다
        raise StarletteHTTPException(400, detail=FRAMEWORK_BODY_PARSE_DETAIL) from None
    # starlette 가 body() 의 캐시로 쓰는 속성 — 공개된 되돌림 수단이 없다
    request._body = data  # noqa: SLF001
    return data
