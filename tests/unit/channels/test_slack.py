"""Slack Socket Mode adapter — a local WebSocket server and a mock Web API, no real Slack.

#366.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
import pytest
from structlog.testing import capture_logs
from websockets.asyncio.server import ServerConnection, serve

from aaestro.channels.control_client import ControlClient
from aaestro.channels.gateway import Gateway
from aaestro.channels.platforms import slack
from aaestro.channels.platforms.base import Button, OutboundMessage
from aaestro.channels.platforms.slack import (
    MAX_IDLE_RECONNECTS,
    RECONNECT_PAUSE_S,
    SlackAdapter,
    slack_adapter,
)
from aaestro.channels.store import ChannelStore
from aaestro.core.channel import ChannelManifest
from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.observability.metrics import Metrics
from tests.fixtures.waiting import spin, until
from tests.unit.channels.test_gateway import ControlPlane, inbox_has, no_sleep, running
from tests.unit.channels.test_rating import RUN, accepted, rate_then_comment

APP_TOKEN = "xapp-1-app-secret"  # noqa: S105 — 테스트 값
BOT_TOKEN = "xoxb-bot-secret"  # noqa: S105 — 테스트 값
API = "http://slack.test/api"
CLOSE = object()
"""스크립트 끝의 이 표식 — 프레임을 다 보낸 뒤 서버가 연결을 닫는다."""


class SocketServer:
    """Socket Mode stand-in — one scripted frame list per connection, records acks."""

    def __init__(self) -> None:
        self.scripts: list[list[Any]] = []
        self.default: list[Any] = []
        self.acks: list[str] = []
        self.connections = 0
        self.url = ""
        self.on_ack: Any = None

    async def handler(self, ws: ServerConnection) -> None:
        self.connections += 1
        script = self.scripts.pop(0) if self.scripts else self.default
        for frame in script:
            if frame is CLOSE:
                await ws.close()
                return
            await ws.send(frame if isinstance(frame, (str, bytes)) else json.dumps(frame))
        async for raw in ws:
            envelope_id = json.loads(raw)["envelope_id"]
            if self.on_ack is not None:
                self.on_ack(envelope_id)
            self.acks.append(envelope_id)


class WebApi:
    """Mock Slack Web API — records requests, scripted ``apps.connections.open`` answers."""

    def __init__(self, server: SocketServer) -> None:
        self.server = server
        self.requests: list[httpx.Request] = []
        self.opens: list[httpx.Response] = []
        self.posts: list[httpx.Response] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.path.endswith("/apps.connections.open"):
            if self.opens:
                return self.opens.pop(0)
            return httpx.Response(200, json={"ok": True, "url": self.server.url})
        if self.posts:
            return self.posts.pop(0)
        return httpx.Response(200, json={"ok": True, "ts": "99.1"})

    def posted(self) -> list[httpx.Request]:
        return [r for r in self.requests if r.url.path.endswith("/chat.postMessage")]


def event(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "type": "message", "channel": "C1", "user": "U1", "text": "hello there",
        "ts": "1.1", "channel_type": "channel",
    }  # fmt: skip
    return {k: v for k, v in (base | overrides).items() if v is not None}


def envelope(
    envelope_id: str, body: dict[str, object] | None = None, *, kind: str = "events_api"
) -> dict[str, object]:
    payload = {"type": "event_callback", "team_id": "T1", "event": body or event()}
    return {"envelope_id": envelope_id, "type": kind, "payload": payload}


@pytest.fixture
async def server():
    socket = SocketServer()
    async with serve(socket.handler, "127.0.0.1", 0) as running_server:
        port = next(iter(running_server.sockets)).getsockname()[1]
        socket.url = f"ws://127.0.0.1:{port}/link"
        yield socket


@pytest.fixture
def api(server):
    return WebApi(server)


def make_adapter(api: WebApi, **options: Any) -> SlackAdapter:
    return SlackAdapter(
        APP_TOKEN, BOT_TOKEN, transport=httpx.MockTransport(api), api_base=API,
        insecure_ws=True, **({"sleep": no_sleep} | options),
    )  # fmt: skip


@pytest.fixture
async def adapter(api):
    adapter = make_adapter(api)
    yield adapter
    await adapter.close()


def leaks(err: BaseException, *secrets: str) -> list[str]:
    """에러 · 원인 체인 · details · repr 에 비밀이 실렸는지 — 실린 것만 돌려준다."""
    text = ""
    current: BaseException | None = err
    while current is not None:
        text += repr(current) + str(current)
        if isinstance(current, AaestroError):
            text += json.dumps(current.details, default=str) + current.message
        # 로그 · traceback 이 따라가는 사슬 — `from None` 이 끊은 문맥은 출력되지 않는다
        hidden = current.__suppress_context__
        current = current.__cause__ or (None if hidden else current.__context__)
    return [s for s in secrets if s in text]


# 1. 매핑


async def test_receive_channel_thread_message_maps_to_inbound(server, adapter):
    server.scripts.append([{"type": "hello"}, envelope("e1", event(thread_ts="0.5"))])
    await adapter.connect()

    message = await adapter.receive()

    assert message.platform == "slack"
    assert message.delivery_key == "T1:C1:1.1"
    assert message.session_key == "C1:0.5"
    assert (message.chat, message.user, message.text) == ("C1", "U1", "hello there")
    assert message.reply_to == "0.5"
    assert message.is_direct is False


async def test_receive_direct_message_without_thread_replies_at_top_level(server, adapter):
    body = event(channel="D9", channel_type="im", ts="7.7", thread_ts=123)
    server.scripts.append([envelope("e1", body)])
    await adapter.connect()

    message = await adapter.receive()

    assert message.is_direct is True
    # thread 밖의 DM 은 대화 전체가 세션이다 (#1166)
    assert message.session_key == "D9"
    # 대화 전체가 세션이라 그 메시지의 thread 가 아니라 최상위로 답한다
    assert message.reply_to == ""


async def test_receive_direct_thread_message_is_its_own_session(server, adapter):
    body = event(channel="D9", channel_type="im", ts="7.8", thread_ts="7.7")
    server.scripts.append([envelope("e1", body)])
    await adapter.connect()

    assert (await adapter.receive()).session_key == "D9:7.7"


async def test_receive_channel_top_level_message_roots_its_own_session(server, adapter):
    server.scripts.append([envelope("e1", event(ts="3.3")), envelope("e2", event(ts="4.4"))])
    await adapter.connect()

    first, second = await adapter.receive(), await adapter.receive()

    assert (first.session_key, second.session_key) == ("C1:3.3", "C1:4.4")


@pytest.mark.parametrize(
    ("overrides", "replied_to"),
    [
        ({}, None),
        ({"ts": "1.1", "thread_ts": "1.1"}, None),  # thread 뿌리 자신
        ({"thread_ts": "0.5"}, "0.5"),
        ({"channel": "D9", "channel_type": "im", "thread_ts": "0.5"}, "0.5"),
        ({"thread_ts": 5}, None),
    ],
    ids=["top-level", "root", "thread-reply", "dm-thread-reply", "malformed"],
)
async def test_receive_reply_names_the_thread_root(server, adapter, overrides, replied_to):
    server.scripts.append([envelope("e1", event(**overrides))])
    await adapter.connect()

    assert (await adapter.receive()).replied_to == replied_to


async def test_receive_press_in_a_thread_is_not_a_reply(server, adapter):
    server.scripts.append([press(message={"ts": "5.5", "thread_ts": "0.5"})])
    await adapter.connect()

    message = await adapter.receive()

    assert message.reply_to == "0.5" and message.replied_to is None


# 2. 확인 시점


async def test_receive_acks_previous_envelope_only_on_next_receive(server, adapter):
    server.scripts.append([envelope("e1"), envelope("e2", event(ts="2.2"))])
    await adapter.connect()

    await adapter.receive()
    await spin(20)
    assert server.acks == []

    await adapter.receive()
    await until(lambda: server.acks == ["e1"])


async def test_close_does_not_ack_last_envelope(server, adapter):
    server.scripts.append([envelope("e1")])
    await adapter.connect()
    await adapter.receive()

    await adapter.close()
    await until(lambda: server.connections == 1)
    await spin(20)

    assert server.acks == []


# 3. 건너뛰는 봉투


async def test_receive_skips_and_acks_non_messages_then_returns_human_message(server, adapter):
    server.scripts.append([
        envelope("e1", kind="interactive"),
        envelope("e2", event(subtype="message_changed")),
        envelope("e3", event(user=None)),
        envelope("e4", event(text={"not": "text"})),
        envelope("e5", event(text="")),
        "{broken json",
        envelope("e6", event(ts="6.6")),
    ])  # fmt: skip
    await adapter.connect()

    message = await adapter.receive()

    assert message.delivery_key == "T1:C1:6.6"
    await until(lambda: server.acks == ["e1", "e2", "e3", "e4", "e5"])


# 4. 재전달


async def test_redelivered_event_keeps_delivery_key_under_new_envelope(server, adapter):
    server.scripts.append([envelope("e1"), envelope("e1-retry")])
    await adapter.connect()

    first = await adapter.receive()
    second = await adapter.receive()

    assert first.delivery_key == second.delivery_key == "T1:C1:1.1"


# 5. 재연결


async def test_receive_reconnects_on_refresh_requested_disconnect(server, adapter, api):
    server.scripts += [[{"type": "disconnect", "reason": "refresh_requested"}], [envelope("e1")]]
    await adapter.connect()

    message = await adapter.receive()

    assert message.delivery_key == "T1:C1:1.1"
    assert server.connections == 2
    assert len([r for r in api.requests if r.url.path.endswith("connections.open")]) == 2


async def test_receive_reconnects_when_server_drops_connection(server, adapter):
    server.scripts += [[CLOSE], [envelope("e1")]]
    await adapter.connect()

    message = await adapter.receive()

    assert message.delivery_key == "T1:C1:1.1"
    assert server.connections == 2


async def test_receive_link_disabled_raises_cfg_002(server, adapter):
    server.scripts.append([{"type": "disconnect", "reason": "link_disabled"}])
    await adapter.connect()

    with pytest.raises(AaestroError) as caught:
        await adapter.receive()

    assert caught.value.code == ErrorCode.CFG_002
    assert caught.value.retryable is False


async def test_receive_reconnect_exhausted_raises_last_network_error(server, adapter, api):
    server.scripts.append([CLOSE])
    await adapter.connect()
    api.opens += [httpx.Response(200, json={"ok": False, "error": "internal_error"})] * 3

    with pytest.raises(AaestroError) as caught:
        await adapter.receive()

    assert caught.value.code == ErrorCode.NET_001
    assert caught.value.retryable is True
    assert api.opens == []


# 6. connect 실패


async def test_connect_invalid_auth_raises_cfg_002_without_token(api):
    api.opens.append(httpx.Response(200, json={"ok": False, "error": "invalid_auth"}))
    adapter = make_adapter(api)

    with pytest.raises(AaestroError) as caught:
        await adapter.connect()
    await adapter.close()

    assert caught.value.code == ErrorCode.CFG_002
    assert caught.value.retryable is False
    assert caught.value.details == {"slack_error": "invalid_auth"}
    assert leaks(caught.value, APP_TOKEN, BOT_TOKEN) == []
    assert APP_TOKEN not in repr(adapter) and BOT_TOKEN not in repr(adapter)


async def test_connect_network_failure_raises_net_001_without_url(server):
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"cannot reach {request.url} with {APP_TOKEN}", request=request)

    adapter = SlackAdapter(
        APP_TOKEN, BOT_TOKEN, transport=httpx.MockTransport(refuse), api_base=API
    )

    with pytest.raises(AaestroError) as caught:
        await adapter.connect()
    await adapter.close()

    assert caught.value.code == ErrorCode.NET_001
    assert caught.value.retryable is True
    assert leaks(caught.value, APP_TOKEN, "slack.test") == []


async def test_connect_plain_ws_url_refused_in_production(server, api):
    adapter = SlackAdapter(APP_TOKEN, BOT_TOKEN, transport=httpx.MockTransport(api), api_base=API)

    with pytest.raises(AaestroError) as caught:
        await adapter.connect()
    await adapter.close()

    assert caught.value.code == ErrorCode.NET_001
    assert server.connections == 0
    assert leaks(caught.value, server.url) == []


async def test_connect_socket_failure_hides_ticket_url(api):
    api.opens.append(httpx.Response(200, json={"ok": True, "url": "ws://127.0.0.1:1/ticket-xyz"}))
    adapter = make_adapter(api)

    with pytest.raises(AaestroError) as caught:
        await adapter.connect()
    await adapter.close()

    assert caught.value.code == ErrorCode.NET_001
    assert leaks(caught.value, "ticket-xyz") == []


# 7. send


async def test_send_posts_escaped_plain_text_in_thread_with_bot_token(api, adapter):
    ts = await adapter.send(OutboundMessage(chat="C1", reply_to="1.1", text="<@U1> & <b>"))

    assert ts == "99.1"
    (post,) = api.posted()
    assert post.headers["authorization"] == f"Bearer {BOT_TOKEN}"
    assert json.loads(post.content) == {
        "channel": "C1", "text": "&lt;@U1&gt; &amp; &lt;b&gt;", "thread_ts": "1.1",
        "mrkdwn": False, "parse": "none",
    }  # fmt: skip


async def test_send_without_reply_to_omits_thread_and_truncates(api, adapter):
    await adapter.send(OutboundMessage(chat="C1", reply_to=None, text="a" * 3998 + "&&"))

    body = json.loads(api.posted()[0].content)
    assert "thread_ts" not in body
    assert body["text"] == "a" * 3998  # 반쪽 '&amp;' 를 남기지 않는다


async def test_send_empty_reply_to_posts_at_top_level(api, adapter):
    await adapter.send(OutboundMessage(chat="D9", reply_to="", text="hi"))

    assert "thread_ts" not in json.loads(api.posted()[0].content)


async def test_receive_press_in_direct_top_level_replies_at_top_level(server, adapter):
    server.scripts.append([press(channel={"id": "D9"}, message={"ts": "5.5"})])
    await adapter.connect()

    message = await adapter.receive()

    assert (message.is_direct, message.session_key, message.reply_to) == (True, "D9", "")


async def test_send_slack_error_raises_without_body_or_token(api, adapter):
    api.posts.append(httpx.Response(200, json={"ok": False, "error": "channel_not_found"}))

    with pytest.raises(AaestroError) as caught:
        await adapter.send(OutboundMessage(chat="C1", reply_to=None, text="secret reply"))

    assert caught.value.code == ErrorCode.NET_001
    assert caught.value.retryable is False  # 전송의 거절은 영구다
    assert leaks(caught.value, "secret reply", BOT_TOKEN, "channel_not_found") == []
    assert len(api.posted()) == 1  # 재시도하지 않는다


async def test_send_rate_limited_raises_rate_limit_category(api, adapter):
    api.posts.append(httpx.Response(429, headers={"retry-after": "3"}, json={"ok": False}))

    with pytest.raises(AaestroError) as caught:
        await adapter.send(OutboundMessage(chat="C1", reply_to=None, text="secret reply"))

    assert caught.value.category is ErrorCategory.RATE_LIMIT
    assert caught.value.code == ErrorCode.CHAN_002
    assert caught.value.retryable is True
    assert leaks(caught.value, "secret reply", BOT_TOKEN) == []


# 8. close · 취소


async def test_close_is_idempotent(server, adapter):
    server.scripts.append([])
    await adapter.connect()

    await adapter.close()
    await adapter.close()


async def test_cancel_receive_then_close_cleanly(server, adapter):
    server.scripts.append([])
    await adapter.connect()
    task = asyncio.create_task(adapter.receive())
    await spin(20)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await adapter.close()


# 9. 토큰


async def test_tokens_are_not_swapped(server, api, adapter):
    server.scripts.append([])
    await adapter.connect()
    await adapter.send(OutboundMessage(chat="C1", reply_to=None, text="hi"))

    opened, posted = api.requests
    assert opened.url.path == "/api/apps.connections.open"
    assert opened.headers["authorization"] == f"Bearer {APP_TOKEN}"
    assert posted.headers["authorization"] == f"Bearer {BOT_TOKEN}"


def slack_manifest() -> ChannelManifest:
    return ChannelManifest.model_validate(
        {
            "apiVersion": "aaestro/v1",
            "kind": "Channel",
            "metadata": {"name": "ops", "version": "0.1.0"},
            "spec": {
                "platform": "slack",
                "secrets": {"bot": "OPS_BOT_TOKEN", "app": "OPS_APP_TOKEN"},
                "bindings": [{"match": {"chat": "C1"},
                              "target": {"graph": "triage", "input_key": "query"}}],
                "users": {"allow": ["U1"]},
            },
        }
    )  # fmt: skip


async def test_slack_adapter_factory_reads_app_and_bot(api, server):
    server.scripts.append([])
    adapter = slack_adapter(
        slack_manifest(), {"app": APP_TOKEN, "bot": BOT_TOKEN},
        transport=httpx.MockTransport(api), api_base=API, insecure_ws=True,
    )  # fmt: skip
    await adapter.connect()
    await adapter.send(OutboundMessage(chat="C1", reply_to=None, text="hi"))
    await adapter.close()

    assert api.requests[0].headers["authorization"] == f"Bearer {APP_TOKEN}"
    assert api.requests[1].headers["authorization"] == f"Bearer {BOT_TOKEN}"


# 10. 게이트웨이 배선


async def test_gateway_records_inbox_before_slack_envelope_is_acked(tmp_path, server, api):
    store = ChannelStore(tmp_path / "channels.db")
    plane = ControlPlane()
    control = ControlClient("http://control", "channel-token", transport=httpx.MockTransport(plane))
    adapter = make_adapter(api)
    seen_at_ack: list[bool] = []
    server.on_ack = lambda _: seen_at_ack.append(inbox_has(store, "T1:C1:1.1"))
    server.scripts.append([envelope("e1")])
    gateway = Gateway(slack_manifest(), adapter, store, control, Metrics(), sleep=no_sleep)
    try:
        async with running(gateway):
            await until(lambda: server.acks == ["e1"])
            await until(lambda: bool(plane.posted()))
    finally:
        await adapter.close()
        await control.aclose()
        await store.close()

    (post,) = plane.posted()
    assert json.loads(post.content)["text"] == "hello there"
    assert seen_at_ack == [True]


# qa 1회차 — 재연결 · 닫힌 뒤 · 봇 · 프레임 형태


def opens(api: WebApi) -> int:
    return len([r for r in api.requests if r.url.path.endswith("/apps.connections.open")])


class Sleeps:
    """재연결 대기 기록 — 참으로 평가된다 (``sleep or asyncio.sleep`` 이 실제로 자지 않게)."""

    def __init__(self) -> None:
        self.delays: list[float] = []

    async def __call__(self, delay: float) -> None:
        self.delays.append(delay)
        await asyncio.sleep(0)  # 실제 대기처럼 양보한다 — 끝나지 않는 루프도 취소 · 마감이 닿게


class HeldSleep:
    """재연결 대기에 들어오면 알리고, 풀어 주지 않는 한 계속 기다리는 대역."""

    def __init__(self) -> None:
        self.entered = asyncio.Event()
        self._release = asyncio.Event()

    async def __call__(self, delay: float) -> None:
        self.entered.set()
        await self._release.wait()


DISCONNECT = {"type": "disconnect", "reason": "refresh_requested"}


async def test_receive_server_dropping_every_connection_is_bounded(server, api):
    server.default = [DISCONNECT]
    sleeps = Sleeps()
    adapter = make_adapter(api, sleep=sleeps)
    await adapter.connect()

    with pytest.raises(AaestroError) as caught:
        # 상한이 없으면 재연결이 끝나지 않는다 — 멈춤 대신 TimeoutError 실패로 드러나게
        await asyncio.wait_for(adapter.receive(), timeout=5)
    await adapter.close()

    assert caught.value.code == ErrorCode.NET_001
    assert caught.value.retryable is True
    assert caught.value.message == "slack socket keeps dropping"
    assert opens(api) == 1 + MAX_IDLE_RECONNECTS
    assert sleeps.delays == [RECONNECT_PAUSE_S] * MAX_IDLE_RECONNECTS


async def test_receive_envelope_resets_idle_reconnect_count(server, api):
    server.scripts += [[DISCONNECT]] * (MAX_IDLE_RECONNECTS - 1) + [[envelope("e1"), DISCONNECT]]
    server.default = [DISCONNECT]
    adapter = make_adapter(api, sleep=Sleeps())
    await adapter.connect()

    message = await adapter.receive()
    with pytest.raises(AaestroError):
        await asyncio.wait_for(adapter.receive(), timeout=5)  # 상한이 없으면 실패로 드러나게
    await adapter.close()

    assert message.delivery_key == "T1:C1:1.1"
    assert server.connections == 2 * MAX_IDLE_RECONNECTS


async def test_receive_after_close_raises_without_opening(server, api, adapter):
    server.scripts.append([])
    await adapter.connect()
    await adapter.close()

    with pytest.raises(RuntimeError, match="closed"):
        await adapter.receive()

    assert opens(api) == 1


async def test_close_during_receive_does_not_reconnect(server, api, adapter):
    server.scripts.append([])
    await adapter.connect()
    task = asyncio.create_task(adapter.receive())
    await spin(20)

    await adapter.close()

    with pytest.raises(RuntimeError, match="closed"):
        await task
    assert opens(api) == 1
    assert server.connections == 1


async def test_receive_skips_and_acks_bot_messages(server, adapter):
    server.scripts.append([envelope("e1", event(bot_id="B1")), envelope("e2", event(ts="2.2"))])
    await adapter.connect()

    message = await adapter.receive()

    assert message.delivery_key == "T1:C1:2.2"
    await until(lambda: server.acks == ["e1"])


async def test_receive_skips_malformed_frames_without_acking(server, adapter):
    server.scripts.append([
        b"\x00binary",
        "[1, 2]",
        "[" * 100_000 + "]" * 100_000,
        {"type": "events_api", "payload": {}},
        envelope("e5"),
    ])  # fmt: skip
    await adapter.connect()

    message = await adapter.receive()

    assert message.delivery_key == "T1:C1:1.1"
    await spin(20)
    assert server.acks == []


async def test_receive_unknown_disconnect_reason_reconnects(server, adapter):
    server.scripts += [[{"type": "disconnect", "reason": "something_new"}], [envelope("e1")]]
    await adapter.connect()

    await adapter.receive()

    assert server.connections == 2


async def test_connect_socket_timeout_raises_net_002(api, monkeypatch):
    async def stalls(url: str) -> object:
        raise TimeoutError(url)

    monkeypatch.setattr(slack, "connect", stalls)
    adapter = make_adapter(api)

    with pytest.raises(AaestroError) as caught:
        await adapter.connect()
    await adapter.close()

    assert caught.value.code == ErrorCode.NET_002
    assert caught.value.category is ErrorCategory.TIMEOUT
    assert leaks(caught.value, api.server.url) == []


async def test_reconnect_rate_limited_raises_chan_002(server, api, adapter):
    server.scripts.append([DISCONNECT])
    await adapter.connect()
    api.opens.append(httpx.Response(429, json={"ok": False, "error": "ratelimited"}))

    with pytest.raises(AaestroError) as caught:
        await adapter.receive()

    assert caught.value.code == ErrorCode.CHAN_002
    assert opens(api) == 2


async def test_cancel_during_reconnect_pause_propagates_and_stops_opening(server, api):
    server.default = [DISCONNECT]
    held = HeldSleep()
    adapter = make_adapter(api, sleep=held)
    await adapter.connect()
    task = asyncio.create_task(adapter.receive())
    await asyncio.wait_for(held.entered.wait(), timeout=5)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await adapter.close()
    await spin(20)

    assert opens(api) == 1
    assert server.connections == 1


# 8. 버튼 (#1082)


def press(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "type": "block_actions", "user": {"id": "U1"}, "team": {"id": "T1"},
        "channel": {"id": "C1"}, "container": {"message_ts": "5.5"},
        "message": {"ts": "5.5", "thread_ts": "4.4"},
        "actions": [{"type": "button", "action_id": "b0", "value": "approve", "action_ts": "9.9"}],
    }  # fmt: skip
    return {"envelope_id": "p1", "type": "interactive", "payload": payload | overrides}


async def test_receive_interactive_press_maps_to_button_inbound_and_acks_next(server, adapter):
    server.scripts.append([press(), envelope("e2")])
    await adapter.connect()

    message = await adapter.receive()

    assert (message.button, message.text, message.user, message.chat) == ("approve", "", "U1", "C1")
    assert message.delivery_key == "T1:C1:5.5:9.9"
    assert message.reply_to == "4.4"
    await spin(20)
    assert server.acks == []
    await adapter.receive()
    await until(lambda: server.acks == ["p1"])


async def test_receive_interactive_malformed_press_is_skipped_and_acked(server, adapter):
    server.scripts.append([press(actions=[]), envelope("e2")])
    await adapter.connect()

    await adapter.receive()

    await until(lambda: server.acks == ["p1"])


async def test_send_buttons_posts_blocks_with_escaped_labels(api, adapter):
    buttons = (Button("<Yes> & go", "approve"), Button("No", "reject"))
    await adapter.send(OutboundMessage(chat="C1", reply_to=None, text="ok?", buttons=buttons))

    (post,) = api.posted()
    blocks = json.loads(post.content)["blocks"]
    assert blocks[0]["text"]["text"] == "ok?"
    assert [(e["text"]["text"], e["value"]) for e in blocks[1]["elements"]] == [
        ("&lt;Yes&gt; &amp; go", "approve"), ("No", "reject"),
    ]  # fmt: skip


@pytest.mark.parametrize(
    "button",
    [
        Button("", "v"),
        Button("x" * 65, "v"),
        Button("l", ""),
        Button("l", "é" * 33),
        Button("&" * 20, "v"),
    ],  # fmt: skip
)
async def test_send_buttons_over_limits_refused_before_post(api, adapter, button):
    with pytest.raises(AaestroError) as caught:
        await adapter.send(OutboundMessage(chat="C1", reply_to=None, text="t", buttons=(button,)))

    assert caught.value.code == ErrorCode.VAL_002
    assert api.posted() == []


async def test_press_from_user_outside_allow_list_is_denied_with_chan_001(tmp_path, server, api):
    # 게이트웨이의 기존 허용 목록 검사를 그대로 타는지 — 버튼 입력도 CHAN_001
    store = ChannelStore(tmp_path / "c.db")
    plane = ControlPlane()
    control = ControlClient("http://cp.test", "tok", transport=httpx.MockTransport(plane))
    gateway = Gateway(
        slack_manifest(), make_adapter(api), store, control, Metrics(), sleep=no_sleep
    )
    message, _ = slack._message(press(user={"id": "UX"}))
    try:
        with capture_logs() as logs:
            await gateway.handle(message)
    finally:
        await control.aclose()
        await store.close()

    assert any(log.get("error_code") == ErrorCode.CHAN_001 for log in logs)
    assert plane.requests == []


async def test_receive_press_with_null_team_uses_user_team_id(server, adapter):
    server.scripts.append([press(team=None, user={"id": "U1", "team_id": "TORG"})])
    await adapter.connect()

    message = await adapter.receive()

    assert message.button == "approve"
    assert message.delivery_key == "TORG:C1:5.5:9.9"


async def test_receive_press_with_null_team_and_no_user_team_still_arrives(server, adapter):
    server.scripts.append([press(team=None)])
    await adapter.connect()

    assert (await adapter.receive()).button == "approve"


async def test_receive_non_button_action_is_skipped_and_acked(server, adapter):
    overflow = [{"type": "overflow", "action_id": "o", "value": "x", "action_ts": "9.9"}]
    server.scripts.append([press(actions=overflow), envelope("e2")])
    await adapter.connect()

    await adapter.receive()

    await until(lambda: server.acks == ["p1"])


async def test_send_buttons_with_empty_text_omits_section(api, adapter):
    await adapter.send(
        OutboundMessage(chat="C1", reply_to=None, text="", buttons=(Button("Yes", "approve"),))
    )

    (post,) = api.posted()
    assert [block["type"] for block in json.loads(post.content)["blocks"]] == ["actions"]


async def test_gateway_drops_allowed_users_button_press_without_run_or_reply(tmp_path, server, api):
    store = ChannelStore(tmp_path / "c.db")
    plane = ControlPlane()
    control = ControlClient("http://cp.test", "tok", transport=httpx.MockTransport(plane))
    adapter = make_adapter(api)
    gateway = Gateway(slack_manifest(), adapter, store, control, Metrics(), sleep=no_sleep)
    message, _ = slack._message(press())
    try:
        assert await store.record("ops", message)
        await gateway.handle(message)
        store_pending = store.pending("ops")
        pending = await store_pending
    finally:
        await control.aclose()
        await store.close()

    assert plane.requests == []
    assert api.posted() == []
    assert pending == []


async def test_send_buttons_section_text_never_ends_in_half_an_entity(api, adapter):
    # '&' 가 3000 자 경계에 걸리면 '&amp;' 가 반쪽으로 잘리기 쉽다
    text = "a" * 2998 + "&&"
    await adapter.send(
        OutboundMessage(chat="C1", reply_to=None, text=text, buttons=(Button("Yes", "approve"),))
    )

    (post,) = api.posted()
    section = json.loads(post.content)["blocks"][0]["text"]["text"]
    assert len(section) <= 3000
    assert not (section.rfind("&") != -1 and ";" not in section[section.rfind("&") :])


@pytest.mark.parametrize(
    ("text", "lengths"),
    [
        ("a" * 3000, [3000]),
        ("a" * 3001, [3000, 1]),
        ("a" * 2998 + "&&", [2998, 10]),  # 엔티티가 경계에 걸리면 다음 section 으로 넘긴다
        ("a" * 2995 + "&&", [3000, 5]),
        ("a" * 5000, [3000, 1000]),  # 최상위 text 와 같은 4000자까지
    ],
)
async def test_send_buttons_splits_the_whole_body_into_sections(api, adapter, text, lengths):
    await adapter.send(
        OutboundMessage(chat="C1", reply_to=None, text=text, buttons=(Button("Yes", "approve"),))
    )

    (post,) = api.posted()
    body = json.loads(post.content)
    *sections, actions = body["blocks"]
    parts = [section["text"]["text"] for section in sections]
    assert [len(part) for part in parts] == lengths
    assert "".join(parts) == body["text"]
    assert {section["type"] for section in sections} == {"section"}
    assert actions["type"] == "actions"


async def test_rating_confirmation_is_top_level_so_its_thread_takes_the_comment(
    server, api, adapter, tmp_path
):
    action = {"type": "button", "value": f"rate-up:{RUN}", "action_ts": "9.9"}
    # "99.1" 은 WebApi 가 접수 회신에 준 ts — 사용자는 그 메시지의 thread 에 쓴다
    reply = event(ts="100.1", thread_ts="99.1", text="well sourced")
    server.scripts.append([press(actions=[action]), envelope("e2", reply)])
    await adapter.connect()

    plane = await rate_then_comment(adapter, slack_manifest(), "C1", "4.4", tmp_path)

    confirmation, answer = (json.loads(post.content) for post in api.posted())
    assert confirmation["text"] == accepted("up") and "thread_ts" not in confirmation
    assert answer["text"] == "Comment recorded." and answer["thread_ts"] == "99.1"
    assert [r.get("comment") for r in plane.rated()] == [None, "well sourced"]
    assert len(plane.requests) == 2  # 세션 호출이 없다
