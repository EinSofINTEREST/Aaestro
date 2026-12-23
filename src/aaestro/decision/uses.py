"""Decision uses inside the agent loop — recall filter, input screen, tool gate, decision node.

결정 모델의 쓰임 (02 Decision Hooks, #596 · #785 · #597). 모두 원래 경로를 바꾸지 않는 층이다:
provider 가 실패하면 (``AaestroError``) 결정 모델이 없을 때와 같은 답을 돌려준다 (01 Decision
Models 2). 호출 실패의 메트릭 · WARN 은 ``DecisionClient`` 가 이미 남기므로 여기서는 다시 세지
않는다.

이 모듈은 egress 프록시도 import 하는 ``aaestro.decision`` 패키지에 있다 — agentd · memory ·
modules 를 import 하지 않는다.
"""

from __future__ import annotations

import json
import time
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from typing import TYPE_CHECKING, Any, Final

import structlog

from aaestro.core.decision import USE_SHAPES, Band, Question
from aaestro.core.errors import AaestroError
from aaestro.observability.logging import LogField

if TYPE_CHECKING:
    from aaestro.core.decision import Decision
    from aaestro.decision.client import DecisionClient

log = structlog.get_logger(__name__)

RECALL_FILTER: Final = "recall_filter"
MEMORY_SCREEN: Final = "memory_screen"
"""회상 기억의 입력 판별 — manifest 키는 ``input_screen`` 하나, 묶음 모양이라 구간을 따로 읽는다."""
INPUT_SCREEN: Final = "input_screen"
TOOL_GATE: Final = "tool_gate"
"""05 의 ``decision_use`` 값 — manifest 키 ``tool_gates`` 와 다르다."""
NODE: Final = "node"
"""그래프 decision 노드의 태스크 (02 Decision Tasks)."""
RECALL_FILTER_SLOTS: Final = USE_SHAPES[RECALL_FILTER].slots or frozenset()
MEMORY_SCREEN_SLOTS: Final = USE_SHAPES[MEMORY_SCREEN].slots or frozenset()
INPUT_SCREEN_SLOTS: Final = USE_SHAPES[INPUT_SCREEN].slots or frozenset()
TOOL_GATE_SLOTS: Final = USE_SHAPES[TOOL_GATE].slots or frozenset()
"""쓰임이 채우는 state 조각 — decisionset 의 선언과 같아야 한다 (04 Decisionset Rules 5)."""


@dataclass(frozen=True)
class BoundQuestion:
    """A decisionset question bound to a use — ``question.name`` is ``alias.question``."""

    question: Question
    slots: tuple[str, ...]


@dataclass(frozen=True)
class ToolGate:
    """One ``spec.decision.tool_gates`` entry bound to its question."""

    tools: tuple[str, ...]
    """도구 이름 glob — 네임스페이스 이름 기준 (``mcp__mail__*``)."""
    bound: BoundQuestion
    block_uncertain: bool
    block_unavailable: bool

    def matches(self, tool: str) -> bool:
        return any(fnmatchcase(tool, pattern) for pattern in self.tools)


