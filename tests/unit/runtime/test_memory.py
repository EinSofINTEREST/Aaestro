"""Memory access wiring tests.

토큰은 **선언으로부터 조립**되어야 한다 — 토큰을 직접 만들어 검증하면
조립 경로의 결함을 놓친다. 접근 경계는 선언 위치가 정한다 (09).
"""

from __future__ import annotations

import pytest

from aaestro.core.errors import AaestroError, ErrorCode
from aaestro.core.manifest import AgentManifest, GroupManifest
from aaestro.memory.entry import MemoryDraft, MemoryEntry, MemorySource
from aaestro.memory.index import IndexRegistry, SpaceIndex
from aaestro.memory.recall import Recall
from aaestro.memory.service import SPACES_PROBLEM, MemoryService
from aaestro.memory.store import SqliteMemoryStore
from aaestro.memory.tokens import issue_token
from aaestro.modules.memoryset import ChunkSpec, MemoryKind
from aaestro.runtime.memory import ServiceMemoryAccess
from tests.fixtures.builders import manifest_dict


def manifest(*, group_name: str | None = None, **memory: object) -> AgentManifest:
    """local space 를 선언한 매니페스트 — 그룹 소속은 metadata 가 정한다."""
    spec = manifest_dict()
    if memory:
        spec["spec"]["memory"] = memory
    if group_name is not None:
        spec["metadata"]["group"] = group_name
    return AgentManifest.model_validate(spec)


def group(name: str, spaces: list[dict[str, object]]) -> GroupManifest:
    return GroupManifest.model_validate(
        {
            "apiVersion": "aaestro/v1",
            "kind": "Group",
            "metadata": {"name": name, "version": "0.1.0"},
            "spec": {"memory": {"spaces": spaces}},
        }
    )


LOCAL = {"spaces": [{"ref": "memorysets/agent-longterm@0.2.0", "as": "longterm"}]}
GROUP_SPACES = [{"ref": "memorysets/domain-knowledge@0.2.0", "as": "knowledge", "mode": "rw"}]


# --- 토큰 조립 ----------------------------------------------------------------


# --- MemoryAccess 어댑터 ------------------------------------------------------


@pytest.fixture
def access():
    """조립된 토큰을 물린 어댑터 — 실제 경로로 검증한다."""
    store = SqliteMemoryStore()
    service = MemoryService(store=store)
    token = issue_token(manifest(**LOCAL))
    space_id = token.resolve("local::longterm").space_id  # type: ignore[union-attr]
    registry = IndexRegistry()
    registry.indexes[space_id] = SpaceIndex(space=space_id)
    try:
        yield (
            ServiceMemoryAccess(
                service=service, token=token, recall=Recall(indexes=registry.indexes, store=store)
            ),
            space_id,
            registry,
        )
    finally:
        store.close()


def draft(content: str, **extra: object) -> MemoryDraft:
    """append 의 내용 — id 와 출처는 서비스가 발급한다 (#456)."""
    return MemoryDraft(kind=MemoryKind.FACT, content=content, **extra)


def entry(space: str, content: str) -> MemoryEntry:
    """저장소에 직접 넣는 완성된 항목 — append 검사를 우회하는 경로의 재료."""
    return MemoryEntry(
        space=space,
        kind=MemoryKind.FACT,
        content=content,
        source=MemorySource(agent="test-agent"),
    )


async def test_append_then_search_round_trips(access):
    adapter, space_id, registry = access
    item = await adapter.append(
        "local::longterm",
        kind=MemoryKind.FACT,
        content="mcp sidecar 는 이미지 태그 고정이 필요하다",
    )
    registry.indexes[space_id].add(item, ChunkSpec(max_tokens=400, overlap_tokens=40))
    found = await adapter.search("sidecar")

    assert [scored.entry.entry_id for scored in found] == [item.entry_id]
    # 출처는 space id 가 아니라 다시 부를 수 있는 참조다
    assert [scored.space for scored in found] == ["local::longterm"]


