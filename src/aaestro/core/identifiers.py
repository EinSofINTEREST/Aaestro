"""Caller-chosen identifiers — one rule for every boundary that accepts them.

호출자가 고른 식별자 (A2A 본문의 task · run · node id, 메모리 출처의 문맥 · 태그, steer 의 발행자)
를 **성질로** 검증하는 하나의 규칙 (03 A2A Client Rules 8). 경계마다 따로 두면 한쪽만 고쳐져 같은
값이 창구에 따라 다른 답을 받는다. 값 목록이 아니라 성질로 막는다 — 사유에는 값을 싣지 않는다.
"""

from __future__ import annotations

import math
import secrets
import time
import unicodedata
from collections.abc import Callable
from enum import StrEnum
from typing import Final

MAX_IDENTIFIER_CHARS: Final = 128
"""식별자 길이의 기본 상한 — 프레임워크가 만드는 값은 UUID(36자)나
ULID(26자, ``direct-`` 접두 포함 33자) 수준이다.

식별자는 로그 · 메트릭 · 메모리 출처 · 멱등 캐시 키로 그대로 흘러가므로 상한이 없으면
호출자가 그 크기를 정한다."""


class IdentifierProblem(StrEnum):
    """Why a value is not an acceptable identifier — the closed set of reasons.

    식별자로 받을 수 없는 사유. 값이 곧 거절 사유의 이름이다 (값 자체는 어디에도 싣지 않는다).
    """

    NOT_STRING = "not_string"
    EMPTY = "empty"
    TOO_LONG = "too_long"
    UNPRINTABLE = "unprintable_characters"
    SURROUNDING_WHITESPACE = "surrounding_whitespace"


def identifier_problem(
    value: object, *, max_chars: int = MAX_IDENTIFIER_CHARS, trimmed: bool = True
) -> IdentifierProblem | None:
    """Return why ``value`` is not an identifier, or None when it is one.

    식별자가 아닌 이유를 돌려준다 — 식별자면 None.

    순서는 고정이다: 문자열 → 비어 있음 → 길이 → 출력 가능 → 앞뒤 공백.
    제어 문자는 로그 줄을 위조하고, 앞뒤 공백은 같아 보이는 다른 키를 만든다. 보이지 않지만 출력
    가능한 문자 (U+FE0F 등) 는 둔다 — 줄을 나누지 못한다.

    Args:
        value: The caller's value — anything; 문자열이 아니면 ``NOT_STRING``.
        max_chars: Length cap in characters.
        trimmed: 앞뒤 공백을 거절할지. 키로 쓰이지 않는 표시용 이름 (steer 발행자) 만 False.

    Returns:
        The first problem found, or None.
    """
    if not isinstance(value, str):
        # 숫자 · 객체를 str() 로 접으면 서로 다른 입력이 같은 id 가 된다
        return IdentifierProblem.NOT_STRING
    # 앞뒤 공백을 받는 쪽에서는 공백만인 값도 비어 있는 것이다 — 아니면 보이지 않는 이름이 통과한다.
    # 거절하는 쪽에서는 공백만인 값이 앞뒤 공백 사유로 걸린다
    if not value or (not trimmed and not value.strip()):
        return IdentifierProblem.EMPTY
    if len(value) > max_chars:
        return IdentifierProblem.TOO_LONG
    if not value.isprintable():
        return IdentifierProblem.UNPRINTABLE
    if trimmed and value != value.strip():
        return IdentifierProblem.SURROUNDING_WHITESPACE
    return None


MAX_TARGET_CHARS = 512
"""판정 대상 (target) 의 형식 — 1..``MAX_TARGET_CHARS`` 자, 유니코드 공백과 범주 C* 문자 (C0 · DEL ·
C1 · bidi 등 서식 · surrogate · 사설 영역 · 미할당) 없음 (#869: 로그 위조 방지).
레지스트리 요청 모델과 강제 지점이 같은 정의를 쓴다 — 호출자가 고른 host · 도구 이름이
레지스트리 400 을 만들지 못하게 (#790)."""


def target_is_valid(target: str) -> bool:
    """레지스트리 요청 모델의 ``target`` 과 같은 판정 — 강제 지점이 묻기 전에 거른다 (#790)."""
    return 0 < len(target) <= MAX_TARGET_CHARS and not any(
        c.isspace() or unicodedata.category(c)[0] == "C" for c in target
    )


_ULID_ALPHABET: Final = "0123456789abcdefghjkmnpqrstvwxyz"
ULID_CHARS: Final = 26
_ULID_TIME_LIMIT: Final = 1 << 48


def new_ulid(*, clock: Callable[[], float] | None = None) -> str:
    """Issue a lowercase ULID: 48-bit millisecond time + 80 random bits, Crockford base32.

    소문자 ULID 를 발급한다 — 배포 id · run id 가 시간순으로 정렬된다. 같은 밀리초 안의 단조
    증가는 보장하지 않는다.

    Raises:
        ValueError: The clock value is outside the 48-bit millisecond range.
    """
    millis = math.floor((clock or time.time)() * 1000)
    if not 0 <= millis < _ULID_TIME_LIMIT:
        raise ValueError("ulid time out of range")
    number = (millis << 80) | secrets.randbits(80)
    return "".join(_ULID_ALPHABET[(number >> shift) & 31] for shift in range(125, -1, -5))


def is_ulid(value: object) -> bool:
    """Whether ``value`` is a lowercase 26-char ULID as ``new_ulid`` issues it.

    ``new_ulid`` 가 발급하는 형식인가 (첫 글자 0~7 — 128비트에 들어가는 값).
    """
    return (
        isinstance(value, str)
        and len(value) == ULID_CHARS
        and value[0] in "01234567"
        and all(c in _ULID_ALPHABET for c in value)
    )


__all__ = [
    "ULID_CHARS",
    "is_ulid",
    "new_ulid",
    "MAX_IDENTIFIER_CHARS",
    "MAX_TARGET_CHARS",
    "IdentifierProblem",
    "identifier_problem",
    "target_is_valid",
]
