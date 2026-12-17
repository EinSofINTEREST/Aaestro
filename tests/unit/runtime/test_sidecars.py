"""Unit tests for MCP sidecar lifecycle (#304)."""

from __future__ import annotations

import asyncio
import threading

import pytest
import structlog.testing

from aaestro.core.errors import AaestroError, ErrorCode
from aaestro.runtime.docker.errors import ImageMissingError, NetworkIsolationError
from aaestro.runtime.names import ContainerNames, InMemoryNames, NameKind, NameRow, hashed_name
from aaestro.runtime.sidecars import (
    McpSidecars,
    ProxyAttachment,
    sidecar_env,
)
from tests.fixtures.builders import make_manifest
from tests.fixtures.fake_docker import FakeDockerClient
from tests.fixtures.waiting import spin, until

PROXY = ProxyAttachment(container="aaestro-egress-1", alias="aaestro-egress")
DEPLOYMENT = "dep-1"
LEGACY_NETWORK = "aaestro-researcher--mcp"  # #476 이전의 이름


def sc(deployment: str, server: str) -> str:
    """사이드카 이름 — (배포, 에이전트, 서버) 의 해시다 (#889)."""
    return hashed_name(NameKind.SIDECAR, deployment, "researcher", server)


def net(deployment: str) -> str:
    return hashed_name(NameKind.NETWORK, deployment, "researcher")


SEARCH_NAME = sc(DEPLOYMENT, "search")


def with_servers(*servers, env_allowlist=()):
    return make_manifest(
        metadata={"name": "researcher", "version": "0.1.0"},
        spec={
            "mcp": {"servers": list(servers)},
            "runtime": {"env_allowlist": list(env_allowlist)},
        },
    )


BROWSER = {
    "name": "browser",
    "transport": "streamable-http",
    "sidecar": {
        "image": "mcp/playwright:1.2.0",
        "resources": {"cpu": "0.5", "memory": "512Mi"},
        "port": 3000,
    },
    "env_allowlist": ["BROWSER_KEY"],
}
SEARCH = {
    "name": "search",
    "transport": "streamable-http",
    "sidecar": {"image": "mcp/search:0.3.0"},
}
AGENT_ENV = {
    "BROWSER_KEY": "k-browser",
    "OTHER_SECRET": "k-other",
    "ANTHROPIC_API_KEY": "identity",
    "AAESTRO_ACCESS_CREDENTIAL": "identity",
    "HTTPS_PROXY": "http://researcher:identity@aaestro-egress:8080",
    "https_proxy": "http://researcher:identity@aaestro-egress:8080",
}


def sidecar_ids(docker: FakeDockerClient) -> list[str]:
    return [
        f"container-{index:04d}" + "0" * 20
        for index, kwargs in enumerate(docker.created, start=1)
        if kwargs["labels"].get("aaestro.role") == "mcp-sidecar"
    ]


async def test_start_runs_each_sidecar_hardened_on_its_own_internal_network():
    docker = FakeDockerClient()
    manifest = with_servers(BROWSER, SEARCH, env_allowlist=["BROWSER_KEY"])

    await McpSidecars(docker).start(manifest, AGENT_ENV, deployment=DEPLOYMENT)

    network = net("dep-1")
    assert (network, True) in zip(docker.networks, docker.internal_requests, strict=True)
    browser, search = docker.created
    assert browser["name"] == sc("dep-1", "browser")
    assert search["name"] == sc("dep-1", "search")
    assert browser["network"] == network
    assert browser["ports"] == {}
    assert browser["user"] == "1000:1000"
    assert browser["read_only"] is True
    assert browser["cap_drop"] == ["ALL"]
    assert browser["security_opt"] == ["no-new-privileges:true"]
    assert browser["cgroupns"] == "private"
    assert browser["init"] is True
    assert browser["restart_policy"] == {"Name": "on-failure", "MaximumRetryCount": 5}
    assert browser["nano_cpus"] == 500_000_000
    assert browser["mem_limit"] == 512 * 1024 * 1024
    assert search["nano_cpus"] == 1_000_000_000  # 미선언은 프레임워크 기본값 (02 Resources)
    assert docker.started == [f"container-{i:04d}" + "0" * 20 for i in (1, 2)]


def test_a_sidecar_gets_only_its_allowlist_and_the_egress_wiring():
    manifest = with_servers(BROWSER, env_allowlist=["BROWSER_KEY"])

    env = sidecar_env(manifest.spec.mcp.servers[0], AGENT_ENV)

    # 신원은 프록시 배선에만 실린다 — 모델 키 자리·레지스트리 자격 이름으로는 넘기지 않는다
    assert env == {
        "BROWSER_KEY": "k-browser",
        "HTTPS_PROXY": AGENT_ENV["HTTPS_PROXY"],
        "https_proxy": AGENT_ENV["https_proxy"],
        "HOME": "/tmp",  # noqa: S108 — 컨테이너 안 tmpfs
    }


async def test_with_the_proxy_only_the_proxy_joins_the_sidecar_network():
    docker = FakeDockerClient()
    sidecars = McpSidecars(docker, proxy=PROXY)
    manifest = with_servers(SEARCH)

    await sidecars.start(manifest, {}, deployment=DEPLOYMENT)

    assert docker.connected == [(net("dep-1"), PROXY.container, (PROXY.alias,))]
    assert sidecars.agent_networks(manifest, deployment=DEPLOYMENT) == ()


async def test_without_the_proxy_the_agent_joins_its_own_sidecar_network():
    docker = FakeDockerClient()
    sidecars = McpSidecars(docker)
    manifest = with_servers(SEARCH)

    await sidecars.start(manifest, {}, deployment=DEPLOYMENT)

    assert docker.connected == []
    assert sidecars.agent_networks(manifest, deployment=DEPLOYMENT) == (net("dep-1"),)


