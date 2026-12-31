"""Every refusal the proxy itself answers has one typed body (#1201)."""

from __future__ import annotations

import asyncio
import json
import socket

import httpx
import pytest

from aaestro.access.client import AskOutcome
from aaestro.access.model import AskStatus, ResourceKind
from aaestro.egress.connect import MAX_HEADER_BYTES
from aaestro.egress.providers import (
    ANTHROPIC_ENDPOINTS,
    EGRESS_ERROR_CODE_HEADER,
    Upstream,
    create_provider_app,
)
from tests.unit.egress.test_connect import PUBLIC, Registry, basic, connect, proxy_for, running
from tests.unit.egress.test_mcp import (
    TOKEN,
    Identities,
    Server,
    SessionEchoingServer,
    client_for,
    post,
    termination,
    tool_call,
)

KEY = "sk-real-provider-key"
CREDENTIAL = "cred-researcher"

KINDS = {
    "ACC_001": ("forbidden", False),
    "ACC_002": ("network", True),
    "VAL_002": ("validation", False),
    "NF_001": ("not_found", False),
    "NET_001": ("network", True),
    "CFG_001": ("config", False),
    "CFG_002": ("config", False),
}


def typed(code: str, message: str) -> dict:
    """그 코드의 거절 payload 전체 — details 는 늘 비어 있다."""
    category, retryable = KINDS[code]
    return {
        "category": category,
        "code": code,
        "message": message,
        "agent": None,
        "task_id": None,
        "retryable": retryable,
        "details": {},
    }


def assert_refused(status: int, text: str, expected: tuple[int, str, str]) -> None:
    want, code, message = expected
    assert (status, json.loads(text)) == (want, {"error": typed(code, message)})
    for secret in (CREDENTIAL, "stolen", TOKEN, KEY):
        assert secret not in text, "거절 본문에 자격이 실렸다"


# --- provider 창구 -------------------------------------------------------------------


def unreachable(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("refused")


async def ask_provider(
    registry: Registry,
    path: str,
    *,
    key: str = CREDENTIAL,
    base_url: str = "https://api.example",
    failure: Exception | None = None,
) -> httpx.Response:
    async def resolver(host, port):
        if failure is not None:
            raise failure
        return [PUBLIC]

    app = create_provider_app(
        registry,
        {
            "anthropic": Upstream(
                base_url=base_url, target="anthropic", api_key=KEY, endpoints=ANTHROPIC_ENDPOINTS
            )
        },
        http=httpx.AsyncClient(transport=httpx.MockTransport(unreachable)),
        resolver=resolver,
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://egress"
    ) as client:
        return await client.post(path, json={}, headers={"x-api-key": key})


MESSAGES = "/anthropic/v1/messages"


@pytest.mark.parametrize(
    ("change", "path", "options", "expected"),
    [
        (None, MESSAGES, {"key": ""}, (401, "ACC_001", "agent identity required")),
        (None, MESSAGES, {"key": "stolen"}, (401, "ACC_001", "agent identity refused")),
        ("deny", MESSAGES, {}, (403, "ACC_001", "provider denied for this agent")),
        (
            None,
            "/anthropic/v1/files",
            {},
            (403, "ACC_001", "provider endpoint not allowed through the proxy"),
        ),
        ("down", MESSAGES, {}, (503, "ACC_002", "access registry unreachable")),
        (None, "/openai/v1/chat", {}, (404, "NF_001", "unknown provider")),
        (None, "/decision/ghost/v1/x", {}, (404, "NF_001", "unknown decision provider")),
        (None, MESSAGES, {}, (502, "NET_001", "provider unreachable")),
        (
            None,
            MESSAGES,
            {"base_url": "http://plain.example"},
            (502, "CFG_001", "plain http is sent only to an upstream that resolves privately"),
        ),
    ],
)
async def test_provider_refusal_is_typed_and_only_decisions_carry_the_header(
    change, path, options, expected
):
    registry = Registry()
    if change != "deny":
        registry.allowed.add("anthropic")
    registry.down = change == "down"
    response = await ask_provider(registry, path, **options)

    assert_refused(response.status_code, response.text, expected)
    # 어댑터는 이 헤더만으로 권한 거절을 가른다 — 401 · 404 · 502 에 실리면 회수로 읽힌다
    code = expected[1] if expected[0] in (403, 503) else None
    assert response.headers.get(EGRESS_ERROR_CODE_HEADER) == code


UNRESOLVED = [socket.gaierror("no such name"), TimeoutError()]


@pytest.mark.parametrize("failure", UNRESOLVED)
async def test_an_unresolved_plaintext_provider_is_a_network_failure(failure):
    registry = Registry()
    registry.allowed.add("anthropic")
    response = await ask_provider(
        registry, MESSAGES, base_url="http://plain.example", failure=failure
    )

    assert_refused(
        response.status_code, response.text, (502, "NET_001", "provider did not resolve")
    )
    assert EGRESS_ERROR_CODE_HEADER not in response.headers


async def test_wrong_method_is_typed_but_an_unknown_route_keeps_the_default_404():
    app = create_provider_app(Registry(), {})
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://egress"
    ) as client:
        method = await client.options(MESSAGES, headers={"x-api-key": CREDENTIAL})
        route = await client.get("/nope", headers={"x-api-key": CREDENTIAL})

    assert_refused(method.status_code, method.text, (405, "VAL_002", "method not allowed"))
    assert "POST" in method.headers["allow"] and EGRESS_ERROR_CODE_HEADER not in method.headers
    assert (route.status_code, route.json()) == (404, {"detail": "Not Found"})


