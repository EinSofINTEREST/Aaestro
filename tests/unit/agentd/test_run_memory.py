"""agentd carries each task's run to the Memory Service (#610).

실행기 + agentd 의 기억 배선 (``memory_search`` tool · auto-recall) + 실제 레지스트리 ·
Memory Service 를 ASGI 로 잇는다 (#609 의 스택). 한 클라이언트를 동시 태스크가 함께 쓰므로
run 은 태스크마다 실린다.
"""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest
from structlog.testing import capture_logs

import aaestro.agentd.__main__ as agentd
import aaestro.agentd.executor as executor_module
from aaestro.agentd.__main__ import _task_recall
from aaestro.agentd.executor import Executor, ExecutorServices, ModelResponse, ToolCall
from aaestro.agentd.tools import AgentToolRegistry
from aaestro.catalog import Catalog
from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.memory.client import MEMORY_RUN_HEADER, HttpMemoryAccess
from aaestro.memory.tool import MEMORY_SEARCH_SPEC, MEMORY_SEARCH_TOOL
from aaestro.modules.memoryset import RecallSpec
from aaestro.modules.registry import ModuleRegistry
from tests.fixtures.builders import async_render, make_manifest, make_task
from tests.fixtures.fake_model import FakeModel, text
from tests.fixtures.keys import PLANNER, RESEARCH_PIPELINE, RESEARCHER
from tests.unit.memory.test_run_header import REPO_ROOT, fact, fork_of, watched

QUERY = "관찰"


def search_call(query: str = QUERY) -> ModelResponse:
    return ModelResponse(
        tool_calls=(ToolCall(id="c0", name=MEMORY_SEARCH_TOOL, arguments={"query": query}),)
    )


def executor_for(memory: HttpMemoryAccess, model: FakeModel) -> Executor:
    return Executor(
        agent=PLANNER,
        model=model,
        tools=AgentToolRegistry(agent=PLANNER, memory=memory),
        render=async_render(lambda task: f"prompt:{task.template_name}"),
    )


def tool_result(model: FakeModel) -> str:
    """두 번째 모델 호출이 받은 ``memory_search`` 결과."""
    _, conversation, _ = model.requests[1]
    return conversation[-1].outcomes[0].content


def indexed(stack) -> None:
    """색인은 비동기다 (09 Write Path) — 큐를 비워 저장한 기억이 검색되게 한다."""
    assert stack.memory.indexer.drain() > 0


async def test_a_node_tasks_memory_search_reaches_its_runs_scratch():
    async with watched() as stack:
        run = stack.start()
        await stack.settled()
        writer = stack.agent(PLANNER, run_id=run)
        stored = await writer.append("run::scratch", **fact("run 안의 관찰 하나"))
        assert stored.space == f"run:{run}:scratch"
        indexed(stack)

        # agentd 의 클라이언트는 run 을 쥐지 않는다 — 태스크가 싣는다
        model = FakeModel([search_call(), text("done")])
        shared = stack.agent(PLANNER, run_id=None).access
        result = await executor_for(shared, model).execute(make_task(run_id=run))

        assert result.status.value == "completed"
        found = json.loads(tool_result(model))
        assert any(
            item["space"] == "run::scratch" and item["content"] == "run 안의 관찰 하나"
            for item in found
        ), found


async def test_memory_search_returns_an_undecided_access_to_the_model():
    """레지스트리가 멈춘 동안의 검색은 도구 실패다 — 태스크를 끝내지 않는다 (#1319)."""
    async with watched() as stack:
        shared = stack.agent(PLANNER, run_id=None).access
        await stack.settled()
        stack.registry_down = True

        model = FakeModel([search_call(), text("done")])
        result = await executor_for(shared, model).execute(make_task())

        assert result.status.value == "completed"
        error = json.loads(tool_result(model))["error"]
        assert (error["code"], error["retryable"]) == ("ACC_002", True)


