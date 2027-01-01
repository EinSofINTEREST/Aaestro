"""Direct tasks through the control plane (#396).

`POST /v1/agents/{name}/invoke` · `/stream` 과 `direct-` run 의 steer — control plane → runtime →
실제 `ControlClient` → (전송 대역) 에이전트까지. 에이전트가 무엇을 받았는지는 전송에서 본다.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx
import pytest
from structlog.testing import capture_logs

from aaestro.access.registry import AccessRegistry
from aaestro.access.store import InMemoryAccessStore
from aaestro.catalog import Catalog
from aaestro.core.agent import DIRECT_RUN_PREFIX, TaskResult, TaskStatus
from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.core.events import CompactionEvent, DoneEvent, TokenEvent
from aaestro.orchestrator.control import RUN_HEADER, TASK_HEADER, create_app
from aaestro.orchestrator.runs import RunService
from aaestro.orchestrator.runstore import InMemoryRunStore, RunRecord
from aaestro.orchestrator.submit import RunSubmitter
from aaestro.runtime.control import BROKEN_EVENT, BROKEN_RESULT, ControlClient
from aaestro.runtime.direct import DirectDispatcher
from tests.fixtures.access import PEER, STEWARD, access_workspace
from tests.fixtures.keys import ECHO
from tests.fixtures.waiting import reached, until

CONTROL = "control-token"
ENFORCER = "enforcer-token"


def frame(event) -> bytes:
    return f"data: {event.model_dump_json()}\n\n".encode()


class Agent:
    """에이전트 Control API 의 전송 대역 — 받은 요청을 남기고, 스트림은 놓아 줄 때까지 붙잡는다."""

    def __init__(
        self,
        *,
        steer_status: int = 202,
        stream_status: int = 200,
        frames: list[bytes | Exception] | None = None,
        invoke_raw: bytes | None = None,
        close_error: Exception | None = None,
        cancel_status: int = 200,
        hold_invoke: bool = False,
        cancel_error: Exception | None = None,
    ) -> None:
        self.cancel_error = cancel_error
        """있으면 취소 요청의 전송이 이것을 던진다 — 레플리카 소실 · timeout 을 흉내 낸다."""
        self.cancel_status = cancel_status
        self.hold_invoke = hold_invoke
        """참이면 invoke 가 gate 를 기다린다 — 진행 중 invoke 를 흉내 낸다."""
        self.canceled = asyncio.Event()
        self.invoking = asyncio.Event()
        self.close_error = close_error
        """있으면 스트림 본문을 닫을 때 이것을 던진다 — 연결 닫기 실패를 흉내 낸다."""
        self.frames = frames
        """있으면 스트림이 이 바이트를 그대로 보낸다 — 계약 밖 응답을 흉내 낸다."""
        self.invoke_raw = invoke_raw
        self.requests: list[tuple[str, object]] = []
        self.gate = asyncio.Event()
        self.streaming = asyncio.Event()
        self.steer_status = steer_status
        self.stream_status = stream_status

    def bodies(self, path: str) -> list:
        return [body for seen, body in self.requests if seen.startswith(path)]

    async def handle(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        path = request.url.path
        self.requests.append((path, body))
        if path == "/v1/invoke" and self.invoke_raw is not None:
            return httpx.Response(200, content=self.invoke_raw)
        if path == "/v1/invoke":
            if self.hold_invoke:
                self.invoking.set()
                await self.gate.wait()
            result = TaskResult(
                task_id="agent-chose-this", status=self._ended(), output={ECHO: True}
            )
            return httpx.Response(200, json=result.model_dump(mode="json"))
        if path == "/v1/stream":
            if self.stream_status != 200:
                return httpx.Response(self.stream_status)
            if self.close_error is not None:
                return httpx.Response(200, stream=FailingClose(self._scripted(), self.close_error))
            if self.frames is not None:
                return httpx.Response(200, content=self._scripted())
            return httpx.Response(200, content=self._sse(body["task_id"]))
        if path.startswith("/v1/cancel/"):
            if self.cancel_error is not None:
                raise self.cancel_error
            if self.cancel_status == 200:
                # agentd 처럼 실행을 끊는다 — 진행 중 invoke · stream 이 canceled 로 끝난다
                self.canceled.set()
                self.gate.set()
            return httpx.Response(self.cancel_status, json={"status": "canceled"})
        if path.startswith("/v1/steer/"):
            if self.steer_status == 404:
                # agentd 의 steer 거절 본문 — 코드만 믿는다 (STEER_REFUSALS)
                return httpx.Response(404, json={"code": "NF_001", "message": "x"})
            return httpx.Response(self.steer_status, json={"status": "queued"})
        return httpx.Response(404)

    async def _sse(self, task_id: str):
        yield frame(TokenEvent(task_id=task_id, text="hi"))
        self.streaming.set()
        await self.gate.wait()
        yield frame(DoneEvent(task_id=task_id, status=self._ended()))

    def _ended(self) -> TaskStatus:
        return TaskStatus.CANCELED if self.canceled.is_set() else TaskStatus.COMPLETED

    async def _scripted(self):
        for chunk in self.frames or []:
            if isinstance(chunk, Exception):
                raise chunk
            yield chunk

    def client(self, name: str = "planner") -> ControlClient:
        transport = httpx.MockTransport(self.handle)
        return ControlClient(
            "http://agent", agent=name, client=httpx.AsyncClient(transport=transport)
        )


class FailingClose(httpx.AsyncByteStream):
    """응답 본문 — 닫을 때 던진다 (httpx 가 응답을 닫으며 부르는 자리)."""

    def __init__(self, chunks, error: Exception) -> None:
        self._chunks = chunks
        self._error = error

    async def __aiter__(self):
        async for chunk in self._chunks:
            yield chunk

    async def aclose(self) -> None:
        raise self._error


class Launcher:
    """launcher 대역 — 이름별 레플리카를 round-robin 으로 고른다 (`AgentLauncher.route` 처럼)."""

    def __init__(self, **replicas: list[ControlClient]) -> None:
        self._replicas = replicas
        self.routed: list[str] = []

    def replicas_of(self, agent, *, deployment=None):
        return list(self._replicas.get(agent, []))

    def route(self, agent, *, deployment=None):
        self.routed.append(agent)
        replicas = self._replicas[agent]
        replicas.append(replicas.pop(0))
        return replicas[-1]


def _spy(name: str):
    def method(self, *args, **kwargs):
        self.calls.append(name)
        return getattr(InMemoryRunStore, name)(self, *args, **kwargs)

    return method


class SpyStore(InMemoryRunStore):
    """run 저장소 대역 — 쓰기와 조회를 센다. direct 태스크는 여기에 닿지 않아야 한다."""

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[str] = []

    upsert = _spy("upsert")
    create = _spy("create")
    claim = _spy("claim")
    renew = _spy("renew")
    release = _spy("release")
    request_drain = _spy("request_drain")
    get = _spy("get")


def api_for(app, token: str | None = None) -> httpx.AsyncClient:
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://cp", headers=headers
    )


def parsed_frames(text: str) -> list[dict]:
    return [json.loads(line[len("data: ") :]) for line in text.splitlines() if line]


@pytest.fixture
def agent() -> Agent:
    return Agent()


@pytest.fixture
def dispatcher(agent) -> DirectDispatcher:
    return DirectDispatcher(Launcher(planner=[agent.client()]))


async def test_invoke_sends_a_direct_task_and_returns_the_issued_ids(agent, dispatcher):
    async with api_for(create_app(InMemoryRunStore(), direct=dispatcher)) as api:
        response = await api.post("/v1/agents/planner/invoke", json={"input": {"q": "hi"}})

    assert response.status_code == 200
    body = response.json()
    [sent] = agent.bodies("/v1/invoke")
    assert sent["run_id"].startswith(DIRECT_RUN_PREFIX)
    assert sent["node_id"] is None
    assert sent["trace"]["graph"] is None
    assert sent["input"] == {"q": "hi"}
    # 에이전트가 돌려준 id 가 아니라 control plane 이 발급한 id
    assert (body["run_id"], body["task_id"], body["agent"]) == (
        sent["run_id"],
        sent["task_id"],
        "planner",
    )
    assert body["status"] == "completed"
    assert body["output"] == {ECHO: True}


async def test_the_config_subset_reaches_the_agent(agent, dispatcher):
    config = {"timeout_s": 30, "max_turns": 4, "locale": "ko"}

    async with api_for(create_app(InMemoryRunStore(), direct=dispatcher)) as api:
        response = await api.post("/v1/agents/planner/invoke", json={"input": {}, "config": config})

    assert response.status_code == 200
    [sent] = agent.bodies("/v1/invoke")
    assert sent["config"]["timeout_s"] == 30
    assert sent["config"]["max_turns"] == 4
    assert sent["config"]["locale"] == "ko"
    assert sent["config"]["model"] is None


@pytest.mark.parametrize(
    "body",
    [
        {},
        ["hi"],
        {"input": "hi"},
        {"input": {}, "task_id": "mine"},
        {"input": {}, "run_id": "direct-mine"},
        {"input": {}, "node_id": "planner"},
        {"input": {}, "trace": {"trace_id": "t"}},
        {"input": {}, "caller": PEER},
        {"input": {}, "decision": {"question": "triage.needs_research"}},
        {"input": {}, "config": {"model": {"provider": "anthropic", "name": "x"}}},
        {"input": {}, "config": {"tool_timeout_s": 5}},
        {"input": {}, "config": {"timeout_s": 0}},
        {"input": {}, "config": {"timeout_s": "30"}},
        {"input": {}, "config": {"max_turns": -1}},
        {"input": {}, "config": {"max_turns": True}},
    ],
)
@pytest.mark.parametrize("route", ["invoke", "stream"])
async def test_a_body_outside_the_contract_is_val_002_and_nothing_is_sent(
    agent, dispatcher, body, route
):
    async with api_for(create_app(InMemoryRunStore(), direct=dispatcher)) as api:
        response = await api.post(f"/v1/agents/planner/{route}", json=body)

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "VAL_002"
    assert agent.requests == []


@pytest.mark.parametrize("route", ["invoke", "stream"])
async def test_a_malformed_agent_name_is_val_002(agent, dispatcher, route):
    async with api_for(create_app(InMemoryRunStore(), direct=dispatcher)) as api:
        response = await api.post(f"/v1/agents/Bad_Name/{route}", json={"input": {}})

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "VAL_002"
    assert "Bad_Name" not in response.text


@pytest.mark.parametrize("route", ["invoke", "stream"])
async def test_an_agent_that_is_not_deployed_is_nf_001(dispatcher, route):
    async with api_for(create_app(InMemoryRunStore(), direct=dispatcher)) as api:
        response = await api.post(f"/v1/agents/writer/{route}", json={"input": {}})

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "NF_001"
    assert response.json()["error"]["message"] == "agent is not deployed"


async def test_no_ready_replica_keeps_rt_009():
    launcher = Launcher(planner=[Agent().client()])

    def unroutable(_agent, **_):
        raise AaestroError(
            category=ErrorCategory.RUNTIME, code=ErrorCode.RT_009, message="x", retryable=True
        )

    launcher.route = unroutable  # type: ignore[method-assign]
    app = create_app(InMemoryRunStore(), direct=DirectDispatcher(launcher))

    async with api_for(app) as api:
        response = await api.post("/v1/agents/planner/invoke", json={"input": {}})

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "RT_009"
    assert response.json()["error"]["retryable"] is True


async def test_without_a_dispatcher_the_routes_do_not_exist():
    async with api_for(create_app(InMemoryRunStore())) as api:
        response = await api.post("/v1/agents/planner/invoke", json={"input": {}})

    assert response.status_code == 404
    assert "error" not in response.json()  # 라우트 부재의 404 는 코드가 없다


async def test_stream_relays_events_and_announces_ids_in_headers(agent, dispatcher):
    agent.gate.set()

    async with api_for(create_app(InMemoryRunStore(), direct=dispatcher)) as api:
        response = await api.post("/v1/agents/planner/stream", json={"input": {}})

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    [sent] = agent.bodies("/v1/stream")
    assert response.headers[RUN_HEADER] == sent["run_id"]
    assert response.headers[TASK_HEADER] == sent["task_id"]
    assert sent["node_id"] is None and sent["trace"]["graph"] is None
    events = parsed_frames(response.text)
    assert [event["type"] for event in events] == ["token", "done"]
    assert {event["task_id"] for event in events} == {sent["task_id"]}
    assert dispatcher.inflight == {}


async def test_stream_relays_a_compaction_event_unchanged():
    """컴팩션 이벤트 (#1219) 가 runtime · direct 중계 · control plane 프레임을 그대로 지난다."""
    compaction = CompactionEvent(
        task_id="t", stage="summarize", trigger="threshold", turn=3, tokens_before=9, tokens_after=2
    )
    agent = Agent(
        frames=[
            frame(compaction),
            frame(DoneEvent(task_id="t")),
        ]
    )
    dispatcher = DirectDispatcher(Launcher(planner=[agent.client()]))

    async with api_for(create_app(InMemoryRunStore(), direct=dispatcher)) as api:
        response = await api.post("/v1/agents/planner/stream", json={"input": {}})

    events = parsed_frames(response.text)
    assert [event["type"] for event in events] == ["compaction", "done"]
    relayed = {k: v for k, v in events[0].items() if k not in ("task_id", "emitted_at")}
    assert relayed == {
        k: v
        for k, v in compaction.model_dump(mode="json").items()
        if k not in ("task_id", "emitted_at")
    }


async def test_an_agent_refusal_at_stream_start_ends_with_one_error_frame():
    agent = Agent(stream_status=503)
    dispatcher = DirectDispatcher(Launcher(planner=[agent.client()]))

    async with api_for(create_app(InMemoryRunStore(), direct=dispatcher)) as api:
        response = await api.post("/v1/agents/planner/stream", json={"input": {}})

    # 헤더가 이미 나갔다 — 실패는 상태 코드가 아니라 종료 이벤트다
    assert response.status_code == 200
    [event] = parsed_frames(response.text)
    assert event["type"] == "error"
    assert event["error"]["code"] == "RT_002"
    assert event["task_id"] == response.headers[TASK_HEADER]


async def test_direct_tasks_never_touch_the_run_store(agent):
    store = SpyStore()
    store.upsert(RunRecord(run_id="run-1", graph="g", mode="mission", status="running"))
    store.calls.clear()
    before = store.list()
    dispatcher = DirectDispatcher(Launcher(planner=[agent.client()]))
    runs = RunService(
        catalog=None,  # type: ignore[arg-type]
        deployments=None,  # type: ignore[arg-type]
        submitter=RunSubmitter(runtime=None),  # type: ignore[arg-type]
        store=store,
    )
    app = create_app(store, runs=runs, direct=dispatcher)

    async with api_for(app) as api:
        await api.post("/v1/agents/planner/invoke", json={"input": {}})
        streaming = asyncio.create_task(api.post("/v1/agents/planner/stream", json={"input": {}}))
        await until(lambda: bool(dispatcher.inflight))
        [run_id] = dispatcher.inflight
        steered = await api.post(f"/v1/runs/{run_id}/steer", json={"text": "go"})
        agent.gate.set()
        await streaming

    assert steered.status_code == 202
    # invoke · stream 은 저장소를 보지 않는다 — steer 의 조회뿐이다: run 라우트의 범위 검사 (감사
    # 줄의 제출 주체, #1080) 와 그래프 run 인지 보려는 라우트의 조회
    assert store.calls == ["get", "get"]
    assert store.list() == before


async def test_steering_a_graph_run_named_direct_goes_to_the_graph_path(agent, dispatcher):
    store = InMemoryRunStore()
    store.upsert(RunRecord(run_id="direct-analysis", graph="g", mode="mission", status="running"))
    steered_ids: list[str] = []

    class Runs:
        feedback = None

        async def steer(self, run_id, text, *, by, node, steer_id=None):
            steered_ids.append(run_id)  # 반환 없음 = 런타임이 전달하지 못함 (501) — 경로 표식

    app = create_app(store, runs=Runs(), direct=dispatcher)  # type: ignore[arg-type]

    async with api_for(app) as api:
        response = await api.post("/v1/runs/direct-analysis/steer", json={"text": "go"})

    assert steered_ids == ["direct-analysis"]
    assert response.status_code == 501
    assert agent.bodies("/v1/steer/") == []


async def test_a_direct_stream_is_steered_on_the_replica_that_took_it():
    first, second = Agent(), Agent()
    launcher = Launcher(planner=[first.client(), second.client()])
    dispatcher = DirectDispatcher(launcher)

    async with api_for(create_app(InMemoryRunStore(), direct=dispatcher)) as api:
        streaming = asyncio.create_task(api.post("/v1/agents/planner/stream", json={"input": {}}))
        await until(lambda: first.streaming.is_set() or second.streaming.is_set())
        took, other = (first, second) if first.streaming.is_set() else (second, first)
        run_id = took.bodies("/v1/stream")[0]["run_id"]
        response = await api.post(
            f"/v1/runs/{run_id}/steer", json={"text": "look at 2024", "by": "alice"}
        )
        took.gate.set()
        streamed = await streaming

    assert response.status_code == 202
    task_id = streamed.headers[TASK_HEADER]
    assert response.json() == {
        "run_id": run_id,
        "node": None,
        "task_id": task_id,
        "agent": "planner",
        "steer_id": response.json()["steer_id"],
        "status": "queued",
    }
    # 응답의 steer_id 가 agentd 본문의 id 다 — 레코드 조회의 키
    assert took.bodies("/v1/steer/") == [
        {"text": "look at 2024", "by": "alice", "id": response.json()["steer_id"]}
    ]
    assert [path for path, _ in took.requests if path.startswith("/v1/steer/")] == [
        f"/v1/steer/{task_id}"
    ]
    assert other.bodies("/v1/steer/") == []
    assert launcher.routed == ["planner"]  # steer 는 다시 라우팅하지 않는다


async def test_steering_a_finished_or_unknown_direct_run_is_nf_001(agent, dispatcher):
    agent.gate.set()

    async with api_for(create_app(InMemoryRunStore(), direct=dispatcher)) as api:
        streamed = await api.post("/v1/agents/planner/stream", json={"input": {}})
        finished = await api.post(
            f"/v1/runs/{streamed.headers[RUN_HEADER]}/steer", json={"text": "go"}
        )
        unknown = await api.post(f"/v1/runs/{DIRECT_RUN_PREFIX}never/steer", json={"text": "go"})

    for response in (finished, unknown):
        assert response.status_code == 404
        assert response.json()["error"]["code"] == "NF_001"
    assert agent.bodies("/v1/steer/") == []


async def test_naming_a_node_for_a_direct_run_is_nf_001(agent, dispatcher):
    async with api_for(create_app(InMemoryRunStore(), direct=dispatcher)) as api:
        streaming = asyncio.create_task(api.post("/v1/agents/planner/stream", json={"input": {}}))
        await until(lambda: bool(dispatcher.inflight))
        [run_id] = dispatcher.inflight
        response = await api.post(
            f"/v1/runs/{run_id}/steer", json={"text": "go", "node": "planner"}
        )
        agent.gate.set()
        await streaming

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "NF_001"
    assert agent.bodies("/v1/steer/") == []


async def test_a_direct_steer_on_an_executor_without_steer_is_501():
    agent = Agent(steer_status=501)
    dispatcher = DirectDispatcher(Launcher(planner=[agent.client()]))

    async with api_for(create_app(InMemoryRunStore(), direct=dispatcher)) as api:
        streaming = asyncio.create_task(api.post("/v1/agents/planner/stream", json={"input": {}}))
        await until(lambda: bool(dispatcher.inflight))
        [run_id] = dispatcher.inflight
        response = await api.post(f"/v1/runs/{run_id}/steer", json={"text": "go"})
        agent.gate.set()
        await streaming

    assert response.status_code == 501
    assert "planner" in response.json()["error"]["message"]


async def test_the_agents_own_nf_001_on_a_direct_steer_keeps_its_message_and_ids():
    """호출자는 에이전트의 NF_001 (느렸을 뿐인 steer) 만 다시 보낸다 — 디스패처의 것과 구분된다."""
    agent = Agent(steer_status=404)
    dispatcher = DirectDispatcher(Launcher(planner=[agent.client()]))

    async with api_for(create_app(InMemoryRunStore(), direct=dispatcher)) as api:
        streaming = asyncio.create_task(api.post("/v1/agents/planner/stream", json={"input": {}}))
        await until(lambda: bool(dispatcher.inflight))
        [run_id] = dispatcher.inflight
        response = await api.post(f"/v1/runs/{run_id}/steer", json={"text": "go"})
        agent.gate.set()
        await streaming

    assert response.status_code == 404
    error = response.json()["error"]
    assert (error["code"], error["message"]) == ("NF_001", "task is not running on the agent")
    assert error["agent"] == "planner" and error["task_id"]


async def test_a_malformed_direct_steer_body_is_val_002(agent, dispatcher):
    async with api_for(create_app(InMemoryRunStore(), direct=dispatcher)) as api:
        response = await api.post(f"/v1/runs/{DIRECT_RUN_PREFIX}x/steer", json={"txt": "go"})

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "VAL_002"


@pytest.mark.parametrize("route", ["invoke", "stream"])
async def test_direct_routes_take_only_the_operator_token(tmp_path: Path, agent, route):
    registry = AccessRegistry(
        store=InMemoryAccessStore(),
        catalog=Catalog.under(access_workspace(tmp_path)),
        stewards=frozenset({STEWARD}),
    )
    agent.gate.set()
    app = create_app(
        InMemoryRunStore(),
        catalog=registry.catalog,
        token=CONTROL,
        access=registry,
        enforcer_token=ENFORCER,
        direct=DirectDispatcher(Launcher(planner=[agent.client()])),
    )
    identity = registry.issue_identity(STEWARD, "dep-1")
    path = f"/v1/agents/planner/{route}"

    refused = []
    for token in (identity, ENFORCER, None):
        async with api_for(app, token) as api:
            refused.append((await api.post(path, json={"input": {}})).status_code)
    async with api_for(app, CONTROL) as api:
        allowed = await api.post(path, json={"input": {}})

    assert refused == [401, 401, 401]
    assert allowed.status_code == 200
    assert len(agent.requests) == 1


async def test_a_client_that_leaves_mid_stream_clears_the_table_and_the_upstream(agent, dispatcher):
    """starlette 는 끊긴 응답의 본문 생성기를 닫지 않는다 — 응답이 닫아야 표가 비워진다."""
    from starlette.requests import ClientDisconnect

    from aaestro.core.agent import TaskConfig
    from aaestro.orchestrator.control import _RelayResponse

    task = dispatcher.prepare("planner", {}, TaskConfig())
    response = _RelayResponse(
        dispatcher.stream(task), headers={}, release=lambda: dispatcher.release(task)
    )

    async def send(message):
        if message["type"] == "http.response.body":
            raise OSError("client went away")

    async def receive():  # pragma: no cover - 2.4 경로는 읽지 않는다
        return {"type": "http.disconnect"}

    with pytest.raises(ClientDisconnect):
        await response({"type": "http", "asgi": {"spec_version": "2.4"}}, receive, send)

    assert dispatcher.inflight == {}
    assert len(agent.bodies("/v1/stream")) == 1  # 업스트림에 닿은 뒤 끊겼다


# --- 계약 밖 에이전트 응답 — 에이전트는 신뢰 경계 밖이다 -----------------------------------

LEAK = "leak-me-7f3"
TOKEN = frame(TokenEvent(task_id="t", text="hi"))
DONE = frame(DoneEvent(task_id="t"))


async def direct_stream(agent: Agent) -> tuple[httpx.Response, list[dict], list[dict]]:
    dispatcher = DirectDispatcher(Launcher(planner=[agent.client()]))
    with capture_logs() as logs:
        async with api_for(create_app(InMemoryRunStore(), direct=dispatcher)) as api:
            response = await api.post("/v1/agents/planner/stream", json={"input": {}})
    assert dispatcher.inflight == {}
    return response, parsed_frames(response.text), logs


def ended(logs: list[dict]) -> str:
    [line] = [line for line in logs if line["event"] == "direct task completed"]
    return line["status"]


@pytest.mark.parametrize(
    ("broken", "cause"),
    [
        (f"data: {{not json {LEAK}\n\n".encode(), "JSONDecodeError"),
        (
            f'data: {{"type": "mystery", "task_id": "t", "x": "{LEAK}"}}\n\n'.encode(),
            "ValidationError",
        ),
    ],
)
async def test_an_event_outside_the_contract_ends_with_one_error_frame(broken, cause):
    response, events, logs = await direct_stream(Agent(frames=[TOKEN, broken, DONE]))

    assert [event["type"] for event in events] == ["token", "error"]
    error = events[-1]["error"]
    assert (error["code"], error["category"]) == ("RT_002", "runtime")
    assert error["details"] == {"cause": cause}
    assert error["message"] == BROKEN_EVENT
    assert events[-1]["task_id"] == response.headers[TASK_HEADER]
    assert LEAK not in response.text
    assert LEAK not in str(logs)
    assert ended(logs) == "failed"


async def test_nothing_is_relayed_after_the_terminal_event():
    response, events, logs = await direct_stream(Agent(frames=[TOKEN, DONE, TOKEN, DONE]))

    assert [event["type"] for event in events] == ["token", "done"]
    assert ended(logs) == "completed"


async def test_a_failure_after_the_terminal_event_does_not_flip_the_result():
    gone = httpx.ReadError("connection reset")
    response, events, logs = await direct_stream(Agent(frames=[DONE, gone]))

    assert [event["type"] for event in events] == ["done"]
    assert ended(logs) == "completed"


async def test_a_stream_that_ends_without_a_terminal_event_gets_one_error_frame():
    response, events, logs = await direct_stream(Agent(frames=[TOKEN]))

    assert [event["type"] for event in events] == ["token", "error"]
    assert events[-1]["error"]["code"] == "RT_002"
    assert events[-1]["error"]["message"] == "agent stream ended without a terminal event"
    assert ended(logs) == "failed"


@pytest.mark.parametrize(
    ("raw", "cause"),
    [
        (f"not json {LEAK}".encode(), "JSONDecodeError"),
        (json.dumps({"status": "weird", "x": LEAK}).encode(), "ValidationError"),
    ],
)
async def test_an_invoke_result_outside_the_contract_is_a_typed_rt_002(raw, cause):
    dispatcher = DirectDispatcher(Launcher(planner=[Agent(invoke_raw=raw).client()]))

    with capture_logs() as logs:
        async with api_for(create_app(InMemoryRunStore(), direct=dispatcher)) as api:
            response = await api.post("/v1/agents/planner/invoke", json={"input": {}})

    error = response.json()["error"]
    assert (error["code"], error["details"]) == ("RT_002", {"cause": cause})
    assert error["message"] == BROKEN_RESULT
    assert LEAK not in response.text
    assert LEAK not in str(logs)
    assert ended(logs) == "failed"
    assert dispatcher.inflight == {}


@pytest.mark.parametrize(
    ("close_error", "logged"),
    [(httpx.ReadError("reset while closing"), "NET_001"), (RuntimeError("close broke"), None)],
)
async def test_a_failure_while_closing_the_agent_stream_keeps_the_terminal_event(
    close_error, logged
):
    response, events, logs = await direct_stream(
        Agent(frames=[TOKEN, DONE, TOKEN], close_error=close_error)
    )

    assert [event["type"] for event in events] == ["token", "done"]
    assert ended(logs) == "completed"
    [warning] = [line for line in logs if line["event"] == "direct task upstream close failed"]
    assert warning["log_level"] == "warning"
    assert warning.get("error_code") == logged
    assert "close broke" not in str(logs) and "reset while closing" not in str(logs)


def test_the_invoke_answer_model_refuses_keys_it_does_not_declare():
    """control plane 이 조립하는 응답 — 모르는 키는 조용히 버려지지 않고 거절된다."""
    from pydantic import ValidationError

    from aaestro.orchestrator.control import DirectInvokeResult

    fields = {"task_id": "t", "status": "completed", "run_id": "direct-x", "agent": "planner"}

    assert DirectInvokeResult.model_validate(fields).agent == "planner"
    with pytest.raises(ValidationError):
        DirectInvokeResult.model_validate({**fields, "unexpected": 1})


def carries(payload: object, needle: str) -> bool:
    """값을 직접 훑는다 — ``str(logs)`` 는 repr 이라 제어 문자가 이스케이프돼 늘 거짓이 된다."""
    if isinstance(payload, str):
        return needle in payload
    if isinstance(payload, dict):
        return any(carries(v, needle) for v in payload.values())
    if isinstance(payload, list | tuple):
        return any(carries(v, needle) for v in payload)
    return False


def refusals(logs: list[dict]) -> list[dict]:
    return [entry for entry in logs if entry["event"] == "run steer refused"]


@pytest.mark.parametrize(
    ("body", "forged"),
    [
        ({"text": "go", "by": "alice\nevent=forged"}, "alice\nevent=forged"),
        ({"text": "go", "by": "alice\x1b[2J"}, "alice\x1b[2J"),
        ({"text": "go", "by": "alice\x00"}, "alice\x00"),
        ({"text": "go", "by": ""}, None),
        ({"text": "go", "by": "a\nb", "node": "n1\nevent=FORGED"}, "n1\nevent=FORGED"),
        ({"text": "go", "by": "alice", "node": "n2\nevent=FORGED"}, "n2\nevent=FORGED"),
    ],
)
async def test_an_invalid_issuer_or_node_on_a_direct_run_is_refused_before_the_agent(
    agent, dispatcher, body, forged
):
    """direct steer 도 그래프 steer 와 같다 — 에이전트에 닿지 않고 값은 남지 않는다 (#763)."""
    async with api_for(create_app(InMemoryRunStore(), direct=dispatcher)) as api:
        streaming = asyncio.create_task(api.post("/v1/agents/planner/stream", json={"input": {}}))
        await until(agent.streaming.is_set)
        run_id = agent.bodies("/v1/stream")[0]["run_id"]
        with capture_logs() as logs:
            response = await api.post(f"/v1/runs/{run_id}/steer", json=body)
        agent.gate.set()
        await streaming

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "VAL_002"
    assert agent.bodies("/v1/steer/") == []
    refused = refusals(logs)
    assert len(refused) == 1 and "node_id" not in refused[0]
    assert ("steered_by" in refused[0]) == (body["by"] == "alice")
    assert refused[0]["run_id"] == run_id
    if forged is not None:
        assert not carries(logs, forged) and not carries(response.json(), forged)


async def test_a_malformed_direct_run_id_is_val_002_not_nf_001(agent, dispatcher):
    """형식이 맞고 진행 중이 아닌 id 만 NF_001 이다 (02 API Rules 3) — 틀린 id 는 로그에도 없다."""
    forged = f"{DIRECT_RUN_PREFIX}\nevent=FORGED"
    with capture_logs() as logs:
        async with api_for(create_app(InMemoryRunStore(), direct=dispatcher)) as api:
            response = await api.post(
                f"/v1/runs/{DIRECT_RUN_PREFIX}%0Aevent%3DFORGED/steer",
                json={"text": "go", "by": "alice"},
            )

    assert response.status_code == 400
    error = response.json()["error"]
    assert (error["code"], error["details"]) == (
        "VAL_002",
        {"field": "run_id", "reason": "unprintable_characters"},
    )
    assert agent.bodies("/v1/steer/") == []
    refused = refusals(logs)
    assert len(refused) == 1 and "run_id" not in refused[0]
    assert not carries(logs, forged) and not carries(response.json(), forged)


# --- 취소: `POST /v1/runs/{run_id}/cancel` (#750) ------------------------------------------


def cancel_refusals(logs: list[dict]) -> list[dict]:
    return [entry for entry in logs if entry["event"] == "run cancel refused"]


async def test_a_direct_stream_is_cancelled_on_the_replica_that_took_it():
    first, second = Agent(), Agent()
    launcher = Launcher(planner=[first.client(), second.client()])
    dispatcher = DirectDispatcher(launcher)

    async with api_for(create_app(InMemoryRunStore(), direct=dispatcher)) as api:
        streaming = asyncio.create_task(api.post("/v1/agents/planner/stream", json={"input": {}}))
        await until(lambda: first.streaming.is_set() or second.streaming.is_set())
        took, other = (first, second) if first.streaming.is_set() else (second, first)
        run_id = took.bodies("/v1/stream")[0]["run_id"]
        with capture_logs() as logs:
            response = await api.post(f"/v1/runs/{run_id}/cancel")
        streamed = await asyncio.wait_for(streaming, 5)  # 취소가 닿지 않으면 멈추지 않고 실패

    assert response.status_code == 202
    task_id = streamed.headers[TASK_HEADER]
    assert streamed.headers[RUN_HEADER] == run_id
    assert response.json() == {
        "run_id": run_id,
        "task_id": task_id,
        "agent": "planner",
        "status": "cancel_requested",
    }
    last = parsed_frames(streamed.text)[-1]
    assert (last["type"], last["status"]) == ("done", "canceled")
    assert [path for path, _ in took.requests if path.startswith("/v1/cancel/")] == [
        f"/v1/cancel/{task_id}"
    ]
    assert other.bodies("/v1/cancel/") == []
    assert launcher.routed == ["planner"]  # 취소는 다시 라우팅하지 않는다
    [forwarded] = [entry for entry in logs if entry["event"] == "cancel forwarded to agent"]
    assert forwarded["task_id"] == task_id and forwarded["graph"] == "direct"
    assert dispatcher.inflight == {}  # 표는 stream 의 finally 가 비운다


async def test_a_direct_invoke_cancelled_mid_flight_answers_canceled():
    agent = Agent(hold_invoke=True)
    dispatcher = DirectDispatcher(Launcher(planner=[agent.client()]))

    async with api_for(create_app(InMemoryRunStore(), direct=dispatcher)) as api:
        invoking = asyncio.create_task(api.post("/v1/agents/planner/invoke", json={"input": {}}))
        await until(agent.invoking.is_set)
        [run_id] = dispatcher.inflight
        cancelled = await api.post(f"/v1/runs/{run_id}/cancel")
        assert run_id in dispatcher.inflight  # 접수가 표를 비우지 않는다 — invoke 가 비운다
        invoked = await asyncio.wait_for(invoking, 5)

    assert cancelled.status_code == 202
    assert (invoked.status_code, invoked.json()["status"]) == (200, "canceled")
    assert invoked.json()["run_id"] == run_id
    assert dispatcher.inflight == {}


async def test_cancelling_a_finished_or_unknown_direct_run_is_nf_001(agent, dispatcher):
    agent.gate.set()

    async with api_for(create_app(InMemoryRunStore(), direct=dispatcher)) as api:
        streamed = await api.post("/v1/agents/planner/stream", json={"input": {}})
        finished = await api.post(f"/v1/runs/{streamed.headers[RUN_HEADER]}/cancel")
        unknown = await api.post(f"/v1/runs/{DIRECT_RUN_PREFIX}never/cancel")

    for response in (finished, unknown):
        assert response.status_code == 404
        error = response.json()["error"]
        assert (error["code"], error["message"]) == ("NF_001", "direct task is not in flight")
    assert agent.bodies("/v1/cancel/") == []
    assert f"{DIRECT_RUN_PREFIX}never" not in unknown.text


async def test_steer_of_an_unknown_direct_run_does_not_echo_run_id_or_node(agent, dispatcher):
    async with api_for(create_app(InMemoryRunStore(), direct=dispatcher)) as api:
        response = await api.post(
            f"/v1/runs/{DIRECT_RUN_PREFIX}never/steer", json={"text": "go", "node": "nodeZ"}
        )

    assert response.status_code == 404
    assert f"{DIRECT_RUN_PREFIX}never" not in response.text and "nodeZ" not in response.text


async def test_steer_through_the_dispatcher_of_an_unknown_run_does_not_echo_run_id(
    agent, dispatcher
):
    async with api_for(create_app(InMemoryRunStore(), direct=dispatcher)) as api:
        response = await api.post(f"/v1/runs/{DIRECT_RUN_PREFIX}never/steer", json={"text": "go"})

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "NF_001"
    assert f"{DIRECT_RUN_PREFIX}never" not in response.text


async def test_cancel_without_a_direct_dispatcher_is_nf_001():
    async with api_for(create_app(InMemoryRunStore())) as api:
        response = await api.post(f"/v1/runs/{DIRECT_RUN_PREFIX}x/cancel")

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "NF_001"


async def test_cancelling_a_graph_run_is_501_and_logged(agent, dispatcher):
    store = InMemoryRunStore()
    # 접두사가 direct- 여도 기록이 있으면 그래프 run 이다 (#763 과 같은 순서)
    store.upsert(RunRecord(run_id="direct-analysis", graph="g", mode="mission", status="running"))
    store.upsert(RunRecord(run_id="run-1", graph="g", mode="mission", status="running"))

    async with api_for(create_app(store, direct=dispatcher)) as api:
        with capture_logs() as logs:
            responses = [
                await api.post(f"/v1/runs/{rid}/cancel") for rid in ("run-1", "direct-analysis")
            ]

    for response in responses:
        assert response.status_code == 501
        assert "drain" in response.json()["error"]["message"]
    refused = cancel_refusals(logs)
    assert [entry["run_id"] for entry in refused] == ["run-1", "direct-analysis"]
    assert all(entry["graph"] == "g" for entry in refused)
    assert agent.bodies("/v1/cancel/") == []


async def test_cancelling_an_unknown_graph_run_is_404(agent, dispatcher):
    async with api_for(create_app(InMemoryRunStore(), direct=dispatcher)) as api:
        response = await api.post("/v1/runs/never-existed/cancel")

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "NF_001"
    assert agent.bodies("/v1/cancel/") == []


async def test_a_malformed_direct_run_id_on_cancel_is_val_002_and_not_logged(agent, dispatcher):
    forged = f"{DIRECT_RUN_PREFIX}\nevent=FORGED"
    with capture_logs() as logs:
        async with api_for(create_app(InMemoryRunStore(), direct=dispatcher)) as api:
            response = await api.post(f"/v1/runs/{DIRECT_RUN_PREFIX}%0Aevent%3DFORGED/cancel")

    assert response.status_code == 400
    error = response.json()["error"]
    assert (error["code"], error["details"]) == (
        "VAL_002",
        {"field": "run_id", "reason": "unprintable_characters"},
    )
    assert agent.bodies("/v1/cancel/") == []
    refused = cancel_refusals(logs)
    assert len(refused) == 1 and "run_id" not in refused[0]
    assert not carries(logs, forged) and not carries(response.json(), forged)


async def test_an_agent_404_on_an_invoke_cancel_is_nf_001_without_the_client_wording():
    """invoke 는 취소를 보관하지 않는다 (다시 보낼 이벤트가 없다) — 에이전트 경로를 싣는 클라이언트
    문구는 운영자에게 가지 않는다."""
    agent = Agent(cancel_status=404, hold_invoke=True)
    dispatcher = DirectDispatcher(Launcher(planner=[agent.client()]))

    async with api_for(create_app(InMemoryRunStore(), direct=dispatcher)) as api:
        invoking = asyncio.create_task(api.post("/v1/agents/planner/invoke", json={"input": {}}))
        await until(agent.invoking.is_set)
        [run_id] = dispatcher.inflight
        with capture_logs() as logs:
            response = await api.post(f"/v1/runs/{run_id}/cancel")
        agent.gate.set()
        await invoking

    assert response.status_code == 404
    error = response.json()["error"]
    assert (error["code"], error["message"]) == ("NF_001", "direct task is not in flight")
    assert not carries(response.json(), "control endpoint not found")
    assert [entry["error_code"] for entry in cancel_refusals(logs)] == ["NF_001"]


async def test_the_cancel_route_takes_only_the_operator_token(agent, dispatcher):
    app = create_app(InMemoryRunStore(), token=CONTROL, direct=dispatcher)
    path = f"/v1/runs/{DIRECT_RUN_PREFIX}never/cancel"

    async with api_for(app) as api:
        refused = await api.post(path)
    async with api_for(app, CONTROL) as api:
        allowed = await api.post(path)

    assert refused.status_code == 401
    assert allowed.status_code == 404  # 인증을 지나 direct 표까지 닿았다


class Hanging:
    """끝나지 않는 실행기 — 취소로만 끝나고, 끊겼는지를 남긴다."""

    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.cancelled = asyncio.Event()

    async def _hang(self) -> None:
        self.started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.cancelled.set()
            raise

    async def execute(self, task):  # pragma: no cover — 취소로만 끝난다
        await self._hang()

    async def stream(self, task):
        yield TokenEvent(task_id=task.task_id, text="hi")
        await self._hang()


@pytest.mark.parametrize("route", ["invoke", "stream"])
async def test_a_cancel_through_the_control_plane_stops_the_real_agent(route):
    """대역의 ack 가 아니라 실제 agentd 가 실행을 끊고 원래 호출이 canceled 로 끝난다."""
    from aaestro.agentd.server import AgentRuntime
    from aaestro.agentd.server import create_app as create_agent_app

    executor = Hanging()
    agent_app = create_agent_app(AgentRuntime(agent="planner", executor=executor), token="agent")
    agent_http = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=agent_app), base_url="http://planner"
    )
    client = ControlClient("http://planner", agent="planner", token="agent", client=agent_http)
    dispatcher = DirectDispatcher(Launcher(planner=[client]))

    try:
        async with api_for(create_app(InMemoryRunStore(), direct=dispatcher)) as api:
            call = asyncio.create_task(api.post(f"/v1/agents/planner/{route}", json={"input": {}}))
            await reached(executor.started, call)
            [run_id] = dispatcher.inflight
            cancelled = await api.post(f"/v1/runs/{run_id}/cancel")
            answered = await asyncio.wait_for(call, 5)
    finally:
        await agent_http.aclose()

    assert cancelled.status_code == 202
    assert executor.cancelled.is_set()
    assert answered.status_code == 200
    if route == "invoke":
        assert answered.json()["status"] == "canceled"
    else:
        last = parsed_frames(answered.text)[-1]
        assert (last["type"], last["status"]) == ("done", "canceled")
    assert dispatcher.inflight == {}


