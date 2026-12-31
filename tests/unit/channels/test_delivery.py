"""Channel run delivery — a submitted run's end goes to its conversation at most once (#1081)."""

from __future__ import annotations

import asyncio
import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from structlog.testing import capture_logs

from aaestro.channels.control_client import ControlClient
from aaestro.channels.gateway import (
    FAILURE_NOTICE,
    RESULT_MISSING_NOTICE,
    STORE_PRUNE_INTERVAL_S,
    STORE_RETENTION,
    TRUNCATED_MARK,
    Gateway,
    channel_message_id,
    surely_not_received,
)
from aaestro.channels.platforms.base import OutboundMessage
from aaestro.channels.platforms.fake import FakeAdapter
from aaestro.channels.platforms.slack import MAX_TEXT_CHARS, SlackAdapter
from aaestro.channels.platforms.telegram import MAX_TEXT_UNITS, TelegramAdapter
from aaestro.channels.store import ChannelStore
from aaestro.core.channel import ChannelManifest
from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.observability.metrics import Metrics
from tests.fixtures.waiting import until
from tests.unit.channels.test_gateway import (
    TOKEN,
    ControlPlane,
    FailingStore,
    count,
    message,
    no_sleep,
    problem,
    running,
)

# mock 의 graph 세션은 메시지의 message_id 를 run id 로 쓴다
RUN = channel_message_id("ops", "c1:1")
FAILED_TEXT = "The request could not be completed{code}."


def manifest(deliver: list[str] | None = None, chat: str = "c1") -> ChannelManifest:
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
                        "match": {"chat": chat},
                        "target": {"graph": "triage", "input_key": "query",
                                   "result_key": "report"},
                        "deliver": ["run_result", "run_failed"] if deliver is None else deliver,
                    },
                ],
                "users": {"allow": ["u1"]},
            },
        }
    )  # fmt: skip


class RunPlane(ControlPlane):
    """Mock control plane that also answers ``GET /v1/runs/{id}``."""

    def __init__(self) -> None:
        super().__init__()
        self.run: dict[str, object] = {"status": "running"}
        self.run_answer: httpx.Response | None = None
        self.run_gate: asyncio.Event | None = None
        self.answers: dict[str, httpx.Response] = {}  # run id 별 답 — run_answer 보다 먼저

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path.startswith("/v1/runs/"):
            self.requests.append(request)
            if self.run_gate is not None:
                await self.run_gate.wait()
            run_id = request.url.path.split("/")[3]
            return self.answers.get(run_id) or self.run_answer or httpx.Response(200, json=self.run)
        return await super().__call__(request)


@pytest.fixture
async def store(tmp_path):
    store = ChannelStore(tmp_path / "channels.db")
    yield store
    await store.close()


@pytest.fixture
async def plane():
    return RunPlane()


@pytest.fixture
async def control(plane):
    client = ControlClient("http://control", TOKEN, transport=httpx.MockTransport(plane))
    yield client
    await client.aclose()


@pytest.fixture
def metrics():
    return Metrics()


async def next_poll(_: float) -> None:
    # 실제로 기다리지 않되 다른 태스크에 차례를 넘긴다
    await asyncio.sleep(0)


def gateway(adapter, store, control, metrics, channel=None) -> Gateway:
    return Gateway(
        channel or manifest(), adapter, store, control, metrics,
        sleep=no_sleep, poll_sleep=next_poll,
    )  # fmt: skip


async def submitted(store, plane, control, metrics, channel=None) -> None:
    """Submit ``c1:1`` through a running gateway, leaving its run watched."""
    adapter = FakeAdapter([message()])
    async with running(gateway(adapter, store, control, metrics, channel)):
        await until(lambda: count(metrics, "inbound", "completed") == 1)


def run_gets(plane: RunPlane) -> int:
    return len(plane.paths("GET", f"/v1/runs/{RUN}"))


async def test_completed_run_result_is_sent_once_and_not_after_restart(
    store, plane, control, metrics
):
    await submitted(store, plane, control, metrics)
    plane.run = {"status": "completed", "state": {"report": "all good"}}
    adapter = FakeAdapter()

    await gateway(adapter, store, control, metrics).poll_runs()
    await gateway(adapter, store, control, metrics).poll_runs()
    restarted = FakeAdapter()
    await gateway(restarted, ChannelStore(store.path), control, metrics).poll_runs()

    assert adapter.sent == [OutboundMessage(chat="c1", reply_to="1", text="all good")]
    assert restarted.sent == []
    assert count(metrics, "outbound", "completed") == 1


