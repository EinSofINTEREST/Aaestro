"""#476 1단계 — 런타임 키가 (배포, 에이전트, 레플리카) 라는 것을 고정한다.

같은 에이전트를 두 배포가 띄워도 이름 · 포트 · 토큰 · 기록이 서로 섞이지 않아야 한다.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from aaestro.core.errors import AaestroError, ErrorCode
from aaestro.core.manifest import AgentManifest
from aaestro.runtime.docker.engine import DockerEngine
from aaestro.runtime.launcher import AgentLauncher
from aaestro.runtime.names import NameKind
from aaestro.runtime.ports import A2APortAllocator
from aaestro.runtime.spec import container_name, legacy_container_name, prehash_container_name
from aaestro.runtime.tokens import TokenIssuer
from tests.fixtures.fake_docker import FakeDockerClient

REPO_ROOT = Path(__file__).resolve().parents[3]
DEP_A, DEP_B = "dep-aaaaaaaaaaaa", "dep-bbbbbbbbbbbb"


def manifest(name: str = "echo", *, servers: list[dict] | None = None) -> AgentManifest:
    raw = yaml.safe_load((REPO_ROOT / "agents" / "echo" / "manifest.yaml").read_text("utf-8"))
    raw["metadata"]["name"] = name
    raw["spec"]["a2a"]["enabled"] = True
    if servers:
        raw["spec"]["mcp"] = {"servers": servers}
    return AgentManifest.model_validate(raw)


def launcher() -> AgentLauncher:
    return AgentLauncher(
        engine=DockerEngine(client=FakeDockerClient()),
        ports=A2APortAllocator(port_range=(9100, 9199)),
    )


async def start(agents: AgentLauncher, deployment: str, *, replica: int = 0):
    port = agents.ports.allocate(deployment, "echo", replica=replica)
    return await agents.start(manifest(), deployment=deployment, replica=replica, a2a_port=port)


# --- 이름 ---------------------------------------------------------------------


def test_container_name_is_a_fixed_length_hash_of_the_key():
    assert len(container_name(DEP_A, "echo", 2)) == 28
    assert container_name(DEP_A, "echo", 2).startswith("aaestro-")
    assert container_name(DEP_A, "echo", 2) != container_name(DEP_B, "echo", 2)
    assert container_name(DEP_A, "echo", 2) != container_name(DEP_A, "echo", 1)
    assert prehash_container_name(DEP_A, "echo", 2) == f"aaestro-{DEP_A}-echo-2"
    assert legacy_container_name("echo", 2) == "aaestro-echo-2"


# --- 기동 · 정지 ----------------------------------------------------------------


async def test_two_deployments_start_the_same_agent_with_their_own_port_and_token():
    agents = launcher()

    a = await start(agents, DEP_A)
    b = await start(agents, DEP_B)

    assert a.a2a_port != b.a2a_port
    assert a.handle.container_id != b.handle.container_id
    assert agents.issuer.known(DEP_A, "echo") != agents.issuer.known(DEP_B, "echo")
    assert len(agents.replicas_of("echo")) == 2
    assert len(agents.replicas_of("echo", deployment=DEP_A)) == 1


async def test_the_same_replica_twice_in_one_deployment_is_rt_010():
    agents = launcher()
    await start(agents, DEP_A)

    with pytest.raises(AaestroError) as excinfo:
        await start(agents, DEP_A)

    assert excinfo.value.code == ErrorCode.RT_010


async def test_stopping_one_deployment_leaves_the_other_whole():
    agents = launcher()
    await start(agents, DEP_A)
    b = await start(agents, DEP_B)

    await agents.stop("echo", deployment=DEP_A)

    assert [x.deployment for x in agents.replicas_of("echo")] == [DEP_B]
    assert agents.ports.held(DEP_B, "echo") == b.a2a_port
    assert agents.ports.held(DEP_A, "echo") is None
    assert agents.issuer.known(DEP_B, "echo") is not None
    assert agents.issuer.known(DEP_A, "echo") is None


async def test_route_without_a_deployment_is_rt_010_when_several_hold_the_agent():
    agents = launcher()
    await start(agents, DEP_A)
    b = await start(agents, DEP_B)

    with pytest.raises(AaestroError) as excinfo:
        agents.route("echo")

    assert excinfo.value.code == ErrorCode.RT_010
    assert agents.route("echo", deployment=DEP_B) is b.client


# --- 토큰 ---------------------------------------------------------------------


def test_a_token_of_another_deployment_is_a_different_token():
    issuer = TokenIssuer()

    assert issuer.issue(DEP_A, "echo") != issuer.issue(DEP_B, "echo")
    assert issuer.issue(DEP_A, "echo") == issuer.issue(DEP_A, "echo")


# --- 이름 표 (#889) -------------------------------------------------------------


@pytest.mark.parametrize("name", ["a", "a" * 63])
async def test_container_name_is_28_characters_whatever_the_agent_name(name):
    agents = launcher()
    port = agents.ports.allocate(DEP_A, name)

    launched = await agents.start(manifest(name), deployment=DEP_A, a2a_port=port)

    recorded = agents.names.find(NameKind.AGENT, DEP_A, name, "0")
    assert recorded == container_name(DEP_A, name, 0)
    assert len(recorded) == 28
    client = agents.engine.client
    assert client.find(recorded) == launched.handle.container_id


async def test_a_restarted_replica_keeps_its_recorded_name():
    agents = launcher()
    # 재부착이 옛 이름을 적은 자리 — 다시 세워도 그 이름이다
    agents.names.ensure(NameKind.AGENT, DEP_A, "echo", "0", name="aaestro-former-name")
    await start(agents, DEP_A)
    await agents.stop("echo", deployment=DEP_A)

    again = await start(agents, DEP_A)

    assert agents.engine.client.find("aaestro-former-name") == again.handle.container_id
