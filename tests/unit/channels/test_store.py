"""Channel store — inbox dedup, conversation → session map and delivery watches (#366 · #1166)."""

from __future__ import annotations

import asyncio
import dataclasses
import sqlite3
import stat
from datetime import UTC, datetime, timedelta

import pytest

from aaestro.channels.platforms.base import InboundMessage
from aaestro.channels.store import ChannelStore, RatingPrompt
from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode

FIXED = datetime(2026, 12, 9, tzinfo=UTC)


def message(key: str = "c1:1", session: str = "c1") -> InboundMessage:
    return InboundMessage(
        platform="fake",
        delivery_key=key,
        session_key=session,
        chat="c1",
        user="u1",
        is_direct=False,
        text="hello",
        reply_to="1",
    )


@pytest.fixture
async def store(tmp_path):
    store = ChannelStore(tmp_path / "channels.db", clock=lambda: FIXED)
    yield store
    await store.close()


async def test_record_same_delivery_twice_records_once(store):
    assert await store.record("ops", message()) is True
    assert await store.record("ops", message()) is False

    assert await store.pending("ops") == [message()]


async def test_record_concurrent_duplicates_exactly_one_wins(store):
    results = await asyncio.gather(*(store.record("ops", message()) for _ in range(16)))

    assert results.count(True) == 1
    assert len(await store.pending("ops")) == 1


async def test_record_other_channel_same_key_records_separately(store):
    assert await store.record("ops", message()) is True
    assert await store.record("dev", message()) is True

    assert await store.pending("ops") == [message()]
    assert await store.pending("dev") == [message()]


async def test_pending_keeps_recorded_order(store):
    for key in ("c1:3", "c1:1", "c1:2"):
        await store.record("ops", message(key))

    assert [m.delivery_key for m in await store.pending("ops")] == ["c1:3", "c1:1", "c1:2"]


async def test_reopen_keeps_pending_and_session_map(tmp_path):
    path = tmp_path / "channels.db"
    first = ChannelStore(path)
    await first.record("ops", message("c1:1"))
    await first.record("ops", message("c1:2"))
    await first.mark_done("ops", "c1:1")
    await first.claim_session("ops", "c1", "s-a")
    await first.close()

    second = ChannelStore(path)
    try:
        assert [m.delivery_key for m in await second.pending("ops")] == ["c1:2"]
        assert await second.session_for("ops", "c1") == "s-a"
        # 처리한 메시지의 재전달도 걸러진다
        assert await second.record("ops", message("c1:1")) is False
    finally:
        await second.close()


async def test_claim_session_twice_keeps_first_and_is_channel_scoped(store):
    assert await store.claim_session("ops", "c1", "s-a") == "s-a"
    assert await store.claim_session("ops", "c1", "s-b") == "s-a"

    assert await store.session_for("ops", "c1") == "s-a"
    assert await store.session_for("dev", "c1") is None


async def test_claim_session_concurrent_claims_agree_on_one(store):
    won = await asyncio.gather(*(store.claim_session("ops", "c1", f"s-{i}") for i in range(8)))

    assert len(set(won)) == 1


async def test_move_session_only_from_the_current_session(store):
    await store.claim_session("ops", "c1", "s-a")

    assert not await store.move_session("ops", "c1", "s-x", "s-b")
    assert await store.move_session("ops", "c1", "s-a", "s-b")
    assert await store.session_for("ops", "c1") == "s-b"
    assert not await store.move_session("ops", "c1", "s-a", "s-c")


async def test_turn_watch_is_marked_sending_once_and_survives_reopen(tmp_path):
    store = ChannelStore(tmp_path / "channels.db", clock=lambda: FIXED)
    await store.watch_turn("ops", "s-1", 2, "c1", False, "1")
    await store.watch_turn("ops", "s-1", 2, "c9", True, "9")  # 같은 턴은 처음 기록이 이긴다
    (watch,) = await store.watched_turns("ops")
    assert (watch.session_id, watch.seq, watch.chat, watch.is_direct, watch.reply_to) == (
        "s-1", 2, "c1", False, "1",
    )  # fmt: skip

    assert await store.mark_turn_sending("ops", "s-1", 2, "reply")
    assert not await store.mark_turn_sending("ops", "s-1", 2, "reply")
    assert await store.watched_turns("ops") == []
    await store.close()

    reopened = ChannelStore(tmp_path / "channels.db", clock=lambda: FIXED)
    assert await reopened.watched_turns("ops") == []
    assert not await reopened.mark_turn_sending("ops", "s-1", 2, "reply")
    await reopened.close()


