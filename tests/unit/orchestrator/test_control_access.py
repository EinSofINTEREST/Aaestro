"""Access registry routes — three audiences, three credentials (#277).

토큰 하나로 묶으면 강제 지점이 운영자 권한을, 권한 에이전트가 판정 조회를 덤으로 갖는다. 각 라우트가
**자기 호출자의 자격만** 받는지 본다.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import threading
from pathlib import Path

import httpx
import pytest
import yaml

from aaestro.access.client import AccessClient
from aaestro.access.model import Mode, ResourceKind
from aaestro.access.registry import AccessRegistry
from aaestro.access.store import InMemoryAccessStore
from aaestro.catalog import Catalog
from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.orchestrator.control import create_app
from aaestro.orchestrator.runstore import InMemoryRunStore
from tests.fixtures.access import (
    KNOWLEDGE,
    LONER,
    PEER,
    STEWARD,
    WORKER,
    access_workspace,
    agent,
    write,
)
from tests.fixtures.waiting import until
from tests.unit.egress.test_connect import basic, connect, echo_upstream, proxy_for, running

CONTROL = "control-token"
ENFORCER = "enforcer-token"


@pytest.fixture
def registry(tmp_path: Path) -> AccessRegistry:
    catalog = Catalog.under(access_workspace(tmp_path))
    return AccessRegistry(
        store=InMemoryAccessStore(), catalog=catalog, stewards=frozenset({STEWARD})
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


REVOCATION = {"agent": WORKER, "kind": "egress", "target": "api.x", "reason": "incident"}
GRANT = {
    "agent": WORKER,
    "kind": "memory",
    "target": KNOWLEDGE,
    "mode": "ro",
    "ttl_s": 60,
    "reason": "needs facts",
    "requested_by": WORKER,
}


# --- 운영자 -------------------------------------------------------------------


async def test_the_operator_revokes_and_sees_the_record(api):
    created = await api.post("/v1/access/revocations", json=REVOCATION, headers=bearer(CONTROL))
    view = await api.get(f"/v1/access/agents/{WORKER}", headers=bearer(CONTROL))

    assert created.status_code == 201
    assert created.json()["effect"] == "deny" and created.json()["decided_by"] == "operator"
    assert [r["rule_id"] for r in view.json()["rules"]] == [created.json()["rule_id"]]


@pytest.mark.parametrize("token", [None, ENFORCER, "wrong"])
async def test_operator_routes_refuse_other_credentials(api, token):
    headers = bearer(token) if token else {}

    assert (
        await api.post("/v1/access/revocations", json=REVOCATION, headers=headers)
    ).status_code == 401
    assert (await api.get(f"/v1/access/agents/{WORKER}", headers=headers)).status_code == 401


async def test_lifting_ends_a_rule_without_deleting_it(api):
    created = (
        await api.post("/v1/access/revocations", json=REVOCATION, headers=bearer(CONTROL))
    ).json()

    lifted = await api.delete(f"/v1/access/rules/{created['rule_id']}", headers=bearer(CONTROL))
    view = (await api.get(f"/v1/access/agents/{WORKER}", headers=bearer(CONTROL))).json()

    assert lifted.json()["lifted_at"] is not None
    assert view["rules"][0]["lifted_at"] is not None


async def test_lifting_an_unknown_rule_is_404(api):
    assert (
        await api.delete("/v1/access/rules/rule-nope", headers=bearer(CONTROL))
    ).status_code == 404


@pytest.mark.parametrize(
    "change",
    [{"kind": "files"}, {"target": "api x"}, {"target": ""}, {"reason": ""}, {"extra": 1}],
)
async def test_a_malformed_revocation_is_400(api, change):
    response = await api.post(
        "/v1/access/revocations", json={**REVOCATION, **change}, headers=bearer(CONTROL)
    )

    assert response.status_code == 400
    assert response.json()["error"]["code"] == ErrorCode.VAL_002


@pytest.mark.parametrize("literal", ["1e400", "Infinity", "NaN"])
async def test_a_non_finite_revocation_expiry_is_400_and_stores_nothing(api, registry, literal):
    body = json.dumps(REVOCATION)[:-1] + f', "expires_in_s": {literal}}}'

    response = await api.post(
        "/v1/access/revocations",
        content=body,
        headers={**bearer(CONTROL), "content-type": "application/json"},
    )

    assert response.status_code == 400
    assert response.json()["error"]["code"] == ErrorCode.VAL_002
    assert registry.rules(WORKER) == []


@pytest.mark.parametrize("literal", ["1e400", "Infinity", "NaN"])
async def test_a_non_finite_grant_ttl_is_400_and_grants_nothing(api, registry, literal):
    steward = registry.issue_identity(STEWARD, "dep-1")
    body = json.dumps(GRANT).replace('"ttl_s": 60', f'"ttl_s": {literal}')

    response = await api.post(
        "/v1/access/grants",
        content=body,
        headers={**bearer(steward), "content-type": "application/json"},
    )

    assert response.status_code == 400
    assert response.json()["error"]["code"] == ErrorCode.VAL_002
    assert registry.rules(WORKER) == []


# --- 권한 에이전트 --------------------------------------------------------------


async def test_the_permission_agent_grants_with_its_own_identity(api, registry):
    steward = registry.issue_identity(STEWARD, "dep-1")

    response = await api.post("/v1/access/grants", json=GRANT, headers=bearer(steward))

    assert response.status_code == 201
    assert response.json()["decided_by"] == STEWARD


@pytest.mark.parametrize("who", ["control", "enforcer", WORKER, "none"])
async def test_grants_refuse_anyone_but_a_permission_agent(api, registry, who):
    """운영자 토큰도 부여하지 못한다 — 넓히기는 권한 에이전트만 (01 Access Control 3)."""
    credentials = {
        "control": CONTROL,
        "enforcer": ENFORCER,
        WORKER: registry.issue_identity(WORKER, "dep-1"),
        "none": None,
    }
    headers = bearer(credentials[who]) if credentials[who] else {}

    response = await api.post("/v1/access/grants", json=GRANT, headers=headers)

    if who in ("none", "enforcer"):
        # 에이전트 경로에 닿는 자격이 아니면 라우팅 전에 401 이다 — 라우트 표를 열거 못 하게 (#462)
        assert response.status_code == 401
    else:
        assert response.status_code == 403
        assert response.json()["error"]["code"] in {ErrorCode.ACC_001, ErrorCode.ACC_003}
    assert registry.rules(WORKER) == []


# --- 강제 지점 ------------------------------------------------------------------


async def test_an_enforcer_gets_a_decision_for_a_credential(api, registry):
    worker = registry.issue_identity(WORKER, "dep-1")
    steward = registry.issue_identity(STEWARD, "dep-1")
    await api.post("/v1/access/grants", json=GRANT, headers=bearer(steward))

    response = await api.post(
        "/v1/access/decisions",
        json={"credential": worker, "kind": "memory", "target": KNOWLEDGE, "mode": "ro"},
        headers=bearer(ENFORCER),
    )

    body = response.json()
    assert body | {"version": 0, "valid_until": 0} == {
        "agent": WORKER,
        "decision": "allow",
        "decided_by": STEWARD,
        "version": 0,
        "valid_until": 0,
    }
    assert body["valid_until"] is not None, (
        "부여의 만료가 판정에 실리지 않으면 캐시가 만료를 넘긴다"
    )


@pytest.mark.parametrize(
    ("path", "body", "token"),
    [
        ("/v1/access/revocations", REVOCATION | {"mode": "rw"}, CONTROL),
        ("/v1/access/grants", GRANT | {"kind": "egress", "target": "api.x"}, "steward"),
        ("/v1/access/grants", {k: v for k, v in GRANT.items() if k != "mode"}, "steward"),
        (
            "/v1/access/decisions",
            {"credential": "c", "kind": "egress", "target": "api.x", "mode": "ro"},
            ENFORCER,
        ),
        (
            "/v1/access/decisions",
            {"credential": "c", "kind": "memory", "target": KNOWLEDGE},
            ENFORCER,
        ),
    ],
)
async def test_a_mode_that_does_not_fit_the_kind_is_rejected(api, registry, path, body, token):
    """``egress, rw`` 를 받아 주면 요청자가 뜻하지 않은 "자원 전체" 기록이 남는다."""
    if token == "steward":
        token = registry.issue_identity(STEWARD, "dep-1")

    response = await api.post(path, json=body, headers=bearer(token))

    assert response.status_code == 400, response.text
    assert response.json()["error"]["code"] == "VAL_002"
    assert not registry.rules(WORKER)


async def test_an_enforcer_asks_about_a_run_with_its_own_token_only(api, registry):
    """run 조회는 강제 지점 라우트다 — 모르는 신원 · 기록 없는 run 은 빈 답, 형식 오류는 VAL_002."""
    worker = registry.issue_identity(WORKER, "dep-1")

    no_run = await api.post(
        "/v1/access/runs", json={"credential": worker, "run_id": "r-1"}, headers=bearer(ENFORCER)
    )
    unknown = await api.post(
        "/v1/access/runs", json={"credential": "made-up", "run_id": "r-1"}, headers=bearer(ENFORCER)
    )
    malformed = await api.post(
        "/v1/access/runs", json={"credential": worker, "run_id": " r-1"}, headers=bearer(ENFORCER)
    )
    as_operator = await api.post(
        "/v1/access/runs", json={"credential": worker, "run_id": "r-1"}, headers=bearer(CONTROL)
    )

    assert no_run.status_code == 200
    assert (no_run.json()["agent"], no_run.json()["node"], no_run.json()["spaces"]) == (
        WORKER,
        False,
        {},
    )
    assert unknown.status_code == 200 and unknown.json()["agent"] is None
    assert malformed.status_code == 400 and malformed.json()["error"]["code"] == "VAL_002"
    assert " r-1" not in malformed.text
    assert as_operator.status_code == 401


async def test_an_enforcer_learns_who_a_credential_belongs_to(api, registry):
    worker = registry.issue_identity(WORKER, "dep-1")

    known = await api.post(
        "/v1/access/identities", json={"credential": worker}, headers=bearer(ENFORCER)
    )
    unknown = await api.post(
        "/v1/access/identities", json={"credential": "made-up"}, headers=bearer(ENFORCER)
    )
    as_operator = await api.post(
        "/v1/access/identities", json={"credential": worker}, headers=bearer(CONTROL)
    )

    assert known.json()["agent"] == WORKER
    assert known.json()["deployment_id"] == "dep-1", "강제 지점이 사이드카 주소를 계산한다 (#476)"
    assert unknown.status_code == 200 and unknown.json()["agent"] is None
    assert unknown.json()["deployment_id"] is None
    assert "sidecars" not in known.json(), "배포 관리자가 없으면 키를 빼 강제 지점이 옛 경로로 간다"
    assert as_operator.status_code == 401, "운영자 토큰으로 강제 지점 라우트를 부를 수 없다"


async def test_the_control_plane_answers_sidecar_hosts_from_its_deployments(registry):
    """create_app 이 배포 관리자의 이름 표를 신원 답에 잇는다 (#889)."""
    from types import SimpleNamespace

    deployments = SimpleNamespace(sidecar_hosts=lambda d, a: {"browser": f"host-of-{d}-{a}"})
    app = create_app(
        InMemoryRunStore(),
        catalog=registry.catalog,
        token=CONTROL,
        deployments=deployments,  # type: ignore[arg-type]
        access=registry,
        enforcer_token=ENFORCER,
    )
    worker = registry.issue_identity(WORKER, "dep-1")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://cp"
    ) as client:
        known = await client.post(
            "/v1/access/identities", json={"credential": worker}, headers=bearer(ENFORCER)
        )

    assert known.json()["sidecars"] == {"browser": f"host-of-dep-1-{WORKER}"}


