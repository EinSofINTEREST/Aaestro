"""The control plane serves the operator UI (#245)."""

from __future__ import annotations

import json
import re

import httpx
import pytest

from aaestro.catalog import MODULE_TYPES
from aaestro.core.manifest import AgentManifest, MemorySpaceRef
from aaestro.orchestrator.control import create_app
from aaestro.orchestrator.runstore import InMemoryRunStore
from aaestro.ui import UI_ROOT


@pytest.fixture
async def api():
    app = create_app(InMemoryRunStore(), token="secret")  # noqa: S106 — 테스트 토큰
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://cp"
    ) as client:
        yield client


async def test_the_root_redirects_to_the_ui(api):
    response = await api.get("/")

    assert response.status_code in (302, 307)
    assert response.headers["location"] == "/ui/"


async def test_the_page_and_its_scripts_are_served_without_a_token(api):
    """화면은 비밀이 아니다 — 비밀은 화면이 부르는 API 에 있다."""
    index = await api.get("/ui/")
    app_js = await api.get("/ui/app.js")
    client_js = await api.get("/ui/client.js")
    css = await api.get("/ui/app.css")

    assert index.status_code == 200 and "<title>Aaestro</title>" in index.text
    assert app_js.status_code == 200 and 'from "./client.js"' in app_js.text
    assert client_js.status_code == 200 and "createClient" in client_js.text
    assert css.status_code == 200


async def test_the_api_behind_the_ui_still_requires_the_token(api):
    assert (await api.get("/v1/runs")).status_code == 401


def test_the_ui_talks_rest_only():
    """UI 코드에 파일 경로·Docker 호출이 없다 — REST 만 (#245 완료 조건).

    모듈 ref(`agents/planner@0.4.0`)는 경로가 아니라 카탈로그 식별자다 — 그것은 허용한다.
    """
    for name in ("app.js", "client.js"):
        source = (UI_ROOT / name).read_text(encoding="utf-8").lower()
        # `Dockerfile` 은 재료의 파일 **이름**이다 (#267) — 런타임 호출이 아니다
        assert "docker" not in source.replace("dockerfile", "")
        # 파일 경로와 노드 런타임 API 만 막는다 — API 응답의 `manifest.spec` 같은
        # 필드 접근까지 걸면 오탐이 난다 (경로가 아니라 JSON 이다)
        for marker in (
            ".yaml",
            "manifest.yaml",
            "/workspace",
            "/data/",
            "fs.",
            "child_process",
            "require(",
        ):
            assert marker not in source, (name, marker)


def test_the_client_covers_every_ui_facing_route():
    """라우트가 늘었는데 클라이언트에 없으면 화면이 그 기능을 못 쓴다."""
    source = (UI_ROOT / "client.js").read_text(encoding="utf-8")
    for path in (
        "/v1/agents",
        "/v1/graphs",
        "/v1/groups",
        "/v1/modules/",
        "/v1/validate",
        "/v1/deployments",
        "/v1/runs",
        "/drain",
        "/resume",
        "/materials",
        "/image",
        "/v1/tasks",
        "/steer?",
        "/steers/",
        "/v1/signup",
        "/v1/invites",
        "/v1/accounts",
        "/v1/access/pending",
        "/v1/access/pending-grants",
        "/approve",
        "/v1/sessions",
        "/messages",
        "/close",
    ):
        assert path in source, path


def test_catalog_loader_requests_every_supported_module_type():
    source = (UI_ROOT / "app.js").read_text(encoding="utf-8")
    loader = source.split("async function loadCatalog()")[1].split("\n}\n")[0]

    for module_type in MODULE_TYPES:
        assert f'api.modules("{module_type}")' in loader, module_type


def test_ui_scripts_do_not_interpret_server_text_as_html():
    for name in ("app.js", "client.js"):
        source = (UI_ROOT / name).read_text(encoding="utf-8")
        assert "innerHTML" not in source, name
        assert "insertAdjacentHTML" not in source, name


def test_the_signup_form_asks_for_a_new_password_and_starts_hidden():
    html = (UI_ROOT / "index.html").read_text(encoding="utf-8")
    password = re.search(r'<input id="signup-password"[^>]*>', html)

    assert password is not None
    assert 'autocomplete="new-password"' in password.group(0)
    assert 'minlength="12"' in password.group(0)
    assert '<details id="signup-auth" hidden>' in html  # GET /v1/login 의 signup 이 켤 때만 보인다


