"""The channel process's own SQLite store — inbox, session map, run and turn deliveries.

채널 프로세스의 저장소. 받은 메시지 (inbox) 는 확인 (다음 ``receive``) 전에 여기 durable 하게
기록되고, 재전달은 ``(channel, delivery_key)`` 로 걸러진다. 대화 (``session_key``) 는 control plane
세션 id 하나에 묶인다 (#1166) — 이력 · 큐 · run 은 control plane 의 것이고 여기에는 id 만 있다.
키는 채널 이름 (``metadata.name``) 으로 가른다 — 한 프로세스가 여러 채널을 돈다.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import sqlite3
import threading
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, TypeVar

from aaestro.channels.platforms.base import InboundMessage
from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.core.sqlite import sqlite_transient

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

T = TypeVar("T")

PENDING = "pending"
DONE = "done"
WATCHING = "watching"
SENDING = "sending"
SENT = "sent"
RETRY = "retry"
SEND_FAILED = "failed"
CLOSED = "closed"
"""run · 턴 감시와 outbox 의 상태 — ``watching`` · ``retry`` 만 폴링한다. ``sending`` 은
보내기 **전에** 쓰고, 재시작이 그 상태를 다시 보내지 않는다 (받았을 수 있다 — at-most-once)."""
DEFAULT_BUSY_TIMEOUT_S = 5.0
"""sqlite3 의 기본 잠금 대기와 같다 — 다른 저장소와 같은 값."""

MESSAGE_ID_PREFIX = "ch-"


def channel_message_id(channel: str, delivery_key: str) -> str:
    """The session ``message_id`` of a message — deterministic, so a replay is the same turn.

    재시작 · 재전달 뒤 같은 메시지를 다시 보내도 같은 id 라 control plane 이 이미 있는 턴으로 답한다
    (run 이 두 번 뜨지 않는다). hex 라 식별자 규칙을 지키고 예약 머리 (``reply:`` · ``summary:``) 와
    겹치지 않는다.
    """
    digest = hashlib.sha256(f"{channel}\0{delivery_key}".encode()).hexdigest()
    return MESSAGE_ID_PREFIX + digest[:32]


_SCHEMA = """
CREATE TABLE IF NOT EXISTS inbox (
    seq              INTEGER PRIMARY KEY AUTOINCREMENT,
    channel          TEXT NOT NULL,
    delivery_key     TEXT NOT NULL,
    platform         TEXT NOT NULL,
    session_key      TEXT NOT NULL,
    chat             TEXT NOT NULL,
    user             TEXT NOT NULL,
    is_direct        INTEGER NOT NULL,
    text             TEXT NOT NULL,
    reply_to         TEXT NOT NULL,
    button           TEXT,
    replied_to       TEXT,
    status           TEXT NOT NULL,
    received_at      TEXT NOT NULL,
    session_id       TEXT,
    UNIQUE (channel, delivery_key)
);
CREATE TABLE IF NOT EXISTS sessions (
    channel          TEXT NOT NULL,
    session_key      TEXT NOT NULL,
    session_id       TEXT NOT NULL,
    updated_at       TEXT NOT NULL,
    PRIMARY KEY (channel, session_key)
);
CREATE TABLE IF NOT EXISTS turn_watches (
    channel          TEXT NOT NULL,
    session_id       TEXT NOT NULL,
    seq              INTEGER NOT NULL,
    chat             TEXT NOT NULL,
    is_direct        INTEGER NOT NULL,
    reply_to         TEXT NOT NULL,
    state            TEXT NOT NULL,
    kind             TEXT,
    updated_at       TEXT NOT NULL,
    PRIMARY KEY (channel, session_id, seq)
);
CREATE TABLE IF NOT EXISTS run_deliveries (
    channel          TEXT NOT NULL,
    run_id           TEXT NOT NULL,
    chat             TEXT NOT NULL,
    is_direct        INTEGER NOT NULL,
    reply_to         TEXT NOT NULL,
    state            TEXT NOT NULL,
    kind             TEXT,
    updated_at       TEXT NOT NULL,
    PRIMARY KEY (channel, run_id)
);
CREATE TABLE IF NOT EXISTS gate_notices (
    channel          TEXT NOT NULL,
    gate_id          TEXT NOT NULL,
    run_id           TEXT NOT NULL,
    signature        TEXT NOT NULL,
    chat             TEXT NOT NULL,
    reply_to         TEXT NOT NULL,
    state            TEXT NOT NULL,
    updated_at       TEXT NOT NULL,
    PRIMARY KEY (channel, gate_id)
);
CREATE TABLE IF NOT EXISTS rating_prompts (
    channel          TEXT NOT NULL,
    chat             TEXT NOT NULL,
    message_id       TEXT NOT NULL,
    run_id           TEXT NOT NULL,
    rating           TEXT NOT NULL,
    user             TEXT NOT NULL,
    created_at       TEXT NOT NULL,
    PRIMARY KEY (channel, chat, message_id)
);
CREATE INDEX IF NOT EXISTS gate_notices_by_run ON gate_notices (channel, run_id, signature);
"""
# 정리 규칙 (prune): done inbox · 끝난 (sent · failed · closed) run_deliveries · turn_watches ·
# 끝난 gate_notices · rating_prompts · 쓰이지 않고 pending 메시지도 없는 sessions 만 보존 기간 뒤
# 지운다.
# pending · watching · retry · sending 은 재시작이 이어받는다.


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _message_of(row: sqlite3.Row) -> InboundMessage:
    return InboundMessage(
        platform=row["platform"],
        delivery_key=row["delivery_key"],
        session_key=row["session_key"],
        chat=row["chat"],
        user=row["user"],
        is_direct=bool(row["is_direct"]),
        text=row["text"],
        reply_to=row["reply_to"],
        button=row["button"],
        replied_to=row["replied_to"],
    )


@dataclass(frozen=True)
class RunWatch:
    """A submitted run whose end may be sent to the conversation it came from."""

    run_id: str
    chat: str
    is_direct: bool
    reply_to: str


@dataclass(frozen=True)
class RunDelivery:
    """Where and how far a run's end was sent (#1092). ``kind`` is None until a send starts."""

    chat: str
    reply_to: str
    state: str
    kind: str | None


