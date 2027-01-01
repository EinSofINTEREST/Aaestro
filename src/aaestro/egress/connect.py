"""HTTPS tunnels decided by destination host (D3).

TLS 를 가로채지 않는다 — CONNECT 목적지 ``host[:port]`` 까지만 보고 판정한다. 에이전트는
``Proxy-Authorization`` 으로 자기 신원을 내민다 (``HTTPS_PROXY=http://<agent>:<신원>@proxy:port``).

프록시는 외부 네트워크에 붙어 있으므로 에이전트가 직접 못 닿는 곳(메타데이터 주소, 호스트의 사설
서비스)에 닿을 수 있다. 그래서 목적지가 사설·루프백·링크 로컬 주소로 풀리면 운영자가 명시한 목적지가
아닌 한 거부하고, 확인한 주소로만 연결한다 — 판정한 이름이 연결 순간 다른 주소로 바뀌는 것
(DNS rebinding)을 막는다.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import ipaddress
import json
import socket
import time
from collections.abc import Awaitable, Callable, Collection, Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Protocol
from urllib.parse import SplitResult

import structlog

from aaestro.access.baselines import egress_target
from aaestro.access.client import DecisionSource
from aaestro.access.model import (
    MAX_CREDENTIAL_CHARS,
    AskStatus,
    ResourceKind,
    ask_summary,
    target_is_valid,
)
from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode

if TYPE_CHECKING:
    from aaestro.access.client import AskOutcome, Verdict
    from aaestro.access.model import Mode

log = structlog.get_logger(__name__)

MAX_HEADER_BYTES = 16 * 1024
HEADER_TIMEOUT_S = 10.0
CONNECT_TIMEOUT_S = 10.0
PIPE_CHUNK_BYTES = 64 * 1024
UNKNOWN_IDENTITY = "unknown-identity"
RESERVED_TLD = "invalid"
"""RFC 2606 예약 TLD — 정당한 목적지가 될 수 없다.

예전 provider 판정 이름(``openai-compat.invalid``, ``<provider>.decision.invalid``)은 이제
``egress`` 선언이 아니지만 운영자가 ``runtime.egress`` 에 적을 수는 있다 — 그러면 이 이름의 CONNECT
판정은 allow 다. 열리지 않는 근거가 "리졸버가 못 푼다" 뿐이면 split DNS · NXDOMAIN 하이재킹 ·
네트워크 alias 에 안전성을 맡기게 된다 — 판정 전에 여기서 닫는다."""


class EgressMode(StrEnum):
    """Whether a denial blocks the call.

    ``record`` 는 전환 기간용이다 — 선언되지 않은 외부 호출을 거부 판정으로 기록하되 통과시킨다.
    신원을 모르는 호출은 기록 모드에서도 통과시키지 않는다: 드러낼 에이전트가 없다.
    """

    RECORD = "record"
    ENFORCE = "enforce"


class Decider(Protocol):
    async def decide(
        self, credential: str, kind: ResourceKind, target: str, mode: Mode | None = None
    ) -> Verdict: ...

    async def create_pending(
        self,
        agent: str,
        kind: ResourceKind,
        target: str,
        summary: str,
        claimed_task_id: str | None = None,
        claimed_caller: str | None = None,
    ) -> tuple[str, float, AskStatus]: ...

    async def await_decision(self, pending_id: str) -> AskOutcome: ...


Refusal = tuple[int, AaestroError]
"""거절 응답 — (상태 코드, typed 에러). 세 창구 (CONNECT · provider · MCP) 가 같은 값을 쓴다."""

_REFUSED_AS: Mapping[ErrorCode, tuple[ErrorCategory, bool]] = {
    ErrorCode.ACC_001: (ErrorCategory.FORBIDDEN, False),
    ErrorCode.ACC_002: (ErrorCategory.NETWORK, True),
    ErrorCode.VAL_002: (ErrorCategory.VALIDATION, False),
    ErrorCode.NF_001: (ErrorCategory.NOT_FOUND, False),
    ErrorCode.NET_001: (ErrorCategory.NETWORK, True),
    ErrorCode.CFG_001: (ErrorCategory.CONFIG, False),
}
"""프록시가 스스로 내는 코드 → (카테고리, retryable)."""


def refusal(status: int, code: ErrorCode, message: str) -> Refusal:
    """One of the proxy's own refusals — the code decides category and retryability (#1201)."""
    category, retryable = _REFUSED_AS[code]
    return status, AaestroError(category, code, message, retryable=retryable)


