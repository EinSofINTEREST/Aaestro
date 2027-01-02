"""Remote MCP termination — per-tool decisions, proxy-held credentials (#282), sidecars (#304)."""

from __future__ import annotations

import asyncio
import json
import ssl
from pathlib import Path
from typing import Annotated

import httpx
import httpx2
import pytest
import structlog.testing
import yaml
from fastapi import FastAPI
from mcp.client.client import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.server import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from mcp_types import CLIENT_CAPABILITIES_META_KEY, PROTOCOL_VERSION_META_KEY
from mcp_types.jsonrpc import HEADER_MISMATCH
from mcp_types.version import LATEST_MODERN_VERSION
from pydantic import Field

from aaestro.access.client import DEPLOYMENT_UNREPORTED, AskOutcome, DecisionSource
from aaestro.access.model import MAX_CREDENTIAL_CHARS, MAX_TARGET_CHARS, AskStatus
from aaestro.catalog import Catalog
from aaestro.egress.connect import EgressMode
from aaestro.egress.mcp import McpTermination, McpUpstreams, failure_fields
from aaestro.egress.providers import create_provider_app
from aaestro.egress.redact import REDACTED
from tests.fixtures.keys import RESEARCHER, WRITER
from tests.unit.egress.test_connect import Registry
from tests.unit.egress.test_providers import BREAKS, TrackedStream, call_through_break
from tests.unit.egress.test_upstream_echo import ECHOED_BYTES, NON_ASCII_KEY

TOKEN = "corp-mcp-token"  # noqa: S105 — 테스트 값
PUBLIC = "93.184.216.34"
SIDECAR_HOST = f"aaestro-dep-1-{RESEARCHER}--mcp-browser"


class Identities(Registry):
    """신원 조회까지 하는 판정 대역."""

    def __init__(self) -> None:
        super().__init__()
        self.identified: list[str] = []
        self.deployments: dict[str, str | None] = {}  # 신원 → 배포 id, 없으면 dep-1
        # 신원 → 사이드카 호스트 (#889). 없으면 답에 키가 없다 (옛 레지스트리)
        self.sidecars: dict[str, dict[str, str]] = {}
        self.allowed = {
            "mcp.corp.example",
            "mcp.corp.example:80",
            "corp/search",
            "corp/fetch",
            "lab.internal:9000",
        }

    async def identify_placement(self, credential):
        self.identified.append(credential)
        if self.down:
            return None, None, None, DecisionSource.UNREACHABLE
        agent = self.identities.get(credential)
        deployment = self.deployments.get(credential, "dep-1")
        return agent, deployment, self.sidecars.get(credential), DecisionSource.FRESH


class Server:
    """원격 MCP 서버 대역 — 받은 요청을 남기고 JSON 으로 답한다."""

    def __init__(self) -> None:
        self.seen: list[httpx.Request] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request)
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"content": []}}).encode()
        return httpx.Response(
            200,
            headers={"content-type": "application/json", "mcp-session-id": "s-1"},
            stream=httpx.ByteStream(body),
        )


def workspace(tmp_path: Path, extra_agents: tuple[str, ...] = (), **corp) -> Catalog:
    servers = [
        {
            "name": "corp",
            "transport": "streamable-http",
            "url": "https://mcp.corp.example/mcp",
            "auth": {"type": "bearer", "token_env": "CORP_TOKEN"},
            **corp,
        },
        {"name": "lab", "transport": "streamable-http", "url": "http://lab.internal:9000/mcp"},
        {
            "name": "browser",
            "transport": "streamable-http",
            "sidecar": {"image": "mcp/playwright:1.2.0", "port": 3000},
        },
        {"name": "fs", "transport": "stdio", "command": ["mcp-server-fs"]},
    ]
    doc = {
        "apiVersion": "aaestro/v1",
        "kind": "Agent",
        "metadata": {"name": RESEARCHER, "version": "0.1.0"},
        "spec": {
            "model": {"provider": "anthropic", "name": "claude-sonnet-5"},
            "promptset": {"ref": "promptsets/researcher@0.1.0"},
            "mcp": {"servers": servers},
            "runtime": {"env_allowlist": ["CORP_TOKEN"]},
        },
    }
    for name in (RESEARCHER, *extra_agents):
        doc["metadata"]["name"] = name
        path = tmp_path / "agents" / name / "manifest.yaml"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(yaml.safe_dump(doc), encoding="utf-8")
    return Catalog.under(tmp_path)


def termination(tmp_path, registry, server, **options) -> McpTermination:
    corp = options.pop("corp", {})
    extra_agents = options.pop("extra_agents", ())
    tokens = options.pop("tokens", frozenset({"CORP_TOKEN"}))
    addresses = options.pop(
        "addresses",
        {
            "mcp.corp.example": PUBLIC,
            "lab.internal": "10.0.0.9",
            SIDECAR_HOST: "172.30.5.2",
        },
    )

    async def resolver(host, port):
        return [addresses[host]]

    return McpTermination(
        access=registry,
        upstreams=McpUpstreams(
            catalog=workspace(tmp_path, extra_agents, **corp),
            environ={
                "CORP_TOKEN": options.pop("token", TOKEN),
                "ANTHROPIC_API_KEY": "sk-model-key",
            },
            tokens=tokens,
        ),
        http=options.pop("http", None)
        or httpx.AsyncClient(transport=httpx.MockTransport(server.handle)),
        resolver=resolver,
        **options,
    )


def client_for(target: McpTermination) -> httpx.AsyncClient:
    app = create_provider_app(target.access, {}, routers=[target.router()])
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://egress")


def tool_call(name: str, request_id: int = 7) -> dict:
    return {"jsonrpc": "2.0", "id": request_id, "method": "tools/call", "params": {"name": name}}


async def post(client, server="corp", body=None, credential="cred-researcher", **headers):
    if credential is not None:
        headers["authorization"] = f"Bearer {credential}"
    content = body if isinstance(body, bytes) else json.dumps(body or tool_call("search")).encode()
    return await client.post(
        f"/mcp/{server}",
        content=content,
        headers={"content-type": "application/json", **headers},
    )


async def test_an_allowed_tool_call_goes_to_the_declared_server_with_the_proxy_credential(
    tmp_path,
):
    server = Server()
    async with client_for(termination(tmp_path, Identities(), server)) as client:
        response = await post(client)

    assert response.status_code == 200
    [sent] = server.seen
    assert sent.headers["authorization"] == f"Bearer {TOKEN}", "프록시 자격이 붙지 않았다"
    assert "cred-researcher" not in str(sent.headers), "에이전트 신원이 서버로 새어 나갔다"
    assert (sent.url.host, sent.url.path) == (PUBLIC, "/mcp"), "확인한 주소로 붙지 않았다"
    assert sent.headers["host"] == "mcp.corp.example"
    assert sent.extensions["sni_hostname"] == "mcp.corp.example"


async def test_a_revoked_tool_is_refused_while_other_tools_of_the_server_still_work(tmp_path):
    registry, server = Identities(), Server()
    registry.allowed.discard("corp/search")
    async with client_for(termination(tmp_path, registry, server)) as client:
        denied = await post(client, body=tool_call("search", 11))
        allowed = await post(client, body=tool_call("fetch", 12))

    assert denied.status_code == 200
    assert denied.json()["id"] == 11 and denied.json()["error"]["message"].startswith("ACC_001")
    assert allowed.status_code == 200
    [sent] = server.seen
    assert json.loads(sent.content)["params"]["name"] == "fetch", "거부된 호출이 서버로 갔다"


async def test_record_mode_forwards_a_denied_tool(tmp_path):
    registry, server = Identities(), Server()
    registry.allowed.discard("corp/search")
    target = termination(tmp_path, registry, server, mode=EgressMode.RECORD)
    async with client_for(target) as client:
        response = await post(client)

    assert response.status_code == 200 and len(server.seen) == 1


