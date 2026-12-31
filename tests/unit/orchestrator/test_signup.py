"""Invite-code signup and the user role that reaches no operator route (#1104)."""

from __future__ import annotations

import re
import sqlite3
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import httpx
import pytest
import structlog
from fastapi.routing import APIRoute
from pydantic import ValidationError
from structlog.testing import capture_logs

from aaestro.access.registry import AccessRegistry
from aaestro.access.store import InMemoryAccessStore
from aaestro.catalog import Catalog
from aaestro.config import OrchestratorConfig
from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.observability.metrics import Metrics
from aaestro.orchestrator import login as login_module
from aaestro.orchestrator.accounts import SqliteAccountStore
from aaestro.orchestrator.control import (
    LOGIN_ROUTES,
    OPEN_PREFIXES,
    OPEN_ROUTES,
    SIGNUP_ROUTES,
    create_app,
)
from aaestro.orchestrator.login import (
    SESSION_COOKIE,
    LoginOutcome,
    Logins,
    Role,
    hash_password,
)
from aaestro.orchestrator.runstore import InMemoryRunStore
from tests.fixtures.access import STEWARD, access_workspace
from tests.fixtures.refusals import refusal
from tests.unit.orchestrator.test_accounts import CORRUPTIONS, MARKER, corrupt_row

if TYPE_CHECKING:
    from pathlib import Path

    from fastapi import FastAPI

TOKEN = "control-secret"  # noqa: S105 — 테스트 토큰
OPERATOR = {"authorization": f"Bearer {TOKEN}"}
OWNER = "operator"
OWNER_PASSWORD = "fake-pass-1101"  # noqa: S105 — 가짜 비밀번호
PASSWORD = "fake-signup-pass-1104"  # noqa: S105 — 가짜 비밀번호
SAME_ORIGIN = {"x-aaestro-request": "1"}


@pytest.fixture(autouse=True)
def fresh_logger(monkeypatch):
    monkeypatch.setattr(login_module, "log", structlog.get_logger("test"))


@pytest.fixture(scope="module")
def users() -> dict[str, str]:
    return {OWNER: hash_password(OWNER_PASSWORD)}


@pytest.fixture
def accounts(tmp_path: Path) -> SqliteAccountStore:
    return SqliteAccountStore(tmp_path / "accounts.db")


@pytest.fixture
def logins(users, accounts) -> Logins:
    return Logins(users, ttl_s=60, accounts=accounts, signup_max_accounts=10)


def client(app: FastAPI) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://cp", headers=SAME_ORIGIN
    )


def plain(logins: Logins | None) -> FastAPI:
    return create_app(InMemoryRunStore(), token=TOKEN, logins=logins)


async def signed_up(api: httpx.AsyncClient, accounts: SqliteAccountStore, name: str) -> str:
    form = {"code": accounts.issue_invite().code, "username": name, "password": PASSWORD}
    response = await api.post("/v1/signup", json=form)
    assert response.status_code == 204, response.text
    return response.cookies[SESSION_COOKIE]


# --- 가입 --------------------------------------------------------------------------


async def test_signup_valid_code_returns_204_and_a_user_session(logins, accounts):
    async with client(plain(logins)) as api:
        await signed_up(api, accounts, "alice")
        status = (await api.get("/v1/login")).json()

    assert status == {"enabled": True, "signup": True, "user": "alice", "role": "user"}


async def test_login_status_says_signup_is_on_before_any_session(logins):
    async with client(plain(logins)) as api:
        status = (await api.get("/v1/login")).json()

    assert status == {"enabled": True, "signup": True, "user": None, "role": None}


async def test_signup_used_expired_and_unknown_codes_get_the_same_401(logins, accounts):
    used = accounts.issue_invite().code
    accounts.create("bob", "x", used, max_accounts=10)
    expired = accounts.issue_invite(ttl_s=1).code

    async def attempt(api: httpx.AsyncClient, code: str, name: str) -> httpx.Response:
        return await api.post(
            "/v1/signup", json={"code": code, "username": name, "password": PASSWORD}
        )

    async with client(plain(logins)) as api:
        # 사용된 코드와 모르는 코드는 만료 전에 — 사용 완료 자체가 거절 사유인지 본다
        answers = [await attempt(api, used, "c1"), await attempt(api, "never-issued", "c3")]
        accounts.clock = lambda: 10**12  # type: ignore[method-assign]
        answers.append(await attempt(api, expired, "c2"))  # 쓰지 않은 코드가 만료만 됨

    assert len({(r.status_code, r.content) for r in answers}) == 1
    assert (answers[0].status_code, answers[0].json()) == (
        401,
        refusal("forbidden", "LOGIN_003", "invalid invite code"),
    )
    assert not any(sent in answers[0].text for sent in (used, "never-issued", expired, PASSWORD))


