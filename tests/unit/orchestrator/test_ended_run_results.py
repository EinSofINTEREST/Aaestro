"""끝난 mission 의 state · 실패 코드를 재시작 · 다른 프로세스에서도 조회한다 (#1079)."""

from __future__ import annotations

import sqlite3
from typing import Any

import httpx
import pytest
from langgraph.checkpoint.memory import MemorySaver

from aaestro.core.agent import TaskResult
from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.core.topology import GraphTopology
from aaestro.orchestrator.control import create_app
from aaestro.orchestrator.runs import RunService
from aaestro.orchestrator.runstore import (
    _SCHEMA,
    InMemoryRunStore,
    RunRecord,
    RunStore,
    SqliteRunStore,
)
from tests.fixtures.topologies import mission_dict
from tests.unit.orchestrator.test_approval_gate import (
    NODES,
    RecordingRuntime,
    durable_saver,
    gated_mission,
    parked,
    process,
    settle,
)


class FailingRuntime(RecordingRuntime):
    """researcher 가 구조화 에러로 실패한다."""

    async def invoke(self, node: Any, task: Any) -> TaskResult:
        if node.id == "researcher":
            raise AaestroError(
                category=ErrorCategory.MODEL,
                code=ErrorCode.LLM_003,
                message="provider server error",
                retryable=True,
            )
        return await super().invoke(node, task)


async def view(runs: RunService, run_id: str) -> dict[str, Any]:
    app = create_app(runs.store, runs=runs)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://cp"
    ) as client:
        response = await client.get(f"/v1/runs/{run_id}")
    assert response.status_code == 200
    return response.json()


async def finished(tmp_path, saver: Any, runtime: RecordingRuntime | None = None):
    path = str(tmp_path / "runs.db")
    runs = process(path, saver, gated_mission(gated=False), runtime=runtime)
    record = await runs.submit("dep-1", {"query": "q"})
    await settle(runs)
    return runs, path, record.run_id


async def test_a_completed_run_shows_its_state_after_a_restart(tmp_path):
    saver = durable_saver()
    runs, path, run_id = await finished(tmp_path, saver)
    before = await view(runs, run_id)

    restarted = process(path, saver, gated_mission(gated=False))
    after = await view(restarted, run_id)

    assert after["status"] == "completed"
    assert after["state"] == before["state"]
    assert after["state"]["report"] == "r:p1"
    assert after["error"] is None


async def test_a_failed_run_shows_its_error_code_after_a_restart(tmp_path):
    saver = durable_saver()
    runs, path, run_id = await finished(tmp_path, saver, FailingRuntime())
    before = await view(runs, run_id)

    restarted = process(path, saver, gated_mission(gated=False))
    after = await view(restarted, run_id)

    assert after["status"] == "failed"
    assert after["state"] == {}
    assert after["error"] == {
        "code": before["error"]["code"],
        "category": before["error"]["category"],
        "retryable": before["error"]["retryable"],
    }
    assert after["error"]["code"]


async def test_another_process_sees_the_result_of_a_run_it_did_not_drive(tmp_path):
    saver = durable_saver()
    path = str(tmp_path / "runs.db")
    other = process(path, saver, gated_mission(gated=False))  # 구동 전에 열어 둔 두 번째 인스턴스
    driver = process(path, saver, gated_mission(gated=False), runtime=FailingRuntime())
    failed = await driver.submit("dep-1", {"query": "q"})
    await settle(driver)
    driver.submitter.runtime = RecordingRuntime()
    completed = await driver.submit("dep-1", {"query": "q"})
    await settle(driver)

    assert (await view(other, completed.run_id))["state"]["report"] == "r:p1"
    assert (await view(other, failed.run_id))["error"]["code"]


