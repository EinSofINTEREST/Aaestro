"""A2A call tickets and the declared-connection check (#281).

저장소의 `research-pipeline` 은 researcher → planner 만 선언한다. 역방향은 선언이 없다.
"""

from __future__ import annotations

import dataclasses
import sqlite3
from pathlib import Path

import pytest

from aaestro.access.baselines import A2ABaseline
from aaestro.access.model import ResourceKind
from aaestro.access.registry import (
    INVALID_TICKET,
    TICKET_TTL_S,
    VERIFIED_TICKET_KEEP_S,
    AccessRegistry,
    credential_hash,
)
from aaestro.access.store import InMemoryAccessStore, SqliteAccessStore
from aaestro.catalog import Catalog
from aaestro.core.errors import AaestroError, ErrorCode
from tests.fixtures.keys import (
    KEY_1,
    KEY_2,
    KEY_3,
    KEY_4,
    KEY_5,
    KEY_6,
    KEY_7,
    KEY_8,
    PERMISSION_AGENT,
    PERMISSIONS,
    PLANNER,
    RESEARCH_PIPELINE,
    RESEARCHER,
    WRITER,
)

ALPHA, BETA, OTHER = KEY_1, KEY_2, KEY_3
GRAPH_ONE, GRAPH_TWO, G1, G2 = KEY_4, KEY_5, KEY_6, KEY_7

REPO_ROOT = Path(__file__).resolve().parents[3]
GRAPH = RESEARCH_PIPELINE


class Clock:
    def __init__(self) -> None:
        self.now = 1_000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def registry(clock) -> AccessRegistry:
    catalog = Catalog.under(REPO_ROOT)
    store = InMemoryAccessStore()
    return AccessRegistry(
        store=store,
        catalog=catalog,
        baselines={ResourceKind.A2A: A2ABaseline(catalog, store)},
        clock=clock,
    )


@pytest.fixture
def agents(registry) -> dict[str, str]:
    return {
        name: registry.issue_identity(name, "dep-1", graph=GRAPH)
        for name in (PLANNER, RESEARCHER, WRITER)
    }


def verify(registry, agents, *, callee: str, caller: str = RESEARCHER, ticket: str | None = None):
    if ticket is None:
        ticket, _ = registry.issue_ticket(agents[caller], callee)
    return registry.verify_ticket(agents[callee], ticket)


# --- 선언된 연결 ----------------------------------------------------------------


def test_a_declared_connection_is_allowed_by_the_callee(registry, agents):
    decision = verify(registry, agents, callee=PLANNER)

    assert decision.allowed
    assert (decision.agent, decision.decided_by) == (RESEARCHER, "declaration")


def test_an_allowed_verification_is_recorded_for_response_delivery(registry):
    """응답 전달이 호출자를 정하는 기록 (#372) — 표의 주인 신원 (같은 이름의 다른 배포가 아니다)."""
    registry.issue_identity(RESEARCHER, "dep-1", graph=GRAPH)
    caller = registry.issue_identity(RESEARCHER, "dep-2", graph=GRAPH)
    callee = registry.issue_identity(PLANNER, "dep-2", graph=GRAPH)
    ticket, expires_at = registry.issue_ticket(caller, PLANNER)

    assert registry.verify_ticket(callee, ticket).allowed
    record = registry.store.verified(credential_hash(callee), credential_hash(ticket))

    assert record is not None and record.caller_hash == credential_hash(caller)
    assert record.expires_at == expires_at + VERIFIED_TICKET_KEEP_S
    assert registry.store.verified(credential_hash(caller), credential_hash(ticket)) is None


def test_the_reverse_direction_is_not_declared(registry, agents):
    """방향은 선언의 문제다 — planner → researcher 는 선언이 없다."""
    assert not verify(registry, agents, caller=PLANNER, callee=RESEARCHER).allowed


def test_a_connection_in_a_graph_that_is_not_deployed_does_not_count(registry):
    """저장소에 그래프가 있어도 호출자가 그 그래프로 배포되지 않았으면 연결이 아니다."""
    caller = registry.issue_identity(RESEARCHER, "dep-9", graph="")
    callee = registry.issue_identity(PLANNER, "dep-9", graph="")
    ticket, _ = registry.issue_ticket(caller, PLANNER)

    assert not registry.verify_ticket(callee, ticket).allowed


