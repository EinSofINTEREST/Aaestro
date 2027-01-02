"""Operator deactivate · restore · delete routes on the Memory Service (#1031).

운영자 관리 라우트는 에이전트 신원과 다른 자격으로만 열리고, 비활성화는 검색 · 회상 ·
`memory_search` · read · latest 전부에서 항목을 숨긴다. 테스트는 HTTP 앱 → 서비스 → 검색 → 저장소의
실제 경로를 지난다 — 필터를 빼면 실패해야 한다.
"""

from __future__ import annotations

import asyncio
import threading
from pathlib import Path

import httpx
import pytest
from structlog.testing import capture_logs

from aaestro.memory.client import HttpMemoryAccess
from aaestro.memory.embedding import HashEmbedder
from aaestro.memory.entry import MemoryEntry, MemorySource
from aaestro.memory.http import MAX_REASON_CHARS, TokenRegistry, create_app
from aaestro.memory.index import IndexRegistry
from aaestro.memory.recall import Recall
from aaestro.memory.service import MemoryService, build_token
from aaestro.memory.store import SqliteMemoryStore
from aaestro.memory.tool import run_memory_search
from aaestro.modules.memoryset import ChunkSpec, MemoryKind, RecallSpec
from tests.fixtures.keys import RESEARCHER as RESEARCHER_KEY

BASE_URL = "http://memory.test"
ADMIN = "operator-secret-for-tests"  # noqa: S105 — 테스트 대역 값
OPERATOR = {"authorization": f"Bearer {ADMIN}"}
REPO_ROOT = Path(__file__).resolve().parents[3]


def _stack(*, admin_token: str | None = ADMIN, gate=None):
    store = SqliteMemoryStore()
    indexer = IndexRegistry()
    tokens = TokenRegistry()
    token = build_token(agent=RESEARCHER_KEY, group=None, local=[("longterm", RESEARCHER_KEY)])
    secret = tokens.issue(token)
    app = create_app(
        MemoryService(store=store),
        Recall(indexes=indexer.indexes, store=store),
        None if gate else tokens,
        indexer=indexer,
        gate=gate,
        admin_token=admin_token,
    )
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE_URL)
    access = HttpMemoryAccess(base_url=BASE_URL, token=secret, client=client)
    return access, store, indexer


@pytest.fixture
def stack():
    access, store, indexer = _stack()
    try:
        yield access, store, indexer
    finally:
        store.close()


async def _remember(access, indexer, content: str, **extra):
    stored = await access.append("local::longterm", kind=MemoryKind.FACT, content=content, **extra)
    indexer.drain()
    return stored


async def _operate(access, op: str, entry_id: str, **kwargs):
    if op == "delete":
        return await access.client.delete(f"/v1/admin/entries/{entry_id}", **kwargs)
    kwargs.setdefault("json", {"reason": "operator cleanup"})
    return await access.client.post(f"/v1/admin/entries/{entry_id}/{op}", **kwargs)


async def _visible(access, entry_id: str) -> dict[str, bool]:
    """다섯 읽기 경로 각각에 그 항목이 보이는지."""
    found = await access.search("sidecar port", k=10)
    tool = await run_memory_search(access, {"query": "sidecar port", "k": 10})
    recalled = await access.recall_for_task(
        "sidecar port", policy=RecallSpec(auto=True, k=10, min_score=0.0)
    )
    listed = await access.read("local::longterm")
    latest = await access.latest("local::longterm", entry_id)
    return {
        "search": entry_id in {s.entry.entry_id for s in found},
        "memory_search": any("port is 9100" in r["content"] for r in tool),
        "recall": "port is 9100" in recalled,
        "read": entry_id in {e.entry_id for e in listed},
        "latest": latest is not None and latest.entry_id == entry_id,
    }


# --- 비활성화 · 복원 ----------------------------------------------------------


async def test_deactivated_entry_leaves_every_read_path_and_restore_brings_it_back(stack):
    access, store, indexer = stack
    entry = await _remember(access, indexer, "the port is 9100 for the sidecar")
    assert set((await _visible(access, entry.entry_id)).values()) == {True}

    response = await _operate(access, "deactivate", entry.entry_id, headers=OPERATOR)
    assert response.status_code == 200, response.text
    assert response.json()["state"] == "deactivate"
    assert set((await _visible(access, entry.entry_id)).values()) == {False}
    # 저장소에서 지우지 않는다 — 기록이 숨길 뿐이다
    assert store.get(entry.entry_id) == entry

    response = await _operate(access, "restore", entry.entry_id, headers=OPERATOR)
    assert response.status_code == 200, response.text
    assert set((await _visible(access, entry.entry_id)).values()) == {True}


