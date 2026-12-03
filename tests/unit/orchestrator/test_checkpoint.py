"""Unit tests for checkpointer configuration and error mapping."""

from __future__ import annotations

import asyncio

import pytest
from langgraph.checkpoint.base import empty_checkpoint
from langgraph.checkpoint.memory import MemorySaver

from aaestro.core.errors import AaestroError, ErrorCategory
from aaestro.orchestrator.checkpoint import (
    DEFAULT_CHECKPOINTER,
    CheckpointerKind,
    build_checkpointer,
    instrument_checkpointer,
)


def test_default_is_in_memory():
    assert DEFAULT_CHECKPOINTER is CheckpointerKind.MEMORY
    assert isinstance(build_checkpointer(), MemorySaver)


def test_default_keyword_resolves_to_framework_default():
    """토폴로지의 checkpointer: default 는 프레임워크 기본값으로 해석된다."""
    assert isinstance(build_checkpointer("default"), MemorySaver)


def test_memory_kind_builds_saver():
    assert isinstance(build_checkpointer(CheckpointerKind.MEMORY), MemorySaver)


@pytest.mark.parametrize("kind", [CheckpointerKind.REDIS, CheckpointerKind.POSTGRES])
def test_external_backend_requires_url(kind):
    with pytest.raises(AaestroError) as exc_info:
        build_checkpointer(kind)

    assert exc_info.value.code == "CFG_001"
    assert exc_info.value.category is ErrorCategory.CONFIG
    assert "connection url" in exc_info.value.message


def test_unknown_backend_is_rejected_with_cfg_001():
    """설정 오류는 비구조화 ValueError 가 아니라 CFG_001 로 보고돼야 한다."""
    with pytest.raises(AaestroError) as exc_info:
        build_checkpointer("cassandra")

    assert exc_info.value.code == "CFG_001"
    assert exc_info.value.category is ErrorCategory.CONFIG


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