async def test_record_mode_forwards_an_asked_tool_and_logs_ask(tmp_path):
    """기록 모드는 거부도 전달한다 — ask 도 거부와 같이 기록만 한다 (#1071)."""
    registry, server = Identities(), Server()
    registry.asking.add("corp/search")
    target = termination(tmp_path, registry, server, mode=EgressMode.RECORD)
    async with client_for(target) as client:
        with structlog.testing.capture_logs() as logs:
            response = await post(client, body=tool_call("search", 11))

    assert response.status_code == 200 and len(server.seen) == 1
    [recorded] = [entry for entry in logs if entry["event"] == "mcp call denied but recorded only"]
    assert recorded["decision"] == "ask"


async def test_other_messages_pass_after_the_server_host_is_decided(tmp_path):
    registry, server = Identities(), Server()
    async with client_for(termination(tmp_path, registry, server)) as client:
        listed = await post(client, body={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        stream = await client.get("/mcp/corp", headers={"authorization": "Bearer cred-researcher"})

    assert listed.status_code == 200 and stream.status_code == 200
    assert [target for _, target in registry.asked] == ["mcp.corp.example", "mcp.corp.example"]


@pytest.mark.parametrize(
    ("change", "status", "why"),
    [
        (lambda r: r.allowed.discard("mcp.corp.example"), 403, "서버 호스트 이그레스 회수"),
        (lambda r: r.identities.clear(), 401, "모르는 신원"),
        (lambda r: setattr(r, "down", True), 503, "레지스트리 도달 불가"),
    ],
)
async def test_the_server_is_not_reached_without_a_decision(tmp_path, change, status, why):
    registry, server = Identities(), Server()
    change(registry)
    async with client_for(termination(tmp_path, registry, server)) as client:
        response = await post(client)

    assert response.status_code == status, why
    assert server.seen == [], why


@pytest.mark.parametrize(
    ("kwargs", "server_name", "body", "status", "why"),
    [
        ({}, "ghost", None, 404, "선언하지 않은 서버 — 주소를 요청이 고르지 못한다"),
        ({}, "corp", b"not json", 400, "JSON 이 아닌 요청"),
        ({}, "corp", {"jsonrpc": "2.0", "id": 1, "method": "tools/call"}, 400, "이름 없는 호출"),
        ({"tokens": frozenset()}, "corp", None, 502, "운영자가 허용하지 않은 자격 이름"),
        (
            {"corp": {"auth": {"type": "bearer", "token_env": "ANTHROPIC_API_KEY"}}},
            "corp",
            None,
            502,
            "선언이 모델 키를 자격으로 끌어내려 해도 보내지 않는다",
        ),
        ({"corp": {"url": "http://mcp.corp.example/mcp"}}, "corp", None, 502, "평문으로 자격을"),
        ({}, "lab", {"jsonrpc": "2.0", "id": 1, "method": "ping"}, 502, "자격 없는 평문 서버도"),
        (
            {"allow_plaintext": True},
            "lab",
            {"jsonrpc": "2.0", "id": 1, "method": "ping"},
            502,
            "스위치만 켜고 사설로 명시하지 않은 평문 서버",
        ),
        (
            {"addresses": {"mcp.corp.example": "10.0.0.5", "lab.internal": "10.0.0.9"}},
            "corp",
            None,
            403,
            "사설 주소로 풀리는 서버",
        ),
    ],
)
async def test_unsafe_or_unknown_requests_do_not_reach_any_server(
    tmp_path, kwargs, server_name, body, status, why
):
    registry, server = Identities(), Server()
    async with client_for(termination(tmp_path, registry, server, **kwargs)) as client:
        response = await post(client, server=server_name, body=body)

    assert response.status_code == status, why
    assert server.seen == [], why


async def test_plaintext_reaches_only_a_listed_private_server(tmp_path):
    """스위치를 켜도 공인 호스트로는 평문이 나가지 않는다 — 사설로 명시한 서버만 (#302)."""
    server = Server()
    target = termination(
        tmp_path,
        Identities(),
        server,
        corp={"url": "http://mcp.corp.example/mcp"},
        private_destinations=("lab.internal:9000",),
        allow_plaintext=True,
    )
    async with client_for(target) as client:
        corp = await post(client)
        lab = await post(client, server="lab", body={"jsonrpc": "2.0", "id": 1, "method": "ping"})

    assert (corp.status_code, lab.status_code) == (502, 200)
    assert [str(r.url) for r in server.seen] == ["http://10.0.0.9:9000/mcp"]
    assert "authorization" not in server.seen[0].headers, "자격 없는 서버에 자격을 붙였다"


async def test_a_batch_with_a_denied_tool_is_refused_whole(tmp_path):
    registry, server = Identities(), Server()
    registry.allowed.discard("corp/search")
    async with client_for(termination(tmp_path, registry, server)) as client:
        response = await post(client, body=[tool_call("fetch", 1), tool_call("search", 2)])

    assert response.status_code == 403 and server.seen == []


@pytest.mark.parametrize(
    "tool",
    [
        "x" * MAX_TARGET_CHARS,
        "has space",
        "new\nline",
        "a\x7fb",
        "a\x85b",
        "a\u202eb",
        "a\u2066b",
        "a\ue000b",
        "a\u0378b",
    ],
)
async def test_a_malformed_tool_target_is_refused_without_asking_the_registry(tmp_path, tool):
    """호출자가 고른 도구 이름이 레지스트리 400 을 만들지 못한다 — 400 VAL_002 (#790)."""
    registry, server = Identities(), Server()
    async with client_for(termination(tmp_path, registry, server)) as client:
        response = await post(client, body=tool_call(tool))

    assert response.status_code == 400 and response.json()["error"]["code"] == "VAL_002"
    assert "mcp_tool" not in registry.kinds and server.seen == []


async def test_a_batch_with_one_malformed_tool_asks_the_registry_nothing(tmp_path):
    registry, server = Identities(), Server()
    async with client_for(termination(tmp_path, registry, server)) as client:
        response = await post(client, body=[tool_call("search", 1), tool_call("has space", 2)])

    assert response.status_code == 400 and registry.asked == [] and server.seen == []


async def test_without_an_identity_nothing_is_asked(tmp_path):
    registry, server = Identities(), Server()
    async with client_for(termination(tmp_path, registry, server)) as client:
        response = await post(client, credential=None)

    assert response.status_code == 401 and registry.asked == [] and server.seen == []


async def test_an_overlong_credential_is_refused_without_asking_the_registry(tmp_path):
    """레지스트리가 400 으로 거절할 길이는 묻지 않는다 — 상한 그대로는 묻는다 (#775)."""
    registry, server = Identities(), Server()
    async with client_for(termination(tmp_path, registry, server)) as client:
        at_limit = "x" * MAX_CREDENTIAL_CHARS
        response = await post(client, credential=at_limit)
        assert response.status_code == 401 and registry.identified == [at_limit]

        registry.identified.clear()
        response = await post(client, credential="x" * (MAX_CREDENTIAL_CHARS + 1))

    assert response.status_code == 401
    assert registry.identified == [] and registry.asked == [] and server.seen == []


async def test_the_router_alone_refuses_an_overlong_credential_without_asking(tmp_path):
    """미들웨어 없이 라우터만 붙여도 `_bearer` 가 같은 기준으로 거른다 — 다층 방어 (#775)."""
    registry, server = Identities(), Server()
    app = FastAPI()
    app.include_router(termination(tmp_path, registry, server).router())
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://egress") as client:
        at_limit = "x" * MAX_CREDENTIAL_CHARS
        response = await post(client, credential=at_limit)
        assert response.status_code == 401 and registry.identified == [at_limit]

        registry.identified.clear()
        response = await post(client, credential="x" * (MAX_CREDENTIAL_CHARS + 1))

    assert response.status_code == 401 and response.json()["error"]["message"] == (
        "agent identity required"
    )
    assert registry.identified == [] and server.seen == []


async def test_a_session_is_usable_only_by_the_agent_it_was_issued_to(tmp_path):
    """upstream 은 모두에게서 같은 자격을 받는다 — 세션 id 는 발급받은 (에이전트, 서버) 만 쓴다."""
    registry, server = Identities(), Server()
    target = termination(
        tmp_path,
        registry,
        server,
        allow_plaintext=True,
        private_destinations=("lab.internal:9000",),
    )
    async with client_for(target) as client:
        opened = await post(client, body={"jsonrpc": "2.0", "id": 1, "method": "initialize"})
        sealed = opened.headers["mcp-session-id"]
        assert sealed != "s-1" and sealed.startswith("s-1."), "upstream 세션 id 를 그대로 돌려줬다"

        again = await post(client, **{"mcp-session-id": sealed})
        forged = await post(client, **{"mcp-session-id": "s-1"})
        tampered = await post(client, **{"mcp-session-id": "s-2." + sealed.split(".", 1)[1]})
        other_server = await post(
            client, server="lab", body={"jsonrpc": "2.0", "id": 1, "method": "ping"},
            **{"mcp-session-id": sealed},
        )  # fmt: skip

    assert again.status_code == 200
    assert server.seen[1].headers["mcp-session-id"] == "s-1", "서명을 벗기지 않고 보냈다"
    assert (forged.status_code, tampered.status_code, other_server.status_code) == (404, 404, 404)
    assert len(server.seen) == 2


async def test_a_non_ascii_session_id_is_refused_like_an_unknown_one(tmp_path):
    """ASGI 는 헤더를 latin-1 로 푼다 — 비 ASCII 서명도 틀린 서명과 같은 거절이어야 한다 (#1273)."""
    registry, server = Identities(), Server()
    async with client_for(termination(tmp_path, registry, server)) as client:
        unknown = await post(client, **{"mcp-session-id": "s-1.forged"})
        non_ascii = await post(client, **{"mcp-session-id": b"s-1.\xff"})

    assert (non_ascii.status_code, non_ascii.content) == (404, unknown.content)
    assert server.seen == []


def test_a_seal_binds_agent_and_server():
    from aaestro.egress.mcp import SessionSeal

    seal = SessionSeal(key=b"k" * 32)
    sealed = seal.seal(RESEARCHER, "corp", "abc")

    assert seal.open(RESEARCHER, "corp", sealed) == "abc"
    assert seal.open(WRITER, "corp", sealed) is None
    assert seal.open(RESEARCHER, "lab", sealed) is None
    assert SessionSeal(key=b"x" * 32).open(RESEARCHER, "corp", sealed) is None
    assert seal.open(RESEARCHER, "corp", "abc") is None


def test_a_seal_binds_the_deployment():
    from aaestro.egress.mcp import SessionSeal

    seal = SessionSeal(key=b"k" * 32)
    sealed = seal.seal(RESEARCHER, "browser", "abc", "dep-1")

    assert seal.open(RESEARCHER, "browser", sealed, "dep-1") == "abc"
    assert seal.open(RESEARCHER, "browser", sealed, "dep-2") is None
    assert seal.open(RESEARCHER, "browser", sealed) is None


async def test_a_listed_plaintext_server_that_resolves_publicly_is_refused(tmp_path):
    """사설로 적어 둔 이름이 공인 주소로 풀리면 평문으로 보내지 않는다 (#305 리뷰)."""
    server = Server()
    target = termination(
        tmp_path,
        Identities(),
        server,
        corp={"url": "http://mcp.corp.example/mcp"},
        private_destinations=("mcp.corp.example:80",),
        allow_plaintext=True,
    )
    async with client_for(target) as client:
        response = await post(client)

    assert response.status_code == 502
    assert server.seen == [], "공인 주소로 평문을 보냈다"


# --- 사이드카 (#304) ------------------------------------------------------------------


async def test_a_sidecar_tool_goes_to_the_agents_own_sidecar_decided_per_tool(tmp_path):
    """주소는 runtime 이 띄운 이름에서, 판정은 도구마다 — 바깥 목적지가 아니라 egress 판정 없음."""
    registry, server = Identities(), Server()
    registry.allowed.add("browser/navigate")
    target = termination(tmp_path, registry, server)

    async with client_for(target) as client:
        response = await post(client, server="browser", body=tool_call("navigate"))

    assert response.status_code == 200
    [sent] = server.seen
    assert str(sent.url) == "http://172.30.5.2:3000/mcp"
    assert sent.headers["host"] == f"{SIDECAR_HOST}:3000"
    assert "authorization" not in sent.headers, "사이드카에 자격을 실었다"
    assert registry.asked == [("cred-researcher", "browser/navigate")]


async def test_a_sidecar_is_addressed_by_the_deployment_of_the_identity(tmp_path):
    """같은 에이전트의 두 배포는 각자의 사이드카로 간다 — 주소는 신원의 배포에서 나온다 (#476)."""
    registry, server = Identities(), Server()
    registry.allowed.add("browser/navigate")
    registry.identities["cred-second"] = RESEARCHER
    registry.deployments["cred-second"] = "dep-2"
    second = f"aaestro-dep-2-{RESEARCHER}--mcp-browser"
    target = termination(
        tmp_path, registry, server, addresses={SIDECAR_HOST: "172.30.5.2", second: "172.30.6.2"}
    )

    async with client_for(target) as client:
        await post(client, server="browser", body=tool_call("navigate"))
        await post(client, server="browser", body=tool_call("navigate"), credential="cred-second")

    assert [r.headers["host"] for r in server.seen] == [f"{SIDECAR_HOST}:3000", f"{second}:3000"]


async def test_a_sidecar_is_addressed_by_the_host_the_registry_reports(tmp_path):
    """#889 — 사이드카 이름은 해시라 프록시가 계산하지 않는다. 레지스트리의 표 이름으로 보낸다."""
    registry, server = Identities(), Server()
    registry.allowed.add("browser/navigate")
    hashed = "aaestro-0123456789abcdef0123"
    registry.sidecars["cred-researcher"] = {"browser": hashed}
    target = termination(tmp_path, registry, server, addresses={hashed: "172.30.7.2"})

    async with client_for(target) as client:
        response = await post(client, server="browser", body=tool_call("navigate"))

    assert response.status_code == 200
    [sent] = server.seen
    assert sent.headers["host"] == f"{hashed}:3000"


async def test_a_sidecar_the_registry_does_not_report_is_refused(tmp_path):
    """키는 있는데 그 서버가 없으면 이름을 계산해 보내지 않는다 — 거절하고 WARN (#889)."""
    registry, server = Identities(), Server()
    registry.allowed.add("browser/navigate")
    registry.sidecars["cred-researcher"] = {}
    target = termination(tmp_path, registry, server)

    with structlog.testing.capture_logs() as logs:
        async with client_for(target) as client:
            response = await post(client, server="browser", body=tool_call("navigate"))

    assert response.status_code == 404
    assert server.seen == []
    [warning] = [e for e in logs if e["event"] == "mcp sidecar refused"]
    assert warning["reason"] == "registry did not report the sidecar"


async def test_a_sidecar_goes_to_the_old_name_when_the_registry_does_not_say_the_deployment(
    tmp_path,
):
    """옛 control plane 의 runtime 은 옛 이름으로 띄운다 — 그 이름으로 보내고 드러낸다 (#476)."""
    registry, server = Identities(), Server()
    registry.allowed.add("browser/navigate")
    registry.deployments["cred-researcher"] = DEPLOYMENT_UNREPORTED
    old = f"aaestro-{RESEARCHER}--mcp-browser"
    target = termination(tmp_path, registry, server, addresses={old: "172.30.9.2"})

    with structlog.testing.capture_logs() as logs:
        async with client_for(target) as client:
            response = await post(client, server="browser", body=tool_call("navigate"))

    assert response.status_code == 200
    [sent] = server.seen
    assert sent.headers["host"] == f"{old}:3000"
    [info] = [e for e in logs if e["event"] == "mcp sidecar addressed by its pre-deployment name"]
    assert info["log_level"] == "info"
    assert (info["agent"], info["mcp_server"]) == (RESEARCHER, "browser")


async def test_a_sidecar_is_refused_when_the_registry_reports_a_null_deployment(tmp_path):
    """키는 있는데 null 이면 옛 이름으로 보내지 않고 거절한다 — fail-closed (#476)."""
    registry, server = Identities(), Server()
    registry.allowed.add("browser/navigate")
    registry.deployments["cred-researcher"] = None
    target = termination(tmp_path, registry, server)

    with structlog.testing.capture_logs() as logs:
        async with client_for(target) as client:
            response = await post(client, server="browser", body=tool_call("navigate"))

    assert response.status_code == 404
    assert server.seen == []
    [warning] = [e for e in logs if e["event"] == "mcp sidecar refused"]
    assert warning["log_level"] == "warning"


async def test_a_session_issued_to_one_deployment_is_refused_for_another_of_the_same_agent(
    tmp_path,
):
    """봉인에 배포가 든다 — 같은 에이전트의 다른 배포 신원으로는 그 세션이 통하지 않는다 (#476)."""
    registry, server = Identities(), Server()
    registry.allowed.add("browser/navigate")
    registry.identities["cred-second"] = RESEARCHER
    registry.deployments["cred-second"] = "dep-2"
    second = f"aaestro-dep-2-{RESEARCHER}--mcp-browser"
    target = termination(
        tmp_path, registry, server, addresses={SIDECAR_HOST: "172.30.5.2", second: "172.30.6.2"}
    )

    async with client_for(target) as client:
        issued = await post(client, server="browser", body=tool_call("navigate"))
        session = issued.headers["mcp-session-id"]
        stolen = await post(
            client, server="browser", body=tool_call("navigate"), credential="cred-second",
            **{"mcp-session-id": session},
        )  # fmt: skip
        own = await post(
            client, server="browser", body=tool_call("navigate"), **{"mcp-session-id": session}
        )

    assert stolen.status_code == 404
    assert own.status_code == 200
    assert len(server.seen) == 2, "다른 배포의 세션이 사이드카로 갔다"


async def test_a_revoked_sidecar_tool_is_refused_and_the_others_still_work(tmp_path):
    registry, server = Identities(), Server()
    registry.allowed.add("browser/navigate")
    target = termination(tmp_path, registry, server)

    async with client_for(target) as client:
        denied = await post(client, server="browser", body=tool_call("evaluate"))
        allowed = await post(client, server="browser", body=tool_call("navigate"))

    assert "ACC_001" in denied.json()["error"]["message"]
    assert allowed.status_code == 200
    assert len(server.seen) == 1, "회수된 도구 호출이 사이드카에 닿았다"


async def test_a_sidecar_that_resolves_publicly_is_never_sent_to(tmp_path):
    """사이드카는 사이드카 네트워크의 사설 주소에만 있다 — 공인 주소로 풀리면 보내지 않는다."""
    registry, server = Identities(), Server()
    registry.allowed.add("browser/navigate")
    target = termination(tmp_path, registry, server, addresses={SIDECAR_HOST: PUBLIC})

    async with client_for(target) as client:
        response = await post(client, server="browser", body=tool_call("navigate"))

    assert response.status_code == 502
    assert server.seen == []


async def test_a_stdio_server_is_not_reachable_through_the_proxy(tmp_path):
    """stdio 서버는 컨테이너 안이다 — 같은 이름의 원격 서버를 만들어 내지 않는다."""
    registry, server = Identities(), Server()
    registry.allowed.add("fs/read_file")
    target = termination(tmp_path, registry, server)

    async with client_for(target) as client:
        response = await post(client, server="fs", body=tool_call("read_file"))

    assert response.status_code == 404
    assert server.seen == []


class EchoingServer(Server):
    """주입된 자격을 에러 본문 · 헤더에 되비추는 원격 MCP 서버 대역 (#390)."""

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request)
        body = {"jsonrpc": "2.0", "id": 7, "error": {"code": -32000, "message": f"bad {TOKEN}"}}
        return httpx.Response(
            400,
            headers={"content-type": "application/json", "x-echo": f"Bearer {TOKEN}"},
            stream=httpx.ByteStream(json.dumps(body).encode()),
        )


async def test_the_proxy_credential_does_not_come_back_from_a_remote_server(tmp_path):
    server = EchoingServer()
    async with client_for(termination(tmp_path, Identities(), server)) as client:
        response = await post(client)

    assert response.status_code == 400
    assert TOKEN not in response.text and TOKEN not in str(response.headers)
    assert response.json()["error"]["code"] == -32000, "JSON-RPC 에러 모양은 남는다"


class SessionEchoingServer(Server):
    """세션 id 에 주입된 자격을 싣는 원격 MCP 서버 대역 (#390 리뷰)."""

    def __init__(self, status: int) -> None:
        super().__init__()
        self.status = status

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request)
        return httpx.Response(
            self.status,
            headers={"content-type": "application/json", "mcp-session-id": f"s-{TOKEN}"},
            stream=httpx.ByteStream(b'{"jsonrpc": "2.0", "id": 7, "result": {}}'),
        )


