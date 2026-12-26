"""Session store contract — both implementations (#1163)."""

from __future__ import annotations

import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from aaestro.core.errors import AaestroError, ErrorCode
from aaestro.orchestrator.sessions import (
    IgnoreCause,
    InMemorySessionStore,
    SessionCreator,
    SessionRecord,
    SessionStatus,
    SqliteSessionStore,
    TurnRole,
    TurnState,
)
from tests.fixtures.sqlite_faults import (
    check_broken_is_permanent,
    check_locked_is_retryable,
    drop_tables,
)
from tests.unit.orchestrator.test_runstore import both_at_once, meeting


def session(session_id: str = "sess-1", **overrides) -> SessionRecord:
    base = {
        "session_id": session_id,
        "owner": "alice",
        "created_by": SessionCreator.OPERATOR,
        "target": {"agent": "a1"},
        "created_at": 1.0,
        "last_activity": 1.0,
    }
    return SessionRecord(**{**base, **overrides})


class Clock:
    def __init__(self) -> None:
        self.now = 10.0

    def __call__(self) -> float:
        self.now += 1.0
        return self.now


@pytest.fixture(params=["memory", "sqlite"])
def store(request, tmp_path):
    """두 구현이 같은 계약을 지키는지 — 하나만 검증하면 갈라진다."""
    if request.param == "memory":
        yield InMemorySessionStore(clock=Clock())
        return
    opened = SqliteSessionStore(path=tmp_path / "sessions.db", clock=Clock())
    try:
        yield opened
    finally:
        opened.close()


# --- 세션 ------------------------------------------------------------------------


def test_create_new_session_reads_back_equal(store):
    assert store.create(session(target={"graph": "g", "nested": [1]}))

    found = store.get("sess-1")
    assert found == session(target={"graph": "g", "nested": [1]})
    assert dict(found.target) == {"graph": "g", "nested": [1]}


def test_get_nested_target_mutated_by_caller_keeps_the_stored_value(store):
    """sqlite 는 JSON 왕복이라 사본이 떨어진다 — 메모리 저장소도 같아야 한다."""
    target = {"a": {"role": "user"}}
    store.create(session(target=target))

    target["a"]["role"] = "changed-after-create"
    store.get("sess-1").target["a"]["role"] = "changed-after-get"
    store.list()[0].target["a"]["role"] = "changed-after-list"

    assert store.get("sess-1").target["a"] == {"role": "user"}


def test_create_existing_id_returns_false_and_keeps_the_first(store):
    assert store.create(session(owner="alice"))

    assert not store.create(session(owner="mallory"))
    assert store.get("sess-1").owner == "alice"


def test_get_unknown_session_returns_none(store):
    assert store.get("nope") is None


def test_create_invalid_session_id_raises_value_error(store):
    with pytest.raises(ValueError, match="session_id"):
        store.create(session(session_id=" padded"))


def test_create_target_not_json_serializable_raises_value_error_without_the_value(store):
    """sqlite 는 JSON 으로 저장한다 — 메모리 저장소도 같은 값만, 같은 예외로 거절한다."""
    with pytest.raises(ValueError, match="target") as caught:
        store.create(session(target={"secret-key": {1, 2}}))

    assert "secret-key" not in str(caught.value)
    assert caught.value.__cause__ is None
    assert store.get("sess-1") is None


def test_close_and_carry_target_not_json_serializable_raises_value_error(store):
    store.create(session("s-old"))

    with pytest.raises(ValueError, match="target"):
        store.close_and_carry("s-old", session("s-new", target={"x": object()}), now=9.0)
    assert store.get("s-old").status == SessionStatus.OPEN


def test_list_filters_by_owner_and_status_in_creation_order(store):
    store.create(session("s-b", created_at=2.0))
    store.create(session("s-a", created_at=3.0))
    store.create(session("s-c", owner="bob", created_at=1.0, status=SessionStatus.CLOSED))

    assert [s.session_id for s in store.list()] == ["s-c", "s-b", "s-a"]
    assert [s.session_id for s in store.list(owner="alice")] == ["s-b", "s-a"]
    assert [s.session_id for s in store.list(status=SessionStatus.CLOSED)] == ["s-c"]
    assert store.list(owner="bob", status=SessionStatus.OPEN) == []


# --- 턴 --------------------------------------------------------------------------


