"""Request body size cap shared by every HTTP surface (control plane, agentd Control API).

본문을 FastAPI 가 읽기 **전에** 상한을 본다 — 선언된 ``Content-Length`` 가 넘으면 한 바이트도
읽지 않고, chunked 는 누적이 상한을 넘기는 청크에서 멈춘다. 둘 다 413 (typed ``VAL_002`` 로
옮겨지는 ``StarletteHTTPException``) 이다.
"""

from __future__ import annotations

from fastapi import Request
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.requests import ClientDisconnect

from aaestro.http_errors import FRAMEWORK_BODY_PARSE_DETAIL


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


def too_large() -> StarletteHTTPException:
    # 본문을 다 읽지 않은 응답 — 연결을 남기면 서버가 남은 본문을 끝까지 받는다 (#744 와 같은 이유)
    return StarletteHTTPException(
        status_code=413, detail="request body too large", headers={"connection": "close"}
    )


async def read_capped(request: Request, limit: int) -> bytes:
    """Read the whole body, stopping as soon as it exceeds ``limit``.

    읽은 본문은 FastAPI 가 같은 ``request.body()`` 로 다시 쓰도록 되돌려 둔다.

    Raises:
        StarletteHTTPException: 413 — 선언 길이 또는 누적이 상한을 넘었다. 400 — 읽다가 끊겼다.
    """
    if declared_over(request.headers.get("content-length", ""), limit):
        raise too_large()
    chunks: list[bytes] = []
    size = 0
    try:
        async for chunk in request.stream():
            size += len(chunk)
            if size > limit:
                raise too_large()
            chunks.append(chunk)
    except ClientDisconnect:
        # 끊긴 요청 — 답할 상대가 없다. 500 · traceback 대신 본문 해독 실패와 같은 400 으로 끝낸다
        raise StarletteHTTPException(400, detail=FRAMEWORK_BODY_PARSE_DETAIL) from None
    data = b"".join(chunks)
    # starlette 가 body() 의 캐시로 쓰는 속성 — 공개된 되돌림 수단이 없다
    request._body = data  # noqa: SLF001
    return data
