"""The whole agent editor page against a fake control plane (#377).

실제 index.html + app.js + client.js 를 `page.route` 로 서빙하고 `/v1/**` 를 가짜 서버로
답한다 — 스택 없이 페이지의 DOM 경로(불러오기 · 저장 · 삭제 · 카탈로그 재채움)를 실행한다.
가짜 서버는 GET 에 `AgentManifest` 의 실제 직렬화(별칭 키 — apiVersion · as)를, PUT 에 같은 스키마
검증을 쓴다.
"""

from __future__ import annotations

import copy
import json
import os
import re
from pathlib import Path

import pytest
from pydantic import ValidationError

from aaestro.core.manifest import AgentManifest
from aaestro.deploy import external_targets, shown_targets
from aaestro.ui import UI_ROOT
from tests.e2e.test_stack import requires_docker
from tests.e2e.test_ui_browser import browser  # noqa: F401 — 같은 브라우저 fixture

pytestmark = [pytest.mark.e2e, requires_docker]
ORIGIN = "http://ui.test"


def decl(
    name,
    *,
    group=None,
    promptset="promptsets/researcher@0.1.0",
    skillsets=(),
    memory=None,
    hidden=False,
    a2a=None,
):
    d = {
        "apiVersion": "aaestro/v1",
        "kind": "Agent",
        "metadata": {"name": name, "version": "0.2.0", "description": "before"},
        "spec": {
            "model": {"provider": "anthropic", "name": "claude-sonnet-5"},
            "promptset": {"ref": promptset},
            "skillsets": [{"ref": r} for r in skillsets],
            "runtime": {"env_allowlist": ["ANTHROPIC_API_KEY"]},
        },
    }
    if group:
        d["metadata"]["group"] = group
    if memory is not None:
        d["spec"]["memory"] = {"spaces": memory}
    if a2a is not None:
        d["spec"]["a2a"] = a2a
    if hidden:
        d["spec"]["model"].update(
            {
                "max_tokens": 4096,
                "effort": "high",
                "fallbacks": [
                    {"provider": "anthropic", "name": "claude-haiku-4-5", "on": ["rate_limit"]}
                ],
            }
        )
        d["spec"]["mcp"] = {
            "servers": [{"name": "fs", "transport": "stdio", "command": ["mcp-server-filesystem"]}]
        }
        d["spec"]["runtime"]["resources"] = {"cpu": "2.0", "memory": "2Gi"}
        d["spec"]["runtime"]["image"] = "aaestro/agent-base:0.1.0"
    return d


def seed():
    return {
        "rich": decl(
            "rich",
            group="research",
            hidden=True,
            skillsets=["skillsets/web-search@0.2.0", "skillsets/summarize@0.1.0"],
            memory=[
                {"ref": "memorysets/agent-longterm@0.2.0", "as": "longterm", "mode": "ro"},
                {"ref": "memorysets/notes@0.1.0", "as": "mynotes"},
            ],
            a2a={"enabled": True, "capabilities": {"streaming": True}},
        ),
        "ghost": decl(
            "ghost",
            group="phantom",
            hidden=True,
            skillsets=["skillsets/web-search@0.2.0", "skillsets/gone@9.9.9"],
            memory=[{"ref": "memorysets/vanished@0.3.0", "as": "old"}],
        ),
        "plain": decl(
            "plain", promptset="promptsets/writer@0.1.0", skillsets=["skillsets/extra@0.1.0"]
        ),
        "min": decl("min"),
        "zz-last": decl("zz-last"),
    }


MODULES = {
    "skillsets": [("web-search", ["0.2.0"]), ("summarize", ["0.1.0"]), ("extra", ["0.1.0"])],
    "promptsets": [("researcher", ["0.1.0"]), ("writer", ["0.1.0"])],
    "memorysets": [("agent-longterm", ["0.1.0"]), ("notes", ["0.1.0"]), ("m3", ["0.1.0"])],
}


