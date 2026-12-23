"""Signed-up web UI accounts and their invite codes (#1104).

초대 코드로 가입한 웹 UI 계정 (역할 ``user``) 과 초대 코드를 sqlite 파일에 둔다. 운영자 계정은
여기가 아니라 계정 파일 (`orchestrator.login_users_file`) 에 있다.

초대 코드는 일회용이고 만료가 있으며 해시 (sha256) 만 저장한다 — 코드는 128비트를 넘는 난수라
느린 해시가 필요 없다. 비밀번호 해시 · 코드 · 값은 로그 · 에러에 싣지 않는다.
"""

from __future__ import annotations

import contextlib
import hashlib
import secrets
import sqlite3
import threading
import time
from collections.abc import Callable, Collection, Iterator
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path

import structlog

from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.core.sqlite import sqlite_transient

DEFAULT_INVITE_TTL_S = 7 * 24 * 3600
MAX_INVITE_TTL_S = 30 * 24 * 3600
INVITE_CODE_BYTES = 32
"""초대 코드의 난수 바이트 — 256비트."""
ACTIVE = "active"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
    name TEXT PRIMARY KEY,
    password_hash TEXT NOT NULL,
    status TEXT NOT NULL,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS invites (
    code_hash TEXT PRIMARY KEY,
    expires_at REAL NOT NULL,
    used_at REAL,
    used_by TEXT,
    created_at REAL NOT NULL
);
"""

log = structlog.get_logger(__name__)


class SignupOutcome(StrEnum):
    CREATED = "created"
    INVALID_CODE = "invalid_code"
    """모르는 · 이미 쓴 · 만료된 코드 — 셋을 가르지 않는다."""
    NAME_TAKEN = "name_taken"
    LIMIT = "limit"


def _code_hash(code: str) -> str:
    return hashlib.sha256(code.encode("utf-8", "surrogatepass")).hexdigest()


@dataclass
class SqliteAccountStore:
    """One file — signed-up accounts and invite codes survive a restart.

    가입 계정과 초대 코드. 연결 하나를 잠금으로 직렬화한다 (`access/store.py` 와 같은 모양).
    """

    path: str | Path
    clock: Callable[[], float] = time.time
    _conn: sqlite3.Connection | None = field(default=None, init=False, repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)

    def issue_invite(self, *, ttl_s: float = DEFAULT_INVITE_TTL_S) -> str:
        """Issue a one-use invite code and return it in plain text — only its hash is stored."""
        if not 0 < ttl_s <= MAX_INVITE_TTL_S:
            raise ValueError("invite ttl must be positive and at most 30 days")
        code = secrets.token_urlsafe(INVITE_CODE_BYTES)
        with self._transaction() as conn:
            now = self.clock()  # 잠금을 기다린 뒤의 시각 — 만료는 기록 시각부터 센다
            conn.execute(
                "INSERT INTO invites (code_hash, expires_at, created_at) VALUES (?,?,?)",
                (_code_hash(code), now + ttl_s, now),
            )
        return code

    def password_hash(self, name: str) -> str | None:
        """The stored hash of an active account, or None."""
        with self._reading() as conn:
            row = conn.execute(
                "SELECT password_hash FROM accounts WHERE name = ? AND status = ?", (name, ACTIVE)
            ).fetchone()
        return None if row is None else str(row[0])

    def count(self) -> int:
        with self._reading() as conn:
            return int(conn.execute("SELECT COUNT(*) FROM accounts").fetchone()[0])

    def create(
        self,
        name: str,
        password_hash: str,
        code: str,
        *,
        max_accounts: int,
        reserved: Collection[str] = (),
    ) -> SignupOutcome:
        """Create an account and spend the invite in one transaction.

        코드를 먼저 본다 — 유효한 코드가 없으면 이름의 존재 (``reserved`` 의 운영자 이름 포함) 를
        알려 주지 않는다. 이름이 겹치거나 상한이면 코드를 쓰지 않는다. ``BEGIN IMMEDIATE`` 라 같은
        코드의 동시 가입은 하나만 이긴다.
        """
        digest = _code_hash(code)
        with self._transaction() as conn:
            # 잠금 · BEGIN IMMEDIATE 를 기다리는 동안 만료된 코드가 통과하지 않게 안에서 읽는다
            now = self.clock()
            invite = conn.execute(
                "SELECT expires_at FROM invites WHERE code_hash = ? AND used_at IS NULL", (digest,)
            ).fetchone()
            if invite is None or invite[0] <= now:
                return SignupOutcome.INVALID_CODE
            taken = conn.execute("SELECT 1 FROM accounts WHERE name = ?", (name,)).fetchone()
            if taken is not None or name in reserved:
                return SignupOutcome.NAME_TAKEN
            if conn.execute("SELECT COUNT(*) FROM accounts").fetchone()[0] >= max_accounts:
                return SignupOutcome.LIMIT
            conn.execute(
                "INSERT INTO accounts (name, password_hash, status, created_at) VALUES (?,?,?,?)",
                (name, password_hash, ACTIVE, now),
            )
            conn.execute(
                "UPDATE invites SET used_at = ?, used_by = ? "
                "WHERE code_hash = ? AND used_at IS NULL",
                (now, name, digest),
            )
        return SignupOutcome.CREATED

    def _connect(self) -> sqlite3.Connection:
        if self._conn is None:
            conn: sqlite3.Connection | None = None
            try:
                conn = sqlite3.connect(
                    str(self.path), isolation_level=None, check_same_thread=False
                )
                conn.executescript(_SCHEMA)
            except sqlite3.Error as err:
                # 반쯤 초기화된 연결을 남기면 재시도가 스키마 없는 연결을 받는다
                if conn is not None:
                    with contextlib.suppress(sqlite3.Error):
                        conn.close()
                raise self._error("account store could not be opened", err) from err
            self._conn = conn
        return self._conn

    @contextlib.contextmanager
    def _reading(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            conn = self._connect()
            try:
                yield conn
            except sqlite3.Error as err:
                raise self._error("account store read failed", err) from err

    @contextlib.contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        """한 번에 커밋하거나 아무것도 남기지 않는다 — 연결은 autocommit 이라 직접 연다."""
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                yield conn
                conn.execute("COMMIT")
            except sqlite3.Error as err:
                self._abandon(conn)
                raise self._error("account store write failed", err) from err
            except BaseException:
                self._abandon(conn)
                raise

    def _abandon(self, conn: sqlite3.Connection) -> None:
        """열린 트랜잭션을 닫는다 — ROLLBACK 도 실패하면 연결을 버리고 다음 사용이 다시 연다."""
        if not conn.in_transaction:
            return
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error as err:
            log.warning(
                "account store rollback failed; connection reopened on next use",
                error_code=ErrorCode.STOR_003,
                path=str(self.path),
                error=type(err).__name__,
            )
            self._conn = None
            with contextlib.suppress(sqlite3.Error):
                conn.close()

    def _error(self, message: str, err: sqlite3.Error) -> AaestroError:
        return AaestroError(
            category=ErrorCategory.STORAGE,
            code=ErrorCode.STOR_003,
            message=message,
            retryable=sqlite_transient(err),
            details={"path": str(self.path)},
        )


__all__ = [
    "DEFAULT_INVITE_TTL_S",
    "MAX_INVITE_TTL_S",
    "SignupOutcome",
    "SqliteAccountStore",
]
