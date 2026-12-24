"""이그레스 프록시가 ``ask`` 판정 호출을 운영자 결정까지 붙잡는지 실 구성요소로 본다 (#1073).

대역은 원격 MCP 서버 (SDK ``MCPServer``) 와 CONNECT 목적지 (TCP 에코) 뿐이다. 나머지는 실물이다 —
control plane 앱 (실 ``AccessRegistry`` + ``SqliteAccessStore``, 운영자 · 강제 지점 라우트) 과
이그레스 프록시 (``settings`` → ``provider_app`` + ``ConnectProxy``, ``run`` 과 같은 조립) 를
loopback 의 uvicorn 으로 띄우고, 에이전트 쪽은 agentd 기동과 같은 ``build_mcp_client`` 가
프록시를 거쳐 부른다.
운영자 결정은 운영자 라우트 (``GET /v1/access/pending`` · ``POST …/decisions``) 로 낸다.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import socket
import subprocess
import textwrap
import time
import uuid
from collections.abc import AsyncIterator, Coroutine
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn
from mcp.server.mcpserver import MCPServer

from aaestro.access.baselines import EgressBaseline, McpToolBaseline
from aaestro.access.client import AccessClient
from aaestro.access.model import ACCESS_CREDENTIAL_ENV, ResourceKind
from aaestro.access.registry import AccessRegistry
from aaestro.access.store import SqliteAccessStore
from aaestro.agentd.mcp import build_mcp_client
from aaestro.catalog import Catalog
from aaestro.config import REPO_ROOT_ENV
from aaestro.core.errors import AaestroError
from aaestro.core.tools import MCP_TASK_HEADER, MCP_TASK_ID
from aaestro.egress.__main__ import (
    PLAINTEXT_UPSTREAM_ENV,
    PRIVATE_DESTINATIONS_ENV,
    provider_app,
    settings,
)
from aaestro.egress.connect import ConnectProxy
from aaestro.orchestrator.control import create_app
from aaestro.orchestrator.runstore import InMemoryRunStore
from aaestro.protocols.mcp import client as mcp_client
from aaestro.protocols.mcp.transport import ACCESS_ASK_TIMEOUT_ENV, MCP_PROXY_URL_ENV
from tests.fixtures.access import STEWARD, WORKER, access_workspace, agent, write
from tests.fixtures.waiting import until

pytestmark = pytest.mark.integration

CONTROL = "control-token"
ENFORCER = "enforcer-token"
AGENT = WORKER
SERVER_START_LIMIT_S = 10.0
HOLD_PROBE_S = 0.5
"""보류 중임을 보는 창 — 이 동안 대역 서버가 불리지 않고 CONNECT 응답 줄이 오지 않아야 한다."""
PROMPT_LIMIT_S = 2.0
"""보류되지 않는 호출의 상한 — 운영자 대기 없이 끝나야 한다."""


@asynccontextmanager
async def serve(app: Any, host: str = "127.0.0.1") -> AsyncIterator[tuple[int, uvicorn.Server]]:
    """앱을 uvicorn 으로 띄운다 — 바인딩한 소켓을 넘겨 포트 경합이 없다."""
    sock = socket.socket()
    sock.bind((host, 0))
    port = sock.getsockname()[1]
    # 긴 폴링 (보류 대기 25초) 이 남아 있어도 종료가 그것을 기다리지 않게
    server = uvicorn.Server(uvicorn.Config(app, log_level="warning", timeout_graceful_shutdown=1))
    task = asyncio.create_task(server.serve(sockets=[sock]))
    try:
        deadline = time.monotonic() + SERVER_START_LIMIT_S
        while not server.started:  # noqa: ASYNC110 - uvicorn 은 기동 이벤트를 주지 않는다
            if task.done() or time.monotonic() > deadline:
                raise RuntimeError("test server did not start")
            await asyncio.sleep(0.02)
        yield port, server
    finally:
        server.should_exit = True
        try:
            await asyncio.wait_for(task, timeout=10)
        finally:
            sock.close()


@dataclass
class Upstream:
    """원격 MCP 서버 대역 — 도구 실행과 받은 HTTP 요청을 센다."""

    runs: list[str] = field(default_factory=list)
    requests: int = 0
    task_headers: int = 0
    """태스크 id 헤더 (#1074) 를 실은 채 닿은 요청 수 — 프록시가 넘기지 않으므로 0 이어야 한다."""

    def app(self) -> Any:
        server = MCPServer("corp")

        @server.tool()
        async def search(q: str) -> str:
            self.runs.append(f"search:{q}")
            return f"found {q}"

        @server.tool()
        async def fetch(q: str) -> str:
            self.runs.append(f"fetch:{q}")
            return f"fetched {q}"

        inner = server.streamable_http_app(json_response=True)

        async def counted(scope: Any, receive: Any, send: Any) -> None:
            if scope["type"] == "http":
                self.requests += 1
                if any(name.decode().lower() == MCP_TASK_HEADER for name, _ in scope["headers"]):
                    self.task_headers += 1
            await inner(scope, receive, send)

        return counted


async def tcp_echo() -> tuple[asyncio.Server, int]:
    async def echo(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        with contextlib.suppress(ConnectionError, OSError):
            while data := await reader.read(1024):
                writer.write(data)
                await writer.drain()
        writer.close()

    server = await asyncio.start_server(echo, "127.0.0.1", 0)
    return server, server.sockets[0].getsockname()[1]


@dataclass
class Stack:
    registry: AccessRegistry
    operator: httpx.AsyncClient
    access: AccessClient
    upstream: Upstream
    identity: str
    workspace: Path
    proxy_port: int
    connect_port: int
    mcp_port: int
    echo_port: int
    control_server: uvicorn.Server
    tasks: list[asyncio.Task[Any]] = field(default_factory=list)

    def spawn(self, coro: Coroutine[Any, Any, Any]) -> asyncio.Task[Any]:
        """테스트가 띄운 태스크 — 단언이 실패해도 ``running`` 이 끝낼 때 취소하고 거둔다."""
        task = asyncio.create_task(coro)
        self.tasks.append(task)
        return task

    @property
    def proxy_url(self) -> str:
        return f"http://127.0.0.1:{self.proxy_port}/mcp"

    async def ask(self, kind: str, target: str) -> str:
        """운영자 ask 규칙을 만들고 프록시의 판정 캐시가 그것을 볼 때까지 기다린다."""
        created = await self.operator.post(
            "/v1/access/asks",
            json={"agent": AGENT, "kind": kind, "target": target, "reason": "review"},
        )
        assert created.status_code == 201, created.text
        await self.synced()
        return created.json()["rule_id"]

    async def lift(self, rule_id: str) -> None:
        lifted = await self.operator.delete(f"/v1/access/rules/{rule_id}")
        assert lifted.status_code == 200, lifted.text
        await self.synced()

    async def synced(self) -> None:
        await until(lambda: self.access._version == self.registry.version())  # noqa: SLF001

    async def pending(self) -> list[dict]:
        listed = await self.operator.get("/v1/access/pending")
        assert listed.status_code == 200, listed.text
        return listed.json()["pending"]

    async def held(self, count: int = 1) -> list[dict]:
        """보류 기록이 ``count`` 개 설 때까지 기다린다 (운영자 목록으로)."""
        found: list[dict] = []
        deadline = time.monotonic() + 5
        while len(found) < count:
            assert time.monotonic() < deadline, f"held calls never appeared: {found}"
            await asyncio.sleep(0.05)
            found = await self.pending()
        return found

    async def decide(
        self,
        pending_id: str,
        verdict: str,
        reason: str | None = None,
        remember: str | None = None,
    ) -> dict:
        body: dict[str, Any] = {"verdict": verdict}
        if reason is not None:
            body["reason"] = reason
        if remember is not None:
            body["remember"] = remember
        decided = await self.operator.post(f"/v1/access/pending/{pending_id}/decisions", json=body)
        assert decided.status_code == 200, decided.text
        return decided.json()

    def agent_env(self, ask_hold_s: float | None = None) -> dict[str, str]:
        env = {MCP_PROXY_URL_ENV: self.proxy_url, ACCESS_CREDENTIAL_ENV: self.identity}
        if ask_hold_s is not None:
            env[ACCESS_ASK_TIMEOUT_ENV] = str(ask_hold_s)
        return env

    @asynccontextmanager
    async def agent_client(self, ask_hold_s: float | None = None) -> AsyncIterator[Any]:
        """agentd 기동과 같은 조립 — 프록시를 거쳐 ``corp`` 세션을 연다."""
        manifest = self.registry.catalog.agent(AGENT)
        client = build_mcp_client(manifest, environ=self.agent_env(ask_hold_s))
        assert client is not None
        await client.start(manifest.spec.mcp.servers[0])
        try:
            yield client
        finally:
            await client.shutdown()


def write_agent(root: Path, mcp_port: int, echo_port: int) -> None:
    doc = agent(AGENT, "research")
    doc["spec"]["mcp"] = {
        "servers": [
            {
                "name": "corp",
                "transport": "streamable-http",
                "url": f"http://127.0.0.1:{mcp_port}/mcp",
                "allowed_tools": ["search", "fetch"],
            }
        ]
    }
    doc["spec"]["runtime"] = {"egress": [f"127.0.0.1:{echo_port}"]}
    write(root / "agents" / AGENT / "manifest.yaml", doc)


@asynccontextmanager
async def running(
    tmp_path: Path, *, ask_timeout_s: float = 30.0, proxy_host: str = "127.0.0.1"
) -> AsyncIterator[Stack]:
    """control plane · 이그레스 프록시 · 대역 둘을 띄운다. ``proxy_host`` 는 창구 바인드."""
    upstream = Upstream()
    echo, echo_port = await tcp_echo()
    try:
        async with serve(upstream.app()) as (mcp_port, _):
            root = access_workspace(tmp_path)
            write_agent(root, mcp_port, echo_port)
            catalog = Catalog.under(root)
            registry = AccessRegistry(
                store=SqliteAccessStore(tmp_path / "access.db"),
                catalog=catalog,
                stewards=frozenset({STEWARD}),
                baselines={
                    ResourceKind.EGRESS: EgressBaseline(catalog),
                    ResourceKind.MCP_TOOL: McpToolBaseline(catalog),
                },
                ask_timeout_s=ask_timeout_s,
            )
            identity = registry.issue_identity(AGENT, "dep-1")
            app = create_app(
                InMemoryRunStore(),
                catalog=catalog,
                token=CONTROL,
                access=registry,
                enforcer_token=ENFORCER,
            )
            async with serve(app) as (control_port, control_server):
                config = settings(
                    {
                        "AAESTRO_ACCESS_URL": f"http://127.0.0.1:{control_port}",
                        "AAESTRO_ACCESS_ENFORCER_TOKEN": ENFORCER,
                        PRIVATE_DESTINATIONS_ENV: f"127.0.0.1:{mcp_port},127.0.0.1:{echo_port}",
                        PLAINTEXT_UPSTREAM_ENV: "true",
                        REPO_ROOT_ENV: str(root),
                    }
                )
                access = AccessClient(
                    base_url=config["access_url"],
                    enforcer_token=ENFORCER,
                    component="egress",
                    feed_wait_s=0.2,
                )
                operator = httpx.AsyncClient(
                    base_url=f"http://127.0.0.1:{control_port}",
                    headers={"authorization": f"Bearer {CONTROL}"},
                )
                watching = asyncio.create_task(access.watch())
                listener: asyncio.Server | None = None
                stack: Stack | None = None
                try:
                    proxy = ConnectProxy(
                        access=access,
                        mode=config["mode"],
                        private_destinations=config["private_destinations"],
                    )
                    listener = await asyncio.start_server(proxy.handle, "127.0.0.1", 0)
                    async with serve(provider_app(config, access, metrics=None), proxy_host) as (
                        proxy_port,
                        _,
                    ):
                        stack = Stack(
                            registry=registry,
                            operator=operator,
                            access=access,
                            upstream=upstream,
                            identity=identity,
                            workspace=root,
                            proxy_port=proxy_port,
                            connect_port=listener.sockets[0].getsockname()[1],
                            mcp_port=mcp_port,
                            echo_port=echo_port,
                            control_server=control_server,
                        )
                        yield stack
                finally:
                    if stack is not None:
                        for task in stack.tasks:
                            task.cancel()
                        await asyncio.gather(*stack.tasks, return_exceptions=True)
                    if listener is not None:
                        listener.close()
                    watching.cancel()
                    try:
                        with contextlib.suppress(asyncio.CancelledError):
                            await watching
                        await access.aclose()
                    finally:
                        await operator.aclose()
    finally:
        # wait_closed 는 쓰지 않는다 — 3.12 는 남은 연결이 끝날 때까지 기다린다
        echo.close()


def failure_text(err: BaseException) -> str:
    """tool 실패의 원인 사슬 전체 — 프록시의 거절 문구는 원인 쪽에 실린다."""
    parts: list[str] = []
    current: BaseException | None = err
    while current is not None:
        parts.append(str(current))
        current = current.__cause__ or current.__context__
    return " | ".join(parts)


async def call_search(
    client: Any, q: str = "x", *, task: tuple[str | None, str] | None = None
) -> Any:
    # executor 가 도구 호출 동안 하는 일과 같다 — 원격 MCP 요청이 (호출자, 태스크 id) 헤더를 싣는다
    scope = MCP_TASK_ID.set(task)
    try:
        return await client.call_tool("mcp__corp__search", {"q": q})
    finally:
        MCP_TASK_ID.reset(scope)


# --- 1 · 2 · 3 · 4 — 보류와 그 결말 ------------------------------------------------


async def test_asked_tool_is_held_until_approval_then_reaches_the_server(tmp_path):
    async with running(tmp_path) as stack, stack.agent_client() as client:
        await stack.ask("mcp_tool", "corp/search")
        started = time.monotonic()
        call = stack.spawn(call_search(client, "held"))
        [pending] = await stack.held()
        await asyncio.sleep(HOLD_PROBE_S)
        runs_while_held = list(stack.upstream.runs)
        assert not call.done(), "보류 중인데 호출이 끝났다"

        await stack.decide(pending["pending_id"], "approve")
        result = await asyncio.wait_for(call, timeout=10)

    assert runs_while_held == [], "승인 전에 대역 서버가 불렸다"
    assert (pending["agent"], pending["kind"], pending["target"]) == (
        AGENT,
        "mcp_tool",
        "corp/search",
    )
    assert json.loads(pending["summary"]) == {"q": "held"}
    assert not result.is_error and "found held" in str(result.content)
    assert stack.upstream.runs == ["search:held"]
    assert time.monotonic() - started >= HOLD_PROBE_S


async def test_an_approval_remembered_for_a_task_lets_that_task_through_but_not_another(tmp_path):
    """#1074 — agentd 의 SDK 세션 · 프록시 · 레지스트리 (sqlite) · 운영자 라우트를 잇는다.

    태스크는 (호출자, 태스크 id) 다 — 비-ASCII id 도 헤더를 지나고, 같은 id 의 다른 호출자
    (A2A 로 받은 peer 태스크) 는 다른 태스크라 다시 붙잡힌다."""
    control = (None, "작업 1")
    peer = ("planner", "작업 1")
    async with running(tmp_path) as stack, stack.agent_client() as client:
        await stack.ask("mcp_tool", "corp/search")
        first = stack.spawn(call_search(client, "one", task=control))
        [pending] = await stack.held()
        decided = await stack.decide(pending["pending_id"], "approve", remember="task")
        await asyncio.wait_for(first, timeout=10)

        again = await asyncio.wait_for(
            call_search(client, "two", task=control), timeout=PROMPT_LIMIT_S
        )
        other = stack.spawn(call_search(client, "three", task=peer))
        [held_other] = await stack.held()
        await asyncio.sleep(HOLD_PROBE_S)
        other_waited = not other.done()
        await stack.decide(held_other["pending_id"], "approve")
        await asyncio.wait_for(other, timeout=10)

    assert (pending["claimed_caller"], pending["claimed_task_id"]) == control
    assert decided["remember"] == "task"
    assert not again.is_error, "기억된 승인에도 다시 붙잡혔다"
    assert (held_other["claimed_caller"], held_other["claimed_task_id"]) == peer
    assert other_waited, "같은 id 의 다른 호출자 태스크가 기억된 승인으로 통과했다"
    assert stack.upstream.runs == ["search:one", "search:two", "search:three"]
    assert stack.upstream.task_headers == 0, "태스크 id 헤더가 upstream MCP 서버에 닿았다"


async def test_an_always_approval_stops_asking_until_the_operator_asks_again(tmp_path):
    """#1075 — 영구 승인은 ask 규칙을 해제하고, 다시 ask 를 지정하면 다시 붙잡힌다."""
    async with running(tmp_path) as stack, stack.agent_client() as client:
        await stack.ask("mcp_tool", "corp/search")
        first = stack.spawn(call_search(client, "one", task=(None, "t1")))
        [pending] = await stack.held()
        await stack.decide(pending["pending_id"], "approve", remember="always")
        await asyncio.wait_for(first, timeout=10)
        await stack.synced()

        later = await asyncio.wait_for(
            call_search(client, "two", task=(None, "t2")), timeout=PROMPT_LIMIT_S
        )
        await stack.ask("mcp_tool", "corp/search")
        third = stack.spawn(call_search(client, "three", task=(None, "t3")))
        [held_again] = await stack.held()
        await stack.decide(held_again["pending_id"], "deny")
        await asyncio.gather(third, return_exceptions=True)

    assert not later.is_error, "영구 승인 뒤에도 다른 태스크가 붙잡혔다"
    assert stack.upstream.runs == ["search:one", "search:two"]


async def test_denied_held_tool_never_reaches_the_server_and_carries_the_reason(tmp_path):
    async with running(tmp_path) as stack, stack.agent_client() as client:
        await stack.ask("mcp_tool", "corp/search")
        call = stack.spawn(call_search(client))
        [pending] = await stack.held()
        await stack.decide(pending["pending_id"], "deny", reason="too risky today")
        outcome = await asyncio.wait_for(asyncio.gather(call, return_exceptions=True), 10)

    [result] = outcome
    text = failure_text(result) if isinstance(result, BaseException) else str(result.content)
    assert isinstance(result, AaestroError) or result.is_error, result
    assert "ACC_001" in text and "denied by an operator" in text, text
    assert "too risky today" in text, "운영자 사유가 에이전트에 닿지 않았다"
    assert stack.upstream.runs == []


async def test_held_tool_without_a_decision_expires_and_is_refused(tmp_path):
    """레지스트리 ``ask_timeout_s`` 를 2초로 줄였다."""
    async with running(tmp_path, ask_timeout_s=2.0) as stack, stack.agent_client() as client:
        await stack.ask("mcp_tool", "corp/search")
        call = stack.spawn(call_search(client))
        [pending] = await stack.held()
        outcome = await asyncio.wait_for(asyncio.gather(call, return_exceptions=True), 15)
        record = stack.registry.pending(pending["pending_id"])

    [result] = outcome
    text = failure_text(result) if isinstance(result, BaseException) else str(result.content)
    assert "ACC_001" in text and "expired" in text, text
    assert record.status.value == "expired"
    assert stack.upstream.runs == []


async def test_registry_stopping_while_held_refuses_the_call(tmp_path):
    async with running(tmp_path) as stack, stack.agent_client() as client:
        await stack.ask("mcp_tool", "corp/search")
        call = stack.spawn(call_search(client))
        await stack.held()
        stack.control_server.should_exit = True  # 레지스트리 (control plane) 를 멈춘다
        outcome = await asyncio.wait_for(asyncio.gather(call, return_exceptions=True), 15)

    [result] = outcome
    text = failure_text(result) if isinstance(result, BaseException) else str(result.content)
    assert "ACC_001" in text and "no decision could be obtained" in text, text
    assert stack.upstream.runs == []


# --- 5 · 6 — 보류하지 않는 것 ---------------------------------------------------------


async def test_allowed_tool_of_the_same_server_passes_without_a_hold(tmp_path):
    async with running(tmp_path) as stack, stack.agent_client() as client:
        await stack.ask("mcp_tool", "corp/search")
        started = time.monotonic()
        result = await client.call_tool("mcp__corp__fetch", {"q": "now"})
        elapsed = time.monotonic() - started
        pending = await stack.pending()

    assert not result.is_error and stack.upstream.runs == ["fetch:now"]
    assert pending == [], "허용된 도구가 보류됐다"
    assert elapsed < PROMPT_LIMIT_S
    assert stack.registry.pendings() == []


async def test_batch_with_a_denied_tool_reaches_nothing_and_holds_nothing(tmp_path):
    """SDK 는 batch 를 보내지 않는다 — 에이전트 신원으로 프록시에 직접 batch 를 POST 한다."""
    async with running(tmp_path) as stack:
        await stack.ask("mcp_tool", "corp/search")
        before = stack.upstream.requests
        batch = [
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
             "params": {"name": "search", "arguments": {"q": "a"}}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
             "params": {"name": "delete_all", "arguments": {}}},
        ]  # fmt: skip
        async with httpx.AsyncClient() as http:
            response = await http.post(
                f"{stack.proxy_url}/corp",
                json=batch,
                headers={
                    "authorization": f"Bearer {stack.identity}",
                    "accept": "application/json, text/event-stream",
                },
                timeout=PROMPT_LIMIT_S,
            )
        pending = await stack.pending()

    assert response.status_code == 403, response.text
    assert response.json()["error"]["code"] == "ACC_001"
    assert stack.upstream.requests == before, "거부가 든 묶음이 대역 서버에 닿았다"
    assert stack.upstream.runs == []
    assert pending == [], "보내지 않을 묶음을 운영자에게 물었다"


# --- 7 — CONNECT ---------------------------------------------------------------------


def basic(user: str, password: str) -> str:
    return "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()


async def test_asked_connect_destination_answers_nothing_until_approved(tmp_path):
    async with running(tmp_path) as stack:
        target = f"127.0.0.1:{stack.echo_port}"
        await stack.ask("egress", target)
        reader, writer = await asyncio.open_connection("127.0.0.1", stack.connect_port)
        try:
            lines = [f"CONNECT {target} HTTP/1.1", f"Host: {target}",
                     f"Proxy-Authorization: {basic(AGENT, stack.identity)}"]  # fmt: skip
            writer.write(("\r\n".join(lines) + "\r\n\r\n").encode())
            await writer.drain()
            [pending] = await stack.held()
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(reader.read(1), HOLD_PROBE_S)

            await stack.decide(pending["pending_id"], "approve")
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 10)
            writer.write(b"ping")
            await writer.drain()
            echoed = await asyncio.wait_for(reader.readexactly(4), 5)
        finally:
            writer.close()

    assert (pending["kind"], pending["target"]) == ("egress", target)
    assert head.startswith(b"HTTP/1.1 200"), head
    assert echoed == b"ping"