class Fake:
    def __init__(self):
        self.agents = seed()
        self.raw = {}  # name → 서버 모델을 거치지 않은 원시 응답
        self.validates, self.puts, self.posts, self.log = [], [], [], []
        self.fail_put = 0
        self.fail_validate = 0
        self.reloads = 0
        self.materials = {}  # 이름 → 파일. 여기 있는 에이전트만 재료 · 이미지를 답한다 (#1179)
        self.material_writes = []  # (method, name) — PUT · DELETE 기록
        self.image_status = {}  # 이름 → GET /image 가 답할 상태 (기본 built)
        self.fail_get = set()  # GET /v1/agents/<name> 을 500 으로 답할 이름
        self.held = {}  # 경로 → 붙잡아 둔 route (낡은 응답 시험)
        self.hold_paths = set()

    def handle(self, route):
        req = route.request
        path = req.url.split(ORIGIN, 1)[1]
        method = req.method
        self.log.append(f"{method} {path}")
        body = json.loads(req.post_data) if req.post_data else None
        if path in self.hold_paths and method == "GET":
            self.hold_paths.discard(path)
            self.held[path] = route
            return None

        def ok(payload, status=200):
            route.fulfill(
                status=status,
                body="" if payload is None else json.dumps(payload),
                content_type="application/json",
            )

        def err(status, code, message, details=None):
            ok({"error": {"code": code, "message": message, "details": details or {}}}, status)

        if path == "/v1/health":
            return ok({"status": "ok"})
        if path == "/v1/logout":
            return ok(None, 204)
        if path == "/v1/graphs":
            return ok(
                {
                    "items": [
                        {
                            "name": n,
                            "version": "1.0.0",
                            "description": "",
                            "mode": "mission",
                            "goal": "g",
                            "nodes": 1,
                        }
                        for n in ("g-one", "g-two")
                    ],
                    "problems": [],
                }
            )
        if path.startswith("/v1/graphs/"):
            return ok({"spec": {"nodes": []}})
        if path == "/v1/groups":
            return ok(
                {
                    "items": [
                        {"name": n, "description": "", "quotas": {}} for n in ("research", "ops")
                    ],
                    "problems": [],
                }
            )
        m = re.fullmatch(r"/v1/modules/(\w+)", path)
        if m:
            if m.group(1) in ("skillpacks", "decisionsets"):
                return ok({"items": [], "problems": [], "warnings": []})
            if m.group(1) == "memorysets":
                self.reloads += 1
            return ok(
                {
                    "items": [{"name": n, "versions": v} for n, v in MODULES[m.group(1)]],
                    "problems": [],
                }
            )
        if path == "/v1/deployments":
            return ok({"items": []})
        if path == "/v1/runs":
            return ok([])
        if path == "/v1/agents" and method == "GET":
            items = []
            for name, d in self.agents.items():
                items.append(
                    {
                        "name": name,
                        "version": d["metadata"]["version"],
                        "group": d["metadata"].get("group"),
                        "description": "",
                        "model": d["spec"]["model"],
                    }
                )
            return ok({"items": items, "problems": []})
        if path == "/v1/validate":
            self.validates.append(body)
            if self.fail_validate:
                self.fail_validate -= 1
                return err(
                    400, "VAL_002", "forced", {"errors": [{"field": "x", "problem": "forced"}]}
                )
            try:
                for a in body["agents"]:
                    AgentManifest.model_validate(a)
            except ValidationError as e:
                return err(
                    400,
                    "VAL_002",
                    "invalid",
                    {
                        "errors": [
                            {"field": ".".join(map(str, x["loc"])), "problem": x["msg"]}
                            for x in e.errors()
                        ]
                    },
                )
            return ok({"ok": True, "findings": []})
        if method == "POST" and path == "/v1/agents":
            if "name" in body["metadata"]:  # 실제 서버와 같다 — 키는 서버가 발급한다 (#1133)
                return err(400, "VAL_002", "declaration key is issued by the server")
            self.posts.append(body)
            key = f"01fakekey{len(self.posts):017d}"
            doc = {**body, "metadata": {**body["metadata"], "name": key}}
            try:
                AgentManifest.model_validate(doc)
            except ValidationError as e:
                return err(400, "VAL_002", str(e)[:200])
            self.agents[key] = doc
            return ok({"name": key, "path": f"agents/{key}/manifest.yaml"}, 201)
        m = re.fullmatch(r"/v1/agents/([^/]+)", path)
        if m:
            name = m.group(1)
            if method == "GET":
                if name in self.fail_get:
                    return err(500, "INTERNAL_001", "forced")
                if name in self.raw:
                    return ok(self.raw[name])
                if name not in self.agents:
                    return err(404, "NF_001", "no such agent")
                return ok(
                    AgentManifest.model_validate(self.agents[name]).model_dump(
                        mode="json", by_alias=True
                    )
                )
            if method == "PUT":
                self.puts.append((name, body))
                if self.fail_put:
                    self.fail_put -= 1
                    return err(
                        400,
                        "VAL_002",
                        "forced put failure",
                        {"errors": [{"field": "y", "problem": "forced"}]},
                    )
                try:
                    AgentManifest.model_validate(body)
                except ValidationError as e:
                    return err(400, "VAL_002", str(e)[:200])
                self.agents[name] = body
                return ok({"name": name, "path": f"agents/{name}/manifest.yaml"})
            if method == "DELETE":
                self.agents.pop(name, None)
                return ok(None, 204)
        m = re.fullmatch(r"/v1/agents/([^/]+)/external-access", path)
        if m:
            # 원시 응답은 모델을 거치지 못한다 — 외부 접속 대상이 없는 문서만 둔다
            doc = self.agents.get(m.group(1))
            targets = external_targets(AgentManifest.model_validate(doc)) if doc else []
            return ok({"state": "not_required", "targets": shown_targets(targets)})
        m = re.fullmatch(r"/v1/agents/([^/]+)/(image|materials)", path)
        if m:
            name, kind = m.groups()
            if method in ("PUT", "DELETE"):
                self.material_writes.append((method, name))
            if name in self.materials and method == "GET":
                if kind == "image":
                    return ok(
                        {
                            "status": self.image_status.get(name, "built"),
                            "image": f"aaestro/agent-{name}:0.2.0",
                        }
                    )
                return ok({"version": "0.2.0", "files": self.materials[name]})
            if name in self.materials and method == "POST":
                return ok({"status": "building", "image": f"aaestro/agent-{name}:0.2.0"}, 202)
            if name in self.materials:
                return ok({"version": "0.2.0", "files": self.materials[name]})
            return ok({"detail": "Not Found"}, 404)
        return ok({"detail": f"unhandled {method} {path}"}, 404)


