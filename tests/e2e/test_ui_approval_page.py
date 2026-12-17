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
REQUESTED = 1781913600.5
DEADLINE = 1781917200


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
            "requested_at": REQUESTED,  # 실제 API 는 epoch 초 (숫자) 를 준다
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
        self.gate_missing = False  # 참이면 게이트 조회가 404 (run 은 대기 상태 그대로)
        self.hold: set[str] = set()  # "METHOD path" — 응답을 붙잡아 둘 요청
        self.parked: dict[str, list] = {}  # 붙잡힌 요청의 나중 응답
        self.gate_error = False  # 참이면 게이트 조회가 500
        self.fail_get: set[str] = set()  # 읽기 (GET /v1/runs/{id}) 가 500 으로 실패할 run

    def release(self, key):
        """붙잡아 둔 요청에 지금 응답한다 (그 시점의 가짜 상태로)"""
        self.hold.discard(key)
        for answer in self.parked.pop(key, []):
            answer()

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
        key = f"{req.method} {req.url.split(ORIGIN, 1)[1].split('?', 1)[0]}"
        self.log.append(key)
        if key in self.hold:
            self.parked.setdefault(key, []).append(lambda: self.answer(route))
            return
        self.answer(route)

    def answer(self, route):
        req = route.request
        path = req.url.split(ORIGIN, 1)[1].split("?", 1)[0]
        method = req.method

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
            if m.group(1) in self.fail_get:
                return err(500, "INTERNAL_001", "읽기 실패")
            return ok(self.runs[m.group(1)])
        m = re.fullmatch(r"/v1/runs/([^/]+)/gate", path)
        if m:
            run = self.runs[m.group(1)]
            if run["status"] != "waiting_human" or self.gate_missing:
                return err(404, "NF_001", "gate not found")
            if self.gate_error:
                return err(500, "INTERNAL_001", "게이트 읽기 실패")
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

    def wait_until(self, condition, what):
        for _ in range(200):
            if condition():
                return
            self.page.wait_for_timeout(25)
        raise AssertionError(f"조건이 되지 않았다: {what}")

    def view(self, row):
        self.page.locator("#runs tbody tr").nth(row).get_by_role("button", name="보기").click()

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


def test_gate_change_clears_patch_and_reason_but_keeps_by_and_same_gate_keeps_all(ui):
    ui.open_gate()
    ui.page.fill("#gate-by", "alice")
    ui.page.fill("#gate-reason", "메모")
    ui.page.fill("#gate-patch", '{"a": 1}')

    # 같은 게이트 (409 뒤 여전히 g1) 를 다시 읽으면 입력이 남는다
    ui.fake.reply = (409, ("GRAPH_006", "동시 결정에서 졌습니다"))
    ui.decide("approve")
    ui.page.wait_for_function(
        "() => document.querySelector('#gate-error').textContent.includes('GRAPH_006')"
    )
    ui.page.wait_for_function("() => !document.querySelector('#gate').hidden")
    assert ui.page.input_value("#gate-reason") == "메모"
    assert ui.page.input_value("#gate-patch") == '{"a": 1}'

    # 다른 게이트 (g2) 가 표시되면 사유 · patch 는 비고 결정자는 남는다
    ui.fake.gate = {**ui.fake.gate, "gate_id": "g2", "node_id": "publisher-b"}
    ui.view(0)
    ui.page.wait_for_function(
        "() => document.querySelector('#gate-summary').textContent.includes('publisher-b')"
    )
    assert ui.page.input_value("#gate-reason") == ""
    assert ui.page.input_value("#gate-patch") == ""
    assert ui.page.input_value("#gate-by") == "alice"


