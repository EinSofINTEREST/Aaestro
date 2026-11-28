"""Unit tests for MCP sidecar lifecycle (#304)."""

from __future__ import annotations

import threading

import pytest

from aaestro.core.errors import AaestroError, ErrorCode
from aaestro.runtime.docker.errors import ImageMissingError, NetworkIsolationError
from aaestro.runtime.sidecars import (
    McpSidecars,
    ProxyAttachment,
    sidecar_env,
    sidecar_network,
)
from tests.fixtures.builders import make_manifest
from tests.fixtures.fake_docker import FakeDockerClient

PROXY = ProxyAttachment(container="aaestro-egress-1", alias="aaestro-egress")
DEPLOYMENT = "dep-1"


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

    network = "aaestro-researcher--mcp"
    assert sidecar_network("researcher") == network
    assert (network, True) in zip(docker.networks, docker.internal_requests, strict=True)
    browser, search = docker.created
    assert browser["name"] == "aaestro-researcher--mcp-browser"
    assert search["name"] == "aaestro-researcher--mcp-search"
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

    assert docker.connected == [("aaestro-researcher--mcp", PROXY.container, (PROXY.alias,))]
    assert sidecars.agent_networks(manifest) == ()


async def test_without_the_proxy_the_agent_joins_its_own_sidecar_network():
    docker = FakeDockerClient()
    sidecars = McpSidecars(docker)
    manifest = with_servers(SEARCH)

    await sidecars.start(manifest, {}, deployment=DEPLOYMENT)

    assert docker.connected == []
    assert sidecars.agent_networks(manifest) == ("aaestro-researcher--mcp",)


async def test_an_agent_without_sidecars_touches_nothing():
    docker = FakeDockerClient()
    sidecars = McpSidecars(docker, proxy=PROXY)
    manifest = with_servers(
        {"name": "corp", "transport": "streamable-http", "url": "https://mcp.example.com/mcp"}
    )

    await sidecars.start(manifest, AGENT_ENV, deployment=DEPLOYMENT)

    assert docker.created == [] and docker.networks == [] and docker.connected == []
    assert sidecars.agent_networks(manifest) == ()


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
    assert docker.disconnected == [("aaestro-researcher--mcp", PROXY.container)]
    assert docker.removed_networks == ["aaestro-researcher--mcp"]


async def test_stop_keeps_cleaning_when_a_step_fails():
    class Flaky(FakeDockerClient):
        def disconnect(self, network, container):
            raise RuntimeError("daemon hiccup")

    docker = Flaky()
    sidecars = McpSidecars(docker, proxy=PROXY)
    await sidecars.start(with_servers(SEARCH), {}, deployment=DEPLOYMENT)

    await sidecars.stop("researcher", deployment=DEPLOYMENT)

    assert docker.removed and docker.removed_networks == ["aaestro-researcher--mcp"]


async def test_a_deploy_replaces_a_leftover_sidecar_but_reattach_reuses_a_sound_one():
    docker = FakeDockerClient()
    sidecars = McpSidecars(docker)
    manifest = with_servers(SEARCH)
    await sidecars.start(manifest, {}, deployment=DEPLOYMENT)
    first = docker.find("aaestro-researcher--mcp-search")

    await sidecars.start(manifest, {}, deployment=DEPLOYMENT, reuse=True)
    assert docker.find("aaestro-researcher--mcp-search") == first

    await sidecars.start(manifest, {}, deployment=DEPLOYMENT)
    assert first in docker.removed
    assert docker.find("aaestro-researcher--mcp-search") not in (None, first)


async def test_reattach_replaces_a_sidecar_that_is_not_running():
    docker = FakeDockerClient(state={"Running": False, "ExitCode": 1})
    sidecars = McpSidecars(docker)
    manifest = with_servers(SEARCH)
    await sidecars.start(manifest, {}, deployment=DEPLOYMENT)
    first = docker.find("aaestro-researcher--mcp-search")

    await sidecars.start(manifest, {}, deployment=DEPLOYMENT, reuse=True)

    assert first in docker.removed


async def test_reattach_replaces_a_sidecar_attached_to_another_network():
    docker = FakeDockerClient(attached=("aaestro-researcher--mcp", "bridge"))
    sidecars = McpSidecars(docker)
    manifest = with_servers(SEARCH)
    await sidecars.start(manifest, {}, deployment=DEPLOYMENT)
    first = docker.find("aaestro-researcher--mcp-search")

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
    first = docker.find("aaestro-researcher--mcp-search")
    docker.hardening_by_id[first] = hardening

    await sidecars.start(manifest, {}, deployment=DEPLOYMENT, reuse=True)

    assert first in docker.removed


