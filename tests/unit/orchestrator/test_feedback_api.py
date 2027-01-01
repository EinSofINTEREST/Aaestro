"""Run feedback records and the operator feedback API (#1090).

끝난 mission run 의 신호가 피드백 저장소에 남고, 운영자가 평가를 더하고 조회한다. 값 (프롬프트 ·
출력 · state · 평가 본문 · 결정 사유) 은 어디에도 실리지 않는다.
"""

from __future__ import annotations

import asyncio
import json
import sys
import threading
from contextlib import asynccontextmanager
from dataclasses import replace
from typing import Any

import httpx
import pytest
import structlog
from structlog.testing import capture_logs

from aaestro.core.agent import TaskResult
from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.core.topology import GraphTopology
from aaestro.orchestrator import builder as builder_module
from aaestro.orchestrator import feedback_api as feedback_api_module
from aaestro.orchestrator import runs as runs_module
from aaestro.orchestrator.control import create_app
from aaestro.orchestrator.feedback import SqliteFeedbackStore
from aaestro.orchestrator.runs import RunService
from tests.fixtures.topologies import make_mission
from tests.fixtures.waiting import reached, spin
from tests.unit.orchestrator.test_approval_gate import (
    NODES,
    RecordingRuntime,
    durable_saver,
    process,
    settle,
)
from tests.unit.orchestrator.test_approval_timeout import Clock, use_clock

ALL_SIGNALS = ["human_rating", "retries", "revision_count", "errors", "decisions"]
CONTROL = "control-token"
CHANNEL = "channel-token"
SECRET = "do-not-echo-this-value"


@pytest.fixture(autouse=True)
def _instant_node_retry_and_fresh_loggers(monkeypatch: pytest.MonkeyPatch) -> None:
    """재시도 대기를 0 으로 (06), 모듈 로거를 바꿔 ``capture_logs`` 가 보게 한다."""
    instant = replace(builder_module.NODE_RETRY, initial_delay_s=0, max_delay_s=0, jitter=False)
    monkeypatch.setattr(builder_module, "NODE_RETRY", instant)
    monkeypatch.setattr(runs_module, "log", structlog.get_logger("test-runs"))
    monkeypatch.setattr(feedback_api_module, "log", structlog.get_logger("test-feedback"))


def _linear(*, feedback: dict[str, Any] | None = None, gated: bool = False, **approval: Any):
    researcher = {**NODES[1], "approval": "before", **approval} if gated else NODES[1]
    extra = {} if feedback is None else {"feedback": feedback}
    return make_mission(nodes=[NODES[0], researcher], **extra)


def _looping() -> GraphTopology:
    """planner ``retry: 1`` + researcher → planner 순환 (한도 2) — GRAPH_004 로 끝난다."""
    return make_mission(
        nodes=[
            {
                "id": "planner",
                "agent": "agents/planner@0.1.0",
                "retry": 1,
                "output_map": {"needs_research": "output.needs_research"},
            },
            {"id": "researcher", "agent": "agents/researcher@0.1.0"},
        ],
        edges=[
            {"from": "START", "to": "planner"},
            {
                "from": "planner",
                "to": "researcher",
                "condition": "aaestro.graphs.conditions:needs_research",
            },
            {"from": "planner", "to": "END", "condition": "aaestro.graphs.conditions:plan_only"},
            {
                "from": "researcher",
                "to": "planner",
                "condition": "aaestro.graphs.conditions:needs_research",
                "max_iterations": 2,
            },
            {"from": "researcher", "to": "END", "condition": "aaestro.graphs.conditions:plan_only"},
        ],
        feedback={"signals": ALL_SIGNALS},
    )


class LoopingRuntime:
    """planner 의 첫 호출만 재시도 가능한 실패, 나머지는 늘 다시 조사하라고 답한다."""

    def __init__(self) -> None:
        self.failed = False

    async def invoke(self, node: Any, task: Any) -> TaskResult:
        if node.id == "planner" and not self.failed:
            self.failed = True
            raise AaestroError(
                category=ErrorCategory.NETWORK,
                code=ErrorCode.NET_001,
                message="runtime unreachable",
                retryable=True,
            )
        return TaskResult.completed(task, output={"needs_research": True})


def _with_feedback(runs: RunService, path: str) -> RunService:
    runs.feedback = SqliteFeedbackStore(path=path)
    return runs


def _service(tmp_path, topology: GraphTopology, runtime: Any = None) -> RunService:
    path = str(tmp_path / "runs.db")
    return _with_feedback(
        process(path, durable_saver(), topology, runtime=runtime or RecordingRuntime()), path
    )


async def _finished(
    tmp_path, topology: GraphTopology, runtime: Any = None
) -> tuple[RunService, str]:
    runs = _service(tmp_path, topology, runtime)
    record = await runs.submit("dep-1", {"query": "q"})
    await settle(runs)
    return runs, record.run_id


def _client(runs: RunService, **kwargs: Any) -> httpx.AsyncClient:
    app = create_app(runs.store, runs=runs, **kwargs)
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://cp")


def _rating(**overrides: Any) -> dict[str, Any]:
    return {"rating": "up", "by": "alice", **overrides}


