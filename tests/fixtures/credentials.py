"""요청 헤더에 실을 수 없어 기동이 거절해야 하는 자격 (#1292)."""

from __future__ import annotations

UNSENDABLE = [
    f"front-{bad}-back" for bad in ("가", "Ā", "\udcff", "\n", "\r", "\x00", "\t", "\x7f", "\x85")
]
"""앞뒤 글자를 둔다 — 진입점이 양끝 공백을 다듬어도 검사 대상이 남는다."""
