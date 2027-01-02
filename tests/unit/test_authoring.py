"""Writing declarations — nothing reaches disk without passing validation (#242)."""

from __future__ import annotations

import contextlib
import fcntl
import multiprocessing
import os
import shutil
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import yaml

from aaestro.authoring import DECLARATION_LOCK_NAME, Author, _serialize
from aaestro.catalog import Catalog
from aaestro.core.errors import AaestroError, ErrorCode
from aaestro.core.manifest import AgentManifest
from aaestro.core.topology import GraphTopology
from aaestro.core.yamlio import MAX_YAML_BYTES, load_yaml_file
from aaestro.materials import InMemoryMaterialStore, Materials, SqliteMaterialStore
from tests.fixtures.declarations import publish_global_memorysets
from tests.fixtures.keys import KEY_1, KEY_2, KEY_3
from tests.fixtures.topologies import mission_dict

REPO_ROOT = Path(__file__).resolve().parents[2]

# 선언 키는 ULID 다 (#1137) — 실행마다 만들지 않고 고정값을 쓴다
ALPHA, BETA, PIPELINE = KEY_1, KEY_2, KEY_3
DRAFT = "01mahqfhm0m6dx39cf9s01crsf"
G = "01mahqfhv3s20zfpm89ygf49an"
OTHER = "01mahqfj261kv70jm0nn8x1ex1"
TWO = "01mahqfj99b6a8xdvdsg4cbv75"
ONE = "01mahqfjgcqsehpzrsdc9xnzfe"
OK = "01mahqfjqj5qhmgey7p0ghfks8"
BAD = "01mahqfjz2qvh9yp3wz3fwhr9x"
NOPE = "01mahqfkb7r8m3x2tv5w0ydgnc"
NOBODY = "01mahqgmny40rm2zqbx8zn68em"
GHOST = "01mahqgmwzzfhh2a1t0b92665e"
FAT = "01mahqgn40ggre7p9nwbn8ez3t"
EDGE = "01mahqhhgzpkh7317871v0a9rn"
OVER = "01mahqhhr6c1h6nz887y10azgt"
SOLO = "01mahqgnb7w23mst0jc962r056"
ORPHAN = "01mahqfkc9p4q1z6hk8jbrewsa"


