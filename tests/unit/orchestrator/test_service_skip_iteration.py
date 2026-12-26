"""승인 게이트의 반려 · 만료가 service 회차만 건너뛴다 — ``on_reject: skip_iteration`` (#998)."""

from __future__ import annotations

import time
from typing import Any

import pytest
from structlog.testing import capture_logs

from aaestro.core.agent import TaskResult
from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.core.topology import GraphTopology
from aaestro.observability.metrics import Metrics
from aaestro.orchestrator import run as run_module
from aaestro.orchestrator import submit as submit_module
from aaestro.orchestrator.builder import build_graph
from aaestro.orchestrator.run import RunLease, iteration_thread
from aaestro.orchestrator.runs import TIMEOUT_DECIDER, RunService
from aaestro.orchestrator.runstore import WAITING_HUMAN
from tests.fixtures.topologies import make_service
from tests.unit.orchestrator.test_approval_gate import metrics
from tests.unit.orchestrator.test_approval_timeout import Clock, use_clock
from tests.unit.orchestrator.test_service_approval import (
    GRAPH,
    FeedRuntime,
    drain_before_the_continuation,
    parked,
    process,
    sample,
    settle,
)

TIMEOUT_S = 60.0
MIN_DELAY_S = 30.0  # make_service 의 idle.min_delay_s — backoff 첫 단계
ITERATIONS = "aaestro_service_iterations_total"


@pytest.fixture(autouse=True)
def slept(monkeypatch) -> list[float]:
    """결정이 이어 가는 구동은 sleep 을 주입받지 않는다 — 기본 sleep 을 기록으로 바꾼다."""
    delays: list[float] = []

    async def record(delay: float) -> None:
        delays.append(delay)

    monkeypatch.setattr(run_module, "_no_sleep", record)
    return delays


def skipping_service(
    kind: str = "before",
    *,
    on_reject: str | None = "skip_iteration",
    timeout_s: float | None = None,
) -> GraphTopology:
    """notifier 의 게이트가 반려 · 만료되면 (선언에 따라) 그 회차를 건너뛰는 service."""
    notifier: dict[str, Any] = {
        "id": "notifier",
        "agent": "agents/notifier@0.1.0",
        "input_map": {"seen_ids": "state.seen_ids"},
        "output_map": {"notified": "output.notified"},
        "approval": kind,
    }
    if on_reject is not None:
        notifier["on_reject"] = on_reject
    if timeout_s is not None:
        notifier["approval_timeout_s"] = timeout_s
    return make_service(
        nodes=[
            {
                "id": "watcher",
                "agent": "agents/feed-watcher@0.1.0",
                "output_map": {"new_items": "output.new_items"},
            },
            notifier,
        ]
    )


class TaskIdRuntime(FeedRuntime):
    """노드별 task_id 를 남긴다 — 완료 캐시 합류는 같은 task_id 로 일어난다 (#743)."""

    def __init__(self, failing: tuple[str, ...] = ()) -> None:
        super().__init__(failing)
        self.task_ids: list[tuple[str, str]] = []

    async def invoke(self, node: Any, task: Any) -> TaskResult:
        self.task_ids.append((node.id, task.task_id))
        return await super().invoke(node, task)


async def reject(runs: RunService, run_id: str) -> None:
    await runs.decide(run_id, runs.store.get(run_id).gate.gate_id, "reject", by="alice")
    await settle(runs)


async def start_of(runs: RunService, topology: GraphTopology, run_id: str, n: int) -> dict:
    """회차 n 의 시작 입력 — step 0 checkpoint."""
    graph = build_graph(topology, runs.submitter.runtime, checkpointer=runs.submitter.checkpointer)
    config = {"configurable": {"thread_id": iteration_thread(run_id, n)}}
    return await submit_module._iteration_input(graph, config)  # noqa: SLF001


