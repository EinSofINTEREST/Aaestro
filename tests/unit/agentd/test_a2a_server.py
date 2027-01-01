"""agentd A2A server startup tests.

03 은 기동 순서 5단계로 "A2A 서버 기동 (enabled 시)" 를 규정하는데 그 단계가
비어 있었다 — manifest 가 선언하고 runtime 이 포트까지 열어 주는데 컨테이너
안에서 그 포트를 듣는 것이 없었다 (#166).

그래서 #118 이 만든 수신 검증(allowlist / token / depth)이 **한 번도 실행되지
않았다.**
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from aaestro.agentd.a2a_server import (
    BUDGETED_ENV,
    EDGES_ENV,
    MAX_DEPTH_ENV,
    PORT_ENV,
    SECRET_ENV,
    a2a_port,
    build_a2a_app,
    parse_edges,
)
from aaestro.core.body_caps import A2A_BODY_MAX_BYTES
from aaestro.core.errors import ErrorCode
from aaestro.core.manifest import AgentManifest
from aaestro.observability.metrics import Metrics
from aaestro.protocols.a2a.allowlist import Edge
from tests.fixtures import body_cap
from tests.fixtures.keys import ECHO, PLANNER, RESEARCHER, WRITER


async def invoke(task):  # pragma: no cover - 서버 구성만 검증한다
    raise AssertionError("inbound task should not run in these tests")


def manifest(name: str) -> AgentManifest:
    declared = Path(f"agents/{name}/manifest.yaml").read_text(encoding="utf-8")
    return AgentManifest.model_validate(yaml.safe_load(declared))


@pytest.fixture
def injected(monkeypatch):
    """runtime 이 주입하는 값들 — 에이전트는 자기 배선을 알지 못한다."""
    monkeypatch.setenv(SECRET_ENV, "runtime-signing-secret")
    monkeypatch.setenv(PORT_ENV, "9100")
    monkeypatch.setenv(EDGES_ENV, f"{RESEARCHER}>{PLANNER},{PLANNER}>{WRITER}")


# --- edge 파싱 -----------------------------------------------------------------


def test_declared_connections_become_edges():
    assert parse_edges("a>b,c>d") == frozenset(
        {Edge(caller="a", callee="b"), Edge(caller="c", callee="d")}
    )


@pytest.mark.parametrize("declared", ["", "  ", "a>", ">b", "garbage"])
def test_malformed_entries_are_dropped_not_fatal(declared):
    """배선 실수 하나로 에이전트가 통째로 못 뜨면 안 된다.

    선언되지 않은 방향은 어차피 `A2A_004` 로 거부된다.
    """
    assert parse_edges(declared) == frozenset()


# --- 서버 구성 -----------------------------------------------------------------


def test_a_declaring_agent_gets_a_server(injected):
    """#166 의 핵심 — 선언했으면 실제로 서빙해야 한다."""
    assert build_a2a_app(manifest(RESEARCHER), invoke) is not None


def test_an_agent_without_a2a_gets_no_server(injected):
    """선언하지 않았는데 포트를 열면 격리 표면이 넓어진다 (02 Network 5)."""
    assert build_a2a_app(manifest(ECHO), invoke) is None


def test_without_a_signing_secret_the_server_stays_down(monkeypatch):
    """키가 없으면 token 이 공개 키로 HMAC 되어 callee 측 방어가 무력화된다."""
    monkeypatch.delenv(SECRET_ENV, raising=False)
    monkeypatch.setenv(PORT_ENV, "9100")

    assert build_a2a_app(manifest(RESEARCHER), invoke) is None


def test_the_port_comes_from_the_runtime(monkeypatch):
    """포트를 코드에 박으면 에이전트가 자기 배선을 정하게 된다 (03 Rule 2)."""
    monkeypatch.setenv(PORT_ENV, "9137")

    assert a2a_port() == 9137


@pytest.mark.parametrize("declared", ["", "not-a-number", "-1"])
def test_an_uninjected_port_is_none(monkeypatch, declared):
    monkeypatch.setenv(PORT_ENV, declared)

    assert a2a_port() is None


def test_the_depth_limit_is_injectable(monkeypatch, injected):
    """03 Rule 5 — 순환 위임 방지 상한도 배선의 문제다."""
    monkeypatch.setenv(MAX_DEPTH_ENV, "1")

    # 구성이 성공하면 주입값이 반영된 것 — 실제 거부는 #118 이 검증한다
    assert build_a2a_app(manifest(RESEARCHER), invoke) is not None


# --- 레지스트리 모드 (#281) -----------------------------------------------------------


@pytest.fixture
def registry_mode(monkeypatch):
    """공유 서명 키 없이 레지스트리 주소와 에이전트 신원만 주입된 컨테이너."""
    from aaestro.access.client import ACCESS_URL_ENV
    from aaestro.access.model import ACCESS_CREDENTIAL_ENV

    monkeypatch.delenv(SECRET_ENV, raising=False)
    monkeypatch.setenv(PORT_ENV, "9100")
    monkeypatch.setenv(EDGES_ENV, f"{RESEARCHER}>{PLANNER}")
    monkeypatch.setenv(ACCESS_URL_ENV, "http://control-plane:8700")
    monkeypatch.setenv(ACCESS_CREDENTIAL_ENV, "researcher-identity")


def test_registry_mode_serves_without_a_shared_secret_and_verifies_with_the_registry(
    registry_mode,
):
    app = build_a2a_app(manifest(RESEARCHER), invoke)

    assert app is not None
    guard = app.state.guard
    assert guard.verifier is not None, "레지스트리 모드인데 피호출자가 표를 확인하지 않는다"
    assert guard.verifier.enforcer_token == "researcher-identity", "자기 신원으로 확인해야 한다"


def test_token_mode_has_no_registry_verifier(injected):
    assert build_a2a_app(manifest(RESEARCHER), invoke).state.guard.verifier is None


def _executor_kwargs(monkeypatch) -> list[dict]:
    """조립이 실행기에 넘긴 인자를 본다 — 앱은 실행기를 드러내지 않는다."""
    from aaestro.protocols.a2a import server

    seen: list[dict] = []

    class Spy(server.GuardedExecutor):
        def __init__(self, guard, invoke, **kwargs):
            seen.append(kwargs)
            super().__init__(guard, invoke, **kwargs)

    monkeypatch.setattr(server, "GuardedExecutor", Spy)
    return seen


def test_registry_mode_hands_budgeted_callers_to_the_control_plane(registry_mode, monkeypatch):
    """표식 env 가 실행기의 전달 콜백과 호출자 집합이 된다 (#372)."""
    from aaestro.agentd.delivery import ResponseDelivery

    seen = _executor_kwargs(monkeypatch)
    monkeypatch.setenv(BUDGETED_ENV, f"{RESEARCHER}, {WRITER},")

    build_a2a_app(manifest(PLANNER), invoke)

    (kwargs,) = seen
    assert kwargs["budgeted"] == frozenset({RESEARCHER, WRITER})
    deliver = kwargs["deliver"]
    assert isinstance(deliver, ResponseDelivery)
    assert (deliver.base_url, deliver.credential) == (
        "http://control-plane:8700",
        "researcher-identity",
    )


def test_without_the_marker_nothing_is_delivered(registry_mode, monkeypatch):
    seen = _executor_kwargs(monkeypatch)
    monkeypatch.delenv(BUDGETED_ENV, raising=False)

    build_a2a_app(manifest(PLANNER), invoke)

    assert seen == [{"deliver": None, "budgeted": frozenset()}]


def test_token_mode_never_delivers_even_with_the_marker(injected, monkeypatch):
    """토큰 모드의 호출자는 확인된 이름이 아니다 — 표식이 있어도 콜백을 만들지 않는다."""
    seen = _executor_kwargs(monkeypatch)
    monkeypatch.setenv(BUDGETED_ENV, f"{RESEARCHER}")

    build_a2a_app(manifest(PLANNER), invoke)

    assert seen == [{"deliver": None, "budgeted": frozenset()}]


def test_the_marker_env_name_matches_the_runtime():
    from aaestro.runtime.deployments import A2A_BUDGETED_ENV

    assert BUDGETED_ENV == A2A_BUDGETED_ENV


def test_registry_mode_calls_peers_with_tickets(registry_mode, monkeypatch):
    from aaestro.agentd.a2a_server import PEERS_ENV, build_peer_client
    from aaestro.protocols.a2a.tickets import TicketSource

    monkeypatch.setenv(PEERS_ENV, f"{PLANNER}=aaestro-planner-0:9101")

    client = build_peer_client(manifest(RESEARCHER))

    assert client is not None and isinstance(client.tickets, TicketSource)
    assert (client.tickets.base_url, client.tickets.credential) == (
        "http://control-plane:8700",
        "researcher-identity",
    )


# --- 태스크 조회·취소 창구 (#414) -----------------------------------------------------

UNSUPPORTED = -32004
"""SDK 의 ``UnsupportedOperationError`` 가 JSON-RPC 로 나가는 코드."""


async def _post(app, method: str, params: dict, headers: dict | None = None):
    import httpx

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://agent.test"
    ) as http:
        return await http.post(
            "/",
            json={"jsonrpc": "2.0", "id": "probe", "method": method, "params": params},
            headers={"A2A-Version": "1.0", **(headers or {})},
        )


