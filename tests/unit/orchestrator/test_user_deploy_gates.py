"""User agents at deploy time — no global secrets, outside reach only after approval (#1108).

사용자 에이전트는 배포 검증 · 기동에서 global 스코프 secrets 를 보지 않는다.
외부 접속 (egress 호스트 · 원격 MCP url · sidecar 이미지) 은 운영자가 지금 지문을
승인한 뒤에만 배포된다. 저장 · 초안 검증은 이 규칙으로 막히지 않는다.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any

import httpx
import pytest

from aaestro.authoring import Author
from aaestro.catalog import Catalog
from aaestro.core.errors import AaestroError, ErrorCode
from aaestro.core.manifest import AgentManifest
from aaestro.core.topology import GraphTopology
from aaestro.deploy import external_fingerprint, external_targets
from aaestro.orchestrator.accounts import SqliteAccountStore
from aaestro.orchestrator.control import create_app
from aaestro.orchestrator.login import SESSION_COOKIE, Logins, hash_password
from aaestro.orchestrator.owners import OPERATOR as OPERATOR_PRINCIPAL
from aaestro.orchestrator.runstore import InMemoryRunStore
from aaestro.runtime.deployments import DeploymentManager, InMemoryDeploymentStore, Provision
from aaestro.runtime.docker.engine import DockerEngine
from aaestro.runtime.launcher import AgentLauncher
from aaestro.runtime.secret_source import EnvSecretSource
from tests.unit.orchestrator.test_control_authoring import (
    ALPHA,
    agent_doc,
    graph_doc,
    unnamed,
    write,
)
from tests.unit.orchestrator.test_control_authoring import workspace as workspace  # noqa: F401
from tests.unit.runtime.test_deployments import NoSleep, Tick, TrackingDocker
from tests.unit.runtime.test_deployments import healthy as healthy  # noqa: F401

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path

    from fastapi import FastAPI

TOKEN = "control-secret"  # noqa: S105 — 테스트 토큰
SAME_ORIGIN = {"x-aaestro-request": "1"}
OPERATOR = {**SAME_ORIGIN, "authorization": f"Bearer {TOKEN}"}
PASSWORD = "fake-signup-pass-1108"  # noqa: S105 — 가짜 비밀번호
OPS_GRAPH = "01mahqfkd1x5n7c2tv9w3ydgnb"
HOST = "api.example.com"


def reaching(document: dict[str, Any], *hosts: str) -> dict[str, Any]:
    spec = {**document["spec"], "runtime": {"egress": list(hosts)}}
    return {**document, "spec": spec}


def allowing(document: dict[str, Any], *keys: str) -> dict[str, Any]:
    spec = {**document["spec"], "runtime": {"env_allowlist": list(keys)}}
    return {**document, "spec": spec}


@pytest.fixture
def accounts(tmp_path: Path) -> SqliteAccountStore:
    return SqliteAccountStore(tmp_path / "accounts.db")


def wired_author(catalog: Catalog, accounts: SqliteAccountStore, **kw: Any) -> Author:
    """`orchestrator/__main__` 과 같은 배선 — 행 없는 키는 운영자 것."""
    return Author(
        catalog=catalog,
        user_owned=lambda agent: accounts.owner("agent", agent) != OPERATOR_PRINCIPAL,
        external_approved=lambda agent, fp: accounts.external_approval(agent) == fp,
        **kw,
    )


@pytest.fixture
def manager(workspace: Path, accounts: SqliteAccountStore, healthy: None) -> DeploymentManager:  # noqa: F811
    catalog = Catalog.under(workspace)
    return DeploymentManager(
        catalog=catalog,
        author=wired_author(catalog, accounts),
        launcher=AgentLauncher(
            engine=DockerEngine(client=TrackingDocker()),
            health_interval_s=10.0,
            health_sleep=Tick(),
        ),
        store=InMemoryDeploymentStore(),
        secrets=EnvSecretSource({"ANTHROPIC_API_KEY": "k"}),
        user_owned=lambda agent: accounts.owner("agent", agent) != OPERATOR_PRINCIPAL,
        ready_timeout_s=5.0,
        ready_poll_s=0.0,
        sleep=NoSleep(),
    )


@pytest.fixture
def app(manager: DeploymentManager, accounts: SqliteAccountStore) -> FastAPI:
    logins = Logins(
        {"operator": hash_password("fake-operator-pass")},
        ttl_s=600,
        accounts=accounts,
        signup_max_accounts=10,
    )
    return create_app(
        InMemoryRunStore(),
        token=TOKEN,
        catalog=manager.catalog,
        author=manager.author,
        deployments=manager,
        logins=logins,
    )


@asynccontextmanager
async def session(
    app: FastAPI, accounts: SqliteAccountStore, name: str | None
) -> AsyncIterator[httpx.AsyncClient]:
    """``name`` 이면 그 user 세션 (가입), None 이면 운영자 토큰."""
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="https://cp",
        headers=SAME_ORIGIN if name else OPERATOR,
    ) as api:
        if name is not None:
            form = {"username": name, "password": PASSWORD}
            await api.post("/v1/login", json=form)
            if SESSION_COOKIE not in api.cookies:
                form["code"] = accounts.issue_invite().code
                assert (await api.post("/v1/signup", json=form)).status_code == 204
        yield api


async def created(api: httpx.AsyncClient, kind: str, document: dict[str, Any]) -> str:
    response = await api.post(f"/v1/{kind}", json=unnamed(document))
    assert response.status_code == 201, response.text
    return str(response.json()["name"])


async def deploy(api: httpx.AsyncClient, graph: str) -> httpx.Response:
    return await api.post("/v1/deployments", json={"graph": graph})


async def alice_reaching_out(app: FastAPI, accounts: SqliteAccountStore) -> tuple[str, str]:
    """alice 의 외부 접속 에이전트와 그 그래프 — 저장은 승인 없이 통과한다 (완료 조건 3)."""
    async with session(app, accounts, "alice") as alice:
        validated = await alice.post(
            "/v1/validate", json={"agents": [reaching(agent_doc(ALPHA), HOST)]}
        )
        assert validated.status_code == 200, validated.text
        assert "external_access" not in str(validated.json())
        agent = await created(alice, "agents", reaching(agent_doc(ALPHA), HOST))
        graph = await created(alice, "graphs", graph_doc(ALPHA, agent=agent))
    return agent, graph


# --- E. 배포 라우트의 외부 접속 게이트 ---------------------------------------------


async def test_deploy_route_refuses_unapproved_user_reach_until_approved_and_after_revoke(
    app, accounts, manager
):
    agent, graph = await alice_reaching_out(app, accounts)
    async with session(app, accounts, None) as ops:
        refused = await deploy(ops, graph)
        assert refused.status_code == 400, refused.text
        assert "external access" in refused.text

        pending = (await ops.get("/v1/external-access")).json()["items"]
        assert [(i["agent"], i["owner"], i["state"]) for i in pending] == [
            (agent, "alice", "pending")
        ]
        assert pending[0]["targets"] == [{"kind": "egress", "target": HOST}]
        fingerprint = pending[0]["fingerprint"]

        approved = await ops.post(
            f"/v1/agents/{agent}/external-access/approve", json={"fingerprint": fingerprint}
        )
        assert approved.status_code == 200, approved.text
        record = await deploy(ops, graph)
        assert record.status_code == 201, record.text
        assert (await ops.delete(f"/v1/deployments/{record.json()['deployment_id']}")).is_success

        revoked = await ops.post(f"/v1/agents/{agent}/external-access/revoke")
        assert revoked.status_code == 204
        assert (await ops.post(f"/v1/agents/{agent}/external-access/revoke")).status_code == 204
        assert (await deploy(ops, graph)).status_code == 400
    await manager.launcher.stop_all()


async def test_an_operator_agent_with_outside_reach_deploys_without_approval(
    app, accounts, manager, workspace
):
    write(workspace / "agents" / ALPHA / "manifest.yaml", reaching(agent_doc(ALPHA), HOST))
    write(workspace / "graphs" / f"{OPS_GRAPH}.yaml", graph_doc(OPS_GRAPH))
    async with session(app, accounts, None) as ops:
        response = await deploy(ops, OPS_GRAPH)
        assert response.status_code == 201, response.text
        assert (await ops.get("/v1/external-access")).json()["items"] == []
    await manager.launcher.stop_all()


async def test_changed_targets_need_a_new_approval(app, accounts, manager):
    agent, graph = await alice_reaching_out(app, accounts)
    saved = manager.catalog.agent(agent)
    targets = external_targets(saved)
    accounts.approve_external(agent, external_fingerprint(targets), targets, OPERATOR_PRINCIPAL)
    topology = manager.catalog.graph(graph)

    def check(manifest: AgentManifest) -> list[str]:
        report = manager.author.validate(
            graphs=[topology], agents=[manifest], with_saved_graphs=False, deploying=True
        )
        return [f.check for f in report.findings]

    assert check(saved) == []
    widened = AgentManifest.model_validate(
        {**saved.model_dump(mode="json", by_alias=True), **reaching(saved_doc(saved), "b.example")}
    )
    assert check(widened) == ["external_access"]
    (finding,) = manager.author.validate(
        graphs=[topology], agents=[widened], with_saved_graphs=False, deploying=True
    ).findings
    assert finding.code is ErrorCode.ACC_001
    assert finding.details["kind"] == "external_access_pending"
    assert finding.details["agent"] == agent
    # 저장 · 초안 검증 (deploying=False) 은 같은 초안을 막지 않는다
    draft = manager.author.validate(graphs=[topology], agents=[widened], with_saved_graphs=False)
    assert draft.ok, draft.findings


def saved_doc(manifest: AgentManifest) -> dict[str, Any]:
    return manifest.model_dump(mode="json", by_alias=True, exclude_none=True)


# --- E. 승인 API · 카탈로그 ------------------------------------------------------


async def test_approval_routes_are_operator_only_and_check_the_fingerprint(app, accounts):
    agent, _ = await alice_reaching_out(app, accounts)
    async with session(app, accounts, "bob") as bob:
        for method, path in (
            ("GET", "/v1/external-access"),
            ("POST", f"/v1/agents/{agent}/external-access/approve"),
            ("POST", f"/v1/agents/{agent}/external-access/revoke"),
        ):
            response = await bob.request(method, path, json={"fingerprint": "x"})
            assert response.status_code == 401, (path, response.text)
    async with session(app, accounts, None) as ops:
        mismatch = await ops.post(
            f"/v1/agents/{agent}/external-access/approve", json={"fingerprint": "0" * 64}
        )
        assert mismatch.status_code == 400
        assert mismatch.json()["error"]["code"] == "VAL_002"
        assert mismatch.json()["error"]["details"]["reason"] == "fingerprint_mismatch"
        unknown = await ops.post(
            "/v1/agents/01mahqfkc9p4q1z6hk8jbrewsa/external-access/approve",
            json={"fingerprint": "0" * 64},
        )
        assert unknown.status_code == 404
        assert unknown.json()["error"]["code"] == "NF_001"
        not_required = await ops.post(
            f"/v1/agents/{ALPHA}/external-access/approve", json={"fingerprint": "0" * 64}
        )
        assert not_required.json()["error"]["details"]["reason"] == "not_required"


async def test_the_catalog_carries_external_access_for_owner_and_operator(app, accounts):
    agent, _ = await alice_reaching_out(app, accounts)
    async with session(app, accounts, None) as ops:
        items = (await ops.get("/v1/agents")).json()["items"]
        listed = {i["name"]: i["external_access"] for i in items}
        assert listed[agent]["state"] == "pending"
        assert listed[ALPHA]["state"] == "not_required"
        single = (await ops.get(f"/v1/agents/{agent}/external-access")).json()
        assert single == listed[agent]
        # 본문은 그대로다 — UI 가 본문을 고쳐 다시 저장한다
        assert "external_access" not in (await ops.get(f"/v1/agents/{agent}")).json()
    async with session(app, accounts, "alice") as alice:
        mine = (await alice.get("/v1/agents")).json()["items"]
        assert [i["external_access"] for i in mine] == [listed[agent]]
        assert (await alice.get(f"/v1/agents/{agent}/external-access")).json() == listed[agent]
    async with session(app, accounts, "bob") as bob:
        assert (await bob.get(f"/v1/agents/{agent}/external-access")).status_code == 404


async def test_shown_targets_name_the_actual_host_without_changing_the_approval(
    app, accounts, manager
):
    """적힌 표기와 실제 연결 이름이 다르면 함께 보이고, 지문은 적힌 선언 그대로다 (#1303)."""
    urls = {
        "ascii": "https://mcp.example/mcp",
        "broken": "https://a..b/mcp",
        "wide": "https://ｅvil.example/mcp",
    }
    document = reaching(agent_doc(ALPHA), HOST, "1572395042", f"{HOST}:443")
    document["spec"]["mcp"] = {
        "servers": [
            {"name": name, "transport": "streamable-http", "url": url} for name, url in urls.items()
        ]
    }
    async with session(app, accounts, "alice") as alice:
        agent = await created(alice, "agents", document)
        graph = await created(alice, "graphs", graph_doc(ALPHA, agent=agent))
    shown = [
        {"kind": "egress", "target": "1572395042", "connects_to": "93.184.216.34"},
        {"kind": "egress", "target": HOST},
        {"kind": "egress", "target": f"{HOST}:443"},
        {"kind": "mcp", "server": "ascii", "target": urls["ascii"]},
        {"kind": "mcp", "server": "broken", "target": urls["broken"], "connects_to": None},
        {"kind": "mcp", "server": "wide", "target": urls["wide"], "connects_to": "evil.example"},
    ]
    saved = manager.catalog.agent(agent)
    declared = external_fingerprint(external_targets(saved))

    (finding,) = manager.author.validate(
        graphs=[manager.catalog.graph(graph)], with_saved_graphs=False, deploying=True
    ).findings
    assert finding.details["targets"] == shown

    async with session(app, accounts, None) as ops:
        (pending,) = (await ops.get("/v1/external-access")).json()["items"]
        assert (pending["targets"], pending["fingerprint"]) == (shown, declared)
        listed = {i["name"]: i for i in (await ops.get("/v1/agents")).json()["items"]}
        assert listed[agent]["external_access"]["targets"] == shown
        single = (await ops.get(f"/v1/agents/{agent}/external-access")).json()
        assert single["targets"] == shown
        approved = await ops.post(
            f"/v1/agents/{agent}/external-access/approve", json={"fingerprint": declared}
        )
        assert (approved.status_code, approved.json()["targets"]) == (200, shown)
    assert accounts.external_approval(agent) == declared


# --- D. secrets 의 global 스코프 ---------------------------------------------------


async def test_a_user_agent_cannot_use_a_global_only_secret(app, accounts, manager):
    async with session(app, accounts, "alice") as alice:
        agent = await created(alice, "agents", allowing(agent_doc(ALPHA), "ANTHROPIC_API_KEY"))
        graph = await created(alice, "graphs", graph_doc(ALPHA, agent=agent))
    topology: GraphTopology = manager.catalog.graph(graph)
    manifest = manager.catalog.agent(agent)

    report = manager.author.validate(graphs=[topology], with_saved_graphs=False, deploying=True)
    assert [(f.check, f.code) for f in report.findings] == [("env_allowlist", ErrorCode.CFG_002)]
    provision = Provision(env={}, mounts=(), a2a_port=None)
    with pytest.raises(AaestroError) as caught:
        manager._env_for(manifest, provision, "dep")  # noqa: SLF001
    assert caught.value.code == ErrorCode.CFG_002

    # 같은 매니페스트도 운영자 것이면 global 키를 받는다
    operator_owned = manager.catalog.agent(ALPHA).model_copy(update={"spec": manifest.spec})
    assert manager._env_for(operator_owned, provision, "dep") == {"ANTHROPIC_API_KEY": "k"}  # noqa: SLF001


async def test_an_idle_user_agent_does_not_block_an_unrelated_deploy(
    app, accounts, manager, workspace
):
    """배포에 참여하지 않는 사용자 에이전트의 global 전용 키가 남의 배포를 막지 않는다 (#1181)."""
    async with session(app, accounts, "alice") as alice:
        await created(alice, "agents", allowing(agent_doc(ALPHA), "ANTHROPIC_API_KEY"))
        await created(alice, "agents", reaching(agent_doc(ALPHA), HOST))
    write(workspace / "graphs" / f"{OPS_GRAPH}.yaml", graph_doc(OPS_GRAPH))
    async with session(app, accounts, None) as ops:
        response = await deploy(ops, OPS_GRAPH)
        assert response.status_code == 201, response.text
    await manager.launcher.stop_all()


# --- F. 합계 검사는 숨긴 에이전트까지 센다 (#1108) -------------------------------------

BOB_KEY = "01mahqgmny40rm2zqbx8zn68en"
NOBODY_KEY = "01mahqgmny40rm2zqbx8zn68em"
HIDDEN_GROUP = "hiddengroup"
OWN_GROUP = "research"


def exposed(document: dict[str, Any], group: str | None = None) -> dict[str, Any]:
    """a2a 를 켠 (선택적으로 그룹에 속한) 에이전트 선언."""
    spec = {**document["spec"], "a2a": {"enabled": True}}
    metadata = {**document["metadata"], **({"group": group} if group else {})}
    return {**document, "metadata": metadata, "spec": spec}


def group_doc(name: str, **quotas: Any) -> dict[str, Any]:
    return {
        "apiVersion": "aaestro/v1",
        "kind": "Group",
        "metadata": {"name": name, "version": "0.1.0"},
        "spec": {"quotas": quotas},
    }


@pytest.fixture
async def tight(workspace: Path, accounts: SqliteAccountStore, healthy: None):  # noqa: F811
    """합계 한도가 빠듯한 앱을 만든다 — 운영자 ALPHA · bob 의 에이전트가 이미 자리를 쥔다."""
    managers: list[DeploymentManager] = []

    def build(*, alpha_group: str | None = None, **limits: Any) -> FastAPI:
        write(workspace / "groups" / f"{HIDDEN_GROUP}.yaml", group_doc(HIDDEN_GROUP, max_agents=9))
        write(
            workspace / "agents" / ALPHA / "manifest.yaml", exposed(agent_doc(ALPHA), alpha_group)
        )
        write(workspace / "agents" / BOB_KEY / "manifest.yaml", exposed(agent_doc(BOB_KEY)))
        accounts.record_owner("agent", BOB_KEY, "bob")
        write(workspace / "graphs" / f"{OPS_GRAPH}.yaml", graph_doc(OPS_GRAPH))
        catalog = Catalog.under(workspace)
        manager = DeploymentManager(
            catalog=catalog,
            author=wired_author(catalog, accounts, **limits),
            launcher=AgentLauncher(
                engine=DockerEngine(client=TrackingDocker()),
                health_interval_s=10.0,
                health_sleep=Tick(),
            ),
            store=InMemoryDeploymentStore(),
            secrets=EnvSecretSource({"ANTHROPIC_API_KEY": "k"}),
            user_owned=lambda agent: accounts.owner("agent", agent) != OPERATOR_PRINCIPAL,
            ready_timeout_s=5.0,
            ready_poll_s=0.0,
            sleep=NoSleep(),
        )
        managers.append(manager)
        logins = Logins(
            {"operator": hash_password("fake-operator-pass")},
            ttl_s=600,
            accounts=accounts,
            signup_max_accounts=10,
        )
        return create_app(
            InMemoryRunStore(),
            token=TOKEN,
            catalog=catalog,
            author=manager.author,
            deployments=manager,
            logins=logins,
        )

    yield build
    for manager in managers:
        await manager.launcher.stop_all()


async def refused_then_operator_deploys(app: FastAPI, accounts: SqliteAccountStore, draft: dict):
    """alice 의 저장은 거절되고 (본문을 돌려준다), 운영자 배포는 그대로 201 이다."""
    async with session(app, accounts, "alice") as alice:
        accounts.add_group_member(OWN_GROUP, "alice")
        refused = await alice.post("/v1/agents", json=unnamed(draft))
    async with session(app, accounts, None) as ops:
        deployed = await deploy(ops, OPS_GRAPH)
    assert refused.status_code == 400, refused.text
    assert deployed.status_code == 201, deployed.text
    for hidden in (ALPHA, BOB_KEY, HIDDEN_GROUP):
        assert hidden not in refused.text
    return refused


async def test_a_user_save_counts_hidden_agents_against_the_a2a_port_range(
    tight, accounts, workspace
):
    app = tight(a2a_port_range=(9100, 9101))  # ALPHA + bob 이 두 자리를 쥔다
    refused = await refused_then_operator_deploys(app, accounts, exposed(agent_doc(NOBODY_KEY)))

    assert "a2a_ports" in refused.text
    assert '"required":3' in refused.text.replace(" ", "")


async def test_a_user_save_counts_hidden_agents_against_a_group_quota(tight, accounts, workspace):
    write(workspace / "groups" / f"{OWN_GROUP}.yaml", group_doc(OWN_GROUP, max_agents=1))
    app = tight(alpha_group=OWN_GROUP)  # 운영자의 ALPHA 가 그룹의 한 자리를 쥔다
    refused = await refused_then_operator_deploys(
        app,
        accounts,
        agent_doc(NOBODY_KEY)
        | {"metadata": {**agent_doc(NOBODY_KEY)["metadata"], "group": OWN_GROUP}},
    )

    assert "quotas" in refused.text


async def test_a_user_save_counts_hidden_agents_against_the_host_limit(tight, accounts):
    app = tight(host_cpu_cores=2.0)  # ALPHA + bob 이 두 코어를 다 쥔다
    refused = await refused_then_operator_deploys(app, accounts, agent_doc(NOBODY_KEY))

    assert "quotas" in refused.text