def static(src, ctype):
    return lambda route: route.fulfill(body=src, content_type=ctype)


def set_key(page, form, value):
    """키 칸은 readonly 라 칠 수 없다 — 저장이 다른 키를 만나는 경로를 값 주입으로 시험한다."""
    page.evaluate(
        "([form, v]) => { const i = document.querySelector(form + ' [name=name]');"
        " i.value = v; i.dispatchEvent(new Event('input', { bubbles: true })); }",
        [form, value],
    )


class Ui:
    def __init__(self, browser):  # noqa: F811
        self.fake = Fake()
        self.context = browser.new_context()
        self.page = page = self.context.new_page()
        page.set_default_timeout(15_000)
        self.errors = []
        self.answer = ""
        page.on("pageerror", lambda e: self.errors.append(f"pageerror: {e}"))
        page.on(
            "console",
            lambda m: (
                self.errors.append(f"console.{m.type}: {m.text}") if m.type == "error" else None
            ),
        )
        self.refuse_confirm = False
        page.on(
            "dialog",
            lambda d: (
                d.dismiss()
                if self.refuse_confirm
                else d.accept(self.answer)
                if d.type == "prompt"
                else d.accept()
            ),
        )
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
        page.wait_for_function("() => document.querySelectorAll('#catalog-agents li').length > 0")
        page.wait_for_function(
            "() => document.querySelector('select[name=memorysets]').options.length > 0"
        )
        page.click("#tabs button[data-tab=agent]")

    def close(self):
        self.context.close()

    def selects(self, *sels):
        return self.page.evaluate(
            """(sels) => Object.fromEntries(sels.map((s) => { const e = document.querySelector(s);
          return [s, { value: e.value, selectedIndex: e.selectedIndex,
            selected: [...e.selectedOptions].map((o) => o.value),
            options: [...e.options].map((o) => o.textContent) }]; }))""",
            list(sels),
        )

    def form_selects(self):
        return self.selects(
            "select[name=group]",
            "select[name=promptset]",
            "select[name=skillsets]",
            "select[name=memorysets]",
        )

    def load(self, name):
        self.page.evaluate("() => { document.querySelector('#status').textContent = ''; }")
        # 목록에 없는 (원본 그대로 서빙하는) 선언은 옵션으로 얹어 고른다
        self.page.evaluate(
            "(n) => { const s = document.querySelector('#agent-load-select');"
            " if (![...s.options].some((o) => o.value === n)) s.add(new Option(n, n)); }",
            name,
        )
        self.page.select_option("#agent-load-select", name)
        self.page.click("#agent-load")
        self.page.wait_for_function("() => document.querySelector('#status').textContent !== ''")
        return self.page.text_content("#status")

    def save(self):
        """저장을 누르고 끝(성공 뒤 카탈로그 재채움 / 실패 표시)까지 기다린다. 반환: 상태 문구"""
        page, fake = self.page, self.fake
        reloads = fake.reloads
        page.evaluate(
            "() => { document.querySelector('#status').textContent = '';"
            " document.querySelector('#agent-findings').replaceChildren(); }"
        )
        page.click("#agent-form button[type=submit]")
        page.wait_for_function(
            """() => document.querySelector('#status').textContent !== '' ||
          [...document.querySelectorAll('#agent-findings li')]
            .some((li) => li.textContent !== '검증 통과')"""
        )
        text = page.text_content("#status")
        if text.startswith("저장됨"):
            for _ in range(100):
                if fake.reloads > reloads:
                    break
                page.wait_for_timeout(50)
            page.wait_for_timeout(200)
        findings = page.evaluate(
            "() => [...document.querySelectorAll('#agent-findings li')].map((li) => li.textContent)"
        )
        return text, findings

    def delete(self):
        reloads = self.fake.reloads
        self.page.click("#agent-delete")
        for _ in range(100):
            if self.fake.reloads > reloads:
                break
            self.page.wait_for_timeout(50)
        self.page.wait_for_timeout(200)
        return self.page.text_content("#status")


