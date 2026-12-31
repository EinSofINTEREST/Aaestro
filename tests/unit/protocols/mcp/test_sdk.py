"""MCP SDK binding — pure conversion logic.

세션 수립·호출·정리는 **실제 서버로** 검증한다
(``tests/integration/protocols/test_mcp_stdio_session.py``). 대역으로 흉내내면
anyio cancel scope 같은 실제 제약을 놓친다 — 실제로 그것 때문에 다른 태스크의
정리가 멈추는 결함이 있었다.

여기서는 서버가 필요 없는 변환만 본다.
"""

from __future__ import annotations

import json
from typing import get_args, get_type_hints

import httpx2
import pytest

from aaestro.protocols.mcp.sdk import _call, _open_streamable_http, _render_block, _terminate
from aaestro.protocols.mcp.session import Connection


class TextBlock:
    def __init__(self, text: str) -> None:
        self.text = text


class StructuredBlock:
    """text 가 없는 블록 — 이미지·리소스 등."""

    def __init__(self, payload: dict) -> None:
        self._payload = payload

    def model_dump(self, mode: str = "python") -> dict:
        return self._payload


def test_text_blocks_render_as_text():
    assert _render_block(TextBlock("file contents")) == "file contents"


def test_non_text_blocks_fall_back_to_their_payload():
    """text 가 없다고 버리면 이미지·리소스 결과가 조용히 사라진다."""
    payload = {"type": "image", "data": "..."}

    assert _render_block(StructuredBlock(payload)) == payload


async def test_terminating_an_unopened_connection_is_safe():
    """기동 실패 경로에서도 정리가 불려온다 — 핸들이 없으면 조용히 끝난다."""
    await _terminate(Connection(tools=(), protocol_version="", handle=None))


@pytest.mark.parametrize("text", ["", "여러 줄\n내용"])
def test_empty_and_multiline_text_survive(text):
    assert _render_block(TextBlock(text)) == text


# --- streamable-http 전송의 클라이언트 계약 (#317) --------------------------------------


def test_the_sdk_still_takes_an_httpx2_client():
    """SDK 가 받는 클라이언트 타입이 바뀌면 인증 헤더가 조용히 빠진다 — 업그레이드 때 깨진다."""
    from mcp.client.streamable_http import streamable_http_client

    hint = get_type_hints(streamable_http_client)["http_client"]

    assert httpx2.AsyncClient in get_args(hint)


async def test_auth_headers_ride_on_the_client_the_sdk_receives(monkeypatch):
    import mcp.client.streamable_http as transport

    received = {}

    def fake_client(url, *, http_client):
        received.update(url=url, client=http_client)
        return "opened"

    monkeypatch.setattr(transport, "streamable_http_client", fake_client)

    opened = _open_streamable_http(url="http://proxy/mcp", headers={"Authorization": "Bearer t"})

    client = received["client"]
    try:
        assert opened == "opened"
        assert isinstance(client, httpx2.AsyncClient)
        assert client.headers["authorization"] == "Bearer t"
        # 느린 도구가 httpx2 기본 read 5초에 끊겨 재시도되지 않는다 (#1070)
        assert client.timeout.read is None
        assert client.timeout.connect == 10.0
    finally:
        await client.aclose()


# --- 연결 끊김은 전송 단절이다 (#311) -------------------------------------------------


class _Session:
    def __init__(self, error: Exception) -> None:
        self._error = error

    async def call_tool(self, tool, arguments):
        raise self._error


def _connection_raising(error: Exception) -> Connection:
    live = type("Live", (), {"session": _Session(error)})()
    return Connection(handle=live, tools=("echo",), protocol_version="2025-06-18")


async def test_a_closed_connection_is_a_transport_loss_not_a_tool_failure():
    """도구 실패로 분류되면 세션이 재연결하지 않고, 서버가 사라져도 에이전트는 healthy 로 남는다."""
    from mcp.shared.exceptions import MCPError
    from mcp_types import CONNECTION_CLOSED

    connection = _connection_raising(MCPError(code=CONNECTION_CLOSED, message="Connection closed"))

    with pytest.raises(ConnectionError):
        await _call(connection, "echo", {})


async def test_other_protocol_errors_stay_tool_failures():
    from mcp.shared.exceptions import MCPError

    connection = _connection_raising(MCPError(code=-32602, message="invalid params"))

    with pytest.raises(MCPError):
        await _call(connection, "echo", {})


# --- 태스크 id 헤더 (#1074) --------------------------------------------------------------


