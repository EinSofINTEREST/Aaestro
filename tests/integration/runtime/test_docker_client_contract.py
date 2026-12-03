"""Every DockerClient implementation must behave the same.

프로덕션 구현(`SdkDockerClient`)과 테스트 참조 구현(`CliDockerClient`)이 갈리면
E2E 는 통과하고 실제 배포는 다르게 동작한다 (#243). 같은 계약 테스트를 둘 다 통과한다.
"""

from __future__ import annotations

import dataclasses
import json
import os
import time
import uuid
from typing import Any

import pytest

from aaestro.runtime.docker.client import SdkDockerClient
from aaestro.runtime.docker.engine import DockerClient
from aaestro.runtime.docker.errors import ImageMissingError
from tests.integration.runtime.test_docker_lifecycle import (
    CliDockerClient,
    docker,
    requires_docker,
)

pytestmark = [pytest.mark.integration, requires_docker]
# 동시 실행 (CI 두 잡 · 로컬 두 프로세스) 이 서로의 리소스를 지우지 않도록 실행마다 다른 접미사
RUN = f"{os.getpid()}-{uuid.uuid4().hex[:6]}"
NETWORK = f"aaestro-contract-net-{RUN}"


def echo_spec(**kwargs: Any):
    """lifecycle 의 echo 스펙에 실행별 접미사를 붙인다 — 동시 실행과 이름이 겹치지 않게."""
    from tests.integration.runtime.test_docker_lifecycle import echo_spec as base

    spec = base(**kwargs)
    return dataclasses.replace(spec, name=f"{spec.name}-{RUN}")


@pytest.fixture(scope="module", autouse=True)
def _drop_shared_network():
    """이 실행이 만든 네트워크만 지운다 — 접미사가 다른 동시 실행의 것은 건드리지 않는다."""
    yield
    docker("network", "rm", NETWORK, check=False)


def spec_kwargs(image: str, name: str) -> dict[str, Any]:
    return {
        "name": name,
        "image": image,
        "environment": {"AAESTRO_AGENT_TOKEN": "contract"},
        "network": NETWORK,
        "ports": {"8080/tcp": ("127.0.0.1", None)},
        "nano_cpus": 500_000_000,
        "mem_limit": 268_435_456,
        "pids_limit": 256,
        "user": "1000:1000",
        "read_only": True,
        "cap_drop": ["ALL"],
        "security_opt": ["no-new-privileges:true"],  # 에이전트 기본 스펙의 HARDENED_SECURITY_OPT
        "init": True,  # 에이전트 기본 스펙의 HARDENED_INIT (#570)
        "tmpfs": {"/tmp": "size=64m", "/workspace": "size=64m"},  # noqa: S108 — 컨테이너 안 경로다
        "volumes": {},
        "labels": {"aaestro.contract": RUN},
        "network_mode": None,
        "publish_all_ports": False,
    }


@pytest.fixture(params=[CliDockerClient, SdkDockerClient], ids=["cli", "sdk"])
def client(request) -> DockerClient:
    return request.param()


@pytest.fixture
def container(client: DockerClient, echo_image: str):
    """만들고 반드시 지운다 — 유령 컨테이너는 05 Consistency 3 위반이다."""
    client.ensure_image(echo_image)
    client.ensure_network(NETWORK)
    name = f"contract-{type(client).__name__.lower()}-{RUN}"
    docker("rm", "-f", name, check=False)
    container_id = client.create(**spec_kwargs(echo_image, name))
    try:
        yield container_id
    finally:
        client.remove(container_id)


def test_the_protocol_is_satisfied(client):
    assert isinstance(client, DockerClient)


def test_a_missing_image_is_an_error_not_a_silent_pass(client):
    # 레지스트리의 404 만 "없다" 다 — 엔진이 이것만 재시도 불가 RT_004 로 옮긴다 (#520)
    with pytest.raises(ImageMissingError):
        client.ensure_image("aaestro/does-not-exist:0.0.0")


