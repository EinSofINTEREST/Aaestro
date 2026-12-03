"""Unit tests for checkpointer configuration and error mapping."""

from __future__ import annotations

import asyncio
import contextlib

import pytest
from langgraph.checkpoint.base import empty_checkpoint
from langgraph.checkpoint.memory import MemorySaver

from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.orchestrator.checkpoint import (
    DEFAULT_CHECKPOINTER,
    CheckpointerKind,
    instrument_checkpointer,
    open_checkpointer,
)

SECRET_URL = "postgresql://aaestro:s3cret-pw@db.internal:5432/runs"


async def _opened(kind=DEFAULT_CHECKPOINTER, **kwargs):
    async with open_checkpointer(kind, **kwargs) as saver:
        return saver


async def test_default_is_in_memory():
    assert DEFAULT_CHECKPOINTER is CheckpointerKind.MEMORY
    assert isinstance(await _opened(), MemorySaver)


async def test_default_keyword_resolves_to_framework_default():
    """토폴로지의 checkpointer: default 는 프레임워크 기본값으로 해석된다."""
    assert isinstance(await _opened("default"), MemorySaver)


async def test_memory_kind_opens_a_saver():
    assert isinstance(await _opened(CheckpointerKind.MEMORY), MemorySaver)


@pytest.mark.parametrize("kind", [CheckpointerKind.REDIS, CheckpointerKind.POSTGRES])
async def test_external_backend_requires_url(kind):
    with pytest.raises(AaestroError) as exc_info:
        await _opened(kind)

    assert exc_info.value.code == "CFG_001"
    assert exc_info.value.category is ErrorCategory.CONFIG
    assert "connection url" in exc_info.value.message


async def test_unknown_backend_is_rejected_with_cfg_001():
    """설정 오류는 비구조화 ValueError 가 아니라 CFG_001 로 보고돼야 한다."""
    with pytest.raises(AaestroError) as exc_info:
        await _opened("cassandra")

    assert exc_info.value.code == "CFG_001"
    assert exc_info.value.category is ErrorCategory.CONFIG


class FakeSaver(MemorySaver):
    """라이브러리 saver 대역 — ``from_conn_string`` 컨텍스트의 진입 · 종료와 setup 을 기록한다."""

    def __init__(self, events: list[str], *, setup_error: Exception | None = None) -> None:
        super().__init__()
        self.events = events
        self.setup_error = setup_error

    async def setup(self) -> None:
        self.events.append("setup")
        if self.setup_error is not None:
            raise self.setup_error


def _factory(events: list[str], *, enter_error: Exception | None = None, **kwargs):
    @contextlib.asynccontextmanager
    async def from_conn_string(url):
        events.append(f"enter {url}")
        if enter_error is not None:
            raise enter_error
        try:
            yield FakeSaver(events, **kwargs)
        finally:
            events.append("exit")

    return from_conn_string


@pytest.fixture
def postgres(monkeypatch):
    from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

    def install(events, **kwargs):
        monkeypatch.setattr(AsyncPostgresSaver, "from_conn_string", _factory(events, **kwargs))

    return install


@pytest.fixture
def redis(monkeypatch):
    from langgraph.checkpoint.redis.aio import AsyncRedisSaver

    def install(events, **kwargs):
        monkeypatch.setattr(AsyncRedisSaver, "from_conn_string", _factory(events, **kwargs))

    return install


async def test_postgres_opens_through_the_library_context_and_prepares_the_schema(postgres):
    events: list[str] = []
    postgres(events)

    async with open_checkpointer("postgres", url=SECRET_URL) as saver:
        assert events == [f"enter {SECRET_URL}", "setup"]
        assert isinstance(saver, FakeSaver)

    assert events[-1] == "exit", "블록을 나가면 연 커넥션을 닫아야 한다"


async def test_redis_relies_on_the_library_context_to_prepare(redis):
    """redis 의 컨텍스트 진입이 인덱스를 준비한다 — setup 을 따로 부르지 않는다."""
    events: list[str] = []
    redis(events)

    async with open_checkpointer("redis", url="redis://r:6379"):
        assert events == ["enter redis://r:6379"]

    assert events[-1] == "exit"


