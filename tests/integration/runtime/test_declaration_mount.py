"""Declaration mounts follow atomic replacement (#275).

배포는 선언을 읽기 전용으로 컨테이너에 건다. 저작 경로는 매니페스트를 임시 파일에 쓰고
rename 으로 교체한다. **파일 하나**를 바인드하면 그 교체가 떠 있는 컨테이너에 보이지 않는다 —
바인드는 inode 에 묶인다. 배포가 실제로 만드는 마운트로 컨테이너를 띄우고, 실제 저작 경로로
교체한 뒤 컨테이너 안에서 새 내용이 보이는지 본다.

모듈은 선언한 ref 의 버전 디렉토리만 걸린다 (#435) — 선언하지 않은 모듈은 컨테이너에 없다.
"""

from __future__ import annotations

import shutil
import subprocess
import uuid
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from aaestro.authoring import Author
from aaestro.catalog import Catalog
from aaestro.core.manifest import AgentManifest
from aaestro.runtime.deployments import (
    MANIFEST_MOUNT_PATH,
    DeploymentManager,
    InMemoryDeploymentStore,
)
from tests.fixtures.keys import CLAUDE_CODE

REPO_ROOT = Path(__file__).resolve().parents[3]
FOREIGN_UID = "4242:4242"
"""control plane 과 다른 uid — 같은 uid 면 0600 으로 교체된 파일도 읽혀 회귀를 못 본다."""


def docker(*args: str, check: bool = True) -> str:
    result = subprocess.run(  # noqa: S603
        ["docker", *args],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,
        timeout=300,
    )
    if check and result.returncode != 0:
        raise AssertionError(f"docker {' '.join(args)} failed: {result.stderr}")
    return result.stdout.strip()


pytestmark = pytest.mark.integration


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    for name in ("agents", "graphs", "groups", "modules"):
        shutil.copytree(REPO_ROOT / name, root / name, ignore=shutil.ignore_patterns("__pycache__"))
    for path in [root, *root.rglob("*")]:
        path.chmod(0o755 if path.is_dir() else 0o644)
    return root


DECLARED = {
    "promptsets/claude-code@0.1.0",
    "skillpacks/docs@1.0.0",
    "skillsets/run-notes@0.1.0",
}
"""마운트할 매니페스트가 선언하는 모듈 — 저장소 modules/ 의 나머지는 선언 밖이다."""


def declared_manifest(catalog: Catalog) -> AgentManifest:
    """claude-code 매니페스트에 skillpack · skillset 을 더 선언한 것 (마운트 계산용)."""
    document = catalog.agent(CLAUDE_CODE).model_dump(mode="json", by_alias=True, exclude_none=True)
    document["spec"]["skillpacks"] = [{"ref": "skillpacks/docs@1.0.0"}]
    document["spec"]["skillsets"] = [{"ref": "skillsets/run-notes@0.1.0"}]
    return AgentManifest.model_validate(document)


@pytest.fixture
def container(workspace: Path, base_image: str) -> Iterator[str]:
    """배포가 계산하는 마운트 그대로 — 손으로 쓴 마운트는 배포와 어긋날 수 있다."""
    catalog = Catalog.under(workspace)
    manager = DeploymentManager(
        catalog=catalog,
        author=Author(catalog=catalog),
        launcher=SimpleNamespace(groups=None, deployer_of=None, user_limits=None),  # type: ignore[arg-type]
        store=InMemoryDeploymentStore(),
    )
    flags: list[str] = []
    manifest = declared_manifest(catalog)
    for mount in manager._mounts(manifest, "dep-mount"):  # noqa: SLF001 — 실제 마운트 계산
        flags += ["--mount", f"type=bind,src={mount['name']},dst={mount['mount_path']},readonly"]
    name = f"aaestro-mount-{uuid.uuid4().hex[:8]}"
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
        base_image,
        "infinity",
    )
    try:
        yield name
    finally:
        docker("rm", "-f", name, check=False)


