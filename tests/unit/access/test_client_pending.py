"""The enforcement point's side of held calls (#1072) — fail closed, no cache."""

from __future__ import annotations

import json
from collections.abc import Callable

import httpx
import pytest

from aaestro.access.client import AccessClient, AskOutcome
from aaestro.access.model import AskStatus, ResourceKind
from aaestro.core.errors import AaestroError, ErrorCode

Handler = Callable[[httpx.Request], httpx.Response]


def client_with(handler: Handler, *, now: float = 1_000.0) -> AccessClient:
    return AccessClient(
        base_url="http://cp",
        enforcer_token="enforcer",
        component="egress",
        http=httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://cp"),
        clock=lambda: now,
    )


def unreachable(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("down", request=request)


async def test_creating_a_held_call_returns_its_id_and_deadline():
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(201, json={"pending_id": "abc", "deadline": 1_300.0})

    created = await client_with(handler).create_pending(
        "worker", ResourceKind.MCP_TOOL, "mail/send", "send", claimed_run_id="run-1"
    )

    assert created == ("abc", 1_300.0)
    assert seen == [
        {
            "agent": "worker",
            "kind": "mcp_tool",
            "target": "mail/send",
            "summary": "send",
            "claimed_run_id": "run-1",
        }
    ]


@pytest.mark.parametrize(
    "handler",
    [
        pytest.param(unreachable, id="unreachable"),
        pytest.param(lambda _r: httpx.Response(503), id="5xx"),
        pytest.param(lambda _r: httpx.Response(401), id="refused"),
        pytest.param(lambda _r: httpx.Response(201, json={"deadline": 1}), id="malformed"),
    ],
)
async def test_creating_without_a_registry_is_acc_002(handler):
    with pytest.raises(AaestroError) as caught:
        await client_with(handler).create_pending("worker", ResourceKind.EGRESS, "api.x", "")

    assert caught.value.code == ErrorCode.ACC_002 and caught.value.retryable


async def test_the_wait_follows_the_long_poll_until_decided():
    answers = iter(["pending", "pending", "approved"])

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"status": next(answers), "deadline": 2_000.0})

    assert await client_with(handler).await_decision("abc") == AskOutcome(AskStatus.APPROVED)


@pytest.mark.parametrize("status", [AskStatus.DENIED, AskStatus.EXPIRED])
async def test_a_settled_wait_carries_the_operators_reason(status):
    def handler(_request: httpx.Request) -> httpx.Response:
        body = {"status": status.value, "deadline": 2_000.0, "reason": "not now"}
        return httpx.Response(200, json=body)

    outcome = await client_with(handler).await_decision("abc")

    assert outcome == AskOutcome(status, "not now", decided=True)


async def test_a_reason_that_is_not_text_is_dropped():
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"status": "denied", "deadline": 2_000.0, "reason": 3})

    assert await client_with(handler).await_decision("abc") == AskOutcome(AskStatus.DENIED)


@pytest.mark.parametrize(
    "handler",
    [
        pytest.param(unreachable, id="unreachable"),
        pytest.param(lambda _r: httpx.Response(500), id="5xx"),
        pytest.param(lambda _r: httpx.Response(404), id="refused"),
        pytest.param(lambda _r: httpx.Response(200, json={"status": "maybe"}), id="malformed"),
        pytest.param(
            lambda _r: httpx.Response(200, json={"status": "pending", "deadline": 900.0}),
            id="pending-past-the-deadline",
        ),
    ],
)
async def test_the_wait_denies_when_the_answer_cannot_be_trusted(handler):
    outcome = await client_with(handler).await_decision("abc")

    # 운영자 반려와 가를 수 있어야 한다 — 결정되지 않은 거부이고 사유가 없다
    assert outcome == AskOutcome(AskStatus.DENIED, None, decided=False)
