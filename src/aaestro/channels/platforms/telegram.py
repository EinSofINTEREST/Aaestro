"""Telegram adapter over Bot API long polling (``getUpdates``) — no webhook.

Telegram Bot API long polling adapter. 봇 토큰이 요청 URL 경로 (``/bot<token>/``) 에 들어가므로
URL 을 싣는 것 — httpx 예외 · 원인 체인 · httpx 의 요청 로그 — 이 adapter 밖으로 나가지 않게 한다.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections import deque
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

import httpx
import structlog

from aaestro.channels.platforms.base import InboundMessage, check_buttons
from aaestro.core.errors import (
    NETWORK_RETRY,
    RATE_LIMIT_RETRY,
    AaestroError,
    ErrorCategory,
    ErrorCode,
    require_encodable,
)
from aaestro.resilience import retrying_any

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping

    from aaestro.channels.platforms.base import OutboundMessage
    from aaestro.core.channel import ChannelManifest

API_BASE = "https://api.telegram.org"
POLL_TIMEOUT_S = 25
"""getUpdates 의 long polling 대기 (초)."""
POLL_HTTP_TIMEOUT_S = POLL_TIMEOUT_S + 10.0
"""getUpdates 요청 자체의 timeout — 대기보다 넉넉히 (빈 응답이 timeout 이 되지 않게)."""
REQUEST_TIMEOUT_S = 10.0
MAX_TEXT_UNITS = 4096
"""sendMessage 본문 상한 — Telegram 은 UTF-16 단위로 센다 (BMP 밖 문자는 2 단위)."""
MAX_RETRY_AFTER_S = 300
"""429 의 ``retry_after`` 를 따르는 대기의 상한 (초)."""
TOKEN_REFUSED = frozenset({401, 404})
"""틀린 토큰은 401 또는 404 로 온다 — 문서에 문구 · 코드가 없어 둘 다 인증 실패로 본다."""
CONFLICT = 409
TOO_MANY_REQUESTS = 429
# 자릿수 상한 — 아주 긴 숫자 문자열은 int() 가 ValueError 로 거절한다
_ID = re.compile(r"-?[0-9]{1,20}")
_POSITIVE_ID = re.compile(r"[0-9]{1,20}")


class TelegramAdapter:
    """One bot's long polling connection.

    봇 하나의 long polling 연결. ``receive`` 가 돌려준 update 는 그 배치를 다 돌려준 뒤의 다음
    ``getUpdates`` (``offset`` = 돌려준 · 건너뛴 것 중 최대 ``update_id`` + 1) 로 확인된다 — 버퍼에
    남은 채 죽은 update 는 확인되지 않아 다시 온다. ``offset`` 은 저장하지 않는다 (재시작은 offset
    없이 시작하고 inbox 가 중복을 거른다). 확인은 ``update_id`` 로, 중복 판정 (``delivery_key``) 은
    ``{chat_id}:{message_id}`` 로 한다 — ``update_id`` 는 일주일 넘게 update 가 없으면 무작위로
    다시 시작해 영구 dedup 키가 되지 못한다.

    ``reply_to`` 는 이 adapter 안의 약속이다: ``"<message_id>"`` 또는 토픽 메시지면
    ``"<message_thread_id>:<message_id>"`` — ``send`` 가 다시 푼다.

    Args:
        bot_token: Bot API token (goes into the URL path — never logged or raised).
        channel: Channel name for log context.
        transport: httpx transport — tests pass ``httpx.MockTransport``.
        api_base: Bot API base URL.
        sleep: Retry wait — tests pass a no-op.
    """

    platform = "telegram"
    replies_nest = True

    def __init__(
        self,
        bot_token: str,
        *,
        channel: str | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        api_base: str = API_BASE,
        sleep: Callable[[float], Awaitable[None]] | None = None,
    ) -> None:
        # httpx 는 INFO 로 요청 URL (토큰 포함) 을 찍는다 — configure 의 root 하한 (WARNING) 에
        # 기대지 않고, 하위 로거 레벨을 직접 올려 다른 핸들러 · 레벨 설정에서도 나가지 않게.
        # 프로세스 전역이라 다른 httpx 클라이언트의 INFO 요청 로그도 꺼진다
        logging.getLogger("httpx").setLevel(logging.WARNING)
        self._prefix = f"{api_base.rstrip('/')}/bot{quote(bot_token, safe=':')}"
        self._client = httpx.AsyncClient(transport=transport, timeout=REQUEST_TIMEOUT_S)
        self._sleep = sleep
        self._buffer: deque[Any] = deque()
        self._offset: int | None = None
        self._context: dict[str, Any] = {"platform": self.platform} | (
            {} if channel is None else {"channel": channel}
        )
        self._log = structlog.get_logger(__name__).bind(**self._context)

    def __repr__(self) -> str:
        return "TelegramAdapter()"

    async def connect(self) -> None:
        """Check the token with ``getMe``. ``getMe`` 로 토큰을 확인한다."""
        await self._call("getMe")

    async def receive(self) -> InboundMessage:
        """Next text message; the next ``getUpdates`` acknowledges everything returned so far.

        다음 텍스트 메시지. 버퍼가 빈 뒤의 ``getUpdates`` 가 지금까지 돌려준 것을 확인한다.
        """
        while True:
            while self._buffer:
                update = self._buffer.popleft()
                update_id = update.get("update_id") if isinstance(update, dict) else None
                if isinstance(update_id, int) and not isinstance(update_id, bool):
                    self._offset = max(self._offset or 0, update_id + 1)
                parsed = _parse(update)
                # 건너뛰는 콜백도 응답해야 클라이언트의 진행 표시가 끝난다
                if isinstance(update, dict) and isinstance(update.get("callback_query"), dict):
                    await self._answer_press(update["callback_query"])
                if isinstance(parsed, InboundMessage):
                    return parsed
                self._log.debug("telegram update skipped", reason=parsed)
            self._buffer.extend(await self._poll())

    async def send(self, message: OutboundMessage) -> str:
        """``sendMessage`` as plain text — not retried (a side effect).

        평문으로 보낸다. 부수효과라 재시도하지 않는다.
        """
        if not _ID.fullmatch(message.chat):
            raise _invalid("telegram chat id is not an integer")
        body: dict[str, Any] = {"chat_id": int(message.chat), "text": _utf16_prefix(message.text)}
        if message.reply_to is not None:
            parts = message.reply_to.split(":")
            if len(parts) > 2 or not all(_POSITIVE_ID.fullmatch(part) for part in parts):
                raise _invalid("telegram reply anchor has an unexpected format")
            body["reply_parameters"] = {"message_id": int(parts[-1])}
            if len(parts) == 2:
                body["message_thread_id"] = int(parts[0])
        if message.buttons:
            check_buttons(message.buttons)
            # 눌림 하나가 한 줄 — 라벨은 JSON 문자열이고 parse_mode 가 없어 마크업으로 읽히지 않는다
            body["reply_markup"] = {
                "inline_keyboard": [
                    [{"text": b.label, "callback_data": b.value}] for b in message.buttons
                ]
            }
        result = await self._call("sendMessage", body)
        message_id = result.get("message_id") if isinstance(result, dict) else None
        if not _is_int(message_id):
            raise _malformed("sendMessage")
        return str(message_id)

    async def _answer_press(self, query: dict[str, Any]) -> None:
        """Stop the client's loading spinner; best effort — the press is recorded either way."""
        query_id = query.get("id")
        if not isinstance(query_id, str):
            return
        try:
            await self._call("answerCallbackQuery", {"callback_query_id": query_id})
        except AaestroError as err:
            self._log.warning("telegram callback answer failed", error_code=err.code)

    def fits(self, text: str) -> bool:
        return _utf16_prefix(text) == text

    async def close(self) -> None:
        """Close the HTTP client; acknowledges nothing. 멱등. 확인하지 않는다."""
        await self._client.aclose()

    async def _poll(self) -> list[Any]:
        body: dict[str, Any] = {
            "timeout": POLL_TIMEOUT_S,
            "allowed_updates": ["message", "callback_query"],
        }
        if self._offset is not None:
            body["offset"] = self._offset
        result = await retrying_any(
            (NETWORK_RETRY, RATE_LIMIT_RETRY),
            lambda: self._poll_once(body),
            sleep=self._sleep,
            **self._context,
        )
        if not isinstance(result, list):
            raise _malformed("getUpdates")
        # 정수 update_id 가 하나도 없는 배치는 offset 을 못 옮겨 같은 배치를 대기 없이 다시 받는다
        if result and not any(isinstance(u, dict) and _is_int(u.get("update_id")) for u in result):
            raise _malformed("getUpdates")
        return result

    async def _poll_once(self, body: dict[str, Any]) -> Any:
        try:
            return await self._call("getUpdates", body, timeout_s=POLL_HTTP_TIMEOUT_S)
        except AaestroError as err:
            retry_after = err.details.get("retry_after_s")
            if err.category is ErrorCategory.RATE_LIMIT and retry_after is not None:
                # Telegram 이 허락한 뒤에 다시 두드린다 — 그 뒤의 backoff · 소진은 retrying_any 몫
                await (self._sleep or asyncio.sleep)(min(retry_after, MAX_RETRY_AFTER_S))
            raise

    async def _call(
        self, method: str, body: dict[str, Any] | None = None, *, timeout_s: float | None = None
    ) -> Any:
        if body is not None:
            require_encodable(body, message="telegram request body cannot be encoded")
        try:
            response = await self._client.post(
                f"{self._prefix}/{method}", json=body, timeout=timeout_s or REQUEST_TIMEOUT_S
            )
        except httpx.TimeoutException as err:
            failure = _transport(ErrorCategory.TIMEOUT, ErrorCode.NET_002, method, err)
        except (httpx.HTTPError, httpx.InvalidURL) as err:
            failure = _transport(ErrorCategory.NETWORK, ErrorCode.NET_001, method, err)
        else:
            return _result(method, response)
        # except 밖에서 올려 __cause__ · __context__ 를 비운다 — httpx 예외는 토큰 든 URL 을 싣는다
        raise failure