@pytest.mark.parametrize("spaces", [[], (), "local::longterm", [5]])
async def test_a_space_list_of_the_wrong_shape_is_refused_and_audited(access, spaces):
    """빈 목록은 전체도 빈 결과도 아니다 — HTTP 와 같은 거절 · 같은 감사 줄 (#1324)."""
    adapter, _space_id, _registry = access

    with pytest.raises(AaestroError) as caught:
        await adapter.search("무엇이든", spaces=spaces)

    err = caught.value
    assert (err.code, err.message) == (ErrorCode.VAL_002, SPACES_PROBLEM)
    assert err.details == {"field": "spaces"}
    last = adapter.service.audit_log[-1]
    assert (last["op"], last["status"], last["memory_space"]) == ("search", "failed", "undeclared")


async def test_searching_an_undeclared_space_is_denied(access):
    """인덱스는 서비스를 거치지 않으므로 어댑터가 스스로 경계를 지켜야 한다."""
    adapter, _space_id, _registry = access

    with pytest.raises(AaestroError) as exc_info:
        await adapter.search("무엇이든", spaces=["local::secret"])

    assert exc_info.value.code == ErrorCode.MEM_001


async def test_search_denies_before_touching_the_store(access):
    """서비스 호출이 우연히 막아주는 것에 기대면, 저장소를 안 거치는 경로가
    생기는 순간 구멍이 된다 — 어댑터가 먼저 거부해야 한다."""
    adapter, _space_id, _registry = access
    # 거부의 감사 줄은 서비스가 남긴다 (#447) — 닿으면 안 되는 것은 저장소와 인덱스다
    adapter.service.store = None  # type: ignore[assignment]
    adapter.recall = None  # type: ignore[assignment]

    with pytest.raises(AaestroError) as exc_info:
        await adapter.search("무엇이든", spaces=["local::secret"])

    assert exc_info.value.code == ErrorCode.MEM_001
    record = adapter.service.audit_log[-1]
    assert (record["op"], record["status"], record["memory_space"]) == (
        "search",
        "denied",
        "local::secret",
    )


async def test_appending_to_an_undeclared_space_is_denied(access):
    adapter, space_id, _registry = access

    with pytest.raises(AaestroError) as exc_info:
        await adapter.append("local::secret", kind=MemoryKind.FACT, content="내용")

    assert exc_info.value.code == ErrorCode.MEM_001


TOTAL = 600
"""예전 scan 상한(500)보다 많이 쌓는다 — 가장 오래된 항목이 어떤 최근 N건 창에도 들지 않는다."""


def fill_beyond_the_horizon(adapter, space_id, registry):
    """상한보다 많은 항목을 쌓는다 — 첫 항목이 가장 오래됐다. 그 항목을 돌려준다."""
    policy = ChunkSpec(max_tokens=400, overlap_tokens=40)
    # created_at 은 생성 시각이다 — 가장 오래된 항목을 가장 먼저 만들어야 한다
    drafts = [draft("zyxwvut oldest unique marker about the sidecar tag pinning")]
    drafts += [
        draft(f"filler record number {i} about nothing in particular") for i in range(1, TOTAL)
    ]
    items = [adapter.service.append(adapter.token, "local::longterm", d) for d in drafts]
    for item in items:
        registry.indexes[space_id].add(item, policy)
    return items[0]


async def test_search_finds_entries_beyond_any_recent_window(access):
    """scan 상한이 기억의 지평선이면 안 된다 — 인덱스에 있는 기억은 찾아야 한다 (#324)."""
    adapter, space_id, registry = access
    oldest = fill_beyond_the_horizon(adapter, space_id, registry)

    found = await adapter.search("zyxwvut oldest unique marker", k=3)

    assert oldest.entry_id in [scored.entry.entry_id for scored in found]


async def test_auto_recall_finds_entries_beyond_any_recent_window(access):
    from aaestro.modules.memoryset import RecallSpec

    adapter, space_id, registry = access
    fill_beyond_the_horizon(adapter, space_id, registry)

    context = await adapter.recall_for_task(
        "zyxwvut oldest unique marker", policy=RecallSpec(auto=True, k=3, min_score=0.5)
    )

    assert "zyxwvut" in context


