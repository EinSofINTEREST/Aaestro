"""Where identities and rules live so a restarted control plane still knows them.

신원과 부여·회수 기록을 저장한다. 에이전트 신원은 control plane 재시작을 넘어야 한다 — 떠 있는
컨테이너의 자격이 재시작마다 무효가 되면 모든 강제 지점이 그 에이전트를 거부한다 (09 Access
Enforcement 4).

자격 **값**은 저장하지 않는다. 해시만 둔다: 저장 파일이 새도 그것으로 에이전트를 사칭할 수 없다.
"""

from __future__ import annotations

import contextlib
import sqlite3
import threading
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, runtime_checkable

import structlog

from aaestro.access.model import (
    REMEMBER_TASK,
    SYSTEM_TIMEOUT,
    AskStatus,
    Effect,
    Mode,
    PendingAsk,
    ResourceKind,
    Rule,
)
from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.core.sqlite import sqlite_transient

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Sequence

log = structlog.get_logger(__name__)


@dataclass(frozen=True)
class Identity:
    """An issued agent credential, by its hash."""

    credential_hash: str
    agent: str
    deployment_id: str
    issued_at: float
    revoked_at: float | None = None
    graph: str = ""
    """배포된 그래프 — A2A 선언 판정이 이 에이전트의 ``connections`` 를 찾는 곳."""


TICKETS_PER_EDGE = 4
"""(호출자 신원, 피호출자) 마다 남기는 유효한 표 수 — 갱신 직후에도 진행 중 호출의 옛 표는 산다."""


@dataclass(frozen=True)
class Ticket:
    """A one-callee A2A call ticket, by its hash.

    호출자 자격 자체를 피호출자에게 넘기면 피호출자가 그 자격으로 다른 강제 지점을 통과한다 —
    그래서 피호출자 **하나에만** 쓸 수 있고 곧 만료되는 표를 따로 발급한다 (03 Enforcement).
    """

    ticket_hash: str
    caller_hash: str
    """발급받은 호출자 신원의 해시 — 그 신원이 폐기되면 표도 통하지 않는다."""
    caller: str
    callee: str
    issued_at: float
    expires_at: float


@dataclass(frozen=True)
class VerifiedTicket:
    """A ticket a callee verified — who called it, kept for the inbound task's lifetime (#372).

    응답 전달이 호출자 · 그 배포를 이 기록으로 정한다 — 피호출자가 본문으로 주장하는 값을 믿지
    않게. 표 자체 (TTL · 엣지당 정리) 와 따로 남는다: 표가 지워진 뒤에도 진행 중 태스크가 전달한다.
    """

    callee_hash: str
    """표를 확인한 피호출자 신원의 해시 — 다른 피호출자는 이 기록으로 전달하지 못한다."""
    ticket_hash: str
    caller_hash: str
    """표를 발급받은 호출자 신원의 해시 — 그 신원이 배포 · 그래프를 정한다."""
    expires_at: float