def test_create_start_inspect_port_stop_round_trip(client, container):
    client.start(container)

    state = client.inspect(container)
    assert state["Running"] is True
    assert client.port_of(container, 8080) > 0

    client.stop(container, timeout_s=5)

    assert client.inspect(container)["Running"] is False


def test_the_security_settings_reach_the_container(client, container):
    """02 Docker Isolation — 표기가 아니라 컨테이너에 걸린 값을 본다."""
    raw = docker(
        "inspect",
        "--format",
        " ".join(
            f"{{{{.HostConfig.{field}}}}}"
            for field in ("ReadonlyRootfs", "PidsLimit", "NanoCpus", "Memory", "CapDrop", "Init")
        ),
        container,
    )

    assert raw.split() == ["true", "256", "500000000", "268435456", "[ALL]", "true"]


def test_find_resolves_a_name_to_the_live_id_only(client, container):
    """재부착은 이름으로 찾는다 — 재시작마다 id 가 바뀌기 때문이다."""
    container_id = container
    name = f"contract-{type(client).__name__.lower()}-{RUN}"
    assert client.find(name) == container_id
    assert client.find("aaestro-no-such-container") is None
    client.remove(container_id)
    assert client.find(name) is None


def test_remove_is_idempotent(client, container):
    client.remove(container)

    client.remove(container)  # 두 번째도 조용히 성공해야 정리 경로가 안전하다


INTERNAL = f"aaestro-contract-internal-{RUN}"


def test_network_isolation_is_created_and_a_mismatch_is_refused(client):
    """두 구현이 같아야 통합 테스트가 격리 불일치를 실제로 검증한다 (#280)."""
    from aaestro.runtime.docker.errors import NetworkIsolationError

    docker("network", "rm", INTERNAL, check=False)
    try:
        client.ensure_network(INTERNAL, internal=True)
        assert docker("network", "inspect", "-f", "{{.Internal}}", INTERNAL) == "true"
        client.ensure_network(INTERNAL, internal=True)  # 같은 격리면 그대로 쓴다
        with pytest.raises(NetworkIsolationError):
            client.ensure_network(INTERNAL, internal=False)
        client.ensure_network(NETWORK)
        with pytest.raises(NetworkIsolationError):
            client.ensure_network(NETWORK, internal=True)
    finally:
        docker("network", "rm", INTERNAL, check=False)


def test_networks_and_address_are_read_from_the_container(client, container):
    client.start(container)

    assert client.networks_of(container) == (NETWORK,)
    assert client.address_of(container, NETWORK).count(".") == 3
    with pytest.raises(LookupError):
        client.address_of(container, "aaestro-not-attached")


SIDE = f"aaestro-contract-side-{RUN}"
DEPLOYMENT = f"dep-contract-{RUN}"


def test_a_container_joins_and_leaves_a_second_network_idempotently(client, container):
    """사이드카 네트워크 (#304) — 프록시를 붙였다 떼고, 네트워크를 지운다. 두 번 해도 조용하다."""
    docker("network", "rm", SIDE, check=False)
    try:
        client.ensure_network(SIDE, internal=True)
        client.connect(SIDE, container, aliases=("contract-alias",))
        client.connect(SIDE, container, aliases=("contract-alias",))
        assert set(client.networks_of(container)) == {NETWORK, SIDE}
        aliases = docker(
            "inspect", "-f", f'{{{{json (index .NetworkSettings.Networks "{SIDE}").Aliases}}}}',
            container,
        )  # fmt: skip
        assert "contract-alias" in aliases

        client.disconnect(SIDE, container)
        client.disconnect(SIDE, container)
        assert client.networks_of(container) == (NETWORK,)
        client.remove_network(SIDE)
        client.remove_network(SIDE)
        assert not docker("network", "inspect", "-f", "{{.Id}}", SIDE, check=False)
    finally:
        docker("network", "rm", SIDE, check=False)


def test_labeled_finds_stopped_containers_and_nothing_else(client, container):
    assert container in client.labeled({"aaestro.contract": RUN})
    assert client.labeled({"aaestro.contract": RUN, "aaestro.nothing": "x"}) == ()
    client.remove(container)
    assert container not in client.labeled({"aaestro.contract": RUN})


