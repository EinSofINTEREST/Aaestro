"""Where scoped secrets come from — the legacy process env, or per-scope directories.

secret 원천 (#892, #323). 해석 순서 (local > group > global) 와 allowlist · 그룹 목록 게이트는
여기가 아니라 해석기의 일이다 — 원천은 "이 스코프 · 주인에게 어떤 키가 있고 값이 무엇인가" 만
답한다.

``files`` 원천의 배치::

    <dir>/global/<KEY>
    <dir>/groups/<group>/<KEY>
    <dir>/agents/<agent>/<KEY>

어떤 예외 · 로그에도 값을 싣지 않는다 — 키 이름 · 스코프 · 주인 이름만 싣는다.
"""

from __future__ import annotations

import os
import re
import stat
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

import structlog

from aaestro.config import config_error
from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode, raise_detached
from aaestro.core.manifest import FRAMEWORK_ENV_PREFIX, NAME_PATTERN
from aaestro.modules.skilltree import SkillViolation, follow_link, safe_label
from aaestro.runtime.scope import SecretScope

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping

    from aaestro.config import SecretsConfig

log = structlog.get_logger(__name__)

KEY_PATTERN = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
"""env 이름 — 파일 이름이 되므로 ``/`` · ``..`` 가 들어갈 자리가 없다."""

MAX_SECRET_BYTES = 64 * 1024
"""값 하나의 상한 — 인증서 묶음 · 서비스 계정 JSON 은 들어가고, 잘못 가리킨 큰 파일은 걸린다.
env 로 주입되므로 커널의 env 한도 (문자열 하나 128 KiB) 보다 작아야 한다."""

GLOBAL_DIR = "global"
SCOPE_DIRS = {SecretScope.GROUP: "groups", SecretScope.LOCAL: "agents"}

# O_NOFOLLOW: 검사한 실제 경로가 그 사이 링크로 바뀌어도 따라가지 않는다. O_NONBLOCK: FIFO 로
# 바뀌어도 멈추지 않는다 (일반 파일에는 효과가 없다)
_FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
_WRITABLE_BY_OTHERS = stat.S_IWGRP | stat.S_IWOTH


class SecretSource(Protocol):
    """What one secret source holds, per scope and owner.

    ``owner`` 는 local 이면 에이전트 이름, group 이면 그룹 이름, global 이면 ``None`` 이다.
    """

    def keys(self, scope: SecretScope, owner: str | None) -> frozenset[str]:
        """Names present for this scope and owner — values are not read."""
        ...

    def value(
        self, scope: SecretScope, owner: str | None, key: str, *, index: int | None = None
    ) -> str:
        """The value of a present key.

        Args:
            index: Position of the key in ``env_allowlist`` — 실패는 키 이름 대신 이 위치를 싣는다
                (`secret_env` 의 미해석과 같은 규칙, #386 · #412).

        Raises:
            AaestroError: CONFIG/``CFG_002`` if the key is absent or its file breaks a rule.
        """
        ...

    def check(
        self, scope: SecretScope, owner: str | None, key: str, *, index: int | None = None
    ) -> None:
        """Check a present key's file rules without reading its value.

        배포 검증이 계획된 키에만 부른다 — 권한 · 소유자 · 링크는 검증이, 내용 (크기 · NUL ·
        UTF-8) 은 기동의 `value` 가 본다.

        Raises:
            AaestroError: CONFIG/``CFG_002`` as `value` would for the same file rule.
        """
        ...


HOST_DEPENDENT_KEYS = frozenset({"cause", "untrusted_owner"})
"""에러 ``details`` 의 표지 — 실행하는 호스트 · 사용자에 따라 갈리는 실패 (OS 읽기 실패 · 소유자
판정) 에만 붙는다. CLI 검증이 이것만 건너뛰고 경고한다 (링크 · 쓰기 권한 위반은 누가 해도 같다)."""


def _trusted_owner(uid: int) -> bool:
    # ssh StrictModes 와 같은 결 — 남이 가진 파일 · 디렉토리는 그 사람이 바꿔 끼운다
    return uid in (0, os.geteuid())


