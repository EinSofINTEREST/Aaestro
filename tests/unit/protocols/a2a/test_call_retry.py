"""A2A call retry.

05 Retry Layering 은 A2A 호출의 재시도 주체를 **caller 에이전트**로 정한다.
`retryable` 플래그는 정확히 붙어 있었는데(A2A_002 는 True, A2A_003 은 False)
그것을 보는 쪽이 없었다 (#184).
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from structlog.testing import capture_logs

from aaestro.core.agent import TaskConfig, TaskResult
from aaestro.core.errors import NETWORK_RETRY, AaestroError, ErrorCategory, ErrorCode
from aaestro.observability.logging import LogField
from aaestro.protocols.a2a import client as client_module
from aaestro.protocols.a2a.client import A2A_CALL_RETRY, A2AClient
from aaestro.protocols.a2a.errors import depth_exceeded, not_allowed, undecidable, unreachable
from tests.fixtures.builders import make_task


class FlakyTransport:
    """정해진 횟수만큼 실패한 뒤 성공하는 peer transport 대역.

    transport 는 **원래 예외**를 던지는 계층이다 — `_send` 가 그것을 A2A 코드로
    변환한다. 대역이 AaestroError 를 던지면 그 변환 경로를 건너뛰어, 실제와
    다른 코드로 검증하게 된다.
    """

    def __init__(self, failures: int, *, error: BaseException | None = None) -> None:
        self._left = failures
        self._error = error or ConnectionRefusedError("peer unreachable")
        self.sent: list[str] = []

    async def send(self, *, callee: str, task: Any, token: str, headers: Any) -> TaskResult:
        self.sent.append(task.task_id)
        if self._left > 0:
            self._left -= 1
            raise self._error
        return TaskResult.completed(task, output={})


class OpenAllowlist:
    """모든 방향을 허용하는 allowlist 대역 — 재시도만 보기 위함."""

    def check_call(self, caller: str, callee: str, trace: Any) -> None:
        return

    def token_for(self, caller: str, callee: str) -> str:
        return "edge-token"


@pytest.fixture
def waits() -> list[float]:
    return []


def client(transport: Any, waits: list[float], **kwargs: Any) -> A2AClient:
    async def sleep(delay: float) -> None:
        waits.append(delay)

    kwargs.setdefault("retry", A2A_CALL_RETRY)
    return A2AClient(
        agent="researcher",
        allowlist=OpenAllowlist(),  # type: ignore[arg-type]
        transport=transport,
        retry_sleep=sleep,
        **kwargs,
    )


async def test_an_unreachable_peer_is_retried(waits):
    """#184 — 이 배선이 없어 peer 가 한 번 흔들리면 위임이 죽었다."""
    transport = FlakyTransport(failures=2)

    result = await client(transport, waits).call("planner", make_task())

    assert result.status.value == "completed"
    assert len(transport.sent) == 3


async def test_retry_keeps_the_same_task_id(waits):
    """새 id 로 다시 보내면 callee 가 같은 위임을 두 번 수행한다 (05 Rules 5)."""
    transport = FlakyTransport(failures=2)

    await client(transport, waits).call("planner", make_task())

    assert len(set(transport.sent)) == 1


async def test_a_rejected_task_is_not_retried(waits):
    """A2A_003 은 peer 가 **살아서** 못 한다고 답한 것이다 — 다시 보내도 같다."""

    class RejectingTransport:
        """살아서 실패 결과를 돌려주는 peer — `_send` 가 A2A_003 으로 옮긴다."""

        def __init__(self) -> None:
            self.sent: list[str] = []

        async def send(self, *, callee: str, task: Any, token: str, headers: Any) -> TaskResult:
            self.sent.append(task.task_id)
            return TaskResult.failed(
                task,
                AaestroError(
                    category=ErrorCategory.MODEL,
                    code=ErrorCode.LLM_002,
                    message="context length exceeded",
                ),
            )

    transport = RejectingTransport()

    with pytest.raises(AaestroError) as excinfo:
        await client(transport, waits).call("planner", make_task())

    assert excinfo.value.code == ErrorCode.A2A_003
    assert len(transport.sent) == 1
    assert waits == []


async def test_retry_is_off_unless_the_assembly_turns_it_on(waits):
    """미주입이면 재시도하지 않는다 — 조립하는 쪽이 켠다."""
    transport = FlakyTransport(failures=1)

    with pytest.raises(AaestroError):
        await client(transport, waits, retry=None).call("planner", make_task())

    assert len(transport.sent) == 1