async def test_reattach_replaces_a_sidecar_that_runs_without_init():
    """init 만 빠진 사이드카 — 나머지 경화가 정상이어도 PID 1 이 SIGTERM 을 무시한다 (#570)."""
    docker = FakeDockerClient()
    sidecars = McpSidecars(docker)
    manifest = with_servers(SEARCH)
    await sidecars.start(manifest, {}, deployment=DEPLOYMENT)
    first = docker.find("aaestro-researcher--mcp-search")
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
    first = docker.find("aaestro-researcher--mcp-search")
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
        network_error=NetworkIsolationError("aaestro-researcher--mcp", expected=True, actual=False)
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
    first = docker.find("aaestro-researcher--mcp-search")
    assert docker.created[0]["runtime"] == "runsc"

    await sidecars.start(manifest, {}, deployment=DEPLOYMENT, reuse=True)
    assert first not in docker.removed

    docker.hardening_by_id[first] = {**docker.hardening_of(first), "Runtime": "runc"}
    await sidecars.start(manifest, {}, deployment=DEPLOYMENT, reuse=True)
    assert first in docker.removed


# --- 다른 배포의 사이드카 (#794) ------------------------------------------------


def foreign_sidecar(docker: FakeDockerClient, owner: str | None = "dep-other") -> str:
    """같은 이름의 사이드카를 다른 배포 (``owner``, None 이면 라벨 없는 옛 것) 가 띄워 둔다."""
    labels = {"aaestro.agent": "researcher", "aaestro.role": "mcp-sidecar"}
    if owner is not None:
        labels["aaestro.deployment"] = owner
    return docker.create(name="aaestro-researcher--mcp-search", labels=labels)


async def test_start_labels_the_sidecar_with_its_deployment():
    docker = FakeDockerClient()

    await McpSidecars(docker).start(with_servers(SEARCH), {}, deployment=DEPLOYMENT)

    assert docker.created[-1]["labels"]["aaestro.deployment"] == DEPLOYMENT


@pytest.mark.parametrize("reuse", [False, True])
async def test_start_refuses_a_sidecar_another_deployment_holds(reuse):
    docker = FakeDockerClient()
    theirs = foreign_sidecar(docker)

    with pytest.raises(AaestroError) as info:
        await McpSidecars(docker).start(
            with_servers(SEARCH), {}, deployment=DEPLOYMENT, reuse=reuse
        )

    assert info.value.code == ErrorCode.RT_010
    assert info.value.details["deployments"] == ["dep-other"]
    assert theirs not in docker.removed
    assert len(docker.created) == 1  # 새로 세우지도 않았다


async def test_start_refuses_a_sidecar_whose_labels_cannot_be_read():
    class Unreadable(FakeDockerClient):
        def labels_of(self, container_id):
            raise RuntimeError("daemon hiccup")

    docker = Unreadable()
    theirs = foreign_sidecar(docker)

    with pytest.raises(AaestroError) as info:
        await McpSidecars(docker).start(with_servers(SEARCH), {}, deployment=DEPLOYMENT)

    assert info.value.code == ErrorCode.RT_001
    assert info.value.retryable
    assert theirs not in docker.removed


async def test_start_replaces_a_leftover_sidecar_without_a_deployment_label():
    """라벨 도입 전에 뜬 사이드카는 이전처럼 갈아 끼운다 — 에이전트 컨테이너와 같은 규칙 (#676)."""
    docker = FakeDockerClient()
    old = foreign_sidecar(docker, owner=None)

    await McpSidecars(docker).start(with_servers(SEARCH), {}, deployment=DEPLOYMENT)

    assert old in docker.removed
    assert docker.created[-1]["labels"]["aaestro.deployment"] == DEPLOYMENT


async def test_stop_spares_another_deployments_sidecar_and_its_network():
    docker = FakeDockerClient()
    sidecars = McpSidecars(docker, proxy=PROXY)
    manifest = with_servers(BROWSER, env_allowlist=["BROWSER_KEY"])
    await sidecars.start(manifest, AGENT_ENV, deployment=DEPLOYMENT)
    mine = sidecar_ids(docker)
    theirs = foreign_sidecar(docker)

    await sidecars.stop("researcher", deployment=DEPLOYMENT)

    assert mine and set(mine) <= set(docker.removed)
    assert theirs not in docker.removed
    # 그 배포가 아직 쓰는 네트워크 · 프록시 연결도 그대로다
    assert docker.disconnected == []
    assert docker.removed_networks == []


async def test_a_sidecar_of_a_deployment_that_no_longer_holds_its_name_is_replaced_and_cleaned():
    """주인 배포가 끝났으면 (`holds` 가 거짓) 잔재다 — 기동은 갈아 끼우고, 정지는 네트워크까지
    치운다."""
    docker = FakeDockerClient()
    sidecars = McpSidecars(docker, proxy=PROXY, holds=lambda deployment: False)
    dead = foreign_sidecar(docker)

    await sidecars.start(with_servers(SEARCH), {}, deployment=DEPLOYMENT)
    assert dead in docker.removed

    stale = foreign_sidecar(docker)
    await sidecars.stop("researcher", deployment=DEPLOYMENT)
    assert stale in docker.removed
    assert docker.removed_networks == ["aaestro-researcher--mcp"]


