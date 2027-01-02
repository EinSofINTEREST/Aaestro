"""The ``aaestro`` command-line interface.

운영자가 프레임워크를 다루는 표면. 명령은 얇게 유지하고 판단은 각 레이어에
위임한다 — CLI 가 로직을 들고 있으면 API/대시보드에서 같은 것을 다시 만들어야
한다.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import shlex
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pydantic import ValidationError

from aaestro.authoring import Author
from aaestro.catalog import MODULE_TYPES, Catalog, Problem, load_yaml, parse_declaration
from aaestro.cli.control import CONTROL_TOKEN_ENV, DEFAULT_CONTROL_URL
from aaestro.cli.integrity import (
    ObservedState,
    dangling_module_refs,
    ghost_containers,
    orphan_checkpoints,
)
from aaestro.config import (
    DEFAULT_CONFIG_DIR,
    ENVIRONMENT_ENV,
    config_error,
    load_config,
    resolve_environment,
)
from aaestro.core.agent import DIRECT_RUN_PREFIX
from aaestro.core.errors import (
    AaestroError,
    ErrorCategory,
    ErrorCode,
    field_problems,
    raise_detached,
)
from aaestro.core.identifiers import identifier_problem
from aaestro.core.startup import refuse_unsendable_credential
from aaestro.core.topology import GraphTopology
from aaestro.decision.calibrate import (
    DEFAULT_TARGET_PRECISION,
    calibrate,
    format_report,
    oracle_for,
    read_label_sets,
    write_report,
)
from aaestro.decision.providers.registry import adapter_for
from aaestro.deploy import ValidationReport
from aaestro.modules.decisionset import DecisionsetLoader
from aaestro.modules.registry import ModuleRegistry
from aaestro.observability.logging import configure
from aaestro.orchestrator.models import CatalogModels, resolve_node_model
from aaestro.runtime.secret_source import SecretSource, open_secret_source

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from aaestro.decision.calibrate import QuestionSets
    from aaestro.decision.providers.registry import DecisionProvider
    from aaestro.modules.decisionset import LoadedDecisionset

EXIT_OK = 0
EXIT_FAILED = 1
"""검증/점검 실패 — 운영 스크립트가 분기할 수 있도록 0 과 구분한다."""

EXIT_USAGE = 2

EXIT_WAITING = 3
"""승인 게이트에서 사람의 결정을 기다린다 — 실패도 완료도 아니라 스크립트가 따로 분기한다 (#362)."""

BUILD_POLL_S = 2.0
"""`agent-build --wait` 의 조회 간격 — 빌드는 분 단위라 촘촘히 물을 이유가 없다."""

DEFAULT_BUILD_TIMEOUT_S = 1800.0
MAX_INVOKE_TIMEOUT_S = 7 * 24 * 3600.0
DEFAULT_INVITE_DAYS = 7
MAX_INVITE_DAYS = 30
"""초대 수명 — 서버 상한 (`orchestrator/accounts.py` MAX_INVITE_TTL_S, 30일) 과 같다."""
"""`agent-invoke --timeout-s` 상한 — 서버 (`TaskConfig`) 에는 상한이 없지만 너무 큰 값은 요청 대기
상한 계산 (소켓 timeout) 에서 터진다. 일주일을 넘는 동기 호출은 stream 으로 보낸다."""

_SKIPPED_MATERIAL_PARTS = frozenset({"__pycache__", ".git", ".venv", "node_modules"})


def validate_root(
    root: Path,
    topologies: Sequence[GraphTopology],
    *,
    a2a_port_range: tuple[int, int] | None = None,
    providers: frozenset[str] | None = None,
    state_artifacts: bool = False,
    durable_checkpointer: bool = True,
    catalog: Catalog | None = None,
    host_cpu_cores: float | None = None,
    host_memory_bytes: int | None = None,
    decision_providers: Mapping[str, frozenset[str]] | None = None,
    secrets: SecretSource | None = None,
    secrets_lenient: bool = False,
) -> ValidationReport:
    """Validate topologies against the repository's declarations.

    저장소 선언을 기준으로 토폴로지를 검증합니다.

    세 명령(`deploy` / `validate` / `run`)이 **같은 입력으로 같은 판정**을
    내리도록 한 곳에 모읍니다 — 흩어지면 한 명령만 통과하는 상태가 생깁니다.
    """
    # 조립은 Author.validate 한 곳 — CLI 는 지목한 그래프만 판정한다 (with_saved_graphs=False)
    author = Author(
        catalog=catalog or Catalog.under(root),
        a2a_port_range=a2a_port_range,
        providers=providers,
        # state 압축(summarize)의 원문 저장소가 있는지 — 없으면 그런 그래프는 거절된다 (#371)
        state_artifacts=state_artifacts,
        durable_checkpointer=durable_checkpointer,
        # 호스트 총량 상한 — 서버와 같은 설정을 읽어 "로컬은 통과, 배포는 거절" 을 막는다 (#646)
        host_cpu_cores=host_cpu_cores,
        host_memory_bytes=host_memory_bytes,
        # 결정 provider — 서버와 같은 설정 키다 (#593). 없으면 spec.decision 이 거절된다
        decision_providers=dict(decision_providers or {}),
        secrets=secrets,
        secrets_lenient=secrets_lenient,
    )
    return author.validate(graphs=topologies, with_saved_graphs=False)


def catalog_for(args: argparse.Namespace, root: Path) -> Catalog:
    """The declarations this invocation reads — the configured ``registry.roots``.

    설정의 ``registry.roots`` 를 레포 루트 기준으로 읽는다 — control plane 과 같은 선언
    트리여야 한다. 설정 디렉토리가 없으면 기본 배치다 (`state_artifact_root_for` 와 같은 규칙).
    """
    if not Path(getattr(args, "config_dir", DEFAULT_CONFIG_DIR)).is_dir():
        return Catalog.under(root)
    config = load_config(
        resolve_environment(getattr(args, "environment", None)),
        config_dir=getattr(args, "config_dir", DEFAULT_CONFIG_DIR),
    )
    return Catalog.from_config(config.registry.roots, base=root)


def node_models(catalog: Catalog, topologies: Sequence[GraphTopology]) -> list[dict[str, Any]]:
    """Resolve each agent node's model, for display.

    에이전트 노드마다 해석된 모델 (manifest 기본값 위에 노드 override). 매니페스트가 없거나
    해석 결과가 무효인 노드는 건너뛴다 — 검증이 그 이유를 보고한다.
    """
    resolved: list[dict[str, Any]] = []
    for topology in topologies:
        for node in topology.spec.nodes:
            try:
                model = resolve_node_model(catalog, node)
            except (AaestroError, ValidationError):
                continue
            if model is None:
                continue
            resolved.append(
                {
                    "graph": topology.metadata.name,
                    "node_id": node.id,
                    "agent": node.agent,
                    "provider": model.provider,
                    "name": model.name,
                    "fallbacks": [
                        {"provider": f.provider, "name": f.name, "on": list(f.on)}
                        for f in model.fallbacks
                    ],
                    "source": "manifest" if node.model is None else "node",
                }
            )
    return resolved


def _model_line(entry: dict[str, Any]) -> str:
    """`graph/node: provider/name → fallback, ... (출처)` — 사람이 읽는 한 줄."""
    line = f"{entry['graph']}/{entry['node_id']}: {entry['provider']}/{entry['name']}"
    if entry["fallbacks"]:
        line += " → " + ", ".join(f"{f['provider']}/{f['name']}" for f in entry["fallbacks"])
    source = "node override" if entry["source"] == "node" else "manifest"
    return f"{line} ({source})"


def models_entry(
    catalog: Catalog, topologies: Sequence[GraphTopology], *, as_json: bool
) -> list[Any]:
    """`models` payload 항목 — JSON 은 구조화된 목록, 텍스트는 노드마다 한 줄."""
    resolved = node_models(catalog, topologies)
    return resolved if as_json else [_model_line(entry) for entry in resolved]


def emit(payload: dict[str, Any], *, as_json: bool) -> None:
    """Print a command result.

    명령 결과를 출력합니다 — ``--json`` 은 스크립트가 파싱할 수 있는 형태입니다.
    """
    if as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return

    for key, value in payload.items():
        if isinstance(value, list):
            print(f"{key}:")
            for item in value:
                print(f"  - {item}")
        else:
            print(f"{key}: {value}")


def cmd_deploy(args: argparse.Namespace) -> int:
    """Validate a deployment before anything starts.

    배포 전 계약을 검증합니다. **검증 실패 시 아무것도 기동하지 않습니다** —
    이것이 이 명령의 요점입니다.
    """
    root = Path(args.root)
    topology = parse_declaration(Path(args.graph), GraphTopology)
    catalog = catalog_for(args, root)
    manifests = catalog.agents().items

    report = validate_root(
        root,
        [topology],
        a2a_port_range=args.a2a_port_range,
        providers=args.providers,
        state_artifacts=state_artifact_root_for(args) is not None,
        durable_checkpointer=durable_checkpointer_for(args),
        catalog=catalog,
        **host_limits_for(args),
        **decision_providers_for(args),
        **secret_source_for(args, root),
    )

    # 경고는 실패가 아니다 — 판정(status · 종료 코드)을 바꾸지 않고, 있을 때만 싣는다
    warnings = [
        *catalog.modules("skillpacks").warnings,
        *(_finding_line(f) for f in report.warnings),
    ]
    emit(
        {
            "graph": topology.metadata.name,
            "validated": len(manifests),
            "status": "ok" if report.ok else "failed",
            "failures": [_finding_line(f) for f in report.findings],
            "models": models_entry(catalog, [topology], as_json=args.json),
            **({"warnings": warnings} if warnings else {}),
        },
        as_json=args.json,
    )
    return EXIT_OK if report.ok else EXIT_FAILED


def _finding_line(finding: Any) -> str:
    """finding 한 줄 — 카탈로그 finding 은 파일 경로 · 읽기 실패 사유 · 필드 목록까지 싣는다.

    메시지만 있으면 운영자는 어느 파일의 어느 키인지 알 수 없다. ``--json`` 도 같은 문자열이다.
    """
    details = finding.details or {}
    line = f"{finding.check}: {finding.message}"
    if details.get("path"):
        line += f" [{details['path']}]"
    if details.get("reason"):
        line += f"; {details['reason']}"
    for entry in details.get("errors", ()):
        line += f"; {entry['field']}: {entry['problem']}"
    return line


def _problem_line(problem: Problem) -> str:
    """One line for a declaration that could not be read: file, code, and which key.

    읽지 못한 선언 한 줄 — 어느 파일이 왜, 스키마 위반이면 어느 키가 왜.
    """
    return (
        f"{problem.path}: [{problem.code}] {problem.message}"
        + (f"; {problem.reason}" if problem.reason else "")
        + "".join(f"; {e['field']}: {e['problem']}" for e in problem.errors)
    )


def cmd_validate(args: argparse.Namespace) -> int:
    """Validate every graph in the repository.

    저장소의 모든 그래프를 검증합니다 — 배포 전 일괄 점검용입니다.
    """
    root = Path(args.root)
    catalog = catalog_for(args, root)
    manifests = catalog.agents().items
    # 깨진 그래프 하나가 나머지 검증을 막지 않는다 — 일괄 점검은 전부 보고 전부 말한다
    graphs = catalog.graphs()
    topologies = [graphs.items[name] for name in sorted(graphs.items)]

    report = validate_root(
        root,
        topologies,
        a2a_port_range=args.a2a_port_range,
        providers=args.providers,
        state_artifacts=state_artifact_root_for(args) is not None,
        durable_checkpointer=durable_checkpointer_for(args),
        catalog=catalog,
        **host_limits_for(args),
        **decision_providers_for(args),
        **secret_source_for(args, root),
    )
    ok = report.ok and not graphs.problems

    # 경고는 실패가 아니다 — 판정(status · 종료 코드)을 바꾸지 않고, 있을 때만 싣는다
    warnings = [
        *catalog.modules("skillpacks").warnings,
        *(_finding_line(f) for f in report.warnings),
    ]
    emit(
        {
            "graphs": len(topologies),
            "agents": len(manifests),
            "status": "ok" if ok else "failed",
            "failures": [
                *(_problem_line(p) for p in graphs.problems),
                *(_finding_line(f) for f in report.findings),
            ],
            "models": models_entry(catalog, topologies, as_json=args.json),
            **({"warnings": warnings} if warnings else {}),
        },
        as_json=args.json,
    )
    return EXIT_OK if ok else EXIT_FAILED


def cmd_status(args: argparse.Namespace) -> int:
    """Summarise what is declared in the repository.

    저장소에 선언된 것을 요약합니다. 실행 중 상태 조회는 runtime 연결이
    필요하므로, 이 명령은 **선언 상태**를 보고합니다.
    """
    catalog = catalog_for(args, Path(args.root))
    agents, groups, graphs = catalog.agents(), catalog.groups(), catalog.graphs()

    payload: dict[str, Any] = {
        "agents": sorted(agents.items),
        "groups": sorted(groups.items),
        "graphs": sorted(graphs.items),
        "modules": sorted(catalog.module_refs()),
    }
    # 표시 이름은 있을 때만 — 이름 목록과 같은 순서로, 없는 선언은 이름을 대신 보인다
    for key, found in (("agent", agents.items), ("graph", graphs.items)):
        labels = {name: item.metadata.display_name for name, item in found.items()}
        if any(labels.values()):
            payload[f"{key}_display_names"] = [labels[n] or n for n in sorted(labels)]
    # 깨진 선언은 조용히 빼지 않는다 — 운영자가 빠진 줄 모른다
    # 모듈도 같다: 스키마가 깨진 모듈은 목록에서 빠지므로 여기서 말하지 않으면 그냥 사라진다
    problems = [
        *agents.problems,
        *groups.problems,
        *graphs.problems,
        *(p for module_type in MODULE_TYPES for p in catalog.modules(module_type).problems),
    ]
    if problems:
        payload["problems"] = [_problem_line(p) for p in problems]
    emit(payload, as_json=args.json)
    return EXIT_OK if not problems else EXIT_FAILED


def cmd_config(args: argparse.Namespace) -> int:
    """Show the resolved configuration for an environment.

    환경의 해석된 설정을 보여줍니다 — 환경변수 오버라이드가 반영된 결과입니다.
    """
    config = load_config(resolve_environment(args.environment), config_dir=args.config_dir)
    emit(config.model_dump(mode="json"), as_json=True)
    return EXIT_OK


def cmd_check(args: argparse.Namespace) -> int:
    """Report integrity discrepancies.

    기록과 실체의 불일치를 보고합니다. 입력은 운영 도구가 수집한 상태를
    받습니다 — CLI 가 저장소나 Docker 에 직접 붙지 않습니다.
    """
    document = load_yaml(Path(args.state))
    try:
        state = ObservedState.model_validate(document)
    except ValidationError as err:
        # 값은 비밀일 수 있어 필드 경로와 사유만 싣는다 (field_problems)
        raise_detached(config_error("invalid state document", errors=field_problems(err)))

    found = [
        *orphan_checkpoints(state.runs, state.checkpoints),
        *dangling_module_refs(state.deployed_refs, state.resolvable_refs),
        *ghost_containers(state.running, state.known_agents),
    ]

    emit(
        {
            "status": "ok" if not found else "discrepancies",
            "discrepancies": [f"{d.kind}: {d.subject} — {d.detail}" for d in found],
        },
        as_json=args.json,
    )
    return EXIT_OK if not found else EXIT_FAILED


def checkpointer_for(args: argparse.Namespace) -> Any:
    """Open the checkpointer a run should use — an async context manager.

    설정이 backend 와 URL 을 쥐고, ``--checkpointer`` 는 override 입니다.
    URL 을 받을 자리가 없어 `--checkpointer postgres` 가 **어떤 조합으로도**
    동작하지 않았습니다 (#220) — `configs/prod.yaml` 의 `checkpointer: postgres`
    선언도 도달 불가능했습니다.

    자격증명은 파일에 굽지 않는 것이 기본이므로 URL 은
    ``AAESTRO_ORCHESTRATOR__CHECKPOINTER_URL`` 로 덮어쓸 수 있습니다.
    """
    from aaestro.orchestrator.checkpoint import open_checkpointer

    orchestrator = orchestrator_config(args)
    return open_checkpointer(
        args.checkpointer or orchestrator.checkpointer,
        url=orchestrator.checkpointer_url,
    )


def orchestrator_config(args: argparse.Namespace) -> Any:
    """Resolve the orchestrator settings this invocation should use."""
    return load_config(
        resolve_environment(getattr(args, "environment", None)),
        config_dir=getattr(args, "config_dir", DEFAULT_CONFIG_DIR),
    ).orchestrator


def decision_timeout_for(args: argparse.Namespace) -> float:
    """설정 ``decision.timeout_s`` — 결정 노드 태스크 timeout 의 기준 (2배)."""
    return load_config(
        resolve_environment(getattr(args, "environment", None)),
        config_dir=getattr(args, "config_dir", DEFAULT_CONFIG_DIR),
    ).decision.timeout_s


def state_artifact_root_for(args: argparse.Namespace) -> str | None:
    """Where state-compaction originals go for this invocation.

    state 압축 원문 저장소의 경로 — ``--state-artifact-root`` 가 있으면 그것, 없으면 설정의
    ``orchestrator.state_artifact_root``. `deploy` · `validate` · `run` 이 **같은 답** 을 써야
    한다: 한 명령만 설정을 읽으면 검증은 거절하는데 실행은 되는 상태가 생긴다.

    설정 디렉토리 자체가 없으면 설정이 없는 것이다 — 선언만 검증하는 저장소에서 `validate`
    가 설정 파일을 요구하지 않게 한다. 디렉토리가 있는데 읽지 못하면 그 오류는 그대로 낸다.
    """
    explicit: str | None = getattr(args, "state_artifact_root", None)
    if explicit is not None:
        return explicit
    if not Path(getattr(args, "config_dir", DEFAULT_CONFIG_DIR)).is_dir():
        return None
    root: str | None = orchestrator_config(args).state_artifact_root
    return root


def durable_checkpointer_for(args: argparse.Namespace) -> bool:
    """Whether the configured checkpointer outlives the process (#1001).

    설정의 ``orchestrator.checkpointer`` 가 memory 가 아닌지 — 서버가 열 checkpointer 의 종류와
    같은 설정 키다. 설정 디렉토리가 없으면 기본값 (memory) 이다.
    """
    if not Path(getattr(args, "config_dir", DEFAULT_CONFIG_DIR)).is_dir():
        return False
    kind: str = orchestrator_config(args).checkpointer
    return kind != "memory"


def host_limits_for(args: argparse.Namespace) -> dict[str, Any]:
    """The host ceiling from ``runtime.host_limits``, as `validate_root` keywords.

    설정의 호스트 총량 상한 — control plane 과 같은 키다 (#646). 설정 디렉토리가 없으면
    설정이 없는 것이라 비운다 (`state_artifact_root_for` 와 같은 규칙).
    """
    if not Path(getattr(args, "config_dir", DEFAULT_CONFIG_DIR)).is_dir():
        return {}
    limits = load_config(
        resolve_environment(getattr(args, "environment", None)),
        config_dir=getattr(args, "config_dir", DEFAULT_CONFIG_DIR),
    ).runtime.host_limits
    if limits is None:
        return {}
    return {"host_cpu_cores": limits.cpu_cores, "host_memory_bytes": limits.memory_bytes}


def decision_providers_for(args: argparse.Namespace) -> dict[str, Any]:
    """The configured ``decision.providers`` (name → locales), as `validate_root` keywords.

    `host_limits_for` 와 같은 규칙 — 설정 디렉토리가 없으면 비운다 (#593).
    """
    if not Path(getattr(args, "config_dir", DEFAULT_CONFIG_DIR)).is_dir():
        return {}
    providers = load_config(
        resolve_environment(getattr(args, "environment", None)),
        config_dir=getattr(args, "config_dir", DEFAULT_CONFIG_DIR),
    ).decision.providers
    return {"decision_providers": {n: frozenset(p.locales) for n, p in providers.items()}}


class _UnreadableSource:
    """The configured dir cannot be read from this host — every lookup fails like a read error.

    검증기가 "이 호스트에서 못 읽음" 으로 가려 경고하게 하는 자리 표시 원천이다.
    """

    def __init__(self, details: dict[str, Any]) -> None:
        self._details = details

    def _error(self) -> AaestroError:
        return AaestroError(
            category=ErrorCategory.CONFIG,
            code=ErrorCode.CFG_002,
            message="secret source cannot be read",
            details=self._details,
        )

    def keys(self, scope: Any, owner: str | None) -> frozenset[str]:
        raise self._error()

    def value(self, scope: Any, owner: str | None, key: str, *, index: int | None = None) -> str:
        raise self._error()

    def check(self, scope: Any, owner: str | None, key: str, *, index: int | None = None) -> None:
        raise self._error()


class _OwnerStrict:
    """Re-raise a source's ``untrusted_owner`` failure without the host-dependent marker.

    원천 루트가 이 사용자 소유면 control plane 도 같은 사용자라 안쪽의 남의 소유는 서버도
    거절한다 — 표지를 떼어 검증기가 경고로 건너뛰지 않고 실패로 세게 한다.
    """

    def __init__(self, inner: SecretSource) -> None:
        self._inner = inner

    def _strip(self, err: AaestroError) -> AaestroError:
        details = {k: v for k, v in err.details.items() if k != "untrusted_owner"}
        return AaestroError(
            category=err.category, code=err.code, message=err.message, details=details
        )

    def keys(self, scope: Any, owner: str | None) -> frozenset[str]:
        try:
            return self._inner.keys(scope, owner)
        except AaestroError as err:
            raise self._strip(err) from err

    def value(self, scope: Any, owner: str | None, key: str, *, index: int | None = None) -> str:
        try:
            return self._inner.value(scope, owner, key, index=index)
        except AaestroError as err:
            raise self._strip(err) from err

    def check(self, scope: Any, owner: str | None, key: str, *, index: int | None = None) -> None:
        try:
            self._inner.check(scope, owner, key, index=index)
        except AaestroError as err:
            raise self._strip(err) from err


def secret_source_for(args: argparse.Namespace, root: Path) -> dict[str, Any]:
    """The configured secret source, as `validate_root` keywords.

    설정이 ``files`` 원천이면 control plane 과 같은 원천으로 env_allowlist 를 본다. ``env`` (기본)
    나 설정 없음은 원천 없이 목록만 본다 — CLI 의 env 는 control plane 의 env 가 아니다.
    control plane 의 디렉토리가 이 호스트에서 읽히지 않으면 (없음 · 권한) 그 검사만 건너뛰고
    경고한다. 소유자 판정도 CLI 사용자가 원천 루트의 소유자가 아닐 때만 건너뛴다 (그때는 control
    plane 이 다른 사용자다) — 루트가 이 사용자 소유면 안쪽의 남의 소유는 서버도 거절하므로 실패한다.
    쓰기 권한 · 링크 위반은 누가 해도 같아 늘 실패한다.
    """
    if not Path(getattr(args, "config_dir", DEFAULT_CONFIG_DIR)).is_dir():
        return {}
    config = load_config(
        resolve_environment(getattr(args, "environment", None)),
        config_dir=getattr(args, "config_dir", DEFAULT_CONFIG_DIR),
    ).runtime.secrets
    if config.source != "files":
        return {}
    try:
        source: SecretSource = open_secret_source(config, repo_root=root, environ=os.environ)
    except AaestroError as err:
        if isinstance(err.__cause__, OSError):
            source = _UnreadableSource({"cause": type(err.__cause__).__name__})
        elif err.details.get("untrusted_owner"):
            source = _UnreadableSource({"untrusted_owner": True})
        else:
            raise
    else:
        try:
            owned = Path(os.path.realpath(config.dir or "")).stat().st_uid == os.geteuid()
        except OSError as err:
            # 열린 뒤 사라지거나 막힌 루트 — 여는 실패와 같이 이 호스트에서 못 읽는 것으로 본다
            source, owned = _UnreadableSource({"cause": type(err).__name__}), False
        if owned:
            source = _OwnerStrict(source)
    return {"secrets": source, "secrets_lenient": True}


def run_manager_for(args: argparse.Namespace) -> Any:
    """Build the run manager, recording to the configured store when there is one.

    기록을 남기지 않으면 **프로세스 밖에서 run 을 볼 수 없습니다** — control plane
    이 떠 있어도 빈 목록을 돌려주고, `run-drain` 요청도 구동 프로세스에 전달되지
    않습니다 (#221). 저장소는 설정이 정합니다.
    """
    from aaestro.orchestrator.run import RunManager
    from aaestro.orchestrator.runstore import SqliteRunStore

    orchestrator = orchestrator_config(args)
    store = None if orchestrator.run_store is None else SqliteRunStore(path=orchestrator.run_store)
    return RunManager(
        max_concurrent_runs=orchestrator.max_concurrent_runs,
        max_service_runs=orchestrator.max_service_runs,
        store=store,
    )


def cmd_login_hash(args: argparse.Namespace) -> int:
    """Print one account line for the control plane's login users file (#1101).

    로그인 계정 파일의 한 줄 (`사용자이름:scrypt$…`) 을 stdout 에 냅니다. 비밀번호는 명령
    인자가 아니라 터미널에서 두 번 읽습니다 — 셸 기록 · 프로세스 목록에 남지 않게.
    """
    import getpass

    from aaestro.orchestrator.login import MAX_PASSWORD_CHARS, USERNAME_PATTERN, hash_password

    if not USERNAME_PATTERN.fullmatch(args.username):
        raise _login_hash_error("username must match [a-z0-9_.-]{1,64}")
    password = getpass.getpass("password: ")
    if not password:
        raise _login_hash_error("password must not be empty")
    if len(password) > MAX_PASSWORD_CHARS:
        # 로그인 본문이 받지 못하는 비밀번호로 계정을 만들지 않는다
        raise _login_hash_error(f"password must be at most {MAX_PASSWORD_CHARS} characters")
    if password != getpass.getpass("repeat password: "):
        raise _login_hash_error("passwords do not match")
    print(f"{args.username}:{hash_password(password)}")
    return 0


def _login_hash_error(message: str) -> AaestroError:
    return AaestroError(category=ErrorCategory.VALIDATION, code=ErrorCode.VAL_002, message=message)


def cmd_state_artifacts_prune(args: argparse.Namespace) -> int:
    """Delete state-compaction and delivered originals past the retention period.

    보존 기간이 지난 state 압축 원문과 전달 원문 (전달 예산이 치환한 값) 을 지웁니다. 진행 중
    run 의 원문은 남기고, run 저장소를 읽지 못하면 (진행 중 여부를 모르므로) 아무것도 지우지
    않고 실패합니다. 전달 원문의 (배포, 에이전트) 디렉토리는 runtime 이 마운트하므로 남깁니다.
    삭제 도중 재조회가 실패하면 앞선 삭제는 성공한 조회에 근거한 것이라 그대로 두고 실패합니다.
    """
    import asyncio

    from aaestro.orchestrator.run import run_generations
    from aaestro.orchestrator.runstore import SqliteRunStore
    from aaestro.orchestrator.state_artifacts import (
        PruneResult,
        prune_delivered,
        prune_originals,
        state_artifact_store,
    )

    store = state_artifact_store(state_artifact_root_for(args))
    if store is None:
        emit({"status": "nothing to do", "reason": "no state artifact root"}, as_json=args.json)
        return EXIT_OK

    orchestrator = orchestrator_config(args)
    if orchestrator.run_store is None:
        raise AaestroError(
            category=ErrorCategory.CONFIG,
            code=ErrorCode.CFG_001,
            message="cannot tell which runs are live without orchestrator.run_store",
        )
    # 읽기 전용으로 연다 — 없는 파일을 새로 만들어 "진행 중인 run 없음" 으로 읽는 일이 없다
    run_store = SqliteRunStore(path=orchestrator.run_store, read_only=True)

    def read_live() -> list[tuple[str, str]]:
        # 재개된 run 의 원문은 최초 run id 로 놓인다 — 이어진 id 전부를 보호한다
        return [
            (record.graph, generation)
            for record in run_store.list()
            if record.unfinished
            for generation in run_generations(record.run_id)
        ]

    async def prune() -> tuple[PruneResult, PruneResult]:
        read_live()  # 어떤 삭제보다 먼저 — 읽지 못하면 아무것도 지우지 않고 실패한다
        retention_days = orchestrator.state_artifact_retention_days
        now = time.time()
        return (
            await prune_originals(
                store, retention_days=retention_days, now=now, read_live_runs=read_live
            ),
            await prune_delivered(
                store.root, retention_days=retention_days, now=now, read_live_runs=read_live
            ),
        )

    result, delivered = asyncio.run(prune())
    emit(
        {
            "deleted": result.deleted,
            "skipped_live": result.skipped_live,
            "skipped_young": result.skipped_young,
            "failed": result.failed,
            "delivered": {
                "deleted": delivered.deleted,
                "skipped_live": delivered.skipped_live,
                "skipped_young": delivered.skipped_young,
                "failed": delivered.failed,
            },
        },
        as_json=args.json,
    )
    return EXIT_FAILED if result.failed or delivered.failed else EXIT_OK


def cmd_feedback_prune(args: argparse.Namespace) -> int:
    """Delete run feedback records (and their ratings) past ``expires_at``.

    보존 기간이 지난 run 피드백과 평가를 지웁니다. 끝나지 않은 run 의 기록은 남기고, run 저장소를
    읽지 못하면 (끝났는지 모르므로) 아무것도 지우지 않고 실패합니다.
    """
    from aaestro.orchestrator.feedback import SqliteFeedbackStore
    from aaestro.orchestrator.runstore import SqliteRunStore

    orchestrator = orchestrator_config(args)
    if orchestrator.run_store is None:
        raise AaestroError(
            category=ErrorCategory.CONFIG,
            code=ErrorCode.CFG_001,
            message="cannot tell which runs are live without orchestrator.run_store",
        )
    # 읽기 전용으로 먼저 읽는다 — 피드백 저장소를 먼저 열면 없는 파일을 새로 만든다
    run_store = SqliteRunStore(path=orchestrator.run_store, read_only=True)
    keep = {record.run_id for record in run_store.list() if record.unfinished}
    deleted = SqliteFeedbackStore(path=orchestrator.run_store).purge(time.time(), keep)
    emit({"deleted": deleted}, as_json=args.json)
    return EXIT_OK


def cmd_run(args: argparse.Namespace) -> int:
    """Submit a mission run and wait for it to finish.

    mission run 을 제출하고 완주를 기다립니다.

    실행에는 살아있는 에이전트가 필요합니다 — 컨테이너가 없으면 노드 실행이
    ``GRAPH_002`` 로 실패하므로, 여기서는 **제출 전 계약 검증**까지 수행하고
    실행 경로를 명시적으로 보고합니다.
    """
    import asyncio

    from aaestro.orchestrator.state_artifacts import state_artifact_store
    from aaestro.orchestrator.submit import RunSubmitter
    from aaestro.runtime.nodes import ControlNodeRuntime

    payload = args.input or {}
    if getattr(args, "deployment", None):
        return _run_on_deployment(args, payload)
    if args.graph is None:
        emit(
            {"status": "rejected", "error": "graph path or --deployment is required"},
            as_json=args.json,
        )
        return EXIT_FAILED

    root = Path(args.root)
    topology = parse_declaration(Path(args.graph), GraphTopology)
    catalog = catalog_for(args, root)

    state_artifact_root = state_artifact_root_for(args)
    decision_timeout_s = decision_timeout_for(args)
    report = validate_root(
        root,
        [topology],
        providers=args.providers,
        state_artifacts=state_artifact_root is not None,
        durable_checkpointer=durable_checkpointer_for(args),
        catalog=catalog,
        **host_limits_for(args),
        **decision_providers_for(args),
        **secret_source_for(args, root),
    )
    # 경고는 실패가 아니다 — 있을 때만 싣는다 (`validate` 와 같다)
    warning_lines = [_finding_line(f) for f in report.warnings]
    warnings = {"warnings": warning_lines} if warning_lines else {}
    if not report.ok:
        # 검증에 실패한 그래프를 굴리면 노드 실행 중에야 실패한다
        emit(
            {
                "graph": topology.metadata.name,
                "status": "rejected",
                "failures": [_finding_line(f) for f in report.findings],
                **warnings,
            },
            as_json=args.json,
        )
        return EXIT_FAILED

    # 에이전트 주소는 runtime 이 제공한다 — CLI 가 포트를 추측하지 않는다
    from aaestro.observability.metrics import Metrics

    # CLI 는 단발 실행이라 scrape 대상이 아니다 — 서버는 띄우지 않고 registry 만
    # 물려 각 계층의 집계가 실제로 돌게 한다 (상주 프로세스는 agentd 쪽)
    clients, manager = _control_clients(args), run_manager_for(args)

    def submitter_for(checkpointer: Any) -> RunSubmitter:
        return RunSubmitter(
            runtime=ControlNodeRuntime(clients=clients),
            manager=manager,
            checkpointer=checkpointer,
            decision_timeout_s=decision_timeout_s,
            metrics=Metrics(),
            models=CatalogModels(catalog),
            artifacts=state_artifact_store(state_artifact_root),
        )

    if getattr(args, "service", False):
        return _run_service(submitter_for, topology, payload, args, warnings=warnings)

    async def run_once() -> Any:
        # 여는 쪽이 닫는다 — 커넥션은 이 루프에 묶이므로 asyncio.run 안에서 열고 닫는다
        async with checkpointer_for(args) as checkpointer:
            return await submitter_for(checkpointer).submit(topology, payload, run_id=args.run_id)

    result = asyncio.run(run_once())

    emit(
        {
            "run_id": result.run_id,
            "graph": result.graph,
            "status": str(result.status),
            "state": result.state,
            "error": result.error.message if result.error else None,
            **warnings,
        },
        as_json=args.json,
    )
    return EXIT_OK if result.ok else EXIT_FAILED


def _run_service(
    submitter_for: Callable[[Any], Any],
    topology: Any,
    payload: dict[str, Any],
    args: argparse.Namespace,
    *,
    warnings: dict[str, Any],
) -> int:
    """Drive a service graph until interrupted or bounded.

    상주 그래프를 구동합니다. ``--iterations`` 가 없으면 인터럽트까지 돌고,
    인터럽트는 **즉시 취소가 아니라 drain** 입니다 — 진행 중 iteration 을 마친
    뒤 정지하므로 반쯤 진행된 회차가 남지 않습니다.
    """
    import asyncio
    import contextlib
    import signal

    async def drive() -> Any:
        # 상주 실행이라 더 중요하다 — 닫지 않으면 커넥션을 물고 있는다
        async with checkpointer_for(args) as checkpointer:
            return await drive_with(submitter_for(checkpointer))

    async def drive_with(submitter: Any) -> Any:
        handle = await submitter.start_service(
            topology, payload, run_id=args.run_id, max_iterations=args.iterations
        )
        task = submitter.services[handle.run_id]

        # 인터럽트를 **취소가 일어나기 전에** 잡아 drain 을 요청한다.
        # 취소된 뒤에 정리하려 하면 그 대기까지 함께 취소되고, shield 로 감싸도
        # 바깥이 끝나면서 이벤트 루프가 함께 닫혀 완료를 볼 수 없다
        loop = asyncio.get_running_loop()
        installed = False
        with contextlib.suppress(NotImplementedError):  # Windows 는 미지원
            loop.add_signal_handler(signal.SIGINT, handle.request_drain)
            installed = True

        try:
            await task
        finally:
            if installed:
                with contextlib.suppress(NotImplementedError):
                    loop.remove_signal_handler(signal.SIGINT)
        return handle

    try:
        handle = asyncio.run(drive())
    except KeyboardInterrupt:
        emit(
            {"graph": topology.metadata.name, "status": "interrupted", **warnings},
            as_json=args.json,
        )
        return EXIT_FAILED

    emit(
        {
            "run_id": handle.run_id,
            "graph": topology.metadata.name,
            "status": str(handle.status),
            "iterations": handle.iteration,
            "error": handle.error.message if handle.error else None,
            **warnings,
        },
        as_json=args.json,
    )
    return EXIT_OK if handle.error is None else EXIT_FAILED


def _finished_statuses() -> frozenset[str]:
    """서버 계약에서 끌어온다 — 여기 따로 적으면 `RunStatus` 와 어긋난 채 남는다."""
    from aaestro.orchestrator.run import RunStatus

    # 결정 대기는 끝난 것이 아니다 — 기다림 루프가 따로 갈라 EXIT_WAITING 으로 돌려준다
    live = (RunStatus.RUNNING, RunStatus.DRAINING, RunStatus.WAITING_HUMAN)
    return frozenset(str(s) for s in RunStatus if s not in live)


def _run_on_deployment(args: argparse.Namespace, payload: dict[str, Any]) -> int:
    """배포에 run 을 낸다 — 에이전트 주소를 적지 않는다 (#244).

    control plane 이 즉시 run_id 를 돌려주고, ``--no-wait`` 가 아니면 끝날 때까지
    ``GET /v1/runs/{id}`` 로 본다. service run 은 끝이 없으므로 기다리지 않는다.
    """
    import time

    from aaestro.orchestrator.run import RunStatus

    try:
        client = _control_client(args)
        submitted = client.submit_run(
            args.deployment, payload, mode=getattr(args, "mode", None), run_id=args.run_id
        )
        run_id = submitted["run_id"]
        if getattr(args, "no_wait", False) or submitted.get("mode") == "service":
            emit(submitted, as_json=args.json)
            return EXIT_OK
        deadline = time.monotonic() + args.wait_timeout_s
        finished = _finished_statuses()
        current = submitted
        while current.get("status") not in finished:
            if current.get("status") == str(RunStatus.WAITING_HUMAN):
                emit(current, as_json=args.json)
                return EXIT_WAITING
            if time.monotonic() >= deadline:
                emit({**current, "error": "timed out waiting for the run"}, as_json=args.json)
                return EXIT_FAILED
            time.sleep(args.poll_s)
            current = client.get_run(run_id)
    except AaestroError as err:
        return _report_control_failure(err, as_json=args.json)

    emit(current, as_json=args.json)
    return EXIT_OK if current.get("status") == "completed" else EXIT_FAILED


def agent_token_env(name: str) -> str:
    """에이전트별 토큰 env 키 — 에이전트 이름 (manifest metadata.name) 을 대문자 · ``_`` 로."""
    from aaestro.core.agent import AGENT_TOKEN_ENV

    return f"{AGENT_TOKEN_ENV}_{name.upper().replace('-', '_')}"


def _control_clients(args: argparse.Namespace) -> dict[str, Any]:
    """Build Control API clients from ``--agent name=url`` pairs.

    ``--agent`` 로 받은 주소로 Control API 클라이언트를 만듭니다 —
    CLI 가 컨테이너 포트를 추측하지 않고 호출자가 명시합니다.

    Control API 는 per-agent 토큰을 요구하므로 **토큰도 함께 실어야** 합니다 —
    빠뜨리면 모든 노드 호출이 401 이 됩니다. 에이전트별로
    ``AAESTRO_AGENT_TOKEN_<NAME>`` (``<NAME>`` 은 노드 id 가 아니라 에이전트 이름 —
    manifest ``metadata.name``, 대문자, ``-`` 는 ``_``) 이 가장 먼저 읽히고,
    없으면 ``--agent-token``, 그다음 ``AAESTRO_AGENT_TOKEN`` (모든 에이전트 공통) 입니다.
    값을 명령줄에 싣지 않고 에이전트마다 다른 토큰을 쓰려면 앞의 env 를 씁니다.
    """
    from aaestro.core.agent import AGENT_TOKEN_ENV
    from aaestro.core.errors import NETWORK_RETRY
    from aaestro.runtime.control import ControlClient

    # 빈 문자열은 미설정과 같게 다룬다 — compose 의 ${VAR:-default} 와 같은 규칙
    shared = getattr(args, "agent_token", None) or os.environ.get(AGENT_TOKEN_ENV) or None

    clients: dict[str, Any] = {}
    for entry in args.agent or ():
        name, _, url = entry.partition("=")
        if not name or not url:
            continue
        # 05 Retry Layering — runtime 이 Control API 재시도 주체다.
        # 여기서 켜지 않으면 정책은 정의만 되고 아무 일도 하지 않는다.
        # 읽기(health/card)만 재시도한다 — invoke 는 부수효과를 낳고
        # node 재시도(NodeSpec.retry)와 곱해진다
        token_env = agent_token_env(name)
        per_agent = os.environ.get(token_env)
        token = per_agent or shared
        refuse_unsendable_credential(token or "", [token_env if per_agent else AGENT_TOKEN_ENV])
        clients[name] = ControlClient(url, agent=name, token=token, retry=NETWORK_RETRY)
    return clients


def port_range(raw: str) -> tuple[int, int]:
    """Parse a ``low-high`` port range."""
    low, _, high = raw.partition("-")
    return int(low), int(high)


def provider_names(raw: str) -> frozenset[str]:
    """Parse a comma-separated list of egress proxy upstream names."""
    names = frozenset(part.strip() for part in raw.split(",") if part.strip())
    if not names:
        # 빈 목록은 "프록시 없음" 이 아니라 "모든 provider 거부" 가 된다 — 실수로 보고 거절
        raise argparse.ArgumentTypeError("provider list must not be empty")
    return names


def graph_run_id(raw: str) -> str:
    """Parse a caller-chosen graph run id — the ``direct-`` prefix is not one (#763)."""
    if raw.startswith(DIRECT_RUN_PREFIX):
        # runtime 이 direct 태스크에 발급하는 접두사다 — control plane 제출과 같은 거절
        raise argparse.ArgumentTypeError("run id prefix is reserved for direct tasks")
    problem = identifier_problem(raw)
    if problem is not None:
        # 값은 싣지 않는다 — 제어 문자가 든 값이 터미널로 되돌아가지 않게
        raise argparse.ArgumentTypeError(f"run id is malformed: {problem.value}")
    return raw


def _control_client(args: argparse.Namespace) -> Any:
    """이 명령이 말할 Control Plane — 주소는 플래그 또는 기본값."""
    from aaestro.cli.control import ControlClient

    # 빈 문자열은 미설정과 같게 — --agent-token 과 같은 규칙
    token = getattr(args, "control_token", None) or os.environ.get(CONTROL_TOKEN_ENV) or None
    refuse_unsendable_credential(token or "", [CONTROL_TOKEN_ENV])
    return ControlClient(getattr(args, "control_url", None) or DEFAULT_CONTROL_URL, token=token)


def _report_control_failure(err: AaestroError, *, as_json: bool) -> int:
    """조작 실패를 사람이 읽을 형태로 — 연결 거부를 그대로 던지지 않는다."""
    emit(
        # 세부를 먼저 — 세부의 키가 명령 결과(`status`)나 코드를 덮지 못하게
        {**err.details, "status": "failed", "error_code": str(err.code), "message": err.message},
        as_json=as_json,
    )
    return EXIT_FAILED


def cmd_run_list(args: argparse.Namespace) -> int:
    """List runs the control plane knows about.

    Control Plane 이 아는 run 목록을 보여줍니다 — 다른 프로세스가 띄운
    run 도 포함됩니다.
    """
    try:
        listed = _control_client(args).list_runs(mode=args.mode)
    except AaestroError as err:
        return _report_control_failure(err, as_json=args.json)

    emit(
        {
            "runs": [
                {
                    "run_id": run["run_id"],
                    "graph": run["graph"],
                    "mode": run["mode"],
                    "status": run["status"],
                    "iteration": run["iteration"],
                    "drain_requested": run["drain_requested"],
                }
                for run in listed
            ]
        },
        as_json=args.json,
    )
    return EXIT_OK


def cmd_run_drain(args: argparse.Namespace) -> int:
    """Ask a run to stop after its current iteration.

    진행 중 iteration 을 마친 뒤 정지하도록 요청합니다 — **요청만 남기고
    돌아옵니다.** 실제 정지는 구동 프로세스가 수행하므로, 이 명령이 성공해도
    run 은 아직 돌고 있을 수 있습니다.
    """
    try:
        result = _control_client(args).drain(args.run_id)
    except AaestroError as err:
        return _report_control_failure(err, as_json=args.json)

    emit(
        {
            "run_id": result["run_id"],
            "status": result["status"],
            "drain_requested": result["drain_requested"],
            "note": "the run stops after its current iteration",
        },
        as_json=args.json,
    )
    return EXIT_OK


def cmd_run_resume(args: argparse.Namespace) -> int:
    """Restart a halted run from its last iteration.

    ``GRAPH_005`` 로 정지한 run 을 마지막 iteration **다음**부터 재개합니다
    (05 Incident Response).
    """
    try:
        result = _control_client(args).resume(args.run_id)
    except AaestroError as err:
        return _report_control_failure(err, as_json=args.json)

    emit({"run_id": result["run_id"], "status": result.get("status", "resumed")}, as_json=args.json)
    return EXIT_OK


DEFAULT_MEMORY_URL = "http://127.0.0.1:8090"
"""Memory Service 기본 주소 — 서비스의 기본 포트 (``memory.__main__.DEFAULT_PORT``)."""


def cmd_memory_reindex(args: argparse.Namespace) -> int:
    """Rebuild one memory space's index from every stored entry (#1191).

    Memory Service 의 운영자 라우트로 space 하나를 현재 임베더로 다시 색인합니다. 자격은
    ``AAESTRO_MEMORY_ADMIN_TOKEN`` 에서만 읽습니다 — 플래그로 받으면 셸 기록에 남습니다.
    """
    from aaestro.memory.client import MEMORY_ADMIN_TOKEN_ENV, MEMORY_URL_ENV, reindex_space

    # 명시한 빈 플래그는 잘못된 주소다 — 기본 주소의 다른 서비스로 조용히 가지 않게
    url = args.memory_url
    if url is None:
        url = os.environ.get(MEMORY_URL_ENV) or DEFAULT_MEMORY_URL
    try:
        token = os.environ.get(MEMORY_ADMIN_TOKEN_ENV)
        if not token:
            raise AaestroError(
                category=ErrorCategory.CONFIG,
                code=ErrorCode.CFG_001,
                message="memory operator credential is not set",
                details={"env": MEMORY_ADMIN_TOKEN_ENV},
            )
        result = reindex_space(url, args.space, token=token)
    except AaestroError as err:
        return _report_control_failure(err, as_json=args.json)

    emit(
        {"space": result["space"], "entries": result["entries"], "status": "reindexed"},
        as_json=args.json,
    )
    return EXIT_OK


def cmd_run_checkpoints(args: argparse.Namespace) -> int:
    """List the node-boundary checkpoints a run can be forked from (#365)."""
    try:
        listed = _control_client(args).checkpoints(args.run_id, iteration=args.iteration)
    except AaestroError as err:
        return _report_control_failure(err, as_json=args.json)

    emit({"run_id": args.run_id, "checkpoints": list(listed)}, as_json=args.json)
    return EXIT_OK


def cmd_run_fork(args: argparse.Namespace) -> int:
    """Start a new run from a checkpoint of another run, with a state patch (#365).

    원본 run 은 건드리지 않습니다. 분기 이전 노드가 일으킨 외부 효과 (메모리 append · 발송 ·
    artifact) 는 되돌려지지 않습니다.
    """
    try:
        result = _control_client(args).fork(
            args.run_id,
            args.checkpoint,
            state_patch=args.patch,
            new_run_id=args.new_run_id,
            iteration=args.iteration,
            inherit_run_memory=args.inherit_run_memory,
        )
    except AaestroError as err:
        return _report_control_failure(err, as_json=args.json)

    emit(
        {
            "run_id": result["run_id"],
            "status": result["status"],
            "forked_from": result.get("forked_from"),
        },
        as_json=args.json,
    )
    return EXIT_OK


def cmd_run_gate(args: argparse.Namespace) -> int:
    """Show the approval gate a run waits on, with a preview of the state to decide on (#362)."""
    try:
        gate = _control_client(args).gate(args.run_id)
    except AaestroError as err:
        return _report_control_failure(err, as_json=args.json)

    emit(gate, as_json=args.json)
    return EXIT_OK


def cmd_run_decide(args: argparse.Namespace) -> int:
    """Record a decision on a waiting run's approval gate (#362).

    ``--gate`` 를 생략하면 지금 기다리는 게이트를 먼저 조회해 그 id 로 결정합니다.
    """
    try:
        client = _control_client(args)
        gate_id = args.gate or client.gate(args.run_id)["gate_id"]
        result = client.decide(
            args.run_id,
            gate_id,
            args.verdict,
            by=args.by,
            reason=args.reason,
            state_patch=args.patch,
        )
    except AaestroError as err:
        return _report_control_failure(err, as_json=args.json)

    emit(result, as_json=args.json)
    return EXIT_OK


def cmd_run_steer(args: argparse.Namespace) -> int:
    """Queue an operator instruction for the task a run is executing right now.

    진행 중인 run 의 현재 태스크에 지시를 넣습니다 — **접수만 하고 돌아옵니다.** 지시는
    에이전트의 다음 턴 경계에서 반영되고, 태스크가 먼저 끝나면 반영되지 않습니다.
    """
    try:
        result = _control_client(args).steer(args.run_id, args.text, node=args.node, by=args.by)
    except AaestroError as err:
        return _report_control_failure(err, as_json=args.json)

    emit(
        {
            "run_id": result["run_id"],
            "node": result["node"],
            "task_id": result["task_id"],
            "status": result["status"],
            "note": "queued for the next turn boundary; not applied if the task ends first",
        },
        as_json=args.json,
    )
    return EXIT_OK


def read_materials(directory: Path) -> dict[str, str]:
    """디렉토리를 재료 표현으로 — 컨텍스트 상대 경로 → 내용.

    캐시·의존성 디렉토리는 싣지 않는다: 재료는 **소스**다. 경로·크기 규칙은 control
    plane 이 검사한다 — 같은 규칙을 여기 두 벌 두지 않는다.

    Raises:
        AaestroError: VALIDATION/``VAL_002`` 디렉토리가 아니거나 텍스트가 아닌 파일.
    """
    from aaestro.core.errors import ErrorCategory, ErrorCode

    if not directory.is_dir():
        raise AaestroError(
            category=ErrorCategory.VALIDATION,
            code=ErrorCode.VAL_002,
            message="materials must be a directory",
            details={"path": str(directory)},
        )
    files: dict[str, str] = {}
    for path in sorted(directory.rglob("*")):
        relative = path.relative_to(directory)
        if _SKIPPED_MATERIAL_PARTS & set(relative.parts):
            continue
        if path.is_symlink():
            # 링크를 따라가면 디렉토리 밖의 파일(자격증명 등)을 재료로 올린다 — 따라가지 않고
            # 거절한다. 조용히 건너뛰면 올라간 재료에 무엇이 빠졌는지 모른다
            raise AaestroError(
                category=ErrorCategory.VALIDATION,
                code=ErrorCode.VAL_002,
                message="materials must not contain symbolic links",
                details={"path": relative.as_posix()},
            )
        if not path.is_file():
            continue
        try:
            files[relative.as_posix()] = path.read_text(encoding="utf-8")
        except UnicodeDecodeError as err:
            raise AaestroError(
                category=ErrorCategory.VALIDATION,
                code=ErrorCode.VAL_002,
                message="materials must be utf-8 text",
                details={"path": relative.as_posix()},
            ) from err
    return files


def cmd_agent_push(args: argparse.Namespace) -> int:
    """Upload a directory as an agent's build materials.

    디렉토리를 에이전트 현재 버전의 빌드 재료로 올립니다 (#266). 같은 내용을 다시 올리면
    그대로 성공합니다 — 시드 스크립트가 여러 번 돌아도 안전합니다.
    """
    try:
        stored = _control_client(args).push_materials(
            args.agent, read_materials(Path(args.directory))
        )
    except AaestroError as err:
        return _report_control_failure(err, as_json=args.json)

    emit(
        {"agent": stored["agent"], "version": stored["version"], "files": sorted(stored["files"])},
        as_json=args.json,
    )
    return EXIT_OK


def cmd_declaration_create(args: argparse.Namespace) -> int:
    """Create an agent or graph declaration from a YAML/JSON file; print the issued key.

    선언 파일로 새 에이전트 · 그래프를 만들고 control plane 이 발급한 키를 출력합니다 (#1133).
    파일에 ``metadata.name`` 이 있으면 거절됩니다 — 키는 서버가 고릅니다.
    """
    try:
        document = load_yaml(Path(args.file))
        client = _control_client(args)
        create = client.create_agent if args.kind == "agent" else client.create_graph
        created = create(document)
    except AaestroError as err:
        return _report_control_failure(err, as_json=args.json)

    emit({"kind": args.kind, "name": created["name"]}, as_json=args.json)
    return EXIT_OK


def cmd_agent_build(args: argparse.Namespace) -> int:
    """Bake an agent's image; with ``--wait``, block until it is built or failed.

    빌드를 제출합니다. `--wait` 이면 끝날 때까지 기다리고, 실패하면 0 이 아닌 코드와 함께
    에러와 로그 꼬리를 보여줍니다 — 배포 게이트(#266)가 막기 전에 여기서 알 수 있습니다.
    """
    client = _control_client(args)
    try:
        record = client.build_image(args.agent)
        deadline = time.monotonic() + args.timeout_s
        while args.wait and record["status"] == "building":
            if time.monotonic() >= deadline:
                emit({**_build_summary(record), "note": "timed out waiting"}, as_json=args.json)
                return EXIT_FAILED
            time.sleep(BUILD_POLL_S)
            record = client.image_status(args.agent)
    except AaestroError as err:
        return _report_control_failure(err, as_json=args.json)

    emit(_build_summary(record), as_json=args.json)
    return EXIT_FAILED if record["status"] == "failed" else EXIT_OK


def json_object(raw: str) -> dict[str, Any]:
    """Parse a JSON object argument — a broken one is a usage error, not a traceback."""
    try:
        value = json.loads(raw)
    except RecursionError as err:
        raise argparse.ArgumentTypeError("input is nested too deeply") from err
    except ValueError as err:
        raise argparse.ArgumentTypeError("input must be valid json") from err
    if not isinstance(value, dict):
        raise argparse.ArgumentTypeError("input must be a json object")
    try:
        # NaN · Infinity · 1e400 (→ inf) 는 파싱되지만 엄격 JSON 직렬화에서 traceback 이 된다
        json.dumps(value, allow_nan=False)
    except ValueError as err:
        raise argparse.ArgumentTypeError("input must not contain non-finite numbers") from err
    try:
        # 짝 없는 surrogate (\ud800) 는 파싱되지만 요청 본문 UTF-8 인코딩에서 traceback 이 된다
        json.dumps(value, ensure_ascii=False).encode("utf-8")
    except UnicodeEncodeError as err:
        raise argparse.ArgumentTypeError("input must be valid unicode text") from err
    return value


def task_timeout_s(raw: str) -> float:
    """Parse a positive, finite task timeout — anything else is a usage error, not a traceback."""
    try:
        value = float(raw)
    except ValueError as err:
        raise argparse.ArgumentTypeError("timeout must be a number") from err
    # nan 은 모든 비교가 거짓이라 아래 범위 검사에서 함께 걸린다
    if not 0 < value <= MAX_INVOKE_TIMEOUT_S:
        raise argparse.ArgumentTypeError(
            f"timeout must be a positive number up to {MAX_INVOKE_TIMEOUT_S:g} seconds"
        )
    return value


def positive_int(raw: str) -> int:
    """Parse a positive integer — ``0``, negatives and ``1.5`` are usage errors."""
    try:
        value = int(raw)
    except ValueError as err:
        raise argparse.ArgumentTypeError("value must be an integer") from err
    if value <= 0:
        raise argparse.ArgumentTypeError("value must be positive")
    return value


def invite_days(raw: str) -> int:
    """Parse ``--days`` — an integer from 1 to 30 (the server's invite lifetime cap)."""
    value = positive_int(raw)
    if value > MAX_INVITE_DAYS:
        raise argparse.ArgumentTypeError(f"value must be at most {MAX_INVITE_DAYS}")
    return value


def _account_admin(args: argparse.Namespace, call: Callable[[Any], dict[str, Any]]) -> int:
    """초대 · 계정 관리 명령 하나 (#1105) — 결과를 그대로 낸다. 목록에는 코드가 없다."""
    try:
        result = call(_control_client(args))
    except AaestroError as err:
        return _report_control_failure(err, as_json=args.json)
    emit(result, as_json=args.json)
    return EXIT_OK


def cmd_invite_create(args: argparse.Namespace) -> int:
    """Issue an invite code — printed once; the control plane keeps only its hash."""
    return _account_admin(args, lambda c: c.create_invite(ttl_s=args.days * 86_400))


def cmd_invite_list(args: argparse.Namespace) -> int:
    return _account_admin(args, lambda c: c.list_invites())


def cmd_invite_revoke(args: argparse.Namespace) -> int:
    return _account_admin(args, lambda c: c.revoke_invite(args.invite_id))


def cmd_memory_deactivate(args: argparse.Namespace) -> int:
    """Hide one memory entry until restored, through the control plane (#1238)."""
    return _account_admin(
        args, lambda c: c.tombstone_memory(args.entry_id, "deactivate", reason=args.reason)
    )


def cmd_memory_restore(args: argparse.Namespace) -> int:
    return _account_admin(
        args, lambda c: c.tombstone_memory(args.entry_id, "restore", reason=args.reason)
    )


def cmd_memory_delete(args: argparse.Namespace) -> int:
    return _account_admin(args, lambda c: c.delete_memory(args.entry_id))


def cmd_memory_curate(args: argparse.Namespace) -> int:
    """Show what one curation pass over a space would judge — records nothing (#1238).

    기록 · 적용하는 회차는 Memory Service 의 정리 루프만 돈다 — 이 명령은 ``--dry-run`` 만 받는다.
    """
    if not args.dry_run:
        print("error: memory-curate only previews; pass --dry-run", file=sys.stderr)
        return EXIT_USAGE
    return _account_admin(args, lambda c: c.preview_curation(args.space))


def cmd_grant_pending(args: argparse.Namespace) -> int:
    """List grants waiting for an operator decision (#1207)."""
    return _account_admin(args, lambda c: c.list_pending_grants())


def cmd_grant_approve(args: argparse.Namespace) -> int:
    return _account_admin(args, lambda c: c.approve_grant(args.rule_id))


def cmd_grant_reject(args: argparse.Namespace) -> int:
    return _account_admin(args, lambda c: c.reject_grant(args.rule_id))


SESSION_TARGET_FLAGS = (
    "graph",
    "agent",
    "input_key",
    "deployment",
    "history_key",
    "reply_key",
    "result_key",
    "history_turns",
    "idle_close_s",
    "compactor",
    "compactor_template",
)


def cmd_session_create(args: argparse.Namespace) -> int:
    """Open a conversation session on a graph or an agent (#1168).

    대화 세션을 엽니다. 넣은 플래그만 대상에 싣고, 나머지 검증은 control plane 이 합니다.
    """
    if (args.compactor is None) != (args.compactor_template is None):
        build_parser().error("--compactor and --compactor-template go together")
    target = {
        key: getattr(args, key) for key in SESSION_TARGET_FLAGS if getattr(args, key) is not None
    }
    return _account_admin(args, lambda c: c.create_session(target))


def cmd_session_list(args: argparse.Namespace) -> int:
    return _account_admin(args, lambda c: c.list_sessions(status=args.status))


def cmd_session_show(args: argparse.Namespace) -> int:
    return _account_admin(args, lambda c: c.get_session(args.session_id))


def cmd_session_send(args: argparse.Namespace) -> int:
    """Send one message to a session — accepted, not answered; the run decides the result."""
    return _account_admin(
        args,
        lambda c: c.send_session_message(
            args.session_id,
            args.text,
            followup=args.followup,
            message_id=args.message_id,
            by=args.by,
        ),
    )


def cmd_session_close(args: argparse.Namespace) -> int:
    return _account_admin(args, lambda c: c.close_session(args.session_id))


def cmd_account_list(args: argparse.Namespace) -> int:
    return _account_admin(args, lambda c: c.list_accounts())


def cmd_account_deactivate(args: argparse.Namespace) -> int:
    """Deactivate a signed-up account — its sessions end and its logins are refused."""
    return _account_admin(args, lambda c: c.set_account_active(args.name, active=False))


def cmd_account_activate(args: argparse.Namespace) -> int:
    return _account_admin(args, lambda c: c.set_account_active(args.name, active=True))


def cmd_agent_invoke(args: argparse.Namespace) -> int:
    """Send a direct task to a deployed agent through the control plane and wait for its result.

    배포된 에이전트에 direct 태스크를 보내고 결과를 기다립니다 (#750). 동기 invoke 라 run id 는
    응답에서야 알 수 있어 진행 중 취소는 못 합니다 — 취소가 필요하면 stream 으로 보냅니다.
    """
    # 생략한 옵션은 싣지 않는다 — control plane 기본값을 null 로 덮지 않게
    config = {
        key: value
        for key, value in (
            ("timeout_s", args.timeout_s),
            ("max_turns", args.max_turns),
            ("locale", args.locale),
        )
        if value is not None
    }
    try:
        result = _control_client(args).invoke_agent(
            args.agent, args.input, config=config, deployment=args.deployment
        )
    except AaestroError as err:
        return _report_control_failure(err, as_json=args.json)

    emit(
        {
            key: result.get(key)
            for key in ("run_id", "task_id", "agent", "status", "output", "usage", "error")
        },
        as_json=args.json,
    )
    return EXIT_OK if result.get("status") == "completed" else EXIT_FAILED


def cmd_agent_tasks(args: argparse.Namespace) -> int:
    """List the tasks running on deployed agents (all agents, or one).

    진행 중 태스크를 레플리카 전부에 물어 보여 줍니다. 답하지 못한 레플리카는
    ``unreachable`` · ``agentd_outdated`` 로 실립니다 — 빈 ``tasks`` 가 "없음" 이라는 뜻이 아닙니다.
    """
    if args.agent is None and args.deployment is not None:
        # 전체 조회는 배포를 가르지 않는다 — 조용히 무시하면 좁혀졌다고 믿는다
        build_parser().error("--deployment needs an agent")
    try:
        result = _control_client(args).agent_tasks(args.agent, deployment=args.deployment)
    except AaestroError as err:
        return _report_control_failure(err, as_json=args.json)

    emit(result, as_json=args.json)
    return EXIT_OK


def cmd_agent_steer(args: argparse.Namespace) -> int:
    """Queue an operator instruction for one running task of an agent.

    에이전트의 진행 중 태스크 하나에 지시를 넣습니다 — **접수만 하고 돌아옵니다.**
    태스크가 둘 이상이거나 일부 레플리카가 답하지 않으면 ``--task`` 로 지목해야 합니다.
    """
    try:
        result = _control_client(args).steer_agent(
            args.agent, args.text, task=args.task, by=args.by, deployment=args.deployment
        )
    except AaestroError as err:
        if err.details.get("reason") in ("ambiguous", "replicas_unanswered"):
            if err.details.get("tasks"):
                err.details["hint"] = "pick one task and resend with --task <ref>"
            else:
                err.details["hint"] = (
                    "no task candidates: replicas did not answer; "
                    "rerun agent-tasks after they recover"
                )
        return _report_control_failure(err, as_json=args.json)

    status_command = f"aaestro agent-steer-status {args.agent} {result.get('steer_id')}"
    # 안내대로 친 명령이 RT_010 으로 끝나지 않게 — 서버가 암묵적으로 고른 배포도 영수증으로 지목한다
    deployment = result.get("deployment_id") or args.deployment
    if deployment is not None:
        status_command += f" --deployment {shlex.quote(str(deployment))}"
    if getattr(args, "control_url", None):
        status_command += f" --control-url {shlex.quote(args.control_url)}"
    emit(
        {
            **{
                key: result.get(key)
                for key in (
                    "steer_id",
                    "agent",
                    "deployment_id",
                    "replica",
                    "ref",
                    "task_id",
                    "status",
                )
            },
            "note": (
                "queued for the next turn boundary; not applied if the task ends first — "
                f"check with: {status_command}"
            ),
        },
        as_json=args.json,
    )
    return EXIT_OK


def cmd_agent_steer_status(args: argparse.Namespace) -> int:
    """Show how a queued agent steer ended (queued, applied or dropped).

    접수한 지시의 결말을 보여 줍니다. 일부 레플리카가 답하지 않아 모르면 ``record`` 가 null 입니다.
    """
    try:
        result = _control_client(args).agent_steer_status(
            args.agent, args.steer_id, deployment=args.deployment
        )
    except AaestroError as err:
        return _report_control_failure(err, as_json=args.json)

    if result.get("record") is None:
        result = {
            **result,
            "note": (
                "unknown: no answering replica has the record and some replicas did not answer, "
                "so it may exist on one of them"
            ),
        }
    emit(result, as_json=args.json)
    return EXIT_OK


def _build_summary(record: dict[str, Any]) -> dict[str, Any]:
    summary = {key: record.get(key) for key in ("agent", "version", "status", "image")}
    if record.get("status") == "failed":
        summary["error"] = record.get("error")
        summary["log"] = record.get("log", "")
    return summary


def _add_providers(command: argparse.ArgumentParser) -> None:
    # deploy · validate · run 이 같은 입력으로 같은 판정을 내리도록 세 곳에 같은 플래그
    command.add_argument(
        "--providers",
        type=provider_names,
        default=None,
        help="egress proxy upstream names, comma-separated (default: no proxy)",
    )


def live_decision_provider(args: argparse.Namespace) -> DecisionProvider:
    """Build the configured decision provider for ``decision calibrate --live``.

    설정 ``decision.providers[<name>]`` 의 kind 로 어댑터를 고른다. 자격증명은 이그레스 프록시와
    같은 함수로 같은 env (단수 ``AAESTRO_EGRESS_DECISION_KEY_<NAME>`` · 복수 ``..._KEYS_<NAME>``,
    복수면 첫 키) 에서 읽고, 평문 ``http`` 도 프록시와 같은 판정 (``plaintext_allowed``) 을 지난다.
    키 값은 어디에도 출력하지 않는다. 실 provider 호출은 비용이 든다 (08 규약 5) — 이 경로는
    테스트에서 어댑터 대역으로만 돈다.

    Raises:
        AaestroError: CONFIG/``CFG_001`` for a provider the config does not declare, a provider
            with no key, or plain http the egress proxy would refuse — all before any call.
    """
    # 이그레스 모듈은 서버 의존 (uvicorn) 을 끌어온다 — 실 호출 경로에서만 읽는다
    from urllib.parse import urlsplit

    from aaestro.access.baselines import url_target
    from aaestro.egress.__main__ import (
        decision_key_env,
        decision_keys,
        decision_keys_env,
        plaintext_allowed,
        private_destinations,
    )

    decision = load_config(
        resolve_environment(args.environment), config_dir=args.config_dir
    ).decision
    name = args.provider
    declared = decision.providers.get(name)
    if declared is None:
        raise _live_refused("decision provider is not configured", provider=name)
    keys = decision_keys(os.environ, name)
    if not keys:
        raise _live_refused(
            "decision provider has no key",
            provider=name,
            settings=[decision_key_env(name), decision_keys_env(name)],
        )
    if urlsplit(declared.base_url).scheme == "http" and not plaintext_allowed(
        declared.allow_plaintext, url_target(declared.base_url), private_destinations(os.environ)
    ):
        raise _live_refused(
            "plain http needs allow_plaintext and the destination listed as private",
            provider=name,
        )
    return adapter_for(declared.kind)(
        base_url=declared.base_url,
        model=args.model,
        credential=keys[0],
        timeout_s=decision.timeout_s,
        allow_plaintext=declared.allow_plaintext,
    )


def _live_refused(message: str, **details: Any) -> AaestroError:
    return AaestroError(ErrorCategory.CONFIG, ErrorCode.CFG_001, message, details=details)


def cmd_decision_calibrate(args: argparse.Namespace) -> int:
    """Run a decisionset's label sets and write ``calibration/report.json``.

    기본은 라벨을 아는 결정적 대역 (fake) 이다 — 파이프라인 검사이지 실측이 아니다.
    ``--live`` 만 설정의 실 provider 를 부른다 (비용 — 08 규약 5). provider 가 받지 않을 행
    (질문 종류 · state 길이) 은 첫 호출 전에 거절한다 — ``--question`` 으로 질문을 고를 수 있다.
    """
    if args.live and not (args.provider and args.model):
        print("error: --live needs --provider and --model", file=sys.stderr)
        return EXIT_USAGE
    target = args.target_precision
    if not (math.isfinite(target) and 0.0 < target <= 1.0):
        print("error: --target-precision must be a number in (0, 1]", file=sys.stderr)
        return EXIT_USAGE
    registry = ModuleRegistry(catalog_for(args, Path(args.root)).roots)
    loaded = DecisionsetLoader(registry).load(args.ref)
    unknown = sorted(set(args.questions or ()) - set(loaded.questions))
    if unknown:
        print(f"error: unknown question: {', '.join(unknown)}", file=sys.stderr)
        return EXIT_USAGE
    module_root = registry.resolve(args.ref).root
    sets = read_label_sets(loaded, module_root, only=args.questions)
    provider = live_decision_provider(args) if args.live else oracle_for(sets)
    report = asyncio.run(_calibrate_and_close(loaded, sets, provider, args))
    path = write_report(module_root, report)
    if args.json:
        print(json.dumps({"report": str(path), **report}, ensure_ascii=False, indent=2))
    else:
        print(format_report(report))
        print(f"\nreport: {path}")
    return EXIT_OK


async def _calibrate_and_close(
    loaded: LoadedDecisionset,
    sets: dict[str, QuestionSets],
    provider: DecisionProvider,
    args: argparse.Namespace,
) -> dict[str, Any]:
    try:
        return await calibrate(
            loaded,
            sets,
            provider,
            provider_name=args.provider if args.live else "fake",
            model=args.model if args.live else None,
            target_precision=args.target_precision,
        )
    finally:
        # live 어댑터가 만든 HTTP 클라이언트를 닫는다 — 대역에는 닫을 것이 없다
        close = getattr(provider, "aclose", None)
        if close is not None:
            await close()


def _add_state_artifacts(command: argparse.ArgumentParser, *, with_config: bool = False) -> None:
    # deploy · validate · run 이 같은 입력으로 같은 판정을 내리도록 세 곳에 같은 플래그
    if with_config:
        # run 은 이미 설정 인자를 갖는다 — 검증 명령도 같은 설정에서 저장소 경로를 읽는다
        command.add_argument("--env", default=None, dest="environment")
        command.add_argument("--config-dir", default=DEFAULT_CONFIG_DIR, dest="config_dir")
    command.add_argument(
        "--state-artifact-root",
        default=None,
        dest="state_artifact_root",
        help=(
            "directory keeping originals replaced by state compaction "
            "(default: orchestrator.state_artifact_root from the config)"
        ),
    )


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser.

    CLI 파서를 만듭니다.
    """
    parser = argparse.ArgumentParser(prog="aaestro", description="Aaestro framework CLI")
    parser.add_argument("--root", default=".", help="repository root")
    parser.add_argument("--json", action="store_true", help="emit machine-readable output")
    subcommands = parser.add_subparsers(dest="command", required=True)

    deploy = subcommands.add_parser("deploy", help="validate a graph before deploying")
    deploy.add_argument("graph", help="path to the graph topology yaml")
    deploy.add_argument("--a2a-port-range", type=port_range, default=None, dest="a2a_port_range")
    _add_providers(deploy)
    _add_state_artifacts(deploy, with_config=True)
    deploy.set_defaults(handler=cmd_deploy)

    validate = subcommands.add_parser("validate", help="validate every graph")
    validate.add_argument("--a2a-port-range", type=port_range, default=None, dest="a2a_port_range")
    _add_providers(validate)
    _add_state_artifacts(validate, with_config=True)
    validate.set_defaults(handler=cmd_validate)

    status = subcommands.add_parser("status", help="summarise declared artifacts")
    status.add_argument("--env", default=None, dest="environment")
    status.add_argument("--config-dir", default=DEFAULT_CONFIG_DIR, dest="config_dir")
    status.set_defaults(handler=cmd_status)

    config = subcommands.add_parser("config", help="show resolved configuration")
    config.add_argument("environment", nargs="?", default=None)
    config.add_argument("--config-dir", default=DEFAULT_CONFIG_DIR, dest="config_dir")
    config.set_defaults(handler=cmd_config)

    run = subcommands.add_parser("run", help="submit a mission run")
    run.add_argument("graph", nargs="?", default=None, help="path to the graph topology yaml")
    run.add_argument(
        "--deployment",
        default=None,
        help="submit to a deployment through the control plane instead of driving the run here",
    )
    run.add_argument("--no-wait", action="store_true", dest="no_wait")
    run.add_argument(
        "--control-url",
        default=None,
        dest="control_url",
        help=f"control plane address for --deployment (default: {DEFAULT_CONTROL_URL})",
    )
    run.add_argument(
        "--control-token",
        default=None,
        dest="control_token",
        help=f"control plane token (defaults to ${CONTROL_TOKEN_ENV})",
    )
    run.add_argument("--wait-timeout", type=float, default=600.0, dest="wait_timeout_s")
    run.add_argument("--poll", type=float, default=1.0, dest="poll_s")
    run.add_argument("--input", type=json_object, default=None, help="initial state as json")
    run.add_argument("--run-id", default=None, dest="run_id", type=graph_run_id)
    _add_providers(run)
    _add_state_artifacts(run)
    run.add_argument(
        "--checkpointer",
        default=None,
        help="override the configured checkpoint backend (memory|postgres|redis)",
    )
    run.add_argument(
        "--env",
        default=None,
        dest="environment",
        help=f"configuration environment (default: ${ENVIRONMENT_ENV}, else dev)",
    )
    run.add_argument("--config-dir", default=DEFAULT_CONFIG_DIR, dest="config_dir")
    run.add_argument(
        "--agent",
        action="append",
        metavar="NAME=URL",
        help="agent control api address (repeatable)",
    )
    run.add_argument(
        "--agent-token",
        default=None,
        dest="agent_token",
        help="control api token for every agent (defaults to $AAESTRO_AGENT_TOKEN; "
        "$AAESTRO_AGENT_TOKEN_<NAME> overrides it per agent, NAME = agent name "
        "upper-cased with - as _)",
    )
    run.add_argument(
        "--service",
        action="store_true",
        help="drive a service graph's perpetual loop instead of a mission run",
    )
    run.add_argument(
        "--iterations",
        type=int,
        default=None,
        help="stop a service run after N iterations (default: until interrupted)",
    )
    run.set_defaults(handler=cmd_run)

    # 다른 프로세스의 run 을 조작하는 명령 — 별도 subcommand 로 둔다.
    # `run` 아래 subparser 로 넣으면 기존 `aaestro run <graph>` 형태가 깨진다
    for name, handler, helptext in (
        ("run-list", cmd_run_list, "list runs the control plane knows about"),
        ("run-drain", cmd_run_drain, "ask a run to stop after its current iteration"),
        ("run-resume", cmd_run_resume, "resume a halted run from its last iteration"),
        ("run-steer", cmd_run_steer, "redirect the task a run is executing, at its next turn"),
        (
            "run-checkpoints",
            cmd_run_checkpoints,
            "list the checkpoints a run can fork from",
        ),
        ("run-fork", cmd_run_fork, "start a new run from a checkpoint, with a state patch"),
        ("run-gate", cmd_run_gate, "show the approval gate a run is waiting on"),
        ("run-decide", cmd_run_decide, "approve, reject or edit a run's waiting approval gate"),
    ):
        command = subcommands.add_parser(name, help=helptext)
        if name != "run-list":
            command.add_argument("run_id", help="the run to operate on")
        else:
            command.add_argument(
                "--mode", default=None, choices=["mission", "service"], help="narrow by run mode"
            )
        if name == "run-steer":
            command.add_argument("text", help="the instruction to add to the conversation")
            command.add_argument(
                "--node", default=None, help="node to steer (default: the one running now)"
            )
            command.add_argument(
                "--by", default=None, help="who issues it, for the audit trail (default: operator)"
            )
        if name == "run-decide":
            command.add_argument(
                "--verdict",
                required=True,
                choices=["approve", "reject", "edit"],
                help="the decision to record",
            )
            # 서버의 DecisionRequest.by 가 필수라 클라이언트가 기본값을 채운다
            command.add_argument(
                "--by", default="operator", help="who decides, for the audit trail"
            )
            command.add_argument(
                "--gate", default=None, help="gate id (default: the gate the run waits on now)"
            )
            command.add_argument("--reason", default="", help="why, for the audit trail")
            command.add_argument(
                "--patch",
                type=json_object,
                default=None,
                help="state patch as a json object (edit only)",
            )
        if name in ("run-checkpoints", "run-fork"):
            command.add_argument(
                "--iteration",
                type=int,
                default=None,
                help="only this iteration of a service run (default: the most recent ones)",
            )
        if name == "run-fork":
            command.add_argument("--checkpoint", required=True, help="checkpoint id to fork from")
            command.add_argument(
                "--patch", type=json_object, default=None, help="state patch as a json object"
            )
            command.add_argument(
                "--run-id", default=None, dest="new_run_id", help="id of the new run"
            )
            command.add_argument(
                "--inherit-run-memory",
                action="store_true",
                dest="inherit_run_memory",
                help="read the source run's run-scope memory as run:<run id>:<alias> (read-only)",
            )
        command.add_argument(
            "--control-url",
            default=None,
            dest="control_url",
            help=f"control plane address (default: {DEFAULT_CONTROL_URL})",
        )
        command.add_argument(
            "--control-token",
            default=None,
            dest="control_token",
            help=f"control plane token (defaults to ${CONTROL_TOKEN_ENV})",
        )
        command.set_defaults(handler=handler)

    push = subcommands.add_parser("agent-push", help="upload a directory as build materials")
    push.add_argument("agent", help="the declared agent the materials belong to")
    push.add_argument("directory", help="build context: Dockerfile (optional) and src/")
    push.set_defaults(handler=cmd_agent_push)

    creators = []
    for kind in ("agent", "graph"):
        create = subcommands.add_parser(
            f"{kind}-create", help=f"create a {kind} declaration — the control plane issues its key"
        )
        create.add_argument("file", help="the declaration (yaml or json) without metadata.name")
        create.set_defaults(handler=cmd_declaration_create, kind=kind)
        creators.append(create)

    bake = subcommands.add_parser("agent-build", help="bake an agent image from its materials")
    bake.add_argument("agent", help="the declared agent to build")
    bake.add_argument("--wait", action="store_true", help="block until built or failed")
    bake.add_argument("--timeout-s", type=float, default=DEFAULT_BUILD_TIMEOUT_S, dest="timeout_s")
    bake.set_defaults(handler=cmd_agent_build)

    invoke = subcommands.add_parser(
        "agent-invoke", help="send a direct task to a deployed agent and wait for its result"
    )
    invoke.add_argument("agent", help="the deployed agent to send the task to")
    invoke.add_argument("--input", type=json_object, default={}, help="task input as a json object")
    invoke.add_argument("--timeout-s", type=task_timeout_s, default=None, dest="timeout_s")
    invoke.add_argument("--max-turns", type=positive_int, default=None, dest="max_turns")
    invoke.add_argument("--locale", default=None)
    invoke.add_argument(
        "--deployment",
        default=None,
        help="the deployment to send it to — required when several deployments run the agent",
    )
    invoke.set_defaults(handler=cmd_agent_invoke)

    tasks = subcommands.add_parser(
        "agent-tasks", help="list the tasks running on deployed agents (all, or one agent)"
    )
    tasks.add_argument("agent", nargs="?", default=None, help="limit to this agent")
    steer = subcommands.add_parser(
        "agent-steer", help="queue an instruction for one running task of an agent"
    )
    steer.add_argument("agent")
    steer.add_argument("text", help="the instruction")
    steer.add_argument("--task", default=None, help="task ref from agent-tasks")
    steer.add_argument("--by", default=None, help="who is steering (an audit hint, not identity)")
    steer_status = subcommands.add_parser(
        "agent-steer-status", help="show whether a queued agent steer was applied or dropped"
    )
    steer_status.add_argument("agent")
    steer_status.add_argument("steer_id")
    for command, handler in (
        (tasks, cmd_agent_tasks),
        (steer, cmd_agent_steer),
        (steer_status, cmd_agent_steer_status),
    ):
        command.add_argument(
            "--deployment",
            default=None,
            help="the deployment to ask — required when several deployments run the agent",
        )
        command.set_defaults(handler=handler)

    for command in (push, *creators, bake, invoke, tasks, steer, steer_status):
        command.add_argument(
            "--control-url",
            default=None,
            dest="control_url",
            help=f"control plane address (default: {DEFAULT_CONTROL_URL})",
        )
        command.add_argument(
            "--control-token",
            default=None,
            dest="control_token",
            help=f"control plane token (defaults to ${CONTROL_TOKEN_ENV})",
        )

    invite_create = subcommands.add_parser(
        "invite-create", help="issue a one-use signup invite code (printed once)"
    )
    invite_create.add_argument(
        "--days", type=invite_days, default=DEFAULT_INVITE_DAYS, help="lifetime in days (1-30)"
    )
    invite_list = subcommands.add_parser("invite-list", help="list invites (codes are not shown)")
    invite_revoke = subcommands.add_parser("invite-revoke", help="revoke an unused invite")
    invite_revoke.add_argument("invite_id", help="invite id from invite-list")
    account_list = subcommands.add_parser("account-list", help="list signed-up accounts")
    deactivate = subcommands.add_parser(
        "account-deactivate", help="deactivate a signed-up account and end its sessions"
    )
    deactivate.add_argument("name")
    activate = subcommands.add_parser("account-activate", help="activate a signed-up account")
    activate.add_argument("name")
    grant_pending = subcommands.add_parser(
        "grant-pending", help="list grants waiting for an operator decision"
    )
    grant_approve = subcommands.add_parser("grant-approve", help="approve a pending grant")
    grant_approve.add_argument("rule_id", help="rule id from grant-pending")
    grant_reject = subcommands.add_parser("grant-reject", help="reject a pending grant")
    grant_reject.add_argument("rule_id", help="rule id from grant-pending")
    session_create = subcommands.add_parser(
        "session-create", help="open a conversation session on a graph or an agent"
    )
    session_target = session_create.add_mutually_exclusive_group(required=True)
    session_target.add_argument("--graph", default=None, help="graph to run for each message")
    session_target.add_argument("--agent", default=None, help="agent to send each message to")
    session_create.add_argument(
        "--input-key", required=True, dest="input_key", help="input key that carries the message"
    )
    session_create.add_argument("--deployment", default=None)
    session_create.add_argument("--history-key", default=None, dest="history_key")
    session_create.add_argument(
        "--reply-key", default=None, dest="reply_key", help="agent targets only"
    )
    session_create.add_argument(
        "--result-key", default=None, dest="result_key", help="graph targets only"
    )
    session_create.add_argument("--history-turns", type=int, default=None, dest="history_turns")
    session_create.add_argument("--idle-close-s", type=float, default=None, dest="idle_close_s")
    session_create.add_argument("--compactor", default=None, help="needs --compactor-template")
    session_create.add_argument("--compactor-template", default=None, dest="compactor_template")
    session_list = subcommands.add_parser("session-list", help="list conversation sessions")
    session_list.add_argument("--status", default=None, help="limit to sessions in this status")
    session_show = subcommands.add_parser("session-show", help="show a session")
    session_send = subcommands.add_parser("session-send", help="send one message to a session")
    session_close = subcommands.add_parser("session-close", help="close a session")
    for command in (session_show, session_send, session_close):
        command.add_argument("session_id")
    session_send.add_argument("text", help="the message")
    session_send.add_argument(
        "--followup",
        choices=("steer", "new_run", "ignore"),
        default="new_run",
        help="what to do when the session already has a running run (default: new_run)",
    )
    session_send.add_argument("--message-id", default=None, dest="message_id")
    session_send.add_argument("--by", default=None, help="who is sending (an audit hint)")
    memory_deactivate = subcommands.add_parser(
        "memory-deactivate", help="hide one memory entry until it is restored"
    )
    memory_restore = subcommands.add_parser(
        "memory-restore", help="make a deactivated memory entry visible again"
    )
    for command in (memory_deactivate, memory_restore):
        command.add_argument("entry_id")
        command.add_argument("--reason", required=True, help="kept in the tombstone record only")
    memory_delete = subcommands.add_parser("memory-delete", help="remove one memory entry for good")
    memory_delete.add_argument("entry_id")
    memory_curate = subcommands.add_parser(
        "memory-curate", help="preview one curation pass over a memory space (records nothing)"
    )
    memory_curate.add_argument("space", help="space id, e.g. local:<agent>:<alias>")
    memory_curate.add_argument(
        "--dry-run", action="store_true", dest="dry_run", help="required — only previews"
    )
    for command, handler in (
        (grant_pending, cmd_grant_pending),
        (session_create, cmd_session_create),
        (session_list, cmd_session_list),
        (session_show, cmd_session_show),
        (session_send, cmd_session_send),
        (session_close, cmd_session_close),
        (grant_approve, cmd_grant_approve),
        (grant_reject, cmd_grant_reject),
        (invite_create, cmd_invite_create),
        (invite_list, cmd_invite_list),
        (invite_revoke, cmd_invite_revoke),
        (account_list, cmd_account_list),
        (deactivate, cmd_account_deactivate),
        (activate, cmd_account_activate),
        (memory_deactivate, cmd_memory_deactivate),
        (memory_restore, cmd_memory_restore),
        (memory_delete, cmd_memory_delete),
        (memory_curate, cmd_memory_curate),
    ):
        command.add_argument(
            "--control-url",
            default=None,
            dest="control_url",
            help=f"control plane address (default: {DEFAULT_CONTROL_URL})",
        )
        command.add_argument(
            "--control-token",
            default=None,
            dest="control_token",
            help=f"control plane token (defaults to ${CONTROL_TOKEN_ENV})",
        )
        command.set_defaults(handler=handler)

    prune = subcommands.add_parser(
        "state-artifacts-prune",
        help="delete state compaction originals older than the retention period",
    )
    _add_state_artifacts(prune, with_config=True)
    prune.set_defaults(handler=cmd_state_artifacts_prune)

    feedback_prune = subcommands.add_parser(
        "feedback-prune",
        help="delete run feedback records older than their retention period",
    )
    feedback_prune.add_argument("--env", default=None, dest="environment")
    feedback_prune.add_argument("--config-dir", default=DEFAULT_CONFIG_DIR, dest="config_dir")
    feedback_prune.set_defaults(handler=cmd_feedback_prune)

    memory_reindex = subcommands.add_parser(
        "memory-reindex",
        help="rebuild one memory space's index from its stored entries (current embedder)",
    )
    memory_reindex.add_argument("space", help="space id, e.g. local:<agent>:<alias>")
    memory_reindex.add_argument(
        "--memory-url",
        default=None,
        dest="memory_url",
        help=f"memory service address (default: $AAESTRO_MEMORY_URL or {DEFAULT_MEMORY_URL});"
        " the operator credential is read from $AAESTRO_MEMORY_ADMIN_TOKEN",
    )
    memory_reindex.set_defaults(handler=cmd_memory_reindex)

    login_hash = subcommands.add_parser(
        "login-hash", help="print a login users file line, reading the password from the terminal"
    )
    login_hash.add_argument("username", help="account name ([a-z0-9_.-]{1,64})")
    login_hash.set_defaults(handler=cmd_login_hash)

    decision = subcommands.add_parser("decision", help="decision model tooling")
    decision_commands = decision.add_subparsers(dest="decision_command", required=True)
    calibrate_cmd = decision_commands.add_parser(
        "calibrate", help="run a decisionset's label sets and write calibration/report.json"
    )
    calibrate_cmd.add_argument("ref", help="decisionsets/<name>@<version>")
    calibrate_cmd.add_argument(
        "--live",
        action="store_true",
        help="call the configured provider (costs real API calls) instead of the fake",
    )
    calibrate_cmd.add_argument("--provider", default=None, help="decision.providers key (--live)")
    calibrate_cmd.add_argument("--model", default=None, help="provider model id (--live)")
    calibrate_cmd.add_argument(
        "--target-precision",
        type=float,
        default=DEFAULT_TARGET_PRECISION,
        dest="target_precision",
    )
    calibrate_cmd.add_argument(
        "--question",
        action="append",
        default=None,
        dest="questions",
        help="calibrate only this question (repeatable) — e.g. leave out kinds the provider lacks",
    )
    calibrate_cmd.add_argument("--env", default=None, dest="environment")
    calibrate_cmd.add_argument("--config-dir", default=DEFAULT_CONFIG_DIR, dest="config_dir")
    calibrate_cmd.set_defaults(handler=cmd_decision_calibrate)

    check = subcommands.add_parser("check", help="report integrity discrepancies")
    check.add_argument("state", help="path to a yaml document describing observed state")
    check.set_defaults(handler=cmd_check)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run the CLI.

    CLI 를 실행합니다. 구조화 에러는 사람이 읽을 수 있게 출력하고 비정상 종료
    코드를 돌려줍니다 — 스택 트레이스를 그대로 뱉으면 운영자가 원인을 찾기
    어렵습니다.
    """
    parser = build_parser()
    args = parser.parse_args(argv)

    # 로그는 stderr 로 — stdout 은 명령 결과 전용이다. 섞이면 `--json` 출력을
    # 스크립트가 파싱할 수 없다 (출력과 진단의 분리는 CLI 의 기본 계약)
    configure(json_output=bool(args.json), stream_name="stderr")

    try:
        exit_code: int = args.handler(args)
    except AaestroError as err:
        print(f"error [{err.code}] {err.message}", file=sys.stderr)
        for key, value in err.details.items():
            print(f"  {key}: {value}", file=sys.stderr)
        return EXIT_FAILED
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
