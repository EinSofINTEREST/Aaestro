"""Baking an agent image from stored materials (#265).

조립이 맞는지, 규약 위반을 굽기 전에 잡는지, 그리고 **임시 디렉토리가 남지 않는지**.
마지막이 이 단계의 존재 이유다 — 작업 트리에 재료를 남기지 않으려고 만든 경로다.
"""

from __future__ import annotations

import asyncio
import contextlib
import gc
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
import structlog
import structlog.testing
import yaml

from aaestro.catalog import Catalog
from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.core.manifest import AgentManifest
from aaestro.materials import InMemoryMaterialStore, Materials
from aaestro.runtime import images
from aaestro.runtime.docker.client import ImageBuildError
from aaestro.runtime.images import (
    SKELETON_DOCKERFILE,
    BuildLease,
    BuildRecord,
    BuildStatus,
    ImageBuilder,
    InMemoryBuildStore,
    SqliteBuildStore,
    check_dockerfile,
    image_tag,
)
from tests.fixtures.error_chain import chain_text
from tests.fixtures.fake_docker import FakeDockerClient

REPO_ROOT = Path(__file__).resolve().parents[3]
VALID_DOCKERFILE = "FROM aaestro/agent-base:0.1.0\nCOPY manifest.yaml /app/manifest.yaml\n"
NOBODY = "01mahqvz0p4k0s2n8w6ztc3dxe"
CUSTOM = "01mahr2hb4ygb2rykvd9aynvvc"


