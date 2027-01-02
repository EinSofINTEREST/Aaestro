"""Control Plane HTTP surface for run operations.

01 은 Control Plane 의 책임으로 "run submission and result retrieval" 을
규정하지만 구현이 없었다 (🔭 Future). 이 표면이 그 최소 조각 —
**프로세스 밖에서 run 을 보고 조작하는 경로**를 연다 (#102).

조회와 drain 은 저장소만 있으면 되므로 어느 프로세스에서든 서빙할 수 있다.
Resume 은 다르다: 이어갈 state 가 구동 프로세스의 핸들에 있으므로 그 프로세스가
서빙해야 한다 — state 를 저장소에 복제하면 어느 쪽이 진실인지 모호해진다.
"""

from __future__ import annotations

import asyncio
import hmac
import inspect
import json
import re
from contextlib import asynccontextmanager
from dataclasses import asdict, replace
from typing import TYPE_CHECKING, Annotated, Any, Literal
from uuid import uuid4

import structlog
from fastapi import APIRouter, Body, FastAPI, HTTPException, Query, Request, status
from fastapi.exception_handlers import http_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, field_validator
from starlette.exceptions import HTTPException as StarletteHTTPException

from aaestro.body_limit import BodyCap
from aaestro.catalog import not_found
from aaestro.config import UserLimits
from aaestro.core.agent import (
    DIRECT_RUN_PREFIX,
    MAX_STEER_BY_CHARS,
    TaskConfig,
    TaskResult,
    steer_issuer_problem,
)
from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.core.identifiers import IdentifierProblem, identifier_problem, new_ulid
from aaestro.core.manifest import NAME_PATTERN, AgentManifest, ModelOverride
from aaestro.core.startup import startup_guard
from aaestro.core.topology import GraphTopology
from aaestro.http_auth import (
    Admission,
    AdmitBeforeRouting,
    OpenRoute,
    admit_first,
    presented_token,
    require_token,
)
from aaestro.http_errors import (
    ErrorBoundary,
    request_validation_error,
    status_for,
    unroutable_problem,
)
from aaestro.materials import Materials
from aaestro.orchestrator.accounts import (
    ACTIVE,
    DEFAULT_INVITE_TTL_S,
    INACTIVE,
    MAX_INVITE_TTL_S,
    InviteState,
    SignupOutcome,
    SqliteAccountStore,
)
from aaestro.orchestrator.bodies import body_limit, guard_body
from aaestro.orchestrator.bodies import parsed as _parsed
from aaestro.orchestrator.feedback_api import RATING_ROUTE, mount_feedback
from aaestro.orchestrator.login import (
    LOGIN_PATH,
    LOGOUT_PATH,
    MAX_PASSWORD_CHARS,
    MAX_USERNAME_CHARS,
    MIN_SIGNUP_PASSWORD_CHARS,
    SESSION_COOKIE,
    SIGNUP_PATH,
    THROTTLE_WINDOW_S,
    USERNAME_PATTERN,
    LoginOutcome,
    Logins,
    Role,
)
from aaestro.orchestrator.memory_admin import MemoryAdmin, mount_memory_admin
from aaestro.orchestrator.owners import (
    OPERATOR,
    UserScope,
    external_access,
    owned_deployments,
    require_deployment_owner,
    require_owner,
)
from aaestro.orchestrator.runstore import (
    UNFINISHED_STATUSES,
    WAITING_HUMAN,
    refuse_version_drift,
)
from aaestro.orchestrator.sessions import SessionCreator, SessionStore
from aaestro.runtime.direct import DIRECT_GRAPH
from aaestro.runtime.images import BuildRecord, image_tag
from aaestro.ui import UI_ROOT

if TYPE_CHECKING:
    from collections.abc import (
        AsyncGenerator,
        AsyncIterator,
        Awaitable,
        Callable,
        Iterable,
        Mapping,
    )
    from pathlib import Path

    from langgraph.types import StateSnapshot
    from starlette.types import Receive, Scope, Send

    from aaestro.access.registry import AccessRegistry
    from aaestro.authoring import Author
    from aaestro.catalog import Catalog, Listing
    from aaestro.core.events import TaskEvent
    from aaestro.deploy import ValidationReport
    from aaestro.orchestrator.access_api import AccessAudiences
    from aaestro.orchestrator.runs import RunService
    from aaestro.orchestrator.runstore import RunRecord, RunStore
    from aaestro.orchestrator.session_runs import SessionService
    from aaestro.runtime.deployments import DeploymentManager, DeploymentRecord
    from aaestro.runtime.direct import DirectDispatcher, DirectTask
    from aaestro.runtime.images import ImageBuilder
    from aaestro.runtime.tasks import ReplicaTask, ReplicaTasks, TaskListing

HEALTH_PATH = "/v1/health"
OPEN_ROUTES: frozenset[OpenRoute] = frozenset({("GET", HEALTH_PATH), ("GET", "/"), ("GET", "/ui")})
"""자격 없이 닿는 (메서드, 경로) — health 와 운영자 화면 (화면 자체는 데이터를 갖지 않는다)."""
ChannelRoute = tuple[frozenset[str], re.Pattern[str]]
"""채널 토큰이 닿는 라우트 하나 — 선언한 메서드와 경로 정규식 (전체 일치로 본다)."""
OPEN_PREFIXES: tuple[OpenRoute, ...] = (("GET", "/ui/"),)
"""화면의 정적 파일 — 인증은 화면이 부르는 `/v1/*` 에 있다."""
LOGIN_ROUTES: frozenset[OpenRoute] = frozenset(
    {("GET", LOGIN_PATH), ("POST", LOGIN_PATH), ("POST", LOGOUT_PATH)}
)
"""로그인을 켰을 때만 자격 없이 닿는 라우트 (#1101) — 끄면 없는 라우트와 같다."""
SIGNUP_ROUTES: frozenset[OpenRoute] = frozenset({("POST", SIGNUP_PATH)})
"""가입을 켰을 때만 자격 없이 닿는 라우트 (#1104) — 끄면 없는 라우트와 같다."""
MAX_INVITE_CODE_CHARS = 128
SIGNUP_REFUSALS: dict[SignupOutcome, tuple[ErrorCategory, ErrorCode, str]] = {
    SignupOutcome.INVALID_CODE: (
        ErrorCategory.FORBIDDEN,
        ErrorCode.LOGIN_003,
        "invalid invite code",
    ),
    SignupOutcome.NAME_TAKEN: (ErrorCategory.VALIDATION, ErrorCode.LOGIN_004, "username is taken"),
    SignupOutcome.LIMIT: (ErrorCategory.FORBIDDEN, ErrorCode.LOGIN_005, "signup limit reached"),
}
"""가입 거절의 응답 — 모르는 · 쓴 · 만료된 코드는 한 응답이다 (코드의 상태를 가르지 않는다)."""
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
BUSY_RETRY_AFTER_S = 1
"""동시 해시 상한에 걸린 로그인의 `Retry-After` — 이름별 잠금 (15분) 과 다른 일시 거절이다."""
REQUEST_HEADER = "x-aaestro-request"
"""쿠키 인증 상태 변경 · 로그인 · 로그아웃이 내야 하는 헤더 (값 `1`) — 다른 출처는 못 보낸다."""

SSE_MEDIA_TYPE = "text/event-stream"
RUN_HEADER = "x-aaestro-run"
"""direct 스트림이 본문보다 먼저 알리는 run id — steer 는 이 id 로 간다."""
TASK_HEADER = "x-aaestro-task"

CANCEL_ROUTE = "/v1/runs/{run_id}/cancel"
"""본문을 읽지 않는 라우트 — 본문 가드의 JSON 검사 (중복 키 · 중첩) 를 건너뛴다 (#750)."""
STEER_ROUTE = "/v1/runs/{run_id}/steer"
DECISIONS_ROUTE = "/v1/runs/{run_id}/decisions"
AGENT_STEER_ROUTE = "/v1/agents/{name}/steer"
STEER_REFUSALS = {STEER_ROUTE: "run steer refused", AGENT_STEER_ROUTE: "agent steer refused"}
"""라우트에 닿기 전에 거절된 steer 의 감사 줄 이름 — 경로마다."""

DEFAULT_STEERED_BY = "operator"
"""steer 본문이 ``by`` 를 생략했을 때의 감사 이름 — control plane 토큰은 사람을 가르지 않는다."""


log = structlog.get_logger(__name__)


def _guard_except_cancel(admit: Callable[[Request], Any]) -> Callable[[Request], Awaitable[None]]:
    """자격 → 본문 가드. cancel 은 본문을 읽지 않으므로 상한만 보고 내용은 보지 않는다.

    본문이 무시된다고 문서가 말하는 라우트가 중복 키 · 깊은 중첩으로 400 이 되면 취소가 가지 않는다.
    """

    async def check(request: Request) -> None:
        if getattr(request.scope.get("route"), "path", None) != CANCEL_ROUTE:
            outcome = admit(request)
            if inspect.isawaitable(outcome):
                await outcome
            try:
                await guard_body(request)
            except AaestroError as err:
                # 중복 키 · 과한 중첩 — 라우트에 닿기 전의 steer 거절도 감사 줄을 남긴다
                _audit_early_steer_refusal(request, err)
                raise
            return
        outcome = admit(request)
        if inspect.isawaitable(outcome):
            await outcome
        await request.body()

    return check


def _audit_early_steer_refusal(request: Request, problem: AaestroError) -> None:
    """라우트 본문에 닿기 전에 거절된 steer 의 감사 줄 — 사유 종류만 싣는다.

    경로 ``run_id`` 는 기록으로 확인되지 않은 호출자 문자열이라 싣지 않는다 (`_on_bad_body` 와
    같다). 받은 본문 · 키도 싣지 않는다 (02 Steering 7).
    """
    event = STEER_REFUSALS.get(getattr(request.scope.get("route"), "path", None) or "")
    if event is None:
        return
    log.warning(event, error_code=str(problem.code), reason=problem.message, **_requesters(request))


def _requesters(request: Request) -> dict[str, str]:
    """run 라우트 감사 줄의 ``requested_by`` (요청 토큰) · ``submitted_by`` (run 제출 주체, #1080).

    ``submitted_by`` 는 범위 검사 (`_run_scope`) 가 읽어 둔 기록의 값이고, 기록이 없으면 (운영자가
    모르는 run) 싣지 않는다. 검사 전 (state 없음) 이거나 run 라우트가 아니면 빈 값.
    """
    route = getattr(request.scope.get("route"), "path", None)
    requested = getattr(request.state, "submitted_by", None)
    if requested is None or route not in (STEER_ROUTE, DECISIONS_ROUTE, RATING_ROUTE):
        return {}
    submitter = getattr(request.state, "run_submitted_by", None)
    owner = {"submitted_by": submitter} if submitter is not None else {}
    return {**owner, "requested_by": requested}


def unknown_run(run_id: str) -> AaestroError:
    """미지의 run — 조용히 200 을 돌려주면 호출자가 조작이 먹혔다고 오해한다."""
    return AaestroError(
        category=ErrorCategory.NOT_FOUND,
        code=ErrorCode.NF_001,
        # 경로 run_id 는 호출자 문자열이다 — 값을 싣지 않는다 (02 API Rules 3)
        message="unknown run",
    )


def not_driven_here(run_id: str, message: str) -> JSONResponse:
    """이 표면이 해 줄 수 없는 run 조작 — 200 으로 삼키지 않고 501 로 답한다.

    조용히 성공하면 운영자가 조작이 먹혔다고 믿고 손을 뗀다.
    """
    err = AaestroError(
        category=ErrorCategory.GRAPH,
        code=ErrorCode.GRAPH_001,
        message=message,
        details={"run_id": run_id},
    )
    return JSONResponse(
        status_code=status.HTTP_501_NOT_IMPLEMENTED,
        content={"error": err.payload().model_dump()},
    )


class SteerRequest(BaseModel):
    """`/v1/runs/{run_id}/steer` 본문."""

    # 오타 난 키(``nodes``)를 무시하면 지시가 엉뚱한 노드로 간다
    model_config = ConfigDict(extra="forbid")

    text: str
    by: str = DEFAULT_STEERED_BY
    """감사용 이름 — **호출자의 주장**이다. 인증된 신원이 아니다."""
    node: str | None = None
    """생략하면 지금 실행 중인 노드."""


GATE_PREVIEW_CHARS = 2000
"""게이트 조회가 필드마다 싣는 값 미리보기의 길이 — 사람이 판단할 만큼, 응답이 부풀지 않을 만큼."""

MAX_DECISION_REASON_CHARS = 1000