@dataclass(frozen=True)
class _Where:
    """The request a failure belongs to — what errors and logs may carry.

    키 이름은 싣지 않는다 — 비밀 값을 키 자리에 적는 실수가 있다 (#386). ``key`` 는 경로에서
    그 이름을 가리는 데만 쓴다.
    """

    scope: SecretScope
    owner: str | None
    index: int | None = None
    key: str | None = field(default=None, repr=False)

    def fields(self) -> dict[str, object]:
        out: dict[str, object] = {"scope": str(self.scope)}
        if self.owner is not None:
            out["agent" if self.scope is SecretScope.LOCAL else "group"] = self.owner
        if self.index is not None:
            out["index"] = self.index
        return out

    def error(self, message: str, **extra: object) -> AaestroError:
        return AaestroError(
            category=ErrorCategory.CONFIG,
            code=ErrorCode.CFG_002,
            message=message,
            details={**self.fields(), **extra},
        )


class EnvSecretSource:
    """The legacy source — the control plane's own process env.

    레거시 원천: local 은 비어 있고, group · global 은 ``AAESTRO_*`` 를 뺀 프로세스 env 다.
    지금 검증을 통과하는 배포 (그룹 · global 목록의 키) 의 값이 그대로 나온다 (#323 결정).
    """

    def __init__(self, environ: Mapping[str, str]) -> None:
        # 프레임워크 env 는 배선이 넣는다 — 두 겹째 차단 (첫 겹은 env_allowlist 스키마)
        self._env = {k: v for k, v in environ.items() if not k.startswith(FRAMEWORK_ENV_PREFIX)}

    def keys(self, scope: SecretScope, owner: str | None) -> frozenset[str]:
        if scope is SecretScope.LOCAL:
            return frozenset()
        return frozenset(self._env)

    def value(
        self, scope: SecretScope, owner: str | None, key: str, *, index: int | None = None
    ) -> str:
        if key not in self.keys(scope, owner):
            raise _Where(scope, owner, index).error("secret key is not in the source")
        return self._env[key]

    def check(
        self, scope: SecretScope, owner: str | None, key: str, *, index: int | None = None
    ) -> None:
        # env 원천에는 파일 규칙이 없다
        return


