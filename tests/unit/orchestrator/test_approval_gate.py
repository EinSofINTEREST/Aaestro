"""승인 게이트 — `approval: before` 노드 앞에서 사람의 결정을 기다린다 (#362)."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from langgraph.checkpoint.memory import MemorySaver
from prometheus_client import CollectorRegistry
from structlog.testing import capture_logs

from aaestro.core.agent import TaskResult
from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.core.topology import GraphTopology
from aaestro.observability.metrics import Metrics
from aaestro.orchestrator.builder import build_graph, node_task_id, task_scope
from aaestro.orchestrator.checkpoint import CheckpointerKind, mark_checkpointer_kind
from aaestro.orchestrator.run import RunManager, RunStatus
from aaestro.orchestrator.runs import RunService
from aaestro.orchestrator.runstore import WAITING_HUMAN, RunRecord, SqliteRunStore
from aaestro.orchestrator.submit import ForkPoint, RunSubmitter
from aaestro.runtime.deployments import DeploymentRecord, DeploymentStatus
from tests.fixtures.keys import RESEARCH_PIPELINE
from tests.fixtures.topologies import make_mission

NODES = [
    {
        "id": "planner",
        "agent": "agents/planner@0.1.0",
        "input_map": {"query": "state.query"},
        "output_map": {"plan": "output.plan"},
    },
    {
        "id": "researcher",
        "agent": "agents/researcher@0.1.0",
        "input_map": {"plan": "state.plan"},
        "output_map": {"report": "output.report"},
    },
]


def gated_mission(gated: bool = True, **approval: Any) -> GraphTopology:
    """researcher 앞에서 승인을 기다리는 mission — 스키마 검증을 지나는 선언."""
    if not gated:
        return make_mission(nodes=NODES)
    researcher = {**NODES[1], "approval": "before", **approval}
    return make_mission(nodes=[NODES[0], researcher])


class RecordingRuntime:
    """노드 호출을 기록하고 정해진 출력으로 완료한다."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict[str, Any]]] = []

    async def invoke(self, node: Any, task: Any) -> TaskResult:
        self.calls.append((node.id, task.task_id, dict(task.input)))
        output = {"plan": "p1"} if node.id == "planner" else {"report": f"r:{task.input['plan']}"}
        return TaskResult.completed(task, output=output)

    def nodes(self) -> list[str]:
        return [node_id for node_id, _, _ in self.calls]


class FakeCatalog:
    def __init__(self, topology: GraphTopology) -> None:
        self.topology = topology

    def graph(self, name: str) -> GraphTopology:
        assert name == self.topology.metadata.name
        return self.topology


class FakeDeployments:
    def __init__(self, graph: str) -> None:
        self.record = DeploymentRecord(
            deployment_id="dep-1", graph=graph, version="1.0.0", status=DeploymentStatus.READY
        )

    def get(self, deployment_id: str) -> DeploymentRecord:
        return self.record

    def deployments(self) -> list[DeploymentRecord]:
        return [self.record]


def durable_saver() -> MemorySaver:
    saver = MemorySaver()
    # 프로세스를 넘는 백엔드로 연 saver 처럼 표시한다 — 테스트는 같은 객체를 두 "프로세스" 가 쓴다
    mark_checkpointer_kind(saver, CheckpointerKind.POSTGRES)
    return saver


def process(
    path: str,
    saver: Any,
    topology: GraphTopology,
    runtime: RecordingRuntime | None = None,
    metrics: Metrics | None = None,
    max_runs: int = 10,
) -> RunService:
    """같은 run 저장소와 checkpointer 를 쓰는 control plane 하나."""
    store = SqliteRunStore(path=path)
    submitter = RunSubmitter(
        runtime=runtime or RecordingRuntime(),
        manager=RunManager(store=store, max_concurrent_runs=max_runs),
        checkpointer=saver,
        metrics=metrics,
    )
    return RunService(
        catalog=FakeCatalog(topology),
        deployments=FakeDeployments(topology.metadata.name),
        submitter=submitter,
        store=store,
        checkpointer=saver,
    )


async def settle(runs: RunService) -> None:
    while runs.drivers:
        await asyncio.gather(*list(runs.drivers.values()))


