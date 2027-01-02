"""Runs the Memory Service.

Memory Service 를 프로세스로 실행한다 — ``python -m aaestro.memory``.

09 Access Enforcement 1 이 요구하는 배치다: **저장소 자격증명은 이 프로세스만
갖고**, 에이전트는 불투명 토큰으로 HTTP 를 통해서만 닿는다. 이 진입점이
없으면 그 배치를 컨테이너로 세울 수 없다 (#181).
"""

from __future__ import annotations

import asyncio
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import TYPE_CHECKING, Any

import structlog
import uvicorn

from aaestro.config import CONFIG_DIR_ENV, ENVIRONMENT_ENV, REPO_ROOT_ENV, load_config
from aaestro.core.startup import refuse_unsendable_credential, startup_guard
from aaestro.memory.bootstrap import MemoryDeployment, build_deployment
from aaestro.memory.client import MEMORY_ADMIN_TOKEN_ENV, MEMORY_TOKENS_PATH_ENV
from aaestro.memory.curation import CurationMode, curation_loop
from aaestro.memory.http import on_worker
from aaestro.observability.logging import LOG_FORMAT_ENV, LOG_LEVEL_ENV
from aaestro.observability.metrics import (
    METRICS_PORT_ENV,
    Metrics,
    metrics_port_from_env,
    start_metrics_server,
)
from aaestro.resilience import cancel_all_and_wait

if TYPE_CHECKING:
    from collections.abc import Callable

    from aaestro.config import MemoryCurationConfig

log = structlog.get_logger(__name__)

DEFAULT_PORT = 8090
DEFAULT_ROOT = "/repo"

PORT_ENV = "AAESTRO_MEMORY_PORT"


def _setup_observability() -> Metrics:
    """Configure logging and expose metrics for this process.

    계측 코드가 있어도 여기서 registry 를 만들어 주입하지 않으면 런타임에서는
    아무 것도 흐르지 않는다 — agentd 와 같은 이유다.
    """
    from aaestro.observability.logging import configure

    configure(
        level=os.environ.get(LOG_LEVEL_ENV, "INFO"),
        json_output=os.environ.get(LOG_FORMAT_ENV, "json") == "json",
    )
    metrics = Metrics()
    start_metrics_server(
        metrics_port_from_env(METRICS_PORT_ENV),
        registry=metrics.registry,
    )
    return metrics


def _publish_tokens(tokens: dict[str, str], path: Path) -> None:
    """Write the issued tokens where the runtime can pick them up.

    발급한 토큰을 runtime 이 집어갈 수 있는 곳에 씁니다.

    토큰은 자격증명이 아니라 **범위**를 담은 불투명 문자열이지만, 남의 것을
    쥐면 그 에이전트의 space 에 닿는다 — 소유자만 읽도록 좁힌다.
    """
    import json

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(tokens, indent=2), encoding="utf-8")
    path.chmod(0o600)
    log.info("memory tokens published", **{"agents": len(tokens)})


def _access(metrics: Metrics) -> Any:
    """레지스트리 판정 클라이언트 — 주소와 강제 지점 토큰이 **둘 다** 있어야 켠다.

    하나만 있으면 설정 실수다. 조용히 토큰 모드로 뜨면 운영자는 실시간 회수가 된다고 믿는다.
    """
    from aaestro.access.client import ACCESS_URL_ENV, ENFORCER_TOKEN_ENV, AccessClient
    from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode

    url, token = os.environ.get(ACCESS_URL_ENV), os.environ.get(ENFORCER_TOKEN_ENV)
    if not url and not token:
        return None
    if not (url and token):
        raise AaestroError(
            category=ErrorCategory.CONFIG,
            code=ErrorCode.CFG_001,
            message="memory service registry mode needs both the access URL and enforcer token",
            details={"settings": [ACCESS_URL_ENV, ENFORCER_TOKEN_ENV]},
        )
    refuse_unsendable_credential(token, [ENFORCER_TOKEN_ENV])
    return AccessClient(base_url=url, enforcer_token=token, component="memory", metrics=metrics)