async def test_signup_session_lifetime_counts_from_issue_not_from_the_attempt(
    users, accounts, monkeypatch
):
    clock = SimpleNamespace(now=1_000.0)
    logins = Logins(
        users, ttl_s=60, clock=lambda: clock.now, accounts=accounts, signup_max_accounts=10
    )
    real_hash = login_module.hash_password

    def slow_hash(password: str) -> str:  # 해시가 ttl 대부분을 먹는다
        clock.now += 50
        return real_hash(password)

    monkeypatch.setattr(login_module, "hash_password", slow_hash)
    result = await logins.signup(accounts.issue_invite().code, "alice", PASSWORD)
    assert result.session is not None

    clock.now += 59
    assert await logins.session_of(result.session) == ("alice", Role.USER)
    clock.now += 1
    assert await logins.session_of(result.session) is None


async def test_signup_name_in_the_account_file_is_refused(logins, accounts):
    form = {"code": accounts.issue_invite().code, "username": OWNER, "password": PASSWORD}
    async with client(plain(logins)) as api:
        response = await api.post("/v1/signup", json=form)

    assert (response.status_code, response.json()) == (
        409,
        refusal("validation", "LOGIN_004", "username is taken"),
    )
    assert not any(sent in response.text for sent in form.values())
    assert accounts.credentials(OWNER) is None


async def test_signup_over_the_limit_returns_403(users, accounts):
    logins = Logins(users, ttl_s=60, accounts=accounts, signup_max_accounts=1)
    async with client(plain(logins)) as api:
        await signed_up(api, accounts, "alice")
        form = {"code": accounts.issue_invite().code, "username": "bob", "password": PASSWORD}
        response = await api.post("/v1/signup", json=form)

    assert (response.status_code, response.json()) == (
        403,
        refusal("forbidden", "LOGIN_005", "signup limit reached"),
    )
    assert not any(sent in response.text for sent in form.values())


async def test_signup_over_the_hash_cap_returns_429_with_retry_after(logins, accounts, monkeypatch):
    monkeypatch.setattr(login_module, "MAX_CONCURRENT_HASHES", 0)
    form = {"code": accounts.issue_invite().code, "username": "alice", "password": PASSWORD}
    async with client(plain(logins)) as api:
        response = await api.post("/v1/signup", json=form)

    assert (response.status_code, response.headers["retry-after"], response.json()) == (
        429,
        "1",
        refusal("rate_limit", "LOGIN_002", "login busy, retry shortly", kind="busy"),
    )
    assert not any(sent in response.text for sent in form.values())


@pytest.mark.parametrize(
    ("form", "field"),
    [
        pytest.param({"username": "alice", "password": "short-11ch"}, "password", id="short"),
        pytest.param({"username": "Alice!", "password": PASSWORD}, "username", id="pattern"),
        pytest.param({"username": "alice\n", "password": PASSWORD}, "username", id="newline"),
        pytest.param({"username": ".", "password": PASSWORD}, "username", id="dot"),
        pytest.param({"username": "..", "password": PASSWORD}, "username", id="dotdot"),
        pytest.param(
            {"username": "alice", "password": PASSWORD, "extra": 1}, "extra", id="unknown"
        ),
    ],
)
async def test_signup_malformed_body_returns_val_002(logins, accounts, form, field):
    async with client(plain(logins)) as api:
        response = await api.post("/v1/signup", json={"code": accounts.issue_invite().code, **form})

    body = response.json()["error"]
    assert response.status_code == 400
    assert body["code"] == ErrorCode.VAL_002
    assert field in {e["field"] for e in body["details"]["errors"]}
    assert "Alice!" not in response.text and "short-11ch" not in response.text