async def _ask(app, method: str, params: dict, headers: dict | None = None) -> dict:
    return (await _post(app, method, params, headers)).json()


@pytest.mark.parametrize("mode", ["injected", "registry_mode"])
@pytest.mark.parametrize(
    ("method", "params"),
    [
        ("GetTask", {"id": "any-task"}),
        ("ListTasks", {"includeArtifacts": True}),
        ("CancelTask", {"id": "any-task"}),
        ("SubscribeToTask", {"id": "any-task"}),
    ],
)
async def test_the_assembled_server_refuses_task_requests_in_both_modes(
    mode, method, params, request
):
    """조립이 SDK 기본 핸들러로 돌아가면 이 창구가 자격 없이 다시 열린다.

    거절 동작 자체는 `tests/unit/protocols/a2a/test_task_methods_guard.py` 가 본다 — 여기서는
    **프로덕션 조립**이 그 핸들러를 쓰는지만 본다. SDK 기본 구현은 없는 태스크에 "not found" 로,
    목록에는 결과로 답한다.
    """
    request.getfixturevalue(mode)
    app = build_a2a_app(manifest(RESEARCHER), invoke)

    answer = await _ask(app, method, params)

    assert "result" not in answer
    assert answer["error"]["code"] == UNSUPPORTED


# --- 이 포트에 열린 것 전부 (#414) ----------------------------------------------------

OPEN_ROUTES = {("/.well-known/agent-card.json", "GET"), ("/", "POST")}
"""A2A 포트가 답하는 경로 — 카드와 JSON-RPC. 그 밖의 것은 자격 없이 닿는 새 창구다."""

METHOD_NOT_FOUND = -32601


@pytest.mark.parametrize("mode", ["injected", "registry_mode"])
def test_the_assembled_server_opens_only_the_card_and_the_rpc_endpoint(mode, request):
    """문서 라우트 · REST 바인딩처럼 조립이 덧붙인 경로는 핸들러의 거절을 거치지 않거나 넓힌다."""
    request.getfixturevalue(mode)
    app = build_a2a_app(manifest(RESEARCHER), invoke)

    opened = {
        (route.path, method)
        for route in app.routes
        for method in (getattr(route, "methods", None) or {"*"})
    }

    assert opened == OPEN_ROUTES


@pytest.mark.parametrize("method", ["tasks/get", "tasks/cancel", "message/send"])
async def test_the_assembled_server_does_not_route_the_older_protocol_names(method, injected):
    """v0.3 호환을 켜면 같은 경로에 다른 이름의 요청이 열린다 — 라우트 표로는 보이지 않는다."""
    app = build_a2a_app(manifest(RESEARCHER), invoke)

    answer = await _ask(app, method, {"id": "any-task"})

    assert answer["error"]["code"] == METHOD_NOT_FOUND


async def test_the_served_card_advertises_only_what_the_server_answers(injected):
    """push 설정과 확장 카드는 전부 거절한다 — 카드가 광고하면 광고와 동작이 어긋난다."""
    import httpx

    app = build_a2a_app(manifest(RESEARCHER), invoke)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://agent.test"
    ) as http:
        card = (await http.get("/.well-known/agent-card.json")).json()

    assert not card["capabilities"].get("extendedAgentCard")
    assert not card["capabilities"].get("pushNotifications")


# --- 태스크를 쥐지 않는다 (#414) ------------------------------------------------------


def _new_task() -> dict:
    from a2a.types import a2a_pb2 as pb
    from google.protobuf.json_format import MessageToDict

    from aaestro.protocols.a2a.sdk import build_message
    from tests.fixtures.builders import make_task

    return MessageToDict(pb.SendMessageRequest(message=build_message(make_task())))


def _saves(app) -> list[str]:
    """store 에 닿은 저장 — 끝난 태스크는 남지 않으니 크기로는 '만들었다 지움' 이 안 보인다."""
    saved: list[str] = []
    store = app.state.task_store
    save = store.save

    async def recording(task, context):
        saved.append(task.id)
        await save(task, context)

    store.save = recording
    return saved


@pytest.mark.parametrize("mode", ["injected", "registry_mode"])
@pytest.mark.parametrize("method", ["SendMessage", "SendStreamingMessage"])
async def test_an_uncredentialed_send_creates_no_task_in_either_mode(mode, method, request):
    """자격 없는 요청마다 태스크를 만들면 그 수와 본문 크기만큼 컨테이너 메모리를 쓴다."""
    request.getfixturevalue(mode)
    app = build_a2a_app(manifest(RESEARCHER), invoke)
    saved = _saves(app)

    for _ in range(3):
        answer = await _ask(app, method, _new_task())
        assert "a2a:A2A_004" in answer["error"]["message"]

    assert saved == []
    assert len(app.state.task_store) == 0


@pytest.mark.parametrize("method", ["SendMessage", "SendStreamingMessage"])
async def test_valid_sends_leave_nothing_in_the_assembled_store(method, injected):
    """읽는 창구가 닫혀 있으니 끝난 태스크는 쌓이기만 한다 (02 Statelessness)."""
    from aaestro.core.agent import TaskResult
    from aaestro.protocols.a2a.allowlist import issue_token
    from aaestro.protocols.a2a.sdk import CALLER_HEADER, TOKEN_HEADER

    async def answer(task):
        return TaskResult.completed(task, output={"plan": "ok"})

    app = build_a2a_app(manifest(PLANNER), answer)
    saved = _saves(app)
    token = issue_token(b"runtime-signing-secret", Edge(caller=RESEARCHER, callee=PLANNER))
    headers = {CALLER_HEADER: RESEARCHER, TOKEN_HEADER: token}

    for _ in range(3):
        sent = await _post(app, method, _new_task(), headers)
        assert "TASK_STATE_COMPLETED" in sent.text

    assert len(saved) == 3, "태스크가 store 를 거치지 않았다 — 이 시험이 보는 경로가 아니다"
    assert len(app.state.task_store) == 0


async def test_lifespan_shutdown_yields_to_an_outer_cancellation():
    """종료 정리가 바깥 취소를 삼키면 서버 종료 timeout 이 사라진다 (#490)."""
    import asyncio

    from aaestro.agentd.a2a_server import _following

    watchers: list[asyncio.Task[None]] = []

    class Verifier:
        async def watch(self) -> None:
            watchers.append(asyncio.current_task())  # type: ignore[arg-type]
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                await asyncio.sleep(0.5)
                raise

        async def aclose(self) -> None:
            return None

    async def run() -> None:
        async with _following(Verifier())(None):
            await asyncio.sleep(0)

    with pytest.raises(TimeoutError):
        await asyncio.wait_for(run(), 0.2)

    assert all(task.done() and task.cancelled() for task in watchers)


async def test_lifespan_closes_the_verifier_even_when_cancelled_from_outside():
    import asyncio

    from aaestro.agentd.a2a_server import _following

    closed: list[bool] = []

    watchers: list[asyncio.Task[None]] = []

    class Verifier:
        async def watch(self) -> None:
            watchers.append(asyncio.current_task())  # type: ignore[arg-type]
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                await asyncio.sleep(0.5)
                raise

        async def aclose(self) -> None:
            closed.append(True)

    async def run() -> None:
        async with _following(Verifier())(None):
            await asyncio.sleep(0)

    with pytest.raises(TimeoutError):
        await asyncio.wait_for(run(), 0.2)

    assert closed == [True]
    assert all(task.done() and task.cancelled() for task in watchers)


@pytest.mark.parametrize("path", ["/.well-known/agent-card.json/", "/docs", "/openapi.json"])
async def test_the_assembled_server_does_not_redirect_or_serve_docs(path, injected):
    """슬래시 리다이렉트 (307) 는 자격 없는 호출자에게 정식 경로를 알려 준다 (#495)."""
    import httpx

    app = build_a2a_app(manifest(RESEARCHER), invoke)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://agent.test"
    ) as http:
        assert (await http.get(path)).status_code == 404


def test_peer_calls_lend_the_running_tasks_slot(registry_mode, monkeypatch):
    """peer 를 기다리는 동안 칸을 놓아야 돌아오는 위임이 그 칸을 쓴다 (#416)."""
    from aaestro.agentd.a2a_server import PEERS_ENV, build_peer_client
    from aaestro.agentd.slots import lend_slot

    monkeypatch.setenv(PEERS_ENV, f"{PLANNER}=aaestro-planner-0:9101")

    assert build_peer_client(manifest(RESEARCHER)).while_waiting is lend_slot


async def test_build_peer_client_retries_a_pre_send_failure(registry_mode, monkeypatch):
    """운영 조립이 재시도 정책을 넣지 않으면 전송 전 실패가 한 번에 죽는다 (#1124)."""
    from aaestro.agentd.a2a_server import PEERS_ENV, build_peer_client
    from aaestro.core.errors import NETWORK_RETRY, AaestroError
    from tests.fixtures.builders import make_task

    class Refused:
        def __init__(self) -> None:
            self.sent = 0

        async def send(self, **kwargs: Any) -> Any:
            self.sent += 1
            raise ConnectionRefusedError("peer unreachable")

    class Tickets:
        async def ticket_for(self, callee: str) -> str:
            return "ticket"

    async def no_sleep(delay: float) -> None:
        return

    monkeypatch.setenv(PEERS_ENV, f"{PLANNER}=aaestro-planner-0:9101")
    client = build_peer_client(manifest(RESEARCHER))
    transport = Refused()
    client.transport, client.tickets, client.retry_sleep = transport, Tickets(), no_sleep

    with pytest.raises(AaestroError) as excinfo:
        await client.call(PLANNER, make_task())

    assert excinfo.value.code == ErrorCode.A2A_002
    assert transport.sent == NETWORK_RETRY.max_attempts