async def test_turn_retry_returns_to_the_watch_and_other_states_leave_it(store):
    for seq in (1, 2, 3):
        await store.watch_turn("ops", "s-1", seq, "c1", False, "1")
    await store.settle_turn("ops", "s-1", 1, "retry")
    await store.settle_turn("ops", "s-1", 2, "sent")
    await store.settle_turn("ops", "s-1", 3, "closed")

    assert [w.seq for w in await store.watched_turns("ops")] == [1]
    assert await store.watched_turns("other") == []


async def test_connect_creates_owner_only_file(store, tmp_path):
    await store.record("ops", message())

    assert stat.S_IMODE((tmp_path / "channels.db").stat().st_mode) == 0o600


async def test_connect_existing_readable_file_narrows_to_owner_only(tmp_path):
    path = tmp_path / "channels.db"
    path.touch()
    path.chmod(0o644)
    store = ChannelStore(path)
    try:
        await store.record("ops", message())
    finally:
        await store.close()

    assert stat.S_IMODE(path.stat().st_mode) == 0o600


async def test_record_while_other_connection_locks_raises_retryable_stor_003(tmp_path):
    path = tmp_path / "channels.db"
    store = ChannelStore(path, busy_timeout_s=0.0)
    await store.record("ops", message("c1:0"))
    holder = sqlite3.connect(path, isolation_level=None)
    holder.execute("BEGIN EXCLUSIVE")
    try:
        with pytest.raises(AaestroError) as caught:
            await store.record("ops", message("c1:1"))
    finally:
        holder.execute("ROLLBACK")
        holder.close()
        await store.close()

    assert caught.value.code == ErrorCode.STOR_003
    assert caught.value.retryable is True
    assert caught.value.details == {"channel": "ops"}
    assert isinstance(caught.value.__cause__, sqlite3.OperationalError)


async def test_pending_after_table_dropped_raises_permanent_stor_003(tmp_path):
    path = tmp_path / "channels.db"
    store = ChannelStore(path)
    await store.record("ops", message())
    other = sqlite3.connect(path, isolation_level=None)
    other.execute("DROP TABLE inbox")
    other.close()
    try:
        with pytest.raises(AaestroError) as caught:
            await store.pending("ops")
    finally:
        await store.close()

    assert caught.value.category is ErrorCategory.STORAGE
    assert caught.value.code == ErrorCode.STOR_003
    assert caught.value.retryable is False
    assert caught.value.details == {"channel": "ops"}
    assert isinstance(caught.value.__cause__, sqlite3.OperationalError)


async def test_record_corrupt_file_raises_stor_003_without_text(tmp_path):
    path = tmp_path / "channels.db"
    path.write_bytes(b"not a sqlite database" * 100)
    store = ChannelStore(path)

    with pytest.raises(AaestroError) as caught:
        await store.record("ops", message())

    assert caught.value.category is ErrorCategory.STORAGE
    assert caught.value.code == ErrorCode.STOR_003
    assert caught.value.retryable is False
    assert caught.value.__cause__ is not None
    assert caught.value.details == {"path": str(path)}


async def test_mark_done_drops_the_body_but_keeps_dedup(store, tmp_path):
    await store.record("ops", message())
    await store.mark_done("ops", "c1:1")

    conn = sqlite3.connect(tmp_path / "channels.db")
    try:
        (text,) = conn.execute(
            "SELECT text FROM inbox WHERE channel = 'ops' AND delivery_key = 'c1:1'"
        ).fetchone()
    finally:
        conn.close()
    assert text == ""
    assert await store.record("ops", message()) is False


async def test_pending_button_press_round_trips_and_plain_message_stays_none(store):
    press = dataclasses.replace(message("c1:2"), text="", button="approve")
    await store.record("ops", message("c1:1"))
    await store.record("ops", press)

    plain, restored = await store.pending("ops")

    assert plain.button is None
    assert restored.button == "approve"


async def test_run_delivery_is_marked_sending_once_and_survives_reopen(tmp_path):
    store = ChannelStore(tmp_path / "channels.db", clock=lambda: FIXED)
    await store.watch("ops", "ch-1", "c1", False, "1")
    await store.watch("ops", "ch-1", "c9", True, "9")  # 같은 run 은 처음 기록이 이긴다
    (watch,) = await store.watched("ops")
    assert (watch.run_id, watch.chat, watch.is_direct, watch.reply_to) == ("ch-1", "c1", False, "1")

    assert await store.mark_sending("ops", "ch-1", "run_result")
    assert not await store.mark_sending("ops", "ch-1", "run_result")
    assert await store.watched("ops") == []
    await store.close()

    reopened = ChannelStore(tmp_path / "channels.db", clock=lambda: FIXED)
    assert await reopened.watched("ops") == []
    assert not await reopened.mark_sending("ops", "ch-1", "run_result")
    await reopened.close()


