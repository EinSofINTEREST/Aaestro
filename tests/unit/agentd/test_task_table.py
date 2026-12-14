"""Unit tests for the running-task table, steer records and ref-addressed steers (#934).

진행 중 태스크 표 (`GET /v1/tasks`) · ref 지목 steer · 개입 기록 (`GET /v1/steers/{id}`) 을 HTTP
라우트부터 실행기까지 지나며 본다 — 실제 LLM 없이 FakeModel 로 (06 규칙). 실행 도중의 요청은
도구 · 모델 대역의 훅이 건다: sleep 으로 타이밍을 맞추지 않는다.
"""

from __future__ import annotations

import asyncio
from typing import Any

import httpx
import pytest

from aaestro.agentd.executor import MAX_PENDING_STEERS, Executor, LoopProgress, UserTurn
from aaestro.agentd.server import MAX_STEER_RECORDS, AgentRuntime, create_app
from aaestro.core.agent import DecisionAsk, TaskConfig, TaskPhase, TaskResult
from aaestro.core.errors import AaestroError, ErrorCategory
from aaestro.core.events import SteerEvent
from aaestro.core.markers import STEER_HEADER
from tests.fixtures.builders import async_render, make_task
from tests.fixtures.fake_model import FakeModel, FakeTools, calls, text

TOKEN = "agent-token"
AUTH = {"authorization": f"Bearer {TOKEN}"}
STEER = {"text": "look at 2024 instead", "by": "alice"}


class HookedTools(FakeTools):
    """도구가 도는 동안 (턴 경계 직전) 훅을 부른다."""

    hook: Any = None

    async def call(self, name, arguments, ctx):
        if self.hook is not None:
            await self.hook()
        return await super().call(name, arguments, ctx)


class ConversationModel(FakeModel):
    """대화마다 첫 호출은 도구, 그 뒤는 끝 — 겹쳐 도는 두 태스크가 응답 순서를 나눠 쓰지 않게."""

    def __init__(self) -> None:
        super().__init__([text("unused")])
        self.during_final: Any = None

    async def run(self, system, messages, tools):
        await super().run(system, messages, tools)
        if len(self.requests[-1][1]) == 1:
            return calls("search")
        if self.during_final is not None:
            await self.during_final()
        return text("done")


def make_app(executor: Any) -> tuple[Any, AgentRuntime]:
    runtime = AgentRuntime(agent="researcher", executor=executor)
    return create_app(runtime, token=TOKEN), runtime


def make_executor() -> tuple[Executor, ConversationModel, HookedTools]:
    model = ConversationModel()
    tools = HookedTools()
    executor = Executor(
        agent="researcher",
        model=model,
        tools=tools,
        # 렌더에 호출자를 남겨 대화의 주인을 가른다
        render=async_render(lambda task: f"prompt:{task.caller}"),
    )
    return executor, model, tools


def client(app: Any) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://agent", headers=AUTH
    )


def conversation_of(model: ConversationModel, caller: str | None) -> list[tuple[Any, ...]]:
    """그 호출자 태스크의 모델 요청들 (messages) — 첫 user 턴의 렌더로 가른다."""
    return [
        messages
        for _system, messages, _tools in model.requests
        if f"prompt:{caller}" in messages[0].parts
    ]


class GatedExecutor:
    """문이 열릴 때까지 도는 커스텀 실행기 — steer 는 받되 반영하지 않는다 (``steerable``)."""

    def __init__(self, *, steerable: bool = True) -> None:
        self.gate = asyncio.Event()
        self.running = asyncio.Event()
        self.steers: list[dict[str, Any]] = []
        if steerable:
            self.steer = self._steer

    async def execute(self, task):
        self.running.set()
        await self.gate.wait()
        return TaskResult.completed(task)

    async def _steer(self, task_id, text_, *, by, **extra):
        self.steers.append({"task_id": task_id, **extra})