@pytest.fixture
def ui(browser):  # noqa: F811
    ui = Ui(browser)
    yield ui
    ui.close()
    # 404/400 은 새 이름 조회 · 강제 실패 시나리오의 정상 응답이다.
    assert not [e for e in ui.errors if "Failed to load resource" not in e], ui.errors


def norm(doc):
    return AgentManifest.model_validate(doc).model_dump(mode="json", by_alias=True)


def expect(original, **meta):
    expected = copy.deepcopy(original)
    expected["metadata"].update(meta)
    return norm(expected)


def last_put(ui):
    return ui.fake.puts[-1]


def selected(ui):
    return {k: v["selected"] for k, v in ui.form_selects().items()}


def hidden_blocks(body):
    """폼에 없는 선언 — 서버 스키마로 정규화해 기본값과 구별한다."""
    spec = norm(body)["spec"]
    return {
        "mcp": spec["mcp"],
        "fallbacks": spec["model"]["fallbacks"],
        "resources": spec["runtime"]["resources"],
    }


def no_hidden_blocks():
    return hidden_blocks(decl("bare"))


def test_the_first_load_selects_the_first_catalog_option_of_single_selects(ui):
    s = ui.form_selects()

    assert s["select[name=promptset]"]["selected"] == ["promptsets/researcher@0.1.0"]
    assert s["select[name=group]"]["selected"] == [""]
    assert s["select[name=skillsets]"]["selected"] == []


def test_three_saves_in_a_row_keep_the_declaration(ui):
    original = ui.fake.agents["rich"]
    ui.load("rich")
    ui.page.fill("#agent-form [name=description]", "after")
    want = expect(original, version="0.2.1", description="after")

    for _ in range(3):
        text, _findings = ui.save()
        assert text.startswith("저장됨")
        # 매번 PUT 본문이 서버 스키마를 통과하고 원본과 모델 동등이다
        assert norm(last_put(ui)[1]) == want
        assert selected(ui)["select[name=skillsets]"] == [
            "skillsets/web-search@0.2.0",
            "skillsets/summarize@0.1.0",
        ]
    assert len(ui.fake.puts) == 3
    # 저장한 문서가 다음 저장의 원본이다 — 서버를 다시 읽지 않는다 (불러오기 때의 한 번뿐)
    assert ui.fake.log.count("GET /v1/agents/rich") == 1


def test_refs_outside_the_catalog_are_shown_kept_and_dropped_when_deselected(ui):
    original = ui.fake.agents["ghost"]
    ui.load("ghost")

    s = ui.form_selects()
    assert "phantom (카탈로그에 없음)" in s["select[name=group]"]["options"]
    assert s["select[name=group]"]["selected"] == ["phantom"]
    assert "skillsets/gone@9.9.9" in s["select[name=skillsets]"]["selected"]
    ui.save()
    assert norm(last_put(ui)[1]) == expect(original, version="0.2.1")

    # 재채움 뒤에도 남아 있고, 사용자가 풀면 지워진다
    assert selected(ui)["select[name=memorysets]"] == ["memorysets/vanished@0.3.0"]
    ui.page.evaluate(
        """() => {
          const f = document.querySelector('#agent-form');
          [...f.skillsets.options].forEach((o) => {
            o.selected = o.value === 'skillsets/web-search@0.2.0';
          });
          [...f.memorysets.options].forEach((o) => { o.selected = false; });
          f.group.value = '';
        }"""
    )
    ui.save()
    body = last_put(ui)[1]
    assert "group" not in body["metadata"] or body["metadata"]["group"] is None
    assert [s["ref"] for s in body["spec"]["skillsets"]] == ["skillsets/web-search@0.2.0"]
    assert not body["spec"].get("memory", {}).get("spaces")
    norm(body)


