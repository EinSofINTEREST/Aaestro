"""The access store writes a change and its version together (#277 review)."""

from __future__ import annotations

import sqlite3

import pytest
from structlog.testing import capture_logs

from aaestro.access.model import Effect, ResourceKind, Rule
from aaestro.access.store import (
    _SCHEMA,
    _VERIFIED_TABLE,
    Identity,
    InMemoryAccessStore,
    SqliteAccessStore,
    Ticket,
    VerifiedTicket,
)
from aaestro.core.errors import AaestroError, ErrorCode


def rule(rule_id: str = "rule-1") -> Rule:
    return Rule(
        rule_id=rule_id,
        agent="worker",
        kind=ResourceKind.EGRESS,
        target="api.example.com",
        effect=Effect.DENY,
        decided_by="operator",
        reason="r",
        created_at=1.0,
    )


@pytest.fixture(params=["memory", "sqlite"])
def store(request, tmp_path):
    if request.param == "memory":
        return InMemoryAccessStore()
    return SqliteAccessStore(path=tmp_path / "access.db")


def test_every_rule_write_moves_the_version(store):
    first = store.put_rule(rule("rule-1"))
    second = store.put_rule(rule("rule-2"))

    assert (first, second) == (1, 2)
    assert store.version() == 2


def test_revoking_identities_moves_the_version_only_when_something_was_revoked(store):
    store.put_identity(Identity("h", "worker", "dep-1", issued_at=1.0))

    assert store.revoke_identities("dep-none", at=2.0) == 0
    assert store.version() == 0
    assert store.revoke_identities("dep-1", at=2.0) == 1
    assert store.version() == 1


def verified(ticket: str = "t", *, callee: str = "c", expires_at: float = 10.0):
    return VerifiedTicket(
        callee_hash=callee, ticket_hash=ticket, caller_hash="h", expires_at=expires_at
    )


def test_a_verification_is_kept_per_callee_without_moving_the_version(store):
    """응답 전달의 확인 기록 (#372) — 판정이 아니라 버전 (캐시 무효화) 을 건드리지 않는다."""
    store.put_verified(verified(), now=1.0)

    assert store.verified("c", "t") == verified()
    assert store.verified("other-callee", "t") is None, "다른 피호출자의 확인은 쓰지 못한다"
    assert store.verified("c", "unknown") is None
    assert store.version() == 0


def test_reverifying_keeps_the_later_expiry_and_expired_records_are_dropped(store):
    store.put_verified(verified(expires_at=10.0), now=1.0)
    store.put_verified(verified(expires_at=5.0), now=1.0)
    found = store.verified("c", "t")
    assert found is not None and found.expires_at == 10.0

    store.put_verified(verified("t2", expires_at=30.0), now=20.0)

    assert store.verified("c", "t") is None, "만료된 기록은 다음 쓰기에서 지워진다"
    assert store.verified("c", "t2") is not None


def test_a_store_from_before_verified_tickets_opens_and_records(tmp_path):
    """#372 이전 파일에는 verified_tickets 표가 없다 — 열 때 만들고 기존 기록은 그대로다."""
    path = tmp_path / "access.db"
    before = _SCHEMA.replace(_VERIFIED_TABLE, "")
    assert before != _SCHEMA
    with sqlite3.connect(path) as conn:
        conn.executescript(before)
        conn.execute("INSERT INTO identities VALUES ('h', 'planner', 'dep-0', 1.0, NULL, 'g')")

    store = SqliteAccessStore(path=path)
    store.put_verified(verified(), now=1.0)

    assert store.verified("c", "t") == verified()
    found = store.identity("h")
    assert found is not None and (found.agent, found.graph) == ("planner", "g")


def test_a_rule_whose_version_cannot_be_written_is_not_kept(tmp_path):
    """기록만 남고 버전이 그대로면 재시작한 레지스트리가 알림을 내지 않는다 — 둘 다 아니면 없다."""
    path = tmp_path / "access.db"
    store = SqliteAccessStore(path=path)
    store.version()  # 스키마를 만든다
    with sqlite3.connect(path) as conn:
        conn.execute("DELETE FROM registry_version")

    with pytest.raises(AaestroError) as exc_info:
        store.put_rule(rule())

    assert exc_info.value.code == ErrorCode.STOR_003
    assert store.rule("rule-1") is None