async def test_retry_returns_to_the_watch_and_other_states_leave_it(store):
    for run in ("ch-r", "ch-s", "ch-c"):
        await store.watch("ops", run, "c1", False, "1")
    await store.settle("ops", "ch-r", "retry")
    await store.settle("ops", "ch-s", "sent")
    await store.settle("ops", "ch-c", "closed")

    assert [w.run_id for w in await store.watched("ops")] == ["ch-r"]
    assert await store.watched("other") == []


RETENTION = timedelta(days=7)


@pytest.fixture
async def aging(tmp_path):
    """시계를 손으로 움직이는 저장소."""
    now = [FIXED]
    store = ChannelStore(tmp_path / "aging.db", clock=lambda: now[0])
    yield store, now
    await store.close()


async def settled_run(store, run_id: str, state: str) -> None:
    await store.watch("ops", run_id, "c1", False, "1")
    await store.settle("ops", run_id, state)


async def gate_notice(store, gate_id: str, run_id: str, state: str) -> None:
    assert await store.claim_gate_notice("ops", gate_id, run_id, "sig", "c1", "1")
    await store.settle_gate_notice("ops", gate_id, state)


def table_count(store, table: str) -> int:
    return store._connect().execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]  # noqa: S608


async def test_prune_old_finished_rows_are_deleted_and_counted(aging):
    store, now = aging
    await store.record("ops", message("c1:done"))
    await store.mark_done("ops", "c1:done")
    for state in ("sent", "failed", "closed"):
        await settled_run(store, f"run-{state}", state)
    await gate_notice(store, "g-sent", "run-gone", "sent")
    await gate_notice(store, "g-failed", "run-gone", "failed")
    for seq, state in ((1, "sent"), (2, "closed")):
        await store.watch_turn("ops", "s-1", seq, "c1", False, "1")
        await store.settle_turn("ops", "s-1", seq, state)
    await store.claim_session("ops", "c1", "s-1")
    now[0] = FIXED + RETENTION + timedelta(seconds=1)

    assert await store.prune("ops", RETENTION) == (1, 3, 2, 2, 1, 0)

    tables = ("inbox", "run_deliveries", "gate_notices", "turn_watches", "sessions")
    assert [table_count(store, t) for t in tables] == [0] * 5


async def test_prune_unfinished_rows_are_kept_however_old(aging):
    store, now = aging
    await store.record("ops", message("c1:pending"))
    await store.watch("ops", "run-watching", "c1", False, "1")
    await settled_run(store, "run-retry", "retry")
    await store.watch("ops", "run-sending", "c1", False, "1")
    assert await store.mark_sending("ops", "run-sending", "run_result")
    await gate_notice(store, "g-retry", "run-gone", "retry")
    await gate_notice(store, "g-sending", "run-gone", "sending")
    # 아직 감시 중인 run 의 끝난 알림은 지우면 다음 poll 이 같은 게이트를 다시 알린다
    await gate_notice(store, "g-watched", "run-watching", "sent")
    await store.watch_turn("ops", "s-1", 1, "c1", False, "1")
    now[0] = FIXED + timedelta(days=365)
    # 아직 쓰이는 대화의 매핑은 남는다 — 조회가 쓰인 시각을 남긴다
    await store.claim_session("ops", "c1", "s-1")

    assert await store.prune("ops", RETENTION) == (0, 0, 0, 0, 0, 0)

    tables = ("inbox", "run_deliveries", "gate_notices", "turn_watches", "sessions")
    assert [table_count(store, t) for t in tables] == [1, 3, 3, 1, 1]


async def test_prune_rows_inside_the_retention_are_kept(aging):
    store, now = aging
    await store.record("ops", message())
    await store.mark_done("ops", "c1:1")
    await settled_run(store, "run-sent", "sent")
    await store.claim_session("ops", "c1", "s-1")
    now[0] = FIXED + RETENTION  # 기준 시각과 같은 행은 지우지 않는다

    assert await store.prune("ops", RETENTION) == (0, 0, 0, 0, 0, 0)

    now[0] = FIXED + RETENTION + timedelta(microseconds=1)
    assert await store.prune("ops", RETENTION) == (1, 1, 0, 0, 1, 0)


async def test_prune_session_map_used_recently_is_kept(aging):
    store, now = aging
    await store.claim_session("ops", "c1", "s-1")
    now[0] = FIXED + RETENTION
    assert await store.session_for("ops", "c1") == "s-1"  # 쓰인 시각이 새로 남는다
    now[0] = FIXED + RETENTION + timedelta(days=1)

    assert await store.prune("ops", RETENTION) == (0, 0, 0, 0, 0, 0)
    assert await store.session_for("ops", "c1") == "s-1"


