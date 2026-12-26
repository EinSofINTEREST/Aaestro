"""CLI control-plane command tests.

#102 의 목적은 **다른 프로세스의 run 을 조작하는 것**이다. 그래서 이 테스트는
CLI 가 자기가 띄우지 않은 run 을 다루는 경로를 검증한다.
"""

from __future__ import annotations

import contextlib
import time

import httpx
import pytest

from aaestro.cli.control import DEFAULT_CONTROL_URL, ControlClient
from aaestro.cli.main import main
from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.orchestrator.control import create_app
from aaestro.orchestrator.runs import RunService
from aaestro.orchestrator.runstore import InMemoryRunStore, RunRecord
from aaestro.orchestrator.submit import RunSubmitter
from aaestro.runtime.nodes import SteerReceipt


def record(run_id: str = "run-1", **overrides) -> RunRecord:
    base = {
        "run_id": run_id,
        "graph": "feed-monitor",
        "mode": "service",
        "status": "running",
    }
    return RunRecord(**{**base, **overrides})


@contextlib.contextmanager
def serving(app):
    """Control Plane 앱을 loopback 에 띄운다.

    CLI 의 클라이언트는 **동기** httpx 를 쓴다 (CLI 는 async 가 아니다) —
    ASGITransport 는 async 전용이므로, 진짜 서버를 띄워 동기 HTTP 경로를
    그대로 태운다.
    """
    import threading

    import uvicorn

    # 운영 진입점과 같이 log_config=None — 기본 설정은 uvicorn 로거의 propagate 를 끄고
    # 프로세스에 남아 뒤 테스트의 로그 브리지를 비켜 간다 (#420)
    config = uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning", log_config=None)
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 10
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.02)
        assert server.started, "control plane did not start"
        port = server.servers[0].sockets[0].getsockname()[1]
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=10)


@pytest.fixture
def served():
    """run 을 읽기만 하는 Control Plane — 구동하지 않는다."""
    store = InMemoryRunStore()
    with serving(create_app(store)) as url:
        yield store, url


class FakeSteerer:
    """노드 런타임 대역 — 전달된 지시를 기록하고, 스크립트된 거절을 낸다."""

    def __init__(self) -> None:
        self.steers: list[tuple[str, str, str, str | None]] = []
        self.refusal: AaestroError | None = None

    async def steer(self, run_id, text, *, by, node=None, steer_id=None) -> SteerReceipt:
        if self.refusal is not None:
            raise self.refusal
        self.steers.append((run_id, text, by, node))
        return SteerReceipt(
            node_id=node or "planner", task_id="t-1", agent="planner", supported=True
        )


@pytest.fixture
def driven():
    """run 을 구동하는 Control Plane — 실제 `RunService` 에 노드 런타임만 대역이다."""
    store, steerer = InMemoryRunStore(), FakeSteerer()
    runs = RunService(
        catalog=None,  # type: ignore[arg-type]
        deployments=None,  # type: ignore[arg-type]
        submitter=RunSubmitter(runtime=steerer),
        store=store,
    )
    with serving(create_app(store, runs=runs)) as url:
        yield store, steerer, url


# --- 클라이언트 계약 --------------------------------------------------------------


def test_the_client_lists_runs(served):
    store, url = served
    store.upsert(record())

    listed = ControlClient(url).list_runs()

    assert [item["run_id"] for item in listed] == ["run-1"]


def test_the_client_narrows_by_mode(served):
    store, url = served
    store.upsert(record("run-m", mode="mission"))
    store.upsert(record("run-s", mode="service"))

    listed = ControlClient(url).list_runs(mode="mission")

    assert [item["run_id"] for item in listed] == ["run-m"]


def test_the_client_requests_a_drain(served):
    store, url = served
    store.upsert(record())

    result = ControlClient(url).drain("run-1")

    assert result["drain_requested"] is True
    stored = store.get("run-1")
    assert stored is not None
    assert stored.drain is True


def test_an_unknown_run_is_reported_as_not_found(served):
    _store, url = served
    with pytest.raises(AaestroError) as exc_info:
        ControlClient(url).drain("never-existed")

    assert exc_info.value.code == ErrorCode.NF_001