# --- 반려 -------------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["before", "after"])
async def test_a_skipping_reject_moves_on_to_the_next_iteration(tmp_path, slept, kind):
    registry = metrics()
    runtime = TaskIdRuntime()
    topology = skipping_service(kind)
    runs, run_id = await parked(tmp_path, runtime, registry, topology=topology)
    gated = ["watcher"] if kind == "before" else ["watcher", "notifier"]
    assert runtime.calls == gated

    await reject(runs, run_id)

    record = runs.store.get(run_id)
    # run 은 멈추지 않았다 — 회차 1 이 같은 게이트에서 다시 기다린다
    assert record.status == WAITING_HUMAN and record.iteration == 1
    assert runtime.calls == gated + gated
    # 회차 1 은 회차 0 의 시작 입력에서 시작했다 — 건너뛴 회차의 노드 출력 · 보류 출력이 없다
    assert await start_of(runs, topology, run_id, 1) == await start_of(runs, topology, run_id, 0)
    # 시도가 올라 건너뛴 회차의 task_id 와 겹치지 않는다 — 완료 캐시에 합류하지 않는다
    watchers = [task_id for node, task_id in runtime.task_ids if node == "watcher"]
    assert len(watchers) == 2 and watchers[0] != watchers[1]
    assert (record.origin_iteration, record.origin_attempt) == (-1, 1)
    # 다음 회차 전에 backoff 를 한 단계 올렸다
    delay = sample(registry, "aaestro_service_idle_delay_seconds", graph=GRAPH)
    assert delay == MIN_DELAY_S and slept == [MIN_DELAY_S]
    # 기록: 건너뛴 회차 한 번 · 결정은 reject · run 은 끝나지 않았다
    assert sample(registry, ITERATIONS, graph=GRAPH, status="skipped") == 1.0
    assert not sample(registry, ITERATIONS, graph=GRAPH, status="completed")
    verdict = "aaestro_approval_decisions_total"
    assert sample(registry, verdict, graph=GRAPH, verdict="reject") == 1.0
    assert not sample(registry, "aaestro_runs_total", graph=GRAPH, mode="service", status="stopped")
    [entry] = runs.store.decisions(run_id)
    assert entry.decision.verdict == "reject" and entry.decision.skipped


@pytest.mark.parametrize("on_reject", ["stop", None])
async def test_a_stop_reject_still_stops_the_service_run(tmp_path, on_reject):
    registry = metrics()
    runtime = FeedRuntime()
    runs, run_id = await parked(
        tmp_path, runtime, registry, topology=skipping_service(on_reject=on_reject)
    )

    await reject(runs, run_id)

    record = runs.store.get(run_id)
    assert record.status == "stopped" and record.iteration == 0
    assert runtime.calls == ["watcher"]
    assert not sample(registry, ITERATIONS, graph=GRAPH, status="skipped")
    assert sample(registry, "aaestro_runs_total", graph=GRAPH, mode="service", status="stopped")
    assert not runs.store.decisions(run_id)[0].decision.skipped


async def test_the_failure_streak_carries_over_a_skip(tmp_path):
    runtime = FeedRuntime(failing=("watcher",))
    runs, run_id = await parked(tmp_path, runtime, metrics(), topology=skipping_service())
    assert runs.store.get(run_id).failure_streak == 1
    runtime.failing.append("watcher")

    await reject(runs, run_id)

    record = runs.store.get(run_id)
    # 건너뛰기는 실패 연속을 올리지도 0 으로 돌리지도 않는다 — 다음 실패가 2 로 센다
    assert record.failure_streak == 2
    assert record.status == WAITING_HUMAN and record.iteration == 3


async def test_a_reject_without_a_slot_records_nothing(tmp_path, monkeypatch):
    runs, run_id = await parked(tmp_path, FeedRuntime(), metrics(), topology=skipping_service())
    gate_id = runs.store.get(run_id).gate.gate_id

    def full(_topology: Any) -> Any:
        raise AaestroError(
            category=ErrorCategory.GRAPH, code=ErrorCode.GRAPH_001, message="no run slot"
        )

    monkeypatch.setattr(runs.submitter.manager, "reserve", full)
    with pytest.raises(AaestroError) as caught:
        await runs.decide(run_id, gate_id, "reject", by="alice")

    assert caught.value.code == ErrorCode.GRAPH_001
    assert runs.store.get(run_id).status == WAITING_HUMAN
    assert runs.store.decisions(run_id) == ()


