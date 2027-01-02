"""Startup failure handling shared by the process entry points.

진입점 (agentd · control plane · Memory Service) 이 기동 실패를 같은 모양으로 보고하게 한다:
traceback 대신 구조화 로그 한 줄 (``error_code`` · ``details`` 의 path 와 ``{field, problem}``) 과
비정상 종료. ``AaestroError.__str__`` 은 details 를 싣지 않으므로 처리되지 않은 예외로 두면
운영자는 어느 파일의 어느 필드인지 알 수 없다.
"""

from __future__ import annotations

import unicodedata
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode

if TYPE_CHECKING:
    from collections.abc import Iterator

    import httpx


@contextmanager
def startup_guard(log: Any, message: str) -> Iterator[None]:
    """Turn an :class:`AaestroError` raised in the block into one critical log line and exit 1.

    블록에서 ``AaestroError`` 가 나면 ``log.critical`` 한 줄을 남기고 ``SystemExit(1)`` 한다.
    ``details`` 는 예약 키 (``event``, ``level`` …) 와 겹치지 않게 한 필드로 묶는다.
    """
    try:
        yield
    except AaestroError as err:
        log.critical(message, error_code=err.code, error_message=err.message, details=err.details)
        raise SystemExit(1) from None


def refuse_unsendable_credential(secret: str, settings: list[str], where: str = "") -> None:
    """Refuse to start with a credential that a request header cannot carry.

    자격은 latin-1 바이트로 나간다 — 그 밖의 글자가 들면 요청마다 실패한다. 제어 문자는
    자격에 있을 수 없는 글자라 오설정으로 본다 — 개행 · CR · NUL 은 전송도 되지 않아 요청마다
    일시 장애로 보인다 (#1285 · #1292). 끝 공백도 전송이 거절한다 — 양끝 공백은
    몰래 다듬지 않고 거절한다 (#1292). 값은 싣지 않는다 — 위치 (설정 이름 · ``where``) 만.

    Raises:
        AaestroError: CONFIG/``CFG_001`` on a control character, one outside latin-1, or surrounding
            whitespace.
    """
    if any(unicodedata.category(char) == "Cc" for char in secret):
        problem = "a control character, which no credential contains — check the setting"
    elif any(ord(char) > 0xFF for char in secret):  # 인코딩해 보면 그 예외가 값을 싣는다
        problem = "a character that latin-1 cannot carry in a request header"
    elif secret != secret.strip():
        problem = "leading or trailing whitespace"
    else:
        return
    raise AaestroError(
        category=ErrorCategory.CONFIG,
        code=ErrorCode.CFG_001,
        message=f"{where}the credential has {problem}",
        details={"settings": settings},
    )


def bearer_headers(credential: str) -> httpx.Headers:
    """The ``Authorization`` header carrying a credential ``refuse_unsendable_credential`` accepts.

    httpx 기본은 ASCII 다 — 기동이 받아들인 latin-1 자격이 요청마다 터지지 않게 한다
    (#1292 · #1308).
    """
    import httpx  # 기동 검사만 쓰는 진입점이 HTTP 클라이언트를 끌어오지 않게

    return httpx.Headers({"Authorization": f"Bearer {credential}"}, encoding="latin-1")


__all__ = ["bearer_headers", "refuse_unsendable_credential", "startup_guard"]
