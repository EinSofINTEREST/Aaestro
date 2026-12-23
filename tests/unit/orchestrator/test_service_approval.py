"""승인 게이트 — service run 의 iteration 이 사람의 결정을 기다린다 (#1003)."""

from __future__ import annotations

import asyncio
import dataclasses
import time
from typing import Any

import pytest

from aaestro.core.agent import TaskResult
from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.core.topology import GraphTopology
from aaestro.observability.metrics import Metrics
from aaestro.orchestrator import submit as submit_module
from aaestro.orchestrator.run import RunHandle, RunLease, RunManager, RunStatus
from aaestro.orchestrator.runs import RunService
from aaestro.orchestrator.runstore import WAITING_HUMAN, GateDecision, SqliteRunStore
from aaestro.orchestrator.submit import RunSubmitter
from tests.fixtures.keys import FEED_MONITOR
from tests.fixtures.topologies import make_service
from tests.unit.orchestrator.test_approval_gate import (
    FakeCatalog,
    FakeDeployments,
    durable_saver,
    metrics,
)

GRAPH = FEED_MONITOR


def gated_service(kind: str = "before", *, watcher_gate: str | None = None) -> GraphTopology:
    """notifier 앞 (또는 뒤) 에서 승인을 기다리는 service — 매 iteration 이 새 항목을 찾는다."""
    watcher: dict[str, Any] = {
        "id": "watcher",
        "agent": "agents/feed-watcher@0.1.0",
        "output_map": {"new_items": "output.new_items"},
    }
    if watcher_gate is not None:
        watcher["approval"] = watcher_gate
    return make_service(
        nodes=[
            watcher,
            {
                "id": "notifier",
                "agent": "agents/notifier@0.1.0",
                "input_map": {"seen_ids": "state.seen_ids"},
                "output_map": {"notified": "output.notified"},
                "approval": kind,
            },
        ]
    )


class FeedRuntime:
    """watcher 는 늘 새 항목을, notifier 는 알린 수를 낸다. ``failing`` 의 노드는 한 번 실패한다."""

    def __init__(self, failing: tuple[str, ...] = ()) -> None:
        self.calls: list[str] = []
        self.inputs: list[dict[str, Any]] = []
        self.failing = list(failing)

    async def invoke(self, node: Any, task: Any) -> TaskResult:
        self.calls.append(node.id)
        self.inputs.append(dict(task.input))
        if node.id in self.failing:
            self.failing.remove(node.id)
            raise AaestroError(
                category=ErrorCategory.RUNTIME, code=ErrorCode.RT_009, message="no replica"
            )
        output = {"new_items": ["a"]} if node.id == "watcher" else {"notified": 1}
        return TaskResult.completed(task, output=output)


def process(
    path: str,
    runtime: FeedRuntime,
    registry: Metrics,
    *,
    saver: Any = None,
    topology: GraphTopology | None = None,
    lease: RunLease | None = None,
) -> RunService:
    """같은 run 저장소 · checkpointer 를 쓰는 control plane 하나 — 둘을 만들면 재시작이다."""
    store = SqliteRunStore(path=path)
    saver = saver if saver is not None else durable_saver()
    return RunService(
        catalog=FakeCatalog(topology or gated_service()),
        deployments=FakeDeployments(GRAPH),
        submitter=RunSubmitter(
            runtime=runtime,
            manager=RunManager(store=store, max_concurrent_runs=10, lease=lease),
            checkpointer=saver,
            metrics=registry,
        ),
        store=store,
        checkpointer=saver,
    )


async def settle(runs: RunService) -> None:
    services = runs.submitter.services
    while services:
        await asyncio.gather(*list(services.values()))


async def parked(
    tmp_path,
    runtime: FeedRuntime,
    registry: Metrics,
    delays: list[float] | None = None,
    *,
    saver: Any = None,
    topology: GraphTopology | None = None,
) -> tuple[RunService, str]:
    topology = topology or gated_service()
    runs = process(str(tmp_path / "runs.db"), runtime, registry, saver=saver, topology=topology)
    sleeps = delays if delays is not None else []

    async def sleep(delay: float) -> None:
        sleeps.append(delay)

    handle = await runs.submitter.start_service(
        topology,
        {"feeds": ["f"]},
        run_id="svc-1",
        # 매 iteration 을 idle 로 본다 — 끝난 iteration 이면 backoff 가 돌았을 것이다
        is_idle=lambda _: True,
        sleep=sleep,
    )
    await settle(runs)
    return runs, handle.run_id


