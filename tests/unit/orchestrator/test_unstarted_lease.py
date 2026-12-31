"""run 의 임대를 가져온 뒤 구동이 시작되지 못하면 임대를 놓는다 (#1258).

쥔 채 남으면 구동기 없는 run 이 임대 만료까지 ``GRAPH_006`` 으로 재개되지 않는다.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from structlog.testing import capture_logs

from aaestro.core.errors import AaestroError
from aaestro.orchestrator import runs as runs_module
from aaestro.orchestrator.runs import RunService
from tests.fixtures.waiting import reached, spin, until
from tests.unit.orchestrator import test_approval_gate as mission
from tests.unit.orchestrator import test_run_fork as forking
from tests.unit.orchestrator import test_run_fork_service as service_forking
from tests.unit.orchestrator import test_service_approval as service
from tests.unit.orchestrator import test_service_skip_iteration as skipping
from tests.unit.orchestrator.test_runs_store_off_loop import (
    Held,
    cancel_while_held,
    pin_fails,
    store_down,
)

type Start = Callable[[], Awaitable[Any]]
type Prepared = tuple[RunService, str, list[Any], Start]
"""서비스, 구동할 run id, 노드 런타임의 호출 기록, 구동을 시작하는 호출."""


def lease_of(runs: RunService, run_id: str) -> tuple[str, float]:
    record = runs.store.get(run_id)
    return record.status, record.lease_until


# --- 재개의 배포 채우기 실패 ---------------------------------------------------------


@pytest.mark.parametrize("canceled", [False, True])
async def test_a_resume_whose_pin_failed_can_be_resumed_right_away(tmp_path, canceled):
    runs, _, calls, resume = await a_resume(tmp_path)
    # 배포를 남기기 전의 기록 — 공개 쓰기는 배포를 지우지 못한다
    runs.store._conn.execute("UPDATE runs SET deployment_id = ''")  # noqa: SLF001
    real, failure = runs._pin, store_down()  # noqa: SLF001

    def broken_pin(*_args: Any, **_kwargs: Any) -> None:
        raise failure

    runs._pin = held = Held(broken_pin)  # type: ignore[method-assign]  # noqa: SLF001
    if canceled:
        assert (await cancel_while_held(held, resume())).__cause__ is failure
    else:
        held.release.set()
        with pytest.raises(AaestroError) as caught:
            await resume()
        assert caught.value is failure
    assert lease_of(runs, "r-1") == ("running", 0.0)
    runs._pin = real  # type: ignore[method-assign]  # noqa: SLF001

    await resume()
    await mission.settle(runs)

    record = runs.store.get("r-1")
    assert (record.status, record.deployment_id) == ("completed", "dep-1")


async def test_a_service_resume_whose_read_after_the_claim_failed_can_be_resumed(tmp_path):
    runs, run_id, calls, resume = await a_service_resume(tmp_path)
    before, failure = list(calls), store_down()
    manager = runs.submitter.manager
    claim, recorded = manager.claim, manager.recorded

    def broken_recorded(_run_id: str) -> Any:
        raise failure

    def claimed_then_down(claimed_id: str) -> float | None:
        until = claim(claimed_id)
        assert until is not None
        manager.recorded = broken_recorded  # type: ignore[method-assign]
        return until

    manager.claim = claimed_then_down  # type: ignore[method-assign]
    with pytest.raises(AaestroError) as caught:
        await resume()

    assert caught.value is failure
    assert lease_of(runs, run_id) == ("running", 0.0)
    assert calls == before
    manager.claim, manager.recorded = claim, recorded  # type: ignore[method-assign]

    await resume()
    await service.settle(runs)

    assert lease_of(runs, run_id)[0] == "waiting_human"  # 이어서 돌아 같은 게이트를 다시 묻는다


# --- 시작 전에 취소된 mission 구동기 --------------------------------------------------


async def a_submit(tmp_path) -> Prepared:
    runtime = mission.RecordingRuntime()
    runs = mission.process(
        str(tmp_path / "runs.db"),
        mission.durable_saver(),
        mission.gated_mission(gated=False),
        runtime,
    )
    return (
        runs,
        "r-1",
        runtime.calls,
        lambda: runs.submit("dep-1", {"query": "q"}, run_id="r-1"),
    )


async def a_resume(tmp_path) -> Prepared:
    runs, run_id, calls, submit = await a_submit(tmp_path)
    await submit()
    await mission.settle(runs)
    return runs, run_id, calls, lambda: runs.resume(run_id)


async def a_decision(tmp_path) -> Prepared:
    runs, runtime, run_id = await mission.parked(tmp_path)
    gate_id = runs.store.get(run_id).gate.gate_id
    return (
        runs,
        run_id,
        runtime.calls,
        lambda: runs.decide(run_id, gate_id, "approve", by="alice"),
    )


async def a_fork(_tmp_path) -> Prepared:
    runtime = forking.scripted()
    runs = forking.service_of(forking.three_node_mission(), runtime)
    await forking.finished_source(runs)
    checkpoint = await forking.checkpoint_before(runs, "researcher")
    return (
        runs,
        "fork-1",
        runtime.invoked,
        lambda: runs.fork("src", checkpoint, {}, new_run_id="fork-1"),
    )


def before_drive(runs: RunService, act: Callable[[], None]) -> None:
    """구동기 태스크를 만들기 바로 앞에 ``act`` 를 끼운다."""
    real = runs._drive  # noqa: SLF001

    def drive(*args: Any, **kwargs: Any) -> None:
        act()
        real(*args, **kwargs)

    runs._drive = drive  # type: ignore[method-assign]  # noqa: SLF001


@pytest.mark.parametrize("prepare", [a_submit, a_resume, a_decision, a_fork])
async def test_close_releases_the_lease_of_a_driver_that_never_started(tmp_path, prepare):
    runs, run_id, calls, start = await prepare(tmp_path)
    before = list(calls)
    closing: list[asyncio.Task[None]] = []
    held: list[tuple[str, float]] = []

    def close_first() -> None:
        held.append(lease_of(runs, run_id))
        # 먼저 예약된 `close()` 가 구동기의 첫 걸음보다 앞서 돌며 그것을 끊는다
        closing.append(asyncio.create_task(runs.close()))

    before_drive(runs, close_first)
    starting = asyncio.ensure_future(start())
    await until(lambda: bool(closing))
    await closing[0]

    assert lease_of(runs, run_id) == ("running", 0.0)
    assert held[0][0] == "running" and held[0][1] > 0.0
    assert calls == before
    await starting


async def test_close_releases_the_lease_a_fork_renewed_while_preparing(tmp_path):
    runs, run_id, _, start = await a_fork(tmp_path)
    prepare_fork = runs.submitter.prepare_fork
    renewed: list[float] = []

    async def renewing(*args: Any, **kwargs: Any) -> float:
        newer = await prepare_fork(*args, **kwargs) + 1
        assert runs.store.renew(run_id, runs.submitter.manager.lease.owner, newer)
        renewed.append(newer)
        return newer

    runs.submitter.prepare_fork = renewing  # type: ignore[method-assign]
    closing: list[asyncio.Task[None]] = []

    def close_first() -> None:
        assert lease_of(runs, run_id) == ("running", renewed[0])
        closing.append(asyncio.create_task(runs.close()))

    before_drive(runs, close_first)
    await start()
    await closing[0]

    assert lease_of(runs, run_id) == ("running", 0.0)


async def unstarted(tmp_path) -> tuple[RunService, list[str]]:
    """시작 전에 끊긴 구동기 하나를 쥔 서비스와, 종료 뒤 단계가 돈 순서."""
    runs, run_id, _, submit = await a_submit(tmp_path)
    real = runs._drive  # noqa: SLF001

    def drive(*args: Any, **kwargs: Any) -> None:
        real(*args, **kwargs)
        runs.drivers[run_id].cancel()

    runs._drive = drive  # type: ignore[method-assign]  # noqa: SLF001
    await submit()
    runs._drive = real  # type: ignore[method-assign]  # noqa: SLF001
    assert lease_of(runs, run_id)[1] > 0.0
    steps: list[str] = []
    stop_services = runs.submitter.stop_services

    async def stopped() -> None:
        steps.append("services")
        await stop_services()

    runs.submitter.stop_services = stopped  # type: ignore[method-assign]
    runs._resources.callback(steps.append, "checkpointer")  # noqa: SLF001
    return runs, steps


async def test_a_cancel_while_close_releases_leases_is_raised_after_the_shutdown(tmp_path):
    runs, steps = await unstarted(tmp_path)
    held = Held(runs.store.release)
    runs.store.release = held  # type: ignore[method-assign]

    await cancel_while_held(held, runs.close())

    assert lease_of(runs, "r-1") == ("running", 0.0)
    assert steps == ["services", "checkpointer"]


async def test_a_cancel_while_close_waits_for_drivers_still_releases_leases(tmp_path):
    runs, steps = await unstarted(tmp_path)
    started, cleaning = asyncio.Event(), asyncio.Event()

    async def slow() -> Any:
        try:
            started.set()
            await asyncio.Event().wait()
        finally:
            cleaning.set()
            await asyncio.Event().wait()  # 두 번째 취소가 끊을 때까지 정리한다

    runs._drive("slow", slow)  # noqa: SLF001
    await reached(started, runs.drivers["slow"])
    closing = asyncio.ensure_future(runs.close())
    await reached(cleaning, closing)
    closing.cancel()
    with pytest.raises(asyncio.CancelledError):
        await closing

    assert lease_of(runs, "r-1") == ("running", 0.0)
    assert steps == ["services", "checkpointer"]


async def test_a_failing_release_does_not_stop_the_shutdown(tmp_path):
    runs, steps = await unstarted(tmp_path)

    def broken_release(*_args: Any) -> None:
        raise store_down()

    runs.store.release = broken_release  # type: ignore[method-assign]
    with capture_logs() as logs:
        await runs.close()

    assert [e["run_id"] for e in logs if e["event"] == "claimed run lease not released"] == ["r-1"]
    assert steps == ["services", "checkpointer"]


async def test_failing_to_stop_the_services_still_closes_the_checkpointer(tmp_path):
    runs, steps = await unstarted(tmp_path)

    async def broken_stop() -> None:
        raise store_down()

    runs.submitter.stop_services = broken_stop  # type: ignore[method-assign]
    with pytest.raises(AaestroError, match="store down"):
        await runs.close()

    assert steps == ["checkpointer"]


async def test_overlapping_drivers_that_never_started_each_let_go_of_their_own_lease(tmp_path):
    runs, *_ = await a_submit(tmp_path)
    released: list[str] = []
    for attempt in ("first", "second"):
        runs._drive(  # noqa: SLF001
            "m-1", asyncio.Event().wait, let_go=lambda attempt=attempt: released.append(attempt)
        )

    await runs.close()

    assert released == ["first", "second"]


async def test_a_started_driver_is_no_longer_kept_as_unstarted(tmp_path):
    runs, *_ = await a_submit(tmp_path)
    released: list[str] = []
    runs._drive(  # noqa: SLF001
        "m-1", asyncio.Event().wait, let_go=lambda: released.append("m-1")
    )
    assert len(runs._unstarted) == 1  # noqa: SLF001

    await spin(1)
    assert runs._unstarted == {}  # noqa: SLF001
    await runs.close()

    assert released == []  # 시작한 구동기의 임대는 submitter 의 정리가 놓는다


@pytest.mark.parametrize("started", [False, True])
async def test_close_stops_a_late_driver_and_releases_only_an_unstarted_lease(
    tmp_path, monkeypatch, started
):
    """종료가 기다리는 사이 뜬 드라이버도 끊고 기다린다 — 시작한 것의 임대는 `close()` 가 놓지 않고,
    시작 못 한 것의 임대는 끝난 뒤에 한 번만 놓는다."""
    runs, *_ = await a_submit(tmp_path)
    released: list[str] = []
    late: list[asyncio.Task[Any]] = []
    real = runs_module.cancel_all_and_wait

    async def then_a_late_driver(tasks: Any) -> Any:
        failures = await real(tasks)
        if not late:
            runs._drive(  # noqa: SLF001
                "late",
                asyncio.Event().wait,
                let_go=lambda: released.append(f"done={late[0].done()}"),
            )
            late.append(runs.drivers["late"])
            if started:
                await spin(1)
        return failures

    monkeypatch.setattr(runs_module, "cancel_all_and_wait", then_a_late_driver)
    # 끊을 드라이버가 하나는 있어야 종료가 기다린다
    runs._drive("first", asyncio.Event().wait)  # noqa: SLF001
    await runs.close()

    assert late[0].cancelled()
    assert released == ([] if started else ["done=True"])


# --- 시작 전에 취소된 service 루프 -----------------------------------------------------
# 루프 태스크의 완료 콜백 (`RunSubmitter._release_service`) 이 기록을 닫고 임대를 놓는다.


async def a_service_submit(tmp_path) -> Prepared:
    runtime = service.FeedRuntime()
    runs = service.process(str(tmp_path / "runs.db"), runtime, service.metrics())
    return (
        runs,
        "svc-1",
        runtime.calls,
        lambda: runs.submit("dep-1", {"feeds": ["f"]}, run_id="svc-1"),
    )


async def a_service_decision(tmp_path) -> Prepared:
    runtime = service.FeedRuntime()
    runs, run_id = await service.parked(tmp_path, runtime, service.metrics())
    gate_id = runs.store.get(run_id).gate.gate_id
    return (
        runs,
        run_id,
        runtime.calls,
        lambda: runs.decide(run_id, gate_id, "approve", by="alice"),
    )


async def a_service_resume(tmp_path) -> Prepared:
    runtime = service.FeedRuntime()
    runs, run_id = await skipping.expired(tmp_path, runtime, service.metrics())
    # 결정이 기록된 뒤 구동 없이 running 으로 남은 run — 만료된 임대의 재개 경로를 탄다
    await pin_fails(runs, run_id, "approve", canceled=False)
    return runs, run_id, runtime.calls, lambda: runs.resume(run_id)


async def a_service_fork(_tmp_path) -> Prepared:
    runtime = service_forking.scripted()
    runs, _ = await service_forking.service_with_source(runtime)
    checkpoint = await service_forking.checkpoint_in(runs, 1, "classifier")
    return (
        runs,
        "fork-1",
        runtime.invoked,
        lambda: runs.fork("src", checkpoint, {}, new_run_id="fork-1"),
    )


@pytest.mark.parametrize(
    "prepare", [a_service_submit, a_service_resume, a_service_decision, a_service_fork]
)
async def test_a_service_loop_that_never_started_leaves_no_lease(tmp_path, prepare):
    runs, run_id, calls, start = await prepare(tmp_path)
    before = list(calls)
    real = runs.submitter.start_service
    held: list[float] = []
    loops: list[asyncio.Task[Any]] = []

    async def canceled_start(*args: Any, **kwargs: Any) -> Any:
        handle = await real(*args, **kwargs)
        held.append(lease_of(runs, run_id)[1])
        loops.append(runs.submitter.services[run_id])
        assert loops[0].cancel()
        return handle

    runs.submitter.start_service = canceled_start  # type: ignore[method-assign]
    await start()
    await asyncio.wait(loops, timeout=5)

    assert held[0] > 0.0 and loops[0].cancelled()
    assert lease_of(runs, run_id) == ("stopped", 0.0)
    assert calls == before