async def test_an_error_inside_the_block_still_closes_and_is_not_converted(postgres):
    """블록 안의 실패는 저장소 연결 실패가 아니다 — 그대로 올라가고 커넥션은 닫힌다."""
    events: list[str] = []
    postgres(events)

    with pytest.raises(LookupError):
        async with open_checkpointer("postgres", url=SECRET_URL):
            raise LookupError("run failed")

    assert events[-1] == "exit"


@pytest.mark.parametrize("backend", ["postgres", "redis"])
async def test_an_unreachable_store_is_stor_002_without_the_url(backend, request):
    """에러 자신 (메시지 · details) 에는 URL 이 없고, 진단을 위해 원인은 잇는다 (05)."""
    cause = OSError("connection refused")
    request.getfixturevalue(backend)([], enter_error=cause)

    with pytest.raises(AaestroError) as exc_info:
        await _opened(backend, url=SECRET_URL)

    error = exc_info.value
    assert (error.category, error.code, error.retryable) == (
        ErrorCategory.STORAGE,
        ErrorCode.STOR_002,
        True,
    )
    assert error.details == {"checkpointer": backend, "cause": "OSError"}
    assert error.__cause__ is cause
    assert "s3cret-pw" not in f"{error} {error.details}"


async def test_a_failed_setup_closes_the_connection_and_is_stor_002(postgres):
    """setup 이 실패하면 이미 연 커넥션은 주인을 잃는다 — 재시도마다 쌓여 상한에 먼저 닿는다."""
    events: list[str] = []
    cause = RuntimeError("schema creation failed")
    postgres(events, setup_error=cause)

    with pytest.raises(AaestroError) as exc_info:
        await _opened("postgres", url=SECRET_URL)

    assert exc_info.value.code == ErrorCode.STOR_002
    assert exc_info.value.__cause__ is cause
    assert events == [f"enter {SECRET_URL}", "setup", "exit"]


async def test_cancellation_while_opening_is_not_converted(postgres):
    postgres([], enter_error=asyncio.CancelledError())

    with pytest.raises(asyncio.CancelledError):
        await _opened("postgres", url=SECRET_URL)


async def test_a_missing_driver_is_cfg_001(monkeypatch):
    """선택 의존성이 없으면 저장소 장애가 아니라 설정 오류다."""
    import sys

    monkeypatch.setitem(sys.modules, "langgraph.checkpoint.postgres.aio", None)

    with pytest.raises(AaestroError) as exc_info:
        await _opened("postgres", url=SECRET_URL)

    assert exc_info.value.code == ErrorCode.CFG_001


class RaisingSaver(MemorySaver):
    """저장 · 복원이 주어진 예외로 실패하는 saver 대역."""

    def __init__(self, error: BaseException) -> None:
        super().__init__()
        self.error = error

    async def aput(self, config, checkpoint, metadata, new_versions):
        raise self.error

    async def aget_tuple(self, config):
        raise self.error


def _instrumented(error: BaseException) -> RaisingSaver:
    from prometheus_client import CollectorRegistry

    from aaestro.observability.metrics import Metrics

    saver = RaisingSaver(error)
    instrument_checkpointer(saver, Metrics(registry=CollectorRegistry()))
    return saver


THREAD = {"configurable": {"thread_id": "r"}}


async def test_instrumented_save_converts_failure_to_stor_001():
    saver = _instrumented(OSError("disk full"))

    with pytest.raises(AaestroError) as exc_info:
        await saver.aput(THREAD, {}, {}, {})

    assert exc_info.value.code == "STOR_001"
    assert exc_info.value.category is ErrorCategory.STORAGE
    assert exc_info.value.retryable is True
    assert exc_info.value.details == {"thread_id": "r"}
    assert isinstance(exc_info.value.__cause__, OSError)


async def test_instrumented_restore_converts_failure_to_stor_002():
    saver = _instrumented(OSError("corrupt"))

    with pytest.raises(AaestroError) as exc_info:
        await saver.aget_tuple(THREAD)

    assert exc_info.value.code == "STOR_002"


async def test_instrumented_saver_passes_through_values():
    from prometheus_client import CollectorRegistry

    from aaestro.observability.metrics import Metrics

    saver = MemorySaver()
    instrument_checkpointer(saver, Metrics(registry=CollectorRegistry()))

    assert isinstance(saver, MemorySaver)  # LangGraph 는 isinstance 로 검사한다
    assert await saver.aget_tuple(THREAD) is None