def test_loading_b_after_a_leaves_nothing_of_a(ui):
    original = ui.fake.agents["plain"]
    ui.load("rich")
    ui.load("ghost")
    ui.load("plain")

    s = ui.form_selects()
    assert all("카탈로그에 없음" not in o for v in s.values() for o in v["options"])
    ui.save()
    body = last_put(ui)[1]
    assert norm(body) == expect(original, version="0.2.1")
    assert hidden_blocks(body) == no_hidden_blocks()


def test_a_new_name_does_not_copy_the_hidden_declaration(ui):
    ui.load("rich")
    set_key(ui.page, "#agent-form", "brand-new")

    ui.save()

    name, body = last_put(ui)
    assert name == "brand-new"
    assert hidden_blocks(body) == no_hidden_blocks()
    norm(body)


def test_validating_with_an_empty_name_sends_a_named_draft(ui):
    ui.load("rich")
    set_key(ui.page, "#agent-form", "")
    ui.page.click("#agent-validate")
    ui.page.wait_for_selector("#agent-findings li")

    assert ui.fake.validates[-1]["agents"][0]["metadata"].get("name")
    assert ui.page.inner_text("#agent-findings") == "검증 통과"


def test_a_double_submit_on_a_new_declaration_posts_once(ui):
    ui.load("rich")
    set_key(ui.page, "#agent-form", "")
    ui.page.evaluate(
        "() => { const f = document.querySelector('#agent-form');"
        " f.requestSubmit(); f.requestSubmit(); }"
    )
    ui.page.wait_for_function(
        "() => document.querySelector('#status').textContent.startsWith('저장됨')"
    )
    ui.page.wait_for_timeout(500)

    assert len(ui.fake.posts) == 1


def test_an_empty_name_creates_with_a_server_issued_key_and_the_next_save_updates(ui):
    ui.load("rich")
    set_key(ui.page, "#agent-form", "")

    ui.save()

    assert len(ui.fake.posts) == 1 and "name" not in ui.fake.posts[0]["metadata"]
    key = ui.page.input_value("#agent-form [name=name]")
    assert key.startswith("01fakekey") and ui.fake.puts == []

    ui.save()

    assert [n for n, _ in ui.fake.puts] == [key] and len(ui.fake.posts) == 1


def test_new_button_clears_the_key_so_the_next_save_creates_with_a_display_name(ui):
    ui.load("rich")
    ui.page.click("#agent-new")
    assert ui.page.input_value("#agent-form [name=name]") == ""
    ui.page.fill("#agent-form [name=display_name]", "Twin One")
    ui.page.fill("#agent-form [name=version]", "0.1.0")

    ui.save()

    assert len(ui.fake.posts) == 1, ui.page.inner_text("#agent-findings")
    assert ui.fake.puts == []
    assert ui.fake.posts[0]["metadata"]["display_name"] == "Twin One"


def test_new_button_also_empties_the_materials_form_and_image_status(ui):
    ui.load("rich")
    ui.page.click("#material-add")
    ui.page.fill("#agent-materials [name=material_path]", "src/agent.py")
    ui.page.evaluate("() => { document.querySelector('#image-status').textContent = 'built — x'; }")

    ui.page.click("#agent-new")

    assert ui.page.locator("#agent-materials tbody tr").count() == 0
    assert "built" not in ui.page.inner_text("#image-status")
    assert not ui.page.is_visible("#image-log")


def test_the_display_name_is_a_form_field_not_a_hidden_declaration(ui):
    ui.fake.agents["min"]["metadata"]["display_name"] = "Min Agent"

    ui.load("min")

    assert ui.page.input_value("#agent-form [name=display_name]") == "Min Agent"
    assert ui.page.evaluate("() => document.querySelector('#agent-hidden').hidden")


