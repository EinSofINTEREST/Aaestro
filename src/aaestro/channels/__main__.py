"""Runs the channel gateway — ``python -m aaestro.channels``.

채널 선언마다 adapter 하나를 띄워 메시지를 대화의 control plane 세션에 넘긴다 (#1166). 한
게이트웨이가 죽으면 프로세스가 죽는다 — 재시작은 컨테이너 정책이 하고,
기록된 메시지는 저장소에서 다시 돈다.
"""

from __future__ import annotations

import asyncio
import functools
import os
import signal
from pathlib import Path
from typing import TYPE_CHECKING

import structlog

from aaestro.catalog import Catalog
from aaestro.channels.control_client import ControlClient
from aaestro.channels.gateway import Gateway
from aaestro.channels.platforms import ADAPTERS, AdapterFactory
from aaestro.channels.platforms.telegram import telegram_adapter
from aaestro.channels.settings import ChannelSettings, channel_settings, config_error
from aaestro.channels.store import ChannelStore
from aaestro.config import RegistryRoots
from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.core.startup import refuse_unsendable_credential, startup_guard
from aaestro.observability.logging import LOG_FORMAT_ENV, LOG_LEVEL_ENV
from aaestro.observability.metrics import (
    METRICS_PORT_ENV,
    Metrics,
    metrics_port_from_env,
    start_metrics_server,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping

    import httpx

log = structlog.get_logger(__name__)

STOP_SIGNALS = (signal.SIGTERM, signal.SIGINT)


def build(
    settings: ChannelSettings,
    environ: Mapping[str, str],
    *,
    metrics: Metrics,
    transport: httpx.AsyncBaseTransport | None = None,
    adapters: Mapping[str, AdapterFactory] = ADAPTERS,
    sleep: Callable[[float], Awaitable[None]] | None = None,
) -> tuple[list[Gateway], ChannelStore, ControlClient]:
    """Assemble one gateway per channel declaration — every check runs before anything opens.

    Raises:
        AaestroError: CONFIG/``CFG_001`` on unreadable declarations, no channel, a platform
            without an adapter, or a credential no request header can carry;
            ``CFG_002`` on a missing credential env key (names only).
    """
    catalog = Catalog.from_config(
        {**RegistryRoots().model_dump(), **settings.registry_roots},
        base=Path(settings.repo_root),
    )
    listing = catalog.channels()
    if listing.problems:
        raise AaestroError(
            category=ErrorCategory.CONFIG,
            code=ErrorCode.CFG_001,
            message="channel declarations could not be read",
            details={"problems": sorted(problem.path for problem in listing.problems)},
        )
    if not listing.items:
        raise config_error("no channel is declared", [])
    # 기본 생성 함수에만 씌운다 — 주입된 다른 생성 함수는 api_base 를 받는다는 보장이 없다
    if settings.telegram_api_base is not None and adapters.get("telegram") is telegram_adapter:
        adapters = {
            **adapters,
            "telegram": functools.partial(telegram_adapter, api_base=settings.telegram_api_base),
        }
    planned: list[tuple[str, AdapterFactory, dict[str, str]]] = []
    for name, channel in sorted(listing.items.items()):
        keys = {"bot": channel.spec.secrets.bot, "app": channel.spec.secrets.app}
        wanted = {slot: key for slot, key in keys.items() if key is not None}
        missing = sorted(key for key in wanted.values() if not environ.get(key, "").strip())
        if missing:
            raise AaestroError(
                category=ErrorCategory.CONFIG,
                code=ErrorCode.CFG_002,
                message="channel credential is not set",
                details={"channel": name, "settings": missing},
            )
        for key in sorted(wanted.values()):
            refuse_unsendable_credential(environ[key], [key], f"channel {name}: ")
        factory = adapters.get(channel.spec.platform)
        if factory is None:
            raise AaestroError(
                category=ErrorCategory.CONFIG,
                code=ErrorCode.CFG_001,
                message="platform adapter not available",
                details={"channel": name, "platform": channel.spec.platform},
            )
        planned.append((name, factory, {slot: environ[key] for slot, key in wanted.items()}))
    store = ChannelStore(settings.store_path)
    control = ControlClient(settings.control_url, settings.token, transport=transport)
    gateways = [
        Gateway(listing.items[name], factory(listing.items[name], secrets), store, control,
                metrics, sleep=sleep, ui_url=settings.ui_url)
        for name, factory, secrets in planned
    ]  # fmt: skip
    return gateways, store, control


async def serve(gateways: list[Gateway], store: ChannelStore, control: ControlClient) -> None:
    """Run every gateway until SIGTERM / SIGINT, then close the store and the client.

    Raises:
        BaseException: Whatever stopped a gateway — 한 채널이 죽으면 나머지도 멈추고
            프로세스가 끝난다.
    """
    loop = asyncio.get_running_loop()
    main = asyncio.current_task()
    stopping = False

    def stop() -> None:
        nonlocal stopping
        stopping = True
        if main is not None:
            main.cancel()

    for signum in STOP_SIGNALS:
        loop.add_signal_handler(signum, stop)
    try:
        async with asyncio.TaskGroup() as group:
            for gateway in gateways:
                group.create_task(gateway.run())
    except asyncio.CancelledError:
        if not stopping:
            raise
        log.info("channel gateway stopped")
    finally:
        for signum in STOP_SIGNALS:
            loop.remove_signal_handler(signum)
        await control.aclose()
        await store.close()


def main() -> None:
    from aaestro.observability.logging import configure

    configure(
        level=os.environ.get(LOG_LEVEL_ENV, "INFO"),
        json_output=os.environ.get(LOG_FORMAT_ENV, "json") == "json",
    )
    metrics = Metrics()
    with startup_guard(log, "channel gateway startup rejected"):
        settings = channel_settings(os.environ)
        metrics_port = metrics_port_from_env(METRICS_PORT_ENV)
        parts = build(settings, os.environ, metrics=metrics)
    start_metrics_server(metrics_port, registry=metrics.registry)
    try:
        asyncio.run(serve(*parts))
    except Exception as err:  # noqa: BLE001 — traceback 만 남지 않게 한 줄로 남기고 끝낸다
        failure = _first_failure(err)
        log.critical(
            "channel gateway stopped on failure",
            error_code=getattr(failure, "code", None),
            cause=type(failure).__name__,
        )
        raise SystemExit(1) from None


def _first_failure(err: BaseException) -> BaseException:
    while isinstance(err, BaseExceptionGroup):
        err = err.exceptions[0]
    return err


if __name__ == "__main__":
    main()