# --- backoff ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("idle", "expected"), [([False, True], [30.0, 30.0]), ([True, True], [30.0, 60.0, 120.0])]
)
async def test_a_skip_raises_the_backoff_one_step_and_found_work_resets_it(
    tmp_path, idle, expected
):
    """건너뛴 뒤 첫 회차 전에 한 단계 쉬고, 그 회차가 작업을 찾으면 처음 단계로 돌아간다."""
    runs = process(str(tmp_path / "runs.db"), FeedRuntime(), metrics(), topology=make_service())
    delays: list[float] = []
    answers = iter(idle)

    async def sleep(delay: float) -> None:
        delays.append(delay)

    await runs.submitter.start_service(
        make_service(),
        {"feeds": ["f"]},
        run_id="svc-1",
        max_iterations=2,
        is_idle=lambda _: next(answers),
        sleep=sleep,
        skipped=True,
    )
    await settle(runs)

    assert delays == expected


async def rejects(runs: RunService, run_id: str, times: int) -> None:
    for _ in range(times):
        await reject(runs, run_id)


async def test_each_skip_in_a_row_waits_one_step_longer(tmp_path, slept):
    runs, run_id = await parked(tmp_path, FeedRuntime(), metrics(), topology=skipping_service())

    await rejects(runs, run_id, 3)

    assert slept == [MIN_DELAY_S, 2 * MIN_DELAY_S, 4 * MIN_DELAY_S]
    record = runs.store.get(run_id)
    assert record.status == WAITING_HUMAN and record.skip_streak == 3


async def test_the_skip_wait_stops_at_the_idle_ceiling(tmp_path, slept):
    runs, run_id = await parked(tmp_path, FeedRuntime(), metrics(), topology=skipping_service())

    await rejects(runs, run_id, 7)

    # make_service 의 idle: min 30 · max 600 — 30 · 60 · 120 · 240 · 480 다음은 600 에 머문다
    assert slept == [30.0, 60.0, 120.0, 240.0, 480.0, 600.0, 600.0]


async def test_a_finished_iteration_resets_the_skip_step(tmp_path, slept):
    runtime = FeedRuntime()
    runs, run_id = await parked(tmp_path, runtime, metrics(), topology=skipping_service())
    await rejects(runs, run_id, 2)

    await runs.decide(run_id, runs.store.get(run_id).gate.gate_id, "approve", by="alice")
    await settle(runs)
    assert runs.store.get(run_id).skip_streak == 0
    await reject(runs, run_id)

    assert "notifier" in runtime.calls
    assert slept == [MIN_DELAY_S, 2 * MIN_DELAY_S, MIN_DELAY_S]


async def test_a_failed_iteration_keeps_the_skip_step(tmp_path, slept):
    runtime = FeedRuntime()
    runs, run_id = await parked(tmp_path, runtime, metrics(), topology=skipping_service())
    await reject(runs, run_id)
    runtime.failing.append("watcher")

    await reject(runs, run_id)  # 다음 회차가 한 번 실패한 뒤 다시 게이트에서 멈춘다
    record = runs.store.get(run_id)
    assert record.failure_streak == 1 and record.skip_streak == 2
    await reject(runs, run_id)

    assert slept == [MIN_DELAY_S, 2 * MIN_DELAY_S, 4 * MIN_DELAY_S]


# --- 만료 -------------------------------------------------------------------------


async def expired(tmp_path, runtime: FeedRuntime, registry: Metrics) -> tuple[RunService, str]:
    topology = skipping_service(timeout_s=TIMEOUT_S)
    runs, run_id = await parked(tmp_path, runtime, registry, topology=topology)
    use_clock(runs, Clock(runs.store.get(run_id).gate.deadline))
    return runs, run_id


