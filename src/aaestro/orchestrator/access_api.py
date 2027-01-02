"""Control plane routes for the access registry (#277).

누가 부르느냐로 인증이 갈린다 — 한 토큰으로 묶으면 강제 지점이 운영자 권한을, 권한 에이전트가
판정 조회 권한을 덤으로 갖는다:

| 호출자 | 자격 | 라우트 |
|---|---|---|
| 운영자 | control plane 토큰 | 조회 · 회수 · 물어보기 · 기록 종료 · 보류 목록 · 보류 결정 |
| 권한 에이전트 | 자기 에이전트 신원 | 부여 |
| 에이전트 (A2A) | 자기 에이전트 신원 | 호출 표 발급 · 받은 표 확인 · 변경 알림 |
| 강제 지점 | enforcer 토큰 | 판정 · 신원 · 변경 알림 · 보류 만들기 · 보류 대기 |
"""

from __future__ import annotations

import asyncio
import hmac
from dataclasses import dataclass
from typing import TYPE_CHECKING, Annotated, Any, ClassVar, Literal

import structlog
from fastapi import APIRouter, Body, FastAPI, HTTPException, Query, Request, Response, status
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, field_validator, model_validator

from aaestro.access.baselines import declared_egress_target
from aaestro.access.model import (
    MAX_CREDENTIAL_CHARS,
    MAX_TARGET_CHARS,
    Effect,
    Mode,
    PendingAsk,
    ResourceKind,
    Rule,
    mode_problem,
    target_is_valid,
)
from aaestro.artifacts.delivery import delivered_store
from aaestro.core.agent import is_delivered_value
from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.core.identifiers import identifier_problem
from aaestro.http_auth import admit_first, presented_token, require_token
from aaestro.orchestrator.bodies import DELIVER_ROUTE, parsed, then_guard
from aaestro.orchestrator.state import fit_budget
from aaestro.orchestrator.state_artifacts import STATE_ARTIFACT_SETTING, delivered_key
from aaestro.protocols.a2a.tickets import MAX_TICKET_CHARS

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from pathlib import Path

    from aaestro.access.registry import AccessRegistry
    from aaestro.access.store import Identity
    from aaestro.artifacts.delivery import DeliveredArtifactStore

log = structlog.get_logger(__name__)

MAX_WAIT_S = 30.0
"""변경 알림 긴 폴링의 상한 — 프록시·로드밸런서의 유휴 끊김보다 짧게."""

TICKET_HASH_PATTERN = r"^[0-9a-f]{64}$"
"""표 해시 (sha256 hex) — 레지스트리 ``credential_hash`` 의 모양."""


def _check_target(value: str) -> str:
    if not target_is_valid(value):
        raise ValueError("invalid target")  # 값은 싣지 않는다
    return value


_TARGET = Field(min_length=1, max_length=MAX_TARGET_CHARS)
_Target = Annotated[str, AfterValidator(_check_target)]


