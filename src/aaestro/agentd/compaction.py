"""Conversation compaction — keep a long tool loop inside the model's context window.

대화 컴팩션 (#1219). 기본 실행기의 대화가 선언한 창의 비율에 닿으면 턴 경계에서 줄인다:
1단계는 오래된 도구 결과를 자리 표시로 비우고, 그래도 넘치면 2단계로 앞부분을 같은 모델의 요약
하나로 접는다. 여기는 대화를 고치는 순수 함수만 둔다 — 모델 호출 · 로그 · 메트릭은 executor 가 한다.

두 단계 모두 첫 user 턴 (``messages[0]`` — 실행 맥락 · 전달 예산 안내 · 회상 실패 안내 · 경계 안내 ·
렌더 · 회상, 안내는 있을 때만) 의 원래 parts 를 바이트 그대로 두고,
도구 호출과 그 결과의 짝 (같은 ``call_id``) 을 깨지 않는다.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Final, Literal

from aaestro.agentd.messages import AssistantTurn, Message, ToolTurn, UserTurn
from aaestro.core.markers import STEER_HEADER, TOOL_RESULT_CLEARED, defang
from aaestro.memory.recall import estimate_tokens
from aaestro.modules.boundary import COMPACTION_INSTRUCTION, COMPACTION_SUMMARY_HEADER

if TYPE_CHECKING:
    from collections.abc import Sequence

    from aaestro.core.agent import ModelUsage
    from aaestro.core.manifest import ContextDeclaration

KEEP_TOOL_TURNS: Final = 3
"""비우지 않는 최근 도구 턴 수 — 병렬 호출은 한 턴이다. 모델이 방금 본 결과를 지우지 않는다."""

MIN_CLEAR_TOKENS: Final = 200
"""이보다 작은 결과는 비우지 않는다 — 자리 표시와 크기가 비슷해 줄지 않는다."""

CLEAR_AT_LEAST: Final = 5_000
"""비우기로 줄어드는 추정 토큰이 이보다 적으면 (임계 경로) 비우지 않고 요약 판정으로 간다.

