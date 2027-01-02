"""HTTP-backed memory access for agents — the client side of the Memory Service.

에이전트 컨테이너는 이 클라이언트로만 메모리에 닿는다 — **DB 자격증명은
컨테이너에 들어가지 않는다** (09 Access Enforcement 1). 접근 범위는 runtime 이
발급한 불투명 토큰이 정하므로, 클라이언트는 자기 권한을 알 필요가 없다.

이 모듈은 agentd 가 import 한다 — 서버 코드(store · service · gate …)를 끌어오지 않는다.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import httpx
from pydantic import ValidationError

from aaestro.core.agent import DIRECT_RUN_PREFIX
from aaestro.core.body_caps import MEMORY_BODY_MAX_BYTES, refuse_oversized
from aaestro.core.errors import (
    AaestroError,
    AaestroErrorPayload,
    ErrorCategory,
    ErrorCode,
    raise_detached,
    require_encodable,
)
from aaestro.core.identifiers import target_is_valid
from aaestro.core.startup import bearer_headers, refuse_unsendable_credential
from aaestro.core.tools import encode_run_header
from aaestro.memory.entry import MemoryEntry, draft_from, search_filter_from
from aaestro.memory.recall import (
    ScoredEntry,
    apply_budget,
    render_context,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence

    from aaestro.modules.memoryset import RecallSpec

MEMORY_TOKEN_ENV = "AAESTRO_MEMORY_TOKEN"  # noqa: S105 — env 키 이름이지 값이 아니다
MEMORY_URL_ENV = "AAESTRO_MEMORY_URL"
"""agentd 가 서비스에 닿기 위해 받는 값 — secrets 와 같은 주입 경로다."""
MEMORY_ADMIN_TOKEN_ENV = "AAESTRO_MEMORY_ADMIN_TOKEN"  # noqa: S105 — env 이름이지 값이 아니다
"""운영자 관리 라우트의 자격 (#1031) — 비어 있거나 없으면 닫혀 있다. 운영자 CLI 도 읽는다."""
MEMORY_RUN_HEADER = "X-Aaestro-Run"
"""요청이 속한 graph run — 비밀이 아니라 run space 를 고르는 선택자다 (#609).

닿는지는 서비스가 레지스트리에 묻는다."""
MEMORY_TOKENS_PATH_ENV = "AAESTRO_MEMORY_TOKENS_PATH"
"""memory 서비스가 에이전트 토큰을 내놓는 파일 — 오케스트레이터가 읽어 에이전트에 나눠 준다."""

DEFAULT_TIMEOUT_S = 30.0


MAX_REPORTED_PROBLEMS = 10
"""형식 거절 하나에서 옮기는 위치 수의 상한 — 본문이 길어도 에러가 그만큼 길어지지 않는다."""

MAX_MESSAGE_CHARS = 500
MAX_DETAIL_KEYS = 16
MAX_DETAIL_CHARS = 200
"""복원하는 payload 의 상한 — 응답 본문의 크기가 에러 · 로그의 크기가 되지 않게 한다."""

INVALID_REQUEST_STATUSES = frozenset({400, 422})
DENIED_STATUSES = frozenset({401, 403})
TRANSIENT_STATUSES = frozenset({408, 429})
SERVER_ERROR_FLOOR = 500


def _service_error(response: httpx.Response, *, agent: str | None) -> AaestroError:
    """서비스의 실패 응답을 구조화 에러로 옮긴다.

    서비스가 에러 payload 로 답했으면 **검증한 뒤 복원한다** — 상태 코드만 보고 다시 분류하면
    서버가 정한 code · category 가 사라져 호출자의 잘못 (4xx) 이 장애로 보인다. 다만 응답은
    네트워크 너머에서 온 것이다 (프록시, 오설정 URL 의 다른 서비스): 아는 code 만 받고, 글과
    details 는 상한 안에서만 옮기고, ``agent`` · ``task_id`` 는 본문 것을 쓰지 않는다.

    payload 가 아닌 응답 (프레임워크의 형식 거절, 프록시의 오류 페이지) 은 상태 코드로 가른다.
    그때 본문의 글은 싣지 않는다 — 형식 거절의 본문은 거절된 입력을 되돌려 준다.
    """
    status = response.status_code
    body = _json(response)
    payload = _error_payload(body)
    if payload is not None:
        return AaestroError(
            category=payload.category,
            code=payload.code,
            message=payload.message[:MAX_MESSAGE_CHARS],
            agent=agent,
            # 4xx 는 호출자가 고쳐야 하는 것이다 — 본문이 다시 걸라고 해도 같은 요청은 같은 답이다
            retryable=payload.retryable and status >= SERVER_ERROR_FLOOR,
            details=_bounded(payload.details),
        )
    return _by_status(status, body, agent=agent)


def _by_status(status: int, body: Any, *, agent: str | None) -> AaestroError:
    """payload 없는 실패를 상태 코드로 가른다."""
    if status in INVALID_REQUEST_STATUSES:
        return AaestroError(
            category=ErrorCategory.VALIDATION,
            code=ErrorCode.VAL_002,
            message="memory service rejected the request",
            agent=agent,
            details={"status": status, "problems": _problems(body)},
        )
    if status in DENIED_STATUSES:
        return AaestroError(
            category=ErrorCategory.MEMORY,
            code=ErrorCode.MEM_001,
            message="memory service denied the request",
            agent=agent,
            details={"status": status},
        )
    # 그 밖의 4xx (404 · 405 …) 는 요청 형식이 아니라 닿은 곳이 틀린 것이다 (오설정 URL · 프록시) —
    # 호출자 입력의 잘못으로도, 다시 걸면 풀릴 장애로도 읽히면 안 된다
    return AaestroError(
        category=ErrorCategory.MEMORY,
        code=ErrorCode.MEM_004,
        message="memory service failed",
        agent=agent,
        retryable=status >= SERVER_ERROR_FLOOR or status in TRANSIENT_STATUSES,
        details={"status": status},
    )


def _error_payload(body: Any) -> AaestroErrorPayload | None:
    """본문이 **이 프레임워크의** 에러 payload 인지 — 아니면 None.

    모양만 맞는 본문은 받지 않는다: ``code`` 가 아는 코드여야 한다 (``category`` 는 모델이 enum
    으로 검증한다).
    """
    if not isinstance(body, dict):
        return None
    try:
        payload = AaestroErrorPayload.model_validate(body)
    except ValidationError:
        return None
    if payload.code not in KNOWN_CODES:
        return None
    return payload


KNOWN_CODES = frozenset(code.value for code in ErrorCode)


def _bounded(details: dict[str, Any]) -> dict[str, Any]:
    """payload 의 details 에서 짧은 스칼라 항목만 옮긴다 — 중첩 값과 긴 글은 버린다."""
    kept: dict[str, Any] = {}
    for key, value in details.items():
        if len(kept) >= MAX_DETAIL_KEYS:
            break
        if len(key) > MAX_DETAIL_CHARS:
            continue
        if isinstance(value, str) and len(value) > MAX_DETAIL_CHARS:
            continue
        if value is None or isinstance(value, str | int | float | bool):
            kept[key] = value
    return kept


def _json(response: httpx.Response) -> Any:
    """응답 본문을 JSON 으로 읽는다 — JSON 이 아니면 None."""
    try:
        return response.json()
    except ValueError:
        return None


def _problems(body: Any) -> list[dict[str, str]]:
    """형식 거절 본문에서 **필드 위치와 오류 종류만** 뽑는다.

    ``input`` (거절된 값) 과 ``msg`` (값을 인용할 수 있는 글) 는 옮기지 않는다.
    """
    detail = body.get("detail") if isinstance(body, dict) else None
    if not isinstance(detail, list):
        return []
    problems: list[dict[str, str]] = []
    for item in detail[:MAX_REPORTED_PROBLEMS]:
        if not isinstance(item, dict):
            continue
        loc = item.get("loc")
        parts = loc if isinstance(loc, list) else []
        problems.append(
            {
                "loc": ".".join(str(part) for part in parts if isinstance(part, str | int)),
                "type": str(item.get("type", "")),
            }
        )
    return problems


@dataclass
class HttpMemoryAccess:
    """The ``MemoryAccess`` implementation talking to the Memory Service.

    ``AgentContext.memory`` 에 주입되는 클라이언트. 토큰을 헤더로 실어 보내고,
    서비스가 space 경계를 강제합니다.
    """

    base_url: str
    token: str
    client: httpx.AsyncClient | None = None
    timeout_s: float = DEFAULT_TIMEOUT_S
    agent: str | None = None
    """이 클라이언트를 쓰는 에이전트 — 에러의 ``agent`` 에 싣는다 (응답 본문의 것은 쓰지 않는다)."""
    _owned: httpx.AsyncClient | None = field(default=None, init=False, repr=False)

    def _http(self) -> httpx.AsyncClient:
        """요청에 쓸 클라이언트 — 주입하지 않으면 **하나를 만들어 계속 쓴다**.

        요청마다 만들고 닫으면 auto-recall 과 ``memory_search`` 마다 커넥션을 새로 맺는다
        (#321). 만든 것은 이 인스턴스가 소유하고 :meth:`aclose` 가 닫는다.
        """
        if self.client is not None:
            return self.client
        if self._owned is None:
            self._owned = httpx.AsyncClient(
                timeout=self.timeout_s,
                event_hooks={
                    "request": [
                        refuse_oversized(
                            MEMORY_BODY_MAX_BYTES,
                            message="memory request body exceeds the service's limit",
                            agent=self.agent,
                        )
                    ]
                },
            )
        return self._owned

    async def aclose(self) -> None:
        """Close the client this instance created — an injected client stays with its owner.

        스스로 만든 클라이언트만 닫습니다. 주입된 클라이언트는 주입한 쪽이 닫습니다.
        """
        if self._owned is not None:
            await self._owned.aclose()
            self._owned = None

    async def _request(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        *,
        run_id: str | None = None,
    ) -> Any:
        """서비스에 요청하고 실패를 구조화 에러로 옮긴다.

        모든 호출이 이 하나를 지납니다 — 메서드마다 따로 변환하면 한쪽이
        빠져 같은 장애가 어떤 창구를 썼는지에 따라 다른 타입으로 나옵니다.
        ``run_id`` 는 이 요청이 속한 태스크의 run 입니다 — 한 클라이언트를 동시 태스크가 함께 쓰므로
        인스턴스가 아니라 호출이 싣습니다 (#610). ``direct-`` run 은 run 이 아니라 싣지 않습니다.
        """
        http = self._http()
        if run_id is not None and run_id.startswith(DIRECT_RUN_PREFIX):
            run_id = None
        headers = bearer_headers(self.token)
        if run_id is not None:
            try:
                headers[MEMORY_RUN_HEADER] = encode_run_header(run_id)
            # 짝 없는 surrogate — 전송 전 거절, 값은 싣지 않고 체인을 끊는다
            except UnicodeEncodeError:
                raise_detached(
                    AaestroError(
                        category=ErrorCategory.VALIDATION,
                        code=ErrorCode.VAL_002,
                        message="run header is not encodable",
                        agent=self.agent,
                        retryable=False,
                        details={"kind": "not_encodable", "field": MEMORY_RUN_HEADER},
                    )
                )
        # 본문의 짝 없는 surrogate 는 httpx 인코딩에서 날 UnicodeEncodeError 가 된다 (#1328)
        require_encodable(payload, message="memory request is not encodable", agent=self.agent)
        try:
            response = await http.request(
                method,
                f"{self.base_url.rstrip('/')}{path}",
                json=payload,
                headers=headers,
            )
        except httpx.HTTPError as err:
            raise AaestroError(
                category=ErrorCategory.MEMORY,
                code=ErrorCode.MEM_004,
                message="memory service is unreachable",
                retryable=True,
                details={"cause": type(err).__name__},
            ) from err

        if response.status_code >= 400:
            raise _service_error(response, agent=self.agent)
        return response.json()

    async def _post(self, path: str, payload: dict[str, Any], *, run_id: str | None = None) -> Any:
        """POST 요청 — 변환은 ``_request`` 가 맡는다."""
        return await self._request("POST", path, payload, run_id=run_id)

    async def search(self, query: str, **kwargs: Any) -> list[ScoredEntry]:
        """Search the spaces this agent may read.

        접근 범위는 **서비스가** 강제합니다 — 클라이언트가 경계를 다시 구현하면
        두 곳이 갈라집니다.

        Args:
            query: The search text.
            **kwargs: ``spaces`` (참조 목록) / ``k`` / ``filters`` (``MemoryFilter``, 선택 전에
                적용) / ``run_id`` — 그 밖의 키는 ``VAL_002`` 다.
                ``run_id`` 는 이 검색이 속한 태스크의 run 이다. 한 클라이언트를 동시 태스크가
                함께 쓰므로 인스턴스가 아니라 호출이 싣는다 (#610).

        Returns:
            Scored entries, best-first.
        """
        unknown = sorted(set(kwargs) - {"spaces", "k", "filters", "run_id"})
        if unknown:
            # 조용히 버리면 필터를 준 호출이 필터 없이 결과를 받는다 (#748)
            raise AaestroError(
                category=ErrorCategory.VALIDATION,
                code=ErrorCode.VAL_002,
                message="memory search got unknown arguments",
                agent=self.agent,
                details={"unknown_count": len(unknown)},
            )
        payload: dict[str, Any] = {"query": query}
        for key in ("spaces", "k"):
            if key in kwargs and kwargs[key] is not None:
                payload[key] = kwargs[key]
        if kwargs.get("filters") is not None:
            payload["filters"] = search_filter_from(kwargs["filters"], agent=self.agent).model_dump(
                mode="json"
            )

        found = await self._post("/v1/search", payload, run_id=kwargs.get("run_id"))
        return [
            ScoredEntry(
                entry=MemoryEntry.model_validate(item["entry"]),
                score=item["score"],
                space=item["space"],
            )
            for item in found
        ]

    async def recall_for_task(
        self,
        query: str,
        *,
        policy: RecallSpec,
        run_id: str | None = None,
        refine: Callable[[Sequence[ScoredEntry]], Awaitable[Sequence[ScoredEntry]]] | None = None,
    ) -> str:
        """Recall once for a task entry, ready for prompt injection.

        태스크 진입 시 1회 회상해 프롬프트에 붙일 텍스트를 만듭니다.

        **검색은 서비스가 한다**: 인덱스는 서비스 쪽에 있으므로 여기서는
        정책(threshold / budget)만 적용합니다 — 경계를 클라이언트가 다시
        구현하면 두 곳이 갈라집니다.

        Args:
            query: The task text to recall against.
            policy: The memoryset recall policy (k / min_score / budget_tokens).
            run_id: The run of the task recalling — 그 run 의 space 도 회상 대상이 된다.
            refine: Optional filter over the hits above ``min_score`` — 회상 필터 (결정 모델)
                가 여기 선다. ``min_score`` 뒤, 예산 앞이다 (09 Context Assembly 1).

        Returns:
            The rendered context, or an empty string when auto-recall is off or
            nothing survived the threshold.
        """
        if not policy.auto:
            return ""

        found: Sequence[ScoredEntry] = await self.search(query, k=policy.k, run_id=run_id)
        if refine is not None:
            # 문턱을 넘은 것만 거른다 — 예산을 관련 있는 기억에 쓰게
            found = await refine([hit for hit in found if hit.score >= policy.min_score])
        # 정정으로 대체된 항목은 서비스의 검색이 이미 걸러 보낸다 (09 Rule 4)
        selected = apply_budget(
            found, min_score=policy.min_score, budget_tokens=policy.budget_tokens
        )
        return render_context(selected)

    async def append(self, space: str, **kwargs: Any) -> MemoryEntry:
        """Append to a writable space — the service issues the id and provenance.

        rw 권한이 있는 space 에만 추가합니다 — 아니면 ``MEM_001``.

        Args:
            space: The space reference to write to — ``<scope>::<alias>``.
            **kwargs: ``MemoryDraft`` 의 필드 — ``kind`` · ``content`` · ``tags`` ·
                ``importance`` · ``supersedes`` · ``source`` (run · task · node) — 와
                ``run_id`` (요청 헤더로 실을 태스크의 run).

        Returns:
            The stored entry, with the id the service issued.

        Raises:
            AaestroError: VALIDATION/``VAL_002`` before any request if a field is unknown
                (``entry_id`` 포함) or malformed.
        """
        run_id = kwargs.pop("run_id", None)
        draft = draft_from(kwargs, agent=self.agent)
        stored = await self._post(
            "/v1/append", {"space": space, "entry": draft.model_dump(mode="json")}, run_id=run_id
        )
        return MemoryEntry.model_validate(stored)

    async def read(self, space: str, **kwargs: Any) -> list[MemoryEntry]:
        """Read a declared space, newest first.

        선언된 space 를 최신순으로 읽습니다 — 검색 없이 훑는 창구입니다.

        Args:
            space: The space reference to read.
            **kwargs: ``limit`` / ``kinds`` / ``run_id``.

        Returns:
            Stored entries, newest first.
        """
        payload: dict[str, Any] = {"space": space}
        for key in ("limit", "kinds"):
            if kwargs.get(key) is not None:
                payload[key] = kwargs[key]

        found = await self._post("/v1/read", payload, run_id=kwargs.get("run_id"))
        return [MemoryEntry.model_validate(item) for item in found]

    async def latest(
        self, space: str, entry_id: str, *, run_id: str | None = None
    ) -> MemoryEntry | None:
        """정정 체인의 최신 항목 — 대체된 기억을 그대로 읽지 않기 위해서."""
        found = await self._post(
            "/v1/latest", {"space": space, "entry_id": entry_id}, run_id=run_id
        )
        return MemoryEntry.model_validate(found) if found is not None else None

    async def spaces(
        self, *, run_id: str | None = None, modes: bool = True
    ) -> Sequence[dict[str, str]]:
        """이 에이전트가 닿을 수 있는 space 의 참조 (``space``) · 스코프 · mode.

        fork run 이면 이어받은 space 도 ``run:<원본 run id>:<별칭>`` 으로 실린다.
        ``modes=False`` 는 mode 를 묻지 않는다 — 서비스가 쓰기 판정을 하지 않는다.
        """
        path = "/v1/spaces" if modes else "/v1/spaces?modes=false"
        listed: list[dict[str, str]] = await self._request("GET", path, run_id=run_id)
        return listed


def reindex_space(base_url: str, space: str, *, token: str) -> dict[str, Any]:
    """Ask the Memory Service to rebuild one space's index (operator route, #1191).

    운영자 관리 라우트로 space 하나를 다시 색인한다 — 운영자 CLI 가 부른다. space id 는 본문에
    싣는다 (별칭이 `/` · `..` 를 받아 경로 조각으로는 닿지 않는다). 색인은 서비스의 저장소
    worker 위에서 끝까지 돌므로 응답 대기 상한을 두지 않는다 (끊어도 서비스 쪽 작업은 멈추지
    않는다) — 연결에만 상한이 있다.

    Raises:
        AaestroError: VALIDATION/``VAL_002`` for a space id outside the target rule,
            CONFIG/``CFG_001`` for a base URL that is not a plain http(s) URL or a token no
            request header can carry,
            NETWORK/``NET_001`` if the service is unreachable, NOT_FOUND/``NF_001`` with
            ``details.kind == "no_route"`` if the service predates the route, or the service's
            own error.
    """
    # 서버와 같은 규칙 — 어긋난 id 를 보내 서버의 거절을 기다리지 않는다
    if not target_is_valid(space):
        raise AaestroError(
            category=ErrorCategory.VALIDATION,
            code=ErrorCode.VAL_002,
            message="space id is not a valid identifier",
            details={"field": "space"},
        )
    refuse_unsendable_credential(token, [MEMORY_ADMIN_TOKEN_ENV])
    base = base_url.rstrip("/")
    url = admin_url(base, "/v1/admin/reindex")
    try:
        response = httpx.post(
            url,
            json={"space": space},
            timeout=httpx.Timeout(None, connect=DEFAULT_TIMEOUT_S),
            headers=bearer_headers(token),
        )
    except httpx.HTTPError as err:
        raise AaestroError(
            category=ErrorCategory.NETWORK,
            code=ErrorCode.NET_001,
            message=f"memory service is unreachable at {base}",
            retryable=True,
            details={"url": base, "cause": type(err).__name__},
        ) from err
    if response.status_code == httpx.codes.NOT_FOUND and _error_payload(_json(response)) is None:
        # 코드 없는 404 는 "그 space 가 없다" (서비스의 NF_001 payload) 가 아니라 라우트가 없는 옛
        # 서비스다 — runtime 의 ``NO_ROUTE`` 와 같은 표시
        raise AaestroError(
            category=ErrorCategory.NOT_FOUND,
            code=ErrorCode.NF_001,
            message="memory service does not offer the reindex route (upgrade the service)",
            details={"kind": NO_ROUTE},
        )
    if response.status_code >= 400:
        raise _service_error(response, agent=None)
    result = _json(response)
    entries = result.get("entries") if isinstance(result, dict) else None
    # 성공 본문도 네트워크 너머의 것이다 — 모양이 틀리면 성공으로 내지 않는다, 받은 값은 싣지 않는다
    if (
        not isinstance(result, dict)
        or result.get("space") != space
        or not isinstance(entries, int)
        or isinstance(entries, bool)
        or entries < 0
    ):
        # payload 아닌 응답의 선례 (``_by_status``) 와 같은 MEM_004 — 다시 걸어도 같은 본문이다
        raise AaestroError(
            category=ErrorCategory.MEMORY,
            code=ErrorCode.MEM_004,
            message="memory service response is not readable",
            details={"status": response.status_code},
        )
    return result


NO_ROUTE = "no_route"
"""라우트가 없는 옛 서비스의 표시 — ``runtime.control.NO_ROUTE`` 와 같은 값.

에이전트 이미지는 runtime 을 싣지 않아 import 하지 않는다.
"""


def admin_url(base: str, path: str) -> str:
    """Operator route URL under the Memory Service base — ``CFG_001`` unless a plain http(s) URL.

    관리 라우트 URL — 평범한 http(s) URL 이 아니면 ``CFG_001`` (받은 값은 싣지 않는다).
    운영자 CLI 의 재인덱싱과 control plane 의 중계 (#1238) 가 같은 검사를 쓴다.
    """
    try:
        parsed = httpx.URL(base)
    # 메시지가 입력 URL 을 되비추므로 체인을 끊는다 (decision provider 의 base_url 과 같은 결)
    except httpx.InvalidURL:
        raise_detached(_bad_memory_url())
    # userinfo 는 BasicAuth 로 운영자 Bearer 를 덮고 (에러 · 로그로도 샌다), query · fragment 는
    # 뒤에 붙인 라우트 경로를 삼킨다 — 경로 접두 (`http://h/prefix`) 만 받는다
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.host
        or parsed.userinfo
        or "?" in base
        or "#" in base
    ):
        raise _bad_memory_url()
    return f"{base}{path}"


def _bad_memory_url() -> AaestroError:
    return AaestroError(
        category=ErrorCategory.CONFIG,
        code=ErrorCode.CFG_001,
        message="memory service url is not a plain http(s) url",
        details={"field": "memory_url"},
    )


__all__ = [
    "DEFAULT_TIMEOUT_S",
    "MEMORY_ADMIN_TOKEN_ENV",
    "MEMORY_RUN_HEADER",
    "MEMORY_TOKENS_PATH_ENV",
    "MEMORY_TOKEN_ENV",
    "MEMORY_URL_ENV",
    "admin_url",
    "HttpMemoryAccess",
    "reindex_space",
]