async def test_an_expired_skipping_gate_moves_on_to_the_next_iteration(tmp_path):
    registry = metrics()
    runtime = FeedRuntime()
    runs, run_id = await expired(tmp_path, runtime, registry)

    assert await runs.expire_gates() == 1
    await settle(runs)

    record = runs.store.get(run_id)
    assert record.status == WAITING_HUMAN and record.iteration == 1
    assert runtime.calls == ["watcher", "watcher"]
    [entry] = runs.store.decisions(run_id)
    assert (entry.decision.verdict, entry.decision.decided_by) == ("timeout", TIMEOUT_DECIDER)
    assert entry.decision.skipped
    assert sample(registry, ITERATIONS, graph=GRAPH, status="skipped") == 1.0
    verdict = "aaestro_approval_decisions_total"
    assert sample(registry, verdict, graph=GRAPH, verdict="timeout") == 1.0
    assert not sample(registry, "aaestro_runs_total", graph=GRAPH, mode="service", status="stopped")


async def test_an_expired_skipping_gate_without_a_slot_stays_open(tmp_path, monkeypatch):
    runtime = FeedRuntime()
    runs, run_id = await expired(tmp_path, runtime, metrics())
    reserve = runs.submitter.manager.reserve

    def full(_topology: Any) -> Any:
        raise AaestroError(
            category=ErrorCategory.GRAPH, code=ErrorCode.GRAPH_001, message="no run slot"
        )

    monkeypatch.setattr(runs.submitter.manager, "reserve", full)
    with capture_logs() as logs:
        assert await runs.expire_gates() == 0

    assert runs.store.get(run_id).status == WAITING_HUMAN
    assert runs.store.decisions(run_id) == ()
    warned = [e for e in logs if e["event"] == "approval gate expiry not recorded"]
    assert [(e["error_code"], e["log_level"]) for e in warned] == [(ErrorCode.GRAPH_001, "warning")]

    # 다음 주기에 슬롯이 생기면 닫는다
    monkeypatch.setattr(runs.submitter.manager, "reserve", reserve)
    assert await runs.expire_gates() == 1
    await settle(runs)
    assert runtime.calls == ["watcher", "watcher"]


async def test_two_sweepers_skip_an_expired_gate_once(tmp_path, monkeypatch):
    registry = metrics()
    runtime = FeedRuntime()
    runs, run_id = await expired(tmp_path, runtime, registry)
    other_registry = metrics()
    other_runtime = FeedRuntime()
    other = process(
        str(tmp_path / "runs.db"),
        other_runtime,
        other_registry,
        saver=runs.submitter.checkpointer,
        topology=skipping_service(timeout_s=TIMEOUT_S),
    )
    use_clock(other, Clock(runs.store.get(run_id).gate.deadline))
    # 둘 다 열린 게이트를 읽고, 하나가 먼저 닫는다
    stale = list(other.store.waiting())
    monkeypatch.setattr(other.store, "waiting", lambda: stale)

    assert await runs.expire_gates() == 1
    await settle(runs)
    assert await other.expire_gates() == 0
    await settle(other)

    # 다음 회차는 한 번만 돌았다 — 진 쪽은 구동하지 않고 예약을 놓았다
    assert runtime.calls == ["watcher", "watcher"] and other_runtime.calls == []
    assert len(runs.store.decisions(run_id)) == 1
    assert sample(registry, ITERATIONS, graph=GRAPH, status="skipped") == 1.0
    assert not sample(other_registry, ITERATIONS, graph=GRAPH, status="skipped")
    assert other.submitter.manager.active(skipping_service().spec.mode) == 0
    assert other.submitter.manager._reserved == dict.fromkeys(other.submitter.manager._reserved, 0)  # noqa: SLF001


