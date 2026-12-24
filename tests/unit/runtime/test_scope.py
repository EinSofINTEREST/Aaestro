"""Unit tests for the scoped secret plan (#893)."""

from __future__ import annotations

import pytest

from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.core.manifest import GroupManifest
from aaestro.runtime.scope import SecretScope, plan_secrets, secret_env
from tests.fixtures.builders import make_manifest
from tests.fixtures.secrets import FakeSecretSource


def make_group(name: str, secrets: tuple[str, ...]) -> GroupManifest:
    return GroupManifest.model_validate(
        {
            "apiVersion": "aaestro/v1",
            "kind": "Group",
            "metadata": {"name": name, "version": "0.1.0"},
            "spec": {"secrets": list(secrets)},
        }
    )


def member_manifest(group: str | None = "research", allowlist: tuple[str, ...] = ("KEY",)):
    metadata = {"name": "researcher", "version": "0.1.0"}
    if group is not None:
        metadata["group"] = group
    return make_manifest(
        metadata=metadata,
        spec={
            "model": {"provider": "anthropic", "name": "claude-sonnet-5"},
            "promptset": {"ref": "promptsets/test@0.1.0"},
            "runtime": {"env_allowlist": list(allowlist)},
        },
    )


GROUPS = {
    "research": make_group("research", ("KEY",)),
    "global": make_group("global", ("KEY",)),
}
EVERYWHERE = FakeSecretSource(
    local={"researcher": {"KEY": "local"}},
    group={"research": {"KEY": "group"}},
    global_={"KEY": "global"},
)


def env_of(manifest, source, groups=GROUPS, *, proxied=False):
    plan = plan_secrets(manifest, groups=groups, keys=source.keys, proxied=proxied)
    return secret_env(plan, source)


# --- 우선순위 --------------------------------------------------------------


def test_local_wins_over_group_and_global():
    assert env_of(member_manifest(), EVERYWHERE) == {"KEY": "local"}


def test_group_wins_over_global():
    source = FakeSecretSource(group={"research": {"KEY": "group"}}, global_={"KEY": "global"})

    plan = plan_secrets(member_manifest(), groups=GROUPS, keys=source.keys, proxied=False)

    (planned,) = plan.resolved
    assert (planned.scope, planned.owner) == (SecretScope.GROUP, "research")
    assert secret_env(plan, source) == {"KEY": "group"}


def test_global_is_the_last_resort():
    assert env_of(member_manifest(), FakeSecretSource(global_={"KEY": "global"})) == {
        "KEY": "global"
    }


# --- 목록 게이트 -------------------------------------------------------------


def test_non_member_does_not_see_group_values():
    """비멤버는 같은 키를 allowlist 에 넣어도 group 값으로 해석되지 않는다."""
    source = FakeSecretSource(group={"research": {"KEY": "group"}})

    plan = plan_secrets(member_manifest(group=None), groups=GROUPS, keys=source.keys, proxied=False)

    assert plan.unresolved == (0,)


def test_member_does_not_see_unlisted_group_keys():
    source = FakeSecretSource(group={"research": {"KEY": "group"}})
    groups = {"research": make_group("research", ())}

    plan = plan_secrets(member_manifest(), groups=groups, keys=source.keys, proxied=False)

    assert plan.unresolved == (0,)


def test_a_key_outside_the_global_list_does_not_resolve_even_in_the_source():
    source = FakeSecretSource(global_={"KEY": "global"})
    groups = {"global": make_group("global", ())}

    plan = plan_secrets(member_manifest(group=None), groups=groups, keys=source.keys, proxied=False)

    assert plan.unresolved == (0,)


def test_an_unknown_group_definition_yields_no_group_keys():
    source = FakeSecretSource(group={"ghost": {"KEY": "group"}})

    plan = plan_secrets(
        member_manifest(group="ghost"), groups=GROUPS, keys=source.keys, proxied=False
    )

    assert plan.unresolved == (0,)


# --- 프록시 · 예약 키 ----------------------------------------------------------


def test_proxy_terminated_keys_leave_the_plan_before_resolution():
    """프록시가 쥐는 키는 원천에 사본이 없어도 미해석이 아니다 — 해석 전에 빠진다."""
    manifest = member_manifest(allowlist=("ANTHROPIC_API_KEY", "KEY"))
    source = FakeSecretSource(global_={"KEY": "global"})

    plan = plan_secrets(manifest, groups=GROUPS, keys=source.keys, proxied=True)

    assert plan.terminated == frozenset({"ANTHROPIC_API_KEY"})
    assert plan.unresolved == ()
    assert secret_env(plan, source) == {"KEY": "global"}


def test_without_a_proxy_the_same_key_must_resolve():
    manifest = member_manifest(allowlist=("ANTHROPIC_API_KEY",))

    plan = plan_secrets(manifest, groups=GROUPS, keys=FakeSecretSource().keys, proxied=False)

    assert plan.unresolved == (0,)


