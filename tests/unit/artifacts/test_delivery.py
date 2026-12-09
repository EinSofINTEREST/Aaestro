"""Delivered original store and key."""

from __future__ import annotations

import os
import stat
from typing import TYPE_CHECKING

from aaestro.artifacts.delivery import delivered_root, delivered_store
from aaestro.artifacts.scope import DELIVERED_SCOPE
from aaestro.artifacts.store import FilesystemArtifactStore, validate_key
from aaestro.orchestrator.state_artifacts import (
    STATE_ARTIFACT_SCOPE,
    PrivateArtifactStore,
    delivered_key,
)

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

import contextlib

import pytest

from aaestro.core.errors import AaestroError, ErrorCode


@contextlib.contextmanager
def _umask(mask: int) -> Iterator[None]:
    old = os.umask(mask)
    try:
        yield
    finally:
        os.umask(old)


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


async def test_put_then_get_returns_reference_and_bytes(tmp_path: Path) -> None:
    store = delivered_store(tmp_path, "dep", "writer")

    ref = await store.put("k", b"x")

    assert ref == f"artifact://{DELIVERED_SCOPE}/k"
    assert await store.get(ref) == b"x"


async def test_put_under_private_umask_file_is_0644(tmp_path: Path) -> None:
    store = delivered_store(tmp_path, "dep", "writer")

    with _umask(0o077):
        await store.put("a/b/k", b"x")

    namespace = tmp_path / DELIVERED_SCOPE / "dep" / "writer" / DELIVERED_SCOPE
    assert _mode(namespace / "a" / "b" / "k") == 0o644


async def test_put_under_private_umask_directories_are_0755(tmp_path: Path) -> None:
    store = delivered_store(tmp_path, "dep", "writer")

    with _umask(0o077):
        await store.put("a/b/k", b"x")

    namespace = tmp_path / DELIVERED_SCOPE / "dep" / "writer" / DELIVERED_SCOPE
    mount_root = delivered_root(tmp_path, "dep", "writer")
    for directory in (mount_root, namespace, namespace / "a", namespace / "a" / "b"):
        assert _mode(directory) == 0o755


async def test_put_after_state_store_leaves_state_private(tmp_path: Path) -> None:
    state = PrivateArtifactStore(FilesystemArtifactStore(root=tmp_path, scope=STATE_ARTIFACT_SCOPE))
    with _umask(0o077):
        await state.put("k", b"s")
        await delivered_store(tmp_path, "dep", "writer").put("k", b"d")

    assert _mode(tmp_path / STATE_ARTIFACT_SCOPE) == 0o700
    assert _mode(tmp_path / STATE_ARTIFACT_SCOPE / "k") == 0o600


async def test_put_through_a_linked_store_root_is_refused_and_leaves_the_target_alone(
    tmp_path: Path,
) -> None:
    target = tmp_path / STATE_ARTIFACT_SCOPE
    target.mkdir(mode=0o700)
    target.chmod(0o700)
    # 저장소 안의 key 경로 링크는 inner.put 이 막는다 — 남는 것은 저장소 루트 자신이다
    mount_root = delivered_root(tmp_path, "dep", "writer")
    mount_root.parent.mkdir(parents=True)
    mount_root.symlink_to(target)

    with _umask(0o077), pytest.raises(AaestroError) as caught:
        await delivered_store(tmp_path, "dep", "writer").put("a/k", b"x")

    assert caught.value.code == ErrorCode.STOR_003
    assert caught.value.details == {}
    assert _mode(target) == 0o700
    assert _mode(target / DELIVERED_SCOPE / "a" / "k") == 0o600


def test_delivered_key_is_deterministic_and_input_sensitive() -> None:
    base = delivered_key("g", "r", "node", b"data")

    assert base == delivered_key("g", "r", "node", b"data")
    assert base != delivered_key("g", "r", "node", b"other")
    assert base != delivered_key("g", "r", "other-node", b"data")


def test_delivered_key_passes_write_validation_and_differs_from_state_prefix() -> None:
    key = delivered_key("g", "run-1", "a2a.caller", b"data")

    assert validate_key(key, for_write=True) == key
    assert not key.startswith("state-compaction/")


@pytest.mark.parametrize("origin", ["writer", "a2a.writer"])
def test_delivered_key_origin_is_part_of_prefix(origin: str) -> None:
    assert delivered_key("g", "r", origin, b"d").startswith("delivery/")


async def test_ref_for_matches_what_put_returns(tmp_path: Path) -> None:
    store = delivered_store(tmp_path, "dep-1", "planner")
    key = delivered_key("g", "r", "n", b"data")

    assert store.ref_for(key) == await store.put(key, b"data")


@pytest.mark.parametrize(
    ("deployment", "agent"),
    [("", "a"), ("..", "a"), (".", "a"), ("d/x", "a"), ("d\\x", "a"), ("d", ".."), ("d", "")],
)
def test_delivered_root_takes_only_single_path_segments(tmp_path, deployment, agent):
    """신원의 배포 id 가 배포 영역을 벗어나지 못한다 (#372) — 값은 싣지 않는다."""
    with pytest.raises(AaestroError) as caught:
        delivered_root(tmp_path, deployment, agent)

    assert caught.value.code == ErrorCode.VAL_002
    assert ".." not in str(caught.value.details)
