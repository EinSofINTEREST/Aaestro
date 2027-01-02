"""The enforcement point's side of the registry — cache, invalidation, and outages.

강제 지점(Memory Service, 이그레스 프록시, A2A 피호출자)이 레지스트리에 판정을 묻는 클라이언트.
01 Access Control 의 캐시 규칙을 여기 한 곳에 둔다 — 강제 지점마다 따로 짜면 장애 시 동작이 갈린다:

1. **캐시 + 변경 알림**: 판정은 캐시하고, 변경 알림(긴 폴링)이 새 버전을 알리면 전부 버린다.
   알림이 끊겼지만 레지스트리에 닿는 동안에는 ``recheck_s`` 가 지난 판정을 다시 묻는다
2. **레지스트리에 닿지 않으면**: 캐시에 없는 판정은 거부. 캐시된 판정은 알림이 끊겨도 그대로 쓴다.
   "닿지 않음" 은 전송 실패·시간 초과·5xx 와 형태가 틀린 200 이다 — 레지스트리가 **거절**하면(4xx)
   캐시도 버리고 거부한다. 강제 지점 토큰이 틀린 설정을 장애로 보고 옛 허용을 계속 쓰면 안 된다.
   그중 401 · 403 (자격 거절) 만 ``aaestro_access_registry_rejections_total`` 로 센다
3. **만료는 자기 시계로**: 판정의 ``valid_until`` 이 지나면 캐시를 쓰지 않는다 — 부여의 만료는
   레지스트리 없이도 알 수 있으므로 장애 중에도 지킨다
"""

from __future__ import annotations

import asyncio
import hashlib
import math
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Final

import httpx
import structlog

from aaestro.access.model import AskStatus, Mode, ResourceKind
from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode

if TYPE_CHECKING:
    from aaestro.observability.metrics import Metrics

log = structlog.get_logger(__name__)

ACCESS_URL_ENV = "AAESTRO_ACCESS_URL"
ENFORCER_TOKEN_ENV = "AAESTRO_ACCESS_ENFORCER_TOKEN"  # noqa: S105 — 키 이름이지 값이 아니다

RECHECK_S = 2.0
"""알림이 끊겼을 때 캐시한 판정을 다시 묻는 주기 (01 Access Control — 결정 D5)."""
REQUEST_TIMEOUT_S = 2.0
FEED_WAIT_S = 25.0
"""변경 알림 긴 폴링 한 번의 대기 — 레지스트리 상한(30초)보다 짧게."""
PENDING_WAIT_S = 25.0
"""보류 대기 (#1072) 한 번의 긴 폴링 — 레지스트리 상한 (30초) 보다 짧게."""
MAX_CACHED_RUNS = 1024
"""run 참여 캐시의 상한 (LRU) — run id 는 요청 헤더가 고르므로 상한 없이는 요청 수만큼 자란다
(#610). 값은 다른 기억 상한 (``REMEMBERED_RESULTS`` · ``REMEMBERED_ANSWERS``) 과 같다."""
MAX_CACHED_DECISIONS = 1024
"""판정 캐시의 상한 (LRU) — 키가 자격 · 대상 · 티켓이라 호출자가 고르는 값으로 자란다 (#698)."""
MAX_CACHED_IDENTITIES = 1024
"""신원 캐시의 상한 (LRU) — 키가 요청이 내미는 자격의 해시다 (#698)."""


class DecisionSource(StrEnum):
    FRESH = "fresh"
    CACHE = "cache"
    UNREACHABLE = "unreachable"