async def test_an_enforcer_learns_the_sidecar_hosts_of_the_identitys_deployment(registry):
    """#889 — 사이드카 이름은 해시라 레지스트리가 배포 저장소의 표 이름을 알린다."""
    from fastapi import APIRouter, FastAPI

    from aaestro.orchestrator.access_api import mount_access

    asked: list[tuple[str, str]] = []

    def hosts(deployment: str, agent_name: str) -> dict[str, str]:
        asked.append((deployment, agent_name))
        return {"browser": "aaestro-0123456789abcdef0123"}

    app = FastAPI()
    mount_access(app, APIRouter(), registry, enforcer_token=ENFORCER, sidecar_hosts=hosts)
    worker = registry.issue_identity(WORKER, "dep-1")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://cp"
    ) as client:
        known = await client.post(
            "/v1/access/identities", json={"credential": worker}, headers=bearer(ENFORCER)
        )
        unknown = await client.post(
            "/v1/access/identities", json={"credential": "made-up"}, headers=bearer(ENFORCER)
        )

    assert known.json()["sidecars"] == {"browser": "aaestro-0123456789abcdef0123"}
    assert unknown.json()["sidecars"] == {}
    assert asked == [("dep-1", WORKER)]


EGRESS_GRANT = GRANT | {"kind": "egress", "target": "api.search.example.com"}
EGRESS_GRANT.pop("mode")
ASK = {"agent": WORKER, "kind": "egress", "target": "api.search.example.com", "reason": "watch"}


