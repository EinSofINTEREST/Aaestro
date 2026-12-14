"""``access/model.py`` 판정 대상 형식 — 레지스트리 모델과 강제 지점이 같은 정의 (#790)."""

import pytest
from pydantic import ValidationError

from aaestro.access.model import MAX_TARGET_CHARS, target_is_valid
from aaestro.orchestrator.access_api import GrantRequest

CASES = ["", "a", "a" * MAX_TARGET_CHARS, "a" * (MAX_TARGET_CHARS + 1), "a b", "a\nb", "a\x00b",
         "corp/search", "host:8443", "search\udc80", "a\u00a0b", "a\u3000b", "a\u2028b", "a\x7fb",
         "a\x85b", "a\u202eb", "a\u2066b", "a\ue000b", "a\u0378b",
         "한글.example", "a\U0001f600b", "\U0001f600" * MAX_TARGET_CHARS,
         "\U0001f600" * (MAX_TARGET_CHARS + 1)]  # fmt: skip


@pytest.mark.parametrize("target", CASES)
def test_the_registry_model_accepts_exactly_what_the_enforcement_points_accept(target):
    try:
        GrantRequest(agent="a", kind="egress", target=target, ttl_s=1, reason="r", requested_by="s")
        accepted = True
    except ValidationError:
        accepted = False
    assert accepted == target_is_valid(target)


@pytest.mark.parametrize("target", ["a\x7fb", "a\x85b", "a\u202eb", "a\ue000b", "a\u0378b"])
def test_target_is_valid_refuses_category_c(target):
    assert not target_is_valid(target)


def test_target_is_valid_keeps_letters_of_any_script():
    assert target_is_valid("한글.example") and target_is_valid("corp/search")
