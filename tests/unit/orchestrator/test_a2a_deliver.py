"""A2A response budget at the control plane — ``POST /v1/access/a2a/deliver`` (#372).

피호출자가 응답 ``output`` 을 넘기면 control plane 이 (호출자 → 이 신원) 연결의 예산을 적용한다.
``reference`` 원문은 **호출자** 의 전달 디렉토리에만 남는다.
"""

from __future__ import annotations

import dataclasses
from pathlib import Path

import httpx
import pytest

from aaestro.access.baselines import A2ABaseline
from aaestro.access.model import ResourceKind
from aaestro.access.registry import AccessRegistry
from aaestro.access.store import InMemoryAccessStore
from aaestro.artifacts.scope import DELIVERED_SCOPE
from aaestro.catalog import Catalog
from aaestro.core.agent import DELIVERED_KEYS, TRUNCATED_KEYS
from aaestro.orchestrator.access_api import DELIVER_BODY_LIMIT, DELIVER_ROUTE
from aaestro.orchestrator.control import create_app
from aaestro.orchestrator.runstore import InMemoryRunStore
from tests.fixtures.access import agent, write
from tests.unit.runtime.test_deployments import graph_doc

CONTROL = "control-token"
ENFORCER = "enforcer-token"
BIG = {"report": "word " * 2000, "note": "ok"}
BUDGETS = {
    "refs": {"tokens": 50, "overflow": "reference"},
    "cuts": {"tokens": 50, "overflow": "truncate"},
    "fails": {"tokens": 50, "overflow": "fail"},
    "plain": None,
}


def workspace(tmp_path: Path) -> Catalog:
    """그래프마다 alpha(n1) → beta(n0) 한 연결 — gamma 는 노드지만 연결이 없다."""
    for name in ("alpha", "beta", "gamma"):
        write(tmp_path / "agents" / name / "manifest.yaml", agent(name))
    for graph, budget in BUDGETS.items():
        doc = graph_doc(graph, ["beta", "alpha", "gamma"])
        connection: dict = {"caller": "n1", "callee": "n0"}
        if budget is not None:
            connection["response_budget"] = budget
        doc["spec"]["connections"] = [connection]
        write(tmp_path / "graphs" / f"{graph}.yaml", doc)
    return Catalog.under(tmp_path)


@pytest.fixture
def state_root(tmp_path: Path) -> Path:
    return tmp_path / "state"


@pytest.fixture
def registry(tmp_path: Path, state_root: Path) -> AccessRegistry:
    catalog = workspace(tmp_path / "ws")
    store = InMemoryAccessStore()
    return AccessRegistry(
        store=store,
        catalog=catalog,
        baselines={ResourceKind.A2A: A2ABaseline(catalog, store)},
        delivery_root=state_root,
    )


@pytest.fixture
async def api(registry):
    app = create_app(
        InMemoryRunStore(),
        catalog=registry.catalog,
        token=CONTROL,
        access=registry,
        enforcer_token=ENFORCER,
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://cp"
    ) as client:
        yield client


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def body(output: dict, caller: str = "alpha") -> dict:
    return {"caller": caller, "run_id": "run-1", "a2a_task_id": "t-1", "output": output}


def files_under(root: Path) -> list[Path]:
    return sorted(p for p in root.rglob("*") if p.is_file()) if root.exists() else []


async def test_a_large_reference_response_is_substituted_and_kept_for_the_caller_only(
    api, registry, state_root
):
    callee = registry.issue_identity("beta", "dep-1", graph="refs")

    answered = await api.post(DELIVER_ROUTE, json=body(BIG), headers=bearer(callee))

    assert answered.status_code == 200, answered.text
    output = answered.json()["output"]
    assert output["note"] == "ok"
    assert set(output["report"]) == DELIVERED_KEYS
    written = files_under(state_root)
    caller_dir = state_root / DELIVERED_SCOPE / "dep-1" / "alpha" / DELIVERED_SCOPE
    assert written and all(caller_dir in path.parents for path in written)
    assert written[0].read_text(encoding="utf-8") == BIG["report"]


@pytest.mark.parametrize("graph", ["refs", "plain"])
async def test_a_response_within_budget_or_without_one_is_unchanged(
    api, registry, graph, state_root
):
    callee = registry.issue_identity("beta", "dep-1", graph=graph)
    output = BIG if graph == "plain" else {"report": "short"}

    answered = await api.post(DELIVER_ROUTE, json=body(output), headers=bearer(callee))

    assert answered.status_code == 200, answered.text
    assert answered.json()["output"] == output
    assert files_under(state_root) == []


async def test_truncate_cuts_without_writing(api, registry, state_root):
    callee = registry.issue_identity("beta", "dep-1", graph="cuts")

    answered = await api.post(DELIVER_ROUTE, json=body(BIG), headers=bearer(callee))

    assert answered.status_code == 200, answered.text
    assert set(answered.json()["output"]["report"]) == TRUNCATED_KEYS
    assert files_under(state_root) == []


