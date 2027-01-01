"""Channel gateway — receive / record / hand to a session over a fake adapter and a mock plane.

#366 · #1166. 세션 멱등 (같은 ``message_id`` · 이어받은 세션) 을 실제 control plane 으로
지나는 시나리오는 ``test_sessions.py`` 에 있다 — 여기의 mock 은 세션별 ``message_id`` 만 흉내 낸다.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
import re
import sqlite3
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from structlog.testing import capture_logs

from aaestro.channels.control_client import ControlClient
from aaestro.channels.gateway import (
    MAX_REPLY_CHARS,
    PENDING_MAX_AGE_S,
    PENDING_RETRY_INTERVAL_S,
    STEER_ACCEPTED_NOTICE,
    STEER_UNAVAILABLE_NOTICE,
    TRUNCATED_MARK,
    Gateway,
    channel_message_id,
)
from aaestro.channels.platforms.base import InboundMessage, OutboundMessage
from aaestro.channels.platforms.fake import FakeAdapter
from aaestro.channels.store import ChannelStore
from aaestro.core.channel import ChannelManifest
from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.observability.metrics import Metrics
from tests.fixtures.waiting import spin, until

# 문서에 적은 고정 문구 계약 — gateway 상수를 import 하지 않고 리터럴로 고정한다
NOT_DEPLOYED_NOTICE = "The target of this channel is not deployed right now."
FAILURE_TEXT = "The request could not be completed."
TOKEN = "channel-token-secret"  # noqa: S105 — 테스트 값
MESSAGES = re.compile(r"/v1/sessions/([^/]+)/messages")
SESSION = re.compile(r"/v1/sessions/([^/]+)")


def manifest(
    *, deployment: str | None = None, followup: str | None = None, deliver: list[str] | None = None
) -> ChannelManifest:
    graph_target: dict[str, object] = {"graph": "triage", "input_key": "query"}
    if deployment is not None:
        graph_target["deployment"] = deployment
    graph_binding: dict[str, object] = {"match": {"chat": "c1"}, "target": graph_target}
    if followup is not None:
        graph_binding["followup"] = followup
    if deliver is not None:
        graph_binding["deliver"] = deliver
    return ChannelManifest.model_validate(
        {
            "apiVersion": "aaestro/v1",
            "kind": "Channel",
            "metadata": {"name": "ops", "version": "0.1.0"},
            "spec": {
                "platform": "telegram",
                "secrets": {"bot": "OPS_BOT_TOKEN"},
                "bindings": [
                    graph_binding,
                    {
                        "match": {"direct": True},
                        "target": {"agent": "helper", "input_key": "question",
                                   "reply_key": "answer"},
                    },
                ],
                "users": {"allow": ["u1"]},
            },
        }
    )  # fmt: skip


def message(
    key: str = "c1:1", *, chat: str = "c1", user: str = "u1", direct: bool = False,
    text: str = "hello there", session: str | None = None,
) -> InboundMessage:  # fmt: skip
    return InboundMessage(
        platform="telegram",
        delivery_key=key,
        session_key=session if session is not None else chat,
        chat=chat,
        user=user,
        is_direct=direct,
        text=text,
        reply_to=key.split(":")[-1],
    )


def problem(status: int, code: ErrorCode, category: ErrorCategory) -> httpx.Response:
    error = AaestroError(category=category, code=code, message="refused")
    return httpx.Response(status, json={"error": error.payload().model_dump(mode="json")})


class ControlPlane:
    """Mock control plane — the session routes and the auth check, recorded requests, scripted
    answers.

    세션마다 같은 ``message_id`` 는 같은 턴으로 답한다 (멱등). graph 세션의 run id 는 그 메시지의
    ``message_id`` 다 — run 감시 테스트가 run id 를 미리 안다. agent 세션의 턴은 곧바로 done 이고
    ``output`` 의 ``reply_key`` 값이 있으면 답 턴이 붙는다 (``None`` 이면 답 없음 = 실패).
    """

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.creates: list[httpx.Response] = []
        self.posts: list[httpx.Response] = []
        self.result = "submitted"
        self.output: dict[str, object] | None = {"answer": "the answer"}
        self.sessions: dict[str, dict[str, Any]] = {}
        self.post_gate: asyncio.Event | None = None
        self.lose_replies = 0
        self.session_down = False
        # 인증 확인 (#1215) — 기본은 토큰 거절이라 401 하나로는 아무것도 닫히지 않는다
        self.auth = httpx.Response(401, json={"detail": "unauthorized"})

    def paths(self, method: str, path: str) -> list[httpx.Request]:
        return [r for r in self.requests if r.method == method and r.url.path == path]

    def created(self) -> list[httpx.Request]:
        return self.paths("POST", "/v1/sessions")

    def posted(self) -> list[httpx.Request]:
        return [r for r in self.requests if r.method == "POST" and MESSAGES.fullmatch(r.url.path)]

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if request.method == "POST" and path == "/v1/sessions":
            if self.creates:
                return self.creates.pop(0)
            sid = f"s-{len(self.sessions) + 1}"
            target = json.loads(request.content)["target"]
            self.sessions[sid] = {"target": target, "turns": []}
            return httpx.Response(201, json={"session_id": sid, "target": target})
        if request.method == "POST" and (found := MESSAGES.fullmatch(path)):
            if self.post_gate is not None:
                await self.post_gate.wait()
            if self.posts:
                return self.posts.pop(0)
            answer = self._post(found.group(1), json.loads(request.content))
            if self.lose_replies:
                self.lose_replies -= 1
                raise httpx.ReadTimeout("reply lost", request=request)
            return answer
        if request.method == "GET" and (found := SESSION.fullmatch(path)):
            if self.session_down:
                return httpx.Response(503, text="down")
            sid = found.group(1)
            return httpx.Response(200, json={"session_id": sid, **self.sessions[sid]})
        if request.method == "GET" and path == "/v1/auth":
            return self.auth
        return httpx.Response(404, json={"detail": "Not Found"})

    def _post(self, sid: str, body: dict[str, Any]) -> httpx.Response:
        session = self.sessions[sid]
        turns: list[dict[str, Any]] = session["turns"]
        agent = "agent" in session["target"]
        mine = next((t for t in turns if t.get("message_id") == body["message_id"]), None)
        if mine is None:
            seq = len(turns) + 1
            run_id = f"direct-{seq}" if agent else body["message_id"]
            state = "done" if agent else "submitted"
            mine = {"seq": seq, "role": "user", "text": body["text"], "run_id": run_id,
                    "message_id": body["message_id"], "state": state}  # fmt: skip
            turns.append(mine)
            reply = None if self.output is None else self.output.get("answer")
            if agent and reply is not None:
                text = reply if isinstance(reply, str) else json.dumps(reply, ensure_ascii=False)
                turns.append({"seq": seq + 1, "role": "assistant", "text": text,
                              "run_id": run_id, "state": "done",
                              "message_id": f"reply:{run_id}"})  # fmt: skip
        run = mine["run_id"] if self.result in ("submitted", "steered") else None
        return httpx.Response(
            202,
            json={"session_id": sid, "seq": mine["seq"], "result": self.result, "run_id": run},
        )


async def no_sleep(_: float) -> None:
    return None


async def next_poll(_: float) -> None:
    # 실제로 기다리지 않되 다른 태스크에 차례를 넘긴다
    await asyncio.sleep(0)


async def drained(store: ChannelStore) -> None:
    """저장소의 pending 이 빌 때까지 — 조건이 async 라 ``until`` 대신."""
    for _ in range(1000):
        if not await store.pending("ops"):
            return
        await asyncio.sleep(0.005)
    raise AssertionError("pending messages did not drain")


@pytest.fixture
async def store(tmp_path):
    store = ChannelStore(tmp_path / "channels.db")
    yield store
    await store.close()


@pytest.fixture
async def plane():
    return ControlPlane()


@pytest.fixture
async def control(plane):
    client = ControlClient("http://control", TOKEN, transport=httpx.MockTransport(plane))
    yield client
    await client.aclose()


@pytest.fixture
def metrics():
    return Metrics()


def count(metrics: Metrics, direction: str, status: str) -> float:
    labels = {"platform": "telegram", "direction": direction, "status": status}
    value = metrics.registry.get_sample_value("aaestro_channel_messages_total", labels)
    assert value is not None, "label combination is not exposed"
    return value


@contextlib.asynccontextmanager
async def running(gateway: Gateway):
    task = asyncio.create_task(gateway.run())
    try:
        yield task
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


def inbox_has(store: ChannelStore, key: str) -> bool:
    conn = sqlite3.connect(store.path)
    try:
        row = conn.execute(
            "SELECT 1 FROM inbox WHERE channel = ? AND delivery_key = ?", ("ops", key)
        ).fetchone()
    finally:
        conn.close()
    return row is not None


class ClosingFails(FakeAdapter):
    async def close(self) -> None:
        await super().close()
        raise RuntimeError("socket already gone")


def gateway_for(adapter, store, control, metrics, channel=None) -> Gateway:
    return Gateway(
        channel or manifest(), adapter, store, control, metrics,
        sleep=no_sleep, poll_sleep=next_poll,
    )  # fmt: skip


def dm(key: str = "dm:7", **kw: Any) -> InboundMessage:
    return message(key, chat="dm", direct=True, **kw)


# --- 흐름 -----------------------------------------------------------------------------------


async def test_run_graph_binding_opens_a_session_and_posts_with_the_channel_token(
    store, plane, control, metrics
):
    adapter = FakeAdapter([message()])

    async with running(gateway_for(adapter, store, control, metrics)):
        await until(lambda: count(metrics, "inbound", "completed") == 1)

    (create,) = plane.created()
    assert json.loads(create.content) == {"target": {"graph": "triage", "input_key": "query"}}
    (post,) = plane.posted()
    assert post.url.path == "/v1/sessions/s-1/messages"
    message_id = channel_message_id("ops", "c1:1")
    assert json.loads(post.content) == {
        "text": "hello there", "message_id": message_id, "followup": "new_run",
        "by": "channel:ops:u1",
    }  # fmt: skip
    assert message_id.startswith("ch-") and len(message_id) == 35
    assert all(r.headers["authorization"] == f"Bearer {TOKEN}" for r in plane.requests)
    assert await store.session_for("ops", "c1") == "s-1"
    assert await store.pending("ops") == []


async def test_run_fixed_deployment_and_followup_go_into_the_session(
    store, plane, control, metrics
):
    adapter = FakeAdapter([message()])
    channel = manifest(deployment="dep-fixed", followup="steer")

    async with running(gateway_for(adapter, store, control, metrics, channel)):
        await until(lambda: count(metrics, "inbound", "completed") == 1)

    (create,) = plane.created()
    assert json.loads(create.content)["target"]["deployment"] == "dep-fixed"
    assert json.loads(plane.posted()[0].content)["followup"] == "steer"


async def test_run_direct_message_gets_the_agent_answer_from_the_session_turn(
    store, plane, control, metrics
):
    adapter = FakeAdapter([dm()])

    async with running(gateway_for(adapter, store, control, metrics)):
        await until(lambda: len(adapter.sent) == 1)
        # 답은 턴 감시가, 계수는 handle 이 닫기 (mark_done) 뒤에 올린다 — 순서가 없다
        await until(lambda: count(metrics, "inbound", "completed") == 1)

    (create,) = plane.created()
    assert json.loads(create.content)["target"] == {
        "agent": "helper", "input_key": "question", "reply_key": "answer"
    }  # fmt: skip
    assert adapter.sent == [OutboundMessage(chat="dm", reply_to="7", text="the answer")]
    assert plane.paths("GET", "/v1/sessions/s-1")


async def test_run_agent_answer_is_sent_once_across_polls_and_restart(
    store, plane, control, metrics
):
    adapter = FakeAdapter([dm()])
    async with running(gateway_for(adapter, store, control, metrics)):
        await until(lambda: len(adapter.sent) == 1)

    await gateway_for(adapter, store, control, metrics).poll_runs()
    await gateway_for(adapter, ChannelStore(store.path), control, metrics).poll_runs()

    assert len(adapter.sent) == 1


async def test_run_non_string_reply_is_json_and_capped(store, plane, control, metrics):
    plane.output = {"answer": {"items": ["가" * MAX_REPLY_CHARS]}}
    adapter = FakeAdapter([dm()])

    async with running(gateway_for(adapter, store, control, metrics)):
        await until(lambda: len(adapter.sent) == 1)

    text = adapter.sent[0].text
    assert len(text) == MAX_REPLY_CHARS
    assert text.startswith('{"items": ["가')
    assert text.endswith(TRUNCATED_MARK)


@pytest.mark.parametrize(("extra", "marked"), [(0, False), (1, True)])
async def test_run_direct_reply_marks_truncation_only_over_the_cap(
    store, plane, control, metrics, extra, marked
):
    plane.output = {"answer": "x" * (MAX_REPLY_CHARS + extra)}
    adapter = FakeAdapter([dm("dm:8")])

    async with running(gateway_for(adapter, store, control, metrics)):
        await until(lambda: len(adapter.sent) == 1)

    text = adapter.sent[0].text
    cap = MAX_REPLY_CHARS - len(TRUNCATED_MARK) if marked else MAX_REPLY_CHARS
    assert text == "x" * cap + (TRUNCATED_MARK if marked else "")


async def test_run_direct_reply_is_cut_to_the_platform_limit_with_mark(
    store, plane, control, metrics
):
    limit = 100
    plane.output = {"answer": "x" * (limit + 1)}
    adapter = FakeAdapter([dm("dm:9")], max_chars=limit)

    async with running(gateway_for(adapter, store, control, metrics)):
        await until(lambda: len(adapter.sent) == 1)

    assert adapter.sent[0].text == "x" * (limit - len(TRUNCATED_MARK)) + TRUNCATED_MARK


async def test_run_agent_turn_without_an_answer_sends_the_failure_notice(
    store, plane, control, metrics
):
    """답 턴 없이 끝난 턴 — 실패와 빈 답을 가르지 못해 실패로 알린다. 출력은 싣지 않는다."""
    plane.output = None
    adapter = FakeAdapter([dm()])

    async with running(gateway_for(adapter, store, control, metrics)):
        await until(lambda: len(adapter.sent) == 1)
        await until(lambda: count(metrics, "inbound", "completed") == 1)

    assert adapter.sent == [OutboundMessage(chat="dm", reply_to="7", text=FAILURE_TEXT)]


async def test_run_agent_binding_without_reply_key_watches_nothing(store, plane, control, metrics):
    channel = ChannelManifest.model_validate(
        {**manifest().model_dump(by_alias=True, exclude_none=True)}
        | {"spec": {**manifest().spec.model_dump(exclude_none=True), "bindings": [
            {"match": {"direct": True}, "target": {"agent": "helper", "input_key": "q"}}]}}
    )  # fmt: skip
    adapter = FakeAdapter([dm()])

    async with running(gateway_for(adapter, store, control, metrics, channel)):
        await until(lambda: count(metrics, "inbound", "completed") == 1)
        await spin(20)

    assert await store.watched_turns("ops") == []
    assert adapter.sent == []


@pytest.mark.parametrize(
    ("result", "sent"),
    [
        ("steered", [STEER_ACCEPTED_NOTICE]),
        ("steer_unavailable", [STEER_UNAVAILABLE_NOTICE]),
        ("ignored", []),
        ("queued", []),
        ("submitted", []),
    ],
)
async def test_run_message_result_decides_the_notice(store, plane, control, metrics, result, sent):
    plane.result = result
    adapter = FakeAdapter([message()])

    async with running(gateway_for(adapter, store, control, metrics)):
        await until(lambda: count(metrics, "inbound", "completed") == 1)
        await spin(20)

    assert [m.text for m in adapter.sent] == sent
    assert all(m.reply_to == "1" for m in adapter.sent)


async def test_run_two_messages_of_one_chat_go_in_order_into_one_session(
    store, plane, control, metrics
):
    adapter = FakeAdapter([message("c1:1", text="first"), message("c1:2", text="second")])
    gateway = gateway_for(adapter, store, control, metrics)

    async with running(gateway):
        await until(lambda: count(metrics, "inbound", "completed") == 2)

    # 같은 대화는 받은 순서로 직렬화된다 — 세션은 하나만 열리고 빈 세션이 남지 않는다
    assert len(plane.created()) == 1
    assert [json.loads(r.content)["text"] for r in plane.posted()] == ["first", "second"]
    assert gateway._order == {}  # 쓰이지 않게 된 잠금은 치운다


async def test_run_different_session_keys_get_different_sessions(store, plane, control, metrics):
    adapter = FakeAdapter([message("c1:1", session="c1:t1"), message("c1:2", session="c1:t2")])

    async with running(gateway_for(adapter, store, control, metrics)):
        await until(lambda: count(metrics, "inbound", "completed") == 2)

    assert len(plane.created()) == 2
    assert {await store.session_for("ops", k) for k in ("c1:t1", "c1:t2")} == {"s-1", "s-2"}


# --- 거절 · 재처리 ----------------------------------------------------------------------------


async def test_run_user_outside_allow_list_is_denied_without_any_request(
    store, plane, control, metrics
):
    adapter = FakeAdapter([message(user="u9", text="secret words")])
    with capture_logs() as logs:
        gateway = gateway_for(adapter, store, control, metrics)
        async with running(gateway):
            await until(lambda: count(metrics, "inbound", "denied") == 1)

    assert plane.requests == []
    assert adapter.sent == []
    assert await store.pending("ops") == []
    (warning,) = [e for e in logs if e.get("error_code") == ErrorCode.CHAN_001]
    assert warning["log_level"] == "warning"
    assert warning["platform_user"] == "u9"
    assert "secret words" not in repr(logs)


async def test_run_chat_without_binding_is_denied(store, plane, control, metrics):
    adapter = FakeAdapter([message("c9:1", chat="c9")])

    async with running(gateway_for(adapter, store, control, metrics)):
        await until(lambda: count(metrics, "inbound", "denied") == 1)

    assert plane.requests == []
    assert adapter.sent == []
    assert await store.pending("ops") == []


async def test_run_redelivered_message_posts_once(store, plane, control, metrics):
    adapter = FakeAdapter([message(), message()])

    async with running(gateway_for(adapter, store, control, metrics)):
        # 두 번째 receive 가 첫 메시지를, 세 번째 receive 가 재전달을 확인한다
        await until(lambda: len(adapter.confirmed) == 2)
        await until(lambda: count(metrics, "inbound", "completed") == 1)
        await spin(20)

    assert len(plane.posted()) == 1
    assert adapter.confirmed == ["c1:1", "c1:1"]


async def test_run_restart_replays_pending_message_with_the_same_message_id(
    store, plane, control, metrics
):
    await store.record("ops", message())
    adapter = FakeAdapter()

    async with running(gateway_for(adapter, store, control, metrics)):
        await until(lambda: count(metrics, "inbound", "completed") == 1)

    (post,) = plane.posted()
    assert json.loads(post.content)["message_id"] == channel_message_id("ops", "c1:1")
    assert await store.pending("ops") == []


async def test_run_restart_replayed_button_press_is_dropped_not_posted(
    store, plane, control, metrics
):
    # 눌림을 기록한 뒤 done 전에 죽은 게이트웨이 — 재시작이 눌림을 빈 글의 메시지로 보면 안 된다
    await store.record("ops", dataclasses.replace(message(), text="", button="approve"))
    adapter = FakeAdapter()

    async with running(gateway_for(adapter, store, control, metrics)):
        await until(lambda: count(metrics, "inbound", "denied") == 1)

    assert plane.requests == []
    assert adapter.sent == []
    assert await store.pending("ops") == []


async def test_run_post_retries_unavailable_control_plane(store, plane, control, metrics):
    plane.posts = [httpx.Response(503, text="busy"), httpx.Response(503, text="busy")]
    adapter = FakeAdapter([message()])

    async with running(gateway_for(adapter, store, control, metrics)):
        await until(lambda: count(metrics, "inbound", "completed") == 1)

    assert len(plane.posted()) == 3
    assert len({json.loads(r.content)["message_id"] for r in plane.posted()}) == 1


async def test_run_create_retries_unavailable_control_plane(store, plane, control, metrics):
    plane.creates = [httpx.Response(503, text="busy")]
    adapter = FakeAdapter([message()])

    async with running(gateway_for(adapter, store, control, metrics)):
        await until(lambda: count(metrics, "inbound", "completed") == 1)

    assert len(plane.created()) == 2


async def test_run_post_retries_exhausted_leaves_message_pending_without_notice(
    store, plane, control, metrics
):
    """재시도를 다 썼어도 접수됐을 수 있다 — 실패로 닫지 않고 재시작이 같은 message_id 로 보낸다."""
    plane.posts = [httpx.Response(503, text="busy") for _ in range(3)]
    adapter = FakeAdapter([dm()])

    with capture_logs() as logs:
        gateway = gateway_for(adapter, store, control, metrics)
        async with running(gateway):
            await until(lambda: len(plane.posted()) == 3)
            await spin(20)

    assert [m.delivery_key for m in await store.pending("ops")] == ["dm:7"]
    assert adapter.sent == []
    assert count(metrics, "inbound", "failed") == 0
    (left,) = [
        e for e in logs if e["event"] == "channel message not confirmed, message left pending"
    ]
    assert left["error_code"] == ErrorCode.NET_001


async def test_run_retryable_problem_of_any_category_is_retried_with_the_same_message_id(
    store, plane, control, metrics
):
    busy = AaestroError(category=ErrorCategory.STORAGE, code=ErrorCode.STOR_003, message="busy",
                        retryable=True)  # fmt: skip
    plane.posts = [httpx.Response(503, json={"error": busy.payload().model_dump(mode="json")})]
    adapter = FakeAdapter([message()])

    async with running(gateway_for(adapter, store, control, metrics)):
        await until(lambda: count(metrics, "inbound", "completed") == 1)

    assert len({json.loads(r.content)["message_id"] for r in plane.posted()}) == 1
    assert len(plane.posted()) == 2


async def test_run_post_answer_lost_after_acceptance_is_replayed_into_the_same_turn(
    store, plane, control, metrics
):
    plane.lose_replies = 3  # 접수는 되고 응답만 timeout 으로 잃는다
    adapter = FakeAdapter([message()])

    async with running(gateway_for(adapter, store, control, metrics)):
        await until(lambda: len(plane.posted()) == 3)
        await spin(20)
    assert [m.delivery_key for m in await store.pending("ops")] == ["c1:1"]

    restarted = gateway_for(FakeAdapter(), store, control, metrics)
    for pending in await store.pending("ops"):
        await restarted.handle(pending)

    assert await store.pending("ops") == []
    assert len(plane.sessions["s-1"]["turns"]) == 1


async def test_run_retry_warning_carries_channel_fields(store, plane, control, metrics):
    plane.posts = [httpx.Response(503, text="busy")]
    adapter = FakeAdapter([message()])

    with capture_logs() as logs:
        gateway = gateway_for(adapter, store, control, metrics)
        async with running(gateway):
            await until(lambda: count(metrics, "inbound", "completed") == 1)

    (retry,) = [e for e in logs if "attempt" in e]
    assert (retry["channel"], retry["platform"]) == ("ops", "telegram")


async def test_run_agent_post_failure_sends_notice_with_known_code_without_the_text(
    store, plane, control, metrics
):
    plane.posts = [_leaky(problem(400, ErrorCode.VAL_002, ErrorCategory.VALIDATION))]
    adapter = FakeAdapter([dm(text="private words")])

    async with running(gateway_for(adapter, store, control, metrics)):
        await until(lambda: count(metrics, "inbound", "failed") == 1)

    (notice,) = adapter.sent
    assert notice.text == "The request could not be completed (VAL_002)."
    assert LEAK not in notice.text and "private words" not in notice.text
    assert (notice.chat, notice.reply_to) == ("dm", "7")
    assert count(metrics, "outbound", "completed") == 1


async def test_run_unexpected_error_sends_internal_notice_to_an_agent_chat(
    store, plane, control, metrics
):
    async def broken(*args, **kwargs):
        raise KeyError("boom")

    control.create_session = broken  # type: ignore[method-assign]
    adapter = FakeAdapter([dm()])

    async with running(gateway_for(adapter, store, control, metrics)):
        await until(lambda: count(metrics, "inbound", "failed") == 1)

    assert [m.text for m in adapter.sent] == ["The request could not be completed (INTERNAL_001)."]


async def test_run_graph_post_failure_sends_no_notice(store, plane, control, metrics):
    plane.posts = [problem(400, ErrorCode.VAL_002, ErrorCategory.VALIDATION)]
    adapter = FakeAdapter([message()])

    async with running(gateway_for(adapter, store, control, metrics)):
        await until(lambda: count(metrics, "inbound", "failed") == 1)

    assert adapter.sent == []


async def test_run_graph_post_failure_notifies_a_binding_that_declares_run_failed(
    store, plane, control, metrics
):
    plane.posts = [problem(400, ErrorCode.VAL_002, ErrorCategory.VALIDATION)]
    adapter = FakeAdapter([message()])
    channel = manifest(deliver=["run_failed"])

    async with running(gateway_for(adapter, store, control, metrics, channel)):
        await until(lambda: count(metrics, "inbound", "failed") == 1)

    assert [m.text for m in adapter.sent] == ["The request could not be completed (VAL_002)."]


async def test_run_failed_notice_send_failure_keeps_running(store, plane, control, metrics):
    plane.creates = [problem(400, ErrorCode.VAL_002, ErrorCategory.VALIDATION)]
    adapter = FakeAdapter([dm()])
    adapter.fail_send = RuntimeError("platform down")

    async with running(gateway_for(adapter, store, control, metrics)) as task:
        await until(lambda: count(metrics, "inbound", "failed") == 1)
        assert count(metrics, "outbound", "failed") == 1
        assert await store.pending("ops") == []
        adapter.fail_send = None
        adapter.push(dm("dm:8"))
        await until(lambda: count(metrics, "inbound", "completed") == 1)
        assert not task.done()


async def test_run_rejected_channel_token_logs_acc_001_with_http_status(
    store, plane, control, metrics
):
    plane.creates = [httpx.Response(401, json={"detail": "unauthorized"})]
    adapter = FakeAdapter([message()])

    with capture_logs() as logs:
        gateway = gateway_for(adapter, store, control, metrics)
        async with running(gateway):
            await until(lambda: count(metrics, "inbound", "failed") == 1)

    (failure,) = [e for e in logs if e["event"] == "channel message failed"]
    assert failure["error_code"] == ErrorCode.ACC_001
    assert failure["http_status"] == "401"
    assert len(plane.created()) == 1


LEAK = "LEAK-MARKER"


@pytest.mark.parametrize(
    ("route", "response", "direct", "code"),
    [
        ("creates", problem(404, ErrorCode.NF_001, ErrorCategory.NOT_FOUND), False, "NF_001"),
        ("creates", problem(409, ErrorCode.RT_010, ErrorCategory.RUNTIME), False, "RT_010"),
        ("creates", problem(404, ErrorCode.NF_001, ErrorCategory.NOT_FOUND), True, "NF_001"),
        # agent 세션의 제출은 메시지 접수 안에서 돈다 — 그때 배포가 사라졌으면 그 오류다
        ("posts", problem(404, ErrorCode.NF_001, ErrorCategory.NOT_FOUND), True, "NF_001"),
    ],
)
async def test_run_target_not_deployed_notifies_once_without_leaking(
    store, plane, control, metrics, route, response, direct, code
):
    # 표식은 control plane 응답의 message 에 넣는다 — 사용자 · 로그 어디에도 나오면 안 된다
    getattr(plane, route).append(_leaky(response))
    adapter = FakeAdapter([dm() if direct else message()])

    with capture_logs() as logs:
        async with running(gateway_for(adapter, store, control, metrics)):
            await until(lambda: count(metrics, "inbound", "failed") == 1)
            await until(lambda: count(metrics, "outbound", "completed") == 1)

    assert [m.text for m in adapter.sent] == [NOT_DEPLOYED_NOTICE]
    warns = [e for e in logs if e["event"] == "channel target is not deployed"]
    assert len(warns) == 1
    assert warns[0]["error_code"] == code
    assert warns[0]["target_kind"] == ("agent" if direct else "graph")
    assert not [e for e in logs if e["event"] == "channel message failed"]
    assert LEAK not in repr(logs) + repr(adapter.sent)
    assert await store.pending("ops") == []


def _leaky(response: httpx.Response) -> httpx.Response:
    body = json.loads(response.content)
    body["error"]["message"] = LEAK
    body["error"]["details"] = {"x": LEAK}
    return httpx.Response(response.status_code, json=body)


# --- 저장 실패 --------------------------------------------------------------------------------


class FailingStore(ChannelStore):
    """지정한 메서드만 일시 실패하는 저장소 — 호출 순서도 ``events`` 에 남긴다."""

    def __init__(self, path, fail: str, events: list[str] | None = None) -> None:
        super().__init__(path)
        self.fail = fail
        self.events = events if events is not None else []

    def _maybe_fail(self, name: str) -> None:
        self.events.append(name)
        if self.fail == name:
            raise AaestroError(
                category=ErrorCategory.STORAGE, code=ErrorCode.STOR_003, message="x", retryable=True
            )

    async def claim_session(self, channel, session_key, session_id):
        self._maybe_fail("claim_session")
        return await super().claim_session(channel, session_key, session_id)

    async def session_for(self, channel, session_key):
        self._maybe_fail("session_for")
        return await super().session_for(channel, session_key)

    async def mark_done(self, channel, delivery_key):
        self._maybe_fail("mark_done")
        return await super().mark_done(channel, delivery_key)

    async def run_delivery(self, channel, run_id):
        self._maybe_fail("run_delivery")
        return await super().run_delivery(channel, run_id)

    async def gate_notice(self, channel, gate_id):
        self._maybe_fail("gate_notice")
        return await super().gate_notice(channel, gate_id)

    async def rating_prompt(self, channel, chat, message_id):
        self._maybe_fail("rating_prompt")
        return await super().rating_prompt(channel, chat, message_id)

    async def add_rating_prompt(self, channel, chat, message_id, prompt):
        self._maybe_fail("add_rating_prompt")
        await super().add_rating_prompt(channel, chat, message_id, prompt)


@pytest.mark.parametrize("fail", ["session_for", "claim_session"])
async def test_run_session_map_failure_leaves_message_pending_without_posting(
    tmp_path, plane, control, metrics, fail
):
    broken = FailingStore(tmp_path / "c.db", fail)
    await broken.record("ops", message())

    await gateway_for(FakeAdapter(), broken, control, metrics).handle(message())

    assert plane.posted() == []
    assert [m.delivery_key for m in await broken.pending("ops")] == ["c1:1"]
    await broken.close()


async def test_handle_counts_once_when_mark_done_fails_and_a_later_handling_closes(
    tmp_path, plane, control, metrics
):
    """mark_done 이 실패한 처리는 세지 않는다 — 남은 pending 을 뒤에 닫는 처리가 한 번 센다."""
    broken = FailingStore(tmp_path / "c.db", "mark_done")
    await broken.record("ops", message())
    gateway = gateway_for(FakeAdapter(), broken, control, metrics)

    await gateway.handle(message())
    assert count(metrics, "inbound", "completed") == 0
    assert [m.delivery_key for m in await broken.pending("ops")] == ["c1:1"]

    broken.fail = ""
    await gateway.handle(message())

    assert count(metrics, "inbound", "completed") == 1
    assert await broken.pending("ops") == []
    await broken.close()


async def test_run_record_failure_stops_without_acknowledging(store, plane, control, metrics):
    await store.pending("ops")  # 연결과 스키마를 연다
    assert store._conn is not None
    store._conn.execute(
        "CREATE TRIGGER refuse BEFORE INSERT ON inbox BEGIN SELECT RAISE(ABORT, 'full'); END"
    )
    adapter = FakeAdapter([message("c1:1"), message("c1:2")])

    with pytest.raises(AaestroError) as caught:
        await gateway_for(adapter, store, control, metrics).run()

    assert caught.value.code == ErrorCode.STOR_003
    assert isinstance(caught.value.__cause__, sqlite3.Error)
    assert adapter.closed
    # 기록하지 못한 메시지를 확인하면 유실된다 — 다음 receive 를 부르지 않았다
    assert adapter.confirmed == []
    assert plane.requests == []


async def test_run_acknowledges_only_after_record(store, plane, control, metrics):
    adapter = FakeAdapter([message("c1:1"), message("c1:2")])
    seen: list[bool] = []
    original = adapter.receive

    async def receive() -> InboundMessage:
        if adapter._unconfirmed is not None:
            # 확인되기 직전에 그 메시지의 행이 inbox 에 있어야 한다 (status 와 무관)
            seen.append(inbox_has(store, adapter._unconfirmed))
        return await original()

    adapter.receive = receive  # type: ignore[method-assign]
    async with running(gateway_for(adapter, store, control, metrics)):
        await until(lambda: len(adapter.confirmed) == 2)

    assert seen and all(seen)


async def test_run_slow_post_does_not_block_receive(store, plane, control, metrics):
    plane.post_gate = asyncio.Event()
    adapter = FakeAdapter([dm(), message("c1:2")])

    async with running(gateway_for(adapter, store, control, metrics)):
        # 앞 메시지의 전달이 막힌 채로 다음 메시지가 받아지고 세션이 열린다
        await until(lambda: len(plane.posted()) == 2)
        assert adapter.sent == []
        plane.post_gate.set()
        await until(lambda: count(metrics, "inbound", "completed") == 2)
        await until(lambda: len(adapter.sent) == 1)


async def test_run_cancel_during_inflight_handle_leaves_message_pending(
    store, plane, control, metrics
):
    plane.post_gate = asyncio.Event()
    adapter = FakeAdapter([dm()])
    task = asyncio.create_task(gateway_for(adapter, store, control, metrics).run())
    await until(lambda: len(plane.posted()) == 1)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert adapter.closed
    # 재시작이 같은 message_id 로 다시 보낸다 — control plane 이 같은 턴으로 답한다
    assert [m.delivery_key for m in await store.pending("ops")] == ["dm:7"]


async def test_run_cancel_propagates_and_closes_adapter(store, control, metrics):
    adapter = FakeAdapter()
    task = asyncio.create_task(gateway_for(adapter, store, control, metrics).run())
    await until(lambda: adapter.connected)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert adapter.closed


async def test_run_failed_reply_counts_outbound_failed_and_keeps_running(
    store, plane, control, metrics
):
    adapter = FakeAdapter([dm()])
    adapter.fail_send = RuntimeError("platform down")

    async with running(gateway_for(adapter, store, control, metrics)) as task:
        await until(lambda: count(metrics, "outbound", "failed") == 1)
        await until(lambda: count(metrics, "inbound", "completed") == 1)
        adapter.fail_send = None
        adapter.push(dm("dm:8"))
        await until(lambda: count(metrics, "outbound", "completed") == 1)
        assert not task.done()


async def test_run_unencodable_text_fails_before_any_request(store, plane, control, metrics):
    adapter = FakeAdapter([dm(text="bad \ud800")])

    async with running(gateway_for(adapter, store, control, metrics)):
        await until(lambda: count(metrics, "inbound", "failed") == 1)

    assert plane.requests == []
    assert await store.pending("ops") == []


async def test_gateway_exposes_every_label_combination_at_zero(store, control, metrics):
    gateway_for(FakeAdapter(), store, control, metrics)

    for direction, status in [("inbound", "completed"), ("inbound", "denied"),
                              ("inbound", "failed"), ("outbound", "completed"),
                              ("outbound", "failed")]:  # fmt: skip
        assert count(metrics, direction, status) == 0


def test_channel_message_id_is_deterministic_and_channel_scoped():
    assert channel_message_id("ops", "c1:1") == channel_message_id("ops", "c1:1")
    assert channel_message_id("ops", "c1:1") != channel_message_id("dev", "c1:1")
    assert channel_message_id("ops", "c1:1") != channel_message_id("ops", "c1:2")


async def test_run_close_failure_does_not_mask_cancellation(store, control, metrics):
    adapter = ClosingFails()
    task = asyncio.create_task(gateway_for(adapter, store, control, metrics).run())
    await until(lambda: adapter.connected)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert adapter.closed


async def test_run_close_failure_does_not_mask_record_failure(store, control, metrics):
    await store.pending("ops")
    assert store._conn is not None
    store._conn.execute(
        "CREATE TRIGGER refuse BEFORE INSERT ON inbox BEGIN SELECT RAISE(ABORT, 'full'); END"
    )
    adapter = ClosingFails([message()])

    with pytest.raises(AaestroError) as caught:
        await gateway_for(adapter, store, control, metrics).run()

    assert caught.value.code == ErrorCode.STOR_003


async def test_run_allow_list_is_checked_before_binding_match(store, plane, control, metrics):
    adapter = FakeAdapter([message("c9:1", chat="c9", user="u9")])

    with capture_logs() as logs:
        gateway = gateway_for(adapter, store, control, metrics)
        async with running(gateway):
            await until(lambda: count(metrics, "inbound", "denied") == 1)

    events = [e["event"] for e in logs]
    assert "channel message from a user outside the allow list" in events
    assert "channel message matches no binding" not in events


async def test_run_logs_carry_no_message_text(store, plane, control, metrics):
    adapter = FakeAdapter([message(text="private words")])

    with capture_logs() as logs:
        async with running(gateway_for(adapter, store, control, metrics)):
            await until(lambda: count(metrics, "inbound", "completed") == 1)

    (passed,) = [e for e in logs if e["event"] == "channel message passed to the session"]
    assert (passed["result"], passed["text_chars"], passed["session_id"]) == (
        "submitted",
        13,
        "s-1",
    )
    assert "private words" not in repr(logs)


# --- 실행 중 pending 재처리 (#1166 R1) ----------------------------------------------------------


T0 = datetime(2026, 1, 1, tzinfo=UTC)


def ticking(adapter, store, control, metrics, now: list[float], channel=None) -> Gateway:
    """poll 대기가 단조 시계를 넘기는 게이트웨이 — 재처리 주기가 실제 대기 없이 돈다.

    저장소 시계 (받은 시각) 도 같은 ``now`` 를 따른다.
    """

    async def advance(seconds: float) -> None:
        now[0] += seconds
        await asyncio.sleep(0)

    store.clock = lambda: T0 + timedelta(seconds=now[0])

    return Gateway(
        channel or manifest(), adapter, store, control, metrics,
        sleep=no_sleep, poll_sleep=advance, clock=lambda: now[0],
    )  # fmt: skip


async def test_retry_pending_does_not_queue_a_message_twice_while_it_is_handled(
    store, plane, control, metrics
):
    plane.post_gate = asyncio.Event()
    now = [0.0]
    adapter = FakeAdapter([message()])

    gw = ticking(adapter, store, control, metrics, now)
    async with running(gw):
        await until(lambda: len(plane.posted()) == 1)
        # 보내기가 막힌 채 재처리 주기가 여러 번 돈다 — 그 메시지는 아직 pending 이다
        await until(lambda: now[0] > 5 * PENDING_RETRY_INTERVAL_S)
        plane.post_gate.set()
        await until(lambda: count(metrics, "inbound", "completed") == 1)
        await spin(1000)

    assert len(plane.posted()) == 1
    assert count(metrics, "inbound", "completed") == 1


@pytest.mark.parametrize(
    ("channel", "direct", "sent"),
    [
        (manifest(), False, []),
        (manifest(deliver=["run_failed"]), False, ["The request could not be completed (TO_001)."]),
        (manifest(), True, ["The request could not be completed (TO_001)."]),
    ],
    ids=["graph-without-run_failed", "graph-with-run_failed", "agent"],
)
@pytest.mark.parametrize("mapped", [True, False], ids=["mapped", "unmapped"])
async def test_retry_pending_closes_a_message_without_a_turn_past_the_cap_since_received(
    store, plane, control, metrics, channel, direct, sent, mapped
):
    """받은 뒤 상한이 지나도 pending 이고 세션에 턴이 없으면 다시 보내지 않고 실패로 닫는다.

    매핑이 없으면 (세션을 만들지 못했다) 세션을 묻지 않는다.
    """
    busy = [httpx.Response(503, text="busy") for _ in range(1000)]
    if mapped:
        plane.posts = busy
    else:
        plane.creates = busy
    now = [0.0]
    adapter = FakeAdapter([dm() if direct else message()])

    with capture_logs() as logs:
        async with running(ticking(adapter, store, control, metrics, now, channel)):
            await until(lambda: count(metrics, "inbound", "failed") == 1)
            closed_at = now[0]
            posts = len(plane.posted())
            await spin(200)
            assert len(plane.posted()) == posts  # 닫은 뒤에는 다시 보내지 않는다

    assert PENDING_MAX_AGE_S < closed_at <= PENDING_MAX_AGE_S + 2 * PENDING_RETRY_INTERVAL_S
    assert posts > 3 if mapped else len(plane.created()) > 3  # 상한 전에는 계속 다시 보낸다
    assert len(plane.paths("GET", "/v1/sessions/s-1")) == (1 if mapped else 0)
    assert await store.pending("ops") == []
    (error,) = [e for e in logs if e["event"] == "channel message pending too long, closed"]
    assert (error["log_level"], error["error_code"]) == ("error", ErrorCode.TO_001)
    assert [m.text for m in adapter.sent] == sent


async def test_retry_pending_watches_a_message_past_the_cap_whose_turn_exists(
    store, plane, control, metrics
):
    """응답을 잃어 pending 이지만 control plane 이 턴을 가진 메시지 — 닫지 않고 감시를 건다.

    결과는 원래 대화로 가고 run 은 한 번, 실패 안내 · 실패 계수는 없다.
    """
    plane.lose_replies = 10**6
    now = [0.0]
    adapter = FakeAdapter([dm()])

    with capture_logs() as logs:
        async with running(ticking(adapter, store, control, metrics, now)):
            await until(lambda: [m.text for m in adapter.sent] == ["the answer"])
            settled_at = now[0]
            posts = len(plane.posted())
            await spin(200)
            assert len(plane.posted()) == posts  # 감시를 건 뒤에는 다시 보내지 않는다

    assert settled_at > PENDING_MAX_AGE_S
    (session,) = plane.sessions.values()
    assert [t["role"] for t in session["turns"]] == ["user", "assistant"]  # run 한 번
    assert await store.pending("ops") == []
    assert count(metrics, "inbound", "completed") == 1
    assert count(metrics, "inbound", "failed") == 0
    assert [
        e["event"] for e in logs if e["event"].startswith("channel message pending too long")
    ] == ["channel message pending too long was accepted, closed"]


async def test_retry_pending_does_not_close_when_the_check_fails_and_judges_after_recovery(
    store, plane, control, metrics
):
    """확인 (세션 조회) 이 실패하면 닫지도 보내지도 않고 다음 주기에 다시 본다."""
    plane.lose_replies = 10**6
    plane.session_down = True
    now = [0.0]
    adapter = FakeAdapter([dm()])
    checks = lambda: [e for e in logs if e["event"] == "channel pending message not checked"]  # noqa: E731

    with capture_logs() as logs:
        async with running(ticking(adapter, store, control, metrics, now)):
            await until(lambda: len(checks()) >= 3)
            posts = len(plane.posted())
            assert await store.pending("ops") != []
            assert adapter.sent == []
            await until(lambda: len(checks()) >= 5)
            assert len(plane.posted()) == posts  # 상한을 넘긴 뒤에는 다시 보내지 않는다
            plane.session_down = False
            await until(lambda: [m.text for m in adapter.sent] == ["the answer"])

    assert checks()[0]["log_level"] == "warning"
    assert await store.pending("ops") == []
    assert count(metrics, "inbound", "failed") == 0


async def test_restart_does_not_restart_the_pending_cap(store, plane, control, metrics):
    """상한 직전에 받은 메시지는 재시작 뒤 상한을 넘기면 확인 경로로 간다 — 다시 세지 않는다."""
    plane.posts = [httpx.Response(503, text="busy") for _ in range(1000)]
    now = [0.0]
    ticking(FakeAdapter(), store, control, metrics, now)  # 저장소 시계를 now 에 묶는다
    assert await store.record("ops", message())
    now[0] = PENDING_MAX_AGE_S - PENDING_RETRY_INTERVAL_S
    restarted_at = now[0]

    async with running(ticking(FakeAdapter(), store, control, metrics, now)):
        await until(lambda: len(plane.posted()) >= 1)
    async with running(ticking(FakeAdapter(), store, control, metrics, now)):
        await until(lambda: count(metrics, "inbound", "failed") == 1)
        closed_at = now[0]

    assert closed_at - restarted_at <= 3 * PENDING_RETRY_INTERVAL_S
    assert await store.pending("ops") == []


async def test_expire_of_a_message_done_meanwhile_leaves_no_notice_or_count(
    store, plane, control, metrics
):
    """닫기 직전에 다른 처리가 끝낸 메시지는 실패로 닫지 않는다 (조건부 갱신)."""
    inbound = dm()
    adapter = FakeAdapter()
    assert await store.record("ops", inbound)
    assert await store.mark_done("ops", inbound.delivery_key)

    with capture_logs() as logs:
        await gateway_for(adapter, store, control, metrics)._expire(inbound)

    assert adapter.sent == []
    assert count(metrics, "inbound", "failed") == 0
    assert not [e for e in logs if e["event"] == "channel message pending too long, closed"]


async def test_retry_pending_failure_is_logged_and_the_watch_loop_goes_on(
    store, plane, control, metrics, monkeypatch
):
    now = [0.0]
    real_pending = store.pending
    calls = 0

    async def flaky_pending(channel: str) -> list[InboundMessage]:
        nonlocal calls
        calls += 1
        if calls == 2:  # 기동 복구 다음의 첫 재처리 주기
            raise AaestroError(
                category=ErrorCategory.STORAGE, code=ErrorCode.STOR_003, message="x", retryable=True
            )
        return await real_pending(channel)

    monkeypatch.setattr(store, "pending", flaky_pending)
    with capture_logs() as logs:
        async with running(ticking(FakeAdapter(), store, control, metrics, now)) as task:
            await until(lambda: calls >= 2)
            # 저장소에 남은 메시지를 다음 주기가 처리한다 — 루프가 살아 있다
            assert await store.record("ops", message())
            await until(lambda: count(metrics, "inbound", "completed") == 1)
            assert not task.done()

    (warning,) = [e for e in logs if e["event"] == "channel pending messages not retried"]
    assert (warning["log_level"], warning["error_code"]) == ("warning", ErrorCode.STOR_003)
