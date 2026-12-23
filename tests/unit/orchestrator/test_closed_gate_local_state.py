"""프레임워크가 닫은 게이트의 로컬 핸들 · 결과가 저장소 기록을 따른다 (#1052)."""

from __future__ import annotations

import asyncio
import sqlite3

import pytest

from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.orchestrator.run import RunStatus
from aaestro.orchestrator.runs import RunService
from tests.fixtures.keys import FEED_MONITOR, RESEARCH_PIPELINE
from tests.fixtures.topologies import make_service
from tests.unit.orchestrator import test_approval_gate as mission
from tests.unit.orchestrator import test_approval_timeout as timeout
from tests.unit.orchestrator import test_service_approval as service

STOPPED = RunStatus.STOPPED


def sample(registry, name: str, **labels: str) -> float | None:
    return registry.registry.get_sample_value(name, labels)


def assert_stopped(runs: RunService, run_id: str) -> None:
    assert runs.submitter.manager.get(run_id).status is STOPPED
    result = runs.result_of(run_id)
    assert result is None or result.status is STOPPED


async def test_mission_drain_updates_the_local_handle_and_result(tmp_path):
    runs, _, run_id = await mission.parked(tmp_path)
    assert runs.result_of(run_id).status is RunStatus.WAITING_HUMAN

    await runs.drain(run_id)

    assert_stopped(runs, run_id)
    assert runs.result_of(run_id).status is STOPPED


async def test_service_drain_updates_the_local_handle(tmp_path):
    runs, run_id = await service.parked(tmp_path, service.FeedRuntime(), mission.metrics())
    assert runs.submitter.manager.runs[run_id].status is RunStatus.WAITING_HUMAN

    await runs.drain(run_id)

    assert_stopped(runs, run_id)


async def test_mission_expiry_updates_the_local_handle_and_result(tmp_path):
    runs, run_id = await timeout.parked_mission(
        tmp_path, mission.metrics(), approval_timeout_s=timeout.TIMEOUT_S
    )
    timeout.use_clock(runs, timeout.Clock(timeout.deadline_of(runs, run_id)))

    assert await runs.expire_gates() == 1

    assert_stopped(runs, run_id)
    assert runs.result_of(run_id).status is STOPPED


async def test_service_expiry_updates_the_local_handle(tmp_path):
    runs, run_id = await service.parked(
        tmp_path, service.FeedRuntime(), mission.metrics(), topology=timeout.timed_service()
    )
    timeout.use_clock(runs, timeout.Clock(timeout.deadline_of(runs, run_id)))

    assert await runs.expire_gates() == 1

    assert_stopped(runs, run_id)


async def test_a_gate_closed_by_another_control_plane_is_read_from_the_record(tmp_path):
    runs, _, run_id = await mission.parked(tmp_path)
    other = mission.process(
        str(tmp_path / "runs.db"), mission.durable_saver(), mission.gated_mission()
    )
    await other.drain(run_id)  # 이 프로세스의 닫기 경로를 거치지 않는다

    assert runs.submitter.manager.runs[run_id].status is RunStatus.WAITING_HUMAN
    assert runs.submitter.manager.get(run_id).status is STOPPED
    assert runs.result_of(run_id).status is STOPPED


def local_state(runs: RunService, run_id: str) -> tuple[RunStatus, RunStatus | None]:
    """조회 (`get` · `result_of`) 를 거치지 않고 로컬 핸들과 결과를 직접 본다."""
    result = runs.results.get(run_id)
    return runs.submitter.manager.runs[run_id].status, result.status if result else None


async def test_drain_settles_local_state_without_any_lookup(tmp_path):
    runs, _, run_id = await mission.parked(tmp_path)

    await runs.drain(run_id)

    assert local_state(runs, run_id) == (STOPPED, STOPPED)


async def test_expiry_settles_local_state_without_any_lookup(tmp_path):
    runs, run_id = await timeout.parked_mission(
        tmp_path, mission.metrics(), approval_timeout_s=timeout.TIMEOUT_S
    )
    timeout.use_clock(runs, timeout.Clock(timeout.deadline_of(runs, run_id)))

    assert await runs.expire_gates() == 1

    assert local_state(runs, run_id) == (STOPPED, STOPPED)


