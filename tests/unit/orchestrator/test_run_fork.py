"""Run fork — checkpoint 에서 state 를 고쳐 새 run 으로 (#365).

checkpointer 는 MemorySaver 에 durable 종류 표시를 붙여 쓴다 — 501 판정은 saver 타입이 아니라
설정된 종류로 하므로. 실제 durable saver 검증은
tests/integration/orchestrator/test_run_fork_postgres.py.
"""

from __future__ import annotations

import asyncio
from typing import Any

import httpx
import pytest
from langgraph.checkpoint.memory import MemorySaver

from aaestro.access.model import MAX_TARGET_CHARS
from aaestro.core.errors import AaestroError, ErrorCode
from aaestro.core.identifiers import is_ulid
from aaestro.orchestrator.checkpoint import (
    CheckpointerKind,
    durable_checkpointer,
    mark_checkpointer_kind,
    open_checkpointer,
)
from aaestro.orchestrator.control import create_app
from aaestro.orchestrator.run import RunManager
from aaestro.orchestrator.runs import RunService
from aaestro.orchestrator.runstore import InheritedSpace, InMemoryRunStore
from aaestro.orchestrator.submit import RunSubmitter
from aaestro.runtime.deployments import DeploymentRecord, DeploymentStatus
from tests.fixtures.fake_runtime import FakeRuntime
from tests.fixtures.topologies import condition_ref, make_mission

PLAN_ONLY = "aaestro.graphs.conditions:plan_only"

THREE_NODES = [
    {
        "id": "planner",
        "agent": "agents/planner@0.1.0",
        "input_map": {"query": "state.query"},
        "output_map": {"plan": "output.plan"},
    },
    {
        "id": "researcher",
        "agent": "agents/researcher@0.1.0",
        "input_map": {"query": "state.query", "plan": "state.plan"},
        "output_map": {"findings": "output.findings"},
    },
    {
        "id": "writer",
        "agent": "agents/writer@0.1.0",
        "input_map": {"findings": "state.findings"},
        "output_map": {"report": "output.report"},
    },
]


def three_node_mission():
    return make_mission(
        nodes=THREE_NODES,
        edges=[
            {"from": "START", "to": "planner"},
            {"from": "planner", "to": "researcher"},
            {"from": "researcher", "to": "writer"},
            {"from": "writer", "to": "END"},
        ],
    )


def branching_mission():
    """planner 뒤가 조건 edge — patch 가 그 조건을 다시 평가하면 다른 길로 간다."""
    planner = {
        **THREE_NODES[0],
        "output_map": {"plan": "output.plan", "needs_research": "output.needs_research"},
    }
    return make_mission(
        nodes=[planner, THREE_NODES[1]],
        edges=[
            {"from": "START", "to": "planner"},
            {"from": "planner", "to": "researcher", "condition": condition_ref()},
            {"from": "planner", "to": "END", "condition": PLAN_ONLY},
            {"from": "researcher", "to": "END"},
        ],
    )


class FakeCatalog:
    def __init__(self, *topologies: Any) -> None:
        self._graphs = {t.metadata.name: t for t in topologies}

    def graph(self, name: str):
        return self._graphs[name]


class FakeDeployments:
    def __init__(self, graph: str) -> None:
        self.record = DeploymentRecord(
            deployment_id="dep-1", graph=graph, version="1.0.0", status=DeploymentStatus.READY
        )

    def get(self, deployment_id: str) -> DeploymentRecord:
        if deployment_id != "dep-1":
            raise AaestroError(category="not_found", code=ErrorCode.NF_001, message="unknown")
        return self.record

    def deployments(self) -> list[DeploymentRecord]:
        return [self.record]


def durable_saver() -> MemorySaver:
    saver = MemorySaver()
    mark_checkpointer_kind(saver, CheckpointerKind.POSTGRES)
    return saver


def scripted() -> FakeRuntime:
    return (
        FakeRuntime()
        .script("planner", output={"plan": "original plan"})
        .script("researcher", output={"findings": ["f"]})
        .script("writer", output={"report": "r"})
    )


def service_of(topology, runtime, saver=None) -> RunService:
    store = InMemoryRunStore()
    return RunService(
        catalog=FakeCatalog(topology),
        deployments=FakeDeployments(topology.metadata.name),
        submitter=RunSubmitter(
            runtime=runtime,
            manager=RunManager(store=store),
            checkpointer=saver if saver is not None else durable_saver(),
        ),
        store=store,
    )