async def test_a_human_reject_and_an_expiry_skip_the_iteration_once(tmp_path, monkeypatch):
    registry = metrics()
    runtime = FeedRuntime()
    runs, run_id = await expired(tmp_path, runtime, registry)
    # sweeper 가 열린 게이트를 읽은 뒤, 닫기 전에 사람이 반려했다
    stale = list(runs.store.waiting())
    await reject(runs, run_id)
    monkeypatch.setattr(runs.store, "waiting", lambda: stale)

    assert await runs.expire_gates() == 0
    await settle(runs)

    assert runtime.calls == ["watcher", "watcher"]
    assert [e.decision.verdict for e in runs.store.decisions(run_id)] == ["reject"]
    assert sample(registry, ITERATIONS, graph=GRAPH, status="skipped") == 1.0
    assert runs.submitter.manager._reserved == dict.fromkeys(runs.submitter.manager._reserved, 0)  # noqa: SLF001


async def test_an_expiry_first_turns_the_human_reject_into_graph_006(tmp_path):
    runtime = FeedRuntime()
    runs, run_id = await expired(tmp_path, runtime, metrics())
    gate_id = runs.store.get(run_id).gate.gate_id

    assert await runs.expire_gates() == 1
    await settle(runs)
    with pytest.raises(AaestroError) as caught:
        await runs.decide(run_id, gate_id, "reject", by="alice")

    assert caught.value.code == ErrorCode.GRAPH_006
    assert runtime.calls == ["watcher", "watcher"]


async def test_an_expiry_whose_continuation_fails_is_resumed_at_the_next_iteration(
    tmp_path, monkeypatch
):
    registry = metrics()
    runtime = FeedRuntime()
    runs, run_id = await expired(tmp_path, runtime, registry)
    reads = submit_module._iteration_input

    async def broken(graph: Any, config: Any) -> dict[str, Any]:
        monkeypatch.setattr(submit_module, "_iteration_input", reads)
        raise AaestroError(
            category=ErrorCategory.STORAGE, code=ErrorCode.STOR_002, message="checkpoint gone"
        )

    monkeypatch.setattr(submit_module, "_iteration_input", broken)
    with capture_logs() as logs:
        assert await runs.expire_gates() == 1

    record = runs.store.get(run_id)
    # 결정은 남고 기록은 running · 임대는 놓았다 — 구동은 뜨지 않았다
    assert record.status == "running" and record.lease_until == 0.0 and record.iteration == 1
    assert not runs.submitter.services
    # 결정은 기록됐다 — "닫지 못했다" 가 아니라 "다음 회차를 띄우지 못했다" 로 남긴다
    events = [(e["event"], e["error_code"]) for e in logs if e["event"].startswith("approval gate")]
    assert events == [("approval gate expired, next iteration not started", ErrorCode.STOR_002)]
    assert runs.submitter.manager._reserved == dict.fromkeys(runs.submitter.manager._reserved, 0)  # noqa: SLF001

    await runs.resume(run_id)
    await settle(runs)

    record = runs.store.get(run_id)
    # 같은 게이트를 다시 묻지 않고 다음 회차로 갔다 — 건너뛰기는 한 번만 센다
    assert record.status == WAITING_HUMAN and record.iteration == 1
    assert runtime.calls == ["watcher", "watcher"]
    assert sample(registry, ITERATIONS, graph=GRAPH, status="skipped") == 1.0


def unreadable(runs: RunService, monkeypatch) -> None:
    def gone(_name: str) -> GraphTopology:
        raise AaestroError(
            category=ErrorCategory.NOT_FOUND, code=ErrorCode.NF_001, message="graph not found"
        )

    monkeypatch.setattr(runs.catalog, "graph", gone)


async def test_an_expired_stop_gate_closes_without_reading_the_catalog(tmp_path, monkeypatch):
    """#1004 그대로 — 건너뛰지 않는 게이트의 만료는 카탈로그와 무관하게 run 을 멈춘다."""
    runtime = FeedRuntime()
    topology = skipping_service(on_reject=None, timeout_s=TIMEOUT_S)
    runs, run_id = await parked(tmp_path, runtime, metrics(), topology=topology)
    use_clock(runs, Clock(runs.store.get(run_id).gate.deadline))
    unreadable(runs, monkeypatch)

    assert await runs.expire_gates() == 1

    assert runs.store.get(run_id).status == "stopped"
    [entry] = runs.store.decisions(run_id)
    assert entry.decision.verdict == "timeout" and not entry.decision.skipped


