"""Baking an agent image from stored materials (#265).

02 의 lifecycle 은 `Declared ──build──▶ Built ──start──▶ Starting` 이고 Rule 1 은 "이미지
빌드는 배포 파이프라인에서 — 런타임 중 빌드 금지" 다. 그 `build` 화살표를 당기는 코드가
없어서, 커스텀 에이전트는 사람이 `make build` 로 굽고 control plane 은 태그만 참조했다.

여기서는 **명시적 단계**로 당긴다: 스토어(#264)의 재료와 카탈로그의 선언을 임시 디렉토리에
조립해 굽고, 그 디렉토리를 지운다. 저장도 배포도 굽지 않는다 — 저장이 분 단위가 되어서도,
배포가 런타임 빌드가 되어서도 안 된다.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import functools
import json
import os
import posixpath
import re
import shutil
import sqlite3
import stat
import tempfile
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

import structlog
from pydantic import ValidationError

from aaestro.core.errors import (
    AaestroError,
    ErrorCategory,
    ErrorCode,
    printable_label,
    raise_detached,
)
from aaestro.core.manifest import AgentManifest
from aaestro.core.sqlite import sqlite_transient
from aaestro.core.yamlio import MAX_YAML_BYTES, YamlReadError, load_yaml_bytes
from aaestro.materials import DOCKERFILE, SOURCE_ROOT
from aaestro.modules.compatibility import check_requirement_pins
from aaestro.modules.registry import ModulePath, ModuleRegistry, RegistryRoots, inside
from aaestro.modules.skillset import read_requirements
from aaestro.modules.skilltree import SkillViolation, check_links

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterator, Sequence

    from structlog.typing import FilteringBoundLogger

    from aaestro.catalog import Catalog
    from aaestro.materials import Materials
    from aaestro.runtime.docker.engine import DockerClient

log = structlog.get_logger(__name__)

_RECORD_WRITE_FAILED = "agent image build record write failed"
_BUILD_FAILED = "agent image build failed"

BASE_IMAGE_PREFIX = "aaestro/agent-base:"
IMAGE_PREFIX = "aaestro/agent-"
MANIFEST_NAME = "manifest.yaml"
MODULES_NAME = "modules"

SKELETON_DOCKERFILE = f"""\
# 스켈레톤 기본 — 재료에 Dockerfile 이 없을 때 쓴다 (#265).
# 컨텍스트 루트는 임시 디렉토리이고, 경로는 전부 그 기준이다.
ARG BASE_TAG=0.1.0
FROM {BASE_IMAGE_PREFIX}${{BASE_TAG}}

COPY --chown=1000:1000 {MANIFEST_NAME} /app/{MANIFEST_NAME}
COPY --chown=1000:1000 {MODULES_NAME}/ /app/{MODULES_NAME}/
COPY --chown=1000:1000 {SOURCE_ROOT}/ /app/{SOURCE_ROOT}/

ENV PYTHONPATH=/app/{SOURCE_ROOT} \\
    AAESTRO_ROOT=/app
"""

REQUIREMENTS_NAME = "skillset-requirements.txt"
_REQUIREMENTS_TARGET = "/usr/local/share/aaestro/skillset-requirements.txt"
_BASE_CONSTRAINTS = "/usr/local/share/aaestro/base-constraints.txt"

# 스킬셋 requirements 설치 단계 (#436) — 스켈레톤 · 운영자 Dockerfile 모두 마지막 스테이지 끝에
# 붙인다 (운영자가 빠뜨려도 조용히 빠지지 않게). 설치는 root 로 하고 base 의 사용자로 되돌린다
# (런타임도 1000:1000 으로 띄운다). base 에 이미 설치된 패키지는 그 버전으로 묶는다 — 스킬셋이
# agentd 의 의존성을 바꾸면 빌드가 실패하지 조용히 덮이지 않는다
_INSTALL_REQUIREMENTS = f"""
# 스킬셋 requirements — 빌더가 붙인다 (#436)
USER root
COPY {REQUIREMENTS_NAME} {_REQUIREMENTS_TARGET}
RUN pip list --format=freeze > {_BASE_CONSTRAINTS} \\
    && pip install --no-cache-dir -c {_BASE_CONSTRAINTS} -r {_REQUIREMENTS_TARGET}