class SlowSteerExecutor(GatedExecutor):
    """첫 steer 가 문 (``release``) 이 열릴 때까지 양보하는 커스텀 실행기."""

    def __init__(self) -> None:
        super().__init__()
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def _steer(self, task_id, text_, *, by, **extra):
        first = not self.entered.is_set()
        self.entered.set()
        if first:
            await self.release.wait()
        await super()._steer(task_id, text_, by=by, **extra)


class ReportingExecutor(GatedExecutor):
    """루프 위치를 정해 둔 값으로 알리는 실행기 — ``GET /v1/tasks`` 의 판정만 본다."""

    # decision 태스크도 실행기까지 온다 — 없으면 서버가 uncertain 으로 바로 답한다 (#913)
    decides = True

    def __init__(self, loop: LoopProgress | None) -> None:
        super().__init__()
        self.loop = loop

    def progress(self, key):
        return self.loop


def invoke(http: httpx.AsyncClient, **overrides: Any) -> asyncio.Task[httpx.Response]:
    task = make_task(**overrides).model_dump(mode="json")
    return asyncio.create_task(http.post("/v1/invoke", json=task))


async def only_ref(http: httpx.AsyncClient) -> str:
    listed = (await http.get("/v1/tasks")).json()["tasks"]
    assert len(listed) == 1
    return listed[0]["ref"]


# --- 진행 중 태스크 표 --------------------------------------------------------


@pytest.mark.parametrize(
    ("overrides", "via_a2a", "source"),
    [
        ({"caller": "peer-a"}, True, "peer"),
        ({}, False, "graph"),
        ({"run_id": "direct-0001", "node_id": None}, False, "direct"),
    ],
    ids=["peer", "graph", "direct"],
)
async def test_tasks_running_task_lists_source_and_turn(overrides, via_a2a, source):
    """A2A 수신 입구 (``runtime.run``) 로 받은 태스크도 표에 든다."""
    executor, _model, tools = make_executor()
    app, runtime = make_app(executor)
    task = make_task(**overrides)
    seen: list[dict[str, Any]] = []

    async with client(app) as http:

        async def look() -> None:
            seen.extend((await http.get("/v1/tasks")).json()["tasks"])

        tools.hook = look
        if via_a2a:
            await runtime.run(task)
        else:
            await http.post("/v1/invoke", json=task.model_dump(mode="json"))
        after = (await http.get("/v1/tasks")).json()

    [entry] = seen
    assert entry["source"] == source
    assert entry["a2a_caller"] == overrides.get("caller")
    assert (entry["task_id"], entry["run_id"]) == (task.task_id, task.run_id)
    assert (entry["turn"], entry["phase"], entry["last_tool"]) == (0, "tools", "search")
    assert (entry["steerable"], entry["unsteerable"]) == (True, None)
    assert after == {"tasks": []}


async def test_tasks_executor_without_steer_is_marked_unsupported():
    executor = GatedExecutor(steerable=False)
    app, _runtime = make_app(executor)

    async with client(app) as http:
        running = asyncio.create_task(
            http.post("/v1/invoke", json=make_task().model_dump(mode="json"))
        )
        await executor.running.wait()
        [entry] = (await http.get("/v1/tasks")).json()["tasks"]
        executor.gate.set()
        await running

    assert (entry["steerable"], entry["unsteerable"]) == (False, "executor_unsupported")
    assert (entry["turn"], entry["phase"]) == (0, None)


# --- ref 지목 steer ----------------------------------------------------------


