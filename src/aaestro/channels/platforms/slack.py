"""Slack adapter over Socket Mode — events in over a WebSocket, replies out over the Web API.

Slack Socket Mode adapter. 이벤트는 ``apps.connections.open`` 이 준 WebSocket 으로 받고, 응답은
``chat.postMessage`` 로 보낸다. 앱 토큰 (``xapp-``) 은 연결 열기에만, 봇 토큰 (``xoxb-``) 은
전송에만 쓴다. 토큰 · wss URL (연결 티켓이 들어 있다) · 메시지 본문은 에러 · 로그에 싣지 않는다.
"""

from __future__ import annotations

import asyncio
import json
from typing import TYPE_CHECKING, Any

import httpx
import structlog
from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import WebSocketException

from aaestro.channels.platforms.base import (
    InboundMessage,
    OutboundMessage,
    check_buttons,
)
from aaestro.core.errors import (
    NETWORK_RETRY,
    AaestroError,
    ErrorCategory,
    ErrorCode,
    require_encodable,
)
from aaestro.core.startup import bearer_headers
from aaestro.resilience import retrying

if TYPE_CHECKING:
    import random
    from collections.abc import Awaitable, Callable, Mapping

    from aaestro.core.channel import ChannelManifest

API_BASE = "https://slack.com/api"
HTTP_TIMEOUT_S = 10.0
MAX_TEXT_CHARS = 4000
"""``chat.postMessage`` 의 권장 상한 — 이스케이프로 늘어난 본문도 이 안으로 자른다."""
MAX_LABEL_UNITS = 75
"""Block Kit 버튼 텍스트 상한."""
MAX_SECTION_CHARS = 3000
"""Block Kit section 텍스트 상한 — 넘는 본문은 section 여럿으로 나눈다."""
AUTH_ERRORS = frozenset(
    {"invalid_auth", "not_authed", "token_revoked", "token_expired", "account_inactive",
     "missing_scope", "not_allowed_token_type"}
)  # fmt: skip
"""자격이 틀린 ``ok: false`` — 재시도해도 같다 (CFG_002). 이 집합의 이름만 details 에 싣는다."""
LINK_DISABLED = "link_disabled"
RECONNECT_PAUSE_S = 1.0
"""재연결마다 쉬는 시간 — 곧바로 끊는 서버에 ``apps.connections.open`` 을 쉬지 않고 부르지 않게."""
MAX_IDLE_RECONNECTS = 5
"""봉투를 하나도 받지 못한 채 이어진 재연결의 상한 — 넘으면 retryable ``NET_001`` 을 올린다."""
"""Socket Mode 가 앱에서 꺼졌다는 disconnect 사유 — 다시 연결해도 같다."""
_ESCAPES = str.maketrans({"&": "&amp;", "<": "&lt;", ">": "&gt;"})