@pytest.mark.parametrize(
    ("agent_kwargs", "expected"),
    [
        ({"cancel_error": httpx.ReadTimeout("slow")}, (503, "NET_002")),
        ({"cancel_error": httpx.ConnectError("gone")}, (503, "NET_001")),
        ({"cancel_status": 500}, (503, "RT_002")),
        ({"cancel_status": 403}, (403, "RT_002")),
    ],
)
async def test_a_cancel_the_replica_cannot_take_passes_its_error_through(agent_kwargs, expected):
    agent = Agent(**agent_kwargs)
    dispatcher = DirectDispatcher(Launcher(planner=[agent.client()]))

    async with api_for(create_app(InMemoryRunStore(), direct=dispatcher)) as api:
        streaming = asyncio.create_task(api.post("/v1/agents/planner/stream", json={"input": {}}))
        await until(agent.streaming.is_set)
        [run_id] = dispatcher.inflight
        with capture_logs() as logs:
            response = await api.post(f"/v1/runs/{run_id}/cancel")
        still_tracked = run_id in dispatcher.inflight
        agent.gate.set()
        await asyncio.wait_for(streaming, 5)

    assert (response.status_code, response.json()["error"]["code"]) == expected
    assert [entry["error_code"] for entry in cancel_refusals(logs)] == [expected[1]]
    assert still_tracked  # 실패한 취소는 표를 건드리지 않는다


