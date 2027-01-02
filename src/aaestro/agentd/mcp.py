"""The MCP client this agent's declarations call for (#282).

선언된 MCP 서버의 세션을 소유할 클라이언트를 조립한다. 기동과 E2E 가 같은 조립을 탄다 — 두 벌이면
검증한 경로와 실제 경로가 갈린다.

MCP SDK 는 **선언한 에이전트만** 불러온다 — import 만으로 기동이 0.5초 넘게 늘어, 기동 중 health
확인 창을 넘기면 runtime 이 아직 뜨는 중인 컨테이너를 재시작한다.
"""

from __future__ import annotations

import json
import os
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Mapping

    from aaestro.core.manifest import AgentManifest
    from aaestro.observability.metrics import Metrics
    from aaestro.protocols.mcp.client import McpClient


def build_mcp_client(
    manifest: AgentManifest,
    *,
    metrics: Metrics | None = None,
    environ: Mapping[str, str] | None = None,
) -> McpClient | None:
    """The client owning this agent's MCP sessions — None when nothing is declared."""
    if not manifest.spec.mcp.servers:
        return None
    from aaestro.access.model import agent_identity
    from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
    from aaestro.core.startup import refuse_unsendable_credential
    from aaestro.protocols.mcp.client import McpClient
    from aaestro.protocols.mcp.sdk import SdkHttpClient, SdkStdioClient
    from aaestro.protocols.mcp.transport import (
        DEPLOYMENT_ID_ENV,
        MCP_PROXY_URL_ENV,
        MCP_SIDECARS_ENV,
        HttpTransport,
        StdioTransport,
        TransportSelector,
    )

    env = os.environ if environ is None else environ
    agent = manifest.name
    deployment = env.get(DEPLOYMENT_ID_ENV) or None
    sidecars = _sidecar_hosts(env.get(MCP_SIDECARS_ENV), agent)
    if (
        deployment is None
        and sidecars is None
        and not env.get(MCP_PROXY_URL_ENV)
        and any(s.sidecar is not None for s in manifest.spec.mcp.servers)
    ):
        # 옛 주소로 조용히 가지 않는다 — runtime 이 배포 id 를 넣지 않았다
        raise AaestroError(
            category=ErrorCategory.CONFIG,
            code=ErrorCode.CFG_001,
            message="mcp sidecars need the deployment id from the runtime",
            agent=agent,
            details={"setting": DEPLOYMENT_ID_ENV},
        )
    if not env.get(MCP_PROXY_URL_ENV):
        # 접속 때 보면 ``MCP_001`` 로 감싸이고 optional 서버는 조용히 빠진다 (#1308)
        for spec in manifest.spec.mcp.servers:
            if spec.auth is not None:
                name = spec.auth.token_env
                refuse_unsendable_credential(env.get(name, ""), [name])
    # 프록시가 없어도 값은 검증한다 — 적용만 프록시 배포로 한정
    ask_hold = ask_hold_s(env, agent)
    return McpClient(
        agent=agent,
        transports=TransportSelector(
            stdio=StdioTransport(agent=agent, client=SdkStdioClient(), environ=env),
            http=HttpTransport(
                agent=agent,
                client=SdkHttpClient(),
                environ=env,
                # 이그레스 프록시가 켜진 배포 — 원격 서버는 프록시가 종단하고 자격을 붙인다 (#282)
                proxy_url=env.get(MCP_PROXY_URL_ENV) or None,
                deployment=deployment,
                sidecars=sidecars,
                identity=agent_identity(env) or None,
            ),
        ),
        metrics=metrics,
        ask_hold_s=ask_hold if env.get(MCP_PROXY_URL_ENV) else None,
    )


def ask_hold_s(env: Mapping[str, str], agent: str) -> float | None:
    """`ACCESS_ASK_TIMEOUT_ENV` — 없으면 None, 수가 아니거나 양의 유한수가 아니면 ``CFG_001``.

    agentd 기동 (``build_executor``) 이 실행기 종류와 무관하게 한 번 부른다 — MCP 를 조립하지
    않는 실행기 (커스텀 entrypoint · echo · MCP 서버 없음) 도 runtime 은 같은 env 를 넣는다.
    """
    from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
    from aaestro.protocols.mcp.transport import ACCESS_ASK_TIMEOUT_ENV

    raw = env.get(ACCESS_ASK_TIMEOUT_ENV)
    if raw is None:
        return None
    try:
        value = float(raw)
    except ValueError:
        value = 0.0
    if not 0 < value < float("inf"):
        raise AaestroError(
            category=ErrorCategory.CONFIG,
            code=ErrorCode.CFG_001,
            message="access ask timeout from the runtime is malformed",
            agent=agent,
            details={"setting": ACCESS_ASK_TIMEOUT_ENV},
        )
    return value


def _sidecar_hosts(raw: str | None, agent: str) -> dict[str, str] | None:
    """`MCP_SIDECARS_ENV` 의 서버 → 호스트 (#889) — 없으면 None, 모양이 틀리면 ``CFG_001``."""
    from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
    from aaestro.protocols.mcp.transport import MCP_SIDECARS_ENV

    if raw is None:
        return None
    try:
        # 빈 문자열은 "없음" 이 아니라 깨진 값이다 — 옛 계산으로 물러나지 않는다
        hosts = json.loads(raw)
    except ValueError:
        hosts = None
    if not isinstance(hosts, dict) or not all(
        isinstance(k, str) and isinstance(v, str) and v for k, v in hosts.items()
    ):
        raise AaestroError(
            category=ErrorCategory.CONFIG,
            code=ErrorCode.CFG_001,
            message="mcp sidecar hosts from the runtime are malformed",
            agent=agent,
            details={"setting": MCP_SIDECARS_ENV},
        )
    return hosts


__all__ = ["build_mcp_client"]