async def test_running_run_is_polled_without_sending(store, plane, control, metrics):
    await submitted(store, plane, control, metrics)
    adapter = FakeAdapter()

    await gateway(adapter, store, control, metrics).poll_runs()
    await gateway(adapter, store, control, metrics).poll_runs()

    assert adapter.sent == []
    assert run_gets(plane) >= 2


@pytest.mark.parametrize(
    ("state", "text"),
    [
        ({"report": {"items": [1]}}, '{"items": [1]}'),
        ({}, RESULT_MISSING_NOTICE),
        (None, RESULT_MISSING_NOTICE),
        ({"report": None}, RESULT_MISSING_NOTICE),
    ],
)
async def test_completed_run_text_is_plain(store, plane, control, metrics, state, text):
    await submitted(store, plane, control, metrics)
    plane.run = {"status": "completed", "state": state}
    adapter = FakeAdapter()

    await gateway(adapter, store, control, metrics).poll_runs()

    assert [m.text for m in adapter.sent] == [text]


async def test_long_result_is_cut_with_a_plain_mark(store, plane, control, metrics):
    await submitted(store, plane, control, metrics)
    plane.run = {"status": "completed", "state": {"report": "가" * 110}}
    adapter = FakeAdapter(max_chars=100)

    await gateway(adapter, store, control, metrics).poll_runs()

    (sent,) = adapter.sent
    assert sent.text == "가" * (100 - len(TRUNCATED_MARK)) + TRUNCATED_MARK


@pytest.mark.parametrize(
    ("code", "shown"), [("GRAPH_002", " (GRAPH_002)"), ("EVIL<b>_9", ""), (None, "")]
)
async def test_failed_run_sends_only_known_error_code(store, plane, control, metrics, code, shown):
    await submitted(store, plane, control, metrics)
    error = {"code": code, "message": "secret detail", "details": {"x": "y"}}
    plane.run = {"status": "failed", "state": {}, "error": error}
    adapter = FakeAdapter()

    await gateway(adapter, store, control, metrics).poll_runs()

    assert [m.text for m in adapter.sent] == [FAILED_TEXT.format(code=shown)]


@pytest.mark.parametrize(
    ("deliver", "status"),
    [(["run_failed"], "completed"), (["run_result"], "failed")],
)
async def test_kind_not_in_deliver_is_not_sent_and_watch_ends(
    store, plane, control, metrics, deliver, status
):
    channel = manifest(deliver)
    await submitted(store, plane, control, metrics, channel)
    plane.run = {"status": status, "state": {"report": "x"}, "error": {"code": "GRAPH_002"}}
    adapter = FakeAdapter()

    await gateway(adapter, store, control, metrics, channel).poll_runs()
    before = run_gets(plane)
    await gateway(adapter, store, control, metrics, channel).poll_runs()

    assert adapter.sent == []
    assert run_gets(plane) == before


async def test_binding_without_deliver_does_not_watch(store, plane, control, metrics):
    channel = manifest([])
    await submitted(store, plane, control, metrics, channel)

    await gateway(FakeAdapter(), store, control, metrics, channel).poll_runs()

    assert run_gets(plane) == 0


@pytest.mark.parametrize("status", ["stopped", "halted"])
async def test_stopped_run_is_not_sent(store, plane, control, metrics, status):
    await submitted(store, plane, control, metrics)
    plane.run = {"status": status}
    adapter = FakeAdapter()
    before = run_gets(plane)

    await gateway(adapter, store, control, metrics).poll_runs()
    await gateway(adapter, store, control, metrics).poll_runs()

    assert adapter.sent == []
    assert run_gets(plane) == before + 1


async def test_sending_mark_failure_sends_nothing(store, plane, control, metrics, monkeypatch):
    await submitted(store, plane, control, metrics)
    plane.run = {"status": "completed", "state": {"report": "all good"}}

    async def broken(*_: object) -> bool:
        raise AaestroError(category=ErrorCategory.STORAGE, code=ErrorCode.STOR_003, message="x")

    monkeypatch.setattr(store, "mark_sending", broken)
    adapter = FakeAdapter()

    await gateway(adapter, store, control, metrics).poll_runs()

    assert adapter.sent == []


async def test_restart_does_not_resend_a_send_left_in_flight(store, plane, control, metrics):
    await submitted(store, plane, control, metrics)
    # 앞선 프로세스가 sending 을 쓰고 전송 도중 (또는 직후) 죽었다
    assert await store.mark_sending("ops", RUN, "run_result")
    plane.run = {"status": "completed", "state": {"report": "all good"}}
    adapter = FakeAdapter()

    await gateway(adapter, ChannelStore(store.path), control, metrics).poll_runs()

    assert adapter.sent == []


