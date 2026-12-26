"""Hot reload in a real agent container (#274).

단위 테스트는 조립과 교체를 본다. 여기서는 **떠 있는 컨테이너**의 모듈 선언을 바꾸고
``POST /v1/reload`` 를 부른 뒤, 재시작 없이 AgentCard 의 skill 목록이 바뀌는지 본다. card 는
실제로 로드된 도구에서 만들어지므로(03 AgentCard 1) 모델 호출 없이 리로드를 관찰할 수 있다.

마운트는 배포가 계산하는 것 그대로다 (``DeploymentManager._mounts``) — 선언 디렉토리와, 선언한
모듈 ref 의 버전 디렉토리 하나씩 (#435). 모듈은 **디렉토리**로 건다 — 단일 파일 바인드는
원자적 교체를 반영하지 못한다(#275).
"""

from __future__ import annotations

import json
import shutil
import subprocess
import time
import urllib.error
import urllib.request
import uuid
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from aaestro.authoring import Author
from aaestro.catalog import Catalog
from aaestro.core.manifest import MANIFEST_ENV
from aaestro.runtime.deployments import (
    MANIFEST_MOUNT_PATH,
    DeploymentManager,
    InMemoryDeploymentStore,
)
from tests.fixtures.keys import RESEARCHER

REPO_ROOT = Path(__file__).resolve().parents[3]
TOKEN = "reload-test-token"  # noqa: S105 — 테스트 전용
READY_TIMEOUT_S = 60.0


def docker(*args: str, check: bool = True) -> str:
    result = subprocess.run(  # noqa: S603
        ["docker", *args],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,
        timeout=900,
    )
    if check and result.returncode != 0:
        raise AssertionError(f"docker {' '.join(args)} failed: {result.stderr}")
    return result.stdout.strip()


def docker_available() -> bool:
    if shutil.which("docker") is None:
        return False
    return subprocess.run(["docker", "info"], capture_output=True, check=False).returncode == 0  # noqa: S603, S607


pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not docker_available(), reason="docker daemon unavailable"),
]


@pytest.fixture
def app_dir(tmp_path: Path) -> Path:
    """호스트 쪽 작업 공간 — researcher 선언과 모듈 사본. 호스트에서 고칠 수 있다."""
    app = tmp_path / "app"
    shutil.copytree(
        REPO_ROOT / "modules", app / "modules", ignore=shutil.ignore_patterns("__pycache__")
    )
    manifest = yaml.safe_load(
        (REPO_ROOT / "agents" / RESEARCHER / "manifest.yaml").read_text("utf-8")
    )
    manifest["spec"].pop("memory", None)
    manifest["spec"]["a2a"] = {"enabled": False}
    (app / "agents" / RESEARCHER).mkdir(parents=True)
    (app / "agents" / RESEARCHER / "manifest.yaml").write_text(
        yaml.safe_dump(manifest), encoding="utf-8"
    )
    for name in ("graphs", "groups"):
        (app / name).mkdir()
    for path in [app, *app.rglob("*")]:
        path.chmod(0o755 if path.is_dir() else 0o644)
    return app