async def test_a_sidecar_whose_owner_lookup_fails_is_kept():
    def broken(deployment):
        raise RuntimeError("store down")

    docker = FakeDockerClient()
    theirs = foreign_sidecar(docker)

    with pytest.raises(AaestroError) as info:
        await McpSidecars(docker, holds=broken).start(
            with_servers(SEARCH), {}, deployment=DEPLOYMENT
        )
    await McpSidecars(docker, holds=broken).stop("researcher", deployment=DEPLOYMENT)

    assert info.value.code == ErrorCode.RT_001 and info.value.retryable
    assert theirs not in docker.removed
    assert docker.removed_networks == []


async def test_stop_leaves_the_network_when_the_sidecars_cannot_be_listed():
    """남은 사이드카를 모르면 그것이 다른 배포의 것일 수 있다 — 네트워크 · 프록시 연결을 남긴다."""

    class Unlisted(FakeDockerClient):
        def labeled(self, labels):
            raise RuntimeError("daemon hiccup")

    docker = Unlisted()
    sidecars = McpSidecars(docker, proxy=PROXY)
    await sidecars.start(with_servers(SEARCH), {}, deployment=DEPLOYMENT)

    await sidecars.stop("researcher", deployment=DEPLOYMENT)

    assert docker.disconnected == []
    assert docker.removed_networks == []


@pytest.mark.parametrize(
    ("held", "cleaned"), [(True, False), (False, True), (RuntimeError("store down"), False)]
)
async def test_stop_leaves_the_network_while_another_deployment_holds_the_name(held, cleaned):
    """대체 배포가 같은 이름의 네트워크를 이미 세웠을 수 있다 — 다른 배포가 이름을 쥐거나 확인하지
    못하면 지우지 않는다 (#794)."""
    asked = []

    def name_held_by_other(agent, deployment):
        asked.append((agent, deployment))
        if isinstance(held, Exception):
            raise held
        return held

    docker = FakeDockerClient()
    sidecars = McpSidecars(docker, proxy=PROXY, name_held_by_other=name_held_by_other)
    await sidecars.start(with_servers(SEARCH), {}, deployment=DEPLOYMENT)

    await sidecars.stop("researcher", deployment=DEPLOYMENT)

    assert asked == [("researcher", DEPLOYMENT)]
    assert docker.removed  # 자기 사이드카는 어느 쪽이든 지운다
    assert docker.removed_networks == (["aaestro-researcher--mcp"] if cleaned else [])
    assert bool(docker.disconnected) == cleaned


async def test_the_owner_lookup_runs_off_the_event_loop():
    """`holds` 는 동기 저장소 호출이다 — 이벤트 루프 스레드에서 부르지 않는다."""
    loop_thread = threading.current_thread()
    seen = []

    def holds(deployment):
        seen.append(threading.current_thread())
        return True

    docker = FakeDockerClient()
    foreign_sidecar(docker)

    await McpSidecars(docker, holds=holds).stop("researcher", deployment=DEPLOYMENT)

    assert seen and all(thread is not loop_thread for thread in seen)


@pytest.mark.parametrize("removable", [True, False])
async def test_stop_reattaches_the_proxy_when_the_network_cannot_be_removed(removable):
    """뗀 뒤 네트워크를 지우지 못하면 그 사이 대체 배포의 사이드카가 붙었을 수 있다 — 프록시를 같은
    별칭으로 다시 붙여 그 배포의 도구 호출이 닿게 둔다 (#794). 지웠으면 다시 붙이지 않는다."""

    class Busy(FakeDockerClient):
        def remove_network(self, name):
            if not removable:
                raise RuntimeError("network has active endpoints")
            super().remove_network(name)

    docker = Busy()
    sidecars = McpSidecars(docker, proxy=PROXY)
    await sidecars.start(with_servers(SEARCH), {}, deployment=DEPLOYMENT)
    attached = list(docker.connected)

    await sidecars.stop("researcher", deployment=DEPLOYMENT)

    reattached = docker.connected[len(attached) :]
    assert docker.disconnected == [("aaestro-researcher--mcp", PROXY.container)]
    expected = [] if removable else [("aaestro-researcher--mcp", PROXY.container, (PROXY.alias,))]
    assert reattached == expected


async def test_the_name_holder_lookup_runs_off_the_event_loop():
    """`name_held_by_other` 도 동기 저장소 호출이다 — 이벤트 루프 스레드에서 부르지 않는다."""
    loop_thread = threading.current_thread()
    seen = []

    def name_held_by_other(agent, deployment):
        seen.append(threading.current_thread())
        return False

    docker = FakeDockerClient()
    sidecars = McpSidecars(docker, name_held_by_other=name_held_by_other)
    await sidecars.start(with_servers(SEARCH), {}, deployment=DEPLOYMENT)

    await sidecars.stop("researcher", deployment=DEPLOYMENT)

    assert seen and all(thread is not loop_thread for thread in seen)
