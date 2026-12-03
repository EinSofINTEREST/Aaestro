"""Checkpointer configuration and error mapping.

Checkpointer 설정과 에러 변환. 노드 완료마다 state 를 저장해 실패 시
마지막 checkpoint 에서 재개할 수 있게 한다 — 데이터 손실 없는 재개가 목표다.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Any, cast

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
    from collections.abc import Awaitable, Callable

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


def _storage_error(code: ErrorCode, message: str, **details: Any) -> AaestroError:
    """Checkpoint 저장소 실패를 STORAGE 카테고리로 변환한다."""
    return AaestroError(
        category=ErrorCategory.STORAGE,
        code=code,
        message=message,
        retryable=True,
        details=details,
    )


def build_checkpointer(
    kind: CheckpointerKind | str = DEFAULT_CHECKPOINTER,
    *,
    url: str | None = None,
) -> BaseCheckpointSaver[Any]:
    """Build a checkpointer for the configured backend.

    설정된 백엔드의 checkpointer 를 만듭니다. ``default`` 는 프레임워크 기본값
    (in-memory) 으로 해석됩니다.

    Args:
        kind: Backend kind, or ``"default"`` to use the framework default.
        url: Connection URL required by external backends.

    Returns:
        A LangGraph checkpointer instance.

    Raises:
        AaestroError: CONFIG/``CFG_001`` if the backend is unknown or misconfigured.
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

        return MemorySaver()

    if url is None:
        raise AaestroError(
            category=ErrorCategory.CONFIG,
            code=ErrorCode.CFG_001,
            message=f"checkpointer '{resolved}' requires a connection url",
            details={"checkpointer": str(resolved)},
        )

    # Redis/Postgres saver 는 선택 의존성 — 미설치 시 설정 오류로 보고한다
    try:
        if resolved is CheckpointerKind.REDIS:
            return cast("BaseCheckpointSaver[Any]", _deferred_redis_saver(url))

        # **비동기 saver 여야 한다**: 오케스트레이터는 `ainvoke` 로 그래프를
        # 굴리는데 동기 PostgresSaver 는 `aget_tuple` 이 NotImplementedError 다.
        # 이것은 redis 경로에도 똑같이 적용된다 (위)
        #
        # ``from_conn_string`` 은 context manager 를 돌려준다 — 그것을
        # checkpointer 로 쓰면 그래프에 물리는 순간 깨진다
        return cast("BaseCheckpointSaver[Any]", _deferred_postgres_saver(url))
    except ImportError as err:
        raise AaestroError(
            category=ErrorCategory.CONFIG,
            code=ErrorCode.CFG_001,
            message=f"checkpointer backend not installed: {resolved}",
            details={"checkpointer": str(resolved)},
        ) from err


def _deferred_redis_saver(url: str) -> Any:
    """Build an async Redis saver whose schema is prepared on first use.

    postgres 와 같은 이유로 미룬다 — ``build_checkpointer`` 는 동기이고
    ``setup()`` 은 비동기다. 다만 redis 는 생성자가 동기라 커넥션 자체는
    바로 만들 수 있고, 미룰 것은 인덱스 준비뿐이다.
    """
    from langgraph.checkpoint.redis.aio import AsyncRedisSaver

    class DeferredAsyncRedisSaver(AsyncRedisSaver):
        """첫 사용 시 인덱스를 준비하는 saver."""

        def __init__(self) -> None:
            super().__init__(redis_url=url)
            self._prepared = False
            self._prepare_lock = asyncio.Lock()

        async def _prepare(self) -> None:
            if self._prepared:
                return
            async with self._prepare_lock:
                if self._prepared:
                    return
                await AsyncRedisSaver.asetup(self)
                self._prepared = True

        async def aget_tuple(self, config: Any) -> Any:
            await self._prepare()
            return await AsyncRedisSaver.aget_tuple(self, config)

        async def alist(self, config: Any, **kwargs: Any) -> Any:
            await self._prepare()
            async for item in AsyncRedisSaver.alist(self, config, **kwargs):
                yield item

        async def aput(self, config: Any, *args: Any, **kwargs: Any) -> Any:
            await self._prepare()
            return await AsyncRedisSaver.aput(self, config, *args, **kwargs)

        async def aput_writes(self, config: Any, *args: Any, **kwargs: Any) -> Any:
            await self._prepare()
            return await AsyncRedisSaver.aput_writes(self, config, *args, **kwargs)

        async def aclose(self) -> None:
            """Release the client this saver opened — 여는 쪽이 닫는다.

            라이브러리의 `__aexit__` 에 위임한다: 커넥션 풀 해제와 redisvl
            인덱스의 클라이언트 참조 정리까지 거기 들어 있어, 직접
            `aclose()` 만 부르면 그 둘이 빠진다.
            """
            await AsyncRedisSaver.__aexit__(self, None, None, None)
            self._prepared = False

    return DeferredAsyncRedisSaver()