@pytest.mark.parametrize("name", ["...", "a.b", ".a", "a."])
async def test_signup_names_that_do_not_fold_in_a_path_are_accepted(logins, accounts, name):
    async with client(plain(logins)) as api:
        await signed_up(api, accounts, name)


async def test_signup_dot_name_keeps_the_invite_unspent(logins, accounts):
    code = accounts.issue_invite().code
    async with client(plain(logins)) as api:
        response = await api.post(
            "/v1/signup", json={"code": code, "username": "..", "password": PASSWORD}
        )
        assert response.status_code == 400
        retry = await api.post(
            "/v1/signup", json={"code": code, "username": "alice", "password": PASSWORD}
        )

    assert retry.status_code == 204


async def test_signup_without_the_request_header_returns_400(logins, accounts):
    form = {"code": accounts.issue_invite().code, "username": "alice", "password": PASSWORD}
    async with client(plain(logins)) as api:
        response = await api.post("/v1/signup", json=form, headers={"x-aaestro-request": ""})

    assert response.status_code == 400
    assert accounts.credentials("alice") is None


async def test_signup_disabled_answers_like_a_nonexistent_route(users, accounts):
    logins = Logins(users, ttl_s=60, accounts=accounts)  # 가입 상한 없음 = 가입 꺼짐
    form = {"code": accounts.issue_invite().code, "username": "alice", "password": PASSWORD}
    async with client(plain(logins)) as api:
        anonymous = await api.post("/v1/signup", json=form)
        unknown = await api.post("/v1/nowhere", json=form)
        authed = await api.post("/v1/signup", json=form, headers=OPERATOR)
        missing = await api.post("/v1/nowhere", json=form, headers=OPERATOR)

    assert (anonymous.status_code, anonymous.content) == (unknown.status_code, unknown.content)
    assert anonymous.status_code == 401
    assert (authed.status_code, authed.content) == (missing.status_code, missing.content)
    assert authed.status_code == 404
    assert accounts.credentials("alice") is None


async def test_signup_logs_carry_no_password_code_or_cookie(logins, accounts):
    code = accounts.issue_invite().code
    async with client(plain(logins)) as api:
        with capture_logs() as logs:
            refused = await api.post(
                "/v1/signup", json={"code": "bad-code", "username": "zed", "password": PASSWORD}
            )
            done = await api.post(
                "/v1/signup", json={"code": code, "username": "alice", "password": PASSWORD}
            )

    text = repr(logs)
    assert refused.status_code == 401 and done.status_code == 204
    assert PASSWORD not in text and code not in text and "bad-code" not in text
    assert done.cookies[SESSION_COOKIE] not in text
    assert {"signup refused", "signup succeeded"} <= {e["event"] for e in logs}


# --- 로그인 · 역할 ------------------------------------------------------------------


async def test_login_store_account_gets_a_user_session(logins, accounts):
    async with client(plain(logins)) as api:
        await signed_up(api, accounts, "alice")
        api.cookies.clear()
        response = await api.post("/v1/login", json={"username": "alice", "password": PASSWORD})
        status = (await api.get("/v1/login")).json()

    assert response.status_code == 204
    assert status["role"] == "user"
    assert await logins.session_of(response.cookies[SESSION_COOKIE]) == ("alice", Role.USER)


async def test_login_file_account_session_stays_operator(logins):
    async with client(plain(logins)) as api:
        response = await api.post("/v1/login", json={"username": OWNER, "password": OWNER_PASSWORD})
        runs = await api.get("/v1/runs")

    assert await logins.session_of(response.cookies[SESSION_COOKIE]) == (OWNER, Role.OPERATOR)
    assert runs.status_code == 200


async def test_logout_user_session_ends_it(logins, accounts):
    async with client(plain(logins)) as api:
        session = await signed_up(api, accounts, "alice")
        response = await api.post("/v1/logout")
        status = (await api.get("/v1/login")).json()

    assert response.status_code == 204
    assert status["user"] is None
    assert await logins.session_of(session) is None


# --- user 세션은 운영자 라우트에 닿지 않는다 ---------------------------------------------


def declared_routes(app: FastAPI) -> list[tuple[str, str]]:
    def walk(routes: list[Any]) -> list[tuple[str, str]]:
        found = []
        for route in routes:
            original = getattr(route, "original_router", None)
            if original is not None:
                found += walk(original.routes)
            elif isinstance(route, APIRoute):
                found += [(method, route.path) for method in sorted(route.methods)]
        return found

    return walk(app.router.routes)