# --- 끝에 남는 신호 -----------------------------------------------------------------


async def test_driver_failed_run_records_retries_and_revision_limit(tmp_path):
    """재시도된 노드와 한도에 닿은 순환이 끝난 run 의 신호로 조회된다 (구동기 실패 경로)."""
    runs, run_id = await _finished(tmp_path, _looping(), LoopingRuntime())
    assert runs.store.get(run_id).status == "failed"

    async with _client(runs) as client:
        response = await client.get(f"/v1/runs/{run_id}/feedback")

    assert response.status_code == 200
    body = response.json()
    signals = body["signals"]
    # 시도 수는 통과를 넘어 더한다 (#1088) — 첫 통과 2회 + 두 번째 통과 1회
    assert signals["retries"]["planner"] == {"attempts": 3, "error_codes": ["NET_001"]}
    assert signals["revision_count"]["researcher"] == {
        "passes": 2,
        "max_iterations": 2,
        "reached": True,
    }
    assert signals["errors"]["run"] == "GRAPH_004"
    assert body["decisions"] == [] and body["ratings"] == []


async def test_rating_after_completed_run_persists_across_services(tmp_path):
    """끝난 run 의 평가가 저장되고 같은 파일을 연 다른 control plane 이 본다 (구동기 성공 경로)."""
    runs, run_id = await _finished(tmp_path, _linear(feedback={"signals": ALL_SIGNALS}))
    assert runs.store.get(run_id).status == "completed"

    async with _client(runs) as client:
        posted = await client.post(
            f"/v1/runs/{run_id}/feedback", json=_rating(rating="down", comment=SECRET)
        )
    assert posted.status_code == 201
    assert posted.json()["run_id"] == run_id and posted.json()["seq"] >= 1

    other = _service(tmp_path, _linear(feedback={"signals": ALL_SIGNALS}))
    async with _client(other) as client:
        body = (await client.get(f"/v1/runs/{run_id}/feedback")).json()

    assert body["signals"]["retries"]["researcher"]["attempts"] == 1
    assert body["signals"]["errors"] == {"run": None, "nodes": {}}
    [rating] = body["ratings"]
    assert rating["rating"] == "down" and rating["by"] == "alice"
    assert rating["comment_chars"] == len(SECRET)
    assert SECRET not in json.dumps(body)


async def test_list_shows_records_from_another_service_and_filters(tmp_path):
    """다른 프로세스의 run 기록도 목록에 나오고, 평가 · seq 로 좁힌다."""
    runs, first = await _finished(tmp_path, _linear(feedback={"signals": ["human_rating"]}))
    second = (await runs.submit("dep-1", {"query": "q"})).run_id
    await settle(runs)

    other = _service(tmp_path, _linear(feedback={"signals": ["human_rating"]}))
    async with _client(other) as client:
        await client.post(f"/v1/runs/{second}/feedback", json=_rating(rating="down"))
        listed = (await client.get("/v1/feedback")).json()
        downs = (await client.get("/v1/feedback", params={"rating": "down"})).json()
        after = (await client.get("/v1/feedback", params={"after_seq": listed["next_seq"]})).json()

    assert {r["run_id"] for r in listed["records"]} == {first, second}
    assert [r["run_id"] for r in downs["records"]] == [second]
    assert after == {"records": [], "next_seq": listed["next_seq"]}


async def test_rating_on_undeclared_run_is_nf_001_without_a_record(tmp_path):
    runs, run_id = await _finished(tmp_path, _linear())

    async with _client(runs) as client:
        posted = await client.post(f"/v1/runs/{run_id}/feedback", json=_rating())
        fetched = await client.get(f"/v1/runs/{run_id}/feedback")

    assert posted.status_code == 404 and posted.json()["error"]["code"] == ErrorCode.NF_001
    assert fetched.status_code == 404
    assert runs.feedback.get(run_id) is None


async def test_driver_exception_path_records_signals(tmp_path):
    """구동기가 예외로 끝나도 (결과 없이) 끝난 run 의 신호를 남긴다."""
    runs, run_id = await _finished(tmp_path, _linear(feedback={"signals": ["retries"]}))
    runs.feedback.set_signals(run_id, {})

    async def failing() -> Any:
        raise ValueError("driver failed")

    runs._drive(run_id, failing)  # noqa: SLF001 — 구동기 실패 경로만 따로 친다
    with pytest.raises(ValueError, match="driver failed"):
        await runs.drivers[run_id]

    assert runs.feedback.get(run_id).signals["retries"]["planner"]["attempts"] == 1


async def test_rating_without_human_rating_declared_is_nf_001_and_hidden(tmp_path):
    """평가는 ``human_rating`` 을 선언한 그래프만 받는다 — 기록이 있어도 행이 남지 않는다."""
    runs, run_id = await _finished(tmp_path, _linear(feedback={"signals": ["retries"]}))

    async with _client(runs) as client:
        posted = await client.post(f"/v1/runs/{run_id}/feedback", json=_rating())
        body = (await client.get(f"/v1/runs/{run_id}/feedback")).json()

    assert posted.status_code == 404 and posted.json()["error"]["code"] == ErrorCode.NF_001
    assert runs.feedback.get(run_id).ratings == ()
    assert body["ratings"] == [] and "retries" in body["signals"]


