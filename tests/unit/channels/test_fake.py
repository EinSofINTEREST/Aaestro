"""Fake adapter — the acknowledgement-on-next-receive contract (#366)."""

from __future__ import annotations

import asyncio
import dataclasses

import pytest

from aaestro.channels.platforms.base import Button, InboundMessage, OutboundMessage
from aaestro.channels.platforms.fake import FakeAdapter
from aaestro.core.errors import AaestroError, ErrorCode


def message(key: str) -> InboundMessage:
    return InboundMessage(
        platform="fake",
        delivery_key=key,
        conversation_key=key,
        chat="c1",
        user="u1",
        is_direct=True,
        text="hi",
        reply_to=key,
    )


async def test_receive_next_call_confirms_previous():
    adapter = FakeAdapter([message("a"), message("b")])

    assert (await adapter.receive()).delivery_key == "a"
    assert adapter.confirmed == []
    assert (await adapter.receive()).delivery_key == "b"
    assert adapter.confirmed == ["a"]


async def test_receive_exhausted_blocks_until_cancelled():
    adapter = FakeAdapter([message("a")])
    await adapter.receive()

    waiting = asyncio.create_task(adapter.receive())
    await asyncio.sleep(0)
    assert not waiting.done()
    waiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting


async def test_receive_pushed_message_wakes_blocked_receive():
    adapter = FakeAdapter()
    waiting = asyncio.create_task(adapter.receive())
    await asyncio.sleep(0)

    adapter.push(message("late"))

    assert (await waiting).delivery_key == "late"


async def test_close_does_not_confirm_last_message():
    adapter = FakeAdapter([message("a")])
    await adapter.connect()
    await adapter.receive()

    await adapter.close()
    await adapter.close()

    assert adapter.connected and adapter.closed
    assert adapter.confirmed == []


async def test_send_records_and_returns_sequential_ids():
    adapter = FakeAdapter()

    first = await adapter.send(OutboundMessage(chat="c1", reply_to=None, text="x"))
    second = await adapter.send(OutboundMessage(chat="c1", reply_to="1", text="y"))

    assert (first, second) == ("fake-1", "fake-2")
    assert [m.text for m in adapter.sent] == ["x", "y"]


async def test_send_fail_send_raises_injected_error():
    adapter = FakeAdapter()
    adapter.fail_send = RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
        await adapter.send(OutboundMessage(chat="c1", reply_to=None, text="x"))
    assert adapter.sent == []


def test_message_repr_omits_text():
    inbound = dataclasses.replace(message("a"), text="secret body")
    outbound = OutboundMessage(chat="c1", reply_to=None, text="secret body")

    assert "secret body" not in repr(inbound)
    assert "secret body" not in repr(outbound)


async def test_button_press_flows_through_receive_and_send_records_buttons():
    press = dataclasses.replace(message("p"), text="", button="approve")
    adapter = FakeAdapter([press])

    assert (await adapter.receive()).button == "approve"
    await adapter.send(
        OutboundMessage(chat="c1", reply_to=None, text="t", buttons=(Button("L", "v"),))
    )

    assert adapter.sent[0].buttons == (Button("L", "v"),)
    assert "approve" not in repr(press)


async def test_send_buttons_over_limits_refused_like_real_adapters():
    adapter = FakeAdapter()

    with pytest.raises(AaestroError) as caught:
        await adapter.send(
            OutboundMessage(chat="c1", reply_to=None, text="t", buttons=(Button("", "v"),))
        )

    assert caught.value.code == ErrorCode.VAL_002
    assert adapter.sent == []
