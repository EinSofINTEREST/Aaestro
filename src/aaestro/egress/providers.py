"""Model API termination — the proxy holds the provider key, not the agent (#293).

에이전트는 프록시를 provider base URL 로 부르고, API 키 자리에 **자기 신원**을 싣는다. 프록시는
신원으로 판정한 뒤 신원을 떼고 진짜 키를 붙여 provider 로 보낸다 — 에이전트 컨테이너에는 키가
없으므로 키 회수가 재배포 없이 된다 (02 Secrets Injection).

판정은 ``model`` 자원의 **provider 이름**(``anthropic``)이다 (#399): 운영자가 회수하는 것은
"그 provider 의 모델 API" 이지 그 배치의 upstream 주소가 아니고, ``egress`` (CONNECT 목적지) 와
판정 공간이 갈려 있다. 결정 provider 는 ``decision`` 자원의 provider 이름으로 판정한다 (#740).
"""

from __future__ import annotations

import asyncio
import hashlib
import math
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from http.cookiejar import CookieJar, DefaultCookiePolicy
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import httpx
import structlog
from fastapi import APIRouter, FastAPI, Request
from fastapi.exception_handlers import http_exception_handler
from fastapi.responses import JSONResponse, Response
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.types import Scope

from aaestro.access.client import DecisionSource
from aaestro.access.model import MAX_CREDENTIAL_CHARS, ResourceKind
from aaestro.body_limit import BodyCap
from aaestro.core.body_caps import EGRESS_MCP_BODY_MAX_BYTES, EGRESS_PROVIDER_BODY_MAX_BYTES
from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.core.manifest import with_ascii_host
from aaestro.decision import DECISION_PROXY_PREFIX
from aaestro.decision.providers import jev
from aaestro.egress.connect import (
    UNKNOWN_IDENTITY,
    Decider,
    EgressMode,
    Refusal,
    Resolver,
    is_public,
    refusal,
    refusal_body,
    resolve,
)
from aaestro.egress.mcp import MCP_PREFIX, MCP_ROUTE, UpstreamStream, failure_fields
from aaestro.egress.redact import error_body, redact_header
from aaestro.http_auth import AdmitBeforeRouting
from aaestro.http_errors import ErrorBoundary, unroutable_problem
from aaestro.observability.metrics import Metrics

log = structlog.get_logger(__name__)

RESOLVE_TIMEOUT_S = 10.0
PROVIDERS_PATH = "/v1/providers"
"""프록시가 실제로 중계하는 provider 목록 (#644).

catch-all 보다 먼저 붙어야 ``v1`` provider 로 잡히지 않는다."""
UPSTREAM_TIMEOUT_S = 600.0
"""모델 호출은 길다 — 스트리밍 응답이 끝날 때까지 기다린다."""

_HOP_BY_HOP = frozenset(
    {
        "connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te",
        "trailer", "transfer-encoding", "upgrade", "host", "content-length",
    }
)  # fmt: skip
_IDENTITY_HEADERS = frozenset({"x-api-key", "authorization"})

COMMON_REQUEST_HEADERS = frozenset({"content-type", "accept", "accept-encoding", "user-agent"})
"""어느 provider 로든 보내는 요청 헤더 — 본문 해석과 응답 형식에 필요한 것뿐.

허용 목록이다: 에이전트가 고른 헤더가 운영자의 키와 함께 upstream 에 닿으면 그 키의 과금·자원
범위(조직·프로젝트 헤더)나 자격 해석(``api-key`` 류를 먼저 읽는 게이트웨이)을 에이전트가 바꾼다.
이름을 하나씩 막아서는 닫히지 않는다. ``content-length`` 는 전송 계층이 본문에서 다시 계산한다."""

RETURNED_HEADERS = frozenset(
    {
        "content-type", "content-encoding", "request-id", "x-request-id",
        "retry-after", "retry-after-ms", "x-should-retry",
    }
)  # fmt: skip
RETURNED_HEADER_PREFIXES = ("anthropic-ratelimit-", "x-ratelimit-")
"""에이전트에게 돌려주는 응답 헤더 — 허용 목록이다 (#390).

본문 해석(``content-type`` · 원문 그대로 흘리는 2xx 의 ``content-encoding``), SDK 가 읽는
요청 id · 재시도 힌트, rate limit 헤더뿐. 요청 헤더를 되비추는 upstream(디버그 에코 ·
게이트웨이)은 주입한 키를 아무 이름으로나 돌려줄 수 있어 이름을 하나씩 막아서는 닫히지 않는다 —
쿠키(upstream 세션)도 여기서 빠진다. 남는 값도 가린다."""