async def test_list_cursor_at_sqlite_integer_limit_is_accepted(tmp_path):
    runs = _service(tmp_path, _linear(feedback={"signals": ["human_rating"]}))

    async with _client(runs) as client:
        response = await client.get("/v1/feedback", params={"after_seq": str(2**63 - 1)})

    assert response.json() == {"records": [], "next_seq": 2**63 - 1}


async def _checkpoint_before(runs: RunService, run_id: str, node: str) -> str:
    for snapshot, _ in await runs.checkpoints(run_id):
        if list(snapshot.next) == [node]:
            return snapshot.config["configurable"]["checkpoint_id"]
    raise AssertionError(f"no checkpoint before {node}")


async def test_fork_creates_a_record_and_resume_does_not(tmp_path):
    topology = _linear(feedback={"signals": ["retries"]})
    path = str(tmp_path / "runs.db")
    saver = durable_saver()
    # 피드백 저장소 없이 끝난 run — 그 뒤 붙여도 재개는 기록을 만들지 않는다
    runs = process(path, saver, topology)
    plain = (await runs.submit("dep-1", {"query": "q"})).run_id
    await settle(runs)
    _with_feedback(runs, path)

    await runs.resume(plain)
    await settle(runs)
    checkpoint = await _checkpoint_before(runs, plain, "researcher")
    forked = (await runs.fork(plain, checkpoint, {"plan": "patched"})).run_id
    await settle(runs)

    assert runs.feedback.get(plain) is None
    record = runs.feedback.get(forked)
    assert record is not None and record.signals["retries"]["researcher"]["attempts"] == 1


async def _broken_prepare(*_args: Any, **_kwargs: Any) -> Any:
    raise ValueError("prepare failed")


async def test_fork_that_fails_to_start_records_signals(tmp_path, monkeypatch):
    """준비에서 실패한 fork 는 구동기 없이 failed 로 닫힌다 — 그 자리에서 신호를 남긴다."""
    runs, source = await _finished(tmp_path, _linear(feedback={"signals": ["errors"]}))
    checkpoint = await _checkpoint_before(runs, source, "researcher")

    monkeypatch.setattr(runs.submitter, "prepare_fork", _broken_prepare)
    with pytest.raises(ValueError, match="prepare failed"):
        await runs.fork(source, checkpoint, {}, new_run_id="fork-1")

    assert runs.store.get("fork-1").status == "failed"
    record = runs.feedback.get("fork-1")
    assert record is not None and "errors" in record.signals


@pytest.mark.parametrize("cancels", [1, 2])
async def test_close_while_a_completed_run_is_being_recorded(tmp_path, monkeypatch, cancels):
    """첫 취소는 신호를 다 남긴 뒤 올라가고, 두 번째 취소는 읽기를 끊어 신호를 잃는다.

    어느 쪽이든 결과 기억 · 종료 훅은 돌고, 훅은 미룬 취소가 취소 계수에 남지 않은 채 돈다.
    """
    runs = _service(tmp_path, _linear(feedback={"signals": ["retries"]}))
    ended: list[tuple[str, int]] = []

    async def on_ended(run_id: str) -> None:
        ended.append((run_id, asyncio.current_task().cancelling()))

    runs.on_run_ended = on_ended
    held, release = _hold_first_capture(runs, monkeypatch)
    run_id = (await runs.submit("dep-1", {"query": "q"})).run_id
    driver = runs.drivers[run_id]
    await reached(held, driver)

    closing = asyncio.create_task(runs.close())
    await spin(5)  # 첫 취소가 읽기를 기다리는 자리에 닿는다
    if cancels == 1:
        release.set()
        await closing
    else:
        closing.cancel()
        await _ends_canceled(closing)

    assert driver.cancelled() and run_id in runs.results and ended == [(run_id, 0)]
    recorded = set(runs.feedback.get(run_id).signals.get("retries", {}))
    assert recorded == ({"planner", "researcher"} if cancels == 1 else set())


async def test_close_while_an_expired_gate_is_being_recorded_keeps_signals(tmp_path, monkeypatch):
    runs, run_id, _gate_id = await _parked(tmp_path, approval_timeout_s=60)
    use_clock(runs, Clock(10.0**12))
    held, release = _hold_first_capture(runs, monkeypatch)
    await runs.open()
    await reached(held, runs._sweeper)  # noqa: SLF001

    closing = asyncio.create_task(runs.close())
    await spin(5)
    release.set()
    await asyncio.wait_for(closing, timeout=5)  # 취소를 잃은 sweeper 는 끝나지 않는다

    assert runs.store.get(run_id).status == "stopped"
    assert set(runs.feedback.get(run_id).signals["retries"]) == {"planner"}


async def _ends_canceled(task: asyncio.Task[Any]) -> None:
    """마감 안에 취소로 끝나야 한다 — ``wait_for`` 는 제 취소로 끊어 매달림을 가린다."""
    done, _ = await asyncio.wait({task}, timeout=5)
    if not done:
        task.cancel()
    assert done, "still waiting after the second cancellation"
    assert task.cancelled()


