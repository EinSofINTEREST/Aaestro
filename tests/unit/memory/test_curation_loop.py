"""Memory curation loop in the Memory Service (#1232) — fake decision model, fake clock.

설정 ``memory.curation`` 으로 뜨는 정리 루프: 대상 space 조립, space 마다 직렬 회차, 유예 뒤 삭제,
저장소 worker 위의 실행 (결정 호출을 기다리는 동안 worker 를 쥐지 않는다), 종료.
실제 sleep 없음 — 막기 · 풀기는 ``asyncio.Event`` 로 한다.
"""

from __future__ import annotations

import asyncio
import shutil
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from structlog.testing import capture_logs

from aaestro.config import AaestroConfig, MemoryCurationConfig, load_config
from aaestro.core.decision import Question, QuestionKind
from aaestro.core.errors import AaestroError, ErrorCategory
from aaestro.decision.bands import decision_from
from aaestro.decision.client import DecisionClient
from aaestro.memory import __main__ as entry
from aaestro.memory import bootstrap
from aaestro.memory.bootstrap import MemoryDeployment, build_deployment
from aaestro.memory.client import HttpMemoryAccess
from aaestro.memory.curation import (
    DECIDED_BY_PREFIX,
    CurationMode,
    CurationTarget,
    curate_once,
)
from aaestro.memory.embedding import HashEmbedder
from aaestro.memory.http import TokenRegistry, create_app, on_worker, store_worker
from aaestro.memory.index import IndexRegistry
from aaestro.memory.providers import BASE_URL_ENV
from aaestro.memory.recall import Recall
from aaestro.memory.service import MemoryService, aware_utc, build_token
from aaestro.memory.store import SqliteMemoryStore, TombstoneOp
from aaestro.modules.memoryset import ChunkSpec, CurationSpec, MemoryKind
from tests.fixtures.fake_decision import FakeDecisionModel
from tests.fixtures.store_contract import SPACE_LOCAL, make_entry

REPO_ROOT = Path(__file__).resolve().parents[3]
IN_MEMORY = {"AAESTRO_MEMORY__PATH": '":memory:"'}
QUESTION = Question(name="worth_keeping", kind=QuestionKind.PREDICATE, ask="worth keeping")
REF = "decisionsets/memory-curation@0.1.0#worth_keeping"
NOW = datetime(2026, 12, 25, tzinfo=UTC)
ACT, REJECT = 0.95, 0.05
DOWN = AaestroError(ErrorCategory.DECISION, "DEC_001", "provider down", retryable=True)
SECRET = "jev-test-key-0123456789abcdef"  # noqa: S105 — 테스트 대역 값
WAIT_S = 5.0


def clock() -> datetime:
    return NOW


def policy(**overrides: Any) -> CurationSpec:
    base: dict[str, Any] = {
        "trigger_entries": 1,
        "keep_kinds": (MemoryKind.FACT,),
        "question": REF,
        "grace_days": 7,
        "max_tombstones_per_pass": 50,
    }
    return CurationSpec(**{**base, **overrides})


def target(space: str = SPACE_LOCAL, **overrides: Any) -> CurationTarget:
    return CurationTarget(
        space=space,
        description="researcher long-term memory",
        question=QUESTION,
        question_ref=REF,
        policy=policy(**overrides),
    )


def client_of(provider: Any) -> DecisionClient:
    return DecisionClient(provider=provider, agent="memory-service", provider_kind="jev", model="m")


def seed(store: SqliteMemoryStore, count: int, *, space: str = SPACE_LOCAL) -> list[str]:
    ids = []
    for i in range(count):
        entry_ = make_entry(
            space=space,
            kind=MemoryKind.OBSERVATION,
            content=f"memory {i}",
            created_at=NOW - timedelta(days=count - i),
        )
        store.append(entry_)
        ids.append(entry_.entry_id)
    return ids


def rows(store: SqliteMemoryStore, table: str) -> int:
    return store._conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]  # noqa: S608


