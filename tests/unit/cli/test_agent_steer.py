"""`aaestro agent-tasks` · `agent-steer` · `agent-steer-status` (#938).

control plane 은 요청을 기록하고 스크립트된 답을 주는 대역이다 — 라우트 계약은 서버 테스트가 본다.
"""

from __future__ import annotations

import json

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from aaestro.cli.control import STEER_REQUEST_TIMEOUT_S
from aaestro.cli.main import main
from tests.unit.cli.test_control import serving


class FakePlane:
    """받은 요청을 남기고, 경로별로 스크립트된 (상태, 본문) 으로 답한다."""

    def __init__(self) -> None:
        self.requests: list[tuple[str, str, str, dict | None]] = []
        self.replies: dict[str, tuple[int, dict]] = {}
        self.app = FastAPI()
        self.app.add_api_route("/{path:path}", self._handle, methods=["GET", "POST"])

    async def _handle(self, path: str, request: Request) -> JSONResponse:
        raw = await request.body()
        body = json.loads(raw) if raw else None
        self.requests.append((request.method, f"/{path}", request.url.query, body))
        status, content = self.replies.get(f"/{path}", (200, {}))
        return JSONResponse(content, status_code=status)


@pytest.fixture
def plane():
    return FakePlane()


@pytest.fixture
def url(plane):
    with serving(plane.app) as url:
        yield url


QUEUED = {
    "steer_id": "s1",
    "agent": "planner",
    "deployment_id": "dep-1",
    "replica": 0,
    "ref": "r1",
    "task_id": "t1",
    "status": "queued",
}


def test_agent_tasks_without_an_agent_lists_every_deployed_agent(url, plane, capsys):
    plane.replies["/v1/tasks"] = (200, {"tasks": [{"ref": "r1"}], "unreachable": [], "skipped": []})

    code = main(["--json", "agent-tasks", "--control-url", url])

    assert code == 0
    assert plane.requests == [("GET", "/v1/tasks", "", None)]
    assert json.loads(capsys.readouterr().out)["tasks"] == [{"ref": "r1"}]


def test_agent_tasks_with_an_agent_asks_that_agent_and_passes_the_deployment(url, plane, capsys):
    plane.replies["/v1/agents/planner/tasks"] = (
        200,
        {"agent": "planner", "tasks": [], "unreachable": [{"replica": 1}], "agentd_outdated": []},
    )

    code = main(["--json", "agent-tasks", "planner", "--deployment", "dep-1", "--control-url", url])

    assert code == 0
    assert plane.requests == [("GET", "/v1/agents/planner/tasks", "deployment=dep-1", None)]
    assert json.loads(capsys.readouterr().out)["unreachable"] == [{"replica": 1}]


def test_agent_tasks_deployment_without_an_agent_is_a_usage_error(url, plane, capsys):
    with pytest.raises(SystemExit) as exc_info:
        main(["agent-tasks", "--deployment", "dep-1", "--control-url", url])

    assert exc_info.value.code == 2
    assert "--deployment" in capsys.readouterr().err
    assert plane.requests == []


def test_agent_steer_sends_only_the_given_fields_and_prints_the_receipt(url, plane, capsys):
    plane.replies["/v1/agents/planner/steer"] = (202, QUEUED)

    code = main(["--json", "agent-steer", "planner", "go left", "--control-url", url])

    assert code == 0
    assert plane.requests == [("POST", "/v1/agents/planner/steer", "", {"text": "go left"})]
    printed = json.loads(capsys.readouterr().out)
    assert {key: printed[key] for key in QUEUED} == QUEUED
    assert "agent-steer-status planner s1" in printed["note"]


def test_agent_steer_passes_task_by_and_deployment(url, plane, capsys):
    plane.replies["/v1/agents/planner/steer"] = (202, QUEUED)

    code = main(
        [
            "agent-steer", "planner", "go", "--task", "r1", "--by", "alice",
            "--deployment", "dep-1", "--control-url", url,
        ]
    )  # fmt: skip

    assert code == 0
    assert "agent-steer-status planner s1 --deployment dep-1" in capsys.readouterr().out
    assert plane.requests == [
        (
            "POST",
            "/v1/agents/planner/steer",
            "deployment=dep-1",
            {"text": "go", "task": "r1", "by": "alice"},
        )
    ]


def test_agent_steer_unsupported_executor_fails(url, plane, capsys):
    plane.replies["/v1/agents/planner/steer"] = (501, {"status": "unsupported"})

    code = main(["--json", "agent-steer", "planner", "go", "--control-url", url])

    assert code == 1
    printed = json.loads(capsys.readouterr().out)
    assert printed["status"] == "failed"
    assert "does not support steer" in printed["message"]


@pytest.mark.parametrize("reason", ["ambiguous", "replicas_unanswered"])
def test_agent_steer_ambiguous_target_lists_candidates_and_hints_task(url, plane, capsys, reason):
    plane.replies["/v1/agents/planner/steer"] = (
        400,
        {
            "error": {
                "category": "validation",
                "code": "VAL_002",
                "message": "cannot pick a task",
                "details": {"reason": reason, "tasks": [{"ref": "r1"}, {"ref": "r2"}]},
            }
        },
    )

    code = main(["--json", "agent-steer", "planner", "go", "--control-url", url])

    assert code == 1
    printed = json.loads(capsys.readouterr().out)
    assert printed["error_code"] == "VAL_002"
    assert printed["tasks"] == [{"ref": "r1"}, {"ref": "r2"}]
    assert "--task" in printed["hint"]