async def test_a_deactivated_correction_still_hides_the_original(stack):
    """D6 — 정정 판정은 비활성화를 보지 않는다. 정정을 숨겨도 원본이 되살아나지 않는다."""
    access, _store, indexer = stack
    old = await _remember(access, indexer, "the port is 9000 for the sidecar")
    new = await _remember(
        access, indexer, "the port is 9100 for the sidecar", supersedes=old.entry_id
    )

    await _operate(access, "deactivate", new.entry_id, headers=OPERATOR)

    ids = {s.entry.entry_id for s in await access.search("sidecar port", k=10)}
    assert ids.isdisjoint({old.entry_id, new.entry_id})
    assert await access.latest("local::longterm", old.entry_id) is None

    await _operate(access, "restore", new.entry_id, headers=OPERATOR)

    ids = {s.entry.entry_id for s in await access.search("sidecar port", k=10)}
    assert new.entry_id in ids
    assert old.entry_id not in ids
    restored = await access.latest("local::longterm", old.entry_id)
    assert restored is not None
    assert restored.entry_id == new.entry_id


async def test_a_deactivated_original_does_not_change_the_correction_chain(stack):
    access, _store, indexer = stack
    old = await _remember(access, indexer, "the port is 9000 for the sidecar")
    new = await _remember(
        access, indexer, "the port is 9100 for the sidecar", supersedes=old.entry_id
    )
    await _operate(access, "deactivate", old.entry_id, headers=OPERATOR)
    await _operate(access, "restore", old.entry_id, headers=OPERATOR)

    latest = await access.latest("local::longterm", old.entry_id)
    assert latest is not None
    assert latest.entry_id == new.entry_id
    assert old.entry_id not in {s.entry.entry_id for s in await access.search("sidecar port")}


# --- 삭제 --------------------------------------------------------------------


async def test_delete_removes_the_entry_from_the_store_and_the_index(stack):
    access, store, indexer = stack
    entry = await _remember(access, indexer, "the port is 9100 for the sidecar")
    await _operate(access, "deactivate", entry.entry_id, headers=OPERATOR)

    response = await _operate(access, "delete", entry.entry_id, headers=OPERATOR)

    assert response.status_code == 200, response.text
    assert store.get(entry.entry_id) is None
    assert entry.entry_id not in indexer.indexes[entry.space].entry_ids
    assert store.deactivated(entry.space, [entry.entry_id]) == set()


async def test_delete_drops_an_entry_still_waiting_in_the_index_queue(stack):
    """색인 전에 지운 항목이 나중에 색인돼 hit 으로 돌아오지 않는다."""
    access, store, indexer = stack
    entry = await access.append(
        "local::longterm", kind=MemoryKind.FACT, content="pending sidecar note"
    )

    await _operate(access, "delete", entry.entry_id, headers=OPERATOR)
    indexer.drain()

    assert entry.entry_id not in indexer.indexes.get(entry.space, _Empty()).entry_ids
    assert store.get(entry.entry_id) is None


class _Empty:
    entry_ids = frozenset()


# --- 자격 --------------------------------------------------------------------


@pytest.mark.parametrize("op", ["deactivate", "restore", "delete"])
async def test_an_agent_token_cannot_reach_operator_routes(stack, op):
    access, store, indexer = stack
    entry = await _remember(access, indexer, "the port is 9100 for the sidecar")

    response = await _operate(
        access, op, entry.entry_id, headers={"authorization": f"Bearer {access.token}"}
    )

    assert (response.status_code, response.json()["code"]) == (401, "MEM_001")
    assert store.get(entry.entry_id) == entry
    assert store.deactivated(entry.space, [entry.entry_id]) == set()


@pytest.mark.parametrize("op", ["deactivate", "delete"])
async def test_a_registry_mode_agent_identity_cannot_reach_operator_routes(op):
    from aaestro.access.client import DecisionSource, Verdict
    from aaestro.catalog import Catalog
    from aaestro.memory.gate import RegistryGate

    class Everyone:
        """어떤 자격이든 researcher 로 확인하는 레지스트리 대역."""

        async def identify(self, credential):
            return RESEARCHER_KEY, DecisionSource.FRESH

        async def decide(self, credential, kind, target, mode=None):
            return Verdict(RESEARCHER_KEY, True, "operator", DecisionSource.FRESH)

    gate = RegistryGate(client=Everyone(), catalog=Catalog.under(REPO_ROOT))  # type: ignore[arg-type]
    access, store, _indexer = _stack(gate=gate)
    try:
        entry = store.append(
            MemoryEntry(
                space=f"local:{RESEARCHER_KEY}:longterm",
                kind=MemoryKind.FACT,
                content="seeded",
                source=MemorySource(agent=RESEARCHER_KEY),
            )
        )
        response = await _operate(
            access, op, entry.entry_id, headers={"authorization": "Bearer agent-identity"}
        )
        assert (response.status_code, response.json()["code"]) == (401, "MEM_001")
        assert store.get(entry.entry_id) is not None
        assert store.deactivated(entry.space, [entry.entry_id]) == set()
    finally:
        store.close()


