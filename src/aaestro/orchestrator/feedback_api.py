"""Run feedback routes — operator ratings and recorded signals (#1090).

피드백 표면. 평가 접수만 채널이 제출한 run 에 한해 채널 토큰에도 열리고 (#1092) 조회는 운영자
전용이다. 평가 ``comment`` 본문은 응답 · 로그에 싣지 않는다 (글자 수만).
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Annotated, Any, Literal

import structlog
from fastapi import APIRouter, Body, Query, Request, status
from pydantic import BaseModel, ConfigDict, Field, field_validator

from aaestro.core.agent import MAX_STEER_BY_CHARS, steer_issuer_problem
from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.orchestrator.bodies import parsed
from aaestro.orchestrator.feedback import FeedbackRecord, FeedbackStore, Rating

if TYPE_CHECKING:
    from collections.abc import Callable

    from aaestro.orchestrator.runs import RunService
    from aaestro.orchestrator.runstore import RunStore

log = structlog.get_logger(__name__)

RATING_ROUTE = "/v1/runs/{run_id}/feedback"
MAX_FEEDBACK_COMMENT_CHARS = 1000
"""평가 ``comment`` 의 길이 상한 — 결정 ``reason`` 과 같은 값."""

MAX_FEEDBACK_PAGE = 200
MAX_SEQ = 2**63 - 1
"""sqlite INTEGER 상한 — 넘는 커서는 바인딩에서 OverflowError (500) 가 된다."""


class RatingRequest(BaseModel):
    """`POST /v1/runs/{run_id}/feedback` 본문."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    rating: Literal["up", "down"]
    by: str
    """감사용 이름 — 호출자의 주장이다 (결정의 `by` 와 같은 규칙)."""
    comment: str | None = Field(default=None, max_length=MAX_FEEDBACK_COMMENT_CHARS)

    @field_validator("comment")
    @classmethod
    def _no_control_characters(cls, value: str | None) -> str | None:
        # 결정 사유와 같은 규칙 — 개행 · 제어 문자로 기록을 어지럽히지 못하게
        if value is not None and any(ord(c) < 32 or ord(c) == 127 for c in value):
            raise ValueError("comment must not contain control characters")
        return value


def _unknown_run() -> AaestroError:
    # 경로 run_id 는 호출자 문자열이다 — 값을 싣지 않는다
    return AaestroError(
        category=ErrorCategory.NOT_FOUND, code=ErrorCode.NF_001, message="unknown run"
    )


def _view(record: FeedbackRecord, store: RunStore) -> dict[str, Any]:
    """조회 모양 — 결정 · 평가는 run 을 시작할 때 선언한 것만 싣는다.

    ``reason`` · patch 값 · 평가 본문은 없다.
    """
    decisions = (
        [
            {
                "gate_id": entry.gate.gate_id,
                "node_id": entry.gate.node_id,
                "verdict": entry.decision.verdict,
                "decided_by": entry.decision.decided_by,
                "decided_at": entry.decision.decided_at,
                "patched_fields": list(entry.decision.patched_fields),
            }
            for entry in store.decisions(record.run_id)
        ]
        if "decisions" in record.declared
        else []
    )
    return {
        "run_id": record.run_id,
        "graph": record.graph,
        "seq": record.seq,
        "created_at": record.created_at,
        "expires_at": record.expires_at,
        "signals": record.signals,
        "decisions": decisions,
        "ratings": [
            {"rating": r.rating, "by": r.by, "at": r.at, "comment_chars": len(r.comment or "")}
            for r in (record.ratings if "human_rating" in record.declared else ())
        ],
    }


def mount_feedback(
    api: APIRouter,
    channel_runs: APIRouter,
    runs: RunService,
    feedback: FeedbackStore,
    requesters: Callable[[Request], dict[str, str]],
) -> None:
    """평가 접수는 채널 run 라우터에, 조회 둘은 운영자 라우터에 붙인다.

    ``requesters`` 는 감사 줄의 제출 · 요청 주체를 낸다 (`control._requesters`).
    """

    async def views(records: list[FeedbackRecord]) -> list[dict[str, Any]]:
        return await asyncio.to_thread(lambda: [_view(r, runs.store) for r in records])

    @channel_runs.post(RATING_ROUTE, status_code=status.HTTP_201_CREATED)
    async def rate_run(http: Request, run_id: str, body: Annotated[Any, Body()]) -> dict[str, Any]:
        """Append a human rating to a run's feedback record.

        기록이 없거나 run 시작 때 ``human_rating`` 이 선언되지 않았으면 ``NF_001`` 이다.
        """
        request = parsed(body, RatingRequest)
        issuer = steer_issuer_problem(request.by)
        if issuer is not None:
            raise AaestroError(
                category=ErrorCategory.VALIDATION,
                code=ErrorCode.VAL_002,
                message=str(issuer),
                details={"max_by_chars": MAX_STEER_BY_CHARS},
            )
        record = await asyncio.to_thread(feedback.get, run_id)
        if record is None or "human_rating" not in record.declared:
            raise _unknown_run()
        rating = Rating(
            rating=request.rating,
            by=request.by,
            at=runs.submitter.manager.lease.clock(),
            comment=request.comment,
        )
        seq = await asyncio.to_thread(feedback.add_rating, run_id, rating)
        if seq is None:
            raise _unknown_run()  # 그 사이 정리됐다
        log.info(
            "run feedback rating recorded",
            run_id=run_id,
            graph=record.graph,
            rating=request.rating,
            comment_chars=len(request.comment or ""),
            **requesters(http),
        )
        return {"run_id": run_id, "seq": seq}

    @api.get("/v1/runs/{run_id}/feedback")
    async def get_feedback(run_id: str) -> dict[str, Any]:
        record = await asyncio.to_thread(feedback.get, run_id)
        if record is None:
            raise _unknown_run()
        return (await views([record]))[0]

    @api.get("/v1/feedback")
    async def list_feedback(
        graph: str | None = None,
        after_seq: Annotated[int, Query(ge=0, le=MAX_SEQ)] = 0,
        rating: Literal["up", "down"] | None = None,
        limit: Annotated[int, Query(ge=1, le=MAX_FEEDBACK_PAGE)] = 50,
    ) -> dict[str, Any]:
        records = await asyncio.to_thread(
            lambda: feedback.list(graph=graph, after_seq=after_seq, rating=rating, limit=limit)
        )
        return {
            "records": await views(records),
            "next_seq": records[-1].seq if records else after_seq,
        }


__all__ = ["MAX_FEEDBACK_COMMENT_CHARS", "RATING_ROUTE", "RatingRequest", "mount_feedback"]