def test_sidecar_hardening_reaches_the_container(client, echo_image):
    name = f"contract-hardened-{type(client).__name__.lower()}-{RUN}"
    docker("rm", "-f", name, check=False)
    kwargs = {
        **spec_kwargs(echo_image, name),
        "security_opt": ["no-new-privileges:true"],
        "restart_policy": {"Name": "on-failure", "MaximumRetryCount": 5},
    }
    client.ensure_network(NETWORK)
    container_id = client.create(**kwargs)
    try:
        raw = docker(
            "inspect", "-f",
            "{{json .HostConfig.SecurityOpt}} {{.HostConfig.RestartPolicy.Name}} "
            "{{.HostConfig.RestartPolicy.MaximumRetryCount}}",
            container_id,
        )  # fmt: skip
        assert raw.split() == ['["no-new-privileges:true"]', "on-failure", "5"]
    finally:
        client.remove(container_id)


def test_hardening_is_read_under_the_inspect_field_names(client, container):
    """재부착 대조가 읽는 필드 이름이 `docker inspect` 와 맞는지 — 틀리면 전부 LOST (#483)."""
    found = client.hardening_of(container)

    assert found["CapDrop"] == ["ALL"]
    assert found["ReadonlyRootfs"] is True
    assert found["User"] == "1000:1000"
    assert found["SecurityOpt"] == ["no-new-privileges:true"]
    assert found["PidsLimit"] == 256  # 재부착 대조가 기대하는 DEFAULT_PID_LIMIT
    # systempaths=unconfined 는 SecurityOpt 가 아니라 이 둘을 비운다 — 기본은 비어 있지 않다
    assert found["MaskedPaths"]
    assert found["ReadonlyPaths"]
    assert not found["Privileged"]
    assert not found["CapAdd"]
    # 플래그 없이 만든 컨테이너의 실측값 — 이름이 틀리면 None 이 되어 대조가 조용히 통과한다
    assert found["CgroupnsMode"] == "private"
    assert found["UTSMode"] == ""
    # 마운트 대조가 읽는 모양 (#488) — `--tmpfs` 는 `Mounts` 가 아니라 `Tmpfs` 에 있다
    assert found["Mounts"] == []
    assert set(found["Tmpfs"]) == {"/tmp", "/workspace"}  # noqa: S108 — 컨테이너 안 경로다
    # 이미지 VOLUME 은 컨테이너가 아니라 그 이미지에서 읽는다 — base 이미지의 VOLUME
    assert client.image_volumes(found["Image"]) == {"/tmp", "/workspace"}  # noqa: S108


async def test_a_container_built_from_the_spec_passes_the_engine_check(client, echo_image):
    """기동 스펙(`build_container_spec`)이 만든 컨테이너를 대조가 거절하지 않는다 (#483).

    손으로 쓴 kwargs 가 아니라 실제 스펙이어야 스펙과 대조의 어긋남(표기 · 빈 값)이 드러난다.
    """
    from aaestro.runtime.docker.engine import DockerEngine

    client.ensure_image(echo_image)
    client.ensure_network(NETWORK)
    spec = echo_spec(image=echo_image, network=NETWORK)
    docker("rm", "-f", spec.name, check=False)
    container_id = client.create(**spec.to_docker_kwargs())
    try:
        await DockerEngine(client=client, network=NETWORK).verify_isolation(
            "echo", echo_image, container_id, spec.hardening_kwargs()
        )
    finally:
        client.remove(container_id)


