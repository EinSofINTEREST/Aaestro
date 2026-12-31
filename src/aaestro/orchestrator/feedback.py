"""Run feedback store — computed signals and human ratings per run.

run 마다 신호 (signals) 와 사람의 평가 (ratings) 를 담는 저장소. 프롬프트 · 출력은 담지 않는다 —
``comment`` 외의 문자열은 식별자 · 에러 코드뿐이다.
``comment`` 는 ``repr`` · 로그 · 에러에 싣지 않는다.
"""

from __future__ import annotations

import copy
import json
import sqlite3
import threading
from collections.abc import Collection, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Protocol

from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.core.sqlite import sqlite_transient

if TYPE_CHECKING:
    from aaestro.core.topology import GraphTopology

# 클래스의 ``list`` 메서드가 타입 이름을 가리므로 별칭을 미리 둔다
_Records = list["FeedbackRecord"]
_Rows = list[sqlite3.Row]
_Ratings = list["Rating"]

_SCHEMA = """
CREATE TABLE IF NOT EXISTS run_feedback (
    run_id     TEXT PRIMARY KEY,
    graph      TEXT NOT NULL,
    declared   TEXT NOT NULL,
    signals    TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    seq        INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS run_feedback_seq ON run_feedback (seq);
CREATE TABLE IF NOT EXISTS run_ratings (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id  TEXT NOT NULL,
    rating  TEXT NOT NULL,
    comment TEXT,
    by      TEXT NOT NULL,
    at      REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS run_ratings_run ON run_ratings (run_id);
CREATE TABLE IF NOT EXISTS feedback_seq (
    id    INTEGER PRIMARY KEY CHECK (id = 1),
    value INTEGER NOT NULL
);
INSERT OR IGNORE INTO feedback_seq (id, value) VALUES (1, 0);
"""


@dataclass(frozen=True)
class Rating:
    """One human rating — append-only. ``comment`` is kept out of ``repr``."""

    rating: Literal["up", "down"]
    by: str
    at: float
    comment: str | None = field(default=None, repr=False)


@dataclass(frozen=True)
class FeedbackRecord:
    """Feedback of one run. ``seq`` moves to a new store-wide value on every change.

    run 하나의 피드백. 바뀔 때마다 ``seq`` 가 저장소 전체에서 단조 증가하는 새 값이 된다.
    ``declared`` 는 run 을 시작할 때 그래프가 선언한 신호 이름이다 — 그래프가 나중에 바뀌어도 이
    run 의 평가 · 조회 판정은 이것만 본다.
    """

    run_id: str
    graph: str
    created_at: float
    expires_at: float
    seq: int
    declared: tuple[str, ...]
    signals: dict[str, Any] = field(default_factory=dict)
    ratings: tuple[Rating, ...] = ()


class FeedbackStore(Protocol):
    """Feedback storage contract (same file as the run store, separate tables)."""

    def create(
        self, run_id: str, graph: str, expires_at: float, now: float, declared: Collection[str]
    ) -> bool:
        """Create the record only if absent. Returns False if it already exists."""
        ...

    def set_signals(self, run_id: str, signals: dict[str, Any]) -> bool:
        """Replace signals of an existing record. False if there is no record."""
        ...

    def add_rating(self, run_id: str, rating: Rating) -> int | None:
        """Append a rating and return the record's new ``seq`` — None if there is no record."""
        ...

    def get(self, run_id: str) -> FeedbackRecord | None: ...

    def list(
        self,
        *,
        graph: str | None = None,
        after_seq: int = 0,
        rating: str | None = None,
        limit: int,
    ) -> _Records:
        """Records with ``seq > after_seq`` in ascending ``seq`` order."""
        ...

    def purge(self, now: float, keep: Collection[str]) -> int:
        """Delete records (and ratings) with ``expires_at <= now`` except ``keep``."""
        ...


def run_signals(
    topology: GraphTopology,
    *,
    error_code: str | None,
    nodes: dict[str, dict[str, Any]],
    passes: dict[str, int],
) -> dict[str, Any]:
    """The stored signals of an ended run — only the names the graph declared.

    끝난 run 의 신호 — 그래프가 선언한 이름만 싣는다. ``nodes`` 는 checkpoint 의 ``_feedback``,
    ``passes`` 는 ``_iterations`` 다. ``decisions`` (run 저장소의 결정 이력) · ``human_rating``
    (평가 — 선언한 그래프만 받는다) 은 저장하지 않고, 선언했을 때만 조회 응답에 합친다.
    값은 코드 · 식별자 · 수뿐이다.
    """
    spec = topology.spec.feedback
    declared = () if spec is None else spec.signals
    signals: dict[str, Any] = {}
    if "retries" in declared:
        signals["retries"] = {
            node: {"attempts": entry["attempts"], "error_codes": list(entry["error_codes"])}
            for node, entry in nodes.items()
        }
    if "revision_count" in declared:
        # 상한은 edge 의 source 통과 수로 강제된다 (builder ``_check_iterations``)
        limits: dict[str, int] = {}
        for edge in topology.spec.edges:
            if edge.max_iterations is not None:
                limits[edge.source] = min(
                    limits.get(edge.source, edge.max_iterations), edge.max_iterations
                )
        signals["revision_count"] = {
            node: {
                "passes": passes.get(node, 0),
                "max_iterations": limit,
                "reached": passes.get(node, 0) >= limit,
            }
            for node, limit in limits.items()
        }
    if "errors" in declared:
        signals["errors"] = {
            "run": error_code,
            "nodes": {
                node: {
                    "tool_failures": dict(entry.get("tool_failures", {})),
                    "model_switches": list(entry.get("model_switches", [])),
                }
                for node, entry in nodes.items()
                if entry.get("tool_failures") or entry.get("model_switches")
            },
        }
    return signals


