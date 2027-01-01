"""Channel approval gate notices and decisions by button — #1083."""

from __future__ import annotations

import json
from datetime import UTC, datetime

import httpx
import pytest
from pydantic import ValidationError
from structlog.testing import capture_logs

from aaestro.channels.control_client import ControlClient
from aaestro.channels.gateway import Gateway, channel_message_id
from aaestro.channels.platforms.base import Button, InboundMessage
from aaestro.channels.platforms.fake import FakeAdapter
from aaestro.channels.settings import channel_settings
from aaestro.channels.store import RETRY, ChannelStore
from aaestro.core.channel import ChannelManifest
from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.observability.metrics import Metrics
from tests.fixtures.waiting import until
from tests.unit.channels.test_delivery import RunPlane, next_poll, submitted
from tests.unit.channels.test_gateway import TOKEN, FailingStore, count, no_sleep, problem, running

RUN = channel_message_id("ops", "c1:1")
GATE = "a" * 32
DEADLINE = 1_800_000_000.0
STATE_SECRET = "secret-state-value"  # noqa: S105 — 테스트 값
ALREADY = "This approval has already been decided."


def manifest(*, approvers: list[str] | None = None, deliver: list[str] | None = None):
    users: dict[str, object] = {"allow": ["u1", "u2"]}
    if approvers is not None:
        users["approvers"] = approvers
    return ChannelManifest.model_validate(
        {
            "apiVersion": "aaestro/v1",
            "kind": "Channel",
            "metadata": {"name": "ops", "version": "0.1.0"},
            "spec": {
                "platform": "telegram",
                "secrets": {"bot": "OPS_BOT_TOKEN"},
                "bindings": [
                    {
                        "match": {"chat": "c1"},
                        "target": {"graph": "triage", "input_key": "query"},
                        "deliver": ["approval_request"] if deliver is None else deliver,
                    },
                ],
                "users": users,
            },
        }
    )


class GatePlane(RunPlane):
    def __init__(self) -> None:
        super().__init__()
        self.gate: dict[str, object] = self.waiting(GATE)
        self.gate_answer: httpx.Response | None = None
        self.decision_answer: httpx.Response | None = None

    @staticmethod
    def waiting(gate_id: str, requested_at: float = 100.0) -> dict[str, object]:
        return {"run_id": RUN, "gate_id": gate_id, "node_id": "publisher", "kind": "before",
                "iteration": 1, "requested_at": requested_at, "deadline": DEADLINE,
                "state": {"report": STATE_SECRET}}  # fmt: skip

    def wait_on(self, gate_id: str, requested_at: float = 100.0) -> None:
        self.gate = self.waiting(gate_id, requested_at)
        pending = {k: v for k, v in self.gate.items() if k not in ("run_id", "gate_id", "state")}
        self.run = {"status": "waiting_human", "pending": {**pending, "summary": {"report": 9}}}

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == f"/v1/runs/{RUN}/gate":
            self.requests.append(request)
            return self.gate_answer or httpx.Response(200, json=self.gate)
        if request.url.path == f"/v1/runs/{RUN}/decisions":
            self.requests.append(request)
            return self.decision_answer or httpx.Response(202, json={"verdict": "approve"})
        return await super().__call__(request)


@pytest.fixture
async def store(tmp_path):
    store = ChannelStore(tmp_path / "channels.db")
    yield store
    await store.close()


@pytest.fixture
async def plane():
    plane = GatePlane()
    plane.wait_on(GATE)
    return plane


@pytest.fixture
async def control(plane):
    client = ControlClient("http://control", TOKEN, transport=httpx.MockTransport(plane))
    yield client
    await client.aclose()


@pytest.fixture
def metrics():
    return Metrics()


def gateway(adapter, store, control, metrics, channel=None, ui_url=None) -> Gateway:
    return Gateway(
        channel or manifest(approvers=["u1"]), adapter, store, control, metrics,
        sleep=no_sleep, poll_sleep=next_poll, ui_url=ui_url,
    )  # fmt: skip


