"""Body cap test helpers — direct ASGI calls that count reads, and a real socket round trip.

본문 상한 테스트의 공용 도구 (#1263). ASGI 직접 호출은 앱이 읽어 간 양을 세고, 실제 소켓은 상한
거절이 연결 끊김이 아니라 응답으로 돌아오는지 본다 — ASGI 대역에는 커널의 RST 가 없다.
"""

from __future__ import annotations

import asyncio
import socket
import time
from collections.abc import AsyncIterator, Iterable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

import httpx
import uvicorn

SOCKET_LIMIT = 256 * 1024
"""소켓 테스트의 상한 — 1.5배 본문이 아래 버퍼보다 훨씬 크다."""
SOCKET_BUFFER = 32 * 1024
"""커널 버퍼를 작게 고정한다 — 본문이 버퍼에 다 들어가면 읽지 않고 닫아도 413 이 보인다."""
ROUNDS = 5
"""RST 는 경합이다 — 여러 번 보내 우연한 성공을 거른다."""


@dataclass
class Read:
    """앱이 본문에서 가져간 것."""

    calls: int = 0
    """``receive`` 호출 수 — 0 이면 본문에 손대지 않았다."""
    chunks: int = 0
    size: int = 0


async def call(
    app: Any,
    path: str,
    chunks: Iterable[bytes],
    *,
    method: str = "POST",
    headers: Mapping[str, str] | None = None,
    declared: int | bytes | None = None,
    total: int | None = None,
    disconnect_after: int | None = None,
    stall_after: int | None = None,
    stalled: asyncio.Event | None = None,
) -> tuple[httpx.Response, Read]:
    """Call the app over raw ASGI — ``total`` is the chunk count when ``chunks`` is lazy."""
    sent_headers = [
        # 와이어의 바이트 하나가 문자 하나다 — starlette 도 latin-1 로 되읽는다
        (name.lower().encode(), value.encode("latin-1"))
        for name, value in (headers or {}).items()
    ]
    if declared is not None:
        raw = declared if isinstance(declared, bytes) else str(declared).encode()
        sent_headers.append((b"content-length", raw))
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},  # uvicorn 과 같다
        "http_version": "1.1",
        "method": method,
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": [(b"content-type", b"application/json"), *sent_headers],
        "client": ("test", 1),
        "server": ("test", 80),
        "scheme": "http",
        "root_path": "",
    }
    count = len(list(chunks)) if total is None else total
    pending = iter(chunks)
    read = Read()
    sent: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        read.calls += 1
        if disconnect_after is not None and read.chunks >= disconnect_after:
            return {"type": "http.disconnect"}
        if read.chunks >= (count if stall_after is None else stall_after):
            # 본문 뒤 (또는 도중) 에 조용한 클라이언트 — 연결은 살아 있다
            if stalled is not None:
                stalled.set()
            await asyncio.Event().wait()
        body = next(pending)
        read.chunks += 1
        read.size += len(body)
        return {"type": "http.request", "body": body, "more_body": read.chunks < count}

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    async with asyncio.timeout(20):
        await app(scope, receive, send)
    start = next(m for m in sent if m["type"] == "http.response.start")
    content = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    return httpx.Response(start["status"], headers=start["headers"], content=content), read


@asynccontextmanager
async def serve(app: Any) -> AsyncIterator[str]:
    """실제 uvicorn — 바인딩한 소켓을 넘겨 포트 경합이 없다."""
    sock = socket.socket()
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, SOCKET_BUFFER)
    sock.bind(("127.0.0.1", 0))
    server = uvicorn.Server(
        uvicorn.Config(app, log_config=None, lifespan="off", timeout_graceful_shutdown=1)
    )
    task = asyncio.create_task(server.serve(sockets=[sock]))
    try:
        deadline = time.monotonic() + 10
        while not server.started:  # noqa: ASYNC110 - uvicorn 은 기동 이벤트를 주지 않는다
            assert not task.done() and time.monotonic() < deadline, "uvicorn did not start"
            await asyncio.sleep(0.02)
        yield f"http://127.0.0.1:{sock.getsockname()[1]}"
    finally:
        server.should_exit = True
        try:
            await asyncio.wait_for(task, timeout=10)
        finally:
            sock.close()


async def send_sized(
    url: str,
    size: int,
    *,
    chunked: bool,
    headers: Mapping[str, str],
    method: str = "POST",
) -> httpx.Response:
    """공백 ``size`` 바이트를 작은 송신 버퍼로 보낸다."""

    async def pieces() -> AsyncIterator[bytes]:
        for start in range(0, size, 65536):
            yield b" " * min(65536, size - start)

    transport = httpx.AsyncHTTPTransport(
        socket_options=[(socket.SOL_SOCKET, socket.SO_SNDBUF, SOCKET_BUFFER)]
    )
    # 환경의 HTTP_PROXY 를 타지 않게 — loopback 서버로 곧장 간다
    async with httpx.AsyncClient(transport=transport, trust_env=False, timeout=30) as client:
        return await client.request(
            method, url, content=pieces() if chunked else b" " * size, headers=dict(headers)
        )


async def refused_over_a_socket(
    app: Any, path: str, *, chunked: bool, headers: Mapping[str, str], method: str = "POST"
) -> list[httpx.Response]:
    """상한 (``SOCKET_LIMIT``) 의 1.5배 본문을 여러 번 보낸 응답들 — 끊기면 예외로 실패한다."""
    async with serve(app) as base:
        return [
            await send_sized(
                base + path,
                SOCKET_LIMIT * 3 // 2,
                chunked=chunked,
                headers=headers,
                method=method,
            )
            for _ in range(ROUNDS)
        ]
