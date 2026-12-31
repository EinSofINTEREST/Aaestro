"""Memory storage backends.

저장소 계약과 SQLite 구현. append-only 를 저장소 수준에서 강제한다 —
계약을 코드 규율로만 지키면 결국 누군가 UPDATE 를 쓴다.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from enum import StrEnum
from functools import wraps
from itertools import batched
from typing import TYPE_CHECKING, Any, Final, Protocol, runtime_checkable

import structlog

from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.core.sqlite import sqlite_transient
from aaestro.memory.entry import MAX_CONTENT_BYTES, MemoryEntry

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from datetime import datetime

    from aaestro.modules.memoryset import MemoryKind

log = structlog.get_logger(__name__)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS memory_entries (
    entry_id   TEXT PRIMARY KEY,
    space      TEXT NOT NULL,
    kind       TEXT NOT NULL,
    content    TEXT NOT NULL,
    tags       TEXT NOT NULL DEFAULT '',
    agent      TEXT NOT NULL,
    run_id     TEXT,
    task_id    TEXT,
    node_id    TEXT,
    created_at TEXT NOT NULL,
    importance REAL NOT NULL,
    supersedes TEXT
);
CREATE INDEX IF NOT EXISTS idx_memory_space ON memory_entries(space, created_at);
CREATE INDEX IF NOT EXISTS memory_entries_supersedes ON memory_entries(supersedes, space);

-- append-only 를 저장소가 강제한다. retention 삭제는 이 트리거를 우회하는
-- 전용 경로(purge)로만 수행한다
CREATE TRIGGER IF NOT EXISTS memory_entries_no_update
BEFORE UPDATE ON memory_entries
BEGIN
    SELECT RAISE(ABORT, 'memory entries are append-only');
END;

-- 운영자의 비활성화 · 복원 기록 (#1031). 항목의 현재 상태는 그 항목의 마지막 행이다 —
-- 행을 고치지 않고 쌓아 누가 언제 왜 바꿨는지가 남는다. 항목과 함께 지우는 길은 purge 뿐이다
CREATE TABLE IF NOT EXISTS memory_tombstones (
    seq        INTEGER PRIMARY KEY AUTOINCREMENT,
    entry_id   TEXT NOT NULL,
    space      TEXT NOT NULL,
    op         TEXT NOT NULL CHECK (op IN ('deactivate', 'restore')),
    reason     TEXT NOT NULL,
    decided_by TEXT NOT NULL,
    at         TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS memory_tombstones_entry ON memory_tombstones(space, entry_id, seq);

CREATE TRIGGER IF NOT EXISTS memory_tombstones_no_update
BEFORE UPDATE ON memory_tombstones
BEGIN
    SELECT RAISE(ABORT, 'memory tombstones are append-only');
END;

-- 정리 질문의 판정 기록 (#1220). 질문 ref 마다 한 번 판정된 항목은 다시 묻지 않고, 저장된 reject 는
-- 나중에 적용된다 — 행을 고치지 않고 쌓는다. 항목과 함께 지우는 길은 purge 뿐이다
CREATE TABLE IF NOT EXISTS memory_judgments (
    seq          INTEGER PRIMARY KEY AUTOINCREMENT,
    entry_id     TEXT NOT NULL,
    space        TEXT NOT NULL,
    question_ref TEXT NOT NULL,
    band         TEXT NOT NULL CHECK (band IN ('act', 'uncertain', 'reject')),
    probability  REAL NOT NULL,
    at           TEXT NOT NULL
);
-- 항목은 질문 ref 마다 한 번만 판정된다 — 겹친 회차의 늦은 판정은 버리고 먼저 온 것이 남는다
CREATE UNIQUE INDEX IF NOT EXISTS memory_judgments_once
    ON memory_judgments(space, question_ref, entry_id);

CREATE TRIGGER IF NOT EXISTS memory_judgments_no_update
BEFORE UPDATE ON memory_judgments
BEGIN
    SELECT RAISE(ABORT, 'memory judgments are append-only');
END;
"""


class TombstoneOp(StrEnum):
    """What an operator did to an entry — the last recorded op is its state."""

    DEACTIVATE = "deactivate"
    RESTORE = "restore"


LAST_TOMBSTONE_OP: Final = (
    "(SELECT t.op FROM memory_tombstones t WHERE t.space = memory_entries.space "
    "AND t.entry_id = memory_entries.entry_id ORDER BY t.seq DESC LIMIT 1)"
)
"""``memory_entries`` 행의 마지막 기록 op (없으면 NULL) — 두 백엔드가 같은 SQL 을 쓴다."""

ACTIVE_ONLY_SQL: Final = f" AND COALESCE({LAST_TOMBSTONE_OP}, 'restore') <> 'deactivate'"
"""``list_space(active_only=True)`` 가 붙이는 조건 — 마지막 기록이 비활성화인 항목을 뺀다."""

UNJUDGED_SQL: Final = (
    " AND NOT EXISTS (SELECT 1 FROM memory_judgments j WHERE j.space = memory_entries.space "
    "AND j.entry_id = memory_entries.entry_id AND j.question_ref = {param})"
)
"""``curation_candidates`` 의 조건 — 그 질문 ref 로 판정된 항목을 뺀다. ``{param}`` 은 백엔드의
바인드 표기다."""

