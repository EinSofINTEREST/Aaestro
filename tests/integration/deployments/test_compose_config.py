"""Every compose file must parse as a valid project.

`make up` 이 오래 깨져 있었다 (#226): compose 스키마가 조여지면서 개발 스택이
invalid 로 거절됐는데, 그 스택을 띄우는 경로가 CI 에도 테스트에도 없었다.
E2E 는 `compose.e2e.yaml` 만 쓰므로 개발 compose 의 파손을 잡지 못한다.

선언 자체는 unit (`tests/unit/test_compose.py`) 이 본다 — 여기서는 **compose 가
실제로 받아들이는지**를 본다. 그 판정은 compose 버전이 쥐고 있어 파싱으로는 흉내낼 수 없다.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from tests.integration.runtime.test_docker_lifecycle import requires_docker

DOCKER_DIR = Path(__file__).resolve().parents[3] / "deployments" / "docker"
COMPOSE_FILES = sorted(DOCKER_DIR.glob("compose*.yaml"))
# 상시 사이트 (#1096) 는 운영자의 site.env 와 서비스별 비밀값 파일이 있어야 해석된다
SITE_COMPOSE = DOCKER_DIR / "compose.site.yaml"
SITE_ENV_FILES = ("control-plane", "memory-service", "egress-proxy", "checkpoint-db")

pytestmark = [pytest.mark.integration, requires_docker]


def test_compose_files_are_discovered():
    """glob 이 비면 아래 테스트가 공허하게 통과한다."""
    assert COMPOSE_FILES, "compose 파일을 하나도 찾지 못했다"


@pytest.mark.parametrize("path", COMPOSE_FILES, ids=lambda p: p.name)
def test_the_project_is_valid(path: Path, tmp_path: Path):
    """`docker compose config` 가 거절하면 그 스택은 뜨지 않는다."""
    result = compose_config(path, site_env(tmp_path) if path == SITE_COMPOSE else None)

    assert result.returncode == 0, f"{path.name} 이 invalid 다:\n{result.stderr}"


def test_the_site_project_refuses_a_missing_required_variable(tmp_path: Path):
    """`:?` 필수 변수가 빠진 site.env 로는 띄우지 않는다 — 빈 값으로 조용히 뜨지 않게."""
    env_file = site_env(tmp_path)
    kept = [line for line in env_file.read_text("utf-8").splitlines() if "DOCKER_GID" not in line]
    env_file.write_text("\n".join(kept) + "\n", "utf-8")

    result = compose_config(SITE_COMPOSE, env_file)

    assert result.returncode != 0
    assert "AAESTRO_SITE_DOCKER_GID" in result.stderr


def site_env(tmp_path: Path) -> Path:
    """비밀값 없는 대역 site.env — 서비스별 env 파일은 빈 파일이다."""
    secrets = tmp_path / "site"
    secrets.mkdir()
    for name in SITE_ENV_FILES:
        (secrets / f"{name}.env").write_text("", "utf-8")
    # 웹 UI 로그인 계정 (#1101) — 사이트 compose 가 필수 파일로 마운트한다
    (secrets / "login-users").write_text("", "utf-8")
    env_file = secrets / "site.env"
    env_file.write_text(
        f"AAESTRO_SITE_REPO={DOCKER_DIR.parents[1]}\n"
        f"AAESTRO_SITE_SECRETS={secrets}\n"
        "AAESTRO_SITE_DOCKER_GID=999\n",
        "utf-8",
    )
    return env_file


def compose_config(path: Path, env_file: Path | None) -> subprocess.CompletedProcess[str]:
    """사이트는 `-q` 로 — 해석된 env 값이 출력에 실리지 않게.

    셸의 AAESTRO_SITE_* 는 빼고 CI 와 같은 조건으로 돈다.
    """
    command = ["docker", "compose", "-f", str(path), "config"]
    if env_file is not None:
        command[2:2] = ["--env-file", str(env_file)]
        command.append("-q")
    environ = {k: v for k, v in os.environ.items() if not k.startswith("AAESTRO_SITE_")}
    return subprocess.run(  # noqa: S603 — 고정 인자, 셸 없음
        command,
        capture_output=True,
        text=True,
        check=False,
        env=environ,
    )
