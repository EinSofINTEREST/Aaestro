"""Scripted in-process adapter — the test double for the gateway.

게이트웨이 테스트용 대역. 스크립트된 메시지를 순서대로 주고, 확인 · 전송을 기록한다.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from aaestro.channels.platforms.base import check_buttons

if TYPE_CHECKING:
    from collections.abc import Iterable

    from aaestro.channels.platforms.base import InboundMessage, OutboundMessage


class FakeAdapter:
    """Adapter double: scripted inbound, recorded outbound and acknowledgements.

    ``receive`` 는 스크립트가 떨어지면 취소될 때까지 블록한다 (sleep 폴링 없음).
    ``confirmed`` 는 다음 ``receive`` 호출로 확인된 ``delivery_key`` 들이다.
    """

    platform = "fake"

    def __init__(
        self,
        messages: Iterable[InboundMessage] = (),
        *,
        max_chars: int | None = None,
        replies_nest: bool = True,
    ) -> None:
        self._inbox: asyncio.Queue[InboundMessage] = asyncio.Queue()
        for message in messages:
            self._inbox.put_nowait(message)
        self._unconfirmed: str | None = None
        self.sent: list[OutboundMessage] = []
        self.confirmed: list[str] = []
        self.connected = False
        self.closed = False
        self.fail_send: Exception | None = None
        self.max_chars = max_chars
        self.replies_nest = replies_nest

    def push(self, message: InboundMessage) -> None:
        """Queue one more inbound message. 메시지를 하나 더 밀어 넣는다."""
        self._inbox.put_nowait(message)

    def fits(self, text: str) -> bool:
        return self.max_chars is None or len(text) <= self.max_chars

    async def connect(self) -> None:
        self.connected = True

    async def receive(self) -> InboundMessage:
        if self._unconfirmed is not None:
            self.confirmed.append(self._unconfirmed)
            self._unconfirmed = None
        message = await self._inbox.get()
        self._unconfirmed = message.delivery_key
        return message

    async def send(self, message: OutboundMessage) -> str:
        check_buttons(message.buttons)  # 실제 어댑터와 같이 상한을 넘는 버튼은 거절한다
        if self.fail_send is not None:
            raise self.fail_send
        self.sent.append(message)
        return f"fake-{len(self.sent)}"

    async def close(self) -> None:
        # 계약: close 는 직전 메시지를 확인하지 않는다
        self._unconfirmed = None
        self.closed = True