@runtime_checkable
class AccessStore(Protocol):
    def put_identity(self, identity: Identity) -> None: ...
    def identity(self, credential_hash: str) -> Identity | None: ...
    def revoke_identities(self, deployment_id: str, at: float) -> int:
        """Revoke a deployment's identities; bumps the version **in the same write** if any."""
        ...

    def put_rule(self, rule: Rule) -> int:
        """Store a rule and bump the version **in the same write**; returns the new version.

        기록과 버전을 따로 쓰면 그 사이에 죽었을 때 기록은 바뀌고 버전은 그대로 남는다 — 재시작한
        레지스트리가 알림을 내지 않아 강제 지점이 옛 판정을 계속 쓴다.
        """
        ...

    def lift_rule(
        self,
        rule_id: str,
        at: float,
        then: Rule | None = None,
        *,
        open_until: float | None = None,
        clock: Callable[[], float] | None = None,
    ) -> Rule | None:
        """End a rule only if it is still open, and store ``then`` in the same write (#1183).

        닫힌 기록이 없으면 (모르는 id · 이미 닫힘) 아무것도 쓰지 않고 ``None`` — 승인과 거절이
        겹쳐도 하나만 이긴다. 이긴 쪽은 버전을 한 번 올린다. ``open_until`` 이 있으면 쓰기를 쥔 뒤
        ``clock()`` 으로 읽은 시각이 그보다 앞설 때만 닫는다 — 판정 뒤 잠금 대기로 마감을 넘긴
        승인이 커밋되지 않게. 시각의 출처는 호출자의 시계다.
        """
        ...

    def put_pending_rule(self, rule: Rule, *, clock: Callable[[], float], max_age_s: float) -> Rule:
        """Store a pending grant unless a live one for the same target exists — in one write.

        살아 있음은 닫히지 않음 · ``expires_at > now`` · ``created_at > now - max_age_s`` 다 —
        ``now`` 는 쓰기를 쥔 뒤 ``clock()`` 으로 읽는다 (잠금 대기로 마감을 넘긴 대기를 재사용하지
        않게, #1209). 있으면 그것을 돌려주고 아무것도 쓰지 않는다. 넣었으면 버전을 올리고 ``rule``
        을 돌려준다 (#1183).
        """
        ...

    def rule(self, rule_id: str) -> Rule | None: ...
    def rules(self, agent: str) -> Sequence[Rule]: ...
    def pending_rules(self) -> Sequence[Rule]:
        """Every pending grant not yet closed, across agents, oldest first (#1207)."""
        ...

    def live_graphs(self, agent: str) -> frozenset[str]: ...
    def put_ticket(self, ticket: Ticket) -> None:
        """Store a ticket, dropping expired ones and all but the newest few per edge.

        표는 갱신마다 새로 생긴다 — 지우지 않으면 저장소가 끝없이 자라고, 침해된 에이전트가 발급을
        반복해 디스크를 채울 수 있다.
        """
        ...

    def ticket(self, ticket_hash: str) -> Ticket | None: ...
    def put_verified(self, record: VerifiedTicket, now: float) -> None:
        """Keep a verification, dropping expired ones — 버전은 올리지 않는다 (판정이 아니다).

        같은 (피호출자, 표) 를 다시 확인하면 늦은 만료를 남긴다.
        """
        ...

    def verified(self, callee_hash: str, ticket_hash: str) -> VerifiedTicket | None: ...

    def put_pending(self, ask: PendingAsk) -> None:
        """Keep a held call (#1072) — 버전은 올리지 않는다 (판정이 아니다)."""
        ...

    def pending(self, pending_id: str) -> PendingAsk | None: ...
    def pendings(self, status: AskStatus | None = None) -> Sequence[PendingAsk]:
        """Held calls, oldest first — ``status`` 가 있으면 그 상태만."""
        ...

    def decide_pending(
        self,
        pending_id: str,
        status: AskStatus,
        decided_by: str,
        reason: str | None,
        clock: Callable[[], float],
        remember: str | None = None,
    ) -> PendingAsk | None:
        """Settle a held call **only if** it is still pending and before its deadline.

        조건부 갱신이다 — 동시 결정 (다른 프로세스 포함) 중 이긴 쪽만 기록을 돌려받고, 진 쪽 ·
        이미 결정된 것 · 마감이 지난 것은 None 이다. 결정 시각은 쓰기를 쥔 뒤 ``clock()`` 으로
        읽는다 — 잠금 대기로 마감을 넘긴 결정이 커밋되지 않게 (#1209). ``remember`` 는 승인 기억
        범위다 (#1074).
        """
        ...

    def remembered(
        self,
        agent: str,
        kind: ResourceKind,
        target: str,
        caller: str | None,
        task_id: str,
        since: float,
    ) -> PendingAsk | None:
        """The latest approval remembered for this task decided after ``since`` (#1074), or None.

        태스크는 (호출자, 태스크 id) 다 — 호출자 None (Control 공간) 끼리도 같은 것으로 본다.
        """
        ...

    def expire_pendings(self, now: float) -> list[PendingAsk]:
        """Mark pending calls past their deadline ``expired`` — returns only the rows it changed.

        바꾼 행만 돌려주므로 결말 (메트릭 · 감사 로그) 은 한 보류당 한 번이다.
        """
        ...

    def touch(self) -> int:
        """Bump the version for a change that has no record — a declaration file changed."""
        ...

    def version(self) -> int: ...


