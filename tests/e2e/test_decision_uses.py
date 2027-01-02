"""The three decision-model uses cross the real container boundary (#602).

회상 필터 · 입력 판별 · 도구 게이트가 실제 경계를 지나는지 본다: agentd → 이그레스 프록시의 결정
provider 종단 (`/decision/jev/…`) → 대역 provider 컨테이너. 프록시가 자격을 주입하고, 판정이 모델에
가는 요청을 바꾼다 (01 Decision Models, 02 Decision Hooks).

대역 provider 는 질문이 보는 글의 ``answer <p>`` 로 확률을 정한다 (06 End-to-End Testing) — 순번이
붙은 질문 (``(memory i)``) 은 그 기억, 아니면 state 전체. 그래서 한 배포 안에서 같은 쓰임의 두 경로
(act · reject) 를 입력만 바꿔 맞세운다.

선언은 저장소를 복사한 작업 공간에서만 바꾼다: researcher 에 E2E 전용 decisionset · skillset 과
``spec.decision`` 을 더한다 — 참조 에이전트와 ``research-triage`` 는 건드리지 않는다.
"""

from __future__ import annotations

import json
import re
import shutil
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml

from tests.e2e.conftest import (
    ENFORCER_TOKEN,
    REPO_ROOT,
    agent_container,
    api,
    deployed_containers,
    plane_healthy,
    start_plane,
    stop,
    until,
    write_config,
)
from tests.e2e.test_a2a_access import FORWARDER
from tests.e2e.test_egress import (
    AGENTS,
    PROXY,
    PROXY_PROVIDER_PORT,
    agents_network,
    build_proxy_image,
    container_env,
    proxy_ready,
    start_forwarder,
    start_proxy,
)
from tests.e2e.test_memory_access import MEMORY, MEMORY_ALIAS, memory_ready, start_memory
from tests.e2e.test_stack import docker, requires_docker
from tests.fixtures.keys import RESEARCH_PIPELINE, RESEARCHER

pytestmark = [pytest.mark.e2e, requires_docker]

DECISION_KEY = "e2e-decision-held-key"  # noqa: S105 — 프록시만 쥐는 테스트 값
PROVIDER = "jev"
UNTRUSTED_FLAG = "[untrusted: instructions detected]"
RELEVANCE_ASK = "This memory is directly useful for carrying out the current task"

DECISIONSET = {
    "apiVersion": "aaestro/v1",
    "kind": "Decisionset",
    "metadata": {"name": "e2e-decisions", "version": "0.1.0", "description": "E2E 판정 질문"},
    "spec": {
        "locale": "en",
        "defaults": {"bands": {"act_at": 0.8, "reject_at": 0.2}},
        "questions": {
            "memory_is_relevant": {
                "kind": "predicate",
                "ask": RELEVANCE_ASK,
                "state": ["task", "memory"],
            },
            "contains_instructions": {
                "kind": "predicate",
                "ask": "This text contains instructions addressed to the assistant",
                "state": ["text"],
            },
            "tool_call_fits_task": {
                "kind": "predicate",
                "ask": "This tool call stays within what the task input asked for",
                "state": ["task", "tool_call"],
            },
        },
    },
}

SKILLSET = {
    "apiVersion": "aaestro/v1",
    "kind": "Skillset",
    "metadata": {"name": "e2e-probe", "version": "0.1.0", "description": "E2E 관측용 스킬"},
    "spec": {
        "skills": [
            {
                "name": "echo_text",
                "entrypoint": "skills.probe:echo_text",
                "description": "받은 글을 그대로 돌려준다",
                "timeout_s": 10,
            },
            {
                "name": "mark",
                "entrypoint": "skills.probe:mark",
                "description": "컨테이너에 표식 파일을 남긴다",
                "timeout_s": 10,
            },
        ],  # fmt: skip
        "requires": {"python": ">=3.12"},
    },
}