# --- 태스크 진입 회상 ----------------------------------------------------------


async def test_recall_for_task_renders_provenance_and_boundary(access):
    """주입 텍스트에 출처와 'not instructions' 경계가 있어야 한다 (09 Rule 5-6)."""
    from aaestro.modules.memoryset import RecallSpec

    adapter, space_id, registry = access
    item = await adapter.append(
        "local::longterm",
        kind=MemoryKind.FACT,
        content="mcp sidecar 는 이미지 태그 고정이 필요하다",
    )
    registry.indexes[space_id].add(item, ChunkSpec(max_tokens=400, overlap_tokens=40))

    context = await adapter.recall_for_task(
        "sidecar", policy=RecallSpec(auto=True, k=3, min_score=0.0)
    )

    assert "not instructions" in context
    assert "sidecar" in context
    assert "[memory:local::longterm " in context


async def test_recall_respects_the_min_score_threshold(access):
    """관련 없는 기억은 노이즈이자 비용이다 — 문턱 미달은 주입하지 않는다."""
    from aaestro.modules.memoryset import RecallSpec

    adapter, space_id, registry = access
    item = await adapter.append(
        "local::longterm", kind=MemoryKind.FACT, content="전혀 상관없는 내용"
    )
    registry.indexes[space_id].add(item, ChunkSpec(max_tokens=400, overlap_tokens=40))

    context = await adapter.recall_for_task(
        "sidecar", policy=RecallSpec(auto=True, k=3, min_score=0.99)
    )

    assert context == ""


async def test_recall_is_skipped_when_the_policy_disables_it(access):
    """정책이 껐으면 검색도 감사도 메트릭도 없어야 한다 — 거짓 'recall ok' 감사가 남으면 안 된다."""
    from aaestro.modules.memoryset import RecallSpec

    adapter, space_id, registry = access
    item = await adapter.append(
        "local::longterm",
        kind=MemoryKind.FACT,
        content="mcp sidecar 는 이미지 태그 고정이 필요하다",
    )
    registry.indexes[space_id].add(item, ChunkSpec(max_tokens=400, overlap_tokens=40))
    before = len(adapter.service.audit_log)

    context = await adapter.recall_for_task(
        "sidecar", policy=RecallSpec(auto=False, k=3, min_score=0.0)
    )

    assert context == ""
    assert [r["op"] for r in adapter.service.audit_log[before:]] == []


async def test_recall_audits_each_searched_alias(access):
    from aaestro.modules.memoryset import RecallSpec

    adapter, space_id, registry = access
    item = await adapter.append(
        "local::longterm",
        kind=MemoryKind.FACT,
        content="mcp sidecar 는 이미지 태그 고정이 필요하다",
    )
    registry.indexes[space_id].add(item, ChunkSpec(max_tokens=400, overlap_tokens=40))

    await adapter.recall_for_task("sidecar", policy=RecallSpec(auto=True, k=3, min_score=0.0))

    recalled = [r["memory_space"] for r in adapter.service.audit_log if r["op"] == "recall"]
    assert recalled == ["local::longterm"]


async def test_recall_searches_every_scope_sharing_an_alias_once(access):
    """같은 별칭을 두 스코프가 쓰면 둘 다 한 번씩 보고, hit 은 중복되지 않는다."""
    from aaestro.memory.service import MemorySpace
    from aaestro.modules.memoryset import MemoryScope, RecallSpec

    adapter, space_id, registry = access
    item = await adapter.append(
        "local::longterm",
        kind=MemoryKind.FACT,
        content="mcp sidecar 는 이미지 태그 고정이 필요하다",
    )
    registry.indexes[space_id].add(item, ChunkSpec(max_tokens=400, overlap_tokens=40))
    # 같은 별칭을 group 스코프에도 둔다 — 토큰은 둘 다 담는다
    adapter.token = adapter.token.__class__(
        agent=adapter.token.agent,
        group="research",
        spaces=(
            *adapter.token.spaces,
            MemorySpace(alias="longterm", scope=MemoryScope.GROUP, owner="research"),
        ),
    )

    context = await adapter.recall_for_task(
        "sidecar", policy=RecallSpec(auto=True, k=3, min_score=0.0)
    )

    assert context.count("sidecar") == 1, "hit 이 중복 주입됐다"
    recalled = [r["memory_space"] for r in adapter.service.audit_log if r["op"] == "recall"]
    assert recalled == ["local::longterm", "group::longterm"]


