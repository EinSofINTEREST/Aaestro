"""세션 탭 — 만들기 · 메시지 · followup · 늦은 응답 · 계정 전환을 가짜 API 로 검증한다 (#1168)."""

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
XSS = "<img src=x onerror=window.__xss=1>"
DEPLOYMENTS = [
    {
        "deployment_id": "dep-1",
        "graph": "chat",
        "version": "1.0.0",
        "status": "ready",
        "agents": [{"name": "helper", "replica": 0, "container_id": "c1", "state": None}],
    }
]


def session(sid: str, *, active_run: str | None = None, status: str = "open") -> dict:
    now = time.time()
    return {
        "session_id": sid,
        "owner": "alice",
        "created_by": "operator",
        "target": {"graph": "chat", "input_key": "message", "history_key": "history"},
        "status": status,
        "active_run": active_run,
        "active_since": now if active_run else None,
        "last_activity": now,
        "created_at": now,
        "closed_at": None,
        "carried_from": None,
    }


def turn(seq: int, text: str, *, role: str = "user", state: str = "done", run_id=None, **extra):
    return {
        "seq": seq,
        "role": role,
        "text": text,
        "state": state,
        "at": time.time(),
        "run_id": run_id,
        "message_id": f"m{seq}",
        **extra,
    }


class Fake:
    def __init__(self):
        self.user: str | None = "alice"
        self.sessions: dict[str, dict] = {}
        self.turns: dict[str, list[dict]] = {}
        self.posts: list[tuple[str, dict]] = []  # (경로, 본문)
        self.hold: set[str] = set()  # 이 세션의 상세 조회는 release() 까지 답하지 않는다
        self.held: list = []
        self.closed_on_send: set[str] = set()  # 화면은 open 인데 서버는 이미 닫은 세션
        self.hold_lists = (
            0  # 다음 목록 조회 몇 번을 release() 까지 붙잡는다 (그때의 목록으로 답한다)
        )
        self.hold_posts = False  # 메시지 보내기 응답을 release() 까지 붙잡는다
        self.carry_to: dict[str, str] = {}  # 조용히 닫혀 메시지가 이어받은 세션으로 가는 세션
        self.fail_detail: set[str] = set()  # 이 세션의 상세 조회는 500 으로 답한다

    def add(self, sid: str, turns: list[dict] | None = None, **kwargs) -> None:
        self.sessions[sid] = session(sid, **kwargs)
        self.turns[sid] = turns or []

    def detail(self, sid: str) -> dict:
        return {**self.sessions[sid], "turns": self.turns[sid]}

    def release(self) -> None:
        for route, payload, *code in self.held:
            status = code[0] if code else 200
            route.fulfill(status=status, body=json.dumps(payload), content_type="application/json")
        self.held = []

    def handle(self, route):
        req = route.request
        path = req.url.split(ORIGIN, 1)[1].split("?", 1)[0]

        def answer(payload, status=200):
            route.fulfill(status=status, body=json.dumps(payload), content_type="application/json")

        if path == "/v1/login":
            if req.method == "POST":
                self.user = json.loads(req.post_data)["username"]
                return answer({"user": self.user})
            return answer({"enabled": True, "user": self.user, "role": "operator"})
        if path == "/v1/logout":
            self.user = None
            return answer({})
        if path == "/v1/health":
            return answer({"status": "ok"})
        if path == "/v1/deployments":
            return answer({"items": DEPLOYMENTS})
        if path == "/v1/sessions":
            if req.method == "POST":
                body = json.loads(req.post_data)
                self.posts.append((path, body))
                sid = f"s-new{len(self.sessions)}"
                self.add(sid)
                self.sessions[sid]["target"] = body["target"]
                return answer(self.sessions[sid], 201)
            mine = [s for s in self.sessions.values() if s["owner"] == self.user]
            if self.hold_lists:
                self.hold_lists -= 1
                self.held.append((route, {"sessions": mine}))
                return None
            return answer({"sessions": mine})
        if path.startswith("/v1/sessions/"):
            parts = path.split("/")
            sid = parts[3]
            if len(parts) == 4:
                if sid in self.fail_detail:
                    error = {"code": "INTERNAL_001", "message": "boom"}
                    return answer({"error": {**error, "details": {}}}, 500)
                if sid in self.hold:
                    self.held.append((route, self.detail(sid)))
                    return None
                return answer(self.detail(sid))
            if parts[4] == "messages":
                body = json.loads(req.post_data)
                self.posts.append((path, body))
                if sid in self.carry_to:
                    self.sessions[sid]["status"] = "closed"
                    sid = self.carry_to[sid]
                if sid in self.closed_on_send:
                    self.sessions[sid]["status"] = "closed"
                    error = {"code": "GRAPH_006", "message": "session closed"}
                    return answer({"error": {**error, "details": {"reason": "closed"}}}, 409)
                seq = len(self.turns[sid]) + 1
                run_id = self.sessions[sid]["active_run"] or f"run-{seq}"
                self.turns[sid].append(turn(seq, body["text"], state="submitted", run_id=run_id))
                self.sessions[sid]["active_run"] = run_id
                result = {"session_id": sid, "seq": seq, "result": "submitted", "run_id": run_id}
                if self.hold_posts:
                    self.held.append((route, result, 202))
                    return None
                return answer(result, 202)
            if parts[4] == "close":
                self.sessions[sid]["status"] = "closed"
                return answer(self.sessions[sid])
        if path in ("/v1/agents", "/v1/graphs", "/v1/groups") or path.startswith("/v1/modules/"):
            return answer({"items": [], "problems": []})
        if path == "/v1/runs":
            return answer([])
        if path == "/v1/tasks":
            return answer({"tasks": [], "unreachable": [], "agentd_outdated": [], "skipped": []})
        if path.startswith("/v1/access/"):
            return answer({"pending": [], "pending_grants": []})
        if path in ("/v1/external-access", "/v1/invites", "/v1/accounts"):
            return answer({"items": []})
        return answer({"detail": "unhandled"}, 404)


