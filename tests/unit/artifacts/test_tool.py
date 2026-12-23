"""``artifact_read`` tool tests (#372).

전달 예산이 치환한 값의 원문을 모델이 읽는 창구 — delivered 스코프만 연다.
"""

from __future__ import annotations

import json

import pytest

from aaestro.agentd.executor import MAX_TOOL_RESULT_CHARS
from aaestro.artifacts.scope import DELIVERED_SCOPE, ArtifactScope, ScopedArtifacts
from aaestro.artifacts.store import MAX_KEY_CHARS, FilesystemArtifactStore
from aaestro.artifacts.tool import (
    ARTIFACT_READ_CHUNK_CHARS,
    ARTIFACT_READ_REF_MAX_CHARS,
    ARTIFACT_READ_RESULT_MAX_CHARS,
    run_artifact_read,
)
from aaestro.core.errors import AaestroError, ErrorCode
from tests.fixtures.error_chain import chain_text

REF = f"artifact://{DELIVERED_SCOPE}/run-1/doc"


def scoped(tmp_path, content: bytes | None = None) -> ScopedArtifacts:
    if content is not None:
        original = tmp_path / "delivered" / DELIVERED_SCOPE / "run-1" / "doc"
        original.parent.mkdir(parents=True)
        original.write_bytes(content)
    (tmp_path / "local" / "researcher").mkdir(parents=True)
    (tmp_path / "local" / "researcher" / "mine").write_bytes(b"local")
    return ScopedArtifacts(
        stores={
            ArtifactScope.LOCAL: FilesystemArtifactStore(
                root=tmp_path / "local", scope="researcher"
            ),
            ArtifactScope.DELIVERED: FilesystemArtifactStore(
                root=tmp_path / "delivered", scope=DELIVERED_SCOPE
            ),
        }
    )


async def test_reading_in_chunks_rebuilds_the_original(tmp_path):
    text = "".join(chr(ord("a") + i % 26) for i in range(40_000))
    artifacts = scoped(tmp_path, text.encode())

    chunks = []
    offset: int | None = 0
    while offset is not None:
        result = await run_artifact_read(artifacts, {"ref": REF, "offset": offset})
        chunks.append(result)
        offset = result["next_offset"]

    assert [chunk["offset"] for chunk in chunks] == [0, 16_000, 32_000]
    assert "".join(chunk["content"] for chunk in chunks) == text
    assert chunks[-1]["next_offset"] is None
    assert {chunk["total_chars"] for chunk in chunks} == {40_000}
    assert all(len(chunk["content"]) <= ARTIFACT_READ_CHUNK_CHARS for chunk in chunks)


def serialized(result: dict) -> int:
    # agentd 의 tool_outcome 과 같은 직렬화 (_serialize_result)
    return len(json.dumps(result, ensure_ascii=False, default=str))


def test_the_result_limit_stays_below_the_tool_result_cap():
    assert ARTIFACT_READ_RESULT_MAX_CHARS < MAX_TOOL_RESULT_CHARS


@pytest.mark.parametrize(
    "unit",
    ['"', "\n", "\x01", "가", "a\\"],
    ids=["quote", "newline", "control", "korean", "backslash"],
)
async def test_escaped_originals_are_read_back_in_full_under_the_cap(tmp_path, unit):
    """이스케이프로 늘어난 조각이 상한을 넘으면 잘려 next_offset 이 사라진다."""
    text = (unit * 40_000)[:40_000]
    artifacts = scoped(tmp_path, text.encode())

    pieces = []
    offset: int | None = 0
    while offset is not None:
        result = await run_artifact_read(artifacts, {"ref": REF, "offset": offset})
        assert serialized(result) <= ARTIFACT_READ_RESULT_MAX_CHARS
        assert result["content"]
        pieces.append(result["content"])
        offset = result["next_offset"]

    assert "".join(pieces) == text


async def test_offset_defaults_to_the_start(tmp_path):
    result = await run_artifact_read(scoped(tmp_path, b"short"), {"ref": REF})

    assert result == {
        "ref": REF,
        "offset": 0,
        "content": "short",
        "next_offset": None,
        "total_chars": 5,
    }


async def test_offset_counts_characters_not_bytes(tmp_path):
    result = await run_artifact_read(scoped(tmp_path, "가나다".encode()), {"ref": REF, "offset": 1})

    assert result["content"] == "나다"
    assert result["total_chars"] == 3


async def test_without_an_artifact_store_it_is_art_001():
    with pytest.raises(AaestroError) as exc_info:
        await run_artifact_read(None, {"ref": REF})

    assert exc_info.value.code == ErrorCode.ART_001


async def test_a_local_scope_ref_is_art_001(tmp_path):
    """모델이 부르는 창구가 에이전트 자신의 산출물까지 열지 않는다."""
    with pytest.raises(AaestroError) as exc_info:
        await run_artifact_read(scoped(tmp_path), {"ref": "artifact://researcher/mine"})

    assert exc_info.value.code == ErrorCode.ART_001
    assert "researcher" not in str(exc_info.value.details)