async def settle(runs: RunService) -> None:
    await asyncio.gather(*runs.drivers.values())


async def finished_source(runs: RunService, run_id: str = "src") -> None:
    await runs.submit("dep-1", {"query": "q"}, run_id=run_id)
    await settle(runs)
    assert runs.store.get(run_id).status == "completed"


async def checkpoint_before(runs: RunService, node: str, run_id: str = "src") -> str:
    for snapshot, _ in await runs.checkpoints(run_id):
        if list(snapshot.next) == [node]:
            return snapshot.config["configurable"]["checkpoint_id"]
    raise AssertionError(f"no checkpoint before {node}")


async def thread_dump(saver: MemorySaver, run_id: str) -> list[tuple[Any, ...]]:
    return [
        (found.config, found.checkpoint, found.metadata, found.pending_writes)
        async for found in saver.alist({"configurable": {"thread_id": run_id}})
    ]


async def test_a_submit_without_a_run_id_generates_a_ulid():
    runs = service_of(three_node_mission(), scripted())

    record = await runs.submit("dep-1", {"query": "q"})
    await settle(runs)

    assert is_ulid(record.run_id)


async def test_a_fork_without_a_run_id_generates_a_ulid():
    runs = service_of(three_node_mission(), scripted())
    await finished_source(runs)
    checkpoint = await checkpoint_before(runs, "researcher")

    forked = await runs.fork("src", checkpoint, {})
    await settle(runs)

    assert is_ulid(forked.run_id)


# --- 완료 조건 a · b · c ----------------------------------------------------------


async def test_fork_before_the_second_node_does_not_call_the_first_again():
    runtime = scripted()
    runs = service_of(three_node_mission(), runtime)
    await finished_source(runs)
    checkpoint = await checkpoint_before(runs, "researcher")
    runtime.invoked.clear()
    runtime.tasks.clear()

    forked = await runs.fork("src", checkpoint, {}, new_run_id="fork-1")
    await settle(runs)

    assert runtime.invoked == ["researcher", "writer"]
    assert {task.run_id for task in runtime.tasks} == {"fork-1"}
    assert {task.trace.trace_id for task in runtime.tasks} == {"fork-1"}
    assert runs.store.get("fork-1").status == "completed"
    assert dict(forked.forked_from) == {"run_id": "src", "checkpoint": checkpoint}


async def test_the_state_patch_reaches_the_second_node_input():
    runtime = scripted()
    runs = service_of(three_node_mission(), runtime)
    await finished_source(runs)
    checkpoint = await checkpoint_before(runs, "researcher")
    runtime.tasks.clear()

    await runs.fork("src", checkpoint, {"plan": "patched plan"}, new_run_id="fork-1")
    await settle(runs)

    researcher = next(task for task in runtime.tasks if task.node_id == "researcher")
    # patch 하지 않은 앞 단계의 값 (query) 도 그대로 실린다
    assert researcher.input == {"query": "q", "plan": "patched plan"}


async def test_the_source_record_and_thread_are_unchanged_by_a_fork():
    saver = durable_saver()
    runs = service_of(three_node_mission(), scripted(), saver)
    await finished_source(runs)
    checkpoint = await checkpoint_before(runs, "researcher")
    record_before = runs.store.get("src")
    thread_before = await thread_dump(saver, "src")

    await runs.fork("src", checkpoint, {"plan": "patched plan"}, new_run_id="fork-1")
    await settle(runs)

    assert runs.store.get("src") == record_before
    assert await thread_dump(saver, "src") == thread_before


async def test_a_fork_records_the_graph_version_it_runs_on():
    """fork 는 현재 카탈로그의 그래프로 돈다 — 원본의 버전이 아니라 그 버전을 남긴다 (#975)."""
    topology = three_node_mission()
    runs = service_of(topology, scripted())
    await finished_source(runs)
    checkpoint = await checkpoint_before(runs, "researcher")
    bumped = topology.model_copy(
        update={"metadata": topology.metadata.model_copy(update={"version": "1.1.0"})}
    )
    runs.catalog = FakeCatalog(bumped)

    await runs.fork("src", checkpoint, {}, new_run_id="fork-1")
    await settle(runs)

    assert runs.store.get("src").graph_version == "1.0.0"
    assert runs.store.get("fork-1").graph_version == "1.1.0"