async def test_an_agent_without_sidecars_touches_nothing():
    docker = FakeDockerClient()
    sidecars = McpSidecars(docker, proxy=PROXY)
    manifest = with_servers(
        {"name": "corp", "transport": "streamable-http", "url": "https://mcp.example.com/mcp"}
    )

    await sidecars.start(manifest, AGENT_ENV, deployment=DEPLOYMENT)

    assert docker.created == [] and docker.networks == [] and docker.connected == []
    assert sidecars.agent_networks(manifest, deployment=DEPLOYMENT) == ()


async def test_stop_removes_the_sidecars_but_not_the_agent_replicas():
    docker = FakeDockerClient()
    sidecars = McpSidecars(docker, proxy=PROXY)
    # 같은 에이전트 라벨을 단 레플리카 컨테이너 — 사이드카 정리가 건드리면 안 된다
    replica = docker.create(name="aaestro-researcher-0", labels={"aaestro.agent": "researcher"})
    await sidecars.start(
        with_servers(BROWSER, SEARCH, env_allowlist=["BROWSER_KEY"]),
        AGENT_ENV,
        deployment=DEPLOYMENT,
    )
    started = sidecar_ids(docker)

    await sidecars.stop("researcher", deployment=DEPLOYMENT)

    assert len(started) == 2
    assert replica not in docker.removed
    assert sorted(docker.removed) == sorted(started)
    assert docker.disconnected == [(net("dep-1"), PROXY.container)]
    assert docker.removed_networks == [net("dep-1")]


async def test_stop_keeps_cleaning_when_a_step_fails():
    class Flaky(FakeDockerClient):
        def disconnect(self, network, container):
            raise RuntimeError("daemon hiccup")

    docker = Flaky()
    sidecars = McpSidecars(docker, proxy=PROXY)
    await sidecars.start(with_servers(SEARCH), {}, deployment=DEPLOYMENT)

    await sidecars.stop("researcher", deployment=DEPLOYMENT)

    assert docker.removed and docker.removed_networks == [net("dep-1")]


async def test_a_deploy_replaces_a_leftover_sidecar_but_reattach_reuses_a_sound_one():
    docker = FakeDockerClient()
    sidecars = McpSidecars(docker)
    manifest = with_servers(SEARCH)
    await sidecars.start(manifest, {}, deployment=DEPLOYMENT)
    first = docker.find(SEARCH_NAME)

    await sidecars.start(manifest, {}, deployment=DEPLOYMENT, reuse=True)
    assert docker.find(SEARCH_NAME) == first

    await sidecars.start(manifest, {}, deployment=DEPLOYMENT)
    assert first in docker.removed
    assert docker.find(SEARCH_NAME) not in (None, first)


async def test_reattach_replaces_a_sidecar_that_is_not_running():
    docker = FakeDockerClient(state={"Running": False, "ExitCode": 1})
    sidecars = McpSidecars(docker)
    manifest = with_servers(SEARCH)
    await sidecars.start(manifest, {}, deployment=DEPLOYMENT)
    first = docker.find(SEARCH_NAME)

    await sidecars.start(manifest, {}, deployment=DEPLOYMENT, reuse=True)

    assert first in docker.removed


async def test_reattach_replaces_a_sidecar_attached_to_another_network():
    docker = FakeDockerClient(attached=(net("dep-1"), "bridge"))
    sidecars = McpSidecars(docker)
    manifest = with_servers(SEARCH)
    await sidecars.start(manifest, {}, deployment=DEPLOYMENT)
    first = docker.find(SEARCH_NAME)

    await sidecars.start(manifest, {}, deployment=DEPLOYMENT, reuse=True)

    assert first in docker.removed


@pytest.mark.parametrize(
    "hardening",
    [
        {"CapDrop": None, "ReadonlyRootfs": True, "User": "1000:1000"},
        {"CapDrop": ["ALL"], "ReadonlyRootfs": True, "User": "1000:1000", "Privileged": True},
    ],
)
async def test_reattach_replaces_a_sidecar_that_lost_its_hardening(hardening):
    docker = FakeDockerClient()
    sidecars = McpSidecars(docker)
    manifest = with_servers(SEARCH)
    await sidecars.start(manifest, {}, deployment=DEPLOYMENT)
    first = docker.find(SEARCH_NAME)
    docker.hardening_by_id[first] = hardening

    await sidecars.start(manifest, {}, deployment=DEPLOYMENT, reuse=True)

    assert first in docker.removed


async def test_reattach_replaces_a_sidecar_that_runs_without_init():
    """init 만 빠진 사이드카 — 나머지 경화가 정상이어도 PID 1 이 SIGTERM 을 무시한다 (#570)."""
    docker = FakeDockerClient()
    sidecars = McpSidecars(docker)
    manifest = with_servers(SEARCH)
    await sidecars.start(manifest, {}, deployment=DEPLOYMENT)
    first = docker.find(SEARCH_NAME)
    docker.hardening_by_id[first] = {**docker.hardening_of(first), "Init": None}

    await sidecars.start(manifest, {}, deployment=DEPLOYMENT, reuse=True)

    assert first in docker.removed


@pytest.mark.parametrize(
    ("field", "value"),
    [("NanoCpus", None), ("NanoCpus", 0), ("Memory", None), ("Memory", -1), ("Memory", True)],
)
async def test_reattach_replaces_a_sidecar_without_resource_limits(field, value):
    """한도가 없거나 (키 누락 · 0 이하 · int 아님) 무제한인 사이드카는 재사용하지 않는다 (#649)."""
    docker = FakeDockerClient()
    sidecars = McpSidecars(docker)
    manifest = with_servers(SEARCH)
    await sidecars.start(manifest, {}, deployment=DEPLOYMENT)
    first = docker.find(SEARCH_NAME)
    found = docker.hardening_of(first)
    if value is None:
        found.pop(field)
    else:
        found[field] = value
    docker.hardening_by_id[first] = found

    await sidecars.start(manifest, {}, deployment=DEPLOYMENT, reuse=True)

    assert first in docker.removed