def test_login_and_signup_refusals_are_told_apart_by_error_code():
    """문구 · 상태가 아니라 코드로 가른다 (#1201) — node 없이 소스에서 배선만 본다."""
    source = (UI_ROOT / "app.js").read_text(encoding="utf-8")
    refusals = source[source.index("const loginRefusal") : source.index('$("#signup").addEvent')]

    assert set(re.findall(r'code === "(LOGIN_\d+)"', refusals)) == {
        f"LOGIN_00{n}" for n in range(1, 6)
    }
    assert 'err.details.kind === "busy"' in refusals
    assert "err.status" not in refusals and "err.detail " not in refusals


def test_an_issued_invite_code_is_never_written_to_storage():
    source = (UI_ROOT / "app.js").read_text(encoding="utf-8")

    assert "localStorage" not in source
    assert re.findall(r"sessionStorage\.setItem\(([^,]*),", source) == [
        '"aaestro.token"',
        "NOTICE_KEY",  # 세션 종료 안내 (고정 문구) — 초대 코드가 아니다
    ]
    assert re.findall(r".*invite\.code.*", source) == [
        '    $("#invite-code").textContent = invite.code;'
    ]


def test_late_account_responses_are_dropped_once_their_connection_ended():
    """로그아웃 뒤 늦게 온 발급 응답이 초대 코드 원문을 다시 쓰지 않는다 (PR #1127 리뷰)."""
    source = (UI_ROOT / "app.js").read_text(encoding="utf-8")
    section = source.split("// --- 계정 (#1106)")[1].split("// --- 시작")[0]
    issue = section.split('$("#invite-form").addEventListener("submit"')[1].split("\n});")[0]
    load = section.split("async function loadAccounts()")[1].split("\n}\n")[0]
    action = section.split("async function accountAction(")[1].split("\n}\n")[0]

    guard = "if (accountsStale(client)) return;"
    stale = "const accountsStale = (client) => client !== api || accountsTabButton.hidden;"
    assert stale in section
    # 요청은 잡아 둔 연결로 보내고, 화면에 쓰기 전에 그 연결이 아직 유효한지 본다
    issued = issue.index("await client.issueInvite(")
    assert issued < issue.index(guard) < issue.index("invite.code")
    # 목록은 성공 · 실패 양쪽에서 본다
    loaded = load.split("} catch (err) {")
    assert loaded[0].index("client.invites()") < loaded[0].index(guard)
    assert loaded[1].index(guard) < loaded[1].index("accessOff(err)")
    acted = action.index("await action(client)")
    assert acted < action.index(guard) < action.index("loadAccounts()")
    # 실패 응답도 같다 — 늦게 온 오류 문구를 다시 쓰지 않는다
    late_error = "catch (err) { if (!accountsStale(client)) accountsError("
    assert f"}} {late_error}`발급 실패:" in issue
    assert f"{late_error}err.message); return; }}" in action
    direct = r"\bapi\.(invites|accounts|issueInvite|revokeInvite|setAccountActive)\("
    assert re.search(direct, section) is None


def test_damaged_account_rows_are_marked_in_the_table():
    """손상된 행의 표시 · 버튼 배선 (#1259) — node 없이 소스에서 본다."""
    source = (UI_ROOT / "app.js").read_text(encoding="utf-8")
    table = source.split('$("#accounts tbody").replaceChildren(...accounts')[1].split("\n}\n")[0]

    assert 'account.damaged && "손상됨"' in table
    assert 'account.name ?? "(이름 없음)"' in table
    assert "account.name === null ? []" in table
    assert "account.status === null ? [toggle(false), toggle(true)]" in table


def test_the_accounts_tab_appears_only_after_an_operator_connection():
    html = (UI_ROOT / "index.html").read_text(encoding="utf-8")
    source = (UI_ROOT / "app.js").read_text(encoding="utf-8")
    connect = source.split("async function connect()")[1].split("\n}\n")[0]

    assert '<button data-tab="accounts" hidden>' in html
    # 운영자 라우트 (graphs) 가 통한 뒤에만 보이고, user 세션 · 로그아웃은 숨긴다
    assert source.count("showAccountsTab(true)") == 1
    assert connect.index("client.graphs()") < connect.index("showAccountsTab(true)")
    assert 'if (!user || role === "user") showAccountsTab(false);' in source


def test_the_agent_editor_saves_over_the_declaration_of_its_own_name():
    """저장 문서는 저장 대상 이름의 선언 위에서 만든다 (#377).

    동작은 페이지 전체를 띄우는 브라우저 E2E(`tests/e2e/test_ui_agent_page.py`)가 실행해 확인하고,
    여기서는 저장 경로가 그 원본 해석(`agentBase`)을 거치는지만 본다.
    """
    source = (UI_ROOT / "app.js").read_text(encoding="utf-8")
    submit = source.split('agentForm.addEventListener("submit"')[1].split("\n});")[0]

    assert "currentAgentDocument()" in submit
    assert "agentDocument(" not in submit.replace("currentAgentDocument(", "")


