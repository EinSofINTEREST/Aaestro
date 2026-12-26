"""Channel gateway over the real session API — idempotency, carry-over and delivery (#1166).

control plane 은 진짜 ``create_app`` + ``SessionService`` (fake 런타임 · direct) 를 httpx ASGI
로 붙인다 — 같은 ``message_id`` 의 멱등과 이어받은 세션이 mock 이 아니라 세션 서비스를 지난다.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from structlog.testing import capture_logs

from aaestro.channels.control_client import ControlClient
from aaestro.channels.gateway import (
    FAILURE_NOTICE,
    NOT_DEPLOYED_NOTICE,
    STEER_ACCEPTED_NOTICE,
    STEER_UNAVAILABLE_NOTICE,
    Gateway,
)
from aaestro.channels.platforms.base import InboundMessage
from aaestro.channels.platforms.fake import FakeAdapter
from aaestro.channels.store import ChannelStore
from aaestro.core.agent import TaskResult
from aaestro.core.channel import ChannelManifest
from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.observability.metrics import Metrics
from aaestro.orchestrator.control import create_app
from aaestro.orchestrator.runstore import SqliteRunStore
from aaestro.orchestrator.session_runs import SessionService, carry_id
from aaestro.orchestrator.sessions import IgnoreCause, InMemorySessionStore, TurnRole, TurnState
from aaestro.runtime.direct import DirectTask
from tests.fixtures.keys import ECHO, RESEARCH_PIPELINE
from tests.unit.orchestrator.test_session_runs import (
    ChatRuntime,
    Clock,
    FakeDirect,
    SteeringRuntime,
    ready,
    settle,
    wired,
)

CHANNEL_TOKEN = "channel-token-secret"  # noqa: S105 — 테스트 값
IDLE_CLOSE_S = 60


def manifest(*, followup: str = "new_run", idle_close_s: int | None = None) -> ChannelManifest:
    target: dict[str, Any] = {
        "graph": RESEARCH_PIPELINE, "input_key": "message", "history_key": "history",
        "result_key": "reply",
    }  # fmt: skip
    if idle_close_s is not None:
        target["idle_close_s"] = idle_close_s
    return ChannelManifest.model_validate(
        {
            "apiVersion": "aaestro/v1",
            "kind": "Channel",
            "metadata": {"name": "ops", "version": "0.1.0"},
            "spec": {
                "platform": "telegram",
                "secrets": {"bot": "OPS_BOT_TOKEN"},
                "bindings": [
                    {"match": {"chat": "c1"}, "target": target, "followup": followup,
                     "deliver": ["run_result", "run_failed"]},
                    {"match": {"direct": True},
                     "target": {"agent": ECHO, "input_key": "q", "reply_key": "answer"}},
                ],
                "users": {"allow": ["u1"]},
            },
        }
    )  # fmt: skip


def message(n: int, *, text: str | None = None, chat: str = "c1") -> InboundMessage:
    return InboundMessage(
        platform="telegram",
        delivery_key=f"{chat}:{n}",
        session_key=chat,  # thread 없는 대화는 대화 전체가 세션이다
        chat=chat,
        user="u1",
        is_direct=chat == "dm",
        text=text if text is not None else f"m{n}",
        reply_to=str(n),
    )


async def no_sleep(_: float) -> None:
    return None


class Flaky(httpx.AsyncBaseTransport):
    """메시지 보내기를 몇 번 실패시킨다 — 닿기 전에 끊거나 (``refuse``) 받은 뒤 답만 잃는다."""

    def __init__(self, inner: httpx.AsyncBaseTransport) -> None:
        self.inner = inner
        self.refuse = 0
        self.lose = 0
        self.posts = 0

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path.endswith("/messages"):
            self.posts += 1
            if self.refuse:
                self.refuse -= 1
                raise httpx.ConnectError("down", request=request)
            response = await self.inner.handle_async_request(request)
            if self.lose:
                self.lose -= 1
                raise httpx.ReadTimeout("answer lost", request=request)
            return response
        return await self.inner.handle_async_request(request)


class Ticks:
    """게이트웨이의 단조 시계와 poll 대기 — 대기는 시계를 넘기고 차례만 넘긴다 (실제 대기 없음)."""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.now += seconds
        await asyncio.sleep(0)


class Stack:
    """진짜 control plane 과 그것을 보는 게이트웨이 한 벌."""

    def __init__(self, tmp_path, *, runtime=None, channel=None, direct=None) -> None:
        self.deployments = {"dep-1": ready()}
        self.clock = Clock()
        self.run_store = SqliteRunStore(path=str(tmp_path / "runs.db"))
        self.runtime = runtime or ChatRuntime()
        self.session_store = InMemorySessionStore()
        if direct is not None:
            self.sessions = SessionService(store=self.session_store, direct=direct)  # type: ignore[arg-type]
            runs = None
        else:
            self.sessions = wired(
                self.runtime,
                self.run_store,
                self.session_store,
                clock=self.clock,
                deployments=self.deployments,
            )
            runs = self.sessions.runs
        app = create_app(
            self.run_store, token="op", channel_token=CHANNEL_TOKEN, runs=runs,
            sessions=self.sessions,
        )  # fmt: skip
        self.transport = Flaky(httpx.ASGITransport(app=app))
        self.control = ControlClient("http://cp", CHANNEL_TOKEN, transport=self.transport)
        self.store = ChannelStore(tmp_path / "channels.db")
        self.adapter = FakeAdapter()
        self.metrics = Metrics()
        self.channel = channel or manifest()

    def gateway(self, store: ChannelStore | None = None, ticks: Ticks | None = None) -> Gateway:
        if ticks is None:
            return Gateway(
                self.channel, self.adapter, store or self.store, self.control, self.metrics,
                sleep=no_sleep, poll_sleep=no_sleep,
            )  # fmt: skip
        return Gateway(
            self.channel, self.adapter, store or self.store, self.control, self.metrics,
            sleep=no_sleep, poll_sleep=ticks.sleep, clock=ticks,
        )  # fmt: skip

    async def deliver(self, *messages: InboundMessage, store: ChannelStore | None = None) -> None:
        """기록하고 처리한다 — 게이트웨이 ``run`` 의 수신 단계와 같다."""
        target = store or self.store
        for m in messages:
            if await target.record("ops", m):
                await self.gateway(target).handle(m)

    def user_turns(self) -> list[tuple[str, str]]:
        return [
            (sid, t.text)
            for sid in (r.session_id for r in self.session_store.list())
            for t in self.session_store.turns(sid)
            if t.role == "user"
        ]

    async def close(self) -> None:
        await self.control.aclose()
        await self.store.close()
        await self.sessions.close()
        self.run_store.close()


@pytest.fixture
async def stack(tmp_path):
    made: list[Stack] = []

    def build(**kwargs: Any) -> Stack:
        made.append(Stack(tmp_path, **kwargs))
        return made[-1]

    yield build
    for s in made:
        await s.close()


def sent(s: Stack) -> list[str]:
    return [m.text for m in s.adapter.sent]


async def test_two_messages_of_a_telegram_chat_land_in_one_session(stack):
    s = stack()

    await s.deliver(message(1))
    await settle(s.sessions)
    await s.deliver(message(2))
    await settle(s.sessions)

    assert len(s.session_store.list()) == 1
    assert [text for _, text in s.user_turns()] == ["m1", "m2"]
    # 두 번째 run 은 첫 대화를 이력으로 받는다 — 같은 세션이라는 뜻
    assert [e["text"] for e in s.runtime.inputs[1]["history"]] == ["m1", "echo:m1"]


async def test_redelivered_and_replayed_message_starts_one_run(stack):
    s = stack()

    await s.deliver(message(1), message(1))  # 플랫폼 재전달 — inbox 가 거른다
    # 재시작 복구 — mark_done 전에 죽었다면 같은 메시지를 다시 처리한다 (같은 message_id)
    await s.gateway().handle(message(1))
    await settle(s.sessions)

    assert len(s.runtime.inputs) == 1
    assert len(s.run_store.list()) == 1
    assert len(s.user_turns()) == 1


class MapFails(ChannelStore):
    """세션을 만든 뒤 대응표 기록에서 한 번 죽는 저장소 — 그 사이에 죽은 게이트웨이."""

    def __init__(self, path) -> None:
        super().__init__(path)
        self.fail = True

    async def claim_session(self, channel, session_key, session_id):
        if self.fail:
            self.fail = False
            raise AaestroError(
                category=ErrorCategory.STORAGE, code=ErrorCode.STOR_003, message="x", retryable=True
            )
        return await super().claim_session(channel, session_key, session_id)


async def test_crash_between_create_and_mapping_starts_one_run(stack, tmp_path):
    s = stack()
    broken = MapFails(tmp_path / "broken.db")

    await s.deliver(message(1), store=broken)
    assert [m.delivery_key for m in await broken.pending("ops")] == ["c1:1"]
    # 재시작 — pending 을 다시 처리한다
    for pending in await broken.pending("ops"):
        await s.gateway(broken).handle(pending)
    await settle(s.sessions)
    await broken.close()

    assert len(s.runtime.inputs) == 1
    # 먼저 만든 세션은 메시지 없이 남는다 (빈 세션) — run 은 하나다
    assert len(s.session_store.list()) == 2
    assert len(s.user_turns()) == 1


async def test_carried_over_session_moves_the_mapping(stack):
    s = stack(channel=manifest(idle_close_s=IDLE_CLOSE_S))

    await s.deliver(message(1))
    await settle(s.sessions)
    first = await s.store.session_for("ops", "c1")
    # 세션 저장소의 활동 시각은 벽시계라 그 시각 기준으로 시계를 넘긴다
    (record,) = s.session_store.list()
    s.clock.now = record.last_activity + IDLE_CLOSE_S + 1
    await s.deliver(message(2))
    await settle(s.sessions)
    s.clock.now = record.last_activity  # 이어받은 세션은 조용하지 않다
    await s.deliver(message(3))
    await settle(s.sessions)

    assert first is not None
    carried = carry_id(first)
    assert await s.store.session_for("ops", "c1") == carried
    assert [(sid == carried, text) for sid, text in s.user_turns()] == [
        (False, "m1"), (True, "m2"), (True, "m3"),
    ]  # fmt: skip


async def test_operator_closed_session_opens_a_new_one(stack):
    s = stack()

    await s.deliver(message(1))
    await settle(s.sessions)
    first = await s.store.session_for("ops", "c1")
    assert first is not None
    await s.sessions.close_session(first)
    await s.deliver(message(2))
    await settle(s.sessions)

    second = await s.store.session_for("ops", "c1")
    assert second not in (None, first)
    assert [text for sid, text in s.user_turns() if sid == second] == ["m2"]
    assert [i["message"] for i in s.runtime.inputs] == ["m1", "m2"]
    assert await s.store.pending("ops") == []


async def test_queued_message_result_is_delivered_after_its_run_starts(stack):
    s = stack()
    s.runtime.gate.clear()

    await s.deliver(message(1))
    await s.deliver(message(2))  # 진행 중 run 이 있어 큐에 선다
    assert sent(s) == []
    s.runtime.gate.set()
    await settle(s.sessions)
    await s.gateway().poll_runs()  # 턴에 run 이 생겨 run 감시로 옮긴다
    await s.gateway().poll_runs()  # 두 run 의 결과를 보낸다
    await s.gateway().poll_runs()

    assert sorted(sent(s)) == ["echo:m1", "echo:m2"]
    assert await s.store.watched_turns("ops") == []


@pytest.mark.parametrize(
    ("runtime", "followup", "notice"),
    [
        (SteeringRuntime(), "steer", STEER_ACCEPTED_NOTICE),
        (SteeringRuntime(supported=False), "steer", STEER_UNAVAILABLE_NOTICE),
        (ChatRuntime(), "ignore", None),
    ],
    ids=["steered", "steer-unavailable", "ignored"],
)
async def test_followup_while_busy_sends_its_notice(stack, runtime, followup, notice):
    s = stack(runtime=runtime, channel=manifest(followup=followup))
    runtime.gate.clear()

    await s.deliver(message(1))
    await s.deliver(message(2))
    runtime.gate.set()
    await settle(s.sessions)

    assert sent(s) == ([notice] if notice else [])
    assert [m.reply_to for m in s.adapter.sent] == (["2"] if notice else [])
    assert len(runtime.inputs) == 1, "followup 은 새 run 을 띄우지 않는다"
    assert inbound_count(s, "failed") == 0, "의도된 무시는 실패가 아니다"


async def test_agent_reply_is_delivered_from_the_session_turn(stack):
    s = stack(direct=FakeDirect())

    await s.deliver(message(1, text="hi", chat="dm"))
    await settle(s.sessions)
    await s.gateway().poll_runs()
    await s.gateway().poll_runs()

    assert sent(s) == ["re:hi"]
    assert [m.reply_to for m in s.adapter.sent] == ["1"]


class SilentDirect(FakeDirect):
    """답 키 없이 끝나는 에이전트 — 세션은 답 턴을 쓰지 않는다."""

    async def invoke(self, task: DirectTask) -> TaskResult:
        return TaskResult.completed(task.request, output={})


async def test_agent_turn_without_answer_sends_the_failure_notice(stack):
    s = stack(direct=SilentDirect())

    await s.deliver(message(1, chat="dm"))
    await settle(s.sessions)
    await s.gateway().poll_runs()

    assert sent(s) == [FAILURE_NOTICE.format(code="")]


async def test_running_gateway_delivers_a_graph_result_end_to_end(stack):
    s = stack()
    s.adapter.push(message(1))

    task = asyncio.create_task(s.gateway().run())
    try:
        for _ in range(2000):
            if sent(s):
                break
            await asyncio.sleep(0.001)
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    assert sent(s) == ["echo:m1"]


async def test_redeployed_graph_moves_the_conversation_to_a_session_on_the_new_deployment(stack):
    """세션은 만들 때의 배포에 묶인다 — 배포를 고르지 않은 바인딩은 재배포 뒤 새 세션으로 간다."""
    s = stack()
    await s.deliver(message(1))
    await settle(s.sessions)
    first = await s.store.session_for("ops", "c1")
    del s.deployments["dep-1"]
    s.deployments["dep-2"] = dataclasses.replace(ready(), deployment_id="dep-2")

    await s.deliver(message(2))
    await settle(s.sessions)

    second = await s.store.session_for("ops", "c1")
    assert second not in (None, first)
    assert s.session_store.get(second).target["deployment"] == "dep-2"
    assert [i["message"] for i in s.runtime.inputs] == ["m1", "m2"]
    assert sent(s) == []  # not-deployed 안내 없이 새 배포로 간다
    assert await s.store.pending("ops") == []


async def test_retryable_submit_failure_is_replayed_and_its_result_delivered(stack, monkeypatch):
    """control plane 이 retryable 제출 실패 (STOR_003) 로 턴을 큐로 되돌리고 오류를 올려도
    메시지는 실패로 닫히지 않는다 — 같은 message_id 의 재시도가 그 턴을 받아 감시가 생긴다."""
    s = stack()
    real_submit = s.sessions.runs.submit

    async def busy(*_args: Any, **_kwargs: Any) -> Any:
        raise AaestroError(
            category=ErrorCategory.STORAGE, code=ErrorCode.STOR_003, message="busy", retryable=True
        )

    monkeypatch.setattr(s.sessions.runs, "submit", busy)
    await s.deliver(message(1))
    assert await s.store.pending("ops") == []
    assert len(await s.store.watched_turns("ops")) == 1
    assert len(s.user_turns()) == 1

    monkeypatch.setattr(s.sessions.runs, "submit", real_submit)
    await s.sessions.sweep()
    await settle(s.sessions)
    await s.gateway().poll_runs()
    await s.gateway().poll_runs()

    assert sent(s) == ["echo:m1"]
    assert len(s.runtime.inputs) == 1


class UndeployedDirect(FakeDirect):
    """에이전트가 배포되지 않은 동안의 direct — 준비 단계에서 NF_001."""

    def prepare(self, agent, task_input, config, *, deployment=None) -> DirectTask:
        raise AaestroError(
            category=ErrorCategory.NOT_FOUND, code=ErrorCode.NF_001, message="not deployed"
        )


async def test_undeployed_agent_keeps_the_one_session_and_sends_the_notice(stack):
    """agent 세션은 배포에 묶이지 않는다 — 미배포 동안 메시지마다 세션을 갈아 끼우지 않는다."""
    s = stack(direct=UndeployedDirect())

    await s.deliver(message(1, chat="dm"))
    first = await s.store.session_for("ops", "dm")
    await s.deliver(message(2, chat="dm"))

    assert first is not None
    assert await s.store.session_for("ops", "dm") == first
    assert len(s.session_store.list()) == 1
    assert sent(s) == ["The target of this channel is not deployed right now."] * 2


@pytest.mark.parametrize("failure", ["refuse", "lose"])
async def test_message_left_pending_by_an_outage_is_retried_without_a_restart(stack, failure):
    """control plane 이 세 번 실패한 뒤 회복하면 재시작 없이 그 메시지가 들어간다 (run 은 한 번).

    ``lose`` 는 control plane 이 첫 시도에서 턴을 이미 받았는데 답만 잃은 경우다.
    """
    s = stack()
    setattr(s.transport, failure, 3)  # POST_RETRY 세 번 모두 실패 — 메시지는 pending 으로 남는다
    ticks = Ticks()
    s.adapter.push(message(1))

    task = asyncio.create_task(s.gateway(ticks=ticks).run())
    try:
        for _ in range(5000):
            # 답 전달과 닫기 (mark_done) 는 순서가 정해져 있지 않다 — 둘 다 기다린다
            if sent(s) and not await s.store.pending("ops"):
                break
            await asyncio.sleep(0.001)
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    assert sent(s) == ["echo:m1"]
    assert [m.reply_to for m in s.adapter.sent] == ["1"]
    assert len(s.runtime.inputs) == 1
    assert len(s.user_turns()) == 1
    assert s.transport.posts == 4
    assert await s.store.pending("ops") == []


async def run_until(s: Stack, done: Callable[[], bool]) -> None:
    """게이트웨이 ``run`` 을 (Ticks 시계로) 띄우고 조건이 서면 멈춘다."""
    task = asyncio.create_task(s.gateway(ticks=Ticks()).run())
    try:
        for _ in range(5000):
            if done():
                break
            await asyncio.sleep(0.001)
        else:
            raise AssertionError("condition never held")
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


def inbound_count(s: Stack, status: str) -> float | None:
    labels = {"platform": "telegram", "direction": "inbound", "status": status}
    return s.metrics.registry.get_sample_value("aaestro_channel_messages_total", labels)


def received_long_ago(s: Stack) -> None:
    """다음 기록의 받은 시각을 두 시간 전으로 — 기록 뒤 `now` 로 돌린다."""
    s.store.clock = lambda: datetime.now(UTC) - timedelta(hours=2)


def now(s: Stack) -> None:
    s.store.clock = lambda: datetime.now(UTC)


async def test_startup_watches_a_long_pending_message_whose_turn_exists(stack, monkeypatch):
    """크래시 직전 접수된 메시지 (post 뒤 mark_done 전) — 받은 지 상한이 지났으면 기동이 다시 보내지
    않고, 매핑된 세션의 같은 message_id 턴을 찾아 감시를 건다. run 은 한 번이고 결과가 원래 대화로
    간다 (실패 안내 · 실패 계수 없음). 완료는 메시지 하나당 정확히 한 번 센다.
    """
    s = stack()
    received_long_ago(s)
    inbound = message(1)
    assert await s.store.record("ops", inbound)
    now(s)
    real_mark_done = s.store.mark_done

    async def crashed(channel: str, delivery_key: str) -> bool:
        raise AaestroError(
            category=ErrorCategory.STORAGE, code=ErrorCode.STOR_003, message="x", retryable=True
        )

    monkeypatch.setattr(s.store, "mark_done", crashed)
    await s.gateway().handle(inbound)  # 접수됐지만 pending 으로 남는다
    await settle(s.sessions)
    assert len(s.runtime.inputs) == 1
    monkeypatch.setattr(s.store, "mark_done", real_mark_done)
    posts = s.transport.posts
    # handle 은 닫지 못했으므로 세지 않았다 — 닫는 확인 경로가 한 번 센다
    assert not inbound_count(s, "completed")

    with capture_logs() as logs:
        # 답은 감시가 보내고 계수는 닫기 (mark_done) 뒤에 오른다 — 둘 다 기다린다
        await run_until(s, lambda: bool(sent(s)) and inbound_count(s, "completed") == 1)

    assert sent(s) == ["echo:m1"]
    assert s.transport.posts == posts  # 다시 보내지 않았다
    assert len(s.runtime.inputs) == 1
    assert len(s.user_turns()) == 1
    assert await s.store.pending("ops") == []
    assert inbound_count(s, "failed") == 0
    assert inbound_count(s, "completed") == 1
    assert any(e["event"] == "channel message pending too long was accepted, closed" for e in logs)


async def test_startup_closes_a_long_pending_message_without_a_turn(stack):
    """매핑된 세션에 그 메시지의 턴이 없으면 다시 보내지 않고 실패로 닫는다 — 늦은 run 이 없다."""
    s = stack()
    await s.deliver(message(1))  # 대화의 세션과 매핑을 만든다
    await settle(s.sessions)
    received_long_ago(s)
    assert await s.store.record("ops", message(2))
    now(s)
    posts = s.transport.posts

    await run_until(s, lambda: inbound_count(s, "failed") == 1)

    assert s.transport.posts == posts
    assert len(s.runtime.inputs) == 1
    assert [text for _, text in s.user_turns()] == ["m1"]
    assert await s.store.pending("ops") == []


async def test_startup_closes_a_long_pending_message_of_an_unmapped_conversation(stack):
    """매핑이 없으면 보낸 적이 없다 — 세션을 만들거나 묻지 않고 실패로 닫는다."""
    s = stack()
    received_long_ago(s)
    assert await s.store.record("ops", message(1))
    now(s)

    await run_until(s, lambda: inbound_count(s, "failed") == 1)

    assert s.transport.posts == 0
    assert s.session_store.list() == []
    assert s.runtime.inputs == []
    assert await s.store.pending("ops") == []


# --- CodeRabbit 지적 (#1210) — 재처리 · 재전송 · 닫힌 세션 ------------------------------


async def test_control_plane_without_session_routes_fails_each_message_visibly(tmp_path):
    """세션 저장소 없는 control plane 에는 세션 라우트가 없다 — 채널 토큰의 401 (ACC_001) 로
    메시지마다 영구 실패한다: ERROR 와 실패 계수, 규칙대로 실패 안내. pending 으로 쌓이지 않는다."""
    run_store = SqliteRunStore(path=str(tmp_path / "runs.db"))
    app = create_app(run_store, token="op", channel_token=CHANNEL_TOKEN)
    control = ControlClient("http://cp", CHANNEL_TOKEN, transport=httpx.ASGITransport(app=app))
    store, adapter, metrics = ChannelStore(tmp_path / "channels.db"), FakeAdapter(), Metrics()
    gateway = Gateway(manifest(), adapter, store, control, metrics, sleep=no_sleep,
                      poll_sleep=no_sleep)  # fmt: skip
    inbound = message(1)
    assert await store.record("ops", inbound)
    try:
        with capture_logs() as logs:
            await gateway.handle(inbound)
        assert await store.pending("ops") == []
    finally:
        await control.aclose()
        await store.close()
        run_store.close()

    assert [m.text for m in adapter.sent] == [FAILURE_NOTICE.format(code=" (ACC_001)")]
    labels = {"platform": "telegram", "direction": "inbound", "status": "failed"}
    assert metrics.registry.get_sample_value("aaestro_channel_messages_total", labels) == 1
    (failure,) = [e for e in logs if e["event"] == "channel message failed"]
    assert (failure["error_code"], failure["http_status"]) == (ErrorCode.ACC_001, "401")


class Aging(Flaky):
    """메시지 보내기를 거절할 때마다 ``on_refuse`` 를 부른다 — 재시도 사이에 시간이 흐른 것."""

    def __init__(self, inner: httpx.AsyncBaseTransport, on_refuse: Callable[[], None]) -> None:
        super().__init__(inner)
        self.on_refuse = on_refuse

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if self.refuse and request.method == "POST" and request.url.path.endswith("/messages"):
            self.on_refuse()
        return await super().handle_async_request(request)


async def test_requeued_message_crossing_the_cap_during_retries_is_not_posted(stack):
    """큐에 넣을 때는 상한 전이던 재처리 메시지가 재시도 중에 상한을 넘기면 보내지 않고 닫는다."""
    s = stack()
    base = datetime.now(UTC)
    clock = [base]
    s.store.clock = lambda: clock[0]
    assert await s.store.record("ops", message(1))
    clock[0] = base + timedelta(minutes=59)  # 기동의 재처리가 큐에 넣는 시점 — 상한 전

    def later() -> None:
        clock[0] = base + timedelta(minutes=61)

    await s.control.aclose()
    s.transport = Aging(s.transport.inner, later)
    s.transport.refuse = 1
    s.control = ControlClient("http://cp", CHANNEL_TOKEN, transport=s.transport)

    await run_until(s, lambda: inbound_count(s, "failed") == 1)

    assert s.transport.posts == 1  # 거절된 첫 시도뿐 — 상한을 넘긴 뒤 다시 보내지 않았다
    assert s.runtime.inputs == []
    assert s.user_turns() == []
    assert await s.store.pending("ops") == []


async def test_requeued_unmapped_message_past_the_cap_opens_no_session(stack):
    """매핑 · 기록이 없는 재처리 메시지가 큐에서 기다리다 상한을 넘기면 세션을 만들지 않는다."""
    s = stack()
    base = datetime.now(UTC)
    clock = [base]
    s.store.clock = lambda: clock[0]
    assert await s.store.record("ops", message(1))
    clock[0] = base + timedelta(minutes=59)
    gateway = s.gateway()
    await gateway.retry_pending()  # 상한 전이라 큐에 넣는다
    clock[0] = base + timedelta(minutes=61)  # 작업자를 기다리는 사이 넘겼다

    await gateway.handle(gateway._queue.get_nowait())

    assert s.session_store.list() == []
    assert s.transport.posts == 0
    assert inbound_count(s, "failed") == 1
    assert await s.store.pending("ops") == []


async def ignored_after_a_lost_answer(
    s: Stack, monkeypatch, *, long_ago: bool = False, how: str = "lost"
) -> None:
    """``c1:2`` 를 큐에 세운 뒤 pending 으로 남기고, 그 턴의 제출을 영구 실패시킨다.

    ``lost`` 는 답을 모두 잃었다 (턴 감시 없음), ``watched`` 는 턴 감시를 건 뒤 닫기에 실패했다.
    """
    s.runtime.gate.clear()
    await s.deliver(message(1))  # 진행 중 run
    if long_ago:
        received_long_ago(s)
    assert await s.store.record("ops", message(2))
    now(s)
    if how == "lost":
        s.transport.lose = 3
        await s.gateway().handle(message(2))
    else:
        real_mark_done = s.store.mark_done

        async def crashed(channel: str, delivery_key: str) -> bool:
            raise AaestroError(category=ErrorCategory.STORAGE, code=ErrorCode.STOR_003,
                               message="x", retryable=True)  # fmt: skip

        monkeypatch.setattr(s.store, "mark_done", crashed)
        await s.gateway().handle(message(2))
        monkeypatch.setattr(s.store, "mark_done", real_mark_done)
        assert len(await s.store.watched_turns("ops")) == 1
    assert [m.delivery_key for m in await s.store.pending("ops")] == ["c1:2"]

    async def refused(*_args: Any, **_kwargs: Any) -> Any:
        raise AaestroError(category=ErrorCategory.VALIDATION, code=ErrorCode.VAL_002, message="x")

    monkeypatch.setattr(s.sessions.runs, "submit", refused)
    s.runtime.gate.set()
    await settle(s.sessions)  # m1 의 run 이 끝나며 m2 를 낸다 — 영구 실패라 턴은 ignored
    assert [t.state for _, t in ((None, t) for t in s.session_store.turns(
        await s.store.session_for("ops", "c1")) if t.role == "user")][-1] == "ignored"  # fmt: skip


@pytest.mark.parametrize("how", ["lost", "watched"])
async def test_replayed_message_whose_queued_submission_failed_gets_the_failure_notice(
    stack, monkeypatch, how
):
    """응답을 잃은 사이 큐잉된 제출이 영구 실패하면 재전송이 ignored 를 받는다 — 감시가 같은 턴에
    보내는 것과 같은 실패 안내를 보내고 실패로 센다 (followup 이 ignore 가 아닌 바인딩)."""
    s = stack()
    await ignored_after_a_lost_answer(s, monkeypatch, how=how)

    await s.gateway().handle(message(2))
    await s.gateway().poll_runs()  # 턴 감시가 있으면 같은 ignored 턴을 본다 — 안내는 한 번
    await s.gateway().poll_runs()

    notices = [m for m in s.adapter.sent if m.text == FAILURE_NOTICE.format(code="")]
    assert [m.reply_to for m in notices] == ["2"]
    assert inbound_count(s, "failed") == 1
    assert await s.store.pending("ops") == []


@pytest.mark.parametrize("how", ["lost", "watched"])
async def test_stale_message_whose_queued_submission_failed_gets_the_failure_notice(
    stack, monkeypatch, how
):
    """상한 확인도 같다 — ignored 로 끝난 user 턴은 접수가 아니라 실패다. 안내는 한 번."""
    s = stack()
    await ignored_after_a_lost_answer(s, monkeypatch, long_ago=True, how=how)
    notice = FAILURE_NOTICE.format(code="")

    await run_until(s, lambda: inbound_count(s, "failed") == 1 and notice in sent(s))
    await s.gateway().poll_runs()
    await s.gateway().poll_runs()

    assert sent(s).count(notice) == 1
    assert inbound_count(s, "completed") == 1  # m1 만
    assert await s.store.pending("ops") == []


async def failed_while_its_answer_was_lost(s: Stack, monkeypatch, *, long_ago: bool) -> None:
    """``c1:1`` 의 제출이 영구 실패하고 (ignored · submission) 답을 잃어 pending 으로 남는다."""

    async def refused(*_args: Any, **_kwargs: Any) -> Any:
        raise AaestroError(category=ErrorCategory.VALIDATION, code=ErrorCode.VAL_002, message="x")

    monkeypatch.setattr(s.sessions.runs, "submit", refused)
    if long_ago:
        received_long_ago(s)
    assert await s.store.record("ops", message(1))
    now(s)
    s.transport.lose = 3
    await s.gateway().handle(message(1))
    assert [m.delivery_key for m in await s.store.pending("ops")] == ["c1:1"]
    sid = await s.store.session_for("ops", "c1")
    assert [t.ignored_by for t in s.session_store.turns(sid)] == [IgnoreCause.SUBMISSION]


@pytest.mark.parametrize("path", ["replay", "stale"])
async def test_followup_ignore_binding_still_reports_a_failed_submission(stack, monkeypatch, path):
    """followup: ignore 바인딩도 run 이 되지 못한 제출은 실패다 — 턴의 ``ignored_by`` 가 가른다.
    안내는 한 번, 실패로 센다."""
    s = stack(channel=manifest(followup="ignore"))
    await failed_while_its_answer_was_lost(s, monkeypatch, long_ago=path == "stale")
    notice = FAILURE_NOTICE.format(code="")

    if path == "replay":
        await s.gateway().handle(message(1))
    else:
        await run_until(s, lambda: inbound_count(s, "failed") == 1 and notice in sent(s))
    await s.gateway().poll_runs()

    assert [m.reply_to for m in s.adapter.sent if m.text == notice] == ["1"]
    assert inbound_count(s, "failed") == 1
    assert await s.store.pending("ops") == []


async def test_stale_message_ignored_as_a_followup_closes_without_a_notice(stack):
    """의도된 무시 (run 이 도는 동안의 followup: ignore) 는 상한 확인에서도 실패가 아니다."""
    s = stack(channel=manifest(followup="ignore"))
    s.runtime.gate.clear()
    await s.deliver(message(1))
    received_long_ago(s)
    assert await s.store.record("ops", message(2))
    now(s)
    s.transport.lose = 3
    await s.gateway().handle(message(2))
    sid = await s.store.session_for("ops", "c1")
    assert s.session_store.turns(sid)[-1].ignored_by == IgnoreCause.FOLLOWUP
    s.runtime.gate.set()
    await settle(s.sessions)

    await run_until(s, lambda: inbound_count(s, "completed") == 2)

    assert FAILURE_NOTICE.format(code="") not in sent(s)
    assert inbound_count(s, "failed") == 0
    assert await s.store.pending("ops") == []


async def test_watched_turn_ignored_as_a_followup_closes_without_a_notice(stack):
    """감시하는 턴이 의도된 무시로 끝나면 run_failed 를 선언한 바인딩에도 안내하지 않는다."""
    s = stack()
    await s.deliver(message(1))
    await settle(s.sessions)
    sid = await s.store.session_for("ops", "c1")
    turn, _ = s.session_store.append_turn(
        sid, TurnRole.USER, "x", state=TurnState.IGNORED, ignored_by=IgnoreCause.FOLLOWUP
    )
    await s.store.watch_turn("ops", sid, turn.seq, "c1", False, "9")

    await s.gateway().poll_runs()

    assert FAILURE_NOTICE.format(code="") not in sent(s)
    assert await s.store.watched_turns("ops") == []


async def lost_in_first_session_then_moved(s: Stack, how: str, *, long_ago: bool = False) -> str:
    """``c1:1`` 이 세션 A 에 들어갔지만 답을 잃고 (pending), ``c1:2`` 가 매핑을 B 로 옮긴다."""
    if long_ago:
        received_long_ago(s)
    assert await s.store.record("ops", message(1))
    now(s)
    s.transport.lose = 3
    await s.gateway().handle(message(1))
    await settle(s.sessions)
    first = await s.store.session_for("ops", "c1")
    assert first is not None
    if how == "closed":
        await s.sessions.close_session(first)  # 운영자가 닫았다 — 다음 메시지가 새 세션을 연다
    else:
        (record,) = s.session_store.list()  # 조용해진 세션 — 다음 메시지가 이어받은 세션으로 간다
        s.clock.now = record.last_activity + IDLE_CLOSE_S + 1
    await s.deliver(message(2))
    await settle(s.sessions)
    assert await s.store.session_for("ops", "c1") not in (None, first)
    return first


@pytest.mark.parametrize("how", ["closed", "carried"])
async def test_resent_message_goes_to_the_session_it_was_first_sent_to(stack, how):
    """재전송은 처음 보낸 세션으로 간다 — 다른 메시지가 매핑을 옮겨도 두 번째 run 이 없다."""
    s = stack(channel=manifest(idle_close_s=IDLE_CLOSE_S))
    await lost_in_first_session_then_moved(s, how)

    await s.gateway().handle(message(1))
    await settle(s.sessions)

    assert [i["message"] for i in s.runtime.inputs] == ["m1", "m2"]
    assert sorted(text for _, text in s.user_turns()) == ["m1", "m2"]
    assert await s.store.pending("ops") == []


@pytest.mark.parametrize("how", ["closed", "carried"])
async def test_stale_message_is_found_in_the_session_it_was_first_sent_to(stack, how):
    """상한 확인도 처음 보낸 세션을 본다 — 매핑이 옮겨졌어도 접수된 메시지를 실패로 닫지 않는다."""
    s = stack(channel=manifest(idle_close_s=IDLE_CLOSE_S))
    await lost_in_first_session_then_moved(s, how, long_ago=True)

    await run_until(s, lambda: inbound_count(s, "completed") == 2)

    assert inbound_count(s, "failed") == 0
    assert [i["message"] for i in s.runtime.inputs] == ["m1", "m2"]
    assert await s.store.pending("ops") == []


async def sent_to_a_session_closed_before_it_arrived(s: Stack) -> str:
    """``c1:2`` 를 세션 A 로 보내려 했지만 닿지 않았고 (pending), 그 뒤 A 가 이어받는 세션 없이
    닫혔다."""
    await s.deliver(message(1))
    await settle(s.sessions)
    first = await s.store.session_for("ops", "c1")
    assert first is not None
    s.transport.refuse = 3
    await s.deliver(message(2))
    assert await s.store.delivery_session("ops", "c1:2") == first
    await s.sessions.close_session(first)
    return first


async def test_resend_to_a_closed_session_without_successor_opens_one_new_session(stack):
    """``GRAPH_006`` 은 control plane 이 사슬 전체에서 ``message_id`` 를 찾지 못한 뒤의 답이다 —
    접수된 적이 없으니 재전송도 새 세션을 한 번 열어 보낸다. 새 세션은 보내기 전에 inbox 행에
    기록한다."""
    s = stack()
    first = await sent_to_a_session_closed_before_it_arrived(s)

    await s.gateway().handle(message(2))
    await settle(s.sessions)

    sessions = [r.session_id for r in s.session_store.list()]
    assert len(sessions) == 2
    fresh = next(sid for sid in sessions if sid != first)
    assert await s.store.delivery_session("ops", "c1:2") == fresh
    assert await s.store.session_for("ops", "c1") == fresh
    assert [i["message"] for i in s.runtime.inputs] == ["m1", "m2"]
    assert await s.store.pending("ops") == []


async def test_resend_replaces_the_session_once_even_if_the_new_one_is_closed_too(
    stack, monkeypatch
):
    """한 번의 처리에서 갈아 끼우기는 한 번이다 — 새 세션도 ``GRAPH_006`` 이면 또 열지 않는다."""
    s = stack()
    await sent_to_a_session_closed_before_it_arrived(s)
    real_create = s.control.create_session

    async def created_then_closed(target: dict[str, Any]) -> dict[str, Any]:
        created = await real_create(target)
        await s.sessions.close_session(created["session_id"])
        return created

    monkeypatch.setattr(s.control, "create_session", created_then_closed)
    await s.gateway().handle(message(2))
    await settle(s.sessions)

    assert len(s.session_store.list()) == 2
    assert [i["message"] for i in s.runtime.inputs] == ["m1"]
    assert inbound_count(s, "failed") == 1
    assert await s.store.pending("ops") == []


def contended(s: Stack, monkeypatch) -> None:
    """control plane 의 carry 경합이 재시도 상한을 넘게 한다 — 보내기마다 retryable GRAPH_006."""

    async def carried(_old: Any) -> bool:
        return True

    monkeypatch.setattr(s.sessions, "_quiet", lambda _s: True)
    monkeypatch.setattr(s.sessions, "_carry", carried)


@pytest.mark.parametrize("send", ["first", "resend"])
async def test_carry_contention_graph_006_opens_no_new_session(stack, monkeypatch, send):
    """소진 GRAPH_006 (retryable) 은 접수 없음의 증명이 아니다 — 새 세션을 열지 않고 pending."""
    s = stack()
    await s.deliver(message(1))
    await settle(s.sessions)
    first = await s.store.session_for("ops", "c1")
    if send == "resend":
        assert await s.store.record("ops", message(2))
        await s.store.set_delivery_session("ops", "c1:2", first)
    contended(s, monkeypatch)

    if send == "first":
        await s.deliver(message(2))
    else:
        await s.gateway().handle(message(2))

    assert [r.session_id for r in s.session_store.list()] == [first]
    assert [m.delivery_key for m in await s.store.pending("ops")] == ["c1:2"]
    assert inbound_count(s, "failed") == 0
    assert [i["message"] for i in s.runtime.inputs] == ["m1"]


async def test_run_level_graph_006_on_an_open_session_opens_no_new_session(stack, monkeypatch):
    """열린 세션에서 제출이 낸 run 의 GRAPH_006 은 세션 닫힘이 아니다 — 같은 메시지를 새 세션에
    보내지 않고 영구 실패로 닫는다."""
    s = stack()
    await s.deliver(message(1))
    await settle(s.sessions)
    first = await s.store.session_for("ops", "c1")

    async def conflict(*_args: Any, **_kwargs: Any) -> Any:
        raise AaestroError(category=ErrorCategory.GRAPH, code=ErrorCode.GRAPH_006,
                           message="x", details={"run_id": "r", "status": "running"})  # fmt: skip

    monkeypatch.setattr(s.sessions.runs, "submit", conflict)
    await s.deliver(message(2))

    assert [r.session_id for r in s.session_store.list()] == [first]
    assert inbound_count(s, "failed") == 1
    assert await s.store.pending("ops") == []


async def test_resend_to_a_session_answered_401_opens_no_new_session(stack):
    """기록한 세션의 401 은 지워진 세션과 토큰 오설정을 가르지 못한다 — 재전송은 pending."""
    s = stack()
    await s.deliver(message(1))
    await settle(s.sessions)
    assert await s.store.record("ops", message(2))
    await s.store.set_delivery_session("ops", "c1:2", UNKNOWN_SESSION)

    await s.gateway().handle(message(2))

    assert len(s.session_store.list()) == 1
    assert [m.delivery_key for m in await s.store.pending("ops")] == ["c1:2"]
    assert [i["message"] for i in s.runtime.inputs] == ["m1"]


UNKNOWN_SESSION = "01manzzzzzzzzzzzzzzzzzzzzz"
"""control plane 에 없는 세션 — 채널 토큰에 401 (지워진 세션과 같은 답)."""


async def stale_refused(s: Stack, n: int) -> None:
    """``c1:<n>`` 을 오래된 pending 으로 두고 그 기록 세션을 모르는 세션으로 — 조회는 401."""
    received_long_ago(s)
    assert await s.store.record("ops", message(n))
    now(s)
    await s.store.set_delivery_session("ops", f"c1:{n}", UNKNOWN_SESSION)


async def test_stale_message_answered_401_closes_when_another_stale_check_authenticated(stack):
    """같은 주기에 다른 상한 확인 조회가 인증되면 401 은 세션 없음이다 — 실패로 닫고 안내 한 번."""
    s = stack()
    s.runtime.gate.clear()
    await s.deliver(message(1))  # 진행 중 run — c1:2 가 큐에 선다
    received_long_ago(s)
    assert await s.store.record("ops", message(2))
    now(s)
    s.transport.lose = 3
    await s.gateway().handle(message(2))  # 접수됐지만 답을 잃었다 — 상한에서 조회가 성공한다
    await stale_refused(s, 3)
    gateway = s.gateway()

    await gateway.retry_pending()

    assert inbound_count(s, "failed") == 1
    assert sent(s).count(FAILURE_NOTICE.format(code=" (TO_001)")) == 1
    assert await s.store.pending("ops") == []
    s.runtime.gate.set()
    await settle(s.sessions)


def auth_check_fails(s: Stack, monkeypatch, calls: list[str] | None = None) -> None:
    """인증 확인이 timeout 으로 실패한다 — 토큰을 증명하지 못한다."""

    async def slow() -> None:
        if calls is not None:
            calls.append("auth")
        raise AaestroError(category=ErrorCategory.TIMEOUT, code=ErrorCode.NET_002,
                           message="slow", retryable=True)  # fmt: skip

    monkeypatch.setattr(s.control, "check_auth", slow)


async def test_stale_message_answered_401_closes_when_the_watch_poll_authenticated(
    stack, monkeypatch
):
    """주기의 근거는 같은 감시 루프 회차의 ``poll_runs`` 확인도 된다 — 그 끝에서 닫는다."""
    s = stack()
    s.runtime.gate.clear()
    await s.deliver(message(1))  # 감시하는 run — poll 이 인증된 답을 받는다
    await stale_refused(s, 2)
    auth_check_fails(s, monkeypatch)  # 재처리 끝의 인증 확인으로는 닫히지 않게
    gateway = s.gateway()

    await gateway.retry_pending()
    assert [m.delivery_key for m in await s.store.pending("ops")] == ["c1:2"]
    await gateway.poll_runs()

    assert inbound_count(s, "failed") == 1
    assert await s.store.pending("ops") == []
    s.runtime.gate.set()
    await settle(s.sessions)


async def test_stale_message_answered_401_alone_closes_after_the_auth_check(stack):
    """다른 조회가 없어도 인증 확인이 토큰을 증명하면 세션 없음이다 — 실패로 닫고 안내 한 번."""
    s = stack()
    await stale_refused(s, 1)
    gateway = s.gateway()

    await gateway.retry_pending()
    await gateway.retry_pending()
    await gateway.poll_runs()

    assert await s.store.pending("ops") == []
    assert inbound_count(s, "failed") == 1
    assert sent(s) == [FAILURE_NOTICE.format(code=" (TO_001)")]


async def test_stale_message_answered_401_alone_is_not_closed_when_the_auth_check_fails(
    stack, monkeypatch
):
    """인증 확인이 실패하면 (401 · timeout · 모양) 근거가 없다 — 닫지 않고 다음 주기에 다시 본다.
    한 주기에 확인은 한 번이다 (재처리와 이어지는 poll 이 각각)."""
    s = stack()
    await stale_refused(s, 1)
    calls: list[str] = []
    auth_check_fails(s, monkeypatch, calls)
    gateway = s.gateway()

    await gateway.retry_pending()
    await gateway.poll_runs()

    assert [m.delivery_key for m in await s.store.pending("ops")] == ["c1:1"]
    assert inbound_count(s, "failed") == 0
    assert sent(s) == []
    assert calls == ["auth", "auth"]


async def test_stale_401_close_whose_marking_fails_notifies_once_on_the_next_cycle(
    stack, monkeypatch
):
    """닫기 (``mark_done``) 가 실패하면 안내하지 않는다 — 다음 주기가 닫고 한 번만 알린다."""
    s = stack()
    await stale_refused(s, 1)
    closing_fails_once(s, monkeypatch)
    gateway = s.gateway()

    await gateway.retry_pending()
    assert sent(s) == []
    assert [m.delivery_key for m in await s.store.pending("ops")] == ["c1:1"]
    await gateway.retry_pending()
    await gateway.retry_pending()

    assert sent(s) == [FAILURE_NOTICE.format(code=" (TO_001)")]
    assert inbound_count(s, "failed") == 1
    assert await s.store.pending("ops") == []


async def test_wrong_channel_token_closes_no_stale_message(stack):
    """토큰이 틀리면 모든 조회가 401 이다 — 근거가 없어 접수된 메시지도 모르는 세션의 메시지도
    닫지 않는다."""
    s = stack()
    s.runtime.gate.clear()
    await s.deliver(message(1))
    received_long_ago(s)
    assert await s.store.record("ops", message(2))
    now(s)
    s.transport.lose = 3
    await s.gateway().handle(message(2))
    await stale_refused(s, 3)
    wrong = ControlClient("http://cp", "wrong-token", transport=s.transport)
    gateway = Gateway(
        s.channel, s.adapter, s.store, wrong, s.metrics, sleep=no_sleep, poll_sleep=no_sleep
    )
    try:
        await gateway.retry_pending()
        await gateway.poll_runs()
    finally:
        await wrong.aclose()

    assert sorted(m.delivery_key for m in await s.store.pending("ops")) == ["c1:2", "c1:3"]
    assert inbound_count(s, "failed") == 0
    s.runtime.gate.set()
    await settle(s.sessions)


async def test_resend_to_the_first_session_finds_the_turn_its_own_carry_over_made(stack):
    """첫 보내기가 조용한 세션을 넘겨 이어받은 세션에 턴을 만들고 답을 잃었어도, 기록한 (옛)
    세션으로 다시 보내면 control plane 이 사슬을 따라가 같은 ``message_id`` 턴으로 답한다."""
    s = stack(channel=manifest(idle_close_s=IDLE_CLOSE_S))
    await s.deliver(message(1))
    await settle(s.sessions)
    first = await s.store.session_for("ops", "c1")
    (record,) = s.session_store.list()
    s.clock.now = record.last_activity + IDLE_CLOSE_S + 1
    s.transport.lose = 3
    await s.deliver(message(2))  # 보내기가 세션을 넘겼고 답은 모두 잃었다 — 매핑은 옛 세션 그대로
    await settle(s.sessions)
    assert first is not None and await s.store.session_for("ops", "c1") == first

    await s.gateway().handle(message(2))
    await settle(s.sessions)

    assert [i["message"] for i in s.runtime.inputs] == ["m1", "m2"]
    assert [(sid == carry_id(first), text) for sid, text in s.user_turns()] == [
        (False, "m1"), (True, "m2"),
    ]  # fmt: skip
    assert await s.store.pending("ops") == []


# --- #1215: 이어받은 세션 사슬을 따라가는 상한 확인 ------------------------------------------


def quiet(s: Stack) -> None:
    """대화가 지금 매핑한 세션이 조용해지게 — 다음 보내기가 이어받은 세션으로 간다."""
    s.clock.now = max(r.last_activity for r in s.session_store.list()) + IDLE_CLOSE_S + 1


async def carried_hops_away(
    s: Stack, hops: int, before_last: Callable[[], None] | None = None
) -> tuple[str, str]:
    """마지막 메시지의 턴이 첫 세션에서 ``hops`` 번 이어받은 세션에 있고 답은 잃었다. inbox 의 기록
    세션은 첫 세션이고 받은 지 상한이 지났다. (마지막 메시지 키, 턴이 있는 세션) 을 돌려준다."""
    await s.deliver(message(1))
    await settle(s.sessions)
    first = await s.store.session_for("ops", "c1")
    assert first is not None
    for n in range(2, hops + 1):  # 매핑을 다음 세션으로 옮기는 메시지
        quiet(s)
        await s.deliver(message(n))
        await settle(s.sessions)
    last = hops + 1
    quiet(s)
    if before_last is not None:
        before_last()
    received_long_ago(s)
    assert await s.store.record("ops", message(last))
    now(s)
    s.transport.lose = 3
    await s.gateway().handle(message(last))
    await settle(s.sessions)
    key = f"c1:{last}"
    await s.store.set_delivery_session("ops", key, first)
    landed = first
    for _ in range(hops):
        landed = carry_id(landed)
    assert [text for sid, text in s.user_turns() if sid == landed] == [f"m{last}"]
    return key, landed


@pytest.mark.parametrize("hops", [1, 2], ids=["a-b", "a-b-c"])
async def test_stale_message_found_down_the_carry_chain_is_watched_not_failed(stack, hops):
    s = stack(channel=manifest(idle_close_s=IDLE_CLOSE_S))
    key, landed = await carried_hops_away(s, hops)
    (turn,) = [t for t in s.session_store.turns(landed) if t.role == "user"]

    await s.gateway().retry_pending()

    assert not inbound_count(s, "failed")
    assert key not in {m.delivery_key for m in await s.store.pending("ops")}
    watched = {w.run_id for w in await s.store.watched("ops")}
    turns = {(w.session_id, w.seq) for w in await s.store.watched_turns("ops")}
    assert turn.run_id in watched or (landed, turn.seq) in turns
    assert sent(s) == []


async def test_carry_chain_is_not_followed_past_its_cap(stack, monkeypatch):
    s = stack(channel=manifest(idle_close_s=IDLE_CLOSE_S))
    key, _ = await carried_hops_away(s, 2)
    monkeypatch.setattr("aaestro.channels.gateway.CARRY_CHAIN_MAX", 1)
    looked: list[str] = []
    real = s.control.get_session

    async def counted(session_id: str) -> dict[str, Any]:
        looked.append(session_id)
        return await real(session_id)

    monkeypatch.setattr(s.control, "get_session", counted)

    await s.gateway().retry_pending()

    assert len(looked) == 2  # 처음 보낸 세션 + 이어받은 세션 하나
    assert key not in {m.delivery_key for m in await s.store.pending("ops")}
    assert inbound_count(s, "failed") == 1


async def test_carry_chain_ends_at_a_successor_answering_401_and_closes_as_failed(
    stack, monkeypatch
):
    """뒤 세션의 401 은 사라진 세션이다 (앞 조회가 토큰을 증명했다) — 사슬을 끝내고 실패로
    닫는다."""
    s = stack(channel=manifest(idle_close_s=IDLE_CLOSE_S))
    key, landed = await carried_hops_away(s, 1)
    real = s.control.get_session

    async def gone_after_first(session_id: str) -> dict[str, Any]:
        if session_id == landed:
            raise AaestroError(category=ErrorCategory.FORBIDDEN, code=ErrorCode.ACC_001,
                               message="refused", details={"http_status": "401"})  # fmt: skip
        return await real(session_id)

    monkeypatch.setattr(s.control, "get_session", gone_after_first)

    await s.gateway().retry_pending()

    assert key not in {m.delivery_key for m in await s.store.pending("ops")}
    assert inbound_count(s, "failed") == 1
    assert sent(s) == [FAILURE_NOTICE.format(code=" (TO_001)")]


async def test_failed_submission_found_down_the_carry_chain_checks_the_carried_session_watch(
    stack, monkeypatch
):
    """이어받은 세션에서 찾은 제출 실패 턴은 그 세션 id 로 감시를 확인하고 안내를 한 번 보낸다."""
    s = stack(channel=manifest(idle_close_s=IDLE_CLOSE_S))

    async def refused(*_args: Any, **_kwargs: Any) -> Any:
        raise AaestroError(category=ErrorCategory.VALIDATION, code=ErrorCode.VAL_002, message="x")

    key, landed = await carried_hops_away(
        s, 1, lambda: monkeypatch.setattr(s.sessions.runs, "submit", refused)
    )
    (turn,) = [t for t in s.session_store.turns(landed) if t.role == "user"]
    assert turn.ignored_by == IgnoreCause.SUBMISSION
    asked: list[tuple[str, str, int]] = []
    real = s.store.turn_watched

    async def spied(channel: str, session_id: str, seq: int) -> bool:
        asked.append((channel, session_id, seq))
        return await real(channel, session_id, seq)

    monkeypatch.setattr(s.store, "turn_watched", spied)

    await s.gateway().retry_pending()

    assert asked == [("ops", landed, turn.seq)]
    assert key not in {m.delivery_key for m in await s.store.pending("ops")}
    assert sent(s) == [FAILURE_NOTICE.format(code="")]


async def test_carry_chain_lookup_failure_leaves_the_message_pending(stack, monkeypatch):
    """뒤 세션 조회가 401 이 아닌 이유로 실패하면 확인 실패다 — 닫지 않고 다음 주기에 다시 본다."""
    s = stack(channel=manifest(idle_close_s=IDLE_CLOSE_S))
    key, landed = await carried_hops_away(s, 1)
    real = s.control.get_session

    async def down_after_first(session_id: str) -> dict[str, Any]:
        if session_id == landed:
            raise AaestroError(category=ErrorCategory.NETWORK, code=ErrorCode.NET_001,
                               message="down", retryable=True)  # fmt: skip
        return await real(session_id)

    monkeypatch.setattr(s.control, "get_session", down_after_first)

    await s.gateway().retry_pending()

    assert key in {m.delivery_key for m in await s.store.pending("ops")}
    assert not inbound_count(s, "failed")


# --- PR #1210 재리뷰: 관문을 건너뛴 상한 확인 · 닫기 실패 뒤의 중복 안내 ------------------------


def stranger(n: int, *, chat: str = "c1", user: str = "u9") -> InboundMessage:
    return dataclasses.replace(message(n, chat=chat), user=user)


@pytest.mark.parametrize(
    "inbound",
    [stranger(1), stranger(1, chat="c9", user="u1")],
    ids=["outside-allow-list", "no-binding"],
)
async def test_stale_message_the_gates_refuse_is_denied_without_a_notice(stack, inbound):
    """기록은 관문보다 먼저다 — 처리되지 못한 채 상한을 넘긴 메시지 (재시작 사이 · 닫기 실패) 도
    `_dispatch` 와 같은 관문을 지나 denied 로 닫힌다. 실패 안내도 실패 계수도 없다."""
    s = stack()
    received_long_ago(s)
    assert await s.store.record("ops", inbound)
    now(s)

    with capture_logs() as logs:
        await s.gateway().retry_pending()

    assert sent(s) == []
    assert inbound_count(s, "denied") == 1
    assert inbound_count(s, "failed") == 0
    assert await s.store.pending("ops") == []
    if inbound.user == "u9":
        assert any(e.get("error_code") == ErrorCode.CHAN_001 for e in logs)


def closing_fails_once(s: Stack, monkeypatch) -> None:
    """다음 닫기 (``mark_done``) 하나를 실패시킨다 — 메시지는 pending 으로 남아 다시 처리된다."""
    real = s.store.mark_done
    failed: list[str] = []

    async def flaky(channel: str, delivery_key: str) -> bool:
        if not failed:
            failed.append(delivery_key)
            raise AaestroError(category=ErrorCategory.STORAGE, code=ErrorCode.STOR_003,
                               message="x", retryable=True)  # fmt: skip
        return await real(channel, delivery_key)

    monkeypatch.setattr(s.store, "mark_done", flaky)


async def test_not_deployed_notice_is_not_sent_twice_when_closing_fails_first(stack, monkeypatch):
    """안내는 닫은 뒤다 — 닫기가 실패하면 보내지 않고, 다시 처리한 쪽이 한 번 알린다 (다시 보내면
    control plane 이 run 없이 끝난 턴으로 답해 그 턴의 감시가 실패 안내를 보낸다)."""
    s = stack(direct=UndeployedDirect())
    closing_fails_once(s, monkeypatch)
    assert await s.store.record("ops", message(1, chat="dm"))

    await s.gateway().handle(message(1, chat="dm"))
    assert sent(s) == []
    await s.gateway().handle(message(1, chat="dm"))
    await s.gateway().poll_runs()
    await s.gateway().poll_runs()

    assert len(sent(s)) == 1
    assert sent(s)[0] in (NOT_DEPLOYED_NOTICE, FAILURE_NOTICE.format(code=""))
    assert await s.store.pending("ops") == []


async def test_permanent_failure_notice_is_sent_once_when_closing_fails_first(stack, monkeypatch):
    """영구 제출 실패의 안내는 닫은 뒤다 — 다시 처리하면 ignored 턴을 감시가 알린다 (한 번)."""
    s = stack()

    async def refused(*_args: Any, **_kwargs: Any) -> Any:
        raise AaestroError(category=ErrorCategory.VALIDATION, code=ErrorCode.VAL_002, message="x")

    monkeypatch.setattr(s.sessions.runs, "submit", refused)
    closing_fails_once(s, monkeypatch)
    assert await s.store.record("ops", message(1))

    await s.gateway().handle(message(1))
    await s.gateway().handle(message(1))
    await s.gateway().poll_runs()
    await s.gateway().poll_runs()

    assert len([t for t in sent(s) if t.startswith("The request could not be completed")]) == 1
    assert await s.store.pending("ops") == []


async def test_steer_notice_is_sent_once_when_closing_fails_first(stack, monkeypatch):
    runtime = SteeringRuntime()
    s = stack(runtime=runtime, channel=manifest(followup="steer"))
    runtime.gate.clear()
    await s.deliver(message(1))
    closing_fails_once(s, monkeypatch)
    assert await s.store.record("ops", message(2))

    await s.gateway().handle(message(2))
    await s.gateway().handle(message(2))
    runtime.gate.set()
    await settle(s.sessions)

    assert sent(s).count(STEER_ACCEPTED_NOTICE) == 1


async def test_failed_submission_found_by_a_resend_is_notified_once_by_its_watch(
    stack, monkeypatch
):
    """감시 없이 찾은 제출 실패는 턴 감시를 만들고 감시가 알린다 — 다시 찾아도 안내는 한 번."""
    s = stack()
    await failed_while_its_answer_was_lost(s, monkeypatch, long_ago=False)
    closing_fails_once(s, monkeypatch)

    await s.gateway().handle(message(1))
    await s.gateway().handle(message(1))
    await s.gateway().poll_runs()
    await s.gateway().poll_runs()

    assert sent(s).count(FAILURE_NOTICE.format(code="")) == 1
    assert inbound_count(s, "failed") == 1
    assert await s.store.pending("ops") == []