def full_app(tmp_path: Path, logins: Logins, *, token: str | None = TOKEN) -> FastAPI:
    registry = AccessRegistry(
        store=InMemoryAccessStore(),
        catalog=Catalog.under(access_workspace(tmp_path)),
        stewards=frozenset({STEWARD}),
    )
    return create_app(
        InMemoryRunStore(),
        resume=lambda _run: None,
        catalog=registry.catalog,
        token=token,
        author=SimpleNamespace(),  # type: ignore[arg-type]
        builder=SimpleNamespace(),  # type: ignore[arg-type]
        deployments=SimpleNamespace(sidecar_hosts=lambda d, a: {}),  # type: ignore[arg-type]
        runs=SimpleNamespace(feedback=None),  # type: ignore[arg-type]
        access=registry,
        enforcer_token="enforcer-token",  # noqa: S106 — 테스트 토큰
        direct=SimpleNamespace(),  # type: ignore[arg-type]
        channel_token="channel-token",  # noqa: S106 — 테스트 토큰
        tasks=SimpleNamespace(),  # type: ignore[arg-type]
        logins=logins,
    )


# user 세션도 닿는 라우트 (#1108 · #1109) — 자기 선언 · 게시된 모듈 · 자기 배포. 나머지는 401
USER_ROUTES = frozenset(
    {
        ("GET", "/v1/agents"),
        ("GET", "/v1/agents/{name}"),
        ("GET", "/v1/agents/{name}/external-access"),
        ("GET", "/v1/graphs"),
        ("GET", "/v1/graphs/{name}"),
        ("GET", "/v1/groups"),
        ("GET", "/v1/groups/{name}"),
        ("GET", "/v1/modules/{module_type}"),
        ("GET", "/v1/modules/{module_type}/{name}/{version}"),
        ("POST", "/v1/validate"),
        ("PUT", "/v1/declarations"),
        ("POST", "/v1/graphs"),
        ("POST", "/v1/agents"),
        ("PUT", "/v1/graphs/{name}"),
        ("DELETE", "/v1/graphs/{name}"),
        ("PUT", "/v1/agents/{name}"),
        ("DELETE", "/v1/agents/{name}"),
        ("POST", "/v1/deployments"),
        ("GET", "/v1/deployments"),
        ("GET", "/v1/deployments/{deployment_id}"),
        ("DELETE", "/v1/deployments/{deployment_id}"),
    }
)


def is_open(method: str, path: str) -> bool:
    if (method, path) in OPEN_ROUTES | LOGIN_ROUTES | SIGNUP_ROUTES:
        return True
    return any(method == m and path.startswith(prefix) for m, prefix in OPEN_PREFIXES)


async def test_user_session_every_protected_route_returns_401(tmp_path, logins, accounts):
    app = full_app(tmp_path, logins)
    answers = await _user_session_answers(app, accounts)

    reached = {key: r.status_code for key, r in answers.items() if r.status_code != 401}
    assert reached == {}
    # 자격 없는 요청과 같은 401 이다 — 역할을 드러내지 않는다
    assert {r.content for r in answers.values()} == {
        (await _anonymous(app, *next(iter(answers)))).content
    }


async def test_user_session_without_a_control_token_still_returns_401(tmp_path, logins, accounts):
    """토큰 없는 구성에서도 user 세션은 운영자 라우트에 닿지 않는다 — 설정 검증에 기대지 않는다."""
    app = full_app(tmp_path, logins, token=None)
    answers = await _user_session_answers(app, accounts)

    # 401 이 아닌 것은 에이전트 신원을 스스로 보는 access 라우트뿐이다 — 자격 없는 요청과 같은 거절
    others = {key: r for key, r in answers.items() if r.status_code != 401}
    assert all(path.startswith("/v1/access/") for _, path in others)
    for (method, path), response in others.items():
        anonymous = await _anonymous(app, method, path)
        assert (response.status_code, response.content) == (403, anonymous.content)
    # 운영자 라우트의 401 은 토큰이 있을 때 자격 없는 요청이 받는 것과 같다
    with_token = full_app(tmp_path / "with-token", logins)
    refused = (await _anonymous(with_token, "GET", "/v1/runs")).content
    assert answers[("GET", "/v1/runs")].content == refused
    assert answers[("POST", "/v1/runs/{run_id}/steer")].content == refused