async def test_exhausted_retries_surface_the_last_error(waits):
    """감싸서 올리면 호출자의 카테고리 기반 처리가 깨진다."""
    transport = FlakyTransport(failures=99)

    with pytest.raises(AaestroError) as excinfo:
        await client(transport, waits).call("planner", make_task())

    assert excinfo.value.code == ErrorCode.A2A_002
    assert len(transport.sent) == A2A_CALL_RETRY.max_attempts


async def test_the_default_network_policy_would_also_claim_it(waits):
    """05 의 표준 정책으로도 도달 실패는 재시도 대상이어야 한다."""
    unreachable = AaestroError(
        category=ErrorCategory.NETWORK,
        code=ErrorCode.NET_001,
        message="connection refused",
        retryable=True,
    )

    assert NETWORK_RETRY.should_retry(unreachable)


# --- #1124 운영 정책 (A2A_CALL_RETRY) ------------------------------------------------


def test_a2a_call_retry_keeps_the_network_backoff():
    """05 의 표준 백오프 그대로 — 카테고리 a2a 만 더한다."""
    assert (
        A2A_CALL_RETRY.max_attempts,
        A2A_CALL_RETRY.initial_delay_s,
        A2A_CALL_RETRY.max_delay_s,
        A2A_CALL_RETRY.multiplier,
    ) == (
        NETWORK_RETRY.max_attempts,
        NETWORK_RETRY.initial_delay_s,
        NETWORK_RETRY.max_delay_s,
        NETWORK_RETRY.multiplier,
    )
    assert set(A2A_CALL_RETRY.retryable_categories) == {
        *NETWORK_RETRY.retryable_categories,
        ErrorCategory.A2A,
    }


class RaisingTransport:
    """매번 같은 실패를 내는 transport — ``answer`` 가 예외면 던지고 결과면 돌려준다."""

    def __init__(self, answer: Any) -> None:
        self._answer = answer
        self.sent: list[Any] = []

    async def send(self, *, callee: str, task: Any, token: str, headers: Any) -> TaskResult:
        self.sent.append(task)
        answer = self._answer(task)
        if isinstance(answer, BaseException):
            raise answer
        return answer


def _not_started(task: Any) -> TaskResult:
    """피호출자가 시작하지 않고 거절 (칸 대기 마감) — peer_failure 가 A2A_001 로 옮긴다."""
    return TaskResult.failed(
        task,
        AaestroError(
            category=ErrorCategory.TIMEOUT,
            code=ErrorCode.TO_001,
            message="slot wait exceeded",
            retryable=True,
            details={"started": False},
        ),
    )


@pytest.mark.parametrize(
    ("answer", "code"),
    [
        pytest.param(_not_started, ErrorCode.A2A_001, id="a2a-001-not-started"),
        pytest.param(lambda t: ConnectionRefusedError("x"), ErrorCode.A2A_002, id="a2a-002"),
        pytest.param(lambda t: undecidable("researcher", "planner"), ErrorCode.ACC_002, id="acc"),
    ],
)
async def test_call_retryable_pre_send_failure_is_sent_max_attempts_times(waits, answer, code):
    transport = RaisingTransport(answer)

    with pytest.raises(AaestroError) as excinfo:
        await client(transport, waits).call("planner", make_task())

    assert excinfo.value.code == code
    assert len(transport.sent) == A2A_CALL_RETRY.max_attempts
    assert len(waits) == A2A_CALL_RETRY.max_attempts - 1


def _validation(task: Any) -> AaestroError:
    return AaestroError(category=ErrorCategory.VALIDATION, code=ErrorCode.VAL_002, message="bad")


@pytest.mark.parametrize(
    ("answer", "code"),
    [
        pytest.param(lambda t: ConnectionResetError("x"), ErrorCode.A2A_003, id="a2a-003-cutoff"),
        pytest.param(lambda t: TimeoutError(), ErrorCode.A2A_003, id="a2a-003-call-timeout"),
        pytest.param(lambda t: not_allowed("researcher", "planner"), ErrorCode.A2A_004, id="004"),
        pytest.param(
            lambda t: depth_exceeded("researcher", "planner", depth=4, limit=3),
            ErrorCode.A2A_005,
            id="005",
        ),
        pytest.param(_validation, ErrorCode.VAL_002, id="val-002"),
    ],
)
async def test_call_non_retryable_failure_is_sent_once(waits, answer, code):
    transport = RaisingTransport(answer)

    with pytest.raises(AaestroError) as excinfo:
        await client(transport, waits).call("planner", make_task())

    assert excinfo.value.code == code
    assert len(transport.sent) == 1
    assert waits == []


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


