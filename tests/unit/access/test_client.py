"""The enforcement point's decision cache — invalidation and registry outages (#278)."""

from __future__ import annotations

import asyncio
import contextlib
import json
from typing import Any

import httpx
import pytest

from aaestro.access.client import DEPLOYMENT_UNREPORTED, AccessClient, DecisionSource
from aaestro.access.model import Mode, ResourceKind
from aaestro.access.steward import PermissionAgent
from aaestro.agentd.delivery import ResponseDelivery
from aaestro.core.errors import AaestroError
from aaestro.observability.metrics import Metrics
from aaestro.protocols.a2a.tickets import TicketSource
from tests.fixtures.builders import make_task
from tests.fixtures.waiting import until

SPACE = "group:research:knowledge"


class FakeRegistry:
    """레지스트리 대역 — 답과 버전을 바꾸고, 멈추고, 받은 요청을 센다."""

    def __init__(self) -> None:
        self.version = 1
        self.allowed = True
        self.answer: str | None = None  # 설정하면 decision 을 이 값으로 답한다 (ask, 모르는 값)
        self.valid_until: float | None = None
        self.agent: str | None = "worker"
        self.deployment: str | None = "dep-1"
        self.sends_deployment = True  # False 면 이 필드가 없는 옛 레지스트리처럼 답한다
        self.sidecars: Any = None  # None 이면 `sidecars` 키가 없는 옛 레지스트리 (#889)
        self.down = False
        self.feed_down = False
        self.status: int | None = None  # 설정하면 모든 요청에 이 상태로 답한다
        self.override: str | None = None  # 설정하면 판정 · 신원 · run 요청에 이 원문으로 200 답한다
        self.feed_override: str | None = None  # 설정하면 변경 알림에 이 원문으로 200 답한다
        self.calls: list[str] = []
        self.changed = asyncio.Event()

    def move(self) -> None:
        self.version += 1
        self.changed.set()
        self.changed = asyncio.Event()

    async def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.calls.append(path)
        if self.down or (self.feed_down and path == "/v1/access/changes"):
            raise httpx.ConnectError("registry is down")
        if self.status is not None:
            return httpx.Response(self.status, json={"detail": "nope"})
        assert request.headers["authorization"] == "Bearer enforcer"
        if self.override is not None and path != "/v1/access/changes":
            return httpx.Response(200, content=self.override)
        if path == "/v1/access/changes" and self.feed_override is not None:
            return httpx.Response(200, content=self.feed_override)
        if path == "/v1/access/changes":
            after = int(request.url.params["after"])
            if self.version <= after:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self.changed.wait(), 0.05)
            return httpx.Response(200, json={"version": self.version})
        if path == "/v1/access/identities":
            body = {"agent": self.agent, "version": self.version}
            if self.sends_deployment:
                body["deployment_id"] = self.deployment
            if self.sidecars is not None:
                body["sidecars"] = self.sidecars
            return httpx.Response(200, json=body)
        body = json.loads(request.content)
        assert body["credential"] == "cred"
        return httpx.Response(
            200,
            json={
                "agent": self.agent,
                "decision": self.answer or ("allow" if self.allowed else "deny"),
                "decided_by": "declaration",
                "version": self.version,
                "valid_until": self.valid_until,
            },
        )

    def decisions(self) -> int:
        return self.calls.count("/v1/access/decisions")


class Clock:
    def __init__(self) -> None:
        self.now = 1_000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def registry() -> FakeRegistry:
    return FakeRegistry()


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
async def client(registry, clock):
    metrics = Metrics()

    async def no_sleep(_: float) -> None:
        await asyncio.sleep(0)

    found = AccessClient(
        base_url="http://cp",
        enforcer_token="enforcer",
        component="memory",
        http=httpx.AsyncClient(
            transport=httpx.MockTransport(registry.handle), base_url="http://cp"
        ),
        clock=clock,
        sleep=no_sleep,
        metrics=metrics,
    )
    yield found
    await found.aclose()


async def decide(client: AccessClient, mode: Mode = Mode.RO):
    return await client.decide("cred", ResourceKind.MEMORY, SPACE, mode)


@contextlib.asynccontextmanager
async def watching(client: AccessClient, registry: FakeRegistry):
    task = asyncio.create_task(client.watch())
    try:
        await until(lambda: client._feed_alive)  # noqa: SLF001
        yield task
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


# --- 캐시 ---------------------------------------------------------------------


async def test_a_decision_is_asked_once_and_then_served_from_the_cache(client, registry):
    first = await decide(client)
    second = await decide(client)

    assert (first.allowed, first.source) == (True, DecisionSource.FRESH)
    assert (second.allowed, second.source) == (True, DecisionSource.CACHE)
    assert registry.decisions() == 1


async def test_without_the_change_feed_a_cached_decision_is_rechecked_after_two_seconds(
    client, registry, clock
):
    await decide(client)
    registry.allowed = False
    clock.now += 1.9
    assert (await decide(client)).allowed, "재확인 주기 전에 다시 물었다"

    clock.now += 0.2

    assert not (await decide(client)).allowed
    assert registry.decisions() == 2