@dataclass(frozen=True)
class Verdict:
    """What the enforcement point acts on."""

    agent: str | None
    allowed: bool
    decided_by: str
    source: DecisionSource
    rejected: bool = False
    """레지스트리가 요청 자체를 거절했다 (401 등 — 설정 · 인증 문제).
    ``source`` 는 도달 불가와 같은 ``UNREACHABLE`` 이지만 운영자 조치가 다르다.
    A2A 표 확인 (``verify_ticket``) 만 채운다. 401 · 403 (자격 거절) 에만 켜진다 — 그 밖의 4xx 는
    호출자가 고른 입력이 낳을 수 있어 판정 불가로 둔다."""
    asked: bool = False
    """허용된 대상이지만 레지스트리가 사람의 승인을 요구했다 (``ask``, #1071).

    ``allowed`` 는 거짓이다 — 보류가 생기기 전까지 강제 지점은 거부와 같이 다루고,
    로그의 ``decision`` 으로만 가른다."""

    @property
    def decision(self) -> str:
        """로그 · 메트릭의 ``decision`` 값 — ``allow`` · ``ask`` · ``deny``."""
        if self.allowed:
            return "allow"
        return "ask" if self.asked else "deny"


@dataclass(frozen=True)
class AskOutcome:
    """How a held call ended (#1073)."""

    status: AskStatus
    reason: str | None = None
    """운영자가 결정에 적은 사유 — 없으면 None."""
    decided: bool = True
    """레지스트리가 결말을 알렸다. 거짓이면 닿지 않음 · 형태 오류 · 마감 뒤 미결로 거부한 것이다
    (fail closed) — 강제 지점이 운영자 반려와 다른 문구로 알린다."""


_UNDECIDED: Final = AskOutcome(AskStatus.DENIED, decided=False)


@dataclass(frozen=True)
class _Cached:
    value: Any
    version: int
    fetched_at: float
    valid_until: float | None


class _UnreachableError(Exception):
    """레지스트리가 답하지 않았다 — 원인은 로그로, 판정은 캐시 규칙으로."""


class _RejectedError(Exception):
    """레지스트리가 강제 지점의 자격을 거절했다 (401 · 403) — 설정 문제다. 캐시로 버티지 않는다."""


class _RefusedError(Exception):
    """레지스트리가 요청을 거절했다 (그 밖의 4xx) — 판정은 거부, 자격 거절로 세지 않는다."""


class _MalformedAnswerError(Exception):
    """200 이지만 형태가 틀렸다 (JSON 아님 · 객체 아님 · 필드 누락 · 타입 · 비유한 수)."""


_CREDENTIAL_REFUSED = frozenset({401, 403})


def _classify(err: Exception) -> type[Exception]:
    if isinstance(err, _MalformedAnswerError):
        return _MalformedAnswerError
    if isinstance(err, httpx.TransportError):
        return _UnreachableError
    if isinstance(err, httpx.HTTPStatusError):
        code = err.response.status_code
        if code >= 500:
            return _UnreachableError
        return _RejectedError if code in _CREDENTIAL_REFUSED else _RefusedError
    return _RefusedError


def _need(body: dict[str, Any], key: str) -> Any:
    if key not in body:
        raise _MalformedAnswerError(key)
    return body[key]


def _json(response: httpx.Response) -> dict[str, Any]:
    try:
        found = response.json()
    except ValueError as err:
        raise _MalformedAnswerError("not json") from err
    if not isinstance(found, dict):
        raise _MalformedAnswerError("not an object")
    return found


def _finite(value: Any) -> float:
    # json.loads 는 NaN · Infinity · 1e400 · 아주 큰 정수를 받는다 — 만료가 안 오거나 변환이 터진다
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise _MalformedAnswerError("number")
    try:
        number = float(value)
    except OverflowError as err:
        raise _MalformedAnswerError("number") from err
    if not math.isfinite(number):
        raise _MalformedAnswerError("number")
    return number


def _version(body: dict[str, Any]) -> int:
    version = _need(body, "version")
    if isinstance(version, int) and not isinstance(version, bool):
        if abs(version) >= 2**63:  # 정수는 float 로 바꾸지 않는다 — 상한만 본다
            raise _MalformedAnswerError("version")
        return version
    number = _finite(version)
    if number != int(number):
        raise _MalformedAnswerError("version")
    return int(number)


def _agent(body: dict[str, Any]) -> str | None:
    agent = _need(body, "agent")
    if not (agent is None or isinstance(agent, str)):
        raise _MalformedAnswerError("agent")
    return agent


