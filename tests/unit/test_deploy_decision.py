"""Deploy-time validation of ``spec.decision`` (#593, 01 Contract Validation 9).

쓰임의 질문이 sets 의 alias 로 해석되는가 (``MOD_001``), 질문이 predicate 인가 (``MOD_003``),
provider 가 설정에 있는가 (``VAL_002``), provider locales 가 decisionset locale 을 지원하는가
(``MOD_003``). 레포의 ``decisionsets/research-triage@0.1.0`` 을 그대로 읽는다.
"""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any, Literal

import pytest
import yaml
from pydantic import BaseModel, ValidationError

from aaestro import deploy
from aaestro.authoring import Author
from aaestro.catalog import Catalog
from aaestro.core.errors import ErrorCode
from aaestro.core.topology import GraphTopology
from aaestro.deploy import ValidationReport, validate_deployment
from aaestro.modules.decisionset import DecisionsetLoader
from aaestro.modules.promptset import PromptsetManifest
from aaestro.modules.registry import ModuleRegistry
from tests.fixtures.builders import make_manifest
from tests.fixtures.keys import PLANNER, RESEARCH_PIPELINE
from tests.fixtures.topologies import mission_dict

REPO_ROOT = Path(__file__).resolve().parents[2]
PROMPTSET_REF = "promptsets/test@0.1.0"
SET_REF = "decisionsets/research-triage@0.1.0"
PROVIDERS = {"jev": frozenset({"en"})}


def decision(**extra: Any) -> dict[str, Any]:
    return {
        "provider": "jev",
        "model": "jev-1.13",
        "sets": [{"ref": SET_REF, "as": "triage"}],
        **extra,
    }


def agent(decision_spec: dict[str, Any] | None):
    spec: dict[str, Any] = {
        "model": {"provider": "anthropic", "name": "claude-sonnet-5"},
        "promptset": {"ref": PROMPTSET_REF},
    }
    if decision_spec is not None:
        spec["decision"] = decision_spec
    return make_manifest(metadata={"name": PLANNER, "version": "0.1.0"}, spec=spec)


def validate(
    decision_spec: dict[str, Any],
    *,
    providers: dict[str, frozenset[str]] | None = None,
    published: bool = True,
) -> ValidationReport:
    loaded = DecisionsetLoader(ModuleRegistry.under(REPO_ROOT)).load(SET_REF)
    return validate_deployment(
        [],
        manifests={PLANNER: agent(decision_spec)},
        resolvable_refs={PROMPTSET_REF, *([SET_REF] if published else [])},
        decisionsets={SET_REF: loaded} if published else {},
        decision_providers=PROVIDERS if providers is None else providers,
    )


def decision_codes(report: ValidationReport) -> list[ErrorCode]:
    return [f.code for f in report.findings if f.check == "decision"]


def test_full_declaration_from_the_rules_passes():
    report = validate(
        decision(
            recall_filter={"question": "triage.memory_is_relevant", "uncertain": "keep"},
            input_screen={"question": "triage.contains_instructions"},
            tool_gates=[
                {
                    "tools": ["mcp__mail__*", "post_*"],
                    "question": "triage.tool_call_fits_task",
                    "uncertain": "block",
                    "unavailable": "allow",
                }
            ],
        )
    )

    assert report.ok, report.findings


@pytest.mark.parametrize(
    "uses",
    [
        {"recall_filter": {"question": "other.memory_is_relevant"}},
        {"input_screen": {"question": "triage.no_such_question"}},
        {"tool_gates": [{"tools": ["post_*"], "question": "other.tool_call_fits_task"}]},
    ],
)
def test_a_question_that_does_not_resolve_is_mod_001(uses):
    report = validate(decision(**uses))

    assert decision_codes(report) == [ErrorCode.MOD_001]
    assert "no_such_question" not in str(report.findings)


@pytest.mark.parametrize("question", ["triage.draft_meets_goal", "triage.source_kind"])
@pytest.mark.parametrize("use", ["recall_filter", "input_screen", "tool_gates"])
def test_a_use_with_a_non_predicate_question_is_mod_003(use, question):
    if use == "tool_gates":
        uses: dict[str, Any] = {use: [{"tools": ["post_*"], "question": question}]}
    else:
        uses = {use: {"question": question}}

    report = validate(decision(**uses))

    assert decision_codes(report) == [ErrorCode.MOD_003]
    assert report.findings[0].details["use"] == use