def test_revoking_the_connection_denies_the_next_call_and_lifting_restores_it(registry, agents):
    ticket, _ = registry.issue_ticket(agents[RESEARCHER], PLANNER)
    rule = registry.revoke(RESEARCHER, ResourceKind.A2A, PLANNER, reason="incident")

    assert not registry.verify_ticket(agents[PLANNER], ticket).allowed

    registry.lift(rule.rule_id)
    assert registry.verify_ticket(agents[PLANNER], ticket).allowed


# --- 표가 증명하는 것 -------------------------------------------------------------


def test_a_ticket_only_works_for_the_callee_it_was_issued_for(registry, agents):
    """표를 받은 피호출자가 그것을 들고 호출자 행세를 하지 못한다."""
    ticket, _ = registry.issue_ticket(agents[RESEARCHER], PLANNER)

    replayed = registry.verify_ticket(agents[WRITER], ticket)

    assert not replayed.allowed and replayed.decided_by == INVALID_TICKET


def test_a_forged_or_expired_ticket_is_denied(registry, agents, clock):
    assert verify(registry, agents, callee=PLANNER, ticket="forged").decided_by == INVALID_TICKET

    ticket, expires_at = registry.issue_ticket(agents[RESEARCHER], PLANNER)
    assert expires_at == clock.now + TICKET_TTL_S
    clock.now = expires_at

    assert registry.verify_ticket(agents[PLANNER], ticket).decided_by == INVALID_TICKET


def test_a_ticket_dies_with_the_callers_identity(registry, agents):
    ticket, _ = registry.issue_ticket(agents[RESEARCHER], PLANNER)

    registry.revoke_deployment("dep-1")
    live_planner = registry.issue_identity(PLANNER, "dep-2", graph=GRAPH)

    assert registry.verify_ticket(live_planner, ticket).decided_by == INVALID_TICKET


def test_a_decision_is_cached_no_longer_than_the_ticket_lives(registry, agents):
    ticket, expires_at = registry.issue_ticket(agents[RESEARCHER], PLANNER)

    assert registry.verify_ticket(agents[PLANNER], ticket).valid_until == expires_at


def test_a_ticket_is_the_callers_own_identity_and_not_a_credential(registry, agents):
    """표로는 신원이 되지 않는다 — Memory Service 같은 다른 강제 지점에서 쓸 수 없다."""
    ticket, _ = registry.issue_ticket(agents[RESEARCHER], PLANNER)

    with pytest.raises(AaestroError) as exc_info:
        registry.identify(ticket)

    assert exc_info.value.code == ErrorCode.ACC_001


@pytest.mark.parametrize(
    ("call", "code"),
    [
        (lambda r, a: r.issue_ticket("made-up", PLANNER), ErrorCode.ACC_001),
        (lambda r, a: r.issue_ticket(a[RESEARCHER], KEY_8), ErrorCode.NF_001),
        (lambda r, a: r.verify_ticket("made-up", "any"), ErrorCode.ACC_001),
    ],
)
def test_tickets_need_a_real_caller_callee_and_verifier(registry, agents, call, code):
    with pytest.raises(AaestroError) as exc_info:
        call(registry, agents)

    assert exc_info.value.code == code


# --- 저장소 ----------------------------------------------------------------------


def test_tickets_and_deployed_graphs_survive_a_restart(tmp_path):
    path = tmp_path / "access.db"
    catalog = Catalog.under(REPO_ROOT)
    first = AccessRegistry(store=SqliteAccessStore(path=path), catalog=catalog)
    caller = first.issue_identity(RESEARCHER, "dep-1", graph=GRAPH)
    callee = first.issue_identity(PLANNER, "dep-1", graph=GRAPH)
    ticket, _ = first.issue_ticket(caller, PLANNER)

    store = SqliteAccessStore(path=path)
    second = AccessRegistry(
        store=store, catalog=catalog, baselines={ResourceKind.A2A: A2ABaseline(catalog, store)}
    )

    assert second.verify_ticket(callee, ticket).allowed
    assert ticket not in "\n".join(sqlite3.connect(path).iterdump()), "표 값을 저장했다"


