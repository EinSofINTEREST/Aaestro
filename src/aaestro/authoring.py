"""Writing graphs and agent manifests — validated before anything touches disk.

UI 가 조립한 결과를 **저장할 통로**와, 저장 전에 **검증할 통로** (#242).
`DeployValidator` 는 있었지만 CLI 전용이었다 — 여기서는 저장된 선언과 초안을 합쳐
같은 배포 검증 전체(`DeployValidator`)를 돌리고, 통과한 것만 쓴다 (01 Contract Validation).

쓰지 않는 것: 모듈(skillset / promptset / memoryset). v0.1 에서 게시된 모듈은
불변이다 (04 Registry 2) — 편집 가능한 것은 그래프와 에이전트 매니페스트뿐이다.
"""

from __future__ import annotations

import contextlib
import dataclasses
import fcntl
import functools
import os
import stat
import tempfile
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Concatenate

import structlog
import yaml
from pydantic import BaseModel

from aaestro.catalog import MODULE_TYPES, Catalog, Listing, Problem, not_found
from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.core.manifest import RESERVED_GLOBAL_GROUP, AgentManifest, GroupManifest, agent_name
from aaestro.core.topology import GraphTopology
from aaestro.core.yamlio import MAX_YAML_BYTES
from aaestro.deploy import Finding, ValidationReport, validate_deployment
from aaestro.materials import Materials, MaterialStore, check_files
from aaestro.modules.decisionset import DecisionsetLoader, LoadedDecisionset
from aaestro.modules.memoryset import LoadedMemoryset, MemorysetLoader
from aaestro.modules.promptset import PromptsetManifest
from aaestro.modules.registry import ModuleRegistry
from aaestro.modules.skillpack import LoadedSkillpack, SkillpackLoader
from aaestro.modules.skillset import SkillsetRequirement, read_requirements
from aaestro.runtime.secret_source import SecretSource

log = structlog.get_logger(__name__)

InUse = Callable[[str, str], bool]
"""``(kind, name)`` 이 지금 배포 중인가 — 배포 lifecycle(#243) 이 채운다. 없으면 항상 False."""

DECLARATION_MODE = 0o644
"""새로 쓰는 선언 파일의 권한 — 다른 uid 로 도는 에이전트 컨테이너도 읽을 수 있어야 한다."""

DECLARATION_LOCK_NAME = ".authoring.lock"
"""그래프 루트의 잠금 파일 — 카탈로그 · 권한 레지스트리가 읽는 ``*.yaml`` 패턴 밖이다 (#824)."""


def _problem_details(problem: Problem) -> dict[str, Any]:
    """카탈로그 문제를 finding details 로 — 경로 · 읽기 실패 사유 · ``{field, problem}`` 목록."""
    details: dict[str, Any] = {"path": problem.path}
    if problem.reason:
        details["reason"] = problem.reason
    if problem.errors:
        details["errors"] = list(problem.errors)
    return details


def _version_tuple(version: str) -> tuple[int, ...]:
    # SemVer 검증은 모델이 이미 했다 — 여기서는 비교만
    return tuple(int(part) for part in version.split("."))


def _serialize(model: BaseModel) -> str:
    """사람이 읽는 YAML — 키 순서 ``apiVersion → kind → metadata → spec`` (07 Manifest YAML)."""
    document = model.model_dump(mode="json", by_alias=True, exclude_none=True)
    text = yaml.safe_dump(document, sort_keys=False, allow_unicode=True)
    # 읽는 쪽 (yamlio) 이 재는 것과 같은 바이트 수 — 블록 스타일 들여쓰기로 JSON 보다 부풀 수 있다.
    # 저장은 됐는데 다시 읽을 수 없는 선언이 남지 않게 쓰기 전에 거절한다 (#784)
    size = len(text.encode("utf-8"))
    if size > MAX_YAML_BYTES:
        raise _rejected(
            "serialized declaration is too large", size_bytes=size, max_bytes=MAX_YAML_BYTES
        )
    return text


def _round_trips[T: BaseModel](model: T, kind: type[T]) -> None:
    """쓰기 **전에** 직렬화 → 파싱이 같은 모델을 내는지 본다 — 안 되면 파일이 생기지 않는다."""
    again = kind.model_validate(yaml.safe_load(_serialize(model)))
    if again != model or _override_keys(again) != _override_keys(model):
        raise AaestroError(
            category=ErrorCategory.INTERNAL,
            code=ErrorCode.INTERNAL_001,
            message="declaration does not survive a serialization round-trip",
            details={"kind": kind.__name__},
        )


def _override_keys(model: BaseModel) -> list[frozenset[str] | None]:
    """노드 model override 가 설정한 키 — 같은 값이라도 키의 유무가 다르면 다른 선언이다."""
    if not isinstance(model, GraphTopology):
        return []
    return [
        frozenset(node.model.model_fields_set) if node.model is not None else None
        for node in model.spec.nodes
    ]


def _rejected(message: str, **details: Any) -> AaestroError:
    return AaestroError(
        category=ErrorCategory.VALIDATION,
        code=ErrorCode.VAL_002,
        message=message,
        details=details,
    )


def _version_conflict(kind: str, name: str, *, existing: str, proposed: str) -> AaestroError:
    """내용이 바뀌면 버전이 올라야 한다 (02 Manifest Rules 2 / 04 Graph Rules)."""
    return AaestroError(
        category=ErrorCategory.MODULE,
        code=ErrorCode.MOD_002,
        message=f"{kind} changed without a version bump",
        details={"kind": kind, "name": name, "existing": existing, "proposed": proposed},
    )


def _serialized[**P, R](
    method: Callable[Concatenate[Author, P], R],
) -> Callable[Concatenate[Author, P], R]:
    """조회부터 쓰기까지를 선언 저장소 잠금 안에서 — 잠금을 쥔 메서드끼리 서로 부르지 않는다."""

    @functools.wraps(method)
    def locked(self: Author, /, *args: P.args, **kwargs: P.kwargs) -> R:
        with self._locked() as held:
            assert held  # noqa: S101 — 기다리는 잠금은 잡은 뒤에만 돌아온다
            return method(self, *args, **kwargs)

    return locked


