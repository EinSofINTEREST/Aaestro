"""Run ratings by button — the prompt on a completed run and the presses that come back (#1092)."""

from __future__ import annotations

import json

import httpx
import pytest
from structlog.testing import capture_logs

from aaestro.channels.control_client import ControlClient
from aaestro.channels.gateway import FEEDBACK_PROMPT_TEXT, channel_message_id
from aaestro.channels.platforms.base import Button, OutboundMessage
from aaestro.channels.platforms.fake import FakeAdapter
from aaestro.channels.store import CLOSED, RETRY, SENT, ChannelStore
from aaestro.core.channel import ChannelManifest
from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.observability.metrics import Metrics
from tests.unit.channels.test_delivery import RunPlane, gateway, submitted
from tests.unit.channels.test_gate import press
from tests.unit.channels.test_gateway import TOKEN, count, problem

RUN = channel_message_id("ops", "c1:1")
BOTH = ["run_result", "run_failed", "feedback_prompt"]
BUTTONS = (Button("👍", f"rate-up:{RUN}"), Button("👎", f"rate-down:{RUN}"))
COMPLETED_RUN = {"status": "completed", "state": {"report": "all good"}}


def manifest(deliver: list[str] | None = None) -> ChannelManifest:
    deliver = BOTH if deliver is None else deliver
    target = {"graph": "triage", "input_key": "query"}
    if "run_result" in deliver:
        target["result_key"] = "report"
    bindings = [{"match": {"chat": c}, "target": target, "deliver": deliver} for c in ("c1", "c2")]
    return ChannelManifest.model_validate(
        {
            "apiVersion": "aaestro/v1",
            "kind": "Channel",
            "metadata": {"name": "ops", "version": "0.1.0"},
            "spec": {
                "platform": "telegram",
                "secrets": {"bot": "OPS_BOT_TOKEN"},
                "bindings": bindings,
                # u2 는 승인자가 아니다 — 평가는 allow 전원이 한다
                "users": {"allow": ["u1", "u2"], "approvers": ["u1"]},
            },
        }
    )


class RatingPlane(RunPlane):
    def __init__(self) -> None:
        super().__init__()
        self.rating_answer: httpx.Response | Exception | None = None

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == f"/v1/runs/{RUN}/feedback":
            self.requests.append(request)
            if isinstance(self.rating_answer, Exception):
                raise self.rating_answer
            return self.rating_answer or httpx.Response(201, json={"run_id": RUN, "seq": 1})
        return await super().__call__(request)

    def rated(self) -> list[dict[str, str]]:
        return [json.loads(r.content) for r in self.requests if r.url.path.endswith("/feedback")]


@pytest.fixture
async def store(tmp_path):
    store = ChannelStore(tmp_path / "channels.db")
    yield store
    await store.close()


@pytest.fixture
async def plane():
    return RatingPlane()


@pytest.fixture
async def control(plane):
    client = ControlClient("http://control", TOKEN, transport=httpx.MockTransport(plane))
    yield client
    await client.aclose()


@pytest.fixture
def metrics():
    return Metrics()


async def delivered(store, plane, control, metrics, *, deliver=None, run=None) -> FakeAdapter:
    channel = manifest(deliver)
    await submitted(store, plane, control, metrics, channel)
    plane.run = COMPLETED_RUN if run is None else run
    adapter = FakeAdapter()
    await gateway(adapter, store, control, metrics, channel).poll_runs()
    return adapter


async def pressed(store, control, metrics, value: str, **kwargs) -> FakeAdapter:
    """Record and handle one press with a fresh gateway (a restart after the delivery)."""
    adapter = FakeAdapter()
    message = press(value, **kwargs)
    assert await store.record("ops", message)
    await gateway(adapter, store, control, metrics, manifest()).handle(message)
    assert await store.pending("ops") == []
    return adapter


