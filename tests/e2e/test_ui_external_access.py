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
TARGETS = [
    {"kind": "egress", "target": "api.example"},
    {"kind": "mcp", "server": "broken", "target": "https://a..b/mcp", "connects_to": None},
    {"kind": "mcp", "server": "wide", "target": XSS, "connects_to": "evil.example"},
]
BROKEN = (
    "mcp · broken · https://a..b/mcp"
    " — 연결할 수 없는 호스트 이름입니다 (ASCII 이름으로 바꿀 수 없음)"
)
WIDE = f"mcp · wide · {XSS} → 실제 연결: evil.example"


def manifest() -> AgentManifest:
    servers = [
        {"name": t["server"], "transport": "streamable-http", "url": t["target"]}
        for t in TARGETS
        if "server" in t
    ]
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
        "external_access": access,
    }
    answers = {
        "/v1/health": {"status": "ok"},
        "/v1/agents": {"items": [item], "problems": []},
        f"/v1/agents/{agent.name}": agent.model_dump(mode="json", by_alias=True),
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
    yield page
    assert page.evaluate("() => window.__xss") is None
    context.close()


def test_the_approval_panel_shows_every_target_and_the_actual_host(page):
    page.click("#tabs button[data-tab=accounts]")
    expect(page.locator("#external-access-list .approval-targets li")).to_have_text(
        ["egress · api.example", BROKEN, WIDE]
    )


def test_declaration_views_list_only_the_hosts_written_differently(page):
    page.click("#catalog-agents li")
    expect(page.locator("#catalog-detail-names li")).to_have_text([BROKEN, WIDE])

    page.click("#tabs button[data-tab=agent]")
    page.click("#agent-load")
    expect(page.locator("#agent-hidden-names li")).to_have_text([BROKEN, WIDE])
    page.click("#agent-new")
    expect(page.locator("#agent-hidden-names li")).to_have_count(0)