async def test_a_patch_does_not_reroute_the_fork_point():
    """운영자가 고른 지점에서 시작한다 — patch 가 앞 노드의 조건 edge 를 다시 평가하지 않는다."""
    runtime = scripted().script("planner", output={"plan": "p", "needs_research": True})
    runs = service_of(branching_mission(), runtime)
    await finished_source(runs)
    checkpoint = await checkpoint_before(runs, "researcher")
    runtime.invoked.clear()

    await runs.fork("src", checkpoint, {"needs_research": False}, new_run_id="fork-1")
    await settle(runs)

    assert runtime.invoked == ["researcher"]


async def test_a_fork_can_branch_from_a_failed_run():
    """실패한 노드 앞에서 입력을 고쳐 다시 — fork 의 주된 쓰임."""
    runtime = scripted().fail("researcher", once=True)
    runs = service_of(three_node_mission(), runtime)
    await runs.submit("dep-1", {"query": "q"}, run_id="src")
    await settle(runs)
    assert runs.store.get("src").status == "failed"
    checkpoint = await checkpoint_before(runs, "researcher")
    runtime.invoked.clear()

    await runs.fork("src", checkpoint, {"plan": "fixed"}, new_run_id="fork-1")
    await settle(runs)

    assert runtime.invoked == ["researcher", "writer"]
    assert runs.store.get("fork-1").status == "completed"


# --- 목록 ---------------------------------------------------------------------------


async def test_checkpoints_lists_node_boundaries_newest_first():
    runs = service_of(three_node_mission(), scripted())
    await finished_source(runs)

    listed = await runs.checkpoints("src")

    assert [list(s.next) for s, _ in listed] == [["writer"], ["researcher"], ["planner"]]
    assert {iteration for _, iteration in listed} == {None}


# --- 거절 ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("patch", "message"),
    [
        ({"plan": 5}, "patched state does not satisfy the graph schema"),
        ({"nope": 1}, "state patch has keys outside the state schema"),
        ({"_run_id": "x"}, "state patch touches reserved channels"),
        ({"query": None}, "patched state does not satisfy the graph schema"),
    ],
)
async def test_a_bad_patch_is_val_002_and_leaves_no_record(patch, message):
    runs = service_of(three_node_mission(), scripted())
    await finished_source(runs)
    checkpoint = await checkpoint_before(runs, "researcher")

    with pytest.raises(AaestroError) as exc_info:
        await runs.fork("src", checkpoint, patch, new_run_id="fork-1")

    assert exc_info.value.code == ErrorCode.VAL_002
    assert exc_info.value.message == message
    # 값은 싣지 않는다
    assert "5" not in str(exc_info.value.details) and "'x'" not in str(exc_info.value.details)
    assert runs.store.get("fork-1") is None


async def test_unknown_run_and_unknown_checkpoint_are_nf_001():
    runs = service_of(three_node_mission(), scripted())
    await finished_source(runs)
    await finished_source(runs, "other")
    foreign = await checkpoint_before(runs, "researcher", "other")

    for run_id, checkpoint in (("missing", foreign), ("src", "nope"), ("src", foreign)):
        with pytest.raises(AaestroError) as exc_info:
            await runs.fork(run_id, checkpoint, {})
        assert exc_info.value.code == ErrorCode.NF_001


async def test_a_finished_checkpoint_is_val_002():
    runs = service_of(three_node_mission(), scripted())
    await finished_source(runs)
    graph_state = await runs.submitter.checkpointer.aget_tuple(
        {"configurable": {"thread_id": "src"}}
    )

    with pytest.raises(AaestroError) as exc_info:
        await runs.fork("src", graph_state.checkpoint["id"], {})

    assert exc_info.value.code == ErrorCode.VAL_002


async def test_a_new_run_id_that_already_has_a_record_is_graph_006():
    runs = service_of(three_node_mission(), scripted())
    await finished_source(runs)
    checkpoint = await checkpoint_before(runs, "researcher")

    with pytest.raises(AaestroError) as exc_info:
        await runs.fork("src", checkpoint, {}, new_run_id="src")

    assert exc_info.value.code == ErrorCode.GRAPH_006


