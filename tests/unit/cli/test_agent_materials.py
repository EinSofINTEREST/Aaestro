"""`agent-push` / `agent-build` — 재료를 스토어에 넣고 굽는 CLI (#266).

저장소에서 `agents/claude-code/src/` 를 지우면 재료를 스토어에 되돌리는 **반복 가능한**
경로가 필요하다. 손으로 JSON 을 만들어 curl 하는 것은 경로가 아니다.

실제 control plane 을 loopback 에 띄운다 — 재료 검증과 빌드 제출이 서버 쪽에 있으므로
대역으로 치환하면 CLI 가 무엇을 보내는지만 보고, 서버가 받아들이는지는 못 본다.
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import pytest
import uvicorn
import yaml

from aaestro.authoring import Author
from aaestro.catalog import Catalog
from aaestro.cli import main as cli
from aaestro.cli.main import main, read_materials
from aaestro.core.errors import AaestroError, ErrorCode
from aaestro.core.identifiers import is_ulid
from aaestro.materials import InMemoryMaterialStore
from aaestro.orchestrator.control import create_app
from aaestro.orchestrator.runstore import InMemoryRunStore
from aaestro.runtime.images import ImageBuilder, InMemoryBuildStore
from tests.fixtures.fake_docker import FakeDockerClient
from tests.unit.runtime.test_images import CUSTOM


def write(path: Path, document: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    write(
        root / "modules" / "promptsets" / "solo" / "0.1.0" / "promptset.yaml",
        {
            "apiVersion": "aaestro/v1",
            "kind": "Promptset",
            "metadata": {"name": "solo", "version": "0.1.0"},
            "spec": {
                "engine": "jinja2",
                "templates": {"default": {"file": "t.j2"}, "system": {"file": "t.j2"}},
            },
        },
    )
    write(
        root / "agents" / CUSTOM / "manifest.yaml",
        {
            "apiVersion": "aaestro/v1",
            "kind": "Agent",
            "metadata": {"name": CUSTOM, "version": "0.1.0"},
            "spec": {
                "model": {"provider": "anthropic", "name": "claude-sonnet-5"},
                "promptset": {"ref": "promptsets/solo@0.1.0"},
            },
        },
    )
    for name in ("graphs", "groups"):
        (root / name).mkdir()
    return root


@pytest.fixture
def docker() -> FakeDockerClient:
    return FakeDockerClient()


@pytest.fixture
def served(workspace, docker, monkeypatch):
    """재료 스토어와 빌더가 붙은 control plane — CLI 의 동기 httpx 가 실제로 닿는다."""
    monkeypatch.setattr(cli, "BUILD_POLL_S", 0.02)
    catalog = Catalog.under(workspace)
    author = Author(catalog=catalog, materials=InMemoryMaterialStore())
    builder = ImageBuilder(
        catalog=catalog,
        materials=author.materials,
        builds=InMemoryBuildStore(),
        client=docker,
        workspace=workspace.parent / "work",
    )
    app = create_app(InMemoryRunStore(), catalog=catalog, author=author, builder=builder)
    # 운영 진입점과 같이 log_config=None — 기본 설정은 uvicorn 로거의 propagate 를 끄고
    # 프로세스에 남아 뒤 테스트의 로그 브리지를 비켜 간다 (#420)
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning", log_config=None)
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 10
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.02)
        assert server.started, "control plane did not start"
        port = server.servers[0].sockets[0].getsockname()[1]
        yield author, f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=10)


@pytest.fixture
def materials(tmp_path: Path) -> Path:
    directory = tmp_path / "materials"
    (directory / "src").mkdir(parents=True)
    (directory / "src" / "agent.py").write_text("MARK = 'seeded'\n", encoding="utf-8")
    (directory / "src" / "__pycache__").mkdir()
    (directory / "src" / "__pycache__" / "agent.cpython-312.pyc").write_bytes(b"\x00\xff")
    return directory


def out_json(capsys) -> dict:
    return json.loads(capsys.readouterr().out)


# --- 디렉토리 → 재료 -------------------------------------------------------------


def test_a_directory_becomes_context_relative_files(materials):
    """캐시는 싣지 않는다 — 재료는 소스다. 안 거르면 바이너리에서 실패한다."""
    assert read_materials(materials) == {"src/agent.py": "MARK = 'seeded'\n"}


def test_a_binary_file_is_refused_with_its_path(materials):
    (materials / "src" / "blob.bin").write_bytes(b"\x00\xff\xfe")

    with pytest.raises(AaestroError) as exc_info:
        read_materials(materials)

    assert exc_info.value.code == ErrorCode.VAL_002
    assert exc_info.value.details == {"path": "src/blob.bin"}


@pytest.mark.parametrize("target_kind", ["file", "directory"])
def test_a_symbolic_link_is_refused_instead_of_followed(materials, tmp_path, target_kind):
    """링크를 따라가면 디렉토리 밖의 자격증명이 재료로 올라간다 (CWE-59)."""
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "credentials").write_text("SECRET=1\n", encoding="utf-8")
    target = outside / "credentials" if target_kind == "file" else outside
    (materials / "src" / "linked").symlink_to(target)

    with pytest.raises(AaestroError) as exc_info:
        read_materials(materials)

    assert exc_info.value.code == ErrorCode.VAL_002
    assert exc_info.value.details == {"path": "src/linked"}


# --- CLI 표면 -------------------------------------------------------------------


def test_push_stores_the_materials(served, materials, capsys):
    author, url = served

    code = main(["--json", "agent-push", CUSTOM, str(materials), "--control-url", url])

    assert code == 0, capsys.readouterr()
    assert out_json(capsys) == {"agent": CUSTOM, "version": "0.1.0", "files": ["src/agent.py"]}
    assert dict(author.read_materials(CUSTOM).files) == {"src/agent.py": "MARK = 'seeded'\n"}


def test_pushing_the_same_materials_twice_succeeds(served, materials, capsys):
    """시드는 여러 번 돈다 — 두 번째가 실패하면 스크립트가 멈춘다."""
    _, url = served
    argv = ["--json", "agent-push", CUSTOM, str(materials), "--control-url", url]

    assert main(argv) == 0
    assert main(argv) == 0


def test_build_wait_reports_the_baked_image(served, materials, docker, capsys):
    _, url = served
    main(["agent-push", CUSTOM, str(materials), "--control-url", url])
    capsys.readouterr()

    code = main(["--json", "agent-build", CUSTOM, "--wait", "--control-url", url])

    assert code == 0
    body = out_json(capsys)
    assert body["status"] == "built"
    assert body["image"] == f"aaestro/agent-{CUSTOM}:0.1.0"
    assert docker.contexts[0]["src/agent.py"] == "MARK = 'seeded'\n"


def test_a_failed_build_exits_nonzero_with_its_error(served, materials, capsys, monkeypatch):
    """배포 게이트가 막기 전에 여기서 알아야 한다 — 0 으로 끝나면 스크립트가 배포로 넘어간다."""
    _, url = served
    main(["agent-push", CUSTOM, str(materials), "--control-url", url])
    capsys.readouterr()
    monkeypatch.setattr(FakeDockerClient, "build", _explode)

    code = main(["--json", "agent-build", CUSTOM, "--wait", "--control-url", url])

    assert code == 1
    body = out_json(capsys)
    assert body["status"] == "failed"
    assert "no space left" in body["error"]


def test_building_without_materials_exits_nonzero(served, capsys):
    _, url = served

    code = main(["--json", "agent-build", CUSTOM, "--control-url", url])

    assert code == 1
    assert out_json(capsys)["status"] == "failed"


def _explode(self, context: str, tag: str, *, buildargs=None) -> str:
    raise RuntimeError("no space left on device")


def test_a_refusal_keeps_the_command_status_and_the_server_code(served, capsys):
    """세부의 HTTP 상태가 `status: failed` 를 덮으면 스크립트가 실패를 못 읽는다.

    코드를 전부 한 값으로 뭉개면 "재료 없음(VAL_002)" 과 "이미 굽는 중(RT_011)" 이 같아
    보인다 — 둘의 조치는 정반대다.
    """
    _, url = served

    main(["--json", "agent-build", CUSTOM, "--control-url", url])

    body = out_json(capsys)
    assert body["status"] == "failed"
    assert body["http_status"] == "400"
    assert body["error_code"] == ErrorCode.VAL_002


# --- 선언 만들기 (#1133) --------------------------------------------------------


def _publishable(workspace: Path) -> None:
    """저장 경로는 배포 검증을 돈다 — 시드 promptset 의 템플릿 파일을 둔다."""
    (workspace / "modules" / "promptsets" / "solo" / "0.1.0" / "t.j2").write_text(
        "ok\n", encoding="utf-8"
    )


def _unnamed_agent() -> dict:
    return {
        "apiVersion": "aaestro/v1",
        "kind": "Agent",
        "metadata": {"version": "0.1.0"},
        "spec": {
            "model": {"provider": "anthropic", "name": "claude-sonnet-5"},
            "promptset": {"ref": "promptsets/solo@0.1.0"},
        },
    }


def test_agent_create_prints_the_issued_key_then_push_and_build_use_it(
    served, workspace, materials, docker, tmp_path, capsys
):
    author, url = served
    _publishable(workspace)
    write(tmp_path / "new.yaml", _unnamed_agent())

    assert main(["--json", "agent-create", str(tmp_path / "new.yaml"), "--control-url", url]) == 0
    key = out_json(capsys)["name"]
    assert is_ulid(key)
    assert author.catalog.agent(key).metadata.version == "0.1.0"

    assert main(["agent-push", key, str(materials), "--control-url", url]) == 0
    capsys.readouterr()
    assert main(["--json", "agent-build", key, "--wait", "--control-url", url]) == 0
    assert out_json(capsys)["image"] == f"aaestro/agent-{key}:0.1.0"


def test_graph_create_from_json_prints_the_issued_key(served, workspace, tmp_path, capsys):
    author, url = served
    _publishable(workspace)
    graph = {
        "apiVersion": "aaestro/v1",
        "kind": "Graph",
        "metadata": {"version": "1.0.0"},
        "spec": {
            "mode": "mission",
            "goal": "test",
            "state": {"schema": "aaestro.graphs.schemas:ResearchState"},
            "nodes": [{"id": "default", "agent": f"agents/{CUSTOM}@0.1.0"}],
            "edges": [{"from": "START", "to": "default"}, {"from": "default", "to": "END"}],
        },
    }
    (tmp_path / "g.json").write_text(json.dumps(graph), encoding="utf-8")

    code = main(["graph-create", str(tmp_path / "g.json"), "--control-url", url])

    output = capsys.readouterr().out
    assert code == 0, output
    key = output.split("name: ", 1)[1].strip()
    assert is_ulid(key) and author.catalog.graph(key).metadata.version == "1.0.0"


def test_agent_create_with_a_chosen_name_fails_with_val_002(served, tmp_path, capsys):
    _, url = served
    document = _unnamed_agent()
    document["metadata"]["name"] = "chosen"
    write(tmp_path / "named.yaml", document)

    code = main(["--json", "agent-create", str(tmp_path / "named.yaml"), "--control-url", url])

    assert code != 0
    assert out_json(capsys)["error_code"] == "VAL_002"


@pytest.mark.parametrize(
    ("line", "field"), [("description: 2026-12-23", "date"), ("description: .nan", "nan")]
)
def test_agent_create_with_a_value_json_cannot_carry_fails_before_sending(
    served, tmp_path, capsys, line, field
):
    """YAML 의 날짜 · .nan 은 JSON 으로 못 싣는다 — traceback 이 아니라 VAL_002 (값 없음)."""
    _, url = served
    body = yaml.safe_dump(_unnamed_agent(), sort_keys=False)
    body = body.replace("metadata:\n", f"metadata:\n  {line}\n", 1)
    (tmp_path / "odd.yaml").write_text(body, encoding="utf-8")

    code = main(["--json", "agent-create", str(tmp_path / "odd.yaml"), "--control-url", url])

    assert code != 0
    report = out_json(capsys)
    assert report["error_code"] == "VAL_002"
    assert report["kind"] == "not_encodable"
    assert "2026" not in json.dumps(report) and "nan" not in json.dumps(report).lower()
