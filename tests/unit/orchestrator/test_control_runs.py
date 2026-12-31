"""Run submission routes (#244)."""

from __future__ import annotations

import contextlib

import httpx
import pytest
from langgraph.checkpoint.memory import MemorySaver

from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.core.topology import GraphMode
from aaestro.orchestrator.control import create_app
from aaestro.orchestrator.run import RunStatus
from aaestro.orchestrator.runs import RunService
from aaestro.orchestrator.runstore import WAITING_HUMAN, Gate, InMemoryRunStore, RunRecord
from aaestro.orchestrator.submit import RunResult, RunSubmitter
from tests.fixtures.waiting import until


class FakeRuns:
    feedback = None  # 피드백 라우트 없음 (#1090)

    def __init__(self, store: InMemoryRunStore) -> None:
        self.store = store
        self.submitted: list[tuple[str, dict, str | None]] = []
        self.results: dict[str, RunResult] = {}
        self.closed = False

    async def submit(
        self, deployment_id, initial_state, *, mode=None, run_id=None, submitted_by="operator"
    ) -> RunRecord:
        if deployment_id == "dep-nope":
            raise AaestroError(
                category=ErrorCategory.NOT_FOUND,
                code=ErrorCode.NF_001,
                message="unknown deployment",
            )
        self.submitted.append((deployment_id, dict(initial_state), mode))
        record = RunRecord(run_id=run_id or "run-new", graph="g", mode="mission", status="running")
        self.store.upsert(record)
        return record

    async def resume(self, run_id) -> RunRecord:
        if run_id == "stopped":
            raise AaestroError(
                category=ErrorCategory.GRAPH,
                code=ErrorCode.GRAPH_006,
                message="only a halted run can be resumed",
            )
        record = RunRecord(run_id=run_id, graph="g", mode="service", status="running")
        self.store.upsert(record)
        return record

    def result_of(self, run_id):
        return self.results.get(run_id)

    async def ended_result(self, record):
        return None  # 기록 · checkpoint 폴백 (#1079) 은 test_ended_run_results 가 본다

    async def open(self) -> None:
        pass

    async def close(self) -> None:
        self.closed = True


@pytest.fixture
def store() -> InMemoryRunStore:
    return InMemoryRunStore()


@pytest.fixture
def runs(store) -> FakeRuns:
    return FakeRuns(store)


@pytest.fixture
async def api(store, runs):
    app = create_app(store, runs=runs)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://cp"
    ) as client:
        yield client


async def test_post_submits_and_returns_202_immediately(api, runs):
    response = await api.post("/v1/runs", json={"deployment_id": "dep-1", "input": {"query": "q"}})

    assert response.status_code == 202
    assert response.json()["run_id"] == "run-new" and response.json()["status"] == "running"
    assert runs.submitted == [("dep-1", {"query": "q"}, None)]


async def test_post_with_an_unknown_deployment_is_404(api):
    response = await api.post("/v1/runs", json={"deployment_id": "dep-nope"})

    assert response.status_code == 404
    assert response.json()["error"]["code"] == ErrorCode.NF_001


async def test_post_with_a_bad_body_is_400_val_002(api):
    response = await api.post("/v1/runs", json={"input": {}})

    assert response.status_code == 400
    assert response.json()["error"]["code"] == ErrorCode.VAL_002


async def test_post_with_a_misspelled_key_is_400_not_ignored(api):
    response = await api.post("/v1/runs", json={"deployment_id": "dep-1", "inputs": {"q": 1}})

    assert response.status_code == 400
    error = response.json()["error"]
    assert error["code"] == ErrorCode.VAL_002
    assert [e["field"] for e in error["details"]["errors"]] == ["inputs"]


