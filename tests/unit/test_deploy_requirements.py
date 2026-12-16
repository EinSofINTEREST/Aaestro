"""Deploy validation of skillset requirements (#436, 04 Loading Isolation).

requirements 는 커스텀 이미지 빌드만 설치한다 — declarative 에이전트에 붙으면 설치할 곳이 없어
배포가 거절하고, 같은 패키지를 서로 다른 버전으로 고정한 스킬셋 조합도 거절한다.
"""

from __future__ import annotations

from aaestro.core.errors import ErrorCode
from aaestro.core.topology import GraphTopology
from aaestro.deploy import validate_deployment
from aaestro.modules.skillset import SkillsetRequirement
from tests.fixtures.builders import make_manifest

WITH = "skillsets/needs-six@0.1.0"
OTHER = "skillsets/older-six@0.1.0"
PLAIN = "skillsets/plain@0.1.0"
REQUIREMENTS = {
    WITH: (SkillsetRequirement(name="six", line="six==1.16.0", pin="1.16.0"),),
    OTHER: (SkillsetRequirement(name="six", line="six==1.15.0", pin="1.15.0"),),
}


def agent(name: str, *skillsets: str):
    return make_manifest(
        metadata={"name": name, "version": "0.1.0"},
        spec={
            "model": {"provider": "anthropic", "name": "claude-sonnet-5"},
            "promptset": {"ref": "promptsets/test@0.1.0"},
            "skillsets": [{"ref": ref} for ref in skillsets],
        },
    )


def solo_graph(agent_name: str) -> GraphTopology:
    return GraphTopology.model_validate(
        {
            "apiVersion": "aaestro/v1",
            "kind": "Graph",
            "metadata": {"name": "g", "version": "1.0.0"},
            "spec": {
                "mode": "mission",
                "goal": "test",
                "state": {"schema": "aaestro.graphs.schemas:ResearchState"},
                "nodes": [{"id": "step", "agent": f"agents/{agent_name}@0.1.0"}],
                "edges": [{"from": "START", "to": "step"}, {"from": "step", "to": "END"}],
            },
        }
    )


def run(manifest, *, built_agents=(), requirements=None, graph_agent=None):
    return validate_deployment(
        [solo_graph(graph_agent or manifest.name)],
        manifests={manifest.name: manifest},
        resolvable_refs={"promptsets/test@0.1.0", WITH, OTHER, PLAIN},
        skillset_requirements=REQUIREMENTS if requirements is None else requirements,
        built_agents=built_agents,
    )


def _findings(report):
    return [f for f in report.findings if f.check == "skillset_requirements"]


def test_a_declarative_agent_with_requirements_is_refused_naming_agent_and_skillset():
    report = run(agent("solo", WITH, PLAIN))

    (finding,) = _findings(report)
    assert finding.code == ErrorCode.MOD_002
    assert finding.details == {"agent": "solo", "skillsets": [WITH]}


def test_an_agent_outside_the_deployed_graph_is_not_refused_for_its_image():
    report = run(agent("solo", WITH), graph_agent="other")

    assert _findings(report) == []


def test_a_custom_agent_with_requirements_passes():
    assert _findings(run(agent("solo", WITH), built_agents={"solo"})) == []


def test_without_a_material_store_the_declarative_check_is_skipped():
    assert _findings(run(agent("solo", WITH), built_agents=None)) == []


def test_conflicting_pins_are_refused_even_for_a_custom_agent():
    report = run(agent("solo", WITH, OTHER), built_agents={"solo"})

    (finding,) = _findings(report)
    assert finding.code == ErrorCode.MOD_002
    assert finding.details == {"agent": "solo", "package": "six", "skillsets": [WITH, OTHER]}


def test_the_same_pin_in_two_skillsets_passes():
    twin = "skillsets/twin@0.1.0"
    requirements = {**REQUIREMENTS, twin: REQUIREMENTS[WITH]}

    report = run(agent("solo", WITH, twin), built_agents={"solo"}, requirements=requirements)

    assert _findings(report) == []


def test_skillsets_without_requirements_change_nothing():
    for built in ((), {"solo"}):
        assert _findings(run(agent("solo", PLAIN), built_agents=built)) == []


def test_requirements_of_an_undeclared_skillset_do_not_count():
    """선언하지 않은 스킬셋의 requirements 는 그 에이전트와 무관하다."""
    assert _findings(run(agent("solo", PLAIN))) == []
