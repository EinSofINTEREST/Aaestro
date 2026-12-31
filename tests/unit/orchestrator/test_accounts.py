"""Signed-up accounts and one-use invite codes (#1104)."""

from __future__ import annotations

import contextlib
import sqlite3
import threading
from dataclasses import dataclass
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
    from collections.abc import Callable, Iterator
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


MARKER = "corrupt-marker"
CORRUPTIONS = [
    pytest.param("session_epoch", MARKER, id="epoch-text"),
    pytest.param("session_epoch", 1.5, id="epoch-float"),
    pytest.param("session_epoch", float("inf"), id="epoch-inf"),
    pytest.param("session_epoch", b"1", id="epoch-blob"),
    pytest.param("session_epoch", None, id="epoch-null"),
    pytest.param("password_hash", MARKER.encode(), id="hash-blob"),
    pytest.param("status", MARKER, id="status-text"),
    pytest.param("status", b"active", id="status-blob"),
    pytest.param("status", None, id="status-null"),
    pytest.param("session_epoch_text", b"\xff1", id="epoch-bad-utf8"),
]


def corrupt_row(store: SqliteAccountStore, name: str, column: str, value: object) -> None:
    """저장소가 쓰지 않는 값을 다른 연결로 행에 넣는다 (#1255)."""
    with contextlib.closing(sqlite3.connect(store.path)) as conn, conn:
        if value is None:  # NOT NULL 제약이 막으므로 제약 없는 표로 바꾼다
            conn.executescript(
                "CREATE TABLE loose AS SELECT * FROM accounts;"
                "DROP TABLE accounts; ALTER TABLE loose RENAME TO accounts;"
            )
        sql = {
            "session_epoch": "UPDATE accounts SET session_epoch = ? WHERE name = ?",
            "password_hash": "UPDATE accounts SET password_hash = ? WHERE name = ?",
            "status": "UPDATE accounts SET status = ? WHERE name = ?",
            "session_epoch_text": (
                "UPDATE accounts SET session_epoch = CAST(? AS TEXT) WHERE name = ?"
            ),
        }[column]
        conn.execute(sql, (value, name))


def assert_no_value(err: BaseException) -> None:
    """원인 사슬 끝까지 행의 값이 없고, 사슬 자체가 없다 (#1259)."""
    assert (err.__cause__, err.__context__) == (None, None)
    seen: list[BaseException] = [err]
    for link in seen:
        seen += [n for n in (link.__cause__, link.__context__) if n and n not in seen]
        assert MARKER not in f"{link!s} {link!r} {getattr(link, 'details', '')}"


def assert_undecodable(call: Callable[[], object], message: str) -> None:
    with pytest.raises(AaestroError) as caught:
        call()

    err = caught.value
    assert (err.code, err.retryable, err.message) == (ErrorCode.STOR_003, False, message)
    assert_no_value(err)


@dataclass(frozen=True)
class BadText:
    """UTF-8 이 아닌 바이트를 TEXT 로 저장한다."""

    raw: bytes = b"\xff" + MARKER.encode()


def damage(store: SqliteAccountStore, table: str, column: str, value: object) -> None:
    """제약 · affinity 가 값을 바꾸지 않게 제약 없는 표로 바꾼 뒤 모든 행의 한 열을 덮는다."""
    with contextlib.closing(sqlite3.connect(store.path)) as conn, conn:
        if value is None or isinstance(value, int | float):
            conn.executescript(
                f"CREATE TABLE loose AS SELECT * FROM {table};"  # noqa: S608 — 테스트 상수
                f"DROP TABLE {table}; ALTER TABLE loose RENAME TO {table};"
            )
        bad = isinstance(value, BadText)
        slot = "CAST(? AS TEXT)" if bad else "?"
        sql = f"UPDATE {table} SET {column} = {slot}"  # noqa: S608 — 테스트 상수
        conn.execute(sql, (value.raw if bad else value,))


def dump(store: SqliteAccountStore, table: str) -> bytes:
    with contextlib.closing(sqlite3.connect(store.path)) as conn:
        conn.text_factory = bytes
        return repr(conn.execute(f"SELECT * FROM {table}").fetchall()).encode()  # noqa: S608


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