# --- 8 — 도구 상한이 보류를 견딘다 --------------------------------------------------------

SHORT_TOOL_TIMEOUT_S = 1.0
SHORT_ASK_HOLD_S = 2.0
SHORT_MARGIN_S = 1.0
LONG_HOLD_S = 1.5
"""도구 상한 (1초) 보다 길고 실효 상한 (2 + 1 = 3초) 보다 짧은 보류."""


@pytest.fixture
def short_tool_limits(monkeypatch):
    """도구 상한 60초 → 1초, 보류 여유 30초 → 1초 (``McpClient.tool_timeout_for`` 가 읽는 값)."""
    monkeypatch.setattr(mcp_client, "DEFAULT_TOOL_TIMEOUT_S", SHORT_TOOL_TIMEOUT_S)
    monkeypatch.setattr(mcp_client, "ASK_HOLD_MARGIN_S", SHORT_MARGIN_S)


async def test_hold_longer_than_the_tool_timeout_is_not_cut_with_to_002(
    tmp_path, short_tool_limits
):
    async with (
        running(tmp_path, ask_timeout_s=SHORT_ASK_HOLD_S) as stack,
        stack.agent_client(ask_hold_s=SHORT_ASK_HOLD_S) as client,
    ):
        assert client.held_timeout_for("mcp__corp__search") == SHORT_ASK_HOLD_S + SHORT_MARGIN_S
        await stack.ask("mcp_tool", "corp/search")
        call = stack.spawn(call_search(client, "late"))
        [pending] = await stack.held()
        await asyncio.sleep(LONG_HOLD_S)
        await stack.decide(pending["pending_id"], "approve")
        result = await asyncio.wait_for(call, timeout=10)

    assert not result.is_error and stack.upstream.runs == ["search:late"]


