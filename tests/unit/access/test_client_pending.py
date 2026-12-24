"""The enforcement point's side of held calls (#1072) — fail closed, no cache."""

from __future__ import annotations

import asyncio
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
        return httpx.Response(
            201, json={"pending_id": "abc", "deadline": 1_300.0, "status": "pending"}
        )

    created = await client_with(handler).create_pending(
        "worker",
        ResourceKind.MCP_TOOL,
        "mail/send",
        "send",
        claimed_run_id="run-1",
        claimed_task_id="task-1",
        claimed_caller="planner",
    )

    assert created == ("abc", 1_300.0, AskStatus.PENDING)
    assert seen == [
        {
            "agent": "worker",
            "kind": "mcp_tool",
            "target": "mail/send",
            "summary": "send",
            "claimed_run_id": "run-1",
            "claimed_task_id": "task-1",
            "claimed_caller": "planner",
        }
    ]


@pytest.mark.parametrize(
    "handler",
    [
        pytest.param(unreachable, id="unreachable"),
        pytest.param(lambda _r: httpx.Response(503), id="5xx"),
        pytest.param(lambda _r: httpx.Response(401), id="refused"),
        pytest.param(lambda _r: httpx.Response(201, json={"deadline": 1}), id="malformed"),
        pytest.param(
            lambda _r: httpx.Response(
                201, json={"pending_id": "abc", "deadline": 1, "status": "bogus"}
            ),
            id="unknown-status",
        ),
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


async def test_await_decision_injected_http_only_long_poll_uses_injected_transport():
    """``http`` 만 주입하면 긴 폴링도 그것을 지난다 — base_url 로 새 연결을 열지 않는다."""
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        return httpx.Response(200, json={"status": "approved", "deadline": 2_000.0})

    client = client_with(handler)
    try:
        assert await client.await_decision("abc") == AskOutcome(AskStatus.APPROVED)
    finally:
        await client.aclose()
    assert seen == ["/v1/access/pending/wait"]


async def test_await_decision_long_poll_does_not_take_the_decision_pool_decide_passes(
    monkeypatch,
):
    """긴 폴링이 판정용 연결 풀을 쥐면 캐시에 없는 판정이 풀 대기 끝에 ACC_002 가 된다.

    클라이언트가 스스로 만드는 경로다 (주입하면 그 클라이언트를 같이 쓴다). 상한을 정하지 않은
    클라이언트는 연결 하나로 묶어, 보류 대기가 진행 중이어도 판정이 바로 통과해야 한다.
    """
    real_client = httpx.AsyncClient

    def capped(*args, **kwargs):
        kwargs.setdefault("limits", httpx.Limits(max_connections=1))
        return real_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", capped)
    release = asyncio.Event()
    waiting = asyncio.Event()

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while head := await reader.readuntil(b"\r\n\r\n"):
                lines = head.decode().split("\r\n")
                length = next(
                    int(line.split(":", 1)[1])
                    for line in lines
                    if line.lower().startswith("content-length:")
                )
                await reader.readexactly(length)
                if " /v1/access/pending/wait " in lines[0]:
                    waiting.set()
                    await release.wait()
                    body = {"status": "approved", "deadline": 2_000.0}
                else:
                    body = {"agent": "w", "decision": "allow", "decided_by": "declaration",
                            "version": 1}  # fmt: skip
                data = json.dumps(body).encode()
                writer.write(
                    b"HTTP/1.1 200 OK\r\ncontent-type: application/json\r\n"
                    + f"content-length: {len(data)}\r\n\r\n".encode()
                    + data
                )
                await writer.drain()
        except asyncio.IncompleteReadError:
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    base_url = f"http://127.0.0.1:{port}"
    client = AccessClient(
        base_url=base_url,
        enforcer_token="enforcer",
        component="egress",
        clock=lambda: 1_000.0,
    )
    try:
        wait = asyncio.create_task(client.await_decision("abc"))
        try:
            await asyncio.wait_for(waiting.wait(), 5)
            verdict = await asyncio.wait_for(
                client.decide("cred", ResourceKind.EGRESS, "api.example.com"), 1.5
            )
            assert verdict.allowed, "보류 대기가 판정 풀을 점유했다"
        finally:
            release.set()
            outcome = await asyncio.wait_for(wait, 5)
        assert outcome.status is AskStatus.APPROVED
    finally:
        await client.aclose()
        server.close()
        await server.wait_closed()
