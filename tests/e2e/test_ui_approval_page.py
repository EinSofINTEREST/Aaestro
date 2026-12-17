"""Run 탭의 승인 게이트 패널을 실제 브라우저와 가짜 control plane 으로 검증한다 (#1005).

실제 index.html + app.js + client.js 를 `page.route` 로 서빙하고 `/v1/**` 를 가짜로 답한다
(`test_ui_graph_page.py` 와 같은 방식). 결정 요청 본문 · 409/400 처리 · 재조회 · XSS 를 본다.
`AAESTRO_E2E_SCREENSHOTS` 에 디렉토리를 주면 대기 · 결정 뒤 · 409 화면을 PNG 로 남긴다.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

import pytest

from aaestro.ui import UI_ROOT
from tests.e2e.test_stack import requires_docker
from tests.e2e.test_ui_browser import browser  # noqa: F401 — 같은 브라우저 fixture

pytestmark = [pytest.mark.e2e, requires_docker]
ORIGIN = "http://ui.test"
RUN = "run-1"


def shot(page, name: str) -> None:
    folder = os.environ.get("AAESTRO_E2E_SCREENSHOTS")
    if folder:
        Path(folder).mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(Path(folder) / f"{name}.png"), full_page=True)


class Fake:
    def __init__(self):
        # 대기 run 하나 + 대조용 실패 · 완료 run (표 순서: 0 대기, 1 실패, 2 완료)
        self.runs = {
            RUN: self.make_run(RUN, "waiting_human"),
            "run-2": self.make_run("run-2", "failed"),
            "run-3": self.make_run("run-3", "completed"),
        }
        self.gate = {
            "run_id": RUN,
            "gate_id": "g1",
            "node_id": "publisher",
            "kind": "before",
            "iteration": 2,
            "requested_at": "2026-12-17T00:00:00Z",
            "deadline": None,
            "state": {
                "draft": {"preview": '"hello"', "truncated": False, "tokens": 3},
                "notes": {"preview": '["long..."', "truncated": True, "tokens": 850},
            },
        }
        self.log: list[str] = []
        self.decisions: list[dict] = []
        self.reply = None  # (status, error 본문) — 지정하면 다음 결정에 이 오류로 답한다
        self.after_reply = None  # 오류 응답 직후 실행할 훅 (가짜 상태 변경)

    @staticmethod
    def make_run(run_id, status):
        return {
            "run_id": run_id,
            "graph": "demo",
            "mode": "mission",
            "status": status,
            "iteration": 2,
            "failure_streak": 0,
            "drain_requested": False,
            "updated_at": "2026-12-17T00:00:00Z",
            "deployment_id": None,
            "forked_from": None,
            "pending": {"gate_id": "g1"} if status == "waiting_human" else None,
        }

    def set_status(self, status, run_id=RUN):
        self.runs[run_id] = self.make_run(run_id, status)

    def handle(self, route):
        req = route.request
        path = req.url.split(ORIGIN, 1)[1].split("?", 1)[0]
        method = req.method
        self.log.append(f"{method} {path}")

        def ok(payload, status=200):
            route.fulfill(status=status, body=json.dumps(payload), content_type="application/json")

        def err(status, code, message, details=None):
            ok({"error": {"code": code, "message": message, "details": details or {}}}, status)

        if path == "/v1/health":
            return ok({"status": "ok"})
        if path == "/v1/tasks":
            return ok({"tasks": [], "unreachable": [], "agentd_outdated": [], "skipped": []})
        if path in ("/v1/graphs", "/v1/agents", "/v1/groups", "/v1/deployments") or re.fullmatch(
            r"/v1/modules/\w+", path
        ):
            return ok({"items": [], "problems": []})
        if path == "/v1/runs":
            return ok(list(self.runs.values()))
        m = re.fullmatch(r"/v1/runs/([^/]+)", path)
        if m and method == "GET":
            return ok(self.runs[m.group(1)])
        m = re.fullmatch(r"/v1/runs/([^/]+)/gate", path)
        if m:
            run = self.runs[m.group(1)]
            if run["status"] != "waiting_human":
                return err(404, "NF_001", "gate not found")
            return ok(self.gate)
        m = re.fullmatch(r"/v1/runs/([^/]+)/decisions", path)
        if m and method == "POST":
            body = json.loads(req.post_data)
            self.decisions.append(body)
            if self.reply:
                status, (code, message) = self.reply
                self.reply = None
                reply = err(status, code, message)
                if self.after_reply:
                    self.after_reply()
                    self.after_reply = None
                return reply
            self.set_status("stopped" if body["verdict"] == "reject" else "running", m.group(1))
            return ok(
                {
                    "run_id": m.group(1),
                    "gate_id": body["gate_id"],
                    "verdict": body["verdict"],
                    "decided_at": "2026-12-17T00:01:00Z",
                    "status": self.runs[m.group(1)]["status"],
                },
                202,
            )
        return ok({"detail": f"unhandled {method} {path}"}, 404)


def static(src, ctype):
    return lambda route: route.fulfill(body=src, content_type=ctype)


class Ui:
    def __init__(self, browser):  # noqa: F811
        self.fake = Fake()
        self.context = browser.new_context(viewport={"width": 1280, "height": 900})
        self.page = page = self.context.new_page()
        page.set_default_timeout(15_000)
        self.errors: list[str] = []
        page.on("pageerror", lambda e: self.errors.append(f"pageerror: {e}"))
        types = {
            "index.html": "text/html",
            "app.js": "text/javascript",
            "client.js": "text/javascript",
            "app.css": "text/css",
        }
        for name, ctype in types.items():
            src = (UI_ROOT / name).read_text(encoding="utf-8")
            url = f"{ORIGIN}/ui/" if name == "index.html" else f"{ORIGIN}/ui/{name}"
            page.route(url, static(src, ctype))
        page.route(f"{ORIGIN}/v1/**", self.fake.handle)
        page.goto(f"{ORIGIN}/ui/")
        page.wait_for_function("() => document.querySelector('#health').textContent === '연결됨'")
        page.click("#tabs button[data-tab=runs]")
        page.wait_for_selector("#runs tbody tr")

    def close(self):
        self.context.close()

    def open_gate(self, row=0):
        self.page.locator("#runs tbody tr").nth(row).get_by_role("button", name="보기").click()
        self.page.wait_for_function("() => !document.querySelector('#gate').hidden")

    def gate_hidden(self):
        self.page.wait_for_function("() => document.querySelector('#gate').hidden")

    def error(self):
        return self.page.text_content("#gate-error")

    def posts(self):
        return [line for line in self.fake.log if line.startswith("POST")]

    def decide(self, button):
        """결정 버튼을 누르고 가짜가 요청을 받을 때까지 기다린다"""
        n = len(self.fake.decisions)
        self.page.click(f"#gate-{button}")
        for _ in range(100):
            if len(self.fake.decisions) > n:
                return
            self.page.wait_for_timeout(50)
        raise AssertionError("결정 요청이 가지 않았다")


@pytest.fixture
def ui(browser):  # noqa: F811
    ui = Ui(browser)
    yield ui
    ui.close()
    assert ui.errors == []


@pytest.mark.parametrize(("kind", "label"), [("before", "실행 전"), ("after", "실행 후")])
def test_open_waiting_run_shows_gate_summary_and_state(ui, kind, label):
    ui.fake.gate["kind"] = kind

    ui.open_gate()

    summary = ui.page.text_content("#gate-summary")
    assert "publisher" in summary and label in summary and "iteration: 2" in summary
    rows = ui.page.evaluate(
        """() => [...document.querySelectorAll('#gate-state tbody tr')]
          .map((tr) => [...tr.children].map((td) => td.textContent.trim()))"""
    )
    assert rows == [
        ["draft", '"hello"', "3"],
        ["notes", '["long..." (잘림)', "850"],
    ]
    shot(ui.page, f"gate-waiting-{kind}")


def test_approve_sends_gate_id_verdict_and_default_by_only(ui):
    ui.open_gate()

    ui.decide("approve")

    assert ui.fake.decisions == [{"gate_id": "g1", "verdict": "approve", "by": "operator"}]


def test_approve_with_reason_and_changed_by_sends_both(ui):
    ui.open_gate()
    ui.page.fill("#gate-by", "alice")
    ui.page.fill("#gate-reason", "  검토 완료  ")

    ui.decide("approve")

    assert ui.fake.decisions == [
        {"gate_id": "g1", "verdict": "approve", "by": "alice", "reason": "검토 완료"}
    ]


def test_edit_sends_the_typed_json_object_as_state_patch(ui):
    ui.open_gate()
    ui.page.fill("#gate-patch", '{"approved": true, "n": [1, 2]}')

    ui.decide("edit")

    assert ui.fake.decisions == [
        {
            "gate_id": "g1",
            "verdict": "edit",
            "by": "operator",
            "state_patch": {"approved": True, "n": [1, 2]},
        }
    ]


def test_reject_never_sends_state_patch_even_when_the_field_has_text(ui):
    ui.open_gate()
    ui.page.fill("#gate-patch", '{"approved": true}')

    ui.decide("reject")

    assert ui.fake.decisions == [{"gate_id": "g1", "verdict": "reject", "by": "operator"}]


@pytest.mark.parametrize(("button", "status"), [("approve", "running"), ("reject", "stopped")])
def test_successful_decision_hides_gate_and_shows_new_run_state(ui, button, status):
    ui.open_gate()

    ui.decide(button)

    ui.gate_hidden()
    ui.page.wait_for_function(
        '(s) => document.querySelector(\'#run-detail\').textContent.includes(`"status": "${s}"`)',
        arg=status,
    )
    ui.page.wait_for_function(
        "(s) => document.querySelector('#runs tbody tr td:nth-child(4)').textContent === s",
        arg=status,
    )
    assert ui.page.locator(f"#runs .status-{status}").count() == 1
    shot(ui.page, f"gate-decided-{status}")


def test_conflict_409_shows_message_and_rereads_the_run(ui):
    ui.open_gate()
    ui.fake.reply = (409, ("GRAPH_006", "이미 결정된 게이트입니다"))
    ui.fake.after_reply = lambda: ui.fake.set_status("running")
    before = len(ui.fake.log)

    ui.decide("approve")

    ui.page.wait_for_function(
        "() => document.querySelector('#gate-error').textContent.includes('GRAPH_006')"
    )
    assert "GRAPH_006: 이미 결정된 게이트입니다" in ui.error()
    # 화면이 run 과 게이트를 다시 읽는다 — 그 사이 대기가 아니게 됐으므로 패널이 숨는다
    ui.gate_hidden()
    after = ui.fake.log[before:]
    assert f"GET /v1/runs/{RUN}" in after
    assert f"GET /v1/runs/{RUN}/gate" not in after  # 대기 아닌 run 은 게이트를 묻지 않는다
    assert "GRAPH_006" in ui.error()  # 재조회가 오류 문구를 지우지 않는다
    shot(ui.page, "gate-conflict")


def test_conflict_409_while_still_waiting_keeps_the_panel_with_a_new_gate(ui):
    ui.open_gate()

    def replace_gate():
        ui.fake.gate = {**ui.fake.gate, "gate_id": "g2"}

    ui.fake.reply = (409, ("GRAPH_006", "게이트가 바뀌었습니다"))
    ui.fake.after_reply = replace_gate
    ui.decide("approve")
    ui.page.wait_for_function(
        "() => document.querySelector('#gate-error').textContent.includes('GRAPH_006')"
    )
    ui.page.wait_for_function("() => !document.querySelector('#gate').hidden")

    # 다시 읽은 게이트 (g2) 로 다음 결정이 간다
    ui.decide("approve")

    assert [d["gate_id"] for d in ui.fake.decisions] == ["g1", "g2"]


def test_validation_400_shows_message_and_keeps_the_panel(ui):
    ui.open_gate()
    ui.fake.reply = (400, ("VAL_002", "by 형식이 잘못됐습니다"))

    ui.decide("approve")

    ui.page.wait_for_function(
        "() => document.querySelector('#gate-error').textContent.includes('VAL_002')"
    )
    assert "VAL_002: by 형식이 잘못됐습니다" in ui.error()
    assert not ui.page.is_hidden("#gate")
    # 버튼이 다시 눌린다 (결정 중 잠금이 풀렸다)
    assert ui.page.is_enabled("#gate-approve")


@pytest.mark.parametrize("patch", ["not json", "[]", "null", '"text"', "42", ""])
def test_edit_with_non_object_patch_sends_nothing_and_shows_error(ui, patch):
    ui.open_gate()
    ui.page.fill("#gate-patch", patch)

    ui.page.click("#gate-edit")
    ui.page.wait_for_function(
        "() => document.querySelector('#gate-error').textContent.includes('JSON 객체')"
    )

    assert ui.fake.decisions == []
    assert ui.posts() == []
    assert not ui.page.is_hidden("#gate")


def test_waiting_run_has_no_resume_button_but_failed_run_does(ui):
    rows = ui.page.evaluate(
        """() => [...document.querySelectorAll('#runs tbody tr')].map((tr) => ({
          id: tr.children[0].textContent,
          buttons: [...tr.querySelectorAll('button')].map((b) => b.textContent) }))"""
    )

    by_id = {r["id"]: r["buttons"] for r in rows}
    assert "재개" in by_id["run-2"]
    assert "재개" not in by_id[RUN]
    assert "재개" not in by_id["run-3"]


def test_xss_values_in_gate_render_as_text_not_elements(ui):
    payload = "<img src=x onerror=window.__xss=1>"
    ui.fake.gate["node_id"] = payload
    ui.fake.gate["state"] = {payload: {"preview": payload, "truncated": False, "tokens": 1}}

    ui.open_gate()

    assert ui.page.locator("#gate img").count() == 0
    assert payload in ui.page.text_content("#gate-summary")
    assert ui.page.locator("#gate-state tbody td").first.text_content() == payload
    assert ui.page.locator("#gate-state .preview").text_content() == payload
    assert ui.page.evaluate("() => window.__xss") is None


def test_opening_a_non_waiting_run_hides_the_gate_panel(ui):
    ui.open_gate(0)
    ui.page.evaluate("() => { document.querySelector('#gate-error').textContent = 'stale'; }")

    ui.page.locator("#runs tbody tr").nth(2).get_by_role("button", name="보기").click()

    ui.gate_hidden()
    assert ui.error() == ""
    assert f"GET /v1/runs/{RUN}/gate" in ui.fake.log
    assert "GET /v1/runs/run-3/gate" not in ui.fake.log