async def test_call_deadline_shorter_than_next_wait_raises_without_waiting(waits):
    """남은 마감 안에 다음 시도를 할 수 없으면 기다리지 않는다 (#1124)."""
    transport = RaisingTransport(lambda t: ConnectionRefusedError("x"))
    task = make_task(config=TaskConfig(timeout_s=0.5))  # 첫 대기 (1초 · jitter 최대 25%) 보다 짧다

    with capture_logs() as logs, pytest.raises(AaestroError) as excinfo:
        await client(transport, waits, clock=FakeClock()).call("planner", task)

    assert excinfo.value.code == ErrorCode.A2A_002
    assert len(transport.sent) == 1
    assert waits == []
    assert [e for e in logs if e["event"] == "operation failed, retrying"] == []


async def test_call_retried_attempt_is_bounded_by_the_remaining_deadline(monkeypatch):
    """재시도한 시도는 남은 시간을 넘지 않는다 — wait_for 와 피호출자의 마감 둘 다."""
    clock = FakeClock()
    waits: list[float] = []
    timeouts: list[float | None] = []
    real_wait_for = asyncio.wait_for

    async def spy_wait_for(aw: Any, **kwargs: Any) -> Any:
        timeouts.append(kwargs["timeout"])
        return await real_wait_for(aw, **kwargs)

    async def sleep(delay: float) -> None:
        waits.append(delay)
        clock.now += delay

    monkeypatch.setattr(client_module.asyncio, "wait_for", spy_wait_for)
    transport = FlakyTransport(failures=1)
    recorded: list[float] = []
    original = transport.send

    async def send(**kwargs: Any) -> TaskResult:
        recorded.append(kwargs["task"].config.timeout_s)
        return await original(**kwargs)

    transport.send = send  # type: ignore[method-assign]
    a2a = A2AClient(
        agent="researcher",
        allowlist=OpenAllowlist(),  # type: ignore[arg-type]
        transport=transport,
        retry=A2A_CALL_RETRY,
        retry_sleep=sleep,
        clock=clock,
    )

    await a2a.call("planner", make_task(config=TaskConfig(timeout_s=10.0)))

    (slept,) = waits
    left = 10.0 - slept
    assert recorded[0] == 10.0
    assert recorded[1] == pytest.approx(left)
    assert timeouts[0] == a2a.timeout_s
    assert timeouts[1] == pytest.approx(left)
    assert len(set(transport.sent)) == 1  # task_id 는 그대로


async def test_call_deadline_passed_during_wait_surfaces_the_previous_failure():
    """대기가 마감을 넘기면 보내지 않는다 — timeout 0 의 전송은 A2A_003 cutoff 로 바뀐다."""
    clock = FakeClock()
    transport = RaisingTransport(lambda t: ConnectionRefusedError("x"))

    async def sleep(delay: float) -> None:
        clock.now += 100.0  # 예정보다 훨씬 길게 잤다

    a2a = A2AClient(
        agent="researcher",
        allowlist=OpenAllowlist(),  # type: ignore[arg-type]
        transport=transport,
        retry=A2A_CALL_RETRY,
        retry_sleep=sleep,
        clock=clock,
    )

    with pytest.raises(AaestroError) as excinfo:
        await a2a.call("planner", make_task(config=TaskConfig(timeout_s=10.0)))

    assert (excinfo.value.code, excinfo.value.retryable) == (ErrorCode.A2A_002, True)
    assert len(transport.sent) == 1
    assert a2a._breaker("planner")._failures == 1  # noqa: SLF001