DEPLOYMENT_UNREPORTED: Final = "\x00unreported"
"""응답에 ``deployment_id`` 키 자체가 없다 (옛 레지스트리) — 키는 있는데 null 인 것과 다르다."""


def _deployment(body: dict[str, Any]) -> str | None:
    # 키가 없는 것 (옛 레지스트리 — 호환 경로) 과 null (배포를 모른다 — 거절) 을 가른다
    if "deployment_id" not in body:
        return DEPLOYMENT_UNREPORTED
    deployment = body["deployment_id"]
    if not (deployment is None or isinstance(deployment, str)):
        raise _MalformedAnswerError("deployment_id")
    return deployment


def _sidecars(body: dict[str, Any]) -> dict[str, str] | None:
    """서버 → 사이드카 호스트 (#889) — 키가 없으면 (옛 레지스트리) None, 모양이 틀리면 거절."""
    if "sidecars" not in body:
        return None
    hosts = body["sidecars"]
    if not isinstance(hosts, dict) or not all(
        isinstance(k, str) and isinstance(v, str) and v for k, v in hosts.items()
    ):
        raise _MalformedAnswerError("sidecars")
    return hosts


def _answer(body: dict[str, Any]) -> tuple[tuple[Any, bool, str, bool], int, float | None]:
    """결정 응답의 형태를 확인한다 — 어긋나면 ``_MalformedAnswerError``.

    ``allow`` 만 허용이다 — ``ask`` 와 모르는 값은 허용으로 읽히지 않는다 (fail closed)."""
    decided_by = _need(body, "decided_by")
    if not isinstance(decided_by, str):
        raise _MalformedAnswerError("decided_by")
    until = body.get("valid_until")
    valid_until = None if until is None else _finite(until)
    decision = _need(body, "decision")
    answer = (_agent(body), decision == "allow", decided_by, decision == "ask")
    return answer, _version(body), valid_until