async def test_steer_task_ref_reaches_only_the_peer_conversation_and_is_applied():
    """같은 task_id 로 겹쳐 도는 Control 태스크의 대화에는 들어가지 않는다."""
    executor, model, tools = make_executor()
    app, runtime = make_app(executor)
    both_in_tools = asyncio.Event()
    arrived = 0
    answers: list[int] = []

    async with client(app) as http:

        async def meet() -> None:
            nonlocal arrived
            arrived += 1
            if arrived < 2:
                await both_in_tools.wait()
                return
            listed = (await http.get("/v1/tasks")).json()["tasks"]
            peer = next(t for t in listed if t["source"] == "peer")
            response = await http.post(
                f"/v1/tasks/{peer['ref']}/steer", json={**STEER, "id": "s-1"}
            )
            answers.append(response.status_code)
            both_in_tools.set()

        tools.hook = meet
        await asyncio.gather(
            http.post("/v1/invoke", json=make_task().model_dump(mode="json")),
            runtime.run(make_task(caller="peer-a")),
        )
        record = (await http.get("/v1/steers/s-1")).json()

    assert answers == [202]
    steer_turn = UserTurn(parts=(f"{STEER_HEADER}\nlook at 2024 instead",))
    assert conversation_of(model, "peer-a")[1][-1] == steer_turn
    assert all(steer_turn not in messages for messages in conversation_of(model, None))
    assert (record["state"], record["turn"], record["reason"]) == ("applied", 0, None)
    assert record["text_chars"] == len(STEER["text"])
    assert "text" not in record


@pytest.mark.parametrize(
    ("max_turns", "expected"),
    [
        # 최종 응답 직후도 턴 경계다 — 한 턴 더 돌며 반영된다 (#935)
        (20, ("applied", 1, None)),
        # 다음 모델 호출이 없는 자리 — turn 상한으로 반영되지 못한다
        (2, ("dropped", None, "turn_limit")),
    ],
)
async def test_steer_record_during_the_final_model_call(max_turns, expected):
    """기본 실행기 — 최종 모델 호출 도중의 지시는 상한 안이면 applied, 상한 자리면 turn_limit."""
    executor, model, _tools = make_executor()
    app, _runtime = make_app(executor)

    async with client(app) as http:

        async def steer_late() -> None:
            model.during_final = None
            ref = await only_ref(http)
            await http.post(f"/v1/tasks/{ref}/steer", json={**STEER, "id": "late"})

        model.during_final = steer_late
        task = make_task(config=TaskConfig(max_turns=max_turns))
        await http.post("/v1/invoke", json=task.model_dump(mode="json"))
        record = (await http.get("/v1/steers/late")).json()

    assert (record["state"], record["turn"], record["reason"]) == expected
    assert record["resolved_at"] is not None


async def test_steer_record_custom_executor_that_never_applies_is_dropped_task_ended():
    executor = GatedExecutor()
    app, _runtime = make_app(executor)

    async with client(app) as http:
        running = asyncio.create_task(
            http.post("/v1/invoke", json=make_task().model_dump(mode="json"))
        )
        await executor.running.wait()
        ref = await only_ref(http)
        accepted = await http.post(f"/v1/tasks/{ref}/steer", json={**STEER, "id": "c-1"})
        queued = (await http.get("/v1/steers/c-1")).json()
        executor.gate.set()
        await running
        record = (await http.get("/v1/steers/c-1")).json()

    assert accepted.status_code == 202
    assert (queued["state"], queued["ref"]) == ("queued", ref)
    assert (record["state"], record["reason"]) == ("dropped", "task_ended")


async def test_legacy_steer_route_with_id_keeps_a_record():
    executor = GatedExecutor()
    app, _runtime = make_app(executor)

    async with client(app) as http:
        running = asyncio.create_task(
            http.post("/v1/invoke", json=make_task().model_dump(mode="json"))
        )
        await executor.running.wait()
        accepted = await http.post("/v1/steer/task-0001", json={**STEER, "id": "old-1"})
        record = (await http.get("/v1/steers/old-1")).json()
        executor.gate.set()
        await running

    assert accepted.status_code == 200
    assert (record["state"], record["ref"] is not None) == ("queued", True)


# --- 실패 경로 ----------------------------------------------------------------