def assert_no_ref(err: AaestroError) -> None:
    for where in (str(err.details), err.message, str(err), repr(err.__cause__)):
        assert "run-1/doc" not in where
    assert err.details == {"tool": "artifact_read"}


async def test_a_missing_original_is_nf_001_without_the_ref(tmp_path):
    with pytest.raises(AaestroError) as exc_info:
        await run_artifact_read(scoped(tmp_path), {"ref": REF})

    assert exc_info.value.code == ErrorCode.NF_001
    assert_no_ref(exc_info.value)


async def test_an_unmounted_delivered_scope_is_art_001_without_the_ref():
    with pytest.raises(AaestroError) as exc_info:
        await run_artifact_read(ScopedArtifacts(stores={}), {"ref": REF})

    assert exc_info.value.code == ErrorCode.ART_001
    assert_no_ref(exc_info.value)


async def test_a_missing_ref_is_val_001(tmp_path):
    with pytest.raises(AaestroError) as exc_info:
        await run_artifact_read(scoped(tmp_path), {})

    assert exc_info.value.code == ErrorCode.VAL_001


@pytest.mark.parametrize(
    "arguments",
    [
        {"ref": "not-a-ref-SECRET"},
        {"ref": f"artifact://{DELIVERED_SCOPE}/../SECRET"},
        {"ref": 12345},
        {"ref": REF, "offset": -1},
        {"ref": REF, "offset": "SECRET"},
        {"ref": REF, "offset": True},
        {"ref": REF, "offset": 1.5},
        {"ref": REF, "offset": None},
    ],
)
async def test_a_malformed_argument_is_val_002_without_the_value(tmp_path, arguments):
    with pytest.raises(AaestroError) as exc_info:
        await run_artifact_read(scoped(tmp_path, b"x"), arguments)

    assert exc_info.value.code == ErrorCode.VAL_002
    details = str(exc_info.value.details)
    assert "SECRET" not in details
    assert "12345" not in details


class RecordingStore:
    """get 호출을 기록하고 정해진 원문을 돌려주는 스토어 대역."""

    def __init__(self, data: bytes = b"") -> None:
        self.data = data
        self.gets: list[str] = []

    async def get(self, ref: str) -> bytes:
        self.gets.append(ref)
        return self.data

    async def put(self, key: str, data: bytes) -> str:
        raise AssertionError("artifact_read must not write")


def ref_of_length(length: int) -> str:
    """조각이 255 이하인 key 로 길이를 맞춘다 — 도달 가능한 최대는 key 512 에서 끝난다."""
    prefix = f"artifact://{DELIVERED_SCOPE}/"
    body = length - len(prefix)
    segments = []
    while body > 0:
        take = min(body, 255)
        if body - take == 1:
            take -= 1  # 남은 1자는 구분자만 되고 조각이 못 된다
        segments.append("k" * take)
        body -= take + 1
    return prefix + "/".join(segments)


async def test_a_ref_over_the_limit_is_val_002_before_the_store():
    store = RecordingStore(b"x")
    ref = ref_of_length(ARTIFACT_READ_REF_MAX_CHARS + 1)

    with pytest.raises(AaestroError) as exc_info:
        await run_artifact_read(store, {"ref": ref})

    assert exc_info.value.code == ErrorCode.VAL_002
    assert store.gets == []
    assert exc_info.value.details == {"tool": "artifact_read"}
    assert str(ARTIFACT_READ_REF_MAX_CHARS + 1) not in str(exc_info.value)


async def test_a_ref_at_the_limit_with_an_escaped_original_stays_under_the_cap():
    # 이 스코프로 도달 가능한 가장 긴 ref — key 상한 (512) 에 닿는 길이
    ref = ref_of_length(len(f"artifact://{DELIVERED_SCOPE}/") + MAX_KEY_CHARS)
    assert len(ref) <= ARTIFACT_READ_REF_MAX_CHARS
    store = RecordingStore(b'"' * 40_000)

    result = await run_artifact_read(store, {"ref": ref})

    assert store.gets == [ref]
    assert result["content"]
    assert serialized(result) <= ARTIFACT_READ_RESULT_MAX_CHARS


async def test_an_unreadable_original_keeps_no_path_in_the_chain(tmp_path):
    """저장소의 OSError (경로) 가 모델로 가는 거절의 문맥에 남지 않는다 (#1125)."""
    artifacts = scoped(tmp_path, b"text")
    original = tmp_path / "delivered" / DELIVERED_SCOPE / "run-1" / "doc"
    original.chmod(0)
    try:
        with pytest.raises(AaestroError) as exc_info:
            await run_artifact_read(artifacts, {"ref": REF})
    finally:
        original.chmod(0o600)

    assert str(tmp_path) not in chain_text(exc_info.value)
