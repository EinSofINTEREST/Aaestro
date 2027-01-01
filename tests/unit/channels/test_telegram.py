"""Telegram long polling adapter — getUpdates offset, mapping, errors, token secrecy.

#887. 실제 Telegram 은 부르지 않는다 — ``httpx.MockTransport`` 가 Bot API 를 흉내 낸다.
"""

from __future__ import annotations

import asyncio
import json
import logging

import httpx
import pytest
from structlog.testing import capture_logs

from aaestro.channels.control_client import ControlClient
from aaestro.channels.gateway import Gateway
from aaestro.channels.platforms.base import Button, InboundMessage, OutboundMessage
from aaestro.channels.platforms.telegram import (
    MAX_RETRY_AFTER_S,
    MAX_TEXT_UNITS,
    POLL_TIMEOUT_S,
    TelegramAdapter,
    telegram_adapter,
)
from aaestro.channels.store import ChannelStore
from aaestro.core.channel import ChannelManifest
from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.observability.metrics import Metrics
from tests.fixtures.waiting import until
from tests.unit.channels.test_gateway import ControlPlane, inbox_has, next_poll, running
from tests.unit.channels.test_rating import RUN, accepted, rate_then_comment

TOKEN = "123456:TESTTOKEN-MARKER"  # noqa: S105 — 테스트 값
MARKER = "TESTTOKEN-MARKER"


def ok(result: object) -> httpx.Response:
    return httpx.Response(200, json={"ok": True, "result": result})


def refused(status: int, **extra: object) -> httpx.Response:
    body = {"ok": False, "error_code": status, "description": f"refused for {TOKEN}", **extra}
    return httpx.Response(status, json=body)


def update(
    update_id: int = 1, *, chat_id: object = 10, chat_type: str = "private", user_id: object = 42,
    is_bot: object = False, text: object = "hi", message_id: object = None, **extra: object,
) -> dict[str, object]:  # fmt: skip
    message: dict[str, object] = {
        "message_id": update_id if message_id is None else message_id,
        "from": {"id": user_id, "is_bot": is_bot},
        "chat": {"id": chat_id, "type": chat_type},
        "text": text,
        **extra,
    }
    return {"update_id": update_id, "message": message}


class Bot:
    """Mock Bot API — records (method, body), scripted answers per method.

    getUpdates 는 ``batches`` 를 차례로 돌려준다. 다 쓴 뒤의 호출은 ``block`` 이면 막히고,
    아니면 실패한다 — 뜻밖의 재요청이 테스트를 멈추지 않고 실패로 드러나게.
    """

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, object] | None]] = []
        self.paths: list[str] = []
        self.urls: list[httpx.URL] = []
        self.batches: list[list[object]] = []
        self.scripted: dict[str, list[httpx.Response | Exception]] = {}
        self.block = False

    def bodies(self, method: str) -> list[dict[str, object] | None]:
        return [body for name, body in self.calls if name == method]

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        method = request.url.path.rsplit("/", 1)[-1]
        body = json.loads(request.content) if request.content else None
        self.calls.append((method, body))
        self.paths.append(request.url.path)
        self.urls.append(request.url)
        script = self.scripted.get(method)
        if script:
            answer = script.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer
        if method == "getMe":
            return ok({"id": 1, "is_bot": True})
        if method == "answerCallbackQuery":
            return ok(True)
        if method == "sendMessage":
            return ok({"message_id": 777})
        if self.batches:
            return ok(self.batches.pop(0))
        if not self.block:
            raise AssertionError("unexpected getUpdates")
        await asyncio.Event().wait()
        raise AssertionError("unreachable")


class Sleeps:
    """Recorded retry waits — 빈 list 는 거짓이라 ``sleep or asyncio.sleep`` 이 진짜로 자게 된다."""

    def __init__(self) -> None:
        self.delays: list[float] = []

    async def __call__(self, delay: float) -> None:
        self.delays.append(delay)


@pytest.fixture
def bot():
    return Bot()


