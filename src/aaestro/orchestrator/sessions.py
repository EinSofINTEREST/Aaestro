"""Conversation sessions and their turns (#1163).

대화 세션과 턴을 담는 저장소. 세션 하나는 한 대상 (에이전트 · 그래프) 과의 대화이고, 턴은 그 안의
메시지다. 세션마다 동시에 도는 run 은 하나 (``active_run``) 이고, 그동안 온 메시지는
``queued`` 턴으로 기다린다 — 큐를 움직이는 쪽은 이 모듈이 아니다 (#1164).

같은 파일을 여러 프로세스가 함께 쓴다 (01 Horizontal Scaling) — 조건부 갱신은 프로세스 잠금이 아니라
SQL ``WHERE`` 와 ``BEGIN IMMEDIATE`` 가 지킨다. 시각은 epoch 초 (float) 다. 본문 (``text`` ·
``summary``) 은 신뢰하지 않는 입력이라 에러 · 로그에 싣지 않는다.
"""

from __future__ import annotations

import contextlib
import copy
import dataclasses
import json
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType
from typing import Any, Literal, Protocol

from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.core.identifiers import identifier_problem
from aaestro.core.sqlite import sqlite_transient


class SessionStatus(StrEnum):
    OPEN = "open"
    CLOSED = "closed"
    COMPACTED = "compacted"
    COMPACTION_FAILED = "compaction_failed"


class SessionCreator(StrEnum):
    OPERATOR = "operator"
    CHANNEL = "channel"
    USER = "user"


class TurnRole(StrEnum):
    USER = "user"
    ASSISTANT = "assistant"
    STEER = "steer"
    SUMMARY = "summary"


class TurnState(StrEnum):
    QUEUED = "queued"
    SUBMITTED = "submitted"
    DELIVERING = "delivering"
    """전달 중인 steer — 접수 · 실패가 확정되기 전이라 이력에 싣지 않는다 (#1197)."""
    STEERED = "steered"
    IGNORED = "ignored"
    DONE = "done"


class IgnoreCause(StrEnum):
    """Why a turn ended ``ignored`` — 소비자 (채널) 가 실패와 의도된 무시를 가른다."""

    FOLLOWUP = "followup"
    """의도된 무시 — run 이 도는 동안의 ``followup: ignore`` · 보내지 못한 steer."""
    SUBMISSION = "submission"
    """run 이 되지 못한 제출 — 영구 제출 실패 · 세션이 닫혀 접힌 큐."""


_SUMMARY_STATUSES = frozenset({SessionStatus.COMPACTED, SessionStatus.COMPACTION_FAILED})


@dataclass(frozen=True)
class SessionRecord:
    """One conversation — ``active_run`` 빈 문자열은 도는 run 이 없다는 뜻이다."""

    session_id: str
    owner: str
    created_by: SessionCreator
    target: Mapping[str, Any]
    created_at: float
    last_activity: float
    status: SessionStatus = SessionStatus.OPEN
    active_run: str = ""
    active_since: float | None = None
    carried_from: str = ""
    """이 세션이 이어받은 옛 세션 — ``close_and_carry`` 만 채운다. 빈 값은 없음."""
    summary: str = ""
    closed_at: float | None = None

    def __post_init__(self) -> None:
        # 읽어 간 기록의 target 을 바꿔 저장소의 사본이 바뀌지 않게
        object.__setattr__(self, "target", MappingProxyType(dict(self.target)))


@dataclass(frozen=True)
class SessionTurn:
    """One message in a session — ``seq`` 는 세션 안에서 1부터 단조 증가한다."""

    session_id: str
    seq: int
    role: TurnRole
    text: str
    state: TurnState
    at: float
    run_id: str = ""
    message_id: str | None = None
    """멱등 키 — 같은 세션의 같은 id 는 한 번만 저장된다. None 이면 키 없음."""
    ignored_by: IgnoreCause | None = None
    """ignored 턴의 사유 — ignored 가 아니거나 사유를 기록하기 전의 옛 행이면 None."""


