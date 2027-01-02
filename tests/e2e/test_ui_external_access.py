"""외부 접속 대상의 실제 연결 이름 표시를 실제 브라우저와 가짜 API 로 검증한다 (#1303)."""

from __future__ import annotations

import json

import pytest
from playwright.sync_api import expect

from aaestro.core.manifest import AgentManifest
from aaestro.ui import UI_ROOT
from tests.e2e.test_stack import requires_docker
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


def manifest() -> AgentManifest:
    servers = [{"name": "wide", "transport": "streamable-http", "url": "https://ｅvil.example/mcp"}]
    document = make_manifest().model_dump(mode="json", by_alias=True, exclude_none=True)
    document["spec"]["mcp"] = {"servers": servers}
    return AgentManifest.model_validate(document)


@pytest.fixture
def page(browser):  # noqa: F811
    agent = manifest()
    access = {"state": "pending", "targets": TARGETS, "fingerprint": "f"}
    item = {
        "name": agent.name,
        "version": agent.metadata.version,
        "group": None,
        "description": "",
        "display_name": None,
        "model": {"provider": "anthropic", "name": "m"},
        # 목록은 오래됐다 — 상세와 편집기는 단건을 그때 읽는다
        "external_access": {**access, "targets": []},
    }
    answers = {
        "/v1/health": {"status": "ok"},
        "/v1/agents": {"items": [item], "problems": []},
        f"/v1/agents/{agent.name}": agent.model_dump(mode="json", by_alias=True),
        f"/v1/agents/{agent.name}/external-access": access,
        "/v1/validate": {"ok": True, "findings": []},
        "/v1/external-access": {"items": [{"agent": agent.name, "owner": "alice", **access}]},
        "/v1/runs": [],
    }

    def answer(route):
        path = route.request.url.removeprefix(ORIGIN).split("?", 1)[0]
        body = answers.get(path, {"items": [], "problems": [], "warnings": []})
        route.fulfill(body=json.dumps(body), content_type="application/json")

    context = browser.new_context()
    page = context.new_page()
    page.set_default_timeout(15_000)
    for name, content_type in (
        ("", "text/html"),
        ("app.js", "text/javascript"),
        ("client.js", "text/javascript"),
        ("app.css", "text/css"),
    ):
        source = (UI_ROOT / (name or "index.html")).read_text(encoding="utf-8")
        page.route(f"{ORIGIN}/ui/{name}", static(source, content_type))
    page.route(f"{ORIGIN}/v1/**", answer)
    page.goto(f"{ORIGIN}/ui/")
    page.fill("#token", "t")
    page.click("#auth button[type=submit]")
    expect(page.locator("#catalog-agents li")).to_have_count(1)
    page.answers, page.access_path = answers, f"/v1/agents/{agent.name}/external-access"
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
    written = items.nth(3).locator(".target-written").bounding_box()
    actual = items.nth(3).locator(".target-actual").bounding_box()
    assert actual["y"] >= written["y"] + written["height"] - 1


def test_declaration_views_read_the_current_names_not_the_loaded_list(page):
    page.click("#catalog-agents li")
    expect(page.locator("#catalog-detail-names .target-written")).to_have_text(RENAMED)
    expect(page.locator("#catalog-detail-names .target-actual")).to_have_text(ACTUAL)

    page.click("#tabs button[data-tab=agent]")
    page.click("#agent-load")
    expect(page.locator("#agent-hidden-names .target-written")).to_have_text(RENAMED)
    expect(page.locator("#agent-hidden-names .target-actual")).to_have_text(ACTUAL)

    # 저장한 뒤에는 그때의 이름으로 다시 그린다
    page.answers[page.access_path] = {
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
    page.click("#agent-form button[type=submit]")
    expect(page.locator("#agent-hidden-names .target-actual")).to_have_text(["실제 연결a.example"])

    page.click("#agent-new")
    expect(page.locator("#agent-hidden-names li")).to_have_count(0)