def sample(registry: Metrics, name: str, **labels: str) -> float | None:
    return registry.registry.get_sample_value(name, labels)


async def test_a_waiting_iteration_moves_no_streak_backoff_or_iteration_metric(tmp_path):
    registry = metrics()
    delays: list[float] = []
    runtime = FeedRuntime(failing=("watcher",))
    runs, run_id = await parked(tmp_path, runtime, registry, delays)

    record = runs.store.get(run_id)
    assert record.status == WAITING_HUMAN
    assert record.gate is not None and record.gate.node_id == "notifier"
    # 회차 0 은 실패, 회차 1 이 게이트에서 멈췄다 — 그 회차는 끝나지 않았다
    assert record.iteration == 1 and record.failure_streak == 1
    assert runtime.calls == ["watcher", "watcher"]
    assert delays == []
    iterations = "aaestro_service_iterations_total"
    assert sample(registry, iterations, graph=GRAPH, status="failed") == 1.0
    assert not sample(registry, iterations, graph=GRAPH, status="completed")
    # ServiceRunStalled 의 좌변 — 기다리는 run 은 활성 run 이 아니다
    assert sample(registry, "aaestro_runs_active", graph=GRAPH, mode="service") == 0.0
    assert runs.submitter.manager.active(gated_service().spec.mode) == 0
    # 끝난 run 이 아니다 — runs_total 에 어떤 상태로도 세지 않는다
    for status in ("waiting_human", "stopped", "failed"):
        assert not sample(
            registry, "aaestro_runs_total", graph=GRAPH, mode="service", status=status
        )


async def test_approve_finishes_the_waiting_iteration_and_moves_to_the_next(tmp_path):
    registry = metrics()
    runtime = FeedRuntime()
    runs, run_id = await parked(tmp_path, runtime, registry)
    gate_id = runs.store.get(run_id).gate.gate_id

    await runs.decide(run_id, gate_id, "approve", by="alice")
    await settle(runs)

    # 회차 0 의 notifier 가 한 번 돌고 (watcher 는 다시 돌지 않는다), 회차 1 이 다시 멈춘다
    assert runtime.calls == ["watcher", "notifier", "watcher"]
    record = runs.store.get(run_id)
    assert record.status == WAITING_HUMAN and record.iteration == 1
    assert record.gate is not None and record.gate.gate_id != gate_id
    assert sample(registry, "aaestro_service_iterations_total", graph=GRAPH, status="completed")
    assert sample(registry, "aaestro_runs_active", graph=GRAPH, mode="service") == 0.0


async def test_the_failure_streak_carries_over_a_decision(tmp_path):
    registry = metrics()
    runtime = FeedRuntime(failing=("watcher",))
    runs, run_id = await parked(tmp_path, runtime, registry)
    runtime.failing.append("notifier")

    await runs.decide(run_id, runs.store.get(run_id).gate.gate_id, "approve", by="alice")
    await settle(runs)

    record = runs.store.get(run_id)
    # 회차 0 의 실패 (1) 를 이어받아 notifier 실패가 2 로 센다 — 그 입력으로 회차 2 를 다시 돈다
    assert record.failure_streak == 2 and record.iteration == 2
    assert record.status == WAITING_HUMAN
    assert runtime.calls == ["watcher", "watcher", "notifier", "watcher"]


async def test_reject_stops_the_service_run(tmp_path):
    registry = metrics()
    runtime = FeedRuntime()
    runs, run_id = await parked(tmp_path, runtime, registry)

    await runs.decide(run_id, runs.store.get(run_id).gate.gate_id, "reject", by="alice")
    await settle(runs)

    record = runs.store.get(run_id)
    assert record.status == "stopped" and record.gate is None
    assert runtime.calls == ["watcher"]
    assert not runs.submitter.services
    assert sample(registry, "aaestro_runs_total", graph=GRAPH, mode="service", status="stopped")


async def test_drain_while_waiting_closes_the_gate_and_stops_the_run(tmp_path):
    registry = metrics()
    runtime = FeedRuntime()
    runs, run_id = await parked(tmp_path, runtime, registry)

    record = await runs.drain(run_id)

    assert record.status == "stopped" and record.gate is None
    assert [e.decision.verdict for e in runs.store.decisions(run_id)] == ["drained"]
    assert runtime.calls == ["watcher"]
    assert runs.submitter.manager.runs[run_id].status is RunStatus.STOPPED  # #1052