async def submit_run(store, plane, control, metrics, channel=None) -> None:
    plane.run = {"status": "running"}
    await submitted(store, plane, control, metrics, channel or manifest(approvers=["u1"]))
    plane.wait_on(GATE)


def press(value: str, *, user: str = "u1", chat: str = "c1", key: str = "c1:cb1") -> InboundMessage:
    return InboundMessage(
        platform="telegram", delivery_key=key, session_key=chat, chat=chat, user=user,
        is_direct=False, text="", reply_to="7", button=value,
    )  # fmt: skip


def decisions(plane: GatePlane) -> list[httpx.Request]:
    return plane.paths("POST", f"/v1/runs/{RUN}/decisions")


async def notify(store, plane, control, metrics, **kwargs) -> FakeAdapter:
    await submit_run(store, plane, control, metrics)
    adapter = FakeAdapter()
    await gateway(adapter, store, control, metrics, **kwargs).poll_runs()
    return adapter


async def test_poll_runs_waiting_run_notifies_once_without_state(store, plane, control, metrics):
    await submit_run(store, plane, control, metrics)
    adapter = FakeAdapter()
    ui = "https://ui.example"

    await gateway(adapter, store, control, metrics, ui_url=ui).poll_runs()
    await gateway(adapter, store, control, metrics, ui_url=ui).poll_runs()
    restarted = FakeAdapter()
    await gateway(restarted, ChannelStore(store.path), control, metrics, ui_url=ui).poll_runs()

    (sent,) = adapter.sent
    assert "publisher" in sent.text and "before" in sent.text and ui in sent.text
    assert datetime.fromtimestamp(DEADLINE, UTC).isoformat() in sent.text
    assert STATE_SECRET not in sent.text
    assert sent.buttons == (
        Button("Approve", f"approve:{GATE}"),
        Button("Reject", f"reject:{GATE}"),
    )
    assert restarted.sent == []
    assert len(plane.paths("GET", f"/v1/runs/{RUN}/gate")) == 1


async def test_poll_runs_next_gate_of_the_same_run_notifies_again(store, plane, control, metrics):
    adapter = await notify(store, plane, control, metrics)
    plane.wait_on("b" * 32, requested_at=200.0)

    await gateway(adapter, store, control, metrics).poll_runs()

    assert [b.value for m in adapter.sent for b in m.buttons[:1]] == [
        f"approve:{GATE}", f"approve:{'b' * 32}",
    ]  # fmt: skip


async def test_poll_runs_without_approvers_sends_notice_without_buttons(
    store, plane, control, metrics
):
    channel = manifest()
    await submit_run(store, plane, control, metrics, channel)
    adapter = FakeAdapter()

    await gateway(adapter, store, control, metrics, channel).poll_runs()

    (sent,) = adapter.sent
    assert sent.buttons == ()


async def test_poll_runs_binding_without_approval_request_skips_gate_lookup(
    store, plane, control, metrics
):
    channel = manifest(approvers=["u1"], deliver=["run_failed"])
    await submit_run(store, plane, control, metrics, channel)
    adapter = FakeAdapter()

    await gateway(adapter, store, control, metrics, channel).poll_runs()

    assert adapter.sent == []
    assert plane.paths("GET", f"/v1/runs/{RUN}/gate") == []


async def test_poll_runs_gate_decided_meanwhile_is_skipped_quietly(store, plane, control, metrics):
    await submit_run(store, plane, control, metrics)
    plane.gate_answer = problem(404, ErrorCode.NF_001, ErrorCategory.NOT_FOUND)
    adapter = FakeAdapter()

    await gateway(adapter, store, control, metrics).poll_runs()

    assert adapter.sent == []