@dataclass
class InMemoryAccessStore:
    """테스트/단일 프로세스용."""

    _identities: dict[str, Identity] = field(default_factory=dict)
    _rules: dict[str, Rule] = field(default_factory=dict)
    _tickets: dict[str, Ticket] = field(default_factory=dict)
    _verified: dict[tuple[str, str], VerifiedTicket] = field(default_factory=dict)
    _pendings: dict[str, PendingAsk] = field(default_factory=dict)
    _version: int = 0

    def put_identity(self, identity: Identity) -> None:
        self._identities[identity.credential_hash] = identity

    def identity(self, credential_hash: str) -> Identity | None:
        return self._identities.get(credential_hash)

    def revoke_identities(self, deployment_id: str, at: float) -> int:
        revoked = 0
        for key, found in list(self._identities.items()):
            if found.deployment_id == deployment_id and found.revoked_at is None:
                self._identities[key] = replace(found, revoked_at=at)
                revoked += 1
        if revoked:
            self._version += 1
        return revoked

    def put_rule(self, rule: Rule) -> int:
        self._rules[rule.rule_id] = rule
        self._version += 1
        return self._version

    def lift_rule(
        self,
        rule_id: str,
        at: float,
        then: Rule | None = None,
        *,
        open_until: float | None = None,
        clock: Callable[[], float] | None = None,
    ) -> Rule | None:
        found = self._rules.get(rule_id)
        if found is None or found.lifted_at is not None:
            return None
        if open_until is not None and _read(clock) >= open_until:
            return None
        lifted = self._rules[rule_id] = replace(found, lifted_at=at)
        if then is not None:
            self._rules[then.rule_id] = then
        self._version += 1
        return lifted

    def put_pending_rule(self, rule: Rule, *, clock: Callable[[], float], max_age_s: float) -> Rule:
        now = clock()
        same = (rule.agent, rule.kind, rule.target, rule.mode)
        for found in self.rules(rule.agent):
            if (
                (found.agent, found.kind, found.target, found.mode) == same
                and found.effect is Effect.PENDING
                and found.active(now)
                and found.created_at > now - max_age_s
            ):
                return found
        self.put_rule(rule)
        return rule

    def rule(self, rule_id: str) -> Rule | None:
        return self._rules.get(rule_id)

    def rules(self, agent: str) -> Sequence[Rule]:
        return sorted((r for r in self._rules.values() if r.agent == agent), key=_order)

    def pending_rules(self) -> Sequence[Rule]:
        return sorted(
            (r for r in self._rules.values() if r.effect is Effect.PENDING and r.lifted_at is None),
            key=_order,
        )

    def live_graphs(self, agent: str) -> frozenset[str]:
        return frozenset(
            i.graph
            for i in self._identities.values()
            if i.agent == agent and i.revoked_at is None and i.graph
        )

    def put_ticket(self, ticket: Ticket) -> None:
        now = ticket.issued_at
        for key, found in list(self._tickets.items()):
            if found.expires_at <= now:
                del self._tickets[key]
        self._tickets[ticket.ticket_hash] = ticket
        # 같은 시각에 발급된 표는 나중에 넣은 것이 최신이다 — 삽입 순서를 두 번째 기준으로 쓴다
        edge = [
            t
            for t in self._tickets.values()
            if t.caller_hash == ticket.caller_hash and t.callee == ticket.callee
        ]
        same_edge = [
            t
            for _, t in sorted(enumerate(edge), key=lambda p: (p[1].issued_at, p[0]), reverse=True)
        ]
        for stale in same_edge[TICKETS_PER_EDGE:]:
            del self._tickets[stale.ticket_hash]

    def ticket(self, ticket_hash: str) -> Ticket | None:
        return self._tickets.get(ticket_hash)

    def put_verified(self, record: VerifiedTicket, now: float) -> None:
        for key, found in list(self._verified.items()):
            if found.expires_at <= now:
                del self._verified[key]
        key = (record.callee_hash, record.ticket_hash)
        held = self._verified.get(key)
        if held is None or held.expires_at < record.expires_at:
            self._verified[key] = record

    def verified(self, callee_hash: str, ticket_hash: str) -> VerifiedTicket | None:
        return self._verified.get((callee_hash, ticket_hash))

    def put_pending(self, ask: PendingAsk) -> None:
        self._pendings[ask.pending_id] = ask

    def pending(self, pending_id: str) -> PendingAsk | None:
        return self._pendings.get(pending_id)

    def pendings(self, status: AskStatus | None = None) -> Sequence[PendingAsk]:
        return sorted(
            (a for a in self._pendings.values() if status is None or a.status is status),
            key=lambda a: (a.created_at, a.pending_id),
        )

    def decide_pending(
        self,
        pending_id: str,
        status: AskStatus,
        decided_by: str,
        reason: str | None,
        clock: Callable[[], float],
        remember: str | None = None,
    ) -> PendingAsk | None:
        now = clock()
        found = self._pendings.get(pending_id)
        if found is None or found.status is not AskStatus.PENDING or found.deadline <= now:
            return None
        settled = replace(
            found,
            status=status,
            decided_by=decided_by,
            decided_at=now,
            reason=reason,
            remember=remember,
        )
        self._pendings[pending_id] = settled
        return settled

    def remembered(
        self,
        agent: str,
        kind: ResourceKind,
        target: str,
        caller: str | None,
        task_id: str,
        since: float,
    ) -> PendingAsk | None:
        key = (agent, kind, target, caller, task_id)
        found = [
            a
            for a in self._pendings.values()
            if (a.agent, a.kind, a.target, a.claimed_caller, a.claimed_task_id) == key
            and a.status is AskStatus.APPROVED
            and a.remember == REMEMBER_TASK
            and a.decided_at is not None
            and a.decided_at > since
        ]
        return max(found, key=lambda a: a.decided_at or 0.0, default=None)

    def expire_pendings(self, now: float) -> list[PendingAsk]:
        expired = []
        for key, found in list(self._pendings.items()):
            if found.status is AskStatus.PENDING and found.deadline <= now:
                self._pendings[key] = replace(
                    found, status=AskStatus.EXPIRED, decided_by=SYSTEM_TIMEOUT, decided_at=now
                )
                expired.append(self._pendings[key])
        return expired

    def touch(self) -> int:
        self._version += 1
        return self._version

    def version(self) -> int:
        return self._version


