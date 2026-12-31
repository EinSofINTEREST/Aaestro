"""Memory store contract tests, shared by every backend.

두 백엔드가 **같은 계약**을 지키는지 한 벌의 테스트로 검증한다. 백엔드별
파일이 이 모듈의 테스트를 가져다 쓰고, ``store`` fixture 만 각자 제공한다 —
계약 테스트가 갈라지면 백엔드 교체가 조용히 계약을 깬다.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from aaestro.core.errors import AaestroError, ErrorCategory
from aaestro.memory.entry import MAX_CONTENT_BYTES, MemoryEntry, MemorySource
from aaestro.memory.store import MemoryStore, TombstoneOp
from aaestro.modules.memoryset import MemoryKind


def make_entry(**overrides) -> MemoryEntry:
    base = {
        "space": "local:researcher:longterm",
        "kind": MemoryKind.FACT,
        "content": "mcp sidecar 는 이미지 태그 고정이 필요하다",
        "source": MemorySource(agent="researcher", run_id="run-1", task_id="task-1"),
    }
    base.update(overrides)
    return MemoryEntry(**base)


# --- 드라이버 예외 변환 (#447) — 백엔드별 파일이 저장소를 망가뜨리는 방법만 제공한다 ---------

QUERY_CALLS = {
    "append": lambda store: store.append(make_entry()),
    "get": lambda store: store.get("a"),
    "space_of": lambda store: store.space_of("a"),
    "get_many": lambda store: store.get_many(["a"]),
    "superseded": lambda store: store.superseded("local:researcher:longterm", ["a"]),
    "list_space": lambda store: store.list_space("local:researcher:longterm"),
    "spaces": lambda store: store.spaces(),
    "latest_of_chain": lambda store: store.latest_of_chain("local:researcher:longterm", "a"),
    "purge": lambda store: store.purge(["a"]),
    "deactivated": lambda store: store.deactivated("local:researcher:longterm", ["a"]),
    "tombstoned": lambda store: store.tombstoned("local:researcher:longterm", ["a"]),
    "tombstone": lambda store: mark(store, "a", TombstoneOp.DEACTIVATE),
    "record_judgments": lambda store: judge(store, [("a", "reject")]),
    "judged": lambda store: store.judged("local:researcher:longterm", QUESTION, ["a"]),
    "curation_candidates": lambda store: store.curation_candidates(
        "local:researcher:longterm", QUESTION, exclude_kinds=[], limit=10
    ),
    "pending_rejects": lambda store: store.pending_rejects(
        "local:researcher:longterm", QUESTION, exclude_kinds=[], limit=10
    ),
    "curation_purgeable": lambda store: store.curation_purgeable(
        "local:researcher:longterm",
        decided_by_prefix="curation:",
        before=datetime.now(UTC),
        exclude_kinds=[],
        limit=10,
    ),
    "count_space": lambda store: store.count_space("local:researcher:longterm"),
}
"""계약의 쿼리 메서드마다 드라이버에 닿는 호출 하나 — 빈 입력은 쿼리 없이 돌아오므로 쓰지 않는다."""


def mark(store, entry_id: str, op: TombstoneOp, *, space: str = "local:researcher:longterm"):
    """운영자 기록 한 줄 — 계약 테스트가 쓰는 고정 사유 · 주체."""
    store.tombstone(
        space, entry_id, op=op, reason="test", decided_by="operator", at=datetime.now(UTC)
    )


SPACE_LOCAL = "local:researcher:longterm"
QUESTION = "decisionsets/memory-curation@0.2.0#keep"
"""계약 테스트의 정리 질문 ref — 버전이 다른 ref 는 다른 질문이다."""


def judge(
    store,
    judgments,
    *,
    space: str = "local:researcher:longterm",
    question_ref: str = QUESTION,
):
    """판정 묶음 하나 — ``(entry_id, band)`` 에 고정 확률을 붙인다."""
    store.record_judgments(
        space,
        question_ref,
        [(entry_id, band, 0.5) for entry_id, band in judgments],
        at=datetime.now(UTC),
    )


def contract_methods() -> list[str]:
    """``MemoryStore`` 계약이 선언한 메서드 — 구현의 목록이 아니라 계약에서 직접 뽑는다."""
    return sorted(
        name
        for name, member in vars(MemoryStore).items()
        if callable(member) and not name.startswith("_")
    )


# --- 저장 --------------------------------------------------------------------


def test_append_stores_and_returns_the_entry(store):
    entry = make_entry()

    stored = store.append(entry)

    assert store.get(stored.entry_id) == entry


def test_entry_round_trips_through_the_row_form(store):
    """행 표현으로 갔다 와도 tags/source 가 보존되어야 한다."""
    entry = make_entry(tags=("mcp", "sidecar"), importance=0.9)

    store.append(entry)
    loaded = store.get(entry.entry_id)

    assert loaded is not None
    assert loaded.tags == ("mcp", "sidecar")
    assert loaded.source.agent == "researcher"
    assert loaded.importance == 0.9


def test_missing_entry_returns_none(store):
    assert store.get("absent") is None


def test_space_of_names_the_space_an_entry_lives_in(store):
    entry = store.append(make_entry(space="group:research:knowledge"))

    assert store.space_of(entry.entry_id) == "group:research:knowledge"


def test_space_of_an_unknown_entry_is_none(store):
    assert store.space_of("absent") is None


# --- append-only --------------------------------------------------------------


def test_get_many_returns_the_stored_entries_keyed_by_id(store):
    first = store.append(make_entry(content="첫 번째"))
    second = store.append(make_entry(content="두 번째", space="local:writer:longterm"))
    store.append(make_entry(content="요청하지 않은 항목"))

    found = store.get_many([first.entry_id, second.entry_id])

    assert found == {first.entry_id: first, second.entry_id: second}


def test_get_many_leaves_out_unknown_ids(store):
    """없는 id 는 오류가 아니라 빠진 결과다 — TTL 삭제 뒤 인덱스가 늦는 경우다."""
    kept = store.append(make_entry())

    assert store.get_many([kept.entry_id, "no-such-id"]) == {kept.entry_id: kept}


def test_get_many_of_nothing_is_empty(store):
    assert store.get_many([]) == {}


def test_superseded_reports_the_ids_a_correction_points_at(store):
    old = store.append(make_entry(content="포트는 9000"))
    untouched = store.append(make_entry(content="무관한 항목"))
    store.append(make_entry(content="포트는 9100", supersedes=old.entry_id))

    assert store.superseded(old.space, [old.entry_id, untouched.entry_id]) == {old.entry_id}


def test_superseded_ignores_a_correction_from_another_space(store):
    """정정은 같은 space 의 항목만 대체한다 — 다른 space 의 정정이 기억을 숨기면 안 된다."""
    target = store.append(make_entry(content="org policy approved", space="global:global:org"))
    store.append(
        make_entry(content="hide it", space="local:attacker:longterm", supersedes=target.entry_id)
    )

    assert store.superseded("global:global:org", [target.entry_id]) == set()


def test_superseded_ignores_ids_nobody_corrects(store):
    kept = store.append(make_entry())

    assert store.superseded(kept.space, [kept.entry_id, "no-such-id"]) == set()


def test_superseded_of_nothing_is_empty(store):
    assert store.superseded("local:researcher:longterm", []) == set()


def test_correction_is_a_new_entry(store):
    """정정은 수정이 아니라 supersedes 를 단 새 항목이다."""
    original = make_entry(content="포트는 9000 이다")
    store.append(original)

    corrected = make_entry(content="포트는 9100 이다", supersedes=original.entry_id)
    store.append(corrected)

    assert store.get(original.entry_id).content == "포트는 9000 이다"
    assert store.latest_of_chain(original.space, original.entry_id).entry_id == corrected.entry_id


def test_correction_chain_follows_to_the_newest(store):
    first = make_entry(content="v1")
    store.append(first)
    second = make_entry(content="v2", supersedes=first.entry_id)
    store.append(second)
    third = make_entry(content="v3", supersedes=second.entry_id)
    store.append(third)

    assert store.latest_of_chain(first.space, first.entry_id).content == "v3"


def test_chain_of_an_unsuperseded_entry_is_itself(store):
    entry = make_entry()
    store.append(entry)

    assert store.latest_of_chain(entry.space, entry.entry_id) == entry


def test_chain_of_unknown_entry_is_none(store):
    assert store.latest_of_chain("local:researcher:longterm", "absent") is None


def test_chain_ignores_a_correction_from_another_space(store):
    """정정은 같은 space 의 항목만 대체한다 — ``superseded`` 와 같은 규칙이다."""
    target = store.append(make_entry(content="org policy approved", space="global:global:org"))
    store.append(
        make_entry(content="hide it", space="local:attacker:longterm", supersedes=target.entry_id)
    )

    assert store.latest_of_chain("global:global:org", target.entry_id) == target


def test_chain_prefers_the_same_space_correction_over_a_newer_foreign_one(store):
    first = store.append(make_entry(content="v1", space="global:global:org"))
    second = store.append(
        make_entry(
            content="v2",
            space="global:global:org",
            supersedes=first.entry_id,
            created_at=first.created_at + timedelta(days=1),
        )
    )
    store.append(
        make_entry(
            content="hide it",
            space="local:attacker:longterm",
            supersedes=first.entry_id,
            created_at=first.created_at + timedelta(days=2),
        )
    )

    assert store.latest_of_chain("global:global:org", first.entry_id) == second


def test_chain_does_not_start_from_an_entry_in_another_space(store):
    """다른 space 의 id 는 없는 id 와 답이 같다 — 다르면 id 존재 여부가 샌다."""
    foreign = store.append(make_entry(space="local:writer:longterm"))
    store.append(make_entry(content="mine", supersedes=foreign.entry_id))

    assert store.latest_of_chain("local:researcher:longterm", foreign.entry_id) is None


def test_cyclic_correction_does_not_hang(store):
    """순환 정정이 들어와도 무한 루프에 빠지지 않는다.

    저장소 API 만으로 순환을 만든다 — 원시 SQL 을 쓰면 백엔드마다 문법이 달라
    계약 테스트가 한쪽 구현에 묶인다.

    ``latest_of_chain`` 은 supersedes 를 **앞으로** 따라간다 (X 의 후계자 =
    ``supersedes == X`` 인 항목). a→b→a 로 서로를 가리키게 하면 고리가 닫힌다.
    """
    # a 는 b 를 대체한다고, b 는 a 를 대체한다고 주장한다 — 서로가 서로의 후계자다
    store.append(make_entry(entry_id="a", content="a", supersedes="b"))
    store.append(make_entry(entry_id="b", content="b", supersedes="a"))

    result = store.latest_of_chain("local:researcher:longterm", "a")

    assert result is not None


def test_provenance_is_required(store):
    """출처 없는 기억은 나중에 믿어도 되는지 판단할 근거가 없다."""
    entry = make_entry(source=MemorySource(agent=""))

    with pytest.raises(AaestroError) as exc_info:
        store.append(entry)

    assert exc_info.value.code == "MEM_002"
    assert exc_info.value.category is ErrorCategory.MEMORY


def test_oversized_content_is_rejected(store):
    """대용량 원문은 artifact 로 — 검색 품질과 주입 비용이 함께 망가진다."""
    entry = make_entry(content="x" * (MAX_CONTENT_BYTES + 1))

    with pytest.raises(AaestroError) as exc_info:
        store.append(entry)

    assert exc_info.value.code == "MEM_002"
    assert exc_info.value.details["limit_bytes"] == MAX_CONTENT_BYTES


def test_content_at_the_cap_is_accepted(store):
    entry = make_entry(content="x" * MAX_CONTENT_BYTES)

    assert store.append(entry).entry_id == entry.entry_id


def test_multibyte_content_is_measured_in_bytes(store):
    """한글은 문자 수와 바이트 수가 다르다 — 상한은 바이트 기준이다."""
    entry = make_entry(content="가" * (MAX_CONTENT_BYTES // 3 + 1))

    with pytest.raises(AaestroError):
        store.append(entry)


# --- space 격리 ---------------------------------------------------------------


def test_listing_does_not_cross_space_boundaries(store):
    """인덱스/조회가 space 경계를 넘으면 격리가 무너진다."""
    store.append(make_entry(space="local:researcher:longterm", content="mine"))
    store.append(make_entry(space="local:writer:longterm", content="theirs"))

    entries = store.list_space("local:researcher:longterm")

    assert [e.content for e in entries] == ["mine"]


def test_listing_filters_by_kind(store):
    store.append(make_entry(kind=MemoryKind.FACT, content="f"))
    store.append(make_entry(kind=MemoryKind.OBSERVATION, content="o"))

    entries = store.list_space("local:researcher:longterm", kinds=[MemoryKind.OBSERVATION])

    assert [e.content for e in entries] == ["o"]


def test_listing_respects_the_limit(store):
    for i in range(5):
        store.append(make_entry(content=f"e{i}"))

    assert len(store.list_space("local:researcher:longterm", limit=2)) == 2


# --- retention 전용 삭제 -------------------------------------------------------


def test_purge_removes_entries(store):
    entry = make_entry()
    store.append(entry)

    removed = store.purge([entry.entry_id])

    assert removed == 1
    assert store.get(entry.entry_id) is None


def test_purge_of_nothing_is_a_noop(store):
    assert store.purge([]) == 0


def test_empty_kind_filter_returns_nothing(store):
    """kinds=[] 는 '아무 종류도 원하지 않는다' 지 '필터 없음' 이 아니다.

    빈 목록을 falsy 로 흘려보내면 필터링 결과가 전체 조회로 뒤집힌다.
    """
    store.append(make_entry(kind=MemoryKind.FACT))
    store.append(make_entry(kind=MemoryKind.OBSERVATION))

    assert store.list_space("local:researcher:longterm", kinds=[]) == ()


def test_none_kind_filter_returns_everything(store):
    store.append(make_entry(kind=MemoryKind.FACT))
    store.append(make_entry(kind=MemoryKind.OBSERVATION))

    assert len(store.list_space("local:researcher:longterm", kinds=None)) == 2


# --- warm-up 용 전체 조회 (#312) ----------------------------------------------------


def test_spaces_lists_every_space_that_holds_entries(store):
    """재시작 뒤 인덱스를 다시 채울 대상 — 빠진 space 의 기억은 검색되지 않는다."""
    store.append(make_entry(space="local:researcher:longterm"))
    store.append(make_entry(space="group:research:knowledge"))
    store.append(make_entry(space="group:research:knowledge"))

    assert store.spaces() == ("group:research:knowledge", "local:researcher:longterm")


def test_list_space_without_a_limit_returns_everything(store):
    """기본 상한(100)으로 읽으면 오래된 기억이 warm-up 에서 빠진다."""
    for i in range(105):
        store.append(make_entry(content=f"fact {i}"))

    assert len(store.list_space("local:researcher:longterm")) == 100
    assert len(store.list_space("local:researcher:longterm", limit=None)) == 105


# --- 운영자 비활성화 (#1031) --------------------------------------------------


def test_deactivated_reports_entries_whose_last_record_deactivates(store):
    hidden = store.append(make_entry(content="숨길 항목"))
    shown = store.append(make_entry(content="그대로 둘 항목"))

    mark(store, hidden.entry_id, TombstoneOp.DEACTIVATE)

    assert store.deactivated(hidden.space, [hidden.entry_id, shown.entry_id]) == {hidden.entry_id}


def test_the_last_record_wins(store):
    """기록은 쌓이고 마지막 행이 상태다 — 복원 뒤 다시 비활성화하면 다시 숨는다."""
    entry = store.append(make_entry())

    mark(store, entry.entry_id, TombstoneOp.DEACTIVATE)
    mark(store, entry.entry_id, TombstoneOp.RESTORE)
    assert store.deactivated(entry.space, [entry.entry_id]) == set()

    mark(store, entry.entry_id, TombstoneOp.DEACTIVATE)
    assert store.deactivated(entry.space, [entry.entry_id]) == {entry.entry_id}


def test_deactivated_stays_inside_the_space(store):
    """다른 space 로 적힌 기록은 이 space 의 항목을 숨기지 않는다 (``superseded`` 와 같은 결)."""
    entry = store.append(make_entry())

    mark(store, entry.entry_id, TombstoneOp.DEACTIVATE, space="local:writer:longterm")

    assert store.deactivated(entry.space, [entry.entry_id]) == set()


def test_deactivated_of_nothing_is_empty(store):
    assert store.deactivated("local:researcher:longterm", []) == set()


def test_tombstoned_reports_any_record_even_after_restore(store):
    """복원돼 보이는 항목도 기록이 있으면 든다 — ``pending_rejects`` 가 빼는 조건과 같다 (#1238)."""
    restored = store.append(make_entry(content="복원한 항목"))
    untouched = store.append(make_entry(content="손대지 않은 항목"))
    elsewhere = store.append(make_entry(content="다른 space 기록"))

    mark(store, restored.entry_id, TombstoneOp.DEACTIVATE)
    mark(store, restored.entry_id, TombstoneOp.RESTORE)
    mark(store, elsewhere.entry_id, TombstoneOp.DEACTIVATE, space="local:writer:longterm")

    ids = [restored.entry_id, untouched.entry_id, elsewhere.entry_id]
    assert store.tombstoned(restored.space, ids) == {restored.entry_id}
    assert store.tombstoned(restored.space, []) == set()


def test_active_listing_leaves_out_deactivated_entries_and_still_fills_the_limit(store):
    older = store.append(make_entry(content="오래된 항목"))
    newer = store.append(
        make_entry(content="새 항목", created_at=older.created_at + timedelta(seconds=1))
    )
    mark(store, newer.entry_id, TombstoneOp.DEACTIVATE)

    assert store.list_space(older.space, limit=1, active_only=True) == (older,)
    assert store.list_space(older.space, limit=None) == (newer, older)


def test_purge_drops_the_tombstones_with_the_entry(store):
    """지운 id 의 옛 기록이 남지 않는다 — 같은 id 가 다시 쓰여도 숨지 않는다."""
    entry = store.append(make_entry())
    mark(store, entry.entry_id, TombstoneOp.DEACTIVATE)

    assert store.purge([entry.entry_id]) == 1

    assert store.get(entry.entry_id) is None
    store.append(entry)
    assert store.deactivated(entry.space, [entry.entry_id]) == set()


# --- 정리 판정 기록 (#1220) ---------------------------------------------------


def test_judged_reports_the_ids_judged_with_that_question(store):
    seen = store.append(make_entry(content="판정된 항목"))
    unseen = store.append(make_entry(content="판정되지 않은 항목"))

    judge(store, [(seen.entry_id, "uncertain")])

    assert store.judged(seen.space, QUESTION, [seen.entry_id, unseen.entry_id]) == {seen.entry_id}


def test_judgments_are_kept_apart_by_question_ref(store):
    """질문 문구가 바뀐 버전은 다른 질문이다 — 옛 판정이 새 질문을 막지 않는다."""
    entry = store.append(make_entry())

    judge(store, [(entry.entry_id, "act")], question_ref="decisionsets/memory-curation@0.1.0#keep")

    assert store.judged(entry.space, QUESTION, [entry.entry_id]) == set()


def test_judged_stays_inside_the_space(store):
    entry = store.append(make_entry())

    judge(store, [(entry.entry_id, "reject")], space="local:writer:longterm")

    assert store.judged(entry.space, QUESTION, [entry.entry_id]) == set()


def test_judged_of_nothing_is_empty(store):
    assert store.judged("local:researcher:longterm", QUESTION, []) == set()


def test_recording_no_judgments_is_a_noop(store):
    entry = store.append(make_entry())

    store.record_judgments(entry.space, QUESTION, [], at=datetime.now(UTC))

    assert store.judged(entry.space, QUESTION, [entry.entry_id]) == set()


def test_a_judgment_batch_is_all_or_nothing(store):
    """묶음 중 하나가 거절되면 앞의 행도 남지 않는다.

    절반만 기록되면 다시 묻지 않는 항목이 생긴다.
    """
    first = store.append(make_entry(content="앞"))
    second = store.append(make_entry(content="뒤"))

    with pytest.raises(AaestroError) as exc_info:
        judge(store, [(first.entry_id, "reject"), (second.entry_id, "maybe")])

    assert exc_info.value.code == "MEM_002"
    assert store.judged(first.space, QUESTION, [first.entry_id, second.entry_id]) == set()


def test_the_first_judgment_of_an_entry_is_the_one_kept(store):
    """겹친 회차가 같은 항목을 다시 판정하면 늦은 판정은 버린다 — 묶음의 나머지는 기록된다."""
    first, second = store.append(make_entry(content="앞")), store.append(make_entry(content="뒤"))
    judge(store, [(first.entry_id, "act")])

    judge(store, [(first.entry_id, "reject"), (second.entry_id, "reject")])

    assert store.judged(first.space, QUESTION, [first.entry_id, second.entry_id]) == {
        first.entry_id,
        second.entry_id,
    }
    assert store.pending_rejects(first.space, QUESTION, exclude_kinds=[], limit=10) == (
        second.entry_id,
    )


def test_a_duplicate_does_not_hide_a_bad_band_in_the_batch(store):
    """충돌 무시는 유일 키에만 걸린다 — 같은 묶음의 모르는 band 는 여전히 묶음 전체를 거절한다."""
    first, second = store.append(make_entry(content="앞")), store.append(make_entry(content="뒤"))
    judge(store, [(first.entry_id, "act")])

    with pytest.raises(AaestroError):
        judge(store, [(first.entry_id, "reject"), (second.entry_id, "maybe")])

    assert store.judged(first.space, QUESTION, [second.entry_id]) == set()


def _three_in_order(store):
    base = datetime(2026, 1, 1, tzinfo=UTC)
    return [
        store.append(make_entry(content=f"항목 {i}", created_at=base + timedelta(seconds=i)))
        for i in range(3)
    ]


def test_candidates_are_the_oldest_first_up_to_the_limit(store):
    oldest, middle, _newest = _three_in_order(store)

    assert store.curation_candidates(oldest.space, QUESTION, exclude_kinds=[], limit=2) == (
        oldest,
        middle,
    )


def test_candidates_break_a_time_tie_by_entry_id(store):
    at = datetime(2026, 1, 1, tzinfo=UTC)
    store.append(make_entry(entry_id="b", content="b", created_at=at))
    store.append(make_entry(entry_id="a", content="a", created_at=at))

    found = store.curation_candidates(SPACE_LOCAL, QUESTION, exclude_kinds=[], limit=10)

    assert [e.entry_id for e in found] == ["a", "b"]


def test_candidates_leave_out_deactivated_entries(store):
    oldest, middle, newest = _three_in_order(store)
    mark(store, oldest.entry_id, TombstoneOp.DEACTIVATE)
    mark(store, middle.entry_id, TombstoneOp.DEACTIVATE)
    mark(store, middle.entry_id, TombstoneOp.RESTORE)

    found = store.curation_candidates(oldest.space, QUESTION, exclude_kinds=[], limit=10)

    assert found == (middle, newest)


def test_candidates_leave_out_entries_judged_with_that_question_only(store):
    oldest, middle, newest = _three_in_order(store)
    judge(store, [(oldest.entry_id, "act")])
    judge(store, [(middle.entry_id, "act")], question_ref="decisionsets/memory-curation@0.1.0#keep")
    judge(store, [(newest.entry_id, "act")], space="local:writer:longterm")

    found = store.curation_candidates(oldest.space, QUESTION, exclude_kinds=[], limit=10)

    assert found == (middle, newest)


def test_candidates_leave_out_the_excluded_kinds(store):
    fact = store.append(make_entry(kind=MemoryKind.FACT))
    observation = store.append(make_entry(kind=MemoryKind.OBSERVATION))
    store.append(make_entry(kind=MemoryKind.SUMMARY))

    found = store.curation_candidates(
        fact.space, QUESTION, exclude_kinds=[MemoryKind.FACT, MemoryKind.SUMMARY], limit=10
    )

    assert found == (observation,)


def test_candidates_stay_inside_the_space(store):
    store.append(make_entry(space="local:writer:longterm"))

    assert store.curation_candidates(SPACE_LOCAL, QUESTION, exclude_kinds=[], limit=10) == ()


def test_pending_rejects_are_the_unapplied_rejects_in_judgment_order(store):
    first, second, third = _three_in_order(store)
    judge(store, [(second.entry_id, "reject"), (third.entry_id, "act")])
    judge(store, [(first.entry_id, "reject")])

    assert store.pending_rejects(first.space, QUESTION, exclude_kinds=[], limit=10) == (
        second.entry_id,
        first.entry_id,
    )
    assert store.pending_rejects(first.space, QUESTION, exclude_kinds=[], limit=1) == (
        second.entry_id,
    )


def test_pending_rejects_leave_out_other_bands_and_questions(store):
    act, uncertain, other = _three_in_order(store)
    judge(store, [(act.entry_id, "act"), (uncertain.entry_id, "uncertain")])
    judge(
        store, [(other.entry_id, "reject")], question_ref="decisionsets/memory-curation@0.1.0#keep"
    )

    assert store.pending_rejects(act.space, QUESTION, exclude_kinds=[], limit=10) == ()


def test_pending_rejects_leave_out_entries_with_any_tombstone(store):
    """이미 비활성화됐거나 운영자가 복원한 항목은 다시 비활성화하지 않는다."""
    hidden, restored, pending = _three_in_order(store)
    judge(store, [(e.entry_id, "reject") for e in (hidden, restored, pending)])
    mark(store, hidden.entry_id, TombstoneOp.DEACTIVATE)
    mark(store, restored.entry_id, TombstoneOp.DEACTIVATE)
    mark(store, restored.entry_id, TombstoneOp.RESTORE)

    assert store.pending_rejects(hidden.space, QUESTION, exclude_kinds=[], limit=10) == (
        pending.entry_id,
    )


def test_pending_rejects_leave_out_entries_that_are_gone_or_elsewhere(store):
    mine = store.append(make_entry())
    foreign = store.append(make_entry(space="local:writer:longterm"))
    judge(store, [("never-stored", "reject")])
    # 다른 space 의 항목에 이 space 로 적힌 판정은 적용 대상이 아니다
    judge(store, [(foreign.entry_id, "reject")])
    # 이 space 의 항목에 다른 space 로 적힌 판정도 아니다
    judge(store, [(mine.entry_id, "reject")], space="local:writer:longterm")

    assert store.pending_rejects(mine.space, QUESTION, exclude_kinds=[], limit=10) == ()


def test_pending_rejects_leave_out_protected_kinds_before_the_limit(store):
    """지금 보호되는 kind 는 기록 때 보호되지 않았어도 뺀다 — 상한 자리도 차지하지 않는다."""
    base = datetime(2026, 1, 1, tzinfo=UTC)
    fact = store.append(make_entry(kind=MemoryKind.FACT, created_at=base))
    observation = store.append(
        make_entry(kind=MemoryKind.OBSERVATION, created_at=base + timedelta(seconds=1))
    )
    judge(store, [(fact.entry_id, "reject")])
    judge(store, [(observation.entry_id, "reject")])

    assert store.pending_rejects(
        fact.space, QUESTION, exclude_kinds=[MemoryKind.FACT], limit=1
    ) == (observation.entry_id,)
    assert store.pending_rejects(fact.space, QUESTION, exclude_kinds=[], limit=1) == (
        fact.entry_id,
    )


def test_pending_rejects_keep_an_entry_superseded_since(store):
    """정정으로 대체된 항목의 reject 도 적용 대상이다."""
    original = store.append(make_entry(content="옛 내용"))
    judge(store, [(original.entry_id, "reject")])
    store.append(make_entry(content="정정", supersedes=original.entry_id))

    assert store.pending_rejects(original.space, QUESTION, exclude_kinds=[], limit=10) == (
        original.entry_id,
    )


def test_purge_drops_the_judgments_with_the_entry(store):
    """지운 id 의 옛 판정이 남지 않는다 — 같은 id 가 다시 쓰여도 판정된 것으로 보이지 않는다."""
    entry = store.append(make_entry())
    judge(store, [(entry.entry_id, "reject")])

    assert store.purge([entry.entry_id]) == 1

    assert store.pending_rejects(entry.space, QUESTION, exclude_kinds=[], limit=10) == ()
    store.append(entry)
    assert store.judged(entry.space, QUESTION, [entry.entry_id]) == set()
    assert store.pending_rejects(entry.space, QUESTION, exclude_kinds=[], limit=10) == ()


# --- 정리 유예 뒤 삭제 (#1232) ---------------------------------------------------

CURATOR = f"curation:{QUESTION}"
DAY0 = datetime(2026, 1, 1, tzinfo=UTC)


def _record(store, entry_id: str, op: TombstoneOp, *, by: str, at: datetime) -> None:
    store.tombstone(SPACE_LOCAL, entry_id, op=op, reason="test", decided_by=by, at=at)


def _purgeable(store, before: datetime, limit: int = 10, keep=()) -> tuple[str, ...]:
    return store.curation_purgeable(
        SPACE_LOCAL, decided_by_prefix="curation:", before=before, exclude_kinds=keep, limit=limit
    )


def test_count_space_counts_stored_entries_of_that_space_only(store):
    mine = store.append(make_entry())
    store.append(make_entry())
    store.append(make_entry(space="local:writer:longterm"))
    _record(store, mine.entry_id, TombstoneOp.DEACTIVATE, by=CURATOR, at=DAY0)

    assert store.count_space(SPACE_LOCAL) == 2
    assert store.count_space("local:nobody:longterm") == 0


def test_purgeable_are_curation_deactivations_past_the_grace(store):
    entries = [store.append(make_entry()) for _ in range(5)]
    expired, fresh, by_operator, restored, recurated = entries
    _record(store, expired.entry_id, TombstoneOp.DEACTIVATE, by=CURATOR, at=DAY0)
    _record(store, fresh.entry_id, TombstoneOp.DEACTIVATE, by=CURATOR, at=DAY0 + timedelta(days=9))
    _record(store, by_operator.entry_id, TombstoneOp.DEACTIVATE, by="operator", at=DAY0)
    _record(store, restored.entry_id, TombstoneOp.DEACTIVATE, by=CURATOR, at=DAY0)
    _record(store, restored.entry_id, TombstoneOp.RESTORE, by="operator", at=DAY0)
    # 운영자가 복원했다가 정리가 다시 비활성화했다 — 마지막 기록이 정리의 것이다
    _record(store, recurated.entry_id, TombstoneOp.DEACTIVATE, by="operator", at=DAY0)
    _record(store, recurated.entry_id, TombstoneOp.RESTORE, by="operator", at=DAY0)
    _record(store, recurated.entry_id, TombstoneOp.DEACTIVATE, by=CURATOR, at=DAY0)

    found = _purgeable(store, DAY0 + timedelta(days=1))

    assert found == (expired.entry_id, recurated.entry_id)
    assert _purgeable(store, DAY0 + timedelta(days=1), limit=1) == (expired.entry_id,)


def test_purgeable_leaves_out_an_entry_still_replacing_a_stored_one(store):
    """지우면 가리던 옛 내용이 되살아난다 — 운영자 delete 와 같은 규칙 (09 Entry Rules 1)."""
    original = store.append(make_entry(content="옛 내용"))
    correction = store.append(make_entry(content="정정", supersedes=original.entry_id))
    _record(store, correction.entry_id, TombstoneOp.DEACTIVATE, by=CURATOR, at=DAY0)
    _record(store, original.entry_id, TombstoneOp.DEACTIVATE, by=CURATOR, at=DAY0)

    before = DAY0 + timedelta(days=1)
    assert _purgeable(store, before) == (original.entry_id,)
    store.purge([original.entry_id])
    # 가리던 항목이 지워진 뒤에는 정정도 지울 수 있다
    assert _purgeable(store, before) == (correction.entry_id,)


def test_purgeable_leaves_out_kinds_now_kept(store):
    """비활성화 뒤 ``keep_kinds`` 에 든 kind 는 지우지 않는다 — pending_rejects 와 같은 재확인."""
    fact = store.append(make_entry(kind=MemoryKind.FACT))
    note = store.append(make_entry(kind=MemoryKind.OBSERVATION))
    for entry in (fact, note):
        _record(store, entry.entry_id, TombstoneOp.DEACTIVATE, by=CURATOR, at=DAY0)

    before = DAY0 + timedelta(days=1)
    assert _purgeable(store, before, keep=[MemoryKind.FACT]) == (note.entry_id,)
    assert _purgeable(store, before, keep=[MemoryKind.FACT, MemoryKind.OBSERVATION]) == ()
    assert _purgeable(store, before) == (fact.entry_id, note.entry_id)


def test_purgeable_stays_inside_the_space(store):
    foreign = store.append(make_entry(space="local:writer:longterm"))
    store.tombstone(
        foreign.space,
        foreign.entry_id,
        op=TombstoneOp.DEACTIVATE,
        reason="test",
        decided_by=CURATOR,
        at=DAY0,
    )

    assert _purgeable(store, DAY0 + timedelta(days=1)) == ()