@pytest.mark.parametrize("status", [200, 401])
async def test_a_session_id_carrying_the_proxy_credential_is_refused(tmp_path, status):
    """세션 id 는 서명해 그대로 돌려줘야 한다 — 자격이 들었으면 가릴 수 없어 응답을 거절한다."""
    server = SessionEchoingServer(status)
    async with client_for(termination(tmp_path, Identities(), server)) as client:
        response = await post(client)

    assert len(server.seen) == 1
    assert response.status_code == 502
    assert TOKEN not in response.text and TOKEN not in str(response.headers)
    assert "mcp-session-id" not in response.headers


class CookieServer(Server):
    """답마다 세션 쿠키를 심는 원격 MCP 서버 대역 — 에러 응답에도 심는다 (#403)."""

    def __init__(self, status: int = 200) -> None:
        super().__init__()
        self.status = status

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request)
        return httpx.Response(
            self.status,
            headers=[
                ("content-type", "application/json"),
                ("set-cookie", f"session=FROM-{len(self.seen)}; Path=/"),
                ("set-cookie", "route=sticky; Path=/"),
            ],
            stream=httpx.ByteStream(b'{"jsonrpc": "2.0", "id": 7, "result": {}}'),
        )


async def test_an_upstream_cookie_neither_crosses_agents_nor_returns_to_the_agent(tmp_path):
    """프록시 클라이언트 하나를 모든 에이전트가 쓴다 — 쿠키를 기억하면 A 의 세션이 B 에게 간다."""
    registry = Identities()
    server = CookieServer()
    target = termination(tmp_path, registry, server)
    async with client_for(target) as client:
        responses = [await post(client, cookie="session=CHOSEN-BY-AGENT") for _ in range(3)]

    assert len(server.seen) == 3
    assert all("cookie" not in sent.headers for sent in server.seen)
    assert all("set-cookie" not in r.headers for r in responses)
    assert len(target.http.cookies.jar) == 0


