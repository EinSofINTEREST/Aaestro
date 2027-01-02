"""A2A server startup inside the agent container.

03 은 기동 순서의 5단계로 "A2A 서버 기동 (enabled 시)" 를 규정하는데 그
단계가 비어 있었다 — manifest 가 선언하고 runtime 이 포트까지 열어 주는데
컨테이너 안에서 그 포트를 듣는 것이 없었다 (#166).

포트·allowlist·서명 키는 **runtime 이 주입**한다. 에이전트는 자기 배선을
알지 못하며 (02 Rule 6), 포트를 코드에 박지 않는다 (03 Rule 2).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import secrets
from typing import TYPE_CHECKING, Any

import structlog

from aaestro.core.startup import refuse_unsendable_credential
from aaestro.protocols.a2a.allowlist import (
    Allowlist,
    Edge,
    admit_token_mode,
    token_mode_allowed,
)
from aaestro.resilience import cancel_and_wait

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping

    from aaestro.core.agent import TaskRequest, TaskResult
    from aaestro.core.manifest import AgentManifest
    from aaestro.observability.metrics import Metrics

PORT_ENV = "AAESTRO_A2A_PORT"
"""runtime 이 할당한 A2A 포트 — 미주입 시 서버를 띄우지 않는다."""

ADVERTISED_HOST_ENV = "AAESTRO_A2A_ADVERTISED_HOST"
"""카드에 실을 도달 주소.