async def test_the_gate_preview_and_edit_read_the_waiting_iteration(tmp_path):
    runtime = FeedRuntime()
    runs, run_id = await parked(tmp_path, runtime, metrics())

    assert (await runs.gate_values(run_id))["new_items"] == ["a"]
    await runs.decide(
        run_id,
        runs.store.get(run_id).gate.gate_id,
        "edit",
        by="alice",
        state_patch={"seen_ids": ["x"]},
    )
    await settle(runs)

    assert runtime.calls == ["watcher", "notifier", "watcher"]
    assert runs.store.get(run_id).status == WAITING_HUMAN


async def approve(runs: RunService, run_id: str) -> None:
    await runs.decide(run_id, runs.store.get(run_id).gate.gate_id, "approve", by="alice")
    await settle(runs)


# --- 결정 뒤 재개가 끊긴 경우 -----------------------------------------------------------


async def test_a_continuation_that_fails_to_start_asks_the_same_gate_again_on_resume(
    tmp_path, monkeypatch
):
    runtime = FeedRuntime()
    runs, run_id = await parked(tmp_path, runtime, metrics())
    first = runs.store.get(run_id).gate.gate_id
    reads = submit_module._iteration_input

    async def broken(graph: Any, config: Any) -> dict[str, Any]:
        monkeypatch.setattr(submit_module, "_iteration_input", reads)
        raise AaestroError(
            category=ErrorCategory.STORAGE, code=ErrorCode.STOR_002, message="checkpoint gone"
        )

    monkeypatch.setattr(submit_module, "_iteration_input", broken)
    with pytest.raises(AaestroError):
        await runs.decide(run_id, first, "approve", by="alice")
    assert runs.store.get(run_id).status == "running"

    await runs.resume(run_id)
    await settle(runs)

    record = runs.store.get(run_id)
    # 다음 회차로 넘어가지 않았다 — 같은 회차의 같은 게이트를 다시 묻고, notifier 는 돌지 않았다
    assert record.status == WAITING_HUMAN and record.iteration == 0
    assert record.gate is not None and record.gate.node_id == "notifier"
    assert record.gate.gate_id != first
    assert runtime.calls == ["watcher"]


async def test_a_continuation_that_dies_is_picked_up_at_the_same_gate(tmp_path, monkeypatch):
    saver = durable_saver()
    runtime = FeedRuntime()
    runs, run_id = await parked(tmp_path, runtime, metrics(), saver=saver)

    async def dies(*args: Any, **kwargs: Any) -> None:
        return None  # 결정을 기록한 뒤 구동을 띄우기 전에 프로세스가 죽었다

    monkeypatch.setattr(runs.submitter, "continue_service", dies)
    await runs.decide(run_id, runs.store.get(run_id).gate.gate_id, "approve", by="alice")
    assert runs.store.get(run_id).status == "running"

    # 임대가 만료된 뒤의 다른 프로세스
    later = RunLease(owner="proc-b", clock=lambda: time.time() + 3_600)
    other_runtime = FeedRuntime()
    other = process(str(tmp_path / "runs.db"), other_runtime, metrics(), saver=saver, lease=later)
    await other.resume(run_id)
    await settle(other)

    record = other.store.get(run_id)
    assert record.status == WAITING_HUMAN and record.iteration == 0
    assert record.gate is not None and record.gate.node_id == "notifier"
    assert other_runtime.calls == []


async def test_a_resume_at_the_gate_keeps_the_failure_streak(tmp_path, monkeypatch):
    runtime = FeedRuntime(failing=("watcher",))
    runs, run_id = await parked(tmp_path, runtime, metrics())
    assert runs.store.get(run_id).failure_streak == 1
    reads = submit_module._iteration_input

    async def broken(graph: Any, config: Any) -> dict[str, Any]:
        monkeypatch.setattr(submit_module, "_iteration_input", reads)
        raise AaestroError(
            category=ErrorCategory.STORAGE, code=ErrorCode.STOR_002, message="checkpoint gone"
        )

    monkeypatch.setattr(submit_module, "_iteration_input", broken)
    with pytest.raises(AaestroError):
        await runs.decide(run_id, runs.store.get(run_id).gate.gate_id, "approve", by="alice")

    await runs.resume(run_id)
    await settle(runs)

    record = runs.store.get(run_id)
    # 회차 0 의 실패가 남아 있다 — 멈춘 회차를 잇는 재개가 실패 연속을 0 으로 돌리지 않는다
    assert record.status == WAITING_HUMAN and record.iteration == 1
    assert record.failure_streak == 1
    assert runs.submitter.manager.get(run_id).failure_streak == 1


