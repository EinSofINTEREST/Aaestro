"""Unit tests for the custom-executor intervention hook ``intervene`` (#940).

커스텀 실행기 (``spec.entrypoint``) 의 선택 훅 ``intervene`` 에 개입 라우트 둘
(`/v1/steer/{task_id}` · `/v1/tasks/{ref}/steer`) 이 닿는지,
개입 기록 (`GET /v1/steers/{id}`) 이 실행기의 알림을 따르는지,
검증 · 상한이 기본 실행기와 같은지 본다. 실행 도중의 요청은 문 (``asyncio.Event``) 으로 맞춘다.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from structlog.testing import capture_logs

from aaestro.agentd.echo import EchoExecutor
from aaestro.agentd.executor import LoopProgress
from aaestro.agentd.server import AgentRuntime, create_app
from aaestro.core.agent import (
    MAX_PENDING_STEERS,
    MAX_STEER_CHARS,
    BaseAgent,
    HealthState,
    HealthStatus,
    Intervention,
    SteerDropReason,
    SteerProblem,
    TaskKey,
    TaskPhase,
    TaskResult,
)
from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.core.events import DoneEvent, TaskEvent
from tests.fixtures.builders import make_task

TOKEN = "agent-token"
AUTH = {"authorization": f"Bearer {TOKEN}"}
STEER = {"text": "look at 2024 instead", "by": "alice"}
SECRET_TEXT = "the-steer-body-must-not-be-logged"


class GatedAgent(BaseAgent):
    """문이 열릴 때까지 도는 커스텀 실행기 — 받은 개입을 쌓고, 지시대로 알린다."""

    def __init__(self) -> None:
        self.gate = asyncio.Event()
        self.running = asyncio.Event()
        self.received: list[tuple[TaskKey, Intervention]] = []

    @property
    def name(self) -> str:
        return "researcher"

    def card(self) -> Any:
        return {}

    async def initialize(self, ctx: Any) -> None:
        return None

    async def invoke(self, task: Any) -> TaskResult:
        return await self.execute(task)

    async def execute(self, task: Any) -> TaskResult:
        self.running.set()
        await self.gate.wait()
        return TaskResult.completed(task)

    async def stream(self, task: Any) -> AsyncIterator[TaskEvent]:  # pragma: no cover
        raise NotImplementedError
        yield

    async def health(self) -> HealthStatus:
        return HealthStatus(status=HealthState.HEALTHY)

    async def shutdown(self) -> None:
        return None


class IntervenableAgent(GatedAgent):
    async def intervene(self, key: TaskKey, intervention: Intervention) -> None:
        self.received.append((key, intervention))


class DuckIntervenable:
    """BaseAgent 를 상속하지 않은 실행기 — ``intervene`` 이 있으면 쓴다."""

    def __init__(self) -> None:
        self.gate = asyncio.Event()
        self.running = asyncio.Event()
        self.received: list[tuple[TaskKey, Intervention]] = []

    async def execute(self, task: Any) -> TaskResult:
        self.running.set()
        await self.gate.wait()
        return TaskResult.completed(task)

    async def intervene(self, key: TaskKey, intervention: Intervention) -> None:
        self.received.append((key, intervention))


class RefusingAgent(GatedAgent):
    async def intervene(self, key: TaskKey, intervention: Intervention) -> None:
        raise AaestroError(
            category=ErrorCategory.NOT_FOUND,
            code=ErrorCode.NF_001,
            message="not accepting now",
        )


def make_app(executor: Any) -> tuple[Any, AgentRuntime]:
    runtime = AgentRuntime(agent="researcher", executor=executor)
    return create_app(runtime, token=TOKEN), runtime


def client(app: Any) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://agent", headers=AUTH
    )


def invoke(http: httpx.AsyncClient, **overrides: Any) -> asyncio.Task[httpx.Response]:
    task = make_task(**overrides).model_dump(mode="json")
    return asyncio.create_task(http.post("/v1/invoke", json=task))


async def only_ref(http: httpx.AsyncClient) -> str:
    [entry] = (await http.get("/v1/tasks")).json()["tasks"]
    return str(entry["ref"])


async def send(http: httpx.AsyncClient, route: str, body: dict[str, Any]) -> httpx.Response:
    """``route`` 의 개입 라우트로 보낸다 — ref 라우트는 표의 하나뿐인 실행을 가리킨다."""
    if route == "ref":
        return await http.post(f"/v1/tasks/{await only_ref(http)}/steer", json=body)
    return await http.post("/v1/steer/task-0001", json=body)


# --- 반영 · 버림 --------------------------------------------------------------


@pytest.mark.parametrize("route", ["ref", "legacy"])
@pytest.mark.parametrize("executor_type", [IntervenableAgent, DuckIntervenable])
async def test_intervene_applied_turn_is_recorded_as_applied(route, executor_type):
    executor = executor_type()
    app, _runtime = make_app(executor)

    async with client(app) as http:
        running = invoke(http)
        await executor.running.wait()
        accepted = await send(http, route, {**STEER, "id": "i-1"})
        [(key, intervention)] = executor.received
        intervention.applied(3)
        intervention.dropped(SteerDropReason.TURN_LIMIT)  # 이미 끝난 기록 — 무시
        record = (await http.get("/v1/steers/i-1")).json()
        executor.gate.set()
        await running

    assert accepted.status_code in (200, 202)
    assert key == TaskKey(caller=None, task_id="task-0001")
    assert (intervention.text, intervention.by, intervention.steer_id) == (
        STEER["text"],
        "alice",
        "i-1",
    )
    assert (record["state"], record["turn"], record["reason"]) == ("applied", 3, None)


async def test_intervene_never_reported_is_dropped_task_ended():
    executor = IntervenableAgent()
    app, _runtime = make_app(executor)

    async with client(app) as http:
        running = invoke(http)
        await executor.running.wait()
        await send(http, "ref", {**STEER, "id": "i-1"})
        queued = (await http.get("/v1/steers/i-1")).json()
        executor.gate.set()
        await running
        record = (await http.get("/v1/steers/i-1")).json()

    assert queued["state"] == "queued"
    assert (record["state"], record["reason"]) == ("dropped", "task_ended")


async def test_intervene_dropped_turn_limit_is_recorded_as_turn_limit():
    executor = IntervenableAgent()
    app, _runtime = make_app(executor)

    async with client(app) as http:
        running = invoke(http)
        await executor.running.wait()
        await send(http, "ref", {**STEER, "id": "i-1"})
        executor.received[0][1].dropped(SteerDropReason.TURN_LIMIT)
        record = (await http.get("/v1/steers/i-1")).json()
        executor.gate.set()
        await running

    assert (record["state"], record["reason"]) == ("dropped", "turn_limit")


async def test_intervene_peer_task_reaches_the_hook_with_the_caller_key():
    executor = IntervenableAgent()
    app, runtime = make_app(executor)

    async with client(app) as http:
        running = asyncio.create_task(runtime.run(make_task(caller="peer-a")))
        await executor.running.wait()
        accepted = await send(http, "ref", STEER)
        executor.gate.set()
        await running

    assert accepted.status_code == 202
    assert executor.received[0][0] == TaskKey(caller="peer-a", task_id="task-0001")


# --- 미지원 · 실패 --------------------------------------------------------------


@pytest.mark.parametrize("route", ["ref", "legacy"])
async def test_intervene_base_agent_without_override_answers_501(route):
    executor = GatedAgent()
    app, _runtime = make_app(executor)

    async with client(app) as http:
        running = invoke(http)
        await executor.running.wait()
        [entry] = (await http.get("/v1/tasks")).json()["tasks"]
        response = await send(http, route, {**STEER, "id": "i-1"})
        missing = await http.get("/v1/steers/i-1")
        executor.gate.set()
        await running

    assert (response.status_code, response.json()) == (501, {"status": "unsupported"})
    assert (entry["steerable"], entry["unsteerable"]) == (False, "executor_unsupported")
    assert missing.status_code == 404


async def test_intervene_task_not_running_is_not_found_without_calling_the_hook():
    executor = IntervenableAgent()
    app, _runtime = make_app(executor)

    async with client(app) as http:
        response = await http.post("/v1/steer/no-such-task", json={**STEER, "id": "i-1"})
        missing = await http.get("/v1/steers/i-1")

    assert (response.status_code, response.json()["code"]) == (404, "NF_001")
    assert executor.received == []
    assert missing.status_code == 404


async def test_intervene_hook_refusal_propagates_and_leaves_no_record():
    executor = RefusingAgent()
    app, _runtime = make_app(executor)

    async with client(app) as http:
        running = invoke(http)
        await executor.running.wait()
        response = await send(http, "ref", {**STEER, "id": "i-1"})
        missing = await http.get("/v1/steers/i-1")
        [entry] = (await http.get("/v1/tasks")).json()["tasks"]
        executor.gate.set()
        await running

    assert (response.status_code, response.json()["code"]) == (404, "NF_001")
    assert missing.status_code == 404
    assert entry["pending_steers"] == 0


@pytest.mark.parametrize(
    ("body", "problem"),
    [
        ({"text": "   ", "by": "alice"}, SteerProblem.TEXT_EMPTY),
        ({"text": "x" * (MAX_STEER_CHARS + 1), "by": "alice"}, SteerProblem.TEXT_TOO_LONG),
        ({"text": "go", "by": "al\nice"}, SteerProblem.ISSUER_NOT_PRINTABLE),
    ],
    ids=["empty", "too-long", "issuer"],
)
async def test_intervene_bad_steer_is_val_002_before_the_hook(body, problem):
    executor = IntervenableAgent()
    app, _runtime = make_app(executor)

    async with client(app) as http:
        running = invoke(http)
        await executor.running.wait()
        response = await send(http, "ref", {**body, "id": "i-1"})
        missing = await http.get("/v1/steers/i-1")
        executor.gate.set()
        await running

    assert (response.status_code, response.json()["code"]) == (400, "VAL_002")
    assert response.json()["message"] == str(problem)
    assert executor.received == []
    assert missing.status_code == 404


async def test_intervene_pending_cap_counts_unresolved_interventions():
    executor = IntervenableAgent()
    app, _runtime = make_app(executor)

    async with client(app) as http:
        running = invoke(http)
        await executor.running.wait()
        accepted = [await send(http, "ref", STEER) for _ in range(MAX_PENDING_STEERS)]
        [full] = (await http.get("/v1/tasks")).json()["tasks"]
        refused = await send(http, "ref", STEER)
        executor.received[0][1].applied(1)  # 한 칸이 빈다
        [freed] = (await http.get("/v1/tasks")).json()["tasks"]
        again = await send(http, "ref", STEER)
        executor.gate.set()
        await running

    assert {r.status_code for r in accepted} == {202}
    assert (full["steerable"], full["unsteerable"], full["pending_steers"]) == (
        False,
        "queue_full",
        MAX_PENDING_STEERS,
    )
    assert (refused.status_code, refused.json()["message"]) == (
        400,
        str(SteerProblem.TOO_MANY_PENDING),
    )
    assert (freed["steerable"], freed["unsteerable"], freed["pending_steers"]) == (
        True,
        None,
        MAX_PENDING_STEERS - 1,
    )
    assert again.status_code == 202
    assert len(executor.received) == MAX_PENDING_STEERS + 1


async def test_intervene_queued_log_carries_length_not_the_body():
    executor = IntervenableAgent()
    app, _runtime = make_app(executor)

    async with client(app) as http:
        running = invoke(http)
        await executor.running.wait()
        with capture_logs() as logs:
            await send(http, "ref", {"text": SECRET_TEXT, "by": "alice", "id": "i-1"})
        executor.gate.set()
        await running

    [queued] = [entry for entry in logs if entry["event"] == "steer queued"]
    assert (queued["steer_id"], queued["steered_by"], queued["text_chars"]) == (
        "i-1",
        "alice",
        len(SECRET_TEXT),
    )
    assert SECRET_TEXT not in repr(logs)
    assert SECRET_TEXT not in repr(executor.received[0][1])


# --- 같은 키의 겹친 실행 -----------------------------------------------------------


async def test_intervene_overlapping_runs_keep_the_record_until_the_last_run_ends():
    """나중 실행이 먼저 끝나도 먼저 실행의 대기 중 기록을 접지 않는다 (02 Steering 6)."""
    executor = IntervenableAgent()
    runtime = AgentRuntime(agent="researcher", executor=executor)
    request = make_task()
    first_gate, later_gate = asyncio.Event(), asyncio.Event()

    async def started(gate: asyncio.Event) -> None:
        runtime.mark_started()  # 칸을 얻은 실행처럼 — 훅은 시작한 실행에만 닿는다
        await gate.wait()

    first = asyncio.create_task(started(first_gate))
    later = asyncio.create_task(started(later_gate))
    runtime.track(request, first)
    runtime.track(request, later)
    await asyncio.sleep(0)

    await runtime.steer(request.task_id, "go", by="alice", steer_id="i-1")
    later_gate.set()
    await later
    await asyncio.sleep(0)  # done 콜백 (forget) 이 돌게
    after_later = runtime.steer_record("i-1")
    [entry] = runtime.tasks()
    first_gate.set()
    await first
    await asyncio.sleep(0)
    after_first = runtime.steer_record("i-1")

    assert after_later is not None and after_later.state == "queued"
    assert entry.pending_steers == 1
    assert after_first is not None
    assert (after_first.state, after_first.reason) == ("dropped", "task_ended")
    assert runtime.tasks() == []


# --- 결말 로그 (감사) ------------------------------------------------------------


def _steer_logs(logs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [entry for entry in logs if str(entry["event"]).startswith("steer ")]


async def test_intervene_outcomes_log_like_the_default_executor_once_without_body():
    executor = IntervenableAgent()
    app, _runtime = make_app(executor)

    async with client(app) as http:
        running = invoke(http)
        await executor.running.wait()
        with capture_logs() as logs:
            for steer_id in ("i-1", "i-2", None):
                body = {"text": SECRET_TEXT, "by": "alice"}
                await send(http, "ref", body if steer_id is None else {**body, "id": steer_id})
            applied, limited, _unreported = (i for _key, i in executor.received)
            applied.applied(2)
            limited.dropped(SteerDropReason.TURN_LIMIT)
            applied.dropped(SteerDropReason.TURN_LIMIT)  # 두 번째 알림 — 로그 없음
            executor.gate.set()
            await running

    events = [(e["event"], e.get("steer_ids")) for e in _steer_logs(logs)]
    assert events == [
        ("steer queued", None),
        ("steer queued", None),
        ("steer queued", None),
        ("steer applied", ["i-1"]),
        ("steer dropped, turn limit reached", ["i-2"]),
        ("steer dropped, task ended before the next turn boundary", []),
    ]
    queued = _steer_logs(logs)[:3]
    assert [e["pending"] for e in queued] == [1, 2, 3]
    assert {e["run_id"] for e in _steer_logs(logs)} == {make_task().run_id}
    applied_log = _steer_logs(logs)[3]
    assert (applied_log["turn"], applied_log["issuers"], applied_log["task_id"]) == (
        2,
        ["alice"],
        "task-0001",
    )
    assert SECRET_TEXT not in repr(logs)


async def test_intervene_hook_reported_task_ended_logs_once():
    executor = IntervenableAgent()
    app, _runtime = make_app(executor)

    async with client(app) as http:
        running = invoke(http)
        await executor.running.wait()
        await send(http, "ref", {**STEER, "id": "i-1"})
        with capture_logs() as logs:
            executor.received[0][1].dropped(SteerDropReason.TASK_ENDED)
            executor.gate.set()
            await running
        record = (await http.get("/v1/steers/i-1")).json()

    ended = [e for e in _steer_logs(logs) if e["event"].startswith("steer dropped")]
    assert [(e["event"], e["steer_ids"], e["dropped"]) for e in ended] == [
        ("steer dropped, task ended before the next turn boundary", ["i-1"], 1)
    ]
    assert (record["state"], record["reason"]) == ("dropped", "task_ended")


# --- progress() 를 가진 커스텀 실행기 ------------------------------------------------


class ProgressingAgent(IntervenableAgent):
    """진행을 알리지만 훅으로 받은 지시는 세지 않는 실행기 — 대기 수는 agentd 가 센다."""

    def __init__(self, *, turn: int = 0, max_turns: int = 10) -> None:
        super().__init__()
        self.turn, self.max_turns = turn, max_turns

    def progress(self, key: TaskKey) -> LoopProgress:
        return LoopProgress(
            turn=self.turn,
            max_turns=self.max_turns,
            phase=TaskPhase.MODEL,
            last_tool=None,
            pending=0,
        )


async def test_intervene_progress_reporting_executor_counts_pending_from_agentd():
    executor = ProgressingAgent(turn=3)
    app, _runtime = make_app(executor)

    async with client(app) as http:
        running = invoke(http)
        await executor.running.wait()
        for _ in range(MAX_PENDING_STEERS):
            await send(http, "ref", STEER)
        [entry] = (await http.get("/v1/tasks")).json()["tasks"]
        refused = await send(http, "ref", STEER)
        executor.gate.set()
        await running

    assert (entry["turn"], entry["phase"]) == (3, "model")
    assert (entry["steerable"], entry["unsteerable"], entry["pending_steers"]) == (
        False,
        "queue_full",
        MAX_PENDING_STEERS,
    )
    assert refused.status_code == 400


async def test_intervene_progress_reporting_executor_keeps_turn_limit_from_progress():
    executor = ProgressingAgent(turn=9, max_turns=10)
    app, _runtime = make_app(executor)

    async with client(app) as http:
        running = invoke(http)
        await executor.running.wait()
        await send(http, "ref", STEER)
        [entry] = (await http.get("/v1/tasks")).json()["tasks"]
        executor.gate.set()
        await running

    assert (entry["unsteerable"], entry["pending_steers"]) == ("turn_limit", 1)


# --- 칸을 기다리는 실행 (not_started) ---------------------------------------------


async def test_intervene_waiting_for_a_slot_is_not_found_without_calling_the_hook():
    executor = IntervenableAgent()
    runtime = AgentRuntime(agent="researcher", executor=executor, max_concurrent_tasks=1)
    app = create_app(runtime, token=TOKEN)

    async with client(app) as http:
        holding = invoke(http, task_id="task-hold")
        await executor.running.wait()
        waiting = invoke(http, task_id="task-wait")
        for _ in range(50):
            if len(runtime.tasks()) == 2:
                break
            await asyncio.sleep(0)
        entries = {e["task_id"]: e for e in (await http.get("/v1/tasks")).json()["tasks"]}
        wait_ref = entries["task-wait"]["ref"]
        by_ref = await http.post(f"/v1/tasks/{wait_ref}/steer", json={**STEER, "id": "i-1"})
        by_id = await http.post("/v1/steer/task-wait", json={**STEER, "id": "i-2"})
        executor.gate.set()
        await asyncio.gather(holding, waiting)

    assert (entries["task-wait"]["steerable"], entries["task-wait"]["unsteerable"]) == (
        False,
        "not_started",
    )
    assert entries["task-hold"]["unsteerable"] is None
    assert (by_ref.status_code, by_ref.json()["code"]) == (404, "NF_001")
    assert (by_id.status_code, by_id.json()["code"]) == (404, "NF_001")
    assert executor.received == []


# --- 로그 순서 -----------------------------------------------------------------


class ApplyingAgent(GatedAgent):
    """훅 안에서 바로 반영을 알리는 실행기."""

    async def intervene(self, key: TaskKey, intervention: Intervention) -> None:
        intervention.applied(1)


async def test_intervene_applied_inside_the_hook_logs_queued_before_applied():
    executor = ApplyingAgent()
    app, _runtime = make_app(executor)

    async with client(app) as http:
        running = invoke(http)
        await executor.running.wait()
        with capture_logs() as logs:
            await send(http, "ref", {**STEER, "id": "i-1"})
        record = (await http.get("/v1/steers/i-1")).json()
        executor.gate.set()
        await running

    assert [e["event"] for e in _steer_logs(logs)] == ["steer queued", "steer applied"]
    assert (record["state"], record["turn"]) == ("applied", 1)


async def test_intervene_hook_refusal_logs_queued_then_refused_and_keeps_no_record():
    executor = RefusingAgent()
    app, _runtime = make_app(executor)

    async with client(app) as http:
        running = invoke(http)
        await executor.running.wait()
        with capture_logs() as logs:
            response = await send(http, "ref", {"text": SECRET_TEXT, "by": "alice", "id": "i-1"})
        missing = await http.get("/v1/steers/i-1")
        executor.gate.set()
        await running

    steer_logs = _steer_logs(logs)
    assert [e["event"] for e in steer_logs] == ["steer queued", "steer refused by executor"]
    refused = steer_logs[1]
    assert (refused["steer_id"], refused["error_code"], refused["log_level"]) == (
        "i-1",
        "NF_001",
        "warning",
    )
    assert response.status_code == 404
    assert missing.status_code == 404
    assert SECRET_TEXT not in repr(logs)


class ApplyThenRefuseAgent(GatedAgent):
    """반영을 알린 뒤 거절하는 실행기 — 거절이 이긴다."""

    async def intervene(self, key: TaskKey, intervention: Intervention) -> None:
        intervention.applied(2)
        raise AaestroError(
            category=ErrorCategory.NOT_FOUND,
            code=ErrorCode.NF_001,
            message="not accepting now",
        )


async def test_intervene_hook_refusal_after_applied_keeps_no_record():
    executor = ApplyThenRefuseAgent()
    app, runtime = make_app(executor)

    async with client(app) as http:
        running = invoke(http)
        await executor.running.wait()
        response = await send(http, "ref", {**STEER, "id": "i-1"})
        missing = await http.get("/v1/steers/i-1")
        [entry] = (await http.get("/v1/tasks")).json()["tasks"]
        executor.gate.set()
        await running

    assert (response.status_code, missing.status_code) == (404, 404)
    assert entry["pending_steers"] == 0
    assert runtime.steer_record("i-1") is None


async def test_intervene_progress_reporting_executor_waiting_run_is_not_started():
    executor = ProgressingAgent(turn=3)
    runtime = AgentRuntime(agent="researcher", executor=executor, max_concurrent_tasks=1)
    app = create_app(runtime, token=TOKEN)

    async with client(app) as http:
        holding = invoke(http, task_id="task-hold")
        await executor.running.wait()
        waiting = invoke(http, task_id="task-wait")
        for _ in range(50):
            if len(runtime.tasks()) == 2:
                break
            await asyncio.sleep(0)
        entries = {e["task_id"]: e for e in (await http.get("/v1/tasks")).json()["tasks"]}
        executor.gate.set()
        await asyncio.gather(holding, waiting)

    assert (entries["task-wait"]["steerable"], entries["task-wait"]["unsteerable"]) == (
        False,
        "not_started",
    )
    assert (entries["task-hold"]["steerable"], entries["task-hold"]["turn"]) == (True, 3)


async def test_intervene_echo_executor_ref_route_answers_501():
    runtime = AgentRuntime(agent="researcher", executor=EchoExecutor())
    app = create_app(runtime, token=TOKEN)
    gate = asyncio.Event()
    runner = asyncio.create_task(gate.wait())
    runtime.track(make_task(), runner)

    async with client(app) as http:
        ref = await only_ref(http)
        response = await http.post(f"/v1/tasks/{ref}/steer", json=STEER)
    gate.set()
    await runner

    assert (response.status_code, response.json()) == (501, {"status": "unsupported"})


class StreamingIntervenable(IntervenableAgent):
    """``/v1/stream`` 으로 도는 실행기 — 문이 열릴 때까지 종료 이벤트를 내지 않는다."""

    async def stream(self, task: Any) -> AsyncIterator[TaskEvent]:
        self.running.set()
        await self.gate.wait()
        yield DoneEvent(task_id=task.task_id)


async def test_intervene_stream_task_reaches_the_hook():
    executor = StreamingIntervenable()
    app, _runtime = make_app(executor)

    async with client(app) as http:
        task = make_task().model_dump(mode="json")
        streaming = asyncio.create_task(http.post("/v1/stream", json=task))
        await executor.running.wait()
        response = await send(http, "ref", {**STEER, "id": "i-1"})
        executor.gate.set()
        await streaming

    assert response.status_code == 202
    assert [k.task_id for k, _ in executor.received] == ["task-0001"]