async def test_a_sidecar_that_fails_to_start_is_removed_and_reported():
    docker = FakeDockerClient(start_error=RuntimeError("boom"))

    with pytest.raises(AaestroError) as caught:
        await McpSidecars(docker).start(with_servers(SEARCH), {}, deployment=DEPLOYMENT)

    assert caught.value.code == ErrorCode.RT_001
    assert caught.value.details["mcp_server"] == "search"
    assert docker.removed == ["container-0001" + "0" * 20]


@pytest.mark.parametrize(
    ("field", "value"),
    [("PidsLimit", None), ("SecurityOpt", ["seccomp=unconfined"]),
     ("Mounts", [{"Type": "bind", "Source": "/var/run/docker.sock",
                  "Destination": "/var/run/docker.sock", "RW": True}])],
)  # fmt: skip
async def test_a_fresh_sidecar_whose_hardening_did_not_take_is_removed_not_started(field, value):
    """새로 세운 사이드카도 재사용과 같은 대조를 거친다 (#501) — 띄우지 않고 지운다."""
    docker = FakeDockerClient()
    sidecars = McpSidecars(docker)
    created = docker.create

    def weakened_create(**kwargs):
        container_id = created(**kwargs)
        docker.hardening_by_id[container_id] = {**docker.hardening_of(container_id), field: value}
        return container_id

    docker.create = weakened_create

    with pytest.raises(AaestroError) as caught:
        await sidecars.start(with_servers(SEARCH), {}, deployment=DEPLOYMENT)

    assert caught.value.code == ErrorCode.RT_001
    assert caught.value.retryable is False
    assert caught.value.details["kind"] == "hardening"
    assert caught.value.details["fields"] == [field]
    assert caught.value.details["mcp_server"] == "search"
    assert "/var/run" not in str(caught.value.details)
    assert docker.started == []
    assert docker.removed == ["container-0001" + "0" * 20]


@pytest.mark.parametrize(
    "lookup",
    [{"hardening_error": ConnectionError("eof")},
     {"image_volumes": {"mcp/search:0.3.0": ConnectionError("eof")}}],
    ids=["container", "image"],
)  # fmt: skip
async def test_a_fresh_sidecar_whose_hardening_cannot_be_read_is_a_retryable_failure(lookup):
    """조회 실패는 불일치가 아니다 — 재시도 가능한 기동 실패로, 띄우지 않고 지운다 (#501)."""
    docker = FakeDockerClient(**lookup)

    with pytest.raises(AaestroError) as caught:
        await McpSidecars(docker).start(with_servers(SEARCH), {}, deployment=DEPLOYMENT)

    assert caught.value.code == ErrorCode.RT_001
    assert caught.value.retryable is True
    assert caught.value.details.get("kind") is None
    assert caught.value.details["reason"] == "ConnectionError"
    assert caught.value.details["mcp_server"] == "search"
    assert docker.started == []
    assert docker.removed == ["container-0001" + "0" * 20]


@pytest.mark.parametrize(
    "malformed", [{"Mounts": ["/var/run/docker.sock"]}, {"CapDrop": 5}], ids=["mounts", "capdrop"]
)
async def test_a_fresh_sidecar_with_malformed_inspect_is_removed_and_retryable(malformed):
    """정리는 예외 종류에 의존하지 않는다 — 판정 중 예외도 지우고 재시도 가능하게 올린다."""
    docker = FakeDockerClient()
    created = docker.create

    def malformed_create(**kwargs):
        container_id = created(**kwargs)
        docker.hardening_by_id[container_id] = {**docker.hardening_of(container_id), **malformed}
        return container_id

    docker.create = malformed_create

    with pytest.raises(AaestroError) as caught:
        await McpSidecars(docker).start(with_servers(SEARCH), {}, deployment=DEPLOYMENT)

    assert caught.value.code == ErrorCode.RT_001
    assert caught.value.retryable is True
    assert caught.value.details.get("kind") is None
    assert caught.value.details["mcp_server"] == "search"
    assert docker.started == []
    assert docker.removed == ["container-0001" + "0" * 20]


@pytest.mark.parametrize(
    ("error", "retryable"),
    [
        (ImageMissingError("mcp/search:0.3.0"), False),
        # daemon · 레지스트리 장애는 다시 세우면 설 수 있다 — 엔진과 같은 규칙 (#520)
        (RuntimeError("registry unreachable"), True),
    ],
    ids=["missing", "transient"],
)
async def test_a_sidecar_image_failure_is_rt_004_retryable_unless_missing(error, retryable):
    docker = FakeDockerClient(image_error=error)

    with pytest.raises(AaestroError) as caught:
        await McpSidecars(docker).start(with_servers(SEARCH), {}, deployment=DEPLOYMENT)

    assert caught.value.code == ErrorCode.RT_004
    assert caught.value.retryable is retryable
    assert docker.created == []


async def test_a_sidecar_network_that_is_not_internal_is_refused():
    docker = FakeDockerClient(
        network_error=NetworkIsolationError(net("dep-1"), expected=True, actual=False)
    )

    with pytest.raises(AaestroError) as caught:
        await McpSidecars(docker, proxy=PROXY).start(
            with_servers(SEARCH), {}, deployment=DEPLOYMENT
        )

    assert caught.value.code == ErrorCode.RT_001
    assert docker.created == [] and docker.connected == []


async def test_stop_removes_the_anonymous_volumes_of_the_sidecars_too():
    """이미지 VOLUME 이 만든 익명 볼륨은 컨테이너와 함께 지워야 남지 않는다 (#511)."""
    docker = FakeDockerClient(image_volumes={"mcp/playwright:1.2.0": {"/data"}})
    sidecars = McpSidecars(docker, proxy=PROXY)
    await sidecars.start(
        with_servers(BROWSER, env_allowlist=["BROWSER_KEY"]), AGENT_ENV, deployment=DEPLOYMENT
    )
    (sidecar,) = sidecar_ids(docker)
    assert docker.anonymous_volumes[sidecar] == {"/data"}

    await sidecars.stop("researcher", deployment=DEPLOYMENT)

    assert docker.anonymous_volumes[sidecar] == set()


