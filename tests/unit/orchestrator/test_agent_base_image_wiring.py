"""설정 `runtime.agent_base_image` 가 컨테이너 생성 인자까지 가야 한다 (#1098).

설정 필드만 있고 읽는 코드가 없으면 재료 없는 에이전트는 늘 기본 이미지로 뜬다 —
조립 (`_deployment_manager`) 이 만든 launcher 로 실제로 기동해 Docker 대역이 받은 인자를 본다.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
import yaml

from aaestro.config import load_config
from aaestro.orchestrator import __main__ as entrypoint
from aaestro.runtime.docker import client as docker_client
from aaestro.runtime.secret_source import EnvSecretSource
from aaestro.runtime.spec import DEFAULT_BASE_IMAGE
from tests.fixtures.builders import make_manifest
from tests.fixtures.fake_docker import FakeDockerClient


async def started_image(tmp_path, monkeypatch, runtime: dict, **manifest_overrides) -> str:
    (tmp_path / "local.yaml").write_text(yaml.safe_dump({"runtime": runtime}), encoding="utf-8")
    config = load_config("local", config_dir=tmp_path, environ={})
    docker = FakeDockerClient()
    monkeypatch.setattr(docker_client, "SdkDockerClient", lambda: docker)
    orchestrator = MagicMock(deployment_store=tmp_path / "deployments.db")
    manager = entrypoint._deployment_manager(
        config,
        MagicMock(),
        store_root=tmp_path,
        orchestrator=orchestrator,
        secrets=EnvSecretSource({}),
    )
    manager.launcher.groups = lambda _name: None  # 카탈로그 대역에는 그룹이 없다
    await manager.launcher.start(make_manifest(**manifest_overrides), deployment="dep-test")
    return docker.created[0]["image"]


async def test_configured_base_image_reaches_the_container(tmp_path, monkeypatch):
    image = await started_image(
        tmp_path, monkeypatch, {"agent_base_image": "aaestro/agent-base:9.9.9"}
    )

    assert image == "aaestro/agent-base:9.9.9"


async def test_unset_base_image_falls_back_to_the_default(tmp_path, monkeypatch):
    assert await started_image(tmp_path, monkeypatch, {}) == DEFAULT_BASE_IMAGE


@pytest.mark.parametrize("declared", ["acme/custom-agent:1.0.0"])
async def test_manifest_image_wins_over_the_configured_base(tmp_path, monkeypatch, declared):
    manifest = make_manifest()
    spec = manifest.spec.model_copy(
        update={"runtime": manifest.spec.runtime.model_copy(update={"image": declared})}
    )

    image = await started_image(
        tmp_path,
        monkeypatch,
        {"agent_base_image": "aaestro/agent-base:9.9.9"},
        spec=spec,
    )

    assert image == declared
