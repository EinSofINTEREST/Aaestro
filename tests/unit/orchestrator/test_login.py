"""Web UI login: account file, session cookie and throttle (#1101)."""

from __future__ import annotations

import asyncio
import os
from typing import TYPE_CHECKING

import httpx
import pytest
import structlog
from fastapi.testclient import TestClient
from structlog.testing import capture_logs

from aaestro.agentd.server import AgentRuntime
from aaestro.agentd.server import create_app as create_agent_app
from aaestro.core.agent import TaskResult
from aaestro.core.errors import AaestroError, ErrorCode
from aaestro.orchestrator import login as login_module
from aaestro.orchestrator.control import create_app
from aaestro.orchestrator.login import (
    MAX_CONCURRENT_HASHES,
    MAX_FAILURES,
    SESSION_COOKIE,
    THROTTLE_WINDOW_S,
    LoginOutcome,
    Logins,
    hash_password,
    load_users,
)
from aaestro.orchestrator.runstore import InMemoryRunStore
from tests.fixtures.error_chain import chain_text
from tests.fixtures.refusals import refusal

if TYPE_CHECKING:
    from pathlib import Path

TOKEN = "control-secret"  # noqa: S105 — 테스트 토큰
PASSWORD = "fake-pass-1101"  # noqa: S105 — 가짜 비밀번호
OWNER = "operator"


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture(autouse=True)
def fresh_logger(monkeypatch):
    """앞선 테스트가 굳힌 모듈 로거를 바꿔 `capture_logs` 가 이 파일의 로그를 보게 한다."""
    monkeypatch.setattr(login_module, "log", structlog.get_logger("test"))


@pytest.fixture(scope="module")
def users() -> dict[str, str]:
    return {OWNER: hash_password(PASSWORD)}


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def logins(users, clock) -> Logins:
    return Logins(users, ttl_s=60, clock=clock)


SAME_ORIGIN = {"x-aaestro-request": "1"}
NO_HEADER = {"x-aaestro-request": ""}  # 다른 출처가 보낼 수 있는 모양 — 헤더 값 없음
JSON_ONLY = {"content-type": "application/json"}


def client(logins: Logins | None, **apps: object) -> httpx.AsyncClient:
    app = create_app(InMemoryRunStore(), token=TOKEN, logins=logins, **apps)  # type: ignore[arg-type]
    # Secure 쿠키라 https 로 — ASGI 전송은 스킴을 따지지 않는다. 화면처럼 요청 헤더를 늘 싣는다
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://cp", headers=SAME_ORIGIN
    )


async def logged_in(api: httpx.AsyncClient) -> str:
    response = await api.post("/v1/login", json={"username": OWNER, "password": PASSWORD})
    assert response.status_code == 204
    return response.cookies[SESSION_COOKIE]


# --- 계정 파일 ---------------------------------------------------------------------


def write_users(path: Path, text: str, mode: int = 0o600) -> str:
    path.write_text(text, encoding="utf-8")
    path.chmod(mode)
    return str(path)


def test_load_users_reads_one_account_per_line(tmp_path, users):
    path = write_users(tmp_path / "users", f"\n{OWNER}:{users[OWNER]}\n")

    assert load_users(path) == users


@pytest.mark.parametrize(
    ("text", "line"),
    [
        pytest.param("no-colon-here\n", 1, id="no-separator"),
        pytest.param("Upper:scrypt$16384$8$1$AAAA$AAAAAAAAAAAAAAAAAAAAAA==\n", 1, id="bad-name"),
        pytest.param("\nok:md5$abc\n", 2, id="bad-hash"),
        pytest.param("ok:scrypt$16384$8$1$!!$AAAA\n", 1, id="bad-base64"),
    ],
)
def test_load_users_rejects_a_malformed_line_by_its_number_only(tmp_path, text, line):
    with pytest.raises(AaestroError) as caught:
        load_users(write_users(tmp_path / "users", text))

    assert caught.value.code == ErrorCode.CFG_001
    assert caught.value.details == {"line": line}
    assert "md5" not in str(caught.value) and "no-colon" not in str(caught.value)


