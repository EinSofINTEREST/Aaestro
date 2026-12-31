"""run 서비스의 run 저장소 호출은 이벤트 루프 밖에서 돈다 (#996).

SQLite 저장소는 잠금을 기다리며 수 초까지 설 수 있다 — 루프에서 부르면 그동안 control plane 의
다른 요청과 run 임대 갱신이 선다. 여기서는 `RunService` (runs.py) 가 루프 스레드에서 **직접** 부른
저장소 메서드를 모아 경로마다 비어 있는지 본다. submitter 가 부르는 것은 이 범위 밖이라 세지 않는다.
"""

from __future__ import annotations

import asyncio
import sys
import threading
from collections.abc import Awaitable, Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from structlog.testing import capture_logs

from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.orchestrator import run as run_module
from aaestro.orchestrator import runs as runs_module
from aaestro.orchestrator import submit as submit_module
from aaestro.orchestrator.runs import RunService
from tests.fixtures.keys import RESEARCH_PIPELINE
from tests.fixtures.waiting import spin, until
from tests.unit.orchestrator import test_approval_gate as mission
from tests.unit.orchestrator import test_run_fork as forking
from tests.unit.orchestrator import test_service_approval as service
from tests.unit.orchestrator import test_service_skip_iteration as skipping
from tests.unit.orchestrator.test_approval_timeout import (
    TIMEOUT_S,
    Clock,
    deadline_of,
    parked_mission,
    timeouts,
    use_clock,
)

GUARDED = ("get", "create", "upsert", "reopen", "decide", "request_drain", "waiting", "inherited")
RUNS_FILE = Path(runs_module.__file__).resolve()


def guard(runs: RunService) -> list[str]:
    """runs.py 가 루프 스레드에서 직접 부른 저장소 메서드 (``부른 함수:메서드``) 를 모은다."""
    loop_thread = threading.get_ident()  # pytest-asyncio 는 테스트 스레드에서 루프를 돌린다
    on_loop: list[str] = []
    store = runs.store
    for name in GUARDED:
        real = getattr(store, name)

        def guarded(*args, _real=real, _name=name, **kwargs):
            caller = sys._getframe(1).f_code  # noqa: SLF001 — 부른 쪽이 runs.py 인지 가른다
            if threading.get_ident() == loop_thread and Path(caller.co_filename) == RUNS_FILE:
                on_loop.append(f"{caller.co_name}:{_name}")
            return _real(*args, **kwargs)

        setattr(store, name, guarded)
    return on_loop


async def test_the_guard_sees_a_call_from_runs_on_the_loop(tmp_path):
    """대역 자체의 확인 — runs.py 의 동기 조회를 루프에서 부르면 잡힌다 (아래가 헛돌지 않게)."""
    runs, _, run_id = await mission.parked(tmp_path)
    on_loop = guard(runs)

    runs._known(run_id)  # noqa: SLF001

    assert on_loop == ["_known:get"]


async def test_submit_gate_and_decide_call_the_store_off_the_loop(tmp_path):
    runs = mission.process(
        str(tmp_path / "runs.db"), mission.durable_saver(), mission.gated_mission()
    )
    on_loop = guard(runs)

    record = await runs.submit("dep-1", {"query": "q"})
    await mission.settle(runs)
    gate_id = runs.store.get(record.run_id).gate.gate_id
    await runs.gate_values(record.run_id)
    await runs.decide(record.run_id, gate_id, "approve", by="alice")
    await mission.settle(runs)

    assert runs.store.get(record.run_id).status == "completed"
    assert on_loop == []


async def test_drain_and_resume_call_the_store_off_the_loop(tmp_path):
    runs, _, run_id = await mission.parked(tmp_path)
    on_loop = guard(runs)

    assert (await runs.drain(run_id)).status == "stopped"
    resumed = await runs.resume(run_id)
    await mission.settle(runs)

    # 응답은 기록을 다시 읽은 것이라 구동이 그새 게이트에 닿았으면 대기 중이다
    assert resumed.status in {"running", "waiting_human"}
    assert on_loop == []


async def test_expired_gates_are_read_and_closed_off_the_loop(tmp_path):
    runs, run_id = await parked_mission(tmp_path, mission.metrics(), approval_timeout_s=TIMEOUT_S)
    use_clock(runs, Clock(deadline_of(runs, run_id)))
    on_loop = guard(runs)

    assert await runs.expire_gates() == 1

    assert runs.store.get(run_id).status == "stopped"
    assert on_loop == []