def _stuck_reading(runs: RunService, monkeypatch) -> asyncio.Event:
    reading = asyncio.Event()

    async def stuck(*_args: Any) -> Any:
        reading.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(runs.submitter, "feedback_values", stuck)
    return reading


def _slow(real: Any, entered: asyncio.Event, let_go: threading.Event) -> Any:
    """worker 스레드의 호출을 ``let_go`` 까지 붙잡는다."""
    loop = asyncio.get_running_loop()

    def call(*args: Any, **kwargs: Any) -> Any:
        loop.call_soon_threadsafe(entered.set)
        assert let_go.wait(timeout=10)
        return real(*args, **kwargs)

    return call


@pytest.mark.parametrize("canceled", ["closing", "reading", "both"])
@pytest.mark.parametrize("close", ["reject", "drain", "expire", "fork"])
async def test_cancel_while_the_run_is_being_closed_is_raised_after_the_signals(
    tmp_path, monkeypatch, close, canceled
):
    """닫는 쓰기나 신호 읽기 중의 취소 하나는 신호를 남긴 뒤 올라가고, 둘이면 읽기를 끊는다."""
    closing_now, let_go = asyncio.Event(), threading.Event()
    if close == "fork":
        runs, source = await _finished(tmp_path, _linear(feedback={"signals": ["retries"]}))
        checkpoint = await _checkpoint_before(runs, source, "researcher")
        run_id = "fork-1"
        monkeypatch.setattr(runs.submitter, "prepare_fork", _broken_prepare)
        monkeypatch.setattr(runs, "_fail", _slow(runs._fail, closing_now, let_go))  # noqa: SLF001
        closing = runs.fork(source, checkpoint, {}, new_run_id=run_id)
    else:
        runs, run_id, gate_id = await _parked(tmp_path, approval_timeout_s=60)
        monkeypatch.setattr(runs.store, "decide", _slow(runs.store.decide, closing_now, let_go))
        if close == "reject":
            closing = runs.decide(run_id, gate_id, "reject", by="alice")
        elif close == "drain":
            closing = runs.drain(run_id)
        else:
            use_clock(runs, Clock(10.0**12))
            closing = runs.expire_gates()
    reading, read_on = _hold_first_capture(runs, monkeypatch)
    task = asyncio.create_task(closing)
    await reached(closing_now, task)
    if canceled != "reading":
        task.cancel()
        await spin(5)
    let_go.set()
    await reached(reading, task)
    if canceled != "closing":
        task.cancel()
        await spin(5)
    if canceled != "both":
        read_on.set()

    await _ends_canceled(task)
    assert runs.store.get(run_id).status == ("failed" if close == "fork" else "stopped")
    assert ("retries" in runs.feedback.get(run_id).signals) is (canceled != "both")


async def test_canceled_fork_stops_reading_at_the_next_cancel(tmp_path, monkeypatch):
    runs, source = await _finished(tmp_path, _linear(feedback={"signals": ["errors"]}))
    checkpoint = await _checkpoint_before(runs, source, "researcher")
    preparing = asyncio.Event()

    async def stuck(*_args: Any, **_kwargs: Any) -> Any:
        preparing.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(runs.submitter, "prepare_fork", stuck)
    reading = _stuck_reading(runs, monkeypatch)
    task = asyncio.create_task(runs.fork(source, checkpoint, {}, new_run_id="fork-1"))
    await reached(preparing, task)
    task.cancel()
    await reached(reading, task)
    task.cancel()

    await _ends_canceled(task)
    assert runs.store.get("fork-1").status == "failed"


async def test_signals_are_written_under_the_handover_lock(tmp_path, monkeypatch):
    """시도 확인과 쓰기가 한 구간이다 — 풀려 있으면 그 사이 재개가 끼어 옛 신호가 덮는다."""
    runs = _service(tmp_path, _linear(feedback={"signals": ["retries"]}))
    real, locked = runs.feedback.set_signals, []

    def spied(run_id: str, signals: dict[str, Any]) -> bool:
        locked.append(runs._handover.locked())  # noqa: SLF001
        return real(run_id, signals)

    monkeypatch.setattr(runs.feedback, "set_signals", spied)
    await runs.submit("dep-1", {"query": "q"})
    await settle(runs)

    assert locked == [True]


# --- 승인 게이트로 끝난 run --------------------------------------------------------


async def _parked(tmp_path, **approval: Any) -> tuple[RunService, str, str]:
    topology = _linear(feedback={"signals": ALL_SIGNALS}, gated=True, **approval)
    runs = _service(tmp_path, topology)
    record = await runs.submit("dep-1", {"query": "q"})
    await settle(runs)
    gate = runs.store.get(record.run_id).gate
    assert gate is not None
    return runs, record.run_id, gate.gate_id