def test_an_unreachable_control_plane_is_not_a_raw_connection_error():
    """운영자가 보는 것이 ConnectionRefusedError 면 원인을 찾기 어렵다."""
    with pytest.raises(AaestroError) as exc_info:
        ControlClient("http://127.0.0.1:1", timeout_s=0.2).list_runs()

    assert exc_info.value.code == ErrorCode.NET_001
    assert "unreachable" in exc_info.value.message
    assert exc_info.value.retryable


# --- CLI 표면 -----------------------------------------------------------------


def test_run_list_prints_the_runs(served, capsys):
    store, url = served
    store.upsert(record())

    code = main(["--json", "run-list", "--control-url", url])

    assert code == 0
    assert "run-1" in capsys.readouterr().out


def test_run_drain_reports_that_the_stop_is_deferred(served, capsys):
    """즉시 정지로 오해하면 운영자가 곧바로 다음 조치를 한다."""
    store, url = served
    store.upsert(record())

    code = main(["run-drain", "run-1", "--control-url", url])

    assert code == 0
    printed = capsys.readouterr().out
    assert "current iteration" in printed


def test_run_drain_on_an_unknown_run_exits_nonzero(served, capsys):
    """0 을 돌려주면 운영 스크립트가 조작이 먹혔다고 믿고 넘어간다."""
    _store, url = served
    code = main(["run-drain", "never-existed", "--control-url", url])

    assert code == 1
    assert "NF_001" in capsys.readouterr().out


def test_an_unreachable_control_plane_exits_nonzero_with_guidance(capsys):
    code = main(["run-list", "--control-url", "http://127.0.0.1:1"])

    assert code == 1
    printed = capsys.readouterr().out
    assert "NET_001" in printed
    assert "unreachable" in printed


def test_resume_without_a_driver_is_reported_as_failure(served, capsys):
    """501 을 성공으로 읽으면 운영자가 재개됐다고 믿고 손을 뗀다."""
    store, url = served
    store.upsert(record(status="halted"))

    code = main(["run-resume", "run-1", "--control-url", url])

    assert code == 1


# --- 기존 명령 보존 --------------------------------------------------------------


def test_the_existing_run_command_still_takes_a_graph():
    """`run` 아래 subparser 로 넣었다면 이 형태가 깨진다."""
    from aaestro.cli.main import build_parser

    parsed = build_parser().parse_args(["run", "graphs/feed-monitor.yaml"])

    assert parsed.graph == "graphs/feed-monitor.yaml"


def test_the_default_control_url_is_used_when_unspecified():
    from aaestro.cli.main import build_parser

    parsed = build_parser().parse_args(["run-list"])

    assert parsed.control_url is None
    assert DEFAULT_CONTROL_URL.startswith("http")


# --- 프로세스 경계 (#125 의 존재 이유) ---------------------------------------------


class EchoRuntime:
    """노드를 빈 출력으로 완료시키는 runtime 대역."""

    async def invoke(self, node, task):
        from aaestro.core.agent import TaskResult

        return TaskResult.completed(task, output={})


async def _no_wait(_seconds: float) -> None:
    return None


def test_a_cli_drain_stops_a_run_started_elsewhere(tmp_path):
    """#125 완료 조건 — 프로세스 A 의 run 을 B 의 CLI 로 멈춘다.

    A(구동)와 B(CLI)는 **별개의 저장소 연결**을 쓴다. 하나를 공유하면 경계를
    넘는지 알 수 없다.
    """
    import asyncio
    import threading

    import uvicorn

    from aaestro.orchestrator.builder import build_graph
    from aaestro.orchestrator.run import RunManager, RunStatus, ServiceRunner
    from aaestro.orchestrator.runstore import SqliteRunStore
    from tests.fixtures.topologies import make_service

    path = tmp_path / "runs.db"
    driver = SqliteRunStore(path=path)  # 프로세스 A — run 을 구동한다
    serving = SqliteRunStore(path=path)  # Control Plane 이 보는 창구
    config = uvicorn.Config(
        create_app(serving), host="127.0.0.1", port=0, log_level="warning", log_config=None
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 10
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.02)
        assert server.started
        port = server.servers[0].sockets[0].getsockname()[1]

        topology = make_service()
        handle = RunManager(store=driver).acquire(topology)
        runner = ServiceRunner(
            topology, build_graph(topology, EchoRuntime()), sleep=_no_wait, store=driver
        )

        # 프로세스 B — CLI 로 drain 을 요청한다
        code = main(["run-drain", handle.run_id, "--control-url", f"http://127.0.0.1:{port}"])
        assert code == 0

        # 프로세스 A 의 루프가 그것을 읽고 멈춘다
        asyncio.run(runner.run(handle, {"feeds": []}, max_iterations=50))

        assert handle.status is RunStatus.STOPPED
        assert handle.iteration == 0
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        driver.close()
        serving.close()