async def test_poll_runs_unreceived_notice_is_resent_but_unknown_failure_is_not(
    store, plane, control, metrics
):
    await submit_run(store, plane, control, metrics)
    adapter = FakeAdapter()
    adapter.fail_send = AaestroError(
        category=ErrorCategory.RATE_LIMIT, code=ErrorCode.CHAN_002, message="slow down"
    )
    await gateway(adapter, store, control, metrics).poll_runs()
    adapter.fail_send = None

    await gateway(adapter, store, control, metrics).poll_runs()
    await gateway(adapter, store, control, metrics).poll_runs()

    assert len(adapter.sent) == 1
    assert count(metrics, "outbound", "failed") == 1


async def test_poll_runs_notice_failure_with_unknown_outcome_is_not_resent(
    store, plane, control, metrics
):
    await submit_run(store, plane, control, metrics)
    adapter = FakeAdapter()
    adapter.fail_send = RuntimeError("timed out after sending")
    await gateway(adapter, store, control, metrics).poll_runs()
    adapter.fail_send = None

    await gateway(adapter, store, control, metrics).poll_runs()

    assert adapter.sent == []


async def test_decide_approver_press_posts_decision_and_confirms(store, plane, control, metrics):
    await notify(store, plane, control, metrics)
    adapter = FakeAdapter([press(f"approve:{GATE}")])

    async with running(gateway(adapter, store, control, metrics)):
        await until(lambda: count(metrics, "inbound", "completed") == 2)

    (request,) = decisions(plane)
    assert json.loads(request.content) == {
        "gate_id": GATE, "verdict": "approve", "by": "channel:ops:u1",
    }  # fmt: skip
    assert adapter.sent[0].text == "Decision recorded: approve."
    assert adapter.sent[0].reply_to == "1"
    assert count(metrics, "inbound", "completed") == 2


async def test_decide_reject_press_sends_reject(store, plane, control, metrics):
    await notify(store, plane, control, metrics)
    adapter = FakeAdapter([press(f"reject:{GATE}")])

    async with running(gateway(adapter, store, control, metrics)):
        await until(lambda: len(adapter.sent) == 1)

    assert json.loads(decisions(plane)[0].content)["verdict"] == "reject"


async def test_decide_press_by_user_outside_approvers_is_denied_silently(
    store, plane, control, metrics
):
    await notify(store, plane, control, metrics)
    adapter = FakeAdapter([press(f"approve:{GATE}", user="u2")])

    with capture_logs() as logs:
        async with running(gateway(adapter, store, control, metrics)):
            await until(lambda: count(metrics, "inbound", "denied") == 1)

    assert decisions(plane) == [] and adapter.sent == []
    warned = [e for e in logs if e["event"] == "channel decision from a user outside the approvers"]
    assert warned and warned[0]["error_code"] == ErrorCode.CHAN_001


@pytest.mark.parametrize(
    ("value", "chat"),
    [
        (f"approve:{'c' * 32}", "c1"),  # 알린 적 없는 게이트
        (f"approve:{GATE}", "other"),  # 다른 대화
        (f"edit:{GATE}", "c1"),  # 모르는 verdict
        ("approve", "c1"),
        (f"approve:{GATE} ", "c1"),
    ],
)
async def test_decide_untrusted_button_value_never_reaches_the_decision_api(
    store, plane, control, metrics, value, chat
):
    await notify(store, plane, control, metrics)
    adapter = FakeAdapter([press(value, chat=chat)])
    other = manifest(approvers=["u1"])
    if chat != "c1":
        other = ChannelManifest.model_validate(
            {**other.model_dump(by_alias=True, mode="json"),
             "spec": {**other.model_dump(mode="json")["spec"],
                      "bindings": [{**other.model_dump(mode="json")["spec"]["bindings"][0],
                                    "match": {"chat": chat}}]}}
        )  # fmt: skip

    async with running(gateway(adapter, store, control, metrics, other)):
        await until(lambda: count(metrics, "inbound", "failed") == 1)

    assert decisions(plane) == [] and adapter.sent == []