# --- 거절 메트릭 (#420) -----------------------------------------------------------


def _sent(task) -> dict:
    from a2a.types import a2a_pb2 as pb
    from google.protobuf.json_format import MessageToDict

    from aaestro.protocols.a2a.sdk import build_message

    return MessageToDict(pb.SendMessageRequest(message=build_message(task)))


def _malformed_body() -> dict:
    from a2a.types import a2a_pb2 as pb
    from google.protobuf.json_format import MessageToDict

    message = pb.Message(message_id="m", role=pb.Role.ROLE_USER, parts=[pb.Part(text="{")])
    return MessageToDict(pb.SendMessageRequest(message=message))


async def test_the_assembled_server_counts_every_refusal_by_reason(injected):
    """거절은 호출자 쪽 ``aaestro_a2a_calls_total`` 에 잡히지 않는다 — 피호출자가 사유별로 센다.

    호출자 이름은 라벨이 아니다: 확인되지 않은 값이라 위조되고 요청마다 새 시계열이 생긴다.
    """
    from aaestro.core.agent import TraceContext
    from aaestro.protocols.a2a.allowlist import issue_token
    from aaestro.protocols.a2a.sdk import CALLER_HEADER, TOKEN_HEADER
    from tests.fixtures.builders import make_task

    metrics = Metrics()
    app = build_a2a_app(manifest(PLANNER), invoke, metrics=metrics)
    token = issue_token(b"runtime-signing-secret", Edge(caller=RESEARCHER, callee=PLANNER))
    valid = {CALLER_HEADER: RESEARCHER, TOKEN_HEADER: token}
    deep = make_task().model_copy(update={"trace": TraceContext(trace_id="t", depth=99)})

    await _post(app, "SendMessage", _new_task())
    await _post(app, "SendMessage", _new_task(), {CALLER_HEADER: "forged-name", TOKEN_HEADER: "x"})
    await _post(app, "GetTask", {"id": "any-task"}, valid)
    await _post(app, "SendMessage", _sent(deep), valid)
    await _post(app, "SendMessage", _malformed_body(), valid)

    def counted(reason: str) -> float | None:
        return metrics.registry.get_sample_value(
            "aaestro_a2a_refusals_total", {"callee": PLANNER, "reason": reason}
        )

    assert {
        reason: counted(reason)
        for reason in ("no_credential", "denied", "unsupported", "too_deep", "malformed")
    } == dict.fromkeys(("no_credential", "denied", "unsupported", "too_deep", "malformed"), 1.0)
    labels = [
        sample.labels
        for family in metrics.registry.collect()
        if family.name == "aaestro_a2a_refusals"
        for sample in family.samples
    ]
    assert labels and "forged-name" not in str(labels)


async def _raw(app, body: bytes, headers: dict | None = None):
    import httpx

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://agent.test"
    ) as http:
        return await http.post(
            "/",
            content=body,
            headers={"A2A-Version": "1.0", "content-type": "application/json", **(headers or {})},
        )


def _rpc(method: str, params: object) -> bytes:
    return json.dumps(
        {"jsonrpc": "2.0", "id": "probe", "method": method, "params": params}
    ).encode()


@pytest.mark.parametrize(
    ("body", "headers", "code", "reason"),
    [
        (b"{not json", {}, -32700, "malformed"),
        (b"\xff\xfe garbage", {}, -32700, "malformed"),
        (b"[" * 100_000, {}, -32700, "malformed"),
        (b'{"jsonrpc": "1.0", "id": 1, "method": "SendMessage"}', {}, -32600, "malformed"),
        (_rpc("NoSuchMethod", {}), {}, -32601, "unsupported"),
        (_rpc("SendMessage", {"message": "not an object"}), {}, -32602, "malformed"),
        (_rpc("SendMessage", {}), {"A2A-Version": "0.3"}, -32009, "malformed"),
        (_rpc("SendStreamingMessage", {}), {"A2A-Version": "0.3"}, -32009, "malformed"),
    ],
    ids=[
        "not-json",
        "not-utf8",
        "too-deep-json",
        "invalid-request",
        "unknown-method",
        "invalid-params",
        "wrong-version",
        "wrong-version-stream",
    ],
)
async def test_sdk_refusal_counted_without_error_logs(
    injected, caplog, capsys, body, headers, code, reason
):
    """SDK 가 guard 앞에서 거절한 요청도 세고, 요청마다 ERROR · traceback 을 남기지 않는다 (#724).

    가장 싼 공격 형태 (깨진 JSON · 없는 메서드) 가 메트릭 없이 로그만 불리면 안 된다.
    """
    import logging

    metrics = Metrics()
    app = build_a2a_app(manifest(PLANNER), invoke, metrics=metrics)

    with caplog.at_level(logging.DEBUG):
        answer = await _raw(app, body, headers)

    assert answer.json()["error"]["code"] == code
    assert (
        metrics.registry.get_sample_value(
            "aaestro_a2a_refusals_total", {"callee": PLANNER, "reason": reason}
        )
        == 1.0
    )
    stdlib = [r for r in caplog.records if r.name.startswith("a2a.")]
    assert [r for r in stdlib if r.levelno >= logging.WARNING or r.exc_info] == []
    assert "Traceback" not in capsys.readouterr().err


async def test_sdk_internal_error_logs_still_reach_error(injected, caplog):
    """걸러 내는 것은 클라이언트 오류뿐이다 — SDK 의 진짜 내부 오류 ERROR 는 남는다."""
    import logging

    build_a2a_app(manifest(PLANNER), invoke)
    sdk = logging.getLogger("a2a.server.routes.jsonrpc_dispatcher")

    with caplog.at_level(logging.DEBUG):
        try:
            raise RuntimeError("boom")
        except RuntimeError:
            sdk.exception("Unhandled exception")
        sdk.error("Request Error (ID: %s): Code=%s, Message='%s'%s", 1, -32603, "boom", "")

    assert [r.levelno for r in caplog.records if r.name == sdk.name] == [logging.ERROR] * 2


async def test_sdk_refusal_counter_client_disconnect_answers_and_counts_nothing(injected):
    """본문을 다 보내기 전에 끊은 요청은 거절이 아니다 — 부분 본문을 -32700 으로 세지 않는다."""
    metrics = Metrics()
    app = build_a2a_app(manifest(PLANNER), invoke, metrics=metrics)
    incoming = iter(
        [
            {"type": "http.request", "body": b'{"jsonrpc"', "more_body": True},
            {"type": "http.disconnect"},
        ]
    )
    sent: list[dict] = []

    async def receive():
        return next(incoming)

    async def send(message):
        sent.append(message)

    await app({"type": "http", "method": "POST", "path": "/", "headers": []}, receive, send)

    assert sent == []
    assert _counted(metrics) == {}


async def test_guard_refusal_is_not_counted_twice(injected):
    """guard 가 이미 센 거절은 SDK 거절로 다시 세지 않는다."""

    metrics = Metrics()
    app = build_a2a_app(manifest(PLANNER), invoke, metrics=metrics)

    await _post(app, "GetTask", {"id": "any-task"})

    samples = [
        (sample.labels["reason"], sample.value)
        for family in metrics.registry.collect()
        if family.name == "aaestro_a2a_refusals"
        for sample in family.samples
        if sample.name.endswith("_total") and sample.value  # 0 시계열은 센 것이 아니다
    ]
    assert samples == [("unsupported", 1.0)]


# --- 거절 응답 · 로그에 확인되지 않은 호출자 이름 · 본문 상한 (#744) ---------------------

FORGED = "FORGED-caller-name"
"""헤더가 주장하는 호출자 이름 — 확인되지 않은 값이라 응답 · 로그 어디에도 실리면 안 된다."""


@pytest.mark.parametrize("mode", ["injected", "registry_mode"])
@pytest.mark.parametrize("method", ["SendMessage", "SendStreamingMessage"])
async def test_a_refused_send_carries_no_claimed_caller_and_logs_no_error(
    mode, method, request, caplog
):
    """자격 없는 send 는 요청마다 ERROR 를 남기지 않고, 헤더의 이름을 응답 · 로그에 싣지 않는다."""
    import logging

    from structlog.testing import capture_logs

    request.getfixturevalue(mode)
    app = build_a2a_app(manifest(PLANNER), invoke)

    with caplog.at_level(logging.DEBUG), capture_logs() as logs:
        answer = await _post(app, method, _new_task(), {"x-aaestro-a2a-caller": FORGED})

    assert f"a2a:{ErrorCode.A2A_004}" in answer.json()["error"]["message"]
    assert FORGED not in answer.text
    assert [
        r for r in caplog.records if r.name.startswith("a2a.") and r.levelno >= logging.WARNING
    ] == []
    assert FORGED not in "".join(r.getMessage() for r in caplog.records)
    assert FORGED not in str(logs)