async def once(store, decision, mode, *targets: CurationTarget, forgotten=None, at=clock):
    forgotten = [] if forgotten is None else forgotten
    await curate_once(
        targets or (target(),),
        store=store,
        decision=decision,
        mode=mode,
        forget=lambda space, entry_id: forgotten.append((space, entry_id)),
        clock=at,
    )
    return forgotten


@pytest.fixture
def store():
    opened = SqliteMemoryStore()
    try:
        yield opened
    finally:
        opened.close()


# --- 회차 -----------------------------------------------------------------------


async def test_record_writes_judgments_only(store):
    ids = seed(store, 2)

    await once(store, client_of(FakeDecisionModel({QUESTION.name: (REJECT, ACT)})), "record")

    assert rows(store, "memory_judgments") == 2
    assert rows(store, "memory_tombstones") == 0
    assert store.deactivated(SPACE_LOCAL, ids) == set()


async def test_enforce_deactivates_stored_and_new_rejects_up_to_the_cap(store):
    ids = seed(store, 3)
    # record 회차가 남긴 reject 도 enforce 가 적용한다
    await once(
        store, client_of(FakeDecisionModel({QUESTION.name: (REJECT, ACT, REJECT)})), "record"
    )
    more = seed(store, 1)
    fake = FakeDecisionModel({QUESTION.name: REJECT})

    await once(store, client_of(fake), CurationMode.ENFORCE, target(max_tombstones_per_pass=2))

    assert store.deactivated(SPACE_LOCAL, [*ids, *more]) == {ids[0], ids[2]}  # 상한 2
    await once(store, client_of(fake), CurationMode.ENFORCE, target(max_tombstones_per_pass=2))
    assert store.deactivated(SPACE_LOCAL, more) == set(more)


async def test_no_pass_at_or_under_the_trigger(store):
    seed(store, 2)
    fake = FakeDecisionModel({QUESTION.name: REJECT})

    await once(store, client_of(fake), CurationMode.ENFORCE, target(trigger_entries=2))

    assert fake.calls == 0
    assert rows(store, "memory_judgments") == 0


@pytest.mark.parametrize("decision", [None, client_of(FakeDecisionModel({QUESTION.name: DOWN}))])
async def test_no_provider_or_unavailable_records_and_deactivates_nothing(store, decision):
    ids = seed(store, 3)

    await once(store, decision, CurationMode.ENFORCE)

    assert rows(store, "memory_judgments") == 0
    assert store.deactivated(SPACE_LOCAL, ids) == set()


async def test_stored_rejects_are_enforced_without_a_decision_model(store):
    """이미 내린 판정은 결정 모델 없이 적용된다 — 엔진 설계 그대로 (#1220)."""
    ids = seed(store, 2)
    await once(store, client_of(FakeDecisionModel({QUESTION.name: (REJECT, ACT)})), "record")

    await once(store, None, CurationMode.ENFORCE)

    assert store.deactivated(SPACE_LOCAL, ids) == {ids[0]}


async def test_one_failing_space_does_not_block_the_next(store):
    class Broken(SqliteMemoryStore):
        def count_space(self, space: str) -> int:
            if space == "local:writer:longterm":
                raise AaestroError(ErrorCategory.MEMORY, "MEM_004", "store down")
            return super().count_space(space)

    broken = Broken()
    ids = seed(broken, 2)
    fake = FakeDecisionModel({QUESTION.name: REJECT})

    with capture_logs() as logs:
        await once(
            broken,
            client_of(fake),
            CurationMode.ENFORCE,
            target("local:writer:longterm"),
            target(),
        )

    assert broken.deactivated(SPACE_LOCAL, ids) == set(ids)
    skipped = [e for e in logs if e["event"] == "memory curation space skipped after failure"]
    assert [(e["memory_space"], e["error_code"]) for e in skipped] == [
        ("local:writer:longterm", "MEM_004")
    ]
    broken.close()


# --- 유예 뒤 삭제 -------------------------------------------------------------------


