"""Steering a running task from the operator UI (#939).

두 갈래다. 실제 스택에서는 브라우저가 실행 중 태스크를 골라 지시를 보내고, 화면의 개입 기록이
`applied (turn N)` 이 될 때까지 따라간다 — 보내기나 레코드 조회 배선이 끊기면 여기서 빨개진다.
개입할 수 없는 태스크 (`steerable=false`) 와 개입을 모르는 실행기 (501) 의 비활성 · 사유 표시는
가짜 control plane (`page.route`) 으로 본다 — 실제 스택에서 그 상태를 결정적으로 만들 수 없다.

`AAESTRO_E2E_SCREENSHOTS` 에 디렉토리를 주면 화면을 PNG 로 남긴다 (검수 증거, 없으면 건너뛴다).
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from aaestro.ui import UI_ROOT
from tests.e2e.conftest import agent_container, api, unnamed
from tests.e2e.test_stack import docker, requires_docker
from tests.e2e.test_ui_agent_page import static
from tests.e2e.test_ui_browser import UI_TIMEOUT_MS, browser, page, tab  # noqa: F401
from tests.fixtures.keys import PLANNER

pytestmark = [pytest.mark.e2e, requires_docker]

GRAPH_NAME = "ui-steer"
ORIGIN = "http://ui.test"
# fake provider 가 모델 호출마다 이만큼 늦게 답한다 — 화면이 태스크를 보고 지시를 보낼 시간
HOLD = "hold 20s"
INSTRUCTION = "focus on the cheapest option"


def shot(page, name: str) -> None:  # noqa: F811
    folder = os.environ.get("AAESTRO_E2E_SCREENSHOTS")
    if folder:
        Path(folder).mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(Path(folder) / f"{name}.png"), full_page=True)


def prompts_seen() -> list[str]:
    """fake provider 가 받은 프롬프트 — 에이전트 네트워크 안에서만 닿는다."""
    raw = docker(
        "exec",
        agent_container(PLANNER),
        "python",
        "-c",
        "import urllib.request,sys;"
        "sys.stdout.write(urllib.request.urlopen('http://fake-provider:8000/prompts').read().decode())",
    )
    return list(json.loads(raw))


def planner_graph() -> dict:
    return {
        "apiVersion": "aaestro/v1",
        "kind": "Graph",
        "metadata": {"name": GRAPH_NAME, "version": "0.1.0", "description": "steer e2e"},
        "spec": {
            "mode": "mission",
            "goal": "a planner task long enough to steer",
            "state": {"schema": "aaestro.graphs.schemas:ResearchState"},
            "nodes": [
                {
                    "id": "planner",
                    "agent": f"agents/{PLANNER}@0.4.1",
                    "input_map": {"query": "state.query"},
                    "output_map": {"plan": "output.plan"},
                }
            ],
            "edges": [{"from": "START", "to": "planner"}, {"from": "planner", "to": "END"}],
        },
    }


def test_a_steer_sent_from_the_ui_is_shown_applied_with_its_turn(page):  # noqa: F811
    """#939 완료 조건 1 — 실행 중 태스크에 화면에서 지시를 넣고 applied 와 반영 회차를 본다."""
    status, saved = api("POST", "/v1/graphs", unnamed(planner_graph()))
    assert status == 201, saved
    graph = saved["name"]  # 키는 서버가 발급한다 (#1133)
    deployment_id = None
    try:
        status, deployed = api("POST", "/v1/deployments", {"graph": graph})
        assert status in (200, 201), deployed
        deployment_id = deployed["deployment_id"]

        page.click("#auth button[type=submit]")  # 다시 연결해 API 로 만든 배포를 목록에 읽는다
        tab(page, "runs")
        page.wait_for_function(
            "(id) => [...document.querySelectorAll('#run-deployment option')]"
            ".some((o) => o.value === id)",
            arg=deployment_id,
        )
        page.select_option("#run-deployment", deployment_id)
        page.fill("#run-input", json.dumps({"query": f"plan slowly, {HOLD}"}))
        page.click("#run-form button[type=submit]")

        page.wait_for_selector("#tasks tbody tr:has-text('planner')")
        page.wait_for_selector("#steer-task option:has-text('planner')", state="attached")
        assert page.is_disabled("#steer-text")  # 운영자가 고르기 전에는 막혀 있다
        page.select_option("#steer-task", index=1)
        assert page.is_enabled("#steer-text")
        assert page.locator("#steer-reason").inner_text() == ""
        page.fill("#steer-text", INSTRUCTION)
        shot(page, "a-running-task-and-steer-input")
        page.click("#steer-form button[type=submit]")

        record = page.locator("#steers tbody tr").first
        record.locator("td.status-completed").wait_for(timeout=UI_TIMEOUT_MS * 4)
        state = record.locator("td").nth(3).inner_text()
        assert state.startswith("applied (turn "), state
        assert state.removeprefix("applied (turn ").rstrip(")").isdigit(), state
        shot(page, "b-steer-applied")
        # 화면이 보낸 글이 그대로 다음 모델 요청에 들어갔다 — 다른 글을 보내도 applied 는 뜬다
        assert any(f"[operator steer]\n{INSTRUCTION}" in p for p in prompts_seen())

        page.wait_for_selector("#runs tbody tr td.status-completed", timeout=UI_TIMEOUT_MS * 4)
    finally:
        if deployment_id:
            api("DELETE", f"/v1/deployments/{deployment_id}")
        api("DELETE", f"/v1/graphs/{graph}")