def _copy(record: FeedbackRecord) -> FeedbackRecord:
    # signals 는 가변 dict 라 밖으로 내줄 때 복사해야 호출자 변경이 저장값을 바꾸지 못한다
    return replace(record, signals=copy.deepcopy(record.signals))


@dataclass
class InMemoryFeedbackStore:
    """Thread-safe in-memory store."""

    _records: dict[str, FeedbackRecord] = field(default_factory=dict, init=False)
    _seq: int = field(default=0, init=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False)

    def _bump(self) -> int:
        self._seq += 1
        return self._seq

    def create(
        self, run_id: str, graph: str, expires_at: float, now: float, declared: Collection[str]
    ) -> bool:
        with self._lock:
            if run_id in self._records:
                return False
            self._records[run_id] = FeedbackRecord(
                run_id, graph, now, expires_at, self._bump(), tuple(declared)
            )
            return True

    def set_signals(self, run_id: str, signals: dict[str, Any]) -> bool:
        with self._lock:
            current = self._records.get(run_id)
            if current is None:
                return False
            self._records[run_id] = replace(
                current, signals=copy.deepcopy(signals), seq=self._bump()
            )
            return True

    def add_rating(self, run_id: str, rating: Rating) -> int | None:
        with self._lock:
            current = self._records.get(run_id)
            if current is None:
                return None
            seq = self._bump()
            self._records[run_id] = replace(current, ratings=(*current.ratings, rating), seq=seq)
            return seq

    def get(self, run_id: str) -> FeedbackRecord | None:
        with self._lock:
            found = self._records.get(run_id)
            return None if found is None else _copy(found)

    def list(
        self,
        *,
        graph: str | None = None,
        after_seq: int = 0,
        rating: str | None = None,
        limit: int,
    ) -> _Records:
        with self._lock:
            found = sorted(
                (
                    r
                    for r in self._records.values()
                    if r.seq > after_seq
                    and (graph is None or r.graph == graph)
                    and (rating is None or any(x.rating == rating for x in r.ratings))
                ),
                key=lambda r: r.seq,
            )
        return [_copy(r) for r in found[:limit]]

    def purge(self, now: float, keep: Collection[str]) -> int:
        with self._lock:
            doomed = [
                run_id
                for run_id, r in self._records.items()
                if r.expires_at <= now and run_id not in keep
            ]
            for run_id in doomed:
                del self._records[run_id]
            return len(doomed)


def _storage_error(message: str, err: sqlite3.Error) -> AaestroError:
    # 잠금류 (busy · locked) 만 일시 장애다 — 나머지는 재시도해도 같다
    return AaestroError(
        category=ErrorCategory.STORAGE,
        code=ErrorCode.STOR_003,
        message=message,
        retryable=sqlite_transient(err),
    )


def _undecodable(column: str) -> AaestroError:
    # 손상된 행은 날 JSONDecodeError 대신 영구 STOR_003 으로 올린다 (원본 값은 싣지 않는다)
    return AaestroError(
        category=ErrorCategory.STORAGE,
        code=ErrorCode.STOR_003,
        message=f"feedback {column} could not be decoded",
        retryable=False,
    )


def _decode_signals(raw: str) -> dict[str, Any]:
    try:
        value = json.loads(raw)
        if not isinstance(value, dict):
            raise ValueError("signals is not an object")
    except ValueError as err:
        raise _undecodable("signals") from err
    return value


def _decode_declared(raw: str) -> tuple[str, ...]:
    try:
        value = json.loads(raw)
        if not isinstance(value, list) or not all(isinstance(name, str) for name in value):
            raise ValueError("declared is not a list of names")
    except ValueError as err:
        raise _undecodable("declared signals") from err
    return tuple(value)