async def test_with_the_change_feed_a_change_drops_the_cache_at_once(client, registry, clock):
    async with watching(client, registry):
        await decide(client)
        clock.now += 60  # 알림이 살아 있으면 시간만으로는 다시 묻지 않는다
        assert (await decide(client)).source is DecisionSource.CACHE

        registry.allowed = False
        registry.move()
        await until(lambda: client._version == registry.version)  # noqa: SLF001

        assert not (await decide(client)).allowed
    assert (
        client.metrics.counter("aaestro_access_cache_invalidations_total")
        .labels(component="memory")
        ._value.get()
        == 1
    )


async def test_an_answer_older_than_the_last_notification_is_not_cached(client, registry):
    async with watching(client, registry):
        registry.version = 0  # 느린 판정 응답이 알림보다 옛 버전을 들고 온다

        assert (await decide(client)).source is DecisionSource.FRESH
        assert (await decide(client)).source is DecisionSource.FRESH


async def test_identities_are_cached_and_dropped_like_decisions(client, registry):
    async with watching(client, registry):
        assert await client.identify("cred") == ("worker", DecisionSource.FRESH)
        assert await client.identify("cred") == ("worker", DecisionSource.CACHE)

        registry.agent = None  # 해체로 신원 폐기
        registry.move()
        await until(lambda: client._version == registry.version)  # noqa: SLF001

        assert await client.identify("cred") == (None, DecisionSource.FRESH)


async def test_the_deployment_behind_an_identity_is_returned_and_cached(client, registry):
    """강제 지점이 그 배포의 사이드카 주소를 계산한다 (#476)."""
    async with watching(client, registry):
        assert await client.identify_deployment("cred") == (
            "worker",
            "dep-1",
            DecisionSource.FRESH,
        )
        assert await client.identify_deployment("cred") == (
            "worker",
            "dep-1",
            DecisionSource.CACHE,
        )
    assert registry.calls.count("/v1/access/identities") == 1


async def test_an_old_registry_without_a_deployment_id_key_is_marked_unreported(client, registry):
    """옛 응답에는 키 자체가 없다 — 표식으로 돌려준다 (null 과 다르다, 호환 경로는 쓰는 쪽)."""
    registry.sends_deployment = False

    agent, deployment, _ = await client.identify_deployment("cred")

    assert (agent, deployment) == ("worker", DEPLOYMENT_UNREPORTED)
    assert (await client.identify("cred"))[0] == "worker"


async def test_a_null_deployment_id_stays_none(client, registry):
    registry.deployment = None

    assert await client.identify_deployment("cred") == ("worker", None, DecisionSource.FRESH)


async def test_a_malformed_deployment_id_is_an_unreachable_answer(client, registry):
    registry.deployment = 7  # type: ignore[assignment]

    assert await client.identify_deployment("cred") == (None, None, DecisionSource.UNREACHABLE)


async def test_the_sidecar_hosts_behind_an_identity_are_returned(client, registry):
    """#889 — 사이드카 이름은 해시라 레지스트리가 표의 이름을 알린다."""
    registry.sidecars = {"browser": "aaestro-0123456789abcdef0123"}

    assert await client.identify_placement("cred") == (
        "worker",
        "dep-1",
        {"browser": "aaestro-0123456789abcdef0123"},
        DecisionSource.FRESH,
    )


async def test_an_old_registry_without_sidecars_reports_none(client, registry):
    _, _, sidecars, _ = await client.identify_placement("cred")

    assert sidecars is None


@pytest.mark.parametrize("sidecars", [[], {"browser": 1}, {"browser": ""}, "x"])
async def test_malformed_sidecar_hosts_are_an_unreachable_answer(client, registry, sidecars):
    registry.sidecars = sidecars

    assert await client.identify_placement("cred") == (
        None,
        None,
        None,
        DecisionSource.UNREACHABLE,
    )


# --- 레지스트리 장애 -----------------------------------------------------------


async def test_an_uncached_decision_is_denied_while_the_registry_is_unreachable(client, registry):
    registry.down = True

    verdict = await decide(client)

    assert (verdict.allowed, verdict.source) == (False, DecisionSource.UNREACHABLE)
    assert (
        client.metrics.gauge("aaestro_access_registry_reachable")
        .labels(component="memory")
        ._value.get()
        == 0
    )


async def test_a_cached_allow_keeps_working_while_the_registry_is_unreachable(
    client, registry, clock
):
    await decide(client)
    registry.down = True
    clock.now += 3600  # 재확인 주기를 한참 넘겨도

    verdict = await decide(client)

    assert (verdict.allowed, verdict.source) == (True, DecisionSource.CACHE)
    assert not (await decide(client, Mode.RW)).allowed, "캐시에 없는 쓰기 판정이 허용됐다"