def _deactivate(store, entry_id: str, *, by: str, at: datetime) -> None:
    store.tombstone(
        SPACE_LOCAL, entry_id, op=TombstoneOp.DEACTIVATE, reason="t", decided_by=by, at=at
    )


async def test_enforce_purges_only_curation_deactivations_past_the_grace(store):
    expired, in_grace, by_operator, restored = seed(store, 4)
    curator = f"{DECIDED_BY_PREFIX}{REF}"
    old = NOW - timedelta(days=8)
    _deactivate(store, expired, by=curator, at=old)
    _deactivate(store, in_grace, by=curator, at=NOW - timedelta(days=6))
    _deactivate(store, by_operator, by="operator", at=old)
    _deactivate(store, restored, by=curator, at=old)
    store.tombstone(
        SPACE_LOCAL, restored, op=TombstoneOp.RESTORE, reason="t", decided_by="operator", at=old
    )
    store.record_judgments(SPACE_LOCAL, REF, [(expired, "reject", 0.05)], at=old)

    forgotten = await once(store, None, CurationMode.ENFORCE, target(trigger_entries=100))

    assert store.get(expired) is None
    assert all(store.get(i) is not None for i in (in_grace, by_operator, restored))
    assert forgotten == [(SPACE_LOCAL, expired)]
    assert store.judged(SPACE_LOCAL, REF, [expired]) == set()
    assert store.deactivated(SPACE_LOCAL, [expired]) == set()


async def test_record_mode_purges_nothing(store):
    (expired,) = seed(store, 1)
    _deactivate(store, expired, by=f"{DECIDED_BY_PREFIX}{REF}", at=NOW - timedelta(days=30))

    await once(store, None, "record", target(trigger_entries=100))

    assert store.get(expired) is not None


async def test_purge_also_drops_the_entry_from_the_index():
    store = SqliteMemoryStore()
    indexer = IndexRegistry(embedder=HashEmbedder())
    app, access, _ = _app(store, indexer)
    worker = app.state.memory_worker
    stored = await access.append(
        "local::longterm", kind=MemoryKind.OBSERVATION, content="stale fact"
    )
    await on_worker(worker, indexer.drain)
    assert stored.entry_id in indexer.indexes[SPACE_LOCAL].entry_ids
    _deactivate(store, stored.entry_id, by=f"{DECIDED_BY_PREFIX}{REF}", at=NOW - timedelta(days=9))

    await curate_once(
        (target(trigger_entries=100),),
        store=store,
        decision=None,
        mode=CurationMode.ENFORCE,
        forget=app.state.memory_forget,
        run=_runner(worker),
        clock=clock,
    )

    assert store.get(stored.entry_id) is None
    assert stored.entry_id not in indexer.indexes[SPACE_LOCAL].entry_ids
    assert await access.search("stale fact") == []
    worker.shutdown(wait=True)
    store.close()


# --- worker · 종료 ---------------------------------------------------------------


def _runner(worker):  # type: ignore[no-untyped-def]
    async def run(fn, /, *args, **kwargs):  # type: ignore[no-untyped-def]
        return await on_worker(worker, fn, *args, **kwargs)

    return run


def _app(store: SqliteMemoryStore, indexer: IndexRegistry):  # type: ignore[no-untyped-def]
    tokens = TokenRegistry()
    token = build_token(agent="researcher", group=None, local=[("longterm", "researcher")])
    app = create_app(
        MemoryService(store=store),
        Recall(indexes=indexer.indexes, store=store),
        tokens,
        indexer=indexer,
        worker=store_worker(),
    )
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://m.test")
    access = HttpMemoryAccess(base_url="http://m.test", token=tokens.issue(token), client=client)
    return app, access, token


class HeldDecision(FakeDecisionModel):
    """느린 provider — decide 에 들어가면 ``entered`` 를 켜고 ``release`` 까지 붙잡힌다."""

    def __init__(self) -> None:
        super().__init__({QUESTION.name: REJECT})
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def decide(self, state, questions):  # type: ignore[no-untyped-def]
        self.entered.set()
        await self.release.wait()
        return [decision_from(q, REJECT) for q in questions]