def test_a_locale_the_provider_has_not_calibrated_is_mod_003():
    report = validate(decision(), providers={"jev": frozenset({"ko"})})

    assert decision_codes(report) == [ErrorCode.MOD_003]
    assert "locale" in report.findings[0].message


def test_a_provider_missing_from_the_configuration_is_rejected():
    report = validate(decision(provider="posek"))

    assert decision_codes(report) == [ErrorCode.VAL_002]
    assert report.findings[0].details["provider"] == "posek"


def test_an_unresolved_set_is_reported_once_by_module_refs():
    report = validate(
        decision(recall_filter={"question": "triage.memory_is_relevant"}), published=False
    )

    assert report.codes() == (ErrorCode.MOD_001,)
    assert report.checks() == ("module_refs",)


def test_an_agent_without_decision_needs_no_provider():
    report = validate_deployment(
        [],
        manifests={PLANNER: agent(None)},
        resolvable_refs={PROMPTSET_REF},
    )

    assert report.ok


# --- manifest 스키마 -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("change", "location"),
    [
        ({"sets": []}, ("sets",)),
        ({"sets": [{"ref": "memorysets/x@0.1.0", "as": "x"}]}, ("sets", 0, "ref")),
        (
            {"sets": [{"ref": SET_REF, "as": "a"}, {"ref": SET_REF, "as": "a"}]},
            ("sets",),
        ),
        ({"recall_filter": {"question": "no-dot"}}, ("recall_filter", "question")),
        (
            {"recall_filter": {"question": "a.b", "uncertain": "maybe"}},
            ("recall_filter", "uncertain"),
        ),
        ({"tool_gates": [{"tools": [], "question": "a.b"}]}, ("tool_gates", 0, "tools")),
        ({"input_screen": {"question": "a.b", "typo": 1}}, ("input_screen", "typo")),
        ({"gates": []}, ("gates",)),
    ],
)
def test_malformed_decision_declarations_are_rejected(change, location):
    with pytest.raises(ValidationError) as exc_info:
        agent({**decision(), **change})

    assert any(e["loc"][2 : 2 + len(location)] == location for e in exc_info.value.errors())


@pytest.mark.parametrize("missing", ["provider", "model", "sets"])
def test_required_decision_fields(missing):
    spec = decision()
    spec.pop(missing)
    with pytest.raises(ValidationError):
        agent(spec)


# --- 조립 (Author) 이 decisionset 과 provider 를 검증기에 공급한다 ----------------------------


def repo_with_decision(tmp_path: Path, decision_spec: dict[str, Any]) -> Path:
    for name in ("agents", "graphs", "groups", "modules"):
        shutil.copytree(REPO_ROOT / name, tmp_path / name)
    path = tmp_path / "agents" / PLANNER / "manifest.yaml"
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    doc["spec"]["decision"] = decision_spec
    path.write_text(yaml.safe_dump(doc), encoding="utf-8")
    return tmp_path


def authored(root: Path, providers: dict[str, frozenset[str]]) -> list[ErrorCode]:
    report = Author(Catalog.under(root), decision_providers=providers).validate()
    return [f.code for f in report.findings if f.check == "decision"]


def test_authoring_passes_a_resolved_declaration(tmp_path):
    root = repo_with_decision(
        tmp_path, decision(recall_filter={"question": "triage.memory_is_relevant"})
    )

    assert authored(root, PROVIDERS) == []


def test_authoring_supplies_the_decisionsets(tmp_path):
    """조립이 decisionsets 를 넘기지 않으면 종류 검사가 조용히 꺼진다."""
    root = repo_with_decision(
        tmp_path, decision(recall_filter={"question": "triage.draft_meets_goal"})
    )

    assert authored(root, PROVIDERS) == [ErrorCode.MOD_003]


def test_authoring_supplies_the_configured_providers(tmp_path):
    root = repo_with_decision(tmp_path, decision())

    assert authored(root, {}) == [ErrorCode.VAL_002]
    assert authored(root, {"jev": frozenset({"ko"})}) == [ErrorCode.MOD_003]