def static(source, content_type):
    return lambda route: route.fulfill(body=source, content_type=content_type)


@pytest.fixture(params=[1440, 390])
def ui(browser, request):  # noqa: F811
    fake = Fake()
    context = browser.new_context(viewport={"width": request.param, "height": 900})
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
    yield page, fake, request.param
    context.close()
    assert errors == []


def open_tab(page) -> None:
    page.goto(f"{ORIGIN}/ui/")
    page.wait_for_function("() => document.querySelector('#health').textContent === '연결됨'")
    page.click("#tabs button[data-tab=sessions]")


def view(page, sid: str) -> None:
    page.locator("#sessions tbody tr", has_text=sid).get_by_role("button", name="보기").click()
    expect(page.locator("#session-detail-title")).to_have_text(f"세션 {sid}")
    expect(page.locator("#session-detail-note")).to_have_text("")


def test_create_then_message_shows_history_and_run(ui):
    page, fake, _ = ui
    open_tab(page)
    expect(page.locator("#sessions tbody")).to_contain_text("세션이 없습니다")
    expect(page.locator("#session-name")).to_have_value("chat")
    page.fill("#session-input-key", "message")
    page.click("#session-create-button")
    expect(page.locator("#session-detail-title")).to_have_text("세션 s-new0")
    # 비운 선택 필드는 싣지 않는다
    assert fake.posts[0] == ("/v1/sessions", {"target": {"graph": "chat", "input_key": "message"}})
    expect(page.locator("#sessions tbody tr", has_text="s-new0")).to_have_count(1)
    expect(page.locator("#session-followup")).to_be_disabled()  # 진행 중 run 이 없다
    page.fill("#session-text", "안녕")
    page.click("#session-send")
    expect(page.locator("#session-turns")).to_contain_text("안녕")
    expect(page.locator("#session-turns")).to_contain_text("run run-1")
    expect(page.locator("#session-summary")).to_contain_text("진행 중 run: run-1")
    assert fake.posts[1] == ("/v1/sessions/s-new0/messages", {"text": "안녕"})
    expect(page.locator("#sessions tbody tr", has_text="s-new0")).to_contain_text("run-1")
    # 이제 run 이 돌므로 followup 을 고를 수 있다 — 기본은 new_run 이고 본문에 실린다
    expect(page.locator("#session-followup")).to_be_enabled()
    expect(page.locator("#session-followup")).to_have_value("new_run")
    page.fill("#session-text", "두 번째")
    page.click("#session-send")
    expect(page.locator("#session-turns")).to_contain_text("두 번째")
    assert fake.posts[2][1] == {"text": "두 번째", "followup": "new_run"}