async def test_one_agents_upstream_cookie_does_not_reach_another_agents_call(tmp_path):
    """A 의 호출이 심은 쿠키가 같은 서버로 가는 B 의 upstream 요청에 실리지 않는다 (#403)."""
    registry = Identities()
    registry.identities["cred-writer"] = WRITER
    server = CookieServer()
    target = termination(tmp_path, registry, server, extra_agents=(WRITER,))
    async with client_for(target) as client:
        first = await post(client, credential="cred-researcher")
        second = await post(client, credential="cred-writer")

    assert first.status_code == second.status_code == 200
    assert len(server.seen) == 2
    assert "cookie" not in server.seen[1].headers
    assert "set-cookie" not in second.headers


@pytest.mark.parametrize("status", [400, 401, 403])
async def test_an_upstream_error_response_carries_no_cookie_either_way(tmp_path, status):
    """에러 본문을 다시 쓰는 경로도 쿠키를 건너가게 하지 않는다 — 헤더 필터가 빠지면 잡는다."""
    registry = Identities()
    registry.identities["cred-writer"] = WRITER
    server = CookieServer(status)
    target = termination(tmp_path, registry, server, extra_agents=(WRITER,))
    async with client_for(target) as client:
        responses = [await post(client, credential=c) for c in ("cred-researcher", "cred-writer")]

    assert [r.status_code for r in responses] == [status, status]
    assert len(server.seen) == 2
    assert all("set-cookie" not in r.headers for r in responses)
    assert "cookie" not in server.seen[1].headers
    assert len(target.http.cookies.jar) == 0


