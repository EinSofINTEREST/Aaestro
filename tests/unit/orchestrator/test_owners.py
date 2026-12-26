"""Request principals and owner records (#1107)."""

from __future__ import annotations

from typing import TYPE_CHECKING

import httpx
import pytest
from fastapi import HTTPException
from starlette.requests import Request

from aaestro.authoring import Author
from aaestro.catalog import Catalog, not_found
from aaestro.core.errors import AaestroError, ErrorCode
from aaestro.orchestrator import control
from aaestro.orchestrator.accounts import SqliteAccountStore
from aaestro.orchestrator.control import create_app, unknown_run
from aaestro.orchestrator.login import SESSION_COOKIE, USERNAME_PATTERN, Logins, hash_password
from aaestro.orchestrator.owners import (
    OPERATOR,
    owned_deployments,
    require_deployment_owner,
    require_owner,
    require_run_owner,
)
from aaestro.orchestrator.runstore import InMemoryRunStore
from aaestro.runtime.deployments import OPERATOR_DEPLOYER, DeploymentRecord, not_deployed
from tests.unit.orchestrator.test_control_authoring import agent_doc, graph_doc, unnamed
from tests.unit.orchestrator.test_control_authoring import workspace as workspace  # noqa: F401

if TYPE_CHECKING:
    from pathlib import Path

TOKEN = "control-secret"  # noqa: S105 — 테스트 토큰
CHANNEL = "channel-secret"  # noqa: S105 — 테스트 토큰
OWNER = "operator"
OWNER_PASSWORD = "fake-pass-1107"  # noqa: S105 — 가짜 비밀번호
MINE = "01mahqfkb7r8m3x2tv5w0ydgnc"
THEIRS = "01mahqfkc9p4q1z6hk8jbrewsa"
NOBODY = "01mahqgmny40rm2zqbx8zn68em"


@pytest.fixture(scope="module")
def users() -> dict[str, str]:
    return {OWNER: hash_password(OWNER_PASSWORD)}


@pytest.fixture
def accounts(tmp_path: Path) -> SqliteAccountStore:
    return SqliteAccountStore(tmp_path / "accounts.db")


def request(headers: dict[str, str] | None = None, cookie: str | None = None) -> Request:
    raw = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
    if cookie is not None:
        raw.append((b"cookie", f"{SESSION_COOKIE}={cookie}".encode()))
    return Request({"type": "http", "method": "GET", "path": "/", "headers": raw})


def test_operator_principal_is_not_a_valid_username():
    assert USERNAME_PATTERN.fullmatch(OPERATOR) is None


async def test_or_session_operator_token_sets_the_operator_principal(users):
    admit = control._or_session(
        control._operator_or_channel(TOKEN, CHANNEL), Logins(users, ttl_s=600)
    )
    incoming = request({"authorization": f"Bearer {TOKEN}"})

    await admit(incoming)

    assert incoming.state.principal == OPERATOR


async def test_or_session_channel_token_sets_the_operator_principal(users):
    admit = control._or_session(
        control._operator_or_channel(TOKEN, CHANNEL), Logins(users, ttl_s=600)
    )
    incoming = request({"authorization": f"Bearer {CHANNEL}"})

    await admit(incoming)

    assert incoming.state.submitted_by == "channel"
    assert incoming.state.principal == OPERATOR


async def test_or_session_operator_session_sets_the_operator_principal(users):
    logins = Logins(users, ttl_s=600)
    session = (await logins.login(OWNER, OWNER_PASSWORD)).session
    admit = control._or_session(control._operator_or_channel(TOKEN, CHANNEL), logins)
    incoming = request(cookie=session)

    await admit(incoming)

    assert incoming.state.principal == OPERATOR


async def test_or_session_without_logins_still_sets_the_principal():
    admit = control._or_session(control._operator_or_channel(None, None), None)
    incoming = request()

    await admit(incoming)

    assert incoming.state.principal == OPERATOR


async def test_or_session_refused_token_sets_no_principal(users):
    admit = control._or_session(
        control._operator_or_channel(TOKEN, CHANNEL), Logins(users, ttl_s=600)
    )
    incoming = request({"authorization": "Bearer wrong"})

    with pytest.raises(HTTPException):
        await admit(incoming)

    assert not hasattr(incoming.state, "principal")


def client(workspace: Path, logins: Logins | None) -> httpx.AsyncClient:
    catalog = Catalog.under(workspace)
    app = create_app(
        InMemoryRunStore(),
        token=TOKEN,
        catalog=catalog,
        author=Author(catalog=catalog),
        logins=logins,
    )
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="https://cp",
        headers={"x-aaestro-request": "1"},
    )