EGRESS_ERROR_CODE_HEADER = "x-aaestro-egress-error-code"
"""프록시 **자신의** 권한 판정 거절에만 싣는 에러 코드 (``ACC_001`` · ``ACC_002``).

에이전트가 이것으로 프록시의 거절을 provider 실패와 가른다 (#398). 본문의 ``code`` 는 upstream 이
흉내 낼 수 있지만 이 헤더는 위 허용 목록 밖이라 upstream 에서 오지 않는다. agentd 쪽
``EGRESS_ERROR_CODE_HEADER`` 와 같은 이름이어야 한다."""
_DECISION_REFUSALS = frozenset({(403, ErrorCode.ACC_001), (503, ErrorCode.ACC_002)})
"""위 헤더를 싣는 거절 (상태, 코드)."""

_BODY_HEADERS = frozenset({"content-type", "content-encoding"})
"""프록시가 다시 쓴 에러 본문에는 맞지 않는 헤더 — JSON 으로 새로 직렬화하고 디코딩한 뒤다."""

RATE_LIMITED = 429
DEFAULT_KEY_COOLDOWN_S = 60.0
"""429 가 ``Retry-After`` 를 싣지 않았을 때 그 키를 빼 두는 시간 (#360)."""
MAX_KEY_COOLDOWN_S = 3600.0
"""upstream 이 준 ``Retry-After`` 의 상한 — 큰 값 하나로 키를 사실상 영구히 빼지 않게."""


@dataclass(frozen=True)
class Upstream:
    """Where a provider's calls go, and the key the proxy adds.

    Attributes:
        base_url: provider 주소 (예: ``https://api.anthropic.com``).
        target: 판정 대상 이름 — 모델은 provider 이름, 결정 provider 는 설정의 provider 이름.
        api_key: 프록시만 쥐는 키 — 하나일 때의 표기. 여럿이면 이 값은 ``api_keys`` 의 첫 키다.
        api_keys: 같은 provider 의 키들 (#360) — 429 를 받은 키를 쉬게 하고 다음 키로 넘긴다.
        key_header: 키를 싣는 헤더.
        key_scheme: 키 앞에 붙는 인증 스킴 (``Bearer``) — 비우면 키만 싣는다.
        request_headers: upstream 으로 통과시키는 요청 헤더 이름(소문자) — 그 밖은 떼어 낸다.
    """

    base_url: str
    target: str
    api_key: str = ""
    key_header: str = "x-api-key"
    key_scheme: str = ""
    request_headers: frozenset[str] = COMMON_REQUEST_HEADERS
    resource: ResourceKind = ResourceKind.MODEL
    """판정 자원 종류 — 모델 API 는 ``model``, 결정 provider 는 ``decision`` (#740)."""
    endpoints: frozenset[tuple[str, str]] = frozenset()
    """키를 붙여 보내도 되는 ``(METHOD, path)`` — 모델 API 만. 여기 없는 경로는 보내지 않는다.

    호스트 단위 판정만으로 경로를 열어 두면 모델 호출을 허락받은 에이전트가 프록시의 키로
    provider 의 다른(상태를 바꾸는) API 까지 부른다."""
    api_keys: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        keys = self.api_keys or ((self.api_key,) if self.api_key else ())
        if not keys or not all(keys):
            raise ValueError("an upstream needs at least one non-empty key")
        if self.api_key and self.api_key != keys[0]:
            raise ValueError("api_key must be the first of api_keys")
        object.__setattr__(self, "api_keys", keys)
        object.__setattr__(self, "api_key", keys[0])


