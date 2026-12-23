"""승인 게이트 만료 — ``approval_timeout_s`` 가 지난 게이트를 sweeper 가 닫는다 (#1004)."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from structlog.testing import capture_logs

from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.core.topology import GraphTopology
from aaestro.observability.metrics import Metrics
from aaestro.orchestrator.run import RunLease
from aaestro.orchestrator.runs import APPROVAL_SWEEP_INTERVAL_S, TIMEOUT_DECIDER, RunService
from aaestro.orchestrator.runstore import WAITING_HUMAN, RunRecord
from tests.fixtures.keys import RESEARCH_PIPELINE
from tests.fixtures.topologies import make_service
from tests.fixtures.waiting import until
from tests.unit.orchestrator import test_approval_gate as mission
from tests.unit.orchestrator import test_service_approval as service

TIMEOUT_S = 60.0


class Clock:
    """주입하는 시계 — 테스트가 시각을 정한다."""

    def __init__(self, now: float = 0.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def use_clock(runs: RunService, clock: Clock, sleep: Any = None) -> None:
    """구동이 멈춘 뒤 (대기 중) 의 control plane 시계를 바꾼다 — 소유자 id 는 그대로 둔다."""
    lease = runs.submitter.manager.lease
    runs.submitter.manager.lease = RunLease(
        owner=lease.owner,
        duration_s=lease.duration_s,
        clock=clock,
        sleep=sleep or lease.sleep,
    )


async def parked_mission(tmp_path, registry: Metrics, **approval: Any) -> tuple[RunService, str]:
    runs = mission.process(
        str(tmp_path / "runs.db"),
        mission.durable_saver(),
        mission.gated_mission(**approval),
        metrics=registry,
    )
    record = await runs.submit("dep-1", {"query": "q"})
    await mission.settle(runs)
    return runs, record.run_id


def timed_service() -> GraphTopology:
    return make_service(
        nodes=[
            {
                "id": "watcher",
                "agent": "agents/feed-watcher@0.1.0",
                "output_map": {"new_items": "output.new_items"},
            },
            {
                "id": "notifier",
                "agent": "agents/notifier@0.1.0",
                "input_map": {"seen_ids": "state.seen_ids"},
                "output_map": {"notified": "output.notified"},
                "approval": "before",
                "approval_timeout_s": TIMEOUT_S,
            },
        ]
    )


def deadline_of(runs: RunService, run_id: str) -> float:
    gate = runs.store.get(run_id).gate
    assert gate is not None and gate.deadline is not None
    return gate.deadline


def verdicts(runs: RunService, run_id: str) -> list[tuple[str, str]]:
    return [(e.decision.verdict, e.decision.decided_by) for e in runs.store.decisions(run_id)]


def timeouts(registry: Metrics, graph: str) -> float | None:
    return registry.registry.get_sample_value(
        "aaestro_approval_decisions_total", {"graph": graph, "verdict": "timeout"}
    )


# --- 만료 --------------------------------------------------------------------------


async def test_an_expired_mission_gate_closes_with_timeout_and_stops_the_run(tmp_path):
    registry = mission.metrics()
    runs, run_id = await parked_mission(tmp_path, registry, approval_timeout_s=TIMEOUT_S)
    clock = Clock(deadline_of(runs, run_id) - 1)
    use_clock(runs, clock)

    assert await runs.expire_gates() == 0
    assert runs.store.get(run_id).status == WAITING_HUMAN

    clock.now += 1
    assert await runs.expire_gates() == 1

    record = runs.store.get(run_id)
    assert record.status == "stopped" and record.gate is None
    assert verdicts(runs, run_id) == [("timeout", TIMEOUT_DECIDER)]
    assert runs.store.decisions(run_id)[0].decision.decided_at == clock.now
    graph = RESEARCH_PIPELINE
    assert timeouts(registry, graph) == 1.0
    sample = registry.registry.get_sample_value
    labels = {"graph": graph, "mode": "mission"}
    assert sample("aaestro_runs_total", {**labels, "status": "stopped"}) == 1.0


async def test_an_expired_service_gate_closes_with_timeout_and_stops_the_run(tmp_path):
    registry = mission.metrics()
    runtime = service.FeedRuntime()
    runs, run_id = await service.parked(tmp_path, runtime, registry, topology=timed_service())
    clock = Clock(deadline_of(runs, run_id) - 1)
    use_clock(runs, clock)

    assert await runs.expire_gates() == 0
    clock.now += 1
    assert await runs.expire_gates() == 1

    record = runs.store.get(run_id)
    assert record.status == "stopped" and record.gate is None
    assert verdicts(runs, run_id) == [("timeout", TIMEOUT_DECIDER)]
    assert runtime.calls == ["watcher"]
    assert timeouts(registry, service.GRAPH) == 1.0
    sample = registry.registry.get_sample_value
    labels = {"graph": service.GRAPH, "mode": "service", "status": "stopped"}
    assert sample("aaestro_runs_total", labels) == 1.0


async def test_a_gate_without_a_timeout_never_expires(tmp_path):
    runs, run_id = await parked_mission(tmp_path, mission.metrics())
    assert runs.store.get(run_id).gate.deadline is None
    use_clock(runs, Clock(1e18))

    assert await runs.expire_gates() == 0
    assert runs.store.get(run_id).status == WAITING_HUMAN
    assert verdicts(runs, run_id) == []


# --- 사람의 결정과 겹칠 때 -------------------------------------------------------------


async def test_a_human_decision_first_leaves_the_sweeper_nothing_to_close(tmp_path):
    registry = mission.metrics()
    runs, run_id = await parked_mission(tmp_path, registry, approval_timeout_s=TIMEOUT_S)
    use_clock(runs, Clock(deadline_of(runs, run_id)))

    await runs.decide(run_id, runs.store.get(run_id).gate.gate_id, "reject", by="alice")

    assert await runs.expire_gates() == 0
    assert verdicts(runs, run_id) == [("reject", "alice")]
    assert not timeouts(registry, RESEARCH_PIPELINE)


async def test_the_sweeper_first_turns_the_human_decision_into_graph_006(tmp_path):
    runs, run_id = await parked_mission(tmp_path, mission.metrics(), approval_timeout_s=TIMEOUT_S)
    gate_id = runs.store.get(run_id).gate.gate_id
    use_clock(runs, Clock(deadline_of(runs, run_id)))

    assert await runs.expire_gates() == 1
    with pytest.raises(AaestroError) as caught:
        await runs.decide(run_id, gate_id, "approve", by="alice")

    assert caught.value.code == ErrorCode.GRAPH_006
    assert verdicts(runs, run_id) == [("timeout", TIMEOUT_DECIDER)]


async def test_a_human_decision_between_the_sweep_read_and_write_wins(tmp_path, monkeypatch):
    # sweeper 가 열린 게이트를 읽은 뒤, 닫기 전에 사람이 결정했다
    registry = mission.metrics()
    runs, run_id = await parked_mission(tmp_path, registry, approval_timeout_s=TIMEOUT_S)
    use_clock(runs, Clock(deadline_of(runs, run_id)))
    stale = list(runs.store.waiting())
    await runs.decide(run_id, runs.store.get(run_id).gate.gate_id, "reject", by="alice")
    monkeypatch.setattr(runs.store, "waiting", lambda: stale)

    with capture_logs() as logs:
        assert await runs.expire_gates() == 0

    assert verdicts(runs, run_id) == [("reject", "alice")]
    assert not timeouts(registry, RESEARCH_PIPELINE)
    assert not [e for e in logs if e.get("verdict") == "timeout"]


async def test_two_sweepers_sharing_a_store_close_a_gate_once(tmp_path, monkeypatch):
    registry = mission.metrics()
    runs, run_id = await parked_mission(tmp_path, registry, approval_timeout_s=TIMEOUT_S)
    other_registry = mission.metrics()
    other = mission.process(
        str(tmp_path / "runs.db"),
        mission.durable_saver(),
        mission.gated_mission(approval_timeout_s=TIMEOUT_S),
        metrics=other_registry,
    )
    deadline = deadline_of(runs, run_id)
    use_clock(runs, Clock(deadline))
    use_clock(other, Clock(deadline))
    # 둘 다 열린 게이트를 읽고, 하나가 먼저 닫는다
    stale = list(other.store.waiting())
    monkeypatch.setattr(other.store, "waiting", lambda: stale)

    assert await runs.expire_gates() == 1
    assert await other.expire_gates() == 0

    assert verdicts(runs, run_id) == [("timeout", TIMEOUT_DECIDER)]
    assert timeouts(registry, RESEARCH_PIPELINE) == 1.0
    assert not timeouts(other_registry, RESEARCH_PIPELINE)


# --- 실패 · 배선 ---------------------------------------------------------------------


async def test_a_failed_close_of_one_run_still_closes_the_others(tmp_path, monkeypatch):
    registry = mission.metrics()
    runs, first = await parked_mission(tmp_path, registry, approval_timeout_s=TIMEOUT_S)
    second = (await runs.submit("dep-1", {"query": "q2"})).run_id
    await mission.settle(runs)
    use_clock(runs, Clock(max(deadline_of(runs, first), deadline_of(runs, second))))
    decide = runs.store.decide

    def broken_first(run_id: str, *args: Any, **kwargs: Any) -> bool:
        if run_id == first:
            raise AaestroError(
                category=ErrorCategory.STORAGE, code=ErrorCode.STOR_003, message="locked"
            )
        return decide(run_id, *args, **kwargs)

    monkeypatch.setattr(runs.store, "decide", broken_first)
    with capture_logs() as logs:
        assert await runs.expire_gates() == 1

    assert runs.store.get(first).status == WAITING_HUMAN
    assert runs.store.get(second).status == "stopped"
    warned = [e for e in logs if e["event"] == "approval gate expiry not recorded"]
    assert [(e["run_id"], e["error_code"], e["log_level"]) for e in warned] == [
        (first, ErrorCode.STOR_003, "warning")
    ]


async def test_the_sweep_reads_only_waiting_runs_not_the_whole_store(tmp_path, monkeypatch):
    # 끝난 run 이 쌓여도 15초마다 전체 기록을 읽지 않는다 — 대기 중인 기록만 묻는다
    runs, run_id = await parked_mission(tmp_path, mission.metrics(), approval_timeout_s=TIMEOUT_S)
    for n in range(20):
        runs.store.upsert(
            RunRecord(
                run_id=f"done-{n}", graph=RESEARCH_PIPELINE, mode="mission", status="completed"
            )
        )
    use_clock(runs, Clock(deadline_of(runs, run_id)))
    listed: list[int] = []
    listing = runs.store.list

    def counted(**kwargs: Any) -> Any:
        listed.append(1)
        return listing(**kwargs)

    monkeypatch.setattr(runs.store, "list", counted)

    assert await runs.expire_gates() == 1
    assert listed == []


async def test_opening_twice_leaves_no_sweeper_behind_after_close(tmp_path):
    runs, run_id = await parked_mission(tmp_path, mission.metrics(), approval_timeout_s=TIMEOUT_S)
    parked = asyncio.Event()

    async def sleep(delay: float) -> None:  # noqa: ARG001
        await parked.wait()

    use_clock(runs, Clock(deadline_of(runs, run_id) - 1), sleep)
    runs.checkpointer = None
    before = {t for t in asyncio.all_tasks() if t.get_name() == "approval-timeout-sweeper"}

    await runs.open()
    first = runs._sweeper
    await runs.open()
    assert runs._sweeper is first
    await runs.close()

    left = {
        t
        for t in asyncio.all_tasks()
        if t.get_name() == "approval-timeout-sweeper" and not t.done()
    } - before
    assert left == set()


async def test_open_starts_the_sweeper_and_close_stops_it(tmp_path):
    runs, run_id = await parked_mission(tmp_path, mission.metrics(), approval_timeout_s=TIMEOUT_S)
    slept: list[float] = []
    parked = asyncio.Event()

    async def sleep(delay: float) -> None:
        slept.append(delay)
        await parked.wait()  # 두 번째 훑기는 없다 — close 가 끊을 때까지 기다린다

    use_clock(runs, Clock(deadline_of(runs, run_id)), sleep)
    runs.checkpointer = None  # 테스트의 saver 는 이미 붙어 있다

    await runs.open()
    try:
        await until(lambda: slept)  # 첫 훑기 뒤에 잔다 — 훑기의 저장소 호출은 루프 밖이다
        assert runs.store.get(run_id).status == "stopped"
        assert slept == [APPROVAL_SWEEP_INTERVAL_S]
        sweeper = runs._sweeper
        assert sweeper is not None
    finally:
        await runs.close()

    assert sweeper.cancelled()
    assert runs._sweeper is None


async def test_a_failed_sweep_is_retried_on_the_next_period(tmp_path, monkeypatch):
    runs, run_id = await parked_mission(tmp_path, mission.metrics(), approval_timeout_s=TIMEOUT_S)
    slept: list[float] = []
    parked = asyncio.Event()

    async def sleep(delay: float) -> None:
        slept.append(delay)
        if len(slept) > 1:
            await parked.wait()

    use_clock(runs, Clock(deadline_of(runs, run_id)), sleep)
    runs.checkpointer = None
    waiting = runs.store.waiting
    calls: list[int] = []

    def flaky() -> list[RunRecord]:
        calls.append(1)
        if len(calls) == 1:
            raise AaestroError(
                category=ErrorCategory.STORAGE, code=ErrorCode.STOR_003, message="locked"
            )
        return list(waiting())

    monkeypatch.setattr(runs.store, "waiting", flaky)
    with capture_logs() as logs:
        await runs.open()
        try:
            await until(lambda: len(slept) > 1)  # 실패한 훑기와 다시 한 훑기 뒤
        finally:
            await runs.close()

    assert len(calls) == 2
    assert runs.store.get(run_id).status == "stopped"
    assert slept == [APPROVAL_SWEEP_INTERVAL_S, APPROVAL_SWEEP_INTERVAL_S]
    failed = [e for e in logs if e["event"] == "approval gate sweep failed"]
    assert [(e["error_code"], e["log_level"]) for e in failed] == [(ErrorCode.STOR_003, "warning")]


async def test_a_close_canceled_while_stopping_the_sweeper_still_cancels_the_drivers(tmp_path):
    runs, run_id = await parked_mission(tmp_path, mission.metrics(), approval_timeout_s=TIMEOUT_S)
    parked = asyncio.Event()

    async def sleep(delay: float) -> None:  # noqa: ARG001
        await parked.wait()

    use_clock(runs, Clock(deadline_of(runs, run_id) - 1), sleep)
    runs.checkpointer = None
    await runs.open()
    driver = asyncio.create_task(asyncio.Event().wait(), name="driver-left-behind")
    runs.drivers["driver-left-behind"] = driver
    await asyncio.sleep(0)

    closing = asyncio.create_task(runs.close())
    await asyncio.sleep(0)  # close 가 첫 기다림에 들어간 직후 종료 timeout 이 닿는다
    closing.cancel()
    with pytest.raises(asyncio.CancelledError):
        await closing

    assert driver.cancelled()