async def test_routes_answer_while_a_pass_waits_on_the_decision_model():
    store = SqliteMemoryStore()
    indexer = IndexRegistry(embedder=HashEmbedder())
    app, access, _ = _app(store, indexer)
    worker = app.state.memory_worker
    seed(store, 2)
    held = HeldDecision()
    curating = asyncio.create_task(
        curate_once(
            (target(),),
            store=store,
            decision=client_of(held),
            mode=CurationMode.ENFORCE,
            forget=app.state.memory_forget,
            run=_runner(worker),
            clock=clock,
        )
    )
    try:
        await asyncio.wait_for(held.entered.wait(), WAIT_S)

        assert (await access.client.get("/v1/health")).status_code == 200
        stored = await access.append(
            "local::longterm", kind=MemoryKind.FACT, content="written mid pass"
        )
        await on_worker(worker, indexer.drain)
        found = await access.search("written mid pass")

        assert not curating.done(), "routes answered only after the pass finished"
        assert stored.entry_id in {hit.entry.entry_id for hit in found}
    finally:
        held.release.set()
        await asyncio.wait_for(curating, WAIT_S)
    assert rows(store, "memory_tombstones") == 2
    worker.shutdown(wait=True)
    store.close()


async def test_shutdown_ends_a_pass_waiting_on_the_decision_model(monkeypatch):
    store = SqliteMemoryStore()
    indexer = IndexRegistry(embedder=HashEmbedder())
    app, _access, _ = _app(store, indexer)
    seed(store, 2)
    held = HeldDecision()

    async def serve(self) -> None:
        await asyncio.wait_for(held.entered.wait(), WAIT_S)

    monkeypatch.setattr(entry.uvicorn.Server, "serve", serve)
    deployment = MemoryDeployment(
        app=app,
        indexer=indexer,
        store=store,
        curation_targets=(target(),),
        decision=client_of(held),
    )
    # 검증을 건너뛴 0 초 주기 — 실제로 자지 않는다
    settings = MemoryCurationConfig.model_construct(mode="enforce", interval_s=0)
    before = asyncio.all_tasks()

    await asyncio.wait_for(entry._run(deployment, 0, interval_s=60, curation=settings), WAIT_S)  # noqa: SLF001

    left = [t for t in asyncio.all_tasks() - before if t is not asyncio.current_task()]
    assert all(t.done() for t in left)
    assert rows(store, "memory_judgments") == 0  # 판정 전에 끊겼다 — 반쪽 기록 없음
    store.close()


async def test_off_starts_no_curation_task(monkeypatch):
    store = SqliteMemoryStore()
    app, _access, _ = _app(store, IndexRegistry(embedder=HashEmbedder()))
    names: list[str] = []

    async def serve(self) -> None:
        names.extend(t.get_name() for t in asyncio.all_tasks())

    monkeypatch.setattr(entry.uvicorn.Server, "serve", serve)
    deployment = MemoryDeployment(app=app, store=store, curation_targets=(target(),))

    await entry._run(deployment, 0, interval_s=60, curation=MemoryCurationConfig())  # noqa: SLF001

    assert "memory-indexer" in names and "memory-curation" not in names
    store.close()


# --- 조립 ------------------------------------------------------------------------


JEV = {"kind": "jev", "base_url": "https://jev.test", "locales": ["en"]}
ENFORCE = {"mode": "enforce", "provider": "jev", "model": "jev-1.13", "key_env": "CURATION_KEY"}


def _config(declared: dict[str, Any] = JEV, /, **curation: Any) -> AaestroConfig:
    base = load_config("dev", config_dir=REPO_ROOT / "configs", environ=IN_MEMORY)
    data = base.model_dump(mode="json")
    data["memory"]["curation"] = curation
    data["decision"]["providers"] = {"jev": declared}
    return AaestroConfig.model_validate(data)


