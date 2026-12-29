"""Streaming task events.

스트리밍 실행에서 발행되는 이벤트 모델.
A2A 스트리밍 이벤트와 1:1 매핑을 유지한다.
"""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from aaestro.core.agent import ModelUsage, TaskSignals, TaskStatus
from aaestro.core.errors import AaestroErrorPayload


class EventType(StrEnum):
    """이벤트 종류."""

    TOKEN = "token"  # noqa: S105 - 모델 출력 토큰, 자격증명 아님
    TOOL_CALL = "tool_call"
    TOOL_RESULT = "tool_result"
    STEER = "steer"
    COMPACTION = "compaction"
    DONE = "done"
    ERROR = "error"


class _BaseEvent(BaseModel):
    """이벤트 공통 필드."""

    model_config = ConfigDict(frozen=True)

    task_id: str
    emitted_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class TokenEvent(_BaseEvent):
    """모델이 생성한 토큰 조각."""

    type: Literal[EventType.TOKEN] = EventType.TOKEN
    text: str


class ToolCallEvent(_BaseEvent):
    """Tool 호출 개시 — ``tool`` 은 네임스페이스 포함 이름."""

    type: Literal[EventType.TOOL_CALL] = EventType.TOOL_CALL
    tool: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    turn: int = 0


class ToolResultEvent(_BaseEvent):
    """Tool 실행 결과."""

    type: Literal[EventType.TOOL_RESULT] = EventType.TOOL_RESULT
    tool: str
    result: Any = None
    duration_ms: int = 0
    turn: int = 0
    error: AaestroErrorPayload | None = None


class SteerEvent(_BaseEvent):
    """운영자 steer 가 대화에 **들어간** 시점 — 접수가 아니라 반영을 알린다.

    접수(`POST /steer`)와 반영 사이에는 턴 경계까지의 간격이 있고, 태스크가 먼저 끝나면
    반영되지 않는다. 이 이벤트는 지시가 대화에 붙었다는 것까지만 말한다 — 모델이 실제로
    읽는 것은 다음 모델 호출이고, 그 호출은 실패할 수 있다.
    ``turn`` 은 이 지시가 뒤따른 tool 턴의 회차다.

    ``by`` 는 **호출자의 주장**이다 — 인증된 신원이 아니다 (감사 단서로만 쓴다).
    """

    type: Literal[EventType.STEER] = EventType.STEER
    text: str
    by: str
    turn: int = 0
    steer_id: str | None = None
    """접수 때 호출자가 붙인 id — ``GET /v1/steers/{id}`` 의 기록과 잇는다."""


class CompactionEvent(_BaseEvent):
    """The tool loop shrank the conversation at a turn boundary (#1219).

    대화 컴팩션 한 단계가 대화에 **반영된** 시점 — 성공한 단계만 낸다 (실패 · 건너뜀은 로그 ·
    메트릭만). 토큰 수는 추정이다. 대화 · 요약문은 싣지 않는다.
    ``stage`` 는 ``clear`` (오래된 도구 결과 비우기) | ``summarize`` (앞부분 요약),
    ``trigger`` 는 ``threshold`` (임계) | ``overflow`` (provider 의 컨텍스트 초과 뒤 복구).
    ``turn`` 은 그 단계가 일어난 회차 — 그 회차의 모델 호출 앞 (임계) 또는 그 호출 도중 (복구) 이다.
    """

    type: Literal[EventType.COMPACTION] = EventType.COMPACTION
    stage: Literal["clear", "summarize"]
    trigger: Literal["threshold", "overflow"]
    turn: int = 0
    tokens_before: int = Field(ge=0)
    tokens_after: int = Field(ge=0)
    cleared: int = 0
    folded_messages: int = 0


class DoneEvent(_BaseEvent):
    """태스크 정상 종료."""

    type: Literal[EventType.DONE] = EventType.DONE
    status: TaskStatus = TaskStatus.COMPLETED
    output: dict[str, Any] = Field(default_factory=dict)
    usage: ModelUsage = Field(default_factory=ModelUsage)
    signals: TaskSignals | None = None


class ErrorEvent(_BaseEvent):
    """태스크 실패 — 구조화 에러 payload 를 실어 보낸다.

    ``usage`` 는 실패까지 쓴 토큰이다 (``DoneEvent.usage`` 와 같은 뜻). 모델을 부르지 않는
    생산자 (예: 권한 에이전트) 는 ``None`` 으로 둔다.
    """

    type: Literal[EventType.ERROR] = EventType.ERROR
    error: AaestroErrorPayload
    usage: ModelUsage | None = None
    signals: TaskSignals | None = None


TaskEvent = Annotated[
    TokenEvent
    | ToolCallEvent
    | ToolResultEvent
    | SteerEvent
    | CompactionEvent
    | DoneEvent
    | ErrorEvent,
    Field(discriminator="type"),
]
"""스트리밍 이벤트 유니온 — ``type`` 필드로 판별한다."""
