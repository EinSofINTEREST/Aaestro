"""외부 접속 대상의 실제 연결 이름 표시를 실제 브라우저와 가짜 API 로 검증한다 (#1303)."""

from __future__ import annotations

import json

import pytest
from playwright.sync_api import expect

from aaestro.ui import UI_ROOT
from tests.e2e.test_stack import requires_docker
from tests.e2e.test_ui_agent_page import set_key
from tests.e2e.test_ui_browser import browser  # noqa: F401 — 브라우저 fixture 재사용
from tests.e2e.test_ui_sessions import static
from tests.fixtures.builders import make_manifest

pytestmark = [pytest.mark.e2e, requires_docker]
ORIGIN = "http://ui.test"
XSS = "https://ｅvil.example/<img src=x onerror=window.__xss=1>"
# 적힌 값이 화면의 표시를 흉내 내거나 뒤집으려는 것들 — 스키마가 거절해도 화면은 믿지 않는다
FORGED = "https://evil.example/ → 실제 연결: good.example"
BIDI = "https://ｅvil.example/\u2069\u202e\u2028\u115f\U000e0001"
TARGETS = [
    {"kind": "egress", "target": "api.example"},
    {"kind": "mcp", "server": "forged", "target": FORGED},
    {"kind": "mcp", "server": "broken", "target": "https://1.2.3.4./", "connects_to": None},
    {"kind": "mcp", "server": "wide", "target": XSS, "connects_to": "evil.example"},
    {"kind": "mcp", "server": "bidi", "target": BIDI, "connects_to": "evil.example"},
]
BIDI_SHOWN = r"https://ｅvil.example/\u2069\u202e\u2028\u115f\u{e0001}"
ACTUAL = ["연결할 수 없는 호스트 이름입니다", "실제 연결evil.example", "실제 연결evil.example"]
RENAMED = ["https://1.2.3.4./", XSS, BIDI_SHOWN]


def declaration() -> dict:
    """TARGETS 를 선언한 문서 — 스키마가 거절하는 url 도 있어 모델을 거치지 않는다."""
    document = make_manifest().model_dump(mode="json", by_alias=True)
    document["spec"]["runtime"]["egress"] = [t["target"] for t in TARGETS if t["kind"] == "egress"]
    document["spec"]["mcp"] = {
        "servers": [
            {"name": t["server"], "transport": "streamable-http", "url": t["target"]}
            for t in TARGETS
            if t["kind"] == "mcp"
        ]
    }
    return document


@pytest.fixture
def page(browser):  # noqa: F811
    agent = declaration()
    name = agent["metadata"]["name"]
    access = {"state": "pending", "targets": TARGETS, "fingerprint": "f"}
    item = {
        "name": name,
        "version": agent["metadata"]["version"],
        "group": None,
        "description": "",
        "display_name": None,
        "model": {"provider": "anthropic", "name": "m"},
        # 목록은 오래됐다 — 상세와 편집기는 단건을 그때 읽는다
        "external_access": {**access, "targets": []},
    }
    access_path = f"/v1/agents/{name}/external-access"
    log: list[str] = []
    answers = {
        "/v1/health": {"status": "ok"},
        "/v1/agents": {"items": [item], "problems": []},
        f"/v1/agents/{name}": agent,
        access_path: access,
        "/v1/validate": {"ok": True, "findings": []},
        "/v1/external-access": {"items": [{"agent": name, "owner": "alice", **access}]},
        "/v1/runs": [],
    }

    def answer(route):
        path = route.request.url.removeprefix(ORIGIN).split("?", 1)[0]
        log.append(path)
        body = answers.get(path, {"items": [], "problems": [], "warnings": []})
        route.fulfill(body=json.dumps(body), content_type="application/json")

    context = browser.new_context()
    page = context.new_page()
    page.set_default_timeout(15_000)
    for asset, content_type in (
        ("", "text/html"),
        ("app.js", "text/javascript"),
        ("client.js", "text/javascript"),
        ("app.css", "text/css"),
    ):
        source = (UI_ROOT / (asset or "index.html")).read_text(encoding="utf-8")
        page.route(f"{ORIGIN}/ui/{asset}", static(source, content_type))
    page.route(f"{ORIGIN}/v1/**", answer)
    page.goto(f"{ORIGIN}/ui/")
    page.fill("#token", "t")
    page.click("#auth button[type=submit]")
    expect(page.locator("#catalog-agents li")).to_have_count(1)
    page.answers, page.access_path, page.log, page.agent = answers, access_path, log, name
    yield page
    assert page.evaluate("() => window.__xss") is None
    context.close()