def test_off_assembles_no_targets_and_no_client(token_root):
    deployment = build_deployment(_config(), root=token_root)

    assert deployment.curation_targets == ()
    assert deployment.decision is None


def test_record_assembles_every_persistent_curated_space(token_root):
    with capture_logs() as logs:
        deployment = build_deployment(_config(mode="record"), root=token_root)

    # 기대 집합은 저장소 선언에서 따로 읽는다 — 부분집합이면 local 대상이 전부 빠져도 통과한다
    local = {
        f"local:{doc['metadata']['name']}:{space['as']}"
        for doc in (
            yaml.safe_load(p.read_text()) for p in (REPO_ROOT / "agents").glob("*/manifest.yaml")
        )
        for space in (doc["spec"].get("memory") or {}).get("spaces", [])
    }
    assert local
    assert {t.space for t in deployment.curation_targets} == {
        *local,
        "group:research:knowledge",
        "global:global:org",
    }
    assert all(
        t.question_ref.startswith("decisionsets/memory-curation@")
        for t in deployment.curation_targets
    )
    assert all(t.question.kind is QuestionKind.PREDICATE for t in deployment.curation_targets)
    assert deployment.decision is None
    assert any(e["event"] == "memory curation runs without a decision provider" for e in logs)


def test_provider_key_comes_from_the_named_env_and_is_never_shown(token_root):
    config = _config(mode="enforce", provider="jev", model="jev-1.13", key_env="CURATION_KEY")

    with capture_logs() as logs:
        deployment = build_deployment(config, root=token_root, environ={"CURATION_KEY": SECRET})

    assert isinstance(deployment.decision, DecisionClient)
    assert deployment.decision.provider._headers == {"authorization": f"Bearer {SECRET}"}  # noqa: SLF001
    shown = f"{logs} {deployment.decision!r} {config!r} {config.model_dump()}"
    assert SECRET not in shown


def test_a_missing_key_warns_with_the_env_name_only(token_root):
    config = _config(mode="enforce", provider="jev", model="jev-1.13", key_env="CURATION_KEY")

    with capture_logs() as logs:
        deployment = build_deployment(config, root=token_root, environ={})

    assert deployment.decision is not None
    warned = [e for e in logs if e["event"] == "memory curation decision key is not set"]
    assert [e["setting"] for e in warned] == ["CURATION_KEY"]


def test_a_malformed_key_refuses_to_start_without_showing_it(token_root):
    config = _config(mode="enforce", provider="jev", model="jev-1.13", key_env="CURATION_KEY")
    bad = "has spaces\nand-newline"

    with pytest.raises(AaestroError) as exc_info:
        build_deployment(config, root=token_root, environ={"CURATION_KEY": bad})

    assert exc_info.value.code == "CFG_001"
    assert bad not in f"{exc_info.value} {exc_info.value.details}"


def test_an_unresolvable_curation_question_refuses_to_start(token_root, monkeypatch):
    class NoQuestions:
        def __init__(self, registry: object) -> None: ...

        def load(self, ref: str) -> object:
            return type("Loaded", (), {"questions": {}})()

    monkeypatch.setattr(bootstrap, "DecisionsetLoader", NoQuestions)

    with pytest.raises(AaestroError) as exc_info:
        build_deployment(_config(mode="record"), root=token_root)

    assert exc_info.value.code == "MOD_001"


def test_a_plaintext_provider_is_refused_on_the_direct_path(token_root):
    """프록시의 사설 목적지 강제가 없는 직접 경로 — opt-in 이 있어도 평문은 기동 거절."""
    url = "http://decide.example.com"
    plain = {**JEV, "base_url": url, "allow_plaintext": True}

    with pytest.raises(AaestroError) as exc_info:
        build_deployment(
            _config(plain, **ENFORCE), root=token_root, environ={"CURATION_KEY": SECRET}
        )

    assert exc_info.value.code == "CFG_001"
    # 어댑터 종류와 무관한 직접 경로의 검사 — 어댑터의 평문 거절에 기대지 않는다
    assert "calls its decision provider directly" in exc_info.value.message
    assert exc_info.value.details == {"provider": "jev"}
    assert url not in str(exc_info.value)