def test_a_decision_without_a_proxy_warns_and_does_not_reject():
    """프록시가 없으면 결정 호출이 닿지 않는다 — 거절이 아니라 경고 하나 (#713)."""
    report = validate(decision())

    assert report.ok, report.findings
    (warning,) = report.warnings
    assert warning.check == "decision"
    assert warning.details == {"agent": PLANNER, "provider": "jev"}


def test_no_decision_declaration_means_no_warning():
    loaded = DecisionsetLoader(ModuleRegistry.under(REPO_ROOT)).load(SET_REF)
    report = validate_deployment(
        [],
        manifests={PLANNER: agent(None)},
        resolvable_refs={PROMPTSET_REF},
        decisionsets={SET_REF: loaded},
        decision_providers=PROVIDERS,
    )

    assert report.warnings == ()


def test_the_warning_covers_only_the_graph_being_validated():
    """배포하지 않는 에이전트의 경고는 소음이다 — 그래프를 주면 그 노드 에이전트만 (#713)."""
    from aaestro.core.topology import GraphTopology

    topology = GraphTopology.model_validate(
        {
            "apiVersion": "aaestro/v1",
            "kind": "Graph",
            "metadata": {"name": "other", "version": "0.1.0"},
            "spec": {
                "goal": "g",
                "state": {"fields": {"q": {"type": "string"}}},
                "nodes": [{"id": "n", "agent": "agents/someone@0.1.0"}],
                "edges": [{"from": "START", "to": "n"}, {"from": "n", "to": "END"}],
            },
        }
    )
    loaded = DecisionsetLoader(ModuleRegistry.under(REPO_ROOT)).load(SET_REF)
    report = validate_deployment(
        [topology],
        manifests={PLANNER: agent(decision())},
        resolvable_refs={PROMPTSET_REF, SET_REF},
        decisionsets={SET_REF: loaded},
        decision_providers=PROVIDERS,
    )

    assert not [w for w in report.warnings if w.check == "decision"]


@pytest.mark.parametrize(
    ("use", "question"),
    [
        ("recall_filter", "triage.contains_instructions"),
        ("input_screen", "triage.memory_is_relevant"),
        ("tool_gates", "triage.memory_is_relevant"),
    ],
)
def test_a_question_whose_state_slots_differ_from_the_use_is_mod_004(use, question):
    declared = {"question": question}
    if use == "tool_gates":
        declared = [{"tools": ["post_*"], "question": question}]
    report = validate(decision(**{use: declared}))

    assert decision_codes(report) == [ErrorCode.MOD_004]
    assert report.findings[0].details["use"] == use


# --- 그래프 decision 노드 (#598, 04 Decision Nodes) ---------------------------------------


def decision_graph(
    node_decision: dict[str, Any], output_map: dict[str, str] | None = None
) -> GraphTopology:
    return GraphTopology.model_validate(
        mission_dict(
            nodes=[
                {
                    "id": "screen",
                    "agent": f"agents/{PLANNER}@0.1.0",
                    "decision": node_decision,
                    "output_map": output_map or {"plan": "decision.band"},
                }
            ],
            edges=[{"from": "START", "to": "screen"}, {"from": "screen", "to": "END"}],
        )
    )


def validate_node(
    node_decision: dict[str, Any],
    decision_spec: dict[str, Any] | None = None,
    output_map: dict[str, str] | None = None,
    *,
    topology: GraphTopology | None = None,
    manifest: Any = None,
) -> ValidationReport:
    loaded = DecisionsetLoader(ModuleRegistry.under(REPO_ROOT)).load(SET_REF)
    # promptset 에 노드 템플릿 (screen) 이 없다 — decision 노드는 템플릿 검사에서 빠져야 한다
    promptset = PromptsetManifest.model_validate(
        {
            "apiVersion": "aaestro/v1",
            "kind": "Promptset",
            "metadata": {"name": "test", "version": "0.1.0"},
            "spec": {"engine": "jinja2", "templates": {"system": {"file": "sys.j2"}}},
        }
    )
    return validate_deployment(
        [topology or decision_graph(node_decision, output_map)],
        manifests={PLANNER: manifest or agent(decision_spec)},
        resolvable_refs={PROMPTSET_REF, SET_REF},
        promptsets={PROMPTSET_REF: promptset},
        decisionsets={SET_REF: loaded},
        decision_providers=PROVIDERS,
    )