@pytest.mark.parametrize(
    "body",
    [b'{"a": 1, "a": 2}', b"[" * 100_000 + b"]" * 100_000, b"{broken", b"\xff\xfe"],
    ids=["duplicate-key", "deep-nesting", "broken-json", "broken-utf8"],
)
async def test_the_cancel_route_ignores_its_body_content(body):
    """본문은 무시된다 — JSON 내용 검사가 취소를 막지 않는다."""
    agent = Agent(hold_invoke=True)
    dispatcher = DirectDispatcher(Launcher(planner=[agent.client()]))

    async with api_for(create_app(InMemoryRunStore(), direct=dispatcher)) as api:
        invoking = asyncio.create_task(api.post("/v1/agents/planner/invoke", json={"input": {}}))
        await until(agent.invoking.is_set)
        [run_id] = dispatcher.inflight
        cancelled = await api.post(f"/v1/runs/{run_id}/cancel", content=body)
        invoked = await asyncio.wait_for(invoking, 5)

    assert cancelled.status_code == 202
    assert invoked.json()["status"] == "canceled"


async def test_the_cancel_route_keeps_the_body_limit_and_the_token(agent, dispatcher):
    from aaestro.core.body_caps import CONTROL_PLANE_BODY_MAX_BYTES

    app = create_app(InMemoryRunStore(), token=CONTROL, direct=dispatcher)
    path = f"/v1/runs/{DIRECT_RUN_PREFIX}never/cancel"
    async with api_for(app) as api:
        unauthenticated = await api.post(path, content=b'{"a": 1, "a": 2}')
    async with api_for(app, CONTROL) as api:
        oversized = await api.post(path, content=b" " * (CONTROL_PLANE_BODY_MAX_BYTES + 1))

    assert unauthenticated.status_code == 401
    assert (oversized.status_code, oversized.json()["error"]["code"]) == (413, "VAL_002")
    assert agent.bodies("/v1/cancel/") == []


