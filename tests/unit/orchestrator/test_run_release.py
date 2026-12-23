"""Run release — every way a run ends lowers the active gauge and lets go of the lease once (#764).

루프가 스스로 끝낸 service run (stopped · halted) 은 반납 전에 이미 종료 상태라, 상태로 "이미
반납했다" 를 가르면 게이지와 임대가 남는다 — 정상 정지 30분 뒤 ServiceRunStalled 가 울린다.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
import structlog
from prometheus_client import CollectorRegistry
from structlog.testing import capture_logs

from aaestro.core.agent import TaskResult
from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.core.topology import GraphMode
from aaestro.observability.metrics import Metrics
from aaestro.orchestrator import run as run_module
from aaestro.orchestrator import submit as submit_module
from aaestro.orchestrator.run import RunHandle, RunLease, RunManager, RunStatus
from aaestro.orchestrator.runstore import InMemoryRunStore, RunRecord
from aaestro.orchestrator.submit import RunSubmitter
from tests.fixtures.keys import FEED_MONITOR, RESEARCH_PIPELINE
from tests.fixtures.topologies import make_mission, make_service

MISSION = RESEARCH_PIPELINE
SERVICE = FEED_MONITOR


@pytest.fixture(autouse=True)
def fresh_loggers(monkeypatch):
    """앞선 테스트가 굳힌 모듈 로거를 바꿔 `capture_logs` 가 이 파일의 로그를 보게 한다."""
    monkeypatch.setattr(run_module, "log", structlog.get_logger("test"))
    monkeypatch.setattr(submit_module, "log", structlog.get_logger("test"))


class BrokenStore(InMemoryRunStore):
    """``broken`` 이 켜지면 기록 갱신이 저장소 장애로 실패한다."""

    broken = False
    unexpected = False  # 켜면 구조화되지 않은 예외를 던진다 — 저장소 구현의 버그 대역

    def upsert(self, record: RunRecord) -> bool:
        if self.unexpected:
            raise RuntimeError("store bug")
        if self.broken:
            raise AaestroError(
                category=ErrorCategory.STORAGE, code=ErrorCode.STOR_003, message="disk full"
            )
        return super().upsert(record)


class EchoRuntime:
    async def invoke(self, node: Any, task: Any) -> TaskResult:
        return TaskResult.completed(task, output={})


class FailingRuntime:
    async def invoke(self, node: Any, task: Any) -> TaskResult:
        raise AaestroError(
            category=ErrorCategory.GRAPH, code=ErrorCode.GRAPH_002, message="node failed"
        )


class BlockingRuntime:
    """첫 노드에서 열릴 때까지 멈춘다 — 운영자 stop 이 진행 중 회차에 닿게."""

    def __init__(self) -> None:
        self.entered = asyncio.Event()
        self.go = asyncio.Event()

    async def invoke(self, node: Any, task: Any) -> TaskResult:
        self.entered.set()
        await self.go.wait()
        return TaskResult.completed(task, output={})


async def never(_delay: float) -> None:
    """임대 갱신이 오지 않는다 — 반납 전의 만료가 그대로 남아 let_go 를 판별할 수 있다."""
    await asyncio.Event().wait()


async def no_sleep(_delay: float) -> None:
    return None


def submitter(runtime: Any) -> tuple[RunSubmitter, Metrics, BrokenStore]:
    metrics = Metrics(registry=CollectorRegistry())
    store = BrokenStore()
    manager = RunManager(metrics=metrics, store=store, lease=RunLease(owner="a", sleep=never))
    return RunSubmitter(runtime=runtime, manager=manager, metrics=metrics), metrics, store


def value(metrics: Metrics, name: str, **labels: str) -> float:
    return metrics.registry.get_sample_value(name, labels) or 0.0


def totals(metrics: Metrics, graph: str, mode: str) -> dict[str, float]:
    statuses = ("completed", "failed", "halted", "stopped")
    found = {
        s: value(metrics, "aaestro_runs_total", graph=graph, mode=mode, status=s) for s in statuses
    }
    return {s: n for s, n in found.items() if n}


async def finished(owner: RunSubmitter, run_id: str) -> None:
    """루프 태스크와 그 done callback (반납) 까지 끝낸다."""
    task = owner.services.get(run_id)
    if task is not None:
        await task
    await asyncio.sleep(0)


def assert_released_once(
    owner: RunSubmitter,
    metrics: Metrics,
    store: InMemoryRunStore,
    run_id: str,
    *,
    graph: str,
    mode: str,
    status: str,
) -> None:
    assert value(metrics, "aaestro_runs_active", graph=graph, mode=mode) == 0.0
    assert totals(metrics, graph, mode) == {status: 1.0}
    record = store.get(run_id)
    assert record is not None
    assert (record.status, record.lease_until) == (status, 0.0)
    # 두 번째 반납은 아무것도 바꾸지 않는다 — 게이지가 음수로 가거나 결과가 두 번 세지지 않는다
    owner.manager.release(run_id, RunStatus.FAILED)
    assert value(metrics, "aaestro_runs_active", graph=graph, mode=mode) == 0.0
    assert totals(metrics, graph, mode) == {status: 1.0}


async def test_a_service_run_that_stops_itself_lowers_the_gauge_and_lets_go_of_the_lease():
    owner, metrics, store = submitter(EchoRuntime())

    handle = await owner.start_service(
        make_service(), {"query": "q"}, run_id="svc", max_iterations=2, sleep=no_sleep
    )
    assert value(metrics, "aaestro_runs_active", graph=SERVICE, mode="service") == 1.0
    await finished(owner, "svc")

    assert handle.status is RunStatus.STOPPED
    assert_released_once(
        owner, metrics, store, "svc", graph=SERVICE, mode="service", status="stopped"
    )


async def test_a_halted_service_run_lowers_the_gauge_and_lets_go_of_the_lease():
    owner, metrics, store = submitter(FailingRuntime())

    handle = await owner.start_service(make_service(), {"query": "q"}, run_id="svc", sleep=no_sleep)
    await finished(owner, "svc")

    assert handle.status is RunStatus.HALTED
    assert_released_once(
        owner, metrics, store, "svc", graph=SERVICE, mode="service", status="halted"
    )


async def test_an_operator_stop_lowers_the_gauge_and_lets_go_of_the_lease():
    runtime = BlockingRuntime()
    owner, metrics, store = submitter(runtime)
    await owner.start_service(make_service(), {"query": "q"}, run_id="svc", sleep=no_sleep)
    await runtime.entered.wait()

    draining = asyncio.create_task(owner.drain_service("svc"))
    await asyncio.sleep(0)
    runtime.go.set()
    handle = await draining
    await asyncio.sleep(0)

    assert handle.status is RunStatus.STOPPED
    assert_released_once(
        owner, metrics, store, "svc", graph=SERVICE, mode="service", status="stopped"
    )


@pytest.mark.parametrize(
    ("runtime", "status"), [(EchoRuntime(), "completed"), (FailingRuntime(), "failed")]
)
async def test_a_finished_mission_lowers_the_gauge_and_lets_go_of_the_lease(runtime, status):
    owner, metrics, store = submitter(runtime)

    result = await owner.submit(make_mission(), {"query": "q"}, run_id="m")

    assert str(result.status) == status
    assert_released_once(owner, metrics, store, "m", graph=MISSION, mode="mission", status=status)


@pytest.mark.parametrize("draining", [True, False])
async def test_a_service_loop_that_dies_counts_as_failed_and_frees_its_slot(draining):
    """루프가 draining 인 채 예외로 끝나면 `draining` 이 집계되고 슬롯이 영구히 샜다.
    running 인 채 예외로 끝난 run 은 정상 정지 (stopped) 로 세어졌다."""
    runtime = BlockingRuntime()
    owner, metrics, store = submitter(runtime)

    async def crash(_delay: float) -> None:
        raise RuntimeError("idle wait broke")

    handle = await owner.start_service(
        make_service(), {"query": "q"}, run_id="svc", is_idle=lambda _state: True, sleep=crash
    )
    await runtime.entered.wait()
    if draining:
        handle.request_drain()
    # 회차를 마친 뒤의 idle 대기는 iteration 의 try 밖이라 그 예외가 루프를 끝낸다. 진행 기록
    # 실패는 루프를 끝내지 않고 (#781) — 반납 기록도 실패해 로그로 남는다
    store.broken = True

    with capture_logs() as logs:
        runtime.go.set()
        with pytest.raises(RuntimeError, match="idle wait broke"):
            await owner.services["svc"]
        await asyncio.sleep(0)

    assert handle.status is RunStatus.FAILED
    assert owner.manager.active(GraphMode.SERVICE) == 0
    assert value(metrics, "aaestro_runs_active", graph=SERVICE, mode="service") == 0.0
    assert totals(metrics, SERVICE, "service") == {"failed": 1.0}
    events = [entry["event"] for entry in logs if entry["log_level"] == "error"]
    assert "service run loop failed" in events
    assert "finished run not recorded" in events


def test_a_release_whose_record_cannot_be_written_still_lowers_the_gauge_once():
    metrics = Metrics(registry=CollectorRegistry())
    store = BrokenStore()
    manager = RunManager(metrics=metrics, store=store, lease=RunLease(owner="a", sleep=never))
    handle = manager.acquire(make_mission(), run_id="m")
    store.broken = True

    with capture_logs() as logs:
        manager.release("m", RunStatus.COMPLETED)
        manager.release("m", RunStatus.FAILED)

    assert handle.status is RunStatus.COMPLETED
    assert value(metrics, "aaestro_runs_active", graph=MISSION, mode="mission") == 0.0
    assert totals(metrics, MISSION, "mission") == {"completed": 1.0}
    assert [e["event"] for e in logs if e["log_level"] == "error"] == ["finished run not recorded"]


def test_a_release_keeps_the_status_the_loop_recorded():
    """루프가 halted 로 끝낸 run 을 다른 결과로 반납해도 halted 로 센다."""
    metrics = Metrics(registry=CollectorRegistry())
    manager = RunManager(metrics=metrics)
    handle = manager.acquire(make_service(), run_id="svc")
    handle.status = RunStatus.HALTED

    manager.release("svc", RunStatus.STOPPED)

    assert handle.status is RunStatus.HALTED
    assert totals(metrics, SERVICE, "service") == {"halted": 1.0}


@pytest.mark.parametrize("given", [RunStatus.RUNNING, RunStatus.DRAINING])
def test_a_release_with_a_live_status_counts_as_failed(given):
    metrics = Metrics(registry=CollectorRegistry())
    manager = RunManager(metrics=metrics)
    handle = manager.acquire(make_service(), run_id="svc")
    handle.request_drain()

    manager.release("svc", given)

    assert handle.status is RunStatus.FAILED
    assert manager.active(GraphMode.SERVICE) == 0
    assert value(metrics, "aaestro_runs_active", graph=SERVICE, mode="service") == 0.0
    assert totals(metrics, SERVICE, "service") == {"failed": 1.0}


def test_resuming_over_an_unreleased_handle_lowers_its_gauge_once():
    """재개가 반납 전의 끝난 핸들을 덮으면 그 핸들의 done callback 은 물러난다 — 게이지가 남았다."""
    metrics = Metrics(registry=CollectorRegistry())
    manager = RunManager(metrics=metrics)
    old = manager.acquire(make_service(), run_id="svc")
    old.status = RunStatus.STOPPED  # 루프가 끝났지만 아직 반납되지 않았다

    new = manager.acquire(make_service(), run_id="svc", resuming=True)

    assert value(metrics, "aaestro_runs_active", graph=SERVICE, mode="service") == 1.0
    manager.release("svc", RunStatus.STOPPED)
    assert new.status is RunStatus.STOPPED
    assert value(metrics, "aaestro_runs_active", graph=SERVICE, mode="service") == 0.0
    assert totals(metrics, SERVICE, "service") == {"stopped": 2.0}


def test_resuming_a_released_mission_does_not_settle_the_old_handle_again():
    """끝나 반납된 mission 을 같은 id 로 다시 열면 덮이는 핸들은 이미 정리됐다 — 두 번 세면 게이지가
    음수로 가고 runs_total 이 두 번 오른다."""
    metrics = Metrics(registry=CollectorRegistry())
    manager = RunManager(metrics=metrics)
    manager.acquire(make_mission(), run_id="m")
    manager.release("m", RunStatus.COMPLETED)

    manager.acquire(make_mission(), run_id="m", resuming=True)

    assert value(metrics, "aaestro_runs_active", graph=MISSION, mode="mission") == 1.0
    assert totals(metrics, MISSION, "mission") == {"completed": 1.0}


async def test_a_failed_loop_whose_handle_was_replaced_still_reports_its_error():
    """핸들이 이미 덮인 뒤 끝난 루프도 예외를 거둔다 — 아니면 ERROR 없이
    never retrieved 만 남는다."""
    metrics = Metrics(registry=CollectorRegistry())
    owner = RunSubmitter(runtime=EchoRuntime(), manager=RunManager(metrics=metrics))
    old = owner.manager.acquire(make_service(), run_id="svc")
    old.status = RunStatus.STOPPED
    owner.manager.acquire(make_service(), run_id="svc", resuming=True)

    async def boom() -> RunHandle:
        raise AaestroError(category=ErrorCategory.STORAGE, code=ErrorCode.STOR_003, message="x")

    loop = asyncio.create_task(boom())
    await asyncio.wait([loop])  # 예외를 거두지 않고 끝을 기다린다

    with capture_logs() as logs:
        owner._release_service(old, loop)

    errors = [e for e in logs if e["log_level"] == "error"]
    assert [e["event"] for e in errors] == ["service run loop failed"]
    assert errors[0]["error_code"] == ErrorCode.STOR_003
    # 덮은 새 run 은 그대로 살아 있다
    assert value(metrics, "aaestro_runs_active", graph=SERVICE, mode="service") == 1.0


def test_an_unexpected_record_error_still_lowers_the_gauge_once():
    metrics = Metrics(registry=CollectorRegistry())
    store = BrokenStore()
    manager = RunManager(metrics=metrics, store=store, lease=RunLease(owner="a", sleep=never))
    manager.acquire(make_mission(), run_id="m")
    store.unexpected = True

    with pytest.raises(RuntimeError):
        manager.release("m", RunStatus.COMPLETED)
    manager.release("m", RunStatus.FAILED)

    assert value(metrics, "aaestro_runs_active", graph=MISSION, mode="mission") == 0.0
    assert totals(metrics, MISSION, "mission") == {"completed": 1.0}