@pytest.fixture
def sleeps():
    return Sleeps()


@pytest.fixture
async def adapter(bot, sleeps):
    adapter = TelegramAdapter(
        TOKEN, channel="ops", transport=httpx.MockTransport(bot), sleep=sleeps
    )
    yield adapter
    await adapter.close()


def assert_no_token(err: BaseException) -> None:
    """Nothing reachable from the error carries the token."""
    assert MARKER not in str(err) and MARKER not in repr(err)
    if isinstance(err, AaestroError):
        assert MARKER not in repr(err.details)
    assert err.__cause__ is None
    assert err.__context__ is None


# --- mapping ---------------------------------------------------------------------------------


async def test_receive_private_message_maps_to_direct_inbound(bot, adapter):
    bot.batches = [[update(7, chat_id=42, user_id=42, text="hello", message_id=5)]]

    message = await adapter.receive()

    assert message == InboundMessage(
        platform="telegram", delivery_key="42:5", session_key="42", chat="42", user="42",
        is_direct=True, text="hello", reply_to="5",
    )  # fmt: skip


async def test_receive_group_message_is_not_direct(bot, adapter):
    bot.batches = [[update(7, chat_id=-100123, chat_type="supergroup", message_id=9)]]

    message = await adapter.receive()

    assert (message.chat, message.session_key, message.is_direct, message.reply_to) == (
        "-100123", "-100123", False, "9",
    )  # fmt: skip


async def test_receive_topic_message_keys_session_and_anchor_by_thread(bot, adapter):
    bot.batches = [[update(7, chat_id=-100123, chat_type="supergroup", message_id=9,
                           message_thread_id=3, is_topic_message=True)]]  # fmt: skip

    message = await adapter.receive()

    assert (message.session_key, message.reply_to) == ("-100123:3", "3:9")


async def test_receive_thread_id_without_topic_flag_is_plain_chat(bot, adapter):
    bot.batches = [[update(7, chat_id=-1, chat_type="group", message_id=9, message_thread_id=3)]]

    message = await adapter.receive()

    assert (message.session_key, message.reply_to) == ("-1", "9")


async def test_receive_consecutive_chat_messages_share_the_chat_session(bot, adapter):
    """thread 없는 대화는 대화 전체가 세션이다 (#1166) — 메시지마다 키가 갈리지 않는다."""
    bot.batches = [[update(7, chat_id=-5, chat_type="group", message_id=1),
                    update(8, chat_id=-5, chat_type="group", message_id=2)]]  # fmt: skip

    first, second = await adapter.receive(), await adapter.receive()

    assert first.delivery_key != second.delivery_key
    assert first.session_key == second.session_key == "-5"


async def test_receive_topics_are_separate_sessions(bot, adapter):
    bot.batches = [[update(7, chat_id=-5, chat_type="supergroup", message_id=1,
                           message_thread_id=3, is_topic_message=True),
                    update(8, chat_id=-5, chat_type="supergroup", message_id=2,
                           message_thread_id=4, is_topic_message=True),
                    update(9, chat_id=-5, chat_type="supergroup", message_id=5,
                           message_thread_id=3, is_topic_message=True)]]  # fmt: skip

    keys = [(await adapter.receive()).session_key for _ in range(3)]

    assert keys == ["-5:3", "-5:4", "-5:3"]


@pytest.mark.parametrize(
    ("extra", "replied_to"),
    [
        ({}, None),
        ({"reply_to_message": {"message_id": 777}}, "777"),
        (
            {
                "reply_to_message": {"message_id": 777},
                "message_thread_id": 3,
                "is_topic_message": True,
            },
            "777",
        ),
        ({"reply_to_message": {"message_id": "777"}}, None),
        ({"reply_to_message": {"message_id": True}}, None),
        ({"reply_to_message": 777}, None),
    ],
    ids=["none", "reply", "topic-reply", "string-id", "bool-id", "not-an-object"],
)
async def test_receive_reply_names_the_message_as_send_does(bot, adapter, extra, replied_to):
    bot.batches = [[update(7, message_id=9, **extra)]]

    assert (await adapter.receive()).replied_to == replied_to


