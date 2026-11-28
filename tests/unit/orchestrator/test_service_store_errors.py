"""Run-store failures inside the service loop (#781).

저장소 오류 (``STOR_003``) 가 service 루프를 예외로 끝내지 않는다 — iteration 실패로 세어
연속 실패 임계에서 halted (``GRAPH_005``) 로 정지하고, 저장소가 그 정지조차 기록하지 못하면
ERROR 로그를 남기고 핸들의 halted 로 정상 종료한다 (05 Fail Gracefully). 실패는 fake 저장소로
주입한다 — 실제 sleep 없음 (06).
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
import structlog

from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.orchestrator.run import RunHandle, RunLease, RunManager, RunStatus, ServiceRunner
from aaestro.orchestrator.runstore import InMemoryRunStore, RunRecord
from tests.fixtures.topologies import make_mission, make_service

T0 = 1_000_000.0


def store_error() -> AaestroError:
    return AaestroError(category=ErrorCategory.STORAGE, code=ErrorCode.STOR_003, message="locked")


class FlakyStore(InMemoryRunStore):
    """``fail_upserts`` 순번 (1부터) 의 upsert · ``fail_gets`` 순번의 get 이 STOR_003 을 낸다."""

    def __init__(
        self, *, fail_upserts: Any = (), fail_gets: Any = (), fail_all_upserts: bool = False
    ) -> None:
        super().__init__()
        self.fail_upserts, self.fail_gets = set(fail_upserts), set(fail_gets)
        self.fail_all_upserts = fail_all_upserts
        self.upserts = self.gets = 0

    def upsert(self, record: RunRecord) -> bool:
        self.upserts += 1
        if self.fail_all_upserts or self.upserts in self.fail_upserts:
            raise store_error()
        return super().upsert(record)

    def get(self, run_id: str) -> RunRecord | None:
        self.gets += 1
        if self.gets in self.fail_gets:
            raise store_error()
        return super().get(run_id)


class Graph:
    """iteration 마다 성공하거나 (``fail`` 이 아니면) 스크립트된 실패를 낸다."""

    def __init__(self, on_call: Any = None) -> None:
        self.calls = 0
        self.on_call = on_call

    async def ainvoke(self, state: dict[str, Any], config: Any = None) -> dict[str, Any]:
        self.calls += 1
        if self.on_call is not None:
            self.on_call(self.calls)
        return {**state, "n": self.calls}


async def no_sleep(_delay: float) -> None:
    """idle backoff 를 즉시 통과시킨다."""


async def never(_delay: float) -> None:
    await asyncio.Event().wait()


def runner(store: Any, graph: Any, **kwargs: Any) -> ServiceRunner:
    return ServiceRunner(make_service(), graph, sleep=no_sleep, store=store, **kwargs)


def handle(run_id: str = "svc") -> RunHandle:
    return RunHandle(run_id=run_id, graph="g", mode=make_service().mode)


async def test_a_store_error_after_a_successful_iteration_does_not_end_the_loop():
    """성공한 iteration 뒤의 기록 실패는 루프 밖으로 새지 않는다 — 다음 iteration 직전의 기록이
    다시 쓴다. iteration 은 성공했으므로 실패로 세지 않는다."""
    # upsert 순서: 1 시작 전, 2 성공 뒤, 3 시작 전 …
    store = FlakyStore(fail_upserts={2})
    graph = Graph()
    run = handle()

    await runner(store, graph).run(run, {}, max_iterations=3)

    assert graph.calls == 3
    assert (run.status, run.failure_streak) == (RunStatus.STOPPED, 0)
    record = store.get("svc")
    assert record is not None
    assert (record.status, record.iteration) == (str(RunStatus.STOPPED), 3)


async def test_a_store_that_keeps_failing_halts_the_run_even_if_the_halt_is_not_recorded():
    """저장소가 계속 실패하면 iteration 실패로 세어 임계에서 halted 로 정지한다. halted 조차
    기록하지 못하면 ERROR 를 남기고 핸들의 halted (``GRAPH_005``) 로 정상 종료한다 — 예외로
    끝내면 정지 사유 (GRAPH_005) 가 사라지고 루프 태스크의 예외를 아무도 거두지 않는다."""
    store = FlakyStore(fail_all_upserts=True)
    graph = Graph()
    run = handle()

    with structlog.testing.capture_logs() as logs:
        await runner(store, graph).run(run, {}, max_iterations=50)

    # 시작 전 기록이 실패하면 iteration 을 시작하지 않는다
    assert graph.calls == 0
    assert run.status is RunStatus.HALTED
    assert run.error is not None and run.error.code == ErrorCode.GRAPH_005
    assert run.failure_streak == make_service().spec.service.max_failure_streak
    unrecorded = [e for e in logs if e["event"] == "service run record not written"]
    assert unrecorded[-1]["log_level"] == "error"
    assert unrecorded[-1]["status"] == str(RunStatus.HALTED)
    assert unrecorded[-1]["error_code"] == ErrorCode.STOR_003


async def test_a_store_error_while_reading_for_a_drain_does_not_end_the_loop():
    """iteration 경계의 drain 확인 (기록 읽기) 이 실패해도 루프는 계속 돈다 — 다음 경계가 읽는다."""
    store = FlakyStore(fail_gets={2})
    graph = Graph()
    run = handle()

    await runner(store, graph).run(run, {}, max_iterations=3)

    assert (graph.calls, run.status) == (3, RunStatus.STOPPED)


async def test_a_store_error_while_recording_the_stop_ends_the_loop_normally():
    """정지 기록이 실패해도 루프는 정상 종료한다 — 기록은 running 으로 남아 임대 만료 뒤 재개."""
    # max_iterations=1: 1 시작 전, 2 성공 뒤, 3 정지 기록
    store = FlakyStore(fail_upserts={3})
    graph = Graph()
    run = handle()
    with structlog.testing.capture_logs() as logs:
        await runner(store, graph).run(run, {}, max_iterations=1)

    assert run.status is RunStatus.STOPPED
    assert any(
        e["event"] == "service run record not written" and e["log_level"] == "error" for e in logs
    )


async def test_a_store_error_while_recording_a_cancel_still_propagates_the_cancel():
    """취소 경로의 정지 기록이 실패해도 취소가 그대로 전파된다 — 저장소 오류로 바뀌지 않는다."""
    started = asyncio.Event()

    class Blocks:
        async def ainvoke(self, state: dict[str, Any], config: Any = None) -> dict[str, Any]:
            started.set()
            await asyncio.Event().wait()
            return state

    store = FlakyStore(fail_upserts={2})  # 1 시작 전, 2 취소 기록
    run = handle()
    task = asyncio.create_task(runner(store, Blocks()).run(run, {}))
    await started.wait()
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task
    assert run.status is RunStatus.STOPPED


async def test_a_retry_after_the_lease_was_lost_is_still_recorded_while_the_record_is_ours():
    """#743 qa — 실패한 iteration 과 임대 상실 (갱신 정지 시각) 이 겹쳐도 다음 시도를 기록한다.
    기록이 아직 이 소유자의 것이면 그 쓰기는 안전하고 (새 소유자의 claim 은 만료 뒤다), 남기지
    않으면 새 소유자가 실패한 시도의 task_id 로 캐시된 실패를 받는다.
    이미 넘어갔으면 저장소가 거절한다."""
    store = InMemoryRunStore()
    lease = RunLease(owner="A", clock=lambda: T0, sleep=never)
    store.create(
        RunRecord(
            run_id="svc",
            graph="g",
            mode="service",
            status="running",
            owner="A",
            lease_until=T0 + 30,
        )
    )
    run = handle()

    def fail_and_lose_lease(_calls: int) -> None:
        # 갱신 태스크가 정지 시각에 닿아 임대를 잃은 것으로 표시한 순간 회차가 실패한다
        run.lease_lost = True
        raise AaestroError(
            category=ErrorCategory.GRAPH, code=ErrorCode.GRAPH_002, message="node failed"
        )

    await runner(store, Graph(fail_and_lose_lease), lease=lease).run(run, {}, max_iterations=5)

    record = store.get("svc")
    assert record is not None
    assert (record.origin_iteration, record.origin_attempt) == (-1, 1)
    assert record.status == "running"  # 정지는 쓰지 않는다 — 다음 소유자가 가져간다


async def test_a_draining_retry_after_the_lease_was_lost_is_not_written():
    """임대를 잃은 뒤 drain 중인 실패는 다음 시도를 기록하지 않는다 — 쓰면 기록이 draining 으로
    바뀌고, claim 은 running 만 가져가므로 그 run 은 재개할 수 없다."""
    store = InMemoryRunStore()
    lease = RunLease(owner="A", clock=lambda: T0, sleep=never)
    store.create(
        RunRecord(
            run_id="svc", graph="g", mode="service", status="running", owner="A", lease_until=T0
        )
    )
    run = handle()

    def drained_and_lost(_calls: int) -> None:
        run.request_drain()
        run.lease_lost = True
        raise AaestroError(
            category=ErrorCategory.GRAPH, code=ErrorCode.GRAPH_002, message="node failed"
        )

    await runner(store, Graph(drained_and_lost), lease=lease).run(run, {}, max_iterations=5)

    record = store.get("svc")
    assert record is not None
    assert (record.status, record.origin_attempt) == ("running", 0)
    assert store.claim("svc", "B", T0 + 30, now=T0)


async def test_a_retry_after_the_record_moved_to_another_owner_is_not_written():
    """임대를 잃고 기록이 이미 다른 소유자의 것이면 다음 시도의 기록은 거절된다 — 새 소유자의 값."""
    store = InMemoryRunStore()
    lease = RunLease(owner="A", clock=lambda: T0, sleep=never)
    store.create(
        RunRecord(
            run_id="svc", graph="g", mode="service", status="running", owner="A", lease_until=T0
        )
    )
    run = handle()

    def taken_over(_calls: int) -> None:
        assert store.claim("svc", "B", T0 + 30, now=T0)
        run.lease_lost = True
        raise AaestroError(
            category=ErrorCategory.GRAPH, code=ErrorCode.GRAPH_002, message="node failed"
        )

    await runner(store, Graph(taken_over), lease=lease).run(run, {}, max_iterations=5)

    record = store.get("svc")
    assert record is not None
    assert (record.owner, record.origin_attempt) == ("B", 0)


async def test_an_announced_submission_whose_re_read_fails_holds_no_slot_and_can_be_failed():
    """#743 qa — announced 제출의 acquire 가 기록을 다시 읽다 STORAGE 오류를 내면 슬롯 · 게이지를
    잡지 않고 오류를 올린다. 기록은 이 소유자의 running 으로 남아, 드라이버의 실패 기록 (`_fail`)
    이나 임대 만료가 정리한다 — 끝난 run 의 재개는 임대를 보지 않는다."""
    store = FlakyStore()
    manager = RunManager(store=store, lease=RunLease(owner="A", clock=lambda: T0))
    topology = make_mission()
    until = manager.lease.until()
    assert store.create(
        RunRecord(
            run_id="m",
            graph=topology.name,
            mode="mission",
            status="running",
            owner="A",
            lease_until=until,
        )
    )
    store.fail_gets = {store.gets + 1}

    with pytest.raises(AaestroError) as caught:
        manager.acquire(topology, run_id="m", announced=True, lease_until=until)

    assert caught.value.code == ErrorCode.STOR_003
    assert "m" not in manager.runs
    assert manager.active(topology.mode) == 0
    # 드라이버의 실패 기록이 끝난 run 으로 만들면 다른 소유자가 곧바로 다시 연다
    record = store.get("m")
    assert record is not None
    assert store.upsert(RunRecord(**{**record.__dict__, "status": "failed"}))
    assert store.reopen("m", "B", T0 + 30, now=T0)