@pytest.mark.parametrize(
    ("stamp_task", "expected"),
    [
        pytest.param(True, [("planner", "작업 1"), None], id="via-proxy"),
        pytest.param(False, [None, None], id="direct"),
    ],
)
async def test_the_task_id_rides_on_each_tool_call_post_of_a_real_sdk_session(stamp_task, expected):
    """실제 SDK 세션과 MCP 서버 — 프록시로 갈 때만 (``stamp_task``) 호출에 (호출자, id) 를 싣는다.

    비-ASCII 태스크 id 도 httpx 를 지나 그 호출이 성공하고, 헤더를 풀면 원래 값이 나온다."""
    from mcp.server.mcpserver import MCPServer

    from aaestro.core.tools import MCP_TASK_HEADER, MCP_TASK_ID, decode_task_claim
    from aaestro.protocols.mcp.sdk import SdkHttpClient

    server = MCPServer("corp")

    @server.tool()
    async def search(q: str) -> str:
        return f"found {q}"

    inner = server.streamable_http_app(json_response=True)
    seen: list[tuple[str | None, str | None]] = []

    async def recording(scope, receive, send):
        if scope["type"] != "http":
            await inner(scope, receive, send)
            return
        # 본문의 JSON-RPC 메서드로 가른다 — 옛 프로토콜 협상은 mcp-method 헤더를 싣지 않는다
        chunks = []
        while True:
            message = await receive()
            chunks.append(message.get("body", b""))
            if not message.get("more_body"):
                break
        body = b"".join(chunks)
        method = json.loads(body).get("method") if body else None
        headers = {k.decode(): v.decode() for k, v in scope["headers"]}
        claim = headers.get(MCP_TASK_HEADER)
        seen.append((method, None if claim is None else decode_task_claim(claim)))
        replayed = iter([{"type": "http.request", "body": body, "more_body": False}])

        async def replay():
            return next(replayed, None) or await receive()

        await inner(scope, replay, send)

    def opener(*, url, headers):
        from mcp.client.streamable_http import streamable_http_client

        client = httpx2.AsyncClient(transport=httpx2.ASGITransport(app=recording), headers=headers)
        return streamable_http_client(url, http_client=client)

    async with inner.router.lifespan_context(inner):
        sdk = SdkHttpClient(_connect=opener)
        connection = await sdk.connect(
            url="http://127.0.0.1:8000/mcp", headers={}, stamp_task=stamp_task
        )
        try:
            token = MCP_TASK_ID.set(("planner", "작업 1"))
            try:
                result = await sdk.call(connection, "search", {"q": "x"})
            finally:
                MCP_TASK_ID.reset(token)
            await sdk.call(connection, "search", {"q": "y"})
        finally:
            await sdk.disconnect(connection)

    assert result.content == ["found x"]
    calls = [task for method, task in seen if method == "tools/call"]
    assert calls == expected, "태스크 id 는 프록시 종단의 그 호출에만 실려야 한다"
    assert all(task is None for method, task in seen if method != "tools/call")


async def test_the_measured_request_size_matches_what_the_sdk_sends():
    """전송 전에 잰 크기가 실제 SDK 본문과 어긋나면 상한이 새거나 멀쩡한 호출을 막는다 (#1243)."""
    from mcp.server.mcpserver import MCPServer

    from aaestro.protocols.mcp.sdk import SdkHttpClient
    from aaestro.protocols.mcp.session import _request_size

    server = MCPServer("corp")

    @server.tool()
    async def search(q: str, n: float) -> str:
        return "found"

    inner = server.streamable_http_app(json_response=True)
    sent: list[bytes] = []

    async def record(request: httpx2.Request) -> None:
        sent.append(request.content)

    def opener(*, url, headers):
        from mcp.client.streamable_http import streamable_http_client

        client = httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=inner), event_hooks={"request": [record]}
        )
        return streamable_http_client(url, http_client=client)

    arguments = {"q": '한글 😀 "quoted"\n', "n": 1.5}
    async with inner.router.lifespan_context(inner):
        sdk = SdkHttpClient(_connect=opener)
        connection = await sdk.connect(url="http://127.0.0.1:8000/mcp", headers={})
        try:
            await sdk.call(connection, "search", arguments)
        finally:
            await sdk.disconnect(connection)

    [body] = [b for b in sent if b and json.loads(b).get("method") == "tools/call"]
    extra_id_digits = len(str(json.loads(body)["id"])) - 1
    assert len(body) == _request_size("search", arguments) + extra_id_digits


def test_a_session_without_the_stamp_hook_is_left_alone_with_one_warning():
    """SDK 가 비공개 훅을 바꾸면 헤더 없이 돈다 — 조용히 넘어가지 않는다."""
    import structlog.testing

    from aaestro.protocols.mcp.sdk import _stamp_task_id

    session = type("Session", (), {})()
    with structlog.testing.capture_logs() as logs:
        _stamp_task_id(session)

    assert [entry["event"] for entry in logs] == ["mcp task header not attached"]
    assert not hasattr(session, "_stamp")