@pytest.mark.parametrize(
    ("kind", "path", "document"),
    [("agent", "/v1/agents", agent_doc("x")), ("graph", "/v1/graphs", graph_doc("x"))],
)
async def test_create_with_the_operator_token_records_the_operator(
    workspace, users, accounts, kind, path, document
):
    async with client(workspace, Logins(users, accounts=accounts)) as api:
        response = await api.post(
            path, json=unnamed(document), headers={"authorization": f"Bearer {TOKEN}"}
        )

    assert response.status_code == 201, response.text
    key = response.json()["name"]
    with accounts._reading() as conn:
        rows = conn.execute("SELECT kind, key, owner FROM owners").fetchall()
    assert rows == [(kind, key, OPERATOR)]


async def test_create_with_an_operator_session_records_the_operator(workspace, users, accounts):
    logins = Logins(users, accounts=accounts)
    session = (await logins.login(OWNER, OWNER_PASSWORD)).session
    async with client(workspace, logins) as api:
        api.cookies.set(SESSION_COOKIE, session)
        response = await api.post("/v1/agents", json=unnamed(agent_doc("x")))

    assert response.status_code == 201, response.text
    assert accounts.owner("agent", response.json()["name"]) == OPERATOR
    with accounts._reading() as conn:
        assert conn.execute("SELECT count(*) FROM owners").fetchone() == (1,)


async def test_owner_row_stays_after_the_declaration_is_deleted(workspace, users, accounts):
    async with client(workspace, Logins(users, accounts=accounts)) as api:
        auth = {"authorization": f"Bearer {TOKEN}"}
        key = (await api.post("/v1/graphs", json=unnamed(graph_doc("x")), headers=auth)).json()[
            "name"
        ]
        deleted = await api.delete(f"/v1/graphs/{key}", headers=auth)

    assert deleted.status_code == 204
    with accounts._reading() as conn:
        assert conn.execute("SELECT owner FROM owners WHERE key = ?", (key,)).fetchone() == (
            OPERATOR,
        )


@pytest.mark.parametrize("logins_kind", ["none", "without_accounts"])
async def test_create_without_an_account_store_records_nothing_and_succeeds(
    workspace, users, monkeypatch, logins_kind
):
    def refuse(*_args: object) -> None:
        raise AssertionError("must not record without an account store")

    monkeypatch.setattr(SqliteAccountStore, "record_owner", refuse)
    logins = None if logins_kind == "none" else Logins(users)
    async with client(workspace, logins) as api:
        response = await api.post(
            "/v1/agents", json=unnamed(agent_doc("x")), headers={"authorization": f"Bearer {TOKEN}"}
        )

    assert response.status_code == 201, response.text


@pytest.fixture
def owned(accounts: SqliteAccountStore) -> SqliteAccountStore:
    accounts.record_owner("graph", MINE, "alice")
    accounts.record_owner("graph", THEIRS, "bob")
    return accounts


def test_require_owner_passes_the_operator_on_anyones_key(owned):
    for key in (MINE, THEIRS, NOBODY):
        require_owner(owned, OPERATOR, "graph", key)


def test_require_owner_passes_a_user_on_their_own_key(owned):
    require_owner(owned, "alice", "graph", MINE)


def test_require_owner_refuses_others_keys_like_a_missing_key(owned):
    operators = "01mahrop7wex2qj3q0dpk9hy3t"
    owned.record_owner("agent", operators, OPERATOR)
    payloads = []
    for kind, key in (
        ("graph", THEIRS),
        ("graph", NOBODY),
        ("agent", "01mahrop7wex2qj3q0dpk9hy3t"),
    ):
        with pytest.raises(AaestroError) as caught:
            require_owner(owned, "alice", kind, key)
        assert caught.value.payload() == not_found(kind, key).payload()
        payloads.append(caught.value.payload())
    assert all(p.code == ErrorCode.NF_001 for p in payloads)


def test_require_owner_storage_errors_are_not_hidden_as_nf_001(tmp_path):
    (tmp_path / "dir.db").mkdir()
    broken = SqliteAccountStore(tmp_path / "dir.db")

    with pytest.raises(AaestroError) as caught:
        require_owner(broken, "alice", "graph", MINE)

    assert caught.value.code == ErrorCode.STOR_003


def test_require_run_owner_follows_the_graph_owner(owned):
    require_run_owner(owned, "alice", "run-1", MINE)
    require_run_owner(owned, OPERATOR, "run-1", THEIRS)

    for graph in (THEIRS, NOBODY):
        with pytest.raises(AaestroError) as caught:
            require_run_owner(owned, "alice", "run-1", graph)
        assert caught.value.payload() == unknown_run("run-1").payload()