# --- 비활성 · 사유 — 가짜 control plane ------------------------------------------------


def progress(ref: str, **overrides) -> dict:
    task = {
        "agent": "planner",
        "deployment_id": "dep-1",
        "replica": 0,
        "ref": ref,
        "task_id": f"task-{ref}",
        "source": "graph",
        "a2a_caller": None,
        "run_id": "run-1",
        "node_id": "planner",
        "graph": "g",
        "started_at": "2026-12-10T00:00:00Z",
        "turn": 1,
        "max_turns": 20,
        "phase": "model",
        "last_tool": None,
        "steerable": True,
        "unsteerable": None,
        "pending_steers": 0,
    }
    return {**task, **overrides}


class FakePlane:
    def __init__(self, tasks):
        self.tasks = tasks
        self.steers: list[dict] = []
        self.accept = False  # True 면 POST 를 202 로 받고 레코드 조회에 self.record 를 답한다
        self.record: dict | None = None
        self.hold_records = False  # True 면 레코드 조회에 답하지 않는다 — 느린 레플리카
        self.held: list = []

    def handle(self, route):
        path = route.request.url.split(ORIGIN, 1)[1].split("?")[0]

        def reply(payload, status=200):
            route.fulfill(status=status, body=json.dumps(payload), content_type="application/json")

        if path == "/v1/tasks":
            return reply(
                {"tasks": self.tasks, "unreachable": [], "agentd_outdated": [], "skipped": []}
            )
        if path.endswith("/steer") and route.request.method == "POST":
            self.steers.append(json.loads(route.request.post_data))
            if self.accept:
                return reply({"steer_id": "s1", "status": "queued"}, 202)
            return reply({"status": "unsupported"}, 501)
        if path.endswith("/steers/s1") and self.hold_records:
            self.held.append(route)
            return None
        if path.endswith("/steers/s1"):
            return reply({"agent": "planner", "record": self.record, "unreachable": [0]})
        if path == "/v1/health":
            return reply({"status": "ok"})
        if path == "/v1/runs":
            return reply([])
        if path == "/v1/deployments":
            return reply({"items": []})
        if path in ("/v1/agents", "/v1/graphs", "/v1/groups") or path.startswith("/v1/modules/"):
            return reply({"items": [], "problems": []})
        return reply({"detail": "Not Found"}, 404)


@pytest.fixture
def fake_page(browser):  # noqa: F811
    plane = FakePlane(
        [
            progress("dec", node_id="screen", steerable=False, unsteerable="decision_task"),
            progress("live"),
            # 같은 task_id 의 peer 실행 — 키는 (호출자, task_id) 라 다른 실행이다
            progress("peer", source="peer", a2a_caller="writer", task_id="task-live"),
        ]
    )
    context = browser.new_context()
    ui = context.new_page()
    ui.set_default_timeout(UI_TIMEOUT_MS)
    failures: list[str] = []
    ui.on("pageerror", lambda err: failures.append(str(err)))
    for name, ctype in (
        ("index.html", "text/html"),
        ("app.js", "text/javascript"),
        ("client.js", "text/javascript"),
        ("app.css", "text/css"),
    ):
        src = (UI_ROOT / name).read_text(encoding="utf-8")
        url = f"{ORIGIN}/ui/" if name == "index.html" else f"{ORIGIN}/ui/{name}"
        ui.route(url, static(src, ctype))
    ui.route(f"{ORIGIN}/v1/**", plane.handle)
    ui.goto(f"{ORIGIN}/ui/")
    ui.wait_for_function("() => document.querySelector('#health').textContent === '연결됨'")
    tab(ui, "runs")
    ui.wait_for_selector("#tasks tbody tr >> nth=1")
    yield ui, plane
    context.close()
    assert not failures, failures


def test_a_task_that_cannot_be_steered_disables_the_input_with_its_reason(fake_page):
    """#939 완료 조건 2 — steerable=false 는 입력을 막고 unsteerable 을 사람이 읽는 말로 보인다."""
    ui, plane = fake_page
    ui.select_option("#steer-task", "dep-1/planner/dec")

    assert ui.is_disabled("#steer-text")
    assert ui.is_disabled("#steer-form button[type=submit]")
    assert (
        ui.locator("#steer-reason").inner_text() == "개입 불가: 결정 노드 태스크 — 모델 루프가 없음"
    )
    assert "결정 노드 태스크" in ui.locator("#tasks tbody tr").first.inner_text()
    shot(ui, "c-steer-disabled-reason")
    assert plane.steers == []


