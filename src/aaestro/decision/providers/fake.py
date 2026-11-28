"""Scripted decision model for tests.

질문별로 스크립트된 확률을 돌려주는 대역 — 구간은 실제 코드 (``bands``) 가 읽는다.
"""

from __future__ import annotations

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