async def test_checkpoints_and_fork_call_the_store_off_the_loop():
    runs = forking.service_of(forking.three_node_mission(), forking.scripted())
    await forking.finished_source(runs)
    on_loop = guard(runs)

    checkpoint = await forking.checkpoint_before(runs, "researcher")
    forked = await runs.fork("src", checkpoint, {}, new_run_id="fork-1", inherit_run_memory=True)
    await forking.settle(runs)

    assert forked.run_id == "fork-1"
    assert runs.store.get("fork-1").status == "completed"
    assert on_loop == []


# --- 쓰기와 구동 사이의 취소 창 (#996) -------------------------------------------
# 쓰기 스레드가 도는 사이 요청이 끊겨도 기록을 쓴 쪽이 구동을 띄운 뒤에 끊긴다 — 아니면 구동기 없는
# running 기록이 임대를 쥔 채 남는다.


class Held:
    """감싼 쓰기가 ``release`` 까지 스레드에서 선다."""

    def __init__(self, real: Callable[..., Any]) -> None:
        self.real = real
        self.entered, self.release = threading.Event(), threading.Event()

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        self.entered.set()
        self.release.wait(30)
        return self.real(*args, **kwargs)


async def cancel_while_held(held: Held, call: Awaitable[Any]) -> asyncio.CancelledError:
    running = asyncio.ensure_future(call)
    try:
        await until(held.entered.is_set)
        running.cancel()
        await spin(5)
        assert not running.done(), "쓰기가 끝나기 전에 취소가 올라왔다"
    finally:
        held.release.set()  # 단언이 실패해도 막힌 worker 를 30초 붙잡지 않는다
    with pytest.raises(asyncio.CancelledError) as caught:
        await running
    return caught.value


def ungated(tmp_path) -> RunService:
    return mission.process(
        str(tmp_path / "runs.db"), mission.durable_saver(), mission.gated_mission(gated=False)
    )


async def test_a_submit_canceled_while_announcing_still_drives_the_run(tmp_path):
    runs = ungated(tmp_path)
    held = Held(runs._announce)  # noqa: SLF001
    runs._announce = held  # type: ignore[method-assign]  # noqa: SLF001

    await cancel_while_held(held, runs.submit("dep-1", {"query": "q"}, run_id="r-1"))
    await mission.settle(runs)

    assert runs.store.get("r-1").status == "completed"


async def test_a_resume_canceled_while_reopening_still_drives_the_run(tmp_path):
    runs = ungated(tmp_path)
    await runs.submit("dep-1", {"query": "q"}, run_id="r-1")
    await mission.settle(runs)
    held = Held(runs.store.reopen)
    runs.store.reopen = held  # type: ignore[method-assign]

    await cancel_while_held(held, runs.resume("r-1"))
    await mission.settle(runs)

    assert runs.store.get("r-1").status == "completed"


async def test_a_decision_canceled_while_recorded_still_resumes_the_run(tmp_path):
    runs, _, run_id = await mission.parked(tmp_path)
    gate_id = runs.store.get(run_id).gate.gate_id
    held = Held(runs.store.decide)
    runs.store.decide = held  # type: ignore[method-assign]

    await cancel_while_held(held, runs.decide(run_id, gate_id, "approve", by="alice"))
    await mission.settle(runs)

    assert runs.store.get(run_id).status == "completed"


async def test_a_fork_canceled_while_announcing_closes_its_record():
    runs = forking.service_of(forking.three_node_mission(), forking.scripted())
    await forking.finished_source(runs)
    checkpoint = await forking.checkpoint_before(runs, "researcher")
    held = Held(runs._announce)  # noqa: SLF001
    runs._announce = held  # type: ignore[method-assign]  # noqa: SLF001

    await cancel_while_held(held, runs.fork("src", checkpoint, {}, new_run_id="fork-1"))

    assert runs.store.get("fork-1").status == "failed"


def reservations_of(runs: RunService) -> list[Any]:
    """결정이 잡은 슬롯 예약을 모은다 — 언제 놓였는지 본다."""
    taken: list[Any] = []
    manager = runs.submitter.manager
    real = manager.reserve

    def reserve(topology: Any) -> Any:
        taken.append(real(topology))
        return taken[-1]

    manager.reserve = reserve  # type: ignore[method-assign]
    return taken