async def egress_decision(api, credential: str) -> dict:
    response = await api.post(
        "/v1/access/decisions",
        json={"credential": credential, "kind": "egress", "target": "api.search.example.com"},
        headers=bearer(ENFORCER),
    )
    return response.json()


async def test_an_operator_ask_turns_an_allowed_target_into_ask_and_lifting_restores_it(
    api, registry
):
    """#1071 — 운영자 ask 는 decisions 를 "ask" 로 만들고, 해제하면 다음 판정부터 allow 다."""
    worker = registry.issue_identity(WORKER, "dep-1")
    steward = registry.issue_identity(STEWARD, "dep-1")
    await api.post("/v1/access/grants", json=EGRESS_GRANT, headers=bearer(steward))
    assert (await egress_decision(api, worker))["decision"] == "allow"

    created = await api.post("/v1/access/asks", json=ASK, headers=bearer(CONTROL))
    asked = await egress_decision(api, worker)
    await api.delete(f"/v1/access/rules/{created.json()['rule_id']}", headers=bearer(CONTROL))
    lifted = await egress_decision(api, worker)

    assert created.status_code == 201
    assert created.json()["effect"] == "ask" and created.json()["decided_by"] == "operator"
    assert (asked["decision"], asked["decided_by"]) == ("ask", "operator")
    assert lifted["decision"] == "allow"