# --- 이른 취소: id 를 알린 직후 · 에이전트가 추적하기 전 (#750 리뷰) -----------------------


def stream_scope() -> dict:
    return {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.4"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/v1/agents/planner/stream",
        "raw_path": b"/v1/agents/planner/stream",
        "root_path": "",
        "query_string": b"",
        "headers": [(b"content-type", b"application/json"), (b"host", b"cp")],
        "client": ("127.0.0.1", 1),
        "server": ("cp", 80),
    }


async def stream_by_hand(app, on_headers):
    """스트림 요청을 ASGI 로 직접 — 헤더를 받은 순간 (생성기가 돌기 전) ``on_headers`` 를 부른다."""
    sent = False
    body: list[bytes] = []

    async def receive():
        nonlocal sent
        if sent:  # pragma: no cover - 2.4 경로는 끊김을 기다리지 않는다
            return {"type": "http.disconnect"}
        sent = True
        return {"type": "http.request", "body": b'{"input": {}}', "more_body": False}

    async def send(message):
        if message["type"] == "http.response.start":
            await on_headers(dict(message["headers"]))
        elif message["type"] == "http.response.body":
            body.append(message.get("body", b""))

    await app(stream_scope(), receive, send)
    return b"".join(body).decode()


async def test_a_cancel_right_after_the_headers_ends_the_stream_without_starting_it():
    """헤더와 본문 생성기 사이의 취소 — 표에 이미 있고, 에이전트는 모르니 (404) 보관했다가
    업스트림을 열지 않고 canceled 로 끝낸다."""
    agent = Agent(cancel_status=404)
    dispatcher = DirectDispatcher(Launcher(planner=[agent.client()]))
    app = create_app(InMemoryRunStore(), direct=dispatcher)
    answers: list[httpx.Response] = []

    async def cancel(headers):
        async with api_for(app) as api:
            answers.append(
                await api.post(f"/v1/runs/{headers[RUN_HEADER.encode()].decode()}/cancel")
            )

    with capture_logs() as logs:
        text = await asyncio.wait_for(stream_by_hand(app, cancel), 5)

    [answer] = answers
    assert answer.status_code == 202 and answer.json()["status"] == "cancel_requested"
    frames = parsed_frames(text)
    assert [(f["type"], f.get("status")) for f in frames] == [("done", "canceled")]
    assert agent.bodies("/v1/stream") == []  # 에이전트에서 시작하지 않았다
    assert dispatcher.inflight == {}
    assert any(e["event"] == "cancel held until the agent tracks the task" for e in logs)


