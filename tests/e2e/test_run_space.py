"""Run space 는 run 기록이 판정한다 — 진행 중 rw, 끝난 뒤 ro (09 Access Enforcement 7 · 9, #496).

service 그래프를 배포 · 제출해 run 을 running 으로 붙잡아 둔다 (idle 최소 30초라 테스트 동안 끝나지
않는다). 그 run 의 노드 에이전트 컨테이너 **안에서** agentd 가 받은 env 로 `X-Aaestro-Run` 을 실어
Memory Service 를 부른다. 끝은 operator 의 drain 이다.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from typing import Any

import pytest

from tests.e2e.conftest import (
    agent_container,
    agent_containers,
    api,
    deployed_containers,
    plane_healthy,
    start_plane,
    stop,
    until,
    write_config,
)
from tests.e2e.test_auto_recall import prompts_seen
from tests.e2e.test_stack import docker, requires_docker
from tests.fixtures.keys import FEED_MONITOR, RESEARCHER

pytestmark = [pytest.mark.e2e, requires_docker]

RUN_ID = "e2e-run-space"
RECALL_RUN = "e2e-run-recall"
RECALL_OTHER_RUN = "e2e-run-recall-other"
OTHER_RUN = "e2e-run-space-unknown"
CONTENT = "run scratch note about glaciers"

# 상태 코드와 본문(JSON)을 한 줄로 출력한다. 헤더는 argv 로 받고 빈 값이면 싣지 않는다
CALL = """
import json, os, sys, urllib.error, urllib.parse, urllib.request
op, run_id = sys.argv[1:3]
query = sys.argv[4] if len(sys.argv) > 4 else "glaciers"
space = sys.argv[5] if len(sys.argv) > 5 else "scratch"
body = {"space": space} if op == "append" else {"query": query, "spaces": [space]}
if op == "append":
    body["entry"] = {"kind": "observation", "content": sys.argv[3]}
headers = {"Authorization": "Bearer " + os.environ["AAESTRO_MEMORY_TOKEN"],
           "content-type": "application/json"}