def test_load_users_rejects_a_repeated_name_and_an_empty_file(tmp_path, users):
    line = f"{OWNER}:{users[OWNER]}\n"
    with pytest.raises(AaestroError) as repeated:
        load_users(write_users(tmp_path / "a", line + line))
    with pytest.raises(AaestroError) as empty:
        load_users(write_users(tmp_path / "b", "\n"))

    assert repeated.value.code == empty.value.code == ErrorCode.CFG_001
    assert repeated.value.details == {"line": 2}


@pytest.mark.parametrize("mode", [0o620, 0o602], ids=["group-writable", "other-writable"])
def test_load_users_rejects_a_file_others_can_write(tmp_path, users, mode):
    path = write_users(tmp_path / "users", f"{OWNER}:{users[OWNER]}\n", mode)

    with pytest.raises(AaestroError) as caught:
        load_users(path)

    assert caught.value.code == ErrorCode.CFG_001


def test_load_users_refuses_links_and_missing_files(tmp_path, users):
    real = write_users(tmp_path / "users", f"{OWNER}:{users[OWNER]}\n")
    link = tmp_path / "link"
    link.symlink_to(real)

    for path in (str(link), str(tmp_path / "missing")):
        with pytest.raises(AaestroError) as caught:
            load_users(path)
        assert caught.value.code == ErrorCode.CFG_001


def test_load_users_rejects_a_foreign_owner(tmp_path, users, monkeypatch):
    path = write_users(tmp_path / "users", f"{OWNER}:{users[OWNER]}\n")
    # 다른 사용자 소유를 흉내 낸다 — 실제 chown 은 root 가 필요하다
    monkeypatch.setattr(login_module.os, "geteuid", lambda: os.getuid() + 1)
    if (tmp_path / "users").stat().st_uid == 0:  # pragma: no cover - root 소유는 허용된다
        pytest.skip("root owns the file")

    with pytest.raises(AaestroError) as caught:
        load_users(path)

    assert caught.value.code == ErrorCode.CFG_001


# --- 로그인 · 세션 -----------------------------------------------------------------


async def test_without_the_feature_login_is_a_nonexistent_route():
    async with client(None) as api:
        anonymous = await api.post("/v1/login", json={"username": OWNER, "password": PASSWORD})
        unknown = await api.post("/v1/nowhere", json={})
        authed = await api.get("/v1/login", headers={"authorization": f"Bearer {TOKEN}"})
        missing = await api.get("/v1/nowhere", headers={"authorization": f"Bearer {TOKEN}"})

    assert (anonymous.status_code, anonymous.content) == (unknown.status_code, unknown.content)
    assert anonymous.status_code == 401
    assert (authed.status_code, authed.content) == (missing.status_code, missing.content)
    assert authed.status_code == 404


async def test_a_login_cookie_reaches_protected_routes(logins):
    async with client(logins) as api:
        status_before = (await api.get("/v1/login")).json()
        response = await api.post("/v1/login", json={"username": OWNER, "password": PASSWORD})
        runs = await api.get("/v1/runs")
        status_after = (await api.get("/v1/login")).json()

    assert response.status_code == 204
    assert runs.status_code == 200
    assert status_before == {"enabled": True, "signup": False, "user": None, "role": None}
    assert status_after == {"enabled": True, "signup": False, "user": OWNER, "role": "operator"}


async def test_the_session_cookie_is_httponly_secure_strict_with_max_age(logins):
    async with client(logins) as api:
        response = await api.post("/v1/login", json={"username": OWNER, "password": PASSWORD})

    cookie = response.headers["set-cookie"]
    parts = {p.strip().split("=")[0].lower(): p.strip() for p in cookie.split(";")}
    assert cookie.startswith(f"{SESSION_COOKIE}=")
    assert "httponly" in parts and "secure" in parts
    assert parts["samesite"].lower() == "samesite=strict"
    assert parts["path"] == "Path=/"
    assert parts["max-age"] == "Max-Age=60"
    assert len(response.cookies[SESSION_COOKIE]) >= 43  # 32 바이트 urlsafe