async def test_an_expired_skipping_gate_stays_open_when_the_catalog_is_unreadable(
    tmp_path, monkeypatch
):
    runtime = FeedRuntime()
    runs, run_id = await expired(tmp_path, runtime, metrics())
    unreadable(runs, monkeypatch)

    with capture_logs() as logs:
        assert await runs.expire_gates() == 0

    assert runs.store.get(run_id).status == WAITING_HUMAN
    assert runs.store.decisions(run_id) == ()
    warned = [e["error_code"] for e in logs if e["event"] == "approval gate expiry not recorded"]
    assert warned == [ErrorCode.NF_001]


@pytest.mark.parametrize(
    ("parked_as", "now"), [("skip_iteration", "stop"), ("stop", "skip_iteration")]
)
async def test_a_reject_follows_what_the_gate_was_parked_with(tmp_path, parked_as, now):
    """판정은 park 한 구동 (run 의 기록된 버전) 이 게이트에 남긴 값이다 — 지금 카탈로그가 아니다."""
    runtime = FeedRuntime()
    runs, run_id = await parked(
        tmp_path, runtime, metrics(), topology=skipping_service(on_reject=parked_as)
    )
    assert runs.store.get(run_id).gate.skips == (parked_as == "skip_iteration")
    runs.catalog.topology = skipping_service(on_reject=now)  # 버전을 올리지 않고 고친 선언

    with capture_logs() as logs:
        await reject(runs, run_id)

    skipped = parked_as == "skip_iteration"
    # 감사 로그만으로 반려가 run 을 멈췄는지 회차만 건너뛰었는지 가른다
    [line] = [e for e in logs if e["event"] == "approval decision recorded"]
    assert line["verdict"] == "reject" and line["skipped"] is skipped
    assert runs.store.get(run_id).status == (WAITING_HUMAN if skipped else "stopped")
    assert runs.store.decisions(run_id)[0].decision.skipped is skipped


@pytest.mark.parametrize(
    ("parked_as", "now"), [("skip_iteration", "stop"), ("stop", "skip_iteration")]
)
async def test_an_expiry_follows_what_the_gate_was_parked_with(tmp_path, parked_as, now):
    runtime = FeedRuntime()
    topology = skipping_service(on_reject=parked_as, timeout_s=TIMEOUT_S)
    runs, run_id = await parked(tmp_path, runtime, metrics(), topology=topology)
    use_clock(runs, Clock(runs.store.get(run_id).gate.deadline))
    runs.catalog.topology = skipping_service(on_reject=now, timeout_s=TIMEOUT_S)

    assert await runs.expire_gates() == 1
    await settle(runs)

    skipped = parked_as == "skip_iteration"
    assert runs.store.get(run_id).status == (WAITING_HUMAN if skipped else "stopped")
    assert runs.store.decisions(run_id)[0].decision.skipped is skipped


# --- 재개 · drain -------------------------------------------------------------------


async def test_a_skip_whose_continuation_dies_keeps_the_backoff_step_on_resume(
    tmp_path, slept, monkeypatch
):
    runtime = FeedRuntime()
    runs, run_id = await parked(tmp_path, runtime, metrics(), topology=skipping_service())
    await reject(runs, run_id)

    async def dies(*args: Any, **kwargs: Any) -> None:
        return None  # 두 번째 건너뛰기를 기록한 뒤 구동을 띄우기 전에 죽었다

    monkeypatch.setattr(runs.submitter, "continue_service", dies)
    await runs.decide(run_id, runs.store.get(run_id).gate.gate_id, "reject", by="alice")
    assert runs.store.get(run_id).skip_streak == 2

    later = RunLease(owner="proc-b", clock=lambda: time.time() + 3_600)
    other = process(
        str(tmp_path / "runs.db"),
        FeedRuntime(),
        metrics(),
        saver=runs.submitter.checkpointer,
        topology=skipping_service(),
        lease=later,
    )
    await other.resume(run_id)
    await settle(other)

    # 재개도 이어가기와 같은 단계로 쉰다 — 두 번째 건너뛰기라 2배
    assert slept == [MIN_DELAY_S, 2 * MIN_DELAY_S]
    assert other.store.get(run_id).status == WAITING_HUMAN