async def test_operator_routes_are_closed_without_a_configured_credential():
    access, store, indexer = _stack(admin_token=None)
    try:
        entry = await _remember(access, indexer, "the port is 9100 for the sidecar")
        for headers in ({}, OPERATOR, {"authorization": "Bearer "}):
            response = await _operate(access, "deactivate", entry.entry_id, headers=headers)
            assert (response.status_code, response.json()["code"]) == (401, "MEM_001")
        assert store.deactivated(entry.space, [entry.entry_id]) == set()
    finally:
        store.close()


async def test_the_operator_credential_is_checked_before_the_body(stack):
    access, *_ = stack

    response = await access.client.post(
        "/v1/admin/entries/e/deactivate",
        content=b"{not json",
        headers={"content-type": "application/json", "authorization": "Bearer wrong"},
    )

    assert (response.status_code, response.json()["code"]) == (401, "MEM_001")
    assert response.json()["details"] == {}


# --- 입력 거절 -----------------------------------------------------------------


@pytest.mark.parametrize("op", ["deactivate", "restore", "delete"])
async def test_a_malformed_entry_id_is_val_002_without_the_value(stack, op):
    access, *_ = stack
    malformed = "zzmarker" * 20  # 식별자 상한 (128자) 을 넘는다

    response = await _operate(access, op, malformed, headers=OPERATOR)

    body = response.json()
    assert (response.status_code, body["code"]) == (400, "VAL_002")
    assert body["details"]["field"] == "entry_id"
    assert "zzmarker" not in response.text


@pytest.mark.parametrize("op", ["deactivate", "restore", "delete"])
async def test_an_unknown_entry_is_nf_001(stack, op):
    access, *_ = stack

    response = await _operate(access, op, "no-such-entry", headers=OPERATOR)

    assert (response.status_code, response.json()["code"]) == (404, "NF_001")


@pytest.mark.parametrize(
    "body",
    [{}, {"reason": ""}, {"reason": "x" * (MAX_REASON_CHARS + 1)}, {"reason": "r", "extra": 1}],
)
async def test_a_bad_reason_is_refused_and_changes_nothing(stack, body):
    access, store, indexer = stack
    entry = await _remember(access, indexer, "the port is 9100 for the sidecar")

    response = await _operate(access, "deactivate", entry.entry_id, headers=OPERATOR, json=body)

    assert response.status_code == 400, response.text
    assert store.deactivated(entry.space, [entry.entry_id]) == set()


# --- 감사 --------------------------------------------------------------------


async def test_operator_actions_are_audited_without_the_reason(stack):
    access, _store, indexer = stack
    entry = await _remember(access, indexer, "the port is 9100 for the sidecar")

    with capture_logs() as logs:
        await _operate(
            access,
            "deactivate",
            entry.entry_id,
            headers=OPERATOR,
            json={"reason": "zzreason-secret"},
        )
        await _operate(access, "delete", entry.entry_id, headers=OPERATOR)

    audited = [line for line in logs if line["event"] == "memory operator action"]
    assert [(line["op"], line["decided_by"]) for line in audited] == [
        ("deactivate", "operator"),
        ("delete", "operator"),
    ]
    assert all(line["memory_space"] == entry.space for line in audited)
    assert all(line["entry_id"] == entry.entry_id for line in audited)
    assert "zzreason-secret" not in str(logs)
    assert ADMIN not in str(logs)


async def test_a_refused_entry_id_is_audited_without_the_value(stack):
    access, *_ = stack

    with capture_logs() as logs:
        await _operate(access, "deactivate", "zzmarker" * 20, headers=OPERATOR)

    failed = [line for line in logs if line["event"] == "memory operator action failed"]
    assert len(failed) == 1
    assert failed[0]["error_code"] == "VAL_002"
    assert (failed[0]["op"], failed[0]["decided_by"]) == ("deactivate", "operator")
    assert failed[0]["memory_space"] == ""
    assert "entry_id" not in failed[0]
    assert "zzmarker" not in str(logs)