@pytest.mark.parametrize(("column", "value"), CORRUPTIONS)
def test_reads_of_a_corrupted_row_raise_stor_003_without_the_value(store, column, value):
    store.create("alice", HASH, store.issue_invite().code, max_accounts=10)
    corrupt_row(store, "alice", column, value)
    reads = [store.credentials]
    if column != "password_hash":
        reads.append(store.session_epoch)

    for read in reads:
        with pytest.raises(AaestroError) as caught:
            read("alice")

        err = caught.value
        assert (err.code, err.retryable) == (ErrorCode.STOR_003, False)
        assert_no_value(err)


@pytest.mark.parametrize("value", [MARKER, 1.5, b"1"], ids=["text", "float", "blob"])
@pytest.mark.parametrize("status", ["active", "inactive"])
def test_set_status_on_a_corrupted_row_raises_and_changes_nothing(store, value, status):
    store.create("alice", HASH, store.issue_invite().code, max_accounts=10)
    corrupt_row(store, "alice", "session_epoch", value)

    with pytest.raises(AaestroError) as caught:
        store.set_status("alice", status)

    assert caught.value.code == ErrorCode.STOR_003
    with contextlib.closing(sqlite3.connect(store.path)) as conn:
        row = conn.execute("SELECT status, session_epoch FROM accounts").fetchone()
    assert row == ("active", value)


def test_reads_of_an_inactive_account_with_a_corrupted_hash_return_none(store):
    store.create("alice", HASH, store.issue_invite().code, max_accounts=10)
    store.set_status("alice", "inactive")
    corrupt_row(store, "alice", "password_hash", b"x")

    assert (store.credentials("alice"), store.session_epoch("alice")) == (None, None)


# --- 손상된 상한 · 운영자 키 · 초대 · 소유 행 (#1259) ------------------------------------

LIMITS_MESSAGE = "account limits could not be decoded"
INVITE_MESSAGE = "invite row could not be decoded"
ACCOUNT_MESSAGE = "account row could not be decoded"
UNREADABLE_LIMITS = [
    pytest.param(MARKER, id="not-json"),
    pytest.param(f'"{MARKER}"', id="not-object"),
    pytest.param('{"a":' * 100_000, id="too-deep"),
    pytest.param(b"{}", id="blob"),
    pytest.param(BadText(), id="bad-utf8"),
    pytest.param(5, id="number"),
    pytest.param(None, id="null"),
]
INVALID_LIMITS = [  # JSON 객체이지만 상한이 아니다
    pytest.param('{"agents": true}', id="bool-count"),
    pytest.param('{"agents": "3"}', id="string-count"),
    pytest.param('{"agents": 1.0}', id="float-count"),
    pytest.param(f'{{"cpu": "{MARKER}"}}', id="bad-cpu"),
    pytest.param(f'{{"{MARKER}": 1}}', id="unknown-key"),
]
BAD_OPERATOR_KEYS = [
    pytest.param(MARKER, id="text"),
    pytest.param("", id="empty"),
    pytest.param(b"0", id="blob"),
    pytest.param(2, id="two"),
    pytest.param(-1, id="negative"),
    pytest.param(0.5, id="float"),
    pytest.param(None, id="null"),
    pytest.param(BadText(), id="bad-utf8"),
]


def with_limits(store: SqliteAccountStore) -> None:
    store.create("alice", HASH, store.issue_invite().code, max_accounts=10)
    store.set_limits("alice", {"agents": 3}, operator_key=False)


@pytest.mark.parametrize("value", UNREADABLE_LIMITS)
def test_reads_of_unreadable_limits_raise_stor_003(store, value):
    with_limits(store)
    damage(store, "account_limits", "limits", value)

    for read in (store.limit_overrides, store.user_limits, store.operator_key_allowed):
        assert_undecodable(lambda read=read: read("alice"), LIMITS_MESSAGE)


@pytest.mark.parametrize("value", INVALID_LIMITS)
def test_user_limits_of_invalid_values_raise_stor_003(store, value):
    with_limits(store)
    damage(store, "account_limits", "limits", value)

    assert_undecodable(lambda: store.user_limits("alice"), LIMITS_MESSAGE)


@pytest.mark.parametrize("value", BAD_OPERATOR_KEYS)
def test_damaged_operator_key_raises_but_limits_stay_readable(store, value):
    with_limits(store)
    damage(store, "account_limits", "operator_key", value)

    for read in (store.limit_overrides, store.operator_key_allowed):
        assert_undecodable(lambda read=read: read("alice"), LIMITS_MESSAGE)
    # 재부착이 기동 때 읽는다 — 무관한 열의 손상이 기동을 막지 않는다
    assert store.user_limits("alice").agents == 3


