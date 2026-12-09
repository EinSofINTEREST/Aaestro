"""Run fork against a real postgres checkpointer (#365).

fork 는 checkpoint 를 새 thread 로 복사한다 (``aput``). postgres saver 는 ``new_versions`` 에
든 채널만 blob 으로 쓰므로, 버전을 빠뜨린 복사는 MemorySaver 에서는 통과하고 여기서만 값이
빠진다 — 그래서 복사본을 saver 에서 다시 읽어 원본과 채널마다 대조한다. run id 는 매번 새로
만든다: 고정 id 는 지난 실행의 thread 를 다시 써서 결함을 가린다.
"""

from __future__ import annotations

import asyncio
import os
import uuid

import pytest

from aaestro.orchestrator.checkpoint import open_checkpointer
from aaestro.orchestrator.run import iteration_thread
from tests.unit.orchestrator.test_run_fork import (
    scripted,
    service_of,
    thread_dump,
    three_node_mission,
)
from tests.unit.orchestrator.test_run_fork_service import (
    checkpoint_in,
    run_until,
    service_with_source,
)
from tests.unit.orchestrator.test_run_fork_service import (
    scripted as scripted_service,
)

pytestmark = pytest.mark.integration

URL = os.environ.get("AAESTRO_TEST_POSTGRES_URL", "")
requires_postgres = pytest.mark.skipif(not URL, reason="AAESTRO_TEST_POSTGRES_URL not set")

RESERVED = {"_run_id", "_trace_id"}


def _config(thread: str, checkpoint: str) -> dict:
    return {"configurable": {"thread_id": thread, "checkpoint_ns": "", "checkpoint_id": checkpoint}}


async def assert_copied(saver, source_thread: str, fork_thread: str, checkpoint: str, patch):
    """복사본의 채널이 원본과 같다 — patch 한 키와 예약 채널만 다르다."""
    source = (await saver.aget_tuple(_config(source_thread, checkpoint))).checkpoint
    copied = (await saver.aget_tuple(_config(fork_thread, checkpoint))).checkpoint
    kept = set(source["channel_values"]) - set(patch) - RESERVED
    assert {key: copied["channel_values"].get(key) for key in kept} == {
        key: source["channel_values"][key] for key in kept
    }
    for key, value in patch.items():
        assert copied["channel_values"][key] == value
    assert {copied["channel_values"][key] for key in RESERVED} == {fork_thread.split(":")[0]}


@requires_postgres
async def test_a_mission_fork_copies_every_channel_and_leaves_the_source_alone():
    source_id, fork_id = f"pg-src-{uuid.uuid4().hex[:8]}", f"pg-fork-{uuid.uuid4().hex[:8]}"
    patch = {"plan": "patched plan"}
    async with open_checkpointer("postgres", url=URL) as saver:
        runtime = scripted()
        runs = service_of(three_node_mission(), runtime, saver)
        await runs.submit("dep-1", {"query": "q"}, run_id=source_id)
        await asyncio.gather(*runs.drivers.values())
        checkpoint = next(
            snapshot.config["configurable"]["checkpoint_id"]
            for snapshot, _ in await runs.checkpoints(source_id)
            if list(snapshot.next) == ["researcher"]
        )
        record_before = runs.store.get(source_id)
        thread_before = await thread_dump(saver, source_id)
        runtime.invoked.clear()

        await runs.fork(source_id, checkpoint, patch, new_run_id=fork_id)
        await asyncio.gather(*runs.drivers.values())

        await assert_copied(saver, source_id, fork_id, checkpoint, patch)
        assert runs.store.get(source_id) == record_before
        assert await thread_dump(saver, source_id) == thread_before

    assert runtime.invoked == ["researcher", "writer"]
    researcher = next(t for t in runtime.tasks if t.run_id == fork_id and t.node_id == "researcher")
    # patch 하지 않은 앞 단계의 출력 (query) 도 복사본에서 왔다
    assert researcher.input == {"query": "q", "plan": "patched plan"}
    assert runs.store.get(fork_id).status == "completed"


@requires_postgres
async def test_a_service_fork_copies_every_channel_and_leaves_the_source_alone():
    source_id, fork_id = f"pg-svc-{uuid.uuid4().hex[:8]}", f"pg-svc-fork-{uuid.uuid4().hex[:8]}"
    patch = {"new_items": ["patched"]}
    async with open_checkpointer("postgres", url=URL) as saver:
        runtime = scripted_service()
        runs, _ = await service_with_source(runtime, saver, source=source_id)
        checkpoint = await checkpoint_in(runs, 1, "classifier", source=source_id)
        threads = [iteration_thread(source_id, at) for at in range(3)]
        threads_before = [await thread_dump(saver, thread) for thread in threads]

        await runs.fork(source_id, checkpoint, patch, new_run_id=fork_id)
        await run_until(runs, runtime, nodes=3, run_id=fork_id)

        await assert_copied(
            saver, iteration_thread(source_id, 1), iteration_thread(fork_id, 1), checkpoint, patch
        )
        assert [await thread_dump(saver, thread) for thread in threads] == threads_before
        assert runs.store.get(fork_id).forked_from["run_id"] == source_id

    first = next(task for task in runtime.tasks if task.run_id == fork_id)
    assert first.node_id == "classifier"
    assert first.input == {"new_items": ["patched"]}
