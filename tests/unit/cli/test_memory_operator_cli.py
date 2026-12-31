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
        return httpx.Response(200, json=_answer(request.method, request.url.path, body))

    admin = MemoryAdmin("http://memory.test", "admin", transport=httpx.MockTransport(handler))
    with serving(create_app(InMemoryRunStore(), token=TOKEN, memory_admin=admin)) as url:
        yield url, sent


def _answer(method: str, path: str, body: object) -> dict[str, object]:
    """Memory Service 라우트와 같은 모양의 성공 본문 — 중계가 2xx 본문을 검사한다."""
    if path.endswith("/preview"):
        space = body["space"] if isinstance(body, dict) else ""
        return {
            "space": space,
            "status": "completed",
            "judgments": [],
            "would_deactivate": [],
            "deferred": 0,
        }
    state = "deleted" if method == "DELETE" else path.rsplit("/", 1)[-1]
    return {"entry_id": "e1", "space": "local:a:b", "state": state}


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
    assert json.loads(capsys.readouterr().out)["status" if "preview" in expected[1] else "entry_id"]


def test_curate_without_dry_run_is_a_usage_error_and_sends_nothing(plane, capsys):
    url, sent = plane

    assert run(url, "memory-curate", "local:a:b") == 2
    assert sent == []
    assert "--dry-run" in capsys.readouterr().err


def test_deactivate_requires_a_reason(capsys):
    with pytest.raises(SystemExit) as exited:
        main(["memory-deactivate", "e1"])
    assert exited.value.code == 2


@pytest.mark.parametrize(
    "call",
    [
        lambda c: c.tombstone_memory("e1", "deactivate", reason="r"),
        lambda c: c.delete_memory("e1"),
        lambda c: c.preview_curation("local:a:b"),
    ],
)
def test_memory_calls_wait_longer_than_the_relay(monkeypatch, call):
    """중계는 Memory Service 를 상한까지 기다린다 — CLI 가 그보다 먼저 끊으면 성공을 실패로 본다."""
    from aaestro.cli import control
    from aaestro.memory.client import DEFAULT_TIMEOUT_S as RELAY_TIMEOUT_S

    seen: list[float] = []

    def fake_request(method, url, *, timeout, headers, json=None):  # type: ignore[no-untyped-def]
        seen.append(timeout)
        return httpx.Response(200, json={}, request=httpx.Request(method, url))

    monkeypatch.setattr(control.httpx, "request", fake_request)
    call(control.ControlClient("http://cp.test"))

    assert len(seen) == 1
    assert seen[0] > RELAY_TIMEOUT_S