async def test_a_cached_decision_is_not_used_past_its_expiry_even_during_an_outage(
    client, registry, clock
):
    registry.valid_until = clock.now + 60
    await decide(client)
    registry.down = True

    clock.now += 61

    assert (await decide(client)).source is DecisionSource.UNREACHABLE


async def test_a_lost_feed_falls_back_to_rechecking(client, registry, clock):
    async with watching(client, registry):
        await decide(client)
        registry.feed_down = True  # 판정은 닿지만 알림만 끊겼다
        await until(lambda: not client._feed_alive)  # noqa: SLF001
        registry.allowed = False

        clock.now += 1.9
        assert (await decide(client)).allowed
        clock.now += 0.2
        assert not (await decide(client)).allowed


# --- 거절은 장애가 아니다 (#289 리뷰) ----------------------------------------------


@pytest.mark.parametrize("status", [401, 403, 400])
async def test_a_registry_that_rejects_the_enforcement_point_gets_no_cached_allow(
    client, registry, clock, status
):
    """틀린 강제 지점 토큰을 장애로 보면 옛 허용을 계속 쓴다 — 설정 실수가 권한 우회가 된다."""
    await decide(client)
    registry.status = status
    clock.now += 3

    verdict = await decide(client)

    assert (verdict.allowed, verdict.source) == (False, DecisionSource.UNREACHABLE)
    registry.status = None
    assert (await decide(client)).source is DecisionSource.FRESH, "거절당한 판정이 캐시에 남았다"


@pytest.mark.parametrize(
    ("status", "rejected"), [(401, True), (403, True), (400, False), (422, False), (503, False)]
)
async def test_a_ticket_verdict_tells_a_rejected_callee_from_an_outage(
    client, registry, status, rejected
):
    """자격 거절 (설정) 과 도달 불가 (장애) 는 같은 source 라도 가른다."""
    registry.status = status

    verdict = await client.verify_ticket("t")

    assert verdict.source is DecisionSource.UNREACHABLE
    assert verdict.rejected is rejected


async def test_a_server_error_is_an_outage_and_keeps_the_cached_allow(client, registry, clock):
    await decide(client)
    registry.status = 503
    clock.now += 3

    assert (await decide(client)).source is DecisionSource.CACHE


async def test_a_rejected_change_feed_drops_the_cache(client, registry):
    async with watching(client, registry):
        await decide(client)
        registry.status = 401
        await until(lambda: not client._decisions)  # noqa: SLF001


async def test_run_participation_cache_is_bounded(monkeypatch):
    """run id 는 요청 헤더가 고른다 — 서로 다른 run 을 물어도 캐시는 상한을 넘지 않는다 (#610)."""
    from aaestro.access import client as access_client

    monkeypatch.setattr(access_client, "MAX_CACHED_RUNS", 8)
    client = AccessClient(base_url="http://cp", enforcer_token="t", component="memory")

    async def answer(path: str, body: dict) -> dict:
        return {"node": False, "spaces": {}, "version": 1}

    monkeypatch.setattr(client, "_post", answer)
    for i in range(50):
        await client.run_participation("cred", f"run-{i}")

    # 노드가 아닌 답은 거부 쪽 캐시에 든다 (#698)
    assert len(client._runs_denied) == 8  # noqa: SLF001
    assert "run-49" in {run for _, run in client._runs_denied}, "가장 최근 것이 남는다"  # noqa: SLF001


def _answering(monkeypatch, body: dict) -> AccessClient:
    client = AccessClient(base_url="http://cp", enforcer_token="t", component="memory")

    async def answer(path: str, _body: dict) -> dict:
        return body

    monkeypatch.setattr(client, "_post", answer)
    return client


async def test_run_participation_returns_the_inherited_spaces(monkeypatch):
    """fork 가 이어받은 run space 를 별칭 → (원본 run, 원본 별칭) 으로 돌려준다 (#365)."""
    client = _answering(
        monkeypatch,
        {
            "node": True,
            "spaces": {"scratch": "memorysets/run-scratch@0.2.0"},
            "inherited": {"origin.scratch": {"run_id": "src", "alias": "scratch"}},
            "version": 1,
        },
    )

    node, spaces, inherited, source = await client.run_participation("cred", "fork-1")

    assert (node, source) == (True, DecisionSource.FRESH)
    assert spaces == {"scratch": "memorysets/run-scratch@0.2.0"}
    assert inherited == {"origin.scratch": ("src", "scratch")}
    # 캐시 적중도 같은 모양이다
    assert (await client.run_participation("cred", "fork-1"))[2] == inherited


async def test_an_old_registry_answer_without_inherited_inherits_nothing(monkeypatch):
    client = _answering(monkeypatch, {"node": True, "spaces": {}, "version": 1})

    node, _, inherited, _ = await client.run_participation("cred", "fork-1")

    assert node and inherited == {}


