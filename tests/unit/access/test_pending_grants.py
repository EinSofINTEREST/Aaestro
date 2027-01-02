"""A permission agent's grant to a user agent waits for an operator (#1183).

사용자 에이전트에게 주는 넓히기는 운영자가 승인하기 전에는 판정에 반영되지 않는다. 승인은 그 시점의
상한 · TTL · 운영자 회수를 다시 보고, 거절 (lift) 과 승인 중 하나만 이긴다. 운영자 에이전트 대상은
그대로 곧바로 허용이다.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from aaestro.access.model import OPERATOR, Effect, Mode, Outcome, ResourceKind, Rule
from aaestro.access.registry import AccessRegistry
from aaestro.access.store import InMemoryAccessStore, SqliteAccessStore
from aaestro.catalog import Catalog
from aaestro.core.errors import AaestroError, ErrorCode
from tests.fixtures.access import (
    LONER,
    PEER,
    STEWARD,
    WORKER,
    access_workspace,
    agent,
    group,
    write,
)

SEARCH = "api.search.example.com"
TOOL = "corp-search/query"


class Clock:
    def __init__(self) -> None:
        self.now = 1_000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    root = access_workspace(tmp_path)
    write(root / "groups" / "research.yaml", research_group(mcp_tool=[TOOL]))
    return root


def research_group(**ceiling: object) -> dict:
    base = {
        "max_ttl_s": 600,
        "memory": [{"space": "group:research:knowledge", "mode": "ro"}],
        "egress": [SEARCH],
        "a2a": [LONER],
    }
    return group("research", {"access": {"ceiling": base | ceiling}})


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def registry(workspace: Path, clock: Clock) -> AccessRegistry:
    return AccessRegistry(
        store=InMemoryAccessStore(),
        catalog=Catalog.under(workspace),
        stewards=frozenset({STEWARD}),
        clock=clock,
        user_owned=lambda name: name == WORKER,
    )


@pytest.fixture
def steward(registry: AccessRegistry) -> str:
    return registry.issue_identity(STEWARD, "dep-1")


def grant(registry: AccessRegistry, steward: str, agent: str = WORKER, **over: object) -> Rule:
    asked: dict = {"kind": ResourceKind.EGRESS, "target": SEARCH, "ttl_s": 300.0} | over
    return registry.grant(
        steward,
        agent,
        asked.pop("kind"),
        asked.pop("target"),
        reason="needs it",
        requested_by=agent,
        **asked,
    )


def refused(call) -> AaestroError:
    with pytest.raises(AaestroError) as exc_info:
        call()
    return exc_info.value


@pytest.mark.parametrize(
    ("kind", "target"),
    [(ResourceKind.EGRESS, SEARCH), (ResourceKind.MCP_TOOL, TOOL), (ResourceKind.A2A, LONER)],
)
def test_a_grant_to_a_user_agent_waits_and_is_not_allowed(registry, steward, kind, target):
    rule = grant(registry, steward, kind=kind, target=target)

    assert rule.effect is Effect.PENDING
    assert (rule.decided_by, rule.requested_by, rule.reason) == (STEWARD, WORKER, "needs it")
    decision = registry.decide(WORKER, kind, target)
    assert decision.outcome is Outcome.DENY
    assert decision.valid_until is None, "대기 기록의 만료가 판정 캐시를 앞당겼다"


def test_a_grant_to_an_operator_agent_is_allowed_at_once(registry, steward):
    rule = grant(registry, steward, agent=PEER)

    assert rule.effect is Effect.ALLOW
    assert registry.decide(PEER, ResourceKind.EGRESS, SEARCH).allowed


def test_beyond_the_ceiling_is_refused_without_a_pending_record(registry, steward):
    err = refused(lambda: grant(registry, steward, target="evil.example.com"))

    assert err.code == ErrorCode.ACC_003
    assert registry.rules(WORKER) == []


def test_a_repeated_request_returns_the_same_pending_record(registry, steward, clock):
    first = grant(registry, steward)
    clock.now += 10

    assert grant(registry, steward).rule_id == first.rule_id
    assert len(registry.rules(WORKER)) == 1


def test_approval_allows_the_next_decision_until_approval_plus_the_requested_ttl(
    registry, steward, clock
):
    pending = grant(registry, steward, ttl_s=300.0)
    before = registry.version()
    clock.now += 50

    allowed = registry.approve(pending.rule_id)

    assert registry.version() > before
    assert allowed.effect is Effect.ALLOW and allowed.decided_by == OPERATOR
    assert (allowed.requested_by, allowed.reason) == (WORKER, "needs it")
    assert allowed.expires_at == clock.now + 300.0
    decision = registry.decide(WORKER, ResourceKind.EGRESS, SEARCH)
    assert decision.allowed and decision.decided_by == OPERATOR
    assert registry.store.rule(pending.rule_id).lifted_at == clock.now


def test_creating_and_rejecting_a_pending_record_bump_the_version(registry, steward):
    before = registry.version()
    pending = grant(registry, steward)
    created = registry.version()
    registry.lift(pending.rule_id)

    assert before < created < registry.version()


def test_approval_rechecks_the_ceiling(registry, steward, workspace):
    pending = grant(registry, steward)
    write(workspace / "groups" / "research.yaml", research_group(egress=[]))

    err = refused(lambda: registry.approve(pending.rule_id))

    assert err.code == ErrorCode.ACC_003
    assert not registry.decide(WORKER, ResourceKind.EGRESS, SEARCH).allowed
    assert registry.store.rule(pending.rule_id).lifted_at is None


def test_approval_rechecks_the_ceiling_ttl(registry, steward, workspace):
    pending = grant(registry, steward, ttl_s=300.0)
    write(workspace / "groups" / "research.yaml", research_group(max_ttl_s=100))

    assert refused(lambda: registry.approve(pending.rule_id)).code == ErrorCode.ACC_003


def test_approval_refuses_a_group_space_after_the_agent_left_the_group(
    registry, steward, workspace
):
    """대기하는 동안 그룹을 떠나면 부를 참조가 없어진다 — 상한이 global 에 있어도 (#1324)."""
    space = "group:research:knowledge"
    ceiling = {"max_ttl_s": 600, "memory": [{"space": space, "mode": "ro"}]}
    write(workspace / "groups" / "global.yaml", group("global", {"access": {"ceiling": ceiling}}))
    pending = grant(registry, steward, kind=ResourceKind.MEMORY, target=space, mode=Mode.RO)
    write(workspace / "agents" / WORKER / "manifest.yaml", agent(WORKER))

    assert refused(lambda: registry.approve(pending.rule_id)).code == ErrorCode.ACC_003
    assert not any(r.effect is Effect.ALLOW for r in registry.rules(WORKER))


def test_approval_respects_an_operator_revocation_made_meanwhile(registry, steward):
    pending = grant(registry, steward)
    registry.revoke(WORKER, ResourceKind.EGRESS, SEARCH, reason="incident")

    assert refused(lambda: registry.approve(pending.rule_id)).code == ErrorCode.ACC_003
    assert not any(r.effect is Effect.ALLOW for r in registry.rules(WORKER))


def test_an_expired_pending_record_cannot_be_approved(registry, steward, clock):
    pending = grant(registry, steward)
    clock.now += registry.ask_timeout_s

    assert refused(lambda: registry.approve(pending.rule_id)).code == ErrorCode.ACC_004
    assert not registry.decide(WORKER, ResourceKind.EGRESS, SEARCH).allowed


def test_an_expired_pending_record_is_not_reused(registry, steward, clock):
    first = grant(registry, steward)
    clock.now += registry.ask_timeout_s

    assert grant(registry, steward).rule_id != first.rule_id


def test_a_rejected_record_cannot_be_approved(registry, steward):
    pending = grant(registry, steward)
    registry.lift(pending.rule_id)

    assert refused(lambda: registry.approve(pending.rule_id)).code == ErrorCode.ACC_004
    assert not registry.decide(WORKER, ResourceKind.EGRESS, SEARCH).allowed


def test_rejecting_an_approved_record_is_refused_and_the_allow_stays(registry, steward):
    """거절한 운영자가 허용이 살아 있는 줄 모르면 안 된다 — 닫힌 대기의 거절은 ACC_004 다."""
    pending = grant(registry, steward)
    registry.approve(pending.rule_id)

    assert refused(lambda: registry.lift(pending.rule_id)).code == ErrorCode.ACC_004
    assert registry.decide(WORKER, ResourceKind.EGRESS, SEARCH).allowed


def test_rejecting_a_pending_record_twice_is_refused(registry, steward):
    pending = grant(registry, steward)
    registry.lift(pending.rule_id)

    assert refused(lambda: registry.lift(pending.rule_id)).code == ErrorCode.ACC_004


def test_a_rejection_that_loses_the_race_to_an_approval_is_refused(registry, steward, clock):
    pending = grant(registry, steward)
    store = registry.store
    real = store.lift_rule

    def approved_first(rule_id, at, then=None):
        # 거절이 읽은 뒤 · 닫기 전에 승인이 먼저 닫았다
        real(rule_id, at)
        return real(rule_id, at, then)

    store.lift_rule = approved_first

    assert refused(lambda: registry.lift(pending.rule_id)).code == ErrorCode.ACC_004


def test_lifting_a_closed_revocation_stays_idempotent(registry):
    revoked = registry.revoke(WORKER, ResourceKind.EGRESS, SEARCH, reason="r")
    registry.lift(revoked.rule_id)

    assert registry.lift(revoked.rule_id).lifted_at is not None


def test_only_pending_records_can_be_approved(registry, steward):
    allowed = grant(registry, steward, agent=PEER)

    assert refused(lambda: registry.approve(allowed.rule_id)).code == ErrorCode.ACC_004
    assert refused(lambda: registry.approve("rule-unknown")).code == ErrorCode.NF_001


def test_decide_ignores_a_pending_record_even_with_a_declaration_missing(registry, clock):
    """판정은 PENDING 을 허용으로 읽지 않는다 — 기록을 직접 넣어도."""
    registry.store.put_rule(
        Rule(
            rule_id="rule-p",
            agent=WORKER,
            kind=ResourceKind.MEMORY,
            target="group:research:knowledge",
            mode=Mode.RO,
            effect=Effect.PENDING,
            decided_by=STEWARD,
            reason="r",
            created_at=clock.now,
            expires_at=clock.now + 60,
        )
    )

    decision = registry.decide(WORKER, ResourceKind.MEMORY, "group:research:knowledge", Mode.RO)

    assert decision.outcome is Outcome.DENY and decision.valid_until is None


@pytest.mark.parametrize("backend", ["memory", "sqlite"])
def test_closing_a_rule_is_won_by_one_side(tmp_path, backend):
    """승인과 거절이 겹치면 먼저 닫은 쪽만 — 진 쪽은 아무것도 쓰지 않는다."""
    store = InMemoryAccessStore() if backend == "memory" else SqliteAccessStore(tmp_path / "a.db")
    pending = Rule(
        rule_id="rule-p",
        agent=WORKER,
        kind=ResourceKind.EGRESS,
        target=SEARCH,
        effect=Effect.PENDING,
        decided_by=STEWARD,
        reason="r",
        created_at=1.0,
        expires_at=100.0,
    )
    store.put_rule(pending)
    allowed = Rule(
        rule_id="rule-a",
        agent=WORKER,
        kind=ResourceKind.EGRESS,
        target=SEARCH,
        effect=Effect.ALLOW,
        decided_by=OPERATOR,
        reason="r",
        created_at=2.0,
        expires_at=200.0,
    )

    rejected = store.lift_rule("rule-p", 2.0)
    version = store.version()
    approved = store.lift_rule("rule-p", 3.0, then=allowed)

    assert rejected is not None and rejected.lifted_at == 2.0
    assert approved is None
    assert store.rule("rule-a") is None, "진 승인이 부여를 남겼다"
    assert store.version() == version
    assert store.lift_rule("rule-unknown", 3.0) is None


def test_an_approval_refused_by_the_recheck_is_not_counted_as_a_steward_refusal(
    registry, steward, workspace
):
    from structlog.testing import capture_logs

    from aaestro.observability.metrics import Metrics

    registry.metrics = Metrics()
    pending = grant(registry, steward)
    write(workspace / "groups" / "research.yaml", research_group(egress=[]))

    with capture_logs() as logs:
        assert refused(lambda: registry.approve(pending.rule_id)).code == ErrorCode.ACC_003

    refusal = next(e for e in logs if e["event"] == "access grant refused")
    assert refusal["decided_by"] == OPERATOR and refusal["error_code"] == "ACC_003"
    for decided_by in (STEWARD, OPERATOR):
        assert (
            registry.metrics.registry.get_sample_value(
                "aaestro_access_grants_total",
                {"resource": "egress", "op": "refuse", "decided_by": decided_by},
            )
            is None
        )


def test_two_registries_on_one_db_keep_one_pending_record(workspace, clock, tmp_path):
    """같은 저장소를 쓰는 레지스트리 둘이 동시에 받아도 대기는 하나다."""
    import threading

    path = tmp_path / "access.db"
    barrier = threading.Barrier(2, timeout=5)

    def registry_on(db: Path) -> AccessRegistry:
        store = SqliteAccessStore(db)
        real = store.rules
        seen = threading.local()

        def rules(agent):
            found = real(agent)
            if not getattr(seen, "waited", False):
                seen.waited = True
                barrier.wait()  # 둘 다 읽은 뒤에 쓴다
            return found

        store.rules = rules
        return AccessRegistry(
            store=store,
            catalog=Catalog.under(workspace),
            stewards=frozenset({STEWARD}),
            clock=clock,
            user_owned=lambda name: name == WORKER,
        )

    first, second = registry_on(path), registry_on(path)
    credential = first.issue_identity(STEWARD, "dep-1")
    made: list[Rule] = []
    threads = [
        threading.Thread(target=lambda r=r: made.append(grant(r, credential)))
        for r in (first, second)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert len(made) == 2
    assert made[0].rule_id == made[1].rule_id
    rows = [r for r in SqliteAccessStore(path).rules(WORKER) if r.effect is Effect.PENDING]
    assert len(rows) == 1


def test_sqlite_lift_rule_with_then_is_visible_and_bumps_once(tmp_path):
    path = tmp_path / "a.db"
    store = SqliteAccessStore(path)
    pending = Rule(
        rule_id="rule-p",
        agent=WORKER,
        kind=ResourceKind.EGRESS,
        target=SEARCH,
        effect=Effect.PENDING,
        decided_by=STEWARD,
        reason="r",
        created_at=1.0,
        expires_at=100.0,
    )
    store.put_rule(pending)
    allowed = Rule(
        rule_id="rule-a",
        agent=WORKER,
        kind=ResourceKind.EGRESS,
        target=SEARCH,
        effect=Effect.ALLOW,
        decided_by=OPERATOR,
        reason="r",
        created_at=2.0,
        expires_at=200.0,
    )
    before = store.version()

    lifted = store.lift_rule("rule-p", 2.0, then=allowed)

    other = SqliteAccessStore(path)
    assert lifted is not None and lifted.lifted_at == 2.0
    assert other.rule("rule-a") == allowed
    assert other.rule("rule-p").lifted_at == 2.0
    assert other.version() == before + 1


def _pending_rule() -> Rule:
    return Rule(
        rule_id="rule-p",
        agent=WORKER,
        kind=ResourceKind.EGRESS,
        target=SEARCH,
        effect=Effect.PENDING,
        decided_by=STEWARD,
        reason="r",
        created_at=1.0,
        expires_at=100.0,
    )


def _allow_rule() -> Rule:
    return Rule(
        rule_id="rule-a",
        agent=WORKER,
        kind=ResourceKind.EGRESS,
        target=SEARCH,
        effect=Effect.ALLOW,
        decided_by=OPERATOR,
        reason="r",
        created_at=2.0,
        expires_at=200.0,
    )


@pytest.mark.parametrize("backend", ["memory", "sqlite"])
@pytest.mark.parametrize(("read_at", "closed"), [(99.0, True), (100.0, False), (150.0, False)])
def test_lift_rule_reads_the_clock_in_the_write_and_honours_the_deadline(
    tmp_path, backend, read_at, closed
):
    """마감은 쓰기 안에서 읽은 시각으로 본다 — 판정 뒤 잠금 대기로 마감을 넘기면 닫지 않는다."""
    store = InMemoryAccessStore() if backend == "memory" else SqliteAccessStore(tmp_path / "a.db")
    store.put_pending_rule(_pending_rule(), clock=lambda: 1.0, max_age_s=1.0)
    before = store.version()

    lifted = store.lift_rule(
        "rule-p", 2.0, then=_allow_rule(), open_until=100.0, clock=lambda: read_at
    )

    assert (lifted is not None) is closed
    assert (store.rule("rule-a") is not None) is closed
    assert (store.rule("rule-p").lifted_at is not None) is closed
    assert store.version() == before + (1 if closed else 0)


def test_sqlite_lift_rule_reads_the_clock_while_holding_the_write_lock(tmp_path):
    import sqlite3

    path = tmp_path / "a.db"
    store = SqliteAccessStore(path)
    store.put_pending_rule(_pending_rule(), clock=lambda: 1.0, max_age_s=1.0)
    locked: list[bool] = []

    def clock() -> float:
        other = sqlite3.connect(path, timeout=0)
        try:
            other.execute("BEGIN IMMEDIATE")
            other.rollback()
            locked.append(False)
        except sqlite3.OperationalError:
            locked.append(True)
        finally:
            other.close()
        return 50.0

    assert store.lift_rule("rule-p", 2.0, open_until=100.0, clock=clock) is not None
    assert locked == [True]


@pytest.mark.parametrize("backend", ["memory", "sqlite"])
def test_an_approval_whose_write_lands_after_the_deadline_is_refused(
    workspace, clock, tmp_path, backend
):
    store = InMemoryAccessStore() if backend == "memory" else SqliteAccessStore(tmp_path / "a.db")
    registry = AccessRegistry(
        store=store,
        catalog=Catalog.under(workspace),
        stewards=frozenset({STEWARD}),
        clock=clock,
        user_owned=lambda name: name == WORKER,
    )
    pending = grant(registry, registry.issue_identity(STEWARD, "dep-1"), ttl_s=300.0)
    clock.now += registry.ask_timeout_s - 1  # 마감 1초 전에 판정한다
    real = store.lift_rule

    def after_a_lock_wait(*args, **kwargs):
        clock.now += 10  # 잠금을 기다리는 사이 마감이 지났다
        return real(*args, **kwargs)

    store.lift_rule = after_a_lock_wait

    assert refused(lambda: registry.approve(pending.rule_id)).code == ErrorCode.ACC_004
    assert not registry.decide(WORKER, ResourceKind.EGRESS, SEARCH).allowed
    assert store.rule(pending.rule_id).lifted_at is None


def test_pending_grants_leave_out_expired_and_closed_records(registry, steward, clock):
    closed = grant(registry, steward)
    kept = grant(registry, steward, kind=ResourceKind.MCP_TOOL, target=TOOL)
    registry.lift(closed.rule_id)

    assert [r.rule_id for r, _ in registry.pending_grants()] == [kept.rule_id]

    clock.now += registry.ask_timeout_s + 1
    assert registry.pending_grants() == []


def test_pending_grants_judge_liveness_after_the_read(registry, steward, clock, monkeypatch):
    """읽기가 마감을 넘겨 기다리면 그 사이 만료된 대기를 내지 않는다 — 시계는 읽은 뒤에 잰다."""
    grant(registry, steward)
    assert len(registry.pending_grants()) == 1  # 시계가 멈춰 있으면 살아 있는 대기다
    read = registry.store.pending_rules

    def slow_read():  # 읽는 동안 마감이 지난다
        rules = read()
        clock.now += registry.ask_timeout_s + 1
        return rules

    monkeypatch.setattr(registry.store, "pending_rules", slow_read)

    assert registry.pending_grants() == []


def test_sqlite_pending_rules_are_open_pending_ones_oldest_first(tmp_path):
    store = SqliteAccessStore(tmp_path / "a.db")
    later = _pending_rule().__class__(
        **{**_pending_rule().__dict__, "rule_id": "rule-q", "created_at": 5.0}
    )
    for rule in (later, _pending_rule(), _allow_rule()):
        store.put_rule(rule)
    store.put_rule(
        _pending_rule().__class__(
            **{**_pending_rule().__dict__, "rule_id": "rule-z", "created_at": 3.0}
        )
    )
    store.lift_rule("rule-z", 4.0)

    assert [r.rule_id for r in store.pending_rules()] == ["rule-p", "rule-q"]


@pytest.mark.parametrize("backend", ["memory", "sqlite"])
def test_a_pending_record_that_ages_out_during_the_lock_wait_is_not_reused(
    workspace, clock, tmp_path, backend
):
    """#1209 — 대기 재사용의 마감은 쓰기 잠금 뒤에 읽은 시각으로 본다."""
    store = InMemoryAccessStore() if backend == "memory" else SqliteAccessStore(tmp_path / "a.db")
    registry = AccessRegistry(
        store=store,
        catalog=Catalog.under(workspace),
        stewards=frozenset({STEWARD}),
        clock=clock,
        user_owned=lambda name: name == WORKER,
    )
    steward = registry.issue_identity(STEWARD, "dep-1")
    first = grant(registry, steward)
    clock.now += registry.ask_timeout_s - 1  # 마감 1초 전에 다시 요청한다
    real = store.put_pending_rule

    def after_a_lock_wait(*args, **kwargs):
        clock.now += 10  # 잠금을 기다리는 사이 앞선 대기의 마감이 지났다
        return real(*args, **kwargs)

    store.put_pending_rule = after_a_lock_wait

    assert grant(registry, steward).rule_id != first.rule_id
    assert len(registry.rules(WORKER)) == 2


def test_sqlite_put_pending_rule_reads_the_clock_while_holding_the_write_lock(tmp_path):
    import sqlite3

    path = tmp_path / "a.db"
    store = SqliteAccessStore(path)
    locked: list[bool] = []

    def clock() -> float:
        other = sqlite3.connect(path, timeout=0)
        try:
            other.execute("BEGIN IMMEDIATE")
            other.rollback()
            locked.append(False)
        except sqlite3.OperationalError:
            locked.append(True)
        finally:
            other.close()
        return 50.0

    assert store.put_pending_rule(_pending_rule(), clock=clock, max_age_s=60.0).rule_id == "rule-p"
    assert locked == [True]