async def parked(tmp_path, **kwargs: Any) -> tuple[RunService, RecordingRuntime, str]:
    runtime = RecordingRuntime()
    runs = process(
        str(tmp_path / "runs.db"),
        kwargs.pop("saver", durable_saver()),
        gated_mission(),
        runtime=runtime,
        **kwargs,
    )
    record = await runs.submit("dep-1", {"query": "q"})
    await settle(runs)
    return runs, runtime, record.run_id


def metrics() -> Metrics:
    return Metrics(registry=CollectorRegistry())


# --- 대기 ---------------------------------------------------------------------------


async def test_a_gated_node_parks_the_run_before_calling_its_agent(tmp_path):
    registry = metrics()
    runs, runtime, run_id = await parked(tmp_path, metrics=registry)

    record = runs.store.get(run_id)
    assert record.status == WAITING_HUMAN
    assert runtime.nodes() == ["planner"]
    assert record.gate is not None and record.gate.node_id == "researcher"
    assert record.gate.kind == "before" and record.gate.iteration == 0
    # 값이 아니라 필드별 추정 토큰 수만 — 예약 채널은 빠진다
    assert all(isinstance(v, int) for v in record.gate.summary.values())
    assert "query" in record.gate.summary and "_iterations" not in record.gate.summary
    assert runs.result_of(run_id).status is RunStatus.WAITING_HUMAN
    # 슬롯을 돌려줬다 — release 가 FAILED 로 덮지 않았다
    manager = runs.submitter.manager
    assert manager.active(runs.catalog.topology.spec.mode) == 0
    assert manager.runs[run_id].status is RunStatus.WAITING_HUMAN
    sample = registry.registry.get_sample_value
    labels = {"graph": RESEARCH_PIPELINE, "mode": "mission"}
    assert sample("aaestro_runs_active", labels) == 0.0
    assert not sample("aaestro_runs_total", {**labels, "status": "failed"})


async def test_a_declared_approval_timeout_sets_the_gate_deadline(tmp_path):
    runtime = RecordingRuntime()
    topology = gated_mission(approval_timeout_s=90)
    runs = process(str(tmp_path / "runs.db"), durable_saver(), topology, runtime)

    record = await runs.submit("dep-1", {"query": "q"})
    await settle(runs)

    gate = runs.store.get(record.run_id).gate
    assert gate is not None
    assert gate.deadline == pytest.approx(gate.requested_at + 90)


async def test_a_gate_without_timeout_has_no_deadline(tmp_path):
    runs, _, run_id = await parked(tmp_path)

    assert runs.store.get(run_id).gate.deadline is None


async def test_a_graph_without_gates_runs_straight_through(tmp_path):
    runtime = RecordingRuntime()
    runs = process(str(tmp_path / "runs.db"), durable_saver(), gated_mission(False), runtime)

    record = await runs.submit("dep-1", {"query": "q"})
    await settle(runs)

    assert runs.store.get(record.run_id).status == "completed"
    assert runtime.nodes() == ["planner", "researcher"]


# --- 결정 ---------------------------------------------------------------------------


async def test_approve_runs_the_gated_node_once_without_rerunning_earlier_ones(tmp_path):
    registry = metrics()
    runs, runtime, run_id = await parked(tmp_path, metrics=registry)
    gate_id = runs.store.get(run_id).gate.gate_id

    decision = await runs.decide(run_id, gate_id, "approve", by="alice", reason="ok")
    await settle(runs)

    assert decision.verdict == "approve" and decision.decided_by == "alice"
    assert runtime.nodes() == ["planner", "researcher"]
    assert runs.store.get(run_id).status == "completed"
    assert runs.result_of(run_id).state["report"] == "r:p1"
    assert [e.decision.verdict for e in runs.store.decisions(run_id)] == ["approve"]
    sample = registry.registry.get_sample_value
    labels = {"graph": RESEARCH_PIPELINE, "verdict": "approve"}
    assert sample("aaestro_approval_decisions_total", labels) == 1.0


