"""Channel gateway — receive / record / dispatch over a fake adapter and a mock control plane.

#366.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
import sqlite3

import httpx
import pytest
from structlog.testing import capture_logs

from aaestro.channels.control_client import ControlClient
from aaestro.channels.gateway import (
    FAILURE_NOTICE,
    MAX_REPLY_CHARS,
    TRUNCATED_MARK,
    Gateway,
    channel_run_id,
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
TOKEN = "channel-token-secret"  # noqa: S105 — 테스트 값


def manifest(*, deployment: str | None = None) -> ChannelManifest:
    graph_target: dict[str, object] = {"graph": "triage", "input_key": "query"}
    if deployment is not None:
        graph_target["deployment"] = deployment
    return ChannelManifest.model_validate(
        {
            "apiVersion": "aaestro/v1",
            "kind": "Channel",
            "metadata": {"name": "ops", "version": "0.1.0"},
            "spec": {
                "platform": "telegram",
                "secrets": {"bot": "OPS_BOT_TOKEN"},
                "bindings": [
                    {"match": {"chat": "c1"}, "target": graph_target},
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
    text: str = "hello there",
) -> InboundMessage:  # fmt: skip
    return InboundMessage(
        platform="telegram",
        delivery_key=key,
        conversation_key=key,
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
    """Mock control plane — records requests, scripted answers per route."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.deployments = [{"deployment_id": "dep-1", "graph": "triage", "status": "ready"}]
        self.submits: list[httpx.Response] = []
        self.invokes: list[httpx.Response] = []
        self.output: dict[str, object] = {"answer": "the answer"}
        self.invoke_gate: asyncio.Event | None = None

    def paths(self, method: str, path: str) -> list[httpx.Request]:
        return [r for r in self.requests if r.method == method and r.url.path == path]

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.path == "/v1/deployments":
            return httpx.Response(200, json={"items": self.deployments})
        if request.url.path == "/v1/runs":
            return self.submits.pop(0) if self.submits else httpx.Response(202, json={})
        if self.invoke_gate is not None:
            await self.invoke_gate.wait()
        if self.invokes:
            return self.invokes.pop(0)
        return httpx.Response(200, json={"task_id": "t", "status": "completed",
                                         "output": self.output, "run_id": "direct-1"})  # fmt: skip


async def no_sleep(_: float) -> None:
    return None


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
    return Gateway(channel or manifest(), adapter, store, control, metrics, sleep=no_sleep)


async def test_run_graph_binding_submits_deterministic_run_with_channel_token(
    store, plane, control, metrics
):
    adapter = FakeAdapter([message()])
    gateway = gateway_for(adapter, store, control, metrics)

    async with running(gateway):
        await until(lambda: count(metrics, "inbound", "completed") == 1)

    run_id = channel_run_id("ops", "c1:1")
    (submit,) = plane.paths("POST", "/v1/runs")
    assert json.loads(submit.content) == {
        "deployment_id": "dep-1",
        "input": {"query": "hello there"},
        "run_id": run_id,
    }
    assert all(r.headers["authorization"] == f"Bearer {TOKEN}" for r in plane.requests)
    assert run_id.startswith("ch-") and len(run_id) == 35
    assert await store.run_for("ops", "c1:1") == run_id
    assert await store.pending("ops") == []


async def test_run_direct_message_invokes_agent_and_replies_once(store, plane, control, metrics):
    adapter = FakeAdapter([message("dm:7", chat="dm", direct=True)])
    gateway = gateway_for(adapter, store, control, metrics)

    async with running(gateway):
        await until(lambda: count(metrics, "inbound", "completed") == 1)

    assert count(metrics, "outbound", "completed") == 1
    (invoke,) = plane.paths("POST", "/v1/agents/helper/invoke")
    assert json.loads(invoke.content) == {"input": {"question": "hello there"}}
    assert "deployment" not in invoke.url.params
    assert adapter.sent == [OutboundMessage(chat="dm", reply_to="7", text="the answer")]
    assert plane.paths("POST", "/v1/runs") == []


