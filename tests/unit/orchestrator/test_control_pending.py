"""Routes for held calls (#1072) — the enforcer holds and waits, the operator lists and decides.

GET 과 POST 가 한 경로 (``/v1/access/pending``) 를 나눠 쓴다 — 라우팅 전 검사는 경로만 보므로
메서드별 자격은 라우트 검사가 가른다. 남의 메서드로 오면 401 이어야 한다.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import httpx
import pytest

from aaestro.access.registry import AccessRegistry
from aaestro.access.store import InMemoryAccessStore
from aaestro.catalog import Catalog
from aaestro.core.body_caps import CONTROL_PLANE_BODY_MAX_BYTES
from aaestro.orchestrator.control import create_app
from aaestro.orchestrator.runstore import InMemoryRunStore
from tests.fixtures.access import WORKER, access_workspace

CONTROL = "control-token"
ENFORCER = "enforcer-token"
OPERATOR = {"authorization": f"Bearer {CONTROL}"}
ENFORCING = {"authorization": f"Bearer {ENFORCER}"}
HOLD = {"agent": WORKER, "kind": "mcp_tool", "target": "mail/send", "summary": "send"}


@pytest.fixture
def registry(tmp_path: Path) -> AccessRegistry:
    return AccessRegistry(
        store=InMemoryAccessStore(), catalog=Catalog.under(access_workspace(tmp_path))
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


async def hold(api) -> dict:
    response = await api.post("/v1/access/pending", json=HOLD, headers=ENFORCING)
    assert response.status_code == 201, response.text
    return response.json()


async def test_the_enforcer_holds_and_the_operator_decides(api):
    held = await hold(api)

    listed = await api.get("/v1/access/pending", headers=OPERATOR)
    decided = await api.post(
        f"/v1/access/pending/{held['pending_id']}/decisions",
        json={"verdict": "approve", "reason": "expected"},
        headers=OPERATOR,
    )
    waited = await api.post(
        "/v1/access/pending/wait",
        json={"pending_id": held["pending_id"], "wait_s": 1},
        headers=ENFORCING,
    )

    assert held["status"] == "pending" and "claimed_run_id" not in held
    assert [a["pending_id"] for a in listed.json()["pending"]] == [held["pending_id"]]
    assert all("claimed_run_id" not in a for a in listed.json()["pending"])
    assert decided.status_code == 200
    assert decided.json()["status"] == "approved" and decided.json()["decided_by"] == "operator"
    assert "claimed_run_id" not in decided.json()
    assert waited.json()["status"] == "approved"


async def test_a_second_decision_is_409_acc_004(api):
    held = await hold(api)
    path = f"/v1/access/pending/{held['pending_id']}/decisions"

    await api.post(path, json={"verdict": "deny"}, headers=OPERATOR)
    again = await api.post(path, json={"verdict": "approve"}, headers=OPERATOR)

    assert again.status_code == 409
    assert again.json()["error"]["code"] == "ACC_004"


async def test_an_unknown_id_is_404_nf_001(api):
    response = await api.post(
        "/v1/access/pending/nope/decisions", json={"verdict": "deny"}, headers=OPERATOR
    )

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "NF_001"


@pytest.mark.parametrize(
    ("method", "path", "headers"),
    [
        pytest.param("POST", "/v1/access/pending", OPERATOR, id="operator-cannot-hold"),
        pytest.param("POST", "/v1/access/pending/wait", OPERATOR, id="operator-cannot-wait"),
        pytest.param("GET", "/v1/access/pending", ENFORCING, id="enforcer-cannot-list"),
        pytest.param(
            "POST", "/v1/access/pending/x/decisions", ENFORCING, id="enforcer-cannot-decide"
        ),
    ],
)
async def test_each_audience_reaches_only_its_own_routes(api, method, path, headers):
    response = await api.request(method, path, json=HOLD | {"verdict": "deny"}, headers=headers)

    assert response.status_code == 401


async def test_an_agent_credential_cannot_hold(api, registry):
    credential = registry.issue_identity(WORKER, "dep-1")

    response = await api.post(
        "/v1/access/pending", json=HOLD, headers={"authorization": f"Bearer {credential}"}
    )

    assert response.status_code == 401


@pytest.mark.parametrize(
    "body",
    [
        pytest.param(HOLD | {"agent": "bad\nname"}, id="agent"),
        pytest.param(HOLD | {"claimed_run_id": None}, id="removed-claimed-run-id"),
        pytest.param(HOLD | {"target": "has space"}, id="target"),
        pytest.param(HOLD | {"kind": "memory"}, id="kind"),
        pytest.param(HOLD | {"deadline": 9}, id="unknown-key"),
    ],
)
async def test_a_malformed_hold_is_val_002_without_the_value(api, body):
    response = await api.post("/v1/access/pending", json=body, headers=ENFORCING)

    assert response.status_code == 400
    assert response.json()["error"]["code"] in {"VAL_001", "VAL_002"}
    for value in ("bad\nname", " padded", "has space"):
        assert value not in response.text


@pytest.mark.parametrize("wait_s", [0, -1, 31])
async def test_the_wait_is_bounded(api, wait_s):
    held = await hold(api)

    response = await api.post(
        "/v1/access/pending/wait",
        json={"pending_id": held["pending_id"], "wait_s": wait_s},
        headers=ENFORCING,
    )

    assert response.status_code == 400


async def test_a_reason_with_control_characters_is_refused(api):
    held = await hold(api)

    response = await api.post(
        f"/v1/access/pending/{held['pending_id']}/decisions",
        json={"verdict": "approve", "reason": "ok\nforged line"},
        headers=OPERATOR,
    )

    assert response.status_code == 400
    assert "forged" not in response.text


async def test_an_oversized_hold_is_413(api):
    body = HOLD | {"summary": "x" * (CONTROL_PLANE_BODY_MAX_BYTES + 1)}

    response = await api.post("/v1/access/pending", json=body, headers=ENFORCING)

    assert response.status_code == 413


async def test_without_a_credential_the_oversized_body_is_still_401(api):
    body = HOLD | {"summary": "x" * (CONTROL_PLANE_BODY_MAX_BYTES + 1)}

    response = await api.post(
        "/v1/access/pending", json=body, headers={"authorization": "Bearer nope"}
    )

    assert response.status_code == 401


async def test_the_list_holds_only_calls_still_waiting(api, registry):
    decided, expired, waiting = await hold(api), await hold(api), await hold(api)
    await api.post(
        f"/v1/access/pending/{decided['pending_id']}/decisions",
        json={"verdict": "deny"},
        headers=OPERATOR,
    )
    # 남은 하나만 마감을 늦추고 시계를 다른 둘의 마감으로 옮긴다
    store = registry.store
    store.put_pending(
        replace(store.pending(waiting["pending_id"]), deadline=expired["deadline"] + 60)
    )
    registry.clock = lambda: expired["deadline"]

    listed = await api.get("/v1/access/pending", headers=OPERATOR)

    assert [a["pending_id"] for a in listed.json()["pending"]] == [waiting["pending_id"]]
    assert registry.store.pending(expired["pending_id"]).status == "expired"


# --- 승인 기억 (#1074) -----------------------------------------------------------


async def test_an_approval_remembered_for_a_task_settles_the_next_hold_at_once(api):
    first = await api.post(
        "/v1/access/pending", json=HOLD | {"claimed_task_id": "task-1"}, headers=ENFORCING
    )
    decided = await api.post(
        f"/v1/access/pending/{first.json()['pending_id']}/decisions",
        json={"verdict": "approve", "remember": "task"},
        headers=OPERATOR,
    )
    again = await api.post(
        "/v1/access/pending", json=HOLD | {"claimed_task_id": "task-1"}, headers=ENFORCING
    )
    other = await api.post(
        "/v1/access/pending", json=HOLD | {"claimed_task_id": "task-2"}, headers=ENFORCING
    )
    peer = await api.post(
        "/v1/access/pending",
        json=HOLD | {"claimed_task_id": "task-1", "claimed_caller": "planner"},
        headers=ENFORCING,
    )

    assert first.json()["claimed_task_id"] == "task-1"
    assert first.json()["claimed_caller"] is None
    assert peer.json()["claimed_caller"] == "planner"
    assert peer.json()["status"] == "pending", "다른 호출자의 같은 태스크 id 에 승인 기억이 쓰였다"
    assert decided.json()["remember"] == "task" and decided.json()["status"] == "approved"
    assert again.status_code == 201
    assert again.json()["status"] == "approved"
    assert again.json()["decided_by"] == "system:remembered"
    assert again.json()["pending_id"] != first.json()["pending_id"], "감사 기록이 새로 남지 않았다"
    assert other.json()["status"] == "pending", "다른 태스크에 승인 기억이 쓰였다"


async def test_remember_with_a_denial_is_val_002_and_decides_nothing(api, registry):
    held = await hold(api)

    response = await api.post(
        f"/v1/access/pending/{held['pending_id']}/decisions",
        json={"verdict": "deny", "remember": "task"},
        headers=OPERATOR,
    )

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "VAL_002"
    assert registry.store.pending(held["pending_id"]).status == "pending"


async def test_an_always_approval_is_accepted_and_a_denied_one_is_val_002(api, registry):
    held = await hold(api)
    refused = await api.post(
        f"/v1/access/pending/{held['pending_id']}/decisions",
        json={"verdict": "deny", "remember": "always"},
        headers=OPERATOR,
    )
    decided = await api.post(
        f"/v1/access/pending/{held['pending_id']}/decisions",
        json={"verdict": "approve", "remember": "always"},
        headers=OPERATOR,
    )

    assert refused.status_code == 400 and refused.json()["error"]["code"] == "VAL_002"
    assert decided.status_code == 200 and decided.json()["remember"] == "always"


@pytest.mark.parametrize("remember", ["run", "", None, 1])
async def test_an_unknown_remember_scope_is_refused(api, remember):
    held = await hold(api)

    response = await api.post(
        f"/v1/access/pending/{held['pending_id']}/decisions",
        json={"verdict": "approve", "remember": remember},
        headers=OPERATOR,
    )

    # None 은 기억 없는 승인과 같다
    assert response.status_code == (200 if remember is None else 400)


@pytest.mark.parametrize("field", ["claimed_task_id", "claimed_caller"])
async def test_a_malformed_claimed_task_id_is_val_002_without_the_value(api, field):
    response = await api.post(
        "/v1/access/pending", json=HOLD | {field: " padded"}, headers=ENFORCING
    )

    assert response.status_code == 400
    assert " padded" not in response.text