async def test_an_operator_ask_holds_the_connect_until_denied_and_lifting_reopens_it(api, registry):
    """#1071 · #1073 — 운영자 라우트 · 레지스트리 · 판정 클라이언트 · CONNECT 프록시를 잇는다.

    ask 인 목적지는 응답 없이 보류되고, 운영자 반려가 403 ``ACC_001`` 로 끝낸다.
    해제하면 보류 없이 열린다.
    """
    # 기본 마감 (300초) 은 부여 ttl (60초) 보다 길다 — 매달리면 부여가 먼저 만료되므로 짧게 묶는다
    registry.ask_timeout_s = 10.0
    worker = registry.issue_identity(WORKER, "dep-1")
    steward = registry.issue_identity(STEWARD, "dep-1")
    await api.post("/v1/access/grants", json=EGRESS_GRANT, headers=bearer(steward))
    access = AccessClient(
        base_url="http://cp",
        enforcer_token=ENFORCER,
        component="egress",
        http=httpx.AsyncClient(transport=api._transport, base_url="http://cp"),  # noqa: SLF001
        feed_wait_s=0.2,
    )
    watching = asyncio.create_task(access.watch())

    async def call(port: int) -> tuple[int, str]:
        status, head, _, writer = await connect(
            port, "api.search.example.com:443", basic(WORKER, worker)
        )
        writer.close()
        return status, head

    try:
        async with echo_upstream() as upstream:
            proxy, opened = proxy_for(access, upstream)
            async with running(proxy) as port:
                allowed, _ = await call(port)
                # 운영자는 :443 을 붙여 적어도 CONNECT 판정 대상 (:443 없음) 에 걸려야 한다
                created = await api.post(
                    "/v1/access/asks",
                    json=ASK | {"target": "api.search.example.com:443"},
                    headers=bearer(CONTROL),
                )
                await until(lambda: access._version == registry.version())  # noqa: SLF001
                opened_before = len(opened)
                asking = asyncio.create_task(call(port))
                await until(lambda: bool(registry.pendings()))
                pending = (await api.get("/v1/access/pending", headers=bearer(CONTROL))).json()
                held_without_answer = not asking.done()
                decided = await api.post(
                    f"/v1/access/pending/{pending['pending'][0]['pending_id']}/decisions",
                    json={"verdict": "deny", "reason": "not now"},
                    headers=bearer(CONTROL),
                )
                asked, head = await asyncio.wait_for(asking, timeout=5)
                refused_opened = len(opened) - opened_before
                await api.delete(
                    f"/v1/access/rules/{created.json()['rule_id']}", headers=bearer(CONTROL)
                )
                await until(lambda: access._version == registry.version())  # noqa: SLF001
                lifted, _ = await asyncio.wait_for(call(port), timeout=5)
    finally:
        watching.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await watching
        await access.aclose()

    assert created.status_code == 201
    assert allowed == 200
    assert [(p["agent"], p["kind"], p["target"]) for p in pending["pending"]] == [
        (WORKER, "egress", "api.search.example.com")
    ]
    assert held_without_answer, "ask 인 목적지가 보류되지 않고 바로 답했다"
    assert decided.status_code == 200 and decided.json()["status"] == "denied"
    assert asked == 403
    error = json.loads(head.split("\r\n\r\n", 1)[1])["error"]
    assert error["code"] == "ACC_001"
    assert "denied by an operator" in error["message"] and "not now" in error["message"]
    assert refused_opened == 0, "ask 인 목적지의 upstream 에 닿았다"
    assert lifted == 200
    assert len(opened) == 2
    assert registry.pendings() == []


async def test_an_ask_on_an_unallowed_target_still_answers_deny(api, registry):
    worker = registry.issue_identity(WORKER, "dep-1")

    await api.post("/v1/access/asks", json=ASK, headers=bearer(CONTROL))

    assert (await egress_decision(api, worker))["decision"] == "deny"


