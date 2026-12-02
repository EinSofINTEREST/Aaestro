"""Per-node pass counts (``_iterations``) — scope and channel (#782).

``max_iterations`` 는 그래프 실행 한 번 (mission run · service iteration 하나) 안의 통과
상한이다 (04 Graph Rules 3). service 가 끝난 iteration 의 state 를 다음 입력으로 쓰면서 카운트가
이월되어, 한 iteration 에 한 번만 순환하는 그래프가 몇 iteration 뒤 ``GRAPH_004`` 로 멈췄다.
"""

from __future__ import annotations

import asyncio
from typing import Any, TypedDict

import pytest
from langgraph.checkpoint.memory import MemorySaver

from aaestro.core.agent import TaskResult
from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.core.topology import GraphTopology
from aaestro.orchestrator import builder as builder_module
from aaestro.orchestrator import run as run_module
from aaestro.orchestrator.builder import TASK_SCOPE_KEY, build_graph, task_scope
from aaestro.orchestrator.run import RunStatus, iteration_thread
from aaestro.orchestrator.submit import RunSubmitter, _iteration_input
from tests.fixtures.topologies import make_mission, make_service, mission_dict

LIMIT = 3
ITERATIONS = 2 * LIMIT  # 상한보다 충분히 많이 — 이월되면 상한 안에 멈춘다
ONE_LOOP = {"watcher": 2, "notifier": 2}  # 한 번 되돌아간 실행의 노드별 통과 수


async def no_sleep(_delay: float) -> None:
    """idle backoff 를 즉시 통과시킨다 — 06 은 실제 sleep 을 금지한다."""


class LoopRuntime:
    """notifier 가 실행 하나 안에서 ``loops`` 번 되돌아가게 한다.

    입력 ``new_items`` 의 길이로 몇 번째 통과인지 안다 — 실행마다 결정적이다.
    """

    def __init__(self, loops: int = 1, *, fail_watcher_at: int | None = None) -> None:
        self.loops = loops
        self.fail_watcher_at = fail_watcher_at
        self.calls: list[tuple[str, str]] = []

    async def invoke(self, node: Any, task: Any) -> TaskResult:
        self.calls.append((node.id, task.task_id))
        if node.id == "watcher" and len(self.calls) == self.fail_watcher_at:
            raise AaestroError(
                category=ErrorCategory.GRAPH,
                code=ErrorCode.GRAPH_002,
                message="node execution failed",
            )
        if node.id == "notifier":
            seen = list(task.input.get("new_items") or [])
            items = [*seen, "x"] if len(seen) < self.loops else []
            return TaskResult.completed(task, output={"new_items": items})
        return TaskResult.completed(task, output={})


def _cyclic(**overrides: Any) -> dict[str, Any]:
    return {
        "nodes": [
            {"id": "watcher", "agent": "agents/feed-watcher@0.1.0"},
            {
                "id": "notifier",
                "agent": "agents/notifier@0.1.0",
                "input_map": {"new_items": "state.new_items"},
                "output_map": {"new_items": "output.new_items"},
            },
        ],
        "edges": [
            {"from": "START", "to": "watcher"},
            {"from": "watcher", "to": "notifier"},
            {
                "from": "notifier",
                "to": "watcher",
                "condition": "state.new_items",
                "max_iterations": LIMIT,
            },
            {"from": "notifier", "to": "END"},
        ],
        **overrides,
    }


def cyclic_service(**service: Any) -> GraphTopology:
    return make_service(**_cyclic(), **({"service": service} if service else {}))


def cyclic_mission() -> GraphTopology:
    return make_mission(state={"schema": "aaestro.graphs.schemas:FeedMonitorState"}, **_cyclic())


async def iteration_counts(sub: RunSubmitter, topology: GraphTopology, run_id: str, n: int):
    graph = build_graph(topology, sub.runtime, checkpointer=sub.checkpointer)
    counts = []
    for i in range(n):
        snapshot = await graph.aget_state(
            {"configurable": {"thread_id": iteration_thread(run_id, i)}}
        )
        counts.append(snapshot.values.get("_iterations"))
    return counts


class _LastValueChannels(TypedDict, total=False):
    """#782 이전의 예약 채널 — reducer 없는 LastValue ``_iterations``."""

    _iterations: dict[str, int]
    _run_id: str
    _trace_id: str


# --- A · B: service 는 iteration 마다 0 에서 센다 ------------------------------


async def test_service_cycle_counts_restart_every_iteration():
    sub = RunSubmitter(runtime=LoopRuntime(), checkpointer=MemorySaver())
    topology = cyclic_service()

    handle = await sub.start_service(
        topology, {"feeds": []}, max_iterations=ITERATIONS, sleep=no_sleep
    )
    await asyncio.wait_for(sub.services[handle.run_id], timeout=10)

    assert handle.status is RunStatus.STOPPED
    assert handle.failure_streak == 0
    assert handle.iteration == ITERATIONS
    assert (
        await iteration_counts(sub, topology, handle.run_id, ITERATIONS) == [ONE_LOOP] * ITERATIONS
    )


