"""Unit tests for retry execution.

핵심 계약: **정책이 판정하고, 이 계층은 그 판정을 그대로 따른다.** 조건을
여기 다시 쓰면 `retryable=False` 즉시 중단(05 Rules 2)이 조용히 깨진다.

06 에 따라 실제로 sleep 하지 않는다 — asyncio.sleep 을 가로채 대기를 기록만
한다.
"""

from __future__ import annotations

import asyncio
import random
import threading
from typing import TYPE_CHECKING, Any

import pytest
from structlog.testing import capture_logs

from aaestro.core.errors import (
    NETWORK_RETRY,
    AaestroError,
    ErrorCategory,
    ErrorCode,
    RetryPolicy,
)
from aaestro.observability.logging import LogField
from aaestro.resilience import outlast_thread, retrying, settle_thread
from tests.fixtures.waiting import reached, spin, until

if TYPE_CHECKING:
    from collections.abc import Callable


@pytest.fixture
def slept(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """실제로 자지 않는다 — 대기 시간만 기록한다 (06 Async 2)."""
    waits: list[float] = []
    real = asyncio.sleep

    async def fake(delay: float, *args: Any, **kwargs: Any) -> Any:
        waits.append(delay)
        return await real(0)

    monkeypatch.setattr(asyncio, "sleep", fake)
    return waits


def fixed_rng() -> random.Random:
    """jitter 를 고정해 대기 시간을 결정적으로 만든다."""
    return random.Random(0)  # noqa: S311 — 암호용이 아니라 테스트 결정성용


def network_error(*, retryable: bool = True) -> AaestroError:
    return AaestroError(
        category=ErrorCategory.NETWORK,
        code=ErrorCode.NET_001,
        message="connection refused",
        retryable=retryable,
    )


def failing(times: int, *, error: Callable[[], BaseException] = network_error) -> Any:
    """`times` 번 실패한 뒤 성공하는 연산."""
    state = {"calls": 0}

    async def op() -> str:
        state["calls"] += 1
        if state["calls"] <= times:
            raise error()
        return "ok"

    op.calls = state  # type: ignore[attr-defined]
    return op


async def test_retries_until_it_succeeds(slept: list[float]):
    op = failing(2)

    assert await retrying(NETWORK_RETRY, op, rng=fixed_rng()) == "ok"
    assert op.calls["calls"] == 3
    assert len(slept) == 2


async def test_exhausted_attempts_raise_the_last_error(slept: list[float]):
    """감싸서 올리면 호출자의 카테고리 기반 처리가 깨진다."""
    op = failing(99)

    with pytest.raises(AaestroError) as excinfo:
        await retrying(NETWORK_RETRY, op, rng=fixed_rng())

    assert excinfo.value.code == ErrorCode.NET_001
    assert op.calls["calls"] == NETWORK_RETRY.max_attempts


async def test_non_retryable_error_stops_immediately(slept: list[float]):
    """05 Rules 2 — 카테고리가 목록에 있어도 retryable=False 면 즉시 중단."""
    op = failing(99, error=lambda: network_error(retryable=False))

    with pytest.raises(AaestroError):
        await retrying(NETWORK_RETRY, op, rng=fixed_rng())

    assert op.calls["calls"] == 1
    assert slept == []


async def test_unrelated_category_is_not_retried(slept: list[float]):
    """정책의 retryable_categories 밖이면 재시도하지 않는다."""

    def validation() -> AaestroError:
        return AaestroError(
            category=ErrorCategory.VALIDATION,
            code=ErrorCode.VAL_001,
            message="missing field",
            retryable=True,
        )

    op = failing(99, error=validation)

    with pytest.raises(AaestroError):
        await retrying(NETWORK_RETRY, op, rng=fixed_rng())

    assert op.calls["calls"] == 1


async def test_plain_exception_is_not_retried(slept: list[float]):
    """AaestroError 가 아니면 재시도 대상이 아니다 — 프로그래밍 오류일 수 있다."""
    op = failing(99, error=lambda: ValueError("plain"))

    with pytest.raises(ValueError):
        await retrying(NETWORK_RETRY, op, rng=fixed_rng())

    assert op.calls["calls"] == 1


async def test_backoff_grows_within_the_policy_bounds(slept: list[float]):
    policy = RetryPolicy(
        max_attempts=4,
        initial_delay_s=1,
        max_delay_s=30,
        retryable_categories=(ErrorCategory.NETWORK,),
    )
    op = failing(99)

    with pytest.raises(AaestroError):
        await retrying(policy, op, rng=fixed_rng())

    assert len(slept) == 3
    assert slept == sorted(slept)
    # jitter 는 대기를 줄이기만 한다 — 상한을 넘지 않는다
    assert all(0 < wait <= policy.delay_for(i + 1) for i, wait in enumerate(slept))


async def test_delay_is_capped_at_max(slept: list[float]):
    """상한이 없으면 백오프가 발산해 복구가 사실상 멈춘다."""
    policy = RetryPolicy(
        max_attempts=6,
        initial_delay_s=10,
        max_delay_s=15,
        retryable_categories=(ErrorCategory.NETWORK,),
    )

    with pytest.raises(AaestroError):
        await retrying(policy, failing(99), rng=fixed_rng())

    assert max(slept) <= 15


async def test_cancellation_propagates_while_waiting():
    """05 Rules 3 — 대기 중에도 취소가 즉시 전파된다."""
    entered = asyncio.Event()

    async def op() -> str:
        entered.set()
        raise network_error()

    task = asyncio.create_task(retrying(NETWORK_RETRY, op, rng=fixed_rng()))
    await reached(entered, task)
    await asyncio.sleep(0)
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task


async def test_retry_warning_carries_the_standard_fields(slept: list[float]):
    """05 Rules 4 — attempt / max_attempts / delay_ms 는 필수다."""
    with capture_logs() as logs:
        await retrying(NETWORK_RETRY, failing(1), rng=fixed_rng(), agent="researcher")

    warned = [entry for entry in logs if entry["log_level"] == "warning"]
    assert warned, "재시도가 조용하면 운영자가 열화를 알 수 없다"
    logged = warned[0]
    assert logged[LogField.ATTEMPT] == 1
    assert logged[LogField.MAX_ATTEMPTS] == NETWORK_RETRY.max_attempts
    assert logged[LogField.DELAY_MS] > 0
    assert logged[LogField.AGENT] == "researcher"


async def test_retrying_remaining_shorter_than_next_wait_raises_without_waiting(
    slept: list[float],
):
    """마감 안에 다음 시도를 할 수 없으면 기다리지 않고 마지막 실패를 올린다 (#1124)."""
    op = failing(99)

    with capture_logs() as logs, pytest.raises(AaestroError) as excinfo:
        await retrying(NETWORK_RETRY, op, lambda: 0.1, rng=fixed_rng())

    assert excinfo.value.code == ErrorCode.NET_001
    assert op.calls["calls"] == 1
    assert slept == []
    assert [e for e in logs if e["log_level"] == "warning"] == []


async def test_retrying_remaining_longer_than_waits_retries_as_without_it(slept: list[float]):
    op = failing(2)

    assert await retrying(NETWORK_RETRY, op, lambda: 1e9, rng=fixed_rng()) == "ok"
    assert op.calls["calls"] == 3
    assert len(slept) == 2


async def test_retrying_remaining_is_read_again_before_each_wait(slept: list[float]):
    """남은 시간은 시도마다 다시 잰다 — 첫 대기 뒤 마감이 줄면 거기서 멈춘다."""
    left = iter([1e9, 0.0])
    op = failing(99)

    with pytest.raises(AaestroError):
        await retrying(NETWORK_RETRY, op, lambda: next(left), rng=fixed_rng())

    assert op.calls["calls"] == 2
    assert len(slept) == 1


async def test_success_on_the_first_try_does_not_wait(slept: list[float]):
    op = failing(0)

    assert await retrying(NETWORK_RETRY, op, rng=fixed_rng()) == "ok"
    assert slept == []


async def test_cancel_and_wait_swallows_only_the_cancelled_tasks_own_cancellation():
    from aaestro.resilience import cancel_and_wait

    task = asyncio.create_task(asyncio.Event().wait())
    await asyncio.sleep(0)

    await cancel_and_wait(task)

    assert task.cancelled()


async def test_cancel_and_wait_returns_for_a_finished_task():
    from aaestro.resilience import cancel_and_wait

    task = asyncio.create_task(asyncio.sleep(0))
    await task

    await cancel_and_wait(task)


async def test_cancel_and_wait_propagates_other_errors():
    from aaestro.resilience import cancel_and_wait

    async def fails_on_cancel() -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            raise RuntimeError("cleanup failed") from None

    task = asyncio.create_task(fails_on_cancel())
    await asyncio.sleep(0)

    with pytest.raises(RuntimeError, match="cleanup failed"):
        await cancel_and_wait(task)


async def test_cancel_and_wait_reraises_a_cancellation_aimed_at_the_waiter():
    """기다리는 쪽이 받은 취소를 삼키면 바깥 timeout 이 사라진다 (#490)."""
    from aaestro.resilience import cancel_and_wait

    async def slow_to_cancel() -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            await asyncio.sleep(0.5)
            raise

    task = asyncio.create_task(slow_to_cancel())
    await asyncio.sleep(0)

    with pytest.raises(TimeoutError):
        await asyncio.wait_for(cancel_and_wait(task), 0.1)


async def test_cancel_and_wait_reraises_the_waiters_cancellation_after_a_normal_return():
    """끊은 태스크가 전달된 바깥 취소를 처리하고 정상 반환해도 바깥 timeout 이 남는다 (#490)."""
    from aaestro.resilience import cancel_and_wait

    async def returns_on_second_cancel() -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            # 첫 취소에 정리를 시작하고, 두 번째 (바깥 timeout 이 전달한) 취소에 반환한다
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                return

    task = asyncio.create_task(returns_on_second_cancel())
    await asyncio.sleep(0)

    with pytest.raises(TimeoutError):
        await asyncio.wait_for(cancel_and_wait(task), 0.01)
    assert task.done() and not task.cancelled()


async def test_cancel_and_wait_returns_when_the_task_absorbs_its_own_cancellation():
    from aaestro.resilience import cancel_and_wait

    async def absorbs_cancel() -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            return

    task = asyncio.create_task(absorbs_cancel())
    await asyncio.sleep(0)

    await cancel_and_wait(task)

    assert task.done() and not task.cancelled()


async def test_cancel_and_wait_retrieves_the_error_of_an_already_failed_task():
    from structlog.testing import capture_logs

    from aaestro.resilience import cancel_and_wait

    async def boom() -> None:
        raise RuntimeError("boom")

    task = asyncio.create_task(boom())
    await asyncio.wait([task])

    with capture_logs() as logs:
        await cancel_and_wait(task)

    assert [e["log_level"] for e in logs] == ["warning"]


async def test_cancel_all_and_wait_cancels_each_task_only_once():
    from aaestro.resilience import cancel_all_and_wait

    finished: list[int] = []

    def make(index: int, delay: float) -> asyncio.Task[None]:
        async def run() -> None:
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                await asyncio.sleep(delay)
                finished.append(index)
                raise

        return asyncio.create_task(run())

    tasks = [make(0, 0.05), make(1, 0.15), make(2, 0.01)]
    await asyncio.sleep(0)

    failures = await cancel_all_and_wait(tasks)

    assert sorted(finished) == [0, 1, 2] and failures == {}


async def test_cancel_all_and_wait_reports_failures_and_yields_to_outer_cancel():
    from aaestro.resilience import cancel_all_and_wait

    async def fails() -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            raise RuntimeError("cleanup failed") from None

    task = asyncio.create_task(fails())
    await asyncio.sleep(0)
    failures = await cancel_all_and_wait([task])
    assert list(failures) == [task] and isinstance(failures[task], RuntimeError)

    async def slow() -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            await asyncio.sleep(0.5)
            raise

    slow_task = asyncio.create_task(slow())
    await asyncio.sleep(0)
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(cancel_all_and_wait([slow_task]), 0.1)
    # 바깥 취소가 와도 끊은 태스크를 아무도 기다리지 않는 채로 남기지 않는다
    assert slow_task.done() and slow_task.cancelled()


async def test_cancel_all_and_wait_collects_every_failure_when_cancelled_from_outside():
    """바깥 취소로 반환하지 못하는 경로에서도 입력 전부의 예외를 회수한다 (#490)."""
    from structlog.testing import capture_logs

    from aaestro.resilience import cancel_all_and_wait

    async def bad_already() -> None:
        raise RuntimeError("failed before")

    async def fails_while_cleaning() -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            # 정리가 오래 걸리다 두 번째 취소를 받으면 예외로 끝난다
            try:
                await asyncio.sleep(0.5)
            except asyncio.CancelledError:
                raise RuntimeError("failed during cleanup") from None

    done = asyncio.create_task(bad_already(), name="done-bad")
    await asyncio.wait([done])
    slow = asyncio.create_task(fails_while_cleaning(), name="slow-bad")
    await asyncio.sleep(0)

    with capture_logs() as logs, pytest.raises(TimeoutError):
        await asyncio.wait_for(cancel_all_and_wait([done, slow]), 0.01)

    logged = {e["task"] for e in logs if e["event"] == "task failed at shutdown"}
    assert logged == {"done-bad", "slow-bad"}


async def _canceled_during(call: Any, around: Any = outlast_thread) -> asyncio.Future[Any]:
    entered, release = threading.Event(), threading.Event()

    def held() -> Any:
        entered.set()
        release.wait(30)
        return call()

    running = asyncio.ensure_future(around(held))
    try:
        await until(entered.is_set)
        running.cancel()
        await spin(5)
        assert not running.done(), "스레드가 끝나기 전에 취소가 올라왔다"
    finally:
        # 단언이 실패해도 막힌 worker 를 30초 붙잡지 않고, 태스크를 끝까지 거둔다
        release.set()
        await asyncio.wait({running})
    return running


async def test_outlast_thread_reports_a_cancellation_after_the_call_finished():
    running = await _canceled_during(lambda: "written")

    assert running.result() == ("written", True)


async def test_outlast_thread_raises_the_cancellation_when_the_call_failed_too():
    def broken() -> None:
        raise RuntimeError("store down")

    running = await _canceled_during(broken)

    assert running.cancelled() or isinstance(running.exception(), asyncio.CancelledError)


async def test_outlast_thread_raises_the_call_failure_without_a_cancellation():
    def broken() -> None:
        raise RuntimeError("store down")

    with pytest.raises(RuntimeError):
        await outlast_thread(broken)


async def test_outlast_thread_gives_back_the_swallowed_cancellation():
    """삼킨 취소가 계수에 남으면 그 뒤 단계가 (`stop_holder` 처럼) 취소로 읽고 멈춘다."""

    async def counted(held: Any) -> tuple[Any, int]:
        result = await outlast_thread(held)
        current = asyncio.current_task()
        assert current is not None
        return result, current.cancelling()

    running = await _canceled_during(lambda: "written", counted)

    assert running.result() == (("written", True), 0)


async def test_outlast_thread_keeps_the_call_failure_as_the_cause():
    failure = RuntimeError("store down")

    def broken() -> None:
        raise failure

    async def caught(held: Any) -> BaseException:
        try:
            await outlast_thread(held)
        except asyncio.CancelledError as err:
            return err
        raise AssertionError("cancellation was not raised")

    running = await _canceled_during(broken, caught)

    assert running.result().__cause__ is failure


async def _settled_under_timeout(*, also_canceled: bool) -> asyncio.Future[str]:
    entered, release = threading.Event(), threading.Event()

    def held() -> str:
        entered.set()
        release.wait(30)
        return "written"

    async def bounded() -> str:
        async with asyncio.timeout(0):
            return await settle_thread(held)

    running = asyncio.ensure_future(bounded())
    try:
        await until(entered.is_set)
        if also_canceled:
            running.cancel()
        await spin(5)
        assert not running.done(), "스레드가 끝나기 전에 올라왔다"
    finally:
        # 단언이 실패해도 막힌 worker 를 30초 붙잡지 않고, 태스크를 끝까지 거둔다
        release.set()
        await asyncio.wait({running})
    return running


async def test_settle_thread_under_a_timeout_still_raises_timeout_error():
    running = await _settled_under_timeout(also_canceled=False)

    assert isinstance(running.exception(), TimeoutError)


async def test_settle_thread_keeps_an_outside_cancel_that_meets_a_timeout():
    """받은 취소를 계수에서 되돌리지 않는다 — 되돌리면 timeout 이 바깥 취소를 시간 초과로 바꾼다."""
    running = await _settled_under_timeout(also_canceled=True)

    assert running.cancelled()