@pytest.mark.parametrize(
    ("kind", "target"),
    [("memory", KNOWLEDGE), ("a2a", LONER), ("model", "anthropic"), ("decision", "jev")],
)
async def test_asking_a_kind_that_cannot_be_held_is_400(api, registry, kind, target):
    response = await api.post(
        "/v1/access/asks", json=ASK | {"kind": kind, "target": target}, headers=bearer(CONTROL)
    )

    assert response.status_code == 400
    assert response.json()["error"]["code"] == ErrorCode.VAL_002
    assert registry.rules(WORKER) == []


@pytest.mark.parametrize("token", [None, ENFORCER, "wrong"])
async def test_the_ask_route_refuses_other_credentials(api, registry, token):
    headers = bearer(token) if token else {}

    assert (await api.post("/v1/access/asks", json=ASK, headers=headers)).status_code == 401
    assert registry.rules(WORKER) == []


async def test_an_unknown_credential_is_a_cacheable_deny(api):
    response = await api.post(
        "/v1/access/decisions",
        json={"credential": "made-up", "kind": "egress", "target": "api.x"},
        headers=bearer(ENFORCER),
    )

    assert response.status_code == 200
    assert response.json()["agent"] is None and response.json()["decision"] == "deny"


@pytest.mark.parametrize("token", [None, CONTROL, "wrong"])
async def test_enforcer_routes_refuse_other_credentials(api, registry, token):
    """운영자 토큰으로도 판정을 조회하지 못한다 — 강제 지점의 토큰은 따로다."""
    headers = bearer(token) if token else {}
    body = {"credential": "x", "kind": "egress", "target": "api.x"}

    assert (await api.post("/v1/access/decisions", json=body, headers=headers)).status_code == 401
    assert (await api.get("/v1/access/changes?wait_s=0", headers=headers)).status_code == 401


async def test_the_change_feed_moves_after_a_revocation(api):
    before = (await api.get("/v1/access/changes?wait_s=0", headers=bearer(ENFORCER))).json()[
        "version"
    ]

    await api.post("/v1/access/revocations", json=REVOCATION, headers=bearer(CONTROL))
    after = await api.get(f"/v1/access/changes?after={before}&wait_s=5", headers=bearer(ENFORCER))

    assert after.json()["version"] > before


async def test_the_change_feed_caps_the_wait(api):
    response = await api.get("/v1/access/changes?wait_s=3600", headers=bearer(ENFORCER))

    assert response.status_code in (400, 422)


async def test_without_a_registry_the_routes_do_not_exist():
    app = create_app(InMemoryRunStore(), token=CONTROL)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://cp"
    ) as client:
        # 운영자 토큰을 가진 쪽에게 코드 없는 404 — 토큰 없이는 라우팅 전에 401 이다 (#462)
        response = await client.post("/v1/access/grants", json=GRANT, headers=bearer(CONTROL))
        assert response.status_code == 404


# --- A2A 호출 표 (#281) ---------------------------------------------------------


async def test_an_agent_gets_a_ticket_and_the_callee_verifies_it_with_its_own_identity(
    api, registry
):
    caller = registry.issue_identity(WORKER, "dep-1")
    callee = registry.issue_identity(PEER, "dep-1")

    issued = await api.post("/v1/access/a2a/tickets", json={"callee": PEER}, headers=bearer(caller))
    verified = await api.post(
        "/v1/access/a2a/verify", json={"ticket": issued.json()["ticket"]}, headers=bearer(callee)
    )

    assert issued.status_code == 201, issued.text
    body = verified.json()
    assert body["agent"] == WORKER
    assert body["decision"] == "deny", "이 작업공간에는 연결 선언이 없다 — 표는 허가가 아니다"


async def test_the_callee_asks_whether_the_ticket_holder_is_in_a_run(api, registry):
    """레지스트리에 run 기록이 없으면 노드도 없다 — 거절이 아니라 ``node: false`` (#765)."""
    caller = registry.issue_identity(WORKER, "dep-1")
    callee = registry.issue_identity(PEER, "dep-1")
    issued = await api.post("/v1/access/a2a/tickets", json={"callee": PEER}, headers=bearer(caller))
    ticket = issued.json()["ticket"]

    answered = await api.post(
        "/v1/access/a2a/runs", json={"ticket": ticket, "run_id": "run-1"}, headers=bearer(callee)
    )
    forged = await api.post(
        "/v1/access/a2a/runs", json={"ticket": "forged", "run_id": "run-1"}, headers=bearer(callee)
    )
    malformed = await api.post(
        "/v1/access/a2a/runs", json={"ticket": ticket, "run_id": " bad"}, headers=bearer(callee)
    )

    assert answered.status_code == 200, answered.text
    assert answered.json()["agent"] == WORKER
    assert answered.json()["node"] is False
    assert answered.json()["valid_until"] == issued.json()["expires_at"]
    assert forged.json() == {
        "agent": None,
        "node": False,
        "version": forged.json()["version"],
        "valid_until": None,
    }
    assert malformed.status_code == 400
    assert malformed.json()["error"]["code"] == "VAL_002"