def _order(rule: Rule) -> tuple[float, str]:
    return (rule.created_at, rule.rule_id)


_VERIFIED_TABLE = """
CREATE TABLE IF NOT EXISTS verified_tickets (
    callee_hash TEXT NOT NULL,
    ticket_hash TEXT NOT NULL,
    caller_hash TEXT NOT NULL,
    expires_at  REAL NOT NULL,
    PRIMARY KEY (callee_hash, ticket_hash)
);
CREATE INDEX IF NOT EXISTS verified_tickets_by_expiry ON verified_tickets (expires_at);
"""
"""표 확인 기록 (#372) — ``IF NOT EXISTS`` 라 이 표가 없는 옛 파일도 열 때 만들어진다."""

_PENDING_TABLE = """
CREATE TABLE IF NOT EXISTS pending_asks (
    pending_id     TEXT PRIMARY KEY,
    agent          TEXT NOT NULL,
    kind           TEXT NOT NULL,
    target         TEXT NOT NULL,
    summary        TEXT NOT NULL,
    created_at     REAL NOT NULL,
    deadline       REAL NOT NULL,
    status         TEXT NOT NULL,
    decided_by     TEXT,
    decided_at     REAL,
    reason         TEXT,
    claimed_task_id TEXT,
    remember       TEXT,
    claimed_caller TEXT
);
CREATE INDEX IF NOT EXISTS pending_asks_by_status ON pending_asks (status, deadline);
CREATE INDEX IF NOT EXISTS pending_asks_remembered
    ON pending_asks (claimed_task_id, claimed_caller, agent, kind, target, status, remember,
        decided_at);
"""
"""붙잡힌 호출 (#1072). ``pending_asks_remembered`` 는 승인 기억 조회 (#1074) 용이다 — 승인
행은 지워지지 않고 기억이 맞을 때마다 늘어나므로 같은 값 열로 좁히고 ``decided_at`` 범위 · 정렬까지
인덱스로 한다. 옛 파일은 ``_migrate`` 가 열을 더하고 (``claimed_caller`` 를 더할 때는 그 열이 빠진
옛 인덱스를 지우고) 이 스크립트가 만든다."""

