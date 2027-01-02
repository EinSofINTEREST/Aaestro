"""HTTP surface for the Memory Service.

에이전트는 이 표면을 통해서만 메모리에 닿는다 — **컨테이너에 DB 자격증명을
주지 않기 위해서다** (09 Access Enforcement 1). 저장소 자격증명은 이 프로세스
안에만 있고, 에이전트는 runtime 이 발급한 불투명 토큰만 제시한다.

토큰은 서버가 보관한다: 페이로드를 클라이언트에 넘기면 space 목록과 mode 를
위조할 수 있다.
"""

from __future__ import annotations

import asyncio
import contextvars
import functools
from collections.abc import Callable, Coroutine
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from secrets import compare_digest, token_urlsafe
from typing import TYPE_CHECKING, Annotated, Any

import structlog
from fastapi import FastAPI, Request, Response, status
from fastapi.exception_handlers import http_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import AfterValidator, BaseModel, ConfigDict, Field
from starlette.exceptions import HTTPException as StarletteHTTPException

from aaestro.access.model import target_is_valid
from aaestro.body_limit import BodyCap
from aaestro.core.body_caps import MEMORY_BODY_MAX_BYTES
from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.core.identifiers import identifier_problem
from aaestro.core.manifest import MemoryMode
from aaestro.core.tools import decode_run_header
from aaestro.http_errors import (
    ErrorBoundary,
    request_validation_error,
    status_for,
    unroutable_problem,
)
from aaestro.memory.client import MEMORY_RUN_HEADER, MEMORY_TOKEN_ENV, MEMORY_URL_ENV
from aaestro.memory.curation import preview_curation_pass
from aaestro.memory.entry import MemoryDraft, MemoryFilter
from aaestro.memory.gate import Gate, TokenGate, unauthorized
from aaestro.memory.service import (
    OP_DELETE,
    OP_REINDEX,
    SPACE_REF_PROBLEM,
    SPACES_PROBLEM,
    access_undecided,
    parse_space_ref,
)
from aaestro.memory.store import TombstoneOp
from aaestro.modules.memoryset import MAX_SEARCH_K, ChunkSpec, MemoryKind

if TYPE_CHECKING:
    from collections.abc import Sequence

    from aaestro.decision.client import DecisionClient
    from aaestro.memory.curation import CurationTarget
    from aaestro.memory.entry import MemoryEntry
    from aaestro.memory.index import IndexRegistry
    from aaestro.memory.recall import Recall, ScoredEntry
    from aaestro.memory.service import AccessToken, MemoryService


log = structlog.get_logger(__name__)

ACCESS_DENIED: dict[str, int] = {ErrorCode.MEM_001: status.HTTP_401_UNAUTHORIZED}
"""이 서비스만의 매핑 — 토큰이 안 통한 것과 서버 장애를 클라이언트가 갈라야 한다."""


@dataclass
class TokenRegistry:
    """Opaque memory tokens the service hands out.

    발급한 토큰을 서비스가 기억합니다 — 페이로드를 클라이언트에 넘기면
    space 목록과 mode 를 위조할 수 있습니다.
    """

    _tokens: dict[str, AccessToken] = field(default_factory=dict, init=False)

    def issue(self, access: AccessToken) -> str:
        """Mint an opaque token for one agent's access.

        Args:
            access: The assembled access token.

        Returns:
            The opaque string the agent presents.
        """
        secret = token_urlsafe(32)
        self._tokens[secret] = access
        return secret

    def resolve(self, secret: str | None) -> AccessToken:
        """Look up the access behind a presented token.

        Raises:
            AaestroError: MEMORY/``MEM_001`` if the token is absent or unknown.
        """
        if not secret:
            raise unauthorized("memory token is required")
        access = self._tokens.get(secret)
        if access is None:
            raise unauthorized("memory token is not recognised")
        return access

    def forget(self, secret: str) -> None:
        """토큰을 폐기한다 — 그룹 이동이나 재배포 시 즉시 무효화한다."""
        self._tokens.pop(secret, None)


