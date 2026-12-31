"""CLI memory-deactivate · restore · delete · curate against a served control plane (#1238).

CLI 는 control plane 운영자 토큰만 든다 — Memory Service 쪽은 중계가 받는 요청을 기록하는 대역이다.
"""

from __future__ import annotations

import json

import httpx
import pytest

from aaestro.cli.main import build_parser, main
from aaestro.orchestrator.control import create_app
from aaestro.orchestrator.memory_admin import MemoryAdmin
from aaestro.orchestrator.runstore import InMemoryRunStore
from tests.unit.cli.test_control import serving

TOKEN = "control-secret-for-memory-cli"  # noqa: S105 — 테스트 대역 값


@pytest.fixture
def plane():
    sent: list[tuple[str, str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        sent.append((request.method, request.url.path, body))
        return httpx.Response(200, json={"entry_id": "e1", "state": "ok"})

    admin = MemoryAdmin("http://memory.test", "admin", transport=httpx.MockTransport(handler))
    with serving(create_app(InMemoryRunStore(), token=TOKEN, memory_admin=admin)) as url:
        yield url, sent


def run(url: str, *argv: str) -> int:
    return main(["--json", *argv, "--control-url", url, "--control-token", TOKEN])


def test_memory_operator_commands_are_listed_in_help():
    text = build_parser().format_help()
    for command in ("memory-deactivate", "memory-restore", "memory-delete", "memory-curate"):
        assert command in text


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (
            ("memory-deactivate", "e1", "--reason", "stale"),
            ("POST", "/v1/admin/entries/e1/deactivate", {"reason": "stale"}),
        ),
        (
            ("memory-restore", "e1", "--reason", "back"),
            ("POST", "/v1/admin/entries/e1/restore", {"reason": "back"}),
        ),
        (("memory-delete", "e1"), ("DELETE", "/v1/admin/entries/e1", None)),
        (
            ("memory-curate", "local:a:b", "--dry-run"),
            ("POST", "/v1/admin/curation/preview", {"space": "local:a:b"}),
        ),
    ],
)
def test_commands_reach_the_memory_service_through_the_relay(plane, capsys, argv, expected):
    url, sent = plane

    assert run(url, *argv) == 0
    assert sent == [expected]
    assert json.loads(capsys.readouterr().out)["entry_id"] == "e1"


def test_curate_without_dry_run_is_a_usage_error_and_sends_nothing(plane, capsys):
    url, sent = plane

    assert run(url, "memory-curate", "local:a:b") == 2
    assert sent == []
    assert "--dry-run" in capsys.readouterr().err


def test_deactivate_requires_a_reason(capsys):
    with pytest.raises(SystemExit) as exited:
        main(["memory-deactivate", "e1"])
    assert exited.value.code == 2