async def test_a_failed_copy_does_not_leave_the_fork_running():
    saver = durable_saver()
    runs = service_of(three_node_mission(), scripted(), saver)
    await finished_source(runs)
    checkpoint = await checkpoint_before(runs, "researcher")
    original = saver.aput

    async def failing(config, *args, **kwargs):
        if config["configurable"]["thread_id"] == "fork-1":
            raise AaestroError(category="storage", code=ErrorCode.STOR_001, message="down")
        return await original(config, *args, **kwargs)

    saver.aput = failing  # type: ignore[method-assign]

    # 복사는 요청 안에서 한다 — 실패가 곧바로 올라오고 방금 만든 기록은 닫힌다
    with pytest.raises(AaestroError) as exc_info:
        await runs.fork("src", checkpoint, {}, new_run_id="fork-1")

    assert exc_info.value.code == ErrorCode.STOR_001
    assert runs.store.get("fork-1").status == "failed"
    assert runs.drivers == {}


async def test_a_fork_cancelled_while_copying_closes_its_record():
    """CancelledError 는 Exception 이 아니다 — 그것까지 잡지 않으면 기록이 running 으로 남는다."""
    saver = durable_saver()
    runs = service_of(three_node_mission(), scripted(), saver)
    await finished_source(runs)
    checkpoint = await checkpoint_before(runs, "researcher")
    original, entered = saver.aput, asyncio.Event()

    async def stuck(config, *args, **kwargs):
        if config["configurable"]["thread_id"] == "fork-1":
            entered.set()
            await asyncio.Event().wait()
        return await original(config, *args, **kwargs)

    saver.aput = stuck  # type: ignore[method-assign]
    forking = asyncio.create_task(runs.fork("src", checkpoint, {}, new_run_id="fork-1"))
    await asyncio.wait_for(entered.wait(), timeout=10)
    forking.cancel()

    with pytest.raises(asyncio.CancelledError):
        await forking
    assert runs.store.get("fork-1").status == "failed"


async def test_the_patch_is_stored_as_the_schema_converted_it():
    """검증은 변환한 값으로 하고 저장은 받은 값으로 하면 "no" 가 참으로 읽힌다."""
    researcher = {
        **THREE_NODES[1],
        "input_map": {**THREE_NODES[1]["input_map"], "needs_research": "state.needs_research"},
    }
    topology = make_mission(
        nodes=[THREE_NODES[0], researcher, THREE_NODES[2]],
        edges=[
            {"from": "START", "to": "planner"},
            {"from": "planner", "to": "researcher"},
            {"from": "researcher", "to": "writer"},
            {"from": "writer", "to": "END"},
        ],
    )
    saver, runtime = durable_saver(), scripted()
    runs = service_of(topology, runtime, saver)
    await finished_source(runs)
    checkpoint = await checkpoint_before(runs, "researcher")
    runtime.tasks.clear()

    await runs.fork("src", checkpoint, {"needs_research": "no"}, new_run_id="fork-1")
    await settle(runs)

    copied = await saver.aget_tuple(
        {"configurable": {"thread_id": "fork-1", "checkpoint_ns": "", "checkpoint_id": checkpoint}}
    )
    assert copied.checkpoint["channel_values"]["needs_research"] is False
    first = next(task for task in runtime.tasks if task.node_id == "researcher")
    assert first.input["needs_research"] is False


async def test_a_running_source_can_be_forked_and_keeps_its_owner_and_lease():
    gate = asyncio.Event()

    class GatedRuntime(FakeRuntime):
        async def invoke(self, node, task):
            if task.run_id == "src" and node.id == "writer":
                await gate.wait()
            return await super().invoke(node, task)

    runtime = (
        GatedRuntime()
        .script("planner", output={"plan": "p"})
        .script("researcher", output={"findings": ["f"]})
        .script("writer", output={"report": "r"})
    )
    runs = service_of(three_node_mission(), runtime)
    await runs.submit("dep-1", {"query": "q"}, run_id="src")
    for _ in range(10_000):
        if "writer" in runtime.invoked:
            break
        await asyncio.sleep(0)
    checkpoint = await checkpoint_before(runs, "researcher")
    before = runs.store.get("src")
    assert before.status == "running"

    await runs.fork("src", checkpoint, {}, new_run_id="fork-1")
    # fork 는 기록을 스레드에서 다시 읽고 돌아온다 (#996) — 그 사이 끝났으면 이미 빠졌다
    if (forked := runs.drivers.get("fork-1")) is not None:
        await forked

    after = runs.store.get("src")
    assert (after.status, after.owner, after.lease_until) == (
        before.status,
        before.owner,
        before.lease_until,
    )
    assert runs.store.get("fork-1").status == "completed"
    gate.set()
    await settle(runs)
    assert runs.store.get("src").status == "completed"


