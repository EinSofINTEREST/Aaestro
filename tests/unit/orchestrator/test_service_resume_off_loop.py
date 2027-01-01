"""service run 재개 준비의 저장소 호출은 이벤트 루프 밖에서 돈다 (#1262).

SQLite 저장소는 잠금을 기다리며 수 초까지 선다 — 루프에서 부르면 control plane 전체가 멈춘다.
스레드로 옮기면 취소가 끼어들 자리가 생기므로, 가져온 임대가 어느 자리의 실패 · 취소에서도
놓이는지 함께 본다. 구동을 띄우다 새던 슬롯과 종료 (`RunService.close` ·
`RunSubmitter.stop_services`) 가 남기던 구동도 본다.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from structlog.testing import capture_logs

from aaestro.core.errors import AaestroError, ErrorCode
from aaestro.core.topology import GraphMode
from aaestro.orchestrator import submit as submit_module
from aaestro.orchestrator.run import RunStatus, ServiceRunner
from aaestro.orchestrator.runs import RunService
from aaestro.orchestrator.submit import RunSubmitter
from tests.fixtures.topologies import make_mission, make_service
from tests.fixtures.waiting import reached, spin, until
from tests.unit.orchestrator import test_approval_gate as mission
from tests.unit.orchestrator import test_service_approval as service
from tests.unit.orchestrator.test_runs_store_off_loop import Held, cancel_while_held, store_down
from tests.unit.orchestrator.test_unstarted_lease import (
    a_service_decision,
    a_service_resume,
    a_service_submit,
    lease_of,
)

BEAT_LIMIT_S = 5.0
"""막힌 저장소 대역이 heartbeat 를 기다리는 상한 — 루프에서 불리면 이만큼 서고 실패로 남는다."""


class Beaten:
    """감싼 호출이 서 있는 동안 루프의 다른 코루틴이 도는지 적는다."""

    def __init__(self, real: Any, beats: list[tuple[str, bool]]) -> None:
        self.real, self.beats = real, beats
        self.loop = asyncio.get_running_loop()

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        async def heartbeat() -> None:
            return None

        beat = asyncio.run_coroutine_threadsafe(heartbeat(), self.loop)
        try:
            beat.result(BEAT_LIMIT_S)
            progressed = True
        except TimeoutError:
            progressed = False
        self.beats.append((self.real.__name__, progressed))
        return self.real(*args, **kwargs)


def stalled(runs: RunService) -> list[tuple[str, bool]]:
    beats: list[tuple[str, bool]] = []
    for name in ("get", "claim", "recorded", "let_go"):
        real = getattr(runs.submitter.manager, name)
        setattr(runs.submitter.manager, name, Beaten(real, beats))
    return beats


class Stuck(Held):
    """`Held` 와 같되 루프에서 불려도 오래 멈추지 않는다."""

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        self.entered.set()
        self.release.wait(5)
        return self.real(*args, **kwargs)


def broken_reads(monkeypatch: pytest.MonkeyPatch, failure: BaseException) -> None:
    """이어갈 지점의 checkpoint 읽기를 실패시킨다 — 임대를 가져온 뒤의 실패다."""

    async def broken(*_args: Any) -> Any:
        raise failure

    monkeypatch.setattr(submit_module, "_iteration_input", broken)
    monkeypatch.setattr(RunSubmitter, "_resume_point", broken)


# --- 이벤트 루프 밖 -------------------------------------------------------------------


async def test_the_loop_keeps_turning_while_a_resume_waits_for_the_store(tmp_path):
    runs, _, _, resume = await a_service_resume(tmp_path)
    beats = stalled(runs)

    await resume()
    await service.settle(runs)

    # 결정 대기로 남은 로컬 핸들이라 기록을 다시 읽고, 가져온 뒤에 한 번 더 읽는다
    assert beats[:4] == [("get", True), ("recorded", True), ("claim", True), ("recorded", True)]


@pytest.mark.parametrize("prepare", [a_service_resume, a_service_decision])
async def test_the_loop_keeps_turning_while_a_failed_start_lets_go_of_the_lease(
    tmp_path, monkeypatch, prepare
):
    runs, run_id, _, start = await prepare(tmp_path)
    beats = stalled(runs)
    broken_reads(monkeypatch, store_down())

    with pytest.raises(AaestroError, match="store down"):
        await start()

    assert {name for name, _ in beats} >= {"recorded", "let_go"}
    assert [name for name, progressed in beats if not progressed] == []
    assert lease_of(runs, run_id) == ("running", 0.0)


# --- 첫 노드 전에 배포를 남긴다 (#996) ------------------------------------------------------


@pytest.mark.parametrize("prepare", [a_service_submit, a_service_resume])
async def test_the_deployment_is_pinned_before_the_loop_takes_a_step(
    tmp_path, monkeypatch, prepare
):
    """구동 태스크를 만든 뒤 `_pin` 까지 양보하면 배포 없는 기록으로 노드가 돌 수 있다."""
    runs, _, _, start = await prepare(tmp_path)
    steps: list[str] = []
    run, pin = ServiceRunner.run, runs._pin  # noqa: SLF001

    async def stepping(*args: Any, **kwargs: Any) -> Any:
        steps.append("run")
        return await run(*args, **kwargs)

    def pinning(*args: Any, **kwargs: Any) -> None:
        # 태스크는 이미 떠 있다 — 아니면 아래 순서가 헛것을 본다
        steps.append(f"pin, {len(runs.submitter.services)} started")
        pin(*args, **kwargs)

    monkeypatch.setattr(ServiceRunner, "run", stepping)
    runs._pin = pinning  # type: ignore[method-assign]  # noqa: SLF001
    await start()
    await service.settle(runs)

    assert steps == ["pin, 1 started", "run"]


# --- 취소가 어디에 와도 임대는 놓인다 -----------------------------------------------------


async def resumable_right_away(runs: RunService, run_id: str) -> None:
    assert lease_of(runs, run_id) == ("running", 0.0)
    await runs.resume(run_id)
    await service.settle(runs)
    assert lease_of(runs, run_id)[0] == "waiting_human"


async def test_a_resume_canceled_while_claiming_lets_go_of_the_lease(tmp_path):
    runs, run_id, calls, resume = await a_service_resume(tmp_path)
    before = list(calls)
    held = Stuck(runs.store.claim)
    runs.store.claim = held  # type: ignore[method-assign]

    await cancel_while_held(held, resume())

    assert calls == before and not runs.submitter.services
    await resumable_right_away(runs, run_id)


@pytest.mark.parametrize("fails", [False, True])
async def test_a_resume_canceled_while_reading_after_the_claim_lets_go(tmp_path, fails):
    runs, run_id, _, resume = await a_service_resume(tmp_path)
    manager, failure = runs.submitter.manager, store_down()
    claim, recorded = manager.claim, manager.recorded

    def reread(read_id: str) -> Any:
        if fails:
            raise failure
        return recorded(read_id)

    held = Stuck(reread)

    def claimed(claimed_id: str) -> float | None:
        lease_until = claim(claimed_id)
        manager.recorded = held  # type: ignore[method-assign]
        return lease_until

    manager.claim = claimed  # type: ignore[method-assign]
    canceled = await cancel_while_held(held, resume())

    assert canceled.__cause__ is (failure if fails else None)
    manager.claim, manager.recorded = claim, recorded  # type: ignore[method-assign]
    await resumable_right_away(runs, run_id)


@pytest.mark.parametrize("prepare", [a_service_resume, a_service_decision])
async def test_a_cancel_while_letting_go_is_raised_once_the_lease_is_free(
    tmp_path, monkeypatch, prepare
):
    runs, run_id, _, start = await prepare(tmp_path)
    failure = store_down()
    held = Stuck(runs.store.release)
    runs.store.release = held  # type: ignore[method-assign]
    with monkeypatch.context() as patched:
        broken_reads(patched, failure)
        canceled = await cancel_while_held(held, start())

    assert canceled.__cause__ is failure
    await resumable_right_away(runs, run_id)


async def test_a_second_cancel_while_letting_go_keeps_the_first_one(tmp_path, monkeypatch):
    runs, run_id, _, resume = await a_service_resume(tmp_path)
    reading = asyncio.Event()
    held = Stuck(runs.store.release)
    runs.store.release = held  # type: ignore[method-assign]

    async def endless(*_args: Any) -> Any:
        reading.set()
        await asyncio.Event().wait()

    with monkeypatch.context() as patched:
        patched.setattr(RunSubmitter, "_resume_point", endless)
        resuming = asyncio.ensure_future(resume())
        await reached(reading, resuming)
        resuming.cancel()
        canceled = await cancel_while_held(held, resuming)

    assert canceled.__cause__ is None
    await resumable_right_away(runs, run_id)


async def test_a_decision_canceled_while_reading_the_record_lets_go_of_the_lease(tmp_path):
    runs, run_id, calls, decide = await a_service_decision(tmp_path)
    before, manager = list(calls), runs.submitter.manager
    recorded = manager.recorded
    held = Stuck(recorded)
    manager.recorded = held  # type: ignore[method-assign]
    deciding = asyncio.ensure_future(decide())
    try:
        await until(held.entered.is_set)
        deciding.cancel()
        with pytest.raises(asyncio.CancelledError):  # 읽기는 버려도 된다 — 끝나기를 기다리지 않는다
            await asyncio.wait_for(asyncio.shield(deciding), timeout=5)
    finally:
        held.release.set()

    manager.recorded = recorded  # type: ignore[method-assign]
    assert calls == before
    await resumable_right_away(runs, run_id)


@pytest.mark.parametrize("prepare", [a_service_resume, a_service_decision])
async def test_a_failed_release_does_not_hide_why_the_start_failed(tmp_path, monkeypatch, prepare):
    runs, run_id, _, start = await prepare(tmp_path)
    failure = store_down()
    broken_reads(monkeypatch, failure)

    def broken_release(*_args: Any) -> None:
        raise RuntimeError("release broke")

    runs.store.release = broken_release  # type: ignore[method-assign]
    with capture_logs() as logs, pytest.raises(AaestroError) as caught:
        await start()

    assert caught.value is failure
    [warned] = [e for e in logs if e["event"] == "claimed run lease not released"]
    assert (warned["run_id"], warned["exception_type"]) == (run_id, "RuntimeError")


# --- 그래프를 만들다 실패한 구동 (A) --------------------------------------------------------

MISSING = "aaestro.graphs.conditions:no_such_condition"
"""배포 검증 뒤에 사라진 조건 함수 — 그래프를 만들 때에야 드러난다."""


async def test_a_service_whose_graph_cannot_be_built_takes_no_slot(tmp_path):
    topology = make_service(
        edges=[
            {"from": "START", "to": "watcher"},
            {"from": "watcher", "to": "notifier", "condition": MISSING},
            {"from": "watcher", "to": "END"},
            {"from": "notifier", "to": "END"},
        ]
    )
    runs = service.process(
        str(tmp_path / "runs.db"), service.FeedRuntime(), service.metrics(), topology=topology
    )

    with pytest.raises(AaestroError) as caught:
        await runs.submit("dep-1", {"feeds": ["f"]}, run_id="svc-1")

    assert caught.value.code == ErrorCode.GRAPH_001
    assert runs.submitter.manager.active(GraphMode.SERVICE) == 0
    assert runs.store.get("svc-1") is None


async def test_a_mission_whose_graph_cannot_be_built_fails_and_frees_its_slot(tmp_path):
    topology = make_mission(
        edges=[
            {"from": "START", "to": "planner"},
            {"from": "planner", "to": "researcher", "condition": MISSING},
            {"from": "planner", "to": "END"},
            {"from": "researcher", "to": "END"},
        ]
    )
    runs = mission.process(str(tmp_path / "runs.db"), mission.durable_saver(), topology)

    await runs.submit("dep-1", {"query": "q"}, run_id="r-1")
    # 구동기는 이미 끝나 빠졌을 수 있다. 예외는 아래의 기록 · 결과 단언이 본다
    drivers = list(runs.drivers.values())
    await asyncio.wait_for(asyncio.gather(*drivers, return_exceptions=True), timeout=5)

    assert runs.submitter.manager.active(GraphMode.MISSION) == 0
    result = runs.result_of("r-1")
    assert result is not None and result.status is RunStatus.FAILED
    assert result.error is not None and result.error.code == ErrorCode.GRAPH_001
    record = runs.store.get("r-1")
    assert (record.status, record.lease_until) == ("failed", 0.0)
    assert record.error_code == ErrorCode.GRAPH_001


# --- 종료 중 새로 뜬 구동기 (B) -------------------------------------------------------------


@pytest.mark.parametrize("interrupted", [False, True])
async def test_close_stops_a_driver_submitted_by_an_ending_run(tmp_path, interrupted):
    """종료 훅이 다음 run 을 내던 중에 닫으면, 미룬 취소는 새 드라이버가 뜬 뒤에 온다."""
    runs = mission.process(
        str(tmp_path / "runs.db"), mission.durable_saver(), mission.gated_mission(gated=False)
    )
    tasks: list[asyncio.Task[Any]] = []
    real, announce = runs._drive, runs._announce  # noqa: SLF001

    def drive(run_id: str, *args: Any, **kwargs: Any) -> None:
        real(run_id, *args, **kwargs)
        tasks.append(runs.drivers[run_id])

    runs._drive = drive  # type: ignore[method-assign]  # noqa: SLF001
    held = Stuck(announce)

    async def submit_next(run_id: str) -> None:
        if run_id == "r-1":
            runs._announce = held  # type: ignore[method-assign]  # noqa: SLF001
            await runs.submit("dep-1", {"query": "q"}, run_id="r-2")

    runs.on_run_ended = submit_next
    alive: list[list[str]] = []
    runs._resources.callback(  # noqa: SLF001
        lambda: alive.append([task.get_name() for task in tasks if not task.done()])
    )
    await runs.submit("dep-1", {"query": "q"}, run_id="r-1")
    await until(held.entered.is_set)
    closing = asyncio.ensure_future(runs.close())
    await spin(3)
    if interrupted:
        closing.cancel()
        await spin(3)
    held.release.set()
    if interrupted:
        with pytest.raises(asyncio.CancelledError):
            await closing
    else:
        await closing

    assert [task.get_name() for task in tasks] == ["r-1", "r-2"]
    assert alive == [[]]  # checkpointer 가 닫힐 때 도는 드라이버가 없다
    assert runs.store.get("r-2").lease_until == 0.0


# --- service 정지 (C) -----------------------------------------------------------------


class Gate(service.FeedRuntime):
    """노드 호출이 ``opened`` 까지 선다."""

    def __init__(self) -> None:
        super().__init__()
        self.opened = asyncio.Event()

    async def invoke(self, node: Any, task: Any) -> Any:
        self.calls.append(node.id)
        await self.opened.wait()
        return await super().invoke(node, task)


async def two_services(**first: Any) -> tuple[RunSubmitter, Gate, list[asyncio.Task[Any]]]:
    runtime = Gate()
    submitter = RunSubmitter(runtime=runtime)
    await submitter.start_service(make_service(), {"feeds": []}, run_id="svc-a", **first)
    await submitter.start_service(make_service(), {"feeds": []}, run_id="svc-b")
    tasks = list(submitter.services.values())
    await until(lambda: len(runtime.calls) == 2)
    return submitter, runtime, tasks


async def test_stop_services_asks_every_service_before_waiting_for_any():
    submitter, runtime, tasks = await two_services()
    stopping = asyncio.ensure_future(submitter.stop_services())
    await spin(3)
    try:
        assert [handle.drain_requested for handle in submitter.manager.runs.values()] == [True] * 2
    finally:
        runtime.opened.set()
        await stopping
    assert all(task.done() for task in tasks)


async def test_a_canceled_service_does_not_leave_the_others_running():
    submitter, runtime, tasks = await two_services()
    tasks[0].cancel()
    runtime.opened.set()

    await submitter.stop_services()

    assert tasks[0].cancelled()
    assert tasks[1].done() and submitter.services == {}


async def test_a_failing_service_does_not_leave_the_others_running():
    async def crash(_delay: float) -> None:
        raise RuntimeError("idle wait broke")

    submitter, runtime, tasks = await two_services(is_idle=lambda _state: True, sleep=crash)
    stopping = asyncio.ensure_future(submitter.stop_services())
    await spin(3)
    submitter.manager.runs["svc-a"]._drain = False  # noqa: SLF001 — idle 대기까지 가게 한다
    with capture_logs() as logs:
        runtime.opened.set()
        await stopping

    assert isinstance(tasks[0].exception(), RuntimeError)
    assert tasks[1].done() and submitter.services == {}
    assert [e["run_id"] for e in logs if e["event"] == "service run loop failed"] == ["svc-a"]


async def test_a_canceled_stop_takes_every_service_down_with_it():
    submitter, _, tasks = await two_services()
    stopping = asyncio.ensure_future(submitter.stop_services())
    await spin(3)
    stopping.cancel()
    with pytest.raises(asyncio.CancelledError):
        await stopping

    assert [task.cancelled() for task in tasks] == [True, True]


async def test_stop_services_also_stops_one_that_started_while_it_waited():
    submitter, runtime, _ = await two_services()
    stopping = asyncio.ensure_future(submitter.stop_services())
    await spin(3)
    await submitter.start_service(make_service(), {"feeds": []}, run_id="svc-late")
    late = submitter.services["svc-late"]
    runtime.opened.set()
    await stopping

    assert late.done() and submitter.services == {}