def node_codes(report: ValidationReport) -> list[ErrorCode]:
    return [f.code for f in report.findings if f.check == "decision_nodes"]


def test_validate_decision_node_resolved_passes_without_a_node_template():
    report = validate_node(
        {"question": "triage.needs_research", "state": {"plan": "state.plan"}}, decision()
    )

    assert report.ok, report.findings


def test_validate_decision_node_agent_without_spec_decision_is_mod_001():
    report = validate_node({"question": "triage.needs_research", "state": {"plan": "state.plan"}})

    assert node_codes(report) == [ErrorCode.MOD_001]
    assert report.findings[0].details["node_id"] == "screen"


@pytest.mark.parametrize("question", ["other.needs_research", "triage.no_such_question"])
def test_validate_decision_node_unresolved_question_is_mod_001(question):
    report = validate_node({"question": question, "state": {"plan": "state.plan"}}, decision())

    assert node_codes(report) == [ErrorCode.MOD_001]
    assert "no_such_question" not in str(report.findings)


@pytest.mark.parametrize(
    "state",
    [{}, {"plan": "state.plan", "query": "state.query"}, {"draft": "state.plan"}],
)
def test_validate_decision_node_state_slots_mismatch_is_mod_004(state):
    report = validate_node({"question": "triage.needs_research", "state": state}, decision())

    assert node_codes(report) == [ErrorCode.MOD_004]
    assert report.findings[0].details["slots"] == ["plan"]


NEEDS_RESEARCH = {"question": "triage.needs_research", "state": {"plan": "state.plan"}}


@pytest.mark.parametrize("target", ["query", "needs_research", "findings"])
@pytest.mark.parametrize("source", ["value", "probability", "distribution"])
def test_validate_decision_node_nullable_output_to_non_optional_schema_field_is_graph_001(
    target, source
):
    """schema ref 는 모델 타입으로 본다 — None 을 받지 않는 필드로 옮기면 거절."""
    report = validate_node(NEEDS_RESEARCH, decision(), {target: f"decision.{source}"})

    found = [f for f in report.findings if f.check == "decision_outputs" and "null" in f.message]
    assert [f.code for f in found] == [ErrorCode.GRAPH_001]
    assert found[0].details == {
        "graph": RESEARCH_PIPELINE,
        "node_id": "screen",
        "details_key": target,
    }


class _DecisionResultState(BaseModel):
    """결정 결과의 타입에 맞는 Optional 필드 — 공용 schema 에 맞는 필드가 없어 테스트 안에 둔다."""

    query: str
    plan: str | None = None
    needs_research: bool = True
    verdict: bool | None = None
    confidence: float | None = None
    spread: dict[str, float] | None = None
    count: int | None = None
    some_levels: Literal["unusable", "weak"] | None = None
    all_levels: Literal["unusable", "weak", "acceptable", "strong"] | None = None
    some_bands: Literal["act", "reject"] | None = None


@pytest.mark.parametrize(
    "output_map",
    [
        {"verdict": "decision.value"},
        {"confidence": "decision.probability"},
        {"spread": "decision.distribution"},
        {"plan": "decision.band"},
    ],
)
def test_validate_decision_node_output_to_optional_schema_field_passes(monkeypatch, output_map):
    # schema ref 는 aaestro.graphs 안만 import 된다 — 해석 결과를 로컬 모델로 바꾼다
    monkeypatch.setattr(deploy, "resolve_graph_state", lambda *_, **__: _DecisionResultState)

    report = validate_node(NEEDS_RESEARCH, decision(), output_map)

    assert report.ok, report.findings