async def test_a_checkpoint_history_read_failure_is_stor_002():
    saver = durable_saver()
    runs = service_of(three_node_mission(), scripted(), saver)
    await finished_source(runs)

    async def broken(*args, **kwargs):
        raise RuntimeError("database is gone")
        yield  # pragma: no cover - async generator 로 만든다

    saver.alist = broken  # type: ignore[method-assign]

    with pytest.raises(AaestroError) as exc_info:
        await runs.checkpoints("src")

    assert exc_info.value.code == ErrorCode.STOR_002
    assert isinstance(exc_info.value.__cause__, RuntimeError)


# --- 종류 판정 ---------------------------------------------------------------------


async def test_the_configured_kind_decides_durability():
    async with open_checkpointer("memory") as memory:
        assert not durable_checkpointer(memory)
    assert not durable_checkpointer(MemorySaver())  # 종류 표시 없는 saver
    assert not durable_checkpointer(None)
    assert durable_checkpointer(durable_saver())


# --- HTTP ---------------------------------------------------------------------------


@pytest.fixture
async def served_runs():
    runtime = scripted()
    runs = service_of(three_node_mission(), runtime)
    await finished_source(runs)
    app = create_app(runs.store, runs=runs)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://cp"
    ) as client:
        yield runs, runtime, client


async def test_the_checkpoint_route_lists_summaries_without_values(served_runs):
    runs, _, api = served_runs

    response = await api.get("/v1/runs/src/checkpoints")

    assert response.status_code == 200
    listed = response.json()
    assert [item["next"] for item in listed] == [["writer"], ["researcher"], ["planner"]]
    before_researcher = listed[1]
    assert set(before_researcher) == {"checkpoint", "next", "created_at", "iteration", "state"}
    assert before_researcher["iteration"] is None
    assert set(before_researcher["state"]) == {"query", "plan"}  # 예약 채널 없음
    assert "original plan" not in response.text


async def test_the_fork_route_starts_a_new_run(served_runs):
    runs, runtime, api = served_runs
    checkpoint = await checkpoint_before(runs, "researcher")
    runtime.invoked.clear()
    # 구동을 붙잡아야 응답의 running 이 스케줄 순서에 기대지 않는다 (#1284)
    release, invoke = asyncio.Event(), runtime.invoke

    async def held(node, task):
        await release.wait()
        return await invoke(node, task)

    runtime.invoke = held  # type: ignore[method-assign]

    response = await api.post(
        "/v1/runs/src/fork",
        json={"checkpoint": checkpoint, "state_patch": {"plan": "p2"}, "run_id": "fork-1"},
    )
    release.set()
    await settle(runs)

    assert response.status_code == 202
    body = response.json()
    assert body["run_id"] == "fork-1" and body["status"] == "running"
    assert body["forked_from"] == {"run_id": "src", "checkpoint": checkpoint}
    assert runtime.invoked == ["researcher", "writer"]
    assert (await api.get("/v1/runs/fork-1")).json()["forked_from"]["run_id"] == "src"
    assert (await api.get("/v1/runs/src")).json()["forked_from"] is None


async def test_the_fork_route_generates_a_run_id(served_runs):
    runs, _, api = served_runs
    checkpoint = await checkpoint_before(runs, "researcher")

    response = await api.post("/v1/runs/src/fork", json={"checkpoint": checkpoint})
    await settle(runs)

    assert response.status_code == 202 and is_ulid(response.json()["run_id"])


@pytest.mark.parametrize(
    "body",
    [
        {"checkpoint": "c", "state_patch": [1]},
        {"checkpoint": "c", "state_patch": "x"},
        {"checkpoint": "c", "run_id": "direct-abc"},
        {"checkpoint": "c", "run_id": " bad"},
        {"checkpoint": "c", "patch": {}},
        {"state_patch": {}},
    ],
)
async def test_a_malformed_fork_body_is_400_val_002(served_runs, body):
    _, _, api = served_runs

    response = await api.post("/v1/runs/src/fork", json=body)

    assert response.status_code == 400
    assert response.json()["error"]["code"] == ErrorCode.VAL_002


