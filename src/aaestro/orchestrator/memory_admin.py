"""Operator memory curation routes on the control plane — a relay to the Memory Service (#1238).

운영자 CLI 가 Memory Service 관리 비밀을 들지 않도록 control plane 이 중계한다. 주소와 관리 비밀은
control plane 프로세스 env 에서만 읽고, 비밀은 Authorization 헤더로만 보낸다 — 응답 · 로그 ·
에러에 싣지 않는다. Memory Service 의 거절은 닫힌 집합의 코드만 옮기고 문구는 여기서 정한다
(02 API Rules 8 과 같은 결 — 받은 message · details 를 올리지 않는다).
"""

from __future__ import annotations

import asyncio
import os
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Annotated, Any
from urllib.parse import quote

import httpx
import structlog
from fastapi import Body
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict

from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode, require_encodable
from aaestro.core.identifiers import identifier_problem, target_is_valid
from aaestro.http_errors import status_for
from aaestro.memory.client import (
    DEFAULT_TIMEOUT_S,
    MEMORY_ADMIN_TOKEN_ENV,
    MEMORY_URL_ENV,
    admin_url,
)
from aaestro.memory.curation import (
    STATUS_BELOW_TRIGGER,
    STATUS_COMPLETED,
    STATUS_HALTED,
    STATUS_UNAVAILABLE,
)
from aaestro.memory.service import SUPERSEDES_STORED_ENTRY
from aaestro.orchestrator.bodies import parsed
from aaestro.runtime.control import NOT_A_SEGMENT, is_path_segment

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from fastapi import APIRouter

log = structlog.get_logger(__name__)

AUDIT_EVENT = "memory operator action relayed"

RELAYED: Mapping[str, tuple[ErrorCategory, str]] = {
    ErrorCode.VAL_001: (ErrorCategory.VALIDATION, "memory service rejected the request"),
    ErrorCode.VAL_002: (ErrorCategory.VALIDATION, "memory service rejected the request"),
    ErrorCode.NF_001: (ErrorCategory.NOT_FOUND, "memory entry or space not found"),
    ErrorCode.MEM_002: (ErrorCategory.MEMORY, "memory service failed to store"),
    ErrorCode.MEM_004: (ErrorCategory.MEMORY, "memory service failed to read"),
}
"""옮기는 Memory Service 거절 — 저장소 장애 (``MEM_00x``) 만 retryable 을 보존한다."""

RELAYED_REASONS: frozenset[str] = frozenset({SUPERSEDES_STORED_ENTRY})
"""옮기는 ``details.reason`` — 받은 사유가 이 집합과 정확히 같을 때만."""

PREVIEW_STATUSES = frozenset(
    {STATUS_BELOW_TRIGGER, STATUS_UNAVAILABLE, STATUS_HALTED, STATUS_COMPLETED}
)
"""미리보기 ``status`` 의 닫힌 집합 — Memory Service 의 정의 그대로."""

STATUS_OVERRIDES: Mapping[str, int] = {ErrorCode.CFG_001: 503}
"""설정 문제는 운영자 요청의 잘못이 아니다 — 400 이 아니라 503 으로 답한다."""

UNREACHABLE = "unreachable"
UNREADABLE = "unreadable"