async def test_a_refused_send_still_tells_the_caller_why(registry_mode):
    """메시지에서 이름을 뺐어도 호출자는 코드로 거부 (A2A_004) 와 판정 불가 (ACC_002) 를 가른다."""
    from a2a.utils.errors import A2AError

    from aaestro.access.client import DecisionSource, Verdict
    from aaestro.protocols.a2a.sdk import SdkPeerTransport
    from aaestro.protocols.a2a.tickets import TICKET_HEADER

    class Unreachable:
        async def verify_ticket(self, ticket):
            return Verdict(None, False, "unreachable", DecisionSource.UNREACHABLE, False)

    app = build_a2a_app(manifest(PLANNER), invoke)
    caller = SdkPeerTransport(agent=RESEARCHER, addresses={PLANNER: ("http://planner.test",)})

    denied = await _ask(app, "SendStreamingMessage", _new_task())
    app.state.guard.verifier = Unreachable()
    undecided = await _ask(app, "SendStreamingMessage", _new_task(), {TICKET_HEADER: "t"})

    codes = [
        caller._refusal(PLANNER, A2AError(message=answer["error"]["message"])).code
        for answer in (denied, undecided)
    ]
    assert codes == [ErrorCode.A2A_004, ErrorCode.ACC_002]


def _refusals(metrics, reason: str) -> float | None:
    return metrics.registry.get_sample_value(
        "aaestro_a2a_refusals_total", {"callee": PLANNER, "reason": reason}
    )


