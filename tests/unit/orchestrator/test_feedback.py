"""Feedback store tests — both implementations share one contract."""

from __future__ import annotations

import sqlite3
import threading

import pytest

from aaestro.core.errors import AaestroError, ErrorCode
from aaestro.orchestrator.feedback import (
    InMemoryFeedbackStore,
    Rating,
    SqliteFeedbackStore,
)
from tests.fixtures.sqlite_faults import (
    check_broken_is_permanent,
    check_locked_is_retryable,
    drop_tables,
)


@pytest.fixture(params=["memory", "sqlite"])
def store(request, tmp_path):
    if request.param == "memory":
        yield InMemoryFeedbackStore()
        return
    s = SqliteFeedbackStore(path=tmp_path / "runs.db")
    yield s
    s.close()


def _rating(value="up", comment=None, by="alice", at=1.0):
    return Rating(value, by, at, comment)


def test_create_existing_run_returns_false_and_keeps_record(store):
    assert store.create("r1", "g1", 100.0, 1.0, ())
    assert not store.create("r1", "g2", 999.0, 2.0, ())
    record = store.get("r1")
    assert (record.graph, record.expires_at, record.created_at) == ("g1", 100.0, 1.0)


def test_set_signals_and_add_rating_missing_run_return_false_without_rows(store):
    assert not store.set_signals("nope", {"a": 1})
    assert store.add_rating("nope", _rating()) is None
    assert store.get("nope") is None
    assert store.list(limit=10) == []


def test_add_rating_twice_keeps_both_in_order(store):
    store.create("r1", "g", 100.0, 1.0, ())
    first = store.add_rating("r1", _rating("up", "first"))
    second = store.add_rating("r1", _rating("down", "second", by="bob"))
    record = store.get("r1")
    # 돌려준 seq 는 그 쓰기의 것이다 — 같은 트랜잭션에서 올린 값
    assert first is not None and second == record.seq > first
    assert [(r.rating, r.comment, r.by) for r in record.ratings] == [
        ("up", "first", "alice"),
        ("down", "second", "bob"),
    ]


def test_set_signals_stores_dict(store):
    store.create("r1", "g", 100.0, 1.0, ())
    assert store.set_signals("r1", {"retries": 2, "nested": {"x": [1]}})
    assert store.get("r1").signals == {"retries": 2, "nested": {"x": [1]}}


def test_list_after_seq_returns_newer_in_order_and_resurfaces_late_rating(store):
    store.create("r1", "g", 100.0, 1.0, ())
    store.create("r2", "g", 100.0, 1.0, ())
    first = store.list(limit=10)
    assert [r.run_id for r in first] == ["r1", "r2"]
    seen = first[-1].seq
    assert store.list(after_seq=seen, limit=10) == []
    store.add_rating("r1", _rating())
    again = store.list(after_seq=seen, limit=10)
    assert [r.run_id for r in again] == ["r1"]
    assert again[0].seq > seen


def test_list_filters_and_limit(store):
    for run_id, graph in (("r1", "ga"), ("r2", "gb"), ("r3", "ga")):
        store.create(run_id, graph, 100.0, 1.0, ())
    store.add_rating("r1", _rating("down"))
    store.add_rating("r3", _rating("up"))
    assert [r.run_id for r in store.list(graph="ga", limit=10)] == ["r1", "r3"]
    assert [r.run_id for r in store.list(rating="down", limit=10)] == ["r1"]
    assert len(store.list(limit=2)) == 2


def test_purge_removes_expired_except_keep_and_unexpired(store):
    store.create("old", "g", 10.0, 1.0, ())
    store.create("kept", "g", 10.0, 1.0, ())
    store.create("fresh", "g", 500.0, 1.0, ())
    store.add_rating("old", _rating())
    assert store.purge(100.0, keep={"kept"}) == 1
    assert store.get("old") is None
    assert store.get("kept") is not None
    assert store.get("fresh") is not None


def test_seq_stays_monotonic_after_purge_removes_latest(store):
    store.create("a", "g", 10.0, 1.0, ())
    store.create("b", "g", 10.0, 1.0, ())
    top = store.get("b").seq
    store.purge(100.0, keep=set())
    store.create("c", "g", 500.0, 2.0, ())
    assert store.get("c").seq > top


