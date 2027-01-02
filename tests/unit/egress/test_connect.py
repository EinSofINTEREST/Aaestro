"""CONNECT tunnels decided per destination (#293)."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json

import pytest
import structlog.testing

from aaestro.access.baselines import declared_egress_target
from aaestro.access.client import AskOutcome, DecisionSource, Verdict
from aaestro.access.model import MAX_CREDENTIAL_CHARS, MAX_TARGET_CHARS, AskStatus
from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.egress.connect import (
    ConnectProxy,
    EgressMode,
    is_public,
)
from tests.fixtures.keys import RESEARCHER

PUBLIC = "93.184.216.34"


class Registry:
    """판정 대역 — 받은 (신원, 목적지) 를 기록한다."""

    def __init__(self) -> None:
        self.allowed: set[str] = {"api.search.example.com"}
        self.identities = {"cred-researcher": RESEARCHER}
        self.down = False
        self.asking: set[str] = set()  # 운영자가 ask 로 지정한 허용 대상 (#1071)
        self.asked: list[tuple[str, str]] = []
        self.kinds: list[str] = []
        # 보류 (#1073) — 보류 id 는 대상 그대로다
        self.held: list[tuple[str, str, str, str]] = []  # (agent, kind, target, summary)
        self.hold_down = False  # 보류 기록을 만들지 못한다 (ACC_002)
        self.outcomes: dict[str, AskOutcome] = {}  # 대상 → 결말, 없으면 승인
        self.gates: dict[str, asyncio.Event] = {}  # 대상 → 결말을 내기 전에 기다릴 이벤트
        self.cancelled: list[str] = []
        # 보류마다 실린 주장 (호출자, 태스크 id) — 태스크 id 가 없으면 None (#1074)
        self.claims: list[tuple[str | None, str] | None] = []
        self.remembered: set[str] = set()  # 승인 기억으로 곧바로 승인할 대상 (#1074)

    async def create_pending(
        self,
        agent,
        kind,
        target,
        summary,
        claimed_task_id=None,
        claimed_caller=None,
    ):
        if self.hold_down:
            raise AaestroError(
                category=ErrorCategory.NETWORK,
                code=ErrorCode.ACC_002,
                message="down",
                retryable=True,
            )
        self.held.append((agent, kind.value, target, summary))
        self.claims.append(None if claimed_task_id is None else (claimed_caller, claimed_task_id))
        remembered = claimed_task_id is not None and target in self.remembered
        return target, 0.0, AskStatus.APPROVED if remembered else AskStatus.PENDING

    async def await_decision(self, pending_id) -> AskOutcome:
        gate = self.gates.get(pending_id)
        try:
            if gate is not None:
                await gate.wait()
        except asyncio.CancelledError:
            self.cancelled.append(pending_id)
            raise
        return self.outcomes.get(pending_id, AskOutcome(AskStatus.APPROVED))

    async def decide(self, credential, kind, target, mode=None) -> Verdict:
        self.asked.append((credential, target))
        self.kinds.append(kind)
        if self.down:
            return Verdict(None, False, "unreachable", DecisionSource.UNREACHABLE)
        agent = self.identities.get(credential)
        if agent is None:
            return Verdict(None, False, "unknown-identity", DecisionSource.FRESH)
        if target in self.asking:
            return Verdict(agent, False, "operator", DecisionSource.FRESH, asked=True)
        return Verdict(agent, target in self.allowed, "declaration", DecisionSource.FRESH)


@contextlib.asynccontextmanager
async def running(proxy: ConnectProxy):
    server = await asyncio.start_server(proxy.handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    async with server:
        yield port


@contextlib.asynccontextmanager
async def echo_upstream():
    async def echo(reader, writer):
        while data := await reader.read(1024):
            writer.write(data.upper())
            await writer.drain()
        writer.close()

    server = await asyncio.start_server(echo, "127.0.0.1", 0)
    async with server:
        yield server.sockets[0].getsockname()[1]


def basic(user: str, password: str) -> str:
    return "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()


async def connect(port: int, authority: str, auth: str | None = None, method: str = "CONNECT"):
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    lines = [f"{method} {authority} HTTP/1.1", f"Host: {authority}"]
    if auth:
        lines.append(f"Proxy-Authorization: {auth}")
    writer.write(("\r\n".join(lines) + "\r\n\r\n").encode())
    await writer.drain()
    head = await reader.readuntil(b"\r\n\r\n")
    status = int(head.split(b" ")[1])
    text = head.decode()
    if status != 200:
        length = next(
            int(line.split(":", 1)[1])
            for line in text.split("\r\n")
            if line.lower().startswith("content-length")
        )
        text += (await reader.readexactly(length)).decode()
    return status, text, reader, writer


def proxy_for(registry: Registry, upstream_port: int, **options) -> tuple[ConnectProxy, list]:
    opened: list[tuple[str, int]] = []
    addresses = options.pop("addresses", [PUBLIC])

    async def resolver(host, port):
        return addresses

    async def opener(host, port):
        opened.append((host, port))
        return await asyncio.open_connection("127.0.0.1", upstream_port)

    return ConnectProxy(access=registry, resolver=resolver, opener=opener, **options), opened


# --- 판정 ----------------------------------------------------------------------------


async def test_an_allowed_destination_gets_a_tunnel_to_the_checked_address():
    registry = Registry()
    async with echo_upstream() as upstream:
        proxy, opened = proxy_for(registry, upstream)
        async with running(proxy) as port:
            status, _, reader, writer = await connect(
                port, "api.search.example.com:443", basic("researcher", "cred-researcher")
            )
            writer.write(b"hello")
            await writer.drain()
            echoed = await reader.readexactly(5)
            writer.close()

    assert status == 200 and echoed == b"HELLO"
    assert registry.asked == [("cred-researcher", "api.search.example.com")], "443 은 이름에서 뺀다"
    assert opened == [(PUBLIC, 443)], "판정한 이름을 다시 풀지 않고 확인한 주소로 연결해야 한다"


async def test_a_denied_destination_is_refused_with_acc_001():
    registry = Registry()
    async with echo_upstream() as upstream:
        proxy, opened = proxy_for(registry, upstream)
        async with running(proxy) as port:
            status, head, _, writer = await connect(
                port, "evil.example.com:443", basic("researcher", "cred-researcher")
            )
            writer.close()

    assert status == 403 and json.loads(head.split("\r\n\r\n", 1)[1])["error"]["code"] == "ACC_001"
    assert opened == [], "거부했는데 목적지에 연결했다"


async def held_connect(registry: Registry) -> tuple[int, str, list, list]:
    """``api.search.example.com`` 을 ask 로 두고 CONNECT 한다 (#1073)."""
    registry.asking.add("api.search.example.com")
    async with echo_upstream() as upstream:
        proxy, opened = proxy_for(registry, upstream)
        async with running(proxy) as port:
            with structlog.testing.capture_logs() as logs:
                status, head, _, writer = await connect(
                    port, "api.search.example.com:443", basic("researcher", "cred-researcher")
                )
            writer.close()
    return status, head, opened, logs


async def test_an_approved_asked_destination_gets_its_tunnel():
    registry = Registry()
    status, _, opened, logs = await held_connect(registry)

    assert status == 200 and opened == [(PUBLIC, 443)]
    assert registry.held == [
        (RESEARCHER, "egress", "api.search.example.com", "api.search.example.com")
    ]
    [settled] = [entry for entry in logs if entry["event"] == "access ask settled"]
    assert settled["status"] == "approved" and settled["decision"] == "ask"
    assert settled["pending_id"] == "api.search.example.com" and "duration_ms" in settled
    assert registry.claims == [None], "CONNECT 터널이 승인 기억의 태스크 id 를 실었다 (#1074)"


@pytest.mark.parametrize(
    ("outcome", "status", "code", "phrase"),
    [
        (AskOutcome(AskStatus.DENIED, "not today"), 403, "ACC_001", "denied by an operator"),
        (AskOutcome(AskStatus.EXPIRED), 403, "ACC_001", "expired"),
        (AskOutcome(AskStatus.DENIED, decided=False), 403, "ACC_001", "no decision"),
        (None, 503, "ACC_002", "could not hold"),
    ],
)
async def test_an_asked_destination_without_approval_gets_no_tunnel(outcome, status, code, phrase):
    registry = Registry()
    if outcome is None:
        registry.hold_down = True
    else:
        registry.outcomes["api.search.example.com"] = outcome
    got, head, opened, _ = await held_connect(registry)

    error = json.loads(head.split("\r\n\r\n", 1)[1])["error"]
    assert (got, error["code"]) == (status, code) and phrase in error["message"]
    assert opened == [], "승인되지 않은 목적지에 연결했다"
    if outcome is not None and outcome.reason:
        assert outcome.reason in error["message"], "운영자 사유가 거절에 실리지 않았다"


async def test_nothing_is_answered_while_the_destination_is_held():
    registry = Registry()
    registry.asking.add("api.search.example.com")
    registry.gates["api.search.example.com"] = gate = asyncio.Event()
    async with echo_upstream() as upstream:
        proxy, opened = proxy_for(registry, upstream)
        async with running(proxy) as port:
            pending = asyncio.ensure_future(
                connect(port, "api.search.example.com:443", basic("researcher", "cred-researcher"))
            )
            for _ in range(500):
                if registry.held:
                    break
                await asyncio.sleep(0.01)
            await asyncio.sleep(0.05)
            assert not pending.done() and opened == [], "보류 중에 응답했다"
            gate.set()
            status, _, _, writer = await pending
            writer.close()

    assert status == 200 and opened == [(PUBLIC, 443)]


async def test_a_client_that_leaves_while_held_ends_the_wait():
    registry = Registry()
    registry.asking.add("api.search.example.com")
    registry.gates["api.search.example.com"] = gate = asyncio.Event()  # 결정이 오지 않는다
    async with echo_upstream() as upstream:
        proxy, opened = proxy_for(registry, upstream)
        async with running(proxy) as port:
            try:
                reader, writer = await asyncio.open_connection("127.0.0.1", port)
                auth = basic("researcher", "cred-researcher")
                writer.write(
                    f"CONNECT api.search.example.com:443 HTTP/1.1\r\nProxy-Authorization: {auth}"
                    "\r\n\r\n".encode()
                )
                await writer.drain()
                for _ in range(500):
                    if registry.held:
                        break
                    await asyncio.sleep(0.01)
                writer.close()
                for _ in range(200):
                    if registry.cancelled:
                        break
                    await asyncio.sleep(0.01)
                assert registry.cancelled == ["api.search.example.com"], "끊긴 뒤에도 대기가 남았다"
            finally:
                gate.set()  # 고치기 전 코드에서도 서버 종료가 끝나게

    assert opened == []
    assert asyncio.all_tasks() == {asyncio.current_task()}, "대기 태스크가 남았다"


async def test_a_client_gone_in_the_same_turn_as_the_approval_gets_no_tunnel():
    registry = Registry()
    registry.asking.add("api.search.example.com")
    proxy, opened = proxy_for(registry, 0)
    verdict = await registry.decide("cred-researcher", None, "api.search.example.com")
    reader = asyncio.StreamReader()
    reader.feed_eof()  # 승인 (게이트 없음) 과 EOF 가 같은 회차에 끝난다

    early = await proxy._held(reader, None, verdict, "api.search.example.com")

    assert early is None and opened == [], "끊긴 클라이언트에 터널을 열려 했다"


async def test_bytes_sent_while_held_reach_the_destination_first():
    registry = Registry()
    registry.asking.add("api.search.example.com")
    registry.gates["api.search.example.com"] = gate = asyncio.Event()
    async with echo_upstream() as upstream:
        proxy, _ = proxy_for(registry, upstream)
        async with running(proxy) as port:
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            auth = basic("researcher", "cred-researcher")
            writer.write(
                f"CONNECT api.search.example.com:443 HTTP/1.1\r\nProxy-Authorization: {auth}"
                "\r\n\r\nhello".encode()
            )
            await writer.drain()
            for _ in range(500):
                if registry.held:
                    break
                await asyncio.sleep(0.01)
            await asyncio.sleep(0.05)
            gate.set()
            head = await reader.readuntil(b"\r\n\r\n")
            echoed = await reader.readexactly(5)
            writer.close()

    assert head.startswith(b"HTTP/1.1 200") and echoed == b"HELLO"


async def test_record_mode_lets_a_denied_destination_through():
    registry = Registry()
    async with echo_upstream() as upstream:
        proxy, opened = proxy_for(registry, upstream, mode=EgressMode.RECORD)
        async with running(proxy) as port:
            status, _, _, writer = await connect(
                port, "evil.example.com:8443", basic("researcher", "cred-researcher")
            )
            writer.close()

    assert status == 200 and opened == [(PUBLIC, 8443)]
    assert registry.asked[-1][1] == "evil.example.com:8443"


async def test_record_mode_lets_an_asked_destination_through_and_logs_ask():
    """기록 모드는 거부도 통과시킨다 — ask 도 거부와 같이 기록만 한다 (#1071)."""
    registry = Registry()
    registry.asking.add("api.search.example.com")
    async with echo_upstream() as upstream:
        proxy, opened = proxy_for(registry, upstream, mode=EgressMode.RECORD)
        async with running(proxy) as port:
            with structlog.testing.capture_logs() as logs:
                status, _, _, writer = await connect(
                    port, "api.search.example.com:443", basic("researcher", "cred-researcher")
                )
            writer.close()

    assert status == 200 and opened == [(PUBLIC, 443)]
    [recorded] = [entry for entry in logs if entry["event"] == "egress denied but recorded only"]
    assert recorded["decision"] == "ask"


@pytest.mark.parametrize("mode", list(EgressMode))
async def test_an_unknown_identity_is_refused_even_in_record_mode(mode):
    registry = Registry()
    async with echo_upstream() as upstream:
        proxy, opened = proxy_for(registry, upstream, mode=mode)
        async with running(proxy) as port:
            status, head, _, writer = await connect(
                port, "api.search.example.com:443", basic("researcher", "stolen")
            )
            writer.close()

    assert status == 407 and "proxy-authenticate" in head.lower()
    assert opened == []


async def test_an_undecidable_destination_is_refused_as_retryable():
    registry = Registry()
    registry.down = True
    async with echo_upstream() as upstream:
        proxy, _ = proxy_for(registry, upstream, mode=EgressMode.RECORD)
        async with running(proxy) as port:
            status, head, _, writer = await connect(
                port, "api.search.example.com:443", basic("researcher", "cred-researcher")
            )
            writer.close()

    assert status == 503 and json.loads(head.split("\r\n\r\n", 1)[1])["error"]["code"] == "ACC_002"


@pytest.mark.parametrize(
    ("auth", "method", "authority", "expected"),
    [
        (None, "CONNECT", "api.search.example.com:443", 407),
        ("Bearer cred-researcher", "CONNECT", "api.search.example.com:443", 200),
        ("Basic !!!", "CONNECT", "api.search.example.com:443", 407),
        (basic("researcher", "cred-researcher"), "GET", "http://api.search.example.com/", 405),
        (basic("researcher", "cred-researcher"), "CONNECT", "no-port", 400),
    ],
)
async def test_requests_the_proxy_does_not_serve(auth, method, authority, expected):
    registry = Registry()
    async with echo_upstream() as upstream:
        proxy, _ = proxy_for(registry, upstream)
        async with running(proxy) as port:
            status, _, _, writer = await connect(port, authority, auth, method)
            writer.close()

    assert status == expected


@pytest.mark.parametrize("scheme", ["bearer", "basic"])
async def test_an_overlong_credential_is_refused_without_asking_the_registry(scheme):
    """레지스트리가 400 으로 거절할 길이는 묻지 않는다 — 상한 그대로는 묻는다 (#775)."""

    def auth(credential: str) -> str:
        return f"Bearer {credential}" if scheme == "bearer" else basic("researcher", credential)

    registry = Registry()
    async with echo_upstream() as upstream:
        proxy, opened = proxy_for(registry, upstream)
        async with running(proxy) as port:
            at_limit = "x" * MAX_CREDENTIAL_CHARS
            status, _, _, writer = await connect(port, "api.search.example.com:443", auth(at_limit))
            writer.close()
            assert status == 407 and registry.asked == [(at_limit, "api.search.example.com")]

            registry.asked.clear()
            over = "x" * (MAX_CREDENTIAL_CHARS + 1)
            status, head, _, writer = await connect(port, "api.search.example.com:443", auth(over))
            writer.close()

    assert status == 407 and "proxy-authenticate" in head.lower()
    assert registry.asked == [], "상한을 넘는 자격으로 레지스트리를 불렀다"
    assert opened == []


@pytest.mark.parametrize(
    "host",
    [
        "a." * (MAX_TARGET_CHARS // 2) + "a",  # 레이블은 짧다 — 전체 길이만 어긴다
        "a." * 300 + "example.com",
        "a\x7fb.com",
        "a\u202eb.com",
        "a\ue000b.com",
    ],
    ids=["over", "long", "del", "bidi-cf", "private-use-co"],  # fmt: skip
)
async def test_a_malformed_target_is_refused_without_asking_the_registry(host):
    """레지스트리가 400 으로 거절할 대상은 묻지 않고 400 — 모르는 자격으로도 같다 (#790)."""
    registry = Registry()
    async with echo_upstream() as upstream:
        proxy, opened = proxy_for(registry, upstream)
        async with running(proxy) as port:
            status, body, _, writer = await connect(port, f"{host}:443", "Bearer cred-researcher")
            writer.close()
            unknown, _, _, writer = await connect(port, f"{host}:443", "Bearer nobody")
            writer.close()

    assert status == 400 and unknown == 400
    assert "VAL_002" in body
    assert registry.asked == [] and opened == []


@pytest.mark.parametrize(
    ("authority", "why"),
    [("a." * 253 + "aa:8443", "host 는 짧아도 포트를 붙인 대상이 넘친다"), (".:443", "빈 대상")],
    ids=["port-overflow", "empty"],
)
async def test_the_target_not_the_host_is_checked_before_the_credential(authority, why):
    """검사 대상은 판정에 쓰는 ``egress_target`` 이고, 자격 확인 (407) 보다 앞이다 (#790)."""
    registry = Registry()
    async with echo_upstream() as upstream:
        proxy, _ = proxy_for(registry, upstream)
        async with running(proxy) as port:
            status, body, _, writer = await connect(port, authority)  # 자격 없음
            writer.close()

    assert status == 400 and "VAL_002" in body, why
    assert registry.asked == []


@pytest.mark.parametrize(
    "host",
    ["a" * 64 + ".example.com", "a..b.example.com", "api.example.com..", "é" * 60 + ".example.com"],
    ids=["long-label", "empty-label", "two-end-dots", "non-ascii"],
)
async def test_an_unencodable_host_is_refused_without_the_registry_or_a_connection(host):
    """해석 전에 ``UnicodeError`` 가 나는 이름 (#1249) — 응답 없이 끊기지 않고 400 이다."""
    registry = Registry()
    registry.allowed.add(host.rstrip("."))
    opened: list[str] = []

    async def opener(address, port):
        opened.append(address)
        raise OSError

    # 해석기는 진짜다 — 판정이 어긋나면 getaddrinfo 가 인코딩에서 던져 응답이 오지 않는다
    async with running(ConnectProxy(access=registry, opener=opener)) as port:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        request = (
            f"CONNECT {host}:443 HTTP/1.1\r\nProxy-Authorization: Bearer cred-researcher\r\n\r\n"
        )
        with structlog.testing.capture_logs() as logs:
            writer.write(request.encode("latin-1"))
            answer = (await reader.read()).decode()
        writer.close()

    assert answer.startswith("HTTP/1.1 400 ") and "VAL_002" in answer
    assert registry.asked == [] and opened == []
    assert [e["event"] for e in logs] == ["egress target malformed"]
    assert host not in answer + str(logs)


@pytest.mark.parametrize(
    ("authority", "target"),
    [
        ("a" * 63 + ".example.com:443", "a" * 63 + ".example.com"),
        ("api.example.com.:443", "api.example.com"),
        ("xn--bcher-kva.example:443", "xn--bcher-kva.example"),
        ("93.184.216.34:8443", "93.184.216.34:8443"),
        ("[2606:2800:220:1::1]:443", "2606:2800:220:1::1"),
        # 레지스트리가 선언 · 규칙과 같은 이름으로 판정한다 (#1312)
        ("evªil.example:443", "evail.example"),
        ("1572395042:443", "93.184.216.34"),
        ("0x5DB8D822:8443", "93.184.216.34:8443"),
        ("0135.0270.0330.042:443", "93.184.216.34"),
        ("[2606:2800:220:1:0:0::1]:443", "2606:2800:220:1::1"),
        ("1.2.3.4.example:443", "1.2.3.4.example"),
        ("[2606:2800:220:1::1]:8443", "[2606:2800:220:1::1]:8443"),
        ("2606:2800:220:1::1:8443", "[2606:2800:220:1::1]:8443"),  # 대괄호 없이 보내는 클라이언트
        ("[::ffff:93.184.216.34]:443", "93.184.216.34"),
        ("[2606:2800:220:1::1%0]:443", "2606:2800:220:1::1"),
    ],
    ids=[
        "63-label",
        "end-dot",
        "punycode",
        "ipv4-port",
        "ipv6",
        "compat-letter",
        "decimal",
        "hex",
        "octal",
        "long-ipv6",
        "name-like-address",
        "ipv6-port",
        "bare-ipv6-port",
        "mapped",
        "global-zone",
    ],
)
async def test_an_encodable_host_is_still_decided_and_tunnelled(authority, target):
    registry = Registry()
    assert declared_egress_target(target) == target  # 로그 · 표시에서 옮겨 적은 회수가 걸린다
    registry.allowed.add(target)
    async with echo_upstream() as upstream:
        proxy, opened = proxy_for(registry, upstream)
        async with running(proxy) as port:
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            auth = "Proxy-Authorization: Bearer cred-researcher"
            writer.write(f"CONNECT {authority} HTTP/1.1\r\n{auth}\r\n\r\n".encode("latin-1"))
            answer = await reader.readuntil(b"\r\n\r\n")
            writer.close()

    assert answer.startswith(b"HTTP/1.1 200 ")
    assert registry.asked == [("cred-researcher", target)] and len(opened) == 1


@pytest.mark.parametrize(
    ("host", "status", "asked"),
    [
        ("한글.example", 400, []),  # 풀린 글자에 제어 문자가 섞여 target 규칙에 걸린다
        # 다른 이름으로 판정된다
        ("bücher.example", 403, ["bã¼cher.example".encode("idna").decode()]),
    ],
)
async def test_a_utf8_host_is_never_taken_for_the_name_it_spells(host, status, asked):
    """헤더는 latin-1 로 풀린다 — CONNECT 의 비ASCII 이름은 ``xn--`` 로 보내야 한다 (#1249)."""
    registry = Registry()
    registry.allowed |= {host, host.encode("idna").decode()}
    async with echo_upstream() as upstream:
        proxy, opened = proxy_for(registry, upstream)
        async with running(proxy) as port:
            answered, _, _, writer = await connect(port, f"{host}:443", "Bearer cred-researcher")
            writer.close()

    assert answered == status
    assert [target for _, target in registry.asked] == asked
    assert opened == []


@pytest.mark.parametrize(
    "authority",
    [
        "93.184\xad.216.34:443",  # 서식 문자가 지워지면 주소다
        "[2001:db8::1%\xad0]:443",
        "93.184.216.34.:443",  # 판정은 주소인데 해석기는 DNS 이름으로 묻는다
        "1572395042.:443",
        "0x5db8d822.:8443",
        "evil.example:8443:443",  # ``evil.example:8443`` 의 허용을 빌린다
        "evil.example/x:443",
        "[v1.a:b]:443",
        "[::1]443",
        "evil.example:4_43",
        "evil.example:+443",
        "evil.example:\xa0443",
    ],
)
async def test_an_authority_that_is_not_a_host_and_port_is_never_decided(authority):
    registry = Registry()
    async with running(ConnectProxy(access=registry)) as port:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        auth = "Proxy-Authorization: Bearer cred-researcher"
        writer.write(f"CONNECT {authority} HTTP/1.1\r\n{auth}\r\n\r\n".encode("latin-1"))
        answer = (await reader.read()).decode()
        writer.close()

    assert answer.startswith("HTTP/1.1 400 ") and "VAL_002" in answer
    assert registry.asked == []


@pytest.mark.parametrize("host", ["evªil.example", "ev\xadail.example", "a´b.example"])
async def test_the_recorded_name_is_the_one_connected_to(host):
    """로그가 선언할 이름을 말한다 — 지워지는 글자 · 공백이 드는 이름은 400 이다 (#1312)."""
    registry = Registry()
    resolved: list[str] = []

    async def resolver(name, port):
        resolved.append(name)
        return []

    proxy = ConnectProxy(access=registry, mode=EgressMode.RECORD, resolver=resolver)
    async with running(proxy) as port:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        auth = "Proxy-Authorization: Bearer cred-researcher"
        with structlog.testing.capture_logs() as logs:
            writer.write(f"CONNECT {host}:443 HTTP/1.1\r\n{auth}\r\n\r\n".encode("latin-1"))
            answer = (await reader.read()).decode()
        writer.close()

    named = ["evail.example"] if "ª" in host else []
    assert [e["target"] for e in logs if e["event"] == "egress denied but recorded only"] == named
    assert resolved == named
    assert answer.startswith("HTTP/1.1 400 ") is not bool(named)


# --- 사설 주소 --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "address",
    ["10.0.0.5", "127.0.0.1", "169.254.169.254", "::1", "fd00::1", "64:ff9b::7f00:1"],
)
async def test_an_allowed_name_that_resolves_to_a_private_address_is_refused(address):
    """허용된 이름이 사설 주소로 풀리면 프록시가 에이전트 대신 내부망에 닿는다 (DNS rebinding)."""
    registry = Registry()
    async with echo_upstream() as upstream:
        proxy, opened = proxy_for(registry, upstream, addresses=[address])
        async with running(proxy) as port:
            status, _, _, writer = await connect(
                port, "api.search.example.com:443", basic("researcher", "cred-researcher")
            )
            writer.close()

    assert status == 403 and opened == []


async def test_a_listed_private_destination_is_reachable():
    registry = Registry()
    registry.allowed.add("fake-provider:8000")
    async with echo_upstream() as upstream:
        proxy, opened = proxy_for(
            registry,
            upstream,
            addresses=["172.18.0.4"],
            private_destinations={"fake-provider:8000"},
        )
        async with running(proxy) as port:
            status, _, _, writer = await connect(
                port, "fake-provider:8000", basic("researcher", "cred-researcher")
            )
            writer.close()

    assert status == 200 and opened == [("172.18.0.4", 8000)]


def test_public_addresses_are_told_apart():
    assert is_public(PUBLIC) and is_public("2606:4700::1111")
    assert not any(is_public(a) for a in ["10.1.2.3", "192.168.0.1", "100.64.0.1", "0.0.0.0"])  # noqa: S104


def test_an_address_with_an_ipv4_inside_is_judged_by_the_ipv4():
    """NAT64 게이트웨이가 ``64:ff9b::a.b.c.d`` 를 ``a.b.c.d`` 로 보낸다 (#1312)."""
    assert is_public("64:ff9b::8.8.8.8") and is_public("::ffff:8.8.8.8")
    for inside in ["127.0.0.1", "10.0.0.5", "169.254.169.254", "100.64.0.1", "224.0.0.1"]:
        assert not is_public(f"64:ff9b::{inside}"), inside
        assert not is_public(f"::ffff:{inside}"), inside
    # 6to4 · Teredo · 지역용 NAT64 대역은 안의 주소와 무관하게 공개 대역이 아니다
    assert not any(is_public(a) for a in ["2002:7f00:1::", "2001:0:1::1", "64:ff9b:1::7f00:1"])


# --- 예약 이름 (#361 리뷰) -----------------------------------------------------------


@pytest.mark.parametrize(
    "authority",
    [
        "openai-compat.invalid:443",
        "OpenAI-Compat.INVALID:443",
        "openai-compat.invalid.:443",
        "anything.invalid:8443",
        "invalid:443",
    ],
)
async def test_a_reserved_invalid_name_is_refused_before_any_decision(authority):
    """provider 의 합성 논리 호스트는 선언 목적지에 있다 — 판정에 맡기면 allow 다.

    열리지 않는 근거가 "리졸버가 못 푼다" 뿐이어서는 안 된다: 묻지도 풀지도 않고 거절한다.
    """
    registry = Registry()
    # provider 를 선언한 에이전트의 baseline 에는 이 이름이 있다
    registry.allowed.update({"openai-compat.invalid", "anything.invalid:8443", "invalid"})
    resolved: list[str] = []

    async def resolver(host, port):
        resolved.append(host)
        return [PUBLIC]

    async with echo_upstream() as upstream:
        proxy, opened = proxy_for(registry, upstream)
        proxy.resolver = resolver
        async with running(proxy) as port:
            status, head, _, writer = await connect(
                port, authority, basic("researcher", "cred-researcher")
            )
            writer.close()

    assert status == 403 and json.loads(head.split("\r\n\r\n", 1)[1])["error"]["code"] == "ACC_001"
    assert registry.asked == [], "판정 전에 거절해야 한다"
    assert resolved == [] and opened == []


@pytest.mark.parametrize("authority", ["x.invªlid:443", "x.INVªLID.:8443"])
async def test_a_name_that_resolves_as_a_reserved_one_is_refused_before_any_decision(authority):
    """해석기가 찾는 이름은 ``x.invalid`` 다 — 적힌 표기로 보면 검사를 지난다 (#1301)."""
    registry = Registry()
    async with echo_upstream() as upstream:
        proxy, opened = proxy_for(registry, upstream)
        async with running(proxy) as port:
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            auth = "Proxy-Authorization: Bearer cred-researcher"
            # connect() 는 UTF-8 로 보낸다 — 프록시가 읽는 latin-1 로 보내야 그 글자가 닿는다
            writer.write(f"CONNECT {authority} HTTP/1.1\r\n{auth}\r\n\r\n".encode("latin-1"))
            answer = (await reader.read()).decode()
            writer.close()

    assert answer.startswith("HTTP/1.1 403 ") and "destination is a reserved name" in answer
    assert registry.asked == [] and opened == []


@pytest.mark.parametrize("host", ["x.inv\\097lid", "ev\\105l.example"])
@pytest.mark.parametrize("mode", list(EgressMode))
async def test_a_host_with_a_dns_escape_is_refused_before_any_decision(host, mode):
    """해석기가 ``\\DDD`` 를 풀어 판정한 것과 다른 이름을 찾는다 (#1301)."""
    registry = Registry()
    registry.allowed.add(host)
    async with echo_upstream() as upstream:
        proxy, opened = proxy_for(registry, upstream, mode=mode)
        async with running(proxy) as port:
            status, body, _, writer = await connect(port, f"{host}:443", "Bearer cred-researcher")
            writer.close()

    assert status == 400 and "VAL_002" in body
    assert registry.asked == [] and opened == []


async def test_a_reserved_name_is_refused_in_record_mode_too():
    """기록 모드는 선언 밖 호출을 드러내려는 것이다 — 목적지가 될 수 없는 이름을 열 이유는 없다."""
    registry = Registry()
    async with echo_upstream() as upstream:
        proxy, opened = proxy_for(registry, upstream, mode=EgressMode.RECORD)
        async with running(proxy) as port:
            status, _, _, writer = await connect(
                port, "openai-compat.invalid:443", basic("researcher", "cred-researcher")
            )
            writer.close()

    assert status == 403 and opened == []


async def test_a_name_that_only_contains_invalid_is_an_ordinary_destination():
    """과잉 거절도 결함이다 — TLD 가 아니면 예약 이름이 아니다."""
    registry = Registry()
    registry.allowed.update({"invalid.example.com", "notinvalid"})
    async with echo_upstream() as upstream:
        proxy, opened = proxy_for(registry, upstream)
        async with running(proxy) as port:
            for authority in ("invalid.example.com:443", "notinvalid:443"):
                status, _, _, writer = await connect(
                    port, authority, basic("researcher", "cred-researcher")
                )
                writer.close()
                assert status == 200, authority

    assert len(opened) == 2
