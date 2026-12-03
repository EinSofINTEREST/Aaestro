"""A decision on unchanged declarations does not parse them again (#322).

헬퍼가 아니라 배선을 본다 — 레지스트리 판정이 선언 기본 권한 (`MemoryBaseline`) 을 거쳐
`catalog.agent()` · `catalog.group()` 에 닿을 때 두 번째 판정은 파서를 부르지 않는다.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from aaestro import catalog as catalog_module
from aaestro.access.baselines import MemoryBaseline
from aaestro.access.model import Mode, Outcome, ResourceKind
from aaestro.access.registry import AccessRegistry
from aaestro.access.store import InMemoryAccessStore
from aaestro.catalog import Catalog
from tests.fixtures.access import KNOWLEDGE, access_workspace, age, agent, group, write


@pytest.fixture
def registry(tmp_path: Path) -> AccessRegistry:
    root = access_workspace(tmp_path)
    write(
        root / "groups" / "research.yaml",
        group(
            "research",
            {
                "memory": {
                    "spaces": [
                        {
                            "ref": "memorysets/domain-knowledge@0.1.0",
                            "as": "knowledge",
                            "mode": "rw",
                        }
                    ]
                }
            },
        ),
    )
    age(root)  # 방금 쓴 파일은 캐시되지 않는다
    catalog = Catalog.under(root)
    return AccessRegistry(
        store=InMemoryAccessStore(),
        catalog=catalog,
        baselines={ResourceKind.MEMORY: MemoryBaseline(catalog)},
    )


@pytest.fixture
def reads(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    seen: list[Path] = []
    original = catalog_module.load_yaml

    def counting(path: Path) -> dict:
        seen.append(path)
        return original(path)

    monkeypatch.setattr(catalog_module, "load_yaml", counting)
    return seen


def _decide(registry: AccessRegistry):
    return registry.decide("worker", ResourceKind.MEMORY, KNOWLEDGE, Mode.RO)


def test_a_repeated_decision_does_not_parse_the_declarations_again(registry, reads):
    first = _decide(registry)
    parsed_once = len(reads)
    second = _decide(registry)

    assert parsed_once == 2, "에이전트와 그룹 선언"
    assert len(reads) == parsed_once
    assert second.outcome is first.outcome is Outcome.ALLOW


def test_a_changed_declaration_reaches_the_next_decision(registry, reads, tmp_path):
    assert _decide(registry).outcome is Outcome.ALLOW
    write(tmp_path / "agents" / "worker" / "manifest.yaml", agent("worker"))  # 그룹을 떠난다

    assert _decide(registry).outcome is Outcome.DENY
    assert [p.name for p in reads].count("manifest.yaml") == 2


def test_bench_cached_memory_decision(registry, benchmark):
    _decide(registry)  # 캐시를 채운다

    decision = benchmark(_decide, registry)

    assert decision.agent == "worker"