class DecisionRequest(BaseModel):
    """`POST /v1/runs/{run_id}/decisions` 본문 (#362)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    gate_id: str
    verdict: Literal["approve", "reject", "edit"]
    by: str
    """감사용 이름 — 호출자의 주장이다 (steer 의 `by` 와 같은 규칙)."""
    reason: str = Field(default="", max_length=MAX_DECISION_REASON_CHARS)
    state_patch: dict[str, Any] | None = None

    @field_validator("reason")
    @classmethod
    def _single_printable_line(cls, value: str) -> str:
        # 사유는 감사 기록에 실린다 — 개행 · 제어 문자로 줄을 위조하지 못하게
        if any(ord(char) < 32 or ord(char) == 127 for char in value):
            raise ValueError("reason must not contain control characters")
        return value


class RunView(BaseModel):
    """A run as the control plane reports it."""

    model_config = ConfigDict(frozen=True)

    run_id: str
    graph: str
    mode: str
    status: str
    iteration: int
    failure_streak: int
    drain_requested: bool
    updated_at: str
    deployment_id: str | None = None
    """이 run 을 띄운 배포 — 옛 기록은 None."""
    forked_from: dict[str, str] | None = None
    """분기된 run 이면 원본 ``{"run_id", "checkpoint"}`` (#365) — 아니면 None."""
    pending: dict[str, Any] | None = None
    """결정을 기다리는 run 의 게이트 (#362) — 값은 싣지 않는다. 대기 중이 아니면 None."""


def view_of(record: RunRecord) -> RunView:
    """저장 기록을 응답 표현으로."""
    return RunView(
        run_id=record.run_id,
        graph=record.graph,
        mode=record.mode,
        status=record.status,
        iteration=record.iteration,
        failure_streak=record.failure_streak,
        drain_requested=record.drain,
        updated_at=record.updated_at,
        deployment_id=record.deployment_id or None,
        forked_from=dict(record.forked_from) or None,
        pending=(
            record.gate.pending()
            if record.status == WAITING_HUMAN and record.gate is not None
            else None
        ),
    )


def create_app(
    store: RunStore,
    *,
    resume: Callable[[str], Any] | None = None,
    catalog: Catalog | None = None,
    token: str | None = None,
    author: Author | None = None,
    builder: ImageBuilder | None = None,
    deployments: DeploymentManager | None = None,
    runs: RunService | None = None,
    access: AccessRegistry | None = None,
    enforcer_token: str | None = None,
    direct: DirectDispatcher | None = None,
    channel_token: str | None = None,
    tasks: ReplicaTasks | None = None,
    logins: Logins | None = None,
    agent_base_image: str | None = None,
    sessions: SessionService | None = None,
    memory_admin: MemoryAdmin | None = None,
) -> FastAPI:
    """Build the Control Plane app.

    run 조작 표면을 만듭니다.

    Args:
        store: Where runs are recorded — 다른 프로세스가 쓴 것도 보입니다.
        resume: Resumes a halted run; 이 프로세스가 그 run 을 구동할 때만
            제공됩니다. 없으면 resume 은 501 로 거절합니다 — 조용히 성공하면
            운영자가 재개됐다고 오해합니다.
        catalog: What the repository declares (#240). 없으면 카탈로그 라우트를
            열지 않는다 — 빈 목록을 돌려주면 "선언이 없다" 로 읽힌다.
        deployments: Turns graphs into running containers (#243). 없으면 배포
            라우트를 열지 않는다. 기동 시 살아 있는 컨테이너에 다시 붙는다.
        runs: Submits and resumes runs against deployments (#244). 있으면
            ``resume`` 콜백보다 우선한다 — 이 프로세스가 구동 프로세스다.
        author: Validates and writes graphs and manifests (#242). 없으면 쓰기
            라우트를 열지 않는다 — 읽기 전용 배포가 있을 수 있다.
        access: The access registry (#277). 없으면 권한 라우트를 열지 않는다.
        direct: Sends direct tasks to deployed agents (#396). 없으면 direct 라우트를 열지 않는다.
        tasks: Lists and steers agents' running tasks across replicas (#937). 없으면 에이전트
            태스크 라우트 넷을 열지 않는다 — 운영자 토큰만 닿는다.
        enforcer_token: 강제 지점이 판정·변경 알림 라우트에 내미는 토큰 — control plane 토큰과
            따로 둔다. 강제 지점이 운영자 권한을 덤으로 갖지 않게.
        channel_token: 채널 게이트웨이의 범위 토큰 (#366) — 세션 만들기 · 인증 확인과 채널이
            만든 세션 · 제출한 run 의 라우트 (조회 · 결정 · steer · 평가) 에만 닿고, 그 밖은 자격이
            없을 때와 같은 401 이다.
        token: Bearer token every request must present (#241). None 이면 검사하지
            않는다 — 그것이 안전한지(loopback 인지)는 진입점이 판단한다.
            ``/v1/health`` 만 예외다 (02 API Rules 4 와 같은 이유).
        logins: Operator accounts for the web UI (#1101). 있으면 `/v1/login` · `/v1/logout` 을 열고
            유효한 operator 세션 쿠키를 운영자 토큰과 같게 받는다. 없으면 두 라우트는 없는 라우트다.
            가입을 켠 것이면 (#1104) `/v1/signup` 도 연다 — 가입 계정의 user 세션은 운영자
            라우트에 닿지 않는다 (자격 없는 요청과 같은 401). 예외는 자기 선언과 게시된 모듈을
            다루는 카탈로그 · authoring 라우트다 (#1108) — 남의 키는 없는 키와 같은 ``NF_001`` 이다.
        sessions: Conversation sessions driven as runs (#1164). 없으면 세션 라우트를 열지 않는다 —
            운영자 라우터에만 붙는다.
        agent_base_image: The configured agent base image (#1108) — 사용자 에이전트가 선언할 수 있는
            ``runtime.image`` 는 이것 · 자기 빌드 태그 · 미선언뿐이다.
        memory_admin: Where the memory operator relay reaches the Memory Service (#1238). 없으면
            프로세스 env (``AAESTRO_MEMORY_URL`` · ``AAESTRO_MEMORY_ADMIN_TOKEN``) 에서 읽는다 —
            라우트는 늘 운영자 라우터에 붙고, 설정이 없으면 ``CFG_001`` (503) 로 답한다.

    Returns:
        The FastAPI application.
    """

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        try:
            if runs is not None:
                # checkpointer 를 이 루프에서 연다 — 닿지 않으면 첫 run 이 아니라 기동이 실패한다
                with startup_guard(log, "checkpointer unavailable"):
                    await runs.open()
            # 재시작 뒤 Docker 가 들고 있는 컨테이너를 기록과 대조해 다시 붙는다 —
            # 서버의 이벤트 루프 안에서 해야 health 감시 태스크가 살아남는다
            if deployments is not None:
                await deployments.reattach()
            if sessions is not None:
                await sessions.open()
            yield
        finally:
            # 세션이 먼저다 — 세션의 direct 실행 · 큐 진행이 닫힌 RunService 에 제출하지 않게.
            # 세션 닫기가 실패 · 취소돼도 run 드라이버 · checkpointer 정리는 건너뛰지 않는다
            try:
                if sessions is not None:
                    await sessions.close()
            finally:
                if runs is not None:
                    await runs.close()

    # 문서 경로를 닫는다 — 무인증 호출자가 스키마(필드 · 상한)를 열거하지 못하게. UI 는 openapi 를
    # 읽지 않는다. redirect_slashes 도 닫는다 — 기본값이면 `/v1/runs/` 가 307 로 정식 경로를 알려
    # 준다 (라우트 매칭은 인증보다 먼저다, #462)
    app = FastAPI(
        title="Aaestro Control Plane",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        redirect_slashes=False,
    )
    # 읽기도 보호한다 — 카탈로그에는 env_allowlist 같은 운영 정보가 있다. 토큰은 본문을 읽기
    # 전에 본다 — `Depends` 는 본문 파싱보다 늦어 깨진 본문이 인증보다 먼저 거절된다 (#462)
    api = APIRouter(
        route_class=admit_first(
            _guard_except_cancel(
                _or_session(require_token(token, realm="control plane token"), logins)
            )
        )
    )
    # user 세션도 닿는 라우트 (#1108) — 자기 에이전트 · 그래프와 게시된 모듈. 라우팅 전 검사의
    # 허용 패턴도 이 라우터에서 뽑는다. 라우트 안에서 주체로 다시 좁힌다
    user_api = APIRouter(
        route_class=admit_first(
            _guard_except_cancel(
                _or_session(
                    require_token(token, realm="control plane token"),
                    logins,
                    user_routes=lambda _request: True,
                )
            )
        )
    )
    # 채널 게이트웨이가 닿는 라우트만 — 라우팅 전 검사의 허용 패턴도 이 라우터에서 뽑는다
    channel_api = APIRouter(
        route_class=admit_first(
            _guard_except_cancel(_or_session(_operator_or_channel(token, channel_token), logins))
        )
    )
    # 채널이 제출한 run 에 한해 채널 토큰에도 열리는 라우트 (#1080) —
    # 남의 run 은 닫힌 라우트와 같은 401
    channel_runs = APIRouter(
        route_class=admit_first(
            _guard_except_cancel(
                _run_scope(_or_session(_operator_or_channel(token, channel_token), logins), store)
            )
        )
    )
    # 채널이 만든 세션에 한해 채널 토큰에도 열리는 라우트 (#1166) —
    # 남의 세션은 닫힌 라우트와 같은 401
    channel_sessions = APIRouter(
        route_class=admit_first(
            _guard_except_cancel(
                _session_scope(
                    _or_session(_operator_or_channel(token, channel_token), logins),
                    None if sessions is None else sessions.store,
                )
            )
        )
    )
    if token is None and channel_token is not None:
        log.warning(
            "channel token is set but the control plane has no token — "
            "every caller reaches every route, so the channel scope means nothing"
        )

    @app.get(HEALTH_PATH)
    async def health() -> dict[str, str]:
        """무인증 — 살아 있는지만 답한다. 운영 정보는 싣지 않는다."""
        return {"status": "ok"}

    @channel_api.get("/v1/auth", status_code=status.HTTP_204_NO_CONTENT)
    async def check_auth() -> Response:
        """자격만 확인한다 — 다른 트래픽이 없어도 채널 게이트웨이가 401 이 토큰 탓인지 가르게."""
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @app.exception_handler(RequestValidationError)
    async def _on_bad_body(request: Request, err: RequestValidationError) -> JSONResponse:
        """본문이 JSON 도 아니거나 라우트 시그니처에 못 미치면 FastAPI 가 여기 오기 전에
        422 를 낸다 — 카탈로그·authoring 이 내는 `VAL_002` 와 같은 모양으로 맞춘다.
        UI 가 한 가지 모양만 다루게 (#242 리뷰)."""
        # bodies.parsed() 도 필수 누락을 VAL_002 로 답한다 — 한 앱 안에서 코드가 갈리지 않게
        problem = request_validation_error(err, distinguish_missing=False)
        event = STEER_REFUSALS.get(getattr(request.scope.get("route"), "path", None) or "")
        if event is not None:
            # JSON 이 아닌 steer 본문은 라우트에 닿기 전에 여기로 온다 — 감사 줄은 남긴다.
            # 그래프 · run_id · 에이전트 이름은 확인 전의 호출자 문자열이라 싣지 않는다
            log.warning(
                event,
                error_code=str(ErrorCode.VAL_002),
                reason="request body is not valid json",
                **_requesters(request),
            )
        return JSONResponse(
            status_code=status_for(problem), content={"error": problem.payload().model_dump()}
        )

    @app.exception_handler(StarletteHTTPException)
    async def _on_unroutable(request: Request, err: StarletteHTTPException) -> Response:
        """깨진 UTF-8 본문 · 틀린 메서드도 typed 모양으로 — 기본 ``{"detail"}`` 아님.

        401 은 기본 처리 그대로다 (`require_token` 의 사유 + ``WWW-Authenticate``). 라우트 부재의
        404 도 기본 처리다 — 코드 없는 404 가 "그 표면이 없다" 는 약속이다 (#462).
        """
        problem = unroutable_problem(err)
        if problem is None:
            return await http_exception_handler(request, err)
        # 상한 초과 · 깨진 UTF-8 본문만 — 405 는 steer 경로에도 scope 에 라우트가 채워지지만
        # 본문 거절이 아니라서 감사하지 않는다
        if err.status_code != status.HTTP_405_METHOD_NOT_ALLOWED:
            _audit_early_steer_refusal(request, problem)
        return JSONResponse(
            status_code=err.status_code,
            content={"error": problem.payload().model_dump()},
            headers=err.headers,
        )

    @app.exception_handler(AaestroError)
    async def _on_error(_request: Request, err: AaestroError) -> JSONResponse:
        """구조화 에러를 상태 코드로 — 매핑은 공용 규칙을 따른다 (#234).

        여기서 자체 매핑을 갖고 있던 동안 저장소 실패(`STOR_003`)가 400 으로
        나갔다 — 서버 장애를 클라이언트 잘못으로 보고한 셈이다.
        """
        return _error_response(err)

    @api.get("/v1/runs")
    async def list_runs(mode: str | None = None) -> list[dict[str, Any]]:
        """기록된 run 목록 — mode 로 좁힐 수 있습니다."""
        return [view_of(record).model_dump() for record in store.list(mode=mode)]

    @channel_runs.get("/v1/runs/{run_id}")
    async def get_run(run_id: str) -> dict[str, Any]:
        """run 하나의 상태."""
        record = store.get(run_id)
        if record is None:
            raise unknown_run(run_id)
        view = view_of(record).model_dump()
        result = runs.result_of(run_id) if runs is not None else None
        if result is not None:
            # 완주한 mission 의 최종 state — 이 프로세스가 구동한 것만 안다
            view["state"] = result.state
            view["error"] = result.error.payload().model_dump() if result.error else None
        elif runs is not None and record.status not in UNFINISHED_STATUSES:
            # 다른 프로세스가 구동했거나 재시작 전의 끝난 run — 기록 · checkpoint 로 (#1079)
            view.update(await runs.ended_result(record) or {})
        return view

    @api.post("/v1/runs/{run_id}/drain")
    async def drain_run(run_id: str) -> dict[str, Any]:
        """Ask a run to stop after its current iteration.

        **요청만 남기고 즉시 반환합니다** — 진행 중 iteration 완료를 여기서
        기다리면 HTTP timeout 과 drain timeout 이 뒤엉킵니다. 실제 정지는
        구동 프로세스가 iteration 경계에서 수행합니다.
        """
        if runs is not None:
            # 결정 대기 중인 run 은 구동 프로세스가 없어 서비스가 게이트를 닫고 멈춘다
            return view_of(await runs.drain(run_id)).model_dump()
        if not store.request_drain(run_id):
            raise unknown_run(run_id)
        record = store.get(run_id)
        if record is None:  # pragma: no cover - 방금 갱신했다
            raise unknown_run(run_id)
        return view_of(record).model_dump()

    @api.post("/v1/runs/{run_id}/resume")
    async def resume_run(run_id: str) -> dict[str, Any]:
        """Restart a halted run from its last iteration.

        재개는 **구동 프로세스만** 할 수 있습니다 — 이어갈 state 가 그 프로세스의
        핸들에 있기 때문입니다.
        """
        record = store.get(run_id)
        if record is None:
            raise unknown_run(run_id)
        if runs is not None:
            resumed = await runs.resume(run_id)
            return {**view_of(resumed).model_dump(), "status": "resumed"}
        if resume is None:
            # 조용히 성공하면 운영자가 재개됐다고 믿고 손을 뗀다
            return not_driven_here(  # type: ignore[return-value]
                run_id, "this control plane does not drive the run"
            )

        if catalog is not None:
            # RunService.resume 과 같은 대조 — 시작 버전과 다른 그래프로 잇지 않는다 (#975)
            refuse_version_drift(record, catalog.graph(record.graph))
        handle = await resume(run_id)
        return {"run_id": getattr(handle, "run_id", run_id), "status": "resumed"}

    @channel_runs.post(STEER_ROUTE, status_code=status.HTTP_202_ACCEPTED)
    async def steer_run(http: Request, run_id: str, body: Annotated[Any, Body()]) -> dict[str, Any]:
        """Queue an operator instruction for the task a run is executing right now.

        **접수만 하고 돌아옵니다** — 지시는 그 에이전트의 다음 턴 경계에서 대화에 들어가고,
        태스크가 먼저 끝나면 반영되지 않습니다 (agentd 가 WARN 으로 남깁니다).

        진행 중 태스크는 **구동 프로세스만** 압니다. 이 표면이 run 을 구동하지 않거나 대상
        에이전트의 실행기가 steer 를 지원하지 않으면 501 입니다.

        저장소에 기록이 있으면 접두사와 무관하게 그래프 run 이다 (새 제출은 ``direct-`` id 를
        거절하지만 그 전에 저장된 기록이 있을 수 있다, #763). 기록 없는 ``direct-`` id 만 direct
        태스크 표로 간다.
        """
        record = store.get(run_id)
        if record is None:
            if run_id.startswith(DIRECT_RUN_PREFIX):
                return await _steer_direct(direct, run_id, body)  # type: ignore[return-value]
            # 경로 run_id 는 기록 없는 호출자 문자열이다 — 사유만 남기고 값은 싣지 않는다
            log.warning("run steer refused", error_code=str(ErrorCode.NF_001), reason="unknown run")
            raise unknown_run(run_id)
        # 누가 낸 run 에 누가 넣었는지 (#1080) — 채널 토큰은 채널 run 에만 여기 닿는다
        owners = _requesters(http)
        request = _steer_request(body, graph=record.graph, run_id=run_id, audit=owners)
        # 레코드 조회 (`GET /v1/agents/{name}/steers/{id}`) 의 키 — control plane 은 저장하지 않는다
        steer_id = uuid4().hex
        # 거절도 남긴다 — 누가 어느 run 에 넣으려다 왜 막혔는지가 감사의 절반이다. 본문은 길이만
        audit: dict[str, Any] = {
            "graph": record.graph,
            "run_id": run_id,
            "steer_id": steer_id,
            "steered_by": request.by,
            "text_chars": len(request.text),
            **({"node_id": request.node} if request.node else {}),
            **owners,
        }
        if runs is None:
            log.warning("run steer refused", reason="control plane does not drive runs", **audit)
            return not_driven_here(  # type: ignore[return-value]
                run_id, "this control plane does not drive the run"
            )
        try:
            receipt = await runs.steer(
                run_id, request.text, by=request.by, node=request.node, steer_id=steer_id
            )
        except AaestroError as err:
            log.warning("run steer refused", error_code=str(err.code), **audit)
            raise
        if receipt is None:
            log.warning("run steer refused", reason="node runtime cannot forward a steer", **audit)
            return not_driven_here(  # type: ignore[return-value]
                run_id, "this control plane cannot forward a steer to the run"
            )
        if not receipt.supported:
            log.warning(
                "run steer refused",
                reason="executor does not support steer",
                agent=receipt.agent,
                **audit,
            )
            return not_driven_here(  # type: ignore[return-value]
                run_id, f"agent executor does not support steer: {receipt.agent}"
            )
        log.info("run steer queued", agent=receipt.agent, **audit)
        return {
            "run_id": run_id,
            "node": receipt.node_id,
            "task_id": receipt.task_id,
            "agent": receipt.agent,
            "steer_id": steer_id,
            "status": "queued",
        }

    @api.post(CANCEL_ROUTE, status_code=status.HTTP_202_ACCEPTED)
    async def cancel_run(run_id: str) -> dict[str, Any]:
        """Ask the replica running a direct task to cancel it.

        **접수만 하고 돌아옵니다** — 결과는 원래 invoke · stream 이 ``canceled`` (또는 먼저
        끝났으면 ``completed``) 로 답합니다. steer 와 같은 순서로 저장소를 먼저 봅니다: 기록 없는
        ``direct-`` id 만 진행 중 direct 태스크로 가고, 그래프 run 은 501 입니다 (drain 으로
        멈춘다).
        """
        record = store.get(run_id)
        if record is None:
            if run_id.startswith(DIRECT_RUN_PREFIX):
                return await _cancel_direct(direct, run_id)
            raise unknown_run(run_id)
        log.warning(
            "run cancel refused",
            graph=record.graph,
            run_id=run_id,
            error_code=str(ErrorCode.GRAPH_001),
            reason="graph run cancel is not supported",
        )
        return not_driven_here(  # type: ignore[return-value]
            run_id, "cancelling a graph run is not supported; drain it"
        )

    owners = None if logins is None else logins.accounts
    if catalog is not None:
        _mount_catalog(user_api, catalog, owners)
    if author is not None:
        _mount_authoring(api, user_api, author, owners, agent_base_image)
    if builder is not None:
        _mount_images(api, builder)
    if deployments is not None:
        _mount_deployments(user_api, deployments, owners)
    if runs is not None:
        _mount_runs(api, runs, channel_runs)
        if runs.feedback is not None:
            mount_feedback(api, channel_runs, runs, runs.feedback, _requesters)
    if direct is not None:
        _mount_direct(api, direct)
    if sessions is not None:
        _mount_sessions(api, channel_api, channel_sessions, sessions)
    if tasks is not None:
        _mount_agent_tasks(api, tasks)
    mount_memory_admin(api, memory_admin or MemoryAdmin.from_env())
    if logins is not None and logins.accounts is not None:
        _mount_account_admin(api, logins, logins.accounts)
        if catalog is not None:
            _mount_external_access(api, catalog, logins.accounts)
    audiences = None
    if access is not None:
        from aaestro.orchestrator.access_api import mount_access

        audiences = mount_access(
            app,
            api,
            access,
            enforcer_token=enforcer_token,
            sidecar_hosts=None if deployments is None else deployments.sidecar_hosts,
        )
    before_routing = _any_audience(
        token,
        access,
        audiences,
        enforcer_token,
        channel_token,
        _patterns(channel_api) + _patterns(channel_runs) + _patterns(channel_sessions),
    )
    user_routes = _patterns(user_api)
    app.add_middleware(BodyCap, limit=body_limit)
    if before_routing is not None:
        # 라우팅보다도 먼저 — 없는 경로 404 · 틀린 메서드 405 + `Allow` 로 라우트 표가 새지 않게.
        # 여기서는 청중을 가리고 그 청중이 닿는 경로인지만 본다. 라우트별 검사가 다시 좁힌다
        app.add_middleware(
            AdmitBeforeRouting,
            admit=_or_session(
                before_routing,
                logins,
                sets_principal=False,
                user_routes=lambda request: _routed_to(request, user_routes),
            ),
            open_routes=_open_routes(logins),
            open_prefixes=OPEN_PREFIXES,
            render_error=_error_response,
        )

    # 처리하지 못한 예외의 최상위 경계 — 마지막에 붙여 라우팅 전 검사까지 감싼다 (#874 · #980)
    app.add_middleware(
        ErrorBoundary,
        event="unhandled exception in control plane",
        message="unhandled error in control plane",
        render=_error_response,
    )
    app.include_router(api)
    app.include_router(user_api)
    app.include_router(channel_api)
    app.include_router(channel_runs)
    app.include_router(channel_sessions)
    if logins is not None:
        app.include_router(_login_router(logins))
    _mount_ui(app)
    return app


def _open_routes(logins: Logins | None) -> frozenset[OpenRoute]:
    if logins is None:
        return OPEN_ROUTES
    return OPEN_ROUTES | LOGIN_ROUTES | (SIGNUP_ROUTES if logins.signup_enabled else frozenset())


class LoginBody(BaseModel):
    """`POST /v1/login` 본문 — 비밀번호는 응답 · 로그에 싣지 않는다."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    username: str = Field(min_length=1, max_length=MAX_USERNAME_CHARS)
    password: str = Field(min_length=1, max_length=MAX_PASSWORD_CHARS)


class SignupBody(BaseModel):
    """`POST /v1/signup` 본문 — 코드 · 비밀번호는 응답 · 로그에 싣지 않는다."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    code: str = Field(min_length=1, max_length=MAX_INVITE_CODE_CHARS)
    # 고정 문법 — 위반 사유에 받은 값이 실리지 않는다
    username: str = Field(pattern=f"^{USERNAME_PATTERN.pattern}$")
    password: str = Field(min_length=MIN_SIGNUP_PASSWORD_CHARS, max_length=MAX_PASSWORD_CHARS)

    @field_validator("username")
    @classmethod
    def _routable_name(cls, value: str) -> str:
        # `.` · `..` 는 관리 라우트 경로에서 클라이언트가 접어 다른 경로가 된다
        if value in (".", ".."):
            raise ValueError("username is not a single path segment")
        return value


def _login_router(logins: Logins) -> APIRouter:
    """로그인 · 로그아웃 — 자격 없이 닿고, 상태를 바꾸는 둘은 요청 헤더와 본문 상한을 본다."""

    async def same_origin_then_guard(request: Request) -> None:
        # 로그인 CSRF — 다른 출처가 운영자 브라우저를 자기 계정으로 로그인시키지 못하게
        _reject_cross_site(request)
        await guard_body(request)

    router = APIRouter(route_class=admit_first(same_origin_then_guard))

    @router.get(LOGIN_PATH)
    async def login_status(request: Request) -> dict[str, Any]:
        # 화면이 로그인 양식을 보일지 가르는 신호 — 로그인을 끄면 이 라우트가 없다. `user` 는 이
        # 요청이 낸 쿠키의 주인뿐이다 (다시 열린 탭이 이름을 보이게). `signup` 은 가입 양식을
        # 보일지다
        signup = logins.signup_enabled
        try:
            held = await logins.session_of(request.cookies.get(SESSION_COOKIE), strict=True)
        except AaestroError:
            # 계정 저장소를 읽지 못했다 — 세션 없음이 아니라 모름이다 (화면이 종료로 읽지 않게)
            return {
                "enabled": True,
                "signup": signup,
                "user": None,
                "role": None,
                "unavailable": True,
            }
        if held is None:
            return {"enabled": True, "signup": signup, "user": None, "role": None}
        return {"enabled": True, "signup": signup, "user": held[0], "role": str(held[1])}

    @router.post(LOGIN_PATH, status_code=status.HTTP_204_NO_CONTENT)
    async def login(body: Annotated[Any, Body()]) -> Response:
        credentials = _parsed(body, LoginBody)
        result = await logins.login(credentials.username, credentials.password)
        if (limited := _limited(result.outcome)) is not None:
            return limited
        if result.session is None:
            raise AaestroError(
                category=ErrorCategory.FORBIDDEN,
                code=ErrorCode.LOGIN_001,
                message="invalid username or password",
            )
        return _with_session(result.session, logins.ttl_s)

    if logins.signup_enabled:

        @router.post(SIGNUP_PATH, status_code=status.HTTP_204_NO_CONTENT)
        async def signup(body: Annotated[Any, Body()]) -> Response:
            form = _parsed(body, SignupBody)
            result = await logins.signup(form.code, form.username, form.password)
            if (limited := _limited(result.outcome)) is not None:
                return limited
            if result.session is None:
                category, code, message = SIGNUP_REFUSALS[SignupOutcome(result.outcome)]
                raise AaestroError(category=category, code=code, message=message)
            return _with_session(result.session, logins.ttl_s)

    @router.post(LOGOUT_PATH, status_code=status.HTTP_204_NO_CONTENT)
    async def logout(request: Request) -> Response:
        logins.logout(request.cookies.get(SESSION_COOKIE))
        response = Response(status_code=status.HTTP_204_NO_CONTENT)
        response.delete_cookie(
            SESSION_COOKIE, path="/", secure=True, httponly=True, samesite="strict"
        )
        return response

    return router


def _limited(outcome: LoginOutcome | SignupOutcome) -> JSONResponse | None:
    """동시 해시 상한 · 이름별 잠금의 429 — 로그인과 가입이 같은 응답이다."""
    if outcome is LoginOutcome.BUSY:
        kind, message, wait_s = "busy", "login busy, retry shortly", BUSY_RETRY_AFTER_S
    elif outcome is LoginOutcome.THROTTLED:
        kind, message, wait_s = "throttled", "too many failed logins", THROTTLE_WINDOW_S
    else:
        return None
    err = AaestroError(
        category=ErrorCategory.RATE_LIMIT,
        code=ErrorCode.LOGIN_002,
        message=message,
        retryable=True,
        details={"kind": kind},
    )
    # 앱 핸들러는 헤더를 싣지 못하므로 raise 하지 않고 응답을 돌려준다
    response = _error_response(err)
    response.headers["Retry-After"] = str(wait_s)
    return response


def _with_session(session: str, ttl_s: int) -> Response:
    response = Response(status_code=status.HTTP_204_NO_CONTENT)
    response.set_cookie(
        SESSION_COOKIE,
        session,
        max_age=ttl_s,
        path="/",
        secure=True,
        httponly=True,
        samesite="strict",
    )
    return response


def _or_session(
    check: Admission,
    logins: Logins | None,
    *,
    sets_principal: bool = True,
    user_routes: Callable[[Request], bool] | None = None,
) -> Admission:
    """``check`` 를 지나거나, Bearer 없이 유효한 operator 세션 쿠키를 낸 요청을 운영자로 받는다.

    operator 세션은 control plane 토큰과 같은 권한이다 (#1101). user 세션 (#1104) 은 ``check`` 와
    무관하게 거절한다 — 토큰 없는 구성에서는 ``check`` 가 누구나 통과시키므로 넘기면 운영자 라우트에
    닿는다. 응답은 자격 없는 요청과 같은 401 이다. Bearer 를 냈으면 쿠키를 보지 않는다 — 틀린 토큰을
    쿠키가 덮지 않게. 받아들인 요청에는 주체 ``request.state.principal`` 을 남긴다 (#1107) —
    ``logins`` 가 없어도 감싼다 (그때 주체는 운영자뿐이다). 라우팅 전 검사
    (``sets_principal=False``) 는 enforcer · 에이전트 신원도 통과시키므로 주체를 남기지 않는다 —
    라우트별 검사가 남긴다.
    ``user_routes`` 가 참인 요청만 user 세션을 받고 주체를 그 계정 이름으로 남긴다 (#1108).
    """

    async def admit(request: Request) -> None:
        held = None
        if logins is not None and "authorization" not in request.headers:
            held = await logins.session_of(request.cookies.get(SESSION_COOKIE))
        if held is not None and held[1] is Role.OPERATOR:
            _reject_cross_site(request)
            request.state.submitted_by = "operator"
            if sets_principal:
                request.state.principal = OPERATOR
            return
        if held is not None:
            if user_routes is None or not user_routes(request):
                raise _invalid_control_token()
            _reject_cross_site(request)
            if sets_principal:
                request.state.principal = held[0]
            return
        outcome = check(request)
        if inspect.isawaitable(outcome):
            await outcome
        # 통과한 자격 (운영자 · 채널 토큰, 토큰 없는 구성) 은 모두 운영자 주체다
        if sets_principal:
            request.state.principal = OPERATOR

    return admit


INVITE_ID_PATTERN = re.compile(r"[0-9a-f]{16}")


class InviteBody(BaseModel):
    """`POST /v1/invites` 본문 — 만료까지의 초. 불리언 · 문자열은 받지 않는다."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    ttl_s: int = Field(default=DEFAULT_INVITE_TTL_S, gt=0, le=MAX_INVITE_TTL_S, strict=True)


def _unknown_account() -> AaestroError:
    return AaestroError(
        category=ErrorCategory.NOT_FOUND, code=ErrorCode.NF_001, message="unknown account"
    )


def _mount_account_admin(api: APIRouter, logins: Logins, accounts: SqliteAccountStore) -> None:
    """초대 코드 · 가입 계정 관리 (#1105) — 운영자 라우터에만 있다. 코드 원문은 발급 응답에만.

    감사 줄에는 초대 id 와 저장소에 있는 계정 이름만 싣는다 — 코드 · 해시는 싣지 않는다.
    """

    @api.post("/v1/invites", status_code=status.HTTP_201_CREATED)
    async def issue_invite(body: Annotated[Any, Body()] = None) -> dict[str, Any]:
        form = _parsed({} if body is None else body, InviteBody)
        issued = await asyncio.to_thread(accounts.issue_invite, ttl_s=form.ttl_s)
        log.info("invite issued", invite_id=issued.id, expires_at=issued.expires_at)
        return {"id": issued.id, "code": issued.code, "expires_at": issued.expires_at}

    @api.get("/v1/invites")
    async def list_invites() -> dict[str, Any]:
        return {"invites": await asyncio.to_thread(accounts.list_invites)}

    @api.post("/v1/invites/{invite_id}/revoke")
    async def revoke_invite(invite_id: str) -> dict[str, Any]:
        if not INVITE_ID_PATTERN.fullmatch(invite_id):
            # 값은 싣지 않는다 — 호출자가 고른 문자열이다
            raise AaestroError(
                category=ErrorCategory.VALIDATION,
                code=ErrorCode.VAL_002,
                message="invite id is malformed",
                details={"field": "invite_id", "reason": "malformed"},
            )
        before = await asyncio.to_thread(accounts.revoke_invite, invite_id)
        if before is None:
            raise AaestroError(
                category=ErrorCategory.NOT_FOUND, code=ErrorCode.NF_001, message="unknown invite"
            )
        if before is InviteState.USED:
            raise AaestroError(
                category=ErrorCategory.VALIDATION,
                code=ErrorCode.VAL_002,
                message="invite was already used",
                details={"field": "invite_id", "reason": "already_used"},
            )
        # 만료된 코드는 폐기 표시 없이 만료로 남는다 (멱등 — 이미 쓸 수 없다)
        now = InviteState.REVOKED if before is InviteState.UNUSED else before
        log.info("invite revoked", invite_id=invite_id, previous_state=str(before))
        return {"id": invite_id, "state": str(now)}

    @api.get("/v1/accounts")
    async def list_accounts() -> dict[str, Any]:
        return {"accounts": await asyncio.to_thread(accounts.list_accounts)}

    async def set_active(name: str, *, active: bool) -> dict[str, Any]:
        # 계정 파일의 운영자 이름도 저장소에 없으므로 NF_001 이다
        if not await logins.set_active(name, active=active):
            raise _unknown_account()
        state = ACTIVE if active else INACTIVE
        log.info("account status changed", username=name, status=state)
        return {"name": name, "status": state}

    def limits_view(name: str, overrides: dict[str, Any], operator_key: bool) -> dict[str, Any]:
        # 실제 상한은 응답에 싣는 그 조정 값에서 낸다 — 저장소를 다시 읽으면 사이의 PUT 이 섞인다
        return {
            "name": name,
            "overrides": overrides,
            "operator_key": operator_key,
            "limits": accounts.effective_limits(overrides).model_dump(),
        }

    @api.get("/v1/accounts/{name}/limits")
    async def get_account_limits(name: str) -> dict[str, Any]:
        """가입 계정 하나의 상한 (#1109) — 조정 값, 운영자 키 허용, 기본값을 입힌 실제 상한."""
        if not await asyncio.to_thread(accounts.exists, name):
            raise _unknown_account()
        return limits_view(name, *await asyncio.to_thread(accounts.limit_overrides, name))

    @api.put("/v1/accounts/{name}/limits")
    async def put_account_limits(name: str, body: Annotated[Any, Body()]) -> dict[str, Any]:
        """가입 계정 하나의 상한 조정과 운영자 키 허용을 바꾼다 (#1109)."""
        form = _parsed(body, AccountLimitsBody)
        overrides = form.model_dump(exclude_none=True, exclude={"operator_key"})
        # cpu · memory 표기를 manifest 와 같은 규칙으로 — 상한 모델이 받는지 본다
        _parsed(overrides, UserLimits)
        if not await asyncio.to_thread(
            accounts.set_limits, name, overrides, operator_key=form.operator_key
        ):
            raise _unknown_account()
        log.info(
            "account limits changed",
            username=name,
            overridden=sorted(overrides),
            operator_key=form.operator_key,
        )
        return limits_view(name, overrides, form.operator_key)  # 방금 쓴 값 그대로

    @api.post("/v1/accounts/{name}/deactivate")
    async def deactivate_account(name: str) -> dict[str, Any]:
        return await set_active(name, active=False)

    @api.post("/v1/accounts/{name}/activate")
    async def activate_account(name: str) -> dict[str, Any]:
        return await set_active(name, active=True)


class AccountLimitsBody(BaseModel):
    """``PUT /v1/accounts/{name}/limits`` 본문 (#1109) — 생략 · null 인 키는 기본값을 쓴다.

    본문 전체가 그 계정의 조정을 바꾼다 (부분 갱신이 아니다). 불리언 · 문자열 수는 받지 않는다.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    deployments: int | None = Field(default=None, ge=0, strict=True)
    cpu: str | None = None
    memory: str | None = None
    agents: int | None = Field(default=None, ge=0, strict=True)
    graphs: int | None = Field(default=None, ge=0, strict=True)
    operator_key: bool = Field(default=False, strict=True)
    """운영자 키 (프록시 종단 모델 · 결정 provider) 를 쓰는 배포를 허용한다."""


class ExternalApproval(BaseModel):
    """``POST /v1/agents/{name}/external-access/approve`` 본문 — 승인할 지문 (#1108)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    fingerprint: str = Field(strict=True)


def _mount_external_access(api: APIRouter, catalog: Catalog, accounts: SqliteAccountStore) -> None:
    """사용자 에이전트의 외부 접속 승인 (#1108) — 운영자 라우터에만 있다.

    승인은 (에이전트, 지문) 이다 — 대상이 바뀌면 배포 검증이 다시 거절한다. 감사 줄에는 대상
    원문을 싣지 않고 수만 싣는다.
    """

    def refused(message: str, reason: str) -> AaestroError:
        return AaestroError(
            category=ErrorCategory.VALIDATION,
            code=ErrorCode.VAL_002,
            message=message,
            details={"field": "fingerprint", "reason": reason},
        )

    @api.get("/v1/external-access")
    async def list_external_access() -> dict[str, Any]:
        def collect() -> list[dict[str, Any]]:
            items = []
            for name, manifest in catalog.agents().items.items():
                found = external_access(accounts, manifest)
                if found["state"] != "not_required":
                    items.append({"agent": name, "owner": accounts.owner("agent", name), **found})
            return items

        return {"items": await asyncio.to_thread(collect)}

    @api.post("/v1/agents/{name}/external-access/approve")
    async def approve_external_access(
        name: str, body: Annotated[Any, Body()] = None
    ) -> dict[str, Any]:
        form = _parsed({} if body is None else body, ExternalApproval)
        manifest = catalog.agent(name)
        found = await asyncio.to_thread(external_access, accounts, manifest)
        if found["state"] == "not_required":
            raise refused("agent does not need external access approval", "not_required")
        if form.fingerprint != found["fingerprint"]:
            raise refused("fingerprint does not match the current targets", "fingerprint_mismatch")
        await asyncio.to_thread(
            accounts.approve_external, name, form.fingerprint, found["targets"], OPERATOR
        )
        log.info(
            "external access approved",
            agent=name,
            decided_by=OPERATOR,
            target_count=len(found["targets"]),
        )
        return {**found, "state": "approved"}

    @api.post("/v1/agents/{name}/external-access/revoke", status_code=status.HTTP_204_NO_CONTENT)
    async def revoke_external_access(name: str) -> Response:
        if await asyncio.to_thread(accounts.revoke_external, name):
            log.info("external access revoked", agent=name, decided_by=OPERATOR)
        return Response(status_code=status.HTTP_204_NO_CONTENT)


def _invalid_control_token() -> HTTPException:
    """자격 없는 요청의 401 — 모든 운영자 라우트 검사가 같은 본문 · 헤더를 낸다."""
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="invalid control plane token",
        headers={"WWW-Authenticate": "Bearer"},
    )


def _reject_cross_site(request: Request) -> None:
    """쿠키로 인증한 상태 변경 요청은 커스텀 헤더 `X-Aaestro-Request` 가 있어야 한다 — CSRF 방어.

    CORS 를 열지 않았으므로 다른 출처 (SameSite 가 막지 못하는 같은 사이트의 다른 하위 도메인
    포함) 는 preflight 때문에 이 헤더를 보낼 수 없다. 본문 없는 요청 · 형식과 무관하게 본다.
    """
    if request.method in SAFE_METHODS or request.headers.get(REQUEST_HEADER) == "1":
        return
    raise AaestroError(
        category=ErrorCategory.VALIDATION,
        code=ErrorCode.VAL_002,
        message="this request must send the x-aaestro-request header",
        details={"field": REQUEST_HEADER, "reason": "missing"},
    )


def _error_response(err: AaestroError) -> JSONResponse:
    """구조화 에러의 응답 — 앱의 핸들러와 라우팅 전 검사가 같은 모양으로 답한다."""
    return JSONResponse(status_code=status_for(err), content={"error": err.payload().model_dump()})


def _any_audience(
    token: str | None,
    access: AccessRegistry | None,
    audiences: AccessAudiences | None,
    enforcer_token: str | None,
    channel_token: str | None = None,
    channel_routes: tuple[ChannelRoute, ...] = (),
) -> Callable[[Request], None] | None:
    """라우팅 전 검사 — 어느 청중인지 가리고, 그 청중이 닿는 경로인지 본다.

    운영자 토큰은 전부, enforcer 토큰은 강제 지점 라우트만, 살아 있는 에이전트 신원은 에이전트가
    쓰는 access 라우트만, 채널 토큰은 ``channel_routes`` (메서드 + 경로 전체 일치) 만 닿는다.
    에이전트 컨테이너는 신뢰하지 않으므로 (01) 자기 청중 밖의 라우트 표도 열거하지 못해야
    한다 — 청중 밖 경로는 자격이 없을 때와 **같은** 401 이다.

    한 청중이라도 자격 없이 열려 있으면 (토큰 미설정) None 이다 — 그 청중의 라우트에 누구나 닿으므로
    라우팅 전에 막을 것이 없다.
    """
    if token is None or (access is not None and enforcer_token is None):
        return None
    enforcer_paths = audiences.enforcer if audiences is not None else frozenset()
    agent_paths = audiences.agent if audiences is not None else frozenset()

    def check(request: Request) -> None:
        presented = presented_token(request) or ""
        path = request.url.path
        # 상수 시간 비교를 둘 다 돈다 — 첫 일치에서 끊으면 어느 청중의 토큰인지가 시간으로 드러난다
        is_operator = hmac.compare_digest(presented.encode(), token.encode())
        is_enforcer = enforcer_token is not None and hmac.compare_digest(
            presented.encode(), enforcer_token.encode()
        )
        is_channel = channel_token is not None and hmac.compare_digest(
            presented.encode(), channel_token.encode()
        )
        if is_operator or (is_enforcer and path in enforcer_paths):
            return
        if is_channel and _routed_to(request, channel_routes):
            return
        # 신원 조회는 경로와 무관하게 한다 — 저장소 장애의 503 이 "에이전트 경로" 를 드러내지 않게
        is_agent = (
            not is_enforcer
            and not is_channel
            and access is not None
            and _is_live_agent(access, presented)
        )
        if is_agent and path in agent_paths:
            return
        raise _invalid_control_token()

    return check


def _routed_to(request: Request, routes: tuple[ChannelRoute, ...]) -> bool:
    """메서드와 경로 전체가 ``routes`` 중 하나에 맞는지."""
    # 라우터가 맞추는 경로 그대로 — url.path 는 urlsplit 이 \t \r \n 을 지운 값이라 어긋난다
    routed = request.scope["path"]
    return any(
        request.method in methods and pattern.fullmatch(routed) for methods, pattern in routes
    )


def _patterns(router: APIRouter) -> tuple[ChannelRoute, ...]:
    """라우터의 (선언한 메서드, 경로 정규식) — 손으로 쓴 목록이 라우트와 어긋나지 않게."""
    return tuple(
        (frozenset(route.methods), route.path_regex)  # type: ignore[attr-defined]
        for route in router.routes
    )


def _operator_or_channel(token: str | None, channel_token: str | None) -> Callable[[Request], None]:
    """운영자 토큰, 또는 채널 토큰 — 누가 냈는지를 ``request.state.submitted_by`` 에 남긴다."""

    def check(request: Request) -> None:
        presented = presented_token(request) or ""
        # 둘 다 비교한다 — 어느 토큰인지가 시간으로 드러나지 않게
        is_operator = token is None or hmac.compare_digest(presented.encode(), token.encode())
        is_channel = channel_token is not None and hmac.compare_digest(
            presented.encode(), channel_token.encode()
        )
        if not (is_operator or is_channel):
            raise _invalid_control_token()
        request.state.submitted_by = "channel" if is_channel else "operator"

    return check


def _run_scope(admit: Admission, store: RunStore) -> Callable[[Request], Awaitable[None]]:
    """자격 확인 뒤, 경로의 run 을 채널이 제출했을 때만 채널 토큰을 들인다 (#1080).

    채널 토큰이 유출돼도 운영자 run 은 보지도 결정하지도 못한다. 모르는 run · ``direct-`` id ·
    형식이 틀린 id 도 남의 run 과 같은 401 이다 — 응답으로 run 의 존재가 갈리지 않게. 본문을 읽기
    전이다. 읽은 기록의 제출 주체는 감사 줄 (`_requesters`) 이 쓰게 ``request.state`` 에 남긴다 —
    운영자 요청 (세션 포함) 도 한 번 읽는다.
    """

    async def check(request: Request) -> None:
        outcome = admit(request)
        if inspect.isawaitable(outcome):
            await outcome
        # sqlite 잠금 · I/O 가 이벤트 루프를 막지 않게 (07 Async Conventions 2)
        record = await asyncio.to_thread(store.get, request.path_params["run_id"])
        if record is not None:
            request.state.run_submitted_by = record.submitted_by
        if request.state.submitted_by != "channel":
            return
        if record is None or record.submitted_by != "channel":
            # 경로 run_id 는 확인되지 않은 호출자 문자열이다 — 싣지 않는다
            log.warning(
                "channel run access refused",
                requested_by="channel",
                reason="run was not submitted by the channel",
            )
            raise _invalid_control_token()

    return check


def _session_scope(
    admit: Admission, store: SessionStore | None
) -> Callable[[Request], Awaitable[None]]:
    """자격 확인 뒤, 경로의 세션을 채널이 만들었을 때만 채널 토큰을 들인다 (#1166).

    `_run_scope` 와 같은 결 — 모르는 세션 · 형식이 틀린 id · 운영자 세션 모두 같은 401 이라 응답으로
    세션의 존재가 갈리지 않는다. 운영자는 지나간다 (라우트가 형식 · 존재를 따로 답한다).
    본문을 읽기 전이다.
    """

    async def check(request: Request) -> None:
        outcome = admit(request)
        if inspect.isawaitable(outcome):
            await outcome
        if request.state.submitted_by != "channel":
            return
        session_id = request.path_params["session_id"]
        record = None
        if store is not None and identifier_problem(session_id) is None:
            record = await asyncio.to_thread(store.get, session_id)
        if record is None or record.created_by != SessionCreator.CHANNEL:
            # 경로 session_id 는 확인되지 않은 호출자 문자열이다 — 싣지 않는다
            log.warning(
                "channel session access refused",
                requested_by="channel",
                reason="session was not created by the channel",
            )
            raise _invalid_control_token()

    return check


def _is_live_agent(access: AccessRegistry, presented: str) -> bool:
    """살아 있는 에이전트 신원인가 — 모르는 자격 (``ACC_001``) 만 아니라고 답한다."""
    try:
        access.identify(presented)
    except AaestroError as err:
        if err.code != ErrorCode.ACC_001:
            raise
        return False
    return True


def _mount_ui(app: FastAPI) -> None:
    """운영자 화면 — 정적 파일. 인증은 화면이 아니라 화면이 부르는 `/v1/*` 에 있다.

    페이지 자체는 비밀이 아니다 (토큰 없이는 카탈로그도 못 읽는다). 별도 프로세스 없이
    같은 포트에서 서빙한다 (#245 기술 결정 — 빌드 없는 정적 자산).
    """
    app.mount("/ui", StaticFiles(directory=str(UI_ROOT), html=True), name="ui")

    @app.get("/", include_in_schema=False)
    async def root() -> RedirectResponse:
        return RedirectResponse(url="/ui/")

    # redirect_slashes 를 껐으므로 `/ui` → `/ui/` 는 여기서 명시한다 — 화면은 비밀이 아니다
    @app.get("/ui", include_in_schema=False)
    async def ui_without_slash() -> RedirectResponse:
        return RedirectResponse(url="/ui/")


async def _user_scope(owners: SqliteAccountStore | None, request: Request) -> UserScope | None:
    """요청 주체가 사용자면 그가 보는 범위 (#1108) — 운영자 · 계정 저장소 없는 구성은 None."""
    principal = request.state.principal
    if owners is None or principal == OPERATOR:
        return None
    return await asyncio.to_thread(UserScope.of, owners, principal)


async def _require_own(
    owners: SqliteAccountStore | None, request: Request, kind: str, key: str
) -> None:
    """사용자는 자기 키에만 — 남의 키 · 운영자 키는 없는 키와 같은 ``NF_001`` (#1108)."""
    if owners is not None:
        await asyncio.to_thread(require_owner, owners, request.state.principal, kind, key)


def _mount_catalog(api: APIRouter, catalog: Catalog, owners: SqliteAccountStore | None) -> None:
    """읽기 전용 카탈로그 — UI 가 "무엇으로 조립할 수 있는가" 를 보는 표면.

    목록은 파싱된 것과 **깨진 것을 함께** 돌려준다. 하나가 깨졌다고 전체를
    500 으로 답하면 운영자는 어느 파일인지 모른다. 사용자에게는 자기 에이전트 · 그래프와 멤버
    그룹만 보이고 (#1108), 남의 키의 단건 조회는 없는 키와 같은 ``NF_001`` 이다. 모듈은 모두 보인다.
    """

    async def visible[T: BaseModel](request: Request, kind: str, found: Listing[T]) -> Listing[T]:
        scope = await _user_scope(owners, request)
        return found if scope is None else found.only(kind, scope.sees)

    async def require_visible(request: Request, kind: str, name: str) -> None:
        scope = await _user_scope(owners, request)
        if scope is not None and not scope.sees(kind, name):
            raise not_found(kind, name)

    def listing(found: Listing[Any], summary: Callable[[Any], dict[str, Any]]) -> dict[str, Any]:
        return {
            "items": [summary(item) for item in found.items.values()],
            "problems": [asdict(problem) for problem in found.problems],
        }

    @api.get("/v1/agents")
    async def list_agents(request: Request) -> dict[str, Any]:
        found = await visible(request, "agent", catalog.agents())
        access = await asyncio.to_thread(
            lambda: {n: external_access(owners, m) for n, m in found.items.items()}
        )
        return listing(
            found,
            lambda m: {
                "name": m.name,
                "version": m.metadata.version,
                "group": m.metadata.group,
                "description": m.metadata.description,
                "display_name": m.metadata.display_name,
                "model": {"provider": m.spec.model.provider, "name": m.spec.model.name},
                "external_access": access[m.name],
            },
        )

    @api.get("/v1/agents/{name}")
    async def get_agent(request: Request, name: str) -> dict[str, Any]:
        await _require_own(owners, request, "agent", name)
        return catalog.agent(name).model_dump(mode="json", by_alias=True)

    # 단건 본문은 선언 그대로다 — UI 가 그것을 고쳐 다시 저장하므로 (extra="forbid") 필드를 덧붙이지
    # 않고 형제 경로로 둔다 (#1108)
    @api.get("/v1/agents/{name}/external-access")
    async def get_external_access(request: Request, name: str) -> dict[str, Any]:
        await _require_own(owners, request, "agent", name)
        manifest = catalog.agent(name)
        return await asyncio.to_thread(external_access, owners, manifest)

    @api.get("/v1/graphs")
    async def list_graphs(request: Request) -> dict[str, Any]:
        return listing(
            await visible(request, "graph", catalog.graphs()),
            lambda g: {
                "name": g.metadata.name,
                "version": g.metadata.version,
                "description": g.metadata.description,
                "display_name": g.metadata.display_name,
                "mode": str(g.spec.mode),
                "goal": g.spec.goal,
                "nodes": len(g.spec.nodes),
            },
        )

    @api.get("/v1/graphs/{name}")
    async def get_graph(request: Request, name: str) -> dict[str, Any]:
        await _require_own(owners, request, "graph", name)
        return catalog.graph(name).model_dump(mode="json", by_alias=True)

    @api.get("/v1/groups")
    async def list_groups(request: Request) -> dict[str, Any]:
        return listing(
            await visible(request, "group", catalog.groups()),
            lambda g: {
                "name": g.metadata.name,
                "description": g.metadata.description,
                "quotas": g.spec.quotas.model_dump(mode="json"),
            },
        )

    @api.get("/v1/groups/{name}")
    async def get_group(request: Request, name: str) -> dict[str, Any]:
        await require_visible(request, "group", name)
        return catalog.group(name).model_dump(mode="json", by_alias=True)

    @api.get("/v1/modules/{module_type}")
    async def list_modules(module_type: str) -> dict[str, Any]:
        found = catalog.modules(module_type)
        return {
            "items": [
                {"name": name, "versions": list(versions)} for name, versions in found.items.items()
            ],
            "problems": [asdict(problem) for problem in found.problems],
            "warnings": list(found.warnings),
        }

    @api.get("/v1/modules/{module_type}/{name}/{version}")
    async def get_module(module_type: str, name: str, version: str) -> dict[str, Any]:
        return catalog.module(module_type, name, version)


def _report(report: ValidationReport) -> dict[str, Any]:
    return {
        "ok": report.ok,
        "findings": [
            {"check": f.check, "code": str(f.code), "message": f.message, **f.details}
            for f in report.findings
        ],
        "warnings": [
            {"check": f.check, "code": str(f.code), "message": f.message, **f.details}
            for f in report.warnings
        ],
    }


class Declarations(BaseModel):
    """`/v1/declarations` 본문 — 이름 → 문서. 이름이 곧 경로다."""

    # 오타 난 키가 조용히 빠지면 빈 본문으로 처리된다 (초안을 안 보고 ok, 빈 재료 저장)
    model_config = ConfigDict(extra="forbid")

    graphs: dict[str, Any] = {}
    agents: dict[str, Any] = {}


class MaterialUpload(BaseModel):
    """`/v1/agents/{name}/materials` 본문 — 컨텍스트 상대 경로 → 내용."""

    # 오타 난 키가 조용히 빠지면 빈 본문으로 처리된다 (초안을 안 보고 ok, 빈 재료 저장)
    model_config = ConfigDict(extra="forbid")

    files: dict[str, str] = Field(default_factory=dict)


def _materials_view(materials: Materials) -> dict[str, Any]:
    """재료를 응답 표현으로 — 내용까지 싣는다 (화면이 편집한다).

    경로만 돌려주면 편집기가 파일마다 다시 물어야 한다. 재료는 소스이고 상한이 걸려 있어
    (`MAX_FILE_BYTES`) 한 번에 실어도 된다.
    """
    return {
        "agent": materials.agent,
        "version": materials.version,
        "files": dict(materials.files),
        "updated_at": materials.updated_at,
    }


class Draft(BaseModel):
    """`/v1/validate` 본문 — 저장하지 않을 초안들.

    모듈 수준에 두는 이유: `from __future__ import annotations` 아래에서 FastAPI 는
    annotation 을 문자열로 해석한다 — 함수 안의 클래스는 못 찾고 본문을 쿼리
    파라미터로 오해한다 (#241 의 `Request` 와 같은 함정).
    """

    # 오타 난 키가 조용히 빠지면 빈 본문으로 처리된다 (초안을 안 보고 ok, 빈 재료 저장)
    model_config = ConfigDict(extra="forbid")

    graphs: list[dict[str, Any]] = []
    agents: list[dict[str, Any]] = []


def _with_issued_key(body: Any) -> Any:
    """만들기 본문에 서버가 발급한 키를 넣는다 — 호출자가 고른 키는 받지 않는다 (#1133).

    모양이 틀린 본문은 그대로 넘겨 스키마 검증이 거절하게 둔다.
    """
    if not isinstance(body, dict) or not isinstance(body.get("metadata"), dict):
        return body
    if "name" in body["metadata"]:
        raise AaestroError(
            category=ErrorCategory.VALIDATION,
            code=ErrorCode.VAL_002,
            message="declaration key is issued by the server — omit metadata.name",
            details={"field": "metadata.name", "reason": "server_issued"},
        )
    return {**body, "metadata": {**body["metadata"], "name": new_ulid()}}


async def _record_owner(
    owners: SqliteAccountStore | None, kind: str, key: str, request: Request
) -> None:
    """선언을 쓰기 전에 주인을 남긴다 (#1107) — 계정 저장소가 없는 구성은 기록하지 않는다.

    검증 실패로 선언이 쓰이지 않아도 남는 행은 무해하다 — 키가 새로 발급한 ULID 라
    다시 쓰이지 않는다.
    """
    if owners is not None:
        await asyncio.to_thread(owners.record_owner, kind, key, request.state.principal)


def _declaration_admission(
    owners: SqliteAccountStore | None, catalog: Catalog, kind: str, key: str, request: Request
) -> Callable[[], None] | None:
    """사용자가 새 선언을 하나 더 가져도 상한 안인지 보는 검사 (#1109) — 넘으면 ``VAL_002``.

    선언 저장 (`Author.create_*` · 되살리는 `save_*`) 이 선언 잠금 안에서 쓰기 전에 부른다 — 세고
    쓰는 사이에 같은 사용자의 다른 저장이 끼지 않는다. 지금 저장돼 있는 자기 선언만 센다 (지운
    키의 소유 행은 남지만 세지 않는다). 운영자 · 계정 저장소 없는 구성은 보지 않는다 (None).
    종류 · 수 · 상한만 싣고 이름은 싣지 않는다. 블로킹 — 저장 스레드에서 돈다.
    통과하면 그 자리에서 ``key`` 의 주인을 남긴다 — 거절된 생성이 소유자 행을 쌓지 않게 (되살리기는
    행이 이미 있어 그대로다).
    """
    principal = request.state.principal
    if owners is None or principal == OPERATOR:
        return None
    store = owners
    path_of = catalog.agent_path if kind == "agent" else catalog.graph_path

    def admit() -> None:
        limits = store.user_limits(principal)
        held = sum(1 for key in store.owned_keys(kind, principal) if path_of(key).is_file())
        limit = limits.agents if kind == "agent" else limits.graphs
        if held + 1 > limit:
            raise AaestroError(
                category=ErrorCategory.VALIDATION,
                code=ErrorCode.VAL_002,
                message=f"{kind} declaration limit reached",
                details={"kind": kind, "count": held, "limit": limit},
            )
        store.record_owner(kind, key, principal)

    return admit


async def _saved_or_revived(
    owners: SqliteAccountStore | None,
    kind: str,
    key: str,
    request: Request,
    save: Callable[[bool, Callable[[], None] | None], Path],
    *,
    catalog: Catalog,
) -> Path:
    """선언을 갱신하고, 지운 키면 그 키의 주인일 때만 되살린다 (#1107).

    먼저 갱신으로 써 보고 ``NF_001`` (파일 없음) 일 때만 소유자 행을 본다 — 있는 키의 갱신은
    계정 저장소를 읽지 않는다. 행이 없거나 (옛 선언 · 계정 저장소 없이 만든 선언 · 발급된 적
    없는 키) 다른 주인이거나 계정 저장소가 없으면 같은 ``NF_001`` 이다. 되살리기는 Author 잠금
    안에서 다시 쓰므로 그 사이 파일이 생겼으면 일반 갱신이 된다 (선언 수 상한도 세지 않는다).
    일괄 PUT 은 되살리지 않는다.
    """
    try:
        return await asyncio.to_thread(save, False, None)
    except AaestroError as err:
        if err.code != ErrorCode.NF_001 or owners is None:
            raise
        recorded = await asyncio.to_thread(owners.recorded_owner, kind, key)
        if recorded is None or recorded != request.state.principal:
            raise
    # 되살리기도 선언을 하나 늘린다 (#1109) — 상한은 Author 잠금 안에서 센다
    admit = _declaration_admission(owners, catalog, kind, key, request)
    return await asyncio.to_thread(save, True, admit)


def _mount_authoring(
    api: APIRouter,
    user_api: APIRouter,
    author: Author,
    owners: SqliteAccountStore | None,
    base_image: str | None,
) -> None:
    """검증 후 저장 — 검증 없이 쓰는 경로는 없다 (01 Contract Validation).

    선언 라우트는 ``user_api`` 에 둔다 (#1108): 사용자는 자기 키만 고치고 지우며, 그래프는 자기
    에이전트 · 그래프만 가리키고, 에이전트는 멤버 그룹 · 허용된 이미지만 선언한다. 검증은 자기
    선언만 보는 ``Author`` 로 한다. 재료는 운영자 라우터 ``api`` 에 남는다.
    """

    async def scoped(request: Request) -> tuple[Author, UserScope | None]:
        scope = await _user_scope(owners, request)
        return (author, None) if scope is None else (replace(author, visible=scope.sees), scope)

    def checked(
        scope: UserScope | None,
        graphs: Iterable[GraphTopology],
        agents: Iterable[AgentManifest],
        *,
        drafts: bool = False,
    ) -> None:
        """사용자 선언의 참조 · 그룹 · 이미지 — 운영자는 보지 않는다.

        ``drafts`` 면 같은 요청의 키도 자기 것으로 본다.
        """
        if scope is None:
            return
        graphs, agents = list(graphs), list(agents)
        extra_agents = [a.name for a in agents] if drafts else []
        extra_graphs = [g.metadata.name for g in graphs] if drafts else []
        for manifest in agents:
            scope.check_agent(manifest, base_image=base_image)
        for topology in graphs:
            scope.check_graph(topology, agents=extra_agents, graphs=extra_graphs)

    @user_api.post("/v1/validate")
    async def validate(request: Request, body: Annotated[Any, Body()]) -> dict[str, Any]:
        """초안을 저장된 것과 함께 검증만 한다 — 아무것도 쓰지 않는다."""
        draft = _parsed(body, Draft)
        graphs = [_parsed(g, GraphTopology) for g in draft.graphs]
        agents = [_parsed(a, AgentManifest) for a in draft.agents]
        writer, scope = await scoped(request)
        checked(scope, graphs, agents, drafts=True)
        # 모듈 해석 · 로드가 파일을 훑는다 — 서빙 루프를 세우지 않게 스레드에서
        return _report(await asyncio.to_thread(writer.validate, graphs=graphs, agents=agents))

    @user_api.put("/v1/declarations")
    async def put_declarations(request: Request, body: Annotated[Any, Body()]) -> dict[str, Any]:
        """그래프와 에이전트를 **함께** 검증하고 함께 쓴다 — 에이전트 버전을 올리면서
        그것을 참조하는 그래프를 같이 올릴 때 따로는 어느 순서로도 통과하지 못한다.
        있는 키의 갱신 전용이다 — 지운 키는 되살리지 않는다 (#1107). 사용자는 모든 키가
        자기 것이어야 한다 (#1108)."""
        draft = _parsed(body, Declarations)
        graphs = {n: _parsed(g, GraphTopology) for n, g in draft.graphs.items()}
        agents = {n: _parsed(a, AgentManifest) for n, a in draft.agents.items()}
        writer, scope = await scoped(request)
        if scope is not None:
            for kind, keys in (("agent", agents), ("graph", graphs)):
                for key in keys:
                    if not scope.sees(kind, key):
                        raise not_found(kind, key)
        checked(scope, graphs.values(), agents.values())
        written = await asyncio.to_thread(writer.save_all, graphs=graphs, agents=agents)
        return {"written": [str(p) for p in written]}

    @user_api.post("/v1/graphs", status_code=status.HTTP_201_CREATED)
    async def create_graph(request: Request, body: Annotated[Any, Body()]) -> dict[str, Any]:
        """새 그래프 — 키는 서버가 발급한다 (#1133). PUT 은 있는 키의 갱신뿐이다."""
        topology = _parsed(_with_issued_key(body), GraphTopology)
        writer, scope = await scoped(request)
        checked(scope, [topology], [])
        admit = _declaration_admission(
            owners, author.catalog, "graph", topology.metadata.name, request
        )
        if admit is None:  # 사용자는 상한을 통과한 뒤 admit 이 주인을 남긴다
            await _record_owner(owners, "graph", topology.metadata.name, request)
        path = await asyncio.to_thread(writer.create_graph, topology, admit=admit)
        return {"name": topology.metadata.name, "path": str(path)}

    @user_api.post("/v1/agents", status_code=status.HTTP_201_CREATED)
    async def create_agent(request: Request, body: Annotated[Any, Body()]) -> dict[str, Any]:
        manifest = _parsed(_with_issued_key(body), AgentManifest)
        writer, scope = await scoped(request)
        checked(scope, [], [manifest])
        admit = _declaration_admission(owners, author.catalog, "agent", manifest.name, request)
        if admit is None:  # 사용자는 상한을 통과한 뒤 admit 이 주인을 남긴다
            await _record_owner(owners, "agent", manifest.name, request)
        path = await asyncio.to_thread(writer.create_agent, manifest, admit=admit)
        return {"name": manifest.name, "path": str(path)}

    @user_api.put("/v1/graphs/{name}")
    async def put_graph(
        request: Request, name: str, body: Annotated[Any, Body()]
    ) -> dict[str, Any]:
        await _require_own(owners, request, "graph", name)
        topology = _parsed(body, GraphTopology)
        writer, scope = await scoped(request)
        checked(scope, [topology], [])
        path = await _saved_or_revived(
            owners,
            "graph",
            name,
            request,
            lambda revive, admit: writer.save_graph(name, topology, revive=revive, admit=admit),
            catalog=author.catalog,
        )
        return {"name": name, "path": str(path)}

    @user_api.delete("/v1/graphs/{name}", status_code=status.HTTP_204_NO_CONTENT)
    async def delete_graph(request: Request, name: str) -> None:
        await _require_own(owners, request, "graph", name)
        writer, _scope = await scoped(request)
        await asyncio.to_thread(writer.delete_graph, name)

    @user_api.put("/v1/agents/{name}")
    async def put_agent(
        request: Request, name: str, body: Annotated[Any, Body()]
    ) -> dict[str, Any]:
        await _require_own(owners, request, "agent", name)
        manifest = _parsed(body, AgentManifest)
        writer, scope = await scoped(request)
        checked(scope, [], [manifest])
        path = await _saved_or_revived(
            owners,
            "agent",
            name,
            request,
            lambda revive, admit: writer.save_agent(name, manifest, revive=revive, admit=admit),
            catalog=author.catalog,
        )
        return {"name": name, "path": str(path)}

    @api.get("/v1/agents/{name}/materials")
    async def get_materials(name: str) -> dict[str, Any]:
        return _materials_view(await asyncio.to_thread(author.read_materials, name))

    @api.put("/v1/agents/{name}/materials")
    async def put_materials(name: str, body: Annotated[Any, Body()]) -> dict[str, Any]:
        request = _parsed(body, MaterialUpload)
        return _materials_view(await asyncio.to_thread(author.save_materials, name, request.files))

    @api.delete("/v1/agents/{name}/materials", status_code=status.HTTP_204_NO_CONTENT)
    async def delete_materials(name: str) -> None:
        await asyncio.to_thread(author.delete_materials, name)

    @user_api.delete(
        "/v1/agents/{name}",
        # 성공이 두 갈래다 — 생성된 클라이언트가 한쪽만 알면 다른 쪽을 실패로 읽는다 (#301 리뷰)
        responses={
            status.HTTP_204_NO_CONTENT: {"description": "선언과 빈 디렉토리를 지웠다"},
            status.HTTP_200_OK: {
                "description": "선언은 지웠고, 사람이 둔 파일이 남았다",
                "content": {
                    "application/json": {
                        "schema": {
                            "type": "object",
                            "properties": {
                                "retained": {"type": "array", "items": {"type": "string"}}
                            },
                            "required": ["retained"],
                        },
                        "example": {"retained": ["Dockerfile", "src/agent.py"]},
                    }
                },
            },
        },
    )
    async def delete_agent(request: Request, name: str) -> Response:
        """선언을 지운다 — 빈 디렉토리는 함께, 사람이 둔 파일이 남으면 그 목록을 답한다 (#258)."""
        await _require_own(owners, request, "agent", name)
        writer, _scope = await scoped(request)
        retained = await asyncio.to_thread(writer.delete_agent, name)
        if not retained:
            return Response(status_code=status.HTTP_204_NO_CONTENT)
        return JSONResponse(status_code=status.HTTP_200_OK, content={"retained": retained})


def _deployment_view(deployments: DeploymentManager, record: DeploymentRecord) -> dict[str, Any]:
    # status 와 레플리카 state 는 읽은 순간의 계산이다 (#487) — 저장된 기록은 ready 그대로
    observed = deployments.observe(record)
    return {
        "deployment_id": record.deployment_id,
        "graph": record.graph,
        "version": record.version,
        "status": observed.status,
        "error": record.error,
        "updated_at": record.updated_at,
        "model_overrides": record.model_overrides,
        "agents": [
            {
                "name": a.name,
                "replica": a.replica,
                "container_id": a.container_id[:12],
                "image": a.image,
                "control_port": a.control_port,
                "a2a_port": a.a2a_port,
                "state": state,
            }
            for a, state in zip(record.agents, observed.replicas, strict=True)
        ],
    }


class DeployRequest(BaseModel):
    # 모르는 키(``model_override`` 오타)를 무시하면 override 없이 조용히 배포된다
    model_config = ConfigDict(extra="forbid")

    graph: str
    model_overrides: dict[str, ModelOverride] = Field(default_factory=dict)
    """노드 id → 부분 모델 선언. 모르는 노드 id 는 배포가 ``VAL_002`` 로 거절한다."""


def _mount_deployments(
    user_api: APIRouter, deployments: DeploymentManager, owners: SqliteAccountStore | None
) -> None:
    """배포 lifecycle — 검증 → 실제 컨테이너 기동 → health → 기록 → 해체 (#243).

    토큰은 응답에 싣지 않는다 — 기록에는 있지만 API 로 내보낼 이유가 없다.
    user 세션도 닿는다 (#1109): 사용자는 자기 그래프만 배포하고 자기가 배포한 것만 보고 해체한다 —
    남의 배포는 없는 배포와 같은 ``NF_001`` 이다. 운영자는 전부 본다.
    """

    @user_api.post("/v1/deployments", status_code=status.HTTP_201_CREATED)
    async def create_deployment(http: Request, body: Annotated[Any, Body()]) -> dict[str, Any]:
        request = _parsed(body, DeployRequest)
        await _require_own(owners, http, "graph", request.graph)
        # 사용자 배포의 검증은 자기 선언만 본다 (#1108 와 같은 범위) — 운영자는 None (전부)
        scope = await _user_scope(owners, http)
        return _deployment_view(
            deployments,
            await deployments.deploy(
                request.graph,
                model_overrides=request.model_overrides,
                deployer=http.state.principal,
                visible=None if scope is None else scope.sees,
            ),
        )

    @user_api.get("/v1/deployments")
    async def list_deployments(http: Request) -> dict[str, Any]:
        records = await deployments.fetch_all()  # 저장소는 루프 밖에서 읽는다 (#825)
        mine = owned_deployments(http.state.principal, records)
        return {"items": [_deployment_view(deployments, r) for r in mine]}

    @user_api.get("/v1/deployments/{deployment_id}")
    async def get_deployment(http: Request, deployment_id: str) -> dict[str, Any]:
        record = await deployments.fetch(deployment_id)
        require_deployment_owner(http.state.principal, record)
        return _deployment_view(deployments, record)

    @user_api.delete("/v1/deployments/{deployment_id}")
    async def delete_deployment(http: Request, deployment_id: str) -> dict[str, Any]:
        require_deployment_owner(http.state.principal, await deployments.stored(deployment_id))
        return _deployment_view(deployments, await deployments.teardown(deployment_id))


def _chosen_run_id(value: str | None) -> str | None:
    """호출자가 고른 새 run id 의 검사 — 제출과 fork 가 같은 규칙을 쓴다."""
    # ``direct-`` 는 runtime 이 direct 태스크에 발급하는 접두사다 (02 Direct Request Rules 1) —
    # 그 id 의 steer 는 direct 표로 가고 run space 도 없다 (#763). 사유에 값은 싣지 않는다
    if value is None:
        return value
    if value.startswith(DIRECT_RUN_PREFIX):
        raise ValueError("run id prefix is reserved for direct tasks")
    # 호출자가 고른 id 는 로그 · 키로 쓰인다 — 식별자 규칙 (core.identifiers) 을 지킨다
    problem = identifier_problem(value)
    if problem is not None:
        raise ValueError(f"run id is malformed: {problem.value}")
    return value


class RunSubmission(BaseModel):
    # DeployRequest 와 같은 이유 — 오타 난 키가 조용히 빠진 채 run 이 시작되지 않게
    model_config = ConfigDict(extra="forbid")

    deployment_id: str
    input: dict[str, Any] = Field(default_factory=dict)
    mode: str | None = None
    run_id: str | None = None

    _not_direct = field_validator("run_id")(_chosen_run_id)


class ForkRequest(BaseModel):
    """`/v1/runs/{run_id}/fork` 본문 (#365)."""

    model_config = ConfigDict(extra="forbid")

    checkpoint: str
    state_patch: dict[str, Any] = Field(default_factory=dict)
    run_id: str | None = None
    iteration: int | None = Field(default=None, ge=0)
    """service run 의 iteration — 그 iteration 에서만 checkpoint 를 찾는다."""
    inherit_run_memory: bool = False

    _not_direct = field_validator("run_id")(_chosen_run_id)

    @field_validator("checkpoint")
    @classmethod
    def _checkpoint_id(cls, value: str) -> str:
        # 로그 · checkpointer 조회 키로 쓰인다 — 식별자 규칙을 지킨다. 사유에 값은 싣지 않는다
        problem = identifier_problem(value)
        if problem is not None:
            raise ValueError(f"checkpoint id is malformed: {problem.value}")
        return value


class CheckpointView(BaseModel):
    """A node-boundary checkpoint of a run — state 값 원문은 싣지 않는다 (#365)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    checkpoint: str
    next: list[str]
    """이 지점에서 다음에 실행할 노드."""
    created_at: str | None
    iteration: int | None
    """service run 의 iteration — mission 은 None."""
    state: dict[str, int]
    """state 키 → 그 값의 JSON 길이 (문자). 예약 채널 (``_`` 로 시작) 은 빠진다."""


def _checkpoint_view(snapshot: StateSnapshot, iteration: int | None) -> CheckpointView:
    return CheckpointView(
        checkpoint=snapshot.config["configurable"]["checkpoint_id"],
        next=list(snapshot.next),
        created_at=snapshot.created_at,
        iteration=iteration,
        state={
            key: len(json.dumps(value, default=str))
            for key, value in snapshot.values.items()
            if not key.startswith("_")
        },
    )


def _fork_refusal(run_id: str, runs: RunService) -> JSONResponse | None:
    """fork · checkpoint 목록이 지원하지 않는 경우 — 501 거절을 이 한 곳에 모은다 (#365).

    조용히 성공시키지 않는다.
    """
    if not runs.durable:
        return not_driven_here(run_id, "run checkpoints need a durable checkpointer")
    return None


def _gate_state(values: dict[str, Any], summary: dict[str, int]) -> dict[str, Any]:
    """게이트가 기다리는 state — 필드별 미리보기. 값은 응답에만 실린다 (로그 · 저장 금지)."""
    shown: dict[str, Any] = {}
    for key, value in values.items():
        if key.startswith("_"):
            continue
        try:
            text = json.dumps(value, ensure_ascii=False)
        except (TypeError, ValueError):
            text = "<unserializable>"
        shown[key] = {
            "preview": text[:GATE_PREVIEW_CHARS],
            "truncated": len(text) > GATE_PREVIEW_CHARS,
            "tokens": summary.get(key, 0),
        }
    return shown


def _decision_request(body: Any, audit: Mapping[str, str]) -> DecisionRequest:
    """결정 본문을 읽고 감사 줄에 실릴 호출자 문자열을 먼저 거른다 — 받은 값은 싣지 않는다.

    경로 `run_id` 는 아직 저장소로 확인하지 않은 호출자 문자열이라 거절 줄에도 싣지 않는다.
    """
    request = _parsed(body, DecisionRequest)
    issuer = steer_issuer_problem(request.by)
    if issuer is not None:
        log.warning(
            "run decision refused",
            error_code=str(ErrorCode.VAL_002),
            reason=str(issuer),
            **audit,
        )
        raise AaestroError(
            category=ErrorCategory.VALIDATION,
            code=ErrorCode.VAL_002,
            message=str(issuer),
            details={"max_by_chars": MAX_STEER_BY_CHARS},
        )
    gate = identifier_problem(request.gate_id)
    if gate is not None:
        log.warning(
            "run decision refused",
            error_code=str(ErrorCode.VAL_002),
            reason=gate.value,
            **audit,
        )
        raise _malformed_identifier("gate_id", gate, operation="decision")
    return request


def _mount_runs(api: APIRouter, runs: RunService, channel_runs: APIRouter) -> None:
    """run 제출 — 주소는 배포가 안다 (#244). 제출은 즉시 돌아온다."""

    @channel_runs.post(DECISIONS_ROUTE, status_code=status.HTTP_202_ACCEPTED)
    async def decide_run(
        http: Request, run_id: str, body: Annotated[Any, Body()]
    ) -> dict[str, Any]:
        """Record a human decision on the approval gate a run waits on (#362).

        접수 즉시 돌아온다 — approve · edit 는 run 을 이어 구동하고 reject 는 끝낸다.
        `state_patch` · `reason` 은 응답 · 로그에 싣지 않는다.
        """
        request = _decision_request(body, _requesters(http))
        decision = await runs.decide(
            run_id,
            request.gate_id,
            request.verdict,
            by=request.by,
            reason=request.reason,
            state_patch=request.state_patch,
            requested_by=http.state.submitted_by,
        )
        return {
            "run_id": run_id,
            "gate_id": request.gate_id,
            "verdict": decision.verdict,
            "decided_at": decision.decided_at,
            "status": "running" if decision.resumes else "stopped",
        }

    @channel_runs.get("/v1/runs/{run_id}/gate")
    async def get_gate(run_id: str) -> Any:
        """The approval gate a run waits on, with a preview of the state to decide on (#362)."""
        record = runs.store.get(run_id)
        if record is None or record.status != WAITING_HUMAN or record.gate is None:
            raise unknown_run(run_id)
        gate = record.gate
        # after 게이트는 보류된 노드 출력까지 — 승인하면 병합될 state 를 보인다 (#1002)
        values = await runs.gate_values(run_id) if runs.durable else {}
        return {
            "run_id": run_id,
            "gate_id": gate.gate_id,
            "node_id": gate.node_id,
            "kind": gate.kind,
            "iteration": gate.iteration,
            "requested_at": gate.requested_at,
            "deadline": gate.deadline,
            "state": _gate_state(values, dict(gate.summary)),
        }

    @api.post("/v1/runs", status_code=status.HTTP_202_ACCEPTED)
    async def submit_run(body: Annotated[Any, Body()]) -> dict[str, Any]:
        request = _parsed(body, RunSubmission)
        # 제출 전이라 graph · run_id 를 아직 모른다 — 실패한 제출에도 누가 냈는지 남게 먼저 쓴다
        log.info(
            "run submission received",
            deployment_id=request.deployment_id,
            submitted_by="operator",
            **({"run_id": request.run_id} if request.run_id is not None else {}),
        )
        record = await runs.submit(
            request.deployment_id,
            request.input,
            mode=request.mode,
            run_id=request.run_id,
            submitted_by="operator",
        )
        return view_of(record).model_dump()

    @api.get("/v1/runs/{run_id}/checkpoints")
    async def list_checkpoints(
        run_id: str, iteration: Annotated[int | None, Query(ge=0)] = None
    ) -> list[dict[str, Any]]:
        """Node-boundary checkpoints of a run, newest first (#365).

        service run 은 ``iteration`` 하나를, 없으면 최근 iteration 몇 개를 본다. mission 에
        ``iteration`` 을 주면 ``VAL_002``.
        """
        record = runs.store.get(run_id)
        if record is None:
            raise unknown_run(run_id)
        refused = _fork_refusal(run_id, runs)
        if refused is not None:
            return refused  # type: ignore[return-value]
        return [
            _checkpoint_view(found, at).model_dump()
            for found, at in await runs.checkpoints(run_id, iteration=iteration)
        ]

    @api.post("/v1/runs/{run_id}/fork", status_code=status.HTTP_202_ACCEPTED)
    async def fork_run(run_id: str, body: Annotated[Any, Body()]) -> dict[str, Any]:
        """Run a new run from a checkpoint of this one, with a state patch (#365).

        원본 run 은 건드리지 않는다. 분기 이전 노드가 일으킨 외부 효과는 되돌려지지 않는다.
        ``inherit_run_memory`` 면 원본의 run space 를 ``origin.<별칭>`` 으로 읽기만 한다.
        """
        request = _parsed(body, ForkRequest)
        record = runs.store.get(run_id)
        if record is None:
            raise unknown_run(run_id)
        refused = _fork_refusal(run_id, runs)
        if refused is not None:
            return refused  # type: ignore[return-value]
        forked = await runs.fork(
            run_id,
            request.checkpoint,
            request.state_patch,
            new_run_id=request.run_id,
            iteration=request.iteration,
            inherit_run_memory=request.inherit_run_memory,
        )
        # 상속은 fork 응답에만 싣는다 — 노출 별칭 → 원본 space id (요청하지 않았으면 빈 값)
        inherited = {row.alias: row.space_id for row in runs.store.inherited(forked.run_id)}
        return {**view_of(forked).model_dump(), "inherited_memory": inherited}


def _build_view(record: BuildRecord) -> dict[str, Any]:
    return {
        "agent": record.agent,
        "version": record.version,
        "status": record.status,
        "image": record.image,
        # 게이트와 같은 함수 — UI 가 기록의 태그와 대조할 기준
        "expected_image": image_tag(record.agent, record.version),
        "error": record.error,
        "log": record.log,
        "updated_at": record.updated_at,
    }


def _mount_images(api: APIRouter, builder: ImageBuilder) -> None:
    """`Declared → Built` 를 당기는 표면 (#265).

    저장도 배포도 굽지 않는다 — 저장이 분 단위가 되어서도, 배포가 런타임 빌드가 되어서도
    안 되기 때문이다 (02 Lifecycle 1).
    """

    @api.post("/v1/agents/{name}/image", status_code=status.HTTP_202_ACCEPTED)
    async def build_image(name: str) -> dict[str, Any]:
        """제출만 하고 돌아온다 — 빌드는 분 단위이고, 진행은 GET 으로 본다 (#244 와 같은 결).

        같은 버전을 두 번 굽는 요청은 `RT_011` → 409 로 거절한다: 두 빌드가 같은 태그를
        쓰므로 결과가 늦게 끝난 쪽으로 뒤집힌다.
        """
        return _build_view(await builder.start(name))

    @api.get("/v1/agents/{name}/image")
    async def get_image(name: str) -> dict[str, Any]:
        manifest = builder.catalog.agent(name)
        version = manifest.metadata.version
        record = builder.record_of(name, version)
        if record is None:
            return {
                "agent": name,
                "version": version,
                "status": None,
                "image": image_tag(name, version),
                "expected_image": image_tag(name, version),
                "needs_build": builder.needs_build(name, version),
                "error": None,
                "log": "",
                "updated_at": "",
            }
        return {**_build_view(record), "needs_build": builder.needs_build(name, version)}


class DirectConfig(BaseModel):
    """Execution limits a direct task may set.

    direct 태스크가 고를 수 있는 실행 상한 — 모델 · 도구 timeout 은 열지 않는다.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    timeout_s: float | None = Field(default=None, gt=0, strict=True, allow_inf_nan=False)
    max_turns: int | None = Field(default=None, gt=0, strict=True)
    locale: str | None = None


class DirectRequest(BaseModel):
    """The body of `/v1/agents/{name}/invoke` and `/stream`.

    `/v1/agents/{name}/invoke` · `/stream` 본문. id · trace · 노드는 control plane 이 정한다 —
    본문에 실으면 모르는 키로 거절한다.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    input: dict[str, Any]
    config: DirectConfig = Field(default_factory=DirectConfig)


class DirectInvokeResult(TaskResult):
    """A direct task's result — ids are the ones the control plane issued.

    direct 태스크 결과. ``task_id`` · ``run_id`` 는 에이전트가 돌려준 값이 아니라 발급한 값이다.
    """

    # TaskResult 는 버전이 다른 agentd 와의 전송이라 모르는 키를 받지만, 이 응답은 control plane 이
    # 검증된 TaskResult 로 직접 조립한다 — 조립 자리의 실수가 조용히 사라지지 않게 거절한다
    model_config = ConfigDict(frozen=True, extra="forbid")

    run_id: str
    agent: str


class _RelayResponse(StreamingResponse):
    """SSE relay that closes the event source even when the client leaves mid-stream.

    starlette 는 끊긴 응답의 본문 생성기를 닫지 않는다 — 닫지 않으면 진행 중 표와 업스트림
    연결이 GC 를 기다린다. 표 등록은 헤더 전이라 해제도 응답이 한다 — 헤더 뒤 바로 끊겨 생성기가
    한 번도 시작되지 않으면 생성기의 ``finally`` 가 돌지 않는다.
    """

    def __init__(
        self,
        events: AsyncGenerator[TaskEvent, None],
        headers: dict[str, str],
        release: Callable[[], None],
    ) -> None:
        super().__init__(_frames(events), media_type=SSE_MEDIA_TYPE, headers=headers)
        self._events = events
        self._release = release

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            try:
                await self._events.aclose()
            finally:
                self._release()


async def _frames(events: AsyncGenerator[TaskEvent, None]) -> AsyncIterator[bytes]:
    # agentd 와 같은 프레임 — control plane 은 aaestro.agentd 를 import 하지 않는다
    async for event in events:
        yield f"data: {event.model_dump_json()}\n\n".encode()


def _prepared(direct: DirectDispatcher, name: str, body: Any, deployment: str | None) -> DirectTask:
    request = _parsed(body, DirectRequest)
    config = TaskConfig(**request.config.model_dump(exclude_none=True))
    return direct.prepare(name, request.input, config, deployment=deployment)


def _mount_sessions(
    api: APIRouter, channel: APIRouter, channel_sessions: APIRouter, sessions: SessionService
) -> None:
    """대화 세션 (#1164) — 만들기 · 조회 · 메시지는 채널 토큰에도 (자기가 만든 세션만, #1166),
    목록 · 닫기는 운영자만. 응답에는 본문이 실리고 로그에는 싣지 않는다."""
    from aaestro.orchestrator.session_runs import (
        SessionCreation,
        SessionMessage,
        carry_id,
        session_view,
        turns_view,
    )

    def checked(session_id: str) -> str:
        problem = identifier_problem(session_id)
        if problem is not None:
            raise _malformed_identifier("session_id", problem, operation="session")
        return session_id

    @channel.post("/v1/sessions", status_code=status.HTTP_201_CREATED)
    async def create_session(http: Request, body: Annotated[Any, Body()]) -> dict[str, Any]:
        request = _parsed(body, SessionCreation)
        creator = (
            SessionCreator.CHANNEL
            if http.state.submitted_by == "channel"
            else SessionCreator.OPERATOR
        )
        return session_view(await sessions.create(request.target, created_by=creator))

    @api.get("/v1/sessions")
    async def list_sessions(
        status_filter: Annotated[str | None, Query(alias="status")] = None,
    ) -> dict[str, Any]:
        found = await sessions.list(status_filter)
        return {"sessions": [session_view(record) for record in found]}

    @channel_sessions.get("/v1/sessions/{session_id}")
    async def get_session(session_id: str) -> dict[str, Any]:
        record = await sessions.get(checked(session_id))
        turns = await asyncio.to_thread(sessions.store.turns, session_id)
        # 이어받는 세션은 created_by 를 물려받는다 — 채널 토큰이 이미 읽는 세션의 id 만 드러난다
        carried = await asyncio.to_thread(sessions.store.get, carry_id(session_id))
        return {
            **session_view(record),
            "turns": turns_view(turns),
            "carried_to": None if carried is None else carried.session_id,
        }

    @channel_sessions.post(
        "/v1/sessions/{session_id}/messages", status_code=status.HTTP_202_ACCEPTED
    )
    async def post_message(session_id: str, body: Annotated[Any, Body()]) -> dict[str, Any]:
        checked(session_id)
        message = _parsed(body, SessionMessage)
        outcome = await sessions.post(session_id, message)
        return {
            "session_id": outcome.session_id,
            "seq": outcome.seq,
            "result": outcome.result,
            "run_id": outcome.run_id or None,
        }

    @api.post("/v1/sessions/{session_id}/close")
    async def close_session(session_id: str) -> dict[str, Any]:
        return session_view(await sessions.close_session(checked(session_id)))


def _mount_direct(api: APIRouter, direct: DirectDispatcher) -> None:
    """그래프 밖 단독 태스크 (02 Direct Requests, #396) — run 저장소에 남지 않는다."""

    @api.post("/v1/agents/{name}/invoke")
    async def invoke_direct(
        name: str, body: Annotated[Any, Body()], deployment: str | None = None
    ) -> DirectInvokeResult:
        """동기 실행 — 응답 전에는 id 를 모르므로 실행 중 steer 는 `/stream` 으로.

        ``?deployment=`` 는 같은 에이전트를 여러 배포가 띄울 때 고르는 선택자다 (#476).
        """
        task = _prepared(direct, name, body, deployment)
        log.info(
            "direct task submitted",
            agent=task.agent,
            run_id=task.run_id,
            task_id=task.task_id,
            submitted_by="operator",
        )
        result = await direct.invoke(task)
        return DirectInvokeResult.model_validate(
            {
                **result.model_dump(),
                "task_id": task.task_id,
                "run_id": task.run_id,
                "agent": task.agent,
            }
        )

    @api.post("/v1/agents/{name}/stream")
    async def stream_direct(
        name: str, body: Annotated[Any, Body()], deployment: str | None = None
    ) -> StreamingResponse:
        """SSE 중계 — id 는 본문보다 먼저 응답 헤더로 알린다. ``?deployment=`` 는 invoke 와 같다."""
        task = _prepared(direct, name, body, deployment)
        # 헤더로 id 를 알리기 전에 진행 중으로 — 헤더 직후의 취소 · steer 가 NF_001 이 되지 않게
        direct.track(task)
        return _RelayResponse(
            direct.stream(task),
            headers={RUN_HEADER: task.run_id, TASK_HEADER: task.task_id},
            release=lambda: direct.close_unstarted(task),
        )


class AgentSteerRequest(BaseModel):
    """`/v1/agents/{name}/steer` 본문 (#937)."""

    # 오타 난 키(``ref``)를 무시하면 지시가 다른 실행으로 간다
    model_config = ConfigDict(extra="forbid")

    text: str
    by: str = DEFAULT_STEERED_BY
    """감사용 이름 — **호출자의 주장**이다. 인증된 신원이 아니다."""
    task: str | None = None
    """agentd 가 발급한 실행 ``ref`` — 생략하면 진행 중 태스크가 하나일 때만 간다."""


CANDIDATE_FIELDS = ("ref", "task_id", "source", "run_id", "node_id", "a2a_caller")
"""모호한 steer 의 ``details.tasks`` 에 싣는 필드 — 고를 수 있을 만큼만."""


def _mount_agent_tasks(api: APIRouter, tasks: ReplicaTasks) -> None:
    """에이전트 단위 진행 중 태스크 조회 · 개입 (02 Steering 9, #937) — 운영자 토큰만 닿는다."""

    @api.get("/v1/tasks")
    async def list_all_tasks() -> dict[str, Any]:
        """배포된 (배포, 에이전트) 쌍마다 따로 묻고 평평하게 합친다 — 한 쌍의 실패는 건너뛴다."""
        pairs = tasks.deployed()
        listings = await asyncio.gather(*(_listing_or_error(tasks, dep, n) for dep, n in pairs))
        merged: dict[str, list[dict[str, Any]]] = {
            "tasks": [],
            "unreachable": [],
            "agentd_outdated": [],
            "skipped": [],
        }
        for (dep, name), listing in zip(pairs, listings, strict=True):
            if isinstance(listing, str):
                # "태스크 없음" 과 "묻지 못함" 을 가르게 — 코드만 싣는다 (메시지 · details 없음)
                merged["skipped"].append(
                    {"agent": name, "deployment_id": dep, "error_code": listing}
                )
                continue
            for key, items in listing.model_dump(mode="json").items():
                merged[key].extend({**item, "agent": name} for item in items)
        return merged

    @api.get("/v1/agents/{name}/tasks")
    async def list_agent_tasks(name: str, deployment: str | None = None) -> dict[str, Any]:
        """그 에이전트의 레플리카 전부에 묻는다 — ``?deployment=`` 는 direct 와 같은 선택자다."""
        listing = await tasks.list_tasks(name, deployment=deployment)
        return {"agent": name, **listing.model_dump(mode="json")}

    @api.post(AGENT_STEER_ROUTE, status_code=status.HTTP_202_ACCEPTED)
    async def steer_agent(
        name: str, body: Annotated[Any, Body()], deployment: str | None = None
    ) -> dict[str, Any]:
        """Queue an operator instruction for one running task of the agent.

        **접수이지 반영이 아닙니다** — 결말은 ``GET /v1/agents/{name}/steers/{steer_id}`` 로 봅니다.
        ``task`` 를 생략하면 진행 중 태스크가 정확히 하나이고 모든 레플리카가 답했을 때만
        그리로 갑니다.
        """
        target = _agent_target(name, deployment)
        request = _agent_steer_request(body, target)
        steer_id = uuid4().hex
        audit: dict[str, Any] = {
            **target,
            "steer_id": steer_id,
            "steered_by": request.by,
            "text_chars": len(request.text),
            **({"ref": request.task} if request.task is not None else {}),
        }
        try:
            ref = request.task
            if ref is None:
                chosen = await _only_task(tasks, name, deployment)
                ref = chosen.ref
                # 거절 줄도 이 시점에 확정된 대상을 싣는다 — runtime 이 거절해도 남게
                audit.update(
                    ref=ref,
                    deployment_id=chosen.deployment_id,
                    replica=chosen.replica,
                    **(
                        {"task_id": chosen.task_id}
                        if identifier_problem(chosen.task_id) is None
                        else {}
                    ),
                )
            receipt = await tasks.steer(
                name, ref, request.text, by=request.by, steer_id=steer_id, deployment=deployment
            )
        except AaestroError as err:
            log.warning("agent steer refused", error_code=str(err.code), **audit)
            raise
        audit.update(
            ref=ref,
            deployment_id=receipt.deployment_id,
            replica=receipt.replica,
            **({"task_id": receipt.task_id} if receipt.task_id is not None else {}),
        )
        if not receipt.supported:
            log.warning("agent steer refused", reason="executor does not support steer", **audit)
            return JSONResponse(  # type: ignore[return-value]
                status_code=status.HTTP_501_NOT_IMPLEMENTED, content={"status": "unsupported"}
            )
        log.info("agent steer queued", **audit)
        return {
            "steer_id": steer_id,
            "agent": name,
            "deployment_id": receipt.deployment_id,
            "replica": receipt.replica,
            "ref": ref,
            "task_id": receipt.task_id,
            "status": "queued",
        }

    @api.get("/v1/agents/{name}/steers/{steer_id}")
    async def agent_steer_record(
        name: str, steer_id: str, deployment: str | None = None
    ) -> dict[str, Any]:
        """개입 레코드 — 답하지 않은 레플리카가 있으면 ``record: null`` (모름) 도 200 이다."""
        lookup = await tasks.steer_record(name, steer_id, deployment=deployment)
        return {"agent": name, **lookup.model_dump(mode="json")}


async def _listing_or_error(tasks: ReplicaTasks, deployment: str, agent: str) -> TaskListing | str:
    """그 쌍의 목록 — 실패하면 에러 코드."""
    try:
        return await tasks.list_tasks(agent, deployment=deployment)
    except AaestroError as err:
        # 레플리카가 다 멈춘 배포 (NF_001) 등 — 다른 에이전트의 목록까지 버리지 않는다
        log.warning(
            "agent task listing skipped",
            agent=agent,
            deployment_id=deployment,
            error_code=str(err.code),
        )
        return str(err.code)
    except Exception as err:  # noqa: BLE001 — 한 쌍의 예외가 gather 를 깨 다른 쌍까지 버리지 않게
        # runtime/tasks.py `_ask` 와 같은 결 — 예외 문자열에는 값이 섞일 수 있어 종류 이름만
        log.warning(
            "agent task listing skipped",
            agent=agent,
            deployment_id=deployment,
            error_code=str(ErrorCode.INTERNAL_001),
            exception_type=type(err).__name__,
        )
        return str(ErrorCode.INTERNAL_001)


def _agent_target(name: str, deployment: str | None) -> dict[str, Any]:
    """경로 이름 · 배포 선택자를 감사 줄에 싣기 전에 거른다 — 틀린 값은 싣지 않는다."""
    if not NAME_PATTERN.fullmatch(name):
        log.warning("agent steer refused", error_code=str(ErrorCode.VAL_002), reason="invalid name")
        raise AaestroError(
            category=ErrorCategory.VALIDATION,
            code=ErrorCode.VAL_002,
            message="invalid agent name",
            details={"field": "name"},
        )
    if deployment is None:
        return {"agent": name}
    problem = identifier_problem(deployment)
    if problem is not None:
        log.warning(
            "agent steer refused",
            agent=name,
            error_code=str(ErrorCode.VAL_002),
            reason=problem.value,
        )
        raise _malformed_identifier("deployment", problem, operation="steer")
    return {"agent": name, "deployment_id": deployment}


def _agent_steer_request(body: Any, target: dict[str, Any]) -> AgentSteerRequest:
    """본문을 읽고 ``by`` · ``task`` 를 감사 줄에 싣기 전에 거른다 (`_steer_request` 와 같은 결)."""
    try:
        request = _parsed(body, AgentSteerRequest)
    except AaestroError as err:
        log.warning(
            "agent steer refused",
            error_code=str(err.code),
            reason="request body failed schema validation",
            **target,
        )
        raise
    issuer = steer_issuer_problem(request.by)
    task = identifier_problem(request.task) if request.task is not None else None
    if issuer is not None:
        reason, error = (
            str(issuer),
            AaestroError(
                category=ErrorCategory.VALIDATION,
                code=ErrorCode.VAL_002,
                message=str(issuer),
                details={"max_by_chars": MAX_STEER_BY_CHARS},
            ),
        )
    elif task is not None:
        reason, error = task.value, _malformed_identifier("task", task, operation="steer")
    else:
        return request
    log.warning(
        "agent steer refused",
        error_code=str(ErrorCode.VAL_002),
        reason=reason,
        text_chars=len(request.text),
        **target,
        **({"steered_by": request.by} if issuer is None else {}),
        **({"ref": request.task} if request.task is not None and task is None else {}),
    )
    raise error


async def _only_task(tasks: ReplicaTasks, agent: str, deployment: str | None) -> ReplicaTask:
    """``task`` 를 생략한 steer 의 대상 — 하나뿐이고 모두 답했을 때만. 일괄 steer 는 없다."""
    listing = await tasks.list_tasks(agent, deployment=deployment)
    silent = len(listing.unreachable) + len(listing.agentd_outdated)
    if len(listing.tasks) == 1 and not silent:
        return listing.tasks[0]
    if not listing.tasks and not silent:
        raise AaestroError(
            category=ErrorCategory.NOT_FOUND,
            code=ErrorCode.NF_001,
            message="agent has no running task",
            agent=agent,
        )
    # 답하지 않은 레플리카가 있으면 보이는 태스크 수와 무관하게 유일하다고 말할 수 없다
    raise AaestroError(
        category=ErrorCategory.VALIDATION,
        code=ErrorCode.VAL_002,
        message="steer target is ambiguous; name one with task",
        agent=agent,
        details={
            "field": "task",
            "reason": "replicas_unanswered" if silent else "ambiguous",
            "tasks": [_candidate(item.model_dump()) for item in listing.tasks],
            "unreachable": len(listing.unreachable),
            "agentd_outdated": len(listing.agentd_outdated),
        },
    )


def _candidate(task: dict[str, Any]) -> dict[str, Any]:
    """agentd 가 준 문자열은 식별자 규칙을 지날 때만 싣는다 — 응답 · 로그를 위조하지 못하게."""
    picked = {
        key: value
        for key in CANDIDATE_FIELDS
        if isinstance(value := task.get(key), str) and identifier_problem(value) is None
    }
    return {**picked, "deployment_id": task["deployment_id"], "replica": task["replica"]}


def _steer_request(
    body: Any,
    *,
    graph: str,
    run_id: str,
    caller_run_id: bool = False,
    audit: Mapping[str, str] | None = None,
) -> SteerRequest:
    """steer 본문을 읽고 감사 줄에 실릴 호출자 문자열을 먼저 거른다 — 로그 · 전달보다 먼저.

    ``by`` · ``node`` 는 감사 로그에 그대로 실린다. agentd 만 거르면 개행 · 제어 문자가 든 값이
    control plane 로그 줄을 먼저 위조한다 (#763). ``by`` 는 agentd 와 같은 규칙, ``node`` 와
    (``caller_run_id`` — 기록 없는 direct 분기) ``run_id`` 는 식별자 규칙이다. 기록이 있는 그래프
    run 의 id 는 저장소에서 찾은 값이라 거르지 않는다. 거절 줄에는 통과한 필드만 싣는다.
    """
    if caller_run_id:
        _refuse_malformed_run_id(run_id, operation="steer", event="run steer refused")
    try:
        request = _parsed(body, SteerRequest)
    except AaestroError as err:
        # 스키마 위반도 감사 줄을 남긴다 — 받은 본문 값은 싣지 않고 사유만
        log.warning(
            "run steer refused",
            graph=graph,
            run_id=run_id,
            error_code=str(err.code),
            reason="request body failed schema validation",
            **(audit or {}),
        )
        raise
    issuer = steer_issuer_problem(request.by)
    node = identifier_problem(request.node) if request.node is not None else None
    if issuer is not None:
        reason, error = (
            str(issuer),
            AaestroError(
                category=ErrorCategory.VALIDATION,
                code=ErrorCode.VAL_002,
                message=str(issuer),
                details={"max_by_chars": MAX_STEER_BY_CHARS},
            ),
        )
    elif node is not None:
        reason, error = node.value, _malformed_identifier("node", node, operation="steer")
    else:
        return request
    log.warning(
        "run steer refused",
        graph=graph,
        run_id=run_id,
        error_code=str(ErrorCode.VAL_002),
        reason=reason,
        text_chars=len(request.text),
        **({"steered_by": request.by} if issuer is None else {}),
        **({"node_id": request.node} if request.node and node is None else {}),
        **(audit or {}),
    )
    raise error


def _malformed_identifier(
    field: str, problem: IdentifierProblem, *, operation: str
) -> AaestroError:
    """식별자 거절 — agentd 의 식별자 거절과 같은 모양, 받은 값은 싣지 않는다 (02 API Rules 3)."""
    return AaestroError(
        category=ErrorCategory.VALIDATION,
        code=ErrorCode.VAL_002,
        message=f"{operation} identifier is malformed",
        details={"field": field, "reason": problem.value},
    )


def _refuse_malformed_run_id(run_id: str, *, operation: str, event: str) -> None:
    """기록 없는 direct 분기의 경로 ``run_id`` 는 호출자 문자열이다 — 식별자 규칙을 먼저 본다.

    틀린 값은 거절 줄 · 응답 어디에도 싣지 않는다 (#763).
    """
    problem = identifier_problem(run_id)
    if problem is None:
        return
    log.warning(
        event,
        graph=DIRECT_GRAPH,
        error_code=str(ErrorCode.VAL_002),
        reason=problem.value,
    )
    raise _malformed_identifier("run_id", problem, operation=operation)


def _direct_not_in_flight() -> AaestroError:
    """끝났거나 · 모르거나 · 다른 control plane 인스턴스의 direct 태스크."""
    return AaestroError(
        category=ErrorCategory.NOT_FOUND,
        code=ErrorCode.NF_001,
        # 받은 run id · node 는 반사하지 않는다 — 진행 중 표에 없는 호출자 문자열이다
        message="direct task is not in flight",
    )


async def _steer_direct(
    direct: DirectDispatcher | None, run_id: str, body: Any
) -> dict[str, Any] | JSONResponse:
    """진행 중 direct 태스크의 steer — 감사 로그는 그래프 run 의 steer 와 같은 필드다."""
    request = _steer_request(body, graph=DIRECT_GRAPH, run_id=run_id, caller_run_id=True)
    steer_id = uuid4().hex
    audit: dict[str, Any] = {
        "graph": DIRECT_GRAPH,
        "run_id": run_id,
        "steer_id": steer_id,
        "steered_by": request.by,
        "text_chars": len(request.text),
        **({"node_id": request.node} if request.node else {}),
    }
    if direct is None or request.node is not None:
        # direct 태스크에는 노드가 없다 — 지정한 노드는 진행 중일 수 없다
        log.warning("run steer refused", error_code=str(ErrorCode.NF_001), **audit)
        raise _direct_not_in_flight()
    try:
        receipt = await direct.steer(run_id, request.text, by=request.by, steer_id=steer_id)
    except AaestroError as err:
        log.warning("run steer refused", error_code=str(err.code), **audit)
        raise
    if not receipt.supported:
        log.warning(
            "run steer refused",
            reason="executor does not support steer",
            agent=receipt.agent,
            **audit,
        )
        return not_driven_here(run_id, f"agent executor does not support steer: {receipt.agent}")
    return {
        "run_id": run_id,
        "node": None,
        "task_id": receipt.task_id,
        "agent": receipt.agent,
        "steer_id": steer_id,
        "status": "queued",
    }


async def _cancel_direct(direct: DirectDispatcher | None, run_id: str) -> dict[str, Any]:
    """진행 중 direct 태스크를 **받은** 레플리카에 취소를 보낸다 — 다시 라우팅하지 않는다.

    접수이지 반영이 아니다: 결과 (``canceled`` / 먼저 끝났으면 ``completed``) 는 원래 invoke ·
    stream 이 정한다. 진행 중 표에서는 빼지 않는다 — invoke · stream 이 끝날 때 뺀다. 스트림을
    에이전트가 아직 추적하지 않으면 (``NF_001``) 디스패처가 취소를 보관한다 — 같은 202 다.
    """
    _refuse_malformed_run_id(run_id, operation="cancel", event="run cancel refused")
    audit: dict[str, Any] = {"graph": DIRECT_GRAPH, "run_id": run_id}
    if direct is None:
        log.warning("run cancel refused", error_code=str(ErrorCode.NF_001), **audit)
        raise _direct_not_in_flight()
    try:
        receipt = await direct.cancel(run_id)
    except AaestroError as err:
        log.warning(
            "run cancel refused",
            error_code=str(err.code),
            **({"agent": err.agent} if err.agent else {}),
            **audit,
        )
        if err.code == ErrorCode.NF_001:
            # 끝났거나 모르는 태스크 — 에이전트 경로를 싣는 클라이언트 문구는 올리지 않는다
            raise _direct_not_in_flight() from err
        raise
    # 전달 로그 (`cancel forwarded to agent`) 는 디스패처가 실제로 닿았을 때 한 번 남긴다
    return {
        "run_id": run_id,
        "task_id": receipt.task_id,
        "agent": receipt.agent,
        "status": "cancel_requested",
    }


__all__ = [
    "AgentSteerRequest",
    "DirectInvokeResult",
    "DirectRequest",
    "RunView",
    "SteerRequest",
    "create_app",
    "unknown_run",
    "view_of",
]