async def test_edited_run_shows_patched_field_names_without_values(tmp_path):
    runs, run_id, gate_id = await _parked(tmp_path)
    await runs.decide(
        run_id, gate_id, "edit", by="alice", reason=SECRET, state_patch={"plan": SECRET}
    )
    await settle(runs)

    async with _client(runs) as client:
        body = (await client.get(f"/v1/runs/{run_id}/feedback")).json()

    [decision] = body["decisions"]
    assert decision["verdict"] == "edit" and decision["node_id"] == "researcher"
    assert decision["patched_fields"] == ["plan"] and decision["gate_id"] == gate_id
    assert SECRET not in json.dumps(body)


async def test_rejected_run_records_signals(tmp_path):
    """reject 로 끝난 run 은 구동기 밖에서 끝난다 — 그 자리에서 신호를 남긴다."""
    runs, run_id, gate_id = await _parked(tmp_path)
    await runs.decide(run_id, gate_id, "reject", by="alice")

    record = runs.feedback.get(run_id)
    assert record is not None
    assert record.signals["retries"] == {"planner": {"attempts": 1, "error_codes": []}}


async def test_drained_waiting_run_records_signals(tmp_path):
    runs, run_id, _gate_id = await _parked(tmp_path)
    await runs.drain(run_id)

    record = runs.feedback.get(run_id)
    assert record is not None and "retries" in record.signals


async def test_expired_gate_records_signals(tmp_path):
    runs, run_id, _gate_id = await _parked(tmp_path, approval_timeout_s=60)
    use_clock(runs, Clock(10.0**12))
    assert await runs.expire_gates() == 1

    record = runs.feedback.get(run_id)
    assert record is not None and "retries" in record.signals


# --- 판정은 run 이 시작할 때의 선언 ------------------------------------------------


def _gone(_name: str) -> GraphTopology:
    raise AaestroError(
        category=ErrorCategory.NOT_FOUND, code=ErrorCode.NF_001, message="graph not found"
    )


@pytest.mark.parametrize("change", ["undeclared", "removed"])
async def test_view_after_the_graph_changed_keeps_what_the_run_declared(tmp_path, change):
    """그래프가 선언을 빼거나 사라져도 그 run 의 평가 · 결정은 보이고 평가도 받는다."""
    runs, run_id, gate_id = await _parked(tmp_path)
    await runs.decide(run_id, gate_id, "reject", by="alice")
    async with _client(runs) as client:
        await client.post(f"/v1/runs/{run_id}/feedback", json=_rating())
        if change == "undeclared":
            runs.catalog.topology = _linear(feedback={"signals": ["retries"]})
        else:
            runs.catalog.graph = _gone
        again = await client.post(f"/v1/runs/{run_id}/feedback", json=_rating(rating="down"))
        body = (await client.get(f"/v1/runs/{run_id}/feedback")).json()
        [listed] = (await client.get("/v1/feedback")).json()["records"]

    assert again.status_code == 201
    assert [r["rating"] for r in body["ratings"]] == ["up", "down"]
    assert [d["verdict"] for d in body["decisions"]] == ["reject"]
    assert listed == body


async def test_rating_declared_only_after_the_run_is_nf_001(tmp_path):
    runs, run_id = await _finished(tmp_path, _linear(feedback={"signals": ["retries"]}))
    runs.catalog.topology = _linear(feedback={"signals": ALL_SIGNALS})

    async with _client(runs) as client:
        posted = await client.post(f"/v1/runs/{run_id}/feedback", json=_rating())

    assert posted.status_code == 404 and posted.json()["error"]["code"] == ErrorCode.NF_001
    assert runs.feedback.get(run_id).ratings == ()


@pytest.mark.parametrize("later", [None, {"signals": ["errors"]}])
async def test_end_signals_follow_the_declaration_the_run_started_with(tmp_path, later):
    """진행 중에 선언이 바뀌어도 (버전은 그대로) 시작할 때 선언한 신호를 남긴다."""

    class Redeclaring(RecordingRuntime):
        async def invoke(self, node: Any, task: Any) -> TaskResult:
            runs.catalog.topology = _linear(feedback=later)
            return await super().invoke(node, task)

    runs = _service(tmp_path, _linear(feedback={"signals": ["retries"]}), Redeclaring())
    run_id = (await runs.submit("dep-1", {"query": "q"})).run_id
    await settle(runs)

    assert runs.feedback.get(run_id).signals == {
        "retries": {
            "planner": {"attempts": 1, "error_codes": []},
            "researcher": {"attempts": 1, "error_codes": []},
        }
    }


async def test_feedback_reads_the_catalog_off_the_loop(tmp_path):
    """카탈로그 조회는 파일을 읽는다 — 라우트도 종료 신호 기록도 루프에서 부르지 않는다."""
    runs = _service(tmp_path, _linear(feedback={"signals": ALL_SIGNALS}))
    real, loop_thread = runs.catalog.graph, threading.get_ident()
    on_loop: list[str] = []

    def spied(name: str) -> GraphTopology:
        if threading.get_ident() == loop_thread:
            # 제출 · 결정 경로의 기존 조회 (#1068) 는 세지 않는다
            caller = sys._getframe(1).f_code  # noqa: SLF001
            if caller is RunService._write_signals.__code__ or "feedback_api" in caller.co_filename:
                on_loop.append(caller.co_name)
        return real(name)

    runs.catalog.graph = spied
    run_id = (await runs.submit("dep-1", {"query": "q"})).run_id
    await settle(runs)
    async with _client(runs) as client:
        assert (await client.post(f"/v1/runs/{run_id}/feedback", json=_rating())).status_code == 201
        assert (await client.get("/v1/feedback")).status_code == 200

    assert runs.feedback.get(run_id).signals["retries"]
    assert on_loop == []


