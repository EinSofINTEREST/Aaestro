"""요청 헤더에 실을 수 없어 기동이 거절해야 하는 자격 (#1292)."""

from __future__ import annotations

PADDED = ["front-back ", " front-back", "front-back\xa0", "front-back\n"]
"""양끝 공백 — 몰래 다듬지 않고 거절한다."""
UNSENDABLE = [
    *PADDED,
    *(
        f"front-{bad}-back"
        for bad in ("가", "Ā", "\udcff", "\n", "\r", "\x00", "\t", "\x7f", "\x85")
    ),
]