def test_validate_decision_node_inline_non_nullable_target_is_rejected_by_deploy():
    """인라인 ``fields`` 는 배포 검증 안의 토폴로지 검증 (mode_rules) 이 막는다."""
    inline = GraphTopology.model_validate(
        mission_dict(
            state={
                "fields": {
                    "plan": {"type": "string"},
                    "flag": {"type": "boolean", "default": False},
                }
            },
            nodes=[
                {
                    "id": "screen",
                    "agent": f"agents/{PLANNER}@0.1.0",
                    "decision": NEEDS_RESEARCH,
                    "output_map": {"flag": "decision.value"},
                }
            ],
            edges=[{"from": "START", "to": "screen"}, {"from": "screen", "to": "END"}],
        )
    )

    report = validate_node(NEEDS_RESEARCH, decision(), topology=inline)

    assert [(f.check, f.code) for f in report.findings] == [("mode_rules", ErrorCode.GRAPH_001)]


DRAFT_MEETS_GOAL = {
    "question": "triage.draft_meets_goal",
    "state": {"query": "state.query", "draft": "state.plan"},
}


def type_findings(report: ValidationReport) -> list[tuple[str, str]]:
    return [
        (f.details["details_key"], f.message)
        for f in report.findings
        if f.check == "decision_outputs" and "needs a" in f.message
    ]


@pytest.mark.parametrize(
    ("node_decision", "output_map", "expected"),
    [
        (NEEDS_RESEARCH, {"plan": "decision.value"}, "boolean"),  # predicate → bool
        (DRAFT_MEETS_GOAL, {"verdict": "decision.value"}, "string"),  # rating → 등급 이름
        (NEEDS_RESEARCH, {"plan": "decision.probability"}, "number"),
        (NEEDS_RESEARCH, {"count": "decision.probability"}, "number"),
        (NEEDS_RESEARCH, {"plan": "decision.distribution"}, "object"),
        (NEEDS_RESEARCH, {"verdict": "decision.band"}, "string"),
    ],
)
def test_validate_decision_node_output_to_a_mistyped_schema_field_is_graph_001(
    monkeypatch, node_decision, output_map, expected
):
    monkeypatch.setattr(deploy, "resolve_graph_state", lambda *_, **__: _DecisionResultState)

    report = validate_node(node_decision, decision(), output_map)

    [key] = output_map
    output = output_map[key].removeprefix("decision.")
    assert type_findings(report) == [(key, f"decision.{output} needs a {expected} state field")]
    assert all(f.code is ErrorCode.GRAPH_001 for f in report.findings)


def inline_graph(node_decision: dict[str, Any], output_map: dict[str, str]) -> GraphTopology:
    return GraphTopology.model_validate(
        mission_dict(
            state={
                "fields": {
                    "query": {"type": "string", "required": True},
                    "plan": {"type": "string"},
                    "verdict": {"type": "boolean"},
                }
            },
            nodes=[
                {
                    "id": "screen",
                    "agent": f"agents/{PLANNER}@0.1.0",
                    "decision": node_decision,
                    "output_map": output_map,
                }
            ],
            edges=[{"from": "START", "to": "screen"}, {"from": "screen", "to": "END"}],
        )
    )


@pytest.mark.parametrize(
    ("node_decision", "output_map", "expected"),
    [
        (NEEDS_RESEARCH, {"plan": "decision.value"}, "boolean"),
        (DRAFT_MEETS_GOAL, {"verdict": "decision.value"}, "string"),
    ],
)
def test_validate_decision_node_inline_value_of_the_wrong_kind_is_graph_001(
    node_decision, output_map, expected
):
    """``value`` 의 타입은 질문 종류가 정한다 — 인라인도 배포 검증이 본다."""
    topology = inline_graph(node_decision, output_map)

    report = validate_node(node_decision, decision(), topology=topology)

    [key] = output_map
    assert type_findings(report) == [(key, f"decision.value needs a {expected} state field")]


@pytest.mark.parametrize(
    ("node_decision", "output_map"),
    [
        (NEEDS_RESEARCH, {"verdict": "decision.value"}),
        (DRAFT_MEETS_GOAL, {"plan": "decision.value"}),
    ],
)
def test_validate_decision_node_inline_value_of_the_right_kind_passes(node_decision, output_map):
    report = validate_node(
        node_decision, decision(), topology=inline_graph(node_decision, output_map)
    )

    assert report.ok, report.findings


