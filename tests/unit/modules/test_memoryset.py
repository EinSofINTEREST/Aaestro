"""Unit tests for the memoryset loader."""

from __future__ import annotations

import json

import pytest

from aaestro.core.errors import AaestroError
from aaestro.modules.memoryset import (
    MemoryKind,
    MemoryScope,
    MemorysetLoader,
    check_attachment_scope,
)
from aaestro.modules.registry import ModuleRegistry
from tests.fixtures.registry import fixture_registry


@pytest.fixture
def loader() -> MemorysetLoader:
    return MemorysetLoader(fixture_registry())


def test_load_local_scope_policy(loader):
    memoryset = loader.load("memorysets/agent-longterm@0.2.0")
    spec = memoryset.manifest.spec

    assert memoryset.scope is MemoryScope.LOCAL
    assert spec.index.embedding.dimensions == 1536
    assert spec.recall.budget_tokens == 2000
    assert spec.curation is not None
    assert spec.curation.keep_kinds == (MemoryKind.FACT, MemoryKind.SUMMARY)
    assert spec.curation.decisionset_ref == "decisionsets/memory-curation@0.1.0"
    assert spec.curation.question_name == "worth_keeping"


def test_run_scope_with_curation(loader):
    memoryset = loader.load("memorysets/run-scratch@0.2.0")

    assert memoryset.scope is MemoryScope.RUN
    assert memoryset.declares_curation is True


def test_attachment_scope_match_passes(loader):
    memoryset = loader.load("memorysets/agent-longterm@0.2.0")

    check_attachment_scope(memoryset, MemoryScope.LOCAL)


def test_attachment_scope_mismatch_raises_mod_003(loader):
    """부착 위치와 선언 스코프 불일치 — 04 Attachment 규칙 4."""
    memoryset = loader.load("memorysets/agent-longterm@0.2.0")

    with pytest.raises(AaestroError) as exc_info:
        check_attachment_scope(memoryset, MemoryScope.GROUP)

    assert exc_info.value.code == "MOD_003"


def _write_memoryset(tmp_path, spec_body: str):
    module = tmp_path / "modules" / "memorysets" / "custom" / "0.1.0"
    module.mkdir(parents=True)
    (module / "memoryset.yaml").write_text(
        "apiVersion: aaestro/v1\nkind: Memoryset\nmetadata:\n"
        "  name: custom\n  version: 0.1.0\nspec:\n" + spec_body,
        encoding="utf-8",
    )
    return MemorysetLoader(ModuleRegistry.under(tmp_path))


INDEX = """  index:
    embedding:
      provider: p
      model: m
      dimensions: 8
"""


@pytest.mark.parametrize("scope", ["local", "group", "global"])
def test_persistent_scope_without_curation_raises_mod_003(tmp_path, scope):
    """영구 스코프는 정리 정책 필수."""
    loader = _write_memoryset(tmp_path, f"  scope: {scope}\n" + INDEX)

    with pytest.raises(AaestroError) as exc_info:
        loader.load("memorysets/custom@0.1.0")

    assert exc_info.value.code == "MOD_003"


def test_run_scope_without_curation_is_allowed(tmp_path):
    loader = _write_memoryset(tmp_path, "  scope: run\n" + INDEX)

    assert loader.load("memorysets/custom@0.1.0").scope is MemoryScope.RUN


def test_overlap_must_be_smaller_than_chunk(tmp_path):
    loader = _write_memoryset(
        tmp_path,
        "  scope: run\n" + INDEX + "    chunk:\n      max_tokens: 100\n      overlap_tokens: 100\n",
    )

    with pytest.raises(AaestroError) as exc_info:
        loader.load("memorysets/custom@0.1.0")

    assert exc_info.value.code == "MOD_003"


def test_zero_hybrid_weights_are_rejected(tmp_path):
    loader = _write_memoryset(
        tmp_path,
        "  scope: run\n" + INDEX + "    hybrid:\n      vector_weight: 0\n      lexical_weight: 0\n",
    )

    with pytest.raises(AaestroError) as exc_info:
        loader.load("memorysets/custom@0.1.0")

    assert exc_info.value.code == "MOD_003"


def test_embedding_input_limit_is_optional_and_loaded(tmp_path):
    loader = _write_memoryset(tmp_path, "  scope: run\n" + INDEX + "      max_input_chars: 500\n")

    embedding = loader.load("memorysets/custom@0.1.0").manifest.spec.index.embedding
    assert embedding.max_input_chars == 500


@pytest.mark.parametrize("value", ["0", "-1", "true", "'500'", "500.0"])
def test_embedding_input_limit_must_be_a_positive_integer(tmp_path, value):
    loader = _write_memoryset(
        tmp_path, "  scope: run\n" + INDEX + f"      max_input_chars: {value}\n"
    )

    with pytest.raises(AaestroError) as exc_info:
        loader.load("memorysets/custom@0.1.0")

    assert exc_info.value.code == "MOD_003"


def test_invalid_scope_raises_mod_003(tmp_path):
    loader = _write_memoryset(tmp_path, "  scope: task\n" + INDEX)

    with pytest.raises(AaestroError) as exc_info:
        loader.load("memorysets/custom@0.1.0")

    assert exc_info.value.code == "MOD_003"