async def test_instrumented_saver_does_not_rewrap_aaestro_errors():
    """이미 구조화된 에러는 그대로 전파한다 (이중 변환 방지)."""
    original = AaestroError(
        category=ErrorCategory.STORAGE, code="STOR_003", message="registry error"
    )
    saver = _instrumented(original)

    with pytest.raises(AaestroError) as exc_info:
        await saver.aput(THREAD, {}, {}, {})

    assert exc_info.value is original


async def test_instrumented_saver_does_not_swallow_cancellation():
    """취소는 STOR_* 로 감싸지 않고 그대로 전파돼야 한다 (drain/shutdown 경로)."""
    saver = _instrumented(asyncio.CancelledError())

    with pytest.raises(asyncio.CancelledError):
        await saver.aput(THREAD, {}, {}, {})

    with pytest.raises(asyncio.CancelledError):
        await saver.aget_tuple(THREAD)


def test_checkpoint_failed_series_are_exposed_at_zero_before_any_failure():
    # 첫 실패가 첫 샘플이면 CheckpointFailures 의 rate() 가 놓친다
    from prometheus_client import CollectorRegistry

    from aaestro.observability.metrics import Metrics
    from aaestro.orchestrator.telemetry import CheckpointTelemetry

    metrics = Metrics(registry=CollectorRegistry())

    CheckpointTelemetry(metrics)

    for operation in ("save", "load"):
        sample = metrics.registry.get_sample_value(
            "aaestro_checkpoint_operations_total", {"operation": operation, "status": "failed"}
        )
        assert sample == 0.0, operation


def test_run_submitter_exposes_checkpoint_failed_series_before_any_operation():
    # 첫 연산이 곧 첫 실패여도 시계열은 0 에서 시작해야 한다 — 연산마다 만드는 계측으론 늦다
    from prometheus_client import CollectorRegistry

    from aaestro.observability.metrics import Metrics
    from aaestro.orchestrator.submit import RunSubmitter

    metrics = Metrics(registry=CollectorRegistry())

    RunSubmitter(runtime=object(), checkpointer=MemorySaver(), metrics=metrics)  # type: ignore[arg-type]

    sample = metrics.registry.get_sample_value(
        "aaestro_checkpoint_operations_total", {"operation": "save", "status": "failed"}
    )
    assert sample == 0.0


def _saved(metrics) -> float:
    return (
        metrics.counter("aaestro_checkpoint_operations_total")
        .labels(operation="save", status="completed")
        ._value.get()
    )


async def test_metrics_given_after_a_plain_wrap_start_counting():
    """registry 없이 먼저 감싼 saver 도 나중에 받은 registry 로 센다 (#858) — 조용한 무시 없음."""
    from prometheus_client import CollectorRegistry

    from aaestro.observability.metrics import Metrics

    saver = MemorySaver()
    instrument_checkpointer(saver)
    metrics = Metrics(registry=CollectorRegistry())
    instrument_checkpointer(saver, metrics)
    instrument_checkpointer(saver, metrics)  # 같은 registry 는 다시 감싸지 않는다

    config = {"configurable": {"thread_id": "r", "checkpoint_ns": ""}}
    await saver.aput(config, empty_checkpoint(), {}, {})

    assert _saved(metrics) == 1


async def test_a_second_registry_keeps_counting_into_the_first():
    """한 saver 의 연산을 두 registry 에 나눠 세지 않는다 — 처음 것이 이기고 WARN 이 남는다."""
    from prometheus_client import CollectorRegistry
    from structlog.testing import capture_logs

    from aaestro.observability.metrics import Metrics

    saver = MemorySaver()
    first, second = Metrics(registry=CollectorRegistry()), Metrics(registry=CollectorRegistry())
    instrument_checkpointer(saver, first)
    with capture_logs() as logs:
        instrument_checkpointer(saver, second)

    config = {"configurable": {"thread_id": "r", "checkpoint_ns": ""}}
    await saver.aput(config, empty_checkpoint(), {}, {})

    assert (_saved(first), _saved(second)) == (1, 0)
    assert [(entry["log_level"], entry["checkpointer"]) for entry in logs] == [
        ("warning", type(saver).__name__)
    ]