async def test_decide_already_decided_gate_gets_one_fixed_notice(store, plane, control, metrics):
    await notify(store, plane, control, metrics)
    plane.decision_answer = problem(409, ErrorCode.GRAPH_006, ErrorCategory.GRAPH)
    adapter = FakeAdapter([press(f"approve:{GATE}")])

    async with running(gateway(adapter, store, control, metrics)):
        await until(lambda: len(adapter.sent) == 1)

    assert adapter.sent[0].text == ALREADY
    assert len(decisions(plane)) == 1


async def test_decide_other_failure_is_counted_without_reply_or_retry(
    store, plane, control, metrics
):
    await notify(store, plane, control, metrics)
    plane.decision_answer = problem(503, ErrorCode.NET_001, ErrorCategory.NETWORK)
    adapter = FakeAdapter([press(f"approve:{GATE}")])

    async with running(gateway(adapter, store, control, metrics)):
        await until(lambda: count(metrics, "inbound", "failed") == 1)

    assert adapter.sent == []
    assert len(decisions(plane)) == 1


async def test_decide_confirmation_send_failure_does_not_fail_the_decision(
    store, plane, control, metrics
):
    await notify(store, plane, control, metrics)
    adapter = FakeAdapter([press(f"approve:{GATE}")])
    adapter.fail_send = RuntimeError("platform down")

    async with running(gateway(adapter, store, control, metrics)):
        await until(lambda: count(metrics, "inbound", "completed") == 2)

    assert len(decisions(plane)) == 1


def test_users_approvers_outside_allow_are_refused():
    with pytest.raises(ValidationError) as err:
        manifest(approvers=["u9"])
    assert "subset of allow" in str(err.value)  # 오류 메시지 자체는 값을 싣지 않는다


def test_users_approvers_repeat_is_refused():
    with pytest.raises(ValidationError):
        manifest(approvers=["u1", "u1"])


def test_settings_ui_url_must_be_http():
    env = {
        "AAESTRO_CHANNEL_CONTROL_URL": "http://c", "AAESTRO_CHANNEL_TOKEN": "t",
        "AAESTRO_CHANNEL_STORE": "/s", "AAESTRO_REPO_ROOT": "/r",
    }  # fmt: skip
    assert channel_settings({**env, "AAESTRO_CHANNEL_UI_URL": "https://ui.test"}).ui_url
    assert channel_settings(env).ui_url is None
    with pytest.raises(AaestroError) as err:
        channel_settings({**env, "AAESTRO_CHANNEL_UI_URL": "ui.test"})
    assert err.value.code == ErrorCode.CFG_001


async def test_decide_press_for_unreceived_notice_never_reaches_the_decision_api(
    store, plane, control, metrics
):
    await notify(store, plane, control, metrics)
    lost = "d" * 32
    await store.claim_gate_notice("ops", lost, RUN, "sig", "c1", "1")
    await store.settle_gate_notice("ops", lost, RETRY)
    adapter = FakeAdapter([press(f"approve:{lost}")])

    async with running(gateway(adapter, store, control, metrics)):
        await until(lambda: count(metrics, "inbound", "failed") == 1)

    assert decisions(plane) == [] and adapter.sent == []


async def test_poll_runs_known_gate_id_with_a_changed_pending_signature_is_not_renotified(
    store, plane, control, metrics
):
    adapter = await notify(store, plane, control, metrics)
    pending = plane.run["pending"]
    plane.run = {**plane.run, "pending": {**pending, "requested_at": 999.0}}

    await gateway(adapter, store, control, metrics).poll_runs()

    assert len(adapter.sent) == 1


async def test_poll_runs_backed_off_run_notifies_a_gate_that_opens_late(
    store, plane, control, metrics
):
    from tests.unit.channels.test_delivery import Ticks, tick

    plane.run = {"status": "running"}
    await submitted(store, plane, control, metrics, manifest(approvers=["u1"]))
    ticks = Ticks()
    adapter = FakeAdapter()
    gw = Gateway(
        manifest(approvers=["u1"]), adapter, store, control, metrics,
        sleep=no_sleep, poll_sleep=next_poll, clock=ticks,
    )  # fmt: skip
    await tick(gw, ticks, 250)
    plane.wait_on(GATE)

    await tick(gw, ticks, 310)

    (sent,) = adapter.sent
    assert sent.buttons[0].value == f"approve:{GATE}"
    await tick(gw, ticks, 400)
    assert len(adapter.sent) == 1