async def test_the_gated_node_task_id_matches_an_ungated_run(tmp_path):
    """결정은 epoch 를 올리지 않는다 — 대기한 노드의 task_id 가 대기 없는 run 과 같다 (#743)."""
    saver = durable_saver()
    runs, runtime, run_id = await parked(tmp_path, saver=saver)
    record = runs.store.get(run_id)
    await runs.decide(run_id, record.gate.gate_id, "approve", by="alice")
    await settle(runs)

    expected = node_task_id(run_id, task_scope(record.nonce, record.epoch), "researcher", 0)
    assert runtime.calls[1][1] == expected
    assert runs.store.get(run_id).epoch == record.epoch


async def test_edit_feeds_the_patched_state_to_the_gated_node(tmp_path):
    runs, runtime, run_id = await parked(tmp_path)
    gate_id = runs.store.get(run_id).gate.gate_id

    decision = await runs.decide(run_id, gate_id, "edit", by="alice", state_patch={"plan": "fixed"})
    await settle(runs)

    assert decision.patched_fields == ("plan",)
    assert runtime.calls[1][2] == {"plan": "fixed"}
    state = runs.result_of(run_id).state
    assert state["plan"] == "fixed" and state["report"] == "r:fixed"


@pytest.mark.parametrize(
    "patch",
    [{"report": 1}, {"nope": "x"}, {"_iterations": {}}],
    ids=["type", "unknown", "reserved"],
)
async def test_a_bad_edit_patch_is_refused_before_anything_is_recorded(tmp_path, patch):
    runs, runtime, run_id = await parked(tmp_path)
    gate_id = runs.store.get(run_id).gate.gate_id

    with pytest.raises(AaestroError) as caught:
        await runs.decide(run_id, gate_id, "edit", by="alice", state_patch=patch)

    assert caught.value.code == ErrorCode.VAL_002
    assert runs.store.decisions(run_id) == ()
    assert runs.store.get(run_id).status == WAITING_HUMAN
    assert runtime.nodes() == ["planner"]


@pytest.mark.parametrize(
    ("verdict", "patch"),
    [("timeout", None), ("drained", None), ("approve", {"plan": "x"}), ("edit", None)],
)
async def test_a_verdict_that_does_not_fit_is_refused(tmp_path, verdict, patch):
    runs, _, run_id = await parked(tmp_path)
    gate_id = runs.store.get(run_id).gate.gate_id

    with pytest.raises(AaestroError) as caught:
        await runs.decide(run_id, gate_id, verdict, by="alice", state_patch=patch)

    assert caught.value.code == ErrorCode.VAL_002
    assert runs.store.decisions(run_id) == ()


async def test_the_decision_audit_line_names_the_run_submitter_and_the_requester(tmp_path):
    """채널이 낸 run 은 대기 · 결정을 지나도 채널의 것이다 — 감사 줄이 둘을 가른다 (#1080)."""
    runs = process(str(tmp_path / "runs.db"), durable_saver(), gated_mission())
    record = await runs.submit("dep-1", {"query": "q"}, submitted_by="channel")
    await settle(runs)
    parked_record = runs.store.get(record.run_id)
    assert parked_record.status == WAITING_HUMAN
    assert parked_record.submitted_by == "channel"

    with capture_logs() as logs:
        await runs.decide(
            record.run_id,
            parked_record.gate.gate_id,
            "approve",
            by="alice",
            reason="secret",
            requested_by="channel",
        )
        await settle(runs)

    [line] = [line for line in logs if line["event"] == "approval decision recorded"]
    assert line["submitted_by"] == "channel"
    assert line["requested_by"] == "channel"
    assert "secret" not in str(line)
    assert runs.store.get(record.run_id).submitted_by == "channel"


async def test_reject_stops_the_run_without_calling_the_gated_node(tmp_path):
    registry = metrics()
    runs, runtime, run_id = await parked(tmp_path, metrics=registry)
    gate_id = runs.store.get(run_id).gate.gate_id

    await runs.decide(run_id, gate_id, "reject", by="alice", reason="no")
    await settle(runs)

    assert runs.store.get(run_id).status == "stopped"
    assert runtime.nodes() == ["planner"]
    sample = registry.registry.get_sample_value
    assert (
        sample(
            "aaestro_runs_total",
            {"graph": RESEARCH_PIPELINE, "mode": "mission", "status": "stopped"},
        )
        == 1.0
    )
    assert (
        sample(
            "aaestro_approval_decisions_total", {"graph": RESEARCH_PIPELINE, "verdict": "reject"}
        )
        == 1.0
    )


