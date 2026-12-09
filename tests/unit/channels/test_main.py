"""Channel gateway settings, assembly and serving (#366)."""

from __future__ import annotations

import asyncio
import signal

import httpx
import pytest
from structlog.testing import capture_logs

from aaestro.channels.__main__ import build, serve
from aaestro.channels.control_client import ControlClient
from aaestro.channels.platforms.fake import FakeAdapter
from aaestro.channels.platforms.telegram import TelegramAdapter
from aaestro.channels.settings import channel_settings
from aaestro.channels.store import ChannelStore
from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.observability.metrics import Metrics
from tests.fixtures.waiting import until

TOKEN = "channel-token-secret"  # noqa: S105 — 테스트 값
BOT_SECRET = "bot-secret-value"  # noqa: S105 — 테스트 값

CHANNEL_YAML = """\
apiVersion: aaestro/v1
kind: Channel
metadata: {name: ops, version: 0.1.0}
spec:
  platform: telegram
  secrets: {bot: OPS_BOT_TOKEN}
  bindings:
    - match: {chat: c1}
      target: {graph: triage, input_key: query}
  users: {allow: [u1]}
"""


def environ(tmp_path, **extra: str) -> dict[str, str]:
    return {
        "AAESTRO_CHANNEL_CONTROL_URL": "http://control",
        "AAESTRO_CHANNEL_TOKEN": TOKEN,
        "AAESTRO_CHANNEL_STORE": str(tmp_path / "channels.db"),
        "AAESTRO_REPO_ROOT": str(tmp_path),
        **extra,
    }


def repo(tmp_path, *files: tuple[str, str]):
    channels = tmp_path / "channels"
    channels.mkdir()
    for name, body in files:
        (channels / name).write_text(body)
    return tmp_path


def fake_adapters(seen: list[dict[str, str]]):
    def factory(channel, secrets):
        seen.append(dict(secrets))
        return FakeAdapter()

    return {"telegram": factory}


def test_channel_settings_reads_the_environment(tmp_path):
    env = environ(tmp_path, AAESTRO_REGISTRY_ROOT_CHANNELS="./chan")
    env["AAESTRO_CHANNEL_CONTROL_URL"] = " http://control \n"
    settings = channel_settings(env)

    assert settings.control_url == "http://control"
    assert settings.registry_roots == {"channels": "./chan"}
    assert TOKEN not in repr(settings)


@pytest.mark.parametrize(
    ("change", "keys"),
    [
        ({"AAESTRO_CHANNEL_TOKEN": ""}, ["AAESTRO_CHANNEL_TOKEN"]),
        ({"AAESTRO_CHANNEL_STORE": " "}, ["AAESTRO_CHANNEL_STORE"]),
        ({"AAESTRO_CHANNEL_TOKENS": "x"}, ["AAESTRO_CHANNEL_TOKENS"]),
        ({"AAESTRO_REGISTRY_ROOT_NOPE": "./x"}, ["AAESTRO_REGISTRY_ROOT_NOPE"]),
        (
            {"AAESTRO_CHANNEL_TELEGRAM_API_BASE": "fake-provider:8000"},
            ["AAESTRO_CHANNEL_TELEGRAM_API_BASE"],
        ),
        ({"AAESTRO_CHANNEL_TELEGRAM_API_BASE": "http://"}, ["AAESTRO_CHANNEL_TELEGRAM_API_BASE"]),
        (
            {"AAESTRO_CHANNEL_TELEGRAM_API_BASE": "http://bot test:8000"},
            ["AAESTRO_CHANNEL_TELEGRAM_API_BASE"],
        ),
    ],
)
def test_channel_settings_bad_environment_is_cfg_001(tmp_path, change, keys):
    with pytest.raises(AaestroError) as caught:
        channel_settings({**environ(tmp_path), **change})

    assert caught.value.code == ErrorCode.CFG_001
    assert caught.value.details == {"settings": keys}
    assert TOKEN not in str(caught.value)


def test_build_assembles_one_gateway_per_channel_with_resolved_secrets(tmp_path):
    env = environ(repo(tmp_path, ("ops.yaml", CHANNEL_YAML)), OPS_BOT_TOKEN=BOT_SECRET)
    seen: list[dict[str, str]] = []

    gateways, store, control = build(
        channel_settings(env), env, metrics=Metrics(), adapters=fake_adapters(seen)
    )

    assert len(gateways) == 1
    assert seen == [{"bot": BOT_SECRET}]
    assert isinstance(store, ChannelStore) and isinstance(control, ControlClient)


@pytest.mark.parametrize(
    ("value", "expected"),
    [(None, None), (" ", None), (" http://bot.test:8000 ", "http://bot.test:8000")],
)
def test_channel_settings_telegram_api_base_is_optional(tmp_path, value, expected):
    env = environ(tmp_path)
    if value is not None:
        env["AAESTRO_CHANNEL_TELEGRAM_API_BASE"] = value

    assert channel_settings(env).telegram_api_base == expected


async def test_build_passes_the_telegram_api_base_to_the_default_adapter(tmp_path):
    env = environ(
        repo(tmp_path, ("ops.yaml", CHANNEL_YAML)),
        OPS_BOT_TOKEN=BOT_SECRET,
        AAESTRO_CHANNEL_TELEGRAM_API_BASE="http://bot.test:8000",
    )

    gateways, store, control = build(channel_settings(env), env, metrics=Metrics())
    adapter = gateways[0]._adapter
    try:
        assert isinstance(adapter, TelegramAdapter)
        assert adapter._prefix.startswith("http://bot.test:8000/bot")
    finally:
        await adapter.close()
        await control.aclose()
        await store.close()