def test_require_deployment_owner_follows_the_deployer_not_the_graph_owner(owned):
    # 그래프 주인이 alice 여도 운영자가 배포한 것은 운영자 것이다 (#1109)
    mine = DeploymentRecord("dep-1", THEIRS, "1.0.0", "ready", deployer="alice")
    operators = DeploymentRecord("dep-2", MINE, "1.0.0", "ready")
    require_deployment_owner("alice", mine)
    require_deployment_owner(OPERATOR, mine)
    require_deployment_owner(OPERATOR, operators)

    for principal, record in (("alice", operators), ("bob", mine)):
        with pytest.raises(AaestroError) as caught:
            require_deployment_owner(principal, record)
        assert caught.value.payload() == not_deployed(record.deployment_id).payload()
    assert owned_deployments("alice", [mine, operators]) == [mine]
    assert owned_deployments(OPERATOR, [mine, operators]) == [mine, operators]


def test_operator_deployer_matches_the_operator_principal():
    assert OPERATOR_DEPLOYER == OPERATOR


# --- 지운 키의 되살리기 (#1107) ---
AUTH = {"authorization": f"Bearer {TOKEN}"}
DECLARATIONS = [("agent", "/v1/agents", agent_doc("x")), ("graph", "/v1/graphs", graph_doc("x"))]


def keyed(document: dict, key: str) -> dict:
    return {**document, "metadata": {**document["metadata"], "name": key}}


async def created_then_deleted(api: httpx.AsyncClient, path: str, document: dict) -> str:
    created = await api.post(path, json=unnamed(document), headers=AUTH)
    assert created.status_code == 201, created.text
    key = created.json()["name"]
    assert (await api.delete(f"{path}/{key}", headers=AUTH)).status_code == 204
    return key


@pytest.mark.parametrize(("kind", "path", "document"), DECLARATIONS)
async def test_put_revives_a_deleted_key_for_its_owner(
    workspace, users, accounts, kind, path, document
):
    async with client(workspace, Logins(users, accounts=accounts)) as api:
        key = await created_then_deleted(api, path, document)
        revived = await api.put(f"{path}/{key}", json=keyed(document, key), headers=AUTH)

    assert revived.status_code == 200, revived.text
    assert (workspace / revived.json()["path"]).is_file()
    with accounts._reading() as conn:
        assert conn.execute("SELECT kind, key, owner FROM owners").fetchall() == [
            (kind, key, OPERATOR)
        ]


@pytest.mark.parametrize(("kind", "path", "document"), DECLARATIONS)
async def test_put_on_a_key_without_an_owner_row_is_nf_001(
    workspace, users, accounts, kind, path, document
):
    async with client(workspace, Logins(users, accounts=accounts)) as api:
        response = await api.put(f"{path}/{NOBODY}", json=keyed(document, NOBODY), headers=AUTH)

    assert response.status_code == 404
    assert response.json()["error"]["code"] == ErrorCode.NF_001


@pytest.mark.parametrize(("kind", "path", "document"), DECLARATIONS)
async def test_put_on_someone_elses_deleted_key_is_nf_001(
    workspace, users, accounts, kind, path, document
):
    accounts.record_owner(kind, THEIRS, "alice")
    async with client(workspace, Logins(users, accounts=accounts)) as api:
        response = await api.put(f"{path}/{THEIRS}", json=keyed(document, THEIRS), headers=AUTH)

    assert response.status_code == 404
    assert response.json()["error"]["code"] == ErrorCode.NF_001
    assert not list(workspace.rglob(f"*{THEIRS}*"))
    assert accounts.recorded_owner(kind, THEIRS) == "alice"


@pytest.mark.parametrize("logins_kind", ["none", "without_accounts"])
@pytest.mark.parametrize(("kind", "path", "document"), DECLARATIONS)
async def test_put_on_a_deleted_key_without_an_account_store_is_nf_001(
    workspace, users, logins_kind, kind, path, document
):
    logins = None if logins_kind == "none" else Logins(users)
    async with client(workspace, logins) as api:
        key = await created_then_deleted(api, path, document)
        response = await api.put(f"{path}/{key}", json=keyed(document, key), headers=AUTH)

    assert response.status_code == 404
    assert response.json()["error"]["code"] == ErrorCode.NF_001


@pytest.mark.parametrize(("kind", "path", "document"), DECLARATIONS)
async def test_batch_put_never_revives_a_deleted_key(
    workspace, users, accounts, kind, path, document
):
    async with client(workspace, Logins(users, accounts=accounts)) as api:
        key = await created_then_deleted(api, path, document)
        response = await api.put(
            "/v1/declarations", json={f"{kind}s": {key: keyed(document, key)}}, headers=AUTH
        )

    assert response.status_code == 404
    assert response.json()["error"]["code"] == ErrorCode.NF_001


def test_recorded_owner_tells_a_missing_row_from_the_operator(accounts):
    accounts.record_owner("graph", MINE, OPERATOR)

    assert accounts.recorded_owner("graph", MINE) == OPERATOR
    assert accounts.recorded_owner("graph", NOBODY) is None
    assert accounts.owner("graph", NOBODY) == OPERATOR