PENDING_REJECTS_SQL: Final = (
    "SELECT j.entry_id FROM memory_judgments j "
    "WHERE j.space = {param} AND j.question_ref = {param} AND j.band = 'reject' "
    "AND EXISTS (SELECT 1 FROM memory_entries e WHERE e.space = j.space "
    "AND e.entry_id = j.entry_id{kinds}) "
    "AND NOT EXISTS (SELECT 1 FROM memory_tombstones t WHERE t.space = j.space "
    "AND t.entry_id = j.entry_id) "
    "GROUP BY j.entry_id ORDER BY MIN(j.seq) LIMIT {param}"
)
"""``pending_rejects`` 의 쿼리 — 기록이 하나라도 있는 항목 (이미 비활성화 · 운영자가 복원) 은 뺀다.
``{param}`` 은 백엔드의 바인드 표기, ``{kinds}`` 는 보호 kind 를 빼는 조각 (``e.kind`` 조건) 이다 —
``LIMIT`` 앞에서 걸러 보호된 항목이 상한 자리를 차지하지 않는다."""


PURGEABLE_SQL: Final = (
    "SELECT e.entry_id FROM memory_entries e JOIN memory_tombstones t "
    "ON t.space = e.space AND t.entry_id = e.entry_id "
    "WHERE e.space = {param} AND t.seq = (SELECT MAX(u.seq) FROM memory_tombstones u "
    "WHERE u.space = e.space AND u.entry_id = e.entry_id) "
    "AND t.op = 'deactivate' AND t.decided_by LIKE {param} AND t.at < {param} "
    "AND NOT EXISTS (SELECT 1 FROM memory_entries r WHERE r.space = e.space "
    "AND r.entry_id = e.supersedes){kinds} "
    "ORDER BY t.seq LIMIT {param}"
)
"""``curation_purgeable`` 의 쿼리 — 마지막 기록이 그 결정 주체의 비활성화이고 유예가 지난 항목.
같은 space 에 아직 저장된 항목을 ``supersedes`` 로 대체하는 항목은 뺀다 (운영자 delete 와 같은
규칙 — 지우면 가리던 옛 내용이 되살아난다, 09 Entry Rules 1). ``at`` 은 UTC ISO 문자열이라 글자
비교가 시각 비교다. ``{param}`` 은 백엔드의 바인드 표기,
``{kinds}`` 는 보호 kind 를 빼는 조각이다."""


def storage_error(message: str, *, space: str, agent: str, **details: Any) -> AaestroError:
    """저장 실패를 구조화 에러로 만든다."""
    return AaestroError(
        category=ErrorCategory.MEMORY,
        code=ErrorCode.MEM_002,
        message=message,
        agent=agent,
        details={"memory_space": space, **details},
    )