def test_an_atomically_replaced_manifest_is_visible_in_the_running_container(workspace, container):
    catalog = Catalog.under(workspace)
    before = yaml.safe_load(docker("exec", container, "cat", MANIFEST_MOUNT_PATH))

    # 실제 저작 경로 — 임시 파일에 쓰고 rename 으로 교체한다
    document = catalog.agent(CLAUDE_CODE).model_dump(mode="json", by_alias=True, exclude_none=True)
    document["metadata"]["version"] = "9.9.9"
    document["metadata"]["description"] = "replaced while the container runs"
    Author(catalog=catalog).save_agent(CLAUDE_CODE, AgentManifest.model_validate(document))

    after = yaml.safe_load(docker("exec", container, "cat", MANIFEST_MOUNT_PATH))

    assert before["metadata"]["version"] != "9.9.9"
    assert after["metadata"]["version"] == "9.9.9"
    assert after["metadata"]["description"] == "replaced while the container runs"


def test_only_the_declared_module_versions_are_in_the_container(workspace, container):
    """#435 — 다른 모듈 · 다른 종류 (memorysets · decisionsets) 는 컨테이너에 보이지 않는다."""
    listed = docker("exec", container, "find", "/app/modules", "-mindepth", "3", "-maxdepth", "3")
    seen = {
        f"{kind}/{name}@{version}"
        for kind, name, version in (
            line.removeprefix("/app/modules/").split("/") for line in listed.splitlines()
        )
    }
    assert seen == DECLARED
    assert (workspace / "modules" / "memorysets").is_dir(), "선언 밖의 모듈은 호스트에 있다"


def test_an_in_place_module_edit_is_visible_in_the_container(workspace, container):
    """버전 디렉토리 안의 파일 수정 · 원자적 파일 교체가 바인드로 보인다 (리로드 자체는
    tests/integration/agentd/test_reload_container.py)."""
    version = workspace / "modules" / "promptsets" / "claude-code" / "0.1.0"
    target = next(p for p in sorted((version / "templates").iterdir()) if p.is_file())
    inside = f"/app/modules/promptsets/claude-code/0.1.0/templates/{target.name}"
    target.write_text("edited in place\n", encoding="utf-8")
    assert docker("exec", container, "cat", inside) == "edited in place"

    staged = target.with_name(f".{target.name}.tmp")
    staged.write_text("replaced by rename\n", encoding="utf-8")
    staged.chmod(0o644)
    staged.replace(target)
    assert docker("exec", container, "cat", inside) == "replaced by rename"


def test_a_replaced_version_directory_is_not_visible_until_redeploy(workspace, container):
    """02 Hot Reload — 버전 디렉토리를 통째로 갈아 끼우면 바인드는 옛 디렉토리를 계속 보인다.

    알려진 동작이다 (#435): 그 경우 재배포한다. 이 동작이 바뀌면 규약 문장도 바꾼다.
    """
    version = workspace / "modules" / "skillsets" / "run-notes" / "0.1.0"
    inside = "/app/modules/skillsets/run-notes/0.1.0/marker.txt"
    staged = version.with_name("0.1.0.new")
    shutil.copytree(version, staged)
    (staged / "marker.txt").write_text("new directory\n", encoding="utf-8")
    for path in [staged, *staged.rglob("*")]:
        path.chmod(0o755 if path.is_dir() else 0o644)
    version.rename(version.with_name("0.1.0.old"))
    staged.rename(version)

    listed = docker("exec", container, "ls", "-A", inside.rsplit("/", 1)[0]).split()
    assert "marker.txt" not in listed, "옛 디렉토리를 보인다 — 재배포 전까지"
    assert "marker.txt" in {p.name for p in version.iterdir()}


def test_skill_view_reads_a_declared_pack_from_the_version_mount(container):
    """#1025 — 새 배치에서도 agentd 의 registry 해석 · skill_view 가 그대로 통한다."""
    script = (
        "from pathlib import Path\n"
        "from aaestro.modules.registry import ModuleRegistry\n"
        "from aaestro.modules.skillpack import SkillpackLoader\n"
        "from aaestro.modules.skill_view import run_skill_view\n"
        "pack = SkillpackLoader(ModuleRegistry.under(Path('/app'))).load('skillpacks/docs@1.0.0')\n"
        "out = run_skill_view([pack], {'name': 'changelog-entry',"
        " 'path': 'references/CATEGORIES.md'})\n"
        "print(out['total_chars'] > 0, out['path'])\n"
    )
    assert docker("exec", container, "python", "-c", script) == ("True references/CATEGORIES.md")
