"""The one place that reads what the repository declares.

조회가 CLI 에만 묶여 있으면 UI 는 "무엇으로 조립할 수 있는가" 를 알 길이 없고,
CLI 만 고치고 API 를 빠뜨리는 일이 생긴다 (#240). 목록은 깨진 선언을 **이름을 대며**
따로 보고한다 — 하나 때문에 전체가 500 이 되면 어느 파일인지 모른다.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from aaestro.catalog import MODULE_TYPES, Catalog
from aaestro.core.errors import AaestroError, ErrorCode
from tests.fixtures.keys import KEY_1, KEY_2, KEY_3, KEY_4, KEY_5, KEY_6, KEY_7, KEY_8

REPO_ROOT = Path(__file__).resolve().parents[2]


def write(path: Path, document: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(document), encoding="utf-8")


def agent(name: str, version: str = "0.1.0") -> dict:
    return {
        "apiVersion": "aaestro/v1",
        "kind": "Agent",
        "metadata": {"name": name, "version": version},
        "spec": {
            "model": {"provider": "anthropic", "name": "claude-sonnet-5"},
            "promptset": {"ref": "promptsets/solo@0.1.0"},
        },
    }


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    write(tmp_path / "agents" / KEY_1 / "manifest.yaml", agent(KEY_1))
    write(tmp_path / "agents" / KEY_2 / "manifest.yaml", agent(KEY_2, "0.2.0"))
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
    (tmp_path / "modules" / "promptsets" / "solo" / "0.1.0" / "t.j2").write_text(
        "ok\n", encoding="utf-8"
    )
    (tmp_path / "graphs").mkdir()
    (tmp_path / "groups").mkdir()
    return tmp_path


# --- agents -------------------------------------------------------------------


def test_agents_are_keyed_by_name(workspace):
    found = Catalog.under(workspace).agents()

    assert sorted(found.items) == [KEY_1, KEY_2]
    assert found.items[KEY_2].metadata.version == "0.2.0"
    assert found.problems == ()


def test_a_single_agent_is_returned(workspace):
    assert Catalog.under(workspace).agent(KEY_1).name == KEY_1


def test_an_unknown_agent_is_not_found(workspace):
    with pytest.raises(AaestroError) as excinfo:
        Catalog.under(workspace).agent(KEY_8)

    assert excinfo.value.code == ErrorCode.NF_001


# --- 깨진 선언 -----------------------------------------------------------------


def test_a_broken_declaration_is_reported_not_dropped(workspace):
    """조용히 빼면 운영자가 빠진 줄 모르고, 예외로 올리면 전체가 사라진다."""
    write(
        workspace / "agents" / KEY_3 / "manifest.yaml",
        {"apiVersion": "aaestro/v1", "kind": "Agent"},
    )

    found = Catalog.under(workspace).agents()

    assert sorted(found.items) == [KEY_1, KEY_2], "멀쩡한 것은 그대로 나와야 한다"
    assert len(found.problems) == 1
    assert found.problems[0].path.endswith(f"agents/{KEY_3}/manifest.yaml")
    assert found.problems[0].code == ErrorCode.VAL_002


def test_a_broken_single_lookup_names_the_field(workspace):
    """어느 파일의 어느 필드가 왜 인지 — 500 하나로 뭉개지 않는다."""
    write(
        workspace / "agents" / KEY_3 / "manifest.yaml",
        {"apiVersion": "aaestro/v1", "kind": "Agent"},
    )

    with pytest.raises(AaestroError) as excinfo:
        Catalog.under(workspace).agent(KEY_3)

    details = excinfo.value.details
    assert details["path"].endswith(f"agents/{KEY_3}/manifest.yaml")
    assert any(e["field"] == "metadata" for e in details["errors"])


def test_unreadable_yaml_is_a_problem_with_its_path(workspace):
    (workspace / "agents" / KEY_4).mkdir()
    (workspace / "agents" / KEY_4 / "manifest.yaml").write_text(
        "- not: [a mapping", encoding="utf-8"
    )

    found = Catalog.under(workspace).agents()

    assert found.problems[0].code == ErrorCode.CFG_001
    assert KEY_4 in found.problems[0].path


# --- modules ------------------------------------------------------------------


def test_module_refs_are_recovered_from_the_directory_layout(workspace):
    assert Catalog.under(workspace).module_refs() == frozenset({"promptsets/solo@0.1.0"})


def test_a_missing_module_root_yields_nothing(tmp_path):
    (tmp_path / "agents").mkdir()
    assert Catalog.under(tmp_path).module_refs() == frozenset()
    assert Catalog.under(tmp_path).modules("skillsets").items == {}


def test_modules_group_versions_by_name(workspace):
    write(
        workspace / "modules" / "promptsets" / "solo" / "0.2.0" / "promptset.yaml",
        {
            "apiVersion": "aaestro/v1",
            "kind": "Promptset",
            "metadata": {"name": "solo", "version": "0.2.0"},
            "spec": {
                "engine": "jinja2",
                "templates": {"default": {"file": "t.j2"}, "system": {"file": "t.j2"}},
            },
        },
    )
    (workspace / "modules" / "promptsets" / "solo" / "0.2.0" / "t.j2").write_text("ok\n")

    assert Catalog.under(workspace).modules("promptsets").items == {"solo": ("0.1.0", "0.2.0")}


def test_a_module_document_is_integrity_checked(workspace):
    document = Catalog.under(workspace).module("promptsets", "solo", "0.1.0")

    assert document["metadata"] == {"name": "solo", "version": "0.1.0"}


def test_an_unknown_module_version_is_not_found(workspace):
    with pytest.raises(AaestroError) as excinfo:
        Catalog.under(workspace).module("promptsets", "solo", "9.9.9")

    assert excinfo.value.code == ErrorCode.NF_001


@pytest.mark.parametrize("module_type", ["agents", "graphs", "nonsense"])
def test_only_module_types_are_browsable_as_modules(workspace, module_type):
    """에이전트/그래프는 모듈 경로가 아니다 — 자기 엔드포인트가 있다."""
    with pytest.raises(AaestroError) as excinfo:
        Catalog.under(workspace).modules(module_type)

    assert excinfo.value.code == ErrorCode.NF_001


_KINDS = {
    "skillsets": ("Skillset", "skillset.yaml"),
    "promptsets": ("Promptset", "promptset.yaml"),
    "memorysets": ("Memoryset", "memoryset.yaml"),
    "decisionsets": ("Decisionset", "decisionset.yaml"),
    "skillpacks": ("Skillpack", "skillpack.yaml"),
}


def _write_broken_module(workspace: Path, module_type: str) -> str:
    """타입마다 대표 깨짐 하나 — 선언 헤더는 맞고 내용만 스키마를 어긴다."""
    kind, filename = _KINDS[module_type]
    directory = workspace / "modules" / module_type / "bad" / "0.1.0"
    spec: dict = {"unknown_key": 1}
    if module_type == "promptsets":
        spec = {"engine": "jinja2", "templates": {"default": {"file": "t.j2"}}}
        (directory).mkdir(parents=True)
        (directory / "t.j2").write_text("{{ nope | no_such_filter }}\n", encoding="utf-8")
    if module_type == "skillpacks":
        spec = None
        (directory / "skills" / "x").mkdir(parents=True)
        (directory / "skills" / "x" / "SKILL.md").write_text("no frontmatter\n", encoding="utf-8")
    document = {
        "apiVersion": "aaestro/v1",
        "kind": kind,
        "metadata": {"name": "bad", "version": "0.1.0"},
    }
    if spec is not None:
        document["spec"] = spec
    write(directory / filename, document)
    return f"modules/{module_type}/bad/0.1.0"


@pytest.mark.parametrize("module_type", MODULE_TYPES)
def test_a_module_missing_from_the_listing_is_rejected_by_single_lookup(workspace, module_type):
    """목록에서 빠진 깨진 모듈은 단건도 같은 코드로 거절한다 (#731)."""
    suffix = _write_broken_module(workspace, module_type)
    catalog = Catalog.under(workspace)

    listed = catalog.modules(module_type)
    assert "bad" not in listed.items
    problem = next(p for p in listed.problems if p.path.endswith(suffix))
    assert problem.code != ErrorCode.MOD_001
    with pytest.raises(AaestroError) as excinfo:
        catalog.module(module_type, "bad", "0.1.0")

    assert excinfo.value.code == problem.code
    assert excinfo.value.message == problem.message


def test_module_types_are_the_read_only_ones():
    """04 Registry 2 — 전부 읽기 전용. skillpack 은 #373 에서 더해졌다."""
    assert MODULE_TYPES == ("skillsets", "promptsets", "memorysets", "skillpacks", "decisionsets")


# --- 설정 루트 -----------------------------------------------------------------


def test_config_roots_resolve_against_the_repo_root(tmp_path):
    """설정의 상대 경로는 작업 디렉토리가 아니라 레포 루트 기준이다."""
    from aaestro.config import RegistryRoots

    catalog = Catalog.from_config(RegistryRoots(), base=tmp_path)

    assert catalog.roots.agents == (tmp_path / "agents").resolve()
    assert catalog.roots.skillsets == (tmp_path / "modules" / "skillsets").resolve()


# --- 실제 저장소 -----------------------------------------------------------------


def test_the_real_repository_has_no_broken_declarations():
    """저장소의 선언이 전부 읽혀야 한다 — 깨진 것이 있으면 여기서 이름이 나온다."""
    catalog = Catalog.under(REPO_ROOT)

    for found in (catalog.agents(), catalog.graphs(), catalog.groups()):
        assert found.problems == (), [p.path for p in found.problems]
    assert catalog.agents().items and catalog.graphs().items and catalog.groups().items


# --- 리뷰 반영 (#247) ------------------------------------------------------------


def test_the_listing_key_is_the_location_not_the_declared_name(workspace):
    """`agents/foo/manifest.yaml` 이 `name: bar` 를 선언하면 목록 키 `bar` 로는
    단건 조회가 안 된다 — 위치가 정체성이므로 그런 선언은 깨진 것이다."""
    write(workspace / "agents" / KEY_5 / "manifest.yaml", agent(KEY_6))

    found = Catalog.under(workspace).agents()

    assert KEY_6 not in found.items and KEY_5 not in found.items
    problem = next(p for p in found.problems if p.path.endswith(f"agents/{KEY_5}/manifest.yaml"))
    assert problem.code == ErrorCode.VAL_002
    assert "location" in problem.message


def test_a_single_lookup_rejects_a_name_mismatch_too(workspace):
    write(workspace / "agents" / KEY_5 / "manifest.yaml", agent(KEY_6))

    with pytest.raises(AaestroError) as excinfo:
        Catalog.under(workspace).agent(KEY_5)

    assert excinfo.value.details == {
        "path": str(workspace / "agents" / KEY_5 / "manifest.yaml"),
        "located": KEY_5,
    }
    # 선언에 적힌 이름은 싣지 않는다 — 기대 값 (위치) 만 말한다 (#386)
    assert KEY_6 not in str(excinfo.value.details)


def test_two_files_cannot_silently_overwrite_each_other(workspace):
    """같은 이름을 선언한 두 파일 — 위치 키를 쓰면 둘 다 살아남거나 둘 다 깨진다."""
    write(workspace / "agents" / KEY_7 / "manifest.yaml", agent(KEY_1))

    found = Catalog.under(workspace).agents()

    assert found.items[KEY_1].metadata.version == "0.1.0", "원래 alpha 가 덮어써졌다"
    assert any(p.path.endswith(f"{KEY_7}/manifest.yaml") for p in found.problems)


def test_graphs_and_groups_use_the_filename_stem_as_identity(workspace):
    write(
        workspace / "groups" / "research.yaml",
        {
            "apiVersion": "aaestro/v1",
            "kind": "Group",
            "metadata": {"name": "science"},
            "spec": {},
        },
    )

    found = Catalog.under(workspace).groups()

    assert found.items == {}
    assert found.problems[0].path.endswith("groups/research.yaml")


def test_non_utf8_is_a_problem_not_a_crash(workspace):
    (workspace / "agents" / KEY_8).mkdir()
    (workspace / "agents" / KEY_8 / "manifest.yaml").write_bytes(b"name: caf\xe9\n")

    found = Catalog.under(workspace).agents()

    assert sorted(found.items) == [KEY_1, KEY_2]
    assert any(p.code == ErrorCode.CFG_001 and KEY_8 in p.path for p in found.problems)


def test_an_empty_module_directory_is_not_published(workspace):
    """디렉토리만 있고 문서가 없는 ref 를 해석 가능으로 넘기면 배포 검증은 통과하고
    로드에서야 실패한다 — 그 ref 는 게시된 것이 아니다."""
    (workspace / "modules" / "promptsets" / "ghost" / "0.1.0").mkdir(parents=True)

    catalog = Catalog.under(workspace)

    assert "promptsets/ghost@0.1.0" not in catalog.module_refs()
    listed = catalog.modules("promptsets")
    assert "ghost" not in listed.items
    assert any("ghost" in p.path and p.code == ErrorCode.MOD_001 for p in listed.problems)


def test_a_module_whose_document_contradicts_its_path_is_not_published(workspace):
    write(
        workspace / "modules" / "promptsets" / "solo" / "0.9.0" / "promptset.yaml",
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

    listed = Catalog.under(workspace).modules("promptsets")

    assert listed.items == {"solo": ("0.1.0",)}
    assert any("0.9.0" in p.path for p in listed.problems)


def test_groups_have_their_own_root(tmp_path):
    """agents 루트를 옮겨도 groups 는 따라가지 않는다 — 명시 루트다."""
    from aaestro.modules.registry import RegistryRoots

    roots = RegistryRoots.under(tmp_path)
    moved = RegistryRoots(**{**roots.__dict__, "agents": tmp_path / "elsewhere"})

    assert Catalog(roots=moved).roots.groups == tmp_path / "groups"


# --- 이름의 정제 (#408) --------------------------------------------------------

_CONTROL = ("\x1b", "\n", "\r")


def _clean(text: str) -> bool:
    return not any(ch in text for ch in _CONTROL)


def test_a_module_version_dir_with_control_characters_is_reported_clean(workspace):
    (workspace / "modules" / "promptsets" / "solo" / "0.1.0\x1b[31m\nINJECTED").mkdir()

    listed = Catalog.under(workspace).modules("promptsets")

    assert listed.items == {"solo": ("0.1.0",)}
    assert len(listed.problems) == 1
    problem = listed.problems[0]
    assert _clean(problem.path)
    assert _clean(problem.message)


def test_a_version_dir_with_a_trailing_newline_is_not_published(workspace):
    """``$`` 는 끝의 개행 앞에서도 맞는다 — ``0.1.0\\n`` 이 ``0.1.0`` 으로 게시되면 안 된다."""
    (workspace / "modules" / "promptsets" / "solo" / "0.1.0\n").mkdir()

    listed = Catalog.under(workspace).modules("promptsets")

    assert listed.items == {"solo": ("0.1.0",)}
    assert all(_clean(p.path) for p in listed.problems)


def test_an_agent_dir_with_control_characters_is_reported_clean(workspace):
    write(workspace / "agents" / "bad\x1b[31m" / "manifest.yaml", agent("bad"))

    listed = Catalog.under(workspace).agents()

    assert listed.problems
    assert all(_clean(p.path) and _clean(p.message) for p in listed.problems)


def test_an_unknown_module_lookup_sanitizes_the_name(workspace):
    with pytest.raises(AaestroError) as exc_info:
        Catalog.under(workspace).module("promptsets", "solo\x1b[31m\nX", "0.1.0")

    error = exc_info.value
    assert _clean(error.message)
    assert all(_clean(str(value)) for value in error.details.values())


def test_a_module_with_an_outside_link_is_not_published(workspace, tmp_path):
    outside = tmp_path / "outside.j2"
    outside.write_text("outside\n", encoding="utf-8")
    module = workspace / "modules" / "promptsets" / "solo" / "0.1.0"
    (module / "t.j2").unlink()  # fixture 가 둔 실제 파일을 링크로 바꾼다
    (module / "t.j2").symlink_to(outside)

    listed = Catalog.under(workspace).modules("promptsets")

    assert listed.items == {}
    assert [p.code for p in listed.problems] == [ErrorCode.MOD_003]


# --- channels (#366) -----------------------------------------------------------


def _channel(**spec):
    base = {
        "platform": "slack",
        "secrets": {"app": "A", "bot": "B"},
        "bindings": [{"match": {"direct": True}, "target": {"agent": "a", "input_key": "q"}}],
        "users": {"allow": []},
    }
    return {
        "apiVersion": "aaestro/v1",
        "kind": "Channel",
        "metadata": {"name": "x", "version": "0.1.0"},
        "spec": {**base, **spec},
    }


def test_channels_are_read_from_their_root(workspace):
    write(workspace / "channels" / "x.yaml", _channel())

    found = Catalog.under(workspace).channels()

    assert list(found.items) == ["x"] and found.problems == ()
    assert Catalog.under(workspace).channel("x").spec.platform == "slack"


def test_channels_missing_root_is_empty(workspace):
    assert Catalog.under(workspace).channels().items == {}


def test_channels_broken_declaration_is_a_problem_like_groups(workspace):
    write(workspace / "channels" / "x.yaml", _channel(secrets={"bot": "B"}))
    write(workspace / "groups" / "g.yaml", {"apiVersion": "aaestro/v1", "kind": "Group"})

    channel_problem = Catalog.under(workspace).channels().problems[0]
    group_problem = Catalog.under(workspace).groups().problems[0]

    assert channel_problem.code == group_problem.code
    assert channel_problem.path.endswith("channels/x.yaml")


def test_channel_unknown_key_is_rejected(workspace):
    write(workspace / "channels" / "x.yaml", _channel(bogus=1))

    assert Catalog.under(workspace).channels().problems
    write(workspace / "groups" / "x.yaml", {"apiVersion": "aaestro/v1", "kind": "Group", "z": 1})
    with pytest.raises(AaestroError) as channel_err:
        Catalog.under(workspace).channel("x")
    with pytest.raises(AaestroError) as group_err:
        Catalog.under(workspace).group("x")
    assert channel_err.value.code == group_err.value.code


def test_channel_not_found_has_the_groups_code(workspace):
    from aaestro.modules.registry import RegistryRoots

    with pytest.raises(AaestroError) as group_err:
        Catalog.under(workspace).group("nope")
    with pytest.raises(AaestroError) as missing:
        Catalog.under(workspace).channel("nope")
    no_root = Catalog(
        roots=RegistryRoots(**{**Catalog.under(workspace).roots.__dict__, "channels": None})
    )
    with pytest.raises(AaestroError) as unset:
        no_root.channel("nope")

    assert missing.value.code == unset.value.code == group_err.value.code


# --- ULID keys (#1137) --------------------------------------------------------

ULID_KEY = "01mahhb0e8wr7ksc8j61hcqqw0"


@pytest.mark.parametrize("kind", ["agent", "graph"])
def test_a_non_ulid_key_is_rejected_by_single_lookup_paths(workspace, kind):
    catalog = Catalog.under(workspace)
    path_of = catalog.agent_path if kind == "agent" else catalog.graph_path

    with pytest.raises(AaestroError) as raised:
        path_of("alpha")

    assert raised.value.code == ErrorCode.VAL_002
    assert path_of(ULID_KEY).name in {"manifest.yaml", f"{ULID_KEY}.yaml"}


def test_the_agent_listing_reports_a_non_ulid_key_as_a_problem(workspace):
    write(workspace / "agents" / ULID_KEY / "manifest.yaml", agent(ULID_KEY))
    for name in ("alpha", "beta"):
        write(workspace / "agents" / name / "manifest.yaml", agent(name))

    listing = Catalog.under(workspace).agents()

    assert set(listing.items) == {KEY_1, KEY_2, ULID_KEY}
    assert {p.code for p in listing.problems} == {ErrorCode.VAL_002}
    assert len(listing.problems) == 2  # alpha, beta


def test_the_graph_listing_reports_a_non_ulid_key_as_a_problem(workspace):
    (workspace / "graphs" / "alpha.yaml").write_text("x: 1\n", encoding="utf-8")

    listing = Catalog.under(workspace).graphs()

    assert listing.items == {}
    assert [p.message for p in listing.problems] == ["declaration key must be a ULID"]