async def test_get_shows_the_final_state_once_the_run_finished(api, store, runs):
    store.upsert(RunRecord(run_id="run-1", graph="g", mode="mission", status="completed"))
    runs.results["run-1"] = RunResult(
        run_id="run-1",
        graph="g",
        mode=GraphMode.MISSION,
        status=RunStatus.COMPLETED,
        state={"report": "done"},
    )

    body = (await api.get("/v1/runs/run-1")).json()

    assert body["status"] == "completed" and body["state"] == {"report": "done"}
    assert body["error"] is None


async def test_get_of_a_running_run_has_no_state_yet(api, store):
    store.upsert(RunRecord(run_id="run-1", graph="g", mode="mission", status="running"))

    body = (await api.get("/v1/runs/run-1")).json()

    assert body["status"] == "running" and "state" not in body


async def test_resume_is_driven_by_the_run_service(api, store):
    """501 이던 자리 — 이 프로세스가 구동 프로세스가 됐다."""
    store.upsert(RunRecord(run_id="halted", graph="g", mode="service", status="halted"))

    response = await api.post("/v1/runs/halted/resume")

    assert response.status_code == 200
    assert response.json()["run_id"] == "halted" and response.json()["status"] == "resumed"


async def test_shutdown_closes_the_run_service(store, runs):
    app = create_app(store, runs=runs)
    async with app.router.lifespan_context(app):
        pass

    assert runs.closed


def _served_runs(store, checkpointer) -> RunService:
    return RunService(
        catalog=None,  # type: ignore[arg-type]
        deployments=None,  # type: ignore[arg-type]
        submitter=RunSubmitter(runtime=object()),  # type: ignore[arg-type]
        store=store,
        checkpointer=checkpointer,
    )


async def test_the_lifespan_opens_the_checkpointer_and_closes_it_after_the_runs(store):
    """커넥션은 연 이벤트 루프에 묶인다 — 서버의 lifespan 이 열고, 드라이버가 멈춘 뒤 닫는다."""
    events: list[str] = []
    saver = MemorySaver()

    @contextlib.asynccontextmanager
    async def checkpointer():
        events.append("open")
        yield saver
        events.append("close")

    runs = _served_runs(store, checkpointer())
    app = create_app(store, runs=runs)

    async with app.router.lifespan_context(app):
        assert runs.submitter.checkpointer is saver, (
            "lifespan 이 열지 않으면 run 이 저장되지 않는다"
        )
        assert events == ["open"]

    assert events == ["open", "close"]


async def test_the_lifespan_runs_the_approval_sweeper_and_stops_it_on_shutdown(store):
    """#1004 — 앱이 뜨면 만료된 게이트를 닫고, 내려가면 주기 태스크가 남지 않는다."""
    gate = Gate(
        gate_id="g-1", node_id="n", kind="before", iteration=1, requested_at=0.0, deadline=1.0
    )
    store.upsert(
        RunRecord(run_id="parked", graph="g", mode="mission", status=WAITING_HUMAN, gate=gate)
    )
    runs = _served_runs(store, None)
    app = create_app(store, runs=runs)

    async with app.router.lifespan_context(app):
        # 훑기의 저장소 호출은 루프 밖이다 (#996) — 회차를 세지 않고 닫힐 때까지 기다린다
        await until(lambda: store.get("parked").status == "stopped")
        sweeper = runs._sweeper
        assert sweeper is not None and not sweeper.done()

    assert sweeper.cancelled()
    assert runs._sweeper is None


async def test_an_unreachable_checkpointer_fails_the_startup_with_one_line(store):
    """첫 run 이 아니라 기동이 실패한다 — 저장소 없이 run 을 받으면 재개를 약속할 수 없다."""
    from structlog.testing import capture_logs

    @contextlib.asynccontextmanager
    async def checkpointer():
        raise AaestroError(
            category=ErrorCategory.STORAGE,
            code=ErrorCode.STOR_002,
            message="checkpoint store unavailable",
        )
        yield  # pragma: no cover

    runs = _served_runs(store, checkpointer())
    app = create_app(store, runs=runs)

    with capture_logs() as logs, pytest.raises(SystemExit):
        async with app.router.lifespan_context(app):
            pass  # pragma: no cover

    assert [(e["log_level"], e["error_code"]) for e in logs if "error_code" in e] == [
        ("critical", ErrorCode.STOR_002)
    ]


