"""라우트 부재의 404 는 세 앱 모두 코드 없는 기본 응답이다 (#494)."""

from __future__ import annotations

import httpx
import pytest

from aaestro.agentd.server import AgentRuntime
from aaestro.agentd.server import create_app as create_agentd
from aaestro.catalog import Catalog
from aaestro.memory.http import TokenRegistry
from aaestro.memory.http import create_app as create_memory
from aaestro.memory.index import IndexRegistry
from aaestro.memory.recall import Recall
from aaestro.memory.service import MemoryService
from aaestro.memory.store import SqliteMemoryStore
from aaestro.orchestrator.control import create_app as create_control
from aaestro.orchestrator.runstore import InMemoryRunStore
from tests.fixtures.access import access_workspace

TOKEN = "t"
AUTH = {"authorization": f"Bearer {TOKEN}"}


class _Executor:
    async def execute(self, task):  # pragma: no cover - 라우팅 거절에서는 부르지 않는다
        raise AssertionError


def _control(tmp_path):
    catalog = Catalog.under(access_workspace(tmp_path))
    return create_control(InMemoryRunStore(), catalog=catalog, token=TOKEN)


def _agentd(_tmp_path):
    return create_agentd(AgentRuntime(agent="researcher", executor=_Executor()), token=TOKEN)


def _memory(_tmp_path):
    store = SqliteMemoryStore()
    indexer = IndexRegistry()
    return create_memory(
        MemoryService(store=store),
        Recall(indexes=indexer.indexes, store=store),
        TokenRegistry(),
        indexer=indexer,
    )


@pytest.mark.parametrize("build", [_control, _agentd, _memory], ids=["control", "agentd", "memory"])
async def test_an_unrouted_path_is_the_plain_404_in_every_app(build, tmp_path):
    app = build(tmp_path)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://x") as c:
        response = await c.get("/v1/nope-xyz", headers=AUTH)

    assert response.status_code == 404
    assert response.json() == {"detail": "Not Found"}