USER 1000:1000
"""

_FLAG = re.compile(r"^--\S+")
# 해석을 바꾸는 파서 지시문 모양 — 위치와 무관하게 거절한다 (BuildKit 의 관용성을 확인할 수 없다).
# `check` 는 lint 동작만 바꾸므로 허용한다
# `//syntax=` 와 JSON 형태 `{"syntax": …}` 도 BuildKit 이 읽을 수 있다 (추정) — 같이 거절한다
_REFUSED_DIRECTIVE = re.compile(
    r"^(?:#|//)\s*(?:escape|syntax)\s*=|^\{.*\"\s*(?:escape|syntax)\s*\"", re.IGNORECASE
)
_ASCII_SPACE = frozenset(" \t\n\v\f\r")
# Docker 의 지시문 · 인자 구분과 이어 쓰기 (`\` 뒤 공백 허용) — `str.split()` 과 다르다
_SEPARATOR = re.compile(r"[ \t\v\f\r]+")
_CONTINUATION = re.compile(r"\\[ \t]*$")
# 해석이 갈릴 수 있는 표기 (따옴표 · `\` · `$` · `:` · `@`) 는 허용 목록 밖이다
_SAFE_SOURCE = re.compile(r"[A-Za-z0-9._/*?-]+")
_SAFE_USER = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*(:[A-Za-z0-9_][A-Za-z0-9_.-]*)?")
_QUOTING = frozenset("'\"\\$")
_DIGEST = r"@sha256:[0-9a-f]{64}"
_TAG = r"(?:[A-Za-z0-9_][A-Za-z0-9_.-]*|\$\{[A-Za-z_][A-Za-z0-9_]*\})"
# 태그 자리의 `${NAME}` 과 다이제스트 고정 (태그 없이도) 만 허용 — 저장소 이름은 고정이다
_BASE_IMAGE = re.compile(
    re.escape(BASE_IMAGE_PREFIX.removesuffix(":")) + rf"(?::{_TAG}(?:{_DIGEST})?|{_DIGEST})"
)


class BuildStatus(StrEnum):
    """What the `build` arrow is doing."""

    BUILDING = "building"
    BUILT = "built"
    FAILED = "failed"


@dataclass(frozen=True)
class BuildRecord:
    """One build attempt — the evidence a deploy checks (#266)."""

    agent: str
    version: str
    status: str
    image: str
    log: str = ""
    error: str | None = None
    updated_at: str = ""

    @property
    def ok(self) -> bool:
        return self.status == BuildStatus.BUILT


@runtime_checkable
class BuildStore(Protocol):
    """Where build outcomes live so a restarted control plane still knows."""

    def upsert(self, record: BuildRecord) -> None: ...
    def get(self, agent: str, version: str) -> BuildRecord | None: ...
    def list(self) -> Sequence[BuildRecord]: ...

    def claim(self, record: BuildRecord, owner: str, lease_until: float, *, now: float) -> bool:
        """빌드 점유 (#850) — 행이 없거나 임대가 ``now`` 이전에 끝났을 때만 ``record`` 와 임대를
        한 연산으로 쓴다. 판정은 상태가 아니라 임대다: 취소는 굽기 스레드가 아직 도는 중에
        FAILED 를 쓴다. False 면 다른 소유자 (또는 같은 소유자의 앞선 빌드) 가 쥐고 있다."""
        ...

    def renew(self, agent: str, version: str, owner: str, lease_until: float) -> bool:
        """임대를 미룬다 — ``owner`` 가 아직 소유자일 때만. False 면 점유를 잃었다."""
        ...

    def finish(self, record: BuildRecord, owner: str) -> bool:
        """최종 결과를 쓴다 — ``owner`` 가 아직 소유자일 때만, 임대는 그대로. 점유를 잃은
        빌드는 남의 기록을 덮지 못한다 (False)."""
        ...

    def release(self, agent: str, version: str, owner: str) -> None:
        """임대를 놓는다 (만료 0) — ``owner`` 가 아직 소유자일 때만."""
        ...


@dataclass
class BuildLease:
    """How long a build's claim lasts and how it is renewed (#850).

    ``owner`` 는 이 빌더의 접두사다 — 빌드마다 그 뒤에 무작위 꼬리를 붙인 소유자를 쓴다. 한 빌더의
    옛 빌드 (취소 뒤 늦게 끝나는 기록 쓰기) 가 새 빌드의 기록 · 임대를 소유자 일치로 덮지 못하게.

    빌드 점유의 임대 — ``orchestrator.run.RunLease`` 와 같은 결 (runtime 은 orchestrator 를
    import 하지 못한다). 굽는 동안 ``margin_s`` 마다 미루고, 굽기가 끝나면 놓는다. 프로세스가
    죽으면 ``duration_s`` 뒤에 다른 쪽이 가져간다.

    shortcut: 겹치지 않는 것은 시간 여유로만 보장한다 — 마지막 갱신에서 ``duration_s`` 임대가
    끝날 때까지 갱신하지 못하면 (갱신은 ``margin_s`` 마다라 여유는 약 ``duration_s - margin_s``
    — 호스트 간 시계 차이 · 저장소 지연 · 루프 정지 포함) 다른 쪽이 가져가 같은 태그를 두 번
    구울 수 있다.
    docker build 는 취소할 수 없어 점유를 잃어도 굽기는 계속되고, 결과 기록만 막힌다 (`finish`).
    """

    owner: str = field(default_factory=lambda: f"owner-{uuid.uuid4().hex}")
    duration_s: float = 30.0
    clock: Callable[[], float] = time.time
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep

    @property
    def margin_s(self) -> float:
        """갱신 주기이자 정지 여유 — 만료 이만큼 전에 갱신을 멈춘다."""
        return self.duration_s / 3


def image_tag(agent: str, version: str) -> str:
    """The tag the framework owns — 버전이 곧 "이 선언으로 구운 이미지" 의 식별자다."""
    return f"{IMAGE_PREFIX}{agent}:{version}"


def _invalid(message: str, **details: object) -> AaestroError:
    return AaestroError(
        category=ErrorCategory.VALIDATION,
        code=ErrorCode.VAL_002,
        message=message,
        details=dict(details),
    )


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _tokens(text: str) -> list[str]:
    return [t for t in _SEPARATOR.split(text) if t]


def _instructions(text: str) -> list[tuple[int, str, str]]:
    """Dockerfile 을 (시작 줄 번호, 대문자 지시문, 나머지) 로 푼다 — 모든 검사가 같은 해석을 쓴다.

    Docker 의 규칙 그대로다: `\\` (뒤의 공백 · 탭 허용) 로 이어 쓴 줄은 **구분자 없이** 결합하고
    (`USER ro\\` + `ot` 는 `USER root`), 주석 · 빈 줄은 이어 쓰는 중에도 건너뛴다. 지시문과 인자는
    `[ \\t\\v\\f\\r]+` 로 가른다. 줄 번호는 1-based.
    shortcut: 이스케이프 문자는 `\\` 만 안다 — 바꾸는 `# escape=` 는 `check_dockerfile` 이 거절한다.
    """
    found: list[tuple[int, str, str]] = []
    start = 0
    buffer: str | None = None
    for number, raw in enumerate(text.split("\n"), 1):
        raw = raw.rstrip("\r")  # CRLF — Docker 는 줄 끝을 먼저 떼고 이어 쓰기를 본다
        stripped = raw.strip(" \t\v\f\r")
        if not stripped or stripped.startswith("#"):
            continue
        if buffer is None:
            start, buffer = number, ""
            raw = stripped  # 첫 줄만 앞 공백을 뗀다 — 이어 붙는 줄은 그대로 둔다
        if raw.rstrip(" \t").endswith("\\\\"):
            # BuildKit 은 `\\` 를 이스케이프된 백슬래시로 보아 이어 쓰기가 아니다 — 해석이 갈린다
            raise _invalid("Dockerfile must not end a line with an escaped backslash", line=number)
        cont = _CONTINUATION.search(raw)
        buffer += raw[: cont.start()] if cont else raw
        if cont is None:
            found.append((start, *_split_keyword(buffer)))
            buffer = None
    if buffer is not None:
        found.append((start, *_split_keyword(buffer)))
    return found


def _split_keyword(line: str) -> tuple[str, str]:
    parts = _SEPARATOR.split(line.strip(" \t\v\f\r"), maxsplit=1)
    return parts[0].upper(), parts[1] if len(parts) > 1 else ""


def _check_lexical(text: str) -> None:
    """줄 단위로 해석이 갈릴 수 있는 것을 거절한다 — 줄 번호는 그 줄이다.

    Docker 는 앞 공백 · 빈 줄 · 주석 판정에 유니코드 공백을 쓰지만 이 검사는 ASCII 공백만 안다 —
    ASCII 밖의 공백 (NBSP · NEL · U+2028 등) 은 둘의 해석을 가르므로 어디에 있든 거절한다.
    파서 지시문 `escape` 는 이어 쓰기 해석을, `syntax` 는 프런트엔드를 바꾼다.
    shortcut: 폭 없는 서식 문자 (범주 Cf) 는 양쪽이 같은 일반 문자로 읽어 거절하지 않는다.
    """
    for number, raw in enumerate(text.split("\n"), 1):
        if any(c.isspace() and c not in _ASCII_SPACE for c in raw):
            raise _invalid("Dockerfile must not contain non-ASCII whitespace", line=number)
        if _REFUSED_DIRECTIVE.search(raw.strip(" \t\v\f\r")):
            raise _invalid("Dockerfile must not use this parser directive", line=number)


def check_dockerfile(text: str) -> None:
    """Validate a Dockerfile against the layout rules (#263, #690).

    빌드가 시작되고 나면 이미지가 절반 만들어진 채 실패한다 — 규약 위반은 **굽기 전에**
    잡는다. Docker 해석을 흉내 내지 않는다: 해석이 갈릴 수 있는 표기 (heredoc · 따옴표 ·
    역슬래시 · 변수) 는 fail closed 다.

    Raises:
        AaestroError: VALIDATION/``VAL_002`` on any rule violation.
    """
    text = text.removeprefix("\ufeff")  # Docker 는 첫 줄의 UTF-8 BOM 을 뗀 뒤 파서 지시문을 본다
    _check_lexical(text)
    instructions = _instructions(text)
    for line, _, rest in instructions:
        if "<<" in rest:
            # heredoc 본문은 지시문처럼 보이는 줄을 숨기고 Docker 는 그 줄을 지시문으로 읽지 않는다
            raise _invalid("Dockerfile must not use heredocs", line=line)
    # 스테이지 = (FROM 줄, 이미지, 별칭, 그 스테이지의 USER 지시문들)
    stages: list[tuple[int, str, str, list[tuple[int, str]]]] = []
    for line, keyword, rest in instructions:
        if keyword == "FROM":
            image, alias = _from_parts(rest)
            stages.append((line, image, alias, []))
        elif keyword == "USER" and stages:
            stages[-1][3].append((line, rest))
    if not stages:
        raise _invalid("Dockerfile must declare a FROM")
    # 굽히는 이미지는 마지막 스테이지다 — 앞 스테이지 별칭을 따라 base 에 닿아야 한다.
    # 빌더 스테이지 (COPY --from 으로 산출물만 가져오는) 는 base 일 필요가 없다
    index = len(stages) - 1
    user: tuple[int, str] | None = None
    while True:
        line, image, _, users = stages[index]
        if user is None and users:
            user = users[-1]  # 스테이지마다 가장 가까운 USER — 별칭 상속이면 부모의 것이 이어진다
        parent = next((i for i in range(index - 1, -1, -1) if stages[i][2] == image.lower()), None)
        if parent is None:
            break
        index = parent
    if not _BASE_IMAGE.fullmatch(image):
        # agentd 가 base 에 들어 있다 — 다른 이미지에서 시작하면 Control API 가 없다.
        # 태그 자리의 `${NAME}` 만 변수를 받는다 (저장소 이름은 고정이다)
        raise _invalid(f"Dockerfile must end FROM {BASE_IMAGE_PREFIX}<tag>", line=stages[-1][0])
    if user is not None:
        if not _SAFE_USER.fullmatch(user[1]):
            # 변수 · 따옴표 · 역슬래시는 검사할 수 없다 — fail closed
            raise _invalid("USER must be a plain user[:group]", line=user[0])
        if _is_root(user[1]):
            # 설치 동안 root 로 올라가는 것은 흔하다 — 되돌리지 않고 끝나는 것이 문제다
            raise _invalid("Dockerfile must not end as root (02 Security)", line=user[0])
    _check_sources(instructions)


def with_requirements(dockerfile: str) -> str:
    """Append the skillset requirements install step to a Dockerfile (#436).

    스킬셋 requirements 설치 단계를 마지막 스테이지 끝에 붙입니다. 붙인 결과를 `check_dockerfile` 과
    같은 지시문 파서로 다시 읽어 끝의 지시문들이 설치 단계 그대로인지 봅니다 — 열린 이어 쓰기
    (뒤에 주석 · 빈 줄만 있어도) 는 설치 단계를 앞 지시문의 인자로 흡수하므로 거절합니다.

    Raises:
        AaestroError: VALIDATION/``VAL_002`` if the install step would not parse as its own
            instructions.
    """
    result = dockerfile.rstrip("\n") + "\n" + _INSTALL_REQUIREMENTS
    block = [(keyword, rest) for _, keyword, rest in _instructions(_INSTALL_REQUIREMENTS)]
    tail = [(keyword, rest) for _, keyword, rest in _instructions(result)[-len(block) :]]
    if tail != block:
        raise _invalid("Dockerfile must not end with an open line continuation")
    return result


def _from_parts(rest: str) -> tuple[str, str]:
    """`FROM [--flag] image [AS name]` 의 (이미지, 소문자 별칭)."""
    tokens = [t for t in _tokens(rest) if not _FLAG.match(t)]
    alias = tokens[2].lower() if len(tokens) >= 3 and tokens[1].lower() == "as" else ""
    return (tokens[0] if tokens else ""), alias


def _is_root(spec: str) -> bool:
    """`user[:group]` 의 user 쪽이 root 인가 — group 만 0 인 `agent:0` 은 root 가 아니다."""
    user = spec.split(":")[0]
    return user.lower() == "root" or (user.isdigit() and int(user) == 0)


def _check_sources(instructions: list[tuple[int, str, str]]) -> None:
    """`COPY`/`ADD` 의 소스가 컨텍스트 안의 로컬 경로인지.

    컨텍스트 밖 경로는 Docker 자신도 막지만 **빌드 도중에** 막는다 — 이미지가 절반
    만들어진 뒤 실패하고, 운영자는 로그를 읽어야 안다. 여기서 잡으면 저장 시점의
    finding 이 된다.

    원격 `ADD` 는 Docker 가 막지 않는다: 빌드가 임의의 URL 을 당겨 이미지에 넣는다.
    02 는 이미지를 배포 파이프라인이 굽고 버전을 고정하라고 규정하므로, 굽는 도중의
    임의 다운로드는 그 계약 밖이다.
    """
    names: list[str] = []  # 선언된 스테이지 별칭 — 인덱스는 이 목록의 위치와 같다
    for line, directive, rest in instructions:
        if directive == "FROM":
            names.append(_from_parts(rest)[1])
            continue
        if directive not in ("COPY", "ADD"):
            continue
        tokens = _tokens(rest)
        source_stage: str | None = None
        while tokens and _FLAG.match(tokens[0]):
            if tokens[0].lower().startswith("--from="):
                source_stage = tokens[0][len("--from=") :].lower()
            tokens.pop(0)
        if source_stage is not None:
            # --from 은 이미지 참조도 받는다 — 앞 스테이지가 아니면 굽는 시점에 외부 이미지를 당긴다
            earlier = names[:-1]  # 마지막은 지금 스테이지
            if directive == "ADD":
                raise _invalid("ADD does not support --from", line=line)
            is_index = source_stage.isascii() and source_stage.isdigit()
            if (
                source_stage
                and not _QUOTING.intersection(source_stage)
                and (source_stage in earlier or (is_index and int(source_stage) < len(earlier)))
            ):
                continue  # 다른 스테이지의 파일 — 컨텍스트 경로가 아니다
            raise _invalid(f"{directive} --from must name an earlier stage", line=line)
        parsed = None
        if tokens and tokens[0].startswith("["):
            try:
                parsed = json.loads(" ".join(tokens))
            except ValueError:
                parsed = (
                    None  # Docker 도 JSON 이 아니면 셸 형식으로 읽는다 — 아래 허용 목록이 거른다
                )
        if isinstance(parsed, list):
            tokens = [str(t) for t in parsed]
        # 마지막 토큰은 목적지다 — 소스만 본다
        for source in tokens[:-1]:
            # 허용 목록: 컨텍스트 안의 상대 경로 문자만. URL · git · ssh (`:` `@`) 와 셸 단어 처리 ·
            # 치환 (따옴표 · `\` · `$`) 으로 해석이 갈리는 표기는 여기서 걸린다
            if not _SAFE_SOURCE.fullmatch(source):
                raise _invalid(f"{directive} source must be a plain relative path", line=line)
            normal = posixpath.normpath(source)
            if normal.startswith("/") or normal == ".." or normal.startswith("../"):
                raise _invalid(f"{directive} source must stay inside the build context", line=line)


@dataclass
class InMemoryBuildStore:
    """테스트/단일 프로세스용."""

    _records: dict[tuple[str, str], BuildRecord] = field(default_factory=dict)
    _leases: dict[tuple[str, str], tuple[str, float]] = field(default_factory=dict)

    def upsert(self, record: BuildRecord) -> None:
        self._records[record.agent, record.version] = record

    def claim(self, record: BuildRecord, owner: str, lease_until: float, *, now: float) -> bool:
        key = (record.agent, record.version)
        if key in self._leases and self._leases[key][1] > now:
            return False
        self._records[key] = record
        self._leases[key] = (owner, lease_until)
        return True

    def renew(self, agent: str, version: str, owner: str, lease_until: float) -> bool:
        if self._leases.get((agent, version), ("", 0.0))[0] != owner:
            return False
        self._leases[agent, version] = (owner, lease_until)
        return True

    def finish(self, record: BuildRecord, owner: str) -> bool:
        if self._leases.get((record.agent, record.version), ("", 0.0))[0] != owner:
            return False
        self.upsert(record)
        return True

    def release(self, agent: str, version: str, owner: str) -> None:
        self.renew(agent, version, owner, 0.0)

    def get(self, agent: str, version: str) -> BuildRecord | None:
        return self._records.get((agent, version))

    def list(self) -> Sequence[BuildRecord]:
        return sorted(self._records.values(), key=lambda r: (r.agent, r.version))


_SCHEMA = """
CREATE TABLE IF NOT EXISTS builds (
    agent      TEXT NOT NULL,
    version    TEXT NOT NULL,
    status     TEXT NOT NULL,
    image      TEXT NOT NULL,
    log        TEXT NOT NULL DEFAULT '',
    error      TEXT,
    updated_at TEXT NOT NULL,
    owner       TEXT NOT NULL DEFAULT '',
    lease_until REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (agent, version)
);
"""

_ADDED_COLUMNS = {
    # 임대가 없던 시절의 행은 소유자 없음 · 만료된 임대 — 곧바로 점유할 수 있다 (#850)
    "owner": "TEXT NOT NULL DEFAULT ''",
    "lease_until": "REAL NOT NULL DEFAULT 0",
}
"""첫 스키마 이후 더해진 컬럼 — `_migrate_builds` 가 옛 DB 에 채운다 (runstore 와 같은 방식)."""

_RECORD_COLUMNS = "agent, version, status, image, log, error, updated_at"


def _migrate_builds(conn: sqlite3.Connection) -> None:
    """있는 DB 에 빠진 컬럼을 더한다 — `CREATE TABLE IF NOT EXISTS` 는 그러지 않는다."""
    for name, declaration in _ADDED_COLUMNS.items():
        if name in _build_columns(conn):
            continue
        try:
            conn.execute(f"ALTER TABLE builds ADD COLUMN {name} {declaration}")
        except sqlite3.OperationalError:
            # 같은 옛 DB 를 연 다른 프로세스가 먼저 더했으면 성공이다 — 아니면 진짜 실패
            if name not in _build_columns(conn):
                raise


def _build_columns(conn: sqlite3.Connection) -> set[str]:
    return {row["name"] for row in conn.execute("PRAGMA table_info(builds)")}


def _build_store_error(message: str, err: sqlite3.Error, path: str | Path) -> AaestroError:
    return AaestroError(
        category=ErrorCategory.STORAGE,
        code=ErrorCode.STOR_003,
        message=message,
        retryable=sqlite_transient(err),
        details={"path": str(path)},
    )


@dataclass
class SqliteBuildStore:
    """material_store 와 같은 배치 — 파일 하나, 프로세스 재시작을 넘긴다."""

    path: str | Path
    _conn: sqlite3.Connection | None = field(default=None, init=False, repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)

    def _connect(self) -> sqlite3.Connection:
        if self._conn is None:
            conn: sqlite3.Connection | None = None
            try:
                conn = sqlite3.connect(
                    str(self.path), isolation_level=None, check_same_thread=False
                )
                conn.row_factory = sqlite3.Row
                conn.execute(_SCHEMA)
                _migrate_builds(conn)
                self._conn = conn
            except sqlite3.Error as err:
                # 반쯤 초기화된 연결을 남기면 재시도가 스키마 없는 연결을 받는다
                if conn is not None:
                    with contextlib.suppress(sqlite3.Error):
                        conn.close()
                raise _build_store_error("build store could not be opened", err, self.path) from err
        return self._conn

    @contextlib.contextmanager
    def _guard(self, message: str) -> Iterator[None]:
        """sqlite 실패를 STOR_003 으로 바꾼다 — 잠금류만 retryable."""
        try:
            yield
        except sqlite3.Error as err:
            raise _build_store_error(message, err, self.path) from err

    def upsert(self, record: BuildRecord) -> None:
        with self._guard("build record could not be stored"), self._lock:
            self._connect().execute(
                f"INSERT INTO builds ({_RECORD_COLUMNS}) VALUES (?,?,?,?,?,?,?) "  # noqa: S608 — 상수
                "ON CONFLICT(agent, version) DO UPDATE SET "
                "status=excluded.status, image=excluded.image, log=excluded.log, "
                "error=excluded.error, updated_at=excluded.updated_at",
                _values(record),
            )

    def claim(self, record: BuildRecord, owner: str, lease_until: float, *, now: float) -> bool:
        """조건과 쓰기가 한 문장이라 프로세스 사이에도 원자적이다."""
        with self._guard("build could not be claimed"), self._lock:
            cursor = self._connect().execute(
                f"INSERT INTO builds ({_RECORD_COLUMNS}, owner, lease_until) "  # noqa: S608 — 상수
                "VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT(agent, version) DO UPDATE SET "
                "status=excluded.status, image=excluded.image, log=excluded.log, "
                "error=excluded.error, updated_at=excluded.updated_at, "
                "owner=excluded.owner, lease_until=excluded.lease_until "
                "WHERE builds.lease_until <= ?",
                (*_values(record), owner, lease_until, now),
            )
        return cursor.rowcount > 0

    def renew(self, agent: str, version: str, owner: str, lease_until: float) -> bool:
        with self._guard("build lease could not be renewed"), self._lock:
            cursor = self._connect().execute(
                "UPDATE builds SET lease_until = ? WHERE agent = ? AND version = ? AND owner = ?",
                (lease_until, agent, version, owner),
            )
        return cursor.rowcount > 0

    def finish(self, record: BuildRecord, owner: str) -> bool:
        with self._guard("build record could not be stored"), self._lock:
            cursor = self._connect().execute(
                "UPDATE builds SET status = ?, image = ?, log = ?, error = ?, updated_at = ? "
                "WHERE agent = ? AND version = ? AND owner = ?",
                (*_values(record)[2:], record.agent, record.version, owner),
            )
        return cursor.rowcount > 0

    def release(self, agent: str, version: str, owner: str) -> None:
        self.renew(agent, version, owner, 0.0)

    def get(self, agent: str, version: str) -> BuildRecord | None:
        with self._guard("build record could not be read"), self._lock:
            row = (
                self._connect()
                .execute("SELECT * FROM builds WHERE agent = ? AND version = ?", (agent, version))
                .fetchone()
            )
        return _row(row) if row else None

    def list(self) -> Sequence[BuildRecord]:
        with self._guard("build records could not be listed"), self._lock:
            rows = (
                self._connect().execute("SELECT * FROM builds ORDER BY agent, version").fetchall()
            )
        return [_row(row) for row in rows]


def _values(record: BuildRecord) -> tuple[str | None, ...]:
    """``_RECORD_COLUMNS`` 순서의 값."""
    return (
        record.agent,
        record.version,
        record.status,
        record.image,
        record.log,
        record.error,
        record.updated_at or _now(),
    )


def _row(row: sqlite3.Row) -> BuildRecord:
    return BuildRecord(
        agent=row["agent"],
        version=row["version"],
        status=row["status"],
        image=row["image"],
        log=row["log"],
        error=row["error"],
        updated_at=row["updated_at"],
    )


@dataclass
class ImageBuilder:
    """Assembles a build context from the store and bakes it.

    조립 → 빌드 → **임시 디렉토리 삭제**. 작업 트리에 재료를 남기지 않는 것이 이 단계의
    존재 이유다 (#263).

    Attributes:
        catalog: 선언(매니페스트)과 모듈 루트의 출처.
        materials: 커스텀 재료 (`src/`, `Dockerfile`).
        builds: 빌드 결과 기록 — 배포가 이것을 본다 (#266).
        client: Docker. `DockerEngine` 과 같은 프로토콜을 쓴다.
        workspace: 임시 디렉토리를 만들 자리. None 이면 시스템 기본.
    """

    catalog: Catalog
    materials: Any
    builds: BuildStore
    client: DockerClient
    workspace: Path | None = None
    running: dict[tuple[str, str], asyncio.Task[BuildRecord]] = field(default_factory=dict)
    """진행 중인 빌드 — 소유자를 명시한다 (07 Async 5). 같은 (에이전트, 버전) 을 두 번
    굽게 두면 두 빌드가 같은 태그를 쓰고 기록이 늦게 끝난 쪽으로 뒤집힌다."""
    settling: dict[tuple[str, str], set[asyncio.Future[Any]]] = field(default_factory=dict)
    """빌드가 실행기에 낸 일 (조립 · 굽기 · 기록 쓰기 · 정리) 중 아직 끝나지 않은 것. 빌드 태스크가
    취소로 먼저 끝나도 이것이 빌 때까지 같은 버전의 점유가 남는다 — 아직 도는 docker build 옆에서
    같은 태그를 다시 굽거나 옛 결과 쓰기가 새 빌드의 BUILDING 을 덮지 않게 (#832)."""
    lease: BuildLease = field(default_factory=BuildLease)
    """빌드 기록 저장소의 점유 임대 — 저장소를 같이 쓰는 다른 프로세스의 같은 버전 빌드를 막는다
    (#850). ``running`` · ``settling`` 은 같은 프로세스 안의 빠른 거절일 뿐이다."""
    holders: dict[tuple[str, str], asyncio.Task[None]] = field(default_factory=dict)
    """점유를 쥐고 미루는 태스크 — 소유자를 명시한다 (07 Async 5). ``running`` 과 ``settling`` 이
    모두 끝나면 임대를 놓고 끝난다."""

    def needs_build(self, agent: str, version: str) -> bool:
        """재료가 있는 에이전트만 굽는다.

        declarative agent 는 base 이미지 + 선언 마운트로 돈다 (#243) — 프롬프트셋 하나
        바꿀 때마다 이미지를 굽게 만들면 모듈 시스템의 이점이 사라진다.
        """
        found = self.materials.get(agent, version)
        return bool(found and found.files)

    def record_of(self, agent: str, version: str) -> BuildRecord | None:
        return self.builds.get(agent, version)

    async def start(self, agent: str) -> BuildRecord:
        """Begin a build and return immediately.

        빌드는 분 단위가 될 수 있다 — HTTP 요청을 붙잡고 있어 봐야 누구에게도 도움이
        되지 않는다. 상태는 `record_of` 로 본다 (배포 제출과 같은 방식, #244).

        검증(선언·재료·Dockerfile 규약)은 **돌려주기 전에** 한다: 실패를 기록으로만
        남기면 호출자가 요청이 접수된 줄 안다.

        Raises:
            AaestroError: NOT_FOUND/``NF_001`` 선언되지 않은 에이전트,
                VALIDATION/``VAL_002`` 재료가 없거나 Dockerfile 이 규약을 어김,
                RUNTIME/``RT_011`` 같은 버전의 빌드가 이미 진행 중.
        """
        manifest = self.catalog.agent(agent)
        version = manifest.metadata.version
        key = (agent, version)
        if (key in self.running and not self.running[key].done()) or self.settling.get(key):
            raise _already_running(agent, version)
        found, dockerfile = self._materials_for(agent, version)
        check_dockerfile(dockerfile)
        await self._await_previous(key)

        record = BuildRecord(
            agent=agent,
            version=version,
            status=BuildStatus.BUILDING,
            image=image_tag(agent, version),
            updated_at=_now(),
        )
        # 빌드마다 소유자가 다르다 — 같은 빌더의 앞선 빌드가 이 빌드의 기록을 덮지 못한다
        owner = f"{self.lease.owner}-{uuid.uuid4().hex}"
        now = self.lease.clock()
        lease_until = now + self.lease.duration_s
        if not self.builds.claim(record, owner, lease_until, now=now):
            raise _already_running(agent, version)

        async def run() -> BuildRecord:
            try:
                return await self._bake(agent, version, found, dockerfile, owner)
            finally:
                self.running.pop(key, None)
                if not self.settling.get(key):
                    self.settling.pop(key, None)

        def canceled_before_start(done: asyncio.Task[BuildRecord]) -> None:
            # 첫 실행 전에 취소된 코루틴은 본문 (`_bake` 의 취소 기록 · `run` 의 정리) 을 돌지
            # 않는다 — building 으로 남지 않게 여기서 FAILED 를 쓰고, 쓰기가 끝날 때까지
            # 점유를 쥔다 (#832)
            # 콜백 전에 새 `start()` 가 들어왔으면 기록은 그 빌드의 것이다 —
            # 덮지 않는다 (`running` 이 다른 태스크). 본문이 돈 태스크는 finally 가 이미 비웠다
            if not done.cancelled() or self.running.get(key) is not done:
                return
            del self.running[key]
            bound = log.bind(agent=agent, agent_version=version, image=record.image)
            write = _submit(
                self.settling.setdefault(key, set()),
                self.builds.finish,
                _failed(agent, version, record.image, "build canceled"),
                owner,
            )
            write.add_done_callback(
                functools.partial(_report_failure, bound, _RECORD_WRITE_FAILED, ErrorCode.STOR_003)
            )
            bound.warning("agent image build canceled")

        task = asyncio.create_task(run(), name=f"build-{agent}-{version}")
        task.add_done_callback(canceled_before_start)
        self.running[key] = task
        self.holders[key] = asyncio.create_task(
            self._hold(key, owner, lease_until), name=f"build-lease-{agent}-{version}"
        )
        return record

    def _occupying(self, key: tuple[str, str]) -> set[asyncio.Future[Any]]:
        """이 버전의 점유를 쥔 것 — 빌드 태스크와 실행기에 낸 일. 비면 점유를 놓는다."""
        busy: set[asyncio.Future[Any]] = set(self.settling.get(key, ()))
        if (task := self.running.get(key)) is not None and not task.done():
            busy.add(task)
        return busy

    async def _await_previous(self, key: tuple[str, str]) -> None:
        """Wait for the previous build of ``key`` to let go before claiming (#850).

        앞선 빌드의 점유 태스크와 남은 기록 쓰기 (취소 콜백이 늦게 내는 FAILED 쓰기 포함) 가 끝날
        때까지 기다린다 — 그것들은 곧 끝나고, 먼저 잡으면 늦은 쓰기가 새 기록 옆에서 돈다. 새 빌드가
        이미 돌고 있으면 (같은 프로세스의 겹친 `start`) 기다리지 않고 `RT_011` 이다 — 굽기는 분
        단위라 요청을 붙잡지 않는다. 기다리기만 한다 (`wait` 는 취소를 그 태스크로 넘기지 않는다).
        """
        while True:
            if (task := self.running.get(key)) is not None and not task.done():
                agent, version = key
                raise _already_running(agent, version)
            waiting = self._occupying(key)
            if (previous := self.holders.get(key)) is not None:
                waiting.add(previous)
            if not waiting:
                return
            await asyncio.wait(waiting)

    async def _hold(self, key: tuple[str, str], owner: str, lease_until: float) -> None:
        """Keep the build lease while the version is occupied, then release it (#850).

        ``margin_s`` 마다 미룬다. 저장소가 소유자가 아니라고 답하거나 갱신하지 못한 채 만료
        ``margin_s`` 전에 닿으면 ERROR 를 남기고 멈춘다 — docker build 는 취소할 수 없으니 굽기는
        그대로 두고, 결과 기록은 `finish` 가 막는다. 점유가 끝나면 곧바로 놓는다.
        """
        agent, version = key
        bound = log.bind(agent=agent, agent_version=version, image=image_tag(agent, version))
        lease = self.lease
        # 임대 호출 전용 스레드 — 이 태스크가 소유한다. 기본 실행기는 굽기가 다 차지할 수 있어
        # 거기서 기다리면 갱신이 밀려 임대가 끝난다 (#850). 놓을 때 기다리지 않는다
        lease_thread = ThreadPoolExecutor(max_workers=1, thread_name_prefix="build-lease")
        try:
            while busy := self._occupying(key):
                stop_at = lease_until - lease.margin_s
                now = lease.clock()
                if now >= stop_at:
                    bound.error("agent image build lease lost")
                    return
                nap = asyncio.ensure_future(lease.sleep(min(lease.margin_s, stop_at - now)))
                try:
                    done, _ = await asyncio.wait({*busy, nap}, return_when=asyncio.FIRST_COMPLETED)
                finally:
                    nap.cancel()
                if nap not in done or not self._occupying(key):
                    continue
                started = lease.clock()
                try:
                    # sqlite 잠금 대기가 루프를 막지 않게 스레드에서 (07 Async 2) — 취소돼도 그
                    # 호출은 끝까지 돌아 임대를 미룬다. 미룬 임대는 만료로 풀린다
                    renewed = await _in_thread(
                        lease_thread,
                        self.builds.renew,
                        agent,
                        version,
                        owner,
                        started + lease.duration_s,
                    )
                except AaestroError as err:
                    # 일시 장애일 수 있다 — 정지 시각 전까지는 다음 주기에 다시 미룬다
                    bound.warning("agent image build lease renewal failed", error_code=err.code)
                    continue
                except Exception as err:  # noqa: BLE001 — 태스크 예외로만 남지 않게 로그로 드러낸다
                    # 굽기가 도는 중일 수 있다 — 놓지 않고 다음 주기에 다시 미룬다
                    bound.error(
                        "agent image build lease renewal failed unexpectedly",
                        error_code=ErrorCode.INTERNAL_001,
                        exc_info=err,
                    )
                    continue
                if not renewed:
                    bound.error("agent image build lease lost")
                    return
                lease_until = started + lease.duration_s
            try:
                await _in_thread(lease_thread, self.builds.release, agent, version, owner)
            except AaestroError as err:
                # 놓지 못해도 임대가 끝나면 다른 쪽이 가져간다 — 그때까지 같은 버전은 RT_011 이다
                bound.warning("agent image build lease release failed", error_code=err.code)
            except Exception as err:  # noqa: BLE001 — 태스크 예외로만 남지 않게 로그로 드러낸다
                bound.error(
                    "agent image build lease release failed unexpectedly",
                    error_code=ErrorCode.INTERNAL_001,
                    exc_info=err,
                )
        except Exception as err:  # noqa: BLE001 — 주입된 시계 · sleep 등 예상 밖 오류도 로그로 남긴다
            # 굽기가 도는 중일 수 있어 놓지 않는다 — 임대는 만료로 풀린다
            bound.error(
                "agent image build lease holder failed unexpectedly",
                error_code=ErrorCode.INTERNAL_001,
                exc_info=err,
            )
        finally:
            # 취소로 끊겼어도 도는 호출은 끝까지 돌고 그 뒤 스레드가 정리된다
            lease_thread.shutdown(wait=False)
            if self.holders.get(key) is asyncio.current_task():
                del self.holders[key]

    async def build(self, agent: str) -> BuildRecord:
        """Build and wait — the same path `start` drives, for callers that want the result.

        테스트와 CLI 처럼 결과가 필요한 호출자를 위한 것이다. HTTP 표면은 `start` 를 쓴다.
        """
        started = await self.start(agent)
        task = self.running.get((started.agent, started.version))
        return await task if task is not None else started

    async def _bake(
        self, agent: str, version: str, found: Materials, dockerfile: str, owner: str
    ) -> BuildRecord:
        """조립 → 굽기 → 임시 디렉토리 삭제. 실패도 기록으로 남는다."""
        tag = image_tag(agent, version)
        bound = log.bind(agent=agent, agent_version=version, image=tag)
        pending = self.settling.setdefault((agent, version), set())
        # 컨텍스트 생성도 첫 스레드 호출 안에서 — 생성 대기 중 취소돼도 정리는 핸드오프가 맡는다
        handoff = _ContextHandoff(lambda: self._new_context(agent))
        # 기록을 먼저 스레드에 제출하고 정리는 뒤에 — 정리 대기 중 취소가 기록을 건너뛰지 않게
        try:
            try:
                # 조립 · 굽기는 루프를 막지 않게 스레드에서 — 둘 다 컨텍스트를 쓴다 (#797).
                # 취소는 대기만 끊는다 — 스레드가 끝날 때까지 `pending` 이 그 버전의 점유를 쥔다
                # 취소된 뒤 스레드에서 늦게 실패하면 `_settle` 이 원인을 로그로 남긴다
                await _settle(
                    pending,
                    bound,
                    _BUILD_FAILED,
                    ErrorCode.RT_004,
                    handoff.run,
                    lambda context: self._assemble(context, agent, found, dockerfile),
                )
                built = await _settle(
                    pending,
                    bound,
                    _BUILD_FAILED,
                    ErrorCode.RT_004,
                    handoff.run,
                    lambda context: self.client.build(str(context), tag),
                )
            except asyncio.CancelledError:
                # building 으로 남으면 폴링이 끝나지 않고 배포 게이트는 사유 없이 거절한다 (#832).
                # 아직 도는 굽기 · 늦게 끝날 기록 쓰기는 `settling` 이 같은 버전의 새 빌드를 막고,
                # 그동안 저장소의 임대가 다른 프로세스의 빌드를 막는다 (#850)
                await self._finish(
                    pending, bound, _failed(agent, version, tag, "build canceled"), owner
                )
                bound.warning("agent image build canceled")
                raise
            except Exception as err:  # noqa: BLE001 — 실패도 기록으로 남는다 (05 Fail Gracefully)
                record = _failed(agent, version, tag, str(err), log=getattr(err, "log", ""))
                await self._finish(pending, bound, record, owner)
                bound.error(_BUILD_FAILED, error_code=ErrorCode.RT_004, exc_info=err)
                return record

            record = BuildRecord(
                agent=agent,
                version=version,
                status=BuildStatus.BUILT,
                image=tag,
                log=built,
                updated_at=_now(),
            )
            await self._finish(pending, bound, record, owner)
            bound.info("agent image built")
            return record
        finally:
            # 조립한 것은 남기지 않는다 — 작업 트리에 재료가 남지 않는 것이 이 설계의 요점이다.
            # 취소된 대기는 스레드를 멈추지 못한다 — 아직 돌고 있으면 지우기를 스레드에 넘긴다
            leftover = handoff.release()
            if leftover is not None:
                await _settle(
                    pending,
                    bound,
                    "agent image build context removal failed",
                    ErrorCode.RT_004,
                    shutil.rmtree,
                    leftover,
                    ignore_errors=True,
                )

    async def _finish(
        self,
        pending: set[asyncio.Future[Any]],
        bound: FilteringBoundLogger,
        record: BuildRecord,
        owner: str,
    ) -> None:
        """결과 기록 — 점유를 잃었으면 남의 기록을 덮지 않고 WARN 만 남긴다 (#850)."""
        written = await _settle(
            pending,
            bound,
            _RECORD_WRITE_FAILED,
            ErrorCode.STOR_003,
            self.builds.finish,
            record,
            owner,
        )
        if not written:
            bound.warning("agent image build record skipped, lease lost", status=record.status)

    def _new_context(self, agent: str) -> Path:
        """빈 빌드 컨텍스트 — 스레드에서 부른다."""
        if self.workspace is not None:
            # mkdtemp 는 부모를 만들지 않는다 — 자기 작업 공간은 빌더가 챙긴다
            self.workspace.mkdir(parents=True, exist_ok=True)
        return Path(tempfile.mkdtemp(prefix=f"aaestro-build-{agent}-", dir=self.workspace))

    def _materials_for(self, agent: str, version: str) -> tuple[Materials, str]:
        """재료와 쓸 Dockerfile — 재료가 없으면 굽지 않는다."""
        found = self.materials.get(agent, version)
        if not found or not found.files:
            raise _invalid(
                "agent has no build materials — declarative agents run on the base image",
                agent=agent,
                version=version,
            )
        return found, found.dockerfile or SKELETON_DOCKERFILE

    def _assemble(self, context: Path, agent: str, materials: Materials, dockerfile: str) -> None:
        """스토어의 재료와 카탈로그의 선언을 컨텍스트에 모은다 (#263 레이아웃)."""
        # 원본 바이트 그대로 — 다시 직렬화하면 flow 스타일 선언이 몇 배로 부푼다 (#795).
        # 카탈로그 검증 뒤 파일이 바뀔 수 있으므로 **쓰는 바이트를 다시 검증한다** (#797).
        # 선언 파일의 주석까지 그대로 구워진다 — 비밀값은 선언에 적지 않는다 (02 Security).
        # 경로는 카탈로그가 루트 안으로 해석한 정규 경로다.
        raw = _read_declaration(self.catalog.agent_path(agent), agent)
        if not _declares(raw, agent, materials.version):
            raise _invalid("agent declaration changed after validation", agent=agent)
        (context / MANIFEST_NAME).write_bytes(raw)
        manifest = AgentManifest.model_validate(load_yaml_bytes(raw))
        requirements = self._requirements(manifest, agent)
        if requirements:
            (context / REQUIREMENTS_NAME).write_text(
                "".join(f"{line}\n" for line in requirements), encoding="utf-8"
            )
            dockerfile = with_requirements(dockerfile)
        (context / DOCKERFILE).write_text(dockerfile, encoding="utf-8")
        source = context / SOURCE_ROOT
        source.mkdir(exist_ok=True)
        for relative, content in materials.files.items():
            if relative == DOCKERFILE:
                continue
            target = context / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        self._copy_modules(context, manifest)

    def _requirements(self, manifest: AgentManifest, agent: str) -> list[str]:
        """선언한 스킬셋들의 requirements 줄 — 선언하지 않은 스킬셋의 것은 넣지 않는다 (#436).

        배포 검증과 같은 판정 (읽기 · 문법 · 고정 충돌) 을 굽기 직전에 다시 한다 — 검증 뒤 모듈
        파일이 바뀌어도 검증하지 않은 줄이 설치되지 않게. 같은 줄은 한 번만 남긴다.
        """
        registry = ModuleRegistry(self.catalog.roots)
        found = {
            ref: read_requirements(registry.resolve(ref), ref)
            for ref in (s.ref for s in manifest.spec.skillsets)
        }
        check_requirement_pins(agent, found)
        return list(dict.fromkeys(r.line for lines in found.values() for r in lines))

    def _copy_modules(self, context: Path, manifest: AgentManifest) -> None:
        """선언한 모듈 ref 의 버전 디렉토리만 컨텍스트로 — 선언 밖 모듈은 싣지 않는다 (#435)."""
        # 복사는 링크를 따라가므로 밖으로 나가는 링크는 호스트 파일을 이미지에 싣는다 (#994) —
        # 전부 검사한 뒤에 복사한다
        modules = context / MODULES_NAME
        for found in declared_modules(manifest, self.catalog.roots):
            target = modules / found.ref.type / found.ref.name / found.ref.version
            shutil.copytree(found.root, target, dirs_exist_ok=True)


def declared_modules(manifest: AgentManifest, roots: RegistryRoots) -> list[ModulePath]:
    """manifest 가 선언한 모듈 ref 의 버전 디렉토리 — 링크 검사를 지난 것만 (#435).

    컨테이너 마운트와 빌드 컨텍스트가 같은 목록을 쓴다. 검사의 루트는 버전 디렉토리다 —
    레지스트리 Containment 와 같아서, 같은 종류 루트 안이라도 버전 디렉토리 밖을 가리키는
    링크는 거절한다. 전부 검사한 뒤에 돌려준다 (마운트 · 복사 전에).
    """
    spec = manifest.spec
    refs = [spec.promptset.ref, *(s.ref for s in spec.skillsets)]
    refs += [p.ref for p in spec.skillpacks]
    refs += [m.ref for m in spec.memory.spaces]
    if spec.decision is not None:
        refs += [d.ref for d in spec.decision.sets]
    registry = ModuleRegistry(roots)
    found = []
    # 같은 memoryset 을 여러 별칭으로 붙이면 ref 가 겹친다 — 마운트 지점은 하나다
    for ref in dict.fromkeys(refs):
        parsed = registry.parse(ref)
        root = roots.for_type(parsed.type)
        version = root / parsed.name / parsed.version
        # 종류 루트 밖으로 해석되는 버전 디렉토리는 훑지 않는다 — resolve 가 MOD_001 로 거절한다.
        # 링크 검사는 resolve 의 것보다 먼저 — 이쪽 에러는 링크 이름의 줄 구분자까지 거른다
        if version.is_dir() and inside(root, version) is not None:
            _check_root_links(version, parsed.type, ref)
        found.append(registry.resolve(ref))
    return found


def _reject_hard_links(root: Path) -> None:
    """루트 아래 여러 번 링크된 일반 파일과 특수 파일을 거절한다 (Skillpack Rules 4)."""
    for directory, _, filenames in os.walk(root, onerror=_raise):
        for name in filenames:
            path = Path(directory) / name
            info = path.lstat()
            # 파일 이름은 신뢰하지 않는 입력이라 싣지 않는다 (Skillpack Rules 7)
            if stat.S_ISREG(info.st_mode) and info.st_nlink > 1:
                raise SkillViolation("files", "hard-linked file is not allowed")
            if not (stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode)):
                raise SkillViolation("files", "special file is not allowed")