class SlackAdapter:
    """Socket Mode connection for one channel declaration.

    채널 선언 하나의 Slack 연결. 확인 (envelope ack) 은 계약대로 다음 ``receive`` 가 보낸다.
    끊김 · ``disconnect`` 는 adapter 안에서 ``NETWORK_RETRY`` 로 다시 연결하고, 소진하면 그 에러를
    올린다 (게이트웨이가 죽고 컨테이너가 재시작한다).

    Args:
        app_token: App-level token (``xapp-``) for ``apps.connections.open``.
        bot_token: Bot token (``xoxb-``) for ``chat.postMessage``.
        channel: Channel name for log context.
        transport: httpx transport — tests pass ``httpx.MockTransport``.
        api_base: Web API base URL.
        insecure_ws: Accept a ``ws://`` URL — tests only; production takes ``wss://`` only.
        sleep: Reconnect wait — tests pass a no-op.
        rng: Reconnect jitter randomness.
    """

    platform = "slack"
    replies_nest = False

    def __init__(
        self,
        app_token: str,
        bot_token: str,
        *,
        channel: str | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        api_base: str = API_BASE,
        insecure_ws: bool = False,
        sleep: Callable[[float], Awaitable[None]] | None = None,
        rng: random.Random | None = None,
    ) -> None:
        self._app_token = app_token
        self._bot_token = bot_token
        self._http = httpx.AsyncClient(
            base_url=api_base.rstrip("/"), transport=transport, timeout=HTTP_TIMEOUT_S
        )
        self._insecure_ws = insecure_ws
        self._sleep = sleep
        self._rng = rng
        self._ws: ClientConnection | None = None
        self._unacked: str | None = None
        self._idle_reconnects = 0
        self._closed = False
        context = {"platform": self.platform} | ({} if channel is None else {"channel": channel})
        self._log = structlog.get_logger(__name__).bind(**context)

    def __repr__(self) -> str:
        return "SlackAdapter()"

    async def connect(self) -> None:
        """Open the Socket Mode connection.

        Raises:
            AaestroError: CONFIG/``CFG_002`` for a refused app token, NETWORK/``NET_001`` or
                TIMEOUT/``NET_002`` otherwise.
        """
        self._ws = await self._open()

    async def receive(self) -> InboundMessage:
        """Acknowledge the previous envelope, then block until the next human message.

        Raises:
            AaestroError: ``CFG_002`` when Socket Mode is disabled, or the last reconnect
                failure once ``NETWORK_RETRY`` is exhausted.
        """
        while True:
            self._ensure_open()
            if self._ws is None:
                raise RuntimeError("connect() must run before receive()")
            ws = self._ws
            envelope, self._unacked = self._unacked, None
            try:
                if envelope is not None:
                    # 실패하면 확인되지 않은 채 남는다 — Slack 이 다시 보내고 inbox 가 거른다
                    await ws.send(json.dumps({"envelope_id": envelope}))
                raw = await ws.recv()
            except WebSocketException as err:
                self._log.warning("slack socket lost, reconnecting", cause=type(err).__name__)
                await self._reconnect()
                continue
            frame = _frame(raw)
            if frame is None:
                self._log.warning("slack frame skipped", reason="unparseable")
                continue
            kind = frame.get("type")
            if kind == "hello":
                continue
            if kind == "disconnect":
                await self._on_disconnect(frame.get("reason"))
                continue
            envelope_id = frame.get("envelope_id")
            if not isinstance(envelope_id, str):
                self._log.warning("slack frame skipped", reason="no_envelope")
                continue
            self._idle_reconnects = 0
            message, reason = _message(frame)
            if message is None:
                self._log.debug("slack envelope skipped", reason=reason)
                self._unacked = envelope_id  # 돌려주지 않는 봉투는 루프 처음에서 바로 확인한다
                continue
            self._unacked = envelope_id
            return message

    async def send(self, message: OutboundMessage) -> str:
        """Post the text as plain text; the adapter does not retry (a post has side effects).

        Returns:
            The posted message ``ts``.

        Raises:
            AaestroError: RATE_LIMIT/``CHAN_002`` on 429, ``CFG_002`` for a refused bot token,
                ``NET_001`` / ``NET_002`` otherwise.
        """
        body: dict[str, Any] = {
            "channel": message.chat,
            "text": _escaped(message.text),
            "mrkdwn": False,
            "parse": "none",
        }
        if message.buttons:
            check_buttons(message.buttons)
            body["blocks"] = _blocks(message.text, message.buttons)
        # 빈 앵커는 thread 밖 DM 의 최상위 회신이다 (#1166)
        if message.reply_to:
            body["thread_ts"] = message.reply_to
        answer = await self._call("chat.postMessage", self._bot_token, body)
        ts = answer.get("ts")
        if not isinstance(ts, str):
            raise _unexpected("chat.postMessage")
        return ts

    def fits(self, text: str) -> bool:
        return len(text.translate(_ESCAPES)) <= MAX_TEXT_CHARS

    async def close(self) -> None:
        """Close idempotently without acknowledging the last envelope."""
        if self._closed:
            return
        self._closed = True
        self._unacked = None
        try:
            await self._drop_socket()
        finally:
            await self._http.aclose()

    async def _on_disconnect(self, reason: object) -> None:
        if reason == LINK_DISABLED:
            raise AaestroError(
                category=ErrorCategory.CONFIG,
                code=ErrorCode.CFG_002,
                message="slack socket mode is disabled for this app",
                details={"slack_reason": LINK_DISABLED},
            )
        # warning · refresh_requested · 모르는 사유 — 새 URL 로 다시 연결한다
        self._log.info("slack asked to reconnect")
        await self._reconnect()

    async def _reconnect(self) -> None:
        self._ensure_open()
        await self._drop_socket()
        self._idle_reconnects += 1
        if self._idle_reconnects > MAX_IDLE_RECONNECTS:
            raise AaestroError(
                category=ErrorCategory.NETWORK,
                code=ErrorCode.NET_001,
                message="slack socket keeps dropping",
                retryable=True,
            )
        await (self._sleep or asyncio.sleep)(RECONNECT_PAUSE_S)
        self._ensure_open()
        self._ws = await retrying(
            NETWORK_RETRY, self._open, sleep=self._sleep, rng=self._rng, platform=self.platform
        )
        if self._closed:  # 여는 사이 close() 가 왔다 — 새 소켓을 남기지 않는다
            await self._drop_socket()
            self._ensure_open()

    def _ensure_open(self) -> None:
        if self._closed:
            raise RuntimeError("adapter is closed")

    async def _drop_socket(self) -> None:
        ws, self._ws = self._ws, None
        if ws is None:
            return
        try:
            await ws.close()
        except (OSError, WebSocketException) as err:
            # 버리는 연결이다 — 닫기 실패는 새 연결 · 종료를 막지 않는다
            self._log.debug("slack socket close failed", cause=type(err).__name__)

    async def _open(self) -> ClientConnection:
        answer = await self._call("apps.connections.open", self._app_token, None)
        url = answer.get("url")
        allowed = ("wss://", "ws://") if self._insecure_ws else ("wss://",)
        if not isinstance(url, str) or not url.startswith(allowed):
            raise _unexpected("apps.connections.open")
        try:
            # websockets 기본값 그대로 — 환경 변수 proxy · open_timeout 10초 · max_size 1 MiB
            return await connect(url)
        except TimeoutError as err:
            raise _network(ErrorCode.NET_002, "slack socket did not open in time", err) from None
        except (OSError, WebSocketException) as err:
            # 원인 문자열이 URL (티켓) 을 실을 수 있어 체인을 끊고 종류만 남긴다
            raise _network(ErrorCode.NET_001, "slack socket could not be opened", err) from None

    async def _call(
        self, method: str, token: str, body: Mapping[str, Any] | None
    ) -> dict[str, Any]:
        headers = bearer_headers(token)
        content = None
        if body is not None:
            require_encodable(body, message="slack request body cannot be encoded")
            content = json.dumps(body, ensure_ascii=False).encode()
            headers["content-type"] = "application/json; charset=utf-8"
        try:
            response = await self._http.post(f"/{method}", content=content, headers=headers)
        except httpx.TimeoutException as err:
            raise _network(ErrorCode.NET_002, f"slack {method} timed out", err) from None
        except httpx.HTTPError as err:
            raise _network(ErrorCode.NET_001, f"slack {method} is unreachable", err) from None
        status = response.status_code
        if status == httpx.codes.TOO_MANY_REQUESTS:
            raise AaestroError(
                category=ErrorCategory.RATE_LIMIT,
                code=ErrorCode.CHAN_002,
                message=f"slack {method} is rate limited",
                retryable=True,
                details={"http_status": str(status)},
            )
        try:
            answer = response.json()
        except ValueError:
            answer = None
        if status != httpx.codes.OK or not isinstance(answer, dict):
            raise _unexpected(method, http_status=str(status))
        if answer.get("ok") is True:
            return answer
        slack_error = answer.get("error")
        if slack_error in AUTH_ERRORS:
            raise AaestroError(
                category=ErrorCategory.CONFIG,
                code=ErrorCode.CFG_002,
                message=f"slack refused the token for {method}",
                details={"slack_error": slack_error},
            )
        raise AaestroError(
            category=ErrorCategory.NETWORK,
            code=ErrorCode.NET_001,
            message=f"slack {method} failed",
            # 연결 열기는 다시 해 볼 일이지만, 전송의 거절 (channel_not_found 류) 은 영구다
            retryable=method == "apps.connections.open",
        )