async def test_a_decided_gate_and_a_wrong_gate_are_refused(tmp_path):
    runs, _, run_id = await parked(tmp_path)
    gate_id = runs.store.get(run_id).gate.gate_id

    with pytest.raises(AaestroError) as wrong:
        await runs.decide(run_id, "other-gate", "approve", by="alice")
    assert wrong.value.code == ErrorCode.GRAPH_006

    await runs.decide(run_id, gate_id, "reject", by="alice")
    with pytest.raises(AaestroError) as again:
        await runs.decide(run_id, gate_id, "approve", by="bob")
    assert again.value.code == ErrorCode.GRAPH_006


async def test_a_run_that_is_not_waiting_is_refused(tmp_path):
    runs = process(str(tmp_path / "runs.db"), durable_saver(), gated_mission(False))
    record = await runs.submit("dep-1", {"query": "q"})
    await settle(runs)

    with pytest.raises(AaestroError) as caught:
        await runs.decide(record.run_id, "g", "approve", by="alice")
    assert caught.value.code == ErrorCode.GRAPH_006

    with pytest.raises(AaestroError) as missing:
        await runs.decide("run-nope", "g", "approve", by="alice")
    assert missing.value.code == ErrorCode.NF_001


async def test_approve_without_a_free_slot_records_nothing(tmp_path):
    runs, _, run_id = await parked(tmp_path, max_runs=1)
    gate_id = runs.store.get(run_id).gate.gate_id
    # 다른 run 이 하나뿐인 슬롯을 쥐고 있다
    runs.submitter.manager.acquire(gated_mission(False), run_id="busy")

    with pytest.raises(AaestroError) as caught:
        await runs.decide(run_id, gate_id, "approve", by="alice")

    assert caught.value.code == ErrorCode.GRAPH_001
    assert runs.store.decisions(run_id) == ()
    assert runs.store.get(run_id).status == WAITING_HUMAN


async def test_two_approvals_racing_for_one_slot_leave_the_loser_waiting(tmp_path):
    runs, _, first = await parked(tmp_path, max_runs=1)
    second = (await runs.submit("dep-1", {"query": "q2"})).run_id
    await settle(runs)
    first_gate = runs.store.get(first).gate.gate_id
    second_gate = runs.store.get(second).gate.gate_id
    release, resume = asyncio.Event(), runs.submitter.resume

    async def held(*args: Any, **kwargs: Any) -> Any:
        await release.wait()
        return await resume(*args, **kwargs)

    runs.submitter.resume = held  # type: ignore[method-assign]

    await runs.decide(first, first_gate, "approve", by="alice")
    # 첫 재개 드라이버가 슬롯을 잡기 전 — 결정이 잡은 예약이 슬롯을 지킨다
    with pytest.raises(AaestroError) as caught:
        await runs.decide(second, second_gate, "approve", by="alice")
    release.set()
    await settle(runs)

    assert caught.value.code == ErrorCode.GRAPH_001
    assert runs.store.get(first).status == "completed"
    assert runs.store.decisions(second) == ()
    assert runs.store.get(second).status == WAITING_HUMAN
    # 예약은 핸들로 넘어간 뒤 놓였다 — 남은 대기는 이제 이을 수 있다
    assert runs.submitter.manager.active(runs.catalog.topology.spec.mode) == 0
    await runs.decide(second, second_gate, "approve", by="alice")
    await settle(runs)
    assert runs.store.get(second).status == "completed"