def main() -> None:
    """Run the Memory Service."""
    # 설정 로드 뒤의 기동 실패 (깨진 memoryset 선언 등) 도 같은 한 줄로
    with startup_guard(log, "memory service startup failed"):
        # 포트 설정 읽기 (CFG_001) 도 가드 안 — 로깅 설정이 그보다 먼저라 한 줄은 JSON 이다
        metrics = _setup_observability()
        _start(metrics)


def _start(metrics: Metrics) -> None:
    """설정을 읽고 조립해 서빙한다 — 여기서 올라온 ``AaestroError`` 는 ``main`` 의 가드가 받는다."""
    with startup_guard(log, "configuration rejected"):
        config = load_config(
            os.environ.get(ENVIRONMENT_ENV, "dev"),
            config_dir=os.environ.get(CONFIG_DIR_ENV, "configs"),
        )
    root = Path(os.environ.get(REPO_ROOT_ENV, DEFAULT_ROOT))

    deployment = build_deployment(
        config,
        root=root,
        metrics=metrics,
        access=_access(metrics),
        admin_token=os.environ.get(MEMORY_ADMIN_TOKEN_ENV) or None,
    )

    tokens_path = os.environ.get(MEMORY_TOKENS_PATH_ENV)
    if tokens_path and deployment.access is None:
        _publish_tokens(deployment.tokens, Path(tokens_path))

    port = int(os.environ.get(PORT_ENV, DEFAULT_PORT))
    log.info("memory service starting", port=port)
    _serve(
        deployment,
        port,
        interval_s=config.memory.index_lag_target_s,
        curation=config.memory.curation,
        metrics=metrics,
    )


def _serve(
    deployment: MemoryDeployment,
    port: int,
    *,
    interval_s: float,
    curation: MemoryCurationConfig | None = None,
    metrics: Metrics | None = None,
) -> None:
    """Serve the app while an indexer drains the write queue.

    앱을 서빙하면서 **색인 큐를 비우는 루프**를 함께 돌립니다.

    09 Write Path 는 저장과 색인의 분리를 규정합니다 — append 는 embedding 을
    기다리지 않습니다. 그 대신 **누군가 큐를 비워야** 하고, 그 주체가 없으면
    저장한 기억이 영원히 검색되지 않습니다 (#207).
    """
    asyncio.run(_run(deployment, port, interval_s=interval_s, curation=curation, metrics=metrics))


async def _run(
    deployment: MemoryDeployment,
    port: int,
    *,
    interval_s: float,
    curation: MemoryCurationConfig | None = None,
    metrics: Metrics | None = None,
) -> None:
    """서버와 인덱서 (와 켜져 있으면 정리 루프) 를 함께 돌린다 — 서버가 끝나면 함께 정리한다."""
    server = uvicorn.Server(
        uvicorn.Config(deployment.app, host="0.0.0.0", port=port, log_config=None)  # noqa: S104
    )
    indexing = asyncio.create_task(
        _index_loop(deployment.indexer, interval_s, deployment.worker), name="memory-indexer"
    )
    # 변경 알림을 따라가지 않으면 회수가 캐시 뒤에 묻힌다
    access = deployment.access
    watching = (
        asyncio.create_task(access.watch(), name="memory-access-watch")
        if access is not None
        else None
    )
    curating = _curation_task(deployment, curation, metrics)
    try:
        await server.serve()
    finally:
        # 태스크를 함께 끊는다 — 하나를 기다리는 동안 다른 하나가 취소를 못 받으면 안 된다.
        # 바깥 취소가 와도 연결 정리와 마지막 색인은 하고, 취소는 그 뒤에 마저 전파된다.
        # 정리 회차가 worker 에 넣은 저장소 작업은 끊겨도 끝까지 돈다 (on_worker 의 shield)
        try:
            background = [t for t in (indexing, watching, curating) if t is not None]
            failures = await cancel_all_and_wait(background)
            for task, err in failures.items():
                log.warning(
                    "background task failed at shutdown", task=task.get_name(), exc_info=err
                )
        finally:
            try:
                try:
                    await _close_decision(deployment)
                finally:
                    # 닫기를 기다리다 취소돼도 access 정리는 돈다 — 취소는 그 뒤에 그대로 전파된다
                    if access is not None:
                        await access.aclose()
            finally:
                # 종료 직전 한 번 더 비운다 — 버리면 그 항목은 영원히 검색되지 않는다.
                # 같은 worker 에 넣고 닫기를 기다린다: 진행 중이던 drain 이 끝난 뒤에 돈다.
                # 서빙이 끝난 뒤라 루프를 막아도 되고, 막아야 바깥 취소가 마지막 drain 을
                # 건너뛰지 못한다
                deployment.worker.submit(_drain_once, deployment.indexer)
                deployment.worker.shutdown(wait=True)