def _key_taken() -> AaestroError:
    """발급한 키가 이미 쓰였다 — 다시 부르면 새 키다. 키 값은 싣지 않는다."""
    return AaestroError(
        category=ErrorCategory.STORAGE,
        code=ErrorCode.STOR_003,
        message="issued declaration key is already taken",
        retryable=True,
    )


def _lock_failed(err: OSError) -> AaestroError:
    """잠금을 못 얻으면 잠금 없이 쓰지 않고 선언 저장소 오류로 — 종류 이름만 싣는다 (경로 없음)."""
    return AaestroError(
        category=ErrorCategory.STORAGE,
        code=ErrorCode.STOR_003,
        message="declaration store lock failed",
        details={"cause": type(err).__name__},
    )


@dataclass(frozen=True)
class Author:
    """Validates and writes graphs and agent manifests.

    그래프와 매니페스트를 검증하고 씁니다. 읽기는 `Catalog` 가, 쓰기는 여기가 —
    한 파일이 두 곳에서 쓰이면 한쪽이 다른 쪽의 규칙을 모른다.

    Attributes:
        catalog: What is already declared — 검증의 바탕이자 쓰기의 대상.
        a2a_port_range: The runtime's allocatable range, for the port check.
        in_use: Whether a declaration is currently deployed (#243). 배포 중인
            것을 지우거나 덮어쓰면 실행 중 run 의 계약이 발밑에서 바뀐다.
        materials: Where build materials live (#264). 없으면 재료 표면을 열지 않는다 —
            선언만 다루는 조립에서는 커스텀 이미지를 굽지 않기 때문이다.
        providers: Egress proxy upstream names (#358). None 이면 프록시가 없다 —
            모델 provider 는 알려진 논리 호스트인지만 본다.
        state_artifacts: Whether a state-compaction artifact store is configured (#371).
            없으면 `summarize` 압축을 선언한 그래프가 검증에서 거절된다.
        durable_checkpointer: Whether `orchestrator.checkpointer` outlives the process (#1001).
            아니면 `approval` 노드를 선언한 그래프가 검증에서 거절된다.
        host_cpu_cores: Host CPU ceiling (#646). None 이면 호스트 합계를 검사하지 않는다.
        host_memory_bytes: Host memory ceiling (#646).
        decision_providers: Configured decision provider name to its locales (#593). 비어 있으면
            `spec.decision` 을 선언한 에이전트가 검증에서 거절된다 — 설정에 없는 provider 다.
        secrets: The secret source launches read (#893) — 기동과 같은 원천 · 계획을 본다.
            None 이면 group · global 목록만 본다 (원천 없는 사전 검증).
        secrets_lenient: Skip the env_allowlist check with a warning when the source cannot be
            read at OS level (CLI 전용, 서버 배포 검증은 쓰지 않는다). 소유자 판정은
            원천이 표지를 떼면 실패로 남는다.
        visible: Which saved declarations a user's validation sees (#1108) — ``(kind, key)``.
            None 이면 전부 (운영자). 사용자의 검증은 자기 에이전트 · 그래프와 멤버 그룹의
            문제만 보고 채널은 보지 않는다 — 남의 선언이 finding 으로 새지 않게.
        user_owned: Agent name to whether a regular user owns it (#1108). 배포 검증
            (``deploying=True``) 에서만 쓴다 — secrets 의 global 스코프를 닫는다.
        external_approved: (agent, fingerprint) to the operator's approval of its outside
            reach (#1108). 배포 검증에서만 본다 — 승인은 저장된 선언에만 줄 수 있으므로
            저장 · 초안 검증이 이것으로 막히면 승인할 선언을 만들 길이 없다.
    """

    catalog: Catalog
    a2a_port_range: tuple[int, int] | None = None
    in_use: InUse | None = None
    materials: MaterialStore | None = None
    providers: frozenset[str] | None = None
    state_artifacts: bool = False
    durable_checkpointer: bool = True
    host_cpu_cores: float | None = None
    host_memory_bytes: int | None = None
    decision_providers: Mapping[str, frozenset[str]] = field(default_factory=dict)
    secrets: SecretSource | None = None
    secrets_lenient: bool = False
    visible: Callable[[str, str], bool] | None = None
    user_owned: Callable[[str], bool] | None = None
    external_approved: Callable[[str, str], bool] | None = None

    # --- 검증 ----------------------------------------------------------------

    def validate(
        self,
        *,
        graphs: Sequence[GraphTopology] = (),
        agents: Sequence[AgentManifest] = (),
        replacing: Path | Sequence[Path] | None = None,
        with_saved_graphs: bool = True,
        deploying: bool = False,
    ) -> ValidationReport:
        """Validate drafts together with everything already saved.

        초안을 **저장된 것과 함께** 검증합니다 — 초안 그래프가 기존 에이전트를
        참조하는 것이 일반적이고, 초안 에이전트는 기존 그래프를 깨뜨릴 수 있습니다.
        같은 이름의 초안은 저장된 것을 덮습니다.

        ``with_saved_graphs=False`` 면 **주어진 그래프만** 검증한다 — CLI 의 `deploy` /
        `validate` 는 지목한 그래프만 판정해 왔다. 다만 에이전트/그룹/모듈 검사는
        저장소 전체를 본다 (그 검사들은 애초에 그래프 단위가 아니다).

        읽지 못한 선언은 검증에서 빠진 것이지 통과한 것이 아니다 — finding 으로 합친다.
        단 ``replacing`` 경로의 문제는 뺀다: 그 파일은 이번 저장이 덮어쓰는 것이라,
        깨진 파일을 고치는 저장이 그 파일 때문에 거절되면 고칠 길이 없다.

        ``deploying=True`` 일 때만 빌드 재료 유무를 본다 (#436) — 재료는 저장된 선언 버전에만
        올릴 수 있어서, 저장 · 초안 검증이 재료를 요구하면 새 에이전트를 저장할 길이 없다.
        """
        saved_agents, saved_groups = self.catalog.agents(), self.catalog.groups()
        saved_graphs, saved_channels = self.catalog.graphs(), self.catalog.channels()
        capacity = None
        if self.visible is not None:
            # 합계 검사 (포트 · quota) 는 숨긴 에이전트까지 센다 — 운영자 배포가 같은 합계를 본다
            capacity = {**saved_agents.items, **{m.name: m for m in agents}}
            saved_agents = saved_agents.only("agent", self.visible)
            saved_graphs = saved_graphs.only("graph", self.visible)
            # 그룹은 멤버 그룹만 — 비멤버 그룹의 선언 · 결함이 finding 으로 새지 않게. 예약 그룹
            # global 은 남긴다: 모든 에이전트가 속하고 global secrets · quota 검사가 그 선언을
            # 읽는다. 채널은 운영자 자산이다
            groups = saved_groups.only("group", self.visible)
            reserved = saved_groups.items.get(RESERVED_GLOBAL_GROUP)
            global_item = {} if reserved is None else {RESERVED_GLOBAL_GROUP: reserved}
            saved_groups = Listing(items={**global_item, **groups.items}, problems=groups.problems)
            saved_channels = Listing()
        manifests = {**saved_agents.items, **{m.name: m for m in agents}}
        published = self.catalog.module_refs()
        promptsets, unloadable = self._promptsets(manifests.values(), published)
        drafted = {g.metadata.name for g in graphs}
        others = saved_graphs.items.items() if with_saved_graphs else ()
        topologies = [*graphs, *(g for n, g in others if n not in drafted)]
        memorysets, unreadable = self._memorysets(
            manifests.values(), saved_groups.items.values(), topologies, published
        )
        unloadable.extend(unreadable)
        decisionsets, unreadable = self._decisionsets(
            manifests.values(), memorysets.values(), published
        )
        unloadable.extend(unreadable)
        skillpacks, unreadable = self._skillpacks(manifests.values(), published)
        unloadable.extend(unreadable)
        requirements, unreadable = self._skillset_requirements(manifests.values(), published)
        unloadable.extend(unreadable)

        report = validate_deployment(
            topologies,
            channels=saved_channels.items,
            # 읽지 못한 선언도 "있는" 이름이다 — 그 결함은 카탈로그 finding 이 말한다 (#472)
            graph_names={
                *saved_graphs.items,
                *drafted,
                *(Path(p.path).stem for p in saved_graphs.problems),
            },
            agent_names={
                *manifests,
                *(Path(p.path).parent.name for p in saved_agents.problems),
            },
            manifests=manifests,
            capacity_manifests=capacity,
            groups=saved_groups.items,
            resolvable_refs=published,
            promptsets=promptsets,
            memorysets=memorysets,
            decisionsets=decisionsets,
            skillpacks=skillpacks,
            decision_providers=self.decision_providers,
            skillset_requirements=requirements,
            built_agents=self._built_agents(manifests) if deploying else None,
            secrets=self.secrets,
            secrets_lenient=self.secrets_lenient,
            a2a_port_range=self.a2a_port_range,
            providers=self.providers,
            state_artifacts=self.state_artifacts,
            durable_checkpointer=self.durable_checkpointer,
            # 저장 · 초안 검증은 그대로 둔다 (#1108) — 사용자 규칙은 배포에서 거절한다
            user_owned=self.user_owned if deploying else None,
            external_approved=self.external_approved if deploying else None,
            host_cpu_cores=self.host_cpu_cores,
            host_memory_bytes=self.host_memory_bytes,
        )
        # 저장된 그래프의 문제는 저장된 그래프를 검증할 때만 — 그래프 하나를 지목한
        # CLI 검증이 무관한 깨진 그래프 때문에 실패하면 docstring 과 어긋난다.
        # 에이전트/그룹/모듈은 그 검사들이 애초에 저장소 전체를 보므로 늘 포함한다
        problems = [
            *saved_agents.problems,
            *saved_groups.problems,
            *saved_channels.problems,
            *(saved_graphs.problems if with_saved_graphs else ()),
            *(p for t in MODULE_TYPES for p in self.catalog.modules(t).problems),
        ]
        targets = (
            set()
            if replacing is None
            else {str(p) for p in ([replacing] if isinstance(replacing, Path) else replacing)}
        )
        broken = [
            Finding(
                check="catalog",
                code=ErrorCode(p.code),
                message=p.message,
                details=_problem_details(p),
            )
            for p in problems
            if p.path not in targets
        ]
        final = ValidationReport(
            findings=(*broken, *unloadable, *report.findings), warnings=report.warnings
        )
        # validate_deployment 는 카탈로그 문제를 모르므로 통과 · 실패는 최종 판정이 난 여기서 말한다
        if final.ok:
            log.info("graph and agent checks passed", graphs=len(topologies))
        else:
            log.error(
                "deployment validation failed",
                graphs=len(topologies),
                failures=len(final.findings),
            )
        return final

    # --- 그래프 ---------------------------------------------------------------

    def _promptsets(
        self, manifests: Iterable[AgentManifest], published: frozenset[str]
    ) -> tuple[dict[str, PromptsetManifest], list[Finding]]:
        """검증 대상 에이전트들이 선언한 promptset 을 ref 로 모은다 (#260).

        **읽지 못한 것은 finding 으로 남긴다.** 조용히 건너뛰면 노드↔템플릿 검사가
        그 에이전트에 대해 아무 것도 보지 못한 채로 통과한다 — 검사가 있다는 사실만
        남고 실제로는 꺼져 있는 상태가 된다.

        **게시된 ref 만** 읽는다 — 해석 실패는 모듈 ref 검사의 `MOD_001` 이, 깨진 문서는 catalog 가
        이미 보고하므로 여기서 다시 내면 한 결함이 finding 여럿이 된다 (#472).
        """
        found: dict[str, PromptsetManifest] = {}
        problems: list[Finding] = []
        for manifest in manifests:
            ref = manifest.spec.promptset.ref
            if ref in found or ref not in published:
                continue
            try:
                found[ref] = self.catalog.promptset(ref)
            except AaestroError as err:
                problems.append(
                    Finding(
                        check="node_templates",
                        code=ErrorCode(err.code),
                        message=f"promptset could not be loaded: {err.message}",
                        details={"agent": manifest.name, "module_ref": ref},
                    )
                )
        return found, problems

    def _skillset_requirements(
        self, manifests: Iterable[AgentManifest], published: frozenset[str]
    ) -> tuple[dict[str, tuple[SkillsetRequirement, ...]], list[Finding]]:
        """선언된 skillset 의 ``requirements.txt`` 를 ref 로 모은다 (#436).

        게시된 ref 만 읽고, 읽지 못한 것은 finding 으로 남긴다 — `_promptsets` 와 같은 이유.
        """
        registry = ModuleRegistry(self.catalog.roots)
        found: dict[str, tuple[SkillsetRequirement, ...]] = {}
        problems: list[Finding] = []
        for manifest in manifests:
            for ref in (s.ref for s in manifest.spec.skillsets):
                if ref in found or ref not in published:
                    continue
                try:
                    found[ref] = read_requirements(registry.resolve(ref), ref)
                except AaestroError as err:
                    found[ref] = ()
                    problems.append(
                        Finding(
                            check="skillset_requirements",
                            code=ErrorCode(err.code),
                            message=f"skillset requirements could not be read: {err.message}",
                            details={"agent": manifest.name, "skillset": ref},
                        )
                    )
        return found, problems

    def _built_agents(self, manifests: Mapping[str, AgentManifest]) -> frozenset[str]:
        """빌드 재료가 있는 에이전트 (#436) — 재료 저장소가 없으면 굽지 못하니 없다 (#1019)."""
        if self.materials is None:
            return frozenset()
        return frozenset(
            name
            for name, manifest in manifests.items()
            if (found := self.materials.get(name, manifest.metadata.version)) and found.files
        )

    def _memorysets(
        self,
        manifests: Iterable[AgentManifest],
        groups: Iterable[GroupManifest],
        topologies: Iterable[GraphTopology],
        published: frozenset[str],
    ) -> tuple[dict[str, LoadedMemoryset], list[Finding]]:
        """부착된 memoryset 을 ref 로 모은다 (#467).

        **게시된 ref 만** 읽는다 — 해석 실패는 배포 검증의 `MOD_001` 이, 깨진 문서는 catalog 가
        보고하므로 여기서 다시 내면 한 결함이 finding 여럿이 된다. 게시됐는데도 읽지 못한 것
        (catalog 와 loader 의 판정이 갈린 경우) 은 조용히 건너뛰면 부착 검사가 그 ref 에 대해
        꺼진 채 통과하므로 부착 주체와 함께 finding 으로 남긴다.
        """
        owned = [
            *((m.spec.memory.spaces, {"agent": m.name}) for m in manifests),
            *((g.spec.memory.spaces, {"group": g.metadata.name}) for g in groups),
            *((t.spec.memory.spaces, {"graph": t.metadata.name}) for t in topologies),
        ]
        loader = MemorysetLoader(ModuleRegistry(self.catalog.roots))
        found: dict[str, LoadedMemoryset] = {}
        problems: list[Finding] = []
        for spaces, owner in owned:
            for space in spaces:
                ref = space.ref
                if ref in found or ref not in published:
                    continue
                try:
                    found[ref] = loader.load(ref)
                except AaestroError as err:
                    problems.append(
                        Finding(
                            check="memory_attachments",
                            code=ErrorCode(err.code),
                            message=f"memoryset could not be loaded: {err.message}",
                            details={**owner, "module_ref": ref},
                        )
                    )
        return found, problems

    def _decisionsets(
        self,
        manifests: Iterable[AgentManifest],
        memorysets: Iterable[LoadedMemoryset],
        published: frozenset[str],
    ) -> tuple[dict[str, LoadedDecisionset], list[Finding]]:
        """에이전트가 붙인 decisionset 과 memoryset curation 질문의 decisionset 을 ref 로 모은다.

        (#593 · #1223) — `_memorysets` 와 같은 규칙.
        """
        owned: list[tuple[str, str, dict[str, str]]] = [
            (item.ref, "decision", {"agent": manifest.name})
            for manifest in manifests
            if manifest.spec.decision is not None
            for item in manifest.spec.decision.sets
        ]
        owned.extend(
            (m.manifest.spec.curation.decisionset_ref, "memory_attachments", {"memoryset": m.ref})
            for m in memorysets
            if m.manifest.spec.curation is not None
        )
        loader = DecisionsetLoader(ModuleRegistry(self.catalog.roots))
        found: dict[str, LoadedDecisionset] = {}
        problems: list[Finding] = []
        for ref, check, owner in owned:
            if ref in found or ref not in published:
                continue
            try:
                found[ref] = loader.load(ref)
            except AaestroError as err:
                problems.append(
                    Finding(
                        check=check,
                        code=ErrorCode(err.code),
                        message=f"decisionset could not be loaded: {err.message}",
                        details={**owner, "module_ref": ref},
                    )
                )
        return found, problems

    def _skillpacks(
        self, manifests: Iterable[AgentManifest], published: frozenset[str]
    ) -> tuple[dict[str, LoadedSkillpack], list[Finding]]:
        """에이전트가 붙인 skillpack 을 ref 로 모은다 (#1025) — `_decisionsets` 와 같은 규칙."""
        loader = SkillpackLoader(ModuleRegistry(self.catalog.roots))
        found: dict[str, LoadedSkillpack] = {}
        problems: list[Finding] = []
        for manifest in manifests:
            for item in manifest.spec.skillpacks:
                ref = item.ref
                if ref in found or ref not in published:
                    continue
                try:
                    found[ref] = loader.load(ref)
                except AaestroError as err:
                    problems.append(
                        Finding(
                            check="module_refs",
                            code=ErrorCode(err.code),
                            message=f"skillpack could not be loaded: {err.message}",
                            details={"agent": manifest.name, "module_ref": ref},
                        )
                    )
        return found, problems

    @_serialized
    def save_graph(
        self,
        name: str,
        topology: GraphTopology,
        *,
        revive: bool = False,
        admit: Callable[[], None] | None = None,
    ) -> Path:
        """Validate and write one graph.

        검증을 통과한 그래프만 씁니다. 경로의 이름과 선언의 이름이 같아야 합니다 —
        카탈로그에서 **위치가 정체성**이기 때문입니다. ``revive`` 는 지운 키를 다시 써도 된다는
        허가입니다 — 판정 (소유자) 은 라우트가 하고, 그 사이 파일이 생겼으면 일반 갱신입니다.
        ``admit`` 은 되살려 선언이 하나 늘 때만 잠금 안에서 부른다 — 상한 검사 (#1109).
        """
        if topology.metadata.name != name:
            raise _rejected(
                "graph name in the path does not match the declaration",
                path_name=name,
                declared=topology.metadata.name,
            )
        if not revive:
            self._require_saved("graph", name, self._graph_path(name))
        elif admit is not None and not self._graph_path(name).is_file():
            admit()
        existing = self._existing(name, self.catalog.graph)
        if existing == topology:
            return self._graph_path(name)  # 멱등 — 같은 것을 다시 쓰지 않는다
        if existing is not None:
            self._require_bump("graph", name, existing.metadata.version, topology.metadata.version)
        self._refuse_if_in_use("graph", name)
        self._require_ok(self.validate(graphs=[topology], replacing=self._graph_path(name)))
        _round_trips(topology, GraphTopology)
        return self._write(self._graph_path(name), topology)

    @_serialized
    def save_all(
        self,
        *,
        graphs: Mapping[str, GraphTopology] | None = None,
        agents: Mapping[str, AgentManifest] | None = None,
    ) -> list[Path]:
        """Validate a set of declarations together and commit them together.

        여러 선언을 **함께** 검증하고 **함께** 씁니다. 에이전트를 0.2.0 으로 올리면서
        그것을 참조하는 그래프도 함께 올려야 할 때, 둘을 따로 저장하면 어느 순서로도
        통과하지 못한다 — 그래프가 먼저면 없는 버전을 가리키고, 에이전트가 먼저면
        저장된 그래프의 ref 가 깨진다. 함께 검증하면 둘 다 통과한다.

        커밋은 전부 아니면 전무다: 쓰기 전 원본을 스냅샷하고, 하나라도 실패하면
        되돌린다. 원자적 파일 교체는 개별 `_write` 가, 묶음의 원자성은 스냅샷이 맡는다.
        """
        graphs = graphs or {}
        agents = agents or {}
        for name, topology in graphs.items():
            if topology.metadata.name != name:
                raise _rejected(
                    "graph name in the path does not match the declaration",
                    path_name=name,
                    declared=topology.metadata.name,
                )
        for name, manifest in agents.items():
            if manifest.name != name:
                raise _rejected(
                    "agent name in the path does not match the declaration",
                    path_name=name,
                    declared=manifest.name,
                )
        # 갱신 전용 — 새 키는 만들기 라우트가 발급하고 (#1133) 지운 키도 되살리지 않는다 (#1107)
        for name in graphs:
            self._require_saved("graph", name, self._graph_path(name))
        for name in agents:
            self._require_saved("agent", name, self._agent_path(name))

        targets: dict[Path, BaseModel] = {}
        for name, topology in graphs.items():
            existing = self._existing(name, self.catalog.graph)
            if existing == topology:
                continue
            if existing is not None:
                self._require_bump(
                    "graph", name, existing.metadata.version, topology.metadata.version
                )
            self._refuse_if_in_use("graph", name)
            _round_trips(topology, GraphTopology)
            targets[self._graph_path(name)] = topology
        for name, manifest in agents.items():
            existing_agent = self._existing(name, self.catalog.agent)
            if existing_agent == manifest:
                continue
            if existing_agent is not None:
                self._require_bump(
                    "agent", name, existing_agent.metadata.version, manifest.metadata.version
                )
            self._refuse_if_in_use("agent", name)
            _round_trips(manifest, AgentManifest)
            targets[self._agent_path(name)] = manifest
        if not targets:
            return []

        self._require_ok(
            self.validate(
                graphs=list(graphs.values()), agents=list(agents.values()), replacing=list(targets)
            )
        )
        self._refuse_if_hidden_graphs_break(
            [m for m in targets.values() if isinstance(m, AgentManifest)]
        )

        snapshots = {path: (path.read_bytes() if path.is_file() else None) for path in targets}
        written: list[Path] = []
        try:
            for path, model in targets.items():
                written.append(self._write(path, model))
        except BaseException:
            for path, before in snapshots.items():
                if before is None:
                    with contextlib.suppress(FileNotFoundError):
                        path.unlink()
                else:
                    path.write_bytes(before)
            raise
        return written

    @_serialized
    def delete_graph(self, name: str) -> None:
        path = self._graph_path(name)
        if not path.is_file():
            raise not_found("graph", name)
        self._refuse_if_channel_targets("graph", name)
        self._refuse_if_in_use("graph", name)
        path.unlink()

    @_serialized
    def create_graph(
        self, topology: GraphTopology, *, admit: Callable[[], None] | None = None
    ) -> Path:
        """Validate and write a graph under a fresh server-issued key (#1133).

        키는 만들기 라우트가 발급해 ``metadata.name`` 에 넣어 온다. 이미 있는 키면 덮지 않는다.
        ``admit`` 은 잠금 안에서 쓰기 전에 부른다 — 선언 수 상한 (#1109) 을 세고 쓰는 사이에
        다른 저장이 끼지 않게.
        """
        path = self._graph_path(topology.metadata.name)
        self._refuse_if_saved(path)
        if admit is not None:
            admit()
        self._require_ok(self.validate(graphs=[topology]))
        _round_trips(topology, GraphTopology)
        return self._write(path, topology, exclusive=True)

    # --- 에이전트 -----------------------------------------------------------

    @_serialized
    def create_agent(
        self, manifest: AgentManifest, *, admit: Callable[[], None] | None = None
    ) -> Path:
        """Validate and write an agent manifest under a fresh server-issued key (#1133).

        ``admit`` 은 ``create_graph`` 와 같다.
        """
        path = self._agent_path(manifest.name)
        self._refuse_if_saved(path)
        if admit is not None:
            admit()
        self._require_ok(self.validate(agents=[manifest]))
        _round_trips(manifest, AgentManifest)
        return self._write(path, manifest, exclusive=True)

    @_serialized
    def save_agent(
        self,
        name: str,
        manifest: AgentManifest,
        *,
        revive: bool = False,
        admit: Callable[[], None] | None = None,
    ) -> Path:
        """Validate and write one agent manifest.

        에이전트 자체의 계약(모듈 ref / 그룹 / env_allowlist / quota)과, 이 에이전트를
        참조하는 **모든 저장된 그래프**가 여전히 통과하는지를 함께 봅니다.
        ``revive`` · ``admit`` 은 ``save_graph`` 와 같습니다.
        """
        if manifest.name != name:
            raise _rejected(
                "agent name in the path does not match the declaration",
                path_name=name,
                declared=manifest.name,
            )
        if not revive:
            self._require_saved("agent", name, self._agent_path(name))
        elif admit is not None and not self._agent_path(name).is_file():
            admit()
        existing = self._existing(name, self.catalog.agent)
        if existing == manifest:
            return self._agent_path(name)
        if existing is not None:
            self._require_bump("agent", name, existing.metadata.version, manifest.metadata.version)
        self._refuse_if_in_use("agent", name)
        self._require_ok(self.validate(agents=[manifest], replacing=self._agent_path(name)))
        self._refuse_if_hidden_graphs_break([manifest])
        _round_trips(manifest, AgentManifest)
        return self._write(self._agent_path(name), manifest)

    def _refuse_if_hidden_graphs_break(self, manifests: list[AgentManifest]) -> None:
        """사용자에게 숨긴 그래프가 바꾸는 에이전트를 참조하면 운영자 시야로 다시 본다 (#1183).

        사용자 검증은 숨긴 그래프를 보지 않으므로 운영자 그래프가 깨져도 통과한다. 저장 전에
        통과하던 숨긴 그래프가 저장 뒤 (묶음 전체를 반영한 상태) 실패할 때만 거절한다 — 이미
        깨져 있던 그래프는 사용자가 고칠 수 없다. 거절에는 그래프 이름 · 개수 · 상세를 싣지
        않는다. 단건 · 일괄 저장이 함께 쓴다.
        """
        if self.visible is None or not manifests:
            return
        names = {m.name for m in manifests}
        hidden = [
            graph
            for key, graph in self.catalog.graphs().items.items()
            if not self.visible("graph", key)
            and any(n.agent is not None and agent_name(n.agent) in names for n in graph.spec.nodes)
        ]
        if not hidden:
            return
        operator = dataclasses.replace(self, visible=None)
        paths = [self._agent_path(name) for name in names]

        def failing(agents: list[AgentManifest]) -> set[str]:
            # 운영자 검증은 저장소 전체의 결함도 싣는다 — 그래프 없이 돌린 같은 상태의 결과를
            # 빼서 그 그래프 탓인 finding 만 센다 (같은 상태끼리라 버전이 든 문구도 같다)
            def run(graphs: list[GraphTopology]) -> list[Finding]:
                report = operator.validate(
                    graphs=graphs, agents=agents, replacing=paths, with_saved_graphs=False
                )
                return list(report.findings)

            baseline = run([])
            return {g.metadata.name for g in hidden if any(f not in baseline for f in run([g]))}

        if failing(manifests) - failing([]):
            raise _rejected("agent change would break graphs that use it", agents=sorted(names))

    @_serialized
    def delete_agent(self, name: str) -> list[str]:
        path = self._agent_path(name)
        if not path.is_file():
            raise not_found("agent", name)
        referenced_by = sorted(
            graph_name
            for graph_name, graph in self.catalog.graphs().items.items()
            if any(
                node.agent is not None and agent_name(node.agent) == name
                for node in graph.spec.nodes
            )
        )
        if referenced_by:
            # 참조를 남긴 채 지우면 그 그래프는 다음 검증에서야 깨진다 — 지금 막는다.
            # 사용자에게는 자기 그래프 키만 알린다 (#1108) — 보이는 것이 없으면 필드째 빼서
            # 남의 그래프가 있다는 사실도 빈 목록으로 새지 않게 (#1183)
            shown = [g for g in referenced_by if self.visible is None or self.visible("graph", g)]
            listed = {"referenced_by": shown} if shown else {}
            raise _rejected(
                "agent is referenced by graphs and cannot be deleted", agent=name, **listed
            )
        self._refuse_if_channel_targets("agent", name)
        self._refuse_if_in_use("agent", name)
        path.unlink()
        return self._clear_agent_directory(path.parent, name)

    def _clear_agent_directory(self, directory: Path, agent: str) -> list[str]:
        """선언을 지운 뒤 남은 것 — 빈 디렉토리는 지우고, 사람이 둔 것은 남겨 알린다 (#258).

        빌드 재료는 재료 스토어에 산다 (#264) — 프레임워크가 이 디렉토리에 쓰는 것은 매니페스트
        하나뿐이다. 그래서 비었으면 지우는 것이 "삭제됐다" 는 응답과 맞고, 남은 것은 프레임워크가
        만들지 않았으므로 지우지 않는다. 조용히 두지도 않는다: 같은 이름으로 다시 만들면 되살아난다.

        지우는 것은 **진짜 빈 디렉토리**뿐이다 — 심볼릭 링크는 따라가지도, 지우지도 않고 남은 것으로
        보고한다 (디렉토리를 가리키는 링크에 ``rmdir`` 을 걸면 매니페스트를 지운 뒤에 터진다).
        """
        retained: list[str] = []
        for parent, directories, files in os.walk(directory, topdown=False):
            here = Path(parent)
            retained += [str((here / name).relative_to(directory)) for name in files]
            for name in directories:
                child = here / name
                if child.is_symlink():
                    retained.append(str(child.relative_to(directory)))
                elif not any(child.iterdir()):
                    child.rmdir()  # 아래에서부터 — 비게 된 하위 디렉토리도 남기지 않는다
        if retained:
            log.warning("agent directory kept — it holds files aaestro did not write",
                        agent=agent, retained=sorted(retained))  # fmt: skip
            return sorted(retained)
        directory.rmdir()
        return []

    def declarations_locked(self) -> contextlib.AbstractContextManager[bool]:
        """Try the declaration store lock without waiting.

        배포가 선언을 읽어 기록을 남길 때까지 저장을 막는다 (#849). 잡았으면 ``True`` 를 내고
        블록 끝에서 놓는다. 다른 쪽이 쥐고 있으면 기다리지 않고 ``False`` — async 호출자가
        이벤트 루프를 세우지 않고 다시 시도하게.
        """
        return self._locked(wait=False)

    # --- 내부 ---------------------------------------------------------------

    @contextlib.contextmanager
    def _locked(self, *, wait: bool = True) -> Iterator[bool]:
        """선언 저장소 하나에 배타 ``flock`` — 다른 프로세스 · 스레드의 저장과 직렬화 (#824).

        확인 (버전 bump · 배포 중) 과 쓰기 사이에 다른 저장이 끼면 둘 다 확인을 지나 나중 쓰기가
        앞 쓰기를 덮는다. 잠금은 열린 파일 설명 단위라 호출마다 새로 열면 같은 프로세스의 스레드와도
        배타다. ``save_all`` 이 여러 파일을 함께 쓰므로 이름별이 아니라 루트 하나다 — 교착이 없다.
        그래프 루트에 두는 것은 에이전트 디렉토리가 삭제로 지워지기 때문이다.

        블로킹 대기라 async 라우트는 ``asyncio.to_thread`` 로 부른다 (#848).
        """
        root = self.catalog.roots.graphs
        try:
            root.mkdir(parents=True, exist_ok=True)
            fd = os.open(
                root / DECLARATION_LOCK_NAME,
                os.O_RDONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC,
                DECLARATION_MODE,
            )
        except OSError as err:
            raise _lock_failed(err) from err
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                yield False  # wait=False 에서만 — 다른 쪽이 쥐고 있다
                return
            except OSError as err:
                raise _lock_failed(err) from err
            yield True
        finally:
            os.close(fd)  # 닫으면 잠금도 풀린다

    def _graph_path(self, name: str) -> Path:
        # 경로 규칙은 카탈로그 한 곳에 있다 — 읽기와 쓰기·삭제가 같은 검사를 지난다 (#273)
        return self.catalog.graph_path(name)

    def _agent_path(self, name: str) -> Path:
        return self.catalog.agent_path(name)

    def _existing[T: BaseModel](self, name: str, read: Callable[[str], T]) -> T | None:
        """저장된 같은 이름 — 없으면 None.

        읽을 수는 있는데 깨져 있으면 **덮어쓰기를 허용**한다: 버전을 비교할 대상이
        없고, 깨진 파일을 고치는 길이 API 에 있어야 한다. 깨진 사실은 카탈로그가
        이미 `problems` 로 보고하고 있다.
        """
        try:
            return read(name)
        except AaestroError:
            return None

    @staticmethod
    def _require_saved(kind: str, name: str, path: Path) -> None:
        # 깨진 파일도 "있는" 키다 — 고치는 길은 PUT 에 남는다
        if not path.is_file():
            raise not_found(kind, name)

    @staticmethod
    def _refuse_if_saved(path: Path) -> None:
        if path.exists():
            raise _key_taken()

    @staticmethod
    def _require_bump(kind: str, name: str, existing: str, proposed: str) -> None:
        if _version_tuple(proposed) <= _version_tuple(existing):
            raise _version_conflict(kind, name, existing=existing, proposed=proposed)

    # --- 빌드 재료 (#264) ------------------------------------------------------

    def _store(self) -> MaterialStore:
        if self.materials is None:
            raise AaestroError(
                category=ErrorCategory.CONFIG,
                code=ErrorCode.CFG_001,
                message="this control plane has no material store configured",
            )
        return self.materials

    def read_materials(self, name: str) -> Materials:
        """Read the materials declared for an agent's **current** version.

        저장된 매니페스트의 버전을 키로 읽는다 — 재료는 선언과 한 몸이라 버전이 다르면
        다른 재료다. 없으면 빈 집합을 돌려준다: "아직 넣지 않았다" 는 오류가 아니다.
        """
        manifest = self.catalog.agent(name)
        version = manifest.metadata.version
        found = self._store().get(name, version)
        return found or Materials(agent=name, version=version, files={})

    @_serialized
    def save_materials(self, name: str, files: Mapping[str, str]) -> Materials:
        """Validate and store one agent version's build materials.

        선언과 같은 두 규칙을 따른다: **버전이 같으면 내용도 같아야** 하고 (04 Registry 2
        Immutability), 배포 중인 에이전트의 재료는 바꾸지 못한다. 재료가 바뀌면 그 버전으로
        구운 이미지와 어긋나므로, 무엇이 도는지 알 수 없게 된다.

        불변성은 재료 스토어의 원자적 생성이 지킨다 — 프로세스 사이의 동시 저장도 하나만 이긴다
        (#798). 배포 중 확인은 다른 저장소 (배포 기록 · 진행 중 run) 를 보므로 그 원자성 밖이라,
        확인부터 쓰기까지를 선언 저장소 잠금 안에서 한다 — 배포도 이미지 검사부터 기록까지 같은
        잠금을 쥐므로 (#849), 첫 저장이 검사와 기록 사이에 끼어 굽지 않은 태그로 뜨지 않는다.

        Raises:
            AaestroError: VALIDATION/``VAL_002`` 경로·크기 규칙 위반,
                MODULE/``MOD_002`` 같은 버전에 다른 내용,
                NOT_FOUND/``NF_001`` 선언되지 않은 에이전트.
        """
        manifest = self.catalog.agent(name)
        version = manifest.metadata.version
        checked = check_files(files)
        existing = self._store().get(name, version)
        if existing is None:
            self._refuse_if_in_use("agent", name)
            # 확인과 쓰기를 저장소의 원자적 생성 하나로 — 다른 프로세스가 사이에 같은 버전을
            # 넣었으면 지고, 이긴 쪽의 기록으로 아래 불변성 판정을 한다 (#798)
            self._store().create(Materials(agent=name, version=version, files=checked))
            existing = self._store().get(name, version)
            assert existing is not None  # noqa: S101 — 방금 적재했거나 다른 쪽이 적재했다
        if dict(existing.files) != checked:
            raise _version_conflict("agent materials", name, existing=version, proposed=version)
        # 바뀌는 것이 없는 저장은 배포 중이어도 막을 이유가 없다 — 같은 PUT 을 다시 보내는 것이
        # 거절되면 재시도가 실패로 보인다. 적재 시점이 찍힌 **저장된** 기록을 돌려준다 — 넣은 것을
        # 그대로 돌려주면 같은 쓰기가 PUT 응답과 이후 GET 에서 다르게 보인다
        return existing

    @_serialized
    def delete_materials(self, name: str) -> bool:
        """Clear the materials for an agent's current version — the declaration stays.

        **행을 지우지 않고 빈 집합으로 덮는다.** 지워 버리면 불변성 검사의 유일한 근거가
        사라져서, 삭제한 뒤 같은 버전에 다른 내용을 넣을 수 있다 — 그 버전으로 구운 이미지가
        무엇으로 만들어졌는지 알 수 없게 된다. 내용을 바꾸려면 여전히 버전을 올려야 한다.

        확인부터 쓰기까지 선언 저장소 잠금 안이다 — 배포의 이미지 검사와 기록 사이에 삭제가 끼면
        커스텀 에이전트가 base 이미지로 뜬다 (#849).

        Returns:
            Whether anything was there to clear.
        """
        manifest = self.catalog.agent(name)
        version = manifest.metadata.version
        existing = self._store().get(name, version)
        if existing is None or not existing.files:
            return False
        self._refuse_if_in_use("agent", name)
        self._store().put(Materials(agent=name, version=version, files={}))
        return True

    def _refuse_if_channel_targets(self, kind: str, name: str) -> None:
        """채널 binding 이 가리키는 대상은 지우지 못한다 — 지우면 다음 검증이 전부 깨진다."""
        referenced_by = sorted(
            channel_name
            for channel_name, channel in self.catalog.channels().items.items()
            if any(getattr(b.target, kind) == name for b in channel.spec.bindings)
        )
        if referenced_by:
            # 사용자는 채널을 보지 못한다 (#1108) — 거절은 하되 채널 이름은 싣지 않는다
            listed = {} if self.visible is not None else {"referenced_by": referenced_by}
            raise _rejected(
                f"{kind} is referenced by channels and cannot be deleted", **{kind: name}, **listed
            )

    def _refuse_if_in_use(self, kind: str, name: str) -> None:
        if self.in_use is not None and self.in_use(kind, name):
            raise _rejected(
                f"{kind} is currently deployed — tear the deployment down first",
                kind=kind,
                name=name,
            )

    @staticmethod
    def _require_ok(report: ValidationReport) -> None:
        if report.ok:
            return
        raise AaestroError(
            category=ErrorCategory.VALIDATION,
            code=ErrorCode.VAL_001,
            message="declaration failed deployment validation",
            details={
                "findings": [
                    {"check": f.check, "code": str(f.code), "message": f.message, **f.details}
                    for f in report.findings
                ]
            },
        )

    @staticmethod
    def _write(path: Path, model: BaseModel, *, exclusive: bool = False) -> Path:
        """같은 디렉토리의 임시 파일에 쓰고 ``os.replace`` 로 바꿔 넣는다.

        ``write_text`` 는 먼저 비우고 쓴다 — 중간에 죽으면 잘린 파일이 남고 마지막
        정상 버전은 사라진다. 이 API 가 선언을 바꾸는 주 경로이므로 원자적이어야 한다.

        ``mkstemp`` 는 0600 으로 만든다 — 그대로 바꿔 넣으면 다른 uid 로 도는 에이전트
        컨테이너가 읽기 전용 마운트로 보던 선언을 더는 읽지 못한다. 교체되는 파일의 권한을
        잇고, 새 파일은 ``DECLARATION_MODE`` 로 둔다. 선언에는 secret 이 없다 (env 로 주입).

        ``exclusive`` 면 ``os.link`` 로 넣는다 — 이미 있으면 덮지 않고 ``STOR_003`` (#1133).
        """
        text = _serialize(model)  # 디렉토리 · 임시 파일을 만들기 전에 상한을 본다
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            mode = stat.S_IMODE(path.stat().st_mode)
        except FileNotFoundError:
            mode = DECLARATION_MODE
        fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
        try:
            os.fchmod(fd, mode)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(text)
            if exclusive:
                try:
                    os.link(tmp, path)
                except FileExistsError as err:
                    raise _key_taken() from err
                # 선언은 이미 생겼다 — 남는 점 임시 파일 때문에 요청을 실패시키지 않는다
                with contextlib.suppress(OSError):
                    Path(tmp).unlink()
            else:
                Path(tmp).replace(path)
        except BaseException:
            with contextlib.suppress(FileNotFoundError):
                Path(tmp).unlink()
            raise
        return path


__all__ = ["Author", "InUse"]