def write(path: Path, document: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")


def promptset(name: str = "solo", version: str = "0.1.0") -> dict:
    return {
        "apiVersion": "aaestro/v1",
        "kind": "Promptset",
        "metadata": {"name": name, "version": version},
        "spec": {
            "engine": "jinja2",
            "templates": {
                "default": {"file": "t.j2"},
                "step": {"file": "s.j2"},
                "system": {"file": "t.j2"},
            },
        },
    }


def agent(
    name: str, version: str = "0.1.0", *, promptset_ref: str = "promptsets/solo@0.1.0"
) -> AgentManifest:
    return AgentManifest.model_validate(
        {
            "apiVersion": "aaestro/v1",
            "kind": "Agent",
            "metadata": {"name": name, "version": version},
            "spec": {
                "model": {"provider": "anthropic", "name": "claude-sonnet-5"},
                "promptset": {"ref": promptset_ref},
            },
        }
    )


def graph(
    name: str, version: str = "1.0.0", *, agent_name: str = ALPHA, agent_version: str = "0.1.0"
) -> GraphTopology:
    return GraphTopology.model_validate(
        {
            "apiVersion": "aaestro/v1",
            "kind": "Graph",
            "metadata": {"name": name, "version": version},
            "spec": {
                "mode": "mission",
                "goal": "test",
                "state": {"schema": "aaestro.graphs.schemas:ResearchState"},
                "nodes": [{"id": "step", "agent": f"agents/{agent_name}@{agent_version}"}],
                "edges": [{"from": "START", "to": "step"}, {"from": "step", "to": "END"}],
            },
        }
    )


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    write(tmp_path / "modules" / "promptsets" / "solo" / "0.1.0" / "promptset.yaml", promptset())
    for template in ("t", "s"):
        (tmp_path / "modules" / "promptsets" / "solo" / "0.1.0" / f"{template}.j2").write_text(
            "ok\n", encoding="utf-8"
        )
    write(
        tmp_path / "agents" / ALPHA / "manifest.yaml",
        agent(ALPHA).model_dump(mode="json", by_alias=True, exclude_none=True),
    )
    # 실제 저장소의 global.yaml 을 그대로 쓴다 — 손으로 만든 최소 문서는 스키마와 어긋난다
    write(
        tmp_path / "groups" / "global.yaml",
        yaml.safe_load((REPO_ROOT / "groups" / "global.yaml").read_text(encoding="utf-8")),
    )
    publish_global_memorysets(tmp_path)
    (tmp_path / "graphs").mkdir()
    return tmp_path


@pytest.fixture
def author(workspace: Path) -> Author:
    return Author(catalog=Catalog.under(workspace))


# --- 검증 없이 쓰지 않는다 ------------------------------------------------------------


def test_a_valid_graph_is_written_as_readable_yaml(author, workspace):
    path = author.create_graph(graph(PIPELINE))

    assert path == workspace / "graphs" / f"{PIPELINE}.yaml"
    text = path.read_text(encoding="utf-8")
    assert list(yaml.safe_load(text)) == ["apiVersion", "kind", "metadata", "spec"]
    assert Catalog.under(workspace).graph(PIPELINE) == graph(PIPELINE)


def test_a_graph_that_fails_validation_never_touches_disk(author, workspace):
    """검증 실패한 초안은 파일이 생기지 않는다 — 이것이 이 API 의 요점이다."""
    with pytest.raises(AaestroError) as excinfo:
        author.create_graph(graph(BAD, agent_name=NOBODY))

    assert excinfo.value.code == ErrorCode.VAL_001
    assert not (workspace / "graphs" / "bad.yaml").exists()
    assert any(NOBODY in str(f) for f in excinfo.value.details["findings"])


def test_validate_reports_findings_without_saving(author, workspace):
    report = author.validate(graphs=[graph(DRAFT, agent_name=NOBODY)])

    assert not report.ok
    assert not (workspace / "graphs" / "draft.yaml").exists()


def test_a_draft_graph_can_reference_a_saved_agent(author):
    """저장된 것 + 초안을 함께 검증한다 — 초안 그래프가 기존 에이전트를 참조하는 것이 보통이다."""
    assert author.validate(graphs=[graph(DRAFT)]).ok


def test_a_draft_agent_is_checked_even_when_no_graph_references_it(author):
    report = author.validate(agents=[agent(ORPHAN, promptset_ref="promptsets/absent@9.9.9")])

    assert not report.ok


def test_a_draft_agent_that_breaks_a_saved_graph_is_rejected(author):
    """에이전트 초안이 기존 그래프를 깨뜨릴 수 있다 — 함께 본다."""
    author.create_graph(graph(PIPELINE))

    report = author.validate(agents=[agent(ALPHA, "0.2.0")])

    # pipeline 은 agents/alpha@0.1.0 을 참조한다 — 초안이 0.2.0 으로 덮으면 그 ref 가 깨진다
    assert not report.ok


# --- 키는 만들기가 발급하고, 저장은 갱신뿐이다 (#1133) ----------------------------------


def test_saving_an_unknown_graph_is_not_found_and_writes_nothing(author, workspace):
    with pytest.raises(AaestroError) as excinfo:
        author.save_graph(PIPELINE, graph(PIPELINE))

    assert excinfo.value.code == ErrorCode.NF_001
    assert not (workspace / "graphs" / f"{PIPELINE}.yaml").exists()


def test_saving_an_unknown_agent_is_not_found_and_writes_nothing(author, workspace):
    with pytest.raises(AaestroError) as excinfo:
        author.save_agent(BETA, agent(BETA))

    assert excinfo.value.code == ErrorCode.NF_001
    assert not (workspace / "agents" / BETA).exists()


def test_save_all_with_one_unknown_key_writes_nothing(author, workspace):
    author.create_graph(graph(PIPELINE))
    before = (workspace / "graphs" / f"{PIPELINE}.yaml").read_bytes()

    with pytest.raises(AaestroError) as excinfo:
        author.save_all(graphs={PIPELINE: graph(PIPELINE, "1.1.0")}, agents={BETA: agent(BETA)})

    assert excinfo.value.code == ErrorCode.NF_001
    assert (workspace / "graphs" / f"{PIPELINE}.yaml").read_bytes() == before
    assert not (workspace / "agents" / BETA).exists()


def test_creating_over_a_saved_key_fails_and_keeps_the_file(author, workspace):
    author.create_graph(graph(PIPELINE))
    before = (workspace / "graphs" / f"{PIPELINE}.yaml").read_bytes()

    with pytest.raises(AaestroError) as excinfo:
        author.create_graph(graph(PIPELINE, "2.0.0"))

    assert excinfo.value.code == ErrorCode.STOR_003 and excinfo.value.retryable
    assert (workspace / "graphs" / f"{PIPELINE}.yaml").read_bytes() == before


def test_a_file_that_appears_after_the_check_is_not_overwritten(author, workspace, monkeypatch):
    """확인을 지난 뒤 다른 쪽이 같은 키를 만들어도 배타 생성이 덮지 않는다."""
    monkeypatch.setattr(Author, "_refuse_if_saved", staticmethod(lambda path: None))
    for create, path, model, taken in (
        (
            author.create_graph,
            workspace / "graphs" / f"{PIPELINE}.yaml",
            graph(PIPELINE),
            graph(PIPELINE, "9.0.0"),
        ),
        (
            author.create_agent,
            workspace / "agents" / BETA / "manifest.yaml",
            agent(BETA),
            agent(BETA, "9.0.0"),
        ),
    ):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(_serialize(taken), encoding="utf-8")

        with pytest.raises(AaestroError) as excinfo:
            create(model)

        assert excinfo.value.code == ErrorCode.STOR_003
        assert path.read_text(encoding="utf-8") == _serialize(taken)
        assert not list(path.parent.glob(".*.tmp")), "임시 파일이 남았다"


def test_a_temp_file_that_cannot_be_removed_after_the_link_does_not_fail_the_create(
    author, workspace, monkeypatch
):
    """링크가 성공한 뒤의 임시 파일 정리 실패는 이미 생긴 선언을 반쪽 실패로 만들지 않는다."""
    real_unlink = Path.unlink

    def stuck(self: Path, missing_ok: bool = False) -> None:
        if self.name.endswith(".tmp"):
            raise PermissionError("cannot remove")
        real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", stuck)

    author.create_graph(graph(PIPELINE))

    path = workspace / "graphs" / f"{PIPELINE}.yaml"
    assert path.read_text(encoding="utf-8") == _serialize(graph(PIPELINE))


def test_a_created_agent_can_be_updated(author, workspace):
    author.create_agent(agent(BETA))

    author.save_agent(BETA, agent(BETA, "0.2.0"))

    assert Catalog.under(workspace).agent(BETA).metadata.version == "0.2.0"


# --- 버전 규칙 ---------------------------------------------------------------------


def test_saving_the_same_content_again_is_idempotent(author):
    first = author.create_graph(graph(PIPELINE))
    before = first.read_text(encoding="utf-8")

    second = author.save_graph(PIPELINE, graph(PIPELINE))

    assert second == first and second.read_text(encoding="utf-8") == before


def test_a_changed_graph_without_a_bump_is_rejected(author, workspace):
    author.create_graph(graph(PIPELINE))
    changed = graph(PIPELINE).model_copy(
        update={"spec": graph(PIPELINE).spec.model_copy(update={"goal": "other"})}
    )

    with pytest.raises(AaestroError) as excinfo:
        author.save_graph(PIPELINE, changed)

    assert excinfo.value.code == ErrorCode.MOD_002
    assert (
        yaml.safe_load((workspace / "graphs" / f"{PIPELINE}.yaml").read_text())["spec"]["goal"]
        == "test"
    )


def test_a_bumped_graph_is_written(author, workspace):
    author.create_graph(graph(PIPELINE))

    author.save_graph(PIPELINE, graph(PIPELINE, "1.1.0"))

    assert Catalog.under(workspace).graph(PIPELINE).metadata.version == "1.1.0"


def test_a_downgrade_is_rejected(author):
    author.create_graph(graph(PIPELINE, "1.1.0"))

    with pytest.raises(AaestroError) as excinfo:
        author.save_graph(PIPELINE, graph(PIPELINE, "1.0.0"))

    assert excinfo.value.code == ErrorCode.MOD_002


def test_an_agent_bump_follows_the_same_rule(author, workspace):
    with pytest.raises(AaestroError) as excinfo:
        author.save_agent(
            ALPHA,
            agent(ALPHA, "0.1.0", promptset_ref="promptsets/solo@0.1.0").model_copy(
                update={
                    "metadata": agent(ALPHA).metadata.model_copy(update={"description": "changed"})
                }
            ),
        )

    assert excinfo.value.code == ErrorCode.MOD_002


# --- 이름은 위치다 ---------------------------------------------------------------


def test_the_path_name_must_match_the_declaration(author, workspace):
    with pytest.raises(AaestroError) as excinfo:
        author.save_graph(ONE, graph(TWO))

    assert excinfo.value.code == ErrorCode.VAL_002
    assert not (workspace / "graphs" / "one.yaml").exists()
    assert not (workspace / "graphs" / "two.yaml").exists()


# --- 삭제 안전 ---------------------------------------------------------------------


def test_deleting_a_referenced_agent_is_refused(author, workspace):
    author.create_graph(graph(PIPELINE))

    with pytest.raises(AaestroError) as excinfo:
        author.delete_agent(ALPHA)

    assert excinfo.value.code == ErrorCode.VAL_002
    assert excinfo.value.details["referenced_by"] == [PIPELINE]
    assert (workspace / "agents" / ALPHA / "manifest.yaml").exists()


def test_an_unreferenced_agent_can_be_deleted(author, workspace):
    author.delete_agent(ALPHA)

    assert not (workspace / "agents" / ALPHA / "manifest.yaml").exists()


def test_deleting_a_missing_graph_is_not_found(author):
    with pytest.raises(AaestroError) as excinfo:
        author.delete_graph(NOPE)

    assert excinfo.value.code == ErrorCode.NF_001


def test_a_deployed_declaration_cannot_be_deleted_or_overwritten(workspace):
    """배포 중인 것을 바꾸면 실행 중 run 의 계약이 발밑에서 바뀐다 (#243 이 채운다)."""
    author = Author(catalog=Catalog.under(workspace), in_use=lambda kind, name: name == ALPHA)

    with pytest.raises(AaestroError) as refused_delete:
        author.delete_agent(ALPHA)
    with pytest.raises(AaestroError) as refused_save:
        author.save_agent(ALPHA, agent(ALPHA, "0.2.0"))

    assert "deployed" in refused_delete.value.message
    assert "deployed" in refused_save.value.message


# --- 모듈은 쓰지 않는다 ------------------------------------------------------------


def test_the_author_has_no_module_writer():
    """04 Registry 2 — 게시된 모듈은 불변. 쓰는 메서드가 생기면 그것이 위반이다.

    빌드 재료(#264)는 모듈이 아니라 에이전트의 빌드 입력이라 여기에 속하지 않는다 —
    다만 같은 불변성 규칙을 따른다 (같은 버전에 다른 내용 금지).
    """
    writers = sorted(n for n in dir(Author) if n.startswith(("save_", "delete_", "create_")))

    assert writers == [
        "create_agent",
        "create_graph",
        "delete_agent",
        "delete_graph",
        "delete_materials",
        "save_agent",
        "save_all",
        "save_graph",
        "save_materials",
    ]
    # 취지는 이름 목록이 아니라 **모듈을 쓰지 않는다** 는 것이다
    assert not [n for n in writers if any(m in n for m in ("skillset", "promptset", "memoryset"))]


# --- 깨진 파일 -----------------------------------------------------------------------


def test_a_broken_saved_file_can_be_repaired(author, workspace):
    """버전을 비교할 대상이 없는 깨진 파일은 덮어쓸 수 있어야 고치는 길이 있다."""
    (workspace / "graphs" / f"{PIPELINE}.yaml").write_text("kind: Graph\n", encoding="utf-8")

    author.save_graph(PIPELINE, graph(PIPELINE))

    assert Catalog.under(workspace).graph(PIPELINE) == graph(PIPELINE)


def test_unrelated_broken_declarations_block_saving(author, workspace):
    """읽지 못한 선언은 검증에서 빠진 것이지 통과한 것이 아니다."""
    (workspace / "agents" / GHOST).mkdir()
    (workspace / "agents" / GHOST / "manifest.yaml").write_text("kind: Agent\n", encoding="utf-8")

    with pytest.raises(AaestroError) as excinfo:
        author.create_graph(graph(PIPELINE))

    assert any(f.get("check") == "catalog" for f in excinfo.value.details["findings"])


# --- 리뷰 반영 (#249) --------------------------------------------------------------


def test_writes_are_atomic_a_failure_leaves_the_old_file_intact(author, workspace, monkeypatch):
    """`write_text` 는 먼저 비운다 — 중간에 죽으면 마지막 정상 버전이 사라진다."""
    author.create_graph(graph(PIPELINE))
    before = (workspace / "graphs" / f"{PIPELINE}.yaml").read_text(encoding="utf-8")
    import aaestro.authoring as authoring

    def exploding(model):
        raise OSError("disk full")

    monkeypatch.setattr(authoring, "_serialize", exploding)

    with pytest.raises(OSError):
        author.save_graph(PIPELINE, graph(PIPELINE, "1.1.0"))

    assert (workspace / "graphs" / f"{PIPELINE}.yaml").read_text(encoding="utf-8") == before
    assert not list((workspace / "graphs").glob(".*.tmp")), "임시 파일이 남았다"


def test_an_agent_bump_and_its_graph_can_only_be_saved_together(author, workspace):
    """따로는 어느 순서로도 통과하지 못한다 — 함께 검증하면 통과한다."""
    author.create_graph(graph(PIPELINE))
    bumped_agent = agent(ALPHA, "0.2.0")
    bumped_graph = graph(PIPELINE, "1.1.0", agent_version="0.2.0")

    with pytest.raises(AaestroError):
        author.save_agent(ALPHA, bumped_agent)  # 저장된 그래프의 ref 가 깨진다
    with pytest.raises(AaestroError):
        author.save_graph(PIPELINE, bumped_graph)  # 아직 없는 버전을 가리킨다

    written = author.save_all(graphs={PIPELINE: bumped_graph}, agents={ALPHA: bumped_agent})

    assert len(written) == 2
    assert Catalog.under(workspace).agent(ALPHA).metadata.version == "0.2.0"
    assert Catalog.under(workspace).graph(PIPELINE).metadata.version == "1.1.0"


def test_save_all_rolls_back_every_file_when_one_write_fails(author, workspace, monkeypatch):
    author.create_graph(graph(PIPELINE))
    before_graph = (workspace / "graphs" / f"{PIPELINE}.yaml").read_bytes()
    before_agent = (workspace / "agents" / ALPHA / "manifest.yaml").read_bytes()
    real = Author._write
    calls = {"n": 0}

    def second_fails(path, model):
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError("disk full")
        return real(path, model)

    monkeypatch.setattr(Author, "_write", staticmethod(second_fails))

    with pytest.raises(OSError):
        author.save_all(
            graphs={PIPELINE: graph(PIPELINE, "1.1.0", agent_version="0.2.0")},
            agents={ALPHA: agent(ALPHA, "0.2.0")},
        )

    assert (workspace / "graphs" / f"{PIPELINE}.yaml").read_bytes() == before_graph
    assert (workspace / "agents" / ALPHA / "manifest.yaml").read_bytes() == before_agent


def test_save_all_with_nothing_changed_writes_nothing(author):
    author.create_graph(graph(PIPELINE))

    assert author.save_all(graphs={PIPELINE: graph(PIPELINE)}) == []


def test_cli_scoped_validation_ignores_unrelated_broken_graphs(workspace):
    """지목한 그래프만 판정한다는 docstring 과 실제가 같아야 한다."""
    (workspace / "graphs" / "broken.yaml").write_text("kind: Graph\n", encoding="utf-8")
    author = Author(catalog=Catalog.under(workspace))

    assert author.validate(graphs=[graph(DRAFT)], with_saved_graphs=False).ok
    assert not author.validate(graphs=[graph(DRAFT)], with_saved_graphs=True).ok


# --- 노드 ↔ promptset 계약이 저작에서 걸린다 (#260) ------------------------------------


def test_a_node_missing_its_template_is_refused_at_save(author, workspace):
    """#260 — 화면에서 만든 그래프가 run 에서 죽던 자리. 저장 전에 잡아야 한다."""
    write(
        workspace / "modules" / "promptsets" / "solo" / "0.1.0" / "promptset.yaml",
        {
            **promptset(),
            "spec": {
                "engine": "jinja2",
                "templates": {"default": {"file": "t.j2"}, "system": {"file": "t.j2"}},
            },
        },
    )

    with pytest.raises(AaestroError) as exc_info:
        author.create_graph(graph(PIPELINE))

    assert exc_info.value.code == ErrorCode.VAL_001
    assert not (workspace / "graphs" / f"{PIPELINE}.yaml").exists()


def test_a_node_that_does_not_supply_a_required_variable_is_refused(author, workspace):
    write(
        workspace / "modules" / "promptsets" / "solo" / "0.1.0" / "promptset.yaml",
        {
            **promptset(),
            "spec": {
                "engine": "jinja2",
                "templates": {
                    "system": {"file": "t.j2"},
                    "default": {"file": "t.j2"},
                    "step": {
                        "file": "s.j2",
                        "variables": {"query": {"type": "string", "required": True}},
                    },
                },
            },
        },
    )

    report = author.validate(graphs=[graph(PIPELINE)], with_saved_graphs=False)

    assert not report.ok
    finding = next(f for f in report.findings if f.check == "node_templates")
    assert finding.details["missing"] == ["query"]


def test_the_author_feeds_the_promptsets_to_the_validator(author, workspace):
    """배선 확인 — `promptsets=` 를 빼면 이 검사는 아무 것도 보지 못한 채 통과한다."""
    write(
        workspace / "modules" / "promptsets" / "solo" / "0.1.0" / "promptset.yaml",
        {
            **promptset(),
            "spec": {
                "engine": "jinja2",
                "templates": {"default": {"file": "t.j2"}, "system": {"file": "t.j2"}},
            },
        },
    )

    report = author.validate(graphs=[graph(PIPELINE)], with_saved_graphs=False)

    assert [f.check for f in report.findings] == ["node_templates"]


def test_an_unpublished_promptset_is_reported_by_the_catalog_not_loaded_again(author, workspace):
    """깨진 promptset 은 catalog 가 보고한다 — 로드 실패로 또 내지 않는다 (#472)."""
    write(
        workspace / "modules" / "promptsets" / "solo" / "0.1.0" / "promptset.yaml",
        {
            "apiVersion": "aaestro/v1",
            "kind": "Promptset",
            "metadata": {"name": "solo", "version": "0.1.0"},
            "spec": {"engine": "jinja2"},  # templates 누락 — 스키마 위반
        },
    )

    report = author.validate(graphs=[graph(PIPELINE)], with_saved_graphs=False)

    assert not report.ok
    assert any(f.check == "catalog" for f in report.findings)
    assert not any("could not be loaded" in f.message for f in report.findings)


# --- 빌드 재료 (#264) ----------------------------------------------------------------


@pytest.fixture
def author_with_materials(workspace: Path) -> Author:
    return Author(catalog=Catalog.under(workspace), materials=InMemoryMaterialStore())


def test_materials_are_keyed_to_the_declared_version(author_with_materials):
    """재료는 선언과 한 몸이다 — 버전이 다르면 다른 재료다."""
    saved = author_with_materials.save_materials(ALPHA, {"src/agent.py": "MARK = 1"})

    assert saved.version == "0.1.0"
    assert author_with_materials.read_materials(ALPHA).files == {"src/agent.py": "MARK = 1"}


def test_an_agent_without_materials_reads_as_empty(author_with_materials):
    """아직 넣지 않은 것은 오류가 아니다."""
    found = author_with_materials.read_materials(ALPHA)

    assert found.files == {} and found.version == "0.1.0"


def test_the_same_version_cannot_get_different_materials(author_with_materials):
    """그 버전으로 구운 이미지와 어긋나면 무엇이 도는지 알 수 없다 (04 Registry 2)."""
    author_with_materials.save_materials(ALPHA, {"src/agent.py": "MARK = 1"})

    with pytest.raises(AaestroError) as exc_info:
        author_with_materials.save_materials(ALPHA, {"src/agent.py": "MARK = 2"})

    assert exc_info.value.code == ErrorCode.MOD_002


def test_saving_the_same_materials_again_is_idempotent(author_with_materials):
    author_with_materials.save_materials(ALPHA, {"src/agent.py": "MARK = 1"})

    again = author_with_materials.save_materials(ALPHA, {"src/agent.py": "MARK = 1"})

    assert again.files == {"src/agent.py": "MARK = 1"}


def test_a_version_bump_carries_its_own_materials(author_with_materials, workspace):
    author_with_materials.save_materials(ALPHA, {"src/agent.py": "old"})
    bumped = agent(ALPHA, version="0.2.0")
    write(
        workspace / "agents" / ALPHA / "manifest.yaml",
        bumped.model_dump(mode="json", by_alias=True, exclude_none=True),
    )

    saved = Author(
        catalog=Catalog.under(workspace), materials=author_with_materials.materials
    ).save_materials(ALPHA, {"src/agent.py": "new"})

    assert saved.version == "0.2.0"
    assert author_with_materials.materials.get(ALPHA, "0.1.0").files == {"src/agent.py": "old"}


class _Interleaved(SqliteMaterialStore):
    """재료 유무를 확인한 직후 다른 프로세스의 저장을 끼워 넣는다 (#798).

    확인과 쓰기가 갈라져 있으면 확인은 "없음" 을 보고 쓰기는 다른 쪽의 재료를 덮는다 —
    스레드 경합을 기다리지 않고 그 틈을 결정적으로 만든다.
    같은 선언 트리의 저장은 선언 잠금으로 직렬화되므로 (#849) 이 틈에 끼는 것은 잠금 밖의 쓰기다 —
    재료 저장소만 함께 쓰는 쪽. 그래서 다른 쪽은 저장소에 직접 쓴다 (같은 스레드에서 Author 를
    부르면 이미 쥔 잠금을 기다려 멈춘다).
    """

    rival: Callable[[], object] | None = None

    def get(self, agent: str, version: str) -> Materials | None:
        found = super().get(agent, version)
        rival, self.rival = self.rival, None
        if rival is not None:
            rival()
        return found


def _racing_authors(
    workspace: Path, tmp_path: Path
) -> tuple[Author, _Interleaved, SqliteMaterialStore]:
    path = tmp_path / "materials.db"
    rival = SqliteMaterialStore(path=path)  # 같은 파일의 다른 연결
    store = _Interleaved(path=path)
    return Author(catalog=Catalog.under(workspace), materials=store), store, rival


def test_a_racing_save_of_different_materials_loses_with_mod_002(workspace, tmp_path):
    """같은 파일의 다른 연결이 사이에 넣으면 진 쪽은 덮지 않고 불변성 위반으로 거절된다."""
    author, store, rival = _racing_authors(workspace, tmp_path)
    store.rival = lambda: rival.create(
        Materials(agent=ALPHA, version="0.1.0", files={"src/agent.py": "RIVAL"})
    )

    with pytest.raises(AaestroError) as exc_info:
        author.save_materials(ALPHA, {"src/agent.py": "MINE"})

    assert exc_info.value.code == ErrorCode.MOD_002
    assert store.get(ALPHA, "0.1.0").files == {"src/agent.py": "RIVAL"}


def test_a_racing_save_of_the_same_materials_succeeds_for_both(workspace, tmp_path):
    """같은 PUT 이 겹친 것은 재시도와 같다 — 둘 다 성공하고 저장된 기록을 받는다."""
    author, store, rival = _racing_authors(workspace, tmp_path)
    store.rival = lambda: rival.create(
        Materials(agent=ALPHA, version="0.1.0", files={"src/agent.py": "SAME"})
    )

    saved = author.save_materials(ALPHA, {"src/agent.py": "SAME"})

    assert saved.files == {"src/agent.py": "SAME"}
    assert saved.updated_at == store.get(ALPHA, "0.1.0").updated_at


def test_materials_of_a_deployed_agent_cannot_change(workspace):
    """배포 중인 에이전트의 재료가 바뀌면 도는 이미지와 어긋난다."""
    author = Author(
        catalog=Catalog.under(workspace),
        materials=InMemoryMaterialStore(),
        in_use=lambda kind, name: kind == "agent" and name == ALPHA,
    )

    with pytest.raises(AaestroError) as exc_info:
        author.save_materials(ALPHA, {"src/agent.py": "MARK = 1"})

    assert exc_info.value.code == ErrorCode.VAL_002
    assert "deployed" in exc_info.value.message


def test_deleting_materials_leaves_the_declaration(author_with_materials, workspace):
    author_with_materials.save_materials(ALPHA, {"src/agent.py": "MARK = 1"})

    assert author_with_materials.delete_materials(ALPHA) is True
    assert author_with_materials.read_materials(ALPHA).files == {}
    assert (workspace / "agents" / ALPHA / "manifest.yaml").exists()


def test_deleting_then_re_adding_cannot_swap_the_contents(author_with_materials):
    """삭제가 행을 지우면 불변성 검사의 근거가 사라진다 — 같은 버전에 다른 내용이 들어간다.

    그러면 그 버전으로 구운 이미지가 무엇으로 만들어졌는지 알 수 없다.
    """
    author_with_materials.save_materials(ALPHA, {"src/agent.py": "ORIGINAL"})
    author_with_materials.delete_materials(ALPHA)

    with pytest.raises(AaestroError) as exc_info:
        author_with_materials.save_materials(ALPHA, {"src/agent.py": "SWAPPED"})

    assert exc_info.value.code == ErrorCode.MOD_002


def test_deleting_twice_reports_that_nothing_was_there(author_with_materials):
    author_with_materials.save_materials(ALPHA, {"src/agent.py": "MARK = 1"})

    assert author_with_materials.delete_materials(ALPHA) is True
    assert author_with_materials.delete_materials(ALPHA) is False


def test_an_unchanged_save_is_allowed_while_deployed(workspace):
    """바뀌는 것이 없는 저장까지 막으면 같은 PUT 의 재시도가 실패로 보인다."""
    store = InMemoryMaterialStore()
    Author(catalog=Catalog.under(workspace), materials=store).save_materials(
        ALPHA, {"src/agent.py": "MARK = 1"}
    )
    deployed = Author(
        catalog=Catalog.under(workspace), materials=store, in_use=lambda kind, name: True
    )

    again = deployed.save_materials(ALPHA, {"src/agent.py": "MARK = 1"})

    assert again.files == {"src/agent.py": "MARK = 1"}


def test_the_saved_record_carries_its_store_timestamp(author_with_materials):
    """넣은 것을 그대로 돌려주면 PUT 응답과 이후 GET 이 다르게 보인다."""
    saved = author_with_materials.save_materials(ALPHA, {"src/agent.py": "MARK = 1"})

    assert saved.updated_at
    assert saved.updated_at == author_with_materials.read_materials(ALPHA).updated_at


def test_a_path_outside_the_context_never_reaches_the_store(author_with_materials):
    with pytest.raises(AaestroError) as exc_info:
        author_with_materials.save_materials(ALPHA, {"../escape.py": "x"})

    assert exc_info.value.code == ErrorCode.VAL_002
    assert author_with_materials.materials.get(ALPHA, "0.1.0") is None


def test_materials_for_an_unknown_agent_are_not_found(author_with_materials):
    with pytest.raises(AaestroError) as exc_info:
        author_with_materials.save_materials(NOBODY, {})

    assert exc_info.value.code == ErrorCode.NF_001


def test_without_a_store_the_surface_is_refused(author):
    """재료 표면을 열지 않은 조립에서 조용히 성공하면 빌드가 빈 재료로 돈다."""
    with pytest.raises(AaestroError) as exc_info:
        author.save_materials(ALPHA, {"src/agent.py": "x"})

    assert exc_info.value.code == ErrorCode.CFG_001


# --- 리뷰 반영 (#275) --------------------------------------------------------------


def test_a_new_declaration_is_readable_by_other_users(author, workspace):
    """``mkstemp`` 의 0600 을 그대로 두면 다른 uid 로 도는 에이전트 컨테이너가 선언을 못 읽는다."""
    author.create_graph(graph(PIPELINE))

    assert (workspace / "graphs" / f"{PIPELINE}.yaml").stat().st_mode & 0o777 == 0o644


def test_replacing_a_declaration_keeps_its_permissions(author, workspace):
    """운영자가 정한 권한을 저장이 조용히 바꾸지 않는다 — 넓히지도, 좁히지도."""
    author.create_graph(graph(PIPELINE))
    path = workspace / "graphs" / f"{PIPELINE}.yaml"
    path.chmod(0o640)

    author.save_graph(PIPELINE, graph(PIPELINE, "1.1.0"))

    assert path.stat().st_mode & 0o777 == 0o640
    assert Catalog.under(workspace).graph(PIPELINE).metadata.version == "1.1.0"


# --- 삭제가 남기는 것 (#258) ---------------------------------------------------------


def test_deleting_an_agent_removes_its_empty_directory(author, workspace):
    """`204` 는 "삭제됐다" 로 읽힌다 — 프레임워크가 쓴 것은 매니페스트뿐이라 빈 자리를 안 남긴다."""
    directory = workspace / "agents" / ALPHA
    assert directory.is_dir()

    retained = author.delete_agent(ALPHA)

    assert retained == []
    assert not directory.exists(), "빈 디렉토리가 남았다"


def test_files_aaestro_did_not_write_are_kept_and_named(author, workspace):
    """사람이 둔 코드는 지우지 않는다 — 대신 무엇이 남았는지 알린다 (#258)."""
    directory = workspace / "agents" / ALPHA
    (directory / "src").mkdir()
    (directory / "src" / "agent.py").write_text("MARK = 1\n", encoding="utf-8")
    (directory / "Dockerfile").write_text("FROM aaestro/agent-base:0.1.0\n", encoding="utf-8")

    retained = author.delete_agent(ALPHA)

    assert retained == ["Dockerfile", "src/agent.py"]
    assert (directory / "src" / "agent.py").read_text(encoding="utf-8") == "MARK = 1\n"
    assert not (directory / "manifest.yaml").exists(), "선언은 지워야 한다"


def test_empty_subdirectories_go_even_when_a_file_is_kept(author, workspace):
    """빈 디렉토리는 지운다 — 남은 파일 옆이라고 예외를 두면 빈 자리가 쌓인다 (#301 리뷰)."""
    directory = workspace / "agents" / ALPHA
    (directory / "notes.md").write_text("손으로 둔 파일\n", encoding="utf-8")
    (directory / "cache" / "inner").mkdir(parents=True)

    retained = author.delete_agent(ALPHA)

    assert retained == ["notes.md"]
    assert not (directory / "cache").exists(), "빈 하위 디렉토리가 남았다"
    assert (directory / "notes.md").exists()


def test_symlinks_are_reported_not_followed_or_removed(author, workspace, tmp_path):
    """디렉토리를 가리키는 링크에 rmdir 을 걸면 매니페스트를 지운 뒤에 터진다 (#301 리뷰)."""
    directory = workspace / "agents" / ALPHA
    elsewhere = tmp_path / "elsewhere"
    (elsewhere / "keep").mkdir(parents=True)
    (elsewhere / "keep" / "file.txt").write_text("남의 트리\n", encoding="utf-8")
    (directory / "linked").symlink_to(elsewhere / "keep", target_is_directory=True)
    (directory / "dangling").symlink_to(tmp_path / "gone")

    retained = author.delete_agent(ALPHA)

    assert retained == ["dangling", "linked"]
    assert (directory / "linked").is_symlink() and (directory / "dangling").is_symlink()
    assert (elsewhere / "keep" / "file.txt").exists(), "링크를 따라가 남의 트리를 건드렸다"


# --- fallback provider 와 프록시 upstream (#358) ------------------------------------------


def _agent_with_openai_fallback(name: str) -> AgentManifest:
    document = agent(name).model_dump(mode="json", by_alias=True, exclude_none=True)
    document["spec"]["model"]["fallbacks"] = [
        {"provider": "openai-compat", "name": "gpt-5", "on": ["server_error"]}
    ]
    return AgentManifest.model_validate(document)


def test_validate_reports_a_fallback_provider_the_proxy_does_not_terminate(workspace):
    """providers 가 Author 에서 validate_deployment 까지 닿는지 — 끊기면 프록시에서야 거절된다."""
    draft = _agent_with_openai_fallback(ALPHA)
    proxied = Author(catalog=Catalog.under(workspace), providers=frozenset({"anthropic"}))

    report = proxied.validate(agents=[draft])

    [finding] = [f for f in report.findings if f.check == "model_providers"]
    assert "openai-compat" in str(finding)


def test_validate_accepts_the_same_fallback_without_a_proxy_or_when_it_is_terminated(workspace):
    draft = _agent_with_openai_fallback(ALPHA)
    catalog = Catalog.under(workspace)

    no_proxy = Author(catalog=catalog, providers=None).validate(agents=[draft])
    terminated = Author(
        catalog=catalog, providers=frozenset({"anthropic", "openai-compat"})
    ).validate(agents=[draft])

    assert no_proxy.ok
    assert terminated.ok


# --- 노드 model override 의 null 은 지우기 선언이다 --------------------------------------


def test_a_node_override_that_clears_with_null_survives_saving(author, workspace):
    """``exclude_none`` 덤프가 설정한 null 을 지우면 "아래 계층 지우기" 가 사라진다."""
    document = graph(PIPELINE).model_dump(mode="json", by_alias=True)
    document["spec"]["nodes"][0]["model"] = {"retry": None, "circuit": None, "max_tokens": None}
    declared = GraphTopology.model_validate(document)

    author.create_graph(declared)

    saved = Catalog.under(workspace).graph(PIPELINE).node("step").model
    assert saved is not None
    assert saved.model_fields_set == {"retry", "circuit", "max_tokens"}


def test_the_serialized_override_keeps_exactly_the_keys_it_set():
    from aaestro.authoring import _serialize

    document = mission_dict()
    document["spec"]["nodes"][0]["model"] = {"retry": None, "circuit": None, "max_tokens": None}
    declared = GraphTopology.model_validate(document)

    again = GraphTopology.model_validate(yaml.safe_load(_serialize(declared)))

    assert again.node("planner").model.model_fields_set == {"retry", "circuit", "max_tokens"}
    assert again.node("researcher").model is None


def test_a_serialization_that_drops_override_keys_is_caught_before_writing(
    author, workspace, monkeypatch
):
    """값만 비교하면 null 이 빠진 override 도 같아 보인다 — 키 집합까지 대조해야 잡힌다."""
    import aaestro.authoring as authoring

    original = authoring._serialize

    def dropping_nulls(model):
        document = yaml.safe_load(original(model))
        for node in document["spec"]["nodes"]:
            if "model" in node:
                node["model"] = {k: v for k, v in node["model"].items() if v is not None}
        return yaml.safe_dump(document, sort_keys=False)

    monkeypatch.setattr(authoring, "_serialize", dropping_nulls)
    document = graph(PIPELINE).model_dump(mode="json", by_alias=True)
    document["spec"]["nodes"][0]["model"] = {"max_tokens": 1, "circuit": None}

    with pytest.raises(AaestroError) as exc_info:
        author.create_graph(GraphTopology.model_validate(document))

    assert exc_info.value.code == ErrorCode.INTERNAL_001
    assert not (workspace / "graphs" / f"{PIPELINE}.yaml").exists()


# --- 직렬화한 선언의 크기 상한 (#784) — 읽는 쪽 (yamlio) 과 같은 값 ----------------------


def graph_with_default(name: str, default: object, field_type: str) -> GraphTopology:
    raw = graph(name).model_dump(mode="json", by_alias=True, exclude_none=True)
    raw["spec"]["state"] = {"fields": {"big": {"type": field_type, "default": default}}}
    return GraphTopology.model_validate(raw)


def nested(depth: int) -> dict:
    node: dict = {}
    for _ in range(depth):
        node = {"k": node}
    return node


def test_a_graph_that_is_small_as_json_but_over_the_cap_as_yaml_is_refused(author, workspace):
    # 블록 스타일은 중첩마다 들여쓰기를 붙여 JSON 보다 수 배 부푼다
    topology = graph_with_default(FAT, [nested(40) for _ in range(700)], "array")
    assert len(topology.model_dump_json().encode()) < MAX_YAML_BYTES

    with pytest.raises(AaestroError) as excinfo:
        author.create_graph(topology)

    assert excinfo.value.code == ErrorCode.VAL_002
    assert excinfo.value.retryable is False
    assert excinfo.value.details["max_bytes"] == MAX_YAML_BYTES
    assert excinfo.value.details["size_bytes"] > MAX_YAML_BYTES
    assert [p.name for p in (workspace / "graphs").iterdir()] == [DECLARATION_LOCK_NAME]


def test_a_declaration_of_exactly_the_cap_is_saved_and_one_byte_more_is_refused(author, workspace):
    # 빈 문자열은 ''(2바이트) 로 직렬화된다 — 그만큼 더한 길이가 정확히 상한이다
    base = len(_serialize(graph_with_default(EDGE, "", "string")).encode()) - 2
    exact = graph_with_default(EDGE, "x" * (MAX_YAML_BYTES - base), "string")
    over = graph_with_default(OVER, "x" * (MAX_YAML_BYTES - base + 1), "string")
    assert len(_serialize(exact).encode()) == MAX_YAML_BYTES

    assert load_yaml_file(author.create_graph(exact))
    with pytest.raises(AaestroError) as excinfo:
        author.create_graph(over)
    assert excinfo.value.code == ErrorCode.VAL_002


def test_an_oversized_agent_manifest_is_refused_with_nothing_on_disk(author, workspace):
    manifest = agent(BETA)
    raw = manifest.model_dump(mode="json", by_alias=True, exclude_none=True)
    raw["metadata"]["description"] = "x" * (MAX_YAML_BYTES + 1)
    big = AgentManifest.model_validate(raw)

    with pytest.raises(AaestroError) as excinfo:
        author.create_agent(big)

    assert excinfo.value.code == ErrorCode.VAL_002
    assert not (workspace / "agents" / BETA).exists()


def test_save_all_refuses_an_oversized_declaration_before_writing_any(author, workspace):
    seeds = [author.create_graph(graph(name, "0.1.0")) for name in (OK, FAT)]
    before = [path.read_bytes() for path in seeds]
    fat = graph_with_default(FAT, [nested(40) for _ in range(700)], "array")

    with pytest.raises(AaestroError) as excinfo:
        author.save_all(graphs={OK: graph(OK), FAT: fat})

    assert excinfo.value.code == ErrorCode.VAL_002
    assert [path.read_bytes() for path in seeds] == before


# --- 동시 저장은 직렬화된다 (#824) -----------------------------------------------------

RACERS = 4
HANG_GUARD_S = 30  # 정상 경로는 기다리지 않는다 — 잠금이 없을 때 걸리지 않게 하는 상한일 뿐이다
# 자식 프로세스 상한 — 부하 아래 spawn 시동이 30초를 넘는 것을 실측했다 (#1180). 행 방지일 뿐이다
SPAWN_GUARD_S = 300


def _goal(topology: GraphTopology, goal: str) -> GraphTopology:
    return topology.model_copy(update={"spec": topology.spec.model_copy(update={"goal": goal})})


def _save_racing(workspace: str, start: Any, results: Any, goal: str) -> None:
    author = Author(catalog=Catalog.under(Path(workspace)))
    start.wait()
    try:
        author.save_graph(PIPELINE, _goal(graph(PIPELINE, "1.1.0"), goal))
        results.put("written")
    except AaestroError as err:
        results.put(str(err.code))


def test_processes_saving_the_same_version_with_different_content_only_one_wins(author, workspace):
    """확인과 쓰기 사이에 다른 프로세스가 끼지 못한다 — 진 쪽은 버전 bump 에러를 받는다."""
    author.create_graph(graph(PIPELINE))
    ctx = multiprocessing.get_context("spawn")
    start, results = ctx.Barrier(RACERS), ctx.Queue()
    procs = [
        ctx.Process(target=_save_racing, args=(str(workspace), start, results, f"V{i}"))
        for i in range(RACERS)
    ]
    try:
        for proc in procs:
            proc.start()
        for proc in procs:
            proc.join(timeout=60)
    finally:
        for proc in procs:
            if proc.is_alive():
                proc.terminate()
                proc.join(timeout=5)

    assert [proc.exitcode for proc in procs] == [0] * RACERS
    outcomes = sorted(results.get(timeout=5) for _ in procs)
    assert outcomes == ["MOD_002"] * (RACERS - 1) + ["written"]
    saved = Catalog.under(workspace).graph(PIPELINE)
    assert saved.metadata.version == "1.1.0" and saved.spec.goal.startswith("V")


def _save_paused_in_write(
    workspace: str, ready: Any, go: Any, in_write: Any, release: Any, results: Any
) -> None:
    """A — 시동을 마치고 신호를 기다린 뒤, 확인을 지나 쓰기 직전에 멈춘다 (잠금을 쥔 채)."""
    real_write = Author._write

    def paused(path: Path, model: Any) -> Path:
        in_write.set()
        if not release.wait(SPAWN_GUARD_S):
            # 풀려나지 않은 채 쓰면 잠금이 풀려 "B 가 기다렸다" 는 검증이 조용히 사라진다
            raise RuntimeError("A was never released")
        return real_write(path, model)

    Author._write = staticmethod(paused)  # 자식 프로세스 전용 — 되돌릴 필요가 없다
    author = Author(catalog=Catalog.under(Path(workspace)))
    topology = _goal(graph(PIPELINE, "1.1.0"), "from A")
    ready.set()
    if not go.wait(SPAWN_GUARD_S):
        raise RuntimeError("A was never started")
    author.save_graph(PIPELINE, topology)
    results.put(("A", "written"))


def _save_observing_the_lock(
    workspace: str, ready: Any, go: Any, at_lock: Any, done: Any, results: Any
) -> None:
    """B — 시동 뒤 신호를 기다렸다가, 잠금에 닿는 순간을 알리고 같은 버전에 다른 내용을 저장한다."""
    real_flock = fcntl.flock

    def observed(fd: int, operation: int) -> None:
        at_lock.set()
        real_flock(fd, operation)

    fcntl.flock = observed
    author = Author(catalog=Catalog.under(Path(workspace)))
    topology = _goal(graph(PIPELINE, "1.1.0"), "from B")
    ready.set()
    if not go.wait(SPAWN_GUARD_S):
        raise RuntimeError("B was never started")
    try:
        author.save_graph(PIPELINE, topology)
        results.put(("B", "written"))
    except AaestroError as err:
        results.put(("B", str(err.code)))
    at_lock.set()  # 잠금을 거치지 않고 끝나도 기다리는 쪽이 상한까지 서지 않게
    done.set()


def test_a_second_process_waits_for_the_first_and_judges_its_result(author, workspace):
    """프로세스 A 가 쓰기 직전에 멈춘 동안 프로세스 B 는 잠금에서 기다리고, A 의 결과로 진다."""
    author.create_graph(graph(PIPELINE))
    ctx = multiprocessing.get_context("spawn")
    a_ready, go_a, a_in_write, release_a = (ctx.Event() for _ in range(4))
    b_ready, go_b, b_at_lock, b_done = (ctx.Event() for _ in range(4))
    results = ctx.Queue()
    a = ctx.Process(
        target=_save_paused_in_write,
        args=(str(workspace), a_ready, go_a, a_in_write, release_a, results),
    )
    b = ctx.Process(
        target=_save_observing_the_lock,
        args=(str(workspace), b_ready, go_b, b_at_lock, b_done, results),
    )
    try:
        a.start()
        b.start()
        # 시동 (spawn · import) 비용은 여기서 다 낸다 — 아래 순서는 시동 속도와 무관하다
        assert a_ready.wait(SPAWN_GUARD_S), "A never started up"
        assert b_ready.wait(SPAWN_GUARD_S), "B never started up"
        go_a.set()
        assert a_in_write.wait(SPAWN_GUARD_S), "A never reached its write"
        go_b.set()
        assert b_at_lock.wait(SPAWN_GUARD_S), "B never reached the lock"
        assert not b_done.is_set()  # 잠금에서 기다린다 — A 가 쓰기 전에 판정하지 않는다
        release_a.set()
        a.join(SPAWN_GUARD_S)
        b.join(SPAWN_GUARD_S)
    finally:
        release_a.set()
        go_a.set()
        go_b.set()
        for proc in (a, b):
            if proc.is_alive():
                proc.terminate()
                proc.join(5)

    assert [a.exitcode, b.exitcode] == [0, 0]
    outcomes = dict(results.get(timeout=5) for _ in range(2))
    assert outcomes == {"A": "written", "B": "MOD_002"}
    assert Catalog.under(workspace).graph(PIPELINE).spec.goal == "from A"


def test_a_second_save_waits_for_the_first_and_judges_its_result(author, workspace, monkeypatch):
    """A 가 확인 뒤 · 쓰기 전에 멈춘 동안 B 는 잠금에서 기다리고, A 의 결과를 보고 진다.

    같은 프로세스의 두 스레드다 — 호출마다 잠금 파일을 새로 열므로 스레드끼리도 배타다.
    """
    author.create_graph(graph(PIPELINE))
    a_in_write, release_a, b_at_lock = threading.Event(), threading.Event(), threading.Event()
    real_write, real_flock = Author._write, fcntl.flock

    def paused_write(path: Path, model: Any, **kwargs: Any) -> Path:
        if threading.current_thread().name == "A":
            a_in_write.set()
            release_a.wait(HANG_GUARD_S)
        return real_write(path, model, **kwargs)

    def observed_flock(fd: int, operation: int) -> None:
        if threading.current_thread().name == "B":
            b_at_lock.set()
        real_flock(fd, operation)

    monkeypatch.setattr(Author, "_write", staticmethod(paused_write))
    monkeypatch.setattr(fcntl, "flock", observed_flock)
    outcome: dict[str, Any] = {}

    def save(name: str, goal: str) -> None:
        try:
            author.save_graph(PIPELINE, _goal(graph(PIPELINE, "1.1.0"), goal))
            outcome[name] = "written"
        except AaestroError as err:
            outcome[name] = err.code

    a = threading.Thread(target=save, args=("A", "from A"), name="A")
    b = threading.Thread(target=save, args=("B", "from B"), name="B")
    a.start()
    try:
        assert a_in_write.wait(HANG_GUARD_S)
        b.start()
        assert b_at_lock.wait(HANG_GUARD_S), "B never reached the lock"
        assert "B" not in outcome  # B 는 잠금에서 기다린다 — A 가 쓰기 전에 판정하지 않는다
    finally:
        release_a.set()
        a.join(HANG_GUARD_S)
        if b.is_alive() or b.ident is not None:
            b.join(HANG_GUARD_S)

    assert outcome == {"A": "written", "B": ErrorCode.MOD_002}
    assert Catalog.under(workspace).graph(PIPELINE).spec.goal == "from A"


# 잠금 밖에서 돌면 안 되는 메서드 — 데코레이터 하나를 빼면 그 케이스가 실패한다
CONTENDERS: dict[str, Callable[[Author], object]] = {
    "save_graph": lambda a: a.save_graph(PIPELINE, _goal(graph(PIPELINE, "1.1.0"), "from B")),
    "save_all": lambda a: a.save_all(graphs={PIPELINE: _goal(graph(PIPELINE, "1.1.0"), "from B")}),
    "delete_graph": lambda a: a.delete_graph(PIPELINE),
    "save_agent": lambda a: a.save_agent(ALPHA, agent(ALPHA, "0.2.0")),
    "create_graph": lambda a: a.create_graph(graph(OTHER)),
    "create_agent": lambda a: a.create_agent(agent(BETA)),
    "delete_agent": lambda a: a.delete_agent(ALPHA),
}


@pytest.mark.parametrize("method", sorted(CONTENDERS))
def test_every_writing_method_waits_while_another_save_holds_the_lock(
    author, workspace, monkeypatch, method
):
    """A (save_graph) 가 잠금 안에서 멈춘 동안 각 쓰기 메서드는 잠금에서 기다린다."""
    author.create_graph(graph(PIPELINE))
    a_in_write, release_a, b_at_lock = threading.Event(), threading.Event(), threading.Event()
    b_done = threading.Event()
    real_write, real_flock = Author._write, fcntl.flock

    def paused_write(path: Path, model: Any, **kwargs: Any) -> Path:
        if threading.current_thread().name == "A":
            a_in_write.set()
            release_a.wait(HANG_GUARD_S)
        return real_write(path, model, **kwargs)

    def observed_flock(fd: int, operation: int) -> None:
        if threading.current_thread().name == "B":
            b_at_lock.set()
        real_flock(fd, operation)

    monkeypatch.setattr(Author, "_write", staticmethod(paused_write))
    monkeypatch.setattr(fcntl, "flock", observed_flock)

    def contend() -> None:
        # 결과 (성공 · 거절) 는 이 테스트의 관심이 아니다 — 언제 판정하는지만 본다
        with contextlib.suppress(AaestroError):
            CONTENDERS[method](author)
        b_done.set()

    a = threading.Thread(
        target=lambda: author.save_graph(PIPELINE, graph(PIPELINE, "1.1.0")), name="A"
    )
    b = threading.Thread(target=contend, name="B")
    a.start()
    try:
        assert a_in_write.wait(HANG_GUARD_S)
        b.start()
        assert b_at_lock.wait(HANG_GUARD_S), f"{method} never reached the lock"
        assert not b_done.is_set()  # 잠금에서 기다린다 — A 가 끝나기 전에 끝나지 않는다
    finally:
        release_a.set()
        a.join(HANG_GUARD_S)
        if b.ident is not None:
            b.join(HANG_GUARD_S)

    assert b_done.is_set()


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
def test_a_lock_that_cannot_be_created_is_a_typed_storage_error(author, workspace):
    """잠금 파일을 못 만드는 루트 — 날 OSError (500) 가 아니라 STOR_003, 잠금 없이 쓰지 않는다."""
    author.create_graph(graph(PIPELINE))
    graphs = workspace / "graphs"
    (graphs / DECLARATION_LOCK_NAME).unlink()
    graphs.chmod(0o555)
    try:
        with pytest.raises(AaestroError) as excinfo:
            author.save_graph(PIPELINE, graph(PIPELINE))  # 전에는 멱등 성공이던 요청
    finally:
        graphs.chmod(0o755)

    assert excinfo.value.code == ErrorCode.STOR_003
    assert excinfo.value.details == {"cause": "PermissionError"}
    assert isinstance(excinfo.value.__cause__, PermissionError)


# --- 채널 선언 (#366) ---------------------------------------------------------------


def channel(*, agent: str | None = ALPHA, graph: str | None = None) -> dict:
    target = {"input_key": "text", **({"agent": agent} if graph is None else {"graph": graph})}
    return {
        "apiVersion": "aaestro/v1",
        "kind": "Channel",
        "metadata": {"name": "ops", "version": "0.1.0"},
        "spec": {
            "platform": "telegram",
            "secrets": {"bot": "OPS_BOT_TOKEN"},
            "bindings": [{"match": {"direct": True}, "target": target}],
            "users": {"allow": ["42"]},
        },
    }


def test_validate_passes_a_well_formed_channel(author, workspace):
    write(workspace / "channels" / "ops.yaml", channel())

    report = author.validate()

    assert report.ok
    assert report.findings == ()


def test_validate_flags_a_channel_that_fails_its_schema(author, workspace):
    broken = channel()
    broken["spec"]["platform"] = "irc"
    write(workspace / "channels" / "ops.yaml", broken)

    report = author.validate()

    assert not report.ok
    finding = report.findings[0]
    assert finding.check == "catalog"
    assert finding.code == ErrorCode.VAL_002
    assert "ops.yaml" in str(finding.details)


def test_validate_flags_a_channel_binding_to_an_unknown_agent(author, workspace):
    write(workspace / "channels" / "ops.yaml", channel(agent=NOBODY))

    (finding,) = author.validate().findings

    assert (finding.check, finding.code) == ("channels", ErrorCode.MOD_001)
    assert finding.details["agent"] == NOBODY


def test_validate_passes_a_channel_binding_to_a_saved_graph(author, workspace):
    author.create_graph(graph(PIPELINE))
    write(workspace / "channels" / "ops.yaml", channel(graph=PIPELINE))

    assert author.validate(with_saved_graphs=False).ok


def test_validate_passes_a_channel_binding_to_a_drafted_graph(author, workspace):
    write(workspace / "channels" / "ops.yaml", channel(graph=DRAFT))

    assert author.validate(graphs=[graph(DRAFT)]).ok


def test_validate_flags_a_channel_binding_to_an_unknown_graph(author, workspace):
    write(workspace / "channels" / "ops.yaml", channel(graph=NOBODY))

    (finding,) = author.validate().findings

    assert (finding.check, finding.code) == ("channels", ErrorCode.MOD_001)
    assert finding.details["graph"] == NOBODY


def test_a_channel_target_that_cannot_be_read_is_not_reported_as_unknown(author, workspace):
    """깨진 대상 파일은 카탈로그 finding 하나로 족하고, 지목 검증에는 새어 들지 않는다."""
    (workspace / "graphs" / "pipe.yaml").write_text("not: [valid", encoding="utf-8")
    write(workspace / "channels" / "ops.yaml", channel(graph="pipe"))

    assert author.validate(graphs=[graph(OTHER)], with_saved_graphs=False).ok
    assert "channels" not in author.validate().checks()

    (workspace / "agents" / BETA).mkdir()
    (workspace / "agents" / BETA / "manifest.yaml").write_text("not: [valid", encoding="utf-8")
    write(workspace / "channels" / "ops.yaml", channel(agent=BETA))

    full = author.validate(with_saved_graphs=False)
    assert "channels" not in full.checks()
    assert full.checks() == ("catalog",)


def test_a_channel_target_cannot_be_deleted(author, workspace):
    author.create_graph(graph(PIPELINE))
    write(workspace / "channels" / "ops.yaml", channel(graph=PIPELINE))

    with pytest.raises(AaestroError) as excinfo:
        author.delete_graph(PIPELINE)
    assert excinfo.value.details["referenced_by"] == ["ops"]
    assert (workspace / "graphs" / f"{PIPELINE}.yaml").exists()

    (workspace / "channels" / "ops.yaml").unlink()
    author.delete_graph(PIPELINE)
    write(workspace / "channels" / "ops.yaml", channel(agent=ALPHA))
    with pytest.raises(AaestroError) as excinfo:
        author.delete_agent(ALPHA)
    assert excinfo.value.details["referenced_by"] == ["ops"]
    assert (workspace / "agents" / ALPHA / "manifest.yaml").exists()


# --- skillset requirements (#436) ---------------------------------------------------------

NEEDS_SIX = "skillsets/needs-six@0.1.0"


def _skillset_with_requirements(workspace: Path, requirements: str | bytes) -> None:
    """저장소의 run-notes 스킬셋을 이름만 바꿔 게시하고 requirements.txt 를 붙인다."""
    root = workspace / "modules" / "skillsets" / "needs-six" / "0.1.0"
    shutil.copytree(REPO_ROOT / "modules" / "skillsets" / "run-notes" / "0.1.0", root)
    document = yaml.safe_load((root / "skillset.yaml").read_text(encoding="utf-8"))
    document["metadata"]["name"] = "needs-six"
    write(root / "skillset.yaml", document)
    target = root / "requirements.txt"
    if isinstance(requirements, bytes):
        target.write_bytes(requirements)
    else:
        target.write_text(requirements, encoding="utf-8")


def _agent_with_skillset(name: str = SOLO) -> AgentManifest:
    document = agent(name).model_dump(mode="json", by_alias=True, exclude_none=True)
    document["spec"]["skillsets"] = [{"ref": NEEDS_SIX}]
    return AgentManifest.model_validate(document)


def _requirement_findings(report):
    return [f for f in report.findings if f.check == "skillset_requirements"]


def test_a_declarative_agent_with_skillset_requirements_is_refused_on_deploy(workspace):
    _skillset_with_requirements(workspace, "six==1.16.0\n")
    author = Author(catalog=Catalog.under(workspace), materials=InMemoryMaterialStore())

    report = author.validate(
        agents=[_agent_with_skillset()], graphs=[graph(G, agent_name=SOLO)], deploying=True
    )
    (finding,) = _requirement_findings(report)

    assert finding.code == ErrorCode.MOD_002
    assert finding.details == {"agent": SOLO, "skillsets": [NEEDS_SIX]}


def test_saving_and_draft_validation_do_not_ask_for_materials(workspace):
    _skillset_with_requirements(workspace, "six==1.16.0\n")
    author = Author(catalog=Catalog.under(workspace), materials=InMemoryMaterialStore())

    assert _requirement_findings(author.validate(agents=[_agent_with_skillset()])) == []


def test_a_new_agent_with_requirements_is_saved_then_gets_materials_then_deploys(workspace):
    _skillset_with_requirements(workspace, "six==1.16.0\n")
    author = Author(catalog=Catalog.under(workspace), materials=InMemoryMaterialStore())

    author.create_agent(_agent_with_skillset())
    assert (
        _requirement_findings(author.validate(graphs=[graph(G, agent_name=SOLO)], deploying=True))
        != []
    )

    author.save_materials(SOLO, {"src/agent.py": "MARK = 1"})
    assert (
        _requirement_findings(author.validate(graphs=[graph(G, agent_name=SOLO)], deploying=True))
        == []
    )


def test_an_agent_with_materials_may_declare_skillset_requirements(workspace):
    _skillset_with_requirements(workspace, "six==1.16.0\n")
    materials = InMemoryMaterialStore()
    materials.put(Materials(agent=SOLO, version="0.1.0", files={"src/agent.py": "MARK = 1"}))
    author = Author(catalog=Catalog.under(workspace), materials=materials)

    assert _requirement_findings(author.validate(agents=[_agent_with_skillset()])) == []


def test_without_a_material_store_requirements_are_refused_on_deploy_only(workspace):
    """굽지 못하는 구성 (#1019) — 저장 · 초안은 통과하고 배포 검증만 거절한다."""
    _skillset_with_requirements(workspace, "six==1.16.0\n")
    author = Author(catalog=Catalog.under(workspace))

    assert _requirement_findings(author.validate(agents=[_agent_with_skillset()])) == []
    report = author.validate(
        agents=[_agent_with_skillset()], graphs=[graph(G, agent_name=SOLO)], deploying=True
    )
    assert [f.code for f in _requirement_findings(report)] == [ErrorCode.MOD_002]


def test_unreadable_requirements_are_a_finding_not_a_crash(workspace):
    _skillset_with_requirements(workspace, b"\xff\xfe not utf-8\n")
    author = Author(catalog=Catalog.under(workspace))

    (finding,) = _requirement_findings(author.validate(agents=[_agent_with_skillset()]))

    assert finding.code == ErrorCode.MOD_003
    assert finding.details == {"agent": SOLO, "skillset": NEEDS_SIX}


# --- 사용자 시야의 저장 · 삭제가 남의 그래프를 깨거나 드러내지 않는다 (#1183) -----------------


def _user_author(workspace: Path, *, hidden: set[str]) -> Author:
    """``hidden`` 그래프 키를 보지 못하는 일반 사용자 — 운영자 그래프를 흉내 낸다."""
    return Author(
        catalog=Catalog.under(workspace),
        visible=lambda kind, key: not (kind == "graph" and key in hidden),
    )


def test_a_user_agent_save_that_breaks_a_hidden_graph_is_refused_without_naming_it(workspace):
    Author(catalog=Catalog.under(workspace)).create_graph(graph(PIPELINE))
    user = _user_author(workspace, hidden={PIPELINE})

    with pytest.raises(AaestroError) as excinfo:
        user.save_agent(ALPHA, agent(ALPHA, "0.2.0"))

    assert excinfo.value.code == ErrorCode.VAL_002
    assert excinfo.value.message == "agent change would break graphs that use it"
    assert excinfo.value.details == {"agents": [ALPHA]}
    assert PIPELINE not in str(excinfo.value) + repr(excinfo.value.details)
    assert Catalog.under(workspace).agent(ALPHA).metadata.version == "0.1.0"


def test_a_visible_broken_graph_is_reported_and_the_hidden_one_stays_unseen(workspace):
    operator = Author(catalog=Catalog.under(workspace))
    operator.create_graph(graph(PIPELINE))
    operator.create_graph(graph(G))
    both = _user_author(workspace, hidden={PIPELINE})
    alone = Author(
        catalog=Catalog.under(workspace),
        visible=lambda kind, key: not (kind == "graph" and key == PIPELINE),
    )

    with pytest.raises(AaestroError) as excinfo:
        both.save_agent(ALPHA, agent(ALPHA, "0.2.0"))

    assert excinfo.value.code == ErrorCode.VAL_001
    assert PIPELINE not in repr(excinfo.value.details)
    assert G in repr(excinfo.value.details)
    # 숨겨진 그래프를 지워도 같은 응답 — 개수 · 존재가 드러나지 않는다
    Path(workspace / "graphs" / f"{PIPELINE}.yaml").unlink()
    with pytest.raises(AaestroError) as without:
        alone.save_agent(ALPHA, agent(ALPHA, "0.2.0"))
    assert without.value.details == excinfo.value.details


def test_a_user_agent_save_ignores_hidden_breakage_it_did_not_cause(workspace):
    """사용자가 고칠 수 없는 숨긴 결함 (남의 깨진 에이전트) 은 저장을 막지 않는다."""
    # 숨긴 그래프가 다음 버전을 가리킨다 — 저장이 그것을 고친다
    write(
        workspace / "graphs" / f"{PIPELINE}.yaml",
        graph(PIPELINE, agent_version="0.2.0").model_dump(mode="json", by_alias=True),
    )
    write(workspace / "agents" / BETA / "manifest.yaml", {"broken": True})
    user = Author(
        catalog=Catalog.under(workspace),
        visible=lambda kind, key: (kind, key) not in {("graph", PIPELINE), ("agent", BETA)},
    )

    user.save_agent(ALPHA, agent(ALPHA, "0.2.0"))

    assert Catalog.under(workspace).agent(ALPHA).metadata.version == "0.2.0"


def test_an_operator_agent_save_still_reports_every_broken_graph(author):
    author.create_graph(graph(PIPELINE))

    with pytest.raises(AaestroError) as excinfo:
        author.save_agent(ALPHA, agent(ALPHA, "0.2.0"))

    assert excinfo.value.code == ErrorCode.VAL_001
    assert PIPELINE in repr(excinfo.value.details)


def test_a_user_delete_refused_only_by_hidden_graphs_names_nothing(workspace):
    operator = Author(catalog=Catalog.under(workspace))
    operator.create_graph(graph(PIPELINE))
    user = _user_author(workspace, hidden={PIPELINE})

    with pytest.raises(AaestroError) as excinfo:
        user.delete_agent(ALPHA)

    assert excinfo.value.code == ErrorCode.VAL_002
    assert excinfo.value.message == "agent is referenced by graphs and cannot be deleted"
    assert excinfo.value.details == {"agent": ALPHA}
    assert (workspace / "agents" / ALPHA / "manifest.yaml").exists()


@pytest.mark.parametrize("hidden_too", [False, True])
def test_a_user_delete_lists_only_visible_referencing_graphs(workspace, hidden_too):
    operator = Author(catalog=Catalog.under(workspace))
    operator.create_graph(graph(G))
    if hidden_too:
        operator.create_graph(graph(PIPELINE))
    user = _user_author(workspace, hidden={PIPELINE})

    with pytest.raises(AaestroError) as excinfo:
        user.delete_agent(ALPHA)

    assert excinfo.value.message == "agent is referenced by graphs and cannot be deleted"
    assert excinfo.value.details == {"agent": ALPHA, "referenced_by": [G]}


def test_an_operator_delete_lists_every_referencing_graph(author):
    author.create_graph(graph(PIPELINE))
    author.create_graph(graph(G))

    with pytest.raises(AaestroError) as excinfo:
        author.delete_agent(ALPHA)

    assert excinfo.value.details == {"agent": ALPHA, "referenced_by": sorted([PIPELINE, G])}


def test_a_hidden_graph_already_broken_on_this_agent_does_not_block_its_save(workspace):
    """숨긴 그래프가 이미 없는 버전을 가리키면 이 저장이 새로 깬 것이 아니다."""
    write(
        workspace / "graphs" / f"{PIPELINE}.yaml",
        graph(PIPELINE, agent_version="0.9.0").model_dump(mode="json", by_alias=True),
    )
    user = _user_author(workspace, hidden={PIPELINE})

    user.save_agent(ALPHA, agent(ALPHA, "0.2.0"))

    assert Catalog.under(workspace).agent(ALPHA).metadata.version == "0.2.0"


def test_unrelated_hidden_breakage_does_not_hide_a_graph_the_save_breaks(workspace):
    """남의 깨진 선언이 저장소에 있어도 이 저장이 새로 깨는 숨긴 그래프는 잡는다."""
    Author(catalog=Catalog.under(workspace)).create_graph(graph(PIPELINE))
    write(workspace / "agents" / BETA / "manifest.yaml", {"broken": True})
    user = Author(
        catalog=Catalog.under(workspace),
        visible=lambda kind, key: (kind, key) not in {("graph", PIPELINE), ("agent", BETA)},
    )

    with pytest.raises(AaestroError) as excinfo:
        user.save_agent(ALPHA, agent(ALPHA, "0.2.0"))

    assert excinfo.value.message == "agent change would break graphs that use it"


def _two_agent_graph(name: str, version: str = "0.1.0") -> dict:
    document = graph(name).model_dump(mode="json", by_alias=True)
    document["spec"]["nodes"] = [
        {"id": "step", "agent": f"agents/{ALPHA}@{version}"},
        # 노드 id 는 promptset 템플릿 이름이어야 한다 — solo 에는 step · default 가 있다
        {"id": "default", "agent": f"agents/{BETA}@{version}"},
    ]
    document["spec"]["edges"] = [
        {"from": "START", "to": "step"},
        {"from": "step", "to": "default"},
        {"from": "default", "to": "END"},
    ]
    return document


def test_a_user_bulk_save_that_breaks_a_hidden_graph_is_refused_without_naming_it(workspace):
    """일괄 저장도 단건과 같은 검사를 지난다 (#1183) — 숨긴 그래프를 깨는 묶음은 쓰지 않는다."""
    Author(catalog=Catalog.under(workspace)).create_graph(graph(PIPELINE))
    user = _user_author(workspace, hidden={PIPELINE})

    with pytest.raises(AaestroError) as excinfo:
        user.save_all(graphs={}, agents={ALPHA: agent(ALPHA, "0.2.0")})

    assert excinfo.value.code == ErrorCode.VAL_002
    assert excinfo.value.message == "agent change would break graphs that use it"
    assert excinfo.value.details == {"agents": [ALPHA]}
    assert Catalog.under(workspace).agent(ALPHA).metadata.version == "0.1.0"


def test_a_user_bulk_save_of_two_agents_is_judged_as_one_bundle(workspace):
    """묶음의 에이전트 둘이 함께 숨긴 그래프를 깨면 거절, 함께 고치면 저장한다."""
    write(
        workspace / "agents" / BETA / "manifest.yaml",
        agent(BETA).model_dump(mode="json", by_alias=True, exclude_none=True),
    )
    write(workspace / "graphs" / f"{PIPELINE}.yaml", _two_agent_graph(PIPELINE))
    user = _user_author(workspace, hidden={PIPELINE})
    bundle = {ALPHA: agent(ALPHA, "0.2.0"), BETA: agent(BETA, "0.2.0")}

    with pytest.raises(AaestroError) as excinfo:
        user.save_all(graphs={}, agents=bundle)
    assert excinfo.value.details == {"agents": sorted([ALPHA, BETA])}

    # 숨긴 그래프가 두 에이전트의 다음 버전을 가리키면 묶음이 그것을 고친다 — 막지 않는다
    write(workspace / "graphs" / f"{PIPELINE}.yaml", _two_agent_graph(PIPELINE, "0.2.0"))
    user.save_all(graphs={}, agents=bundle)
    assert Catalog.under(workspace).agent(BETA).metadata.version == "0.2.0"