@runtime_checkable
class MemoryStore(Protocol):
    """Storage contract for memory entries.

    메모리 저장 계약. 백엔드 교체 시 이 계약은 바뀌지 않는다.
    """

    def append(self, entry: MemoryEntry) -> MemoryEntry:
        """항목을 추가한다 — 기존 항목은 절대 수정하지 않는다.

        ``created_at`` 은 UTC 여야 한다 — 저장소는 그 ISO 문자열 순으로 정렬한다 (``list_space`` ·
        ``latest_of_chain`` · ``curation_candidates``). 서비스 경로는 UTC 로 정규화해 쓰고, 저장소를
        직접 부르는 쪽이 다른 offset 을 섞으면 그 순서가 틀린다.
        """
        ...

    def get(self, entry_id: str) -> MemoryEntry | None:
        """항목 하나를 조회한다."""
        ...

    def space_of(self, entry_id: str) -> str | None:
        """항목이 속한 space id — 없는 id 는 ``None``.

        행을 항목으로 만들지 않는다: 호출자가 그 space 를 읽을 수 있는지 정하기 **전에** 부르는
        조회라서, 남의 행의 내용 (과 그 손상 여부) 이 답을 바꾸면 안 된다.
        """
        ...

    def get_many(self, entry_ids: Sequence[str]) -> dict[str, MemoryEntry]:
        """id 들의 항목을 한 번에 조회한다 — 저장소에 없는 id 는 결과에 빠진다.

        검색 hit 을 materialize 하는 경로다. 쿼리 한 번이어야 한다 (hit 마다 왕복하지 않는다).
        """
        ...

    def superseded(self, space: str, entry_ids: Sequence[str]) -> set[str]:
        """``space`` 안에서 다른 항목이 ``supersedes`` 로 가리키는 id — 정정으로 대체된 항목이다.

        정정은 **같은 space 의 항목만** 대체한다 — 다른 space 에서 낸 정정이 이 space 의 기억을
        숨기면 자기 권한 밖에 영향을 준다. 쿼리 한 번이어야 하고, 빈 입력은 빈 set 이다.
        """
        ...

    def deactivated(self, space: str, entry_ids: Sequence[str]) -> set[str]:
        """``space`` 안에서 마지막 기록이 비활성화인 id — 운영자가 숨긴 항목이다 (#1031).

        ``superseded`` 와 같은 결이다: 같은 space 의 기록만 보고, 쿼리 한 번 (sqlite 는 바인드
        변수 상한 때문에 묶음마다) 이며, 빈 입력은 빈 set.
        """
        ...

    def tombstoned(self, space: str, entry_ids: Sequence[str]) -> set[str]:
        """``space`` 안에서 비활성화 · 복원 기록이 **하나라도** 있는 id — 운영자가 손댄 항목이다.

        ``pending_rejects`` 가 빼는 항목과 같은 조건이다 — 정리 미리보기 (#1238) 가 새 reject 를
        실제 회차처럼 거르는 데 쓴다. 쿼리 한 번 (sqlite 는 묶음마다), 빈 입력은 빈 set.
        """
        ...

    def tombstone(
        self,
        space: str,
        entry_id: str,
        *,
        op: TombstoneOp,
        reason: str,
        decided_by: str,
        at: datetime,
    ) -> None:
        """운영자의 비활성화 · 복원을 기록한다 — 행을 고치지 않고 쌓는다 (마지막 행이 상태다)."""
        ...

    def record_judgments(
        self,
        space: str,
        question_ref: str,
        judgments: Sequence[tuple[str, str, float]],
        *,
        at: datetime,
    ) -> None:
        """정리 질문의 판정 ``(entry_id, band, probability)`` 묶음을 한 트랜잭션으로 쌓는다.

        빈 입력은 아무것도 하지 않는다. 행을 고치지 않는다 — 판정은 기록이다. 항목은 질문 ref
        마다 한 번만 판정된다: 이미 판정이 있는 ``(space, question_ref, entry_id)`` 의 판정은 조용히
        버리고 먼저 온 것을 남긴다 (겹친 회차 — 프로세스 사이에서도 유일 제약이 가른다). 그 밖의
        거절 (모르는 band) 은 묶음 전체가 남지 않는다.
        """
        ...

    def judged(self, space: str, question_ref: str, entry_ids: Sequence[str]) -> set[str]:
        """``space`` 안에서 ``question_ref`` 로 판정이 기록된 id — 쿼리 한 번, 빈 입력은 빈 set."""
        ...

    def curation_candidates(
        self,
        space: str,
        question_ref: str,
        *,
        exclude_kinds: Sequence[MemoryKind],
        limit: int,
    ) -> tuple[MemoryEntry, ...]:
        """정리 질문에 물을 항목 — 오래된 순 (``created_at``, 동률은 ``entry_id``), ``limit`` 개.

        비활성화된 항목 · 그 질문 ref 로 이미 판정된 항목 · ``exclude_kinds`` 의 항목은 뺀다.
        쿼리 한 번이다.
        """
        ...

    def pending_rejects(
        self,
        space: str,
        question_ref: str,
        *,
        exclude_kinds: Sequence[MemoryKind],
        limit: int,
    ) -> tuple[str, ...]:
        """``question_ref`` 로 reject 가 기록됐지만 아직 적용되지 않은 id — 판정 순, 쿼리 한 번.

        항목이 이 space 에 남아 있고 비활성화 · 복원 기록이 **하나도 없는** 것만이다 — 운영자가
        복원한 항목을 다시 비활성화하지 않는다. 지금의 보호 kind (``exclude_kinds``) 항목은 기록 때
        보호되지 않았어도 뺀다 — ``limit`` 을 세기 전에 거른다.
        """
        ...

    def curation_purgeable(
        self,
        space: str,
        *,
        decided_by_prefix: str,
        before: datetime,
        exclude_kinds: Sequence[MemoryKind],
        limit: int,
    ) -> tuple[str, ...]:
        """유예가 지나 지워도 되는 정리 비활성화 항목 id — 비활성화 순, ``limit`` 개, 쿼리 한 번.

        마지막 기록이 ``decided_by_prefix`` 로 시작하는 결정 주체의 비활성화이고 그 시각이
        ``before`` 보다 앞선 항목만이다 — 운영자 비활성화 · 복원된 항목은 빠진다. 같은 space 에
        아직 저장된 항목을 대체하는 항목과 지금의 보호 kind (``exclude_kinds``) 항목도 뺀다
        (``PURGEABLE_SQL``).
        """
        ...

    def count_space(self, space: str) -> int:
        """space 에 저장된 항목 수 (비활성화 포함) — 정리 회차의 ``trigger_entries`` 비교용."""
        ...

    def list_space(
        self,
        space: str,
        *,
        kinds: Sequence[MemoryKind] | None = None,
        limit: int | None = 100,
        active_only: bool = False,
    ) -> tuple[MemoryEntry, ...]:
        """space 의 항목을 최신순으로 조회한다 — ``limit=None`` 이면 전부.

        ``active_only`` 면 비활성화된 항목을 빼고 센다 (``limit`` 이 빈자리 없이 채워진다).
        """
        ...

    def spaces(self) -> tuple[str, ...]:
        """항목이 하나라도 있는 space 들 — 재시작 뒤 인덱스를 다시 채울 대상이다."""
        ...

    def latest_of_chain(self, space: str, entry_id: str) -> MemoryEntry | None:
        """``space`` 안에서 정정 체인의 최신 항목 — supersedes 로 대체된 항목은 건너뛴다.

        체인은 **space 를 넘지 않는다** (``superseded`` 와 같은 규칙): 시작 항목이 이 space 에
        없으면 ``None`` 이고 — 없는 id 와 답이 같다 — 다른 space 에서 낸 정정은 후속이 아니다.
        다른 space 의 행은 읽지도 않는다.
        """
        ...

    def purge(self, entry_ids: Sequence[str]) -> int:
        """항목과 그 비활성화 · 판정 기록을 지운다 — retention 정리와 운영자 delete 전용이다."""
        ...

    def close(self) -> None:
        """연결을 정리한다 — 백엔드가 살아있는 연결을 소유할 수 있다."""
        ...


