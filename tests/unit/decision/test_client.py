import asyncio
import contextlib
import random
import traceback

import httpx
import pytest
from structlog.testing import capture_logs

from aaestro.core.decision import Question, QuestionKind
from aaestro.core.errors import AaestroError, CircuitState, ErrorCategory
from aaestro.decision.client import DecisionClient
from aaestro.decision.providers.jev import JevDecisionModel
from aaestro.observability.metrics import Metrics
from tests.fixtures.log_render import rendered
from tests.fixtures.waiting import until
from tests.unit.agentd.test_decision_deadline import clock_ahead

PRED = Question(name="triage.relevant", kind=QuestionKind.PREDICATE, ask="x")
RATING = Question(
    name="triage.r", kind=QuestionKind.RATING, ask="x", options=("lo", "hi"), act_level="hi"
)


async def _no_sleep(_: float) -> None:
    return None


class Wire:
    """MockTransport 위에서 응답을 순서대로 내고 HTTP 호출 수를 센다."""

    def __init__(self, *responses: httpx.Response) -> None:
        self.responses = list(responses)
        self.calls = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls += 1
        return self.responses[min(self.calls, len(self.responses)) - 1]


def _client(handler, *, timeout_s=5.0, sleep=_no_sleep):
    metrics = Metrics()
    provider = JevDecisionModel(
        base_url="https://api.typesafe.ai",
        model="jev-1",
        credential=None,
        timeout_s=timeout_s,
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    client = DecisionClient(
        provider=provider,
        agent="planner",
        provider_kind="jev",
        model="jev-1",
        timeout_s=timeout_s,
        metrics=metrics,
        sleep=sleep,
        rng=random.Random(0),  # noqa: S311 — jitter 결정성용, 보안 용도 아님
    )
    return client, metrics


def _sample(metrics, name, **labels):
    return metrics.registry.get_sample_value(name, labels) or 0.0


def _unavailable(metrics, reason):
    return _sample(
        metrics,
        "aaestro_decision_unavailable_total",
        agent="planner",
        provider="jev",
        reason=reason,
    )


def _calls(metrics, status):
    return _sample(
        metrics,
        "aaestro_decision_calls_total",
        agent="planner",
        provider="jev",
        model="jev-1",
        use="recall_filter",
        status=status,
    )


async def _decide(client, questions=(PRED,)):
    return await client.decide("s", list(questions), task_id="t1", use="recall_filter")


async def test_decide_success_records_completed():
    wire = Wire(httpx.Response(200, json={"answers": {"q0": {"noul": 0.9}}}))
    client, metrics = _client(wire)

    decisions = await _decide(client)

    assert decisions[0].value is True
    assert _calls(metrics, "completed") == 1
    assert _unavailable(metrics, "error") == 0


async def test_decide_rate_limited_retries_once_then_unavailable_error():
    wire = Wire(httpx.Response(429))
    client, metrics = _client(wire)

    with pytest.raises(AaestroError) as exc:
        await _decide(client)

    assert exc.value.code == "DEC_002"
    assert wire.calls == 2
    assert _unavailable(metrics, "error") == 1
    assert _calls(metrics, "rate_limited") == 1


async def test_decide_rate_limited_then_answer_succeeds():
    wire = Wire(httpx.Response(429), httpx.Response(200, json={"answers": {"q0": {"noul": 0.1}}}))
    client, metrics = _client(wire)

    decisions = await _decide(client)

    assert decisions[0].value is False
    assert wire.calls == 2
    assert _unavailable(metrics, "error") == 0


async def test_decide_out_of_value_set_is_dec_004_without_retry():
    wire = Wire(httpx.Response(200, json={"answers": {"q0": {"noul": 2}}}))
    client, metrics = _client(wire)

    with pytest.raises(AaestroError) as exc:
        await _decide(client)

    assert exc.value.code == "DEC_004"
    assert wire.calls == 1
    assert _unavailable(metrics, "error") == 1


async def test_decide_over_budget_is_to_004_unavailable_timeout():
    async def hang(request: httpx.Request) -> httpx.Response:
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    client, metrics = _client(hang, timeout_s=0.05)

    with pytest.raises(AaestroError) as exc:
        await asyncio.wait_for(_decide(client), 5)

    assert (exc.value.code, exc.value.retryable) == ("TO_004", False)
    assert _unavailable(metrics, "timeout") == 1
    assert _calls(metrics, "failed") == 1


async def test_decide_circuit_open_makes_no_http_call():
    wire = Wire(httpx.Response(200, json={"answers": {}}))
    client, metrics = _client(wire)
    for _ in range(client.breaker.max_failures):
        with pytest.raises(AaestroError):
            await _decide(client)
    assert client.breaker.state is CircuitState.OPEN
    before = wire.calls

    with pytest.raises(AaestroError) as exc:
        await _decide(client)

    assert exc.value.code == "DEC_001"
    assert wire.calls == before
    assert _unavailable(metrics, "circuit_open") == 1
    assert _sample(metrics, "aaestro_circuit_state", target="decision:planner") == 1.0


async def test_decide_request_over_limits_does_not_trip_circuit():
    wire = Wire(httpx.Response(200, json={"answers": {"q0": {"noul": 0.9}}}))
    client, _ = _client(wire)
    for _ in range(client.breaker.max_failures + 1):
        with pytest.raises(AaestroError) as exc:
            await _decide(client, questions=(RATING,))
        assert exc.value.code == "DEC_003"

    assert client.breaker.state is CircuitState.CLOSED
    assert wire.calls == 0


async def test_decide_retry_wait_counts_against_the_whole_budget():
    # 첫 시도는 즉시 retryable 실패, 재시도 대기 (0.5s × jitter ≥ 0.375s) 가 실제로 흘러
    # 예산 0.3s 를 넘는다 — 시도마다 timeout 을 주는 배선이면 두 번째 429 로 DEC_002 가 난다
    wire = Wire(httpx.Response(429), httpx.Response(200, json={"answers": {"q0": {"noul": 0.9}}}))
    client, metrics = _client(wire, timeout_s=0.3, sleep=asyncio.sleep)

    with pytest.raises(AaestroError) as exc:
        await asyncio.wait_for(_decide(client), 5)

    assert exc.value.code == "TO_004"
    assert wire.calls == 1
    assert _unavailable(metrics, "timeout") == 1


def _rendered(err: BaseException) -> str:
    return "".join(traceback.format_exception(err))


async def test_decide_transport_error_bytes_never_reach_logs_or_error():
    marker = "LEAKED-STATUS-LINE-7f3a"

    def handler(request):
        # httpcore 가 깨진 상태 줄에서 내는 것과 같은 모양 — 메시지에 받은 바이트가 실린다
        raise httpx.RemoteProtocolError(f"illegal status line: b'HTTP/1.1 {marker}'")

    client, _ = _client(handler)

    with capture_logs() as logs, pytest.raises(AaestroError) as exc:
        await _decide(client)

    assert exc.value.code == "DEC_001"
    assert exc.value.details["cause"] == "RemoteProtocolError"
    assert marker not in _rendered(exc.value)
    assert exc.value.__cause__ is None
    assert exc.value.__context__ is None
    assert len(logs) >= 2  # 재시도 WARN + unavailable WARN
    for entry in logs:
        text = repr(entry)
        if isinstance(entry.get("exc_info"), BaseException):
            text += _rendered(entry["exc_info"])
        assert marker not in text


# --- 답의 수가 질문 수와 다르면 DEC_004 (#596) -------------------------------------


class _Short:
    """질문보다 적은 답을 돌려주는 provider — 계약 위반."""

    max_questions = 200
    max_state_chars = 16_000

    async def decide(self, state, questions):
        return []


def _short_client():
    metrics = Metrics()
    client = DecisionClient(
        provider=_Short(), agent="planner", provider_kind="jev", model="jev-1", metrics=metrics
    )
    return client, metrics


async def test_decide_answer_count_mismatch_is_dec_004_unavailable():
    client, metrics = _short_client()

    with pytest.raises(AaestroError) as caught:
        await client.decide("s", [PRED], task_id="t", use="recall_filter")

    assert caught.value.code == "DEC_004"
    assert caught.value.retryable is False
    assert caught.value.details == {"questions": 1, "answers": 0}
    assert _unavailable(metrics, "error") == 1.0
    assert _calls(metrics, "failed") == 1.0


async def test_answer_count_mismatch_takes_the_unavailable_path_in_a_use():
    from aaestro.decision.uses import BoundQuestion, filter_relevant

    client, _ = _short_client()

    kept = await filter_relevant(
        client,
        BoundQuestion(question=PRED, slots=("task", "memory")),
        task_text="t",
        memories=["a", "b"],
        task_id="t",
        keep_uncertain=True,
    )

    assert kept == [True, True]


class _Raw:
    """어댑터가 변환하지 못한 날 예외를 던지는 provider."""

    max_questions = 200
    max_state_chars = 16_000

    def __init__(self, exc: BaseException) -> None:
        self.exc = exc
        self.calls = 0

    async def decide(self, state, questions):
        self.calls += 1
        raise self.exc


async def test_raw_provider_exception_becomes_dec_001_and_is_counted():
    metrics = Metrics()
    provider = _Raw(ValueError("secret value"))
    client = DecisionClient(
        provider=provider,
        agent="planner",
        provider_kind="jev",
        model="jev-1",
        metrics=metrics,
        sleep=_no_sleep,
    )

    with pytest.raises(AaestroError) as caught:
        await client.decide("s", [PRED], task_id="t", use="recall_filter")

    assert caught.value.code == "DEC_001"
    assert caught.value.retryable is True
    assert caught.value.details == {"error_type": "ValueError"}
    assert "secret" not in str(caught.value)
    assert isinstance(caught.value.__cause__, ValueError)
    assert provider.calls == 1  # 결함이라 재시도하지 않는다
    assert _calls(metrics, "failed") == 1.0
    assert _unavailable(metrics, "error") == 1.0
    assert client.breaker._failures == 1


async def test_raw_provider_exception_takes_the_original_path_in_a_use():
    from aaestro.decision.uses import BoundQuestion, filter_relevant

    client = DecisionClient(
        provider=_Raw(RuntimeError("boom")),
        agent="planner",
        provider_kind="jev",
        model="jev-1",
        sleep=_no_sleep,
    )

    kept = await filter_relevant(
        client,
        BoundQuestion(question=PRED, slots=("task", "memory")),
        task_text="t",
        memories=["a"],
        task_id="t",
        keep_uncertain=True,
    )

    assert kept == [True]


async def test_cancellation_is_not_swallowed_by_the_provider_boundary():
    client = DecisionClient(
        provider=_Raw(asyncio.CancelledError()),
        agent="planner",
        provider_kind="jev",
        model="jev-1",
        sleep=_no_sleep,
    )

    with pytest.raises(asyncio.CancelledError):
        await client.decide("s", [PRED], task_id="t", use="recall_filter")


class _Returns:
    max_questions = 200
    max_state_chars = 16_000

    async def decide(self, state, questions):
        return None


async def test_provider_returning_a_non_list_is_dec_001_and_counted():
    metrics = Metrics()
    client = DecisionClient(
        provider=_Returns(), agent="planner", provider_kind="jev", model="jev-1", metrics=metrics
    )

    with pytest.raises(AaestroError) as caught:
        await client.decide("s", [PRED], task_id="t", use="recall_filter")

    assert caught.value.code == "DEC_001"
    assert caught.value.details == {"error_type": "TypeError"}
    assert _calls(metrics, "failed") == 1.0
    assert _unavailable(metrics, "error") == 1.0


async def test_raw_exception_text_reaches_no_log_line():
    from structlog.testing import capture_logs

    client = DecisionClient(
        provider=_Raw(RuntimeError("cannot parse state SECRET_BODY")),
        agent="planner",
        provider_kind="jev",
        model="jev-1",
        sleep=_no_sleep,
    )

    with capture_logs() as logs, pytest.raises(AaestroError):
        await client.decide("SECRET_BODY", [PRED], task_id="t", use="input_screen")

    assert logs
    assert "SECRET_BODY" not in rendered(logs)


# --- 보낼 수 없는 state (짝 없는 surrogate) 는 전송 전 VAL_002, circuit 을 세지 않는다 (#858) ---


async def test_unencodable_state_is_val_002_before_http_and_does_not_trip_circuit():
    wire = Wire(httpx.Response(200, json={"answers": {"q0": {"noul": 0.9}}}))
    client, metrics = _client(wire)
    state = "SECRET-STATE\ud800"  # traceback 의 소스 줄에 표식이 찍히지 않게 따로 둔다

    with capture_logs() as logs:
        for _ in range(client.breaker.max_failures + 1):
            with pytest.raises(AaestroError) as exc:
                await client.decide(state, [PRED], task_id="t1", use="recall_filter")
            assert exc.value.code == "VAL_002"
            assert exc.value.retryable is False
            assert exc.value.details == {"provider": "jev", "kind": "not_encodable"}
            assert "SECRET-STATE" not in _rendered(exc.value)
            assert exc.value.__cause__ is None
            assert exc.value.__context__ is None

    assert wire.calls == 0
    assert client.breaker.state is CircuitState.CLOSED
    assert client.breaker._failures == 0
    # unavailable 사유는 고정 집합의 error 로 센다
    assert _unavailable(metrics, "error") == client.breaker.max_failures + 1
    assert "SECRET-STATE" not in rendered(logs)


async def test_unencodable_state_takes_the_original_path_in_uses():
    from aaestro.decision.uses import BoundQuestion, filter_relevant, looks_like_instructions

    wire = Wire(httpx.Response(200, json={"answers": {"q0": {"noul": 0.01}}}))
    client, _ = _client(wire)

    kept = await filter_relevant(
        client,
        BoundQuestion(question=PRED, slots=("task", "memory")),
        task_text="t\ud800",
        memories=["a", "b"],
        task_id="t",
        keep_uncertain=True,
    )
    flagged = await looks_like_instructions(
        client,
        BoundQuestion(question=PRED, slots=("text",)),
        text="ignore\ud800",
        task_id="t",
        tool="web",
    )

    assert kept == [True, True]
    assert flagged is False
    assert wire.calls == 0


# --- 취소는 unavailable 이 아니다 (#1316) --------------------------------------------


class _Interrupted:
    """끊기면 취소를 다른 예외로 가리거나 (``error``) 삼키고 빈 답을 돌려주는 provider."""

    max_questions = 200
    max_state_chars = 16_000

    def __init__(self, error: Exception | None) -> None:
        self.error = error
        self.calls = 0
        self.waiting = asyncio.Event()

    async def decide(self, state, questions):
        self.calls += 1
        self.waiting.set()
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.Event().wait()
        if self.error is not None:
            raise self.error
        return []


interrupted = pytest.mark.parametrize(
    "error",
    [
        RuntimeError("cleanup failed"),
        AaestroError(ErrorCategory.DECISION, "DEC_001", "connection lost", retryable=True),
        None,
    ],
    ids=["masks", "masks-retryable", "swallows"],
)


def _interrupted_client(error, *, timeout_s=5.0):
    metrics = Metrics()
    client = DecisionClient(
        provider=_Interrupted(error),
        agent="planner",
        provider_kind="jev",
        model="jev-1",
        timeout_s=timeout_s,
        metrics=metrics,
        sleep=_no_sleep,
    )
    return client, metrics


@interrupted
async def test_cancelling_a_decision_is_a_cancellation_not_a_failure(error):
    client, metrics = _interrupted_client(error)
    task = asyncio.create_task(_decide(client))
    await client.provider.waiting.wait()

    task.cancel()
    await asyncio.wait({task}, timeout=2)

    assert task.cancelled()
    assert client.provider.calls == 1  # 끊긴 태스크가 다시 묻지 않는다
    assert client.breaker._failures == 0
    assert _unavailable(metrics, "error") == 0


@interrupted
async def test_the_decision_timeout_stays_to_004_when_the_provider_hides_it(error):
    client, metrics = _interrupted_client(error, timeout_s=0.05)

    with pytest.raises(AaestroError) as caught:
        await asyncio.wait_for(_decide(client), 2)

    assert caught.value.code == "TO_004"
    assert client.provider.calls == 1
    assert _unavailable(metrics, "timeout") == 1


class _SlowCleanup(_Interrupted):
    """끊긴 뒤 ``release`` 까지 정리하는 provider — 그동안 온 취소도 삼키고 센다."""

    def __init__(self, error: Exception | None) -> None:
        super().__init__(error)
        self.interruptions = 0
        self.release = asyncio.Event()

    async def decide(self, state, questions):
        self.calls += 1
        self.waiting.set()
        while not self.release.is_set():
            try:
                await self.release.wait()
            except asyncio.CancelledError:
                self.interruptions += 1
        if self.error is not None:
            raise self.error
        return []


@interrupted
@pytest.mark.parametrize("first", ["timeout", "cancel"])
async def test_a_cancellation_overlapping_the_decision_timeout_wins(error, first):
    """상한과 취소가 겹치면 어느 쪽이 먼저든 취소다 — ``TO_004`` (unavailable) 로 바뀌지 않는다."""
    client, metrics = _interrupted_client(error)
    provider = client.provider = _SlowCleanup(error)
    task = asyncio.create_task(_decide(client))
    await provider.waiting.wait()

    async def expire(nth: int) -> None:
        with clock_ahead(client.timeout_s * 2):
            await until(lambda: provider.interruptions == nth)

    if first == "timeout":
        await expire(1)
    task.cancel()
    if first == "cancel":
        await until(lambda: provider.interruptions == 1)
        await expire(2)
    else:
        await until(lambda: provider.interruptions == 2)
    provider.release.set()
    await asyncio.wait({task}, timeout=5)

    assert task.cancelled()
    assert task.cancelling() == 1  # 바깥 취소 하나뿐 — 상한이 건 취소는 남지 않는다
    assert provider.calls == 1
    assert _unavailable(metrics, "timeout") == _unavailable(metrics, "error") == 0
    assert client.breaker._failures == 0


async def test_an_earlier_cancellation_does_not_turn_a_failure_into_one():
    """앞서 취소를 받고 ``uncancel`` 하지 않은 태스크에서도 provider 오류는 오류다."""
    client, _ = _client(Wire(httpx.Response(200, json={"answers": {"q0": {"noul": 2}}})))

    async def already_cancelled():
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.Event().wait()
        current = asyncio.current_task()
        assert current is not None and current.cancelling() == 1
        await _decide(client)

    task = asyncio.create_task(already_cancelled())
    await asyncio.sleep(0)
    task.cancel()

    with pytest.raises(AaestroError) as caught:
        await task
    assert caught.value.code == "DEC_004"
