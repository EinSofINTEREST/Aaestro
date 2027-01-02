"""Assembles the Memory Service from repository declarations.

저장소 선언으로 Memory Service 를 조립한다.

`create_app` 은 **이미 조립된** 컴포넌트 넷을 요구한다 — 저장소·인덱스·검색·
토큰. 그것을 설정과 선언으로부터 만드는 곳이 여기다. 이 조립이 없으면 앱은
있어도 프로세스가 되지 못한다 (#181).

09 Access Enforcement 1 을 지키는 경계이기도 하다: **저장소 자격증명은 이
프로세스만 갖는다.** 에이전트는 불투명 토큰으로만 닿는다.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import structlog

from aaestro.core.decision import QuestionKind
from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.core.startup import refuse_unsendable_credential
from aaestro.memory.backend import create_store
from aaestro.memory.curation import CurationTarget
from aaestro.memory.http import TokenRegistry, create_app
from aaestro.memory.providers import build_index_registry
from aaestro.memory.recall import Recall
from aaestro.memory.service import MemoryService, MemorySpace
from aaestro.memory.tokens import issue_token
from aaestro.modules.decisionset import DecisionsetLoader
from aaestro.modules.memoryset import ChunkSpec, EmbeddingSpec, MemoryScope, MemorysetLoader
from aaestro.modules.registry import ModuleRegistry

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping
    from concurrent.futures import ThreadPoolExecutor

    from fastapi import FastAPI

    from aaestro.access.client import AccessClient
    from aaestro.catalog import Catalog
    from aaestro.config import AaestroConfig
    from aaestro.core.manifest import AgentManifest, GroupManifest, MemorySpaceRef
    from aaestro.decision.client import DecisionClient
    from aaestro.memory.entry import MemoryEntry
    from aaestro.memory.store import MemoryStore
    from aaestro.observability.metrics import Metrics

log = structlog.get_logger(__name__)

GLOBAL_GROUP = "global"
CURATION_AGENT = "memory-service"
"""정리 결정 호출의 ``agent`` (로그 · 메트릭 라벨 · circuit 대상) — 서비스가 묻는다."""


@dataclass
class MemoryDeployment:
    """The assembled service and the tokens it issued.

    조립된 서비스와 그것이 발급한 토큰들.

    Attributes:
        app: The HTTP surface agents talk to.
        tokens: Opaque token per agent name — runtime 이 이것을 컨테이너에
            주입한다. 자격증명이 아니라 **범위**를 담은 불투명 문자열이다.
    """

    app: FastAPI
    tokens: dict[str, str] = field(default_factory=dict)
    indexer: Any = None
    """색인 큐 — **누군가 비워야** 저장한 기억이 검색된다 (09 Write Path)."""
    access: AccessClient | None = None
    """레지스트리 판정 클라이언트 — 있으면 **누군가 변경 알림을 따라가야** 캐시가 무효화된다."""
    store: MemoryStore | None = None
    """서비스의 저장소 — 정리 루프가 worker 에서 쓴다."""
    curation_targets: tuple[CurationTarget, ...] = ()
    """정리 대상 space — ``memory.curation.mode`` 가 ``off`` 면 비어 있다 (루프를 띄우지 않는다)."""
    decision: DecisionClient | None = None
    """정리 질문을 묻는 결정 클라이언트 — provider 가 없으면 None (새 판정 없이 돈다)."""

    @property
    def worker(self) -> ThreadPoolExecutor:
        """앱의 저장소 · 색인 단일 스레드 — 색인 루프도 이것을 쓴다 (출처가 앱 하나라 직렬이다)."""
        worker: ThreadPoolExecutor = self.app.state.memory_worker
        return worker


def _embedding_source(
    manifests: dict[str, AgentManifest],
    groups: dict[str, GroupManifest],
    loader: MemorysetLoader,
) -> tuple[EmbeddingSpec | None, ChunkSpec]:
    """Pick the embedding and chunk policy the indexes will use.

    인덱스가 쓸 embedding/chunk 정책을 고릅니다.

    **인덱스는 space 단위지만 embedder 는 하나다** — 서로 다른 벡터 공간을
    섞으면 검색이 조용히 망가진다 (09 Embedding Model Pinning). 그래서 선언된
    memoryset 중 첫 번째를 정본으로 삼고, 나머지가 다르면 경고한다.
    """
    refs = [
        *(space.ref for manifest in manifests.values() for space in manifest.spec.memory.spaces),
        *(space.ref for group in groups.values() for space in group.spec.memory.spaces),
    ]
    embedding: EmbeddingSpec | None = None
    chunk = ChunkSpec()
    chosen: str | None = None

    for ref in dict.fromkeys(refs):
        index = loader.load(ref).manifest.spec.index
        if embedding is None:
            embedding, chunk, chosen = index.embedding, index.chunk, ref
        # 질의 상한은 벡터 공간을 바꾸지 않는다 (#1295)
        elif (
            index.embedding.model_copy(update={"max_input_chars": embedding.max_input_chars})
            != embedding
        ):
            # 재인덱싱 없이 섞으면 두 벡터 공간이 한 인덱스에 들어간다
            log.warning(
                "memoryset declares a different embedding",
                module_ref=ref,
                memory_space=chosen or "",
            )
    return embedding, chunk


def _attachments(
    manifests: dict[str, AgentManifest], groups: dict[str, GroupManifest]
) -> list[tuple[MemorySpace, MemorySpaceRef]]:
    """영구 스코프 부착 전부 — (space, 선언). space id 는 토큰 · 게이트와 같은 ``MemorySpace``."""
    found: list[tuple[MemorySpace, MemorySpaceRef]] = []
    for name, manifest in manifests.items():
        found += [
            (MemorySpace(alias=s.alias, scope=MemoryScope.LOCAL, owner=name), s)
            for s in manifest.spec.memory.spaces
        ]
    for name, group in groups.items():
        scope = MemoryScope.GLOBAL if name == GLOBAL_GROUP else MemoryScope.GROUP
        found += [
            (MemorySpace(alias=s.alias, scope=scope, owner=name), s)
            for s in group.spec.memory.spaces
        ]
    return found


def _curation_targets(
    manifests: dict[str, AgentManifest],
    groups: dict[str, GroupManifest],
    memorysets: MemorysetLoader,
    decisionsets: DecisionsetLoader,
    locales: tuple[str, ...] | None = None,
) -> tuple[CurationTarget, ...]:
    """``curation`` 을 선언한 영구 스코프 space 와 그 정책 · 질문 (run scope 는 다음 단계).

    질문을 해석하지 못하면 기동을 거부한다 — 배포 검증과 같은 코드 (``MOD_001`` · ``MOD_003``).
    """
    targets: list[CurationTarget] = []
    for space, declared in _attachments(manifests, groups):
        loaded = memorysets.load(declared.ref)
        policy = loaded.manifest.spec.curation
        if policy is None:
            continue
        details = {"module_ref": declared.ref}
        decisionset = decisionsets.load(policy.decisionset_ref)
        # 정리 쓰임은 use_bands 가 없다 (USE_SHAPES 밖) — 질문의 기본 구간을 쓴다
        question = decisionset.questions.get(policy.question_name)
        if question is None:
            raise AaestroError(
                category=ErrorCategory.MODULE,
                code=ErrorCode.MOD_001,
                message="curation question is not declared in the decisionset",
                details=details,
            )
        if question.kind is not QuestionKind.PREDICATE:
            raise AaestroError(
                category=ErrorCategory.MODULE,
                code=ErrorCode.MOD_003,
                message="curation needs a predicate question",
                details=details,
            )
        locale = decisionset.manifest.spec.locale
        if locales is not None and locale not in locales:
            # 배포 검증의 locale 거절과 같은 코드 — 검증되지 않은 언어로 조용히 판정하지 않는다
            raise AaestroError(
                category=ErrorCategory.MODULE,
                code=ErrorCode.MOD_003,
                message="decision provider does not support the decisionset locale",
                details={"module_ref": policy.decisionset_ref, "locale": locale},
            )
        metadata = loaded.manifest.metadata
        targets.append(
            CurationTarget(
                space=space.space_id,
                description=metadata.description or metadata.name,
                question=question,
                question_ref=policy.question,
                policy=policy,
            )
        )
    return tuple(targets)


def _curation_decision(
    config: AaestroConfig, metrics: Metrics | None, environ: Mapping[str, str]
) -> DecisionClient | None:
    """정리 질문의 결정 클라이언트 — provider 에 직접 (이그레스 프록시를 거치지 않는다, #1232).

    provider 가 없으면 None 이고 WARN 한 번 (회차는 새 판정 없이 돈다 — 01 Decision Models 원칙 2).
    ``key_env`` 가 비었으면 WARN 한 번 (env 이름만) 하고 자격증명 없이 부른다. 헤더에 실을 수
    없는 키는 ``CFG_001`` 로 기동이 실패한다 — 값은 싣지 않는다.
    """
    settings = config.memory.curation
    if settings.provider is None or settings.model is None:
        log.warning("memory curation runs without a decision provider", agent=CURATION_AGENT)
        return None
    from aaestro.decision.client import DecisionClient
    from aaestro.decision.providers.registry import adapter_for

    declared = config.decision.providers[settings.provider]
    if urlsplit(declared.base_url).scheme != "https":
        # 직접 경로엔 이그레스 프록시의 사설 목적지 강제가 없다 — 평문은 opt-in 과 무관하게 거절한다
        raise AaestroError(
            category=ErrorCategory.CONFIG,
            code=ErrorCode.CFG_001,
            message="memory curation calls its decision provider directly and needs https",
            details={"provider": settings.provider},
        )
    credential = environ.get(settings.key_env) if settings.key_env else None
    if settings.key_env and not credential:
        log.warning(
            "memory curation decision key is not set",
            agent=CURATION_AGENT,
            setting=settings.key_env,
        )
        credential = None
    if settings.key_env and credential:
        refuse_unsendable_credential(credential, [settings.key_env])
    provider = adapter_for(declared.kind)(
        base_url=declared.base_url,
        model=settings.model,
        credential=credential,
        timeout_s=config.decision.timeout_s,
    )
    return DecisionClient(
        provider=provider,
        agent=CURATION_AGENT,
        provider_kind=declared.kind,
        model=settings.model,
        timeout_s=config.decision.timeout_s,
        metrics=metrics,
    )


def _relative(path: str, root: Path) -> str:
    """저장소 루트 기준 상대 경로 — 루트 밖이면 파일 이름만 (절대 경로를 싣지 않는다)."""
    found = Path(path)
    for base in (root, root.resolve()):
        if found.is_relative_to(base):
            return found.relative_to(base).as_posix()
    return found.name


def _refuse_run_scope(catalog: Catalog, root: Path) -> None:
    """Refuse to start in token mode when a graph declares run scope spaces.

    토큰 모드에서 run scope space 를 선언한 그래프가 있으면 기동을 거부한다.

    토큰은 run 없이 발급돼 run space 가 토큰에 실리지 않는다 — 그대로 뜨면 그래프가 선언한
    space 가 조용히 빠지고 에이전트는 호출 시점에야 MEM_001 을 만난다. run 단위 판정은
    레지스트리 모드에서만 성립한다 (09 Access Enforcement) — 토큰 모드는 요청의 ``X-Aaestro-Run``
    헤더도 무시한다 (``TokenGate``). 배포 여부는 이 프로세스가 알 수
    없으므로 카탈로그의 그래프를 기준으로 한다: 선언만 있어도 배포될 수 있다.
    읽지 못한 그래프도 거부한다 — 그 안에 run scope 선언이 없다는 것을 증명할 수 없다.
    기동 때 한 번만 본다: 뜬 뒤에 저장된 그래프는 이 검사가 모른다 (배포 검증의 몫).
    에러에는 그래프 이름 · 별칭과 읽지 못한 선언의 저장소 기준 상대 위치만 싣는다.
    """
    listing = catalog.graphs()
    offenders = [
        {"graph": graph.metadata.name, "alias": space.alias}
        for graph in listing.items.values()
        for space in graph.spec.memory.spaces
    ]
    if not offenders and not listing.problems:
        return
    raise AaestroError(
        category=ErrorCategory.CONFIG,
        code=ErrorCode.CFG_001,
        message="run scope memory spaces require registry mode",
        details={
            "run_scope_spaces": offenders,
            "unreadable_graphs": [_relative(p.path, root) for p in listing.problems],
        },
    )


def _refuse_user_accounts(config: AaestroConfig) -> None:
    """Refuse to start in token mode when user accounts are configured.

    계정 저장소가 있는 구성에서 토큰 모드 기동을 거부한다.

    토큰 모드는 에이전트 소유자를 몰라 사용자 에이전트의 토큰에도 global space 가 실린다
    (#1108). 소유자별 판정은 레지스트리 모드의 몫이라 이 조합은 지원하지 않는다.
    에러에는 설정 이름만 싣고 경로 값은 싣지 않는다.
    """
    if config.orchestrator.account_store is not None:
        raise AaestroError(
            category=ErrorCategory.CONFIG,
            code=ErrorCode.CFG_001,
            message="user accounts require registry mode",
            details={"setting": "orchestrator.account_store"},
        )


def build_deployment(
    config: AaestroConfig,
    *,
    root: Path,
    metrics: Metrics | None = None,
    access: AccessClient | None = None,
    admin_token: str | None = None,
    environ: Mapping[str, str] | None = None,
) -> MemoryDeployment:
    """Assemble the Memory Service for a repository.

    저장소 하나에 대한 Memory Service 를 조립합니다.

    Args:
        config: Validated framework settings — 저장소 백엔드가 여기서 온다.
        root: Repository root holding ``agents/`` and ``groups/``.
        metrics: Collector for the memory metrics, when observability is on.
        access: Registry decision client. 있으면 토큰을 발급하지 않는다 — 에이전트는 control
            plane 이 발급한 신원을 내밀고, 권한은 요청마다 레지스트리가 판정한다 (09 Access
            Enforcement). 정적 토큰을 함께 발급하면 회수가 닿지 않는 뒷문이 된다.
        admin_token: 운영자 관리 라우트의 자격 — 없으면 관리 라우트는 닫혀 있다 (#1031).
        environ: 정리 provider 키 (``memory.curation.key_env``) 를 읽을 env — 기본은 프로세스 env.

    Returns:
        The app plus one token per declared agent (none in registry mode).
    """
    from aaestro.catalog import Catalog

    if access is None:
        _refuse_user_accounts(config)
    # control plane 과 같은 루트 해석 — 설정된 graphs 위치가 기본과 달라도 같은 선언을 본다
    catalog = Catalog.from_config(config.registry.roots, base=root)
    agents, groups_found = catalog.agents(), catalog.groups()
    problems = [*agents.problems, *groups_found.problems]
    if problems:
        # 깨진 에이전트는 토큰을 못 받고, 깨진 그룹은 멀쩡한 에이전트의 group
        # space 를 지운다 — 불완전한 카탈로그로 서비스를 띄우지 않는다
        raise AaestroError(
            category=ErrorCategory.CONFIG,
            code=ErrorCode.CFG_001,
            message="memory service cannot start with unreadable declarations",
            details={
                "problems": [
                    {"path": p.path, "code": p.code, "message": p.message} for p in problems
                ]
            },
        )
    if access is None:
        _refuse_run_scope(catalog, root)
    manifests = agents.items
    groups = groups_found.items
    # 설정 registry.roots 를 따른다 — 임베딩 정책과 정리 대상이 같은 레지스트리 · loader 를 쓴다
    registry = ModuleRegistry(catalog.roots)
    memorysets = MemorysetLoader(registry)

    embedding, chunk = _embedding_source(manifests, groups, memorysets)
    indexer = build_index_registry(embedding, metrics=metrics)

    service = MemoryService(store=create_store(config.memory), metrics=metrics)
    # 인덱스는 프로세스 메모리다 — 되읽지 않으면 재시작 전의 기억이 검색되지 않는다 (#312)
    indexer.warm(_stored_entries(service.store), chunk)
    recall = Recall(indexes=indexer.indexes, store=service.store, metrics=metrics)
    tokens = TokenRegistry()
    # off 면 질문도 provider 도 읽지 않는다 — 지금과 같은 기동이다
    targets: tuple[CurationTarget, ...] = ()
    decision: DecisionClient | None = None
    if config.memory.curation.mode != "off":
        decisionsets = DecisionsetLoader(registry)
        provider = config.memory.curation.provider
        locales = config.decision.providers[provider].locales if provider else None
        targets = _curation_targets(manifests, groups, memorysets, decisionsets, locales)
        decision = _curation_decision(config, metrics, os.environ if environ is None else environ)

    if access is not None:
        from aaestro.memory.gate import RegistryGate

        log.info("memory service assembled", mode="registry")
        return MemoryDeployment(
            app=create_app(
                service,
                recall,
                None,
                indexer=indexer,
                chunk=chunk,
                gate=RegistryGate(client=access, catalog=catalog),
                admin_token=admin_token,
                curation_targets=targets,
                decision=decision,
            ),
            indexer=indexer,
            access=access,
            store=service.store,
            curation_targets=targets,
            decision=decision,
        )

    issued: dict[str, str] = {}
    global_group = groups.get(GLOBAL_GROUP)
    for name, manifest in manifests.items():
        # 그룹 space 는 멤버에게만 — issue_token 이 소속을 검증한다
        group = groups.get(manifest.metadata.group or "")
        declared = issue_token(
            manifest,
            group=group,
            global_spaces=global_group.spec.memory if global_group else None,
        )
        issued[name] = tokens.issue(declared)

    log.info("memory service assembled", agent="", **{"agents": len(issued)})
    return MemoryDeployment(
        app=create_app(
            service,
            recall,
            tokens,
            indexer=indexer,
            chunk=chunk,
            admin_token=admin_token,
            curation_targets=targets,
            decision=decision,
        ),
        tokens=issued,
        indexer=indexer,
        store=service.store,
        curation_targets=targets,
        decision=decision,
    )


def _stored_entries(store: MemoryStore) -> Iterator[MemoryEntry]:
    """저장된 전체 항목 — space 별로 오래된 것부터 (저장 순서대로 색인한다)."""
    for space in store.spaces():
        yield from reversed(store.list_space(space, limit=None))


__all__ = ["GLOBAL_GROUP", "MemoryDeployment", "build_deployment"]