def slack_adapter(
    channel: ChannelManifest, secrets: Mapping[str, str], **options: Any
) -> SlackAdapter:
    """Build the adapter for a declaration — ``secrets`` holds ``app`` and ``bot``.

    선언 하나의 adapter 를 만든다. ``options`` 는 테스트용 주입 (``SlackAdapter`` 의 키워드 인자).
    """
    return SlackAdapter(secrets["app"], secrets["bot"], channel=channel.name, **options)


def _frame(raw: str | bytes) -> dict[str, Any] | None:
    if isinstance(raw, bytes):
        return None
    try:
        frame = json.loads(raw)
    except (ValueError, RecursionError):  # 깊은 중첩은 RecursionError 로 온다
        return None
    return frame if isinstance(frame, dict) else None


def _message(frame: dict[str, Any]) -> tuple[InboundMessage | None, str]:
    """The human message in an envelope, or ``None`` and a closed-set skip reason."""
    if frame.get("type") == "interactive":
        return _press(frame)
    if frame.get("type") != "events_api":
        return None, "not_events_api"
    payload = frame.get("payload")
    if not isinstance(payload, dict):
        return None, "not_message"
    event = payload.get("event")
    if not isinstance(event, dict) or event.get("type") != "message":
        return None, "not_message"
    # subtype 이 있으면 사람이 새로 쓴 메시지가 아니다 (편집 · 삭제 · 봇 · 입장)
    if "subtype" in event:
        return None, "subtype"
    # 봇 (자기 회신 포함) 의 글 — 다시 받으면 루프 · denied 지표 오염
    if "bot_id" in event:
        return None, "from_bot"
    if "user" not in event:
        return None, "no_user"
    values = (payload.get("team_id"), event.get("channel"),
              event.get("user"), event.get("text"), event.get("ts"))  # fmt: skip
    strings = [value for value in values if isinstance(value, str)]
    if len(strings) != len(values):
        return None, "malformed"
    team, chat, user, text, ts = strings
    if not text:
        return None, "empty_text"
    thread = event.get("thread_ts")
    anchor = thread if isinstance(thread, str) else ts
    direct = event.get("channel_type") == "im"
    return InboundMessage(
        platform="slack",
        # envelope_id 가 아니라 메시지 신원 — 재전달이 새 envelope 으로 와도 같은 키
        delivery_key=f"{team}:{chat}:{ts}",
        session_key=_session_key(chat, thread, anchor, direct=direct),
        chat=chat,
        user=user,
        is_direct=direct,
        text=text,
        reply_to=_reply_anchor(thread, anchor, direct=direct),
        # thread 뿌리 자신도 thread_ts 를 실을 수 있다 (자기 ts) — 답글이 아니다
        replied_to=thread if isinstance(thread, str) and thread != ts else None,
    ), ""