def test_append_turn_assigns_increasing_seq_and_touches_last_activity(store):
    store.create(session())

    first, created = store.append_turn("sess-1", TurnRole.USER, "hi", message_id="m1")
    second, _ = store.append_turn("sess-1", TurnRole.ASSISTANT, "hello", run_id="run-1")

    assert created
    assert (first.seq, second.seq) == (1, 2)
    assert (first.message_id, second.message_id) == ("m1", None)
    assert second.run_id == "run-1"
    assert store.get("sess-1").last_activity == second.at
    assert [t.text for t in store.turns("sess-1")] == ["hi", "hello"]
    assert [t.seq for t in store.turns("sess-1", after_seq=1)] == [2]


def test_append_turn_duplicate_message_id_returns_the_stored_turn(store):
    store.create(session())
    stored, _ = store.append_turn("sess-1", TurnRole.USER, "hi", message_id="m1")

    again, created = store.append_turn("sess-1", TurnRole.USER, "other", message_id="m1")

    assert not created
    assert again == stored
    assert len(store.turns("sess-1")) == 1


def test_append_turn_same_message_id_in_another_session_is_a_new_turn(store):
    store.create(session("s-1"))
    store.create(session("s-2"))
    store.append_turn("s-1", TurnRole.USER, "hi", message_id="m1")

    _, created = store.append_turn("s-2", TurnRole.USER, "hi", message_id="m1")

    assert created


def test_append_turn_unknown_session_returns_none(store):
    assert store.append_turn("nope", TurnRole.USER, "hi") is None


def test_append_turn_invalid_message_id_raises_value_error(store):
    store.create(session())

    with pytest.raises(ValueError, match="message_id"):
        store.append_turn("sess-1", TurnRole.USER, "hi", message_id="bad\nid")


def test_turns_in_state_delivering_spans_sessions_and_follows_the_conditional_update(store):
    """#1197 — 전달 중 steer 를 세션을 넘어 찾고, 확정은 delivering 일 때만 한 번 된다."""
    store.create(session("s-1"))
    store.create(session("s-2"))
    store.append_turn("s-2", TurnRole.STEER, "a", state=TurnState.DELIVERING)
    store.append_turn("s-1", TurnRole.STEER, "b", state=TurnState.DELIVERING)
    store.append_turn("s-1", TurnRole.STEER, "c", state=TurnState.STEERED)

    found = store.turns_in_state(TurnState.DELIVERING)
    assert [(t.session_id, t.seq, t.text) for t in found] == [("s-1", 1, "b"), ("s-2", 1, "a")]

    assert store.set_turn_state("s-1", 1, TurnState.STEERED, expect=TurnState.DELIVERING)
    assert not store.set_turn_state(
        "s-1", 1, TurnState.IGNORED, expect=TurnState.DELIVERING, ignored_by=IgnoreCause.FOLLOWUP
    )
    assert store.turns("s-1")[0].state == TurnState.STEERED
    assert [t.session_id for t in store.turns_in_state(TurnState.DELIVERING)] == ["s-2"]


def test_queued_turns_and_sessions_with_queued_follow_turn_state(store):
    store.create(session("s-1"))
    store.create(session("s-2"))
    store.append_turn("s-1", TurnRole.USER, "a", state=TurnState.QUEUED)
    store.append_turn("s-1", TurnRole.USER, "b", state=TurnState.DONE)
    store.append_turn("s-1", TurnRole.USER, "c", state=TurnState.QUEUED)

    assert [t.text for t in store.queued_turns("s-1")] == ["a", "c"]
    assert store.sessions_with_queued() == ["s-1"]

    assert store.set_turn_state("s-1", 1, TurnState.SUBMITTED, run_id="run-1")
    assert store.set_turn_state(
        "s-1", 3, TurnState.IGNORED, expect=TurnState.QUEUED, ignored_by=IgnoreCause.SUBMISSION
    )
    assert store.queued_turns("s-1") == []
    assert store.sessions_with_queued() == []
    assert store.turns("s-1")[0].run_id == "run-1"


def test_set_turn_state_wrong_expect_or_unknown_seq_returns_false(store):
    store.create(session())
    store.append_turn("sess-1", TurnRole.USER, "a", state=TurnState.DONE, run_id="run-0")

    assert not store.set_turn_state("sess-1", 1, TurnState.SUBMITTED, expect=TurnState.QUEUED)
    assert not store.set_turn_state("sess-1", 2, TurnState.DONE)
    assert store.turns("sess-1")[0].state == TurnState.DONE
    # run_id 를 주지 않으면 그대로 둔다
    assert store.set_turn_state("sess-1", 1, TurnState.IGNORED, ignored_by=IgnoreCause.SUBMISSION)
    assert store.turns("sess-1")[0].run_id == "run-0"