async def test_a_volatile_checkpointer_answers_a_null_state(tmp_path):
    saver = MemorySaver()  # 종류 표시 없음 — 프로세스를 넘지 않는다
    _runs, path, run_id = await finished(tmp_path, saver)

    restarted = process(path, saver, gated_mission(gated=False))
    body = await view(restarted, run_id)

    assert body["status"] == "completed"
    assert body["state"] is None
    assert body["error"] is None


async def test_the_driving_process_answers_from_memory_as_before(tmp_path):
    runs, _path, run_id = await finished(tmp_path, durable_saver(), FailingRuntime())

    body = await view(runs, run_id)

    # 메모리 결과는 message · details 까지 싣는다 — 기록 폴백은 코드만
    assert {"code", "category", "message", "retryable"} <= body["error"].keys()


def old_run_file(path: str) -> None:
    """실패 코드 컬럼이 생기기 전의 runs 표 — 끝난 failed mission 하나."""
    conn = sqlite3.connect(path)
    conn.execute(_SCHEMA)
    conn.execute(
        "INSERT INTO runs (run_id, graph, mode, status, updated_at)"
        " VALUES ('old', 'research-pipeline', 'mission', 'failed', '2026-01-01T00:00:00+00:00')"
    )
    conn.commit()
    conn.close()


def test_an_old_run_file_reads_without_an_error_code(tmp_path):
    path = str(tmp_path / "runs.db")
    old_run_file(path)

    assert SqliteRunStore(path=path, read_only=True).get("old").error_code == ""
    record = SqliteRunStore(path=path).get("old")  # 마이그레이션
    assert (record.error_code, record.error_category, record.error_retryable) == ("", "", False)


async def test_an_old_run_file_answers_a_null_error(tmp_path):
    path = str(tmp_path / "runs.db")
    old_run_file(path)

    body = await view(process(path, durable_saver(), gated_mission(gated=False)), "old")

    assert body["status"] == "failed"
    assert body["error"] is None
    assert body["state"] == {}


async def test_unfinished_waiting_and_service_runs_add_no_keys(tmp_path):
    runs, _runtime, waiting = await parked(tmp_path)
    runs.store.upsert(RunRecord(run_id="live", graph="g", mode="mission", status="running"))
    runs.store.upsert(RunRecord(run_id="svc", graph="g", mode="service", status="stopped"))
    restarted = process(str(tmp_path / "runs.db"), durable_saver(), gated_mission())

    for run_id in (waiting, "live", "svc"):
        body = await view(restarted, run_id)
        assert "state" not in body and "error" not in body, run_id


async def test_a_driver_exception_records_internal_001(tmp_path):
    runs = process(str(tmp_path / "runs.db"), durable_saver(), gated_mission(gated=False))
    owner = runs.submitter.manager.lease.owner
    runs.store.upsert(
        RunRecord(run_id="bad", graph="g", mode="mission", status="running", owner=owner)
    )

    async def failing() -> Any:
        raise ValueError("driver failed")

    runs._drive("bad", failing)  # noqa: SLF001
    with pytest.raises(ValueError, match="driver failed"):
        await settle(runs)

    record = runs.store.get("bad")
    assert record.status == "failed"
    assert (record.error_code, record.error_category) == ("INTERNAL_001", "internal")


@pytest.mark.parametrize("make", [InMemoryRunStore, lambda: SqliteRunStore(path=":memory:")])
def test_failure_code_is_owner_bound_kept_by_updates_and_cleared_on_reopen(make):
    store: RunStore = make()
    store.upsert(
        RunRecord(
            run_id="r", graph="g", mode="mission", status="running", owner="a", lease_until=50.0
        )
    )
    kwargs = {"code": "LLM_003", "category": "model", "retryable": True}

    assert not store.record_failure("r", "b", 50.0, **kwargs)
    assert store.record_failure("r", "a", 50.0, **kwargs)
    # 핸들만 아는 갱신 (실패 코드 없음) 이 지우지 않는다
    store.upsert(
        RunRecord(
            run_id="r", graph="g", mode="mission", status="failed", owner="a", lease_until=50.0
        )
    )
    assert store.get("r").error_code == "LLM_003"
    assert store.get("r").error_retryable is True

    assert store.reopen("r", "a", 100.0, now=0.0)
    assert (store.get("r").error_code, store.get("r").error_retryable) == ("", False)