# --- 늦게 도착한 옛 시도 ------------------------------------------------------------


def _hold_first_capture(runs: RunService, monkeypatch) -> tuple[asyncio.Event, asyncio.Event]:
    """첫 신호 읽기를 값까지 읽은 뒤 붙잡는다 — (붙잡힘, 풀기)."""
    real = runs.submitter.feedback_values
    held, release = asyncio.Event(), asyncio.Event()

    async def capture(*args: Any) -> Any:
        values = await real(*args)
        if not held.is_set():
            held.set()
            await release.wait()
        return values

    monkeypatch.setattr(runs.submitter, "feedback_values", capture)
    return held, release


class FailsOnce(RecordingRuntime):
    """researcher 의 첫 호출만 영구 실패한다."""

    async def invoke(self, node: Any, task: Any) -> TaskResult:
        result = await super().invoke(node, task)
        if self.nodes() == ["planner", "researcher"]:
            raise AaestroError(
                category=ErrorCategory.GRAPH, code=ErrorCode.GRAPH_002, message="node failed"
            )
        return result


async def test_late_capture_of_a_failed_attempt_does_not_overwrite_the_resumed_one(
    tmp_path, monkeypatch
):
    """끝난 시도가 신호를 읽는 사이 재개가 끝나면 저장된 것은 재개의 신호다."""
    runs = _service(tmp_path, _linear(feedback={"signals": ["errors"]}), FailsOnce())
    held, release = _hold_first_capture(runs, monkeypatch)
    run_id = (await runs.submit("dep-1", {"query": "q"})).run_id
    old = runs.drivers[run_id]
    await reached(held, old)

    await runs.resume(run_id)
    # 재개 구동기는 이미 끝나 빠졌을 수 있다. 붙잡힌 옛 태스크는 재개에 밀려 drivers 에 없다
    await settle(runs)
    assert runs.store.get(run_id).status == "completed"
    release.set()
    await old

    assert runs.feedback.get(run_id).signals["errors"]["run"] is None


@pytest.mark.parametrize("close", ["reject", "drain", "expire"])
async def test_late_capture_of_a_closed_gate_does_not_overwrite_the_resumed_attempt(
    tmp_path, monkeypatch, close
):
    runs, run_id, gate_id = await _parked(tmp_path, approval_timeout_s=60)
    held, release = _hold_first_capture(runs, monkeypatch)
    if close == "reject":
        closing = runs.decide(run_id, gate_id, "reject", by="alice")
    elif close == "drain":
        closing = runs.drain(run_id)
    else:
        use_clock(runs, Clock(10.0**12))
        closing = runs.expire_gates()
    old = asyncio.create_task(closing)
    await reached(held, old)

    await runs.resume(run_id)
    await settle(runs)
    await runs.decide(run_id, runs.store.get(run_id).gate.gate_id, "approve", by="alice")
    await settle(runs)
    assert runs.store.get(run_id).status == "completed"
    release.set()
    await old

    # 닫힌 시도는 planner 만 돌았다 — researcher 는 재개한 시도의 신호다
    assert set(runs.feedback.get(run_id).signals["retries"]) == {"planner", "researcher"}


async def test_late_capture_of_a_failed_fork_does_not_overwrite_the_resumed_attempt(
    tmp_path, monkeypatch
):
    runs, source = await _finished(tmp_path, _linear(feedback={"signals": ["errors"]}))
    checkpoint = await _checkpoint_before(runs, source, "researcher")
    prepare = runs.submitter.prepare_fork

    async def broken(*args: Any, **kwargs: Any) -> Any:
        await prepare(*args, **kwargs)
        raise ValueError("prepare failed")

    monkeypatch.setattr(runs.submitter, "prepare_fork", broken)
    held, release = _hold_first_capture(runs, monkeypatch)
    old = asyncio.create_task(runs.fork(source, checkpoint, {}, new_run_id="fork-1"))
    await reached(held, old)

    await runs.resume("fork-1")
    await settle(runs)
    assert runs.store.get("fork-1").status == "completed"
    release.set()
    with pytest.raises(ValueError, match="prepare failed"):
        await old

    assert runs.feedback.get("fork-1").signals["errors"]["run"] is None


# --- 종료로 끊긴 구동기 --------------------------------------------------------------


class BlocksAtResearcher(RecordingRuntime):
    def __init__(self) -> None:
        super().__init__()
        self.started = asyncio.Event()

    async def invoke(self, node: Any, task: Any) -> TaskResult:
        if node.id == "researcher":
            self.started.set()
            await asyncio.Event().wait()
        return await super().invoke(node, task)


