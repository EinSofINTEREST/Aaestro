"""One channel's gateway loop — receive, record, then submit a run or invoke an agent.

채널 하나의 게이트웨이. 받은 메시지를 기록한 뒤 곧바로 다음 메시지를 받고 (adapter 의 확인 계약),
처리 (run 제출 · direct invoke) 는 receive 루프 밖의 작업자가 한다. 제출한 run 의 결말은 별도
감시 태스크가 control plane 을 폴링해 묶인 대화로 보낸다 (at-most-once). 메시지 본문은 신뢰하지 않는
입력이다 — 바인딩의 ``input_key`` 값으로만 가고, 로그 · 에러 · 라벨에는 길이만 싣는다.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import time
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import structlog

from aaestro.channels.platforms.base import Button, OutboundMessage
from aaestro.channels.store import CLOSED, RETRY, SEND_FAILED, SENT
from aaestro.core.agent import TaskStatus
from aaestro.core.errors import NETWORK_RETRY, AaestroError, ErrorCode, require_encodable
from aaestro.core.identifiers import identifier_problem
from aaestro.resilience import retrying

if TYPE_CHECKING:
    import random
    from collections.abc import Awaitable, Callable

    from aaestro.channels.control_client import ControlClient
    from aaestro.channels.platforms.base import Adapter, InboundMessage
    from aaestro.channels.store import ChannelStore, RunWatch
    from aaestro.core.channel import Binding, BindingTarget, ChannelManifest
    from aaestro.observability.metrics import Metrics

MAX_CONCURRENT_MESSAGES = 4
"""채널 하나가 동시에 처리하는 메시지 수 — 느린 invoke 하나가 나머지를 막지 않게."""
MAX_REPLY_CHARS = 3500
"""응답 길이 상한 — 플랫폼 한 메시지 상한 (Telegram 4096자) 아래로 여유를 둔다."""
FAILURE_NOTICE = "The request could not be completed{code}."
"""agent 대상이 실패했을 때 대화에 보내는 안내 — 코드는 ``ErrorCode`` 멤버일 때만 싣는다 (태스크
결과의 코드는 에이전트가 쓴 값일 수 있다). 에러 message · details · 본문은 싣지 않는다."""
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
RUN_ID_PREFIX = "ch-"
SUBMITTABLE = frozenset({"ready", "degraded"})
"""저장된 READY 의 관측값 둘 — ``/v1/deployments`` 는 레플리카 하나가 unhealthy 면 ``degraded`` 를
보이지만 control plane 의 배포 선택 (``_sole_ready_deployment``) 은 저장된 READY 로 판정한다."""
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


def channel_run_id(channel: str, delivery_key: str) -> str:
    """The run id of a message — deterministic, so a replayed submit hits ``GRAPH_006``.

    재시작 뒤 같은 메시지를 다시 제출해도 같은 run id 라 control plane 이 이중 run 을 막는다.
    """
    digest = hashlib.sha256(f"{channel}\0{delivery_key}".encode()).hexdigest()
    return RUN_ID_PREFIX + digest[:32]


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
        store: Inbox dedup and conversation → run map.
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
        # run_id → (감시 시작, 현재 간격, 다음 조회). 메모리뿐이라 재시작하면
        # 모든 run 이 5초부터 다시 센다 (의도)
        self._polls: dict[str, tuple[float, float, float]] = {}
        self._next_prune: float | None = None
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
            queue: asyncio.Queue[InboundMessage] = asyncio.Queue()
            for message in await self._store.interrupted(self._channel.name):
                await self._abandon(message)
            for message in await self._store.pending(self._channel.name):
                queue.put_nowait(message)
            try:
                async with asyncio.TaskGroup() as group:
                    for _ in range(MAX_CONCURRENT_MESSAGES):
                        group.create_task(self._work(queue))
                    group.create_task(self._watch_runs())
                    await self._receive(queue)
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

    async def _abandon(self, message: InboundMessage) -> None:
        """Close a message whose agent call was interrupted by a crash — notice once, no re-call.

        호출 중에 죽은 메시지는 에이전트가 받았는지 알 수 없어 다시 부르지 않는다. 안내 전송이
        실패해도 done 으로 닫는다 — 재시작마다 안내를 반복하지 않는다.
        """
        log = self._log.bind(chat=message.chat, platform_user=message.user)
        log.error("channel agent call interrupted by restart, not retried")
        # 먼저 닫고 안내한다 — 닫기 실패는 다음 재시작에 맡기고, 안내는 많아야 한 번이다
        try:
            await self._store.mark_done(self._channel.name, message.delivery_key)
        except AaestroError as err:
            log.error("channel message could not be marked done", error_code=err.code)
            return
        await self._notify_failure(message, None, log)
        self._counters[INBOUND, FAILED].inc()

    async def _receive(self, queue: asyncio.Queue[InboundMessage]) -> None:
        while True:
            message = await self._adapter.receive()
            if not self._storable(message):
                continue
            # 이미 기록된 것 (재전달) 은 다시 처리하지 않는다
            if await self._store.record(self._channel.name, message):
                queue.put_nowait(message)

    def _storable(self, message: InboundMessage) -> bool:
        """Refuse a message that cannot be stored or sent (a lone surrogate) before recording.

        기록할 수 없는 메시지는 다음 receive 가 확인해 버린다 — 영구히 보낼 수 없으므로
        재전달도 같다.
        값은 싣지 않는다 (``chat`` · ``platform_user`` 도 그 값일 수 있다).
        """
        fields = (message.delivery_key, message.conversation_key, message.chat, message.user,
                  message.text, message.reply_to)  # fmt: skip
        try:
            require_encodable(fields, message="channel message cannot be encoded")
        except AaestroError as err:
            self._log.error("channel message refused before recording", error_code=err.code)
            self._counters[INBOUND, FAILED].inc()
            return False
        return True

    async def _work(self, queue: asyncio.Queue[InboundMessage]) -> None:
        while True:
            await self.handle(await queue.get())

    async def handle(self, message: InboundMessage) -> None:
        """Handle one recorded message and mark it done — failures are logged and counted.

        한 메시지의 실패가 게이트웨이를 멈추지 않는다. 실패도 ``done`` 이다 — 재시작이 실패한
        메시지를 끝없이 다시 보내지 않게.
        """
        log = self._log.bind(chat=message.chat, platform_user=message.user)
        try:
            status = await self._dispatch(message, log)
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
            await self._store.mark_done(self._channel.name, message.delivery_key)
        except AaestroError as err:
            # pending 으로 남아 재시작이 다시 처리한다 — run 제출은 같은 run id 라 이중 run 이 없다
            log.error("channel message could not be marked done", error_code=err.code)
        self._counters[INBOUND, status].inc()

    async def _dispatch(self, message: InboundMessage, log: Any) -> str | None:
        """The inbound status to count; None leaves the message pending (nothing was called)."""
        if message.user not in self._allow:
            log.warning(
                "channel message from a user outside the allow list",
                error_code=ErrorCode.CHAN_001,
                text_chars=len(message.text),
            )
            return DENIED
        if message.button is not None:
            # 눌림은 빈 입력의 run 이 아니라 승인 결정이다
            return await self._decide(message, log)
        binding = self._channel.spec.binding_for(message.chat, message.is_direct)
        if binding is None:
            log.info("channel message matches no binding", text_chars=len(message.text))
            return DENIED
        target = binding.target
        if target.graph is not None:
            return await self._submit(message, binding, target.graph, log)
        return await self._invoke(message, target, log)

    async def _submit(
        self, message: InboundMessage, binding: Binding, graph: str, log: Any
    ) -> str | None:
        target = binding.target
        deployment = target.deployment
        if deployment is None:
            ready = await self._ready_deployments(graph)
            if len(ready) != 1:
                code = ErrorCode.NF_001 if not ready else ErrorCode.RT_010
                return await self._not_deployed(message, "graph", graph, code, log)
            deployment = ready[0]
        run_id = channel_run_id(self._channel.name, message.delivery_key)
        log = log.bind(run_id=run_id)
        payload = {target.input_key: message.text}
        # 메시지마다 새 run 이다 — 같은 대화의 후속 메시지를 진행 중 run 에 steer 하는 것은 #367
        try:
            await retrying(
                NETWORK_RETRY,
                lambda: self._control.submit_run(deployment, payload, run_id=run_id),
                sleep=self._sleep,
                rng=self._rng,
                channel=self._channel.name,
                platform=self._channel.spec.platform,
                run_id=run_id,
            )
        except AaestroError as err:
            if err.code in NOT_DEPLOYED_CODES:
                return await self._not_deployed(message, "graph", graph, err.code, log)
            if err.code != ErrorCode.GRAPH_006:
                raise
            # 앞선 시도가 접수됐다 (timeout 뒤 재시도 · 재시작 복구) — 완료로 센다. 재시작 복구는
            # 드물게 두 번 셀 수 있다 (감수)
            if not await self._bind(message, binding, run_id, log):
                return None
            log.info("channel run was already submitted")
            return COMPLETED
        if not await self._bind(message, binding, run_id, log):
            return None
        log.info("channel run submitted", text_chars=len(message.text))
        return COMPLETED

    async def _bind(self, message: InboundMessage, binding: Binding, run_id: str, log: Any) -> bool:
        """Record the run for the conversation; False leaves the message pending.

        run 은 이미 접수됐다 — 여기서 실패해 done 으로 닫으면 감시 행이 영영 생기지 않는다.
        pending 으로 두면 재시작 복구가 같은 run id 로 다시 제출해 GRAPH_006 → 여기로 온다.
        """
        try:
            await self._store.bind(self._channel.name, message.conversation_key, run_id)
            if binding.deliver:
                await self._store.watch(
                    self._channel.name, run_id, message.chat, message.is_direct, message.reply_to
                )
        except AaestroError as err:
            log.error("channel run not recorded, message left pending", error_code=err.code)
            return False
        return True

    async def _watch_runs(self) -> None:
        while True:
            if self._next_prune is None or self._clock() >= self._next_prune:
                self._next_prune = self._clock() + STORE_PRUNE_INTERVAL_S
                await self.prune_store()
            await self.poll_runs()
            await self._poll_sleep(RUN_POLL_INTERVAL_S)

    async def prune_store(self) -> None:
        """Delete finished store rows past the retention — a failure is logged and retried later.

        보존 기간이 지난 끝난 행을 지운다. 실패해도 감시 · 수신은 계속한다.
        """
        try:
            inbox, deliveries, notices = await self._store.prune(
                self._channel.name, STORE_RETENTION
            )
        except AaestroError as err:
            self._log.warning("channel store prune failed", error_code=err.code)
            return
        if inbox or deliveries or notices:
            self._log.info(
                "channel store pruned",
                inbox=inbox,
                run_deliveries=deliveries,
                gate_notices=notices,
            )

    def _due(self, run_id: str, now: float) -> bool:
        """Whether a watched run is polled this cycle — long-lived runs back off to a minute.

        오래 감시한 run 은 간격을 늘린다. 주기 흔들림에 늦지 않게 반 주기의 여유를 둔다.
        """
        first, _, next_at = self._polls.setdefault(run_id, (now, RUN_POLL_INTERVAL_S, now))
        if now - first < RUN_POLL_BACKOFF_AFTER_S:
            return True
        return now + RUN_POLL_INTERVAL_S / 2 >= next_at

    def _polled(self, run_id: str, now: float) -> None:
        first, interval, _ = self._polls[run_id]
        if now - first >= RUN_POLL_BACKOFF_AFTER_S:
            interval = min(interval * 2, RUN_POLL_MAX_INTERVAL_S)
            self._polls[run_id] = (first, interval, now + interval)

    async def poll_runs(self) -> None:
        """Check every watched run once — a failure is logged and waits for the next cycle.

        한 run 의 실패가 다른 run · inbound 처리를 멈추지 않는다. 오래 감시한 run 은 묻는 간격이
        60초까지 늘어난다 (승인 알림 · 종료 전달이 그만큼 늦을 수 있다).
        """
        try:
            watched = await self._store.watched(self._channel.name)
        except AaestroError as err:
            self._log.warning("channel run watches could not be read", error_code=err.code)
            return
        now = self._clock()
        live = {watch.run_id for watch in watched}
        for run_id in self._polls.keys() - live:
            del self._polls[run_id]
        for watch in watched:
            if not self._due(watch.run_id, now):
                continue
            log = self._log.bind(run_id=watch.run_id, chat=watch.chat)
            try:
                await self._check_run(watch, log)
            except AaestroError as err:
                log.warning("channel run delivery check failed", error_code=err.code)
            except Exception as err:  # noqa: BLE001 — 한 run 의 결함이 감시 · 채널을 멈추지 않게
                log.warning(
                    "channel run delivery check failed",
                    error_code=ErrorCode.INTERNAL_001,
                    cause=type(err).__name__,
                )
            finally:
                self._polled(watch.run_id, now)

    async def _check_run(self, watch: RunWatch, log: Any) -> None:
        name = self._channel.name
        try:
            view = await self._control.get_run(watch.run_id)
        except AaestroError as err:
            if err.code != ErrorCode.NF_001:
                raise
            await self._store.settle(name, watch.run_id, CLOSED)
            log.warning("channel run is unknown to the control plane", error_code=err.code)
            return
        status = view.get("status")
        if status == WAITING:
            await self._notify_gate(watch, view, log)
            return
        if status not in RUN_ENDED:
            return
        binding = self._channel.spec.binding_for(watch.chat, watch.is_direct)
        kind = {"completed": "run_result", "failed": "run_failed"}.get(str(status))
        if binding is None or kind not in binding.deliver:
            await self._store.settle(name, watch.run_id, CLOSED)
            log.info("channel run ended, nothing to deliver", status=status)
            return
        text = self._run_text(view, binding, kind)
        # 보내기 전에 기록한다 — 기록하지 못하면 보내지 않는다 (예외가 그대로 올라간다)
        if not await self._store.mark_sending(name, watch.run_id, kind):
            return
        outbound = OutboundMessage(chat=watch.chat, reply_to=watch.reply_to, text=text)
        try:
            await self._adapter.send(outbound)
        except Exception as err:  # noqa: BLE001 — 플랫폼마다 예외가 다르다
            retry = surely_not_received(err)
            code = err.code if isinstance(err, AaestroError) else None
            log.warning("channel run delivery failed", kind=kind, error_code=code,
                        cause=type(err).__name__, retried=retry)  # fmt: skip
            self._counters[OUTBOUND, FAILED].inc()
            await self._store.settle(name, watch.run_id, RETRY if retry else SEND_FAILED)
            return
        self._counters[OUTBOUND, COMPLETED].inc()
        log.info("channel run delivered", kind=kind)
        await self._store.settle(name, watch.run_id, SENT)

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

    async def _decide(self, message: InboundMessage, log: Any) -> str:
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
        notice = await self._store.gate_notice(name, gate_id)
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
        try:
            await self._adapter.send(
                OutboundMessage(chat=message.chat, reply_to=notice.reply_to, text=reply)
            )
        except Exception as err:  # noqa: BLE001 — 확인 전송 실패는 이미 접수된 결정을 되돌리지 않는다
            log.warning("channel decision reply failed", cause=type(err).__name__)
            self._counters[OUTBOUND, FAILED].inc()
        else:
            self._counters[OUTBOUND, COMPLETED].inc()
        return status

    def _run_text(self, view: dict[str, Any], binding: Binding, kind: str) -> str:
        if kind == "run_failed":
            error = view.get("error")
            code = error.get("code") if isinstance(error, dict) else None
            shown = f" ({code})" if isinstance(code, str) and code in ErrorCode else ""
            return FAILURE_NOTICE.format(code=shown)
        state = view.get("state")
        value = state.get(binding.target.result_key) if isinstance(state, dict) else None
        if value is None:
            return RESULT_MISSING_NOTICE
        text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        return _truncated(text, self._adapter.fits)

    async def _ready_deployments(self, graph: str) -> list[str]:
        items = await retrying(
            NETWORK_RETRY,
            self._control.list_deployments,
            sleep=self._sleep,
            rng=self._rng,
            channel=self._channel.name,
            platform=self._channel.spec.platform,
        )
        return [
            item["deployment_id"]
            for item in items
            if item.get("graph") == graph
            and item.get("status") in SUBMITTABLE
            and isinstance(item.get("deployment_id"), str)
        ]

    async def _not_deployed(
        self, message: InboundMessage, kind: str, name: str, code: str, log: Any
    ) -> str:
        log.warning("channel target is not deployed", target_kind=kind, error_code=code,
                    **{kind: name})  # fmt: skip
        await self._reply(message, NOT_DEPLOYED_NOTICE, log)
        return FAILED

    async def _invoke(self, message: InboundMessage, target: BindingTarget, log: Any) -> str | None:
        log = log.bind(agent=str(target.agent))
        try:
            return await self._invoke_agent(message, target, log)
        except AaestroError as err:
            if err.code not in NOT_DEPLOYED_CODES:
                await self._notify_failure(message, err.code, log)
                raise
            return await self._not_deployed(message, "agent", str(target.agent), err.code, log)
        except Exception:
            # 취소는 Exception 이 아니라 안내 없이 그대로 간다 — 실패 기록 · 계수는 handle 몫
            await self._notify_failure(message, ErrorCode.INTERNAL_001, log)
            raise

    async def _notify_failure(self, message: InboundMessage, code: object, log: Any) -> None:
        shown = f" ({code})" if isinstance(code, str) and code in ErrorCode else ""
        await self._reply(message, FAILURE_NOTICE.format(code=shown), log)

    async def _invoke_agent(
        self, message: InboundMessage, target: BindingTarget, log: Any
    ) -> str | None:
        agent = str(target.agent)
        # 호출 전에 표식을 남긴다 — 호출 뒤 done 전에 죽으면 재시작이 다시 부르지 않고 안내한다
        try:
            await self._store.mark_invoking(self._channel.name, message.delivery_key)
        except AaestroError as err:
            # 아무것도 부르지 않았다 — 닫지 않고 pending 으로 남겨 재시작이 정상 처리하게 한다
            log.error("channel message could not be marked invoking", error_code=err.code)
            return None
        result = await self._control.invoke_agent(
            agent, {target.input_key: message.text}, deployment=target.deployment
        )
        if result.get("status") != TaskStatus.COMPLETED:
            error = result.get("error")
            code = error.get("code") if isinstance(error, dict) else None
            log.error("channel agent task failed", error_code=code)
            await self._notify_failure(message, code, log)
            return FAILED
        log.info("channel agent task completed", text_chars=len(message.text))
        output = result.get("output")
        if target.reply_key is None:
            return COMPLETED
        if isinstance(output, dict) and target.reply_key in output:
            await self._reply(message, output[target.reply_key], log)
        else:
            log.warning("channel agent output has no reply key", reply_key=target.reply_key)
        return COMPLETED

    async def _reply(self, message: InboundMessage, value: Any, log: Any) -> None:
        text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        text = _truncated(text, lambda t: len(t) <= MAX_REPLY_CHARS and self._adapter.fits(t))
        outbound = OutboundMessage(chat=message.chat, reply_to=message.reply_to, text=text)
        try:
            await self._adapter.send(outbound)
        except Exception as err:  # noqa: BLE001 — 플랫폼마다 예외가 다르다, 응답 실패는 입력 처리를 되돌리지 않는다
            log.warning("channel reply failed", cause=type(err).__name__)
            self._counters[OUTBOUND, FAILED].inc()
            return
        self._counters[OUTBOUND, COMPLETED].inc()