async def test_without_the_hold_limit_the_same_hold_is_cut_with_to_002(tmp_path, short_tool_limits):
    """대조 — 런타임이 보류 상한을 넣지 않으면 같은 보류가 도구 상한 (1초) 에서 끊긴다."""
    async with (
        running(tmp_path, ask_timeout_s=SHORT_ASK_HOLD_S) as stack,
        stack.agent_client() as client,
    ):
        await stack.ask("mcp_tool", "corp/search")
        with pytest.raises(AaestroError) as caught:
            await call_search(client)

    assert caught.value.code == "TO_002"
    assert stack.upstream.runs == []


# --- 9 — 권한 변경이 컨테이너를 다시 띄우지 않는다 (06 Testing Access Control 1) --------------

AGENT_IMAGE = "aaestro/agent-base:0.1.0"
REPO_SRC = Path(__file__).resolve().parents[3] / "src"
IN_CONTAINER_CALL = textwrap.dedent(
    """
    import asyncio, os, sys
    from pathlib import Path
    from aaestro.agentd.__main__ import load_manifest
    from aaestro.agentd.mcp import build_mcp_client

    async def main():
        manifest = load_manifest(Path("/w/manifest/manifest.yaml"))
        client = build_mcp_client(manifest, environ=dict(os.environ))
        await client.start(manifest.spec.mcp.servers[0])
        try:
            result = await client.call_tool("mcp__corp__search", {"q": sys.argv[1]})
            print("RESULT", result.is_error, result.content)
        finally:
            await client.shutdown()

    asyncio.run(main())
    """
)


