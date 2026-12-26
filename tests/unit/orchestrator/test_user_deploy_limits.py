"""User deployments and per-user limits through the control plane routes (#1109).

사용자는 자기 그래프를 배포 · 해체하고 자기 배포만 본다 — 남의 배포는 없는 것과 같은 ``NF_001``.
배포 수 · 선언 수 · 운영자 키 자격은 배포한 주체 (선언은 소유자) 로 본다. 운영자는 보지 않는다.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from aaestro.authoring import Author
from aaestro.catalog import Catalog
from aaestro.orchestrator.accounts import SqliteAccountStore
from aaestro.orchestrator.control import create_app
from aaestro.orchestrator.login import Logins, hash_password
from aaestro.orchestrator.owners import OPERATOR as OPERATOR_PRINCIPAL
from aaestro.orchestrator.runstore import InMemoryRunStore
from aaestro.runtime.deployments import DeploymentManager, InMemoryDeploymentStore
from aaestro.runtime.docker.engine import DockerEngine
from aaestro.runtime.launcher import AgentLauncher
from aaestro.runtime.secret_source import EnvSecretSource
from tests.unit.orchestrator.test_control_authoring import agent_doc, graph_doc, unnamed
from tests.unit.orchestrator.test_control_authoring import workspace as workspace  # noqa: F401
from tests.unit.orchestrator.test_user_deploy_gates import (
    ALPHA,
    OPS_GRAPH,
    TOKEN,
    created,
    deploy,
    session,
    wired_author,
    write,
)
from tests.unit.runtime.test_deployments import NoSleep, Tick, TrackingDocker
from tests.unit.runtime.test_deployments import healthy as healthy  # noqa: F401

if TYPE_CHECKING:
    from pathlib import Path

    from fastapi import FastAPI

MISSING = "01mahqgmny40rm2zqbx8zn68ez"


@pytest.fixture
def accounts(tmp_path: Path) -> SqliteAccountStore:
    return SqliteAccountStore(tmp_path / "accounts.db")


def build(
    workspace: Path,  # noqa: F811
    accounts: SqliteAccountStore | None,
) -> tuple[DeploymentManager, FastAPI]:
    """`orchestrator/__main__` 과 같은 배선 — 계정 저장소가 없으면 상한 · 자격도 없다."""
    catalog = Catalog.under(workspace)
    limits: dict[str, Any] = {}
    if accounts is not None:
        limits = {
            "user_limits": lambda p: None if p == OPERATOR_PRINCIPAL else accounts.user_limits(p),
            "operator_key_allowed": lambda p: (
                p == OPERATOR_PRINCIPAL or accounts.operator_key_allowed(p)
            ),
        }
    held: list[DeploymentManager] = []  # `__main__` 의 잠금 배선 — 배포 중인 선언은 고치지 못한다
    pinned = {"in_use": lambda kind, name: held[0].in_use(kind, name)}
    author = wired_author(catalog, accounts, **pinned) if accounts else Author(catalog, **pinned)
    manager = DeploymentManager(
        catalog=catalog,
        author=author,
        launcher=AgentLauncher(
            engine=DockerEngine(client=TrackingDocker()),
            health_interval_s=10.0,
            health_sleep=Tick(),
        ),
        store=InMemoryDeploymentStore(),
        secrets=EnvSecretSource({"ANTHROPIC_API_KEY": "k"}),
        ready_timeout_s=5.0,
        ready_poll_s=0.0,
        sleep=NoSleep(),
        **limits,
    )
    held.append(manager)
    logins = None
    if accounts is not None:
        logins = Logins(
            {"operator": hash_password("fake-operator-pass")},
            ttl_s=600,
            accounts=accounts,
            signup_max_accounts=10,
        )
    app = create_app(
        InMemoryRunStore(),
        token=TOKEN,
        catalog=catalog,
        author=manager.author,
        deployments=manager,
        logins=logins,
    )
    return manager, app


@pytest.fixture
async def wired(workspace: Path, accounts: SqliteAccountStore, healthy: None):  # noqa: F811
    manager, app = build(workspace, accounts)
    yield manager, app
    await manager.launcher.stop_all()


async def signed_up(app: FastAPI, accounts: SqliteAccountStore, name: str, **limits: Any) -> None:
    """가입시키고 운영자 키 자격을 준다 (기본 에이전트가 운영자 키 모델이라)."""
    async with session(app, accounts, name):
        pass
    assert accounts.set_limits(name, limits, operator_key=True)


async def own_pair(app: FastAPI, accounts: SqliteAccountStore, name: str) -> tuple[str, str]:
    """``name`` 의 에이전트와 그것을 노드로 둔 그래프."""
    async with session(app, accounts, name) as user:
        agent = await created(user, "agents", agent_doc(ALPHA))
        return agent, await created(user, "graphs", graph_doc(ALPHA, agent=agent))


async def own_graph(app: FastAPI, accounts: SqliteAccountStore, name: str) -> str:
    return (await own_pair(app, accounts, name))[1]


# --- 배포 라우트의 소유 ------------------------------------------------------------


async def test_a_user_deploys_lists_gets_and_tears_down_only_their_own(wired, accounts):
    manager, app = wired
    await signed_up(app, accounts, "alice")
    await signed_up(app, accounts, "bob")
    graph = await own_graph(app, accounts, "alice")
    async with session(app, accounts, "alice") as alice:
        record = await deploy(alice, graph)
        assert record.status_code == 201, record.text
        dep = record.json()["deployment_id"]
        listed = (await alice.get("/v1/deployments")).json()["items"]
        assert [d["deployment_id"] for d in listed] == [dep]
        assert (await alice.get(f"/v1/deployments/{dep}")).status_code == 200

    async with session(app, accounts, "bob") as bob:
        assert (await bob.get("/v1/deployments")).json()["items"] == []
        missing = await bob.get(f"/v1/deployments/{MISSING}")
        for response in (
            await bob.get(f"/v1/deployments/{dep}"),
            await bob.delete(f"/v1/deployments/{dep}"),
        ):
            assert response.status_code == 404
            body = response.json()["error"]
            assert body["code"] == "NF_001"
            # 남의 id 와 없는 id 의 응답 모양이 같다 — id 만 다르다
            assert body == {
                **missing.json()["error"],
                "message": body["message"],
                "details": body["details"],
            }
            assert set(body["details"]) == set(missing.json()["error"]["details"])
            assert dep in body["message"] or dep in str(body["details"])
        # 남의 그래프 배포도 없는 것과 같다
        assert (await deploy(bob, graph)).status_code == 404

    async with session(app, accounts, None) as ops:
        everyone = (await ops.get("/v1/deployments")).json()["items"]
        assert [d["deployment_id"] for d in everyone] == [dep]
        assert (await ops.get(f"/v1/deployments/{dep}")).status_code == 200

    async with session(app, accounts, "alice") as alice:
        assert (await alice.delete(f"/v1/deployments/{dep}")).is_success


async def test_an_operator_deployment_of_a_user_graph_belongs_to_the_operator(wired, accounts):
    manager, app = wired
    await signed_up(app, accounts, "alice")
    agent, graph = await own_pair(app, accounts, "alice")
    async with session(app, accounts, None) as ops:
        record = await deploy(ops, graph)
        assert record.status_code == 201, record.text
        dep = record.json()["deployment_id"]
    async with session(app, accounts, "alice") as alice:
        assert (await alice.get("/v1/deployments")).json()["items"] == []
        assert (await alice.get(f"/v1/deployments/{dep}")).status_code == 404
        assert (await alice.delete(f"/v1/deployments/{dep}")).status_code == 404
    # 그래프 · 에이전트는 운영자 배포로 잠긴다
    async with session(app, accounts, "alice") as alice:
        doc = graph_doc(graph, version="1.0.1", agent=agent)
        locked = await alice.put(f"/v1/graphs/{graph}", json=doc)
        assert locked.status_code == 400, locked.text
        assert "currently deployed" in locked.json()["error"]["message"]


# --- 배포 수 · 운영자 키 ------------------------------------------------------------


async def test_a_users_deployment_past_their_count_is_rt_006(wired, accounts):
    _manager, app = wired
    await signed_up(app, accounts, "alice", deployments=1)
    graph = await own_graph(app, accounts, "alice")
    async with session(app, accounts, "alice") as alice:
        assert (await deploy(alice, graph)).status_code == 201
        refused = await deploy(alice, graph)
    assert refused.json()["error"]["code"] == "RT_006"
    assert refused.json()["error"]["details"] == {
        "requested_deployments": 2,
        "quota_deployments": 1,
    }


async def test_operator_keys_need_the_grant_over_http(wired, accounts):
    _manager, app = wired
    async with session(app, accounts, "alice"):
        pass  # 가입만 — 자격 없음 (기본)
    graph = await own_graph(app, accounts, "alice")
    async with session(app, accounts, "alice") as alice:
        refused = await deploy(alice, graph)
        assert refused.status_code == 403, refused.text
        assert refused.json()["error"]["code"] == "ACC_001"
        assert refused.json()["error"]["details"]["reason"] == "operator_key_not_allowed"
        assert (await alice.get("/v1/deployments")).json()["items"] == []
    accounts.set_limits("alice", {}, operator_key=True)
    async with session(app, accounts, "alice") as alice:
        assert (await deploy(alice, graph)).status_code == 201


# --- 선언 수 -----------------------------------------------------------------------


@pytest.mark.parametrize(("kind", "field"), [("agents", "agents"), ("graphs", "graphs")])
async def test_a_new_declaration_past_the_limit_is_val_002_and_edits_pass(
    wired, accounts, kind, field
):
    _manager, app = wired
    await signed_up(app, accounts, "alice", **{field: 1})
    async with session(app, accounts, "alice") as alice:
        agent = await created(alice, "agents", agent_doc(ALPHA)) if kind == "graphs" else None
        doc = graph_doc(ALPHA, agent=agent) if kind == "graphs" else agent_doc(ALPHA)
        first = await created(alice, kind, doc)
        blocked = await alice.post(f"/v1/{kind}", json=unnamed(doc))
        assert blocked.status_code == 400, blocked.text
        error = blocked.json()["error"]
        assert error["code"] == "VAL_002"
        assert error["details"] == {"kind": kind[:-1], "count": 1, "limit": 1}
        # 있는 키의 갱신은 세지 않는다
        bumped = "1.0.1" if kind == "graphs" else "0.1.1"
        saved = {**doc, "metadata": {**doc["metadata"], "name": first, "version": bumped}}
        edited = await alice.put(f"/v1/{kind}/{first}", json=saved)
        assert edited.is_success, edited.text
        # 지우면 자리가 난다 — 되살리기는 새 키처럼 센다
        assert (await alice.delete(f"/v1/{kind}/{first}")).is_success
        assert (await alice.post(f"/v1/{kind}", json=unnamed(doc))).status_code == 201
        revived = await alice.put(f"/v1/{kind}/{first}", json=saved)
        assert revived.status_code == 400, revived.text
        assert revived.json()["error"]["details"]["kind"] == kind[:-1]


async def test_the_operator_is_not_counted_against_declaration_limits(wired, accounts):
    _manager, app = wired
    accounts_default = accounts.default_limits.model_copy(update={"agents": 0})
    accounts.default_limits = accounts_default
    async with session(app, accounts, None) as ops:
        assert (await created(ops, "agents", agent_doc(ALPHA))) is not None


# --- 계정 저장소 없는 구성 ------------------------------------------------------------


async def test_without_an_account_store_operator_deploys_are_unchanged(
    workspace,  # noqa: F811
    healthy,  # noqa: F811
):
    manager, app = build(workspace, None)
    write(workspace / "graphs" / f"{OPS_GRAPH}.yaml", graph_doc(OPS_GRAPH))
    assert manager.user_limits is None
    assert manager.operator_key_allowed is None
    async with session(app, None, None) as ops:  # type: ignore[arg-type]
        first = await deploy(ops, OPS_GRAPH)
        second = await deploy(ops, OPS_GRAPH)
        assert first.status_code == second.status_code == 201
        assert len((await ops.get("/v1/deployments")).json()["items"]) == 2
    await manager.launcher.stop_all()


# --- 계정 상한 API ------------------------------------------------------------------


async def test_account_limits_api_reads_replaces_and_refuses_unknown(wired, accounts):
    _manager, app = wired
    async with session(app, accounts, "alice"):
        pass
    async with session(app, accounts, None) as ops:
        initial = (await ops.get("/v1/accounts/alice/limits")).json()
        assert initial["overrides"] == {}
        assert initial["operator_key"] is False
        assert initial["limits"]["deployments"] == 2

        put = await ops.put(
            "/v1/accounts/alice/limits", json={"deployments": 5, "cpu": "3", "operator_key": True}
        )
        assert put.status_code == 200, put.text
        assert put.json()["overrides"] == {"deployments": 5, "cpu": "3"}
        assert put.json()["limits"]["deployments"] == 5
        assert accounts.operator_key_allowed("alice")

        for body in ({"nope": 1}, {"deployments": -1}, {"memory": "lots"}, {"agents": "2"}):
            assert (await ops.put("/v1/accounts/alice/limits", json=body)).status_code == 400

        for method in ("GET", "PUT"):
            unknown = await ops.request(method, "/v1/accounts/ghost/limits", json={})
            assert unknown.status_code == 404
            assert unknown.json()["error"]["code"] == "NF_001"


# --- 사용자 배포의 검증 범위 (#1108 과 같다) ------------------------------------------


async def test_another_users_broken_declaration_neither_blocks_nor_leaks_into_a_user_deploy(
    wired, accounts, workspace
):
    manager, app = wired
    await signed_up(app, accounts, "alice")
    await signed_up(app, accounts, "bob")
    graph = await own_graph(app, accounts, "alice")
    bob_agent, _bob_graph = await own_pair(app, accounts, "bob")
    broken = f"apiVersion: aaestro/v1\nkind: Agent\nmetadata: {{name: {bob_agent}}}\nspec: 3\n"
    manager.catalog.agent_path(bob_agent).write_text(broken, encoding="utf-8")

    async with session(app, accounts, "alice") as alice:
        mine = await deploy(alice, graph)
    assert mine.status_code == 201, mine.text
    assert bob_agent not in mine.text

    # 운영자 배포는 여전히 저장소 전체를 본다
    write(workspace / "graphs" / f"{OPS_GRAPH}.yaml", graph_doc(OPS_GRAPH))
    async with session(app, accounts, None) as ops:
        operators = await deploy(ops, OPS_GRAPH)
    assert operators.status_code == 400, operators.text
    assert operators.json()["error"]["code"] == "VAL_001"
    assert operators.json()["error"]["details"]["findings"] == [
        "declaration failed schema validation"
    ]
