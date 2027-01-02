"""Unit tests for memory space ACL and alias resolution.

접근 권한은 **선언 위치**가 정한다 — 그룹 소속이 곧 경계이고, 별칭은
가까운 스코프가 이긴다.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from aaestro.core.errors import AaestroError, ErrorCategory
from aaestro.core.manifest import MemoryMode
from aaestro.memory.entry import DraftSource, MemoryDraft
from aaestro.memory.service import (
    AccessToken,
    MemoryService,
    MemorySpace,
    build_token,
    parse_space_ref,
)
from aaestro.memory.store import SqliteMemoryStore
from aaestro.modules.memoryset import MemoryKind, MemoryScope


@pytest.fixture
def service():
    store = SqliteMemoryStore()
    try:
        yield MemoryService(store=store)
    finally:
        store.close()


def entry(**overrides) -> MemoryDraft:
    base = {
        "kind": MemoryKind.FACT,
        "content": "사실 하나",
        "source": DraftSource(task_id="task-1"),
    }
    base.update(overrides)
    return MemoryDraft(**base)


def token(**overrides) -> AccessToken:
    base = {
        "agent": "researcher",
        "group": "research",
        "local": [("longterm", "researcher")],
    }
    base.update(overrides)
    return build_token(**base)


# --- 미선언 space --------------------------------------------------------------


def test_undeclared_space_is_denied(service):
    """선언되지 않은 space 는 존재조차 알려주지 않는다."""
    with pytest.raises(AaestroError) as exc_info:
        service.append(token(), "local::secret", entry())

    assert exc_info.value.code == "MEM_001"
    assert exc_info.value.category is ErrorCategory.MEMORY


def test_undeclared_space_read_is_denied(service):
    with pytest.raises(AaestroError) as exc_info:
        service.read(token(), "local::secret")

    assert exc_info.value.code == "MEM_001"


# --- group scope --------------------------------------------------------------


def test_member_can_write_a_group_space(service):
    member = token(group_spaces=[("knowledge", MemoryMode.RW)])

    stored = service.append(member, "group::knowledge", entry())

    assert stored.space == "group:research:knowledge"


def test_non_member_cannot_see_a_group_space(service):
    """그룹 소속이 곧 접근 경계다 — 비멤버는 읽기도 불가하다."""
    outsider = build_token(agent="writer", group=None, local=[("longterm", "writer")])

    with pytest.raises(AaestroError) as exc_info:
        service.read(outsider, "group::knowledge")

    assert exc_info.value.code == "MEM_001"


def test_read_only_group_space_rejects_append(service):
    member = token(group_spaces=[("knowledge", MemoryMode.RO)])

    with pytest.raises(AaestroError) as exc_info:
        service.append(member, "group::knowledge", entry())

    assert exc_info.value.code == "MEM_001"


def test_read_only_group_space_still_reads(service):
    member = token(group_spaces=[("knowledge", MemoryMode.RO)])

    assert service.read(member, "group::knowledge") == ()


# --- global scope --------------------------------------------------------------


def test_global_space_is_read_only_by_default(service):
    """전역은 기본 read-only — 아무나 쓰면 전사 지식이 오염된다."""
    reader = token(global_spaces=[("org", ())])

    with pytest.raises(AaestroError) as exc_info:
        service.append(reader, "global::org", entry())

    assert exc_info.value.code == "MEM_001"


def test_declared_writer_can_write_global(service):
    librarian = build_token(agent="librarian", group=None, global_spaces=[("org", ("librarian",))])

    stored = service.append(librarian, "global::org", entry())

    assert stored.space == "global:global:org"


def test_agent_outside_writers_cannot_write_global(service):
    other = token(global_spaces=[("org", ("librarian",))])

    with pytest.raises(AaestroError) as exc_info:
        service.append(other, "global::org", entry())

    assert exc_info.value.code == "MEM_001"


def test_everyone_may_read_global(service):
    reader = token(global_spaces=[("org", ("librarian",))])

    assert service.read(reader, "global::org") == ()


# --- 참조 (09 Space References) ---------------------------------------------------


@pytest.mark.parametrize(
    ("ref", "space_id"),
    [
        ("local::notes", "local:researcher:notes"),
        ("run::notes", "run:run-1:notes"),
        ("group::notes", "group:research:notes"),
        ("global::notes", "global:global:notes"),
    ],
)
def test_a_shared_alias_never_shadows_another_scope(service, ref, space_id):
    """같은 별칭을 네 스코프가 쓰더라도 참조가 부른 스코프에만 닿는다."""
    shared = build_token(
        agent="researcher",
        group="research",
        local=[("notes", "researcher")],
        group_spaces=[("notes", MemoryMode.RW)],
        global_spaces=[("notes", ("researcher",))],
        run_spaces=[("notes", "run-1")],
    )

    assert service.append(shared, ref, entry()).space == space_id


@pytest.mark.parametrize("scope", ["local", "run", "group"])
def test_a_reference_does_not_fall_through_to_another_scope(service, scope):
    only_global = build_token(
        agent="researcher", group="research", global_spaces=[("notes", ("researcher",))]
    )

    with pytest.raises(AaestroError) as exc_info:
        service.append(only_global, f"{scope}::notes", entry())

    assert exc_info.value.code == "MEM_001"


@pytest.mark.parametrize(
    ("ref", "scope", "alias"),
    [
        ("local::longterm", "local", "longterm"),
        ("group::knowledge", "group", "knowledge"),
        ("global::org", "global", "org"),
        ("run::scratch", "run", "scratch"),
        ("run:run-1:scratch", "run", "scratch"),
        ("run:run-1:resumed:scratch", "run", "scratch"),
    ],
)
def test_parse_space_ref_accepts_the_scoped_form(ref, scope, alias):
    assert parse_space_ref(ref) == (scope, alias)


MALFORMED_REFS = {
    "bare-alias": "zzscratch",
    "two-parts": "run:zzscratch",
    "unknown-scope": "team::zzscratch",
    "upper-scope": "Local::zzscratch",
    "no-scope": "::zzscratch",
    "empty-alias": "local::",
    "local-owner": "local:zzother:longterm",
    "own-local-owner": "local:researcher:longterm",
    "group-owner": "group:zzother:knowledge",
    "global-owner": "global:global:zzorg",
    "old-inherited": "origin.zzscratch",
    "glob": "local::zz*",
    "space": "local::zz scratch",
    "newline": "local::zzscratch\n",
    "surrogate": "local::zz\ud800",
    "too-long": "local::zz" + "a" * 512,
    "empty": "",
}


@pytest.mark.parametrize("ref", MALFORMED_REFS.values(), ids=MALFORMED_REFS.keys())
@pytest.mark.parametrize("op", ["append", "read", "latest", "search"])
def test_a_malformed_reference_is_val_002_without_the_value(service, op, ref):
    """맨 별칭도 형식 위반이다 — 어느 창구든 추측하지 않고, 받은 값은 에러 · 감사 줄에 없다."""
    call = {
        "append": lambda: service.append(token(), ref, entry()),
        "read": lambda: service.read(token(), ref),
        "latest": lambda: service.latest(token(), ref, "any"),
        "search": lambda: service.searchable(token(), [ref]),
    }[op]

    with pytest.raises(AaestroError) as exc_info:
        call()

    assert exc_info.value.code == "VAL_002"
    assert "zz" not in f"{exc_info.value}{exc_info.value.details}"
    record = service.audit_log[-1]
    assert (record["op"], record["status"], record["memory_space"]) == (op, "failed", "undeclared")


def test_an_inherited_space_is_called_by_its_source_run():
    """fork 가 이어받은 space 만 소유자 (원본 run) 를 적는다 — 자기 run 은 비운다."""
    forked = build_token(
        agent="researcher",
        group=None,
        run_spaces=[("scratch", "fork-1")],
        inherited_spaces=[("run-1", "scratch")],
    )

    own, inherited = forked.resolve("run::scratch"), forked.resolve("run:run-1:scratch")
    assert own is not None and own.space_id == "run:fork-1:scratch"
    assert inherited is not None and inherited.space_id == "run:run-1:scratch"
    assert own.may_write("researcher") and not inherited.may_write("researcher")
    assert forked.resolve("run:fork-1:scratch") is None, "자기 run 은 한 가지로만 부른다"


def test_resolve_returns_none_for_unknown_reference():
    assert token().resolve("local::absent") is None


# --- run scope / direct 태스크 -------------------------------------------------


def test_graph_task_reaches_the_run_space(service):
    graph_task = token(run_spaces=[("scratch", "run-1")])

    stored = service.append(graph_task, "run::scratch", entry())

    assert stored.space == "run:run-1:scratch"


def test_direct_task_has_no_run_space(service):
    """direct 태스크는 어떤 graph run 의 state 도 기억도 건드리지 않는다."""
    direct = token()  # run_spaces 미부여

    with pytest.raises(AaestroError) as exc_info:
        service.append(direct, "run::scratch", entry())

    assert exc_info.value.code == "MEM_001"


def test_group_move_revokes_the_previous_group_space(service):
    """그룹을 옮기면 이전 그룹 space 접근을 즉시 잃는다 — 토큰 재발급."""
    moved = build_token(
        agent="researcher",
        group="ops",
        local=[("longterm", "researcher")],
        group_spaces=[("ops-notes", MemoryMode.RW)],
    )

    with pytest.raises(AaestroError):
        service.read(moved, "group::knowledge")


def test_agent_without_a_group_gets_no_group_spaces():
    """group=None 이면 group 선언을 넘겨도 반영되지 않는다."""
    solo = build_token(agent="writer", group=None, group_spaces=[("knowledge", MemoryMode.RW)])

    assert solo.resolve("group::knowledge") is None


# --- 감사 로그 -----------------------------------------------------------------


def test_successful_access_is_audited(service):
    service.append(token(), "local::longterm", entry())

    record = service.audit_log[-1]
    assert record["agent"] == "researcher"
    assert record["group"] == "research"
    assert record["op"] == "append"
    assert record["status"] == "ok"


def test_denied_access_is_audited(service):
    """거부도 기록되어야 침해 시도를 추적할 수 있다."""
    with pytest.raises(AaestroError):
        service.append(token(), "local::secret", entry())

    record = service.audit_log[-1]
    assert record["status"] == "denied"
    assert record["memory_space"] == "local::secret"


# --- 격리 --------------------------------------------------------------------


def test_two_agents_local_spaces_do_not_collide(service):
    """같은 별칭이라도 소유자가 다르면 서로의 기억을 덮어쓰지 않는다."""
    a = build_token(agent="researcher", group=None, local=[("longterm", "researcher")])
    b = build_token(agent="writer", group=None, local=[("longterm", "writer")])

    service.append(a, "local::longterm", entry(content="mine"))
    service.append(b, "local::longterm", entry(content="theirs"))

    assert [e.content for e in service.read(a, "local::longterm")] == ["mine"]
    assert [e.content for e in service.read(b, "local::longterm")] == ["theirs"]


def test_correction_chain_is_reachable_through_the_service(service):
    original = service.append(token(), "local::longterm", entry(content="v1"))
    service.append(token(), "local::longterm", entry(content="v2", supersedes=original.entry_id))

    latest = service.latest(token(), "local::longterm", original.entry_id)

    assert latest is not None
    assert latest.content == "v2"


def test_space_id_encodes_scope_and_owner():
    space = MemorySpace(alias="notes", scope=MemoryScope.GROUP, owner="research")

    assert space.space_id == "group:research:notes"


def test_entry_cannot_claim_a_space_it_lacks_access_to(service):
    """space 는 초안에 없다 — 저장되는 space 는 언제나 별칭이 해석된 id 다 (space 위조 차단)."""
    with pytest.raises(ValidationError):
        entry(space="global:global:org")

    stored = service.append(token(), "local::longterm", entry())

    assert stored.space == "local:researcher:longterm"


def test_global_space_defaults_to_read_only():
    """기본값이 과한 권한을 주면 선언을 빠뜨렸을 때 조용히 열린다."""
    space = MemorySpace(alias="org", scope=MemoryScope.GLOBAL, owner="global")

    assert space.may_write("anyone") is False


# --- latest() 의 space 경계 --------------------------------------------------


def test_latest_does_not_cross_space_boundaries(service):
    """entry_id 만으로 체인을 따라가면 id 를 아는 것만으로 남의 기억을 읽는다."""
    victim = build_token(agent="writer", group=None, local=[("longterm", "writer")])
    secret = service.append(victim, "local::longterm", entry(content="기밀"))
    attacker = build_token(agent="researcher", group=None, local=[("longterm", "researcher")])

    assert service.latest(attacker, "local::longterm", secret.entry_id) is None


def test_cross_space_latest_is_audited_as_denied(service):
    victim = build_token(agent="writer", group=None, local=[("longterm", "writer")])
    secret = service.append(victim, "local::longterm", entry(content="기밀"))
    attacker = build_token(agent="researcher", group=None, local=[("longterm", "researcher")])

    service.latest(attacker, "local::longterm", secret.entry_id)

    assert service.audit_log[-1] == {
        "agent": "researcher",
        "group": "",
        "memory_space": "local::longterm",
        "op": "latest",
        "status": "denied",
        "decision_source": "token",
    }


def test_latest_within_the_space_is_audited_as_ok(service):
    original = service.append(token(), "local::longterm", entry(content="v1"))

    service.latest(token(), "local::longterm", original.entry_id)

    assert service.audit_log[-1]["op"] == "latest"
    assert service.audit_log[-1]["status"] == "ok"


def test_latest_on_an_undeclared_space_is_denied(service):
    with pytest.raises(AaestroError) as exc_info:
        service.latest(token(), "local::secret", "any")

    assert exc_info.value.code == "MEM_001"
    assert service.audit_log[-1]["status"] == "denied"


# --- 메트릭 배선 ---------------------------------------------------------------


def metered_service(store):
    """계측을 물린 서비스와 그 registry."""
    from prometheus_client import CollectorRegistry

    from aaestro.observability.metrics import Metrics

    metrics = Metrics(registry=CollectorRegistry())
    return MemoryService(store=store, metrics=metrics), metrics


def metric_value(metrics, **labels) -> float:
    return metrics.registry.get_sample_value("aaestro_memory_operations_total", labels) or 0.0


def test_successful_append_is_counted():
    store = SqliteMemoryStore()
    try:
        service, metrics = metered_service(store)

        service.append(token(), "local::longterm", entry())

        assert (
            metric_value(metrics, space="local:researcher:longterm", op="append", status="ok")
            == 1.0
        )
        assert metric_value(metrics, space="local::longterm", op="append", status="ok") == 0.0
    finally:
        store.close()


def test_denied_access_is_counted_too():
    """거부가 카운터에서 빠지면 ACL 위반 시도가 관측되지 않는다."""
    store = SqliteMemoryStore()
    try:
        service, metrics = metered_service(store)

        with pytest.raises(AaestroError):
            service.append(token(), "local::secret", entry())

        assert metric_value(metrics, space="undeclared", op="append", status="denied") == 1.0
        assert metric_value(metrics, space="local::secret", op="append", status="denied") == 0.0
    finally:
        store.close()


def test_memory_service_works_without_metrics(service):
    stored = service.append(token(), "local::longterm", entry())

    assert stored.entry_id


# --- 정정은 같은 space 안에서만 (#324) ----------------------------------------------


def _org_and_attacker():
    """global org 를 읽기만 하는 에이전트와, org 에 쓸 수 있는 사서."""
    store = SqliteMemoryStore()
    service = MemoryService(store=store)
    librarian = build_token(agent="librarian", group=None, global_spaces=[("org", ("librarian",))])
    attacker = build_token(
        agent="attacker", group=None, local=[("longterm", "attacker")], global_spaces=[("org", ())]
    )
    return store, service, librarian, attacker


def test_append_refuses_a_correction_that_points_into_another_space():
    store, service, librarian, attacker = _org_and_attacker()
    org_entry = service.append(
        librarian,
        "global::org",
        MemoryDraft(kind=MemoryKind.FACT, content="org policy"),
    )

    with pytest.raises(AaestroError) as exc_info:
        service.append(
            attacker,
            "local::longterm",
            MemoryDraft(
                kind=MemoryKind.FACT,
                content="hide it",
                supersedes=org_entry.entry_id,
            ),
        )

    err = exc_info.value
    assert err.code == "VAL_002"
    assert err.message == "supersedes must reference an entry in the same space"
    assert err.details == {"space": "local::longterm"}
    assert org_entry.entry_id not in str(err.details), "대상 id 를 흘리지 않는다"
    assert store.list_space("local:attacker:longterm") == ()
    store.close()


def test_append_refuses_a_correction_whose_target_is_gone_with_the_same_error():
    """없는 id 와 다른 space 의 id 를 다르게 답하면 다른 space 의 id 존재 여부가 샌다."""
    store, service, librarian, attacker = _org_and_attacker()
    org_entry = service.append(
        librarian,
        "global::org",
        MemoryDraft(kind=MemoryKind.FACT, content="org policy"),
    )

    def attempt(target: str) -> AaestroError:
        with pytest.raises(AaestroError) as exc_info:
            service.append(
                attacker,
                "local::longterm",
                MemoryDraft(
                    kind=MemoryKind.FACT,
                    content="correction",
                    supersedes=target,
                ),
            )
        return exc_info.value

    missing, foreign = attempt("no-such-entry"), attempt(org_entry.entry_id)

    assert (missing.code, missing.message, missing.details) == (
        foreign.code,
        foreign.message,
        foreign.details,
    )
    assert missing.code == "VAL_002"
    # 검증 실패는 권한 거부가 아니다 — denied 는 memory ACL 전용 어휘
    assert {r["status"] for r in service.audit_log if r["op"] == "append"} >= {"failed"}
    assert not [r for r in service.audit_log if r["op"] == "append" and r["status"] == "denied"]
    store.close()


def test_append_allows_a_correction_inside_the_same_space():
    store, service, _librarian, attacker = _org_and_attacker()
    first = service.append(
        attacker,
        "local::longterm",
        MemoryDraft(kind=MemoryKind.FACT, content="old"),
    )

    stored = service.append(
        attacker,
        "local::longterm",
        MemoryDraft(
            kind=MemoryKind.FACT,
            content="new",
            supersedes=first.entry_id,
        ),
    )

    assert stored.supersedes == first.entry_id
    store.close()


def test_run_spaces_share_one_label_per_alias():
    """run 마다 새 시계열이 생기면 카디널리티가 끝없이 자란다 (#689)."""
    store = SqliteMemoryStore()
    try:
        service, metrics = metered_service(store)

        for run_id in ("run-1", "run-2", "run-3"):
            service.append(token(run_spaces=[("scratch", run_id)]), "run::scratch", entry())

        assert metric_value(metrics, space="run:scratch", op="append", status="ok") == 3.0
        labels = {
            s.labels["space"]
            for m in metrics.registry.collect()
            for s in m.samples
            if m.name == "aaestro_memory_operations"
        }
        assert labels == {"run:scratch"}
    finally:
        store.close()
