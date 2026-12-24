"""Signed-up accounts and one-use invite codes (#1104)."""

from __future__ import annotations

import contextlib
import sqlite3
import threading
from typing import TYPE_CHECKING

import pytest

from aaestro.core.errors import AaestroError, ErrorCode
from aaestro.orchestrator.accounts import (
    MAX_INVITE_TTL_S,
    SignupOutcome,
    SqliteAccountStore,
)
from aaestro.orchestrator.owners import OPERATOR

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

HASH = "scrypt$16384$8$1$c2FsdA==$ZGlnZXN0ZGlnZXN0ZGlnZXN0"


class Clock:
    def __init__(self) -> None:
        self.now = 1_000_000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def store(tmp_path: Path, clock: Clock) -> SqliteAccountStore:
    return SqliteAccountStore(tmp_path / "accounts.db", clock=clock)


def test_create_with_a_fresh_code_returns_created_and_stores_the_account(store):
    code = store.issue_invite().code

    assert store.create("alice", HASH, code, max_accounts=10) is SignupOutcome.CREATED
    assert store.credentials("alice") == (HASH, 0)
    assert store.count() == 1


def test_create_used_expired_and_unknown_codes_return_the_same_invalid_code(store, clock):
    used = store.issue_invite().code
    store.create("alice", HASH, used, max_accounts=10)
    expired = store.issue_invite(ttl_s=60).code
    clock.now += 61

    outcomes = {
        store.create("bob", HASH, used, max_accounts=10),
        store.create("bob", HASH, expired, max_accounts=10),
        store.create("bob", HASH, "never-issued", max_accounts=10),
    }

    assert outcomes == {SignupOutcome.INVALID_CODE}
    assert store.credentials("bob") is None


def test_create_taken_name_does_not_spend_the_code(store):
    store.create("alice", HASH, store.issue_invite().code, max_accounts=10)
    code = store.issue_invite().code

    assert store.create("alice", HASH, code, max_accounts=10) is SignupOutcome.NAME_TAKEN
    assert store.create("bob", HASH, code, max_accounts=10) is SignupOutcome.CREATED


def test_create_reserved_name_is_taken_only_after_the_code_is_valid(store):
    code = store.issue_invite().code

    assert (
        store.create("root", HASH, "never-issued", max_accounts=10, reserved={"root"})
        is SignupOutcome.INVALID_CODE
    )
    assert (
        store.create("root", HASH, code, max_accounts=10, reserved={"root"})
        is SignupOutcome.NAME_TAKEN
    )
    assert store.create("bob", HASH, code, max_accounts=10) is SignupOutcome.CREATED


def test_create_at_the_account_limit_returns_limit_and_keeps_the_code(store):
    store.create("alice", HASH, store.issue_invite().code, max_accounts=1)
    code = store.issue_invite().code

    assert store.create("bob", HASH, code, max_accounts=1) is SignupOutcome.LIMIT
    assert store.count() == 1
    assert store.create("bob", HASH, code, max_accounts=2) is SignupOutcome.CREATED