def _session_key(chat: str, thread: object, anchor: str, *, direct: bool) -> str:
    """thread 는 그 thread 가, thread 밖의 DM 은 대화 전체가, 채널 최상위 메시지는 그 메시지를
    뿌리로 하는 thread 가 세션이다 (#1166)."""
    if not isinstance(thread, str) and direct:
        return chat
    return f"{chat}:{anchor}"


def _reply_anchor(thread: object, anchor: str, *, direct: bool) -> str:
    """thread 밖 DM 은 대화 전체가 세션이라 최상위로 답한다 (빈 앵커) — 그 메시지의 thread 에 달면
    거기서 이어 말한 글이 다른 세션이 된다."""
    return "" if not isinstance(thread, str) and direct else anchor


def _press(frame: dict[str, Any]) -> tuple[InboundMessage | None, str]:
    """The button press in an ``interactive`` envelope (``block_actions``), or a skip reason."""
    payload = frame.get("payload")
    if not isinstance(payload, dict) or payload.get("type") != "block_actions":
        return None, "not_block_actions"
    user, team, channel = payload.get("user"), payload.get("team"), payload.get("channel")
    container, message = payload.get("container"), payload.get("message")
    actions = payload.get("actions")
    # 조직 설치 앱은 team 이 null — user.team_id 로 물러나고 없으면 빈 값 (키는 채널 · ts 가 가른다)
    if not (isinstance(user, dict) and isinstance(channel, dict)
            and isinstance(container, dict) and isinstance(actions, list) and actions
            and isinstance(actions[0], dict)):  # fmt: skip
        return None, "malformed"
    thread = message.get("thread_ts") if isinstance(message, dict) else None
    action = actions[0]
    if action.get("type") != "button":  # overflow · select 등은 버튼 입력이 아니다
        return None, "not_button"
    team_id = (team if isinstance(team, dict) else user).get(
        "id" if isinstance(team, dict) else "team_id"
    )
    team_id = team_id if isinstance(team_id, str) else ""
    values = (channel.get("id"), user.get("id"), container.get("message_ts"),
              action.get("value"), action.get("action_ts"))  # fmt: skip
    strings = [value for value in values if isinstance(value, str) and value]
    if len(strings) != len(values):
        return None, "malformed"
    chat, user_id, message_ts, value, action_ts = strings
    anchor = thread if isinstance(thread, str) else message_ts
    # block_actions 에는 channel_type 이 없다 — DM id 는 D 로 시작
    direct = chat.startswith("D")
    return InboundMessage(
        platform="slack",
        # 같은 눌림의 재전달은 새 envelope 이어도 같은 키 — action_ts 가 눌림마다 다르다
        delivery_key=f"{team_id}:{chat}:{message_ts}:{action_ts}",
        session_key=_session_key(chat, thread, anchor, direct=direct),
        chat=chat,
        user=user_id,
        is_direct=direct,
        text="",
        reply_to=_reply_anchor(thread, anchor, direct=direct),
        button=value,
    ), ""