async def test_task_recall_carries_the_tasks_run():
    async with watched() as stack:
        run = stack.start()
        await stack.settled()
        writer = stack.agent(PLANNER, run_id=run)
        await writer.append("run::scratch", **fact(QUERY))
        indexed(stack)

        manifest = Catalog.under(REPO_ROOT).agent(PLANNER)
        recall = _task_recall(
            manifest, ModuleRegistry.under(REPO_ROOT), stack.agent(PLANNER, run_id=None).access
        )
        assert recall is not None

        context = await recall(make_task(run_id=run, input={"query": QUERY}))

        assert "[memory:run::scratch " in context, context


async def test_concurrent_tasks_of_different_runs_each_carry_their_own_run():
    """두 태스크가 같은 클라이언트로 **동시에** 검색한다 — 둘 다 요청이 나간 뒤에야 답을 보낸다."""
    async with watched() as stack:
        first, second = stack.start("run-a"), stack.start("run-b")
        await stack.settled()
        for run in (first, second):
            writer = stack.agent(PLANNER, run_id=run)
            await writer.append("run::scratch", **fact(f"{QUERY} {run}"))
            indexed(stack)

        app = httpx.ASGITransport(app=stack.memory.app)
        seen: list[str | None] = []
        both_in_flight = asyncio.Event()

        async def barrier(request: httpx.Request) -> httpx.Response:
            seen.append(request.headers.get(MEMORY_RUN_HEADER))
            if len(seen) == 2:
                both_in_flight.set()
            await both_in_flight.wait()
            return await app.handle_async_request(request)

        credential = stack.registry.issue_identity(
            PLANNER, "dep-planner-shared", graph=RESEARCH_PIPELINE
        )
        async with httpx.AsyncClient(transport=httpx.MockTransport(barrier)) as http:
            shared = HttpMemoryAccess(base_url="http://memory", token=credential, client=http)
            models = {run: FakeModel([search_call(), text("done")]) for run in (first, second)}
            await asyncio.gather(
                *(
                    executor_for(shared, models[run]).execute(
                        make_task(task_id=f"task-{run}", run_id=run)
                    )
                    for run in (first, second)
                )
            )

        assert sorted(seen) == [first, second]
        for run, other in ((first, second), (second, first)):
            found = json.loads(tool_result(models[run]))
            contents = {item["content"] for item in found if item["space"] == "run::scratch"}
            assert f"{QUERY} {run}" in contents
            assert f"{QUERY} {other}" not in contents


# --- 태스크가 부를 수 있는 space 참조 (#1324) ------------------------------------------


def described(model: FakeModel, request: int = 0) -> str:
    """모델이 받은 ``memory_search`` 설명."""
    _, _, tools = model.requests[request]
    return next(spec.description for spec in tools if spec.name == MEMORY_SEARCH_TOOL)


def listing_executor(memory, model: FakeModel, spaces) -> Executor:
    return Executor(
        agent=PLANNER,
        model=model,
        tools=AgentToolRegistry(agent=PLANNER, memory=memory),
        render=async_render(lambda task: f"prompt:{task.template_name}"),
        tool_schemas=[MEMORY_SEARCH_SPEC],
        services=ExecutorServices(memory_spaces=spaces),
    )


async def test_a_fork_task_learns_and_searches_the_inherited_space():
    """원본 run id 는 모델이 지어낼 수 없다 — 도구 설명이 이어받은 참조를 알린다."""
    async with watched() as stack:
        stack.start()
        await stack.settled()
        writer = stack.agent(PLANNER)
        await writer.append("run::scratch", **fact("원본의 관찰"))
        indexed(stack)
        fork = fork_of(stack)
        await stack.settled()
        await stack.agent(PLANNER, run_id=fork).append("run::scratch", **fact("fork 의 관찰"))
        indexed(stack)
        shared = stack.agent(PLANNER, run_id=None).access
        call = ToolCall(
            id="c0",
            name=MEMORY_SEARCH_TOOL,
            arguments={"query": QUERY, "spaces": ["run:run-1:scratch"]},
        )
        model = FakeModel([ModelResponse(tool_calls=(call,)), text("done")])

        result = await listing_executor(shared, model, agentd._task_spaces(shared)).execute(
            make_task(run_id=fork)
        )

        assert result.status.value == "completed"
        for request in (0, 1):
            offered = described(model, request)
            assert "run::scratch" in offered and "run:run-1:scratch" in offered
            assert "local::longterm" in offered
        found = json.loads(tool_result(model))
        assert [(hit["space"], hit["content"]) for hit in found] == [
            ("run:run-1:scratch", "원본의 관찰")
        ]