def relayed(status: int, err: AaestroError, message: str) -> Refusal:
    """A refusal that keeps another error's code — ``details`` 는 값이 섞일 수 있어 버린다."""
    return status, AaestroError(err.category, err.code, message, retryable=err.retryable)


def refusal_body(err: AaestroError) -> dict[str, Any]:
    """The body of every refusal the proxy itself answers."""
    return {"error": err.payload().model_dump(mode="json")}


async def hold(
    access: Decider,
    verdict: Verdict,
    kind: ResourceKind,
    target: str,
    summary: str,
    *,
    task: tuple[str | None, str] | None = None,
) -> Refusal | None:
    """Hold an ``ask`` call until the operator decides (#1073) — None means approved.

    ``task`` 는 agentd 가 주장한 (호출자, 태스크 id) 다 (#1074) — 레지스트리가 그 태스크의 승인
    기억으로 곧바로 승인하면 기다리지 않는다. CONNECT 터널은 싣지 않아 늘 다시 묻는다.

    보류 기록을 만들지 못하면 판정 불가와 같은 ``ACC_002``, 보류 뒤 결말이 승인이 아니면 (반려 ·
    만료 · 결정을 알 수 없음) ``ACC_001`` 이다. 운영자 사유는 거절 메시지에 실어 에이전트에
    닿게 한다. 요약 · 사유는 로그에 싣지 않는다.
    """
    fields = {"agent": verdict.agent or "", "resource": kind.value, "target": target,
              "decision": verdict.decision, "decision_source": verdict.source.value}  # fmt: skip
    started = time.monotonic()
    try:
        # 레지스트리와 같은 함수로 가린 뒤 자른다 — 먼저 자르면 경계에 걸친 키 조각이 남는다
        caller, task_id = task if task is not None else (None, None)
        pending_id, _deadline, status = await access.create_pending(
            verdict.agent or "",
            kind,
            target,
            ask_summary(summary),
            claimed_task_id=task_id,
            claimed_caller=caller,
        )
    except AaestroError as err:
        log.warning("access ask not held", error_code=err.code, **fields)
        return relayed(503, err, "access registry could not hold the call")
    if status is AskStatus.APPROVED:
        # 승인 기억 — 레지스트리가 감사 기록을 남겼다
        log.info("access ask remembered", pending_id=pending_id, **fields)
        return None
    log.info("access ask held", pending_id=pending_id, **fields)
    outcome = await access.await_decision(pending_id)
    log.info("access ask settled", pending_id=pending_id, status=outcome.status.value,
             decided=outcome.decided, duration_ms=int((time.monotonic() - started) * 1000),
             **fields)  # fmt: skip
    if outcome.status is AskStatus.APPROVED:
        return None
    if not outcome.decided:
        message = f"{kind.value} held but no decision could be obtained: {target}"
    elif outcome.status is AskStatus.EXPIRED:
        message = f"{kind.value} held until it expired without a decision: {target}"
    else:
        message = f"{kind.value} denied by an operator: {target}"
    if outcome.reason:
        message += f" (reason: {outcome.reason})"
    return refusal(403, ErrorCode.ACC_001, message)


Resolver = Callable[[str, int], Awaitable[list[str]]]
Opener = Callable[[str, int], Awaitable[tuple[asyncio.StreamReader, asyncio.StreamWriter]]]


async def resolve(host: str, port: int) -> list[str]:
    infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return list(dict.fromkeys(str(info[4][0]) for info in infos))


def ascii_host(host: str | None) -> str:
    """The name ``getaddrinfo`` would look up — 해석기와 같은 stdlib ``idna`` 코덱이다 (#1249).

    빈 이름은 올린다 — 해석기는 None · 빈 이름에 루프백을 돌려줘, 판정하지 않은 곳에 붙게 된다.

    Raises:
        UnicodeError: 63자를 넘는 레이블, 빈 레이블, 바꿀 수 없는 글자, 빈 이름.
    """
    name = (host or "").encode("idna").decode("ascii")
    if not name.strip("."):
        raise UnicodeError("host name is empty")
    return name


