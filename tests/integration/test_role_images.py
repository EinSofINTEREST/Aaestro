"""역할 이미지에는 자기 몫의 aaestro 소스만 있다 (#434).

control plane 코드가 에이전트 이미지에 "없다" 를 실제 이미지에서 본다 — 의존성이 없어서 import 가
실패하는 것 (langgraph) 이 아니라 모듈 자체가 없어서 실패하는 것이어야 한다.
"""

from __future__ import annotations

import subprocess
import time
import uuid

import pytest

pytestmark = pytest.mark.integration

RUN_TIMEOUT_S = 120
HEALTH_ATTEMPTS = 30
HEALTH_PROBE = (
    "import urllib.request,sys;"
    "r = urllib.request.urlopen('http://127.0.0.1:8080/v1/health', timeout=3);"
    "sys.exit(0 if r.status == 200 else 1)"
)

# 에이전트 이미지에 있으면 안 되는 control plane · 서버 모듈
AGENT_ABSENT = (
    "aaestro.orchestrator",
    "aaestro.runtime",
    "aaestro.cli",
    "aaestro.ui",
    "aaestro.access.registry",
    "aaestro.memory.service",
)
# 커스텀 에이전트가 쓰는 공개 표면 (examples/materials/*/src/agent.py)
AGENT_PRESENT = (
    "aaestro.agentd.__main__",
    "aaestro.core.agent",
    "aaestro.core.errors",
    "aaestro.core.events",
    "aaestro.core.skill",
    "aaestro.core.tools",
    "aaestro.core.manifest",
    "aaestro.observability.logging",
    "aaestro.modules.boundary",
    "aaestro.access.steward",
)
CONTROL_ONLY = ("aaestro.orchestrator", "aaestro.runtime")


def _python(image: str, code: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603
        ["docker", "run", "--rm", "--entrypoint", "python", image, "-c", code],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,
        timeout=RUN_TIMEOUT_S,
    )


def _sh(image: str, script: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603
        ["docker", "run", "--rm", "--entrypoint", "sh", image, "-c", script],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,
        timeout=RUN_TIMEOUT_S,
    )


def _assert_missing(image: str, module: str) -> None:
    result = _python(image, f"import {module}")
    assert result.returncode != 0, f"{module} is importable in {image}"
    # 모듈이 없어서 실패해야 한다 — 의존성 부재 (langgraph) 로 실패하면 파일이 남아 있다는 뜻이다
    assert f"No module named '{module}'" in result.stderr, result.stderr[-500:]


def _assert_importable(image: str, modules: tuple[str, ...]) -> None:
    result = _python(image, "; ".join(f"import {m}" for m in modules))
    assert result.returncode == 0, result.stderr[-1000:]


@pytest.mark.parametrize("module", AGENT_ABSENT)
def test_agent_base_has_no_control_plane_module(base_image: str, module: str) -> None:
    _assert_missing(base_image, module)


def test_agent_base_keeps_entrypoint_and_public_surface(base_image: str) -> None:
    _assert_importable(base_image, AGENT_PRESENT)


def test_agent_base_has_no_framework_wheel(base_image: str) -> None:
    # /wheels 가 없고, 어느 레이어에도 휠 zip 이 없다 — PYTHONPATH 로 zipimport 되지 않게
    result = _sh(
        base_image,
        "test ! -e /wheels && test -z \"$(find / -xdev -name 'aaestro-*.whl' 2>/dev/null)\" "
        "&& test ! -e /usr/local/bin/aaestro",
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize(
    ("image_fixture", "entry"),
    [
        ("egress_image", "aaestro.egress.__main__"),
        ("memory_image", "aaestro.memory.__main__"),
        ("channel_image", "aaestro.channels.__main__"),
    ],
)
def test_role_image_keeps_entrypoint_and_drops_control_plane(
    request: pytest.FixtureRequest, image_fixture: str, entry: str
) -> None:
    image = request.getfixturevalue(image_fixture)

    _assert_importable(image, (entry,))
    for module in CONTROL_ONLY:
        _assert_missing(image, module)


def test_agentd_serves_health_from_the_pruned_image(echo_image: str) -> None:
    """잘린 aaestro 소스로도 agentd 가 실제로 떠서 /v1/health 에 200 으로 답한다."""
    name = f"aaestro-role-image-{uuid.uuid4().hex[:8]}"
    started = subprocess.run(  # noqa: S603
        [  # noqa: S607
            "docker",
            "run",
            "-d",
            "--name",
            name,
            "-e",
            "AAESTRO_AGENT_TOKEN=role-image-test-token",
            echo_image,
        ],  # fmt: skip
        capture_output=True,
        text=True,
        check=False,
        timeout=RUN_TIMEOUT_S,
    )
    try:
        assert started.returncode == 0, started.stderr
        probe = None
        for _ in range(HEALTH_ATTEMPTS):  # 상한 있는 폴링 — 기동 중에는 연결이 거절된다
            probe = subprocess.run(  # noqa: S603
                ["docker", "exec", name, "python", "-c", HEALTH_PROBE],  # noqa: S607
                capture_output=True,
                text=True,
                check=False,
                timeout=RUN_TIMEOUT_S,
            )
            if probe.returncode == 0:
                return
            time.sleep(1)
        logs = subprocess.run(  # noqa: S603
            ["docker", "logs", "--tail", "30", name],  # noqa: S607
            capture_output=True,
            text=True,
            check=False,
            timeout=RUN_TIMEOUT_S,
        )
        raise AssertionError(f"agentd never became healthy: {logs.stdout}{logs.stderr}")
    finally:
        subprocess.run(  # noqa: S603
            ["docker", "rm", "-f", "-v", name],  # noqa: S607
            capture_output=True,
            check=False,
            timeout=RUN_TIMEOUT_S,
        )


def test_runtime_common_has_no_framework_source(common_image: str) -> None:
    # 아래 레이어에 원본이 남으면 역할 이미지의 prune 이 무력하다 (#434)
    result = _python(common_image, "import aaestro")
    assert result.returncode != 0
    assert "No module named 'aaestro'" in result.stderr, result.stderr[-500:]
    found = _sh(
        common_image,
        "find / -xdev \\( -path '*/site-packages/aaestro*' -o -name 'aaestro-*.whl' \\) "
        "-print -quit 2>/dev/null",
    )
    assert found.stdout.strip() == "", found.stdout
