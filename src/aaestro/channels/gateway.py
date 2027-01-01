"""One channel's gateway loop — receive, record, then hand the message to a session.

채널 하나의 게이트웨이. 받은 메시지를 기록한 뒤 곧바로 다음 메시지를 받고 (adapter 의 확인 계약),
처리 (대화의 control plane 세션에 메시지 넘기기, #1166) 는 receive 루프 밖의 작업자가 한다.
세션의 이력 · 큐 · run 은 control plane 이 맡고 게이트웨이는 대화 → 세션 id 만 쥔다. run 의 결말과
에이전트의 답은 별도 감시 태스크가 control plane 을 폴링해 묶인 대화로 보낸다 (at-most-once).
메시지 본문은 신뢰하지 않는 입력이다 — 바인딩의 ``input_key`` 값으로만 가고, 로그 · 에러 ·
라벨에는 길이만 싣는다.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import functools
import json
import time
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import structlog

from aaestro.channels.platforms.base import Button, OutboundMessage
from aaestro.channels.store import (
    CLOSED,
    RETRY,
    SEND_FAILED,
    SENDING,
    SENT,
    RatingPrompt,
    channel_message_id,
)
from aaestro.core.errors import (
    NETWORK_RETRY,
    AaestroError,
    ErrorCategory,
    ErrorCode,
    require_encodable,
)
from aaestro.core.identifiers import identifier_problem
from aaestro.resilience import retrying

if TYPE_CHECKING:
    import random
    from collections.abc import AsyncIterator, Awaitable, Callable

    # `handle` 이 메시지를 닫은 뒤에 보낼 대화 안내 — 닫은 쪽만 보낸다
    _Notices = list[Callable[[], Awaitable[None]]]

    from aaestro.channels.control_client import ControlClient
    from aaestro.channels.platforms.base import Adapter, InboundMessage
    from aaestro.channels.store import ChannelStore, RunWatch, TurnWatch
    from aaestro.core.channel import Binding, BindingTarget, ChannelManifest
    from aaestro.observability.metrics import Metrics

MAX_CONCURRENT_MESSAGES = 4
"""채널 하나가 동시에 처리하는 메시지 수 — 느린 control plane 호출 하나가 나머지를 막지 않게."""
MAX_REPLY_CHARS = 3500
"""응답 길이 상한 — 플랫폼 한 메시지 상한 (Telegram 4096자) 아래로 여유를 둔다."""
FAILURE_NOTICE = "The request could not be completed{code}."
"""요청이 실패했을 때 대화에 보내는 안내 — 코드는 ``ErrorCode`` 멤버일 때만 싣는다 (run 결과의
코드는 에이전트가 쓴 값일 수 있다). 에러 message · details · 본문은 싣지 않는다."""
STEER_ACCEPTED_NOTICE = "Your message was passed to the task in progress."
"""진행 중 run 에 메시지가 steer 로 접수됐을 때 (반영은 다음 턴 경계다)."""
STEER_UNAVAILABLE_NOTICE = (
    "The task in progress cannot take your message right now; it was not started as a new request."
)
"""steer 를 보낼 수 없었을 때 (승인 대기 · 노드 사이 · 미지원) — control plane 은 새 run 을 띄우지
않는다."""
NOT_DEPLOYED_NOTICE = "The target of this channel is not deployed right now."
"""대상 배포가 없을 때 대화에 보내는 고정 안내 — control plane 의 응답 내용은 싣지 않는다."""
NOT_DEPLOYED_CODES = frozenset({ErrorCode.NF_001, ErrorCode.RT_010})
"""배포가 없거나 (``NF_001``) 하나로 정해지지 않는 (``RT_010``) 경우 — 안내 + WARN 한 번."""
RUN_POLL_INTERVAL_S = 5.0
"""감시 시작 직후 run 의 상태를 묻는 주기 — 확실한 미수신 재전송도 이 주기를 따른다."""
RUN_POLL_BACKOFF_AFTER_S = 60.0
"""감시를 시작하고 이만큼이 지난 run 부터 묻는 간격을 늘린다 — 그 전에는 매 주기 묻는다."""
RUN_POLL_MAX_INTERVAL_S = 60.0
"""늘어난 간격의 상한 — 끝나지 않는 run (service · 긴 승인 대기) 도 이 간격으로 계속 본다."""
STORE_RETENTION = timedelta(days=7)
"""끝난 저장소 행의 보존 기간 — 플랫폼 재전달 창 (Slack 은 분 단위, Telegram 은 미확인
update 24시간) 보다 길어 지운 키의 메시지가 다시 오지 않는다. 그 창을 넘는 재전달은
새 메시지로 처리된다 (보장 밖)."""
STORE_PRUNE_INTERVAL_S = 3600.0
"""저장소 정리를 도는 주기."""
PENDING_RETRY_INTERVAL_S = 60.0
"""pending 으로 남은 메시지 (control plane 일시 장애 · 매핑 쓰기 실패) 를 실행 중에 다시 처리하는
간격. 한 번의 처리는 세션 만들기 · 보내기와 재배포 교체 분기의 만들기 · 보내기가 각각
POST_RETRY 3번이라 많아야 12번 부르므로 메시지 하나가 control plane 을 두드리는 것은 분당
12번까지다 — 재시도 대기 (1초 · 2초) 보다 충분히 길고, 회복 뒤 메시지는 1분 안에 들어간다."""
PENDING_MAX_AGE_S = 3600.0
"""받은 뒤 (inbox ``received_at`` — 저장소 시계) 이만큼 지나도 pending 인 메시지는 다시 보내지
않는다 — 재처리가 끝없이 control plane 을 두드리지 않고, 재시작 뒤 오래된 메시지가 늦게 run 이
되지 않게. 큐에 넣은 뒤 (작업자 · 대화 잠금 대기, 재시도 중) 상한을 넘긴 재처리 메시지도 보내기
직전에 다시 보고 보내지 않는다. 닫기 전에 그 메시지를 처음 보낸 세션 (inbox ``session_id``) 에
그 ``message_id`` 의 턴이 있는지 확인해 있으면 감시를 걸고 done, 없으면 실패로 닫는다
(`_settle_stale`). 재시작해도 다시 세지 않는다. 처음 보낸 세션에 턴이 없으면 세션 조회의
``carried_to`` 로 이어받은 세션을 ``CARRY_CHAIN_MAX`` 까지 따라가 찾는다 — 그 메시지 자신의 보내기가
조용한 세션을 넘겨 뒤 세션에 턴이 생기고 응답을 모두 잃었어도 감시가 걸린다. 기록한 세션이 401 이면
같은 주기 (재처리 · 이어지는 poll_runs 회차) 에 토큰을 증명한 조회가 있거나, 없으면 인증 확인
(``GET /v1/auth``) 이 성공할 때만 세션 없음으로 보고 실패로 닫는다."""
CARRY_CHAIN_MAX = 8
"""상한 확인이 따라가는 이어받은 세션의 수 — 세션은 조용해질 때마다 하나씩 이어받으므로 상한
(1시간) 안의 사슬은 짧다. 순환 · 끝없는 사슬이 한 메시지의 확인을 끝없이 늘리지 않게 묶는다."""
TRUNCATED_MARK = "\n(truncated)"
"""run 결과 · direct 회신이 ``MAX_REPLY_CHARS`` · 플랫폼 한도 (``fits``) 를 넘어 잘렸다는 표시."""
RESULT_MISSING_NOTICE = "The run completed, but its result is not available."
"""완료된 run 의 state 에 ``result_key`` 값이 없을 때 (state 를 읽지 못함 · 키 없음 · null)."""
RUN_ENDED = frozenset({"completed", "failed", "stopped", "halted"})
"""감시를 끝내는 run 상태 — completed · failed 만 보낼 수 있고 나머지는 보내지 않고 닫는다."""
UNSENT_CAUSES = frozenset({"ConnectError", "ConnectTimeout"})
"""adapter 전송 실패의 ``details.cause`` 중 요청이 나가지 않은 것 (연결 수립 전 실패)."""
WAITING = "waiting_human"
APPROVAL_REQUEST = "approval_request"
VERDICTS = frozenset({"approve", "reject"})
DECISION_ACCEPTED = "Decision recorded: {verdict}."
ALREADY_DECIDED_NOTICE = "This approval has already been decided."
RUN_RESULT = "run_result"
FEEDBACK_PROMPT = "feedback_prompt"
FEEDBACK_PROMPT_TEXT = "The run completed. How was the result?"
"""결과 전달 없이 ``feedback_prompt`` 만 선언했을 때 평가 버튼을 붙이는 글."""
RATINGS = {"rate-up": "up", "rate-down": "down"}
"""평가 버튼 값의 접두 → control plane 의 평가 값."""
RATABLE_STATES = frozenset({SENDING, SENT, SEND_FAILED})
"""플랫폼이 받았을 수 있는 전달 상태 — 그 밖에서는 평가 버튼이 정상적으로 존재할 수 없다."""
RATING_ACCEPTED = "Rating recorded: {rating}. Reply to this message to add a comment."
RATING_REFUSED_NOTICE = "This run does not take ratings."
RATING_FAILED_NOTICE = "Your rating may not have been recorded."
COMMENT_ACCEPTED = "Comment recorded."
COMMENT_REFUSED_NOTICE = (
    "Your comment was not recorded: it must be at most 1000 characters without control characters."
)
COMMENT_FAILED_NOTICE = "Your comment may not have been recorded."
IGNORED_TURN = "ignored"
SUBMISSION_IGNORE = "submission"
"""턴의 ``ignored_by`` 중 실패 — run 이 되지 못한 제출 (control plane ``IgnoreCause``)."""
SESSION_CLOSED = "closed"
"""세션 GRAPH_006 의 ``details.reason`` 중 닫힘을 확인한 답 (control plane ``_not_open``)."""
DONE_TURN = "done"
ASSISTANT = "assistant"
POST_RETRY = dataclasses.replace(NETWORK_RETRY, retryable_categories=tuple(ErrorCategory))
"""세션 만들기 · 메시지 보내기의 재시도 — retryable 이면 카테고리와 무관하다. 보내기는 같은
``message_id`` 라 다시 보내도 같은 턴이다 (control plane 의 retryable 제출 실패 ``STOR_003`` 은
턴을 큐로 되돌리고 오류를 올린다)."""
METRIC = "aaestro_channel_messages_total"
INBOUND, OUTBOUND = "inbound", "outbound"
COMPLETED, DENIED, FAILED = "completed", "denied", "failed"
_EXPOSED = ((INBOUND, COMPLETED), (INBOUND, DENIED), (INBOUND, FAILED),
            (OUTBOUND, COMPLETED), (OUTBOUND, FAILED))  # fmt: skip


def surely_not_received(err: BaseException) -> bool:
    """Whether a failed send certainly never reached the platform — only those are resent.

    429 (``CHAN_002``) 와 연결 수립 전 실패만 참이다. timeout · 응답 뒤 거절 등은 플랫폼이 받았을 수
    있어 다시 보내지 않는다 (at-most-once).
    """
    return isinstance(err, AaestroError) and (
        err.code == ErrorCode.CHAN_002 or err.details.get("cause") in UNSENT_CAUSES
    )


def _session_gone(err: AaestroError) -> bool:
    """매핑한 세션에 더는 보낼 수 없는가 — 닫혔고 이어받은 세션이 없거나 (``GRAPH_006`` 의 사유
    ``closed``) 채널 토큰에 닫혀 있다 (401 — 지워진 세션. control plane 은 모르는 세션도 같은 401
    로 답한다). 판정은 ``details.reason`` 으로 한다 — 넘기기 경합으로 상한을 다 쓴 GRAPH_006
    (``contended``) 과 열린 세션에서 제출이 낸 run 의 GRAPH_006 (사유 없음) 은 세션 없음이 아니다 —
    새 세션에 다시 보내면 run 이 둘이 된다."""
    closed = err.code == ErrorCode.GRAPH_006 and err.details.get("reason") == SESSION_CLOSED
    return closed or (err.code == ErrorCode.ACC_001 and err.details.get("http_status") == "401")


def _refused(err: AaestroError) -> bool:
    """채널 토큰의 401 — 모르는 run · 세션과 토큰 오설정 · 회전이 같은 답이다."""
    return err.code == ErrorCode.ACC_001 and err.details.get("http_status") == "401"


def _unknown_run(err: AaestroError) -> bool:
    """채널 토큰에 보이지 않는 run — 없거나 (``NF_001``) 모르는 run 의 401 (#1080 의 run 범위)."""
    return err.code == ErrorCode.NF_001 or _refused(err)


def _authenticated(err: AaestroError) -> bool:
    """채널 토큰이 통한 control plane 의 답인가 — 401 · 403 이 아닌 typed 4xx 만 (인증 뒤에 나온다).

    timeout · 연결 실패 · 5xx (앞단 프록시 · 내부 오류) · 응답 모양 오류는 토큰을 증명하지 않는다.
    형식 없는 4xx (앞단 프록시의 404 · 429 등) 는 control_client 가 ``GRAPH_001`` 로 만든다 — 그
    코드는 근거로 치지 않는다 (typed ``GRAPH_001`` 도 빠진다 — 닫지 않는 쪽으로만 틀린다).
    """
    status = err.details.get("http_status")
    return (
        isinstance(status, str)
        and status.isdigit()
        and 400 <= int(status) < 500
        and status not in ("401", "403")
        and err.code != ErrorCode.GRAPH_001
    )


def _turn_of(view: dict[str, Any], message_id: str) -> dict[str, Any] | None:
    """The turn of ``message_id`` in a session view, if any."""
    turns = (t for t in view.get("turns") or () if isinstance(t, dict))
    return next((t for t in turns if t.get("message_id") == message_id), None)


def _failed_submission(turn: dict[str, Any]) -> bool:
    """ignored 턴이 run 이 되지 못한 제출인가 — control plane 이 턴에 남긴 사유로 가른다.

    사유가 없거나 모르는 값 (옛 control plane · 옛 행) 은 실패가 아니다 — 의도된 무시
    (``followup``) 에 실패 안내를 보내지 않는 쪽을 택한다.
    """
    return turn.get("state") == IGNORED_TURN and turn.get("ignored_by") == SUBMISSION_IGNORE


class _PastCap(Exception):  # noqa: N818 — 예외가 아니라 갈림길의 신호다
    """재처리 메시지가 보내기 직전에 상한을 넘겼다 — 보내지 않고 `_settle_stale` 로 간다."""


def _unexpected_shape() -> AaestroError:
    return AaestroError(
        category=ErrorCategory.RUNTIME,
        code=ErrorCode.GRAPH_001,
        message="control plane response has an unexpected shape",
    )


def _signature(gate: dict[str, Any]) -> str:
    """Identity of one wait from a run view's ``pending`` or a ``/gate`` answer (no gate id in the
    former) — the node, the pass and the moment it started waiting."""
    return f"{gate.get('node_id')}|{gate.get('iteration')}|{gate.get('requested_at')}"


def _truncated(text: str, fits: Callable[[str], bool]) -> str:
    """``text`` as is when it fits, else its longest prefix that fits together with the mark."""
    if fits(text):
        return text
    # 어댑터가 다시 자르면 표시가 사라진다 — 표시까지 들어가는 가장 긴 접두사 (이진 탐색)
    low, high = 0, len(text)
    while low < high:
        mid = (low + high + 1) // 2
        if fits(text[:mid] + TRUNCATED_MARK):
            low = mid
        else:
            high = mid - 1
    return text[:low] + TRUNCATED_MARK


class Gateway:
    """Runs one channel declaration over one adapter.

    채널 선언 하나를 adapter 하나로 돈다. 저장소 · control plane 클라이언트는 프로세스의 것을
    함께 쓴다.

    Args:
        channel: The channel declaration.
        adapter: The platform connection.
        store: Inbox dedup, conversation → session map and delivery watches.
        control: Control plane client (channel token).
        metrics: Metrics holder.
        sleep: Retry wait — tests pass a no-op.
        rng: Retry jitter randomness.
        poll_sleep: Wait between run polls.
        clock: Monotonic clock for the per-run poll interval and the prune schedule.
        ui_url: UI address put in approval notices (``None`` leaves the link out).
    """

    def __init__(
        self,
        channel: ChannelManifest,
        adapter: Adapter,
        store: ChannelStore,
        control: ControlClient,
        metrics: Metrics,
        *,
        sleep: Callable[[float], Awaitable[None]] | None = None,
        rng: random.Random | None = None,
        poll_sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        clock: Callable[[], float] = time.monotonic,
        ui_url: str | None = None,
    ) -> None:
        self._channel = channel
        self._adapter = adapter
        self._store = store
        self._control = control
        self._sleep = sleep
        self._rng = rng
        self._poll_sleep = poll_sleep
        self._clock = clock
        # 감시 키 (run id · ``turn:<세션>:<seq>``) → (감시 시작, 현재 간격, 다음 조회). 메모리뿐이라
        # 재시작하면 모든 감시가 5초부터 다시 센다 (의도)
        self._polls: dict[str, tuple[float, float, float]] = {}
        self._next_prune: float | None = None
        self._next_pending: float | None = None
        # 큐에 있거나 처리 중인 메시지 (delivery_key) — 재처리가 같은 메시지를 두 번 넣지 않게.
        # 큐에 넣을 때 더하고 처리가 끝나면 (어떤 결말이든) 뺀다.
        # shortcut: 프로세스 메모리, 게이트웨이를 여럿 띄우려면 저장소 임대로
        self._inflight: set[str] = set()
        # 그중 재처리가 다시 넣은 것 — 보내기 직전에 상한을 다시 본다 (새 메시지는 보지 않는다)
        self._requeued: set[str] = set()
        self._queue: asyncio.Queue[InboundMessage] = asyncio.Queue()
        # 대화 (session_key) 마다의 순서 잠금과 기다리는 수 — 쓰이지 않게 되면 지운다
        self._order: dict[str, tuple[asyncio.Lock, int]] = {}
        # 이 poll 주기에서 401 로 사라진 감시를 닫는 일 — 주기 끝에 판정한다 (poll_runs)
        self._refusals: list[Callable[[], Awaitable[None]]] = []
        # 재처리 주기에서 기록 세션이 401 인 상한 메시지를 닫는 일 — 그 주기 끝에 근거가 없으면
        # 같은 감시 루프 회차의 poll_runs 끝에서 다시 판정하고 버린다
        self._stale_refusals: list[Callable[[], Awaitable[None]]] = []
        self._allow = frozenset(channel.spec.users.allow)
        self._approvers = frozenset(channel.spec.users.approvers)
        self._ui_url = ui_url
        platform = channel.spec.platform
        self._log = structlog.get_logger(__name__).bind(channel=channel.name, platform=platform)
        counter = metrics.counter(METRIC)
        self._counters = {
            (direction, status): counter.labels(platform=platform, direction=direction,
                                                status=status)
            for direction, status in _EXPOSED
        }  # fmt: skip

    async def run(self) -> None:
        """Receive until cancelled; a failed record ends the loop and closes the adapter.

        기록에 실패하면 다음 receive 를 부르지 않고 (확인되면 유실된다) 그 예외로 끝난다.

        Raises:
            AaestroError: The store failure that stopped the receive loop.
            asyncio.CancelledError: When cancelled.
        """
        try:
            await self._adapter.connect()
            await self.retry_pending()
            self._next_pending = self._clock() + PENDING_RETRY_INTERVAL_S
            try:
                async with asyncio.TaskGroup() as group:
                    for _ in range(MAX_CONCURRENT_MESSAGES):
                        group.create_task(self._work())
                    group.create_task(self._watch_runs())
                    await self._receive()
            except BaseExceptionGroup as failed:
                if len(failed.exceptions) == 1:
                    # from 없이 — 기록 실패의 원인 (sqlite) 체인을 그대로 둔다
                    raise failed.exceptions[0]  # noqa: B904
                raise
        finally:
            try:
                await self._adapter.close()
            except Exception as err:  # noqa: BLE001 — close 실패가 원 예외 · 취소를 가리지 않게
                self._log.warning("channel adapter close failed", cause=type(err).__name__)

    async def _receive(self) -> None:
        while True:
            message = await self._adapter.receive()
            if not self._storable(message):
                continue
            # 이미 기록된 것 (재전달) 은 다시 처리하지 않는다
            if await self._store.record(self._channel.name, message):
                self._enqueue(message)

    def _enqueue(self, message: InboundMessage) -> None:
        """Queue a message unless it is already queued or being handled (await 없이 — 원자적)."""
        if message.delivery_key in self._inflight:
            return
        self._inflight.add(message.delivery_key)
        self._queue.put_nowait(message)

    async def retry_pending(self) -> None:
        """Settle messages pending past the cap, queue the rest again in received order.

        실행 중 재처리 (``PENDING_RETRY_INTERVAL_S`` 마다) 와 기동 복구가 같은 길이다. 큐에 있거나
        처리 중인 메시지는 건너뛴다. 받은 지 ``PENDING_MAX_AGE_S`` 가 지난 메시지는 다시 보내지 않고
        `_settle_stale` 로 판정한다. 다시 넣은 메시지도 대화 순서 잠금을 지나지만, 한 대화의 앞
        메시지가 pending 인 동안 뒤 메시지가 먼저 처리되는 역전은 막지 않는다 (알려진 한계).

        Raises:
            AaestroError: ``STOR_003`` when the inbox cannot be read.
        """
        name = self._channel.name
        cutoff = self._store.clock() - timedelta(seconds=PENDING_MAX_AGE_S)
        stale = {m.delivery_key for m in await self._store.pending_before(name, cutoff)}
        self._stale_refusals = []
        answered = False
        for message in await self._store.pending(name):
            key = message.delivery_key
            if key in self._inflight:
                continue
            if key in stale:
                answered = await self._settle_stale(message) or answered
            else:
                self._requeued.add(key)
                self._enqueue(message)
        if self._stale_refusals and await self._token_works(answered):
            await self._close_refused(self._stale_refusals)
            self._stale_refusals = []

    async def _token_works(self, answered: bool) -> bool:
        """Whether this cycle proved the channel token — an authenticated answer, else one check.

        401 하나로는 닫지 않는다 (지워진 세션 · run 과 토큰 오설정이 같은 답). 인증된 답이 없으면
        ``GET /v1/auth`` 를 한 번 부른다 — 204 일 때만 증명이고, 401 · timeout · 모양 오류는 아니다.
        """
        if answered:
            return True
        try:
            await self._control.check_auth()
        except AaestroError:
            return False
        return True

    async def _settle_stale(self, message: InboundMessage) -> bool:
        """Close a message pending past the cap — watched if its turn exists, failed if not.

        처음 보낸 세션 (inbox ``session_id`` — 보내기 전에 쓴다) 이 없으면 보낸 적이 없다 — 조회
        없이 실패로 닫는다. 그 세션에 같은 ``message_id`` 의 턴이 있으면 접수된 것이다 — 정상 경로
        (`_converse`) 와 같이 감시를 걸고 done 으로 닫는다 (실패 계수 · 안내 없음). 턴이 run 없이
        ignored 로 끝난 영구 제출 실패면 (`_failed_submission`) 실패로 닫는다. 조회의 실패 (저장소 ·
        control plane) 는 확인 실패다 — 닫지도 보내지도 않고 다음 주기에 다시 본다. 조회가 401 이면
        닫기를 미뤄 둔다 — 같은 주기에 토큰이 증명되면 (`_token_works`) 세션 없음으로 보고 실패로
        닫는다 (`retry_pending` · `poll_runs` 끝). 돌려주는 값은 이 조회가 채널 토큰을 증명했는가다.
        """
        log = self._log.bind(chat=message.chat, platform_user=message.user)
        try:
            session_id = await self._store.delivery_session(
                self._channel.name, message.delivery_key
            )
        except AaestroError as err:
            log.warning("channel pending message not checked", error_code=err.code)
            return False
        if session_id is None:
            # 보낸 적 없는 메시지는 _dispatch 의 관문을 지나지 않았을 수 있다 (닫기 실패 · 재시작)
            if self._gated(message, log):
                await self._close_denied(message, log)
            else:
                await self._expire(message)
            return False
        try:
            view = await self._control.get_session(session_id)
        except AaestroError as err:
            log.warning("channel pending message not checked", error_code=err.code)
            if _refused(err):
                # 지워진 세션과 토큰 오설정이 같은 401 이다 — 주기 끝에 근거가 있을 때만 닫는다
                self._stale_refusals.append(functools.partial(self._expire, message))
            return _authenticated(err)
        await self._settle_seen(message, session_id, view, log)
        return True

    async def _settle_seen(
        self, message: InboundMessage, session_id: str, view: dict[str, Any], log: Any
    ) -> None:
        """Settle a stale message from the session it was first sent to (`_settle_stale`).

        그 세션에 턴이 없으면 ``carried_to`` 사슬을 따라간다. 뒤 세션의 401 은 앞 조회가 토큰을
        증명했으므로 세션 없음이다 (사슬 끝). 그 밖의 조회 실패는 확인 실패 — 다음 주기에 다시 본다.
        """
        name, key = self._channel.name, message.delivery_key
        message_id = channel_message_id(name, key)
        seen = {session_id}
        while (turn := _turn_of(view, message_id)) is None:
            successor = view.get("carried_to")
            if not isinstance(successor, str) or successor in seen or len(seen) > CARRY_CHAIN_MAX:
                break
            try:
                view = await self._control.get_session(successor)
            except AaestroError as err:
                if _refused(err):
                    break
                log.warning("channel pending message not checked", error_code=err.code)
                return
            seen.add(successor)
            session_id = successor
        if turn is None:
            await self._expire(message)
            return
        seq, run_id = turn.get("seq"), turn.get("run_id") or ""
        if not isinstance(seq, int) or isinstance(seq, bool) or not isinstance(run_id, str):
            log.warning("channel pending message not checked",
                        error_code=_unexpected_shape().code)  # fmt: skip
            return
        binding = self._channel.spec.binding_for(message.chat, message.is_direct)
        if binding is not None and _failed_submission(turn):
            try:
                watched = await self._store.turn_watched(name, session_id, seq)
            except AaestroError as err:
                log.warning("channel pending message not checked", error_code=err.code)
                return
            # 그 턴의 감시가 있으면 안내는 감시가 보낸다 — 같은 턴에 두 번 가지 않게
            await self._expire(message, code=None, notify=not watched)
            return
        outcome = {"session_id": session_id, "seq": seq, "run_id": run_id}
        # `_converse` 가 submitted · queued 결과에만 감시를 거는 것과 같은 턴 (user, ignored 아님)
        accepted = turn.get("role") == "user" and turn.get("state") != IGNORED_TURN
        if (
            binding is not None
            and accepted
            and not await self._watch(message, binding, outcome, log)
        ):
            return
        try:
            closed = await self._store.mark_done(name, key)
        except AaestroError as err:
            log.error("channel message could not be marked done", error_code=err.code)
            return
        if closed:
            log.info("channel message pending too long was accepted, closed", session_id=session_id)
            self._counters[INBOUND, COMPLETED].inc()

    async def _expire(
        self, message: InboundMessage, *, code: str | None = ErrorCode.TO_001, notify: bool = True
    ) -> None:
        """Close a stale message that never reached a run as failed (lasting-failure notice).

        세션에 닿지 못한 메시지는 마지막으로 남은 원인이 기록되지 않는다 — 기다리다 끝난 것이라
        ``TO_001`` 로 센다. 제출이 영구 실패한 턴은 원인 코드를 모르므로 ``code=None`` 이다. 닫기를
        먼저 기록하고 안내한다 — 기록하지 못하면 안내도 하지 않고 다음 주기에 다시 닫는다. 그 사이
        다른 처리가 끝내 pending 이 아니면 아무것도 남기지 않는다 (조건부 갱신).
        """
        log = self._log.bind(chat=message.chat, platform_user=message.user)
        try:
            closed = await self._store.mark_done(self._channel.name, message.delivery_key)
        except AaestroError as err:
            log.error("channel message could not be marked done", error_code=err.code)
            return
        if not closed:
            return
        if code is None:
            log.error("channel message failed", result=IGNORED_TURN)
        else:
            log.error("channel message pending too long, closed", error_code=code)
        self._counters[INBOUND, FAILED].inc()
        binding = self._channel.spec.binding_for(message.chat, message.is_direct)
        if (
            notify
            and message.button is None
            and binding is not None
            and (binding.target.agent is not None or "run_failed" in binding.deliver)
        ):
            await self._notify_failure(message, code, log)

    def _storable(self, message: InboundMessage) -> bool:
        """Refuse a message that cannot be stored or sent (a lone surrogate) before recording.

        기록할 수 없는 메시지는 다음 receive 가 확인해 버린다 — 영구히 보낼 수 없으므로
        재전달도 같다.
        값은 싣지 않는다 (``chat`` · ``platform_user`` 도 그 값일 수 있다).
        """
        fields = (message.delivery_key, message.session_key, message.chat, message.user,
                  message.text, message.reply_to)  # fmt: skip
        try:
            require_encodable(fields, message="channel message cannot be encoded")
        except AaestroError as err:
            self._log.error("channel message refused before recording", error_code=err.code)
            self._counters[INBOUND, FAILED].inc()
            return False
        return True

    async def _work(self) -> None:
        while True:
            message = await self._queue.get()
            try:
                await self.handle(message)
            finally:
                self._inflight.discard(message.delivery_key)
                self._requeued.discard(message.delivery_key)

    async def handle(self, message: InboundMessage) -> None:
        """Handle one recorded message and mark it done — failures are logged and counted.

        한 메시지의 실패가 게이트웨이를 멈추지 않는다. 실패도 ``done`` 이다 — 재시작이 실패한
        메시지를 끝없이 다시 보내지 않게.
        """
        log = self._log.bind(chat=message.chat, platform_user=message.user)
        # 안내는 닫은 뒤에 보낸다 — 닫기가 실패해 다시 처리되면 같은 안내가 두 번 가지 않게
        notices: _Notices = []
        try:
            status = await self._dispatch(message, log, notices)
            if status is None:
                return
        except AaestroError as err:
            http_status = err.details.get("http_status")
            extra = {} if http_status is None else {"http_status": http_status}
            log.error("channel message failed", error_code=err.code, **extra)
            status = FAILED
        except Exception as err:  # noqa: BLE001 — 한 메시지의 결함이 채널 전체를 멈추지 않게
            log.error(
                "channel message failed",
                error_code=ErrorCode.INTERNAL_001,
                cause=type(err).__name__,
            )
            status = FAILED
        try:
            closed = await self._store.mark_done(self._channel.name, message.delivery_key)
        except AaestroError as err:
            # pending 으로 남아 재처리가 다시 처리한다 — 같은 message_id 라 run 이 두 번 뜨지 않는다
            log.error("channel message could not be marked done", error_code=err.code)
            return
        # 닫은 쪽만 센다 — 남은 pending 은 뒤의 재처리 · 상한 확인이 닫으며 센다 (두 번 세지 않게)
        if not closed:
            return
        self._counters[INBOUND, status].inc()
        for notice in notices:
            await notice()

    async def _dispatch(self, message: InboundMessage, log: Any, notices: _Notices) -> str | None:
        """The inbound status to count; None leaves the message pending (nothing was called).

        대화에 보낼 안내는 ``notices`` 에 모은다 — `handle` 이 메시지를 닫은 뒤에 보낸다.
        """
        if self._gated(message, log):
            return DENIED
        if message.button is not None:
            # 눌림은 빈 입력의 run 이 아니라 평가 또는 승인 결정이다
            if message.button.partition(":")[0] in RATINGS:
                return await self._rate(message, log, notices)
            return await self._decide(message, log, notices)
        binding = self._channel.spec.binding_for(message.chat, message.is_direct)
        assert binding is not None  # noqa: S101 — _gated 가 바인딩 없는 메시지를 거절했다
        if message.replied_to is not None:
            try:
                prompt = await self._store.rating_prompt(
                    self._channel.name, message.chat, message.replied_to
                )
            except AaestroError as err:
                # 코멘트일 수 있는 글을 새 run 으로 보내지 않는다 — 재처리가 다시 본다
                log.error("channel rating prompt not read, message left pending",
                          error_code=err.code)  # fmt: skip
                return None
            if prompt is not None:
                return await self._comment(message, prompt, log, notices)
        async with self._in_order(message.session_key):
            return await self._converse(message, binding, log, notices)

    def _gated(self, message: InboundMessage, log: Any) -> bool:
        """Whether the inbound gates refuse the message — allow list, then a matching binding."""
        if message.user not in self._allow:
            log.warning(
                "channel message from a user outside the allow list",
                error_code=ErrorCode.CHAN_001,
                text_chars=len(message.text),
            )
            return True
        binding = self._channel.spec.binding_for(message.chat, message.is_direct)
        if message.button is None and binding is None:
            log.info("channel message matches no binding", text_chars=len(message.text))
            return True
        return False

    async def _close_denied(self, message: InboundMessage, log: Any) -> None:
        """Close a refused stale message as denied, without a notice (같은 계수 · 조건부 닫기)."""
        try:
            closed = await self._store.mark_done(self._channel.name, message.delivery_key)
        except AaestroError as err:
            log.error("channel message could not be marked done", error_code=err.code)
            return
        if closed:
            self._counters[INBOUND, DENIED].inc()

    @contextlib.asynccontextmanager
    async def _in_order(self, key: str) -> AsyncIterator[None]:
        """Serialise one conversation's messages in the order they were taken off the queue.

        같은 대화의 메시지는 받은 순서로 세션에 들어가고 세션은 하나만 열린다. 서로 다른 대화는
        병렬이다. shortcut: 프로세스 안의 잠금이라 게이트웨이 둘 사이의 순서는 보장하지 않는다,
        게이트웨이를 여럿 띄울 때 저장소 잠금으로 바꾼다.
        """
        lock, users = self._order.get(key, (asyncio.Lock(), 0))
        self._order[key] = (lock, users + 1)
        try:
            async with lock:
                yield
        finally:
            lock, users = self._order[key]
            if users == 1:
                del self._order[key]
            else:
                self._order[key] = (lock, users - 1)

    async def _converse(
        self, message: InboundMessage, binding: Binding, log: Any, notices: _Notices
    ) -> str | None:
        """Pass a message to its conversation's session; None leaves the message pending.

        멱등은 control plane 이 쥔다 — ``message_id`` 는 ``delivery_key`` 에서 유도해 재전달 ·
        재시작이 같은 메시지를 다시 보내도 이미 있는 턴으로 답한다 (run 은 한 번). 매핑은 메시지를
        보내기 **전에** 쓴다: 세션 만들기와 매핑 사이에 죽으면 빈 세션 하나가 남고 재처리는
        새 세션에 한 번 보낸다. 매핑 뒤에 죽으면 재처리가 같은 세션에 같은 ``message_id`` 로 보낸다.
        """
        target = binding.target
        kind, name = (
            ("graph", target.graph) if target.graph is not None else ("agent", target.agent)
        )
        # 대화 상대가 에이전트이거나 run_failed 를 선언한 graph 바인딩이면 영구 실패를 알린다 —
        # 큐에서 기다리던 턴의 같은 실패와 같은 안내
        notify = kind == "agent" or "run_failed" in binding.deliver
        try:
            outcome = await self._post(message, binding, log)
        except _PastCap:
            await self._settle_stale(message)
            return None
        except AaestroError as err:
            if err.code in NOT_DEPLOYED_CODES:
                return self._not_deployed(message, kind, str(name), err.code, log, notices)
            if err.retryable:
                # 재시도를 다 썼어도 접수됐을 수 있다 (control plane 이 턴을 큐로 되돌렸거나 응답만
                # 잃었다) — 실패로 닫지 않고 재시작이 같은 message_id 로 다시 보낸다
                log.error("channel message not confirmed, message left pending",
                          error_code=err.code)  # fmt: skip
                return None
            if notify:
                notices.append(functools.partial(self._notify_failure, message, err.code, log))
            raise
        except Exception:
            # 취소는 Exception 이 아니라 안내 없이 그대로 간다 — 실패 기록 · 계수는 handle 몫
            if notify:
                notices.append(
                    functools.partial(self._notify_failure, message, ErrorCode.INTERNAL_001, log)
                )
            raise
        if outcome is None:
            return None
        result = outcome["result"]
        log = log.bind(session_id=outcome["session_id"])
        if result == IGNORED_TURN:
            # 응답을 잃은 사이 큐잉된 제출이 영구 실패했을 수 있다 — 턴의 ignored_by 로 가른다
            try:
                view = await self._control.get_session(outcome["session_id"])
            except AaestroError as err:
                log.error("channel message not confirmed, message left pending",
                          error_code=err.code)  # fmt: skip
                return None
            turn = next(
                (t for t in view.get("turns") or ()
                 if isinstance(t, dict) and t.get("seq") == outcome["seq"]),
                None,
            )  # fmt: skip
            if turn is not None and _failed_submission(turn):
                try:
                    watched = await self._store.turn_watched(
                        self._channel.name, outcome["session_id"], outcome["seq"]
                    )
                except AaestroError as err:
                    log.error("channel message not confirmed, message left pending",
                              error_code=err.code)  # fmt: skip
                    return None
                # 안내는 턴 감시가 보낸다 (전달 기록 뒤 보낸다 — `_send_watched`) — 감시가 이미
                # 있으면 그것이, 없으면 지금 만든다. 쓰지 못하면 직접 보내지 않고 pending 으로 둔다
                if notify and not watched:
                    try:
                        await self._store.watch_turn(
                            self._channel.name, outcome["session_id"], outcome["seq"],
                            message.chat, message.is_direct, message.reply_to,
                        )  # fmt: skip
                    except AaestroError as err:
                        log.error("channel delivery not recorded, message left pending",
                                  error_code=err.code)  # fmt: skip
                        return None
                log.error("channel message failed", result=result)
                return FAILED
        if result in ("submitted", "queued") and not await self._watch(
            message, binding, outcome, log
        ):
            return None
        log.info("channel message passed to the session", result=result,
                 text_chars=len(message.text))  # fmt: skip
        if result == "steered":
            notices.append(functools.partial(self._reply, message, STEER_ACCEPTED_NOTICE, log))
        elif result == "steer_unavailable":
            notices.append(functools.partial(self._reply, message, STEER_UNAVAILABLE_NOTICE, log))
        return COMPLETED

    async def _post(
        self, message: InboundMessage, binding: Binding, log: Any
    ) -> dict[str, Any] | None:
        """Send the message to its session — opening, or once replacing, the session.

        처음 보내는 메시지는 대화의 매핑된 세션으로 가고, 보내기 **전에** 그 세션을 inbox 행에 쓴다.
        다시 보내는 메시지 (그 기록이 있다) 는 그 세션으로 간다 — 다른 메시지가 매핑을 옮겼어도
        (control plane 의 ``message_id`` 중복 확인은 준 세션과 이어받은 세션만 본다). 처음 보낼 때
        세션이 닫혔고 이어받은 세션이 없거나 (`_session_gone` — 닫힘을 확인한 GRAPH_006) 채널
        토큰에 닫혀 있으면 (401 — 지워진 세션. 자격 오류 일반과 구별할 수 없다) 새 세션을 한
        번만 만들어 갈아 끼운다. 다시 보낼 때도 그 GRAPH_006 이면 갈아 끼운다 — control plane
        이 사슬 끝까지 이 ``message_id`` 를 찾지 못한 뒤의 답이라 앞 시도가 접수된 적이 없다
        (경합으로 상한을 다 쓴 retryable GRAPH_006 은 증명이 아니라 갈아 끼우지 않는다). 다시
        보낼 때의 401 은 새 세션을 열지 않고 pending 으로 둔다 — 토큰 오설정과 가르지 못하고,
        상한에서 `_settle_stale` 이 판정한다.
        세션의 배포가 사라졌으면 (배포를 고르지 않은 바인딩만) 다시 보낼 때도 갈아 끼운다 — 그
        답은 이 메시지의 턴이 run 없이 ignored 로 남았다는 뜻이다. 갈아 끼우기는 한 번의 처리에
        한 번이다 (새 세션도 닫혔으면 그 오류가 그대로 올라간다).
        """
        channel, key = self._channel.name, message.session_key
        try:
            recorded = await self._store.delivery_session(channel, message.delivery_key)
            session_id = recorded or await self._store.session_for(channel, key)
        except AaestroError as err:
            log.error("channel session map not read, message left pending", error_code=err.code)
            return None
        if session_id is None:
            session_id = await self._map(message, binding.target, None, log)
            if session_id is None:
                return None
        if recorded is None and not await self._record_target(message, session_id, log):
            return None
        try:
            return await self._send(session_id, message, binding, log)
        except AaestroError as err:
            # 배포를 고르지 않은 바인딩의 세션은 만들 때의 배포에 묶인다 — 그 배포가 사라졌으면
            # 지금 준비된 배포로 새 세션을 연다 (없으면 새 세션 만들기가 같은 not-deployed 다)
            # (agent 세션은 배포에 묶이지 않는다 — 갈아 끼우면 메시지마다 세션이 쌓인다)
            redeployed = (
                err.code in NOT_DEPLOYED_CODES
                and binding.target.graph is not None
                and binding.target.deployment is None
            )
            if not (_session_gone(err) or redeployed):
                raise
            if recorded is not None and _refused(err):
                log.warning("channel session of an earlier send is gone, message left pending",
                            error_code=err.code)  # fmt: skip
                return None
            log.warning("channel session is gone, opening a new one", error_code=err.code)
        replaced = await self._map(message, binding.target, session_id, log)
        if replaced is None or not await self._record_target(message, replaced, log):
            return None
        return await self._send(replaced, message, binding, log)

    async def _past_cap(self, message: InboundMessage) -> bool:
        """Whether a requeued message passed ``PENDING_MAX_AGE_S`` (new ones are not checked)."""
        if message.delivery_key not in self._requeued:
            return False
        cutoff = self._store.clock() - timedelta(seconds=PENDING_MAX_AGE_S)
        return await self._store.pending_since_before(
            self._channel.name, message.delivery_key, cutoff
        )

    async def _record_target(self, message: InboundMessage, session_id: str, log: Any) -> bool:
        """Write the session a message is sent to before the post; False leaves it pending."""
        try:
            await self._store.set_delivery_session(
                self._channel.name, message.delivery_key, session_id
            )
        except AaestroError as err:
            log.error("channel session not recorded, message left pending", error_code=err.code)
            return False
        return True

    async def _map(
        self, message: InboundMessage, target: BindingTarget, old: str | None, log: Any
    ) -> str | None:
        """Open a session and map the conversation to it; returns the mapped session or None.

        다른 작업자 · 프로세스가 먼저 매핑했으면 그 세션을 쓴다 — 방금 만든 세션은 빈 채 남는다
        (감수). 매핑을 쓰지 못하면 None (메시지는 pending 으로 남는다).
        """
        channel, key = self._channel.name, message.session_key
        # 상한을 넘긴 재처리 메시지에 세션을 만들지 않는다 (처음 · 교체 모두 여기를 지난다)
        if await self._past_cap(message):
            raise _PastCap
        created = await retrying(
            POST_RETRY,
            # 만들기는 멱등이 아니다 — 응답을 잃은 시도의 세션은 빈 채 남는다 (감수 — 메시지를
            # 잃는 것보다 낫다)
            lambda: self._control.create_session(target.model_dump(exclude_none=True)),
            sleep=self._sleep,
            rng=self._rng,
            channel=channel,
            platform=self._channel.spec.platform,
        )
        fresh = created.get("session_id")
        if not isinstance(fresh, str):
            raise _unexpected_shape()
        try:
            if old is None:
                return await self._store.claim_session(channel, key, fresh)
            if await self._store.move_session(channel, key, old, fresh):
                return fresh
            # 다른 쪽이 먼저 갈아 끼웠다 (또는 정리가 지웠다) — 지금 매핑을 따른다
            return await self._store.session_for(channel, key) or await self._store.claim_session(
                channel, key, fresh
            )
        except AaestroError as err:
            log.error("channel session not recorded, message left pending", error_code=err.code)
            return None

    async def _send(
        self, session_id: str, message: InboundMessage, binding: Binding, log: Any
    ) -> dict[str, Any]:
        """Post the message (retried — the ``message_id`` makes it safe) and follow a carry-over."""
        channel = self._channel.name
        message_id = channel_message_id(channel, message.delivery_key)

        async def attempt() -> dict[str, Any]:
            # 재처리 메시지는 시도마다 상한을 다시 본다 — 큐에 넣은 뒤 넘겼으면 보내지 않는다
            if await self._past_cap(message):
                raise _PastCap
            return await self._control.post_message(
                session_id,
                message.text,
                message_id=message_id,
                followup=binding.followup,
                by=f"channel:{channel}:{message.user}",
            )

        outcome = await retrying(
            POST_RETRY,
            attempt,
            sleep=self._sleep,
            rng=self._rng,
            channel=channel,
            platform=self._channel.spec.platform,
        )
        landed = outcome["session_id"]
        if landed != session_id:
            # 조용해 넘어간 세션 — 다음 메시지가 사슬을 따라가지 않게 매핑을 옮긴다. 실패해도
            # 메시지는 이미 들어갔고 control plane 이 다음에도 사슬을 따라간다
            try:
                await self._store.move_session(channel, message.session_key, session_id, landed)
            except AaestroError as err:
                log.warning("channel session map not moved", error_code=err.code)
        return outcome

    async def _watch(
        self, message: InboundMessage, binding: Binding, outcome: dict[str, Any], log: Any
    ) -> bool:
        """Record what to deliver for an accepted message; False leaves the message pending.

        메시지는 이미 들어갔다 — 여기서 실패해 done 으로 닫으면 감시 행이 영영 생기지 않는다.
        pending 으로 두면 재처리가 같은 ``message_id`` 로 같은 턴을 받아 여기로 온다.
        graph 는 run 이 있으면 run 감시, 큐에서 기다리면 턴 감시 (run 이 생기면 run 감시로 옮긴다).
        agent 는 답 턴을 기다리는 턴 감시다.
        """
        channel, target = self._channel.name, binding.target
        run_id, session_id, seq = outcome["run_id"], outcome["session_id"], outcome["seq"]
        where = (message.chat, message.is_direct, message.reply_to)
        try:
            if target.graph is not None and not binding.deliver:
                return True
            if target.graph is not None and run_id:
                await self._store.watch(channel, run_id, *where)
            elif target.graph is not None or target.reply_key is not None:
                await self._store.watch_turn(channel, session_id, seq, *where)
        except AaestroError as err:
            log.error("channel delivery not recorded, message left pending", error_code=err.code)
            return False
        return True

    async def _watch_runs(self) -> None:
        while True:
            if self._next_prune is None or self._clock() >= self._next_prune:
                self._next_prune = self._clock() + STORE_PRUNE_INTERVAL_S
                await self.prune_store()
            if self._next_pending is not None and self._clock() >= self._next_pending:
                self._next_pending = self._clock() + PENDING_RETRY_INTERVAL_S
                try:
                    await self.retry_pending()
                except AaestroError as err:
                    self._log.warning("channel pending messages not retried", error_code=err.code)
                except Exception as err:  # noqa: BLE001 — 한 번의 실패가 감시 루프를 멈추지 않게
                    self._log.warning(
                        "channel pending messages not retried",
                        error_code=ErrorCode.INTERNAL_001,
                        cause=type(err).__name__,
                    )
            await self.poll_runs()
            await self._poll_sleep(RUN_POLL_INTERVAL_S)

    async def prune_store(self) -> None:
        """Delete finished store rows past the retention — a failure is logged and retried later.

        보존 기간이 지난 끝난 행을 지운다. 실패해도 감시 · 수신은 계속한다.
        """
        try:
            inbox, deliveries, notices, turns, sessions, prompts = await self._store.prune(
                self._channel.name, STORE_RETENTION
            )
        except AaestroError as err:
            self._log.warning("channel store prune failed", error_code=err.code)
            return
        if inbox or deliveries or notices or turns or sessions or prompts:
            self._log.info(
                "channel store pruned",
                inbox=inbox,
                run_deliveries=deliveries,
                gate_notices=notices,
                turn_watches=turns,
                session_map=sessions,
                rating_prompts=prompts,
            )

    def _due(self, key: str, now: float) -> bool:
        """Whether a watch is polled this cycle — long-lived watches back off to a minute.

        오래 감시한 run · 턴은 간격을 늘린다. 주기 흔들림에 늦지 않게 반 주기의 여유를 둔다.
        """
        first, _, next_at = self._polls.setdefault(key, (now, RUN_POLL_INTERVAL_S, now))
        if now - first < RUN_POLL_BACKOFF_AFTER_S:
            return True
        return now + RUN_POLL_INTERVAL_S / 2 >= next_at

    def _polled(self, key: str, now: float) -> None:
        first, interval, _ = self._polls[key]
        if now - first >= RUN_POLL_BACKOFF_AFTER_S:
            interval = min(interval * 2, RUN_POLL_MAX_INTERVAL_S)
            self._polls[key] = (first, interval, now + interval)

    async def poll_runs(self) -> None:
        """Check every watched run and turn once — a failure is logged and waits for the next cycle.

        한 감시의 실패가 다른 감시 · inbound 처리를 멈추지 않는다. 오래 감시한 run · 턴은 묻는
        간격이 60초까지 늘어난다 (승인 알림 · 종료 전달 · 답이 그만큼 늦을 수 있다).
        """
        name = self._channel.name
        try:
            runs = await self._store.watched(name)
            turns = await self._store.watched_turns(name)
        except AaestroError as err:
            self._log.warning("channel run watches could not be read", error_code=err.code)
            return
        checks: list[tuple[str, Any, Callable[[Any], Awaitable[None]]]] = [
            (run.run_id, self._log.bind(run_id=run.run_id, chat=run.chat),
             functools.partial(self._check_run, run))
            for run in runs
        ] + [
            (f"turn:{turn.session_id}:{turn.seq}",
             self._log.bind(session_id=turn.session_id, chat=turn.chat),
             functools.partial(self._check_turn, turn))
            for turn in turns
        ]  # fmt: skip
        now = self._clock()
        for key in self._polls.keys() - {key for key, _, _ in checks}:
            del self._polls[key]
        # 401 로 사라진 감시는 주기 끝에 닫는다 — 이 주기의 답이 전부 401 이면 인증 확인이 성공할
        # 때만 닫는다 (`_token_works`)
        self._refusals = []
        answered = False
        for key, log, check in checks:
            if not self._due(key, now):
                continue
            refusals = len(self._refusals)
            try:
                await check(log)
                answered = answered or len(self._refusals) == refusals
            except AaestroError as err:
                # 인증에 성공한 답만 401 을 닫는 근거다 — timeout · 연결 · 모양 오류는 아니다
                answered = answered or _authenticated(err)
                log.warning("channel run delivery check failed", error_code=err.code)
            except Exception as err:  # noqa: BLE001 — 한 감시의 결함이 감시 · 채널을 멈추지 않게
                log.warning(
                    "channel run delivery check failed",
                    error_code=ErrorCode.INTERNAL_001,
                    cause=type(err).__name__,
                )
            finally:
                self._polled(key, now)
        # 앞선 재처리가 근거 없이 남긴 상한 메시지의 401 도 이 회차의 근거로 판정하고 버린다
        closes = self._refusals + self._stale_refusals
        self._stale_refusals = []
        if closes and not await self._token_works(answered):
            if self._refusals:  # 상한 메시지의 401 은 확인 때 이미 WARN 을 남겼다
                self._log.error(
                    "channel token refused for every watch, nothing closed",
                    error_code=ErrorCode.ACC_001,
                )
            return
        await self._close_refused(closes)

    async def _close_refused(self, closes: list[Callable[[], Awaitable[None]]]) -> None:
        """Run the 401 closes a cycle proved — one failure does not stop the rest."""
        for close in closes:
            try:
                await close()
            except AaestroError as err:
                self._log.warning("channel run delivery check failed", error_code=err.code)

    async def _check_run(self, watch: RunWatch, log: Any) -> None:
        name = self._channel.name
        try:
            view = await self._control.get_run(watch.run_id)
        except AaestroError as err:
            # 옮기기 전에 보였던 run 이라 이제 보이지 않으면 사라진 것이다
            if not _unknown_run(err):
                raise

            async def close(code: str = err.code) -> None:
                await self._store.settle(name, watch.run_id, CLOSED)
                log.warning("channel run is unknown to the control plane", error_code=code)

            if _refused(err):
                self._refusals.append(close)
            else:
                await close()
            return
        status = view.get("status")
        if status == WAITING:
            await self._notify_gate(watch, view, log)
            return
        if status not in RUN_ENDED:
            return
        binding = self._channel.spec.binding_for(watch.chat, watch.is_direct)
        kind = {"completed": RUN_RESULT, "failed": "run_failed"}.get(str(status))
        deliver = () if binding is None else binding.deliver
        asks = status == "completed" and FEEDBACK_PROMPT in deliver
        if asks and RUN_RESULT not in deliver:
            kind = FEEDBACK_PROMPT
        if binding is None or kind not in deliver:
            await self._store.settle(name, watch.run_id, CLOSED)
            log.info("channel run ended, nothing to deliver", status=status)
            return
        text = self._run_text(view, binding, kind)
        buttons = (
            (Button("👍", f"rate-up:{watch.run_id}"), Button("👎", f"rate-down:{watch.run_id}"))
            if asks
            else ()
        )
        await self._send_watched(
            OutboundMessage(chat=watch.chat, reply_to=watch.reply_to, text=text, buttons=buttons),
            kind,
            lambda: self._store.mark_sending(name, watch.run_id, kind),
            lambda end: self._store.settle(name, watch.run_id, end),
            log,
        )

    async def _check_turn(self, watch: TurnWatch, log: Any) -> None:
        """Follow a session turn until its run id (graph) or its answer (agent) is known (#1166).

        큐를 움직이는 것은 control plane 이다 (재시작 · 다른 control plane 이 낸 run 도) — 여기서는
        턴을 읽기만 한다. ignored 턴은 사유가 제출 실패 (`_failed_submission`) 일 때만 실패이고,
        아니면 (의도된 무시 · 사유 모름) 안내 없이 닫는다. graph 턴에 run 이 생기면 run 감시로
        옮기고, 제출 실패면 ``run_failed`` 를 선언한 바인딩에만 알린다. agent 턴은 done 이면
        같은 run 의 답 턴 (role=assistant) 을 보내고, 답 턴이 없으면 실패로 알린다 (빈 답과 실패를
        가르지 못한다).
        """
        name, sid, seq = self._channel.name, watch.session_id, watch.seq
        try:
            view = await self._control.get_session(sid)
        except AaestroError as err:
            if not (_session_gone(err) or err.code == ErrorCode.NF_001):
                raise

            # 지워졌거나 채널 토큰에 닫힌 세션 — 영원히 묻지 않는다
            async def close(code: str = err.code) -> None:
                await self._store.settle_turn(name, sid, seq, CLOSED)
                log.warning("channel session of a watched turn is gone", error_code=code)

            if _refused(err):
                self._refusals.append(close)
            else:
                await close()
            return
        turns = [t for t in view.get("turns") or () if isinstance(t, dict)]
        turn = next((t for t in turns if t.get("seq") == seq), None)
        binding = self._channel.spec.binding_for(watch.chat, watch.is_direct)
        if turn is None or binding is None:
            await self._store.settle_turn(name, sid, seq, CLOSED)
            log.info("channel session turn closed, nothing to deliver")
            return
        state, run_id = turn.get("state"), turn.get("run_id")
        if state == IGNORED_TURN and not _failed_submission(turn):
            # 의도된 무시 · 사유 모름 — 실패가 아니라 안내 없이 닫는다
            await self._store.settle_turn(name, sid, seq, CLOSED)
            log.info("channel session turn closed, nothing to deliver")
            return
        if binding.target.graph is not None:
            if isinstance(run_id, str) and run_id:
                # control plane 은 턴에 run id 를 쓴 뒤 run 기록을 만든다 — 기록이 채널 토큰에
                # 보일 때만 옮긴다 (제출이 실패하면 턴이 새 run id 로 다시 큐에서 나간다)
                try:
                    await self._control.get_run(run_id)
                except AaestroError as err:
                    if not _unknown_run(err):
                        raise
                    return
                # 결말은 run 감시가 보낸다 — 감시를 먼저 쓰고 턴 감시를 닫는다 (둘 다 멱등)
                await self._store.watch(name, run_id, watch.chat, watch.is_direct, watch.reply_to)
                await self._store.settle_turn(name, sid, seq, CLOSED)
                return
            if state != IGNORED_TURN:
                return
            if "run_failed" not in binding.deliver:
                await self._store.settle_turn(name, sid, seq, CLOSED)
                return
            kind, text = "run_failed", FAILURE_NOTICE.format(code="")
        else:
            if state not in (IGNORED_TURN, DONE_TURN):
                return
            answer = next(
                (t.get("text") for t in turns
                 if run_id and t.get("role") == ASSISTANT and t.get("run_id") == run_id),
                None,
            )  # fmt: skip
            kind = "reply"
            text = (
                self._reply_text(answer)
                if state == DONE_TURN and isinstance(answer, str)
                else FAILURE_NOTICE.format(code="")
            )
        await self._send_watched(
            OutboundMessage(chat=watch.chat, reply_to=watch.reply_to, text=text),
            kind,
            lambda: self._store.mark_turn_sending(name, sid, seq, kind),
            lambda end: self._store.settle_turn(name, sid, seq, end),
            log,
        )

    async def _send_watched(
        self,
        outbound: OutboundMessage,
        kind: str,
        mark: Callable[[], Awaitable[bool]],
        settle: Callable[[str], Awaitable[None]],
        log: Any,
    ) -> None:
        """Send one watched delivery at most once — marked before the send, settled after it."""
        # 보내기 전에 기록한다 — 기록하지 못하면 보내지 않는다 (예외가 그대로 올라간다)
        if not await mark():
            return
        try:
            await self._adapter.send(outbound)
        except Exception as err:  # noqa: BLE001 — 플랫폼마다 예외가 다르다
            retry = surely_not_received(err)
            code = err.code if isinstance(err, AaestroError) else None
            log.warning("channel run delivery failed", kind=kind, error_code=code,
                        cause=type(err).__name__, retried=retry)  # fmt: skip
            self._counters[OUTBOUND, FAILED].inc()
            await settle(RETRY if retry else SEND_FAILED)
            return
        self._counters[OUTBOUND, COMPLETED].inc()
        log.info("channel run delivered", kind=kind)
        await settle(SENT)

    async def _notify_gate(self, watch: RunWatch, view: dict[str, Any], log: Any) -> None:
        """Tell the conversation once that the run waits for a decision (#1083).

        run 조회의 ``pending`` 이 이미 알린 게이트의 것이면 ``/gate`` 를 부르지 않는다 — 대기 중인
        run 마다 5초 주기로 부르지 않게. 값 (state) 은 읽지 않고 id · 노드 · 종류 · 마감만 쓴다.
        """
        name = self._channel.name
        binding = self._channel.spec.binding_for(watch.chat, watch.is_direct)
        pending = view.get("pending")
        if (
            binding is None
            or APPROVAL_REQUEST not in binding.deliver
            or not isinstance(pending, dict)
        ):
            return
        known = await self._store.gate_notice_for(name, watch.run_id, _signature(pending))
        if known is None:
            try:
                gate = await self._control.get_gate(watch.run_id)
            except AaestroError as err:
                if err.code != ErrorCode.NF_001:
                    raise
                return  # 그 사이 결정됐다
            gate_id = gate.get("gate_id")
            if not isinstance(gate_id, str):
                return
            fresh = await self._store.claim_gate_notice(
                name, gate_id, watch.run_id, _signature(gate), watch.chat, watch.reply_to
            )
            if not fresh:
                return
            shown = gate
        else:
            # 확실한 미수신으로 남은 알림만 다시 보낸다 — 다시 보내기 전에도 sending 으로 옮긴다
            if known.state != RETRY or not await self._store.resend_gate_notice(
                name, known.gate_id
            ):
                return
            gate_id, shown = known.gate_id, pending
        log = log.bind(gate_id=gate_id)
        buttons = (
            (Button("Approve", f"approve:{gate_id}"), Button("Reject", f"reject:{gate_id}"))
            if self._approvers
            else ()
        )
        outbound = OutboundMessage(
            chat=watch.chat, reply_to=watch.reply_to, text=self._gate_text(shown), buttons=buttons
        )
        try:
            await self._adapter.send(outbound)
        except Exception as err:  # noqa: BLE001 — 플랫폼마다 예외가 다르다
            retry = surely_not_received(err)
            code = err.code if isinstance(err, AaestroError) else None
            log.warning("channel gate notice failed", error_code=code,
                        cause=type(err).__name__, retried=retry)  # fmt: skip
            self._counters[OUTBOUND, FAILED].inc()
            await self._store.settle_gate_notice(name, gate_id, RETRY if retry else SEND_FAILED)
            return
        self._counters[OUTBOUND, COMPLETED].inc()
        log.info("channel gate notice delivered")
        await self._store.settle_gate_notice(name, gate_id, SENT)

    def _gate_text(self, gate: dict[str, Any]) -> str:
        lines = [f"Approval requested for node {gate.get('node_id')} ({gate.get('kind')})."]
        deadline = gate.get("deadline")
        if isinstance(deadline, int | float) and not isinstance(deadline, bool):
            # 읽을 수 없는 마감은 싣지 않는다
            with contextlib.suppress(OverflowError, OSError, ValueError):
                lines.append(f"Decide by: {datetime.fromtimestamp(deadline, UTC).isoformat()}")
        base = "\n".join(lines)
        if self._ui_url is None:
            return base
        linked = f"{base}\nUI: {self._ui_url}"
        return linked if self._adapter.fits(linked) else base  # 한도를 넘으면 링크를 뺀다

    async def _decide(self, message: InboundMessage, log: Any, notices: _Notices) -> str | None:
        """Turn an approver's button press into a gate decision (#1083).

        버튼 값은 신뢰하지 않는 입력이다 — 이 채널이 이 대화에 알린 게이트만 결정한다. 결정 호출은
        재시도하지 않는다 (접수 뒤 재시도는 ``GRAPH_006`` 이라 "이미 결정" 안내가 잘못 나간다).
        """
        name = self._channel.name
        if message.user not in self._approvers:
            log.warning(
                "channel decision from a user outside the approvers",
                error_code=ErrorCode.CHAN_001,
            )
            return DENIED
        verdict, _, gate_id = (message.button or "").partition(":")
        if verdict not in VERDICTS or identifier_problem(gate_id) is not None:
            log.warning("channel decision button is malformed")
            return FAILED
        try:
            notice = await self._store.gate_notice(name, gate_id)
        except AaestroError as err:
            # 아직 아무것도 부르지 않았다 — 눌림을 잃지 않게 재처리가 다시 본다
            log.error("channel gate notice not read, message left pending", error_code=err.code)
            return None
        # retry 는 플랫폼이 확실히 받지 못한 알림 — 그 버튼은 정상적으로 존재할 수 없다
        if notice is None or notice.chat != message.chat or notice.state == RETRY:
            log.warning("channel decision names a gate this chat was not told about")
            return FAILED
        log = log.bind(run_id=notice.run_id, gate_id=gate_id)
        by = f"channel:{name}:{message.user}"
        try:
            await self._control.decide(notice.run_id, gate_id, verdict, by)
        except AaestroError as err:
            if err.code != ErrorCode.GRAPH_006:
                log.error("channel decision failed", error_code=err.code)
                return FAILED
            reply = ALREADY_DECIDED_NOTICE
            log.info("channel decision arrived after the gate was decided")
            status = COMPLETED
        else:
            reply = DECISION_ACCEPTED.format(verdict=verdict)
            log.info("channel decision recorded", verdict=verdict)
            status = COMPLETED
        outbound = OutboundMessage(chat=message.chat, reply_to=notice.reply_to, text=reply)
        notices.append(functools.partial(self._confirm_press, outbound, log))
        return status

    async def _rate(self, message: InboundMessage, log: Any, notices: _Notices) -> str | None:
        """Turn an allowed user's button press into a run rating (#1092).

        버튼 값은 신뢰하지 않는 입력이다 — 이 채널이 이 대화에 완료를 전한 run 만 평가한다.
        """
        name = self._channel.name
        pressed, _, run_id = (message.button or "").partition(":")
        if identifier_problem(run_id) is not None:
            log.warning("channel rating button is malformed")
            return FAILED
        try:
            delivery = await self._store.run_delivery(name, run_id)
        except AaestroError as err:
            # 아직 아무것도 부르지 않았다 — 눌림을 잃지 않게 재처리가 다시 본다
            log.error("channel run delivery not read, message left pending", error_code=err.code)
            return None
        if (
            delivery is None
            or delivery.chat != message.chat
            or delivery.kind not in (RUN_RESULT, FEEDBACK_PROMPT)
            or delivery.state not in RATABLE_STATES
            # 정리가 남기는 기록 (sending, 오래된 pending 이 있을 때의 전부) 도 기한은 같다
            or datetime.fromisoformat(delivery.updated_at) < self._store.clock() - STORE_RETENTION
        ):
            log.warning("channel rating names a run this chat was not told about")
            return FAILED
        log = log.bind(run_id=run_id)
        rating = RATINGS[pressed]
        prompt = RatingPrompt(run_id, rating)
        refusal = await self._record_rating(prompt, message.user, log)
        if refusal is not None:
            outbound = OutboundMessage(message.chat, delivery.reply_to, refusal)
            notices.append(functools.partial(self._confirm_press, outbound, log))
            return FAILED
        outbound = OutboundMessage(
            chat=message.chat,
            # thread 가 한 겹인 플랫폼은 최상위로 보내야 이 회신에 답글 (코멘트) 을 달 수 있다
            reply_to=delivery.reply_to if self._adapter.replies_nest else None,
            text=RATING_ACCEPTED.format(rating=rating),
        )
        notices.append(functools.partial(self._confirm_press, outbound, log, prompt))
        return COMPLETED

    async def _comment(
        self, message: InboundMessage, prompt: RatingPrompt, log: Any, notices: _Notices
    ) -> str:
        """Record a reply to a rating confirmation as a comment on that rating (#1092).

        평가는 append-only 라 같은 등급의 평가가 코멘트와 함께 한 건 더 남는다. 본문은 로그에 싣지
        않는다 (길이만).
        """
        log = log.bind(run_id=prompt.run_id, text_chars=len(message.text))
        comment = " ".join(message.text.split())  # control plane 은 개행을 받지 않는다
        reply: str | None
        if not comment:
            log.warning("channel rating comment refused", error_code=ErrorCode.VAL_002)
            reply = COMMENT_REFUSED_NOTICE
        else:
            # 허용 사용자 누구나 단다 — `by` 는 평가자가 아니라 답글을 단 사람이다
            reply = await self._record_rating(prompt, message.user, log, comment)
        outbound = OutboundMessage(message.chat, message.reply_to, reply or COMMENT_ACCEPTED)
        notices.append(functools.partial(self._confirm_press, outbound, log))
        return COMPLETED if reply is None else FAILED

    async def _record_rating(
        self, prompt: RatingPrompt, user: str, log: Any, comment: str | None = None
    ) -> str | None:
        """Post one rating; None when it was recorded, else the notice to answer with.

        재시도하지 않는다 — 멱등 키가 없어 평가가 두 번 쌓인다.
        """
        by = f"channel:{self._channel.name}:{user}"
        try:
            await self._control.rate(prompt.run_id, prompt.rating, by, comment)
        except AaestroError as err:
            if err.code == ErrorCode.NF_001:
                log.warning("channel run does not take ratings", error_code=err.code)
                return RATING_REFUSED_NOTICE
            if comment is not None and err.code == ErrorCode.VAL_002:
                log.warning("channel rating comment refused", error_code=err.code)
                return COMMENT_REFUSED_NOTICE
            log.error("channel rating failed", error_code=err.code)
            return RATING_FAILED_NOTICE if comment is None else COMMENT_FAILED_NOTICE
        log.info("channel rating recorded", rating=prompt.rating)
        return None

    async def _confirm_press(
        self, outbound: OutboundMessage, log: Any, prompt: RatingPrompt | None = None
    ) -> None:
        """Send a reply to a press or comment; with ``prompt`` its replies become comments."""
        try:
            message_id = await self._adapter.send(outbound)
        except Exception as err:  # noqa: BLE001 — 확인 전송 실패는 이미 접수된 입력을 되돌리지 않는다
            log.warning("channel button reply failed", cause=type(err).__name__)
            self._counters[OUTBOUND, FAILED].inc()
            return
        self._counters[OUTBOUND, COMPLETED].inc()
        if prompt is None:
            return
        try:
            await self._store.add_rating_prompt(
                self._channel.name, outbound.chat, message_id, prompt
            )
        except AaestroError as err:
            # 평가는 이미 남았다 — 이 회신의 답글만 코멘트가 되지 못한다
            log.warning("channel rating prompt not recorded", error_code=err.code)

    def _run_text(self, view: dict[str, Any], binding: Binding, kind: str) -> str:
        if kind == "run_failed":
            error = view.get("error")
            code = error.get("code") if isinstance(error, dict) else None
            shown = f" ({code})" if isinstance(code, str) and code in ErrorCode else ""
            return FAILURE_NOTICE.format(code=shown)
        if kind == FEEDBACK_PROMPT:
            return FEEDBACK_PROMPT_TEXT
        state = view.get("state")
        value = state.get(binding.target.result_key) if isinstance(state, dict) else None
        if value is None:
            return RESULT_MISSING_NOTICE
        text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        return _truncated(text, self._adapter.fits)

    def _not_deployed(
        self, message: InboundMessage, kind: str, name: str, code: str, log: Any, notices: _Notices
    ) -> str:
        log.warning("channel target is not deployed", target_kind=kind, error_code=code,
                    **{kind: name})  # fmt: skip
        notices.append(functools.partial(self._reply, message, NOT_DEPLOYED_NOTICE, log))
        return FAILED

    async def _notify_failure(self, message: InboundMessage, code: object, log: Any) -> None:
        shown = f" ({code})" if isinstance(code, str) and code in ErrorCode else ""
        await self._reply(message, FAILURE_NOTICE.format(code=shown), log)

    def _reply_text(self, value: Any) -> str:
        text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        return _truncated(text, lambda t: len(t) <= MAX_REPLY_CHARS and self._adapter.fits(t))

    async def _reply(self, message: InboundMessage, value: Any, log: Any) -> None:
        text = self._reply_text(value)
        outbound = OutboundMessage(chat=message.chat, reply_to=message.reply_to, text=text)
        try:
            await self._adapter.send(outbound)
        except Exception as err:  # noqa: BLE001 — 플랫폼마다 예외가 다르다, 응답 실패는 입력 처리를 되돌리지 않는다
            log.warning("channel reply failed", cause=type(err).__name__)
            self._counters[OUTBOUND, FAILED].inc()
            return
        self._counters[OUTBOUND, COMPLETED].inc()