class LateTracking(Agent):
    """스트림 요청은 받았지만 첫 이벤트 전에는 태스크를 모르는 (취소에 404) 에이전트."""

    def __init__(self) -> None:
        super().__init__()
        self.opened = asyncio.Event()
        self.first = asyncio.Event()
        self.cancel_answers = [404, 200]

    async def handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/v1/cancel/"):
            self.cancel_status = self.cancel_answers.pop(0)
        return await super().handle(request)

    async def _sse(self, task_id: str):
        self.opened.set()
        await self.first.wait()
        yield frame(TokenEvent(task_id=task_id, text="hi"))
        await self.gate.wait()
        yield frame(DoneEvent(task_id=task_id, status=self._ended()))


async def test_a_cancel_the_agent_does_not_know_yet_is_resent_on_the_first_event():
    agent = LateTracking()
    dispatcher = DirectDispatcher(Launcher(planner=[agent.client()]))

    async with api_for(create_app(InMemoryRunStore(), direct=dispatcher)) as api:
        streaming = asyncio.create_task(api.post("/v1/agents/planner/stream", json={"input": {}}))
        await until(agent.opened.is_set)
        [run_id] = dispatcher.inflight
        held = await api.post(f"/v1/runs/{run_id}/cancel")
        agent.first.set()
        streamed = await asyncio.wait_for(streaming, 5)  # 다시 보내지 않으면 gate 에 멈춘다

    assert held.status_code == 202
    last = parsed_frames(streamed.text)[-1]
    assert (last["type"], last["status"]) == ("done", "canceled")
    assert len(agent.bodies("/v1/cancel/")) == 2  # 404 로 보관 → 첫 이벤트에 다시
    assert dispatcher.inflight == {}