@pytest.mark.parametrize("late", ["success", "conflict"])
def test_late_decision_response_does_not_touch_the_newly_shown_run(ui, late):
    ui.open_gate(0)
    key = f"POST /v1/runs/{RUN}/decisions"
    ui.fake.hold.add(key)
    if late == "conflict":
        ui.fake.reply = (409, ("GRAPH_006", "늦은 충돌"))
    ui.page.click("#gate-approve")
    ui.wait_until(lambda: key in ui.fake.parked, "결정 요청이 붙잡힘")

    ui.view(2)  # 완료 run 을 본다 — 패널이 숨는다
    ui.page.wait_for_function(
        "() => document.querySelector('#run-detail').textContent.includes('run-3')"
    )
    ui.gate_hidden()
    ui.fake.release(key)
    # 늦은 응답이 처리되도록 왕복을 한 번 더 한다 (로그가 아니라 화면 상태로 확인)
    ui.page.evaluate("() => new Promise((r) => setTimeout(r, 200))")

    detail = ui.page.text_content("#run-detail")
    assert '"run_id": "run-3"' in detail and '"status": "completed"' in detail
    assert ui.page.is_hidden("#gate")
    assert ui.error() == ""


def test_decision_success_refreshes_the_still_shown_run_when_another_view_failed(ui):
    ui.open_gate(0)
    key = f"POST /v1/runs/{RUN}/decisions"
    ui.fake.hold.add(key)
    ui.page.click("#gate-approve")
    ui.wait_until(lambda: key in ui.fake.parked, "결정 요청이 붙잡힘")

    ui.fake.fail_get.add("run-2")
    ui.view(1)  # run-2 조회가 실패해 화면은 run-1 그대로다
    # run-2 실패가 화면에 반영된 뒤에 결정을 푼다 (순서 확정)
    ui.page.wait_for_function(
        "() => document.querySelector('#status').textContent.includes('읽기 실패')"
    )
    ui.fake.release(key)

    ui.page.wait_for_function(
        "() => document.querySelector('#run-detail').textContent.includes('\"running\"')"
    )
    assert ui.page.is_hidden("#gate")


def test_slow_earlier_run_read_does_not_overwrite_the_later_one(ui):
    key = f"GET /v1/runs/{RUN}"
    ui.fake.hold.add(key)
    ui.view(0)  # run-1 읽기가 붙잡힌다
    ui.wait_until(lambda: key in ui.fake.parked, "run-1 읽기가 붙잡힘")
    ui.view(1)  # run-2 는 바로 답한다
    ui.page.wait_for_function(
        "() => document.querySelector('#run-detail').textContent.includes('run-2')"
    )

    ui.fake.release(key)  # run-1 의 늦은 응답
    ui.page.evaluate("() => new Promise((r) => setTimeout(r, 200))")

    assert '"run_id": "run-2"' in ui.page.text_content("#run-detail")
    assert ui.page.is_hidden("#gate")


def test_gate_404_on_waiting_run_hides_panel_rereads_run_once_and_stops(ui):
    ui.fake.gate_missing = True
    run_get = f"GET /v1/runs/{RUN}"

    ui.view(0)
    ui.page.wait_for_function(
        "() => document.querySelector('#status').textContent.includes('게이트가 더는 열려')"
    )
    ui.wait_until(lambda: ui.fake.log.count(f"{run_get}/gate") >= 2, "재조회 뒤 게이트 재확인")
    ui.page.evaluate("() => new Promise((r) => setTimeout(r, 300))")  # 더 도는지 지켜본다

    assert ui.page.is_hidden("#gate")
    # 보기 읽기 1 + 재조회 1 = 2, 게이트 조회도 2 에서 멈춘다 (계속 404 여도 반복 없음)
    assert ui.fake.log.count(run_get) == 2
    assert ui.fake.log.count(f"{run_get}/gate") == 2


def formatted(ui, seconds):
    """화면의 `when` 과 같은 지역 표기"""
    return ui.page.evaluate("(s) => new Date(s * 1000).toLocaleString()", seconds)


@pytest.mark.parametrize("deadline", [None, DEADLINE, 0])
def test_gate_summary_formats_epoch_times_and_marks_the_deadline_only_when_present(ui, deadline):
    ui.fake.gate["deadline"] = deadline

    ui.open_gate()

    summary = ui.page.text_content("#gate-summary")
    assert f"요청: {formatted(ui, REQUESTED)}" in summary
    assert str(REQUESTED) not in summary
    if deadline is None:
        assert "마감" not in summary
    else:  # 0 (epoch) 도 마감이다 — 없음으로 읽지 않는다
        assert f"마감: {formatted(ui, deadline)}" in summary
        assert summary.endswith(formatted(ui, deadline))  # 날 숫자가 아니다


