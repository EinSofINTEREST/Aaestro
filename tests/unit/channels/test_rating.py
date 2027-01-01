"""Run ratings from a conversation — buttons on a completed run, comments by reply (#1092)."""

from __future__ import annotations

import dataclasses
import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from structlog.testing import capture_logs

from aaestro.channels.control_client import ControlClient
from aaestro.channels.gateway import (
    COMMENT_REFUSED_NOTICE,
    FEEDBACK_PROMPT_TEXT,
    PENDING_MAX_AGE_S,
    STORE_RETENTION,
    channel_message_id,
)
from aaestro.channels.platforms.base import Button, InboundMessage, OutboundMessage
from aaestro.channels.platforms.fake import FakeAdapter
from aaestro.channels.store import CLOSED, RETRY, SEND_FAILED, SENDING, SENT, ChannelStore
from aaestro.core.channel import ChannelManifest
from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.observability.metrics import Metrics
from tests.unit.channels.test_delivery import RunPlane, gateway, submitted
from tests.unit.channels.test_gate import press
from tests.unit.channels.test_gateway import TOKEN, FailingStore, count, message, problem

RUN = channel_message_id("ops", "c1:1")
BOTH = ["run_result", "run_failed", "feedback_prompt"]
BUTTONS = (Button("👍", f"rate-up:{RUN}"), Button("👎", f"rate-down:{RUN}"))
COMPLETED_RUN = {"status": "completed", "state": {"report": "all good"}}


def accepted(rating: str) -> str:
    return f"Rating recorded: {rating}. Reply to this message to add a comment."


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


async def rate_then_comment(adapter, channel, chat: str, reply_to: str, tmp_path) -> RatingPlane:
    """Drive a real adapter: its next message is a rating press, the one after it the reply."""
    plane = RatingPlane()
    control = ControlClient("http://control", TOKEN, transport=httpx.MockTransport(plane))
    store = ChannelStore(tmp_path / "real-adapter.db")
    await store.watch("ops", RUN, chat, False, reply_to)
    assert await store.mark_sending("ops", RUN, "run_result")
    await store.settle("ops", RUN, SENT)
    gate = gateway(adapter, store, control, Metrics(), channel)
    try:
        for _ in range(2):
            received = await adapter.receive()
            assert await store.record("ops", received)
            await gate.handle(received)
    finally:
        await control.aclose()
        await store.close()
    return plane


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
    assert adapter.sent == [OutboundMessage(chat="c1", reply_to="1", text=accepted(rating))]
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


@pytest.mark.parametrize("state", [SENDING, SENT, SEND_FAILED])
@pytest.mark.parametrize(
    ("late", "rated"), [(timedelta(0), 1), (timedelta(microseconds=1), 0)], ids=["due", "late"]
)
async def test_press_past_the_retention_is_refused_even_if_the_record_survives_the_prune(
    store, plane, control, metrics, state, late, rated
):
    sent_at = datetime.now(UTC)
    store.clock = lambda: sent_at
    # 오래 남은 pending 메시지가 끝난 전달 기록의 정리도 막는다 — sending 은 언제나 남는다
    assert await store.record("ops", message(key="c1:2"))
    await store.watch("ops", RUN, "c1", False, "1")
    assert await store.mark_sending("ops", RUN, "run_result")
    if state != SENDING:
        await store.settle("ops", RUN, state)
    store.clock = lambda: sent_at + STORE_RETENTION + late
    await store.prune("ops", STORE_RETENTION)
    assert await store.run_delivery("ops", RUN) is not None

    with capture_logs() as logs:
        adapter = await replied(store, control, metrics, press(f"rate-up:{RUN}"))

    assert len(plane.rated()) == rated and len(adapter.sent) == rated
    warnings = [e["event"] for e in logs if e["log_level"] == "warning"]
    refused = ["channel rating names a run this chat was not told about"]
    assert warnings == ([] if rated else refused)