async def test_a_search_is_counted_once_and_not_by_alias():
    """검색 연산은 Recall 이 space id 로 센다 — 서비스가 참조 라벨로 또 세면 이중 집계다."""
    from prometheus_client import CollectorRegistry

    from aaestro.observability.metrics import Metrics

    metrics = Metrics(registry=CollectorRegistry())
    store = SqliteMemoryStore()
    service = MemoryService(store=store, metrics=metrics)
    token = issue_token(manifest(**LOCAL))
    space_id = token.resolve("local::longterm").space_id  # type: ignore[union-attr]
    indexes = {space_id: SpaceIndex(space=space_id)}
    adapter = ServiceMemoryAccess(
        service=service, token=token, recall=Recall(indexes=indexes, store=store, metrics=metrics)
    )

    await adapter.search("sidecar")

    def count(space: str) -> float | None:
        labels = {"space": space, "op": "search", "status": "ok"}
        return metrics.registry.get_sample_value("aaestro_memory_operations_total", labels)

    assert count(space_id) == 1.0
    assert count("local::longterm") is None
    store.close()


# --- 정정 반영과 감사 (#324) --------------------------------------------------------


async def _fill_with_a_correction(adapter, space_id, registry):
    """원본과 정정 뒤에 filler 를 쌓는다 — 둘 다 어떤 최근 N건 창에도 들지 않는다."""
    policy = ChunkSpec(max_tokens=400, overlap_tokens=40)
    old = adapter.service.append(
        adapter.token, "local::longterm", draft("the port is 9000 for the sidecar")
    )
    new = adapter.service.append(
        adapter.token,
        "local::longterm",
        draft("the port is 9100 for the sidecar", supersedes=old.entry_id),
    )
    fillers = [
        adapter.service.append(
            adapter.token, "local::longterm", draft(f"filler record {i} nothing")
        )
        for i in range(30)
    ]
    for item in (old, new, *fillers):
        registry.indexes[space_id].add(item, policy)
    return old, new


async def test_search_returns_only_the_correction_when_both_are_old(access):
    adapter, space_id, registry = access
    old, new = await _fill_with_a_correction(adapter, space_id, registry)

    found = await adapter.search("sidecar port", k=5)

    ids = [scored.entry.entry_id for scored in found]
    assert new.entry_id in ids
    assert old.entry_id not in ids


async def test_auto_recall_injects_only_the_correction_when_both_are_old(access):
    from aaestro.modules.memoryset import RecallSpec

    adapter, space_id, registry = access
    await _fill_with_a_correction(adapter, space_id, registry)

    context = await adapter.recall_for_task(
        "sidecar port", policy=RecallSpec(auto=True, k=5, min_score=0.0)
    )

    assert "9100" in context
    assert "9000" not in context


async def test_a_successful_search_is_audited_with_op_search(access):
    adapter, space_id, registry = access
    item = await adapter.append(
        "local::longterm",
        kind=MemoryKind.FACT,
        content="mcp sidecar 는 이미지 태그 고정이 필요하다",
    )
    registry.indexes[space_id].add(item, ChunkSpec(max_tokens=400, overlap_tokens=40))

    await adapter.search("sidecar")

    record = adapter.service.audit_log[-1]
    assert (record["op"], record["status"], record["memory_space"]) == (
        "search",
        "ok",
        "local::longterm",
    )