async def test_a_failed_index_cleanup_is_audited_as_failed(stack):
    """색인 정리가 실패하면 성공 감사가 먼저 남지 않는다 — 실패 줄 하나와 에러."""
    _access, store, _indexer = stack
    entry = store.append(
        MemoryEntry(
            space=f"local:{RESEARCHER_KEY}:longterm",
            kind=MemoryKind.FACT,
            content="seeded",
            source=MemorySource(agent=RESEARCHER_KEY),
        )
    )

    def broken(space: str, entry_id: str) -> None:
        raise RuntimeError("index gone")

    with capture_logs() as logs, pytest.raises(RuntimeError):
        MemoryService(store=store).delete(entry.entry_id, forget=broken)

    events = [line["event"] for line in logs]
    assert "memory operator action" not in events
    failed = [line for line in logs if line["event"] == "memory operator action failed"]
    assert len(failed) == 1
    assert failed[0]["exception_type"] == "RuntimeError"
    assert failed[0]["entry_id"] == entry.entry_id


# --- 검색 자리 (k) -------------------------------------------------------------


async def test_a_deactivated_entry_does_not_take_a_result_slot(stack):
    """k=1 에서 비활성 1위 · 정상 2위면 정상 항목이 나온다 — 색인이 k 를 고르기 전에 뺀다."""
    access, _store, indexer = stack
    top = await _remember(access, indexer, "sidecar port sidecar port")
    other = await _remember(access, indexer, "the port is 9100 for the sidecar")
    assert [s.entry.entry_id for s in await access.search("sidecar port", k=1)] == [top.entry_id]

    await _operate(access, "deactivate", top.entry_id, headers=OPERATOR)

    assert [s.entry.entry_id for s in await access.search("sidecar port", k=1)] == [other.entry_id]


# --- 정정 체인 삭제 -------------------------------------------------------------


async def _chain(access, indexer):
    a = await _remember(access, indexer, "the port is 9000 for the sidecar")
    b = await _remember(access, indexer, "the port is 9050 for the sidecar", supersedes=a.entry_id)
    c = await _remember(access, indexer, "the port is 9100 for the sidecar", supersedes=b.entry_id)
    return a, b, c


@pytest.mark.parametrize("which", ["middle", "end"])
async def test_delete_refuses_an_entry_that_still_replaces_a_stored_one(stack, which):
    access, store, indexer = stack
    a, b, c = await _chain(access, indexer)
    target = b if which == "middle" else c

    with capture_logs() as logs:
        response = await _operate(access, "delete", target.entry_id, headers=OPERATOR)

    body = response.json()
    assert (response.status_code, body["code"]) == (400, "VAL_002")
    assert body["details"] == {"field": "entry_id", "reason": "supersedes_stored_entry"}
    assert all(store.get(e.entry_id) == e for e in (a, b, c))
    assert target.entry_id in indexer.indexes[target.space].entry_ids
    failed = [line for line in logs if line["event"] == "memory operator action failed"]
    assert [(line["op"], line["status"]) for line in failed] == [("delete", "failed")]
    # 거절 뒤에도 옛 내용은 가려져 있다
    ids = {s.entry.entry_id for s in await access.search("sidecar port", k=10)}
    assert ids == {c.entry_id}
    latest = await access.latest("local::longterm", a.entry_id)
    assert latest is not None
    assert latest.entry_id == c.entry_id


async def test_delete_succeeds_oldest_first(stack):
    access, store, indexer = stack
    chain = await _chain(access, indexer)

    for entry in chain:
        response = await _operate(access, "delete", entry.entry_id, headers=OPERATOR)
        assert response.status_code == 200, response.text

    assert all(store.get(e.entry_id) is None for e in chain)


async def test_delete_ignores_a_supersedes_target_in_another_space(stack):
    """정정은 같은 space 안에서만 대체하므로 거절도 같은 space 의 대상만 본다."""
    access, store, indexer = stack
    other = store.append(
        MemoryEntry(
            space="local:other:longterm",
            kind=MemoryKind.FACT,
            content="elsewhere",
            source=MemorySource(agent="other"),
        )
    )
    pointing = store.append(
        MemoryEntry(
            space=f"local:{RESEARCHER_KEY}:longterm",
            kind=MemoryKind.FACT,
            content="points across spaces",
            source=MemorySource(agent=RESEARCHER_KEY),
            supersedes=other.entry_id,
        )
    )

    response = await _operate(access, "delete", pointing.entry_id, headers=OPERATOR)

    assert response.status_code == 200, response.text
    assert store.get(pointing.entry_id) is None
    assert store.get(other.entry_id) is not None


