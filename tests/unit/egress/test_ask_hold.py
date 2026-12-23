"""Calls the registry answers ``ask`` are held until an operator decides (#1073)."""

from __future__ import annotations

import asyncio

import pytest
import structlog.testing

from aaestro.access.client import AskOutcome
from aaestro.access.model import AskStatus, ResourceKind
from aaestro.egress.mcp import CLIENT_GONE
from tests.unit.egress.test_mcp import Identities, Server, client_for, post, termination


def asked_call(name: str, request_id: int = 7, **arguments) -> dict:
    params = {"name": name, "arguments": arguments}
    return {"jsonrpc": "2.0", "id": request_id, "method": "tools/call", "params": params}


async def held(tmp_path, registry: Identities, body) -> tuple:
    server = Server()
    async with client_for(termination(tmp_path, registry, server)) as client:
        with structlog.testing.capture_logs() as logs:
            response = await post(client, body=body)
    return response, server, logs


async def test_an_approved_tool_goes_to_the_server_once(tmp_path):
    registry = Identities()
    registry.asking.add("corp/search")
    response, server, logs = await held(tmp_path, registry, asked_call("search", q="x"))

    assert response.status_code == 200 and len(server.seen) == 1
    assert registry.held == [("researcher", "mcp_tool", "corp/search", '{"q": "x"}')]
    [settled] = [entry for entry in logs if entry["event"] == "access ask settled"]
    assert settled["status"] == "approved" and "duration_ms" in settled
    assert all('"q"' not in str(entry) for entry in logs), "인자가 로그에 실렸다"


@pytest.mark.parametrize(
    ("outcome", "phrase"),
    [
        (AskOutcome(AskStatus.DENIED, "too risky"), "ACC_001: mcp_tool denied by an operator"),
        (AskOutcome(AskStatus.EXPIRED), "ACC_001: mcp_tool held until it expired"),
        (AskOutcome(AskStatus.DENIED, decided=False), "ACC_001: mcp_tool held but no decision"),
    ],
)
async def test_a_tool_without_approval_never_reaches_the_server(tmp_path, outcome, phrase):
    registry = Identities()
    registry.asking.add("corp/search")
    registry.outcomes["corp/search"] = outcome
    response, server, logs = await held(tmp_path, registry, asked_call("search", 11))

    message = response.json()["error"]["message"]
    assert response.json()["id"] == 11 and message.startswith(phrase)
    assert server.seen == [], "승인되지 않은 호출이 서버로 갔다"
    if outcome.reason:
        assert outcome.reason in message, "운영자 사유가 에이전트에 닿지 않는다"
        assert all(outcome.reason not in str(entry) for entry in logs), "사유가 로그에 실렸다"


async def test_a_call_that_cannot_be_held_is_acc_002(tmp_path):
    registry = Identities()
    registry.asking.add("corp/search")
    registry.hold_down = True
    response, server, _ = await held(tmp_path, registry, asked_call("search", 11))

    assert response.json()["error"]["message"].startswith("ACC_002")
    assert server.seen == []


async def test_an_allowed_tool_is_never_held(tmp_path):
    registry = Identities()
    registry.asking.add("corp/search")
    response, server, _ = await held(tmp_path, registry, asked_call("fetch"))

    assert response.status_code == 200 and len(server.seen) == 1
    assert registry.held == [], "허용된 도구가 보류됐다"


async def test_an_asked_server_host_is_held_too(tmp_path):
    registry = Identities()
    registry.asking.add("mcp.corp.example")
    response, server, _ = await held(tmp_path, registry, asked_call("fetch"))

    assert response.status_code == 200 and len(server.seen) == 1
    assert [(kind, target) for _a, kind, target, _s in registry.held] == [
        ("egress", "mcp.corp.example")
    ]