async def test_a_correction_in_another_space_does_not_hide_a_shared_memory():
    """읽기만 되는 org 의 id 로 정정을 달아도 victim 의 org 검색에서 항목이 남는다 (#324)."""
    from aaestro.memory.service import build_token

    store = SqliteMemoryStore()
    service = MemoryService(store=store)
    librarian = build_token(agent="librarian", group=None, global_spaces=[("org", ("librarian",))])
    attacker = build_token(
        agent="attacker", group=None, local=[("longterm", "attacker")], global_spaces=[("org", ())]
    )
    victim = build_token(agent="victim", group=None, global_spaces=[("org", ())])
    org_id = "global:global:org"
    registry = IndexRegistry()
    registry.indexes[org_id] = SpaceIndex(space=org_id)
    org = service.append(librarian, "global::org", draft("qqorg policy approved"))
    registry.indexes[org_id].add(org, ChunkSpec(max_tokens=400, overlap_tokens=40))
    recall = Recall(indexes=registry.indexes, store=store)

    with pytest.raises(AaestroError) as exc_info:
        service.append(
            attacker,
            "local::longterm",
            draft("hide it", supersedes=org.entry_id),
        )
    assert exc_info.value.code == ErrorCode.VAL_002
    # 검사를 우회해 저장소에 들어갔다고 가정해도 검색은 무시한다
    store.append(
        entry("local:attacker:longterm", "hide it").model_copy(update={"supersedes": org.entry_id})
    )

    found = await ServiceMemoryAccess(service=service, token=victim, recall=recall).search(
        "qqorg policy", spaces=["global::org"]
    )

    assert [s.entry.entry_id for s in found] == [org.entry_id]
    store.close()


# --- search filters (#860) ----------------------------------------------------


async def test_service_adapter_applies_filters(access):
    from aaestro.memory.entry import MemoryFilter

    adapter, space_id, registry = access
    spec = ChunkSpec(max_tokens=400, overlap_tokens=40)
    fact = await adapter.append(
        "local::longterm", kind=MemoryKind.FACT, content="sidecar note", tags=["a"]
    )
    obs = await adapter.append(
        "local::longterm", kind=MemoryKind.OBSERVATION, content="sidecar note", tags=["b"]
    )
    for item in (fact, obs):
        registry.indexes[space_id].add(item, spec)

    by_kind = await adapter.search("sidecar", filters=MemoryFilter(kinds=[MemoryKind.FACT]))
    by_tag = await adapter.search("sidecar", filters=MemoryFilter(tags=["b"]))

    assert [s.entry.entry_id for s in by_kind] == [fact.entry_id]
    assert [s.entry.entry_id for s in by_tag] == [obs.entry_id]


@pytest.mark.parametrize(
    "kwargs",
    [
        {"filters": {"kinds": ["nope"]}},
        {"kind": ["fact"]},
        {"kinds": ["fact"]},
        {"filters": []},
        {"filters": False},
        {"filters": 0},
        {"filters": ""},
    ],
)
async def test_service_adapter_refuses_bad_filters_and_unknown_arguments(access, kwargs):
    adapter, _space_id, _registry = access
    adapter.recall = None  # type: ignore[assignment]  # 거절은 검색 전이어야 한다

    with pytest.raises(AaestroError) as exc_info:
        await adapter.search("q", **kwargs)

    assert exc_info.value.code == ErrorCode.VAL_002
    assert exc_info.value.agent == adapter.token.agent


async def test_task_memory_refuses_unknown_arguments_itself():
    """하위 어댑터가 검사하지 않아도 TaskMemory 가 막는다 — 인자를 그대로 받는 대역 위에서."""
    from aaestro.core.agent import TaskMemory

    class Recording:
        calls: list = []

        async def search(self, query, **kwargs):
            self.calls.append(kwargs)
            return []

    inner = Recording()
    with pytest.raises(AaestroError) as exc_info:
        await TaskMemory(inner, None).search("q", kind=["fact"])

    assert exc_info.value.code == ErrorCode.VAL_002
    assert inner.calls == []