def test_a_cli_list_shows_a_run_started_elsewhere(tmp_path):
    """운영자가 자기가 띄우지 않은 run 을 볼 수 없으면 조작할 대상도 모른다."""
    import threading

    import uvicorn

    from aaestro.orchestrator.runstore import SqliteRunStore

    path = tmp_path / "runs.db"
    driver = SqliteRunStore(path=path)
    serving = SqliteRunStore(path=path)
    config = uvicorn.Config(
        create_app(serving), host="127.0.0.1", port=0, log_level="warning", log_config=None
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 10
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.02)
        assert server.started
        port = server.servers[0].sockets[0].getsockname()[1]

        driver.upsert(record("run-elsewhere", mode="service"))

        listed = ControlClient(f"http://127.0.0.1:{port}").list_runs()

        assert [item["run_id"] for item in listed] == ["run-elsewhere"]
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        driver.close()
        serving.close()


def test_a_missing_list_endpoint_is_not_reported_as_an_unknown_run(served):
    """목록 조회에는 run id 가 없다 — 그 404 는 엔드포인트 부재를 뜻한다.

    둘을 뭉개면 운영자가 없는 run 을 찾아 헤맨다 (버전이 안 맞는 Control Plane).
    """
    _store, url = served

    with pytest.raises(AaestroError) as exc_info:
        # 이 Control Plane 에 없는 경로 — 구버전 서버를 흉내낸다
        ControlClient(url)._request("GET", "/v1/nonexistent", run_scoped=False)

    assert exc_info.value.code != ErrorCode.NF_001


def test_a_missing_run_is_still_reported_as_not_found(served):
    """run 지정 경로의 404 는 그대로 NF_001 이어야 한다."""
    _store, url = served

    with pytest.raises(AaestroError) as exc_info:
        ControlClient(url).get_run("never-existed")

    assert exc_info.value.code == ErrorCode.NF_001


# --- CLI 로 재개 (#125 세 번째 완료 조건) --------------------------------------------


class FailingRuntime:
    """항상 실패하는 runtime 대역 — GRAPH_005 로 정지시키기 위해."""

    async def invoke(self, node, task):
        from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode

        raise AaestroError(
            category=ErrorCategory.GRAPH,
            code=ErrorCode.GRAPH_002,
            message="node execution failed",
        )