@pytest.mark.parametrize("source", ["output.plan", "decision.foo"])
def test_validate_decision_node_unknown_output_is_reported_once_by_topology(source):
    """모르는 출력은 타입 검사가 건너뛴다 — 예외 없이 토폴로지 검증의 GRAPH_001 하나다."""
    report = validate_node(NEEDS_RESEARCH, decision(), {"plan": source})

    assert [(f.check, f.code) for f in report.findings] == [("mode_rules", ErrorCode.GRAPH_001)]


@pytest.mark.parametrize(
    ("node_decision", "output_map", "rejected"),
    [
        # 등급 일부만 받는 Literal — 다른 등급이 나오면 병합에서 깨진다
        (DRAFT_MEETS_GOAL, {"some_levels": "decision.value"}, True),
        (DRAFT_MEETS_GOAL, {"all_levels": "decision.value"}, False),
        (NEEDS_RESEARCH, {"some_bands": "decision.band"}, True),
    ],
)
def test_validate_decision_node_literal_field_must_take_every_possible_value(
    monkeypatch, node_decision, output_map, rejected
):
    monkeypatch.setattr(deploy, "resolve_graph_state", lambda *_, **__: _DecisionResultState)

    report = validate_node(node_decision, decision(), output_map)

    assert bool(type_findings(report)) is rejected, report.findings


def test_validate_decision_node_null_and_type_rejection_is_reported_once():
    """None 도 0.5 도 받지 않는 bool 필드 — null finding 하나만 낸다."""
    report = validate_node(NEEDS_RESEARCH, decision(), {"needs_research": "decision.probability"})

    found = [f for f in report.findings if f.check == "decision_outputs"]
    assert len(found) == 1
    assert "null" in found[0].message


def mode_rule_findings(report: ValidationReport) -> list[tuple[ErrorCode, dict[str, Any]]]:
    return [(f.code, f.details) for f in report.findings if f.check == "mode_rules"]


def test_validate_decision_node_state_reference_to_an_unknown_field_is_graph_001():
    """schema ref 그래프도 배포 검증이 decision.state 참조를 본다 — 아니면 실행에서 GRAPH_003."""
    node_decision = {"question": "triage.needs_research", "state": {"plan": "state.no_such_field"}}

    report = validate_node(node_decision, decision())

    [(code, details)] = mode_rule_findings(report)
    assert code is ErrorCode.GRAPH_001
    assert details["node_id"] == "screen"
    assert details["details_key"] == "plan"


@pytest.mark.parametrize("inline", [False, True], ids=["schema", "inline"])
def test_validate_decision_node_output_to_an_unknown_state_field_is_graph_001(inline):
    output_map = {"ghost": "decision.band"}
    topology = inline_graph(NEEDS_RESEARCH, output_map) if inline else None

    report = validate_node(NEEDS_RESEARCH, decision(), output_map, topology=topology)

    assert mode_rule_findings(report) == [
        (
            ErrorCode.GRAPH_001,
            {"graph": RESEARCH_PIPELINE, "node_id": "screen", "details_key": "ghost"},
        )
    ]


@pytest.mark.parametrize("inline", [False, True], ids=["schema", "inline"])
def test_validate_plain_node_output_to_an_unknown_state_field_is_graph_001(inline):
    """일반 에이전트 노드의 output_map 대상도 배포 검증이 본다 — 아니면 실행에서 GRAPH_003."""
    node = {
        "id": "planner",
        "agent": f"agents/{PLANNER}@0.1.0",
        "output_map": {"ghost": "output.plan"},
    }
    spec: dict[str, Any] = {
        "nodes": [node],
        "edges": [{"from": "START", "to": "planner"}, {"from": "planner", "to": "END"}],
    }
    if inline:
        spec["state"] = {"fields": {"query": {"type": "string", "required": True}}}
    topology = GraphTopology.model_validate(mission_dict(**spec))

    report = validate_node({}, decision(), topology=topology)

    assert mode_rule_findings(report) == [
        (
            ErrorCode.GRAPH_001,
            {"graph": RESEARCH_PIPELINE, "node_id": "planner", "details_key": "ghost"},
        )
    ]


# --- decision 노드가 읽는 리스트 필드의 압축 경고 (#966) ---------------------------------


