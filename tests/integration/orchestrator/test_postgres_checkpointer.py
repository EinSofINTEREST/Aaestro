"""Postgres checkpointer against a real server.

이 분기는 **한 번도 실행된 적이 없었다** — 선택 의존성이라 패키지가 없으면
`CFG_001` 로 거부됐고, 유닛은 그 거부 경로만 덮었다. 패키지를 넣자마자 두
결함이 드러났다 (#171):

1. `from_conn_string` 은 **context manager** 다 — 반환값을 checkpointer 로
   쓰면 그래프에 물리는 순간 깨진다
2. 동기 `PostgresSaver` 는 `aget_tuple` 이 `NotImplementedError` 다 —
   오케스트레이터는 `ainvoke` 로 굴린다
"""

from __future__ import annotations

import os

import pytest

from aaestro.core.agent import TaskResult
from aaestro.core.errors import AaestroError, ErrorCode
from aaestro.orchestrator.checkpoint import open_checkpointer
from aaestro.orchestrator.run import RunStatus
from aaestro.orchestrator.submit import RunSubmitter
from tests.fixtures.topologies import make_mission

pytestmark = pytest.mark.integration

URL = os.environ.get("AAESTRO_TEST_POSTGRES_URL", "")
requires_postgres = pytest.mark.skipif(not URL, reason="AAESTRO_TEST_POSTGRES_URL not set")


class EchoRuntime:
    """노드를 빈 출력으로 완료시키는 runtime 대역."""

    async def invoke(self, node, task) -> TaskResult:
        return TaskResult.completed(task, output={})


@requires_postgres
async def test_a_graph_run_completes_with_the_postgres_checkpointer():
    """#171 의 핵심 — 넘겨받은 객체가 실제로 checkpointer 여야 한다."""
    async with open_checkpointer("postgres", url=URL) as checkpointer:
        submitter = RunSubmitter(runtime=EchoRuntime(), checkpointer=checkpointer)

        result = await submitter.submit(make_mission(), {"query": "q"}, run_id="pg-complete")

    assert result.status is RunStatus.COMPLETED


@requires_postgres
async def test_the_checkpoint_is_readable_after_the_run():
    """저장만 되고 읽히지 않으면 재개가 불가능하다 — 새로 연 checkpointer 로 읽는다."""
    async with open_checkpointer("postgres", url=URL) as checkpointer:
        submitter = RunSubmitter(runtime=EchoRuntime(), checkpointer=checkpointer)
        await submitter.submit(make_mission(), {"query": "q"}, run_id="pg-readable")

    async with open_checkpointer("postgres", url=URL) as checkpointer:
        found = await checkpointer.aget_tuple({"configurable": {"thread_id": "pg-readable"}})

    assert found is not None


@requires_postgres
async def test_the_async_contract_is_served():
    """동기 saver 를 돌려주면 ainvoke 가 NotImplementedError 로 죽는다."""
    async with open_checkpointer("postgres", url=URL) as checkpointer:
        assert await checkpointer.aget_tuple({"configurable": {"thread_id": "absent"}}) is None


@requires_postgres
async def test_two_runs_do_not_share_a_thread():
    """thread 가 섞이면 한 run 의 재개가 다른 run 의 state 를 집는다."""
    async with open_checkpointer("postgres", url=URL) as checkpointer:
        submitter = RunSubmitter(runtime=EchoRuntime(), checkpointer=checkpointer)
        await submitter.submit(make_mission(), {"query": "a"}, run_id="pg-a")
        await submitter.submit(make_mission(), {"query": "b"}, run_id="pg-b")

        first = await checkpointer.aget_tuple({"configurable": {"thread_id": "pg-a"}})
        second = await checkpointer.aget_tuple({"configurable": {"thread_id": "pg-b"}})

    assert first is not None
    assert second is not None
    assert first.config["configurable"]["thread_id"] != second.config["configurable"]["thread_id"]


# --- 커넥션 수명 --------------------------------------------------------------
# 여는 코드만 있고 닫는 코드가 없으면 "소유자가 명확하다" 고 볼 수 없다


@requires_postgres
async def test_leaving_the_block_releases_the_connection():
    """상주 프로세스는 프로세스 종료에 기댈 수 없다 — 물고 있으면 샌다."""
    async with open_checkpointer("postgres", url=URL) as checkpointer:
        await checkpointer.aget_tuple({"configurable": {"thread_id": "pg-close"}})
        assert not checkpointer.conn.closed

    assert checkpointer.conn.closed


@requires_postgres
async def test_a_failed_setup_does_not_leak_the_connection(monkeypatch):
    """setup 이 실패하면 이미 연 커넥션은 주인을 잃는다.

    재시도마다 하나씩 쌓여, 스키마가 안 만들어지는 것보다 **먼저 커넥션
    상한에 부딪힌다** — 그때는 원인이 setup 이라는 것이 드러나지 않는다.
    """
    from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

    opened: list[object] = []

    async def failing(self) -> None:
        opened.append(self.conn)
        raise RuntimeError("schema creation failed")

    monkeypatch.setattr(AsyncPostgresSaver, "setup", failing)

    with pytest.raises(AaestroError) as excinfo:
        async with open_checkpointer("postgres", url=URL):
            pass

    assert excinfo.value.code == ErrorCode.STOR_002
    assert opened, "커넥션을 열기 전에 실패했다면 이 테스트는 아무 것도 증명하지 않는다"
    assert opened[0].closed


async def test_an_unreachable_store_is_stor_002_without_the_url():
    """비밀번호가 든 연결 문자열은 메시지 · details 에 싣지 않는다 — 원인은 잇는다 (05)."""
    url = "postgresql://aaestro:s3cret-pw@127.0.0.1:1/absent?connect_timeout=1"

    with pytest.raises(AaestroError) as excinfo:
        async with open_checkpointer("postgres", url=url):
            pass

    error = excinfo.value
    assert error.code == ErrorCode.STOR_002
    assert error.__cause__ is not None
    assert "s3cret-pw" not in f"{error} {error.details}"