비우면 첫 비운 결과부터 뒤가 프롬프트 캐시에서 빠져 다시 읽힌다 — 기본 임계 (160k) 의 약 3%
보다 적게 줄이려고 캐시를 깨는 것은 값어치가 없다."""

KEEP_ROUNDS: Final = 2
"""요약으로 접지 않고 원문으로 남기는 끝의 라운드 (assistant 턴 + 뒤따르는 tool · user 턴) 수."""

Stage = Literal["clear", "summarize"]
Trigger = Literal["threshold", "overflow"]
Status = Literal["completed", "failed"]
CLEAR: Final[Stage] = "clear"
SUMMARIZE: Final[Stage] = "summarize"
THRESHOLD: Final[Trigger] = "threshold"
OVERFLOW: Final[Trigger] = "overflow"


@dataclass(frozen=True)
class Compaction:
    """What one compaction stage did to the conversation.

    컴팩션 한 단계가 대화에 한 일 — 로그 · 메트릭 (그리고 스트림 이벤트) 의 재료다.
    본문은 싣지 않는다.
    ``tokens_*`` 는 추정치다 (직전 provider 집계 + 그 뒤 붙은 메시지 추정).
    """

    stage: Stage
    trigger: Trigger
    turn: int
    status: Status
    tokens_before: int
    tokens_after: int
    cleared: int = 0
    folded_messages: int = 0
    duration_ms: int = 0
    error_code: str | None = None
    exception_type: str | None = None
    """AaestroError 가 아닌 예외로 실패한 요약의 종류 이름 — 예외 문자열은 싣지 않는다."""
    reason: str | None = None
    """실패 사유의 고정 낱말 (``summary_not_smaller``) — 없으면 error_code 가 사유다."""


def message_tokens(message: Message) -> int:
    """대화 한 칸의 추정 토큰."""
    if isinstance(message, UserTurn):
        return sum(estimate_tokens(part) for part in message.parts)
    if isinstance(message, ToolTurn):
        return sum(estimate_tokens(outcome.content) for outcome in message.outcomes)
    calls = [{"name": c.name, "arguments": c.arguments} for c in message.tool_calls]
    return estimate_tokens(message.content) + (estimate_tokens(calls) if calls else 0)


def conversation_tokens(messages: Sequence[Message]) -> int:
    """대화 전체의 추정 토큰."""
    return sum(message_tokens(message) for message in messages)


def request_tokens(system: str, tools: Sequence[Any], messages: Sequence[Message]) -> int:
    """요청 전체 (시스템 · 도구 스키마 · 대화) 의 추정 토큰 — provider 집계가 없을 때 쓴다."""
    return estimate_tokens(system) + estimate_tokens(list(tools)) + conversation_tokens(messages)


@dataclass
class ConversationBudget:
    """One task's view of how full its conversation is.

    태스크 하나의 대화 크기 추적. 직전 주 호출의 provider 집계 (입력 + 출력) 에 그 뒤 붙은 tool ·
    user 턴의 추정을 더한다 — assistant 턴은 그 호출의 출력 토큰에 이미 들어 있다.
    """

    context: ContextDeclaration
    opening_parts: int
    enabled: bool
    """임계 경로가 켜져 있는가 — 반복 · 요약 실패로 이 태스크에서 꺼진다. 복구 경로와 따로다."""
    basis: int = 0
    seen: int = 0
    summarized_at: int | None = None
    """임계 경로의 요약이 마지막으로 성공한 회차."""

    def refills_quickly(self, turn: int) -> bool:
        """요약한 지 ``KEEP_ROUNDS + 1`` 턴 안에 다시 요약이 필요해졌는가."""
        return self.summarized_at is not None and turn - self.summarized_at <= KEEP_ROUNDS + 1

    def observe(self, usage: ModelUsage, messages: Sequence[Message]) -> None:
        """주 호출 하나가 끝났다 — ``messages`` 는 그 호출에 보낸 대화다.

        입력 수가 없는 집계 (출력만 실림) 는 기준이 아니다 — 직전 요청이 추정에서 빠진다.
        """
        self.basis = usage.input_tokens + usage.output_tokens if usage.input_tokens else 0
        self.seen = len(messages)

    def commit(self, tokens: int, messages: Sequence[Message]) -> None:
        """단계가 대화를 바꿨다 — 바뀐 대화의 추정을 기준으로 다시 잡는다."""
        self.basis = tokens
        self.seen = len(messages)

    def estimate(self, system: str, tools: Sequence[Any], messages: Sequence[Message]) -> int:
        """지금 대화를 보내면 들 추정 토큰."""
        if not self.basis:
            return request_tokens(system, tools, messages)
        later = [m for m in messages[self.seen :] if not isinstance(m, AssistantTurn)]
        return self.basis + conversation_tokens(later)


def clear_tool_results(
    messages: Sequence[Message], *, forced: bool
) -> tuple[list[Message], int] | None:
    """Replace old tool results with a placeholder — stage 1.

    최근 ``KEEP_TOOL_TURNS`` 개 도구 턴보다 오래된 결과 중 ``MIN_CLEAR_TOKENS`` 이상인 것을 한 번에
    비운다. ``call_id`` · ``is_error`` 는 그대로라 어댑터가 만드는 짝은 같다. 줄어드는 양이
    ``CLEAR_AT_LEAST`` 미만이면 (``forced`` — 컨텍스트 초과 복구 — 가 아니면) 비우지 않는다.

    Returns:
        ``(새 대화, 비운 결과 수)``, 비울 것이 없으면 None.
    """
    tool_turns = [i for i, message in enumerate(messages) if isinstance(message, ToolTurn)]
    old = set(tool_turns[:-KEEP_TOOL_TURNS])
    out = list(messages)
    cleared = saved = 0
    for index in sorted(old):
        turn = messages[index]
        assert isinstance(turn, ToolTurn)  # noqa: S101 — 위에서 고른 칸이다
        outcomes = []
        for outcome in turn.outcomes:
            size = estimate_tokens(outcome.content)
            if size < MIN_CLEAR_TOKENS:
                outcomes.append(outcome)
                continue
            placeholder = TOOL_RESULT_CLEARED.format(total=len(outcome.content))
            outcomes.append(replace(outcome, content=placeholder))
            cleared += 1
            saved += size - estimate_tokens(placeholder)
        out[index] = ToolTurn(outcomes=tuple(outcomes))
    if not cleared or (not forced and saved < CLEAR_AT_LEAST):
        return None
    return out, cleared


def fold_point(messages: Sequence[Message]) -> int | None:
    """Where the kept tail starts — always an assistant turn, so call/result pairs stay whole.

    끝의 ``KEEP_ROUNDS`` 라운드 앞에서 자른다. 그 앞에 접을 라운드가 하나도 없으면 None 이다.
    """
    rounds = [i for i, message in enumerate(messages) if isinstance(message, AssistantTurn)]
    if len(rounds) <= KEEP_ROUNDS:
        return None
    return rounds[-KEEP_ROUNDS]


def summary_request(messages: Sequence[Message], upto: int | None = None) -> list[Message]:
    """The conversation (or its head up to ``upto``) with the summary instruction appended.

    마지막이 user 턴이면 그 parts 뒤에, 아니면 새 user 턴으로 붙인다 — user 턴이 이어지지 않게.
    원래 대화는 고치지 않는다 (사본).
    """
    head = list(messages[:upto] if upto is not None else messages)
    last = head[-1]
    if isinstance(last, UserTurn):
        head[-1] = UserTurn(parts=(*last.parts, COMPACTION_INSTRUCTION))
    else:
        head.append(UserTurn(parts=(COMPACTION_INSTRUCTION,)))
    return head


def summary_part(summary: str) -> str:
    """접힌 대화를 대신하는 part — 고정 머리말 + 무력화한 요약문.

    요약은 데이터 (도구 결과 · 기억) 를 옮겨 적은 글이라 그 안의 프레임워크 표기를 무력화한다.
    """
    text = summary.strip().encode("utf-8", "replace").decode()
    return f"{COMPACTION_SUMMARY_HEADER}\n{defang(text)}"


def fold(
    messages: Sequence[Message], cut: int, summary: str, *, opening_parts: int
) -> list[Message]:
    """Fold ``messages[1:cut]`` into one summary part on the first user turn — stage 2.

    접은 뒤: ``[user(원래 opening parts…, 요약 part, 옮긴 steer parts…)] + messages[cut:]``.
    접히는 범위 (와 앞선 접기가 첫 user 턴에 덧붙인 것) 의 steer part 는 원문 그대로 옮기고,
    앞선 요약 part 와 위임 치환 안내는 버린다 — 새 요약이 앞선 요약을 보고 썼다.

    Args:
        opening_parts: 태스크 진입 때 첫 user 턴의 parts 수 — 그 앞은 바이트 그대로 둔다.
    """
    first = messages[0]
    assert isinstance(first, UserTurn)  # noqa: S101 — 대화는 늘 user 턴으로 시작한다
    later = list(first.parts[opening_parts:])
    for message in messages[1:cut]:
        if isinstance(message, UserTurn):
            later.extend(message.parts)
    steers = tuple(part for part in later if part.startswith(f"{STEER_HEADER}\n"))
    head = UserTurn(parts=(*first.parts[:opening_parts], summary_part(summary), *steers))
    return [head, *messages[cut:]]


__all__ = [
    "CLEAR",
    "CLEAR_AT_LEAST",
    "KEEP_ROUNDS",
    "KEEP_TOOL_TURNS",
    "MIN_CLEAR_TOKENS",
    "OVERFLOW",
    "SUMMARIZE",
    "THRESHOLD",
    "Compaction",
    "ConversationBudget",
    "clear_tool_results",
    "conversation_tokens",
    "fold",
    "fold_point",
    "message_tokens",
    "request_tokens",
    "summary_part",
    "summary_request",
]