async def test_wrong_password_and_unknown_name_get_the_same_401(logins):
    async with client(logins) as api:
        wrong = await api.post("/v1/login", json={"username": OWNER, "password": "nope"})
        unknown = await api.post("/v1/login", json={"username": "ghost", "password": PASSWORD})

    assert wrong.status_code == unknown.status_code == 401
    assert wrong.content == unknown.content
    assert dict(wrong.headers) == dict(unknown.headers)
    assert SESSION_COOKIE not in wrong.cookies
    assert wrong.json() == refusal("forbidden", "LOGIN_001", "invalid username or password")
    assert not any(sent in unknown.text for sent in ("ghost", PASSWORD))


async def test_no_cookie_expired_and_logged_out_sessions_are_401(logins, clock):
    async with client(logins) as api:
        assert (await api.get("/v1/runs")).status_code == 401

        await logged_in(api)
        clock.now += 61
        expired = await api.get("/v1/runs")

        await logged_in(api)
        out = await api.post("/v1/logout")
        after_logout = await api.get("/v1/runs")

    assert expired.status_code == 401
    assert out.status_code == 204
    assert (
        'aaestro_session=""' in out.headers["set-cookie"]
        or "Max-Age=0" in (out.headers["set-cookie"])
    )
    assert after_logout.status_code == 401


async def test_a_logged_out_cookie_replayed_is_rejected(logins):
    async with client(logins) as api:
        session = await logged_in(api)
        await api.post("/v1/logout")
        api.cookies.set(SESSION_COOKIE, session)
        replayed = await api.get("/v1/runs")

    assert replayed.status_code == 401


async def test_a_wrong_bearer_is_not_rescued_by_a_valid_cookie(logins):
    async with client(logins) as api:
        await logged_in(api)
        response = await api.get("/v1/runs", headers={"authorization": "Bearer wrong"})

    assert response.status_code == 401


async def test_login_session_lifetime_counts_from_issue_not_from_the_attempt(
    logins, clock, monkeypatch
):
    verify = login_module._verify

    def slow_verify(parsed, password):  # 해시가 ttl 대부분을 먹는다
        clock.now += 50
        return verify(parsed, password)

    monkeypatch.setattr(login_module, "_verify", slow_verify)
    result = await logins.login(OWNER, PASSWORD)
    assert result.outcome is LoginOutcome.SUCCEEDED

    clock.now += 59
    assert await logins.session_of(result.session) is not None
    clock.now += 1
    assert await logins.session_of(result.session) is None


async def test_the_sixth_failure_is_throttled_until_the_window_ends(logins, clock):
    async with client(logins) as api:
        for _ in range(MAX_FAILURES):
            failed = await api.post("/v1/login", json={"username": OWNER, "password": "x"})
            assert failed.status_code == 401
        throttled = await api.post("/v1/login", json={"username": OWNER, "password": PASSWORD})
        clock.now += THROTTLE_WINDOW_S
        lifted = await api.post("/v1/login", json={"username": OWNER, "password": PASSWORD})

    assert throttled.status_code == 429
    assert throttled.headers["retry-after"] == str(THROTTLE_WINDOW_S)
    assert lifted.status_code == 204


async def test_known_and_unknown_names_are_throttled_alike(logins):
    """집계는 제출된 이름마다 — 아는 이름과 모르는 이름의 응답 순서가 같아 존재가 드러나지 않음."""
    answers: dict[str, list[tuple[int, bytes]]] = {OWNER: [], "ghost": []}
    async with client(logins) as api:
        for name in answers:
            for _ in range(MAX_FAILURES + 1):
                response = await api.post("/v1/login", json={"username": name, "password": "x"})
                answers[name].append((response.status_code, response.content))

    assert answers[OWNER] == answers["ghost"]
    assert [status for status, _ in answers[OWNER]] == [401] * MAX_FAILURES + [429]


async def test_another_names_failures_do_not_tell_known_from_unknown(logins):
    """모르는 이름 하나가 잠겨도 다음 모르는 이름은 아는 이름과 같은 401 이다 (공용 키라면 429)."""
    async with client(logins) as api:
        for _ in range(MAX_FAILURES):
            await api.post("/v1/login", json={"username": "ghost-a", "password": "x"})
        unknown = await api.post("/v1/login", json={"username": "ghost-b", "password": "x"})
        known = await api.post("/v1/login", json={"username": OWNER, "password": "x"})

    assert (unknown.status_code, unknown.content) == (known.status_code, known.content)
    assert unknown.status_code == 401