def _tombstone_count(store) -> int:
    return store._conn.execute("SELECT COUNT(*) FROM memory_tombstones").fetchone()[0]


@pytest.mark.parametrize("op", ["deactivate", "restore"])
async def test_a_reason_with_nul_is_refused_and_records_nothing(stack, op):
    """NUL 은 postgres text 가 받지 않는다 — 저장에서 500 이 되기 전에 입구에서 400 이다."""
    access, store, indexer = stack
    entry = await _remember(access, indexer, "sidecar port is 9100")

    response = await _operate(
        access, op, entry.entry_id, headers=OPERATOR, json={"reason": "bad\x00reason"}
    )

    assert (response.status_code, response.json()["code"]) == (400, "VAL_002")
    assert _tombstone_count(store) == 0


@pytest.mark.parametrize("op", ["deactivate", "restore"])
async def test_a_unicode_reason_is_accepted(stack, op):
    access, store, indexer = stack
    entry = await _remember(access, indexer, "sidecar port is 9100")

    response = await _operate(
        access, op, entry.entry_id, headers=OPERATOR, json={"reason": "중복된 사실 — ✓"}
    )

    assert response.status_code == 200, response.text
    assert _tombstone_count(store) == 1


async def test_delete_without_an_indexer_clears_the_recall_index():
    """indexer 없이 만든 앱도 delete 가 검색 색인에서 항목을 뺀다."""
    store = SqliteMemoryStore()
    indexes = IndexRegistry()
    tokens = TokenRegistry()
    secret = tokens.issue(
        build_token(agent=RESEARCHER_KEY, group=None, local=[("longterm", RESEARCHER_KEY)])
    )
    app = create_app(
        MemoryService(store=store),
        Recall(indexes=indexes.indexes, store=store),
        tokens,
        admin_token=ADMIN,
    )
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE_URL)
    access = HttpMemoryAccess(base_url=BASE_URL, token=secret, client=client)
    try:
        first = await access.append("local::longterm", kind=MemoryKind.FACT, content="same words")
        second = await access.append("local::longterm", kind=MemoryKind.FACT, content="same words")
        index = indexes.index_for(f"local:{RESEARCHER_KEY}:longterm")
        for stored in (first, second):
            index.add(stored, ChunkSpec())
        top = (await access.search("same words", k=1))[0].entry.entry_id

        response = await _operate(access, "delete", top, headers=OPERATOR)

        assert response.status_code == 200, response.text
        remaining = await access.search("same words", k=1)
        assert [hit.entry.entry_id for hit in remaining] == [
            ({first.entry_id, second.entry_id} - {top}).pop()
        ]
    finally:
        store.close()


# --- space 재인덱싱 (#1191) -----------------------------------------------------

SPACE = f"local:{RESEARCHER_KEY}:longterm"


async def _reindex(access, space: str = SPACE, **kwargs):
    kwargs.setdefault("headers", OPERATOR)
    kwargs.setdefault("json", {"space": space})
    return await access.client.post("/v1/admin/reindex", **kwargs)


def _search_ids(found) -> list[str]:
    return [scored.entry.entry_id for scored in found]


async def test_reindex_rebuilds_the_space_and_search_still_answers(stack):
    access, _store, indexer = stack
    kept = await _remember(access, indexer, "the port is 9100 for the sidecar")
    other = await _remember(access, indexer, "the sidecar image is pinned")
    before = indexer.indexes[SPACE]

    response = await _reindex(access)

    assert response.status_code == 200, response.text
    assert response.json() == {"space": SPACE, "entries": 2}
    assert indexer.indexes[SPACE] is not before
    assert indexer.indexes[SPACE].entry_ids == {kept.entry_id, other.entry_id}
    assert kept.entry_id in _search_ids(await access.search("sidecar port", k=10))


async def test_reindex_keeps_deactivated_and_superseded_entries_out_of_search(stack):
    access, _store, indexer = stack
    old = await _remember(access, indexer, "the port is 9000 for the sidecar")
    new = await _remember(
        access, indexer, "the port is 9100 for the sidecar", supersedes=old.entry_id
    )
    hidden = await _remember(access, indexer, "the sidecar port moved again")
    await _operate(access, "deactivate", hidden.entry_id, headers=OPERATOR)

    response = await _reindex(access)

    assert response.status_code == 200, response.text
    # 색인은 저장소 전부를 담는다 — 숨김은 검색 시점 규칙이라 복원하면 다시 보인다
    assert response.json()["entries"] == 3
    ids = _search_ids(await access.search("sidecar port", k=10))
    assert ids == [new.entry_id]
    await _operate(access, "restore", hidden.entry_id, headers=OPERATOR)
    assert hidden.entry_id in _search_ids(await access.search("sidecar port", k=10))