def with_ascii_host(parts: SplitResult) -> SplitResult:
    """``parts`` with a non-ASCII host name replaced by its ASCII form — 나머지는 그대로다 (#1249).

    해석 · ``Host`` · SNI 가 같은 이름을 쓰게 한다 (``Host`` 는 비ASCII 를 싣지 못한다). URL 전체를
    다른 파서로 다시 풀지 않는다 — 공백 · 개행의 처리가 달라 판정한 호스트와 어긋난다.

    Raises:
        UnicodeError: ``ascii_host`` 와 같다.
    """
    name = ascii_host(parts.hostname)
    if parts.netloc.isascii():
        return parts
    host = f"[{name}]" if ":" in name else name
    return parts._replace(netloc=host if parts.port is None else f"{host}:{parts.port}")


def _is_encodable(host: str) -> bool:
    try:
        ascii_host(host)
    except UnicodeError:
        return False
    return True


def _is_reserved(host: str) -> bool:
    """``.invalid`` 로 끝나는 이름인가 — 대소문자와 끝의 점은 같은 이름이다."""
    name = host.lower().rstrip(".")
    return name == RESERVED_TLD or name.endswith(f".{RESERVED_TLD}")


def is_public(address: str) -> bool:
    """전 세계에서 라우팅되는 주소인가 — 사설·루프백·링크 로컬·CGNAT·예약 대역은 아니다.

    ``is_private`` 만 보면 ``100.64.0.0/10``(CGNAT) 같은 대역이 빠진다 — ``is_global`` 이 기준이다.
    """
    ip = ipaddress.ip_address(address)
    return ip.is_global and not ip.is_multicast


