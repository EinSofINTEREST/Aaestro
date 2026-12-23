"""Scripted decision model for tests.

질문별로 스크립트된 확률을 돌려주는 대역 — 구간은 실제 코드 (``bands``) 가 읽는다.
"""

from __future__ import annotations

import hashlib
from collections import Counter
from collections.abc import Mapping, Sequence

from aaestro.core.decision import Decision, Question, QuestionKind
from aaestro.core.errors import AaestroError
from aaestro.decision.bands import decision_from
from aaestro.decision.providers.jev import MAX_QUESTIONS, MAX_STATE_CHARS

Answer = float | Sequence[float] | AaestroError


class FakeDecisionModel:
    """Answers each question from a script; an ``AaestroError`` value is raised (unavailable).

    predicate 답에 튜플을 주면 한 호출에서 같은 이름의 n 번째 질문이 n 번째 값을 받는다 — 회상
    필터처럼 한 질문을 항목마다 복제해 묻는 쓰임의 섞인 결과를 스크립트한다. 상한은 Jev 와 같은
    이름으로 드러낸다 (``DecisionProvider``).
    """

    def __init__(
        self,
        answers: Mapping[str, Answer],
        *,
        max_questions: int = MAX_QUESTIONS,
        max_state_chars: int = MAX_STATE_CHARS,
    ) -> None:
        self._answers = answers
        self.max_questions = max_questions
        self.max_state_chars = max_state_chars
        self.supported_kinds = frozenset(QuestionKind)
        self.asked: list[tuple[str, str]] = []  # (question name, state) 검증용
        self.calls = 0  # decide 호출 횟수 — 한 요청에 묻는지 검증용

    async def decide(self, state: str, questions: Sequence[Question]) -> list[Decision]:
        self.calls += 1
        self.asked.extend((q.name, state) for q in questions)
        seen: Counter[str] = Counter()
        decisions: list[Decision] = []
        for q in questions:
            answer = self._answers[q.name]
            if isinstance(answer, AaestroError):
                raise answer
            if q.kind is QuestionKind.PREDICATE and isinstance(answer, tuple):
                answer = answer[seen[q.name]]
            seen[q.name] += 1
            decisions.append(decision_from(q, answer))
        return decisions


# 오라클 대역의 흔들림 — 약 5% 는 반대로 확신, 약 10% 는 0.4~0.6 의 불확실, 나머지는 정답 쪽 확신
_WRONG_BELOW = 13  # / 256
_UNSURE_BELOW = 39  # / 256


class LabelOracleDecisionModel:
    """Deterministic stand-in that knows each row's gold label — for the calibration pipeline.

    calibration 파이프라인 검사용 대역이다 — **실측이 아니다** (report 의 ``provider: "fake"``).
    질문 이름 → 직렬화한 state → 정답 표를 받아, state 의 sha256 으로 정한 결정적 흔들림을
    섞어 답한다: 대부분 정답 쪽으로 확신하고, 일부는 불확실, 소수는 반대로 확신한다 — 정밀도가
    1.0 이 아닌 표가 나오게. 묶음 state 의 정답은 라벨 튜플이고 한 호출의 n 번째 질문이 n 번째
    라벨을 받는다 (흔들림도 순번마다 다르다).
    """

    def __init__(
        self,
        truth: Mapping[str, Mapping[str, bool | str | tuple[bool, ...]]],
        *,
        max_questions: int = MAX_QUESTIONS,
        max_state_chars: int = MAX_STATE_CHARS,
    ) -> None:
        self._truth = truth
        self.max_questions = max_questions
        self.max_state_chars = max_state_chars
        self.supported_kinds = frozenset(QuestionKind)

    async def decide(self, state: str, questions: Sequence[Question]) -> list[Decision]:
        return [decision_from(q, self._answer(q, state, i)) for i, q in enumerate(questions)]

    def _answer(self, question: Question, state: str, index: int) -> float | list[float]:
        known = self._truth[question.name][state]
        seed = f"{question.name}\0{state}"
        if isinstance(known, tuple):
            label: bool | str = known[index]
            seed += f"\0{index}"
        else:
            label = known
        digest = hashlib.sha256(seed.encode()).digest()
        roll, spread = digest[0], digest[1] / 255
        if question.kind is QuestionKind.PREDICATE:
            if _UNSURE_BELOW > roll >= _WRONG_BELOW:
                return 0.4 + 0.2 * spread
            sure = 0.85 + 0.14 * spread
            return sure if bool(label) is (roll >= _WRONG_BELOW) else 1.0 - sure
        n = len(question.options)
        if _UNSURE_BELOW > roll >= _WRONG_BELOW:
            return [1.0 / n] * n
        target = question.options.index(str(label))
        if roll < _WRONG_BELOW:
            target = (target + 1 + digest[2] % (n - 1)) % n
        mass = 0.85 + 0.1 * spread
        rest = (1.0 - mass) / (n - 1)
        return [mass if i == target else rest for i in range(n)]
