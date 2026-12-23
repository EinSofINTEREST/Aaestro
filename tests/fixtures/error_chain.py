"""예외 사슬 검사 헬퍼 — 거절된 값이 원인 사슬에 남았는지 본다."""

from __future__ import annotations


def chain_text(error: BaseException) -> str:
    """``__cause__`` · ``__context__`` 사슬 전체의 문자열과 args — 이름이 남았는지 본다."""
    parts: list[str] = []
    seen: set[int] = set()
    pending: list[BaseException | None] = [error]
    while pending:
        current = pending.pop()
        if current is None or id(current) in seen:
            continue
        seen.add(id(current))
        parts += [str(current), repr(current.args)]
        pending += [current.__cause__, current.__context__]
    return "\n".join(parts)