async def test_other_names_are_not_locked_by_one_names_failures(users, clock):
    logins = Logins(users, clock=clock)
    for _ in range(MAX_FAILURES):
        assert (await logins.login("ghost", PASSWORD)).outcome is LoginOutcome.FAILED

    assert (await logins.login("ghost", PASSWORD)).outcome is LoginOutcome.THROTTLED
    assert (await logins.login(OWNER, PASSWORD)).outcome is LoginOutcome.SUCCEEDED


async def test_concurrent_attempts_cannot_pass_the_failure_limit(users, clock, monkeypatch):
    """해시 전에 시도를 예약한다 — 동시 시도가 검사를 함께 지나 상한을 넘지 못한다."""
    logins = Logins(users, clock=clock)
    monkeypatch.setattr(login_module, "MAX_CONCURRENT_HASHES", 100)

    results = await asyncio.gather(*(logins.login(OWNER, "x") for _ in range(20)))

    outcomes = [r.outcome for r in results]
    assert outcomes.count(LoginOutcome.FAILED) == MAX_FAILURES
    assert outcomes.count(LoginOutcome.THROTTLED) == 20 - MAX_FAILURES


async def test_hashes_over_the_concurrency_cap_are_refused_without_waiting(users, clock):
    logins = Logins(users, clock=clock)

    results = await asyncio.gather(
        *(logins.login(f"name{i}", "x") for i in range(MAX_CONCURRENT_HASHES + 3))
    )

    outcomes = [r.outcome for r in results]
    assert outcomes.count(LoginOutcome.BUSY) == 3
    assert outcomes.count(LoginOutcome.FAILED) == MAX_CONCURRENT_HASHES


async def test_busy_and_locked_answers_differ_over_http(logins, monkeypatch):
    """동시 해시 상한 (곧 풀린다) 과 이름별 잠금 (15분) 은 다른 429 다."""
    monkeypatch.setattr(login_module, "MAX_CONCURRENT_HASHES", 0)
    async with client(logins) as api:
        busy = await api.post("/v1/login", json={"username": OWNER, "password": PASSWORD})
    monkeypatch.setattr(login_module, "MAX_CONCURRENT_HASHES", 4)
    async with client(logins) as api:
        for _ in range(MAX_FAILURES):
            await api.post("/v1/login", json={"username": OWNER, "password": "x"})
        locked = await api.post("/v1/login", json={"username": OWNER, "password": PASSWORD})

    assert busy.status_code == locked.status_code == 429
    assert (busy.json(), busy.headers["retry-after"]) == (
        refusal("rate_limit", "LOGIN_002", "login busy, retry shortly", kind="busy"),
        "1",
    )
    assert (locked.json(), locked.headers["retry-after"]) == (
        refusal("rate_limit", "LOGIN_002", "too many failed logins", kind="throttled"),
        str(THROTTLE_WINDOW_S),
    )
    assert not any(sent in busy.text + locked.text for sent in (OWNER, PASSWORD))


async def test_a_busy_refusal_is_not_counted_as_a_failure(users, clock, monkeypatch):
    logins = Logins(users, clock=clock)
    monkeypatch.setattr(login_module, "MAX_CONCURRENT_HASHES", 0)
    for _ in range(MAX_FAILURES + 2):
        assert (await logins.login(OWNER, "x")).outcome is LoginOutcome.BUSY
    monkeypatch.setattr(login_module, "MAX_CONCURRENT_HASHES", 4)

    assert (await logins.login(OWNER, PASSWORD)).outcome is LoginOutcome.SUCCEEDED