LIMIT = A2A_BODY_MAX_BYTES
NON_ASCII = {"latin1": "caf\xe9", "utf8": "caf\xc3\xa9"}
"""비 ASCII 자격 — 와이어의 latin-1 · UTF-8 바이트를 서버가 latin-1 로 읽은 모양."""
QUARTER = b" " * (LIMIT // 4)


def _counted(metrics) -> dict[str, float]:
    """센 거절 전부 — 0 으로 미리 노출된 시계열은 뺀다."""
    return {
        sample.labels["reason"]: sample.value
        for family in metrics.registry.collect()
        if family.name == "aaestro_a2a_refusals"
        for sample in family.samples
        if sample.name.endswith("_total") and sample.value
    }


def _oversize_case(case: str, app) -> dict:
    """이름 붙인 자격의 헤더 — 레지스트리 모드의 대역 판정도 함께 단다."""
    from aaestro.protocols.a2a.sdk import CALLER_HEADER, TOKEN_HEADER
    from aaestro.protocols.a2a.tickets import MAX_TICKET_CHARS, TICKET_HEADER

    mode, _, kind = case.partition(":")
    if mode == "token":
        good = _admitted_headers("injected", app)
        return {
            "valid": good,
            "none": {},
            "forged": {**good, TOKEN_HEADER: "forged"},
            "undeclared": {**good, CALLER_HEADER: WRITER},
            **{name: {**good, TOKEN_HEADER: value} for name, value in NON_ASCII.items()},
        }[kind]
    headers = _admitted_headers("registry_mode", app)
    if kind == "none":
        return {}
    if kind == "long":
        return {TICKET_HEADER: "t" * (MAX_TICKET_CHARS + 1)}
    if kind in NON_ASCII:
        # 대역이 아니라 실제 클라이언트로 — 표를 해시하고 JSON 으로 싣는 자리까지 지난다
        app.state.guard.verifier = _denying_registry()
        return {TICKET_HEADER: NON_ASCII[kind]}
    if kind != "valid":
        verdict = _verdicts()[kind]

        class Registry:
            async def verify_ticket(self, ticket):
                return verdict

        app.state.guard.verifier = Registry()
    return {**headers, CALLER_HEADER: FORGED} if kind == "mismatch" else headers


def _denying_registry():
    import httpx

    from aaestro.access.client import AccessClient

    def deny(_request):
        return httpx.Response(
            200,
            json={"agent": None, "decision": "deny", "decided_by": "unknown-ticket", "version": 1},
        )

    base = "http://registry.test"
    http = httpx.AsyncClient(transport=httpx.MockTransport(deny), base_url=base)
    return AccessClient(base_url=base, enforcer_token="identity", component="a2a", http=http)


def _mode_of(case: str) -> str:
    return "injected" if case.startswith("token") else "registry_mode"


def assert_rpc_too_large(answer) -> None:
    assert (answer.status_code, answer.json()["error"]["code"]) == (200, -32600)
    assert answer.headers["connection"] == "close"


@pytest.mark.parametrize("case", ["token:valid", "registry:valid"])
@pytest.mark.parametrize(
    ("declared", "count", "expected"),
    [
        (LIMIT * 3 // 2, 6, 6),
        (LIMIT * 2 + 1, 9, 0),  # 한도를 넘는 선언 — 한 바이트도 읽지 않는다
        (None, 6, 6),
        (None, 12, 9),  # 한도를 넘긴 청크에서 멈춘다
    ],
)
async def test_an_oversized_body_of_a_verified_caller_is_drained(
    case, declared, count, expected, request
):
    """확인된 호출자는 끊김 대신 거절을 봐야 한다 — 한도까지 읽어 버린 뒤 ``malformed`` 하나."""
    request.getfixturevalue(_mode_of(case))
    metrics = Metrics()
    app = build_a2a_app(manifest(PLANNER), invoke, metrics=metrics)
    headers = _oversize_case(case, app)

    answer, read = await body_cap.call(
        app, "/", [QUARTER] * count, headers=headers, declared=declared
    )

    assert_rpc_too_large(answer)
    assert read.chunks == expected
    assert _counted(metrics) == {"malformed": 1.0}


@pytest.mark.parametrize(
    "case",
    [
        "token:none",
        "token:forged",
        "token:undeclared",
        "token:latin1",
        "token:utf8",
        "registry:none",
        "registry:long",
        "registry:denied",
        "registry:undecidable",
        "registry:misconfigured",
        "registry:mismatch",
        "registry:latin1",
        "registry:utf8",
    ],
)
@pytest.mark.parametrize(
    ("declared", "expected"),
    [(LIMIT * 3 // 2, 0), (None, 5)],  # 선언이 없으면 넘긴 청크까지
)
async def test_an_oversized_body_of_an_unverified_caller_is_read_no_further(
    case, declared, expected, request
):
    """확인되지 않은 호출자의 본문은 더 받지 않는다 — 사유 · 로그는 자격이 아니라 크기다."""
    from structlog.testing import capture_logs

    request.getfixturevalue(_mode_of(case))
    metrics = Metrics()
    app = build_a2a_app(manifest(PLANNER), invoke, metrics=metrics)
    headers = _oversize_case(case, app)

    with capture_logs() as logs:
        answer, read = await body_cap.call(
            app, "/", [QUARTER] * 6, headers=headers, declared=declared
        )

    assert_rpc_too_large(answer)
    assert (read.calls, read.chunks) == (expected, expected)
    assert _counted(metrics) == {"malformed": 1.0}
    assert [entry for entry in logs if entry["log_level"] != "debug"] == []


@pytest.mark.parametrize("chunked", [False, True])
@pytest.mark.parametrize("case", ["token:valid", "registry:valid"])
async def test_a_real_peer_receives_the_oversize_refusal(case, chunked, request, monkeypatch):
    request.getfixturevalue(_mode_of(case))
    monkeypatch.setattr("aaestro.core.body_caps.A2A_BODY_MAX_BYTES", body_cap.SOCKET_LIMIT)
    metrics = Metrics()
    app = build_a2a_app(manifest(PLANNER), invoke, metrics=metrics)
    headers = _oversize_case(case, app)

    for answer in await body_cap.refused_over_a_socket(app, "/", chunked=chunked, headers=headers):
        assert_rpc_too_large(answer)

    assert _counted(metrics) == {"malformed": float(body_cap.ROUNDS)}


@pytest.mark.parametrize("encoding", sorted(NON_ASCII))
@pytest.mark.parametrize("method", ["SendMessage", "SendStreamingMessage"])
async def test_a_non_ascii_token_is_denied_not_an_internal_error(injected, method, encoding):
    """비 ASCII 토큰은 발급된 토큰일 수 없다 — 비교가 터져 -32603 이 되지 않는다."""
    metrics = Metrics()
    app = build_a2a_app(manifest(PLANNER), invoke, metrics=metrics)
    headers = {
        name: value.encode("latin-1")
        for name, value in _oversize_case(f"token:{encoding}", app).items()
    }

    answer = await _ask(app, method, _new_task(), headers)

    assert answer["error"]["code"] == UNSUPPORTED
    assert f"a2a:{ErrorCode.A2A_004}" in answer["error"]["message"]
    assert _counted(metrics) == {"denied": 1.0}


@pytest.mark.parametrize(("source", "left"), [("FRESH", False), ("CACHE", True)])
async def test_recognizing_a_caller_lowers_the_misconfigured_state_only_when_fresh(
    registry_mode, source, left
):
    """FRESH 통과는 어느 경로가 물었든 상태를 내린다 — 뒤의 요청은 그 판정의 캐시만 본다."""
    from aaestro.access.client import DecisionSource, Verdict

    class Registry:
        async def verify_ticket(self, ticket):
            return Verdict(RESEARCHER, True, "declaration", DecisionSource[source])

    app = build_a2a_app(manifest(PLANNER), invoke)
    guard = app.state.guard
    headers = _oversize_case("registry:valid", app)
    guard.verifier = Registry()
    guard._misconfigured_logged = True

    assert await guard.recognizes(headers) is True
    assert guard._misconfigured_logged is left


async def test_recognizing_never_raises_the_misconfigured_state(registry_mode):
    """버릴지 묻는 거절은 기록이 아니다 — 올리면 다음 misconfigured 의 ERROR 를 삼킨다."""
    app = build_a2a_app(manifest(PLANNER), invoke)

    assert await app.state.guard.recognizes(_oversize_case("registry:misconfigured", app)) is False
    assert app.state.guard._misconfigured_logged is False


async def test_a_body_within_the_limit_asks_nobody_whether_to_drain(registry_mode):
    metrics = Metrics()
    app = build_a2a_app(manifest(PLANNER), invoke, metrics=metrics)

    async def unasked(headers):  # pragma: no cover - 닿으면 실패
        raise AssertionError("only an oversized request is judged for draining")

    app.state.guard.recognizes = unasked

    answer = await _raw(app, _rpc("GetTask", {"id": "t"}).ljust(LIMIT))

    assert "error" in answer.json()
    assert _counted(metrics) == {"unsupported": 1.0}


def _counter(metrics, downstream):
    from aaestro.protocols.a2a.server import SdkRefusalCounter

    app = build_a2a_app(manifest(PLANNER), invoke, metrics=metrics)
    return SdkRefusalCounter(downstream, guard=app.state.guard)


async def test_a_body_at_the_limit_reaches_the_sdk(injected):
    """상한과 같은 본문은 거절하지 않는다 — 경계는 '넘으면' 이다."""
    metrics, reached = Metrics(), []
    body = b"{}" + b" " * (A2A_BODY_MAX_BYTES - 2)

    async def downstream(scope, receive, send):
        reached.append((await receive())["body"])

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    async def send(message):  # pragma: no cover - downstream 이 답하지 않는다
        raise AssertionError("nothing is answered before the SDK")

    declared = str(len(body)).encode()
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/",
        "headers": [(b"content-length", declared)],
    }
    await _counter(metrics, downstream)(scope, receive, send)

    assert reached == [body]
    assert _refusals(metrics, "malformed") in (None, 0.0)  # 0 은 미리 노출된 시계열


# --- 두 카드의 광고 (#420) --------------------------------------------------------


@pytest.mark.parametrize("push", [True, False])
@pytest.mark.parametrize("streaming", [True, False])
def test_both_cards_advertise_what_the_a2a_server_answers(push, streaming):
    """Control ``/v1/card`` 와 A2A 카드가 같은 capability 를 광고한다 — push 설정은 전부 거절하므로
    manifest 가 선언해도 둘 다 광고하지 않는다."""
    from aaestro.agentd.a2a_server import _protobuf_card
    from aaestro.protocols.a2a.card import build_card

    declared = manifest(RESEARCHER)
    capabilities = declared.spec.a2a.capabilities.model_copy(
        update={"push_notifications": push, "streaming": streaming}
    )
    a2a = declared.spec.a2a.model_copy(update={"capabilities": capabilities})
    declared = declared.model_copy(update={"spec": declared.spec.model_copy(update={"a2a": a2a})})

    control = build_card(declared).capabilities
    peer = _protobuf_card(declared).capabilities

    assert control == {"streaming": streaming, "push_notifications": False}
    assert (peer.streaming, peer.push_notifications) == (streaming, False)


# --- admit 뒤의 거절 · misconfigured 반복 · 내부 에러의 확인되지 않은 이름 (#773) -----------


class _Admits:
    """레지스트리 대역 — 표를 ``researcher`` 의 것으로 확인한다."""

    async def verify_ticket(self, ticket):
        from aaestro.access.client import DecisionSource, Verdict

        return Verdict(RESEARCHER, True, "declaration", DecisionSource.FRESH)


def _admitted_headers(mode: str, app) -> dict:
    from aaestro.protocols.a2a.allowlist import issue_token
    from aaestro.protocols.a2a.sdk import CALLER_HEADER, TOKEN_HEADER
    from aaestro.protocols.a2a.tickets import TICKET_HEADER

    if mode == "registry_mode":
        app.state.guard.verifier = _Admits()
        return {TICKET_HEADER: "ticket"}
    token = issue_token(b"runtime-signing-secret", Edge(caller=RESEARCHER, callee=PLANNER))
    return {CALLER_HEADER: RESEARCHER, TOKEN_HEADER: token}


def _deep_body() -> dict:
    from aaestro.core.agent import TraceContext
    from tests.fixtures.builders import make_task

    return _sent(make_task().model_copy(update={"trace": TraceContext(trace_id="t", depth=99)}))


def _body_without_task_id() -> dict:
    from a2a.types import a2a_pb2 as pb
    from google.protobuf.json_format import MessageToDict

    text = json.dumps({"run_id": "r"})
    message = pb.Message(message_id="m", role=pb.Role.ROLE_USER, parts=[pb.Part(text=text)])
    return MessageToDict(pb.SendMessageRequest(message=message))


def _too_nested_body() -> dict:
    """1 MiB 안이지만 ``json.loads`` 가 ``ValueError`` 가 아니라 ``RecursionError`` 를 내는 본문."""
    from a2a.types import a2a_pb2 as pb
    from google.protobuf.json_format import MessageToDict

    text = "[" * 200_000 + "]" * 200_000
    message = pb.Message(message_id="m", role=pb.Role.ROLE_USER, parts=[pb.Part(text=text)])
    return MessageToDict(pb.SendMessageRequest(message=message))


def _surrogate_body() -> dict:
    """JSON 의 ``\\ud800`` escape 로 들어오는 짝 없는 surrogate — 파싱은 통과한다 (#792)."""
    from a2a.types import a2a_pb2 as pb
    from google.protobuf.json_format import MessageToDict

    text = '{"task_id": "t", "run_id": "r", "input": {"q": "\\ud800"}}'
    message = pb.Message(message_id="m", role=pb.Role.ROLE_USER, parts=[pb.Part(text=text)])
    return MessageToDict(pb.SendMessageRequest(message=message))


@pytest.mark.parametrize("mode", ["injected", "registry_mode"])
@pytest.mark.parametrize("method", ["SendMessage", "SendStreamingMessage", "NoSuch"])
@pytest.mark.parametrize(
    "raw_id",
    [b'"\\ud800"', b"NaN", b'"\xed\x95\x9c"', b"7"],
    ids=["surrogate", "nan", "korean", "number"],
)
async def test_an_id_that_cannot_be_returned_is_refused_before_the_task_runs(
    mode, method, raw_id, request, caplog
):
    """되실을 수 없는 id 는 실행 없이 -32600 · null, 나머지 id 는 SDK 가 답한다 (#1277)."""
    import logging

    from aaestro.core.agent import TaskResult
    from tests.fixtures.builders import make_task

    # SDK 는 받은 id 를 로그에 싣는다 — 캡처되면 실패 보고를 xdist 가 보내지 못한다
    caplog.set_level(logging.CRITICAL, logger="a2a.server.routes.jsonrpc_dispatcher")
    ran = []

    async def done(task):
        ran.append(task)
        return TaskResult.completed(task, output={"answer": "ok"})

    request.getfixturevalue(mode)
    metrics = Metrics()
    app = build_a2a_app(manifest(PLANNER), done, metrics=metrics)
    headers = _admitted_headers(mode, app)
    task = make_task().model_copy(update={"run_id": "direct-t"})  # run 참여를 묻지 않는 태스크
    body = _rpc(method, _sent(task) if method.startswith("Send") else {})

    answer = await _raw(app, body.replace(b'"probe"', raw_id), headers)

    assert answer.status_code == 200
    text = answer.text
    if answer.headers["content-type"].startswith("text/event-stream"):
        text = next(x for x in text.splitlines() if x.startswith("data:")).removeprefix("data:")
    found = json.loads(text)
    if raw_id in (b'"\\ud800"', b"NaN"):
        assert (found["id"], found["error"]["code"], ran) == (None, -32600, [])
        assert _counted(metrics) == {"malformed": 1.0}
    else:
        assert found["id"] == json.loads(raw_id)
        assert ("result" in found, len(ran)) == ((True, 1) if method != "NoSuch" else (False, 0))


async def test_an_unreturnable_id_is_refused_before_the_caller_is_checked(injected, caplog):
    """깨진 본문 (-32700) 과 같은 자리다 — 자격이 없어도 같은 답이고 같은 사유로 센다 (#1277)."""
    import logging

    caplog.set_level(logging.CRITICAL, logger="a2a.server.routes.jsonrpc_dispatcher")
    metrics = Metrics()
    app = build_a2a_app(manifest(PLANNER), invoke, metrics=metrics)

    answer = await _raw(app, _rpc("SendMessage", {}).replace(b'"probe"', b'"\\ud800"'))

    found = answer.json()
    assert (answer.status_code, found["id"], found["error"]["code"]) == (200, None, -32600)
    assert "ud800" not in answer.text
    assert _counted(metrics) == {"malformed": 1.0}


PARAMS_POSITIONS: dict[str, tuple[tuple[str | int, ...], Any]] = {
    # 형태가 틀린 자리 — SDK 의 오류 문자열이 받은 값을 되실어 -32603 이 되던 것 (#1296)
    "params": ((), "@"),
    "metadata": (("metadata",), "@"),
    "parts": (("message", "parts"), "@"),
    "message-metadata": (("message", "metadata"), "@"),
    "part-metadata": (("message", "parts", 0, "metadata"), "@"),
    "extensions": (("message", "extensions"), "@"),
    "reference-task-ids": (("message", "referenceTaskIds"), "@"),
    # 형태는 맞는 자리
    "message-id": (("message", "messageId"), "@"),
    "context-id": (("message", "contextId"), "@"),
    "task-id": (("message", "taskId"), "@"),
    "role": (("message", "role"), "@"),
    "part-text": (("message", "parts", 0), {"text": "@"}),
    "part-data": (("message", "parts", 0), {"data": {"a": ["@"]}}),
    "part-data-key": (("message", "parts", 0), {"data": {"@": 1}}),
    "metadata-value": (("message", "metadata"), {"k": "@"}),
    "metadata-key": (("metadata",), {"@": 1}),
    "unknown-field": (("@",), 1),
}
"""``@`` 자리에 시험할 글자를 넣는다 — ``params`` 안의 위치와 그 자리에 둘 값."""


def _params_with(position: str, raw: bytes) -> bytes:
    """정상 위임의 ``params`` 한 자리를 바꾼 요청 본문."""
    from tests.fixtures.builders import make_task

    path, value = PARAMS_POSITIONS[position]
    holder: dict = {"params": _sent(make_task().model_copy(update={"run_id": "direct-t"}))}
    *parents, last = ("params", *path)
    target: Any = holder
    for key in parents:
        target = target[key]
    target[last] = value
    return json.dumps(holder["params"]).encode().replace(b"@", raw)


@pytest.mark.parametrize("mode", ["injected", "registry_mode"])
@pytest.mark.parametrize("method", ["SendMessage", "SendStreamingMessage"])
@pytest.mark.parametrize("position", PARAMS_POSITIONS)
async def test_a_surrogate_anywhere_in_params_is_refused_before_the_task_runs(
    mode, method, position, request, caplog
):
    """자리와 무관하게 같은 -32602 이고 한 번 센다 — 내부 오류 · ERROR · 받은 값이 없다 (#1296)."""
    import logging

    request.getfixturevalue(mode)
    metrics = Metrics()
    app = build_a2a_app(manifest(PLANNER), invoke, metrics=metrics)
    headers = _admitted_headers(mode, app)
    params = _params_with(position, b"leak\\ud800")

    with caplog.at_level(logging.DEBUG):
        answer = await _raw(app, _rpc(method, "@").replace(b'"@"', params), headers)

    found = answer.json()
    assert (answer.status_code, found["id"], found["error"]["code"]) == (200, "probe", -32602)
    assert "leak" not in answer.text and "ud800" not in answer.text
    assert _counted(metrics) == {"malformed": 1.0}
    assert [r.name for r in caplog.records if r.levelno >= logging.WARNING] == []
    assert "leak" not in ascii(caplog.text)


async def _refusal(app, body: bytes, headers: dict, caplog) -> tuple[Any, int]:
    """거절 응답의 (id, 코드) — ERROR 로그와 받은 값이 없는 것까지 본다."""
    import logging

    with caplog.at_level(logging.DEBUG):
        answer = await _raw(app, body, headers)
    assert answer.status_code == 200
    assert [r.name for r in caplog.records if r.levelno >= logging.WARNING] == []
    assert "leak" not in answer.text and "leak" not in ascii(caplog.text)
    return answer.json()["id"], answer.json()["error"]["code"]


@pytest.mark.parametrize("credentials", [True, False], ids=["admitted", "anonymous"])
@pytest.mark.parametrize(
    "body",
    [
        b"[" + _rpc("SendMessage", "leak\ud800") + b"]",
        b"[" + _rpc("SendMessage", {}) + b"," + _rpc("SendMessage", "leak\ud800") + b"]",
        b"[" + _rpc("SendMessage", {"leak\ud800": 1}) + b"]",
        b"[" + _rpc("SendMessage", "leak") + b"]",
        b"[" + _rpc("SendMessage", {}) + b"]",
        b"[" + _rpc("SendMessage", []) + b"]",
        b"[]",
        b"[1]",
        b'["leak\\ud800"]',
        b'"leak\\ud800"',
        b"1",
        b"null",
    ],
    ids=[
        "string-params",
        "second-string-params",
        "object-params-surrogate",
        "string-params-plain",
        "object-params",
        "list-params",
        "empty",
        "number-item",
        "string-item",
        "top-string",
        "top-number",
        "top-null",
    ],
)
async def test_a_request_that_is_not_an_object_is_an_invalid_request(
    injected, body, credentials, caplog
):
    """배치와 객체가 아닌 요청은 원소와 무관하게 -32600 · null 이다 (#1296)."""
    metrics = Metrics()
    app = build_a2a_app(manifest(PLANNER), invoke, metrics=metrics)
    headers = _admitted_headers("injected", app) if credentials else {}

    assert await _refusal(app, body, headers, caplog) == (None, -32600)
    assert _counted(metrics) == {"malformed": 1.0}


@pytest.mark.parametrize("method", ["SendMessage", "SendStreamingMessage", "GetTask", "NoSuch"])
async def test_surrogate_params_are_refused_before_the_caller_and_the_method_are_checked(
    injected, method, caplog
):
    """자격이 없어도, 열지 않은 메서드여도 같은 답이고 같은 사유로 센다 (#1296)."""
    metrics = Metrics()
    app = build_a2a_app(manifest(PLANNER), invoke, metrics=metrics)
    body = _rpc(method, "leak\ud800")

    assert await _refusal(app, body, {}, caplog) == ("probe", -32602)
    assert _counted(metrics) == {"malformed": 1.0}


@pytest.mark.parametrize(
    ("raw_id", "answered"),
    [
        (b'"probe"', ("probe", -32602)),
        (b"7", (7, -32602)),
        (b"null", (None, -32602)),
        (b"1.5", (None, -32602)),
        (b"NaN", (None, -32602)),
        (b'{"a": "leak"}', (None, -32602)),
        (b'"leak\\ud800"', (None, -32600)),  # id 거절이 먼저다
    ],
    ids=["string", "integer", "null", "float", "nan", "object", "surrogate"],
)
async def test_surrogate_params_return_only_a_string_or_integer_id(
    injected, raw_id, answered, caplog
):
    metrics = Metrics()
    app = build_a2a_app(manifest(PLANNER), invoke, metrics=metrics)
    body = _rpc("SendMessage", {"metadata": "leak\ud800"}).replace(b'"probe"', raw_id)

    assert await _refusal(app, body, {}, caplog) == answered
    assert _counted(metrics) == {"malformed": 1.0}


@pytest.mark.parametrize("raw", [b"NaN", b"Infinity", b"-Infinity"])
async def test_non_finite_params_still_run_the_task(injected, raw):
    """NaN · Infinity 는 이 검사의 몫이 아니다 — SDK 가 받던 대로 넘긴다 (#1296)."""
    from aaestro.core.agent import TaskResult

    async def done(task):
        return TaskResult.completed(task, output={"answer": "ok"})

    metrics = Metrics()
    app = build_a2a_app(manifest(PLANNER), done, metrics=metrics)
    body = _rpc("SendMessage", "@").replace(
        b'"@"', _params_with("metadata-value", b"@").replace(b'"@"', raw)
    )

    answer = await _raw(app, body, _admitted_headers("injected", app))

    assert "result" in answer.json()
    assert _counted(metrics) == {}


@pytest.mark.parametrize(
    "raw", ["한글 😀".encode(), b"\\ud55c", b"\\ud83d\\ude00"], ids=["utf8", "escape", "pair"]
)
@pytest.mark.parametrize("position", ["metadata-value", "metadata-key", "context-id"])
async def test_non_ascii_params_still_run_the_task(injected, position, raw):
    """비 ASCII 와 짝이 맞는 surrogate 는 정상 글자다 (#1296)."""
    from aaestro.core.agent import TaskResult

    async def done(task):
        return TaskResult.completed(task, output={"answer": "ok"})

    metrics = Metrics()
    app = build_a2a_app(manifest(PLANNER), done, metrics=metrics)
    body = _rpc("SendMessage", "@").replace(b'"@"', _params_with(position, raw))

    answer = await _raw(app, body, _admitted_headers("injected", app))

    assert "result" in answer.json()
    assert _counted(metrics) == {}


@pytest.mark.parametrize("raw_id", [b'"probe"', b'"\xed\x95\x9c"', b'"\\ud55c"', b"7", b"NaN"])
async def test_the_sdk_receives_the_body_exactly_as_sent(injected, raw_id):
    """다시 직렬화하면 큰 수 · 중복 키 · 공백이 달라진다 — 받은 바이트 그대로 넘긴다 (#1277)."""
    reached = []
    body = b'{"id": ' + raw_id + b', "a":1e400,  "a": 1.10, "q": "\\ud800"}'

    async def downstream(scope, receive, send):
        reached.append((await receive())["body"])

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    async def send(message):  # pragma: no cover - downstream 이 답하지 않는다
        raise AssertionError("nothing is answered before the SDK")

    scope = {"type": "http", "method": "POST", "path": "/", "headers": []}
    await _counter(Metrics(), downstream)(scope, receive, send)

    assert reached == [body]


ADMITTED_REFUSALS = {
    "surrogate": (_surrogate_body, "validation:VAL_002", "malformed", ErrorCode.A2A_003),
    "deep": (_deep_body, "a2a:A2A_005", "too_deep", ErrorCode.A2A_005),
    "not_json": (_malformed_body, "validation:VAL_002", "malformed", ErrorCode.A2A_003),
    "missing": (_body_without_task_id, "validation:VAL_001", "malformed", ErrorCode.A2A_003),
    "too_nested": (_too_nested_body, "validation:VAL_002", "malformed", ErrorCode.A2A_003),
}


@pytest.mark.parametrize("mode", ["injected", "registry_mode"])
@pytest.mark.parametrize("method", ["SendMessage", "SendStreamingMessage"])
@pytest.mark.parametrize("kind", sorted(ADMITTED_REFUSALS))
async def test_a_refusal_after_admission_is_typed_quiet_and_counted_once(
    mode, method, kind, request, caplog
):
    """자격을 통과한 peer 의 깊이 초과 · 깨진 본문도 guard 거절과 같은 규칙이다 (#773).

    실행기에서 거절하면 SDK 가 내부 오류 (-32603) 로 답하고 요청마다 ERROR · traceback 을 남긴다.
    """
    import logging

    from a2a.utils.errors import A2AError
    from structlog.testing import capture_logs

    from aaestro.protocols.a2a.sdk import SdkPeerTransport

    request.getfixturevalue(mode)
    body, marker, reason, restored = ADMITTED_REFUSALS[kind]
    metrics = Metrics()
    app = build_a2a_app(manifest(PLANNER), invoke, metrics=metrics)
    headers = _admitted_headers(mode, app)
    saved = _saves(app)

    with caplog.at_level(logging.DEBUG), capture_logs() as logs:
        answer = (await _post(app, method, body(), headers)).json()

    assert answer["error"]["code"] == UNSUPPORTED
    assert marker in answer["error"]["message"]
    assert [
        r for r in caplog.records if r.name.startswith("a2a.") and r.levelno >= logging.WARNING
    ] == []
    assert [entry for entry in logs if entry["log_level"] == "error"] == []
    assert saved == [], "거절은 태스크를 만들기 전이어야 한다"
    counted = {
        sample.labels["reason"]: sample.value
        for family in metrics.registry.collect()
        if family.name == "aaestro_a2a_refusals"
        for sample in family.samples
        if sample.name.endswith("_total") and sample.value  # 0 시계열은 센 것이 아니다
    }
    assert counted == {reason: 1.0}, "한 번만, 그 사유로 센다"
    caller = SdkPeerTransport(agent=RESEARCHER, addresses={PLANNER: ("http://planner.test",)})
    error = caller._refusal(PLANNER, A2AError(message=answer["error"]["message"]))
    assert error.code == restored
    assert marker in error.message + str(error.details)


async def test_a_misconfigured_callee_logs_error_once_per_state_change(registry_mode):
    """레지스트리가 우리 자격을 거절하면 ERROR 는 상태가 바뀔 때 한 번 — 반복은 메트릭이 센다."""
    from structlog.testing import capture_logs

    from aaestro.access.client import DecisionSource, Verdict
    from aaestro.protocols.a2a.tickets import TICKET_HEADER

    class Flipping:
        allowed: DecisionSource | None = None

        async def verify_ticket(self, ticket):
            if self.allowed is not None:
                return Verdict(RESEARCHER, True, "declaration", self.allowed)
            return Verdict(None, False, "rejected", DecisionSource.UNREACHABLE, rejected=True)

    metrics = Metrics()
    app = build_a2a_app(manifest(PLANNER), invoke, metrics=metrics)
    registry = Flipping()
    app.state.guard.verifier = registry

    async def send() -> None:
        await _post(app, "SendStreamingMessage", _new_task(), {TICKET_HEADER: "t"})

    def errors(logs) -> int:
        return sum(entry["log_level"] == "error" for entry in logs)

    with capture_logs() as logs:
        for _ in range(3):
            await send()
    assert errors(logs) == 1
    assert _refusals(metrics, "misconfigured") == 3.0

    async def admitted_then_refused(source: DecisionSource) -> int:
        registry.allowed = source
        with capture_logs():
            await send()
        registry.allowed = None
        with capture_logs() as logs:
            await send()
            await send()
        return errors(logs)

    assert await admitted_then_refused(DecisionSource.CACHE) == 0, (
        "캐시 적중은 자격의 증거가 아니다"
    )
    assert await admitted_then_refused(DecisionSource.FRESH) == 1, (
        "새로 확인된 뒤의 거절은 다시 알린다"
    )


def _guard(mode: str, verdict=None):
    from aaestro.protocols.a2a.allowlist import Allowlist
    from aaestro.protocols.a2a.client import A2AServer
    from aaestro.protocols.a2a.server import InboundGuard

    class Registry:
        async def verify_ticket(self, ticket):
            return verdict

    allowlist = Allowlist(
        edges=frozenset({Edge(caller=RESEARCHER, callee=PLANNER)}), secret=b"secret"
    )
    return InboundGuard(
        server=A2AServer(agent=PLANNER, allowlist=allowlist),
        verifier=Registry() if mode == "registry" else None,
    )


def _verdicts():
    from aaestro.access.client import DecisionSource, Verdict

    return {
        "denied": Verdict(None, False, "declaration", DecisionSource.FRESH),
        "undecidable": Verdict(None, False, "unreachable", DecisionSource.UNREACHABLE),
        "misconfigured": Verdict(None, False, "rejected", DecisionSource.UNREACHABLE, True),
        "mismatch": Verdict(RESEARCHER, True, "declaration", DecisionSource.FRESH),
    }


@pytest.mark.parametrize(
    ("mode", "case", "headers"),
    [
        ("registry", "denied", {"t": "ticket"}),
        ("registry", "denied", {}),  # 표 없음
        ("registry", "denied", {"t": "x" * 100_000}),  # 상한을 넘는 표
        ("registry", "undecidable", {"t": "ticket"}),
        ("registry", "misconfigured", {"t": "ticket"}),
        ("registry", "mismatch", {"t": "ticket"}),
        ("token", "denied", {}),  # token 없음
        ("token", "denied", {"token": "forged"}),  # 선언되지 않은 호출자
    ],
)
async def test_an_inbound_refusal_error_carries_no_claimed_caller(mode, case, headers):
    """수신 거절의 에러 객체 자체에 확인되지 않은 이름이 없다 — 출구가 늘어도 새지 않는다 (#773)."""
    from aaestro.core.errors import AaestroError
    from aaestro.protocols.a2a.sdk import CALLER_HEADER, TOKEN_HEADER
    from aaestro.protocols.a2a.tickets import TICKET_HEADER

    guard = _guard(mode, _verdicts()[case])
    sent = {CALLER_HEADER: FORGED}
    if "t" in headers:
        sent[TICKET_HEADER] = headers["t"]
    if "token" in headers:
        sent[TOKEN_HEADER] = headers["token"]

    with pytest.raises(AaestroError) as raised:
        await guard.admit(sent)

    error = raised.value
    assert FORGED not in f"{error} {error.message} {error.details} {error.agent}"


def test_a_token_mismatch_from_a_declared_name_carries_no_claimed_caller():
    """선언된 이름이라도 token 이 틀리면 그 이름은 확인되지 않은 주장이다."""
    from aaestro.core.errors import AaestroError
    from aaestro.protocols.a2a.sdk import CALLER_HEADER, TOKEN_HEADER

    guard = _guard("token")

    with pytest.raises(AaestroError) as raised:
        guard.check_task({CALLER_HEADER: RESEARCHER, TOKEN_HEADER: "forged"}, None)  # type: ignore[arg-type]

    error = raised.value
    assert RESEARCHER not in f"{error} {error.message} {error.details} {error.agent}"


async def test_a_caller_mismatch_names_the_ticket_owner_not_the_claim(caplog):
    """이름 불일치 거절의 진단은 레지스트리가 확인한 표의 주인이다 — 헤더의 이름이 아니다."""
    from structlog.testing import capture_logs

    from aaestro.core.errors import AaestroError
    from aaestro.protocols.a2a.sdk import CALLER_HEADER
    from aaestro.protocols.a2a.tickets import TICKET_HEADER

    guard = _guard("registry", _verdicts()["mismatch"])

    with capture_logs() as logs, pytest.raises(AaestroError) as raised:
        await guard.admit({CALLER_HEADER: FORGED, TICKET_HEADER: "ticket"})

    assert raised.value.details["ticket_agent"] == RESEARCHER
    [entry] = [e for e in logs if e.get("ticket_agent") == RESEARCHER]
    assert FORGED not in str(entry)


def test_a_result_with_a_lone_surrogate_is_replaced_not_revived():
    from a2a.types import a2a_pb2 as pb

    from aaestro.core.agent import TaskResult
    from aaestro.protocols.a2a.sdk import read_output
    from aaestro.protocols.a2a.server import encode_result
    from tests.fixtures.builders import make_task

    result = TaskResult.completed(make_task(), output={"a": "\ud800 한"})

    part = pb.Part(text=encode_result(result))  # 인코딩이 터지지 않는다
    revived = read_output(pb.Task(artifacts=[pb.Artifact(parts=[part])]))
    revived["a"].encode()  # 호출자 쪽에도 surrogate 가 없다
    assert "한" in revived["a"]


async def _call_raising_route(app, err: Exception, called: str, template: str):
    import httpx
    from structlog.testing import capture_logs

    async def boom() -> None:
        raise err

    app.add_api_route(template, boom)
    # 앱이 예외를 다시 올리면 여기서 터진다 — 서버 (uvicorn) 가 traceback 을 남기는 경로다 (#980)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=True)
    with capture_logs() as logs:
        async with httpx.AsyncClient(transport=transport, base_url="http://agent.test") as http:
            response = await http.get(called)
    return response, [line for line in logs if line["log_level"] == "error"]


async def test_an_uncaught_exception_outside_the_sdk_becomes_internal_001(injected, caplog):
    """#866 — SDK 밖 (카드 라우트 · 미들웨어) 의 예외는 typed 500 + 라우트 템플릿 ERROR 다.

    JSON-RPC 요청 안의 예외는 SDK 가 먼저 -32603 으로 답한다 (그 계약은 그대로다).
    """
    app = build_a2a_app(manifest(PLANNER), invoke)

    response, errors = await _call_raising_route(
        app, RuntimeError("secret-value"), "/boom/caller-value", "/boom/{item}"
    )

    assert response.status_code == 500
    body = response.json()
    assert body["code"] == ErrorCode.INTERNAL_001
    assert body["agent"] == PLANNER
    assert body["details"] == {"cause": "RuntimeError"}
    assert "secret-value" not in response.text
    assert len(errors) == 1
    assert errors[0]["path"] == "/boom/{item}"
    assert errors[0]["agent"] == PLANNER
    assert "exc_info" not in errors[0]
    assert "secret-value" not in str(errors[0])
    assert "secret-value" not in caplog.text
    assert "Traceback" not in caplog.text


async def test_a_caller_hang_up_outside_the_sdk_is_not_an_error(injected):
    """ASGI 로 직접 부른다 — httpx 전송은 응답 없이 끝난 앱을 실패로 보지만 uvicorn 은 아니다."""
    from starlette.requests import ClientDisconnect
    from structlog.testing import capture_logs

    async def boom() -> None:
        raise ClientDisconnect

    app = build_a2a_app(manifest(PLANNER), invoke)
    app.add_api_route("/boom", boom)
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.4"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/boom",
        "raw_path": b"/boom",
        "root_path": "",
        "query_string": b"",
        "headers": [(b"host", b"agent.test")],
        "client": ("127.0.0.1", 1),
        "server": ("agent.test", 80),
    }

    async def receive():
        return {"type": "http.disconnect"}

    async def send(_message):
        return

    with capture_logs() as logs:
        await app(scope, receive, send)  # 앱 밖으로 올라가면 여기서 터진다

    assert [line for line in logs if line["log_level"] == "error"] == []


def _failing_lifespan(failing: str, closed: list[str], started: Any) -> Any:
    """``failing`` 단계 (watcher · verifier · delivery) 만 정리에 실패하는 lifespan."""
    import asyncio

    from aaestro.agentd.a2a_server import _following

    class Verifier:
        async def watch(self) -> None:
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                if failing == "watcher":
                    raise RuntimeError("watch cleanup failed") from None
                raise

        async def aclose(self) -> None:
            closed.append("verifier")
            if failing == "verifier":
                raise RuntimeError("close failed")

    class Delivery:
        async def aclose(self) -> None:
            closed.append("delivery")
            if failing == "delivery":
                raise RuntimeError("close failed")

    return _following(Verifier(), Delivery(), agent=PLANNER)


@pytest.mark.parametrize("failing", ["watcher", "verifier", "delivery"])
async def test_lifespan_cleanup_error_does_not_hide_the_body_error(failing, monkeypatch):
    """정리 단계 하나가 실패해도 본문의 예외가 올라오고 나머지 닫기가 돈다 (#813)."""
    import asyncio

    import structlog
    from structlog.testing import capture_logs

    from aaestro.agentd import a2a_server

    monkeypatch.setattr(a2a_server, "log", structlog.get_logger("test"))
    closed: list[str] = []
    started = asyncio.Event()

    with capture_logs() as logs, pytest.raises(ValueError, match="body failed"):
        async with _failing_lifespan(failing, closed, started)(None):
            await started.wait()
            raise ValueError("body failed")

    assert closed == ["verifier", "delivery"]
    [warning] = [e for e in logs if e["event"] == "a2a server cleanup step failed"]
    assert warning["log_level"] == "warning"
    assert warning["step"] == failing
    assert warning["exception_type"] == "RuntimeError"
    assert warning["agent"] == PLANNER


async def test_lifespan_cleanup_error_after_a_clean_body_ends_quietly(monkeypatch):
    """본문이 정상 종료했으면 정리 실패는 WARN 으로 끝난다 — 서버 종료를 실패시키지 않는다."""
    import asyncio

    import structlog
    from structlog.testing import capture_logs

    from aaestro.agentd import a2a_server

    monkeypatch.setattr(a2a_server, "log", structlog.get_logger("test"))
    closed: list[str] = []
    started = asyncio.Event()

    with capture_logs() as logs:
        async with _failing_lifespan("verifier", closed, started)(None):
            await started.wait()

    assert closed == ["verifier", "delivery"]
    assert [e["step"] for e in logs if e["event"] == "a2a server cleanup step failed"] == [
        "verifier"
    ]


@pytest.mark.parametrize("cut", ["watcher", "verifier", "delivery"])
async def test_lifespan_keeps_an_outer_cancel_when_a_cut_step_fails(cut):
    """정리 단계가 바깥 취소로 잘려 일반 예외로 끝나도 나머지 단계 뒤에 취소가 올라온다."""
    import asyncio

    from aaestro.agentd.a2a_server import _following

    started, cleaning = asyncio.Event(), asyncio.Event()
    closed: list[str] = []

    async def cut_short(step: str) -> None:
        if step != cut:
            return
        cleaning.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            raise RuntimeError("cleanup interrupted") from None

    class Verifier:
        async def watch(self) -> None:
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                await cut_short("watcher")
                raise

        async def aclose(self) -> None:
            closed.append("verifier")
            await cut_short("verifier")

    class Delivery:
        async def aclose(self) -> None:
            closed.append("delivery")
            await cut_short("delivery")

    async def serve() -> None:
        async with _following(Verifier(), Delivery(), agent=PLANNER)(None):
            await started.wait()

    serving = asyncio.create_task(serve())
    await cleaning.wait()
    serving.cancel()

    with pytest.raises(asyncio.CancelledError):
        await serving
    assert closed == ["verifier", "delivery"]


# --- 표시 이름 (#1134) ------------------------------------------------------------


def _named(name: str, display_name: str | None) -> AgentManifest:
    declared = manifest(name)
    metadata = declared.metadata.model_copy(update={"display_name": display_name})
    return declared.model_copy(update={"metadata": metadata})


async def _served_cards(declared: AgentManifest) -> tuple[str, dict[str, Any]]:
    """Control ``/v1/card`` 의 본문 바이트와 A2A 포트 well-known 카드."""
    import httpx
    from fastapi.testclient import TestClient

    from aaestro.agentd.__main__ import build_app
    from aaestro.agentd.echo import EchoExecutor

    control = TestClient(build_app(declared, EchoExecutor(), token="t")).get(
        "/v1/card", headers={"authorization": "Bearer t"}
    )
    app = build_a2a_app(declared, invoke)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://agent.test"
    ) as http:
        peer = (await http.get("/.well-known/agent-card.json")).json()
    return control.text, peer


async def test_both_cards_carry_the_display_name(injected):
    control, peer = await _served_cards(_named(RESEARCHER, "Research Lead"))

    body = json.loads(control)
    assert (body["name"], body["display_name"]) == (RESEARCHER, "Research Lead")
    assert peer["name"] == "Research Lead"


async def test_cards_without_a_display_name_are_unchanged(injected):
    """표시 이름이 없으면 Control 카드에 키가 아예 없고 A2A 카드 name 은 키다."""
    from aaestro.protocols.a2a.card import build_card

    declared = _named(RESEARCHER, None)
    control, peer = await _served_cards(declared)

    assert "display_name" not in control
    assert json.loads(control) == {
        "name": RESEARCHER,
        "version": declared.metadata.version,
        "description": declared.metadata.description or "",
        "capabilities": {"streaming": True, "push_notifications": False},
        "skills": [],
    }
    assert "display_name" not in build_card(declared).model_dump_json()
    assert peer["name"] == RESEARCHER