async def test_steer_task_failure_paths():
    executor = GatedExecutor()
    app, _runtime = make_app(executor)

    async with client(app) as http:
        unknown = await http.post("/v1/tasks/no-such-ref/steer", json=STEER)
        bad_ref = await http.post(f"/v1/tasks/{'x' * 129}/steer", json=STEER)
        bad_id = await http.post("/v1/tasks/r/steer", json={**STEER, "id": "y" * 129})
        missing = await http.get("/v1/steers/nope")

        running = asyncio.create_task(
            http.post("/v1/invoke", json=make_task().model_dump(mode="json"))
        )
        await executor.running.wait()
        ref = await only_ref(http)
        first = await http.post(f"/v1/tasks/{ref}/steer", json={**STEER, "id": "dup"})
        second = await http.post(f"/v1/tasks/{ref}/steer", json={**STEER, "id": "dup"})
        executor.gate.set()
        await running

    assert (unknown.status_code, unknown.json()["code"]) == (404, "NF_001")
    assert (bad_ref.status_code, bad_ref.json()["code"]) == (400, "VAL_002")
    assert bad_ref.json()["details"]["field"] == "ref"
    assert (bad_id.status_code, bad_id.json()["details"]["field"]) == (400, "id")
    assert (missing.status_code, missing.json()["code"]) == (404, "NF_001")
    assert first.status_code == 202
    assert (second.status_code, second.json()["details"]) == (
        400,
        {"field": "id", "reason": "duplicate"},
    )
    assert len(executor.steers) == 1


async def test_steer_task_executor_without_steer_answers_501():
    executor = GatedExecutor(steerable=False)
    app, _runtime = make_app(executor)

    async with client(app) as http:
        running = asyncio.create_task(
            http.post("/v1/invoke", json=make_task().model_dump(mode="json"))
        )
        await executor.running.wait()
        ref = await only_ref(http)
        response = await http.post(f"/v1/tasks/{ref}/steer", json=STEER)
        executor.gate.set()
        await running

    assert (response.status_code, response.json()) == (501, {"status": "unsupported"})


async def test_steer_records_keep_at_most_the_newest_resolved_records():
    executor = GatedExecutor()
    app, _runtime = make_app(executor)
    ids = [f"s-{n}" for n in range(MAX_STEER_RECORDS + 1)]

    async with client(app) as http:
        running = asyncio.create_task(
            http.post("/v1/invoke", json=make_task().model_dump(mode="json"))
        )
        await executor.running.wait()
        ref = await only_ref(http)
        for steer_id in ids:
            await http.post(f"/v1/tasks/{ref}/steer", json={**STEER, "id": steer_id})
        executor.gate.set()
        await running
        oldest = await http.get(f"/v1/steers/{ids[0]}")
        second = await http.get(f"/v1/steers/{ids[1]}")
        newest = await http.get(f"/v1/steers/{ids[-1]}")

    assert oldest.status_code == 404
    assert (second.json()["state"], newest.json()["state"]) == ("dropped", "dropped")


# --- QA 왕복 1: steer 를 기다리는 동안의 경합 · steer 불가 사유 ------------------------


async def test_steer_record_task_ends_while_executor_steer_yields_is_dropped_task_ended():
    """실행기 steer 가 양보하는 사이 태스크가 끝나 forget 이 먼저 돌아도 queued 로 남지 않는다."""
    executor = SlowSteerExecutor()
    app, runtime = make_app(executor)

    async with client(app) as http:
        running = invoke(http)
        await executor.running.wait()
        ref = await only_ref(http)
        steering = asyncio.create_task(
            http.post(f"/v1/tasks/{ref}/steer", json={**STEER, "id": "race-1"})
        )
        await executor.entered.wait()
        executor.gate.set()
        await running
        executor.release.set()
        accepted = await steering
        record = (await http.get("/v1/steers/race-1")).json()

    assert accepted.status_code == 202
    assert (record["state"], record["reason"]) == ("dropped", "task_ended")
    assert runtime._queued_steers == {}