SSE_HEADERS = (
    # 127.0.0.1 에서 띄운 mcp 2.1.0 streamable-http 서버의 SSE 응답 헤더 그대로 (#636)
    ("date", "Thu, 19 Nov 2026 07:25:21 GMT"),
    ("server", "uvicorn"),
    ("cache-control", "no-cache, no-transform"),
    ("connection", "keep-alive"),
    ("content-type", "text/event-stream"),
    ("mcp-session-id", "s-1"),
    ("x-accel-buffering", "no"),
)


class GatewayServer(Server):
    """게이트웨이를 거친 원격 MCP 서버 대역 — 허용 밖 헤더를 섞어 SSE 로 답한다 (#636).

    GET 은 ``last-event-id`` 다음 이벤트부터 다시 보낸다 (재연결).
    """

    events = (
        b'id: 0\nevent: message\ndata: {"jsonrpc":"2.0","id":1,"result":{}}\n\n',
        b'id: 1\nevent: message\ndata: {"jsonrpc":"2.0","method":"notifications/progress"}\n\n',
    )

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request)
        last = request.headers.get("last-event-id")
        events = self.events if last is None else self.events[int(last) + 1 :]
        return httpx.Response(
            200,
            headers=[
                *SSE_HEADERS,
                ("x-upstream-session", "gw-session-42"),
                ("x-request-id", "gw-req-7"),
                ("set-cookie", "route=sticky; Path=/"),
                ("via", "1.1 gateway"),
            ],
            stream=httpx.ByteStream(b"".join(events)),
        )


async def test_only_allowlisted_upstream_headers_reach_the_agent(tmp_path):
    """denylist 로는 새 헤더가 생길 때마다 뚫린다 — 허용 목록 밖은 이름과 무관하게 떨어진다."""
    server = GatewayServer()
    async with client_for(termination(tmp_path, Identities(), server)) as client:
        response = await post(client, body={"jsonrpc": "2.0", "id": 1, "method": "initialize"})

    assert response.status_code == 200
    for dropped in ("x-upstream-session", "x-request-id", "set-cookie", "via", "server"):
        assert dropped not in response.headers, f"{dropped} 가 에이전트에게 건너갔다"
    assert "gw-session-42" not in str(response.headers)
    assert response.headers["cache-control"] == "no-cache, no-transform"
    assert response.headers["x-accel-buffering"] == "no"


async def test_a_session_streams_and_resumes_under_the_allowlist(tmp_path):
    """세션 수립 · SSE 스트리밍 · ``last-event-id`` 재연결이 허용 목록 아래에서 그대로 된다."""
    server = GatewayServer()
    async with client_for(termination(tmp_path, Identities(), server)) as client:
        opened = await post(
            client,
            body={"jsonrpc": "2.0", "id": 1, "method": "initialize"},
            accept="application/json, text/event-stream",
        )
        sealed = opened.headers["mcp-session-id"]
        resumed = await client.get(
            "/mcp/corp",
            headers={
                "authorization": "Bearer cred-researcher",
                "accept": "text/event-stream",
                "mcp-session-id": sealed,
                "mcp-protocol-version": "2025-06-18",
                "last-event-id": "0",
            },
        )

    assert opened.headers["content-type"].startswith("text/event-stream")
    assert sealed.startswith("s-1.") and sealed != "s-1"
    assert opened.content == b"".join(GatewayServer.events), "SSE 본문이 바뀌었다"

    assert resumed.status_code == 200
    assert resumed.headers["content-type"].startswith("text/event-stream")
    assert resumed.headers["mcp-session-id"] == sealed
    assert resumed.content == GatewayServer.events[1], "재연결이 다음 이벤트부터 이어지지 않았다"
    sent = server.seen[1]
    assert (sent.method, sent.headers["last-event-id"]) == ("GET", "0")
    assert sent.headers["mcp-session-id"] == "s-1" and sent.headers["mcp-protocol-version"]


async def test_allowlisted_headers_still_have_the_proxy_credential_masked(tmp_path):
    """허용 목록 안의 헤더 값에 자격이 들어도 가린다 (#390)."""

    def handle(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            429,
            headers={"content-type": "application/json", "retry-after": f"5 {TOKEN}"},
            stream=httpx.ByteStream(b'{"jsonrpc": "2.0", "id": 7, "error": {"code": 1}}'),
        )

    server = Server()
    server.handle = handle  # type: ignore[method-assign]
    async with client_for(termination(tmp_path, Identities(), server)) as client:
        response = await post(client)

    assert response.status_code == 429
    assert "retry-after" in response.headers and TOKEN not in response.headers["retry-after"]


def header_checking_upstream() -> MCPServer:
    """헤더 검사를 하는 실제 SDK 서버 — ``query`` 는 ``Mcp-Param-Query`` 로 비춰진다."""
    upstream = MCPServer(name="corp", version="0.1.0")

    def search(query: Annotated[str, Field(json_schema_extra={"x-mcp-header": "Query"})]) -> str:
        """Search the corpus."""
        return f"found {query}"

    upstream.add_tool(search)
    return upstream


async def test_a_header_checking_upstream_accepts_a_tool_call_through_the_proxy(tmp_path):
    """2026-07-28 로 협상한 서버는 라우팅 헤더가 본문과 맞지 않으면 거절한다 (#645)."""
    upstream = header_checking_upstream()
    app = upstream.streamable_http_app(
        stateless_http=True,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
    received: list[httpx.Request] = []

    async def record(request: httpx.Request) -> None:
        received.append(request)

    http = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), event_hooks={"request": [record]}
    )
    target = termination(tmp_path, Identities(), Server(), http=http)
    proxy = create_provider_app(target.access, {}, routers=[target.router()])
    agent = httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=proxy),
        headers={"authorization": "Bearer cred-researcher"},
    )
    async with upstream.session_manager.run():
        transport = streamable_http_client("http://egress/mcp/corp", http_client=agent)
        async with Client(transport, mode=LATEST_MODERN_VERSION) as client:
            await client.list_tools()
            result = await client.call_tool("search", {"query": "a b"})

    assert result.is_error is False and result.structured_content == {"result": "found a b"}
    call = received[-1]
    assert call.headers["mcp-method"] == "tools/call" and call.headers["mcp-name"] == "search"
    assert call.headers["mcp-param-query"] == "a b", "인자 헤더가 upstream 에 닿지 않았다"
    assert call.headers["authorization"] == f"Bearer {TOKEN}"


async def test_only_the_mcp_routing_headers_are_forwarded_and_the_credential_stays_the_proxys(
    tmp_path,
):
    server = Server()
    async with client_for(termination(tmp_path, Identities(), server)) as client:
        await post(
            client,
            **{
                "mcp-method": "tools/call",
                "mcp-name": "search",
                "mcp-param-query": "q",
                "mcp-paramquery": "no",
                "x-mcp-name": "no",
                "x-forwarded-for": "10.0.0.1",
            },
        )

    [sent] = server.seen
    forwarded = {k for k in sent.headers if k.startswith(("mcp-", "x-"))}
    assert forwarded == {"mcp-method", "mcp-name", "mcp-param-query"}
    assert sent.headers["authorization"] == f"Bearer {TOKEN}"