def store_outage() -> AaestroError:
    return AaestroError(
        category=ErrorCategory.STORAGE, code=ErrorCode.STOR_003, message="store unavailable"
    )


def fails_once(target: Any, name: str, monkeypatch: Any) -> None:
    """``target.name`` 의 첫 호출만 저장소 장애로 던진다."""
    original = getattr(target, name)

    def broken(*args: Any, **kwargs: Any) -> Any:
        monkeypatch.setattr(target, name, original)
        raise store_outage()

    monkeypatch.setattr(target, name, broken)


async def resumed_at_the_same_gate(runs: RunService, runtime: FeedRuntime, run_id: str) -> None:
    record = runs.store.get(run_id)
    # failed 가 아니다 — running 인 채 임대를 놓아 재개가 곧바로 가져간다
    assert record.status == "running" and record.gate is None

    await runs.resume(run_id)
    await settle(runs)

    record = runs.store.get(run_id)
    assert record.status == WAITING_HUMAN and record.iteration == 0
    assert record.gate is not None and record.gate.node_id == "notifier"
    assert runtime.calls == ["watcher"]

    await approve(runs, run_id)

    # 승인으로 회차 0 이 끝나고 회차 1 이 다시 멈춘다
    assert runtime.calls == ["watcher", "notifier", "watcher"]
    record = runs.store.get(run_id)
    assert record.status == WAITING_HUMAN and record.iteration == 1


async def test_a_park_that_hits_a_store_outage_leaves_the_run_resumable(tmp_path, monkeypatch):
    registry = metrics()
    runtime = FeedRuntime()
    runs = process(str(tmp_path / "runs.db"), runtime, registry)
    fails_once(runs.submitter.manager.store, "park", monkeypatch)

    handle = await runs.submitter.start_service(gated_service(), {"feeds": ["f"]}, run_id="svc-1")
    await settle(runs)

    assert sample(registry, "aaestro_runs_active", graph=GRAPH, mode="service") == 0.0
    await resumed_at_the_same_gate(runs, runtime, handle.run_id)


async def test_a_drain_record_that_hits_a_store_outage_leaves_the_run_resumable(
    tmp_path, monkeypatch
):
    runtime = FeedRuntime()
    runs = process(str(tmp_path / "runs.db"), runtime, metrics())
    fails_once(runs.submitter.manager.store, "request_drain", monkeypatch)
    invoke = runtime.invoke

    async def drained_locally(node: Any, task: Any) -> TaskResult:
        if not runtime.calls:
            # 이 프로세스에서만 든 drain — park 전에 기록에 올리다 저장소 장애를 만난다
            runs.submitter.manager.get("svc-1").request_drain()
        return await invoke(node, task)

    runtime.invoke = drained_locally  # type: ignore[method-assign]
    handle = await runs.submitter.start_service(gated_service(), {"feeds": ["f"]}, run_id="svc-1")
    await settle(runs)
    runtime.invoke = invoke  # type: ignore[method-assign]

    await resumed_at_the_same_gate(runs, runtime, handle.run_id)


async def test_a_continuation_that_cannot_read_the_record_lets_go_of_the_lease(
    tmp_path, monkeypatch
):
    runtime = FeedRuntime()
    runs, run_id = await parked(tmp_path, runtime, metrics())
    fails_once(runs.submitter.manager, "recorded", monkeypatch)

    with pytest.raises(AaestroError):
        await runs.decide(run_id, runs.store.get(run_id).gate.gate_id, "approve", by="alice")

    # decide 가 넘긴 임대가 놓였다 — 곧바로 재개가 가져가 같은 게이트를 다시 묻는다
    await runs.resume(run_id)
    await settle(runs)
    record = runs.store.get(run_id)
    assert record.status == WAITING_HUMAN and record.iteration == 0
    assert record.gate is not None and record.gate.node_id == "notifier"


