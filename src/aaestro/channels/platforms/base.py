"""The adapter contract every messenger platform implements.

메신저 플랫폼 adapter 의 계약. 게이트웨이는 이 계약만 알고 플랫폼을 모른다.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol

from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode

MAX_BUTTONS = 8
MAX_BUTTON_LABEL_CHARS = 64
MAX_BUTTON_VALUE_BYTES = 64
"""Telegram ``callback_data`` 상한 (64 바이트) — 두 플랫폼이 같은 값을 쓴다."""


@dataclass(frozen=True)
class InboundMessage:
    """One message received from a platform.

    플랫폼에서 받은 메시지 하나. ``text`` 는 신뢰하지 않는 입력이다 — 에러 · 로그에 싣지 않는다.

    Attributes:
        platform: ``slack`` | ``telegram`` | ``fake``.
        delivery_key: Platform-native id — the redelivery dedup key and the session
            ``message_id`` seed (slack ``{team}:{channel}:{ts}``,
            telegram ``{chat_id}:{message_id}``).
        session_key: Which control plane session the message belongs to (#1166) — a thread or
            topic is its own session (slack ``{channel}:{thread_ts}``, telegram
            ``{chat_id}:{message_thread_id}``); a conversation without threads is the whole chat
            (telegram chats and DMs, top-level slack DMs: ``{chat}``); a top-level slack channel
            message roots a thread (``{channel}:{ts}``).
        chat: Platform chat id used to match bindings.
        user: Platform user id.
        is_direct: Whether the message came in a direct conversation.
        text: Message body (untrusted).
        reply_to: Reply anchor (slack ``thread_ts``, telegram ``message_id`` — in a topic
            ``{message_thread_id}:{message_id}``).
        button: Set when this is a button press, not a typed message — the pressed
            ``Button.value`` (untrusted); ``text`` is empty then.
        replied_to: Platform id of the message the user replied to, in the form ``send`` returns
            (slack: the thread root); ``None`` when it is not a reply, or a button press.
    """

    platform: str
    delivery_key: str
    session_key: str
    chat: str
    user: str
    is_direct: bool
    text: str = field(repr=False)
    reply_to: str
    button: str | None = field(default=None, repr=False)
    replied_to: str | None = None


@dataclass(frozen=True)
class Button:
    """One selectable button — ``label`` is shown, ``value`` comes back when it is pressed.

    선택 버튼 하나. 라벨 · 값은 신뢰하지 않는 입력과 같이 다룬다 (이스케이프 · 길이 상한).
    """

    label: str = field(repr=False)
    value: str = field(repr=False)


def check_buttons(buttons: tuple[Button, ...]) -> None:
    """Refuse buttons over the platform-safe limits — nothing is silently cut.

    상한을 넘으면 보내기 전에 ``VAL_002`` 로 거절한다. 값 · 라벨은 에러에 싣지 않는다.
    """
    valid = len(buttons) <= MAX_BUTTONS and all(
        0 < len(b.label) <= MAX_BUTTON_LABEL_CHARS
        and 0 < len(b.value.encode("utf-8", "surrogatepass")) <= MAX_BUTTON_VALUE_BYTES
        for b in buttons
    )
    if not valid:
        raise AaestroError(
            category=ErrorCategory.VALIDATION,
            code=ErrorCode.VAL_002,
            message="channel buttons exceed the platform limits",
        )


@dataclass(frozen=True)
class OutboundMessage:
    """One message to send — plain text; escaping platform markup is the adapter's job.

    보낼 메시지 하나. 평문이고, 플랫폼 마크업 이스케이프는 adapter 몫이다.
    """

    chat: str
    reply_to: str | None
    text: str = field(repr=False)
    buttons: tuple[Button, ...] = ()


class Adapter(Protocol):
    """A connection to one messenger platform.

    플랫폼 연결 하나. 확인 (ack) 은 별도 메서드가 아니라 **다음 receive 호출** 에 걸린다:

    - ``receive()`` 가 돌려준 메시지는 늦어도 다음 ``receive()`` 호출 이후에 플랫폼에 확인된다.
      adapter 가 한 응답의 여러 메시지를 버퍼에 두면 확인은 버퍼가 빈 뒤로 늦어질 수 있다 —
      늦은 확인은 재전달 → 중복 제거라 안전하다.
    - 호출자는 다음 ``receive()`` 전에 그 메시지를 durable 하게 기록하고, 기록 직후 **곧바로**
      다음 ``receive()`` 를 부른다. 메시지 처리 (run 제출 · 응답 대기) 는 receive 루프 밖에서 한다 —
      플랫폼의 확인 기한이 짧을 수 있고 (Slack 은 기한을 문서에 밝히지 않는다) 늦으면 재전달된다.
    - 기록에 실패하면 ``receive()`` 를 다시 부르지 않고 ``close()`` 로 끝낸다 — 다시 부르면
      기록되지 않은 메시지가 확인돼 유실된다.
    - 확인 전에 프로세스가 죽으면 플랫폼이 같은 메시지를 다시 줄 수 있다 — 호출자는
      ``delivery_key`` 로 걸러낸다.
    - 버튼 입력은 ``button`` 이 채워진 ``InboundMessage`` 로 같은 확인 · 중복 제거 계약을 탄다.
    - ``close()`` 는 멱등이고 직전 메시지를 확인하지 않는다. ``close()`` 뒤의 ``receive()`` ·
      ``send()`` 는 계약 밖이다 (정의되지 않음).
    """

    platform: str
    replies_nest: bool
    """Whether a user can reply to a message that was itself sent as a reply.

    답글 · thread 안에 보낸 메시지에도 사용자가 답글을 달 수 있는가 (slack 은 thread 가 한 겹이다).
    """

    async def connect(self) -> None:
        """Open the platform connection. 플랫폼 연결을 연다."""
        ...

    async def receive(self) -> InboundMessage:
        """Block until the next message; calling it again acknowledges the previous one.

        다음 메시지까지 블록한다. 다시 부르면 직전에 돌려준 메시지가 확인된다.
        """
        ...

    async def send(self, message: OutboundMessage) -> str:
        """Send a message and return its platform id. 보낸 메시지의 플랫폼 id 를 돌려준다."""
        ...

    def fits(self, text: str) -> bool:
        """Whether ``send`` would carry the text whole — False means the adapter would cut it.

        ``send`` 가 이 글을 자르지 않고 보내면 True. 호출자가 표시를 남기며 미리 자를 때 쓴다.
        """
        ...

    async def close(self) -> None:
        """Close idempotently without acknowledging the last message.

        멱등. 직전 메시지를 확인하지 않는다.
        """
        ...