@dataclass
class ConnectProxy:
    """One CONNECT listener.

    Attributes:
        access: 레지스트리 판정 클라이언트 — 캐시·변경 알림·장애 시 동작은 거기 있다.
        mode: ``enforce`` 면 거부를 막고, ``record`` 면 기록만 한다.
        private_destinations: 사설 주소로 풀려도 되는 목적지 이름 — 운영자가 명시한 것만.
    """

    access: Decider
    mode: EgressMode = EgressMode.ENFORCE
    private_destinations: Collection[str] = ()
    resolver: Resolver = resolve
    opener: Opener = asyncio.open_connection
    connect_timeout_s: float = CONNECT_TIMEOUT_S

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            await self._handle(reader, writer)
        except (ConnectionError, OSError):
            pass  # 상대가 먼저 끊었다 — 알릴 곳이 없다
        finally:
            with contextlib.suppress(ConnectionError, OSError):
                writer.close()

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), HEADER_TIMEOUT_S)
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, TimeoutError):
            await _respond(writer, refusal(400, ErrorCode.VAL_002, "malformed proxy request"))
            return
        if len(head) > MAX_HEADER_BYTES:
            await _respond(writer, refusal(431, ErrorCode.VAL_002, "request headers too large"))
            return
        method, authority, headers = _parse(head)
        if method != "CONNECT":
            # 평문 HTTP 전달은 하지 않는다 — 판정은 CONNECT 목적지와 종단하는 provider 로만 (D3)
            await _respond(writer, refusal(405, ErrorCode.VAL_002, "only CONNECT is proxied"))
            return
        try:
            host, port = _split_authority(authority)
        except ValueError:
            await _respond(writer, refusal(400, ErrorCode.VAL_002, "invalid CONNECT authority"))
            return
        if not (target_is_valid(egress_target(host, port)) and _is_encodable(host)):
            # 레지스트리가 400 으로 거절할 대상이나 해석할 수 없는 이름 (#1249) — 묻지 않고
            # 거절한다. 값은 싣지 않는다 (#790)
            log.warning(
                "egress target malformed", resource=ResourceKind.EGRESS.value, error_code="VAL_002"
            )
            await _respond(writer, refusal(400, ErrorCode.VAL_002, "invalid CONNECT authority"))
            return
        if _is_reserved(host):
            log.warning(
                "egress to a reserved name refused",
                agent="",
                resource=ResourceKind.EGRESS.value,
                target=egress_target(host, port),
                error_code="ACC_001",
            )
            await _respond(
                writer, refusal(403, ErrorCode.ACC_001, "destination is a reserved name")
            )
            return
        credential = _credential(headers)
        if not credential:
            await _respond(
                writer, refusal(407, ErrorCode.ACC_001, "proxy identity required"), challenge=True
            )
            return

        target = egress_target(host, port)
        verdict = await self.access.decide(credential, ResourceKind.EGRESS, target)
        if verdict.asked and self.mode is EgressMode.ENFORCE:
            # 기록 모드는 ask 도 기록만 한다 (#1071). 보류 중에는 응답 줄을 쓰지 않는다
            early = await self._held(reader, writer, verdict, target)
            if early is not None:
                await self._tunnel(reader, writer, verdict, host, port, target, early=early)
            return
        if not await self._admitted(writer, verdict, target):
            return
        await self._tunnel(reader, writer, verdict, host, port, target)

    async def _held(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        verdict: Verdict,
        target: str,
    ) -> bytes | None:
        """Hold an ``ask`` destination, watching the client (#1073) — 승인이면 그 사이 받은 바이트.

        클라이언트가 끊거나 200 전에 상한을 넘게 보내면 대기를 취소하고 None 이다. 200 전에 온
        바이트는 버리지 않는다 — 터널을 열면 목적지에 먼저 보낸다.
        """
        early = bytearray()

        async def watch() -> None:
            while data := await reader.read(PIPE_CHUNK_BYTES):
                early.extend(data)
                if len(early) > MAX_HEADER_BYTES:
                    return

        holding = asyncio.ensure_future(
            hold(self.access, verdict, ResourceKind.EGRESS, target, target)
        )
        watching = asyncio.ensure_future(watch())
        try:
            await asyncio.wait({holding, watching}, return_when=asyncio.FIRST_COMPLETED)
            # 이탈 · 초과가 승인과 같은 회차에 끝나도 이탈이다 — 터널을 열지 않는다
            if watching.done() or not holding.done():
                log.info("egress client left while held", agent=verdict.agent or "",
                         resource=ResourceKind.EGRESS.value, target=target)  # fmt: skip
                return None
            refused = holding.result()
        finally:
            for task in (holding, watching):
                task.cancel()
            await asyncio.gather(holding, watching, return_exceptions=True)
        if refused is not None:
            await _respond(writer, refused)
            return None
        return bytes(early)

    async def _admitted(self, writer: asyncio.StreamWriter, verdict: Verdict, target: str) -> bool:
        fields = {
            "agent": verdict.agent or "",
            "resource": ResourceKind.EGRESS.value,
            "target": target,
            "decision": verdict.decision,
            "decision_source": verdict.source.value,
            "decided_by": verdict.decided_by,
        }
        if verdict.allowed:
            log.info("egress allowed", **fields)
            return True
        if verdict.source is DecisionSource.UNREACHABLE:
            log.warning("egress undecidable", error_code="ACC_002", **fields)
            await _respond(writer, refusal(503, ErrorCode.ACC_002, "access registry unreachable"))
            return False
        if verdict.agent is None or verdict.decided_by == UNKNOWN_IDENTITY:
            log.warning("egress identity refused", **fields)
            await _respond(
                writer, refusal(407, ErrorCode.ACC_001, "proxy identity refused"), challenge=True
            )
            return False
        if self.mode is EgressMode.RECORD:
            log.warning("egress denied but recorded only", mode_egress="record", **fields)
            return True
        log.info("egress denied", error_code="ACC_001", **fields)
        await _respond(writer, refusal(403, ErrorCode.ACC_001, "egress destination denied"))
        return False

    async def _tunnel(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        verdict: Verdict,
        host: str,
        port: int,
        target: str,
        *,
        early: bytes = b"",
    ) -> None:
        try:
            addresses = await asyncio.wait_for(self.resolver(host, port), self.connect_timeout_s)
        except (OSError, TimeoutError):
            await _respond(writer, refusal(502, ErrorCode.NET_001, "destination did not resolve"))
            return
        chosen = self._reachable(addresses, target)
        if chosen is None:
            log.warning(
                "egress to a private address refused",
                agent=verdict.agent or "",
                resource=ResourceKind.EGRESS.value,
                target=target,
                error_code="ACC_001",
            )
            await _respond(
                writer, refusal(403, ErrorCode.ACC_001, "destination resolves to a private address")
            )
            return
        try:
            upstream_reader, upstream_writer = await asyncio.wait_for(
                self.opener(chosen, port), self.connect_timeout_s
            )
        except (OSError, TimeoutError):
            await _respond(writer, refusal(502, ErrorCode.NET_001, "destination unreachable"))
            return
        writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        await writer.drain()
        try:
            if early:
                upstream_writer.write(early)  # 보류 중 받은 바이트 (#1073)
                await upstream_writer.drain()
            await asyncio.gather(_pipe(reader, upstream_writer), _pipe(upstream_reader, writer))
        finally:
            with contextlib.suppress(ConnectionError, OSError):
                upstream_writer.close()

    def _reachable(self, addresses: list[str], target: str) -> str | None:
        """연결할 주소 — 사설 주소는 명시한 목적지만. 하나라도 사설이면 공개 주소만 고른다."""
        if target in self.private_destinations:
            return addresses[0] if addresses else None
        public = [a for a in addresses if is_public(a)]
        return public[0] if public else None


