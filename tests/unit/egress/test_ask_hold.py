"""Calls the registry answers ``ask`` are held until an operator decides (#1073)."""

from __future__ import annotations

import asyncio
import json

import pytest
import structlog.testing

from aaestro.access.client import AskOutcome
from aaestro.access.model import AskStatus, ResourceKind, ask_summary
from aaestro.core.tools import MCP_TASK_HEADER as TASK_HEADER
from aaestro.core.tools import encode_task_claim
from aaestro.egress.mcp import CLIENT_GONE
from tests.fixtures.keys import RESEARCHER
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
    assert registry.held == [(RESEARCHER, "mcp_tool", "corp/search", '{"q": "x"}')]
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


async def test_a_key_cut_at_the_summary_limit_is_masked_before_it_is_cut(tmp_path):
    """먼저 자르면 경계에 걸친 키 조각이 패턴의 최소 길이에 못 미쳐 가려지지 않는다."""
    registry = Identities()
    registry.asking.add("corp/search")
    # 직렬화한 인자에서 키가 990번째 글자에 시작해 1000자 경계에 걸린다
    await held(tmp_path, registry, asked_call("search", q="x" * 983 + "sk-ant-" + "A" * 30))

    [(_agent, _kind, _target, sent)] = registry.held
    assert "sk-ant-" not in sent, "키 조각이 보류 요약에 남았다"
    # 레지스트리가 다시 가려도 (같은 함수) 조각은 되살아나지 않는다
    assert "sk-ant-" not in ask_summary(sent)


async def test_held_summary_secret_with_spaces_is_masked_by_key_and_body_is_unchanged(tmp_path):
    """문자열 마스커는 공백에서 멈춘다 — 구조에서 키 이름으로 가린 뒤 직렬화해야 다 가려진다."""
    registry = Identities()
    registry.asking.add("corp/search")
    body = asked_call(
        "search",
        password="a b c",
        nested={"auth": {"api_key": "k1 k2"}},
        items=[{"token": "t1 t2"}, "plain"],
    )
    # 정규 직렬화와 다른 바이트 — 프록시가 본문을 다시 직렬화하면 아래 바이트 비교가 실패한다
    sent = json.dumps(body, indent=1).encode()
    response, server, _logs = await held(tmp_path, registry, sent)

    [(_agent, _kind, _target, summary)] = registry.held
    for leaked in ("a b c", "b c", "k1 k2", "k2", "t1 t2", "t2"):
        assert leaked not in summary, f"비밀값 조각이 보류 요약에 남았다: {leaked!r}"
    assert '"plain"' in summary, "비밀이 아닌 값까지 가렸다"
    assert response.status_code == 200
    [forwarded] = server.seen
    assert forwarded.content == sent, "전달 본문이 보낸 바이트와 다르다"


async def test_an_asked_host_and_an_asked_tool_are_held_together(tmp_path):
    """차례로 기다리면 보류 예산이 둘이 되어 agentd 의 도구 상한을 넘긴다."""
    registry = Identities()
    registry.asking |= {"mcp.corp.example", "corp/search"}
    gates = {target: asyncio.Event() for target in registry.asking}
    registry.gates.update(gates)
    request = asyncio.ensure_future(held(tmp_path, registry, asked_call("search")))
    for _ in range(200):
        if len(registry.held) == 2 or request.done():
            break
        await asyncio.sleep(0.01)
    both = sorted((kind, target) for _a, kind, target, _s in registry.held)
    # 결정 순서와 무관하다 — 도구 먼저 결정해도 호스트 결정을 기다린다
    gates["corp/search"].set()
    await asyncio.sleep(0)
    gates["mcp.corp.example"].set()
    response, server, _ = await request

    assert both == [("egress", "mcp.corp.example"), ("mcp_tool", "corp/search")]
    assert response.status_code == 200 and len(server.seen) == 1


async def test_a_denied_host_holds_no_tool(tmp_path):
    registry = Identities()
    registry.asking.add("corp/search")
    registry.allowed.discard("mcp.corp.example")
    response, server, _ = await held(tmp_path, registry, asked_call("search"))

    assert response.status_code == 403 and server.seen == []
    assert registry.held == [], "보내지 않을 호출을 운영자에게 물었다"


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
        self.headers: dict[str, str] = {}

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


# --- 승인 기억 (#1074) -----------------------------------------------------------


async def held_with(tmp_path, registry: Identities, body, **headers) -> tuple:
    server = Server()
    async with client_for(termination(tmp_path, registry, server)) as client:
        with structlog.testing.capture_logs() as logs:
            response = await post(client, body=body, **headers)
    return response, server, logs


async def test_the_task_header_reaches_every_hold_but_never_the_server(tmp_path):
    """호스트 · 도구 보류 모두에 (호출자, 태스크 id) 가 실리고, upstream 에는 헤더가 가지 않는다.

    비-ASCII 태스크 id 도 헤더 인코딩을 지나 원래 값 그대로 레지스트리에 닿는다."""
    registry = Identities()
    registry.asking |= {"mcp.corp.example", "corp/search"}
    claim = encode_task_claim("planner", "작업 1")
    response, server, _ = await held_with(
        tmp_path, registry, asked_call("search"), **{TASK_HEADER: claim}
    )

    assert response.status_code == 200
    assert registry.claims == [("planner", "작업 1"), ("planner", "작업 1")]
    [forwarded] = server.seen
    assert TASK_HEADER not in forwarded.headers, "태스크 id 가 upstream MCP 서버로 나갔다"


async def test_a_remembered_approval_does_not_wait_for_a_decision(tmp_path):
    """레지스트리가 승인 기억으로 곧바로 승인하면 결정을 기다리지 않는다 (게이트는 닫힌 채)."""
    registry = Identities()
    registry.asking.add("corp/search")
    registry.remembered.add("corp/search")
    registry.gates["corp/search"] = asyncio.Event()  # 기다리면 끝나지 않는다
    response, server, logs = await asyncio.wait_for(
        held_with(
            tmp_path, registry, asked_call("search"), **{TASK_HEADER: encode_task_claim(None, "t")}
        ),
        5,
    )

    assert response.status_code == 200 and len(server.seen) == 1
    assert [entry["event"] for entry in logs if entry["event"].startswith("access ask")] == [
        "access ask remembered"
    ]


@pytest.mark.parametrize(
    "headers",
    [
        pytest.param({}, id="no-header"),
        pytest.param({TASK_HEADER: "task-1"}, id="raw-id-not-encoded"),
        pytest.param({TASK_HEADER: encode_task_claim(None, " padded ")}, id="invalid-task-id"),
        pytest.param({TASK_HEADER: encode_task_claim(" padded ", "t")}, id="invalid-caller"),
        pytest.param({TASK_HEADER: "A" * 2049}, id="too-long"),
    ],
)
async def test_a_missing_or_malformed_task_header_holds_without_a_task(tmp_path, headers):
    registry = Identities()
    registry.asking.add("corp/search")
    registry.remembered.add("corp/search")
    response, _server, logs = await held_with(tmp_path, registry, asked_call("search"), **headers)

    assert response.status_code == 200
    assert registry.claims == [None], "형식이 틀린 주장이 기억 조회에 쓰였다"
    assert any(entry["event"] == "access ask held" for entry in logs)
    assert all(" padded " not in str(entry) for entry in logs), "헤더 값이 로그에 실렸다"
