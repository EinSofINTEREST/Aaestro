"""Deploying a graph into real containers through the control plane (#243).

단위 테스트는 Docker 대역 위에서 돈다. 여기서는 **실제 Docker** 로 base 이미지에
선언을 실어 컨테이너를 세우고, health 로 Ready 를 판정하고, control plane 을
재시작해 다시 붙고, 해체한다 — 첫 실 배포에서 "첫 health 실패 직후 Ready" 가
드러났듯, 이 경계는 대역으로는 건너지 못한다.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request

import pytest
import yaml

from tests.e2e.conftest import (
    AGENTS,
    GRAPH,
    REPO_ROOT,
    agent_container,
    api,
    deployed_containers,
    plane_healthy,
    plane_url,
    start_plane,
    stop,
    unnamed,
    until,
    write_config,
)
from tests.e2e.test_stack import docker, fetch, requires_docker
from tests.fixtures.keys import PLANNER, RESEARCHER, WRITER

pytestmark = [pytest.mark.e2e, requires_docker]


def test_deploy_reattach_and_teardown(plane):
    # --- 배포: 선언을 실은 base 이미지 컨테이너가 health 를 지나 Ready 가 된다
    status, record = api("POST", "/v1/deployments", {"graph": GRAPH})
    assert status == 201, record
    # 배포는 모든 레플리카가 Ready 가 된 뒤에 답한다 — 응답의 관측도 그 순간이다 (#487)
    assert record["status"] == "ready", record
    assert {a["state"] for a in record["agents"]} == {"ready"}, record
    assert sorted(a["name"] for a in record["agents"]) == sorted(AGENTS)
    assert all(a["image"] == "aaestro/agent-base:0.1.0" for a in record["agents"])

    containers = deployed_containers()
    assert sorted(containers) == sorted(
        agent_container(a, deployment=record["deployment_id"]) for a in AGENTS
    )
    # Ready 는 runtime 의 health 판정을 지난 뒤여야 한다 — 지금 바로 healthy 여야 맞다
    for agent in record["agents"]:
        health = fetch(f"http://127.0.0.1:{agent['control_port']}/v1/health")
        assert health["status"] in ("healthy", "degraded"), (agent["name"], health)

    # --- 배선: compose 가 손으로 적던 A2A env 를 runtime 이 그래프에서 만든다
    researcher = agent_container(RESEARCHER, deployment=record["deployment_id"])
    env = dict(
        line.split("=", 1)
        for line in docker(
            "inspect",
            researcher,
            "--format",
            "{{range .Config.Env}}{{println .}}{{end}}",
        ).splitlines()
        if "=" in line
    )
    assert env["AAESTRO_A2A_EDGES"] == f"{RESEARCHER}>{PLANNER}"
    planner_port = next(a["a2a_port"] for a in record["agents"] if a["name"] == PLANNER)
    planner = agent_container(PLANNER, deployment=record["deployment_id"])
    assert env["AAESTRO_A2A_PEERS"] == f"{PLANNER}={planner}:{planner_port}"
    assert env["ANTHROPIC_BASE_URL"] == "http://fake-provider:8000"
    assert "SEARCH_API_KEY" in env and "ANTHROPIC_API_KEY" in env
    mounts = docker(
        "inspect",
        researcher,
        "--format",
        "{{range .Mounts}}{{.Destination}}:{{.RW}} {{end}}",
    )
    assert "/app/declaration:false" in mounts
    # 선언한 promptset 의 버전 디렉토리만 걸린다 (#435)
    assert "/app/modules/promptsets/researcher/0.2.0:false" in mounts

    # --- UI (#245): 같은 프로세스가 화면을 서빙하고, 화면이 만드는 모양의 문서로 저작이 된다
    page = urllib.request.urlopen(f"{plane_url()}/ui/", timeout=10).read().decode()  # noqa: S310
    assert "<title>Aaestro</title>" in page
    draft = {
        "apiVersion": "aaestro/v1",
        "kind": "Graph",
        "metadata": {"name": "ui-e2e", "version": "0.1.0", "description": "made in the ui"},
        "spec": {
            "mode": "mission",
            "goal": "ui e2e",
            "state": {"schema": "aaestro.graphs.schemas:ResearchState"},
            "nodes": [
                {
                    "id": "planner",
                    "agent": f"agents/{PLANNER}@0.4.1",
                    # 템플릿의 필수 변수는 노드가 공급한다 — 없으면 검증이 거절한다 (#260)
                    "input_map": {"query": "state.query"},
                }
            ],
            "edges": [{"from": "START", "to": "planner"}, {"from": "planner", "to": "END"}],
            "connections": [],
        },
    }
    status, verdict = api("POST", "/v1/validate", {"graphs": [draft]})
    assert status == 200 and verdict["ok"], verdict
    # 키는 서버가 발급한다 (#1133) — 만들기 본문에는 metadata.name 이 없다
    status, saved = api("POST", "/v1/graphs", unnamed(draft))
    assert status == 201, saved
    key = saved["name"]
    try:
        status, listed = api("GET", "/v1/graphs")
        assert key in [g["name"] for g in listed["items"]]
    finally:
        status, _ = api("DELETE", f"/v1/graphs/{key}")  # 실패해도 저장소에 남기지 않는다
    assert status == 204

    # --- run 제출 (#244): 주소를 모르고도 배포에 run 을 내고, GET 으로 완주를 본다
    status, submitted = api(
        "POST", "/v1/runs", {"deployment_id": record["deployment_id"], "input": {"query": "e2e"}}
    )
    assert status == 202, submitted
    assert submitted["status"] == "running"

    def finished() -> dict | None:
        _, current = api("GET", f"/v1/runs/{submitted['run_id']}")
        return current if current["status"] != "running" else None

    done = until(finished, what="run to finish")
    assert done["status"] == "completed", done
    assert done["state"].get("report"), done
    status, refused = api("POST", "/v1/runs", {"deployment_id": "dep-nope", "input": {}})
    assert status == 404, refused

    # --- 수정 보호: 배포 중인 에이전트는 덮어쓰지 못한다 (#242 in_use ↔ #243)
    manifest = yaml.safe_load((REPO_ROOT / "agents" / PLANNER / "manifest.yaml").read_text())
    manifest["metadata"]["version"] = "99.0.0"
    status, body = api("PUT", f"/v1/agents/{PLANNER}", manifest)
    # #242 의 authoring 은 사용 중 선언을 검증 실패(VAL_002)로 거절한다
    assert status == 400 and "deployed" in body["error"]["message"], body

    # --- 재부착: control plane 을 죽였다 살려도 컨테이너와 기록이 이어진다
    stop(plane["process"])
    plane["process"] = start_plane(plane["config_dir"])
    until(plane_healthy, what="restarted control plane health")

    # 재부착한 레플리카는 첫 health 전까지 starting 이라 배포는 degraded 로 보인다 (#487) — 기다린다
    def reattached() -> dict | None:
        status, current = api("GET", f"/v1/deployments/{record['deployment_id']}")
        return current if status == 200 and current["status"] == "ready" else None

    again = until(reattached, what="reattached deployment ready")
    assert [a["container_id"] for a in again["agents"]] == [
        a["container_id"] for a in record["agents"]
    ]

    # --- 감시/재시작: 죽은 컨테이너를 launcher 가 다시 세우고 기록이 그것을 따라간다
    #     (02 Lifecycle 6 — #213/#215 가 launcher 에 넣은 경로가 이 배포에서 실제로 돈다)
    old_writer = next(a for a in again["agents"] if a["name"] == WRITER)
    writer_container = agent_container(WRITER, deployment=record["deployment_id"])
    docker("kill", writer_container)

    def replaced() -> dict | None:
        status, current = api("GET", f"/v1/deployments/{record['deployment_id']}")
        writer = next(a for a in current["agents"] if a["name"] == WRITER)
        if writer["container_id"] == old_writer["container_id"]:
            return None
        try:
            health = fetch(f"http://127.0.0.1:{writer['control_port']}/v1/health")
        except Exception:  # noqa: BLE001 — 새 컨테이너가 아직 뜨는 중
            return None
        return writer if health["status"] in ("healthy", "degraded") else None

    new_writer = until(replaced, what="writer restarted after being killed")
    assert new_writer["container_id"] != old_writer["container_id"]
    assert deployed_containers()[writer_container].startswith("Up")

    # --- 해체: 컨테이너가 남지 않고 기록은 남는다
    status, stopped = api("DELETE", f"/v1/deployments/{record['deployment_id']}")
    assert status == 200 and stopped["status"] == "stopped"
    until(lambda: not deployed_containers(), what="containers removed", timeout_s=60)
    status, listed = api("GET", "/v1/deployments")
    assert [d["status"] for d in listed["items"]] == ["stopped"]


def test_a_graph_made_in_the_ui_can_be_deployed_run_and_destroyed(plane):
    """#239 완료 조건 — 화면에서 만든 그래프가 컨테이너까지 가서 돌고, 흔적 없이 사라진다.

    다른 테스트는 저장소에 이미 있는 레퍼런스 그래프를 배포한다. 여기서는 **화면이
    만드는 문서**로 시작한다 — 그 문서가 배포되고 완주하는지가 메인 이슈가 묻는 것이다.
    편집기가 `input_map` 을 만들지 못하던 동안에는 이 흐름이 run 에서 `MOD_004` 로
    죽었다 (#260).
    """
    made = {
        "apiVersion": "aaestro/v1",
        "kind": "Graph",
        "metadata": {"name": "ui-made", "version": "0.1.0", "description": "made in the ui"},
        "spec": {
            "mode": "mission",
            "goal": "made in the ui",
            "state": {"schema": "aaestro.graphs.schemas:ResearchState"},
            "nodes": [
                {
                    "id": "planner",
                    "agent": f"agents/{PLANNER}@0.4.1",
                    # 편집기의 노드 행이 만드는 매핑 — 없으면 템플릿의 필수 변수가 빈다
                    "input_map": {"query": "state.query"},
                    "output_map": {"plan": "output.plan"},
                }
            ],
            "edges": [{"from": "START", "to": "planner"}, {"from": "planner", "to": "END"}],
        },
    }

    # --- 매핑이 없으면 저장 전에 걸린다 (run 까지 가지 않는다)
    bare = json.loads(json.dumps(made))
    del bare["spec"]["nodes"][0]["input_map"]
    status, verdict = api("POST", "/v1/validate", {"graphs": [bare]})
    assert status == 200 and not verdict["ok"], verdict
    assert [f["check"] for f in verdict["findings"]] == ["node_templates"], verdict

    status, verdict = api("POST", "/v1/validate", {"graphs": [made]})
    assert status == 200 and verdict["ok"], verdict

    deployment_id = None
    status, saved = api("POST", "/v1/graphs", unnamed(made))
    assert status == 201, saved
    key = saved["name"]
    try:
        # --- 만든 그래프를 그대로 배포한다
        status, deployment = api("POST", "/v1/deployments", {"graph": key})
        assert status == 201, deployment
        deployment_id = deployment["deployment_id"]
        assert deployment["status"] == "ready", deployment
        assert [a["state"] for a in deployment["agents"]] == ["ready"], deployment
        assert [a["name"] for a in deployment["agents"]] == [PLANNER]
        assert sorted(deployed_containers()) == [agent_container(PLANNER, deployment=deployment_id)]

        # --- 그 배포에 run 을 낸다
        status, submitted = api(
            "POST", "/v1/runs", {"deployment_id": deployment_id, "input": {"query": "why"}}
        )
        assert status == 202, submitted

        def finished() -> dict | None:
            _, current = api("GET", f"/v1/runs/{submitted['run_id']}")
            return current if current["status"] != "running" else None

        done = until(finished, what="the run made in the ui to finish")
        assert done["status"] == "completed", done
        assert done["state"].get("plan"), done
    finally:
        if deployment_id is not None:
            api("DELETE", f"/v1/deployments/{deployment_id}")
        api("DELETE", f"/v1/graphs/{key}")

    # --- 해체하면 컨테이너도 선언도 남지 않는다
    until(lambda: not deployed_containers(), what="containers removed", timeout_s=60)
    status, listed = api("GET", "/v1/graphs")
    assert key not in [g["name"] for g in listed["items"]]


@pytest.fixture
def token_plane(stack, tmp_path):
    """레지스트리 없는 토큰 모드 plane — 단일 신뢰 영역 opt-in 으로만 A2A 가 배선된다 (#415)."""
    config_dir = write_config(tmp_path, registry=False)
    process = start_plane(config_dir, env={"AAESTRO_ALLOW_A2A_TOKEN_MODE": "1"})
    try:
        until(plane_healthy, what="control plane health")
        yield process
    finally:
        stop(process)
        for name in deployed_containers():
            docker("rm", "-f", name, check=False)


def test_token_mode_deployment_injects_the_shared_key_and_opt_in(token_plane):
    """배포 경로의 토큰 모드 — 서명 키와 opt-in 이 연결이 있는 에이전트 env 에 든다 (#415)."""
    status, record = api("POST", "/v1/deployments", {"graph": GRAPH})
    assert status == 201, record

    researcher = agent_container(RESEARCHER, deployment=record["deployment_id"])
    env = dict(
        line.split("=", 1)
        for line in docker(
            "inspect",
            researcher,
            "--format",
            "{{range .Config.Env}}{{println .}}{{end}}",
        ).splitlines()
        if "=" in line
    )
    assert env["AAESTRO_A2A_EDGES"] == f"{RESEARCHER}>{PLANNER}"
    assert env["AAESTRO_A2A_SECRET"]
    assert env["AAESTRO_ALLOW_A2A_TOKEN_MODE"] == "1"
