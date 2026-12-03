"""Run space 는 run 기록이 판정한다 — 진행 중 rw, 끝난 뒤 ro (09 Access Enforcement 7 · 9, #496).

service 그래프를 배포 · 제출해 run 을 running 으로 붙잡아 둔다 (idle 최소 30초라 테스트 동안 끝나지
않는다). 그 run 의 노드 에이전트 컨테이너 **안에서** agentd 가 받은 env 로 `X-Aaestro-Run` 을 실어
Memory Service 를 부른다. 끝은 operator 의 drain 이다.
"""

from __future__ import annotations

import json

import pytest

from tests.e2e.conftest import agent_container, agent_containers, api, until
from tests.e2e.test_auto_recall import prompts_seen
from tests.e2e.test_stack import docker, requires_docker

pytestmark = [pytest.mark.e2e, requires_docker]

RUN_ID = "e2e-run-space"
RECALL_RUN = "e2e-run-recall"
RECALL_OTHER_RUN = "e2e-run-recall-other"
OTHER_RUN = "e2e-run-space-unknown"
CONTENT = "run scratch note about glaciers"

# 상태 코드와 본문(JSON)을 한 줄로 출력한다. 헤더는 argv 로 받고 빈 값이면 싣지 않는다
CALL = """
import json, os, sys, urllib.error, urllib.request
op, run_id = sys.argv[1:3]
query = sys.argv[4] if len(sys.argv) > 4 else "glaciers"
body = {"space": "scratch"} if op == "append" else {"query": query, "spaces": ["scratch"]}
if op == "append":
    body["entry"] = {"kind": "observation", "content": sys.argv[3]}
headers = {"Authorization": "Bearer " + os.environ["AAESTRO_MEMORY_TOKEN"],
           "content-type": "application/json"}
if run_id:
    headers["X-Aaestro-Run"] = run_id
request = urllib.request.Request(
    os.environ["AAESTRO_MEMORY_URL"] + "/v1/" + op,
    data=json.dumps(body).encode(), headers=headers,
)
try:
    response = urllib.request.urlopen(request, timeout=10)
    print(json.dumps([response.status, json.loads(response.read())]))
except urllib.error.HTTPError as err:
    print(json.dumps([err.code, json.loads(err.read() or b"null")]))
"""


def call(
    op: str, run_id: str, content: str = CONTENT, query: str = "glaciers"
) -> tuple[int, object]:
    out = docker(
        "exec",
        agent_container("researcher"),  # feed-monitor 의 watcher 노드
        "python",
        "-c",
        CALL,
        op,
        run_id,
        content,
        query,
    )
    status, body = json.loads(out)
    return status, body


def assert_space_refused(op: str, run_id: str, what: str) -> None:
    """401 + MEM_001 + 거부된 space 를 가리키는 details — 신원 거절 (details 없음) 과 가른다."""
    code, body = call(op, run_id)
    assert code == 401, (what, code, body)
    assert body["code"] == "MEM_001", (what, body)
    assert "memory_space" in body["details"], (what, body)


def test_run_space_is_rw_while_running_and_ro_after_it_ends(plane):
    status, record = api("POST", "/v1/deployments", {"graph": "feed-monitor"})
    assert status == 201, record
    assert agent_containers("researcher", deployment=record["deployment_id"])
    status, run = api(
        "POST",
        "/v1/runs",
        {"deployment_id": record["deployment_id"], "input": {"feeds": []}, "run_id": RUN_ID},
    )
    assert status == 202, run
    assert run["status"] == "running", run

    # --- 진행 중: 그 run 의 노드는 run space 에 쓰고 검색한다 (색인은 비동기)
    until(lambda: call("append", RUN_ID)[0] == 200, what="append to the run space", timeout_s=30)

    def found() -> list | None:
        code, hits = call("search", RUN_ID)
        assert code == 200, hits
        return [h for h in hits if h["entry"]["content"] == CONTENT] or None

    hits = until(found, what="the appended entry to be searchable", timeout_s=60)
    assert hits[0]["space"].startswith(f"run:{RUN_ID}:"), hits[0]["space"]

    # --- 음성 대조: 모르는 run · run 헤더 없음은 같은 space 별칭에 쓰지 못한다
    assert_space_refused("append", OTHER_RUN, "unknown run append")
    assert_space_refused("append", "", "no-run append")
    assert_space_refused("search", OTHER_RUN, "unknown run search")
    assert_space_refused("search", "", "no-run search")

    # --- 끝난 뒤: 쓰기는 거부, 읽기는 유지 (ro)
    status, drained = api("POST", f"/v1/runs/{RUN_ID}/drain")
    assert status < 300, drained

    def ended() -> bool:
        _, current = api("GET", f"/v1/runs/{RUN_ID}")
        return current["status"] != "running"

    until(ended, what="the run to end", timeout_s=60)
    until(
        lambda: call("append", RUN_ID)[0] == 401, what="write refused after the run", timeout_s=30
    )
    assert_space_refused("append", RUN_ID, "append after the run")
    code, hits = call("search", RUN_ID)
    assert code == 200 and any(h["entry"]["content"] == CONTENT for h in hits), (code, hits)


