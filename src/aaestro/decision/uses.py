"""Decision uses inside the agent loop — recall filter and input screen (#596, #785).

결정 모델의 쓰임 (02 Decision Hooks). 둘 다 원래 경로를 바꾸지 않는 층이다: provider 가 실패하면
(``AaestroError``) 결정 모델이 없을 때와 같은 답을 돌려준다 (01 Decision Models 2). 호출 실패의
메트릭 · WARN 은 ``DecisionClient`` 가 이미 남기므로 여기서는 다시 세지 않는다.

이 모듈은 egress 프록시도 import 하는 ``aaestro.decision`` 패키지에 있다 — agentd · memory ·
modules 를 import 하지 않는다.
"""

from __future__ import annotations

import json
import time
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

import structlog

from aaestro.core.decision import Band, Question
from aaestro.core.errors import AaestroError
from aaestro.observability.logging import LogField

if TYPE_CHECKING:
    from aaestro.core.decision import Decision
    from aaestro.decision.client import DecisionClient

log = structlog.get_logger(__name__)

RECALL_FILTER: Final = "recall_filter"
INPUT_SCREEN: Final = "input_screen"
RECALL_FILTER_SLOTS: Final = frozenset({"task", "memory"})
INPUT_SCREEN_SLOTS: Final = frozenset({"text"})
"""쓰임이 채우는 state 조각 — decisionset 의 선언과 같아야 한다 (04 Decisionset Rules 5)."""


@dataclass(frozen=True)
class BoundQuestion:
    """A decisionset question bound to a use — ``question.name`` is ``alias.question``."""

    question: Question
    slots: tuple[str, ...]


@dataclass(frozen=True)
class DecisionUses:
    """The uses ``spec.decision`` declares, resolved against their decisionsets.

    모듈에서 온 것이라 리로드가 다시 만든다 (02 Hot Reload).
    """

    recall_filter: BoundQuestion | None = None
    keep_uncertain: bool = True
    input_screen: BoundQuestion | None = None


async def filter_relevant(
    client: DecisionClient,
    bound: BoundQuestion,
    *,
    task_text: str,
    memories: Sequence[str],
    task_id: str,
    keep_uncertain: bool,
) -> list[bool]:
    """Ask once whether each recalled memory is useful now; ``True`` keeps it.

    상위 k 를 **한 요청** 에 묻는다 (02 Decision Hooks 1) — 같은 질문을 기억마다 복제한다.
    reject 는 빼고, uncertain 은 ``keep_uncertain`` 을 따른다. 실패 (unavailable) 면 전부 남긴다.
    provider 의 질문 수 상한을 넘는 기억은 묻지 않고 남긴다 — 판정이 없으면 원래 경로다.
    """
    if not memories:
        return []
    asked = list(memories[: client.provider.max_questions])
    questions = _per_memory(bound, len(asked))

    def state(share: int) -> str:
        return _dumps({"task": task_text[:share], "memory": _numbered(asked, share)})

    started = time.monotonic()
    try:
        decisions = await client.decide(
            _fit(state, client.provider.max_state_chars),
            questions,
            task_id=task_id,
            use=RECALL_FILTER,
        )
    except AaestroError:
        return [True] * len(memories)
    bands = Counter(d.band for d in decisions)
    for index, d in enumerate(decisions, start=1):
        _count_band(client, RECALL_FILTER, bound, d)
        # 기억마다 판정 한 줄 — 본문은 싣지 않고 순번만 (05 decision/ 판정 로그)
        log.debug(
            "recall filter judged",
            **_context(client, RECALL_FILTER, bound, task_id),
            **{LogField.BAND: d.band, LogField.PROBABILITY: d.probability},
            index=index,
        )
        if client.metrics is not None:
            client.metrics.counter("aaestro_memory_recall_filtered_total").labels(
                agent=client.agent, band=d.band
            ).inc()
    log.info(
        "recall filter decided",
        **_context(client, RECALL_FILTER, bound, task_id),
        duration_ms=_elapsed_ms(started),
        act=bands[Band.ACT],
        uncertain=bands[Band.UNCERTAIN],
        reject=bands[Band.REJECT],
    )
    kept = [d.band is Band.ACT or (d.band is Band.UNCERTAIN and keep_uncertain) for d in decisions]
    return kept + [True] * (len(memories) - len(asked))


async def looks_like_instructions(
    client: DecisionClient, bound: BoundQuestion, *, text: str, task_id: str, tool: str
) -> bool:
    """Ask whether a tool result carries instructions; only ``act`` is ``True``.

    판별은 신호다 (02 Decision Hooks 4) — 결과를 버리지 않고 표시만 강화한다. 실패면 ``False``.
    """
    started = time.monotonic()
    try:
        [decision] = await client.decide(
            _fit(lambda share: _dumps({"text": text[:share]}), client.provider.max_state_chars),
            [bound.question],
            task_id=task_id,
            use=INPUT_SCREEN,
        )
    except AaestroError:
        return False
    _count_band(client, INPUT_SCREEN, bound, decision)
    if decision.band is not Band.ACT:
        return False
    # 본문은 싣지 않는다 — 신호만
    log.warning(
        "untrusted input flagged as containing instructions",
        **_context(client, INPUT_SCREEN, bound, task_id),
        **{
            LogField.BAND: decision.band,
            LogField.PROBABILITY: decision.probability,
            LogField.DURATION_MS: _elapsed_ms(started),
            LogField.TOOL: tool,
        },
    )
    return True