class FileSecretSource:
    """Per-scope directories with one file per key.

    키마다 파일 하나 — Docker/compose ``secrets:`` · k8s Secret 볼륨과 같은 모양이다. 해석할 때마다
    읽는다 (캐시 없음) — 회전은 파일 교체 + 재배포로 반영된다.

    링크는 원천 루트 안에 머무를 때만 따라간다 (``skilltree.follow_link`` — 상대 경로, 매 단계 루트
    안). k8s 의 ``KEY -> ..data/KEY``, ``..data -> ..2026_…`` 와 projected volume 의 최상위
    ``global -> ..data/global`` 이 이 규칙 안에 든다. 이름을 찾는 모든 디렉토리와 파일은 group ·
    other 가 쓸 수 없고 root 나 이 프로세스의 사용자가 가져야 한다.
    """

    def __init__(self, root: Path) -> None:
        # follow_link 는 ".." 를 글자로 처리하므로 기준은 실제 경로여야 한다
        self._root = Path(os.path.realpath(root))
        # other 읽기 경고는 경로마다 한 번 — 해석마다 남기면 배포마다 같은 줄이 쌓인다
        self._warned: set[Path] = set()

    def keys(self, scope: SecretScope, owner: str | None) -> frozenset[str]:
        where = _Where(scope, owner)
        with self._os_errors(where):
            directory = self._scope_dir(where)
            if directory is None:
                return frozenset()
            with os.scandir(directory) as entries:
                return frozenset(
                    entry.name
                    for entry in entries
                    if KEY_PATTERN.fullmatch(entry.name) and self._is_key(entry, where)
                )

    def value(
        self, scope: SecretScope, owner: str | None, key: str, *, index: int | None = None
    ) -> str:
        return self._lookup(_Where(scope, owner, index, key), self._read)

    def check(
        self, scope: SecretScope, owner: str | None, key: str, *, index: int | None = None
    ) -> None:
        # value() 와 같은 경로 찾기 · 링크 검사 뒤 stat 만 — 열지 않는다
        self._lookup(
            _Where(scope, owner, index, key),
            lambda path, where: self._check_file(os.lstat(path), path, where),
        )

    def _lookup[T](self, where: _Where, use: Callable[[Path, _Where], T]) -> T:
        """Find the key's real file under its scope and hand it to ``use``."""
        key = where.key or ""
        if not KEY_PATTERN.fullmatch(key):
            raise replace(where, key=None).error("secret key is not a valid env name")
        with self._os_errors(where):
            directory = self._scope_dir(where)
            if directory is None or not (directory / key).exists(follow_symlinks=False):
                raise where.error("secret key is not in the source")
            return use(self._follow(directory / key, where), where)

    @contextmanager
    def _os_errors(self, where: _Where) -> Iterator[None]:
        """Turn every filesystem failure inside the source into ``CFG_002``."""
        try:
            yield
        except OSError as err:
            # OSError 의 문자열은 키 이름이 든 경로를 싣는다 — 위치와 종류만 옮기고 체인을 끊는다
            path = {} if err.filename is None else self._location(Path(err.filename), where)
            raise_detached(
                where.error("secret source cannot be read", cause=type(err).__name__, **path)
            )

    def _location(self, path: Path, where: _Where) -> dict[str, str]:
        """Where a failure is, relative to the root, with the key's own name masked."""
        try:
            parts = path.relative_to(self._root).parts
        except ValueError:
            return {}
        masked = ["<key>" if part == where.key else part for part in parts]
        # 링크가 다른 이름의 파일을 가리키면 그 이름도 비밀 자리일 수 있다 — 파일 조각은 가린다
        if where.key is not None and masked and not os.path.isdir(path):  # noqa: PTH112 — Path.is_dir 는 EACCES 를 올린다
            masked[-1] = "<key>"
        return {"path": safe_label("/".join(masked) or ".")}

    def _is_key(self, entry: os.DirEntry[str], where: _Where) -> bool:
        """A regular file, or a link that stays in the root and names one."""
        if not entry.is_symlink():
            return entry.is_file(follow_symlinks=False)
        try:
            target = follow_link(
                self._root, Path(entry.path), scope="secrets", visit=self._visitor(where)
            )
        except SkillViolation:
            # 루트 밖 · 대상 없는 링크는 키가 아니다 — 그 이름의 value() 가 사유를 말한다
            return False
        return target.is_file()

    def _scope_dir(self, where: _Where) -> Path | None:
        """The real scope directory inside the root, or ``None`` when it does not exist."""
        if where.scope is SecretScope.GLOBAL:
            if where.owner is not None:
                raise replace(where, owner=None).error("global secrets have no owner")
            parts = [GLOBAL_DIR]
        else:
            if where.owner is None or not NAME_PATTERN.fullmatch(where.owner):
                # 주인 이름은 매니페스트 이름 규칙을 지난 값만 — 경로 조각이 된다
                raise replace(where, owner=None).error("secret owner is not a valid name")
            parts = [SCOPE_DIRS[where.scope], where.owner]
        current = self._root
        for part in parts:
            if not (current / part).exists(follow_symlinks=False):
                return None
            current = self._follow(current / part, where)
            if not current.is_dir():
                raise where.error("secret scope path is not a directory")
        # 마지막 스코프 디렉토리는 follow_link 가 아니라 호출자 (scandir · 키 조회) 가 들여다본다
        self._check_directory(current, where)
        return current

    def _follow(self, path: Path, where: _Where) -> Path:
        try:
            # 이름을 찾는 모든 디렉토리 — 링크를 따라간 실제 경로 (k8s ..data 아래) 도 든다
            return follow_link(self._root, path, scope="secrets", visit=self._visitor(where))
        except SkillViolation as violation:
            # 사유 뒤의 ": <위치>" 는 키 이름을 싣는다 — 사유만 옮긴다
            problem = violation.problem.rpartition(": ")[0] or violation.problem
            raise_detached(where.error(problem))

    def _visitor(self, where: _Where) -> Callable[[Path], None]:
        def check(directory: Path) -> None:
            self._check_directory(directory, where)

        return check

    def _check_directory(self, directory: Path, where: _Where) -> None:
        info = directory.lstat()
        # 쓸 수 있는 디렉토리에서는 다른 사용자가 파일 · 링크를 바꿔 끼운다 (파일 권한 검사가 무력).
        # sticky 예외는 두지 않는다: 원천은 운영자 소유 디렉토리라는 전제다
        if info.st_mode & _WRITABLE_BY_OTHERS:
            raise where.error(
                "secret directory is writable by group or others",
                **self._location(directory, where),
            )
        if not _trusted_owner(info.st_uid):
            raise where.error(
                "secret directory is not owned by root or this user",
                untrusted_owner=True,
                **self._location(directory, where),
            )

    def _read(self, path: Path, where: _Where) -> str:
        fd = os.open(path, _FILE_FLAGS)
        # 판정은 fdopen 전에 — fdopen 은 디렉토리를 IsADirectoryError 로 먼저 거절한다
        try:
            self._check_file(os.fstat(fd), path, where)
        except BaseException:
            os.close(fd)
            raise
        with os.fdopen(fd, "rb") as handle:
            raw = handle.read(MAX_SECRET_BYTES + 1)
        if len(raw) > MAX_SECRET_BYTES:
            raise where.error("secret file exceeds the size limit")
        if b"\0" in raw:
            # env 값은 NUL 을 담지 못한다 — 기동에서 엔진이 다른 말로 거절하기 전에
            raise where.error("secret file contains a NUL byte")
        # `echo value > KEY` 관행 — 끝 개행 하나만 뗀다
        if raw.endswith(b"\n"):
            raw = raw[:-1].removesuffix(b"\r")
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            # 원인 예외가 읽은 바이트를 쥔다 — 체인을 끊는다
            raise_detached(where.error("secret file is not UTF-8"))

    def _check_file(self, info: os.stat_result, path: Path, where: _Where) -> None:
        if not stat.S_ISREG(info.st_mode):
            raise where.error("secret is not a regular file")
        if info.st_mode & _WRITABLE_BY_OTHERS:
            # 다른 사용자가 값을 바꿀 수 있으면 그 사람이 에이전트에 무엇이든 넣는다
            raise where.error("secret file is writable by group or others")
        if not _trusted_owner(info.st_uid):
            raise where.error("secret file is not owned by root or this user", untrusted_owner=True)
        if info.st_mode & stat.S_IROTH and path not in self._warned:
            # 거절하지 않는다: compose 의 bind mount 는 mode 를 정하지 못한다
            self._warned.add(path)
            log.warning(
                "secret file is readable by others",
                **where.fields(),
                **self._location(path, where),
            )