async def test_a_resumed_run_that_is_still_running_holds_exactly_one_slot(tmp_path):
    """예약이 핸들로 넘어간 뒤 놓이지 않으면 실행 중에 예약 1 + 핸들 1 = 2 로 센다."""
    started, release = asyncio.Event(), asyncio.Event()

    class BlockingRuntime(RecordingRuntime):
        async def invoke(self, node: Any, task: Any) -> TaskResult:
            if node.id == "researcher":
                started.set()
                await release.wait()
            return await super().invoke(node, task)

    runtime = BlockingRuntime()
    release.set()  # 첫 실행은 planner 뒤 게이트에서 멈추므로 막을 일이 없다
    runs = process(str(tmp_path / "runs.db"), durable_saver(), gated_mission(), runtime=runtime)
    record = await runs.submit("dep-1", {"query": "q"})
    await settle(runs)
    release.clear()
    gate_id = runs.store.get(record.run_id).gate.gate_id
    mode = runs.catalog.topology.spec.mode

    await runs.decide(record.run_id, gate_id, "approve", by="alice")
    await asyncio.wait_for(started.wait(), timeout=5)

    assert runs.store.get(record.run_id).status == "running"
    assert runs.submitter.manager.active(mode) == 1
    release.set()
    await settle(runs)
    assert runs.submitter.manager.active(mode) == 0


@pytest.mark.parametrize("outcome", ["lost", "raised"])
async def test_a_decision_that_is_not_recorded_releases_its_slot(tmp_path, monkeypatch, outcome):
    runs, _, run_id = await parked(tmp_path, max_runs=1)
    gate_id = runs.store.get(run_id).gate.gate_id

    def decide(*_: Any, **__: Any) -> bool:
        if outcome == "raised":
            raise RuntimeError("store down")
        return False

    monkeypatch.setattr(runs.store, "decide", decide)
    with pytest.raises((AaestroError, RuntimeError)):
        await runs.decide(run_id, gate_id, "approve", by="alice")

    assert runs.submitter.manager.active(runs.catalog.topology.spec.mode) == 0


async def test_a_resume_that_fails_before_its_run_starts_releases_its_slot(tmp_path, monkeypatch):
    runs, _, run_id = await parked(tmp_path, max_runs=1)
    gate_id = runs.store.get(run_id).gate.gate_id

    release = asyncio.Event()

    async def broken(*_: Any, **__: Any) -> Any:
        await release.wait()
        raise AaestroError(category=ErrorCategory.STORAGE, code=ErrorCode.STOR_002, message="x")

    monkeypatch.setattr(runs.submitter, "resume", broken)
    await runs.decide(run_id, gate_id, "approve", by="alice")
    # 끝난 구동기는 스스로 drivers 에서 빠진다 — 게이트로 붙잡아 둔 동안 집는다 (#1284)
    driver = runs.drivers[run_id]
    release.set()
    with pytest.raises(AaestroError):
        await driver

    assert runs.submitter.manager.active(runs.catalog.topology.spec.mode) == 0


# --- drain --------------------------------------------------------------------------


async def test_drain_closes_a_waiting_gate_and_stops_the_run(tmp_path):
    registry = metrics()
    runs, runtime, run_id = await parked(tmp_path, metrics=registry)

    record = await runs.drain(run_id)

    assert record.status == "stopped" and record.gate is None
    entries = runs.store.decisions(run_id)
    assert [(e.decision.verdict, e.decision.decided_by) for e in entries] == [
        ("drained", "operator")
    ]
    assert runtime.nodes() == ["planner"]
    assert (
        registry.registry.get_sample_value(
            "aaestro_approval_decisions_total", {"graph": RESEARCH_PIPELINE, "verdict": "drained"}
        )
        == 1.0
    )


async def test_a_drain_recorded_just_before_the_park_closes_the_gate(tmp_path, monkeypatch):
    # #1003 — 게이트에 닿은 뒤 park 직전에 다른 control plane 이 drain 을 요청했다
    registry = metrics()
    runs = process(str(tmp_path / "runs.db"), durable_saver(), gated_mission(), metrics=registry)
    store = runs.submitter.manager.store
    park = store.park

    def drained_first(run_id: str, owner: str, gate: Any) -> str | None:
        store.request_drain(run_id)
        return park(run_id, owner, gate)

    monkeypatch.setattr(store, "park", drained_first)
    record = await runs.submit("dep-1", {"query": "q"})
    await settle(runs)

    assert runs.store.get(record.run_id).status == "stopped"
    assert runs.store.get(record.run_id).gate is None
    assert [e.decision.verdict for e in runs.store.decisions(record.run_id)] == ["drained"]
    sample = registry.registry.get_sample_value
    labels = {"graph": RESEARCH_PIPELINE, "mode": "mission"}
    assert sample("aaestro_runs_total", {**labels, "status": "stopped"}) == 1.0
    assert sample("aaestro_runs_active", labels) == 0.0