async def test_a_canceled_mission_decision_leaves_the_slot_to_the_driver(tmp_path):
    """구동기가 넘겨받기 전에 예약을 놓으면 그 사이 다른 결정 · 제출이 슬롯을 가져간다."""
    runs, _, run_id = await mission.parked(tmp_path)
    gate_id = runs.store.get(run_id).gate.gate_id
    taken = reservations_of(runs)
    held = Held(runs.store.decide)
    runs.store.decide = held  # type: ignore[method-assign]

    await cancel_while_held(held, runs.decide(run_id, gate_id, "approve", by="alice"))

    assert [reservation.held for reservation in taken] == [True]
    await mission.settle(runs)
    assert runs.store.get(run_id).status == "completed"


async def test_a_canceled_service_decision_still_continues_the_iteration(tmp_path):
    """삼킨 취소가 태스크에 남으면 이어가기의 임대 확인 (`stop_holder`) 이 시작 전에 멈춘다."""
    runtime = service.FeedRuntime()
    runs, run_id = await service.parked(tmp_path, runtime, service.metrics())
    gate_id = runs.store.get(run_id).gate.gate_id
    taken = reservations_of(runs)
    held = Held(runs.store.decide)
    runs.store.decide = held  # type: ignore[method-assign]

    await cancel_while_held(held, runs.decide(run_id, gate_id, "approve", by="alice"))
    await service.settle(runs)

    assert runtime.calls == ["watcher", "notifier", "watcher"]
    assert runs.store.get(run_id).gate.gate_id != gate_id
    assert [reservation.held for reservation in taken] == [False]


def hold(runs: RunService, write: str) -> Held:
    """결정 쓰기 (``decide``) 나 배포 채우기 (``_pin``) 를 스레드에서 세운다."""
    target = runs.store if write == "decide" else runs
    held = Held(getattr(target, write))
    setattr(target, write, held)
    return held


def settling(runs: RunService, run_id: str, act: str) -> Awaitable[Any]:
    """대기 중인 게이트를 닫는 두 길 — 만료 훑기와 사람의 결정."""
    if act == "expiry":
        return runs.expire_gates()
    return runs.decide(run_id, runs.store.get(run_id).gate.gate_id, act, by="alice")


@pytest.mark.parametrize("act", ["reject", "expiry"])
async def test_a_canceled_skip_still_starts_the_next_iteration(tmp_path, monkeypatch, act):
    async def no_wait(_delay: float) -> None:
        return None

    monkeypatch.setattr(run_module, "_no_sleep", no_wait)  # 건너뛰기의 backoff 를 기다리지 않는다
    runtime = service.FeedRuntime()
    runs, run_id = await skipping.expired(tmp_path, runtime, service.metrics())
    taken = reservations_of(runs)

    await cancel_while_held(hold(runs, "decide"), settling(runs, run_id, act))
    await service.settle(runs)

    record = runs.store.get(run_id)
    assert (record.status, record.iteration) == ("waiting_human", 1)
    assert runtime.calls == ["watcher", "watcher"]
    assert [reservation.held for reservation in taken] == [False]


# 결정이 기록된 뒤 이어가기가 실패해도 그 앞에서 미룬 취소는 올라온다 (#1250) — 잃으면 sweeper 가
# 실패를 삼키고 다음 주기로 가 종료가 끝나지 않는다.


def not_started(logs: list[Any]) -> list[tuple[str, Exception]]:
    event = "approval gate expired, next iteration not started"
    return [(e["error_code"], e["exc_info"]) for e in logs if e["event"] == event]