def test_ignored_by_is_kept_with_the_turn_and_cleared_when_it_leaves_ignored(store):
    store.create(session())
    store.append_turn(
        "sess-1", TurnRole.USER, "a", state=TurnState.IGNORED, ignored_by=IgnoreCause.FOLLOWUP
    )
    store.append_turn("sess-1", TurnRole.USER, "b", state=TurnState.QUEUED)
    assert store.set_turn_state("sess-1", 2, TurnState.IGNORED, ignored_by=IgnoreCause.SUBMISSION)

    assert [t.ignored_by for t in store.turns("sess-1")] == [
        IgnoreCause.FOLLOWUP,
        IgnoreCause.SUBMISSION,
    ]
    assert store.set_turn_state("sess-1", 2, TurnState.QUEUED)
    assert store.turns("sess-1")[1].ignored_by is None


@pytest.mark.parametrize("state", [TurnState.IGNORED, TurnState.DONE])
def test_ignored_by_must_come_with_the_ignored_state_only(store, state):
    store.create(session())
    store.append_turn("sess-1", TurnRole.USER, "a", state=TurnState.QUEUED)
    # 사유 없는 ignored · ignored 아닌 사유는 저장 전에 거절 — 소비자가 실패와 의도를 가르지 못한다
    cause = None if state == TurnState.IGNORED else IgnoreCause.FOLLOWUP
    with pytest.raises(ValueError, match="ignored_by"):
        store.set_turn_state("sess-1", 1, state, ignored_by=cause)
    with pytest.raises(ValueError, match="ignored_by"):
        store.append_turn("sess-1", TurnRole.USER, "b", state=state, ignored_by=cause)
    assert store.turns("sess-1")[0].state == TurnState.QUEUED


def test_sqlite_ignored_by_survives_reopening(tmp_path):
    path = tmp_path / "sessions.db"
    first = SqliteSessionStore(path=path)
    first.create(session())
    first.append_turn(
        "sess-1", TurnRole.USER, "a", state=TurnState.IGNORED, ignored_by=IgnoreCause.FOLLOWUP
    )
    first.append_turn("sess-1", TurnRole.USER, "b", state=TurnState.QUEUED)
    first.close()

    second = SqliteSessionStore(path=path)
    try:
        assert second.close_session("sess-1", now=5.0)
        third = SqliteSessionStore(path=path)
        try:
            assert [t.ignored_by for t in third.turns("sess-1")] == [
                IgnoreCause.FOLLOWUP,
                IgnoreCause.SUBMISSION,
            ]
        finally:
            third.close()
    finally:
        second.close()


def test_sqlite_file_from_before_ignored_by_opens_and_reads_no_cause(tmp_path):
    path = tmp_path / "sessions.db"
    old = SqliteSessionStore(path=path)
    old.create(session())
    old.append_turn("sess-1", TurnRole.USER, "a", state=TurnState.QUEUED)
    old.close()
    with sqlite3.connect(path) as raw:
        raw.execute("ALTER TABLE session_turns DROP COLUMN ignored_by")
        raw.execute("UPDATE session_turns SET state = 'ignored'")

    reopened = SqliteSessionStore(path=path)
    try:
        # 옛 행은 사유를 모른다 — 실패로도 의도로도 읽지 않는다
        assert reopened.turns("sess-1")[0].ignored_by is None
        reopened.append_turn(
            "sess-1", TurnRole.USER, "b", state=TurnState.IGNORED, ignored_by=IgnoreCause.FOLLOWUP
        )
        assert reopened.turns("sess-1")[1].ignored_by == IgnoreCause.FOLLOWUP
    finally:
        reopened.close()


def test_sqlite_unknown_ignored_by_in_a_row_raises_permanent_stor_003(tmp_path):
    path = tmp_path / "sessions.db"
    store = SqliteSessionStore(path=path)
    try:
        store.create(session())
        store.append_turn(
            "sess-1", TurnRole.USER, "a", state=TurnState.IGNORED, ignored_by=IgnoreCause.FOLLOWUP
        )
        with sqlite3.connect(path) as raw:
            raw.execute("UPDATE session_turns SET ignored_by = 'secret-garbage'")

        with pytest.raises(AaestroError) as caught:
            store.turns("sess-1")
        assert (caught.value.code, caught.value.retryable) == (ErrorCode.STOR_003, False)
        assert "secret-garbage" not in str(caught.value)
    finally:
        store.close()


# --- active_run ------------------------------------------------------------------


def test_claim_active_open_idle_session_takes_it_once(store):
    store.create(session())

    assert store.claim_active("sess-1", "run-1", now=5.0)
    assert not store.claim_active("sess-1", "run-2", now=6.0)

    found = store.get("sess-1")
    assert (found.active_run, found.active_since) == ("run-1", 5.0)


