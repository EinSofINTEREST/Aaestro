"""Expected body of a login or signup refusal (#1201)."""

from __future__ import annotations

from typing import Any


def refusal(category: str, code: str, message: str, **details: str) -> dict[str, Any]:
    """거절 본문 전체 — 빠지거나 늘어난 필드가 있으면 비교가 실패한다."""
    return {
        "error": {
            "category": category,
            "code": code,
            "message": message,
            "agent": None,
            "task_id": None,
            "retryable": category == "rate_limit",
            "details": details,
        }
    }