_SCHEMA = (
    """
CREATE TABLE IF NOT EXISTS identities (
    credential_hash TEXT PRIMARY KEY,
    agent           TEXT NOT NULL,
    deployment_id   TEXT NOT NULL,
    issued_at       REAL NOT NULL,
    revoked_at      REAL,
    graph           TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS identities_by_deployment ON identities (deployment_id);
CREATE TABLE IF NOT EXISTS tickets (
    ticket_hash TEXT PRIMARY KEY,
    caller_hash TEXT NOT NULL,
    caller      TEXT NOT NULL,
    callee      TEXT NOT NULL,
    issued_at   REAL NOT NULL,
    expires_at  REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS tickets_by_expiry ON tickets (expires_at);
CREATE INDEX IF NOT EXISTS tickets_by_edge ON tickets (caller_hash, callee, issued_at);
CREATE TABLE IF NOT EXISTS rules (
    rule_id      TEXT PRIMARY KEY,
    agent        TEXT NOT NULL,
    kind         TEXT NOT NULL,
    target       TEXT NOT NULL,
    mode         TEXT,
    effect       TEXT NOT NULL,
    decided_by   TEXT NOT NULL,
    requested_by TEXT NOT NULL DEFAULT '',
    reason       TEXT NOT NULL,
    created_at   REAL NOT NULL,
    expires_at   REAL,
    lifted_at    REAL
);
CREATE INDEX IF NOT EXISTS rules_by_agent ON rules (agent);
CREATE TABLE IF NOT EXISTS registry_version (
    id      INTEGER PRIMARY KEY CHECK (id = 1),
    version INTEGER NOT NULL
);
INSERT OR IGNORE INTO registry_version (id, version) VALUES (1, 0);
"""
    + _VERIFIED_TABLE
    + _PENDING_TABLE
)


