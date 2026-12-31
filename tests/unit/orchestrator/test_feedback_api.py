"""Run feedback records and the operator feedback API (#1090).

끝난 mission run 의 신호가 피드백 저장소에 남고, 운영자가 평가를 더하고 조회한다. 값 (프롬프트 ·
출력 · state · 평가 본문 · 결정 사유) 은 어디에도 실리지 않는다.
"""

from __future__ import annotations

import asyncio
import json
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


async def test_fork_that_fails_to_start_records_signals(tmp_path, monkeypatch):
    """준비에서 실패한 fork 는 구동기 없이 failed 로 닫힌다 — 그 자리에서 신호를 남긴다."""
    runs, source = await _finished(tmp_path, _linear(feedback={"signals": ["errors"]}))
    checkpoint = await _checkpoint_before(runs, source, "researcher")

    async def broken(*_args: Any, **_kwargs: Any) -> Any:
        raise ValueError("prepare failed")

    monkeypatch.setattr(runs.submitter, "prepare_fork", broken)
    with pytest.raises(ValueError, match="prepare failed"):
        await runs.fork(source, checkpoint, {}, new_run_id="fork-1")

    assert runs.store.get("fork-1").status == "failed"
    record = runs.feedback.get("fork-1")
    assert record is not None and "errors" in record.signals


async def test_cancel_while_recording_keeps_result_and_end_hook(tmp_path, monkeypatch):
    """신호를 읽는 도중 취소돼도 결과 기억 · 종료 훅은 돌고 취소가 올라간다 — 신호는 잃는다."""
    topology = _linear(feedback={"signals": ["retries"]})
    runs = _service(tmp_path, topology)
    ended: list[str] = []

    async def on_ended(run_id: str) -> None:
        ended.append(run_id)

    runs.on_run_ended = on_ended
    reading = asyncio.Event()

    async def stuck(*_args: Any) -> Any:
        reading.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(runs.submitter, "feedback_values", stuck)
    run_id = (await runs.submit("dep-1", {"query": "q"})).run_id
    driver = runs.drivers[run_id]
    await asyncio.wait_for(reading.wait(), timeout=10)
    driver.cancel()

    with pytest.raises(asyncio.CancelledError):
        await driver
    assert run_id in runs.results and ended == [run_id]
    assert runs.feedback.get(run_id).signals == {}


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
        ("POST", "/v1/runs/{run_id}/feedback", 201),
    ],
)
async def test_channel_token_cannot_reach_feedback_routes(tmp_path, method, path, reached):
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