# --- offset / acknowledgement ------------------------------------------------------------------


async def test_receive_batch_polls_once_then_acknowledges_with_next_offset(bot, adapter):
    bot.batches = [[update(10), update(11), update(12)], [update(13)]]

    keys = [(await adapter.receive()).delivery_key for _ in range(3)]
    assert keys == ["10:10", "10:11", "10:12"]
    assert len(bot.bodies("getUpdates")) == 1

    assert (await adapter.receive()).delivery_key == "10:13"

    first, second = bot.bodies("getUpdates")
    assert first == {"timeout": POLL_TIMEOUT_S, "allowed_updates": ["message", "callback_query"]}
    assert second == {
        "timeout": POLL_TIMEOUT_S,
        "allowed_updates": ["message", "callback_query"],
        "offset": 13,
    }


async def test_close_mid_batch_does_not_acknowledge(bot, adapter):
    bot.batches = [[update(10), update(11), update(12)]]

    await adapter.receive()
    await adapter.receive()
    await adapter.close()
    await adapter.close()

    assert [name for name, _ in bot.calls] == ["getUpdates"]


async def test_receive_empty_poll_polls_again(bot, adapter):
    bot.batches = [[], [update(4)]]

    assert (await adapter.receive()).delivery_key == "10:4"
    assert len(bot.bodies("getUpdates")) == 2


@pytest.mark.parametrize(
    ("skipped", "reason"),
    [
        ({"update_id": 7, "edited_message": update()["message"]}, "not_a_message"),
        ({"update_id": 7, "message": {"message_id": 5, "chat": {"id": 1}, "text": "x"}},
         "no_sender"),
        (update(7, is_bot=True), "from_bot"),
        (update(7, is_bot=None), "from_bot"),
        (update(7, text=None), "no_text"),
        (update(7, text=""), "no_text"),
        (update(7, text=["x"]), "no_text"),
        (update(7, chat_id="10"), "malformed_ids"),
        (update(7, user_id=True), "malformed_ids"),
        (update(7, message_id=5.0), "malformed_ids"),
    ],
)  # fmt: skip
async def test_receive_skips_update_and_still_acknowledges_it(bot, adapter, skipped, reason):
    bot.batches = [[skipped], [update(8)]]

    with capture_logs() as logs:
        message = await adapter.receive()

    assert message.delivery_key == "10:8"
    assert bot.bodies("getUpdates")[1]["offset"] == 8
    skips = [entry for entry in logs if entry["event"] == "telegram update skipped"]
    assert [(entry["reason"], entry["log_level"]) for entry in skips] == [(reason, "debug")]
    assert set(skips[0]) == {"event", "reason", "log_level", "platform", "channel"}
    assert skips[0]["channel"] == "ops"


async def test_receive_update_without_integer_id_beside_valid_one_is_skipped(bot, adapter):
    bot.batches = [[{"update_id": True, "message": update()["message"]}, update(8)], [update(9)]]

    assert (await adapter.receive()).delivery_key == "10:8"
    assert (await adapter.receive()).delivery_key == "10:9"
    assert bot.bodies("getUpdates")[1]["offset"] == 9


async def test_receive_batch_without_any_integer_id_fails_instead_of_spinning(bot, adapter):
    bot.batches = [[{"update_id": "7", "message": update()["message"]}]]

    with pytest.raises(AaestroError) as caught:
        await adapter.receive()

    assert (caught.value.code, caught.value.retryable) == (ErrorCode.VAL_002, False)
    assert len(bot.bodies("getUpdates")) == 1


async def test_delivery_key_is_chat_and_message_not_update_id(bot, adapter):
    # update_id 는 일주일 넘게 조용하면 무작위로 다시 시작한다 — 키가 그것에 기대지 않는다
    bot.batches = [
        [update(7, chat_id=42, message_id=5)],
        [update(900, chat_id=42, message_id=5)],
        [update(7, chat_id=42, message_id=6), update(8, chat_id=43, message_id=5)],
    ]

    keys = [(await adapter.receive()).delivery_key for _ in range(4)]

    assert keys == ["42:5", "42:5", "42:6", "43:5"]