def test_gate_read_failure_while_watching_keeps_the_error_on_the_status_line(ui):
    ui.open_gate()
    ui.decide("approve")  # run 은 running, 화면이 따라간다
    ui.page.wait_for_function(
        "() => document.querySelector('#run-detail').textContent.includes('\"running\"')"
    )
    ui.fake.gate_error = True
    ui.fake.set_status("waiting_human")  # 다음 게이트에 닿았는데 게이트 읽기가 실패한다

    ui.page.wait_for_function(
        "() => document.querySelector('#status').textContent.includes('게이트 읽기 실패')"
    )
    ui.page.evaluate("() => new Promise((r) => setTimeout(r, 300))")

    # watch 가 정상 상태 문구로 덮어쓰지 않는다
    assert "게이트 읽기 실패" in ui.page.text_content("#status")
    assert "status-failed" in ui.page.get_attribute("#status", "class")


def test_decision_then_run_ends_and_the_screen_follows_it(ui):
    ui.open_gate()
    ui.decide("approve")
    ui.page.wait_for_function(
        "() => document.querySelector('#run-detail').textContent.includes('\"running\"')"
    )

    ui.fake.set_status("completed")

    ui.page.wait_for_function(
        "() => document.querySelector('#run-detail').textContent.includes('\"completed\"')"
    )


def test_decision_then_next_gate_opens_the_panel_again(ui):
    ui.open_gate()
    ui.decide("approve")
    ui.page.wait_for_function(
        "() => document.querySelector('#run-detail').textContent.includes('\"running\"')"
    )

    ui.fake.gate = {**ui.fake.gate, "gate_id": "g2", "node_id": "publisher-b"}
    ui.fake.set_status("waiting_human")

    ui.page.wait_for_function(
        "() => !document.querySelector('#gate').hidden"
        " && document.querySelector('#gate-summary').textContent.includes('publisher-b')"
    )


def test_viewing_a_running_run_follows_it_with_a_single_watcher(ui):
    ui.fake.set_status("running", "run-3")
    run_get = "GET /v1/runs/run-3"

    ui.view(2)
    ui.view(2)  # 다시 눌러도 watcher 는 하나다
    ui.page.wait_for_function(
        "() => document.querySelector('#run-detail').textContent.includes('\"running\"')"
    )
    ui.fake.set_status("completed", "run-3")
    ui.page.wait_for_function(
        "() => document.querySelector('#run-detail').textContent.includes('\"completed\"')"
    )

    # 끝난 뒤에는 더 읽지 않고, 지켜보는 동안에도 두 watcher 가 번갈아 읽지 않았다
    done = ui.fake.log.count(run_get)
    ui.page.evaluate("() => new Promise((r) => setTimeout(r, 2500))")
    assert ui.fake.log.count(run_get) == done
    assert done <= 5  # 보기 2 + watcher 한 개의 틱 (1s 뒤 · 이후 2s 마다)


def test_decision_success_leaves_another_run_view_in_flight_alone(ui):
    ui.open_gate(0)
    decision = f"POST /v1/runs/{RUN}/decisions"
    other = "GET /v1/runs/run-2"
    ui.fake.hold.add(decision)
    ui.page.click("#gate-approve")
    ui.wait_until(lambda: decision in ui.fake.parked, "결정 요청이 붙잡힘")
    ui.fake.hold.add(other)
    ui.view(1)  # run-2 읽기가 진행 중이다
    ui.wait_until(lambda: other in ui.fake.parked, "run-2 읽기가 붙잡힘")

    ui.fake.release(decision)  # 결정은 성공한다 — 화면은 아직 run-1
    ui.page.wait_for_function(
        "() => document.querySelector('#status').textContent.includes('결정 접수')"
    )
    ui.page.evaluate("() => new Promise((r) => setTimeout(r, 200))")
    ui.fake.release(other)

    ui.page.wait_for_function(
        "() => document.querySelector('#run-detail').textContent.includes('run-2')"
    )
    assert '"run_id": "run-2"' in ui.page.text_content("#run-detail")
    assert ui.page.is_hidden("#gate")
