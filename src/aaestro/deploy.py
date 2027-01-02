"""Deploy-time contract validation.

배포 시점 계약 검증. **하나라도 실패하면 컨테이너를 기동하지 않는다**
(01 Contract Validation at Deploy Time).

검증 결과는 항목별로 모아 한 번에 보고한다 — 첫 실패에서 멈추면 운영자가
고칠 때마다 처음부터 다시 돌려야 한다.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import structlog
from pydantic import ValidationError

from aaestro.access.baselines import MODEL_PROVIDERS, connects_to
from aaestro.core.decision import QuestionKind
from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode, field_problems
from aaestro.core.manifest import RESERVED_GLOBAL_GROUP, agent_name, agent_ref_parts
from aaestro.core.topology import GraphMode, validate_topology
from aaestro.decision.uses import (
    INPUT_SCREEN,
    INPUT_SCREEN_SLOTS,
    RECALL_FILTER,
    RECALL_FILTER_SLOTS,
    TOOL_GATE_SLOTS,
)
from aaestro.modules.compatibility import (
    check_promptset_templates,
    check_requirement_pins,
    check_system_template,
)
from aaestro.modules.memoryset import LoadedMemoryset, MemoryScope, check_attachment_scope
from aaestro.modules.promptset import LoadedPromptset
from aaestro.modules.skillpack import LoadedSkillpack, reject_skill_name_conflicts
from aaestro.orchestrator.compaction import (
    SUMMARIZE_INPUT_KEY,
    SUMMARIZE_OUTPUT_KEY,
    SummarizePolicy,
)
from aaestro.orchestrator.compaction_schema import compaction_problems, list_fields
from aaestro.orchestrator.state import (
    decision_output_type_mismatches,
    delivery_needs_root,
    null_rejecting_decision_outputs,
    resolve_graph_state,
    state_fields,
)
from aaestro.orchestrator.state_artifacts import STATE_ARTIFACT_SETTING
from aaestro.runtime.quota import check_group_quota, check_host_capacity
from aaestro.runtime.scope import plan_secrets
from aaestro.runtime.secret_source import HOST_DEPENDENT_KEYS

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence

    from aaestro.core.channel import ChannelManifest
    from aaestro.core.manifest import (
        AgentManifest,
        DecisionSpec,
        GroupManifest,
        MemorySpaceRef,
    )
    from aaestro.core.topology import GraphTopology, NodeDecision, NodeSpec
    from aaestro.modules.decisionset import LoadedDecisionset, QuestionDecl
    from aaestro.modules.promptset import PromptsetManifest
    from aaestro.modules.skillset import SkillsetRequirement
    from aaestro.runtime.secret_source import SecretSource

log = structlog.get_logger(__name__)

# 쓰임 (manifest 키 — ``DecisionSpec.questions``) → 쓰임이 채우는 state 조각
_USE_SLOTS = {
    RECALL_FILTER: RECALL_FILTER_SLOTS,
    INPUT_SCREEN: INPUT_SCREEN_SLOTS,
    "tool_gates": TOOL_GATE_SLOTS,
}


def _nodes_by_agent(topology: GraphTopology) -> dict[str, list[NodeSpec]]:
    """에이전트 이름 → 그 에이전트가 맡은 프롬프트 노드들. 한 에이전트가 여러 노드를 맡을 수 있다.

    decision 노드는 뺀다 — 템플릿을 렌더하지 않는다 (04 Compatibility 3).
    """
    grouped: dict[str, list[NodeSpec]] = {}
    for node in topology.spec.nodes:
        if node.agent is None or node.decision is not None:
            continue
        grouped.setdefault(agent_name(node.agent), []).append(node)
    return grouped


def external_targets(manifest: AgentManifest) -> list[dict[str, str]]:
    """The outside reach an agent declares (#1108) — egress hosts, remote MCP urls, sidecar images.

    운영자 승인의 대상이다. 정렬해 돌려준다 — 같은 선언은 같은 목록 · 지문이다.
    """
    targets = [{"kind": "egress", "target": host} for host in manifest.spec.runtime.egress]
    for server in manifest.spec.mcp.servers:
        if server.url is not None:
            targets.append({"kind": "mcp", "server": server.name, "target": server.url})
        if server.sidecar is not None:
            targets.append(
                {"kind": "sidecar", "server": server.name, "target": server.sidecar.image}
            )
    return sorted(targets, key=lambda t: (t["kind"], t.get("server", ""), t["target"]))


def external_fingerprint(targets: Sequence[Mapping[str, str]]) -> str:
    """sha256 of the canonical JSON of ``targets`` — 대상이 바뀌면 승인이 풀린다."""
    canonical = json.dumps(list(targets), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def shown_targets(targets: Sequence[Mapping[str, str]]) -> list[dict[str, str | None]]:
    """``external_targets`` as shown (#1303) — 실제 연결 이름 (``connects_to``) 을 더한다.

    지문은 이것이 아니라 ``external_targets`` 로 낸다 — 표시가 바뀌어도 승인이 풀리지 않는다.
    """
    # egress 항목은 스키마가 ASCII host[:port] 만 받는다 — 스킴을 붙이면 같은 대상의 URL 이다
    prefix = {"egress": "https://", "mcp": ""}
    return [
        {**t, **(connects_to(prefix[t["kind"]] + t["target"]) if t["kind"] in prefix else {})}
        for t in targets
    ]


_STATE_REF_PREFIX = "state."


def _accumulating_fields(topology: GraphTopology) -> frozenset[str]:
    """한 노드가 읽고 다시 쓰는 state 필드 — iteration 을 넘어 쌓일 수 있는 것들."""
    accumulating: set[str] = set()
    for node in topology.spec.nodes:
        read = {
            source.removeprefix(_STATE_REF_PREFIX).split(".", 1)[0]
            for source in node.input_map.values()
            if isinstance(source, str) and source.startswith(_STATE_REF_PREFIX)
        }
        accumulating.update(read & set(node.output_map))
    return frozenset(accumulating)


@dataclass(frozen=True)
class Finding:
    """One failed contract check.

    실패한 검증 하나. ``code`` 로 어느 카테고리의 문제인지 즉시 알 수 있다.
    """

    check: str
    code: ErrorCode
    message: str
    details: dict[str, Any] = field(default_factory=dict)


@dataclass
class ValidationReport:
    """The outcome of every deploy check.

    전체 검증 결과. 통과 여부와 함께 **모든** 실패 항목을 담는다.
    """

    findings: tuple[Finding, ...] = ()
    warnings: tuple[Finding, ...] = ()
    """배포를 막지 않는 지적 — ``ok`` 는 이것을 보지 않는다 (#371)."""

    @property
    def ok(self) -> bool:
        """전부 통과했는지."""
        return not self.findings

    def codes(self) -> tuple[ErrorCode, ...]:
        """실패한 항목의 에러 코드."""
        return tuple(f.code for f in self.findings)

    def checks(self) -> tuple[str, ...]:
        """실패한 검증 이름."""
        return tuple(f.check for f in self.findings)

    def raise_if_failed(self) -> None:
        """Abort deployment when any check failed.

        하나라도 실패했으면 배포를 중단합니다 — 미검증 상태로 컨테이너를
        기동하지 않습니다.

        Raises:
            AaestroError: CONFIG/``CFG_001`` carrying every finding.
        """
        if self.ok:
            return
        raise AaestroError(
            category=ErrorCategory.CONFIG,
            code=ErrorCode.CFG_001,
            message="deployment validation failed",
            details={
                "failures": [
                    {"check": f.check, "code": str(f.code), "message": f.message, **f.details}
                    for f in self.findings
                ]
            },
        )


@dataclass
class DeployValidator:
    """Runs every deploy-time contract check.

    배포 시점 계약 검증 전체를 수행한다. 각 검증은 독립적으로 실행되어
    실패가 뒤의 검증을 가리지 않는다.

    Attributes:
        manifests: Agent name to its validated manifest.
        groups: Group name to its manifest.
        resolvable_refs: Module refs the registry can resolve.
        available_secrets: Secret keys resolvable per scope.
    """

    manifests: Mapping[str, AgentManifest]
    capacity_manifests: Mapping[str, AgentManifest] | None = None
    groups: Mapping[str, GroupManifest] = field(default_factory=dict)
    resolvable_refs: frozenset[str] = frozenset()
    promptsets: Mapping[str, PromptsetManifest] = field(default_factory=dict)
    """promptset ref → 선언. 노드 id 에 대응하는 템플릿과 그 필수 변수를 보는 데 쓴다.

    비어 있으면 그 검사는 아무 것도 보지 못한다 — 호출자가 반드시 채워야 하며,
    `Author.validate` 가 그 자리다 (#260).
    """
    memorysets: Mapping[str, LoadedMemoryset] = field(default_factory=dict)
    """memoryset ref → 로드된 정책. 부착 위치와 `spec.scope` 의 일치, service 의 curation 을 본다.

    비어 있으면 그 검사는 아무 것도 보지 못한다 — 호출자가 반드시 채워야 하며,
    `Author.validate` 가 그 자리다 (#467).
    """
    decisionsets: Mapping[str, LoadedDecisionset] = field(default_factory=dict)
    """decisionset ref → 로드된 질문. 쓰임의 질문 해석 · 종류 · locale 을 본다 (01 검증 9).

    비어 있으면 그 검사는 질문을 보지 못한다 — `Author.validate` 가 채운다.
    """
    skillpacks: Mapping[str, LoadedSkillpack] = field(default_factory=dict)
    """skillpack ref → 로드된 팩. 팩 사이 skill 이름 충돌과 `scripts/` 경고를 본다 (#1025).

    비어 있으면 그 검사는 아무 것도 보지 못한다 — `Author.validate` 가 채운다.
    """
    skillset_requirements: Mapping[str, tuple[SkillsetRequirement, ...]] = field(
        default_factory=dict
    )
    """skillset ref → ``requirements.txt`` 의 검증된 줄 (#436). 없는 ref 는 requirements 가 없다.

    비어 있으면 그 검사는 아무것도 보지 못한다 — `Author.validate` 가 채운다.
    """
    built_agents: frozenset[str] | None = None
    """빌드 재료가 있는 (커스텀 이미지를 굽는) 에이전트 이름 (#436).

    None 이면 재료 저장소를 모른다 (재료 표면이 없는 조립) — declarative 판정을 하지 않는다.
    """
    decision_providers: Mapping[str, frozenset[str]] = field(default_factory=dict)
    """설정 ``decision.providers`` 의 이름 → 검증된 locales.

    없는 provider 를 선언한 에이전트는 거절한다.
    """
    secrets: SecretSource | None = None
    """secret 원천 — 기동과 같은 원천의 키 이름으로 해석한다 (#893). None 이면 원천을 모른다:
    local 은 없고 group · global 은 목록만 본다."""
    secrets_lenient: bool = False
    """원천을 OS 수준에서 읽지 못하거나 (권한 · 없음) 소유자 판정 (``untrusted_owner``) 에 걸리면
    그 에이전트의 env_allowlist 판정만 건너뛴다.

    원천은 control plane 의 디렉토리라 CLI 를 돌리는 곳에서는 읽히지 않을 수 있다. 서버의
    배포 검증은 이것을 켜지 않는다 — 그쪽은 강제다. 링크 · 형식 위반은 이 값과 무관하게 실패다.
    소유자 판정 (``untrusted_owner``) 은 원천을 넘기는 쪽이 표지를 떼면 실패로 남는다 — CLI 는
    원천 루트가 CLI 사용자 소유일 때 그렇게 한다."""
    host_cpu_cores: float | None = None
    host_memory_bytes: int | None = None
    a2a_port_range: tuple[int, int] | None = None
    providers: frozenset[str] | None = None
    """이그레스 프록시 upstream 이름.

    None 이면 프록시가 없다 — 논리 호스트가 알려진 provider 면 통과한다.
    """
    channels: Mapping[str, ChannelManifest] = field(default_factory=dict)
    """채널 선언 — binding 대상 (agent · graph) 이 존재하는지 본다 (#366)."""
    graph_names: frozenset[str] = frozenset()
    """채널 binding 의 graph 대상이 해석되는 이름 — 선언 파일이 있는 그래프 (읽지 못한 것 포함)."""
    agent_names: frozenset[str] = frozenset()
    """채널 binding 의 agent 대상이 해석되는 이름 — 선언 파일이 있는 에이전트 (읽지 못한 것 포함).

    읽지 못한 선언은 카탈로그 finding 이 이미 보고하므로 여기서 "없음" 으로 다시 내지 않는다 (#472).
    """
    user_owned: Callable[[str], bool] | None = None
    """에이전트 이름 → 일반 사용자 소유인가 (#1108). 참이면 secrets 를 global 에서 해석하지 않고
    외부 접속 승인을 본다. None 이면 모두 운영자 것이다."""
    external_approved: Callable[[str, str], bool] | None = None
    """(에이전트, 지문) → 운영자가 승인했는가 (#1108). None 이면 외부 접속 검사를 건너뛴다 —
    저장 · 초안 검증과 계정 저장소 없는 구성."""
    durable_checkpointer: bool = True
    """checkpointer 가 프로세스를 넘어 남는지 — 아니면 `approval` 노드를 거절한다 (#1001)."""
    state_artifacts: bool = False
    """state 압축 원문을 둘 저장소 (`orchestrator.state_artifact_root`) 가 설정됐는지.

    없으면 `summarize` 를 선언한 그래프를 거절한다 — 배포는 되고 run 시작에서야 거절되면
    컨테이너를 다 띄운 뒤에 안다 (#371).
    """

    def validate(self, topologies: Sequence[GraphTopology]) -> ValidationReport:
        """Run every contract check across the graphs being deployed.

        배포 대상 그래프 전체에 12항목 검증을 수행합니다 — 01 의 8항목에 노드 템플릿
        (#260), 모델 provider (#358), 기본 루프 `system` 템플릿 (#445), memory 부착 (#467)
        검사를 더한 것입니다.

        Args:
            topologies: The graph topologies about to be deployed.

        Returns:
            The report — ``ok`` is False if any check failed.
        """
        findings: list[Finding] = []
        warnings: list[Finding] = []

        for topology in topologies:
            findings.extend(self._check_agent_refs(topology))
            findings.extend(self._check_connections(topology))
            findings.extend(self._check_mode_rules(topology))
            findings.extend(self._check_node_templates(topology))
            findings.extend(self._check_decision_nodes(topology))
            findings.extend(self._check_decision_outputs(topology))
            findings.extend(self._check_state_compaction(topology))
            findings.extend(self._check_delivery_budget(topology))
            findings.extend(self._check_approval(topology))
            warnings.extend(self._warn_unbounded_state(topology))
            warnings.extend(self._warn_decision_state_lists(topology))
        warnings.extend(self._warn_decision_without_proxy(topologies))
        warnings.extend(self._warn_subscription_without_proxy(topologies))
        warnings.extend(self._warn_skillpack_scripts())

        findings.extend(self._check_channels())
        findings.extend(self._check_module_refs())
        findings.extend(self._check_skillpack_conflicts())
        findings.extend(self._check_skillset_requirements(topologies))
        findings.extend(self._check_memory_attachments(topologies))
        findings.extend(self._check_decisions())
        findings.extend(self._check_system_templates())
        findings.extend(self._check_groups())
        findings.extend(self._check_env_allowlists(topologies, warnings))
        findings.extend(self._check_a2a_ports(topologies))
        findings.extend(self._check_quotas())
        findings.extend(self._check_model_providers(topologies))
        findings.extend(self._check_external_access(topologies))

        report = ValidationReport(findings=tuple(findings), warnings=tuple(warnings))
        if warnings:
            log.warning(
                "deployment validation raised warnings",
                graphs=len(topologies),
                warnings=len(warnings),
            )
        return report

    # --- 1. agent ref 해석 ------------------------------------------------

    def _check_agent_refs(self, topology: GraphTopology) -> list[Finding]:
        """그래프의 모든 agent ref 가 존재하는 manifest 를 가리키는지."""
        findings = []
        for node in topology.spec.nodes:
            if node.agent is None:
                continue
            name, version = agent_ref_parts(node.agent)
            manifest = self.manifests.get(name)
            if manifest is None:
                findings.append(
                    Finding(
                        check="agent_refs",
                        code=ErrorCode.MOD_001,
                        message=f"graph node references an unknown agent: {node.agent}",
                        details={
                            "graph": topology.metadata.name,
                            "node_id": node.id,
                            "module_ref": node.agent,
                        },
                    )
                )
                continue

            declared = manifest.metadata.version
            if version != declared:
                # 이름은 맞고 버전만 다른 경우를 따로 알린다 — "unknown agent" 로
                # 뭉개면 오타인지 버전 드리프트인지 구분되지 않는다
                findings.append(
                    Finding(
                        check="agent_refs",
                        code=ErrorCode.MOD_002,
                        message=(
                            f"graph node references agent version {version!r} "
                            f"but the manifest declares {declared!r}: {node.agent}"
                        ),
                        details={
                            "graph": topology.metadata.name,
                            "node_id": node.id,
                            "module_ref": node.agent,
                            "declared_version": declared,
                        },
                    )
                )
        return findings

    def _check_channels(self) -> list[Finding]:
        """채널 binding 의 agent · graph 대상이 존재하는지."""
        findings = []
        for name, channel in self.channels.items():
            for at, binding in enumerate(channel.spec.bindings):
                target = binding.target
                kind, ref, known = (
                    ("agent", target.agent, self.agent_names)
                    if target.agent is not None
                    else ("graph", target.graph, self.graph_names)
                )
                if ref in known:
                    continue
                findings.append(
                    Finding(
                        check="channels",
                        code=ErrorCode.MOD_001,
                        message=f"channel binding targets an unknown {kind}: {ref}",
                        details={"channel": name, "binding": at, kind: ref},
                    )
                )
        return findings

    # --- 9. 노드 템플릿 · 입력 계약 -------------------------------------------

    def _check_node_templates(self, topology: GraphTopology) -> list[Finding]:
        """노드가 promptset 계약을 만족하는지 — 04 호환성 규칙 3 과 입력 계약.

        agentd 는 `task.node_id` 로 템플릿을 고르고 (없으면 `MOD_004`), 그 템플릿의
        필수 변수는 노드의 `input_map` 이 공급한다. 둘 중 하나라도 어긋나면
        **컨테이너를 다 띄운 뒤 run 에서** 죽는다 — 그것을 여기로 앞당긴다 (#260).
        """
        findings = []
        for bound_agent, nodes in _nodes_by_agent(topology).items():
            manifest = self.manifests.get(bound_agent)
            if manifest is None:
                continue  # agent_refs 가 이미 보고했다 — 같은 문제를 두 번 세지 않는다
            ref = manifest.spec.promptset.ref
            promptset = self.promptsets.get(ref)
            if promptset is None:
                # module_refs 는 해석 실패를, catalog 는 깨진 문서를, Author 는 못 읽은 것을 보고
                continue
            try:
                # 규칙 3 의 판정은 이 헬퍼가 이미 구현한다 — 두 벌 두면 갈라진다.
                # `root` 는 이 규칙이 읽지 않으므로 선언만으로 감싼다. `accepts_direct`
                # 는 끈다: `default` 템플릿은 direct 요청의 계약이고, 그래프 run 을
                # 죽이는 것은 node_id 템플릿 쪽이다 (규칙 4 는 별개 문제)
                check_promptset_templates(
                    manifest,
                    LoadedPromptset(ref=ref, manifest=promptset, root=None),
                    [node.id for node in nodes],
                    accepts_direct=False,
                )
            except AaestroError as err:
                findings.append(
                    Finding(
                        check="node_templates",
                        # 헬퍼는 이 부류를 MOD_002 로 낸다 — 코드는 그대로 옮긴다
                        code=ErrorCode(err.code),
                        message=err.message,
                        details={
                            "graph": topology.metadata.name,
                            "agent": bound_agent,
                            **err.details,
                        },
                    )
                )
            # 템플릿이 있는 노드는 변수까지 본다 — 이름 문제 하나로 입력 문제가
            # 가려지면 고치고 다시 돌릴 때마다 새 문제가 하나씩 나온다
            findings.extend(self._check_node_inputs(topology, bound_agent, ref, promptset, nodes))
        return findings

    def _check_node_inputs(
        self,
        topology: GraphTopology,
        agent_name: str,
        ref: str,
        promptset: PromptsetManifest,
        nodes: Sequence[NodeSpec],
    ) -> list[Finding]:
        """노드의 `input_map` 이 템플릿의 필수 변수를 공급하는지."""
        findings = []
        for node in nodes:
            template = promptset.spec.templates.get(node.id)
            if template is None:
                continue  # 위에서 보고했다
            missing = sorted(
                variable
                for variable, spec in template.variables.items()
                if spec.required and variable not in node.input_map
            )
            if missing:
                findings.append(
                    Finding(
                        check="node_templates",
                        code=ErrorCode.MOD_004,
                        message=(
                            f"node {node.id!r} does not supply required template "
                            f"variables: {', '.join(missing)}"
                        ),
                        details={
                            "graph": topology.metadata.name,
                            "node_id": node.id,
                            "agent": agent_name,
                            "promptset": ref,
                            "missing": missing,
                        },
                    )
                )
        return findings

    # --- 11a. 전달 예산 원문 저장소 ------------------------------------------

    def _check_approval(self, topology: GraphTopology) -> list[Finding]:
        """`approval` 노드는 재시작 뒤에도 남는 checkpointer 가 있어야 한다 (#1001)."""
        gated = [n.id for n in topology.spec.nodes if n.approval]
        if not gated or self.durable_checkpointer:
            return []
        return [
            Finding(
                check="approval",
                code=ErrorCode.GRAPH_001,
                message="approval nodes need a durable checkpointer, set orchestrator.checkpointer",
                details={"graph": topology.name, "nodes": gated},
            )
        ]

    def _check_delivery_budget(self, topology: GraphTopology) -> list[Finding]:
        """``overflow: reference`` 노드 · 연결은 원문을 둘 저장소가 있어야 한다 (#372)."""
        nodes = delivery_needs_root(topology)
        connections = [
            f"{c.caller}>{c.callee}"
            for c in topology.spec.connections
            if c.response_budget is not None and c.response_budget.overflow == "reference"
        ]
        if not (nodes or connections) or self.state_artifacts:
            return []
        return [
            Finding(
                check="delivery_budget",
                code=ErrorCode.GRAPH_001,
                message=(
                    "reference delivery needs somewhere to keep the originals — "
                    f"set {STATE_ARTIFACT_SETTING}"
                ),
                details={
                    "graph": topology.metadata.name,
                    "nodes": nodes,
                    "connections": connections,
                },
            )
        ]

    # --- 11. state 압축 선언 ------------------------------------------------

    def _check_state_compaction(self, topology: GraphTopology) -> list[Finding]:
        """압축 선언이 state 스키마와 맞고, 요약을 쓸 에이전트와 템플릿이 실재하는지 (#371).

        어긋난 선언은 run 시작에서 거절되거나 경계마다 조용히 실패한다 — 그것을 배포로 앞당긴다.
        """
        policies = topology.spec.state.compaction
        if not policies:
            return []
        graph = topology.metadata.name
        try:
            schema = resolve_graph_state(topology.spec.state, graph=graph)
        except AaestroError as err:
            return [
                Finding(
                    check="state_compaction",
                    code=ErrorCode(err.code),
                    message=err.message,
                    details={"graph": graph, **err.details},
                )
            ]
        findings = [
            Finding(
                check="state_compaction",
                code=ErrorCode.GRAPH_001,
                message=problem,
                details={"graph": graph},
            )
            for problem in compaction_problems(policies, schema)
        ]
        summarized = sorted(n for n, p in policies.items() if isinstance(p, SummarizePolicy))
        if summarized and not self.state_artifacts:
            findings.append(
                Finding(
                    check="state_compaction",
                    code=ErrorCode.GRAPH_001,
                    message=(
                        "summarize compaction needs somewhere to keep the replaced originals — "
                        f"set {STATE_ARTIFACT_SETTING}"
                    ),
                    details={"graph": graph, "fields": summarized},
                )
            )
        for name, policy in policies.items():
            if isinstance(policy, SummarizePolicy):
                findings.extend(self._check_compactor(topology, name, policy))
        return findings

    def _check_compactor(
        self, topology: GraphTopology, state_field: str, policy: SummarizePolicy
    ) -> list[Finding]:
        """요약 에이전트가 이 그래프와 함께 뜨고, 그 promptset 이 요약 템플릿 계약을 갖는지."""
        details = {
            "graph": topology.metadata.name,
            "field": state_field,
            "module_ref": policy.compactor,
        }

        def finding(code: ErrorCode, message: str) -> list[Finding]:
            return [Finding(check="state_compaction", code=code, message=message, details=details)]

        name, version = agent_ref_parts(policy.compactor)
        manifest = self.manifests.get(name)
        if manifest is None:
            return finding(
                ErrorCode.MOD_001,
                f"state compactor references an unknown agent: {policy.compactor}",
            )
        if version != manifest.metadata.version:
            return finding(
                ErrorCode.MOD_002,
                f"state compactor references agent version {version!r} but the manifest "
                f"declares {manifest.metadata.version!r}: {policy.compactor}",
            )
        # 버전은 노드 · compactor 각각 manifest 와 대조했다 — 남는 것은 이름 (런타임 조회와 같은 키)
        node_agents = {agent_name(n.agent) for n in topology.spec.nodes if n.agent is not None}
        if name not in node_agents:
            # 배포는 노드의 에이전트만 띄운다 — 노드가 아닌 에이전트는 요약할 때 떠 있지 않다
            return finding(
                ErrorCode.GRAPH_001,
                f"state compactor must be the agent of a node in this graph: {policy.compactor}",
            )
        promptset = self.promptsets.get(manifest.spec.promptset.ref)
        if promptset is None:
            # module_refs 는 해석 실패를, catalog 는 깨진 문서를, Author 는 못 읽은 것을 보고
            return []
        template = promptset.spec.templates.get(policy.template)
        if template is None:
            # 노드 템플릿 검사가 같은 부류를 MOD_002 로 낸다 — 코드를 맞춘다
            return finding(
                ErrorCode.MOD_002,
                f"promptset does not declare the compaction template: {policy.template}",
            )
        required = {variable for variable, spec in template.variables.items() if spec.required}
        if (
            SUMMARIZE_INPUT_KEY not in template.variables
            or required - {SUMMARIZE_INPUT_KEY}
            or SUMMARIZE_OUTPUT_KEY not in template.output_keys
        ):
            return finding(
                ErrorCode.MOD_004,
                f"compaction template {policy.template!r} must take the variable "
                f"{SUMMARIZE_INPUT_KEY!r} (array) as its only required variable and declare "
                f"the output key {SUMMARIZE_OUTPUT_KEY!r}",
            )
        return []

    def _warn_decision_without_proxy(self, topologies: Sequence[GraphTopology]) -> list[Finding]:
        """프록시 없이 결정 모델을 선언하면 경고한다 — 원래 경로로 돈다 (#713).

        거절하지 않는다: 결정 모델은 비용 · 지연을 줄이는 층이다 (01 Decision Models 2).
        그래프를 주면 그 노드 에이전트만 본다 — 배포하지 않는 에이전트의 경고는 소음이다
        (형제 ``_check_decisions`` 는 전체 manifest 를 보지만 그것은 거절이라 범위를 좁히지 않는다).
        그래프가 없으면 (전체 검증) 전체다.
        """
        if self.providers is not None:
            return []
        scope = {agent_name(node.agent) for t in topologies for node in t.spec.nodes if node.agent}
        return [
            Finding(
                check="decision",
                code=ErrorCode.VAL_002,
                message="decision model declared without an egress proxy; the original path runs",
                details={"agent": name, "provider": m.spec.decision.provider},
            )
            for name, m in self.manifests.items()
            if m.spec.decision is not None and (not topologies or name in scope)
        ]

    def _warn_subscription_without_proxy(
        self, topologies: Sequence[GraphTopology]
    ) -> list[Finding]:
        """프록시 없이 구독 직결 에이전트를 배포하면 경고한다 (#1099).

        프록시가 없으면 ``runtime.egress`` 의 호스트 판정이 없다 — 그 에이전트는 어디로든 나간다.
        거절하지 않는다: 프록시 없는 배포는 원래 모든 에이전트의 외부 호출을 통제하지 않는다.
        범위는 형제 ``_warn_decision_without_proxy`` 와 같다.
        """
        if self.providers is not None:
            return []
        scope = {agent_name(node.agent) for t in topologies for node in t.spec.nodes if node.agent}
        return [
            Finding(
                check="model_credential",
                code=ErrorCode.VAL_002,
                message="subscription agent deployed without an egress proxy; "
                "its outbound hosts are not decided",
                details={"agent": name},
            )
            for name, m in self.manifests.items()
            if m.spec.model.credential == "subscription" and (not topologies or name in scope)
        ]

    def _warn_unbounded_state(self, topology: GraphTopology) -> list[Finding]:
        """상주 그래프에서 자랄 수 있는 리스트 필드에 압축 선언이 없으면 경고한다 — 거절은 아니다.

        "자랄 수 있다" 는 **같은 노드가 읽고 쓰는** 리스트 필드다: 노드는 이전 값을 입력으로
        받아야 거기에 덧붙여 돌려줄 수 있다. 아무 노드도 쓰지 않는 필드 (run 입력) 와, 쓰는
        노드가 이전 값을 받지 않는 필드 (매 iteration 새로 만드는 값) 는 iteration 을 넘어
        쌓이지 않는다. 누적하는 필드에 선언이 없으면 state 가 프롬프트와 checkpoint 를 끝없이
        키운다.
        """
        if topology.spec.mode is not GraphMode.SERVICE:
            return []
        graph = topology.metadata.name
        try:
            schema = resolve_graph_state(topology.spec.state, graph=graph)
        except AaestroError:
            return []  # 스키마를 읽지 못하는 문제는 경고가 아니라 다른 검사의 실패다
        unbounded = sorted(
            (list_fields(schema) & _accumulating_fields(topology))
            - set(topology.spec.state.compaction)
        )
        if not unbounded:
            return []
        return [
            Finding(
                check="state_compaction",
                code=ErrorCode.GRAPH_001,
                message=(
                    "service graph accumulates list state fields without a compaction policy: "
                    f"{', '.join(unbounded)}"
                ),
                details={"graph": graph, "fields": unbounded},
            )
        ]

    def _warn_decision_state_lists(self, topology: GraphTopology) -> list[Finding]:
        """decision 노드가 읽는 리스트 필드에 압축 선언이 없으면 경고한다 (모드 무관, #966).

        결정 provider 의 ``max_state_chars`` 를 넘으면 조각이 조용히 잘려 판정이 입력의 앞부분만
        본다 — 압축으로 크기를 다스리지 않은 리스트가 그 위험이다.
        """
        if not any(n.decision is not None for n in topology.spec.nodes):
            return []
        graph = topology.metadata.name
        try:
            lists = list_fields(resolve_graph_state(topology.spec.state, graph=graph))
        except AaestroError:
            return []  # 스키마를 읽지 못하는 문제는 다른 검사의 실패다
        findings = []
        for node in topology.spec.nodes:
            if node.decision is None:
                continue
            read = {
                source.removeprefix(_STATE_REF_PREFIX).split(".", 1)[0]
                for source in node.decision.state.values()
            }
            unbounded = sorted((read & lists) - set(topology.spec.state.compaction))
            if unbounded:
                findings.append(
                    Finding(
                        check="decision_state_compaction",
                        code=ErrorCode.GRAPH_001,
                        message=(
                            "decision node reads list state fields without a compaction policy; "
                            f"the state may be truncated: {', '.join(unbounded)}"
                        ),
                        details={"graph": graph, "node_id": node.id, "fields": unbounded},
                    )
                )
        return findings

    def _declared_skillpacks(self, manifest: AgentManifest) -> list[LoadedSkillpack]:
        """에이전트가 선언한 팩 중 로드된 것 — 해석 실패는 module_refs 가 보고한다."""
        return [p for s in manifest.spec.skillpacks if (p := self.skillpacks.get(s.ref))]

    def _check_skillpack_conflicts(self) -> list[Finding]:
        """한 에이전트가 선언한 skillpack 들 사이의 skill 이름 충돌 (04 Skillpack Rules, #1025)."""
        findings = []
        for name, manifest in self.manifests.items():
            try:
                reject_skill_name_conflicts(self._declared_skillpacks(manifest))
            except AaestroError as err:
                findings.append(
                    Finding(
                        check="skillpack_conflicts",
                        code=ErrorCode(err.code),
                        message=err.message,
                        details={"agent": name, **err.details},
                    )
                )
        return findings

    def _warn_skillpack_scripts(self) -> list[Finding]:
        """`scripts/` 가 든 skill 의 팩을 기본 루프 에이전트에 붙이면 경고한다 (#1025).

        기본 루프는 skill 의 코드를 실행하지 않는다 — 모델이 scripts 를 쓰려 해도 닿을 길이 없다.
        """
        findings = []
        for name, manifest in self.manifests.items():
            if manifest.spec.entrypoint is not None:
                continue
            for pack in self._declared_skillpacks(manifest):
                skills = sorted(
                    skill.name
                    for skill in pack.skills
                    if any(f.split("/", 1)[0] == "scripts" for f in skill.files)
                )
                if skills:
                    findings.append(
                        Finding(
                            check="skillpack_scripts",
                            code=ErrorCode.MOD_002,
                            message=(
                                "skillpack skills carry scripts the default loop cannot run: "
                                f"{', '.join(skills)}"
                            ),
                            details={"agent": name, "module_ref": pack.ref, "skills": skills},
                        )
                    )
        return findings

    # --- 2. 모듈 ref 해석 -------------------------------------------------

    def _check_module_refs(self) -> list[Finding]:
        """manifest 가 선언한 모든 모듈 ref 가 registry 에서 해석되는지."""
        findings = []
        for name, manifest in self.manifests.items():
            refs = [manifest.spec.promptset.ref]
            refs.extend(s.ref for s in manifest.spec.skillsets)
            refs.extend(s.ref for s in manifest.spec.skillpacks)
            refs.extend(s.ref for s in manifest.spec.memory.spaces)
            if manifest.spec.decision is not None:
                refs.extend(s.ref for s in manifest.spec.decision.sets)

            for ref in refs:
                if ref not in self.resolvable_refs:
                    findings.append(
                        Finding(
                            check="module_refs",
                            code=ErrorCode.MOD_001,
                            message=f"module ref cannot be resolved: {ref}",
                            details={"agent": name, "module_ref": ref},
                        )
                    )
        return findings

    def _check_memory_attachments(self, topologies: Sequence[GraphTopology]) -> list[Finding]:
        """memory 부착 선언이 memoryset 정책과 맞는지 (#467, 09 Attachment 4 · Curation 4).

        - 그룹 · 그래프가 부착한 ref 가 해석되는지 (manifest 의 ref 는 module_refs 가 본다)
        - 부착 위치 (local · group · global · run) 가 memoryset 의 `spec.scope` 와 같은지
        - service 그래프가 부착한 run scope memoryset 이 curation 을 선언하는지
        - curation 질문이 해석되고 (``MOD_001``) predicate 인지 (``MOD_003``)

        해석되지 않은 ref 는 scope · curation 검사를 건너뛴다 — 같은 결함을 두 번 보고하지 않는다.
        """
        findings: list[Finding] = []
        for name, manifest in self.manifests.items():
            spaces = manifest.spec.memory.spaces
            findings.extend(
                self._check_attachments(
                    MemoryScope.LOCAL, spaces, {"agent": name}, report_unresolved=False
                )
            )
        for group_name, group in self.groups.items():
            scope = MemoryScope.GLOBAL if group_name == RESERVED_GLOBAL_GROUP else MemoryScope.GROUP
            owner = {"group": group_name}
            findings.extend(
                self._check_attachments(
                    scope, group.spec.memory.spaces, owner, report_unresolved=True
                )
            )
        for topology in topologies:
            owner = {"graph": topology.metadata.name}
            spaces = topology.spec.memory.spaces
            findings.extend(
                self._check_attachments(MemoryScope.RUN, spaces, owner, report_unresolved=True)
            )
            if topology.spec.mode is GraphMode.SERVICE:
                findings.extend(self._check_service_curation(spaces, owner))
        return findings

    def _check_attachments(
        self,
        scope: MemoryScope,
        spaces: Sequence[MemorySpaceRef],
        owner: dict[str, str],
        *,
        report_unresolved: bool,
    ) -> list[Finding]:
        """한 부착 위치의 space 들을 본다. manifest 의 해석 실패는 module_refs 가 보고한다."""
        findings = []
        for space in spaces:
            details = {**owner, "module_ref": space.ref}
            if space.ref not in self.resolvable_refs:
                if report_unresolved:
                    findings.append(
                        Finding(
                            check="memory_attachments",
                            code=ErrorCode.MOD_001,
                            message=f"module ref cannot be resolved: {space.ref}",
                            details=details,
                        )
                    )
                continue
            memoryset = self.memorysets.get(space.ref)
            if memoryset is None:
                continue  # 읽지 못한 선언은 호출자가 finding 으로 보고한다
            try:
                check_attachment_scope(memoryset, scope)
            except AaestroError as err:
                findings.append(
                    Finding(
                        check="memory_attachments",
                        code=ErrorCode(err.code),
                        message=err.message,
                        details=details,
                    )
                )
            problem = self._curation_problem(memoryset)
            if problem is not None:
                code, message = problem
                findings.append(
                    Finding(check="memory_attachments", code=code, message=message, details=details)
                )
        return findings

    def _curation_problem(self, memoryset: LoadedMemoryset) -> tuple[ErrorCode, str] | None:
        """curation 질문이 decisionset 으로 해석되고 predicate 인지 — (코드, 메시지) 또는 None."""
        curation = memoryset.manifest.spec.curation
        if curation is None:
            return None
        if curation.decisionset_ref not in self.resolvable_refs:
            return ErrorCode.MOD_001, "curation question decisionset cannot be resolved"
        loaded = self.decisionsets.get(curation.decisionset_ref)
        if loaded is None:
            return None  # 게시됐는데 읽지 못한 것은 호출자가 finding 으로 보고한다
        declared = loaded.questions.get(curation.question_name)
        if declared is None:
            return ErrorCode.MOD_001, "curation question is not declared in the decisionset"
        if declared.kind is not QuestionKind.PREDICATE:
            return ErrorCode.MOD_003, "curation needs a predicate question"
        return None

    def _check_service_curation(
        self, spaces: Sequence[MemorySpaceRef], owner: dict[str, str]
    ) -> list[Finding]:
        """상주 그래프의 run scope 는 curation 없이는 무한 성장한다 (09 Curation 3)."""
        findings = []
        for space in spaces:
            memoryset = self.memorysets.get(space.ref)
            # scope 가 다른 memoryset 은 부착 위치 검사가 이미 보고했다
            if memoryset is None or memoryset.scope is not MemoryScope.RUN:
                continue
            if memoryset.declares_curation:
                continue
            findings.append(
                Finding(
                    check="memory_attachments",
                    code=ErrorCode.MOD_003,
                    message=(
                        "service graph attaches a run scope memoryset without curation: "
                        f"{space.ref}"
                    ),
                    details={**owner, "module_ref": space.ref},
                )
            )
        return findings

    def _check_decision_nodes(self, topology: GraphTopology) -> list[Finding]:
        """decision 노드의 질문이 그 에이전트의 decisionset 으로 해석되고 조각이 맞는지.

        - 에이전트에 ``spec.decision`` 이 없거나 alias · 질문이 해석되지 않으면 ``MOD_001``
        - 노드의 ``decision.state`` 키가 질문의 state 조각과 다르면 ``MOD_004``
        - 에이전트가 ``spec.entrypoint`` (커스텀 실행기) 를 선언하면 ``MOD_002``

        해석되지 않은 set ref 는 module_refs 가 보고하므로 건너뛴다 (``_decision_problems`` 선례).
        """
        findings: list[Finding] = []
        for node in topology.spec.nodes:
            if node.agent is None or node.decision is None:
                continue
            bound = agent_name(node.agent)
            manifest = self.manifests.get(bound)
            if manifest is None:
                continue  # agent_refs 가 이미 보고했다
            details: dict[str, Any] = {
                "graph": topology.metadata.name,
                "node_id": node.id,
                "agent": bound,
            }
            if manifest.spec.entrypoint is not None:
                # 커스텀 실행기는 decision 태스크를 받지 못한다 — 런타임 답은 늘 uncertain
                findings.append(
                    Finding(
                        check="decision_nodes",
                        code=ErrorCode.MOD_002,
                        message="decision node agent uses a custom entrypoint executor",
                        details=details,
                    )
                )
            problem = self._decision_node_problem(manifest.spec.decision, node.decision)
            if problem is not None:
                code, message, extra = problem
                findings.append(
                    Finding(
                        check="decision_nodes",
                        code=code,
                        message=message,
                        details={**details, **extra},
                    )
                )
        return findings

    def _check_decision_outputs(self, topology: GraphTopology) -> list[Finding]:
        """decision 노드의 결과를 받을 수 있는 state 필드에 옮기는지 (``GRAPH_001``).

        - null 일 수 있는 결과 (``value`` · ``probability`` · ``distribution``) 를 None 을 받지 않는
          ``schema`` 필드에 옮기는가 — 인라인 ``fields`` 는 토폴로지 검증 (mode_rules) 이 본다
        - 결과의 타입을 받지 못하는 필드에 옮기는가 — ``value`` 의 타입은 질문 종류가 정하므로
          인라인 · ``schema`` 모두 여기서, 나머지 출력은 ``schema`` 만 (인라인은 토폴로지 검증)
        """
        nodes = [node for node in topology.spec.nodes if node.decision is not None]
        if not nodes:
            return []
        graph = topology.metadata.name
        schema = None
        findings: list[Finding] = []
        nulls: list[tuple[str, str]] = []
        if topology.spec.state.schema_ref is not None:
            try:
                schema = resolve_graph_state(topology.spec.state, graph=graph)
            except AaestroError as err:
                return [
                    Finding(
                        check="decision_outputs",
                        code=ErrorCode(err.code),
                        message=err.message,
                        details={"graph": graph, **err.details},
                    )
                ]
            nulls = null_rejecting_decision_outputs(topology, schema)
            findings.extend(
                Finding(
                    check="decision_outputs",
                    code=ErrorCode.GRAPH_001,
                    message=(
                        "decision.value, decision.probability and decision.distribution are null "
                        "when the decision model is unavailable — map them to a nullable state "
                        "field"
                    ),
                    details={"graph": graph, "node_id": node_id, "details_key": state_key},
                )
                for node_id, state_key in nulls
            )
        for node in nodes:
            question = self._node_question(node)
            if question is None:
                continue  # 해석되지 않은 질문은 decision_nodes 가 보고했다
            findings.extend(
                Finding(
                    check="decision_outputs",
                    code=ErrorCode.GRAPH_001,
                    message=f"decision.{output} needs a {expected} state field",
                    details={"graph": graph, "node_id": node.id, "details_key": state_key},
                )
                for state_key, output, expected in decision_output_type_mismatches(
                    node,
                    question.kind,
                    question.levels or question.options,
                    topology.spec.state,
                    schema,
                )
                # null 로 이미 거절한 매핑은 한 번만 보고한다
                if (node.id, state_key) not in nulls
            )
        return findings

    def _node_question(self, node: NodeSpec) -> QuestionDecl | None:
        """decision 노드의 질문 선언 — 에이전트 · set · 질문 중 하나라도 해석되지 않으면 None."""
        if node.agent is None or node.decision is None:
            return None
        manifest = self.manifests.get(agent_name(node.agent))
        if manifest is None or manifest.spec.decision is None:
            return None
        return self._resolve_node_question(manifest.spec.decision, node.decision)[1]

    def _resolve_node_question(
        self, declared: DecisionSpec, asked: NodeDecision
    ) -> tuple[str | None, QuestionDecl | None]:
        """(set ref, 질문 선언) — alias 가 없으면 (None, None), 질문이 없으면 (ref, None)."""
        alias, _, question_name = asked.question.partition(".")
        set_ref = {s.alias: s.ref for s in declared.sets}.get(alias)
        if set_ref is None:
            return None, None
        loaded = self.decisionsets.get(set_ref)
        if loaded is None:
            return set_ref, None
        return set_ref, loaded.manifest.spec.questions.get(question_name)

    def _decision_node_problem(
        self, declared: DecisionSpec | None, asked: NodeDecision
    ) -> tuple[ErrorCode, str, dict[str, Any]] | None:
        """decision 노드 하나의 문제 — (코드, 메시지, details), 없으면 None."""
        if declared is None:
            return ErrorCode.MOD_001, "decision node agent declares no spec.decision", {}
        set_ref, question = self._resolve_node_question(declared, asked)
        if set_ref is None:
            return ErrorCode.MOD_001, "question alias is not a declared set", {}
        if set_ref not in self.decisionsets:
            return None  # 해석 실패는 module_refs 가, 읽기 실패는 호출자가 보고한다
        if question is None:
            return (
                ErrorCode.MOD_001,
                "question is not declared in the decisionset",
                {"module_ref": set_ref},
            )
        slots, given = set(question.state), set(asked.state)
        if slots != given:
            return (
                ErrorCode.MOD_004,
                "decision node state does not match the question state slots",
                {"module_ref": set_ref, "slots": sorted(slots), "node_state": sorted(given)},
            )
        return None

    def _check_decisions(self) -> list[Finding]:
        """결정 모델 선언이 닫혀 있는지 (01 Contract Validation 9, 02 Manifest Rules 8).

        - provider 가 설정 ``decision.providers`` 에 있는가 (``VAL_002`` — 모델 provider 와 같은 결)
        - provider 의 locales 가 각 decisionset 의 ``locale`` 을 지원하는가 (``MOD_003``)
        - 쓰임의 ``alias.question`` 이 sets 의 alias · 질문으로 해석되는가 (``MOD_001``)
        - 쓰임의 질문이 ``predicate`` 인가 (``MOD_003``)

        해석되지 않은 set ref 는 module_refs 가 보고하므로 그 set 의 질문 · locale 은 건너뛴다.
        """
        findings: list[Finding] = []
        for name, manifest in self.manifests.items():
            decision = manifest.spec.decision
            if decision is not None:
                findings.extend(
                    Finding(
                        check="decision", code=code, message=message, details={"agent": name, **d}
                    )
                    for code, message, d in self._decision_problems(decision)
                )
        return findings

    def _decision_problems(
        self, decision: DecisionSpec
    ) -> Iterator[tuple[ErrorCode, str, dict[str, Any]]]:
        """에이전트 하나의 결정 선언 문제 — (코드, 메시지, details).

        선언 값은 싣지 않는다 (state 조각 이름은 계약이라 싣는다).
        """
        locales = self.decision_providers.get(decision.provider)
        if locales is None:
            yield (
                ErrorCode.VAL_002,
                "decision provider is not configured in decision.providers",
                {"provider": decision.provider},
            )
        sets = {s.alias: s.ref for s in decision.sets}
        for ref in sets.values():
            loaded = self.decisionsets.get(ref)
            if (
                locales is not None
                and loaded is not None
                and loaded.manifest.spec.locale not in locales
            ):
                yield (
                    ErrorCode.MOD_003,
                    "decision provider does not support the decisionset locale",
                    {"provider": decision.provider, "module_ref": ref},
                )
        for use, question in decision.questions():
            alias, _, question_name = question.partition(".")
            set_ref = sets.get(alias)
            if set_ref is None:
                yield ErrorCode.MOD_001, "question alias is not a declared set", {"use": use}
                continue
            loaded = self.decisionsets.get(set_ref)
            if loaded is None:
                continue  # 해석 실패는 module_refs 가, 읽기 실패는 호출자가 보고한다
            declared = loaded.questions.get(question_name)
            details: dict[str, Any] = {"use": use, "module_ref": set_ref}
            if declared is None:
                yield ErrorCode.MOD_001, "question is not declared in the decisionset", details
                continue
            if declared.kind is not QuestionKind.PREDICATE:
                yield ErrorCode.MOD_003, f"{use} needs a predicate question", details
                continue
            slots = _USE_SLOTS.get(use)
            state = set(loaded.manifest.spec.questions[question_name].state)
            if slots is not None and state != slots:
                # agentd 기동이 같은 이유로 MOD_004 를 낸다 — 컨테이너를 띄우기 전에 앞당긴다
                yield (
                    ErrorCode.MOD_004,
                    "question state slots do not match the use",
                    {**details, "slots": sorted(state), "expected": sorted(slots)},
                )

    def _check_skillset_requirements(self, topologies: Sequence[GraphTopology]) -> list[Finding]:
        """스킬셋 ``requirements.txt`` 가 설치될 수 있는 조합인지 (#436, 04 Loading Isolation).

        requirements 는 커스텀 이미지 빌드가 설치한다 — declarative 에이전트는 base 이미지에 선언만
        마운트해 돌므로 설치할 곳이 없다. 런타임 pip install 은 금지라 거절하고, 배포가 대신 굽지
        않는다. 같은 패키지를 서로 다른 버전으로 고정한 스킬셋 조합도 거절한다.
        """
        findings = []
        # 이미지 거절은 이 배포가 띄우는 에이전트만 — 저장만 된 에이전트가 다른 그래프를 막지 않는다
        deployed = {
            agent_ref_parts(node.agent)[0]
            for topology in topologies
            for node in topology.spec.nodes
            if node.agent is not None
        }
        for name, manifest in self.manifests.items():
            requirements = {
                ref: self.skillset_requirements[ref]
                for ref in (s.ref for s in manifest.spec.skillsets)
                if self.skillset_requirements.get(ref)
            }
            if not requirements:
                continue
            if self.built_agents is not None and name in deployed and name not in self.built_agents:
                findings.append(
                    Finding(
                        check="skillset_requirements",
                        code=ErrorCode.MOD_002,
                        message=(
                            "skillset requirements need a custom image — declarative agents "
                            "run on the base image and nothing installs them; push build "
                            "materials and build the image"
                        ),
                        details={"agent": name, "skillsets": sorted(requirements)},
                    )
                )
            try:
                check_requirement_pins(name, requirements)
            except AaestroError as err:
                findings.append(
                    Finding(
                        check="skillset_requirements",
                        code=ErrorCode(err.code),
                        message=err.message,
                        details={"agent": name, **err.details},
                    )
                )
        return findings

    def _check_system_templates(self) -> list[Finding]:
        """`spec.entrypoint` 없는 에이전트의 promptset 이 ``system`` 을 선언하는지 (#445).

        agentd 기동이 같은 이유로 거절한다 — 컨테이너를 띄운 뒤에야 아는 것을 앞당긴다. 검사는
        `check_system_template` 하나를 둘이 쓴다 (노드 템플릿 검사와 같은 방식). 배포 검증은
        이미지의 실행기 선택 (echo) 을 알 수 없어 entrypoint 없는 에이전트 전부를 본다.
        템플릿 본문은 읽지 않는다 — 빈 렌더는 agentd 기동이 거절한다.
        """
        findings = []
        for name, manifest in self.manifests.items():
            if manifest.spec.entrypoint is not None:
                continue
            ref = manifest.spec.promptset.ref
            promptset = self.promptsets.get(ref)
            if promptset is None:
                continue  # 해석 실패는 module_refs 가 보고한다
            try:
                check_system_template(name, ref, promptset.spec.templates)
            except AaestroError as err:
                findings.append(
                    Finding(
                        check="system_template",
                        code=ErrorCode(err.code),
                        message=err.message,
                        details={"agent": name, "module_ref": ref},
                    )
                )
        return findings

    # --- 3. 그룹 소속 -----------------------------------------------------

    def _check_groups(self) -> list[Finding]:
        """선언된 그룹이 존재하는지, 예약 그룹을 직접 선언하지 않았는지."""
        findings = []
        for name, manifest in self.manifests.items():
            declared = manifest.metadata.group
            if declared is None:
                continue
            if declared == RESERVED_GLOBAL_GROUP:
                findings.append(
                    Finding(
                        check="groups",
                        code=ErrorCode.CFG_002,
                        message="agents must not declare the reserved global group",
                        details={"agent": name, "group": declared},
                    )
                )
                continue
            if declared not in self.groups:
                findings.append(
                    Finding(
                        check="groups",
                        code=ErrorCode.CFG_002,
                        message=f"agent belongs to an unknown group: {declared}",
                        details={"agent": name, "group": declared},
                    )
                )
        return findings

    # --- 4. env_allowlist 해석 --------------------------------------------

    def _check_env_allowlists(
        self, topologies: Sequence[GraphTopology], warnings: list[Finding]
    ) -> list[Finding]:
        """각 env 키가 기동과 같은 계획 (`plan_secrets`) 으로 해석되는지."""
        findings: list[Finding] = []
        deployed = _deployed_agents(topologies)
        source = self.secrets
        keys = source.keys if source is not None else None
        for name, manifest in self.manifests.items():
            declared_group = manifest.metadata.group
            try:
                plan = plan_secrets(
                    manifest,
                    groups=self.groups,
                    keys=keys,
                    proxied=self.providers is not None,
                    # 사용자 규칙은 띄울 에이전트에만 — 쉬는 선언이 남의 배포를 막지 않게
                    user_owned=name in deployed and self._user_owned(name),
                )
            except AaestroError as err:
                self._source_failure(name, err, findings, warnings)
                continue
            # 계획된 키 파일만 본다 — 쓰지 않는 키의 파일이 깨져도 배포는 막히지 않는다.
            # 키마다 따로 기록하고 이어 간다 — 한 키의 실패가 다른 키 · 미해석 보고를 가리지 않게
            for planned in plan.resolved:
                if source is None:
                    break
                try:
                    source.check(planned.scope, planned.owner, planned.key, index=planned.index)
                except AaestroError as err:
                    self._source_failure(name, err, findings, warnings)
            for index in plan.unresolved:
                # 키 이름이 아니라 위치로 가리킨다 (#386) — env 키 자리에 비밀 값 자체를 적는 실수가
                # 드물지 않고, 스키마는 그 문자열을 통과시킨다. manifest 의 같은 검사와 맞춘다
                findings.append(
                    Finding(
                        check="env_allowlist",
                        code=ErrorCode.CFG_002,
                        message=(
                            "env key cannot be resolved in any scope: "
                            f"spec.runtime.env_allowlist[{index}]"
                        ),
                        details={"agent": name, "index": index, "group": declared_group},
                    )
                )
        return findings

    def _source_failure(
        self, name: str, err: AaestroError, findings: list[Finding], warnings: list[Finding]
    ) -> None:
        """원천 에러를 finding 으로 — 호스트에 따라 갈리는 실패는 lenient 면 경고다."""
        if self.secrets_lenient and HOST_DEPENDENT_KEYS & err.details.keys():
            # 표지는 OS 읽기 실패 · 소유자 판정에만 붙는다 — 이 호스트 · 사용자의 사정
            warnings.append(
                Finding(
                    check="env_allowlist",
                    code=ErrorCode(err.code),
                    message=f"env_allowlist check skipped: {err.message}",
                    details={"agent": name, **err.details},
                )
            )
            return
        # 원천을 읽지 못함 (files 원천의 권한 · 링크) — details 에 값은 없다
        findings.append(
            Finding(
                check="env_allowlist",
                code=ErrorCode(err.code),
                message=err.message,
                details={"agent": name, **err.details},
            )
        )

    def _user_owned(self, name: str) -> bool:
        return self.user_owned is not None and self.user_owned(name)

    def _check_external_access(self, topologies: Sequence[GraphTopology]) -> list[Finding]:
        """배포할 사용자 에이전트의 외부 접속이 지금 지문으로 승인됐는지 (#1108)."""
        if self.external_approved is None:
            return []
        findings: list[Finding] = []
        for name in sorted(_deployed_agents(topologies)):
            manifest = self.manifests.get(name)
            if manifest is None or not self._user_owned(name):
                continue
            targets = external_targets(manifest)
            if targets and not self.external_approved(name, external_fingerprint(targets)):
                findings.append(
                    Finding(
                        check="external_access",
                        code=ErrorCode.ACC_001,
                        message=f"external access of agent {name} is not approved by the operator",
                        details={
                            "kind": "external_access_pending",
                            "agent": name,
                            "targets": shown_targets(targets),
                        },
                    )
                )
        return findings

    # --- 5. connections --------------------------------------------------

    def _check_connections(self, topology: GraphTopology) -> list[Finding]:
        """allowlist 의 caller/callee 가 모두 그래프 노드인지, callee 가 A2A 를 여는지."""
        findings = []
        node_ids = {node.id for node in topology.spec.nodes}

        for connection in topology.spec.connections:
            for role, node_id in (("caller", connection.caller), ("callee", connection.callee)):
                if node_id not in node_ids:
                    findings.append(
                        Finding(
                            check="connections",
                            code=ErrorCode.GRAPH_001,
                            message=f"connection {role} is not a graph node: {node_id}",
                            details={"graph": topology.metadata.name, role: node_id},
                        )
                    )
            findings.extend(self._check_callee_accepts_a2a(topology, connection))
        return findings

    def _check_callee_accepts_a2a(self, topology: GraphTopology, connection: Any) -> list[Finding]:
        """Peer 호출을 받으려면 callee 가 ``a2a.enabled`` 여야 한다 (03 Rule 5)."""
        node = next((n for n in topology.spec.nodes if n.id == connection.callee), None)
        if node is None or node.agent is None:
            return []

        manifest = self.manifests.get(agent_name(node.agent))
        if manifest is None or manifest.spec.a2a.enabled:
            return []

        return [
            Finding(
                check="connections",
                code=ErrorCode.A2A_004,
                message=f"connection callee does not enable a2a: {connection.callee}",
                details={
                    "graph": topology.metadata.name,
                    "a2a_caller": connection.caller,
                    "a2a_callee": connection.callee,
                },
            )
        ]

    # --- 6. mode 별 토폴로지 규칙 ------------------------------------------

    def _check_mode_rules(self, topology: GraphTopology) -> list[Finding]:
        """mission 은 END 도달, service 는 idle 정책 — 검증기에 위임한다.

        state 필드 이름도 넘겨 ``input_map`` · ``decision.state`` 참조와 노드의
        ``output_map`` 대상 (모든 노드) 을 본다. 스키마를 해석하지 못하면 그 검사만 건너뛴다 —
        해석 실패는 state_compaction · decision_outputs 와 run 시작이 보고한다.
        """
        try:
            fields: frozenset[str] | None = state_fields(
                resolve_graph_state(topology.spec.state, graph=topology.metadata.name)
            )
        except AaestroError:
            fields = None
        try:
            validate_topology(topology, state_fields=fields)
        except AaestroError as err:
            return [
                Finding(
                    check="mode_rules",
                    code=ErrorCode(err.code),
                    message=err.message,
                    details={"graph": topology.metadata.name, **err.details},
                )
            ]
        return []

    def _counted(self) -> Mapping[str, AgentManifest]:
        """합계 검사가 세는 에이전트 — 사용자 검증도 숨긴 에이전트를 포함한다 (#1108)."""
        return self.manifests if self.capacity_manifests is None else self.capacity_manifests

    # --- 7. A2A 포트 수용량 --------------------------------------------

    def _check_a2a_ports(self, topologies: Sequence[GraphTopology]) -> list[Finding]:
        """Verify the port range can seat every A2A-enabled agent.

        포트는 manifest 가 아니라 **runtime 이 범위에서 할당**하므로
        (03 Rule 2), 검증할 것은 선언 충돌이 아니라 **수용량**이다 —
        범위가 모자라면 마지막 에이전트가 기동에 실패한다. 레플리카마다 하나씩 센다.
        """
        counted = self._counted()
        exposed = sorted(name for name, manifest in counted.items() if manifest.spec.a2a.enabled)
        if not exposed or self.a2a_port_range is None:
            return []

        low, high = self.a2a_port_range
        available = high - low + 1
        # 레플리카마다 포트 하나 (#853)
        required = sum(counted[name].spec.runtime.replicas for name in exposed)
        if required <= available:
            return []

        return [
            Finding(
                check="a2a_ports",
                code=ErrorCode.CFG_002,
                message="a2a port range cannot seat every exposed agent",
                details={
                    "port_range": [low, high],
                    "available": available,
                    "required": required,
                    # 숨긴 에이전트 이름은 싣지 않는다 (#1108) — 숫자는 전체 합계
                    "agents": [n for n in exposed if n in self.manifests],
                },
            )
        ]

    # --- 8. quota ---------------------------------------------------------

    def _check_quotas(self) -> list[Finding]:
        """그룹별 합계가 quota 이내인지, 전체가 호스트 한도 이내인지."""
        findings = []
        counted = self._counted()

        for group_name, group in self.groups.items():
            members = [m for m in counted.values() if m.group == group_name]
            try:
                check_group_quota(group, members)
            except AaestroError as err:
                findings.append(
                    Finding(
                        check="quotas",
                        code=ErrorCode(err.code),
                        message=err.message,
                        details={"group": group_name, **err.details},
                    )
                )

        try:
            check_host_capacity(
                counted.values(),
                cpu_cores=self.host_cpu_cores,
                memory_bytes=self.host_memory_bytes,
            )
        except AaestroError as err:
            findings.append(
                Finding(
                    check="quotas",
                    code=ErrorCode(err.code),
                    message=err.message,
                    details=dict(err.details),
                )
            )
        return findings

    # --- 10. 모델 provider -------------------------------------------------

    def _check_model_providers(self, topologies: Sequence[GraphTopology]) -> list[Finding]:
        """Every model provider — primary and fallback — must be reachable.

        manifest 의 모든 provider 가 알려진 논리 호스트를 갖고 프록시 upstream 에 있는지,
        노드 override 로 해석된 모델도 같은지 본다. 런타임에 fallback 을 시도했다가
        프록시가 거절하는 것은 조용한 실패다 — 그것을 배포로 앞당긴다.
        """
        findings = []
        for name, manifest in self.manifests.items():
            direct = manifest.spec.model.credential == "subscription"
            for provider in sorted(manifest.spec.model.providers()):
                problem = self._provider_problem(provider, direct=direct)
                if problem is not None:
                    findings.append(
                        Finding(
                            check="model_providers",
                            code=ErrorCode.VAL_002,
                            message=problem,
                            details={"agent": name, "provider": provider},
                        )
                    )
        for topology in topologies:
            findings.extend(self._check_node_models(topology))
        return findings

    def _provider_problem(self, provider: str, *, direct: bool = False) -> str | None:
        """provider 하나가 배포 가능한지 — 문제가 있으면 그 메시지.

        ``direct`` (구독 직결, #1099) 는 프록시가 모델 호출을 종단하지 않아 upstream 을 묻지 않는다.
        """
        if provider not in MODEL_PROVIDERS:
            return f"unknown model provider: {provider}"
        if not direct and self.providers is not None and provider not in self.providers:
            return f"model provider is not an egress proxy upstream: {provider}"
        return None

    def _check_node_models(self, topology: GraphTopology) -> list[Finding]:
        """노드 override 로 해석된 모델의 provider 가 manifest 선언 안에 있는지."""
        findings = []
        for node in topology.spec.nodes:
            if node.agent is None or node.model is None:
                continue  # override 가 없으면 manifest 검사가 이미 본 것과 같다
            bound = agent_name(node.agent)
            manifest = self.manifests.get(bound)
            if manifest is None:
                continue  # agent_refs 가 이미 보고했다
            details = {"graph": topology.metadata.name, "node_id": node.id, "agent": bound}
            try:
                resolved = manifest.spec.model.overridden(node.model)
            except ValidationError as err:
                reasons = "; ".join(p["problem"] for p in field_problems(err))
                findings.append(
                    Finding(
                        check="model_providers",
                        code=ErrorCode.VAL_002,
                        message=f"node model override does not resolve to a valid model: {reasons}",
                        details=details,
                    )
                )
                continue
            # manifest 가 선언한 provider 는 manifest 검사가 이미 봤다 — 중복 보고 방지.
            # 집합 밖 provider 는 runtime.egress 에 호스트가 있어도 거절한다 (이그레스 판정 기본값은
            # manifest provider 집합에서 도출되고 배포 요청도 같은 경로다)
            for provider in sorted(resolved.providers() - manifest.spec.model.providers()):
                problem = self._provider_problem(provider) or (
                    "node model override uses a provider the agent manifest "
                    f"does not declare: {provider}"
                )
                findings.append(
                    Finding(
                        check="model_providers",
                        code=ErrorCode.VAL_002,
                        message=problem,
                        details={**details, "provider": provider},
                    )
                )
        return findings


def validate_deployment(
    topologies: Iterable[GraphTopology],
    *,
    manifests: Mapping[str, AgentManifest],
    groups: Mapping[str, GroupManifest] | None = None,
    capacity_manifests: Mapping[str, AgentManifest] | None = None,
    resolvable_refs: Iterable[str] = (),
    promptsets: Mapping[str, PromptsetManifest] | None = None,
    memorysets: Mapping[str, LoadedMemoryset] | None = None,
    decisionsets: Mapping[str, LoadedDecisionset] | None = None,
    skillpacks: Mapping[str, LoadedSkillpack] | None = None,
    decision_providers: Mapping[str, frozenset[str]] | None = None,
    skillset_requirements: Mapping[str, tuple[SkillsetRequirement, ...]] | None = None,
    built_agents: Iterable[str] | None = None,
    secrets: SecretSource | None = None,
    secrets_lenient: bool = False,
    host_cpu_cores: float | None = None,
    host_memory_bytes: int | None = None,
    a2a_port_range: tuple[int, int] | None = None,
    providers: frozenset[str] | None = None,
    state_artifacts: bool = False,
    durable_checkpointer: bool = True,
    user_owned: Callable[[str], bool] | None = None,
    external_approved: Callable[[str, str], bool] | None = None,
    channels: Mapping[str, ChannelManifest] | None = None,
    graph_names: Iterable[str] = (),
    agent_names: Iterable[str] = (),
) -> ValidationReport:
    """Validate a deployment against every contract check.

    배포를 12항목 계약 검증으로 확인합니다.

    Args:
        topologies: Graphs about to be deployed.
        manifests: Agent name to manifest.
        groups: Group name to manifest.
        capacity_manifests: Agents the A2A port and quota sums count — None counts ``manifests``.
            사용자 검증은 숨긴 에이전트까지 센다 (#1108).
        resolvable_refs: Module refs the registry resolves.
        promptsets: Promptset ref to its declaration — 노드 id 템플릿 검사 입력.
        memorysets: Memoryset ref to its loaded policy — memory 부착 검사 입력.
        decisionsets: Decisionset ref to its loaded questions — 결정 선언 검사 입력.
        skillpacks: Skillpack ref to its loaded pack — skill 이름 충돌 · scripts 경고 입력.
        decision_providers: Configured decision provider name to its locales.
        skillset_requirements: Skillset ref to its validated requirements lines (#436).
        built_agents: Agents with build materials — None skips the check (draft validation).
        secrets: The secret source launches read — None checks the group and global lists only.
        secrets_lenient: Turn an OS-level read failure or an owner check (``untrusted_owner``) of
            the source into a skipped check with a warning (CLI only). Owner failures stay
            failures when the caller strips their marker.
        host_cpu_cores: Host CPU ceiling.
        host_memory_bytes: Host memory ceiling.
        a2a_port_range: The runtime's allocatable A2A port range.
        providers: Egress proxy upstream names — None when there is no proxy.
        state_artifacts: Whether ``orchestrator.state_artifact_root`` is configured —
            없으면 ``summarize`` 압축을 선언한 그래프를 거절합니다.
        user_owned: Agent name to whether a regular user owns it (#1108) — None treats all as
            the operator's.
        external_approved: (agent, fingerprint) to whether the operator approved its outside
            reach (#1108) — None skips the check.

    Returns:
        The validation report.
    """
    validator = DeployValidator(
        manifests=manifests,
        capacity_manifests=capacity_manifests,
        groups=dict(groups or {}),
        resolvable_refs=frozenset(resolvable_refs),
        promptsets=dict(promptsets or {}),
        memorysets=dict(memorysets or {}),
        decisionsets=dict(decisionsets or {}),
        skillpacks=dict(skillpacks or {}),
        decision_providers=dict(decision_providers or {}),
        skillset_requirements=dict(skillset_requirements or {}),
        built_agents=None if built_agents is None else frozenset(built_agents),
        secrets=secrets,
        secrets_lenient=secrets_lenient,
        host_cpu_cores=host_cpu_cores,
        host_memory_bytes=host_memory_bytes,
        a2a_port_range=a2a_port_range,
        providers=providers,
        state_artifacts=state_artifacts,
        durable_checkpointer=durable_checkpointer,
        user_owned=user_owned,
        external_approved=external_approved,
        channels=dict(channels or {}),
        graph_names=frozenset(graph_names),
        agent_names=frozenset(agent_names),
    )
    return validator.validate(list(topologies))


def _deployed_agents(topologies: Sequence[GraphTopology]) -> set[str]:
    """배포가 띄우는 에이전트 — 노드의 에이전트 (runtime `_agents_of` 와 같은 집합)."""
    return {agent_name(n.agent) for t in topologies for n in t.spec.nodes if n.agent}


__all__ = [
    "DeployValidator",
    "Finding",
    "GraphMode",
    "ValidationReport",
    "external_fingerprint",
    "external_targets",
    "shown_targets",
    "validate_deployment",
]