# --- connect / receive errors ------------------------------------------------------------------


async def test_connect_calls_get_me_once(bot, adapter):
    await adapter.connect()

    assert bot.paths == [f"/bot{TOKEN}/getMe"]


@pytest.mark.parametrize("status", [401, 404])
async def test_connect_rejected_token_raises_cfg_002(bot, adapter, status):
    bot.scripted["getMe"] = [refused(status)]

    with pytest.raises(AaestroError) as caught:
        await adapter.connect()

    assert (caught.value.code, caught.value.retryable) == (ErrorCode.CFG_002, False)
    assert_no_token(caught.value)


async def test_connect_error_code_in_body_wins_over_status(bot, adapter):
    bot.scripted["getMe"] = [httpx.Response(400, json={"ok": False, "error_code": 401})]

    with pytest.raises(AaestroError) as caught:
        await adapter.connect()

    assert caught.value.code is ErrorCode.CFG_002


@pytest.mark.parametrize(
    ("failure", "code", "category"),
    [
        (httpx.ConnectError(f"cannot reach https://api.telegram.org/bot{TOKEN}/getMe"),
         ErrorCode.NET_001, ErrorCategory.NETWORK),
        (httpx.ReadTimeout(f"timed out on /bot{TOKEN}/getMe"),
         ErrorCode.NET_002, ErrorCategory.TIMEOUT),
    ],
)  # fmt: skip
async def test_connect_transport_failure_is_typed_and_retryable(
    bot, adapter, failure, code, category
):
    bot.scripted["getMe"] = [failure]

    with pytest.raises(AaestroError) as caught:
        await adapter.connect()

    assert (caught.value.code, caught.value.category, caught.value.retryable) == (
        code, category, True,
    )  # fmt: skip
    assert caught.value.details == {"method": "getMe", "cause": type(failure).__name__}
    assert_no_token(caught.value)


async def test_receive_rejected_token_raises_cfg_002_without_retry(bot, adapter, sleeps):
    bot.scripted["getUpdates"] = [refused(401)]

    with pytest.raises(AaestroError) as caught:
        await adapter.receive()

    assert caught.value.code is ErrorCode.CFG_002
    assert (len(bot.bodies("getUpdates")), sleeps.delays) == (1, [])


async def test_receive_conflict_raises_cfg_001_without_retry(bot, adapter, sleeps):
    bot.scripted["getUpdates"] = [refused(409)]

    with pytest.raises(AaestroError) as caught:
        await adapter.receive()

    assert (caught.value.code, caught.value.category, caught.value.retryable) == (
        ErrorCode.CFG_001, ErrorCategory.CONFIG, False,
    )  # fmt: skip
    assert caught.value.message == (
        "telegram getUpdates conflict — another consumer or a webhook is set"
    )
    assert (len(bot.bodies("getUpdates")), sleeps.delays) == (1, [])


async def test_receive_server_error_is_retried_then_succeeds(bot, adapter, sleeps):
    bot.scripted["getUpdates"] = [refused(500), refused(502)]
    bot.batches = [[update(3)]]

    assert (await adapter.receive()).delivery_key == "10:3"
    assert (len(bot.bodies("getUpdates")), len(sleeps.delays)) == (3, 2)


async def test_receive_retries_exhausted_raise_last_failure(bot, adapter, sleeps):
    bot.scripted["getUpdates"] = [refused(500)] * 3 + [refused(500)]

    with pytest.raises(AaestroError) as caught:
        await adapter.receive()

    assert (caught.value.code, caught.value.retryable) == (ErrorCode.NET_001, True)
    assert (len(bot.bodies("getUpdates")), len(sleeps.delays)) == (3, 2)