def send_error(code: ErrorCode, cause: str | None = None) -> AaestroError:
    details = {} if cause is None else {"cause": cause}
    return AaestroError(category=ErrorCategory.NETWORK, code=code, message="x",
                        retryable=True, details=details)  # fmt: skip


@pytest.mark.parametrize(
    ("failure", "resent"),
    [
        (send_error(ErrorCode.CHAN_002), True),
        (send_error(ErrorCode.NET_001, "ConnectError"), True),
        (send_error(ErrorCode.NET_002, "ConnectTimeout"), True),
        (send_error(ErrorCode.NET_002, "ReadTimeout"), False),
        (send_error(ErrorCode.NET_001, "ReadError"), False),
        (send_error(ErrorCode.NET_001), False),
        (send_error(ErrorCode.VAL_002), False),
        (RuntimeError("boom"), False),
    ],
)
async def test_only_surely_unreceived_sends_are_resent_next_cycle(
    store, plane, control, metrics, failure, resent
):
    await submitted(store, plane, control, metrics)
    plane.run = {"status": "completed", "state": {"report": "all good"}}
    adapter = FakeAdapter()
    adapter.fail_send = failure

    await gateway(adapter, store, control, metrics).poll_runs()
    adapter.fail_send = None
    await gateway(adapter, store, control, metrics).poll_runs()
    await gateway(adapter, store, control, metrics).poll_runs()

    assert len(adapter.sent) == (1 if resent else 0)
    assert surely_not_received(failure) is resent
    assert count(metrics, "outbound", "failed") == 1


async def test_unknown_run_ends_the_watch(store, plane, control, metrics):
    await submitted(store, plane, control, metrics)
    plane.run_answer = problem(404, ErrorCode.NF_001, ErrorCategory.NOT_FOUND)
    before = run_gets(plane)

    await gateway(FakeAdapter(), store, control, metrics).poll_runs()
    await gateway(FakeAdapter(), store, control, metrics).poll_runs()

    assert run_gets(plane) == before + 1


async def test_unavailable_control_plane_warns_and_retries_next_cycle(
    store, plane, control, metrics
):
    await submitted(store, plane, control, metrics)
    plane.run_answer = httpx.Response(503, text="bad gateway")
    adapter = FakeAdapter()

    with capture_logs() as logs:
        await gateway(adapter, store, control, metrics).poll_runs()
    plane.run_answer = None
    plane.run = {"status": "completed", "state": {"report": "all good"}}
    await gateway(adapter, store, control, metrics).poll_runs()

    (warning,) = [e for e in logs if e["event"] == "channel run delivery check failed"]
    assert warning["log_level"] == "warning"
    assert warning["error_code"] == ErrorCode.NET_001
    assert [m.text for m in adapter.sent] == ["all good"]


async def test_hanging_control_plane_does_not_stop_inbound(store, plane, control, metrics):
    await submitted(store, plane, control, metrics)
    plane.run_gate = asyncio.Event()  # run 조회가 답하지 않는다
    adapter = FakeAdapter()
    gw = gateway(adapter, store, control, metrics)
    before = run_gets(plane)  # 제출한 게이트웨이의 감시 루프가 몇 번 물었는지는 정해져 있지 않다

    async with running(gw):
        await until(lambda: run_gets(plane) > before)
        adapter.push(message("c1:2"))
        await until(lambda: count(metrics, "inbound", "completed") == 2)

    assert len(plane.posted()) == 2


async def test_running_gateway_delivers_from_its_watch_task(store, plane, control, metrics):
    plane.run = {"status": "completed", "state": {"report": "all good"}}
    adapter = FakeAdapter([message()])

    async with running(gateway(adapter, store, control, metrics)):
        await until(lambda: len(adapter.sent) == 1)

    assert adapter.sent[0].text == "all good"
    assert json.loads(plane.posted()[0].content)["message_id"] == RUN


def test_control_plane_never_imports_the_channel_gateway():
    """The control plane does not call channels, so a dead gateway cannot stop a run.

    control plane 은 채널을 부르지 않는다 — 채널 패키지를 import 하는 모듈이 채널 밖에 없다.
    """
    src = Path(__file__).resolve().parents[3] / "src" / "aaestro"
    importers = [
        path.relative_to(src).as_posix()
        for path in src.rglob("*.py")
        if "channels" not in path.relative_to(src).parts
        and re.search(r"aaestro\.channels|from aaestro import channels", path.read_text())
    ]

    assert importers == []


def raising(err: type[httpx.TransportError]):
    def handler(request: httpx.Request) -> httpx.Response:
        raise err("boom", request=request)

    return handler


def answering(response: httpx.Response):
    return lambda request: response


