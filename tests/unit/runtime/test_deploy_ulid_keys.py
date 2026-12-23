"""Declarations created with a server-issued ULID key deploy and run (#1133).

만들기가 발급한 키 (소문자 ULID 26자) 가 이름 자리의 모든 파생 — 컨테이너 라벨 · 볼륨 이름 ·
run 제출 — 을 지나는지 본다. 볼륨 이름 상한 (255자) 은 ULID 키 접두사를 붙여 잰다.
"""

from __future__ import annotations

import asyncio

import httpx
import pytest
from pydantic import ValidationError

from aaestro.core.identifiers import is_ulid, new_ulid
from aaestro.core.manifest import MAX_VOLUME_NAME_LENGTH, AgentManifest, agent_volume_name
from aaestro.orchestrator.control import create_app
from aaestro.orchestrator.runs import RunService
from aaestro.orchestrator.runstore import InMemoryRunStore
from aaestro.runtime.deployments import DeploymentStatus
from tests.fixtures.builders import is_container
from tests.unit.orchestrator.test_control_authoring import unnamed
from tests.unit.orchestrator.test_runs import FakeSubmitter
from tests.unit.runtime import test_deployments as shared

workspace = shared.workspace
docker = shared.docker
healthy = shared.healthy
manager = shared.manager


def _agent_with_volume(key: str, volume: str) -> AgentManifest:
    document = shared.agent_doc(key)
    document["spec"]["runtime"]["volumes"] = [{"name": volume, "mount_path": "/data"}]
    return AgentManifest.model_validate(document)


def _longest_volume(key: str) -> str:
    return "v" * (MAX_VOLUME_NAME_LENGTH - len(agent_volume_name(key, "")))


async def test_keys_issued_by_the_create_routes_deploy_and_run(manager, docker):
    # 볼륨 길이를 잴 키는 아직 모른다 — ULID 는 늘 26자라 같은 길이의 견본으로 잰다
    volume = _longest_volume(new_ulid())
    agent = shared.agent_doc("placeholder")
    agent["spec"]["runtime"]["volumes"] = [{"name": volume, "mount_path": "/data"}]
    app = create_app(InMemoryRunStore(), catalog=manager.catalog, author=manager.author)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://cp"
    ) as api:
        created = await api.post("/v1/agents", json=unnamed(agent))
        assert created.status_code == 201, created.text
        agent_key = created.json()["name"]
        graph = shared.graph_doc("placeholder", [agent_key])
        created = await api.post("/v1/graphs", json=unnamed(graph))
        assert created.status_code == 201, created.text
        graph_key = created.json()["name"]
    assert is_ulid(agent_key) and is_ulid(graph_key)

    record = await manager.deploy(graph_key)

    assert record.status == DeploymentStatus.READY
    assert [a.name for a in record.agents] == [agent_key]
    container = next(c for c in docker.created if is_container(c, agent_key))
    assert container["labels"]["aaestro.agent"] == agent_key
    volume_name = agent_volume_name(agent_key, volume)
    assert len(volume_name) == MAX_VOLUME_NAME_LENGTH
    assert container["volumes"][volume_name]["bind"] == "/data"

    run_store = InMemoryRunStore()
    submitter = FakeSubmitter(store=run_store)
    runs = RunService(
        catalog=manager.catalog, deployments=manager, submitter=submitter, store=run_store
    )
    submitted = await runs.submit(record.deployment_id, {"query": "q"})
    submitter.gate.set()
    await asyncio.gather(*runs.drivers.values())

    assert submitted.graph == graph_key
    assert run_store.get(submitted.run_id).status == "completed"
    await manager.launcher.stop_all()


def test_one_more_volume_character_after_the_ulid_prefix_is_rejected():
    key = new_ulid()

    with pytest.raises(ValidationError, match="prefixed with the agent name"):
        _agent_with_volume(key, _longest_volume(key) + "v")