async def test_prune_other_channel_rows_are_untouched(aging):
    store, now = aging
    await store.record("dev", message())
    await store.mark_done("dev", "c1:1")
    now[0] = FIXED + timedelta(days=30)

    assert await store.prune("ops", RETENTION) == (0, 0, 0, 0, 0, 0)
    assert table_count(store, "inbox") == 1


async def test_record_pruned_key_just_before_retention_is_still_a_duplicate(aging):
    store, now = aging
    await store.record("ops", message())
    await store.mark_done("ops", "c1:1")
    now[0] = FIXED + RETENTION - timedelta(seconds=1)

    await store.prune("ops", RETENTION)

    assert await store.record("ops", message()) is False


async def test_prune_storage_failure_rolls_back_and_raises_stor_003(aging):
    store, now = aging
    await store.record("ops", message())
    await store.mark_done("ops", "c1:1")
    await settled_run(store, "run-sent", "sent")
    store._connect().execute("DROP TABLE gate_notices")  # 셋째 DELETE 가 실패한다
    now[0] = FIXED + timedelta(days=30)

    with pytest.raises(AaestroError) as raised:
        await store.prune("ops", RETENTION)

    assert raised.value.code == ErrorCode.STOR_003
    assert table_count(store, "inbox") == 1 and table_count(store, "run_deliveries") == 1


@pytest.mark.parametrize(("inbox_state", "kept"), [("pending", 2), ("done", 0)])
async def test_prune_old_sent_deliveries_stay_while_an_old_message_is_still_pending(
    aging, inbox_state, kept
):
    """재시작 복구가 같은 message_id 로 다시 보내 감시를 되살린다 — 그 전달 기록이 남아야 한다.

    어느 행이 그 메시지의 것인지 모르므로 오래된 pending 이 남은 동안은 전달 기록을 지우지 않는다.
    """
    store, now = aging
    await store.record("ops", message("c1:1"))
    if inbox_state == "done":
        await store.mark_done("ops", "c1:1")
    await settled_run(store, "run-of-c1-1", "sent")
    await store.watch_turn("ops", "s-1", 1, "c1", False, "1")
    await store.settle_turn("ops", "s-1", 1, "sent")
    await settled_run(store, "run-unrelated", "sent")
    now[0] = FIXED + RETENTION + timedelta(seconds=1)

    await store.prune("ops", RETENTION)

    assert table_count(store, "run_deliveries") == kept
    assert table_count(store, "turn_watches") == kept // 2


@pytest.mark.parametrize(("inbox_state", "kept"), [("pending", 1), ("done", 0)])
async def test_prune_old_session_map_stays_while_its_conversation_has_a_pending_message(
    aging, inbox_state, kept
):
    """pending 메시지가 있는 대화의 매핑은 오래돼도 남는다 — 지우면 그 대화의 세션 연속이 끊긴다."""
    store, now = aging
    await store.claim_session("ops", "c1", "s-1")
    await store.claim_session("ops", "c2", "s-2")  # pending 이 없는 대화 — 지운다
    await store.record("ops", message("c1:1"))
    if inbox_state == "done":
        await store.mark_done("ops", "c1:1")
    now[0] = FIXED + RETENTION + timedelta(seconds=1)

    await store.prune("ops", RETENTION)

    assert table_count(store, "sessions") == kept
    assert (await store.session_for("ops", "c1") == "s-1") is bool(kept)


async def test_pending_message_keeps_what_it_replied_to_across_a_reopen(store):
    await store.record("ops", dataclasses.replace(message(), replied_to="m-1"))
    reopened = ChannelStore(store.path)

    assert [m.replied_to for m in await reopened.pending("ops")] == ["m-1"]
    await reopened.close()


async def test_prune_old_rating_prompts_and_scope_them_to_channel_and_chat(aging):
    store, now = aging
    prompt = RatingPrompt("run-1", "up", "u1")
    await store.add_rating_prompt("ops", "c1", "m-1", prompt)

    assert await store.rating_prompt("ops", "c1", "m-1") == prompt
    for other in (("dev", "c1", "m-1"), ("ops", "c2", "m-1"), ("ops", "c1", "m-2")):
        assert await store.rating_prompt(*other) is None

    now[0] = FIXED + RETENTION
    assert await store.prune("ops", RETENTION) == (0, 0, 0, 0, 0, 0)
    now[0] = FIXED + RETENTION + timedelta(microseconds=1)
    assert await store.prune("dev", RETENTION) == (0, 0, 0, 0, 0, 0)
    assert await store.prune("ops", RETENTION) == (0, 0, 0, 0, 0, 1)
    assert await store.rating_prompt("ops", "c1", "m-1") is None
