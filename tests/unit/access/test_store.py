"""The access store writes a change and its version together (#277 review)."""

from __future__ import annotations

import sqlite3

import pytest
from structlog.testing import capture_logs

from aaestro.access.model import Effect, ResourceKind, Rule
from aaestro.access.store import Identity, InMemoryAccessStore, SqliteAccessStore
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