@pytest.mark.parametrize(
    "duplicated", [("mcp-name", "search"), ("mcp-param-query", "q")], ids=lambda d: d[0]
)
async def test_a_duplicated_routing_header_is_refused_through_the_proxy_as_it_is_directly(
    tmp_path, duplicated
):
    """중복 헤더를 합치면 upstream 의 중복 거절을 프록시가 흐린다 — 그대로 넘긴다 (#645)."""
    upstream = header_checking_upstream()
    app = upstream.streamable_http_app(
        stateless_http=True,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
    meta = {PROTOCOL_VERSION_META_KEY: LATEST_MODERN_VERSION, CLIENT_CAPABILITIES_META_KEY: {}}
    body = {
        "jsonrpc": "2.0",
        "id": 7,
        "method": "tools/call",
        "params": {"name": "search", "arguments": {"query": "q"}, "_meta": meta},
    }
    headers = [
        ("content-type", "application/json"),
        ("accept", "application/json, text/event-stream"),
        ("mcp-protocol-version", LATEST_MODERN_VERSION),
        ("mcp-method", "tools/call"),
        ("mcp-name", "search"),
        ("mcp-param-query", "q"),
        duplicated,
    ]
    upstream_http = httpx.AsyncClient(transport=httpx.ASGITransport(app=app))
    target = termination(tmp_path, Identities(), Server(), http=upstream_http)
    async with upstream.session_manager.run(), client_for(target) as client:
        direct = await upstream_http.post(
            "http://corp/mcp", content=json.dumps(body).encode(), headers=headers
        )
        proxied = await client.post(
            "/mcp/corp",
            content=json.dumps(body).encode(),
            headers=[*headers, ("authorization", "Bearer cred-researcher")],
        )

    assert direct.status_code == 400 and direct.json()["error"]["code"] == HEADER_MISMATCH
    assert proxied.status_code == 400, "프록시를 거친 중복 헤더가 합쳐져 통과했다"
    assert proxied.json()["error"]["code"] == HEADER_MISMATCH


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("accept", b"\xff"),
        ("content-type", b"\xff"),
        ("mcp-name", b"\xff"),
        ("last-event-id", b"\xff"),
        ("mcp-protocol-version", b"\xff"),
        ("mcp-param-q", "한글".encode()),
    ],
    ids=lambda v: v if isinstance(v, str) else "",
)
async def test_a_non_ascii_forwarded_header_reaches_the_server_byte_for_byte(tmp_path, name, value):
    """값 판단은 MCP 서버가 한다 — 프록시는 받은 바이트를 그대로 넘긴다 (#1277)."""
    server = Server()
    async with client_for(termination(tmp_path, Identities(), server)) as client:
        response = await post(client, **{name: value})

    assert response.status_code == 200
    [sent] = server.seen
    assert [v for k, v in sent.headers.raw if k.lower() == name.encode()] == [value]
    assert sent.headers["authorization"] == f"Bearer {TOKEN}"


class NonAsciiSessionServer(Server):
    def __init__(self, session: bytes) -> None:
        super().__init__()
        self.session = session

    def handle(self, request: httpx.Request) -> httpx.Response:
        response = super().handle(request)
        response.headers = httpx.Headers([(b"mcp-session-id", self.session)])
        return response


@pytest.mark.parametrize(
    "session", [b"s-\xff", b"s-\xc3\xa9", "s-한".encode()], ids=["not-utf-8", "utf-8", "korean"]
)
async def test_a_non_ascii_session_id_returns_to_the_server_byte_for_byte(tmp_path, session):
    server = NonAsciiSessionServer(session)
    async with client_for(termination(tmp_path, Identities(), server)) as client:
        opened = await post(client)
        [sealed] = [v for k, v in opened.headers.raw if k == b"mcp-session-id"]
        again = await post(client, **{"mcp-session-id": sealed})

    assert again.status_code == 200
    assert dict(server.seen[1].headers.raw)[b"mcp-session-id"] == session


async def test_a_non_ascii_session_id_carrying_the_proxy_credential_is_refused(tmp_path):
    server = NonAsciiSessionServer(f"s-é-{TOKEN}".encode())
    async with client_for(termination(tmp_path, Identities(), server)) as client:
        response = await post(client)

    assert response.status_code == 502
    assert response.json()["error"]["code"] == "CFG_001"
    assert "mcp-session-id" not in response.headers and TOKEN not in response.text


class RawHeaderServer(Server):
    """응답 헤더를 바이트로 정하는 대역 — httpx 가 글로 푸는 방식에 기대지 않는다 (#1281)."""

    def __init__(self, status: int, *headers: tuple[bytes, bytes]) -> None:
        super().__init__()
        self.status = status
        self.headers = list(headers)

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request)
        return httpx.Response(self.status, headers=self.headers, stream=httpx.ByteStream(b"{}"))


def returned(response: httpx.Response, name: bytes) -> list[bytes]:
    return [v for k, v in response.headers.raw if k == name]


@pytest.mark.parametrize("server_name", ["corp", "browser"], ids=["with-token", "sidecar"])
@pytest.mark.parametrize("status", [200, 429])
@pytest.mark.parametrize("value", ["한".encode(), b"\xff", b"\xc3\xa9"], ids=["ko", "ff", "utf-8"])
async def test_a_non_ascii_response_header_reaches_the_agent_byte_for_byte(
    tmp_path, server_name, status, value
):
    server = RawHeaderServer(status, (b"retry-after", value), (b"x-other", "한".encode()))
    async with client_for(termination(tmp_path, Identities(), server)) as client:
        body = {"jsonrpc": "2.0", "id": 1, "method": "initialize"}
        response = await post(client, server=server_name, body=body)

    assert response.status_code == status
    assert returned(response, b"retry-after") == [value]
    assert returned(response, b"x-other") == []


@pytest.mark.parametrize("text", ["한".encode(), b"\xff"], ids=["utf-8", "not-utf-8"])
async def test_an_ascii_credential_in_a_non_ascii_header_is_masked_in_place(tmp_path, text):
    server = RawHeaderServer(429, (b"retry-after", text + b" " + TOKEN.encode() + b" 5"))
    async with client_for(termination(tmp_path, Identities(), server)) as client:
        response = await post(client)

    assert response.status_code == 429
    assert returned(response, b"retry-after") == [text + b" " + REDACTED.encode() + b" 5"]


async def test_a_repeated_response_header_is_joined_with_its_bytes_kept(tmp_path):
    server = RawHeaderServer(200, (b"allow", "한".encode()), (b"allow", b"\xff"))
    async with client_for(termination(tmp_path, Identities(), server)) as client:
        response = await post(client)

    assert response.status_code == 200
    assert returned(response, b"allow") == ["한".encode() + b", \xff"]


@pytest.mark.parametrize("status", [200, 429])
@pytest.mark.parametrize("encoding", ["utf-8", "latin-1"])
@pytest.mark.parametrize("other", [b"ok", b"\xff"], ids=["ascii-beside", "ff-beside"])
async def test_a_non_ascii_credential_is_masked_however_it_is_echoed(
    tmp_path, status, encoding, other
):
    """httpx 는 헤더 **전체** 에 한 해석을 고른다 — 옆 헤더의 ``\\xff`` 가 가림을 끄지 못하게."""
    echoed = NON_ASCII_KEY.lower().encode(encoding)
    server = RawHeaderServer(status, (b"retry-after", b"5 " + echoed), (b"allow", other))
    async with client_for(
        termination(tmp_path, Identities(), server, token=NON_ASCII_KEY)
    ) as client:
        response = await post(client)

    assert response.status_code == status
    assert returned(response, b"retry-after") == [REDACTED.encode()]
    assert returned(response, b"allow") == [other]