async def test_build_leaves_an_injected_adapter_factory_alone_with_an_api_base(tmp_path):
    env = environ(
        repo(tmp_path, ("ops.yaml", CHANNEL_YAML)),
        OPS_BOT_TOKEN=BOT_SECRET,
        AAESTRO_CHANNEL_TELEGRAM_API_BASE="http://bot.test:8000",
    )
    seen: list[dict[str, str]] = []

    gateways, store, control = build(
        channel_settings(env), env, metrics=Metrics(), adapters=fake_adapters(seen)
    )
    await control.aclose()
    await store.close()

    assert len(gateways) == 1
    assert seen == [{"bot": BOT_SECRET}]


@pytest.mark.parametrize("value", [None, "  "])
def test_build_missing_credential_is_cfg_002_with_names_only(tmp_path, value):
    env = environ(repo(tmp_path, ("ops.yaml", CHANNEL_YAML)))
    if value is not None:
        env["OPS_BOT_TOKEN"] = value

    with pytest.raises(AaestroError) as caught:
        build(channel_settings(env), env, metrics=Metrics(), adapters=fake_adapters([]))

    assert caught.value.code == ErrorCode.CFG_002
    assert caught.value.details == {"channel": "ops", "settings": ["OPS_BOT_TOKEN"]}


def test_build_platform_without_adapter_is_cfg_001(tmp_path):
    env = environ(repo(tmp_path, ("ops.yaml", CHANNEL_YAML)), OPS_BOT_TOKEN=BOT_SECRET)

    with pytest.raises(AaestroError) as caught:
        build(channel_settings(env), env, metrics=Metrics(), adapters={})

    assert caught.value.code == ErrorCode.CFG_001
    assert caught.value.message == "platform adapter not available"
    assert BOT_SECRET not in repr(caught.value.details)


def test_build_no_channel_is_cfg_001(tmp_path):
    env = environ(repo(tmp_path))

    with pytest.raises(AaestroError) as caught:
        build(channel_settings(env), env, metrics=Metrics(), adapters=fake_adapters([]))

    assert caught.value.code == ErrorCode.CFG_001
    assert caught.value.message == "no channel is declared"


def test_build_unreadable_declaration_is_cfg_001_with_paths_only(tmp_path):
    env = environ(repo(tmp_path, ("ops.yaml", CHANNEL_YAML), ("bad.yaml", "kind: [")))

    with pytest.raises(AaestroError) as caught:
        build(channel_settings(env), env, metrics=Metrics(), adapters=fake_adapters([]))

    assert caught.value.code == ErrorCode.CFG_001
    assert list(caught.value.details) == ["problems"]
    assert len(caught.value.details["problems"]) == 1


class Dying:
    def _error(self) -> AaestroError:
        return AaestroError(category=ErrorCategory.STORAGE, code=ErrorCode.STOR_003,
                            message="store down")  # fmt: skip

    async def run(self) -> None:
        raise self._error()


class Waiting:
    def __init__(self) -> None:
        self.started = False

    async def run(self) -> None:
        self.started = True
        await asyncio.Event().wait()


def parts(tmp_path) -> tuple[ChannelStore, ControlClient]:
    store = ChannelStore(tmp_path / "channels.db")
    control = ControlClient(
        "http://control", TOKEN, transport=httpx.MockTransport(lambda r: httpx.Response(200))
    )
    return store, control


async def test_serve_one_dying_gateway_stops_all_and_cleans_up(tmp_path):
    store, control = parts(tmp_path)
    await store.pending("ops")  # 연결을 연다 — 닫혔는지 보려고
    other = Waiting()

    with pytest.raises(BaseExceptionGroup) as caught:
        await serve([other, Dying()], store, control)  # type: ignore[list-item]

    assert caught.value.exceptions[0].code == ErrorCode.STOR_003
    assert control._client.is_closed
    assert store._conn is None


async def test_serve_sigterm_stops_cleanly(tmp_path):
    store, control = parts(tmp_path)
    await store.pending("ops")
    gateway = Waiting()
    task = asyncio.create_task(serve([gateway], store, control))  # type: ignore[list-item]
    await until(lambda: gateway.started)

    signal.raise_signal(signal.SIGTERM)
    await asyncio.wait_for(task, timeout=5)

    assert control._client.is_closed
    assert store._conn is None


def test_main_failed_serve_logs_critical_and_exits_1(monkeypatch):
    import aaestro.channels.__main__ as entry
    import aaestro.observability.logging as logging_module

    async def dying_serve(*parts) -> None:
        raise ExceptionGroup("gateways", [Dying()._error()])

    monkeypatch.setattr(logging_module, "configure", lambda **_: None)
    monkeypatch.setattr(entry, "channel_settings", lambda env: object())
    monkeypatch.setattr(entry, "metrics_port_from_env", lambda key: 0)
    monkeypatch.setattr(entry, "build", lambda settings, env, *, metrics: ("g", "s", "c"))
    monkeypatch.setattr(entry, "start_metrics_server", lambda port, *, registry: None)
    monkeypatch.setattr(entry, "serve", dying_serve)

    with capture_logs() as logs, pytest.raises(SystemExit) as caught:
        entry.main()

    assert caught.value.code == 1
    (critical,) = [e for e in logs if e["log_level"] == "critical"]
    assert critical["event"] == "channel gateway stopped on failure"
    assert critical["error_code"] == ErrorCode.STOR_003
    assert critical["cause"] == "AaestroError"


def test_adapters_table_covers_every_declared_platform():
    from typing import get_args

    from aaestro.channels.platforms import ADAPTERS
    from aaestro.core.channel import ChannelSpec

    assert set(ADAPTERS) == set(get_args(ChannelSpec.model_fields["platform"].annotation))