def test_an_executor_that_answers_501_disables_the_input_with_its_reason(fake_page):
    """#939 완료 조건 2 — 개입을 모르는 실행기 (501) 를 만나면 그 태스크의 입력을 막는다."""
    ui, plane = fake_page
    ui.select_option("#steer-task", "dep-1/planner/live")
    assert ui.is_enabled("#steer-text")

    ui.fill("#steer-text", "go")
    ui.click("#steer-form button[type=submit]")

    ui.wait_for_function("() => document.querySelector('#steer-text').disabled")
    assert ui.locator("#steer-reason").inner_text() == "개입 불가: 실행기가 개입을 지원하지 않음"
    assert plane.steers == [{"text": "go", "task": "live"}]
    assert ui.locator("#steers tbody tr").count() == 0
    shot(ui, "c-steer-disabled-501")


def test_runs_with_the_same_task_id_are_told_apart(fake_page):
    """배포 · 레플리카 · peer 호출자 · ref 가 옵션과 표에 보여 같은 task_id 의 실행이 갈린다."""
    ui, _ = fake_page
    labels = ui.eval_on_selector_all(
        "#steer-task option[value]:not([value=''])", "os => os.map((o) => o.textContent)"
    )

    assert len(set(labels)) == len(labels) == 3
    assert any("peer ← writer" in label and "ref peer" in label for label in labels)
    assert "peer ← writer" in ui.locator("#tasks tbody tr").nth(2).inner_text()


def test_an_unknown_record_shows_unknown_and_keeps_polling_until_applied(fake_page):
    """record: null 은 모름이다 — unknown 을 보이고 계속 물어 다음 답의 applied 로 바뀐다."""
    ui, plane = fake_page
    plane.accept = True
    ui.select_option("#steer-task", "dep-1/planner/live")
    ui.fill("#steer-text", "go")
    ui.click("#steer-form button[type=submit]")

    state = ui.locator("#steers tbody tr td").nth(3)
    ui.wait_for_function(
        "() => document.querySelector('#steers tbody tr td:nth-child(4)')?.textContent"
        ".startsWith('unknown')"
    )
    shot(ui, "d-steer-unknown")

    plane.record = {"steer_id": "s1", "state": "applied", "turn": 3}
    ui.wait_for_function(
        "() => document.querySelector('#steers tbody tr td:nth-child(4)').textContent"
        " === 'applied (turn 3)'"
    )
    assert state.get_attribute("class") == "status-completed"


def test_a_selected_task_that_disappears_clears_the_choice_and_keeps_the_draft(fake_page):
    """고른 실행이 다음 갱신에서 사라지면 남은 실행으로 옮겨 가지 않고 선택을 비워 입력을 막는다."""
    ui, plane = fake_page
    assert ui.locator("#steer-task").input_value() == ""  # 처음에도 자동으로 고르지 않는다
    assert ui.is_disabled("#steer-text")
    assert ui.locator("#steer-reason").inner_text() == "개입 불가: 대상을 고르세요"

    ui.select_option("#steer-task", "dep-1/planner/live")
    ui.fill("#steer-text", "draft instruction")
    plane.tasks = [t for t in plane.tasks if t["ref"] != "live"]  # 남은 peer 실행은 개입 가능하다

    ui.wait_for_function("() => document.querySelector('#steer-text').disabled")
    assert ui.locator("#steer-task").input_value() == ""
    assert ui.is_disabled("#steer-form button[type=submit]")
    assert "다시 고르세요" in ui.locator("#steer-reason").inner_text()
    assert ui.locator("#steer-text").input_value() == "draft instruction"
    shot(ui, "e-steer-selection-lost")

    ui.select_option("#steer-task", "dep-1/planner/peer")
    assert ui.is_enabled("#steer-text")
    assert ui.locator("#steer-reason").inner_text() == ""
    assert plane.steers == []


def test_a_slow_record_lookup_does_not_stall_the_task_table(fake_page):
    """레코드 조회가 답하지 않아도 태스크 표는 제 주기로 갱신된다."""
    ui, plane = fake_page
    plane.accept = True
    plane.hold_records = True
    ui.select_option("#steer-task", "dep-1/planner/live")
    ui.fill("#steer-text", "go")
    ui.click("#steer-form button[type=submit]")
    for _ in range(50):  # 레코드 조회가 걸려 있는 상태를 만든다
        if plane.held:
            break
        ui.wait_for_timeout(100)
    assert plane.held

    plane.tasks = [progress("live", turn=7)]
    ui.wait_for_function(
        "() => document.querySelector('#tasks tbody').textContent.includes('7 / 20')",
        timeout=5000,
    )
    assert ui.locator("#tasks tbody tr").count() == 1
    for (
        route
    ) in plane.held:  # 걸린 조회를 닫는다 — 컨텍스트를 닫을 때 취소 traceback 을 남기지 않게
        route.abort()
