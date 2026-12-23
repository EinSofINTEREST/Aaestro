"""State original pruning (#665) — 보존 기간과 진행 중 run 보호."""

from __future__ import annotations

import os

import pytest

from aaestro.artifacts import FilesystemArtifactStore
from aaestro.artifacts.store import TEMP_PREFIX
from aaestro.core.errors import AaestroError
from aaestro.orchestrator.state_artifacts import (
    PrivateArtifactStore,
    artifact_key,
    prune_originals,
)

DAY = 86400
NOW = 1_000_000_000.0  # fake clock — 실제 시간을 기다리지 않는다


@pytest.fixture
def store(tmp_path) -> PrivateArtifactStore:
    return PrivateArtifactStore(FilesystemArtifactStore(root=tmp_path, scope="orchestrator--state"))


async def _put(store: PrivateArtifactStore, key: str, age_days: float) -> None:
    await store.put(key, b"x")
    stamp = NOW - age_days * DAY
    os.utime(store.root / store.scope / key, (stamp, stamp))


async def test_entries_list_keys_with_mtime_and_hide_temp_files(store):
    await _put(store, "a/b", 1)
    (store.root / store.scope / "a" / f"{TEMP_PREFIX}x").write_bytes(b"half")

    assert await store.entries() == [("a/b", NOW - DAY)]


async def test_delete_removes_one_key_and_tolerates_a_missing_one(store):
    await _put(store, "a/b", 1)

    await store.delete("a/b")
    await store.delete("a/b")

    assert await store.entries() == []
    with pytest.raises(AaestroError):
        await store.delete("../escape")


async def test_prune_deletes_only_originals_past_retention(store):
    old = artifact_key("g", "r-old", "notes", "b1")
    young = artifact_key("g", "r-young", "notes", "b1")
    await _put(store, old, 31)
    await _put(store, young, 29)

    result = await prune_originals(store, retention_days=30, now=NOW, read_live_runs=list)

    assert (result.deleted, result.skipped_young, result.skipped_live) == (1, 1, 0)
    assert [key for key, _ in await store.entries()] == [young]


async def test_prune_keeps_originals_of_live_runs_however_old(store):
    live = artifact_key("g", "r-live", "notes", "b1")
    same_id_other_graph = artifact_key("other", "r-live", "notes", "b1")
    await _put(store, live, 400)
    await _put(store, same_id_other_graph, 400)

    result = await prune_originals(
        store, retention_days=30, now=NOW, read_live_runs=lambda: [("g", "r-live")]
    )

    assert (result.deleted, result.skipped_live) == (1, 1)
    assert [key for key, _ in await store.entries()] == [live]


async def test_prune_counts_failures_and_continues(store, monkeypatch):
    first = artifact_key("g", "r1", "notes", "b1")
    second = artifact_key("g", "r2", "notes", "b1")
    await _put(store, first, 90)
    await _put(store, second, 80)
    real = store.delete

    async def flaky(key: str) -> None:
        if key == first:
            raise AaestroError(category="storage", code="STOR_003", message="boom")  # type: ignore[arg-type]
        await real(key)

    monkeypatch.setattr(PrivateArtifactStore, "delete", lambda self, key: flaky(key))

    result = await prune_originals(store, retention_days=30, now=NOW, read_live_runs=list)

    assert (result.deleted, result.failed) == (1, 1)


async def test_prune_leaves_a_key_rewritten_after_the_listing(store):
    key = artifact_key("g", "r1", "notes", "b1")
    await _put(store, key, 90)
    reads = []

    def live():
        # 두 번째 읽기는 목록 뒤 — 이 사이에 같은 key 가 다시 쓰인 것으로 본다
        reads.append(1)
        if len(reads) == 2:
            path = store.root / store.scope / key
            os.utime(path, (NOW, NOW))
        return []

    result = await prune_originals(store, retention_days=30, now=NOW, read_live_runs=live)

    assert (result.deleted, result.skipped_young) == (0, 1)
    assert [k for k, _ in await store.entries()] == [key]