async def test_receive_network_failure_is_net_001(bot, adapter):
    bot.scripted["getUpdates"] = [httpx.ConnectError(f"down {TOKEN}")] * 3

    with pytest.raises(AaestroError) as caught:
        await adapter.receive()

    assert caught.value.code is ErrorCode.NET_001
    assert_no_token(caught.value)


async def test_receive_rate_limit_waits_under_rate_limit_policy(bot, adapter, sleeps):
    bot.scripted["getUpdates"] = [refused(429, parameters={"retry_after": 3})]
    bot.batches = [[update(3)]]

    with capture_logs() as logs:
        assert (await adapter.receive()).delivery_key == "10:3"
    # 먼저 Telegram 이 준 retry_after 만큼, 그 뒤 RATE_LIMIT_RETRY 의 backoff (10초 시작)
    assert sleeps.delays[0] == 3
    assert len(sleeps.delays) == 2 and sleeps.delays[1] >= 5
    (warning,) = [entry for entry in logs if entry["event"] == "operation failed, retrying"]
    assert (warning["channel"], warning["platform"]) == ("ops", "telegram")


async def test_receive_rate_limit_wait_is_capped(bot, adapter, sleeps):
    bot.scripted["getUpdates"] = [refused(429, parameters={"retry_after": 10_000})]
    bot.batches = [[update(3)]]

    await adapter.receive()

    assert sleeps.delays[0] == MAX_RETRY_AFTER_S


async def test_receive_non_json_success_is_transient(bot, adapter, sleeps):
    bot.scripted["getUpdates"] = [httpx.Response(200, text="<html>proxy</html>")]
    bot.batches = [[update(3)]]

    assert (await adapter.receive()).delivery_key == "10:3"
    assert (len(bot.bodies("getUpdates")), len(sleeps.delays)) == (2, 1)


async def test_receive_non_json_success_exhausted_is_retryable_net_001(bot, adapter):
    bot.scripted["getUpdates"] = [httpx.Response(200, text="<html>proxy</html>")] * 3

    with pytest.raises(AaestroError) as caught:
        await adapter.receive()

    assert (caught.value.code, caught.value.retryable) == (ErrorCode.NET_001, True)


async def test_receive_rate_limit_exhausted_carries_retry_after(bot, adapter, sleeps):
    bot.scripted["getUpdates"] = [refused(429, parameters={"retry_after": 3})] * 5

    with pytest.raises(AaestroError) as caught:
        await adapter.receive()

    assert (caught.value.category, caught.value.code) == (
        ErrorCategory.RATE_LIMIT, ErrorCode.CHAN_002,
    )  # fmt: skip
    assert caught.value.details["retry_after_s"] == 3
    assert len(bot.bodies("getUpdates")) == 5
    assert sleeps.delays.count(3) == 5


async def test_receive_malformed_result_is_val_002(bot, adapter):
    bot.scripted["getUpdates"] = [ok({"not": "a list"})]

    with pytest.raises(AaestroError) as caught:
        await adapter.receive()

    assert caught.value.code is ErrorCode.VAL_002


# --- token secrecy -----------------------------------------------------------------------------


LEAKS = {
    "connect_network": ("getMe", [httpx.ConnectError(f"https://api.telegram.org/bot{TOKEN}/x")]),
    "connect_timeout": ("getMe", [httpx.ReadTimeout(f"/bot{TOKEN}/getMe")]),
    "connect_401": ("getMe", [refused(401)]),
    "receive_409": ("getUpdates", [refused(409)]),
    "receive_500": ("getUpdates", [refused(500)] * 3),
    "receive_network": ("getUpdates", [httpx.ConnectError(f"/bot{TOKEN}/getUpdates")] * 3),
    "receive_429": ("getUpdates", [refused(429, parameters={"retry_after": 1})] * 5),
    "receive_not_json": ("getUpdates", [httpx.Response(200, text=f"<html>{TOKEN}</html>")] * 3),
    "send_429": ("sendMessage", [refused(429)]),
    "send_network": ("sendMessage", [httpx.ConnectError(f"/bot{TOKEN}/sendMessage")]),
    "send_400": ("sendMessage", [refused(400)]),
}