def validate_entry(entry: MemoryEntry) -> None:
    """Check the storage invariants before writing.

    저장 전 불변식을 확인합니다.

    Args:
        entry: The entry about to be stored.

    Raises:
        AaestroError: MEMORY/``MEM_002`` if provenance is missing or the
            content exceeds the size cap.
    """
    if not entry.source.agent:
        raise storage_error("memory entry requires provenance", space=entry.space, agent="unknown")

    size = len(entry.content.encode("utf-8"))
    if size > MAX_CONTENT_BYTES:
        # 대용량 원문을 그대로 담으면 검색 품질과 주입 비용이 함께 망가진다
        raise storage_error(
            "memory content exceeds the size cap",
            space=entry.space,
            agent=entry.source.agent,
            size_bytes=size,
            limit_bytes=MAX_CONTENT_BYTES,
        )


UNCONVERTED_METHODS: Final = frozenset({"close"})
"""변환하지 않는 계약 메서드 — 연결 정리는 쿼리가 아니고, 실패해도 호출자가 할 일이 없다."""

WRITE_METHODS: Final = frozenset({"append", "purge", "tombstone", "record_judgments"})
"""저장소를 바꾸는 메서드 — 실패는 ``MEM_002``. 나머지 쿼리 메서드의 실패는 ``MEM_004``."""

SPACE_SCOPED_METHODS: Final = frozenset(
    {
        "superseded",
        "deactivated",
        "tombstone",
        "list_space",
        "latest_of_chain",
        "record_judgments",
        "judged",
        "curation_candidates",
        "pending_rejects",
        "curation_purgeable",
        "count_space",
    }
)
"""첫 인자가 space id 인 메서드 — 실패 사유에 어느 space 였는지 싣는다."""


def query_methods() -> tuple[str, ...]:
    """``MemoryStore`` 계약에서 드라이버를 부르는 메서드 이름.

    계약에서 뽑는다 — 목록을 따로 적으면 계약에 메서드가 늘 때 변환이 빠진다.
    """
    return tuple(
        name
        for name, member in vars(MemoryStore).items()
        if callable(member) and not name.startswith("_") and name not in UNCONVERTED_METHODS
    )


def query_failure(op: str, args: Sequence[Any], *, retryable: bool = False) -> AaestroError:
    """저장소 실패 하나를 구조화 에러로 만든다 — 쓰기는 ``MEM_002``, 읽기는 ``MEM_004``.

    싣는 것은 연산 이름과 space · 항목 식별자까지다. 쿼리 인자와 행의 내용은 싣지 않는다.
    """
    first = args[0] if args else None
    details: dict[str, Any] = {"op": op}
    message = "failed to query memory store"
    if isinstance(first, MemoryEntry):
        details = {"memory_space": first.space, "entry_id": first.entry_id}
        message = "failed to store memory entry"
    elif op in SPACE_SCOPED_METHODS and isinstance(first, str):
        details["memory_space"] = first
    if op in WRITE_METHODS and not isinstance(first, MemoryEntry):
        message = "failed to modify memory store"
    return AaestroError(
        category=ErrorCategory.MEMORY,
        code=ErrorCode.MEM_002 if op in WRITE_METHODS else ErrorCode.MEM_004,
        message=message,
        agent=first.source.agent if isinstance(first, MemoryEntry) else None,
        retryable=retryable,
        details=details,
    )


@dataclass(frozen=True)
class DriverErrors:
    """What a backend's driver raises, and how the conversion point reads it.

    Attributes:
        base: 드라이버의 예외 기반 클래스 — 이것만 드라이버 실패로 잡는다.
        transient: 드라이버 실패 하나가 운영 계열 (연결 끊김 · 잠금 · 타임아웃) 인지 —
            다시 걸어볼 만한 실패다. 무결성 · 프로그래밍 · 데이터 오류는 다시 걸어도 같다.
            예외 타입이 아니라 판정 함수다: 드라이버마다 한 타입에 둘이 섞인다 (SQLite 의
            ``OperationalError`` 는 잠금과 없는 테이블을 함께 담는다).
        recover: 실패한 쿼리 뒤의 뒷정리 (열린 트랜잭션 rollback, 끊긴 연결 다시 열기) —
            필요한 백엔드만 준다.
        prepare: 쿼리 앞의 준비 (끊긴 채 남은 연결 다시 열기) — 실패 뒤의 다시 열기마저 실패했을
            때, 다음 호출이 닫힌 연결로 한 번 더 실패하지 않게 한다. 실패하면 그 호출의 실패다.
    """

    base: type[Exception]
    transient: Callable[[Exception], bool] = lambda _err: False
    recover: Callable[[Any], None] | None = None
    prepare: Callable[[Any], None] | None = None