async def test_prune_protects_a_run_that_started_while_listing(store):
    key = artifact_key("g", "r1", "notes", "b1")
    await _put(store, key, 90)
    calls = []

    def live():
        calls.append(1)
        return [("g", "r1")] if len(calls) == 2 else []

    result = await prune_originals(store, retention_days=30, now=NOW, read_live_runs=live)

    assert (result.deleted, result.skipped_live) == (0, 1)


async def test_prune_ignores_files_outside_the_original_key_shape_and_links(store):
    scope = store.root / store.scope
    await _put(store, "keep.db", 400)
    victim = artifact_key("g", "r1", "notes", "b1")
    await _put(store, victim, 400)
    link = scope / "state-compaction" / "link"
    link.symlink_to(scope / "keep.db")

    result = await prune_originals(store, retention_days=30, now=NOW, read_live_runs=list)

    assert result.deleted == 1
    assert (scope / "keep.db").exists()
    assert link.is_symlink()
    await store.delete("state-compaction/link")  # 링크를 따라가 지우지 않는다
    assert (scope / "keep.db").exists() and link.is_symlink()


# --- delivered originals (#924) -----------------------------------------------------


async def _delivered_put(tmp_path, dep, agent, key, age_days):
    from aaestro.artifacts.delivery import delivered_store

    store = delivered_store(tmp_path, dep, agent)
    await store.put(key, b"x")
    path = store.inner.root / store.inner.scope / key
    stamp = NOW - age_days * DAY
    os.utime(path, (stamp, stamp))
    return path


async def test_prune_delivered_deletes_old_across_deployments_and_keeps_directories(tmp_path):
    from aaestro.orchestrator.state_artifacts import delivered_key, prune_delivered

    old = [
        await _delivered_put(tmp_path, dep, agent, delivered_key("g", "r", "n", dep.encode()), 31)
        for dep, agent in (("d1", "a1"), ("d1", "a2"), ("d2", "a1"))
    ]
    young = await _delivered_put(tmp_path, "d2", "a2", delivered_key("g", "r", "n", b"y"), 29)

    result = await prune_delivered(tmp_path, retention_days=30, now=NOW, read_live_runs=list)

    assert (result.deleted, result.skipped_young, result.failed) == (3, 1, 0)
    assert not any(path.exists() for path in old)
    assert young.exists()
    assert all(path.parent.is_dir() for path in old)


async def test_prune_delivered_spares_live_runs_for_node_and_a2a_origins(tmp_path):
    from aaestro.orchestrator.state_artifacts import delivered_key, prune_delivered

    node = await _delivered_put(tmp_path, "d", "a", delivered_key("g", "live", "n", b"1"), 99)
    peer = await _delivered_put(tmp_path, "d", "a", delivered_key("g", "live", "a2a.c", b"2"), 99)
    other = await _delivered_put(tmp_path, "d", "a", delivered_key("g", "dead", "n", b"3"), 99)

    result = await prune_delivered(
        tmp_path, retention_days=30, now=NOW, read_live_runs=lambda: [("g", "live")]
    )

    assert (result.deleted, result.skipped_live) == (1, 2)
    assert node.exists() and peer.exists() and not other.exists()


async def test_prune_delivered_skips_links_and_foreign_files(tmp_path):
    from aaestro.orchestrator.state_artifacts import delivered_key, prune_delivered

    outside = tmp_path / "outside"
    outside.mkdir()
    victim = outside / "x"
    victim.write_bytes(b"x")
    os.utime(victim, (1.0, 1.0))
    ns = tmp_path / "orchestrator--delivered"
    ns.mkdir()
    (ns / "linked").symlink_to(outside)  # 링크된 배포 디렉토리
    real = await _delivered_put(tmp_path, "d", "a", delivered_key("g", "r", "n", b"1"), 99)
    dir_ = real.parents[len(real.relative_to(ns).parts) - 2]  # 배포/에이전트 디렉토리
    assert dir_.is_dir()
    inner = ns / "d" / "a" / "orchestrator--delivered"
    link_file = inner / delivered_key("g", "r", "n", b"link")  # key 모양은 맞는 링크
    link_file.parent.mkdir(parents=True, exist_ok=True)
    link_file.symlink_to(victim)
    foreign = inner / "not-delivery" / "f"
    foreign.parent.mkdir()
    foreign.write_bytes(b"x")
    os.utime(foreign, (1.0, 1.0))

    result = await prune_delivered(tmp_path, retention_days=30, now=NOW, read_live_runs=list)

    assert result.deleted == 1
    assert victim.exists() and foreign.exists() and link_file.is_symlink()


