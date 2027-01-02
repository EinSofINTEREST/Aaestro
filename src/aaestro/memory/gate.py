"""Who is asking, and what they may touch right now.

Memory Service 의 입구. 두 가지가 있다:

- ``TokenGate`` — 기동 시 발급한 토큰에 권한을 담는다. 권한이 기동 시점에 고정된다
- ``RegistryGate`` — 에이전트는 **신원**만 내민다. 어떤 space 에 어떤 mode 로 닿는지는 요청마다
  레지스트리에 묻는다 (09 Access Enforcement 2). 회수·강등이 재시작 없이 다음 요청에 반영되고,
  신원은 control plane 이 발급해 이 서비스의 재시작을 넘는다

어느 쪽이든 서비스에 넘기는 것은 ``AccessToken`` 이다 — 레지스트리 입구는 **허용된 space 만** 담은
토큰으로 좁혀서 넘기므로, 서비스의 기존 검사(미선언·쓰기 불가 → ``MEM_001``)와 감사 로그가 그대로
거부를 처리한다. 레지스트리에 닿지 못해 판정하지 못한 접근도 닫히지만 사유는 ``ACC_002`` 로 갈린다
(#1319).
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Protocol

import structlog
from pydantic import ValidationError

from aaestro.access.client import DecisionSource
from aaestro.access.model import MAX_CREDENTIAL_CHARS, Mode, ResourceKind, target_is_valid
from aaestro.core.agent import DIRECT_RUN_PREFIX
from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.core.manifest import (
    MEMORY_ALIAS_CHARS,
    RESERVED_GLOBAL_GROUP,
    MemoryMode,
    MemorySpaceRef,
    MemorySpec,
)
from aaestro.memory.service import AccessToken, MemorySpace, access_undecided, parse_space_ref
from aaestro.memory.tokens import issue_token
from aaestro.modules.memoryset import MemoryScope

if TYPE_CHECKING:
    from aaestro.access.client import AccessClient
    from aaestro.catalog import Catalog
    from aaestro.memory.http import TokenRegistry

log = structlog.get_logger(__name__)

_ALIAS = re.compile(MEMORY_ALIAS_CHARS)


def unauthorized(reason: str) -> AaestroError:
    """토큰 없는/알 수 없는 요청 — space 존재 여부조차 알려주지 않는다."""
    return AaestroError(category=ErrorCategory.MEMORY, code=ErrorCode.MEM_001, message=reason)


class Gate(Protocol):
    async def admit(self, presented: str | None, run_id: str | None = None) -> AccessToken:
        """The caller and the spaces its declarations name — ``MEM_001`` if unknown.

        신원을 판정하지 못했으면 (레지스트리 도달 불가 · 캐시 없음) ``ACC_002`` 다.

        ``run_id`` 는 요청 헤더가 고른 run 이다 (#609) — 비밀이 아니라 선택자다. 그 run 에 닿는지는
        입구가 정한다.
        """
        ...

    async def narrow(
        self, presented: str, token: AccessToken, refs: Sequence[str], *, write: bool
    ) -> AccessToken:
        """The token cut down to what may be touched now, for these references.

        Raises:
            AaestroError: VALIDATION/``VAL_002`` if a reference is malformed.
        """
        ...


@dataclass(frozen=True)
class TokenGate:
    """기동 시 발급한 토큰 — 권한은 토큰에 있다."""

    tokens: TokenRegistry

    async def admit(self, presented: str | None, run_id: str | None = None) -> AccessToken:
        # run 은 무시한다: 토큰 모드는 run scope 를 선언한 그래프가 있으면 뜨지 않으므로
        # (09 Access Enforcement 8) 헤더가 열 run space 가 없다. 거절하면 run space 없는 그래프의
        # 태스크까지 실패한다
        return self.tokens.resolve(presented)

    async def narrow(
        self, presented: str, token: AccessToken, refs: Sequence[str], *, write: bool
    ) -> AccessToken:
        return token


@dataclass(frozen=True)
class RegistryGate:
    """Identity in, per-request registry decisions out.

    Attributes:
        client: 레지스트리 판정 클라이언트 — 캐시와 장애 시 동작은 거기 있다.
        catalog: 참조를 space 로 해석하는 선언 — 요청마다 읽어 그룹 이동 등이 바로 반영된다.
    """

    client: AccessClient
    catalog: Catalog

    async def admit(self, presented: str | None, run_id: str | None = None) -> AccessToken:
        if not presented:
            raise unauthorized("memory token is required")
        if len(presented) > MAX_CREDENTIAL_CHARS:
            # 레지스트리가 400 으로 거절할 길이 — 묻지 않고 모르는 신원과 같은 MEM_001 (#775)
            raise unauthorized("memory token is not recognised")
        agent, source = await self.client.identify(presented)
        if agent is None and source is DecisionSource.UNREACHABLE:
            raise access_undecided()
        if agent is None:
            # 모르는 신원과 폐기된 신원 — 무엇이 없는지 알려주지 않는다
            raise unauthorized("memory token is not recognised")
        run_spaces: MemorySpec | None = None
        inherited: tuple[tuple[str, str], ...] = ()
        run_undecided = False
        if run_id is not None and run_id.startswith(DIRECT_RUN_PREFIX):
            # direct 태스크에는 run 이 없다 — 조회하지 않는다 (run 캐시가 태스크마다 자라지 않게)
            run_id = None
        if run_id is not None:
            # 후보는 레지스트리의 run 스냅샷이다 (#468 결정 a) — 노드가 아니면 (direct- ·
            # 모르는 run · 다른 그래프의 신원 포함) run 도 후보도 없다. 출처의 run 도 이 답이
            # 정한다 (09 Entry Rules 4)
            node, spaces, found, asked = await self.client.run_participation(presented, run_id)
            run_undecided = asked is DecisionSource.UNREACHABLE
            if node:
                run_spaces = _run_spec(agent, spaces)
                inherited = _inherited(agent, found)
            else:
                run_id = None
        # space 별 판정이 없는 접근 (미선언 참조) 의 출처는 신원 확인의 출처다
        return replace(
            self._declared(agent, run_id, run_spaces, inherited),
            decision_source=source.value,
            run_undecided=run_undecided,
        )

    async def narrow(
        self, presented: str, token: AccessToken, refs: Sequence[str], *, write: bool
    ) -> AccessToken:
        allowed: list[MemorySpace] = []
        refusals: list[tuple[str, str]] = []
        for ref in dict.fromkeys(refs):
            space = token.resolve(ref) or _undeclared(token, ref)
            if space is not None and not target_is_valid(space.space_id):
                # 레지스트리가 400 으로 거절할 대상 — 묻지 않고 미선언처럼 거른다 (#812)
                continue
            if space is None:
                # 다른 스코프의 같은 별칭으로 떨어지지 않는다 — 모르는 것은 모른다고 답한다 (#1319)
                if token.run_undecided and ref.startswith(f"{MemoryScope.RUN}:"):
                    refusals.append((ref, DecisionSource.UNREACHABLE.value))
                continue  # 미선언 — 서비스가 MEM_001 로 거부하고 감사 로그를 남긴다
            # 이어받은 space 는 쓰기 요청이어도 읽기로 묻고 읽기로 담는다 (#365) — 판정이 rw 여도
            # (원본 run 의 노드이기도 한 신원) fork 가 원본에 쓰지 못하게. 쓰기는 서비스가 MEM_001
            writing = write and not space.inherited
            mode = Mode.RW if writing else Mode.RO
            verdict = await self.client.decide(presented, ResourceKind.MEMORY, space.space_id, mode)
            _log_decision(token.agent, space, verdict.allowed, verdict.source, mode)
            if not verdict.allowed:
                # 거부된 space 는 토큰에서 빠진다 — 감사 줄이 판정 출처를 잃지 않게 따로 싣는다
                refusals.append((ref, verdict.source.value))
                continue
            # 판정이 곧 권한이다 — 선언의 mode/writers 대신 판정을 담는다
            allowed.append(
                replace(
                    space,
                    mode=MemoryMode.RW if writing else MemoryMode.RO,
                    writers=(token.agent,) if writing else (),
                    decision_source=verdict.source.value,
                )
            )
        return replace(token, spaces=tuple(allowed), refusals=tuple(refusals))

    def _declared(
        self,
        agent: str,
        run_id: str | None = None,
        run_spaces: MemorySpec | None = None,
        inherited: Sequence[tuple[str, str]] = (),
    ) -> AccessToken:
        try:
            manifest = self.catalog.agent(agent)
        except AaestroError as err:
            raise unauthorized("memory token is not recognised") from err
        groups = self.catalog.groups().items
        global_group = groups.get(RESERVED_GLOBAL_GROUP)
        return issue_token(
            manifest,
            group=groups.get(manifest.metadata.group or ""),
            global_spaces=global_group.spec.memory if global_group else None,
            run_id=run_id,
            run_spaces=run_spaces,
            inherited=inherited,
        )


def _run_spec(agent: str, spaces: Mapping[str, str]) -> MemorySpec:
    """레지스트리 답의 run space 를 선언 모양으로 — 모양이 틀린 별칭은 후보에서 뺀다.

    거부 쪽으로 닫는다: 뺀 별칭은 미선언과 같이 ``MEM_001`` 이다. 답의 값은 로그에 싣지 않는다.
    """
    kept: list[MemorySpaceRef] = []
    for alias, ref in spaces.items():
        try:
            kept.append(MemorySpaceRef.model_validate({"ref": ref, "as": alias}))
        except ValidationError:
            continue
    if len(kept) < len(spaces):
        log.warning(
            "run spaces from the registry are malformed, leaving them out",
            agent=agent,
            resource=ResourceKind.MEMORY.value,
            target="run",
            skipped=len(spaces) - len(kept),
        )
    return MemorySpec(spaces=tuple(kept))


def _inherited(agent: str, found: Sequence[tuple[str, str]]) -> tuple[tuple[str, str], ...]:
    """레지스트리 답의 상속 space — ``(원본 run, 별칭)`` 이 space id 가 아닌 행은 뺀다 (#365).

    거부 쪽으로 닫는다: 뺀 행은 미선언과 같이 ``MEM_001`` 이다. 답의 값은 로그에 싣지 않는다.
    """
    kept = tuple(
        (origin_run, alias)
        for origin_run, alias in found
        if origin_run and _ALIAS.fullmatch(alias) and target_is_valid(f"run:{origin_run}:{alias}")
    )
    if len(kept) < len(found):
        log.warning(
            "inherited run spaces from the registry are malformed, leaving them out",
            agent=agent,
            resource=ResourceKind.MEMORY.value,
            target="run",
            skipped=len(found) - len(kept),
        )
    return kept


def _undeclared(token: AccessToken, ref: str) -> MemorySpace | None:
    """선언에 없는 참조가 가리키는 space — 부여받은 space 에 닿는 길 (#279).

    해석만 넓힌다: 허용 여부는 여전히 요청마다 레지스트리가 판정한다. 소유자는 신원이 정하므로
    다른 에이전트 · 다른 그룹의 space 는 부를 수 없다. run space 는 부여 대상이 아니다.

    Raises:
        AaestroError: VALIDATION/``VAL_002`` if the reference is malformed.
    """
    scope, alias = parse_space_ref(ref)
    owner = {
        MemoryScope.LOCAL: token.agent,
        MemoryScope.GROUP: token.group,
        MemoryScope.GLOBAL: RESERVED_GLOBAL_GROUP,
    }.get(scope)
    return MemorySpace(alias=alias, scope=scope, owner=owner) if owner else None


def _log_decision(
    agent: str, space: MemorySpace, allowed: bool, source: DecisionSource, mode: Mode
) -> None:
    fields = {
        "agent": agent,
        "resource": ResourceKind.MEMORY.value,
        "target": space.space_id,
        "memory_space": space.ref,
        "access_mode": mode.value,
        "decision": "allow" if allowed else "deny",
        "decision_source": source.value,
    }
    if allowed:
        log.debug("memory access decided", **fields)
    else:
        log.info("memory access denied by registry", **fields)


__all__ = ["Gate", "RegistryGate", "TokenGate", "unauthorized"]
