"""세션이 끝나면 앞 계정의 화면 상태가 남지 않고 주기 갱신이 멈추는지 검증한다 (#1198)."""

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
ROLES = {"alice": "operator", "bob": "user"}
UNPROTECTED = ("/v1/login", "/v1/logout", "/v1/health")


class Fake:
    """쿠키 세션 하나를 흉내 낸다 — user 가 None 이면 보호 라우트는 401 이다."""

    def __init__(self):
        self.user: str | None = "alice"
        self.hits: list[str] = []
        self.unavailable = False  # 계정 저장소 장애 — 세션은 살아 있는데 보호 라우트는 401
        self.hold: set[str] = set()  # 이 경로의 GET 은 test 가 풀 때까지 쥔다
        self.held: dict[str, object] = {}
        self.login_gets = 0  # GET /v1/login 확인 조회 횟수
        self.login_delay_s = 0.0  # 확인 조회를 늦춰 겹치는 401 이 조회 중에 도착하게 한다
        self.deny: set[str] = set()  # 세션은 살아 있지만 401 로 거절할 보호 경로

    def release(self, path: str) -> None:
        self.hold.discard(path)
        self.handle(self.held.pop(path))

    def handle(self, route):
        req = route.request
        path = req.url.split(ORIGIN, 1)[1].split("?", 1)[0]

        def answer(payload, status=200):
            route.fulfill(status=status, body=json.dumps(payload), content_type="application/json")

        if req.method == "GET" and path in self.hold:
            self.held[path] = route
            return None
        if path == "/v1/login" and req.method == "POST":
            self.user = json.loads(req.post_data)["username"]
            return answer({})
        if path == "/v1/login":
            self.login_gets += 1
            if self.login_delay_s:
                time.sleep(self.login_delay_s)
            if self.unavailable:
                body = {"enabled": True, "signup": False, "user": None, "role": None}
                return answer({**body, "unavailable": True})
            role = ROLES.get(self.user or "")
            return answer({"enabled": True, "user": self.user, "role": role})
        if path == "/v1/logout":
            self.user = None
            return answer({})
        if path == "/v1/health":
            return answer({"status": "ok"})
        self.hits.append(path)
        if path in self.deny:
            return answer({"detail": "login required"}, 401)
        if (self.user is None or self.unavailable) and "authorization" not in req.headers:
            return answer({"detail": "login required"}, 401)
        if path == "/v1/runs":
            return answer(
                [
                    {
                        "run_id": "run-of-alice",
                        "graph": "g",
                        "mode": "mission",
                        "status": "completed",
                        "iteration": 1,
                    }
                ]
            )
        if path == "/v1/tasks":
            return answer({"tasks": [], "unreachable": [], "agentd_outdated": [], "skipped": []})
        if path in ("/v1/agents", "/v1/graphs", "/v1/groups", "/v1/deployments") or path.startswith(
            "/v1/modules/"
        ):
            return answer({"items": [], "problems": []})
        return answer({"detail": "unhandled"}, 404)


def shot(page, width: int, state: str) -> None:
    folder = os.environ.get("AAESTRO_E2E_SCREENSHOTS")
    if folder:
        Path(folder).mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(Path(folder) / f"session-end-{width}-{state}.png"), full_page=True)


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
    loads = {"count": 0}
    page.on(
        "framenavigated",
        lambda frame: (
            loads.__setitem__("count", loads["count"] + 1) if frame == page.main_frame else None
        ),
    )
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
    yield page, fake, width, loads
    context.close()
    assert errors == []


def health(page, text: str) -> None:
    page.wait_for_function("(t) => document.querySelector('#health').textContent === t", arg=text)


def fill_editors(page) -> None:
    for tab in ("agent", "graph"):
        page.click(f"#tabs button[data-tab={tab}]")
        page.fill(f"#{tab}-form input[name=display_name]", "alices-secret-draft")


def log_in(page, name: str) -> None:
    page.fill("#login-username", name)
    page.fill("#login-password", "pw")
    page.click("#login button[type=submit]")
    page.wait_for_function(
        "(n) => document.querySelector('#session-user').textContent === n", arg=name
    )


