"""Skillset ``requirements.txt`` — reading, grammar and pin conflicts (#436).

requirements.txt 는 신뢰하지 않는 입력이다 — 닫힌 문법 밖의 줄 (pip 옵션 · URL · 경로) 은
설치 출처를 바꿀 수 있으므로 거절하고, 에러에는 줄 내용을 싣지 않는다.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from aaestro.core.errors import AaestroError, ErrorCode
from aaestro.core.yamlio import MAX_YAML_BYTES
from aaestro.modules.compatibility import check_requirement_pins
from aaestro.modules.registry import ModuleRegistry
from aaestro.modules.skillset import SkillsetRequirement, normalize_package, read_requirements

REF = "skillsets/custom@0.1.0"


def _module(tmp_path: Path, requirements: str | bytes | None):
    module = tmp_path / "modules" / "skillsets" / "custom" / "0.1.0"
    module.mkdir(parents=True)
    (module / "skillset.yaml").write_text("kind: Skillset\n", encoding="utf-8")
    if isinstance(requirements, str):
        (module / "requirements.txt").write_text(requirements, encoding="utf-8")
    elif isinstance(requirements, bytes):
        (module / "requirements.txt").write_bytes(requirements)
    return ModuleRegistry.under(tmp_path).resolve(REF)


def test_a_skillset_without_requirements_has_none(tmp_path):
    assert read_requirements(_module(tmp_path, None), REF) == ()


def test_requirement_lines_are_parsed_and_comments_skipped(tmp_path):
    path = _module(
        tmp_path,
        "# 주석\n\nSix==1.16.0  # inline\nrequests[socks] >=2.0, <3\nZope.Interface\n",
    )

    assert read_requirements(path, REF) == (
        SkillsetRequirement(name="six", line="Six==1.16.0", pin="1.16.0"),
        SkillsetRequirement(name="requests", line="requests[socks] >=2.0, <3", pin=None),
        SkillsetRequirement(name="zope-interface", line="Zope.Interface", pin=None),
    )


@pytest.mark.parametrize(
    "line",
    [
        "--index-url https://evil.example/simple",
        "-r other.txt",
        "-e .",
        "--extra-index-url https://evil.example",
        "pkg @ https://evil.example/pkg.whl",
        "https://evil.example/pkg.whl",
        "./local/path",
        "/abs/path",
        "pkg==1.0; python_version < '3.13'",
        "pkg==1.0 --hash=sha256:abc",
        "pkg===",
        "git+https://example.com/repo.git",
    ],
)
def test_lines_outside_the_grammar_are_refused_without_their_text(tmp_path, line):
    path = _module(tmp_path, f"ok==1.0\n{line}\n")

    with pytest.raises(AaestroError) as exc_info:
        read_requirements(path, REF)

    assert exc_info.value.code == ErrorCode.VAL_002
    assert exc_info.value.details == {"skillset": REF, "line": 2}
    assert "evil" not in str(exc_info.value)


def test_an_oversized_file_is_refused(tmp_path):
    path = _module(tmp_path, b"a" * (MAX_YAML_BYTES + 1))

    with pytest.raises(AaestroError) as exc_info:
        read_requirements(path, REF)

    assert exc_info.value.code == ErrorCode.MOD_003


def test_a_file_at_the_limit_is_read(tmp_path):
    body = b"six==1.16.0\n" + b"#" * (MAX_YAML_BYTES - len(b"six==1.16.0\n"))
    assert len(read_requirements(_module(tmp_path, body), REF)) == 1


def test_a_non_utf8_file_is_refused(tmp_path):
    with pytest.raises(AaestroError) as exc_info:
        read_requirements(_module(tmp_path, b"\xff\xfe\n"), REF)

    assert exc_info.value.code == ErrorCode.MOD_003


def test_a_fifo_is_refused_instead_of_blocking(tmp_path):
    path = _module(tmp_path, None)
    os.mkfifo(path.root / "requirements.txt")

    with pytest.raises(AaestroError) as exc_info:
        read_requirements(path, REF)

    assert exc_info.value.code == ErrorCode.MOD_003


def test_package_names_are_normalized():
    assert normalize_package("Foo_Bar.baz") == "foo-bar-baz"


# --- 고정 충돌 ----------------------------------------------------------------------


def _pins(**by_ref: list[tuple[str, str | None]]):
    return {
        ref.replace("_", "/"): [
            SkillsetRequirement(name=name, line=f"{name}=={pin}", pin=pin) for name, pin in lines
        ]
        for ref, lines in by_ref.items()
    }


def test_the_same_package_pinned_to_different_versions_is_refused():
    with pytest.raises(AaestroError) as exc_info:
        check_requirement_pins("custom", _pins(a=[("six", "1.16.0")], b=[("six", "1.15.0")]))

    assert exc_info.value.code == ErrorCode.MOD_002
    assert exc_info.value.details == {"package": "six", "skillsets": ["a", "b"]}


def test_the_same_pin_twice_passes():
    check_requirement_pins("custom", _pins(a=[("six", "1.16.0")], b=[("six", "1.16.0")]))


def test_unpinned_lines_never_conflict():
    check_requirement_pins("custom", _pins(a=[("six", "1.16.0")], b=[("six", None)]))