class _Request(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: ResourceKind
    mode: Mode | None = None
    memory_needs_mode: ClassVar[bool] = True

    @model_validator(mode="after")
    def _mode_fits_the_kind(self) -> _Request:
        problem = mode_problem(self.kind, self.mode, memory_needs_mode=self.memory_needs_mode)
        if problem is not None:
            raise ValueError(problem)
        return self


class RevocationRequest(_Request):
    memory_needs_mode: ClassVar[bool] = False  # 모드 없는 메모리 회수 = 읽기·쓰기 모두 회수

    agent: str
    target: _Target = _TARGET
    reason: str = Field(min_length=1, max_length=1000)
    expires_in_s: float | None = Field(default=None, gt=0, allow_inf_nan=False)


class GrantRequest(_Request):
    agent: str
    target: _Target = _TARGET
    ttl_s: float = Field(gt=0, allow_inf_nan=False)
    reason: str = Field(min_length=1, max_length=1000)
    requested_by: str = Field(min_length=1, max_length=200)


class TicketRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    callee: str = Field(min_length=1, max_length=200)


class VerifyRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    ticket: str = Field(min_length=1, max_length=MAX_TICKET_CHARS)


class IdentityRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    credential: str = Field(min_length=1, max_length=MAX_CREDENTIAL_CHARS)


class RunRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    credential: str = Field(min_length=1, max_length=MAX_CREDENTIAL_CHARS)
    run_id: str

    @field_validator("run_id")
    @classmethod
    def _identifier(cls, value: str) -> str:
        return _run_identifier(value)


class CallerRunRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    ticket: str = Field(min_length=1, max_length=MAX_TICKET_CHARS)
    run_id: str

    @field_validator("run_id")
    @classmethod
    def _identifier(cls, value: str) -> str:
        return _run_identifier(value)


class DeliverRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    ticket_hash: str = Field(pattern=TICKET_HASH_PATTERN)
    """피호출자가 확인한 표의 해시 — 호출자 · 그 배포는 레지스트리의 확인 기록이 정한다 (#372)."""
    run_id: str
    a2a_task_id: str
    output: dict[str, Any]

    @field_validator("run_id", "a2a_task_id")
    @classmethod
    def _identifier(cls, value: str) -> str:
        return _run_identifier(value)


def _pending_identifier(value: str) -> None:
    """경로 id — 형식이 틀리면 ``VAL_002`` (값은 싣지 않는다)."""
    problem = identifier_problem(value)
    if problem is not None:
        raise AaestroError(
            category=ErrorCategory.VALIDATION,
            code=ErrorCode.VAL_002,
            message="invalid pending id",
            details={"field": "pending_id", "reason": str(problem)},
        )


def _run_identifier(value: str) -> str:
    problem = identifier_problem(value)
    if problem is not None:
        raise ValueError(str(problem))
    return value


MAX_DECISION_REASON_CHARS = 1000
PENDING_ROUTE = "/v1/access/pending"


class PendingRequest(BaseModel):
    """강제 지점이 붙잡은 호출 (#1072).

    ``claimed_task_id`` · ``claimed_caller`` 는 agentd 의 주장이지 인증된 값이
    아니다 — 뒤의 둘은 승인 기억 (#1074) 의 열쇠일 뿐이다 (``claimed_caller`` 는 태스크를 보낸
    A2A 호출자, Control 공간이면 None — 태스크 상태의 키와 같다).
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    agent: str
    kind: ResourceKind
    target: _Target = _TARGET
    summary: str
    claimed_task_id: str | None = None
    claimed_caller: str | None = None

    @field_validator("agent", "claimed_task_id", "claimed_caller")
    @classmethod
    def _identifier(cls, value: str | None) -> str | None:
        return None if value is None else _run_identifier(value)


class PendingWaitRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    pending_id: str
    wait_s: float = Field(gt=0, le=MAX_WAIT_S, allow_inf_nan=False)

    @field_validator("pending_id")
    @classmethod
    def _identifier(cls, value: str) -> str:
        return _run_identifier(value)


class PendingDecisionRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    verdict: Literal["approve", "deny"]
    reason: str | None = Field(default=None, max_length=MAX_DECISION_REASON_CHARS)
    remember: Literal["task", "always"] | None = None
    """승인 기억 — ``task`` (#1074) 는 같은 태스크의 다음 보류를 ``access.ask_remember_s`` 동안
    바로 승인, ``always`` (#1075) 는 그 대상의 ask 지정을 해제한다."""

    @field_validator("reason")
    @classmethod
    def _printable(cls, value: str | None) -> str | None:
        # 운영자 화면 · 감사 기록의 줄을 위조하지 못하게 (control.py DecisionRequest 와 같은 규칙)
        if value is not None and any(ord(char) < 32 or ord(char) == 127 for char in value):
            raise ValueError("reason must not contain control characters")
        return value

    @model_validator(mode="after")
    def _remember_approves(self) -> PendingDecisionRequest:
        if self.remember is not None and self.verdict != "approve":
            raise ValueError("remember applies to approve only")
        return self


def pending_view(ask: PendingAsk) -> dict[str, Any]:
    return {
        "pending_id": ask.pending_id,
        "agent": ask.agent,
        "kind": ask.kind.value,
        "target": ask.target,
        "summary": ask.summary,
        "created_at": ask.created_at,
        "deadline": ask.deadline,
        "status": ask.status.value,
        "decided_by": ask.decided_by,
        "decided_at": ask.decided_at,
        "reason": ask.reason,
        "claimed_task_id": ask.claimed_task_id,
        "claimed_caller": ask.claimed_caller,
        "remember": ask.remember,
    }


class DecisionRequest(_Request):
    credential: str = Field(min_length=1, max_length=MAX_CREDENTIAL_CHARS)
    target: _Target = _TARGET


def rule_view(rule: Rule) -> dict[str, Any]:
    return {
        "rule_id": rule.rule_id,
        "agent": rule.agent,
        "kind": rule.kind.value,
        "target": rule.target,
        "mode": rule.mode.value if rule.mode else None,
        "effect": rule.effect.value,
        "decided_by": rule.decided_by,
        "requested_by": rule.requested_by,
        "reason": rule.reason,
        "created_at": rule.created_at,
        "expires_at": rule.expires_at,
        "lifted_at": rule.lifted_at,
    }


@dataclass(frozen=True)
class AccessAudiences:
    """운영자가 아닌 두 청중이 닿는 경로 — 라우팅 전 검사가 청중을 좁히는 근거 (#462).

    라우터에 등록된 라우트에서 **만들어진다** — 손으로 쓴 목록이면 라우트를 더할 때 한쪽만 바뀐다.
    """

    enforcer: frozenset[str]
    agent: frozenset[str]


def mount_access(
    app: FastAPI,
    operator: APIRouter,
    registry: AccessRegistry,
    *,
    enforcer_token: str | None,
    sidecar_hosts: Callable[[str, str], Mapping[str, str]] | None = None,
) -> AccessAudiences:
    """Attach the three audiences' routes.

    ``operator`` 는 이미 control plane 토큰이 걸린 라우터다. 권한 에이전트와 강제 지점의 라우트는
    그 토큰을 요구하지 않으므로 앱에 따로 붙인다. 세 라우터 모두 자격을 **본문을 읽기 전에**
    확인한다 (#462) — 자격이 없으면 본문이 무엇이든 같은 거절이다.

    ``sidecar_hosts`` 는 (배포 id, 에이전트) → 서버별 사이드카 호스트 — 배포 저장소의 이름 표다
    (#889). 없으면 신원 답에 ``sidecars`` 키를 싣지 않는다 (강제 지점의 옛 경로).
    """
    _mount_operator(operator, registry)

    # 에이전트 신원인지만 먼저 본다 — 표의 주인인지는 본문이 필요하므로 레지스트리가 라우트 안에서
    # 다시 판정한다
    agents = APIRouter(route_class=admit_first(then_guard(_live_agent(registry))))
    # 부여는 권한 에이전트만 — 본문을 읽기 전에 좁힌다. 작업 에이전트는 깨진 본문으로도 ACC_003 과
    # 거절 기록 (WARN · 메트릭) 을 피하지 못한다 (#462)
    stewards_only = APIRouter(route_class=admit_first(then_guard(_permission_agent(registry))))

    @agents.post("/v1/access/a2a/tickets", status_code=status.HTTP_201_CREATED)
    async def ticket(request: Request, body: Annotated[Any, Body()]) -> dict[str, Any]:
        """호출 표 — 자격은 **호출하려는 에이전트 자신의** 신원이다 (03 Enforcement)."""
        asked = parsed(body, TicketRequest)
        issued, expires_at = registry.issue_ticket(presented_token(request) or "", asked.callee)
        return {"ticket": issued, "callee": asked.callee, "expires_at": expires_at}

    @agents.post("/v1/access/a2a/verify")
    async def verify(request: Request, body: Annotated[Any, Body()]) -> dict[str, Any]:
        """받은 표 확인 — 자격은 **피호출자 자신의** 신원이다. 남의 표는 거부 판정으로 답한다."""
        asked = parsed(body, VerifyRequest)
        decision = registry.verify_ticket(presented_token(request) or "", asked.ticket)
        return {
            "agent": decision.agent or None,
            "decision": decision.outcome.value,
            "decided_by": decision.decided_by,
            "version": decision.version,
            "valid_until": decision.valid_until,
        }

    @agents.post("/v1/access/a2a/runs")
    async def caller_in_run(request: Request, body: Annotated[Any, Body()]) -> dict[str, Any]:
        """받은 표의 호출자가 그 run 의 노드인가 (#765) — 자격은 **피호출자 자신의** 신원이다.

        남의 표 · 만료된 표 · 노드가 아닌 run 도 에러가 아니라 ``node: false`` 다 — 캐시할 수 있게.
        """
        asked = parsed(body, CallerRunRequest)
        view = registry.caller_in_run(presented_token(request) or "", asked.ticket, asked.run_id)
        return {
            "agent": view.agent or None,
            "node": view.node,
            "version": view.version,
            "valid_until": view.valid_until,
        }

    @agents.post(DELIVER_ROUTE)
    async def deliver(request: Request, body: Annotated[Any, Body()]) -> dict[str, Any]:
        """피호출자의 A2A 응답에 그 호출을 허가한 연결의 ``response_budget`` 을 적용한다 (#372).

        자격은 **피호출자 자신의** 신원이다. 호출자는 이 신원이 확인한 표 (``ticket_hash``)
        의 기록이 정하고, 연결은 그 호출자 신원의 그래프에서 고른다 — 기록 · 연결이 없으면
        ``ACC_001``. ``reference`` 원문은 **호출자** 의 전달 디렉토리 (그 배포) 에만 쓴다.
        응답이 피호출자 자신이 받은 원문의 참조를 넘기면 그 원문을 호출자 디렉토리로 옮긴다 —
        받는 쪽은 자기 디렉토리만 읽는다. 예산이 없으면 그 밖에는 ``output`` 그대로다.
        """
        from aaestro.memory.recall import token_text

        asked = parsed(body, DeliverRequest)
        callee, caller, budget = registry.response_budget(
            presented_token(request) or "", asked.ticket_hash
        )
        root = registry.delivery_root
        # 배포 없는 신원은 원문 디렉토리가 없다 — reference 만 GRAPH_001, 나머지는 그대로 간다
        store = (
            None
            if root is None or not caller.deployment_id
            else delivered_store(root, caller.deployment_id, caller.agent)
        )
        origin = f"a2a.{caller.agent}"

        def key_of(data: bytes) -> str:
            return delivered_key(caller.graph, asked.run_id, origin, data)

        output, unverified = await _forwarded(asked.output, root, callee, store, key_of)
        if budget is None:
            return {"output": output}
        if budget.overflow == "reference" and store is None:
            # 원문을 둘 곳이 없다 — 원본을 조용히 보내지 않는다 (배포 검증이 먼저 막는다)
            raise AaestroError(
                category=ErrorCategory.GRAPH,
                code=ErrorCode.GRAPH_001,
                message=(
                    "reference delivery needs somewhere to keep the originals — "
                    f"set {STATE_ARTIFACT_SETTING}"
                ),
            )
        # 확인되지 않은 참조는 원시 값이다 — 글로 넘겨 치환 면제를 받지 않게 하고, 그대로면 되돌린다
        values = output | {key: token_text(output[key]) for key in unverified}
        fitted, total = await fit_budget(
            values,
            budget,
            store=store if budget.overflow == "reference" else None,
            key_of=key_of,
        )
        if fitted is not values:
            log.info(
                "a2a response delivered under budget",
                agent=callee.agent,
                a2a_caller=caller.agent,
                a2a_callee=callee.agent,
                a2a_task_id=asked.a2a_task_id,
                run_id=asked.run_id,
                graph=caller.graph,
                overflow=budget.overflow,
                within_budget=total <= budget.tokens,
            )
        return {
            "output": {
                key: output[key] if value is values[key] else value for key, value in fitted.items()
            }
        }

    @stewards_only.post("/v1/access/grants", status_code=status.HTTP_201_CREATED)
    async def grant(
        request: Request, response: Response, body: Annotated[Any, Body()]
    ) -> dict[str, Any]:
        """부여 — 자격은 **호출한 권한 에이전트 자신의** 신원이다.

        사용자 에이전트 대상은 운영자 승인을 기다리는 대기 기록이라 202 다 (#1183).
        """
        asked = parsed(body, GrantRequest)
        rule = registry.grant(
            presented_token(request) or "",
            asked.agent,
            asked.kind,
            asked.target,
            mode=asked.mode,
            ttl_s=asked.ttl_s,
            reason=asked.reason,
            requested_by=asked.requested_by,
        )
        if rule.effect is Effect.PENDING:
            response.status_code = status.HTTP_202_ACCEPTED
        return rule_view(rule)

    enforcer = APIRouter(
        route_class=admit_first(
            then_guard(require_token(enforcer_token, realm="access enforcer token"))
        )
    )

    @enforcer.post("/v1/access/decisions")
    async def decide(body: Annotated[Any, Body()]) -> dict[str, Any]:
        """판정 — 모르는 자격도 **거부 판정**으로 답한다. 강제 지점이 캐시할 수 있어야 한다."""
        asked = parsed(body, DecisionRequest)
        try:
            identity = registry.identity_of(asked.credential)
        except AaestroError as err:
            if err.code != ErrorCode.ACC_001:
                raise
            return {
                "agent": None,
                "decision": "deny",
                "decided_by": "unknown-identity",
                "version": registry.version(),
                "valid_until": None,
            }
        decision = registry.decide(
            identity.agent, asked.kind, asked.target, asked.mode, identity=identity
        )
        return {
            "agent": decision.agent,
            "decision": decision.outcome.value,
            "decided_by": decision.decided_by,
            "version": decision.version,
            "valid_until": decision.valid_until,
        }

    @enforcer.post("/v1/access/runs")
    async def run_participation(body: Annotated[Any, Body()]) -> dict[str, Any]:
        """자격 + run → 그 run 의 노드인가, 그 run 스냅샷의 run scope 별칭 (#609).

        Memory Service 가 run space 후보를 조립한다 — 권한은 space 마다 판정이 정한다. 모르는 자격 ·
        참여자가 아닌 run 도 에러가 아니라 빈 답이다 — 판정과 같은 이유로 캐시할 수 있어야 한다.
        """
        asked = parsed(body, RunRequest)
        try:
            view = registry.run_participation(asked.credential, asked.run_id)
        except AaestroError as err:
            if err.code != ErrorCode.ACC_001:
                raise
            return {
                "agent": None,
                "node": False,
                "spaces": {},
                "inherited": {},
                "version": registry.version(),
            }
        return {
            "agent": view.agent,
            "node": view.node,
            "spaces": view.spaces,
            # fork 가 이어받은 run space — 노출 별칭 → 원본 (#365)
            "inherited": {
                alias: {"run_id": origin_run, "alias": origin_alias}
                for alias, (origin_run, origin_alias) in view.inherited.items()
            },
            "version": view.version,
        }

    @enforcer.post("/v1/access/identities")
    async def identify(body: Annotated[Any, Body()]) -> dict[str, Any]:
        """자격 → 에이전트와 그것을 세운 배포. 강제 지점이 대상을 해석하려면 누구인지 알아야 한다.

        모르는 자격도 에러가 아니라 ``agent: null`` 이다 — 판정과 같은 이유로 캐시할 수 있어야 한다.
        """
        asked = parsed(body, IdentityRequest)
        agent: str | None = None
        deployment_id: str | None = None
        try:
            found = registry.identity_of(asked.credential)
            agent, deployment_id = found.agent, found.deployment_id
        except AaestroError as err:
            if err.code != ErrorCode.ACC_001:
                raise
        answer: dict[str, Any] = {
            "agent": agent,
            "deployment_id": deployment_id,
            "version": registry.version(),
        }
        # 사이드카 주소는 이름 표에서 — 이름이 해시라 강제 지점이 계산하지 못한다 (#889).
        # 표가 없으면 키를 빼서 강제 지점이 배포 id 로 계산하는 옛 경로로 가게 한다
        if sidecar_hosts is not None:
            answer["sidecars"] = (
                dict(sidecar_hosts(deployment_id, agent))
                if agent is not None and deployment_id is not None
                else {}
            )
        return answer

    @enforcer.post(PENDING_ROUTE, status_code=status.HTTP_201_CREATED)
    async def hold(body: Annotated[Any, Body()]) -> dict[str, Any]:
        """물어보기 판정으로 붙잡은 호출을 기록한다 (#1072) — 마감은 레지스트리 설정이 정한다."""
        asked = parsed(body, PendingRequest)
        ask = registry.hold(
            asked.agent,
            asked.kind,
            asked.target,
            asked.summary,
            claimed_task_id=asked.claimed_task_id,
            claimed_caller=asked.claimed_caller,
        )
        return pending_view(ask)

    @enforcer.post(f"{PENDING_ROUTE}/wait")
    async def wait_pending(body: Annotated[Any, Body()]) -> dict[str, Any]:
        """결정 · 마감 · ``wait_s`` 중 먼저 오는 것까지 기다린다 — id 는 본문에 (경로가 고정이어야
        라우팅 전 검사가 강제 지점 토큰을 이 경로에 허락한다)."""
        asked = parsed(body, PendingWaitRequest)
        return pending_view(await registry.wait_pending(asked.pending_id, asked.wait_s))

    feed = APIRouter(route_class=admit_first(_enforcer_or_agent(registry, enforcer_token)))

    @feed.get("/v1/access/changes")
    async def changes(
        after: Annotated[int, Query(ge=0)] = 0,
        wait_s: Annotated[float, Query(ge=0, le=MAX_WAIT_S)] = MAX_WAIT_S,
    ) -> dict[str, int]:
        """변경 알림 긴 폴링 — 버전이 ``after`` 를 넘거나 ``wait_s`` 가 지나면 답한다.

        피호출자 에이전트도 받은 표의 판정을 캐시하므로 자기 신원으로 따라온다 — 알림은 버전뿐이다.
        """
        return {"version": await registry.wait_for_change(after, timeout_s=wait_s)}

    app.include_router(agents)
    app.include_router(stewards_only)
    app.include_router(enforcer)
    app.include_router(feed)
    return AccessAudiences(
        enforcer=_paths(enforcer, feed),
        agent=_paths(agents, stewards_only, feed),
    )


def _paths(*routers: APIRouter) -> frozenset[str]:
    return frozenset(route.path for router in routers for route in router.routes)  # type: ignore[attr-defined]


def _live_agent(registry: AccessRegistry) -> Callable[[Request], None]:
    """살아 있는 에이전트 신원 — 아니면 레지스트리의 ``ACC_001`` (본문이 맞을 때와 같은 거절)."""

    def check(request: Request) -> None:
        registry.identify(presented_token(request) or "")

    return check


def _permission_agent(registry: AccessRegistry) -> Callable[[Request], None]:
    """권한 에이전트 신원 — 아니면 ``ACC_001`` (모르는 자격) / ``ACC_003`` (기록되는 부여 거절)."""

    def check(request: Request) -> None:
        registry.admit_grant_caller(presented_token(request) or "")

    return check


def _enforcer_or_agent(registry: AccessRegistry, enforcer_token: str | None) -> Any:
    """강제 지점 토큰, 또는 살아 있는 에이전트 신원."""

    def check(request: Request) -> None:
        presented = presented_token(request) or ""
        if enforcer_token is None:
            return
        if hmac.compare_digest(presented.encode(), enforcer_token.encode()):
            return
        try:
            registry.identify(presented)
        except AaestroError as err:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="invalid access feed credential",
                headers={"WWW-Authenticate": "Bearer"},
            ) from err

    return check


def _egress_names(egress: tuple[str, ...]) -> dict[str, dict[str, str | None]]:
    """아무것도 덮지 않는 상한 항목 → 대신 적을 이름 (#1303).

    부여 대상은 정규화되고 상한은 적힌 그대로 비교된다 (``registry._ceiling_covers``) — 정규형이
    아닌 항목은 어떤 부여와도 맞지 않는다.
    """
    names: dict[str, str | None] = {}
    for written in egress:
        try:
            name = declared_egress_target(written)
        except ValueError:
            names[written] = None
            continue
        if name != written:
            names[written] = name
    return {"egress_connects_to": names} if names else {}


def _mount_operator(api: APIRouter, registry: AccessRegistry) -> None:
    @api.get("/v1/access/agents/{name}")
    async def agent_rules(name: str) -> dict[str, Any]:
        registry.catalog.agent(name)
        return {
            "agent": name,
            "version": registry.version(),
            "rules": [
                rule_view(rule)
                | (
                    {"approve_until": registry.approve_until(rule)}
                    if rule.effect is Effect.PENDING
                    else {}
                )
                for rule in registry.rules(name)
            ],
            # 운영자 화면이 한 번에 보는 것 — 기본 권한, 확장 상한, 최근 거부 (#283)
            "declared": [
                {"kind": kind.value, "target": target, "mode": mode.value if mode else None}
                for kind, entries in registry.declared(name).items()
                for target, mode in entries
            ],
            "ceilings": [
                {
                    "group": group,
                    **ceiling.model_dump(mode="json"),
                    **_egress_names(ceiling.egress),
                }
                for group, ceiling in registry.ceilings(name).items()
            ],
            "denials": [
                {
                    "kind": denial.kind.value,
                    "target": denial.target,
                    "mode": denial.mode.value if denial.mode else None,
                    "decided_by": denial.decided_by,
                    "at": denial.at,
                }
                for denial in registry.recent_denials(name)
            ],
        }

    @api.post("/v1/access/revocations", status_code=status.HTTP_201_CREATED)
    async def revoke(body: Annotated[Any, Body()]) -> dict[str, Any]:
        asked = parsed(body, RevocationRequest)
        rule = registry.revoke(
            asked.agent,
            asked.kind,
            asked.target,
            mode=asked.mode,
            reason=asked.reason,
            expires_in_s=asked.expires_in_s,
        )
        return rule_view(rule)

    @api.post("/v1/access/asks", status_code=status.HTTP_201_CREATED)
    async def ask(body: Annotated[Any, Body()]) -> dict[str, Any]:
        """허용된 대상을 "사람의 승인이 필요" 로 좁힌다 (#1071) — 해제는 rules 라우트."""
        asked = parsed(body, RevocationRequest)
        rule = registry.ask(
            asked.agent,
            asked.kind,
            asked.target,
            reason=asked.reason,
            expires_in_s=asked.expires_in_s,
        )
        return rule_view(rule)

    @api.get(PENDING_ROUTE)
    async def pendings() -> dict[str, Any]:
        """결정을 기다리는 호출만 — 마감이 지난 것은 먼저 만료된다 (#1072)."""
        return {"pending": [pending_view(ask) for ask in registry.pendings()]}

    @api.get("/v1/access/pending-grants")
    async def pending_grants() -> dict[str, Any]:
        """승인을 기다리는 부여 — 살아 있는 대기만, 에이전트를 넘어 오래된 순 (#1207)."""
        # UI 가 주기적으로 부른다 — 잠금 · 저장소 읽기는 루프 밖에서 (읽기뿐, 취소돼도 부작용 없음)
        grants = await asyncio.to_thread(registry.pending_grants)
        return {
            "pending_grants": [
                {**rule_view(rule), "approve_until": until} for rule, until in grants
            ]
        }

    @api.post(f"{PENDING_ROUTE}/{{pending_id}}/decisions")
    async def decide_pending(pending_id: str, body: Annotated[Any, Body()]) -> dict[str, Any]:
        """승인 · 거부 — 결정할 수 없는 상태 (이미 결정 · 만료 · 동시 결정 패배) 는 ``ACC_004``."""
        _pending_identifier(pending_id)
        asked = parsed(body, PendingDecisionRequest)
        settled = registry.decide_pending(
            pending_id,
            approve=asked.verdict == "approve",
            reason=asked.reason,
            remember=asked.remember,
        )
        return pending_view(settled)

    @api.post("/v1/access/rules/{rule_id}/approve", status_code=status.HTTP_201_CREATED)
    async def approve(rule_id: str) -> dict[str, Any]:
        """승인을 기다리는 부여를 허용으로 — 거절은 같은 기록을 끝내는 ``DELETE`` 다 (#1183)."""
        return rule_view(registry.approve(rule_id))

    @api.delete("/v1/access/rules/{rule_id}")
    async def lift(rule_id: str) -> dict[str, Any]:
        """회수를 되돌리거나 부여를 일찍 끝낸다 — 기록은 지우지 않고 종료 시각을 남긴다."""
        return rule_view(registry.lift(rule_id))


async def _forwarded(
    output: dict[str, Any],
    root: Path | None,
    callee: Identity,
    store: DeliveredArtifactStore | None,
    key_of: Callable[[bytes], str],
) -> tuple[dict[str, Any], frozenset[str]]:
    """응답이 넘기는 전달 참조를 받는 쪽 디렉토리로 옮긴다 (#372).

    피호출자 자신이 받은 원문 (자기 배포 · 자기 디렉토리) 을 가리키는 참조만 원문을 복사하고 참조를
    다시 쓴다 (같은 내용 주소 규칙) — 받는 쪽 마운트는 자기 디렉토리뿐이라 그대로면 읽지 못한다.
    원문이 없거나 다른 곳을 가리키는 참조는 모양만 같은 값이다 — 그 키를 돌려준다 (원시 값).
    """
    forwarded = {
        key: value
        for key, value in output.items()
        if is_delivered_value(value) and "artifact_ref" in value
    }
    if not forwarded:
        return output, frozenset()
    own = (
        delivered_store(root, callee.deployment_id, callee.agent)
        if root is not None and callee.deployment_id
        else None
    )
    rewritten = dict(output)
    raw: set[str] = set()
    copied: dict[str, str | None] = {}  # 원본 참조 → 복사된 참조 (없으면 None) — 한 번만 읽고 쓴다
    for key, value in forwarded.items():
        source = value["artifact_ref"]
        if source not in copied:
            data = await _own_original(own, source)
            copied[source] = (
                None if data is None or store is None else await store.put(key_of(data), data)
            )
        if copied[source] is None:
            raw.add(key)
            continue
        rewritten[key] = value | {"artifact_ref": copied[source]}
    return rewritten, frozenset(raw)


async def _own_original(own: DeliveredArtifactStore | None, ref: Any) -> bytes | None:
    """피호출자 자신의 디렉토리에 있는 원문 — 다른 스코프 · 없는 원문 · 틀린 참조는 None."""
    if own is None or not isinstance(ref, str):
        return None
    try:
        return await own.get(ref)
    except AaestroError as err:
        if err.code in (ErrorCode.NF_001, ErrorCode.VAL_002):
            return None
        raise


__all__ = ["DELIVER_ROUTE", "mount_access"]