def test_a_store_from_before_graphs_opens_and_keeps_its_identities(tmp_path):
    """#277 에 만든 파일에는 identities.graph 가 없다."""
    path = tmp_path / "access.db"
    with sqlite3.connect(path) as conn:
        conn.execute(
            "CREATE TABLE identities (credential_hash TEXT PRIMARY KEY, agent TEXT NOT NULL, "
            "deployment_id TEXT NOT NULL, issued_at REAL NOT NULL, revoked_at REAL)"
        )
        conn.execute(
            "INSERT INTO identities VALUES ('h', '01mahhb0e8wr7ksc8j61hcqqw0', 'dep-0', 1.0, NULL)"
        )

    store = SqliteAccessStore(path=path)

    found = store.identity("h")
    assert found is not None and (found.agent, found.graph) == (PLANNER, "")
    assert store.live_graphs(PLANNER) == frozenset()


# --- 리뷰 반영 (#291) ------------------------------------------------------------------


def id_workspace(tmp_path: Path) -> Catalog:
    """노드 id 가 에이전트 이름과 다른 그래프 두 개 — alpha→beta 는 `one` 에만 있다."""
    from tests.fixtures.access import agent, write
    from tests.unit.runtime.test_deployments import graph_doc

    for name in (ALPHA, BETA):
        write(tmp_path / "agents" / name / "manifest.yaml", agent(name))
    one = graph_doc(GRAPH_ONE, [BETA, ALPHA])  # n0=beta, n1=alpha
    one["spec"]["connections"] = [{"caller": "n1", "callee": "n0"}]
    write(tmp_path / "graphs" / f"{GRAPH_ONE}.yaml", one)
    write(tmp_path / "graphs" / f"{GRAPH_TWO}.yaml", graph_doc(GRAPH_TWO, [BETA, ALPHA]))
    return Catalog.under(tmp_path)


def id_registry(tmp_path: Path) -> AccessRegistry:
    catalog = id_workspace(tmp_path)
    store = InMemoryAccessStore()
    return AccessRegistry(
        store=store, catalog=catalog, baselines={ResourceKind.A2A: A2ABaseline(catalog, store)}
    )


def test_connections_between_node_ids_resolve_to_their_agents(tmp_path):
    """connections 는 노드 id 를 잇는다 — 이름으로 비교하면 id 를 쓰는 그래프가 전부 거부된다."""
    registry = id_registry(tmp_path)
    caller = registry.issue_identity(ALPHA, "dep-1", graph=GRAPH_ONE)
    callee = registry.issue_identity(BETA, "dep-1", graph=GRAPH_ONE)
    ticket, _ = registry.issue_ticket(caller, BETA)

    assert registry.verify_ticket(callee, ticket).allowed
    back, _ = registry.issue_ticket(callee, ALPHA)
    assert not registry.verify_ticket(caller, back).allowed, "역방향은 선언이 없다"


def test_a_ticket_is_judged_by_the_graph_its_own_identity_was_deployed_in(tmp_path):
    """같은 이름의 신원이 다른 그래프에도 살아 있어도 그 그래프의 연결을 빌리지 못한다."""
    registry = id_registry(tmp_path)
    registry.issue_identity(ALPHA, "dep-1", graph=GRAPH_ONE)  # 연결이 선언된 배포
    caller = registry.issue_identity(ALPHA, "dep-2", graph=GRAPH_TWO)  # 연결이 없는 배포
    callee = registry.issue_identity(BETA, "dep-2", graph=GRAPH_TWO)
    ticket, _ = registry.issue_ticket(caller, BETA)

    assert not registry.verify_ticket(callee, ticket).allowed


