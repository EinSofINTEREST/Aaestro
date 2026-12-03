"""import 계약 헬퍼 자체의 테스트 (#433)."""

from __future__ import annotations

from pathlib import Path

from tests.fixtures.import_contract import role_dependencies

PYPROJECT = """
[project]
name = "aaestro"
dependencies = ["pydantic>=2"]

[project.optional-dependencies]
agent = ["aaestro[memory]", "mcp>=2"]
memory = ["psycopg[binary]>=3", "aaestro[agent]"]
egress = []
"""


def test_role_dependencies_expands_self_referenced_extras(tmp_path: Path) -> None:
    # 이미지의 pip install 은 자기 참조 extra 까지 설치한다 — 대조도 같아야 한다 (순환 포함)
    (tmp_path / "pyproject.toml").write_text(PYPROJECT, encoding="utf-8")

    assert role_dependencies("agent", tmp_path) == {"pydantic", "mcp", "psycopg"}
    assert role_dependencies("egress", tmp_path) == {"pydantic"}
