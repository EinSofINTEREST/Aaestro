"""Operator accounts and session cookies for the web UI (#1101).

웹 UI 의 아이디 · 비밀번호 로그인. 계정은 운영자가 선언한 파일 (`사용자이름:해시` 한 줄씩)
에서 읽고, 로그인에 성공하면 세션 쿠키를 준다. 세션은 control plane 토큰과 같은 권한이다 —
인증 경계 (control plane 의 라우팅 전 · 라우트 검사) 가 Bearer 토큰과 함께 이 쿠키를 받는다.

비밀번호 · 토큰 · 쿠키 값은 로그 · 에러에 싣지 않는다. 사용자 이름은 계정 파일에 있을 때만 싣는다.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import hmac
import os
import re
import secrets
import stat
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum

import structlog

from aaestro.config import config_error
from aaestro.core.errors import ErrorCode

SESSION_COOKIE = "aaestro_session"
LOGIN_PATH = "/v1/login"
LOGOUT_PATH = "/v1/logout"
DEFAULT_SESSION_TTL_S = 12 * 3600

USERNAME_PATTERN = re.compile(r"[a-z0-9_.-]{1,64}")
UNKNOWN_USER = "unknown"
"""모르는 이름의 로그 값 — 호출자가 고른 이름을 로그에 싣지 않는다."""

MAX_FAILURES = 5
"""창 안에서 이만큼 실패하면 그 이름의 다음 시도부터 창이 끝날 때까지 429 다."""
THROTTLE_WINDOW_S = 15 * 60
MAX_USERNAME_CHARS = 256
"""로그인 본문 · `login-hash` 가 받는 이름 길이 상한."""
MAX_PASSWORD_CHARS = 1024
"""로그인 본문 · `login-hash` 가 받는 비밀번호 길이 상한 — 해시 입력을 묶는다."""
MAX_TRACKED_NAMES = 4096
"""실패를 세는 제출 이름의 상한 — 넘치면 가장 오래 건드리지 않은 이름을 버린다 (LRU)."""
MAX_CONCURRENT_HASHES = 4
"""동시에 도는 비밀번호 해시의 상한 — 넘는 시도는 기다리지 않고 바로 거절한다 (대기열 없음)."""

SCRYPT_N = 2**14
SCRYPT_R = 8
SCRYPT_P = 1
SALT_BYTES = 16
DIGEST_BYTES = 32
SCRYPT_MAXMEM = 64 * 1024 * 1024
"""해시 하나가 쓸 수 있는 메모리 상한 — 계정 파일의 매개변수가 이것을 넘으면 기동이 거절한다."""
MAX_USERS_FILE_BYTES = 64 * 1024

_WRITABLE_BY_OTHERS = stat.S_IWGRP | stat.S_IWOTH
_FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC

log = structlog.get_logger(__name__)


def hash_password(password: str) -> str:
    """Hash a password into the self-describing ``scrypt$n$r$p$salt$hash`` form."""
    salt = secrets.token_bytes(SALT_BYTES)
    digest = _scrypt(password, salt, SCRYPT_N, SCRYPT_R, SCRYPT_P, DIGEST_BYTES)
    return "$".join(
        ("scrypt", str(SCRYPT_N), str(SCRYPT_R), str(SCRYPT_P), _b64(salt), _b64(digest))
    )


def _scrypt(password: str, salt: bytes, n: int, r: int, p: int, dklen: int) -> bytes:
    # surrogatepass — 짝 없는 surrogate 가 든 JSON 문자열도 500 이 아니라 틀린 비밀번호로 끝난다
    return hashlib.scrypt(
        password.encode("utf-8", "surrogatepass"),
        salt=salt,
        n=n,
        r=r,
        p=p,
        dklen=dklen,
        maxmem=2 * SCRYPT_MAXMEM,
    )


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


@dataclass(frozen=True)
class _Hash:
    n: int
    r: int
    p: int
    salt: bytes
    digest: bytes


def _parse_hash(encoded: str) -> _Hash | None:
    parts = encoded.split("$")
    if len(parts) != 6 or parts[0] != "scrypt":
        return None
    try:
        n, r, p = (int(part) for part in parts[1:4])
        salt = base64.b64decode(parts[4], validate=True)
        digest = base64.b64decode(parts[5], validate=True)
    except (ValueError, binascii.Error):
        return None
    sane = n > 1 and n & (n - 1) == 0 and r > 0 and p > 0 and salt and len(digest) >= 16
    if not sane or 128 * n * r * p > SCRYPT_MAXMEM:
        return None
    return _Hash(n, r, p, salt, digest)


def _must_parse(encoded: str) -> _Hash:
    parsed = _parse_hash(encoded)
    if parsed is None:
        raise ValueError("malformed password hash")
    return parsed


def _verify(parsed: _Hash, password: str) -> bool:
    try:
        got = _scrypt(password, parsed.salt, parsed.n, parsed.r, parsed.p, len(parsed.digest))
    except ValueError:
        # 기동 시험을 지난 매개변수라 예상 밖이다 — 500 이 아니라 틀린 비밀번호로 끝낸다
        log.warning("login hash failed", error_code=str(ErrorCode.CFG_001))
        return False
    return hmac.compare_digest(got, parsed.digest)


def _runnable(parsed: _Hash) -> bool:
    """그 매개변수로 scrypt 가 실제로 돈다 — OpenSSL 은 형식이 맞아도 거절할 수 있다."""
    try:
        _scrypt("probe", parsed.salt, parsed.n, parsed.r, parsed.p, len(parsed.digest))
    except ValueError:
        return False
    return True


def load_users(path: str) -> dict[str, str]:
    """Read the account file, refusing to start on any rule it breaks.

    계정 파일을 읽는다. 위반은 기동 ``CFG_001`` 이고 ``details`` 에는 위치 (줄 번호) 만 싣는다 —
    해시 · 이름은 싣지 않는다. 파일 규칙은 secrets 원천 (`runtime/secret_source.py`) 과 같다:
    일반 파일, group/other 쓰기 금지, 소유자는 root 거나 이 프로세스 사용자.
    """
    try:
        fd = os.open(path, _FILE_FLAGS)
    except OSError as err:
        raise config_error("login users file cannot be read", setting="login_users_file") from err
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise config_error("login users file is not a regular file")
        if info.st_mode & _WRITABLE_BY_OTHERS:
            # 다른 사용자가 줄을 더하면 그 사람이 운영자 계정을 만든다
            raise config_error("login users file is writable by group or others")
        if info.st_uid not in (0, os.geteuid()):
            raise config_error("login users file is not owned by root or this user")
        if info.st_mode & stat.S_IROTH:
            # 거절하지 않는다: bind mount 는 mode 를 정하지 못한다 — 해시가 오프라인 대입에 노출된다
            log.warning("login users file is readable by others")
        raw = handle.read(MAX_USERS_FILE_BYTES + 1)
    if len(raw) > MAX_USERS_FILE_BYTES:
        raise config_error("login users file exceeds the size limit")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise config_error("login users file is not UTF-8") from None
    users: dict[str, str] = {}
    for number, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        name, sep, encoded = line.partition(":")
        parsed = _parse_hash(encoded) if sep else None
        if parsed is None or not USERNAME_PATTERN.fullmatch(name):
            raise config_error("login users file has a malformed line", line=number)
        if not _runnable(parsed):
            # 원인 (OpenSSL 메시지) 은 싣지 않는다 — 위치만
            raise config_error("login users file has a hash this host cannot run", line=number)
        if name in users:
            raise config_error("login users file repeats a username", line=number)
        users[name] = encoded
    if not users:
        # 켜 놓고 아무도 로그인하지 못하는 상태를 조용히 두지 않는다
        raise config_error("login users file has no accounts")
    return users


class LoginOutcome(StrEnum):
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    THROTTLED = "throttled"
    BUSY = "busy"
    """동시 해시 상한 — 이름과 무관한 일시 거절이라 계정 존재를 가르지 않는다."""


@dataclass(frozen=True)
class LoginResult:
    outcome: LoginOutcome
    session: str | None = None


class Logins:
    """Accounts, sessions and the failure counter of one control plane process.

    shortcut: 세션과 실패 수는 이 프로세스 메모리라 재시작하면 사라지고 (다시 로그인)
    인스턴스끼리 나누지 않는다, control plane 을 여러 인스턴스로 나눌 때 공유 저장소로 옮긴다
    (01 Horizontal Scaling 3).
    """

    def __init__(
        self,
        users: dict[str, str],
        *,
        ttl_s: int = DEFAULT_SESSION_TTL_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._users = {name: _must_parse(encoded) for name, encoded in users.items()}
        self.ttl_s = ttl_s
        self._clock = clock
        # 토큰의 sha256 → (사용자, 만료). 원문 토큰은 쥐지 않는다
        self._sessions: dict[bytes, tuple[str, float]] = {}
        # 제출된 이름 그대로 한 장부에 센다 — 아는 · 모르는 이름이 같은 규칙이라 응답이
        # 존재를 가르지 않는다. 넘치면 잠기지 않은 가장 오래된 이름만 버린다 (잠긴 이름은 남는다).
        # shortcut: 잠긴 이름 MAX_TRACKED_NAMES 개 (약 2만 번의 해시) 로 장부를 채우면 새 이름의
        # 로그인이 창 (최대 15분) 동안 BUSY 다 (기록된 이름은 영향 없음), 막으려면 이름 수와 무관한
        # 공유 저장소로 옮긴다
        self._failures: OrderedDict[str, tuple[float, int]] = OrderedDict()
        self._hashing = 0
        # 모르는 이름도 같은 비용을 치르게 — 아무 비밀번호와도 맞지 않는 해시
        self._dummy = _must_parse(hash_password(secrets.token_urlsafe(16)))

    async def login(self, username: str, password: str) -> LoginResult:
        """Check one attempt — the hash runs off the event loop."""
        parsed = self._users.get(username)
        shown = username if parsed is not None else UNKNOWN_USER
        now = self._clock()
        # 첫 await 전까지가 원자적이다 — 동시 시도가 검사를 함께 지나 상한을 넘지 못하게 예약한다
        if self._throttled(username, now):
            log.warning("login throttled", username=shown)
            return LoginResult(LoginOutcome.THROTTLED)
        if self._hashing >= MAX_CONCURRENT_HASHES:
            log.warning("login busy", username=shown)
            return LoginResult(LoginOutcome.BUSY)
        if not self._record_failure(username, now):  # 진행 중인 시도를 실패로 먼저 센다
            # 장부가 잠긴 이름으로 가득 찼다 — 이름과 무관한 거절이라 계정을 가르지 않는다
            log.warning("login busy", username=shown)
            return LoginResult(LoginOutcome.BUSY)
        self._hashing += 1
        try:
            target = parsed if parsed is not None else self._dummy
            matched = await asyncio.to_thread(_verify, target, password)
        finally:
            self._hashing -= 1
        if not matched or parsed is None:
            log.warning("login failed", username=shown)
            return LoginResult(LoginOutcome.FAILED)
        self._failures.pop(username, None)
        session = secrets.token_urlsafe(32)
        self._purge(now)
        self._sessions[_digest(session)] = (username, now + self.ttl_s)
        log.info("login succeeded", username=username)
        return LoginResult(LoginOutcome.SUCCEEDED, session)

    def user_of(self, session: str | None) -> str | None:
        """The account a session cookie belongs to, or None when absent or expired."""
        if not session:
            return None
        key = _digest(session)
        held = self._sessions.get(key)
        if held is None:
            return None
        if held[1] <= self._clock():
            del self._sessions[key]
            return None
        return held[0]

    def logout(self, session: str | None) -> None:
        if session:
            self._sessions.pop(_digest(session), None)

    def _throttled(self, key: str, now: float) -> bool:
        started, count = self._failures.get(key, (now, 0))
        if now - started >= THROTTLE_WINDOW_S:
            self._failures.pop(key, None)
            return False
        return count >= MAX_FAILURES

    def _record_failure(self, key: str, now: float) -> bool:
        """시도 하나를 센다 — 자리가 없어 세지 못하면 False (잠긴 이름은 밀어내지 않는다)."""
        full = key not in self._failures and len(self._failures) >= MAX_TRACKED_NAMES
        if full and not self._make_room(now):
            return False
        started, count = self._failures.get(key, (now, 0))
        if now - started >= THROTTLE_WINDOW_S:
            started, count = now, 0
        self._failures[key] = (started, count + 1)
        self._failures.move_to_end(key)
        return True

    def _make_room(self, now: float) -> bool:
        # 창이 지난 기록을 먼저 지운다 — 풀린 잠금이 자리를 쥐고 있지 않게
        for name in [
            n for n, (started, _) in self._failures.items() if now - started >= THROTTLE_WINDOW_S
        ]:
            del self._failures[name]
        if len(self._failures) < MAX_TRACKED_NAMES:
            return True
        oldest_unlocked = next(
            (n for n, (_, count) in self._failures.items() if count < MAX_FAILURES), None
        )
        if oldest_unlocked is None:
            return False
        del self._failures[oldest_unlocked]
        return True

    def _purge(self, now: float) -> None:
        # 버려진 세션이 쌓이지 않게 — 로그인할 때만 돈다 (계정 수만큼의 사람이 만드는 양)
        for key in [k for k, (_, expires) in self._sessions.items() if expires <= now]:
            del self._sessions[key]


def _digest(session: str) -> bytes:
    return hashlib.sha256(session.encode("utf-8", "surrogatepass")).digest()


__all__ = [
    "DEFAULT_SESSION_TTL_S",
    "LOGIN_PATH",
    "LOGOUT_PATH",
    "MAX_CONCURRENT_HASHES",
    "MAX_FAILURES",
    "MAX_PASSWORD_CHARS",
    "MAX_USERNAME_CHARS",
    "MAX_TRACKED_NAMES",
    "SESSION_COOKIE",
    "THROTTLE_WINDOW_S",
    "LoginOutcome",
    "LoginResult",
    "Logins",
    "hash_password",
    "load_users",
]