def converts_driver_errors[S](driver: DriverErrors) -> Callable[[type[S]], type[S]]:
    """Wrap every query method of a store so failures leave as ``AaestroError``.

    저장소 구현의 **유일한 변환 지점**. 계약의 쿼리 메서드 전부를 감싸므로 메서드마다 ``try`` 를
    두지 않고, 계약에 메서드가 늘면 구현이 그것을 갖추는 순간 함께 감싸진다.

    잡는 것은 둘이다: 드라이버 예외, 그리고 읽기 메서드가 행을 항목으로 바꾸다 낸
    ``ValueError`` (손상된 행 — pydantic 검증 실패 포함). 그 밖의 예외와 ``AaestroError`` 는
    그대로 지난다.

    Args:
        driver: The backend's driver error classes and recovery hook.

    Returns:
        The class decorator.

    Raises:
        TypeError: If the class does not define a contract query method itself.
    """

    def convert(cls: type[S]) -> type[S]:
        own = vars(cls)
        for name in query_methods():
            if name not in own:
                # 상속받은 메서드는 부모 쪽에서 이미 감싸였거나 전혀 감싸이지 않았다 —
                # 어느 쪽인지 여기서 알 수 없으므로 조용히 넘어가지 않는다
                raise TypeError(
                    f"{cls.__name__} must define MemoryStore.{name} itself "
                    "for its driver errors to be converted"
                )
            setattr(cls, name, _converting(name, own[name], driver))
        return cls

    return convert


def _converting(op: str, method: Callable[..., Any], driver: DriverErrors) -> Callable[..., Any]:
    corrupt_row: tuple[type[Exception], ...] = () if op in WRITE_METHODS else (ValueError,)

    @wraps(method)
    def call(self: Any, *args: Any, **kwargs: Any) -> Any:
        try:
            if driver.prepare is not None:
                driver.prepare(self)
            return method(self, *args, **kwargs)
        except driver.base as err:
            _recover(self, driver, op)
            retryable = driver.transient(err)
            raise query_failure(op, args, retryable=retryable) from err
        except corrupt_row as err:
            # 손상된 행은 다시 읽어도 같다. 원인은 체인에만 두고 에러 본문에는 싣지 않는다 —
            # 검증 실패의 글은 행의 값을 인용한다
            raise query_failure(op, args) from err

    return call


def _recover(store: Any, driver: DriverErrors, op: str) -> None:
    """실패한 쿼리 뒤 백엔드의 뒷정리를 돌린다 — 뒷정리의 실패가 원래 실패를 가리지 않게 한다."""
    if driver.recover is None:
        return
    try:
        driver.recover(store)
    except driver.base as err:
        log.warning("memory store recovery failed", op=op, exc_info=err)


def _rollback(store: SqliteMemoryStore) -> None:
    """실패한 문장이 연 트랜잭션을 버린다.

    남겨 두면 다음에 성공한 호출의 commit 이 실패한 호출의 앞부분 (묶음 삭제의 앞 묶음) 을
    함께 확정한다.
    """
    store._conn.rollback()  # noqa: SLF001 — 같은 모듈의 구현 내부다


def like_prefix(prefix: str) -> str:
    """LIKE 접두 패턴 — 접두사에 와일드카드가 있으면 거절한다 (상수만 받는다)."""
    if "%" in prefix or "_" in prefix:
        raise ValueError("decided_by_prefix must not contain LIKE wildcards")
    return prefix + "%"


# SQLite 의 바인드 변수 상한은 빌드마다 다르다 (3.32 이전 999, 이후 32766) —
# 낮은 쪽 아래로 잡아 ID 묶음이 아무리 커도 `IN (?, …)` 문이 상한을 넘지 않게 한다
SQLITE_BATCH_SIZE = 500


def superseded_sql(count: int) -> str:
    """``superseded`` 의 쿼리 — 구현과 색인 plan 테스트가 같은 문자열을 쓴다."""
    placeholders = ", ".join("?" for _ in range(count))
    return (
        "SELECT DISTINCT supersedes FROM memory_entries "  # noqa: S608
        f"WHERE space = ? AND supersedes IN ({placeholders})"
    )


def deactivated_sql(count: int) -> str:
    """``deactivated`` 의 쿼리 — 각 id 의 (같은 space 안) 마지막 기록이 비활성화인지 본다."""
    placeholders = ", ".join("?" for _ in range(count))
    return (
        "SELECT t.entry_id FROM memory_tombstones t "  # noqa: S608
        f"WHERE t.space = ? AND t.entry_id IN ({placeholders}) AND t.op = 'deactivate' "
        "AND t.seq = (SELECT MAX(u.seq) FROM memory_tombstones u "
        "WHERE u.space = t.space AND u.entry_id = t.entry_id)"
    )