async def test_engine_start_passes_its_own_hardening_check(client, echo_image, tmp_path):
    """기동 직후 대조 (#501) 가 정상 스펙의 실 컨테이너를 거절하지 않는다 — 선언 마운트 포함.

    거절하면 모든 기동이 실패한다. 손으로 쓴 kwargs 가 아니라 실제 스펙으로 `engine.start` 를 돈다.
    """
    from aaestro.runtime.docker.engine import DockerEngine

    client.ensure_image(echo_image)
    declaration = tmp_path / "declaration"
    declaration.mkdir()
    spec = echo_spec(
        image=echo_image,
        network=NETWORK,
        mounts=[{"name": str(declaration), "mount_path": "/opt/declared", "read_only": True}],
    )
    docker("rm", "-f", "-v", spec.name, check=False)
    engine = DockerEngine(client=client, network=NETWORK)
    handle = await engine.start(spec)
    try:
        assert client.inspect(handle.container_id)["Running"] is True
    finally:
        docker("rm", "-f", "-v", handle.container_id, check=False)


async def test_sidecar_start_passes_its_own_hardening_check(client, echo_image):
    """사이드카 기동 직후 대조 (#501) 가 `sidecar_kwargs` 의 실 컨테이너를 거절하지 않는다.

    에이전트 쪽 테스트의 짝이다. 이미지는 그 내용과 무관해 기존 통합 테스트의 echo 이미지를 쓴다 —
    base 이미지의 `VOLUME` 이 만든 익명 볼륨까지 실제로 거친다.
    """
    from aaestro.core.manifest import sidecar_host
    from aaestro.runtime.sidecars import McpSidecars
    from tests.fixtures.builders import make_manifest

    agent = f"contract-sidecar-{type(client).__name__.lower()}-{RUN}"
    manifest = make_manifest(
        metadata={"name": agent, "version": "0.1.0"},
        spec={"mcp": {"servers": [{"name": "search", "transport": "streamable-http",
                                    "sidecar": {"image": echo_image}}]}},
    )  # fmt: skip
    client.ensure_image(echo_image)
    sidecars = McpSidecars(client)
    name = sidecar_host(DEPLOYMENT, agent, "search")
    docker("rm", "-f", "-v", name, check=False)
    try:
        await sidecars.start(manifest, {}, deployment=DEPLOYMENT)
        container_id = client.find(name)
        assert container_id is not None
        assert client.inspect(container_id)["Running"] is True
    finally:
        await sidecars.stop(agent, deployment=DEPLOYMENT)
        docker("rm", "-f", "-v", name, check=False)


def networks_of_container(name: str) -> set[str]:
    """컨테이너가 붙은 네트워크 이름 — 멈춘 컨테이너도 읽는다 (echo 이미지는 오래 살지 않는다)."""
    out = docker("inspect", "-f", "{{json .NetworkSettings.Networks}}", name)
    return set(json.loads(out))


async def test_two_deployments_of_an_agent_run_their_own_sidecars(client, echo_image):
    """같은 에이전트의 두 배포 (#476) — 사이드카가 따로 서고, 한쪽을 지워도 다른 쪽이 남는다.

    각 사이드카는 자기 배포의 네트워크에만 붙는다.
    """
    from aaestro.core.manifest import sidecar_host
    from aaestro.runtime.sidecars import McpSidecars, sidecar_network
    from tests.fixtures.builders import make_manifest

    # 이름은 DNS 레이블 (63자) 안에 들어야 한다 — 실제 배포 id (`dep-` + 12 hex) 와 같은 길이로 둔다
    tag = uuid.uuid4().hex[:6]
    agent = f"pair-{tag}"
    dep_a, dep_b = f"dep-{tag}aaaaaa", f"dep-{tag}bbbbbb"
    manifest = make_manifest(
        metadata={"name": agent, "version": "0.1.0"},
        spec={"mcp": {"servers": [{"name": "search", "transport": "streamable-http",
                                    "sidecar": {"image": echo_image}}]}},
    )  # fmt: skip
    client.ensure_image(echo_image)
    sidecars = McpSidecars(client)
    host_a, host_b = sidecar_host(dep_a, agent, "search"), sidecar_host(dep_b, agent, "search")
    cleanup = (host_a, host_b)
    try:
        await sidecars.start(manifest, {}, deployment=dep_a)
        await sidecars.start(manifest, {}, deployment=dep_b)
        for host in cleanup:
            found = client.find(host)
            assert found is not None and client.inspect(found)["Running"] is True

        net_a, net_b = sidecar_network(dep_a, agent), sidecar_network(dep_b, agent)
        assert net_a != net_b
        assert networks_of_container(host_a) == {net_a}
        assert networks_of_container(host_b) == {net_b}

        await sidecars.stop(agent, deployment=dep_a)
        # echo 이미지는 오래 살지 않으므로 존재는 멈춘 컨테이너까지 본다
        assert not docker("ps", "-aq", "--filter", f"name=^{host_a}$"), "A 의 사이드카가 남았다"
        assert docker("ps", "-aq", "--filter", f"name=^{host_b}$"), "A 의 해체가 B 의 것을 지웠다"
        assert docker("network", "inspect", "-f", "{{.Name}}", net_b) == net_b
    finally:
        await sidecars.stop(agent, deployment=dep_a)
        await sidecars.stop(agent, deployment=dep_b)
        for host in cleanup:
            docker("rm", "-f", "-v", host, check=False)