def test_agent_steer_on_an_unknown_agent_is_nf_001(url, plane, capsys):
    plane.replies["/v1/agents/ghost/steer"] = (
        404,
        {"error": {"category": "not_found", "code": "NF_001", "message": "agent not deployed"}},
    )

    code = main(["--json", "agent-steer", "ghost", "go", "--control-url", url])

    assert code == 1
    assert json.loads(capsys.readouterr().out)["error_code"] == "NF_001"


def test_agent_steer_status_prints_the_record(url, plane, capsys):
    reply = {"agent": "planner", "record": {"steer_id": "s1", "state": "applied", "turn": 2}}
    plane.replies["/v1/agents/planner/steers/s1"] = (200, reply)

    code = main(
        ["--json", "agent-steer-status", "planner", "s1", "--deployment", "dep-1",
         "--control-url", url]
    )  # fmt: skip

    assert code == 0
    assert plane.requests == [("GET", "/v1/agents/planner/steers/s1", "deployment=dep-1", None)]
    assert json.loads(capsys.readouterr().out) == reply


def test_agent_steer_status_with_a_null_record_says_it_is_unknown(url, plane, capsys):
    plane.replies["/v1/agents/planner/steers/s1"] = (200, {"agent": "planner", "record": None})

    code = main(["--json", "agent-steer-status", "planner", "s1", "--control-url", url])

    assert code == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["record"] is None
    assert "unknown" in printed["note"]


@pytest.mark.parametrize(
    ("argv", "path"),
    [
        (["agent-tasks", "planner"], "/v1/agents/planner/tasks"),
        (["agent-steer-status", "planner", "s1"], "/v1/agents/planner/steers/s1"),
    ],
)
def test_ambiguous_deployment_prints_the_candidate_deployments(url, plane, capsys, argv, path):
    plane.replies[path] = (
        409,
        {
            "error": {
                "category": "runtime",
                "code": "RT_010",
                "message": "several deployments run the agent",
                "details": {"deployments": ["dep-1", "dep-2"]},
            }
        },
    )

    code = main(["--json", *argv, "--control-url", url])

    assert code == 1
    printed = json.loads(capsys.readouterr().out)
    assert printed["error_code"] == "RT_010"
    assert printed["deployments"] == ["dep-1", "dep-2"]


def test_agent_steer_request_uses_the_long_steer_timeout(url, plane, monkeypatch):
    plane.replies["/v1/agents/planner/steer"] = (202, QUEUED)
    seen: list[float] = []
    real = httpx.request

    def spy(method, target, **kwargs):
        seen.append(kwargs["timeout"])
        return real(method, target, **kwargs)

    monkeypatch.setattr(httpx, "request", spy)

    assert main(["--json", "agent-steer", "planner", "go", "--control-url", url]) == 0
    assert seen == [STEER_REQUEST_TIMEOUT_S]
    assert STEER_REQUEST_TIMEOUT_S > 16


def test_agent_steer_with_no_candidates_does_not_hint_task(url, plane, capsys):
    plane.replies["/v1/agents/planner/steer"] = (
        400,
        {
            "error": {
                "category": "validation",
                "code": "VAL_002",
                "message": "cannot pick a task",
                "details": {"reason": "replicas_unanswered", "tasks": []},
            }
        },
    )

    assert main(["--json", "agent-steer", "planner", "go", "--control-url", url]) == 1
    hint = json.loads(capsys.readouterr().out)["hint"]
    assert "--task" not in hint
    assert "agent-tasks" in hint


def test_agent_steer_status_command_keeps_the_control_url(url, plane, capsys):
    plane.replies["/v1/agents/planner/steer"] = (202, QUEUED)

    assert main(["--json", "agent-steer", "planner", "go", "--control-url", url]) == 0
    assert f"--control-url {url}" in json.loads(capsys.readouterr().out)["note"]


def test_agent_steer_status_command_uses_the_receipt_deployment(url, plane, capsys):
    plane.replies["/v1/agents/planner/steer"] = (202, QUEUED)

    assert main(["--json", "agent-steer", "planner", "go", "--control-url", url]) == 0
    assert "--deployment dep-1" in json.loads(capsys.readouterr().out)["note"]


def test_steer_timeout_covers_the_runtime_budget():
    from aaestro.runtime.control import DEFAULT_STEER_TIMEOUT_S
    from aaestro.runtime.tasks import REPLICA_QUERY_TIMEOUT_S

    assert STEER_REQUEST_TIMEOUT_S >= 2 * REPLICA_QUERY_TIMEOUT_S + DEFAULT_STEER_TIMEOUT_S


def test_agent_tasks_prints_the_compaction_of_a_task(url, plane, capsys):
    last = {
        "stage": "clear",
        "trigger": "threshold",
        "turn": 5,
        "tokens_before": 9,
        "tokens_after": 3,
    }
    plane.replies["/v1/tasks"] = (
        200,
        {"tasks": [{"ref": "r1", "compactions": 1, "last_compaction": last}], "unreachable": []},
    )

    assert main(["agent-tasks", "--control-url", url]) == 0

    out = capsys.readouterr().out
    assert "'compactions': 1" in out
    assert "'stage': 'clear'" in out
    assert "'tokens_after': 3" in out