INVITE_DAMAGE = [
    *(
        pytest.param(column, value, id=f"{column}-{kind}")
        for column in ("created_at", "expires_at", "used_at", "revoked_at")
        for kind, value in (
            ("text", MARKER),
            ("blob", MARKER.encode()),
            ("inf", float("inf")),
            ("bad-utf8", BadText()),
        )
    ),
    pytest.param("created_at", None, id="created_at-null"),
    pytest.param("expires_at", None, id="expires_at-null"),
    pytest.param("used_by", MARKER.encode(), id="used_by-blob"),
    pytest.param("used_by", BadText(), id="used_by-bad-utf8"),
    pytest.param("id", MARKER.encode(), id="id-blob"),
    pytest.param("id", BadText(), id="id-bad-utf8"),
]


@pytest.mark.parametrize(("column", "value"), INVITE_DAMAGE)
def test_damaged_invite_raises_and_writes_nothing(store, column, value):
    invite = store.issue_invite()
    damage(store, "invites", column, value)
    before = dump(store, "invites")
    calls = [store.list_invites]
    if column in ("expires_at", "used_at", "revoked_at"):
        calls.append(lambda: store.revoke_invite(invite.id))
    if column == "expires_at":
        calls.append(lambda: store.create("alice", HASH, invite.code, max_accounts=10))

    for call in calls:
        assert_undecodable(call, INVITE_MESSAGE)
    assert dump(store, "invites") == before
    assert store.count() == 0


DAMAGED_LISTING = [
    pytest.param("name", MARKER.encode(), id="name-blob"),
    pytest.param("name", b"alice", id="name-utf8-blob"),
    pytest.param("name", BadText(), id="name-bad-utf8"),
    pytest.param("name", None, id="name-null"),
    pytest.param("status", MARKER, id="status-unknown"),
    pytest.param("status", b"active", id="status-utf8-blob"),
    pytest.param("status", BadText(), id="status-bad-utf8"),
    pytest.param("status", None, id="status-null"),
    pytest.param("created_at", MARKER, id="created_at-text"),
    pytest.param("created_at", MARKER.encode(), id="created_at-blob"),
    pytest.param("created_at", BadText(), id="created_at-bad-utf8"),
    pytest.param("created_at", None, id="created_at-null"),
    pytest.param("created_at", float("inf"), id="created_at-inf"),
]


@pytest.mark.parametrize(("column", "value"), DAMAGED_LISTING)
def test_list_accounts_marks_only_the_damaged_row(store, clock, column, value):
    store.create("alice", HASH, store.issue_invite().code, max_accounts=10)
    damage(store, "accounts", column, value)  # 모든 행을 덮으므로 bob 은 뒤에 만든다
    store.create("bob", HASH, store.issue_invite().code, max_accounts=10)

    rows = store.list_accounts()

    healthy = {"name": "bob", "status": "active", "created_at": clock.now, "damaged": False}
    assert healthy in rows
    rows.remove(healthy)
    whole = {"name": "alice", "status": "active", "created_at": clock.now}
    assert rows == [{**whole, column: None, "damaged": True}]


def test_exists_matches_only_the_stored_name(store):
    store.create("alice", HASH, store.issue_invite().code, max_accounts=10)

    assert (store.exists("alice"), store.exists("bob")) == (True, False)


@pytest.mark.parametrize("value", [MARKER.encode(), BadText()], ids=["blob", "bad-utf8"])
@pytest.mark.parametrize(
    ("table", "column", "read"),
    [
        ("owners", "owner", lambda s: s.recorded_owner("agent", "01a")),
        ("owners", "key", lambda s: s.owned_keys("agent", "alice")),
        ("group_members", "group_key", lambda s: s.member_groups("alice")),
        ("external_approvals", "fingerprint", lambda s: s.external_approval("01a")),
    ],
    ids=["owner", "owned-key", "group", "fingerprint"],
)
def test_damaged_text_column_raises_stor_003(store, table, column, read, value):
    store.create("alice", HASH, store.issue_invite().code, max_accounts=10)
    store.record_owner("agent", "01a", "alice")
    store.add_group_member("research", "alice")
    store.approve_external("01a", "print", [], "operator")
    damage(store, table, column, value)

    assert_undecodable(lambda: read(store), ACCOUNT_MESSAGE)
