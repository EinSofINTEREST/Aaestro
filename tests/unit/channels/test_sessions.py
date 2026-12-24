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
from aaestro.orchestrator.sessions import InMemorySessionStore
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
