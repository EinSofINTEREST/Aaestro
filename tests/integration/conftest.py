"""통합 테스트 공용 fixture.

같은 태그의 이미지를 모듈마다 다시 굽지 않도록 세션당 한 번만 빌드한다 (#571).
"""

from __future__ import annotations

import subprocess
from collections import Counter
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
DOCKER_DIR = REPO_ROOT / "deployments" / "docker"
COMMON_IMAGE = "aaestro/runtime-common:0.1.0"
BASE_IMAGE = "aaestro/agent-base:0.1.0"
EGRESS_IMAGE = "aaestro/egress-proxy:0.1.0"
MEMORY_IMAGE = "aaestro/memory-service:0.1.0"
ECHO_IMAGE = "aaestro/agent-echo:0.1.0"
BUILD_TIMEOUT_S = 900

# 태그별 빌드 횟수 — 중복 빌드가 돌아오면 요약에서 드러난다
BUILD_COUNTS: Counter[str] = Counter()


def build_image(tag: str, dockerfile: str, *extra: str) -> None:
    BUILD_COUNTS[tag] += 1
    result = subprocess.run(  # noqa: S603
        [  # noqa: S607
            "docker",
            "build",
            "-t",
            tag,
            *extra,
            "-f",
            str(DOCKER_DIR / dockerfile),
            str(REPO_ROOT),
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=BUILD_TIMEOUT_S,
    )
    if result.returncode != 0:
        raise AssertionError(f"docker build {tag} failed: {result.stderr}")


@pytest.fixture(autouse=True)
def _reset_sse_exit_flag() -> None:
    """sse-starlette 의 전역 종료 플래그를 테스트마다 되돌린다.

    같은 프로세스의 uvicorn 을 내린 테스트가 ``AppStatus.should_exit`` 를 켜 두면 뒤 테스트의
    SSE 응답이 시작하자마자 끝난다 (순서 의존 실패).
    """
    from sse_starlette.sse import AppStatus

    AppStatus.should_exit = False


@pytest.fixture(scope="session")
def common_image() -> str:
    """역할 이미지 셋의 공통 바탕 (#433) — 로컬에 없으면 Docker 가 pull 을 시도해 죽는다."""
    build_image(COMMON_IMAGE, "runtime-common.Dockerfile")
    return COMMON_IMAGE


@pytest.fixture(scope="session")
def base_image(common_image: str) -> str:
    """지금 소스로 base 를 굽는다 — 옛 이미지면 고치기 전 agentd 를 검증하게 된다."""
    build_image(BASE_IMAGE, "agent-base.Dockerfile")
    return BASE_IMAGE


@pytest.fixture(scope="session")
def egress_image(common_image: str) -> str:
    """이그레스 프록시 이미지 — runtime-common 위에 굽는다."""
    build_image(EGRESS_IMAGE, "egress-proxy.Dockerfile")
    return EGRESS_IMAGE


@pytest.fixture(scope="session")
def memory_image(common_image: str) -> str:
    """Memory Service 이미지 — runtime-common 위에 굽는다."""
    build_image(MEMORY_IMAGE, "memory-service.Dockerfile")
    return MEMORY_IMAGE


@pytest.fixture(scope="session")
def echo_image(base_image: str) -> str:
    """echo 이미지 — base 위에 굽는다."""
    build_image(ECHO_IMAGE, "agent-echo.Dockerfile", "--build-arg", "BASE_TAG=0.1.0")
    return ECHO_IMAGE


def pytest_terminal_summary(terminalreporter: pytest.TerminalReporter) -> None:
    if BUILD_COUNTS:
        terminalreporter.write_line(f"image builds: {dict(BUILD_COUNTS)}")