def test_a_provider_without_the_decisionset_locale_refuses_to_start(token_root):
    korean = {**JEV, "locales": ["ko"]}

    with pytest.raises(AaestroError) as exc_info:
        build_deployment(_config(korean, **ENFORCE), root=token_root, environ={})

    assert exc_info.value.code == "MOD_003"
    assert exc_info.value.details["locale"] == "en"
    assert exc_info.value.details["module_ref"].startswith("decisionsets/memory-curation@")


async def test_shutdown_closes_the_decision_client_and_survives_a_failed_close(monkeypatch):
    class Closing(FakeDecisionModel):
        closed = False

        async def aclose(self) -> None:
            Closing.closed = True
            raise OSError("socket already gone")

    store = SqliteMemoryStore()
    app, _access, _ = _app(store, IndexRegistry(embedder=HashEmbedder()))
    worker = app.state.memory_worker

    async def serve(self) -> None:
        return None

    monkeypatch.setattr(entry.uvicorn.Server, "serve", serve)
    decision = client_of(Closing({QUESTION.name: ACT}))
    deployment = MemoryDeployment(app=app, store=store, decision=decision)

    with capture_logs() as logs:
        await entry._run(deployment, 0, interval_s=60, curation=MemoryCurationConfig())  # noqa: SLF001

    assert Closing.closed
    assert any(e["event"] == "memory curation decision client close failed" for e in logs)
    assert worker._shutdown  # noqa: SLF001 — 닫기 실패 뒤에도 worker 정리가 돌았다
    store.close()


async def test_grace_is_measured_in_utc_whatever_the_clock_offset(store):
    """+09:00 시계의 ISO 문자열은 UTC 기록보다 글자로 크다 — 정규화하지 않으면 6.9일에 지운다."""
    (young,) = seed(store, 1)
    _deactivate(
        store,
        young,
        by=f"{DECIDED_BY_PREFIX}{REF}",
        at=NOW - timedelta(days=7) + timedelta(hours=1),
    )
    seoul = timezone(timedelta(hours=9))

    await once(
        store,
        None,
        CurationMode.ENFORCE,
        target(trigger_entries=100),
        at=lambda: NOW.astimezone(seoul),
    )

    assert store.get(young) is not None
    await once(
        store,
        None,
        CurationMode.ENFORCE,
        target(trigger_entries=100),
        at=lambda: (NOW + timedelta(hours=2)).astimezone(seoul),
    )
    assert store.get(young) is None


def test_a_naive_clock_is_refused():
    with pytest.raises(AaestroError) as exc_info:
        aware_utc(datetime(2026, 12, 25))  # noqa: DTZ001 — naive 시계를 일부러 만든다

    assert exc_info.value.code == "MEM_002"


def test_curation_questions_follow_the_configured_decisionset_root(tmp_path):
    """``registry.roots.decisionsets`` 를 기본 배치 밖에 두어도 정리 질문을 그곳에서 찾는다."""
    root = tmp_path / "moved-root"
    (root / "modules").mkdir(parents=True)
    for name in ("agents", "groups", "configs"):
        (root / name).symlink_to(REPO_ROOT / name, target_is_directory=True)
    for kind in ("skillsets", "promptsets", "memorysets", "skillpacks"):
        (root / "modules" / kind).symlink_to(REPO_ROOT / "modules" / kind, target_is_directory=True)
    (root / "elsewhere").mkdir()
    (root / "elsewhere" / "decisionsets").symlink_to(
        REPO_ROOT / "modules" / "decisionsets", target_is_directory=True
    )
    (root / "graphs").mkdir()
    config = _config(mode="record")
    roots = {**config.registry.roots.model_dump(), "decisionsets": "./elsewhere/decisionsets"}
    moved = config.model_copy(
        update={
            "registry": config.registry.model_copy(
                update={"roots": type(config.registry.roots)(**roots)}
            )
        }
    )

    deployment = build_deployment(moved, root=root)

    assert deployment.curation_targets