async def test_no_control_token_anonymous_and_operator_session_still_reach_routes(tmp_path, logins):
    """대조군 — 토큰 없는 구성의 자격 없는 요청 · operator 세션 동작은 그대로다."""
    app = full_app(tmp_path, logins, token=None)
    probes = [("GET", "/v1/runs"), ("GET", "/v1/catalog"), ("POST", "/v1/runs/x/steer")]
    async with client(app) as api:
        anonymous = [(await api.request(m, p, json={})).status_code for m, p in probes]
        login = await api.post("/v1/login", json={"username": OWNER, "password": OWNER_PASSWORD})
        assert login.status_code == 204
        by_session = [(await api.request(m, p, json={})).status_code for m, p in probes]

    assert 401 not in anonymous
    assert by_session == anonymous


async def test_user_session_without_a_control_token_keeps_open_routes(logins, accounts):
    app = create_app(InMemoryRunStore(), token=None, logins=logins)
    async with client(app) as api:
        await signed_up(api, accounts, "alice")
        status = await api.get("/v1/login")
        ui = await api.get("/ui")
        logout = await api.post("/v1/logout")

    assert status.status_code == 200
    assert status.json()["role"] == "user"
    assert ui.status_code != 401
    assert logout.status_code == 204


async def _user_session_answers(
    app: FastAPI, accounts: SqliteAccountStore
) -> dict[tuple[str, str], httpx.Response]:
    declared = declared_routes(app)
    assert set(declared) >= USER_ROUTES  # 빼는 목록이 실제 라우트다 — 이름이 바뀌어 헛돌지 않게
    routes = [(m, p) for m, p in declared if not is_open(m, p) and (m, p) not in USER_ROUTES]
    assert len(routes) > 40  # 앱이 선택 구성 요소를 다 실었다 — 빈 목록으로 통과하지 않게
    async with client(app) as api:
        await signed_up(api, accounts, "alice")
        return {
            (method, path): (await api.request(method, re.sub(r"\{[^}]+\}", "x", path), json={}))
            for method, path in routes
        }


async def _anonymous(app: FastAPI, method: str, path: str) -> httpx.Response:
    async with client(app) as api:
        return await api.request(method, re.sub(r"\{[^}]+\}", "x", path), json={})


async def test_operator_session_gets_what_the_operator_token_gets(tmp_path, logins):
    """대조군 — 같은 앱에서 operator 세션은 운영자 토큰과 같은 상태를 받는다."""
    app = full_app(tmp_path, logins)
    probes = [("GET", "/v1/runs"), ("GET", "/v1/catalog"), ("POST", "/v1/runs/x/steer")]
    async with client(app) as api:
        login = await api.post("/v1/login", json={"username": OWNER, "password": OWNER_PASSWORD})
        assert login.status_code == 204
        by_session = [(await api.request(m, p, json={})).status_code for m, p in probes]
        api.cookies.clear()
        by_token = [
            (await api.request(m, p, json={}, headers=OPERATOR)).status_code for m, p in probes
        ]

    assert by_session == by_token
    assert 401 not in by_session


# --- 계정 저장소 장애 (#1247) -----------------------------------------------------------

NAMES = [OWNER, "nobody", "alice"]
FAILURES = "aaestro_login_store_failures_total"


def store_error(*_args: object, **_kwargs: object) -> None:
    raise AaestroError(
        category=ErrorCategory.STORAGE,
        code=ErrorCode.STOR_003,
        message="account store read failed",
        retryable=True,
        details={"path": "/srv/secret/accounts.db"},
    )


def drop_table(accounts: SqliteAccountStore) -> None:
    """실제 영구 장애 — 이미 열린 저장소의 테이블을 다른 연결이 지운다."""
    with sqlite3.connect(accounts.path) as conn:
        conn.execute("DROP TABLE accounts")


def break_store(accounts: SqliteAccountStore, monkeypatch, fault: str) -> None:
    if fault == "permanent":
        drop_table(accounts)
        return
    monkeypatch.setattr(accounts, "credentials", store_error)
    monkeypatch.setattr(accounts, "session_epoch", store_error)