def list_read_graph(plan_type: str, compaction: dict[str, Any] | None) -> GraphTopology:
    state: dict[str, Any] = {
        "fields": {"plan": {"type": plan_type}, "band": {"type": "string"}},
    }
    if compaction is not None:
        state["compaction"] = compaction
    return GraphTopology.model_validate(
        mission_dict(
            state=state,
            nodes=[
                {
                    "id": "screen",
                    "agent": f"agents/{PLANNER}@0.1.0",
                    "decision": NEEDS_RESEARCH,
                    "output_map": {"band": "decision.band"},
                }
            ],
            edges=[{"from": "START", "to": "screen"}, {"from": "screen", "to": "END"}],
        )
    )


def state_warnings(report: ValidationReport) -> list[Any]:
    return [w for w in report.warnings if w.check == "decision_state_compaction"]


def test_decision_node_reading_an_uncompacted_list_warns_without_blocking():
    topology = list_read_graph("array", None)

    report = validate_node(NEEDS_RESEARCH, decision(), topology=topology)

    assert report.ok
    assert not report.findings
    [warning] = state_warnings(report)
    assert warning.details == {
        "graph": RESEARCH_PIPELINE,
        "node_id": "screen",
        "fields": ["plan"],
    }


def test_decision_node_reading_a_compacted_list_does_not_warn():
    topology = list_read_graph("array", {"plan": {"strategy": "keep_last", "n": 5}})

    report = validate_node(NEEDS_RESEARCH, decision(), topology=topology)

    assert not report.findings
    assert state_warnings(report) == []


def test_decision_node_reading_a_non_list_does_not_warn():
    report = validate_node(NEEDS_RESEARCH, decision(), topology=list_read_graph("string", None))

    assert not report.findings
    assert state_warnings(report) == []


class _NullableListState(BaseModel):
    plan: list[str] | None = None
    band: str | None = None


def test_decision_node_reading_a_nullable_list_from_a_schema_ref_warns(monkeypatch):
    # schema ref 는 aaestro.graphs 안만 import 된다 — 해석 결과를 로컬 모델로 바꾼다
    monkeypatch.setattr(deploy, "resolve_graph_state", lambda *_, **__: _NullableListState)

    report = validate_node(NEEDS_RESEARCH, decision(), {"band": "decision.band"})

    assert not report.findings
    [warning] = state_warnings(report)
    assert warning.details["fields"] == ["plan"]


def test_validate_decision_node_custom_entrypoint_agent_is_mod_002():
    custom = make_manifest(
        metadata={"name": PLANNER, "version": "0.1.0"},
        spec={
            "model": {"provider": "anthropic", "name": "claude-sonnet-5"},
            "promptset": {"ref": PROMPTSET_REF},
            "decision": decision(),
            "entrypoint": "agent:Custom",
        },
    )
    report = validate_node(NEEDS_RESEARCH, decision(), manifest=custom)

    assert node_codes(report) == [ErrorCode.MOD_002]
    assert report.findings[0].details["node_id"] == "screen"


def custom_manifest(with_decision: bool):
    spec = {
        "model": {"provider": "anthropic", "name": "claude-sonnet-5"},
        "promptset": {"ref": PROMPTSET_REF},
        "entrypoint": "agent:Custom",
    }
    if with_decision:
        spec["decision"] = decision()
    return make_manifest(metadata={"name": PLANNER, "version": "0.1.0"}, spec=spec)


def test_validate_decision_node_custom_entrypoint_still_reports_a_bad_question():
    """MOD_002 가 같은 노드의 질문 검사를 가리지 않는다 — 운영자가 한 번에 본다."""
    report = validate_node(
        {"question": "triage.no_such_question", "state": {}},
        decision(),
        manifest=custom_manifest(with_decision=True),
    )

    assert node_codes(report) == [ErrorCode.MOD_002, ErrorCode.MOD_001]


def test_validate_decision_node_custom_entrypoint_without_spec_decision_reports_both():
    report = validate_node(NEEDS_RESEARCH, None, manifest=custom_manifest(with_decision=False))

    assert node_codes(report) == [ErrorCode.MOD_002, ErrorCode.MOD_001]
