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
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

import structlog

from aaestro.config import config_error
from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode, raise_detached
from aaestro.core.manifest import FRAMEWORK_ENV_PREFIX, NAME_PATTERN
from aaestro.modules.skilltree import SkillViolation, follow_link
from aaestro.runtime.scope import SecretScope

if TYPE_CHECKING:
    from collections.abc import Mapping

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

    def value(self, scope: SecretScope, owner: str | None, key: str) -> str:
        """The value of a present key.

        Raises:
            AaestroError: CONFIG/``CFG_002`` if the key is absent or its file breaks a rule.
        """
        ...


def _secret_error(message: str, scope: SecretScope, owner: str | None, key: str) -> AaestroError:
    details = {"scope": str(scope), "key": key}
    if owner is not None:
        details["owner"] = owner
    return AaestroError(
        category=ErrorCategory.CONFIG, code=ErrorCode.CFG_002, message=message, details=details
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

    def value(self, scope: SecretScope, owner: str | None, key: str) -> str:
        if key not in self.keys(scope, owner):
            raise _secret_error("secret key is not in the source", scope, owner, key)
        return self._env[key]


class FileSecretSource:
    """Per-scope directories with one file per key.

    키마다 파일 하나 — Docker/compose ``secrets:`` · k8s Secret 볼륨과 같은 모양이다. 해석할 때마다
    읽는다 (캐시 없음) — 회전은 파일 교체 + 재배포로 반영된다.

    링크는 원천 루트 안에 머무를 때만 따라간다 (``skilltree.follow_link`` — 상대 경로, 매 단계 루트
    안). k8s 의 ``KEY -> ..data/KEY``, ``..data -> ..2026_…`` 와 projected volume 의 최상위
    ``global -> ..data/global`` 이 이 규칙 안에 든다.
    """

    def __init__(self, root: Path) -> None:
        # follow_link 는 ".." 를 글자로 처리하므로 기준은 실제 경로여야 한다
        self._root = Path(os.path.realpath(root))

    def keys(self, scope: SecretScope, owner: str | None) -> frozenset[str]:
        directory = self._scope_dir(scope, owner, key="")
        if directory is None:
            return frozenset()
        try:
            names = [entry.name for entry in os.scandir(directory)]
        except OSError as err:
            raise _secret_error("secret directory cannot be read", scope, owner, "") from err
        return frozenset(name for name in names if KEY_PATTERN.fullmatch(name))

    def value(self, scope: SecretScope, owner: str | None, key: str) -> str:
        if not KEY_PATTERN.fullmatch(key):
            # 키 자리에 값을 적는 실수가 있다 (#386) — 받은 이름은 싣지 않는다
            raise _secret_error("secret key is not a valid env name", scope, owner, "")
        directory = self._scope_dir(scope, owner, key=key)
        if directory is None or not (directory / key).exists(follow_symlinks=False):
            raise _secret_error("secret key is not in the source", scope, owner, key)
        path = self._follow(directory / key, scope, owner, key)
        return self._read(path, scope, owner, key)

    def _scope_dir(self, scope: SecretScope, owner: str | None, *, key: str) -> Path | None:
        """The real scope directory inside the root, or ``None`` when it does not exist."""
        if scope is SecretScope.GLOBAL:
            if owner is not None:
                raise _secret_error("global secrets have no owner", scope, None, key)
            parts = [GLOBAL_DIR]
        else:
            if owner is None or not NAME_PATTERN.fullmatch(owner):
                # 주인 이름은 매니페스트 이름 규칙을 지난 값만 — 경로 조각이 된다
                raise _secret_error("secret owner is not a valid name", scope, None, key)
            parts = [SCOPE_DIRS[scope], owner]
        current = self._root
        for part in parts:
            if not (current / part).exists(follow_symlinks=False):
                return None
            current = self._follow(current / part, scope, owner, key)
            if not current.is_dir():
                raise _secret_error("secret scope path is not a directory", scope, owner, key)
        # 마지막 스코프 디렉토리는 follow_link 가 아니라 호출자 (scandir · 키 조회) 가 들여다본다
        self._check_directory(current, scope, owner, key)
        return current

    def _follow(self, path: Path, scope: SecretScope, owner: str | None, key: str) -> Path:
        def check(directory: Path) -> None:
            self._check_directory(directory, scope, owner, key)

        try:
            # 이름을 찾는 모든 디렉토리 — 링크를 따라간 실제 경로 (k8s ..data 아래) 도 든다
            return follow_link(self._root, path, scope="secrets", visit=check)
        except SkillViolation as violation:
            raise _secret_error(violation.problem, scope, owner, key) from None
        except OSError as err:
            raise _secret_error("secret path cannot be read", scope, owner, key) from err

    def _read(self, path: Path, scope: SecretScope, owner: str | None, key: str) -> str:
        try:
            fd = os.open(path, _FILE_FLAGS)
        except OSError as err:
            raise _secret_error("secret file cannot be opened", scope, owner, key) from err
        # 판정은 fdopen 전에 — fdopen 은 디렉토리를 IsADirectoryError 로 먼저 거절한다
        try:
            self._check_mode(os.fstat(fd).st_mode, scope, owner, key)
        except BaseException:
            os.close(fd)
            raise
        with os.fdopen(fd, "rb") as handle:
            try:
                raw = handle.read(MAX_SECRET_BYTES + 1)
            except OSError as err:
                raise _secret_error("secret file cannot be read", scope, owner, key) from err
        if len(raw) > MAX_SECRET_BYTES:
            raise _secret_error("secret file exceeds the size limit", scope, owner, key)
        if b"\0" in raw:
            # env 값은 NUL 을 담지 못한다 — 기동에서 엔진이 다른 말로 거절하기 전에
            raise _secret_error("secret file contains a NUL byte", scope, owner, key)
        # `echo value > KEY` 관행 — 끝 개행 하나만 뗀다
        if raw.endswith(b"\n"):
            raw = raw[:-1].removesuffix(b"\r")
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            # 원인 예외가 읽은 바이트를 쥔다 — 체인을 끊는다
            raise_detached(_secret_error("secret file is not UTF-8", scope, owner, key))

    @staticmethod
    def _check_directory(directory: Path, scope: SecretScope, owner: str | None, key: str) -> None:
        # 쓸 수 있는 디렉토리에서는 다른 사용자가 파일 · 링크를 바꿔 끼운다 (파일 권한 검사가 무력)
        # sticky 예외는 두지 않는다: 원천은 운영자 소유 디렉토리라는 전제다
        if directory.lstat().st_mode & _WRITABLE_BY_OTHERS:
            raise _secret_error(
                "secret directory is writable by group or others", scope, owner, key
            )

    @staticmethod
    def _check_mode(mode: int, scope: SecretScope, owner: str | None, key: str) -> None:
        if not stat.S_ISREG(mode):
            raise _secret_error("secret is not a regular file", scope, owner, key)
        if mode & _WRITABLE_BY_OTHERS:
            # 다른 사용자가 값을 바꿀 수 있으면 그 사람이 에이전트에 무엇이든 넣는다
            raise _secret_error("secret file is writable by group or others", scope, owner, key)
        if mode & stat.S_IROTH:
            # 거절하지 않는다: compose 의 bind mount 는 mode 를 정하지 못한다
            log.warning("secret file is readable by others", scope=str(scope), owner=owner, key=key)


def open_secret_source(
    config: SecretsConfig, *, repo_root: Path, environ: Mapping[str, str]
) -> SecretSource:
    """Build the configured source, checking the directory at startup.

    기동 때 한 번 부른다 — 레거시 원천 경고도 여기서 한 번 남긴다.

    Raises:
        AaestroError: CONFIG/``CFG_001`` if ``dir`` is missing, not a directory, overlaps the
            repository, or is writable by group or others.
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
        mode = root.stat().st_mode
    except OSError as err:
        raise config_error("secrets dir cannot be read", dir=config.dir) from err
    if not stat.S_ISDIR(mode):
        raise config_error("secrets dir is not a directory", dir=config.dir)
    # 저장소 안이면 커밋될 수 있다 — 저장소를 품는 디렉토리도 같다 (01 Configuration Strategy)
    if root.is_relative_to(repo) or repo.is_relative_to(root):
        raise config_error("secrets dir must be outside the repository", dir=config.dir)
    if mode & _WRITABLE_BY_OTHERS:
        raise config_error("secrets dir is writable by group or others", dir=config.dir)
    return FileSecretSource(root)


__all__ = [
    "KEY_PATTERN",
    "MAX_SECRET_BYTES",
    "EnvSecretSource",
    "FileSecretSource",
    "SecretSource",
    "open_secret_source",
]