def test_logout_then_other_account_sees_nothing_of_the_first(ui):
    page, _, width, _ = ui
    page.click("#tabs button[data-tab=runs]")
    page.wait_for_function("() => document.querySelector('#runs tbody tr')")
    fill_editors(page)
    page.click("#logout")
    health(page, "로그아웃됨")
    log_in(page, "bob")
    page.wait_for_function("() => document.querySelector('#health').textContent.includes('일반')")
    for tab in ("agent", "graph"):
        assert page.input_value(f"#{tab}-form input[name=display_name]") == ""
    assert page.locator("#tabs button[data-operator]").first.is_hidden()
    assert page.locator("#runs tbody tr").count() == 0
    shot(page, width, "bob-after-alice")


def test_no_protected_requests_while_logged_out(ui):
    page, fake, _, _ = ui
    page.click("#logout")
    health(page, "로그아웃됨")
    seen = len(fake.hits)
    # 다시 불러온 뒤에도 탭은 누를 수 있다 — 가드 없이는 2초마다 401 이 반복된다
    for tab in ("runs", "access"):
        page.click(f"#tabs button[data-tab={tab}]")
        page.wait_for_timeout(4500)  # 2초 주기 둘 이상
        assert fake.hits[seen:] == []


def test_expiry_reloads_once_and_says_login_needed(ui):
    page, fake, _, loads = ui
    fill_editors(page)
    page.click("#tabs button[data-tab=runs]")
    before = loads["count"]
    fake.user = None  # 서버가 세션을 지웠다 — 이어 오는 호출이 전부 401 이다
    health(page, "로그인 필요")
    page.wait_for_timeout(4500)
    assert loads["count"] == before + 1
    assert page.input_value("#agent-form input[name=display_name]") == ""
    assert page.locator("#health").get_attribute("class") == "status-failed"


def test_logging_in_again_resumes_run_polling(ui):
    page, fake, _, _ = ui
    page.click("#tabs button[data-tab=runs]")
    page.click("#logout")
    health(page, "로그아웃됨")
    log_in(page, "alice")
    page.click("#tabs button[data-tab=runs]")
    page.wait_for_function("() => document.querySelector('#runs tbody tr')")
    seen = fake.hits.count("/v1/tasks")
    for _ in range(200):
        if fake.hits.count("/v1/tasks") > seen:
            return
        page.wait_for_timeout(50)
    raise AssertionError("다시 로그인한 뒤 주기 갱신이 요청하지 않는다")


def test_user_session_expiry_reloads_once(ui):
    page, fake, _, loads = ui
    fake.user = "bob"
    page.goto(f"{ORIGIN}/ui/")
    page.wait_for_function("() => document.querySelector('#health').textContent.includes('일반')")
    fake.user = None
    before = loads["count"]
    gets = fake.login_gets
    fake.login_delay_s = 0.3
    page.click("#tabs button[data-tab=graph]")
    # 겹치는 401 이 확인 조회를 여러 번 띄우지 않는다
    page.evaluate(
        "() => { for (let i = 0; i < 3; i++) document.querySelector('#graph-validate').click(); }"
    )
    health(page, "로그인 필요")
    page.wait_for_timeout(1500)
    assert loads["count"] == before + 1
    # 확인 조회 1 번 + 다시 불러온 화면의 첫 조회 1 번 — 가드가 없으면 확인이 3 번이다
    assert fake.login_gets == gets + 2
    assert page.locator("#health").get_attribute("class") == "status-failed"


def test_user_session_alive_with_one_refused_route_keeps_page(ui):
    page, fake, _, loads = ui
    fake.user = "bob"
    page.goto(f"{ORIGIN}/ui/")
    page.wait_for_function("() => document.querySelector('#health').textContent.includes('일반')")
    # 세션은 살아 있고 보호 라우트 하나만 401 — 정상 거절이라 화면을 다시 불러오지 않는다
    fake.deny.add("/v1/validate")
    before, gets = loads["count"], fake.login_gets
    page.click("#tabs button[data-tab=graph]")
    page.click("#graph-validate")
    page.wait_for_timeout(1500)
    assert fake.login_gets == gets + 1  # 확인 조회가 실제로 돌았다
    assert loads["count"] == before
    assert page.locator("#session-user").text_content().strip() == "bob"