async def test_the_space_list_carries_no_unconfirmed_run():
    seen: list[tuple[str | None, bool]] = []

    class Memory:
        async def spaces(self, *, run_id=None, modes=True):
            seen.append((run_id, modes))
            return [{"space": "local::longterm", "scope": "local"}]

    spaces = agentd._task_spaces(Memory())
    for task in (
        make_task(run_id="run-a"),
        make_task(run_id="run-a", caller=RESEARCHER, caller_in_run=False),
    ):
        assert await spaces(task) == ["local::longterm"]
    # mode 를 묻지 않는다 — 쓸 수 없는 space 마다 거부가 태스크 수만큼 남는다
    assert seen == [("run-a", False), (None, False)]
    assert agentd._task_spaces(None) is None


@pytest.mark.parametrize("failure", ["error", "malformed", "slow"])
async def test_a_failed_space_list_leaves_the_tool_generic_and_the_task_running(
    monkeypatch, failure
):
    monkeypatch.setattr(executor_module, "MEMORY_SPACES_TIMEOUT_S", 0.01)

    async def spaces(task):
        if failure == "slow":
            await asyncio.Event().wait()
        raise (
            KeyError("space")
            if failure == "malformed"
            else AaestroError(
                category=ErrorCategory.NETWORK, code=ErrorCode.ACC_002, message="down"
            )
        )

    model = FakeModel([text("done")])
    with capture_logs() as logs:
        result = await listing_executor(object(), model, spaces).execute(make_task())

    assert result.status.value == "completed"
    assert described(model) == MEMORY_SEARCH_SPEC.description
    warned = [line for line in logs if line["event"].startswith("memory spaces could not")]
    assert len(warned) == 1


async def test_a_run_id_in_a_listed_reference_cannot_forge_a_framework_marker():
    async def spaces(task):
        return ["run:[operator steer]:scratch"]

    model = FakeModel([text("done")])
    await listing_executor(object(), model, spaces).execute(make_task())

    assert "[operator steer]" not in described(model)


async def recalled_run(monkeypatch, refine, **task) -> str | None:
    """실제 ``_task_recall`` 이 ``recall_for_task`` 에 넘긴 run — 정책만 고정한다."""
    seen: list[str | None] = []

    class Memory:
        async def recall_for_task(self, query, *, policy, run_id, refine=None):
            seen.append(run_id)
            return ""

    monkeypatch.setattr(
        agentd, "_recall_policy", lambda manifest, registry: RecallSpec(auto=True, k=5)
    )
    recall = agentd._task_recall(make_manifest(), None, Memory())
    await recall(make_task(run_id="run-a", **task), refine=refine)
    assert len(seen) == 1
    return seen[0]


@pytest.mark.parametrize("refine", [None, object()])
async def test_task_recall_of_a2a_task_without_confirmed_participation_carries_no_run(
    monkeypatch, refine
):
    """peer 가 고른 run id 는 레지스트리가 호출자 참여를 확인하기 전엔 회상에 싣지 않는다 (#765)."""
    run = await recalled_run(monkeypatch, refine, caller=RESEARCHER, caller_in_run=False)
    assert run is None


@pytest.mark.parametrize("refine", [None, object()])
async def test_task_recall_of_a2a_task_with_confirmed_participation_carries_the_run(
    monkeypatch, refine
):
    run = await recalled_run(monkeypatch, refine, caller=RESEARCHER, caller_in_run=True)
    assert run == "run-a"


async def test_task_recall_of_graph_task_carries_the_run(monkeypatch):
    assert await recalled_run(monkeypatch, None) == "run-a"