REACH = """
import socket, sys, urllib.error, urllib.request
try:
    urllib.request.urlopen(sys.argv[1], timeout=5)
    print("ANSWERED")
except urllib.error.HTTPError:
    print("ANSWERED")  # 서버가 답했다 — 경로가 없어 4xx 여도 닿은 것이다
except urllib.error.URLError as err:
    print("UNRESOLVED" if isinstance(err.reason, socket.gaierror) else f"ERR:{err.reason}")
"""


def test_a_deployments_sidecar_is_reached_only_from_its_own_network(base_image):
    """같은 에이전트의 두 배포 (#476) — 사이드카 주소는 그 배포의 네트워크에서만 풀리고 답한다.

    echo 이미지는 곧 끝나 Docker DNS 에 남지 않으므로, 오래 사는 stand-in 을 base 이미지로
    같은 이름 · 네트워크에 띄운다 (새 이미지 없음). 주소는 실제 계산 경로 (`sidecar_url`) 에서 온다.
    """
    from aaestro.core.manifest import McpServerSpec, sidecar_host, sidecar_url
    from aaestro.runtime.sidecars import sidecar_network

    tag = uuid.uuid4().hex[:6]
    agent = f"reach-{tag}"
    dep_a, dep_b = f"dep-{tag}aaaaaa", f"dep-{tag}bbbbbb"
    spec = McpServerSpec(
        name="search", transport="streamable-http", sidecar={"image": "mcp/search:0.3.0"}
    )
    hosts = {dep: sidecar_host(dep, agent, "search") for dep in (dep_a, dep_b)}
    nets = {dep: sidecar_network(dep, agent) for dep in (dep_a, dep_b)}

    def reach(from_dep: str, to_dep: str) -> str:
        return docker(
            "run", "--rm", "--network", nets[from_dep], "--entrypoint", "python", base_image,
            "-c", REACH, sidecar_url(to_dep, agent, spec),
        )  # fmt: skip

    try:
        for dep in (dep_a, dep_b):
            docker("network", "create", "--internal", nets[dep])
            docker(
                "run", "-d", "--name", hosts[dep], "--network", nets[dep],
                "--entrypoint", "python", base_image, "-m", "http.server", "8000",
            )  # fmt: skip
        # 서버가 뜰 때까지 기다린다 — 자기 네트워크의 자기 주소가 답하면 준비된 것이다
        for dep in (dep_a, dep_b):
            for _ in range(20):
                if reach(dep, dep) == "ANSWERED":
                    break
                time.sleep(0.5)
        assert reach(dep_b, dep_b) == "ANSWERED"
        assert reach(dep_a, dep_a) == "ANSWERED"
        assert reach(dep_a, dep_b) == "UNRESOLVED", "A 의 네트워크에서 B 의 사이드카가 풀렸다"
        assert reach(dep_b, dep_a) == "UNRESOLVED", "B 의 네트워크에서 A 의 사이드카가 풀렸다"
    finally:
        for dep in (dep_a, dep_b):
            docker("rm", "-f", "-v", hosts[dep], check=False)
            docker("network", "rm", nets[dep], check=False)