class KeyPool:
    """Round-robin over an upstream's keys, skipping keys cooling down after a 429 (#360).

    보호 대상: ``_next`` · ``_until``. 이벤트 루프 하나에서만 바꾸고 바꾸는 메서드에 await 가 없어
    동시 요청이 그 사이에 끼어들지 못한다. ``_until`` 은 길이가 고정된 리스트라 메트릭 스크레이프
    스레드가 ``cooling`` 으로 읽어도 안전하다. 프로세스 메모리 — 재시작하면 모든 키가 다시 쓰인다.
    """

    def __init__(self, keys: tuple[str, ...], clock: Callable[[], float]) -> None:
        self.keys = keys
        self._clock = clock
        self._until = [0.0] * len(keys)
        self._next = 0

    def pick(self, *, excluding: int | None = None) -> int | None:
        """다음 차례의 쉬지 않는 키 — 모두 쉬고 있으면 None."""
        now = self._clock()
        for step in range(len(self.keys)):
            index = (self._next + step) % len(self.keys)
            if index != excluding and self._until[index] <= now:
                self._next = (index + 1) % len(self.keys)
                return index
        return None

    def first(self) -> tuple[int, bool]:
        """요청의 첫 키와 재전송 가능 여부 — 모두 쉬고 있으면 가장 먼저 풀리는 키로 한 번만 보낸다
        (그 응답은 그대로 돌려준다 — 그 사이 다른 키가 풀려도 재전송하지 않는다)."""
        index = self.pick()
        if index is None:
            return min(range(len(self.keys)), key=self._until.__getitem__), False
        return index, True

    def cool(self, index: int, seconds: float) -> None:
        # 겹친 429 의 짧은 Retry-After 가 진행 중인 쿨다운을 줄이지 않게 — 늘리기만 한다
        self._until[index] = max(self._until[index], self._clock() + seconds)

    def cooling(self) -> int:
        now = self._clock()
        return sum(until > now for until in self._until)