def test_agent_target_sends_reply_key_and_deployment(ui):
    page, fake, _ = ui
    open_tab(page)
    page.select_option("#session-kind", "agent")
    expect(page.locator("#session-name")).to_have_value("helper")
    expect(page.locator("#session-result-key")).to_be_hidden()
    page.select_option("#session-deployment", "dep-1")
    page.fill("#session-input-key", "message")
    page.fill("#session-reply-key", "reply")
    page.click("#session-create-button")
    expect(page.locator("#session-detail-title")).to_have_text("세션 s-new0")
    target = {"agent": "helper", "input_key": "message", "deployment": "dep-1"}
    target["reply_key"] = "reply"
    assert fake.posts[0][1] == {"target": target}


def test_ignored_turn_shows_its_reason_and_text_is_not_html(ui):
    page, fake, width = ui
    fake.add(
        "s-a",
        active_run="run-7",
        turns=[
            turn(1, XSS, run_id="run-7"),
            turn(2, "중간 응답", role="assistant", run_id="run-7"),
            turn(3, "끼어든 말", state="ignored", ignored_by="followup"),
            turn(4, "방향 바꿔", role="steer", state="ignored", ignored_by="followup"),
        ],
    )
    open_tab(page)
    view(page, "s-a")
    turns = page.locator("#session-turns li")
    expect(turns).to_have_count(4)
    expect(turns.nth(0)).to_contain_text(XSS)  # 글자 그대로
    expect(page.locator("#session-turns img")).to_have_count(0)
    assert page.evaluate("() => window.__xss") is None
    expect(turns.nth(2)).to_contain_text("무시됨")
    expect(turns.nth(2)).to_contain_text("followup (ignore) 대로 무시됨")
    expect(turns.nth(3)).to_contain_text("진행 중 run 에 지시를 전달하지 못함")
    expect(page.locator("#session-followup")).to_be_enabled()
    folder = Path(os.environ.get("AAESTRO_E2E_SCREENSHOTS", ""))
    if folder.name:
        folder.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(folder / f"sessions-{width}.png"), full_page=True)


def test_sending_to_a_closed_session_says_so(ui):
    page, fake, _ = ui
    fake.add("s-a")
    fake.closed_on_send.add("s-a")
    open_tab(page)
    view(page, "s-a")
    page.fill("#session-text", "늦은 말")
    page.click("#session-send")
    expect(page.locator("#session-action-error")).to_contain_text("세션이 닫혔습니다")
    # 새로고침 뒤에도 안내가 남고, 화면도 닫힌 상태로 바뀐다
    expect(page.locator("#session-summary")).to_contain_text("상태: closed")
    expect(page.locator("#session-send")).to_be_disabled()
    expect(page.locator("#session-action-error")).to_be_visible()
    expect(page.locator("#session-text")).to_have_value("늦은 말")
    expect(page.locator("#session-text")).to_be_disabled()


def test_close_refreshes_detail_and_list(ui):
    page, fake, _ = ui
    fake.add("s-a")
    open_tab(page)
    view(page, "s-a")
    page.click("#session-close")
    expect(page.locator("#sessions tbody tr", has_text="s-a")).to_contain_text("closed")
    expect(page.locator("#session-summary")).to_contain_text("상태: closed")
    expect(page.locator("#session-close")).to_be_disabled()
    expect(page.locator("#session-text")).to_be_disabled()


def test_a_late_detail_of_a_is_not_drawn_over_b(ui):
    page, fake, _ = ui
    fake.add("s-a", turns=[turn(1, "A 의 비밀")])
    fake.add("s-b", turns=[turn(1, "B 의 말")])
    open_tab(page)
    page.locator("#sessions tbody tr", has_text="s-b").wait_for()
    fake.hold.add("s-a")
    page.locator("#sessions tbody tr", has_text="s-a").get_by_role("button", name="보기").click()
    page.wait_for_function("() => document.querySelector('#session-detail-note').textContent")
    view(page, "s-b")
    expect(page.locator("#session-turns")).to_contain_text("B 의 말")
    fake.release()
    page.wait_for_timeout(300)
    expect(page.locator("#session-detail-title")).to_have_text("세션 s-b")
    expect(page.locator("#session-turns")).not_to_contain_text("A 의 비밀")