@pytest.mark.parametrize(
    ("answer", "text", "level"),
    [
        (problem(404, ErrorCode.NF_001, ErrorCategory.NOT_FOUND),
         "This run does not take ratings.", "warning"),
        (httpx.Response(503, text="bad gateway"),
         "Your rating may not have been recorded.", "error"),
        (httpx.ReadTimeout("slow"), "Your rating may not have been recorded.", "error"),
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


async def test_unreadable_delivery_leaves_the_press_pending_until_it_is_rated(
    store, plane, control, metrics
):
    await delivered(store, plane, control, metrics)
    broken = FailingStore(store.path, "run_delivery")
    adapter = FakeAdapter()
    with capture_logs() as logs:
        await replied(broken, control, metrics, press(f"rate-up:{RUN}"), adapter=adapter)
    await broken.close()

    assert plane.rated() == [] and adapter.sent == []
    assert [e["event"] for e in logs if e["log_level"] == "error"] == [
        "channel run delivery not read, message left pending"
    ]
    (kept,) = await store.pending("ops")

    await gateway(adapter, store, control, metrics, manifest()).handle(kept)

    assert [r["rating"] for r in plane.rated()] == ["up"]
    assert [m.text for m in adapter.sent] == [accepted("up")]
    assert await store.pending("ops") == []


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


# --- 코멘트 답글 -----------------------------------------------------------------------------


BODY = "too long,\n\n  no   sources"
FOLDED = "too long, no sources"
PROMPT = "fake-1"  # 접수 회신의 메시지 id — `pressed` 의 첫 전송


def answer(text: str = BODY, *, to: str | None = PROMPT, **changes: object) -> InboundMessage:
    fields = {"delivery_key": "c1:9", "text": text, "reply_to": "9", "replied_to": to, **changes}
    return dataclasses.replace(message(), **fields)


async def replied(
    store, control, metrics, reply: InboundMessage, *, adapter: FakeAdapter | None = None
) -> FakeAdapter:
    adapter = adapter or FakeAdapter()
    assert await store.record("ops", reply)
    await gateway(adapter, store, control, metrics, manifest()).handle(reply)
    return adapter


@pytest.fixture
async def rated(store, plane, control, metrics):
    """u1 이 👎 를 눌러 접수 회신 (``fake-1``) 을 받은 상태."""
    await delivered(store, plane, control, metrics)
    adapter = await pressed(store, control, metrics, f"rate-down:{RUN}")
    assert [m.text for m in adapter.sent] == [accepted("down")]
    plane.requests.clear()
    return plane


async def test_reply_to_the_confirmation_becomes_a_comment_not_a_run(
    store, rated, control, metrics
):
    # 새 게이트웨이 · 새 저장소 연결 — 재시작 뒤와 같다
    reopened = ChannelStore(store.path)
    with capture_logs() as logs:
        first = await replied(reopened, control, metrics, answer())
        await replied(reopened, control, metrics, answer("again", delivery_key="c1:10"))
    await reopened.close()

    assert rated.rated() == [
        {"rating": "down", "by": "channel:ops:u1", "comment": FOLDED},
        {"rating": "down", "by": "channel:ops:u1", "comment": "again"},
    ]
    assert len(rated.requests) == 2  # 세션 호출이 없다
    assert first.sent == [OutboundMessage(chat="c1", reply_to="9", text="Comment recorded.")]
    assert "sources" not in repr(logs)
    recorded = [e for e in logs if e["event"] == "channel rating recorded"]
    assert [e["text_chars"] for e in recorded] == [len(BODY), len("again")]


@pytest.mark.parametrize(
    "reply",
    [
        answer(to=None),
        answer(to="the-result-message"),
        answer(chat="c2", session_key="c2"),  # 다른 대화의 같은 메시지 id
    ],
    ids=["not-a-reply", "other-message", "other-chat"],
)
async def test_any_other_message_still_goes_to_the_session(store, rated, control, metrics, reply):
    await replied(store, control, metrics, reply)

    assert rated.rated() == []
    (post,) = rated.posted()
    assert json.loads(post.content)["text"] == BODY


async def test_reply_from_outside_the_allow_list_is_denied_silently(store, rated, control, metrics):
    with capture_logs() as logs:
        adapter = await replied(store, control, metrics, answer(user="stranger"))

    assert rated.requests == [] and adapter.sent == []
    assert [e["error_code"] for e in logs if "error_code" in e] == [ErrorCode.CHAN_001]
    assert count(metrics, "inbound", "denied") == 1


async def test_reply_by_another_allowed_user_is_recorded_under_that_user(
    store, rated, control, metrics
):
    adapter = await replied(store, control, metrics, answer(user="u2"))

    assert rated.rated() == [{"rating": "down", "by": "channel:ops:u2", "comment": FOLDED}]
    assert len(rated.requests) == 1
    assert [m.text for m in adapter.sent] == ["Comment recorded."]


async def test_blank_comment_is_refused_without_a_call(store, rated, control, metrics):
    adapter = await replied(store, control, metrics, answer(" \n\t "))

    assert rated.requests == []
    assert [m.text for m in adapter.sent] == [COMMENT_REFUSED_NOTICE]


@pytest.mark.parametrize(
    ("result", "text", "level"),
    [
        (problem(400, ErrorCode.VAL_002, ErrorCategory.VALIDATION),
         "Your comment was not recorded: it must be at most 1000 characters without control "
         "characters.", "warning"),
        (problem(404, ErrorCode.NF_001, ErrorCategory.NOT_FOUND),
         "This run does not take ratings.", "warning"),
        (httpx.Response(503, text="bad gateway"),
         "Your comment may not have been recorded.", "error"),
        (httpx.ReadTimeout("slow"), "Your comment may not have been recorded.", "error"),
    ],
    ids=["invalid", "not-rated", "unavailable", "timeout"],
)  # fmt: skip
async def test_failed_comment_is_told_once_and_never_retried(
    store, rated, control, metrics, result, text, level
):
    rated.rating_answer = result

    with capture_logs() as logs:
        adapter = await replied(store, control, metrics, answer())

    assert len(rated.requests) == 1
    assert [m.text for m in adapter.sent] == [text]
    assert await store.pending("ops") == []
    assert [e["log_level"] for e in logs if e.get("error_code")] == [level]
    assert "sources" not in repr(logs)


async def test_unreadable_prompt_leaves_the_reply_pending_until_it_is_a_comment(
    store, rated, control, metrics
):
    broken = FailingStore(store.path, "rating_prompt")
    adapter = FakeAdapter()
    with capture_logs() as logs:
        await replied(broken, control, metrics, answer(), adapter=adapter)

    assert rated.requests == [] and adapter.sent == []
    assert [e["event"] for e in logs if e["log_level"] == "error"] == [
        "channel rating prompt not read, message left pending"
    ]
    (kept,) = await store.pending("ops")

    # 재처리는 저장소에서 읽은 메시지를 다시 처리한다
    await gateway(adapter, store, control, metrics, manifest()).handle(kept)
    await broken.close()

    assert [r["comment"] for r in rated.rated()] == [FOLDED]
    assert rated.posted() == [] and await store.pending("ops") == []


async def test_comment_pending_past_the_cap_is_closed_without_a_session(
    store, rated, control, metrics
):
    now = datetime.now(UTC)
    assert await store.record("ops", answer())
    store.clock = lambda: now + timedelta(seconds=PENDING_MAX_AGE_S + 60)
    adapter = FakeAdapter()

    await gateway(adapter, store, control, metrics, manifest()).retry_pending()

    assert rated.requests == []
    assert await store.pending("ops") == []
    assert count(metrics, "inbound", "failed") == 1


async def test_platform_without_nested_replies_confirms_at_the_top_level(
    store, plane, control, metrics
):
    await delivered(store, plane, control, metrics)
    flat = FakeAdapter(replies_nest=False)
    await replied(store, control, metrics, press(f"rate-up:{RUN}"), adapter=flat)
    plane.rating_answer = httpx.Response(503, text="bad gateway")
    failed = press(f"rate-up:{RUN}", key="c1:cb2")
    await replied(store, control, metrics, failed, adapter=flat)
    plane.rating_answer = None
    await replied(store, control, metrics, answer(), adapter=flat)

    # 접수만 최상위다 — 답글을 달 자리가 필요한 회신은 그것뿐이다
    assert [(m.reply_to, m.text) for m in flat.sent] == [
        (None, accepted("up")),
        ("1", "Your rating may not have been recorded."),
        ("9", "Comment recorded."),
    ]
    assert plane.rated()[-1]["comment"] == FOLDED


async def test_unrecorded_prompt_only_warns_and_the_reply_is_a_request(
    store, plane, control, metrics
):
    await delivered(store, plane, control, metrics)
    broken = FailingStore(store.path, "add_rating_prompt")
    with capture_logs() as logs:
        adapter = await replied(broken, control, metrics, press(f"rate-up:{RUN}"))
    await broken.close()

    assert [m.text for m in adapter.sent] == [accepted("up")]
    assert count(metrics, "outbound", "failed") == 0
    (warning,) = [e for e in logs if e["log_level"] == "warning"]
    assert warning["event"] == "channel rating prompt not recorded"

    posts = len(plane.posted())
    await replied(store, control, metrics, answer())
    assert len(plane.posted()) == posts + 1 and len(plane.rated()) == 1