async def test_a_refused_server_host_answers_one_request_as_a_json_rpc_error(tmp_path):
    """비2xx 의 다른 본문은 SDK 가 일반 문구로 바꿔 사유가 모델에 닿지 않는다."""
    registry = Identities()
    registry.asking.add("mcp.corp.example")
    registry.outcomes["mcp.corp.example"] = AskOutcome(AskStatus.DENIED, "not this server")
    response, server, _ = await held(tmp_path, registry, asked_call("fetch", 5))

    assert response.status_code == 200 and server.seen == []
    message = response.json()["error"]["message"]
    assert response.json()["id"] == 5 and message.startswith("ACC_001: egress denied by an")
    assert "not this server" in message


async def test_a_batch_with_a_denied_tool_asks_the_operator_nothing(tmp_path):
    registry = Identities()
    registry.asking.add("corp/search")
    registry.allowed.discard("corp/fetch")
    body = [asked_call("search", 1), asked_call("fetch", 2)]
    response, server, _ = await held(tmp_path, registry, body)

    assert response.status_code == 403 and server.seen == []
    assert registry.held == [], "보내지 않을 묶음을 운영자에게 물었다"


async def test_a_batch_of_asked_tools_goes_once_every_one_is_approved(tmp_path):
    registry = Identities()
    registry.asking |= {"corp/search", "corp/fetch"}
    body = [asked_call("search", 1), asked_call("fetch", 2)]
    response, server, _ = await held(tmp_path, registry, body)

    assert response.status_code == 200 and len(server.seen) == 1
    assert sorted(target for _a, _k, target, _s in registry.held) == ["corp/fetch", "corp/search"]


async def test_one_refusal_in_a_batch_sends_nothing_and_cancels_the_other_wait(tmp_path):
    registry = Identities()
    registry.asking |= {"corp/search", "corp/fetch"}
    registry.outcomes["corp/search"] = AskOutcome(AskStatus.DENIED, "no")
    registry.gates["corp/fetch"] = asyncio.Event()  # 결정이 오지 않는다
    body = [asked_call("search", 1), asked_call("fetch", 2)]
    response, server, _ = await held(tmp_path, registry, body)

    assert response.status_code == 403 and server.seen == []
    assert registry.cancelled == ["corp/fetch"], "남은 대기가 취소되지 않았다"


class GoneRequest:
    """본문을 다 읽은 뒤 끊긴 에이전트."""

    def __init__(self, gone: asyncio.Event) -> None:
        self.gone = gone

    async def receive(self) -> dict:
        await self.gone.wait()
        return {"type": "http.disconnect"}


def held_forever(tmp_path) -> tuple:
    registry = Identities()
    registry.asking.add("corp/search")
    registry.gates["corp/search"] = asyncio.Event()  # 결정이 오지 않는다
    return registry, termination(tmp_path, registry, Server())


async def test_a_disconnected_agent_ends_the_wait(tmp_path):
    registry, target = held_forever(tmp_path)
    verdict = await registry.decide("cred-researcher", ResourceKind.MCP_TOOL, "corp/search")
    gone = asyncio.Event()
    gone.set()
    entry = (verdict, ResourceKind.MCP_TOOL, "corp/search", "{}")

    refused = await target._hold_all(GoneRequest(gone), [entry])

    assert refused == CLIENT_GONE
    assert registry.cancelled == ["corp/search"]
    assert asyncio.all_tasks() == {asyncio.current_task()}, "대기 태스크가 남았다"


async def test_cancelling_the_request_cancels_the_wait(tmp_path):
    registry, target = held_forever(tmp_path)
    verdict = await registry.decide("cred-researcher", ResourceKind.MCP_TOOL, "corp/search")
    entry = (verdict, ResourceKind.MCP_TOOL, "corp/search", "{}")
    task = asyncio.ensure_future(target._hold_all(GoneRequest(asyncio.Event()), [entry]))
    for _ in range(100):
        if registry.held:
            break
        await asyncio.sleep(0)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert registry.cancelled == ["corp/search"]
    assert asyncio.all_tasks() == {asyncio.current_task()}, "대기 태스크가 남았다"