async def test_a_cli_resume_continues_from_the_next_iteration(tmp_path):
    """#125 완료 조건 — 재개가 **마지막 iteration 다음부터** 이어져야 한다.

    실패한 회차를 다시 돌리면 부수효과가 겹친다. 그것을 checkpoint thread 로
    확인한다 — 상태 값만 보면 이어졌는지 다시 돌았는지 구분되지 않는다.

    구동 프로세스(submitter)와 CLI 는 **실제 HTTP** 로만 이어진다.
    """
    import asyncio

    import uvicorn
    from langgraph.checkpoint.memory import MemorySaver

    from aaestro.orchestrator.run import RunStatus
    from aaestro.orchestrator.submit import RunSubmitter
    from tests.fixtures.topologies import make_service

    async def no_sleep(_seconds: float) -> None:
        return None

    topology = make_service(
        service={"idle": {"min_delay_s": 1, "max_delay_s": 2}, "max_failure_streak": 1}
    )
    checkpointer = MemorySaver()
    submitter = RunSubmitter(runtime=FailingRuntime(), checkpointer=checkpointer)

    halted = await submitter.start_service(
        topology, {"feeds": []}, run_id="svc-cli", max_iterations=5, sleep=no_sleep
    )
    await asyncio.wait_for(submitter.services[halted.run_id], timeout=10)
    assert halted.status is RunStatus.HALTED

    # 원인이 해소된 상태로 재개한다 (05 Incident Response)
    submitter.runtime = EchoRuntime()

    async def resume(run_id: str):
        return await submitter.resume_service(
            topology, run_id, max_iterations=halted.iteration + 1, sleep=no_sleep
        )

    store = InMemoryRunStore()
    store.upsert(record(halted.run_id, mode="service", status="halted"))

    # 서버는 이 테스트의 루프에서 돌고, CLI 는 별도 스레드에서 동기 HTTP 로 부른다 —
    # resume 핸들러가 submitter 와 같은 루프에 있어야 태스크를 이어받을 수 있다
    config = uvicorn.Config(
        create_app(store, resume=resume),
        host="127.0.0.1",
        port=0,
        log_level="warning",
        log_config=None,
    )
    server = uvicorn.Server(config)
    serving = asyncio.create_task(server.serve())
    try:
        deadline = time.monotonic() + 10
        # uvicorn 은 기동 완료를 bool 로만 노출한다 — 기다릴 Event 가 없다
        while not server.started and time.monotonic() < deadline:  # noqa: ASYNC110
            await asyncio.sleep(0.02)
        assert server.started
        port = server.servers[0].sockets[0].getsockname()[1]

        code = await asyncio.to_thread(
            main, ["run-resume", halted.run_id, "--control-url", f"http://127.0.0.1:{port}"]
        )
        assert code == 0

        # 완료된 run 은 services 에서 pop 된다 — 인덱싱하면 빨리 끝난 회차에서
        # KeyError 로 간헐 실패한다. 남아 있을 때만 기다린다
        resumed_id = f"{halted.run_id}:resumed"
        running = submitter.services.get(resumed_id)
        if running is not None:
            await asyncio.wait_for(running, timeout=10)
    finally:
        server.should_exit = True
        await asyncio.wait_for(serving, timeout=10)

    resumed = submitter.manager.get(resumed_id)
    assert resumed.iteration == halted.iteration + 1

    # 재개분이 연 checkpoint thread 는 실패했던 회차 **다음** 이어야 한다
    threads = {
        item.config["configurable"]["thread_id"]
        for item in checkpointer.list(None)
        if item.config.get("configurable", {}).get("thread_id", "").startswith(resumed_id)
    }
    assert threads == {f"{resumed_id}:{halted.iteration}"}


# --- steer (#364) ---------------------------------------------------------------


def test_run_steer_forwards_the_instruction_and_says_it_is_only_queued(driven, capsys):
    """반영으로 오해하면 운영자가 결과를 기다리지 않고 떠난다."""
    store, steerer, url = driven
    store.upsert(record(mode="mission"))

    code = main(["run-steer", "run-1", "look at 2024", "--control-url", url])

    assert code == 0
    assert steerer.steers == [("run-1", "look at 2024", "operator", None)]
    printed = capsys.readouterr().out
    assert "queued" in printed and "next turn boundary" in printed


def test_run_steer_passes_the_node_and_the_issuer(driven):
    store, steerer, url = driven
    store.upsert(record(mode="mission"))

    code = main(
        ["run-steer", "run-1", "go", "--node", "writer", "--by", "alice", "--control-url", url]
    )

    assert code == 0
    assert steerer.steers == [("run-1", "go", "alice", "writer")]


def test_run_steer_on_an_unknown_run_exits_nonzero(driven, capsys):
    _store, steerer, url = driven

    code = main(["run-steer", "never-existed", "go", "--control-url", url])

    assert code == 1
    assert "NF_001" in capsys.readouterr().out
    assert steerer.steers == []


def test_run_steer_against_a_control_plane_that_drives_nothing_exits_nonzero(served, capsys):
    """501 을 성공으로 읽으면 운영 스크립트가 지시가 들어간 줄 안다."""
    store, url = served
    store.upsert(record(mode="mission"))

    code = main(["run-steer", "run-1", "go", "--control-url", url])

    assert code == 1
    assert "does not drive the run" in capsys.readouterr().out