async def test_sidecar_gets_the_default_runtime_and_reattach_replaces_one_on_another():
    docker = FakeDockerClient(default_runtime="runsc")
    sidecars = McpSidecars(docker)
    manifest = with_servers(SEARCH)
    await sidecars.start(manifest, {}, deployment=DEPLOYMENT)
    first = docker.find(SEARCH_NAME)
    assert docker.created[0]["runtime"] == "runsc"

    await sidecars.start(manifest, {}, deployment=DEPLOYMENT, reuse=True)
    assert first not in docker.removed

    docker.hardening_by_id[first] = {**docker.hardening_of(first), "Runtime": "runc"}
    await sidecars.start(manifest, {}, deployment=DEPLOYMENT, reuse=True)
    assert first in docker.removed


# --- 배포마다 따로 (#476) --------------------------------------------------------


def legacy_sidecar(docker: FakeDockerClient, owner: str | None = "dep-other") -> str:
    """#476 이전 이름 (배포 id 없음) 의 사이드카 — ``owner`` 가 None 이면 라벨 없는 옛 것."""
    labels = {"aaestro.agent": "researcher", "aaestro.role": "mcp-sidecar",
              "aaestro.mcp_sidecar": "search"}  # fmt: skip
    if owner is not None:
        labels["aaestro.deployment"] = owner
    return docker.create(name="aaestro-researcher--mcp-search", labels=labels)


async def test_start_labels_the_sidecar_with_its_deployment():
    docker = FakeDockerClient()

    await McpSidecars(docker).start(with_servers(SEARCH), {}, deployment=DEPLOYMENT)

    assert docker.created[-1]["labels"]["aaestro.deployment"] == DEPLOYMENT


async def test_two_deployments_of_one_agent_run_their_own_sidecars_and_networks():
    """같은 에이전트의 사이드카는 배포마다 따로 선다 — 둘 다 뜨고 서로를 지우지 않는다."""
    docker = FakeDockerClient()
    sidecars = McpSidecars(docker)
    manifest = with_servers(SEARCH)

    await sidecars.start(manifest, {}, deployment="dep-1")
    await sidecars.start(manifest, {}, deployment="dep-2")

    assert [c["name"] for c in docker.created] == [
        sc("dep-1", "search"),
        sc("dep-2", "search"),
    ]
    assert [c["network"] for c in docker.created] == [
        net("dep-1"),
        net("dep-2"),
    ]
    assert docker.removed == []
    assert sidecars.agent_networks(manifest, deployment="dep-1") != sidecars.agent_networks(
        manifest, deployment="dep-2"
    )


async def test_stopping_one_deployment_leaves_the_others_sidecar_and_network():
    docker = FakeDockerClient()
    sidecars = McpSidecars(docker, proxy=PROXY)
    manifest = with_servers(SEARCH)
    await sidecars.start(manifest, {}, deployment="dep-1")
    await sidecars.start(manifest, {}, deployment="dep-2")
    theirs = docker.find(sc("dep-2", "search"))

    await sidecars.stop("researcher", deployment="dep-1")

    assert theirs not in docker.removed
    assert len(docker.removed) == 1
    assert docker.removed_networks == [net("dep-1")]
    assert docker.disconnected == [(net("dep-1"), PROXY.container)]


async def test_start_leaves_a_sidecar_under_the_old_name_alone():
    """옛 이름의 사이드카는 이름이 다르다 — 기동은 건드리지 않고 새 이름으로 세운다."""
    docker = FakeDockerClient()
    old = legacy_sidecar(docker)
    unlabeled = docker.create(name="aaestro-researcher--mcp-other", labels={})

    await McpSidecars(docker).start(with_servers(SEARCH), {}, deployment=DEPLOYMENT)

    assert old not in docker.removed and unlabeled not in docker.removed
    assert docker.find(SEARCH_NAME) is not None


async def test_stop_removes_a_sidecar_under_the_old_name_labeled_with_this_deployment():
    """넘겨받은 옛 이름 사이드카 — 라벨이 이 배포와 같으면 지우고 옛 네트워크도 치운다."""
    docker = FakeDockerClient()
    sidecars = McpSidecars(docker, proxy=PROXY)
    await sidecars.start(with_servers(SEARCH), {}, deployment=DEPLOYMENT)
    old = legacy_sidecar(docker, owner=DEPLOYMENT)

    await sidecars.stop("researcher", deployment=DEPLOYMENT)

    assert old in docker.removed
    assert docker.removed_networks == [net(DEPLOYMENT), LEGACY_NETWORK]
    assert (LEGACY_NETWORK, PROXY.container) in docker.disconnected


async def test_stop_spares_another_deployments_sidecar_under_the_old_name():
    docker = FakeDockerClient()
    sidecars = McpSidecars(docker, proxy=PROXY)
    await sidecars.start(with_servers(SEARCH), {}, deployment=DEPLOYMENT)
    theirs = legacy_sidecar(docker)

    await sidecars.stop("researcher", deployment=DEPLOYMENT)

    assert theirs not in docker.removed
    # 그 배포가 아직 쓰는 옛 네트워크 · 프록시 연결은 그대로다
    assert docker.removed_networks == [net(DEPLOYMENT)]
    assert all(network != LEGACY_NETWORK for network, _ in docker.disconnected)


async def test_a_live_deployments_sidecar_under_the_new_name_does_not_keep_the_old_network():
    """새 이름은 배포마다 네트워크가 따로다 — 옛 네트워크를 쓰는 것은 옛 이름의 사이드카뿐이다."""
    docker = FakeDockerClient()
    sidecars = McpSidecars(docker, proxy=PROXY)
    manifest = with_servers(SEARCH)
    await sidecars.start(manifest, {}, deployment=DEPLOYMENT)
    await sidecars.start(manifest, {}, deployment="dep-2")
    legacy_sidecar(docker, owner=DEPLOYMENT)

    await sidecars.stop("researcher", deployment=DEPLOYMENT)

    assert LEGACY_NETWORK in docker.removed_networks