@pytest.mark.parametrize("case", sorted(LEAKS))
async def test_failures_never_expose_the_token(bot, sleeps, caplog, case):
    caplog.set_level(logging.DEBUG)
    method, script = LEAKS[case]
    bot.scripted[method] = list(script)
    adapter = telegram_adapter(
        channel_manifest(), {"bot": TOKEN}, transport=httpx.MockTransport(bot), sleep=sleeps
    )
    call = {
        "getMe": adapter.connect,
        "getUpdates": adapter.receive,
        "sendMessage": lambda: adapter.send(OutboundMessage(chat="10", reply_to=None, text="x")),
    }[method]

    with capture_logs() as logs, pytest.raises(AaestroError) as caught:
        await call()
    await adapter.close()

    assert_no_token(caught.value)
    assert MARKER not in repr(adapter)
    assert MARKER not in repr(logs)
    assert bot.calls, "the request must have gone out"
    assert all(MARKER not in record.getMessage() for record in caplog.records)
    assert all(MARKER not in repr(record.args) for record in caplog.records)


# --- send -------------------------------------------------------------------------------------


async def test_send_posts_plain_text_and_returns_message_id(bot, adapter):
    sent = await adapter.send(OutboundMessage(chat="-100123", reply_to=None, text="answer"))

    assert sent == "777"
    assert bot.paths == [f"/bot{TOKEN}/sendMessage"]
    assert bot.bodies("sendMessage") == [{"chat_id": -100123, "text": "answer"}]


async def test_send_replies_to_message_and_topic_thread(bot, adapter):
    await adapter.send(OutboundMessage(chat="-1", reply_to="9", text="a"))
    await adapter.send(OutboundMessage(chat="-1", reply_to="3:9", text="b"))

    assert bot.bodies("sendMessage") == [
        {"chat_id": -1, "text": "a", "reply_parameters": {"message_id": 9}},
        {"chat_id": -1, "text": "b", "reply_parameters": {"message_id": 9},
         "message_thread_id": 3},
    ]  # fmt: skip