def _deferred_postgres_saver(url: str) -> Any:
    """Build an async Postgres saver whose schema is prepared on first use.

    ``build_checkpointer`` 는 동기이고 CLI 는 ``asyncio.run`` 밖에서 부른다 —
    커넥션 열기와 ``setup()`` 은 모두 비동기라 여기서 미룬다.

    LangGraph 는 checkpointer 를 **isinstance 로 검사**하므로 덕타이핑 래퍼는
    통하지 않는다 — 실제 saver 를 상속한다.
    """
    from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
    from psycopg import AsyncConnection
    from psycopg.rows import dict_row

    class DeferredAsyncPostgresSaver(AsyncPostgresSaver):
        """첫 사용 시 커넥션을 열고 스키마를 준비하는 saver."""

        def __init__(self) -> None:
            self._url = url
            self._prepared = False
            self._lock = asyncio.Lock()
            # 부모 생성자는 커넥션을 요구한다 — 준비 전에는 넘길 것이 없다
            self.conn = None  # type: ignore[assignment]
            self.pipe = None
            self.serde = AsyncPostgresSaver.serde

        async def _prepare(self) -> None:
            if self._prepared:
                return
            async with self._lock:
                if self._prepared:
                    return
                connection = await AsyncConnection.connect(
                    self._url, autocommit=True, row_factory=dict_row
                )
                try:
                    AsyncPostgresSaver.__init__(self, conn=connection)
                    await AsyncPostgresSaver.setup(self)
                except BaseException:
                    # setup 이 실패하면 이 커넥션은 주인을 잃는다 — 재시도마다
                    # 하나씩 쌓여, 스키마가 안 만들어지는 것보다 먼저 커넥션
                    # 상한에 부딪힌다
                    await connection.close()
                    self.conn = None  # type: ignore[assignment]
                    raise
                self._prepared = True

        async def aget_tuple(self, config: Any) -> Any:
            await self._prepare()
            return await AsyncPostgresSaver.aget_tuple(self, config)

        async def alist(self, config: Any, **kwargs: Any) -> Any:
            await self._prepare()
            async for item in AsyncPostgresSaver.alist(self, config, **kwargs):
                yield item

        async def aput(self, config: Any, *args: Any, **kwargs: Any) -> Any:
            await self._prepare()
            return await AsyncPostgresSaver.aput(self, config, *args, **kwargs)

        async def aput_writes(self, config: Any, *args: Any, **kwargs: Any) -> Any:
            await self._prepare()
            return await AsyncPostgresSaver.aput_writes(self, config, *args, **kwargs)

        async def aclose(self) -> None:
            """Close the connection this saver opened.

            **여는 쪽이 닫는다.** 커넥션은 `_prepare` 안에서 이 객체가 열었고
            밖에서 넘겨받은 것이 아니므로, 정리 책임도 여기 있다. 한 번도
            쓰이지 않아 아직 열지 않았다면 할 일이 없다.

            상주 프로세스(service run)는 이것을 부르지 않으면 커넥션을 물고
            있는다 — CLI 단발 실행은 프로세스 종료로 정리되지만 그것에
            기대면 소유자가 코드에 드러나지 않는다.
            """
            if not self._prepared:
                return
            async with self._lock:
                if not self._prepared:
                    return
                await self.conn.close()
                self._prepared = False

    return DeferredAsyncPostgresSaver()


async def close_checkpointer(checkpointer: BaseCheckpointSaver[Any]) -> None:
    """Release whatever the checkpointer holds.

    checkpointer 가 쥔 자원을 놓아줍니다. 백엔드마다 정리할 것이 다르고
    (in-memory 는 아무 것도 없다) 호출자는 어느 백엔드인지 알 필요가 없어야
    하므로, 그 분기를 여기서 흡수합니다.

    Args:
        checkpointer: The checkpointer built by `build_checkpointer`.
    """
    closer = getattr(checkpointer, "aclose", None)
    if closer is None:
        return
    await closer()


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