def test_deleting_another_name_keeps_the_loaded_declaration(ui):
    original = ui.fake.agents["rich"]
    ui.load("rich")
    set_key(ui.page, "#agent-form", "plain")
    ui.delete()
    set_key(ui.page, "#agent-form", "rich")

    ui.save()

    assert norm(last_put(ui)[1]) == expect(original, version="0.2.1")
    # 다른 이름을 지웠으므로 쥐고 있던 원본을 그대로 쓴다
    assert ui.fake.log.count("GET /v1/agents/rich") == 1


def test_deleting_the_loaded_name_drops_it(ui):
    ui.load("rich")
    ui.delete()
    # 같은 이름이 서버에도 없으므로 폼 값만으로 조립된다
    ui.save()

    assert hidden_blocks(last_put(ui)[1]) == no_hidden_blocks()


def test_saving_an_existing_name_without_loading_patches_the_server_declaration(ui):
    original = ui.fake.agents["rich"]
    set_key(ui.page, "#agent-form", "rich")
    ui.page.fill("#agent-form [name=version]", "0.2.1")
    ui.page.evaluate("() => { document.querySelector('#agent-form').group.value = 'research'; }")

    ui.save()

    body = last_put(ui)[1]
    assert hidden_blocks(body) == hidden_blocks(original)
    norm(body)
    # 저장한 문서가 다음 저장의 원본이다 — 서버를 다시 읽지 않는다 (미리보기 조회 1 + 첫 저장 1)
    ui.save()
    assert ui.fake.log.count("GET /v1/agents/rich") == 2
    assert hidden_blocks(last_put(ui)[1]) == hidden_blocks(original)


def test_another_loaded_agent_does_not_become_the_base_of_an_existing_name(ui):
    original = ui.fake.agents["rich"]
    ui.load("plain")
    set_key(ui.page, "#agent-form", "rich")

    ui.save()

    assert hidden_blocks(last_put(ui)[1]) == hidden_blocks(original)


def test_a_failed_save_does_not_poison_the_retry(ui):
    original = ui.fake.agents["rich"]
    ui.load("rich")
    ui.page.fill("#agent-form [name=description]", "first")
    ui.fake.fail_put = 1
    ui.save()
    ui.fake.fail_validate = 1
    ui.save()
    ui.page.fill("#agent-form [name=description]", "second")

    text, _ = ui.save()

    assert text.startswith("저장됨")
    assert norm(last_put(ui)[1]) == expect(original, version="0.2.1", description="second")


def test_duplicate_aliases_and_order_survive(ui):
    d = ui.fake.agents["rich"]
    d["spec"]["memory"]["spaces"] = [
        {"ref": "memorysets/notes@0.1.0", "as": "second-first"},
        {"ref": "memorysets/agent-longterm@0.2.0", "as": "longterm", "mode": "ro"},
        {"ref": "memorysets/notes@0.1.0", "as": "dup-of-notes"},
    ]
    d["spec"]["skillsets"] = [
        {"ref": "skillsets/summarize@0.1.0"},
        {"ref": "skillsets/web-search@0.2.0"},
    ]
    original = copy.deepcopy(d)
    ui.load("rich")

    ui.save()

    assert norm(last_put(ui)[1]) == expect(original, version="0.2.1")


def test_a_document_without_a_promptset_does_not_get_one_from_the_form(ui):
    ui.fake.raw["rawdoc"] = {
        "apiVersion": "aaestro/v1",
        "kind": "Agent",
        "metadata": {"name": "rawdoc", "version": "1.0.0"},
        "spec": {"model": {"provider": "anthropic", "name": "m"}, "promptset": {"ref": ""}},
    }
    ui.load("rawdoc")
    validates = len(ui.fake.validates)

    ui.page.click("#agent-validate")
    ui.page.wait_for_function(
        "(n) => document.querySelectorAll('#agent-findings li').length > 0", arg=0
    )
    for _ in range(100):
        if len(ui.fake.validates) > validates:
            break
        ui.page.wait_for_timeout(50)

    assert ui.selects("select[name=promptset]")["select[name=promptset]"]["selectedIndex"] == -1
    assert "ref" not in ui.fake.validates[-1]["agents"][0]["spec"]["promptset"]