@dataclass
class SqliteAccessStore:
    """파일 하나 — 신원과 기록이 프로세스 재시작을 넘는다. 기록은 지우지 않는다."""

    path: str | Path
    _conn: sqlite3.Connection | None = field(default=None, init=False, repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)

    def _connect(self) -> sqlite3.Connection:
        if self._conn is None:
            conn: sqlite3.Connection | None = None
            try:
                conn = sqlite3.connect(
                    str(self.path), isolation_level=None, check_same_thread=False
                )
                conn.row_factory = sqlite3.Row
                _migrate(conn)
                conn.executescript(_SCHEMA)
            except sqlite3.Error as err:
                # 반쯤 초기화된 연결을 남기면 재시도가 스키마 없는 연결을 받는다
                if conn is not None:
                    with contextlib.suppress(sqlite3.Error):
                        conn.close()
                raise AaestroError(
                    category=ErrorCategory.STORAGE,
                    code=ErrorCode.STOR_003,
                    message="access store could not be opened",
                    retryable=sqlite_transient(err),
                    details={"path": str(self.path)},
                ) from err
            self._conn = conn
        return self._conn

    def put_identity(self, identity: Identity) -> None:
        with self._transaction() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO identities "
                "(credential_hash, agent, deployment_id, issued_at, revoked_at, graph) "
                "VALUES (?,?,?,?,?,?)",
                (
                    identity.credential_hash,
                    identity.agent,
                    identity.deployment_id,
                    identity.issued_at,
                    identity.revoked_at,
                    identity.graph,
                ),
            )

    def identity(self, credential_hash: str) -> Identity | None:
        with self._reading() as conn:
            row = conn.execute(
                "SELECT * FROM identities WHERE credential_hash = ?", (credential_hash,)
            ).fetchone()
        return Identity(**dict(row)) if row else None

    @contextlib.contextmanager
    def _reading(self) -> Iterator[sqlite3.Connection]:
        """읽기 쿼리와 fetch 를 한 경계 안에 둔다 — sqlite 실패는 STOR_003 으로 바꾼다."""
        with self._lock:
            conn = self._connect()
            try:
                yield conn
            except sqlite3.Error as err:
                raise AaestroError(
                    category=ErrorCategory.STORAGE,
                    code=ErrorCode.STOR_003,
                    message="access store read failed",
                    retryable=sqlite_transient(err),
                    details={"path": str(self.path)},
                ) from err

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
                raise AaestroError(
                    category=ErrorCategory.STORAGE,
                    code=ErrorCode.STOR_003,
                    message="access store write failed",
                    retryable=sqlite_transient(err),
                    details={"path": str(self.path)},
                ) from err
            except BaseException:
                self._abandon(conn)
                raise

    def _abandon(self, conn: sqlite3.Connection) -> None:
        """열린 트랜잭션을 닫는다 — COMMIT 이 실패해도 트랜잭션은 열려 있어 다음 BEGIN 이 거절된다.

        ROLLBACK 도 실패하면 연결을 버린다 (닫으면 sqlite 가 되돌리고 다음 사용이 다시 연다). 그
        실패는 WARN 으로만 남긴다 — 호출자에게는 원래 예외가 그대로 간다.
        """
        if not conn.in_transaction:
            return
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error as err:
            log.warning(
                "access store rollback failed; connection reopened on next use",
                error_code=ErrorCode.STOR_003,
                path=str(self.path),
                error=type(err).__name__,
            )
            self._conn = None
            # 이미 버린 연결이다 — 닫기 실패는 위 WARN 이상으로 알릴 것이 없다
            with contextlib.suppress(sqlite3.Error):
                conn.close()

    def revoke_identities(self, deployment_id: str, at: float) -> int:
        with self._transaction() as conn:
            cursor = conn.execute(
                "UPDATE identities SET revoked_at = ? "
                "WHERE deployment_id = ? AND revoked_at IS NULL",
                (at, deployment_id),
            )
            if cursor.rowcount:
                _bump(conn)
        return cursor.rowcount

    def put_rule(self, rule: Rule) -> int:
        with self._transaction() as conn:
            _insert_rule(conn, rule)
            return _bump(conn)

    def lift_rule(
        self,
        rule_id: str,
        at: float,
        then: Rule | None = None,
        *,
        open_until: float | None = None,
        clock: Callable[[], float] | None = None,
    ) -> Rule | None:
        with self._transaction() as conn:
            # 시각은 쓰기 잠금을 쥔 뒤에 읽는다 — 잠금 대기로 마감을 넘기면 닫지 않는다
            read_at = None if open_until is None else _read(clock)
            # 행은 커밋 전에 다 읽는다 — 진행 중인 RETURNING 문이 남으면 COMMIT 이 거절된다
            rows = conn.execute(
                "UPDATE rules SET lifted_at = ? WHERE rule_id = ? AND lifted_at IS NULL"
                " AND (? IS NULL OR ? < ?) RETURNING *",
                (at, rule_id, open_until, read_at, open_until),
            ).fetchall()
            if not rows:
                return None
            if then is not None:
                _insert_rule(conn, then)
            _bump(conn)
            return _rule(rows[0])

    def put_pending_rule(self, rule: Rule, *, clock: Callable[[], float], max_age_s: float) -> Rule:
        with self._transaction() as conn:
            # 시각은 쓰기 잠금을 쥔 뒤에 읽는다 — 잠금 대기로 마감을 넘긴 대기를 재사용하지 않는다
            now = clock()
            row = conn.execute(
                "SELECT * FROM rules WHERE agent = ? AND kind = ? AND target = ? AND mode IS ?"
                " AND effect = ? AND lifted_at IS NULL"
                " AND (expires_at IS NULL OR expires_at > ?) AND created_at > ?"
                " ORDER BY created_at, rule_id LIMIT 1",
                (
                    rule.agent,
                    rule.kind.value,
                    rule.target,
                    rule.mode.value if rule.mode else None,
                    Effect.PENDING.value,
                    now,
                    now - max_age_s,
                ),
            ).fetchone()
            if row is not None:
                return _rule(row)
            _insert_rule(conn, rule)
            _bump(conn)
            return rule

    def rule(self, rule_id: str) -> Rule | None:
        with self._reading() as conn:
            row = conn.execute("SELECT * FROM rules WHERE rule_id = ?", (rule_id,)).fetchone()
        return _rule(row) if row else None

    def rules(self, agent: str) -> Sequence[Rule]:
        with self._reading() as conn:
            rows = conn.execute(
                "SELECT * FROM rules WHERE agent = ? ORDER BY created_at, rule_id", (agent,)
            ).fetchall()
        return [_rule(row) for row in rows]

    def pending_rules(self) -> Sequence[Rule]:
        with self._reading() as conn:
            rows = conn.execute(
                "SELECT * FROM rules WHERE effect = ? AND lifted_at IS NULL "
                "ORDER BY created_at, rule_id",
                (Effect.PENDING.value,),
            ).fetchall()
        return [_rule(row) for row in rows]

    def live_graphs(self, agent: str) -> frozenset[str]:
        with self._reading() as conn:
            rows = conn.execute(
                "SELECT DISTINCT graph FROM identities "
                "WHERE agent = ? AND revoked_at IS NULL AND graph != ''",
                (agent,),
            ).fetchall()
        return frozenset(row["graph"] for row in rows)

    def put_ticket(self, ticket: Ticket) -> None:
        with self._transaction() as conn:
            conn.execute("DELETE FROM tickets WHERE expires_at <= ?", (ticket.issued_at,))
            conn.execute(
                "INSERT OR REPLACE INTO tickets VALUES (?,?,?,?,?,?)",
                (
                    ticket.ticket_hash,
                    ticket.caller_hash,
                    ticket.caller,
                    ticket.callee,
                    ticket.issued_at,
                    ticket.expires_at,
                ),
            )
            conn.execute(
                "DELETE FROM tickets WHERE caller_hash = ? AND callee = ? AND ticket_hash NOT IN "
                "(SELECT ticket_hash FROM tickets WHERE caller_hash = ? AND callee = ? "
                "ORDER BY issued_at DESC, rowid DESC LIMIT ?)",
                (
                    ticket.caller_hash,
                    ticket.callee,
                    ticket.caller_hash,
                    ticket.callee,
                    TICKETS_PER_EDGE,
                ),
            )

    def ticket(self, ticket_hash: str) -> Ticket | None:
        with self._reading() as conn:
            row = conn.execute(
                "SELECT * FROM tickets WHERE ticket_hash = ?", (ticket_hash,)
            ).fetchone()
        return Ticket(**dict(row)) if row else None

    def put_verified(self, record: VerifiedTicket, now: float) -> None:
        with self._transaction() as conn:
            conn.execute("DELETE FROM verified_tickets WHERE expires_at <= ?", (now,))
            conn.execute(
                "INSERT INTO verified_tickets VALUES (?,?,?,?) "
                "ON CONFLICT (callee_hash, ticket_hash) "
                "DO UPDATE SET expires_at = max(expires_at, excluded.expires_at)",
                (record.callee_hash, record.ticket_hash, record.caller_hash, record.expires_at),
            )

    def verified(self, callee_hash: str, ticket_hash: str) -> VerifiedTicket | None:
        with self._reading() as conn:
            row = conn.execute(
                "SELECT * FROM verified_tickets WHERE callee_hash = ? AND ticket_hash = ?",
                (callee_hash, ticket_hash),
            ).fetchone()
        return VerifiedTicket(**dict(row)) if row else None

    def put_pending(self, ask: PendingAsk) -> None:
        with self._transaction() as conn:
            conn.execute(
                "INSERT INTO pending_asks (pending_id, agent, kind, target, summary, created_at, "
                "deadline, status, decided_by, decided_at, reason, claimed_task_id, remember, "
                "claimed_caller) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    ask.pending_id,
                    ask.agent,
                    ask.kind.value,
                    ask.target,
                    ask.summary,
                    ask.created_at,
                    ask.deadline,
                    ask.status.value,
                    ask.decided_by,
                    ask.decided_at,
                    ask.reason,
                    ask.claimed_task_id,
                    ask.remember,
                    ask.claimed_caller,
                ),
            )

    def pending(self, pending_id: str) -> PendingAsk | None:
        with self._reading() as conn:
            row = conn.execute(
                "SELECT * FROM pending_asks WHERE pending_id = ?", (pending_id,)
            ).fetchone()
        return _pending(row) if row else None

    def pendings(self, status: AskStatus | None = None) -> Sequence[PendingAsk]:
        with self._reading() as conn:
            rows = conn.execute(
                "SELECT * FROM pending_asks WHERE ? IS NULL OR status = ? "
                "ORDER BY created_at, pending_id",
                (status.value if status else None,) * 2,
            ).fetchall()
        return [_pending(row) for row in rows]

    def decide_pending(
        self,
        pending_id: str,
        status: AskStatus,
        decided_by: str,
        reason: str | None,
        clock: Callable[[], float],
        remember: str | None = None,
    ) -> PendingAsk | None:
        with self._transaction() as conn:
            # 시각은 쓰기 잠금을 쥔 뒤에 읽는다 — 잠금 대기로 마감을 넘긴 결정은 커밋하지 않는다
            now = clock()
            # 행은 커밋 전에 다 읽는다 — 진행 중인 RETURNING 문이 남으면 COMMIT 이 거절된다
            rows = conn.execute(
                "UPDATE pending_asks SET status = ?, decided_by = ?, decided_at = ?, reason = ?, "
                "remember = ? "
                "WHERE pending_id = ? AND status = 'pending' AND deadline > ? RETURNING *",
                (status.value, decided_by, now, reason, remember, pending_id, now),
            ).fetchall()
        return _pending(rows[0]) if rows else None

    def remembered(
        self,
        agent: str,
        kind: ResourceKind,
        target: str,
        caller: str | None,
        task_id: str,
        since: float,
    ) -> PendingAsk | None:
        with self._reading() as conn:
            # `IS` — 호출자 None (Control 공간) 끼리도 같게 본다 (`=` 는 NULL 끼리 거짓이다)
            row = conn.execute(
                "SELECT * FROM pending_asks WHERE agent = ? AND kind = ? AND target = ? "
                "AND claimed_task_id = ? AND claimed_caller IS ? AND status = 'approved' "
                "AND remember = ? AND decided_at > ? ORDER BY decided_at DESC LIMIT 1",
                (agent, kind.value, target, task_id, caller, REMEMBER_TASK, since),
            ).fetchone()
        return _pending(row) if row else None

    def expire_pendings(self, now: float) -> list[PendingAsk]:
        with self._transaction() as conn:
            rows = conn.execute(
                "UPDATE pending_asks SET status = 'expired', decided_by = ?, decided_at = ? "
                "WHERE status = 'pending' AND deadline <= ? RETURNING *",
                (SYSTEM_TIMEOUT, now, now),
            ).fetchall()
        return sorted((_pending(row) for row in rows), key=lambda a: (a.created_at, a.pending_id))

    def touch(self) -> int:
        with self._transaction() as conn:
            return _bump(conn)

    def version(self) -> int:
        with self._reading() as conn:
            row = conn.execute("SELECT version FROM registry_version WHERE id = 1").fetchone()
        return int(row["version"])