async def test_completed_result_carries_the_rating_buttons_once_across_a_restart(
    store, plane, control, metrics
):
    adapter = await delivered(store, plane, control, metrics)
    restarted = FakeAdapter()
    again = ChannelStore(store.path)
    await gateway(restarted, again, control, metrics, manifest()).poll_runs()
    await again.close()

    assert adapter.sent == [
        OutboundMessage(chat="c1", reply_to="1", text="all good", buttons=BUTTONS)
    ]
    assert restarted.sent == []


async def test_prompt_without_result_delivery_sends_the_fixed_text(store, plane, control, metrics):
    adapter = await delivered(store, plane, control, metrics, deliver=["feedback_prompt"])

    assert adapter.sent == [
        OutboundMessage(chat="c1", reply_to="1", text=FEEDBACK_PROMPT_TEXT, buttons=BUTTONS)
    ]
    delivery = await store.run_delivery("ops", RUN)
    assert (delivery.kind, delivery.state) == ("feedback_prompt", SENT)


@pytest.mark.parametrize(
    ("deliver", "run", "sent"),
    [
        (["run_result", "run_failed"], COMPLETED_RUN, 1),
        (BOTH, {"status": "failed", "error": {"code": "GRAPH_002"}}, 1),
        (["feedback_prompt"], {"status": "failed"}, 0),
        (BOTH, {"status": "stopped"}, 0),
    ],
    ids=["undeclared", "failed", "failed-prompt-only", "stopped"],
)
async def test_no_buttons_unless_declared_and_completed(
    store, plane, control, metrics, deliver, run, sent
):
    adapter = await delivered(store, plane, control, metrics, deliver=deliver, run=run)

    assert [m.buttons for m in adapter.sent] == [()] * sent


@pytest.mark.parametrize("deliver", [BOTH, ["feedback_prompt"]], ids=["result", "prompt-only"])
@pytest.mark.parametrize("rating", ["up", "down"])
@pytest.mark.parametrize("user", ["u1", "u2"])
async def test_press_records_the_rating_and_confirms(
    store, plane, control, metrics, deliver, rating, user
):
    await delivered(store, plane, control, metrics, deliver=deliver)

    adapter = await pressed(store, control, metrics, f"rate-{rating}:{RUN}", user=user)

    assert plane.rated() == [{"rating": rating, "by": f"channel:ops:{user}"}]
    assert adapter.sent == [
        OutboundMessage(chat="c1", reply_to="1", text=f"Rating recorded: {rating}.")
    ]
    assert count(metrics, "inbound", "completed") == 2  # 제출한 메시지 + 눌림


async def test_press_outside_the_allow_list_is_denied_silently(store, plane, control, metrics):
    await delivered(store, plane, control, metrics)

    with capture_logs() as logs:
        adapter = await pressed(store, control, metrics, f"rate-up:{RUN}", user="stranger")

    assert plane.rated() == [] and adapter.sent == []
    assert count(metrics, "inbound", "denied") == 1
    assert [e["error_code"] for e in logs if "error_code" in e] == [ErrorCode.CHAN_001]


@pytest.mark.parametrize(
    ("value", "chat", "malformed"),
    [
        (f"rate-up:{RUN}", "c2", False),
        ("rate-up:ch-unknown", "c1", False),
        ("rate-up", "c1", True),
        ("rate-up:", "c1", True),
        (f"rate-up:{RUN} ", "c1", True),
        ("rate-up:a\nb", "c1", True),
    ],
    ids=["other-chat", "unknown-run", "no-run", "empty-run", "trailing-space", "control-char"],
)
async def test_untrusted_press_value_never_reaches_the_control_plane(
    store, plane, control, metrics, value, chat, malformed
):
    await delivered(store, plane, control, metrics)
    before = len(plane.requests)

    with capture_logs() as logs:
        adapter = await pressed(store, control, metrics, value, chat=chat)

    assert len(plane.requests) == before and adapter.sent == []
    assert count(metrics, "inbound", "failed") == 1
    (warning,) = [e for e in logs if e["log_level"] == "warning"]
    assert (warning["event"] == "channel rating button is malformed") is malformed
    assert "run_id" not in warning
    assert value not in repr(warning)