async def test_service_expiry_settles_the_handle_without_any_lookup(tmp_path):
    runs, run_id = await service.parked(
        tmp_path, service.FeedRuntime(), mission.metrics(), topology=timeout.timed_service()
    )
    timeout.use_clock(runs, timeout.Clock(timeout.deadline_of(runs, run_id)))

    assert await runs.expire_gates() == 1

    assert runs.submitter.manager.runs[run_id].status is STOPPED


async def test_closing_does_not_depend_on_rereading_the_record(tmp_path, monkeypatch):
    runs, run_id = await timeout.parked_mission(
        tmp_path, mission.metrics(), approval_timeout_s=timeout.TIMEOUT_S
    )
    timeout.use_clock(runs, timeout.Clock(timeout.deadline_of(runs, run_id)))

    def broken(_run_id: str):
        raise OSError("disk")

    monkeypatch.setattr(runs.store, "get", broken)

    assert await runs.expire_gates() == 1
    assert local_state(runs, run_id) == (STOPPED, STOPPED)


async def test_a_run_finished_by_another_control_plane_leaves_no_empty_result(tmp_path):
    saver = mission.durable_saver()
    runs, _, run_id = await mission.parked(tmp_path, saver=saver)
    other = mission.process(str(tmp_path / "runs.db"), saver, mission.gated_mission())
    gate_id = other.store.get(run_id).gate.gate_id
    await other.decide(run_id, gate_id, "approve", by="alice")
    await mission.settle(other)
    assert other.store.get(run_id).status == "completed"

    # 이 프로세스는 최종 state 를 모른다 — 빈 완료 결과를 내보내지 않고 조회가 기록으로 답한다
    assert runs.result_of(run_id) is None
    assert run_id not in runs.results
    assert runs.submitter.manager.get(run_id).status is RunStatus.COMPLETED


async def test_a_run_resumed_elsewhere_drops_the_stale_waiting_result(tmp_path):
    runs, _, run_id = await mission.parked(tmp_path)
    # 기록만 진행 중으로 — 다른 프로세스가 이어간 상태
    with sqlite3.connect(tmp_path / "runs.db") as db:
        db.execute("UPDATE runs SET status = 'running' WHERE run_id = ?", (run_id,))

    assert runs.result_of(run_id) is None


@pytest.mark.parametrize("error", [OSError("disk"), RuntimeError("boom")])
async def test_a_non_aaestro_read_error_keeps_the_local_value(tmp_path, monkeypatch, error):
    runs, _, run_id = await mission.parked(tmp_path)

    def broken(_run_id: str):
        raise error

    monkeypatch.setattr(runs.store, "get", broken)
    monkeypatch.setattr(runs.submitter.manager._store, "get", broken)

    assert runs.submitter.manager.get(run_id).status is RunStatus.WAITING_HUMAN
    assert runs.result_of(run_id).status is RunStatus.WAITING_HUMAN


async def test_an_unreadable_store_keeps_the_local_value(tmp_path, monkeypatch):
    runs, _, run_id = await mission.parked(tmp_path)

    def broken(_run_id: str):
        raise AaestroError(
            category=ErrorCategory.STORAGE, code=ErrorCode.STOR_003, message="store down"
        )

    monkeypatch.setattr(runs.store, "get", broken)
    monkeypatch.setattr(runs.submitter.manager._store, "get", broken)

    assert runs.submitter.manager.get(run_id).status is RunStatus.WAITING_HUMAN
    assert runs.result_of(run_id).status is RunStatus.WAITING_HUMAN


async def test_closing_syncs_the_local_state_without_counting_twice(tmp_path):
    registry = mission.metrics()
    runs, _, run_id = await mission.parked(tmp_path, metrics=registry)

    await runs.drain(run_id)
    assert_stopped(runs, run_id)  # 조회가 메트릭을 다시 세지 않는다
    assert_stopped(runs, run_id)

    labels = {"graph": RESEARCH_PIPELINE}
    assert sample(registry, "aaestro_approval_decisions_total", **labels, verdict="drained") == 1.0
    assert sample(registry, "aaestro_runs_total", **labels, mode="mission", status="stopped") == 1.0