async def test_stop_reports_whether_every_sidecar_was_removed(monkeypatch):
    docker = FakeDockerClient()
    sidecars = McpSidecars(docker)
    await sidecars.start(with_servers(SEARCH), {}, deployment=DEPLOYMENT)
    real = docker.remove

    def busy(container_id):
        raise RuntimeError("busy")

    monkeypatch.setattr(docker, "remove", busy)
    assert await sidecars.stop("researcher", deployment=DEPLOYMENT) is True

    monkeypatch.setattr(docker, "remove", real)
    assert await sidecars.stop("researcher", deployment=DEPLOYMENT) is False
    assert docker.find(SEARCH_NAME) is None


async def test_a_dead_deployments_sidecar_under_the_old_name_is_cleaned():
    """주인 배포가 끝났으면 (`holds` 가 거짓) 잔재다 — 정지가 지우고 옛 네트워크도 치운다."""
    docker = FakeDockerClient()
    sidecars = McpSidecars(docker, proxy=PROXY, holds=lambda deployment: False)
    stale = legacy_sidecar(docker)

    await sidecars.stop("researcher", deployment=DEPLOYMENT)

    assert stale in docker.removed
    assert LEGACY_NETWORK in docker.removed_networks


async def test_an_old_sidecar_whose_owner_lookup_fails_is_kept():
    def broken(deployment):
        raise RuntimeError("store down")

    docker = FakeDockerClient()
    theirs = legacy_sidecar(docker)

    await McpSidecars(docker, holds=broken).stop("researcher", deployment=DEPLOYMENT)

    assert theirs not in docker.removed
    assert LEGACY_NETWORK not in docker.removed_networks


async def test_stop_leaves_the_network_when_the_sidecars_cannot_be_listed():
    """남은 사이드카를 모르면 네트워크 · 프록시 연결을 남긴다 — 다음 정지가 다시 지운다."""

    class Unlisted(FakeDockerClient):
        def labeled(self, labels):
            raise RuntimeError("daemon hiccup")

    docker = Unlisted()
    sidecars = McpSidecars(docker, proxy=PROXY)
    await sidecars.start(with_servers(SEARCH), {}, deployment=DEPLOYMENT)

    assert await sidecars.stop("researcher", deployment=DEPLOYMENT) is True

    assert docker.disconnected == []
    assert docker.removed_networks == []


async def test_stop_counts_an_unreadable_network_name_as_left_and_keeps_the_row():
    """네트워크 이름을 읽지 못하면 사이드카는 지우되 네트워크는 남기고 True 다 — 예외로 해체를
    멈추지 않는다 (PR #920 리뷰). 행은 남아 다음 해체가 그 이름으로 지운다."""
    store = FlakyNames()
    docker = FakeDockerClient()
    sidecars = McpSidecars(docker, names=ContainerNames(store))
    await sidecars.start(with_servers(SEARCH), {}, deployment=DEPLOYMENT)
    store.fail_lookup = True

    with structlog.testing.capture_logs() as logs:
        assert await sidecars.stop("researcher", deployment=DEPLOYMENT) is True

    assert docker.removed  # 사이드카는 지웠다
    assert docker.removed_networks == []
    assert [e["event"] for e in logs if e["log_level"] == "warning"] == [
        "mcp sidecar network name could not be read"
    ]
    store.fail_lookup = False
    assert sidecars.names.find(NameKind.NETWORK, DEPLOYMENT, "researcher") is not None
    assert await sidecars.stop("researcher", deployment=DEPLOYMENT) is False
    assert docker.removed_networks == [hashed_name(NameKind.NETWORK, DEPLOYMENT, "researcher")]


@pytest.mark.parametrize(
    ("held", "cleaned", "left"),
    [(True, False, False), (False, True, False), (RuntimeError("store down"), False, True)],
)
async def test_an_unlabeled_old_sidecar_is_removed_only_when_this_deployment_is_the_sole_holder(
    held, cleaned, left
):
    """라벨 없는 옛 사이드카는 이 에이전트를 선언한 다른 배포가 없을 때만 이 배포의 것이다. 다른
    배포가 있거나 확인하지 못하면 지우지 않는다 (#476 결정 C). 다른 배포가 쥔 것은 정상적인
    남김이고, 확인하지 못한 것은 남았을 수 있다 — 호출자가 LOST 로 둔다."""
    asked = []

    def name_held_by_other(agent, deployment):
        asked.append((agent, deployment))
        if isinstance(held, Exception):
            raise held
        return held

    docker = FakeDockerClient()
    sidecars = McpSidecars(docker, proxy=PROXY, name_held_by_other=name_held_by_other)
    old = legacy_sidecar(docker, owner=None)

    assert await sidecars.stop("researcher", deployment=DEPLOYMENT) is left

    assert asked == [("researcher", DEPLOYMENT)]
    assert (old in docker.removed) is cleaned
    assert (LEGACY_NETWORK in docker.removed_networks) is cleaned


async def test_the_owner_lookups_run_off_the_event_loop():
    """`holds` · `name_held_by_other` 는 동기 저장소 호출이다 — 루프 스레드에서 부르지 않는다."""
    loop_thread = threading.current_thread()
    seen = []

    def holds(deployment):
        seen.append(threading.current_thread())
        return True

    def name_held_by_other(agent, deployment):
        seen.append(threading.current_thread())
        return False

    docker = FakeDockerClient()
    legacy_sidecar(docker)
    legacy_sidecar(docker, owner=None)

    await McpSidecars(docker, holds=holds, name_held_by_other=name_held_by_other).stop(
        "researcher", deployment=DEPLOYMENT
    )

    assert len(seen) == 2 and all(thread is not loop_thread for thread in seen)