def _migrate(conn: sqlite3.Connection) -> None:
    """#277 에 만든 파일에는 ``graph`` 열이, #1072 에 만든 파일에는 승인 기억 (#1074) 열이 없다 —
    스키마 스크립트 전에 열만 더한다. 옛 파일에 남은 ``claimed_run_id`` (#1173) 는 INSERT 가
    열 이름을 적고 읽기가 버려 무시한다."""
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(identities)")}
    if columns and "graph" not in columns:
        conn.execute("ALTER TABLE identities ADD COLUMN graph TEXT NOT NULL DEFAULT ''")
    pending = {row["name"] for row in conn.execute("PRAGMA table_info(pending_asks)")}
    for column in ("claimed_task_id", "remember", "claimed_caller"):
        if pending and column not in pending:
            conn.execute(f"ALTER TABLE pending_asks ADD COLUMN {column} TEXT")  # noqa: S608
    if pending and "claimed_caller" not in pending:
        # 호출자 열이 없던 인덱스 — 지우면 스키마 스크립트가 새 정의로 다시 만든다
        conn.execute("DROP INDEX IF EXISTS pending_asks_remembered")


def _read(clock: Callable[[], float] | None) -> float:
    if clock is None:
        raise ValueError("open_until needs a clock")
    return clock()


