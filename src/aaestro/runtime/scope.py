"""Scoped secret resolution plan.

리소스 스코프 해석 — ``env_allowlist`` 의 각 키를 **local > 소속 group > global** 순으로
해석하는 계획 (#893). 배포 검증과 기동 · 재부착이 같은 `plan_secrets` 를 써서 "검증은 통과,
기동은 실패" 가 생기지 않게 한다. 계획은 원천의 **키 이름** 만 보고 값은 `secret_env` 가 계획대로
꺼낸다.

이 모듈은 값을 다루므로, 어떤 예외/로그에도 secret 값을 싣지 않는다 —
노출되는 것은 키의 위치와 출처 스코프뿐이다.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING

from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.core.manifest import FRAMEWORK_ENV_PREFIX, RESERVED_GLOBAL_GROUP

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from aaestro.core.manifest import AgentManifest, GroupManifest
    from aaestro.runtime.secret_source import SecretSource


class SecretScope(StrEnum):
    """Secret 이 해석된 출처 스코프.

    해석 결과 추적(감사/디버깅)에 쓰인다 — 값이 아니라 출처만 남긴다.
    """

    LOCAL = "local"
    GROUP = "group"
    GLOBAL = "global"


PROXY_TERMINATED_SECRETS = frozenset(
    {"ANTHROPIC_API_KEY", "OPENAI_COMPAT_API_KEY", "ANTHROPIC_API_KEYS", "OPENAI_COMPAT_API_KEYS"}
)
"""이그레스 프록시가 종단해 스스로 주입하는 자격 — 에이전트 env 로 나가지 않는다.
복수 이름은 프록시의 자격 풀 (#360) — allowlist 로 풀 전체가 에이전트에 들어가지 않게."""


def remote_mcp_credentials(manifest: AgentManifest) -> frozenset[str]:
    """원격 MCP 서버의 자격 이름 — 프록시가 붙이므로 에이전트 env 로 나가지 않는다 (02, #282)."""
    return frozenset(
        server.auth.token_env
        for server in manifest.spec.mcp.servers
        if server.url is not None and server.auth is not None
    )


def proxy_terminated(manifest: AgentManifest, *, proxied: bool) -> frozenset[str]:
    """이 에이전트의 프록시가 쥐는 키 — 프록시가 없으면 없다."""
    return PROXY_TERMINATED_SECRETS | remote_mcp_credentials(manifest) if proxied else frozenset()


@dataclass(frozen=True)
class PlannedSecret:
    """Where one allowlisted key resolves — 값은 없다."""

    index: int
    key: str
    scope: SecretScope
    owner: str | None
    """local 이면 에이전트 이름, group 이면 그룹 이름, global 이면 None."""


@dataclass(frozen=True)
class SecretPlan:
    """The resolution plan for one agent's ``env_allowlist``.

    Attributes:
        resolved: 해석된 키 — allowlist 순서.
        unresolved: 어느 스코프에서도 해석되지 않은 키의 allowlist 위치.
        terminated: 프록시가 쥐어 해석하지 않고 뺀 키.
    """

    group: str | None
    resolved: tuple[PlannedSecret, ...]
    unresolved: tuple[int, ...]
    terminated: frozenset[str]


def plan_secrets(
    manifest: AgentManifest,
    *,
    groups: Mapping[str, GroupManifest],
    keys: Callable[[SecretScope, str | None], frozenset[str]] | None,
    proxied: bool,
    user_owned: bool = False,
) -> SecretPlan:
    """Plan where each ``env_allowlist`` key of an agent resolves.

    키마다 local > 소속 group > global 순으로 해석할 자리를 정한다 — 이름만 본다.

    Args:
        manifest: The agent declaring membership and ``env_allowlist``.
        groups: Group declarations by name — ``global`` 의 ``secrets`` 가 global 목록이다.
        keys: The source's key names per scope and owner (``SecretSource.keys``). None 이면
            원천을 모른다 — local 은 비고 group · global 은 목록만 본다 (원천 없는 사전 검증).
        proxied: Whether an egress proxy terminates model and remote MCP credentials.
        user_owned: The agent belongs to a regular user (#1108) — global 스코프를 보지 않는다
            (local > 소속 group 만). global 에만 있는 키는 해석되지 않은 키다.

    키 이름만 본다 — 계획된 키 파일의 권한 · 소유자 · 링크는 배포 검증이 `SecretSource.check` 로
    따로 보고, 내용 (크기 · NUL · UTF-8) 은 기동의 `secret_env` 가 값을 읽을 때 CFG_002 가 된다.

    Returns:
        The plan. 그룹 · global 목록에 없는 키는 원천에 있어도 해석하지 않고,
        ``AAESTRO_*`` 는 해석하지 않으며, 프록시가 쥐는 키는 해석 **전에** 뺀다.
    """
    agent = manifest.metadata.name
    # metadata.group 이다 — manifest.group 은 미소속을 예약 그룹 'global' 로 돌려준다
    group_name = manifest.metadata.group
    group = groups.get(group_name) if group_name is not None else None
    group_listed = frozenset(group.spec.secrets) if group is not None else frozenset()
    reserved = groups.get(RESERVED_GLOBAL_GROUP)
    global_listed = frozenset(reserved.spec.secrets) if reserved is not None else frozenset()
    terminated = proxy_terminated(manifest, proxied=proxied)

    cache: dict[SecretScope, frozenset[str]] = {}

    def present(scope: SecretScope, owner: str | None) -> frozenset[str]:
        # 원천은 스코프마다 한 번, 키가 그 스코프를 실제로 볼 때만 묻는다 — files 원천은
        # 묻는 것이 디렉토리 읽기라 필요 없는 디렉토리가 깨져 있어도 배포가 막히면 안 된다
        if scope not in cache:
            if keys is None:
                cache[scope] = (
                    frozenset() if scope is SecretScope.LOCAL else group_listed | global_listed
                )
            else:
                cache[scope] = keys(scope, owner)
        return cache[scope]

    resolved: list[PlannedSecret] = []
    unresolved: list[int] = []
    for index, key in enumerate(manifest.spec.runtime.env_allowlist):
        if key in terminated:
            continue
        if key.startswith(FRAMEWORK_ENV_PREFIX):
            unresolved.append(index)
        elif key in present(SecretScope.LOCAL, agent):
            resolved.append(PlannedSecret(index, key, SecretScope.LOCAL, agent))
        elif key in group_listed and key in present(SecretScope.GROUP, group_name):
            resolved.append(PlannedSecret(index, key, SecretScope.GROUP, group_name))
        elif not user_owned and key in global_listed and key in present(SecretScope.GLOBAL, None):
            resolved.append(PlannedSecret(index, key, SecretScope.GLOBAL, None))
        else:
            unresolved.append(index)
    return SecretPlan(
        group=group_name,
        resolved=tuple(resolved),
        unresolved=tuple(unresolved),
        terminated=terminated & frozenset(manifest.spec.runtime.env_allowlist),
    )


def unresolved_error(plan: SecretPlan, index: int) -> AaestroError:
    """CFG_002 for an unresolved key — 키 이름이 아니라 위치를 싣는다 (#386 · #412)."""
    return AaestroError(
        category=ErrorCategory.CONFIG,
        code=ErrorCode.CFG_002,
        message=f"secret key cannot be resolved in any scope: spec.runtime.env_allowlist[{index}]",
        details={"group": plan.group or RESERVED_GLOBAL_GROUP, "index": index},
    )


def secret_env(plan: SecretPlan, source: SecretSource) -> dict[str, str]:
    """Read the planned values from the source.

    계획대로 값만 꺼낸다 — 해석되지 않은 키가 있으면 아무것도 읽지 않고 실패한다.

    Raises:
        AaestroError: CONFIG/``CFG_002`` for the first unresolved key, or a source failure.
    """
    if plan.unresolved:
        raise unresolved_error(plan, plan.unresolved[0])
    return {
        planned.key: source.value(planned.scope, planned.owner, planned.key, index=planned.index)
        for planned in plan.resolved
    }