async def verdict(client, image, kwargs, expected) -> list[str]:
    """kwargs 로 실제 컨테이너를 만들어 재부착 대조를 돌린다 — 어긋난 필드 이름, 통과면 [].

    익명 볼륨이 생길 수 있어 `-v` 로 함께 지운다 (검사 자리에서 만든 컨테이너라 직접 지운다).
    """
    from aaestro.core.errors import AaestroError
    from aaestro.runtime.docker.engine import DockerEngine

    docker("rm", "-f", "-v", kwargs["name"], check=False)
    container_id = client.create(**kwargs)
    try:
        await DockerEngine(client=client, network=NETWORK).verify_isolation(
            "echo", image, container_id, expected
        )
    except AaestroError as err:
        return list(err.details["fields"])
    finally:
        docker("rm", "-f", "-v", container_id, check=False)
    return []


def mounted_echo_spec(image: str, mounts):

    return echo_spec(image=image, network=NETWORK, mounts=mounts)


async def test_reattach_refuses_a_bind_the_spec_did_not_declare(client, echo_image, tmp_path):
    """선언 마운트를 가진 실제 컨테이너는 붙고, docker.sock 을 더 건 컨테이너는 거절된다 (#488).

    선언은 끝 `/` · `//` 를 섞어 쓴다 — daemon 이 정규화해 보고하는 값과 같게 읽는지도 본다.
    """
    client.ensure_image(echo_image)
    client.ensure_network(NETWORK)
    declaration = tmp_path / "declaration"
    declaration.mkdir()
    spec = mounted_echo_spec(
        echo_image,
        [{"name": f"{declaration}/", "mount_path": "/opt//declared/", "read_only": True}],
    )
    kwargs = spec.to_docker_kwargs()
    sock = {"/var/run/docker.sock": {"bind": "/var/run/docker.sock", "mode": "rw"}}

    assert await verdict(client, echo_image, kwargs, spec.hardening_kwargs()) == []
    socked = {**kwargs, "volumes": {**kwargs["volumes"], **sock}}
    assert await verdict(client, echo_image, socked, spec.hardening_kwargs()) == ["Mounts"]


async def test_reattach_refuses_tmpfs_the_spec_did_not_declare(client, echo_image):
    """실 daemon 의 `HostConfig.Tmpfs` 를 읽는다 — tmpfs 를 빼거나 더한 컨테이너는 거절된다."""
    client.ensure_image(echo_image)
    client.ensure_network(NETWORK)
    spec = mounted_echo_spec(echo_image, [])
    kwargs = spec.to_docker_kwargs()
    added = {**kwargs, "tmpfs": {**kwargs["tmpfs"], "/extra": "mode=1777"}}
    # /workspace 를 빼면 base 이미지의 VOLUME 이 익명 볼륨을 만든다 — 허용되고 Tmpfs 만 걸린다
    dropped = {**kwargs, "tmpfs": {"/tmp": "mode=1777"}}  # noqa: S108 — 컨테이너 안 경로다

    assert await verdict(client, echo_image, added, spec.hardening_kwargs()) == ["Tmpfs"]
    assert await verdict(client, echo_image, dropped, spec.hardening_kwargs()) == ["Tmpfs"]


async def test_reattach_refuses_a_device_the_spec_did_not_set(client, echo_image):
    """`--device /dev/null:/dev/qa` 를 더한 실제 컨테이너가 재부착을 통과했다 (#510 — #488 QA).

    디바이스 없는 정상 컨테이너는 daemon 이 `null` (SDK) · `[]` (CLI) 로 보고한다 — 둘 다 통과한다.
    """
    client.ensure_image(echo_image)
    client.ensure_network(NETWORK)
    spec = mounted_echo_spec(echo_image, [])
    kwargs = spec.to_docker_kwargs()
    added = {**kwargs, "devices": ["/dev/null:/dev/qa"]}

    assert await verdict(client, echo_image, kwargs, spec.hardening_kwargs()) == []
    assert await verdict(client, echo_image, added, spec.hardening_kwargs()) == ["Devices"]
    ruled = {**kwargs, "device_cgroup_rules": ["c 1:3 r"]}
    expected = spec.hardening_kwargs()
    assert await verdict(client, echo_image, ruled, expected) == ["DeviceCgroupRules"]