async def test_resumed_service_cycle_counts_restart_every_iteration():
    """끝까지 간 iteration 의 출력에서 잇는 재개 — 그 출력의 checkpoint 에는 카운트가 남아 있다."""
    sub = RunSubmitter(runtime=LoopRuntime(), checkpointer=MemorySaver())
    topology = cyclic_service()
    first = await sub.start_service(
        topology, {"feeds": []}, run_id="svc", max_iterations=ITERATIONS, sleep=no_sleep
    )
    await asyncio.wait_for(sub.services[first.run_id], timeout=10)
    # 마지막 checkpoint 가 끝난 iteration 인 채 재개 대상이 된 run (iteration 사이에 죽은 소유자와
    # 같은 이어갈 지점) — 재개 게이트만 연다
    first.status = RunStatus.HALTED
    # 재개가 읽는 이어갈 지점 자체가 카운트를 싣지 않는다 — 살아 있는 루프가 넘겼을 입력과 같다
    assert "_iterations" not in await sub._iteration_state(topology, first)

    resumed = await sub.resume_service(
        topology, first.run_id, max_iterations=2 * ITERATIONS, sleep=no_sleep
    )
    await asyncio.wait_for(sub.services[resumed.run_id], timeout=10)

    assert resumed.status is RunStatus.STOPPED
    assert resumed.failure_streak == 0
    graph = build_graph(topology, sub.runtime, checkpointer=sub.checkpointer)
    for i in range(ITERATIONS, 2 * ITERATIONS):
        config = {"configurable": {"thread_id": iteration_thread(resumed.run_id, i)}}
        assert (await graph.aget_state(config)).values["_iterations"] == ONE_LOOP


async def test_service_started_with_counts_in_its_input_counts_from_zero():
    """첫 입력도 회차 출력 · 재개와 같은 함수로 거른다 — 실린 카운트가 회차에 들지 않는다."""
    sub = RunSubmitter(runtime=LoopRuntime(), checkpointer=MemorySaver())
    topology = cyclic_service(idle={"min_delay_s": 1, "max_delay_s": 2}, max_failure_streak=2)

    handle = await sub.start_service(
        topology,
        {"feeds": [], "_iterations": {"notifier": LIMIT}},
        max_iterations=ITERATIONS,
        sleep=no_sleep,
    )
    await asyncio.wait_for(sub.services[handle.run_id], timeout=10)

    assert handle.status is RunStatus.STOPPED
    assert handle.failure_streak == 0
    assert (
        await iteration_counts(sub, topology, handle.run_id, ITERATIONS) == [ONE_LOOP] * ITERATIONS
    )


# --- C: 한 실행 안의 상한은 그대로다 -------------------------------------------


async def test_service_cycle_over_the_limit_within_one_iteration_raises_graph_004():
    sub = RunSubmitter(runtime=LoopRuntime(loops=LIMIT + 1), checkpointer=MemorySaver())
    topology = cyclic_service(idle={"min_delay_s": 1, "max_delay_s": 2}, max_failure_streak=1)

    handle = await sub.start_service(topology, {"feeds": []}, max_iterations=3, sleep=no_sleep)
    await asyncio.wait_for(sub.services[handle.run_id], timeout=10)

    assert handle.status is RunStatus.HALTED
    assert handle.iteration == 1  # 첫 iteration 에서 멈췄다
    assert handle.error is not None
    assert handle.error.__cause__.code == ErrorCode.GRAPH_004


async def test_mission_cycle_over_the_limit_raises_graph_004():
    with pytest.raises(AaestroError) as exc_info:
        await build_graph(cyclic_mission(), LoopRuntime(loops=LIMIT + 1)).ainvoke(
            {"feeds": [], "_run_id": "r"}
        )

    assert exc_info.value.code == ErrorCode.GRAPH_004


# --- D: 같은 super-step 의 동시 쓰기를 합친다 ----------------------------------


async def test_parallel_branches_both_count_without_invalid_update():
    """검증 (`_check_fan_out`) 을 건너뛴 병렬 fan-out — 채널이 동시 쓰기를 받는지만 본다."""
    topology = GraphTopology.model_validate(
        mission_dict(
            nodes=[{"id": "a", "agent": "agents/a@0.1.0"}, {"id": "b", "agent": "agents/b@0.1.0"}],
            edges=[
                {"from": "START", "to": "a"},
                {"from": "START", "to": "b"},
                {"from": "a", "to": "END"},
                {"from": "b", "to": "END"},
            ],
        )
    )

    final = await build_graph(topology, LoopRuntime()).ainvoke({"query": "q", "_run_id": "r"})

    assert final["_iterations"] == {"a": 1, "b": 1}