def utf16_units(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


@pytest.mark.parametrize(
    ("text", "sent"),
    [
        ("x" * MAX_TEXT_UNITS, "x" * MAX_TEXT_UNITS),
        ("x" * (MAX_TEXT_UNITS + 5), "x" * MAX_TEXT_UNITS),
        ("\U0001f600" * MAX_TEXT_UNITS, "\U0001f600" * (MAX_TEXT_UNITS // 2)),
        ("x" * (MAX_TEXT_UNITS - 1) + "\U0001f600", "x" * (MAX_TEXT_UNITS - 1)),
        ("\uac00" * MAX_TEXT_UNITS, "\uac00" * MAX_TEXT_UNITS),
    ],
    ids=["ascii_at_limit", "ascii_over", "emoji", "emoji_at_boundary", "bmp_hangul"],
)
async def test_send_truncates_to_telegram_utf16_limit(bot, adapter, text, sent):
    await adapter.send(OutboundMessage(chat="1", reply_to=None, text=text))

    (body,) = bot.bodies("sendMessage")
    assert body["text"] == sent
    assert utf16_units(body["text"]) <= MAX_TEXT_UNITS
    assert "parse_mode" not in body


async def test_token_is_one_encoded_path_segment(bot, sleeps):
    token = "1:a/b?c#d/../e"  # noqa: S105 — 테스트 값
    adapter = TelegramAdapter(token, transport=httpx.MockTransport(bot), sleep=sleeps)

    await adapter.connect()
    await adapter.close()

    (url,) = bot.urls
    assert (url.host, url.query, url.fragment) == ("api.telegram.org", b"", "")
    assert url.raw_path == b"/bot1:a%2Fb%3Fc%23d%2F..%2Fe/getMe"


@pytest.mark.parametrize(
    ("chat", "reply_to"),
    [("c1", None), ("", None), ("1.5", None), ("1", "x"), ("1", "1:2:3"), ("1", "-3:9"),
     ("1", ":9"), ("1", ""), ("1" * 4301, None), ("1", "9" * 4301), ("1", "3:" + "9" * 21)],
)  # fmt: skip
async def test_send_malformed_target_is_val_002_without_request(bot, adapter, chat, reply_to):
    with pytest.raises(AaestroError) as caught:
        await adapter.send(OutboundMessage(chat=chat, reply_to=reply_to, text="x"))

    assert caught.value.code is ErrorCode.VAL_002
    assert bot.calls == []


@pytest.mark.parametrize(
    ("answer", "category", "code"),
    [
        (refused(429, parameters={"retry_after": 2}), ErrorCategory.RATE_LIMIT, ErrorCode.CHAN_002),
        (refused(500), ErrorCategory.NETWORK, ErrorCode.NET_001),
        (httpx.ConnectError("down"), ErrorCategory.NETWORK, ErrorCode.NET_001),
        (refused(400), ErrorCategory.VALIDATION, ErrorCode.VAL_002),
    ],
)  # fmt: skip
async def test_send_failure_is_typed_and_not_retried(bot, adapter, sleeps, answer, category, code):
    bot.scripted["sendMessage"] = [answer, ok({"message_id": 1})]

    with pytest.raises(AaestroError) as caught:
        await adapter.send(OutboundMessage(chat="1", reply_to=None, text="x"))

    assert (caught.value.category, caught.value.code) == (category, code)
    assert (len(bot.bodies("sendMessage")), sleeps.delays) == (1, [])


# --- close / cancellation ----------------------------------------------------------------------


async def test_cancelled_receive_propagates_and_close_still_works(bot, adapter):
    bot.block = True
    receiving = asyncio.create_task(adapter.receive())
    await until(lambda: len(bot.bodies("getUpdates")) == 1)

    receiving.cancel()
    with pytest.raises(asyncio.CancelledError):
        await receiving

    await adapter.close()
    await adapter.close()
    assert len(bot.bodies("getUpdates")) == 1


# --- gateway wiring ----------------------------------------------------------------------------


def channel_manifest() -> ChannelManifest:
    return ChannelManifest.model_validate(
        {
            "apiVersion": "aaestro/v1",
            "kind": "Channel",
            "metadata": {"name": "ops", "version": "0.1.0"},
            "spec": {
                "platform": "telegram",
                "secrets": {"bot": "OPS_BOT_TOKEN"},
                "bindings": [{"match": {"direct": True},
                              "target": {"agent": "helper", "input_key": "question",
                                         "reply_key": "answer"}}],
                "users": {"allow": ["42"]},
            },
        }
    )  # fmt: skip


async def test_gateway_dm_reaches_agent_and_reply_goes_back_through_send_message(bot, tmp_path):
    store = ChannelStore(tmp_path / "channels.db")
    plane = ControlPlane()
    control = ControlClient("http://control", "tok", transport=httpx.MockTransport(plane))
    bot.batches = [[update(100, chat_id=42, user_id=42, text="question?", message_id=5)]]
    bot.block = True
    recorded_at_ack: list[bool] = []
    real = bot.__call__

    async def watching(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else {}
        if request.url.path.endswith("/getUpdates") and body.get("offset") == 101:
            recorded_at_ack.append(inbox_has(store, "42:5"))
        return await real(request)

    adapter = telegram_adapter(
        channel_manifest(), {"bot": TOKEN}, transport=httpx.MockTransport(watching)
    )
    gateway = Gateway(channel_manifest(), adapter, store, control, Metrics(), poll_sleep=next_poll)
    try:
        async with running(gateway):
            await until(lambda: bool(bot.bodies("sendMessage")) and bool(recorded_at_ack))
    finally:
        await control.aclose()
        await store.close()

    (create,) = plane.created()
    assert json.loads(create.content)["target"]["agent"] == "helper"
    (post,) = plane.posted()
    assert json.loads(post.content)["text"] == "question?"
    assert bot.bodies("sendMessage") == [
        {"chat_id": 42, "text": "the answer", "reply_parameters": {"message_id": 5}}
    ]
    assert recorded_at_ack == [True]


# --- buttons (#1082) -------------------------------------------------------------------------


def callback(update_id: int = 1, *, data: object = "approve", query_id: object = "cq1",
             user_id: object = 42, is_bot: object = False) -> dict[str, object]:  # fmt: skip
    return {
        "update_id": update_id,
        "callback_query": {
            "id": query_id,
            "from": {"id": user_id, "is_bot": is_bot},
            "data": data,
            "message": {"message_id": 5, "chat": {"id": 10, "type": "private"}},
        },
    }


async def test_receive_callback_query_maps_to_button_and_answers_it(bot, adapter):
    bot.batches = [[callback(7)]]

    message = await adapter.receive()

    assert (message.button, message.text, message.user, message.chat) == ("approve", "", "42", "10")
    assert message.delivery_key == "10:5:cb:cq1"
    assert message.reply_to == "5"
    assert bot.bodies("answerCallbackQuery") == [{"callback_query_id": "cq1"}]


async def test_callback_query_is_confirmed_by_next_poll_offset(bot, adapter):
    bot.batches = [[callback(7)], [update(9)]]

    await adapter.receive()
    await adapter.receive()

    assert bot.bodies("getUpdates")[1]["offset"] == 8


@pytest.mark.parametrize(
    ("bad", "answered"),
    [(callback(data=""), 1), (callback(data=5), 1), (callback(is_bot=True), 1),
     (callback(query_id=5), 0), ({"update_id": 3, "callback_query": "x"}, 0)],
)  # fmt: skip
async def test_receive_skips_malformed_callback_queries_but_answers_readable_ones(
    bot, adapter, bad, answered
):
    bot.batches = [[bad, update(4, text="next")]]

    message = await adapter.receive()

    assert message.text == "next"
    assert len(bot.bodies("answerCallbackQuery")) == answered


async def test_send_buttons_builds_inline_keyboard(bot, adapter):
    buttons = (Button("<Yes>", "approve"), Button("No", "reject"))
    await adapter.send(OutboundMessage(chat="10", reply_to=None, text="ok?", buttons=buttons))

    (body,) = bot.bodies("sendMessage")
    assert body["reply_markup"] == {"inline_keyboard": [
        [{"text": "<Yes>", "callback_data": "approve"}],
        [{"text": "No", "callback_data": "reject"}],
    ]}  # fmt: skip


@pytest.mark.parametrize("button", [Button("", "v"), Button("l", "é" * 33), Button("l", "")])
async def test_send_buttons_over_limits_refused_before_request(bot, adapter, button):
    with pytest.raises(AaestroError) as caught:
        await adapter.send(OutboundMessage(chat="10", reply_to=None, text="t", buttons=(button,)))

    assert caught.value.code == ErrorCode.VAL_002
    assert bot.bodies("sendMessage") == []


async def test_rating_confirmation_is_a_reply_and_a_reply_to_it_is_the_comment(
    bot, adapter, tmp_path
):
    reply = update(
        2, chat_id=10, message_id=778, text="well sourced", reply_to_message={"message_id": 777}
    )
    bot.batches = [[callback(1, data=f"rate-up:{RUN}"), reply]]

    plane = await rate_then_comment(adapter, channel_manifest(), "10", "5", tmp_path)

    confirmation, answer = bot.bodies("sendMessage")
    assert confirmation["text"] == accepted("up")
    assert confirmation["reply_parameters"] == {"message_id": 5}
    assert answer["text"] == "Comment recorded."
    assert answer["reply_parameters"] == {"message_id": 778}
    assert [r.get("comment") for r in plane.rated()] == [None, "well sourced"]
    assert len(plane.requests) == 2  # 세션 호출이 없다