def test_repr_hides_comment(store):
    store.create("r1", "g", 100.0, 1.0, ())
    store.add_rating("r1", _rating(comment="SECRET-BODY"))
    record = store.get("r1")
    assert "SECRET-BODY" not in repr(record.ratings[0])
    assert "SECRET-BODY" not in repr(record)


def test_sqlite_reopen_keeps_records_and_seq_continues(tmp_path):
    path = tmp_path / "runs.db"
    first = SqliteFeedbackStore(path=path)
    first.create("r1", "g", 100.0, 1.0, ())
    first.set_signals("r1", {"k": 1})
    first.add_rating("r1", _rating(comment="c"))
    before = first.get("r1")
    first.close()
    second = SqliteFeedbackStore(path=path)
    try:
        assert second.get("r1") == before
        second.create("r2", "g", 100.0, 2.0, ())
        assert second.get("r2").seq > before.seq
    finally:
        second.close()


def test_sqlite_concurrent_create_from_two_connections_has_one_winner(tmp_path):
    path = tmp_path / "runs.db"
    a, b = SqliteFeedbackStore(path=path), SqliteFeedbackStore(path=path)
    barrier = threading.Barrier(2)
    results: list[bool] = []

    def race(s):
        barrier.wait()
        results.append(s.create("r1", "g", 100.0, 1.0, ()))

    try:
        threads = [threading.Thread(target=race, args=(s,)) for s in (a, b)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert sorted(results) == [False, True]
    finally:
        a.close()
        b.close()


def test_create_keeps_the_declared_names_through_later_changes(store):
    store.create("r1", "g", 100.0, 1.0, ("retries", "human_rating"))
    store.create("r1", "g", 100.0, 1.0, ("errors",))  # 이미 있다 — 처음 선언이 남는다
    store.set_signals("r1", {"retries": {}})
    store.add_rating("r1", _rating())
    assert store.get("r1").declared == ("retries", "human_rating")
    assert store.list(limit=1)[0].declared == ("retries", "human_rating")


def test_set_signals_moves_record_past_previous_seq(store):
    store.create("r1", "g", 100.0, 1.0, ())
    previous = store.get("r1").seq
    store.set_signals("r1", {"k": 1})
    assert store.get("r1").seq > previous
    assert [r.run_id for r in store.list(after_seq=previous, limit=10)] == ["r1"]


def test_missing_run_calls_do_not_consume_seq(store):
    store.create("r1", "g", 100.0, 1.0, ())
    before = store.get("r1").seq
    assert not store.set_signals("nope", {"k": 1})
    assert store.add_rating("nope", _rating()) is None
    store.create("r2", "g", 100.0, 1.0, ())
    assert store.get("r2").seq == before + 1


def test_returned_and_passed_signals_are_copies(store):
    store.create("r1", "g", 100.0, 1.0, ())
    passed = {"a": {"b": [1]}}
    store.set_signals("r1", passed)
    seq = store.get("r1").seq
    passed["a"]["b"].append(2)  # 넘긴 dict 변경
    got = store.get("r1")
    got.signals["a"]["b"].append(3)  # 돌려받은 값 변경
    store.list(limit=1)[0].signals["a"]["b"].append(4)
    again = store.get("r1")
    assert again.signals == {"a": {"b": [1]}}
    assert again.seq == seq


def test_purge_removes_ratings_of_expired_runs_only(tmp_path):
    s = SqliteFeedbackStore(path=tmp_path / "runs.db")
    try:
        for run_id in ("old", "kept"):
            s.create(run_id, "g", 10.0, 1.0, ())
            s.add_rating(run_id, _rating())
        s.purge(100.0, keep={"kept"})
        count = lambda run_id: s._conn.execute(  # noqa: E731, SLF001
            "SELECT COUNT(*) FROM run_ratings WHERE run_id = ?", (run_id,)
        ).fetchone()[0]
        assert (count("old"), count("kept")) == (0, 1)
    finally:
        s.close()


@pytest.mark.parametrize(
    ("column", "raw"),
    [
        ("signals", "{not json"),
        ("signals", "[]"),
        ("declared", "{not json"),
        ("declared", "{}"),
        ("declared", "[1]"),
    ],
)
def test_sqlite_corrupt_column_raises_permanent_stor_003_with_cause(tmp_path, column, raw):
    s = SqliteFeedbackStore(path=tmp_path / "runs.db")
    try:
        s.create("r1", "g", 100.0, 1.0, ())
        s._conn.execute(f"UPDATE run_feedback SET {column} = ?", (raw,))  # noqa: S608, SLF001
        for call in (lambda: s.get("r1"), lambda: s.list(limit=1)):
            with pytest.raises(AaestroError) as caught:
                call()
            assert caught.value.code == ErrorCode.STOR_003
            assert not caught.value.retryable
            assert caught.value.__cause__ is not None
    finally:
        s.close()


def test_sqlite_commit_failure_rolls_back_and_store_stays_usable(tmp_path):
    s = SqliteFeedbackStore(path=tmp_path / "runs.db")
    real = s._conn  # noqa: SLF001

    class FailingCommit:
        """COMMIT 만 한 번 실패한다 — sqlite3.Connection 은 속성을 바꿀 수 없어 감싼다."""

        failed = False

        def execute(self, sql, *args):
            if sql == "COMMIT" and not self.failed:
                self.failed = True
                raise sqlite3.OperationalError("disk I/O error")
            return real.execute(sql, *args)

        def close(self):
            real.close()

    s._conn = FailingCommit()  # type: ignore[assignment]  # noqa: SLF001
    try:
        with pytest.raises(AaestroError) as caught:
            s.create("r1", "g", 100.0, 1.0, ())
        assert caught.value.code == ErrorCode.STOR_003
        assert s.get("r1") is None
        assert s.create("r1", "g", 100.0, 1.0, ())
    finally:
        s.close()


_CALLS = {
    "create": lambda s: s.create("r9", "g", 1.0, 1.0, ()),
    "set_signals": lambda s: s.set_signals("r1", {}),
    "add_rating": lambda s: s.add_rating("r1", _rating()),
    "get": lambda s: s.get("r1"),
    "list": lambda s: s.list(limit=1),
    "purge": lambda s: s.purge(1.0, keep=()),
}


def test_sqlite_on_a_locked_database_raises_retryable_stor_003(tmp_path):
    path = tmp_path / "runs.db"
    s = SqliteFeedbackStore(path=path)
    try:
        check_locked_is_retryable(s, s._conn, path, _CALLS)  # noqa: SLF001
    finally:
        s.close()


def test_sqlite_on_a_broken_schema_raises_permanent_stor_003_with_cause(tmp_path):
    path = tmp_path / "runs.db"
    s = SqliteFeedbackStore(path=path)
    drop_tables(path, ("run_feedback", "run_ratings"))
    try:
        check_broken_is_permanent(s, _CALLS)
    finally:
        s.close()


def test_sqlite_open_failure_is_storage_error(tmp_path):
    with pytest.raises(AaestroError) as caught:
        SqliteFeedbackStore(path=tmp_path / "missing-dir" / "x.db")
    assert caught.value.code == ErrorCode.STOR_003
    assert isinstance(caught.value.__cause__, sqlite3.Error)


@pytest.mark.parametrize("read", ["get", "list"])
def test_sqlite_read_is_consistent_when_another_connection_rates_mid_read(tmp_path, read):
    path = tmp_path / "runs.db"
    a, b = SqliteFeedbackStore(path=path), SqliteFeedbackStore(path=path)
    b._conn.execute("PRAGMA busy_timeout = 0")  # noqa: SLF001  # 대기 없이 즉시 결과를 본다
    a.create("r1", "g", 100.0, 1.0, ())
    old_seq = a.get("r1").seq
    real = a._conn  # noqa: SLF001
    raced: list[object] = []

    class RateAfterRowsRead:
        """run_ratings 를 읽기 직전, 다른 연결이 평가를 더한다."""

        def execute(self, sql, *args):
            if "FROM run_ratings" in sql and not raced:
                try:
                    raced.append(b.add_rating("r1", _rating()))
                except AaestroError as err:  # 읽기 락이 쓰기 커밋을 미룬 경우
                    raced.append(err)
            return real.execute(sql, *args)

        def close(self):
            real.close()

    a._conn = RateAfterRowsRead()  # type: ignore[assignment]  # noqa: SLF001
    try:
        got = a.get("r1") if read == "get" else a.list(limit=10)[0]
        a._conn = real  # noqa: SLF001
        # 읽은 기록은 옛 seq 와 옛 평가의 한 스냅샷이다 — 새 평가가 옛 seq 에 붙으면 안 된다
        assert (got.seq, got.ratings) == (old_seq, ())
        assert raced
        b.add_rating("r1", _rating())
        assert a.get("r1").seq > old_seq
    finally:
        a._conn = real  # noqa: SLF001
        a.close()
        b.close()