def test_merge_iterations_takes_the_max_per_key():
    merge = builder_module._merge_iterations

    assert merge({"a": 2, "b": 1}, {"a": 1, "c": 1}) == {"a": 2, "b": 1, "c": 1}
    assert merge(None, {"a": 1}) == {"a": 1}
    assert merge({"a": 1}, None) == {"a": 1}


# --- E · F: 옛 (LastValue) checkpoint 를 새 채널로 연다 --------------------------


async def test_mission_checkpoint_from_the_last_value_channel_resumes_with_counts(
    monkeypatch: pytest.MonkeyPatch,
):
    """진행 중 mission 을 reducer 전환 뒤 이어도 카운트와 노드 task_id 가 같다."""
    topology = cyclic_mission()
    checkpointer = MemorySaver()
    config = {"configurable": {"thread_id": "mission-old", TASK_SCOPE_KEY: task_scope("n", 0)}}
    # watcher → notifier → watcher(실패) — 두 번째 watcher 통과에서 끊는다
    runtime = LoopRuntime(loops=2, fail_watcher_at=3)
    with monkeypatch.context() as patch:
        patch.setattr(builder_module, "_ReservedChannels", _LastValueChannels)
        old = build_graph(topology, runtime, checkpointer=checkpointer)
        with pytest.raises(AaestroError):
            await old.ainvoke({"feeds": [], "_run_id": "r"}, config)
    assert (await old.aget_state(config)).values["_iterations"] == {"watcher": 1, "notifier": 1}

    new = build_graph(topology, runtime, checkpointer=checkpointer)
    final = await new.ainvoke(None, config)

    assert final["_iterations"] == {"watcher": 3, "notifier": 3}
    failed_watcher, rerun_watcher = runtime.calls[2][1], runtime.calls[3][1]
    assert failed_watcher == rerun_watcher  # 같은 통과 수 → 같은 task_id 로 합류한다 (#743)


async def test_service_checkpoint_from_the_last_value_channel_resumes(
    monkeypatch: pytest.MonkeyPatch,
):
    """이월하던 옛 checkpoint — 실패한 회차의 입력에 누적값이 실려 있어도 재개는 0 에서 센다."""
    topology = cyclic_service(idle={"min_delay_s": 1, "max_delay_s": 2}, max_failure_streak=1)
    # 첫 노드에서 실패해 그 회차의 입력 (누적값 포함) 이 이어갈 지점이 된다
    sub = RunSubmitter(runtime=LoopRuntime(fail_watcher_at=1), checkpointer=MemorySaver())
    with monkeypatch.context() as patch:
        patch.setattr(builder_module, "_ReservedChannels", _LastValueChannels)
        # 옛 루프 — 카운트를 거르지 않고 다음 입력으로 넘겼다
        patch.setattr(run_module, "without_iteration_counts", dict)
        # 옛 루프가 이월한 누적값 — 그대로 이어가면 첫 순환에서 상한을 넘는다
        halted = await sub.start_service(
            topology,
            {"feeds": [], "_iterations": {"watcher": LIMIT, "notifier": LIMIT}},
            run_id="svc-old",
            max_iterations=3,
            sleep=no_sleep,
        )
        await asyncio.wait_for(sub.services[halted.run_id], timeout=10)
    assert halted.status is RunStatus.HALTED
    assert halted.error.__cause__.code == ErrorCode.GRAPH_002
    # 옛 checkpoint 그대로다 — 실패한 회차의 입력에 누적값이 실려 있다
    graph = build_graph(topology, sub.runtime, checkpointer=sub.checkpointer)
    failed = {"configurable": {"thread_id": iteration_thread(halted.run_id, 0)}}
    started = await _iteration_input(graph, failed)
    assert started["_iterations"] == {"watcher": LIMIT, "notifier": LIMIT}
    assert "_iterations" not in await sub._iteration_state(topology, halted)

    sub.runtime = LoopRuntime()
    resumed = await sub.resume_service(
        topology, halted.run_id, max_iterations=halted.iteration + ITERATIONS, sleep=no_sleep
    )
    await asyncio.wait_for(sub.services[resumed.run_id], timeout=10)

    assert resumed.status is RunStatus.STOPPED
    assert resumed.failure_streak == 0
    graph = build_graph(topology, sub.runtime, checkpointer=sub.checkpointer)
    for i in range(halted.iteration, resumed.iteration):
        config = {"configurable": {"thread_id": iteration_thread(resumed.run_id, i)}}
        assert (await graph.aget_state(config)).values["_iterations"] == ONE_LOOP
