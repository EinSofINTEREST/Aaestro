"""The control plane process serves conversation sessions (#1164, #1163 item 2).

`__main__` 조립을 그대로 지나 세션 라우트가 열리는지, 설정의 sqlite 세션 저장소에 쓰는지, 이
프로세스가 구동한 run 의 종료가 세션 큐를 잇도록 배선되는지 본다.
"""

from __future__ import annotations

from typing import Any

import httpx
import yaml

from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.orchestrator import __main__ as entrypoint
from aaestro.orchestrator.sessions import SqliteSessionStore
from tests.fixtures.keys import ECHO


class NoDockerDeployments:
    """Docker 데몬 없이 조립만 본다 — launcher 는 대역 위에 둔다."""

    def __init__(self) -> None:
        from aaestro.runtime.docker.engine import DockerEngine
        from aaestro.runtime.launcher import AgentLauncher
        from tests.fixtures.fake_docker import FakeDockerClient

        self.launcher = AgentLauncher(engine=DockerEngine(client=FakeDockerClient()))
        self.author = None

    def in_use(self, kind: str, name: str) -> bool:
        return False

    def sidecar_hosts(self, deployment_id: str, agent: str) -> dict[str, str]:
        return {}

    def get(self, deployment_id: str):
        raise AaestroError(category=ErrorCategory.NOT_FOUND, code=ErrorCode.NF_001, message="x")

    def deployments(self) -> list[Any]:
        return []

    async def reattach(self):
        return []


def serve(tmp_path, monkeypatch, orchestrator: dict[str, Any]) -> dict[str, Any]:
    (tmp_path / "local.yaml").write_text(
        yaml.safe_dump(
            {
                "orchestrator": {"run_store": str(tmp_path / "runs.db"), "control_port": 18999}
                | orchestrator
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("AAESTRO_ENV", "local")
    monkeypatch.setenv("AAESTRO_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(entrypoint, "_setup_observability", lambda: None)
    monkeypatch.setattr(entrypoint, "_deployment_manager", lambda *a, **k: NoDockerDeployments())
    served: dict[str, Any] = {}
    real_create_app = entrypoint.create_app

    def capture_create_app(*args: Any, **kwargs: Any):
        served["sessions"] = kwargs.get("sessions")
        return real_create_app(*args, **kwargs)

    monkeypatch.setattr(entrypoint, "create_app", capture_create_app)
    monkeypatch.setattr(entrypoint.uvicorn, "run", lambda app, **_k: served.__setitem__("app", app))
    entrypoint.main()
    return served


async def test_the_process_serves_sessions_from_the_configured_store(tmp_path, monkeypatch):
    path = tmp_path / "sessions.db"
    served = serve(tmp_path, monkeypatch, {"session_store": str(path)})

    transport = httpx.ASGITransport(app=served["app"])
    async with httpx.AsyncClient(transport=transport, base_url="http://cp") as api:
        created = await api.post("/v1/sessions", json={"target": {"agent": ECHO, "input_key": "q"}})

    assert created.status_code == 201, created.text
    reopened = SqliteSessionStore(path=str(path))
    try:
        assert reopened.get(created.json()["session_id"]) is not None
    finally:
        reopened.close()
    sessions = served["sessions"]
    assert sessions.runs is not None and sessions.direct is not None
    assert sessions.runs.on_run_ended == sessions.run_ended


async def test_without_a_session_store_the_routes_are_absent(tmp_path, monkeypatch):
    served = serve(tmp_path, monkeypatch, {})

    transport = httpx.ASGITransport(app=served["app"])
    async with httpx.AsyncClient(transport=transport, base_url="http://cp") as api:
        response = await api.get("/v1/sessions")

    assert served["sessions"] is None
    assert response.status_code == 404
