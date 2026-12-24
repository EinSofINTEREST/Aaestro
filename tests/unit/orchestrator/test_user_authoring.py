"""User sessions author their own agents and graphs (#1108).

사용자 세션은 자기 에이전트 · 그래프를 만들고 고치고 지운다. 목록 · 조회에는 자기 것과 멤버 그룹,
게시된 모듈만 보이고, 남의 키는 없는 키와 바이트 단위로 같은 ``NF_001`` 이다.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any

import httpx
import pytest
import yaml

from aaestro.authoring import Author
from aaestro.catalog import Catalog, not_found
from aaestro.core.errors import ErrorCode
from aaestro.orchestrator import control
from aaestro.orchestrator.accounts import SqliteAccountStore
from aaestro.orchestrator.control import create_app
from aaestro.orchestrator.login import SESSION_COOKIE, Logins, hash_password
from aaestro.orchestrator.runstore import InMemoryRunStore
from aaestro.runtime.images import image_tag
from tests.unit.orchestrator.test_control_authoring import ALPHA, agent_doc, graph_doc, unnamed
from tests.unit.orchestrator.test_control_authoring import workspace as workspace  # noqa: F401

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable
    from pathlib import Path

    from fastapi import FastAPI

TOKEN = "control-secret"  # noqa: S105 — 테스트 토큰
OPERATOR = {"authorization": f"Bearer {TOKEN}"}
SAME_ORIGIN = {"x-aaestro-request": "1"}
PASSWORD = "fake-signup-pass-1108"  # noqa: S105 — 가짜 비밀번호
BASE_IMAGE = "aaestro/agent-base:0.1.0"
NOBODY = "01mahqgmny40rm2zqbx8zn68em"
GROUP = "research"


@pytest.fixture
def accounts(tmp_path: Path) -> SqliteAccountStore:
    return SqliteAccountStore(tmp_path / "accounts.db")


@pytest.fixture
def app(workspace: Path, accounts: SqliteAccountStore) -> FastAPI:  # noqa: F811
    return build_app(workspace, accounts)


def build_app(
    workspace: Path,  # noqa: F811
    accounts: SqliteAccountStore,
    *,
    in_use: Callable[[str, str], bool] | None = None,
) -> FastAPI:
    (workspace / "groups" / f"{GROUP}.yaml").write_text(
        yaml.safe_dump(
            {
                "apiVersion": "aaestro/v1",
                "kind": "Group",
                "metadata": {"name": GROUP, "version": "0.1.0"},
                "spec": {},
            }
        ),
        encoding="utf-8",
    )
    catalog = Catalog.under(workspace)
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
        author=Author(catalog=catalog, in_use=in_use),
        logins=logins,
        agent_base_image=BASE_IMAGE,
    )


@asynccontextmanager
async def session(
    app: FastAPI, accounts: SqliteAccountStore, name: str | None
) -> AsyncIterator[httpx.AsyncClient]:
    """``name`` 이면 그 이름의 user 세션 (처음이면 가입), None 이면 운영자 토큰."""
    headers = SAME_ORIGIN if name is not None else {**SAME_ORIGIN, **OPERATOR}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://cp", headers=headers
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


def missing(kind: str, key: str) -> bytes:
    """없는 키의 응답 그대로 — 남의 키 응답과 바이트로 비교한다."""
    return bytes(control._error_response(not_found(kind, key)).body)


def names(response: httpx.Response) -> set[str]:
    assert response.status_code == 200, response.text
    return {item["name"] for item in response.json()["items"]}


def with_subgraph(document: dict[str, Any], graph: str) -> dict[str, Any]:
    spec = {**document["spec"], "nodes": [{"id": "step", "graph": f"graphs/{graph}@1.0.0"}]}
    return {**document, "spec": spec}


def with_compactor(document: dict[str, Any], agent: str) -> dict[str, Any]:
    compaction = {
        "notes": {
            "strategy": "summarize",
            "over_tokens": 100,
            "keep_last": 1,
            "compactor": f"agents/{agent}@0.1.0",
            "template": "step",
        }
    }
    state = {"fields": {"notes": {"type": "array"}}, "compaction": compaction}
    return {**document, "spec": {**document["spec"], "state": state}}


async def alice_declarations(app: FastAPI, accounts: SqliteAccountStore) -> tuple[str, str]:
    async with session(app, accounts, "alice") as alice:
        agent = await created(alice, "agents", agent_doc(NOBODY))
        graph = await created(alice, "graphs", graph_doc(NOBODY, agent=agent))
    return agent, graph


# --- 1. 만들기 · 소유 · 목록 --------------------------------------------------------


async def test_user_creates_agent_and_graph_recorded_as_owner_and_listed_only_to_them(
    app, accounts
):
    agent, graph = await alice_declarations(app, accounts)

    async with session(app, accounts, "bob") as bob:
        bob_agents, bob_graphs = (
            names(await bob.get("/v1/agents")),
            names(await bob.get("/v1/graphs")),
        )
    async with session(app, accounts, "alice") as alice:
        alice_agents = names(await alice.get("/v1/agents"))
        alice_graphs = names(await alice.get("/v1/graphs"))
        alice_one = await alice.get(f"/v1/agents/{agent}")
    async with session(app, accounts, None) as operator:
        operator_agents = names(await operator.get("/v1/agents"))
        operator_graphs = names(await operator.get("/v1/graphs"))

    assert accounts.owner("agent", agent) == "alice"
    assert accounts.owner("graph", graph) == "alice"
    assert (alice_agents, alice_graphs) == ({agent}, {graph})
    assert alice_one.status_code == 200
    assert (bob_agents, bob_graphs) == (set(), set())
    assert {agent, ALPHA} <= operator_agents
    assert graph in operator_graphs


async def test_user_list_hides_other_users_broken_declarations(app, accounts, workspace):  # noqa: F811
    _agent, graph = await alice_declarations(app, accounts)
    # alice 의 그래프 파일이 깨졌다 — 그 문제는 alice · 운영자에게만 보인다
    (workspace / "graphs" / f"{graph}.yaml").write_text("not: [valid", encoding="utf-8")

    async with session(app, accounts, "bob") as bob:
        bob_listing = (await bob.get("/v1/graphs")).json()
        bob_report = (await bob.post("/v1/validate", json={})).json()
    async with session(app, accounts, None) as operator:
        operator_listing = (await operator.get("/v1/graphs")).json()
        operator_report = (await operator.post("/v1/validate", json={})).json()

    assert bob_listing["problems"] == []
    assert bob_report["ok"] is True
    assert len(operator_listing["problems"]) == 1
    assert operator_report["ok"] is False


async def test_user_sees_published_modules(app, accounts):
    async with session(app, accounts, "bob") as bob:
        listed = await bob.get("/v1/modules/promptsets")

    assert names(listed) == {"solo"}


# --- 2. 남의 키 = 없는 키 --------------------------------------------------------


@pytest.mark.parametrize("method", ["GET", "PUT", "DELETE"])
@pytest.mark.parametrize("kind", ["agent", "graph"])
async def test_other_users_key_answers_exactly_like_a_missing_key(app, accounts, method, kind):
    agent, graph = await alice_declarations(app, accounts)
    key = agent if kind == "agent" else graph
    body = agent_doc(key, "0.2.0") if kind == "agent" else graph_doc(key, "1.1.0", agent=agent)

    async with session(app, accounts, "bob") as bob:
        theirs = await bob.request(method, f"/v1/{kind}s/{key}", json=body)
        absent_body = agent_doc(NOBODY) if kind == "agent" else graph_doc(NOBODY, agent=agent)
        absent = await bob.request(method, f"/v1/{kind}s/{NOBODY}", json=absent_body)

    assert theirs.status_code == absent.status_code == 404
    assert theirs.content == missing(kind, key)
    assert absent.content == missing(kind, NOBODY)
    assert accounts.owner(kind, key) == "alice"  # 지워지지도 바뀌지도 않았다


async def test_user_cannot_touch_operator_declarations(app, accounts):
    async with session(app, accounts, "bob") as bob:
        got = await bob.get(f"/v1/agents/{ALPHA}")
        deleted = await bob.delete(f"/v1/agents/{ALPHA}")
    async with session(app, accounts, None) as operator:
        still = await operator.get(f"/v1/agents/{ALPHA}")

    assert got.content == deleted.content == missing("agent", ALPHA)
    assert still.status_code == 200


async def test_owner_updates_and_deletes_their_own_declarations(app, accounts):
    agent, graph = await alice_declarations(app, accounts)

    async with session(app, accounts, "alice") as alice:
        updated = await alice.put(f"/v1/graphs/{graph}", json=graph_doc(graph, "1.1.0", agent))
        removed_graph = await alice.delete(f"/v1/graphs/{graph}")
        removed_agent = await alice.delete(f"/v1/agents/{agent}")

    assert updated.status_code == 200, updated.text
    assert (removed_graph.status_code, removed_agent.status_code) == (204, 204)


async def test_operator_still_reads_and_writes_user_declarations(app, accounts):
    agent, graph = await alice_declarations(app, accounts)

    async with session(app, accounts, None) as operator:
        got = await operator.get(f"/v1/graphs/{graph}")
        updated = await operator.put(f"/v1/graphs/{graph}", json=graph_doc(graph, "1.1.0", agent))

    assert got.status_code == 200
    assert updated.status_code == 200, updated.text


# --- 3. 참조는 자기 키만 -----------------------------------------------------------


async def test_user_graph_referencing_others_agents_or_graphs_is_nf_001(app, accounts):
    alice_agent, alice_graph = await alice_declarations(app, accounts)

    async with session(app, accounts, "bob") as bob:
        own = await created(bob, "agents", agent_doc(NOBODY))
        own_graph = await created(bob, "graphs", graph_doc(NOBODY, agent=own))
        attempts = {
            "alice agent": (graph_doc(NOBODY, agent=alice_agent), ("agent", alice_agent)),
            "operator agent": (graph_doc(NOBODY, agent=ALPHA), ("agent", ALPHA)),
            "alice subgraph": (
                with_subgraph(graph_doc(NOBODY, agent=own), alice_graph),
                ("graph", alice_graph),
            ),
            "alice compactor": (
                with_compactor(graph_doc(NOBODY, agent=own), alice_agent),
                ("agent", alice_agent),
            ),
        }
        answers = {}
        for label, (document, refused) in attempts.items():
            put_body = {**document, "metadata": {"name": own_graph, "version": "1.1.0"}}
            answers[label] = (
                refused,
                [
                    await bob.post("/v1/graphs", json=unnamed(document)),
                    await bob.put(f"/v1/graphs/{own_graph}", json=put_body),
                    await bob.post("/v1/validate", json={"graphs": [document]}),
                    await bob.put("/v1/declarations", json={"graphs": {own_graph: put_body}}),
                ],
            )

    for label, ((kind, key), responses) in answers.items():
        assert [r.content for r in responses] == [missing(kind, key)] * 4, label


async def test_user_validate_accepts_references_to_its_own_drafts(app, accounts):
    async with session(app, accounts, "bob") as bob:
        report = await bob.post(
            "/v1/validate",
            json={"agents": [agent_doc(NOBODY)], "graphs": [graph_doc(NOBODY, agent=NOBODY)]},
        )

    assert report.status_code == 200, report.text
    assert report.json()["ok"] is True


async def test_user_bulk_put_with_any_key_it_does_not_own_is_nf_001(app, accounts):
    alice_agent, _graph = await alice_declarations(app, accounts)

    async with session(app, accounts, "bob") as bob:
        own = await created(bob, "agents", agent_doc(NOBODY))
        mixed = await bob.put(
            "/v1/declarations",
            json={"agents": {own: agent_doc(own, "0.2.0"), alice_agent: agent_doc(alice_agent)}},
        )
        alone = await bob.put("/v1/declarations", json={"agents": {own: agent_doc(own, "0.2.0")}})

    assert mixed.content == missing("agent", alice_agent)
    assert alone.status_code == 200, alone.text


# --- 4. 그룹 -----------------------------------------------------------------------


def grouped(group: str) -> dict[str, Any]:
    document = agent_doc(NOBODY)
    return {**document, "metadata": {**document["metadata"], "group": group}}


async def test_user_agent_in_a_group_it_does_not_belong_to_is_nf_001_until_added(app, accounts):
    async with session(app, accounts, "bob") as bob:
        refused = await bob.post("/v1/agents", json=unnamed(grouped(GROUP)))
        groups_before = names(await bob.get("/v1/groups"))
        accounts.add_group_member(GROUP, "bob")
        accepted = await bob.post("/v1/agents", json=unnamed(grouped(GROUP)))
        groups_after = names(await bob.get("/v1/groups"))
        global_group = await bob.get("/v1/groups/global")
        own_group = await bob.get(f"/v1/groups/{GROUP}")
    async with session(app, accounts, None) as operator:
        operator_groups = names(await operator.get("/v1/groups"))

    assert refused.content == missing("group", GROUP)
    assert groups_before == set()
    assert accepted.status_code == 201, accepted.text
    assert groups_after == {GROUP}
    assert global_group.content == missing("group", "global")
    assert own_group.status_code == 200
    assert {GROUP, "global"} <= operator_groups


# --- 5. 이미지 ---------------------------------------------------------------------


def imaged(document: dict[str, Any], image: str) -> dict[str, Any]:
    return {**document, "spec": {**document["spec"], "runtime": {"image": image}}}


async def test_user_agent_image_is_unset_base_or_its_own_build_tag(app, accounts):
    evil = "registry.example/evil:1.0.0"
    async with session(app, accounts, "bob") as bob:
        refused = await bob.post("/v1/agents", json=unnamed(imaged(agent_doc(NOBODY), evil)))
        base = await bob.post("/v1/agents", json=unnamed(imaged(agent_doc(NOBODY), BASE_IMAGE)))
        key = await created(bob, "agents", agent_doc(NOBODY))
        own_tag = await bob.put(
            f"/v1/agents/{key}", json=imaged(agent_doc(key, "0.2.0"), image_tag(key, "0.2.0"))
        )
        other_tag = await bob.put(
            f"/v1/agents/{key}", json=imaged(agent_doc(key, "0.3.0"), image_tag(ALPHA, "0.3.0"))
        )
    async with session(app, accounts, None) as operator:
        operator_evil = await operator.post(
            "/v1/agents", json=unnamed(imaged(agent_doc(NOBODY), evil))
        )

    assert refused.status_code == 400
    error = refused.json()["error"]
    assert error["code"] == ErrorCode.VAL_002
    assert error["details"] == {"field": "runtime.image", "reason": "not_allowed"}
    assert evil not in refused.text
    assert base.status_code == 201, base.text
    assert own_tag.status_code == 200, own_tag.text
    assert other_tag.status_code == 400
    assert operator_evil.status_code == 201, operator_evil.text  # 운영자는 그대로다


# --- 6. 운영자 라우트 ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/v1/deployments"),
        ("GET", "/v1/runs"),
        ("GET", "/v1/agents/{key}/materials"),
        ("PUT", "/v1/agents/{key}/materials"),
        ("POST", "/v1/invites"),
        ("GET", "/v1/accounts"),
    ],
)
async def test_user_session_on_operator_routes_is_401(app, accounts, method, path):
    async with session(app, accounts, "bob") as bob:
        own = await created(bob, "agents", agent_doc(NOBODY))
        response = await bob.request(method, path.format(key=own), json={})

    assert response.status_code == 401


async def test_user_state_change_without_the_same_origin_header_is_refused(app, accounts):
    async with session(app, accounts, "bob") as bob:
        response = await bob.post(
            "/v1/agents", json=unnamed(agent_doc(NOBODY)), headers={"x-aaestro-request": "0"}
        )

    assert response.status_code == 400
    assert response.json()["error"]["details"]["field"] == "x-aaestro-request"


# --- 남의 선언 · 운영자 자산이 사용자 응답에 새지 않는다 ---------------------------------


def write_yaml(path: Path, document: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")


async def test_user_validate_ignores_a_broken_non_member_group(app, accounts, workspace):  # noqa: F811
    hidden = "hidden-team"
    write_yaml(
        workspace / "groups" / f"{hidden}.yaml",
        {
            "apiVersion": "aaestro/v1",
            "kind": "Group",
            "metadata": {"name": hidden, "version": "0.1.0"},
            "spec": {"memory": {"spaces": [{"ref": "memorysets/missing@0.1.0", "as": "k"}]}},
        },
    )

    async with session(app, accounts, "bob") as bob:
        own = await created(bob, "agents", agent_doc(NOBODY))
        user_report = await bob.post("/v1/validate", json={"agents": [agent_doc(own, "0.2.0")]})
    async with session(app, accounts, None) as operator:
        operator_report = await operator.post("/v1/validate", json={})

    assert user_report.json()["ok"] is True, user_report.text
    assert hidden not in user_report.text
    assert "missing" not in user_report.text
    assert operator_report.json()["ok"] is False  # 대조군 — 결함은 실제로 있다
    assert hidden in operator_report.text


async def test_user_delete_refused_by_a_channel_does_not_name_the_channel(
    app,
    accounts,
    workspace,  # noqa: F811
):
    async with session(app, accounts, "bob") as bob:
        own = await created(bob, "agents", agent_doc(NOBODY))
        write_yaml(
            workspace / "channels" / "hidden-chan.yaml",
            {
                "apiVersion": "aaestro/v1",
                "kind": "Channel",
                "metadata": {"name": "hidden-chan", "version": "0.1.0"},
                "spec": {
                    "platform": "telegram",
                    "secrets": {"bot": "OPS_BOT_TOKEN"},
                    "bindings": [
                        {"match": {"direct": True}, "target": {"input_key": "text", "agent": own}}
                    ],
                    "users": {"allow": ["42"]},
                },
            },
        )
        refused = await bob.delete(f"/v1/agents/{own}")
    async with session(app, accounts, None) as operator:
        operator_refused = await operator.delete(f"/v1/agents/{own}")

    assert refused.status_code == 400
    assert "hidden-chan" not in refused.text
    assert refused.json()["error"]["details"] == {"agent": own}
    assert operator_refused.json()["error"]["details"]["referenced_by"] == ["hidden-chan"]


async def test_user_delete_refused_while_deployed_names_only_its_own_key(
    workspace,
    accounts,  # noqa: F811
):
    app = build_app(workspace, accounts, in_use=lambda _kind, _name: True)
    async with session(app, accounts, "bob") as bob:
        own = await created(bob, "agents", agent_doc(NOBODY))
        refused = await bob.delete(f"/v1/agents/{own}")

    assert refused.status_code == 400
    assert refused.json()["error"]["details"] == {"kind": "agent", "name": own}


async def test_user_bulk_save_that_breaks_an_operator_graph_is_refused_without_naming_it(
    app, accounts
):
    """운영자 그래프가 사용자 에이전트를 고정 참조하면 일괄 저장도 단건처럼 거절된다 (#1183)."""
    async with session(app, accounts, "alice") as alice:
        agent = await created(alice, "agents", agent_doc(NOBODY))
    async with session(app, accounts, None) as operator:
        graph = await created(operator, "graphs", graph_doc(NOBODY, agent=agent))
    async with session(app, accounts, "alice") as alice:
        bulk = await alice.put(
            "/v1/declarations", json={"agents": {agent: agent_doc(agent, "0.2.0")}}
        )
        single = await alice.put(f"/v1/agents/{agent}", json=agent_doc(agent, "0.2.0"))

    assert bulk.status_code == single.status_code == 400
    assert bulk.json()["error"]["code"] == ErrorCode.VAL_002
    assert bulk.json()["error"]["message"] == "agent change would break graphs that use it"
    assert bulk.json()["error"]["details"] == {"agents": [agent]}
    assert graph not in bulk.text