async def test_the_registry_accepts_exactly_the_ticket_length_the_callee_guard_lets_through(
    api, registry
):
    """피호출자 guard 의 상한 (MAX_TICKET_CHARS) 과 레지스트리의 상한이 같다 (#728)."""
    from aaestro.protocols.a2a.tickets import MAX_TICKET_CHARS

    callee = registry.issue_identity(PEER, "dep-1")

    async def verify(size: int) -> int:
        response = await api.post(
            "/v1/access/a2a/verify", json={"ticket": "x" * size}, headers=bearer(callee)
        )
        return response.status_code

    assert await verify(MAX_TICKET_CHARS) != 400
    assert await verify(MAX_TICKET_CHARS + 1) == 400


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("/v1/access/a2a/tickets", {"callee": PEER}),
        ("/v1/access/a2a/verify", {"ticket": "anything"}),
        ("/v1/access/a2a/runs", {"ticket": "anything", "run_id": "run-1"}),
    ],
)
@pytest.mark.parametrize("token", [CONTROL, ENFORCER, "made-up"])
async def test_ticket_routes_take_only_an_agent_identity(api, path, body, token):
    """운영자 토큰도 강제 지점 토큰도 에이전트 신원이 아니다."""
    response = await api.post(path, json=body, headers=bearer(token))

    if token in ("made-up", ENFORCER):
        # 에이전트 경로에 닿는 청중의 자격이 아니면 라우팅 전에 401 이다 (#462)
        assert response.status_code == 401
        return
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "ACC_001"


async def test_the_change_feed_takes_an_enforcer_token_or_a_live_agent_identity(api, registry):
    agent = registry.issue_identity(WORKER, "dep-1")
    url = "/v1/access/changes?wait_s=0"

    assert (await api.get(url, headers=bearer(ENFORCER))).status_code == 200
    assert (await api.get(url, headers=bearer(agent))).status_code == 200
    assert (await api.get(url, headers=bearer(CONTROL))).status_code == 401
    registry.revoke_deployment("dep-1")
    assert (await api.get(url, headers=bearer(agent))).status_code == 401


async def test_the_operator_view_shows_declarations_ceilings_and_recent_denials(
    registry, api, tmp_path
):
    """권한 화면이 한 번에 보는 것 — 기본 권한, 확장 상한, 최근 거부 (#283)."""
    from aaestro.access.baselines import DecisionBaseline, EgressBaseline, ModelBaseline
    from aaestro.access.model import ResourceKind

    worker = agent(WORKER, "research")
    worker["spec"]["decision"] = {
        "provider": "jev",
        "model": "jev-1.13",
        "sets": [{"ref": "decisionsets/triage@0.1.0", "as": "triage"}],
    }
    write(tmp_path / "agents" / WORKER / "manifest.yaml", worker)
    registry.baselines = {
        ResourceKind.EGRESS: EgressBaseline(registry.catalog),
        ResourceKind.MODEL: ModelBaseline(registry.catalog),
        ResourceKind.DECISION: DecisionBaseline(registry.catalog),
    }
    registry.decide(WORKER, ResourceKind.EGRESS, "evil.example.com")
    registry.decide(WORKER, ResourceKind.MODEL, "anthropic")

    view = (await api.get(f"/v1/access/agents/{WORKER}", headers=bearer(CONTROL))).json()

    assert {"kind": "model", "target": "anthropic", "mode": None} in view["declared"]
    assert {"kind": "decision", "target": "jev", "mode": None} in view["declared"]
    assert {c["group"] for c in view["ceilings"]} == {"global", "research"}
    research = next(c for c in view["ceilings"] if c["group"] == "research")
    assert research["max_ttl_s"] == 600 and research["egress"] == ["api.search.example.com"]
    [denial] = view["denials"]
    assert (denial["kind"], denial["target"], denial["decided_by"]) == (
        "egress",
        "evil.example.com",
        "default",
    )