async def test_a_still_waiting_run_keeps_its_local_state(tmp_path):
    runs, _, run_id = await mission.parked(tmp_path)

    assert runs.submitter.manager.get(run_id).status is RunStatus.WAITING_HUMAN
    assert runs.result_of(run_id).status is RunStatus.WAITING_HUMAN
    with pytest.raises(AaestroError):
        runs.submitter.manager.get("nope")


# 기록의 drain 요청 표시가 남아 있어 복원 핸들은 running 을 draining 으로 읽는다
@pytest.mark.parametrize(
    ("later", "seen"),
    [("running", "draining"), ("waiting_human", "waiting_human"), ("completed", "completed")],
)
async def test_a_closed_run_resumed_elsewhere_follows_the_record(tmp_path, later, seen):
    runs, _, run_id = await mission.parked(tmp_path)
    await runs.drain(run_id)
    assert local_state(runs, run_id) == (STOPPED, STOPPED)
    # 다른 control plane 이 반려된 run 을 재개해 기록만 바뀐 상태
    with sqlite3.connect(tmp_path / "runs.db") as db:
        db.execute("UPDATE runs SET status = ? WHERE run_id = ?", (later, run_id))

    assert runs.submitter.manager.get(run_id).status.value == seen
    assert runs.result_of(run_id) is None


async def test_a_closed_run_keeps_its_local_value_when_the_record_is_unreadable(
    tmp_path, monkeypatch
):
    runs, _, run_id = await mission.parked(tmp_path)
    await runs.drain(run_id)

    def broken(_run_id: str):
        raise OSError("disk")

    monkeypatch.setattr(runs.store, "get", broken)
    monkeypatch.setattr(runs.submitter.manager._store, "get", broken)

    assert runs.submitter.manager.get(run_id).status is STOPPED
    assert runs.result_of(run_id).status is STOPPED


async def test_a_plainly_stopped_service_run_keeps_its_local_final_state(tmp_path):
    runs = service.process(
        str(tmp_path / "runs.db"), service.FeedRuntime(), mission.metrics(), topology=make_service()
    )
    sub = runs.submitter

    async def no_sleep(_: float) -> None:
        return None

    handle = await sub.start_service(make_service(), {"feeds": []}, run_id="svc-1", sleep=no_sleep)
    stopped = await sub.drain_service(handle.run_id)
    assert stopped.status is STOPPED and stopped.state

    # 승인 게이트 없이 멈췄다 — 기록과 로컬 핸들이 같은 stopped 라 기록 핸들로 바꾸지 않는다
    assert sub.manager.get(handle.run_id) is handle
    assert (await sub.drain_service(handle.run_id)).state == stopped.state


async def test_closing_a_gate_before_the_service_done_callback_counts_the_run_once(tmp_path):
    registry = mission.metrics()
    runs = service.process(
        str(tmp_path / "runs.db"),
        service.FeedRuntime(),
        registry,
        topology=timeout.timed_service(),
    )
    sub = runs.submitter
    handle = await sub.start_service(
        timeout.timed_service(),
        {"feeds": ["f"]},
        run_id="svc-1",
        is_idle=lambda _: True,
        sleep=lambda _: asyncio.sleep(0),
    )
    # park 가 끝나 핸들이 대기로 바뀌었지만 태스크의 done callback 은 아직 돌지 않은 틈
    while handle.status is not RunStatus.WAITING_HUMAN:  # noqa: ASYNC110 — 한 틱씩 본다
        await asyncio.sleep(0)
    assert not handle._released

    await runs.drain("svc-1")
    # 끝난 태스크의 done callback 이 돌 때까지 양보한다 (settle 의 gather 는 양보하지 않는다)
    while sub.services:  # noqa: ASYNC110
        await asyncio.sleep(0)

    labels = {"graph": FEED_MONITOR, "mode": "service", "status": "stopped"}
    assert sample(registry, "aaestro_runs_total", **labels) == 1.0
    assert sample(registry, "aaestro_runs_active", graph=FEED_MONITOR, mode="service") == 0.0