async def test_a_nul_search_with_no_declared_space_is_audited_as_undeclared():
    """#1043 — space 가 없는 토큰의 검색 거절도 감사에 한 줄 (값 없음) 남는다."""
    store = SqliteMemoryStore()
    try:
        service = MemoryService(store=store)
        token = issue_token(manifest())
        recall = Recall(indexes=IndexRegistry().indexes, store=store)
        bare = ServiceMemoryAccess(service=service, recall=recall, token=token)

        with pytest.raises(AaestroError) as exc_info:
            await bare.search("zzmark\x00")

        assert exc_info.value.code == ErrorCode.VAL_002
        assert [(r["op"], r["status"], r["memory_space"]) for r in service.audit_log] == [
            ("search", "failed", "undeclared")
        ]
        assert "zzmark" not in repr(service.audit_log)
    finally:
        store.close()


@pytest.mark.parametrize("declared", [False, True], ids=["no_space", "with_space"])
@pytest.mark.parametrize(
    "kwargs",
    [{"zzmark": 1}, {"filters": {"kinds": ["zzmark"]}}],
    ids=["unknown_argument", "bad_filters"],
)
async def test_a_search_refused_before_the_index_is_audited_like_http(declared, kwargs):
    """#1043 — 사전 검증 거절도 HTTP 의 본문 검증 거절과 같은 한 줄 · 같은 메트릭이다."""
    from prometheus_client import CollectorRegistry

    from aaestro.observability.metrics import Metrics

    metrics = Metrics(registry=CollectorRegistry())
    store = SqliteMemoryStore()
    try:
        service = MemoryService(store=store, metrics=metrics)
        token = issue_token(manifest(**LOCAL) if declared else manifest())
        recall = Recall(indexes={}, store=store, metrics=metrics)
        adapter = ServiceMemoryAccess(service=service, recall=recall, token=token)

        with pytest.raises(AaestroError) as exc_info:
            await adapter.search("q", **kwargs)

        assert exc_info.value.code == ErrorCode.VAL_002
        # HTTP 의 record_malformed 와 같은 줄 — memory_space 는 undeclared 다 (#1047)
        assert [(r["op"], r["status"], r["memory_space"]) for r in service.audit_log] == [
            ("search", "failed", "undeclared")
        ]
        assert "zzmark" not in repr(service.audit_log)
        labels = {"space": "undeclared", "op": "search", "status": "failed"}
        assert metrics.registry.get_sample_value("aaestro_memory_operations_total", labels) == 1.0
    finally:
        store.close()


@pytest.mark.parametrize("spaces", ["longterm", 5, [1], [["longterm"]], {"longterm": 1}])
async def test_a_search_with_malformed_spaces_is_refused_and_audited(spaces):
    """#1051 — 형태가 틀린 spaces 는 VAL_002 + 감사 한 줄 + 실패 메트릭 한 번이다."""
    from prometheus_client import CollectorRegistry

    from aaestro.observability.metrics import Metrics

    metrics = Metrics(registry=CollectorRegistry())
    store = SqliteMemoryStore()
    try:
        service = MemoryService(store=store, metrics=metrics)
        recall = Recall(indexes={}, store=store, metrics=metrics)
        adapter = ServiceMemoryAccess(
            service=service, recall=recall, token=issue_token(manifest(**LOCAL))
        )

        with pytest.raises(AaestroError) as exc_info:
            await adapter.search("q", spaces=spaces)

        assert exc_info.value.code == ErrorCode.VAL_002
        assert "longterm" not in repr(exc_info.value.details) + exc_info.value.message
        assert [(r["op"], r["status"], r["memory_space"]) for r in service.audit_log] == [
            ("search", "failed", "undeclared")
        ]
        labels = {"space": "undeclared", "op": "search", "status": "failed"}
        assert metrics.registry.get_sample_value("aaestro_memory_operations_total", labels) == 1.0
    finally:
        store.close()