@dataclass
class SqliteFeedbackStore:
    """SQLite store — pass the run store's database path to share the file."""

    path: str | Path = ":memory:"
    _conn: sqlite3.Connection = field(init=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False)

    def __post_init__(self) -> None:
        try:
            self._conn = sqlite3.connect(
                str(self.path), isolation_level=None, check_same_thread=False
            )
            self._conn.row_factory = sqlite3.Row
            self._conn.executescript(_SCHEMA)
        except sqlite3.Error as err:
            conn = getattr(self, "_conn", None)
            if conn is not None:
                conn.close()
            raise _storage_error("feedback store could not be opened", err) from err

    @contextmanager
    def _tx(self, *, write: bool = True) -> Iterator[sqlite3.Connection]:
        """Serialize threads, open a transaction (write: lock up front), map errors.

        읽기는 deferred BEGIN — 쓰기 락 없이 행과 평가를 한 스냅샷 (rollback journal 에서는
        읽기 락이 끝날 때까지 다른 연결의 쓰기 커밋이 대기) 으로 읽는다.
        """
        with self._lock:
            try:
                self._conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                try:
                    yield self._conn
                    self._conn.execute("COMMIT")
                except BaseException:
                    # 롤백 실패가 원래 예외를 가리지 않게 한다
                    with suppress(sqlite3.Error):
                        self._conn.execute("ROLLBACK")
                    raise
            except sqlite3.Error as err:
                raise _storage_error("feedback store operation failed", err) from err

    def _next_seq(self) -> int:
        self._conn.execute("UPDATE feedback_seq SET value = value + 1")
        row = self._conn.execute("SELECT value FROM feedback_seq").fetchone()
        return int(row["value"])

    def create(
        self, run_id: str, graph: str, expires_at: float, now: float, declared: Collection[str]
    ) -> bool:
        with self._tx() as conn:
            if conn.execute("SELECT 1 FROM run_feedback WHERE run_id = ?", (run_id,)).fetchone():
                return False
            conn.execute(
                "INSERT INTO run_feedback (run_id, graph, declared, created_at, expires_at, seq)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (run_id, graph, json.dumps(list(declared)), now, expires_at, self._next_seq()),
            )
            return True

    def set_signals(self, run_id: str, signals: dict[str, Any]) -> bool:
        with self._tx() as conn:
            if not conn.execute(
                "SELECT 1 FROM run_feedback WHERE run_id = ?", (run_id,)
            ).fetchone():
                return False  # 없는 run 은 seq 를 소비하지 않는다
            conn.execute(
                "UPDATE run_feedback SET signals = ?, seq = ? WHERE run_id = ?",
                (json.dumps(signals), self._next_seq(), run_id),
            )
            return True

    def add_rating(self, run_id: str, rating: Rating) -> int | None:
        with self._tx() as conn:
            if not conn.execute(
                "SELECT 1 FROM run_feedback WHERE run_id = ?", (run_id,)
            ).fetchone():
                return None
            seq = self._next_seq()
            conn.execute("UPDATE run_feedback SET seq = ? WHERE run_id = ?", (seq, run_id))
            conn.execute(
                "INSERT INTO run_ratings (run_id, rating, comment, by, at) VALUES (?, ?, ?, ?, ?)",
                (run_id, rating.rating, rating.comment, rating.by, rating.at),
            )
            return seq

    def get(self, run_id: str) -> FeedbackRecord | None:
        with self._tx(write=False) as conn:
            rows = conn.execute("SELECT * FROM run_feedback WHERE run_id = ?", (run_id,)).fetchall()
            return self._load(rows)[0] if rows else None

    def list(
        self,
        *,
        graph: str | None = None,
        after_seq: int = 0,
        rating: str | None = None,
        limit: int,
    ) -> _Records:
        where = ["seq > ?"]
        args: list[Any] = [after_seq]
        if graph is not None:
            where.append("graph = ?")
            args.append(graph)
        if rating is not None:
            where.append("run_id IN (SELECT run_id FROM run_ratings WHERE rating = ?)")
            args.append(rating)
        with self._tx(write=False) as conn:
            rows = conn.execute(
                f"SELECT * FROM run_feedback WHERE {' AND '.join(where)}"  # noqa: S608
                " ORDER BY seq LIMIT ?",
                (*args, limit),
            ).fetchall()
            return self._load(rows)

    def _load(self, rows: _Rows) -> _Records:
        ratings: dict[str, _Ratings] = {row["run_id"]: [] for row in rows}
        for run_id in ratings:
            for r in self._conn.execute(
                "SELECT rating, comment, by, at FROM run_ratings WHERE run_id = ? ORDER BY id",
                (run_id,),
            ):
                ratings[run_id].append(Rating(r["rating"], r["by"], r["at"], r["comment"]))
        return [
            FeedbackRecord(
                run_id=row["run_id"],
                graph=row["graph"],
                created_at=row["created_at"],
                expires_at=row["expires_at"],
                seq=row["seq"],
                declared=_decode_declared(row["declared"]),
                signals=_decode_signals(row["signals"]),
                ratings=tuple(ratings[row["run_id"]]),
            )
            for row in rows
        ]

    def purge(self, now: float, keep: Collection[str]) -> int:
        with self._tx() as conn:
            doomed = [
                row["run_id"]
                for row in conn.execute(
                    "SELECT run_id FROM run_feedback WHERE expires_at <= ?", (now,)
                )
                if row["run_id"] not in keep
            ]
            for run_id in doomed:
                conn.execute("DELETE FROM run_ratings WHERE run_id = ?", (run_id,))
                conn.execute("DELETE FROM run_feedback WHERE run_id = ?", (run_id,))
            return len(doomed)

    def close(self) -> None:
        try:
            self._conn.close()
        except sqlite3.Error as err:
            raise _storage_error("feedback store could not be closed", err) from err