async def test_close_stops_the_services_before_the_checkpointer_closes(store):
    """정지 중의 마지막 저장이 커넥션을 쓴다 — 닫는 순서가 바뀌면 그 저장이 닫힌 커넥션에 닿는다."""
    events: list[str] = []

    @contextlib.asynccontextmanager
    async def checkpointer():
        yield MemorySaver()
        events.append("close")

    async def stop_services() -> None:
        events.append("stop")

    runs = _served_runs(store, checkpointer())
    runs.submitter.stop_services = stop_services  # type: ignore[method-assign]

    await runs.open()
    await runs.close()

    assert events == ["stop", "close"]


async def test_a_failed_reattach_still_closes_the_runs(store):
    """열린 checkpointer 가 기동 실패에 새지 않는다 — reattach 가 실패해도 lifespan 이 닫는다."""

    class FailingDeployments:
        async def reattach(self) -> None:
            raise RuntimeError("docker unreachable")

    runs = FakeRuns(store)
    app = create_app(store, runs=runs, deployments=FailingDeployments())  # type: ignore[arg-type]

    with pytest.raises(RuntimeError):
        async with app.router.lifespan_context(app):
            pass  # pragma: no cover

    assert runs.closed


async def test_resuming_a_run_that_is_not_halted_is_409(api, store):
    """#256 — 서버 잘못이 아니다. 운영자는 재개 대신 새로 제출하면 된다."""
    store.upsert(RunRecord(run_id="stopped", graph="g", mode="service", status="stopped"))

    response = await api.post("/v1/runs/stopped/resume")

    assert response.status_code == 409
    assert response.json()["error"]["code"] == ErrorCode.GRAPH_006


async def test_post_with_a_direct_run_id_is_400_and_nothing_is_submitted(api, runs):
    """`direct-` 는 runtime 이 direct 태스크에 발급하는 접두사다 — 그래프 run 에 주면 steer 가
    direct 표로 가고 run space 도 없다 (#763)."""
    response = await api.post("/v1/runs", json={"deployment_id": "dep-1", "run_id": "direct-abc"})

    assert response.status_code == 400
    error = response.json()["error"]
    assert error["code"] == ErrorCode.VAL_002
    assert [e["field"] for e in error["details"]["errors"]] == ["run_id"]
    assert "direct-abc" not in response.text
    assert runs.submitted == []


@pytest.mark.parametrize("run_id", ["run\nx", "", "a" * 129, " run-1"])
async def test_post_with_a_malformed_run_id_is_400_and_nothing_is_submitted(api, runs, run_id):
    """호출자가 고른 id 는 로그 · 키로 쓰인다 — 식별자 규칙으로 거절하고 값은 싣지 않는다."""
    response = await api.post("/v1/runs", json={"deployment_id": "dep-1", "run_id": run_id})

    assert response.status_code == 400
    error = response.json()["error"]
    assert error["code"] == ErrorCode.VAL_002
    assert [e["field"] for e in error["details"]["errors"]] == ["run_id"]
    if run_id.strip():
        # 본문 원문이 아니라 해석한 값으로 본다 — JSON 은 개행을 `\\n` 으로 이스케이프한다
        assert not [text for text in _strings(response.json()) if run_id in text]
    assert runs.submitted == []


def _strings(value: object) -> list[str]:
    """JSON 값 안의 모든 문자열 (키 포함)."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [s for k, v in value.items() for s in (k, *_strings(v))]
    if isinstance(value, list):
        return [s for item in value for s in _strings(item)]
    return []


async def test_post_with_a_chosen_run_id_still_submits(api, runs):
    response = await api.post("/v1/runs", json={"deployment_id": "dep-1", "run_id": "run-direct"})

    assert response.status_code == 202
    assert response.json()["run_id"] == "run-direct"