async def test_prune_delivered_without_namespace_is_a_noop(tmp_path):
    from aaestro.orchestrator.state_artifacts import prune_delivered

    result = await prune_delivered(tmp_path, retention_days=30, now=NOW, read_live_runs=list)

    assert result.deleted == 0


async def test_prune_delivered_ignores_files_that_are_not_delivered_key_shaped(tmp_path):
    from aaestro.orchestrator.state_artifacts import delivered_key, prune_delivered

    real = await _delivered_put(tmp_path, "d", "a", delivered_key("g", "r", "n", b"1"), 99)
    inner = tmp_path / "orchestrator--delivered" / "d" / "a" / "orchestrator--delivered"
    long_segment = f"{'x' * 49}.{'0' * 16}"  # _slug 는 읽을 부분을 48자까지만 낸다
    strays = [
        inner / "delivery" / "notes.txt",
        inner / "delivery" / "a" / "b" / "c",
        inner / "delivery" / long_segment / long_segment / long_segment / ("0" * 32),
    ]
    for stray in strays:
        stray.parent.mkdir(parents=True, exist_ok=True)
        stray.write_bytes(b"x")
        os.utime(stray, (1.0, 1.0))

    result = await prune_delivered(tmp_path, retention_days=30, now=NOW, read_live_runs=list)

    assert result.deleted == 1 and not real.exists()
    assert all(stray.exists() for stray in strays)


async def test_prune_delivered_skips_a_directory_swapped_for_a_link_after_listing(
    tmp_path, monkeypatch
):
    import shutil

    from aaestro.orchestrator import state_artifacts
    from aaestro.orchestrator.state_artifacts import delivered_key, prune_delivered

    real = await _delivered_put(tmp_path, "d", "a", delivered_key("g", "r", "n", b"1"), 99)
    moved = tmp_path / "elsewhere"
    listed = state_artifacts._delivered_dirs

    def swap_after_listing(namespace):
        found = listed(namespace)
        agent_dir = namespace / "d" / "a"
        shutil.move(agent_dir, moved)  # 목록을 읽은 뒤 에이전트 디렉토리를 링크로 바꾼다
        agent_dir.symlink_to(moved)
        return found

    monkeypatch.setattr(state_artifacts, "_delivered_dirs", swap_after_listing)

    result = await prune_delivered(tmp_path, retention_days=30, now=NOW, read_live_runs=list)

    assert (result.deleted, result.failed) == (0, 1)
    survivor = (
        moved
        / "orchestrator--delivered"
        / real.relative_to(
            tmp_path / "orchestrator--delivered" / "d" / "a" / "orchestrator--delivered"
        )
    )
    assert survivor.exists()


async def test_prune_delivered_treats_a_mount_without_its_namespace_as_empty(tmp_path):
    from aaestro.orchestrator.state_artifacts import prune_delivered

    mount = tmp_path / "orchestrator--delivered" / "d" / "a"
    mount.mkdir(parents=True)  # 원문을 한 번도 받지 않은 에이전트의 마운트 디렉토리

    result = await prune_delivered(tmp_path, retention_days=30, now=NOW, read_live_runs=list)

    assert (result.deleted, result.failed) == (0, 0)
    assert list(mount.iterdir()) == []  # 만들지도 않는다
