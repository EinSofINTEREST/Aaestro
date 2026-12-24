"""Channel gateway 프로세스의 import 경계 (#366).

게이트웨이는 플랫폼 자격을 쥐는 경계 프로세스다 — control plane (langgraph · runtime) · 에이전트
(agentd · a2a · mcp) 쪽 의존이 따라오면 안 된다. ``build`` 를 실제로 타 catalog 경로까지 본다.
"""

from __future__ import annotations

from tests.fixtures.import_contract import (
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
    "aaestro.protocols",
    "aaestro.egress",
    "aaestro.access",
    "aaestro.memory",
    "langchain",
)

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
    "psycopg",
)
ALLOWED_DEPENDENCIES = {
    "pydantic": "core 계약 · 채널 선언 스키마",
    "structlog": "로깅",
    "prometheus-client": "메트릭",
    "tenacity": "run 제출 재시도",
    "jinja2": "core 와 함께 설치된다 — 게이트웨이 경로는 쓰지 않는다",
    "pyyaml": "채널 선언 로드",
    "httpx": "control plane 클라이언트",
    "fastapi": "공통 의존성 — 게이트웨이는 서버를 열지 않는다",
    "uvicorn": "공통 의존성 — 게이트웨이는 서버를 열지 않는다",
    "websockets": "Slack Socket Mode 연결 (channels extra)",
}
EXTRA = "channels"
FORBIDDEN = (*FORBIDDEN_INTERNAL, *modules_of(FORBIDDEN_DEPENDENCIES))
# 실리는 aaestro 소스는 deployments/docker/image-sources.toml 이 정한다 (#434)
ROLE = "channels"

BUILD_PATH = """
import pathlib
from aaestro.channels.__main__ import build
from aaestro.channels.platforms.fake import FakeAdapter
from aaestro.channels.settings import channel_settings
from aaestro.observability.metrics import Metrics

root = pathlib.Path({root!r})
(root / "channels").mkdir(parents=True, exist_ok=True)
(root / "channels" / "ops.yaml").write_text(
    "apiVersion: aaestro/v1\\nkind: Channel\\nmetadata: {{name: ops, version: 0.1.0}}\\n"
    "spec:\\n  platform: telegram\\n  secrets: {{bot: OPS_BOT}}\\n"
    "  bindings: [{{match: {{direct: true}}, target: {{agent: helper, input_key: q}}}}]\\n"
    "  users: {{allow: [u1]}}\\n"
)
env = {{
    "AAESTRO_CHANNEL_CONTROL_URL": "http://control",
    "AAESTRO_CHANNEL_TOKEN": "t",
    "AAESTRO_CHANNEL_STORE": str(root / "channels.db"),
    "AAESTRO_REPO_ROOT": str(root),
    "OPS_BOT": "b",
}}
gateways, _, _ = build(channel_settings(env), env, metrics=Metrics(),
                       adapters={{"telegram": lambda c, s: FakeAdapter()}})
assert len(gateways) == 1
"""


def test_image_sources_match_the_import_closure() -> None:
    assert_allowlist_matches_closure(ROLE)


def test_forbidden_modules_are_not_in_the_image_sources() -> None:
    # 금지 목록은 allow 의 사본이 아니다 — toml 에 한 줄 더해 통과시키는 길을 막는다
    assert_forbidden_disjoint_from_image(ROLE, FORBIDDEN_INTERNAL)


def test_every_runtime_dependency_is_classified() -> None:
    assert_dependencies_classified(FORBIDDEN_DEPENDENCIES, ALLOWED_DEPENDENCIES, extra=EXTRA)


def test_main_import_pulls_no_control_plane_or_agent_modules() -> None:
    assert_no_forbidden_imports(
        "import aaestro.channels.__main__\nimport aaestro.channels.platforms.slack",
        FORBIDDEN,
        role=ROLE,
    )


def test_build_path_pulls_no_control_plane_or_agent_modules(tmp_path) -> None:
    assert_no_forbidden_imports(BUILD_PATH.format(root=str(tmp_path)), FORBIDDEN, role=ROLE)