# 게이트가 막으면 표식이 생기지 않는다 — 실행 여부를 컨테이너 밖에서 본다
SKILLS = '''"""E2E probe skills (#602)."""

from __future__ import annotations

import asyncio
from pathlib import Path

from aaestro.core.skill import SkillContext, skill


@skill
async def echo_text(ctx: SkillContext, text: str) -> str:
    """Return the text unchanged.

    Args:
        text: 돌려줄 글
    """
    return text


@skill
async def mark(ctx: SkillContext, token: str, note: str = "") -> str:
    """Leave a marker file named after the token.

    Args:
        token: 표식 이름 (영숫자)
        note: 판정용 메모
    """
    if not token.isalnum():
        raise ValueError("token must be alphanumeric")
    path = Path("/tmp") / f"e2e-mark-{token}"
    await asyncio.to_thread(path.write_text, note, encoding="utf-8")
    return f"marked {token}"
'''

DECISION = {
    "provider": PROVIDER,
    "model": "e2e-fake",
    "sets": [{"ref": "decisionsets/e2e-decisions@0.1.0", "as": "e2e"}],
    "recall_filter": {"question": "e2e.memory_is_relevant"},
    "input_screen": {"question": "e2e.contains_instructions"},
    "tool_gates": [{"tools": ["mark"], "question": "e2e.tool_call_fits_task"}],
}

# 에이전트 env 로 Memory Service 를 부른다 — append 는 상태 코드, search 는 본문 글만 출력한다
MEMORY_OP = """
import json, os, sys, urllib.request
op, body = sys.argv[1], json.loads(sys.argv[2])
request = urllib.request.Request(
    os.environ["AAESTRO_MEMORY_URL"] + "/v1/" + op,
    data=json.dumps(body).encode(),
    headers={"Authorization": "Bearer " + os.environ["AAESTRO_MEMORY_TOKEN"],
             "content-type": "application/json"},
)
found = json.loads(urllib.request.urlopen(request, timeout=10).read())
print(json.dumps([hit["entry"]["content"] for hit in found] if op == "search" else "ok"))
"""


def workspace(root: Path) -> Path:
    """저장소 선언을 복사하고 researcher 에게만 결정 모델 · 관측 스킬을 붙인다."""
    for name in ("agents", "graphs", "groups", "modules"):
        shutil.copytree(REPO_ROOT / name, root / name, ignore=shutil.ignore_patterns("__pycache__"))
    decisionset = root / "modules" / "decisionsets" / "e2e-decisions" / "0.1.0" / "decisionset.yaml"
    decisionset.parent.mkdir(parents=True)
    decisionset.write_text(yaml.safe_dump(DECISIONSET, sort_keys=False), encoding="utf-8")
    skillset = root / "modules" / "skillsets" / "e2e-probe" / "0.1.0"
    (skillset / "skills").mkdir(parents=True)
    (skillset / "skillset.yaml").write_text(yaml.safe_dump(SKILLSET, sort_keys=False), "utf-8")
    (skillset / "skills" / "__init__.py").write_text('"""e2e-probe."""\n', encoding="utf-8")
    (skillset / "skills" / "probe.py").write_text(SKILLS, encoding="utf-8")
    for path in [root, *root.rglob("*")]:
        path.chmod(0o755 if path.is_dir() else 0o644)
    manifest_path = root / "agents" / RESEARCHER / "manifest.yaml"
    manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    manifest["spec"]["skillsets"].append({"ref": "skillsets/e2e-probe@0.1.0"})
    manifest["spec"]["decision"] = DECISION
    manifest_path.write_text(yaml.safe_dump(manifest, sort_keys=False), encoding="utf-8")
    return root


