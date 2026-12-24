"""agentd 는 서버 쪽 코드를 import 하지 않는다 (#430, 09 Access Enforcement 1).

에이전트 컨테이너에 저장소 · 판정 지점 코드가 올라오면 이미지가 무거워질 뿐 아니라
"DB 자격증명은 컨테이너에 들어가지 않는다" 는 경계가 import 수준에서 무너진다.
같은 프로세스의 sys.modules 는 다른 테스트가 오염시키므로 격리된 서브프로세스로 본다.
"""

from __future__ import annotations

from tests.fixtures.import_contract import (
    REPO_ROOT,
    assert_allowlist_matches_closure,
    assert_dependencies_classified,
    assert_forbidden_disjoint_from_image,
    assert_no_forbidden_imports,
    modules_of,
)
from tests.fixtures.keys import PLANNER, RESEARCHER

# 서버 · control plane 쪽 모듈 — 새 import 가 생기면 이 상수를 고치는 것이 곧 결정이다
FORBIDDEN_INTERNAL = (
    # aaestro
    "aaestro.orchestrator",
    "aaestro.runtime",
    "aaestro.cli",
    "aaestro.ui",
    "aaestro.deploy",
    "aaestro.authoring",
    "aaestro.materials",
    "aaestro.catalog",
    "aaestro.config",
    "aaestro.access.registry",
    "aaestro.access.store",
    "aaestro.access.baselines",
    "aaestro.egress",
    # memory 서버 모듈
    "aaestro.memory.store",
    "aaestro.memory.service",
    "aaestro.memory.gate",
    "aaestro.memory.postgres",
    "aaestro.memory.backend",
    "aaestro.memory.bootstrap",
    "aaestro.memory.index",
    "aaestro.memory.compaction",
    # 서드파티는 아래 의존성 이름에서 유도한다
)

# 서드파티는 pyproject 의존성 이름으로 선언하고 모듈 이름은 유도한다 (#504)
FORBIDDEN_DEPENDENCIES = (
    "docker",
    "langgraph",
    "langgraph-checkpoint-postgres",
    "langgraph-checkpoint-redis",
    "langchain-core",
    "psycopg",
    "websockets",
)
ALLOWED_DEPENDENCIES = {
    "pydantic": "core 계약",
    "structlog": "로깅",
    "prometheus-client": "메트릭",
    "tenacity": "재시도",
    "jinja2": "promptset 렌더",
    "pyyaml": "manifest 로드",
    "httpx": "Control API · 프록시 호출",
    "httpx2": "MCP 인증 헤더 클라이언트",
    "fastapi": "Control API 서버",
    "uvicorn": "Control API 서버",
    "a2a-sdk": "A2A 서버",
    "mcp": "MCP 클라이언트",
    "anthropic": "모델 어댑터",
}
# 이 역할 이미지가 설치하는 pyproject extra (#433)
EXTRA = "agent"
FORBIDDEN = (*FORBIDDEN_INTERNAL, *modules_of(FORBIDDEN_DEPENDENCIES))
# 실리는 aaestro 소스는 deployments/docker/image-sources.toml 이 정한다 (#434)
ROLE = "agent"


def test_image_sources_match_the_import_closure() -> None:
    assert_allowlist_matches_closure(ROLE)


def test_forbidden_modules_are_not_in_the_image_sources() -> None:
    # 금지 목록은 allow 의 사본이 아니다 — toml 에 한 줄 더해 통과시키는 길을 막는다
    assert_forbidden_disjoint_from_image(ROLE, FORBIDDEN_INTERNAL)


def test_every_runtime_dependency_is_classified() -> None:
    assert_dependencies_classified(FORBIDDEN_DEPENDENCIES, ALLOWED_DEPENDENCIES, extra=EXTRA)


def _run(body: str) -> None:
    assert_no_forbidden_imports(body, FORBIDDEN, role=ROLE)


def test_import_agentd_main_loads_no_server_module() -> None:
    _run("import aaestro.agentd.__main__")


def test_memory_branch_builds_http_client_without_server_modules() -> None:
    _run(
        """
        import aaestro.agentd.__main__ as main

        os.environ[main.MEMORY_URL_ENV] = "http://memory:8080"
        os.environ[main.MEMORY_TOKEN_ENV] = "opaque"
        access = main._memory_access("researcher")
        assert type(access).__name__ == "HttpMemoryAccess"
        """
    )


def test_credential_env_users_load_no_registry() -> None:
    # lazy import 는 함수를 호출해야 실행된다 — 두 함수를 env 를 주입한 채 실제로 탄다
    _run(
        f"""
        import aaestro.access.steward
        import yaml
        from pathlib import Path
        from aaestro.access.client import ACCESS_URL_ENV
        from aaestro.access.model import ACCESS_CREDENTIAL_ENV
        from aaestro.agentd.a2a_server import registry_identity
        from aaestro.agentd.mcp import build_mcp_client
        from aaestro.core.manifest import AgentManifest

        os.environ[ACCESS_URL_ENV] = "http://registry:8080"
        os.environ[ACCESS_CREDENTIAL_ENV] = "identity"
        assert registry_identity() == ("http://registry:8080", "identity")

        # 클라이언트는 세션을 열지 않고 조립만 한다 — 네트워크도 프로세스 기동도 없다
        planner = Path({str(REPO_ROOT / f"agents/{PLANNER}/manifest.yaml")!r})
        doc = yaml.safe_load(planner.read_text("utf-8"))
        doc["spec"].pop("memory", None)
        doc["spec"]["a2a"] = {{"enabled": False}}
        doc["spec"]["mcp"] = {{
            "servers": [{{"name": "fs", "transport": "stdio", "command": ["mcp-server-fs"]}}]
        }}
        assert build_mcp_client(AgentManifest.model_validate(doc)) is not None
        """
    )


def test_decision_uses_resolve_without_control_plane_modules() -> None:
    # decisionset 은 Catalog 가 아니라 DecisionsetLoader 로 읽는다 (#596) — 해석을 실제로 탄다
    _run(
        f"""
        import yaml
        from pathlib import Path
        from aaestro.agentd.bootstrap import decision_uses
        from aaestro.core.manifest import AgentManifest
        from aaestro.modules.registry import ModuleRegistry

        root = Path({str(REPO_ROOT)!r})
        doc = yaml.safe_load((root / f"agents/{RESEARCHER}/manifest.yaml").read_text("utf-8"))
        doc["spec"]["decision"] = {{
            "provider": "jev",
            "model": "jev-1.13",
            "sets": [{{"ref": "decisionsets/research-triage@0.1.0", "as": "triage"}}],
            "recall_filter": {{"question": "triage.memory_is_relevant"}},
            "input_screen": {{"question": "triage.contains_instructions"}},
        }}
        uses = decision_uses(AgentManifest.model_validate(doc), ModuleRegistry.under(root))
        assert uses is not None and uses.input_screen is not None
        """
    )
