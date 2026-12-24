"""카탈로그의 다섯 모듈 목록과 경고를 실제 UI 파일로 확인한다 (#1184)."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from aaestro.catalog import MODULE_TYPES
from aaestro.ui import UI_ROOT
from tests.e2e.test_stack import requires_docker
from tests.e2e.test_ui_browser import browser  # noqa: F401 — 브라우저 fixture 재사용

pytestmark = [pytest.mark.e2e, requires_docker]
ORIGIN = "http://ui.test"
XSS = "<img src=x onerror=window.__xss=1>"


class Fake:
    def __init__(self, role: str, empty: bool = False, failing: bool = False):
        self.role = role
        self.empty = empty
        self.failing = failing
        self.modules_seen: list[str] = []

    def handle(self, route):
        path = route.request.url.split(ORIGIN, 1)[1].split("?", 1)[0]

        def answer(payload, status=200):
            route.fulfill(status=status, body=json.dumps(payload), content_type="application/json")

        if path == "/v1/login":
            return answer({"enabled": True, "user": "viewer", "role": self.role})
        if path == "/v1/health":
            return answer({"status": "ok"})
        if path.startswith("/v1/modules/"):
            module_type = path.removeprefix("/v1/modules/")
            self.modules_seen.append(module_type)
            if module_type == "decisionsets" and self.failing:
                return answer({"error": {"code": "INTERNAL_001", "message": "catalog failed"}}, 500)
            if module_type not in MODULE_TYPES:
                return answer({"detail": "unhandled"}, 404)
            items = [{"name": f"{module_type}-one", "versions": ["0.1.0"]}]
            if module_type == "skillpacks":
                items.append({"name": XSS, "versions": ["0.2.0"]})
            if self.empty and module_type in ("skillpacks", "decisionsets"):
                items = []
            warnings = (
                [f"skillpacks/{XSS}@0.2.0: {XSS}"]
                if module_type == "skillpacks" and not self.empty
                else []
            )
            return answer({"items": items, "problems": [], "warnings": warnings})
        if path in ("/v1/agents", "/v1/graphs", "/v1/groups", "/v1/deployments"):
            return answer({"items": [], "problems": []})
        if path == "/v1/runs":
            return answer([])
        if path == "/v1/tasks":
            return answer({"tasks": [], "unreachable": [], "agentd_outdated": [], "skipped": []})
        return answer({"detail": "unhandled"}, 404)


def static(source, content_type):
    return lambda route: route.fulfill(body=source, content_type=content_type)


@pytest.fixture(params=[1440, 390])
def ui(browser, request):  # noqa: F811
    width = request.param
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
    yield page, width, errors
    context.close()
    assert errors == []


def open_catalog(page, fake):
    page.route(f"{ORIGIN}/v1/**", fake.handle)
    page.goto(f"{ORIGIN}/ui/")
    page.wait_for_function("() => document.querySelector('#catalog-modules li') !== null")


def shot(page, width: int, role: str, state: str) -> None:
    if folder := os.environ.get("AAESTRO_E2E_SCREENSHOTS"):
        Path(folder).mkdir(parents=True, exist_ok=True)
        page.screenshot(
            path=str(Path(folder) / f"catalog-{role}-{width}-{state}.png"), full_page=True
        )


@pytest.mark.parametrize("role", ["operator", "user"])
def test_catalog_lists_all_modules_and_escapes_warnings_for_both_roles(ui, role):
    page, width, errors = ui
    fake = Fake(role)
    open_catalog(page, fake)

    labels = page.locator("#catalog-modules li").all_inner_texts()
    assert len(labels) == len(MODULE_TYPES) + 1
    for module_type in MODULE_TYPES:
        assert f"{module_type}/{module_type}-one @ 0.1.0" in labels
    assert f"skillpacks/{XSS} @ 0.2.0" in labels
    assert set(fake.modules_seen) == set(MODULE_TYPES)
    warning = f"경고 — skillpacks/{XSS}@0.2.0: {XSS}"
    assert page.locator("#catalog-problems li").all_inner_texts() == [warning]
    assert page.locator("#catalog-problems li").first.get_attribute("class") == "warning"
    assert page.evaluate("window.__xss") is None
    assert page.locator("#catalog-modules img, #catalog-problems img").count() == 0
    assert not errors
    shot(page, width, role, "listed")


@pytest.mark.parametrize("role", ["operator", "user"])
def test_catalog_keeps_other_modules_when_two_types_are_empty(ui, role):
    page, width, errors = ui
    fake = Fake(role, empty=True)
    open_catalog(page, fake)

    labels = page.locator("#catalog-modules li").all_inner_texts()
    assert len(labels) == 3
    assert all(
        f"{module_type}/{module_type}-one @ 0.1.0" in labels for module_type in MODULE_TYPES[:3]
    )
    assert set(fake.modules_seen) == set(MODULE_TYPES)
    assert not errors
    shot(page, width, role, "empty")


def test_catalog_uses_existing_failure_path_when_one_module_fails(ui):
    page, _, errors = ui
    fake = Fake("operator", failing=True)
    page.route(f"{ORIGIN}/v1/**", fake.handle)
    page.goto(f"{ORIGIN}/ui/")
    page.wait_for_function("() => document.querySelector('#health').textContent === '연결 실패'")

    assert set(fake.modules_seen) == set(MODULE_TYPES)
    assert "INTERNAL_001: catalog failed" in page.locator("#status").inner_text()
    assert page.locator("#catalog-modules li").count() == 0
    assert not errors
