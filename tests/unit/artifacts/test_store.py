"""Artifact store tests.

02 Output Discipline 은 대용량 산출물을 output 에 직접 싣지 말고 참조로
전달하라고 규정하는데, `ArtifactStore` 는 **계약만 있고 구현도 주입도
없었다** — 모든 skill 이 `ctx.artifacts is None` 을 받았다 (#139).
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from aaestro.artifacts import FilesystemArtifactStore, parse_ref
from aaestro.artifacts.store import (
    MAX_KEY_CHARS,
    MAX_KEY_SEGMENT_CHARS,
    MAX_REF_CHARS,
    MAX_SCOPE_CHARS,
    ArtifactRef,
    digest_key,
    validate_key,
)
from aaestro.core.errors import AaestroError, ErrorCode


@pytest.fixture
def store(tmp_path) -> FilesystemArtifactStore:
    return FilesystemArtifactStore(root=tmp_path, scope="researcher")


# --- 저장과 회수 ----------------------------------------------------------------


async def test_a_stored_artifact_reads_back_identically(store):
    payload = b"# report\n\xff\x00 binary safe"

    ref = await store.put("reports/final.md", payload)

    assert await store.get(ref) == payload


async def test_the_reference_is_opaque_not_a_host_path(store):
    """호스트 경로를 노출하면 backend 교체 시 참조가 깨진다."""
    ref = await store.put("out.txt", b"x")

    assert ref == "artifact://researcher/out.txt"
    assert str(store.root) not in ref


async def test_nested_keys_are_supported(store):
    ref = await store.put("a/b/c/deep.txt", b"deep")

    assert await store.get(ref) == b"deep"
    assert "a/b/c/deep.txt" in store.stored_keys()


async def test_an_unknown_reference_is_not_found(store):
    with pytest.raises(AaestroError) as exc_info:
        await store.get("artifact://researcher/never-stored")

    assert exc_info.value.code == ErrorCode.NF_001


async def test_storing_the_same_key_twice_overwrites(store):
    await store.put("k", b"first")
    ref = await store.put("k", b"second")

    assert await store.get(ref) == b"second"


# --- 경로 탈출 차단 --------------------------------------------------------------


@pytest.mark.parametrize(
    "key",
    [
        "../escape",
        "/absolute",
        "",
        "a/../../x",
        "sub/../ok",
        "..",
        "a//b",
        "ok.txt\n",
        "a/.hidden",
        ".a",
        "a/.",
        "a/..",
    ],
)
async def test_a_key_cannot_escape_the_store_root(store, key):
    """`../` 한 조각이면 루트 밖 어디든 쓸 수 있다."""
    with pytest.raises(AaestroError) as exc_info:
        await store.put(key, b"x")

    assert exc_info.value.code == ErrorCode.VAL_002


@pytest.mark.parametrize("key", ["ok.txt", "a/b.txt", "a-b_c.1/d.txt"])
def test_safe_keys_are_accepted(key):
    assert validate_key(key) == key


async def test_a_traversing_reference_is_rejected_on_read(store):
    """쓰기만 막고 읽기를 열어두면 탈출 경로가 그대로 남는다."""
    with pytest.raises(AaestroError) as exc_info:
        await store.get("artifact://researcher/../../etc/passwd")

    assert exc_info.value.code == ErrorCode.VAL_002


# --- 스코프 경계 ----------------------------------------------------------------


async def test_a_reference_from_another_scope_is_refused(store):
    """다른 스코프의 참조를 읽어주면 스코프 경계가 무의미해진다."""
    with pytest.raises(AaestroError) as exc_info:
        await store.get("artifact://someone-else/thing")

    assert exc_info.value.code == ErrorCode.NF_001


async def test_the_same_key_in_two_scopes_does_not_collide(tmp_path):
    mine = FilesystemArtifactStore(root=tmp_path, scope="researcher")
    theirs = FilesystemArtifactStore(root=tmp_path, scope="writer")

    await mine.put("shared-name", b"mine")
    await theirs.put("shared-name", b"theirs")

    assert await mine.get("artifact://researcher/shared-name") == b"mine"
    assert await theirs.get("artifact://writer/shared-name") == b"theirs"


# --- 참조 파싱 -----------------------------------------------------------------


def test_a_reference_round_trips():
    ref = ArtifactRef(scope="researcher", key="a/b.txt")

    assert parse_ref(str(ref)) == ref


@pytest.mark.parametrize(
    "raw",
    [
        "not-a-ref",
        "artifact://",
        "artifact://scope",
        "http://scope/key",
        "",
        "artifact://scope/key\n",
    ],
)
def test_a_malformed_reference_is_rejected(raw):
    with pytest.raises(AaestroError) as exc_info:
        parse_ref(raw)

    assert exc_info.value.code == ErrorCode.VAL_002


def test_a_content_key_is_stable_for_the_same_bytes():
    assert digest_key("p", b"same") == digest_key("p", b"same")
    assert digest_key("p", b"same") != digest_key("p", b"other")


# --- 원자적 쓰기 (#664) ---------------------------------------------------------


async def test_a_failed_write_keeps_the_previous_content_and_leaves_no_temp(store, monkeypatch):
    ref = await store.put("k", b"old")

    def boom(fd, mode):
        raise OSError("disk full")

    monkeypatch.setattr("aaestro.artifacts.store.os.fdopen", boom)
    with pytest.raises(AaestroError) as exc_info:
        await store.put("k", b"new")
    monkeypatch.undo()

    assert exc_info.value.code == ErrorCode.STOR_003
    assert isinstance(exc_info.value.__cause__, OSError)
    assert await store.get(ref) == b"old"
    assert [p.name for p in (store.root / store.scope).iterdir()] == ["k"]


async def test_a_failed_replace_removes_the_temp_file(store, monkeypatch):
    def boom(self, target):
        raise OSError("busy")

    monkeypatch.setattr(Path, "replace", boom)
    with pytest.raises(AaestroError):
        await store.put("k", b"new")

    assert list((store.root / store.scope).iterdir()) == []


async def test_temp_files_are_not_listed_as_keys(store):
    await store.put("k", b"x")
    (store.root / store.scope / ".tmp-leftover").write_bytes(b"partial")

    assert list(store.stored_keys()) == ["k"]


async def test_a_reference_stored_under_the_old_rules_is_still_readable(store):
    """점 시작 조각 거절은 쓰기에만 — state 안에 남은 예전 참조를 읽을 수 있어야 한다."""
    legacy = store.root / store.scope / "a" / ".hidden"
    legacy.parent.mkdir(parents=True)
    legacy.write_bytes(b"old")

    assert await store.get("artifact://researcher/a/.hidden") == b"old"
    with pytest.raises(AaestroError) as exc_info:
        await store.put("a/.hidden", b"new")
    assert exc_info.value.code == ErrorCode.VAL_002


async def test_a_temp_file_name_is_rejected_on_read(store):
    (store.root / store.scope).mkdir(parents=True)
    (store.root / store.scope / ".tmp-abc").write_bytes(b"partial")

    with pytest.raises(AaestroError) as exc_info:
        await store.get("artifact://researcher/.tmp-abc")
    assert exc_info.value.code == ErrorCode.VAL_002
    with pytest.raises(AaestroError) as exc_info:
        await store.get("artifact://researcher/a/.tmp-abc")
    assert exc_info.value.code == ErrorCode.VAL_002


async def test_files_under_a_hidden_directory_are_not_listed(store):
    await store.put("k", b"x")
    hidden = store.root / store.scope / ".d"
    hidden.mkdir()
    (hidden / "f").write_bytes(b"x")

    assert list(store.stored_keys()) == ["k"]


async def test_a_failing_fdopen_closes_the_descriptor(store, monkeypatch):
    closed = []
    real_close = os.close
    monkeypatch.setattr(
        "aaestro.artifacts.store.os.close", lambda fd: (closed.append(fd), real_close(fd))
    )
    monkeypatch.setattr(
        "aaestro.artifacts.store.os.fdopen", lambda *a, **k: (_ for _ in ()).throw(OSError("x"))
    )

    with pytest.raises(AaestroError):
        await store.put("k", b"x")

    assert len(closed) == 1


# --- 값 없는 거절 (#412) ---------------------------------------------------------


@pytest.mark.parametrize("bad", ["ok.txt\nMARKER", "../MARKER", "MARKER/\x1b[2J", "a//MARKER"])
def test_a_refused_key_is_not_echoed(bad):
    with pytest.raises(AaestroError) as exc_info:
        validate_key(bad)

    err = exc_info.value
    assert "MARKER" not in err.message + str(err.payload())
    assert "reason" in err.details


def test_a_refused_reference_is_not_echoed():
    with pytest.raises(AaestroError) as exc_info:
        parse_ref("artifact://scope/key\nMARKER")

    assert "MARKER" not in str(exc_info.value.payload())


# --- 길이 상한 (#925) -----------------------------------------------------------


def key_of_length(length: int) -> str:
    """조각이 255 이하인 key 를 정확히 length 자로 만든다."""
    parts, rest = [], length
    while rest > 0:
        take = min(rest, 255)
        if rest - take == 1:
            take -= 1  # 남은 1자는 구분자만 되고 조각이 못 된다 — 한 자 덜어 다음 조각에 준다
        parts.append("k" * take)
        rest -= take + 1
    return "/".join(parts)


@pytest.mark.parametrize("for_write", [True, False])
def test_validate_key_at_the_length_limit_passes_and_one_over_is_val_002(for_write):
    at_limit = key_of_length(MAX_KEY_CHARS)
    assert len(at_limit) == MAX_KEY_CHARS
    assert validate_key(at_limit, for_write=for_write) == at_limit

    over = key_of_length(MAX_KEY_CHARS + 1)
    with pytest.raises(AaestroError) as exc_info:
        validate_key(over, for_write=for_write)
    assert exc_info.value.code == ErrorCode.VAL_002
    assert exc_info.value.details == {"reason": "key is too long", "limit": MAX_KEY_CHARS}
    assert over not in str(exc_info.value)
    assert over not in str(exc_info.value.details)


@pytest.mark.parametrize("for_write", [True, False])
def test_validate_key_segment_at_255_passes_and_256_is_val_002(for_write):
    assert validate_key("k" * 255, for_write=for_write)
    with pytest.raises(AaestroError) as exc_info:
        validate_key("k" * 256, for_write=for_write)
    assert exc_info.value.code == ErrorCode.VAL_002
    assert exc_info.value.details == {
        "reason": "key segment is too long",
        "limit": MAX_KEY_SEGMENT_CHARS,
    }


def test_parse_ref_at_the_length_limit_passes_and_one_over_is_val_002():
    scope = "s" * 255
    key = key_of_length(MAX_KEY_CHARS)
    raw = f"artifact://{scope}/{key}"
    assert len(raw) == MAX_REF_CHARS
    assert parse_ref(raw).key == key

    with pytest.raises(AaestroError) as exc_info:
        parse_ref(raw + "k")
    assert exc_info.value.code == ErrorCode.VAL_002
    assert exc_info.value.details == {"reason": "reference is too long", "limit": MAX_REF_CHARS}
    assert scope not in str(exc_info.value)


async def test_a_key_at_the_limit_round_trips_through_the_filesystem(store):
    key = key_of_length(MAX_KEY_CHARS)

    ref = await store.put(key, b"data")

    assert await store.get(ref) == b"data"
    await store.delete(key)
    assert store.stored_keys() == []


async def test_over_limit_keys_are_val_002_without_touching_the_filesystem(store, tmp_path):
    key = key_of_length(MAX_KEY_CHARS + 1)

    with pytest.raises(AaestroError) as put_info:
        await store.put(key, b"x")
    with pytest.raises(AaestroError) as get_info:
        await store.get(f"artifact://researcher/{key}")
    with pytest.raises(AaestroError) as delete_info:
        await store.delete(key)

    for info in (put_info, get_info, delete_info):
        assert info.value.code == ErrorCode.VAL_002
    assert list(tmp_path.iterdir()) == []


async def test_store_scope_over_255_is_val_002_for_put_and_delete_without_touching_the_fs(tmp_path):
    long_store = FilesystemArtifactStore(root=tmp_path, scope="s" * 256)

    for call in (long_store.put("k", b"x"), long_store.delete("k")):
        with pytest.raises(AaestroError) as exc_info:
            await call
        assert exc_info.value.code == ErrorCode.VAL_002
        assert exc_info.value.details == {"reason": "scope is too long", "limit": MAX_SCOPE_CHARS}
    assert list(tmp_path.iterdir()) == []


async def test_store_scope_of_255_can_put(tmp_path):
    ok_store = FilesystemArtifactStore(root=tmp_path, scope="s" * 255)

    assert await ok_store.get(await ok_store.put("k", b"x")) == b"x"


def test_the_delivery_key_and_ref_fit_within_the_store_limits():
    # core 는 artifacts 를 import 하지 못해 자기 상수를 따로 쥔다 — 관계는 여기서 지킨다
    from aaestro.core.agent import _DELIVERED_KEY_MAX_CHARS, _DELIVERED_REF_PREFIX

    assert _DELIVERED_KEY_MAX_CHARS <= MAX_KEY_CHARS
    assert len(_DELIVERED_REF_PREFIX) + _DELIVERED_KEY_MAX_CHARS <= MAX_REF_CHARS


def test_parse_ref_scope_over_255_is_val_002_even_with_a_short_key():
    with pytest.raises(AaestroError) as exc_info:
        parse_ref(f"artifact://{'s' * 256}/k")
    assert exc_info.value.code == ErrorCode.VAL_002
    assert exc_info.value.details == {
        "reason": "reference scope is too long",
        "limit": MAX_SCOPE_CHARS,
    }


# --- 에러 details 에 key · ref 를 싣지 않는다 (#942) ---------------------------------


def _boom(*_args, **_kwargs):
    raise PermissionError("/secret/path/MARKER")


async def test_get_other_scope_omits_the_ref_from_details(store):
    with pytest.raises(AaestroError) as exc_info:
        await store.get("artifact://other/MARKER")

    assert exc_info.value.code == ErrorCode.NF_001
    assert exc_info.value.details == {"scope": "researcher"}


async def test_get_unknown_key_has_empty_details(store):
    with pytest.raises(AaestroError) as exc_info:
        await store.get("artifact://researcher/MARKER")

    assert exc_info.value.code == ErrorCode.NF_001
    assert exc_info.value.details == {}


async def test_get_read_failure_details_hold_only_the_cause(store, monkeypatch):
    ref = await store.put("MARKER", b"x")
    monkeypatch.setattr(Path, "read_bytes", _boom)

    with pytest.raises(AaestroError) as exc_info:
        await store.get(ref)

    assert exc_info.value.code == ErrorCode.STOR_003
    assert exc_info.value.details == {"cause": "PermissionError"}


async def test_put_write_failure_details_hold_only_the_cause(store, monkeypatch):
    monkeypatch.setattr(store, "_write_atomic", _boom)

    with pytest.raises(AaestroError) as exc_info:
        await store.put("MARKER", b"x")

    assert exc_info.value.code == ErrorCode.STOR_003
    assert exc_info.value.details == {"cause": "PermissionError"}


def test_size_of_failure_details_hold_only_the_cause(store, monkeypatch):
    monkeypatch.setattr(store, "_plain_path", _boom)

    with pytest.raises(AaestroError) as exc_info:
        store.size_of("MARKER")

    assert exc_info.value.code == ErrorCode.STOR_003
    assert exc_info.value.details == {"cause": "PermissionError"}


async def test_delete_failure_details_hold_only_the_cause(store, monkeypatch):
    monkeypatch.setattr(store, "_delete", _boom)

    with pytest.raises(AaestroError) as exc_info:
        await store.delete("MARKER")

    assert exc_info.value.code == ErrorCode.STOR_003
    assert exc_info.value.details == {"cause": "PermissionError"}


async def test_modified_at_failure_details_hold_only_the_cause(store, monkeypatch):
    monkeypatch.setattr(store, "_plain_path", _boom)

    with pytest.raises(AaestroError) as exc_info:
        await store.modified_at("MARKER")

    assert exc_info.value.code == ErrorCode.STOR_003
    assert exc_info.value.details == {"cause": "PermissionError"}


@pytest.mark.parametrize("bad", [None, 123, b"x"])
def test_validate_key_non_string_is_val_002(bad):
    with pytest.raises(AaestroError) as exc_info:
        validate_key(bad)

    assert exc_info.value.code == ErrorCode.VAL_002
    assert exc_info.value.details == {"reason": "key must be a string"}


@pytest.mark.parametrize("bad", [None, 123, b"x"])
def test_parse_ref_non_string_is_val_002(bad):
    with pytest.raises(AaestroError) as exc_info:
        parse_ref(bad)

    assert exc_info.value.code == ErrorCode.VAL_002
    assert exc_info.value.details == {"reason": "reference must be a string"}