@pytest.mark.parametrize(
    "inherited",
    [
        [],
        {"origin.a": "src"},
        {"origin.a": {"run_id": "src"}},
        {"origin.a": {"run_id": 1, "alias": "a"}},
    ],
)
async def test_a_malformed_inherited_answer_is_undecidable(monkeypatch, inherited):
    client = _answering(
        monkeypatch, {"node": True, "spaces": {}, "inherited": inherited, "version": 1}
    )

    node, spaces, found, source = await client.run_participation("cred", "fork-1")

    assert (node, spaces, found, source) == (False, {}, {}, DecisionSource.UNREACHABLE)


async def test_decision_and_identity_caches_are_bounded(monkeypatch):
    """대상 · 자격은 호출자가 고른다 — 서로 다른 것을 물어도 캐시는 상한을 넘지 않는다 (#698)."""
    from aaestro.access import client as access_client

    monkeypatch.setattr(access_client, "MAX_CACHED_DECISIONS", 8)
    monkeypatch.setattr(access_client, "MAX_CACHED_IDENTITIES", 8)
    client = AccessClient(base_url="http://cp", enforcer_token="t", component="memory")

    async def answer(path: str, body: dict) -> dict:
        return {"agent": "a", "decision": "allow", "decided_by": "declaration", "version": 1}

    monkeypatch.setattr(client, "_post", answer)
    for i in range(50):
        await client.decide("cred", ResourceKind.MEMORY, f"space-{i}")
        await client.identify(f"cred-{i}")

    assert len(client._decisions) == 8  # noqa: SLF001
    assert "space-49" in {key[2] for key in client._decisions}, "가장 최근 것이 남는다"  # noqa: SLF001
    assert len(client._identities) == 8  # noqa: SLF001


def _registry(monkeypatch, client, *, down: list[bool]):
    """자격 "A" 만 허용하는 레지스트리 대역 — ``down[0]`` 이 참이면 닿지 않는다."""
    from aaestro.access.client import _UnreachableError

    async def post(path: str, body: dict) -> dict:
        if down[0]:
            raise _UnreachableError
        known = body.get("credential") == "A"
        agent = "a" if known else None
        if path.endswith("identities"):
            return {"agent": agent, "version": 1}
        if path.endswith("runs"):
            return {"node": known, "spaces": {}, "version": 1}
        return {
            "agent": agent,
            "decision": "allow" if known else "deny",
            "decided_by": "declaration",
            "version": 1,
        }

    monkeypatch.setattr(client, "_post", post)
    client._feed_alive = True  # noqa: SLF001
    client._version = 1  # noqa: SLF001


async def test_flooding_denials_does_not_evict_allowed_answers_during_an_outage(monkeypatch):
    """모르는 자격으로 서로 다른 대상을 물어도 허용 캐시는 밀리지 않는다 (#698)."""
    from aaestro.access import client as access_client

    for name in ("MAX_CACHED_DECISIONS", "MAX_CACHED_IDENTITIES", "MAX_CACHED_RUNS"):
        monkeypatch.setattr(access_client, name, 8)
    client = AccessClient(base_url="http://cp", enforcer_token="t", component="egress")
    down = [False]
    _registry(monkeypatch, client, down=down)

    await client.decide("A", ResourceKind.EGRESS, "api.good:443")
    await client.identify("A")
    await client.run_participation("A", "run-1")
    for i in range(50):
        await client.decide("junk", ResourceKind.EGRESS, f"h{i}.example:443")
        await client.identify(f"junk-{i}")
        await client.run_participation("junk", f"run-{i}")
    down[0] = True

    verdict = await client.decide("A", ResourceKind.EGRESS, "api.good:443")
    assert (verdict.allowed, verdict.source) == (True, DecisionSource.CACHE)
    assert await client.identify("A") == ("a", DecisionSource.CACHE)
    node, _, _, source = await client.run_participation("A", "run-1")
    assert (node, source) == (True, DecisionSource.CACHE)


async def test_cache_hit_refreshes_lru_order(monkeypatch):
    """적중한 오래된 항목은 축출되지 않는다 — 허용 캐시 기준 (#698)."""
    from aaestro.access import client as access_client

    monkeypatch.setattr(access_client, "MAX_CACHED_DECISIONS", 4)
    client = AccessClient(base_url="http://cp", enforcer_token="t", component="egress")
    _registry(monkeypatch, client, down=[False])

    for i in range(4):
        await client.decide("A", ResourceKind.EGRESS, f"h{i}")
    await client.decide("A", ResourceKind.EGRESS, "h0")  # 가장 오래된 것을 적중
    await client.decide("A", ResourceKind.EGRESS, "h4")  # 넘치면 h1 이 나간다

    assert {key[2] for key in client._decisions} == {"h0", "h2", "h3", "h4"}  # noqa: SLF001


async def test_cache_hit_during_an_outage_refreshes_lru_order(monkeypatch):
    from aaestro.access import client as access_client

    monkeypatch.setattr(access_client, "MAX_CACHED_DECISIONS", 4)
    client = AccessClient(base_url="http://cp", enforcer_token="t", component="egress")
    down = [False]
    _registry(monkeypatch, client, down=down)

    for i in range(4):
        await client.decide("A", ResourceKind.EGRESS, f"h{i}")
    client._feed_alive = False  # noqa: SLF001  재확인 주기를 넘기면 장애 경로로 적중한다
    client.recheck_s = -1
    down[0] = True
    await client.decide("A", ResourceKind.EGRESS, "h0")
    assert next(reversed(client._decisions))[2] == "h0"  # noqa: SLF001