def _space_ref(value: str) -> str:
    """space 참조의 형식 — 받은 값은 에러에 싣지 않는다 (09 Space References)."""
    try:
        parse_space_ref(value)
    except AaestroError as err:
        raise ValueError(err.message) from None
    return value


SpaceRef = Annotated[str, AfterValidator(_space_ref)]


def _space_problem(err: RequestValidationError) -> tuple[str, str] | None:
    """``space`` · ``spaces`` 형식 거절의 필드와 고정 문구 — 누락 · 모르는 키는 아니다.

    도구 실패로 모델에 가는 것은 message 뿐이라, 일반 문구로는 고칠 수 없다 (02 Loop Rules 8).
    """
    for problem in err.errors():
        if problem["type"] in {"missing", "extra_forbidden"}:
            continue
        match problem["loc"]:
            case ("body", "spaces"):
                return "spaces", SPACES_PROBLEM
            case ("body", "space" | "spaces" as name, *_):
                return name, SPACE_REF_PROBLEM
    return None


def _encodable(value: str) -> str:
    """짝 없는 surrogate 가 든 문자열 거절 — 임베더 · 저장소에서 500 이 되지 않게 입구에서 거른다.

    사유에 받은 값을 싣지 않는다 (codec 의 예외 문자열은 문자를 싣는다).
    """
    try:
        value.encode()
    except UnicodeEncodeError:
        raise ValueError("text is not encodable") from None
    return value


EncodableText = Annotated[str, AfterValidator(_encodable)]


def _no_nul(value: str) -> str:
    """NUL 이 든 문자열 거절 — postgres text 가 받지 않아 저장이 500 이 되지 않게 거른다."""
    if "\x00" in value:
        raise ValueError("text contains a NUL character")
    return value


def _entry_id_shape(value: str) -> str:
    """항목 id 가 식별자 규칙 안인지 — 받은 값은 싣지 않는다 (``supersedes`` 와 같은 규칙)."""
    problem = identifier_problem(value)
    if problem is not None:
        raise ValueError(f"identifier is invalid: {problem.value}")
    return value


class SearchRequest(BaseModel):
    """검색 요청."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    query: EncodableText
    spaces: tuple[SpaceRef, ...] | None = Field(default=None, min_length=1)
    k: int = Field(default=6, ge=1, le=MAX_SEARCH_K)
    filters: MemoryFilter | None = None


class AppendRequest(BaseModel):
    """항목 추가 요청 — 내용만 싣는다.

    ``entry_id`` · ``created_at`` · 출처의 ``agent`` 는 서비스가 발급한다 (#456). 옛 형태 (완성된
    ``MemoryEntry``) 는 모르는 키로 ``VAL_002`` 다 — 조용히 버리지 않는다.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    space: SpaceRef
    entry: MemoryDraft


class ReadRequest(BaseModel):
    """space 훑기 요청."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    space: SpaceRef
    limit: int = 100
    kinds: tuple[MemoryKind, ...] | None = None


class LatestRequest(BaseModel):
    """정정 체인의 최신 항목 요청."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    space: SpaceRef
    entry_id: Annotated[str, AfterValidator(_entry_id_shape)]


MAX_REASON_CHARS = 500
"""운영자 조작 사유의 상한 — 기록에만 남고 로그 · 에러에는 싣지 않는다."""


