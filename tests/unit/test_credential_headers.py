"""Every client sends the credential it starts with — and refuses at startup one it cannot send.

자격을 헤더에 싣는 자리마다 (#1308): 받아들인 latin-1 자격은 같은 바이트로 나가고, 실을 수 없는
자격은 요청이 아니라 기동이 ``CFG_001`` (설정 이름만) 로 거절한다. SDK 가 만드는 헤더도 있어
대역 전송이 아니라 로컬 소켓이 받은 바이트를 본다.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest

from aaestro.agentd import __main__ as agentd_main
from aaestro.agentd.bootstrap import model_factory
from aaestro.agentd.messages import UserTurn
from aaestro.channels.__main__ import build
from aaestro.channels.control_client import ControlClient as ChannelControlClient
from aaestro.channels.platforms.slack import SlackAdapter
from aaestro.channels.settings import channel_settings
from aaestro.cli import main as cli_main
from aaestro.cli.control import ControlClient as CliControlClient
from aaestro.config import AaestroConfig
from aaestro.core.decision import Question, QuestionKind
from aaestro.core.errors import AaestroError
from aaestro.core.manifest import McpServerSpec, ModelConfig
from aaestro.decision.providers.jev import JevDecisionModel
from aaestro.memory.bootstrap import _curation_decision
from aaestro.memory.client import HttpMemoryAccess, reindex_space
from aaestro.memory.providers import OpenAICompatibleEmbedder, build_embedder
from aaestro.observability.metrics import Metrics
from aaestro.orchestrator.memory_admin import MemoryAdmin
from aaestro.protocols.mcp.sdk import SdkHttpClient
from aaestro.protocols.mcp.transport import HttpTransport
from aaestro.runtime.control import ControlClient as AgentControlClient

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable

LATIN_1 = "étok-12\xa034"  # noqa: S105 — 테스트 값
UNSENDABLE = {"hangul": "토큰-12345678", "control": "tok\n12345678", "edge-space": " tok-12345678"}


@contextlib.asynccontextmanager
async def recorder() -> AsyncIterator[tuple[str, list[bytes]]]:
    """요청 머리를 바이트 그대로 모으고 400 으로 답하는 로컬 서버."""
    heads: list[bytes] = []

    async def answer(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        with contextlib.suppress(asyncio.IncompleteReadError, ConnectionError):
            heads.append(await reader.readuntil(b"\r\n\r\n"))
            writer.write(
                b"HTTP/1.1 400 Bad Request\r\ncontent-length: 0\r\nconnection: close\r\n\r\n"
            )
            await writer.drain()
        writer.close()

    server = await asyncio.start_server(answer, "127.0.0.1", 0)
    try:
        yield f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}", heads
    finally:
        server.close()


def _credentials(heads: list[bytes]) -> list[bytes]:
    found = []
    for line in b"".join(heads).split(b"\r\n"):
        name, _, value = line.partition(b": ")
        if name.lower() in (b"authorization", b"x-api-key"):
            found.append(value.removeprefix(b"Bearer "))
    return found


def _model(provider: str, url: str, credential: str, *, proxied: bool = False) -> Any:
    environ = {
        "OPENAI_COMPAT_BASE_URL": url,
        "OPENAI_COMPAT_API_KEY": credential,
        "ANTHROPIC_BASE_URL": url,
        "ANTHROPIC_API_KEY": credential,
        **({"AAESTRO_MCP_PROXY_URL": f"{url}/mcp"} if proxied else {}),
    }
    return model_factory("a", environ)(ModelConfig(provider=provider, name="m"))


def _external(**extra: Any) -> McpServerSpec:
    return McpServerSpec.model_validate(
        {"name": "s", "transport": "streamable-http", "url": "http://mcp.example/mcp", **extra}
    )


AUTH = {"auth": {"type": "bearer", "token_env": "S_TOKEN"}, "env_allowlist": ["S_TOKEN"]}


async def _mcp_identity(url: str) -> None:
    transport = HttpTransport(
        agent="a", client=SdkHttpClient(), proxy_url=f"{url}/mcp", identity=LATIN_1
    )
    await transport.connect(_external())


async def _mcp_token(url: str) -> None:
    transport = HttpTransport(agent="a", client=SdkHttpClient(), environ={"S_TOKEN": LATIN_1})
    await transport.connect(_external(url=f"{url}/mcp", **AUTH))


async def _decide(url: str) -> None:
    model = JevDecisionModel(
        base_url=url, model="m", credential=LATIN_1, timeout_s=2, allow_plaintext=True
    )
    await model.decide("s", [Question(name="q", kind=QuestionKind.PREDICATE, ask="x")])


def _run(provider: str, *, proxied: bool = False) -> Callable[[str], Awaitable[Any]]:
    return lambda url: _model(provider, url, LATIN_1, proxied=proxied).run(
        "", [UserTurn(parts=("hi",))], []
    )


SENDERS: dict[str, Callable[[str], Awaitable[Any]]] = {
    "memory": lambda url: HttpMemoryAccess(base_url=url, token=LATIN_1).spaces(),
    "memory-reindex": lambda url: asyncio.to_thread(
        reindex_space, url, "agent:a:longterm", token=LATIN_1
    ),
    "memory-relay": lambda url: MemoryAdmin(url, LATIN_1).request("GET", "/v1/x", None),
    "embedding": lambda url: asyncio.to_thread(
        OpenAICompatibleEmbedder(model="m", dimensions=1, base_url=url, api_key=LATIN_1).embed,
        ["x"],
    ),
    "openai-compat": _run("openai-compat"),
    "anthropic": _run("anthropic"),
    "anthropic-proxied": _run("anthropic", proxied=True),
    "mcp-identity": _mcp_identity,
    "mcp-token": _mcp_token,
    "decision": _decide,
    "cli-control": lambda url: asyncio.to_thread(CliControlClient(url, token=LATIN_1).list_runs),
    "agent-control": lambda url: AgentControlClient(url, agent="a", token=LATIN_1).card(),
    "channel-control": lambda url: ChannelControlClient(url, LATIN_1).get_run("r"),
    "slack": lambda url: SlackAdapter(LATIN_1, LATIN_1, api_base=url)._call(  # noqa: SLF001
        "x", LATIN_1, {"a": 1}
    ),
}


@pytest.mark.parametrize("sender", SENDERS)
async def test_a_latin_1_credential_reaches_the_receiver_as_its_bytes(sender, monkeypatch):
    for name in ("http_proxy", "HTTP_PROXY", "all_proxy", "ALL_PROXY"):
        monkeypatch.delenv(name, raising=False)
    async with recorder() as (url, heads):
        # anthropic SDK 는 주소와 키를 프로세스 env 에서 읽는다
        monkeypatch.setenv("ANTHROPIC_BASE_URL", url)
        monkeypatch.setenv("ANTHROPIC_API_KEY", LATIN_1)
        monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
        # 서버는 늘 400 이라 어느 클라이언트든 실패한다 — 보는 것은 나간 바이트다
        with contextlib.suppress(Exception):
            await asyncio.wait_for(SENDERS[sender](url), 10)

    assert set(_credentials(heads)) == {LATIN_1.encode("latin-1")}


CHANNEL_YAML = """\
apiVersion: aaestro/v1
kind: Channel
metadata: {name: ops, version: 0.1.0}
spec:
  platform: slack
  secrets: {bot: OPS_BOT, app: OPS_APP}
  bindings:
    - match: {chat: c1}
      target: {graph: triage, input_key: query}
  users: {allow: [u1]}