async def _close_decision(deployment: MemoryDeployment) -> None:
    """정리 provider 의 HTTP 클라이언트를 닫는다 — 실패는 WARN 만, 나머지 정리를 막지 않는다."""
    decision = deployment.decision
    close = getattr(decision.provider, "aclose", None) if decision is not None else None
    if close is None:
        return
    try:
        await close()
    except Exception as err:  # noqa: BLE001 — 닫기 실패가 access · worker 정리를 막지 않는다
        log.warning("memory curation decision client close failed", exc_info=err)


def _curation_task(
    deployment: MemoryDeployment,
    settings: MemoryCurationConfig | None,
    metrics: Metrics | None,
) -> asyncio.Task[None] | None:
    """정리 루프 태스크 — ``mode: off`` 거나 대상 space 가 없으면 띄우지 않는다 (#1232)."""
    if settings is None or settings.mode == "off" or deployment.store is None:
        return None
    if not deployment.curation_targets:
        log.info("memory curation has no curated spaces", curation_mode=settings.mode)
        return None
    worker = deployment.worker

    async def run[T](fn: Callable[..., T], /, *args: Any, **kwargs: Any) -> T:
        return await on_worker(worker, fn, *args, **kwargs)

    return asyncio.create_task(
        curation_loop(
            deployment.curation_targets,
            store=deployment.store,
            decision=deployment.decision,
            mode=CurationMode(settings.mode),
            interval_s=settings.interval_s,
            forget=deployment.app.state.memory_forget,
            run=run,
            metrics=metrics,
        ),
        name="memory-curation",
    )


async def _index_loop(indexer: Any, interval_s: float, worker: ThreadPoolExecutor) -> None:
    """주기적으로 큐를 비운다 — 목표 지연은 설정이 정한다.

    drain 은 저장소 worker 에서 돈다 (#1032) — 임베딩 호출 동안 이벤트 루프가 서면 health 도 선다.
    """
    if indexer is None:
        return
    while True:
        await asyncio.sleep(interval_s)
        await on_worker(worker, _drain_once, indexer)


def _drain_once(indexer: Any) -> None:
    """한 번 비운다 — 실패가 서비스를 죽이지 않는다 (09 Write Path 3).

    누적 실패는 `IndexQueue` 가 `MEM_003` 으로 드러내고 재시도를 위해 항목을
    큐에 남긴다 — 여기서 또 재시도하면 이중이다.
    """
    if indexer is None:
        return
    try:
        indexed = indexer.drain()
    except Exception as err:  # noqa: BLE001 — 어떤 실패도 서비스를 죽이면 안 된다
        log.warning("memory indexing pass failed", exc_info=err)
        return
    if indexed:
        log.debug("memory indexing pass", **{"entries": indexed})


if __name__ == "__main__":
    main()