@pytest.fixture
def agent(base_image: str, app_dir: Path) -> Iterator[tuple[str, int]]:
    catalog = Catalog.under(app_dir)
    manager = DeploymentManager(
        catalog=catalog,
        author=Author(catalog=catalog),
        launcher=SimpleNamespace(groups=None, deployer_of=None, user_limits=None),  # type: ignore[arg-type]
        store=InMemoryDeploymentStore(),
    )
    flags: list[str] = []
    for mount in manager._mounts(catalog.agent(RESEARCHER), "dep-reload"):  # noqa: SLF001
        flags += ["--mount", f"type=bind,src={mount['name']},dst={mount['mount_path']},readonly"]
    name = f"aaestro-reload-{uuid.uuid4().hex[:8]}"
    container = docker(
        "run",
        "-d",
        "--name",
        name,
        "--read-only",
        "--cap-drop=ALL",
        "--pids-limit=256",
        "--tmpfs=/tmp",
        "--tmpfs=/workspace",
        *flags,
        "-e",
        f"{MANIFEST_ENV}={MANIFEST_MOUNT_PATH}",
        "-e",
        f"AAESTRO_AGENT_TOKEN={TOKEN}",
        "-e",
        "ANTHROPIC_API_KEY=test-key-not-used",
        "-e",
        "SEARCH_API_KEY=test-key-not-used",
        "-P",
        base_image,
    )
    try:
        port = int(docker("port", container, "8080/tcp").rsplit(":", 1)[-1])
        yield container, port
    finally:
        logs = docker("logs", container, check=False)
        docker("rm", "-f", container, check=False)
        print(logs[-2000:])


def call(port: int, method: str, path: str) -> dict:
    request = urllib.request.Request(  # noqa: S310 — 루프백 고정 URL
        f"http://127.0.0.1:{port}{path}",
        method=method,
        data=b"" if method == "POST" else None,
        headers={"Authorization": f"Bearer {TOKEN}"},
    )
    with urllib.request.urlopen(request, timeout=10) as response:  # noqa: S310
        result: dict = json.loads(response.read())
        return result


def wait_ready(port: int) -> None:
    deadline = time.monotonic() + READY_TIMEOUT_S
    while time.monotonic() < deadline:
        try:
            call(port, "GET", "/v1/health")
            return
        except (urllib.error.URLError, OSError):
            time.sleep(1)
    raise AssertionError("agentd never answered /v1/health")


def skill_names(card: dict) -> set[str]:
    return {skill.get("name", "") for skill in card.get("skills", [])}


def _add_skill(declaration: Path, name: str) -> str:
    document = yaml.safe_load(declaration.read_text(encoding="utf-8"))
    document["spec"]["skills"].append(
        {
            "name": name,
            "entrypoint": "skills.search:search",
            "description": "리로드 확인용으로 더한 skill",
            "timeout_s": 30,
        }
    )
    return yaml.safe_dump(document)


def test_reload_picks_up_module_edits_in_the_version_mount_without_a_restart(agent, app_dir):
    """02 Hot Reload — 버전 디렉토리 안의 그 자리 수정과 원자적 파일 교체를 리로드가 반영한다."""
    container, port = agent
    wait_ready(port)
    started = docker("inspect", "-f", "{{.State.StartedAt}}", container)
    before = skill_names(call(port, "GET", "/v1/card"))
    assert not any("search_" in name for name in before), before
    declaration = app_dir / "modules" / "skillsets" / "web-search" / "0.2.0" / "skillset.yaml"

    # 1. 그 자리 수정 — 같은 파일 (같은 inode) 을 다시 쓴다
    with declaration.open("r+", encoding="utf-8") as handle:
        text = _add_skill(declaration, "search_in_place")
        handle.seek(0)
        handle.write(text)
        handle.truncate()
    acknowledged = call(port, "POST", "/v1/reload")
    after_edit = skill_names(call(port, "GET", "/v1/card"))

    assert acknowledged["status"] == "reloaded"
    assert any("search_in_place" in name for name in after_edit), after_edit

    # 2. 버전 디렉토리 안의 원자적 파일 교체 — 임시 파일을 rename 으로 덮는다
    staged = declaration.with_suffix(".staged")
    staged.write_text(_add_skill(declaration, "search_again"), encoding="utf-8")
    staged.chmod(0o644)
    staged.replace(declaration)
    call(port, "POST", "/v1/reload")
    after_replace = skill_names(call(port, "GET", "/v1/card"))

    assert any("search_again" in name for name in after_replace), after_replace
    assert docker("inspect", "-f", "{{.State.StartedAt}}", container) == started, (
        "컨테이너가 재시작됐다"
    )
