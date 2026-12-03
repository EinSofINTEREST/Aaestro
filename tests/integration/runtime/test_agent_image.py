"""Integration tests for the agent base image.

실제 컨테이너를 기동해 격리 계약을 검증한다 — non-root 실행, healthcheck,
Control API 응답. Docker 가 없으면 skip 한다 (게이트를 막지 않는다).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
import urllib.error
import urllib.request
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest

pytestmark = pytest.mark.integration

REPO_ROOT = Path(__file__).resolve().parents[3]
# 동시 실행 (CI 두 잡 · 로컬 두 프로세스) 이 서로의 리소스를 지우지 않도록 실행마다 다른 접미사
RUN = f"{os.getpid()}-{uuid.uuid4().hex[:6]}"
NETWORK = f"aaestro-net-test-{RUN}"
READY_TIMEOUT_S = 90.0
TOKEN = "integration-token"  # noqa: S105


def docker(*args: str, check: bool = True) -> str:
    """docker CLI 호출."""
    result = subprocess.run(  # noqa: S603
        ["docker", *args],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,
    )
    if check and result.returncode != 0:
        raise AssertionError(f"docker {' '.join(args)} failed: {result.stderr}")
    return result.stdout.strip()


def docker_available() -> bool:
    """Docker daemon 에 접속 가능한지."""
    if shutil.which("docker") is None:
        return False
    return (
        subprocess.run(  # noqa: S603
            ["docker", "info"],  # noqa: S607
            capture_output=True,
            check=False,
        ).returncode
        == 0
    )


requires_docker = pytest.mark.skipif(not docker_available(), reason="docker daemon unavailable")


@pytest.fixture(scope="module")
def network() -> Iterator[str]:
    """전용 bridge 네트워크 — finalizer 가 반드시 정리한다."""
    docker("network", "create", "--driver", "bridge", NETWORK, check=False)
    try:
        yield NETWORK
    finally:
        docker("network", "rm", NETWORK, check=False)


@pytest.fixture
def echo_container(echo_image: str, network: str) -> Iterator[tuple[str, int]]:
    """echo 에이전트 컨테이너 — finalizer 가 반드시 제거한다."""
    name = f"aaestro-echo-{uuid.uuid4().hex[:8]}"
    container = docker(
        "run",
        "-d",
        "--name",
        name,
        "--network",
        network,
        "--read-only",
        "--cap-drop=ALL",
        "--pids-limit=256",
        "--tmpfs=/tmp",
        "--tmpfs=/workspace",
        "-e",
        f"AAESTRO_AGENT_TOKEN={TOKEN}",
        "-P",
        echo_image,
    )
    try:
        port = int(docker("port", container, "8080/tcp").rsplit(":", 1)[-1])
        yield container, port
    finally:
        docker("rm", "-f", container, check=False)


def request_json(port: int, path: str, body: dict | None = None) -> dict:
    """Control API 호출."""
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(  # noqa: S310 — 루프백 고정 URL
        f"http://127.0.0.1:{port}{path}",
        data=data,
        headers={"content-type": "application/json", "authorization": f"Bearer {TOKEN}"},
    )
    with urllib.request.urlopen(request, timeout=10) as response:  # noqa: S310
        result: dict = json.loads(response.read())
        return result


def direct_task(payload: dict) -> dict:
    """직렬화된 direct TaskRequest.

    ``node_id`` 부재가 direct 요청을 뜻한다. ``trace`` 는 필수다 — 모든 태스크는
    run 전체를 단일 trace 로 묶을 수 있어야 한다 (05 Run Tracing).
    """
    return {
        "task_id": "t-echo",
        "run_id": "direct-1",
        "node_id": None,
        "input": payload,
        "trace": {"trace_id": "trace-echo"},
    }


def wait_until_healthy(container: str, port: int) -> str:
    """Docker healthcheck 가 healthy 로 전환할 때까지 기다린다."""
    deadline = time.monotonic() + READY_TIMEOUT_S
    state = "starting"
    while time.monotonic() < deadline:
        state = docker("inspect", "--format", "{{.State.Health.Status}}", container, check=False)
        if state in {"healthy", "unhealthy"}:
            return state
        time.sleep(1)
    return state


@requires_docker
def test_container_runs_as_non_root(echo_container: tuple[str, int]) -> None:
    """root 로 도는 에이전트는 격리 경계를 무력화한다 (02 Security 3)."""
    container, _ = echo_container

    uid = docker("exec", container, "id", "-u")

    assert uid == "1000"


@requires_docker
def test_healthcheck_reports_healthy(echo_container: tuple[str, int]) -> None:
    """Docker healthcheck 가 /v1/health 를 호출해 healthy 로 전환한다."""
    container, port = echo_container

    assert wait_until_healthy(container, port) == "healthy"


@requires_docker
def test_invoke_echoes_the_input(echo_container: tuple[str, int]) -> None:
    """기동 → ready → invoke → echo 응답의 왕복 검증."""
    container, port = echo_container
    assert wait_until_healthy(container, port) == "healthy"

    result = request_json(port, "/v1/invoke", direct_task({"msg": "hi"}))

    assert result["status"] == "completed"
    assert result["output"] == {"msg": "hi"}


@requires_docker
def test_invoke_rejects_a_task_without_trace(echo_container: tuple[str, int]) -> None:
    """trace 없는 태스크는 거부된다 — 모든 태스크는 단일 trace 로 묶여야 한다."""
    container, port = echo_container
    assert wait_until_healthy(container, port) == "healthy"

    untraceable = direct_task({"msg": "hi"})
    del untraceable["trace"]

    with pytest.raises(urllib.error.HTTPError) as exc_info:
        request_json(port, "/v1/invoke", untraceable)

    assert exc_info.value.code == 400  # 본문 검증 실패 — VAL_001, 값은 싣지 않는다 (#448)


@requires_docker
def test_stopped_container_stops_serving(echo_container: tuple[str, int]) -> None:
    """정지 후에는 Control API 가 응답하지 않는다 — 유령 컨테이너 방지."""
    container, port = echo_container
    assert wait_until_healthy(container, port) == "healthy"

    docker("stop", "-t", "5", container)

    with pytest.raises((urllib.error.URLError, OSError)):
        request_json(port, "/v1/health")


def import_in(image: str, module: str) -> subprocess.CompletedProcess[str]:
    """이미지 안의 깨끗한 인터프리터에서 ``module`` 을 import 한다."""
    return subprocess.run(  # noqa: S603
        ["docker", "run", "--rm", "--entrypoint", "python", image, "-c", f"import {module}"],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )


# 역할 이미지는 자기 extras 만 싣는다 (#433) — control plane 의존 · 에이전트 몫이 새면 실패한다
ABSENT = [
    ("base_image", "langgraph"),
    ("base_image", "docker"),
    *(
        (image, module)
        for image in ("egress_image", "memory_image")
        for module in ("a2a", "mcp", "anthropic")
    ),
]
# 대조군 — 인터프리터 자체가 깨져서 import 가 실패한 것을 "없음" 으로 읽지 않게
PRESENT = [
    ("base_image", "a2a"),
    ("base_image", "mcp"),
    ("base_image", "anthropic"),
    ("egress_image", "aaestro.egress.__main__"),
    ("memory_image", "aaestro.memory.__main__"),
    ("memory_image", "psycopg"),
]


@requires_docker
@pytest.mark.parametrize(("fixture", "module"), ABSENT)
def test_role_image_does_not_carry_other_roles_dependencies(
    request: pytest.FixtureRequest, fixture: str, module: str
) -> None:
    result = import_in(request.getfixturevalue(fixture), module)

    assert result.returncode != 0
    assert f"ModuleNotFoundError: No module named '{module}'" in result.stderr, result.stderr


@requires_docker
@pytest.mark.parametrize(("fixture", "module"), PRESENT)
def test_role_image_carries_its_own_dependencies(
    request: pytest.FixtureRequest, fixture: str, module: str
) -> None:
    result = import_in(request.getfixturevalue(fixture), module)

    assert result.returncode == 0, result.stderr