# --- 원격 MCP 종단 --------------------------------------------------------------------

LIST = {"jsonrpc": "2.0", "method": "tools/list"}


class GoneServer(Server):
    def handle(self, request: httpx.Request) -> httpx.Response:
        return unreachable(request)


@pytest.mark.parametrize(
    ("change", "options", "sent", "expected"),
    [
        (None, {}, {"credential": None}, (401, "ACC_001", "agent identity required")),
        (None, {}, {"credential": "stolen"}, (401, "ACC_001", "agent identity refused")),
        ("down", {}, {}, (503, "ACC_002", "access registry unreachable")),
        ("deny", {}, {}, (403, "ACC_001", "egress denied: mcp.corp.example")),
        (
            None,
            {},
            {"server": "ghost"},
            (404, "NF_001", "no such remote mcp server declared for this agent"),
        ),
        (None, {}, {"mcp-session-id": "s-1.forged"}, (404, "NF_001", "unknown mcp session")),
        (None, {}, {"body": b"not json"}, (400, "VAL_002", "mcp request is not JSON")),
        (
            None,
            {},
            {"body": {"id": 1, "method": "tools/call"}},
            (400, "VAL_002", "tools/call without a tool name"),
        ),
        (
            None,
            {},
            {"body": tool_call("has space")},
            (400, "VAL_002", "tools/call tool name is not acceptable"),
        ),
        (
            None,
            {"tokens": frozenset()},
            {},
            (502, "CFG_002", "mcp server credential is not provided to the egress proxy"),
        ),
        (
            None,
            {},
            {"server": "lab", "body": LIST},
            (502, "CFG_001", "remote mcp server must use https"),
        ),
        (
            None,
            {
                "allow_plaintext": True,
                "private_destinations": ("lab.internal:9000",),
                "addresses": {"lab.internal": PUBLIC},
            },
            {"server": "lab", "body": LIST},
            (502, "CFG_001", "plain http is sent only to a server that resolves privately"),
        ),
        (
            None,
            {"addresses": {"mcp.corp.example": "10.0.0.5"}},
            {},
            (403, "ACC_001", "remote mcp server resolves to a private address"),
        ),
        (
            None,
            {"upstream": GoneServer()},
            {},
            (502, "NET_001", "remote mcp server unreachable"),
        ),
        (
            None,
            {"upstream": SessionEchoingServer(200)},
            {},
            (502, "CFG_001", "remote mcp server echoed the proxy credential"),
        ),
    ],
)
async def test_mcp_http_refusal_is_typed_without_the_header(
    tmp_path, change, options, sent, expected
):
    registry = Identities()
    registry.down = change == "down"
    if change == "deny":
        registry.allowed.discard("mcp.corp.example")
    options = dict(options)
    server = options.pop("upstream", Server())
    async with client_for(termination(tmp_path, registry, server, **options)) as client:
        response = await post(client, **sent)

    assert_refused(response.status_code, response.text, expected)
    assert EGRESS_ERROR_CODE_HEADER not in response.headers


@pytest.mark.parametrize("failure", UNRESOLVED)
@pytest.mark.parametrize(
    ("options", "sent"),
    [
        ({}, {}),
        (
            {"allow_plaintext": True, "private_destinations": ("lab.internal:9000",)},
            {"server": "lab", "body": LIST},
        ),
    ],
    ids=["https", "plaintext"],
)
async def test_an_unresolved_mcp_server_is_a_network_failure(tmp_path, options, sent, failure):
    async def broken(host, port):
        raise failure

    target = termination(tmp_path, Identities(), Server(), **options)
    target.resolver = broken
    async with client_for(target) as client:
        response = await post(client, **sent)

    assert_refused(
        response.status_code,
        response.text,
        (502, "NET_001", "remote mcp server did not resolve"),
    )
    assert EGRESS_ERROR_CODE_HEADER not in response.headers


