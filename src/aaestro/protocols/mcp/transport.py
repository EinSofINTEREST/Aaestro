"""MCP transport patterns — stdio, sidecar, external.

전송 3 패턴. 격리 경계는 컨테이너 경계다 — stdio 서버는 소유 에이전트 컨테이너
내부에서만 돌고, sidecar 는 그 에이전트 전용이며, external 은 자격증명이
에이전트별로 분리된다 (03 Placement).
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

import structlog
from tenacity import AsyncRetrying, RetryCallState, retry_if_exception, stop_after_attempt

from aaestro.core.body_caps import EGRESS_MCP_BODY_MAX_BYTES
from aaestro.core.errors import AaestroError
from aaestro.core.manifest import McpTransport, sidecar_host, sidecar_url
from aaestro.core.startup import refuse_unsendable_credential
from aaestro.observability.logging import LogField
from aaestro.protocols.mcp.errors import startup_failed
from aaestro.protocols.mcp.session import Connection, ToolResult

if TYPE_CHECKING:
    from aaestro.core.manifest import McpServerSpec

log = structlog.get_logger(__name__)

MCP_PROXY_URL_ENV = "AAESTRO_MCP_PROXY_URL"
"""runtime 이 이그레스 프록시를 켰을 때 넣는 원격 MCP 종단 주소."""
ACCESS_ASK_TIMEOUT_ENV = "AAESTRO_ACCESS_ASK_TIMEOUT_S"
"""프록시가 `ask` 판정 호출을 붙잡는 최대 시간 (초, 설정 ``access.ask_timeout_s``, #1073) —
runtime 이 프록시를 쓰는 배포의 agentd 에 넣는다. 원격 MCP 도구 상한이 이 보류를 견디게 한다."""

DEPLOYMENT_ID_ENV = "AAESTRO_DEPLOYMENT_ID"
"""runtime 이 컨테이너마다 넣는 배포 id — `MCP_SIDECARS_ENV` 를 주지 않는 옛 control plane 아래서
agentd 가 이것으로 자기 사이드카의 옛 (#476) 주소를 계산한다."""

MCP_SIDECARS_ENV = "AAESTRO_MCP_SIDECARS"
"""runtime 이 사이드카를 선언한 에이전트에 넣는 서버 → 사이드카 호스트 (JSON 객체, #889). 이름은
해시이고 근거는 배포 저장소의 표라 agentd 가 계산할 수 없다 — 이 값으로 부른다."""

SIDECAR_CONNECT_ATTEMPTS = 20
SIDECAR_CONNECT_WAIT_S = 0.5
"""사이드카는 에이전트 직전에 선다 — 듣기 시작할 때까지 기동 예산(15s) 안에서 기다린다.
external 서버는 기다리지 않는다: 그쪽의 불통은 곧 설정 문제다."""


def resolve_env(spec: McpServerSpec, environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """Build the child process environment for a server.

    서버 프로세스에 전달할 환경을 만듭니다. ``env_allowlist`` 에 선언된 키만
    통과시킵니다 — 선언되지 않은 자격증명이 서버로 새지 않게 합니다
    (03 Security 5).

    Args:
        spec: The server declaration.
        environ: Source environment (defaults to the process environment).

    Returns:
        The filtered environment mapping.
    """
    source = os.environ if environ is None else environ
    return {key: source[key] for key in spec.env_allowlist if key in source}


@runtime_checkable
class StdioClient(Protocol):
    """Spawns and drives an MCP server child process.

    stdio 서버 프로세스를 띄우고 다루는 계약. 실제 SDK 는 이 뒤에 감춰지고
    테스트는 fake 로 대체한다.
    """

    async def spawn(self, *, command: list[str], env: dict[str, str]) -> Connection:
        """자식 프로세스를 띄우고 initialize 한다."""
        ...

    async def call(
        self, connection: Connection, tool: str, arguments: Mapping[str, Any]
    ) -> ToolResult:
        """tool 을 실행한다."""
        ...

    async def terminate(self, connection: Connection) -> None:
        """세션 종료 후 자식 프로세스를 회수한다."""
        ...


@runtime_checkable
class HttpClient(Protocol):
    """Connects to an HTTP-family MCP server.

    HTTP 계열 서버 접속 계약.
    """

    async def connect(
        self, *, url: str, headers: dict[str, str], stamp_task: bool = False
    ) -> Connection:
        """원격 서버에 접속해 initialize 한다.

        ``stamp_task`` 면 요청마다 태스크 id 헤더를 싣는다 (#1074) — 프록시 종단으로 갈 때만 참이다.
        """
        ...

    async def call(
        self, connection: Connection, tool: str, arguments: Mapping[str, Any]
    ) -> ToolResult:
        """tool 을 실행한다."""
        ...

    async def disconnect(self, connection: Connection) -> None:
        """연결을 정리한다."""
        ...


@dataclass
class StdioTransport:
    """Runs an MCP server as a child process inside the agent container.

    소유 에이전트 컨테이너 안에서 MCP 서버를 자식 프로세스로 실행합니다.
    ``command`` 는 이미지에 설치된 실행 파일만 — 셸 문자열은 manifest 검증에서
    이미 차단됩니다.
    """

    agent: str
    client: StdioClient
    environ: Mapping[str, str] | None = None

    async def connect(self, spec: McpServerSpec) -> Connection:
        """자식 프로세스를 띄우고 initialize 한다."""
        if spec.transport is not McpTransport.STDIO:
            raise startup_failed(self.agent, spec.name, reason="transport mismatch")
        return await self.client.spawn(
            command=list(spec.command),
            env=resolve_env(spec, self.environ),
        )

    async def call(
        self, connection: Connection, tool: str, arguments: Mapping[str, Any]
    ) -> ToolResult:
        """자식 프로세스의 tool 을 호출한다."""
        return await self.client.call(connection, tool, arguments)

    async def close(self, connection: Connection) -> None:
        """세션 종료 후 자식 프로세스를 회수한다 — 좀비 금지."""
        await self.client.terminate(connection)


@dataclass
class HttpTransport:
    """Connects to an HTTP-family MCP server.

    HTTP 계열 MCP 서버에 접속합니다 — sidecar(전용 컨테이너, 주소는 runtime 이 띄운 이름)
    와 external(명시 URL + auth) 두 패턴을 함께 다룹니다.
    """

    agent: str
    client: HttpClient
    environ: Mapping[str, str] | None = None
    proxy_url: str | None = None
    """이그레스 프록시의 MCP 종단 (``…/mcp``) — 있으면 원격 서버(external·sidecar)는 전부 프록시로
    간다 (#282, #304). 프록시가 도구마다 판정한다."""
    deployment: str | None = None
    """이 에이전트를 세운 배포 id — ``sidecars`` 가 없을 때 옛 (#476) 주소 계산에 든다."""
    sidecars: Mapping[str, str] | None = None
    """서버 → 사이드카 호스트 (`MCP_SIDECARS_ENV`, #889) — 프록시 없이 사이드카에 닿을 때."""
    identity: str | None = None
    """프록시에 내미는 에이전트 신원 — 서버 자격은 프록시가 붙인다."""
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
    """사이드카 대기 — 06 은 테스트가 실제로 자는 것을 금지한다."""

    @property
    def max_body_bytes(self) -> int | None:
        """프록시의 MCP 본문 상한 — 프록시를 거치지 않으면 None (제한 없음)."""
        return None if self.proxy_url is None else EGRESS_MCP_BODY_MAX_BYTES

    def url_for(self, spec: McpServerSpec) -> str:
        """서버의 접속 URL — 프록시가 있으면 그 종단, 없으면 사이드카 이름 또는 선언된 URL."""
        if spec.sidecar is None and spec.url is None:
            raise startup_failed(self.agent, spec.name, reason="missing url")
        if self.proxy_url is not None:
            # 주소는 프록시가 **선언에서** 다시 찾는다 — 에이전트가 보내는 것은 서버 이름뿐이다
            return f"{self.proxy_url.rstrip('/')}/{spec.name}"
        if spec.sidecar is not None:
            # runtime 이 띄운 이름이다 — 선언에 주소를 적지 않는다 (03 MCP 패턴 2)
            if self.sidecars is not None:
                host = self.sidecars.get(spec.name)
                if host is None:
                    raise startup_failed(self.agent, spec.name, reason="sidecar host not provided")
                return sidecar_url(host, spec)
            # 옛 control plane — 사이드카 이름을 배포 id 로 계산하던 때다
            if not self.deployment:
                raise startup_failed(self.agent, spec.name, reason="deployment id unavailable")
            return sidecar_url(sidecar_host(self.deployment, self.agent, spec.name), spec)
        return str(spec.url)

    def headers_for(self, spec: McpServerSpec) -> dict[str, str]:
        """인증 헤더 — 토큰 값은 env 에서 읽고 절대 로그로 남기지 않는다."""
        if self.proxy_url is not None:
            if not self.identity:
                raise startup_failed(
                    self.agent, spec.name, reason="agent identity unavailable for the egress proxy"
                )
            return {"authorization": f"Bearer {self.identity}"}
        if spec.auth is None:
            return {}
        source = os.environ if self.environ is None else self.environ
        token = source.get(spec.auth.token_env)
        if not token:
            raise startup_failed(
                self.agent,
                spec.name,
                reason="auth token unavailable",
                token_env=spec.auth.token_env,
            )
        refuse_unsendable_credential(token, [spec.auth.token_env])
        return {"authorization": f"Bearer {token}"}

    async def connect(self, spec: McpServerSpec) -> Connection:
        """원격 서버에 접속해 initialize 한다 — 사이드카는 듣기 시작할 때까지 기다린다."""
        if spec.transport is McpTransport.STDIO:
            raise startup_failed(self.agent, spec.name, reason="transport mismatch")
        url, headers = self.url_for(spec), self.headers_for(spec)
        # 태스크 id 는 그것을 읽고 걷어 내는 프록시로 갈 때만 싣는다 — 직접 가면 MCP 서버에 닿는다
        stamp_task = self.proxy_url is not None
        if spec.sidecar is None:
            return await self.client.connect(url=url, headers=headers, stamp_task=stamp_task)

        def _warn(state: RetryCallState) -> None:
            outcome = state.outcome
            log.warning(
                "mcp sidecar not answering yet, retrying",
                agent=self.agent,
                mcp_server=spec.name,
                **{
                    LogField.ATTEMPT: state.attempt_number,
                    LogField.MAX_ATTEMPTS: SIDECAR_CONNECT_ATTEMPTS,
                    LogField.DELAY_MS: round(SIDECAR_CONNECT_WAIT_S * 1000),
                },
                error=type(outcome.exception()).__name__ if outcome else None,
            )

        attempts = AsyncRetrying(
            stop=stop_after_attempt(SIDECAR_CONNECT_ATTEMPTS),
            wait=lambda _state: SIDECAR_CONNECT_WAIT_S,
            # 설정 문제(AaestroError)는 기다려도 풀리지 않는다
            retry=retry_if_exception(lambda err: not isinstance(err, AaestroError)),
            before_sleep=_warn,
            sleep=self.sleep,
            reraise=True,
        )
        async for attempt in attempts:
            with attempt:
                return await self.client.connect(url=url, headers=headers, stamp_task=stamp_task)
        raise AssertionError("unreachable: tenacity always resolves an attempt")

    async def call(
        self, connection: Connection, tool: str, arguments: Mapping[str, Any]
    ) -> ToolResult:
        """원격 tool 을 호출한다."""
        return await self.client.call(connection, tool, arguments)

    async def close(self, connection: Connection) -> None:
        """연결을 정리한다."""
        await self.client.disconnect(connection)


@dataclass
class TransportSelector:
    """Picks the transport implementation for a server declaration.

    서버 선언에 맞는 전송 구현을 고릅니다. 라우터가 아니라 **선택기**입니다 —
    세션이 자기 전송을 직접 들고 있어야 호출/정리가 같은 연결을 가리킵니다.
    """

    stdio: StdioTransport
    http: HttpTransport

    def for_spec(self, spec: McpServerSpec) -> StdioTransport | HttpTransport:
        """선언된 transport 에 맞는 구현 — stdio 아니면 HTTP 계열."""
        if spec.transport is McpTransport.STDIO:
            return self.stdio
        return self.http


__all__ = [
    "ACCESS_ASK_TIMEOUT_ENV",
    "DEPLOYMENT_ID_ENV",
    "MCP_PROXY_URL_ENV",
    "MCP_SIDECARS_ENV",
    "HttpClient",
    "HttpTransport",
    "StdioClient",
    "StdioTransport",
    "TransportSelector",
    "resolve_env",
]