async def test_a_failing_embedder_is_mem_003_and_keeps_the_old_index(stack):
    access, _store, indexer = stack
    entry = await _remember(access, indexer, "the port is 9100 for the sidecar")
    before = indexer.indexes[SPACE]
    working = indexer.embedder

    class Broken:
        dimensions = 64

        def embed(self, texts):
            raise RuntimeError("embedding provider down")

    indexer.embedder = Broken()
    response = await _reindex(access)
    indexer.embedder = working

    body = response.json()
    assert (response.status_code, body["code"]) == (500, "MEM_003")
    assert indexer.indexes[SPACE] is before
    assert _search_ids(await access.search("sidecar port", k=10)) == [entry.entry_id]


async def test_reindex_does_not_index_a_queued_entry_twice(stack):
    access, _store, indexer = stack
    queued = await access.append(
        "local::longterm", kind=MemoryKind.FACT, content="the port is 9100 for the sidecar"
    )
    assert indexer.queue.lag == 1

    response = await _reindex(access)
    assert response.json()["entries"] == 1
    indexer.drain()

    chunks = [c for c in indexer.indexes[SPACE].chunks if c.entry_id == queued.entry_id]
    assert len(chunks) == 1
    assert _search_ids(await access.search("sidecar port", k=10)) == [queued.entry_id]

    later = await _remember(access, indexer, "the sidecar also listens on 9200")
    assert later.entry_id in _search_ids(await access.search("sidecar listens", k=10))


async def test_reindex_refuses_without_the_operator_credential():
    access, store, indexer = _stack(admin_token=None)
    try:
        await _remember(access, indexer, "the port is 9100 for the sidecar")
        for headers in ({}, OPERATOR, {"authorization": f"Bearer {access.token}"}):
            response = await _reindex(access, headers=headers)
            assert (response.status_code, response.json()["code"]) == (401, "MEM_001")
    finally:
        store.close()


async def test_reindex_refuses_an_agent_token_and_a_wrong_credential(stack):
    access, _store, indexer = stack
    await _remember(access, indexer, "the port is 9100 for the sidecar")
    before = indexer.indexes[SPACE]

    for headers in ({}, {"authorization": f"Bearer {access.token}"}, {"authorization": "Bearer x"}):
        response = await _reindex(access, headers=headers)
        assert (response.status_code, response.json()["code"]) == (401, "MEM_001")
    assert indexer.indexes[SPACE] is before


async def test_reindex_of_a_malformed_space_is_val_002_without_the_value(stack):
    access, *_ = stack

    with capture_logs() as logs:
        response = await _reindex(access, "zz­marker")

    body = response.json()
    assert (response.status_code, body["code"]) == (400, "VAL_002")
    assert body["details"] == {"field": "space"}
    assert "marker" not in response.text
    failed = [line for line in logs if line["event"] == "memory operator action failed"]
    assert [(line["op"], line["memory_space"]) for line in failed] == [("reindex", "")]


@pytest.mark.parametrize(
    "space",
    [
        # 별칭 규칙 (``MEMORY_ALIAS_CHARS``) 은 `/` 와 `..` 을 받는다 — 경로로는 닿지 않던 id
        f"local:{RESEARCHER_KEY}:notes/archive",
        f"local:{RESEARCHER_KEY}:..",
        f"local:{RESEARCHER_KEY}:x/reindex",
        "run:01mahhb0eqs7775ke3eyh7cr37:scratch",
        "group:research:knowledge",
        "global:org",
    ],
)
async def test_reindex_reaches_any_space_id_through_the_body(stack, space):
    access, store, indexer = stack
    entry = store.append(
        MemoryEntry(
            space=space,
            kind=MemoryKind.FACT,
            content="seeded",
            source=MemorySource(agent=RESEARCHER_KEY),
        )
    )

    response = await _reindex(access, space)

    assert response.status_code == 200, response.text
    assert response.json() == {"space": space, "entries": 1}
    assert indexer.indexes[space].entry_ids == {entry.entry_id}


@pytest.mark.parametrize(
    ("body", "code"),
    [
        ({}, "VAL_001"),  # 빠진 필드는 본문 검증 경로의 VAL_001 이다 (05)
        ({"space": 1}, "VAL_002"),
        ({"space": SPACE, "extra": 1}, "VAL_002"),
        ({"space": None}, "VAL_002"),
    ],
)
async def test_reindex_refuses_a_malformed_body_without_the_value(stack, body, code):
    access, *_ = stack

    response = await _reindex(access, json=body)

    assert (response.status_code, response.json()["code"]) == (400, code)
    assert SPACE not in response.text


