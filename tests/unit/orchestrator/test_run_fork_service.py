"""Service run fork — iteration 안의 checkpoint 에서 새 service run 으로 (#365).

checkpointer 는 MemorySaver 에 durable 종류 표시를 붙여 쓴다. 실제 sleep 은 하지 않는다 —
fork run 의 진행은 이벤트 루프 양보 (sleep(0)) 로만 기다린다 (06 규칙).
"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from aaestro.core.errors import AaestroError, ErrorCode
from aaestro.orchestrator.control import create_app
from aaestro.orchestrator.run import RunLease, RunManager, iteration_thread
from aaestro.orchestrator.runs import RunService
from aaestro.orchestrator.runstore import InMemoryRunStore
from aaestro.orchestrator.submit import (
    RECENT_CHECKPOINT_ITERATIONS,
    RunSubmitter,
    _searched_threads,
)
from tests.fixtures.fake_runtime import FakeRuntime
from tests.fixtures.topologies import make_service
from tests.unit.orchestrator.test_run_fork import (
    FakeCatalog,
    FakeDeployments,
    durable_saver,
    thread_dump,
)

SOURCE_ITERATIONS = 3


def three_node_service(max_failure_streak: int = 5, **spec: Any):
    return make_service(
        **spec,
        service={
            "idle": {"min_delay_s": 30, "max_delay_s": 600},
            "max_failure_streak": max_failure_streak,
        },
        nodes=[
            {
                "id": "watcher",
                "agent": "agents/feed-watcher@0.1.0",
                "input_map": {"feeds": "state.feeds"},
                "output_map": {"new_items": "output.new_items"},
            },
            {
                "id": "classifier",
                "agent": "agents/classifier@0.1.0",
                "input_map": {"new_items": "state.new_items"},
                "output_map": {"seen_ids": "output.seen_ids"},
            },
            {
                "id": "notifier",
                "agent": "agents/notifier@0.1.0",
                "input_map": {"seen_ids": "state.seen_ids"},
                "output_map": {"notified": "output.notified"},
            },
        ],
        edges=[
            {"from": "START", "to": "watcher"},
            {"from": "watcher", "to": "classifier"},
            {"from": "classifier", "to": "notifier"},
            {"from": "notifier", "to": "END"},
        ],
    )


def scripted() -> FakeRuntime:
    return (
        FakeRuntime()
        .script("watcher", output={"new_items": ["a"]})
        .script("classifier", output={"seen_ids": ["a"]})
        .script("notifier", output={"notified": 1})
    )


async def service_with_source(runtime: FakeRuntime, saver=None, source: str = "src", topology=None):
    topology = topology or three_node_service()
    saver = saver if saver is not None else durable_saver()
    store = InMemoryRunStore()
    runs = RunService(
        catalog=FakeCatalog(topology),
        deployments=FakeDeployments(topology.metadata.name),
        submitter=RunSubmitter(
            runtime=runtime, manager=RunManager(store=store), checkpointer=saver
        ),
        store=store,
    )
    handle = await runs.submitter.start_service(
        topology, {"feeds": ["f"]}, run_id=source, max_iterations=SOURCE_ITERATIONS
    )
    await asyncio.wait_for(runs.submitter.services[handle.run_id], timeout=10)
    return runs, saver


async def checkpoint_in(runs: RunService, iteration: int, node: str, source: str = "src") -> str:
    # 회차를 지정한다 — 기본 창은 최근 iteration 만 봐서 fork run 이 앞서 달리면 1 회차가 창 밖이다
    for snapshot, at in await runs.checkpoints(source, iteration=iteration):
        if at == iteration and list(snapshot.next) == [node]:
            return snapshot.config["configurable"]["checkpoint_id"]
    raise AssertionError(f"no checkpoint before {node} in iteration {iteration}")


def fork_tasks(runtime: FakeRuntime, run_id: str = "fork-1") -> list[Any]:
    return [task for task in runtime.tasks if task.run_id == run_id]


async def run_until(
    runs: RunService, runtime: FakeRuntime, nodes: int, run_id: str = "fork-1"
) -> None:
    """fork run 이 노드를 ``nodes`` 번 부를 때까지 루프를 양보하고 drain 한다 — 상한 있는 대기."""
    for _ in range(10_000):
        if len(fork_tasks(runtime, run_id)) >= nodes:
            break
        await asyncio.sleep(0)
    await runs.submitter.drain_service(run_id, timeout_s=10)


async def source_threads(saver) -> list[Any]:
    return [
        await thread_dump(saver, iteration_thread("src", at)) for at in range(SOURCE_ITERATIONS)
    ]


async def test_checkpoints_carry_their_service_iteration():
    runs, _ = await service_with_source(scripted())

    listed = await runs.checkpoints("src")

    assert [at for _, at in listed] == [2, 2, 2, 1, 1, 1, 0, 0, 0]
    assert [list(s.next) for s, _ in listed[:3]] == [["notifier"], ["classifier"], ["watcher"]]


async def test_a_service_fork_continues_the_iteration_then_starts_the_next_from_start():
    runtime = scripted()
    runs, _ = await service_with_source(runtime)
    checkpoint = await checkpoint_in(runs, 1, "classifier")

    forked = await runs.fork("src", checkpoint, {"new_items": ["patched"]}, new_run_id="fork-1")
    await run_until(runs, runtime, nodes=4)

    tasks = fork_tasks(runtime)
    # iteration 1 의 나머지 (watcher 다시 부르지 않음) → iteration 2 는 START 부터
    assert [task.node_id for task in tasks[:4]] == [
        "classifier",
        "notifier",
        "watcher",
        "classifier",
    ]
    assert tasks[0].input == {"new_items": ["patched"]}
    assert {task.trace.trace_id for task in tasks} == {"fork-1"}
    assert dict(forked.forked_from) == {"run_id": "src", "checkpoint": checkpoint}
    assert forked.mode == "service"
    # 원본과 다른 nonce — 같은 iteration · 노드라도 task_id 가 겹치지 않는다
    source_ids = {task.task_id for task in runtime.tasks if task.run_id == "src"}
    assert source_ids.isdisjoint(task.task_id for task in tasks)


async def test_the_fork_records_its_iterations_on_the_forked_thread_names():
    runtime = scripted()
    runs, saver = await service_with_source(runtime)
    checkpoint = await checkpoint_in(runs, 1, "classifier")

    await runs.fork("src", checkpoint, {}, new_run_id="fork-1")
    await run_until(runs, runtime, nodes=3)

    record = runs.store.get("fork-1")
    assert record.iteration >= 2
    assert record.failure_streak == 0
    assert record.forked_from["run_id"] == "src"
    assert await thread_dump(saver, iteration_thread("fork-1", 0)) == []
    assert await thread_dump(saver, iteration_thread("fork-1", 1)) != []
    # fork 한 iteration 안의 통과 수는 원본 checkpoint 값을 잇고 (watcher 는 원본이 돌았다),
    # 다음 iteration 은 0 에서 센다 (#782)
    counts = [
        (
            await saver.aget_tuple({"configurable": {"thread_id": iteration_thread("fork-1", at)}})
        ).checkpoint["channel_values"]["_iterations"]
        for at in (1, 2)
    ]
    assert counts == [{"watcher": 1, "classifier": 1, "notifier": 1}] * 2


async def test_the_source_record_and_every_iteration_thread_are_unchanged():
    runtime = scripted()
    runs, saver = await service_with_source(runtime)
    checkpoint = await checkpoint_in(runs, 1, "classifier")
    record_before = runs.store.get("src")
    threads_before = await source_threads(saver)

    await runs.fork("src", checkpoint, {"new_items": ["patched"]}, new_run_id="fork-1")
    await run_until(runs, runtime, nodes=3)

    assert runs.store.get("src") == record_before
    assert await source_threads(saver) == threads_before


async def test_a_service_fork_to_an_existing_run_id_is_graph_006():
    runs, _ = await service_with_source(scripted())
    checkpoint = await checkpoint_in(runs, 1, "classifier")

    with pytest.raises(AaestroError) as exc_info:
        await runs.fork("src", checkpoint, {}, new_run_id="src")

    assert exc_info.value.code == ErrorCode.GRAPH_006
    assert "src" not in runs.submitter.services


async def test_the_end_of_an_iteration_is_val_002_and_leaves_no_record():
    runs, saver = await service_with_source(scripted())
    finished = await saver.aget_tuple({"configurable": {"thread_id": iteration_thread("src", 1)}})

    with pytest.raises(AaestroError) as exc_info:
        await runs.fork("src", finished.checkpoint["id"], {}, new_run_id="fork-1")

    assert exc_info.value.code == ErrorCode.VAL_002
    assert runs.store.get("fork-1") is None


async def test_a_service_fork_that_cannot_start_closes_its_record():
    runs, _ = await service_with_source(scripted())
    checkpoint = await checkpoint_in(runs, 1, "classifier")
    # 슬롯이 없다 — 기록은 이미 만들었으므로 running 으로 남지 않아야 한다
    runs.submitter.manager._max_service = 0  # noqa: SLF001

    with pytest.raises(AaestroError) as exc_info:
        await runs.fork("src", checkpoint, {}, new_run_id="fork-1")

    assert exc_info.value.code == ErrorCode.GRAPH_001
    assert runs.store.get("fork-1").status == "failed"


async def test_the_routes_list_iterations_and_fork_a_service_run():
    runtime = scripted()
    runs, _ = await service_with_source(runtime)
    app = create_app(runs.store, runs=runs)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://cp"
    ) as api:
        listed = (await api.get("/v1/runs/src/checkpoints")).json()
        target = next(
            item for item in listed if item["iteration"] == 1 and item["next"] == ["classifier"]
        )
        forked = await api.post(
            "/v1/runs/src/fork", json={"checkpoint": target["checkpoint"], "run_id": "fork-1"}
        )
        await run_until(runs, runtime, nodes=2)

    assert forked.status_code == 202
    assert forked.json()["mode"] == "service"
    assert forked.json()["forked_from"]["run_id"] == "src"


# --- 재개 · fork 의 fork · 목록 (#365 검수) -------------------------------------------


async def retry_input_after_failure(*, max_failure_streak: int) -> dict[str, Any]:
    """fork 한 iteration 이 한 번 실패한 뒤 다시 도는 iteration 의 watcher 입력.

    연속 실패 임계가 1 이면 fork run 이 halted 로 정지하고 ``resume_service`` 가 잇는다 —
    재개가 읽는 입력. 2 면 살아 있는 루프가 바로 다시 돈다 — 루프의 재시도 입력.
    """
    runtime = scripted()
    topology = three_node_service(max_failure_streak)
    runs, _ = await service_with_source(runtime, topology=topology)
    checkpoint = await checkpoint_in(runs, 1, "classifier")
    runtime.fail("classifier", once=True)

    await runs.fork("src", checkpoint, {"feeds": ["patched"]}, new_run_id="fork-1")
    if max_failure_streak == 1:
        # fork 가 응답 기록을 읽는 사이 루프가 이미 끝났을 수 있다 (#996) — 남아 있으면 기다린다
        if (looping := runs.submitter.services.get("fork-1")) is not None:
            await asyncio.wait_for(looping, timeout=10)
        assert runs.store.get("fork-1").status == "halted"
        resumed = await runs.submitter.resume_service(topology, "fork-1", max_iterations=3)
        await asyncio.wait_for(runs.submitter.services[resumed.run_id], timeout=10)
        run_id = resumed.run_id
    else:
        await run_until(runs, runtime, nodes=2)
        run_id = "fork-1"
    watcher = [t for t in runtime.tasks if t.run_id == run_id and t.node_id == "watcher"]
    return watcher[0].input


async def test_a_resumed_fork_retries_with_the_same_input_as_the_live_loop():
    resumed_input = await retry_input_after_failure(max_failure_streak=1)
    live_input = await retry_input_after_failure(max_failure_streak=2)

    assert resumed_input == live_input == {"feeds": ["patched"]}


async def test_a_fork_of_a_fork_reads_the_iteration_input(monkeypatch):
    runtime = scripted()
    runs, _ = await service_with_source(runtime)
    checkpoint = await checkpoint_in(runs, 1, "classifier")
    await runs.fork("src", checkpoint, {"feeds": ["first"]}, new_run_id="fork-1")
    await run_until(runs, runtime, nodes=3)
    # 기본 창을 최신 iteration 하나로 좁혀 fork-1 의 1 회차를 항상 창 밖에 둔다 — 힌트가 필요하다
    monkeypatch.setattr("aaestro.orchestrator.submit.RECENT_CHECKPOINT_ITERATIONS", 1)
    again = await checkpoint_in(runs, 1, "classifier", source="fork-1")

    point = await runs.submitter.fork_point(
        three_node_service(), "fork-1", again, {"new_items": ["second"]}, only=1
    )
    await runs.fork("fork-1", again, {"new_items": ["second"]}, new_run_id="fork-2", iteration=1)
    await run_until(runs, runtime, nodes=1, run_id="fork-2")

    # 재시도 입력은 첫 fork 가 복사한 입력 지점 (원본 입력 + 첫 patch) 에 둘째 patch 를 얹은 값
    assert point.retry is not None
    assert point.retry["feeds"] == ["first"]
    assert point.retry["new_items"] == ["second"]
    first = next(task for task in runtime.tasks if task.run_id == "fork-2")
    assert (first.node_id, first.input) == ("classifier", {"new_items": ["second"]})
    assert runs.store.get("fork-2").forked_from["run_id"] == "fork-1"


async def test_a_refused_fork_of_a_fork_leaves_no_record(monkeypatch):
    runtime = scripted()
    runs, _ = await service_with_source(runtime)
    checkpoint = await checkpoint_in(runs, 1, "classifier")
    await runs.fork("src", checkpoint, {}, new_run_id="fork-1")
    await run_until(runs, runtime, nodes=3)
    # 기본 창을 최신 iteration 하나로 좁혀 fork-1 의 1 회차를 항상 창 밖에 둔다 — 힌트가 필요하다
    monkeypatch.setattr("aaestro.orchestrator.submit.RECENT_CHECKPOINT_ITERATIONS", 1)
    again = await checkpoint_in(runs, 1, "classifier", source="fork-1")

    with pytest.raises(AaestroError) as exc_info:
        await runs.fork("fork-1", again, {"notified": "many"}, new_run_id="fork-2", iteration=1)

    assert exc_info.value.code == ErrorCode.VAL_002
    assert runs.store.get("fork-2") is None


async def test_the_list_can_pick_one_iteration_and_defaults_to_the_recent_ones(monkeypatch):
    runs, _ = await service_with_source(scripted())

    picked = await runs.checkpoints("src", iteration=1)
    monkeypatch.setattr("aaestro.orchestrator.submit.RECENT_CHECKPOINT_ITERATIONS", 2)
    recent = await runs.checkpoints("src")

    assert {at for _, at in picked} == {1}
    assert len(picked) == 3
    assert {at for _, at in recent} == {2, 1}
    assert await runs.checkpoints("src", iteration=9) == []


async def test_a_service_fork_point_history_read_failure_is_stor_002():
    runs, saver = await service_with_source(scripted())
    checkpoint = await checkpoint_in(runs, 1, "classifier")

    async def broken(*args, **kwargs):
        raise RuntimeError("database is gone")
        yield  # pragma: no cover - async generator 로 만든다

    saver.alist = broken  # type: ignore[method-assign]

    with pytest.raises(AaestroError) as exc_info:
        await runs.fork("src", checkpoint, {}, new_run_id="fork-1")

    assert exc_info.value.code == ErrorCode.STOR_002
    assert runs.store.get("fork-1") is None


# --- 재시도 입력의 스키마 · 탐색 범위 (#365 N4 · N1) -----------------------------------


def stricter_service():
    """원본이 돈 뒤 바뀐 스키마 — watcher 가 내는 ``new_items`` 를 필수로 한다.

    fork 지점 (classifier 앞) 의 state 는 그것을 가졌지만 iteration 0 의 입력은 갖지 않았다.
    """
    nodes = three_node_service().spec.model_dump(by_alias=True, exclude_none=True)
    return make_service(
        state={
            "fields": {
                "feeds": {"type": "array"},
                "new_items": {"type": "array", "required": True},
                "seen_ids": {"type": "array"},
                "notified": {"type": "integer"},
            }
        },
        nodes=nodes["nodes"],
        edges=nodes["edges"],
    )


async def test_a_retry_input_the_schema_no_longer_accepts_is_400_val_002():
    runs, _ = await service_with_source(scripted())
    # iteration 0 의 입력은 제출한 state 다 — 뒤 iteration 의 입력은 앞 iteration 의 출력이라
    # new_items 가 있다
    checkpoint = await checkpoint_in(runs, 0, "classifier")
    runs.catalog = FakeCatalog(stricter_service())
    app = create_app(runs.store, runs=runs)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://cp"
    ) as api:
        response = await api.post(
            "/v1/runs/src/fork", json={"checkpoint": checkpoint, "run_id": "fork-1"}
        )

    assert response.status_code == 400
    assert response.json()["error"]["code"] == ErrorCode.VAL_002
    assert runs.store.get("fork-1") is None


async def test_a_checkpoint_outside_the_recent_iterations_needs_the_iteration_hint(monkeypatch):
    runtime = scripted()
    runs, _ = await service_with_source(runtime)
    checkpoint = await checkpoint_in(runs, 1, "classifier")
    # 목록 · fork 가 최근 1개 iteration (2) 만 본다
    monkeypatch.setattr("aaestro.orchestrator.submit.RECENT_CHECKPOINT_ITERATIONS", 1)

    with pytest.raises(AaestroError) as exc_info:
        await runs.fork("src", checkpoint, {}, new_run_id="fork-1")
    assert exc_info.value.code == ErrorCode.NF_001
    assert runs.store.get("fork-1") is None

    forked = await runs.fork("src", checkpoint, {}, new_run_id="fork-1", iteration=1)
    await run_until(runs, runtime, nodes=1)

    assert forked.forked_from["run_id"] == "src"
    first = next(task for task in runtime.tasks if task.run_id == "fork-1")
    assert first.node_id == "classifier"


async def test_an_iteration_hint_that_misses_the_checkpoint_is_nf_001():
    runs, _ = await service_with_source(scripted())
    checkpoint = await checkpoint_in(runs, 1, "classifier")

    with pytest.raises(AaestroError) as exc_info:
        await runs.fork("src", checkpoint, {}, new_run_id="fork-1", iteration=2)

    assert exc_info.value.code == ErrorCode.NF_001


async def test_a_service_fork_inheriting_run_memory_records_its_rows():
    spaced = three_node_service(
        memory={"spaces": [{"ref": "memorysets/run-scratch@0.1.0", "as": "scratch"}]}
    )
    runtime = scripted()
    runs, _ = await service_with_source(runtime, topology=spaced)
    checkpoint = await checkpoint_in(runs, 1, "classifier")

    await runs.fork("src", checkpoint, {}, new_run_id="fork-1", inherit_run_memory=True)
    await run_until(runs, runtime, nodes=1)

    [row] = runs.store.inherited("fork-1")
    assert (row.alias, row.space_id) == ("origin.scratch", "run:src:scratch")
    assert runs.store.get("fork-1").mode == "service"


async def test_the_searched_threads_of_a_huge_iteration_are_bounded():
    class EmptyGraph:
        async def aget_state(self, config):
            return SimpleNamespace(values={})

    huge = 10**9
    threads = await _searched_threads(EmptyGraph(), three_node_service(), "src", huge, None)

    # 과거 iteration 전부가 아니라 최근 몇 개만 만든다
    assert len(threads) == RECENT_CHECKPOINT_ITERATIONS
    assert threads[0] == (iteration_thread("src", huge - 1), huge - 1)
    assert threads[-1][1] == huge - RECENT_CHECKPOINT_ITERATIONS


async def test_a_service_fork_whose_process_died_before_driving_resumes_from_its_copy(
    monkeypatch,
):
    runtime = scripted()
    topology = three_node_service()
    runs, saver = await service_with_source(runtime, topology=topology)
    checkpoint = await checkpoint_in(runs, 1, "classifier")

    async def died(*args, **kwargs):
        return None  # prepare_fork 는 복사했고, 구동이 뜨기 전에 프로세스가 끊겼다

    monkeypatch.setattr(runs.submitter, "fork_service", died)
    await runs.fork("src", checkpoint, {"feeds": ["patched"]}, new_run_id="fork-1")
    # 처음 기록이 복사한 iteration 을 가리켜야 재개가 그 thread 를 찾는다
    assert runs.store.get("fork-1").iteration == 1

    # 다른 프로세스 — 시계가 죽은 소유자의 임대 만료 뒤다
    later = RunManager(store=runs.store, lease=RunLease(clock=lambda: time.time() + 3600))
    other = RunSubmitter(runtime=runtime, manager=later, checkpointer=saver)
    resumed = await other.resume_service(topology, "fork-1", max_iterations=3)
    await asyncio.wait_for(other.services[resumed.run_id], timeout=10)

    # 진행 중이던 회차는 실패로 보고 그 입력 (원본 입력 + patch) 으로 다음 회차를 연다
    assert resumed.run_id == "fork-1"
    watcher = [t for t in fork_tasks(runtime) if t.node_id == "watcher"]
    assert watcher[0].input == {"feeds": ["patched"]}
