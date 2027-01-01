"""Control API 2xx 본문 · SSE 프레임 상한 (#1221).

신뢰하지 않는 에이전트 컨테이너가 끝없는 2xx 본문이나 줄 끝 없는 스트림 줄로 runtime 메모리를
붙들지 못한다. 상한을 넘으면 다 읽지 않고 비재시도 ``RT_002`` (받은 값 없음) 로 끝나고, 상한 안의
응답은 이전과 같이 해석된다. 상한은 monkeypatch 로 작게 줄여 검사한다.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx
import pytest

from aaestro.core.agent import TaskStatus
from aaestro.core.errors import NETWORK_RETRY, AaestroError, CircuitBreaker
from aaestro.core.events import DoneEvent, TokenEvent
from aaestro.runtime import control
from aaestro.runtime.control import ControlClient
from aaestro.runtime.health import HealthMonitor
from aaestro.runtime.lifecycle import AgentLifecycle, AgentState
from tests.fixtures.builders import make_task

BASE_URL = "http://agent-researcher:8080"
# fixture 가 줄이기 전의 실제 값
REAL_LIMIT = control.CONTROL_RESPONSE_BODY_MAX_BYTES
LIMIT = 1000
SECRET = b"agent-written-value"


@pytest.fixture(autouse=True)
def small_limit(monkeypatch):
    monkeypatch.setattr(control, "CONTROL_RESPONSE_BODY_MAX_BYTES", LIMIT)


class CountingBody(httpx.AsyncByteStream):
    """청크를 하나씩 내며 몇 개를 소비했는지, 닫혔는지 기록하는 본문."""

    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks
        self.consumed = 0
        self.closed = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for chunk in self._chunks:
            self.consumed += 1
            yield chunk

    async def aclose(self) -> None:
        self.closed = True


@asynccontextmanager
async def client_for(responses, *, retry=None) -> AsyncIterator[ControlClient]:
    """``responses`` 는 응답 하나 또는 요청마다 새 응답을 만드는 함수."""
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return responses() if callable(responses) else responses

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as transport:
        client = ControlClient(BASE_URL, agent="researcher", client=transport, retry=retry)
        client.calls = calls  # type: ignore[attr-defined]
        yield client


def result_body(size: int) -> bytes:
    """정확히 ``size`` 바이트인 TaskResult JSON — 뒤의 공백은 JSON 이 허용한다."""
    raw = json.dumps({"task_id": "t", "status": "completed", "output": {}, "usage": {}}).encode()
    return raw + b" " * (size - len(raw))


def event_line(size: int) -> bytes:
    """줄 끝을 뺀 길이가 정확히 ``size`` 바이트인 SSE data 줄."""
    raw = b'data: {"task_id": "t1", "type": "token", "text": "x"}'
    return raw + b" " * (size - len(raw))


def assert_too_large(err: AaestroError, *, kind: str, size: int) -> None:
    assert (err.code, err.retryable) == ("RT_002", False)
    assert err.details == {"kind": kind, "size_bytes": size, "limit": LIMIT}
    assert SECRET.decode() not in str(err)
    assert err.__cause__ is None


def test_the_real_cap_matches_the_agentd_request_cap():
    from aaestro.core.body_caps import AGENTD_BODY_MAX_BYTES

    assert REAL_LIMIT == 4 * 1024 * 1024 == AGENTD_BODY_MAX_BYTES


# --- /invoke (2xx 본문) ----------------------------------------------------


async def test_invoke_stops_reading_at_the_chunk_past_the_cap():
    body = CountingBody([SECRET.ljust(100, b"x")] * 100)

    async with client_for(httpx.Response(200, stream=body)) as client:
        with pytest.raises(AaestroError) as exc_info:
            await client.invoke(make_task())

    assert_too_large(exc_info.value, kind="body", size=1100)
    assert body.consumed == 11
    assert body.closed


async def test_invoke_declared_length_over_the_cap_is_never_read():
    body = CountingBody([SECRET] * 100)
    response = httpx.Response(200, headers={"content-length": "5000"}, stream=body)

    async with client_for(response) as client:
        with pytest.raises(AaestroError) as exc_info:
            await client.invoke(make_task())

    assert_too_large(exc_info.value, kind="body", size=5000)
    assert body.consumed == 0
    assert body.closed


@pytest.mark.parametrize("declared", [False, True])
@pytest.mark.parametrize(("size", "ok"), [(LIMIT - 1, True), (LIMIT, True), (LIMIT + 1, False)])
async def test_invoke_cap_boundary(size, ok, declared):
    data = result_body(size)
    # content= 는 길이를 선언한다, stream= 은 선언 없이 흘린다
    response = (
        httpx.Response(200, content=data)
        if declared
        else httpx.Response(200, stream=CountingBody([data[:300], data[300:]]))
    )

    async with client_for(response) as client:
        if ok:
            assert (await client.invoke(make_task())).status is TaskStatus.COMPLETED
            return
        with pytest.raises(AaestroError) as exc_info:
            await client.invoke(make_task())

    assert_too_large(exc_info.value, kind="body", size=size)


# --- /stream (SSE 프레임) --------------------------------------------------


async def _stream(response: httpx.Response) -> list:
    async with client_for(response) as client:
        return [event async for event in client.stream(make_task())]


async def test_stream_line_without_end_stops_buffering_past_the_cap():
    body = CountingBody([b"data: " + SECRET] + [b"x" * 100] * 100)

    with pytest.raises(AaestroError) as exc_info:
        await _stream(httpx.Response(200, stream=body))

    assert_too_large(exc_info.value, kind="frame", size=6 + len(SECRET) + 1000)
    assert body.consumed == 11
    assert body.closed


async def test_stream_complete_line_over_the_cap_in_one_chunk_is_refused():
    line = b"data: " + SECRET + b"x" * LIMIT
    body = CountingBody([event_line(60) + b"\n" + line + b"\n", event_line(60) + b"\n"])

    with pytest.raises(AaestroError) as exc_info:
        await _stream(httpx.Response(200, stream=body))

    assert_too_large(exc_info.value, kind="frame", size=len(line))
    assert body.consumed == 1
    assert body.closed


@pytest.mark.parametrize(("size", "ok"), [(LIMIT - 1, True), (LIMIT, True), (LIMIT + 1, False)])
async def test_stream_frame_cap_boundary(size, ok):
    line = event_line(size)
    body = CountingBody([line[:400], line[400:] + b"\n"])

    if ok:
        events = await _stream(httpx.Response(200, stream=body))
        assert [e.text for e in events] == ["x"]
        return
    with pytest.raises(AaestroError) as exc_info:
        await _stream(httpx.Response(200, stream=body))
    assert_too_large(exc_info.value, kind="frame", size=size)


async def test_stream_many_frames_past_the_cap_in_total_are_read_as_before():
    lines = b"".join(event_line(300) + b"\n\n" for _ in range(10))
    done = b'data: {"task_id": "t1", "type": "done", "status": "completed"}\n'

    events = await _stream(httpx.Response(200, stream=CountingBody([lines, done])))

    assert [type(e) for e in events] == [TokenEvent] * 10 + [DoneEvent]


async def test_stream_line_endings_and_chunk_splits_are_read_as_before():
    """CRLF · CR · 청크 경계에서 갈린 CRLF · 끝의 줄 끝 없는 줄 — 모두 이벤트 하나씩."""
    one = b'data: {"task_id": "t1", "type": "token", "text": "\xec\x95\x88"}'
    # 첫 CRLF 는 CR 과 LF 사이에서 청크가 갈린다
    chunks = [one + b"\r", b"\n" + one + b"\r" + one[:20], one[20:] + b"\r\n: keep\n" + one]

    events = await _stream(httpx.Response(200, stream=CountingBody(chunks)))

    assert [e.text for e in events] == ["안"] * 4


async def test_stream_frame_over_the_cap_after_opened_closes_the_response():
    opened: list[bool] = []

    async def on_open() -> None:
        opened.append(True)

    body = CountingBody([event_line(60) + b"\n\n", b"data: " + SECRET * 100, b"x" * 100])
    events = []

    async with client_for(httpx.Response(200, stream=body)) as client:
        with pytest.raises(AaestroError) as exc_info:
            async for event in client.stream(make_task(), opened=on_open):
                events.append(event)

    assert opened == [True]
    assert len(events) == 1
    assert_too_large(exc_info.value, kind="frame", size=6 + len(SECRET) * 100)
    assert body.consumed == 2
    assert body.closed


async def test_stream_consumer_leaving_closes_without_reading_the_rest():
    body = CountingBody([event_line(60) + b"\n\n"] * 50)

    async with client_for(httpx.Response(200, stream=body)) as client:
        events = client.stream(make_task())
        first = await anext(events)
        await events.aclose()

    assert first.text == "x"
    assert body.consumed == 1
    assert body.closed


async def test_stream_unescaped_line_separators_stay_in_one_event():
    """agentd 의 model_dump_json 은 U+2028 · U+2029 · U+0085 를 이스케이프하지 않는다 —
    옛 aiter_lines 는 거기서 줄을 갈라 RT_002 였다."""
    text = "a\u2028b\u2029c\x85d"
    frame = json.dumps(
        {"task_id": "t1", "type": "token", "text": text}, ensure_ascii=False
    ).encode()

    events = await _stream(httpx.Response(200, stream=CountingBody([b"data: " + frame + b"\n\n"])))

    assert [e.text for e in events] == [text]


# --- 형제 경로 · 재시도 · breaker ------------------------------------------


def too_big() -> httpx.Response:
    return httpx.Response(200, stream=CountingBody([SECRET.ljust(LIMIT + 1, b"x")]))


async def test_health_body_over_the_cap_is_rt_002():
    async with client_for(too_big) as client:
        with pytest.raises(AaestroError) as exc_info:
            await client.health()

    assert_too_large(exc_info.value, kind="body", size=LIMIT + 1)


@pytest.mark.parametrize(
    "call",
    [
        lambda c: c.card(),
        lambda c: c.cancel("t1"),
        lambda c: c.reload(),
        lambda c: c.steer("t1", "go", by="op"),
        lambda c: c.steer_task("ref1", "go", by="op", steer_id="s1"),
        lambda c: c.steer_record("s1"),
    ],
    ids=["card", "cancel", "reload", "steer", "steer_task", "steer_record"],
)
async def test_sibling_body_over_the_cap_is_rt_002(call):
    async with client_for(too_big) as client:
        with pytest.raises(AaestroError) as exc_info:
            await call(client)

    assert_too_large(exc_info.value, kind="body", size=LIMIT + 1)


@pytest.mark.parametrize("declared", ["abc", "1,1", "0" * 50 + "500"])
async def test_unusable_or_small_declared_length_is_counted_while_reading(declared):
    """숫자가 아니거나 상한 안을 선언한 길이는 믿지 않고 읽으며 센다 — 넘는 청크에서 멈춘다."""
    body = CountingBody([SECRET.ljust(100, b"x")] * 100)
    response = httpx.Response(200, headers={"content-length": declared}, stream=body)

    async with client_for(response) as client:
        with pytest.raises(AaestroError) as exc_info:
            await client.health()

    assert_too_large(exc_info.value, kind="body", size=1100)
    assert body.consumed == 11


async def test_long_zero_prefixed_declared_length_over_the_cap_is_never_read():
    body = CountingBody([SECRET] * 10)
    response = httpx.Response(200, headers={"content-length": "0" * 50 + "5000"}, stream=body)

    async with client_for(response) as client:
        with pytest.raises(AaestroError) as exc_info:
            await client.health()

    assert_too_large(exc_info.value, kind="body", size=5000)
    assert body.consumed == 0


async def test_tasks_body_over_the_cap_is_not_retried():
    """읽기 재시도 (``_retrying_read``) 는 비재시도 ``RT_002`` 에서 멈춘다 — 깨진 본문과 같다."""
    async with client_for(too_big, retry=NETWORK_RETRY) as client:
        with pytest.raises(AaestroError) as exc_info:
            await client.tasks()
        calls = client.calls  # type: ignore[attr-defined]

    assert_too_large(exc_info.value, kind="body", size=LIMIT + 1)
    assert calls == ["/v1/tasks"]


async def test_drain_reads_its_unused_body_only_up_to_the_cap():
    body = CountingBody([SECRET.ljust(600, b"x")] * 10)

    async with client_for(httpx.Response(200, stream=body)) as client:
        with pytest.raises(AaestroError) as exc_info:
            await client.drain()

    assert_too_large(exc_info.value, kind="body", size=1200)
    assert body.consumed == 2


async def test_health_body_over_the_cap_counts_as_a_breaker_failure():
    lifecycle = AgentLifecycle(agent="researcher")
    for state in (AgentState.BUILT, AgentState.STARTING, AgentState.READY):
        lifecycle.transition(state)
    breaker = CircuitBreaker(max_failures=1)

    async with client_for(too_big) as client:
        monitor = HealthMonitor(
            agent="researcher",
            probe=client,
            lifecycle=lifecycle,
            breaker=breaker,
            ready_once=True,
        )
        await monitor.check_once()

    assert monitor.consecutive_failures == 1
    assert not breaker.can_attempt()
