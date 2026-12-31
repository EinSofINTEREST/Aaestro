"""The channel token reaches session creation, its own sessions and its own runs (#1080 · #1166).

채널 게이트웨이 토큰은 세션 만들기와, **채널이 만든 세션에 한해** 세션 조회 · 메시지,
**채널이 제출한 run 에 한해** run 조회 · 게이트 조회 · 결정 · steer · 평가에만 닿는다. 그 밖의
경로 · 메서드 (run 직접 제출 · direct invoke · 배포 목록 포함, #1166) 와 남의 세션 · run 은
자격이 없을 때와 바이트 단위로 같은 401 이다 — 게이트웨이가 침해돼도 라우트 표도,
운영자 세션 · run 의 존재도 알 수 없게.
"""

from __future__ import annotations

import re
import threading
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
from aaestro.channels.control_client import ControlClient
from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.http_auth import admit_first, require_token
from aaestro.orchestrator.control import OPEN_ROUTES, create_app
from aaestro.orchestrator.feedback import InMemoryFeedbackStore
from aaestro.orchestrator.runstore import Gate, GateDecision, InMemoryRunStore, RunRecord
from aaestro.orchestrator.session_runs import SessionService
from aaestro.orchestrator.sessions import InMemorySessionStore, SessionCreator
from tests.fixtures.access import STEWARD, WORKER, access_workspace
from tests.fixtures.keys import ECHO
from tests.unit.orchestrator.test_session_runs import FakeDirect, settle

CONTROL = "control-token"
ENFORCER = "enforcer-token"
CHANNEL = "channel-token"

ALLOWED = {("POST", "/v1/sessions"), ("GET", "/v1/auth")}

AGENT_TARGET = {"target": {"agent": ECHO, "input_key": "q", "reply_key": "answer"}}

# 허용 라우트에 실제로 닿는 요청 — 본문은 핸들러까지 가도록 맞춘다
REACH = [
    pytest.param("POST", "/v1/sessions", AGENT_TARGET, id="create-session"),
]

OPERATOR_ONLY = [
    pytest.param("POST", "/v1/runs", {"deployment_id": "dep-1"}, id="submit-run"),
    pytest.param("GET", "/v1/deployments", None, id="list-deployments"),
    pytest.param("POST", "/v1/agents/a/invoke", {"input": {}}, id="direct-invoke"),
    pytest.param("GET", "/v1/sessions", None, id="list-sessions"),
]
"""채널 게이트웨이가 세션으로 옮겨 가며 채널 토큰에서 닫힌 라우트 (#1166) — 운영자는 그대로."""


def bearer(credential: str) -> dict[str, str]:
    return {"authorization": f"Bearer {credential}"}


def raw(response: httpx.Response) -> tuple[int, bytes, dict[str, str]]:
    return response.status_code, response.content, dict(response.headers)


RUN_SCOPED = {
    ("GET", "/v1/runs/{run_id}"),
    ("GET", "/v1/runs/{run_id}/gate"),
    ("POST", "/v1/runs/{run_id}/decisions"),
    ("POST", "/v1/runs/{run_id}/steer"),
    ("POST", "/v1/runs/{run_id}/feedback"),
}
"""채널이 제출한 run 에만 열리는 라우트 (#1080)."""

CHANNEL_RUN = "chan-run"
OPERATOR_RUN = "op-run"
GATE = Gate(gate_id="gate-1", node_id="n", kind="before", iteration=0, requested_at=1.0)

# 다섯 라우트에 실제로 닿는 요청 — 본문은 핸들러까지 가도록 맞춘다
SCOPED_REACH = [
    pytest.param("GET", "/v1/runs/{run}", None, id="get-run"),
    pytest.param("GET", "/v1/runs/{run}/gate", None, id="get-gate"),
    pytest.param(
        "POST",
        "/v1/runs/{run}/decisions",
        {"gate_id": "gate-1", "verdict": "approve", "by": "alice"},
        id="decide",
    ),
    pytest.param("POST", "/v1/runs/{run}/steer", {"text": "go"}, id="steer"),
    pytest.param(
        "POST", "/v1/runs/{run}/feedback", {"rating": "up", "by": "channel:ops:u1"}, id="rate"
    ),
]