async def sign_up_alice(logins: Logins, accounts: SqliteAccountStore) -> None:
    await logins.signup(accounts.issue_invite().code, "alice", PASSWORD)


@pytest.mark.parametrize("fault", ["permanent", "transient"])
async def test_login_during_store_outage_answers_every_name_alike(
    logins, accounts, monkeypatch, fault
):
    await sign_up_alice(logins, accounts)
    await logins.signup(accounts.issue_invite().code, "bob", PASSWORD)
    assert await logins.set_active("bob", active=False)
    break_store(accounts, monkeypatch, fault)
    attempts = [(name, "wrong-password") for name in [*NAMES, "white space", "한글"]]
    attempts += [("alice", PASSWORD), ("bob", PASSWORD)]

    async with client(plain(logins)) as api:
        answers = []
        for name, password in attempts:
            r = await api.post("/v1/login", json={"username": name, "password": password})
            answers.append((r.status_code, r.content, sorted(r.headers.multi_items())))

    status, body, _ = answers[0]
    assert answers == [answers[0]] * len(attempts)
    assert status == 401 and b"LOGIN_001" in body
    assert str(accounts.path).encode() not in body and b"/srv/secret" not in body


@pytest.mark.parametrize("down", [False, True], ids=["healthy", "outage"])
async def test_every_wrong_attempt_hashes_reads_and_hashes_in_that_order(
    logins, accounts, monkeypatch, down
):
    await sign_up_alice(logins, accounts)
    real_read, real_verify = accounts.credentials, login_module._verify
    events: list[tuple[str, int]] = []  # (사건, 그때 쥔 해시 슬롯 수)

    def read(name: str):
        events.append(("read", logins._hashing))
        return store_error() if down else real_read(name)

    def verify(parsed, password):
        events.append(("hash", logins._hashing))
        return real_verify(parsed, password)

    monkeypatch.setattr(accounts, "credentials", read)
    monkeypatch.setattr(login_module, "_verify", verify)
    for name in NAMES:
        events.clear()
        await logins.login(name, "wrong-password")

        assert events == [("hash", 1), ("read", 1), ("hash", 1)], name


async def test_a_stored_row_under_an_operator_name_cannot_log_in(logins, accounts):
    accounts.create(OWNER, hash_password(PASSWORD), accounts.issue_invite().code, max_accounts=10)

    result = await logins.login(OWNER, PASSWORD)

    assert (result.outcome, result.session, logins._sessions) == (LoginOutcome.FAILED, None, {})


async def test_matching_the_dummy_hash_opens_no_session(logins):
    """더미 해시가 맞아도 모르는 이름에 세션 (기본 역할이 operator) 을 주지 않는다."""
    logins._dummy = login_module._must_parse(hash_password("dummy-pass"))

    result = await logins.login("nobody", "dummy-pass")

    assert (result.outcome, logins._sessions) == (LoginOutcome.FAILED, {})


async def test_operator_logs_in_during_store_outage_without_reading_it(
    logins, accounts, monkeypatch
):
    await sign_up_alice(logins, accounts)  # 저장소를 연 뒤에 테이블을 지운다
    drop_table(accounts)
    reads: list[str] = []
    real_read = accounts.credentials

    def read(name: str):
        reads.append(name)
        return real_read(name)

    monkeypatch.setattr(accounts, "credentials", read)

    async with client(plain(logins)) as api:
        response = await api.post("/v1/login", json={"username": OWNER, "password": OWNER_PASSWORD})

    assert response.status_code == 204
    assert reads == []


async def test_epoch_read_failure_after_a_match_fails_the_login(users, accounts, monkeypatch):
    metrics = Metrics()
    logins = Logins(users, accounts=accounts, signup_max_accounts=10, metrics=metrics)
    await sign_up_alice(logins, accounts)
    logins._sessions.clear()
    monkeypatch.setattr(accounts, "session_epoch", store_error)

    result = await logins.login("alice", PASSWORD)

    assert (result.outcome, result.session, logins._sessions) == (LoginOutcome.FAILED, None, {})
    assert metrics.registry.get_sample_value(FAILURES, {"op": "login"}) == 1


