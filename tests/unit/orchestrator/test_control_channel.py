"""The channel gateway token reaches three routes and nothing else (#366).

채널 게이트웨이 토큰은 run 제출 · 배포 목록 · direct invoke 셋에만 닿는다. 그 밖의 경로 · 메서드는
자격이 없을 때와 바이트 단위로 같은 401 이다 — 게이트웨이가 침해돼도 라우트 표를 열거하지 못하게.
"""

from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi import APIRouter, FastAPI
from fastapi.routing import APIRoute
from structlog.testing import capture_logs

from aaestro.access.registry import AccessRegistry
from aaestro.access.store import InMemoryAccessStore
from aaestro.catalog import Catalog
from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.http_auth import admit_first, require_token
from aaestro.orchestrator.control import OPEN_ROUTES, create_app
from aaestro.orchestrator.runstore import InMemoryRunStore, RunRecord
from tests.fixtures.access import STEWARD, access_workspace

CONTROL = "control-token"
ENFORCER = "enforcer-token"
CHANNEL = "channel-token"

ALLOWED = {
    ("POST", "/v1/runs"),
    ("GET", "/v1/deployments"),
    ("POST", "/v1/agents/{name}/invoke"),
}

# 세 허용 라우트에 실제로 닿는 요청 — 본문은 핸들러까지 가도록 맞춘다
REACH = [
    pytest.param("POST", "/v1/runs", {"deployment_id": "dep-1"}, id="submit-run"),
    pytest.param("GET", "/v1/deployments", None, id="list-deployments"),
    pytest.param("GET", "/v1/deployments?deployment=x", None, id="list-with-query"),
    pytest.param("POST", "/v1/agents/a/invoke", {"input": {}}, id="direct-invoke"),
    pytest.param("POST", "/v1/agents/a/invoke?deployment=x", {"input": {}}, id="invoke-selector"),
]


def bearer(credential: str) -> dict[str, str]:
    return {"authorization": f"Bearer {credential}"}


def raw(response: httpx.Response) -> tuple[int, bytes, dict[str, str]]:
    return response.status_code, response.content, dict(response.headers)


class Runs:
    async def submit(self, deployment_id: str, _input: Any, **_: Any) -> RunRecord:
        if deployment_id == "missing":
            raise AaestroError(ErrorCategory.NOT_FOUND, ErrorCode.NF_001, "no such deployment")
        return RunRecord(run_id="run-1", graph="g", mode="mission", status="running")


class Direct:
    def prepare(self, name: str, *_: Any, **__: Any) -> SimpleNamespace:
        return SimpleNamespace(agent=name, run_id="direct-1", task_id="task-1")

    async def invoke(self, _task: Any) -> Any:
        # 감사 줄은 invoke 전에 남는다 — 여기서는 끝까지 가지 않아도 된다
        raise AaestroError(ErrorCategory.NOT_FOUND, ErrorCode.NF_001, "agent is not deployed")


@pytest.fixture
def registry(tmp_path: Path) -> AccessRegistry:
    catalog = Catalog.under(access_workspace(tmp_path))
    return AccessRegistry(
        store=InMemoryAccessStore(), catalog=catalog, stewards=frozenset({STEWARD})
    )


def build(registry: AccessRegistry | None, *, token: str | None = CONTROL, **kw: Any) -> FastAPI:
    return create_app(
        InMemoryRunStore(),
        catalog=None if registry is None else registry.catalog,
        token=token,
        access=registry,
        enforcer_token=None if registry is None else ENFORCER,
        deployments=SimpleNamespace(  # type: ignore[arg-type]
            deployments=list, sidecar_hosts=lambda d, a: {}
        ),
        runs=Runs(),  # type: ignore[arg-type]
        direct=Direct(),  # type: ignore[arg-type]
        **kw,
    )


def client(app: FastAPI) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://cp")


@pytest.fixture
async def api(registry):
    async with client(build(registry, channel_token=CHANNEL)) as c:
        yield c


def declared_routes(app: FastAPI) -> list[tuple[str, str]]:
    """앱의 모든 (메서드, 경로 틀) — include 된 라우터 안까지."""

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


def concrete(path: str) -> str:
    return re.sub(r"\{[^}]+\}", "x", path)


@pytest.mark.parametrize(("method", "path", "body"), REACH)
async def test_the_channel_token_reaches_its_three_routes(api, method, path, body):
    response = await api.request(method, path, json=body, headers=bearer(CHANNEL))

    assert response.status_code != 401, response.text


@pytest.mark.parametrize(("method", "path", "body"), REACH)
async def test_the_operator_token_still_reaches_the_three_routes(api, method, path, body):
    response = await api.request(method, path, json=body, headers=bearer(CONTROL))

    assert response.status_code != 401, response.text


async def test_every_other_route_answers_the_channel_token_like_no_credential(registry):
    """라우트 표 전수 — 허용 셋 밖은 자격이 없을 때와 raw 로 같다."""
    app = build(registry, channel_token=CHANNEL)
    routes = declared_routes(app)
    assert set(routes) >= ALLOWED

    others = [r for r in routes if r not in ALLOWED]
    assert others
    async with client(app) as c:
        for method, template in others:
            path = concrete(template)
            nothing = await c.request(method, path)
            response = await c.request(method, path, headers=bearer(CHANNEL))
            assert raw(response) == raw(nothing), (method, template)
            # 무인증 라우트 (health) 는 누구에게나 같은 답이다 — raw 동일만 본다
            if (method, template) not in OPEN_ROUTES:
                assert nothing.status_code == 401, (method, template)


