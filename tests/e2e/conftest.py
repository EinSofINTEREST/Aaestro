"""Shared scaffolding for the end-to-end suite.

컨트롤 플레인과 compose 스택을 띄우는 픽스처는 여러 E2E 모듈이 함께 쓴다 — 모듈 사이에서
픽스처를 import 하면 이름이 겹쳐 조용히 가려지므로 여기에 둔다.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml

from tests.e2e.test_stack import COMPOSE_FILE, compose_up, docker, fetch
from tests.fixtures.keys import CLAUDE_CODE, PLANNER, RESEARCH_PIPELINE, RESEARCHER, WRITER

REPO_ROOT = Path(__file__).resolve().parents[2]
CONTROL_PORT = 18702
CONTROL_TOKEN = "e2e-control-token"  # noqa: S105
METRICS_PORT = 19702
NETWORK = "aaestro-e2e-net"
GRAPH = RESEARCH_PIPELINE
AGENTS = (PLANNER, RESEARCHER, WRITER)
DEADLINE_S = 120.0
# 레지스트리 모드 plane 과 Memory Service 가 공유하는 강제 지점 자격 (e2e 고정 값)
ENFORCER_TOKEN = "e2e-enforcer-token"  # noqa: S105
HEADERS = {"Authorization": f"Bearer {CONTROL_TOKEN}"}


def until(predicate, *, what: str, timeout_s: float = DEADLINE_S):
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        result = predicate()
        if result:
            return result
        time.sleep(1.0)
    raise AssertionError(f"{what} did not happen within {timeout_s}s")


def _registry_settings(directory: Path) -> dict[str, Any]:
    """레지스트리 모드 — Memory Service 컨테이너가 호스트의 plane 에 닿는다 (09)."""
    return {
        "control_host": "0.0.0.0",  # noqa: S104
        "access_store": str(directory / "access.db"),
        "access_enforcer_token": ENFORCER_TOKEN,
        "access_agent_url": f"http://host.docker.internal:{CONTROL_PORT}",
    }


def write_secrets(directory: Path) -> Path:
    """E2E secret 원천 (files) — 저장소 밖 형제 디렉토리, 소유자만 쓰는 권한.

    키의 스코프는 저장소 선언을 따른다: global 목록의 키는 ``global/``, research 그룹 목록의
    키는 ``groups/research/``.
    """
    root = directory.with_name(f"{directory.name}-secrets")
    for scope, key, value in (
        ("global", "ANTHROPIC_API_KEY", "e2e-fake-key"),
        ("groups/research", "SEARCH_API_KEY", "e2e-search-key"),
        # claude-code 는 구독 토큰을 local 스코프로 받는다 (#1099) — 대역 값이다
        (f"agents/{CLAUDE_CODE}", "CLAUDE_CODE_OAUTH_TOKEN", "e2e-fake-oauth-token"),
    ):
        folder = root / scope
        folder.mkdir(parents=True, exist_ok=True)
        (folder / key).write_text(value, encoding="utf-8")
        (folder / key).chmod(0o600)
        for path in (folder, *folder.parents):
            path.chmod(0o700)
            if path == root:
                break
    return root


def write_config(
    directory: Path,
    *,
    agent_env: dict[str, str] | None = None,
    orchestrator: dict[str, Any] | None = None,
    registry: bool = True,
) -> Path:
    """E2E control plane 설정.

    ``registry=False`` 는 레지스트리 없는 토큰 모드 plane 이다 — 그 A2A 는 ``start_plane`` 의 env 에
    ``AAESTRO_ALLOW_A2A_TOKEN_MODE=1`` 을 줘야 배포된다 (#415).

    재료·빌드 스토어를 **항상** 켠다 (#266): 켜 두면 배포 게이트가 모든 배포 앞에 선다.
    재료가 없는 레퍼런스 에이전트가 그대로 배포되는 것이 곧 declarative 회귀 확인이다.
    """
    (directory / "e2e.yaml").write_text(
        yaml.safe_dump(
            {
                "runtime": {
                    # 대역 provider 와 Memory Service 가 사는 네트워크에 세운다
                    "network": NETWORK,
                    "agent_env": {
                        "ANTHROPIC_BASE_URL": "http://fake-provider:8000",
                        **(agent_env or {}),
                    },
                    "health_check": {"interval_s": 3, "timeout_s": 2},
                    # 레거시 env 원천 대신 files 원천 (#894)
                    "secrets": {"source": "files", "dir": str(write_secrets(directory))},
                },
                "orchestrator": {
                    "run_store": str(directory / "runs.db"),
                    "deployment_store": str(directory / "deployments.db"),
                    "material_store": str(directory / "materials.db"),
                    "build_store": str(directory / "builds.db"),
                    "control_port": CONTROL_PORT,
                    "control_token": CONTROL_TOKEN,
                    **(_registry_settings(directory) if registry else {}),
                    **(orchestrator or {}),
                },
            }
        ),
        encoding="utf-8",
    )
    return directory


def start_plane(config_dir: Path, *, env: dict[str, str] | None = None) -> subprocess.Popen[str]:
    return subprocess.Popen(  # noqa: S603
        [sys.executable, "-m", "aaestro.orchestrator"],
        cwd=REPO_ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        env={
            **os.environ,
            "AAESTRO_ENV": "e2e",
            "AAESTRO_CONFIG_DIR": str(config_dir),
            "AAESTRO_REPO_ROOT": str(REPO_ROOT),
            "AAESTRO_METRICS_PORT": str(METRICS_PORT),
            "AAESTRO_MEMORY_URL": "http://memory-service:8090",
            **(env or {}),
        },
    )


def stop(process: subprocess.Popen[str]) -> None:
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=30)
        except subprocess.TimeoutExpired:  # pragma: no cover - 방어
            process.kill()


def container_healthy(name: str) -> bool:
    return docker("inspect", "-f", "{{.State.Health.Status}}", name, check=False) == "healthy"


def plane_url() -> str:
    return f"http://127.0.0.1:{CONTROL_PORT}"


def plane_healthy() -> bool:
    try:
        return fetch(f"{plane_url()}/v1/health")["status"] == "ok"
    except Exception:  # noqa: BLE001 — 아직 안 떴다
        return False


def unnamed(document: dict[str, Any]) -> dict[str, Any]:
    """만들기 라우트 본문 — 선언 키는 서버가 발급하므로 metadata.name 을 뺀다 (#1133)."""
    metadata = {k: v for k, v in document["metadata"].items() if k != "name"}
    return {**document, "metadata": metadata}


def api(method: str, path: str, body: dict[str, Any] | None = None) -> tuple[int, Any]:
    """control plane 호출 — 4xx 도 본문과 함께 돌려준다 (거절 사유를 검증한다)."""
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(  # noqa: S310
        f"{plane_url()}{path}",
        data=data,
        method=method,
        headers={**HEADERS, "content-type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=DEADLINE_S) as response:  # noqa: S310
            raw = response.read()
            payload = json.loads(raw) if raw else None  # 204 는 본문이 없다
            if method == "POST" and path == "/v1/deployments" and payload:
                KNOWN_DEPLOYMENTS.add(payload["deployment_id"])
                CREATED_DEPLOYMENTS.add(payload["deployment_id"])
            return response.status, payload
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read() or b"null")


# 이 테스트 프로세스의 control plane 이 아는 배포 — 같은 daemon 을 다른 세션도 쓰므로 컨테이너는
# 이름이 아니라 이 배포들의 라벨로만 좁힌다 (#476). 응답으로 받은 id 와 목록 API 로 채운다
KNOWN_DEPLOYMENTS: set[str] = set()
# 이 세션이 `POST /v1/deployments` 로 만든 배포만 — 지우는 정리는 이것만 쓴다. 목록 API 의 id 는
# 같은 포트에 답한 다른 세션의 plane 것일 수 있다
CREATED_DEPLOYMENTS: set[str] = set()


def known_deployments() -> set[str]:
    try:
        status, listed = api("GET", "/v1/deployments")
    except Exception:  # noqa: BLE001 — plane 이 내려간 뒤 (정리) 에는 기억한 id 만 쓴다
        return KNOWN_DEPLOYMENTS
    if status == 200:
        KNOWN_DEPLOYMENTS.update(item["deployment_id"] for item in listed["items"])
    return KNOWN_DEPLOYMENTS


def _ps(*filters: str) -> list[tuple[str, str, str]]:
    """(이름, 상태, 배포 id) — 에이전트 레플리카 컨테이너만 (사이드카는 뺀다)."""
    fmt = '{{.Names}}\t{{.Status}}\t{{.Label "aaestro.deployment"}}\t{{.Label "aaestro.role"}}'
    args = ["ps", "-a", "--format", fmt, "--filter", "label=aaestro.agent"]
    for item in filters:
        args += ["--filter", item]
    # docker() 가 끝의 탭을 깎으므로 빈 라벨은 필드가 모자란 줄로 온다
    rows = [(line.split("\t") + ["", ""])[:4] for line in docker(*args).splitlines()]
    return [(name, status, dep) for name, status, dep, role in rows if role != "mcp-sidecar"]


def deployed_containers() -> dict[str, str]:
    """이 control plane 의 배포가 띄운 에이전트 컨테이너 — 이름 → 상태.

    다른 배포 · 다른 세션의 컨테이너와 compose 의 `aaestro-e2e-*` 는 포함하지 않는다.
    """
    known = known_deployments()
    return {name: status for name, status, dep in _ps() if dep in known}


def agent_containers(
    agent: str, *, deployment: str | None = None, running: bool = False
) -> list[str]:
    """에이전트의 컨테이너 이름들 — 배포를 주면 그 배포로, 아니면 이 plane 의 배포들로 좁힌다."""
    wanted = {deployment} if deployment else known_deployments()
    filters = [f"label=aaestro.agent={agent}", *(["status=running"] if running else [])]
    return [name for name, _, dep in _ps(*filters) if dep in wanted]


def agent_container(agent: str, replica: int = 0, *, deployment: str | None = None) -> str:
    """실행 중인 에이전트 레플리카의 컨테이너 이름 — 하나여야 한다."""
    wanted = {deployment} if deployment else known_deployments()
    filters = [
        f"label=aaestro.agent={agent}",
        f"label=aaestro.replica={replica}",
        "status=running",
    ]
    names = [name for name, _, dep in _ps(*filters) if dep in wanted]
    assert len(names) == 1, f"{agent}-{replica}: expected one running container, found {names}"
    return names[0]


@pytest.fixture(scope="module")
def stack() -> Iterator[None]:
    compose_up()
    try:
        yield
    finally:
        for name in deployed_containers():
            docker("rm", "-f", name, check=False)
        docker("compose", "-f", str(COMPOSE_FILE), "down", "-v", check=False)


@pytest.fixture
def plane(stack, tmp_path) -> Iterator[dict[str, Any]]:
    config_dir = write_config(tmp_path)
    process = start_plane(config_dir)
    state = {"process": process, "config_dir": config_dir}
    try:
        until(plane_healthy, what="control plane health")
        yield state
    finally:
        stop(state["process"])
        for name in deployed_containers():
            docker("rm", "-f", name, check=False)