class LostAtTheTool(Identities):
    """신원 확인과 호스트 판정은 되고 도구 판정에서만 레지스트리 · 신원을 잃는다."""

    def __init__(self, change: str) -> None:
        super().__init__()
        self.change = change

    async def decide(self, credential, kind, target, mode=None):
        if kind is ResourceKind.MCP_TOOL:
            self.down = self.change == "down"
            if self.change == "unknown":
                self.identities.clear()
        return await super().decide(credential, kind, target, mode)


@pytest.mark.parametrize(
    ("change", "code", "message"),
    [
        ("deny", "ACC_001", "mcp_tool denied: corp/search"),
        ("reason", "ACC_001", "mcp_tool denied by an operator: corp/search (reason: too risky)"),
        ("hold", "ACC_002", "access registry could not hold the call"),
        ("down", "ACC_002", "access registry unreachable"),
        ("unknown", "ACC_001", "agent identity refused"),
    ],
)
async def test_a_json_rpc_refusal_carries_the_typed_payload_as_data(
    tmp_path, change, code, message
):
    registry = LostAtTheTool(change)
    if change == "deny":
        registry.allowed.discard("corp/search")
    elif change in ("reason", "hold"):
        registry.asking.add("corp/search")
        registry.outcomes["corp/search"] = AskOutcome(AskStatus.DENIED, "too risky")
        registry.hold_down = change == "hold"
    async with client_for(termination(tmp_path, registry, Server())) as client:
        response = await post(client, body=tool_call("search", 11))

    assert response.status_code == 200
    assert response.json() == {
        "jsonrpc": "2.0",
        "id": 11,
        "error": {"code": -32001, "message": f"{code}: {message}", "data": typed(code, message)},
    }
    assert CREDENTIAL not in response.text and TOKEN not in response.text


# --- CONNECT -------------------------------------------------------------------------

ALLOWED = "api.search.example.com:443"
IDENTITY = basic("researcher", CREDENTIAL)


async def raw(port: int, head: bytes) -> tuple[int, str]:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(head)
    writer.write_eof()
    answer = (await reader.read()).decode()
    writer.close()
    return int(answer.split(" ")[1]), answer


@pytest.mark.parametrize(
    ("change", "request_", "options", "expected"),
    [
        (None, b"CONNECT", {}, (400, "VAL_002", "malformed proxy request")),
        (
            None,
            b"CONNECT x:443 HTTP/1.1\r\nx: " + b"a" * MAX_HEADER_BYTES + b"\r\n\r\n",
            {},
            (431, "VAL_002", "request headers too large"),
        ),
        (None, (ALLOWED, IDENTITY, "GET"), {}, (405, "VAL_002", "only CONNECT is proxied")),
        (None, ("nohost", IDENTITY), {}, (400, "VAL_002", "invalid CONNECT authority")),
        (
            None,
            ("x.invalid:443", IDENTITY),
            {},
            (403, "ACC_001", "destination is a reserved name"),
        ),
        (None, (ALLOWED,), {}, (407, "ACC_001", "proxy identity required")),
        (None, (ALLOWED, "Bearer stolen"), {}, (407, "ACC_001", "proxy identity refused")),
        ("down", (ALLOWED, IDENTITY), {}, (503, "ACC_002", "access registry unreachable")),
        (
            None,
            ("evil.example.com:443", IDENTITY),
            {},
            (403, "ACC_001", "egress destination denied"),
        ),
        (
            None,
            (ALLOWED, IDENTITY),
            {"addresses": ["10.0.0.5"]},
            (403, "ACC_001", "destination resolves to a private address"),
        ),
        (
            "unresolved",
            (ALLOWED, IDENTITY),
            {},
            (502, "NET_001", "destination did not resolve"),
        ),
        ("closed", (ALLOWED, IDENTITY), {}, (502, "NET_001", "destination unreachable")),
    ],
)
async def test_connect_refusal_is_typed_without_the_header(change, request_, options, expected):
    async def broken(host, port):
        raise OSError("down")

    registry = Registry()
    registry.down = change == "down"
    proxy, _ = proxy_for(registry, 0, **options)
    if change == "unresolved":
        proxy.resolver = broken
    if change == "closed":
        proxy.opener = broken
    async with running(proxy) as port:
        if isinstance(request_, bytes):
            status, text = await raw(port, request_)
        else:
            status, text, _, writer = await connect(port, *request_)
            writer.close()

    head, body = text.split("\r\n\r\n", 1)
    assert_refused(status, body, expected)
    assert EGRESS_ERROR_CODE_HEADER not in head.lower()