async def test_flooding_other_names_does_not_unlock_an_account(users, clock, monkeypatch):
    # 4096 은 실제 해시로 몇 분이다 — 같은 규칙을 작은 상한으로 넘친다
    monkeypatch.setattr(login_module, "MAX_TRACKED_NAMES", 4)
    logins = Logins(users, clock=clock)
    for _ in range(MAX_FAILURES):
        await logins.login(OWNER, "x")
    for index in range(login_module.MAX_TRACKED_NAMES + 10):
        await logins.login(f"flood{index}", "x")

    assert (await logins.login(OWNER, PASSWORD)).outcome is LoginOutcome.THROTTLED


def test_the_login_body_limits_are_the_shared_constants():
    from aaestro.orchestrator.control import LoginBody

    fields = LoginBody.model_fields
    assert fields["username"].metadata[-1].max_length == login_module.MAX_USERNAME_CHARS
    assert fields["password"].metadata[-1].max_length == login_module.MAX_PASSWORD_CHARS


async def test_an_over_long_password_is_a_validation_error(logins):
    async with client(logins) as api:
        response = await api.post(
            "/v1/login",
            json={"username": OWNER, "password": "p" * (login_module.MAX_PASSWORD_CHARS + 1)},
        )

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "VAL_002"


UNRUNNABLE = "scrypt$65536$1$1$AAAAAAAAAAAAAAAAAAAAAA==$" + "A" * 43 + "="


def test_load_users_refuses_a_hash_this_host_cannot_run(tmp_path, users):
    path = write_users(tmp_path / "users", f"{OWNER}:{users[OWNER]}\nother:{UNRUNNABLE}\n")

    with pytest.raises(AaestroError) as caught:
        load_users(path)

    assert caught.value.code == ErrorCode.CFG_001
    assert caught.value.details == {"line": 2}
    # OpenSSL 의 사유는 체인에 남지 않는다
    assert caught.value.__cause__ is None and caught.value.__context__ is None


async def test_an_unexpected_hash_error_is_a_failed_login_not_a_500(users, clock):
    logins = Logins(users, clock=clock)
    # 기동 시험을 우회한 매개변수 — 로그인 때 OpenSSL 이 거절한다
    logins._users[OWNER] = login_module._parse_hash(UNRUNNABLE)

    with capture_logs() as logs:
        result = await logins.login(OWNER, PASSWORD)

    assert result.outcome is LoginOutcome.FAILED
    hash_failures = [e for e in logs if e["event"] == "login hash failed"]
    assert hash_failures == [
        {"event": "login hash failed", "error_code": "CFG_001", "log_level": "warning"}
    ]


async def test_a_full_ledger_refuses_new_names_without_evicting_anyone(users, clock, monkeypatch):
    monkeypatch.setattr(login_module, "MAX_TRACKED_NAMES", 3)
    logins = Logins(users, clock=clock)
    for name in ("a", "b", "c"):
        await logins.login(name, "x")

    result = await logins.login("d", "x")

    assert result.outcome is LoginOutcome.BUSY
    assert list(logins._failures) == ["a", "b", "c"]


async def test_flooding_does_not_reset_an_unlocked_names_failure_count(users, clock, monkeypatch):
    # 범람으로 자리를 비워 count<MAX_FAILURES 인 이름의 진행을 지울 수 있으면
    # 그 이름은 영영 잠기지 않는다 (잠금 우회) — 어떤 이름도 밀려나지 않아야 한다
    monkeypatch.setattr(login_module, "MAX_TRACKED_NAMES", 4)
    logins = Logins(users, clock=clock)
    await logins.login(OWNER, "x")
    for index in range(login_module.MAX_TRACKED_NAMES + 10):
        await logins.login(f"flood{index}", "x")

    assert logins._failures[OWNER] == (clock.now, 1)


async def test_logs_carry_no_password_or_cookie_and_only_known_names(logins):
    with capture_logs() as logs:
        async with client(logins) as api:
            session = await logged_in(api)
            await api.post("/v1/login", json={"username": OWNER, "password": "wrong-secret"})
            await api.post("/v1/login", json={"username": "ghost-name", "password": PASSWORD})

    text = repr(logs)
    for secret in (PASSWORD, "wrong-secret", session, "ghost-name"):
        assert secret not in text
    events = [(entry["event"], entry.get("username")) for entry in logs]
    assert ("login succeeded", OWNER) in events
    assert ("login failed", OWNER) in events
    assert ("login failed", "unknown") in events