def test_claim_active_closed_or_unknown_session_returns_false(store):
    store.create(session(status=SessionStatus.CLOSED))

    assert not store.claim_active("sess-1", "run-1", now=5.0)
    assert not store.claim_active("nope", "run-1", now=5.0)


def test_release_active_other_run_returns_false_and_keeps_the_claim(store):
    store.create(session())
    store.claim_active("sess-1", "run-1", now=5.0)

    assert not store.release_active("sess-1", "run-old")
    assert not store.release_active("sess-1", "")
    assert store.get("sess-1").active_run == "run-1"

    assert store.release_active("sess-1", "run-1")
    found = store.get("sess-1")
    assert (found.active_run, found.active_since) == ("", None)
    assert store.claim_active("sess-1", "run-2", now=7.0)


def test_two_threads_claiming_the_memory_store_take_it_once():
    store = InMemorySessionStore()
    store.create(session())
    meeting(store, "_sessions")

    taken = both_at_once(lambda: store.claim_active("sess-1", "run-1", now=5.0))

    assert sorted(taken) == [False, True]


def test_two_sqlite_connections_claiming_the_same_file_take_it_once(tmp_path):
    """다른 프로세스와 같다 — 프로세스 잠금이 아니라 SQL WHERE 가 지킨다."""
    path = tmp_path / "sessions.db"
    one, two = SqliteSessionStore(path=path), SqliteSessionStore(path=path)
    try:
        one.create(session())
        for attempt in range(20):
            gate = threading.Barrier(2)

            def claim(store, run_id, gate=gate):
                gate.wait()
                return store.claim_active("sess-1", run_id, now=5.0)

            with ThreadPoolExecutor(2) as pool:
                futures = [pool.submit(claim, one, "run-a"), pool.submit(claim, two, "run-b")]
                taken = [f.result() for f in futures]
            assert sorted(taken) == [False, True], attempt
            winner = "run-a" if taken[0] else "run-b"
            assert two.get("sess-1").active_run == winner
            assert one.release_active("sess-1", winner)
    finally:
        one.close()
        two.close()


# --- close_session · close_and_carry · set_summary --------------------------------


def test_close_session_open_session_closes_and_ignores_its_queued_turns(store):
    store.create(session("s-1"))
    store.create(session("s-2"))
    store.append_turn("s-1", TurnRole.USER, "a", state=TurnState.QUEUED)
    store.append_turn("s-1", TurnRole.USER, "b", state=TurnState.DONE)
    store.append_turn("s-1", TurnRole.USER, "c", state=TurnState.QUEUED)
    store.append_turn("s-2", TurnRole.USER, "d", state=TurnState.QUEUED)

    assert store.close_session("s-1", now=9.0)

    found = store.get("s-1")
    assert (found.status, found.closed_at) == (SessionStatus.CLOSED, 9.0)
    assert [t.state for t in store.turns("s-1")] == [
        TurnState.IGNORED,
        TurnState.DONE,
        TurnState.IGNORED,
    ]
    # 닫기가 접은 큐는 run 이 되지 못한 제출이다 — 끝난 턴은 사유가 없다
    assert [t.ignored_by for t in store.turns("s-1")] == [
        IgnoreCause.SUBMISSION,
        None,
        IgnoreCause.SUBMISSION,
    ]
    assert store.sessions_with_queued() == ["s-2"]


def test_close_session_not_open_or_unknown_returns_false_and_changes_nothing(store):
    store.create(session(status=SessionStatus.CLOSED, closed_at=3.0))
    store.append_turn("sess-1", TurnRole.USER, "a", state=TurnState.QUEUED)

    assert not store.close_session("sess-1", now=9.0)
    assert not store.close_session("nope", now=9.0)

    assert store.get("sess-1").closed_at == 3.0
    assert store.turns("sess-1")[0].state == TurnState.QUEUED


def test_close_and_carry_closes_the_old_and_links_the_new(store):
    store.create(session("s-old"))

    assert store.close_and_carry("s-old", session("s-new", carried_from="ignored"), now=9.0)

    old, new = store.get("s-old"), store.get("s-new")
    assert (old.status, old.closed_at) == (SessionStatus.CLOSED, 9.0)
    assert (new.status, new.carried_from) == (SessionStatus.OPEN, "s-old")


def test_close_and_carry_existing_new_id_changes_nothing(store):
    store.create(session("s-old"))
    store.create(session("s-new", owner="bob"))

    assert not store.close_and_carry("s-old", session("s-new"), now=9.0)

    assert store.get("s-old").status == SessionStatus.OPEN
    assert store.get("s-new").owner == "bob"