async def test_reindex_checks_the_credential_before_reading_the_body(stack):
    access, *_ = stack

    response = await access.client.post(
        "/v1/admin/reindex", content=b"{not json", headers={"content-type": "application/json"}
    )

    assert (response.status_code, response.json()["code"]) == (401, "MEM_001")


async def test_the_old_reindex_path_is_gone(stack):
    access, *_ = stack

    response = await access.client.post(f"/v1/admin/spaces/{SPACE}/reindex", headers=OPERATOR)

    assert response.status_code == 404


async def test_reindex_of_an_unknown_space_is_nf_001(stack):
    access, *_ = stack

    response = await _reindex(access, "local:nobody:nothing")

    assert (response.status_code, response.json()["code"]) == (404, "NF_001")


async def test_reindex_is_audited(stack):
    access, _store, indexer = stack
    await _remember(access, indexer, "the port is 9100 for the sidecar")

    with capture_logs() as logs:
        await _reindex(access)

    audited = [line for line in logs if line["event"] == "memory operator action"]
    assert [(line["op"], line["memory_space"], line["decided_by"]) for line in audited] == [
        ("reindex", SPACE, "operator")
    ]
    assert ADMIN not in str(logs)


class _PausedEmbedder(HashEmbedder):
    """두 번째 항목에서 멈추는 임베더 대역 — 재인덱싱이 worker 를 쥔 채 반쯤 채운 상태를 만든다."""

    def __init__(self, *, fail: bool = False) -> None:
        self.calls = 0
        self.paused = threading.Event()
        self.release = threading.Event()
        self.fail = fail

    def embed(self, texts):
        self.calls += 1
        if self.calls == 2:
            self.paused.set()
            # 상한 — 테스트가 풀어 주지 못해도 worker 가 영원히 막히지 않게
            assert self.release.wait(timeout=5)
            if self.fail:
                raise RuntimeError("embedding provider down")
        return super().embed(texts)


async def _search_waits_on_paused_reindex(access, indexer, embedder):
    """재인덱싱을 멈춘 채 검색을 보내고, 풀기 전에는 검색이 끝나지 않음을 확인한 뒤 둘을 거둔다."""
    indexer.embedder = embedder
    reindexing = asyncio.create_task(_reindex(access))
    assert await asyncio.to_thread(embedder.paused.wait, 5)
    searching = asyncio.create_task(access.search("sidecar port", k=10))
    try:
        # (a) worker 를 재인덱싱이 쥐고 있다 — 검색은 답하지 않는다
        done, _ = await asyncio.wait({searching}, timeout=0.3)
        assert not done
    finally:
        embedder.release.set()
    response = await asyncio.wait_for(reindexing, timeout=5)
    found = await asyncio.wait_for(searching, timeout=5)
    return response, set(_search_ids(found))


async def test_a_search_during_reindex_waits_and_sees_the_whole_new_index(stack):
    access, _store, indexer = stack
    ids = {
        (await _remember(access, indexer, f"the sidecar port is {port}")).entry_id
        for port in (9100, 9200, 9300)
    }
    before = indexer.indexes[SPACE]

    response, found = await _search_waits_on_paused_reindex(access, indexer, _PausedEmbedder())

    assert response.status_code == 200, response.text
    assert indexer.indexes[SPACE] is not before
    # (b) 반쯤 채운 인덱스 (멈춘 시점에는 한 항목뿐) 가 아니라 세 항목 전부
    assert indexer.indexes[SPACE].entry_ids == ids
    assert found == ids


async def test_a_search_during_a_failing_reindex_waits_and_sees_the_old_index(stack):
    access, _store, indexer = stack
    ids = {
        (await _remember(access, indexer, f"the sidecar port is {port}")).entry_id
        for port in (9100, 9200, 9300)
    }
    before = indexer.indexes[SPACE]

    response, found = await _search_waits_on_paused_reindex(
        access, indexer, _PausedEmbedder(fail=True)
    )

    assert (response.status_code, response.json()["code"]) == (500, "MEM_003")
    assert indexer.indexes[SPACE] is before
    assert found == ids


# --- 재인덱싱 피드백 회귀 (#1191 qa) ------------------------------------------------


