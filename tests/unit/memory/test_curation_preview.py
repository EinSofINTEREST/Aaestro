"""Curation preview — one pass judged without recording anything (#1238).

미리보기는 정리 회차와 같은 후보 · 묶음 질문을 쓰되 판정 · tombstone · 항목을 바꾸지 않는다.
FakeDecisionModel · fake clock, in-memory sqlite 저장소. 라우트는 실제 Memory Service 앱을 지난다.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from aaestro.core.decision import Question, QuestionKind
from aaestro.core.errors import AaestroError, ErrorCategory
from aaestro.decision.client import DecisionClient
from aaestro.memory.curation import (
    CurationMode,
    CurationTarget,
    curate_once,
    preview_curation_pass,
    run_curation_pass,
)
from aaestro.memory.http import TokenRegistry, create_app
from aaestro.memory.index import IndexRegistry
from aaestro.memory.recall import Recall
from aaestro.memory.service import MemoryService, build_token
from aaestro.memory.store import SqliteMemoryStore, TombstoneOp
from aaestro.modules.memoryset import CurationSpec, MemoryKind
from tests.fixtures.fake_decision import FakeDecisionModel
from tests.fixtures.store_contract import SPACE_LOCAL, make_entry, mark

QUESTION = Question(name="worth_keeping", kind=QuestionKind.PREDICATE, ask="worth keeping")
REF = "decisionsets/memory-curation@0.1.0#worth_keeping"
NOW = datetime(2026, 12, 25, tzinfo=UTC)
ACT, UNCERTAIN, REJECT = 0.95, 0.5, 0.05
DOWN = AaestroError(ErrorCategory.DECISION, "DEC_001", "provider down", retryable=True)
ADMIN = "operator-secret-for-preview-tests"  # noqa: S105 — 테스트 대역 값
SECRET_TEXT = "private-memory-body"


def clock() -> datetime:
    return NOW


def target(**overrides: Any) -> CurationTarget:
    base: dict[str, Any] = {
        "trigger_entries": 1,
        "keep_kinds": (MemoryKind.FACT,),
        "question": REF,
        "grace_days": 7,
        "max_tombstones_per_pass": 50,
    }
    return CurationTarget(
        space=SPACE_LOCAL,
        description="researcher long-term memory",
        question=QUESTION,
        question_ref=REF,
        policy=CurationSpec(**{**base, **overrides}),
    )


def client_of(provider: Any) -> DecisionClient:
    return DecisionClient(provider=provider, agent="memory-service", provider_kind="jev", model="m")


def seed(store: SqliteMemoryStore, count: int) -> list[str]:
    ids = []
    for i in range(count):
        entry = make_entry(
            kind=MemoryKind.OBSERVATION,
            content=f"{SECRET_TEXT} {i}",
            created_at=NOW - timedelta(days=count - i),
        )
        store.append(entry)
        ids.append(entry.entry_id)
    return ids


def snapshot(store: SqliteMemoryStore) -> tuple[list[Any], ...]:
    """판정 · tombstone · 항목 표 전부 — 미리보기 전후가 같아야 한다."""
    return tuple(
        store._conn.execute(f"SELECT * FROM {table}").fetchall()  # noqa: S608
        for table in ("memory_judgments", "memory_tombstones", "memory_entries")
    )


async def preview(store, decision, **overrides: Any) -> dict[str, Any]:
    return await preview_curation_pass(store, decision, target(**overrides), clock=clock)


@pytest.fixture
def store():
    opened = SqliteMemoryStore()
    try:
        yield opened
    finally:
        opened.close()


# --- 판정 경로 -----------------------------------------------------------------------


async def test_preview_four_paths_record_nothing(store):
    ids = seed(store, 3)
    before = snapshot(store)

    result = await preview(
        store, client_of(FakeDecisionModel({QUESTION.name: (ACT, UNCERTAIN, REJECT)}))
    )

    assert [j["band"] for j in result["judgments"]] == ["act", "uncertain", "reject"]
    assert [j["entry_id"] for j in result["judgments"]] == ids
    assert result["would_deactivate"] == [ids[2]]
    assert result["status"] == "completed"
    assert result["stored_entries"] == 3
    assert snapshot(store) == before

    # unavailable — 판정이 없고 아무것도 바뀌지 않는다
    down = await preview(store, client_of(FakeDecisionModel({QUESTION.name: DOWN})))
    assert (down["status"], down["judgments"], down["would_deactivate"]) == ("unavailable", [], [])
    assert snapshot(store) == before


async def test_preview_without_a_decision_model_is_unavailable(store):
    seed(store, 2)

    result = await preview(store, None)

    assert result["status"] == "unavailable"
    assert result["judgments"] == []


async def test_preview_carries_no_memory_content(store):
    seed(store, 3)

    result = await preview(store, client_of(FakeDecisionModel({QUESTION.name: REJECT})))

    assert result["judgments"]  # 대조군 — 판정이 실제로 실렸다
    assert SECRET_TEXT not in json.dumps(result)
    assert set(result["judgments"][0]) == {"entry_id", "kind", "age_days", "band", "probability"}


async def test_preview_halts_like_the_pass_and_drops_every_reject(store):
    # 저장된 pending reject 둘 — 실제 회차는 정지하면 이것도 적용하지 않는다
    seed(store, 2)
    await curate_once(
        (target(),),
        store=store,
        decision=client_of(FakeDecisionModel({QUESTION.name: REJECT})),
        mode=CurationMode.RECORD,
        forget=lambda _space, _entry: None,
        clock=clock,
    )
    seed(store, 10)
    before = snapshot(store)
    assert len(before[0]) == 2  # 대조군 — pending reject 가 실제로 저장됐다

    result = await preview(store, client_of(FakeDecisionModel({QUESTION.name: REJECT})))

    assert result["status"] == "halted"
    assert len(result["judgments"]) == 10
    assert result["would_deactivate"] == []
    assert result["deferred"] == 0
    assert snapshot(store) == before


async def test_preview_counts_stored_rejects_and_defers_past_the_cap(store):
    ids = seed(store, 3)
    # record 회차가 남긴 reject 셋 — 미리보기에는 새 후보가 없다
    await curate_once(
        (target(),),
        store=store,
        decision=client_of(FakeDecisionModel({QUESTION.name: REJECT})),
        mode=CurationMode.RECORD,
        forget=lambda _space, _entry: None,
        clock=clock,
    )

    result = await preview(
        store, client_of(FakeDecisionModel({QUESTION.name: ACT})), max_tombstones_per_pass=2
    )

    assert result["judgments"] == []
    assert result["would_deactivate"] == ids[:2]
    assert result["deferred"] == 1


async def test_preview_leaves_out_restored_entries_like_the_pass(store):
    """운영자가 복원한 항목은 실제 회차가 다시 비활성화하지 않는다 — 미리보기도 같아야 한다."""
    ids = seed(store, 3)
    mark(store, ids[0], TombstoneOp.DEACTIVATE)
    mark(store, ids[0], TombstoneOp.RESTORE)
    reject_all = client_of(FakeDecisionModel({QUESTION.name: REJECT}))

    result = await preview(store, reject_all)
    applied = await run_curation_pass(
        store,
        reject_all,
        space=SPACE_LOCAL,
        description="researcher long-term memory",
        question=QUESTION,
        question_ref=REF,
        keep_kinds=[MemoryKind.FACT],
        max_deactivations=50,
        mode=CurationMode.ENFORCE,
        clock=clock,
    )

    assert ids[0] in [j["entry_id"] for j in result["judgments"]]  # 대조군 — 판정은 받았다
    assert result["would_deactivate"] == ids[1:]
    assert applied.deactivated == len(result["would_deactivate"])


async def test_preview_at_or_under_the_trigger_would_deactivate_nothing(store):
    """실제 루프는 항목 수가 trigger 이하면 회차를 돌지 않는다 — 판정은 보여 주되 적용은 없다."""
    seed(store, 2)
    reject_all = client_of(FakeDecisionModel({QUESTION.name: REJECT}))

    result = await preview(store, reject_all, trigger_entries=2)
    without_model = await preview(store, None, trigger_entries=2)

    assert result["status"] == "below_trigger"
    assert [j["band"] for j in result["judgments"]] == ["reject", "reject"]
    assert (result["would_deactivate"], result["deferred"]) == ([], 0)
    assert without_model["status"] == "below_trigger"  # unavailable 보다 먼저


class Meddling(FakeDecisionModel):
    """provider 를 기다리는 사이 저장소를 바꾼다 — 실제 회차 · 운영자 삭제의 결정적 재현."""

    def __init__(self, store: SqliteMemoryStore, change: Any) -> None:
        super().__init__({QUESTION.name: REJECT})
        self._store, self._change = store, change

    async def decide(self, state, questions):  # type: ignore[no-untyped-def]
        self._change(self._store)
        return await super().decide(state, questions)


@pytest.mark.parametrize("band", ["act", "reject"])
async def test_judgments_recorded_while_waiting_are_not_new_rejects(store, band):
    ids = seed(store, 3)

    def judge_first(s: SqliteMemoryStore) -> None:
        s.record_judgments(SPACE_LOCAL, REF, [(ids[0], band, 0.5)], at=NOW)

    result = await preview(store, client_of(Meddling(store, judge_first)))

    # act 로 저장됐으면 enforce 가 비활성화하지 않고, reject 면 저장된 pending 으로 한 번만 든다
    expected = ids[1:] if band == "act" else [ids[0], *ids[1:]]
    assert result["would_deactivate"] == expected


async def test_entries_deleted_while_waiting_are_not_new_rejects(store):
    ids = seed(store, 3)

    result = await preview(store, client_of(Meddling(store, lambda s: s.purge([ids[0]]))))

    assert ids[0] in [j["entry_id"] for j in result["judgments"]]  # 대조군 — 판정은 받았다
    assert result["would_deactivate"] == ids[1:]


# --- 운영자 라우트 ---------------------------------------------------------------------


def _app(store: SqliteMemoryStore, decision: DecisionClient | None):
    indexer = IndexRegistry()
    tokens = TokenRegistry()
    agent = tokens.issue(
        build_token(agent="researcher", group=None, local=[("longterm", "researcher")])
    )
    app = create_app(
        MemoryService(store=store),
        Recall(indexes=indexer.indexes, store=store),
        tokens,
        indexer=indexer,
        admin_token=ADMIN,
        curation_targets=(target(),),
        decision=decision,
    )
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://m.test")
    return client, agent


async def test_preview_route_needs_the_operator_credential(store):
    seed(store, 2)
    client, agent = _app(store, client_of(FakeDecisionModel({QUESTION.name: REJECT})))
    body = {"space": SPACE_LOCAL}

    async with client:
        anonymous = await client.post("/v1/admin/curation/preview", json=body)
        as_agent = await client.post(
            "/v1/admin/curation/preview", json=body, headers={"authorization": f"Bearer {agent}"}
        )
        ok = await client.post(
            "/v1/admin/curation/preview", json=body, headers={"authorization": f"Bearer {ADMIN}"}
        )

    assert anonymous.status_code == 401
    assert as_agent.status_code == 401
    assert as_agent.json()["code"] == "MEM_001"
    assert ok.status_code == 200, ok.text
    assert len(ok.json()["judgments"]) == 2


@pytest.mark.parametrize(
    ("space", "status", "code"),
    [("local:researcher:other", 404, "NF_001"), ("bad space", 400, "VAL_002")],
)
async def test_preview_route_refuses_spaces_outside_the_targets(store, space, status, code):
    client, _agent = _app(store, None)

    async with client:
        response = await client.post(
            "/v1/admin/curation/preview",
            json={"space": space},
            headers={"authorization": f"Bearer {ADMIN}"},
        )

    assert (response.status_code, response.json()["code"]) == (status, code)
    assert space not in response.text