SEND_OUTCOMES = [
    (raising(httpx.ConnectError), True),
    (raising(httpx.ConnectTimeout), True),
    (raising(httpx.ReadTimeout), False),
    (raising(httpx.ReadError), False),
]


@pytest.mark.parametrize(
    ("handler", "resent"),
    [
        *SEND_OUTCOMES,
        (answering(httpx.Response(429, json={"ok": False, "error": "ratelimited"})), True),
    ],
)
async def test_slack_send_failure_classification_matches_surely_not_received(handler, resent):
    """재전송 판정이 실제 adapter 의 cause · code 계약에 묶여 있다 — adapter 가 바꾸면 깨진다."""
    adapter = SlackAdapter(
        "xapp-1-x",
        "xoxb-x",
        transport=httpx.MockTransport(handler),
        api_base="http://slack.test/api",
    )
    with pytest.raises(AaestroError) as caught:
        await adapter.send(OutboundMessage(chat="C1", reply_to=None, text="hi"))
    await adapter.close()

    assert surely_not_received(caught.value) is resent


@pytest.mark.parametrize(
    ("handler", "resent"),
    [
        *SEND_OUTCOMES,
        (
            answering(
                httpx.Response(
                    429,
                    json={
                        "ok": False,
                        "error_code": 429,
                        "description": "too many",
                        "parameters": {"retry_after": 3},
                    },
                )
            ),  # fmt: skip
            True,
        ),
    ],
)
async def test_telegram_send_failure_classification_matches_surely_not_received(handler, resent):
    adapter = TelegramAdapter("123:TOKEN", channel="ops", transport=httpx.MockTransport(handler))
    with pytest.raises(AaestroError) as caught:
        await adapter.send(OutboundMessage(chat="123", reply_to=None, text="hi"))
    await adapter.close()

    assert surely_not_received(caught.value) is resent


async def test_watch_failure_after_submit_leaves_message_pending_and_restart_delivers_once(
    store, plane, control, metrics, monkeypatch
):
    real_watch = store.watch
    calls = 0

    async def flaky_watch(*args: object) -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise AaestroError(
                category=ErrorCategory.STORAGE, code=ErrorCode.STOR_003, message="x", retryable=True
            )
        await real_watch(*args)

    monkeypatch.setattr(store, "watch", flaky_watch)
    adapter = FakeAdapter([message()])
    with capture_logs() as logs:
        async with running(gateway(adapter, store, control, metrics)):
            await until(lambda: calls == 1)
            await asyncio.sleep(0)

    assert [m.delivery_key for m in await store.pending("ops")] == ["c1:1"]
    assert adapter.sent == []
    (error,) = [
        e for e in logs if e["event"] == "channel delivery not recorded, message left pending"
    ]
    assert error["log_level"] == "error"
    assert error["error_code"] == ErrorCode.STOR_003

    # 재시작 — 같은 message_id 로 다시 보내 같은 턴 (같은 run) 을 받고 감시를 만든다
    plane.run = {"status": "completed", "state": {"report": "all good"}}
    restarted = FakeAdapter()
    async with running(gateway(restarted, ChannelStore(store.path), control, metrics)):
        await until(lambda: len(restarted.sent) == 1)
    await gateway(restarted, ChannelStore(store.path), control, metrics).poll_runs()

    assert [m.text for m in restarted.sent] == ["all good"]
    assert len(plane.posted()) == 2
    assert len(plane.sessions["s-1"]["turns"]) == 1


class Recording:
    """Platform API double that keeps the text each send carried."""

    def __init__(self) -> None:
        self.texts: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.texts.append(json.loads(request.content)["text"])
        return httpx.Response(200, json={"ok": True, "ts": "1.2", "result": {"message_id": 7}})


def telegram_adapter(api: Recording) -> TelegramAdapter:
    return TelegramAdapter("123:TOKEN", channel="ops", transport=httpx.MockTransport(api))


def slack_adapter(api: Recording) -> SlackAdapter:
    return SlackAdapter(
        "xapp-1-x", "xoxb-x", transport=httpx.MockTransport(api), api_base="http://slack.test/api"
    )