# --- park 와 drain 이 겹친 경우 ------------------------------------------------------------


async def test_a_drain_recorded_just_before_the_park_closes_the_gate(tmp_path, monkeypatch):
    registry = metrics()
    runtime = FeedRuntime()
    runs = process(str(tmp_path / "runs.db"), runtime, registry)
    store = runs.submitter.manager.store
    park = store.park

    def drained_first(run_id: str, owner: str, gate: Any) -> str | None:
        # 게이트에 닿은 뒤 park 직전에 다른 control plane 이 drain 을 요청했다
        store.request_drain(run_id)
        return park(run_id, owner, gate)

    monkeypatch.setattr(store, "park", drained_first)
    handle = await runs.submitter.start_service(gated_service(), {"feeds": ["f"]}, run_id="svc-1")
    await settle(runs)

    record = runs.store.get(handle.run_id)
    assert record.status == "stopped" and record.gate is None
    assert [e.decision.verdict for e in runs.store.decisions(handle.run_id)] == ["drained"]
    assert runtime.calls == ["watcher"]
    assert sample(registry, "aaestro_runs_active", graph=GRAPH, mode="service") == 0.0
    assert sample(registry, "aaestro_runs_total", graph=GRAPH, mode="service", status="stopped")
    assert sample(registry, "aaestro_approval_decisions_total", graph=GRAPH, verdict="drained")


async def test_a_drain_that_loses_to_a_decision_still_closes_the_next_gate(tmp_path, monkeypatch):
    runtime = FeedRuntime()
    runs, run_id = await parked(tmp_path, runtime, metrics())
    old = runs.store.get(run_id).gate
    owner = runs.submitter.manager.lease.owner
    decide = runs.store.decide
    raced = []

    def another_control_plane_first(*args: Any, **kwargs: Any) -> bool:
        if not raced:
            raced.append(True)
            # drain 이 읽은 뒤 · 닫기 전에 다른 control plane 이 옛 게이트를 승인하고, 이어간
            # 구동이 다음 게이트에서 다시 멈춘다
            approved = GateDecision(verdict="approve", decided_by="bob", decided_at=time.time())
            assert decide(run_id, old.gate_id, approved, owner=owner, lease_until=time.time() + 60)
            nxt = dataclasses.replace(old, gate_id="next-gate", iteration=old.iteration + 1)
            runs.store.park(run_id, owner, nxt)
        return decide(*args, **kwargs)

    monkeypatch.setattr(runs.store, "decide", another_control_plane_first)
    record = await runs.drain(run_id)

    # 대기로 남지 않는다 — 다음 게이트도 drained 로 닫혀 run 이 끝났다
    assert record.status == "stopped" and record.gate is None
    verdicts = [e.decision.verdict for e in runs.store.decisions(run_id)]
    assert verdicts == ["approve", "drained"]


def drain_before_the_continuation(runs: RunService, run_id: str, monkeypatch: Any) -> None:
    """결정이 기록된 뒤 · 이어가기가 시작하기 전에 drain 요청이 들어오게 한다."""
    proceed = runs.submitter.continue_service

    async def drained_first(*args: Any, **kwargs: Any) -> RunHandle:
        assert runs.store.request_drain(run_id)
        return await proceed(*args, **kwargs)

    monkeypatch.setattr(runs.submitter, "continue_service", drained_first)


async def test_a_drain_after_the_decision_still_finishes_the_approved_iteration(
    tmp_path, monkeypatch
):
    registry = metrics()
    runtime = FeedRuntime()
    runs, run_id = await parked(tmp_path, runtime, registry)
    drain_before_the_continuation(runs, run_id, monkeypatch)

    await approve(runs, run_id)

    # 승인된 회차 0 의 notifier 는 돌고, drain 이 다음 경계에서 멈춰 회차 1 은 시작하지 않는다
    assert runtime.calls == ["watcher", "notifier"]
    record = runs.store.get(run_id)
    assert record.status == "stopped" and record.gate is None
    iterations = "aaestro_service_iterations_total"
    assert sample(registry, iterations, graph=GRAPH, status="completed") == 1.0


