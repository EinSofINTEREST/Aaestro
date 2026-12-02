"""SQLite failure classification shared by the storage backends.

SQLite 저장소들이 공유하는 실패 분류. 메모리 · 권한 저장소가 같은 기준으로 재시도 여부를 정한다.
"""

from __future__ import annotations

import sqlite3

SQLITE_PRIMARY_CODE_MASK = 0xFF
"""확장 결과 코드의 아래 8비트가 기본 결과 코드다 (``SQLITE_BUSY_SNAPSHOT`` → ``SQLITE_BUSY``)."""

SQLITE_TRANSIENT_CODES = frozenset({sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED})
"""다시 걸면 풀릴 수 있는 SQLite 실패 — 다른 연결이 쥔 잠금뿐이다."""


def sqlite_transient(err: BaseException) -> bool:
    """Return True only for lock contention (``SQLITE_BUSY`` / ``SQLITE_LOCKED``).

    잠금만 일시 장애다. 없는 테이블 · 문법 오류도 ``OperationalError`` 로 오므로 타입으로 가르면
    영구 실패가 재시도 가능으로 나간다.
    """
    code = getattr(err, "sqlite_errorcode", None)
    return isinstance(code, int) and code & SQLITE_PRIMARY_CODE_MASK in SQLITE_TRANSIENT_CODES