def test_login_over_a_token_connection_reloads_without_leftovers(ui):
    page, fake, _, _ = ui
    # 옛 화면이 세션 삭제를 보고 스스로 다시 불러오며 이동과 겹치지 않게 먼저 비운다
    page.evaluate("() => sessionStorage.setItem('aaestro.token', 't')")
    page.goto("about:blank")
    fake.user = None
    page.goto(f"{ORIGIN}/ui/")
    health(page, "연결됨")
    page.click("#tabs button[data-tab=runs]")
    page.wait_for_function("() => document.querySelector('#runs tbody tr')")
    fill_editors(page)
    log_in(page, "bob")
    page.wait_for_function("() => document.querySelector('#health').textContent.includes('일반')")
    for tab in ("agent", "graph"):
        assert page.input_value(f"#{tab}-form input[name=display_name]") == ""
    assert page.locator("#runs tbody tr").count() == 0
    assert page.evaluate("() => sessionStorage.getItem('aaestro.token')") is None


def test_a_store_outage_is_not_a_session_end(ui):
    page, fake, _, loads = ui
    fake.user = "bob"
    page.goto(f"{ORIGIN}/ui/")
    page.wait_for_function("() => document.querySelector('#health').textContent.includes('일반')")
    page.click("#tabs button[data-tab=graph]")
    page.fill("#graph-form input[name=display_name]", "bobs-draft")
    fake.unavailable = True
    before = loads["count"]
    page.evaluate("() => document.querySelector('#graph-validate').click()")
    for _ in range(100):
        if fake.hits.count("/v1/graphs/validate") or fake.hits[-1:] == ["/v1/validate"]:
            break
        page.wait_for_timeout(50)
    page.wait_for_timeout(1500)
    assert loads["count"] == before
    assert page.input_value("#graph-form input[name=display_name]") == "bobs-draft"


def test_a_late_answer_for_a_replaced_client_is_ignored(ui):
    page, fake, _, loads = ui
    fake.user = "bob"
    page.goto(f"{ORIGIN}/ui/")
    page.wait_for_function("() => document.querySelector('#health').textContent.includes('일반')")
    page.click("#tabs button[data-tab=graph]")
    fake.user = None
    fake.hold.add("/v1/login")
    page.evaluate("() => document.querySelector('#graph-validate').click()")
    for _ in range(100):
        if "/v1/login" in fake.held:
            break
        page.wait_for_timeout(50)
    assert "/v1/login" in fake.held
    # 확인 조회가 도는 사이 토큰으로 연결해 클라이언트가 바뀐다
    page.evaluate(
        "() => { document.querySelector('#token').value = 't';"
        " document.querySelector('#auth').requestSubmit(); }"
    )
    page.wait_for_function("() => document.querySelector('#health').textContent === '연결됨'")
    before = loads["count"]
    fake.release("/v1/login")
    page.wait_for_timeout(1500)
    assert loads["count"] == before


def test_a_logout_during_startup_keeps_its_notice(ui):
    page, fake, _, _ = ui
    fake.hold.add("/v1/graphs")
    page.goto(f"{ORIGIN}/ui/")
    page.wait_for_function("() => !document.querySelector('#session').hidden")
    # 새 문서 요청을 쥐어 옛 화면이 아직 살아 있는 동안의 틈을 만든다
    documents: list = []
    page.route(f"{ORIGIN}/ui/", lambda route: documents.append(route))
    page.click("#logout")
    for _ in range(100):
        if documents:
            break
        page.wait_for_timeout(50)
    fake.release("/v1/graphs")  # 옛 기동 흐름이 connect 를 마치고 안내를 읽는다
    page.wait_for_timeout(800)
    documents[0].fulfill(
        body=(UI_ROOT / "index.html").read_text(encoding="utf-8"), content_type="text/html"
    )
    health(page, "로그아웃됨")
