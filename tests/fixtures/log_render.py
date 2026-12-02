"""Render captured structlog entries the way production does — exception chain included."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from structlog.processors import format_exc_info


def rendered(logs: Iterable[dict[str, Any]]) -> str:
    """Everything the log lines would print, including ``exc_info`` 's ``__cause__`` chain.

    ``repr`` 은 원인 체인을 보여 주지 않는다 — 운영 렌더러 (``format_exc_info``) 로 펼쳐 본다.
    """
    return "\n".join(repr(format_exc_info(None, "", dict(line))) for line in logs)