@pytest.mark.parametrize("typed", [True, False])
@pytest.mark.parametrize("write", ["decide", "_pin"])
@pytest.mark.parametrize("act", ["approve", "expiry"])
async def test_a_deferred_cancel_survives_a_failed_continuation(
    tmp_path, monkeypatch, act, write, typed
):
    # 이 service 기록에는 배포가 없다 — 이어가기 앞에서 `_pin` 도 돈다
    runs, run_id = await skipping.expired(tmp_path, service.FeedRuntime(), service.metrics())
    taken = reservations_of(runs)
    failure = (
        AaestroError(category=ErrorCategory.STORAGE, code=ErrorCode.STOR_002, message="gone")
        if typed
        else RuntimeError("continuation failed")
    )

    async def broken(*_args: Any) -> Any:
        raise failure

    monkeypatch.setattr(submit_module, "_iteration_input", broken)
    with capture_logs() as logs:
        canceled = await cancel_while_held(hold(runs, write), settling(runs, run_id, act))

    assert canceled.__cause__ is failure
    assert [reservation.held for reservation in taken] == [False]
    record = runs.store.get(run_id)
    assert (record.status, record.lease_until) == ("running", 0.0)
    code = ErrorCode.STOR_002 if typed else ErrorCode.INTERNAL_001
    assert not_started(logs) == ([(code, failure)] if act == "expiry" else [])


@pytest.mark.parametrize("write", ["decide", "_pin"])
@pytest.mark.parametrize("act", ["approve", "expiry"])
async def test_a_deferred_cancel_survives_a_failed_pin(tmp_path, act, write):
    runs, run_id = await skipping.expired(tmp_path, service.FeedRuntime(), service.metrics())
    taken = reservations_of(runs)
    failure = AaestroError(
        category=ErrorCategory.STORAGE, code=ErrorCode.STOR_003, message="store down"
    )

    def broken_pin(*_args: Any, **_kwargs: Any) -> None:
        raise failure

    runs._pin = broken_pin  # type: ignore[method-assign]  # noqa: SLF001
    with capture_logs() as logs:
        canceled = await cancel_while_held(hold(runs, write), settling(runs, run_id, act))

    assert canceled.__cause__ is failure
    assert [reservation.held for reservation in taken] == [False]
    assert not_started(logs) == ([(ErrorCode.STOR_003, failure)] if act == "expiry" else [])
    assert not_recorded(logs) == []  # 결정은 기록됐다


# 배포 채우기가 실패해도 결정이 가져온 임대를 놓는다 (#1254) — 쥔 채 남으면 구동기 없는 run 이 임대
# 만료까지 GRAPH_006 으로 재개되지 않는다.


def store_down() -> AaestroError:
    return AaestroError(
        category=ErrorCategory.STORAGE, code=ErrorCode.STOR_003, message="store down"
    )


async def pin_fails(runs: RunService, run_id: str, act: str, *, canceled: bool) -> None:
    """`_pin` 만 실패시켜 게이트를 닫고, 임대가 놓였는지 본 뒤 `_pin` 을 되돌린다."""
    real = runs._pin  # noqa: SLF001

    def broken_pin(*_args: Any, **_kwargs: Any) -> None:
        raise store_down()

    runs._pin = held = Held(broken_pin)  # type: ignore[method-assign]  # noqa: SLF001
    if canceled:
        await cancel_while_held(held, settling(runs, run_id, act))
    else:
        held.release.set()
        if act == "expiry":
            assert await runs.expire_gates() == 1
        else:
            with pytest.raises(AaestroError, match="store down"):
                await settling(runs, run_id, act)
    record = runs.store.get(run_id)
    assert (record.status, record.lease_until) == ("running", 0.0)
    runs._pin = real  # type: ignore[method-assign]  # noqa: SLF001


@pytest.mark.parametrize("canceled", [False, True])
@pytest.mark.parametrize("act", ["approve", "reject", "expiry"])
async def test_a_service_run_whose_pin_failed_resumes_right_away(
    tmp_path, monkeypatch, act, canceled
):
    async def no_wait(_delay: float) -> None:
        return None

    monkeypatch.setattr(run_module, "_no_sleep", no_wait)  # 건너뛰기의 backoff 를 기다리지 않는다
    runs, run_id = await skipping.expired(tmp_path, service.FeedRuntime(), service.metrics())

    await pin_fails(runs, run_id, act, canceled=canceled)
    await runs.resume(run_id)
    await service.settle(runs)

    # 승인은 같은 게이트를 다시 묻고, 건너뛴 결정은 다음 회차의 게이트에 닿는다
    record = runs.store.get(run_id)
    assert (record.status, record.iteration) == ("waiting_human", 0 if act == "approve" else 1)