class SessionStore(Protocol):
    """Where sessions live — 조건이 붙은 연산은 확인과 쓰기가 한 연산이다."""

    def create(self, record: SessionRecord) -> bool: ...
    def get(self, session_id: str) -> SessionRecord | None: ...
    def list(
        self, *, owner: str | None = None, status: SessionStatus | None = None
    ) -> Sequence[SessionRecord]: ...
    def append_turn(
        self,
        session_id: str,
        role: TurnRole,
        text: str,
        *,
        message_id: str | None = None,
        run_id: str = "",
        state: TurnState = TurnState.DONE,
        require_open: bool = False,
        ignored_by: IgnoreCause | None = None,
    ) -> tuple[SessionTurn, bool] | Literal[False] | None: ...
    def turns(self, session_id: str, *, after_seq: int = 0) -> Sequence[SessionTurn]: ...
    def queued_turns(self, session_id: str) -> Sequence[SessionTurn]: ...
    def set_turn_state(
        self,
        session_id: str,
        seq: int,
        state: TurnState,
        *,
        run_id: str | None = None,
        expect: TurnState | None = None,
        ignored_by: IgnoreCause | None = None,
    ) -> bool: ...
    def sessions_with_queued(self) -> Sequence[str]: ...
    def turns_in_state(self, state: TurnState) -> Sequence[SessionTurn]: ...
    def claim_active(self, session_id: str, run_id: str, *, now: float) -> bool: ...
    def release_active(self, session_id: str, run_id: str) -> bool: ...
    def close_session(self, session_id: str, *, now: float) -> bool: ...
    def close_and_carry(
        self,
        session_id: str,
        new_record: SessionRecord,
        *,
        now: float,
        expect_activity: float | None = None,
    ) -> bool: ...
    def set_summary(
        self, session_id: str, summary: str, status: SessionStatus, *, expect: SessionStatus
    ) -> bool: ...


def _check_id(value: object, name: str) -> None:
    """식별자 규칙 (03 A2A Client Rules 8) — 위반은 값 없이 ValueError (경계가 VAL_002 로)."""
    problem = identifier_problem(value)
    if problem is not None:
        raise ValueError(f"{name} is not a valid identifier: {problem}")


def _detached(record: SessionRecord) -> SessionRecord:
    """target 을 깊게 복사한 사본 — 메모리 저장소의 보관본과 호출자 사본이 중첩 값을 나누지 않게."""
    return dataclasses.replace(record, target=copy.deepcopy(dict(record.target)))


def _check_record(record: SessionRecord) -> None:
    _check_id(record.session_id, "session_id")
    if record.active_run:
        _check_id(record.active_run, "active_run")
    if record.carried_from:
        _check_id(record.carried_from, "carried_from")
    try:
        json.dumps(dict(record.target))
    except (TypeError, ValueError):
        # sqlite 는 JSON 으로 저장한다 — 메모리 저장소도 같은 값만 받게. 원인은 값이 실려 끊는다
        raise ValueError("target is not JSON serializable") from None


def _check_cause(state: TurnState, ignored_by: IgnoreCause | None) -> IgnoreCause | None:
    """ignored 는 사유와 함께만, 사유는 ignored 와만 — 어기면 값 없이 ValueError."""
    if (TurnState(state) == TurnState.IGNORED) != (ignored_by is not None):
        raise ValueError("ignored_by must be given exactly when the state is ignored")
    return None if ignored_by is None else IgnoreCause(ignored_by)


def _check_turn_ids(session_id: str, run_id: str, message_id: str | None) -> None:
    _check_id(session_id, "session_id")
    if run_id:
        _check_id(run_id, "run_id")
    if message_id is not None:
        _check_id(message_id, "message_id")