def _parse(head: bytes) -> tuple[str, str, dict[str, str]]:
    lines = head.decode("latin-1").split("\r\n")
    parts = lines[0].split(" ")
    method, authority = (parts[0], parts[1]) if len(parts) >= 3 else ("", "")
    headers: dict[str, str] = {}
    for line in lines[1:]:
        name, sep, value = line.partition(":")
        if sep:
            headers[name.strip().lower()] = value.strip()
    return method.upper(), authority, headers


def _split_authority(authority: str) -> tuple[str, int]:
    if authority.startswith("["):
        host, _, rest = authority[1:].partition("]")
        port = rest.removeprefix(":")
    else:
        host, _, port = authority.rpartition(":")
    number = int(port)
    if not host or not 0 < number < 65536:
        raise ValueError(authority)
    return host, number


def _credential(headers: dict[str, str]) -> str:
    credential = _presented(headers)
    # 레지스트리가 400 으로 거절할 길이 — 자격 없음과 같이 묻지 않고 407 (#775)
    return credential if len(credential) <= MAX_CREDENTIAL_CHARS else ""


def _presented(headers: dict[str, str]) -> str:
    value = headers.get("proxy-authorization", "")
    scheme, _, token = value.partition(" ")
    if scheme.lower() == "bearer":
        return token.strip()
    if scheme.lower() == "basic":
        try:
            decoded = base64.b64decode(token.strip(), validate=True).decode("utf-8")
        except (ValueError, UnicodeDecodeError):
            return ""
        return decoded.partition(":")[2]
    return ""


async def _respond(
    writer: asyncio.StreamWriter, refused: Refusal, *, challenge: bool = False
) -> None:
    status, err = refused
    body = json.dumps(refusal_body(err)).encode()
    reason = {400: "Bad Request", 403: "Forbidden", 405: "Method Not Allowed",
              407: "Proxy Authentication Required", 431: "Request Header Fields Too Large",
              502: "Bad Gateway", 503: "Service Unavailable"}.get(status, "Error")  # fmt: skip
    head = [f"HTTP/1.1 {status} {reason}", "content-type: application/json",
            f"content-length: {len(body)}", "connection: close"]  # fmt: skip
    if challenge:
        head.append('proxy-authenticate: Basic realm="aaestro-egress"')
    writer.write(("\r\n".join(head) + "\r\n\r\n").encode() + body)
    with contextlib.suppress(ConnectionError, OSError):
        await writer.drain()


async def _pipe(source: asyncio.StreamReader, sink: asyncio.StreamWriter) -> None:
    try:
        while data := await source.read(PIPE_CHUNK_BYTES):
            sink.write(data)
            await sink.drain()
    except (ConnectionError, OSError):
        return
    finally:
        with contextlib.suppress(ConnectionError, OSError, RuntimeError):
            if sink.can_write_eof():
                sink.write_eof()


__all__ = [
    "ConnectProxy",
    "Decider",
    "EgressMode",
    "Refusal",
    "ascii_host",
    "hold",
    "is_public",
    "refusal",
    "refusal_body",
    "relayed",
    "resolve",
    "with_ascii_host",
]