async def test_ticket_verdicts_are_cached_and_bounded_like_decisions(monkeypatch):
    """같은 표는 장애 중에도 캐시 허용이고 거부는 허용을 밀어내지 못한다 (#698)."""
    from aaestro.access import client as access_client
    from aaestro.access.client import _UnreachableError

    monkeypatch.setattr(access_client, "MAX_CACHED_DECISIONS", 4)
    client = AccessClient(base_url="http://cp", enforcer_token="t", component="a2a")
    client._feed_alive = True  # noqa: SLF001
    client._version = 1  # noqa: SLF001
    down = [False]

    async def post(path: str, body: dict) -> dict:
        if down[0]:
            raise _UnreachableError
        ok = body["ticket"] == "good"
        return {
            "agent": "a" if ok else None,
            "decision": "allow" if ok else "deny",
            "decided_by": "declaration",
            "version": 1,
        }

    monkeypatch.setattr(client, "_post", post)
    assert (await client.verify_ticket("good")).source is DecisionSource.FRESH
    for i in range(20):
        await client.verify_ticket(f"bad-{i}")
    down[0] = True

    cached = await client.verify_ticket("good")
    assert cached.allowed and cached.source is DecisionSource.CACHE
    assert len(client._decisions_denied) == 4  # noqa: SLF001
    refused = await client.verify_ticket("never-seen")
    assert not refused.allowed and refused.source is DecisionSource.UNREACHABLE


@pytest.mark.parametrize("removal", ["invalidate", "evict"])
async def test_entry_removed_while_refetching_is_not_revived_by_an_outage(monkeypatch, removal):
    """fetch 를 기다리는 사이 항목이 지워져도 장애 경로는 KeyError 없이 거부한다 (#698)."""
    from aaestro.access import client as access_client
    from aaestro.access.client import _UnreachableError

    monkeypatch.setattr(access_client, "MAX_CACHED_DECISIONS", 2)
    client = AccessClient(base_url="http://cp", enforcer_token="t", component="egress")
    _registry(monkeypatch, client, down=[False])
    await client.decide("A", ResourceKind.EGRESS, "h0")
    client._feed_alive = False  # noqa: SLF001
    client.recheck_s = -1  # 낡은 항목이라 다시 묻는다

    entered, release = asyncio.Event(), asyncio.Event()

    async def stalled(path: str, body: dict) -> dict:
        entered.set()
        await release.wait()
        raise _UnreachableError

    monkeypatch.setattr(client, "_post", stalled)
    task = asyncio.create_task(client.decide("A", ResourceKind.EGRESS, "h0"))
    await entered.wait()
    if removal == "invalidate":
        client._invalidate(5)  # noqa: SLF001
    else:
        other = access_client._Cached(("a", True, "d"), 1, 0.0, None)  # noqa: SLF001
        del client._decisions[next(iter(client._decisions))]  # noqa: SLF001  LRU 축출과 같은 결과
        client._decisions[("x", "y", "h1", "")] = other  # noqa: SLF001
    release.set()

    verdict = await task
    assert not verdict.allowed and verdict.source is DecisionSource.UNREACHABLE
    assert not any(key[2] == "h0" for key in client._decisions)  # noqa: SLF001


# --- 형태가 틀린 응답 · 자격 거절 (#746) --------------------------------------------


def _counter(client: AccessClient, name: str) -> float:
    return client.metrics.counter(name).labels(component="memory")._value.get()  # noqa: SLF001


def _gauge(client: AccessClient) -> float:
    return (
        client.metrics.gauge("aaestro_access_registry_reachable")
        .labels(component="memory")
        ._value.get()
    )  # noqa: SLF001


_OK = {"agent": "w", "decision": "allow", "decided_by": "declaration", "version": 1}
BAD_BODIES = [
    "[1, 2]",
    '"text"',
    "not json",
    json.dumps({k: v for k, v in _OK.items() if k != "agent"}),
    json.dumps({**_OK, "version": "x"}),
    json.dumps({**_OK, "agent": 7}),
    json.dumps({**_OK, "version": True}),
    '{"agent": "w", "decision": "allow", "decided_by": "d", "version": 1e400}',
    '{"agent": "w", "decision": "allow", "decided_by": "d", "version": Infinity}',
    '{"agent": "w", "decision": "allow", "decided_by": "d", "version": 1, "valid_until": NaN}',
    json.dumps({**_OK, "valid_until": "soon"}),
    '{"agent": "w", "decision": "allow", "decided_by": "d", "version": 1' + "0" * 400 + "}",
    '{"agent": "w", "decision": "allow", "decided_by": "d", "version": 1, "valid_until": 1'
    + "0" * 400
    + "}",
]
# identify · run_participation 은 valid_until 을 보지 않는다
NO_VALID_UNTIL = [b for b in BAD_BODIES if "valid_until" not in b]