class ReasonBody(BaseModel):
    """비활성화 · 복원 본문 — 사유 검사는 Memory Service 가 한다 (같은 규칙 한 곳)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    reason: str


class SpaceBody(BaseModel):
    """정리 미리보기 본문 — space id 는 본문에 싣는다 (`/` · `..` 를 받는 별칭, #1191)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    space: str


@dataclass(frozen=True)
class MemoryAdmin:
    """Where and how the control plane reaches the Memory Service operator routes.

    Memory Service 관리 라우트의 주소와 자격. 비밀은 ``repr`` 에 나오지 않는다.
    """

    url: str | None
    token: str | None = field(default=None, repr=False)
    transport: httpx.AsyncBaseTransport | None = field(default=None, repr=False)

    @classmethod
    def from_env(cls, environ: Mapping[str, str] = os.environ) -> MemoryAdmin:
        """Read the address and the operator secret from the process env."""
        return cls(environ.get(MEMORY_URL_ENV) or None, environ.get(MEMORY_ADMIN_TOKEN_ENV) or None)

    async def request(self, method: str, path: str, body: dict[str, Any] | None) -> dict[str, Any]:
        """Send one operator request and return its JSON body, or raise a relayed typed error."""
        missing = [
            name
            for name, value in ((MEMORY_URL_ENV, self.url), (MEMORY_ADMIN_TOKEN_ENV, self.token))
            if not value
        ]
        if missing or self.url is None:
            raise AaestroError(
                category=ErrorCategory.CONFIG,
                code=ErrorCode.CFG_001,
                message="memory operator relay is not configured on the control plane",
                details={"settings": missing},
            )
        # 헤더에 실을 수 없는 값은 httpx 가 UnicodeEncodeError 로 터뜨린다 — 값 없이 설정 오류로
        if not _is_header_token(self.token):
            raise AaestroError(
                category=ErrorCategory.CONFIG,
                code=ErrorCode.CFG_001,
                message="memory operator credential is not a valid bearer token",
                details={"setting": MEMORY_ADMIN_TOKEN_ENV},
            )
        url = admin_url(self.url.rstrip("/"), path)
        if body is not None:
            require_encodable(body, message="request body cannot be sent as json")
        try:
            # httpx 의 timeout 은 단계별 상한이다 — 요청 전체를 묶어야 CLI 의 대기
            # (중계 상한 + 여유) 안에서 답한다. asyncio.timeout 은 자기 마감만 TimeoutError 로
            # 바꾸고 바깥 취소는 그대로 전파한다
            async with (
                asyncio.timeout(DEFAULT_TIMEOUT_S),
                httpx.AsyncClient(transport=self.transport, timeout=DEFAULT_TIMEOUT_S) as client,
            ):
                response = await client.request(
                    method, url, json=body, headers={"authorization": f"Bearer {self.token}"}
                )
        except (httpx.HTTPError, TimeoutError) as err:
            raise _failed(UNREACHABLE, retryable=True) from err
        try:
            payload = response.json()
        except ValueError:
            payload = None
        if response.status_code < 400:  # noqa: PLR2004 — HTTP 성공 경계
            if not isinstance(payload, dict):
                raise _failed(UNREADABLE, retryable=False)
            return payload
        raise _refusal(response.status_code, payload)


def _is_header_token(token: str | None) -> bool:
    """출력 가능한 ASCII 만 (공백 · 제어 문자 없음) — Bearer 헤더 값으로 그대로 실린다."""
    return bool(token) and all("!" <= ch <= "~" for ch in token or "")


def _refusal(status_code: int, payload: object) -> AaestroError:
    """Memory Service 의 거절을 닫힌 집합으로 옮긴다 — 받은 message · details 는 버린다."""
    body = payload if isinstance(payload, dict) else {}
    code = body.get("code")
    if code == ErrorCode.MEM_001 and status_code == 401:  # noqa: PLR2004 — 운영자 자격 거절
        return AaestroError(
            category=ErrorCategory.CONFIG,
            code=ErrorCode.CFG_001,
            message="memory service refused the control plane operator credential",
            details={"setting": MEMORY_ADMIN_TOKEN_ENV},
        )
    relayed = RELAYED.get(code) if isinstance(code, str) else None
    if relayed is None or not isinstance(code, str):
        return _failed(UNREADABLE, retryable=False)
    category, message = relayed
    details = body.get("details")
    reason = details.get("reason") if isinstance(details, dict) else None
    return AaestroError(
        category=category,
        code=code,
        message=message,
        # 운영자가 대응을 바꿔야 하는 사유만 옮긴다 — 닫힌 집합 밖의 글은 버린다
        details={"reason": reason}
        if isinstance(reason, str) and reason in RELAYED_REASONS
        else None,
        # 저장소 장애만 일시 장애일 수 있다 — 검증 · 미존재는 다시 보내도 같다
        retryable=category is ErrorCategory.MEMORY and body.get("retryable") is True,
    )


def _failed(reason: str, *, retryable: bool) -> AaestroError:
    """닿지 못함 · 알아볼 수 없는 답 · 닫힌 집합 밖의 코드 — 하나의 고정 에러."""
    return AaestroError(
        category=ErrorCategory.MEMORY,
        code=ErrorCode.MEM_004,
        message="memory service operator request failed",
        retryable=retryable,
        details={"reason": reason},
    )


def _checked_entry_id(entry_id: str) -> None:
    """보내기 전에 경로 id 를 거른다 — 한 segment 가 아니거나 식별자 규칙 밖이면 VAL_002."""
    problem = identifier_problem(entry_id)
    reason = NOT_A_SEGMENT if not is_path_segment(entry_id) else problem.value if problem else None
    if reason is not None:
        raise AaestroError(
            category=ErrorCategory.VALIDATION,
            code=ErrorCode.VAL_002,
            message="entry id is not a valid identifier",
            details={"field": "entry_id", "reason": reason},
        )


async def _relayed(
    admin: MemoryAdmin,
    *,
    op: str,
    method: str,
    path: str,
    body: dict[str, Any] | None,
    audit: dict[str, str],
    expect: Callable[[dict[str, Any]], bool],
) -> JSONResponse | dict[str, Any]:
    """요청 하나를 중계하고 감사 줄 하나를 남긴다 — 사유 본문 · 응답 값 · 비밀은 싣지 않는다.

    성공 본문도 네트워크 너머의 것이다 — 조작이 기대하는 모양이 아니면 성공으로 내지 않는다
    (``reindex_space`` 의 성공 검사와 같은 결, 받은 값은 싣지 않는다).
    """
    try:
        result = await admin.request(method, path, body)
        if not expect(result):
            raise _failed(UNREADABLE, retryable=False)
    except AaestroError as err:
        log.warning(AUDIT_EVENT, op=op, status="failed", error_code=str(err.code), **audit)
        return JSONResponse(
            status_code=status_for(err, overrides=STATUS_OVERRIDES),
            content={"error": err.payload().model_dump()},
        )
    log.info(AUDIT_EVENT, op=op, status="ok", **audit)
    return result


def mount_memory_admin(api: APIRouter, admin: MemoryAdmin) -> None:
    """Mount the memory operator relay on the operator router only.

    운영자 라우터 (``api``) 에만 붙는다 — 에이전트 신원 · 채널 토큰 · user 세션은 닿지 않는다.
    """

    async def tombstone(entry_id: str, action: str, body: Any) -> JSONResponse | dict[str, Any]:
        try:
            _checked_entry_id(entry_id)
            form = parsed({} if body is None else body, ReasonBody)
        except AaestroError as err:
            return _refused(action, err)
        return await _relayed(
            admin,
            op=action,
            method="POST",
            path=f"/v1/admin/entries/{quote(entry_id, safe='')}/{action}",
            body={"reason": form.reason},
            audit={"entry_id": entry_id},
            expect=_entry_answer(entry_id, action),
        )

    @api.post("/v1/memory/entries/{entry_id}/deactivate", response_model=None)
    async def deactivate(
        entry_id: str, body: Annotated[Any, Body()] = None
    ) -> JSONResponse | dict[str, Any]:
        """Hide one memory entry until it is restored."""
        return await tombstone(entry_id, "deactivate", body)

    @api.post("/v1/memory/entries/{entry_id}/restore", response_model=None)
    async def restore(
        entry_id: str, body: Annotated[Any, Body()] = None
    ) -> JSONResponse | dict[str, Any]:
        """Make a deactivated memory entry visible again."""
        return await tombstone(entry_id, "restore", body)

    @api.delete("/v1/memory/entries/{entry_id}", response_model=None)
    async def delete(entry_id: str) -> JSONResponse | dict[str, Any]:
        """Remove one memory entry for good."""
        try:
            _checked_entry_id(entry_id)
        except AaestroError as err:
            return _refused("delete", err)
        return await _relayed(
            admin,
            op="delete",
            method="DELETE",
            path=f"/v1/admin/entries/{quote(entry_id, safe='')}",
            body=None,
            audit={"entry_id": entry_id},
            expect=_entry_answer(entry_id, "deleted"),
        )

    @api.post("/v1/memory/curation/preview", response_model=None)
    async def curation_preview(
        body: Annotated[Any, Body()] = None,
    ) -> JSONResponse | dict[str, Any]:
        """Show what one curation pass over a space would judge — records nothing."""
        op = "curation_preview"
        try:
            form = parsed({} if body is None else body, SpaceBody)
            if not target_is_valid(form.space):
                raise AaestroError(
                    category=ErrorCategory.VALIDATION,
                    code=ErrorCode.VAL_002,
                    message="space id is not a valid identifier",
                    details={"field": "space"},
                )
        except AaestroError as err:
            return _refused(op, err)
        return await _relayed(
            admin,
            op=op,
            method="POST",
            path="/v1/admin/curation/preview",
            body={"space": form.space},
            audit={"memory_space": form.space},
            expect=lambda answer: _is_preview(answer, form.space),
        )


def _entry_answer(entry_id: str, state: str) -> Callable[[dict[str, Any]], bool]:
    """항목 조작의 성공 본문 — 요청한 id 와 조작에 맞는 ``state`` (Memory Service 라우트의 응답)."""
    return lambda answer: (
        answer.get("entry_id") == entry_id
        and answer.get("state") == state
        and isinstance(answer.get("space"), str)
    )


def _is_preview(answer: dict[str, Any], space: str) -> bool:
    """미리보기의 성공 본문 — 요청한 space 와 필수 필드의 형태."""
    deferred = answer.get("deferred")
    would = answer.get("would_deactivate")
    return (
        answer.get("space") == space
        and answer.get("status") in PREVIEW_STATUSES
        and isinstance(answer.get("judgments"), list)
        and isinstance(would, list)
        and all(isinstance(entry_id, str) for entry_id in would)
        and isinstance(deferred, int)
        and not isinstance(deferred, bool)
        and deferred >= 0
    )


def _refused(op: str, err: AaestroError) -> JSONResponse:
    """보내기 전의 거절 — 받은 id 는 감사 줄에 싣지 않는다."""
    log.warning(AUDIT_EVENT, op=op, status="failed", error_code=str(err.code))
    return JSONResponse(
        status_code=status_for(err, overrides=STATUS_OVERRIDES),
        content={"error": err.payload().model_dump()},
    )


__all__ = ["MemoryAdmin", "mount_memory_admin"]