@pytest.mark.parametrize("store_kind", ["memory", "sqlite"])
def test_expired_and_excess_tickets_are_pruned(tmp_path, clock, store_kind):
    """갱신마다 새 표가 생긴다 — 지우지 않으면 저장소가 끝없이 자란다."""
    from aaestro.access.store import TICKETS_PER_EDGE

    catalog = Catalog.under(REPO_ROOT)
    store = (
        InMemoryAccessStore() if store_kind == "memory" else SqliteAccessStore(tmp_path / "a.db")
    )
    registry = AccessRegistry(
        store=store,
        catalog=catalog,
        clock=clock,
        baselines={ResourceKind.A2A: A2ABaseline(catalog, store)},
    )
    caller = registry.issue_identity(RESEARCHER, "dep-1", graph=GRAPH)
    callee = registry.issue_identity(PLANNER, "dep-1", graph=GRAPH)

    # 다른 간선의 표 — 간선별 상한이 아니라 만료 정리만이 이것을 지운다
    old, _ = registry.issue_ticket(caller, WRITER)
    clock.now += TICKET_TTL_S + 1
    fresh = [registry.issue_ticket(caller, PLANNER)[0] for _ in range(TICKETS_PER_EDGE + 3)]

    from aaestro.access.registry import credential_hash

    assert store.ticket(credential_hash(old)) is None, "만료된 표가 남았다"
    kept = [t for t in fresh if store.ticket(credential_hash(t)) is not None]
    assert kept == fresh[-TICKETS_PER_EDGE:], "간선마다 최신 몇 개만 남겨야 한다"
    assert registry.verify_ticket(callee, fresh[-1]).allowed


def test_any_deployed_agent_may_ask_a_designated_permission_agent(tmp_path):
    """권한 에이전트는 배선이 아니라 운영자 설정이 정한다 — 요청일 뿐 부여는 규칙과 상한이 한다."""
    catalog = Catalog.under(REPO_ROOT)
    store = InMemoryAccessStore()
    registry = AccessRegistry(
        store=store,
        catalog=catalog,
        stewards=frozenset({PERMISSION_AGENT}),
        baselines={
            ResourceKind.A2A: A2ABaseline(catalog, store, stewards=frozenset({PERMISSION_AGENT}))
        },
    )
    writer = registry.issue_identity(WRITER, "dep-1", graph=GRAPH)
    steward = registry.issue_identity(PERMISSION_AGENT, "dep-2", graph=PERMISSIONS)
    ticket, _ = registry.issue_ticket(writer, PERMISSION_AGENT)

    assert registry.verify_ticket(steward, ticket).allowed
    back, _ = registry.issue_ticket(steward, WRITER)
    assert not registry.verify_ticket(writer, back).allowed, (
        "권한 에이전트가 아무나 부르게 되지 않는다"
    )
    # 배포 검사가 아니라 baseline 이 막는다 — 같은 배포의 writer 로도 거절된다
    same_deployment = registry.issue_identity(WRITER, "dep-2", graph=GRAPH)
    back_same, _ = registry.issue_ticket(steward, WRITER)
    assert not registry.verify_ticket(same_deployment, back_same).allowed
    selfish, _ = registry.issue_ticket(steward, PERMISSION_AGENT)
    assert not registry.verify_ticket(steward, selfish).allowed, "자기 자신은 요청 대상이 아니다"


def test_a_steward_called_across_deployments_has_no_connection_budget(tmp_path):
    """권한 에이전트는 배포 너머로도 불리지만 호출자 그래프에 연결이 없다 — 예산 없음 (#933)."""
    registry, _, caller, _, _ = _split_graph_world(tmp_path)
    registry.stewards = frozenset({OTHER})
    registry.baselines = {
        ResourceKind.A2A: A2ABaseline(registry.catalog, registry.store, stewards=registry.stewards)
    }
    steward = registry.issue_identity(OTHER, "dep-2", graph=G2)
    ticket, _ = registry.issue_ticket(caller, OTHER)

    assert registry.verify_ticket(steward, ticket).allowed
    _, _, budget = registry.response_budget(steward, credential_hash(ticket))

    assert budget is None


def test_a_steward_call_with_a_revoked_caller_is_refused_at_delivery(tmp_path):
    """verify 뒤 호출자가 회수되면 권한 에이전트 예외도 ACC_001 이다 (#933)."""
    registry, _, caller, _, _ = _split_graph_world(tmp_path)
    registry.stewards = frozenset({OTHER})
    registry.baselines = {
        ResourceKind.A2A: A2ABaseline(registry.catalog, registry.store, stewards=registry.stewards)
    }
    steward = registry.issue_identity(OTHER, "dep-2", graph=G2)
    ticket, _ = registry.issue_ticket(caller, OTHER)
    assert registry.verify_ticket(steward, ticket).allowed
    held = registry.store.identity(credential_hash(caller))
    registry.store.put_identity(dataclasses.replace(held, revoked_at=1.0))

    with pytest.raises(AaestroError) as err:
        registry.response_budget(steward, credential_hash(ticket))

    assert err.value.code == ErrorCode.ACC_001


