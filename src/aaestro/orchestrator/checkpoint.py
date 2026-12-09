"""Checkpointer configuration and error mapping.

Checkpointer 설정과 에러 변환. 노드 완료마다 state 를 저장해 실패 시
마지막 checkpoint 에서 재개할 수 있게 한다 — 데이터 손실 없는 재개가 목표다.
"""

from __future__ import annotations

from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Any

import structlog
from langgraph.checkpoint.base import BaseCheckpointSaver

from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.orchestrator.telemetry import (
    OPERATION_LOAD,
    OPERATION_SAVE,
    STATUS_COMPLETED,
    STATUS_FAILED,
    CheckpointTelemetry,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable

    from aaestro.observability.metrics import Metrics

log = structlog.get_logger(__name__)


class CheckpointerKind(StrEnum):
    """Checkpointer 백엔드 종류.

    dev 는 in-memory, 프로덕션은 외부 저장소를 쓴다 (오케스트레이터 다중 인스턴스 전제).
    """

    MEMORY = "memory"
    REDIS = "redis"
    POSTGRES = "postgres"


DEFAULT_CHECKPOINTER = CheckpointerKind.MEMORY

_KIND_MARK = "_aaestro_checkpointer_kind"


def mark_checkpointer_kind(checkpointer: BaseCheckpointSaver[Any], kind: CheckpointerKind) -> None:
    """Record which configured backend a saver was opened for.

    saver 가 어느 설정 백엔드로 열렸는지 남깁니다 — ``open_checkpointer`` 가 붙입니다.
    """
    setattr(checkpointer, _KIND_MARK, kind)


def durable_checkpointer(checkpointer: BaseCheckpointSaver[Any] | None) -> bool:
    """Whether checkpoints outlive the process — judged by the configured backend.

    설정된 백엔드가 memory 가 아닌지로 판정합니다 (saver 타입이 아니라). 종류 표시가 없는
    saver (``open_checkpointer`` 를 거치지 않고 붙인 것) 는 durable 로 보지 않습니다.
    """
    kind = getattr(checkpointer, _KIND_MARK, None)
    return kind is not None and kind is not CheckpointerKind.MEMORY


def _storage_error(code: ErrorCode, message: str, **details: Any) -> AaestroError:
    """Checkpoint 저장소 실패를 STORAGE 카테고리로 변환한다."""
    return AaestroError(
        category=ErrorCategory.STORAGE,
        code=code,
        message=message,
        retryable=True,
        details=details,
    )


@asynccontextmanager
async def open_checkpointer(
    kind: CheckpointerKind | str = DEFAULT_CHECKPOINTER,
    *,
    url: str | None = None,
) -> AsyncIterator[BaseCheckpointSaver[Any]]:
    """Open a checkpointer for the configured backend and close it on exit.

    설정된 백엔드의 checkpointer 를 열고, 블록을 나갈 때 닫습니다. ``default`` 는 프레임워크
    기본값 (in-memory) 으로 해석됩니다. 외부 백엔드는 라이브러리의 ``from_conn_string``
    컨텍스트로 열고 스키마 · 인덱스를 준비한 뒤 넘깁니다 — 여는 쪽 (이 블록의 소유자) 이
    닫습니다. 커넥션은 연 이벤트 루프에 묶이므로 그 루프 안에서 엽니다.

    Args:
        kind: Backend kind, or ``"default"`` to use the framework default.
        url: Connection URL required by external backends.

    Yields:
        A LangGraph checkpointer ready for use.

    Raises:
        AaestroError: CONFIG/``CFG_001`` if the backend is unknown, misconfigured or not
            installed; STORAGE/``STOR_002`` if the store cannot be reached or prepared.
    """
    try:
        resolved = DEFAULT_CHECKPOINTER if kind == "default" else CheckpointerKind(kind)
    except ValueError as err:
        raise AaestroError(
            category=ErrorCategory.CONFIG,
            code=ErrorCode.CFG_001,
            message=f"unknown checkpointer backend: {kind}",
            details={"checkpointer": str(kind)},
        ) from err

    if resolved is CheckpointerKind.MEMORY:
        from langgraph.checkpoint.memory import MemorySaver

        memory = MemorySaver()
        mark_checkpointer_kind(memory, resolved)
        yield memory
        return

    if url is None:
        raise AaestroError(
            category=ErrorCategory.CONFIG,
            code=ErrorCode.CFG_001,
            message=f"checkpointer '{resolved}' requires a connection url",
            details={"checkpointer": str(resolved)},
        )

    # Redis/Postgres saver 는 선택 의존성 — 미설치 시 설정 오류로 보고한다.
    # 오케스트레이터는 ``ainvoke`` 로 굴리므로 비동기 saver 여야 한다
    try:
        if resolved is CheckpointerKind.REDIS:
            from langgraph.checkpoint.redis.aio import AsyncRedisSaver as Saver
        else:
            from langgraph.checkpoint.postgres.aio import (  # type: ignore[assignment]
                AsyncPostgresSaver as Saver,
            )
    except ImportError as err:
        raise AaestroError(
            category=ErrorCategory.CONFIG,
            code=ErrorCode.CFG_001,
            message=f"checkpointer backend not installed: {resolved}",
            details={"checkpointer": str(resolved)},
        ) from err

    async with AsyncExitStack() as stack:
        try:
            # redis 는 컨텍스트 진입이 인덱스를 준비한다. postgres 는 setup 을 따로 부른다 —
            # 실패하면 스택이 이미 연 커넥션을 닫는다
            saver = await stack.enter_async_context(Saver.from_conn_string(url))
            if resolved is CheckpointerKind.POSTGRES:
                await saver.setup()
            mark_checkpointer_kind(saver, resolved)
        except Exception as err:
            # 원인을 잇는다 (05 원인 보존) — 진단 가능성을 택했다. 드라이버 예외 문구에
            # 연결 문자열 조각이 실릴 수 있다는 위험은 감수한다
            raise _storage_error(
                ErrorCode.STOR_002,
                "checkpoint store unavailable",
                checkpointer=str(resolved),
                cause=type(err).__name__,
            ) from err
        yield saver


# LangGraph 가 저장 · 복원에 부르는 async 메서드 — 오케스트레이터는 ``ainvoke`` 로만 굴린다.
# 동기 메서드는 감싸지 않는다: MemorySaver 의 async 메서드가 동기 메서드를 불러 두 번 센다
_INSTRUMENTED: tuple[tuple[str, ErrorCode, str, str], ...] = (
    ("aput", ErrorCode.STOR_001, "checkpoint save failed", OPERATION_SAVE),
    ("aput_writes", ErrorCode.STOR_001, "checkpoint save failed", OPERATION_SAVE),
    ("aget_tuple", ErrorCode.STOR_002, "checkpoint restore failed", OPERATION_LOAD),
)
_INSTRUMENTED_MARK = "_aaestro_instrumented"


def instrument_checkpointer(
    checkpointer: BaseCheckpointSaver[Any], metrics: Metrics | None = None
) -> None:
    """Count checkpoint saves and restores, and map their failures to STORAGE.

    LangGraph 가 실제로 부르는 저장 (``aput`` · ``aput_writes``) 과 복원 (``aget_tuple``) 을
    인스턴스에서 감싸 실패를 ``STOR_001`` / ``STOR_002`` 로 변환하고 (05 boundary — 항상),
    registry 가 있으면 ``aaestro_checkpoint_operations_total`` 을 셉니다. 감싸기는 인스턴스
    속성이라 saver 의 타입 — LangGraph 의 isinstance 검사 — 은 그대로입니다.
    같은 saver 를 두 번 감싸지 않습니다. 앞서 registry 없이 감싼 saver 에 registry 를 주면
    그때부터 셉니다. 이미 다른 registry 로 세는 saver 는 처음 registry 로 계속 세고 새 것은 WARN 과
    함께 무시합니다 — 연산을 두 registry 에 나눠 세면 어느 쪽 ``CheckpointFailures`` 도 전부를 보지
    못하고, saver 를 함께 쓰는 submitter 들 (각자 registry) 을 기동 실패로 만들지 않습니다.

    Args:
        checkpointer: The saver the compiled graphs will use.
        metrics: Registry the counter lives in — ``None`` 이면 변환만 합니다.
    """
    state: _Instrumentation | None = getattr(checkpointer, _INSTRUMENTED_MARK, None)
    if state is None:
        state = _Instrumentation()
        for name, code, message, operation in _INSTRUMENTED:
            setattr(
                checkpointer,
                name,
                _counted(getattr(checkpointer, name), code, message, operation, state),
            )
        setattr(checkpointer, _INSTRUMENTED_MARK, state)
    if metrics is None or metrics is state.metrics:
        return
    if state.metrics is not None:
        # 조립 시점 (submitter 생성) 이라 graph · run_id 가 아직 없다 — saver 종류로 가린다
        log.warning(
            "checkpointer already counted into another metrics registry, keeping the first",
            checkpointer=type(checkpointer).__name__,
        )
        return
    state.metrics = metrics
    state.telemetry = CheckpointTelemetry(metrics)


@dataclass
class _Instrumentation:
    """감싼 saver 가 세는 곳 — 감싼 뒤에 registry 를 붙일 수 있게 메서드가 이것을 읽는다."""

    metrics: Metrics | None = None
    telemetry: CheckpointTelemetry | None = None


def _counted(
    method: Callable[..., Awaitable[Any]],
    code: ErrorCode,
    message: str,
    operation: str,
    state: _Instrumentation,
) -> Callable[..., Awaitable[Any]]:
    """saver 메서드 하나를 결과 계측 + 실패 변환으로 감싼다."""

    def record(status: str) -> None:
        if state.telemetry is not None:
            state.telemetry.operation(operation=operation, status=status)

    async def counted(config: Any, *args: Any, **kwargs: Any) -> Any:
        try:
            result = await method(config, *args, **kwargs)
        except AaestroError:
            record(STATUS_FAILED)
            raise
        except Exception as err:
            # CancelledError 는 Exception 이 아니다 — 세지 않고 그대로 전파된다 (drain 경로)
            record(STATUS_FAILED)
            thread_id = config.get("configurable", {}).get("thread_id")
            raise _storage_error(code, message, thread_id=thread_id) from err
        record(STATUS_COMPLETED)
        return result

    return counted