async def _in_flight(tmp_path) -> tuple[RunService, str, asyncio.Task[Any], list[str]]:
    runtime = BlocksAtResearcher()
    runs = _service(tmp_path, _linear(feedback={"signals": ["retries"]}), runtime)
    ended: list[str] = []

    async def on_ended(run_id: str) -> None:
        ended.append(run_id)

    runs.on_run_ended = on_ended
    run_id = (await runs.submit("dep-1", {"query": "q"})).run_id
    driver = runs.drivers[run_id]
    await reached(runtime.started, driver)
    return runs, run_id, driver, ended


async def test_close_records_the_signals_of_the_run_it_stopped(tmp_path):
    """종료가 끊은 run 은 failed 로 닫힌다 — 끝난 노드의 신호를 남기고 취소는 그대로 올린다."""
    runs, run_id, driver, ended = await _in_flight(tmp_path)
    when_closed: list[dict[str, Any]] = []

    @asynccontextmanager
    async def checkpointer():
        yield
        when_closed.append(runs.feedback.get(run_id).signals)

    await runs._resources.enter_async_context(checkpointer())  # noqa: SLF001

    await runs.close()

    assert driver.cancelled() and ended == []
    # checkpointer 가 닫히기 전에 남았다 — 닫힌 뒤에는 신호를 읽지 못한다
    assert when_closed == [runs.feedback.get(run_id).signals]
    assert runs.store.get(run_id).status == "failed"
    assert runs.feedback.get(run_id).signals == {
        "retries": {"planner": {"attempts": 1, "error_codes": []}}
    }


async def test_second_cancel_while_recording_at_close_ends_the_driver(tmp_path, monkeypatch):
    """종료 timeout 의 두 번째 취소는 신호 읽기를 끊는다 — 매달리지 않는다."""
    runs, run_id, driver, _ended = await _in_flight(tmp_path)
    reading = asyncio.Event()

    async def stuck(*_args: Any) -> Any:
        reading.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(runs.submitter, "feedback_values", stuck)
    closing = asyncio.create_task(runs.close())
    await reached(reading, closing)
    closing.cancel()

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(closing, timeout=10)
    assert driver.cancelled()
    assert runs.feedback.get(run_id).signals == {}


async def test_store_failure_at_close_only_warns(tmp_path):
    runs, run_id, driver, _ended = await _in_flight(tmp_path)
    runs.feedback = BrokenSignals(path=str(tmp_path / "runs.db"))

    with capture_logs() as logs:
        await runs.close()

    assert driver.cancelled() and runs.store.get(run_id).status == "failed"
    assert [e["log_level"] for e in logs if e["event"] == "run feedback not recorded"] == [
        "warning"
    ]


async def _failing_driver(
    tmp_path, monkeypatch
) -> tuple[RunService, asyncio.Task[Any], threading.Event]:
    """예외로 끝난 구동기가 ``_fail`` 에 붙잡힌 상태 — (서비스, 구동기, 풀기)."""
    topology = _linear(feedback={"signals": ["errors"]})
    runs = _service(tmp_path, topology)
    runs._announce("r1", topology, create=True)  # noqa: SLF001
    failing_now, let_go = asyncio.Event(), threading.Event()

    async def failing() -> Any:
        raise ValueError("driver failed")

    monkeypatch.setattr(runs, "_fail", _slow(runs._fail, failing_now, let_go))  # noqa: SLF001
    runs._drive("r1", failing)  # noqa: SLF001
    driver = runs.drivers["r1"]
    await reached(failing_now, driver)
    return runs, driver, let_go


async def test_cancel_while_the_failure_is_recorded_still_records_signals(tmp_path, monkeypatch):
    """구동기 예외를 failed 로 적는 도중 끊겨도 run 은 닫혔다 — 신호를 남기고 취소를 올린다."""
    runs, driver, let_go = await _failing_driver(tmp_path, monkeypatch)
    driver.cancel()
    await spin(5)  # 취소가 쓰기를 기다리는 자리에 닿게 한다
    let_go.set()

    with pytest.raises(asyncio.CancelledError):
        await driver
    assert runs.store.get("r1").status == "failed"
    assert runs.feedback.get("r1").signals["errors"]["run"] == "INTERNAL_001"


async def test_cancel_after_a_canceled_failure_record_stops_reading(tmp_path, monkeypatch):
    runs, driver, let_go = await _failing_driver(tmp_path, monkeypatch)
    reading = _stuck_reading(runs, monkeypatch)
    driver.cancel()
    await spin(5)
    let_go.set()
    await reached(reading, driver)
    driver.cancel()

    await _ends_canceled(driver)
    assert runs.feedback.get("r1").signals == {}


async def test_close_ends_when_both_cancels_came_before_a_stuck_read(tmp_path, monkeypatch):
    """두 취소가 실패를 적는 동안 다 소비되면 읽기를 끊을 취소가 없다 — 읽기 상한이 끝낸다."""
    monkeypatch.setattr(runs_module, "FEEDBACK_READ_TIMEOUT_S", 0.01)
    runs, driver, let_go = await _failing_driver(tmp_path, monkeypatch)
    reading = _stuck_reading(runs, monkeypatch)

    with capture_logs() as logs:
        closing = asyncio.create_task(runs.close())
        await spin(5)
        closing.cancel()
        await spin(5)
        let_go.set()
        await _ends_canceled(closing)

    assert reading.is_set() and driver.cancelled()
    [warning] = [e for e in logs if e["event"] == "run feedback not recorded"]
    assert warning["log_level"] == "warning" and warning["run_id"] == "r1"
    assert warning["exception_type"] == "TimeoutError"