@pytest.mark.parametrize("canceled", [False, True])
async def test_a_mission_run_whose_pin_failed_resumes_right_away(tmp_path, canceled):
    runs, _, run_id = await mission.parked(tmp_path)
    # 배포를 남기기 전의 기록 — 공개 쓰기는 배포를 지우지 못한다
    runs.store._conn.execute("UPDATE runs SET deployment_id = ''")  # noqa: SLF001

    await pin_fails(runs, run_id, "approve", canceled=canceled)
    await runs.resume(run_id)
    await mission.settle(runs)

    assert runs.store.get(run_id).status == "waiting_human"


@pytest.mark.parametrize("act", ["approve", "expiry"])
async def test_a_cancel_while_the_lease_is_released_is_not_lost(tmp_path, act):
    runs, run_id = await skipping.expired(tmp_path, service.FeedRuntime(), service.metrics())
    failure = store_down()

    def broken_pin(*_args: Any, **_kwargs: Any) -> None:
        raise failure

    runs._pin = broken_pin  # type: ignore[method-assign]  # noqa: SLF001
    held = Held(runs.store.release)
    runs.store.release = held  # type: ignore[method-assign]

    canceled = await cancel_while_held(held, settling(runs, run_id, act))

    assert canceled.__cause__ is failure
    assert runs.store.get(run_id).lease_until == 0.0


@pytest.mark.parametrize("canceled", [False, True])
async def test_a_failing_lease_release_does_not_hide_why_the_pin_failed(tmp_path, canceled):
    runs, run_id = await skipping.expired(tmp_path, service.FeedRuntime(), service.metrics())
    failure = store_down()

    def broken_pin(*_args: Any, **_kwargs: Any) -> None:
        raise failure

    def broken_release(*_args: Any) -> None:
        raise store_down()

    runs._pin = broken_pin  # type: ignore[method-assign]  # noqa: SLF001
    held = Held(broken_release)
    runs.store.release = held  # type: ignore[method-assign]
    deciding = settling(runs, run_id, "approve")

    if canceled:
        assert (await cancel_while_held(held, deciding)).__cause__ is failure
    else:
        held.release.set()
        with pytest.raises(AaestroError) as caught:
            await deciding
        assert caught.value is failure
    assert held.entered.is_set()


async def test_a_failed_pin_leaves_a_lease_taken_meanwhile_alone(tmp_path):
    """나중 시도가 가져간 임대를 놓으면 다른 프로세스가 같은 run 을 겹쳐 구동한다."""
    runs, run_id = await skipping.expired(tmp_path, service.FeedRuntime(), service.metrics())
    newer = 0.0

    def overtaken_pin(*_args: Any, **_kwargs: Any) -> None:
        nonlocal newer
        record = runs.store.get(run_id)
        newer = record.lease_until + 1
        assert runs.store.renew(run_id, record.owner, newer)
        raise store_down()

    runs._pin = overtaken_pin  # type: ignore[method-assign]  # noqa: SLF001
    with pytest.raises(AaestroError, match="store down"):
        await settling(runs, run_id, "approve")

    assert newer > 0.0
    assert runs.store.get(run_id).lease_until == newer


def not_recorded(logs: list[Any]) -> list[str]:
    event = "approval gate expiry not recorded"
    return [e["error_code"] for e in logs if e["event"] == event]


async def test_a_canceled_expiry_whose_write_failed_still_warns(tmp_path):
    """결정 쓰기의 실패가 취소의 원인으로만 올라오면 닫지 못한 게이트의 WARN 이 빠진다."""
    runs, run_id = await skipping.expired(tmp_path, service.FeedRuntime(), service.metrics())
    taken = reservations_of(runs)
    failure = store_down()

    def broken_decide(*_args: Any, **_kwargs: Any) -> bool:
        raise failure

    held = Held(broken_decide)
    runs.store.decide = held  # type: ignore[method-assign]
    with capture_logs() as logs:
        canceled = await cancel_while_held(held, runs.expire_gates())

    assert canceled.__cause__ is failure
    assert not_recorded(logs) == [ErrorCode.STOR_003]
    assert [reservation.held for reservation in taken] == [False]
    assert runs.store.get(run_id).status == "waiting_human"