def telegram_adapter(
    channel: ChannelManifest,
    secrets: Mapping[str, str],
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    sleep: Callable[[float], Awaitable[None]] | None = None,
    api_base: str = API_BASE,
) -> TelegramAdapter:
    """Adapter factory for ``ADAPTERS["telegram"]`` — takes ``secrets["bot"]``."""
    return TelegramAdapter(
        secrets["bot"], channel=channel.name, transport=transport, api_base=api_base, sleep=sleep
    )


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _utf16_prefix(text: str) -> str:
    """Longest prefix within ``MAX_TEXT_UNITS`` UTF-16 units — never splits a surrogate pair."""
    units = 0
    for index, char in enumerate(text):
        units += 2 if ord(char) > 0xFFFF else 1
        if units > MAX_TEXT_UNITS:
            return text[:index]
    return text


def _parse(update: Any) -> InboundMessage | str:
    """The message, or the closed name of why the update is skipped (no values)."""
    if not isinstance(update, dict) or not _is_int(update.get("update_id")):
        return "malformed_update"
    if "callback_query" in update:
        return _parse_press(update["callback_query"])
    message = update.get("message")
    if not isinstance(message, dict):
        return "not_a_message"
    sender, chat, text = message.get("from"), message.get("chat"), message.get("text")
    if not isinstance(sender, dict):
        return "no_sender"
    if sender.get("is_bot") is not False:
        return "from_bot"
    if not isinstance(text, str) or not text:
        return "no_text"
    if not isinstance(chat, dict) or not all(
        _is_int(value) for value in (chat.get("id"), sender.get("id"), message.get("message_id"))
    ):
        return "malformed_ids"
    chat_id, message_id = str(chat["id"]), str(message["message_id"])
    thread = message.get("message_thread_id")
    topic = message.get("is_topic_message") is True and _is_int(thread)
    replied = message.get("reply_to_message")
    replied_id = replied.get("message_id") if isinstance(replied, dict) else None
    return InboundMessage(
        platform="telegram",
        # chat 안에서 message_id 는 유일하다 — update_id 는 재시작돼 영구 키가 아니다 (클래스 설명)
        delivery_key=f"{chat_id}:{message_id}",
        # 토픽은 그 토픽이, 토픽 밖은 대화 전체가 세션이다 (#1166)
        session_key=f"{chat_id}:{thread}" if topic else chat_id,
        chat=chat_id,
        user=str(sender["id"]),
        is_direct=chat.get("type") == "private",
        text=text,
        reply_to=f"{thread}:{message_id}" if topic else message_id,
        replied_to=str(replied_id) if _is_int(replied_id) else None,
    )