async def test_store_failure_is_logged_and_counted_without_secrets(users, accounts):
    metrics = Metrics()
    logins = Logins(users, accounts=accounts, signup_max_accounts=10, metrics=metrics)
    sample = metrics.registry.get_sample_value
    assert [sample(FAILURES, {"op": op}) for op in ("login", "signup")] == [0, 0]
    await sign_up_alice(logins, accounts)
    drop_table(accounts)

    with capture_logs() as logs:
        await logins.login("nobody", "wrong-password")

    assert [e for e in logs if e["event"] == "account store failed"] == [
        {
            "event": "account store failed",
            "log_level": "warning",
            "op": "login",
            "error_code": "STOR_003",
        }
    ]
    assert {"event": "login failed", "log_level": "warning", "username": "unknown"} in logs
    text = repr(logs)
    assert all(v not in text for v in ("nobody", "wrong-password", str(accounts.path)))
    assert sample(FAILURES, {"op": "login"}) == 1


def test_without_an_account_store_the_failure_counter_is_not_exposed(users):
    metrics = Metrics()
    Logins(users, metrics=metrics)

    assert metrics.registry.get_sample_value(FAILURES, {"op": "login"}) is None


@pytest.mark.parametrize(("retryable", "status"), [(False, 500), (True, 503)])
async def test_signup_store_failure_keeps_its_status_without_the_path(
    users, accounts, monkeypatch, retryable, status
):
    metrics = Metrics()
    logins = Logins(users, accounts=accounts, signup_max_accounts=10, metrics=metrics)

    def failing(*_args: object, **_kwargs: object) -> None:
        raise AaestroError(
            category=ErrorCategory.STORAGE,
            code=ErrorCode.STOR_003,
            message="account store write failed",
            retryable=retryable,
            details={"path": str(accounts.path)},
        )

    monkeypatch.setattr(accounts, "create", failing)
    form = {"code": "some-invite-code", "username": "alice", "password": PASSWORD}

    with capture_logs() as logs:
        async with client(plain(logins)) as api:
            response = await api.post("/v1/signup", json=form)

    error = response.json()["error"]
    assert response.status_code == status
    assert (error["code"], error["retryable"], error["details"]) == ("STOR_003", retryable, {})
    assert str(accounts.path) not in response.text and "alice" not in response.text
    assert [e for e in logs if e["event"] == "account store failed"] == [
        {
            "event": "account store failed",
            "log_level": "warning",
            "op": "signup",
            "error_code": "STOR_003",
        }
    ]
    assert str(accounts.path) not in repr(logs) and "alice" not in repr(logs)
    assert metrics.registry.get_sample_value(FAILURES, {"op": "signup"}) == 1


# --- 손상된 계정 행 (#1255) ---------------------------------------------------------


@pytest.mark.parametrize(("column", "value"), CORRUPTIONS)
async def test_login_corrupted_row_answers_like_an_unknown_name(users, accounts, column, value):
    metrics = Metrics()
    logins = Logins(users, accounts=accounts, signup_max_accounts=10, metrics=metrics)
    await sign_up_alice(logins, accounts)
    await logins.signup(accounts.issue_invite().code, "bob", PASSWORD)
    corrupt_row(accounts, "alice", column, value)

    async with client(plain(logins)) as api:

        async def attempt(name: str, password: str) -> tuple[int, bytes, list[tuple[str, str]]]:
            r = await api.post("/v1/login", json={"username": name, "password": password})
            return r.status_code, r.content, sorted(r.headers.multi_items())

        unknown = await attempt("nobody", "wrong-password")
        with capture_logs() as logs:
            corrupted = [await attempt("alice", p) for p in ("wrong-password", PASSWORD)]
        healthy_wrong = await attempt("bob", "wrong-password")
        healthy = await attempt("bob", PASSWORD)

    assert [*corrupted, healthy_wrong] == [unknown] * 3
    assert unknown[0] == 401 and healthy[0] == 204
    failed = {"event": "account store failed", "log_level": "warning", "op": "login"}
    assert [e for e in logs if e["event"] == "account store failed"] == [
        {**failed, "error_code": "STOR_003"}
    ] * 2
    assert metrics.registry.get_sample_value(FAILURES, {"op": "login"}) == 2
    text = repr(logs)
    hidden = ("alice", "wrong-password", PASSWORD, MARKER, str(accounts.path))
    assert all(v not in text for v in hidden)


