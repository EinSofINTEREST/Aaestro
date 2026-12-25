"""권한 탭의 승인 대기 부여 패널과 규칙 표의 대기 표시를 가짜 API 로 검증한다 (#1207)."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest
from playwright.sync_api import expect

from aaestro.ui import UI_ROOT
from tests.e2e.test_stack import requires_docker
from tests.e2e.test_ui_browser import browser  # noqa: F401 — 브라우저 fixture 재사용

pytestmark = [pytest.mark.e2e, requires_docker]
ORIGIN = "http://ui.test"
BOLD = "<b>굵게</b> 사유"


def grant(rule_id: str, agent: str = "helper", reason: str = "필요한 부여") -> dict:
    now = time.time()
    return {
        "rule_id": rule_id,
        "agent": agent,
        "kind": "egress",
        "target": f"api-{rule_id}.example.com",
        "mode": None,
        "effect": "pending",
        "decided_by": "steward",
        "requested_by": "planner",
        "reason": reason,
        "created_at": now,
        "expires_at": now + 3600,
        "lifted_at": None,
        "approve_until": now + 250,
    }


class Fake:
    def __init__(self, role: str = "operator"):
        self.role = role
        self.user: str | None = "alice"
        self.grants = [grant("rule-a", reason=BOLD), grant("rule-b")]
        self.gets = 0
        self.calls: list[tuple[str, str]] = []
        self.failure: tuple[str, int, dict] | None = None  # (메서드, 상태, 오류 본문)
        self.drop_network = False
        self.hits: list[str] = []
        self.get_delay_s = 0.0  # 목록 재조회를 늦춰 "승인 뒤 재조회 전" 구간을 만든다
        self.list_failing = False  # 승인 대기 목록 조회를 500 으로 실패시킨다
        self.agents = ["helper"]
        self.extra_rules: dict[str, list[dict]] = {}
        self.hold_agents: set[str] = set()  # 이 에이전트의 권한 조회는 release() 까지 답하지 않는다
        self.held: list = []

    def release(self, failure: dict | None = None) -> None:
        """붙잡은 조회에 답한다 — failure 가 있으면 500 과 그 본문으로."""
        for route, payload in self.held:
            body, status = (failure, 500) if failure else (payload, 200)
            route.fulfill(status=status, body=json.dumps(body), content_type="application/json")
        self.held = []

    def handle(self, route):
        req = route.request
        path = req.url.split(ORIGIN, 1)[1].split("?", 1)[0]
        self.hits.append(path)

        def answer(payload, status=200):
            route.fulfill(status=status, body=json.dumps(payload), content_type="application/json")

        if path == "/v1/login":
            return answer({"enabled": True, "user": self.user, "role": self.role})
        if path == "/v1/logout":
            self.user = None
            return answer({})
        if path == "/v1/health":
            return answer({"status": "ok"})
        if path == "/v1/access/pending":
            return answer({"pending": []})
        if path == "/v1/access/pending-grants":
            self.gets += 1
            if self.get_delay_s:
                time.sleep(self.get_delay_s)
            if self.list_failing:
                return answer({"error": {"code": "INTERNAL_001", "message": "list down"}}, 500)
            return answer({"pending_grants": self.grants})
        if path.startswith("/v1/access/rules/"):
            rule_id = path.split("/")[4]
            self.calls.append((req.method, rule_id))
            if self.drop_network:
                return route.abort()
            if self.failure:
                _, status, body = self.failure
                self.failure = None
                if (
                    status == 409
                ):  # ACC_004 는 이미 닫힘 — 실서버는 ACC_003 · 삭제된 에이전트 대기를 남긴다
                    self.grants = [g for g in self.grants if g["rule_id"] != rule_id]
                return answer(body, status)
            self.grants = [g for g in self.grants if g["rule_id"] != rule_id]
            return route.fulfill(status=201 if req.method == "POST" else 200, body="")
        if path.startswith("/v1/access/agents/"):
            name = path.rsplit("/", 1)[1]
            payload = {
                "declared": [],
                "ceilings": [],
                "denials": [],
                "rules": [{**g, "lifted_at": None} for g in self.grants if g["agent"] == name]
                + self.extra_rules.get(name, []),
            }
            if name in self.hold_agents:
                self.held.append((route, payload))
                return None
            return answer(payload)
        if path == "/v1/agents":
            model = {"provider": "p", "name": "m"}
            items = [{"name": n, "version": "1.0.0", "model": model} for n in self.agents]
            return answer({"items": items, "problems": []})
        if path in ("/v1/graphs", "/v1/groups", "/v1/deployments") or path.startswith(
            "/v1/modules/"
        ):
            return answer({"items": [], "problems": []})
        if path == "/v1/runs":
            return answer([])
        if path == "/v1/tasks":
            return answer({"tasks": [], "unreachable": [], "agentd_outdated": [], "skipped": []})
        return answer({"detail": "unhandled"}, 404)


def shot(page, width: int, state: str) -> None:
    folder = os.environ.get("AAESTRO_E2E_SCREENSHOTS")
    if folder:
        Path(folder).mkdir(parents=True, exist_ok=True)
        page.screenshot(
            path=str(Path(folder) / f"pending-grants-{width}-{state}.png"), full_page=True
        )


def static(source, content_type):
    return lambda route: route.fulfill(body=source, content_type=content_type)


def open_page(browser, fake: Fake, width: int, ready: str = "연결됨"):  # noqa: F811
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
    page.wait_for_function(
        "(ready) => document.querySelector('#health').textContent === ready", arg=ready
    )
    return context, page, errors


@pytest.fixture(params=[1440, 390])
def ui(browser, request):  # noqa: F811
    fake = Fake()
    context, page, errors = open_page(browser, fake, request.param)
    page.click("#tabs button[data-tab=access]")
    page.locator(".pending-grant-item").first.wait_for()
    yield page, fake, request.param
    context.close()
    assert errors == []


def cards(page):
    return page.locator(".pending-grant-item")


def test_card_content_and_text_is_not_html(ui):
    page, _, width = ui
    expect(cards(page)).to_have_count(2)
    first = cards(page).first
    for part in ("helper", "api-rule-a.example.com", "egress", "steward", "planner", "승인 마감"):
        expect(first).to_contain_text(part)
    expect(first).to_contain_text(BOLD)  # 글자 그대로 — 태그로 해석되지 않는다
    expect(first.locator("b")).to_have_count(0)
    # 규칙 표는 좁은 화면에서 원래 넓다 — 이 패널이 화면 안에 드는지만 본다
    assert page.evaluate(
        "[...document.querySelectorAll('#pending-grants, #pending-grants *')]"
        ".every(n => n.getBoundingClientRect().right <= innerWidth)"
    )
    shot(page, width, "two")


def test_approve_posts_that_cards_rule_and_reject_deletes(ui):
    page, fake, _ = ui
    cards(page).nth(1).get_by_role("button", name="승인").click()
    page.wait_for_function("() => document.querySelectorAll('.pending-grant-item').length === 1")
    assert fake.calls == [("POST", "rule-b")]
    cards(page).first.get_by_role("button", name="거절").click()
    page.get_by_text("승인 대기 중인 부여가 없습니다.", exact=True).wait_for()
    assert fake.calls == [("POST", "rule-b"), ("DELETE", "rule-a")]


def test_double_click_sends_one_request(ui):
    page, fake, _ = ui
    page.evaluate(
        """() => { const b = document.querySelector('.pending-grant-item button');
        b.click(); b.click(); }"""
    )
    page.wait_for_function("() => document.querySelectorAll('.pending-grant-item').length === 1")
    assert len(fake.calls) == 1


@pytest.mark.parametrize(
    ("status", "body", "text"),
    [
        (409, {"error": {"code": "ACC_004", "message": "x"}}, "이미 결정되었거나 마감이 지난"),
        (403, {"error": {"code": "ACC_003", "message": "x"}}, "상한 · 회수로 더는 허용되지 않는"),
        (
            404,
            {"error": {"code": "NF_001", "message": "x", "details": {"missing": "agent"}}},
            "거절로 정리하세요",
        ),
    ],
)
def test_known_failures_show_note_and_refresh(ui, status, body, text):
    page, fake, width = ui
    fake.failure = ("POST", status, body)
    previous = fake.gets
    cards(page).first.get_by_role("button", name="승인").click()
    page.get_by_text(text, exact=False).wait_for()
    wait_for_get(page, fake, previous)
    # ACC_004 만 서버가 닫는다 — ACC_003 · 삭제된 에이전트 대기는 목록에 남는다
    expect(cards(page)).to_have_count(1 if status == 409 else 2)
    if status == 409:
        shot(page, width, "conflict")


def wait_for_get(page, fake: Fake, previous: int) -> None:
    for _ in range(200):
        if fake.gets > previous:
            return
        page.wait_for_timeout(25)
    raise AssertionError("목록 재조회가 오지 않았다")


def test_buttons_stay_disabled_until_list_refresh_finishes(ui):
    page, fake, _ = ui
    fake.get_delay_s = 0.6
    first = cards(page).first
    first.get_by_role("button", name="승인").click()
    page.wait_for_function("() => document.querySelector('.pending-grant-item button').disabled")
    # 승인 응답이 왔어도 재조회가 끝나기 전에는 다시 누를 수 없다
    page.wait_for_timeout(300)
    page.evaluate("document.querySelector('.pending-grant-item button').click()")
    page.wait_for_function("() => document.querySelectorAll('.pending-grant-item').length === 1")
    assert fake.calls == [("POST", "rule-a")]


def test_card_in_flight_blocks_table_buttons_of_same_rule(ui):
    page, fake, _ = ui
    page.select_option("#access-agent", "helper")
    row = page.locator("#access-rules tbody tr", has_text="api-rule-a").first
    row.wait_for()
    fake.get_delay_s = 0.6
    cards(page).first.get_by_role("button", name="승인").click()
    page.wait_for_function("() => document.querySelector('.pending-grant-item button').disabled")
    table_button = page.locator("#access-rules tbody tr", has_text="api-rule-a").get_by_role(
        "button", name="거절"
    )
    expect(table_button).to_be_disabled()
    page.evaluate("document.querySelector('#access-rules button.danger').click()")
    page.wait_for_function("() => document.querySelectorAll('.pending-grant-item').length === 1")
    assert fake.calls == [("POST", "rule-a")]


def test_lapsed_pending_rule_shows_expired_without_buttons(ui):
    page, fake, _ = ui
    fake.grants[0]["approve_until"] = time.time() - 5
    page.select_option("#access-agent", "helper")
    row = page.locator("#access-rules tbody tr", has_text="api-rule-a").first
    row.wait_for()
    expect(row.locator(".rule-expired")).to_have_count(1)
    expect(row.locator(".rule-pending")).to_have_count(0)
    expect(row.get_by_role("button")).to_have_count(0)


def test_pending_row_turns_expired_when_its_deadline_passes_with_the_tab_open(ui):
    page, fake, width = ui
    fake.grants[0]["approve_until"] = time.time() + 5
    page.select_option("#access-agent", "helper")
    row = page.locator("#access-rules tbody tr", has_text="api-rule-a").first
    expect(row.get_by_role("button", name="거절")).to_have_count(1)
    # loadAccess 를 다시 부르지 않아도 2초 tick 이 마감 지난 행을 만료로 바꾼다
    expect(row.locator(".rule-expired")).to_have_count(1, timeout=12_000)
    expect(row.get_by_role("button")).to_have_count(0)
    expect(row.locator(".rule-pending")).to_have_count(0)
    shot(page, width, "rules-lapsed")


def test_card_buttons_turn_off_when_its_deadline_passes_while_the_list_fails(ui):
    page, fake, width = ui
    fake.grants[0]["approve_until"] = time.time() + 5
    wait_for_get(page, fake, fake.gets)  # 카드가 새 마감을 받는다
    page.wait_for_timeout(300)
    approve = cards(page).first.get_by_role("button", name="승인")
    expect(approve).to_be_enabled()
    fake.list_failing = True  # 이 동안 목록 성공이 카드를 빼 주지 않는다
    expect(page.locator("#pending-grants-error")).to_contain_text("list down", timeout=6_000)
    expect(approve).to_be_disabled(timeout=12_000)
    expect(cards(page).first.get_by_role("button", name="거절")).to_be_disabled()
    expect(cards(page).first).to_contain_text("마감 지남")
    expect(cards(page).nth(1).get_by_role("button", name="승인")).to_be_enabled()
    shot(page, width, "card-lapsed")


def test_network_failure_keeps_card_and_shows_error(ui):
    page, fake, _ = ui
    fake.drop_network = True
    cards(page).first.get_by_role("button", name="승인").click()
    expect(page.locator("#pending-grants-decision-error")).to_be_visible()
    expect(cards(page)).to_have_count(2)
    expect(cards(page).first.get_by_role("button", name="승인")).to_be_enabled()


def test_decision_error_survives_list_refresh_until_next_decision(ui):
    page, fake, width = ui
    fake.drop_network = True
    cards(page).first.get_by_role("button", name="승인").click()
    error = page.locator("#pending-grants-decision-error")
    expect(error).to_be_visible()
    # 어느 부여의 실패인지 — 대상과 rule_id
    expect(error).to_contain_text("api-rule-a.example.com (rule-a)")
    message = error.text_content()
    previous = fake.gets
    wait_for_get(page, fake, previous)  # 다음 2초 tick 의 목록 조회가 성공한다
    page.wait_for_timeout(500)  # 그 응답을 화면이 반영할 시간
    expect(error).to_have_text(message)
    expect(error).to_be_visible()
    shot(page, width, "decision-error")
    # 다음 결정 시도가 지운다
    fake.drop_network = False
    cards(page).first.get_by_role("button", name="승인").click()
    expect(cards(page)).to_have_count(1)
    expect(error).to_be_hidden()


def test_dismiss_clears_the_decision_error(ui):
    page, fake, _ = ui
    fake.drop_network = True
    cards(page).first.get_by_role("button", name="거절").click()
    error = page.locator("#pending-grants-decision-error")
    expect(error).to_be_visible()
    error.get_by_role("button", name="닫기").click()
    expect(error).to_be_hidden()
    expect(page.locator("#pending-grants-decision-error-text")).to_have_text("")


@pytest.fixture
def two_agents(browser):  # noqa: F811
    fake = Fake()
    fake.agents = ["helper", "other"]
    allow = {**grant("rule-o", agent="other"), "effect": "allow", "approve_until": None}
    fake.extra_rules["other"] = [allow]
    context, page, errors = open_page(browser, fake, 1440)
    page.click("#tabs button[data-tab=access]")
    expect(page.locator("#access-agent option[value=other]")).to_have_count(1)
    yield page, fake
    fake.release()
    context.close()
    assert errors == []


def wait_for_held(page, fake: Fake) -> None:
    for _ in range(200):
        if fake.held:
            return
        page.wait_for_timeout(25)
    raise AssertionError("권한 조회가 오지 않았다")


def test_late_access_response_does_not_draw_another_agents_table(two_agents):
    page, fake = two_agents
    fake.hold_agents = {"helper"}
    page.select_option("#access-agent", "other")
    page.select_option("#access-agent", "helper")
    wait_for_held(page, fake)
    page.select_option("#access-agent", "other")
    rows = page.locator("#access-rules tbody tr")
    expect(rows).to_have_count(1)
    expect(rows.first).to_contain_text("api-rule-o")
    fake.release()  # helper 의 늦은 응답
    page.wait_for_timeout(500)
    expect(rows).to_have_count(1)
    expect(rows.first).to_contain_text("api-rule-o")
    expect(page.locator("#access-rules button[data-rule-id]")).to_have_count(0)


def test_an_earlier_answer_for_the_same_agent_is_dropped(two_agents):
    page, fake = two_agents
    page.select_option("#access-agent", "helper")
    rows = page.locator("#access-rules tbody tr")
    expect(rows).to_have_count(2)
    fake.hold_agents = {"helper"}
    page.click("#access-form button[type=submit]")  # 앞선 조회 — 규칙 둘을 든 채 붙잡힌다
    wait_for_held(page, fake)
    fake.hold_agents = set()
    fake.grants = fake.grants[1:]
    page.click("#access-form button[type=submit]")  # 뒤 조회 — 규칙 하나
    expect(rows).to_have_count(1)
    fake.release()  # 앞선 조회가 늦게 온다
    page.wait_for_timeout(500)
    expect(rows).to_have_count(1)
    expect(rows.first).to_contain_text("api-rule-b")


def reconnect_with_token(page, fake: Fake) -> None:
    graphs = fake.hits.count("/v1/graphs")
    page.evaluate("document.querySelector('#token-auth').open = true")
    page.fill("#token", "operator-token")
    page.evaluate("document.querySelector('#auth').requestSubmit()")
    for _ in range(200):
        if fake.hits.count("/v1/graphs") > graphs:
            return
        page.wait_for_timeout(25)
    raise AssertionError("새 연결이 graphs 를 부르지 않았다")


@pytest.mark.parametrize(
    "failure", [None, {"error": {"code": "INTERNAL_001", "message": "late-x"}}]
)
def test_an_answer_from_the_previous_connection_is_dropped(two_agents, failure):
    page, fake = two_agents
    page.select_option("#access-agent", "helper")
    rows = page.locator("#access-rules tbody tr")
    expect(rows).to_have_count(2)
    fake.hold_agents = {"helper"}
    page.click("#access-form button[type=submit]")
    wait_for_held(page, fake)
    reconnect_with_token(page, fake)
    expect(rows).to_have_count(0)  # 앞 연결의 규칙 표 · 승인 버튼은 새 연결 아래 남지 않는다
    page.wait_for_function("() => document.querySelector('#health').textContent === '연결됨'")
    fake.release(failure)  # 앞 연결의 늦은 응답 · 실패
    page.wait_for_timeout(500)
    expect(rows).to_have_count(0)
    expect(page.locator("#access-rules button[data-rule-id]")).to_have_count(0)
    expect(page.locator("#status")).not_to_contain_text("late-x")


def test_switching_agent_clears_the_previous_table(two_agents):
    page, fake = two_agents
    page.select_option("#access-agent", "other")
    page.select_option("#access-agent", "helper")
    rows = page.locator("#access-rules tbody tr")
    expect(rows).to_have_count(2)
    fake.hold_agents = {"other"}
    page.select_option("#access-agent", "other")
    wait_for_held(page, fake)
    expect(rows).to_have_count(0)  # 응답 전에도 helper 의 승인 버튼이 남지 않는다
    fake.release()
    expect(rows).to_have_count(1)


def test_rules_table_marks_pending_and_offers_reject(ui):
    page, fake, width = ui
    page.select_option("#access-agent", "helper")
    row = page.locator("#access-rules tbody tr", has_text="api-rule-a").first
    row.wait_for()
    expect(row.locator(".rule-pending")).to_have_text("대기")
    expect(row.locator(".rule-active")).to_have_count(0)
    row.get_by_role("button", name="거절").click()
    page.wait_for_function("() => document.querySelectorAll('.pending-grant-item').length === 1")
    assert fake.calls == [("DELETE", "rule-a")]
    # 카드가 먼저 갱신되고 규칙 표는 loadAccess 를 따로 기다린다
    expect(page.locator("#access-rules tbody tr", has_text="api-rule-a")).to_have_count(0)
    shot(page, width, "rules-table")


def test_no_requests_without_session(ui):
    page, fake, _ = ui
    page.click("#logout")
    page.wait_for_function("() => document.querySelector('#health').textContent === '로그아웃됨'")
    expect(cards(page)).to_have_count(0)
    previous = fake.gets
    page.wait_for_timeout(2600)
    assert fake.gets == previous


def test_user_account_sees_no_panel_and_sends_no_request(browser):  # noqa: F811
    fake = Fake(role="user")
    context, page, errors = open_page(browser, fake, 1440, "로그인됨 (일반 사용자)")
    page.wait_for_timeout(2600)
    assert fake.gets == 0
    assert "/v1/access/pending-grants" not in fake.hits
    expect(page.locator("#pending-grants")).not_to_be_visible()
    context.close()
    assert errors == []
