"""Skills and custom executors write memory as their task's run (#695).

실행기 + agentd tool 레지스트리 + 실제 레지스트리 · Memory Service 를 ASGI 로 잇는다 (#609 스택).
skill 은 ``ctx.memory.append`` 만 부르고 run 은 넘기지 않는다 — 배선이 태스크의 run 을 싣는다.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json

import pytest

from aaestro.agentd import __main__ as agentd_main
from aaestro.agentd.executor import Executor, ModelResponse, ToolCall
from aaestro.agentd.tools import AgentToolRegistry
from aaestro.catalog import Catalog
from aaestro.core.agent import TaskMemory
from aaestro.core.errors import AaestroError, ErrorCode
from aaestro.core.skill import SkillContext, SkillSpec
from tests.fixtures.builders import async_render, make_task
from tests.fixtures.fake_model import FakeModel, text
from tests.fixtures.keys import PLANNER, RESEARCHER
from tests.unit.agentd.test_run_memory import indexed
from tests.unit.agentd.test_tools import LoadedSkill, Skillset
from tests.unit.memory.test_run_header import REPO_ROOT, fact, watched

REMEMBER = SkillSpec(
    name="remember",
    description="기억한다",
    parameters={"type": "object", "properties": {"space": {"type": "string"}}},
)


def remember_call(space: str, call_id: str) -> ModelResponse:
    return ModelResponse(
        tool_calls=(ToolCall(id=call_id, name="remember", arguments={"space": space}),)
    )


def executor_with(memory, model: FakeModel, stored: list) -> Executor:
    async def remember(ctx: SkillContext, space: str) -> str:
        entry = await ctx.memory.append(space, kind="fact", content=f"skill {space}")
        stored.append(entry)
        return entry.entry_id

    return Executor(
        agent=PLANNER,
        model=model,
        tools=AgentToolRegistry(
            agent=PLANNER, skillsets=[Skillset(LoadedSkill(REMEMBER, remember))], memory=memory
        ),
        render=async_render(lambda task: f"prompt:{task.template_name}"),
    )


async def test_a_skill_appends_to_its_runs_space_and_local_space_with_the_tasks_run():
    async with watched() as stack:
        run = stack.start()
        await stack.settled()
        # agentd 의 클라이언트는 run 을 쥐지 않는다 — 태스크가 싣는다
        shared = stack.agent(PLANNER, run_id=None).access
        model = FakeModel(
            [
                remember_call("run::scratch", "c0"),
                remember_call("local::longterm", "c1"),
                text("done"),
            ]
        )
        stored: list = []

        result = await executor_with(shared, model, stored).execute(make_task(run_id=run))

        assert result.status.value == "completed"
        assert [entry.space for entry in stored] == [
            f"run:{run}:scratch",
            f"local:{PLANNER}:longterm",
        ]
        assert all(entry.source.run_id == run for entry in stored), stored
        assert all(entry.source.agent == PLANNER for entry in stored)


async def test_a_custom_executor_appends_through_its_agent_context_with_the_tasks_run():
    async with watched() as stack:
        run = stack.start()
        await stack.settled()
        shared = stack.agent(PLANNER, run_id=None).access
        base = Catalog.under(REPO_ROOT).agent(PLANNER)
        manifest = base.model_copy(
            update={
                "spec": base.spec.model_copy(
                    update={"entrypoint": "tests.fixtures.custom_agents.valid:MemoryWriter"}
                )
            }
        )

        executor = await agentd_main.build_executor(manifest, memory=shared)
        stored = await executor.execute(
            make_task(run_id=run, input={"spaces": ["run::scratch", "local::longterm"]})
        )

        assert executor.ctx.agent == PLANNER
        assert [entry.space for entry in stored] == [
            f"run:{run}:scratch",
            f"local:{PLANNER}:longterm",
        ]
        assert all(entry.source.run_id == run for entry in stored), stored


def custom_manifest(entrypoint: str):
    base = Catalog.under(REPO_ROOT).agent(PLANNER)
    return base.model_copy(
        update={
            "spec": base.spec.model_copy(
                update={"entrypoint": f"tests.fixtures.custom_agents.valid:{entrypoint}"}
            )
        }
    )


class Recording:
    """기록하는 ``MemoryAccess`` 대역 — 호출 인자와 ``aclose`` 를 남긴다."""

    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.closed = 0

    async def search(self, query, **kwargs):
        self.calls.append(kwargs)
        return []

    async def append(self, space, **kwargs):
        self.calls.append(kwargs)

    async def aclose(self) -> None:
        self.closed += 1


@pytest.mark.parametrize("memory", [None, "recording"])
async def test_a_failing_custom_initialize_refuses_to_start_and_closes_its_memory(memory):
    access = Recording() if memory else None

    with pytest.raises(AaestroError) as exc_info:
        await agentd_main.build_executor(custom_manifest("FailingInitialize"), memory=access)

    assert exc_info.value.code == ErrorCode.CFG_001
    assert exc_info.value.details["reason"] == "RuntimeError"
    if access is not None:
        assert access.closed == 1, "기동이 막혀도 열린 커넥션을 두고 끝내지 않는다 (#321)"


@pytest.mark.parametrize("memory", [None, "recording"])
async def test_shutdown_closes_the_memory_handed_to_a_custom_executor(memory):
    access = Recording() if memory else None
    executor = await agentd_main.build_executor(custom_manifest("MemoryWriter"), memory=access)

    await agentd_main._close_wiring(executor, memory=access)  # noqa: SLF001

    if access is not None:
        assert access.closed == 1


async def test_task_memory_refuses_a_caller_chosen_run():
    """run 은 태스크가 정한다 — skill 이 다른 run 을 대면 요청 전에 거절한다."""
    access = Recording()
    memory = TaskMemory(access, "run-1")

    for call in (
        memory.append("run::scratch", kind="fact", content="x", run_id="run-2"),
        memory.search("x", run_id="run-2"),
    ):
        with pytest.raises(AaestroError) as exc_info:
            await call
        assert exc_info.value.code == ErrorCode.VAL_002
    assert access.calls == []

    await memory.search("x", k=3)
    assert access.calls == [{"run_id": "run-1", "k": 3}]


async def test_skills_see_no_memory_without_memory_access():
    seen: list = []

    async def peek(ctx: SkillContext, space: str) -> str:
        seen.append(ctx.memory)
        return "ok"

    registry = AgentToolRegistry(agent=PLANNER, skillsets=[Skillset(LoadedSkill(REMEMBER, peek))])
    await registry.call(
        "remember",
        {"space": "x"},
        SkillContext(agent="a", task_id="t", run_id="r", memory_run_id="r"),
    )

    assert seen == [None]


async def test_memory_append_is_not_a_model_tool():
    """모델 도구 ``memory_append`` 는 열지 않는다 (사용자 결정 2026-11-26)."""
    registry = AgentToolRegistry(agent=PLANNER, memory=object())

    with pytest.raises(AaestroError) as exc_info:
        await registry.call(
            "memory_append", {}, SkillContext(agent="a", task_id="t", run_id="r", memory_run_id="r")
        )

    assert exc_info.value.code == ErrorCode.MOD_001


async def test_concurrent_tasks_sharing_one_registry_each_append_with_their_own_run():
    """한 레지스트리를 동시 태스크가 함께 쓴다 — 서로 양보하며 교차해도 run 이 섞이지 않는다."""
    access = Recording()
    entered = 0
    both_in = asyncio.Event()

    async def remember(ctx: SkillContext, space: str) -> str:
        nonlocal entered
        entered += 1
        if entered == 2:
            both_in.set()
        await both_in.wait()  # 둘 다 skill 안에 들어온 뒤에 쓴다
        await ctx.memory.append(space, kind="fact", content=ctx.task_id)
        return "ok"

    registry = AgentToolRegistry(
        agent=PLANNER, skillsets=[Skillset(LoadedSkill(REMEMBER, remember))], memory=access
    )
    await asyncio.gather(
        *(
            registry.call(
                "remember",
                {"space": "run::scratch"},
                SkillContext(agent=PLANNER, task_id=t, run_id=r, memory_run_id=r),
            )
            for t, r in (("task-a", "run-a"), ("task-b", "run-b"))
        )
    )

    assert sorted((call["content"], call["run_id"]) for call in access.calls) == [
        ("task-a", "run-a"),
        ("task-b", "run-b"),
    ]


async def test_a_skills_search_sees_its_tasks_run_space():
    async with watched() as stack:
        run = stack.start()
        await stack.settled()
        await stack.agent(PLANNER, run_id=run).append("run::scratch", **fact("run 안의 관찰 하나"))
        indexed(stack)
        found: list = []

        async def recall(ctx: SkillContext, space: str) -> str:
            hits = await ctx.memory.search("관찰", spaces=[space])
            found.extend(hits)
            return json.dumps([hit.space for hit in hits])

        shared = stack.agent(PLANNER, run_id=None).access
        executor = Executor(
            agent=PLANNER,
            model=FakeModel([remember_call("run::scratch", "c0"), text("done")]),
            tools=AgentToolRegistry(
                agent=PLANNER,
                skillsets=[Skillset(LoadedSkill(REMEMBER, recall))],
                memory=shared,
            ),
            render=async_render(lambda task: f"prompt:{task.template_name}"),
        )

        result = await executor.execute(make_task(run_id=run))

        assert result.status.value == "completed"
        assert any(
            hit.entry.space == f"run:{run}:scratch" and hit.entry.content == "run 안의 관찰 하나"
            for hit in found
        ), found


async def test_an_a2a_tasks_skill_writes_without_the_run_the_peer_chose():
    """A2A 로 받은 태스크의 run 은 peer 가 고른 값이다 — 진행 중이고 이 에이전트가 노드인 run 이어도
    그 run space 에 쓰지 못하고, local 쓰기의 출처에도 그 run 이 남지 않는다."""
    async with watched() as stack:
        run = stack.start()
        await stack.settled()
        outcomes: dict = {}

        async def remember(ctx: SkillContext, space: str) -> str:
            try:
                outcomes[space] = await ctx.memory.append(space, kind="fact", content=space)
            except AaestroError as err:
                outcomes[space] = err
            return "ok"

        shared = stack.agent(PLANNER, run_id=None).access
        model = FakeModel(
            [
                remember_call("local::longterm", "c0"),
                remember_call("run::scratch", "c1"),
                text("done"),
            ]
        )
        executor = Executor(
            agent=PLANNER,
            model=model,
            tools=AgentToolRegistry(
                agent=PLANNER,
                skillsets=[Skillset(LoadedSkill(REMEMBER, remember))],
                memory=shared,
            ),
            render=async_render(lambda task: f"prompt:{task.template_name}"),
        )

        result = await executor.execute(make_task(run_id=run, caller=RESEARCHER))

        assert result.status.value == "completed"
        local = outcomes["local::longterm"]
        assert local.space == f"local:{PLANNER}:longterm"
        assert local.source.run_id is None
        refused = outcomes["run::scratch"]
        assert isinstance(refused, AaestroError), refused
        assert refused.code == ErrorCode.MEM_001


@pytest.mark.parametrize(
    ("caller", "caller_in_run", "carried"),
    [
        (None, False, "run-1"),  # 그래프 · direct 태스크
        (RESEARCHER, True, "run-1"),  # 레지스트리가 호출자의 run 참여를 확인한 위임 (#765)
        (RESEARCHER, False, None),  # 확인되지 않은 위임 — peer 가 고른 run 이다
    ],
)
async def test_a_skill_and_memory_search_carry_the_run_only_when_it_is_trusted(
    caller, caller_in_run, carried
):
    access = Recording()

    async def remember(ctx: SkillContext, space: str) -> str:
        await ctx.memory.append(space, kind="fact", content="x")
        return "ok"

    model = FakeModel(
        [
            remember_call("run::scratch", "c0"),
            ModelResponse(
                tool_calls=(ToolCall(id="c1", name="memory_search", arguments={"query": "x"}),)
            ),
            text("done"),
        ]
    )
    executor = Executor(
        agent=PLANNER,
        model=model,
        tools=AgentToolRegistry(
            agent=PLANNER, skillsets=[Skillset(LoadedSkill(REMEMBER, remember))], memory=access
        ),
        render=async_render(lambda task: f"prompt:{task.template_name}"),
    )

    result = await executor.execute(
        make_task(run_id="run-1", caller=caller, caller_in_run=caller_in_run)
    )

    assert result.status.value == "completed"
    assert [call["run_id"] for call in access.calls] == [carried, carried]


def test_task_memory_exposes_neither_its_client_nor_its_run_flag():
    """skill 이 ``ctx.memory.access`` 나 ``dataclasses.replace`` 로 run 을 되돌리지 못한다."""
    memory = TaskMemory(Recording(), "run-1", binds_run=False)

    assert not hasattr(memory, "access")
    assert not hasattr(memory, "binds_run")
    assert not dataclasses.is_dataclass(memory)
    with pytest.raises(TypeError):
        dataclasses.replace(memory, binds_run=True)


async def test_an_unbound_task_memory_reads_and_writes_without_the_run():
    access = Recording()
    memory = TaskMemory(access, "run-1", binds_run=False)

    await memory.search("x")
    await memory.append("run::scratch", kind="fact", content="x")

    assert [call["run_id"] for call in access.calls] == [None, None]


async def test_a_custom_executor_writes_an_a2a_task_without_the_peers_run():
    async with watched() as stack:
        run = stack.start()
        await stack.settled()
        shared = stack.agent(PLANNER, run_id=None).access
        executor = await agentd_main.build_executor(custom_manifest("MemoryWriter"), memory=shared)

        [local] = await executor.execute(
            make_task(run_id=run, caller=RESEARCHER, input={"spaces": ["local::longterm"]})
        )
        with pytest.raises(AaestroError) as exc_info:
            await executor.execute(
                make_task(run_id=run, caller=RESEARCHER, input={"spaces": ["run::scratch"]})
            )

        assert local.space == f"local:{PLANNER}:longterm"
        assert local.source.run_id is None
        assert exc_info.value.code == ErrorCode.MEM_001


async def test_an_a2a_tasks_skill_search_does_not_see_the_peers_run_space():
    """peer 가 고른 run 은 진행 중이고 이 에이전트가 노드인 run 이어도 검색에 실리지 않는다.

    같은 색인 상태에서 caller 없는 태스크는 그 run space 를 보므로, 못 보는 것은 색인 지연이 아니다.
    """
    async with watched() as stack:
        run = stack.start()
        await stack.settled()
        writer = stack.agent(PLANNER, run_id=run)
        await writer.append("run::scratch", **fact("run 안의 관찰 하나"))
        await writer.append("local::longterm", **fact("local 의 관찰 하나"))
        indexed(stack)
        seen: dict = {}

        async def recall(ctx: SkillContext, space: str) -> str:
            hits = await ctx.memory.search("관찰")
            try:
                scoped = await ctx.memory.search("관찰", spaces=[space])
            except AaestroError as err:
                scoped = err
            seen[ctx.task_id] = ({(hit.space, hit.entry.content) for hit in hits}, scoped)
            return "ok"

        shared = stack.agent(PLANNER, run_id=None).access
        executor = Executor(
            agent=PLANNER,
            model=FakeModel(
                [
                    remember_call("run::scratch", "c0"),
                    text("done"),
                    remember_call("run::scratch", "c1"),
                    text("done"),
                ]
            ),
            tools=AgentToolRegistry(
                agent=PLANNER,
                skillsets=[Skillset(LoadedSkill(REMEMBER, recall))],
                memory=shared,
            ),
            render=async_render(lambda task: f"prompt:{task.template_name}"),
        )

        await executor.execute(make_task(task_id="graph-task", run_id=run))
        await executor.execute(make_task(task_id="peer-task", run_id=run, caller=RESEARCHER))

        run_hit = ("run::scratch", "run 안의 관찰 하나")
        local_hit = ("local::longterm", "local 의 관찰 하나")
        graph_hits, graph_scoped = seen["graph-task"]
        peer_hits, peer_scoped = seen["peer-task"]
        assert {run_hit, local_hit} <= graph_hits, graph_hits
        assert [hit.space for hit in graph_scoped] == ["run::scratch"]
        assert local_hit in peer_hits, peer_hits
        assert run_hit[1] not in {content for _, content in peer_hits}, peer_hits
        # run 없는 요청에서 run 참조는 닿는 space 가 없다 — 서비스가 거부한다
        assert isinstance(peer_scoped, AaestroError), peer_scoped
        assert peer_scoped.code == ErrorCode.MEM_001
