"""Decision provider wiring at agentd startup (#595).

``spec.decision`` 이 있으면 agentd 가 어댑터 레지스트리로 provider 클라이언트를 만들고, 그 주소는
runtime 이 주입한 프록시 창구다. 키는 env 에 없다 — 자격은 에이전트 신원이다.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import structlog
import yaml

from aaestro.access.model import ACCESS_CREDENTIAL_ENV
from aaestro.agentd.__main__ import build_executor
from aaestro.agentd.bootstrap import decision_client, decision_uses
from aaestro.agentd.health import agent_health
from aaestro.core.agent import HealthState
from aaestro.core.errors import AaestroError
from aaestro.core.manifest import AgentManifest
from aaestro.decision import DECISION_KIND_ENV, DECISION_TIMEOUT_ENV, DECISION_URL_ENV
from tests.fixtures.keys import RESEARCHER

REPO_ROOT = Path(__file__).resolve().parents[3]
RESEARCHER_MANIFEST = REPO_ROOT / "agents" / RESEARCHER / "manifest.yaml"
PROXY = "http://aaestro-egress:8081/decision/jev"
WIRED = {
    DECISION_URL_ENV: PROXY,
    DECISION_KIND_ENV: "jev",
    DECISION_TIMEOUT_ENV: "3.0",
    ACCESS_CREDENTIAL_ENV: "cred-researcher",
}


def deciding() -> AgentManifest:
    doc = yaml.safe_load(RESEARCHER_MANIFEST.read_text("utf-8"))
    doc["spec"]["decision"] = {
        "provider": "jev",
        "model": "jev-1.13",
        "sets": [{"ref": "decisionsets/research-triage@0.1.0", "as": "triage"}],
    }
    return AgentManifest.model_validate(doc)


@pytest.fixture(autouse=True)
def _standard_path(monkeypatch):
    monkeypatch.delenv("AAESTRO_EXECUTOR", raising=False)
    monkeypatch.setenv("AAESTRO_ROOT", str(REPO_ROOT))


async def test_build_executor_with_spec_decision_builds_the_provider_on_the_proxy(monkeypatch):
    for name, value in WIRED.items():
        monkeypatch.setenv(name, value)

    executor = await build_executor(deciding())

    client = executor.decision
    assert client is not None
    assert (client.agent, client.provider_kind, client.model) == (RESEARCHER, "jev", "jev-1.13")
    assert client.timeout_s == 3.0
    assert client.provider._endpoint == f"{PROXY}/v1/systemone"
    # 키가 아니라 신원을 싣는다 — 프록시가 떼고 운영자 키를 붙인다
    assert client.provider._headers == {"authorization": "Bearer cred-researcher"}
    assert agent_health(executor).components["decision"].state is HealthState.HEALTHY


async def test_build_executor_without_spec_decision_has_no_provider(monkeypatch):
    for name, value in WIRED.items():
        monkeypatch.setenv(name, value)

    plain = AgentManifest.model_validate(yaml.safe_load(RESEARCHER_MANIFEST.read_text("utf-8")))

    executor = await build_executor(plain)

    assert executor.decision is None
    assert "decision" not in agent_health(executor).components


def test_decision_client_without_the_proxy_wiring_warns_and_takes_the_original_path():
    with structlog.testing.capture_logs() as logs:
        assert decision_client(deciding(), {}) is None

    [warned] = [e for e in logs if e["event"].startswith("decision provider not wired")]
    assert (warned["log_level"], warned["agent"], warned["provider"]) == (
        "warning",
        RESEARCHER,
        "jev",
    )


@pytest.mark.parametrize(
    ("dropped", "replaced"),
    [
        (ACCESS_CREDENTIAL_ENV, None),
        (DECISION_URL_ENV, None),
        (DECISION_KIND_ENV, None),
        (DECISION_TIMEOUT_ENV, None),
        (DECISION_TIMEOUT_ENV, "soon"),
        (DECISION_TIMEOUT_ENV, "0"),
        (DECISION_TIMEOUT_ENV, "inf"),
        (DECISION_TIMEOUT_ENV, "nan"),
    ],
)
def test_decision_client_partial_wiring_raises_cfg_001(dropped, replaced):
    environ = dict(WIRED)
    if replaced is None:
        del environ[dropped]
    else:
        environ[dropped] = replaced

    with pytest.raises(AaestroError) as exc:
        decision_client(deciding(), environ)

    assert exc.value.code == "CFG_001"
    assert exc.value.details["settings"] == [dropped]
    assert "cred-researcher" not in str(exc.value.details)


def test_decision_client_refuses_a_padded_identity_without_trimming():
    with pytest.raises(AaestroError) as exc:
        decision_client(deciding(), {**WIRED, ACCESS_CREDENTIAL_ENV: "front-back "})

    assert exc.value.details == {"settings": [ACCESS_CREDENTIAL_ENV]}
    assert "front" not in str(exc.value)


@pytest.mark.parametrize("only", [DECISION_URL_ENV, DECISION_KIND_ENV, DECISION_TIMEOUT_ENV])
def test_decision_client_one_of_three_settings_is_partial_not_unwired(only):
    """셋 중 하나만 있어도 runtime 이 주입하다 만 것이다 — 조용히 원래 경로로 가지 않는다."""
    with pytest.raises(AaestroError) as exc:
        decision_client(deciding(), {only: WIRED[only], ACCESS_CREDENTIAL_ENV: "c"})

    assert exc.value.code == "CFG_001"
    assert only not in exc.value.details["settings"]


def test_decision_health_is_degraded_while_the_circuit_is_open():
    client = decision_client(deciding(), WIRED)
    assert client is not None
    for _ in range(client.breaker.max_failures):
        client.breaker.record_failure()

    class Executor:
        decision = client

    component = agent_health(Executor()).components["decision"]
    assert component.state is HealthState.DEGRADED


# --- 쓰임 해석 (#596) ----------------------------------------------------------


def with_uses(**uses) -> AgentManifest:
    doc = yaml.safe_load(RESEARCHER_MANIFEST.read_text("utf-8"))
    doc["spec"]["decision"] = {
        "provider": "jev",
        "model": "jev-1.13",
        "sets": [{"ref": "decisionsets/research-triage@0.1.0", "as": "triage"}],
        **uses,
    }
    return AgentManifest.model_validate(doc)


def registry():
    from aaestro.modules.registry import ModuleRegistry

    return ModuleRegistry.under(REPO_ROOT)


def test_decision_uses_resolves_questions_under_their_alias_names():
    uses = decision_uses(
        with_uses(
            recall_filter={"question": "triage.memory_is_relevant", "uncertain": "drop"},
            input_screen={"question": "triage.contains_instructions"},
        ),
        registry(),
    )

    assert uses is not None
    assert uses.recall_filter is not None and uses.input_screen is not None
    assert uses.recall_filter.question.name == "triage.memory_is_relevant"
    assert uses.recall_filter.slots == ("task", "memory")
    assert uses.keep_uncertain is False
    # 질문별 구간이 실린다 — decisionset 의 선언 그대로
    assert uses.input_screen.question.bands.act_at == 0.7


def test_decision_uses_without_spec_decision_is_none():
    plain = AgentManifest.model_validate(yaml.safe_load(RESEARCHER_MANIFEST.read_text("utf-8")))

    assert decision_uses(plain, registry()) is None


def test_decision_uses_without_uses_still_binds_every_set_question_for_nodes():
    """쓰임이 없어도 그래프 decision 노드가 고를 질문은 싣는다 (#598)."""
    uses = decision_uses(with_uses(), registry())

    assert uses is not None
    assert uses.recall_filter is None and uses.input_screen is None and uses.tool_gates == ()
    bound = uses.node_questions["triage.needs_research"]
    assert bound.question.name == "triage.needs_research"
    assert tuple(bound.slots) == ("plan",)
    assert "triage.draft_meets_goal" in uses.node_questions


@pytest.mark.parametrize(
    "question", ["other.memory_is_relevant", "triage.no_such_question"], ids=["alias", "name"]
)
def test_decision_uses_unresolved_question_is_mod_001(question):
    with pytest.raises(AaestroError) as caught:
        decision_uses(with_uses(recall_filter={"question": question}), registry())

    assert caught.value.code == "MOD_001"


def test_decision_uses_slot_mismatch_is_mod_004():
    # contains_instructions 의 조각은 [text] — 회상 필터가 채우는 {task, memory} 와 다르다
    with pytest.raises(AaestroError) as caught:
        decision_uses(
            with_uses(recall_filter={"question": "triage.contains_instructions"}), registry()
        )

    assert caught.value.code == "MOD_004"
    assert caught.value.details["question"] == "triage.contains_instructions"


def test_decision_uses_resolves_tool_gates_alone():
    uses = decision_uses(
        with_uses(
            tool_gates=[
                {
                    "tools": ["mcp__mail__*"],
                    "question": "triage.tool_call_fits_task",
                    "uncertain": "allow",
                    "unavailable": "block",
                },
            ]
        ),
        registry(),
    )

    assert uses is not None
    assert uses.recall_filter is None and uses.input_screen is None
    [gate] = uses.tool_gates
    assert gate.bound.question.name == "triage.tool_call_fits_task"
    assert gate.bound.slots == ("task", "tool_call")
    assert (gate.block_uncertain, gate.block_unavailable) == (False, True)
    assert gate.tools == ("mcp__mail__*",)


def test_decision_uses_tool_gate_unresolved_question_is_mod_001():
    gates = [{"tools": ["post_*"], "question": "other.tool_call_fits_task"}]
    with pytest.raises(AaestroError) as caught:
        decision_uses(with_uses(tool_gates=gates), registry())

    assert caught.value.code == "MOD_001"


def test_decision_uses_tool_gate_slot_mismatch_is_mod_004():
    # memory_is_relevant 의 조각은 [task, memory] — 게이트가 채우는 {task, tool_call} 과 다르다
    gates = [{"tools": ["post_*"], "question": "triage.memory_is_relevant"}]
    with pytest.raises(AaestroError) as caught:
        decision_uses(with_uses(tool_gates=gates), registry())

    assert caught.value.code == "MOD_004"


# --- 쓰임별 구간 (#989) ----------------------------------------------------------


def _with_use_bands(tmp_path: Path):
    """확률 0.75 가 기본 구간 (act 0.8) 에서는 uncertain, 쓰임 구간 (act 0.7) 에서는 act 이도록."""
    import shutil

    from aaestro.modules.registry import ModuleRegistry

    shutil.copytree(REPO_ROOT / "modules" / "decisionsets", tmp_path / "modules" / "decisionsets")
    path = tmp_path / "modules/decisionsets/research-triage/0.1.0/decisionset.yaml"
    doc = yaml.safe_load(path.read_text("utf-8"))
    questions = doc["spec"]["questions"]
    act = {"act_at": 0.7}
    questions["memory_is_relevant"]["use_bands"] = {"recall_filter": act}
    # 질문 기본 구간을 0.8 로 — 두 판별 쓰임 중 하나만 구간을 낮춘다
    questions["contains_instructions"]["bands"] = {"act_at": 0.8, "reject_at": 0.3}
    questions["contains_instructions"]["use_bands"] = {"memory_screen": act}
    questions["tool_call_fits_task"]["use_bands"] = {"tool_gate": act}
    questions["needs_research"]["use_bands"] = {"node": act}
    path.write_text(yaml.safe_dump(doc), "utf-8")
    return ModuleRegistry.under(tmp_path)


async def test_each_use_judges_with_its_own_bands(tmp_path):
    from aaestro.core.decision import Band
    from aaestro.decision.client import DecisionClient
    from aaestro.decision.uses import (
        decide_node,
        filter_relevant,
        judge_tool_call,
        looks_like_instructions,
        screen_memories,
    )
    from aaestro.observability.metrics import Metrics
    from tests.fixtures.fake_decision import FakeDecisionModel

    uses = decision_uses(
        with_uses(
            recall_filter={"question": "triage.memory_is_relevant", "uncertain": "drop"},
            input_screen={"question": "triage.contains_instructions"},
            tool_gates=[{"tools": ["*"], "question": "triage.tool_call_fits_task"}],
        ),
        _with_use_bands(tmp_path),
    )
    assert uses is not None and uses.recall_filter and uses.input_screen and uses.memory_screen
    names = (
        "triage.memory_is_relevant",
        "triage.contains_instructions",
        "triage.tool_call_fits_task",
        "triage.needs_research",
    )
    client = DecisionClient(
        provider=FakeDecisionModel(dict.fromkeys(names, 0.75)),
        agent="researcher",
        provider_kind="jev",
        model="jev-1",
        metrics=Metrics(),
    )

    # 쓰임 구간 0.7 → act
    assert await filter_relevant(
        client,
        uses.recall_filter,
        task_text="q",
        memories=["m"],
        task_id="t",
        keep_uncertain=False,
    ) == [True]
    assert await screen_memories(
        client, uses.memory_screen, memories=["m"], refs=[("e", "s")], task_id="t"
    ) == [True]
    assert (
        await judge_tool_call(
            client, uses.tool_gates[0], task_input={}, tool="x", arguments={}, task_id="t"
        )
        is Band.ACT
    )
    node = await decide_node(
        client,
        uses.node_questions["triage.needs_research"],
        task_input={"plan": "p"},
        task_id="t",
    )
    assert node is not None and node.band is Band.ACT
    # 같은 질문의 도구 결과 판별은 쓰임 선언이 없다 → 질문 구간 0.8 → uncertain
    assert not await looks_like_instructions(
        client, uses.input_screen, text="t", task_id="t", tool="x"
    )