@pytest.mark.parametrize("removable", [True, False])
async def test_stop_reattaches_the_proxy_when_the_network_cannot_be_removed(removable):
    """뗀 뒤 네트워크를 못 지우면 프록시를 같은 별칭으로 다시 붙인다 — 지웠으면 붙이지 않는다.
    남은 네트워크는 남은 것으로 센다 — 배포마다 따로라 다음 해체 말고는 지울 쪽이 없다."""

    class Busy(FakeDockerClient):
        def remove_network(self, name):
            if not removable:
                raise RuntimeError("network has active endpoints")
            super().remove_network(name)

    docker = Busy()
    sidecars = McpSidecars(docker, proxy=PROXY)
    await sidecars.start(with_servers(SEARCH), {}, deployment=DEPLOYMENT)
    attached = list(docker.connected)
    network = net(DEPLOYMENT)

    assert await sidecars.stop("researcher", deployment=DEPLOYMENT) is not removable

    reattached = docker.connected[len(attached) :]
    assert docker.disconnected == [(network, PROXY.container)]
    assert reattached == ([] if removable else [(network, PROXY.container, (PROXY.alias,))])


async def test_stop_counts_a_network_it_could_not_remove_as_left_without_the_proxy():
    """프록시 없이도 같다 — 지우지 못한 이 배포의 사이드카 네트워크는 LOST 로 다시 지운다."""

    class Busy(FakeDockerClient):
        def remove_network(self, name):
            raise RuntimeError("network has active endpoints")

    docker = Busy()
    sidecars = McpSidecars(docker)
    await sidecars.start(with_servers(SEARCH), {}, deployment=DEPLOYMENT)

    assert await sidecars.stop("researcher", deployment=DEPLOYMENT) is True
    assert docker.removed  # 사이드카는 지웠다 — 남은 것은 네트워크다


async def test_stop_counts_a_sidecar_whose_labels_cannot_be_read_as_left():
    """주인을 확인하지 못한 컨테이너는 남았을 수 있다 — 호출자가 LOST 로 둔다."""

    class Unreadable(FakeDockerClient):
        def labels_of(self, container_id):
            raise RuntimeError("daemon hiccup")

    docker = Unreadable()
    sidecars = McpSidecars(docker)
    await sidecars.start(with_servers(SEARCH), {}, deployment=DEPLOYMENT)

    assert await sidecars.stop("researcher", deployment=DEPLOYMENT) is True
    assert docker.removed == []


async def test_stop_does_not_count_an_old_sidecar_kept_for_a_live_deployment_as_left():
    """라벨 없는 옛 것을 다른 살아 있는 배포가 선언했으면 정상적인 남김 — LOST 가 아니다."""
    docker = FakeDockerClient()
    sidecars = McpSidecars(docker, name_held_by_other=lambda agent, deployment: True)
    kept = legacy_sidecar(docker, owner=None)

    assert await sidecars.stop("researcher", deployment=DEPLOYMENT) is False
    assert kept not in docker.removed


# --- 이름 표 (#889) --------------------------------------------------------------


def prehash_sidecar(docker: FakeDockerClient, owner: str, server: str = "search") -> str:
    """#476 이름 (배포 id 가 이름에 든다) 의 사이드카 — #889 이전 배포가 남긴 것."""
    labels = {"aaestro.agent": "researcher", "aaestro.role": "mcp-sidecar",
              "aaestro.mcp_sidecar": server, "aaestro.deployment": owner}  # fmt: skip
    return docker.create(name=f"aaestro-{DEPLOYMENT}-researcher--mcp-{server}", labels=labels)


async def test_adopt_records_the_476_name_of_a_sidecar_whose_labels_match():
    docker = FakeDockerClient()
    prehash_sidecar(docker, DEPLOYMENT)
    sidecars = McpSidecars(docker)

    await sidecars.adopt(with_servers(SEARCH), deployment=DEPLOYMENT)

    assert sidecars.names.sidecars(DEPLOYMENT, "researcher") == {
        "search": f"aaestro-{DEPLOYMENT}-researcher--mcp-search"
    }
    assert sidecars.agent_networks(with_servers(SEARCH), deployment=DEPLOYMENT) == (
        f"aaestro-{DEPLOYMENT}-researcher--mcp",
    )


async def test_adopt_leaves_a_sidecar_of_another_deployment_and_the_sidecar_gets_a_new_name():
    docker = FakeDockerClient()
    theirs = prehash_sidecar(docker, "dep-other")
    sidecars = McpSidecars(docker)

    await sidecars.adopt(with_servers(SEARCH), deployment=DEPLOYMENT)
    await sidecars.start(with_servers(SEARCH), {}, deployment=DEPLOYMENT, reuse=True)

    assert sidecars.names.sidecars(DEPLOYMENT, "researcher") == {"search": SEARCH_NAME}
    assert theirs not in docker.removed


async def test_adopt_records_an_unlabeled_pre_476_sidecar_only_for_the_sole_holder():
    docker = FakeDockerClient()
    legacy_sidecar(docker, owner=None)
    shared = McpSidecars(docker, name_held_by_other=lambda agent, deployment: True)
    sole = McpSidecars(docker, name_held_by_other=lambda agent, deployment: False)

    await shared.adopt(with_servers(SEARCH), deployment=DEPLOYMENT)
    await sole.adopt(with_servers(SEARCH), deployment=DEPLOYMENT)

    assert shared.names.sidecars(DEPLOYMENT, "researcher") == {}
    assert sole.names.sidecars(DEPLOYMENT, "researcher") == {
        "search": "aaestro-researcher--mcp-search"
    }