async def test_reattach_accepts_an_image_volume(client, echo_image, tmp_path):
    """이미지의 `VOLUME ["/data"]` 가 만든 익명 볼륨 때문에 정상 컨테이너가 lost 가 되지 않는다."""
    tag = f"aaestro/contract-image-volume-{RUN}:0.0.1"
    context = tmp_path / "context"
    context.mkdir()
    (context / "Dockerfile").write_text(f'FROM {echo_image}\nVOLUME ["/data"]\n', encoding="utf-8")
    docker("build", "-q", "-t", tag, str(context))
    try:
        client.ensure_network(NETWORK)
        spec = mounted_echo_spec(tag, [])
        kwargs = spec.to_docker_kwargs()
        docker("rm", "-f", "-v", kwargs["name"], check=False)
        container_id = client.create(**kwargs)
        try:
            mounts = client.hardening_of(container_id)["Mounts"]
            assert [
                m["Destination"]
                for m in mounts
                if m["Type"] == "volume" and not m["Destination"].startswith("/artifacts/")
            ] == ["/data"]
        finally:
            docker("rm", "-f", "-v", container_id, check=False)
        assert await verdict(client, tag, kwargs, spec.hardening_kwargs()) == []
    finally:
        docker("rmi", "-f", tag, check=False)


async def test_reattach_refuses_a_volume_recreated_onto_a_host_path(client, echo_image, tmp_path):
    """같은 이름이어도 `--opt o=bind` 로 다시 만든 볼륨은 호스트 경로를 연다 — 거절 (#488 QA)."""
    client.ensure_image(echo_image)
    client.ensure_network(NETWORK)
    name = f"aaestro-contract-cache-{type(client).__name__.lower()}-{RUN}"
    host = tmp_path / "host"
    host.mkdir()
    spec = mounted_echo_spec(
        echo_image, [{"name": name, "mount_path": "/cache", "read_only": False}]
    )
    kwargs = spec.to_docker_kwargs()
    try:
        docker("volume", "create", name)
        assert await verdict(client, echo_image, kwargs, spec.hardening_kwargs()) == []
        docker("volume", "rm", name)
        docker("volume", "create", "--opt", "type=none", "--opt", f"device={host}",
               "--opt", "o=bind", name)  # fmt: skip
        assert await verdict(client, echo_image, kwargs, spec.hardening_kwargs()) == ["Mounts"]
    finally:
        docker("volume", "rm", "-f", name, check=False)


async def test_reattach_refuses_an_anonymous_volume_the_caller_added(client, echo_image):
    """`-v /extra` 로 익명 볼륨을 더한 컨테이너는 거절된다 — 컨테이너 `Config.Volumes` 에 그 경로가
    복사되어도 이미지가 선언하지 않았다 (#488 리뷰).
    """
    client.ensure_image(echo_image)
    client.ensure_network(NETWORK)
    spec = mounted_echo_spec(echo_image, [])
    kwargs = {**spec.to_docker_kwargs(), "volumes": ["/extra"]}

    assert await verdict(client, echo_image, kwargs, spec.hardening_kwargs()) == ["Mounts"]


def volume_names(container_id: str, *, named: bool) -> list[str]:
    """컨테이너가 가진 볼륨 이름 — 이름 있는 것과 익명(64자 hex)을 가른다."""
    raw = docker("inspect", "-f", "{{json .Mounts}}", container_id)
    found = [m["Name"] for m in json.loads(raw) if m["Type"] == "volume"]
    return [n for n in found if (len(n) != 64) == named]


def volume_exists(name: str) -> bool:
    return bool(docker("volume", "inspect", "-f", "{{.Name}}", name, check=False))


