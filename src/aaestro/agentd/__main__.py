"""agentd entrypoint — the container's main process.

컨테이너의 메인 프로세스. manifest 를 읽어 기동 시퀀스를 돌리고 Control API 를
서빙한다. 이미지가 이 모듈을 실행하므로, 에이전트별 이미지는 manifest 만 바꿔
끼우면 된다.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib
import inspect
import itertools
import json
import os
import signal
import threading
import types
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

import structlog
import uvicorn
from pydantic import ValidationError
from uvicorn.server import HANDLED_SIGNALS

from aaestro.agentd.a2a_server import admit_a2a_mode, build_peer_client, peer_display_names
from aaestro.agentd.health import agent_health
from aaestro.agentd.mcp import ask_hold_s, build_mcp_client
from aaestro.agentd.server import AgentRuntime, create_app
from aaestro.agentd.telemetry import ExecutorTelemetry
from aaestro.agentd.tools import AgentToolRegistry
from aaestro.core.agent import AGENT_TOKEN_ENV, AgentContext, MemoryAccess
from aaestro.core.errors import (
    AaestroError,
    ErrorCategory,
    ErrorCode,
    field_problems,
    raise_detached,
)
from aaestro.core.manifest import MANIFEST_ENV, AgentManifest
from aaestro.core.skill import SkillSpec
from aaestro.core.startup import refuse_unsendable_credential, startup_guard
from aaestro.core.tools import is_mcp_tool
from aaestro.core.yamlio import YamlReadError, load_yaml_file
from aaestro.http_auth import resolve_required_token
from aaestro.memory import recall as memory_recall
from aaestro.memory.client import MEMORY_TOKEN_ENV, MEMORY_URL_ENV
from aaestro.memory.tool import MEMORY_SEARCH_TOOL
from aaestro.observability.logging import LOG_FORMAT_ENV, LOG_LEVEL_ENV, LogField
from aaestro.observability.metrics import METRICS_PORT_ENV, Metrics
from aaestro.protocols.a2a.card import build_card
from aaestro.protocols.a2a.tool import ASK_PEER_TOOL, peer_spec

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Generator, Mapping, Sequence

    from fastapi import FastAPI

    from aaestro.agentd.render import RenderSandbox
    from aaestro.core.agent import TaskRequest, TaskResult

CONTROL_PORT = 8080
"""Control port — 컨테이너 내부 고정 (02 Network). A2A 포트는 runtime 이 할당한다."""

DEFAULT_MANIFEST_PATH = "/app/manifest.yaml"
EXECUTOR_ENV = "AAESTRO_EXECUTOR"
BIND_HOST_ENV = "AAESTRO_AGENT_BIND_HOST"
DEFAULT_BIND_HOST = "0.0.0.0"  # noqa: S104 — 컨테이너 안에서는 runtime 이 닿아야 한다

ECHO_EXECUTOR = "echo"
"""테스트 이미지가 선택하는 대역 — base 이미지의 기본값이 되어서는 안 된다."""

ARTIFACT_ROOT_ENV = "AAESTRO_ARTIFACT_ROOT"
"""Artifact 저장 루트 — runtime 이 주입한다. 미주입 시 저장소 없음."""

ARTIFACT_QUOTA_ENV = "AAESTRO_ARTIFACT_QUOTAS"
"""스코프별 바이트 상한 — ``local=1024,group=2048`` 형식. runtime 이 주입한다."""

GLOBAL_SCOPE = "global"
"""전역 artifact 스코프 이름 — 예약 그룹과 같은 이름을 쓴다."""

ROOT_ENV = "AAESTRO_ROOT"
DEFAULT_ROOT = "/app"
"""모듈 registry 루트 — 이미지가 modules/ 를 어디에 두는지."""

"""관측 설정 — 컨테이너 안이라 env 로 받는다 (01 Multi-Environment Support)."""
log = structlog.get_logger(__name__)

# 회상 질의는 태스크 입력 전체라 Memory Service 의 본문 상한을 넘을 수 있다 (#1269).
# 질의는 나누지 않고 통째로 임베딩된다 — 글자당 토큰이 많은 글도 임베딩 입력 상한
# (약 8k 토큰) 안에 들게 한다
RECALL_QUERY_MAX_CHARS = 2000

# 임베딩 endpoint 가 질의를 거절하면 반씩 줄여 다시 검색한다 — 2000 → 1000 → 500 → 250 (#1295)
RECALL_QUERY_MAX_ATTEMPTS = 4
EMBEDDING_REFUSED_STATUSES = frozenset({"400", "413", "422"})


def load_manifest(path: Path) -> AgentManifest:
    """Load and validate the agent manifest.

    manifest 를 읽어 검증합니다. 미검증 manifest 로는 기동하지 않습니다
    (02 Manifest Rules 1).

    Args:
        path: Path to ``manifest.yaml``.

    Returns:
        The validated manifest.

    Raises:
        AaestroError: CONFIG/``CFG_001`` if the file is missing or invalid.
    """
    try:
        raw: Any = load_yaml_file(path)
    except YamlReadError as err:
        raise_detached(
            AaestroError(
                category=ErrorCategory.CONFIG,
                code=ErrorCode.CFG_001,
                message="cannot read agent manifest",
                details={"path": str(path), "reason": err.reason},
            )
        )

    try:
        return AgentManifest.model_validate(raw)
    except ValidationError as err:
        raise_detached(
            AaestroError(
                category=ErrorCategory.CONFIG,
                code=ErrorCode.CFG_001,
                message="agent manifest failed validation",
                details={"path": str(path), "errors": field_problems(err)},
            )
        )


def build_app(
    manifest: AgentManifest,
    executor: Any,
    *,
    token: str | None = None,
    tools: Sequence[Any] = (),
    reload: Callable[[], Awaitable[dict[str, Any] | None]] | None = None,
) -> FastAPI:
    """Build the Control API app for a manifest.

    manifest 에 대한 Control API 앱을 만듭니다.

    Args:
        manifest: The validated agent manifest.
        executor: The task executor serving invoke/stream.
        token: Per-agent token required on authenticated endpoints.

    Returns:
        The FastAPI application.
    """
    runtime = AgentRuntime(
        agent=manifest.name,
        executor=executor,
        # card 는 manifest 와 **실제 로드된 tool** 로부터 생성한다 — 손으로 쓰면
        # skill 목록이 빠지고 (03 AgentCard 1: 수동 작성 금지), peer 는 이
        # 에이전트가 뭘 할 수 있는지 알 수 없다
        card=build_card(manifest, tools).model_dump(mode="json"),
        # 매 요청 실행기에서 읽는다 — 리로드가 바꾼 세션·optional 목록이 그대로 반영된다
        health=lambda: agent_health(executor),
        max_concurrent_tasks=manifest.spec.runtime.max_concurrent_tasks,
        reload=reload,
    )
    return create_app(runtime, token=token)


def load_entrypoint(manifest: AgentManifest) -> Any:
    """Load the custom executor a manifest declares.

    manifest 가 선언한 커스텀 실행기를 로드합니다 (02 Registering Agents 2).

    해석에 실패하면 **기동을 거부합니다** — 조용히 기본 실행기로 떨어지면
    운영자는 자기 코드가 도는 줄 알지만 실제로는 표준 루프가 돕니다.

    Args:
        manifest: The validated agent manifest.

    Returns:
        The custom executor instance.

    Raises:
        AaestroError: CONFIG/``CFG_001`` if the reference cannot be resolved or
            the loaded object does not satisfy the executor contract.
    """
    reference = manifest.spec.entrypoint or ""
    module_name, _, class_name = reference.partition(":")
    if not module_name or not class_name:
        raise _entrypoint_error(
            manifest, reference, reason="entrypoint must be in 'module:Class' format"
        )

    try:
        module = importlib.import_module(module_name)
        loaded = getattr(module, class_name)
    except (ImportError, AttributeError) as err:
        raise _entrypoint_error(manifest, reference, reason=type(err).__name__) from err

    try:
        instance = loaded(manifest) if _wants_manifest(loaded) else loaded()
    except Exception as err:
        # 생성자가 터지면 데몬이 구조화되지 않은 예외로 죽는다 — 운영자는
        # 설정 문제인지 코드 버그인지 구분할 단서를 잃는다
        raise _entrypoint_error(manifest, reference, reason=type(err).__name__) from err

    # 계약을 확인하지 않으면 첫 태스크에서야 AttributeError 로 터진다
    for required in ("execute", "stream"):
        if not callable(getattr(instance, required, None)):
            raise _entrypoint_error(manifest, reference, reason=f"executor is missing {required}()")

    log.info("custom executor loaded", agent=manifest.name, entrypoint=reference)
    return instance


async def initialize_entrypoint(
    manifest: AgentManifest, instance: Any, *, memory: MemoryAccess | None = None
) -> Any:
    """Hand a custom executor its ``AgentContext`` through ``initialize`` (BaseAgent contract).

    커스텀 실행기가 ``initialize(ctx)`` 를 가지면 실행 컨텍스트를 넘깁니다 (02 Base Agent
    Contract) — 없으면 받는 창구가 없어 ``AgentContext.memory`` 가 닿지 않습니다 (#695).
    ``ctx.memory`` 는 태스크가 공유하는 클라이언트이므로, 태스크마다
    ``TaskMemory(ctx.memory, task.memory_run_id)`` 로 묶어 씁니다. ``memory`` 는 호출자가
    만들어 종료 때 닫지만, ``initialize`` 가 실패하면 여기서도 먼저 닫습니다
    (멱등 — 호출자가 다시 닫아도 된다).

    Raises:
        AaestroError: CONFIG/``CFG_001`` if ``initialize`` fails — 기동을 막습니다.
    """
    initialize = getattr(instance, "initialize", None)
    if not callable(initialize):
        return instance
    ctx = AgentContext(
        agent=manifest.name,
        agent_version=manifest.metadata.version,
        group=manifest.metadata.group,
        memory=memory,
    )
    try:
        await initialize(ctx)
    except Exception as err:
        # 기동이 막히는 길에서도 열린 커넥션을 두고 끝내지 않는다 (#321)
        try:
            await _close_memory(memory)
        except Exception as close_err:
            # 닫기 실패가 기동을 막은 원래 원인을 가리지 않게 — 남기고 원래 예외를 올린다
            log.warning("memory client close failed", agent=manifest.name, exc_info=close_err)
        if isinstance(err, AaestroError):
            raise
        # 구조화되지 않은 예외로 데몬이 죽으면 설정 문제인지 코드 버그인지 가를 단서를 잃는다
        raise _entrypoint_error(
            manifest, manifest.spec.entrypoint or "", reason=type(err).__name__
        ) from err
    return instance


def _wants_manifest(loaded: Any) -> bool:
    """생성자가 manifest 를 받는지 — 받지 않는 실행기도 허용한다."""
    try:
        signature = inspect.signature(loaded)
    except (TypeError, ValueError):  # pragma: no cover - 내장 타입 방어
        return False
    return len(signature.parameters) > 0


def _entrypoint_error(manifest: AgentManifest, reference: str, *, reason: str) -> AaestroError:
    """entrypoint 해석 실패 — 기동을 막는다."""
    return AaestroError(
        category=ErrorCategory.CONFIG,
        code=ErrorCode.CFG_001,
        message="agent entrypoint could not be loaded",
        agent=manifest.name,
        details={"entrypoint": reference, "reason": reason},
    )


async def build_executor(
    manifest: AgentManifest,
    *,
    metrics: Metrics | None = None,
    memory: MemoryAccess | None = None,
) -> Any:
    """Select the executor this image should serve.

    이 이미지가 서빙할 실행기를 고릅니다. 기본은 manifest 기반 표준 실행기이고,
    ``AAESTRO_EXECUTOR=echo`` 를 선언한 **테스트 이미지만** echo 대역을 씁니다 —
    base 이미지가 echo 로 동작하면 모든 에이전트가 대역이 되어버립니다.

    Args:
        manifest: The validated agent manifest.
        metrics: Metrics the standard executor records into.
        memory: The custom executor's ``AgentContext.memory`` — 호출자 소유, 호출자가 닫는다.

    Returns:
        The executor serving invoke/stream.

    Raises:
        AaestroError: CONFIG/``CFG_001`` if the declared executor is unknown, or the peer
            display names from the runtime are malformed.
    """
    # runtime 은 실행기 종류와 무관하게 이 env 를 넣는다 — 깨진 값은 어느 실행기든 거절 (#1134)
    display_names = peer_display_names()
    ask_hold_s(os.environ, manifest.name)
    # manifest 가 커스텀 실행기를 선언했으면 그것이 이 이미지의 실행기다.
    # truthiness 로 보면 `entrypoint: ""` 가 **미선언과 같아져** 조용히 표준
    # 실행기로 떨어진다 — 선언한 이상 해석 실패로 거부해야 한다
    if manifest.spec.entrypoint is not None:
        _warn_skillpacks_unused(manifest)
        return await initialize_entrypoint(manifest, load_entrypoint(manifest), memory=memory)

    declared = os.environ.get(EXECUTOR_ENV, "").strip().lower()

    if declared == ECHO_EXECUTOR:
        from aaestro.agentd.echo import EchoExecutor

        _warn_skillpacks_unused(manifest)
        return EchoExecutor()

    if declared:
        raise AaestroError(
            category=ErrorCategory.CONFIG,
            code=ErrorCode.CFG_001,
            message="unknown executor selection",
            agent=manifest.name,
            details={"executor": declared},
        )

    # 표준 경로: manifest 의 모듈/모델 선언을 따르는 실행기
    from aaestro.agentd.bootstrap import MODEL_ADAPTERS
    from aaestro.agentd.models import unsupported_provider

    if manifest.spec.model.provider not in MODEL_ADAPTERS:
        # 조용히 대역으로 떨어지면 운영에서 가짜 응답이 나간다. 모듈·MCP 를 올리기 전에 거절한다
        raise unsupported_provider(manifest.name, manifest.spec.model.provider)

    from aaestro.modules.registry import ModuleRegistry

    registry = ModuleRegistry.under(Path(os.environ.get(ROOT_ENV, DEFAULT_ROOT)))
    # 선언한 MCP 서버의 세션 — 없으면 선언된 MCP 도구가 광고도 실행도 되지 않는다 (#282)
    mcp = build_mcp_client(manifest, metrics=metrics)
    try:
        return await _standard_executor(
            manifest, registry, mcp, metrics=metrics, display_names=display_names
        )
    except BaseException:
        # 조립이 어디서 실패하든 먼저 뜬 세션·자식 프로세스를 남기지 않는다 — 넘겨준 뒤에는
        # 실행기(binding.tools.mcp)를 받은 쪽이 정리한다
        if mcp is not None:
            await mcp.shutdown()
        raise


def _warn_skillpacks_unused(manifest: AgentManifest) -> None:
    """skill 을 모델에 노출하는 것은 기본 실행기뿐이다 (#1025) — 커스텀 · echo 에서는 알린다.

    말없이 넘어가면 운영자는 선언한 skill 이 왜 쓰이지 않는지 알 길이 없다.
    """
    if manifest.spec.skillpacks:
        log.warning(
            "skillpacks declared but not loaded by this executor",
            agent=manifest.name,
            skillpacks=[item.ref for item in manifest.spec.skillpacks],
        )


async def _standard_executor(
    manifest: AgentManifest,
    registry: Any,
    mcp: Any,
    *,
    metrics: Metrics | None,
    display_names: Mapping[str, str],
) -> Any:
    from aaestro.agentd.bootstrap import decision_client, model_factory
    from aaestro.agentd.executor import Executor, ExecutorServices
    from aaestro.agentd.models import ModelChains
    from aaestro.agentd.render import warn_if_headroom_exceeds_memory

    warn_if_headroom_exceeds_memory(manifest.name, manifest.spec.runtime.max_concurrent_tasks)
    binding = await load_modules(
        manifest,
        registry,
        memory=_memory_access(manifest.name),
        # 03 은 "실행 중 peer 에게 위임한다" 를 규정하는데, 이 조립이 없어
        # 에이전트는 **받을 수는 있고 걸 수는 없었다** (#193)
        peers=build_peer_client(manifest, display_names),
        mcp=mcp,
    )
    # 05 Retry Layering — 모델 호출의 재시도 주체는 agentd 다. 체인이 기본 정책
    # (MODEL_RETRY_POLICIES) 을 들고 온다 — 선언의 retry 가 있으면 그것을 쓴다
    chains = ModelChains(
        agent=manifest.name, factory=model_factory(manifest.name, os.environ), metrics=metrics
    )
    executor = Executor(
        agent=manifest.name,
        model=chains.for_config(manifest.spec.model),
        tools=binding.tools,
        render=binding.render,
        tool_schemas=binding.tool_schemas,
        system=binding.system,
        display_name=manifest.metadata.display_name,
        services=ExecutorServices(
            telemetry=_telemetry_for(manifest, metrics),
            artifacts=_artifact_store(manifest),
            # 09 Context Assembly — 태스크 진입 시 1회 회상해 프롬프트에 붙인다.
            # 이것이 없으면 memoryset 의 recall 선언이 아무 일도 하지 않는다
            recall=_task_recall(manifest, registry, binding.tools.memory, metrics=metrics),
            memory_spaces=_task_spaces(binding.tools.memory),
            output_keys=binding.output_keys,
            # 그래프가 해석한 태스크의 모델 선언(#358) — 없으면 노드·배포 override 가 무시된다
            chains=chains.for_config,
            # 결정 provider — 프록시가 종단한다 (#595). 회상 필터 · 입력 판별이 부른다 (#596)
            decision=decision_client(manifest, os.environ, metrics=metrics),
        ),
    )
    # 기동 묶음을 통째로 건다 — 생성자는 일부 필드만 받아, 뜨지 못한 optional 서버(degraded)가
    # 빠진 채 health 가 healthy 로 답한다. 리로드와 같은 경로다
    executor.rebind(binding)
    return executor


async def load_modules(
    manifest: AgentManifest,
    registry: Any,
    *,
    memory: Any,
    peers: Any,
    mcp: Any = None,
    generation: int = 0,
    sandbox: RenderSandbox | None = None,
) -> Any:
    """Load the promptset and skillsets a manifest declares into one binding.

    기동과 리로드가 **같은 조립**을 탄다 — 두 벌이면 리로드만 다른 도구 목록을 만든다.
    메모리·peer·MCP 연결은 모듈이 아니라 배선이라 호출자가 넘긴다: 리로드가 그것을 새로
    만들면 토큰과 세션이 바뀐다.

    Raises:
        AaestroError: MODULE 계열 — 모듈을 해석하거나 로드하지 못함.
    """
    from aaestro.agentd.bootstrap import Bootstrap, decision_uses
    from aaestro.agentd.executor import ModuleBinding
    from aaestro.agentd.render import RenderSandbox
    from aaestro.modules.promptset import PromptsetLoader
    from aaestro.modules.skill_view import check_skill_bodies, skill_listing, skill_names
    from aaestro.modules.skillpack import SkillpackLoader, reject_skill_name_conflicts
    from aaestro.modules.skillset import SkillsetLoader

    result = await Bootstrap(
        manifest,
        promptset_loader=PromptsetLoader(registry),
        skillset_loader=SkillsetLoader(registry, generation=generation),
        skillpack_loader=SkillpackLoader(registry),
        # 리로드도 같은 클라이언트를 넘긴다 — 떠 있는 세션은 다시 띄우지 않고 그 도구를 보고한다
        mcp_launcher=mcp,
    ).run()
    reject_skill_name_conflicts(result.skillpacks)
    await asyncio.to_thread(check_skill_bodies, result.skillpacks)
    # 렌더는 자식 프로세스에서 — 템플릿 하나가 이벤트 루프와 데몬의 메모리를 쥐지 못하게 (#715)
    renderer = sandbox or RenderSandbox()
    # forkserver 기동은 첫 렌더 (system) 의 마감 밖에서 — 기동이 그 2초를 먹지 않게
    await renderer.warm()
    system = await _system(manifest, result, renderer)
    # skill 목록은 시스템 자리 끝 — 바인딩에 고정돼 태스크마다 바이트가 같다 (캐시 prefix)
    listing = skill_listing(result.skillpacks)
    if listing:
        system = f"{system}\n\n{listing}"
    tools = AgentToolRegistry(
        agent=manifest.name,
        skillsets=result.skillsets,
        skillpacks=result.skillpacks,
        memory=memory,
        peers=peers,
        mcp=mcp,
    )
    return ModuleBinding(
        tools=tools,
        render=lambda task: _render(manifest.name, result, task, renderer),
        tool_schemas=tuple(_executable_schemas(result, tools)),
        output_keys=lambda task: _template_output_keys(result, task),
        system=system,
        degraded=result.degraded,
        # decisionset 도 모듈이다 — 리로드가 질문 · 구간을 다시 읽는다 (02 Hot Reload)
        decision_uses=decision_uses(manifest, registry),
        skills=skill_names(result.skillpacks),
    )


def build_reload(manifest: AgentManifest, executor: Any) -> Callable[[], Awaitable[dict[str, Any]]]:
    """The reload hook for the standard executor (#274).

    02 Hot Reload 는 무중단 리로드를 약속하는데, 이 훅이 런타임에 넘어가지 않아 엔드포인트가
    아무것도 다시 읽지 않고 ``reloaded`` 로 답했다.

    새 묶음을 **먼저 끝까지 조립한 뒤** 갈아 끼운다. 조립이 실패하면 예외가 올라가고 실행기는
    이전 묶음 그대로다 — 반쯤 로드된 도구 목록으로 태스크를 받지 않는다.
    """
    from aaestro.modules.registry import ModuleRegistry

    generations = itertools.count(1)

    async def reload() -> dict[str, Any]:
        current = executor.binding.tools
        registry = ModuleRegistry.under(Path(os.environ.get(ROOT_ENV, DEFAULT_ROOT)))
        binding = await load_modules(
            manifest,
            registry,
            memory=current.memory,
            peers=current.peers,
            mcp=current.mcp,
            # 세대를 올려야 고친 스킬 코드가 다시 실행된다 — 같은 세대면 import 캐시가
            # 옛 함수를 준다
            generation=next(generations),
        )
        executor.rebind(binding)
        log.info("agent modules reloaded", agent=manifest.name, tools=len(binding.tool_schemas))
        card: dict[str, Any] = build_card(manifest, binding.tool_schemas).model_dump(mode="json")
        return card

    return reload


def _artifact_store(manifest: AgentManifest) -> Any:
    """이 에이전트가 닿을 수 있는 artifact 스코프들 — 경로 미주입 시 None.

    02 Output Discipline 의 참조 전달 경로다. 주입하지 않으면 skill 이
    ``ctx.artifacts is None`` 을 받아 대용량 산출물을 남길 곳이 없다.

    스코프는 **소속이 정한다** (01 Resource Scoping): local 은 늘, group 은
    소속이 있을 때만, global 은 항상. 쓰기는 local 로만 가므로 에이전트가
    group/global 을 임의로 오염시킬 수 없다.
    """
    root = os.environ.get(ARTIFACT_ROOT_ENV)
    if not root:
        return None

    from aaestro.artifacts import FilesystemArtifactStore
    from aaestro.artifacts.scope import DELIVERED_SCOPE, ArtifactScope, ScopedArtifacts

    # 스코프마다 볼륨이 `ROOT/<local|group|global>` 에 따로 걸린다 (runtime/spec.py) — 참조에 실리는
    # 이름 (`artifact://<에이전트|그룹|global>/…`) 은 그 아래 디렉토리다
    base = Path(root)
    stores = {
        ArtifactScope.LOCAL: FilesystemArtifactStore(
            root=base / ArtifactScope.LOCAL.value, scope=manifest.name
        ),
        ArtifactScope.GLOBAL: FilesystemArtifactStore(
            root=base / ArtifactScope.GLOBAL.value, scope=GLOBAL_SCOPE
        ),
    }
    # 전달 예산이 치환한 원문 — 오케스트레이터가 쓰고 에이전트는 읽기만 한다 (#372)
    stores[ArtifactScope.DELIVERED] = FilesystemArtifactStore(
        root=base / ArtifactScope.DELIVERED.value, scope=DELIVERED_SCOPE
    )
    group = manifest.metadata.group
    if group:
        stores[ArtifactScope.GROUP] = FilesystemArtifactStore(
            root=base / ArtifactScope.GROUP.value, scope=group
        )

    artifacts = ScopedArtifacts(stores=stores, quotas=_artifact_quotas())
    # 기동은 막지 않는다 — artifact 를 안 쓰는 에이전트까지 죽이지 않는다. health 는 degraded
    artifacts.unwritable = artifacts.probe_writable()
    for scope in artifacts.unwritable:
        log.warning("artifact scope not writable", agent=manifest.name, scope=scope.value)
    return artifacts


def _artifact_quotas() -> dict[Any, int]:
    """runtime 이 주입한 스코프별 상한.

    컨테이너는 ``groups/*.yaml`` 을 볼 수 없다 — 그것을 읽는 쪽이 값만
    넘겨준다 (02 Secrets Injection 과 같은 방향).
    """
    from aaestro.artifacts.scope import ArtifactScope

    declared = os.environ.get(ARTIFACT_QUOTA_ENV, "").strip()
    if not declared:
        return {}

    quotas: dict[Any, int] = {}
    for entry in declared.split(","):
        scope, _, limit = entry.partition("=")
        if scope.strip() and limit.strip().isdigit():
            quotas[ArtifactScope(scope.strip())] = int(limit)
    return quotas


MEMORY_TOKEN_FILE_ENV = "AAESTRO_MEMORY_TOKEN_FILE"  # noqa: S105 — 키 이름이지 값이 아니다
"""토큰이 담긴 파일 — Memory Service 가 **기동하며 발급**하므로, 정적 env 로는
순서가 맞지 않는 배치에서 쓴다. 값 자체는 여전히 불투명 토큰이다.

`{agent: token}` JSON 이면 이 에이전트의 것을 고르고, 아니면 파일 내용을 그대로
토큰으로 본다.
"""


def _memory_token(agent: str) -> str | None:
    """이 에이전트의 메모리 토큰 — env 우선, 없으면 파일. 헤더에 실을 수 없으면 ``CFG_001``."""
    token = os.environ.get(MEMORY_TOKEN_ENV)
    if token:
        refuse_unsendable_credential(token, [MEMORY_TOKEN_ENV])
        return token

    path = os.environ.get(MEMORY_TOKEN_FILE_ENV)
    if not path:
        return None
    try:
        raw = Path(path).read_text("utf-8").removesuffix("\n")
    except OSError as err:
        # 파일이 있어야 붙을 수 있는 배치인데 못 읽었다 — 조용히 넘기면
        # 에이전트가 메모리 없이 떠서 원인이 한참 뒤에 드러난다
        log.warning("memory token file unreadable", agent=agent, exc_info=err)
        return None

    try:
        issued = json.loads(raw)
    except ValueError:
        token = raw or None
    else:
        token = issued.get(agent) if isinstance(issued, dict) else None
        if isinstance(issued, dict) and agent in issued and not isinstance(token, str):
            raise AaestroError(
                category=ErrorCategory.CONFIG,
                code=ErrorCode.CFG_001,
                message="the memory token in the token file is not a string",
                agent=agent,
                details={"settings": [MEMORY_TOKEN_FILE_ENV]},
            )
    if token:
        refuse_unsendable_credential(token, [MEMORY_TOKEN_FILE_ENV])
    return token


def _recall_policy(manifest: AgentManifest, registry: Any) -> Any:
    """이 에이전트에게 적용되는 auto-recall 정책.

    space 를 여럿 선언하면 **첫 번째**의 정책을 쓴다 — 회상은 태스크당 1회이고
    (09 Rule 1), 정책이 여럿이면 어느 예산을 쓸지가 모호해진다.
    """
    spaces = manifest.spec.memory.spaces
    if not spaces:
        return None

    from aaestro.modules.memoryset import MemorysetLoader

    return MemorysetLoader(registry).load(spaces[0].ref).manifest.spec.recall


def _recall_query_limit(manifest: AgentManifest, registry: Any) -> int:
    """회상 질의의 글자 상한 — 선언된 임베딩 입력 상한 중 가장 작은 것을 따른다 (#1295).

    여기서 보이는 것은 manifest 의 space 뿐이다 — group · global · run space 의 상한은
    :func:`_search_shrinking` 이 거절을 받고 맞춘다.
    """
    from aaestro.modules.memoryset import MemorysetLoader

    loader = MemorysetLoader(registry)
    declared = (
        loader.load(space.ref).manifest.spec.index.embedding.max_input_chars
        for space in manifest.spec.memory.spaces
    )
    return min([RECALL_QUERY_MAX_CHARS, *(limit for limit in declared if limit is not None)])


async def _search_shrinking(
    search: Callable[[str], Awaitable[Any]], query: str, *, agent: str, task_id: str
) -> str:
    """회상 검색 — 임베딩이 질의를 거절하면 반으로 줄여 다시 검색한다 (#1295).

    같은 요청의 재시도 (05 Retry Rules 1, tenacity) 가 아니라 입력을 바꾸는 축소다 — backoff 없음.
    """
    attempt = 1
    while True:
        try:
            return str(await search(query))
        except AaestroError as err:
            refused = (
                err.code == ErrorCode.MEM_003
                and str(err.details.get("status")) in EMBEDDING_REFUSED_STATUSES
            )
            # 한 글자는 더 줄지 않는다 — 같은 요청을 되풀이하지 않는다
            if not refused or attempt >= RECALL_QUERY_MAX_ATTEMPTS or len(query) <= 1:
                raise
            shorter = query[: len(query) // 2]
            log.warning(
                "recall query refused by the embedding endpoint, searching with a shorter one",
                agent=agent,
                task_id=task_id,
                error_code=err.code,
                attempt=attempt,
                max_attempts=RECALL_QUERY_MAX_ATTEMPTS,
                query_chars=len(query),
                next_query_chars=len(shorter),
            )
            query = shorter
            attempt += 1


def _task_recall(
    manifest: AgentManifest, registry: Any, memory: Any, *, metrics: Metrics | None = None
) -> Any:
    """Build the once-per-task recall the executor calls.

    태스크마다 1회 회상하는 콜러블을 만듭니다 — 미선언이거나 메모리가 없으면
    None 이라 실행기가 회상 단계를 건너뜁니다.
    """
    policy = _recall_policy(manifest, registry)
    if memory is None or policy is None or not policy.auto:
        return None

    recall_for_task = getattr(memory, "recall_for_task", None)
    if recall_for_task is None:
        return None

    from aaestro.agentd.executor import encodable

    limit = _recall_query_limit(manifest, registry)

    async def recall(task: TaskRequest, *, refine: Any = None) -> str:
        # 회상 질의는 태스크 입력이다 — 프롬프트 전체를 쓰면 템플릿 문구가
        # 검색을 지배한다
        # run 은 태스크마다 다르다 — 클라이언트에 두면 동시 태스크끼리 섞인다 (#610).
        # A2A 태스크는 레지스트리가 호출자의 run 참여를 확인했을 때만 run 을 싣는다 (#765)
        # 짝 없는 surrogate 는 치환한다 — 입력의 글자 하나로 회상이 실패하지 않게 (#1295)
        query = encodable(json.dumps(task.input, ensure_ascii=False))
        if len(query) > limit:
            log.warning(
                "recall query truncated",
                agent=manifest.name,
                task_id=task.task_id,
                original_chars=len(query),
                limit=limit,
            )
            query = query[:limit]
        # 회상 필터 (#596) — 결정 모델이 문턱을 넘은 기억을 예산 전에 거른다
        filtered = {} if refine is None else {"refine": refine}
        search = partial(recall_for_task, policy=policy, run_id=task.memory_run_id, **filtered)
        context = await _search_shrinking(search, query, agent=manifest.name, task_id=task.task_id)
        if metrics is not None:
            # 태스크마다 한 번, 빈 회상은 0 — 주입량 추적 (09 Metrics)
            metrics.histogram("aaestro_memory_recall_injected_tokens").labels(
                agent=manifest.name
            ).observe(memory_recall.estimate_tokens(context))
        return context

    return recall


def _task_spaces(memory: Any) -> Callable[[TaskRequest], Awaitable[Sequence[str]]] | None:
    """태스크의 run 으로 본 space 참조 목록 — fork 가 이어받은 space 도 여기 실린다 (#1324)."""
    if memory is None:
        return None

    async def spaces(task: TaskRequest) -> list[str]:
        # mode 는 쓰지 않는다 — 물으면 쓸 수 없는 space 마다 태스크 수만큼 거부가 남는다
        listed = await memory.spaces(run_id=task.memory_run_id, modes=False)
        return [found["space"] for found in listed]

    return spaces


def _memory_access(agent: str) -> Any:
    """Build memory access from the injected endpoint.

    runtime 이 주소와 불투명 토큰을 주입했을 때만 만듭니다 — **DB 자격증명은
    컨테이너에 들어오지 않습니다** (09 Access Enforcement 1).
    """
    url = os.environ.get(MEMORY_URL_ENV)
    token = _memory_token(agent)
    if not url or not token:
        return None

    from aaestro.memory.client import HttpMemoryAccess

    return HttpMemoryAccess(base_url=url, token=token, agent=agent)


def _telemetry_for(manifest: AgentManifest, metrics: Metrics | None) -> ExecutorTelemetry | None:
    """이 에이전트의 계측기 — 메트릭 미주입 시 None.

    ``graph`` 는 여기서 정해지지 않는다: 태스크마다 다르므로 기록 시점에
    ``TraceContext`` 에서 읽는다 (#113).
    """
    if metrics is None:
        return None
    return ExecutorTelemetry(
        metrics,
        agent=manifest.name,
        group=manifest.metadata.group or "",
        provider=manifest.spec.model.provider,
        model=manifest.spec.model.name,
    )


def _executable_schemas(result: Any, tools: AgentToolRegistry) -> list[SkillSpec]:
    """Advertise only the tools this executor can actually run.

    실행할 수 없는 tool 을 모델에게 보이면 **tool 에러 루프**에 빠집니다 —
    모델이 고를 때마다 거부되고, 그 실패를 보고 다시 고릅니다.

    지금 빠지는 것:

    - ``memory_search`` — ``MemoryAccess`` 주입 경로가 아직 없습니다 (#111)
    - MCP tool — 세션이 없으면 부를 수 없습니다
    """
    runnable: list[SkillSpec] = []
    for name, spec in result.tools.items():
        if name == MEMORY_SEARCH_TOOL and tools.memory is None:
            continue
        if name == ASK_PEER_TOOL:
            if tools.peers is None:
                continue
            # 부를 수 있는 peer 를 설명에 싣는다 — 없는 peer 를 지어내면 A2A_004 로 한 턴이 낭비된다
            spec = peer_spec(tools.peers.peers(), tools.peers.display_names)
        if is_mcp_tool(name) and tools.mcp is None:
            # 세션이 없으면 부를 수 없다 — 실행할 수 없는 tool 을 광고하면
            # 모델이 고를 때마다 거부되어 루프에 빠진다
            continue
        runnable.append(spec)
    return runnable


def _template_output_keys(result: Any, task: Any) -> tuple[str, ...]:
    """이 태스크가 쓰는 템플릿이 요구하는 응답 키.

    계약은 **템플릿에** 붙어 있다 — 같은 에이전트가 노드마다 다른 키를 내야
    하고, 요구하는 곳과 선언하는 곳이 같아야 드리프트가 불가능하다 (#150).
    """
    if result.promptset is None:
        return ()
    template = result.promptset.manifest.spec.templates.get(task.template_name)
    return () if template is None else template.output_keys


async def _system(manifest: AgentManifest, result: Any, renderer: RenderSandbox) -> str:
    """시스템 자리의 글 — 프레임워크 지시 + promptset ``system``. 없거나 비면 기동을 거절한다.

    빈 지시로 조용히 뜨면 도구 결과를 믿지 말라는 운영자 지시가 모델에 닿지 않는다 (#445).
    이 바인딩은 기본 LLM 루프만 쓰므로 거절의 자리가 여기다 — 커스텀 entrypoint 와 echo 는 이
    경로를 타지 않는다. (배포 검증은 실행기를 알 수 없어 entrypoint 없는 에이전트 전부를 본다.)
    변수 없이 렌더한다: 운영자 지시는 태스크마다 바뀌는 입력이 아니다. 배포 검증은 템플릿 본문을
    읽지 않으므로 빈 렌더는 여기서만 잡힌다.

    프레임워크의 고정 지시 (경계의 뜻) 를 promptset 지시 앞에 붙인다 (#446) — 경계 규칙은 모듈
    작성자의 문구에 맡기지 않는다. 빈 렌더 검사는 붙이기 **전에** promptset 쪽에 한다: 붙인 뒤에
    보면 빈 promptset 이 프레임워크 지시만으로 통과한다.

    Raises:
        AaestroError: MODULE/``MOD_002`` if ``system`` is not declared,
            ``MOD_003`` if it renders empty.
    """
    from aaestro.modules.boundary import FRAMEWORK_INSTRUCTIONS
    from aaestro.modules.compatibility import check_system_template
    from aaestro.modules.promptset import SYSTEM_TEMPLATE

    if result.promptset is None:
        check_system_template(manifest.name, manifest.spec.promptset.ref, ())
    check_system_template(manifest.name, result.promptset.ref, result.promptset.template_names)
    rendered = await renderer.render(result.promptset, SYSTEM_TEMPLATE, {}, agent=manifest.name)
    system = rendered.strip()
    if not system:
        raise AaestroError(
            category=ErrorCategory.MODULE,
            code=ErrorCode.MOD_003,
            message="system template rendered empty",
            agent=manifest.name,
            details={"promptset": result.promptset.ref},
        )
    return f"{FRAMEWORK_INSTRUCTIONS}\n\n{system}"


async def _render(agent: str, result: Any, task: Any, renderer: RenderSandbox) -> str:
    """promptset 으로 태스크 프롬프트를 렌더링한다.

    ``node_id`` 가 없는 direct 요청은 ``default`` 템플릿을 쓴다
    (04 Compatibility Rules 4).
    """
    if result.promptset is None:
        raise AaestroError(
            category=ErrorCategory.MODULE,
            code=ErrorCode.MOD_003,
            message="agent has no promptset to render with",
        )
    return await renderer.render(
        result.promptset, task.template_name, task.input, agent=agent, task_id=task.task_id
    )


def _configure_logging() -> None:
    """Configure structured logging — 기동 판정보다 먼저 불려야 한다."""
    from aaestro.observability.logging import configure

    configure(
        level=os.environ.get(LOG_LEVEL_ENV, "INFO"),
        json_output=os.environ.get(LOG_FORMAT_ENV, "json") == "json",
    )


def _setup_observability() -> Metrics:
    """Expose metrics for this process (logging is configured by ``_configure_logging``).

    메트릭을 노출합니다. 계측 로직이 있어도 여기서 registry 를
    만들어 주입하지 않으면 **런타임에서는 아무 것도 흐르지 않습니다** (#95).

    Returns:
        The process-wide metric registry.
    """
    from aaestro.observability.metrics import Metrics, metrics_port_from_env, start_metrics_server

    metrics = Metrics()
    # registry 를 함께 넘겨야 한다 — 빠뜨리면 prometheus 기본 registry 를
    # 노출하게 되고, 우리가 채우는 것과 **다른 곳**이라 endpoint 가 늘 비어 있다
    start_metrics_server(
        metrics_port_from_env(METRICS_PORT_ENV),
        registry=metrics.registry,
    )
    return metrics


def _bind_identity(manifest: AgentManifest) -> None:
    """표시 이름을 로그 컨텍스트에 싣는다 (#1135) — 메트릭 설정 전이라 그 거절 로그에도 실린다."""
    display_name = manifest.metadata.display_name
    if display_name is not None:
        # asyncio.run 이 컨텍스트를 복사하므로 이후 모든 태스크의 로그가 물려받는다
        structlog.contextvars.bind_contextvars(**{LogField.AGENT_DISPLAY_NAME: display_name})
    else:
        structlog.contextvars.unbind_contextvars(LogField.AGENT_DISPLAY_NAME)


def _publish_identity(manifest: AgentManifest, metrics: Metrics) -> None:
    """``aaestro_agent_info`` 를 세운다 (#1135).

    표시 이름은 사용자가 지은 값이라 다른 메트릭의 라벨이 아니라 이 정보 메트릭에만 둔다.
    """
    display_name = manifest.metadata.display_name or manifest.name
    metrics.gauge("aaestro_agent_info").labels(agent=manifest.name, display_name=display_name).set(
        1
    )


def main() -> None:
    """Run the agent daemon.

    에이전트 데몬을 실행합니다 — manifest 로드 → 실행기 선택 → Control API 서빙.
    """
    # 로깅 설정이 기동 판정 · manifest 로드보다 먼저다 — 뒤에 두면 거절 한 줄이 JSON 이 아니고
    # 마스킹 processor 도 거치지 않는다 (control plane · Memory Service 와 같은 순서).
    # 메트릭 포트는 거절된 뒤에 연다
    _configure_logging()
    # 토큰 판정 (CFG_001) 도 기동 실패다 — 가드 밖이면 traceback 만 남고 어느 설정인지
    # (``details.setting``) 가 사라진다. 값은 메시지 · details 어디에도 싣지 않는다
    with startup_guard(log, "agent startup rejected"):
        serving = _serving_from_env()
        admit_a2a_mode()
    with startup_guard(log, "agent manifest rejected"):
        manifest = load_manifest(Path(os.environ.get(MANIFEST_ENV, DEFAULT_MANIFEST_PATH)))
    _bind_identity(manifest)
    with startup_guard(log, "agent startup rejected"):
        metrics = _setup_observability()
        _publish_identity(manifest, metrics)
    # 가드는 manifest 로드에서 끝나지 않는다 — 모듈 선언 위반 (MOD_003) 은 실행기 조립에서
    # 올라온다. 가드 밖이면 traceback 만 남고 ``details.errors`` (어느 키인지) 가 사라진다
    with startup_guard(log, "agent startup failed"):
        asyncio.run(_run(manifest, metrics, serving))


@dataclass(frozen=True)
class Serving:
    """기동 판정의 결과 — 판정에 쓴 바인드 주소와 토큰을 **그대로** 서빙까지 나른다."""

    token: str | None
    bind_host: str


def _serving_from_env() -> Serving:
    # env 는 여기서 한 번만 읽는다 — 판정과 바인드가 다른 값을 보면 검사가 무의미하다
    bind_host = os.environ.get(BIND_HOST_ENV, DEFAULT_BIND_HOST)
    token = resolve_required_token(
        os.environ, token_env=AGENT_TOKEN_ENV, bind_host=bind_host, component="agentd"
    )
    return Serving(token=token, bind_host=bind_host)


async def _run(manifest: AgentManifest, metrics: Metrics, serving: Serving) -> None:
    """조립과 서빙을 **한 이벤트 루프**에서 — MCP 세션(자식 프로세스·HTTP 스트림)은 연 루프에 산다.

    조립을 따로 ``asyncio.run`` 하면 그 루프가 닫히며 세션이 죽은 채 서빙이 시작된다.
    """
    # 커스텀 실행기의 AgentContext.memory 는 여기 소유다 — 종료 때 닫는다 (#321). 표준 실행기는
    # 자기 조립에서 만들고 binding 으로 닫힌다
    memory = _memory_access(manifest.name) if manifest.spec.entrypoint is not None else None
    try:
        executor = await build_executor(manifest, metrics=metrics, memory=memory)
    except BaseException:
        await _close_memory(memory)
        raise
    # 실행기를 받은 순간부터 세션 정리는 여기 몫이다 — 앱 조립이 실패해도 세션을 남기지 않는다
    app = None
    try:
        from aaestro.agentd.executor import Executor

        app = build_app(
            manifest,
            executor,
            token=serving.token,
            # 광고와 실행이 같은 목록을 봐야 peer 가 부를 수 없는 skill 을 보지 않는다
            tools=getattr(executor, "tool_schemas", ()),
            # 모듈에서 도구를 만드는 표준 실행기만 리로드할 것이 있다. 커스텀 entrypoint 가
            # Executor 를 돌려주더라도 그 배선은 표준 조립과 다를 수 있으므로 리로드하지 않는다
            reload=(
                build_reload(manifest, executor)
                if manifest.spec.entrypoint is None and isinstance(executor, Executor)
                else None
            ),
        )
        log.info(
            "agentd starting",
            agent=manifest.name,
            agent_version=manifest.metadata.version,
            port=CONTROL_PORT,
        )
        # A2A 로 받은 태스크도 Control 태스크와 같은 상한 · 추적 · drain 을 지난다 (#416)
        await _serve(app, manifest, app.state.runtime.run, serving.bind_host, metrics=metrics)
    finally:
        # /v1/drain 없이 신호로 끝나도 진행 중 태스크를 기다린 뒤 정리한다 (02 Base Agent Contract)
        if app is not None:
            await app.state.runtime.drain()
        await _close_wiring(executor, memory=memory, agent=manifest.name)


async def _close_wiring(
    executor: Any, *, memory: MemoryAccess | None = None, agent: str | None = None
) -> None:
    """종료 시 배선이 쥔 연결을 정리한다.

    MCP 세션과 자식 프로세스 — 좀비 금지 (03 Session Management 2). Memory Service 클라이언트 —
    열린 커넥션을 두고 끝내지 않는다 (#321). 커스텀 실행기 (BaseAgent) 의 ``shutdown()`` 은
    진행 중 태스크 drain 뒤 (``_run`` 의 finally) 가장 먼저 부른다
    (#749) — MCP · memory 가 살아 있을 때 정리하게.
    """
    shutdown = getattr(executor, "shutdown", None)
    if shutdown is not None:
        try:
            await shutdown()
        except Exception as err:
            # 아래 MCP · memory 정리는 계속한다 — CancelledError 는 BaseException 이라 전파된다
            log.warning(
                "custom executor shutdown failed",
                agent=agent,
                exc_info=err,
            )
    tools = getattr(getattr(executor, "binding", None), "tools", None)
    mcp = getattr(tools, "mcp", None)
    if mcp is not None:
        await mcp.shutdown()
    await _close_memory(getattr(tools, "memory", None))
    await _close_memory(memory)


async def _close_memory(memory: Any) -> None:
    """memory 클라이언트를 닫는다 — 없거나 닫을 것이 없는 대역이면 넘어간다."""
    close = getattr(memory, "aclose", None)
    if close is not None:
        await close()


@contextlib.contextmanager
def _capture_signals(self: uvicorn.Server) -> Generator[None, None, None]:
    # uvicorn 은 신호로 graceful 종료한 뒤 원래 핸들러로 되돌리고 그 신호를 다시 쏴 프로세스를
    # 죽인다 — ``_run`` 의 finally (실행기 shutdown · MCP · memory 정리) 가 돌지 못한다 (#749).
    # 재발신만 뺀 같은 동작이다. shortcut: uvicorn 내부 (HANDLED_SIGNALS) 에 기대, 올릴 때 확인
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    original = {sig: signal.signal(sig, self.handle_exit) for sig in HANDLED_SIGNALS}
    try:
        yield
    finally:
        for sig, handler in original.items():
            signal.signal(sig, handler)


def _server(config: uvicorn.Config) -> uvicorn.Server:
    server = uvicorn.Server(config)
    server.capture_signals = types.MethodType(_capture_signals, server)  # type: ignore[method-assign]
    return server


async def _serve(
    app: Any,
    manifest: AgentManifest,
    invoke: Callable[[TaskRequest], Awaitable[TaskResult]],
    bind_host: str,
    *,
    metrics: Metrics | None = None,
) -> None:
    """Control API 를 서빙하고, 선언되어 있으면 A2A 도 함께 띄운다.

    03 기동 순서 5단계 — 두 포트는 **별개 서버**다: Control 은 runtime 만,
    A2A 는 allowlist 된 peer 만 접근한다 (02 Network 5).
    """
    from aaestro.agentd.a2a_server import a2a_port, build_a2a_app

    # 거절은 A2A 포트에서 센다 — metrics 를 넘기지 않으면 aaestro_a2a_refusals_total 이 비어 있다
    peer_app = build_a2a_app(manifest, invoke, metrics=metrics)
    port = a2a_port()
    if peer_app is None or port is None:
        config = uvicorn.Config(app, host=bind_host, port=CONTROL_PORT, log_config=None)
        await _server(config).serve()
        return

    await _serve_both(app, peer_app, port, bind_host)


async def _serve_both(control: Any, peer: Any, peer_port: int, bind_host: str) -> None:
    """두 서버를 함께 돌린다 — 하나가 끝나면 다른 하나도 정리한다."""
    servers = [
        _server(uvicorn.Config(control, host=bind_host, port=CONTROL_PORT, log_config=None)),
        _server(uvicorn.Config(peer, host=bind_host, port=peer_port, log_config=None)),
    ]

    async def serve(server: uvicorn.Server) -> None:
        try:
            await server.serve()
        finally:
            # 신호 핸들러는 마지막에 건 서버 하나만 받는다 — 하나가 끝나면 나머지도 내려야 끝난다
            for other in servers:
                other.should_exit = True

    async with asyncio.TaskGroup() as group:
        for server in servers:
            group.create_task(serve(server))


if __name__ == "__main__":
    main()
