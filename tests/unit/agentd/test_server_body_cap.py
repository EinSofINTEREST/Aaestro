"""The Control API caps the request body before it is read (#774)."""

from __future__ import annotations

import asyncio
import json

import pytest

from aaestro.agentd.server import AgentRuntime, create_app
from aaestro.core.agent import TaskResult
from aaestro.core.body_caps import AGENTD_BODY_MAX_BYTES
from aaestro.core.events import DoneEvent
from tests.fixtures.builders import make_task

TOKEN = "agent-token"
LIMIT = AGENTD_BODY_MAX_BYTES
ROUTES = ["/v1/invoke", "/v1/stream"]


class _Executor:
    async def execute(self, task):
        return TaskResult.completed(task, output={})

    async def stream(self, task):
        yield DoneEvent(task_id=task.task_id, output={})


async def call(path, chunks, *, declared=None, token=TOKEN, method="POST", disconnect_after=None):
    """ASGI 로 직접 부른다 — receive 호출 수와 읽은 바이트를 센다."""
    headers = [(b"content-type", b"application/json")]
    if declared is not None:
        raw = declared if isinstance(declared, bytes) else str(declared).encode()
        headers.append((b"content-length", raw))
    if token:
        headers.append((b"authorization", f"Bearer {token}".encode()))
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": headers,
        "client": ("test", 1),
        "server": ("test", 80),
        "scheme": "http",
        "root_path": "",
    }
    pending = list(chunks)
    stats = {"receive": 0, "read": 0}

    async def receive():
        stats["receive"] += 1
        if disconnect_after is not None and stats["receive"] > disconnect_after:
            return {"type": "http.disconnect"}
        if not pending:
            await asyncio.Event().wait()  # 본문 뒤에는 클라이언트가 붙어 있다 (SSE 가 끝까지 돈다)
        body = pending.pop(0)
        stats["read"] += len(body)
        return {"type": "http.request", "body": body, "more_body": bool(pending)}

    sent = []

    async def send(message):
        sent.append(message)

    runtime = AgentRuntime(agent="a", executor=_Executor())
    await create_app(runtime, token=TOKEN)(scope, receive, send)
    status = next(m["status"] for m in sent if m["type"] == "http.response.start")
    body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    call.headers = {
        k.decode(): v.decode()
        for k, v in next(m for m in sent if m["type"] == "http.response.start")["headers"]
    }
    return status, body, stats


def valid_body(size: int) -> bytes:
    task = make_task(input={"pad": ""}).model_dump(mode="json")
    pad = size - len(json.dumps(task).encode())
    task["input"]["pad"] = "a" * pad
    body = json.dumps(task).encode()
    assert len(body) == size
    return body


@pytest.mark.parametrize("path", ROUTES)
async def test_declared_over_the_limit_is_refused_without_reading(path):
    status, body, stats = await call(path, [b"x"], declared=LIMIT + 1)

    assert (status, stats["receive"]) == (413, 0)
    assert json.loads(body)["code"] == "VAL_002"


@pytest.mark.parametrize("path", ROUTES)
async def test_chunked_over_the_limit_stops_at_the_overflowing_chunk(path):
    chunk = b"a" * (LIMIT // 4)
    chunks = [chunk] * 8  # 누적이 다섯 번째 청크에서 넘는다

    status, body, stats = await call(path, chunks)

    assert status == 413
    assert json.loads(body)["code"] == "VAL_002"
    assert stats["receive"] == 5
    assert stats["read"] == 5 * len(chunk)


async def test_a_body_exactly_at_the_limit_is_not_refused():
    status, _body, _stats = await call("/v1/invoke", [valid_body(LIMIT)], declared=LIMIT)

    assert status == 200


@pytest.mark.parametrize("path", ROUTES)
async def test_without_a_token_a_large_body_is_401_and_unread(path):
    status, _body, stats = await call(path, [b"x"], declared=LIMIT * 10, token=None)

    assert (status, stats["receive"]) == (401, 0)


@pytest.mark.parametrize("path", ROUTES)
async def test_refusal_closes_the_connection_and_names_no_agent(path):
    status, body, _stats = await call(path, [b"x"], declared=LIMIT + 1)

    assert status == 413
    assert call.headers["connection"] == "close"
    assert json.loads(body)["agent"] is None


@pytest.mark.parametrize("path", ROUTES)
async def test_a_client_that_disconnects_mid_body_is_400_not_500(path):
    chunks = [b"a" * 10, b"a" * 10]

    status, body, _stats = await call(path, chunks, disconnect_after=1)

    assert status == 400
    assert json.loads(body)["code"] == "VAL_002"


@pytest.mark.parametrize("declared", [b"\xb2", b"-1", b"abc"])
async def test_a_content_length_that_is_not_ascii_digits_is_not_a_server_error(declared):
    task = valid_body(500)

    status, _body, _stats = await call("/v1/invoke", [task], declared=declared)

    assert status != 500


async def test_a_stream_within_the_limit_round_trips():
    status, body, _stats = await call("/v1/stream", [valid_body(LIMIT // 2)])

    assert status == 200
    assert b'"type":"done"' in body.replace(b" ", b"")


async def test_routes_without_a_body_still_work():
    card, _b, _s = await call("/v1/card", [b""], method="GET")
    cancel, _b, _s = await call("/v1/cancel/t1", [b""])

    assert card == 200
    assert cancel in (200, 404)  # 진행 중 태스크가 없으면 NF_001 — 상한이 막지 않는다는 것만 본다
