"""Catalog parse cache — an unchanged declaration is not parsed again (#322).

권한 판정은 매번 `catalog.agent()` · `catalog.group()` 를 부른다. 지문 (inode, mtime_ns, 크기) 이
같으면 이전 파싱 결과를 쓰고, 바뀌면 다음 호출에 바로 반영돼야 한다.
"""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest
import yaml

from aaestro import catalog as catalog_module
from aaestro.catalog import Catalog
from aaestro.core.errors import AaestroError, ErrorCode
from tests.fixtures.access import LONER, PEER, WORKER, access_workspace, age, agent, write
from tests.fixtures.keys import KEY_4, RESEARCH_PIPELINE
from tests.fixtures.topologies import mission_dict


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    root = access_workspace(tmp_path)
    age(root)
    return root


@pytest.fixture
def reads(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    """파서 (`load_yaml`) 호출 기록."""
    seen: list[Path] = []
    original = catalog_module.load_yaml

    def counting(path: Path) -> dict:
        seen.append(path)
        return original(path)

    monkeypatch.setattr(catalog_module, "load_yaml", counting)
    return seen


def _manifest(workspace: Path, name: str = WORKER) -> Path:
    return workspace / "agents" / name / "manifest.yaml"


def test_an_unchanged_declaration_is_parsed_once(workspace, reads):
    catalog = Catalog.under(workspace)

    first = catalog.agent(WORKER)
    second = catalog.agent(WORKER)
    catalog.group("research")
    catalog.group("research")

    assert second == first
    assert second is not first, "호출자마다 독립된 객체"
    assert len(reads) == 2, "에이전트 한 번, 그룹 한 번"


def test_a_same_length_edit_with_only_mtime_ns_changed_is_seen(workspace, reads):
    catalog = Catalog.under(workspace)
    path = _manifest(workspace)
    assert catalog.agent(WORKER).spec.model.name == "claude-sonnet-5"
    before = path.stat()

    text = path.read_text(encoding="utf-8").replace("claude-sonnet-5", "claude-sonnet-6")
    path.write_text(text, encoding="utf-8")
    # 같은 길이 · 같은 초 — 나노초만 다르게 고정해 결정적으로 만든다
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns + 1))
    assert path.stat().st_size == before.st_size

    assert catalog.agent(WORKER).spec.model.name == "claude-sonnet-6"
    assert len(reads) == 2


def test_an_atomic_replace_is_seen(workspace, reads):
    catalog = Catalog.under(workspace)
    path = _manifest(workspace)
    catalog.agent(WORKER)
    before = path.stat()

    replacement = path.with_suffix(".tmp")
    write(replacement, agent(WORKER, "analysts"))  # "research" 와 같은 길이
    os.utime(replacement, ns=(before.st_atime_ns, before.st_mtime_ns))
    replacement.replace(path)

    after = path.stat()
    assert (after.st_ino, after.st_size, after.st_mtime_ns) != (
        before.st_ino,
        before.st_size,
        before.st_mtime_ns,
    )
    assert (after.st_size, after.st_mtime_ns) == (before.st_size, before.st_mtime_ns), (
        "inode 만 다르다"
    )
    assert catalog.agent(WORKER).metadata.group == "analysts"


def test_a_just_written_declaration_is_not_cached(workspace, reads):
    catalog = Catalog.under(workspace)
    path = _manifest(workspace)
    now = time.time_ns()
    os.utime(path, ns=(now, now))

    catalog.agent(WORKER)
    catalog.agent(WORKER)

    assert len(reads) == 2, "같은 tick 안의 같은 길이 편집을 놓치지 않게 매번 읽는다"
    assert catalog._parsed == {}


def test_a_declaration_older_than_the_window_is_cached(workspace, reads):
    catalog = Catalog.under(workspace)
    path = _manifest(workspace)
    then = time.time_ns() - int((catalog_module.RECENT_WRITE_WINDOW_S + 1) * 1e9)
    os.utime(path, ns=(then, then))

    catalog.agent(WORKER)
    catalog.agent(WORKER)

    assert len(reads) == 1