class _FailingOn:
    """실제 연결을 감싸 지정한 문장만 BUSY 로 실패시킨다 — 잠금 경합을 기다리지 않고 재현한다."""

    def __init__(self, real: sqlite3.Connection, *statements: str) -> None:
        self._real, self._statements = real, statements

    def __getattr__(self, name):
        return getattr(self._real, name)

    def execute(self, sql, *args):
        if sql in self._statements:
            raise sqlite3.OperationalError("database is locked")
        return self._real.execute(sql, *args)


def test_a_failed_commit_rolls_back_and_leaves_the_connection_usable(tmp_path):
    """COMMIT 이 실패해도 트랜잭션을 닫는다 — 아니면 다음 BEGIN 이 늘 거절된다 (#798)."""
    store = SqliteAccessStore(path=tmp_path / "access.db")
    store.version()
    real = store._conn
    store._conn = _FailingOn(real, "COMMIT")  # type: ignore[assignment]

    with pytest.raises(AaestroError) as exc_info:
        store.put_rule(rule("rule-1"))

    assert exc_info.value.code == ErrorCode.STOR_003
    assert isinstance(exc_info.value.__cause__, sqlite3.OperationalError)
    assert not real.in_transaction
    store._conn = real
    store.put_rule(rule("rule-2"))
    assert store.rule("rule-1") is None
    assert store.rule("rule-2") is not None


def test_a_failed_rollback_discards_the_connection_and_the_next_write_reopens(tmp_path):
    """ROLLBACK 도 실패하면 연결이 트랜잭션 안에 갇힌다 — 버리고 다음 사용이 다시 연다 (#798)."""
    store = SqliteAccessStore(path=tmp_path / "access.db")
    store.version()
    stuck = store._conn
    store._conn = _FailingOn(stuck, "COMMIT", "ROLLBACK")  # type: ignore[assignment]

    with capture_logs() as logs, pytest.raises(AaestroError) as exc_info:
        store.put_rule(rule("rule-1"))

    assert exc_info.value.code == ErrorCode.STOR_003
    assert str(exc_info.value.__cause__) == "database is locked"
    assert [e["error_code"] for e in logs if e["log_level"] == "warning"] == [ErrorCode.STOR_003]
    store.put_rule(rule("rule-2"))  # 손으로 치우지 않는다 — 저장소가 새 연결을 연다
    assert store.rule("rule-1") is None
    assert store.rule("rule-2") is not None


def test_a_failed_rollback_keeps_a_non_storage_error_as_it_was(tmp_path):
    """본문의 예외는 그대로 간다 — ROLLBACK 실패가 그 __context__ 를 덮지 않는다."""
    store = SqliteAccessStore(path=tmp_path / "access.db")
    store.version()
    store._conn = _FailingOn(store._conn, "ROLLBACK")  # type: ignore[assignment]
    body = RuntimeError("body")

    with pytest.raises(RuntimeError) as exc_info, store._transaction():
        raise body

    assert exc_info.value is body
    assert body.__context__ is None


def test_a_failed_begin_is_a_typed_storage_error(tmp_path):
    store = SqliteAccessStore(path=tmp_path / "access.db")
    store.version()
    real = store._conn
    store._conn = _FailingOn(real, "BEGIN IMMEDIATE")  # type: ignore[assignment]

    with pytest.raises(AaestroError) as exc_info:
        store.put_rule(rule())

    assert exc_info.value.code == ErrorCode.STOR_003
    store._conn = real
    store.put_rule(rule())


# --- sqlite 실패는 모든 공개 메서드에서 STOR_003 으로 바뀐다 (#823) ---------------------------

IDENTITY = Identity(
    credential_hash="h", agent="worker", deployment_id="d", issued_at=1.0, graph="g"
)
TICKET = Ticket(
    ticket_hash="t", caller_hash="h", caller="a", callee="b", issued_at=1.0, expires_at=2.0
)