def _raise(err: OSError) -> None:
    raise err


def _check_root_links(root: Path, module_type: str, ref: str) -> None:
    """버전 디렉토리의 링크가 그 밖에 닿으면 ``MOD_003`` — 레지스트리 Containment 와 같은 규칙."""
    try:
        check_links(root, scope="module")
        if module_type == "skillpacks":
            # copytree 는 하드링크를 새 파일로 복사한다 — 호스트 파일 내용이 이미지에 실린다
            _reject_hard_links(root)
    except SkillViolation as violation:
        # safe_label 은 범주 C* 만 바꾼다 — 줄 구분자 (U+2028 등) 가 남아 한 번 더 거른다
        problem = printable_label(violation.problem)
        raise AaestroError(
            category=ErrorCategory.MODULE,
            code=ErrorCode.MOD_003,
            message=f"invalid module file in {ref}: {problem}",
            details={
                "module_ref": ref,
                "module_type": module_type,
                "errors": [{"field": printable_label(violation.field), "problem": problem}],
            },
        ) from None
    except OSError:
        # OSError 문자열은 경로를 싣는다 — 모듈 안의 파일 이름은 신뢰하지 않는 입력이다
        raise_detached(
            AaestroError(
                category=ErrorCategory.MODULE,
                code=ErrorCode.MOD_003,
                message=f"module directory cannot be read: {ref}",
                details={"module_ref": ref, "module_type": module_type},
            )
        )