def test_another_account_sees_nothing_of_the_first(ui):
    page, fake, _ = ui
    fake.add("s-a", turns=[turn(1, "alice 의 말")])
    open_tab(page)
    view(page, "s-a")
    page.click("#logout")
    page.wait_for_function("() => document.querySelector('#health').textContent === '로그아웃됨'")
    page.fill("#login-username", "bob")
    page.fill("#login-password", "pw")
    page.click("#login button[type=submit]")
    page.wait_for_function("() => document.querySelector('#health').textContent === '연결됨'")
    page.click("#tabs button[data-tab=sessions]")
    expect(page.locator("#sessions tbody")).to_contain_text("세션이 없습니다")
    expect(page.locator("#session-detail")).to_be_hidden()
    expect(page.locator("#tab-sessions")).not_to_contain_text("alice 의 말")
    expect(page.locator("#tab-sessions")).not_to_contain_text("s-a")


def reconnect_with_token(page) -> None:
    page.click("#token-auth summary")
    page.fill("#token", "other-token")
    page.click("#auth button[type=submit]")


def test_token_reconnect_clears_and_redraws_the_tab(ui):
    page, fake, _ = ui
    fake.add("s-a", turns=[turn(1, "A 의 비밀")])
    open_tab(page)
    view(page, "s-a")
    fake.sessions["s-a"]["owner"] = "bob"  # 새 연결에서는 보이지 않는 세션
    reconnect_with_token(page)
    expect(page.locator("#sessions tbody")).to_contain_text("세션이 없습니다")
    expect(page.locator("#session-detail")).to_be_hidden()
    expect(page.locator("#tab-sessions")).not_to_contain_text("A 의 비밀")
    # 재연결 뒤 새 세션 폼도 다시 채워진다
    expect(page.locator("#session-name")).to_have_value("chat")
    expect(page.locator("#session-create-button")).to_be_enabled()


def test_a_detail_held_across_a_token_reconnect_is_dropped(ui):
    page, fake, _ = ui
    fake.add("s-a", turns=[turn(1, "A 의 비밀")])
    open_tab(page)
    fake.hold.add("s-a")
    page.locator("#sessions tbody tr", has_text="s-a").get_by_role("button", name="보기").click()
    page.wait_for_function("() => document.querySelector('#session-detail-note').textContent")
    fake.sessions["s-a"]["owner"] = "bob"
    reconnect_with_token(page)
    expect(page.locator("#sessions tbody")).to_contain_text("세션이 없습니다")
    fake.release()
    page.wait_for_timeout(300)
    expect(page.locator("#session-detail")).to_be_hidden()
    expect(page.locator("#tab-sessions")).not_to_contain_text("A 의 비밀")


def test_a_late_list_does_not_overwrite_a_newer_one(ui):
    page, fake, _ = ui
    fake.add("s-old")
    fake.hold_lists = 1
    open_tab(page)  # 첫 목록 조회는 붙잡힌다 (s-old 만 있을 때의 목록)
    page.wait_for_function("() => document.querySelector('#sessions-note').textContent")
    del fake.sessions["s-old"]
    fake.add("s-new")
    page.click("#tabs button[data-tab=sessions]")  # 두 번째 조회는 바로 답한다
    expect(page.locator("#sessions tbody")).to_contain_text("s-new")
    fake.release()
    page.wait_for_timeout(300)
    expect(page.locator("#sessions tbody")).to_contain_text("s-new")
    expect(page.locator("#sessions tbody")).not_to_contain_text("s-old")


def test_a_message_to_a_quietly_closed_session_follows_the_carry(ui):
    page, fake, _ = ui
    fake.add("s-a")
    fake.add("s-b")
    fake.carry_to["s-a"] = "s-b"
    open_tab(page)
    view(page, "s-a")
    page.fill("#session-text", "이어서")
    page.click("#session-send")
    expect(page.locator("#status")).to_contain_text("새 세션 s-b 로 이어졌습니다")
    expect(page.locator("#session-detail-title")).to_have_text("세션 s-b")
    expect(page.locator("#session-turns")).to_contain_text("이어서")
    expect(page.locator("#sessions tbody tr", has_text="s-a")).to_contain_text("closed")
    # 보낸 글 그대로면 옮겨 간 세션의 입력은 비어 있다
    expect(page.locator("#session-text")).to_have_value("")