async def test_a_client_gone_before_the_stream_starts_does_not_leak_the_table(agent, dispatcher):
    """헤더를 보내다 끊기면 본문 생성기는 시작되지 않는다 — 해제는 응답이 한다."""
    app = create_app(InMemoryRunStore(), direct=dispatcher)

    async def gone(_headers):
        raise OSError("client went away")

    with capture_logs() as logs:
        await stream_by_hand(app, gone)  # 끊김은 앱 안에서 끝난다 — 서버로 올라가지 않는다

    assert dispatcher.inflight == {}
    assert agent.bodies("/v1/stream") == []
    assert [e for e in logs if e["log_level"] == "error"] == []  # 끊김은 INTERNAL_001 이 아니다


class NotYetTracking(Agent):
    """스트림 요청을 받고 응답 헤더를 보내기 전에는 태스크를 모르는 (취소에 404) 에이전트.

    단일 턴 태스크다 — 첫 이벤트 바로 뒤에 끝나고, 결과는 본문을 시작할 때 정해진다 (이벤트에
    다시 보내면 이미 늦다).
    """

    def __init__(self) -> None:
        super().__init__()
        self.requested = asyncio.Event()
        self.respond = asyncio.Event()
        self.tracking = False

    async def handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/stream":
            self.requests.append((request.url.path, json.loads(request.content)))
            self.requested.set()
            await self.respond.wait()
            self.tracking = True  # agentd 는 응답 헤더 전에 추적한다
            return httpx.Response(200, content=self._single_turn())
        if request.url.path.startswith("/v1/cancel/"):
            self.cancel_status = 200 if self.tracking else 404
        return await super().handle(request)

    async def _single_turn(self):
        status = self._ended()
        yield frame(TokenEvent(task_id="t", text="hi"))
        yield frame(DoneEvent(task_id="t", status=status))


