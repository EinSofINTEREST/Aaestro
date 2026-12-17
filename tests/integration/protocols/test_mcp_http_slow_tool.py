"""느린 · 멈춘 원격 MCP 서버에서 세션이 유한 시간 안에 끝나는지 본다 (#1070).

읽기 timeout 을 없앤 뒤에는 세션 쪽 상한 (기동 · 도구 · 종료) 만이 대기를 끝낸다.
loopback 의 실제 streamable-http 서버 (SDK ``MCPServer`` + uvicorn) 를 같은 프로세스에 띄운다.
"""

from __future__ import annotations

import asyncio
import socket
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any

import pytest
import uvicorn
from mcp.server.mcpserver import MCPServer

from aaestro.core.errors import AaestroError
from aaestro.core.manifest import McpServerSpec
from aaestro.protocols.mcp import sdk
from aaestro.protocols.mcp.sdk import SdkHttpClient
from aaestro.protocols.mcp.session import McpSession
from aaestro.protocols.mcp.transport import HttpTransport

pytestmark = pytest.mark.integration

# httpx2 기본 read timeout (5초) 을 넘기는 최소 지연
SLOW_SECONDS = 6.0
SERVER_START_LIMIT_S = 10.0


@asynccontextmanager
async def serve(
    wrap: Callable[[Any], Any] | None = None,
    *,
    json_response: bool = True,
    graceful_s: int | None = None,
) -> AsyncIterator[tuple[int, list[float]]]:
    """loopback 에 대역 서버를 띄운다 — 바인딩한 소켓을 uvicorn 에 넘겨 포트 경합이 없다."""
    runs: list[float] = []
    server = MCPServer("slow")

    @server.tool()
    async def slow(seconds: float) -> str:
        runs.append(seconds)
        await asyncio.sleep(seconds)
        return f"slept {seconds}"

    app = server.streamable_http_app(json_response=json_response)
    if wrap is not None:
        app = wrap(app)
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    # 멈춘 요청이 남는 시나리오는 서버 종료가 그것을 기다리지 않게 한다
    config = uvicorn.Config(app, log_level="warning", timeout_graceful_shutdown=graceful_s)
    uv = uvicorn.Server(config)
    task = asyncio.create_task(uv.serve(sockets=[sock]))
    try:
        deadline = time.monotonic() + SERVER_START_LIMIT_S
        while not uv.started:  # noqa: ASYNC110 - uvicorn 은 기동 이벤트를 주지 않는다
            if task.done() or time.monotonic() > deadline:
                raise RuntimeError("test server did not start")
            await asyncio.sleep(0.05)
        yield port, runs
    finally:
        uv.should_exit = True
        await asyncio.wait_for(task, timeout=10)
        sock.close()


def hang_on(predicate: Callable[[dict[str, Any]], bool]) -> Callable[[Any], Any]:
    """조건에 맞는 요청은 받고도 영영 답하지 않는 ASGI 래퍼."""

    def wrap(app: Any) -> Any:
        async def asgi(scope: Any, receive: Any, send: Any) -> None:
            if scope["type"] == "http" and predicate(scope):
                await asyncio.Event().wait()
            await app(scope, receive, send)

        return asgi

    return wrap


def make_session(port: int, **kwargs: Any) -> McpSession:
    spec = McpServerSpec(
        name="slowsrv", transport="streamable-http", url=f"http://127.0.0.1:{port}/mcp"
    )
    return McpSession(
        spec=spec, transport=HttpTransport(agent="t", client=SdkHttpClient()), agent="t", **kwargs
    )


@pytest.mark.parametrize("json_response", [True, False], ids=["json", "sse"])
async def test_slow_remote_tool_succeeds_and_runs_once(json_response):
    async with serve(json_response=json_response) as (port, runs):
        session = make_session(port)
        await session.initialize()
        try:
            result = await session.call_tool("slow", {"seconds": SLOW_SECONDS})
        finally:
            await session.shutdown()

    assert not result.is_error
    assert runs == [SLOW_SECONDS]


async def test_tool_timeout_ends_slow_remote_call_with_to_002_and_shutdown_finishes():
    async with serve() as (port, _):
        session = make_session(port, tool_timeout_s=1.0)
        await session.initialize()
        try:
            with pytest.raises(AaestroError) as caught:
                await session.call_tool("slow", {"seconds": 30})
        finally:
            started = time.monotonic()
        await asyncio.wait_for(session.shutdown(), timeout=10)

        # wait_for 의 취소는 SDK 가 삼킬 수 있다 — 걸린 시간으로 상한이 끝냈는지 본다
        assert time.monotonic() - started < 4

    assert caught.value.code == "TO_002"


async def test_initialize_that_never_answers_fails_within_the_startup_limit():
    async with serve(hang_on(lambda scope: scope["method"] == "POST"), graceful_s=1) as (port, _):
        session = make_session(port, startup_timeout_s=2.0)

        with pytest.raises(AaestroError) as caught:
            await asyncio.wait_for(session.initialize(), timeout=15)

    assert caught.value.code == "MCP_001"


async def test_shutdown_finishes_when_the_server_never_answers_the_session_delete(monkeypatch):
    monkeypatch.setattr(sdk, "TERMINATE_TIMEOUT_S", 1.0)
    async with serve(hang_on(lambda scope: scope["method"] == "DELETE"), graceful_s=1) as (port, _):
        session = make_session(port)
        await session.initialize()

        started = time.monotonic()
        await asyncio.wait_for(session.shutdown(), timeout=10)

        # wait_for 의 취소는 SDK 가 삼킬 수 있다 — 걸린 시간으로 상한이 끝냈는지 본다
        assert time.monotonic() - started < 4