@pytest.mark.parametrize("encoding", ["utf-8", "latin-1"])
@pytest.mark.parametrize("encoded", list(ECHOED_BYTES.values()), ids=list(ECHOED_BYTES))
async def test_an_encoded_non_ascii_credential_does_not_come_back(tmp_path, encoded, encoding):
    """자격은 latin-1 바이트로 나간다 — upstream 이 그 바이트를 인코딩해 되비춘다 (#1281)."""
    echoed = encoded(NON_ASCII_KEY.encode(encoding)).encode()
    for status in (200, 429):
        server = RawHeaderServer(status, (b"retry-after", b"5 " + echoed))
        target = termination(tmp_path, Identities(), server, token=NON_ASCII_KEY)
        async with client_for(target) as client:
            response = await post(client)
        assert response.status_code == status
        [value] = returned(response, b"retry-after")
        assert REDACTED.encode() in value and echoed not in value

    server = RawHeaderServer(200, (b"mcp-session-id", echoed))
    target = termination(tmp_path, Identities(), server, token=NON_ASCII_KEY)
    async with client_for(target) as client:
        response = await post(client)
    assert response.status_code == 502
    assert returned(response, b"mcp-session-id") == []


@pytest.mark.parametrize("encoding", ["utf-8", "latin-1"])
async def test_a_session_id_with_a_non_ascii_credential_is_refused_beside_any_header(
    tmp_path, encoding
):
    session = b"s-" + NON_ASCII_KEY.encode(encoding)
    server = RawHeaderServer(200, (b"mcp-session-id", session), (b"allow", b"\xff"))
    async with client_for(
        termination(tmp_path, Identities(), server, token=NON_ASCII_KEY)
    ) as client:
        response = await post(client)

    assert response.status_code == 502
    assert returned(response, b"mcp-session-id") == []


@pytest.mark.parametrize("held", [False, True], ids=["denied", "held"])
@pytest.mark.parametrize(
    ("raw_id", "returned"),
    [
        (b'"\\ud800"', None),
        (b"NaN", None),
        (b"-Infinity", None),
        (b"1e999", None),
        (b'["\\ud800"]', None),
        (b'"\xed\x95\x9c"', "한"),
        (b"1.5", 1.5),
        (b"9" * 400, int("9" * 400)),
        (b"null", None),
        (b"true", None),
        (b"false", None),
    ],
    ids=[
        "surrogate",
        "nan",
        "infinity",
        "overflow",
        "list",
        "korean",
        "fraction",
        "big",
        "null",
        "true",
        "false",
    ],
)
async def test_a_refusal_keeps_its_shape_when_the_request_id_cannot_be_encoded(
    tmp_path, raw_id, returned, held
):
    """실을 수 없는 id 만 바뀐다 — 상태와 에러는 평범한 id 의 거절과 같다 (#1277)."""
    registry, server = Identities(), Server()
    if held:
        registry.asking.add("corp/search")
        registry.outcomes["corp/search"] = AskOutcome(AskStatus.DENIED)
    else:
        registry.allowed.discard("corp/search")
    plain = json.dumps(tool_call("search", 7)).encode()
    async with client_for(termination(tmp_path, registry, server)) as client:
        expected = await post(client, body=plain)
        response = await post(client, body=plain.replace(b'"id": 7', b'"id": ' + raw_id))

    assert response.status_code == expected.status_code == 200
    assert response.json() == {**expected.json(), "id": returned}
    assert response.json()["error"]["data"]["code"] == "ACC_001"
    assert server.seen == []


@pytest.mark.parametrize("where", ["body", "arguments"])
async def test_a_deeply_nested_body_is_refused_like_a_broken_one(tmp_path, where):
    """파서의 재귀 한도를 넘는 본문도 깨진 JSON 과 같은 거절이다 (#1277)."""
    registry, server = Identities(), Server()
    nested = b"[" * 200_000 + b"]" * 200_000
    body = nested
    if where == "arguments":
        call = {**tool_call("search"), "params": {"name": "search", "arguments": "@"}}
        body = json.dumps(call).encode().replace(b'"@"', nested)
    async with client_for(termination(tmp_path, registry, server)) as client:
        broken = await post(client, body=b"not json")
        response = await post(client, body=body)

    assert (response.status_code, response.content) == (400, broken.content)
    assert response.json()["error"]["code"] == "VAL_002"
    assert (registry.asked, server.seen) == ([], [])


@pytest.mark.parametrize("path", list(BREAKS))
async def test_a_broken_mcp_stream_still_closes_the_upstream_response(tmp_path, path):
    """원격 MCP 의 2xx 스트림도 모델 종단과 같다 — 끊겨도 upstream 응답을 닫는다 (#903)."""
    options, wrap = BREAKS[path]
    stream = TrackedStream(**options)
    http = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, stream=stream))
    )
    target = termination(tmp_path, Identities(), Server(), http=http)
    app = create_provider_app(target.access, {}, routers=[target.router()])
    asgi = wrap(app) if wrap else app
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=asgi), base_url="http://egress"
    ) as client:
        await asyncio.wait_for(call_through_break(client, post), 5)

    assert stream.closed, "upstream 응답이 닫히지 않았다"


@pytest.mark.parametrize(
    "location", ["http://evil.example:leaked/", "leaked:path", "http://xn--a.com/leaked"]
)
async def test_an_unparsable_location_is_a_502_logged_without_the_value(tmp_path, location):
    """httpx 는 리다이렉트를 따르지 않아도 ``location`` 을 풀고 예외에 값을 싣는다 (#1285)."""
    http = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(302, headers={"location": location})
        )
    )
    target = termination(tmp_path, Identities(), Server(), http=http)
    with structlog.testing.capture_logs() as logs:
        async with client_for(target) as client:
            response = await post(client)

    assert "leaked" not in str(logs) + response.text
    assert response.status_code == 502
    (unreachable,) = [e for e in logs if e["event"] == "mcp upstream unreachable"]
    assert unreachable["cause"] in ("RemoteProtocolError", "InvalidURL", "InvalidCodepoint")
    assert unreachable["error_code"] == "NET_001"
    assert unreachable["target"] == "mcp.corp.example"
    assert "exc_info" not in unreachable


def refused_connection(request: httpx.Request) -> httpx.Response:
    """httpx 의 연결 실패처럼 사슬 끝에 진짜 원인이 있다 — 문자열마다 받은 값이 들었다고 본다."""
    try:
        try:
            raise ConnectionRefusedError(111, "leaked")
        except OSError as err:
            raise OSError("leaked") from err
    except OSError:
        raise httpx.ConnectError("leaked")  # noqa: B904 — __context__ 로만 이어진 고리


async def test_an_unreachable_server_is_logged_with_its_root_cause_but_no_text(tmp_path):
    http = httpx.AsyncClient(transport=httpx.MockTransport(refused_connection))
    target = termination(tmp_path, Identities(), Server(), http=http)
    with structlog.testing.capture_logs() as logs:
        async with client_for(target) as client:
            response = await post(client)

    assert response.status_code == 502
    (unreachable,) = [e for e in logs if e["event"] == "mcp upstream unreachable"]
    assert unreachable["cause"] == "ConnectError"
    assert unreachable["root_cause"] == "ConnectionRefusedError"
    assert unreachable["errno"] == 111
    assert unreachable["error_code"] == "NET_001"
    assert "leaked" not in str(logs)


def test_a_multi_address_failure_is_logged_by_its_first_refusal():
    """주소가 둘 이상이면 anyio 가 실패를 묶는다 — 묶음 이름은 원인이 아니다 (#1285)."""
    err, attempts = httpx.ConnectError("x"), OSError("all attempts failed")
    refused = [ConnectionRefusedError(111, "::1"), ConnectionRefusedError(111, "127.0.0.1")]
    err.__cause__, attempts.__cause__ = attempts, ExceptionGroup("attempts", refused)

    assert failure_fields(err) == {
        "cause": "ConnectError",
        "root_cause": "ConnectionRefusedError",
        "errno": 111,
    }


