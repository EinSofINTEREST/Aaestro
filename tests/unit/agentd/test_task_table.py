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

from aaestro.agentd.executor import Executor, UserTurn
from aaestro.agentd.server import MAX_STEER_RECORDS, AgentRuntime, create_app
from aaestro.core.agent import TaskResult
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


async def test_steer_record_queued_when_the_task_ends_is_dropped_task_ended():
    """기본 실행기 — 마지막 모델 호출 도중의 지시는 반영되지 못하고 끝난다."""
    executor, model, _tools = make_executor()
    app, _runtime = make_app(executor)

    async with client(app) as http:

        async def steer_late() -> None:
            ref = await only_ref(http)
            await http.post(f"/v1/tasks/{ref}/steer", json={**STEER, "id": "late"})

        model.during_final = steer_late
        await http.post("/v1/invoke", json=make_task().model_dump(mode="json"))
        record = (await http.get("/v1/steers/late")).json()

    assert (record["state"], record["reason"]) == ("dropped", "task_ended")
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