@pytest.mark.parametrize("body", BAD_BODIES)
async def test_a_malformed_answer_keeps_the_cached_allow(client, registry, clock, body):
    await decide(client)
    clock.now += 3  # 캐시가 재확인 주기를 넘겼다
    registry.override = body

    verdict = await decide(client)

    assert verdict.source is DecisionSource.CACHE, "이미 허용된 판정은 도달 불가처럼 유지된다"
    assert _gauge(client) == 0


@pytest.mark.parametrize("body", NO_VALID_UNTIL)
async def test_a_malformed_answer_is_undecidable_not_an_exception(client, registry, clock, body):
    """형태가 틀린 200 은 KeyError · TypeError 로 새지 않고 도달 불가와 같이 거부된다."""
    registry.override = body
    fresh = AccessClient(
        base_url="http://cp",
        enforcer_token="enforcer",
        component="memory",
        http=httpx.AsyncClient(
            transport=httpx.MockTransport(registry.handle), base_url="http://cp"
        ),
    )
    verdict = await fresh.decide("cred", ResourceKind.MEMORY, SPACE, Mode.RO)
    assert (verdict.allowed, verdict.source) == (False, DecisionSource.UNREACHABLE)
    assert (await fresh.identify("cred"))[1] is DecisionSource.UNREACHABLE
    assert (await fresh.verify_ticket("t")).source is DecisionSource.UNREACHABLE
    assert (await fresh.run_participation("cred", "r"))[3] is DecisionSource.UNREACHABLE
    await fresh.aclose()


async def test_a_credential_refusal_is_counted_and_leaves_the_gauge_alone(client, registry):
    registry.status = 401

    await decide(client)

    assert _counter(client, "aaestro_access_registry_rejections_total") == 1
    assert _gauge(client) == 1, "답은 왔다 — 도달 불가 알림이 아니다"


async def test_an_outage_still_zeroes_the_gauge_and_counts_no_refusal(client, registry):
    registry.down = True

    await decide(client)

    assert _gauge(client) == 0
    assert _counter(client, "aaestro_access_registry_rejections_total") == 0


async def test_a_rejected_change_feed_counts_a_refusal_not_an_outage(client, registry):
    async with watching(client, registry):
        registry.status = 401
        await until(lambda: _counter(client, "aaestro_access_registry_rejections_total") >= 1)
        assert _gauge(client) == 1


@pytest.mark.parametrize("status", [400, 404, 422, 429])
async def test_a_non_credential_refusal_touches_neither_counter_nor_gauge(client, registry, status):
    """호출자 입력이 낳는 4xx (긴 헤더 등) 로 critical 알림이 울리면 안 된다."""
    client._reachable(True)  # noqa: SLF001
    registry.status = status

    verdict = await decide(client)

    assert (verdict.allowed, verdict.source) == (False, DecisionSource.UNREACHABLE)
    assert _counter(client, "aaestro_access_registry_rejections_total") == 0
    assert _gauge(client) == 1, "게이지는 그대로다"


async def test_an_undecodable_response_is_not_a_credential_refusal(client, registry, monkeypatch):
    async def boom(*_a, **_k):
        raise httpx.DecodingError("bad gzip")

    monkeypatch.setattr(client._client(), "post", boom)  # noqa: SLF001

    verdict = await decide(client)

    assert verdict.source is DecisionSource.UNREACHABLE
    assert _counter(client, "aaestro_access_registry_rejections_total") == 0


@pytest.mark.parametrize(
    "raw",
    [
        "[1]",
        "not json",
        '{"version": 1' + "0" * 400 + "}",
        '{"version": Infinity}',
        '{"version": 1e400}',
        "{}",
    ],
)
async def test_a_malformed_change_feed_answer_keeps_the_watch_alive(client, registry, raw):
    registry.feed_override = raw
    task = asyncio.create_task(client.watch())
    try:
        await until(lambda: registry.calls.count("/v1/access/changes") >= 3)
        assert not task.done(), "watch 태스크가 죽었다"
        assert _gauge(client) == 0
        assert _counter(client, "aaestro_access_registry_rejections_total") == 0
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


# --- 위임 태스크의 run 참여 (#765) ---------------------------------------------


def _caller_runs(
    monkeypatch, client, answers: dict, *, down: list[bool], until: float = 1e12
) -> list[dict]:
    """``(ticket, run_id) → node`` 로 답하는 레지스트리 대역 — 받은 요청을 돌려준다.

    ``until`` 은 표의 만료 — 레지스트리가 답에 싣는 ``valid_until``.
    """
    from aaestro.access.client import _UnreachableError

    asked: list[dict] = []

    async def post(path: str, body: dict) -> dict:
        assert path == "/v1/access/a2a/runs"
        if down[0]:
            raise _UnreachableError
        asked.append(body)
        return {
            "agent": "a",
            "node": answers[body["ticket"], body["run_id"]],
            "version": 1,
            "valid_until": until,
        }

    monkeypatch.setattr(client, "_post", post)
    client._feed_alive = True  # noqa: SLF001
    client._version = 1  # noqa: SLF001
    return asked