async def test_adopt_reports_a_name_it_could_not_record_instead_of_raising():
    """표 기록 실패 (RT_010) 는 False 로 알린다 — 재부착 전체를 멈추지 않는다 (#889 qa)."""
    docker = FakeDockerClient()
    prehash_sidecar(docker, DEPLOYMENT)
    old = f"aaestro-{DEPLOYMENT}-researcher--mcp-search"
    sidecars = McpSidecars(docker)
    # 그 옛 이름이 이미 다른 키에 적혀 있다 — 기록이 RT_010 으로 실패한다
    sidecars.names.store.ensure_name(NameRow(old, "dep-other", "researcher", NameKind.SIDECAR, "x"))

    with structlog.testing.capture_logs() as logs:
        adopted = await sidecars.adopt(with_servers(SEARCH), deployment=DEPLOYMENT)

    assert adopted is False
    assert sidecars.names.sidecars(DEPLOYMENT, "researcher") == {}
    [warned] = [
        e for e in logs if e["event"] == "former mcp sidecar not adopted; lookup or record failed"
    ]
    assert warned["error_code"] == ErrorCode.RT_010


class FlakyNames(InMemoryNames):
    """표 조회 · 특정 종류의 기록이 실패하는 저장소 — 재부착의 반쪽 기록을 재현한다."""

    def __init__(
        self, *, fail_lookup: bool = False, fail_kind: NameKind | None = None, ok_lookups: int = 0
    ) -> None:
        super().__init__()
        self.fail_lookup = fail_lookup
        self.fail_kind = fail_kind
        self.ok_lookups = ok_lookups  # 조회 실패 전에 통과시킬 조회 수

    def names_of(self, deployment_id: str):
        if self.fail_lookup and self.ok_lookups <= 0:
            raise RuntimeError("table unreachable")
        self.ok_lookups -= 1
        return super().names_of(deployment_id)

    def ensure_name(self, row: NameRow) -> str:
        if row.kind is self.fail_kind:
            raise RuntimeError("table write failed")
        return super().ensure_name(row)


@pytest.mark.parametrize("network_recorded", [False, True])
async def test_adopt_reports_a_failed_table_lookup_instead_of_raising(network_recorded):
    """표 조회 실패도 False + WARN 이다 — 재부착 전체를 멈추지 않는다 (#889 qa).

    네트워크 행이 이미 있으면 네트워크 조회는 지나고 서버마다의 조회가 실패한다.
    """
    docker = FakeDockerClient()
    prehash_sidecar(docker, DEPLOYMENT)
    store = FlakyNames(fail_lookup=True, ok_lookups=int(network_recorded))
    if network_recorded:
        InMemoryNames.ensure_name(
            store, NameRow("net", DEPLOYMENT, "researcher", NameKind.NETWORK, "")
        )
    sidecars = McpSidecars(docker, names=ContainerNames(store))

    with structlog.testing.capture_logs() as logs:
        adopted = await sidecars.adopt(with_servers(SEARCH), deployment=DEPLOYMENT)

    assert adopted is False
    assert [e["error_code"] for e in logs if e["event"].startswith("former mcp sidecar")] == [
        ErrorCode.INTERNAL_001
    ]


async def test_adopt_never_leaves_a_sidecar_row_without_its_network_row():
    """네트워크 기록이 실패하면 사이드카 행도 남지 않고, 다음 재부착이 둘 다 넘겨받는다."""
    docker = FakeDockerClient()
    prehash_sidecar(docker, DEPLOYMENT)
    store = FlakyNames(fail_kind=NameKind.NETWORK)
    sidecars = McpSidecars(docker, names=ContainerNames(store))

    assert await sidecars.adopt(with_servers(SEARCH), deployment=DEPLOYMENT) is False
    assert store.names_of(DEPLOYMENT) == []

    store.fail_kind = None
    assert await sidecars.adopt(with_servers(SEARCH), deployment=DEPLOYMENT) is True
    assert sidecars.names.sidecars(DEPLOYMENT, "researcher") == {
        "search": f"aaestro-{DEPLOYMENT}-researcher--mcp-search"
    }
    assert sidecars.names.find(NameKind.NETWORK, DEPLOYMENT, "researcher") == (
        f"aaestro-{DEPLOYMENT}-researcher--mcp"
    )


@pytest.mark.parametrize(
    ("old_network", "old_sidecar"),
    [
        (f"aaestro-{DEPLOYMENT}-researcher--mcp", f"aaestro-{DEPLOYMENT}-researcher--mcp-search"),
        ("aaestro-researcher--mcp", "aaestro-researcher--mcp-search"),
    ],
)
async def test_adopt_keeps_the_agents_former_network_when_the_sidecar_is_gone(
    old_network, old_sidecar
):
    """옛 사이드카가 사라져도 이 배포의 에이전트가 붙은 옛 네트워크에 옛 이름으로 되살아난다.

    프록시 없는 옛 에이전트는 사이드카 주소를 그 체계의 옛 이름으로 계산한다 (PR #920 리뷰).
    """
    docker = FakeDockerClient(attached=("aaestro-internal", old_network))
    sidecars = McpSidecars(docker)

    assert await sidecars.adopt(
        with_servers(SEARCH), deployment=DEPLOYMENT, agent_containers=["agent-0"]
    )
    await sidecars.start(with_servers(SEARCH), {}, deployment=DEPLOYMENT, reuse=True)

    assert docker.created[-1]["network"] == old_network
    assert docker.created[-1]["name"] == old_sidecar


async def test_adopt_refuses_when_a_former_name_is_held_by_a_container_it_does_not_own():
    """옛 이름 체계가 확인됐는데 그 이름을 남의 컨테이너가 쥐면 이름을 가져오지 않고 False 다 —
    해시 이름으로 세우면 옛 에이전트가 닿지 못한 채 READY 로 남는다 (PR #920 리뷰)."""
    docker = FakeDockerClient(attached=("aaestro-researcher--mcp",))
    docker.create(name="aaestro-researcher--mcp-search", labels={"aaestro.agent": "someone-else"})
    sidecars = McpSidecars(docker)

    with structlog.testing.capture_logs() as logs:
        adopted = await sidecars.adopt(
            with_servers(SEARCH), deployment=DEPLOYMENT, agent_containers=["agent-0"]
        )

    assert adopted is False
    assert sidecars.names.find(NameKind.SIDECAR, DEPLOYMENT, "researcher", "search") is None
    assert "former mcp sidecar name held by another container; deployment not adopted" in [
        e["event"] for e in logs
    ]