async def test_a_bad_patch_through_the_route_is_400(served_runs):
    runs, _, api = served_runs
    checkpoint = await checkpoint_before(runs, "researcher")

    response = await api.post(
        "/v1/runs/src/fork", json={"checkpoint": checkpoint, "state_patch": {"plan": 5}}
    )

    assert response.status_code == 400
    assert response.json()["error"]["code"] == ErrorCode.VAL_002


async def test_unknown_run_and_checkpoint_routes_are_404(served_runs):
    _, _, api = served_runs

    assert (await api.get("/v1/runs/missing/checkpoints")).status_code == 404
    assert (await api.post("/v1/runs/missing/fork", json={"checkpoint": "c"})).status_code == 404
    missing = await api.post("/v1/runs/src/fork", json={"checkpoint": "nope"})
    assert missing.status_code == 404 and missing.json()["error"]["code"] == ErrorCode.NF_001


async def test_an_existing_new_run_id_is_409(served_runs):
    runs, _, api = served_runs
    checkpoint = await checkpoint_before(runs, "researcher")

    response = await api.post("/v1/runs/src/fork", json={"checkpoint": checkpoint, "run_id": "src"})

    assert response.status_code == 409
    assert response.json()["error"]["code"] == ErrorCode.GRAPH_006


async def test_a_malformed_checkpoint_id_is_400_without_the_value(served_runs):
    _, _, api = served_runs

    response = await api.post("/v1/runs/src/fork", json={"checkpoint": " c\n"})

    assert response.status_code == 400
    assert response.json()["error"]["code"] == ErrorCode.VAL_002
    assert " c\n" not in response.text


@pytest.mark.parametrize("query", ["?iteration=0", "?iteration=-1", "?iteration=x"])
async def test_an_iteration_query_on_a_mission_or_malformed_is_400(served_runs, query):
    _, _, api = served_runs

    response = await api.get(f"/v1/runs/src/checkpoints{query}")

    assert response.status_code == 400
    assert response.json()["error"]["code"] == ErrorCode.VAL_002


async def test_an_iteration_hint_on_a_mission_fork_is_400(served_runs):
    runs, _, api = served_runs
    checkpoint = await checkpoint_before(runs, "researcher")

    for iteration in (0, -1):
        response = await api.post(
            "/v1/runs/src/fork",
            json={"checkpoint": checkpoint, "iteration": iteration, "run_id": "fork-1"},
        )
        assert response.status_code == 400
        assert response.json()["error"]["code"] == ErrorCode.VAL_002
    assert runs.store.get("fork-1") is None


SCRATCH = {"ref": "memorysets/run-scratch@0.2.0", "as": "scratch"}


def mission_with_spaces(*aliases: str):
    return make_mission(
        nodes=THREE_NODES,
        edges=[
            {"from": "START", "to": "planner"},
            {"from": "planner", "to": "researcher"},
            {"from": "researcher", "to": "writer"},
            {"from": "writer", "to": "END"},
        ],
        memory={"spaces": [{**SCRATCH, "as": alias} for alias in aliases]},
    )


@pytest.fixture
async def served_spaces(request):
    aliases = getattr(request, "param", ("scratch",))
    runs = service_of(mission_with_spaces(*aliases), scripted())
    await finished_source(runs)
    app = create_app(runs.store, runs=runs)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://cp"
    ) as client:
        yield runs, client


async def test_fork_inheriting_run_memory_exposes_the_source_spaces_read_only(served_spaces):
    runs, api = served_spaces
    checkpoint = await checkpoint_before(runs, "researcher")

    response = await api.post(
        "/v1/runs/src/fork",
        json={"checkpoint": checkpoint, "inherit_run_memory": True, "run_id": "fork-1"},
    )
    await settle(runs)

    assert response.status_code == 202
    assert response.json()["inherited_memory"] == {"origin.scratch": "run:src:scratch"}
    [row] = runs.store.inherited("fork-1")
    assert (row.alias, row.origin_run, row.origin_alias) == ("origin.scratch", "src", "scratch")
    # 조회 표면은 그대로다 — 상속은 fork 응답에만
    assert "inherited_memory" not in (await api.get("/v1/runs/fork-1")).json()


