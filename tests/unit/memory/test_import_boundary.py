"""Memory Service 프로세스의 import 경계.

Memory Service 는 control plane 의존 (langgraph · runtime) 없이 뜬다 — 이미지에
그것들이 없어도, 느리게 뜨지도 않게 한다 (#431). ``catalog`` 를 lazy 로 import 하는
bootstrap 경로를 실제로 탄 뒤에 검사한다.
"""

from __future__ import annotations

from pathlib import Path

from tests.fixtures.import_contract import (
    REPO_ROOT,
    assert_allowlist_matches_closure,
    assert_dependencies_classified,
    assert_forbidden_disjoint_from_image,
    assert_no_forbidden_imports,
    modules_of,
)

# 새 import 가 생기면 이 상수를 고치는 것이 곧 결정이다
FORBIDDEN_INTERNAL = (
    "aaestro.orchestrator",
    "aaestro.runtime",
    "aaestro.agentd",
    "aaestro.cli",
    "aaestro.ui",
    # 의존성 이름이 아닌 모듈 — pyproject 에 없어도 끌려오면 안 된다
    "langchain",
)

# 서드파티는 pyproject 의존성 이름으로 선언하고 모듈 이름은 유도한다 (#504)
FORBIDDEN_DEPENDENCIES = (
    "langgraph",
    "langgraph-checkpoint-postgres",
    "langgraph-checkpoint-redis",
    "langchain-core",
    "docker",
    "a2a-sdk",
    "mcp",
    "httpx2",
    "anthropic",
    "websockets",
)
ALLOWED_DEPENDENCIES = {
    "pydantic": "core 계약",
    "structlog": "로깅",
    "prometheus-client": "메트릭",
    "tenacity": "재시도",
    "jinja2": "promptset 렌더 — core 와 함께 설치된다",
    "pyyaml": "설정 로드",
    "httpx": "판정 지점 호출",
    "fastapi": "Memory Service 서버",
    "uvicorn": "Memory Service 서버",
    "psycopg": "postgres 백엔드",
}
# 이 역할 이미지가 설치하는 pyproject extra (#433)
EXTRA = "memory"
FORBIDDEN = (*FORBIDDEN_INTERNAL, *modules_of(FORBIDDEN_DEPENDENCIES))
# 실리는 aaestro 소스는 deployments/docker/image-sources.toml 이 정한다 (#434)
ROLE = "memory"

BOOTSTRAP = """
import sys
from pathlib import Path

from aaestro.config import load_config
from aaestro.memory.bootstrap import build_deployment

root = Path(sys.argv[1])
in_memory = {{"AAESTRO_MEMORY__PATH": '":memory:"'}}
config = load_config("dev", config_dir=root / "configs", environ=in_memory)
{body}
"""


def test_image_sources_match_the_import_closure() -> None:
    assert_allowlist_matches_closure(ROLE)


def test_forbidden_modules_are_not_in_the_image_sources() -> None:
    # 금지 목록은 allow 의 사본이 아니다 — toml 에 한 줄 더해 통과시키는 길을 막는다
    assert_forbidden_disjoint_from_image(ROLE, FORBIDDEN_INTERNAL)


def test_every_runtime_dependency_is_classified() -> None:
    assert_dependencies_classified(FORBIDDEN_DEPENDENCIES, ALLOWED_DEPENDENCIES, extra=EXTRA)


def _run(body: str, root: Path = REPO_ROOT) -> None:
    assert_no_forbidden_imports(BOOTSTRAP.format(body=body), FORBIDDEN, role=ROLE, repo_root=root)


def test_main_import_pulls_no_control_plane_modules() -> None:
    assert_no_forbidden_imports("import aaestro.memory.__main__", FORBIDDEN, role=ROLE)


def test_token_bootstrap_path_pulls_no_control_plane_modules(token_root: Path) -> None:
    _run("build_deployment(config, root=root)", token_root)


def test_registry_bootstrap_path_pulls_no_control_plane_modules() -> None:
    _run("build_deployment(config, root=root, access=object())")