**바인드 주소(`0.0.0.0`)를 광고하면 안 된다** — peer 가 그리로 접속하려다
실패한다. 미주입 시 에이전트 이름을 쓴다: 전용 bridge 네트워크에서 컨테이너
이름이 곧 DNS 이름이다 (02 Network 5).
"""

EDGES_ENV = "AAESTRO_A2A_EDGES"
"""선언된 연결 — ``caller>callee`` 를 쉼표로. 그래프 config 가 원본이다."""

SECRET_ENV = "AAESTRO_A2A_SECRET"  # noqa: S105 — 키 이름이지 값이 아니다
"""per-edge token 서명 키 — runtime 이 발급한다."""

MAX_DEPTH_ENV = "AAESTRO_A2A_MAX_DEPTH"

BUDGETED_ENV = "AAESTRO_A2A_BUDGETED"
"""응답 예산이 선언된 연결의 호출자 이름 — 쉼표로. **runtime 이 주입한다** (#372).

예산 값은 싣지 않는다 — 이 목록은 control plane 에 응답을 넘길지만 가른다.
``runtime.deployments.A2A_BUDGETED_ENV`` 와 같다.
"""

PEERS_ENV = "AAESTRO_A2A_PEERS"
"""peer 주소 — ``name=host:port|host:port`` (레플리카 순서) 를 쉼표로. **runtime 이 주입한다.**

03 Discovery: 에이전트는 peer 의 주소를 스스로 알아내지 않는다. 이 값이 없으면
받을 수는 있어도 걸 수는 없다 — 그것이 #193 의 상태였다.
"""

PEER_NAMES_ENV = "AAESTRO_A2A_PEER_NAMES"
"""peer 키 → 표시 이름 JSON (#1134). **runtime 이 주입한다** — 표시 이름이 있는 peer 만.

``ask_peer`` 설명에만 쓴다. ``runtime.spec.A2A_PEER_NAMES_ENV`` 와 같다.
"""

log = structlog.get_logger(__name__)


def registry_identity() -> tuple[str, str] | None:
    """(레지스트리 주소, 이 에이전트의 신원) — 둘 다 주입됐을 때만 레지스트리 모드다 (#281).

    Raises:
        AaestroError: CONFIG/``CFG_001`` if the identity cannot be sent in a header (#1292).
    """
    from aaestro.access.client import ACCESS_URL_ENV
    from aaestro.access.model import ACCESS_CREDENTIAL_ENV

    url = os.environ.get(ACCESS_URL_ENV, "").strip()
    credential = os.environ.get(ACCESS_CREDENTIAL_ENV, "").strip()
    if not (url and credential):
        return None
    refuse_unsendable_credential(credential, [ACCESS_CREDENTIAL_ENV])
    return url, credential


def admit_a2a_mode() -> None:
    """Refuse to start in token mode unless it is explicitly allowed (#415).

    레지스트리 신원도 여기서 먼저 읽는다 — 보낼 수 없는 신원은 조립 전에 거절된다 (#1292).

    서명 키만 있고 레지스트리가 없으면 토큰 모드다 — 같은 키를 쥔 peer 가 다른 에이전트 행세를
    할 수 있으므로 opt-in 이 있을 때만 기동한다. opt-in 값의 형식은 모드와 무관하게 본다.

    Raises:
        AaestroError: CONFIG/``CFG_001`` if token mode is selected without the opt-in, or the
            opt-in value is malformed, or the registry identity cannot be sent.
    """
    allowed = token_mode_allowed(os.environ)
    registry = registry_identity()
    if os.environ.get(SECRET_ENV, "") and registry is None:
        admit_token_mode(allowed=allowed, component="agentd")


def _local_secret() -> bytes:
    """레지스트리 모드의 allowlist 는 호출자 쪽 편의 검사에만 쓴다 — 토큰을 만들 일이 없다."""
    return secrets.token_bytes(32)


def parse_edges(declared: str) -> frozenset[Edge]:
    """``caller>callee`` 목록을 edge 집합으로.

    빈 항목은 버린다 — 형식 오류로 기동을 막으면 배선 실수 하나가 에이전트를
    통째로 못 뜨게 한다. 선언되지 않은 방향은 어차피 거부된다.
    """
    edges = set()
    for entry in declared.split(","):
        caller, _, callee = entry.strip().partition(">")
        if caller and callee:
            edges.add(Edge(caller=caller, callee=callee))
    return frozenset(edges)


def parse_peers(declared: str | None) -> dict[str, tuple[str, ...]]:
    """``name=host:port|host:port,...`` 목록을 레플리카 주소 매핑으로 (#853).

    runtime 이 만든 값이라 깨진 항목은 배선 결함이다 — 조용히 버리면 레플리카나 peer 하나가
    빠진 채 떠서 부하가 기운다. 기동을 ``CFG_001`` 로 거절하고, 값 대신 항목 순번만 싣는다.
    키가 없으면 (``None``) peer 가 없는 것이고, runtime 은 peer 가 있을 때만 키를 넣으므로
    빈 값은 결함이다.

    Raises:
        AaestroError: CONFIG/``CFG_001`` if the value is empty, an entry or name is empty, a
            name repeats, or an address piece is not ``host:port`` (port 1..65535).
    """
    from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode

    peers: dict[str, tuple[str, ...]] = {}
    if declared is None:
        return peers
    for index, entry in enumerate(declared.split(",")):
        name, _, joined = entry.strip().partition("=")
        addresses = tuple(piece.strip() for piece in joined.split("|"))
        if not name or name in peers or not all(map(_is_host_port, addresses)):
            raise AaestroError(
                category=ErrorCategory.CONFIG,
                code=ErrorCode.CFG_001,
                message="a2a peer addresses from the runtime are malformed",
                details={"setting": PEERS_ENV, "entry": index},
            ) from None
        peers[name] = tuple(f"http://{a}" for a in addresses)
    return peers


def parse_peer_names(declared: str | None, peers: Mapping[str, object]) -> dict[str, str]:
    """``PEER_NAMES_ENV`` 를 peer 키 → 무력화된 표시 이름으로 (#1134).

    runtime 이 만든 값이지만 모델이 읽는 설명에 들어가므로 표시 이름 규칙으로 다시 거른다 — 꺾쇠 ·
    대괄호 · 괄호 · 개행이 든 값은 기동을 막아 프롬프트에 닿지 않는다. 값은 싣지 않는다.

    Raises:
        AaestroError: CONFIG/``CFG_001`` if the value is not a JSON object of strings, a name
            breaks the display name rule, or a key is not one of ``peers``.
    """
    from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
    from aaestro.core.markers import defang

    if declared is None:
        return {}
    try:
        names = json.loads(declared)
    except ValueError:
        names = None
    valid = isinstance(names, dict) and all(
        key in peers and isinstance(value, str) and _is_display_name(value)
        for key, value in names.items()
    )
    if not valid:
        raise AaestroError(
            category=ErrorCategory.CONFIG,
            code=ErrorCode.CFG_001,
            message="a2a peer display names from the runtime are malformed",
            details={"setting": PEER_NAMES_ENV},
        ) from None
    return {key: defang(value) for key, value in names.items()}


def _is_display_name(value: str) -> bool:
    from aaestro.core.manifest import DISPLAY_NAME_MAX_CHARS, check_display_name

    if not 1 <= len(value) <= DISPLAY_NAME_MAX_CHARS:
        return False
    try:
        check_display_name(value)
    except ValueError:
        return False
    return True


def _is_host_port(piece: str) -> bool:
    """runtime 이 넣는 모양 ``host:port`` 만 — 스킴 · 빠진 포트 · 숫자가 아닌 포트는 결함이다."""
    host, _, port = piece.partition(":")
    return bool(host) and port.isascii() and port.isdigit() and 1 <= int(port) <= 65535


def reachable_peers(
    agent: str, edges: frozenset[Edge], addresses: dict[str, tuple[str, ...]]
) -> dict[str, tuple[str, ...]]:
    """Narrow the injected addresses to peers this agent may actually call.

    주입된 주소를 **이 에이전트가 실제로 부를 수 있는** peer 로 좁힙니다.

    A2A 를 켜도 나가는 방향이 없는 에이전트가 있습니다 (받기만 하는 노드).
    그런 에이전트에게 창구를 열면 모델이 고를 때마다 `A2A_004` 로 거부되어
    한 턴이 낭비됩니다 — 광고는 실제 권한과 맞아야 합니다.
    """
    outbound = {edge.callee for edge in edges if edge.caller == agent}
    return {name: urls for name, urls in addresses.items() if name in outbound}


def peer_display_names() -> dict[str, str]:
    """runtime 이 넣은 peer 표시 이름 — 깨졌으면 ``CFG_001`` (#1134).

    agentd 기동 (``build_executor``) 이 실행기 종류와 무관하게 한 번 부른다 — 커스텀 entrypoint ·
    echo 도 runtime 이 같은 env 를 받으므로 배선 결함을 같은 자리에서 거절한다.
    """
    return parse_peer_names(os.environ.get(PEER_NAMES_ENV), parse_peers(os.environ.get(PEERS_ENV)))


def build_peer_client(
    manifest: AgentManifest, display_names: Mapping[str, str] | None = None
) -> Any:
    """Assemble the client this agent calls its peers with.

    이 에이전트가 peer 를 부를 때 쓰는 클라이언트를 조립합니다.

    03 은 "실행 중 에이전트가 allowlist 에 선언된 peer 에게 위임/질의한다" 를
    규정하는데, 이것을 조립하는 곳이 없어 **받을 수는 있고 걸 수는 없는**
    상태였다 (#193).

    Args:
        manifest: The agent manifest — 이름이 caller 신원이 된다.
        display_names: ``peer_display_names`` 의 결과 — 기동이 이미 거른 값. 없으면 env 에서 거른다.

    Returns:
        The client, or None when nothing is wired (주소나 서명 키 부재).
    """
    secret = os.environ.get(SECRET_ENV, "")
    registry = registry_identity()
    edges = parse_edges(os.environ.get(EDGES_ENV, ""))
    addresses = parse_peers(os.environ.get(PEERS_ENV))
    if display_names is None:
        # 부를 peer 가 없어도 먼저 거른다 — 깨진 값은 배선 결함이다 (기동 CFG_001)
        display_names = parse_peer_names(os.environ.get(PEER_NAMES_ENV), addresses)
    reachable = reachable_peers(manifest.name, edges, addresses)
    if not reachable or not (secret or registry):
        # 부를 수 있는 peer 가 없으면 창구를 열지 않는다: A2A 를 켜도 **나가는**
        # 방향이 없는 에이전트가 있고(받기만 하는 노드), 그런 에이전트에게
        # ask_peer 를 광고하면 모델이 고를 때마다 A2A_004 로 거부된다.
        # 서명 키가 없으면 callee 가 거부한다
        return None

    from aaestro.agentd.slots import lend_slot
    from aaestro.protocols.a2a.client import A2A_CALL_RETRY, A2AClient
    from aaestro.protocols.a2a.sdk import SdkPeerTransport
    from aaestro.protocols.a2a.tickets import TicketSource

    return A2AClient(
        agent=manifest.name,
        allowlist=Allowlist(
            edges=edges,
            secret=_local_secret() if registry else secret.encode("utf-8"),
            max_depth=int(os.environ.get(MAX_DEPTH_ENV, str(_default_max_depth()))),
        ),
        transport=SdkPeerTransport(agent=manifest.name, addresses=reachable),
        reachable=tuple(sorted(reachable)),
        display_names={p: n for p, n in display_names.items() if p in reachable},
        # 전송 전 실패 (A2A_001 · A2A_002 · ACC_002) 는 caller 가 재시도한다 (05, #1124)
        retry=A2A_CALL_RETRY,
        # peer 를 기다리는 동안 칸을 놓는다 — 돌아오는 위임이 그 칸을 쓸 수 있게 (#416)
        while_waiting=lend_slot,
        tickets=(
            TicketSource(agent=manifest.name, base_url=registry[0], credential=registry[1])
            if registry
            else None
        ),
    )


def _default_max_depth() -> int:
    """server 쪽과 같은 기본값을 쓴다 — 두 방향이 어긋나면 깊이 판정이 갈린다."""
    from aaestro.protocols.a2a.server import DEFAULT_MAX_DEPTH

    return int(DEFAULT_MAX_DEPTH)


def build_a2a_app(
    manifest: AgentManifest,
    invoke: Callable[[TaskRequest], Awaitable[TaskResult]],
    *,
    metrics: Metrics | None = None,
) -> Any | None:
    """Build the inbound A2A app when this agent declares it.

    이 에이전트가 A2A 를 선언했을 때 수신 앱을 만듭니다.

    Args:
        manifest: The validated agent manifest.
        invoke: Runs one inbound task — 검증을 통과한 호출만 닿습니다.
        metrics: Where inbound refusals are counted — 없으면 세지 않습니다.

    Returns:
        The FastAPI app, or ``None`` when A2A is not enabled or the runtime
        did not inject a port — **포트 없이 임의로 고르면 03 Rule 2 를
        어긴다** (에이전트가 자기 배선을 정하게 된다).
    """
    if not manifest.spec.a2a.enabled:
        return None

    secret = os.environ.get(SECRET_ENV, "")
    registry = registry_identity()
    if not (secret or registry):
        # 서명 키도 레지스트리도 없으면 호출자를 확인할 방법이 없다 — 창구를 열지 않는다
        log.warning("a2a disabled: no signing secret or access registry", agent=manifest.name)
        return None

    from a2a.server.routes.agent_card_routes import create_agent_card_routes
    from a2a.server.routes.fastapi_routes import add_a2a_routes_to_fastapi
    from a2a.server.routes.jsonrpc_routes import create_jsonrpc_routes
    from fastapi import FastAPI
    from starlette.datastructures import Headers

    from aaestro.body_limit import BodyCap
    from aaestro.core.body_caps import A2A_BODY_MAX_BYTES
    from aaestro.http_errors import ErrorBoundary
    from aaestro.protocols.a2a.client import A2AServer
    from aaestro.protocols.a2a.server import (
        DEFAULT_MAX_DEPTH,
        GuardedExecutor,
        GuardedRequestHandler,
        InboundGuard,
        SdkRefusalCounter,
        quiet_sdk_client_errors,
    )
    from aaestro.protocols.telemetry import A2aInboundTelemetry

    allowlist = Allowlist(
        edges=parse_edges(os.environ.get(EDGES_ENV, "")),
        secret=_local_secret() if registry else secret.encode("utf-8"),
    )
    verifier = None
    delivery = None
    if registry:
        from aaestro.access.client import AccessClient

        # 피호출자는 **자기 신원**으로 받은 표를 확인한다 — 강제 지점 토큰을 컨테이너에 넣지 않는다
        verifier = AccessClient(base_url=registry[0], enforcer_token=registry[1], component="a2a")
        budgeted = _budgeted_callers()
        if budgeted:
            from aaestro.agentd.delivery import ResponseDelivery

            delivery = ResponseDelivery(
                agent=manifest.name, base_url=registry[0], credential=registry[1]
            )
    guard = InboundGuard(
        server=A2AServer(agent=manifest.name, allowlist=allowlist),
        max_depth=int(os.environ.get(MAX_DEPTH_ENV, str(DEFAULT_MAX_DEPTH))),
        verifier=verifier,
        telemetry=(
            A2aInboundTelemetry(metrics, callee=manifest.name) if metrics is not None else None
        ),
    )

    card = _protobuf_card(manifest)
    handler = GuardedRequestHandler(
        guard=guard,
        agent_executor=GuardedExecutor(
            guard,
            invoke,
            deliver=delivery,
            budgeted=_budgeted_callers() if delivery is not None else frozenset(),
        ),
        agent_card=card,
    )
    # 이 포트에는 카드와 JSON-RPC 만 연다 — FastAPI 의 문서 라우트는 자격 없이 닿는 창구다
    app = FastAPI(
        lifespan=_following(verifier, delivery, agent=manifest.name),
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        redirect_slashes=False,
    )
    # 조립 결과를 드러낸다 — 어느 검사가 물렸는지는 진단과 테스트가 봐야 할 사실이다
    app.state.guard = guard
    app.state.task_store = handler.task_store
    add_a2a_routes_to_fastapi(
        app,
        agent_card_routes=create_agent_card_routes(card),
        jsonrpc_routes=create_jsonrpc_routes(handler, rpc_url="/"),
    )
    # SDK 가 guard 앞에서 거절한 요청도 세고, 요청마다 ERROR · traceback 을 남기지 않는다 (#724)
    app.add_middleware(SdkRefusalCounter, guard=guard, path="/")
    # 본문을 읽는 SdkRefusalCounter 의 바깥. 호출자를 확인하기 전에 읽는 본문이라, 넘친 요청은
    # 확인된 호출자의 것만 읽어 버린다 — 자격 없는 peer 에게 수신량을 더 내주지 않는다 (#1263)
    app.add_middleware(
        BodyCap,
        limit=A2A_BODY_MAX_BYTES,
        drain_if=lambda scope: guard.recognizes(Headers(scope=scope)),
    )
    # 처리하지 못한 예외의 최상위 경계 (#874 · #980) — SDK 밖 (카드 라우트 · 미들웨어) 에서 난
    # 예외만 닿는다. JSON-RPC 요청의 내부 오류는 SDK 가 먼저 -32603 으로 바꾼다 (#866)
    app.add_middleware(
        ErrorBoundary,
        event="unhandled exception in a2a server",
        message="unhandled error in a2a server",
        agent=manifest.name,
    )

    quiet_sdk_client_errors()
    log.info("a2a server ready", agent=manifest.name, port=a2a_port())
    return app


def _following(verifier: Any, delivery: Any = None, *, agent: str = "") -> Any:
    """판정 캐시가 회수를 놓치지 않도록 서버가 도는 동안 변경 알림을 따라간다."""

    @contextlib.asynccontextmanager
    async def lifespan(_app: Any) -> Any:
        if verifier is None:
            yield
            return
        watching = asyncio.create_task(verifier.watch())
        try:
            yield
        finally:
            # 바깥 취소가 와도 연결은 닫는다 — 취소는 닫은 뒤에 마저 전파된다. 한 단계의 실패는
            # WARN 으로 남기고 다음 단계로 간다 — 정리 예외가 본문의 예외를 가리지 않는다 (#813)
            steps: list[tuple[str, Callable[[], Awaitable[object]]]] = [
                ("watcher", lambda: cancel_and_wait(watching)),
                ("verifier", verifier.aclose),
            ]
            if delivery is not None:
                steps.append(("delivery", delivery.aclose))
            cancelled: asyncio.CancelledError | None = None
            current = asyncio.current_task()
            before = current.cancelling() if current is not None else 0
            for step, close in steps:
                try:
                    await close()
                except asyncio.CancelledError as err:
                    cancelled = err
                except Exception as err:  # noqa: BLE001 — 정리 예외는 기록만 한다 (#813)
                    log.warning(
                        "a2a server cleanup step failed",
                        agent=agent,
                        step=step,
                        exception_type=type(err).__name__,
                    )
            if cancelled is not None:
                raise cancelled
            # 단계가 바깥 취소를 일반 예외로 바꿔 끝나도 (cancel_and_wait 는 그때 취소 수를
            # 확인하지 않는다) 취소는 잃지 않는다
            if current is not None and current.cancelling() > before:
                raise asyncio.CancelledError

    return lifespan


def a2a_port() -> int | None:
    """runtime 이 할당한 포트 — 미주입 시 None."""
    declared = os.environ.get(PORT_ENV, "").strip()
    return int(declared) if declared.isdigit() else None


def _protobuf_card(manifest: AgentManifest) -> Any:
    """SDK 가 라우팅에 쓰는 카드 — manifest 에서 만든다 (03: 수동 작성 금지)."""
    from a2a.types import a2a_pb2 as pb
    from a2a.utils.constants import TransportProtocol

    capabilities = manifest.spec.a2a.capabilities
    return pb.AgentCard(
        # protobuf 카드의 사람이 읽는 이름 자리는 name 하나뿐이다 — 식별은 interface URL (#1134)
        name=manifest.metadata.display_name or manifest.name,
        description=manifest.metadata.description or manifest.name,
        version=manifest.metadata.version,
        capabilities=pb.AgentCapabilities(
            streaming=bool(getattr(capabilities, "streaming", False))
        ),
        default_input_modes=["text/plain"],
        default_output_modes=["text/plain"],
        supported_interfaces=[
            pb.AgentInterface(
                url=f"http://{_advertised_host(manifest)}:{a2a_port() or 0}/",
                protocol_binding=TransportProtocol.JSONRPC.value,
                protocol_version="1.0",
            )
        ],
    )


def _advertised_host(manifest: AgentManifest) -> str:
    """peer 가 실제로 닿을 수 있는 호스트."""
    return os.environ.get(ADVERTISED_HOST_ENV, "").strip() or manifest.name


def _budgeted_callers() -> frozenset[str]:
    raw = os.environ.get(BUDGETED_ENV, "")
    return frozenset(name.strip() for name in raw.split(",") if name.strip())


def declared_edges() -> str:
    """현재 선언된 연결 문자열 — 진단용."""
    return os.environ.get(EDGES_ENV, "")


__all__ = [
    "ADVERTISED_HOST_ENV",
    "BUDGETED_ENV",
    "EDGES_ENV",
    "PEERS_ENV",
    "PEER_NAMES_ENV",
    "MAX_DEPTH_ENV",
    "PORT_ENV",
    "SECRET_ENV",
    "a2a_port",
    "build_a2a_app",
    "declared_edges",
    "parse_edges",
    "peer_display_names",
]