@dataclass(frozen=True)
class RatingPrompt:
    """The rating a confirmation message stands for — a reply to it is a comment (#1092)."""

    run_id: str
    rating: str
    user: str


@dataclass(frozen=True)
class TurnWatch:
    """A session turn whose run id or answer is not known yet (#1166).

    큐에서 기다리는 graph 턴 (run 이 생기면 run 감시로 옮긴다) 과 답을 기다리는 agent 턴.
    """

    session_id: str
    seq: int
    chat: str
    is_direct: bool
    reply_to: str


def _notice_of(row: sqlite3.Row | None) -> GateNotice | None:
    if row is None:
        return None
    return GateNotice(row["gate_id"], row["run_id"], row["chat"], row["reply_to"], row["state"])


@dataclass(frozen=True)
class GateNotice:
    """An approval-gate notice written before it was sent (#1083)."""

    gate_id: str
    run_id: str
    chat: str
    reply_to: str
    state: str


@contextlib.contextmanager
def _sqlite_guard(message: str, channel: str) -> Iterator[None]:
    """sqlite 실패를 STOR_003 으로 바꾼다 — 잠금류만 retryable. 메시지 본문은 싣지 않는다."""
    try:
        yield
    except sqlite3.Error as err:
        raise AaestroError(
            category=ErrorCategory.STORAGE,
            code=ErrorCode.STOR_003,
            message=message,
            retryable=sqlite_transient(err),
            details={"channel": channel},
        ) from err