async def test_caller_run_participation_is_cached_and_dropped_on_a_new_version(monkeypatch):
    client = AccessClient(base_url="http://cp", enforcer_token="t", component="a2a")
    answers = {("T", "run-1"): True}
    asked = _caller_runs(monkeypatch, client, answers, down=[False])

    assert await client.caller_run_participation("T", "a", "run-1") == (True, DecisionSource.FRESH)
    assert await client.caller_run_participation("T", "a", "run-1") == (True, DecisionSource.CACHE)
    assert asked == [{"ticket": "T", "run_id": "run-1"}]

    answers["T", "run-1"] = False
    client._invalidate(2)  # noqa: SLF001 — 변경 알림이 새 버전을 알렸다

    assert await client.caller_run_participation("T", "a", "run-1") == (
        False,
        DecisionSource.FRESH,
    )


async def test_caller_run_participation_does_not_lend_an_answer_to_another_ticket(monkeypatch):
    """같은 이름의 호출자라도 다른 표 (다른 배포의 신원) 는 따로 묻는다."""
    client = AccessClient(base_url="http://cp", enforcer_token="t", component="a2a")
    answers = {("T1", "run-1"): True, ("T2", "run-1"): False}
    _caller_runs(monkeypatch, client, answers, down=[False])

    assert (await client.caller_run_participation("T1", "a", "run-1"))[0]
    assert not (await client.caller_run_participation("T2", "a", "run-1"))[0]


async def test_caller_run_participation_without_the_registry_is_not_a_node(monkeypatch):
    """레지스트리에 닿지 않고 캐시도 없으면 참여 아님 — 거절이 아니다. 캐시된 참여는 유지된다."""
    client = AccessClient(base_url="http://cp", enforcer_token="t", component="a2a")
    down = [False]
    _caller_runs(monkeypatch, client, {("T", "run-1"): True}, down=down)
    await client.caller_run_participation("T", "a", "run-1")
    down[0] = True

    assert await client.caller_run_participation("T", "a", "run-2") == (
        False,
        DecisionSource.UNREACHABLE,
    )
    assert await client.caller_run_participation("T", "a", "run-1") == (True, DecisionSource.CACHE)


async def test_caller_run_participation_cache_is_bounded(monkeypatch):
    from aaestro.access import client as access_client

    monkeypatch.setattr(access_client, "MAX_CACHED_RUNS", 8)
    client = AccessClient(base_url="http://cp", enforcer_token="t", component="a2a")
    answers = {("T", f"run-{i}"): False for i in range(50)}
    _caller_runs(monkeypatch, client, answers, down=[False])
    for i in range(50):
        await client.caller_run_participation("T", "a", f"run-{i}")

    assert len(client._caller_runs_denied) == 8  # noqa: SLF001


async def test_caller_run_participation_cache_does_not_outlive_the_ticket(monkeypatch):
    """알림이 건강해도 표가 만료되면 캐시된 참여를 쓰지 않고 다시 묻는다 (#765 리뷰)."""
    now = [1000.0]
    client = AccessClient(
        base_url="http://cp", enforcer_token="t", component="a2a", clock=lambda: now[0]
    )
    asked = _caller_runs(monkeypatch, client, {("T", "run-1"): True}, down=[False], until=1060.0)

    assert await client.caller_run_participation("T", "a", "run-1") == (True, DecisionSource.FRESH)
    now[0] = 1059.0
    assert await client.caller_run_participation("T", "a", "run-1") == (True, DecisionSource.CACHE)
    now[0] = 1060.0
    assert await client.caller_run_participation("T", "a", "run-1") == (True, DecisionSource.FRESH)
    assert len(asked) == 2


async def test_caller_run_participation_expired_ticket_is_not_kept_while_unreachable(monkeypatch):
    """장애 중에도 만료된 표에 기댄 참여는 캐시로 버티지 않는다."""
    now = [1000.0]
    client = AccessClient(
        base_url="http://cp", enforcer_token="t", component="a2a", clock=lambda: now[0]
    )
    down = [False]
    _caller_runs(monkeypatch, client, {("T", "run-1"): True}, down=down, until=1060.0)
    await client.caller_run_participation("T", "a", "run-1")
    down[0] = True
    now[0] = 1061.0

    assert await client.caller_run_participation("T", "a", "run-1") == (
        False,
        DecisionSource.UNREACHABLE,
    )


async def test_caller_run_participation_positive_without_expiry_is_not_a_node(monkeypatch):
    """만료 없는 긍정은 형태 오류다 — 만료 없이 캐시될 참여를 받지 않는다."""
    client = AccessClient(base_url="http://cp", enforcer_token="t", component="a2a")

    async def post(path: str, body: dict) -> dict:
        return {"agent": "a", "node": True, "version": 1}

    monkeypatch.setattr(client, "_post", post)

    assert await client.caller_run_participation("T", "a", "run-1") == (
        False,
        DecisionSource.UNREACHABLE,
    )