def test_remove_deletes_anonymous_volumes_and_keeps_named_ones(client, echo_image):
    """이미지 VOLUME 의 익명 볼륨은 컨테이너와 함께 지우고, 이름 있는 볼륨은 남긴다 (#511)."""
    client.ensure_image(echo_image)
    client.ensure_network(NETWORK)
    name = f"contract-volumes-{type(client).__name__.lower()}-{RUN}"
    cache = f"aaestro-contract-keep-{type(client).__name__.lower()}-{RUN}"
    docker("rm", "-f", "-v", name, check=False)
    # tmpfs 를 비워야 base 이미지의 VOLUME(/tmp, /workspace) 이 익명 볼륨이 된다
    kwargs = {
        **spec_kwargs(echo_image, name),
        "tmpfs": {},
        "volumes": {cache: {"bind": "/cache", "mode": "rw"}},
    }
    container_id = ""
    anonymous: list[str] = []
    try:
        container_id = client.create(**kwargs)
        anonymous = volume_names(container_id, named=False)
        assert len(anonymous) == 2  # 비어 있으면 아래 검증이 아무것도 보지 않는다
        assert volume_names(container_id, named=True) == [cache]

        client.remove(container_id)

        assert not any(volume_exists(v) for v in anonymous)
        assert volume_exists(cache)
    finally:
        # create 응답이 실패해도 컨테이너는 생겼을 수 있다 — id 가 없으면 이름으로 지운다
        docker("rm", "-f", "-v", container_id or name, check=False)
        docker("volume", "rm", "-f", cache, check=False)
        for volume in anonymous:
            docker("volume", "rm", "-f", volume, check=False)


async def test_two_agents_declaring_the_same_volume_get_separate_volumes(client, echo_image):
    """두 에이전트가 같은 `work` 를 선언해도 실 daemon 에 서로 다른 볼륨이 마운트된다 (#513)."""
    import yaml

    from aaestro.core.manifest import AgentManifest
    from aaestro.runtime.docker.engine import DockerEngine
    from aaestro.runtime.spec import build_container_spec
    from tests.integration.runtime.test_docker_lifecycle import ECHO_MANIFEST, TOKEN

    client.ensure_image(echo_image)
    client.ensure_network(NETWORK)
    suffix = type(client).__name__.lower()
    specs = []
    for agent in (f"contract-a-{suffix}-{RUN}", f"contract-b-{suffix}-{RUN}"):
        document = yaml.safe_load(ECHO_MANIFEST.read_text(encoding="utf-8"))
        document["metadata"]["name"] = agent
        document["spec"]["runtime"]["image"] = echo_image
        document["spec"]["runtime"]["volumes"] = [{"name": "work", "mount_path": "/data"}]
        specs.append(
            build_container_spec(
                AgentManifest.model_validate(document),
                env={"AAESTRO_EXECUTOR": "echo", "AAESTRO_AGENT_TOKEN": TOKEN},
                network=NETWORK,
                deployment="dep-000000000000",
            )
        )
    volumes = {f"aaestro-{spec.labels['aaestro.agent']}.work" for spec in specs}
    created: list[str] = []
    try:
        mounted = set()
        for spec in specs:
            docker("rm", "-f", spec.name, check=False)
            container_id = client.create(**spec.to_docker_kwargs())
            created.append(container_id)
            mounts = client.hardening_of(container_id)["Mounts"]
            mounted |= {m["Name"] for m in mounts if m.get("Destination") == "/data"}
            # 새 이름이 재부착 대조의 기대값과도 맞는다 — 정상 컨테이너가 lost 가 되지 않는다
            await DockerEngine(client=client, network=NETWORK).verify_isolation(
                spec.labels["aaestro.agent"], echo_image, container_id, spec.hardening_kwargs()
            )
        assert mounted == volumes
        assert len(mounted) == 2
    finally:
        for container_id in created:
            docker("rm", "-f", container_id, check=False)
        for name in volumes:
            docker("volume", "rm", "-f", name, check=False)