MISSING = {"field": "x-aaestro-request", "reason": "missing"}


async def test_a_cookie_state_change_without_the_request_header_is_rejected(logins):
    async with client(logins) as api:
        await logged_in(api)
        form = await api.post(
            "/v1/runs",
            content=b"a=b",
            headers={**NO_HEADER, "content-type": "application/x-www-form-urlencoded"},
        )
        json_only = await api.post("/v1/runs", json={}, headers=NO_HEADER)
        bodiless_drain = await api.post("/v1/runs/r1/drain", headers=NO_HEADER)
        delete = await api.delete("/v1/graphs/g1", headers=NO_HEADER)
        with_header = await api.post("/v1/runs", json={})
        read = await api.get("/v1/runs", headers=NO_HEADER)

    for refused in (form, json_only, bodiless_drain, delete):
        assert refused.status_code == 400
        assert refused.json()["error"]["code"] == "VAL_002"
        assert refused.json()["error"]["details"] == MISSING
    # 헤더가 있으면 CSRF 검사를 지난다 — 그 뒤의 거절은 다른 사유다. 읽기는 헤더가 필요 없다
    assert with_header.json().get("error", {}).get("details") != MISSING
    assert read.status_code == 200


async def test_login_and_logout_require_the_request_header(logins):
    async with client(logins) as api:
        login = await api.post(
            "/v1/login", json={"username": OWNER, "password": PASSWORD}, headers=NO_HEADER
        )
        await logged_in(api)
        logout = await api.post("/v1/logout", headers=NO_HEADER)
        still_in = await api.get("/v1/runs")

    assert login.status_code == logout.status_code == 400
    assert login.json()["error"]["details"] == MISSING
    assert SESSION_COOKIE not in login.cookies
    assert still_in.status_code == 200


async def test_a_bearer_request_needs_no_request_header(logins):
    async with client(logins) as api:
        response = await api.post(
            "/v1/runs/r1/drain", headers={**NO_HEADER, "authorization": f"Bearer {TOKEN}"}
        )

    assert response.json().get("error", {}).get("details") != MISSING


async def test_a_login_body_that_is_not_json_is_a_validation_error(logins):
    async with client(logins) as api:
        response = await api.post("/v1/login", content=b"{not", headers=JSON_ONLY)

    assert response.status_code == 400
    assert PASSWORD not in response.text


def test_agentd_does_not_accept_a_session_cookie(users):
    """세션은 control plane 의 것이다 — 에이전트의 Control API 는 토큰만 받는다."""

    class Executor:
        async def execute(self, task):  # pragma: no cover - 인증 거절 경로
            return TaskResult.completed(task, output={})

    runtime = AgentRuntime(agent="researcher", executor=Executor())
    api = TestClient(
        create_agent_app(runtime, token="agent-token"),
        base_url="https://agent",
        cookies={SESSION_COOKIE: "any-session"},
    )

    response = api.get("/v1/tasks")

    assert response.status_code == 401


def test_the_account_file_setting_must_be_an_absolute_path():
    from pydantic import ValidationError

    from aaestro.config import OrchestratorConfig

    with pytest.raises(ValidationError):
        OrchestratorConfig(login_users_file="login-users")
    assert OrchestratorConfig(login_users_file="/etc/login-users").login_session_ttl_s == 12 * 3600