class TombstoneRequest(BaseModel):
    """운영자의 비활성화 · 복원 요청 — 왜 했는지만 싣는다."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    reason: Annotated[
        EncodableText, AfterValidator(_no_nul), Field(min_length=1, max_length=MAX_REASON_CHARS)
    ]


class ReindexRequest(BaseModel):
    """운영자의 재인덱싱 요청 — space id 는 본문에 싣는다.

    별칭이 `/` · `..` 를 받으므로 경로 조각으로는 모든 space id 에 닿지 못한다 (#1191). 규칙 검사는
    핸들러가 한다 — space 규칙 위반의 거절이 운영자 감사 줄로 남게. 본문 모양 검증의 거절
    (모르는 키 · 타입 · 누락) 은 서비스 전에 답해 감사 줄이 남지 않는다
    (tombstone 과 같은 기존 공백).
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    space: str


OP_CURATION_PREVIEW = "curation_preview"
"""운영자 정리 미리보기의 감사 ``op`` — 거절만 서비스 감사 줄로 남는다 (성공은 control plane)."""

RECORDED_OPS = frozenset({"append", "read", "latest", "search"})
"""감사 · 메트릭을 남기는 경로의 끝 조각 — 09 의 ``op`` 어휘 (``recall`` 은 경로가 아니다)."""


def store_worker() -> ThreadPoolExecutor:
    """저장소 · 색인 · 색인 큐를 만지는 단 하나의 스레드 (#1039).

    셋은 프로세스 메모리 · 연결 하나를 함께 쓰므로 직렬로만 만진다 — 락을 두지 않고 스레드를 하나로
    둔다. 이벤트 루프는 기다리기만 해서, 저장소가 막혀도 ``/v1/health`` 가 답한다.
    """
    return ThreadPoolExecutor(max_workers=1, thread_name_prefix="memory-store")


async def on_worker[T](
    worker: ThreadPoolExecutor, fn: Callable[..., T], /, *args: Any, **kwargs: Any
) -> T:
    """Run ``fn`` on the store worker and wait for it.

    저장소 worker 에서 ``fn`` 을 돌리고 기다린다. 기다리는 쪽이 취소돼도 작업은 끝까지 돈다
    (``shield`` — 저장소 쓰기가 중간에 버려지지 않는다) 그리고 그때의 예외는 여기서 거둔다
    ("never retrieved" 경고가 새지 않게). contextvars (structlog 바인딩) 는 복사해 넘긴다.
    """
    call = functools.partial(contextvars.copy_context().run, fn, *args, **kwargs)
    job = asyncio.get_running_loop().run_in_executor(worker, call)
    job.add_done_callback(lambda done: done.cancelled() or done.exception())
    return await asyncio.shield(job)


def _bearer(request: Request) -> str | None:
    """Authorization 헤더의 Bearer 토큰 — 없거나 형식이 다르면 None."""
    header = request.headers.get("authorization", "")
    prefix = "bearer "
    return header[len(prefix) :] if header.lower().startswith(prefix) else None


def create_app(
    service: MemoryService,
    recall: Recall,
    tokens: TokenRegistry | None,
    *,
    indexer: IndexRegistry | None = None,
    chunk: ChunkSpec | None = None,
    gate: Gate | None = None,
    admin_token: str | None = None,
    worker: ThreadPoolExecutor | None = None,
    curation_targets: Sequence[CurationTarget] = (),
    decision: DecisionClient | None = None,
) -> FastAPI:
    """Build the Memory Service HTTP app.

    메모리 서비스의 HTTP 표면을 만듭니다.

    Args:
        service: The framework-side memory gateway.
        recall: Hybrid search over the space indexes.
        tokens: Opaque token registry — ``gate`` 가 없을 때의 입구.
        indexer: Index registry the write path feeds — 없으면 저장만 하고
            색인하지 않습니다 (읽기 전용 배치용).
        chunk: Chunking policy for indexed entries.
        gate: 입구 — 레지스트리 판정을 쓰려면 ``RegistryGate`` 를 넘긴다.
        admin_token: 운영자 관리 라우트 (``/v1/admin``) 의 자격 — 에이전트 신원과 따로다.
            없으면 관리 라우트는 누구에게도 열리지 않는다.
        worker: 저장소 · 색인 호출을 돌릴 단일 스레드 (``store_worker``). 없으면 앱이 하나 만든다 —
            어느 쪽이든 ``app.state.memory_worker`` 에 실려 색인 루프가 같은 것을 쓴다. 앱이 만든
            worker 는 앱이 닫지 않는다 (``_run`` 밖의 테스트용 앱은 유휴 스레드 하나가 남는다).
        curation_targets: 정리 대상 space — 운영자 미리보기 (``/v1/admin/curation/preview``) 가
            이 밖의 space 를 ``NF_001`` 로 답한다.
        decision: 정리 질문을 묻는 결정 클라이언트 — 없으면 미리보기는 ``unavailable`` 이다.

    Returns:
        The FastAPI application.
    """
    spec = chunk or ChunkSpec()
    # shortcut: 긴 drain (임베딩 호출) 뒤에 검색 · append 가 줄을 선다,
    # 색인 지연이 응답 지연으로 보이면 drain 만 저장소와 나눈다
    pool = worker or store_worker()
    if gate is None:
        if tokens is None:
            raise ValueError("memory service needs either issued tokens or a gate")
        gate = TokenGate(tokens)
    entrance: Gate = gate
    # API 문서 경로는 닫는다 — 무인증 호출자가 스키마(필드 · 상한)를 열거하지 못하게 (#450)
    # redirect_slashes 도 닫는다 — 기본값이면 무인증 호출자가 `/v1/search/` 로 307 을 받아
    # 정식 경로의 존재를 알게 된다 (인증 게이트는 라우트가 매칭된 뒤에야 돈다)
    app = FastAPI(
        title="Aaestro Memory Service",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        redirect_slashes=False,
    )
    # 색인 루프 (``__main__._run``) 도 이 worker 를 쓴다 — 출처가 하나라야 drain 이 직렬이다
    app.state.memory_worker = pool
    app.add_middleware(BodyCap, limit=MEMORY_BODY_MAX_BYTES)
    # 처리하지 못한 예외의 최상위 경계 — 끊김은 조용히, 나머지는 INTERNAL_001 (#874 · #980)
    app.add_middleware(
        ErrorBoundary,
        event="unhandled exception in memory service",
        message="unhandled error in memory service",
    )

    # 무인증은 이 라우트 하나뿐이다 — route_class 를 바꾸기 **전에** 등록해 AdmitFirstRoute 를
    # 타지 않게 한다 (의도). 프로세스가 응답하는지만 말하고 저장소 · 레지스트리 상태는 싣지 않는다
    @app.get("/v1/health")
    async def health() -> dict[str, str]:
        """Liveness only — no token, no store or registry state."""
        return {"status": "ok"}

    class OperatorFirstRoute(APIRoute):
        """본문을 읽기 전에 운영자 자격을 확인하는 라우트 (#1031).

        에이전트 신원 (``entrance``) 은 보지 않는다 — 에이전트 토큰은 레지스트리 모드에서도 토큰
        모드에서도 운영자 자격이 아니다. 자격이 설정되지 않았거나 다르면 같은 ``MEM_001`` 이다.
        """

        def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
            parse_and_run = super().get_route_handler()

            async def operator_then_run(request: Request) -> Response:
                presented = _bearer(request)
                if not presented:
                    raise unauthorized("operator credential is required")
                # 자격이 없는 서비스도 같은 거절 — 관리 라우트가 닫혔는지 드러내지 않는다
                if not admin_token or not compare_digest(presented.encode(), admin_token.encode()):
                    raise unauthorized("operator credential is not recognised")
                # 자격 확인 뒤, 파싱 전에 읽는다 — 상한을 넘으면 BodyCap 이 413 (02 API Rules 7)
                await request.body()
                return await parse_and_run(request)

            return operator_then_run

    def operator_target(entry_id: str, *, op: str) -> str:
        """경로의 항목 id 를 식별자 규칙으로 거른다 — 받은 값은 싣지 않는다."""
        problem = identifier_problem(entry_id)
        if problem is not None:
            refused = AaestroError(
                category=ErrorCategory.VALIDATION,
                code=ErrorCode.VAL_002,
                message="entry id is not a valid identifier",
                details={"field": "entry_id", "reason": str(problem)},
            )
            service.refuse_operator(op=op, error=refused)
            raise refused
        return entry_id

    def forget(space: str, entry_id: str) -> None:
        """지운 항목을 색인 · 색인 큐에서도 뺀다 — 남으면 hit 이 되어 돌아온다."""
        targets = [recall.indexes]
        if indexer is not None and indexer.indexes is not recall.indexes:
            targets.append(indexer.indexes)
        for indexes in targets:
            index = indexes.get(space)
            if index is not None:
                index.remove(entry_id)
        if indexer is None:
            return
        indexer.queue.pending = [
            item for item in indexer.queue.pending if item[0].entry_id != entry_id
        ]

    # 정리 루프의 유예 뒤 삭제 (``__main__._run``) 도 같은 색인 정리를 쓴다
    app.state.memory_forget = forget

    def tombstone(entry_id: str, op: TombstoneOp, reason: str) -> str:
        """비활성화 · 복원 — 거른 id 와 기록을 worker 작업 하나로 (감사 줄 순서가 그대로다)."""
        return service.tombstone(operator_target(entry_id, op=op), op=op, reason=reason)

    # 관리 라우트는 에이전트 신원 확인을 타지 않는다 — route_class 를 잠시 운영자 쪽으로 둔다
    app.router.route_class = OperatorFirstRoute

    @app.post("/v1/admin/entries/{entry_id}/deactivate")
    async def deactivate(entry_id: str, request: TombstoneRequest) -> dict[str, str]:
        """Hide one entry from search, recall, read and latest until restored."""
        op = TombstoneOp.DEACTIVATE
        space = await on_worker(pool, tombstone, entry_id, op, request.reason)
        return {"entry_id": entry_id, "space": space, "state": str(TombstoneOp.DEACTIVATE)}

    @app.post("/v1/admin/entries/{entry_id}/restore")
    async def restore(entry_id: str, request: TombstoneRequest) -> dict[str, str]:
        """Make a deactivated entry visible again."""
        op = TombstoneOp.RESTORE
        space = await on_worker(pool, tombstone, entry_id, op, request.reason)
        return {"entry_id": entry_id, "space": space, "state": str(TombstoneOp.RESTORE)}

    @app.delete("/v1/admin/entries/{entry_id}")
    async def delete(entry_id: str) -> dict[str, str]:
        """Remove one entry for good — from the store and from its space index."""
        space = await on_worker(
            pool, lambda: service.delete(operator_target(entry_id, op=OP_DELETE), forget=forget)
        )
        return {"entry_id": entry_id, "space": space, "state": "deleted"}

    def reindex(space: str) -> int:
        """space 하나를 저장된 항목 전부로 다시 색인한다 — 스냅샷 · 빌드 · 교체가 한 worker 작업."""
        if not target_is_valid(space):
            refused = AaestroError(
                category=ErrorCategory.VALIDATION,
                code=ErrorCode.VAL_002,
                message="space id is not a valid identifier",
                details={"field": "space"},
            )
            service.refuse_operator(op=OP_REINDEX, error=refused)
            raise refused

        if indexer is None:
            # 색인을 끈 서비스 — space 가 있든 없든 다시 만들 임베더가 없다 (감사는 서비스가 남긴다)
            return service.reindex(space, rebuild=None, indexed=False)
        registry = indexer

        def rebuild(entries: list[MemoryEntry]) -> int:
            # 서비스의 현재 임베더로 다시 만든다 — 모델 교체는 설정 변경 + 재시작의 warm-up 몫이다
            rebuilt = registry.reindex(space, entries, spec, embedder=registry.embedder)
            if recall.indexes is not registry.indexes:
                recall.indexes[space] = rebuilt
            return len(rebuilt.entry_ids)

        indexed = space in recall.indexes or space in registry.indexes
        return service.reindex(space, rebuild=rebuild, indexed=indexed)

    @app.post("/v1/admin/reindex")
    async def reindex_space(request: ReindexRequest) -> dict[str, str | int]:
        """Rebuild one space's index from every stored entry with the current embedder."""
        entries = await on_worker(pool, reindex, request.space)
        return {"space": request.space, "entries": entries}

    curated = {t.space: t for t in curation_targets}

    async def on_pool[T](fn: Callable[..., T], /, *args: Any, **kwargs: Any) -> T:
        return await on_worker(pool, fn, *args, **kwargs)

    @app.post("/v1/admin/curation/preview")
    async def curation_preview(request: ReindexRequest) -> dict[str, Any]:
        """Show what one curation pass would judge and deactivate — records nothing (#1238)."""
        target = curated.get(request.space)
        if target is None:
            refused = (
                AaestroError(
                    category=ErrorCategory.VALIDATION,
                    code=ErrorCode.VAL_002,
                    message="space id is not a valid identifier",
                    details={"field": "space"},
                )
                if not target_is_valid(request.space)
                else AaestroError(
                    category=ErrorCategory.NOT_FOUND,
                    code=ErrorCode.NF_001,
                    message="memory space is not curated",
                    details={"field": "space"},
                )
            )
            service.refuse_operator(op=OP_CURATION_PREVIEW, error=refused)
            raise refused
        return await preview_curation_pass(service.store, decision, target, run=on_pool)

    class AdmitFirstRoute(APIRoute):
        """본문을 읽기 전에 신원부터 확인하는 라우트 (#450).

        FastAPI 는 의존성보다 먼저 본문을 읽고 JSON 을 파싱하므로, ``Depends`` 로는 깨진 JSON ·
        UTF-8 본문이 인증보다 먼저 거절된다. 라우트 핸들러를 감싸 신원 확인(``admit``)을 가장
        앞에 둔다 — 신원이 없으면 본문 내용과 무관하게 같은 ``MEM_001`` 이다. space 별 판정
        (``narrow``)은 본문의 space 목록이 필요하므로 라우트 안에 남는다.
        """

        def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
            parse_and_run = super().get_route_handler()

            async def admit_then_run(request: Request) -> Response:
                presented = _bearer(request)
                header = request.headers.get(MEMORY_RUN_HEADER)
                run_id = decode_run_header(header) if header is not None else None
                problem = (
                    "not_percent_encoded"
                    if header is not None and run_id is None
                    else identifier_problem(run_id)
                    if run_id is not None
                    else None
                )
                # 신원이 먼저다 — 헤더가 틀려도 신원이 없으면 같은 MEM_001 (09 Access Enforcement 7)
                declared = await entrance.admit(presented, None if problem else run_id)
                if problem is not None:
                    op = request.url.path.rsplit("/", 1)[-1]
                    # 연산 어휘 (09 메트릭 op) 밖의 경로 (``GET /v1/spaces``) 는 원래 감사 ·
                    # 메트릭을 남기지 않는다 — 거절도 같다
                    if op in RECORDED_OPS:
                        await on_worker(pool, service.record_malformed, declared, op=op)
                    raise AaestroError(
                        category=ErrorCategory.VALIDATION,
                        code=ErrorCode.VAL_002,
                        message="run header is not a valid identifier",
                        agent=declared.agent,
                        details={"field": MEMORY_RUN_HEADER, "reason": str(problem)},
                    )
                request.state.presented = presented
                request.state.declared = declared
                await request.body()
                return await parse_and_run(request)

            return admit_then_run

    app.router.route_class = AdmitFirstRoute

    @app.exception_handler(RequestValidationError)
    async def _bad_body(request: Request, err: RequestValidationError) -> JSONResponse:
        """FastAPI 기본 422 는 받은 값을 응답에 되비춘다 — 필드와 사유만 남긴다 (#448).

        신원 확인은 본문 파싱보다 먼저라 여기 온 요청은 신원이 있다 — 검증 거절도 감사 줄 하나다
        (09 Access Enforcement 6).
        """
        declared: AccessToken | None = getattr(request.state, "declared", None)
        op = request.url.path.rsplit("/", 1)[-1]
        # 연산 어휘 (09 메트릭 op) 밖의 경로 (``GET /v1/spaces``) 는 거절도 남기지 않는다
        if declared is not None and op in RECORDED_OPS:
            await on_worker(pool, service.record_malformed, declared, op=op)
        problem = request_validation_error(err)
        # 운영자 라우트의 ``space`` 는 참조가 아니라 space id 다 (``declared`` 가 없다)
        if declared is not None and (at := _space_problem(err)) is not None:
            problem = AaestroError(
                category=ErrorCategory.VALIDATION,
                code=ErrorCode.VAL_002,
                message=at[1],
                details={"field": at[0], **problem.details},
            )
        return JSONResponse(
            status_code=status_for(problem), content=problem.payload().model_dump(mode="json")
        )

    @app.exception_handler(StarletteHTTPException)
    async def _unroutable_or_unreadable(request: Request, err: StarletteHTTPException) -> Response:
        """400 (깨진 UTF-8 등) · 405 도 typed 모양으로 — 기본 ``{"detail"}`` 이 아니다.

        404 · 405 는 라우트 매칭에서 나므로 인증보다 먼저다 — 문서 경로를 닫았으므로 드러나는
        것은 라우트 몇 개의 존재뿐이다 (09 Access Enforcement 7). 값은 싣지 않는다.
        라우트 부재의 404 는 다른 앱과 같이 코드 없는 기본 응답이다 (#494).
        """
        problem = unroutable_problem(err)
        if problem is None:
            return await http_exception_handler(request, err)
        # 신원이 확인된 요청의 본문 거절 (413 · 깨진 UTF-8 400) 도 깨진 JSON 과 같은 감사 줄 하나다.
        # 운영자 라우트는 ``declared`` 가 없어 깨진 JSON 처럼 남기지 않는다
        declared: AccessToken | None = getattr(request.state, "declared", None)
        op = request.url.path.rsplit("/", 1)[-1]
        # 연산 어휘 (09 메트릭 op) 밖의 경로 (``GET /v1/spaces``) 는 거절도 남기지 않는다
        if declared is not None and op in RECORDED_OPS:
            await on_worker(pool, service.record_malformed, declared, op=op)
        return JSONResponse(
            status_code=err.status_code,
            content=problem.payload().model_dump(mode="json"),
            headers=err.headers,
        )

    @app.exception_handler(AaestroError)
    async def _structured(_request: Request, err: AaestroError) -> JSONResponse:
        """구조화 에러를 상태코드로 옮긴다 — 매핑은 공용 규칙을 따른다 (#234).

        접근 거부(``MEM_001``)만 **401** 로 덮는다: 이 서비스는 불투명 토큰으로
        접근을 가르므로, 클라이언트가 "토큰이 안 통했다" 와 "서버가 아프다" 를
        구분해야 재시도 판단이 갈린다 (09 Access Enforcement).
        """
        http_status = status_for(err, overrides=ACCESS_DENIED)
        return JSONResponse(status_code=http_status, content=err.payload().model_dump(mode="json"))

    async def granted(
        request: Request, refs: list[str] | None, *, write: bool
    ) -> tuple[AccessToken, list[str]]:
        """확인된 신원 → 지금 닿을 수 있는 권한, 그리고 대상 참조.

        신원은 ``AdmitFirstRoute`` 가 본문을 읽기 전에 이미 확인했다.

        참조를 지정하지 않으면 선언 · 상속 space 중 지금 허용된 것만 대상이다 — 회수된 space 하나가
        검색 전체를 실패시키지 않는다. 지정했으면 거부된 참조가 그대로 ``MEM_001`` 로, 판정하지
        못한 참조는 ``ACC_002`` 로 간다.
        """
        declared: AccessToken = request.state.declared
        presented: str | None = request.state.presented
        wanted = refs if refs is not None else [s.ref for s in declared.spaces]
        narrowed = await entrance.narrow(presented or "", declared, wanted, write=write)
        if refs is None:
            wanted = [s.ref for s in narrowed.spaces]
        return narrowed, wanted

    @app.post("/v1/search")
    async def search(request: SearchRequest, http_request: Request) -> list[dict[str, Any]]:
        """Search the spaces this agent may read.

        선언되지 않은 space 요청은 참조 해석에서 ``MEM_001`` 로 거부됩니다.
        """
        # 같은 참조를 두 번 넘겨도 한 번만 본다 — 한 호출이 한 결과다 (in-process 와 같다)
        named = None if request.spaces is None else list(dict.fromkeys(request.spaces))
        token, refs = await granted(http_request, named, write=False)

        def run() -> list[ScoredEntry]:
            resolved = service.searchable(token, refs)
            try:
                found = recall.search(
                    request.query,
                    spaces=resolved,
                    k=request.k,
                    kinds=request.filters.kinds if request.filters else None,
                    tags=request.filters.tags if request.filters else None,
                )
            except AaestroError:
                service.record_search(token, refs, status="failed")
                raise
            service.record_search(token, refs)
            return token.named(found)

        found = await on_worker(pool, run)
        return [
            {
                "entry": scored.entry.model_dump(mode="json"),
                "space": scored.space,
                "score": scored.score,
            }
            for scored in found
        ]

    @app.post("/v1/append")
    async def append(request: AppendRequest, http_request: Request) -> dict[str, Any]:
        """rw 권한이 있는 space 에만 추가합니다.

        색인은 **저장과 분리된 큐**로 넘깁니다 (09 Write Path) — 여기서
        embedding 을 기다리면 append 지연이 모델 호출만큼 길어집니다.
        """
        token, _ = await granted(http_request, [request.space], write=True)

        def run() -> MemoryEntry:
            stored = service.append(token, request.space, request.entry)
            if indexer is not None:
                # 저장만 하고 색인하지 않으면 그 기억은 검색에서 영원히 사라진다
                indexer.submit(stored, spec)
            return stored

        stored = await on_worker(pool, run)
        return stored.model_dump(mode="json")

    @app.post("/v1/read")
    async def read(request: ReadRequest, http_request: Request) -> list[dict[str, Any]]:
        """선언된 space 를 최신순으로 읽습니다 — 검색 없이 훑는 창구."""
        token, _ = await granted(http_request, [request.space], write=False)
        found = await on_worker(
            pool, service.read, token, request.space, limit=request.limit, kinds=request.kinds
        )
        return [entry.model_dump(mode="json") for entry in found]

    @app.post("/v1/latest")
    async def latest(request: LatestRequest, http_request: Request) -> dict[str, Any] | None:
        """``supersedes`` 체인의 최신 항목 — 정정된 기억을 그대로 읽지 않기 위해서."""
        token, _ = await granted(http_request, [request.space], write=False)
        found = await on_worker(pool, service.latest, token, request.space, request.entry_id)
        return found.model_dump(mode="json") if found is not None else None

    @app.get("/v1/spaces")
    async def spaces(http_request: Request, modes: bool = True) -> list[dict[str, str]]:
        """이 토큰이 닿을 수 있는 space — 에이전트가 자기 범위를 확인한다.

        광고하는 mode 는 **실제 권한**이다 (`may_write`). global 은 권한이
        `writers` 에서 나오고 `mode` 는 기본값 rw 로 남으므로, `mode` 를 그대로
        내보내면 쓸 수 없는 space 가 rw 로 보인다 — 에이전트가 그것을 믿고
        쓰기를 시도하면 401 을 받는다.

        ``modes=false`` 는 읽기 판정만 묻고 mode 를 싣지 않는다 — 참조만 쓰는 호출자 (agentd) 가
        태스크마다 하지 않은 쓰기의 거부를 로그 · 메트릭에 남기지 않게 (#1324).

        허용된 것이 없고 판정하지 못한 것이 있으면 검색과 같이 ``ACC_002`` 다 (#1319).
        """
        readable, refs = await granted(http_request, None, write=False)
        if not readable.spaces and readable.undecided:
            raise access_undecided(agent=readable.agent)
        if not modes:
            return [{"space": s.ref, "scope": str(s.scope)} for s in readable.spaces]
        writable, _ = await granted(http_request, refs, write=True)
        can_write = {s.ref for s in writable.spaces if s.may_write(writable.agent)}
        return [
            {
                "space": space.ref,
                "scope": str(space.scope),
                "mode": str(MemoryMode.RW if space.ref in can_write else MemoryMode.RO),
            }
            for space in readable.spaces
        ]

    return app


__all__ = [
    "MAX_REASON_CHARS",
    "MEMORY_TOKEN_ENV",
    "MEMORY_URL_ENV",
    "AppendRequest",
    "LatestRequest",
    "ReadRequest",
    "ReindexRequest",
    "SearchRequest",
    "TokenRegistry",
    "TombstoneRequest",
    "create_app",
    "on_worker",
    "store_worker",
]