def _blocks(text: str, buttons: tuple[Any, ...]) -> list[dict[str, Any]]:
    """Sections + one actions block; ``action_id`` is the index, the value is opaque."""
    labels = [button.label.translate(_ESCAPES) for button in buttons]
    if any(
        len(label) > MAX_LABEL_UNITS for label in labels
    ):  # 이스케이프로 늘어난 라벨도 자르지 않는다
        raise AaestroError(
            category=ErrorCategory.VALIDATION,
            code=ErrorCode.VAL_002,
            message="channel buttons exceed the platform limits",
        )
    elements = [
        {
            "type": "button",
            "action_id": f"b{index}",
            "text": {"type": "plain_text", "text": label},
            "value": button.value,
        }
        for index, (button, label) in enumerate(zip(buttons, labels, strict=True))
    ]
    actions = {"type": "actions", "elements": elements}
    if not text:  # section 텍스트는 최소 1자 — 본문이 없으면 버튼만 보낸다
        return [actions]
    # blocks 가 있으면 Slack 은 최상위 text 를 보이지 않는다 — 같은 본문을 전부 section 에 싣는다
    sections = []
    rest = _escaped(text)
    while rest:
        part = _prefix(rest, MAX_SECTION_CHARS)
        sections.append({"type": "section", "text": {"type": "plain_text", "text": part}})
        rest = rest[len(part) :]
    return [*sections, actions]


def _escaped(text: str) -> str:
    return _prefix(text.translate(_ESCAPES), MAX_TEXT_CHARS)


def _prefix(escaped: str, limit: int) -> str:
    if len(escaped) <= limit:
        return escaped
    cut = escaped[:limit]
    amp = cut.rfind("&")
    # 엔티티 (&amp; 등) 가 반쪽으로 잘리지 않게 — 닫는 ';' 없는 꼬리 '&…' 를 떼어 낸다
    return cut[:amp] if amp != -1 and ";" not in cut[amp:] else cut


def _network(code: ErrorCode, message: str, err: BaseException) -> AaestroError:
    category = ErrorCategory.TIMEOUT if code == ErrorCode.NET_002 else ErrorCategory.NETWORK
    return AaestroError(
        category=category, code=code, message=message, retryable=True,
        details={"cause": type(err).__name__},
    )  # fmt: skip


def _unexpected(method: str, **details: str) -> AaestroError:
    return AaestroError(
        category=ErrorCategory.NETWORK,
        code=ErrorCode.NET_001,
        message=f"slack {method} answered in an unexpected shape",
        retryable=True,
        details=details,
    )