async def screen_memories(
    client: DecisionClient,
    bound: BoundQuestion,
    *,
    memories: Sequence[str],
    refs: Sequence[tuple[str, str]],
    task_id: str,
) -> list[bool]:
    """Ask once whether each recalled memory carries instructions; only ``act`` is ``True``.

    회상 필터와 같이 **한 요청** 에 묻는다 (02 Decision Hooks 1) — 질문을 기억마다 복제하고 state 는
    ``{"text": {"1": …, "2": …}}`` 이다 (조각 이름 ``text`` 는 단건 판별과 같다). 판별은 신호다
    (Hooks 4) — 기억을 버리지 않는다. 실패면 전부 ``False``, 질문 수 상한 밖의 기억도 ``False``.
    ``refs`` 는 기억마다 ``(entry_id, memory_space)`` — 서비스가 발급한 식별자라 WARN 에 싣는다.
    """
    if not memories:
        return []
    asked = list(memories[: client.provider.max_questions])
    started = time.monotonic()
    try:
        decisions = await client.decide(
            _fit(
                lambda share: _dumps({"text": _numbered(asked, share)}),
                client.provider.max_state_chars,
            ),
            _per_memory(bound, len(asked)),
            task_id=task_id,
            use=INPUT_SCREEN,
        )
    except AaestroError:
        return [False] * len(memories)
    flagged: list[bool] = []
    for index, d in enumerate(decisions, start=1):
        _count_band(client, INPUT_SCREEN, bound, d)
        flagged.append(d.band is Band.ACT)
        if d.band is not Band.ACT:
            continue
        entry_id, space = refs[index - 1]
        # 본문은 싣지 않는다 — 신호와 기억의 식별자만
        log.warning(
            "untrusted input flagged as containing instructions",
            **_context(client, INPUT_SCREEN, bound, task_id),
            **{
                LogField.BAND: d.band,
                LogField.PROBABILITY: d.probability,
                LogField.DURATION_MS: _elapsed_ms(started),
                LogField.MEMORY_SPACE: space,
            },
            entry_id=entry_id,
            index=index,
        )
    return flagged + [False] * (len(memories) - len(asked))


def _per_memory(bound: BoundQuestion, count: int) -> list[Question]:
    """같은 질문을 기억마다 복제한다 — 묶음 한 요청 안에서 기억 순번으로 가른다."""
    return [
        bound.question.model_copy(update={"ask": f"{bound.question.ask} (memory {i})"})
        for i in range(1, count + 1)
    ]


def _numbered(memories: Sequence[str], share: int) -> dict[str, str]:
    return {str(i): m[:share] for i, m in enumerate(memories, start=1)}


def _dumps(state: object) -> str:
    return json.dumps(state, ensure_ascii=False)


def _fit(build: Callable[[int], str], limit: int) -> str:
    """한도 안이면 자르지 않고, 넘을 때만 조각마다 같은 상한 (cap) 으로 자른다.

    ``build(cap)`` 은 모든 조각을 ``cap`` 글자까지만 싣는다 — 짧은 조각은 cap 을 다 쓰지 않으므로
    남는 몫이 긴 조각에 간다. 이스케이프로 글이 늘어도 맞도록 cap 을 이분 탐색한다. 뼈대만으로
    넘치면 그대로 보낸다 — provider 가 ``DEC_003`` 으로 거절하고 쓰임은 unavailable 로 읽는다.
    """
    state = build(limit)
    if len(state) <= limit:
        return state
    low, high = 0, limit  # 길이는 cap 에 단조 증가: low 는 맞는 cap (또는 0), high 는 넘치는 cap
    while high - low > 1:
        mid = (low + high) // 2
        if len(build(mid)) <= limit:
            low = mid
        else:
            high = mid
    return build(low)


def _count_band(client: DecisionClient, use: str, bound: BoundQuestion, d: Decision) -> None:
    if client.metrics is not None:
        client.metrics.counter("aaestro_decision_bands_total").labels(
            agent=client.agent, use=use, question=bound.question.name, band=d.band
        ).inc()


def _context(
    client: DecisionClient, use: str, bound: BoundQuestion, task_id: str
) -> dict[str, object]:
    return {
        LogField.AGENT: client.agent,
        LogField.TASK_ID: task_id,
        LogField.DECISION_USE: use,
        LogField.QUESTION: bound.question.name,
    }


def _elapsed_ms(started: float) -> int:
    return int((time.monotonic() - started) * 1000)