class _ContextHandoff:
    """Decide who removes a build context — the coroutine or the thread still writing to it.

    취소는 asyncio 대기만 끊고 스레드는 계속 쓴다 — 루프 종료가 대기 태스크를 직접 취소하거나
    취소가 거듭 와도 같다 (#797). 그래서 정리 여부를 취소 가능한 태스크가 아니라 스레드 자신의
    상태로 정한다: 스레드가 돌고 있으면 스레드가 자기 끝에서 지우고, 아니면 코루틴이 지운다.
    기다리지 않으므로 반복 취소에도 남지 않는다.
    ``_lock`` 은 이 객체가 만들고 ``_running`` · ``_abandoned`` 를 보호한다.
    """

    def __init__(self, create: Callable[[], Path]) -> None:
        self._create = create
        self._context: Path | None = None
        self._lock = threading.Lock()
        self._running = False
        self._abandoned = False

    def run[T](self, work: Callable[[Path], T]) -> T:
        """Run ``work`` in the calling thread; remove the context afterwards if abandoned.

        첫 호출이 컨텍스트를 만든다 — 만드는 도중에 버려져도 지우기는 이 스레드가 맡는다.
        """
        with self._lock:
            if self._abandoned:
                # 버려진 뒤에 시작된 작업 — 컨텍스트는 코루틴이 이미 지웠거나 지운다
                raise RuntimeError("build context abandoned before work started")
            self._running = True
        try:
            if self._context is None:
                self._context = self._create()
            return work(self._context)
        finally:
            with self._lock:
                self._running = False
                abandoned = self._abandoned
            if abandoned and self._context is not None:
                shutil.rmtree(self._context, ignore_errors=True)

    def release(self) -> Path | None:
        """Give up the context — return it for removal now, or None if a worker will remove it.

        스레드가 돌고 있거나 컨텍스트가 아직 없으면 None — 호출자는 받은 경로만 지운다.
        """
        with self._lock:
            # 이 뒤에 끝나거나 시작하는 작업은 버려진 것으로 본다 — 지우기는 한쪽이 반드시 맡는다
            self._abandoned = True
            return None if self._running else self._context