def test_hidden_declarations_and_model_notices_are_shown_before_saving(ui):
    page = ui.page
    region = "#agent-hidden"
    # 아직 아무것도 불러오지 않았다 — 새 에이전트에는 숨은 선언이 없다
    assert page.is_hidden(region)

    ui.load("rich")
    assert page.is_visible(region)
    shown = json.loads(page.text_content("#agent-hidden-json"))
    assert shown["spec"]["model"]["fallbacks"][0]["name"] == "claude-haiku-4-5"
    assert shown["spec"]["mcp"]["servers"][0]["name"] == "fs"
    assert shown["spec"]["runtime"]["resources"]["cpu"] == "2.0"
    assert page.locator("#agent-notices li").count() == 0

    page.fill("#agent-form [name=model]", "other-model")
    assert "fallback 1개" in page.text_content("#agent-notices li")

    # 새 primary 가 숨은 fallback 과 같으면 어디서 고치는지까지 보인다
    page.fill("#agent-form [name=model]", "claude-haiku-4-5")
    notices = page.locator("#agent-notices li").all_text_contents()
    assert len(notices) == 2 and "model.fallbacks" in notices[1]

    # 이름을 다른 기존 에이전트로 바꾸면 저장이 그 선언을 원본으로 쓴다 — 영역도 따른다
    set_key(page, "#agent-form", "ghost")
    page.wait_for_function(
        "() => !document.querySelector('#agent-hidden').hidden &&"
        " document.querySelector('#agent-notices li')"
    )
    assert page.is_visible(region)
    assert len(page.locator("#agent-notices li").all_text_contents()) == 2
    set_key(page, "#agent-form", "min")  # 숨은 fallbacks 가 없는 기존 에이전트
    page.wait_for_function("() => document.querySelector('#agent-notices li') === null")

    # 없는 이름은 새 에이전트다 — 원본이 쓰이지 않으니 영역도 경고도 사라진다
    set_key(page, "#agent-form", "renamed")
    page.wait_for_function("() => document.querySelector('#agent-hidden').hidden")
    assert page.is_hidden(region)
    assert page.locator("#agent-notices li").count() == 0


def test_a_name_that_breaks_the_pattern_is_not_looked_up_and_hides_the_block(ui):
    ui.load("rich")
    assert ui.page.is_visible("#agent-hidden")
    gets = [e for e in ui.fake.log if e.startswith("GET /v1/agents/")]

    set_key(ui.page, "#agent-form", "research-")
    ui.page.wait_for_function("() => document.querySelector('#agent-hidden').hidden")

    assert [e for e in ui.fake.log if e.startswith("GET /v1/agents/")] == gets
    assert ui.page.locator("#agent-notices li").count() == 0


def test_deleting_the_agent_the_name_field_points_at_clears_its_block(ui):
    ui.load("rich")
    set_key(ui.page, "#agent-form", "ghost")
    ui.page.wait_for_function("() => !document.querySelector('#agent-hidden').hidden")

    ui.delete()

    ui.page.wait_for_function("() => document.querySelector('#agent-hidden').hidden")
    assert "ghost" not in ui.fake.agents


def test_a_server_agent_without_declarations_outside_the_form_shows_no_block(ui):
    """서버 GET 이 채운 기본값(resources · replicas …)은 숨은 선언이 아니다 (#388)."""
    ui.load("rich")
    assert ui.page.is_visible("#agent-hidden")  # 기본 상태가 숨김이라 먼저 보이게 해 둔다

    ui.load("plain")

    ui.page.wait_for_function("() => document.querySelector('#agent-hidden').hidden")


# --- 재료 패널은 에이전트에 묶인다 (#1179) ------------------------------------------


def shot(page, width, state):
    folder = os.environ.get("AAESTRO_E2E_SCREENSHOTS")
    if folder:
        Path(folder).mkdir(parents=True, exist_ok=True)
        page.set_viewport_size({"width": width, "height": 900})
        page.locator("#materials-form").screenshot(
            path=str(Path(folder) / f"materials-{width}-{state}.png")
        )


def show_materials_of(ui, name):
    """name 을 불러와 폼 버전을 저장 버전으로 맞추고 재료를 불러온다."""
    ui.fake.materials[name] = {"src/agent.py": f"# {name}"}
    ui.load(name)
    ui.page.fill("#agent-form [name=version]", "0.2.0")
    ui.page.click("#materials-load")
    ui.page.wait_for_function(
        "() => document.querySelector('#image-status').textContent.includes('built')"
    )
    assert ui.page.locator("#agent-materials tbody tr").count() == 1