async def test_a_skip_whose_continuation_dies_is_resumed_at_the_next_iteration(
    tmp_path, monkeypatch
):
    runtime = TaskIdRuntime()
    runs, run_id = await parked(tmp_path, runtime, metrics(), topology=skipping_service())
    saver = runs.submitter.checkpointer

    async def dies(*args: Any, **kwargs: Any) -> None:
        return None  # 결정을 기록한 뒤 구동을 띄우기 전에 프로세스가 죽었다

    monkeypatch.setattr(runs.submitter, "continue_service", dies)
    await runs.decide(run_id, runs.store.get(run_id).gate.gate_id, "reject", by="alice")
    assert runs.store.get(run_id).status == "running"

    # 임대가 만료된 뒤의 다른 프로세스
    later = RunLease(owner="proc-b", clock=lambda: time.time() + 3_600)
    other_runtime = TaskIdRuntime()
    other = process(
        str(tmp_path / "runs.db"),
        other_runtime,
        metrics(),
        saver=saver,
        topology=skipping_service(),
        lease=later,
    )
    await other.resume(run_id)
    await settle(other)

    record = other.store.get(run_id)
    # 건너뛴 회차의 게이트를 다시 묻지 않고 회차 1 이 회차 0 의 입력으로 돌았다 (시도 +1)
    assert record.status == WAITING_HUMAN and record.iteration == 1
    assert other_runtime.calls == ["watcher"]
    assert other_runtime.task_ids[0][1] != runtime.task_ids[0][1]
    topology = skipping_service()
    assert await start_of(other, topology, run_id, 1) == await start_of(other, topology, run_id, 0)


async def test_a_drain_after_a_skip_stops_before_the_next_iteration(tmp_path, monkeypatch):
    """결정 9 — 건너뛰기에는 마저 돌릴 승인된 회차가 없다. 다음 회차 전에 drain 을 보면 멈춘다."""
    registry = metrics()
    runtime = FeedRuntime()
    runs, run_id = await parked(tmp_path, runtime, registry, topology=skipping_service())
    drain_before_the_continuation(runs, run_id, monkeypatch)

    await reject(runs, run_id)

    record = runs.store.get(run_id)
    assert record.status == "stopped" and record.gate is None and record.iteration == 1
    assert runtime.calls == ["watcher"]
    assert sample(registry, ITERATIONS, graph=GRAPH, status="skipped") == 1.0
    assert sample(registry, "aaestro_runs_total", graph=GRAPH, mode="service", status="stopped")


async def test_a_drain_while_waiting_on_a_skipping_gate_still_stops_the_run(tmp_path):
    registry = metrics()
    runtime = FeedRuntime()
    runs, run_id = await parked(tmp_path, runtime, registry, topology=skipping_service())

    record = await runs.drain(run_id)

    assert record.status == "stopped" and record.gate is None
    [entry] = runs.store.decisions(run_id)
    assert entry.decision.verdict == "drained" and not entry.decision.skipped
    assert runtime.calls == ["watcher"]
    assert not sample(registry, ITERATIONS, graph=GRAPH, status="skipped")


async def test_approve_on_a_skipping_gate_finishes_the_iteration(tmp_path):
    runtime = FeedRuntime()
    runs, run_id = await parked(tmp_path, runtime, metrics(), topology=skipping_service())

    await runs.decide(run_id, runs.store.get(run_id).gate.gate_id, "approve", by="alice")
    await settle(runs)

    assert runtime.calls == ["watcher", "notifier", "watcher"]
    record = runs.store.get(run_id)
    assert record.status == WAITING_HUMAN and record.iteration == 1
    assert record.origin_attempt == 0
    assert not runs.store.decisions(run_id)[0].decision.skipped