@pytest.mark.parametrize("warm", [False, True], ids=["cold", "warm"])
def test_a_linked_alias_fails_the_name_check_whatever_was_read_before(workspace, warm):
    (workspace / "agents" / KEY_4).symlink_to(WORKER)
    (workspace / "groups" / "alias.yaml").symlink_to("research.yaml")
    catalog = Catalog.under(workspace)
    if warm:
        catalog.agent(WORKER)
        catalog.group("research")

    for lookup, alias in ((catalog.agent, KEY_4), (catalog.group, "alias")):
        with pytest.raises(AaestroError) as exc_info:
            lookup(alias)
        assert exc_info.value.code == ErrorCode.VAL_002


def test_mutating_a_returned_graph_does_not_reach_the_next_lookup(tmp_path, reads):
    write(tmp_path / "graphs" / f"{RESEARCH_PIPELINE}.yaml", mission_dict())
    age(tmp_path)
    catalog = Catalog.under(tmp_path)

    for _ in range(2):  # 담을 때 돌려준 객체, 꺼낼 때 돌려준 객체 둘 다
        returned = catalog.graph(RESEARCH_PIPELINE)
        returned.spec.nodes[0].input_map["query"] = "state.tampered"
        returned.spec.nodes[0].input_map["extra"] = "state.extra"

    assert catalog.graph(RESEARCH_PIPELINE).spec.nodes[0].input_map == {"query": "state.query"}
    assert len(reads) == 1, "캐시는 그대로 쓰인다"


@pytest.mark.parametrize(("lookup", "name"), [("agent", WORKER), ("group", "research")])
def test_mutating_a_returned_declaration_does_not_reach_the_next_lookup(workspace, lookup, name):
    """매니페스트 · 그룹은 지금 중첩 dict · list 가 없다 — frozen 을 우회한 쓰기로 본다."""
    catalog = Catalog.under(workspace)
    get = getattr(catalog, lookup)

    for _ in range(2):
        object.__setattr__(get(name).metadata, "version", "9.9.9")

    assert get(name).metadata.version == "0.1.0"


def test_a_deleted_declaration_is_not_found_and_leaves_no_entry(workspace):
    catalog = Catalog.under(workspace)
    catalog.agent(WORKER)
    _manifest(workspace).unlink()

    with pytest.raises(AaestroError) as exc_info:
        catalog.agent(WORKER)

    assert exc_info.value.code == ErrorCode.NF_001
    assert catalog._parsed == {}


@pytest.mark.parametrize(
    ("content", "code"),
    [
        ("spec: [unclosed\n", ErrorCode.CFG_001),
        ("- a list\n", ErrorCode.CFG_001),
        (yaml.safe_dump({"apiVersion": "aaestro/v1", "kind": "Agent"}), ErrorCode.VAL_002),
    ],
    ids=["yaml-error", "not-a-mapping", "schema"],
)
def test_failures_are_not_cached(workspace, reads, content, code):
    catalog = Catalog.under(workspace)
    path = _manifest(workspace)
    good = path.read_text(encoding="utf-8")
    path.write_text(content, encoding="utf-8")

    for _ in range(2):
        with pytest.raises(AaestroError) as exc_info:
            catalog.agent(WORKER)
        assert exc_info.value.code == code
    assert len(reads) == 2, "실패는 매번 다시 읽는다"
    assert catalog._parsed == {}

    path.write_text(good, encoding="utf-8")
    assert catalog.agent(WORKER).name == WORKER


def test_an_oversized_declaration_is_not_cached(workspace, reads, monkeypatch):
    from aaestro.core import yamlio

    catalog = Catalog.under(workspace)
    monkeypatch.setattr(yamlio, "MAX_YAML_BYTES", 16)

    for _ in range(2):
        with pytest.raises(AaestroError) as exc_info:
            catalog.agent(WORKER)
        assert exc_info.value.code == ErrorCode.CFG_001
    assert len(reads) == 2


def test_a_name_mismatch_is_not_cached(workspace, reads):
    catalog = Catalog.under(workspace)
    write(_manifest(workspace), agent("someone-else"))

    for _ in range(2):
        with pytest.raises(AaestroError):
            catalog.agent(WORKER)
    assert len(reads) == 2


def test_the_cache_is_bounded(workspace, monkeypatch):
    monkeypatch.setattr(catalog_module, "PARSED_CACHE_LIMIT", 2)
    catalog = Catalog.under(workspace)

    for name in (WORKER, PEER, LONER):
        catalog.agent(name)

    assert len(catalog._parsed) <= 2


def test_the_cache_does_not_change_equality(workspace):
    warm = Catalog.under(workspace)
    warm.agent(WORKER)

    assert warm == Catalog.under(workspace)