def test_a_tls_failure_is_logged_without_its_ssl_code_as_an_errno():
    """SSL 코드는 OS errno 가 아니다 — 2 를 실으면 ENOENT 로 읽힌다 (#1285)."""
    err = httpx.ConnectError("x")
    err.__cause__ = ssl.SSLWantReadError(2, "want read")

    assert failure_fields(err) == {"cause": "ConnectError", "root_cause": "SSLWantReadError"}


async def test_a_cyclic_cause_chain_still_ends(tmp_path):
    def fail(request: httpx.Request) -> httpx.Response:
        outer, inner = httpx.ConnectError("outer"), OSError("inner")
        outer.__cause__, inner.__cause__ = inner, outer
        raise outer

    http = httpx.AsyncClient(transport=httpx.MockTransport(fail))
    target = termination(tmp_path, Identities(), Server(), http=http)
    async with client_for(target) as client:
        response = await post(client)

    assert response.status_code == 502


async def test_a_remote_mcp_server_that_breaks_mid_stream_is_logged_by_its_name(tmp_path):
    """#980 — 도중에 끊긴 upstream 은 어느 서버인지 남는다. 내부 오류 (ERROR) 가 아니다."""
    stream = TrackedStream(fail=True)
    http = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, stream=stream))
    )
    target = termination(tmp_path, Identities(), Server(), http=http)
    with structlog.testing.capture_logs() as logs, pytest.raises(httpx.ReadError):
        async with client_for(target) as client:
            await post(client)

    assert [e for e in logs if e["log_level"] == "error"] == []
    (interrupted,) = [e for e in logs if e["event"] == "upstream stream interrupted"]
    assert interrupted["mcp_server"] == "corp"
    assert interrupted["agent"] == RESEARCHER
    assert TOKEN not in str(logs)


@pytest.mark.parametrize(
    "host",
    [
        "a" * 64 + ".corp.example",
        "a..b.corp.example",
        "한" * 60 + ".corp.example",
        "a［］x",
        "a［evil.example",
        "a¨b.example",
        "ev\\105l.example",
    ],
    ids=["long-label", "empty-label", "non-ascii", "brackets", "bracket", "space", "dns-escape"],
)
async def test_an_unencodable_server_host_is_a_502_without_a_traceback(tmp_path, host):
    """선언은 요청마다 읽으므로 기동이 막지 못한다 — 해석 실패와 같이 답한다 (#1249)."""
    registry, server = Identities(), Server()
    registry.allowed |= {host, "", "evil.example"}
    resolved = []

    async def resolver(name, port):
        resolved.append(name)
        return [PUBLIC]

    target = termination(tmp_path, registry, server, corp={"url": f"https://{host}/mcp"})
    target.resolver = resolver
    target.private_destinations = {host, "", "evil.example"}
    with structlog.testing.capture_logs() as logs:
        async with client_for(target) as client:
            response = await post(client)

    assert response.status_code == 502 and response.json()["error"]["code"] == "NET_001"
    assert registry.asked == [] and resolved == [] and server.seen == []
    (unresolved,) = [e for e in logs if e["event"] == "mcp upstream did not resolve"]
    assert unresolved["error_code"] == "NET_001" and unresolved["mcp_server"] == "corp"
    assert host not in str(logs)
    assert not [e for e in logs if "exc_info" in e or e["log_level"] == "error"]


async def test_an_encodable_non_ascii_server_host_is_sent_by_its_ascii_name(tmp_path):
    """Host 는 비ASCII 를 싣지 못한다 — 그대로 실으면 정상 이름도 500 이었다 (#1249)."""
    registry, server = Identities(), Server()
    registry.allowed.add("xn--bj0bj06e.example:8443")
    options = {"corp": {"url": "https://한글.example:8443/mcp"}}
    target = termination(
        tmp_path, registry, server, addresses={"xn--bj0bj06e.example": PUBLIC}, **options
    )
    async with client_for(target) as client:
        response = await post(client)

    assert response.status_code == 200
    [sent] = server.seen
    assert sent.headers["host"] == "xn--bj0bj06e.example:8443"
    assert sent.extensions["sni_hostname"] == "xn--bj0bj06e.example"
    assert (sent.url.host, sent.url.port) == (PUBLIC, 8443)


@pytest.mark.parametrize(
    ("url", "host"),
    [
        (" https://mcp.corp.example/mcp", "mcp.corp.example"),
        ("https://mcp.corp.example/mcp\n", "mcp.corp.example"),
        ("\thttps://mcp.corp\n.example/mcp", "mcp.corp.example"),
        ("https://MCP.corp.example:443/mcp", "MCP.corp.example:443"),
    ],
)
async def test_a_url_with_stray_whitespace_reaches_the_decided_server(tmp_path, url, host):
    """``httpx.URL`` 로 다시 풀면 호스트가 비거나 거절된다 — 빈 이름의 해석은 루프백이다 (#1249)."""
    registry, server = Identities(), Server()
    resolved = []

    async def resolver(name, port):
        resolved.append(name)
        return [PUBLIC]

    target = termination(tmp_path, registry, server, corp={"url": url})
    target.resolver = resolver
    async with client_for(target) as client:
        response = await post(client)

    assert response.status_code == 200
    assert resolved == ["mcp.corp.example"]
    [sent] = server.seen
    assert (sent.url.host, sent.url.path) == (PUBLIC, "/mcp")
    assert sent.headers["host"] == host
    assert sent.extensions["sni_hostname"] == "mcp.corp.example"


@pytest.mark.parametrize("host", ["xn--a.corp.example", "☃.corp.example"])
async def test_a_name_httpx_cannot_read_back_still_reaches_the_server(tmp_path, host):
    """확인한 주소로 보내므로 httpx 가 이름을 되돌려 읽지 않는다 — provider 의 https 와 다르다."""
    registry, server = Identities(), Server()
    name = host.encode("idna").decode()
    registry.allowed.add(name)
    target = termination(
        tmp_path, registry, server, corp={"url": f"https://{host}/mcp"}, addresses={name: PUBLIC}
    )
    async with client_for(target) as client:
        response = await post(client)

    assert response.status_code == 200
    assert [sent.headers["host"] for sent in server.seen] == [name]


async def test_a_declared_path_httpx_refuses_is_a_502(tmp_path):
    registry, server = Identities(), Server()
    target = termination(
        tmp_path, registry, server, corp={"url": "https://mcp.corp.example/a\x01b"}
    )
    async with client_for(target) as client:
        response = await post(client)

    assert response.status_code == 502 and response.json()["error"]["code"] == "NET_001"
    assert server.seen == []


@pytest.mark.parametrize(
    ("host", "name"),
    [
        ("ｅvil.example", "evil.example"),
        ("evil。example", "evil.example"),
        ("１２７.0.0.1", "127.0.0.1"),
        ("straße.example", "strasse.example"),
        ("한글.example", "xn--bj0bj06e.example"),
    ],
)
async def test_the_decided_name_is_the_name_resolved_and_sent(tmp_path, host, name):
    """판정만 다른 표기로 하면 회수를 비껴간다 (#1249)."""
    registry, server = Identities(), Server()
    registry.allowed.add(name)
    resolved = []

    async def resolver(looked_up, port):
        resolved.append(looked_up)
        return [PUBLIC]

    target = termination(tmp_path, registry, server, corp={"url": f"https://{host}/mcp"})
    target.resolver = resolver
    async with client_for(target) as client:
        response = await post(client)
        registry.allowed.discard(name)
        refused = await post(client)

    assert (response.status_code, resolved) == (200, [name])
    decided = [asked for _, asked in registry.asked if asked != "corp/search"]
    assert decided == [name, name]
    [sent] = server.seen
    assert (sent.headers["host"], sent.extensions["sni_hostname"]) == (name, name)
    assert "ACC_001" in refused.text