def utf16_units(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


async def deliver_through(adapter, store, plane, control, metrics, result: str) -> None:
    """결과 하나를 실제 adapter 로 보내고 플랫폼에 실린 본문을 돌려준다."""
    # Telegram 은 정수 chat id 만 받는다 — 감시를 직접 적고 그 chat 에 맞는 선언으로 돈다
    await store.watch("ops", RUN, "123", False, "1")
    plane.run = {"status": "completed", "state": {"report": result}}
    await gateway(adapter, store, control, metrics, manifest(chat="123")).poll_runs()
    await adapter.close()
    assert count(metrics, "outbound", "completed") == 1


async def test_telegram_emoji_result_keeps_the_mark_within_utf16_limit(
    store, plane, control, metrics
):
    api = Recording()
    await deliver_through(telegram_adapter(api), store, plane, control, metrics, "😀" * 3000)

    (text,) = api.texts
    assert text.endswith(TRUNCATED_MARK)
    assert utf16_units(text) <= MAX_TEXT_UNITS
    assert (
        utf16_units(text) > MAX_TEXT_UNITS - 2
    )  # 가장 긴 접두사 — 이모지 하나 (2 단위) 미만만 남는다


async def test_slack_markup_heavy_result_keeps_the_mark_after_escaping(
    store, plane, control, metrics
):
    api = Recording()
    await deliver_through(slack_adapter(api), store, plane, control, metrics, "&<>" * 1200)

    (text,) = api.texts
    assert text.endswith(TRUNCATED_MARK)
    assert len(text) <= MAX_TEXT_CHARS


@pytest.mark.parametrize(
    ("make", "result", "cut"),
    [
        (telegram_adapter, "😀" * (MAX_TEXT_UNITS // 2), False),
        (telegram_adapter, "😀" * (MAX_TEXT_UNITS // 2) + "a", True),
        (slack_adapter, "&" + "a" * (MAX_TEXT_CHARS - 5), False),
        (slack_adapter, "&" + "a" * (MAX_TEXT_CHARS - 4), True),
    ],
)
async def test_result_at_the_platform_limit_is_sent_whole_and_one_more_is_marked(
    store, plane, control, metrics, make, result, cut
):
    api = Recording()
    await deliver_through(make(api), store, plane, control, metrics, result)

    (text,) = api.texts
    if cut:
        assert text.endswith(TRUNCATED_MARK)
    else:
        assert text == result.replace("&", "&amp;")


def test_fixed_notices_fit_every_platform():
    """고정 문구는 어느 플랫폼 한도보다 짧다 — 자를 일이 없다."""
    longest = max(RESULT_MISSING_NOTICE, FAILURE_NOTICE.format(code=" (INTERNAL_001)"), key=len)
    for adapter in (telegram_adapter(Recording()), slack_adapter(Recording())):
        assert adapter.fits(longest)


class Ticks:
    """손으로 움직이는 monotonic 시계."""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def ticking_gateway(adapter, store, control, metrics, ticks: Ticks) -> Gateway:
    return Gateway(
        manifest(), adapter, store, control, metrics,
        sleep=no_sleep, poll_sleep=next_poll, clock=ticks,
    )  # fmt: skip


async def tick(gateway: Gateway, ticks: Ticks, until_s: float) -> None:
    """5초 주기로 ``until_s`` 까지 (포함) poll 한다."""
    while ticks.now <= until_s:
        await gateway.poll_runs()
        ticks.now += 5.0


async def test_poll_runs_long_lived_run_backs_off_to_a_minute_and_new_run_does_not(
    store, plane, control, metrics
):
    await submitted(store, plane, control, metrics)
    ticks = Ticks()
    gw = ticking_gateway(FakeAdapter(), store, control, metrics, ticks)
    other = "ch-other"
    per_tick: dict[str, dict[float, int]] = {RUN: {}, other: {}}

    async def step() -> None:
        before = {r: len(plane.paths("GET", f"/v1/runs/{r}")) for r in per_tick}
        await gw.poll_runs()
        for r in per_tick:
            per_tick[r][ticks.now] = len(plane.paths("GET", f"/v1/runs/{r}")) - before[r]
        ticks.now += 5.0

    while ticks.now <= 250:
        if ticks.now == 100:
            await store.watch("ops", other, "c1", False, "9")
        await step()

    polled = [t for t, n in per_tick[RUN].items() if n]
    assert polled == [*(float(t) for t in range(0, 60, 5)), 60.0, 70.0, 90.0, 130.0, 190.0, 250.0]
    # 새로 감시를 시작한 run 은 자기 감시 시작부터 센다 — 100 초에 시작해 60 초 동안 매 주기
    fresh = [t for t, n in per_tick[other].items() if n]
    assert fresh[:12] == [float(t) for t in range(100, 160, 5)]
    assert fresh[12:15] == [160.0, 170.0, 190.0]


async def test_poll_runs_backed_off_run_still_delivers_its_result_within_a_minute(
    store, plane, control, metrics
):
    await submitted(store, plane, control, metrics)
    ticks = Ticks()
    adapter = FakeAdapter()
    gw = ticking_gateway(adapter, store, control, metrics, ticks)
    await tick(gw, ticks, 250)  # 마지막 조회는 250 초, 다음은 310 초
    plane.run = {"status": "completed", "state": {"report": "all good"}}

    await tick(gw, ticks, 305)
    assert adapter.sent == []
    await tick(gw, ticks, 310)

    assert [m.text for m in adapter.sent] == ["all good"]


async def test_poll_runs_failing_poll_still_advances_the_interval(store, plane, control, metrics):
    await submitted(store, plane, control, metrics)
    plane.run_answer = httpx.Response(503, text="bad gateway")
    ticks = Ticks()
    gw = ticking_gateway(FakeAdapter(), store, control, metrics, ticks)

    with capture_logs() as logs:
        await tick(gw, ticks, 95)

    failures = [e for e in logs if e["event"] == "channel run delivery check failed"]
    assert len(failures) == 12 + 3  # 0..55 매 주기, 그 뒤 60 · 70 · 90 — 실패해도 간격은 늘어난다


class StopWatchError(Exception):
    """감시 루프를 정해진 시각에 멈추는 신호."""


async def watch_until(gw: Gateway, ticks: Ticks, limit: float) -> None:
    async def sleep(seconds: float) -> None:
        ticks.now += seconds
        if ticks.now >= limit:
            raise StopWatchError
        await asyncio.sleep(0)

    gw._poll_sleep = sleep
    with pytest.raises(StopWatchError):
        await gw._watch_runs()


def spy_prune(store: ChannelStore, calls: list[tuple[str, object]], failure=None) -> None:
    real = store.prune

    async def prune(channel, retention):
        calls.append((channel, retention))
        if failure is not None:
            raise failure
        return await real(channel, retention)

    store.prune = prune  # type: ignore[method-assign]


async def test_watch_runs_prunes_right_after_start_then_once_per_interval(
    store, plane, control, metrics
):
    ticks = Ticks()
    calls: list[tuple[str, object]] = []
    spy_prune(store, calls)
    gw = ticking_gateway(FakeAdapter(), store, control, metrics, ticks)

    await watch_until(gw, ticks, 5.0)
    assert calls == [("ops", STORE_RETENTION)]
    await watch_until(gw, ticks, STORE_PRUNE_INTERVAL_S - 5.0)
    assert len(calls) == 1
    await watch_until(gw, ticks, STORE_PRUNE_INTERVAL_S + 10.0)
    assert len(calls) == 2


async def test_watch_runs_prune_failure_is_logged_and_watching_goes_on(
    store, plane, control, metrics
):
    await submitted(store, plane, control, metrics)
    plane.run = {"status": "completed", "state": {"report": "all good"}}
    failure = AaestroError(category=ErrorCategory.STORAGE, code=ErrorCode.STOR_003, message="x")
    spy_prune(store, [], failure)
    adapter = FakeAdapter()
    ticks = Ticks()

    with capture_logs() as logs:
        await watch_until(ticking_gateway(adapter, store, control, metrics, ticks), ticks, 5.0)

    (warning,) = [e for e in logs if e["event"] == "channel store prune failed"]
    assert warning["log_level"] == "warning" and warning["error_code"] == ErrorCode.STOR_003
    assert [m.text for m in adapter.sent] == ["all good"]


async def test_prune_store_logs_counts_only_when_something_was_deleted(
    store, plane, control, metrics
):
    gw = ticking_gateway(FakeAdapter(), store, control, metrics, Ticks())

    with capture_logs() as logs:
        await gw.prune_store()
    assert [e for e in logs if e["event"] == "channel store pruned"] == []

    async def deleted(channel, retention):
        return 2, 3, 4, 5, 6, 7

    store.prune = deleted  # type: ignore[method-assign]
    with capture_logs() as logs:
        await gw.prune_store()
    (info,) = [e for e in logs if e["event"] == "channel store pruned"]
    assert (info["inbox"], info["run_deliveries"], info["gate_notices"]) == (2, 3, 4)
    assert (info["turn_watches"], info["session_map"]) == (5, 6)
    assert info["rating_prompts"] == 7


async def test_prune_keeps_the_delivery_of_a_still_pending_message_so_restart_does_not_resend(
    tmp_path, plane, control, metrics
):
    now = [datetime(2026, 12, 9, tzinfo=UTC)]
    broken = FailingStore(tmp_path / "c.db", "mark_done")
    broken.clock = lambda: now[0]
    adapter = FakeAdapter()
    await broken.record("ops", message())
    # 제출은 되고 watch 도 기록되지만 mark_done 이 실패해 inbox 가 pending 으로 남는다
    await gateway(adapter, broken, control, metrics).handle(message())
    plane.run = {"status": "completed", "state": {"report": "all good"}}
    await gateway(adapter, broken, control, metrics).poll_runs()
    assert [m.text for m in adapter.sent] == ["all good"]
    now[0] += STORE_RETENTION + timedelta(seconds=1)

    await broken.prune("ops", STORE_RETENTION)

    # 재시작 — pending 복구가 같은 message_id 로 다시 보내 같은 턴을 받는다
    restarted = ChannelStore(broken.path)
    gw = gateway(adapter, restarted, control, metrics)
    for pending in await restarted.pending("ops"):
        await gw.handle(pending)
    await gw.poll_runs()
    assert [m.text for m in adapter.sent] == ["all good"]
    await restarted.close()
    await broken.close()


# --- qa 1회차 (#1166) — run 기록 전의 run id · 사라진 run · 사라진 세션 ------------------------

UNAUTHORIZED = httpx.Response(401, json={"detail": "unauthorized"})


async def queued_turn(store, plane, control, metrics) -> None:
    """``c1:1`` 을 큐에 선 턴으로 남긴다 — mock 의 턴은 run id 를 이미 싣고 있다."""
    plane.result = "queued"
    # 제출하는 게이트웨이의 감시 루프가 먼저 run 감시로 옮기지 않게 run 은 보이지 않게 둔다
    plane.run_answer = UNAUTHORIZED
    await submitted(store, plane, control, metrics)
    assert len(await store.watched_turns("ops")) == 1


async def test_turn_run_id_not_yet_visible_keeps_the_turn_watch(store, plane, control, metrics):
    await queued_turn(store, plane, control, metrics)
    adapter = FakeAdapter()  # 턴에 run id 는 있지만 run 기록이 아직 없다 (채널 토큰에 401)

    await gateway(adapter, store, control, metrics).poll_runs()
    assert len(await store.watched_turns("ops")) == 1
    assert await store.watched("ops") == []

    plane.run_answer = None
    plane.run = {"status": "completed", "state": {"report": "all good"}}
    await gateway(adapter, store, control, metrics).poll_runs()
    await gateway(adapter, store, control, metrics).poll_runs()

    assert await store.watched_turns("ops") == []
    assert [m.text for m in adapter.sent] == ["all good"]


async def test_watched_run_answered_401_is_closed_when_another_watch_answers(
    store, plane, control, metrics
):
    await submitted(store, plane, control, metrics)
    await store.watch("ops", "ch-ok", "c1", False, "9")
    plane.answers[RUN] = UNAUTHORIZED  # 다른 감시는 답하므로 토큰 문제가 아니라 사라진 run 이다

    with capture_logs() as logs:
        await gateway(FakeAdapter(), store, control, metrics).poll_runs()

    assert [w.run_id for w in await store.watched("ops")] == ["ch-ok"]
    assert any(e["event"] == "channel run is unknown to the control plane" for e in logs)


async def test_cycle_where_every_watch_is_refused_closes_nothing_and_delivers_after_the_fix(
    store, plane, control, metrics
):
    """채널 토큰이 틀리면 모든 감시가 401 이다 — 닫지 않고 토큰을 고친 뒤 결과를 보낸다."""
    await submitted(store, plane, control, metrics)
    await store.watch_turn("ops", "s-1", 1, "c1", False, "1")
    plane.run_answer = UNAUTHORIZED

    async def refused(session_id: str) -> dict[str, object]:
        raise AaestroError(category=ErrorCategory.FORBIDDEN, code=ErrorCode.ACC_001,
                           message="refused", details={"http_status": "401"})  # fmt: skip

    real_get_session = control.get_session
    control.get_session = refused  # type: ignore[method-assign]
    adapter = FakeAdapter()
    with capture_logs() as logs:
        await gateway(adapter, store, control, metrics).poll_runs()

    assert [w.run_id for w in await store.watched("ops")] == [RUN]
    assert len(await store.watched_turns("ops")) == 1
    (error,) = [
        e for e in logs if e["event"] == "channel token refused for every watch, nothing closed"
    ]
    assert (error["log_level"], error["error_code"]) == ("error", ErrorCode.ACC_001)

    control.get_session = real_get_session  # type: ignore[method-assign]
    plane.run_answer = None
    plane.run = {"status": "completed", "state": {"report": "all good"}}
    await gateway(adapter, store, control, metrics).poll_runs()

    assert [m.text for m in adapter.sent] == ["all good"]


async def test_turn_watch_of_a_session_answered_401_is_closed(
    store, plane, control, metrics, monkeypatch
):
    await queued_turn(store, plane, control, metrics)

    async def gone(session_id: str) -> dict[str, object]:
        raise AaestroError(category=ErrorCategory.FORBIDDEN, code=ErrorCode.ACC_001,
                           message="refused", details={"http_status": "401"})  # fmt: skip

    monkeypatch.setattr(control, "get_session", gone)
    plane.run_answer = None  # 다른 감시 (run) 는 답한다
    await store.watch("ops", "ch-ok", "c1", False, "9")
    adapter = FakeAdapter()
    await gateway(adapter, store, control, metrics).poll_runs()

    assert await store.watched_turns("ops") == []
    assert [w.run_id for w in await store.watched("ops")] == ["ch-ok"]
    assert adapter.sent == []


@pytest.mark.parametrize(
    ("auth", "closed"),
    [
        (httpx.Response(204), True),
        (httpx.Response(401, json={"detail": "unauthorized"}), False),
        (httpx.Response(503, text="down"), False),
        # 앞단 프록시 페이지는 근거가 아니다
        (httpx.Response(200, text="<html>proxy</html>"), False),
    ],
    ids=["204", "401", "503", "proxy-200"],
)
async def test_lone_watch_answered_401_is_closed_only_when_the_auth_check_succeeds(
    store, plane, control, metrics, auth, closed
):
    """감시가 하나뿐이어도 인증 확인이 204 면 사라진 run 으로 닫는다 — 그 밖의 답이면 닫지
    않는다."""
    await submitted(store, plane, control, metrics)
    plane.answers[RUN] = UNAUTHORIZED
    plane.auth = auth

    await gateway(FakeAdapter(), store, control, metrics).poll_runs()

    assert (await store.watched("ops") == []) is closed
    assert len(plane.paths("GET", "/v1/auth")) == 1


async def test_auth_check_is_not_called_when_a_watch_answered(store, plane, control, metrics):
    await submitted(store, plane, control, metrics)
    await store.watch("ops", "ch-ok", "c1", False, "9")
    plane.answers[RUN] = UNAUTHORIZED

    await gateway(FakeAdapter(), store, control, metrics).poll_runs()

    assert [w.run_id for w in await store.watched("ops")] == ["ch-ok"]
    assert plane.paths("GET", "/v1/auth") == []


def _timed_out() -> AaestroError:
    return AaestroError(category=ErrorCategory.TIMEOUT, code=ErrorCode.NET_002, message="slow",
                        retryable=True)  # fmt: skip


def _gateway_down() -> AaestroError:
    return AaestroError(category=ErrorCategory.NETWORK, code=ErrorCode.NET_001, message="down",
                        retryable=True, details={"http_status": "503"})  # fmt: skip


def _bad_shape() -> AaestroError:
    return AaestroError(category=ErrorCategory.RUNTIME, code=ErrorCode.GRAPH_001, message="shape")


def _proxy_not_found() -> AaestroError:
    # control_client 가 형식 없는 4xx (앞단 프록시 페이지) 에 만드는 것
    return AaestroError(category=ErrorCategory.RUNTIME, code=ErrorCode.GRAPH_001,
                        message="failed", details={"http_status": "404"})  # fmt: skip


def _typed_conflict() -> AaestroError:
    return AaestroError(category=ErrorCategory.GRAPH, code=ErrorCode.GRAPH_006, message="state",
                        details={"http_status": "409"})  # fmt: skip


@pytest.mark.parametrize(
    ("other", "closed"),
    [
        (_timed_out, False),
        (_gateway_down, False),
        (_bad_shape, False),
        (_proxy_not_found, False),
        (lambda: RuntimeError("bug"), False),
        (_typed_conflict, True),  # 인증을 지나야 나오는 typed 응답 — 토큰은 통한다
    ],
    ids=[
        "timeout",
        "gateway-503",
        "unexpected-shape",
        "formless-404",
        "unexpected-exception",
        "typed-409",
    ],
)
async def test_watch_answered_401_is_closed_only_when_another_check_authenticated(
    store, plane, control, metrics, monkeypatch, other, closed
):
    """401 감시를 닫는 근거는 인증에 성공한 확인뿐이다 — timeout · 네트워크 · 결함은 아니다."""
    await submitted(store, plane, control, metrics)
    await store.watch("ops", "ch-other", "c1", False, "9")
    plane.answers[RUN] = UNAUTHORIZED
    real_get_run = control.get_run

    async def get_run(run_id: str) -> dict[str, object]:
        if run_id == "ch-other":
            raise other()
        return await real_get_run(run_id)

    monkeypatch.setattr(control, "get_run", get_run)
    await gateway(FakeAdapter(), store, control, metrics).poll_runs()

    watched = {w.run_id for w in await store.watched("ops")}
    assert (RUN not in watched) is closed
    assert "ch-other" in watched