@pytest.mark.parametrize("make", [InMemoryRunStore, lambda: SqliteRunStore(path=":memory:")])
def test_a_late_failure_write_does_not_land_on_a_reopened_attempt(make):
    """같은 소유자가 다시 연 run 에 앞선 시도의 늦은 실패 코드가 얹히지 않는다."""
    store: RunStore = make()
    store.upsert(
        RunRecord(
            run_id="r", graph="g", mode="mission", status="failed", owner="a", lease_until=50.0
        )
    )
    assert store.reopen("r", "a", 100.0, now=60.0)

    late = store.record_failure("r", "a", 50.0, code="LLM_003", category="model", retryable=True)

    assert not late
    assert (store.get("r").status, store.get("r").error_code) == ("running", "")


def _versioned(version: str, *, with_report: bool) -> GraphTopology:
    """인라인 state 의 같은 그래프 — 새 버전은 report 필드와 그 출력을 지웠다."""
    fields: dict[str, Any] = {"query": {"type": "string"}, "plan": {"type": "string"}}
    researcher: dict[str, Any] = {"id": "researcher", "agent": "agents/researcher@0.1.0"}
    researcher["input_map"] = {"plan": "state.plan"}
    if with_report:
        fields["report"] = {"type": "string"}
        researcher["output_map"] = {"report": "output.report"}
    document = mission_dict(state={"fields": fields}, nodes=[NODES[0], researcher])
    document["metadata"]["version"] = version
    return GraphTopology.model_validate(document)


async def test_a_run_of_an_older_graph_version_answers_a_null_state(tmp_path):
    saver = durable_saver()
    runs = process(str(tmp_path / "runs.db"), saver, _versioned("1.0.0", with_report=True))
    record = await runs.submit("dep-1", {"query": "q"})
    await settle(runs)
    assert (await view(runs, record.run_id))["state"]["report"] == "r:p1"

    restarted = process(str(tmp_path / "runs.db"), saver, _versioned("2.0.0", with_report=False))
    body = await view(restarted, record.run_id)

    # 다른 버전으로 지은 채널은 없는 필드를 빼고 돌려준다 — 잘린 state 대신 null
    assert body["state"] is None


async def test_a_failed_run_of_an_older_graph_version_keeps_its_error(tmp_path):
    saver = durable_saver()
    v1 = _versioned("1.0.0", with_report=True)
    runs = process(str(tmp_path / "runs.db"), saver, v1, runtime=FailingRuntime())
    record = await runs.submit("dep-1", {"query": "q"})
    await settle(runs)

    restarted = process(str(tmp_path / "runs.db"), saver, _versioned("2.0.0", with_report=False))
    body = await view(restarted, record.run_id)

    assert body["state"] == {}
    assert body["error"]["code"] == "LLM_003"


async def test_a_record_without_a_graph_version_is_not_compared(tmp_path):
    saver = durable_saver()
    path = str(tmp_path / "runs.db")
    runs = process(path, saver, _versioned("1.0.0", with_report=True))
    record = await runs.submit("dep-1", {"query": "q"})
    await settle(runs)
    assert runs.store.get(record.run_id).graph_version == "1.0.0"
    conn = sqlite3.connect(path)  # 버전을 남기기 전의 옛 기록
    conn.execute("UPDATE runs SET graph_version = '' WHERE run_id = ?", (record.run_id,))
    conn.commit()
    conn.close()

    body = await view(process(path, saver, _versioned("2.0.0", with_report=False)), record.run_id)

    assert body["state"]["plan"] == "p1"
    # 대조하지 않으므로 지금 선언으로 읽힌다 (#975 와 같은 한계)
    assert "report" not in body["state"]