def test_run_steer_on_a_run_with_nothing_in_flight_does_not_call_it_unknown(driven, capsys):
    """steer 의 404 는 셋이다 — 가장 흔한 것은 "run 은 있는데 지금 도는 태스크가 없다" 다."""
    store, steerer, url = driven
    store.upsert(record(mode="mission"))
    steerer.refusal = AaestroError(
        category=ErrorCategory.NOT_FOUND,
        code=ErrorCode.NF_001,
        message="run has no in-flight task to steer",
        details={"run_id": "run-1", "node_id": "writer"},
    )

    code = main(["--json", "run-steer", "run-1", "go", "--node", "writer", "--control-url", url])

    assert code == 1
    printed = capsys.readouterr().out
    assert "run has no in-flight task to steer" in printed
    assert "unknown run" not in printed
    assert '"node_id": "writer"' in printed and "NF_001" in printed


def test_run_steer_shows_which_nodes_are_running_when_it_has_to_choose(driven, capsys):
    """사유가 details 에 있다 — 옮기지 않으면 운영자가 어느 노드를 지목할지 모른다."""
    store, steerer, url = driven
    store.upsert(record(mode="mission"))
    steerer.refusal = AaestroError(
        category=ErrorCategory.VALIDATION,
        code=ErrorCode.VAL_002,
        message="several nodes are running, name the node to steer",
        details={"run_id": "run-1", "running": ["planner", "writer"]},
    )

    code = main(["--json", "run-steer", "run-1", "go", "--control-url", url])

    assert code == 1
    printed = capsys.readouterr().out
    assert "planner" in printed and "writer" in printed and "VAL_002" in printed


@pytest.mark.parametrize("command", ["run-drain", "run-resume", "run-steer"])
def test_only_run_list_takes_a_mode(command, capsys):
    """조용히 무시되는 인자를 받으면 운영자는 좁혀졌다고 믿는다 — argparse 가 거절한다."""
    arguments = [command, "run-1", *(["go"] if command == "run-steer" else []), "--mode", "service"]

    with pytest.raises(SystemExit) as exc_info:
        main(arguments)

    assert exc_info.value.code == 2
    assert "--mode" in capsys.readouterr().err


@pytest.mark.parametrize("command", ["run-list", "run-drain", "run-resume"])
def test_only_run_steer_takes_a_node_and_an_issuer(command):
    arguments = [command, *([] if command == "run-list" else ["run-1"]), "--by", "alice"]

    with pytest.raises(SystemExit) as exc_info:
        main(arguments)

    assert exc_info.value.code == 2


@pytest.mark.parametrize("bad", [".", ".."])
def test_account_and_invite_routes_refuse_dot_segments_before_sending(bad):
    # 닿지 않는 주소 — 요청이 나갔다면 NET_001 이다. VAL_002 면 보내기 전에 거절한 것
    client = ControlClient("http://127.0.0.1:1", timeout_s=0.2)
    for call in (
        lambda: client.set_account_active(bad, active=False),
        lambda: client.set_account_active(bad, active=True),
        lambda: client.revoke_invite(bad),
    ):
        with pytest.raises(AaestroError) as exc_info:
            call()
        assert exc_info.value.code == ErrorCode.VAL_002
        assert exc_info.value.details["reason"] == "not_a_segment"


@pytest.mark.parametrize(
    ("sent", "kept"), [(True, True), (False, False), ("yes", False), (None, False)]
)
def test_a_server_failure_keeps_its_boolean_retryable(monkeypatch, sent, kept):
    """발급 키 충돌 (STOR_003, retryable) 이 CLI 에서 재시도 불가로 바뀌지 않는다 (#1133)."""
    error = {"category": "storage", "code": "STOR_003", "message": "taken"}
    if sent is not None:
        error["retryable"] = sent
    monkeypatch.setattr(
        httpx, "request", lambda *a, **k: httpx.Response(503, json={"error": error})
    )

    with pytest.raises(AaestroError) as exc_info:
        ControlClient("http://cp").create_agent({"kind": "Agent"})

    assert exc_info.value.code == "STOR_003"
    assert exc_info.value.retryable is kept