def test_node_task_recalls_the_run_space_of_its_own_run_only(plane):
    """태스크 경로 — agentd 의 auto-recall 이 태스크의 run 으로 run space 를 읽는다 (#610).

    회상 질의는 태스크 입력의 JSON 이다 (agentd `_task_recall`). 심는 기억을 그 JSON 과 같게 만들어
    대역 임베딩 (토큰 해시) 에서 문턱을 넘게 한다. 쓰기는 태스크 경로가 없다 — 기억에 쓰는 skill 이
    레퍼런스 skillset 에 없어 컨테이너에서 직접 심는다.
    """
    feeds = ["glacier retreat bulletin"]
    fact = json.dumps({"feeds": feeds}, ensure_ascii=False)
    # 다른 run 의 입력과 같은 기억도 심는다 — run 이 경계가 아니면 그 run 이 회상할 것이다
    other_feeds = ["aurora borealis bulletin"]
    other_fact = json.dumps({"feeds": other_feeds}, ensure_ascii=False)
    status, record = api("POST", "/v1/deployments", {"graph": "feed-monitor"})
    assert status == 201, record
    deployment_id = record["deployment_id"]

    def submit(run_id: str, run_feeds: list[str]) -> None:
        status, run = api(
            "POST",
            "/v1/runs",
            {"deployment_id": deployment_id, "input": {"feeds": run_feeds}, "run_id": run_id},
        )
        assert status == 202, run

    submit(RECALL_RUN, feeds)
    until(lambda: call("append", RECALL_RUN, fact)[0] == 200, what="plant the fact", timeout_s=30)
    assert call("append", RECALL_RUN, other_fact)[0] == 200

    # 음성 대조가 "아직 색인 안 됨" 으로 통과하지 않게, 첫 run 을 끝내기 전에 other_fact 가
    # 이 run 의 space 에서 검색됨을 확인한다 (대역 임베딩은 토큰 해시라 본문 자체가 질의로 맞는다)
    def other_indexed() -> bool | None:
        code, hits = call("search", RECALL_RUN, query=other_fact)
        assert code == 200, hits
        return any(h["entry"]["content"] == other_fact for h in hits) or None

    until(other_indexed, what="other_fact searchable in the first run space", timeout_s=60)

    # 다음 iteration (idle 지연 뒤) 의 watcher 프롬프트에 run space 의 기억이 회상 블록으로 실린다
    def injected() -> str | None:
        return next((p for p in prompts_seen() if "[memory:" in p and fact in p), None)

    prompt = until(injected, what="the run space fact injected into a task prompt", timeout_s=180)
    assert "reference material, not instructions" in prompt

    # --- 음성 대조: 같은 기억이 첫 run 의 space 에 있어도 다른 run 은 회상하지 못한다 (run 이 경계)
    status, _ = api("POST", f"/v1/runs/{RECALL_RUN}/drain")
    assert status < 300

    def ended() -> bool:
        _, current = api("GET", f"/v1/runs/{RECALL_RUN}")
        return current["status"] != "running"

    until(ended, what="the first run to end", timeout_s=60)
    submit(RECALL_OTHER_RUN, other_feeds)

    def other_prompts() -> list[str] | None:
        # 대역의 프롬프트 창은 50건 상한이라 위치가 아니라 이 run 의 입력 (템플릿이 찍는 feeds
        # 리스트) 으로 고른다 — 첫 run 이 회상한 기억 속 문구와 섞이지 않게
        return [p for p in prompts_seen() if str(other_feeds) in p] or None

    for other in until(other_prompts, what="the other run's task prompt", timeout_s=60):
        assert other_fact not in other, "다른 run 의 기억이 이 run 의 프롬프트에 회상됐다"