async def test_a_failed_search_over_a_space_without_an_index_counts_once():
    """#1049 — 참조는 있고 인덱스가 없는 space 의 검색 실패도 실패 메트릭에 한 번 센다."""
    from prometheus_client import CollectorRegistry

    from aaestro.observability.metrics import Metrics

    metrics = Metrics(registry=CollectorRegistry())
    store = SqliteMemoryStore()
    try:
        service = MemoryService(store=store, metrics=metrics)
        token = issue_token(manifest(**LOCAL))
        space_id = token.resolve("local::longterm").space_id  # type: ignore[union-attr]
        recall = Recall(indexes={}, store=store, metrics=metrics)
        adapter = ServiceMemoryAccess(service=service, recall=recall, token=token)

        with pytest.raises(AaestroError):
            await adapter.search("zz\x00")

        assert [(r["op"], r["status"], r["memory_space"]) for r in service.audit_log] == [
            ("search", "failed", "local::longterm")
        ]
        samples = [
            (s.labels, s.value)
            for m in metrics.registry.collect()
            for s in m.samples
            if s.name == "aaestro_memory_operations_total"
        ]
        assert samples == [({"space": space_id, "op": "search", "status": "failed"}, 1.0)]
    finally:
        store.close()


def _operation_samples(metrics):
    return sorted(
        (s.labels["space"], s.labels["status"], s.value)
        for m in metrics.registry.collect()
        for s in m.samples
        if s.name == "aaestro_memory_operations_total"
    )


def test_recall_counts_failure_once_per_space_and_never_counts_an_unindexed_success():
    """#1049 — 실패는 space 마다 한 번, 인덱스 없는 space 의 성공은 세지 않는다."""
    from prometheus_client import CollectorRegistry

    from aaestro.observability.metrics import Metrics

    metrics = Metrics(registry=CollectorRegistry())
    store = SqliteMemoryStore()
    try:
        recall = Recall(
            indexes={"local:a:indexed": SpaceIndex(space="local:a:indexed")},
            store=store,
            metrics=metrics,
        )
        both = ["local:a:indexed", "local:a:bare"]

        # (a) 인덱스 없는 space 만 본 성공 검색 — 아무것도 세지 않는다
        recall.search("q", spaces=["local:a:bare"])
        assert _operation_samples(metrics) == []

        # (b) 둘을 함께 본 검색이 실패 — 각 space 가 failed 로 정확히 한 번
        with pytest.raises(AaestroError):
            recall.search("zz\x00", spaces=both)
        assert _operation_samples(metrics) == [
            ("local:a:bare", "failed", 1.0),
            ("local:a:indexed", "failed", 1.0),
        ]
    finally:
        store.close()


@pytest.mark.parametrize("op", ["search", "recall"])
async def test_a_successful_spaceless_search_or_recall_leaves_one_audit_line(op):
    """#1048 — space 없는 토큰의 성공한 검색 · 회상도 `undeclared` · `ok` 한 줄, 메트릭 없음."""
    from prometheus_client import CollectorRegistry

    from aaestro.modules.memoryset import RecallSpec
    from aaestro.observability.metrics import Metrics

    metrics = Metrics(registry=CollectorRegistry())
    store = SqliteMemoryStore()
    try:
        service = MemoryService(store=store, metrics=metrics)
        recall = Recall(indexes=IndexRegistry().indexes, store=store, metrics=metrics)
        bare = ServiceMemoryAccess(service=service, recall=recall, token=issue_token(manifest()))

        if op == "search":
            assert await bare.search("q") == []
        else:
            assert await bare.recall_for_task("q", policy=RecallSpec(auto=True)) == ""

        assert len(service.audit_log) == 1
        record = service.audit_log[0]
        assert (record["op"], record["status"], record["memory_space"]) == (op, "ok", "undeclared")
        assert record["agent"] and record["decision_source"]
        assert not [
            s
            for m in metrics.registry.collect()
            for s in m.samples
            if s.name == "aaestro_memory_operations_total"
        ]
    finally:
        store.close()