STORE_CALLS = {
    "put_identity": lambda s: s.put_identity(IDENTITY),
    "identity": lambda s: s.identity("h"),
    "revoke_identities": lambda s: s.revoke_identities("d", 1.0),
    "put_rule": lambda s: s.put_rule(rule()),
    "rule": lambda s: s.rule("rule-1"),
    "rules": lambda s: s.rules("worker"),
    "live_graphs": lambda s: s.live_graphs("worker"),
    "put_verified": lambda s: s.put_verified(verified(), 1.0),
    "verified": lambda s: s.verified("c", "t"),
    "put_ticket": lambda s: s.put_ticket(TICKET),
    "ticket": lambda s: s.ticket("t"),
    "touch": lambda s: s.touch(),
    "version": lambda s: s.version(),
}


@pytest.fixture
def locked(tmp_path):
    """다른 연결이 배타 잠금을 쥔 저장소 — 기다리지 않고 바로 `database is locked` 가 난다."""
    path = tmp_path / "access.db"
    opened = SqliteAccessStore(path=path)
    opened.version()  # 스키마를 만들고 연결을 연다
    opened._conn.execute("PRAGMA busy_timeout = 0")
    holder = sqlite3.connect(path)
    holder.execute("BEGIN EXCLUSIVE")
    try:
        yield opened
    finally:
        holder.rollback()
        holder.close()


@pytest.fixture
def without_tables(tmp_path):
    """스키마가 깨진 저장소 — 다시 걸어도 같은 영구 실패."""
    path = tmp_path / "access.db"
    opened = SqliteAccessStore(path=path)
    opened.version()
    with sqlite3.connect(path) as conn:
        for table in ("identities", "rules", "tickets", "verified_tickets", "registry_version"):
            conn.execute(f"DROP TABLE {table}")
    return opened


@pytest.mark.parametrize("method", STORE_CALLS)
def test_a_locked_database_is_a_retryable_storage_error(locked, method):
    with pytest.raises(AaestroError) as exc_info:
        STORE_CALLS[method](locked)

    assert isinstance(exc_info.value.__cause__, sqlite3.OperationalError)
    assert "locked" in str(exc_info.value.__cause__)
    assert (exc_info.value.code, exc_info.value.retryable) == (ErrorCode.STOR_003, True)


@pytest.mark.parametrize("method", STORE_CALLS)
def test_a_broken_schema_is_a_permanent_storage_error(without_tables, method):
    with pytest.raises(AaestroError) as exc_info:
        STORE_CALLS[method](without_tables)

    assert isinstance(exc_info.value.__cause__, sqlite3.OperationalError)
    assert (exc_info.value.code, exc_info.value.retryable) == (ErrorCode.STOR_003, False)


def test_a_store_that_cannot_be_opened_is_a_permanent_storage_error(tmp_path):
    store = SqliteAccessStore(path=tmp_path / "missing" / "access.db")

    with pytest.raises(AaestroError) as exc_info:
        store.version()

    assert isinstance(exc_info.value.__cause__, sqlite3.OperationalError)
    assert (exc_info.value.code, exc_info.value.retryable) == (ErrorCode.STOR_003, False)


def test_a_lock_while_opening_is_retryable_and_leaves_no_half_opened_connection(
    tmp_path, monkeypatch
):
    """열 때의 잠금은 재시도 가능이고, 풀린 뒤 같은 인스턴스의 재호출이 성공한다 (#823)."""
    path = tmp_path / "access.db"
    holder = sqlite3.connect(path)  # 패치 전에 연다
    holder.execute("BEGIN EXCLUSIVE")
    real_connect = sqlite3.connect
    monkeypatch.setattr(
        sqlite3, "connect", lambda *a, **kw: real_connect(*a, **{**kw, "timeout": 0})
    )
    store = SqliteAccessStore(path=path)

    with pytest.raises(AaestroError) as exc_info:
        store.version()

    assert isinstance(exc_info.value.__cause__, sqlite3.OperationalError)
    assert (exc_info.value.code, exc_info.value.retryable) == (ErrorCode.STOR_003, True)
    holder.rollback()
    holder.close()
    assert store.version() == 0