class Runs:
    def __init__(self, store: InMemoryRunStore) -> None:
        self.store = store
        self.feedback = InMemoryFeedbackStore()
        for run_id in (CHANNEL_RUN, OPERATOR_RUN):
            self.feedback.create(run_id, "g", 100.0, 1.0, ("human_rating",))
        self.submitter = SimpleNamespace(
            manager=SimpleNamespace(lease=SimpleNamespace(clock=lambda: 5.0))
        )
        self.durable = True
        self.submitted: list[str] = []
        self.decided: list[dict[str, Any]] = []

    async def submit(self, deployment_id: str, _input: Any, **kw: Any) -> RunRecord:
        self.submitted.append(kw.get("submitted_by", "operator"))
        if deployment_id == "missing":
            raise AaestroError(ErrorCategory.NOT_FOUND, ErrorCode.NF_001, "no such deployment")
        return RunRecord(run_id="run-1", graph="g", mode="mission", status="running")

    def result_of(self, _run_id: str) -> None:
        return None

    async def ended_result(self, _record: RunRecord) -> None:
        return None

    async def gate_values(self, _run_id: str) -> dict[str, Any]:
        return {}

    async def decide(self, run_id: str, gate_id: str, verdict: str, **kw: Any) -> Any:
        self.decided.append({"run_id": run_id, **kw})
        return GateDecision(verdict=verdict, decided_by="alice", decided_at=2.0)

    async def steer(self, _run_id: str, _text: str, **_: Any) -> Any:
        return SimpleNamespace(supported=True, node_id="n", task_id="t-1", agent="a")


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


def seeded() -> InMemoryRunStore:
    store = InMemoryRunStore()
    for run_id, submitter in ((CHANNEL_RUN, "channel"), (OPERATOR_RUN, "operator")):
        store.create(
            RunRecord(
                run_id=run_id,
                graph="g",
                mode="mission",
                status="running",
                owner="o",
                submitted_by=submitter,
            )
        )
        assert store.park(run_id, "o", GATE) == "waiting_human"
    return store