def test_close_and_carry_session_not_open_creates_nothing(store):
    store.create(session("s-old", status=SessionStatus.CLOSED))

    assert not store.close_and_carry("s-old", session("s-new"), now=9.0)
    assert not store.close_and_carry("nope", session("s-new"), now=9.0)
    assert store.get("s-new") is None


def test_set_summary_matching_expect_stores_summary_and_status(store):
    store.create(session(status=SessionStatus.CLOSED))

    assert not store.set_summary("sess-1", "s", SessionStatus.COMPACTED, expect=SessionStatus.OPEN)
    assert store.set_summary(
        "sess-1", "short", SessionStatus.COMPACTED, expect=SessionStatus.CLOSED
    )

    found = store.get("sess-1")
    assert (found.summary, found.status) == ("short", SessionStatus.COMPACTED)


def test_set_summary_non_summary_status_raises_value_error(store):
    store.create(session())

    with pytest.raises(ValueError, match="summary status"):
        store.set_summary("sess-1", "s", SessionStatus.CLOSED, expect=SessionStatus.OPEN)


# --- sqlite 오류 -----------------------------------------------------------------


def _calls(store: SqliteSessionStore) -> dict:
    return {
        "create": lambda s: s.create(session("s-x")),
        "get": lambda s: s.get("sess-1"),
        "list": lambda s: s.list(),
        "append_turn": lambda s: s.append_turn("sess-1", TurnRole.USER, "hi"),
        "turns": lambda s: s.turns("sess-1"),
        "queued_turns": lambda s: s.queued_turns("sess-1"),
        "set_turn_state": lambda s: s.set_turn_state("sess-1", 1, TurnState.DONE),
        "sessions_with_queued": lambda s: s.sessions_with_queued(),
        "turns_in_state": lambda s: s.turns_in_state(TurnState.DELIVERING),
        "claim_active": lambda s: s.claim_active("sess-1", "run-1", now=1.0),
        "release_active": lambda s: s.release_active("sess-1", "run-1"),
        "close_session": lambda s: s.close_session("sess-1", now=1.0),
        "close_and_carry": lambda s: s.close_and_carry("sess-1", session("s-y"), now=1.0),
        "set_summary": lambda s: s.set_summary(
            "sess-1", "x", SessionStatus.COMPACTED, expect=SessionStatus.OPEN
        ),
    }


def test_sqlite_methods_on_a_locked_database_raise_retryable_stor_003(tmp_path):
    path = tmp_path / "sessions.db"
    store = SqliteSessionStore(path=path)
    try:
        store.create(session())
        check_locked_is_retryable(store, store._conn, path, _calls(store))  # noqa: SLF001
    finally:
        store.close()


def test_sqlite_methods_on_a_broken_schema_raise_permanent_stor_003(tmp_path):
    path = tmp_path / "sessions.db"
    store = SqliteSessionStore(path=path)
    try:
        drop_tables(path, ("sessions", "session_turns"))
        check_broken_is_permanent(store, _calls(store))
    finally:
        store.close()


def test_sqlite_malformed_row_raises_permanent_stor_003_without_the_value(tmp_path):
    path = tmp_path / "sessions.db"
    store = SqliteSessionStore(path=path)
    try:
        store.create(session())
        with sqlite3.connect(path) as raw:
            raw.execute("UPDATE sessions SET status = 'secret-garbage'")

        with pytest.raises(AaestroError) as caught:
            store.get("sess-1")
        assert (caught.value.code, caught.value.retryable) == (ErrorCode.STOR_003, False)
        assert "secret-garbage" not in str(caught.value)
        assert "secret-garbage" not in str(caught.value.details)
    finally:
        store.close()


def test_sqlite_error_details_drop_a_session_id_that_is_not_an_identifier(tmp_path):
    """검증 전 호출자 값 — 식별자 규칙을 지난 session_id 만 details 에 남는다."""
    path = tmp_path / "sessions.db"
    store = SqliteSessionStore(path=path)
    try:
        drop_tables(path, ("sessions", "session_turns"))

        with pytest.raises(AaestroError) as bad:
            store.get("bad\nsecret-value")
        with pytest.raises(AaestroError) as good:
            store.get("sess-1")

        assert "session_id" not in bad.value.details
        assert "secret-value" not in str(bad.value.details)
        assert good.value.details["session_id"] == "sess-1"
    finally:
        store.close()


def test_sqlite_store_on_an_unopenable_path_raises_stor_003(tmp_path):
    with pytest.raises(AaestroError) as caught:
        SqliteSessionStore(path=tmp_path / "missing" / "sessions.db")
    assert caught.value.code == ErrorCode.STOR_003