def _split_stack(*, indexer: IndexRegistry | None):
    """recall 과 indexer 가 서로 다른 dict 를 쓰는 앱 — indexer 가 없으면 색인을 끈 서비스다."""
    store = SqliteMemoryStore()
    tokens = TokenRegistry()
    secret = tokens.issue(
        build_token(agent=RESEARCHER_KEY, group=None, local=[("longterm", RESEARCHER_KEY)])
    )
    recall_indexes: dict = {}
    app = create_app(
        MemoryService(store=store),
        Recall(indexes=recall_indexes, store=store),
        tokens,
        indexer=indexer,
        admin_token=ADMIN,
    )
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE_URL)
    access = HttpMemoryAccess(base_url=BASE_URL, token=secret, client=client)
    return access, store, recall_indexes


@pytest.mark.parametrize("seeded", [False, True])
async def test_reindex_without_an_indexer_is_mem_003_whether_or_not_the_space_exists(seeded):
    access, store, _recall = _split_stack(indexer=None)
    try:
        if seeded:
            await access.append("local::longterm", kind=MemoryKind.FACT, content="seeded")
        with capture_logs() as logs:
            response = await _reindex(access)

        assert (response.status_code, response.json()["code"]) == (500, "MEM_003")
        failed = [line for line in logs if line["event"] == "memory operator action failed"]
        assert [(line["op"], line["error_code"]) for line in failed] == [("reindex", "MEM_003")]
    finally:
        store.close()


async def test_reindex_swaps_the_recall_index_when_it_is_a_separate_dict():
    indexer = IndexRegistry()
    access, store, recall_indexes = _split_stack(indexer=indexer)
    try:
        entry = await access.append(
            "local::longterm", kind=MemoryKind.FACT, content="the port is 9100 for the sidecar"
        )
        indexer.drain()
        # 검색은 recall 쪽 dict 를 본다 — 아직 그 space 의 인덱스가 없다
        assert _search_ids(await access.search("sidecar port", k=10)) == []

        response = await _reindex(access)

        assert response.status_code == 200, response.text
        assert recall_indexes[SPACE] is indexer.indexes[SPACE]
        assert _search_ids(await access.search("sidecar port", k=10)) == [entry.entry_id]
    finally:
        store.close()


async def test_an_index_only_in_the_indexer_dict_counts_as_an_existing_space():
    """인덱스가 indexer 쪽에만 있어도 NF_001 이 아니다 — 비워 다시 만든다."""
    indexer = IndexRegistry()
    access, store, recall_indexes = _split_stack(indexer=indexer)
    try:
        stale = indexer.index_for(SPACE)
        stale.metadata["ghost"] = (MemoryKind.FACT, ())

        response = await _reindex(access)

        assert response.status_code == 200, response.text
        assert response.json() == {"space": SPACE, "entries": 0}
        assert indexer.indexes[SPACE] is not stale
        assert recall_indexes[SPACE].entry_ids == frozenset()
    finally:
        store.close()


async def test_two_concurrent_reindexes_both_succeed_and_leave_one_consistent_index(stack):
    access, _store, indexer = stack
    ids = {
        (await _remember(access, indexer, f"the sidecar port is {port}")).entry_id
        for port in (9100, 9200, 9300)
    }

    with capture_logs() as logs:
        first, second = await asyncio.wait_for(
            asyncio.gather(_reindex(access), _reindex(access)), timeout=5
        )

    assert [first.status_code, second.status_code] == [200, 200]
    assert first.json() == second.json() == {"space": SPACE, "entries": 3}
    index = indexer.indexes[SPACE]
    assert index.entry_ids == ids
    assert sorted(c.entry_id for c in index.chunks) == sorted(ids)
    audited = [line for line in logs if line["event"] == "memory operator action"]
    assert [(line["op"], line["status"]) for line in audited] == [("reindex", "ok")] * 2


async def test_a_cancelled_reindex_request_still_finishes_on_the_worker(stack):
    access, _store, indexer = stack
    ids = {
        (await _remember(access, indexer, f"the sidecar port is {port}")).entry_id
        for port in (9100, 9200, 9300)
    }
    before = indexer.indexes[SPACE]
    embedder = _PausedEmbedder()
    indexer.embedder = embedder

    with capture_logs() as logs:
        request = asyncio.create_task(_reindex(access))
        try:
            assert await asyncio.to_thread(embedder.paused.wait, 5)
            request.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(request, timeout=5)
        finally:
            embedder.release.set()
        # 검색은 같은 worker 뒤에 줄을 선다 — 답이 오면 재인덱싱 작업이 끝난 것이다
        found = await asyncio.wait_for(access.search("sidecar port", k=10), timeout=5)

    assert indexer.indexes[SPACE] is not before
    assert indexer.indexes[SPACE].entry_ids == ids
    assert set(_search_ids(found)) == ids
    audited = [line for line in logs if line["event"] == "memory operator action"]
    assert [(line["op"], line["status"]) for line in audited] == [("reindex", "ok")]
