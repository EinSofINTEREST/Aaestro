"""`aaestro agent-invoke` — direct 요청을 control plane 경유로 보낸다 (#750).

진짜 control plane 을 loopback 에 띄우고 (CLI 는 동기 httpx), 에이전트만 대역으로 둔다.
"""

from __future__ import annotations

import json

import httpx
import pytest

from aaestro.cli.main import main
from aaestro.core.agent import CONTROL_OVERHEAD_S, TaskResult, TaskStatus
from aaestro.orchestrator.control import create_app
from aaestro.orchestrator.runstore import InMemoryRunStore
from aaestro.runtime.direct import DirectDispatcher
from tests.unit.cli.test_control import serving


class Replica:
    """레플리카 대역 — 받은 태스크를 남기고 스크립트된 상태로 답한다."""

    def __init__(self, status: TaskStatus = TaskStatus.COMPLETED) -> None:
        self.status = status
        self.received = []

    async def invoke(self, request):
        self.received.append(request)
        return TaskResult(task_id=request.task_id, status=self.status, output={"echo": True})


class Launcher:
    def __init__(self, replica: Replica) -> None:
        self._replica = replica
        self.routed_to: list[str | None] = []

    def replicas_of(self, agent, *, deployment=None):
        return [self._replica] if agent == "planner" else []

    def route(self, agent, *, deployment=None):
        self.routed_to.append(deployment)
        return self._replica


@pytest.fixture
def replica() -> Replica:
    return Replica()


@pytest.fixture
def url(replica):
    with serving(create_app(InMemoryRunStore(), direct=DirectDispatcher(Launcher(replica)))) as url:
        yield url


def test_agent_invoke_prints_the_result_and_exits_zero(url, replica, capsys):
    code = main(
        ["--json", "agent-invoke", "planner", "--input", '{"q": "hi"}', "--control-url", url]
    )

    assert code == 0
    printed = json.loads(capsys.readouterr().out)
    [sent] = replica.received
    assert sent.input == {"q": "hi"}
    assert printed == {
        "run_id": sent.run_id,
        "task_id": sent.task_id,
        "agent": "planner",
        "status": "completed",
        "output": {"echo": True},
        "usage": printed["usage"],
        "error": None,
    }


def test_agent_invoke_that_does_not_complete_exits_nonzero(capsys):
    replica = Replica(TaskStatus.CANCELED)
    app = create_app(InMemoryRunStore(), direct=DirectDispatcher(Launcher(replica)))
    with serving(app) as url:
        code = main(["--json", "agent-invoke", "planner", "--control-url", url])

    assert code == 1
    assert json.loads(capsys.readouterr().out)["status"] == "canceled"


def test_agent_invoke_on_an_undeployed_agent_is_nf_001(url, replica, capsys):
    code = main(["--json", "agent-invoke", "writer", "--control-url", url])

    assert code == 1
    printed = json.loads(capsys.readouterr().out)
    assert (printed["status"], printed["error_code"]) == ("failed", "NF_001")
    assert replica.received == []


@pytest.mark.parametrize("raw", ["{broken", "[1, 2]"])
def test_a_broken_input_is_a_usage_error_without_a_traceback(raw, capsys):
    with pytest.raises(SystemExit) as exited:
        main(["agent-invoke", "planner", "--input", raw])

    assert exited.value.code == 2
    err = capsys.readouterr().err
    assert "usage:" in err and "Traceback" not in err


DEEP = '{"a":' + "[" * 20000 + "]" * 20000 + "}"


@pytest.mark.parametrize("command", [["agent-invoke", "planner"], ["run", "--deployment", "d"]])
def test_a_deeply_nested_input_is_a_usage_error_and_nothing_is_sent(command, capsys, monkeypatch):
    sent: list[object] = []
    monkeypatch.setattr("aaestro.cli.control.httpx.request", lambda *a, **k: sent.append(a))

    with pytest.raises(SystemExit) as exited:
        main([*command, "--input", DEEP, "--control-url", "http://127.0.0.1:9"])

    assert exited.value.code == 2
    err = capsys.readouterr().err
    assert "usage:" in err and "nested too deeply" in err and "Traceback" not in err
    assert sent == []


NON_FINITE = [
    '{"a": NaN}',
    '{"a": Infinity}',
    '{"a": -Infinity}',
    '{"a": 1e400}',
    '{"a": {"b": [1, NaN]}}',
]