async def test_the_operator_view_names_the_actual_host_of_a_ceiling_entry(api, tmp_path):
    """상한은 적힌 그대로 두고, 아무것도 덮지 않는 항목만 대신 적을 이름을 더한다 (#1303)."""
    path = tmp_path / "groups" / "research.yaml"
    group = yaml.safe_load(path.read_text(encoding="utf-8"))
    egress = [
        "api.example",
        "api.example:8443",
        "2001:db8::1",
        "한글.example",
        "a..b",
        "other.example:443",
        "API.example",
        "2001:DB8::2",
        "https://api.example",
    ]
    group["spec"]["access"]["ceiling"]["egress"] = egress
    write(path, group)

    view = (await api.get(f"/v1/access/agents/{WORKER}", headers=bearer(CONTROL))).json()

    ceilings = {c["group"]: c for c in view["ceilings"]}
    assert ceilings["research"]["egress"] == egress
    assert ceilings["research"]["egress_connects_to"] == {
        "한글.example": "xn--bj0bj06e.example",
        "a..b": None,
        "other.example:443": "other.example",
        "API.example": "api.example",
        "2001:DB8::2": "2001:db8::2",
        "https://api.example": None,
    }
    assert "egress_connects_to" not in ceilings["global"]


# --- 요청 주체 (#1107) ----------------------------------------------------------


async def test_enforcer_and_agent_requests_leave_no_principal(registry):
    """라우팅 전 검사는 enforcer · 에이전트 신원도 들이므로 주체 (운영자) 를 남기지 않는다."""
    app = create_app(
        InMemoryRunStore(),
        catalog=registry.catalog,
        token=CONTROL,
        access=registry,
        enforcer_token=ENFORCER,
    )
    states: list[dict] = []

    async def capture(scope, receive, send):
        # scope 의 state 가 라우트 처리까지 남으므로 요청이 끝난 뒤 본다
        state: dict = {}
        states.append(state)
        await app({**scope, "state": state}, receive, send)

    worker = registry.issue_identity(WORKER, "dep-1")
    steward = registry.issue_identity(STEWARD, "dep-1")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=capture), base_url="http://cp"
    ) as api:
        enforcer = await api.post(
            "/v1/access/identities", json={"credential": worker}, headers=bearer(ENFORCER)
        )
        agent_call = await api.post("/v1/access/grants", json=GRANT, headers=bearer(steward))

    assert enforcer.status_code == 200
    assert agent_call.status_code == 201
    assert ["principal" in s for s in states] == [False, False]


# --- 사용자 에이전트 대상 부여는 운영자 승인 대기 (#1183) ------------------------


@pytest.fixture
async def user_api(registry):
    registry.user_owned = lambda name: name == WORKER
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


async def test_a_grant_to_a_user_agent_is_202_pending_until_the_operator_approves(
    user_api, registry
):
    steward = registry.issue_identity(STEWARD, "dep-1")

    held = await user_api.post("/v1/access/grants", json=GRANT, headers=bearer(steward))
    approved = await user_api.post(
        f"/v1/access/rules/{held.json()['rule_id']}/approve", headers=bearer(CONTROL)
    )

    assert held.status_code == 202 and held.json()["effect"] == "pending"
    assert approved.status_code == 201, approved.json()
    assert approved.json()["effect"] == "allow" and approved.json()["decided_by"] == "operator"
    assert registry.decide(WORKER, ResourceKind.MEMORY, KNOWLEDGE, Mode.RO).allowed


async def test_approving_twice_or_an_unknown_rule_is_refused(user_api, registry):
    steward = registry.issue_identity(STEWARD, "dep-1")
    held = await user_api.post("/v1/access/grants", json=GRANT, headers=bearer(steward))
    path = f"/v1/access/rules/{held.json()['rule_id']}/approve"
    await user_api.post(path, headers=bearer(CONTROL))

    again = await user_api.post(path, headers=bearer(CONTROL))
    unknown = await user_api.post("/v1/access/rules/rule-nope/approve", headers=bearer(CONTROL))

    assert again.status_code == 409 and again.json()["error"]["code"] == ErrorCode.ACC_004
    assert unknown.status_code == 404 and unknown.json()["error"]["code"] == ErrorCode.NF_001


async def test_only_the_operator_reaches_the_approve_route(user_api, registry):
    steward = registry.issue_identity(STEWARD, "dep-1")
    held = await user_api.post("/v1/access/grants", json=GRANT, headers=bearer(steward))
    path = f"/v1/access/rules/{held.json()['rule_id']}/approve"

    responses = [
        await user_api.post(path, headers=bearer(token)) for token in (steward, ENFORCER)
    ] + [await user_api.post(path)]

    assert all(r.status_code in (401, 403) for r in responses), [r.status_code for r in responses]
    assert not registry.decide(WORKER, ResourceKind.MEMORY, KNOWLEDGE, Mode.RO).allowed