PROBES = [
    pytest.param("HEAD", "/v1/deployments", id="head"),
    pytest.param("GET", "/v1/deployments/", id="trailing-slash"),
    pytest.param("GET", "/V1/deployments", id="upper-case"),
    # 경로 정규식의 `$` 는 끝 개행 앞에서도 맞는다 — 전체 일치가 아니면 이것이 샌다
    pytest.param("GET", "/v1/deployments%0A", id="trailing-newline"),
    pytest.param("POST", "/v1/agents/a/invoke%0A", id="invoke-trailing-newline"),
    pytest.param("POST", "/v1/agents/a/stream", id="stream"),
    pytest.param("POST", "/v1/agents/a%2Fb/invoke", id="encoded-slash"),
    pytest.param("POST", "/v1/agents/a/b/invoke", id="two-segments"),
    pytest.param("POST", "/v1/agents/a/invoke/", id="invoke-trailing-slash"),
    pytest.param("GET", "/v1/deployments/dep-1", id="one-deployment"),
    pytest.param("POST", "/v1/deployments", id="create-deployment"),
    pytest.param("POST", "/v1/runs/run-1/fork", id="fork"),
    pytest.param("GET", "/v1/runs", id="list-runs"),
    pytest.param("GET", "/v1/runs/run-1", id="one-run"),
    pytest.param("POST", "/v1/runs/run-1/steer", id="steer"),
    pytest.param("GET", "/v1/agents/a/invoke", id="invoke-wrong-method"),
    pytest.param("GET", "/v1/nope-xyz", id="no-route"),
    pytest.param("POST", "/v1/access/decisions", id="enforcer-route"),
]


@pytest.mark.parametrize(("method", "path"), PROBES)
async def test_adjacent_requests_answer_the_channel_token_like_no_credential(api, method, path):
    nothing = await api.request(method, path)
    response = await api.request(method, path, headers=bearer(CHANNEL))

    assert raw(response) == raw(nothing)
    assert nothing.status_code == 401


async def test_a_route_added_later_is_closed_to_the_channel_token_by_default(registry):
    """허용은 채널 라우터에서 나온다 — 나중에 생긴 운영자 라우트는 손대지 않아도 닫혀 있다."""
    app = build(registry, channel_token=CHANNEL)
    later = APIRouter(route_class=admit_first(require_token(CONTROL)))

    @later.get("/v1/later")
    async def later_route() -> dict[str, str]:
        return {"ok": "yes"}

    app.include_router(later)
    async with client(app) as c:
        nothing = await c.get("/v1/later")
        response = await c.get("/v1/later", headers=bearer(CHANNEL))
        operator = await c.get("/v1/later", headers=bearer(CONTROL))

    assert raw(response) == raw(nothing)
    assert nothing.status_code == 401
    assert operator.status_code == 200


@pytest.mark.parametrize(("method", "path", "body"), REACH)
async def test_without_a_channel_token_configured_no_other_token_reaches_the_routes(
    registry, method, path, body
):
    async with client(build(registry)) as c:
        nothing = await c.request(method, path, json=body)
        response = await c.request(method, path, json=body, headers=bearer(CHANNEL))

    assert raw(response) == raw(nothing)
    assert nothing.status_code == 401


@pytest.mark.parametrize(("method", "path", "body"), REACH)
async def test_enforcer_and_agent_credentials_still_miss_the_three_routes(
    api, registry, method, path, body
):
    agent = registry.issue_identity("worker", "dep-1")
    nothing = await api.request(method, path, json=body)

    for credential in (ENFORCER, agent):
        response = await api.request(method, path, json=body, headers=bearer(credential))
        assert raw(response) == raw(nothing), credential == ENFORCER
    assert nothing.status_code == 401


@pytest.mark.parametrize(
    ("path", "body", "event"),
    [
        pytest.param("/v1/runs", {"deployment_id": "dep-1"}, "run submission received", id="run"),
        pytest.param("/v1/agents/a/invoke", {"input": {}}, "direct task submitted", id="direct"),
    ],
)
async def test_the_audit_line_says_who_submitted(api, path, body, event):
    with capture_logs() as logs:
        await api.post(path, json=body, headers=bearer(CHANNEL))
        await api.post(path, json=body, headers=bearer(CONTROL))

    seen = [line["submitted_by"] for line in logs if line["event"] == event]
    assert seen == ["channel", "operator"]


async def test_a_failed_submission_still_says_who_submitted(api):
    """제출 전에 남기므로 거절된 제출 (없는 배포) 에도 누가 냈는지 남는다."""
    with capture_logs() as logs:
        for credential in (CHANNEL, CONTROL):
            response = await api.post(
                "/v1/runs", json={"deployment_id": "missing"}, headers=bearer(credential)
            )
            assert response.status_code == 404

    seen = [
        (line["submitted_by"], line["deployment_id"])
        for line in logs
        if line["event"] == "run submission received"
    ]
    assert seen == [("channel", "missing"), ("operator", "missing")]


async def test_the_control_plane_does_not_repeat_the_run_submitted_line(api):
    """`run submitted` 는 RunService 가 제출당 한 번 낸다 — 라우트가 다시 내면 2배로 센다."""
    with capture_logs() as logs:
        await api.post("/v1/runs", json={"deployment_id": "dep-1"}, headers=bearer(CHANNEL))

    assert [line for line in logs if line["event"] == "run submitted"] == []


async def test_a_channel_token_without_a_control_token_warns_once():
    """loopback 무인증이면 누구나 모든 라우트에 닿는다 — 범위가 의미 없다는 것을 알린다."""
    with capture_logs() as logs:
        build(None, token=None, channel_token=CHANNEL)

    warnings = [line for line in logs if line["log_level"] == "warning"]
    assert len(warnings) == 1
    assert "channel token" in warnings[0]["event"]