async def test_session_of_a_corrupted_row_is_unknown_until_the_row_is_repaired(
    tmp_path, logins, accounts
):
    async with client(full_app(tmp_path, logins)) as api:
        await signed_up(api, accounts, "alice")
        corrupt_row(accounts, "alice", "session_epoch", MARKER)
        down = (await api.get("/v1/login")).json()
        refused = await api.get("/v1/agents")
        corrupt_row(accounts, "alice", "session_epoch", 0)
        back = (await api.get("/v1/login")).json()
        served = await api.get("/v1/agents")

    assert (down["user"], down["unavailable"], refused.status_code) == (None, True, 401)
    assert (back["user"], served.status_code) == ("alice", 200)


# --- 설정 ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "settings",
    [
        pytest.param({"signup_enabled": True}, id="signup-without-stores"),
        pytest.param(
            {"signup_enabled": True, "login_users_file": "/etc/u"}, id="signup-without-store"
        ),
        pytest.param({"account_store": "/var/a.db", "control_token": "t"}, id="no-users-file"),
        pytest.param(
            {"account_store": "/var/a.db", "login_users_file": "/etc/u"}, id="no-control-token"
        ),
        pytest.param(
            {"account_store": ":memory:", "login_users_file": "/etc/u", "control_token": "t"},
            id="in-memory",
        ),
    ],
)
def test_orchestrator_config_signup_without_its_parts_is_refused(settings):
    with pytest.raises(ValidationError):
        OrchestratorConfig(**settings)


def test_orchestrator_config_signup_with_its_parts_is_accepted():
    config = OrchestratorConfig(
        signup_enabled=True,
        account_store="/var/a.db",
        login_users_file="/etc/u",
        control_token="t",  # noqa: S106 — 테스트 토큰
    )

    assert (config.signup_max_accounts, OrchestratorConfig().signup_enabled) == (100, False)


async def test_user_session_cannot_approve_a_pending_grant(tmp_path, logins, accounts):
    """사용자 세션은 대기 중인 부여를 승인하지 못한다 — 실제 대기 기록으로 본다 (#1183)."""
    from aaestro.access.model import Effect, Mode, ResourceKind
    from tests.fixtures.access import KNOWLEDGE, WORKER

    registry = AccessRegistry(
        store=InMemoryAccessStore(),
        catalog=Catalog.under(access_workspace(tmp_path)),
        stewards=frozenset({STEWARD}),
        user_owned=lambda name: name == WORKER,
    )
    pending = registry.grant(
        registry.issue_identity(STEWARD, "dep-1"),
        WORKER,
        ResourceKind.MEMORY,
        KNOWLEDGE,
        mode=Mode.RO,
        ttl_s=60,
        reason="r",
        requested_by=WORKER,
    )
    app = create_app(
        InMemoryRunStore(),
        catalog=registry.catalog,
        token=TOKEN,
        access=registry,
        enforcer_token="enforcer-token",  # noqa: S106 — 테스트 토큰
        logins=logins,
    )
    async with client(app) as api:
        await signed_up(api, accounts, "alice")
        response = await api.post(f"/v1/access/rules/{pending.rule_id}/approve")

    assert pending.effect is Effect.PENDING
    assert response.status_code == 401
    assert registry.store.rule(pending.rule_id).lifted_at is None
    assert not registry.decide(WORKER, ResourceKind.MEMORY, KNOWLEDGE, Mode.RO).allowed


async def test_user_session_and_channel_token_cannot_list_pending_grants(
    tmp_path, logins, accounts
):
    """승인 대기 부여 목록은 운영자만 본다 (#1207)."""
    app = full_app(tmp_path, logins)
    async with client(app) as api:
        await signed_up(api, accounts, "alice")
        by_session = await api.get("/v1/access/pending-grants")
        by_channel = await api.get(
            "/v1/access/pending-grants", headers={"Authorization": "Bearer channel-token"}
        )
        by_operator = await api.get(
            "/v1/access/pending-grants", headers={"Authorization": f"Bearer {TOKEN}"}
        )

    assert by_session.status_code == 401
    assert by_channel.status_code in (401, 403)
    assert by_operator.status_code == 200
