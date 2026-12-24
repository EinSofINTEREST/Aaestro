"""통합 테스트 공용 fixture.

같은 태그의 이미지를 모듈마다 다시 굽지 않도록 세션당 한 번만 빌드한다 (#571).
"""

from __future__ import annotations

import os
import subprocess
from collections import Counter
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
DOCKER_DIR = REPO_ROOT / "deployments" / "docker"
# 병렬 작업이 정지 중인 스택의 태그를 덮어쓰지 않게 태그를 바꿀 수 있다 — CI 는 기본값
# 이 파일의 fixture 가 굽는 이미지에만 적용된다 — 태그를 직접 적는 테스트 (ImageBuilder 의 스켈레톤
# base, 매니페스트의 runtime.image 리터럴) 는 따르지 않으므로 그 테스트들은 기본 태그로만 돈다
IMAGE_TAG = os.environ.get("AAESTRO_TEST_IMAGE_TAG", "0.1.0")
WHEELS_IMAGE = f"aaestro/runtime-wheels:{IMAGE_TAG}"
COMMON_IMAGE = f"aaestro/runtime-common:{IMAGE_TAG}"
BASE_IMAGE = f"aaestro/agent-base:{IMAGE_TAG}"
EGRESS_IMAGE = f"aaestro/egress-proxy:{IMAGE_TAG}"
MEMORY_IMAGE = f"aaestro/memory-service:{IMAGE_TAG}"
CHANNEL_IMAGE = f"aaestro/channel-gateway:{IMAGE_TAG}"
ECHO_IMAGE = f"aaestro/agent-echo:{IMAGE_TAG}"
BASE_TAG_ARGS = ("--build-arg", f"BASE_TAG={IMAGE_TAG}")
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
def wheels_image() -> str:
    """프레임워크 휠 스테이지 (#434) — 역할 이미지가 마운트로만 읽는다."""
    build_image(WHEELS_IMAGE, "runtime-common.Dockerfile", "--target", "wheels")
    return WHEELS_IMAGE


@pytest.fixture(scope="session")
def common_image(wheels_image: str) -> str:
    """역할 이미지 셋의 공통 바탕 (#433) — 로컬에 없으면 Docker 가 pull 을 시도해 죽는다."""
    build_image(COMMON_IMAGE, "runtime-common.Dockerfile")
    return COMMON_IMAGE


@pytest.fixture(scope="session")
def base_image(common_image: str) -> str:
    """지금 소스로 base 를 굽는다 — 옛 이미지면 고치기 전 agentd 를 검증하게 된다."""
    build_image(BASE_IMAGE, "agent-base.Dockerfile", *BASE_TAG_ARGS)
    return BASE_IMAGE


@pytest.fixture(scope="session")
def egress_image(common_image: str) -> str:
    """이그레스 프록시 이미지 — runtime-common 위에 굽는다."""
    build_image(EGRESS_IMAGE, "egress-proxy.Dockerfile", *BASE_TAG_ARGS)
    return EGRESS_IMAGE


@pytest.fixture(scope="session")
def memory_image(common_image: str) -> str:
    """Memory Service 이미지 — runtime-common 위에 굽는다."""
    build_image(MEMORY_IMAGE, "memory-service.Dockerfile", *BASE_TAG_ARGS)
    return MEMORY_IMAGE


@pytest.fixture(scope="session")
def channel_image(common_image: str) -> str:
    """채널 게이트웨이 이미지 — runtime-common 위에 굽는다."""
    build_image(CHANNEL_IMAGE, "channel-gateway.Dockerfile", *BASE_TAG_ARGS)
    return CHANNEL_IMAGE


@pytest.fixture(scope="session")
def echo_image(base_image: str) -> str:
    """echo 이미지 — base 위에 굽는다."""
    build_image(ECHO_IMAGE, "agent-echo.Dockerfile", *BASE_TAG_ARGS)
    return ECHO_IMAGE


def pytest_terminal_summary(terminalreporter: pytest.TerminalReporter) -> None:
    if BUILD_COUNTS:
        terminalreporter.write_line(f"image builds: {dict(BUILD_COUNTS)}")