async def test_a_second_cancel_waits_for_the_fork_record_to_close():
    runs = forking.service_of(forking.three_node_mission(), forking.scripted())
    await forking.finished_source(runs)
    checkpoint = await forking.checkpoint_before(runs, "researcher")
    announcing = Held(runs._announce)  # noqa: SLF001
    runs._announce = announcing  # type: ignore[method-assign]  # noqa: SLF001
    closing = Held(runs._fail)  # noqa: SLF001
    runs._fail = closing  # type: ignore[method-assign]  # noqa: SLF001

    running = asyncio.ensure_future(runs.fork("src", checkpoint, {}, new_run_id="fork-1"))
    try:
        await until(announcing.entered.is_set)
        running.cancel()
        announcing.release.set()
        await until(closing.entered.is_set)
        running.cancel()
        await spin(5)
        assert not running.done(), "기록을 닫기 전에 취소가 올라왔다"
    finally:
        announcing.release.set()
        closing.release.set()
    with pytest.raises(asyncio.CancelledError):
        await running

    assert runs.store.get("fork-1").status == "failed"
    assert "fork-1" not in runs.results


def drained_count(registry: Any) -> float | None:
    return registry.registry.get_sample_value(
        "aaestro_approval_decisions_total", {"graph": RESEARCH_PIPELINE, "verdict": "drained"}
    )


@pytest.mark.parametrize("write", ["request_drain", "decide"])
async def test_a_drain_canceled_mid_write_still_closes_the_waiting_gate(tmp_path, write):
    """대기 중인 run 에는 플래그를 읽을 구동기가 없다 — 끊겨도 게이트를 닫고 세고 나서 끊긴다."""
    registry = mission.metrics()
    runs, _, run_id = await mission.parked(tmp_path, metrics=registry)
    held = Held(getattr(runs.store, write))
    setattr(runs.store, write, held)

    await cancel_while_held(held, runs.drain(run_id))

    assert runs.store.get(run_id).status == "stopped"
    assert drained_count(registry) == 1.0


async def test_an_expiry_canceled_mid_write_still_counts_the_closed_gate(tmp_path):
    """닫기가 기록된 뒤 끊겨도 로컬 상태 · 메트릭을 맞추고 끊긴다 — 다음 훑기는 그 run 을
    고르지 않는다."""
    registry = mission.metrics()
    runs, run_id = await parked_mission(tmp_path, registry, approval_timeout_s=TIMEOUT_S)
    use_clock(runs, Clock(deadline_of(runs, run_id)))
    held = Held(runs.store.decide)
    runs.store.decide = held  # type: ignore[method-assign]

    await cancel_while_held(held, runs.expire_gates())

    assert runs.store.get(run_id).status == "stopped"
    assert timeouts(registry, RESEARCH_PIPELINE) == 1.0


async def test_close_waits_for_a_failure_write_in_flight(tmp_path):
    """종료가 드라이버를 끊어도 스레드의 failed 기록이 끝난 뒤에 끝난다 — 종료 뒤에 쓰지 않게."""
    runs = ungated(tmp_path)
    held = Held(runs._fail)  # noqa: SLF001
    runs._fail = held  # type: ignore[method-assign]  # noqa: SLF001

    async def failing() -> Any:
        raise ValueError("driver failed")

    runs._drive("bad", failing)  # noqa: SLF001
    closing = None
    try:
        await until(held.entered.is_set)
        closing = asyncio.ensure_future(runs.close())
        await spin(5)
        assert not closing.done(), "실패 기록이 끝나기 전에 종료가 끝났다"
    finally:
        held.release.set()
    await closing


async def test_a_decision_whose_pin_fails_still_reports_the_recorded_decision(tmp_path):
    """옛 기록 (배포 없음) 의 결정이 기록된 뒤 배포 채우기가 실패해도 감사 로그 · 메트릭은 남는다 —
    게이트는 이미 닫혀 다시 결정해도 되살릴 수 없다."""
    registry = mission.metrics()
    runs, _, run_id = await mission.parked(tmp_path, metrics=registry)
    gate_id = runs.store.get(run_id).gate.gate_id
    real_get = runs.store.get

    def legacy_get(wanted: str) -> Any:
        found = real_get(wanted)
        return None if found is None else replace(found, deployment_id="")

    runs.store.get = legacy_get  # type: ignore[method-assign]

    def broken_pin(*_args: Any, **_kwargs: Any) -> None:
        raise AaestroError(
            category=ErrorCategory.STORAGE, code=ErrorCode.STOR_003, message="store down"
        )

    runs._pin = broken_pin  # type: ignore[method-assign]  # noqa: SLF001

    with pytest.raises(AaestroError):
        await runs.decide(run_id, gate_id, "approve", by="alice")

    assert (
        registry.registry.get_sample_value(
            "aaestro_approval_decisions_total", {"graph": RESEARCH_PIPELINE, "verdict": "approve"}
        )
        == 1.0
    )