def write(path: Path, document: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")


def declare(workspace: Path, kind: str, ref: str) -> None:
    """에이전트 매니페스트에 ``kind`` 종류의 모듈 ref 를 하나 더 선언한다."""
    path = workspace / "agents" / CUSTOM / "manifest.yaml"
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    spec = document["spec"]
    if kind == "promptsets":
        spec["promptset"] = {"ref": ref}
    elif kind == "memorysets":
        spec.setdefault("memory", {"spaces": []})["spaces"].append({"ref": ref, "as": "m"})
    elif kind == "decisionsets":
        spec["decision"] = {"provider": "jev", "model": "jev-1", "sets": [{"ref": ref, "as": "d"}]}
    else:
        spec.setdefault(kind, []).append({"ref": ref})
    write(path, document)


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    write(
        tmp_path / "modules" / "promptsets" / "solo" / "0.1.0" / "promptset.yaml",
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
        tmp_path / "agents" / CUSTOM / "manifest.yaml",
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
        (tmp_path / name).mkdir()
    return tmp_path


@pytest.fixture
def docker() -> FakeDockerClient:
    return FakeDockerClient()


@pytest.fixture
def builder(workspace, docker) -> ImageBuilder:
    materials = InMemoryMaterialStore()
    materials.put(
        Materials(agent=CUSTOM, version="0.1.0", files={"src/agent.py": f"MARK = '{CUSTOM}'"})
    )
    return ImageBuilder(
        catalog=Catalog.under(workspace),
        materials=materials,
        builds=InMemoryBuildStore(),
        client=docker,
        workspace=workspace / "work",
    )


# --- Dockerfile 규약 (#263) ----------------------------------------------------------


def test_a_dockerfile_from_the_base_is_accepted():
    check_dockerfile(VALID_DOCKERFILE)


def test_the_skeleton_satisfies_its_own_rules():
    """기본으로 쓰는 것이 규약을 어기면 재료 없는 에이전트가 전부 막힌다."""
    check_dockerfile(SKELETON_DOCKERFILE)


@pytest.mark.parametrize(
    ("text", "why"),
    [
        ("COPY x /x\n", "FROM 이 없다"),
        ("FROM python:3.12-slim\n", "base 가 아니다 — agentd 가 없다"),
        ("FROM aaestro/agent-base:0.1.0\nUSER root\n", "root 로 끝난다"),
        ("FROM aaestro/agent-base:0.1.0\nUSER 0\n", "uid 0 으로 끝난다"),
    ],
)
def test_layout_violations_are_refused_before_building(text, why):
    with pytest.raises(AaestroError) as exc_info:
        check_dockerfile(text)

    assert exc_info.value.code == ErrorCode.VAL_002, why


def test_going_root_and_back_is_allowed():
    """설치 동안 root 로 올라가는 것은 흔하다 — 되돌리지 않고 끝나는 것이 문제다."""
    check_dockerfile(
        "FROM aaestro/agent-base:0.1.0\nUSER root\nRUN apt-get update\nUSER 1000:1000\n"
    )


# --- 지시문 해석 우회 (#690) ---------------------------------------------------------

_BASE = "FROM aaestro/agent-base:0.1.0\n"


@pytest.mark.parametrize(
    ("text", "line"),
    [
        (_BASE + "ADD --chown=1000 \\\n    https://MARKER.example/x /app/x\n", 2),
        (
            _BASE + "RUN a\nADD --chown=1000 \\\n  # c\n\n  --chmod=644 \\\n  http://MARKER/x /x\n",
            3,
        ),
        (_BASE + 'ADD ["https://MARKER.example/x", "/app/x"]\n', 2),
        (_BASE + 'COPY --chown=1 ["git://MARKER/x", "/app/x"]\n', 2),
        (_BASE + 'ADD ["\\u0068ttps://MARKER.example/x", "/app/x"]\n', 2),
        (_BASE + 'COPY ["/MARKER", "/app/x"]\n', 2),
        (_BASE + "add https://MARKER/x /x\n", 2),
        (_BASE + "USER root:root\n", 2),
        (_BASE + "USER root:0\n", 2),
        (_BASE + "USER 0:root\n", 2),
        (_BASE + "USER 0:1000\n", 2),
        (_BASE + "USER ROOT\n", 2),
        (_BASE + "USER \\\n  root\n", 2),
        ("# escape=`\n" + _BASE, 1),
        ("# check=skip=x\n# Escape = `\n" + _BASE, 2),
    ],
)
def test_instruction_bypasses_are_refused_with_the_start_line(text, line):
    with pytest.raises(AaestroError) as exc_info:
        check_dockerfile(text)

    err = exc_info.value
    assert err.code == ErrorCode.VAL_002
    assert err.details == {"line": line}
    assert "marker" not in (err.message + str(err.details)).lower()


@pytest.mark.parametrize(
    "text",
    [
        _BASE + "USER agent:0\n",
        _BASE + "USER 1000:0\n",
        _BASE + "COPY --chown=1000:1000 \\\n  src/ \\\n  /app/src/\n",
        _BASE + 'COPY ["src/", "/app/src/"]\n',
        _BASE + "# ADD https://x/y /z\nRUN echo hi # USER root\n",
        "# check=skip=JSONArgsRecommended\n" + _BASE,
        "FROM aaestro/agent-base:0.1.0@sha256:" + "a" * 64 + "\n",
        _BASE + 'RUN grep -q "syntax" f\nENV MODE="escape"\n',
        "FROM aaestro/agent-base@sha256:" + "b" * 64 + "\n",
        "ARG T=1\nFROM aaestro/agent-base:${T}@sha256:" + "c" * 64 + "\n",
        _BASE.replace("\n", "\r\n") + "COPY src/ /app/src/\r\n",
    ],
)
def test_legitimate_forms_still_pass(text):
    check_dockerfile(text)


@pytest.mark.parametrize(
    ("text", "line"),
    [
        (_BASE + "FROM python:3.12\n", 2),
        ("FROM python:3.12 AS build\n" + _BASE.replace("\n", " AS a\n") + "FROM build\n", 3),
        ("FROM $MARKER\n", 1),
        (_BASE + "ARG U\nUSER $MARKER\n", 3),
        (_BASE + "USER root AS x\nUSER 1000\nUSER $MARKER\n", 4),
        (_BASE.replace("\n", " AS a\n") + "USER root\nFROM a\n", 2),
        ("FROM python:3.12 AS b\n" + _BASE + "COPY --from=MARKER/image:1 /x /y\n", 3),
        ("FROM python:3.12 AS b\n" + _BASE + "ADD --from=$MARKER /x /y\n", 3),
        ("FROM python:3.12 AS b\n" + _BASE + "COPY --from=1 /x /y\n", 3),
        (
            "FROM python:3.12 AS b\nCOPY --from=later /x /y\n" + _BASE.replace("\n", " AS later\n"),
            2,
        ),
        (_BASE.replace("\n", " AS a\n") + "COPY --from=a /x /y\n", 2),
    ],
)
def test_multi_stage_and_variable_bypasses_are_refused(text, line):
    with pytest.raises(AaestroError) as exc_info:
        check_dockerfile(text)

    err = exc_info.value
    assert err.code == ErrorCode.VAL_002
    assert err.details == {"line": line}
    assert "marker" not in (err.message + str(err.details)).lower()


@pytest.mark.parametrize(
    "text",
    [
        "FROM python:3.12 AS build\nUSER root\nRUN x\n" + _BASE + "COPY --from=build /o /o\n",
        "FROM python:3.12 AS build\n" + _BASE.replace("\n", " AS a\n") + "FROM a AS b\nFROM b\n",
        _BASE.replace("\n", " AS a\n") + "USER root\nUSER 1000\nFROM a\n",
        "FROM aaestro/agent-base:0.1.0 AS a\nUSER root\n" + _BASE,
        "ARG T=1\nFROM aaestro/agent-base:${T}\n",
        "FROM python:3.12 AS b\n" + _BASE + "COPY --from=0 /o /o\n",
        "FROM python:3.12 AS B\n" + _BASE + "COPY --from=b --chown=1 /o /o\n",
    ],
)
def test_builder_stages_and_alias_chains_pass(text):
    check_dockerfile(text)


@pytest.mark.parametrize(
    ("text", "line"),
    [
        (_BASE + "USER ro\\\not\n", 2),  # 구분자 없는 이어 쓰기 = USER root (docker build 로 확인)
        (_BASE + "USER\troot\n", 2),  # 탭 구분 (docker build 로 확인)
        (_BASE + "USER\froot\n", 2),
        (_BASE + 'USER r"oo"t\n', 2),
        (_BASE + "USER r\\oot\n", 2),
        (_BASE + "USER +0\n", 2),
        (_BASE + "USER $MARKER\n", 2),
        ("\ufeff# escape=`\n" + _BASE + "RUN echo \\\nUSER root\n", 1),
        (_BASE + "FROM\tMARKER/image:1\n", 2),
        (_BASE + "FR\\\nOM MARKER/image:1\n", 2),
        ("FROM MARKER/image:1\nRUN <<EOF\nFROM aaestro/agent-base:0.1.0\nEOF\n", 2),
        (_BASE + "USER root\nRUN <<EOF\nUSER 1000\nEOF\n", 3),
        ("# syntax=MARKER/frontend:1\n" + _BASE, 1),
        (_BASE + "ADD\thttps://MARKER.example/x /app/x\n", 2),
        (_BASE + "AD\\\nD https://MARKER.example/x /app/x\n", 2),
        (_BASE + 'ADD h"ttps"://MARKER.example/x /app/x\n', 2),
        (_BASE + "ADD ht\\tps://MARKER.example/x /app/x\n", 2),
        (_BASE + "ARG U=https://MARKER.example/x\nADD $U /app/x\n", 3),
        (_BASE + "ADD ${U:-https://MARKER.example/x} /app/x\n", 2),
        (_BASE + "ADD ssh://git@MARKER.com/evil/x.git /app/x\n", 2),
        (_BASE + "ADD git@MARKER.com:evil/x.git /app/x\n", 2),
        (_BASE + "ADD ./../MARKER /app/x\n", 2),
        (_BASE + "ADD '\"/MARKER\"' /x\n", 2),
        (_BASE + 'COPY ["\\u002e\\u002e/MARKER", "/x"]\n', 2),
        (_BASE + "COPY src/../../MARKER /x\n", 2),
        ("FROM python:3.12 AS b\n" + _BASE + 'COPY --from="b" /x /y\n', 3),
        ("FROM python:3.12 AS b\n" + _BASE + "COPY --from=$MARKER /x /y\n", 3),
        ('FROM python:3.12 AS "b"\n' + _BASE + 'COPY --from="b" /x /y\n', 3),
        ("ARG X\nFROM aaestro/agent-base:0.1.0$MARKER\n", 2),
        ('FROM "aaestro/agent-base:0.1.0"\n', 1),
    ],
)
def test_ambiguous_notations_fail_closed(text, line):
    with pytest.raises(AaestroError) as exc_info:
        check_dockerfile(text)

    err = exc_info.value
    assert err.code == ErrorCode.VAL_002
    assert err.details == {"line": line}
    assert "marker" not in (err.message + str(err.details)).lower()


def test_the_shipped_material_dockerfiles_still_pass():
    root = Path(__file__).resolve().parents[3] / "examples" / "materials"
    paths = list(root.glob("*/Dockerfile"))
    assert paths
    for path in paths:
        check_dockerfile(path.read_text(encoding="utf-8"))


# --- 조립과 빌드 --------------------------------------------------------------------


async def test_a_build_assembles_the_declared_layout(builder, docker):
    record = await builder.build(CUSTOM)

    assert record.status == BuildStatus.BUILT
    assert record.image == image_tag(CUSTOM, "0.1.0") == f"aaestro/agent-{CUSTOM}:0.1.0"
    context = docker.contexts[0]
    assert context["Dockerfile"] == SKELETON_DOCKERFILE
    assert context["src/agent.py"] == f"MARK = '{CUSTOM}'"
    assert yaml.safe_load(context["manifest.yaml"])["metadata"]["name"] == CUSTOM
    assert "modules/promptsets/solo/0.1.0/promptset.yaml" in context


async def test_a_build_carries_the_declared_decisionset(builder, workspace, docker):
    """#992 — 빌드 컨텍스트에 decisionsets 가 실려야 구운 이미지의 agentd 가 모듈을 찾는다."""
    write(
        workspace / "modules" / "decisionsets" / "triage" / "0.1.0" / "decisionset.yaml",
        {"kind": "Decisionset"},
    )
    declare(workspace, "decisionsets", "decisionsets/triage@0.1.0")

    await builder.build(CUSTOM)

    assert "modules/decisionsets/triage/0.1.0/decisionset.yaml" in docker.contexts[0]


async def test_a_build_carries_the_declared_skillpack(builder, workspace, docker):
    """#1025 — 빌드 컨텍스트에 skillpacks 가 실려야 구운 이미지의 agentd 가 팩을 읽는다."""
    write(
        workspace / "modules" / "skillpacks" / "docs" / "1.0.0" / "skillpack.yaml",
        {"kind": "Skillpack"},
    )
    declare(workspace, "skillpacks", "skillpacks/docs@1.0.0")

    await builder.build(CUSTOM)

    assert "modules/skillpacks/docs/1.0.0/skillpack.yaml" in docker.contexts[0]


async def test_the_baked_manifest_is_the_declared_file_byte_for_byte(builder, workspace, docker):
    """재직렬화는 flow 스타일과 주석을 잃고 크기가 부푼다 (#795)."""
    raw = (
        "# 보존할 주석\r\n".encode() + b"# keep this comment\r\n"
        b"apiVersion: aaestro/v1\nkind: Agent\n"
        b"metadata: {name: 01mahr2hb4ygb2rykvd9aynvvc, version: 0.1.0}\n"
        b"spec:\n  model: {provider: anthropic, name: claude-sonnet-5}\n"
        b"  promptset: {ref: 'promptsets/solo@0.1.0'}\n"
        b"  skillsets: []\n"
    )
    (workspace / "agents" / CUSTOM / "manifest.yaml").write_bytes(raw)

    await builder.build(CUSTOM)

    assert docker.context_bytes[0]["manifest.yaml"] == raw


async def test_a_declaration_that_vanishes_before_assembly_fails_as_a_record(
    builder, workspace, monkeypatch
):
    real = Catalog.agent_path
    calls: list[str] = []

    def vanishing(self, name):
        # 첫 호출은 검증 (`catalog.agent`), 두 번째는 조립 — 그 사이에 파일이 사라진 것이다
        calls.append(name)
        return real(self, name) if len(calls) == 1 else workspace / "gone.yaml"

    monkeypatch.setattr(Catalog, "agent_path", vanishing)

    record = await builder.build(CUSTOM)

    assert record.status == BuildStatus.FAILED
    assert "could not be read" in record.error
    assert "claude-sonnet-5" not in record.error
    assert list((workspace / "work").iterdir()) == []


def _changing_after_validation(monkeypatch, path: Path, change) -> None:
    """카탈로그 검증 (`catalog.agent`) 이 끝난 직후 선언 파일을 바꾼다 — #797 의 경합 창."""
    real = Catalog.agent

    def validated_then_changed(self, name):
        manifest = real(self, name)
        change(path)
        return manifest

    monkeypatch.setattr(Catalog, "agent", validated_then_changed)


CHANGED_DECLARATIONS = {
    "invalid": (
        b"apiVersion: aaestro/v1\nkind: Agent\n"
        b"metadata: {name: 01mahr2hb4ygb2rykvd9aynvvc, version: 0.1.0}\n"
        b"spec:\n  model: {provider: anthropic, name: claude-sonnet-5}\n"
        b"  promptset: {ref: 'promptsets/solo@0.1.0'}\n  smuggled: s3cr3t-value\n"
    ),
    "other-name": (
        b"apiVersion: aaestro/v1\nkind: Agent\nmetadata: {name: s3cr3t-value, version: 0.1.0}\n"
        b"spec:\n  model: {provider: anthropic, name: claude-sonnet-5}\n"
        b"  promptset: {ref: 'promptsets/solo@0.1.0'}\n"
    ),
    "other-version": (
        b"apiVersion: aaestro/v1\nkind: Agent\n"
        b"metadata: {name: 01mahr2hb4ygb2rykvd9aynvvc, version: 9.9.9}\n"
        b"spec:\n  model: {provider: anthropic, name: s3cr3t-value}\n"
        b"  promptset: {ref: 'promptsets/solo@0.1.0'}\n"
    ),
    "unparseable": b"apiVersion: [s3cr3t-value\n",
}


@pytest.mark.parametrize("raw", CHANGED_DECLARATIONS.values(), ids=CHANGED_DECLARATIONS.keys())
async def test_a_declaration_changed_after_validation_is_not_baked(
    builder, workspace, docker, monkeypatch, raw
):
    path = workspace / "agents" / CUSTOM / "manifest.yaml"
    _changing_after_validation(monkeypatch, path, lambda p: p.write_bytes(raw))

    record = await builder.build(CUSTOM)

    assert record.status == BuildStatus.FAILED
    assert builder.record_of(CUSTOM, "0.1.0").status == BuildStatus.FAILED
    assert "changed after validation" in record.error
    assert "s3cr3t-value" not in record.error
    assert docker.built == []
    assert list((workspace / "work").iterdir()) == []


async def test_a_declaration_swapped_for_a_fifo_fails_instead_of_blocking(
    builder, workspace, docker, monkeypatch
):
    """쓰는 쪽이 없는 FIFO 를 읽으면 영원히 멈춘다 — 일반 파일이 아니면 읽지 않는다."""
    path = workspace / "agents" / CUSTOM / "manifest.yaml"

    def to_fifo(p: Path) -> None:
        p.unlink()
        os.mkfifo(p)

    def unblock() -> None:
        # 읽기 열기가 막혀 있으면 쓰는 쪽을 잠깐 열어 풀어 준다 — 회귀가 멈춤이 아니라 실패로 끝나게
        with contextlib.suppress(OSError):
            os.close(os.open(path, os.O_WRONLY | os.O_NONBLOCK))

    _changing_after_validation(monkeypatch, path, to_fifo)
    rescue = threading.Timer(3, unblock)
    rescue.start()
    try:
        record = await asyncio.wait_for(builder.build(CUSTOM), timeout=1)
    finally:
        rescue.cancel()

    assert record.status == BuildStatus.FAILED
    assert "not a regular file" in record.error
    assert docker.built == []


def test_a_declaration_read_does_not_follow_a_final_symlink(workspace):
    """카탈로그가 해석한 경로가 그 뒤 링크로 바뀌어도 따라가지 않는다 (O_NOFOLLOW)."""
    link = workspace / "agents" / CUSTOM / "link.yaml"
    link.symlink_to(workspace / "agents" / CUSTOM / "manifest.yaml")

    with pytest.raises(AaestroError, match="could not be read"):
        images._read_declaration(link, CUSTOM)  # noqa: SLF001


async def test_the_baked_manifest_is_the_bytes_that_were_revalidated(
    builder, workspace, docker, monkeypatch
):
    """재검증 뒤 파일이 바뀌어도 구워지는 것은 검증한 그 바이트다 — 다시 읽지 않는다."""
    path = workspace / "agents" / CUSTOM / "manifest.yaml"
    validated = path.read_bytes()
    real = images._declares

    def declares_then_changed(raw, agent, version):
        verdict = real(raw, agent, version)
        path.write_bytes(b"spec: {smuggled: true}\n")
        return verdict

    monkeypatch.setattr(images, "_declares", declares_then_changed)

    record = await builder.build(CUSTOM)

    assert record.status == BuildStatus.BUILT
    assert docker.context_bytes[0]["manifest.yaml"] == validated


class _HeldAssembly:
    """조립 스레드를 재료 디렉토리를 만드는 자리에서 붙잡는다 — 취소와 스레드의 순서를 고정한다."""

    def __init__(self, workspace: Path, docker: FakeDockerClient, monkeypatch) -> None:
        materials = InMemoryMaterialStore()
        materials.put(Materials(agent=CUSTOM, version="0.1.0", files={"src/pkg/x.py": "MARK = 1"}))
        self.work = workspace / "work"
        self.builder = ImageBuilder(
            catalog=Catalog.under(workspace),
            materials=materials,
            builds=InMemoryBuildStore(),
            client=docker,
            workspace=self.work,
        )
        self.entered, self.release = threading.Event(), threading.Event()
        self.finished, self.removed = threading.Event(), threading.Event()
        self.removed_while_running: list[bool] = []
        real_mkdir, real_rmtree, assemble = Path.mkdir, images.shutil.rmtree, ImageBuilder._assemble

        def held_mkdir(path, *args, **kwargs):
            # 재료 디렉토리는 parents=True 로 만든다 — 지워진 컨텍스트를 다시 만드는 지점에서 멈춘다
            if path.name == "pkg":
                self.entered.set()
                self.release.wait(timeout=5)
            return real_mkdir(path, *args, **kwargs)

        def tracked(builder, *args):
            try:
                return assemble(builder, *args)
            finally:
                self.finished.set()

        def recorded_rmtree(path, *args, **kwargs):
            self.removed_while_running.append(not self.finished.is_set())
            try:
                return real_rmtree(path, *args, **kwargs)
            finally:
                self.removed.set()

        monkeypatch.setattr(Path, "mkdir", held_mkdir)
        monkeypatch.setattr(ImageBuilder, "_assemble", tracked)
        monkeypatch.setattr(images.shutil, "rmtree", recorded_rmtree)

    async def start(self) -> asyncio.Task:
        started = await self.builder.start(CUSTOM)
        task = self.builder.running[(started.agent, started.version)]
        assert await asyncio.to_thread(self.entered.wait, 5)
        return task

    async def assert_nothing_left(self) -> None:
        # 스레드가 끝나며 지운다 — 그 지우기까지 기다린다 (회귀하면 시간 상한에서 실패)
        assert await asyncio.to_thread(self.removed.wait, 5)
        assert await asyncio.to_thread(self.finished.wait, 5)
        assert self.removed_while_running
        assert not any(self.removed_while_running)
        assert list(self.work.iterdir()) == []


async def test_cancelling_during_assembly_leaves_nothing_behind(workspace, docker, monkeypatch):
    """취소돼도 조립 스레드는 계속 쓴다 — 그 스레드가 끝난 뒤에 지워야 재료가 남지 않는다."""
    held = _HeldAssembly(workspace, docker, monkeypatch)
    task = await held.start()

    task.cancel()
    # 한 번 양보하면 태스크가 취소를 받아 except 를 지난다 — 기다리지 않는 코드는 여기서 이미 지웠다
    await asyncio.sleep(0)
    held.release.set()

    with pytest.raises(asyncio.CancelledError):
        await task
    await held.assert_nothing_left()
    record = held.builder.record_of(CUSTOM, "0.1.0")
    assert record.status == BuildStatus.FAILED, "building 으로 남으면 폴링이 끝나지 않는다 (#832)"
    assert record.error == "build canceled"


async def test_a_second_cancel_while_assembly_runs_leaves_nothing_behind(
    workspace, docker, monkeypatch
):
    """취소를 기다리는 대기도 다시 취소될 수 있다 — 그래도 스레드가 끝난 뒤에 지운다 (#797)."""
    held = _HeldAssembly(workspace, docker, monkeypatch)
    held.builder.builds = store = _ThreadRecordingStore()
    task = await held.start()

    task.cancel()
    await asyncio.sleep(0)
    task.cancel()
    await asyncio.sleep(0)
    held.release.set()

    with pytest.raises(asyncio.CancelledError):
        await task
    await held.assert_nothing_left()
    # 두 번째 취소가 큐의 기록 작업을 지우면 영구히 building 이다 (#832)
    record = await _settled_record(held.builder, store)
    assert (record.status, record.error) == (BuildStatus.FAILED, "build canceled")


async def test_loop_shutdown_during_assembly_leaves_nothing_behind(workspace, docker, monkeypatch):
    """``asyncio.run`` 이 끝나며 남은 태스크를 모두 취소해도 재료가 남지 않는다 (#797)."""
    held = _HeldAssembly(workspace, docker, monkeypatch)
    held.builder.builds = store = _ThreadRecordingStore()
    cancelled = threading.Event()

    async def main() -> None:
        task = await held.start()
        task.add_done_callback(lambda _: cancelled.set())
        # 기다리지 않고 돌아간다 — asyncio.run 의 정리가 빌드와 그 대기를 전부 취소한다

    runner = asyncio.ensure_future(asyncio.to_thread(asyncio.run, main()))
    try:
        assert await asyncio.to_thread(cancelled.wait, 5)
    finally:
        held.release.set()
        await runner
    await held.assert_nothing_left()
    record = await _settled_record(held.builder, store)
    assert (record.status, record.error) == (BuildStatus.FAILED, "build canceled")


async def test_assembly_runs_off_the_event_loop(builder, monkeypatch):
    """조립의 파일 I/O 가 루프 스레드에서 돌면 느린 파일 하나가 모든 요청을 멈춘다 (#797)."""
    real = ImageBuilder._copy_modules
    threads: list[int] = []

    def recording(self, context, manifest):
        threads.append(threading.get_ident())
        return real(self, context, manifest)

    monkeypatch.setattr(ImageBuilder, "_copy_modules", recording)

    record = await builder.build(CUSTOM)

    assert record.status == BuildStatus.BUILT
    assert threads
    assert threads[0] != threading.get_ident()


async def test_the_temp_directory_does_not_survive_the_build(builder, workspace):
    """작업 트리에 재료를 남기지 않는 것이 이 단계의 존재 이유다."""
    await builder.build(CUSTOM)

    assert list((workspace / "work").iterdir()) == []


async def test_the_temp_directory_does_not_survive_a_failure(builder, workspace, docker):
    docker._build_error = ImageBuildError("t", "step 2/3 failed", RuntimeError("boom"))  # noqa: SLF001

    record = await builder.build(CUSTOM)

    assert record.status == BuildStatus.FAILED
    assert list((workspace / "work").iterdir()) == []


async def test_a_failure_keeps_the_log(builder, docker):
    """실패 원인은 로그에만 있다 — 없으면 운영자가 손으로 다시 굽는다."""
    docker._build_error = ImageBuildError("t", "step 2/3: package not found", RuntimeError("x"))  # noqa: SLF001

    record = await builder.build(CUSTOM)

    assert record.status == BuildStatus.FAILED
    assert "package not found" in record.log
    assert record.error
    assert builder.record_of(CUSTOM, "0.1.0").status == BuildStatus.FAILED


async def test_a_user_dockerfile_replaces_the_skeleton(builder, docker):
    builder.materials.put(
        Materials(agent=CUSTOM, version="0.1.0", files={"Dockerfile": VALID_DOCKERFILE})
    )

    await builder.build(CUSTOM)

    assert docker.contexts[0]["Dockerfile"] == VALID_DOCKERFILE


async def test_a_violating_dockerfile_never_reaches_docker(builder, docker):
    builder.materials.put(
        Materials(agent=CUSTOM, version="0.1.0", files={"Dockerfile": "FROM alpine\n"})
    )

    with pytest.raises(AaestroError) as exc_info:
        await builder.build(CUSTOM)

    assert exc_info.value.code == ErrorCode.VAL_002
    assert docker.built == []


async def test_an_agent_without_materials_is_not_built(builder):
    """declarative agent 는 base 이미지로 돈다 — 굽게 만들면 모듈 시스템의 이점이 사라진다."""
    builder.materials.put(Materials(agent=CUSTOM, version="0.1.0", files={}))

    with pytest.raises(AaestroError) as exc_info:
        await builder.build(CUSTOM)

    assert exc_info.value.code == ErrorCode.VAL_002
    assert builder.needs_build(CUSTOM, "0.1.0") is False


async def test_an_unknown_agent_is_not_found(builder):
    with pytest.raises(AaestroError) as exc_info:
        await builder.build(NOBODY)

    assert exc_info.value.code == ErrorCode.NF_001


def test_needs_build_follows_the_materials(builder):
    assert builder.needs_build(CUSTOM, "0.1.0") is True
    assert builder.needs_build(CUSTOM, "9.9.9") is False


# --- 동시 빌드 (PR #269 리뷰) --------------------------------------------------------


class GatedDockerClient(FakeDockerClient):
    """빌드 도중에 멈춰 서는 대역 — 겹친 요청을 만들려면 첫 빌드가 끝나지 않아야 한다."""

    def __init__(self) -> None:
        super().__init__()
        self.entered = threading.Event()
        self.release = threading.Event()

    def build(self, context: str, tag: str, *, buildargs: dict[str, str] | None = None) -> str:
        self.entered.set()
        self.release.wait(timeout=5)
        return super().build(context, tag, buildargs=buildargs)


@pytest.fixture
def gated(workspace) -> ImageBuilder:
    materials = InMemoryMaterialStore()
    materials.put(Materials(agent=CUSTOM, version="0.1.0", files={"src/agent.py": "MARK = 1"}))
    return ImageBuilder(
        catalog=Catalog.under(workspace),
        materials=materials,
        builds=InMemoryBuildStore(),
        client=GatedDockerClient(),
        workspace=workspace / "work",
    )


async def test_submitting_a_build_returns_before_it_finishes(gated):
    """제출은 굽기를 기다리지 않는다 — 진행 중 상태를 곧바로 돌려준다."""
    record = await gated.start(CUSTOM)

    assert record.status == BuildStatus.BUILDING
    assert gated.record_of(CUSTOM, "0.1.0").status == BuildStatus.BUILDING

    gated.client.release.set()
    assert (await gated.running[(CUSTOM, "0.1.0")]).status == BuildStatus.BUILT


async def test_a_second_build_of_the_same_version_is_refused(gated):
    """같은 태그를 두 번 구우면 결과가 늦게 끝난 쪽으로 뒤집힌다 — 겹치면 거절한다."""
    await gated.start(CUSTOM)
    await asyncio.to_thread(gated.client.entered.wait, 5)

    with pytest.raises(AaestroError) as exc_info:
        await gated.start(CUSTOM)

    assert exc_info.value.code == ErrorCode.RT_011
    assert exc_info.value.category == ErrorCategory.RUNTIME

    gated.client.release.set()
    await gated.running[(CUSTOM, "0.1.0")]
    assert len(gated.client.built) == 1, "거절된 요청은 Docker 까지 가지 않는다"


async def test_a_build_can_be_repeated_once_the_previous_one_ends(gated):
    """거절은 겹칠 때만이다 — 끝난 뒤에는 다시 구울 수 있어야 재빌드가 가능하다."""
    gated.client.release.set()
    await gated.build(CUSTOM)

    assert (await gated.build(CUSTOM)).status == BuildStatus.BUILT
    assert len(gated.client.built) == 2


async def test_a_canceled_build_holds_the_version_until_docker_build_returns(gated):
    """취소는 대기만 끊는다 — 아직 도는 docker build 옆에서 같은 태그를 다시 굽지 않는다 (#832)."""
    key = (CUSTOM, "0.1.0")
    await gated.start(CUSTOM)
    task = gated.running[key]
    assert await asyncio.to_thread(gated.client.entered.wait, 5)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert gated.record_of(*key).status == BuildStatus.FAILED

    # 굽기 스레드는 아직 release 를 기다린다 — 그동안 같은 버전은 거절한다
    with pytest.raises(AaestroError) as exc_info:
        await gated.start(CUSTOM)
    assert exc_info.value.code == ErrorCode.RT_011
    assert gated.settling[key], "굽기 스레드가 점유를 쥐고 있어야 한다"

    gated.client.release.set()
    await asyncio.gather(*list(gated.settling[key]))

    assert (await gated.build(CUSTOM)).status == BuildStatus.BUILT
    assert len(gated.client.built) == 2


async def test_a_build_canceled_before_it_starts_is_recorded_as_failed(gated):
    """첫 실행 전의 취소도 building 으로 남지 않는다 — 본문이 돌지 않아도 FAILED 를 쓴다 (#832)."""
    key = (CUSTOM, "0.1.0")
    await gated.start(CUSTOM)
    task = gated.running[key]
    task.cancel()  # 양보 없이 — 태스크는 `_bake` 에 들어가지 못한다
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.gather(*list(gated.settling.get(key, ())))

    record = gated.record_of(*key)
    assert record.status == BuildStatus.FAILED
    assert record.error == "build canceled"
    assert key not in gated.running
    assert gated.client.built == []

    gated.client.release.set()
    assert (await gated.build(CUSTOM)).status == BuildStatus.BUILT


async def test_a_start_before_the_cancel_callback_keeps_the_new_build_record(gated):
    """취소 콜백보다 새 `start()` 가 먼저 돌아도 새 빌드의 기록과 점유는 그대로다 (#832)."""
    key = (CUSTOM, "0.1.0")
    await gated.start(CUSTOM)
    first = gated.running[key]
    second = asyncio.ensure_future(gated.start(CUSTOM))
    first.cancel()  # 첫 태스크의 취소 콜백은 같은 틱의 `second` 뒤에 돈다

    record = await second
    await asyncio.sleep(0)  # 콜백을 돌린다

    assert record.status == BuildStatus.BUILDING
    assert gated.record_of(*key).status == BuildStatus.BUILDING
    assert gated.running[key] is not first
    assert not gated.running[key].done()

    gated.client.release.set()
    assert (await gated.running[key]).status == BuildStatus.BUILT


class _FailingBuildClient(GatedDockerClient):
    def build(self, context: str, tag: str, *, buildargs: dict[str, str] | None = None) -> str:
        self.entered.set()
        self.release.wait(timeout=5)
        raise ImageBuildError(tag, "step 1/1 failed", RuntimeError("boom"))


async def test_a_build_failing_after_cancel_is_logged(gated, monkeypatch):
    """취소된 뒤 스레드에서 늦게 실패한 굽기도 원인이 RT_004 로그로 남는다 (#832)."""
    monkeypatch.setattr(images, "log", structlog.get_logger("test"))
    gated.client = _FailingBuildClient()
    key = (CUSTOM, "0.1.0")
    with structlog.testing.capture_logs() as logs:
        await gated.start(CUSTOM)
        task = gated.running[key]
        assert await asyncio.to_thread(gated.client.entered.wait, 5)
        task.cancel()
        gated.client.release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.gather(*list(gated.settling.get(key, ())), return_exceptions=True)
        await asyncio.sleep(0)  # 완료 콜백 (로그) 이 돌 틱

    failures = [e for e in logs if e["event"] == "agent image build failed"]
    assert len(failures) == 1
    assert failures[0]["error_code"] == ErrorCode.RT_004
    assert isinstance(failures[0]["exc_info"], ImageBuildError)


# --- 취소 기록과 루프 밖 I/O (#832) ---------------------------------------------------


class _ThreadRecordingStore(InMemoryBuildStore):
    """빌더가 쓰는 결과 기록 (BUILDING 제외) 의 상태와 스레드를 남긴다."""

    def __init__(self) -> None:
        super().__init__()
        self.writes: list[tuple[BuildStatus, int]] = []
        self.written = threading.Event()

    def finish(self, record: BuildRecord, owner: str) -> bool:
        # BUILDING 은 start() 가 점유 (claim) 로 루프에서 쓴다 — 결과 기록은 finish 로만 온다
        self.writes.append((record.status, threading.get_ident()))
        written = super().finish(record, owner)
        self.written.set()
        return written


async def _settled_record(builder: ImageBuilder, store: _ThreadRecordingStore) -> BuildRecord:
    """기록 스레드가 결과를 쓸 때까지 (상한 5초) 기다린 뒤의 기록."""
    assert await asyncio.to_thread(store.written.wait, 5), "result record never written"
    record = builder.record_of(CUSTOM, "0.1.0")
    assert record is not None
    return record


def _record_threads(monkeypatch) -> dict[str, list[int]]:
    """``mkdir`` (작업 공간) · ``mkdtemp`` · ``rmtree`` 가 돈 스레드."""
    seen: dict[str, list[int]] = {"mkdir": [], "mkdtemp": [], "rmtree": []}
    real_mkdir, real_mkdtemp = Path.mkdir, images.tempfile.mkdtemp
    real_rmtree = images.shutil.rmtree

    def mkdir(path, *args, **kwargs):
        if path.name == "work":
            seen["mkdir"].append(threading.get_ident())
        return real_mkdir(path, *args, **kwargs)

    def mkdtemp(*args, **kwargs):
        seen["mkdtemp"].append(threading.get_ident())
        return real_mkdtemp(*args, **kwargs)

    def rmtree(*args, **kwargs):
        seen["rmtree"].append(threading.get_ident())
        return real_rmtree(*args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", mkdir)
    monkeypatch.setattr(images.tempfile, "mkdtemp", mkdtemp)
    monkeypatch.setattr(images.shutil, "rmtree", rmtree)
    return seen


@pytest.mark.parametrize("fails", [False, True], ids=["built", "failed"])
async def test_bake_io_and_records_run_off_the_event_loop(workspace, docker, monkeypatch, fails):
    """작업 공간 · 임시 디렉토리 · 지우기 · 기록이 루프에서 돌면 모든 요청이 멈춘다 (#832)."""
    if fails:
        docker._build_error = ImageBuildError("t", "step 2/3 failed", RuntimeError("x"))  # noqa: SLF001
    store = _ThreadRecordingStore()
    materials = InMemoryMaterialStore()
    materials.put(Materials(agent=CUSTOM, version="0.1.0", files={"src/agent.py": "MARK = 1"}))
    builder = ImageBuilder(
        catalog=Catalog.under(workspace),
        materials=materials,
        builds=store,
        client=docker,
        workspace=workspace / "work",
    )
    seen = _record_threads(monkeypatch)
    loop_thread = threading.get_ident()

    record = await builder.build(CUSTOM)

    assert record.status == (BuildStatus.FAILED if fails else BuildStatus.BUILT)
    assert [status for status, _ in store.writes] == [record.status]
    for name, threads in {**seen, "upsert": [t for _, t in store.writes]}.items():
        assert threads, name
        assert loop_thread not in threads, name


async def test_cancelling_while_baking_records_failed_and_leaves_nothing(gated, monkeypatch):
    """굽는 도중 취소해도 기록은 끝나고 (#832), 컨텍스트는 굽기 스레드가 끝에서 지운다 (#797)."""
    store = _ThreadRecordingStore()
    gated.builds = store
    seen = _record_threads(monkeypatch)
    removed = threading.Event()
    recording_rmtree = images.shutil.rmtree

    def rmtree(*args, **kwargs):
        try:
            return recording_rmtree(*args, **kwargs)
        finally:
            removed.set()

    monkeypatch.setattr(images.shutil, "rmtree", rmtree)
    started = await gated.start(CUSTOM)
    task = gated.running[(started.agent, started.version)]
    assert await asyncio.to_thread(gated.client.entered.wait, 5)

    task.cancel()
    gated.client.release.set()
    with pytest.raises(asyncio.CancelledError):
        await task

    record = gated.record_of(CUSTOM, "0.1.0")
    assert record.status == BuildStatus.FAILED
    assert record.error == "build canceled"
    assert record.log == ""
    assert threading.get_ident() not in [t for _, t in store.writes]
    assert await asyncio.to_thread(removed.wait, 5)
    assert threading.get_ident() not in seen["rmtree"]
    assert list(gated.workspace.iterdir()) == []

    # 취소가 같은 버전을 막지 않는다 — 다시 구워 끝낼 수 있다
    assert (await gated.build(CUSTOM)).status == BuildStatus.BUILT
    assert list(gated.workspace.iterdir()) == []


async def test_cancelling_while_the_context_is_created_records_failed_and_leaves_nothing(
    builder, workspace, monkeypatch
):
    """컨텍스트를 만드는 스레드를 기다리는 중 취소돼도 만든 디렉토리는 그 스레드가 지운다."""
    entered, release, removed = threading.Event(), threading.Event(), threading.Event()
    real_mkdtemp, real_rmtree = images.tempfile.mkdtemp, images.shutil.rmtree

    def held_mkdtemp(*args, **kwargs):
        entered.set()
        release.wait(timeout=5)
        return real_mkdtemp(*args, **kwargs)

    def rmtree(*args, **kwargs):
        try:
            return real_rmtree(*args, **kwargs)
        finally:
            removed.set()

    monkeypatch.setattr(images.tempfile, "mkdtemp", held_mkdtemp)
    monkeypatch.setattr(images.shutil, "rmtree", rmtree)
    started = await builder.start(CUSTOM)
    task = builder.running[(started.agent, started.version)]
    assert await asyncio.to_thread(entered.wait, 5)

    task.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task

    record = builder.record_of(CUSTOM, "0.1.0")
    assert record.status == BuildStatus.FAILED
    assert record.error == "build canceled"
    assert await asyncio.to_thread(removed.wait, 5)
    assert list((workspace / "work").iterdir()) == []


async def test_cancelling_while_a_built_context_is_removed_keeps_the_built_record(
    builder, workspace, monkeypatch
):
    """정리 대기 중 취소돼도 BUILT 기록은 이미 제출됐다 — building 으로 남지 않는다 (#832)."""
    entered, release, removed = threading.Event(), threading.Event(), threading.Event()
    real_rmtree = images.shutil.rmtree

    def held_rmtree(*args, **kwargs):
        entered.set()
        release.wait(timeout=5)
        try:
            return real_rmtree(*args, **kwargs)
        finally:
            removed.set()

    monkeypatch.setattr(images.shutil, "rmtree", held_rmtree)
    started = await builder.start(CUSTOM)
    task = builder.running[(started.agent, started.version)]
    assert await asyncio.to_thread(entered.wait, 5)

    task.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert builder.record_of(CUSTOM, "0.1.0").status == BuildStatus.BUILT
    assert await asyncio.to_thread(removed.wait, 5)
    assert list((workspace / "work").iterdir()) == []


async def test_cancelling_a_queued_built_record_still_writes_it(builder, workspace, monkeypatch):
    """실행기가 붐벼 기록이 큐에 있을 때 취소돼도 그 기록은 지워지지 않는다 (#832).

    워커 하나짜리 기본 실행기를 붙잡아 BUILT upsert 를 큐에 세워 두고 취소한다.
    """
    builder.builds = store = _ThreadRecordingStore()
    loop = asyncio.get_running_loop()
    pool = ThreadPoolExecutor(max_workers=1)
    side = ThreadPoolExecutor(max_workers=1)
    loop.set_default_executor(pool)
    blocking, unblock = threading.Event(), threading.Event()

    def blocker() -> None:
        blocking.set()
        unblock.wait(timeout=5)

    real_build = builder.client.build

    def build_then_occupy(*args, **kwargs):
        # 굽기를 끝낸 워커가 다음에 집을 작업 — BUILT upsert 보다 먼저 큐에 선다
        pool.submit(blocker)
        return real_build(*args, **kwargs)

    monkeypatch.setattr(builder.client, "build", build_then_occupy)
    try:
        started = await builder.start(CUSTOM)
        task = builder.running[(started.agent, started.version)]
        assert await loop.run_in_executor(side, blocking.wait, 5)
        for _ in range(100):  # 루프 양보만 — BUILT upsert 가 큐에 설 때까지
            if pool._work_queue.qsize():  # noqa: SLF001
                break
            await asyncio.sleep(0)
        assert pool._work_queue.qsize() == 1  # noqa: SLF001

        task.cancel()
        unblock.set()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert await loop.run_in_executor(side, store.written.wait, 5)
        assert builder.record_of(CUSTOM, "0.1.0").status == BuildStatus.BUILT
        # 정리도 같은 워커 뒤에 선다 — 끝날 때까지 기다린 뒤 본다
        await loop.run_in_executor(pool, lambda: None)
        assert list((workspace / "work").iterdir()) == []
    finally:
        unblock.set()
        pool.shutdown(wait=True)
        side.shutdown(wait=True)


async def test_a_queued_result_write_holds_the_version_until_it_lands(
    builder, workspace, monkeypatch
):
    """취소가 빌드를 끝내도 큐의 결과 쓰기가 끝날 때까지 같은 버전은 RT_011 이다 (#832).

    놓으면 새 빌드의 BUILDING 을 옛 BUILT 가 덮어 배포 게이트가 대체 빌드 전에 열린다.
    """
    builder.builds = store = _ThreadRecordingStore()
    loop = asyncio.get_running_loop()
    pool, side = ThreadPoolExecutor(max_workers=1), ThreadPoolExecutor(max_workers=1)
    loop.set_default_executor(pool)
    blocking, unblock = threading.Event(), threading.Event()

    def blocker() -> None:
        blocking.set()
        unblock.wait(timeout=5)

    real_build = builder.client.build

    def build_then_occupy(*args, **kwargs):
        pool.submit(blocker)
        return real_build(*args, **kwargs)

    monkeypatch.setattr(builder.client, "build", build_then_occupy)
    try:
        started = await builder.start(CUSTOM)
        task = builder.running[(started.agent, started.version)]
        assert await loop.run_in_executor(side, blocking.wait, 5)
        for _ in range(100):  # 루프 양보만 — BUILT upsert 가 큐에 설 때까지
            if pool._work_queue.qsize():  # noqa: SLF001
                break
            await asyncio.sleep(0)
        assert pool._work_queue.qsize() == 1  # noqa: SLF001

        # 첫 취소는 결과 대기를, 둘째는 정리 대기를 끊는다 — 빌드 태스크가 먼저 끝난다
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert pool._work_queue.qsize() == 2  # noqa: SLF001

        with pytest.raises(AaestroError) as exc_info:
            await builder.start(CUSTOM)
        assert exc_info.value.code == ErrorCode.RT_011
        assert store.writes == []

        unblock.set()
        await loop.run_in_executor(pool, lambda: None)
        for _ in range(100):  # 완료 콜백이 루프에 닿을 때까지
            if not builder.settling.get((CUSTOM, "0.1.0")):
                break
            await asyncio.sleep(0)
        assert [status for status, _ in store.writes] == [BuildStatus.BUILT]

        assert (await builder.start(CUSTOM)).status == BuildStatus.BUILDING
        assert (await builder.running[(CUSTOM, "0.1.0")]).status == BuildStatus.BUILT
    finally:
        unblock.set()
        pool.shutdown(wait=True)
        side.shutdown(wait=True)


class _FailingRecordStore(InMemoryBuildStore):
    """결과 기록 (BUILDING 제외) 쓰기를 붙잡았다가 OSError 로 실패한다."""

    def __init__(self) -> None:
        super().__init__()
        self.entered, self.unblock = threading.Event(), threading.Event()

    def finish(self, record: BuildRecord, owner: str) -> bool:
        self.entered.set()
        self.unblock.wait(timeout=5)
        raise OSError("disk full")


async def test_a_record_write_failing_after_cancel_is_logged_once(builder, monkeypatch):
    """대기가 끊긴 뒤의 쓰기 실패는 읽을 호출자가 없다 — 구조화 ERROR 로 한 번 남는다 (#832)."""
    monkeypatch.setattr(images, "log", structlog.get_logger("test"))
    builder.builds = store = _FailingRecordStore()
    loop = asyncio.get_running_loop()
    pool, side = ThreadPoolExecutor(max_workers=1), ThreadPoolExecutor(max_workers=1)
    loop.set_default_executor(pool)
    unhandled: list[dict] = []
    loop.set_exception_handler(lambda _loop, context: unhandled.append(context))
    try:
        with structlog.testing.capture_logs() as logs:
            started = await builder.start(CUSTOM)
            task = builder.running[(started.agent, started.version)]
            assert await loop.run_in_executor(side, store.entered.wait, 5)

            task.cancel()
            store.unblock.set()
            with pytest.raises(asyncio.CancelledError):
                await task
            # 워커 하나 — 이 작업이 끝났으면 실패한 쓰기의 결과는 이미 루프에 닿았다
            await loop.run_in_executor(pool, lambda: None)
            gc.collect()
    finally:
        store.unblock.set()
        loop.set_exception_handler(None)
        pool.shutdown(wait=True)
        side.shutdown(wait=True)

    failures = [e for e in logs if e["event"] == "agent image build record write failed"]
    assert len(failures) == 1
    entry = failures[0]
    assert entry["log_level"] == "error"
    assert entry["error_code"] == ErrorCode.STOR_003
    assert (entry["agent"], entry["agent_version"], entry["image"]) == (
        CUSTOM,
        "0.1.0",
        image_tag(CUSTOM, "0.1.0"),
    )
    assert isinstance(entry["exc_info"], OSError)
    assert unhandled == [], "stdlib 의 'never retrieved' 로만 남으면 필드가 없다"


async def test_a_record_write_failing_without_cancel_propagates_unlogged(builder, monkeypatch):
    """대기가 끊기지 않았으면 실패는 호출자에게 간다 — 같은 실패를 따로 로그하지 않는다."""
    monkeypatch.setattr(images, "log", structlog.get_logger("test"))
    builder.builds = store = _FailingRecordStore()
    store.unblock.set()

    with structlog.testing.capture_logs() as logs, pytest.raises(OSError, match="disk full"):
        await builder.build(CUSTOM)

    assert not [e for e in logs if e["event"] == "agent image build record write failed"]


async def test_loop_shutdown_still_runs_a_queued_built_record(builder, workspace, monkeypatch):
    """``asyncio.run`` 종료가 큐에 있던 기록 · 정리를 취소하지 않는다 (#832).

    루프 태스크 (``to_thread``) 면 종료의 태스크 일괄 취소가 큐의 작업을 지워 building 이 남는다.
    """
    builder.builds = store = _ThreadRecordingStore()
    pool, side = ThreadPoolExecutor(max_workers=1), ThreadPoolExecutor(max_workers=1)
    blocking, unblock = threading.Event(), threading.Event()
    real_build = builder.client.build

    def blocker() -> None:
        blocking.set()
        unblock.wait(timeout=5)

    def build_then_occupy(*args, **kwargs):
        # 굽기를 끝낸 워커가 다음에 집을 작업 — BUILT upsert 보다 먼저 큐에 선다
        pool.submit(blocker)
        return real_build(*args, **kwargs)

    monkeypatch.setattr(builder.client, "build", build_then_occupy)

    async def main() -> None:
        asyncio.get_running_loop().set_default_executor(pool)
        await builder.start(CUSTOM)
        assert await asyncio.get_running_loop().run_in_executor(side, blocking.wait, 5)
        for _ in range(1000):  # 루프 양보만 — BUILT upsert 가 큐에 설 때까지
            if pool._work_queue.qsize():  # noqa: SLF001
                break
            await asyncio.sleep(0)
        assert pool._work_queue.qsize() == 1  # noqa: SLF001

        async def release_on_shutdown() -> None:
            # 종료가 모든 태스크를 한 번에 취소한 뒤에 워커를 푼다 — 취소가 큐보다 먼저 온다
            try:
                await asyncio.Event().wait()
            finally:
                unblock.set()

        asyncio.get_running_loop().create_task(release_on_shutdown())

    try:
        await asyncio.to_thread(asyncio.run, main())
    finally:
        unblock.set()
        pool.shutdown(wait=True)
        side.shutdown(wait=True)

    assert store.written.is_set(), "building 으로 남으면 폴링이 끝나지 않는다"
    assert builder.record_of(CUSTOM, "0.1.0").status == BuildStatus.BUILT
    assert list((workspace / "work").iterdir()) == []


# --- 재시작 지속성 (PR #269 리뷰) ----------------------------------------------------


def test_the_sqlite_store_survives_a_reopen(tmp_path):
    """기록이 프로세스를 넘지 못하면 재시작 후 모든 에이전트가 '빌드된 적 없음' 이 된다."""
    record = BuildRecord(
        agent=CUSTOM,
        version="0.1.0",
        status=BuildStatus.BUILT,
        image=f"aaestro/agent-{CUSTOM}:0.1.0",
        log="Step 1/2",
        updated_at="2026-09-13T00:00:00+00:00",
    )
    SqliteBuildStore(path=tmp_path / "builds.db").upsert(record)

    reopened = SqliteBuildStore(path=tmp_path / "builds.db")

    assert reopened.get(CUSTOM, "0.1.0") == record
    assert list(reopened.list()) == [record]


def test_the_sqlite_store_overwrites_an_earlier_result(tmp_path):
    """실패한 뒤 성공하면 마지막 결과가 남아야 한다 — 배포 게이트가 이것을 본다 (#266)."""
    store = SqliteBuildStore(path=tmp_path / "builds.db")
    store.upsert(
        BuildRecord(agent=CUSTOM, version="0.1.0", status=BuildStatus.FAILED, image="i", error="x")
    )
    store.upsert(BuildRecord(agent=CUSTOM, version="0.1.0", status=BuildStatus.BUILT, image="i"))

    found = SqliteBuildStore(path=tmp_path / "builds.db").get(CUSTOM, "0.1.0")

    assert found.status == BuildStatus.BUILT
    assert found.error is None


# --- 값 없는 거절 (#412) -----------------------------------------------------


@pytest.mark.parametrize(
    ("text", "line"),
    [
        ("FROM MARKER/image:1\r\nRUN a \\\r\n  b \\\r\nFROM aaestro/agent-base:0.1.0\r\n", 1),
        (_BASE.replace("\n", "\r\n") + "USER root\r\nRUN a \\\r\n  b \\\r\nUSER 1000\r\n", 2),
        ("FROM MARKER/image:1\nRUN a \\\n  b \\\r\nFROM aaestro/agent-base:0.1.0\n", 1),
        (_BASE + "\u00a0USER root\n", 2),
        (_BASE + "\u0085USER root\n", 2),
        (_BASE + "\u2028USER root\n", 2),
        (_BASE + "\u3000FROM MARKER/image:1\n", 2),
        ("FROM MARKER/image:1\nRUN true \\\n\u00a0\nFROM aaestro/agent-base:0.1.0\n", 3),
        (_BASE + "USER root\nRUN true \\\n\u00a0# c\nUSER 1000\n", 4),
        (_BASE + "USER -0\n", 2),
        (_BASE + "USER +0\n", 2),
        (_BASE + "USER agent:-0\n", 2),
        ("\n# syntax=MARKER/frontend:1\n" + _BASE, 2),
        ("# check=skip=all\n# Syntax = MARKER/f:1\n" + _BASE, 2),
        (_BASE + "# escape=`\nRUN x\n", 2),
        ("//syntax=MARKER/f:1\n" + _BASE, 1),
        (_BASE + "USER 1000\nRUN echo \\\\\nUSER root\n", 3),
        (_BASE + "RUN echo \\\\ \nADD https://MARKER.example/x /x\n", 2),
        ("FROM python:3.12 AS build\n" + _BASE + "ADD --from=build /o /o\n", 3),
        ("FROM python:3.12 AS build\n" + _BASE + "COPY --from= ../MARKER /y\n", 3),
        ("FROM python:3.12\n" + _BASE + "COPY --from= ../MARKER /y\n", 3),
        ("FROM python:3.12 AS b\n" + _BASE + "COPY --from=\u00b2 /x /y\n", 3),
        ("FROM python:3.12 AS b\n" + _BASE + "COPY --from=\u0660 /x /y\n", 3),
        ('{"syntax": "MARKER/f:1"}\n' + _BASE, 1),
        (_BASE + '{"Syntax":"MARKER"}\n', 2),
        (_BASE + "RUN true \\\n# syntax=MARKER\n  && true\n", 3),
        ("FROM aaestro/agent-base:0.1.0@sha256:" + "a" * 63 + "\n", 1),
        ("FROM aaestro/agent-base:0.1.0@sha256:" + "G" * 64 + "\n", 1),
    ],
)
def test_second_round_bypasses_are_refused(text, line):
    with pytest.raises(AaestroError) as exc_info:
        check_dockerfile(text)

    err = exc_info.value
    assert err.code == ErrorCode.VAL_002
    assert err.details == {"line": line}
    assert "marker" not in (err.message + str(err.details)).lower()


@pytest.mark.parametrize(
    ("text", "line"),
    [
        ("FROM MARKER-image:1\n", 1),
        ("# FROM MARKER-comment\nFROM MARKER-image:1\n", 2),
        ("FROM aaestro/agent-base:0.1.0\nRUN echo hi\nUSER root\n", 3),
        ("FROM aaestro/agent-base:0.1.0\nUSER marker-user\nUSER root\n", 3),
        ("FROM aaestro/agent-base:0.1.0\nRUN mkdir /root/x\nUSER 0\n", 3),
        ("FROM aaestro/agent-base:0.1.0\nRUN echo \x0c\nUSER root\n", 3),
        ("FROM aaestro/agent-base:0.1.0\nRUN x\nADD https://MARKER.example/x /x\n", 3),
        ("FROM aaestro/agent-base:0.1.0\nCOPY a /a\nCOPY /MARKER-path /x\n", 3),
    ],
)
def test_refusals_carry_the_exact_line_not_the_offending_fragment(text, line):
    with pytest.raises(AaestroError) as exc_info:
        check_dockerfile(text)

    err = exc_info.value
    assert "marker" not in (err.message + str(err.details)).lower()
    assert err.details["line"] == line


# --- sqlite 실패는 모든 공개 메서드에서 STOR_003 이고 잠금류만 재시도 가능 (#850) ----------------

_BUILD = BuildRecord(agent=CUSTOM, version="0.1.0", status="built", image="img:0.1.0")
_BUILD_STORE_CALLS = {
    "upsert": lambda s: s.upsert(_BUILD),
    "get": lambda s: s.get(CUSTOM, "0.1.0"),
    "list": lambda s: s.list(),
    "claim": lambda s: s.claim(_BUILD, "a", 10.0, now=0.0),
    "renew": lambda s: s.renew(CUSTOM, "0.1.0", "a", 10.0),
    "finish": lambda s: s.finish(_BUILD, "a"),
    "release": lambda s: s.release(CUSTOM, "0.1.0", "a"),
}


def _opened_build_store(tmp_path):
    path = tmp_path / "builds.db"
    opened = SqliteBuildStore(path=path)
    opened.list()  # 스키마를 만들고 연결을 연다
    return opened, path


def test_build_store_methods_on_a_locked_database_raise_retryable_stor_003(tmp_path):
    from tests.fixtures.sqlite_faults import check_locked_is_retryable

    opened, path = _opened_build_store(tmp_path)

    check_locked_is_retryable(opened, opened._conn, path, _BUILD_STORE_CALLS)


def test_build_store_methods_on_a_broken_schema_raise_permanent_stor_003(tmp_path):
    from tests.fixtures.sqlite_faults import check_broken_is_permanent, drop_tables

    opened, path = _opened_build_store(tmp_path)
    drop_tables(path, ("builds",))

    check_broken_is_permanent(opened, _BUILD_STORE_CALLS)


def test_a_lock_while_opening_the_build_store_is_retryable_and_leaves_no_connection(
    tmp_path, monkeypatch
):
    import sqlite3

    path = tmp_path / "builds.db"
    holder = sqlite3.connect(path)
    holder.execute("BEGIN EXCLUSIVE")
    real_connect = sqlite3.connect
    monkeypatch.setattr(
        sqlite3, "connect", lambda *a, **kw: real_connect(*a, **{**kw, "timeout": 0})
    )
    opened = SqliteBuildStore(path=path)
    try:
        with pytest.raises(AaestroError) as caught:
            opened.list()
    finally:
        holder.rollback()
        holder.close()

    assert isinstance(caught.value.__cause__, sqlite3.OperationalError)
    assert (caught.value.code, caught.value.retryable) == (ErrorCode.STOR_003, True)
    assert opened._conn is None
    assert opened.list() == []


# --- 프로세스 사이의 빌드 점유 (#850) -------------------------------------------------

_KEY = (CUSTOM, "0.1.0")


def _sharing(workspace, path, **kwargs) -> ImageBuilder:
    """같은 기록 파일을 여는 다른 빌더 — 다른 프로세스와 같다 (연결 · 소유자 · 메모리가 따로)."""
    materials = InMemoryMaterialStore()
    materials.put(Materials(agent=CUSTOM, version="0.1.0", files={"src/agent.py": "MARK = 1"}))
    return ImageBuilder(
        catalog=Catalog.under(workspace),
        materials=materials,
        builds=SqliteBuildStore(path=path),
        client=GatedDockerClient(),
        workspace=workspace / "work",
        **kwargs,
    )


async def _never(_seconds: float) -> None:
    await asyncio.Event().wait()


async def _settled(builder: ImageBuilder) -> None:
    """빌드 태스크와 점유 태스크가 끝날 때까지 — 끝나면 임대는 놓였다."""
    waiting = [t for t in (builder.running.get(_KEY), builder.holders.get(_KEY)) if t]
    _, pending = await asyncio.wait(waiting, timeout=5)
    assert not pending, "빌드 · 점유 태스크가 5초 안에 끝나지 않았다"


async def _eventually(condition, *, timeout_s: float = 5.0) -> None:
    """조건이 설 때까지 — 점유 태스크의 갱신은 스레드를 거쳐 틱 수로 셀 수 없다."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    while not condition():
        assert loop.time() < deadline, "조건이 제한 시간 안에 서지 않았다"
        await asyncio.sleep(0.01)


async def test_a_build_in_another_process_is_refused_until_it_ends(workspace, tmp_path):
    """같은 저장소를 쓰는 두 빌더 — 메모리 검사는 서로를 모르므로 저장소의 점유가 가른다."""
    path = tmp_path / "builds.db"
    first, second = _sharing(workspace, path), _sharing(workspace, path)
    second.client.release.set()
    await first.start(CUSTOM)
    assert await asyncio.to_thread(first.client.entered.wait, 5)

    with pytest.raises(AaestroError) as exc_info:
        await second.start(CUSTOM)

    assert exc_info.value.code == ErrorCode.RT_011
    assert second.client.built == []
    assert second.record_of(*_KEY).status == BuildStatus.BUILDING

    first.client.release.set()
    await _settled(first)
    assert (await second.build(CUSTOM)).status == BuildStatus.BUILT
    assert len(second.client.built) == 1


async def test_a_stale_claim_is_taken_after_its_lease_expires(workspace, tmp_path, monkeypatch):
    """굽던 프로세스가 죽으면 (갱신이 멈추면) 임대가 끝난 뒤 다른 쪽이 가져가고, 늦게 끝난
    옛 굽기는 새 빌드의 기록을 덮지 못한다."""
    monkeypatch.setattr(images, "log", structlog.get_logger("test"))
    now = [1000.0]
    path = tmp_path / "builds.db"
    dead = _sharing(workspace, path, lease=BuildLease(clock=lambda: now[0], sleep=_never))
    taker = _sharing(workspace, path, lease=BuildLease(clock=lambda: now[0], sleep=_never))
    await dead.start(CUSTOM)
    assert await asyncio.to_thread(dead.client.entered.wait, 5)
    holder = dead.holders[_KEY]
    holder.cancel()
    await asyncio.wait({holder}, timeout=5)
    assert holder.done()

    with pytest.raises(AaestroError) as exc_info:
        await taker.start(CUSTOM)
    assert exc_info.value.code == ErrorCode.RT_011

    now[0] += 30.0
    assert (await taker.start(CUSTOM)).status == BuildStatus.BUILDING

    with structlog.testing.capture_logs() as logs:
        dead.client.release.set()
        assert (await dead.running[_KEY]).status == BuildStatus.BUILT
    assert taker.record_of(*_KEY).status == BuildStatus.BUILDING, "잃은 쪽은 덮지 못한다"
    assert [e["event"] for e in logs if e["log_level"] == "warning"] == [
        "agent image build record skipped, lease lost"
    ]

    taker.client.release.set()
    assert (await taker.running[_KEY]).status == BuildStatus.BUILT


async def test_a_canceled_build_holds_the_claim_until_docker_build_returns(workspace, tmp_path):
    """취소는 FAILED 를 먼저 쓰지만 굽기 스레드는 아직 돈다 — 그동안 다른 프로세스도 거절한다."""
    path = tmp_path / "builds.db"
    first, second = _sharing(workspace, path), _sharing(workspace, path)
    second.client.release.set()
    await first.start(CUSTOM)
    task = first.running[_KEY]
    assert await asyncio.to_thread(first.client.entered.wait, 5)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert second.record_of(*_KEY).status == BuildStatus.FAILED
    # 점유 태스크는 빌드 태스크의 끝을 보고 다시 판단한다 — 굽기 스레드가 남았으니 끝나면 안 된다.
    # 틱 수가 아니라 시간으로 기다린다: 잘못 놓는 점유 태스크는 이 안에 끝난다 (스레드 한 번)
    holder = first.holders[_KEY]
    await asyncio.wait({holder}, timeout=1.0)
    assert not holder.done(), "굽기 스레드가 도는 동안 점유를 놓았다"

    with pytest.raises(AaestroError) as exc_info:
        await second.start(CUSTOM)
    assert exc_info.value.code == ErrorCode.RT_011

    first.client.release.set()
    await _settled(first)
    assert (await second.build(CUSTOM)).status == BuildStatus.BUILT


def test_a_row_from_before_leases_can_be_claimed(tmp_path):
    """임대 컬럼이 없던 DB 의 행은 만료된 임대다 — building 으로 남은 옛 행이 버전을 막지 않는다."""
    import sqlite3

    path = tmp_path / "builds.db"
    with sqlite3.connect(path) as conn:
        conn.execute(
            "CREATE TABLE builds (agent TEXT NOT NULL, version TEXT NOT NULL, "
            "status TEXT NOT NULL, image TEXT NOT NULL, log TEXT NOT NULL DEFAULT '', "
            "error TEXT, updated_at TEXT NOT NULL, PRIMARY KEY (agent, version))"
        )
        conn.execute(
            "INSERT INTO builds VALUES (?, '0.1.0', 'building', 'img', '', NULL, 't')", (CUSTOM,)
        )
    conn.close()
    store = SqliteBuildStore(path=path)
    building = BuildRecord(CUSTOM, "0.1.0", BuildStatus.BUILDING, "img", updated_at="u")

    assert store.claim(building, "new", 1030.0, now=1000.0)
    assert store.get(CUSTOM, "0.1.0") == building
    assert not store.claim(building, "other", 1060.0, now=1001.0)


@pytest.fixture(params=["memory", "sqlite"])
def build_store(request, tmp_path):
    if request.param == "memory":
        return InMemoryBuildStore()
    return SqliteBuildStore(path=tmp_path / "builds.db")


def _record(status: str) -> BuildRecord:
    return BuildRecord(CUSTOM, "0.1.0", status, "img", updated_at="t")


def test_claim_holds_until_the_lease_ends_or_is_released(build_store):
    assert build_store.claim(_record(BuildStatus.BUILDING), "a", 30.0, now=0.0)
    assert not build_store.claim(_record(BuildStatus.BUILDING), "b", 40.0, now=29.0)
    assert not build_store.claim(_record(BuildStatus.BUILDING), "a", 40.0, now=29.0)

    assert not build_store.renew(CUSTOM, "0.1.0", "b", 60.0)
    assert build_store.renew(CUSTOM, "0.1.0", "a", 60.0)
    assert not build_store.claim(_record(BuildStatus.BUILDING), "b", 90.0, now=59.0)

    build_store.release(CUSTOM, "0.1.0", "b")  # 남의 것은 놓지 못한다
    assert not build_store.claim(_record(BuildStatus.BUILDING), "b", 90.0, now=59.0)
    build_store.release(CUSTOM, "0.1.0", "a")
    assert build_store.claim(_record(BuildStatus.BUILDING), "b", 90.0, now=59.0)
    assert build_store.claim(_record(BuildStatus.BUILDING), "a", 200.0, now=90.0), "만료 뒤"


def test_finish_by_a_lost_owner_does_not_overwrite(build_store):
    """점유를 잃은 쪽의 결과 기록은 새 소유자의 기록을 덮지 못한다 — 임대는 그대로다."""
    build_store.claim(_record(BuildStatus.BUILDING), "a", 30.0, now=0.0)
    assert build_store.claim(_record(BuildStatus.BUILDING), "b", 60.0, now=30.0)

    assert not build_store.finish(_record(BuildStatus.BUILT), "a")
    assert build_store.get(CUSTOM, "0.1.0").status == BuildStatus.BUILDING
    assert build_store.finish(_record(BuildStatus.FAILED), "b")
    assert build_store.get(CUSTOM, "0.1.0").status == BuildStatus.FAILED
    assert not build_store.claim(_record(BuildStatus.BUILDING), "a", 90.0, now=59.0)


def test_a_missing_row_cannot_be_renewed_or_finished(build_store):
    assert not build_store.renew(CUSTOM, "0.1.0", "a", 30.0)
    assert not build_store.finish(_record(BuildStatus.BUILT), "a")
    assert build_store.get(CUSTOM, "0.1.0") is None


async def test_the_holder_renews_while_baking_and_stops_when_the_claim_is_lost(gated, monkeypatch):
    """굽는 동안 ``margin_s`` 마다 미루고, 남이 가져간 것을 알면 ERROR 를 남기고 멈춘다."""
    monkeypatch.setattr(images, "log", structlog.get_logger("test"))
    now = [0.0]
    paused, parked, resume = [False], asyncio.Event(), asyncio.Event()

    async def tick(seconds: float) -> None:
        if paused[0]:
            # 다음 갱신 전에 세운다 — 스레드의 갱신이 심어 둔 소유자를 덮지 않게
            parked.set()
            await resume.wait()
        now[0] += seconds
        await asyncio.sleep(0)

    gated.lease = BuildLease(clock=lambda: now[0], sleep=tick)
    store = gated.builds
    with structlog.testing.capture_logs() as logs:
        await gated.start(CUSTOM)
        await _eventually(lambda: store._leases[_KEY][1] > 30.0)  # noqa: SLF001
        paused[0] = True
        await asyncio.wait_for(parked.wait(), timeout=5)

        store._leases[_KEY] = ("other", now[0] + 1000.0)  # noqa: SLF001
        resume.set()
        done, _ = await asyncio.wait({gated.holders[_KEY]}, timeout=5)
        assert done, "잃은 뒤에도 점유 태스크가 끝나지 않았다"

    assert [e["event"] for e in logs if e["log_level"] == "error"] == [
        "agent image build lease lost"
    ]
    assert store._leases[_KEY][0] == "other", "잃은 점유는 놓지 않는다"  # noqa: SLF001
    gated.client.release.set()
    await gated.running[_KEY]
    assert gated.record_of(*_KEY).status == BuildStatus.BUILDING


class _BrokenLeaseStore(InMemoryBuildStore):
    """임대 갱신 · 놓기가 잠금 STOR_003 으로 실패하는 저장소."""

    def __init__(self, *, renew_fails: bool, release_fails: bool) -> None:
        super().__init__()
        self.renew_fails, self.release_fails = renew_fails, release_fails
        self.renewals = 0

    def _locked(self) -> AaestroError:
        return AaestroError(
            category=ErrorCategory.STORAGE,
            code=ErrorCode.STOR_003,
            message="build lease could not be renewed",
            retryable=True,
        )

    def renew(self, agent: str, version: str, owner: str, lease_until: float) -> bool:
        self.renewals += 1
        if self.renew_fails:
            raise self._locked()
        return super().renew(agent, version, owner, lease_until)

    def release(self, agent: str, version: str, owner: str) -> None:
        if self.release_fails:
            raise self._locked()
        super().release(agent, version, owner)


async def test_a_holder_that_cannot_renew_gives_up_at_its_stop_time(gated, monkeypatch):
    """갱신이 계속 실패해도 정지 시각에서 ERROR 를 남기고 끝난다 — 쉬지 않고 돌지 않는다."""
    monkeypatch.setattr(images, "log", structlog.get_logger("test"))
    now = [0.0]

    async def tick(seconds: float) -> None:
        now[0] += max(seconds, 0.0)  # asyncio.sleep 처럼 음수는 곧바로 돌아온다
        await asyncio.sleep(0)

    gated.lease = BuildLease(clock=lambda: now[0], sleep=tick)
    gated.builds = store = _BrokenLeaseStore(renew_fails=True, release_fails=False)
    with structlog.testing.capture_logs() as logs:
        await gated.start(CUSTOM)
        done, _ = await asyncio.wait({gated.holders[_KEY]}, timeout=5)

    assert done, "정지 시각을 지나도 점유 태스크가 끝나지 않았다"
    assert store.renewals == 2, "10초 · 20초에 한 번씩 — 정지 시각 (임대 30 − 여유 10) 에서 멈춘다"
    warnings = [e for e in logs if e["event"] == "agent image build lease renewal failed"]
    assert [(e["log_level"], e["error_code"]) for e in warnings] == [
        ("warning", ErrorCode.STOR_003)
    ] * 2
    assert [e["event"] for e in logs if e["log_level"] == "error"] == [
        "agent image build lease lost"
    ]
    gated.client.release.set()
    await gated.running[_KEY]


async def test_a_release_failure_is_logged_and_the_lease_left_to_expire(gated, monkeypatch):
    monkeypatch.setattr(images, "log", structlog.get_logger("test"))
    gated.builds = store = _BrokenLeaseStore(renew_fails=False, release_fails=True)
    gated.client.release.set()
    with structlog.testing.capture_logs() as logs:
        assert (await gated.build(CUSTOM)).status == BuildStatus.BUILT
        done, _ = await asyncio.wait({gated.holders[_KEY]}, timeout=5)
        assert done

    failures = [e for e in logs if e["event"] == "agent image build lease release failed"]
    assert [(e["log_level"], e["error_code"]) for e in failures] == [
        ("warning", ErrorCode.STOR_003)
    ]
    assert store._leases[_KEY][1] > 0, "놓지 못한 임대는 만료를 기다린다"  # noqa: SLF001


class _ExplodingLeaseStore(InMemoryBuildStore):
    """renew 가 처음 N 번, release 가 항상 AaestroError 가 아닌 예외를 던지는 저장소."""

    def __init__(self, *, renew_explosions: int = 0, release_explodes: bool = False) -> None:
        super().__init__()
        self.renew_explosions, self.release_explodes = renew_explosions, release_explodes
        self.released = 0

    def renew(self, agent: str, version: str, owner: str, lease_until: float) -> bool:
        if self.renew_explosions and lease_until > 0:
            self.renew_explosions -= 1
            raise RuntimeError("renew exploded")
        return super().renew(agent, version, owner, lease_until)

    def release(self, agent: str, version: str, owner: str) -> None:
        self.released += 1
        if self.release_explodes:
            raise RuntimeError("release exploded")
        super().release(agent, version, owner)


async def test_an_unexpected_renew_error_is_logged_and_the_lease_kept_while_baking(
    gated, monkeypatch
):
    monkeypatch.setattr(images, "log", structlog.get_logger("test"))
    now = [0.0]

    async def tick(seconds: float) -> None:
        now[0] += max(seconds, 0.0)
        await asyncio.sleep(0)

    gated.lease = BuildLease(clock=lambda: now[0], sleep=tick)
    gated.builds = store = _ExplodingLeaseStore(renew_explosions=1)
    with structlog.testing.capture_logs() as logs:
        await gated.start(CUSTOM)
        holder = gated.holders[_KEY]
        await _eventually(lambda: store.renew_explosions == 0)
        await _eventually(lambda: now[0] >= 20)  # 다음 주기에 다시 미뤘다
        assert store.released == 0, "굽기가 도는 동안에는 놓지 않는다"
        assert store._leases[_KEY][1] > 0  # noqa: SLF001
        gated.client.release.set()
        await gated.running[_KEY]
        done, _ = await asyncio.wait({holder}, timeout=5)

    assert done
    assert holder.exception() is None
    errors = [
        e for e in logs if e["event"] == "agent image build lease renewal failed unexpectedly"
    ]
    assert [(e["agent"], e["image"], e["error_code"]) for e in errors] == [
        (CUSTOM, f"aaestro/agent-{CUSTOM}:0.1.0", ErrorCode.INTERNAL_001)
    ]
    assert store.released == 1, "굽기가 끝난 뒤에 놓는다"
    assert gated.record_of(*_KEY).status == BuildStatus.BUILT


async def test_an_unexpected_clock_error_in_the_holder_is_logged_without_releasing(
    gated, monkeypatch
):
    monkeypatch.setattr(images, "log", structlog.get_logger("test"))

    calls = [0]

    def broken_clock() -> float:
        calls[0] += 1
        if calls[0] > 1:  # start 의 점유 시각은 통과하고 holder 의 첫 읽기에서 터진다
            raise RuntimeError("clock exploded")
        return 0.0

    gated.lease = BuildLease(clock=broken_clock, sleep=_never)
    gated.builds = store = _ExplodingLeaseStore()
    with structlog.testing.capture_logs() as logs:
        await gated.start(CUSTOM)
        holder = gated.holders[_KEY]
        done, _ = await asyncio.wait({holder}, timeout=5)

    assert done
    assert holder.exception() is None
    errors = [e for e in logs if e["event"] == "agent image build lease holder failed unexpectedly"]
    assert [(e["agent"], e["image"], e["error_code"]) for e in errors] == [
        (CUSTOM, f"aaestro/agent-{CUSTOM}:0.1.0", ErrorCode.INTERNAL_001)
    ]
    assert store.released == 0, "굽기 중일 수 있어 놓지 않는다"
    gated.client.release.set()
    await gated.running[_KEY]


async def test_an_unexpected_release_error_is_logged_and_hides_no_result(gated, monkeypatch):
    monkeypatch.setattr(images, "log", structlog.get_logger("test"))
    gated.builds = _ExplodingLeaseStore(release_explodes=True)
    gated.client.release.set()
    with structlog.testing.capture_logs() as logs:
        await gated.start(CUSTOM)
        holder = gated.holders[_KEY]
        await gated.running[_KEY]
        assert gated.record_of(*_KEY).status == BuildStatus.BUILT
        done, _ = await asyncio.wait({holder}, timeout=5)
        assert done

    assert holder.exception() is None
    errors = [
        e for e in logs if e["event"] == "agent image build lease release failed unexpectedly"
    ]
    assert [(e["agent"], e["image"], e["error_code"]) for e in errors] == [
        (CUSTOM, f"aaestro/agent-{CUSTOM}:0.1.0", ErrorCode.INTERNAL_001)
    ]


async def test_the_holder_renews_while_baking_fills_the_default_executor(gated):
    """굽기가 기본 실행기를 다 차지해도 임대는 미뤄진다 — 갱신이 그 뒤에 줄 서면 만료된다 (#850)."""
    loop = asyncio.get_running_loop()
    crowded = ThreadPoolExecutor(max_workers=1)  # 유일한 워커를 docker build 가 쥔다
    loop.set_default_executor(crowded)
    now = [0.0]

    async def tick(seconds: float) -> None:
        now[0] += seconds
        await asyncio.sleep(0)

    gated.lease = BuildLease(clock=lambda: now[0], sleep=tick)
    gated.builds = store = _BrokenLeaseStore(renew_fails=False, release_fails=False)
    try:
        await gated.start(CUSTOM)
        await _eventually(gated.client.entered.is_set)
        # 굽기 대역은 5초 뒤 스스로 풀린다 — 그보다 짧게 기다려야 줄 선 갱신과 갈린다
        await _eventually(lambda: store.renewals >= 3, timeout_s=2.0)
        assert gated.running[_KEY].done() is False, "굽기가 끝나기 전에 갱신돼야 한다"
    finally:
        gated.client.release.set()
        await _settled(gated)
        crowded.shutdown(wait=True)


# --- 같은 빌더 안의 빌드도 소유자가 다르다 (#850) -------------------------------------


def _holder_of(store) -> tuple[str, float]:
    """기록 행의 (소유자, 임대 만료)."""
    if isinstance(store, InMemoryBuildStore):
        return store._leases[_KEY]  # noqa: SLF001
    import sqlite3

    with contextlib.closing(sqlite3.connect(store.path)) as conn:
        return conn.execute(
            "SELECT owner, lease_until FROM builds WHERE agent = ? AND version = ?", _KEY
        ).fetchone()


async def test_an_earlier_build_of_the_same_builder_cannot_touch_the_next_one(gated, build_store):
    """빌더가 같아도 빌드마다 소유자가 달라 옛 빌드의 쓰기 · 갱신 · 놓기가 새 빌드에 닿지 않는다."""
    gated.builds = build_store
    gated.client.release.set()
    assert (await gated.build(CUSTOM)).status == BuildStatus.BUILT
    await _settled(gated)
    old_owner, _ = _holder_of(build_store)

    gated.client.release.clear()
    await gated.start(CUSTOM)
    new_owner, lease_until = _holder_of(build_store)
    assert old_owner != new_owner
    assert old_owner.startswith(gated.lease.owner) and new_owner.startswith(gated.lease.owner)

    assert not build_store.finish(_failed_record(), old_owner)
    assert not build_store.renew(CUSTOM, "0.1.0", old_owner, lease_until + 100.0)
    build_store.release(CUSTOM, "0.1.0", old_owner)
    assert _holder_of(build_store) == (new_owner, lease_until)
    assert build_store.get(*_KEY).status == BuildStatus.BUILDING

    gated.client.release.set()
    assert (await gated.running[_KEY]).status == BuildStatus.BUILT
    await _settled(gated)


def _failed_record() -> BuildRecord:
    return BuildRecord(CUSTOM, "0.1.0", BuildStatus.FAILED, "img", error="x", updated_at="t")


class _HeldFailedStore(InMemoryBuildStore):
    """FAILED 결과 쓰기를 붙잡는다 — 취소 콜백의 늦은 쓰기를 고정된 순서로 만든다."""

    def __init__(self) -> None:
        super().__init__()
        self.entered, self.unblock = threading.Event(), threading.Event()

    def finish(self, record: BuildRecord, owner: str) -> bool:
        if record.status == BuildStatus.FAILED:
            self.entered.set()
            self.unblock.wait(timeout=5)
        return super().finish(record, owner)


async def test_a_start_waits_for_the_previous_builds_late_write_before_claiming(gated):
    """앞선 빌드의 점유 태스크가 놓은 뒤 늦게 오는 취소 기록이 끝나야 새 빌드가 점유한다."""
    gated.builds = store = _HeldFailedStore()
    await gated.start(CUSTOM)
    first = gated.running[_KEY]
    second = asyncio.ensure_future(gated.start(CUSTOM))
    first.cancel()  # 첫 태스크의 취소 콜백은 `second` 가 앞선 점유 태스크를 기다리는 동안 돈다
    try:
        assert await asyncio.to_thread(store.entered.wait, 5), "취소 기록이 시작되지 않았다"
        done, _ = await asyncio.wait({second}, timeout=1.0)
        assert not done, "앞선 빌드의 기록 쓰기가 끝나기 전에 점유했다"
    finally:
        store.unblock.set()

    record = await asyncio.wait_for(second, timeout=5)
    assert record.status == BuildStatus.BUILDING
    assert gated.record_of(*_KEY).status == BuildStatus.BUILDING
    gated.client.release.set()
    assert (await gated.running[_KEY]).status == BuildStatus.BUILT
    await _settled(gated)


async def test_two_starts_waiting_on_the_previous_build_claim_once(gated):
    """앞선 빌드의 늦은 쓰기를 함께 기다린 두 `start` 중 하나만 잡고 다른 하나는 RT_011 이다."""
    gated.builds = store = _HeldFailedStore()
    await gated.start(CUSTOM)
    first = gated.running[_KEY]
    waiters = [asyncio.ensure_future(gated.start(CUSTOM)) for _ in range(2)]
    first.cancel()
    try:
        assert await asyncio.to_thread(store.entered.wait, 5), "취소 기록이 시작되지 않았다"
    finally:
        store.unblock.set()

    done, pending = await asyncio.wait(waiters, timeout=5)
    for left in pending:
        left.cancel()
    assert not pending, "새 빌드를 기다리며 붙잡혔다 — 겹친 start 는 곧바로 RT_011 이어야 한다"
    claimed = [w.result() for w in done if w.exception() is None]
    refused = [w.exception() for w in done if w.exception() is not None]
    assert [r.status for r in claimed] == [BuildStatus.BUILDING]
    assert [(type(e), e.code) for e in refused] == [(AaestroError, ErrorCode.RT_011)]

    gated.client.release.set()
    assert (await asyncio.wait_for(gated.running[_KEY], timeout=5)).status == BuildStatus.BUILT
    await _settled(gated)


# --- 빌드 컨텍스트의 링크 containment (#994) ----------------------------------------------

LINK_KINDS = ("skillsets", "promptsets", "memorysets", "skillpacks", "decisionsets")
SECRET = "host-secret-content"


FILENAMES = {
    "skillsets": "skillset.yaml",
    "promptsets": "promptset.yaml",
    "memorysets": "memoryset.yaml",
    "skillpacks": "skillpack.yaml",
    "decisionsets": "decisionset.yaml",
}


def _declared_pack(workspace: Path, kind: str, version: str = "0.1.0") -> Path:
    """``kind`` 종류의 모듈 ``pack@version`` 을 만들고 매니페스트에 선언한다."""
    root = workspace / "modules" / kind / "pack" / version
    write(root / FILENAMES[kind], {"kind": kind})
    declare(workspace, kind, f"{kind}/pack@{version}")
    return root


def _escaping_link(kind: str, workspace: Path, shape: str, outside: Path) -> Path:
    """``shape`` 모양의 버전 디렉토리 밖 링크를 선언한 모듈 안에 만든다 — 대상은 전부 tmp 안이다."""
    version = _declared_pack(workspace, kind)
    link = version / "leak.txt"
    target = outside / "secret.txt"
    target.write_text(SECRET, encoding="utf-8")
    if shape == "absolute":
        link.symlink_to(target)
    elif shape == "relative_out":
        link.symlink_to(os.path.relpath(target, link.parent))
    elif shape == "dangling":
        link.symlink_to("nowhere.txt")
    elif shape == "loop":
        link.symlink_to("leak.txt")
    elif shape == "kind_root":  # 같은 종류 루트 안이라도 버전 디렉토리 밖이면 잡혀야 한다
        sibling = version.parent / "0.2.0" / "sibling.txt"
        sibling.parent.mkdir()
        sibling.write_text(SECRET, encoding="utf-8")
        link.symlink_to("../0.2.0/sibling.txt")
    return link


@pytest.mark.parametrize("kind", LINK_KINDS)
@pytest.mark.parametrize("shape", ["absolute", "relative_out", "dangling", "loop", "kind_root"])
async def test_a_link_leaving_a_module_version_fails_the_build_before_docker(
    builder, workspace, docker, tmp_path_factory, kind, shape
):
    outside = tmp_path_factory.mktemp("outside")
    link = _escaping_link(kind, workspace, shape, outside)

    record = await builder.build(CUSTOM)

    assert record.status == BuildStatus.FAILED
    assert docker.contexts == [], "Docker 는 불리지 않는다"
    assert builder.record_of(CUSTOM, "0.1.0").status == BuildStatus.FAILED
    assert "MOD_003" in record.error
    assert str(outside) not in record.error and SECRET not in record.error
    # 링크를 치우면 점유가 풀려 있어 같은 버전을 다시 굽는다 (RT_011 이 아니다)
    link.unlink()
    again = await builder.build(CUSTOM)
    assert again.status == BuildStatus.BUILT
    assert all(SECRET not in content for content in docker.contexts[0].values())


def _manifest(builder: ImageBuilder) -> AgentManifest:
    return builder.catalog.agent(CUSTOM)


def test_the_copy_error_carries_no_link_target(builder, workspace, tmp_path_factory):
    outside = tmp_path_factory.mktemp("outside")
    _escaping_link("skillsets", workspace, "absolute", outside)
    context = workspace / "ctx"
    context.mkdir()

    with pytest.raises(AaestroError) as exc_info:
        builder._copy_modules(context, _manifest(builder))

    err = exc_info.value
    assert (err.category, err.code, err.retryable) == (
        ErrorCategory.MODULE,
        ErrorCode.MOD_003,
        False,
    )
    assert str(outside) not in f"{err.message} {err.details} {err.__cause__!r}"
    # 어느 모듈인지 말한다 — 레지스트리 Containment 에러와 같은 결 (ref 만, 호스트 경로는 없다)
    assert err.message.startswith("invalid module file in skillsets/pack@0.1.0: ")
    assert err.details["module_ref"] == "skillsets/pack@0.1.0"
    assert str(workspace) not in f"{err.message} {err.details}"
    assert not (context / "modules" / "promptsets").exists(), "복사가 시작되기 전에 거절한다"


def test_a_version_directory_outside_its_root_is_refused_without_walking_it(
    builder, workspace, tmp_path_factory
):
    """버전 디렉토리가 종류 루트 밖으로 해석되면 그 호스트 트리를 훑지 않고 MOD_001 이다.

    밖의 트리에는 링크 검사가 잡을 절대 링크가 있다 — 훑었다면 MOD_003 이 먼저 났다.
    """
    outside = tmp_path_factory.mktemp("outside")
    write(outside / "skillset.yaml", {"kind": "Skillset"})
    (outside / "leak.txt").symlink_to("/etc/hostname")
    pack = workspace / "modules" / "skillsets" / "pack"
    pack.mkdir(parents=True)
    (pack / "0.1.0").symlink_to(outside, target_is_directory=True)
    declare(workspace, "skillsets", "skillsets/pack@0.1.0")
    context = workspace / "ctx"
    context.mkdir()

    with pytest.raises(AaestroError) as exc_info:
        builder._copy_modules(context, _manifest(builder))

    assert exc_info.value.code == ErrorCode.MOD_001
    assert not (context / "modules").exists()


def test_the_copy_error_prints_no_line_separator_from_a_link_name(
    builder, workspace, tmp_path_factory
):
    outside = tmp_path_factory.mktemp("outside")
    version = _declared_pack(workspace, "skillsets")
    (version / "le\u2028ak.txt").symlink_to(outside)
    context = workspace / "ctx"
    context.mkdir()

    with pytest.raises(AaestroError) as exc_info:
        builder._copy_modules(context, _manifest(builder))

    err = exc_info.value
    assert "\u2028" not in f"{err.message} {err.details}"


def test_a_relative_link_inside_the_version_is_still_copied(builder, workspace):
    version = _declared_pack(workspace, "decisionsets")
    (version / "real.txt").write_text("inside", encoding="utf-8")
    (version / "alias.txt").symlink_to("real.txt")
    context = workspace / "ctx"
    context.mkdir()

    builder._copy_modules(context, _manifest(builder))

    copied = context / "modules" / "decisionsets" / "pack" / "0.1.0"
    assert (copied / "alias.txt").read_text(encoding="utf-8") == "inside"


async def test_only_declared_module_versions_reach_the_build_context(builder, workspace, docker):
    """#435 — 선언하지 않은 모듈 (다른 이름 · 다른 버전 · 다른 종류) 은 컨텍스트에 없다."""
    _declared_pack(workspace, "skillsets")
    write(workspace / "modules" / "skillsets" / "pack" / "0.2.0" / "skillset.yaml", {})
    write(workspace / "modules" / "skillsets" / "other" / "0.1.0" / "skillset.yaml", {})
    write(workspace / "modules" / "promptsets" / "spare" / "0.1.0" / "promptset.yaml", {})
    write(workspace / "modules" / "memorysets" / "mem" / "0.1.0" / "memoryset.yaml", {})
    (workspace / "modules" / "skillsets" / "stray.txt").write_text("x", encoding="utf-8")

    record = await builder.build(CUSTOM)

    assert record.status == BuildStatus.BUILT
    modules = sorted(p for p in docker.contexts[0] if p.startswith("modules/"))
    assert modules == [
        "modules/promptsets/solo/0.1.0/promptset.yaml",
        "modules/skillsets/pack/0.1.0/skillset.yaml",
    ]


# --- 스킬셋 requirements (#436) -------------------------------------------------------


def _skillset(workspace: Path, name: str, requirements: str | None) -> str:
    root = workspace / "modules" / "skillsets" / name / "0.1.0"
    write(root / "skillset.yaml", {"kind": "Skillset"})
    if requirements is not None:
        (root / "requirements.txt").write_text(requirements, encoding="utf-8")
    return f"skillsets/{name}@0.1.0"


def _declare_skillsets(workspace: Path, *refs: str) -> None:
    path = workspace / "agents" / CUSTOM / "manifest.yaml"
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    document["spec"]["skillsets"] = [{"ref": ref} for ref in refs]
    write(path, document)


async def test_declared_skillset_requirements_are_installed_and_undeclared_ones_are_not(
    builder, workspace, docker
):
    declared = _skillset(workspace, "needs", "six==1.16.0\n# 주석\nrequests>=2\n")
    other = _skillset(workspace, "plain", None)
    _skillset(workspace, "undeclared", "evilpkg==6.6.6\n")
    _declare_skillsets(workspace, declared, other)

    record = await builder.build(CUSTOM)

    assert record.status == BuildStatus.BUILT
    context = docker.contexts[0]
    assert context["skillset-requirements.txt"] == "six==1.16.0\nrequests>=2\n"
    assert context["Dockerfile"] == images.with_requirements(SKELETON_DOCKERFILE)
    assert "pip install --no-cache-dir -c" in context["Dockerfile"]
    check_dockerfile(context["Dockerfile"])  # 붙인 뒤에도 규약 안이다


async def test_requirements_are_installed_under_a_user_dockerfile_too(builder, workspace, docker):
    """운영자 Dockerfile 이 requirements 를 몰라도 설치가 조용히 빠지지 않는다."""
    _declare_skillsets(workspace, _skillset(workspace, "needs", "six==1.16.0\n"))
    builder.materials.put(
        Materials(agent=CUSTOM, version="0.1.0", files={"Dockerfile": VALID_DOCKERFILE})
    )

    await builder.build(CUSTOM)

    dockerfile = docker.contexts[0]["Dockerfile"]
    assert dockerfile.startswith(VALID_DOCKERFILE)
    assert dockerfile.endswith("USER 1000:1000\n")
    assert "-r /usr/local/share/aaestro/skillset-requirements.txt" in dockerfile


async def test_without_requirements_the_dockerfile_is_unchanged(builder, workspace, docker):
    _declare_skillsets(workspace, _skillset(workspace, "plain", None))

    await builder.build(CUSTOM)

    assert docker.contexts[0]["Dockerfile"] == SKELETON_DOCKERFILE
    assert "skillset-requirements.txt" not in docker.contexts[0]


async def test_conflicting_pins_fail_the_build_before_docker(builder, workspace, docker):
    _declare_skillsets(
        workspace,
        _skillset(workspace, "a", "six==1.16.0\n"),
        _skillset(workspace, "b", "Six==1.15.0\n"),
    )

    record = await builder.build(CUSTOM)

    assert record.status == BuildStatus.FAILED
    assert "MOD_002" in record.error
    assert docker.built == []


async def test_a_requirement_option_fails_the_build_before_docker(builder, workspace, docker):
    _declare_skillsets(workspace, _skillset(workspace, "a", "--index-url https://evil\n"))

    record = await builder.build(CUSTOM)

    assert record.status == BuildStatus.FAILED
    assert "VAL_002" in record.error
    assert "evil" not in record.error
    assert docker.built == []


@pytest.mark.parametrize(
    "tail",
    [
        "RUN true \\\n",
        "RUN echo ready \\\n# comment",  # 주석 뒤에 숨은 열린 이어 쓰기 (QA 재현)
        "RUN echo ready \\\n\n\n",
        "RUN echo ready \\\n# comment\n\n",
    ],
)
def test_a_dockerfile_ending_in_a_continuation_does_not_take_the_install_step(tail):
    dockerfile = VALID_DOCKERFILE + tail
    check_dockerfile(dockerfile)  # 붙이기 전에는 규약 안이다 — 문제는 붙인 뒤의 해석이다

    with pytest.raises(AaestroError) as exc_info:
        images.with_requirements(dockerfile)

    assert exc_info.value.code == ErrorCode.VAL_002


def test_a_dockerfile_ending_in_a_comment_takes_the_install_step():
    result = images.with_requirements(VALID_DOCKERFILE + "RUN true\n# trailing comment\n")

    check_dockerfile(result)
    assert result.endswith(images._INSTALL_REQUIREMENTS)


async def test_a_hard_linked_skillpack_file_fails_the_build_before_docker(
    builder, workspace, docker, tmp_path_factory
):
    """copytree 는 하드링크를 새 파일로 복사한다 — 루트 밖 호스트 파일이 이미지에 실린다."""
    outside = tmp_path_factory.mktemp("outside")
    secret = outside / "secret.txt"
    secret.write_text(SECRET, encoding="utf-8")
    pack = _declared_pack(workspace, "skillpacks")
    os.link(secret, pack / "leak-name.txt")

    record = await builder.build(CUSTOM)

    assert record.status == BuildStatus.FAILED
    assert docker.contexts == []
    assert "MOD_003" in record.error and SECRET not in record.error
    assert "leak-name" not in record.error


async def test_a_special_skillpack_file_fails_the_build_before_docker(builder, workspace, docker):
    pack = _declared_pack(workspace, "skillpacks")
    os.mkfifo(pack / "pipe-name")

    record = await builder.build(CUSTOM)

    assert record.status == BuildStatus.FAILED
    assert docker.contexts == []
    assert "MOD_003" in record.error and "pipe-name" not in record.error


async def test_a_build_without_a_skillpacks_root_skips_it(builder, workspace, docker):
    import dataclasses

    roots = dataclasses.replace(builder.catalog.roots, skillpacks=None)
    object.__setattr__(builder.catalog, "roots", roots)

    record = await builder.build(CUSTOM)

    assert record.status == BuildStatus.BUILT


def test_an_unreadable_module_directory_keeps_no_path_in_the_chain(builder, workspace):
    """모듈 디렉토리를 읽지 못한 OSError (경로) 가 문맥에 남지 않는다 (#1125)."""
    hidden = _declared_pack(workspace, "skillsets") / "secret_marker_xyz"
    hidden.mkdir()
    hidden.chmod(0)
    context = workspace / "ctx"
    context.mkdir()
    try:
        with pytest.raises(AaestroError) as exc_info:
            builder._copy_modules(context, _manifest(builder))
    finally:
        hidden.chmod(0o700)

    assert exc_info.value.code == ErrorCode.MOD_003
    assert "secret_marker_xyz" not in chain_text(exc_info.value)