async def test_a_drain_after_an_after_decision_still_merges_the_held_output(tmp_path, monkeypatch):
    runtime = FeedRuntime()
    runs, run_id = await parked(tmp_path, runtime, metrics(), topology=gated_service("after"))
    drain_before_the_continuation(runs, run_id, monkeypatch)

    await approve(runs, run_id)

    assert runtime.calls == ["watcher", "notifier"]
    assert runs.store.get(run_id).status == "stopped"
    # 보류됐던 notifier 출력이 결정대로 state 에 병합됐다
    assert runs.submitter.manager.runs[run_id].state["notified"] == 1


# --- 배선 ---------------------------------------------------------------------------


async def test_an_after_gate_holds_the_iteration_and_approve_moves_on(tmp_path):
    registry = metrics()
    runtime = FeedRuntime()
    runs, run_id = await parked(tmp_path, runtime, registry, topology=gated_service("after"))
    record = runs.store.get(run_id)
    assert record.status == WAITING_HUMAN and record.gate.kind == "after"
    assert runtime.calls == ["watcher", "notifier"]

    await approve(runs, run_id)

    # notifier 를 다시 부르지 않고 회차 0 을 마친 뒤 회차 1 이 다시 after 게이트에서 멈춘다
    assert runtime.calls == ["watcher", "notifier", "watcher", "notifier"]
    record = runs.store.get(run_id)
    assert record.status == WAITING_HUMAN and record.iteration == 1
    iterations = "aaestro_service_iterations_total"
    assert sample(registry, iterations, graph=GRAPH, status="completed") == 1.0


async def test_two_gates_in_one_iteration_count_it_once(tmp_path):
    registry = metrics()
    runtime = FeedRuntime()
    topology = gated_service(watcher_gate="before")
    runs, run_id = await parked(tmp_path, runtime, registry, topology=topology)
    assert runs.store.get(run_id).gate.node_id == "watcher" and runtime.calls == []

    await approve(runs, run_id)
    record = runs.store.get(run_id)
    assert record.gate.node_id == "notifier" and record.iteration == 0
    iterations = "aaestro_service_iterations_total"
    assert not sample(registry, iterations, graph=GRAPH, status="completed")

    await approve(runs, run_id)
    record = runs.store.get(run_id)
    assert record.gate.node_id == "watcher" and record.iteration == 1
    assert runtime.calls == ["watcher", "notifier"]
    assert sample(registry, iterations, graph=GRAPH, status="completed") == 1.0


async def test_an_edit_patch_reaches_the_gated_node(tmp_path):
    runtime = FeedRuntime()
    runs, run_id = await parked(tmp_path, runtime, metrics())

    await runs.decide(
        run_id,
        runs.store.get(run_id).gate.gate_id,
        "edit",
        by="alice",
        state_patch={"seen_ids": ["x"]},
    )
    await settle(runs)

    assert runtime.calls[1] == "notifier"
    assert runtime.inputs[1] == {"seen_ids": ["x"]}


async def test_a_restarted_control_plane_decides_the_same_iteration(tmp_path):
    saver = durable_saver()
    runtime = FeedRuntime()
    _, run_id = await parked(tmp_path, runtime, metrics(), saver=saver)

    restarted_runtime = FeedRuntime()
    restarted = process(str(tmp_path / "runs.db"), restarted_runtime, metrics(), saver=saver)
    await approve(restarted, run_id)

    # 재시작한 쪽이 회차 0 의 notifier 를 돌리고 회차 1 의 게이트에서 멈춘다
    assert restarted_runtime.calls == ["notifier", "watcher"]
    record = restarted.store.get(run_id)
    assert record.status == WAITING_HUMAN and record.iteration == 1


async def test_a_local_drain_before_the_gate_also_closes_it(tmp_path):
    # 종료 (`stop_services`) 의 drain 은 이 프로세스의 핸들에만 든다 — park 가 그것도 봐야 한다
    runtime = FeedRuntime()
    runs = process(str(tmp_path / "runs.db"), runtime, metrics())
    invoke = runtime.invoke

    async def draining(node: Any, task: Any) -> TaskResult:
        runs.submitter.manager.get("svc-1").request_drain()
        return await invoke(node, task)

    runtime.invoke = draining  # type: ignore[method-assign]
    await runs.submitter.start_service(gated_service(), {"feeds": ["f"]}, run_id="svc-1")
    await settle(runs)

    record = runs.store.get("svc-1")
    assert record.status == "stopped" and record.gate is None
    assert [e.decision.verdict for e in runs.store.decisions("svc-1")] == ["drained"]