def test_rejections_series_is_exposed_at_zero_before_any_rejection():
    # 첫 거절이 첫 샘플이면 increase() 알림이 놓친다 — 생성만으로 시계열이 0 으로 있어야 한다
    metrics = Metrics()
    AccessClient(base_url="http://cp", enforcer_token="t", component="memory", metrics=metrics)

    sample = metrics.registry.get_sample_value(
        "aaestro_access_registry_rejections_total", {"component": "memory"}
    )
    assert sample == 0.0


def test_the_ticket_hash_is_the_registrys_key():
    """응답 전달이 보내는 표 해시가 레지스트리의 기록 키와 같아야 표를 가리킨다 (#372)."""
    from aaestro.access.client import ticket_hash
    from aaestro.access.registry import credential_hash

    assert ticket_hash("some-ticket") == credential_hash("some-ticket")


# --- ask (#1071) -------------------------------------------------------------------


def decisions_counted(client: AccessClient, decision: str, source: str) -> float:
    return (
        client.metrics.counter("aaestro_access_decisions_total")
        .labels(resource="memory", decision=decision, source=source)
        ._value.get()
    )


async def test_an_ask_answer_is_not_allowed_and_says_ask(client, registry):
    registry.answer = "ask"

    verdict = await decide(client)

    assert (verdict.allowed, verdict.asked, verdict.decision) == (False, True, "ask")


async def test_an_unknown_answer_is_neither_allowed_nor_ask(client, registry):
    """레지스트리가 모르는 값을 내도 허용으로 새지 않는다 (fail closed)."""
    registry.answer = "maybe"

    verdict = await decide(client)

    assert (verdict.allowed, verdict.decision) == (False, "deny")


async def test_a_cached_ask_stays_ask_and_is_counted_from_the_cache(client, registry):
    registry.answer = "ask"
    await decide(client)

    cached = await decide(client)

    assert (cached.source, cached.decision) == (DecisionSource.CACHE, "ask")
    assert registry.decisions() == 1
    assert decisions_counted(client, "ask", "cache") == 1


async def test_while_the_registry_is_down_a_cached_ask_is_kept_and_nothing_new_is_allowed(
    client, registry
):
    """장애 중에도 ask 는 허용으로 바뀌지 않는다 — 캐시된 ask 는 그대로, 처음 묻는 것은 거부다."""
    registry.answer = "ask"
    await decide(client)
    registry.down = True

    kept = await decide(client)
    fresh = await client.decide("cred", ResourceKind.MEMORY, "group:research:other", Mode.RO)

    assert (kept.allowed, kept.decision) == (False, "ask")
    assert (fresh.allowed, fresh.source) == (False, DecisionSource.UNREACHABLE)


async def test_after_a_change_notification_a_lifted_ask_is_decided_again(client, registry, clock):
    async with watching(client, registry):
        registry.answer = "ask"
        assert (await decide(client)).decision == "ask"

        registry.answer = None  # 운영자가 ask 를 해제했다
        registry.move()
        await until(lambda: client._version == registry.version)  # noqa: SLF001

        after = await decide(client)
    assert (after.allowed, after.source) == (True, DecisionSource.FRESH)


@pytest.mark.parametrize("sender", ["decide", "watch", "ticket", "deliver", "grant"])
async def test_a_latin_1_registry_credential_is_sent_as_its_bytes(sender):
    """기동이 받아들이는 자격은 실제로 나가야 한다 — httpx 기본은 ASCII 다 (#1292)."""
    sent: list[bytes] = []

    def handle(request: httpx.Request) -> httpx.Response:
        sent.append(dict(request.headers.raw)[b"Authorization"])
        return httpx.Response(400)

    http = httpx.AsyncClient(transport=httpx.MockTransport(handle), base_url="http://cp")
    access = AccessClient(base_url="http://cp", enforcer_token="é", component="a2a", http=http)
    asked = {"kind": "egress", "target": "a.example.com", "ttl_s": 1, "reason": "r"}
    grant = make_task(input={"request": json.dumps(asked)}, caller="worker")
    calls = {
        "decide": lambda: decide(access),
        "watch": access.watch,
        "ticket": lambda: TicketSource(
            agent="a", base_url="http://cp", credential="é", http=http
        ).ticket_for("b"),
        "deliver": lambda: ResponseDelivery(
            agent="a", base_url="http://cp", credential="é", http=http
        )("h", "r", "t", {}),
        "grant": lambda: PermissionAgent(base_url="http://cp", credential="é", http=http).execute(
            grant
        ),
    }
    with contextlib.suppress(AaestroError, TimeoutError):
        await asyncio.wait_for(calls[sender](), 0.2)

    assert sent and set(sent) == {"Bearer é".encode("latin-1")}
