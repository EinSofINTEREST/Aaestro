"""`aaestro session-*` (#1168).

control plane 은 요청을 기록하고 스크립트된 답을 주는 대역이다 — 라우트 계약은 서버 테스트가 본다.
"""

from __future__ import annotations

import json
import logging

import pytest

from aaestro.cli.main import main
from tests.unit.cli.test_agent_steer import FakePlane
from tests.unit.cli.test_control import serving

SECRET_TEXT = "please wire the payroll file to x@example.com"


@pytest.fixture
def plane():
    return FakePlane()


@pytest.fixture
def url(plane):
    with serving(plane.app) as url:
        yield url


def test_session_create_sends_only_the_given_flags_as_target(url, plane, capsys):
    plane.replies["/v1/sessions"] = (201, {"session_id": "s1", "status": "open"})

    code = main(
        [
            "--json",
            "session-create",
            "--agent",
            "planner",
            "--input-key",
            "message",
            "--history-key",
            "history",
            "--history-turns",
            "5",
            "--idle-close-s",
            "60",
            "--compactor",
            "writer",
            "--compactor-template",
            "fold",
            "--control-url",
            url,
        ]
    )

    assert code == 0
    assert plane.requests == [
        (
            "POST",
            "/v1/sessions",
            "",
            {
                "target": {
                    "agent": "planner",
                    "input_key": "message",
                    "history_key": "history",
                    "history_turns": 5,
                    "idle_close_s": 60.0,
                    "compactor": "writer",
                    "compactor_template": "fold",
                }
            },
        )
    ]
    assert json.loads(capsys.readouterr().out)["session_id"] == "s1"


def test_session_create_graph_target_carries_result_key_and_deployment(url, plane):
    plane.replies["/v1/sessions"] = (201, {"session_id": "s1"})

    code = main(
        [
            "session-create",
            "--graph",
            "pipeline",
            "--input-key",
            "query",
            "--result-key",
            "report",
            "--deployment",
            "dep-1",
            "--control-url",
            url,
        ]
    )

    assert code == 0
    assert plane.requests[0][3] == {
        "target": {
            "graph": "pipeline",
            "input_key": "query",
            "result_key": "report",
            "deployment": "dep-1",
        }
    }


def test_session_create_compactor_without_template_is_a_usage_error(url, plane):
    with pytest.raises(SystemExit) as raised:
        main(
            [
                "session-create",
                "--agent",
                "planner",
                "--input-key",
                "m",
                "--compactor",
                "writer",
                "--control-url",
                url,
            ]
        )

    assert raised.value.code != 0
    assert plane.requests == []


def test_session_create_needs_exactly_one_target(url, plane):
    for target in ([], ["--graph", "g", "--agent", "a"]):
        with pytest.raises(SystemExit):
            main(["session-create", *target, "--input-key", "m", "--control-url", url])
    assert plane.requests == []


def test_session_list_passes_the_status_filter(url, plane, capsys):
    plane.replies["/v1/sessions"] = (200, {"sessions": [{"session_id": "s1"}]})

    code = main(["--json", "session-list", "--status", "open", "--control-url", url])

    assert code == 0
    assert plane.requests == [("GET", "/v1/sessions", "status=open", None)]
    assert json.loads(capsys.readouterr().out)["sessions"] == [{"session_id": "s1"}]


def test_session_list_without_status_sends_no_query(url, plane):
    plane.replies["/v1/sessions"] = (200, {"sessions": []})

    assert main(["session-list", "--control-url", url]) == 0
    assert plane.requests == [("GET", "/v1/sessions", "", None)]


def test_session_show_and_close_hit_the_session_paths(url, plane):
    plane.replies["/v1/sessions/s1"] = (200, {"session_id": "s1", "turns": []})
    plane.replies["/v1/sessions/s1/close"] = (200, {"session_id": "s1", "status": "closed"})

    assert main(["session-show", "s1", "--control-url", url]) == 0
    assert main(["session-close", "s1", "--control-url", url]) == 0
    assert plane.requests == [
        ("GET", "/v1/sessions/s1", "", None),
        ("POST", "/v1/sessions/s1/close", "", None),
    ]


def test_session_send_defaults_followup_to_new_run(url, plane, capsys):
    plane.replies["/v1/sessions/s1/messages"] = (
        202,
        {"session_id": "s1", "seq": 1, "result": "started", "run_id": "r1"},
    )

    code = main(["--json", "session-send", "s1", "hello", "--control-url", url])

    assert code == 0
    assert plane.requests == [
        ("POST", "/v1/sessions/s1/messages", "", {"text": "hello", "followup": "new_run"})
    ]
    assert json.loads(capsys.readouterr().out)["run_id"] == "r1"


def test_session_send_carries_followup_message_id_and_by(url, plane):
    plane.replies["/v1/sessions/s1/messages"] = (202, {"session_id": "s1", "seq": 2})

    code = main(
        [
            "session-send",
            "s1",
            "hello",
            "--followup",
            "steer",
            "--message-id",
            "m-1",
            "--by",
            "ops",
            "--control-url",
            url,
        ]
    )

    assert code == 0
    assert plane.requests[0][3] == {
        "text": "hello",
        "followup": "steer",
        "message_id": "m-1",
        "by": "ops",
    }


def test_session_send_closed_session_reports_the_code_without_the_text(url, plane, capsys, caplog):
    plane.replies["/v1/sessions/s1/messages"] = (
        409,
        {
            "error": {
                "category": "graph",
                "code": "GRAPH_006",
                "message": "session is closed",
                "details": {"reason": "closed"},
            }
        },
    )

    with caplog.at_level(logging.DEBUG):
        code = main(["--json", "session-send", "s1", SECRET_TEXT, "--control-url", url])

    captured = capsys.readouterr()
    assert code != 0
    reported = json.loads(captured.out)
    assert reported["error_code"] == "GRAPH_006"
    assert reported["reason"] == "closed"
    assert SECRET_TEXT not in captured.out
    assert SECRET_TEXT not in captured.err
    assert SECRET_TEXT not in caplog.text


def test_session_show_unknown_session_reports_nf_001(url, plane, capsys):
    plane.replies["/v1/sessions/ghost"] = (
        404,
        {"error": {"category": "not_found", "code": "NF_001", "message": "unknown session"}},
    )

    code = main(["--json", "session-show", "ghost", "--control-url", url])

    assert code != 0
    assert json.loads(capsys.readouterr().out)["error_code"] == "NF_001"


@pytest.mark.parametrize("bad", ["a/b", "..", "."])
@pytest.mark.parametrize(
    "argv",
    [["session-show"], ["session-close"], ["session-send", "{id}", "hi"]],
)
def test_session_id_that_is_not_one_segment_is_refused_before_sending(
    url, plane, capsys, bad, argv
):
    args = [part.replace("{id}", bad) for part in argv]
    if "{id}" not in argv:
        args.append(bad)

    code = main(["--json", *args, "--control-url", url])

    captured = capsys.readouterr()
    assert code != 0
    assert plane.requests == []
    reported = json.loads(captured.out)
    assert reported["error_code"] == "VAL_002"
    assert reported["reason"] == "not_a_segment"
    assert bad not in reported.values()