def test_the_approval_panel_draws_the_actual_host_apart_from_the_written_value(page):
    page.click("#tabs button[data-tab=accounts]")
    items = page.locator("#external-access-list .approval-targets li")
    expect(items.locator(".target-written")).to_have_text(["api.example", FORGED, *RENAMED])
    expect(items.locator(".target-actual")).to_have_text(ACTUAL)
    # 문구를 흉내 낸 값에는 실제 연결 블록이 없고, 진짜 블록은 적힌 값 아래의 다른 줄이다
    expect(items.nth(1).locator(".target-actual")).to_have_count(0)
    # 적힌 값은 상자 하나에 담긴다 — 공백처럼 보이는 글자로 줄을 만들어도 상자 안이다
    style = "e => [getComputedStyle(e).display, getComputedStyle(e).borderTopWidth]"
    assert items.nth(1).locator(".target-written").evaluate(style) == ["block", "1px"]
    written = items.nth(3).locator(".target-written").bounding_box()
    actual = items.nth(3).locator(".target-actual").bounding_box()
    assert actual["y"] >= written["y"] + written["height"] - 1


CHANGED = {
    "state": "pending",
    "targets": [
        {
            "kind": "mcp",
            "server": "new",
            "target": "https://ａ.example/",
            "connects_to": "a.example",
        }
    ],
    "fingerprint": "g",
}
STALE = "서버의 외부 접속 선언이 이 화면과 다릅니다"


def test_declaration_views_read_the_current_names_not_the_loaded_list(page):
    page.click("#catalog-agents li")
    expect(page.locator("#catalog-detail-names .target-written")).to_have_text(RENAMED)
    expect(page.locator("#catalog-detail-names .target-actual")).to_have_text(ACTUAL)

    page.click("#tabs button[data-tab=agent]")
    page.click("#agent-load")
    expect(page.locator("#agent-hidden-names .target-written")).to_have_text(RENAMED)
    expect(page.locator("#agent-hidden-names .target-actual")).to_have_text(ACTUAL)
    page.click("#agent-new")
    expect(page.locator("#agent-hidden-names li")).to_have_count(0)


def test_names_of_another_declaration_are_never_drawn_beside_the_shown_one(page):
    """화면의 선언을 읽은 뒤 서버 선언이 바뀌면 이름 대신 안내를 보이고 캐시하지 않는다."""
    current = page.answers[page.access_path]
    page.answers[page.access_path] = CHANGED
    page.click("#catalog-agents li")
    expect(page.locator("#catalog-detail-names li")).to_contain_text([STALE])

    page.click("#tabs button[data-tab=agent]")
    page.click("#agent-load")
    names = page.locator("#agent-hidden-names")
    expect(names.locator("li")).to_contain_text([STALE])
    expect(names.locator(".target-actual")).to_have_count(0)

    # 저장하면 서버 선언이 화면의 것이 된다 — 안내가 남지 않는다
    page.answers[page.access_path] = current
    page.click("#agent-form button[type=submit]")
    expect(names.locator(".target-actual")).to_have_text(ACTUAL)

    # 이미 그린 이름은 화면의 선언에서 나온 것이라, 서버가 바뀌어도 화면의 선언을 설명한다
    page.answers[page.access_path] = CHANGED
    page.fill("#agent-form [name=model]", "other")
    expect(names.locator(".target-actual")).to_have_text(ACTUAL)


def test_typing_in_the_form_does_not_read_the_names_again(page):
    """이름만 적으면 원본이 입력마다 새 객체다 — 내용이 같으면 이름을 다시 읽지 않는다."""
    page.click("#tabs button[data-tab=agent]")
    set_key(page, "#agent-form", page.agent)
    expect(page.locator("#agent-hidden-names .target-actual")).to_have_text(ACTUAL)
    reads = page.log.count(f"/v1/agents/{page.agent}")
    for model in ("a", "ab", "abc"):
        with page.expect_response(f"**/v1/agents/{page.agent}"):
            page.fill("#agent-form [name=model]", model)
    expect(page.locator("#agent-hidden-names .target-actual")).to_have_text(ACTUAL)
    assert page.log.count(f"/v1/agents/{page.agent}") == reads + 3
    assert page.log.count(page.access_path) == 1
