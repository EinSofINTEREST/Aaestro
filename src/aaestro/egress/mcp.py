"""Remote MCP termination — tools decided one by one, credentials held by the proxy (#282).

에이전트는 원격 MCP 서버를 프록시의 ``/mcp/{server}`` 로 부르고 자격 자리에 **자기 신원**을 싣는다.
프록시는:

1. 신원으로 에이전트를 알고, **그 에이전트의 선언**에서 서버 주소와 자격 이름을 찾는다 — 주소를
   에이전트가 고르지 못한다 (프록시의 자격을 임의의 서버로 보내지 못하게)
2. 서버 호스트를 ``egress`` 로, ``tools/call`` 마다 도구를 ``mcp_tool`` (``server/tool``) 로
   판정한다
3. 신원을 떼고 운영자가 허용한 자격만 붙여, 확인한 주소로 보낸다

그래서 한 도구를 회수해도 같은 서버의 다른 도구는 계속 되고, 자격은 에이전트 env 에 없다.

에이전트 전용 사이드카(#304)도 같은 길이다. 주소는 runtime 이 띄운 이름에서 나오고, 사이드카는
에이전트마다의 사이드카 네트워크에 있어 프록시만 닿는다. 바깥 목적지가 아니므로 ``egress`` 판정은
없고 도구마다의 ``mcp_tool`` 판정만 있다. 자격을 싣지 않으므로(선언이 ``auth`` 를 막는다) 평문이다 —
다만 사설 주소로 풀릴 때만 보낸다.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import math
import secrets
import ssl
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from http.cookiejar import CookieJar, DefaultCookiePolicy
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit, urlunsplit

import httpx
import structlog
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from aaestro.access.baselines import url_target
from aaestro.access.client import DEPLOYMENT_UNREPORTED, DecisionSource
from aaestro.access.model import (
    MAX_CREDENTIAL_CHARS,
    ResourceKind,
    ask_summary_of,
    target_is_valid,
)
from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.core.manifest import McpTransport, sidecar_host, sidecar_url, with_ascii_host
from aaestro.core.tools import MCP_TASK_HEADER, decode_task_claim
from aaestro.egress.connect import (
    UNKNOWN_IDENTITY,
    EgressMode,
    Refusal,
    hold,
    is_public,
    refusal,
    refusal_body,
    relayed,
    resolve,
)
from aaestro.egress.redact import error_body, redact_header

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from aaestro.access.client import Verdict
    from aaestro.catalog import Catalog

log = structlog.get_logger(__name__)

MCP_PREFIX = "/mcp"
MCP_ROUTE = f"{MCP_PREFIX}/{{server}}"
SESSION_HEADER = "mcp-session-id"
SESSION_MAC_CHARS = 32
TOOLS_CALL = "tools/call"
CLIENT_GONE: Refusal = refusal(
    499, ErrorCode.ACC_001, "client closed the request while the call was held"
)
"""보류 중 에이전트가 끊었다 — 받을 쪽이 없는 응답이다. 승인 없이 끝난 보류라 ``ACC_001`` 이다."""
DENIED_RPC_CODE = -32001
"""JSON-RPC 서버 정의 에러 대역 — 도구 판정 거부. 메시지에 aaestro 코드를 싣는다."""

UPSTREAM_TIMEOUT = httpx.Timeout(connect=10.0, read=None, write=30.0, pool=10.0)
"""읽기는 끝을 두지 않는다 — MCP 의 서버 알림 스트림(GET)은 세션 내내 열려 있다."""
MAX_CAUSE_DEPTH = 10
"""로그가 따라가는 예외 사슬의 상한 — 순환한 사슬에서도 끝나게."""

_FORWARDED = frozenset(
    {
        "content-type", "accept", "mcp-session-id", "mcp-protocol-version", "last-event-id",
        "mcp-method", "mcp-name",
    }
)  # fmt: skip
_FORWARDED_PREFIX = "mcp-param-"
"""upstream 에 넘기는 요청 헤더 — 이름 허용 목록과 ``mcp-param-`` 접두사 (#645).

근거 (lockfile 의 ``mcp`` 2.1.0): 클라이언트는 요청마다 ``mcp-protocol-version`` ·
``mcp-method`` 를, 이름을 갖는 메서드에 ``mcp-name`` 을, ``tools/call`` 에 인자를 비춘
``Mcp-Param-*`` 을 붙인다 (``client/session.py:190-196``, 이름 ``shared/inbound.py:60,63,66,234``).
2026-07-28 로 협상한 서버는 본문과 맞지 않거나 빠진 헤더를 ``HEADER_MISMATCH`` 로 거절한다
(``shared/inbound.py:449-471`` · ``:526-595``, 호출은
``server/_streamable_http_modern.py:433,438``). 값은 upstream 이 이미 받는 본문의 복사라 새로
내보내는 것이 없다. 도구 판정은 계속 본문으로 한다 — 헤더는 판정에 쓰지 않는다.
``host`` · ``authorization`` 은 이 목록 밖이라 넘어가지 않고 프록시가 따로 싣는다."""
RETURNED_HEADERS = frozenset(
    {
        "content-type", "content-encoding", "mcp-session-id", "cache-control",
        "x-accel-buffering", "allow", "retry-after",
    }
)  # fmt: skip
"""에이전트에게 돌려주는 응답 헤더 — 허용 목록이다 (#636, 모델 종단 #390 과 같은 결).

근거 (lockfile 의 ``mcp`` 2.1.0): 클라이언트가 응답에서 읽는 것은 ``content-type`` (JSON / SSE 분기,
``client/streamable_http.py:348,381``) 과 ``mcp-session-id`` (``:143``) 뿐이다. 서버는 그 둘에 더해
SSE 에 ``cache-control`` · ``x-accel-buffering`` 을, 405 에 ``allow`` 를 낸다
(``server/streamable_http.py:647,717,840`` — 127.0.0.1 실측도 같다). ``content-encoding`` 은 2xx 를
압축된 원문 그대로 흘리므로 필요하고, ``retry-after`` 는 429 · 503 의 HTTP 재시도 힌트다.
재연결은 요청 헤더 ``last-event-id`` 와 본문의 SSE ``id`` · ``retry`` 로 하므로 응답 헤더가 없다.
그 밖 (쿠키 #403, 게이트웨이의 추적 · 세션 · 에코 헤더) 은 이름을 하나씩 막아서는 닫히지 않는다.
남는 값도 가린다."""
_BODY_HEADERS = frozenset({"content-type", "content-encoding"})
"""프록시가 다시 쓴 에러 본문에는 맞지 않는 헤더 — JSON 으로 새로 직렬화하고 디코딩한 뒤다."""


@dataclass(frozen=True)
class McpUpstream:
    """Where one agent's declared server lives, and what the proxy adds."""

    url: str
    target: str
    """판정 대상 — 해석 · 연결하는 이름과 같다. 해석할 수 없는 호스트면 비어 있다 (#1249)."""
    token: str | None
    sidecar: bool = False
    """에이전트 전용 사이드카 — 바깥 목적지가 아니라 egress 판정이 없다."""


@dataclass(frozen=True)
class McpUpstreams:
    """Resolves (agent, server) from the declarations — never from the request.

    Attributes:
        catalog: 선언 — 요청마다 읽어 서버 추가·삭제가 재시작 없이 반영된다.
        environ: 자격 값의 원천 (프록시 프로세스 env).
        tokens: 원격 MCP 서버에 붙여도 되는 자격 이름 — 운영자가 명시한 것만. 선언이 모델 키 같은
            다른 비밀 이름을 ``auth.token_env`` 로 적어도 그 값을 외부로 보내지 않는다.
    """

    catalog: Catalog
    environ: Mapping[str, str]
    tokens: frozenset[str]

    def resolve(
        self,
        agent: str,
        server: str,
        deployment: str | None,
        sidecars: Mapping[str, str] | None = None,
    ) -> McpUpstream | None:
        """The declared remote or sidecar server — None when the agent declares no such server.

        사이드카 주소는 레지스트리 답의 ``sidecars`` (배포 저장소의 이름 표, #889) 에서 나온다 —
        키는 있는데 그 서버가 없으면 거절한다. 키가 없으면 (옛 레지스트리) 배포 id 로 옛 (#476)
        이름을 계산하고, 배포 키까지 없으면 (``DEPLOYMENT_UNREPORTED``) 그 이전 이름으로, 배포 키가
        null 이면 거절한다.

        Raises:
            AaestroError: CONFIG/``CFG_002`` if the declared credential is not provided to the
                proxy.
        """
        try:
            manifest = self.catalog.agent(agent)
        except AaestroError as err:
            if err.code == ErrorCode.NF_001:
                return None
            raise
        declared = next((s for s in manifest.spec.mcp.servers if s.name == server), None)
        if declared is None or declared.transport is McpTransport.STDIO:
            return None
        if declared.sidecar is not None:
            # 주소는 선언이 아니라 runtime 의 이름 표에서 — 에이전트가 고르지 못한다
            if sidecars is not None:
                host = sidecars.get(server)
                if host is None:
                    log.warning("mcp sidecar refused", agent=agent, mcp_server=server,
                                reason="registry did not report the sidecar")  # fmt: skip
                    return None
                url = sidecar_url(host, declared)
                return McpUpstream(url=url, target=url_target(url) or "", token=None, sidecar=True)
            if deployment is None:
                # 키는 있는데 null — 새 레지스트리가 배포를 모른다. 옛 전역 이름으로 보내지 않는다
                log.warning("mcp sidecar refused", agent=agent, mcp_server=server,
                            reason="registry did not report the deployment")  # fmt: skip
                return None
            if deployment == DEPLOYMENT_UNREPORTED:
                log.info("mcp sidecar addressed by its pre-deployment name", agent=agent,
                         mcp_server=server)  # fmt: skip
                deployment = None
            url = sidecar_url(sidecar_host(deployment, agent, server), declared)
            return McpUpstream(url=url, target=url_target(url) or "", token=None, sidecar=True)
        if declared.url is None:
            return None
        target = url_target(declared.url) or ""
        token = None
        if declared.auth is not None:
            name = declared.auth.token_env
            token = self.environ.get(name) if name in self.tokens else None
            if not token:
                raise AaestroError(
                    category=ErrorCategory.CONFIG,
                    code=ErrorCode.CFG_002,
                    message="mcp server credential is not provided to the egress proxy",
                    agent=agent,
                    details={"mcp_server": server, "token_env": name},
                )
        return McpUpstream(url=declared.url, target=target, token=token)


def failure_fields(err: Exception) -> dict[str, Any]:
    """Log fields for a failed upstream call — kinds and errno only, never the exception text.

    예외 문자열에는 upstream 이 준 값 (``location``, 깨진 헤더 줄) 이나 프록시의 자격
    (``Illegal header value``) 이 실린다 (#1285). 연결 거부 · 인증서 오류의 구분은 원인 사슬 끝의
    종류와 errno 로 남긴다.
    """
    root: BaseException = err
    for _ in range(MAX_CAUSE_DEPTH):
        if isinstance(root, BaseExceptionGroup):  # 주소가 둘 이상인 호스트의 연결 실패 (anyio)
            root = root.exceptions[0]
            continue
        deeper = root.__cause__ or root.__context__
        if deeper is None:
            break
        root = deeper
    fields: dict[str, Any] = {"cause": type(err).__name__, "root_cause": type(root).__name__}
    # SSLError 의 errno 는 OS errno 가 아니라 SSL 코드다 — 실으면 다른 오류로 읽힌다
    if (
        isinstance(root, OSError)
        and not isinstance(root, ssl.SSLError)
        and isinstance(root.errno, int)
    ):
        fields["errno"] = root.errno
    return fields


class UpstreamStream(StreamingResponse):
    """Stream an upstream 2xx body and always close the upstream response afterwards (#903).

    upstream 2xx 본문을 그대로 흘리고, 어떻게 끝나든 upstream 응답을 닫는다. Starlette 의
    ``background`` 는 읽기 · 전송 중 예외 (클라이언트 끊김 포함) 에는 돌지 않아 연결이 샌다.
    """

    def __init__(
        self, answer: httpx.Response, *, headers: Mapping[str, str], upstream: Mapping[str, str]
    ) -> None:
        super().__init__(answer.aiter_raw(), status_code=answer.status_code, headers=headers)
        self._answer = answer
        self._upstream = upstream

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        try:
            await super().__call__(scope, receive, send)
        except httpx.TransportError as err:
            # 2xx 응답 도중 upstream 이 끊겼다 — 프록시 결함이 아니므로 어느 upstream 인지
            # 남기고 다시 올린다 (연결은 서버가 끊는다, #980). 값 · URL 은 싣지 않는다
            log.warning("upstream stream interrupted", cause=type(err).__name__, **self._upstream)
            raise
        finally:
            await self._answer.aclose()  # 이미 닫혔으면 아무것도 하지 않는다


@dataclass(frozen=True)
class SessionSeal:
    """Binds an upstream MCP session id to the (agent, server) it was issued to.

    upstream 은 모든 에이전트에게서 **같은 프록시 자격**을 받으므로 세션 주인을 가리지 못한다.
    그래서 프록시가 돌려주는 세션 id 에 (에이전트, 서버) 로 서명을 붙이고, 들어오는 id 는 서명을
    확인해 벗긴다 — 다른 에이전트의 세션 id 를 알아내도 쓰지 못한다. 상태가 없으므로 같은 키라면
    프록시 재시작을 넘는다.
    """

    key: bytes = field(default_factory=lambda: secrets.token_bytes(32))

    # 배포도 묶는다 — 같은 에이전트의 다른 배포가 받은 세션이 이 배포의 사이드카로 가지 않게 (#476)
    def seal(self, agent: str, server: str, session: str, deployment: str | None = None) -> str:
        return f"{session}.{self._mac(agent, server, session, deployment)}"

    def open(
        self, agent: str, server: str, sealed: str, deployment: str | None = None
    ) -> str | None:
        session, _, mac = sealed.rpartition(".")
        # bytes 로 비교한다 — compare_digest 는 비 ASCII str 에 TypeError 를 낸다
        if not session or not hmac.compare_digest(
            mac.encode(), self._mac(agent, server, session, deployment).encode()
        ):
            return None
        return session

    def _mac(self, agent: str, server: str, session: str, deployment: str | None) -> str:
        message = f"{agent}\n{server}\n{session}\n{deployment or ''}".encode()
        return hmac.new(self.key, message, hashlib.sha256).hexdigest()[:SESSION_MAC_CHARS]


@dataclass
class McpTermination:
    """The ``/mcp/{server}`` route — one agent's calls to one declared remote server."""

    access: Any
    upstreams: McpUpstreams
    mode: EgressMode = EgressMode.ENFORCE
    private_destinations: Collection[str] = ()
    allow_plaintext: bool = False
    http: httpx.AsyncClient = field(
        default_factory=lambda: httpx.AsyncClient(timeout=UPSTREAM_TIMEOUT)
    )
    resolver: Callable[[str, int], Awaitable[list[str]]] = resolve
    sessions: SessionSeal = field(default_factory=SessionSeal)

    def __post_init__(self) -> None:
        # 클라이언트 하나를 모든 에이전트가 쓴다 — 쿠키를 기억하면 A 의 세션이 B 에게 실린다 (#403)
        self.http.cookies = CookieJar(policy=DefaultCookiePolicy(allowed_domains=[]))

    def router(self) -> APIRouter:
        router = APIRouter()

        @router.api_route(MCP_ROUTE, methods=["GET", "POST", "DELETE"])
        async def terminate(server: str, request: Request) -> Response:
            return await self.handle(server, request)

        return router

    async def handle(self, server: str, request: Request) -> Response:
        credential = _bearer(request)
        if not credential:
            return _http_error(refusal(401, ErrorCode.ACC_001, "agent identity required"))
        agent, deployment, sidecars, source = await self.access.identify_placement(credential)
        if agent is None:
            if source is DecisionSource.UNREACHABLE:
                return _http_error(refusal(503, ErrorCode.ACC_002, "access registry unreachable"))
            return _http_error(refusal(401, ErrorCode.ACC_001, "agent identity refused"))
        try:
            upstream = self.upstreams.resolve(agent, server, deployment, sidecars)
        except AaestroError as err:
            log.error("mcp credential unavailable", agent=agent, mcp_server=server,
                      error_code=err.code)  # fmt: skip
            return _http_error(relayed(502, err, err.message))
        if upstream is None:
            return _http_error(
                refusal(404, ErrorCode.NF_001, "no such remote mcp server declared for this agent")
            )
        if not upstream.target:
            # 묻지도 해석하지도 않는다 — 판정할 이름이 없다. 선언은 요청마다 읽어 기동이 못 막는다
            log.warning("mcp upstream did not resolve", agent=agent, mcp_server=server,
                        resource=ResourceKind.EGRESS.value, target="", error_code="NET_001",
                        reason="host name cannot be encoded")  # fmt: skip
            return _http_error(refusal(502, ErrorCode.NET_001, "remote mcp server did not resolve"))
        body = await request.body()
        # 본문 형식은 레지스트리에 묻기 전에 전부 본다 — 틀린 요청은 판정을 만들지 않는다 (#790)
        calls = self._tool_calls(agent, server, body)
        if isinstance(calls, Response):
            return calls
        # 호스트 판정과 도구 판정을 모두 모은 뒤 ask 를 한 번에 붙잡는다 — 차례로 기다리면 보류
        # 예산이 둘이 되어 agentd 의 도구 상한 (ask 상한 + 30초) 을 넘긴다
        held: list[tuple[Verdict, ResourceKind, str, str]] = []
        if not upstream.sidecar:
            verdict = await self.access.decide(credential, ResourceKind.EGRESS, upstream.target)
            refused = self._refusal(verdict, ResourceKind.EGRESS, upstream.target)
            if self._held(verdict):
                held.append((verdict, ResourceKind.EGRESS, upstream.target, upstream.target))
            elif refused is not None:
                return _http_error(refused)
        denied = await self._decide_tools(credential, calls, held)
        if denied is not None:
            return denied
        refused = await self._hold_all(request, held)
        if refused is not None:
            # 요청 하나면 JSON-RPC 오류로 — SDK 가 비2xx 의 다른 본문은 일반 문구로 바꾼다
            return _refused(_parsed_or_none(body), refused)
        return await self._forward(request, (agent, server, deployment), upstream, body)

    def _tool_calls(
        self, agent: str, server: str, body: bytes
    ) -> Response | list[tuple[Any, str, str]]:
        """본문의 ``tools/call`` 을 (JSON-RPC id 용 원본, ``server/tool``, 인자 요약) 으로 모은다.

        하나라도 형식이 틀리면 응답을 돌려준다 — 레지스트리가 400 으로 거절할 대상은 묻지 않는다.
        """
        if not body:
            return []
        try:
            parsed = json.loads(body)
        except (ValueError, RecursionError):
            return _http_error(refusal(400, ErrorCode.VAL_002, "mcp request is not JSON"))
        messages = parsed if isinstance(parsed, list) else [parsed]
        calls: list[tuple[Any, str, str]] = []
        for message in messages:
            if not isinstance(message, dict) or message.get("method") != TOOLS_CALL:
                continue
            params = message.get("params")
            params = params if isinstance(params, dict) else {}
            tool = params.get("name")
            if not isinstance(tool, str) or not tool:
                return _http_error(
                    refusal(400, ErrorCode.VAL_002, "tools/call without a tool name")
                )
            target = f"{server}/{tool}"
            if not target_is_valid(target):
                # 값은 싣지 않는다 — 호출자가 고른 문자열이다
                log.warning(
                    "mcp tool target malformed",
                    agent=agent,
                    mcp_server=server,
                    resource=ResourceKind.MCP_TOOL.value,
                    error_code="VAL_002",
                )
                return _http_error(
                    refusal(400, ErrorCode.VAL_002, "tools/call tool name is not acceptable")
                )
            # 구조 상태에서 가린 사본으로 요약한다 — 보내는 본문은 그대로다
            summary = ask_summary_of(params.get("arguments"))
            calls.append((parsed, target, summary))
        return calls

    async def _decide_tools(
        self,
        credential: str,
        calls: list[tuple[Any, str, str]],
        held: list[tuple[Verdict, ResourceKind, str, str]],
    ) -> Response | None:
        """``tools/call`` 마다 판정한다 — 하나라도 막히면 아무것도 보내지 않는다.

        ``ask`` 는 ``held`` 에 모으기만 한다 — 거부가 하나도 없을 때만 호출자가 붙잡는다 (보내지
        않을 묶음을 운영자에게 묻지 않는다).
        """
        for _parsed, target, summary in calls:
            verdict = await self.access.decide(credential, ResourceKind.MCP_TOOL, target)
            refused = self._refusal(verdict, ResourceKind.MCP_TOOL, target)
            if self._held(verdict):
                held.append((verdict, ResourceKind.MCP_TOOL, target, summary))
            elif refused is not None:
                return _refused(calls[0][0], refused)
        return None

    async def _hold_all(
        self, request: Request, held: list[tuple[Verdict, ResourceKind, str, str]]
    ) -> Refusal | None:
        """Hold every ``ask`` together — 모두 승인돼야 보낸다 (#1073).

        하나가 거부되거나 에이전트가 끊으면 나머지 대기를 취소한다. 남은 보류 기록은 레지스트리의
        마감으로 닫힌다 (강제 지점이 닫는 API 가 없다).
        """
        if not held:
            return None
        # 모양 · 형식이 틀린 주장은 없는 것과 같다 — 거절하지 않고 늘 다시 묻는다. 값은 싣지 않는다
        claim = decode_task_claim(request.headers.get(MCP_TASK_HEADER))
        waiting = {asyncio.ensure_future(hold(self.access, *entry, task=claim)) for entry in held}
        gone = asyncio.ensure_future(_disconnected(request))
        try:
            while waiting:
                done, _ = await asyncio.wait({*waiting, gone}, return_when=asyncio.FIRST_COMPLETED)
                if gone in done:
                    return CLIENT_GONE
                for task in done:
                    waiting.discard(task)
                    refused = task.result()
                    if refused is not None:
                        return refused
            return None
        finally:
            for task in (*waiting, gone):
                task.cancel()
            await asyncio.gather(*waiting, gone, return_exceptions=True)

    async def _forward(
        self,
        request: Request,
        owner: tuple[str, str, str | None],
        upstream: McpUpstream,
        body: bytes,
    ) -> Response:
        agent, server, deployment = owner
        parts = with_ascii_host(urlsplit(upstream.url))  # target 과 같은 이름 — handle 이 확인했다
        # 사이드카에는 자격을 싣지 않는다 — 평문이어도 나갈 비밀이 없다. 사설 주소 요구는 아래에서
        plaintext = upstream.sidecar or (
            self.allow_plaintext and upstream.target in self.private_destinations
        )
        if parts.scheme == "http" and not plaintext:
            # 도구 인자와 결과도 민감하다 — 평문은 스위치를 켜고 사설로 명시한 목적지만.
            # 스위치 하나로 모든 서버를 열면 운영 설정의 실수가 공인 호스트로의 평문이 된다 (#302)
            log.error("mcp over plaintext refused", agent=agent,
                      resource=ResourceKind.EGRESS.value, target=upstream.target)  # fmt: skip
            return _http_error(refusal(502, ErrorCode.CFG_001, "remote mcp server must use https"))
        sealed = request.headers.get(SESSION_HEADER)
        session = (
            self.sessions.open(agent, server, sealed, deployment) if sealed is not None else None
        )
        if sealed is not None and session is None:
            # MCP 명세는 모르는 세션에 404 로 답하게 한다
            log.warning("mcp session not issued to this agent", agent=agent, mcp_server=server,
                        resource=ResourceKind.MCP_TOOL.value, target=server)  # fmt: skip
            return _http_error(refusal(404, ErrorCode.NF_001, "unknown mcp session"))
        try:
            address = await self._address(parts, upstream.target)
        except (OSError, TimeoutError) as err:
            # 해석 실패는 주소 거절이 아니라 일시 장애일 수 있다 — CONNECT 와 같이 재시도하게
            log.warning("mcp upstream did not resolve", agent=agent,
                        resource=ResourceKind.EGRESS.value, target=upstream.target,
                        error_code="NET_001", **failure_fields(err))  # fmt: skip
            return _http_error(refusal(502, ErrorCode.NET_001, "remote mcp server did not resolve"))
        if address is None and parts.scheme == "http":
            log.error("mcp plaintext to a public address refused", agent=agent,
                      resource=ResourceKind.EGRESS.value, target=upstream.target)  # fmt: skip
            return _http_error(
                refusal(
                    502,
                    ErrorCode.CFG_001,
                    "plain http is sent only to a server that resolves privately",
                )
            )
        if address is None:
            log.warning("mcp upstream at a private address refused", agent=agent,
                        resource=ResourceKind.EGRESS.value, target=upstream.target,
                        error_code="ACC_001")  # fmt: skip
            return _http_error(
                refusal(403, ErrorCode.ACC_001, "remote mcp server resolves to a private address")
            )
        try:
            outbound = self._outbound(request, parts, address, upstream, body, session)
            answer = await self.http.send(outbound, stream=True)
        except (httpx.HTTPError, httpx.InvalidURL, UnicodeError) as err:
            # 뒤의 둘은 httpx 가 해석하지 못한 URL 이다 — 선언의 경로나 응답의 ``location``
            log.warning("mcp upstream unreachable", agent=agent,
                        resource=ResourceKind.EGRESS.value, target=upstream.target,
                        error_code="NET_001", **failure_fields(err))  # fmt: skip
            return _http_error(refusal(502, ErrorCode.NET_001, "remote mcp server unreachable"))
        # httpx 는 값을 UTF-8 로 풀기도 한다 — 받은 바이트 그대로 돌려주게 latin-1 로 읽는다 (#1281)
        received = httpx.Headers(answer.headers.raw, encoding="latin-1")
        headers = {k: v for k, v in received.items() if k.lower() in RETURNED_HEADERS}
        if upstream.token is not None:
            # 프록시가 붙인 자격이 되비치지 않게 — 모델 API 종단과 같은 가림 (#390)
            headers = {k: redact_header(v, upstream.token) for k, v in headers.items()}
        issued = received.get(SESSION_HEADER)
        if issued is not None and headers[SESSION_HEADER] != issued:
            # 세션 id 는 서명해 그대로 돌려줘야 쓸 수 있다 — 가리면 세션이 깨지고, 그대로면
            # 자격이 에이전트에 닿는다. 응답 전체를 거절한다 (#390)
            await answer.aclose()
            log.warning("mcp session id carried the proxy credential", agent=agent,
                        mcp_server=server, resource=ResourceKind.MCP_TOOL.value,
                        target=server)  # fmt: skip
            return _http_error(
                refusal(502, ErrorCode.CFG_001, "remote mcp server echoed the proxy credential")
            )
        if issued is not None:
            headers = {k: v for k, v in headers.items() if k.lower() != SESSION_HEADER}
            headers[SESSION_HEADER] = self.sessions.seal(agent, server, issued, deployment)
        if upstream.token is not None and not answer.is_success:
            try:
                returned = await error_body(answer, upstream.token)
            finally:
                await answer.aclose()
            return JSONResponse(
                status_code=answer.status_code,
                content=returned,
                headers={k: v for k, v in headers.items() if k.lower() not in _BODY_HEADERS},
            )
        return UpstreamStream(
            answer,
            headers=headers,
            upstream={
                "agent": agent,
                "mcp_server": server,
                "resource": ResourceKind.MCP_TOOL.value,
                "target": server,
            },
        )

    async def _address(self, parts: Any, target: str) -> str | None:
        """연결할 주소 — 확인한 주소로 붙어 판정과 연결 사이에 이름이 바뀌지 못하게 한다.

        맞는 주소가 없으면 None, 해석 실패 (OSError · TimeoutError) 는 올린다.
        """
        port = parts.port or (443 if parts.scheme == "https" else 80)
        addresses = await asyncio.wait_for(self.resolver(parts.hostname, port), 10.0)
        if parts.scheme == "http":
            # 평문은 **실제로 사설 주소로 풀린** 곳에만 — 목록에 있는 이름이 공인 주소로 풀려도
            # 자격이 평문으로 나가지 않게 (#305 리뷰)
            private = [a for a in addresses if not is_public(a)]
            return private[0] if private else None
        if target in self.private_destinations:
            return addresses[0] if addresses else None
        public = [a for a in addresses if is_public(a)]
        return public[0] if public else None

    def _outbound(
        self,
        request: Request,
        parts: Any,
        address: str,
        upstream: McpUpstream,
        body: bytes,
        session: str | None,
    ) -> httpx.Request:
        host = f"[{address}]" if ":" in address else address
        netloc = f"{host}:{parts.port}" if parts.port else host
        # 세션 id 는 서명을 벗긴 값으로 따로 싣는다. 목록으로 둬 중복 헤더도 그대로 간다 —
        # 합치면 upstream 의 중복 라우팅 헤더 거절 (HEADER_MISMATCH) 을 프록시가 흐린다 (#645)
        headers = [
            (k, v)
            for k, v in request.headers.items()
            if (k.lower() in _FORWARDED or k.lower().startswith(_FORWARDED_PREFIX))
            and k.lower() != SESSION_HEADER
        ]
        # host · authorization 은 허용 목록 밖이라 위에 없다 — 프록시 값만 실린다
        headers.append(("host", parts.netloc))
        if upstream.token is not None:
            headers.append(("authorization", f"Bearer {upstream.token}"))
        if session is not None:
            headers.append((SESSION_HEADER, session))
        extensions = {"sni_hostname": parts.hostname} if parts.scheme == "https" else {}
        return self.http.build_request(
            request.method,
            urlunsplit((parts.scheme, netloc, parts.path or "/", parts.query, "")),
            # ASGI 가 latin-1 로 푼 값을 받은 바이트 그대로 보낸다 — 판단은 서버가 한다 (#1277)
            headers=httpx.Headers(headers, encoding="latin-1"),
            content=body,
            extensions=extensions,
        )

    def _held(self, verdict: Verdict) -> bool:
        # 기록 모드는 ask 도 거부와 같이 기록만 하고 보낸다 (#1071) — 붙잡는 것은 강제 모드뿐이다
        return verdict.asked and self.mode is EgressMode.ENFORCE

    def _refusal(self, verdict: Verdict, kind: ResourceKind, target: str) -> Refusal | None:
        fields = {
            "agent": verdict.agent or "",
            "resource": kind.value,
            "target": target,
            "decision": verdict.decision,
            "decision_source": verdict.source.value,
            "decided_by": verdict.decided_by,
        }
        if verdict.allowed:
            log.info("mcp call allowed", **fields)
            return None
        if self._held(verdict):
            log.info("mcp call held", **fields)
            return None
        if verdict.source is DecisionSource.UNREACHABLE:
            log.warning("mcp call undecidable", error_code="ACC_002", **fields)
            return refusal(503, ErrorCode.ACC_002, "access registry unreachable")
        if verdict.agent is None or verdict.decided_by == UNKNOWN_IDENTITY:
            log.warning("mcp call identity refused", **fields)
            return refusal(401, ErrorCode.ACC_001, "agent identity refused")
        if self.mode is EgressMode.RECORD:
            log.warning("mcp call denied but recorded only", **fields)
            return None
        log.info("mcp call denied", error_code="ACC_001", **fields)
        return refusal(403, ErrorCode.ACC_001, f"{kind.value} denied: {target}")


def _bearer(request: Request) -> str:
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    token = token.strip() if scheme.lower() == "bearer" else ""
    # 미들웨어 없이 라우터를 쓰는 경우의 다층 방어 — 운영에서는 라우팅 전 검사가 같은 기준으로
    # 먼저 거른다. 레지스트리가 400 으로 거절할 길이는 자격 없음과 같이 묻지 않는다 (#775)
    return token if len(token) <= MAX_CREDENTIAL_CHARS else ""


async def _disconnected(request: Request) -> None:
    """에이전트가 끊을 때 돌아온다 — 본문은 이미 읽었으므로 다음 메시지는 끊김뿐이다."""
    while (await request.receive())["type"] != "http.disconnect":
        pass


def _parsed_or_none(body: bytes) -> Any:
    try:
        return json.loads(body) if body else None
    except (ValueError, RecursionError):
        return None


def _refused(parsed: Any, refused: Refusal) -> JSONResponse:
    if isinstance(parsed, dict) and "id" in parsed:
        # 요청 하나에는 JSON-RPC 에러로 답한다 — MCP 클라이언트가 그 호출의 실패로 받는다
        return _rpc_error(parsed["id"], refused)
    return _http_error(refused)


def _http_error(refused: Refusal) -> JSONResponse:
    status, err = refused
    return JSONResponse(status_code=status, content=refusal_body(err))


def _returnable_id(request_id: Any) -> Any:
    """응답에 실을 수 있는 JSON-RPC id — 짝 없는 surrogate 가 든 문자열, 문자열 · 수가 아닌 값,
    JSON 이 아닌 수는 id 를 모를 때의 ``null`` 이다 (#1277)."""
    if isinstance(request_id, str):
        try:
            request_id.encode("utf-8")
        except UnicodeEncodeError:
            return None
        return request_id
    if isinstance(request_id, bool):  # int 의 하위 타입이지만 JSON 의 수가 아니다
        return None
    if isinstance(request_id, int) or (isinstance(request_id, float) and math.isfinite(request_id)):
        return request_id
    return None


def _rpc_error(request_id: Any, refused: Refusal) -> JSONResponse:
    _status, err = refused
    return JSONResponse(
        status_code=200,
        content={
            "jsonrpc": "2.0",
            "id": _returnable_id(request_id),
            "error": {
                "code": DENIED_RPC_CODE,
                "message": f"{err.code}: {err.message}",
                "data": refusal_body(err)["error"],
            },
        },
    )


__all__ = [
    "MCP_PREFIX",
    "MCP_ROUTE",
    "RETURNED_HEADERS",
    "McpTermination",
    "McpUpstream",
    "McpUpstreams",
    "SessionSeal",
    "failure_fields",
]