def _insert_rule(conn: sqlite3.Connection, rule: Rule) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO rules VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            rule.rule_id,
            rule.agent,
            rule.kind.value,
            rule.target,
            rule.mode.value if rule.mode else None,
            rule.effect.value,
            rule.decided_by,
            rule.requested_by,
            rule.reason,
            rule.created_at,
            rule.expires_at,
            rule.lifted_at,
        ),
    )


def _bump(conn: sqlite3.Connection) -> int:
    updated = conn.execute("UPDATE registry_version SET version = version + 1 WHERE id = 1")
    if updated.rowcount != 1:
        raise sqlite3.DatabaseError("registry version row is missing")
    row = conn.execute("SELECT version FROM registry_version WHERE id = 1").fetchone()
    return int(row["version"])


def _pending(row: sqlite3.Row) -> PendingAsk:
    # SELECT * 라 옛 파일에 남은 열 (#1173 이 지운 claimed_run_id) 이 섞인다 — 필드 이름만 취한다
    found = {k: row[k] for k in PendingAsk.__dataclass_fields__}
    return PendingAsk(
        **found | {"kind": ResourceKind(found["kind"]), "status": AskStatus(found["status"])}
    )


def _rule(row: sqlite3.Row) -> Rule:
    return Rule(
        rule_id=row["rule_id"],
        agent=row["agent"],
        kind=ResourceKind(row["kind"]),
        target=row["target"],
        mode=Mode(row["mode"]) if row["mode"] else None,
        effect=Effect(row["effect"]),
        decided_by=row["decided_by"],
        requested_by=row["requested_by"],
        reason=row["reason"],
        created_at=row["created_at"],
        expires_at=row["expires_at"],
        lifted_at=row["lifted_at"],
    )


__all__ = [
    "AccessStore",
    "Identity",
    "InMemoryAccessStore",
    "SqliteAccessStore",
    "Ticket",
    "VerifiedTicket",
]