def _parse_press(query: Any) -> InboundMessage | str:
    """A ``callback_query`` as a button press, or the closed name of why it is skipped."""
    if not isinstance(query, dict):
        return "malformed_update"
    sender, message, data = query.get("from"), query.get("message"), query.get("data")
    if not isinstance(sender, dict) or sender.get("is_bot") is not False:
        return "from_bot"
    if not isinstance(data, str) or not data or not isinstance(query.get("id"), str):
        return "no_data"
    # message 가 없는 (오래된) 콜백은 회신할 곳이 없다
    if not isinstance(message, dict) or not isinstance(message.get("chat"), dict):
        return "malformed_ids"
    chat = message["chat"]
    if not all(
        _is_int(value) for value in (chat.get("id"), sender.get("id"), message.get("message_id"))
    ):
        return "malformed_ids"
    chat_id, message_id = str(chat["id"]), str(message["message_id"])
    thread = message.get("message_thread_id")
    topic = message.get("is_topic_message") is True and _is_int(thread)
    return InboundMessage(
        platform="telegram",
        # 콜백 id 는 눌림마다 유일하다 — 재전달된 update 는 같은 키
        delivery_key=f"{chat_id}:{message_id}:cb:{query['id']}",
        # 토픽은 그 토픽이, 토픽 밖은 대화 전체가 세션이다 (#1166)
        session_key=f"{chat_id}:{thread}" if topic else chat_id,
        chat=chat_id,
        user=str(sender["id"]),
        is_direct=chat.get("type") == "private",
        text="",
        reply_to=f"{thread}:{message_id}" if topic else message_id,
        button=data,
    )


