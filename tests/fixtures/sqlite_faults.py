"""Real SQLite faults for storage tests — a held lock and a missing table (#850).

실제 잠금과 깨진 스키마로 sqlite 실패를 만든다. Python 에서 만든 `OperationalError` 는
`sqlite_errorcode` 가 없어 재시도 분류를 증명하지 못한다 (#844).
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from aaestro.core.errors import AaestroError, ErrorCode


@contextmanager
def locked_database(path: Path, conn: sqlite3.Connection) -> Iterator[None]:
    """다른 연결이 배타 잠금을 쥔다 — `conn` 은 기다리지 않고 `database is locked` 를 받는다."""
    conn.execute("PRAGMA busy_timeout = 0")
    holder = sqlite3.connect(path)
    holder.execute("BEGIN EXCLUSIVE")
    try:
        yield
    finally:
        holder.rollback()
        holder.close()


def drop_tables(path: Path, tables: tuple[str, ...]) -> None:
    with sqlite3.connect(path) as conn:
        for table in tables:
            conn.execute(f"DROP TABLE {table}")


def check_locked_is_retryable(
    store: Any, conn: sqlite3.Connection, path: Path, calls: Mapping[str, Callable[[Any], Any]]
) -> None:
    """모든 호출이 STOR_003 · retryable=True · 원인 sqlite3.Error 로 실패한다."""
    for name, call in calls.items():
        with locked_database(path, conn), pytest.raises(AaestroError) as caught:
            call(store)
        err = caught.value
        assert (err.code, err.retryable) == (ErrorCode.STOR_003, True), name
        assert isinstance(err.__cause__, sqlite3.OperationalError), name
        assert "locked" in str(err.__cause__), name


def check_broken_is_permanent(store: Any, calls: Mapping[str, Callable[[Any], Any]]) -> None:
    """모든 호출이 STOR_003 · retryable=False · 원인 sqlite3.Error 로 실패한다."""
    for name, call in calls.items():
        with pytest.raises(AaestroError) as caught:
            call(store)
        err = caught.value
        assert (err.code, err.retryable) == (ErrorCode.STOR_003, False), name
        assert isinstance(err.__cause__, sqlite3.Error), name