async def test_drain_of_an_unknown_run_is_not_found(tmp_path):
    runs = process(str(tmp_path / "runs.db"), durable_saver(), gated_mission())

    with pytest.raises(AaestroError) as caught:
        await runs.drain("run-nope")
    assert caught.value.code == ErrorCode.NF_001


# --- 프로세스를 넘는 결정 -------------------------------------------------------------


async def test_another_process_decides_and_completes_the_run(tmp_path):
    saver = durable_saver()
    path = str(tmp_path / "runs.db")
    first, first_runtime, run_id = await parked(tmp_path, saver=saver)
    second_runtime = RecordingRuntime()
    second = process(path, saver, gated_mission(), runtime=second_runtime)

    gate_id = second.store.get(run_id).gate.gate_id
    await second.decide(run_id, gate_id, "approve", by="alice")
    await settle(second)

    assert first.store.get(run_id).status == "completed"
    assert first_runtime.nodes() == ["planner"]
    assert second_runtime.nodes() == ["researcher"]


# --- 휘발 저장소 거절 ------------------------------------------------------------------


def volatile(tmp_path, *, store: bool = True) -> RunSubmitter:
    return RunSubmitter(
        runtime=RecordingRuntime(),
        manager=RunManager(store=SqliteRunStore(path=str(tmp_path / "runs.db")) if store else None),
        checkpointer=MemorySaver(),
    )


async def test_a_gated_graph_is_refused_without_a_durable_checkpointer(tmp_path):
    submitter = volatile(tmp_path)
    topology = gated_mission()

    with pytest.raises(AaestroError) as submitted:
        await submitter.submit(topology, {"query": "q"}, run_id="r1")
    # 재개는 이어갈 checkpoint 를 읽은 뒤 관문을 지난다 — 이 프로세스가 쥔 기록과 checkpoint 를 둔다
    graph = build_graph(
        gated_mission(False), RecordingRuntime(), checkpointer=submitter.checkpointer
    )
    await graph.ainvoke({"query": "q"}, config={"configurable": {"thread_id": "r0"}})
    lease = submitter.manager.lease
    assert submitter.manager.store.create(
        RunRecord(
            run_id="r0",
            graph=topology.metadata.name,
            mode="mission",
            status="running",
            owner=lease.owner,
            lease_until=lease.until(),
        )
    )
    with pytest.raises(AaestroError) as resumed:
        await submitter.resume(topology, "r0")
    point = ForkPoint(thread="r0", checkpoint="c", iteration=None, patch={})
    with pytest.raises(AaestroError) as forked:
        await submitter.fork(topology, point, run_id="r2")

    for caught in (submitted, resumed, forked):
        assert caught.value.code == ErrorCode.GRAPH_001
        assert caught.value.details["nodes"] == ["researcher"]


async def test_a_gated_graph_is_refused_without_a_run_store(tmp_path):
    submitter = volatile(tmp_path, store=False)
    submitter.use_checkpointer(durable_saver())

    with pytest.raises(AaestroError) as caught:
        await submitter.submit(gated_mission(), {"query": "q"}, run_id="r1")
    assert caught.value.code == ErrorCode.GRAPH_001


# --- approval: after (#1002) ---------------------------------------------------------


def held_mission(**spec: Any) -> GraphTopology:
    """planner 의 출력을 결정까지 보류하는 mission."""
    return make_mission(nodes=[{**NODES[0], "approval": "after"}, NODES[1]], **spec)


async def parked_after(
    tmp_path, topology: GraphTopology | None = None, runtime: RecordingRuntime | None = None
) -> tuple[RunService, RecordingRuntime, str]:
    runtime = runtime or RecordingRuntime()
    runs = process(str(tmp_path / "runs.db"), durable_saver(), topology or held_mission(), runtime)
    record = await runs.submit("dep-1", {"query": "q"})
    await settle(runs)
    return runs, runtime, record.run_id