async def test_fail_is_a_budget_val_002(api, registry):
    callee = registry.issue_identity("beta", "dep-1", graph="fails")

    answered = await api.post(DELIVER_ROUTE, json=body(BIG), headers=bearer(callee))

    assert answered.status_code == 400
    error = answered.json()["error"]
    assert (error["code"], error["details"]["kind"]) == ("VAL_002", "budget")
    assert "word" not in answered.text


@pytest.mark.parametrize(("who", "caller"), [("gamma", "alpha"), ("beta", "gamma")])
async def test_an_identity_outside_the_connection_is_refused_and_writes_nothing(
    api, registry, state_root, who, caller
):
    """연결의 피호출자가 아닌 신원 · 선언되지 않은 호출자 — 남의 디렉토리에 쓰지 못한다."""
    credential = registry.issue_identity(who, "dep-1", graph="refs")

    answered = await api.post(DELIVER_ROUTE, json=body(BIG, caller), headers=bearer(credential))

    assert answered.status_code == 403
    assert answered.json()["error"]["code"] == "ACC_001"
    assert files_under(state_root) == []


@pytest.mark.parametrize("token", [None, "made-up", ENFORCER])
async def test_no_agent_credential_is_401_before_routing(api, token):
    headers = bearer(token) if token else {}

    answered = await api.post(DELIVER_ROUTE, json=body(BIG), headers=headers)

    assert answered.status_code == 401


async def test_the_control_token_is_not_an_agent_identity(api):
    answered = await api.post(DELIVER_ROUTE, json=body(BIG), headers=bearer(CONTROL))

    assert answered.status_code == 403
    assert answered.json()["error"]["code"] == "ACC_001"


async def test_reference_without_a_root_is_graph_001(tmp_path):
    catalog = workspace(tmp_path / "ws")
    store = InMemoryAccessStore()
    registry = AccessRegistry(
        store=store, catalog=catalog, baselines={ResourceKind.A2A: A2ABaseline(catalog, store)}
    )
    app = create_app(
        InMemoryRunStore(), catalog=catalog, token=CONTROL, access=registry, enforcer_token=ENFORCER
    )
    callee = registry.issue_identity("beta", "dep-1", graph="refs")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://cp"
    ) as client:
        answered = await client.post(DELIVER_ROUTE, json=body(BIG), headers=bearer(callee))

    assert answered.json()["error"]["code"] == "GRAPH_001"


@pytest.mark.parametrize("field", ["caller", "run_id", "a2a_task_id"])
async def test_identifiers_are_checked_and_not_echoed(api, registry, field):
    callee = registry.issue_identity("beta", "dep-1", graph="refs")
    sent = body({"a": "b"}) | {field: " evil\n"}

    answered = await api.post(DELIVER_ROUTE, json=sent, headers=bearer(callee))

    assert answered.status_code == 400
    assert answered.json()["error"]["code"] == "VAL_002"
    assert "evil" not in answered.text


async def test_the_body_cap_is_4_mib_and_matches_agentd(api, registry):
    from aaestro.agentd.server import MAX_BODY_BYTES

    callee = registry.issue_identity("beta", "dep-1", graph="plain")
    # 1 MiB (control plane 기본 상한) 를 넘어도 이 라우트는 받는다
    fits = await api.post(
        DELIVER_ROUTE, json=body({"report": "x" * (2 * 1024 * 1024)}), headers=bearer(callee)
    )
    over = await api.post(
        DELIVER_ROUTE,
        content=b'{"output": "' + b"x" * DELIVER_BODY_LIMIT + b'"}',
        headers=bearer(callee) | {"Content-Type": "application/json"},
    )

    assert DELIVER_BODY_LIMIT == MAX_BODY_BYTES
    assert fits.status_code == 200, fits.text[:200]
    assert over.status_code == 413
    assert over.json()["error"]["code"] == "VAL_002"


@pytest.mark.parametrize("deployment", ["", None])
async def test_reference_without_the_callees_deployment_is_graph_001(
    api, registry, state_root, deployment
):
    """배포 id 없는 신원은 원문을 둘 디렉토리를 모른다 — 원본을 보내지 않고 거절한다."""
    credential = registry.issue_identity("beta", "dep-1", graph="refs")
    identity = registry.identity_of(credential)
    registry.store.put_identity(
        dataclasses.replace(identity, deployment_id=deployment)  # type: ignore[arg-type]
    )

    answered = await api.post(DELIVER_ROUTE, json=body(BIG), headers=bearer(credential))

    assert answered.json()["error"]["code"] == "GRAPH_001"
    assert "word" not in answered.text
    assert files_under(state_root) == []