def _submit[**P, T](
    pending: set[asyncio.Future[Any]],
    fn: Callable[P, T],
    *args: P.args,
    **kwargs: P.kwargs,
) -> asyncio.Future[T]:
    """Run ``fn`` in the default executor and hold ``pending`` until the thread finishes.

    실행기 future 는 스레드가 끝나야 끝난다 — 호출자가 shield 로 기다리면 취소돼도 점유가 남는다.
    ``to_thread`` 처럼 contextvars 를 복사해 스레드에서도 같은 로그 문맥을 본다.
    """
    call = functools.partial(contextvars.copy_context().run, fn, *args, **kwargs)
    future = asyncio.get_running_loop().run_in_executor(None, call)
    pending.add(future)

    def done(finished: asyncio.Future[Any]) -> None:
        pending.discard(finished)
        # 대기가 끊긴 뒤의 실패를 꺼내 둔다 — 남길 곳은 호출자가 정한다 (`_settle` 의 report)
        if not finished.cancelled():
            finished.exception()

    future.add_done_callback(done)
    return future


async def _in_thread[**P, T](
    executor: ThreadPoolExecutor, fn: Callable[P, T], *args: P.args, **kwargs: P.kwargs
) -> T:
    """``to_thread`` 와 같되 ``executor`` 에서 — contextvars 를 복사해 같은 로그 문맥을 본다."""
    call = functools.partial(contextvars.copy_context().run, fn, *args, **kwargs)
    return await asyncio.get_running_loop().run_in_executor(executor, call)


