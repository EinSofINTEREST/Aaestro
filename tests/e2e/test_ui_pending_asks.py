"""권한 탭의 보류 호출을 실제 UI 파일과 가짜 API로 검증한다 (#1076)."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from aaestro.ui import UI_ROOT
from tests.e2e.test_stack import requires_docker
from tests.e2e.test_ui_browser import browser  # noqa: F401 — 브라우저 fixture 재사용

pytestmark = [pytest.mark.e2e, requires_docker]
ORIGIN = "http://ui.test"
XSS = "<img src=x onerror=window.__xss=1><script>window.__xss=1</script>"


def item(pending_id: str, task_id: str | None) -> dict:
    now = time.time()
    return {
        "pending_id": pending_id,
        "agent": "helper",
        "kind": "mcp_tool" if task_id else "egress",
        "target": "remote/tool"
        if task_id
        else "https://very-long-target.example/path/" + "x" * 120,
        "summary": XSS if task_id else "long argument\n" + "y" * 180,
        "claimed_run_id": "secret-run-id",
        "created_at": now,
        "deadline": now + 252,
        "status": "pending",
        "claimed_task_id": task_id,
        "claimed_caller": "planner" if task_id else None,
    }


class Fake:
    def __init__(self):
        self.pending = [item("one", "task-1"), item("two", None)]
        self.user: str | None = (
            "operator"  # 로그아웃하면 화면을 다시 불러오므로 서버가 세션을 잊어야 한다
        )
        self.gets = 0
        self.decisions: list[dict] = []
        self.conflict = False
        self.failure: tuple[int, str, str] | None = None

    def handle(self, route):
        req = route.request
        path = req.url.split(ORIGIN, 1)[1].split("?", 1)[0]

        def answer(payload, status=200):
            route.fulfill(status=status, body=json.dumps(payload), content_type="application/json")

        if path == "/v1/login":
            return answer(
                {"enabled": True, "user": self.user, "role": "operator" if self.user else None}
            )
        if path == "/v1/logout":
            self.user = None
            return answer({}, 200)
        if path == "/v1/health":
            return answer({"status": "ok"})
        if path == "/v1/access/pending" and req.method == "GET":
            self.gets += 1
            return answer({"pending": self.pending})
        if path.startswith("/v1/access/pending/") and path.endswith("/decisions"):
            self.decisions.append(json.loads(req.post_data))
            pending_id = path.split("/")[4]
            self.pending = [entry for entry in self.pending if entry["pending_id"] != pending_id]
            if self.conflict:
                self.conflict = False
                return answer({"error": {"code": "ACC_004", "message": "already settled"}}, 409)
            if self.failure:
                status, code, message = self.failure
                self.failure = None
                return answer({"error": {"code": code, "message": message}}, status)
            return answer({"status": "approved"}, 200)
        if path in (
            "/v1/agents",
            "/v1/graphs",
            "/v1/groups",
            "/v1/deployments",
            "/v1/runs",
        ) or path.startswith("/v1/modules/"):
            return answer([] if path == "/v1/runs" else {"items": [], "problems": []})
        if path == "/v1/tasks":
            return answer({"tasks": [], "unreachable": [], "agentd_outdated": [], "skipped": []})
        return answer({"detail": "unhandled"}, 404)


def shot(page, width: int, state: str) -> None:
    folder = os.environ.get("AAESTRO_E2E_SCREENSHOTS")
    if folder:
        Path(folder).mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(Path(folder) / f"pending-{width}-{state}.png"), full_page=True)


def static(source, content_type):
    return lambda route: route.fulfill(body=source, content_type=content_type)


@pytest.fixture(params=[1440, 390])
def ui(browser, request):  # noqa: F811
    width = request.param
    fake = Fake()
    context = browser.new_context(viewport={"width": width, "height": 900})
    page = context.new_page()
    page.set_default_timeout(15_000)
    errors: list[str] = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    for name, content_type in (
        ("index.html", "text/html"),
        ("app.js", "text/javascript"),
        ("client.js", "text/javascript"),
        ("app.css", "text/css"),
    ):
        source = (UI_ROOT / name).read_text(encoding="utf-8")
        url = f"{ORIGIN}/ui/" if name == "index.html" else f"{ORIGIN}/ui/{name}"
        page.route(url, static(source, content_type))
    page.route(f"{ORIGIN}/v1/**", fake.handle)
    page.goto(f"{ORIGIN}/ui/")
    page.wait_for_function("() => document.querySelector('#health').textContent === '연결됨'")
    page.click("#tabs button[data-tab=access]")
    page.locator(".pending-ask-item").first.wait_for()
    yield page, fake, width
    context.close()
    assert errors == []


def wait_for_get(page, fake: Fake, previous: int) -> None:
    for _ in range(120):
        if fake.gets > previous:
            return
        page.wait_for_timeout(25)
    raise AssertionError("보류 목록 재조회가 오지 않았다")


def test_cards_xss_and_refresh_keep_input(ui):
    page, fake, width = ui
    cards = page.locator(".pending-ask-item")
    assert cards.count() == 2
    assert page.locator("#pending-asks").get_by_text(XSS, exact=True).count() == 1
    assert page.evaluate("window.__xss") is None
    assert "secret-run-id" not in page.locator("#pending-asks").inner_text()
    assert cards.nth(1).get_by_label("이 태스크").is_disabled()
    assert "주장한 태스크: task-1" in cards.first.inner_text()
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    shot(page, width, "two")

    reason = cards.first.locator("input.pending-ask-reason")
    reason.fill("필요한 호출")
    cards.first.get_by_label("이 태스크").check()
    reason.focus()
    previous = fake.gets
    wait_for_get(page, fake, previous)
    assert reason.input_value() == "필요한 호출"
    assert cards.first.get_by_label("이 태스크").is_checked()
    assert reason.evaluate("(node) => document.activeElement === node")


def test_decision_bodies_empty_and_conflict(ui):
    page, fake, width = ui
    first = page.locator(".pending-ask-item").first
    first.locator("input.pending-ask-reason").fill("운영자 확인")
    first.get_by_label("이 태스크").check()
    first.get_by_role("button", name="승인").click()
    page.wait_for_function("() => document.querySelectorAll('.pending-ask-item').length === 1")
    assert fake.decisions[0] == {"verdict": "approve", "reason": "운영자 확인", "remember": "task"}

    second = page.locator(".pending-ask-item").first
    second.get_by_label("계속").check()
    second.get_by_role("button", name="승인").click()
    page.get_by_text("보류 중인 호출이 없습니다.", exact=True).wait_for()
    assert fake.decisions[1] == {"verdict": "approve", "remember": "always"}
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    shot(page, width, "empty")

    fake.pending = [item("third", "task-3")]
    page.click("#tabs button[data-tab=access]")
    page.locator(".pending-ask-item").first.wait_for()
    fake.conflict = True
    previous = fake.gets
    page.locator(".pending-ask-item").first.get_by_role("button", name="반려").click()
    page.get_by_text("이미 결정되었거나 마감이 지난 호출입니다 — 목록을 새로 고쳤습니다").wait_for()
    wait_for_get(page, fake, previous)
    page.get_by_text("보류 중인 호출이 없습니다.", exact=True).wait_for()
    assert fake.decisions[2] == {"verdict": "deny"}
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    shot(page, width, "conflict")


def test_deny_ignores_selected_remember_scope(ui):
    page, fake, _ = ui
    first = page.locator(".pending-ask-item").first
    first.get_by_label("계속").check()
    first.get_by_role("button", name="반려").click()
    page.wait_for_function("() => document.querySelectorAll('.pending-ask-item').length === 1")
    assert fake.decisions[0] == {"verdict": "deny"}


def test_non_conflict_error_refreshes_and_explains_always(ui):
    page, fake, _ = ui
    fake.failure = (500, "INTERNAL_001", "rule lift failed")
    first = page.locator(".pending-ask-item").first
    first.get_by_label("계속").check()
    previous = fake.gets
    first.get_by_role("button", name="승인").click()
    page.get_by_text("승인은 기록됐을 수 있습니다", exact=False).wait_for()
    wait_for_get(page, fake, previous)
    assert "INTERNAL_001: rule lift failed" in page.locator("#pending-asks-error").inner_text()
    assert page.locator("#pending-asks-error").get_attribute("role") == "alert"
    assert page.locator(".pending-ask-item").count() == 1


def test_logout_clears_pending_cards(ui):
    page, _, _ = ui
    page.click("#logout")
    page.wait_for_function("() => document.querySelector('#health').textContent === '로그아웃됨'")
    assert page.locator(".pending-ask-item").count() == 0
    assert page.locator("#pending-asks-note").inner_text() == ""
    assert page.locator("#pending-asks-error").inner_text() == ""