@pytest.mark.parametrize("command", [["agent-invoke", "planner"], ["run", "--deployment", "d"]])
@pytest.mark.parametrize("raw", NON_FINITE)
def test_a_non_finite_number_is_a_usage_error_and_nothing_is_sent(
    command, raw, capsys, monkeypatch
):
    """엄격 JSON 이 거절할 수 (NaN · inf) 는 요청 직렬화에서 traceback 이 되기 전에 막는다."""
    sent: list[object] = []
    monkeypatch.setattr("aaestro.cli.control.httpx.request", lambda *a, **k: sent.append(a))

    with pytest.raises(SystemExit) as exited:
        main([*command, "--input", raw, "--control-url", "http://127.0.0.1:9"])

    assert exited.value.code == 2
    err = capsys.readouterr().err
    assert "usage:" in err and "non-finite" in err and "Traceback" not in err
    assert sent == []


@pytest.mark.parametrize("command", [["agent-invoke", "planner"], ["run", "--deployment", "d"]])
@pytest.mark.parametrize("raw", ['{"q": "\\ud800"}', '{"\\udc00": 1}'])
def test_a_lone_surrogate_is_a_usage_error_and_nothing_is_sent(command, raw, capsys, monkeypatch):
    """짝 없는 surrogate 는 UTF-8 로 인코딩되지 않는다 — 요청 직렬화 traceback 전에 막는다."""
    sent: list[object] = []
    monkeypatch.setattr("aaestro.cli.control.httpx.request", lambda *a, **k: sent.append(a))

    with pytest.raises(SystemExit) as exited:
        main([*command, "--input", raw, "--control-url", "http://127.0.0.1:9"])

    assert exited.value.code == 2
    err = capsys.readouterr().err
    assert "usage:" in err and "unicode" in err and "Traceback" not in err
    assert sent == []


def test_omitted_options_are_not_sent_and_given_ones_are(url, replica, monkeypatch):
    bodies: list[dict] = []
    real = httpx.request

    def recording(method, target, **kwargs):
        bodies.append(kwargs.get("json"))
        return real(method, target, **kwargs)

    monkeypatch.setattr("aaestro.cli.control.httpx.request", recording)
    main(["agent-invoke", "planner", "--control-url", url])
    main(["agent-invoke", "planner", "--control-url", url, "--max-turns", "3", "--locale", "ko"])

    assert bodies == [{"input": {}}, {"input": {}, "config": {"max_turns": 3, "locale": "ko"}}]
    assert (replica.received[1].config.max_turns, replica.received[1].config.locale) == (3, "ko")


def test_a_long_task_timeout_extends_the_request_wait(url, replica, monkeypatch):
    waits: list[float] = []
    real = httpx.request

    def recording(method, target, **kwargs):
        waits.append(kwargs["timeout"])
        return real(method, target, **kwargs)

    monkeypatch.setattr("aaestro.cli.control.httpx.request", recording)
    code = main(["agent-invoke", "planner", "--control-url", url, "--timeout-s", "900"])

    assert code == 0
    assert waits == [900 + 2 * CONTROL_OVERHEAD_S]
    # control plane 은 에이전트를 900 + CONTROL_OVERHEAD_S 까지 기다린다 — CLI 가 먼저 끊지 않는다
    assert waits[0] > 900 + CONTROL_OVERHEAD_S
    assert replica.received[0].config.timeout_s == 900


def test_the_largest_accepted_timeout_does_not_break_the_request_wait(url, replica):
    code = main(["agent-invoke", "planner", "--control-url", url, "--timeout-s", "604800"])

    assert code == 0
    assert replica.received[0].config.timeout_s == 604800


@pytest.mark.parametrize(
    "option",
    [
        ["--timeout-s", "-100"],
        ["--timeout-s", "0"],
        ["--timeout-s", "nan"],
        ["--timeout-s", "inf"],
        ["--timeout-s", "1e308"],
        ["--max-turns", "0"],
        ["--max-turns", "-1"],
        ["--max-turns", "1.5"],
    ],
)
def test_an_out_of_range_limit_is_a_usage_error_and_nothing_is_sent(url, replica, option, capsys):
    with pytest.raises(SystemExit) as exited:
        main(["agent-invoke", "planner", "--control-url", url, *option])

    assert exited.value.code == 2
    err = capsys.readouterr().err
    assert "usage:" in err and "Traceback" not in err
    assert replica.received == []


def test_the_deployment_selector_reaches_the_launcher(replica):
    """#476 — 같은 에이전트를 여러 배포가 띄우면 CLI ``--deployment`` 가 `?deployment=` 로 간다."""
    launcher = Launcher(replica)
    with serving(create_app(InMemoryRunStore(), direct=DirectDispatcher(launcher))) as url:
        main(["agent-invoke", "planner", "--control-url", url])
        main(["agent-invoke", "planner", "--control-url", url, "--deployment", "dep-b"])

    assert launcher.routed_to == [None, "dep-b"]