def test_resume_without_a_driver_restores_graph_001_from_the_typed_501(served):
    """501 본문이 봉투라 CLI 가 category · code · message 를 그대로 복원한다 (#1178)."""
    store, url = served
    store.upsert(record(status="halted"))

    with pytest.raises(AaestroError) as caught:
        ControlClient(url).resume("run-1")

    assert (caught.value.category, caught.value.code) == (ErrorCategory.GRAPH, ErrorCode.GRAPH_001)
    assert "does not drive the run" in caught.value.message


def test_failed_with_server_details_carries_the_501_run_id(served):
    from aaestro.cli.control import _failed

    store, url = served
    store.upsert(record(status="halted"))
    response = httpx.post(f"{url}/v1/runs/run-1/resume")

    err = _failed(url, response, run_scoped=True, server_details=True)

    assert response.status_code == 501
    assert (err.category, err.code) == (ErrorCategory.GRAPH, ErrorCode.GRAPH_001)
    assert err.details["run_id"] == "run-1"


def test_grant_commands_call_the_pending_grant_routes(monkeypatch, capsys):
    sent: list[tuple[str, str]] = []

    def fake(method, target, **kwargs):
        sent.append((method, target.removeprefix("http://cp")))
        return httpx.Response(
            200, json={"pending_grants": []}, request=httpx.Request(method, target)
        )

    monkeypatch.setattr("aaestro.cli.control.httpx.request", fake)
    base = ["--control-url", "http://cp", "--control-token", "t"]

    codes = [
        main(["grant-pending", *base]),
        main(["grant-approve", "rule-1", *base]),
        main(["grant-reject", "rule-1", *base]),
    ]

    assert codes == [0, 0, 0]
    assert sent == [
        ("GET", "/v1/access/pending-grants"),
        ("POST", "/v1/access/rules/rule-1/approve"),
        ("DELETE", "/v1/access/rules/rule-1"),
    ]


def test_grant_commands_show_in_help(capsys):
    with pytest.raises(SystemExit):
        main(["--help"])
    out = capsys.readouterr().out
    assert all(name in out for name in ("grant-pending", "grant-approve", "grant-reject"))


@pytest.mark.parametrize(
    ("status", "code", "details"),
    [
        (409, "ACC_004", {}),
        (404, "NF_001", {"missing": "agent", "agent": "worker"}),
    ],
)
def test_grant_approve_failure_exits_failed_and_prints_the_server_reason(
    monkeypatch, capsys, status, code, details
):
    def fake(method, target, **kwargs):
        body = {
            "error": {"code": code, "category": "forbidden", "message": "no", "details": details}
        }
        return httpx.Response(status, json=body, request=httpx.Request(method, target))

    monkeypatch.setattr("aaestro.cli.control.httpx.request", fake)

    exit_code = main(["--json", "grant-approve", "rule-1", "--control-url", "http://cp"])

    printed = capsys.readouterr().out
    assert exit_code == 1
    assert f'"error_code": "{code}"' in printed
    assert all(f'"{key}": "{value}"' in printed for key, value in details.items())


@pytest.mark.parametrize(
    "url",
    [
        "http://localhost:bad",
        "http://[::1",
        "ftp://h",
        "localhost:8080",
        "http://user:pw@127.0.0.1:1",
        "http://127.0.0.1:1?x=1",
        "http://127.0.0.1:1#f",
    ],
)
def test_request_with_a_bad_control_url_is_cfg_001_without_the_value(url):
    with pytest.raises(AaestroError) as caught:
        ControlClient(url, token="operator-token").list_runs()

    err = caught.value
    assert (err.category, err.code) == (ErrorCategory.CONFIG, ErrorCode.CFG_001)
    assert err.details == {"field": "control_url"}
    assert "127.0.0.1" not in str(err) and "pw" not in str(err)
    # InvalidURL 의 메시지는 입력을 되비추므로 체인이 남으면 traceback 으로 샌다
    assert err.__cause__ is None and err.__context__ is None


def test_request_to_a_closed_port_stays_net_001():
    with pytest.raises(AaestroError) as caught:
        ControlClient("http://127.0.0.1:1").list_runs()

    assert caught.value.code == ErrorCode.NET_001