async def test_steer_same_id_while_first_steer_yields_is_duplicate():
    executor = SlowSteerExecutor()
    app, _runtime = make_app(executor)

    async with client(app) as http:
        running = invoke(http)
        await executor.running.wait()
        ref = await only_ref(http)
        first = asyncio.create_task(http.post(f"/v1/tasks/{ref}/steer", json={**STEER, "id": "d"}))
        await executor.entered.wait()
        second = await http.post(f"/v1/tasks/{ref}/steer", json={**STEER, "id": "d"})
        executor.release.set()
        accepted = await first
        executor.gate.set()
        await running

    assert accepted.status_code == 202
    assert (second.status_code, second.json()["details"]) == (
        400,
        {"field": "id", "reason": "duplicate"},
    )
    assert len(executor.steers) == 1


async def test_steer_refused_by_executor_leaves_no_record():
    executor = GatedExecutor()

    async def refuse(task_id, text_, *, by, **extra):
        raise AaestroError(category=ErrorCategory.NOT_FOUND, code="NF_001", message="gone")

    executor.steer = refuse
    app, runtime = make_app(executor)

    async with client(app) as http:
        running = invoke(http)
        await executor.running.wait()
        ref = await only_ref(http)
        refused = await http.post(f"/v1/tasks/{ref}/steer", json={**STEER, "id": "r-1"})
        record = await http.get("/v1/steers/r-1")
        executor.gate.set()
        await running

    assert refused.status_code == 404
    assert record.status_code == 404
    assert (runtime._steer_records, runtime._queued_steers) == ({}, {})


def _loop(**overrides: Any) -> LoopProgress:
    base = {"turn": 0, "max_turns": 5, "phase": TaskPhase.TOOLS, "last_tool": None, "pending": 0}
    return LoopProgress(**{**base, **overrides})


@pytest.mark.parametrize(
    ("loop", "overrides", "reason"),
    [
        (_loop(), {"decision": DecisionAsk(question="triage.fits")}, "decision_task"),
        (_loop(turn=1, max_turns=2), {}, "turn_limit"),
        (_loop(turn=0, max_turns=2), {}, None),
        (_loop(pending=MAX_PENDING_STEERS), {}, "queue_full"),
        (None, {}, "not_started"),
    ],
    ids=["decision_task", "turn_limit", "before_last_turn", "queue_full", "not_started"],
)
async def test_tasks_reports_why_a_task_cannot_be_steered(loop, overrides, reason):
    executor = ReportingExecutor(loop)
    app, _runtime = make_app(executor)

    async with client(app) as http:
        running = invoke(http, **overrides)
        await executor.running.wait()
        [entry] = (await http.get("/v1/tasks")).json()["tasks"]
        executor.gate.set()
        await running

    assert (entry["unsteerable"], entry["steerable"]) == (reason, reason is None)


async def test_steer_task_without_id_is_accepted_and_keeps_no_record():
    executor = GatedExecutor()
    app, runtime = make_app(executor)

    async with client(app) as http:
        running = invoke(http)
        await executor.running.wait()
        ref = await only_ref(http)
        accepted = await http.post(f"/v1/tasks/{ref}/steer", json=STEER)
        executor.gate.set()
        await running

    assert (accepted.status_code, accepted.json()) == (202, {"status": "queued"})
    assert "steer_id" not in executor.steers[0]
    assert runtime._steer_records == {}


async def test_tasks_canceled_task_leaves_the_list():
    executor = GatedExecutor()
    app, _runtime = make_app(executor)

    async with client(app) as http:
        running = invoke(http)
        await executor.running.wait()
        await http.post("/v1/cancel/task-0001")
        result = (await running).json()
        listed = (await http.get("/v1/tasks")).json()

    assert result["status"] == "canceled"
    assert listed == {"tasks": []}


async def test_legacy_steer_accepted_after_the_task_ended_is_dropped_task_ended():
    """끝난 태스크의 steer 를 실행기가 받아도 (커스텀 실행기) 기록이 queued 로 남지 않는다."""
    executor = GatedExecutor()
    executor.gate.set()
    app, runtime = make_app(executor)

    async with client(app) as http:
        await http.post("/v1/invoke", json=make_task().model_dump(mode="json"))
        accepted = await http.post("/v1/steer/task-0001", json={**STEER, "id": "late-1"})
        record = (await http.get("/v1/steers/late-1")).json()

    assert accepted.status_code == 200
    assert (record["state"], record["reason"], record["ref"]) == ("dropped", "task_ended", None)
    assert runtime._queued_steers == {}