async def test_call_every_replica_down_tries_all_replicas_on_every_attempt(monkeypatch):
    """레플리카 넘어가기는 한 시도 안에서, 재시도는 그 바깥에서 (#853 · #1124)."""
    from aaestro.protocols.a2a.sdk import SdkPeerTransport

    events: list[str] = []
    transport = SdkPeerTransport(
        agent="researcher", addresses={"planner": ("http://r1.test", "http://r2.test")}
    )

    async def down(callee: str, address: str, task: Any, *, token: str, headers: Any) -> Any:
        events.append(address)
        raise unreachable("researcher", callee, reason="ConnectError")

    async def sleep(delay: float) -> None:
        events.append("sleep")

    monkeypatch.setattr(transport, "_send_to", down)
    a2a = A2AClient(
        agent="researcher",
        allowlist=OpenAllowlist(),  # type: ignore[arg-type]
        transport=transport,
        retry=A2A_CALL_RETRY,
        retry_sleep=sleep,
    )

    with pytest.raises(AaestroError) as excinfo:
        await a2a.call("planner", make_task())

    assert excinfo.value.code == ErrorCode.A2A_002
    first, second = events[:2]
    assert {first, second} == {"http://r1.test", "http://r2.test"}
    assert events == [first, second, "sleep", first, second, "sleep", first, second]


class FlakyTickets:
    """레지스트리가 정해진 횟수만큼 닿지 않는 표 발급 대역."""

    def __init__(self, failures: int) -> None:
        self._left = failures
        self.issued = 0

    async def ticket_for(self, callee: str) -> str:
        self.issued += 1
        if self._left > 0:
            self._left -= 1
            raise unreachable("researcher", callee, reason="access registry unreachable")
        return "ticket"


async def test_call_ticket_failure_is_retried_with_a_fresh_ticket(waits):
    tickets = FlakyTickets(failures=1)
    transport = FlakyTransport(failures=0)

    result = await client(transport, waits, tickets=tickets).call("planner", make_task())

    assert result.status.value == "completed"
    assert tickets.issued == 2
    assert len(transport.sent) == 1


async def test_call_exhausted_ticket_failure_records_once_and_spares_the_breaker(waits):
    """표 실패는 레지스트리 장애다 — peer 의 breaker 에 세지 않고, 메트릭 · 로그는 호출당 한 번."""
    tickets = FlakyTickets(failures=99)
    a2a = client(FlakyTransport(failures=0), waits, tickets=tickets)
    recorded: list[str] = []
    a2a._record = lambda callee, *, status: recorded.append(status)  # type: ignore[method-assign]

    with capture_logs() as logs, pytest.raises(AaestroError) as excinfo:
        await a2a.call("planner", make_task())

    assert excinfo.value.code == ErrorCode.A2A_002
    assert tickets.issued == A2A_CALL_RETRY.max_attempts
    assert recorded == ["failed"]
    assert len([e for e in logs if e["event"] == "a2a call failed"]) == 1
    assert a2a._breaker("planner")._failures == 0  # noqa: SLF001


async def test_call_exhausted_retries_count_once_against_the_breaker(waits):
    a2a = client(FlakyTransport(failures=99), waits)

    with pytest.raises(AaestroError):
        await a2a.call("planner", make_task())

    assert a2a._breaker("planner")._failures == 1  # noqa: SLF001


async def test_call_retry_warning_carries_the_standard_fields(waits):
    """05 Rules 4 — delay_ms 는 누적값이라 (state.idle_for) 값에는 기대지 않는다."""
    with capture_logs() as logs:
        await client(FlakyTransport(failures=1), waits).call("planner", make_task())

    (warned,) = [e for e in logs if e["event"] == "operation failed, retrying"]
    assert warned[LogField.ATTEMPT] == 1
    assert warned[LogField.MAX_ATTEMPTS] == A2A_CALL_RETRY.max_attempts
    assert LogField.DELAY_MS in warned
    assert (warned["a2a_caller"], warned["a2a_callee"], warned["a2a_task_id"]) == (
        "researcher",
        "planner",
        "task-0001",
    )


async def test_call_cancelled_while_waiting_to_retry_propagates_at_once():
    entered = asyncio.Event()

    async def sleep(delay: float) -> None:
        entered.set()
        await asyncio.Event().wait()

    a2a = A2AClient(
        agent="researcher",
        allowlist=OpenAllowlist(),  # type: ignore[arg-type]
        transport=FlakyTransport(failures=99),
        retry=A2A_CALL_RETRY,
        retry_sleep=sleep,
    )
    running = asyncio.create_task(a2a.call("planner", make_task()))
    await entered.wait()
    running.cancel()

    with pytest.raises(asyncio.CancelledError):
        await running