async def test_adopt_on_the_476_network_does_not_take_a_pre_476_sidecar_instead():
    """에이전트가 #476 네트워크에 있으면 #476 이름만 넘겨받는다 — 그 이름을 남의 컨테이너가 쥐면
    이 배포의 pre-#476 사이드카가 있어도 그것을 적지 않고 False 다 (PR #920 리뷰)."""
    docker = FakeDockerClient(attached=(f"aaestro-{DEPLOYMENT}-researcher--mcp",))
    docker.create(
        name=f"aaestro-{DEPLOYMENT}-researcher--mcp-search", labels={"aaestro.agent": "other"}
    )
    labels = {"aaestro.agent": "researcher", "aaestro.role": "mcp-sidecar",
              "aaestro.mcp_sidecar": "search", "aaestro.deployment": DEPLOYMENT}  # fmt: skip
    docker.create(name="aaestro-researcher--mcp-search", labels=labels)
    sidecars = McpSidecars(docker)

    adopted = await sidecars.adopt(
        with_servers(SEARCH), deployment=DEPLOYMENT, agent_containers=["agent-0"]
    )

    assert adopted is False
    assert sidecars.names.find(NameKind.SIDECAR, DEPLOYMENT, "researcher", "search") is None


async def test_adopt_on_the_pre_476_network_does_not_take_a_476_sidecar_instead():
    """반대 방향 — pre-#476 네트워크의 에이전트에는 이 배포의 #476 사이드카를 적지 않고 False 다."""
    docker = FakeDockerClient(attached=("aaestro-researcher--mcp",))
    prehash_sidecar(docker, owner=DEPLOYMENT)
    docker.create(name="aaestro-researcher--mcp-search", labels={"aaestro.agent": "other"})
    sidecars = McpSidecars(docker)

    adopted = await sidecars.adopt(
        with_servers(SEARCH), deployment=DEPLOYMENT, agent_containers=["agent-0"]
    )

    assert adopted is False
    assert sidecars.names.find(NameKind.SIDECAR, DEPLOYMENT, "researcher", "search") is None


async def test_adopt_without_agent_containers_leaves_the_network_to_be_hashed():
    docker = FakeDockerClient(attached=(f"aaestro-{DEPLOYMENT}-researcher--mcp",))
    sidecars = McpSidecars(docker)

    await sidecars.adopt(with_servers(SEARCH), deployment=DEPLOYMENT)

    assert sidecars.names.find(NameKind.NETWORK, DEPLOYMENT, "researcher") is None


class LoopGuardedNames(InMemoryNames):
    """이름 표가 이벤트 루프 스레드에서 불린 곳을 모은다 (#996) — 기록은 SQLite 저장소의 호출이다.

    던지지 않고 모은다 — 해체 (`stop`) 는 이름 표 오류를 삼키고 남은 것으로 세므로 던지면 놓친다.
    """

    def __init__(self) -> None:
        super().__init__()
        self.loop_thread = threading.get_ident()
        self.on_loop: list[str] = []

    def _check(self, call: str) -> None:
        if threading.get_ident() == self.loop_thread:
            self.on_loop.append(call)

    def ensure_name(self, row: NameRow) -> str:
        self._check("ensure_name")
        return super().ensure_name(row)

    def names_of(self, deployment_id: str):
        self._check("names_of")
        return super().names_of(deployment_id)

    def name_owner(self, name: str):
        self._check("name_owner")
        return super().name_owner(name)

    def drop_names(self, deployment_id: str) -> None:
        self._check("drop_names")
        super().drop_names(deployment_id)


async def test_start_adopt_and_stop_use_the_name_table_off_the_event_loop():
    docker = FakeDockerClient()
    prehash_sidecar(docker, DEPLOYMENT)
    legacy_sidecar(docker, owner=DEPLOYMENT)
    names = LoopGuardedNames()
    sidecars = McpSidecars(docker, names=ContainerNames(names))

    assert await sidecars.adopt(with_servers(SEARCH), deployment=DEPLOYMENT)
    await sidecars.start(with_servers(SEARCH), {}, deployment=DEPLOYMENT, reuse=True)
    await sidecars.start(with_servers(SEARCH), {}, deployment="dep-2")
    await sidecars.stop("researcher", deployment=DEPLOYMENT)
    await sidecars.stop("researcher", deployment="dep-2")

    assert names.on_loop == []
    # 대역이 헛돌지 않았다 — 표에 이름이 적혔다 (스레드 검사를 거치지 않고 읽는다)
    assert InMemoryNames.names_of(names, "dep-2")


async def test_a_sidecar_start_canceled_while_naming_waits_for_the_name_write():
    """이름 표 쓰기가 도는 사이 끊겨도 쓰기가 끝난 뒤에 끊긴다 (#996) — 해체의 drop_names 가
    늦은 쓰기보다 먼저 와 끝난 배포의 이름 행이 되살아나지 않게."""

    class HeldNames(InMemoryNames):
        def __init__(self) -> None:
            super().__init__()
            self.entered, self.release = threading.Event(), threading.Event()

        def ensure_name(self, row: NameRow) -> str:
            self.entered.set()
            self.release.wait(30)
            return super().ensure_name(row)

    names = HeldNames()
    sidecars = McpSidecars(FakeDockerClient(), names=ContainerNames(names))
    starting = asyncio.create_task(sidecars.start(with_servers(SEARCH), {}, deployment=DEPLOYMENT))
    await until(names.entered.is_set)

    try:
        starting.cancel()
        await spin(5)
        assert not starting.done(), "이름 쓰기가 끝나기 전에 취소가 올라왔다"
    finally:
        names.release.set()  # 단언이 실패해도 막힌 worker 를 30초 붙잡지 않는다
    with pytest.raises(asyncio.CancelledError):
        await starting