@dataclass(frozen=True)
class DecisionUses:
    """The uses ``spec.decision`` declares, resolved against their decisionsets.

    모듈에서 온 것이라 리로드가 다시 만든다 (02 Hot Reload).
    """

    recall_filter: BoundQuestion | None = None
    keep_uncertain: bool = True
    input_screen: BoundQuestion | None = None
    memory_screen: BoundQuestion | None = None
    """``input_screen`` 과 같은 질문 · 조각, 구간만 ``memory_screen`` 쓰임의 것."""
    tool_gates: tuple[ToolGate, ...] = ()
    node_questions: Mapping[str, BoundQuestion] = field(default_factory=dict)
    """sets 의 모든 질문 (``alias.question`` → 질문) — 그래프 decision 노드가 고른다."""

    def gate_for(self, tool: str) -> ToolGate | None:
        """선언 순서상 처음 맞는 게이트 — 한 호출은 한 번만 판정한다 (02 Decision Hooks 1)."""
        return next((gate for gate in self.tool_gates if gate.matches(tool)), None)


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
    started = time.monotonic()
    try:
        decisions = await client.decide(
            _fit(recall_state(task_text, asked), client.provider.max_state_chars),
            per_memory(bound.question, len(asked)),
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
            _fit(memory_screen_state(asked), client.provider.max_state_chars),
            per_memory(bound.question, len(asked)),
            task_id=task_id,
            use=MEMORY_SCREEN,
        )
    except AaestroError:
        return [False] * len(memories)
    flagged: list[bool] = []
    for index, d in enumerate(decisions, start=1):
        _count_band(client, MEMORY_SCREEN, bound, d)
        flagged.append(d.band is Band.ACT)
        if d.band is not Band.ACT:
            continue
        entry_id, space = refs[index - 1]
        # 본문은 싣지 않는다 — 신호와 기억의 식별자만
        log.warning(
            "untrusted input flagged as containing instructions",
            **_context(client, MEMORY_SCREEN, bound, task_id),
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


async def judge_tool_call(
    client: DecisionClient,
    gate: ToolGate,
    *,
    task_input: Mapping[str, Any],
    tool: str,
    arguments: Mapping[str, Any],
    task_id: str,
) -> Band | None:
    """Ask once whether a gated tool call fits the task input; ``None`` is unavailable.

    state 는 태스크 입력과 호출 (이름 · 인자) 뿐이다 — 렌더된 프롬프트 · 대화를 보내지 않는다
    (02 Decision Hooks 5). 구간을 어떻게 읽을지 (차단 · 실행) 는 호출자가 게이트 선언으로 정한다.
    """
    bound = gate.bound
    state = tool_gate_state(task_input, tool, arguments)
    started = time.monotonic()
    try:
        [decision] = await client.decide(
            _fit(state, client.provider.max_state_chars),
            [bound.question],
            task_id=task_id,
            use=TOOL_GATE,
        )
    except AaestroError:
        return None
    _count_band(client, TOOL_GATE, bound, decision)
    # 인자 · 입력 값은 싣지 않는다
    log.info(
        "tool gate judged",
        **_context(client, TOOL_GATE, bound, task_id),
        **{
            LogField.BAND: decision.band,
            LogField.PROBABILITY: decision.probability,
            LogField.DURATION_MS: _elapsed_ms(started),
            LogField.TOOL: tool,
        },
    )
    return decision.band


async def decide_node(
    client: DecisionClient,
    bound: BoundQuestion,
    *,
    task_input: Mapping[str, Any],
    task_id: str,
) -> Decision | None:
    """Answer a graph decision node's question once; ``None`` is unavailable.

    state 는 질문의 조각 이름 → 태스크 입력 값이다 (02 Decision Tasks). 값은 텍스트로 싣는다 —
    문자열은 그대로, 그 밖은 JSON. 조각이 입력과 맞는지는 호출자가 먼저 본다.
    """
    texts = slot_texts(task_input, bound.slots)
    started = time.monotonic()

    def build(share: int) -> str:
        return _dumps({slot: text[:share] for slot, text in texts.items()})

    limit = client.provider.max_state_chars
    state = _fit(build, limit)
    # 전체 직렬화는 하지 않는다 — 보낸 state (많아야 limit 글자) 를 읽어 원래 조각과 견준다
    kept = json.loads(state)
    cut = sorted(slot for slot in texts if kept[slot] != texts[slot])
    if cut:
        # 값은 싣지 않는다 — 잘린 조각 이름과 길이만
        log.warning(
            "decision state truncated",
            **_context(client, NODE, bound, task_id),
            truncated_slots=cut,
            original_chars=sum(len(t) for t in texts.values()),
            limit=limit,
        )
    try:
        [decision] = await client.decide(state, [bound.question], task_id=task_id, use=NODE)
    except AaestroError:
        return None
    _count_band(client, NODE, bound, decision)
    # 입력 값은 싣지 않는다
    log.info(
        "decision node judged",
        **_context(client, NODE, bound, task_id),
        **{
            LogField.BAND: decision.band,
            LogField.PROBABILITY: decision.probability,
            LogField.DURATION_MS: _elapsed_ms(started),
        },
    )
    return decision


def tool_gate_state(
    task_input: Mapping[str, Any], tool: str, arguments: Mapping[str, Any]
) -> Callable[[int], str]:
    """The tool gate's state builder — ``build(share)`` cuts each text to ``share`` characters.

    도구 게이트와 보정 (``decision calibrate``) 이 같은 함수로 짓는다 — ``tool_call`` 은 문자열이
    아니라 ``{"name", "arguments"}`` 객체다 (``slot_texts`` 의 규칙과 다르다).
    """
    task_text = _dumps(task_input)
    args_text = _dumps(arguments)

    def build(share: int) -> str:
        call = {"name": tool, "arguments": args_text[:share]}
        return _dumps({"task": task_text[:share], "tool_call": call})

    return build


def slot_texts(values: Mapping[str, Any], slots: Sequence[str]) -> dict[str, str]:
    """The question's state slots as text, in declared order — strings as is, the rest as JSON.

    decision 노드와 보정 (``decision calibrate``) 이 같은 규칙으로 state 를 짓는다 — 보정한 구간이
    운영에서 보내는 모양에 맞게.
    """
    return {slot: _text(values[slot]) for slot in slots}


def state_text(values: Mapping[str, Any], slots: Sequence[str]) -> str:
    """The serialized state a decision node sends when nothing is truncated."""
    return _dumps(slot_texts(values, slots))


def _text(value: object) -> str:
    return value if isinstance(value, str) else _dumps(value)


def per_memory(question: Question, count: int) -> list[Question]:
    """The question copied once per memory — a bundle tells memories apart by their number.

    같은 질문을 기억마다 복제한다 — 묶음 한 요청 안에서 기억 순번으로 가른다. 회상 필터 · 회상
    기억 판별과 묶음 보정 (``decision calibrate``) 이 같은 함수를 쓴다.
    """
    return [
        question.model_copy(update={"ask": f"{question.ask} (memory {i})"})
        for i in range(1, count + 1)
    ]


def recall_task_text(task_input: Mapping[str, Any]) -> str:
    """The recall filter's task text — the task input as JSON, not the rendered prompt."""
    return _dumps(task_input)


def recall_state(task_text: str, memories: Sequence[str]) -> Callable[[int], str]:
    """The recall filter's bundled state builder — ``build(share)`` cuts each text to ``share``."""
    return lambda share: _dumps({"task": task_text[:share], "memory": _numbered(memories, share)})


def memory_screen_state(memories: Sequence[str]) -> Callable[[int], str]:
    """The recalled-memory screen's bundled state builder (``{"text": {"1": …}}``)."""
    return lambda share: _dumps({"text": _numbered(memories, share)})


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