def build(
    registry: AccessRegistry | None,
    *,
    token: str | None = CONTROL,
    store: InMemoryRunStore | None = None,
    **kw: Any,
) -> FastAPI:
    store = store if store is not None else InMemoryRunStore()
    kw.setdefault(
        "sessions",
        SessionService(store=InMemorySessionStore(), direct=FakeDirect()),  # type: ignore[arg-type]
    )
    return create_app(
        store,
        catalog=None if registry is None else registry.catalog,
        token=token,
        access=registry,
        enforcer_token=None if registry is None else ENFORCER,
        deployments=SimpleNamespace(  # type: ignore[arg-type]
            deployments=list, sidecar_hosts=lambda d, a: {}
        ),
        runs=Runs(store),  # type: ignore[arg-type]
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
async def test_the_channel_token_reaches_session_creation(api, method, path, body):
    response = await api.request(method, path, json=body, headers=bearer(CHANNEL))

    assert response.status_code != 401, response.text


@pytest.mark.parametrize(("method", "path", "body"), REACH)
async def test_the_operator_token_still_reaches_session_creation(api, method, path, body):
    response = await api.request(method, path, json=body, headers=bearer(CONTROL))

    assert response.status_code != 401, response.text


@pytest.mark.parametrize(("method", "path", "body"), OPERATOR_ONLY)
async def test_operator_only_routes_answer_the_channel_token_like_no_credential(
    api, method, path, body
):
    nothing = await api.request(method, path, json=body)
    response = await api.request(method, path, json=body, headers=bearer(CHANNEL))
    operator = await api.request(method, path, json=body, headers=bearer(CONTROL))

    assert raw(response) == raw(nothing)
    assert nothing.status_code == 401
    assert operator.status_code != 401, operator.text


async def test_every_other_route_answers_the_channel_token_like_no_credential(registry):
    """라우트 표 전수 — 허용 밖은 자격이 없을 때와 raw 로 같다 (세션 · run 범위 라우트는 ``x`` 가
    모르는 id 라 역시 같다)."""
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
    pytest.param("POST", "/v1/sessions/", id="sessions-trailing-slash"),
    pytest.param("POST", "/v1/sessions/s-1/close", id="close-session"),
    pytest.param("GET", "/v1/sessions?status=open", id="list-sessions"),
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
async def test_enforcer_and_agent_credentials_still_miss_session_creation(
    api, registry, method, path, body
):
    agent = registry.issue_identity(WORKER, "dep-1")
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
        await api.post(path, json=body, headers=bearer(CONTROL))

    seen = [line["submitted_by"] for line in logs if line["event"] == event]
    assert seen == ["operator"]


async def test_a_failed_submission_still_says_who_submitted(api):
    """제출 전에 남기므로 거절된 제출 (없는 배포) 에도 누가 냈는지 남는다."""
    with capture_logs() as logs:
        response = await api.post(
            "/v1/runs", json={"deployment_id": "missing"}, headers=bearer(CONTROL)
        )
        assert response.status_code == 404

    seen = [
        (line["submitted_by"], line["deployment_id"])
        for line in logs
        if line["event"] == "run submission received"
    ]
    assert seen == [("operator", "missing")]


async def test_the_control_plane_does_not_repeat_the_run_submitted_line(api):
    """`run submitted` 는 RunService 가 제출당 한 번 낸다 — 라우트가 다시 내면 2배로 센다."""
    with capture_logs() as logs:
        await api.post("/v1/runs", json={"deployment_id": "dep-1"}, headers=bearer(CONTROL))

    assert [line for line in logs if line["event"] == "run submitted"] == []


async def test_a_channel_token_without_a_control_token_warns_once():
    """loopback 무인증이면 누구나 모든 라우트에 닿는다 — 범위가 의미 없다는 것을 알린다."""
    with capture_logs() as logs:
        build(None, token=None, channel_token=CHANNEL)

    warnings = [line for line in logs if line["log_level"] == "warning"]
    assert len(warnings) == 1
    assert "channel token" in warnings[0]["event"]


# --- 채널이 제출한 run 에 한한 다섯 라우트 (#1080 · #1092) -------------------------------------


@pytest.fixture
async def scoped(registry):
    app = build(registry, channel_token=CHANNEL, store=seeded())
    async with client(app) as c:
        yield c, app


@pytest.mark.parametrize(("method", "path", "body"), SCOPED_REACH)
async def test_the_channel_token_reaches_the_runs_the_channel_submitted(scoped, method, path, body):
    api, _ = scoped
    response = await api.request(
        method, path.format(run=CHANNEL_RUN), json=body, headers=bearer(CHANNEL)
    )

    assert response.status_code in (200, 201, 202), response.text


@pytest.mark.parametrize(("method", "path", "body"), SCOPED_REACH)
async def test_the_operator_token_reaches_every_run_on_the_scoped_routes(
    scoped, method, path, body
):
    api, _ = scoped
    for run_id in (CHANNEL_RUN, OPERATOR_RUN):
        response = await api.request(
            method, path.format(run=run_id), json=body, headers=bearer(CONTROL)
        )
        assert response.status_code in (200, 201, 202), (run_id, response.text)


OTHER_RUNS = [
    pytest.param(OPERATOR_RUN, id="operator-run"),
    pytest.param("no-such-run", id="unknown-run"),
    pytest.param("direct-0123456789abcdef", id="direct-id"),
    pytest.param("bad%20id", id="malformed-id"),
    pytest.param("x" * 300, id="too-long-id"),
]


@pytest.mark.parametrize("run_id", OTHER_RUNS)
@pytest.mark.parametrize(("method", "path", "body"), SCOPED_REACH)
async def test_a_run_the_channel_did_not_submit_answers_like_a_closed_route(
    scoped, run_id, method, path, body
):
    """남의 run · 모르는 run · direct id 가 응답으로 갈리지 않는다 — 닫힌 라우트의 401 과 같다."""
    api, _ = scoped
    closed = await api.get("/v1/runs", headers=bearer(CHANNEL))
    response = await api.request(
        method, path.format(run=run_id), json=body, headers=bearer(CHANNEL)
    )

    assert closed.status_code == 401
    assert raw(response) == raw(closed)


@pytest.mark.parametrize(
    "content",
    [
        pytest.param(b"{not json", id="broken-json"),
        pytest.param(b'{"text": "a", "text": "b"}', id="duplicate-key"),
        pytest.param(b'{"unexpected": 1}', id="schema-violation"),
        pytest.param(b'{"text": "\xff"}', id="broken-utf8"),
    ],
)
@pytest.mark.parametrize("route", ["steer", "decisions", "feedback"])
async def test_the_scope_is_checked_before_the_body(scoped, content, route):
    api, _ = scoped
    closed = await api.get("/v1/runs", headers=bearer(CHANNEL))
    response = await api.post(
        f"/v1/runs/{OPERATOR_RUN}/{route}",
        content=content,
        headers={**bearer(CHANNEL), "content-type": "application/json"},
    )

    assert raw(response) == raw(closed)


async def test_only_the_scoped_run_routes_open_for_a_channel_run(scoped):
    """run 목록 · drain · cancel · resume · fork · checkpoints · 평가 조회는 채널 run 에도
    닫혀 있다."""
    api, app = scoped
    run_routes = [r for r in declared_routes(app) if r[1].startswith("/v1/runs/{run_id}")]
    assert set(run_routes) >= RUN_SCOPED
    closed = await api.get("/v1/runs", headers=bearer(CHANNEL))

    for method, template in run_routes:
        if (method, template) in RUN_SCOPED:
            continue
        path = template.replace("{run_id}", CHANNEL_RUN)
        response = await api.request(method, path, headers=bearer(CHANNEL))
        assert raw(response) == raw(closed), (method, template)


async def test_only_operator_submissions_reach_the_run_service(registry):
    store = InMemoryRunStore()
    runs = Runs(store)
    app = create_app(
        store,
        token=CONTROL,
        channel_token=CHANNEL,
        runs=runs,  # type: ignore[arg-type]
    )
    async with client(app) as c:
        for credential in (CHANNEL, CONTROL):
            await c.post("/v1/runs", json={"deployment_id": "dep-1"}, headers=bearer(credential))

    assert runs.submitted == ["operator"]


async def test_decisions_pass_the_requester_to_the_run_service():
    store = seeded()
    runs = Runs(store)
    app = create_app(store, token=CONTROL, channel_token=CHANNEL, runs=runs)  # type: ignore[arg-type]
    body = {"gate_id": "gate-1", "verdict": "approve", "by": "alice"}
    async with client(app) as c:
        await c.post(f"/v1/runs/{CHANNEL_RUN}/decisions", json=body, headers=bearer(CHANNEL))
        await c.post(f"/v1/runs/{CHANNEL_RUN}/decisions", json=body, headers=bearer(CONTROL))

    assert [d["requested_by"] for d in runs.decided] == ["channel", "operator"]


async def test_the_steer_audit_line_names_the_run_submitter_and_the_requester(scoped):
    api, _ = scoped
    with capture_logs() as logs:
        for credential in (CHANNEL, CONTROL):
            await api.post(
                f"/v1/runs/{CHANNEL_RUN}/steer",
                json={"text": "secret words"},
                headers=bearer(credential),
            )
        await api.post(
            f"/v1/runs/{OPERATOR_RUN}/steer", json={"text": "x"}, headers=bearer(CONTROL)
        )
        # 거절 줄도 — 스키마를 어긴 본문
        await api.post(
            f"/v1/runs/{CHANNEL_RUN}/steer",
            json={"text": "x", "by": "a\nb"},
            headers=bearer(CHANNEL),
        )

    queued = [
        (line["submitted_by"], line["requested_by"])
        for line in logs
        if line["event"] == "run steer queued"
    ]
    assert queued == [("channel", "channel"), ("channel", "operator"), ("operator", "operator")]
    refused = [line for line in logs if line["event"] == "run steer refused"]
    assert refused and all(
        (line["submitted_by"], line["requested_by"]) == ("channel", "channel") for line in refused
    )
    assert "secret words" not in str(logs)


@pytest.fixture
async def rated():
    store = seeded()
    runs = Runs(store)
    app = create_app(store, token=CONTROL, channel_token=CHANNEL, runs=runs)  # type: ignore[arg-type]
    async with client(app) as c:
        yield c, runs.feedback


def ratings(feedback: InMemoryFeedbackStore, run_id: str) -> list[tuple[str, str]]:
    record = feedback.get(run_id)
    assert record is not None
    return [(r.rating, r.by) for r in record.ratings]


async def test_a_channel_rating_is_stored_with_its_author_and_audited(rated):
    api, feedback = rated
    body = {"rating": "down", "by": "channel:ops:u1"}
    with capture_logs() as logs:
        for credential in (CHANNEL, CONTROL):
            response = await api.post(
                f"/v1/runs/{CHANNEL_RUN}/feedback", json=body, headers=bearer(credential)
            )
            assert response.status_code == 201, response.text

    assert ratings(feedback, CHANNEL_RUN) == [("down", "channel:ops:u1")] * 2
    assert [
        (line["submitted_by"], line["requested_by"])
        for line in logs
        if line["event"] == "run feedback rating recorded"
    ] == [("channel", "channel"), ("channel", "operator")]


async def test_a_refused_channel_rating_stores_nothing(rated):
    api, feedback = rated
    response = await api.post(
        f"/v1/runs/{OPERATOR_RUN}/feedback",
        json={"rating": "up", "by": "channel:ops:u1"},
        headers=bearer(CHANNEL),
    )

    assert response.status_code == 401
    assert ratings(feedback, OPERATOR_RUN) == []


async def test_the_gateway_client_records_a_comment_through_the_real_route():
    """`ControlClient.rate` 와 라우트의 본문 계약 — 게이트웨이의 VAL_002 안내가 여기에 기댄다."""
    store = seeded()
    runs = Runs(store)
    app = create_app(store, token=CONTROL, channel_token=CHANNEL, runs=runs)  # type: ignore[arg-type]
    control = ControlClient("http://cp", CHANNEL, transport=httpx.ASGITransport(app=app))
    by = "channel:ops:u1"
    try:
        await control.rate(CHANNEL_RUN, "up", by)
        await control.rate(CHANNEL_RUN, "up", by, "x" * 1000)
        for bad in ("x" * 1001, "a\x00b"):
            with pytest.raises(AaestroError) as caught:
                await control.rate(CHANNEL_RUN, "up", by, bad)
            assert caught.value.code == ErrorCode.VAL_002
    finally:
        await control.aclose()

    record = runs.feedback.get(CHANNEL_RUN)
    assert record is not None
    assert [r.comment for r in record.ratings] == [None, "x" * 1000]


@pytest.mark.parametrize("path", [f"/v1/runs/{CHANNEL_RUN}/feedback", "/v1/feedback"])
async def test_reading_feedback_stays_operator_only(rated, path):
    api, _ = rated
    closed = await api.get("/v1/runs", headers=bearer(CHANNEL))
    channel = await api.get(path, headers=bearer(CHANNEL))
    operator = await api.get(path, headers=bearer(CONTROL))

    assert closed.status_code == 401
    assert raw(channel) == raw(closed)
    assert operator.status_code == 200


async def test_a_refused_channel_run_access_leaves_an_audit_line_without_the_run_id(scoped):
    api, _ = scoped
    with capture_logs() as logs:
        await api.get(f"/v1/runs/{OPERATOR_RUN}", headers=bearer(CHANNEL))

    [line] = [line for line in logs if line["event"] == "channel run access refused"]
    assert line["requested_by"] == "channel"
    assert OPERATOR_RUN not in str(line)


@pytest.mark.parametrize(
    ("route", "content", "event"),
    [
        pytest.param("steer", b'{"text": "a", "text": "b"}', "run steer refused", id="steer-dup"),
        pytest.param("steer", b"{not json", "run steer refused", id="steer-not-json"),
        pytest.param("steer", b'{"text": "\xff"}', "run steer refused", id="steer-utf8"),
        pytest.param(
            "decisions",
            b'{"gate_id": "gate-1", "verdict": "approve", "by": "a\\nb"}',
            "run decision refused",
            id="decision-by",
        ),
        pytest.param(
            "decisions",
            b'{"gate_id": "bad\\tid", "verdict": "approve", "by": "alice"}',
            "run decision refused",
            id="decision-gate-id",
        ),
    ],
)
async def test_body_refusals_on_a_channel_run_say_who_submitted_and_requested(
    scoped, route, content, event
):
    api, _ = scoped
    seen = []
    for credential, requester in ((CHANNEL, "channel"), (CONTROL, "operator")):
        with capture_logs() as logs:
            response = await api.post(
                f"/v1/runs/{CHANNEL_RUN}/{route}",
                content=content,
                headers={**bearer(credential), "content-type": "application/json"},
            )
        assert response.status_code == 400, response.text
        lines = [line for line in logs if line["event"] == event]
        assert lines, (credential == CHANNEL, logs)
        for line in lines:
            assert line["requested_by"] == requester
            seen.append(line.get("submitted_by"))
    # 운영자 요청도 범위 검사가 읽은 기록의 제출 주체를 싣는다
    assert seen and set(seen) == {"channel"}


@pytest.mark.parametrize(
    ("route", "content", "event"),
    [
        pytest.param("steer", b'{"text": "a", "text": "b"}', "run steer refused", id="steer"),
        pytest.param(
            "decisions",
            b'{"gate_id": "gate-1", "verdict": "approve", "by": "a\\nb"}',
            "run decision refused",
            id="decision",
        ),
    ],
)
async def test_an_operator_body_refusal_on_an_unknown_run_carries_only_the_requester(
    scoped, route, content, event
):
    """기록이 없으면 제출 주체를 지어내지 않는다 — ``requested_by`` 만."""
    api, _ = scoped
    with capture_logs() as logs:
        response = await api.post(
            f"/v1/runs/no-such-run/{route}",
            content=content,
            headers={**bearer(CONTROL), "content-type": "application/json"},
        )

    assert response.status_code == 400
    lines = [line for line in logs if line["event"] == event]
    assert lines
    assert all(line["requested_by"] == "operator" for line in lines)
    assert all("submitted_by" not in line for line in lines)


async def test_the_run_scope_check_reads_the_store_off_the_event_loop():
    """범위 검사의 저장소 읽기는 worker 스레드에서 — sqlite 잠금이 루프를 막지 않게 (07)."""

    class Watched(InMemoryRunStore):
        def __init__(self) -> None:
            super().__init__()
            self.on_loop: list[bool] = []

        def get(self, run_id: str) -> RunRecord | None:
            self.on_loop.append(threading.current_thread() is threading.main_thread())
            return super().get(run_id)

    store = Watched()
    store.create(
        RunRecord(
            run_id=CHANNEL_RUN, graph="g", mode="mission", status="running", submitted_by="channel"
        )
    )
    app = create_app(store, token=CONTROL, channel_token=CHANNEL)
    async with client(app) as c:
        response = await c.get(f"/v1/runs/{CHANNEL_RUN}", headers=bearer(CHANNEL))

    assert response.status_code == 200
    # 첫 읽기가 범위 검사다 (라우트의 읽기는 그 뒤)
    assert store.on_loop and store.on_loop[0] is False


# --- 채널이 만든 세션에 한한 두 라우트 (#1166) ---------------------------------------------


SESSION_REACH = [
    pytest.param("GET", "/v1/sessions/{sid}", None, id="get-session"),
    pytest.param("POST", "/v1/sessions/{sid}/messages", {"text": "hi"}, id="post-message"),
]


@pytest.fixture
async def sessioned():
    sessions = SessionService(store=InMemorySessionStore(), direct=FakeDirect())  # type: ignore[arg-type]
    app = create_app(InMemoryRunStore(), token=CONTROL, channel_token=CHANNEL, sessions=sessions)
    async with client(app) as c:
        mine = await c.post("/v1/sessions", json=AGENT_TARGET, headers=bearer(CHANNEL))
        theirs = await c.post("/v1/sessions", json=AGENT_TARGET, headers=bearer(CONTROL))
        yield c, sessions, mine.json(), theirs.json()
        await settle(sessions)


async def test_a_session_the_channel_creates_is_recorded_as_the_channels(sessioned):
    _, sessions, mine, theirs = sessioned

    assert (mine["created_by"], theirs["created_by"]) == ("channel", "operator")
    stored = sessions.store.get(mine["session_id"])
    assert stored is not None and stored.created_by == SessionCreator.CHANNEL


@pytest.mark.parametrize(("method", "path", "body"), SESSION_REACH)
async def test_the_channel_token_reaches_the_sessions_the_channel_created(
    sessioned, method, path, body
):
    api, _, mine, _ = sessioned
    response = await api.request(
        method, path.format(sid=mine["session_id"]), json=body, headers=bearer(CHANNEL)
    )

    assert response.status_code in (200, 202), response.text


@pytest.mark.parametrize(("method", "path", "body"), SESSION_REACH)
async def test_the_operator_token_reaches_every_session(sessioned, method, path, body):
    api, _, mine, theirs = sessioned
    for sid in (mine["session_id"], theirs["session_id"]):
        response = await api.request(
            method, path.format(sid=sid), json=body, headers=bearer(CONTROL)
        )
        assert response.status_code in (200, 202), (sid, response.text)


@pytest.mark.parametrize(
    "sid",
    [
        pytest.param(None, id="operator-session"),
        pytest.param("01mahhb0e4j6r9zyyk12jnj3wz", id="unknown-session"),
        pytest.param("bad%20id", id="malformed-id"),
        pytest.param("x" * 300, id="too-long-id"),
    ],
)
@pytest.mark.parametrize(("method", "path", "body"), SESSION_REACH)
async def test_a_session_the_channel_did_not_create_answers_like_a_closed_route(
    sessioned, sid, method, path, body
):
    """운영자 세션 · 모르는 세션 · 형식이 틀린 id 가 응답으로 갈리지 않는다."""
    api, _, _, theirs = sessioned
    closed = await api.get("/v1/sessions", headers=bearer(CHANNEL))
    target = theirs["session_id"] if sid is None else sid
    response = await api.request(
        method, path.format(sid=target), json=body, headers=bearer(CHANNEL)
    )

    assert closed.status_code == 401
    assert raw(response) == raw(closed)


async def test_closing_a_session_stays_operator_only(sessioned):
    api, _, mine, _ = sessioned
    closed = await api.get("/v1/sessions", headers=bearer(CHANNEL))
    response = await api.post(f"/v1/sessions/{mine['session_id']}/close", headers=bearer(CHANNEL))

    assert raw(response) == raw(closed)


async def test_the_session_scope_is_checked_before_the_body(sessioned):
    api, _, _, theirs = sessioned
    closed = await api.get("/v1/sessions", headers=bearer(CHANNEL))
    response = await api.post(
        f"/v1/sessions/{theirs['session_id']}/messages",
        content=b"{not json",
        headers={**bearer(CHANNEL), "content-type": "application/json"},
    )

    assert raw(response) == raw(closed)


async def test_a_refused_channel_session_access_leaves_an_audit_line_without_the_id(sessioned):
    api, _, _, theirs = sessioned
    with capture_logs() as logs:
        await api.get(f"/v1/sessions/{theirs['session_id']}", headers=bearer(CHANNEL))

    [line] = [line for line in logs if line["event"] == "channel session access refused"]
    assert line["requested_by"] == "channel"
    assert theirs["session_id"] not in str(line)


async def test_the_channel_reaches_a_session_carried_over_from_its_own():
    """조용해서 넘어간 세션도 채널의 것이다 — ``created_by`` 를 물려받는다."""
    now = [1000.0]
    sessions = SessionService(
        store=InMemorySessionStore(),
        direct=FakeDirect(),  # type: ignore[arg-type]
        clock=lambda: now[0],
    )
    app = create_app(InMemoryRunStore(), token=CONTROL, channel_token=CHANNEL, sessions=sessions)
    target = {"target": {**AGENT_TARGET["target"], "idle_close_s": 60}}
    async with client(app) as c:
        created = (await c.post("/v1/sessions", json=target, headers=bearer(CHANNEL))).json()
        now[0] += 61
        posted = await c.post(
            f"/v1/sessions/{created['session_id']}/messages",
            json={"text": "hi"},
            headers=bearer(CHANNEL),
        )
        await settle(sessions)
        carried = posted.json()["session_id"]
        shown = await c.get(f"/v1/sessions/{carried}", headers=bearer(CHANNEL))

        old = await c.get(f"/v1/sessions/{created['session_id']}", headers=bearer(CHANNEL))

    assert posted.status_code == 202, posted.text
    assert carried != created["session_id"]
    assert shown.status_code == 200 and shown.json()["created_by"] == "channel"
    # 이어받은 세션 id 는 옛 세션 조회에만 실린다 — 상한 확인이 사슬을 따라간다 (#1215)
    assert old.json()["carried_to"] == carried
    assert shown.json()["carried_to"] is None


async def test_a_session_view_without_a_successor_carries_none(sessioned):
    api, _, mine, _ = sessioned
    response = await api.get(f"/v1/sessions/{mine['session_id']}", headers=bearer(CHANNEL))

    assert response.json()["carried_to"] is None


# --- 인증 확인 (#1215) -----------------------------------------------------------------------


@pytest.mark.parametrize("sessions", [True, False], ids=["with-sessions", "without-sessions"])
async def test_auth_check_answers_204_to_the_operator_and_channel_tokens(sessions):
    """세션 서비스가 없어도 열린다 — 게이트웨이가 다른 트래픽 없이 토큰을 확인한다."""
    service = (
        SessionService(store=InMemorySessionStore(), direct=FakeDirect())  # type: ignore[arg-type]
        if sessions
        else None
    )
    app = create_app(InMemoryRunStore(), token=CONTROL, channel_token=CHANNEL, sessions=service)
    async with client(app) as c:
        operator = await c.get("/v1/auth", headers=bearer(CONTROL))
        channel = await c.get("/v1/auth", headers=bearer(CHANNEL))

    assert (operator.status_code, operator.content) == (204, b"")
    assert (channel.status_code, channel.content) == (204, b"")


@pytest.mark.parametrize("headers", [{}, bearer("wrong-token")], ids=["none", "wrong"])
async def test_auth_check_refuses_a_missing_or_wrong_token_like_a_closed_route(api, headers):
    closed = await api.get("/v1/sessions", headers=headers)
    response = await api.get("/v1/auth", headers=headers)

    assert closed.status_code == 401
    assert raw(response) == raw(closed)