async def test_steer_records_at_one_boundary_are_all_applied_when_the_stream_consumer_leaves():
    """같은 user 턴에 든 개입은 첫 SteerEvent 뒤 소비자가 떠나도 전부 applied 다."""
    executor, _model, tools = make_executor()
    runtime = AgentRuntime(agent="researcher", executor=executor)

    async def both() -> None:
        for steer_id in ("a-1", "a-2"):
            await runtime.steer("task-0001", "narrow it", by="alice", steer_id=steer_id)

    tools.hook = both

    async def consume() -> None:
        stream = executor.stream(make_task())
        async for event in stream:
            if isinstance(event, SteerEvent):
                break
        await stream.aclose()

    # 추적표에 올려 둔다 — 소비자가 끝나면 정리 콜백이 남은 queued 를 task_ended 로 접는다
    consumer = asyncio.create_task(consume())
    runtime.track(make_task(), consumer)
    await consumer
    await asyncio.sleep(0)  # done 콜백이 도는 한 턴

    records = [runtime.steer_record(i) for i in ("a-1", "a-2")]
    assert [(r.state, r.turn) for r in records] == [("applied", 0), ("applied", 0)]


async def test_steer_records_at_a_final_boundary_are_all_applied_when_the_stream_consumer_leaves():
    """최종 응답 경계도 — 첫 SteerEvent 뒤 소비자가 떠나도 같은 user 턴의 개입은 전부 applied."""
    executor, model, _tools = make_executor()
    runtime = AgentRuntime(agent="researcher", executor=executor)

    async def both() -> None:
        model.during_final = None
        for steer_id in ("f-1", "f-2"):
            await runtime.steer("task-0001", "narrow it", by="alice", steer_id=steer_id)

    model.during_final = both

    async def consume() -> None:
        stream = executor.stream(make_task())
        async for event in stream:
            if isinstance(event, SteerEvent):
                break
        await stream.aclose()

    consumer = asyncio.create_task(consume())
    runtime.track(make_task(), consumer)
    await consumer
    await asyncio.sleep(0)  # done 콜백이 도는 한 턴

    records = [runtime.steer_record(i) for i in ("f-1", "f-2")]
    assert [(r.state, r.turn) for r in records] == [("applied", 1), ("applied", 1)]


async def test_steer_records_merged_into_the_opening_are_all_applied_when_the_consumer_leaves():
    """빈 최종 응답을 지우고 opening 에 합치는 경로도 — 소비자가 떠나도 두 기록 모두 applied."""
    model = FakeModel([text(""), text("done")])
    executor = Executor(
        agent="researcher",
        model=model,
        tools=FakeTools(),
        render=async_render(lambda task: "prompt"),
    )
    runtime = AgentRuntime(agent="researcher", executor=executor)
    first_call = model.run

    async def run(system, messages, tools):
        response = await first_call(system, messages, tools)
        if len(model.requests) == 1:
            for steer_id in ("m-1", "m-2"):
                await runtime.steer("task-0001", "narrow it", by="alice", steer_id=steer_id)
        return response

    model.run = run

    async def consume() -> None:
        stream = executor.stream(make_task())
        async for event in stream:
            if isinstance(event, SteerEvent):
                break
        await stream.aclose()

    consumer = asyncio.create_task(consume())
    runtime.track(make_task(), consumer)
    await consumer
    await asyncio.sleep(0)  # done 콜백이 도는 한 턴

    records = [runtime.steer_record(i) for i in ("m-1", "m-2")]
    assert [(r.state, r.turn) for r in records] == [("applied", 0), ("applied", 0)]