async def test_decide_confirmation_is_sent_once_when_closing_fails_first(
    store, plane, control, metrics, monkeypatch
):
    """확인은 메시지를 닫은 뒤에 보낸다 — 닫기가 실패해 다시 처리되면 확인이 두 번 가지 않는다."""
    await notify(store, plane, control, metrics)
    real = store.mark_done
    failed: list[str] = []

    async def flaky(channel: str, delivery_key: str) -> bool:
        if not failed:
            failed.append(delivery_key)
            raise AaestroError(category=ErrorCategory.STORAGE, code=ErrorCode.STOR_003,
                               message="x", retryable=True)  # fmt: skip
        return await real(channel, delivery_key)

    monkeypatch.setattr(store, "mark_done", flaky)
    adapter = FakeAdapter()
    gate = gateway(adapter, store, control, metrics)
    assert await store.record("ops", press(f"approve:{GATE}"))

    await gate.handle(press(f"approve:{GATE}"))
    assert adapter.sent == []
    # control plane 은 이미 결정된 게이트의 두 번째 결정에 GRAPH_006 을 낸다 (`RunService.decide`)
    plane.decision_answer = problem(409, ErrorCode.GRAPH_006, ErrorCategory.GRAPH)
    await gate.handle(press(f"approve:{GATE}"))

    assert [m.text for m in adapter.sent] == [ALREADY]
    assert len(decisions(plane)) == 2


@pytest.mark.parametrize(
    ("answer", "reply"),
    [
        (None, "Decision recorded: approve."),
        # 눌림이 기다리는 사이 다른 쪽이 결정했다
        (problem(409, ErrorCode.GRAPH_006, ErrorCategory.GRAPH), ALREADY),
    ],
)
async def test_decide_unreadable_notice_leaves_the_press_pending_until_it_is_decided(
    store, plane, control, metrics, answer, reply
):
    await notify(store, plane, control, metrics)
    value = press(f"approve:{GATE}")
    assert await store.record("ops", value)
    broken = FailingStore(store.path, "gate_notice")
    adapter = FakeAdapter()
    with capture_logs() as logs:
        await gateway(adapter, broken, control, metrics).handle(value)
    await broken.close()

    assert decisions(plane) == [] and adapter.sent == []
    assert count(metrics, "inbound", "failed") == 0
    (error,) = [e for e in logs if e["log_level"] == "error"]
    assert error["event"] == "channel gate notice not read, message left pending"
    assert error["error_code"] == ErrorCode.STOR_003
    assert (error["channel"], error["platform"]) == ("ops", "telegram")
    assert [m.button for m in await store.pending("ops")] == [value.button]

    plane.decision_answer = answer
    async with running(gateway(adapter, store, control, metrics)):
        await until(lambda: len(adapter.sent) == 1)

    assert [m.text for m in adapter.sent] == [reply]
    assert len(decisions(plane)) == 1
    assert await store.pending("ops") == []


async def test_decide_press_outside_approvers_is_denied_even_when_the_notice_is_unreadable(
    store, plane, control, metrics
):
    """승인자 검사가 저장소 읽기보다 먼저다 — 비승인자의 눌림은 pending 으로 남지 않는다."""
    await notify(store, plane, control, metrics)
    value = press(f"approve:{GATE}", user="u2")
    assert await store.record("ops", value)
    broken = FailingStore(store.path, "gate_notice")
    adapter = FakeAdapter()
    with capture_logs() as logs:
        await gateway(adapter, broken, control, metrics).handle(value)
    await broken.close()

    assert await store.pending("ops") == []
    assert count(metrics, "inbound", "denied") == 1
    assert [e["error_code"] for e in logs if "error_code" in e] == [ErrorCode.CHAN_001]
    assert decisions(plane) == [] and adapter.sent == []