async def _settle[**P, T](
    pending: set[asyncio.Future[Any]],
    bound: FilteringBoundLogger,
    failure: str,
    code: ErrorCode,
    fn: Callable[P, T],
    *args: P.args,
    **kwargs: P.kwargs,
) -> T:
    """Run ``fn`` in the default executor and make sure it runs even if the caller is cancelled.

    취소가 실행기 큐에 있는 작업을 지우지 않게 — 기록 · 정리는 대기가 끊겨도 끝까지 돈다 (#832).
    루프 태스크가 아니라 실행기 future 라 ``asyncio.run`` 종료의 태스크 일괄 취소에도 들지 않는다.
    """
    future = _submit(pending, fn, *args, **kwargs)
    try:
        return await asyncio.shield(future)
    except asyncio.CancelledError:
        # 대기가 끊긴 뒤의 실패는 읽을 호출자가 없다 — 여기서 남긴다 (끊기지 않았으면 전파된다).
        # shortcut: 루프가 닫힌 뒤 (asyncio.run 의 실행기 종료 대기 300초 초과) 끝난 실패는 콜백이
        # 돌지 않아 남지 않는다, 기록 쓰기가 그만큼 걸리는 저장소를 쓰게 되면 스레드 안에서 로그한다
        future.add_done_callback(functools.partial(_report_failure, bound, failure, code))
        raise


