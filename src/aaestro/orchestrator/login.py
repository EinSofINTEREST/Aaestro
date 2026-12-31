"""Operator accounts, signed-up accounts and session cookies for the web UI (#1101, #1104).

웹 UI 의 아이디 · 비밀번호 로그인. 운영자 계정은 운영자가 선언한 파일 (`사용자이름:해시` 한 줄씩)
에서 읽고, 초대 코드로 가입한 계정은 계정 저장소 (`accounts.py`) 에 있다. 로그인에 성공하면 역할
(operator | user) 이 실린 세션 쿠키를 준다. operator 세션은 control plane 토큰과 같은 권한이고 —
인증 경계 (control plane 의 라우팅 전 · 라우트 검사) 가 Bearer 토큰과 함께 이 쿠키를 받는다 —
user 세션은 어떤 운영자 라우트에도 닿지 않는다.

비밀번호 · 토큰 · 쿠키 · 초대 코드 값은 로그 · 에러에 싣지 않는다. 사용자 이름은 계정 파일이나
저장소에 있을 때만 싣는다.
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
from typing import TYPE_CHECKING

import structlog

from aaestro.config import config_error
from aaestro.core.errors import AaestroError, ErrorCode, raise_detached
from aaestro.orchestrator.accounts import (
    ACTIVE,
    INACTIVE,
    SignupOutcome,
    SqliteAccountStore,
)
from aaestro.orchestrator.telemetry import LOGIN_OP, SIGNUP_OP, LoginTelemetry

if TYPE_CHECKING:
    from aaestro.observability.metrics import Metrics

SESSION_COOKIE = "aaestro_session"
LOGIN_PATH = "/v1/login"
LOGOUT_PATH = "/v1/logout"
SIGNUP_PATH = "/v1/signup"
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
MIN_SIGNUP_PASSWORD_CHARS = 12
"""가입 본문이 받는 비밀번호 최소 길이 (#1104)."""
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
        raise_detached(config_error("login users file is not UTF-8"))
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


class Role(StrEnum):
    OPERATOR = "operator"
    USER = "user"
    """초대 코드로 가입한 계정 — 운영자 라우트에 닿지 않는다."""


@dataclass(frozen=True)
class LoginResult:
    outcome: LoginOutcome
    session: str | None = None


@dataclass(frozen=True)
class SignupResult:
    outcome: SignupOutcome | LoginOutcome
    """``LoginOutcome`` 은 THROTTLED · BUSY 만 — 로그인과 같은 거절이다."""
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
        accounts: SqliteAccountStore | None = None,
        signup_max_accounts: int | None = None,
        metrics: Metrics | None = None,
    ) -> None:
        self._users = {name: _must_parse(encoded) for name, encoded in users.items()}
        self.ttl_s = ttl_s
        self._clock = clock
        self._accounts = accounts
        self._signup_max_accounts = signup_max_accounts
        self._telemetry = None if metrics is None or accounts is None else LoginTelemetry(metrics)
        # 토큰의 sha256 → (사용자, 역할, 만료, 세션 세대). 원문 토큰은 쥐지 않는다.
        # 세대는 발급 때 읽은 저장소의 ``session_epoch`` — operator 세션은 0 (보지 않는다)
        self._sessions: dict[bytes, tuple[str, Role, float, int]] = {}
        # 제출된 이름 그대로 한 장부에 센다 — 아는 · 모르는 이름이 같은 규칙이라 응답이
        # 존재를 가르지 않는다. 자리가 없으면 어떤 이름도 밀어내지 않는다 — 실패 횟수가 1이어도
        # 유효한 예산이라, 밀어내면 그 이름을 범람으로 다시 깨끗하게 만들 수 있다 (잠금 우회).
        # shortcut: 서로 다른 이름 MAX_TRACKED_NAMES 개가 한 번씩 실패하면 (시도 4096번) 장부가
        # 차고 새 이름의 로그인이 창 (최대 15분) 동안 BUSY 다 (기록된 이름은 영향 없음),
        # 막으려면 이름 수와 무관한 공유 저장소로 옮긴다
        self._failures: OrderedDict[str, tuple[float, int]] = OrderedDict()
        self._hashing = 0
        # 모르는 이름도 같은 비용을 치르게 — 아무 비밀번호와도 맞지 않는 해시
        self._dummy = _must_parse(hash_password(secrets.token_urlsafe(16)))

    @property
    def signup_enabled(self) -> bool:
        return self._accounts is not None and self._signup_max_accounts is not None

    async def login(self, username: str, password: str) -> LoginResult:
        """Check one attempt — the account file first, then the account store, off the loop."""
        parsed = self._users.get(username)
        from_file = parsed is not None
        role = Role.OPERATOR
        epoch = 0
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
            matched = await asyncio.to_thread(_verify, parsed or self._dummy, password)
            if self._accounts is not None and not (from_file and matched):
                # 읽기는 저장소 잠금에서 줄을 선다 — 이름마다 읽기 · 해시의 순서가 다르면 장애 중
                # 응답 시간이 갈린다. 그래서 성공하지 않은 시도는 모두 해시 → 읽기 → 해시다
                stored = await self._credentials(username)
                row = None
                if not from_file and stored is not None:
                    # 깨진 저장 해시는 모르는 이름과 같다 — 더미 비용을 치르고 실패한다
                    row = _parse_hash(stored[0])
                    role, shown, epoch = Role.USER, username, stored[1]
                again = await asyncio.to_thread(_verify, row or self._dummy, password)
                if row is not None:
                    parsed, matched = row, again
        finally:
            self._hashing -= 1
        if not matched or parsed is None:
            log.warning("login failed", username=shown)
            return LoginResult(LoginOutcome.FAILED)
        # 검증을 기다리는 사이 비활성화된 계정에는 발급하지 않는다 — 모르는 계정과 같은 실패.
        # 저장소를 읽지 못해도 같다 (credentials 읽기와 같이 fail closed)
        if role is Role.USER and self._accounts is not None:
            try:
                current = await asyncio.to_thread(self._accounts.session_epoch, username)
            except AaestroError as err:
                self._store_failed(LOGIN_OP, err)
                current = None
            if current != epoch:
                log.warning("login failed", username=UNKNOWN_USER)
                return LoginResult(LoginOutcome.FAILED)
        self._failures.pop(username, None)
        session = self._issue(username, role, epoch)
        log.info("login succeeded", username=username, role=str(role))
        return LoginResult(LoginOutcome.SUCCEEDED, session)

    async def _credentials(self, username: str) -> tuple[str, int] | None:
        """저장소 읽기 — 장애는 계정 없음과 같게 (None), 운영자에게는 로그 · 메트릭으로 알린다."""
        assert self._accounts is not None  # noqa: S101 — 호출자가 확인한다
        try:
            return await asyncio.to_thread(self._accounts.credentials, username)
        except AaestroError as err:
            self._store_failed(LOGIN_OP, err)
            return None

    def _store_failed(self, op: str, err: AaestroError) -> None:
        # 이름 · 경로는 싣지 않는다 — 원인은 에러 코드로만
        log.warning("account store failed", op=op, error_code=str(err.code))
        if self._telemetry is not None:
            self._telemetry.store_failed(op=op)

    async def signup(self, code: str, username: str, password: str) -> SignupResult:
        """Create a ``user`` account with a one-use invite code.

        초대 코드로 ``user`` 계정을 만든다. 해시는 코드 검사보다 먼저 돈다 — 응답 시간이 코드의
        유효 여부를 가르지 않게. 로그인과 같은 실패 장부 · 동시 해시 상한을 쓴다.
        """
        if self._accounts is None or self._signup_max_accounts is None:
            raise RuntimeError("signup is not enabled")
        now = self._clock()
        if self._throttled(username, now):
            log.warning("signup refused", reason="throttled", username=UNKNOWN_USER)
            return SignupResult(LoginOutcome.THROTTLED)
        if self._hashing >= MAX_CONCURRENT_HASHES or not self._record_failure(username, now):
            log.warning("signup refused", reason="busy", username=UNKNOWN_USER)
            return SignupResult(LoginOutcome.BUSY)
        self._hashing += 1
        try:
            encoded = await asyncio.to_thread(hash_password, password)
        finally:
            self._hashing -= 1
        # 운영자 이름 충돌은 저장소가 코드 검사 뒤에 본다 — 코드 없이 운영자 이름을 알아내지 못하게
        try:
            outcome = await asyncio.to_thread(
                self._accounts.create,
                username,
                encoded,
                code,
                max_accounts=self._signup_max_accounts,
                reserved=frozenset(self._users),
            )
        except AaestroError as err:
            self._store_failed(SIGNUP_OP, err)
            # details 의 DB 경로는 자격 없는 호출자에게 나가지 않는다 — 분류 · 상태는 그대로
            raise AaestroError(
                category=err.category,
                code=err.code,
                message=err.message,
                retryable=err.retryable,
            ) from err
        if outcome is not SignupOutcome.CREATED:
            log.warning("signup refused", reason=str(outcome), username=UNKNOWN_USER)
            return SignupResult(outcome)
        self._failures.pop(username, None)
        session = self._issue(username, Role.USER, 0)  # 새 계정의 첫 세대
        log.info("signup succeeded", username=username)
        return SignupResult(outcome, session)

    @property
    def accounts(self) -> SqliteAccountStore | None:
        """The signed-up account store, or None when this control plane has none (#1105)."""
        return self._accounts

    async def session_of(
        self, session: str | None, *, strict: bool = False
    ) -> tuple[str, Role] | None:
        """The account and role a session cookie belongs to, or None when absent or expired.

        user 세션은 조회마다 저장소에서 계정이 활성이고 세션 세대가 발급 때와 같은지 본다 (#1105) —
        다른 프로세스가 비활성화한 계정의 세션은 그 사이 재활성화됐어도 거절된다 (비활성화가 세대를
        올린다). 비활성 · 없는 계정 · 세대가 다른 세션은 지운다. 저장소를 읽지
        못하면 거절하되 (fail closed) 세션은 남긴다 — 일시 장애가 모든 사용자를 로그아웃시키지 않게.
        operator 세션은 저장소를 읽지 않는다. ``strict`` 면 저장소 오류를 거절 (None) 로 바꾸지 않고
        올린다 — 세션 없음과 모름을 가려야 하는 ``GET /v1/login`` 만 쓴다.
        """
        if not session:
            return None
        key = _digest(session)
        held = self._sessions.get(key)
        if held is None:
            return None
        name, role, expires, epoch = held
        if expires <= self._clock():
            del self._sessions[key]
            return None
        if role is Role.OPERATOR or self._accounts is None:
            return name, role
        try:
            current = await asyncio.to_thread(self._accounts.session_epoch, name)
        except AaestroError as err:
            log.warning("session account check failed", error_code=str(err.code))
            if strict:
                raise
            return None
        # 조회가 만료 직전에 시작해 만료 뒤에 끝날 수 있다 — 기다린 뒤에 다시 본다
        if expires <= self._clock():
            self._sessions.pop(key, None)
            return None
        # 저장소를 기다리는 사이 이 프로세스의 비활성화 · 로그아웃이 세션을 지웠을 수 있다
        if self._sessions.get(key) != held:
            return None
        if current != epoch:
            self._sessions.pop(key, None)
            return None
        return name, role

    async def set_active(self, name: str, *, active: bool) -> bool:
        """Activate or deactivate a signed-up account; False when it does not exist.

        비활성화는 이 프로세스가 쥔 그 사용자의 세션을 즉시 모두 지운다 — 다시 활성화해도
        살아나지 않는다. 다른 프로세스의 세션은 ``session_of`` 의 저장소 확인이 거절한다.
        """
        if self._accounts is None:
            raise RuntimeError("no account store")
        epoch = await asyncio.to_thread(
            self._accounts.set_status, name, ACTIVE if active else INACTIVE
        )
        if epoch is not None and not active:
            # 기다리는 사이 재활성화 + 새 로그인이 있었을 수 있다 — 올린 세대보다 앞선 것만
            for key in [
                k
                for k, (n, r, _, e) in self._sessions.items()
                if n == name and r is Role.USER and e < epoch
            ]:
                del self._sessions[key]
        return epoch is not None

    def _issue(self, name: str, role: Role, epoch: int) -> str:
        # 수명은 발급 시점부터 — 해시 · 저장소 대기가 ttl 을 먹으면 발급 직후 만료된 쿠키가 나간다
        now = self._clock()
        session = secrets.token_urlsafe(32)
        self._purge(now)
        self._sessions[_digest(session)] = (name, role, now + self.ttl_s, epoch)
        return session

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
        # 남은 자리는 전부 유효한 (창이 지나지 않은) 실패 예산이다 — 잠겼든 아니든 밀어내지
        # 않는다. 범람으로 아무 이름이나 밀어낼 수 있으면 그 자리를 비워 둔 이름의 진행이
        # 사라져 계정 잠금을 우회하는 통로가 된다. 자리가 없으면 새 이름은 거절한다
        return len(self._failures) < MAX_TRACKED_NAMES

    def _purge(self, now: float) -> None:
        # 버려진 세션이 쌓이지 않게 — 로그인할 때만 돈다 (계정 수만큼의 사람이 만드는 양)
        for key in [k for k, (_, _, expires, _) in self._sessions.items() if expires <= now]:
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
    "MIN_SIGNUP_PASSWORD_CHARS",
    "MAX_USERNAME_CHARS",
    "MAX_TRACKED_NAMES",
    "SESSION_COOKIE",
    "SIGNUP_PATH",
    "THROTTLE_WINDOW_S",
    "LoginOutcome",
    "LoginResult",
    "Logins",
    "Role",
    "SignupResult",
    "hash_password",
    "load_users",
]