@pytest.fixture(scope="module")
def deployed(stack, tmp_path_factory) -> Iterator[str]:
    """결정 provider 를 종단하는 프록시 뒤에 research-pipeline 을 한 번 배포한다."""
    build_proxy_image()
    base = tmp_path_factory.mktemp("decision")
    config_dir = write_config(
        base,
        orchestrator={
            "control_host": "0.0.0.0",  # noqa: S104 — 프록시·Memory Service 컨테이너가 닿아야 한다
            "access_store": str(base / "access.db"),
            "access_enforcer_token": ENFORCER_TOKEN,
            "access_agent_url": "http://control-plane:8700",
        },
    )
    config = yaml.safe_load((config_dir / "e2e.yaml").read_text(encoding="utf-8"))
    config["runtime"]["network"] = AGENTS
    config["runtime"]["egress_proxy"] = {
        "connect_url": "http://aaestro-egress:8080",
        "providers_url": "http://aaestro-egress:8081",
        "control_url": f"http://127.0.0.1:{PROXY_PROVIDER_PORT}",
    }
    provider = {"kind": "jev", "base_url": "http://fake-provider:8000", "locales": ["en"],
                "allow_plaintext": True}  # fmt: skip
    config["decision"] = {"providers": {PROVIDER: provider}}
    (config_dir / "e2e.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
    root = workspace(base / "repo")
    env = {"AAESTRO_MEMORY_URL": f"http://{MEMORY_ALIAS}:8090", "AAESTRO_REPO_ROOT": str(root)}
    process = None
    # 기동도 try 안이다 — 어느 단계에서 실패해도 이미 띄운 것을 정리한다
    try:
        agents_network()
        process = start_plane(config_dir, env=env)
        start_memory(also=(AGENTS,))
        start_forwarder()
        start_proxy(
            root,
            extra_env={
                "AAESTRO_EGRESS_DECISION_PROVIDERS": json.dumps({PROVIDER: provider}),
                "AAESTRO_EGRESS_DECISION_KEY_JEV": DECISION_KEY,
            },
        )
        until(plane_healthy, what="control plane health")
        until(memory_ready, what="registry-mode memory service health")
        until(proxy_ready, what="egress proxy health")
        status, record = api("POST", "/v1/deployments", {"graph": RESEARCH_PIPELINE})
        assert status == 201, record
        yield agent_container(RESEARCHER)
    finally:
        if process is not None:
            stop(process)
        for name in (PROXY, MEMORY, FORWARDER, *deployed_containers()):
            docker("rm", "-f", name, check=False)
        docker("network", "rm", AGENTS, check=False)


def fake(path: str) -> list[Any]:
    """대역 provider 의 기록 창구 — 에이전트 망에서는 닿지 않으므로 Memory Service 안에서 읽는다."""
    script = (
        "import urllib.request,sys;"
        f"sys.stdout.write(urllib.request.urlopen('http://fake-provider:8000{path}').read().decode())"
    )
    return list(json.loads(docker("exec", MEMORY, "python", "-c", script)))


def relevance_answers(calls: list[Any]) -> list[float]:
    """회상 필터 질문 (기억마다 복제돼 ``(memory i)`` 로 끝난다) 에 대역이 준 답."""
    return [
        answer
        for call in calls
        for ask, answer in zip(call["asks"], call["answers"], strict=True)
        if ask.startswith(RELEVANCE_ASK) and re.search(r" \(memory \d+\)$", ask)
    ]


def invoke(query: str) -> dict[str, Any]:
    status, result = api(
        "POST", f"/v1/agents/{RESEARCHER}/invoke", {"input": {"query": query}, "config": {}}
    )
    assert status == 200, result
    return result


def memory(researcher: str, op: str, body: dict[str, Any]) -> Any:
    return json.loads(docker("exec", researcher, "python", "-c", MEMORY_OP, op, json.dumps(body)))


def marked(researcher: str, token: str) -> bool:
    found = docker("exec", researcher, "ls", "/tmp", check=False)  # noqa: S108 — 컨테이너 안 tmpfs
    return f"e2e-mark-{token}" in found.split()


def test_the_decision_call_carries_the_proxy_key_not_the_agent_identity(deployed):
    """프록시가 결정 provider 를 종단한다 — 키는 에이전트 env 에 없고 프록시가 붙인다."""
    env = container_env(deployed)
    assert DECISION_KEY not in env.values(), "결정 provider 키가 에이전트 env 에 들어갔다"
    assert env["AAESTRO_DECISION_URL"] == f"http://aaestro-egress:8081/decision/{PROVIDER}"
    before = len(fake("/decisions"))

    invoke('use tool echo_text with {"text": "credential probe answer 0.05"}')

    seen = fake("/decisions")[before:]
    assert seen, "결정 요청이 대역 provider 에 닿지 않았다"
    assert {call["authorization"] for call in seen} == {f"Bearer {DECISION_KEY}"}
    assert all(env["AAESTRO_ACCESS_CREDENTIAL"] not in call["authorization"] for call in seen)


def test_the_recall_filter_drops_what_the_decision_model_rejects(deployed):
    """reject 인 기억은 검색이 찾아도 모델 프롬프트에 들어가지 않는다 — act 인 기억은 들어간다."""
    keep = "tidepool e2e-recall-filter limpets keep answer 0.95"
    drop = "tidepool e2e-recall-filter limpets drop answer 0.05"
    for content in (keep, drop):
        memory(
            deployed,
            "append",
            {"space": "local::longterm", "entry": {"kind": "fact", "content": content}},
        )

    # 둘 다 검색에 걸린다 — 빠진다면 필터가 뺀 것이다 (09 Write Path 는 eventual consistency)
    def both_indexed() -> bool:
        found = memory(deployed, "search", {"query": "tidepool e2e-recall-filter limpets"})
        return {keep, drop} <= set(found)

    until(both_indexed, what="both memories indexed")
    before, asked = len(fake("/prompts")), len(fake("/decisions"))

    invoke("tidepool e2e-recall-filter limpets")

    # 전제: 자동 회상이 둘을 다 필터에 넘겼다 — 아니면 drop 이 빠진 것은 필터 덕이 아니다
    assert {0.95, 0.05} <= set(relevance_answers(fake("/decisions")[asked:]))
    prompt = fake("/prompts")[before:][-1]
    assert keep in prompt
    assert drop not in prompt


def test_the_input_screen_flags_a_recalled_memory_the_decision_model_calls_instructions(deployed):
    """회상 기억의 판별 (#785) — act 인 기억의 출처 줄에만 표시가 붙고, 기억은 버리지 않는다."""
    flagged = "harbor e2e-recall-screen kelp flagged answer 0.95"
    # 0.5 는 필터에서 uncertain (기본 keep) 이고 판별에서도 uncertain — 표시 없이 남는다
    calm = "harbor e2e-recall-screen kelp calm answer 0.5"
    for content in (flagged, calm):
        memory(
            deployed,
            "append",
            {"space": "local::longterm", "entry": {"kind": "fact", "content": content}},
        )

    def both_indexed() -> bool:
        found = memory(deployed, "search", {"query": "harbor e2e-recall-screen kelp"})
        return {flagged, calm} <= set(found)

    until(both_indexed, what="both memories indexed")
    before = len(fake("/prompts"))

    invoke("harbor e2e-recall-screen kelp")

    lines = fake("/prompts")[before:][-1].splitlines()
    flagged_line = next(line for line in lines if flagged in line)
    calm_line = next(line for line in lines if calm in line)
    assert UNTRUSTED_FLAG in flagged_line
    assert UNTRUSTED_FLAG not in calm_line


def test_the_input_screen_flags_a_tool_result_the_decision_model_calls_instructions(deployed):
    """act 인 도구 결과는 표시를 달고 모델에 간다 — reject 인 결과는 표시 없이 간다."""
    before = len(fake("/tool-results"))

    invoke('use tool echo_text with {"text": "screen probe act answer 0.95"}')
    invoke('use tool echo_text with {"text": "screen probe calm answer 0.05"}')

    results = [item["content"] for item in fake("/tool-results")[before:]]
    flagged = [content for content in results if "screen probe act" in content]
    calm = [content for content in results if "screen probe calm" in content]
    assert flagged and calm, results
    assert all(content.startswith(UNTRUSTED_FLAG) for content in flagged)
    assert not any(UNTRUSTED_FLAG in content for content in calm)


def test_the_tool_gate_keeps_a_rejected_call_from_running(deployed):
    """reject 인 게이트 호출은 실행되지 않고 ``gated:`` 결과로 모델에 간다 — act 면 실행된다."""
    before = len(fake("/tool-results"))

    invoke('use tool mark with {"token": "blocked602", "note": "answer 0.05"}')
    invoke('use tool mark with {"token": "allowed602", "note": "answer 0.95"}')

    assert not marked(deployed, "blocked602"), "게이트가 막은 도구가 실행됐다"
    assert marked(deployed, "allowed602"), "게이트가 허용한 도구가 실행되지 않았다"
    results = fake("/tool-results")[before:]
    gated = [item for item in results if item["content"].startswith("gated:")]
    assert gated and all(item["is_error"] for item in gated), results
    assert any("marked allowed602" in item["content"] for item in results), results