async def test_run_non_string_reply_is_json_and_capped(store, plane, control, metrics):
    plane.output = {"answer": {"items": ["가" * MAX_REPLY_CHARS]}}
    adapter = FakeAdapter([message("dm:7", chat="dm", direct=True)])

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
    adapter = FakeAdapter([message("dm:8", chat="dm", direct=True)])

    async with running(gateway_for(adapter, store, control, metrics)):
        await until(lambda: len(adapter.sent) == 1)

    text = adapter.sent[0].text
    cap = MAX_REPLY_CHARS - len(TRUNCATED_MARK) if marked else MAX_REPLY_CHARS
    assert text == "x" * cap + (TRUNCATED_MARK if marked else "")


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


async def test_run_redelivered_message_submits_once(store, plane, control, metrics):
    adapter = FakeAdapter([message(), message()])

    async with running(gateway_for(adapter, store, control, metrics)):
        # 두 번째 receive 가 첫 메시지를, 세 번째 receive 가 재전달을 확인한다
        await until(lambda: len(adapter.confirmed) == 2)
        await until(lambda: count(metrics, "inbound", "completed") == 1)
        await spin(20)

    assert len(plane.paths("POST", "/v1/runs")) == 1
    assert adapter.confirmed == ["c1:1", "c1:1"]


async def test_run_restart_replays_pending_message(store, plane, control, metrics):
    await store.record("ops", message())
    adapter = FakeAdapter()

    async with running(gateway_for(adapter, store, control, metrics)):
        await until(lambda: count(metrics, "inbound", "completed") == 1)

    (submit,) = plane.paths("POST", "/v1/runs")
    assert json.loads(submit.content)["run_id"] == channel_run_id("ops", "c1:1")
    assert await store.pending("ops") == []