def successor_sql() -> str:
    """정정 체인의 후속 한 건 — 구현과 색인 plan 테스트가 같은 문자열을 쓴다.

    ``space`` 조건이 없으면 다른 space 에서 낸 정정이 이 space 의 기억을 가린다.
    색인을 지정한다: 정렬을 피하려는 planner 가 ``(space, created_at)`` 색인을 골라 space 전체를
    훑는다 — 같은 항목의 정정은 몇 건뿐이라 그것만 찾아 정렬하는 쪽이 싸다.
    """
    return (
        "SELECT * FROM memory_entries INDEXED BY memory_entries_supersedes "
        "WHERE supersedes = ? AND space = ? "
        "ORDER BY created_at DESC, rowid DESC LIMIT 1"
    )


@converts_driver_errors(
    DriverErrors(base=sqlite3.Error, transient=sqlite_transient, recover=_rollback)
)
@dataclass
class SqliteMemoryStore:
    """SQLite-backed memory store (dev).

    개발 환경용 SQLite 저장소. 논리적 space 분리로 격리를 구현한다.
    """

    path: str = ":memory:"
    _conn: sqlite3.Connection = field(init=False)

    def __post_init__(self) -> None:
        # 기동 (warm) 은 메인 스레드, 서빙은 저장소 worker 스레드다 — 겹치지 않고 직렬이다 (#1039)
        self._conn = sqlite3.connect(self.path, uri=True, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(_SCHEMA)
        self._conn.commit()

    def append(self, entry: MemoryEntry) -> MemoryEntry:
        """Store one entry.

        항목 하나를 저장합니다 — 저장은 즉시 commit 되고, 인덱싱은 별도입니다.

        Args:
            entry: The entry to store.

        Returns:
            The stored entry.

        Raises:
            AaestroError: MEMORY/``MEM_002`` on validation or storage failure.
        """
        validate_entry(entry)
        self._conn.execute(
            "INSERT INTO memory_entries "
            "(entry_id, space, kind, content, tags, agent, run_id, task_id, "
            " node_id, created_at, importance, supersedes) "
            "VALUES (:entry_id, :space, :kind, :content, :tags, :agent, :run_id, "
            " :task_id, :node_id, :created_at, :importance, :supersedes)",
            entry.to_row(),
        )
        self._conn.commit()
        return entry

    def get(self, entry_id: str) -> MemoryEntry | None:
        """항목 하나를 조회한다."""
        row = self._conn.execute(
            "SELECT * FROM memory_entries WHERE entry_id = ?", (entry_id,)
        ).fetchone()
        return MemoryEntry.from_row(dict(row)) if row else None

    def space_of(self, entry_id: str) -> str | None:
        """항목이 속한 space id — 행을 항목으로 만들지 않는다."""
        row = self._conn.execute(
            "SELECT space FROM memory_entries WHERE entry_id = ?", (entry_id,)
        ).fetchone()
        return str(row["space"]) if row else None

    def get_many(self, entry_ids: Sequence[str]) -> dict[str, MemoryEntry]:
        """id 들의 항목을 쿼리 한 번으로 조회한다 — 없는 id 는 결과에 빠진다."""
        if not entry_ids:
            return {}
        found: dict[str, MemoryEntry] = {}
        for batch in batched(entry_ids, SQLITE_BATCH_SIZE):
            placeholders = ", ".join("?" for _ in batch)
            rows = self._conn.execute(
                f"SELECT * FROM memory_entries WHERE entry_id IN ({placeholders})",  # noqa: S608
                list(batch),
            ).fetchall()
            for row in rows:
                entry = MemoryEntry.from_row(dict(row))
                found[entry.entry_id] = entry
        return found

    def superseded(self, space: str, entry_ids: Sequence[str]) -> set[str]:
        """같은 space 안에서 다른 항목이 ``supersedes`` 로 가리키는 id — 쿼리 한 번."""
        if not entry_ids:
            return set()
        result: set[str] = set()
        for batch in batched(entry_ids, SQLITE_BATCH_SIZE):
            rows = self._conn.execute(superseded_sql(len(batch)), [space, *batch]).fetchall()
            result.update(str(row["supersedes"]) for row in rows)
        return result

    def deactivated(self, space: str, entry_ids: Sequence[str]) -> set[str]:
        """같은 space 안에서 마지막 기록이 비활성화인 id — 묶음마다 쿼리 한 번."""
        if not entry_ids:
            return set()
        result: set[str] = set()
        for batch in batched(entry_ids, SQLITE_BATCH_SIZE):
            rows = self._conn.execute(deactivated_sql(len(batch)), [space, *batch]).fetchall()
            result.update(str(row["entry_id"]) for row in rows)
        return result

    def tombstoned(self, space: str, entry_ids: Sequence[str]) -> set[str]:
        """같은 space 안에서 비활성화 · 복원 기록이 있는 id — 묶음마다 쿼리 한 번."""
        if not entry_ids:
            return set()
        result: set[str] = set()
        for batch in batched(entry_ids, SQLITE_BATCH_SIZE):
            placeholders = ", ".join("?" for _ in batch)
            rows = self._conn.execute(
                "SELECT DISTINCT entry_id FROM memory_tombstones "  # noqa: S608
                f"WHERE space = ? AND entry_id IN ({placeholders})",
                [space, *batch],
            ).fetchall()
            result.update(str(row["entry_id"]) for row in rows)
        return result

    def tombstone(
        self,
        space: str,
        entry_id: str,
        *,
        op: TombstoneOp,
        reason: str,
        decided_by: str,
        at: datetime,
    ) -> None:
        """비활성화 · 복원 기록 한 줄을 쌓는다."""
        self._conn.execute(
            "INSERT INTO memory_tombstones (entry_id, space, op, reason, decided_by, at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (entry_id, space, str(op), reason, decided_by, at.isoformat()),
        )
        self._conn.commit()

    def record_judgments(
        self,
        space: str,
        question_ref: str,
        judgments: Sequence[tuple[str, str, float]],
        *,
        at: datetime,
    ) -> None:
        """판정 묶음을 한 트랜잭션으로 쌓는다 — 실패하면 묶음 전체가 남지 않는다."""
        if not judgments:
            return
        stamp = at.isoformat()
        self._conn.executemany(
            "INSERT INTO memory_judgments (entry_id, space, question_ref, band, probability, at) "
            "VALUES (?, ?, ?, ?, ?, ?) "
            # OR IGNORE 는 band CHECK 위반까지 삼킨다 — 충돌 대상을 유일 키로 좁힌다
            "ON CONFLICT (space, question_ref, entry_id) DO NOTHING",
            [
                (entry_id, space, question_ref, band, probability, stamp)
                for entry_id, band, probability in judgments
            ],
        )
        self._conn.commit()

    def judged(self, space: str, question_ref: str, entry_ids: Sequence[str]) -> set[str]:
        """같은 space 안에서 그 질문 ref 로 판정된 id — 묶음마다 쿼리 한 번."""
        if not entry_ids:
            return set()
        result: set[str] = set()
        for batch in batched(entry_ids, SQLITE_BATCH_SIZE):
            placeholders = ", ".join("?" for _ in batch)
            rows = self._conn.execute(
                "SELECT DISTINCT entry_id FROM memory_judgments "  # noqa: S608
                f"WHERE space = ? AND question_ref = ? AND entry_id IN ({placeholders})",
                [space, question_ref, *batch],
            ).fetchall()
            result.update(str(row["entry_id"]) for row in rows)
        return result

    def curation_candidates(
        self,
        space: str,
        question_ref: str,
        *,
        exclude_kinds: Sequence[MemoryKind],
        limit: int,
    ) -> tuple[MemoryEntry, ...]:
        """정리 질문에 물을 항목을 오래된 순으로 — 쿼리 한 번."""
        query = (
            "SELECT * FROM memory_entries WHERE space = ?"  # noqa: S608 — 상수 조각만 잇는다
            + ACTIVE_ONLY_SQL
            + UNJUDGED_SQL.format(param="?")
        )
        params: list[Any] = [space, question_ref]
        if exclude_kinds:
            query += f" AND kind NOT IN ({', '.join('?' for _ in exclude_kinds)})"
            params.extend(str(k) for k in exclude_kinds)
        query += " ORDER BY created_at, entry_id LIMIT ?"
        params.append(limit)
        rows = self._conn.execute(query, params).fetchall()
        return tuple(MemoryEntry.from_row(dict(r)) for r in rows)

    def pending_rejects(
        self,
        space: str,
        question_ref: str,
        *,
        exclude_kinds: Sequence[MemoryKind],
        limit: int,
    ) -> tuple[str, ...]:
        """적용되지 않은 reject 판정의 id — 판정 순, 쿼리 한 번."""
        kinds = [str(k) for k in exclude_kinds]
        fragment = f" AND e.kind NOT IN ({', '.join('?' for _ in kinds)})" if kinds else ""
        rows = self._conn.execute(
            PENDING_REJECTS_SQL.format(param="?", kinds=fragment),
            (space, question_ref, *kinds, limit),
        ).fetchall()
        return tuple(str(row["entry_id"]) for row in rows)

    def curation_purgeable(
        self,
        space: str,
        *,
        decided_by_prefix: str,
        before: datetime,
        exclude_kinds: Sequence[MemoryKind],
        limit: int,
    ) -> tuple[str, ...]:
        """유예가 지난 정리 비활성화 항목 id — 쿼리 한 번."""
        kinds = [str(k) for k in exclude_kinds]
        fragment = f" AND e.kind NOT IN ({', '.join('?' for _ in kinds)})" if kinds else ""
        rows = self._conn.execute(
            PURGEABLE_SQL.format(param="?", kinds=fragment),
            (space, like_prefix(decided_by_prefix), before.isoformat(), *kinds, limit),
        ).fetchall()
        return tuple(str(row["entry_id"]) for row in rows)

    def count_space(self, space: str) -> int:
        """space 의 항목 수."""
        row = self._conn.execute(
            "SELECT COUNT(*) AS n FROM memory_entries WHERE space = ?", (space,)
        ).fetchone()
        return int(row["n"])

    def list_space(
        self,
        space: str,
        *,
        kinds: Sequence[MemoryKind] | None = None,
        limit: int | None = 100,
        active_only: bool = False,
    ) -> tuple[MemoryEntry, ...]:
        """Read a space's entries, newest first.

        space 의 항목을 최신순으로 읽습니다 — 검색이 space 경계를 넘지 않습니다.
        ``limit=None`` 이면 전부 — 인덱스 warm-up 용입니다 (warm-up 은 비활성 항목도 색인해야
        복원 뒤 다시 검색된다).
        """
        query = "SELECT * FROM memory_entries WHERE space = ?"
        params: list[Any] = [space]
        if active_only:
            query += ACTIVE_ONLY_SQL
        # kinds=[] 는 "아무 종류도 원하지 않는다" 지 "필터 없음" 이 아니다.
        # 빈 목록을 falsy 로 흘려보내면 필터링 결과가 전체 조회로 뒤집힌다
        if kinds is not None:
            if not kinds:
                return ()
            placeholders = ", ".join("?" for _ in kinds)
            query += f" AND kind IN ({placeholders})"
            params.extend(str(k) for k in kinds)
        query += " ORDER BY created_at DESC, rowid DESC"
        if limit is not None:
            query += " LIMIT ?"
            params.append(limit)

        rows = self._conn.execute(query, params).fetchall()
        return tuple(MemoryEntry.from_row(dict(r)) for r in rows)

    def spaces(self) -> tuple[str, ...]:
        """항목이 있는 space 들."""
        rows = self._conn.execute(
            "SELECT DISTINCT space FROM memory_entries ORDER BY space"
        ).fetchall()
        return tuple(str(r["space"]) for r in rows)

    def latest_of_chain(self, space: str, entry_id: str) -> MemoryEntry | None:
        """Follow the correction chain forward, inside one space.

        정정 체인을 앞으로 따라가 최신 항목을 찾습니다 — 대체된 기억을 주입하면
        모델이 이미 틀린 것으로 정정된 사실을 다시 믿습니다. 체인은 ``space`` 를 넘지 않습니다.

        Args:
            space: The space the chain lives in.
            entry_id: Any entry id in the chain.

        Returns:
            The newest entry superseding it, or None if the id is unknown in this space.
        """
        # 시작 행도 space 로 좁혀 읽는다 — 다른 space 의 행은 만들지 않는다
        start = self._conn.execute(
            "SELECT * FROM memory_entries WHERE entry_id = ? AND space = ?", (entry_id, space)
        ).fetchone()
        if start is None:
            return None
        current = MemoryEntry.from_row(dict(start))

        seen = {entry_id}
        while True:
            row = self._conn.execute(successor_sql(), (current.entry_id, space)).fetchone()
            if row is None:
                return current
            successor = MemoryEntry.from_row(dict(row))
            # 순환 정정이 들어와도 무한 루프에 빠지지 않는다
            if successor.entry_id in seen:
                return current
            seen.add(successor.entry_id)
            current = successor

    def purge(self, entry_ids: Sequence[str]) -> int:
        """Delete entries under the retention policy.

        항목과 그 비활성화 · 판정 기록을 삭제합니다 — retention 정리와 운영자 delete (#1031) 전용
        경로이며 일반 코드에서 호출하지 않습니다.

        Args:
            entry_ids: The entries to remove.

        Returns:
            The number of rows removed.
        """
        if not entry_ids:
            return 0
        removed = 0
        for batch in batched(entry_ids, SQLITE_BATCH_SIZE):
            placeholders = ", ".join("?" for _ in batch)
            # 기록을 남기면 같은 id 의 옛 상태가 고아로 남는다 — 항목과 한 트랜잭션에서 지운다
            self._conn.execute(
                f"DELETE FROM memory_tombstones WHERE entry_id IN ({placeholders})",  # noqa: S608
                list(batch),
            )
            self._conn.execute(
                f"DELETE FROM memory_judgments WHERE entry_id IN ({placeholders})",  # noqa: S608
                list(batch),
            )
            cursor = self._conn.execute(
                f"DELETE FROM memory_entries WHERE entry_id IN ({placeholders})",  # noqa: S608
                list(batch),
            )
            removed += cursor.rowcount
        # 묶음마다 commit 하지 않는다 — 중간에 실패하면 일부만 지워진 채 남는다
        self._conn.commit()
        return removed

    def close(self) -> None:
        """연결을 정리한다."""
        self._conn.close()


__all__ = [
    "ACTIVE_ONLY_SQL",
    "LAST_TOMBSTONE_OP",
    "PENDING_REJECTS_SQL",
    "PURGEABLE_SQL",
    "UNJUDGED_SQL",
    "DriverErrors",
    "MemoryStore",
    "SqliteMemoryStore",
    "TombstoneOp",
    "converts_driver_errors",
    "like_prefix",
    "query_failure",
    "query_methods",
    "storage_error",
    "validate_entry",
]