if run_id:
    headers["X-Aaestro-Run"] = urllib.parse.quote(run_id, safe="")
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
    op: str,
    run_id: str,
    content: str = CONTENT,
    query: str = "glaciers",
    space: str = "scratch",
) -> tuple[int, object]:
    out = docker(
        "exec",
        agent_container(RESEARCHER),  # feed-monitor 의 watcher 노드
        "python",
        "-c",
        CALL,
        op,
        run_id,
        content,
        query,
        space,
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
    status, record = api("POST", "/v1/deployments", {"graph": FEED_MONITOR})
    assert status == 201, record
    assert agent_containers(RESEARCHER, deployment=record["deployment_id"])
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
    status, record = api("POST", "/v1/deployments", {"graph": FEED_MONITOR})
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


def remember_prompt(note: str, space: str | None = None) -> str:
    where = "" if space is None else ', "space": "' + space + '"'
    return 'use tool remember with {"note": "' + note + '"' + where + "}"


def remember_refusals(run_id_part: str) -> list[str]:
    """researcher 컨테이너 로그에서 `remember` 가 `MEM_001` 로 모델에 돌아간 줄 (run id 로 좁힘)."""
    logs = docker("logs", agent_container(RESEARCHER), check=False)
    return [
        line
        for line in logs.splitlines()
        if "tool call failed, returned to model" in line
        and "remember" in line
        and "MEM_001" in line
        and run_id_part in line
    ]


def test_node_task_writes_its_run_space_through_the_skill_and_the_next_task_recalls_it(plane):
    """태스크 쓰기 경로 — skill (`ctx.memory`, TaskMemory) 이 자기 run 의 run space 에 쓴다 (#884).

    대역 모델이 watcher 프롬프트의 `use tool remember` 를 읽고 skill 을 부른다. 같은 run 의 다음
    iteration 이 그 메모를 auto-recall 로 받는다. skill 은 run 을 고를 수 없으므로 다른 run 에
    못 쓴다는 것은 run 이 없는 direct 태스크의 skill 호출이 `MEM_001` 로 거부되는 것으로 본다.
    """
    suffix = uuid.uuid4().hex[:8]  # 고정 id 는 postgres 의 옛 thread 를 이어 읽는다
    run_id, direct_note = f"e2e-skill-write-{suffix}", f"direct note {suffix}"
    # 회상 질의는 태스크 입력 JSON 이다 — 메모의 단어가 충분히 겹치게 여러 단어로 쓴다
    note = f"glacier retreat survey note {suffix} alpha beta gamma"
    feed = remember_prompt(note)
    status, record = api("POST", "/v1/deployments", {"graph": FEED_MONITOR})
    assert status == 201, record
    status, run = api(
        "POST",
        "/v1/runs",
        {"deployment_id": record["deployment_id"], "input": {"feeds": [feed]}, "run_id": run_id},
    )
    assert status == 202, run

    # --- 첫 iteration 의 skill 호출이 run space 에 메모를 남긴다 (색인은 비동기)
    def written() -> list | None:
        code, hits = call("search", run_id, query=note)
        assert code == 200, hits
        return [h for h in hits if h["entry"]["content"] == note] or None

    hits = until(written, what="the skill-written note in the run space", timeout_s=90)
    assert hits[0]["space"].startswith(f"run:{run_id}:"), hits[0]["space"]
    assert hits[0]["entry"]["source"]["run_id"] == run_id, hits[0]["entry"]["source"]

    # --- 다음 iteration (idle 지연 뒤) 의 프롬프트에 그 메모가 회상 블록으로 실린다
    def recalled() -> str | None:
        for p in prompts_seen():
            # 입력 값에도 메모가 있으므로 회상 블록 (`[memory:` 뒤) 안에서만 찾는다
            if feed in p and "[memory:" in p and note in p.split("[memory:", 1)[1]:
                return p
        return None

    until(recalled, what="the written note recalled by the next task", timeout_s=180)

    # --- run 이 없는 direct 태스크는 같은 skill 로 쓰지 못한다 (실패는 WARN 으로 남는다)
    status, result = api(
        "POST",
        f"/v1/agents/{RESEARCHER}/invoke",
        {"input": {"query": remember_prompt(direct_note)}, "config": {}},
    )
    assert status == 200, result
    # direct 태스크의 run id 는 `direct-` 로 시작한다 — 다른 태스크의 거부와 섞이지 않게 좁힌다
    assert remember_refusals("direct-"), "direct 태스크의 skill 쓰기가 MEM_001 로 거부되지 않았다"
    drain_and_wait(run_id)


def test_node_task_cannot_write_another_runs_space_through_the_skill(plane):
    """skill 의 `space` 로 다른 run 의 space id 를 지목해도 거부된다 (#884).

    별칭 자리에 `run:<B>:scratch` 를 넣으면 게이트의 `narrow` 가 선언된 별칭으로도, 선언 없이 id 로
    닿는 길 (`local|group|global` 만 받는다) 로도 풀지 못해 space 가 빠지고, 서비스가 미선언
    별칭으로 `MEM_001` 을 낸다. B 는 실제로 진행 중인 run 이다 — 없는 run 이라 거부된 것이 아니다.
    """
    suffix = uuid.uuid4().hex[:8]
    run_a, run_b = f"e2e-cross-a-{suffix}", f"e2e-cross-b-{suffix}"
    note = f"cross run note {suffix} alpha beta gamma"
    status, record = api("POST", "/v1/deployments", {"graph": FEED_MONITOR})
    assert status == 201, record

    def submit(run_id: str, feeds: list[str]) -> None:
        status, run = api(
            "POST",
            "/v1/runs",
            {"deployment_id": record["deployment_id"], "input": {"feeds": feeds}, "run_id": run_id},
        )
        assert status == 202 and run["status"] == "running", run

    submit(run_b, [])
    submit(run_a, [remember_prompt(note, space=f"run:{run_b}:scratch")])

    # 거부 줄은 A 의 태스크 것이다 (줄의 run_id) — B 는 도구를 부르지 않는다
    until(lambda: remember_refusals(run_a), what="the cross-run write refused", timeout_s=120)
    assert not remember_refusals(run_b)
    for run_id in (run_a, run_b):
        code, hits = call("search", run_id, query=note)
        assert code == 200, hits
        assert not any(h["entry"]["content"] == note for h in hits), (run_id, hits)
    drain_and_wait(run_a)
    drain_and_wait(run_b)


# --- fork 가 원본 run 의 run space 를 읽기 전용으로 잇는다 (#365) ----------------------

# compose 의 postgres — fork 는 durable checkpointer 에서만 열린다 (in-memory 는 501)
CHECKPOINT_URL = "postgresql://aaestro:aaestro@127.0.0.1:15433/aaestro"


@pytest.fixture
def durable_plane(stack, tmp_path) -> Iterator[dict[str, Any]]:
    config_dir = write_config(
        tmp_path,
        orchestrator={"checkpointer": "postgres", "checkpointer_url": CHECKPOINT_URL},
    )
    state = {"process": start_plane(config_dir), "config_dir": config_dir}
    try:
        until(plane_healthy, what="control plane health")
        yield state
    finally:
        stop(state["process"])
        for name in deployed_containers():
            docker("rm", "-f", name, check=False)


def drain_and_wait(run_id: str) -> None:
    status, drained = api("POST", f"/v1/runs/{run_id}/drain")
    assert status < 300, drained

    def ended() -> bool:
        _, current = api("GET", f"/v1/runs/{run_id}")
        return current["status"] not in ("running", "draining")  # draining 은 아직 끝나지 않았다

    until(ended, what=f"run {run_id} to end", timeout_s=60)


def test_a_fork_inheriting_run_memory_reads_the_source_space_read_only(durable_plane):
    # 같은 postgres 를 테스트마다 다시 쓴다 — 고정 id 는 옛 thread 를 이어 읽는다
    suffix = uuid.uuid4().hex[:8]
    source, inheriting, plain = f"e2e-src-{suffix}", f"e2e-fork-{suffix}", f"e2e-plain-{suffix}"
    content = f"source scratch note {suffix}"
    status, record = api("POST", "/v1/deployments", {"graph": FEED_MONITOR})
    assert status == 201, record
    status, run = api(
        "POST",
        "/v1/runs",
        {"deployment_id": record["deployment_id"], "input": {"feeds": []}, "run_id": source},
    )
    assert status == 202, run
    until(lambda: call("append", source, content)[0] == 200, what="plant", timeout_s=30)
    drain_and_wait(source)

    status, listed = api("GET", f"/v1/runs/{source}/checkpoints")
    assert status == 200 and listed, listed
    checkpoint = listed[-1]["checkpoint"]

    status, forked = api(
        "POST",
        f"/v1/runs/{source}/fork",
        {"checkpoint": checkpoint, "inherit_run_memory": True, "run_id": inheriting},
    )
    assert status == 202, forked
    assert forked["inherited_memory"] == {"origin.scratch": f"run:{source}:scratch"}

    # --- 상속 별칭으로 원본의 기억을 읽는다 (색인은 비동기)
    def found() -> list | None:
        code, hits = call("search", inheriting, query=content, space="origin.scratch")
        assert code == 200, hits
        return [h for h in hits if h["entry"]["content"] == content] or None

    hits = until(found, what="the source entry through origin.scratch", timeout_s=60)
    assert hits[0]["space"] == f"run:{source}:scratch", hits[0]["space"]

    # --- 쓰기는 거부 — 상속 space 는 읽기 전용이다
    code, body = call("append", inheriting, "fork write", space="origin.scratch")
    assert code == 401 and body["code"] == "MEM_001", (code, body)

    # --- 음성 대조: 상속을 청하지 않은 fork 는 원본을 보지 못한다
    status, other = api(
        "POST", f"/v1/runs/{source}/fork", {"checkpoint": checkpoint, "run_id": plain}
    )
    assert status == 202 and other["inherited_memory"] == {}, other
    code, body = call("search", plain, query=content, space="origin.scratch")
    assert code == 401 and body["code"] == "MEM_001", (code, body)

    drain_and_wait(inheriting)
    drain_and_wait(plain)
