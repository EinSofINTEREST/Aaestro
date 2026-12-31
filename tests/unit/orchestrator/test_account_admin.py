"""Operator invite and account administration, and session revocation on deactivation (#1105)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import threading
from typing import TYPE_CHECKING, Any

import httpx
import pytest
import structlog
from structlog.testing import capture_logs

from aaestro.cli.main import main
from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.orchestrator import control as control_module
from aaestro.orchestrator import login as login_module
from aaestro.orchestrator.accounts import MAX_INVITE_TTL_S, SqliteAccountStore
from aaestro.orchestrator.control import create_app
from aaestro.orchestrator.login import SESSION_COOKIE, Logins, Role, hash_password
from aaestro.orchestrator.runstore import InMemoryRunStore
from tests.unit.cli.test_control import serving
from tests.unit.orchestrator.test_accounts import MARKER, BadText, damage
from tests.unit.orchestrator.test_signup import declared_routes, full_app, is_open

if TYPE_CHECKING:
    from pathlib import Path

    from fastapi import FastAPI

TOKEN = "control-secret"  # noqa: S105 — 테스트 토큰
OPERATOR = {"authorization": f"Bearer {TOKEN}"}
OWNER = "operator"
OWNER_PASSWORD = "fake-pass-1101"  # noqa: S105 — 가짜 비밀번호
PASSWORD = "fake-signup-pass-1105"  # noqa: S105 — 가짜 비밀번호
SAME_ORIGIN = {"x-aaestro-request": "1"}
ADMIN_ROUTES = {
    ("POST", "/v1/invites"),
    ("GET", "/v1/invites"),
    ("POST", "/v1/invites/{invite_id}/revoke"),
    ("GET", "/v1/accounts"),
    ("POST", "/v1/accounts/{name}/deactivate"),
    ("POST", "/v1/accounts/{name}/activate"),
    ("GET", "/v1/accounts/{name}/limits"),
    ("PUT", "/v1/accounts/{name}/limits"),
}


@pytest.fixture(autouse=True)
def fresh_logger(monkeypatch):
    monkeypatch.setattr(login_module, "log", structlog.get_logger("test"))
    monkeypatch.setattr(control_module, "log", structlog.get_logger("test"))


@pytest.fixture(scope="module")
def users() -> dict[str, str]:
    return {OWNER: hash_password(OWNER_PASSWORD)}


@pytest.fixture
def accounts(tmp_path: Path) -> SqliteAccountStore:
    return SqliteAccountStore(tmp_path / "accounts.db")


@pytest.fixture
def logins(users, accounts) -> Logins:
    return Logins(users, ttl_s=600, accounts=accounts, signup_max_accounts=10)


def client(app: FastAPI) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://cp", headers=SAME_ORIGIN
    )


def plain(logins: Logins | None) -> FastAPI:
    return create_app(InMemoryRunStore(), token=TOKEN, logins=logins)


async def sign_up(api: httpx.AsyncClient, name: str) -> str:
    issued = await api.post("/v1/invites", json={}, headers=OPERATOR)
    form = {"code": issued.json()["code"], "username": name, "password": PASSWORD}
    response = await api.post("/v1/signup", json=form)
    assert response.status_code == 204, response.text
    api.cookies.clear()
    return response.cookies[SESSION_COOKIE]


async def whoami(api: httpx.AsyncClient, session: str) -> object:
    response = await api.get("/v1/login", cookies={SESSION_COOKIE: session})
    return response.json()["user"]


async def login(api: httpx.AsyncClient, name: str, password: str) -> httpx.Response:
    response = await api.post("/v1/login", json={"username": name, "password": password})
    api.cookies.clear()
    return response


# --- 초대 발급 · 목록 · 폐기 -----------------------------------------------------------


async def test_issue_invite_code_only_in_the_issue_response_not_in_the_list(logins, tmp_path):
    async with client(plain(logins)) as api:
        issued = await api.post("/v1/invites", json={"ttl_s": 3600}, headers=OPERATOR)
        listed = await api.get("/v1/invites", headers=OPERATOR)

    body = issued.json()
    assert issued.status_code == 201
    assert set(body) == {"id", "code", "expires_at"}
    raw = (tmp_path / "accounts.db").read_bytes()
    stored_hash = hashlib.sha256(body["code"].encode()).hexdigest()
    assert stored_hash.encode() in raw  # 대조군 — 해시가 실제로 저장돼 있다
    assert listed.json() == {
        "invites": [
            {
                "id": body["id"],
                "created_at": pytest.approx(body["expires_at"] - 3600),
                "expires_at": body["expires_at"],
                "state": "unused",
                "used_by": None,
                "used_at": None,
            }
        ]
    }
    assert body["code"] not in listed.text and stored_hash not in listed.text


async def test_issue_invite_without_a_body_defaults_to_seven_days(logins, accounts):
    async with client(plain(logins)) as api:
        issued = await api.post("/v1/invites", headers=OPERATOR)

    (row,) = accounts.list_invites()
    assert issued.status_code == 201
    assert row["expires_at"] - row["created_at"] == pytest.approx(7 * 24 * 3600)


@pytest.mark.parametrize(
    "ttl_s",
    [0, -1, MAX_INVITE_TTL_S + 1, True, "3600", 1.5, None],
    ids=["zero", "negative", "over-30-days", "bool", "string", "float", "null"],
)
async def test_issue_invite_bad_ttl_returns_val_002(logins, accounts, ttl_s):
    async with client(plain(logins)) as api:
        response = await api.post("/v1/invites", json={"ttl_s": ttl_s}, headers=OPERATOR)

    assert response.status_code == 400
    assert response.json()["error"]["code"] == ErrorCode.VAL_002
    assert accounts.list_invites() == []


async def test_signup_revoked_code_gets_the_same_401_as_an_unknown_code(logins):
    async with client(plain(logins)) as api:
        issued = (await api.post("/v1/invites", json={}, headers=OPERATOR)).json()
        revoked = await api.post(f"/v1/invites/{issued['id']}/revoke", headers=OPERATOR)
        attempts = [
            await api.post(
                "/v1/signup", json={"code": code, "username": "alice", "password": PASSWORD}
            )
            for code in (issued["code"], "never-issued")
        ]
        listed = (await api.get("/v1/invites", headers=OPERATOR)).json()

    assert (revoked.status_code, revoked.json()) == (200, {"id": issued["id"], "state": "revoked"})
    first, second = attempts
    assert first.status_code == 401
    assert (first.content, dict(first.headers)) == (second.content, dict(second.headers))
    assert listed["invites"][0]["state"] == "revoked"


async def test_revoke_invite_used_code_returns_val_002_already_used(logins):
    async with client(plain(logins)) as api:
        issued = (await api.post("/v1/invites", json={}, headers=OPERATOR)).json()
        form = {"code": issued["code"], "username": "alice", "password": PASSWORD}
        assert (await api.post("/v1/signup", json=form)).status_code == 204
        api.cookies.clear()
        response = await api.post(f"/v1/invites/{issued['id']}/revoke", headers=OPERATOR)
        listed = (await api.get("/v1/invites", headers=OPERATOR)).json()

    error = response.json()["error"]
    assert response.status_code == 400
    assert (error["code"], error["details"]["reason"]) == (ErrorCode.VAL_002, "already_used")
    assert listed["invites"][0] | {"state": "used", "used_by": "alice"} == listed["invites"][0]


async def test_revoke_invite_revoked_or_expired_code_returns_200(logins, accounts):
    expiring = accounts.issue_invite(ttl_s=1)
    async with client(plain(logins)) as api:
        issued = (await api.post("/v1/invites", json={}, headers=OPERATOR)).json()
        again = [
            (await api.post(f"/v1/invites/{issued['id']}/revoke", headers=OPERATOR)).status_code
            for _ in range(2)
        ]
        accounts.clock = lambda: 10.0**12
        expired = await api.post(f"/v1/invites/{expiring.id}/revoke", headers=OPERATOR)

    assert again == [200, 200]
    assert (expired.status_code, expired.json()["state"]) == (200, "expired")


async def test_revoke_invite_unknown_id_returns_nf_001_and_malformed_id_val_002(logins):
    async with client(plain(logins)) as api:
        unknown = await api.post("/v1/invites/0123456789abcdef/revoke", headers=OPERATOR)
        malformed = await api.post("/v1/invites/NOT-AN-ID/revoke", headers=OPERATOR)

    assert (unknown.status_code, unknown.json()["error"]["code"]) == (404, ErrorCode.NF_001)
    assert (malformed.status_code, malformed.json()["error"]["code"]) == (400, ErrorCode.VAL_002)
    assert "NOT-AN-ID" not in malformed.text


def assert_stor_003(response: httpx.Response) -> None:
    error = response.json()["error"]
    assert (response.status_code, error["code"], error["retryable"]) == (500, "STOR_003", False)
    assert MARKER not in response.text


@pytest.mark.parametrize(
    ("column", "value"),
    [
        ("expires_at", MARKER),
        ("expires_at", float("inf")),
        ("used_at", MARKER.encode()),
        ("used_by", BadText()),
    ],
    ids=["expiry-text", "expiry-inf", "used-at-blob", "used-by-bad-utf8"],
)
async def test_list_invites_damaged_row_returns_stor_003(logins, accounts, column, value):
    accounts.issue_invite()
    damage(accounts, "invites", column, value)

    async with client(plain(logins)) as api:
        response = await api.get("/v1/invites", headers=OPERATOR)

    assert_stor_003(response)


async def test_damaged_invite_expiry_refuses_revoke_and_signup_without_an_account(logins, accounts):
    invite = accounts.issue_invite()
    damage(accounts, "invites", "expires_at", MARKER)
    form = {"code": invite.code, "username": "alice", "password": PASSWORD}

    async with client(plain(logins)) as api:
        revoked = await api.post(f"/v1/invites/{invite.id}/revoke", headers=OPERATOR)
        signup = await api.post("/v1/signup", json=form)

    assert_stor_003(revoked)
    assert_stor_003(signup)
    assert accounts.count() == 0


@pytest.mark.parametrize(
    ("column", "value"),
    [("limits", f'{{"cpu": "{MARKER}"}}'), ("limits", BadText()), ("operator_key", MARKER)],
    ids=["bad-cpu", "bad-utf8", "operator-key-text"],
)
async def test_get_limits_damaged_row_returns_stor_003_and_put_repairs_it(
    logins, accounts, column, value
):
    async with client(plain(logins)) as api:
        await sign_up(api, "alice")
        await api.put("/v1/accounts/alice/limits", json={"agents": 3}, headers=OPERATOR)
        damage(accounts, "account_limits", column, value)
        damaged = await api.get("/v1/accounts/alice/limits", headers=OPERATOR)
        put = await api.put("/v1/accounts/alice/limits", json={"agents": 4}, headers=OPERATOR)
        repaired = await api.get("/v1/accounts/alice/limits", headers=OPERATOR)

    assert_stor_003(damaged)
    assert (put.status_code, repaired.status_code, repaired.json()["overrides"]) == (
        200,
        200,
        {"agents": 4},
    )


# --- 계정 목록 · 비활성화 · 세션 폐기 -------------------------------------------------------


async def test_list_accounts_shows_status_without_hashes(logins, accounts):
    async with client(plain(logins)) as api:
        await sign_up(api, "alice")
        await api.post("/v1/accounts/alice/deactivate", headers=OPERATOR)
        listed = await api.get("/v1/accounts", headers=OPERATOR)

    (row,) = listed.json()["accounts"]
    assert (row["name"], row["status"], set(row)) == (
        "alice",
        "inactive",
        {"name", "status", "created_at", "damaged"},
    )
    assert "scrypt" not in listed.text


@pytest.mark.parametrize(
    ("column", "value"),
    [
        ("name", BadText()),
        ("status", MARKER),
        ("created_at", float("inf")),
        ("created_at", MARKER.encode()),
    ],
    ids=["name-bad-utf8", "status-unknown", "created-at-inf", "created-at-blob"],
)
async def test_damaged_account_row_does_not_break_the_list_or_other_limits(
    logins, accounts, column, value
):
    async with client(plain(logins)) as api:
        await sign_up(api, "alice")
        damage(accounts, "accounts", column, value)
        await sign_up(api, "bob")
        listed = await api.get("/v1/accounts", headers=OPERATOR)
        limits = await api.get("/v1/accounts/bob/limits", headers=OPERATOR)
        unknown = await api.get("/v1/accounts/nobody/limits", headers=OPERATOR)

    assert (listed.status_code, limits.status_code, unknown.status_code) == (200, 200, 404)
    assert sorted(row["damaged"] for row in listed.json()["accounts"]) == [False, True]
    assert MARKER not in listed.text


async def test_deactivating_a_row_with_a_damaged_status_repairs_it(logins, accounts):
    async with client(plain(logins)) as api:
        await sign_up(api, "alice")
        damage(accounts, "accounts", "status", MARKER)
        await api.post("/v1/accounts/alice/deactivate", headers=OPERATOR)
        listed = await api.get("/v1/accounts", headers=OPERATOR)

    (row,) = listed.json()["accounts"]
    assert (row["status"], row["damaged"]) == ("inactive", False)


async def test_deactivate_ends_the_session_refuses_login_like_unknown_and_activate_restores(
    logins,
):
    async with client(plain(logins)) as api:
        session = await sign_up(api, "alice")
        assert await whoami(api, session) == "alice"
        deactivated = await api.post("/v1/accounts/alice/deactivate", headers=OPERATOR)
        user_after = await whoami(api, session)
        refused = await login(api, "alice", PASSWORD)
        unknown = await login(api, "nobody", PASSWORD)
        activated = await api.post("/v1/accounts/alice/activate", headers=OPERATOR)
        revived = await whoami(api, session)
        fresh = await login(api, "alice", PASSWORD)

    assert (deactivated.status_code, deactivated.json()) == (
        200,
        {"name": "alice", "status": "inactive"},
    )
    assert user_after is None
    assert refused.status_code == 401
    assert (refused.content, dict(refused.headers)) == (unknown.content, dict(unknown.headers))
    assert activated.status_code == 200
    assert revived is None  # 지운 세션은 다시 활성화해도 살아나지 않는다 (같은 프로세스)
    assert fresh.status_code == 204


async def test_deactivate_twice_and_activate_an_active_account_return_200(logins):
    async with client(plain(logins)) as api:
        await sign_up(api, "alice")
        codes = [
            (await api.post(f"/v1/accounts/alice/{action}", headers=OPERATOR)).status_code
            for action in ("activate", "deactivate", "deactivate")
        ]

    assert codes == [200, 200, 200]


@pytest.mark.parametrize("name", ["nobody", OWNER], ids=["unknown", "operator-file-account"])
@pytest.mark.parametrize("action", ["deactivate", "activate"])
async def test_set_account_status_not_in_the_store_returns_nf_001(logins, name, action):
    async with client(plain(logins)) as api:
        response = await api.post(f"/v1/accounts/{name}/{action}", headers=OPERATOR)
        owner = await login(api, OWNER, OWNER_PASSWORD)

    assert (response.status_code, response.json()["error"]["code"]) == (404, ErrorCode.NF_001)
    assert owner.status_code == 204


async def test_deactivate_in_one_process_refuses_the_session_held_by_another(users, tmp_path):
    """프로세스 둘 — 같은 저장소 파일을 쓰는 `Logins` 둘."""
    path = tmp_path / "shared.db"
    here = Logins(users, accounts=SqliteAccountStore(path), signup_max_accounts=10)
    there = Logins(users, accounts=SqliteAccountStore(path), signup_max_accounts=10)
    signed = await there.signup(here.accounts.issue_invite().code, "alice", PASSWORD)  # type: ignore[union-attr]
    assert await there.session_of(signed.session) == ("alice", Role.USER)

    assert await here.set_active("alice", active=False)
    assert await there.session_of(signed.session) is None
    assert await here.set_active("alice", active=True)
    assert await there.session_of(signed.session) is None  # 거절하며 지웠다 — 되살아나지 않는다


async def test_deactivate_and_reactivate_elsewhere_refuses_an_unread_session(users, tmp_path):
    """B 가 비활성 기간에 한 번도 조회하지 않아도 옛 세션은 재활성화 뒤 거절된다."""
    path = tmp_path / "shared.db"
    here = Logins(users, accounts=SqliteAccountStore(path), signup_max_accounts=10)
    there = Logins(users, accounts=SqliteAccountStore(path), signup_max_accounts=10)
    signed = await there.signup(here.accounts.issue_invite().code, "alice", PASSWORD)  # type: ignore[union-attr]
    assert await there.session_of(signed.session) == ("alice", Role.USER)

    assert await here.set_active("alice", active=False)
    assert await here.set_active("alice", active=True)  # B 는 그 사이 조회하지 않았다
    fresh = await there.login("alice", PASSWORD)

    assert await there.session_of(signed.session) is None
    assert await there.session_of(fresh.session) == ("alice", Role.USER)


def paused_after(monkeypatch, store: SqliteAccountStore, method: str) -> tuple[Any, Any]:
    """Make ``store.method`` read, then wait until released — a deterministic race window."""
    read, release = threading.Event(), threading.Event()
    original = getattr(store, method)

    def paused(name: str) -> Any:
        value = original(name)
        read.set()
        release.wait(5)
        return value

    monkeypatch.setattr(store, method, paused)
    return read, release


async def test_session_of_deactivated_while_reading_the_store_returns_none(
    logins, accounts, monkeypatch
):
    session = (await logins.signup(accounts.issue_invite().code, "alice", PASSWORD)).session
    read, release = paused_after(monkeypatch, accounts, "session_epoch")

    pending = asyncio.create_task(logins.session_of(session))
    assert await asyncio.to_thread(read.wait, 5)  # 읽기가 시작된 뒤에 끼워 넣는다
    assert await logins.set_active("alice", active=False)
    release.set()

    assert await pending is None


async def test_session_of_expiring_while_reading_the_store_returns_none(users, accounts):
    now = [0.0]
    logins = Logins(
        users, ttl_s=60, clock=lambda: now[0], accounts=accounts, signup_max_accounts=10
    )
    session = (await logins.signup(accounts.issue_invite().code, "alice", PASSWORD)).session
    original = accounts.session_epoch

    def slow(name: str) -> Any:
        value = original(name)
        now[0] = 61  # 조회가 끝나기 전에 만료를 넘는다
        return value

    accounts.session_epoch = slow  # type: ignore[method-assign]
    now[0] = 59

    assert await logins.session_of(session) is None
    accounts.session_epoch = original  # type: ignore[method-assign]
    now[0] = 0
    assert await logins.session_of(session) is None  # 지워졌다


async def test_deactivate_awaiting_the_store_keeps_a_session_issued_after_reactivation(
    logins, accounts, monkeypatch
):
    old = (await logins.signup(accounts.issue_invite().code, "alice", PASSWORD)).session
    original = accounts.set_status
    read, release = threading.Event(), threading.Event()
    calls: list[str] = []

    def paused(name: str, status: str) -> Any:
        value = original(name, status)
        calls.append(status)
        if len(calls) == 1:  # 첫 호출 (비활성화) 만 갱신 뒤에 붙잡는다
            read.set()
            release.wait(5)
        return value

    monkeypatch.setattr(accounts, "set_status", paused)
    pending = asyncio.create_task(logins.set_active("alice", active=False))
    assert await asyncio.to_thread(read.wait, 5)
    assert await logins.set_active("alice", active=True)
    fresh = (await logins.login("alice", PASSWORD)).session
    release.set()

    assert await pending
    assert await logins.session_of(fresh) == ("alice", Role.USER)
    assert await logins.session_of(old) is None


async def test_login_deactivated_while_verifying_answers_like_an_unknown_account(
    logins, accounts, monkeypatch
):
    await logins.signup(accounts.issue_invite().code, "alice", PASSWORD)
    read, release = paused_after(monkeypatch, accounts, "credentials")

    with capture_logs() as logs:
        pending = asyncio.create_task(logins.login("alice", PASSWORD))
        assert await asyncio.to_thread(read.wait, 5)  # 읽기가 시작된 뒤에 끼워 넣는다
        assert await logins.set_active("alice", active=False)
        release.set()
        result = await pending
        unknown = await logins.login("nobody", PASSWORD)

    assert (result.outcome, result.session) == (unknown.outcome, None)
    assert [e["username"] for e in logs if e["event"] == "login failed"] == [
        login_module.UNKNOWN_USER,
        login_module.UNKNOWN_USER,
    ]


async def test_session_of_store_failure_refuses_user_but_not_operator(users, accounts, monkeypatch):
    logins = Logins(users, accounts=accounts, signup_max_accounts=10)
    user = (await logins.signup(accounts.issue_invite().code, "alice", PASSWORD)).session
    operator = (await logins.login(OWNER, OWNER_PASSWORD)).session

    def broken(_name: str) -> int | None:
        raise AaestroError(
            category=ErrorCategory.STORAGE,
            code=ErrorCode.STOR_003,
            message="account store read failed",
        )

    monkeypatch.setattr(accounts, "session_epoch", broken)
    with capture_logs() as logs:
        refused = await logins.session_of(user)
    held_operator = await logins.session_of(operator)
    monkeypatch.undo()

    assert refused is None
    assert held_operator == (OWNER, Role.OPERATOR)
    assert {"session account check failed"} <= {e["event"] for e in logs}
    # 일시 장애 — 세션은 지우지 않아 저장소가 돌아오면 다시 받는다
    assert await logins.session_of(user) == ("alice", Role.USER)


async def test_login_status_tells_a_store_failure_from_no_session(logins, accounts, monkeypatch):
    def broken(_name: str) -> int | None:
        raise AaestroError(
            category=ErrorCategory.STORAGE,
            code=ErrorCode.STOR_003,
            message="account store read failed",
        )

    async with client(plain(logins)) as api:
        session = await sign_up(api, "alice")
        healthy = (await api.get("/v1/login", cookies={SESSION_COOKIE: session})).json()
        anonymous = (await api.get("/v1/login")).json()
        monkeypatch.setattr(accounts, "session_epoch", broken)
        down = await api.get("/v1/login", cookies={SESSION_COOKIE: session})
        protected = await api.get("/v1/runs", cookies={SESSION_COOKIE: session})
        monkeypatch.undo()
        back = (await api.get("/v1/login", cookies={SESSION_COOKIE: session})).json()

    assert down.status_code == 200
    assert down.json() == {
        "enabled": True,
        "signup": logins.signup_enabled,
        "user": None,
        "role": None,
        "unavailable": True,
    }
    assert protected.status_code == 401  # 보호 라우트는 그대로 fail closed
    assert "unavailable" not in healthy and "unavailable" not in anonymous
    assert healthy["user"] == "alice" and anonymous["user"] is None
    assert back["user"] == "alice"  # 세션은 남는다


# --- 라우트 노출 -----------------------------------------------------------------------


async def test_admin_routes_user_session_and_anonymous_get_401(tmp_path, logins):
    app = full_app(tmp_path, logins)
    routes = set(declared_routes(app))
    # `test_signup` 의 전수 테스트가 이 라우트들을 덮는다 — 선언돼 있고 열린 라우트가 아니다
    assert routes >= ADMIN_ROUTES
    assert not any(is_open(m, p) for m, p in ADMIN_ROUTES)
    async with client(app) as api:
        session = await sign_up(api, "alice")
        answers = []
        for method, path in sorted(ADMIN_ROUTES):
            concrete = path.replace("{invite_id}", "0123456789abcdef").replace("{name}", "alice")
            answers.append(await api.request(method, concrete, json={}))
            answers.append(
                await api.request(method, concrete, json={}, cookies={SESSION_COOKIE: session})
            )

    assert {r.status_code for r in answers} == {401}
    assert len({r.content for r in answers}) == 1


@pytest.mark.parametrize("with_logins", [True, False], ids=["logins-without-store", "no-logins"])
async def test_admin_routes_without_an_account_store_answer_like_a_missing_route(
    users, with_logins
):
    logins = Logins(users) if with_logins else None
    async with client(plain(logins)) as api:
        anchor = await api.post("/v1/nowhere", json={}, headers=OPERATOR)
        answers = [
            await api.request(
                m, p.replace("{invite_id}", "x").replace("{name}", "x"), json={}, headers=OPERATOR
            )
            for m, p in sorted(ADMIN_ROUTES)
        ]

    assert anchor.status_code == 404
    assert {(r.status_code, r.content) for r in answers} == {(404, anchor.content)}


# --- 감사 로그 -----------------------------------------------------------------------


async def test_admin_logs_carry_ids_and_names_but_no_code_hash_password_or_cookie(logins):
    async with client(plain(logins)) as api:
        with capture_logs() as logs:
            issued = (await api.post("/v1/invites", json={}, headers=OPERATOR)).json()
            form = {"code": issued["code"], "username": "alice", "password": PASSWORD}
            session = (await api.post("/v1/signup", json=form)).cookies[SESSION_COOKIE]
            api.cookies.clear()
            spare = (await api.post("/v1/invites", json={}, headers=OPERATOR)).json()
            await api.post(f"/v1/invites/{spare['id']}/revoke", headers=OPERATOR)
            await api.post("/v1/accounts/alice/deactivate", headers=OPERATOR)
            await api.get("/v1/login", cookies={SESSION_COOKIE: session})
            await api.post("/v1/accounts/alice/activate", headers=OPERATOR)

    text = repr(logs)
    digests = [hashlib.sha256(c.encode()).hexdigest() for c in (issued["code"], spare["code"])]
    for secret in (issued["code"], spare["code"], PASSWORD, session, TOKEN, *digests, "scrypt"):
        assert secret not in text
    events = [e for e in logs if e["event"] in {"invite issued", "invite revoked"}]
    assert [e["invite_id"] for e in events] == [issued["id"], spare["id"], spare["id"]]
    changed = [e for e in logs if e["event"] == "account status changed"]
    assert [(e["username"], e["status"]) for e in changed] == [
        ("alice", "inactive"),
        ("alice", "active"),
    ]


# --- CLI ------------------------------------------------------------------------------


def test_cli_invite_and_account_commands_round_trip(logins, accounts, capsys):
    app = plain(logins)
    with serving(app) as url:
        flags = ["--control-url", url, "--control-token", TOKEN]

        def run(*argv: str) -> tuple[int, dict]:
            code = main(["--json", *argv, *flags])
            return code, json.loads(capsys.readouterr().out)

        created_code, created = run("invite-create", "--days", "2")
        listed_code, listed = run("invite-list")
        accounts.create("alice", hash_password(PASSWORD), created["code"], max_accounts=10)
        spare_code, spare = run("invite-create")
        revoked_code, revoked = run("invite-revoke", spare["id"])
        deactivated_code, deactivated = run("account-deactivate", "alice")
        accounts_code, account_rows = run("account-list")
        activated_code, _ = run("account-activate", "alice")
        missing_code, missing = run("account-deactivate", "nobody")

    assert [created_code, listed_code, spare_code, revoked_code] == [0, 0, 0, 0]
    assert [deactivated_code, accounts_code, activated_code] == [0, 0, 0]
    assert created["expires_at"] - listed["invites"][0]["created_at"] == pytest.approx(2 * 86_400)
    assert created["code"] not in json.dumps(listed)
    assert "code" not in listed["invites"][0]
    assert revoked["state"] == "revoked"
    assert deactivated == {"name": "alice", "status": "inactive"}
    assert account_rows["accounts"][0]["status"] == "inactive"
    assert accounts.session_epoch("alice") is not None
    assert (missing_code, missing["error_code"]) == (1, ErrorCode.NF_001)


@pytest.mark.parametrize("days", ["0", "31", "1.5", "x"])
def test_cli_invite_create_bad_days_is_a_usage_error(days, capsys):
    with pytest.raises(SystemExit) as exited:
        main(["invite-create", "--days", days])

    assert exited.value.code == 2