def create_provider_app(
    access: Decider,
    upstreams: Mapping[str, Upstream],
    *,
    mode: EgressMode = EgressMode.ENFORCE,
    http: httpx.AsyncClient | None = None,
    routers: Sequence[APIRouter] = (),
    resolver: Resolver = resolve,
    decision_upstreams: Mapping[str, Upstream] | None = None,
    metrics: Metrics | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> FastAPI:
    """Build the termination app — ``/{provider}/{path}`` forwards to that provider.

    ``routers`` 는 provider 경로보다 **먼저** 붙는다 — 원격 MCP 종단(``/mcp/{server}``)이
    ``mcp`` 라는 provider 로 잘못 잡히지 않게. 결정 provider 는 ``/decision/{name}/{path}`` 다
    (#595) — 모델 API 와 같은 판정 · 키 주입 · 응답 가림을 지난다. upstream 마다 키 풀이 하나다
    (#360) — ``clock`` 은 쿨다운을 재는 단조 시계다.
    """
    client = http or httpx.AsyncClient(timeout=UPSTREAM_TIMEOUT_S)
    # 모든 에이전트의 호출이 이 클라이언트 하나를 지난다 — 쿠키를 기억하면 한 에이전트의 호출에
    # upstream 이 심은 세션이 다른 에이전트의 다음 호출에 실린다
    client.cookies = _forgetful_jar()
    # 문서 경로 · 슬래시 리다이렉트를 닫고 자격 확인을 라우팅 앞에 둔다 — 자격 없는 호출자가
    # 응답 차이 (404 · 403 · 307) 로 허용 엔드포인트를 열거하지 못하게 (#462, #495)
    app = FastAPI(
        title="Aaestro egress — provider termination",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        redirect_slashes=False,
    )
    app.add_middleware(BodyCap, limit=_body_limit)
    app.add_middleware(
        AdmitBeforeRouting,
        admit=_require_credential,
        render_error=_unauthenticated,
        open_routes=frozenset({("GET", PROVIDERS_PATH)}),
    )
    # 처리하지 못한 예외의 최상위 경계 (#874 · #980). 프록시의 권한 거절 헤더는 싣지 않는다 —
    # 판정이 아니라 프록시 자신의 결함이다
    app.add_middleware(
        ErrorBoundary,
        event="unhandled exception in egress provider api",
        message="unhandled error in egress provider api",
        render=lambda err: _error((500, err)),
    )

    @app.exception_handler(StarletteHTTPException)
    async def _on_unroutable(request: Request, err: StarletteHTTPException) -> Response:
        # 틀린 메서드도 typed 로 — 라우트 부재의 404 는 다른 앱과 같이 코드 없는 기본 응답이다
        problem = unroutable_problem(err)
        if problem is None:
            return await http_exception_handler(request, err)
        return JSONResponse(
            status_code=err.status_code, content=refusal_body(problem), headers=err.headers
        )

    for router in routers:
        app.include_router(router)

    decisions = decision_upstreams or {}
    pools = {name: KeyPool(upstream.api_keys, clock) for name, upstream in upstreams.items()}
    decision_pools = {
        name: KeyPool(upstream.api_keys, clock) for name, upstream in decisions.items()
    }
    if metrics is not None:
        cooldown = metrics.gauge("aaestro_egress_key_cooldown")
        for name, pool in pools.items():
            cooldown.labels(provider=name).set_function(pool.cooling)
        # 모델 provider 와 이름 공간이 겹칠 수 있다 (#740) — 시계열이 합쳐지지 않게 가른다
        for name, pool in decision_pools.items():
            cooldown.labels(provider=f"decision:{name}").set_function(pool.cooling)

    @app.get(PROVIDERS_PATH)
    async def providers() -> dict[str, list[str]]:
        # 무인증 — 키가 아니라 어떤 provider 를 중계하는지만 알린다. 배포가 기동 전에 묻는다 (#644).
        # 모델 목록은 ``providers`` 그대로 두고 결정 목록을 별도 키로 더한다 (#713)
        return {"providers": sorted(upstreams), "decision_providers": sorted(decisions)}

    @app.api_route(f"/{DECISION_PROXY_PREFIX}/{{name}}/{{path:path}}", methods=["POST"])
    async def decide(name: str, path: str, request: Request) -> Response:
        upstream = decisions.get(name)
        if upstream is None:
            return _error(refusal(404, ErrorCode.NF_001, "unknown decision provider"))
        return await _forward(
            upstream, decision_pools[name], path, request,
            access=access, client=client, resolver=resolver, mode=mode,
        )  # fmt: skip

    @app.api_route("/{provider}/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
    async def forward(provider: str, path: str, request: Request) -> Response:
        upstream = upstreams.get(provider)
        if upstream is None:
            return _error(refusal(404, ErrorCode.NF_001, "unknown provider"))
        return await _forward(
            upstream, pools[provider], path, request,
            access=access, client=client, resolver=resolver, mode=mode,
        )  # fmt: skip

    return app


def _body_limit(scope: Scope) -> int:
    is_mcp = getattr(scope.get("route"), "path", None) == MCP_ROUTE
    return EGRESS_MCP_BODY_MAX_BYTES if is_mcp else EGRESS_PROVIDER_BODY_MAX_BYTES


async def _forward(
    upstream: Upstream,
    pool: KeyPool,
    path: str,
    request: Request,
    *,
    access: Decider,
    client: httpx.AsyncClient,
    resolver: Resolver,
    mode: EgressMode,
) -> Response:
    """판정 → 엔드포인트 검사 → 신원 헤더를 떼고 키를 붙여 전달 → 응답 가림.

    429 를 받으면 그 키를 쉬게 하고 쉬지 않는 다른 키가 있을 때만 같은 요청을 **한 번** 다시
    보낸다 (#360) — 재전송을 더 하면 agentd 의 rate limit 재시도와 backoff 가 곱해진다 (05 Retry
    Layering). 판정은 요청당 한 번이다.
    """
    # 신원 판정이 엔드포인트 검사보다 먼저다 — 통하지 않는 자격은 어느 엔드포인트에서나
    # 같은 401 이라, 응답 차이로 허용 엔드포인트를 열거하지 못한다 (#495)
    credential = _credential(request)
    if not credential:  # 미들웨어 없이 라우터를 쓰는 경우의 다층 방어
        return _error(refusal(401, ErrorCode.ACC_001, "agent identity required"))
    verdict = await access.decide(credential, upstream.resource, upstream.target)
    refused = _refusal(verdict, upstream, mode)
    if refused is not None:
        return refused

    # 판정한 경로를 그대로 보낸다 — 맞춰 본 것과 보내는 것이 다르면 여는 범위를 알 수 없다
    endpoint = path.strip("/")
    if (request.method.upper(), endpoint) not in upstream.endpoints:
        log.warning(
            "provider endpoint not allowed",
            agent=verdict.agent or "",
            resource=upstream.resource.value,
            target=f"{upstream.target}/{path}",
            error_code="ACC_001",
        )
        return _error(
            refusal(403, ErrorCode.ACC_001, "provider endpoint not allowed through the proxy")
        )

    headers = {
        name: value
        for name, value in request.headers.items()
        if name.lower() in upstream.request_headers - _HOP_BY_HOP - _IDENTITY_HEADERS
    }
    try:
        base = await _pinned_base(upstream.base_url, resolver, headers)
    except (OSError, TimeoutError, UnicodeError) as err:
        # 해석 실패는 주소 거절이 아니라 일시 장애일 수 있다 — CONNECT 와 같이 재시도하게.
        # UnicodeError (인코딩할 수 없는 이름, #1249) 는 기동이 먼저 거절한다
        log.warning(
            "provider upstream did not resolve",
            agent=verdict.agent or "",
            resource=upstream.resource.value,
            target=upstream.target,
            error_code="NET_001",
            **failure_fields(err),
        )
        return _error(refusal(502, ErrorCode.NET_001, "provider did not resolve"))
    if base is None:
        log.error("provider plaintext to a public address refused", agent=verdict.agent or "",
                  resource=upstream.resource.value, target=upstream.target)  # fmt: skip
        return _error(
            refusal(
                502,
                ErrorCode.CFG_001,
                "plain http is sent only to an upstream that resolves privately",
            )
        )
    body = await request.body()
    index, resendable = pool.first()
    for attempt in range(2):
        headers[upstream.key_header] = _key_value(upstream, pool.keys[index])
        try:
            outbound = client.build_request(
                request.method,
                f"{base}/{endpoint}",
                params=request.query_params,
                # ASGI 가 latin-1 로 푼 값을 받은 바이트 그대로 보낸다 (#1277)
                headers=httpx.Headers(headers, encoding="latin-1"),
                content=body,
            )
            answer = await client.send(outbound, stream=True)
        except (httpx.HTTPError, httpx.InvalidURL, UnicodeError) as err:
            # 뒤의 둘은 httpx 가 해석하지 못한 URL 이다 — upstream 주소 (기동이 먼저 거절한다,
            # #1249) 나 응답의 ``location`` (깨진 punycode 는 UnicodeError)
            log.warning(
                "provider upstream unreachable",
                agent=verdict.agent or "",
                resource=upstream.resource.value,
                target=upstream.target,
                error_code="NET_001",
                **failure_fields(err),
            )
            return _error(refusal(502, ErrorCode.NET_001, "provider unreachable"))
        if answer.status_code != RATE_LIMITED:
            break
        pool.cool(index, _cooldown_s(answer.headers))
        following = pool.pick(excluding=index) if attempt == 0 and resendable else None
        if following is None:
            break
        await answer.aclose()
        log.warning(
            "provider key rate limited, retrying with the next key",
            agent=verdict.agent or "",
            resource=upstream.resource.value,
            target=upstream.target,
            key_id=_key_id(pool.keys[index]),
            next_key_id=_key_id(pool.keys[following]),
        )
        index = following
    returned = {
        name: redact_header(value, upstream.api_keys)
        # httpx 는 값을 UTF-8 로 풀기도 한다 — 받은 바이트 그대로 돌려주게 latin-1 로 읽는다 (#1281)
        for name, value in httpx.Headers(answer.headers.raw, encoding="latin-1").items()
        if _returned(name)
    }
    if answer.is_success:
        # 2xx 는 원문 그대로 흘린다 — 버퍼링하면 모델 스트리밍이 깨진다. 성공 본문에 요청을
        # 되비추는 upstream 은 위협 모델 밖으로 둔다 (#390)
        return UpstreamStream(
            answer,
            headers=returned,
            upstream={
                "agent": verdict.agent or "",
                "resource": upstream.resource.value,
                "target": upstream.target,
            },
        )
    try:
        error = await error_body(answer, upstream.api_keys)
    finally:
        await answer.aclose()
    return JSONResponse(
        status_code=answer.status_code,
        content=error,
        headers={k: v for k, v in returned.items() if k.lower() not in _BODY_HEADERS},
    )


async def _pinned_base(base_url: str, resolver: Resolver, headers: dict[str, str]) -> str | None:
    """요청을 보낼 base URL — 평문이면 **사설로 풀린 주소**로 고정한다. 사설 주소가 없으면 None,
    해석 실패 (OSError · TimeoutError) 는 올린다.

    기동 검증은 이름이 사설 목록에 있는지만 본다. 그 이름이 공인 주소로 풀리면 키가 평문으로
    나간다 — 보낼 때마다 풀어 사설 주소일 때만 그 주소로 붙는다 (#305 리뷰). https 는 그대로.
    사설 목적지 규칙은 평문 http upstream 에만 적용된다 — 운영자가 설정에 적은 https upstream 은
    주소 검사를 하지 않는 의도된 예외다 (키는 TLS 로만 나간다).
    """
    parts = urlsplit(base_url)
    if parts.scheme == "http":
        parts = with_ascii_host(parts)
    if parts.scheme != "http" or not parts.hostname:
        return base_url.rstrip("/")
    port = parts.port or 80
    addresses = await asyncio.wait_for(resolver(parts.hostname, port), RESOLVE_TIMEOUT_S)
    private = [address for address in addresses if not is_public(address)]
    if not private:
        return None
    headers["host"] = parts.netloc
    host = f"[{private[0]}]" if ":" in private[0] else private[0]
    return urlunsplit(("http", f"{host}:{port}", parts.path.rstrip("/"), "", ""))


def _refusal(verdict: Any, upstream: Upstream, mode: EgressMode) -> Response | None:
    fields = {
        "agent": verdict.agent or "",
        "resource": upstream.resource.value,
        "target": upstream.target,
        "decision": verdict.decision,
        "decision_source": verdict.source.value,
        "decided_by": verdict.decided_by,
    }
    if verdict.allowed:
        log.debug("provider call allowed", **fields)
        return None
    if verdict.source is DecisionSource.UNREACHABLE:
        log.warning("provider call undecidable", error_code="ACC_002", **fields)
        return _error(refusal(503, ErrorCode.ACC_002, "access registry unreachable"))
    if verdict.agent is None or verdict.decided_by == UNKNOWN_IDENTITY:
        log.warning("provider call identity refused", **fields)
        return _error(refusal(401, ErrorCode.ACC_001, "agent identity refused"))
    if mode is EgressMode.RECORD:
        log.warning("provider call denied but recorded only", **fields)
        return None
    log.info("provider call denied", error_code="ACC_001", **fields)
    return _error(refusal(403, ErrorCode.ACC_001, "provider denied for this agent"))


def _returned(name: str) -> bool:
    lowered = name.lower()
    return lowered in RETURNED_HEADERS or lowered.startswith(RETURNED_HEADER_PREFIXES)


def _forgetful_jar() -> CookieJar:
    """아무 쿠키도 받지 않는 jar — 저장이 없으니 다음 요청에 실을 것도 없다."""
    return CookieJar(policy=DefaultCookiePolicy(allowed_domains=[]))


def _key_value(upstream: Upstream, key: str) -> str:
    """upstream 으로 보내는 자격 헤더 값 — 스킴이 있으면 ``Bearer <key>`` 모양으로."""
    if not upstream.key_scheme:
        return key
    return f"{upstream.key_scheme} {key}"


def _key_id(key: str) -> str:
    # 로그에서 키를 가리키는 이름 — 원문이 아니라 해시 앞 8자 (05 Secrets)
    return hashlib.sha256(key.encode()).hexdigest()[:8]


def _cooldown_s(headers: httpx.Headers) -> float:
    """429 를 받은 키를 쉬게 할 시간 — ``retry-after-ms`` · ``retry-after`` (초), 없으면 기본값.

    HTTP 날짜 형태는 단조 시계와 맞출 수 없어 기본값으로 본다.
    """
    for name, scale in (("retry-after-ms", 1000.0), ("retry-after", 1.0)):
        try:
            seconds = float(headers.get(name, "")) / scale
        except ValueError:
            continue
        if math.isfinite(seconds) and seconds >= 0:
            return min(seconds, MAX_KEY_COOLDOWN_S)
    return DEFAULT_KEY_COOLDOWN_S


def _credential(request: Request, *, bearer_only: bool = False) -> str:
    key = "" if bearer_only else request.headers.get("x-api-key", "").strip()
    if not key:
        scheme, _, token = request.headers.get("authorization", "").partition(" ")
        key = token.strip() if scheme.lower() == "bearer" else ""
    # 레지스트리가 400 으로 거절할 길이 — 자격 없음과 같이 묻지 않는다 (라우팅 전 검사도 이것, #775)
    return key if len(key) <= MAX_CREDENTIAL_CHARS else ""


def _require_credential(request: Request) -> None:
    # 원격 MCP 종단은 Bearer 만 받는다 (`mcp.py` `_bearer`) — 같은 규칙을 경로별로 적용한다
    on_mcp = request.url.path == MCP_PREFIX or request.url.path.startswith(f"{MCP_PREFIX}/")
    if not _credential(request, bearer_only=on_mcp):
        raise AaestroError(
            category=ErrorCategory.FORBIDDEN, code="ACC_001", message="agent identity required"
        )


def _unauthenticated(err: AaestroError) -> Response:
    # 같은 앱의 다른 무자격 거절과 같은 모양이다
    return _error((401, err))


def _error(refused: Refusal) -> JSONResponse:
    status, err = refused
    # 헤더는 권한 판정의 거절에만 — 401 · 404 · 502 에도 실으면 어댑터가 회수로 읽는다 (#1201)
    decided = (status, err.code) in _DECISION_REFUSALS
    return JSONResponse(
        status_code=status,
        content=refusal_body(err),
        headers={EGRESS_ERROR_CODE_HEADER: err.code} if decided else None,
    )


ANTHROPIC_ENDPOINTS = frozenset(
    {
        ("POST", "v1/messages"),
        ("POST", "v1/messages/count_tokens"),
        ("GET", "v1/models"),
    }
)
"""에이전트가 모델을 쓰는 데 필요한 Anthropic API — 메시지 생성, 토큰 세기, 모델 목록."""

ANTHROPIC_REQUEST_HEADERS = COMMON_REQUEST_HEADERS | {"anthropic-version", "anthropic-beta"}
"""Anthropic API 가 요청 해석에 쓰는 헤더 — SDK 의 ``x-stainless-*`` 는 통계라 보내지 않는다."""


OPENAI_COMPAT_ENDPOINTS = frozenset({("POST", "v1/chat/completions")})
"""OpenAI 호환 provider 에 여는 경로 — 어댑터(agentd/providers/openai_compat.py)가 부르는 하나뿐.

같은 키로 닿는 나머지 API(파일·fine-tuning·배치 등)는 상태를 바꾸거나 비용을 낸다."""

OPENAI_COMPAT_KEY_HEADER = "authorization"
OPENAI_COMPAT_KEY_SCHEME = "Bearer"
"""OpenAI 호환 API 의 자격 자리 — ``Authorization: Bearer <key>``.

에이전트가 보낸 ``authorization`` 은 신원이라 ``_IDENTITY_HEADERS`` 가 먼저 뗀다. 같은 헤더에
진짜 키를 새로 싣는 것이다."""


DECISION_ENDPOINTS: Mapping[str, frozenset[tuple[str, str]]] = {
    jev.KIND: frozenset({("POST", jev.SYSTEMONE_PATH.lstrip("/"))}),
}
"""결정 provider kind → 여는 경로 — 어댑터가 부르는 것뿐 (#595). 어댑터 레지스트리의 kind 마다
한 줄이어야 한다 (테스트가 대조한다)."""


__all__ = [
    "DECISION_ENDPOINTS",
    "ANTHROPIC_ENDPOINTS",
    "ANTHROPIC_REQUEST_HEADERS",
    "COMMON_REQUEST_HEADERS",
    "DEFAULT_KEY_COOLDOWN_S",
    "EGRESS_ERROR_CODE_HEADER",
    "KeyPool",
    "OPENAI_COMPAT_ENDPOINTS",
    "OPENAI_COMPAT_KEY_HEADER",
    "OPENAI_COMPAT_KEY_SCHEME",
    "RETURNED_HEADERS",
    "RETURNED_HEADER_PREFIXES",
    "Upstream",
    "create_provider_app",
]