def test_the_tightest_response_budget_wins_among_parallel_connections(tmp_path):
    """같은 두 에이전트를 잇는 연결이 여럿이면 선언 순서가 아니라 가장 작은 예산이다 (#372)."""
    from tests.fixtures.access import agent, write
    from tests.unit.runtime.test_deployments import graph_doc

    for name in (ALPHA, BETA):
        write(tmp_path / "agents" / name / "manifest.yaml", agent(name))
    doc = graph_doc(GRAPH_ONE, [BETA, ALPHA, ALPHA])  # n0=beta, n1 · n2=alpha
    doc["spec"]["connections"] = [
        {"caller": "n1", "callee": "n0"},
        {"caller": "n2", "callee": "n0", "response_budget": {"tokens": 100}},
        {"caller": "n1", "callee": "n0", "response_budget": {"tokens": 30}},
    ]
    write(tmp_path / "graphs" / f"{GRAPH_ONE}.yaml", doc)
    catalog = Catalog.under(tmp_path)
    baseline = A2ABaseline(catalog, InMemoryAccessStore())

    found = baseline.connection(GRAPH_ONE, ALPHA, BETA)

    assert found is not None and found.response_budget is not None
    assert found.response_budget.tokens == 30
    assert baseline.connection(GRAPH_ONE, BETA, ALPHA) is None
    assert baseline.connection(KEY_8, ALPHA, BETA) is None


def _split_graph_world(tmp_path):
    """G1 은 planner → writer (예산 있음), G2 는 writer 가 있으나 연결이 없다 (#933)."""
    from aaestro.core.manifest import agent_name
    from tests.fixtures.access import agent, write
    from tests.unit.runtime.test_deployments import graph_doc

    for name in (PLANNER, WRITER, OTHER):
        write(tmp_path / "agents" / name / "manifest.yaml", agent(name))
    g1 = graph_doc(G1, [PLANNER, WRITER])
    g1["spec"]["connections"] = [
        {"caller": "n0", "callee": "n1", "response_budget": {"tokens": 30}}
    ]
    write(tmp_path / "graphs" / f"{G1}.yaml", g1)
    write(tmp_path / "graphs" / f"{G2}.yaml", graph_doc(G2, [WRITER, OTHER]))
    catalog = Catalog.under(tmp_path)
    store = InMemoryAccessStore()
    registry = AccessRegistry(
        store=store, catalog=catalog, baselines={ResourceKind.A2A: A2ABaseline(catalog, store)}
    )
    caller = registry.issue_identity(PLANNER, "dep-1", graph=G1)
    callee = registry.issue_identity(WRITER, "dep-2", graph=G2)
    return registry, catalog, caller, callee, agent_name


def test_a_ticket_across_deployments_is_refused_even_for_the_same_agent_name(tmp_path):
    """D1 planner 의 표를 D2 writer 가 쓰지 못한다 — 배포 간 직접 호출은 거절 (#933)."""
    registry, _, caller, callee, _ = _split_graph_world(tmp_path)
    ticket, _ = registry.issue_ticket(caller, WRITER)

    assert not registry.verify_ticket(callee, ticket).allowed
    assert not registry.caller_in_run(callee, ticket, "run-1").node
    with pytest.raises(AaestroError) as err:
        registry.response_budget(callee, credential_hash(ticket))
    assert err.value.code == ErrorCode.ACC_001


def test_a_ticket_within_one_deployment_is_verified_and_gets_its_budget(tmp_path):
    registry, _, caller, _, _ = _split_graph_world(tmp_path)
    same = registry.issue_identity(WRITER, "dep-1", graph=G1)
    ticket, _ = registry.issue_ticket(caller, WRITER)

    assert registry.verify_ticket(same, ticket).allowed
    _, _, budget = registry.response_budget(same, credential_hash(ticket))

    assert budget is not None and budget.tokens == 30


def test_a_ticket_to_a_steward_crosses_deployments(tmp_path):
    registry, _, caller, callee, _ = _split_graph_world(tmp_path)
    registry.stewards = frozenset({WRITER})
    ticket, _ = registry.issue_ticket(caller, WRITER)

    assert registry.verify_ticket(callee, ticket).allowed