async def checkpoint_values(runs: RunService, run_id: str) -> dict[str, Any]:
    graph = build_graph(
        runs.catalog.topology, RecordingRuntime(), checkpointer=runs.submitter.checkpointer
    )
    snapshot = await graph.aget_state({"configurable": {"thread_id": run_id}})
    return dict(snapshot.values)


async def test_an_after_gate_holds_the_output_until_the_decision(tmp_path):
    runs, runtime, run_id = await parked_after(tmp_path)

    record = runs.store.get(run_id)
    assert record.status == WAITING_HUMAN
    assert record.gate.node_id == "planner" and record.gate.kind == "after"
    assert record.gate.iteration == 0
    # 에이전트는 돌았지만 그 출력은 state 에 없다 — 결정할 대상으로만 보인다
    assert runtime.nodes() == ["planner"]
    assert (await checkpoint_values(runs, run_id)).get("plan") is None
    assert "plan" in record.gate.summary
    assert (await runs.gate_values(run_id))["plan"] == "p1"


async def test_approving_an_after_gate_merges_the_output_without_rerunning_the_agent(tmp_path):
    runs, runtime, run_id = await parked_after(tmp_path)
    record = runs.store.get(run_id)

    await runs.decide(run_id, record.gate.gate_id, "approve", by="alice")
    await settle(runs)

    assert runtime.nodes() == ["planner", "researcher"]
    # 결정은 에이전트 태스크를 다시 만들지 않는다 — 대기 없는 run 과 같은 task_id
    scope = task_scope(record.nonce, record.epoch)
    assert runtime.calls[0][1] == node_task_id(run_id, scope, "planner", 0)
    assert runtime.calls[1][2] == {"plan": "p1"}
    state = runs.result_of(run_id).state
    assert state["plan"] == "p1" and state["report"] == "r:p1"
    assert "_approval_pending" not in state
    assert runs.store.get(run_id).status == "completed"


async def test_edit_on_an_after_gate_patches_the_held_output(tmp_path):
    runs, runtime, run_id = await parked_after(tmp_path)
    gate_id = runs.store.get(run_id).gate.gate_id

    decision = await runs.decide(run_id, gate_id, "edit", by="alice", state_patch={"plan": "fixed"})
    await settle(runs)

    assert decision.patched_fields == ("plan",)
    assert runtime.nodes() == ["planner", "researcher"]
    assert runtime.calls[1][2] == {"plan": "fixed"}
    state = runs.result_of(run_id).state
    assert state["plan"] == "fixed" and state["report"] == "r:fixed"


async def test_a_bad_edit_on_an_after_gate_is_checked_against_the_held_output(tmp_path):
    runs, _, run_id = await parked_after(tmp_path)
    gate_id = runs.store.get(run_id).gate.gate_id

    with pytest.raises(AaestroError) as caught:
        await runs.decide(run_id, gate_id, "edit", by="alice", state_patch={"report": 1})

    assert caught.value.code == ErrorCode.VAL_002
    assert runs.store.get(run_id).status == WAITING_HUMAN


async def test_reject_on_an_after_gate_stops_the_run_without_merging_the_output(tmp_path):
    runs, runtime, run_id = await parked_after(tmp_path)
    gate_id = runs.store.get(run_id).gate.gate_id

    await runs.decide(run_id, gate_id, "reject", by="alice")
    await settle(runs)

    assert runs.store.get(run_id).status == "stopped"
    assert runtime.nodes() == ["planner"]
    assert (await checkpoint_values(runs, run_id)).get("plan") is None


@pytest.mark.parametrize(
    ("kind", "node"), [("after", "planner"), ("before", "researcher")], ids=["after", "before"]
)
async def test_resuming_a_rejected_run_asks_the_same_gate_again(tmp_path, kind, node):
    """reject 는 run 을 멈출 뿐 — 재개하면 같은 게이트를 다시 묻고 에이전트는 다시 돌지 않는다."""
    runs, runtime, run_id = await (parked_after(tmp_path) if kind == "after" else parked(tmp_path))
    gate_id = runs.store.get(run_id).gate.gate_id
    await runs.decide(run_id, gate_id, "reject", by="alice")
    await settle(runs)

    await runs.resume(run_id)
    await settle(runs)

    record = runs.store.get(run_id)
    assert record.status == WAITING_HUMAN
    assert (record.gate.node_id, record.gate.kind) == (node, kind)
    assert record.gate.gate_id != gate_id
    assert runtime.nodes() == ["planner"]
    assert (await checkpoint_values(runs, run_id)).get("report") is None