@pytest.mark.parametrize(
    ("kind", "state"),
    [(None, None), ("run_result", RETRY), ("run_result", CLOSED), ("run_failed", SENT)],
    ids=["watching", "retry", "retry-then-closed", "failure-notice"],
)
async def test_press_for_a_run_whose_result_was_not_delivered_is_refused(
    store, plane, control, metrics, kind, state
):
    await store.watch("ops", RUN, "c1", False, "1")
    if kind is not None:
        assert await store.mark_sending("ops", RUN, kind)
        await store.settle("ops", RUN, state)

    adapter = await pressed(store, control, metrics, f"rate-up:{RUN}")

    assert plane.requests == [] and adapter.sent == []
    assert count(metrics, "inbound", "failed") == 1


async def test_press_counts_when_the_send_result_was_unknown(store, plane, control, metrics):
    # 보냈는지 모르는 전달 (sending 에서 죽음) 의 버튼은 실제로 있을 수 있다
    await store.watch("ops", RUN, "c1", False, "1")
    assert await store.mark_sending("ops", RUN, "run_result")

    await pressed(store, control, metrics, f"rate-up:{RUN}")

    assert len(plane.rated()) == 1


@pytest.mark.parametrize(
    ("answer", "text", "level"),
    [
        (problem(404, ErrorCode.NF_001, ErrorCategory.NOT_FOUND),
         "This run does not take ratings.", "warning"),
        (httpx.Response(503, text="bad gateway"),
         "Your rating could not be recorded.", "error"),
        (httpx.ReadTimeout("slow"), "Your rating could not be recorded.", "error"),
    ],
    ids=["not-rated", "unavailable", "timeout"],
)  # fmt: skip
async def test_failed_rating_is_told_once_and_never_retried(
    store, plane, control, metrics, answer, text, level
):
    await delivered(store, plane, control, metrics)
    plane.rating_answer = answer

    with capture_logs() as logs:
        adapter = await pressed(store, control, metrics, f"rate-up:{RUN}")

    assert len(plane.rated()) == 1
    assert [m.text for m in adapter.sent] == [text]
    assert count(metrics, "inbound", "failed") == 1
    assert [e["log_level"] for e in logs if e.get("error_code")] == [level]


async def test_confirmation_waits_until_the_press_is_closed(
    store, plane, control, metrics, monkeypatch
):
    await delivered(store, plane, control, metrics)

    async def broken(*_: object) -> bool:
        raise AaestroError(category=ErrorCategory.STORAGE, code=ErrorCode.STOR_003, message="x")

    monkeypatch.setattr(store, "mark_done", broken)
    adapter = FakeAdapter()
    await gateway(adapter, store, control, metrics, manifest()).handle(press(f"rate-up:{RUN}"))

    assert len(plane.rated()) == 1 and adapter.sent == []


async def test_confirmation_send_failure_keeps_the_rating(store, plane, control, metrics):
    await delivered(store, plane, control, metrics)
    adapter = FakeAdapter()
    adapter.fail_send = RuntimeError("platform down")

    message = press(f"rate-up:{RUN}")
    assert await store.record("ops", message)

    await gateway(adapter, store, control, metrics, manifest()).handle(message)

    assert len(plane.rated()) == 1
    assert count(metrics, "outbound", "failed") == 1


async def test_gate_press_still_goes_to_the_decision_path(store, plane, control, metrics):
    await delivered(store, plane, control, metrics)

    with capture_logs() as logs:
        await pressed(store, control, metrics, f"approve:{RUN}", user="u2")

    assert plane.rated() == []
    assert "channel decision from a user outside the approvers" in {e["event"] for e in logs}