@dataclass
class InMemorySessionStore:
    """A session store for a single process — 테스트와 dev 용."""

    clock: Callable[[], float] = time.time
    _sessions: dict[str, SessionRecord] = field(default_factory=dict, init=False)
    _turns: dict[str, list[SessionTurn]] = field(default_factory=dict, init=False)
    _lock: threading.RLock = field(default_factory=threading.RLock, init=False, repr=False)
    """두 표를 지킨다 — 확인과 쓰기가 한 연산이려면 잠가야 한다 (worker 스레드에서 불린다)."""

    def create(self, record: SessionRecord) -> bool:
        """없을 때만 세션을 만든다."""
        _check_record(record)
        with self._lock:
            if record.session_id in self._sessions:
                return False
            self._sessions[record.session_id] = _detached(record)
            self._turns[record.session_id] = []
            return True

    def get(self, session_id: str) -> SessionRecord | None:
        with self._lock:
            found = self._sessions.get(session_id)
            return None if found is None else _detached(found)

    def list(
        self, *, owner: str | None = None, status: SessionStatus | None = None
    ) -> Sequence[SessionRecord]:
        with self._lock:
            found = [
                s
                for s in self._sessions.values()
                if (owner is None or s.owner == owner) and (status is None or s.status == status)
            ]
        return sorted(map(_detached, found), key=lambda s: (s.created_at, s.session_id))

    def append_turn(
        self,
        session_id: str,
        role: TurnRole,
        text: str,
        *,
        message_id: str | None = None,
        run_id: str = "",
        state: TurnState = TurnState.DONE,
        require_open: bool = False,
        ignored_by: IgnoreCause | None = None,
    ) -> tuple[SessionTurn, bool] | Literal[False] | None:
        """턴을 덧붙인다 — ``(턴, 새로 썼는가)``, 세션이 없으면 None.

        ``require_open`` 이면 열린 세션에만 덧붙이고, 아니면 False — 확인과 추가가 한 연산이다.
        """
        _check_turn_ids(session_id, run_id, message_id)
        cause = _check_cause(state, ignored_by)
        with self._lock:
            session = self._sessions.get(session_id)
            if session is None:
                return None
            turns = self._turns[session_id]
            if message_id is not None:
                for turn in turns:
                    if turn.message_id == message_id:
                        return turn, False
            if require_open and session.status != SessionStatus.OPEN:
                return False
            now = self.clock()
            turn = SessionTurn(
                session_id=session_id,
                seq=len(turns) + 1,
                role=TurnRole(role),
                text=text,
                state=TurnState(state),
                at=now,
                run_id=run_id,
                message_id=message_id,
                ignored_by=cause,
            )
            turns.append(turn)
            self._sessions[session_id] = dataclasses.replace(session, last_activity=now)
            return turn, True

    def turns(self, session_id: str, *, after_seq: int = 0) -> Sequence[SessionTurn]:
        with self._lock:
            return [t for t in self._turns.get(session_id, []) if t.seq > after_seq]

    def queued_turns(self, session_id: str) -> Sequence[SessionTurn]:
        with self._lock:
            return [t for t in self._turns.get(session_id, []) if t.state == TurnState.QUEUED]

    def set_turn_state(
        self,
        session_id: str,
        seq: int,
        state: TurnState,
        *,
        run_id: str | None = None,
        expect: TurnState | None = None,
        ignored_by: IgnoreCause | None = None,
    ) -> bool:
        """턴 상태를 바꾼다 — ``expect`` 면 그 상태일 때만. ``run_id`` 가 있으면 함께 쓴다."""
        if run_id:
            _check_id(run_id, "run_id")
        cause = _check_cause(state, ignored_by)
        with self._lock:
            turns = self._turns.get(session_id, [])
            if not 0 < seq <= len(turns):
                return False
            turn = turns[seq - 1]
            if expect is not None and turn.state != expect:
                return False
            turns[seq - 1] = dataclasses.replace(
                turn,
                state=TurnState(state),
                run_id=turn.run_id if run_id is None else run_id,
                ignored_by=cause,
            )
            return True

    def sessions_with_queued(self) -> Sequence[str]:
        with self._lock:
            return sorted(
                sid
                for sid, turns in self._turns.items()
                if any(t.state == TurnState.QUEUED for t in turns)
            )

    def turns_in_state(self, state: TurnState) -> Sequence[SessionTurn]:
        """모든 세션에서 ``state`` 인 턴 — 세션 · seq 순."""
        with self._lock:
            return [
                t
                for sid in sorted(self._turns)
                for t in self._turns[sid]
                if t.state == TurnState(state)
            ]

    def claim_active(self, session_id: str, run_id: str, *, now: float) -> bool:
        """열린 세션에 도는 run 이 없을 때만 ``run_id`` 를 잡는다."""
        _check_id(run_id, "run_id")
        with self._lock:
            session = self._sessions.get(session_id)
            if session is None or session.status != SessionStatus.OPEN or session.active_run:
                return False
            self._sessions[session_id] = dataclasses.replace(
                session, active_run=run_id, active_since=now
            )
            return True

    def release_active(self, session_id: str, run_id: str) -> bool:
        """잡은 run 이 ``run_id`` 일 때만 놓는다 — 늦게 끝난 옛 run 이 새 run 을 놓지 않게."""
        with self._lock:
            session = self._sessions.get(session_id)
            if session is None or not run_id or session.active_run != run_id:
                return False
            self._sessions[session_id] = dataclasses.replace(
                session, active_run="", active_since=None
            )
            return True

    def close_session(self, session_id: str, *, now: float) -> bool:
        """열린 세션을 닫고 그 세션의 queued 턴을 ignored 로 — 열려 있지 않거나 없으면 False."""
        with self._lock:
            session = self._sessions.get(session_id)
            if session is None or session.status != SessionStatus.OPEN:
                return False
            self._sessions[session_id] = dataclasses.replace(
                session, status=SessionStatus.CLOSED, closed_at=now
            )
            self._turns[session_id] = [
                dataclasses.replace(t, state=TurnState.IGNORED, ignored_by=IgnoreCause.SUBMISSION)
                if t.state == TurnState.QUEUED
                else t
                for t in self._turns[session_id]
            ]
            return True

    def close_and_carry(
        self,
        session_id: str,
        new_record: SessionRecord,
        *,
        now: float,
        expect_activity: float | None = None,
    ) -> bool:
        """열린 옛 세션을 닫고 이어받는 새 세션을 만든다 — 둘 다 되거나 둘 다 안 된다.

        옛 세션에 도는 run 이나 큐에 선 턴이 있으면 닫지 않는다 — 조용한지 본 뒤 그 사이 다른
        프로세스가 메시지를 넣었으면 그 메시지가 닫힌 세션에 갇히지 않게 (#1165).
        ``expect_activity`` 를 주면 마지막 활동이 그 값일 때만 닫는다 — 판정 뒤 처리돼 끝난
        활동이 있는 세션을 닫지 않게.
        """
        carried = dataclasses.replace(new_record, carried_from=session_id)
        _check_record(carried)
        with self._lock:
            old = self._sessions.get(session_id)
            if (
                old is None
                or old.status != SessionStatus.OPEN
                or old.active_run
                or (expect_activity is not None and old.last_activity != expect_activity)
                or any(t.state == TurnState.QUEUED for t in self._turns[session_id])
                or carried.session_id in self._sessions
            ):
                return False
            self._sessions[session_id] = dataclasses.replace(
                old, status=SessionStatus.CLOSED, closed_at=now
            )
            self._sessions[carried.session_id] = _detached(carried)
            self._turns[carried.session_id] = []
            return True

    def set_summary(
        self, session_id: str, summary: str, status: SessionStatus, *, expect: SessionStatus
    ) -> bool:
        """``expect`` 상태의 세션에 요약과 compacted · compaction_failed 를 남긴다."""
        if status not in _SUMMARY_STATUSES:
            raise ValueError("summary status must be compacted or compaction_failed")
        with self._lock:
            session = self._sessions.get(session_id)
            if session is None or session.status != expect:
                return False
            self._sessions[session_id] = dataclasses.replace(
                session, summary=summary, status=SessionStatus(status)
            )
            return True


_SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    session_id    TEXT PRIMARY KEY,
    owner         TEXT NOT NULL,
    created_by    TEXT NOT NULL,
    target        TEXT NOT NULL,
    status        TEXT NOT NULL,
    active_run    TEXT NOT NULL DEFAULT '',
    active_since  REAL,
    last_activity REAL NOT NULL,
    carried_from  TEXT NOT NULL DEFAULT '',
    summary       TEXT NOT NULL DEFAULT '',
    created_at    REAL NOT NULL,
    closed_at     REAL
);
CREATE TABLE IF NOT EXISTS session_turns (
    session_id TEXT NOT NULL,
    seq        INTEGER NOT NULL,
    role       TEXT NOT NULL,
    text       TEXT NOT NULL,
    run_id     TEXT NOT NULL DEFAULT '',
    message_id TEXT,
    state      TEXT NOT NULL,
    at         REAL NOT NULL,
    ignored_by TEXT,
    PRIMARY KEY (session_id, seq),
    UNIQUE (session_id, message_id)
);
CREATE INDEX IF NOT EXISTS session_turns_queued ON session_turns (state, session_id);
"""
"""``message_id`` 가 NULL 인 턴끼리는 UNIQUE 에 걸리지 않는다 (sqlite 의 NULL 규칙) — 키 없는 턴."""

_SESSION_COLUMNS = (
    "session_id, owner, created_by, target, status, active_run, active_since, "
    "last_activity, carried_from, summary, created_at, closed_at"
)
_TURN_COLUMNS = "session_id, seq, role, text, run_id, message_id, state, at, ignored_by"


def _storage_error(message: str, err: BaseException, **details: str) -> AaestroError:
    """세션 저장소 실패 — sqlite 잠금류만 retryable, 깨진 행 (ValueError · TypeError) 은 영구."""
    # session_id 는 검증 전 호출자 값일 수 있다 — 식별자 규칙을 지난 것만 싣는다
    if identifier_problem(details.get("session_id")) is not None:
        details.pop("session_id", None)
    return AaestroError(
        category=ErrorCategory.STORAGE,
        code=ErrorCode.STOR_003,
        message=message,
        retryable=isinstance(err, sqlite3.Error) and sqlite_transient(err),
        details=details,
    )


@dataclass
class SqliteSessionStore:
    """Sessions in one sqlite file shared by every control plane that opens it.

    연결 하나를 잠금으로 직렬화하고, 여러 문장을 묶는 쓰기는 ``BEGIN IMMEDIATE`` 로 다른
    프로세스와도 직렬화한다. 한 문장으로 끝나는 조건부 갱신은 ``WHERE`` 가 원자성을 쥔다.
    """

    path: str | Path
    clock: Callable[[], float] = time.time
    _conn: sqlite3.Connection = field(init=False, repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)

    def __post_init__(self) -> None:
        conn: sqlite3.Connection | None = None
        try:
            # Control Plane 은 worker 스레드에서 부른다 — 스레드 고정이면 첫 질의가 죽는다
            conn = sqlite3.connect(str(self.path), isolation_level=None, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.executescript(_SCHEMA)
            _add_missing_ignored_by(conn)
        except sqlite3.Error as err:
            if conn is not None:
                with contextlib.suppress(sqlite3.Error):
                    conn.close()
            raise _storage_error(
                "session store could not be opened", err, path=str(self.path)
            ) from err
        self._conn = conn

    @contextlib.contextmanager
    def _reading(self, message: str, **details: str) -> Iterator[sqlite3.Connection]:
        with self._lock:
            try:
                yield self._conn
            except (sqlite3.Error, ValueError, TypeError) as err:
                raise _storage_error(message, err, **details) from err

    @contextlib.contextmanager
    def _transaction(self, message: str, **details: str) -> Iterator[sqlite3.Connection]:
        """한 번에 커밋하거나 아무것도 남기지 않는다 — 연결이 autocommit 이라 직접 연다."""
        with self._lock:
            try:
                self._conn.execute("BEGIN IMMEDIATE")
                try:
                    yield self._conn
                    self._conn.execute("COMMIT")
                except BaseException:
                    if self._conn.in_transaction:
                        with contextlib.suppress(sqlite3.Error):
                            self._conn.execute("ROLLBACK")
                    raise
            except (sqlite3.Error, ValueError, TypeError) as err:
                raise _storage_error(message, err, **details) from err

    def create(self, record: SessionRecord) -> bool:
        """없을 때만 세션을 만든다."""
        _check_record(record)
        with self._reading("session could not be created", session_id=record.session_id) as conn:
            cursor = conn.execute(
                f"INSERT INTO sessions ({_SESSION_COLUMNS}) VALUES (?,?,?,?,?,?,?,?,?,?,?,?) "  # noqa: S608 — 상수
                "ON CONFLICT(session_id) DO NOTHING",
                _session_row(record),
            )
        return cursor.rowcount > 0

    def get(self, session_id: str) -> SessionRecord | None:
        with self._reading("session could not be read", session_id=session_id) as conn:
            row = conn.execute(
                f"SELECT {_SESSION_COLUMNS} FROM sessions WHERE session_id = ?",  # noqa: S608 — 상수
                (session_id,),
            ).fetchone()
            return None if row is None else _session(row)

    def list(
        self, *, owner: str | None = None, status: SessionStatus | None = None
    ) -> Sequence[SessionRecord]:
        with self._reading("sessions could not be listed") as conn:
            rows = conn.execute(
                f"SELECT {_SESSION_COLUMNS} FROM sessions "  # noqa: S608 — 상수
                "WHERE (? IS NULL OR owner = ?) AND (? IS NULL OR status = ?) "
                "ORDER BY created_at, session_id",
                (owner, owner, status, status),
            ).fetchall()
            return [_session(row) for row in rows]

    def append_turn(
        self,
        session_id: str,
        role: TurnRole,
        text: str,
        *,
        message_id: str | None = None,
        run_id: str = "",
        state: TurnState = TurnState.DONE,
        require_open: bool = False,
        ignored_by: IgnoreCause | None = None,
    ) -> tuple[SessionTurn, bool] | Literal[False] | None:
        """턴을 덧붙인다 — ``(턴, 새로 썼는가)``, 세션이 없으면 None.

        seq 할당 · 멱등 확인 · ``last_activity`` 갱신이 한 트랜잭션이다. ``require_open`` 이면
        같은 트랜잭션에서 열린 세션인지 보고 아니면 False 다.
        """
        _check_turn_ids(session_id, run_id, message_id)
        cause = _check_cause(state, ignored_by)
        role, state = TurnRole(role), TurnState(state)
        with self._transaction("session turn could not be stored", session_id=session_id) as conn:
            found = conn.execute(
                "SELECT status FROM sessions WHERE session_id = ?", (session_id,)
            ).fetchone()
            if found is None:
                return None
            if message_id is not None:
                row = conn.execute(
                    f"SELECT {_TURN_COLUMNS} FROM session_turns "  # noqa: S608 — 상수
                    "WHERE session_id = ? AND message_id = ?",
                    (session_id, message_id),
                ).fetchone()
                if row is not None:
                    return _turn(row), False
            if require_open and found[0] != SessionStatus.OPEN:
                return False
            now = self.clock()
            (seq,) = conn.execute(
                "SELECT COALESCE(MAX(seq), 0) + 1 FROM session_turns WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            turn = SessionTurn(session_id, seq, role, text, state, now, run_id, message_id, cause)
            conn.execute(
                f"INSERT INTO session_turns ({_TURN_COLUMNS}) VALUES (?,?,?,?,?,?,?,?,?)",  # noqa: S608 — 상수
                (session_id, seq, role, text, run_id, message_id, state, now, cause),
            )
            conn.execute(
                "UPDATE sessions SET last_activity = ? WHERE session_id = ?", (now, session_id)
            )
            return turn, True

    def turns(self, session_id: str, *, after_seq: int = 0) -> Sequence[SessionTurn]:
        return self._turns("seq > ?", session_id, after_seq)

    def queued_turns(self, session_id: str) -> Sequence[SessionTurn]:
        return self._turns("state = ?", session_id, TurnState.QUEUED)

    def _turns(self, condition: str, session_id: str, value: Any) -> Sequence[SessionTurn]:
        with self._reading("session turns could not be read", session_id=session_id) as conn:
            rows = conn.execute(
                f"SELECT {_TURN_COLUMNS} FROM session_turns "  # noqa: S608 — 상수 조건
                f"WHERE session_id = ? AND {condition} ORDER BY seq",
                (session_id, value),
            ).fetchall()
            return [_turn(row) for row in rows]

    def set_turn_state(
        self,
        session_id: str,
        seq: int,
        state: TurnState,
        *,
        run_id: str | None = None,
        expect: TurnState | None = None,
        ignored_by: IgnoreCause | None = None,
    ) -> bool:
        """턴 상태를 바꾼다 — ``expect`` 면 그 상태일 때만. ``run_id`` 가 있으면 함께 쓴다."""
        if run_id:
            _check_id(run_id, "run_id")
        cause = _check_cause(state, ignored_by)
        with self._reading("session turn could not be updated", session_id=session_id) as conn:
            cursor = conn.execute(
                "UPDATE session_turns SET state = ?, run_id = COALESCE(?, run_id), ignored_by = ? "
                "WHERE session_id = ? AND seq = ? AND (? IS NULL OR state = ?)",
                (TurnState(state), run_id, cause, session_id, seq, expect, expect),
            )
        return cursor.rowcount > 0

    def sessions_with_queued(self) -> Sequence[str]:
        with self._reading("queued sessions could not be listed") as conn:
            rows = conn.execute(
                "SELECT DISTINCT session_id FROM session_turns WHERE state = ? ORDER BY session_id",
                (TurnState.QUEUED,),
            ).fetchall()
            return [_expect(row[0], str) for row in rows]

    def turns_in_state(self, state: TurnState) -> Sequence[SessionTurn]:
        """모든 세션에서 ``state`` 인 턴 — 세션 · seq 순."""
        with self._reading("session turns could not be read") as conn:
            rows = conn.execute(
                f"SELECT {_TURN_COLUMNS} FROM session_turns "  # noqa: S608 — 상수
                "WHERE state = ? ORDER BY session_id, seq",
                (TurnState(state),),
            ).fetchall()
            return [_turn(row) for row in rows]

    def claim_active(self, session_id: str, run_id: str, *, now: float) -> bool:
        """열린 세션에 도는 run 이 없을 때만 ``run_id`` 를 잡는다 — 한 문장이라 원자적."""
        _check_id(run_id, "run_id")
        with self._reading("session run could not be claimed", session_id=session_id) as conn:
            cursor = conn.execute(
                "UPDATE sessions SET active_run = ?, active_since = ? "
                "WHERE session_id = ? AND status = ? AND active_run = ''",
                (run_id, now, session_id, SessionStatus.OPEN),
            )
        return cursor.rowcount > 0

    def release_active(self, session_id: str, run_id: str) -> bool:
        """잡은 run 이 ``run_id`` 일 때만 놓는다 — 늦게 끝난 옛 run 이 새 run 을 놓지 않게."""
        if not run_id:
            return False
        with self._reading("session run could not be released", session_id=session_id) as conn:
            cursor = conn.execute(
                "UPDATE sessions SET active_run = '', active_since = NULL "
                "WHERE session_id = ? AND active_run = ?",
                (session_id, run_id),
            )
        return cursor.rowcount > 0

    def close_session(self, session_id: str, *, now: float) -> bool:
        """열린 세션을 닫고 그 세션의 queued 턴을 ignored 로 — 한 트랜잭션이다."""
        with self._transaction("session could not be closed", session_id=session_id) as conn:
            closed = conn.execute(
                "UPDATE sessions SET status = ?, closed_at = ? WHERE session_id = ? AND status = ?",
                (SessionStatus.CLOSED, now, session_id, SessionStatus.OPEN),
            )
            if closed.rowcount == 0:
                return False
            conn.execute(
                "UPDATE session_turns SET state = ?, ignored_by = ? "
                "WHERE session_id = ? AND state = ?",
                (TurnState.IGNORED, IgnoreCause.SUBMISSION, session_id, TurnState.QUEUED),
            )
            return True

    def close_and_carry(
        self,
        session_id: str,
        new_record: SessionRecord,
        *,
        now: float,
        expect_activity: float | None = None,
    ) -> bool:
        """열린 옛 세션을 닫고 이어받는 새 세션을 만든다 — 둘 다 되거나 둘 다 안 된다.

        도는 run · 큐에 선 턴이 있거나 마지막 활동이 ``expect_activity`` 와 다르면 닫지 않는다
        (메모리 저장소와 같다).
        """
        carried = dataclasses.replace(new_record, carried_from=session_id)
        _check_record(carried)
        with self._transaction("session could not be carried over", session_id=session_id) as conn:
            # 새 id 를 먼저 본다 — 닫기만 남기지 않게. BEGIN IMMEDIATE 라 그 사이 끼어들 수 없다
            taken = conn.execute(
                "SELECT 1 FROM sessions WHERE session_id = ?", (carried.session_id,)
            ).fetchone()
            if taken is not None:
                return False
            closed = conn.execute(
                "UPDATE sessions SET status = ?, closed_at = ? "
                "WHERE session_id = ? AND status = ? AND active_run = '' "
                "AND (? IS NULL OR last_activity = ?) AND NOT EXISTS "
                "(SELECT 1 FROM session_turns WHERE session_id = ? AND state = ?)",
                (
                    SessionStatus.CLOSED,
                    now,
                    session_id,
                    SessionStatus.OPEN,
                    expect_activity,
                    expect_activity,
                    session_id,
                    TurnState.QUEUED,
                ),
            )
            if closed.rowcount == 0:
                return False
            conn.execute(
                f"INSERT INTO sessions ({_SESSION_COLUMNS}) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",  # noqa: S608 — 상수
                _session_row(carried),
            )
            return True

    def set_summary(
        self, session_id: str, summary: str, status: SessionStatus, *, expect: SessionStatus
    ) -> bool:
        """``expect`` 상태의 세션에 요약과 compacted · compaction_failed 를 남긴다."""
        if status not in _SUMMARY_STATUSES:
            raise ValueError("summary status must be compacted or compaction_failed")
        with self._reading("session summary could not be stored", session_id=session_id) as conn:
            cursor = conn.execute(
                "UPDATE sessions SET summary = ?, status = ? WHERE session_id = ? AND status = ?",
                (summary, SessionStatus(status), session_id, SessionStatus(expect)),
            )
        return cursor.rowcount > 0

    def close(self) -> None:
        """연결을 닫는다."""
        try:
            self._conn.close()
        except sqlite3.Error as err:
            raise _storage_error("session store could not be closed", err) from err


def _add_missing_ignored_by(conn: sqlite3.Connection) -> None:
    """ignored_by 컬럼이 없던 옛 파일에 더한다 — `CREATE TABLE IF NOT EXISTS` 는 그러지 않는다."""

    def present() -> bool:
        return any(
            r["name"] == "ignored_by" for r in conn.execute("PRAGMA table_info(session_turns)")
        )

    if present():
        return
    try:
        conn.execute("ALTER TABLE session_turns ADD COLUMN ignored_by TEXT")
    except sqlite3.OperationalError:
        # 같은 옛 파일을 연 다른 프로세스가 먼저 더했으면 성공이다
        if not present():
            raise


def _session_row(record: SessionRecord) -> tuple[Any, ...]:
    return (
        record.session_id,
        record.owner,
        SessionCreator(record.created_by),
        json.dumps(dict(record.target)),
        SessionStatus(record.status),
        record.active_run,
        record.active_since,
        record.last_activity,
        record.carried_from,
        record.summary,
        record.created_at,
        record.closed_at,
    )


def _expect(value: Any, kind: type | tuple[type, ...]) -> Any:
    """저장된 값의 타입 확인 — 틀리면 값 없이 ValueError (STOR_003 으로 바뀐다)."""
    kinds = kind if isinstance(kind, tuple) else (kind,)
    if not isinstance(value, kinds) or isinstance(value, bool):
        raise ValueError("session row has a malformed column")
    return value


def _optional_time(value: Any) -> float | None:
    return None if value is None else float(_expect(value, (int, float)))


def _session(row: sqlite3.Row) -> SessionRecord:
    """저장 행을 기록으로 — 파일은 손으로 고쳐질 수 있으니 모든 열의 모양을 본다."""
    target = _expect(json.loads(_expect(row["target"], str)), dict)
    return SessionRecord(
        session_id=_expect(row["session_id"], str),
        owner=_expect(row["owner"], str),
        created_by=SessionCreator(_expect(row["created_by"], str)),
        target=target,
        status=SessionStatus(_expect(row["status"], str)),
        active_run=_expect(row["active_run"], str),
        active_since=_optional_time(row["active_since"]),
        last_activity=float(_expect(row["last_activity"], (int, float))),
        carried_from=_expect(row["carried_from"], str),
        summary=_expect(row["summary"], str),
        created_at=float(_expect(row["created_at"], (int, float))),
        closed_at=_optional_time(row["closed_at"]),
    )


def _turn(row: sqlite3.Row) -> SessionTurn:
    message_id, cause = row["message_id"], row["ignored_by"]
    return SessionTurn(
        session_id=_expect(row["session_id"], str),
        seq=_expect(row["seq"], int),
        role=TurnRole(_expect(row["role"], str)),
        text=_expect(row["text"], str),
        state=TurnState(_expect(row["state"], str)),
        at=float(_expect(row["at"], (int, float))),
        run_id=_expect(row["run_id"], str),
        message_id=None if message_id is None else _expect(message_id, str),
        ignored_by=None if cause is None else IgnoreCause(_expect(cause, str)),
    )


__all__ = [
    "IgnoreCause",
    "InMemorySessionStore",
    "SessionCreator",
    "SessionRecord",
    "SessionStatus",
    "SessionStore",
    "SessionTurn",
    "SqliteSessionStore",
    "TurnRole",
    "TurnState",
]