def _result(method: str, response: httpx.Response) -> Any:
    try:
        body = response.json()
    except ValueError:
        body = None
        not_json = True
    else:
        not_json = False
    if response.is_success and isinstance(body, dict) and body.get("ok") is True:
        return body.get("result")
    error_code = body.get("error_code") if isinstance(body, dict) else None
    # 판정은 description 문구가 아니라 상태 코드로 한다 (문구는 문서에 없다)
    status = error_code if _is_int(error_code) else response.status_code
    details: dict[str, Any] = {"method": method, "http_status": str(status)}
    if status in TOKEN_REFUSED:
        error = AaestroError(
            category=ErrorCategory.CONFIG,
            code=ErrorCode.CFG_002,
            message="telegram rejected the bot token",
            details=details,
        )
    elif status == CONFLICT:
        error = AaestroError(
            category=ErrorCategory.CONFIG,
            code=ErrorCode.CFG_001,
            message="telegram getUpdates conflict — another consumer or a webhook is set",
            details=details,
        )
    elif status == TOO_MANY_REQUESTS:
        parameters = body.get("parameters") if isinstance(body, dict) else None
        retry_after = parameters.get("retry_after") if isinstance(parameters, dict) else None
        if _is_int(retry_after):
            details["retry_after_s"] = retry_after
        error = AaestroError(
            category=ErrorCategory.RATE_LIMIT,
            code=ErrorCode.CHAN_002,
            message="telegram rate limited the bot",
            retryable=True,
            details=details,
        )
    # 2xx 인데 JSON 이 아닌 것 (프록시의 200 HTML 등) 도 일시 장애로 본다
    elif (isinstance(status, int) and status >= httpx.codes.INTERNAL_SERVER_ERROR) or (
        response.is_success and not_json
    ):
        error = AaestroError(
            category=ErrorCategory.NETWORK,
            code=ErrorCode.NET_001,
            message="telegram is unavailable",
            retryable=True,
            details=details,
        )
    elif response.is_success:
        error = _malformed(method)
    else:
        error = AaestroError(
            category=ErrorCategory.VALIDATION,
            code=ErrorCode.VAL_002,
            message="telegram refused the request",
            details=details,
        )
    raise error


def _transport(
    category: ErrorCategory, code: ErrorCode, method: str, err: Exception
) -> AaestroError:
    return AaestroError(
        category=category,
        code=code,
        message="telegram bot api is unreachable",
        retryable=True,
        details={"method": method, "cause": type(err).__name__},
    )


def _invalid(message: str) -> AaestroError:
    return AaestroError(category=ErrorCategory.VALIDATION, code=ErrorCode.VAL_002, message=message)


def _malformed(method: str) -> AaestroError:
    return AaestroError(
        category=ErrorCategory.VALIDATION,
        code=ErrorCode.VAL_002,
        message="telegram response has an unexpected shape",
        details={"method": method},
    )