def test_create_same_code_from_two_connections_creates_only_one(tmp_path, clock):
    path = tmp_path / "accounts.db"
    code = SqliteAccountStore(path, clock=clock).issue_invite().code
    stores = [SqliteAccountStore(path, clock=clock) for _ in range(2)]
    barrier = threading.Barrier(2)
    outcomes: list[SignupOutcome] = []

    def attempt(store: SqliteAccountStore, name: str) -> None:
        barrier.wait()
        outcomes.append(store.create(name, HASH, code, max_accounts=10))

    threads = [
        threading.Thread(target=attempt, args=(s, n))
        for s, n in zip(stores, ["alice", "bob"], strict=True)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert sorted(outcomes) == sorted([SignupOutcome.CREATED, SignupOutcome.INVALID_CODE])
    assert stores[0].count() == 1


def slow_lock(store: SqliteAccountStore, clock: Clock, waited_s: float) -> None:
    """잠금 · BEGIN IMMEDIATE 를 기다리는 동안 ``waited_s`` 가 흐른 것으로 만든다."""
    transaction = store._transaction

    @contextlib.contextmanager
    def after_waiting() -> Iterator[sqlite3.Connection]:
        clock.now += waited_s
        with transaction() as conn:
            yield conn

    store._transaction = after_waiting  # type: ignore[method-assign]


def test_create_code_expiring_while_waiting_for_the_lock_returns_invalid_code(store, clock):
    code = store.issue_invite(ttl_s=60).code
    slow_lock(store, clock, 61)

    assert store.create("alice", HASH, code, max_accounts=10) is SignupOutcome.INVALID_CODE
    # 거절은 아무것도 쓰지 않는다 — 계정도, 코드 소모도
    assert store.count() == 0
    with store._reading() as conn:
        assert conn.execute("SELECT used_at FROM invites").fetchall() == [(None,)]


def test_issue_invite_expiry_counts_from_the_recorded_time(store, clock):
    start = clock.now
    slow_lock(store, clock, 30)

    store.issue_invite(ttl_s=60)

    with store._reading() as conn:
        assert conn.execute("SELECT created_at, expires_at FROM invites").fetchall() == [
            (start + 30, start + 90)
        ]


@pytest.mark.parametrize("ttl_s", [0, -1, MAX_INVITE_TTL_S + 1])
def test_issue_invite_ttl_outside_thirty_days_raises(store, ttl_s):
    with pytest.raises(ValueError, match="30 days"):
        store.issue_invite(ttl_s=ttl_s)


def test_issue_invite_stores_only_the_hash(tmp_path, store):
    code = store.issue_invite().code

    raw = (tmp_path / "accounts.db").read_bytes()
    assert code.encode() not in raw
    assert len(code) >= 43  # 32 바이트 난수의 urlsafe base64


def test_store_errors_are_stor_003_without_values(tmp_path):
    (tmp_path / "dir.db").mkdir()
    store = SqliteAccountStore(tmp_path / "dir.db")

    with pytest.raises(AaestroError) as caught:
        store.count()

    assert caught.value.code == ErrorCode.STOR_003
    assert caught.value.details == {"path": str(tmp_path / "dir.db")}
    assert isinstance(caught.value.__cause__, sqlite3.Error)


def test_record_owner_keeps_the_first_owner(store):
    store.record_owner("agent", "01k", "alice")
    store.record_owner("agent", "01k", "bob")

    assert store.owner("agent", "01k") == "alice"


def test_record_owner_kinds_are_separate_keys(store):
    store.record_owner("agent", "01k", "alice")

    assert store.owner("graph", "01k") == OPERATOR


def test_owner_of_an_unrecorded_key_is_the_operator(store):
    assert store.owner("graph", "01never") == OPERATOR


@pytest.mark.parametrize("kind", ["run", "deployment", ""])
def test_owner_unknown_kind_raises_value_error(store, kind):
    with pytest.raises(ValueError, match="unknown owner kind"):
        store.record_owner(kind, "01k", "alice")
    with pytest.raises(ValueError, match="unknown owner kind"):
        store.owner(kind, "01k")


def test_owner_store_errors_are_stor_003(tmp_path):
    (tmp_path / "dir.db").mkdir()
    store = SqliteAccountStore(tmp_path / "dir.db")

    for call in (
        lambda: store.record_owner("agent", "01k", "alice"),
        lambda: store.owner("agent", "01k"),
        lambda: store.owned_keys("agent", "alice"),
        lambda: store.add_group_member("research", "alice"),
        lambda: store.is_group_member("research", "alice"),
        lambda: store.member_groups("alice"),
    ):
        with pytest.raises(AaestroError) as caught:
            call()
        assert caught.value.code == ErrorCode.STOR_003


def test_owned_keys_lists_only_that_owners_keys_of_that_kind(store):
    store.record_owner("agent", "01a", "alice")
    store.record_owner("agent", "01b", "bob")
    store.record_owner("graph", "01g", "alice")

    assert store.owned_keys("agent", "alice") == {"01a"}
    assert store.owned_keys("graph", "alice") == {"01g"}
    assert store.owned_keys("agent", "carol") == frozenset()


def test_group_members_are_per_group_and_adding_twice_is_harmless(store):
    store.add_group_member("research", "alice", "owner")
    store.add_group_member("research", "alice", "member")
    store.add_group_member("ops", "bob")

    assert store.is_group_member("research", "alice")
    assert not store.is_group_member("research", "bob")
    assert store.member_groups("alice") == {"research"}
    assert store.member_groups("carol") == frozenset()


def test_add_group_member_unknown_role_raises_value_error(store):
    with pytest.raises(ValueError, match="role"):
        store.add_group_member("research", "alice", "admin")