@dataclass
class ChannelStore:
    """SQLite store for one gateway process (all its channels).

    채널 게이트웨이 프로세스 하나의 저장소. 처리 중인 본문이 담기므로 파일은 0600 으로
    만든다 — 본문은 ``mark_done`` 이 지운다.
    쿼리는 ``asyncio.to_thread`` 로 이벤트 루프 밖에서 돌고, 연결 생성과 모든 쿼리는 ``_lock``
    으로 직렬화한다 (연결 하나를 여러 스레드가 쓰므로).

    Args:
        path: SQLite file path.
        clock: UTC clock for ``received_at`` / ``created_at``.
        busy_timeout_s: How long a query waits for another connection's lock.
    """

    path: str | Path
    clock: Callable[[], datetime] = _utc_now
    busy_timeout_s: float = DEFAULT_BUSY_TIMEOUT_S
    _conn: sqlite3.Connection | None = field(default=None, init=False, repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)

    def _connect(self) -> sqlite3.Connection:
        if self._conn is None:
            conn: sqlite3.Connection | None = None
            try:
                path = Path(self.path)
                path.touch(mode=0o600, exist_ok=True)
                path.chmod(0o600)
                conn = sqlite3.connect(
                    str(path),
                    timeout=self.busy_timeout_s,
                    isolation_level=None,
                    check_same_thread=False,
                )
                conn.row_factory = sqlite3.Row
                conn.executescript(_SCHEMA)
            except (sqlite3.Error, OSError) as err:
                # 반쯤 초기화된 연결을 남기면 재시도가 스키마 없는 연결을 받는다
                if conn is not None:
                    with contextlib.suppress(sqlite3.Error):
                        conn.close()
                raise AaestroError(
                    category=ErrorCategory.STORAGE,
                    code=ErrorCode.STOR_003,
                    message="channel store could not be opened",
                    retryable=sqlite_transient(err),
                    details={"path": str(self.path)},
                ) from err
            self._conn = conn
        return self._conn

    async def _run(self, message: str, channel: str, work: Callable[[sqlite3.Connection], T]) -> T:
        def locked() -> T:
            with _sqlite_guard(message, channel), self._lock:
                return work(self._connect())

        return await asyncio.to_thread(locked)

    async def record(self, channel: str, message: InboundMessage) -> bool:
        """Record a received message as pending; False if it was already recorded.

        받은 메시지를 ``pending`` 으로 기록한다. 한 INSERT 라 확인과 쓰기가 원자적이다 —
        이미 있으면 (상태와 무관) False.
        """
        row = (
            channel,
            message.delivery_key,
            message.platform,
            message.session_key,
            message.chat,
            message.user,
            int(message.is_direct),
            message.text,
            message.reply_to,
            message.button,
            message.replied_to,
            PENDING,
            self.clock().isoformat(),
        )
        rowcount = await self._run(
            "inbound message could not be recorded",
            channel,
            lambda conn: (
                conn.execute(
                    "INSERT INTO inbox (channel, delivery_key, platform, session_key, "
                    "chat, user, is_direct, text, reply_to, button, replied_to, status, "
                    "received_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?) "
                    "ON CONFLICT(channel, delivery_key) DO NOTHING",
                    row,
                ).rowcount
            ),
        )
        return rowcount > 0

    async def pending(self, channel: str) -> list[InboundMessage]:
        """Pending messages of a channel, in the order they were recorded.

        ``pending`` 인 메시지를 기록한 순서대로 — 재시작 뒤에도 남는다.
        """
        rows = await self._run(
            "pending messages could not be read",
            channel,
            lambda conn: conn.execute(
                "SELECT * FROM inbox WHERE channel = ? AND status = ? ORDER BY seq",
                (channel, PENDING),
            ).fetchall(),
        )
        return [_message_of(row) for row in rows]

    async def pending_before(self, channel: str, before: datetime) -> list[InboundMessage]:
        """Pending messages received before ``before`` (store clock), in the order recorded.

        받은 시각 (``received_at`` — 기록할 때의 저장소 시계) 이 ``before`` 보다 이른 pending
        메시지. 재시작을 넘어 같은 기준이다.
        """
        rows = await self._run(
            "pending messages could not be read",
            channel,
            lambda conn: conn.execute(
                "SELECT * FROM inbox WHERE channel = ? AND status = ? AND received_at < ? "
                "ORDER BY seq",
                (channel, PENDING, before.isoformat()),
            ).fetchall(),
        )
        return [_message_of(row) for row in rows]

    async def mark_done(self, channel: str, delivery_key: str) -> bool:
        """Mark a pending message as handled and drop its body; False if it was not pending.

        기록된 메시지를 처리 완료로 표시하고 본문을 지운다 — 복구는 pending 만 읽으므로
        done 의 본문은 쓸 데가 없고 (허용 목록 밖 사용자의 것 포함) 남기면 개인정보만 쌓인다.
        키는 재전달 중복 제거에 남긴다. pending 일 때만 바꾼다 — 닫기가 그 사이 끝난 메시지를
        실패로 다시 닫지 않게.
        """
        changed: int = await self._run(
            "inbound message could not be marked done",
            channel,
            lambda conn: (
                conn.execute(
                    "UPDATE inbox SET status = ?, text = '' "
                    "WHERE channel = ? AND delivery_key = ? AND status = ?",
                    (DONE, channel, delivery_key, PENDING),
                ).rowcount
            ),
        )
        return changed > 0

    async def set_delivery_session(self, channel: str, delivery_key: str, session_id: str) -> None:
        """Record the session a pending message is sent to — written before the post.

        재전송과 닫기 전 확인이 대화의 **지금** 매핑이 아니라 이 세션을 쓴다 — 다른 메시지가 매핑을
        옮겨도 같은 메시지가 다른 세션에 두 번째 턴 (run) 을 만들지 않게. pending 행만 바꾼다.
        """
        await self._run(
            "delivery session could not be recorded",
            channel,
            lambda conn: conn.execute(
                "UPDATE inbox SET session_id = ? "
                "WHERE channel = ? AND delivery_key = ? AND status = ?",
                (session_id, channel, delivery_key, PENDING),
            ),
        )

    async def delivery_session(self, channel: str, delivery_key: str) -> str | None:
        """The session a message was sent to (`set_delivery_session`), or None if never sent."""
        row = await self._run(
            "delivery session could not be read",
            channel,
            lambda conn: conn.execute(
                "SELECT session_id FROM inbox WHERE channel = ? AND delivery_key = ?",
                (channel, delivery_key),
            ).fetchone(),
        )
        return None if row is None or row["session_id"] is None else str(row["session_id"])

    async def pending_since_before(self, channel: str, delivery_key: str, before: datetime) -> bool:
        """Whether a message is still pending and was received before ``before`` (store clock)."""
        row = await self._run(
            "pending messages could not be read",
            channel,
            lambda conn: conn.execute(
                "SELECT 1 FROM inbox WHERE channel = ? AND delivery_key = ? AND status = ? "
                "AND received_at < ?",
                (channel, delivery_key, PENDING, before.isoformat()),
            ).fetchone(),
        )
        return row is not None

    async def session_for(self, channel: str, session_key: str) -> str | None:
        """The session a conversation is mapped to, or None — a hit marks the mapping as used.

        쓰인 시각을 남겨 정리 (``prune``) 가 살아 있는 대화의 매핑을 지우지 않게 한다.
        """

        def work(conn: sqlite3.Connection) -> str | None:
            conn.execute(
                "UPDATE sessions SET updated_at = ? WHERE channel = ? AND session_key = ?",
                (self.clock().isoformat(), channel, session_key),
            )
            row = conn.execute(
                "SELECT session_id FROM sessions WHERE channel = ? AND session_key = ?",
                (channel, session_key),
            ).fetchone()
            return None if row is None else str(row["session_id"])

        return await self._run("session map could not be read", channel, work)

    async def claim_session(self, channel: str, session_key: str, session_id: str) -> str:
        """Map a conversation to a session unless it already is; returns the mapped session.

        없을 때만 쓴다 (한 INSERT) — 다른 작업자 · 프로세스가 먼저 썼으면 그 세션을 돌려준다.
        """

        def work(conn: sqlite3.Connection) -> str:
            conn.execute(
                "INSERT INTO sessions (channel, session_key, session_id, updated_at) "
                "VALUES (?,?,?,?) ON CONFLICT(channel, session_key) DO NOTHING",
                (channel, session_key, session_id, self.clock().isoformat()),
            )
            row = conn.execute(
                "SELECT session_id FROM sessions WHERE channel = ? AND session_key = ?",
                (channel, session_key),
            ).fetchone()
            return str(row["session_id"])

        return await self._run("session map could not be recorded", channel, work)

    async def move_session(self, channel: str, session_key: str, old: str, new: str) -> bool:
        """Point a conversation at ``new`` only while it still points at ``old``.

        조건부 갱신 — 다른 쪽이 먼저 옮겼으면 False.
        """
        rowcount = await self._run(
            "session map could not be updated",
            channel,
            lambda conn: (
                conn.execute(
                    "UPDATE sessions SET session_id = ?, updated_at = ? "
                    "WHERE channel = ? AND session_key = ? AND session_id = ?",
                    (new, self.clock().isoformat(), channel, session_key, old),
                ).rowcount
            ),
        )
        return rowcount > 0

    async def watch_turn(
        self, channel: str, session_id: str, seq: int, chat: str, is_direct: bool, reply_to: str
    ) -> None:
        """Start watching a session turn; an existing row is kept (its delivery state too)."""
        row = (channel, session_id, seq, chat, int(is_direct), reply_to, WATCHING,
               self.clock().isoformat())  # fmt: skip
        await self._run(
            "turn watch could not be recorded",
            channel,
            lambda conn: conn.execute(
                "INSERT INTO turn_watches (channel, session_id, seq, chat, is_direct, reply_to, "
                "state, updated_at) VALUES (?,?,?,?,?,?,?,?) "
                "ON CONFLICT(channel, session_id, seq) DO NOTHING",
                row,
            ),
        )

    async def turn_watched(self, channel: str, session_id: str, seq: int) -> bool:
        """Whether a turn has a watch row in any state — the watch owns that turn's notice."""
        row = await self._run(
            "turn watches could not be read",
            channel,
            lambda conn: conn.execute(
                "SELECT 1 FROM turn_watches WHERE channel = ? AND session_id = ? AND seq = ?",
                (channel, session_id, seq),
            ).fetchone(),
        )
        return row is not None

    async def watched_turns(self, channel: str) -> list[TurnWatch]:
        """Turns still to check — watching, or a send the platform surely did not receive."""
        rows = await self._run(
            "turn watches could not be read",
            channel,
            lambda conn: conn.execute(
                "SELECT session_id, seq, chat, is_direct, reply_to FROM turn_watches "
                "WHERE channel = ? AND state IN (?, ?) ORDER BY rowid",
                (channel, WATCHING, RETRY),
            ).fetchall(),
        )
        return [
            TurnWatch(row["session_id"], row["seq"], row["chat"], bool(row["is_direct"]),
                      row["reply_to"])
            for row in rows
        ]  # fmt: skip

    async def mark_turn_sending(self, channel: str, session_id: str, seq: int, kind: str) -> bool:
        """`mark_sending` for a turn watch — written before the send; False if not ours to send."""
        values = (SENDING, kind, self.clock().isoformat(), channel, session_id, seq, WATCHING,
                  RETRY)  # fmt: skip
        rowcount = await self._run(
            "turn delivery could not be marked sending",
            channel,
            lambda conn: (
                conn.execute(
                    "UPDATE turn_watches SET state = ?, kind = ?, updated_at = ? "
                    "WHERE channel = ? AND session_id = ? AND seq = ? AND state IN (?, ?)",
                    values,
                ).rowcount
            ),
        )
        return rowcount > 0

    async def settle_turn(self, channel: str, session_id: str, seq: int, state: str) -> None:
        """Record where a watched turn ended up — ``sent`` · ``retry`` · ``failed`` · ``closed``."""
        await self._run(
            "turn delivery could not be recorded",
            channel,
            lambda conn: conn.execute(
                "UPDATE turn_watches SET state = ?, updated_at = ? "
                "WHERE channel = ? AND session_id = ? AND seq = ?",
                (state, self.clock().isoformat(), channel, session_id, seq),
            ),
        )

    async def watch(
        self, channel: str, run_id: str, chat: str, is_direct: bool, reply_to: str
    ) -> None:
        """Start watching a submitted run; an existing row is kept (its delivery state too).

        제출한 run 을 감시 목록에 넣는다. 이미 있으면 덮지 않는다 — 재제출 (``GRAPH_006``) 이
        보낸 기록을 되돌리지 않게.
        """
        row = (channel, run_id, chat, int(is_direct), reply_to, WATCHING, self.clock().isoformat())
        await self._run(
            "run watch could not be recorded",
            channel,
            lambda conn: conn.execute(
                "INSERT INTO run_deliveries (channel, run_id, chat, is_direct, reply_to, state, "
                "updated_at) VALUES (?,?,?,?,?,?,?) ON CONFLICT(channel, run_id) DO NOTHING",
                row,
            ),
        )

    async def watched(self, channel: str) -> list[RunWatch]:
        """Runs still to check — watching, or a send the platform surely did not receive."""
        rows = await self._run(
            "run watches could not be read",
            channel,
            lambda conn: conn.execute(
                "SELECT run_id, chat, is_direct, reply_to FROM run_deliveries "
                "WHERE channel = ? AND state IN (?, ?) ORDER BY rowid",
                (channel, WATCHING, RETRY),
            ).fetchall(),
        )
        return [
            RunWatch(row["run_id"], row["chat"], bool(row["is_direct"]), row["reply_to"])
            for row in rows
        ]

    async def mark_sending(self, channel: str, run_id: str, kind: str) -> bool:
        """Mark a delivery as being sent — written before the send; False if not ours to send.

        보내기 **전에** 쓴다. watching · retry 에서만 옮기므로 (조건부 갱신) 이미 보냈거나
        보내는 중인 run 은 False 다.
        """
        rowcount = await self._run(
            "run delivery could not be marked sending",
            channel,
            lambda conn: (
                conn.execute(
                    "UPDATE run_deliveries SET state = ?, kind = ?, updated_at = ? "
                    "WHERE channel = ? AND run_id = ? AND state IN (?, ?)",
                    (SENDING, kind, self.clock().isoformat(), channel, run_id, WATCHING, RETRY),
                ).rowcount
            ),
        )
        return rowcount > 0

    async def run_delivery(self, channel: str, run_id: str) -> RunDelivery | None:
        """The delivery record of a run, or None if this channel never watched it."""
        row = await self._run(
            "run delivery could not be read",
            channel,
            lambda conn: conn.execute(
                "SELECT chat, reply_to, state, kind FROM run_deliveries "
                "WHERE channel = ? AND run_id = ?",
                (channel, run_id),
            ).fetchone(),
        )
        return None if row is None else RunDelivery(**dict(row))

    async def add_rating_prompt(
        self, channel: str, chat: str, message_id: str, prompt: RatingPrompt
    ) -> None:
        """Remember a sent confirmation, so that replies to it become comments."""
        row = (channel, chat, message_id, prompt.run_id, prompt.rating, prompt.user,
               self.clock().isoformat())  # fmt: skip
        await self._run(
            "rating prompt could not be recorded",
            channel,
            lambda conn: conn.execute(
                "INSERT OR REPLACE INTO rating_prompts (channel, chat, message_id, run_id, "
                "rating, user, created_at) VALUES (?,?,?,?,?,?,?)",
                row,
            ),
        )

    async def rating_prompt(self, channel: str, chat: str, message_id: str) -> RatingPrompt | None:
        """The rating behind a confirmation message, or None for any other message."""
        row = await self._run(
            "rating prompt could not be read",
            channel,
            lambda conn: conn.execute(
                "SELECT run_id, rating, user FROM rating_prompts "
                "WHERE channel = ? AND chat = ? AND message_id = ?",
                (channel, chat, message_id),
            ).fetchone(),
        )
        return None if row is None else RatingPrompt(**dict(row))

    async def claim_gate_notice(
        self, channel: str, gate_id: str, run_id: str, signature: str, chat: str, reply_to: str
    ) -> bool:
        """Record a gate notice as sending — written before the send; False if already recorded.

        보내기 **전에** 쓴다. 같은 게이트의 행이 이미 있으면 (보냈거나 보내는 중) False 라
        재시작 · 다음 폴링이 알림을 반복하지 않는다 (at-most-once).
        """
        row = (channel, gate_id, run_id, signature, chat, reply_to, SENDING,
               self.clock().isoformat())  # fmt: skip
        rowcount = await self._run(
            "gate notice could not be recorded",
            channel,
            lambda conn: (
                conn.execute(
                    "INSERT INTO gate_notices (channel, gate_id, run_id, signature, chat, "
                    "reply_to, state, updated_at) VALUES (?,?,?,?,?,?,?,?) "
                    "ON CONFLICT(channel, gate_id) DO NOTHING",
                    row,
                ).rowcount
            ),
        )
        return rowcount > 0

    async def gate_notice(self, channel: str, gate_id: str) -> GateNotice | None:
        """The notice sent for a gate, or None."""
        row = await self._run(
            "gate notice could not be read",
            channel,
            lambda conn: conn.execute(
                "SELECT * FROM gate_notices WHERE channel = ? AND gate_id = ?",
                (channel, gate_id),
            ).fetchone(),
        )
        return _notice_of(row)

    async def gate_notice_for(self, channel: str, run_id: str, signature: str) -> GateNotice | None:
        """The notice of a run's pending gate (by its signature), or None."""
        row = await self._run(
            "gate notice could not be read",
            channel,
            lambda conn: conn.execute(
                "SELECT * FROM gate_notices WHERE channel = ? AND run_id = ? AND signature = ?",
                (channel, run_id, signature),
            ).fetchone(),
        )
        return _notice_of(row)

    async def resend_gate_notice(self, channel: str, gate_id: str) -> bool:
        """Move a ``retry`` notice to sending before resending; False if not ours to send."""
        rowcount = await self._run(
            "gate notice could not be marked sending",
            channel,
            lambda conn: (
                conn.execute(
                    "UPDATE gate_notices SET state = ?, updated_at = ? "
                    "WHERE channel = ? AND gate_id = ? AND state = ?",
                    (SENDING, self.clock().isoformat(), channel, gate_id, RETRY),
                ).rowcount
            ),
        )
        return rowcount > 0

    async def settle_gate_notice(self, channel: str, gate_id: str, state: str) -> None:
        """Record where a gate notice ended up — ``sent`` · ``retry`` · ``failed``."""
        await self._run(
            "gate notice could not be recorded",
            channel,
            lambda conn: conn.execute(
                "UPDATE gate_notices SET state = ?, updated_at = ? "
                "WHERE channel = ? AND gate_id = ?",
                (state, self.clock().isoformat(), channel, gate_id),
            ),
        )

    async def settle(self, channel: str, run_id: str, state: str) -> None:
        """Record where a watched run ended up — ``sent`` · ``retry`` · ``failed`` · ``closed``."""
        await self._run(
            "run delivery could not be recorded",
            channel,
            lambda conn: conn.execute(
                "UPDATE run_deliveries SET state = ?, updated_at = ? "
                "WHERE channel = ? AND run_id = ?",
                (state, self.clock().isoformat(), channel, run_id),
            ),
        )

    async def prune(
        self, channel: str, retention: timedelta
    ) -> tuple[int, int, int, int, int, int]:
        """Delete finished rows older than ``retention``.

        끝난 행만 지운다 — 처리 중 · 재시도 · ``sending`` (재시작이 다시 보내지 않게 하는 표식) 은
        남긴다. 여섯 표는 한 트랜잭션이다. 세션 매핑은 보존 기간 동안 쓰이지 않았고 그 대화에
        pending 메시지가 없을 때만 지운다 — 그 대화의 다음 메시지는 새 세션을 연다.

        Returns:
            Deleted rows of (inbox, run deliveries, gate notices, turn watches, session map,
            rating prompts).
        """
        # 시각은 모두 같은 UTC isoformat 문자열이라 문자열 비교가 시간순과 같다
        cutoff = (self.clock() - retention).isoformat()

        def work(conn: sqlite3.Connection) -> tuple[int, int, int, int, int, int]:
            conn.execute("BEGIN")
            try:
                inbox = conn.execute(
                    "DELETE FROM inbox WHERE channel = ? AND status = ? AND received_at < ?",
                    (channel, DONE, cutoff),
                ).rowcount
                # 보존 기간보다 오래 남은 pending 메시지는 닫기 전 확인이 이미 접수된 턴의 감시
                # 행을 다시 쓴다 — 그 전달 기록 (어느 행인지 모른다) 을 지우면 끝난 결과를 다시
                # 보낸다. 그런 메시지가 남은 동안은 전달 기록을 지우지 않는다
                stale_pending = conn.execute(
                    "SELECT 1 FROM inbox WHERE channel = ? AND status = ? AND received_at < ?",
                    (channel, PENDING, cutoff),
                ).fetchone()
                deliveries = turns = 0
                if stale_pending is None:
                    deliveries = conn.execute(
                        "DELETE FROM run_deliveries WHERE channel = ? AND state IN (?, ?, ?) "
                        "AND updated_at < ?",
                        (channel, SENT, SEND_FAILED, CLOSED, cutoff),
                    ).rowcount
                    turns = conn.execute(
                        "DELETE FROM turn_watches WHERE channel = ? AND state IN (?, ?, ?) "
                        "AND updated_at < ?",
                        (channel, SENT, SEND_FAILED, CLOSED, cutoff),
                    ).rowcount
                # 아직 감시 중인 run 의 알림을 지우면 다음 poll 이 같은 게이트를 다시 알린다
                notices = conn.execute(
                    "DELETE FROM gate_notices WHERE channel = ? AND state IN (?, ?) "
                    "AND updated_at < ? AND NOT EXISTS ("
                    "SELECT 1 FROM run_deliveries d WHERE d.channel = gate_notices.channel "
                    "AND d.run_id = gate_notices.run_id AND d.state IN (?, ?, ?))",
                    (channel, SENT, SEND_FAILED, cutoff, WATCHING, RETRY, SENDING),
                ).rowcount
                # pending 메시지가 남은 대화의 매핑은 남긴다 — 그 대화의 세션 연속을 끊지 않게
                sessions = conn.execute(
                    "DELETE FROM sessions WHERE channel = ? AND updated_at < ? AND NOT EXISTS ("
                    "SELECT 1 FROM inbox i WHERE i.channel = sessions.channel "
                    "AND i.session_key = sessions.session_key AND i.status = ?)",
                    (channel, cutoff, PENDING),
                ).rowcount
                prompts = conn.execute(
                    "DELETE FROM rating_prompts WHERE channel = ? AND created_at < ?",
                    (channel, cutoff),
                ).rowcount
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            return inbox, deliveries, notices, turns, sessions, prompts

        return await self._run("channel store could not be pruned", channel, work)

    async def close(self) -> None:
        """Close the connection; the next call reopens it. 연결을 닫는다 — 다음 호출이 다시 연다.

        진행 중 쿼리의 잠금 대기 동안 이벤트 루프를 막지 않게 스레드에서 락을 잡는다.
        """
        # shortcut: 종료 직전 취소된 쿼리가 close 뒤에 돌면 연결이 다시 열려 프로세스 종료까지
        # 남는다, 데이터는 일관적
        await asyncio.to_thread(self._close)

    def _close(self) -> None:
        with self._lock:
            if self._conn is not None:
                with contextlib.suppress(sqlite3.Error):
                    self._conn.close()
                self._conn = None
