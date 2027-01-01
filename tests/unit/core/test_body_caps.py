"""Senders refuse a body over the receiver's cap before any byte leaves (#1263).

훅 하나가 아니라 **배선** 을 본다 — 각 클라이언트가 스스로 만든 httpx 클라이언트를 쓰고 전송 층만
대역으로 바꾼다. 훅을 빼면 넘는 본문이 전송 층에 닿아 빨개진다.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

import httpx
import pytest

from aaestro.agentd.delivery import ResponseDelivery
from aaestro.core.body_caps import (
    A2A_BODY_MAX_BYTES,
    AGENTD_BODY_MAX_BYTES,
    DELIVER_BODY_MAX_BYTES,
    MEMORY_BODY_MAX_BYTES,
)
from aaestro.core.errors import NETWORK_RETRY, AaestroError, CircuitState, ErrorCategory, ErrorCode
from aaestro.core.topology import GraphTopology
from aaestro.memory.client import HttpMemoryAccess
from aaestro.orchestrator.builder import build_graph
from aaestro.protocols.a2a.allowlist import Allowlist, Edge
from aaestro.protocols.a2a.client import A2A_CALL_RETRY, A2AClient
from aaestro.protocols.a2a.sdk import SdkPeerTransport
from aaestro.runtime.control import ControlClient
from tests.fixtures.builders import make_task
from tests.fixtures.topologies import mission_dict

CARD = {
    "name": "planner",
    "description": "peer",
    "version": "0.1.0",
    "capabilities": {"streaming": True},
    "defaultInputModes": ["text/plain"],
    "defaultOutputModes": ["text/plain"],
    "skills": [],
    "supportedInterfaces": [
        {"url": "http://peer.test/", "protocolBinding": "JSONRPC", "protocolVersion": "1.0"}
    ],
}

Send = Callable[[str], Awaitable[Any]]


@pytest.fixture
def received(monkeypatch) -> list[int]:
    """받는 쪽에 닿은 POST 본문의 크기들 — 카드 조회 (GET) 만 답하고 나머지는 503 이다."""
    sizes: list[int] = []

    async def handle(_self: Any, request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json=CARD)
        sizes.append(len(request.content))
        return httpx.Response(503)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", handle)
    return sizes


def peer_client(**overrides: Any) -> A2AClient:
    return A2AClient(
        agent="researcher",
        allowlist=Allowlist(
            edges=frozenset({Edge(caller="researcher", callee="planner")}), secret=b"k"
        ),
        transport=SdkPeerTransport(
            agent="researcher", addresses={"planner": ("http://peer.test",)}
        ),
        **overrides,
    )


async def control_invoke(filler: str) -> None:
    async with ControlClient("http://agent.test", agent="planner") as client:
        await client.invoke(make_task(input={"query": filler}))


async def control_stream(filler: str) -> None:
    async with ControlClient("http://agent.test", agent="planner") as client:
        async for _ in client.stream(make_task(input={"query": filler})):
            pass


async def memory_search(filler: str) -> None:
    access = HttpMemoryAccess(base_url="http://memory.test", token="t", agent="planner")
    try:
        await access.search(filler)
    finally:
        await access.aclose()


async def a2a_call(filler: str) -> None:
    await peer_client().call("planner", make_task(input={"query": filler}))


async def deliver(filler: str) -> None:
    delivery = ResponseDelivery(agent="planner", base_url="http://cp.test", credential="me")
    try:
        await delivery("a" * 64, "run-1", "t-1", {"report": filler})
    finally:
        await delivery.aclose()


@pytest.mark.parametrize(
    ("send", "limit"),
    [
        (control_invoke, AGENTD_BODY_MAX_BYTES),
        (control_stream, AGENTD_BODY_MAX_BYTES),
        (memory_search, MEMORY_BODY_MAX_BYTES),
        (a2a_call, A2A_BODY_MAX_BYTES),
        (deliver, DELIVER_BODY_MAX_BYTES),
    ],
)
async def test_a_body_at_the_cap_is_sent_and_one_more_byte_is_refused_unsent(
    send: Send, limit: int, received: list[int]
):
    with pytest.raises(AaestroError):
        await send("x")
    (envelope,) = received
    at_cap = "x" * (limit - envelope + 1)
    received.clear()

    with pytest.raises(AaestroError) as sent:
        await send(at_cap)
    assert received == [limit]
    assert sent.value.details.get("kind") != "too_large"
    received.clear()

    with pytest.raises(AaestroError) as refused:
        await send(at_cap + "x")

    assert received == []
    error = refused.value
    assert (error.category, error.code, error.retryable) == (
        ErrorCategory.VALIDATION,
        ErrorCode.VAL_002,
        False,
    )
    assert error.details == {"kind": "too_large", "size_bytes": limit + 1, "limit": limit}
    assert "xxxx" not in str(error)


async def test_a2a_refusals_neither_retry_nor_open_the_circuit(received: list[int]):
    waits: list[float] = []

    async def sleep(delay: float) -> None:
        waits.append(delay)

    client = peer_client(retry=A2A_CALL_RETRY, retry_sleep=sleep)
    oversized = make_task(input={"query": "x" * A2A_BODY_MAX_BYTES})
    breaker = client._breaker("planner")  # noqa: SLF001

    for _ in range(breaker.max_failures + 1):
        with pytest.raises(AaestroError) as refused:
            await client.call("planner", oversized)
        assert refused.value.details["kind"] == "too_large"

    assert (received, waits) == ([], [])
    assert (breaker.state, breaker._failures) == (CircuitState.CLOSED, 0)  # noqa: SLF001


async def test_an_oversized_node_input_is_not_retried_by_the_node_or_the_control_client(
    received: list[int],
):
    waits: list[float] = []
    attempts: list[str] = []

    async def sleep(delay: float) -> None:
        waits.append(delay)

    class Runtime:
        async def invoke(self, node: Any, task: Any) -> Any:
            attempts.append(node.id)
            async with ControlClient(
                "http://agent.test", agent=node.id, retry=NETWORK_RETRY, retry_sleep=sleep
            ) as client:
                return await client.invoke(task)

    raw = mission_dict()
    raw["spec"]["nodes"][0]["retry"] = 2
    graph = build_graph(GraphTopology.model_validate(raw), Runtime(), retry_sleep=sleep)

    with pytest.raises(AaestroError) as refused:
        await graph.ainvoke({"query": "x" * AGENTD_BODY_MAX_BYTES})

    assert refused.value.details["kind"] == "too_large"
    assert not NETWORK_RETRY.should_retry(refused.value)
    assert len(attempts) == 1
    assert (received, waits) == ([], [])