"""


def _channel_environ(tmp_path: Any, token: str) -> dict[str, str]:
    return {
        "AAESTRO_CHANNEL_CONTROL_URL": "http://control",
        "AAESTRO_CHANNEL_TOKEN": token,
        "AAESTRO_CHANNEL_STORE": str(tmp_path / "channels.db"),
        "AAESTRO_REPO_ROOT": str(tmp_path),
    }


def _build_channel(tmp_path: Any, value: str) -> None:
    (tmp_path / "channels").mkdir()
    (tmp_path / "channels" / "ops.yaml").write_text(CHANNEL_YAML)
    build(
        channel_settings(_channel_environ(tmp_path, "t")),
        {"OPS_BOT": "b", "OPS_APP": value},
        metrics=Metrics(),
    )


def _memory_token_file(tmp_path: Any, value: str) -> None:
    (tmp_path / "token").write_text(json.dumps({"a": value}))
    agentd_main._memory_token("a")  # noqa: SLF001


def _curate(value: str) -> None:
    config = AaestroConfig.model_validate(
        {
            "decision": {
                "providers": {
                    "jev": {"kind": "jev", "base_url": "https://d.example", "locales": ["en"]}
                },
            },
            "memory": {"curation": {"provider": "jev", "model": "m", "key_env": "CURATION_KEY"}},
        }
    )
    _curation_decision(config, None, {"CURATION_KEY": value})


STARTUPS: dict[str, tuple[str, Callable[[Any, str], Any]]] = {
    "memory-token": (
        "AAESTRO_MEMORY_TOKEN",
        lambda _tmp, _value: agentd_main._memory_token("a"),  # noqa: SLF001
    ),
    "memory-token-file": ("AAESTRO_MEMORY_TOKEN_FILE", _memory_token_file),
    "memory-reindex": (
        "AAESTRO_MEMORY_ADMIN_TOKEN",
        lambda _tmp, value: reindex_space("http://127.0.0.1:1", "agent:a:longterm", token=value),
    ),
    "memory-relay": ("AAESTRO_MEMORY_ADMIN_TOKEN", lambda _tmp, _value: MemoryAdmin.from_env()),
    "embedding": (
        "AAESTRO_EMBEDDING_API_KEY",
        lambda _tmp, _value: build_embedder(
            SimpleNamespace(provider="openai-compatible", model="m", dimensions=1)
        ),
    ),
    "openai-compat": (
        "OPENAI_COMPAT_API_KEY",
        lambda _tmp, value: _model("openai-compat", "http://p", value),
    ),
    "anthropic": ("ANTHROPIC_API_KEY", lambda _tmp, value: _model("anthropic", "http://p", value)),
    "mcp-token": (
        "S_TOKEN",
        lambda _tmp, value: HttpTransport(
            agent="a", client=SdkHttpClient(), environ={"S_TOKEN": value}
        ).headers_for(_external(**AUTH)),
    ),
    "curation": ("CURATION_KEY", lambda _tmp, value: _curate(value)),
    "cli-control": (
        "AAESTRO_CONTROL_TOKEN",
        lambda _tmp, _value: cli_main._control_client(argparse.Namespace()),  # noqa: SLF001
    ),
    "cli-agent": (
        "AAESTRO_AGENT_TOKEN",
        lambda _tmp, _value: cli_main._control_clients(  # noqa: SLF001
            argparse.Namespace(agent=["a=http://a"])
        ),
    ),
    "channel-token": (
        "AAESTRO_CHANNEL_TOKEN",
        lambda tmp, value: channel_settings(_channel_environ(tmp, value)),
    ),
    "channel-platform": ("OPS_APP", _build_channel),
}


@pytest.mark.parametrize("value", UNSENDABLE.values(), ids=UNSENDABLE)
@pytest.mark.parametrize("startup", STARTUPS)
def test_a_credential_no_header_can_carry_refuses_to_start(startup, value, tmp_path, monkeypatch):
    setting, start = STARTUPS[startup]
    is_file = setting.endswith("_FILE")
    monkeypatch.setenv(setting, str(tmp_path / "token") if is_file else value)
    monkeypatch.setenv("AAESTRO_EMBEDDING_BASE_URL", "http://e")

    with pytest.raises(AaestroError) as caught:
        start(tmp_path, value)

    assert (caught.value.code, caught.value.details) == ("CFG_001", {"settings": [setting]})
    assert value.strip() not in repr(caught.value) + caught.value.message
