"""The callee asks whether an A2A caller is a node of the delegated task's run (#765).

위임 태스크의 run id 는 호출자가 고른 값이다 — 피호출자는 표의 주인이 그 run 의 노드일 때만 그
run 을 기억 접근에 싣는다. 확인하는 계약:

- 표의 주인이 노드인 run 만 ``node=True``
- 노드가 아닌 run · 모르는 run · ``direct-`` run · 다른 그래프의 신원 · 남의 표 · 만료된 표 ·
  회수된 호출자 신원은 거절이 아니라 ``node=False`` (캐시할 수 있게)
- 모르는 피호출자 자격은 ``ACC_001``
"""

from __future__ import annotations

import dataclasses
from pathlib import Path

import pytest

from aaestro.access.baselines import MemoryBaseline
from aaestro.access.model import ResourceKind
from aaestro.access.registry import TICKET_TTL_S, AccessRegistry, credential_hash
from aaestro.access.store import InMemoryAccessStore
from aaestro.catalog import Catalog
from aaestro.core.errors import AaestroError, ErrorCode
from aaestro.orchestrator.runstore import InMemoryRunStore, RunRecord
from tests.fixtures.access import access_workspace

GRAPH = "g"
RUN = "run-1"


class Clock:
    def __init__(self) -> None:
        self.now = 1_000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def runs() -> InMemoryRunStore:
    store = InMemoryRunStore()
    for run_id in (RUN, "direct-1"):
        store.upsert(
            RunRecord(
                run_id=run_id,
                graph=GRAPH,
                mode="mission",
                status="running",
                memory_spaces={"scratch": "memorysets/run-scratch@0.1.0"},
                agents=("worker", "peer"),
            )
        )
    return store


@pytest.fixture
def registry(tmp_path: Path, clock: Clock, runs: InMemoryRunStore) -> AccessRegistry:
    catalog = Catalog.under(access_workspace(tmp_path))
    return AccessRegistry(
        store=InMemoryAccessStore(),
        catalog=catalog,
        baselines={ResourceKind.MEMORY: MemoryBaseline(catalog, runs=runs)},
        clock=clock,
        runs=runs,
    )


@pytest.fixture
def agents(registry: AccessRegistry) -> dict[str, str]:
    return {
        name: registry.issue_identity(name, "dep-1", graph=GRAPH)
        for name in ("worker", "peer", "loner")
    }


def ask(registry, agents, *, caller="worker", callee="peer", run_id=RUN, ticket=None):
    if ticket is None:
        ticket, _ = registry.issue_ticket(agents[caller], callee)
    return registry.caller_in_run(agents[callee], ticket, run_id)


def test_a_caller_that_is_a_node_of_the_run_is_in_it(registry, agents):
    view = ask(registry, agents)

    assert (view.agent, view.node) == ("worker", True)
    assert view.spaces == {}


def test_the_answer_carries_the_ticket_expiry(registry, agents):
    """답은 표에 기댄다 — 강제 지점의 캐시가 표보다 오래 살지 못하게 표의 만료를 싣는다."""
    ticket, expires_at = registry.issue_ticket(agents["worker"], "peer")

    view = registry.caller_in_run(agents["peer"], ticket, RUN)

    assert view.node
    assert view.valid_until == expires_at


def test_a_caller_that_is_not_a_node_is_not_in_the_run(registry, agents):
    assert not ask(registry, agents, caller="loner").node


@pytest.mark.parametrize("run_id", ["never-ran", "direct-1"])
def test_an_unknown_or_direct_run_is_not_joined(registry, agents, run_id):
    assert not ask(registry, agents, run_id=run_id).node


def test_a_caller_deployed_for_another_graph_is_not_in_the_run(registry, agents):
    """실제 발급에서는 나오지 않는 인위적 조합 — 그래프 검사만 떼어 본다."""
    other = registry.issue_identity("worker", "dep-1", graph="elsewhere")
    ticket, _ = registry.issue_ticket(other, "peer")

    assert not registry.caller_in_run(agents["peer"], ticket, RUN).node


def test_a_ticket_for_another_callee_is_not_accepted(registry, agents):
    """표를 받은 쪽이 그것을 들고 다른 피호출자로서 묻지 못한다."""
    ticket, _ = registry.issue_ticket(agents["worker"], "loner")

    view = registry.caller_in_run(agents["peer"], ticket, RUN)

    assert (view.agent, view.node) == ("", False)


def test_an_expired_ticket_is_not_accepted(registry, agents, clock):
    ticket, _ = registry.issue_ticket(agents["worker"], "peer")
    clock.now += TICKET_TTL_S

    assert not ask(registry, agents, ticket=ticket).node


def test_a_revoked_caller_identity_is_not_accepted(registry, agents):
    ticket, _ = registry.issue_ticket(agents["worker"], "peer")
    # 같은 배포의 피호출자는 살려 두려고 배포가 아니라 호출자 신원 하나만 회수한다
    caller = registry.store.identity(credential_hash(agents["worker"]))
    registry.store.put_identity(dataclasses.replace(caller, revoked_at=1.0))

    assert not ask(registry, agents, ticket=ticket).node


def test_a_forged_ticket_is_not_accepted(registry, agents):
    assert not ask(registry, agents, ticket="forged").node


def test_an_unknown_callee_credential_is_refused(registry, agents):
    ticket, _ = registry.issue_ticket(agents["worker"], "peer")

    with pytest.raises(AaestroError) as caught:
        registry.caller_in_run("not-a-credential", ticket, RUN)

    assert caught.value.code == ErrorCode.ACC_001