async def test_rejecting_an_approved_grant_is_409_and_the_allow_stays(user_api, registry):
    steward = registry.issue_identity(STEWARD, "dep-1")
    held = await user_api.post("/v1/access/grants", json=GRANT, headers=bearer(steward))
    rule_id = held.json()["rule_id"]
    await user_api.post(f"/v1/access/rules/{rule_id}/approve", headers=bearer(CONTROL))

    rejected = await user_api.delete(f"/v1/access/rules/{rule_id}", headers=bearer(CONTROL))

    assert rejected.status_code == 409 and rejected.json()["error"]["code"] == ErrorCode.ACC_004
    assert registry.decide(WORKER, ResourceKind.MEMORY, KNOWLEDGE, Mode.RO).allowed


# --- 승인 대기 부여 목록과 삭제된 에이전트 (#1207) ------------------------------


async def test_pending_grants_lists_live_ones_with_their_approve_deadline(user_api, registry):
    steward = registry.issue_identity(STEWARD, "dep-1")
    held = await user_api.post("/v1/access/grants", json=GRANT, headers=bearer(steward))
    listed = await user_api.get("/v1/access/pending-grants", headers=bearer(CONTROL))

    (item,) = listed.json()["pending_grants"]
    rule = registry.store.rule(held.json()["rule_id"])
    assert item["rule_id"] == rule.rule_id and item["effect"] == "pending"
    assert item["approve_until"] == min(rule.expires_at, rule.created_at + registry.ask_timeout_s)

    await user_api.delete(f"/v1/access/rules/{rule.rule_id}", headers=bearer(CONTROL))
    again = await user_api.get("/v1/access/pending-grants", headers=bearer(CONTROL))
    assert again.json() == {"pending_grants": []}


async def test_pending_grants_read_the_store_off_the_event_loop(user_api, registry, monkeypatch):
    """UI 가 2초마다 부르는 목록 — 잠금 · SQLite 읽기가 이벤트 루프를 세우지 않는다."""
    loop_thread = threading.get_ident()
    seen: list[int] = []
    read = registry.pending_grants

    def observed() -> list:
        seen.append(threading.get_ident())
        return read()

    monkeypatch.setattr(registry, "pending_grants", observed)

    response = await user_api.get("/v1/access/pending-grants", headers=bearer(CONTROL))

    assert response.status_code == 200
    assert seen and loop_thread not in seen


@pytest.mark.parametrize("who", ["steward", "enforcer", "wrong", "none"])
async def test_only_the_operator_reaches_the_pending_grants_route(user_api, registry, who):
    credentials = {
        "steward": registry.issue_identity(STEWARD, "dep-1"),
        "enforcer": ENFORCER,
        "wrong": "wrong",
        "none": None,
    }
    headers = bearer(credentials[who]) if credentials[who] else {}

    response = await user_api.get("/v1/access/pending-grants", headers=headers)

    assert response.status_code in (401, 403)


async def test_approving_a_grant_of_a_deleted_agent_says_the_agent_is_missing(
    user_api, registry, monkeypatch
):
    steward = registry.issue_identity(STEWARD, "dep-1")
    held = await user_api.post("/v1/access/grants", json=GRANT, headers=bearer(steward))
    rule_id = held.json()["rule_id"]

    def gone_agent(self, name):
        raise AaestroError(category=ErrorCategory.NOT_FOUND, code=ErrorCode.NF_001, message="gone")

    monkeypatch.setattr(type(registry.catalog), "agent", gone_agent)

    gone = await user_api.post(f"/v1/access/rules/{rule_id}/approve", headers=bearer(CONTROL))
    unknown = await user_api.post("/v1/access/rules/rule-nope/approve", headers=bearer(CONTROL))

    assert gone.status_code == 404
    assert gone.json()["error"]["details"] == {
        "missing": "agent",
        "rule_id": rule_id,
        "agent": WORKER,
    }
    assert unknown.json()["error"]["details"] == {"missing": "rule", "rule_id": "rule-nope"}


async def test_agent_rules_carry_approve_until_on_pending_records_only(user_api, registry):
    steward = registry.issue_identity(STEWARD, "dep-1")
    held = await user_api.post("/v1/access/grants", json=GRANT, headers=bearer(steward))
    await user_api.post("/v1/access/revocations", json=REVOCATION, headers=bearer(CONTROL))

    shown = await user_api.get(f"/v1/access/agents/{WORKER}", headers=bearer(CONTROL))

    by_effect = {r["effect"]: r for r in shown.json()["rules"]}
    rule = registry.store.rule(held.json()["rule_id"])
    assert by_effect["pending"]["approve_until"] == registry.approve_until(rule)
    assert "approve_until" not in by_effect["deny"]
