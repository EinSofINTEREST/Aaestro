"""Signed-up web UI accounts and their invite codes (#1104).

초대 코드로 가입한 웹 UI 계정 (역할 ``user``) 과 초대 코드를 sqlite 파일에 둔다. 운영자 계정은
여기가 아니라 계정 파일 (`orchestrator.login_users_file`) 에 있다.

초대 코드는 일회용이고 만료가 있으며 해시 (sha256) 만 저장한다 — 코드는 128비트를 넘는 난수라
느린 해시가 필요 없다. 비밀번호 해시 · 코드 · 값은 로그 · 에러에 싣지 않는다.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import math
import secrets
import sqlite3
import threading
import time
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any

import structlog

from aaestro.config import UserLimits
from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode, raise_detached
from aaestro.core.sqlite import sqlite_transient
from aaestro.orchestrator.owners import OPERATOR

DEFAULT_INVITE_TTL_S = 7 * 24 * 3600
MAX_INVITE_TTL_S = 30 * 24 * 3600
INVITE_CODE_BYTES = 32
"""초대 코드의 난수 바이트 — 256비트."""
ACTIVE = "active"
INACTIVE = "inactive"
INVITE_ID_BYTES = 8
"""초대 id 의 난수 바이트 — 16 hex. 관리 라우트가 코드 대신 이 id 로 가리킨다 (#1105)."""

_SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
    name TEXT PRIMARY KEY,
    password_hash TEXT NOT NULL,
    status TEXT NOT NULL,
    session_epoch INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS invites (
    code_hash TEXT PRIMARY KEY,
    id TEXT NOT NULL UNIQUE,
    revoked_at REAL,
    expires_at REAL NOT NULL,
    used_at REAL,
    used_by TEXT,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS owners (
    kind TEXT NOT NULL,
    key TEXT NOT NULL,
    owner TEXT NOT NULL,
    created_at REAL NOT NULL,
    PRIMARY KEY (kind, key)
);
CREATE TABLE IF NOT EXISTS group_members (
    group_key TEXT NOT NULL,
    account TEXT NOT NULL,
    role TEXT NOT NULL,
    created_at REAL NOT NULL,
    PRIMARY KEY (group_key, account)
);
CREATE TABLE IF NOT EXISTS external_approvals (
    agent TEXT PRIMARY KEY,
    fingerprint TEXT NOT NULL,
    targets TEXT NOT NULL,
    decided_by TEXT NOT NULL,
    decided_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS account_limits (
    name TEXT PRIMARY KEY,
    limits TEXT NOT NULL,
    operator_key INTEGER NOT NULL,
    updated_at REAL NOT NULL
);
"""
OWNER_KINDS = frozenset({"agent", "graph"})
"""소유자를 기록하는 선언 종류 (#1107) — run · 배포는 그래프의 주인을 따른다."""
GROUP_ROLES = frozenset({"owner", "member"})
"""그룹 멤버의 역할 (#1108) — 표를 채우는 HTTP 경로는 #1159 의 몫이다."""

_ACCOUNT_ROW = "account row"
_INVITE_ROW = "invite row"
_LIMITS_ROW = "account limits"

log = structlog.get_logger(__name__)


class SignupOutcome(StrEnum):
    CREATED = "created"
    INVALID_CODE = "invalid_code"
    """모르는 · 이미 쓴 · 만료된 · 폐기된 코드 — 넷을 가르지 않는다."""
    NAME_TAKEN = "name_taken"
    LIMIT = "limit"


class InviteState(StrEnum):
    UNUSED = "unused"
    USED = "used"
    EXPIRED = "expired"
    REVOKED = "revoked"


@dataclass(frozen=True)
class IssuedInvite:
    """A freshly issued invite — the only place its plain code ever appears."""

    id: str
    code: str
    expires_at: float


def _decode_text(raw: bytes) -> str | bytes:
    """깨진 UTF-8 은 bytes 로 넘긴다 — sqlite 가 올리면 메시지에 행의 값이 실린다."""
    try:
        return raw.decode()
    except UnicodeDecodeError:
        return raw


def _code_hash(code: str) -> str:
    return hashlib.sha256(code.encode("utf-8", "surrogatepass")).hexdigest()


@dataclass
class SqliteAccountStore:
    """One file — signed-up accounts and invite codes survive a restart.

    가입 계정과 초대 코드. 연결 하나를 잠금으로 직렬화한다 (`access/store.py` 와 같은 모양).
    """

    path: str | Path
    clock: Callable[[], float] = time.time
    default_limits: UserLimits = field(default_factory=UserLimits)
    """설정 ``orchestrator.user_limits`` — 계정별 조정이 없는 키의 값 (#1109)."""
    _conn: sqlite3.Connection | None = field(default=None, init=False, repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)

    def issue_invite(self, *, ttl_s: float = DEFAULT_INVITE_TTL_S) -> IssuedInvite:
        """Issue a one-use invite code and return it in plain text — only its hash is stored."""
        if not 0 < ttl_s <= MAX_INVITE_TTL_S:
            raise ValueError("invite ttl must be positive and at most 30 days")
        code = secrets.token_urlsafe(INVITE_CODE_BYTES)
        invite_id = secrets.token_hex(INVITE_ID_BYTES)
        with self._transaction() as conn:
            now = self.clock()  # 잠금을 기다린 뒤의 시각 — 만료는 기록 시각부터 센다
            conn.execute(
                "INSERT INTO invites (code_hash, id, expires_at, created_at) VALUES (?,?,?,?)",
                (_code_hash(code), invite_id, now + ttl_s, now),
            )
        return IssuedInvite(invite_id, code, now + ttl_s)

    def list_invites(self) -> list[dict[str, Any]]:
        """Every invite with its state — never the code or its hash."""
        with self._reading() as conn:
            now = self.clock()
            rows = conn.execute(
                "SELECT id, created_at, expires_at, used_by, used_at, revoked_at "
                "FROM invites ORDER BY created_at"
            ).fetchall()
        return [self._invite_view(row, now) for row in rows]

    def _invite_view(self, row: tuple[Any, ...], now: float) -> dict[str, Any]:
        invite_id, created_at, expires_at, used_by, used_at, revoked_at = row
        state = self._invite_state(expires_at, used_at, revoked_at, now)
        return {
            "id": self._column(invite_id, str, _INVITE_ROW),
            "created_at": self._timestamp(created_at),
            "expires_at": expires_at,
            "state": str(state),
            "used_by": None if used_by is None else self._column(used_by, str, _INVITE_ROW),
            "used_at": used_at,
        }

    def _invite_state(
        self, expires_at: object, used_at: object, revoked_at: object, now: float
    ) -> InviteState:
        return _state(
            self._timestamp(expires_at),
            None if used_at is None else self._timestamp(used_at),
            None if revoked_at is None else self._timestamp(revoked_at),
            now,
        )

    def _timestamp(self, value: object) -> float:
        """초대 행의 시각 — 유한한 실수만. ``inf`` 는 영원히 만료되지 않는다."""
        seconds = _finite(value)
        if seconds is None:
            raise self._undecodable(_INVITE_ROW)
        return seconds

    def revoke_invite(self, invite_id: str) -> InviteState | None:
        """Mark an unused invite revoked; return its state before, or None when unknown.

        쓴 코드는 폐기하지 않는다 (``USED`` 를 돌려준다). 폐기 · 만료된 코드는 그대로 둔다 (멱등).
        """
        with self._transaction() as conn:
            now = self.clock()
            row = conn.execute(
                "SELECT expires_at, used_at, revoked_at FROM invites WHERE id = ?", (invite_id,)
            ).fetchone()
            if row is None:
                return None
            expires_at, used_at, revoked_at = row
            state = self._invite_state(expires_at, used_at, revoked_at, now)
            if state is InviteState.UNUSED:
                conn.execute("UPDATE invites SET revoked_at = ? WHERE id = ?", (now, invite_id))
        return state

    def list_accounts(self) -> list[dict[str, Any]]:
        """Every signed-up account — never the password hash.

        읽을 수 없는 열은 None 이고 그 행만 ``damaged`` 다 — 한 행이 목록을 막지 않는다 (#1259).
        """
        with self._reading() as conn:
            rows = conn.execute(
                "SELECT name, status, created_at FROM accounts ORDER BY created_at"
            ).fetchall()
        return [_account_view(*row) for row in rows]

    def exists(self, name: str) -> bool:
        """Whether an account of this name is stored — reads no other column."""
        with self._reading() as conn:
            row = conn.execute("SELECT 1 FROM accounts WHERE name = ?", (name,)).fetchone()
        return row is not None

    def set_status(self, name: str, status: str) -> int | None:
        """Set an account active or inactive; the session generation after it, None when missing.

        비활성화는 세션 세대 (``session_epoch``) 를 올린다 — 어느 프로세스든 그 전에 발급한 세션은
        다시 활성화해도 세대가 달라 통하지 않는다.
        """
        if status not in (ACTIVE, INACTIVE):
            raise ValueError("unknown account status")
        bump = 1 if status == INACTIVE else 0
        with self._transaction() as conn:
            row = conn.execute(
                "SELECT session_epoch FROM accounts WHERE name = ?", (name,)
            ).fetchone()
            if row is None:
                return None
            # 갱신 전에 본다 — SQLite 의 덧셈은 글 · blob 세대를 정수로 바꿔 손상이 가려진다
            epoch = self._column(row[0], int)
            conn.execute(
                "UPDATE accounts SET status = ?, session_epoch = session_epoch + ? WHERE name = ?",
                (status, bump, name),
            )
        return epoch + bump

    def session_epoch(self, name: str) -> int | None:
        """The session generation of an active account, or None when inactive or missing."""
        with self._reading() as conn:
            row = conn.execute(
                "SELECT status, session_epoch FROM accounts WHERE name = ?", (name,)
            ).fetchone()
        return self._column(row[1], int) if self._is_active(row) else None

    def credentials(self, name: str) -> tuple[str, int] | None:
        """The stored hash and session generation of an active account, or None."""
        with self._reading() as conn:
            row = conn.execute(
                "SELECT status, password_hash, session_epoch FROM accounts WHERE name = ?", (name,)
            ).fetchone()
        if not self._is_active(row):
            return None
        return self._column(row[1], str), self._column(row[2], int)

    def _is_active(self, row: tuple[Any, ...] | None) -> bool:
        """첫 열이 status — 둘 밖의 값은 비활성이 아니라 손상이다 (SQL 로 거르면 신호가 없다)."""
        if row is None or row[0] == INACTIVE:
            return False
        if row[0] != ACTIVE:
            raise self._undecodable()
        return True

    def _column[T](self, value: object, kind: type[T], row: str = _ACCOUNT_ROW) -> T:
        """저장된 값 — 타입이 다르면 저장소 읽기 실패다. 변환하지 않는다."""
        if not isinstance(value, kind):
            raise self._undecodable(row)
        return value

    def _undecodable(self, row: str = _ACCOUNT_ROW) -> AaestroError:
        # 행의 값은 싣지 않는다. kind 는 행 하나의 손상을 저장소 전체 장애와 가른다 — 재부착이 본다
        return AaestroError(
            category=ErrorCategory.STORAGE,
            code=ErrorCode.STOR_003,
            message=f"{row} could not be decoded",
            details={"path": str(self.path), "kind": "row"},
        )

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
                "SELECT expires_at FROM invites "
                "WHERE code_hash = ? AND used_at IS NULL AND revoked_at IS NULL",
                (digest,),
            ).fetchone()
            if invite is None or self._timestamp(invite[0]) <= now:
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

    def record_owner(self, kind: str, key: str, owner: str) -> None:
        """Record who created a declaration key; the first record wins (#1107).

        같은 키의 두 번째 기록은 주인을 바꾸지 않는다. 선언을 지워도 행은 남는다.
        """
        _check_owner_kind(kind)
        with self._transaction() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO owners (kind, key, owner, created_at) VALUES (?,?,?,?)",
                (kind, key, owner, self.clock()),
            )

    def owner(self, kind: str, key: str) -> str:
        """The owner of a declaration key — the operator when nothing was recorded.

        행이 없는 키 (기록 전에 만든 선언 · 계정 저장소 없이 만든 선언) 는 운영자 것이다.
        """
        recorded = self.recorded_owner(kind, key)
        return OPERATOR if recorded is None else recorded

    def recorded_owner(self, kind: str, key: str) -> str | None:
        """The recorded owner of a declaration key, or None when there is no row (#1107).

        지운 키의 되살리기는 행이 있을 때만 열리므로 "행 없음" 을 운영자와 가른다.
        """
        _check_owner_kind(kind)
        with self._reading() as conn:
            row = conn.execute(
                "SELECT owner FROM owners WHERE kind = ? AND key = ?", (kind, key)
            ).fetchone()
        return None if row is None else self._column(row[0], str)

    def owned_keys(self, kind: str, owner: str) -> frozenset[str]:
        """Keys of one kind recorded as ``owner``'s (#1108) — rows only, so never operator keys."""
        _check_owner_kind(kind)
        with self._reading() as conn:
            rows = conn.execute(
                "SELECT key FROM owners WHERE kind = ? AND owner = ?", (kind, owner)
            ).fetchall()
        return frozenset(self._column(row[0], str) for row in rows)

    def add_group_member(self, group: str, account: str, role: str = "member") -> None:
        """Make ``account`` a member of ``group`` (#1108); an existing row keeps its role."""
        if role not in GROUP_ROLES:
            raise ValueError("unknown group role")
        with self._transaction() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO group_members (group_key, account, role, created_at)"
                " VALUES (?,?,?,?)",
                (group, account, role, self.clock()),
            )

    def is_group_member(self, group: str, account: str) -> bool:
        """Whether ``account`` has a row in ``group`` (#1108)."""
        with self._reading() as conn:
            row = conn.execute(
                "SELECT 1 FROM group_members WHERE group_key = ? AND account = ?",
                (group, account),
            ).fetchone()
        return row is not None

    def member_groups(self, account: str) -> frozenset[str]:
        """Groups ``account`` belongs to (#1108)."""
        with self._reading() as conn:
            rows = conn.execute(
                "SELECT group_key FROM group_members WHERE account = ?", (account,)
            ).fetchall()
        return frozenset(self._column(row[0], str) for row in rows)

    def approve_external(
        self,
        agent: str,
        fingerprint: str,
        targets: Sequence[Mapping[str, str | None]],
        decided_by: str,
    ) -> None:
        """Record the operator's approval of an agent's outside reach (#1108) — 최신 하나만."""
        with self._transaction() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO external_approvals"
                " (agent, fingerprint, targets, decided_by, decided_at) VALUES (?,?,?,?,?)",
                (agent, fingerprint, json.dumps(targets), decided_by, self.clock()),
            )

    def revoke_external(self, agent: str) -> bool:
        """Drop an agent's approval (#1108); whether a row was there."""
        with self._transaction() as conn:
            gone = conn.execute("DELETE FROM external_approvals WHERE agent = ?", (agent,)).rowcount
        return gone > 0

    def external_approval(self, agent: str) -> str | None:
        """The approved fingerprint of an agent's outside reach, or None (#1108)."""
        with self._reading() as conn:
            row = conn.execute(
                "SELECT fingerprint FROM external_approvals WHERE agent = ?", (agent,)
            ).fetchone()
        return None if row is None else self._column(row[0], str)

    def set_limits(self, name: str, overrides: dict[str, Any], *, operator_key: bool) -> bool:
        """Replace one account's limit overrides and operator-key grant (#1109).

        ``overrides`` 는 기본값을 덮는 키만 (검증은 호출자 몫). 계정이 없으면 False — 계정 파일의
        운영자 이름도 저장소에 없으므로 False 다.
        """
        with self._transaction() as conn:
            if conn.execute("SELECT 1 FROM accounts WHERE name = ?", (name,)).fetchone() is None:
                return False
            conn.execute(
                "INSERT OR REPLACE INTO account_limits (name, limits, operator_key, updated_at)"
                " VALUES (?,?,?,?)",
                (name, json.dumps(overrides), int(operator_key), self.clock()),
            )
        return True

    def limit_overrides(self, name: str) -> tuple[dict[str, Any], bool]:
        """One account's limit overrides and operator-key grant — ``({}, False)`` without a row."""
        row = self._limits_row(name)
        if row is None:
            return {}, False
        overrides = self._overrides(row[0])
        operator_key = self._column(row[1], int, _LIMITS_ROW)
        if operator_key not in (0, 1):  # bool() 은 손상된 값을 허용으로 읽는다
            raise self._undecodable(_LIMITS_ROW)
        return overrides, operator_key == 1

    def user_limits(self, name: str) -> UserLimits:
        """The effective limits of one account — its overrides over ``default_limits`` (#1109)."""
        row = self._limits_row(name)
        # operator_key 는 보지 않는다 — 재부착이 기동 때 읽어, 무관한 열의 손상이 기동을 막는다
        return self.effective_limits({} if row is None else self._overrides(row[0]))

    def effective_limits(self, overrides: dict[str, Any]) -> UserLimits:
        """Apply limit overrides over ``default_limits`` — no store read.

        한 번 읽은 조정 값에서 실제 상한을 낸다 — 두 번 읽으면 그 사이의 PUT 이 섞인다.
        """
        try:
            return UserLimits.model_validate(
                {**self.default_limits.model_dump(), **overrides}, strict=True
            )
        except ValueError:
            raise_detached(self._undecodable(_LIMITS_ROW))

    def _limits_row(self, name: str) -> tuple[Any, Any] | None:
        with self._reading() as conn:
            row: tuple[Any, Any] | None = conn.execute(
                "SELECT limits, operator_key FROM account_limits WHERE name = ?", (name,)
            ).fetchone()
        return row

    def _overrides(self, raw: object) -> dict[str, Any]:
        try:
            overrides = json.loads(self._column(raw, str, _LIMITS_ROW))
        except (ValueError, RecursionError):  # 깊은 중첩은 RecursionError 다
            raise_detached(self._undecodable(_LIMITS_ROW))
        return self._column(overrides, dict, _LIMITS_ROW)

    def operator_key_allowed(self, name: str) -> bool:
        """Whether one account may deploy agents that use operator keys (#1109) — 기본 False."""
        return self.limit_overrides(name)[1]

    def _connect(self) -> sqlite3.Connection:
        if self._conn is None:
            conn: sqlite3.Connection | None = None
            try:
                conn = sqlite3.connect(
                    str(self.path), isolation_level=None, check_same_thread=False
                )
                conn.text_factory = _decode_text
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


def _finite(value: object) -> float | None:
    return value if isinstance(value, float) and math.isfinite(value) else None


def _account_view(name: object, status: object, created_at: object) -> dict[str, Any]:
    view = {
        "name": name if isinstance(name, str) else None,
        "status": status if status in (ACTIVE, INACTIVE) else None,
        "created_at": _finite(created_at),
    }
    return {**view, "damaged": None in view.values()}


def _check_owner_kind(kind: str) -> None:
    if kind not in OWNER_KINDS:
        raise ValueError("unknown owner kind")


def _state(
    expires_at: float, used_at: float | None, revoked_at: float | None, now: float
) -> InviteState:
    if revoked_at is not None:
        return InviteState.REVOKED
    if used_at is not None:
        return InviteState.USED
    return InviteState.EXPIRED if expires_at <= now else InviteState.UNUSED


__all__ = [
    "ACTIVE",
    "DEFAULT_INVITE_TTL_S",
    "GROUP_ROLES",
    "INACTIVE",
    "InviteState",
    "IssuedInvite",
    "MAX_INVITE_TTL_S",
    "SignupOutcome",
    "SqliteAccountStore",
]