def test_embedding_policy_follows_the_configured_memoryset_root(tmp_path, monkeypatch):
    """``registry.roots.memorysets`` 를 옮겨도 임베딩 정책과 정리 대상을 그곳에서 읽는다."""
    root = tmp_path / "moved-root"
    (root / "modules").mkdir(parents=True)
    for name in ("agents", "groups", "configs"):
        (root / name).symlink_to(REPO_ROOT / name, target_is_directory=True)
    for kind in ("skillsets", "promptsets", "memorysets", "decisionsets", "skillpacks"):
        (root / "modules" / kind).symlink_to(REPO_ROOT / "modules" / kind, target_is_directory=True)
    # 기본 루트 (저장소 정책) 와 값이 모두 다른 사본 — 어느 쪽을 읽었는지 결과로 갈린다
    moved_sets = root / "elsewhere" / "memorysets"
    shutil.copytree(REPO_ROOT / "modules" / "memorysets", moved_sets)
    for path in moved_sets.rglob("memoryset.yaml"):
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        index = data["spec"]["index"]
        index["embedding"].update(model="moved-embedding", dimensions=8)
        index["chunk"] = {"max_tokens": 123, "overlap_tokens": 17}
        if "curation" in data["spec"]:
            data["spec"]["curation"]["trigger_entries"] = 77
        path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    (root / "graphs").mkdir()
    config = _config(mode="record")
    roots = {**config.registry.roots.model_dump(), "memorysets": "./elsewhere/memorysets"}
    moved = config.model_copy(
        update={
            "registry": config.registry.model_copy(
                update={"roots": type(config.registry.roots)(**roots)}
            )
        }
    )
    monkeypatch.setenv(BASE_URL_ENV, "http://embeddings.invalid")
    chunks: list[ChunkSpec] = []
    real_create_app = bootstrap.create_app

    def capture(*args: Any, **kwargs: Any) -> Any:
        chunks.append(kwargs["chunk"])
        return real_create_app(*args, **kwargs)

    monkeypatch.setattr(bootstrap, "create_app", capture)

    deployment = build_deployment(moved, root=root)

    embedder = deployment.indexer.embedder
    assert (embedder.model, embedder.dimensions) == ("moved-embedding", 8)
    assert chunks == [ChunkSpec(max_tokens=123, overlap_tokens=17)]
    assert {t.policy.trigger_entries for t in deployment.curation_targets} == {77}


async def test_a_cancel_while_closing_the_decision_client_still_closes_access(monkeypatch):
    """provider 닫기를 기다리는 중 취소가 와도 access 정리는 돌고, 취소는 그대로 올라간다."""
    closing = asyncio.Event()

    class Stuck(FakeDecisionModel):
        async def aclose(self) -> None:
            closing.set()
            await asyncio.Event().wait()

    class Access:
        closed = False

        async def watch(self) -> None:
            await asyncio.Event().wait()

        async def aclose(self) -> None:
            Access.closed = True

    store = SqliteMemoryStore()
    app, _access, _ = _app(store, IndexRegistry(embedder=HashEmbedder()))

    async def serve(self) -> None:
        return None

    monkeypatch.setattr(entry.uvicorn.Server, "serve", serve)
    deployment = MemoryDeployment(
        app=app, store=store, access=Access(), decision=client_of(Stuck({QUESTION.name: ACT}))
    )
    running = asyncio.create_task(
        entry._run(deployment, 0, interval_s=60, curation=MemoryCurationConfig())  # noqa: SLF001
    )
    await asyncio.wait_for(closing.wait(), WAIT_S)
    running.cancel()

    with pytest.raises(asyncio.CancelledError):
        await running
    assert Access.closed
    store.close()