def _report_failure(
    bound: FilteringBoundLogger, failure: str, code: ErrorCode, done: asyncio.Future[Any]
) -> None:
    """Log the failure of executor work nobody is waiting for any more."""
    if not done.cancelled() and (err := done.exception()) is not None:
        bound.error(failure, error_code=code, exc_info=err)


def _already_running(agent: str, version: str) -> AaestroError:
    return AaestroError(
        category=ErrorCategory.RUNTIME,
        code=ErrorCode.RT_011,
        message="an image build for this version is already running",
        agent=agent,
        details={"version": version, "image": image_tag(agent, version)},
    )


def _failed(agent: str, version: str, tag: str, error: str, *, log: str = "") -> BuildRecord:
    return BuildRecord(
        agent=agent,
        version=version,
        status=BuildStatus.FAILED,
        image=tag,
        log=log,
        error=error,
        updated_at=_now(),
    )


def _read_declaration(path: Path, agent: str) -> bytes:
    """선언 파일의 바이트 — 일반 파일만, 상한 + 1 바이트까지.

    ``O_NONBLOCK`` 으로 열어 FIFO 로 바뀐 경로가 쓰는 쪽을 기다리며 멈추지 않게 하고,
    ``O_NOFOLLOW`` 로 마지막 요소가 링크면 거절한다. 일반 파일이 아니면 읽지 않는다. 상한을 넘는
    바이트는 :func:`_declares` 가 거절한다.
    """
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as handle:
            if stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                return handle.read(MAX_YAML_BYTES + 1)
    except OSError as err:
        raise _invalid("agent declaration could not be read", agent=agent) from err
    raise _invalid("agent declaration is not a regular file", agent=agent)


def _declares(raw: bytes, agent: str, version: str) -> bool:
    """이 바이트가 빌드 중인 (에이전트, 버전) 의 유효한 선언인가.

    실패 사유는 싣지 않는다 — ``ValidationError`` 는 거절된 값을 싣는다. 판정만 돌려주고
    호출자가 ``except`` 밖에서 고정 문구로 던지므로 원인 체인도 남지 않는다.
    """
    try:
        manifest = AgentManifest.model_validate(load_yaml_bytes(raw))
    except (YamlReadError, ValidationError):
        return False
    return manifest.name == agent and manifest.metadata.version == version


__all__ = [
    "SKELETON_DOCKERFILE",
    "BuildLease",
    "BuildRecord",
    "BuildStatus",
    "BuildStore",
    "ImageBuilder",
    "InMemoryBuildStore",
    "SqliteBuildStore",
    "check_dockerfile",
    "image_tag",
    "with_requirements",
]