def test_the_unbuilt_warning_compares_the_recorded_tag_with_the_expected_one():
    """서버 게이트(#383)와 같은 판정이 화면에도 있어야 한다 — node 없이 소스에서 배선만 본다."""
    source = (UI_ROOT / "client.js").read_text(encoding="utf-8")
    start = source.index("export function unbuiltAgents")
    body = source[start : source.index("export function moduleRef")]

    assert "expected_image" in body
    assert "image.image" in body


def test_validation_warnings_are_visible_and_do_not_block_saving():
    """같은 렌더 경로가 그래프·에이전트 검증의 경고를 보여 주고 성공 판정을 보존한다."""
    source = (UI_ROOT / "app.js").read_text(encoding="utf-8")
    body = source.split("function showFindings(selector, result)")[1].split("\n}")[0]
    css = (UI_ROOT / "app.css").read_text(encoding="utf-8")

    assert "result.findings.map" in body
    assert "result.warnings" in body
    assert 'className: "warning"' in body
    assert "textContent:" in body and "innerHTML" not in body
    assert "return result.ok" in body
    assert 'showFindings("#graph-findings"' in source
    assert 'showFindings("#agent-findings"' in source
    assert ".findings li.warning { color: #b26a00; }" in css
    assert ".findings li, .problems li { color: #b00020;" in css


def test_the_graph_editor_saves_over_the_declaration_of_its_own_name():
    """그래프 저장·검증 경로도 저장 대상 이름의 원본(`graphBase`)을 거친다 (#385).

    patchGraph 의 동작은 브라우저 E2E(`tests/e2e/test_ui_graph_preserve.py`)가 실행해 확인한다.
    """
    source = (UI_ROOT / "app.js").read_text(encoding="utf-8")
    submit = source.split('graphForm.addEventListener("submit"')[1].split("\n});")[0]
    validate = source.split("async function validateGraph(doc)")[1].split("\n}")[0]

    assert submit.count("currentGraphDocument()") == 1  # 검증한 문서를 그대로 저장한다
    assert "validateGraph(doc)" in submit
    assert "loadedGraph = structuredClone(doc)" in submit  # 저장한 문서가 다음 저장의 원본
    assert "currentGraphDocument()" in validate
    assert "graphDocument(" not in (submit + validate).replace("currentGraphDocument(", "")


def test_a_degraded_deployment_is_still_a_run_target_and_can_be_torn_down():
    """degraded 는 저장된 ready 의 보기다 (#487) — 화면이 ready 만 보면 그 배포를 잃는다."""
    source = (UI_ROOT / "app.js").read_text(encoding="utf-8")
    deployments = source.split("async function loadDeployments()")[1].split("\n}")[0]
    targets = source.split("async function loadRunTargets(items)")[1].split("\n}")[0]
    css = (UI_ROOT / "app.css").read_text(encoding="utf-8")

    assert 'new Set(["ready", "degraded"])' in source
    assert "LIVE_DEPLOYMENT.has(d.status)" in deployments  # 해체 버튼
    assert "a.state" in deployments  # 레플리카 셀
    assert "RUNNABLE_DEPLOYMENT.has(d.status)" in targets
    assert '=== "ready"' not in deployments + targets
    assert ".status-degraded" in css


# --- 이름 입력 pattern (#397) ---------------------------------------------------------------
# 브라우저는 pattern 을 `^(?:…)$` 로 감싸 `v` 플래그로 컴파일한다. Python `re` 에는 `v` 가 없어
# 구문 검사는 정적이다 (클래스 안 특수문자 · 클래스 밖 `\-`). 실제 컴파일은 브라우저 E2E 가 본다.


def _name_patterns() -> list[str]:
    html = (UI_ROOT / "index.html").read_text(encoding="utf-8")
    return re.findall(r'<input name="name"[^>]*\spattern="([^"]*)"', html)


def _class_bodies(pattern: str) -> list[str]:
    return re.findall(r"(?<!\\)\[((?:\\.|[^\]\\])*)\]", pattern)


def test_name_inputs_every_name_input_declares_a_pattern():
    # 그래프 · 에이전트 폼 둘 — 하나라도 빠지면 형식 검사가 조용히 꺼진다
    assert len(_name_patterns()) == 2


