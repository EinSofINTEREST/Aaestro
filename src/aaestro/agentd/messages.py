"""Conversation messages exchanged with a model.

모델과 주고받는 대화 칸. 실행 루프 (``executor``) 와 대화 컴팩션 (``compaction``) 이 함께 쓴다 —
컴팩션이 executor 를 import 하면 순환이 생겨 여기로 뺐다. ``executor`` 가 그대로 re-export 한다.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class ToolCall:
    """A tool invocation requested by the model.

    모델이 요청한 tool 호출.
    """

    id: str
    name: str
    arguments: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class UserTurn:
    """What the caller says — 태스크 입력, 그리고 그와 **따로 표시된** 회상 기억."""

    parts: tuple[str, ...]


@dataclass(frozen=True)
class AssistantTurn:
    """What the model said — 텍스트와 도구 호출, provider 원본."""

    content: str = ""
    tool_calls: tuple[ToolCall, ...] = ()
    raw: Any = None


@dataclass(frozen=True)
class ToolOutcome:
    """One tool's answer, bound to the call that asked for it."""

    call_id: str
    content: str
    is_error: bool = False


@dataclass(frozen=True)
class ToolTurn:
    """Every tool answer of one assistant turn — 한 메시지에 모아 돌려준다 (병렬 호출)."""

    outcomes: tuple[ToolOutcome, ...]


Message = UserTurn | AssistantTurn | ToolTurn
"""대화 한 칸. 역할이 번갈아 쌓인다: user → assistant → tool → assistant → …

운영자 steer 가 있으면 tool 뒤에 user 가 한 번 더 온다: … → tool → user(steer) → assistant → …
최종 응답 직후의 steer 는 assistant(최종 내용) → user(steer) 로 붙는다."""


__all__ = ["AssistantTurn", "Message", "ToolCall", "ToolOutcome", "ToolTurn", "UserTurn"]