async def test_run_restart_replayed_button_press_is_dropped_not_submitted(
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


async def test_run_replayed_submit_conflict_counts_as_done(store, plane, control, metrics):
    # 앞선 프로세스가 제출하고 mark_done 전에 죽었다 — control plane 은 같은 run id 를 409 로 답한다
    await store.record("ops", message())
    plane.submits = [problem(409, ErrorCode.GRAPH_006, ErrorCategory.GRAPH)]
    adapter = FakeAdapter()

    async with running(gateway_for(adapter, store, control, metrics)):
        await drained(store)

    assert await store.pending("ops") == []
    assert await store.run_for("ops", "c1:1") == channel_run_id("ops", "c1:1")
    # 접수된 제출의 재시도 · 재시작 복구도 완료로 센다
    assert count(metrics, "inbound", "completed") == 1
    assert count(metrics, "inbound", "failed") == 0


@pytest.mark.parametrize("ready", [0, 2])
async def test_run_graph_without_single_ready_deployment_fails(
    store, plane, control, metrics, ready
):
    plane.deployments = [
        {"deployment_id": f"dep-{i}", "graph": "triage", "status": "ready"} for i in range(ready)
    ] + [{"deployment_id": "dep-x", "graph": "triage", "status": "failed"}]
    adapter = FakeAdapter([message()])

    async with running(gateway_for(adapter, store, control, metrics)):
        await until(lambda: count(metrics, "inbound", "failed") == 1)

    assert plane.paths("POST", "/v1/runs") == []
    assert await store.pending("ops") == []
    assert [m.text for m in adapter.sent] == [NOT_DEPLOYED_NOTICE]  # 대상 없음은 사용자에게 알린다


async def test_run_fixed_deployment_skips_the_listing(store, plane, control, metrics):
    adapter = FakeAdapter([message()])
    channel = manifest(deployment="dep-fixed")

    async with running(gateway_for(adapter, store, control, metrics, channel)):
        await until(lambda: count(metrics, "inbound", "completed") == 1)

    assert plane.paths("GET", "/v1/deployments") == []
    (submit,) = plane.paths("POST", "/v1/runs")
    assert json.loads(submit.content)["deployment_id"] == "dep-fixed"


async def test_run_submit_retries_unavailable_control_plane(store, plane, control, metrics):
    plane.submits = [httpx.Response(503, text="busy"), httpx.Response(503, text="busy")]
    adapter = FakeAdapter([message()])

    async with running(gateway_for(adapter, store, control, metrics)):
        await until(lambda: count(metrics, "inbound", "completed") == 1)

    assert len(plane.paths("POST", "/v1/runs")) == 3


async def test_run_submit_retries_exhausted_counts_failed(store, plane, control, metrics):
    plane.submits = [httpx.Response(503, text="busy") for _ in range(3)]
    adapter = FakeAdapter([message()])

    with capture_logs() as logs:
        gateway = gateway_for(adapter, store, control, metrics)
        async with running(gateway):
            await until(lambda: count(metrics, "inbound", "failed") == 1)

    assert len(plane.paths("POST", "/v1/runs")) == 3
    assert await store.pending("ops") == []
    assert adapter.sent == []
    assert any(e.get("error_code") == ErrorCode.NET_001 and e["log_level"] == "error"
               for e in logs)  # fmt: skip


async def test_run_invoke_is_not_retried(store, plane, control, metrics):
    plane.invokes = [httpx.Response(503, text="busy")]
    adapter = FakeAdapter([message("dm:7", chat="dm", direct=True)])

    async with running(gateway_for(adapter, store, control, metrics)):
        await until(lambda: count(metrics, "inbound", "failed") == 1)

    assert len(plane.paths("POST", "/v1/agents/helper/invoke")) == 1
    assert [m.text for m in adapter.sent] == ["The request could not be completed (NET_001)."]


@pytest.mark.parametrize(
    ("code", "notice"),
    [
        ("LLM_003", "The request could not be completed (LLM_003)."),
        ("<<inject>>", "The request could not be completed."),
        (None, "The request could not be completed."),
    ],
)
async def test_run_failed_agent_task_sends_notice_with_known_code_only(
    store, plane, control, metrics, code, notice
):
    plane.output = {"answer": "agent output must not leak"}
    plane.invokes = [
        httpx.Response(200, json={"task_id": "t", "status": "failed", "output": plane.output,
                                  "error": {"code": code, "message": "agent text"}})
    ]  # fmt: skip
    adapter = FakeAdapter([message("dm:7", chat="dm", direct=True)])

    async with running(gateway_for(adapter, store, control, metrics)):
        await until(lambda: count(metrics, "inbound", "failed") == 1)

    assert adapter.sent == [OutboundMessage(chat="dm", reply_to="7", text=notice)]
    assert count(metrics, "outbound", "completed") == 1


async def test_run_invoke_connect_failure_sends_notice_without_the_text(
    store, plane, control, metrics
):
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    broken = ControlClient("http://control", TOKEN, transport=httpx.MockTransport(refuse))
    adapter = FakeAdapter([message("dm:7", chat="dm", direct=True, text="private words")])
    try:
        async with running(gateway_for(adapter, store, broken, metrics)):
            await until(lambda: count(metrics, "inbound", "failed") == 1)
    finally:
        await broken.aclose()

    (notice,) = adapter.sent
    assert "NET_001" in notice.text
    assert "private words" not in notice.text
    assert (notice.chat, notice.reply_to) == ("dm", "7")
    assert count(metrics, "outbound", "completed") == 1


async def test_run_unexpected_invoke_error_sends_internal_notice(store, plane, control, metrics):
    async def broken(*args, **kwargs):
        raise KeyError("boom")

    control.invoke_agent = broken  # type: ignore[method-assign]
    adapter = FakeAdapter([message("dm:7", chat="dm", direct=True)])

    async with running(gateway_for(adapter, store, control, metrics)):
        await until(lambda: count(metrics, "inbound", "failed") == 1)

    assert [m.text for m in adapter.sent] == ["The request could not be completed (INTERNAL_001)."]


async def test_run_failed_notice_send_failure_keeps_running(store, plane, control, metrics):
    plane.invokes = [httpx.Response(503, text="busy")]
    adapter = FakeAdapter([message("dm:7", chat="dm", direct=True)])
    adapter.fail_send = RuntimeError("platform down")

    async with running(gateway_for(adapter, store, control, metrics)) as task:
        await until(lambda: count(metrics, "inbound", "failed") == 1)
        assert count(metrics, "outbound", "failed") == 1
        assert await store.pending("ops") == []
        adapter.fail_send = None
        adapter.push(message("dm:8", chat="dm", direct=True))
        await until(lambda: count(metrics, "inbound", "completed") == 1)
        assert not task.done()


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


async def test_run_slow_invoke_does_not_block_receive(store, plane, control, metrics):
    plane.invoke_gate = asyncio.Event()
    adapter = FakeAdapter([message("dm:7", chat="dm", direct=True), message("c1:2")])

    async with running(gateway_for(adapter, store, control, metrics)):
        await until(lambda: len(plane.paths("POST", "/v1/agents/helper/invoke")) == 1)
        # invoke 가 막힌 채로 다음 메시지가 받아지고 제출된다
        await until(lambda: len(plane.paths("POST", "/v1/runs")) == 1)
        assert adapter.sent == []
        plane.invoke_gate.set()
        await until(lambda: count(metrics, "inbound", "completed") == 2)

    assert len(adapter.sent) == 1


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
    adapter = FakeAdapter([message("dm:7", chat="dm", direct=True)])
    adapter.fail_send = RuntimeError("platform down")

    async with running(gateway_for(adapter, store, control, metrics)) as task:
        await until(lambda: count(metrics, "inbound", "completed") == 1)
        assert count(metrics, "outbound", "failed") == 1
        adapter.fail_send = None
        adapter.push(message("dm:8", chat="dm", direct=True))
        await until(lambda: count(metrics, "inbound", "completed") == 2)
        assert not task.done()

    assert count(metrics, "outbound", "completed") == 1


async def test_run_unencodable_text_fails_before_any_request(store, plane, control, metrics):
    adapter = FakeAdapter([message("dm:7", chat="dm", direct=True, text="bad \ud800")])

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


def test_channel_run_id_is_deterministic_and_channel_scoped():
    assert channel_run_id("ops", "c1:1") == channel_run_id("ops", "c1:1")
    assert channel_run_id("ops", "c1:1") != channel_run_id("dev", "c1:1")
    assert channel_run_id("ops", "c1:1") != channel_run_id("ops", "c1:2")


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


async def test_run_rejected_channel_token_logs_acc_001_with_http_status(
    store, plane, control, metrics
):
    plane.submits = [httpx.Response(401, json={"detail": "unauthorized"})]
    adapter = FakeAdapter([message()])

    with capture_logs() as logs:
        gateway = gateway_for(adapter, store, control, metrics)
        async with running(gateway):
            await until(lambda: count(metrics, "inbound", "failed") == 1)

    (failure,) = [e for e in logs if e["event"] == "channel message failed"]
    assert failure["error_code"] == ErrorCode.ACC_001
    assert failure["http_status"] == "401"
    assert len(plane.paths("POST", "/v1/runs")) == 1


async def test_run_single_degraded_deployment_is_submitted(store, plane, control, metrics):
    plane.deployments = [{"deployment_id": "dep-1", "graph": "triage", "status": "degraded"}]
    adapter = FakeAdapter([message()])

    async with running(gateway_for(adapter, store, control, metrics)):
        await until(lambda: count(metrics, "inbound", "completed") == 1)

    (submit,) = plane.paths("POST", "/v1/runs")
    assert json.loads(submit.content)["deployment_id"] == "dep-1"


async def test_run_ready_and_degraded_deployments_are_ambiguous(store, plane, control, metrics):
    plane.deployments = [
        {"deployment_id": "dep-1", "graph": "triage", "status": "ready"},
        {"deployment_id": "dep-2", "graph": "triage", "status": "degraded"},
    ]
    adapter = FakeAdapter([message()])

    async with running(gateway_for(adapter, store, control, metrics)):
        await until(lambda: count(metrics, "inbound", "failed") == 1)

    assert plane.paths("POST", "/v1/runs") == []


async def test_run_allow_list_is_checked_before_binding_match(store, plane, control, metrics):
    adapter = FakeAdapter([message("c9:1", chat="c9", user="u9")])

    with capture_logs() as logs:
        gateway = gateway_for(adapter, store, control, metrics)
        async with running(gateway):
            await until(lambda: count(metrics, "inbound", "denied") == 1)

    events = [e["event"] for e in logs]
    assert "channel message from a user outside the allow list" in events
    assert "channel message matches no binding" not in events


async def test_run_cancel_during_inflight_handle_leaves_message_pending(
    store, plane, control, metrics
):
    plane.invoke_gate = asyncio.Event()
    adapter = FakeAdapter([message("dm:7", chat="dm", direct=True)])
    task = asyncio.create_task(gateway_for(adapter, store, control, metrics).run())
    await until(lambda: len(plane.paths("POST", "/v1/agents/helper/invoke")) == 1)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert adapter.closed
    assert [m.delivery_key for m in await store.interrupted("ops")] == ["dm:7"]


async def test_run_retry_warning_carries_channel_fields(store, plane, control, metrics):
    plane.submits = [httpx.Response(503, text="busy")]
    adapter = FakeAdapter([message()])

    with capture_logs() as logs:
        gateway = gateway_for(adapter, store, control, metrics)
        async with running(gateway):
            await until(lambda: count(metrics, "inbound", "completed") == 1)

    (retry,) = [e for e in logs if "attempt" in e]
    assert (retry["channel"], retry["platform"]) == ("ops", "telegram")


async def test_run_reply_key_missing_from_output_warns_without_reply(
    store, plane, control, metrics
):
    plane.output = {"other": "x"}
    adapter = FakeAdapter([message("dm:7", chat="dm", direct=True)])

    with capture_logs() as logs:
        gateway = gateway_for(adapter, store, control, metrics)
        async with running(gateway):
            await until(lambda: count(metrics, "inbound", "completed") == 1)

    assert adapter.sent == []
    (warning,) = [e for e in logs if e["event"] == "channel agent output has no reply key"]
    assert warning["reply_key"] == "answer"


async def crashed_in_invoke(store: ChannelStore) -> None:
    """호출 중 죽은 상태 — 표식만 있고 done 이 아니다."""
    await store.record("ops", message("dm:7", chat="dm", direct=True))
    await store.mark_invoking("ops", "dm:7")


async def test_run_restart_after_invoke_started_notifies_once_without_recalling(
    store, plane, control, metrics
):
    await crashed_in_invoke(store)
    adapter = FakeAdapter()

    async with running(gateway_for(adapter, store, control, metrics)):
        await until(lambda: count(metrics, "inbound", "failed") == 1)

    assert plane.paths("POST", "/v1/agents/helper/invoke") == []
    notice = FAILURE_NOTICE.format(code="")
    assert adapter.sent == [OutboundMessage(chat="dm", reply_to="7", text=notice)]
    assert await store.interrupted("ops") == []
    assert await store.pending("ops") == []

    # 다시 재시작해도 안내가 반복되지 않는다
    async with running(gateway_for(adapter, store, control, metrics)):
        await asyncio.sleep(0.05)
    assert len(adapter.sent) == 1


async def test_run_restart_before_invoke_mark_processes_normally(store, plane, control, metrics):
    await store.record("ops", message("dm:7", chat="dm", direct=True))
    adapter = FakeAdapter()

    async with running(gateway_for(adapter, store, control, metrics)):
        await until(lambda: count(metrics, "inbound", "completed") == 1)

    assert len(plane.paths("POST", "/v1/agents/helper/invoke")) == 1
    assert adapter.sent == [OutboundMessage(chat="dm", reply_to="7", text="the answer")]


async def test_run_restart_notice_send_failure_is_not_repeated(store, plane, control, metrics):
    await crashed_in_invoke(store)

    class SendFails(FakeAdapter):
        async def send(self, outbound: OutboundMessage) -> None:
            raise RuntimeError("down")

    async with running(gateway_for(SendFails(), store, control, metrics)):
        await until(lambda: count(metrics, "outbound", "failed") == 1)

    assert await store.interrupted("ops") == []
    assert plane.paths("POST", "/v1/agents/helper/invoke") == []


class FailingStore(ChannelStore):
    """지정한 메서드만 일시 실패하는 저장소 — 호출 순서도 ``events`` 에 남긴다."""

    def __init__(self, path, fail: str, events: list[str] | None = None) -> None:
        super().__init__(path)
        self.fail = fail
        self.events = events if events is not None else []

    async def mark_invoking(self, channel, delivery_key):
        if self.fail == "mark_invoking":
            raise AaestroError(
                category=ErrorCategory.STORAGE, code=ErrorCode.STOR_003, message="x", retryable=True
            )
        await super().mark_invoking(channel, delivery_key)

    async def mark_done(self, channel, delivery_key):
        self.events.append("done")
        if self.fail == "mark_done":
            raise AaestroError(
                category=ErrorCategory.STORAGE, code=ErrorCode.STOR_003, message="x", retryable=True
            )
        await super().mark_done(channel, delivery_key)


async def test_run_mark_invoking_failure_leaves_message_pending_and_restart_processes_it(
    tmp_path, plane, control, metrics
):
    broken = FailingStore(tmp_path / "c.db", "mark_invoking")
    await broken.record("ops", message("dm:7", chat="dm", direct=True))
    adapter = FakeAdapter()
    async with running(gateway_for(adapter, broken, control, metrics)):
        await asyncio.sleep(0.1)
    assert plane.paths("POST", "/v1/agents/helper/invoke") == []
    assert [m.delivery_key for m in await broken.pending("ops")] == ["dm:7"]
    assert adapter.sent == []
    await broken.close()

    healthy = ChannelStore(tmp_path / "c.db")
    async with running(gateway_for(FakeAdapter(), healthy, control, Metrics())):
        await until(lambda: len(plane.paths("POST", "/v1/agents/helper/invoke")) == 1)
    await healthy.close()


async def test_run_restart_close_failure_sends_no_notice_and_next_restart_sends_one(
    tmp_path, plane, control, metrics
):
    broken = FailingStore(tmp_path / "c.db", "mark_done")
    await crashed_in_invoke(broken)
    adapter = FakeAdapter()
    async with running(gateway_for(adapter, broken, control, metrics)):
        await until(lambda: "done" in broken.events)
        await asyncio.sleep(0.05)
    assert adapter.sent == []
    await broken.close()

    healthy = ChannelStore(tmp_path / "c.db")
    adapter2 = FakeAdapter()
    async with running(gateway_for(adapter2, healthy, control, Metrics())):
        await until(lambda: len(adapter2.sent) == 1)
    await healthy.close()


async def test_run_restart_closes_the_message_before_the_notice(tmp_path, plane, control, metrics):
    store = FailingStore(tmp_path / "c.db", "none")
    await crashed_in_invoke(store)

    class Recording(FakeAdapter):
        async def send(self, outbound: OutboundMessage) -> None:
            store.events.append("notice")
            await super().send(outbound)

    async with running(gateway_for(Recording(), store, control, metrics)):
        await until(lambda: "notice" in store.events)
    assert store.events == ["done", "notice"]
    await store.close()


LEAK = "LEAK-MARKER"


def graph_none(plane: ControlPlane) -> None:
    plane.deployments = []


def graph_many(plane: ControlPlane) -> None:
    plane.deployments = [
        {"deployment_id": f"dep-{i}", "graph": "triage", "status": "ready"} for i in range(2)
    ]


def graph_submit_nf(plane: ControlPlane) -> None:
    plane.submits = [problem(404, ErrorCode.NF_001, ErrorCategory.NOT_FOUND)]


def agent_nf(plane: ControlPlane) -> None:
    plane.invokes = [problem(404, ErrorCode.NF_001, ErrorCategory.NOT_FOUND)]


def agent_ambiguous(plane: ControlPlane) -> None:
    plane.invokes = [problem(409, ErrorCode.RT_010, ErrorCategory.RUNTIME)]


@pytest.mark.parametrize(
    ("setup", "direct", "fixed", "code"),
    [
        (graph_none, False, None, "NF_001"),
        (graph_many, False, None, "RT_010"),
        (graph_submit_nf, False, "dep-gone", "NF_001"),
        (agent_nf, True, None, "NF_001"),
        (agent_ambiguous, True, None, "RT_010"),
    ],
)
async def test_run_target_not_deployed_notifies_once_without_leaking(
    store, plane, control, metrics, setup, direct, fixed, code
):
    setup(plane)
    # 표식은 control plane 응답의 message 에 넣는다 — 사용자 · 로그 어디에도 나오면 안 된다
    plane.submits = [_leaky(r) for r in plane.submits]
    plane.invokes = [_leaky(r) for r in plane.invokes]
    adapter = FakeAdapter([message("dm:7", chat="dm", direct=True) if direct else message()])

    with capture_logs() as logs:
        async with running(
            gateway_for(adapter, store, control, metrics, manifest(deployment=fixed))
        ):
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


async def test_run_direct_reply_is_cut_to_the_platform_limit_with_mark(
    store, plane, control, metrics
):
    limit = 100
    plane.output = {"answer": "x" * (limit + 1)}
    adapter = FakeAdapter([message("dm:9", chat="dm", direct=True)], max_chars=limit)

    async with running(gateway_for(adapter, store, control, metrics)):
        await until(lambda: len(adapter.sent) == 1)

    assert adapter.sent[0].text == "x" * (limit - len(TRUNCATED_MARK)) + TRUNCATED_MARK