def docker(*args: str) -> str:
    command = ["docker", *args]  # noqa: S607 - PATH 의 docker CLI 를 쓴다
    done = subprocess.run(command, capture_output=True, text=True, timeout=60, check=False)  # noqa: S603
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


@pytest.fixture
def agent_image(request) -> str:
    """이미 있는 base 를 쓴다 — 없을 때만 공용 fixture 로 굽는다 (pull 하지 않는다)."""
    command = ["docker", "image", "inspect", AGENT_IMAGE]  # noqa: S607
    present = subprocess.run(command, capture_output=True, check=False)  # noqa: S603
    return AGENT_IMAGE if present.returncode == 0 else request.getfixturevalue("base_image")


@pytest.fixture
def agent_container(agent_image, tmp_path):
    """에이전트 컨테이너 — 지금 소스를 ro 로 얹어 ``build_mcp_client`` 를 부른다."""
    name = f"aaestro-test-ask-hold-{uuid.uuid4().hex[:12]}"
    manifest_dir = tmp_path / "agents" / AGENT
    manifest_dir.mkdir(parents=True, exist_ok=True)
    docker("run", "-d", "--name", name, "--entrypoint", "sleep",
           "-v", f"{REPO_SRC}:/w/src:ro", "-v", f"{manifest_dir}:/w/manifest:ro",
           "-e", "PYTHONPATH=/w/src", agent_image, "infinity")  # fmt: skip
    try:
        yield name
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True, check=False)  # noqa: S603, S607