@pytest.mark.parametrize(
    "path",
    [
        "/v1/access/decisions",
        "/v1/access/identities",
        "/v1/access/runs",
        "/v1/access/a2a/tickets",
        "/v1/access/a2a/verify",
        "/v1/access/a2a/runs",
        "/v1/access/a2a/deliver",
        "/v1/access/grants",
    ],
)
async def test_a_session_does_not_reach_enforcer_or_agent_routes(logins, tmp_path, path):
    """세션은 운영자 토큰과 같은 권한이다 — 강제 지점 · 에이전트 청중의 라우트는 열지 않는다."""
    from aaestro.access.registry import AccessRegistry
    from aaestro.access.store import InMemoryAccessStore
    from aaestro.catalog import Catalog
    from tests.fixtures.access import STEWARD, access_workspace

    registry = AccessRegistry(
        store=InMemoryAccessStore(),
        catalog=Catalog.under(access_workspace(tmp_path)),
        stewards=frozenset({STEWARD}),
    )
    async with client(
        logins, catalog=registry.catalog, access=registry, enforcer_token="enforcer-token"
    ) as api:
        await logged_in(api)
        response = await api.post(path, json={})
        operator = await api.post(path, json={}, headers={"authorization": f"Bearer {TOKEN}"})

    # 세션은 운영자 토큰과 같은 답을 받는다 — 운영자 토큰도 이 라우트의 청중이 아니다
    assert (response.status_code, response.content) == (operator.status_code, operator.content)
    assert response.status_code in (401, 403)


async def test_a_session_reaches_channel_routes_as_the_operator(logins):
    """채널 라우트는 운영자도 닿는다 — 세션은 운영자로 기록된다 (넓어진 곳 없음)."""
    async with client(logins, channel_token="channel-token") as api:
        await logged_in(api)
        listing = await api.get("/v1/deployments")

    assert listing.status_code != 401


async def test_a_lock_and_flood_probe_answers_alike_for_known_and_unknown(
    users, clock, monkeypatch
):
    """후보로 5회 실패 → 다른 이름으로 장부를 채움 → 후보 재시도: 계정이든 아니든 같은 429 다.

    장부는 후보마다 새로 만든다 — 장부가 비어 있지 않으면 (이전 후보의 잠긴 항목이 자리를 쥔 채)
    다음 후보 자신의 실패가 기록될 자리를 얻지 못해 비교 자체가 성립하지 않는다
    (어떤 이름도 밀어내지 않는 `_make_room` 수정 뒤 — 장부는 공유하지 않는다).
    """
    monkeypatch.setattr(login_module, "MAX_TRACKED_NAMES", 3)
    answers = {}
    for candidate in (OWNER, "ghost"):
        logins = Logins(users, clock=clock)
        async with client(logins) as api:
            for _ in range(MAX_FAILURES):
                await api.post("/v1/login", json={"username": candidate, "password": "x"})
            for index in range(10):
                await api.post(
                    "/v1/login", json={"username": f"fill-{candidate}-{index}", "password": "x"}
                )
            response = await api.post("/v1/login", json={"username": candidate, "password": "x"})
            answers[candidate] = (response.status_code, response.content)

    assert answers[OWNER] == answers["ghost"]
    assert answers[OWNER][0] == 429


async def test_a_ledger_full_of_locked_names_refuses_new_names_as_busy(users, clock, monkeypatch):
    monkeypatch.setattr(login_module, "MAX_TRACKED_NAMES", 2)
    logins = Logins(users, clock=clock)
    for name in ("ghost-a", "ghost-b"):
        for _ in range(MAX_FAILURES):
            await logins.login(name, "x")

    assert (await logins.login(OWNER, PASSWORD)).outcome is LoginOutcome.BUSY
    assert (await logins.login("ghost-c", "x")).outcome is LoginOutcome.BUSY
    assert (await logins.login("ghost-a", "x")).outcome is LoginOutcome.THROTTLED
    assert list(logins._failures) == ["ghost-a", "ghost-b"]  # 거절된 이름은 기록하지 않았다

    clock.now += THROTTLE_WINDOW_S  # 창이 지난 잠금은 자리를 내준다
    assert (await logins.login(OWNER, PASSWORD)).outcome is LoginOutcome.SUCCEEDED


def test_load_users_non_utf8_file_keeps_no_bytes_in_the_chain(tmp_path):
    """UnicodeDecodeError 의 args 는 파일 바이트 (해시) 를 싣는다 — 문맥에 남지 않는다 (#1125)."""
    path = tmp_path / "users"
    path.write_bytes(b"owner:secret_marker_xyz\xff\n")
    path.chmod(0o600)

    with pytest.raises(AaestroError) as caught:
        load_users(str(path))

    assert caught.value.code == ErrorCode.CFG_001
    assert "secret_marker_xyz" not in chain_text(caught.value)