# --- 닫기를 쓴 뒤 로컬 상태를 맞추기 전에 run 이 다시 대기한다 (#996 리뷰) ----------------


class ClosesThenHolds(Held):
    """감싼 닫기는 먼저 쓰고 (`decide` 가 이긴다) 그 뒤 ``release`` 까지 스레드에서 선다."""

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        written = self.real(*args, **kwargs)
        self.entered.set()
        self.release.wait(30)
        return written


async def close_while_parked_again(runs: RunService, run_id: str, close: Awaitable[Any]) -> None:
    """닫기가 기록된 뒤 · 로컬 상태를 맞추기 전에 같은 프로세스의 재개가 run 을 다시 세운다."""
    held = ClosesThenHolds(runs.store.decide)
    runs.store.decide = held  # type: ignore[method-assign]
    closing = asyncio.ensure_future(close)
    try:
        await until(held.entered.is_set)
        runs.store.decide = held.real  # type: ignore[method-assign]
        await runs.resume(run_id)
        await mission.settle(runs)
        assert runs.store.get(run_id).status == "waiting_human"
    finally:
        held.release.set()
    await closing


def waiting_locally(runs: RunService, run_id: str) -> list[str]:
    local = runs.submitter.manager.runs.get(run_id)
    return [
        str(status)
        for status in (None if local is None else local.status, runs.results[run_id].status)
        if status is not None
    ]


async def test_a_late_drain_close_leaves_the_next_wait_of_the_run_alone(tmp_path):
    runs, _, run_id = await mission.parked(tmp_path)

    await close_while_parked_again(runs, run_id, runs.drain(run_id))

    assert set(waiting_locally(runs, run_id)) == {"waiting_human"}


async def test_a_late_expiry_close_leaves_the_next_wait_of_the_run_alone(tmp_path):
    runs, run_id = await parked_mission(tmp_path, mission.metrics(), approval_timeout_s=TIMEOUT_S)
    use_clock(runs, Clock(deadline_of(runs, run_id)))

    await close_while_parked_again(runs, run_id, runs.expire_gates())

    assert set(waiting_locally(runs, run_id)) == {"waiting_human"}


class ReleasesThenHolds:
    """`_handover` 대역 — ``armed`` 뒤 처음 놓을 때 놓고 나서 ``release`` 까지 스레드에서 선다."""

    def __init__(self) -> None:
        self.inner = threading.Lock()
        self.armed, self.entered = threading.Event(), threading.Event()
        self.release = threading.Event()

    def __enter__(self) -> None:
        self.inner.acquire()

    def __exit__(self, *_exc: object) -> None:
        self.inner.release()
        if self.armed.is_set() and not self.entered.is_set():
            self.entered.set()
            self.release.wait(30)


async def test_a_late_reject_close_leaves_the_next_wait_of_the_run_alone(tmp_path):
    """반려는 기록을 `_handover` 안에서 쓴다 — 락을 놓은 뒤 · 로컬 상태를 맞추기 전이 창이다."""
    runs, _, run_id = await mission.parked(tmp_path)
    gate_id = runs.store.get(run_id).gate.gate_id
    lock = runs._handover = ReleasesThenHolds()  # type: ignore[assignment]  # noqa: SLF001
    real_decide = runs.store.decide

    def decide(*args: Any, **kwargs: Any) -> bool:
        won = real_decide(*args, **kwargs)
        lock.armed.set()
        return won

    runs.store.decide = decide  # type: ignore[method-assign]
    closing = asyncio.ensure_future(runs.decide(run_id, gate_id, "reject", by="alice"))
    try:
        await until(lock.entered.is_set)
        await runs.resume(run_id)
        await mission.settle(runs)
        assert runs.store.get(run_id).status == "waiting_human"
    finally:
        lock.release.set()
    await closing

    assert set(waiting_locally(runs, run_id)) == {"waiting_human"}