def open_secret_source(
    config: SecretsConfig, *, repo_root: Path, environ: Mapping[str, str]
) -> SecretSource:
    """Build the configured source, checking the directory at startup.

    기동 때 한 번 부른다 — 레거시 원천 경고도 여기서 한 번 남긴다.

    Raises:
        AaestroError: CONFIG/``CFG_001`` if ``dir`` is missing, not a directory, overlaps the
            repository, is writable by group or others, or is owned by someone else.
    """
    if config.source == "env":
        log.warning(
            "legacy env secret source is deprecated, set runtime.secrets.source to files",
            source="env",
        )
        return EnvSecretSource(environ)
    if config.dir is None:  # 설정 모델이 이미 막는다 — 타입을 좁힌다
        raise config_error("secrets source 'files' requires dir")
    root = Path(os.path.realpath(config.dir))
    repo = Path(os.path.realpath(repo_root))
    try:
        info = root.stat()
    except OSError as err:
        raise config_error("secrets dir cannot be read", dir=config.dir) from err
    if not stat.S_ISDIR(info.st_mode):
        raise config_error("secrets dir is not a directory", dir=config.dir)
    # 저장소 안이면 커밋될 수 있다 — 저장소를 품는 디렉토리도 같다 (01 Configuration Strategy)
    if root.is_relative_to(repo) or repo.is_relative_to(root):
        raise config_error("secrets dir must be outside the repository", dir=config.dir)
    if info.st_mode & _WRITABLE_BY_OTHERS:
        raise config_error("secrets dir is writable by group or others", dir=config.dir)
    if not _trusted_owner(info.st_uid):
        # untrusted_owner: 사용자에 따라 갈리는 판정 — CLI 검증이 건너뛰도록 표지를 단다
        raise config_error(
            "secrets dir is not owned by root or this user", dir=config.dir, untrusted_owner=True
        )
    return FileSecretSource(root)


__all__ = [
    "KEY_PATTERN",
    "MAX_SECRET_BYTES",
    "EnvSecretSource",
    "FileSecretSource",
    "SecretSource",
    "open_secret_source",
]
