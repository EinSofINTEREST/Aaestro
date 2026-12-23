"""Rendezvous hashing — one scoring rule for every place that pins a key to a member.

키를 구성원 (레플리카 번호 · 주소) 에 고정하는 점수 하나. runtime 의 노드 태스크 라우팅 (#743) 과
agentd 의 A2A 레플리카 선택 (#853) 이 같은 함수를 쓴다
입력 바이트를 바꾸면 재개가 다른 레플리카로 간다.
"""

from __future__ import annotations

import hashlib


def rendezvous(key: str, member: int | str) -> bytes:
    """Score of a key · member pair — the highest-scoring member takes the key.

    키 · 구성원 쌍의 점수. 가장 큰 구성원이 키를 받는다 (프로세스를 넘어 같다).
    """
    return hashlib.blake2b(f"{key}|{member}".encode(), digest_size=8).digest()