@pytest.mark.parametrize("pattern", _name_patterns())
def test_name_pattern_has_no_construct_invalid_under_the_v_flag(pattern):
    for body in _class_bodies(pattern):
        # v 플래그: 클래스 안의 이스케이프 안 된 ( ) [ ] { } / | - (범위 구문 밖) 은 무효
        assert not re.search(r"(?<!\\)[()\[\]{}/|]", body), body
        assert not re.search(r"(?<![\w\\])-|-(?![\w])", body), body
        assert not re.search(r"([&!#$%*+,.:;<=>?@^`~-])\1", body)  # 이중 문장부호
    outside = re.sub(r"\[(?:\\.|[^\]\\])*\]", "", pattern)
    assert "\\-" not in outside  # v/u 모드에서 클래스 밖 `\-` 는 구문 오류


NAME_CASES = [
    "a", "abc", "a1", "1a", "123", "a-b", "a-b-c", "a1-2b", "-a", "a-", "a--b", "-", "--",
    "", "A", "aB", "a_b", "a b", "a.b", "a-B", " a", "a\n", "é",
]  # fmt: skip


@pytest.mark.parametrize("pattern", _name_patterns())
@pytest.mark.parametrize("value", NAME_CASES)
def test_name_pattern_agrees_with_the_server_rule(pattern, value):
    from aaestro.core.manifest import NAME_PATTERN

    # HTML pattern 은 전체 일치 — Python 에서는 fullmatch 로 흉내 (`$` 의 개행 허용을 피한다)
    browser = re.fullmatch(pattern, value) is not None
    server = NAME_PATTERN.match(value) is not None and not value.endswith("\n")
    assert browser == server, value


def test_the_agent_editor_shows_what_its_form_does_not_cover():
    """숨은 선언 영역과 모델 변경 경고는 client.js 의 판단을 app.js 가 그리기만 한다 (#388)."""
    app = (UI_ROOT / "app.js").read_text(encoding="utf-8")
    html = (UI_ROOT / "index.html").read_text(encoding="utf-8")

    assert "agentBase(form.name)" in app  # 저장과 같은 원본 규칙
    assert "hiddenDeclarations(base" in app and "modelChangeNotices(base" in app
    assert 'id="agent-hidden" hidden' in html and 'id="agent-notices"' in html
    assert "innerHTML" not in app.split("function refreshAgentHidden")[1].split("\n}")[0]


def _leaves(value, path=()):
    """null · 빈 값을 뺀 리프의 (경로, 값) — 서버가 채우는 기본값만 남긴다."""
    if isinstance(value, dict):
        for key, child in value.items():
            yield from _leaves(child, (*path, key))
    elif value not in (None, [], ""):
        yield path, value


def test_the_agent_defaults_constant_matches_the_manifest_schema():
    """`AGENT_DEFAULTS` 는 스키마의 실제 기본값이다 — 한쪽이 바뀌면 실패한다 (#388)."""
    source = (UI_ROOT / "client.js").read_text(encoding="utf-8")
    literal = source.split("export const AGENT_DEFAULTS = ", 1)[1].split(";\n", 1)[0]
    defaults = json.loads(literal)

    minimal = {
        "apiVersion": "aaestro/v1",
        "kind": "Agent",
        "metadata": {"name": "a", "version": "0.1.0"},
        "spec": {
            "model": {"provider": "anthropic", "name": "x"},
            "promptset": {"ref": "promptsets/a@0.1.0"},
            "mcp": {"servers": [{"name": "f", "transport": "stdio", "command": ["x"]}]},
        },
    }
    dump = AgentManifest.model_validate(minimal).model_dump(mode="json")
    server = dump["spec"]["mcp"]["servers"][0]
    # 폼이 다루는 키(provider · name · ref · enabled)와 필수 값·항목은 기본값이 아니다
    form_keys = {
        ("model", "provider"),
        ("model", "name"),
        ("promptset", "ref"),
        ("a2a", "enabled"),
        ("mcp", "servers"),
    }
    server_scalars = {k: v for k, v in server.items() if v not in (None, [], "")}
    expected = {
        path: value
        for path, value in _leaves({k: v for k, v in dump["spec"].items() if k != "mcp"})
        if path not in form_keys
    }
    actual = dict(_leaves(defaults["spec"]))

    assert actual == expected
    assert defaults["memory_space"] == {"mode": MemorySpaceRef.model_fields["mode"].default.value}
    assert {
        k: v for k, v in server_scalars.items() if k not in ("name", "transport", "command")
    } == defaults["mcp_server"]