async def test_a_fork_of_a_fork_flattens_inheritance_to_the_first_source(served_spaces):
    runs, _ = served_spaces
    checkpoint = await checkpoint_before(runs, "researcher")
    await runs.fork("src", checkpoint, {}, new_run_id="fork-1", inherit_run_memory=True)
    await settle(runs)
    again = await checkpoint_before(runs, "writer", run_id="fork-1")

    await runs.fork("fork-1", again, {}, new_run_id="fork-2", inherit_run_memory=True)
    await settle(runs)

    rows = {
        r.alias: (r.origin_run, r.origin_alias, r.space_id) for r in runs.store.inherited("fork-2")
    }
    assert rows == {
        "origin.scratch": ("fork-1", "scratch", "run:fork-1:scratch"),
        "origin.origin.scratch": ("src", "scratch", "run:src:scratch"),
    }
    assert sorted(runs.store.inheritors("run:src:scratch")) == ["fork-1", "fork-2"]


@pytest.mark.parametrize("served_spaces", [("scratch", "origin.scratch")], indirect=True)
async def test_an_inherited_alias_colliding_with_the_fork_own_space_is_400(served_spaces):
    runs, api = served_spaces
    checkpoint = await checkpoint_before(runs, "researcher")

    response = await api.post(
        "/v1/runs/src/fork",
        json={"checkpoint": checkpoint, "inherit_run_memory": True, "run_id": "fork-1"},
    )

    assert response.status_code == 400
    error = response.json()["error"]
    assert error["code"] == ErrorCode.VAL_002
    assert error["details"] == {"field": "inherit_run_memory", "reason": "alias_conflict"}
    assert runs.store.get("fork-1") is None
    assert "fork-1" not in runs.drivers


async def test_an_inherited_alias_past_the_length_rule_is_400(served_spaces, monkeypatch):
    """평탄화로 길어진 노출 별칭은 space id 가 유효해도 거절한다 — 기록은 남지 않는다."""
    runs, api = served_spaces
    checkpoint = await checkpoint_before(runs, "researcher")
    origin_alias = "a" * (MAX_TARGET_CHARS - len("origin.origin.") + 1)
    old = InheritedSpace(
        "src", f"origin.{origin_alias}", "old", origin_alias, f"run:old:{origin_alias}"
    )
    original = runs.store.inherited
    monkeypatch.setattr(
        runs.store, "inherited", lambda run_id: (old,) if run_id == "src" else original(run_id)
    )

    response = await api.post(
        "/v1/runs/src/fork",
        json={"checkpoint": checkpoint, "inherit_run_memory": True, "run_id": "fork-1"},
    )

    assert response.status_code == 400
    assert response.json()["error"]["details"] == {
        "field": "inherit_run_memory",
        "reason": "alias_invalid",
    }
    assert runs.store.get("fork-1") is None
    assert "fork-1" not in runs.drivers


async def test_inheriting_from_a_run_without_run_spaces_inherits_nothing(served_runs):
    runs, _, api = served_runs
    checkpoint = await checkpoint_before(runs, "researcher")

    response = await api.post(
        "/v1/runs/src/fork",
        json={"checkpoint": checkpoint, "inherit_run_memory": True, "run_id": "fork-1"},
    )

    assert response.status_code == 202
    assert response.json()["inherited_memory"] == {}
    assert runs.store.inherited("fork-1") == ()


async def test_a_fork_without_inheritance_records_no_rows(served_spaces):
    runs, api = served_spaces
    checkpoint = await checkpoint_before(runs, "researcher")

    response = await api.post("/v1/runs/src/fork", json={"checkpoint": checkpoint, "run_id": "f"})

    assert response.status_code == 202
    assert response.json()["inherited_memory"] == {}
    assert runs.store.inherited("f") == ()
    assert runs.store.inheritors("run:src:scratch") == ()


async def test_a_memory_checkpointer_is_501_for_both_routes():
    async with open_checkpointer("memory") as memory:
        runs = service_of(three_node_mission(), scripted(), memory)
        await finished_source(runs)
        app = create_app(runs.store, runs=runs)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://cp"
        ) as api:
            listed = await api.get("/v1/runs/src/checkpoints")
            forked = await api.post("/v1/runs/src/fork", json={"checkpoint": "c"})

    assert listed.status_code == 501 and forked.status_code == 501