@dataclass
class AccessClient:
    """Ask the registry, cache the answers, and drop them when the registry says so.

    Attributes:
        base_url: control plane 주소.
        enforcer_token: 강제 지점 자격 — 운영자 토큰과 다르다. 피호출자 에이전트의 A2A 서버에서는
            그 에이전트 **자신의 신원**이다 (강제 지점 토큰을 에이전트 컨테이너에 넣지 않는다).
        component: 계측 라벨 (``memory`` / ``egress`` / ``a2a``).
        clock: epoch 초 — ``valid_until`` 과 같은 시계. 테스트는 주입한다.
    """

    base_url: str
    enforcer_token: str
    component: str
    http: httpx.AsyncClient | None = None
    # 보류 대기의 긴 폴링 전용 — 판정과 같은 풀이면 보류가 많을 때
    # 캐시에 없는 판정이 풀 대기 끝에 ACC_002 가 된다. 없고 ``http`` 를 주입했으면 그것을 쓴다
    wait_http: httpx.AsyncClient | None = None
    clock: Callable[[], float] = time.time
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
    metrics: Metrics | None = None
    recheck_s: float = RECHECK_S
    feed_wait_s: float = FEED_WAIT_S
    _version: int = field(default=-1, init=False)
    _feed_alive: bool = field(default=False, init=False)
    _http_injected: bool = field(default=False, init=False)
    # 허용 · 거부를 따로 쥔다 — 호출자가 고르는 키로 거부가 범람해도 허용 캐시는 밀리지 않는다
    # (01 Access Control 2 — 이미 허용된 판정은 장애 중에도 그대로 쓴다). 각자 LRU 상한이 있다
    _identities: dict[str, _Cached] = field(default_factory=dict, init=False)
    _identities_denied: dict[str, _Cached] = field(default_factory=dict, init=False)
    _decisions: dict[tuple[str, str, str, str], _Cached] = field(default_factory=dict, init=False)
    _decisions_denied: dict[tuple[str, str, str, str], _Cached] = field(
        default_factory=dict, init=False
    )
    _runs: dict[tuple[str, str], _Cached] = field(default_factory=dict, init=False)
    _runs_denied: dict[tuple[str, str], _Cached] = field(default_factory=dict, init=False)
    _caller_runs: dict[tuple[str, str, str], _Cached] = field(default_factory=dict, init=False)
    _caller_runs_denied: dict[tuple[str, str, str], _Cached] = field(
        default_factory=dict, init=False
    )

    def __post_init__(self) -> None:
        # 생성 시점에 기록한다 — ``_client()`` 가 나중에 채운 ``http`` 와 가른다
        self._http_injected = self.http is not None
        # 시계열을 0 으로 먼저 노출한다 — 첫 거절이 첫 샘플이면 increase() 가 그것을 놓친다
        # (AccessRegistryRejected). component 는 기동 때 코드가 정한 고정 값이다
        if self.metrics is not None:
            self.metrics.counter("aaestro_access_registry_rejections_total").labels(
                component=self.component
            )

    # --- 판정 ---------------------------------------------------------------

    async def identify(self, credential: str) -> tuple[str | None, DecisionSource]:
        """The agent behind a credential — ``None`` if unknown, revoked, or undecidable."""
        agent, _, source = await self.identify_deployment(credential)
        return agent, source

    async def identify_deployment(
        self, credential: str
    ) -> tuple[str | None, str | None, DecisionSource]:
        """The agent and the deployment behind a credential (#476).

        응답에 ``deployment_id`` 키가 없으면 (옛 레지스트리) ``DEPLOYMENT_UNREPORTED`` 이고,
        키가 null 이면 ``None`` 이다 — 사이드카 주소처럼 배포 id 가 필요한 쪽은 ``None`` 을
        거절하고 ``DEPLOYMENT_UNREPORTED`` 만 옛 이름으로 보낸다.
        """
        agent, deployment, _, source = await self.identify_placement(credential)
        return agent, deployment, source

    async def identify_placement(
        self, credential: str
    ) -> tuple[str | None, str | None, dict[str, str] | None, DecisionSource]:
        """`identify_deployment` plus the sidecar hosts of that deployment's agent (#889).

        세 번째 값은 서버 → 사이드카 호스트다 — 응답에 ``sidecars`` 키가 없으면 (옛 레지스트리)
        None 이고, 호출자는 옛 이름 계산으로 간다.
        """
        key = _hash(credential)

        async def fetch() -> tuple[Any, int, float | None]:
            body = await self._post("/v1/access/identities", {"credential": credential})
            return (_agent(body), _deployment(body), _sidecars(body)), _version(body), None

        found, source = await self._cached(
            (self._identities, self._identities_denied),
            key,
            fetch,
            limit=MAX_CACHED_IDENTITIES,
            allowed=lambda value: value[0] is not None,
        )
        agent, deployment, sidecars = found if found is not None else (None, None, None)
        return agent, deployment, sidecars, source

    async def decide(
        self, credential: str, kind: ResourceKind, target: str, mode: Mode | None = None
    ) -> Verdict:
        key = (_hash(credential), kind.value, target, mode.value if mode else "")

        async def fetch() -> tuple[Any, int, float | None]:
            body = await self._post(
                "/v1/access/decisions",
                {
                    "credential": credential,
                    "kind": kind.value,
                    "target": target,
                    **({"mode": mode.value} if mode else {}),
                },
            )
            return _answer(body)

        answer, source = await self._cached(
            (self._decisions, self._decisions_denied),
            key,
            fetch,
            limit=MAX_CACHED_DECISIONS,
            allowed=lambda value: value[1],
        )
        if answer is None:
            verdict = Verdict(None, False, "unreachable", source)
        else:
            verdict = Verdict(answer[0], answer[1], answer[2], source, asked=answer[3])
        self._count(kind, verdict)
        if source is DecisionSource.UNREACHABLE:
            log.warning(
                "access decision unavailable",
                resource=kind.value,
                target=target,
                decision="deny",
                decision_source=source.value,
            )
        return verdict

    async def run_participation(
        self, credential: str, run_id: str
    ) -> tuple[bool, dict[str, str], dict[str, tuple[str, str]], DecisionSource]:
        """Whether the credential's identity is a node of a run, and that run's run-scope spaces.

        run space 후보를 고르는 조회다 (#609) — 권한은 space 마다 ``decide`` 가 정한다.
        캐시 · 무효화 · 장애 시 동작은 판정과 같다: 레지스트리에 닿지 않고 캐시도 없으면
        참여자가 아니다 (후보 없음). 세 번째 값은 fork 가 이어받은 run space — 노출 별칭 →
        (원본 run, 원본 별칭) (#365). ``inherited`` 가 없는 옛 레지스트리의 답은 빈 값이다.
        """

        async def fetch() -> tuple[Any, int, float | None]:
            body = await self._post("/v1/access/runs", {"credential": credential, "run_id": run_id})
            raw = _need(body, "spaces")
            if not isinstance(raw, dict):
                raise _MalformedAnswerError("spaces")
            spaces = {str(alias): str(ref) for alias, ref in raw.items()}
            found = body.get("inherited", {})
            if not isinstance(found, dict):
                raise _MalformedAnswerError("inherited")
            inherited: dict[str, tuple[str, str]] = {}
            for alias, origin in found.items():
                if not (
                    isinstance(origin, dict)
                    and isinstance(origin.get("run_id"), str)
                    and isinstance(origin.get("alias"), str)
                ):
                    raise _MalformedAnswerError("inherited")
                inherited[str(alias)] = (origin["run_id"], origin["alias"])
            return (_need(body, "node") is True, spaces, inherited), _version(body), None

        answer, source = await self._cached(
            (self._runs, self._runs_denied),
            (_hash(credential), run_id),
            fetch,
            limit=MAX_CACHED_RUNS,
            allowed=lambda value: value[0],
        )
        if answer is None:
            return False, {}, {}, source
        return answer[0], dict(answer[1]), dict(answer[2]), source

    async def caller_run_participation(
        self, ticket: str, caller: str, run_id: str
    ) -> tuple[bool, DecisionSource]:
        """Whether the caller behind an inbound ticket is a node of ``run_id`` (#765).

        피호출자가 위임 태스크의 run 으로 run space 를 써도 되는지 — bearer 는 피호출자 자신의
        신원이다. 캐시 · 무효화 · 장애 시 동작은 판정과 같다: 레지스트리에 닿지 않고 캐시도 없으면
        참여자가 아니다 (run 없이 진행한다).
        """

        async def fetch() -> tuple[Any, int, float | None]:
            body = await self._post("/v1/access/a2a/runs", {"ticket": ticket, "run_id": run_id})
            node = _need(body, "node") is True
            until = body.get("valid_until")
            # 참여는 표에 기댄다 — 표의 만료가 없는 긍정은 캐시할 수 없어 형태 오류로 본다
            if node and until is None:
                raise _MalformedAnswerError("valid_until")
            return node, _version(body), None if until is None else _finite(until)

        # 표도 키에 든다 — 같은 이름이 다른 그래프의 신원으로 받은 표에 답을 빌려주지 않게
        node, source = await self._cached(
            (self._caller_runs, self._caller_runs_denied),
            (caller, run_id, _hash(ticket)),
            fetch,
            limit=MAX_CACHED_RUNS,
            allowed=lambda value: value is True,
        )
        return node is True, source

    async def verify_ticket(self, ticket: str) -> Verdict:
        """Decide an inbound A2A call — the bearer is the callee's own identity (#281)."""

        rejected = False

        async def fetch() -> tuple[Any, int, float | None]:
            nonlocal rejected
            try:
                body = await self._post("/v1/access/a2a/verify", {"ticket": ticket})
            except _RejectedError as err:
                cause = err.__cause__
                rejected = (
                    isinstance(cause, httpx.HTTPStatusError)
                    and cause.response.status_code in _CREDENTIAL_REFUSED
                )
                raise
            return _answer(body)

        # 호출자가 표를 만료 직전까지 재사용하므로 적중이 많다 — 판정 캐시를 공유한다
        answer, source = await self._cached(
            (self._decisions, self._decisions_denied),
            ("ticket", _hash(ticket), "", ""),
            fetch,
            limit=MAX_CACHED_DECISIONS,
            allowed=lambda value: value[1],
        )
        if answer is None:
            verdict = Verdict(None, False, "unreachable", source, rejected)
        else:
            verdict = Verdict(answer[0], answer[1], answer[2], source)
        self._count(ResourceKind.A2A, verdict)
        return verdict

    # --- 보류 (#1072) ------------------------------------------------------------

    async def create_pending(
        self,
        agent: str,
        kind: ResourceKind,
        target: str,
        summary: str,
        claimed_task_id: str | None = None,
        claimed_caller: str | None = None,
    ) -> tuple[str, float, AskStatus]:
        """Record a held call and return its id, deadline and status.

        캐시하지 않는다. ``claimed_task_id`` · ``claimed_caller`` 는 agentd 의
        주장 그대로 넘긴다 (인증된 값이 아니다). 상태가 ``approved`` 면 승인 기억 (#1074) 이
        곧바로 승인한 것이다.

        Raises:
            AaestroError: NETWORK/``ACC_002`` if the registry is unreachable or refuses.
        """
        try:
            body = await self._post(
                "/v1/access/pending",
                {
                    "agent": agent,
                    "kind": kind.value,
                    "target": target,
                    "summary": summary,
                    "claimed_task_id": claimed_task_id,
                    "claimed_caller": claimed_caller,
                },
            )
            pending_id = _need(body, "pending_id")
            if not isinstance(pending_id, str):
                raise _MalformedAnswerError("pending_id")
            return pending_id, _finite(_need(body, "deadline")), AskStatus(_need(body, "status"))
        except (
            _UnreachableError,
            _RejectedError,
            _RefusedError,
            _MalformedAnswerError,
            ValueError,
        ) as err:
            raise AaestroError(
                category=ErrorCategory.NETWORK,
                code=ErrorCode.ACC_002,
                message="access registry could not hold the call",
                retryable=True,
            ) from err

    async def await_decision(self, pending_id: str) -> AskOutcome:
        """Wait for the operator's decision — 닿지 않거나 답이 틀리면 **거부** 다 (fail closed).

        결정 · 만료가 올 때까지 긴 폴링을 잇는다. 레지스트리가 마감이 지난 뒤에도 ``pending`` 이라
        답하면 (시계 차이) 기다리지 않고 거부한다. 그런 거부는 ``decided`` 가 거짓이다.
        """
        while True:
            try:
                body = await self._post(
                    "/v1/access/pending/wait",
                    {"pending_id": pending_id, "wait_s": PENDING_WAIT_S},
                    read_s=PENDING_WAIT_S + REQUEST_TIMEOUT_S,
                    client=self._waiting_client(),
                )
                status = AskStatus(_need(body, "status"))
                deadline = _finite(_need(body, "deadline"))
            except (
                _UnreachableError,
                _RejectedError,
                _RefusedError,
                _MalformedAnswerError,
                ValueError,
            ):
                return _UNDECIDED
            if status is not AskStatus.PENDING:
                reason = body.get("reason")
                return AskOutcome(status, reason if isinstance(reason, str) else None)
            if self.clock() >= deadline:
                return _UNDECIDED

    # --- 변경 알림 ------------------------------------------------------------

    async def watch(self) -> None:
        """Follow the registry's change feed until cancelled — the owner holds the task."""
        while True:
            try:
                response = await self._client().get(
                    "/v1/access/changes",
                    params={"after": max(self._version, 0), "wait_s": self.feed_wait_s},
                    headers=self._headers(),
                    timeout=self.feed_wait_s + REQUEST_TIMEOUT_S,
                )
                response.raise_for_status()
                version = _version(_json(response))
            except (httpx.HTTPError, _MalformedAnswerError) as err:
                kind = _classify(err)
                if kind in (_RejectedError, _RefusedError):
                    # 거절당한 강제 지점이 쥔 캐시는 믿을 근거가 없다
                    log.error("access change feed rejected", component=self.component, exc_info=err)
                    self._drop_cache()
                    if kind is _RejectedError:
                        self._rejected()
                else:
                    if kind is _MalformedAnswerError:
                        log.error(
                            "access registry answer malformed",
                            component=self.component,
                            exc_info=err,
                        )
                    if self._feed_alive:
                        log.warning(
                            "access change feed lost", component=self.component, exc_info=err
                        )
                    self._reachable(False)
                self._feed_alive = False
                await self.sleep(self.recheck_s)
                continue
            if not self._feed_alive:
                log.info("access change feed connected", component=self.component)
            self._feed_alive = True
            self._reachable(True)
            if version != self._version:
                # 낮아진 버전도 버린다 — 레지스트리 저장소가 바뀌었다는 뜻이다
                self._invalidate(version)

    async def aclose(self) -> None:
        # 만들지 않은 클라이언트를 닫으려고 새로 만들지 않는다
        if self.http is not None:
            await self.http.aclose()
        if self.wait_http is not None and self.wait_http is not self.http:
            await self.wait_http.aclose()

    # --- 내부 ---------------------------------------------------------------

    async def _cached(
        self,
        caches: tuple[dict[Any, _Cached], dict[Any, _Cached]],
        key: Any,
        fetch: Callable[[], Awaitable[tuple[Any, int, float | None]]],
        *,
        limit: int,
        allowed: Callable[[Any], bool],
    ) -> tuple[Any, DecisionSource]:
        """``caches`` 는 (허용, 거부) 쌍이다 — ``allowed`` 가 답을 어느 쪽에 넣을지 정한다."""
        now = self.clock()
        entry, home = None, caches[0]
        for cache in caches:
            if (entry := cache.get(key)) is not None:
                home = cache
                break
        if entry is not None and self._usable(entry, now):
            home[key] = home.pop(key)  # LRU — 최근에 쓴 것을 맨 뒤로
            return entry.value, DecisionSource.CACHE
        try:
            value, version, valid_until = await fetch()
        except (_UnreachableError, _MalformedAnswerError) as err:
            if isinstance(err, _MalformedAnswerError):
                log.error(
                    "access registry answer malformed", component=self.component, exc_info=err
                )
            self._reachable(False)
            # fetch 를 기다리는 동안 축출 · 무효화가 그 항목을 지웠으면 캐시에 없는 판정이다 —
            # 되살리지도 쓰지도 않는다 (무효화된 낡은 허용을 장애 중에 쓰면 회수가 뒤집힌다)
            if entry is not None and home.get(key) is entry and not _expired(entry, now):
                # 캐시에 있던 판정은 알림이 끊겨도 그대로 쓴다 (01 — 결정 D4)
                home[key] = home.pop(key)
                return entry.value, DecisionSource.CACHE
            return None, DecisionSource.UNREACHABLE
        except (_RejectedError, _RefusedError) as err:
            if isinstance(err, _RejectedError):
                self._rejected()
            for cache in caches:
                cache.pop(key, None)
            return None, DecisionSource.UNREACHABLE
        self._reachable(True)
        if version >= self._version:
            # 알림이 이미 더 새 버전을 알렸으면 이 답은 그 전의 것이다 — 캐시하지 않는다
            for cache in caches:
                cache.pop(key, None)
            target = caches[0] if allowed(value) else caches[1]
            target[key] = _Cached(value, version, now, valid_until)
            while len(target) > limit:
                del target[next(iter(target))]
        return value, DecisionSource.FRESH

    def _usable(self, entry: _Cached, now: float) -> bool:
        if _expired(entry, now):
            return False
        return self._feed_alive or now - entry.fetched_at < self.recheck_s

    def _invalidate(self, version: int) -> None:
        self._version = version
        self._drop_cache()

    def _drop_cache(self) -> None:
        caches = (
            self._identities,
            self._identities_denied,
            self._decisions,
            self._decisions_denied,
            self._runs,
            self._runs_denied,
            self._caller_runs,
            self._caller_runs_denied,
        )
        if not any(caches):
            return
        for cache in caches:
            cache.clear()
        if self.metrics is not None:
            self.metrics.counter("aaestro_access_cache_invalidations_total").labels(
                component=self.component
            ).inc()

    async def _post(
        self,
        path: str,
        body: dict[str, Any],
        *,
        read_s: float | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> dict[str, Any]:
        try:
            response = await (client or self._client()).post(
                path,
                json=body,
                headers=self._headers(),
                timeout=httpx.USE_CLIENT_DEFAULT if read_s is None else read_s,
            )
            response.raise_for_status()
            return _json(response)
        except (httpx.HTTPError, _MalformedAnswerError) as err:
            kind = _classify(err)
            if kind is _RejectedError:
                log.error(
                    "access registry rejected the request", component=self.component, exc_info=err
                )
            elif kind is _RefusedError:
                log.warning(
                    "access registry refused the request",
                    component=self.component,
                    status_code=getattr(getattr(err, "response", None), "status_code", None),
                )
            elif kind is _UnreachableError:
                log.warning("access registry unreachable", component=self.component, exc_info=err)
            raise kind from err

    def _client(self) -> httpx.AsyncClient:
        if self.http is None:
            self.http = httpx.AsyncClient(base_url=self.base_url, timeout=REQUEST_TIMEOUT_S)
        return self.http

    def _waiting_client(self) -> httpx.AsyncClient:
        if self.wait_http is None and self._http_injected:
            # 주입한 클라이언트의 계약 — 모든 요청이 그것을 지난다 (풀 분리는 스스로 만들 때만)
            return self._client()
        if self.wait_http is None:
            # 연결 수 상한 없음 — 보류 수는 에이전트가 붙잡힌 호출 수로 묶인다
            self.wait_http = httpx.AsyncClient(
                base_url=self.base_url,
                timeout=REQUEST_TIMEOUT_S,
                limits=httpx.Limits(max_connections=None),
            )
        return self.wait_http

    def _headers(self) -> httpx.Headers:
        return registry_headers(self.enforcer_token)

    def _reachable(self, reachable: bool) -> None:
        if self.metrics is not None:
            self.metrics.gauge("aaestro_access_registry_reachable").labels(
                component=self.component
            ).set(1 if reachable else 0)

    def _rejected(self) -> None:
        # 레지스트리는 답했다 — 자격이 거절된 설정 오류라 도달 불가 알림이 아니라 별도 신호다
        self._reachable(True)
        if self.metrics is not None:
            self.metrics.counter("aaestro_access_registry_rejections_total").labels(
                component=self.component
            ).inc()

    def _count(self, kind: ResourceKind, verdict: Verdict) -> None:
        # fresh 는 레지스트리가 센다 — 여기서도 세면 두 번이다
        if self.metrics is None or verdict.source is DecisionSource.FRESH:
            return
        self.metrics.counter("aaestro_access_decisions_total").labels(
            resource=kind.value,
            decision=verdict.decision,
            source=verdict.source.value,
        ).inc()


def _expired(entry: _Cached, now: float) -> bool:
    return entry.valid_until is not None and now >= entry.valid_until


def _hash(credential: str) -> str:
    """캐시 키에도 자격 값을 두지 않는다 — 프로세스 덤프에 남는 것을 줄인다."""
    return hashlib.sha256(credential.encode()).hexdigest()


def registry_headers(credential: str) -> httpx.Headers:
    """The headers every registry call authenticates with.

    httpx 기본은 ASCII 다 — 기동이 받아들인 latin-1 자격이 요청마다 터지지 않게 한다 (#1292).
    """
    return httpx.Headers({"Authorization": f"Bearer {credential}"}, encoding="latin-1")


def ticket_hash(ticket: str) -> str:
    """The hash the registry keys a ticket by — 레지스트리 ``credential_hash`` 와 같은 값.

    응답 전달이 확인한 표를 가리킬 때 쓴다 (#372) — 표 자체는 control plane 에 다시 보내지 않는다.
    """
    return _hash(ticket)


__all__ = [
    "ticket_hash",
    "ACCESS_URL_ENV",
    "ENFORCER_TOKEN_ENV",
    "AccessClient",
    "AskOutcome",
    "DecisionSource",
    "Verdict",
    "registry_headers",
]