def bridge_gateway() -> str:
    return docker("network", "inspect", "bridge", "-f", "{{range .IPAM.Config}}{{.Gateway}}{{end}}")


async def call_from(container: str, stack: Stack, host: str, q: str) -> asyncio.subprocess.Process:
    """컨테이너 안에서 프록시를 거쳐 부른다 — 루프가 프록시를 계속 서빙하게 비동기로 띄운다."""
    env = stack.agent_env()
    env[MCP_PROXY_URL_ENV] = f"http://{host}:{stack.proxy_port}/mcp"
    flags = [part for key, value in env.items() for part in ("-e", f"{key}={value}")]
    return await asyncio.create_subprocess_exec(
        "docker", "exec", *flags, container, "python", "-c", IN_CONTAINER_CALL, q,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )  # fmt: skip


async def finished(process: asyncio.subprocess.Process) -> str:
    out, err = await asyncio.wait_for(process.communicate(), timeout=60)
    assert process.returncode == 0, err.decode()
    return out.decode()


def started_at(container: str) -> str:
    return docker("inspect", "-f", "{{.State.StartedAt}}", container)


async def test_container_start_time_is_unchanged_across_ask_approve_and_lift(
    tmp_path, agent_container
):
    gateway = bridge_gateway()
    async with running(tmp_path, proxy_host=gateway) as stack:
        before = started_at(agent_container)
        first = await finished(await call_from(agent_container, stack, gateway, "before"))

        rule_id = await stack.ask("mcp_tool", "corp/search")
        held_call = await call_from(agent_container, stack, gateway, "held")
        [pending] = await stack.held()
        await asyncio.sleep(HOLD_PROBE_S)
        runs_while_held = list(stack.upstream.runs)
        await stack.decide(pending["pending_id"], "approve")
        second = await finished(held_call)
        during = started_at(agent_container)

        await stack.lift(rule_id)
        third = await finished(await call_from(agent_container, stack, gateway, "after"))
        after = started_at(agent_container)
        pending_after = await stack.pending()

    assert "RESULT False" in first and "found before" in first
    assert runs_while_held == ["search:before"], "승인 전에 대역 서버가 불렸다"
    assert "RESULT False" in second and "found held" in second
    assert "RESULT False" in third and "found after" in third
    assert stack.upstream.runs == ["search:before", "search:held", "search:after"]
    assert pending_after == []
    assert before == during == after, "권한 변경이 컨테이너를 다시 띄웠다"
