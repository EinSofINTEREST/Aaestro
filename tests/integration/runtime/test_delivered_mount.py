"""Delivered originals reach the container read-only (#372).

오케스트레이터가 호스트에 쓴 전달 원문을 배포가 계산한 마운트 그대로 컨테이너에 건다 — 다른 uid 로
읽히고, 컨테이너 안에서는 쓰지 못해야 한다.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import uuid
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace

import pytest

from aaestro.artifacts.delivery import DELIVERED_FILE_MODE, delivered_root
from aaestro.authoring import Author
from aaestro.catalog import Catalog
from aaestro.runtime.deployments import (
    DELIVERED_MOUNT_PATH,
    DeploymentManager,
    InMemoryDeploymentStore,
)
from aaestro.runtime.spec import DEFAULT_BASE_IMAGE
from tests.fixtures.keys import CLAUDE_CODE

REPO_ROOT = Path(__file__).resolve().parents[3]
FOREIGN_UID = "4242:4242"
"""control plane 과 다른 uid — 같은 uid 면 0700 디렉토리도 읽혀 회귀를 못 본다."""
DEPLOYMENT = "dep-delivered"

pytestmark = pytest.mark.integration


def docker(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(  # noqa: S603
        ["docker", *args],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,
        timeout=300,
    )
    if check and result.returncode != 0:
        raise AssertionError(f"docker {' '.join(args)} failed: {result.stderr}")
    return result


@pytest.fixture
def image() -> str:
    """이미 있는 base 이미지 — 이 시험은 굽지 않는다."""
    if docker("image", "inspect", DEFAULT_BASE_IMAGE, check=False).returncode != 0:
        pytest.skip(f"{DEFAULT_BASE_IMAGE} is not built")
    return DEFAULT_BASE_IMAGE


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    for name in ("agents", "graphs", "groups", "modules"):
        shutil.copytree(REPO_ROOT / name, root / name, ignore=shutil.ignore_patterns("__pycache__"))
    for path in [root, *root.rglob("*")]:
        path.chmod(0o755 if path.is_dir() else 0o644)
    return root


@pytest.fixture
def container(workspace: Path, tmp_path: Path, image: str) -> Iterator[tuple[str, Path]]:
    """배포가 계산하는 마운트 그대로 — 쓰기 가능 여부도 마운트의 ``read_only`` 를 따른다."""
    state_root = tmp_path / "state"
    catalog = Catalog.under(workspace)
    manager = DeploymentManager(
        catalog=catalog,
        author=Author(catalog=catalog),
        launcher=SimpleNamespace(groups=None, deployer_of=None, user_limits=None),  # type: ignore[arg-type]
        store=InMemoryDeploymentStore(),
        state_artifact_root=state_root,
    )
    previous = os.umask(0o077)
    try:
        mounts = manager._mounts(catalog.agent(CLAUDE_CODE), DEPLOYMENT)  # noqa: SLF001
    finally:
        os.umask(previous)
    flags: list[str] = []
    for mount in mounts:
        readonly = ",readonly" if mount["read_only"] else ""
        flags += ["--mount", f"type=bind,src={mount['name']},dst={mount['mount_path']}{readonly}"]
    name = f"aaestro-delivered-{uuid.uuid4().hex[:8]}"
    docker(
        "run",
        "-d",
        "--name",
        name,
        "--read-only",
        "--cap-drop=ALL",
        "--user",
        FOREIGN_UID,
        *flags,
        "--entrypoint",
        "sleep",
        image,
        "infinity",
    )
    try:
        yield name, delivered_root(state_root.resolve(), DEPLOYMENT, CLAUDE_CODE)
    finally:
        docker("rm", "-f", name, check=False)


def test_a_delivered_original_is_readable_but_not_writable_in_the_container(container):
    name, host_dir = container
    original = host_dir / "orchestrator--delivered" / "abc"
    original.parent.mkdir(parents=True)
    original.parent.chmod(0o755)
    original.write_text("the original", encoding="utf-8")
    original.chmod(DELIVERED_FILE_MODE)

    read = docker("exec", name, "cat", f"{DELIVERED_MOUNT_PATH}/orchestrator--delivered/abc")
    write = docker(
        "exec", name, "sh", "-c", f"echo x > {DELIVERED_MOUNT_PATH}/planted", check=False
    )

    assert read.stdout == "the original"
    assert write.returncode != 0
    assert "Read-only file system" in write.stderr
    assert not (host_dir / "planted").exists()