def test_framework_keys_never_resolve():
    """``AAESTRO_*`` 는 배선이 넣는다 — 스키마를 지나쳐 와도 계획이 받지 않는다."""
    manifest = member_manifest().model_copy(
        update={
            "spec": member_manifest().spec.model_copy(
                update={
                    "runtime": member_manifest().spec.runtime.model_copy(
                        update={"env_allowlist": ["AAESTRO_SECRET"]}
                    )
                }
            )
        }
    )
    source = FakeSecretSource(local={"researcher": {"AAESTRO_SECRET": "v"}})

    plan = plan_secrets(manifest, groups=GROUPS, keys=source.keys, proxied=False)

    assert plan.unresolved == (0,)


# --- 원천 조회는 필요한 스코프만, 한 번만 ------------------------------------------


def recording_keys(source, *, broken=()):
    """Wrap ``source.keys`` — 부른 스코프를 기록하고 ``broken`` 스코프는 예외를 던진다."""
    calls: list[SecretScope] = []

    def keys(scope, owner):
        calls.append(scope)
        if scope in broken:
            raise AaestroError(
                category=ErrorCategory.CONFIG, code=ErrorCode.CFG_002, message="source unreadable"
            )
        return source.keys(scope, owner)

    return keys, calls


def test_only_proxy_terminated_keys_never_query_the_source():
    manifest = member_manifest(allowlist=("ANTHROPIC_API_KEY",))
    keys, calls = recording_keys(EVERYWHERE)

    plan_secrets(manifest, groups=GROUPS, keys=keys, proxied=True)

    assert calls == []


def test_keys_resolved_locally_do_not_touch_group_or_global():
    keys, calls = recording_keys(EVERYWHERE, broken=(SecretScope.GLOBAL, SecretScope.GROUP))

    plan = plan_secrets(member_manifest(), groups=GROUPS, keys=keys, proxied=False)

    assert plan.unresolved == ()
    assert calls == [SecretScope.LOCAL]


def test_each_scope_is_queried_once_however_many_keys_look_at_it():
    manifest = member_manifest(allowlist=("A", "B", "C"))
    groups = {
        "research": make_group("research", ("A", "B", "C")),
        "global": make_group("global", ("A", "B", "C")),
    }
    keys, calls = recording_keys(FakeSecretSource())

    plan_secrets(manifest, groups=groups, keys=keys, proxied=False)

    assert sorted(calls, key=str) == sorted(SecretScope, key=str)


# --- 원천 없는 사전 검증 ------------------------------------------------------


def test_without_a_source_listed_keys_count_as_present_and_local_is_empty():
    plan = plan_secrets(
        member_manifest(allowlist=("KEY", "OTHER")), groups=GROUPS, keys=None, proxied=False
    )

    assert [p.key for p in plan.resolved] == ["KEY"]
    assert plan.unresolved == (1,)


# --- 실패 ---------------------------------------------------------------------


@pytest.mark.parametrize("declared", ["sk-live-this-is-a-real-secret-value", "MISSING"])
def test_failure_names_a_position_not_the_key(declared):
    """env 키 자리에 비밀 값을 적는 실수가 있다 — 실패가 그 문자열을 되풀이하지 않는다."""
    source = FakeSecretSource(global_={"KEY": "the-value"})
    manifest = member_manifest(allowlist=("KEY", declared))

    with pytest.raises(AaestroError) as excinfo:
        env_of(manifest, source)

    err = excinfo.value
    assert err.category is ErrorCategory.CONFIG
    assert err.code == ErrorCode.CFG_002
    assert err.message.endswith("spec.runtime.env_allowlist[1]")
    assert err.details == {"group": "research", "index": 1}
    assert declared not in str(err) + str(err.details)
    assert "the-value" not in str(err) + str(err.details)


def test_an_unresolved_plan_reads_no_value():
    """미해석이 하나라도 있으면 아무 값도 꺼내지 않는다."""
    source = FakeSecretSource(global_={"KEY": "v"})

    with pytest.raises(AaestroError):
        env_of(member_manifest(allowlist=("KEY", "MISSING")), source)

    assert source.reads == []


def test_values_come_from_the_planned_scope_and_owner():
    env_of(member_manifest(), EVERYWHERE)

    assert EVERYWHERE.reads[-1] == (SecretScope.LOCAL, "researcher", "KEY")


# --- 사용자 에이전트 (#1108) ---------------------------------------------------


def test_a_user_agent_does_not_resolve_global_only_keys():
    source = FakeSecretSource(global_={"KEY": "global"})

    plan = plan_secrets(
        member_manifest(), groups=GROUPS, keys=source.keys, proxied=False, user_owned=True
    )

    assert plan.unresolved == (0,)
    assert plan.resolved == ()


def test_a_user_agent_still_resolves_local_and_group_keys():
    local = FakeSecretSource(local={"researcher": {"KEY": "local"}}, global_={"KEY": "global"})
    group = FakeSecretSource(group={"research": {"KEY": "group"}}, global_={"KEY": "global"})

    for source, expected in ((local, "local"), (group, "group")):
        plan = plan_secrets(
            member_manifest(), groups=GROUPS, keys=source.keys, proxied=False, user_owned=True
        )
        assert secret_env(plan, source) == {"KEY": expected}