# --- 실패해도 run 결과는 그대로 -------------------------------------------------


class BrokenSignals(SqliteFeedbackStore):
    def set_signals(self, run_id: str, signals: dict[str, Any]) -> bool:
        raise RuntimeError(SECRET)


async def test_store_failure_leaves_the_run_result_and_warns(tmp_path):
    path = str(tmp_path / "runs.db")
    runs = process(path, durable_saver(), _linear(feedback={"signals": ["errors"]}))
    runs.feedback = BrokenSignals(path=path)

    with capture_logs() as logs:
        record = await runs.submit("dep-1", {"query": "q"})
        await settle(runs)

    assert runs.store.get(record.run_id).status == "completed"
    [warning] = [e for e in logs if e["event"] == "run feedback not recorded"]
    assert warning["log_level"] == "warning" and warning["run_id"] == record.run_id
    assert warning["exception_type"] == "RuntimeError"
    assert SECRET not in json.dumps(logs, default=str)


# --- 요청 검증 --------------------------------------------------------------------


async def test_rating_log_carries_comment_length_only(tmp_path):
    runs, run_id = await _finished(tmp_path, _linear(feedback={"signals": ["human_rating"]}))

    with capture_logs() as logs:
        async with _client(runs) as client:
            posted = await client.post(f"/v1/runs/{run_id}/feedback", json=_rating(comment=SECRET))

    assert posted.status_code == 201 and SECRET not in posted.text
    [entry] = [e for e in logs if e["event"] == "run feedback rating recorded"]
    assert entry["comment_chars"] == len(SECRET) and entry["rating"] == "up"
    assert SECRET not in json.dumps(logs, default=str)


@pytest.mark.parametrize(
    "body",
    [
        pytest.param(_rating(comment=SECRET + "x" * 1000), id="long-comment"),
        pytest.param(_rating(comment=SECRET + "\n"), id="control-char"),
        pytest.param(_rating(rating=SECRET), id="unknown-rating"),
        pytest.param(_rating(extra=SECRET), id="extra-key"),
        pytest.param(_rating(by=SECRET + "\n"), id="bad-by"),
        pytest.param([SECRET], id="not-an-object"),
    ],
)
async def test_bad_rating_is_val_002_without_echo(tmp_path, body):
    runs, run_id = await _finished(tmp_path, _linear(feedback={"signals": ["human_rating"]}))

    async with _client(runs) as client:
        posted = await client.post(f"/v1/runs/{run_id}/feedback", json=body)

    assert posted.status_code == 400 and posted.json()["error"]["code"] == ErrorCode.VAL_002
    assert SECRET not in posted.text
    assert runs.feedback.get(run_id).ratings == ()


@pytest.mark.parametrize(
    "params",
    [
        pytest.param({"after_seq": "-1"}, id="negative-seq"),
        pytest.param({"limit": "0"}, id="zero-limit"),
        pytest.param({"limit": "201"}, id="limit-over"),
        pytest.param({"rating": SECRET}, id="unknown-rating"),
        pytest.param({"after_seq": str(2**63)}, id="seq-over-sqlite-integer"),
        pytest.param({"after_seq": str(10**30)}, id="seq-huge"),
    ],
)
async def test_bad_list_query_is_val_002_without_echo(tmp_path, params):
    runs = _service(tmp_path, _linear(feedback={"signals": ["human_rating"]}))

    async with _client(runs) as client:
        response = await client.get("/v1/feedback", params=params)

    assert response.status_code == 400 and response.json()["error"]["code"] == ErrorCode.VAL_002
    assert SECRET not in response.text


# --- 라우터 ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("method", "path", "reached"),
    [
        ("GET", "/v1/feedback", 200),
        ("GET", "/v1/runs/{run_id}/feedback", 200),
        # 채널이 제출하지 않은 run 이다 — 채널 run 은 test_control_channel 이 본다 (#1092)
        ("POST", "/v1/runs/{run_id}/feedback", 201),
    ],
)
async def test_channel_token_cannot_reach_feedback_of_an_operator_run(
    tmp_path, method, path, reached
):
    runs, run_id = await _finished(tmp_path, _linear(feedback={"signals": ["human_rating"]}))
    path = path.format(run_id=run_id)

    async with _client(runs, token=CONTROL, channel_token=CHANNEL) as client:
        channel = await client.request(
            method, path, json=_rating(), headers={"authorization": f"Bearer {CHANNEL}"}
        )
        operator = await client.request(
            method, path, json=_rating(), headers={"authorization": f"Bearer {CONTROL}"}
        )

    assert channel.status_code == 401
    assert operator.status_code == reached


async def test_routes_absent_without_a_feedback_store(tmp_path):
    runs = process(str(tmp_path / "runs.db"), durable_saver(), _linear())

    async with _client(runs) as client:
        response = await client.get("/v1/feedback")

    assert response.status_code == 404 and "error" not in response.json()