def test_loading_another_agent_empties_the_materials_panel(ui):
    show_materials_of(ui, "rich")
    ui.page.evaluate(
        "() => document.querySelector('#material-findings').append(document.createElement('li'))"
    )
    ui.page.evaluate(
        "() => document.querySelector('#agent-findings').append(document.createElement('li'))"
    )
    ui.page.evaluate("() => { document.querySelector('#image-log').textContent = 'boom'; }")
    shot(ui.page, 1440, "a")

    ui.load("plain")

    assert ui.page.locator("#agent-findings li").count() == 0
    assert ui.page.evaluate("() => document.querySelector('#image-log').textContent") == ""
    assert ui.page.locator("#agent-materials tbody tr").count() == 0
    assert ui.page.locator("#material-findings li").count() == 0
    assert "built" not in ui.page.inner_text("#image-status")
    assert not ui.page.is_visible("#image-log")
    shot(ui.page, 1440, "b")
    shot(ui.page, 390, "b")


def test_saving_materials_after_loading_another_agent_does_not_send_the_old_files(ui):
    show_materials_of(ui, "rich")
    ui.load("plain")
    ui.page.fill("#agent-form [name=version]", "0.2.0")
    ui.refuse_confirm = True  # 빈 행이면 비우기 confirm 이 뜬다 — 거절

    ui.page.click("#materials-form button[type=submit]")
    ui.page.wait_for_timeout(500)

    assert ui.fake.material_writes == []


def test_a_slow_agent_response_does_not_overwrite_the_later_load(ui):
    path = "/v1/agents/rich"
    ui.fake.hold_paths.add(path)
    ui.page.evaluate(
        "() => { const s = document.querySelector('#agent-load-select');"
        " s.value = 'rich'; document.querySelector('#agent-load').click(); }"
    )
    for _ in range(100):
        if path in ui.fake.held:
            break
        ui.page.wait_for_timeout(50)
    assert path in ui.fake.held

    ui.load("plain")
    ui.fake.handle(ui.fake.held[path])  # 낡은 rich 응답을 이제 푼다
    ui.page.wait_for_timeout(500)

    assert ui.page.input_value("#agent-form [name=name]") == "plain"


def test_a_build_poll_does_not_paint_after_switching_agents(ui):
    show_materials_of(ui, "rich")
    polls = lambda: ui.fake.log.count("GET /v1/agents/rich/image")  # noqa: E731
    before = polls()
    ui.page.click("#image-build")
    ui.page.wait_for_function(
        "() => document.querySelector('#status').textContent.startsWith('빌드 제출')"
    )
    ui.load("plain")
    for _ in range(100):  # 첫 tick (1초) 의 조회가 실제로 나간 뒤에 본다
        if polls() > before:
            break
        ui.page.wait_for_timeout(50)
    assert polls() > before
    ui.page.wait_for_timeout(300)

    assert "built" not in ui.page.inner_text("#image-status")
    assert "rich" not in ui.page.inner_text("#status")


def test_a_slow_refusal_of_the_old_agent_does_not_overwrite_the_status_line(ui):
    show_materials_of(ui, "rich")
    ui.page.fill("#agent-form [name=version]", "0.9.9")  # 저장 버전과 달라 거절 문구가 나온다
    ui.fake.hold_paths.add("/v1/agents/rich")
    ui.page.click("#materials-load")
    for _ in range(100):
        if "/v1/agents/rich" in ui.fake.held:
            break
        ui.page.wait_for_timeout(50)
    assert "/v1/agents/rich" in ui.fake.held

    status = ui.load("plain")
    ui.fake.handle(ui.fake.held["/v1/agents/rich"])
    ui.page.wait_for_timeout(500)

    assert ui.page.inner_text("#status") == status


def test_ending_the_session_empties_the_materials_panel(ui):
    show_materials_of(ui, "rich")
    ui.page.evaluate("() => document.querySelector('#logout').click()")
    ui.page.wait_for_function("() => document.querySelector('#agent-materials tbody tr') === null")

    assert "built" not in ui.page.inner_text("#image-status")


def test_a_failed_load_does_not_stop_the_build_poll_of_the_agent_on_screen(ui):
    show_materials_of(ui, "rich")
    ui.fake.image_status["rich"] = "building"
    ui.page.click("#image-build")
    ui.page.wait_for_function(
        "() => document.querySelector('#status').textContent.startsWith('빌드 제출')"
    )
    ui.fake.fail_get.add("plain")
    ui.load("plain")  # 500 — 화면은 rich 그대로다
    assert ui.page.input_value("#agent-form [name=name]") == "rich"

    ui.fake.image_status["rich"] = "built"

    ui.page.wait_for_function(
        "() => document.querySelector('#image-status').textContent.startsWith('built')",
        timeout=10_000,
    )