async def test_a_held_cancel_is_resent_as_soon_as_the_agent_answers_the_stream():
    agent = NotYetTracking()
    dispatcher = DirectDispatcher(Launcher(planner=[agent.client()]))

    async with api_for(create_app(InMemoryRunStore(), direct=dispatcher)) as api:
        streaming = asyncio.create_task(api.post("/v1/agents/planner/stream", json={"input": {}}))
        await reached(agent.requested, streaming)
        [run_id] = dispatcher.inflight
        held = await api.post(f"/v1/runs/{run_id}/cancel")
        agent.respond.set()
        streamed = await asyncio.wait_for(streaming, 5)

    assert held.status_code == 202
    last = parsed_frames(streamed.text)[-1]
    assert (last["type"], last["status"]) == ("done", "canceled")
    assert len(agent.bodies("/v1/cancel/")) == 2  # 404 로 보관 → 응답을 연 직후 다시
    assert dispatcher.inflight == {}


async def test_a_stream_whose_body_never_started_logs_its_end_once(agent, dispatcher):
    app = create_app(InMemoryRunStore(), direct=dispatcher)

    async def gone(_headers):
        raise OSError("client went away")

    with capture_logs() as logs:
        await stream_by_hand(app, gone)  # 끊김은 앱 안에서 끝난다 — 서버로 올라가지 않는다

    ends = [entry for entry in logs if entry["event"] == "direct task completed"]
    assert [entry["status"] for entry in ends] == ["canceled"]


@pytest.mark.parametrize("route", ["invoke", "stream"])
async def test_an_agent_under_several_deployments_is_409_until_one_is_named(route):
    """#476 — 어느 배포의 에이전트인지 모르면 아무 쪽이나 고르지 않는다."""
    from tests.unit.runtime.test_direct import _echo_in

    app = create_app(InMemoryRunStore(), direct=DirectDispatcher(await _echo_in("dep-a", "dep-b")))

    async with api_for(app) as api:
        response = await api.post(f"/v1/agents/{ECHO}/{route}", json={"input": {}})
        unknown = await api.post(
            f"/v1/agents/{ECHO}/{route}?deployment=dep-zzz", json={"input": {}}
        )

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "RT_010"
    assert unknown.status_code == 404
    assert unknown.json()["error"]["code"] == "NF_001"