def test_recall_k_above_the_search_limit_is_mod_003(tmp_path):
    """Memory Service 가 거절할 k 는 로드에서 막는다 — 상한은 서비스와 같은 상수다."""
    from aaestro.memory.http import MAX_SEARCH_K

    too_big = _write_memoryset(
        tmp_path, f"  scope: run\n{INDEX}  recall:\n    k: {MAX_SEARCH_K + 1}\n"
    )
    with pytest.raises(AaestroError) as exc_info:
        too_big.load("memorysets/custom@0.1.0")
    assert exc_info.value.code == "MOD_003"

    # 같은 상수의 경계 — 상한 자체는 통과한다
    (tmp_path / "ok").mkdir()
    ok = _write_memoryset(
        tmp_path / "ok", f"  scope: run\n{INDEX}  recall:\n    k: {MAX_SEARCH_K}\n"
    )
    assert ok.load("memorysets/custom@0.1.0").manifest.spec.recall.k == MAX_SEARCH_K


@pytest.mark.parametrize("field", ["vector_weight", "lexical_weight"])
@pytest.mark.parametrize("value", [".inf", "-.inf", ".nan"])
def test_non_finite_hybrid_weight_is_rejected(tmp_path, field, value):
    loader = _write_memoryset(
        tmp_path, "  scope: run\n" + INDEX + f"    hybrid:\n      {field}: {value}\n"
    )

    with pytest.raises(AaestroError) as exc_info:
        loader.load("memorysets/custom@0.1.0")

    assert exc_info.value.code == "MOD_003"


QUESTION = "decisionsets/memory-curation@0.1.0#worth_keeping"


def _curation(**fields: object) -> str:
    body = {"trigger_entries": 10, "keep_kinds": ["fact"], "question": QUESTION, **fields}
    return "  curation:\n" + "".join(f"    {k}: {json.dumps(v)}\n" for k, v in body.items())


def _load_error(tmp_path, spec_body: str) -> AaestroError:
    loader = _write_memoryset(tmp_path, spec_body)
    with pytest.raises(AaestroError) as exc_info:
        loader.load("memorysets/custom@0.1.0")
    return exc_info.value


@pytest.mark.parametrize("scope", ["local", "group", "global", "run"])
def test_curation_defaults_apply_when_omitted(tmp_path, scope):
    loader = _write_memoryset(tmp_path, f"  scope: {scope}\n" + INDEX + _curation())

    curation = loader.load("memorysets/custom@0.1.0").manifest.spec.curation

    assert curation is not None
    assert (curation.grace_days, curation.max_tombstones_per_pass) == (7, 50)
    assert curation.keep_kinds == (MemoryKind.FACT,)


def test_curation_accepts_an_empty_keep_kinds(tmp_path):
    loader = _write_memoryset(tmp_path, "  scope: local\n" + INDEX + _curation(keep_kinds=[]))

    assert loader.load("memorysets/custom@0.1.0").manifest.spec.curation.keep_kinds == ()


@pytest.mark.parametrize("field", ["trigger_entries", "grace_days", "max_tombstones_per_pass"])
@pytest.mark.parametrize("value", [0, -1, True, "5"])
def test_curation_integer_field_not_a_positive_integer_raises_mod_003(tmp_path, field, value):
    err = _load_error(tmp_path, "  scope: local\n" + INDEX + _curation(**{field: value}))

    assert err.code == "MOD_003"
    assert any(e["field"] == f"spec.curation.{field}" for e in err.details["errors"])


@pytest.mark.parametrize("field", ["trigger_entries", "keep_kinds", "question"])
def test_curation_missing_required_field_raises_mod_003(tmp_path, field):
    body = _curation().replace(f"    {field}:", "    dropped_" + field + ":")
    err = _load_error(tmp_path, "  scope: local\n" + INDEX + body)

    assert err.code == "MOD_003"


def test_curation_unknown_keep_kind_raises_mod_003(tmp_path):
    err = _load_error(tmp_path, "  scope: local\n" + INDEX + _curation(keep_kinds=["memo"]))

    assert err.code == "MOD_003"


@pytest.mark.parametrize(
    "question",
    [
        "decisionsets/memory-curation@0.1.0",  # 질문 없음
        "decisionsets/memory-curation@0.1.0#Worth",  # 질문 이름 규칙 밖
        "promptsets/memory-curation@0.1.0#worth_keeping",  # 다른 모듈 종류
        "decisionsets/memory-curation@latest#worth_keeping",  # 고정되지 않은 버전
        "memory-curation.worth_keeping",  # 에이전트 쓰임의 alias 형식
    ],
)
def test_curation_question_format_violation_raises_mod_003_without_the_value(tmp_path, question):
    err = _load_error(tmp_path, "  scope: local\n" + INDEX + _curation(question=question))

    assert err.code == "MOD_003"
    assert any(e["field"] == "spec.curation.question" for e in err.details["errors"])
    assert question not in json.dumps({"m": err.message, "d": err.details}, default=str)


@pytest.mark.parametrize(
    "retention",
    [
        "  retention:\n    ttl_days: 30\n",
        "  retention:\n    compaction:\n      trigger_entries: 10\n",
    ],
)
def test_legacy_retention_key_raises_mod_003(tmp_path, retention):
    """TTL · compaction 정책은 없어졌다 — 옛 키는 모르는 키로 거절한다 (호환 분기 없음)."""
    err = _load_error(tmp_path, "  scope: run\n" + INDEX + retention)

    assert err.code == "MOD_003"
    assert any(e["field"] == "spec.retention" for e in err.details["errors"])


@pytest.mark.parametrize("key", ["provider", "mode"])
def test_curation_provider_and_mode_are_not_memoryset_keys(tmp_path, key):
    """provider · 모드는 Memory Service 설정이 정한다."""
    err = _load_error(tmp_path, "  scope: local\n" + INDEX + _curation(**{key: "x"}))

    assert err.code == "MOD_003"