def test_input_edited_while_sending_is_kept(ui):
    page, fake, _ = ui
    fake.add("s-a", active_run="run-7")
    open_tab(page)
    view(page, "s-a")
    fake.hold_posts = True
    page.fill("#session-text", "첫 글")
    page.select_option("#session-followup", "steer")
    page.click("#session-send")
    page.wait_for_function("() => document.querySelector('#session-send').disabled")
    page.fill("#session-text", "고친 글")
    page.select_option("#session-followup", "ignore")
    fake.release()
    expect(page.locator("#status")).to_contain_text("메시지 #1")
    expect(page.locator("#session-send")).to_be_enabled()
    expect(page.locator("#session-text")).to_have_value("고친 글")
    expect(page.locator("#session-followup")).to_have_value("ignore")
    # 바꾸지 않았으면 보낸 뒤 비우고 기본값으로 되돌린다
    fake.hold_posts = False
    page.click("#session-send")
    expect(page.locator("#status")).to_contain_text("메시지 #2")
    expect(page.locator("#session-text")).to_have_value("")
    expect(page.locator("#session-followup")).to_have_value("new_run")


def test_text_written_while_a_carried_message_is_sent_is_kept(ui):
    page, fake, _ = ui
    fake.add("s-a")
    fake.add("s-b")
    fake.carry_to["s-a"] = "s-b"
    open_tab(page)
    view(page, "s-a")
    fake.hold_posts = True
    page.fill("#session-text", "이어서")
    page.click("#session-send")
    page.wait_for_function("() => document.querySelector('#session-send').disabled")
    page.fill("#session-text", "다음 글")
    fake.release()
    expect(page.locator("#session-detail-title")).to_have_text("세션 s-b")
    expect(page.locator("#session-turns")).to_contain_text("이어서")
    expect(page.locator("#session-text")).to_have_value("다음 글")


def test_followup_changed_while_a_carried_message_is_sent_is_kept(ui):
    page, fake, _ = ui
    fake.add("s-a", active_run="run-7")
    fake.add("s-b")  # 이어받은 메시지가 run 을 시작해 진행 중 run 이 생긴다
    fake.carry_to["s-a"] = "s-b"
    open_tab(page)
    view(page, "s-a")
    fake.hold_posts = True
    page.fill("#session-text", "이어서")
    page.select_option("#session-followup", "steer")
    page.click("#session-send")
    page.wait_for_function("() => document.querySelector('#session-send').disabled")
    page.select_option("#session-followup", "ignore")
    fake.release()
    expect(page.locator("#session-detail-title")).to_have_text("세션 s-b")
    expect(page.locator("#session-summary")).to_contain_text("진행 중 run: run-1")
    expect(page.locator("#session-send")).to_be_enabled()
    expect(page.locator("#session-followup")).to_be_enabled()
    expect(page.locator("#session-followup")).to_have_value("ignore")


def test_unchanged_followup_resets_after_a_carried_message(ui):
    page, fake, _ = ui
    fake.add("s-a", active_run="run-7")
    fake.add("s-b")
    fake.carry_to["s-a"] = "s-b"
    open_tab(page)
    view(page, "s-a")
    page.fill("#session-text", "이어서")
    page.select_option("#session-followup", "steer")
    page.click("#session-send")
    expect(page.locator("#session-detail-title")).to_have_text("세션 s-b")
    expect(page.locator("#session-summary")).to_contain_text("진행 중 run: run-1")
    expect(page.locator("#session-send")).to_be_enabled()
    expect(page.locator("#session-followup")).to_be_enabled()
    # 보내는 사이 바꾸지 않았으면 보낸 값을 남기지 않고 기본값이다
    expect(page.locator("#session-followup")).to_have_value("new_run")


def test_text_kept_across_a_carry_stays_editable_when_the_new_detail_fails(ui):
    page, fake, _ = ui
    fake.add("s-a")
    fake.add("s-b")
    fake.carry_to["s-a"] = "s-b"
    fake.fail_detail.add("s-b")
    open_tab(page)
    view(page, "s-a")
    fake.hold_posts = True
    page.fill("#session-text", "이어서")
    page.click("#session-send")
    page.wait_for_function("() => document.querySelector('#session-send').disabled")
    page.fill("#session-text", "다음 글")
    fake.release()
    expect(page.locator("#session-detail-error")).to_contain_text("세션을 읽지 못했습니다")
    expect(page.locator("#session-text")).to_have_value("다음 글")
    expect(page.locator("#session-text")).to_be_editable()
    expect(page.locator("#session-send")).to_be_disabled()