class CountingRuntime(RecordingRuntime):
    """planner 가 부를 때마다 다른 plan (p1, p2, …) 을 낸다 — 순환을 한 번만 돌게."""

    async def invoke(self, node: Any, task: Any) -> TaskResult:
        result = await super().invoke(node, task)
        if node.id != "planner":
            return result
        return result.model_copy(update={"output": {"plan": f"p{self.nodes().count('planner')}"}})


def looping_mission(max_iterations: int) -> GraphTopology:
    edges = [
        {"from": "START", "to": "planner"},
        {
            "from": "planner",
            "to": "planner",
            "condition": 'state.plan == "p1"',
            "max_iterations": max_iterations,
        },
        {"from": "planner", "to": "researcher"},
        {"from": "researcher", "to": "END"},
    ]
    return held_mission(edges=edges)


async def approve_gate(runs: RunService, run_id: str) -> None:
    await runs.decide(run_id, runs.store.get(run_id).gate.gate_id, "approve", by="alice")
    await settle(runs)


async def test_an_after_gate_on_a_cycle_opens_on_every_pass(tmp_path):
    runtime = CountingRuntime()
    runs, _, run_id = await parked_after(tmp_path, looping_mission(2), runtime)

    iterations = []
    while (record := runs.store.get(run_id)).status == WAITING_HUMAN:
        iterations.append(record.gate.iteration)
        await approve_gate(runs, run_id)

    assert iterations == [0, 1]
    assert runtime.nodes() == ["planner", "planner", "researcher"]
    state = runs.result_of(run_id).state
    assert state["plan"] == "p2" and state["report"] == "r:p2"
    # 게이트 노드는 통과 수를 올리지 않는다 — 에이전트 노드의 통과만 센다
    assert state["_iterations"]["planner"] == 2


async def test_the_gate_does_not_eat_into_max_iterations(tmp_path):
    runs, runtime, run_id = await parked_after(tmp_path, looping_mission(1), CountingRuntime())

    await approve_gate(runs, run_id)

    # 첫 통과 뒤 순환 edge 가 상한 1 에 닿는다 — 게이트가 통과를 더 셌다면 같은 실패가 아니다
    result = runs.result_of(run_id)
    assert result.error is not None and result.error.code == ErrorCode.GRAPH_004
    assert runtime.nodes() == ["planner"]


async def test_a_before_gate_then_an_after_gate_open_in_turn(tmp_path):
    nodes = [{**NODES[0], "approval": "before"}, {**NODES[1], "approval": "after"}]
    runs, runtime, run_id = await parked_after(tmp_path, make_mission(nodes=nodes))

    opened = []
    while (record := runs.store.get(run_id)).status == WAITING_HUMAN:
        opened.append((record.gate.node_id, record.gate.kind, list(runtime.nodes())))
        await approve_gate(runs, run_id)

    assert opened == [
        ("planner", "before", []),
        ("researcher", "after", ["planner", "researcher"]),
    ]
    assert runs.store.get(run_id).status == "completed"
    assert runs.result_of(run_id).state["report"] == "r:p1"


async def test_conditions_after_the_gate_read_the_merged_state(tmp_path):
    edges = [
        {"from": "START", "to": "planner"},
        {"from": "planner", "to": "researcher", "condition": 'state.plan == "p1"'},
        {"from": "planner", "to": "END"},
        {"from": "researcher", "to": "END"},
    ]
    runs, runtime, run_id = await parked_after(tmp_path, held_mission(edges=edges))
    gate_id = runs.store.get(run_id).gate.gate_id

    await runs.decide(run_id, gate_id, "approve", by="alice")
    await settle(runs)

    # 조건이 병합 전 state (plan 없음) 를 읽었다면 END 로 갔다
    assert runtime.nodes() == ["planner", "researcher"]
