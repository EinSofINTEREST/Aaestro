"""Memory permissions decided by the registry on every request (#278).

실제 레지스트리 + control plane 권한 라우트 + Memory Service 를 ASGI 로 잇는다 — 강제 지점이
판정을 캐시하고, 변경 알림으로 버리고, 레지스트리가 멈추면 규칙대로 거부·유지하는 것까지.
"""

from __future__ import annotations

import asyncio
import contextlib
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import structlog.testing

from aaestro.access.baselines import MemoryBaseline
from aaestro.access.client import AccessClient, DecisionSource
from aaestro.access.model import MAX_CREDENTIAL_CHARS, MAX_TARGET_CHARS, Mode, ResourceKind
from aaestro.access.registry import AccessRegistry
from aaestro.access.store import InMemoryAccessStore
from aaestro.catalog import Catalog
from aaestro.config import load_config
from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.core.manifest import MemoryMode
from aaestro.memory.bootstrap import build_deployment
from aaestro.memory.client import HttpMemoryAccess
from aaestro.memory.gate import RegistryGate
from aaestro.memory.service import AccessToken
from aaestro.modules.memoryset import MemoryKind
from aaestro.observability.metrics import Metrics
from aaestro.orchestrator.control import create_app as control_app
from aaestro.orchestrator.runstore import InMemoryRunStore
from tests.fixtures.keys import PERMISSION_AGENT, PLANNER, RESEARCHER, WRITER
from tests.fixtures.waiting import until

REPO_ROOT = Path(__file__).resolve().parents[3]
# 기본 경로가 파일이라 (#329) 테스트끼리 저장소를 공유하지 않게 in-memory 로 명시한다
IN_MEMORY = {"AAESTRO_MEMORY__PATH": '":memory:"'}  # 값은 YAML 로 읽혀 따옴표가 필요하다
LONGTERM = f"local:{RESEARCHER}:longterm"
KNOWLEDGE = "group:research:knowledge"
ENFORCER = "enforcer-token"


class Stack:
    def __init__(self) -> None:
        catalog = Catalog.under(REPO_ROOT)
        self.registry = AccessRegistry(
            store=InMemoryAccessStore(),
            catalog=catalog,
            baselines={ResourceKind.MEMORY: MemoryBaseline(catalog)},
        )
        self.registry_down = False
        self.registry_paths: list[str] = []
        control = control_app(
            InMemoryRunStore(),
            catalog=catalog,
            token="control-token",
            access=self.registry,
            enforcer_token=ENFORCER,
        )
        asgi = httpx.ASGITransport(app=control)

        async def to_registry(request: httpx.Request) -> httpx.Response:
            if self.registry_down:
                raise httpx.ConnectError("control plane is down")
            if request.method == "POST":  # 판정 조회만 — 변경 알림 (GET) 은 따로 돈다
                self.registry_paths.append(request.url.path)
            return await asgi.handle_async_request(request)

        self.client = AccessClient(
            base_url="http://cp",
            enforcer_token=ENFORCER,
            component="memory",
            http=httpx.AsyncClient(
                transport=httpx.MockTransport(to_registry), base_url="http://cp"
            ),
            feed_wait_s=0.2,
            recheck_s=0.05,
        )
        config = load_config("dev", config_dir=REPO_ROOT / "configs", environ=IN_MEMORY)
        self.memory = build_deployment(config, root=REPO_ROOT, access=self.client)
        self.memory_http = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.memory.app), base_url="http://memory"
        )

    def agent(self, credential: str) -> HttpMemoryAccess:
        return HttpMemoryAccess(base_url="http://memory", token=credential, client=self.memory_http)


@pytest.fixture
async def stack():
    found = Stack()
    watching = asyncio.create_task(found.client.watch())
    try:
        yield found
    finally:
        watching.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await watching
        await found.client.aclose()


def fact(content: str = "sidecar 이미지는 태그를 고정한다") -> dict:
    """append 인자 — 내용만. id 와 출처는 서비스가 발급한다 (#456)."""
    return {"kind": MemoryKind.FACT, "content": content}


async def refused(call) -> AaestroError:
    with pytest.raises(AaestroError) as exc_info:
        await call
    return exc_info.value


async def settled(stack: Stack) -> None:
    """변경 알림이 레지스트리의 현재 버전까지 따라왔다."""
    await until(lambda: stack.client._version == stack.registry.version())  # noqa: SLF001


# --- 신원 ---------------------------------------------------------------------


async def test_declared_spaces_work_with_the_agent_identity_and_no_token_is_issued(stack):
    researcher = stack.agent(stack.registry.issue_identity(RESEARCHER, "dep-1"))

    await researcher.append("local::longterm", **fact())

    assert [e.content for e in await researcher.read("local::longterm")] == [
        "sidecar 이미지는 태그를 고정한다"
    ]
    assert stack.memory.tokens == {}, "정적 토큰을 함께 발급하면 회수가 닿지 않는 뒷문이 된다"


async def test_an_unknown_or_revoked_identity_is_refused(stack):
    credential = stack.registry.issue_identity(RESEARCHER, "dep-1")
    assert (await refused(stack.agent("made-up").spaces())).code == ErrorCode.MEM_001

    stack.registry.revoke_deployment("dep-1")
    await settled(stack)

    assert (await refused(stack.agent(credential).spaces())).code == ErrorCode.MEM_001


async def test_an_overlong_credential_is_refused_without_asking_the_registry(stack, capsys):
    """레지스트리가 400 으로 거절할 길이는 묻지 않는다 — 상한 그대로는 묻는다 (#775)."""
    at_limit = await refused(stack.agent("x" * MAX_CREDENTIAL_CHARS).spaces())
    assert at_limit.code == ErrorCode.MEM_001
    assert stack.registry_paths == ["/v1/access/identities"], "상한 길이는 레지스트리가 받는다"

    stack.registry_paths.clear()
    over = await refused(stack.agent("y" * (MAX_CREDENTIAL_CHARS + 1)).spaces())

    assert (over.code, over.message) == (at_limit.code, at_limit.message)
    assert stack.registry_paths == [], "상한을 넘는 자격으로 레지스트리를 불렀다"
    assert "y" * 16 not in str(capsys.readouterr()), "자격 값이 로그에 실렸다"


# --- 실시간 회수와 강등 ----------------------------------------------------------


async def test_a_revoked_space_is_refused_on_the_next_request(stack):
    researcher = stack.agent(stack.registry.issue_identity(RESEARCHER, "dep-1"))
    await researcher.append("local::longterm", **fact())

    rule = stack.registry.revoke(RESEARCHER, ResourceKind.MEMORY, LONGTERM, reason="incident")
    await settled(stack)

    assert (await refused(researcher.append("local::longterm", **fact("b")))).code == (
        ErrorCode.MEM_001
    )
    assert (await refused(researcher.read("local::longterm"))).code == ErrorCode.MEM_001

    stack.registry.lift(rule.rule_id)
    await settled(stack)
    await researcher.append("local::longterm", **fact("c"))


async def test_demoting_to_read_only_stops_writes_and_keeps_reads(stack):
    researcher = stack.agent(stack.registry.issue_identity(RESEARCHER, "dep-1"))
    await researcher.append("group::knowledge", **fact())

    stack.registry.revoke(RESEARCHER, ResourceKind.MEMORY, KNOWLEDGE, mode=Mode.RW, reason="ro")
    await settled(stack)

    assert (await refused(researcher.append("group::knowledge", **fact("b")))).code == (
        ErrorCode.MEM_001
    )
    assert len(await researcher.read("group::knowledge")) == 1
    modes = {s["space"]: s["mode"] for s in await researcher.spaces()}
    assert modes["group::knowledge"] == "ro", "광고하는 mode 가 실제 권한과 다르다"


async def test_searching_everything_skips_a_revoked_space_instead_of_failing(stack):
    researcher = stack.agent(stack.registry.issue_identity(RESEARCHER, "dep-1"))
    stack.registry.revoke(RESEARCHER, ResourceKind.MEMORY, KNOWLEDGE, reason="incident")
    await settled(stack)

    listed = {s["space"] for s in await researcher.spaces()}

    assert "group::knowledge" not in listed and "local::longterm" in listed
    await researcher.search("태그")  # 전체 검색이 회수된 space 하나로 실패하지 않는다


async def test_listing_without_modes_leaves_no_write_denial(stack):
    """agentd 가 태스크마다 묻는 목록 — 하지 않은 쓰기의 거부를 남기지 않는다 (#1324)."""
    researcher = stack.agent(stack.registry.issue_identity(RESEARCHER, "dep-1"))
    stack.registry.metrics = Metrics()

    def denied() -> float | None:
        return stack.registry.metrics.registry.get_sample_value(
            "aaestro_access_decisions_total",
            {"resource": "memory", "decision": "deny", "source": "fresh"},
        )

    with structlog.testing.capture_logs() as logs:
        bare = await researcher.spaces(modes=False)
    assert {"space": "global::org", "scope": "global"} in bare
    assert not [e for e in logs if e["event"] == "memory access denied by registry"]
    assert not denied()

    with_modes = await researcher.spaces()
    assert [s["space"] for s in with_modes] == [s["space"] for s in bare]
    assert {s["space"]: s["mode"] for s in with_modes}["global::org"] == "ro"
    assert denied(), "대조군 — mode 를 물으면 쓰기 판정이 거부로 남는다"


@pytest.mark.parametrize("op", ["search", "append", "read", "latest"])
async def test_a_malformed_reference_is_audited_as_one_failed_line(stack, op):
    """레지스트리 입구도 형식 거절을 감사에 남긴다 — 입구 (narrow) 의 거절에는 감사 줄이 없다."""
    credential = stack.registry.issue_identity(RESEARCHER, "dep-1")
    body = {
        "search": {"query": "q", "spaces": ["zzmark"]},
        "append": {"space": "zzmark", "entry": {"kind": "fact", "content": "c"}},
        "read": {"space": "zzmark"},
        "latest": {"space": "zzmark", "entry_id": "e"},
    }[op]
    with structlog.testing.capture_logs() as logs:
        response = await stack.memory_http.post(
            f"/v1/{op}", json=body, headers={"authorization": f"Bearer {credential}"}
        )

    assert (response.status_code, response.json()["code"]) == (400, "VAL_002")
    lines = [e for e in logs if e.get("op") == op and "memory_space" in e]
    assert [(e["status"], e["memory_space"]) for e in lines] == [("failed", "undeclared")]
    assert "zzmark" not in repr(logs) + response.text


# --- 레지스트리 장애 -------------------------------------------------------------


async def test_while_the_registry_is_down_known_spaces_keep_working_and_new_ones_are_refused(
    stack,
):
    researcher = stack.agent(stack.registry.issue_identity(RESEARCHER, "dep-1"))
    # 레지스트리는 선언을 처음 볼 때 버전을 올린다 — 그 알림이 방금 쌓은 캐시를 비우면 안 된다
    await settled(stack)
    await researcher.append("local::longterm", **fact())  # 쓰기 판정이 캐시된다

    stack.registry_down = True
    await until(lambda: not stack.client._feed_alive)  # noqa: SLF001
    await asyncio.sleep(0.1)  # 재확인 주기를 넘긴다

    await researcher.append("local::longterm", **fact("b"))
    assert undecided(await refused(researcher.append("group::knowledge", **fact())))

    stack.registry_down = False
    await settled(stack)
    assert await researcher.read("group::knowledge") == [], "판정 불가였던 쓰기가 저장됐다"


def undecided(error: AaestroError) -> bool:
    """거부 (``MEM_001``) 가 아니라 판정 불가다 — HTTP 를 건너도 코드 · 분류 · 재시도가 남는다."""
    return (error.code, error.category, error.retryable) == (
        ErrorCode.ACC_002,
        ErrorCategory.NETWORK,
        True,
    )


async def known_then_down(stack: Stack) -> HttpMemoryAccess:
    """신원만 캐시된 채 레지스트리가 멈춘 에이전트 — space 판정은 하나도 캐시에 없다."""
    credential = stack.registry.issue_identity(RESEARCHER, "dep-1")
    await settled(stack)
    assert (await stack.client.identify(credential))[0] == RESEARCHER
    stack.registry_down = True
    return stack.agent(credential)


async def test_an_identity_the_registry_could_not_decide_is_not_a_denial(stack):
    """캐시에 없는 신원 — 닫히지만 모르는 · 폐기된 신원의 ``MEM_001`` 과 갈린다 (#1319)."""
    credential = stack.registry.issue_identity(RESEARCHER, "dep-1")
    stack.registry_down = True

    response = await stack.memory_http.post(
        "/v1/search", json={"query": "q"}, headers={"Authorization": f"Bearer {credential}"}
    )

    assert response.status_code == 503
    assert response.json()["code"] == ErrorCode.ACC_002
    assert undecided(await refused(stack.agent(credential).search("q")))
    assert (await refused(stack.agent("").spaces())).code == ErrorCode.MEM_001


async def test_spaces_the_registry_could_not_decide_are_closed_but_not_denied(stack):
    researcher = await known_then_down(stack)

    with structlog.testing.capture_logs() as logs:
        for call in (
            researcher.append("local::longterm", **fact()),
            researcher.read("local::longterm"),
            researcher.latest("local::longterm", "some-entry"),
            researcher.search("q", spaces=["local::longterm"]),
        ):
            assert undecided(await refused(call))
    # 선언이 없어도 부여받았을 수 있다 — 모르는 것은 모른다고 답한다
    assert undecided(await refused(researcher.read("local::no-such-space")))
    rows = [line for line in logs if line["event"] == "memory access"]
    assert [row["op"] for row in rows] == ["append", "read", "latest", "search"]
    assert {(row["status"], row["decision_source"]) for row in rows} == {("denied", "unreachable")}


async def test_an_unscoped_search_that_could_decide_nothing_is_not_an_empty_result(stack):
    """빈 결과로 답하면 회상이 "기억이 없다" 로 읽는다."""
    researcher = await known_then_down(stack)

    with structlog.testing.capture_logs() as logs:
        assert undecided(await refused(researcher.search("q")))

    rows = [line for line in logs if line["event"] == "memory access"]
    assert {row["memory_space"] for row in rows} >= {"local::longterm", "group::knowledge"}
    assert {(row["status"], row["decision_source"]) for row in rows} == {("denied", "unreachable")}


async def test_an_unscoped_search_still_answers_from_the_spaces_it_could_decide(stack):
    credential = stack.registry.issue_identity(RESEARCHER, "dep-1")
    await settled(stack)
    researcher = stack.agent(credential)
    await researcher.append("local::longterm", **fact())
    stack.memory.indexer.drain()
    assert await researcher.search("sidecar", spaces=["local::longterm"])
    stack.registry_down = True

    found = await researcher.search("sidecar")

    assert [hit.space for hit in found] == ["local::longterm"]
    assert [s["space"] for s in await researcher.spaces()] == ["local::longterm"]


async def all_revoked(stack: Stack, *, known: tuple[str, ...] | None = None) -> HttpMemoryAccess:
    """선언한 space 가 모두 회수된 에이전트 — ``known`` 의 거부만 (없으면 전부) 캐시하고 멈춘다."""
    credential = stack.registry.issue_identity(RESEARCHER, "dep-1")
    _, _, token = _gate_and_token()
    for space in token.spaces:
        stack.registry.revoke(RESEARCHER, ResourceKind.MEMORY, space.space_id, reason="incident")
    await settled(stack)
    researcher = stack.agent(credential)
    for ref in known if known is not None else [s.ref for s in token.spaces]:
        assert (await refused(researcher.read(ref))).code == ErrorCode.MEM_001
    stack.registry_down = True
    return researcher


async def test_an_unscoped_search_closed_by_the_run_lookup_is_audited_as_unreachable(stack):
    """선언한 space 는 모두 확정 거부다 — 모르는 것은 run space 뿐이고, 그 줄이 사유를 남긴다."""
    researcher = await all_revoked(stack)
    assert await researcher.search("q") == [], "run 을 고르지 않으면 모르는 것이 없다"
    assert await researcher.spaces() == []

    with structlog.testing.capture_logs() as logs:
        assert undecided(await refused(researcher.search("q", run_id="run-1")))
    assert undecided(await refused(researcher.spaces(run_id="run-1")))

    rows = [line for line in logs if line["event"] == "memory access"]
    sources = {row["memory_space"]: row["decision_source"] for row in rows}
    assert sources.pop("undeclared") == "unreachable"
    assert set(sources.values()) == {"cache"}
    assert {row["status"] for row in rows} == {"denied"}


async def test_an_unscoped_search_mixing_denied_and_undecided_spaces_is_undecided(stack):
    """허용된 것이 없고 일부만 확정 거부다 — 나머지를 모르므로 "기억이 없다" 고 답하지 않는다."""
    researcher = await all_revoked(stack, known=("group::knowledge",))

    with structlog.testing.capture_logs() as logs:
        assert undecided(await refused(researcher.search("q")))

    rows = [line for line in logs if line["event"] == "memory access"]
    sources = {row["memory_space"]: row["decision_source"] for row in rows}
    assert sources.pop("group::knowledge") == "cache"
    assert "undeclared" not in sources, "run 을 묻지 않은 호출에 run 의 줄이 남았다"
    assert set(sources.values()) == {"unreachable"}


async def test_listing_spaces_that_could_not_be_decided_is_not_an_empty_list(stack):
    researcher = await known_then_down(stack)

    assert undecided(await refused(researcher.spaces()))


async def test_a_claimed_run_that_could_not_be_looked_up_is_not_a_callers_mistake(stack):
    """장애가 끝나면 통할 쓰기다 — 비재시도 ``VAL_002`` 로 답하지 않는다."""
    credential = stack.registry.issue_identity(RESEARCHER, "dep-1")
    await settled(stack)
    researcher = stack.agent(credential)
    await researcher.append("local::longterm", **fact("a"))  # 쓰기 판정이 캐시된다
    stack.registry_down = True

    claimed = {"run_id": "run-1"}
    error = await refused(
        researcher.append("local::longterm", **fact("b"), source=claimed, run_id="run-1")
    )
    assert undecided(error)
    # run 을 고르지 않은 요청의 주장은 지금처럼 호출자의 잘못이다
    error = await refused(researcher.append("local::longterm", **fact("b"), source=claimed))
    assert error.code == ErrorCode.VAL_002
    stored = await researcher.append("local::longterm", **fact("c"), run_id="run-1")
    assert stored.source.run_id is None


@pytest.mark.parametrize("status", [401, 403])
@pytest.mark.parametrize("stage", ["identity", "space"])
async def test_a_refused_enforcer_credential_is_undecided_not_denied(stack, status, stage):
    """레지스트리가 거절한 것은 에이전트가 아니라 이 서비스의 자격이다 — 판정은 없었다."""

    def refuse(request: httpx.Request) -> httpx.Response:
        if stage == "space" and request.url.path == "/v1/access/identities":
            return httpx.Response(200, json={"agent": RESEARCHER, "version": 1})
        return httpx.Response(status, json={})

    stack.client.http = httpx.AsyncClient(
        transport=httpx.MockTransport(refuse), base_url="http://cp"
    )
    researcher = stack.agent("identity")

    assert undecided(await refused(researcher.read("local::longterm")))
    assert undecided(await refused(researcher.search("q")))


async def test_a_confirmed_denial_wins_over_an_undecided_space(stack):
    """회수된 space 가 섞인 검색 — 레지스트리가 돌아와도 통하지 않으므로 거부다."""
    credential = stack.registry.issue_identity(RESEARCHER, "dep-1")
    stack.registry.revoke(RESEARCHER, ResourceKind.MEMORY, KNOWLEDGE, reason="incident")
    await settled(stack)
    researcher = stack.agent(credential)
    assert (await refused(researcher.read("group::knowledge"))).code == ErrorCode.MEM_001
    stack.registry_down = True

    error = await refused(researcher.search("q", spaces=["local::longterm", "group::knowledge"]))

    assert (error.code, error.details["memory_space"]) == (ErrorCode.MEM_001, "group::knowledge")


async def test_a_run_space_is_undecided_while_the_run_cannot_be_looked_up(stack):
    """run 참여를 묻지 못했으면 그 space 가 선언됐는지도 모른다 — 미선언이라 답하지 않는다."""
    researcher = await known_then_down(stack)

    assert undecided(await refused(researcher.read("run::scratch", run_id="run-1")))
    assert (await refused(researcher.read("run::scratch"))).code == ErrorCode.MEM_001


async def test_an_undecided_run_reference_never_lands_in_another_scope(stack, monkeypatch):
    """run space 와 그룹 space 의 별칭이 같을 때 — run 을 모르면 쓰지 않는다 (#1319 · #1324).

    별칭 해석이 스코프를 넘으면 run 안의 관찰이 그룹 지식 베이스에 조용히 저장된다.
    """
    researcher = stack.agent(stack.registry.issue_identity(RESEARCHER, "dep-1"))
    await settled(stack)
    await researcher.append("group::knowledge", **fact("그룹의 지식"))  # 쓰기 판정이 캐시된다

    async def unreachable(credential: str, run_id: str):
        return False, {}, (), DecisionSource.UNREACHABLE

    monkeypatch.setattr(stack.client, "run_participation", unreachable)

    error = await refused(
        researcher.append("run::knowledge", **fact("run 의 관찰"), run_id="run-1")
    )

    assert undecided(error)
    found = await researcher.read("group::knowledge")
    assert [e.content for e in found] == ["그룹의 지식"]
    # run 을 고르지 않은 태스크 (direct) 의 run 참조는 거부다 — 이 역시 그룹으로 떨어지지 않는다
    assert (await refused(researcher.append("run::knowledge", **fact()))).code == ErrorCode.MEM_001
    assert len(await researcher.read("group::knowledge")) == 1


# --- 부여받은 선언 밖 space (#279) --------------------------------------------------------


async def test_a_granted_undeclared_space_is_reachable_in_its_own_scope(stack):
    """권한 에이전트가 선언 밖 space 를 부여하면 같은 참조로 부른다 — 소유자는 신원이 채운다."""
    import time

    from aaestro.access.model import Effect, Rule

    elsewhere = "group::runbook"
    researcher = stack.agent(stack.registry.issue_identity(RESEARCHER, "dep-1"))
    await settled(stack)
    assert (await refused(researcher.read(elsewhere))).code == ErrorCode.MEM_001, "부여 전에 열렸다"

    now = time.time()
    stack.registry._record(  # noqa: SLF001 — 권한 에이전트 부여와 같은 기록 경로
        Rule(
            rule_id="rule-granted",
            agent=RESEARCHER,
            kind=ResourceKind.MEMORY,
            target="group:research:runbook",
            mode=Mode.RW,
            effect=Effect.ALLOW,
            decided_by=PERMISSION_AGENT,
            requested_by=RESEARCHER,
            reason="needs the runbook",
            created_at=now,
            expires_at=now + 600,
        ),
        op="grant",
    )
    await settled(stack)

    await researcher.append(elsewhere, **fact("runbook step"))
    assert [e.content for e in await researcher.read(elsewhere)] == ["runbook step"]
    assert (await refused(researcher.read("group::playbook"))).code == ErrorCode.MEM_001, (
        "참조할 수 있다고 선언·부여 없는 space 가 열리면 안 된다"
    )


# --- 검색 경계 (#324) -----------------------------------------------------------


async def test_search_refuses_a_revoked_space(stack):
    """회수된 space 는 검색되지 않는다 — 검색은 저장소를 점조회로 읽는다."""
    researcher = stack.agent(stack.registry.issue_identity(RESEARCHER, "dep-1"))
    await researcher.append("local::longterm", **fact())
    stack.memory.indexer.drain()
    assert await researcher.search("sidecar", spaces=["local::longterm"]), (
        "회수 전에는 검색돼야 한다"
    )

    stack.registry.revoke(RESEARCHER, ResourceKind.MEMORY, LONGTERM, reason="incident")
    await settled(stack)

    error = await refused(researcher.search("sidecar", spaces=["local::longterm"]))
    assert error.code == ErrorCode.MEM_001


async def test_search_refuses_another_agents_space_and_an_undeclared_one(stack):
    researcher = stack.agent(stack.registry.issue_identity(RESEARCHER, "dep-1"))
    await settled(stack)

    for target, code in (
        (f"local:{WRITER}:longterm", ErrorCode.VAL_002),
        ("group:ops:runbook", ErrorCode.VAL_002),
        ("local::no-such-space", ErrorCode.MEM_001),
    ):
        assert (await refused(researcher.search("sidecar", spaces=[target]))).code == code


# --- 규칙 밖 참조 (#812 · #1324) ---------------------------------------------------


class _CountingClient:
    """decide 호출만 센다 — 규칙 밖 space id 는 레지스트리에 닿지 않아야 한다."""

    def __init__(self) -> None:
        self.targets: list[str] = []

    async def decide(
        self, presented: str, kind: ResourceKind, target: str, mode: Mode
    ) -> SimpleNamespace:
        self.targets.append(target)
        return SimpleNamespace(allowed=True, source=DecisionSource.FRESH)


def _gate_and_token() -> tuple[RegistryGate, _CountingClient, AccessToken]:
    client = _CountingClient()
    gate = RegistryGate(client=client, catalog=Catalog.under(REPO_ROOT))  # type: ignore[arg-type]
    return gate, client, gate._declared(RESEARCHER)  # noqa: SLF001


@pytest.mark.parametrize(
    "ref",
    [
        pytest.param("zzlongterm", id="bare-alias"),
        pytest.param(f"local:{WRITER}:zzlongterm", id="another-owner"),
        pytest.param("global::zz\x07al", id="c0-control"),
        pytest.param("global::zz\ud800al", id="lone-surrogate"),
        pytest.param("run:zz\x07own:alias", id="c0-control-in-owner"),
        pytest.param("global::zz\x7fal", id="del"),
        pytest.param("global::zz\x85al", id="c1"),
        pytest.param("global::zz\u202eal", id="bidi-cf"),
        pytest.param("global::zz\ue000al", id="private-use-co"),
        pytest.param("global::zz\u0378al", id="unassigned-cn"),
    ],
)
async def test_narrow_malformed_reference_skips_registry_and_logs_no_value(ref: str) -> None:
    gate, client, token = _gate_and_token()

    with structlog.testing.capture_logs() as logs:
        error = await refused(gate.narrow("cred", token, [ref], write=False))

    assert error.code == ErrorCode.VAL_002
    assert client.targets == [], "형식이 틀린 참조로 레지스트리를 불렀다"
    assert "zz" not in f"{logs}{error}{error.details}", "받은 값이 실렸다"


async def test_narrow_asks_up_to_the_target_limit_and_no_further() -> None:
    """참조는 규칙 안이어도 소유자를 채운 space id 가 상한을 넘을 수 있다 — 묻지 않고 거른다."""
    gate, client, token = _gate_and_token()
    at_limit = "global::" + "a" * (MAX_TARGET_CHARS - len("global:global:"))

    narrowed = await gate.narrow("cred", token, [at_limit, at_limit + "a"], write=False)

    assert [len(target) for target in client.targets] == [MAX_TARGET_CHARS]
    assert [space.ref for space in narrowed.spaces] == [at_limit]


class _ModeRecordingClient:
    """레지스트리가 무엇이든 허용한다 — 강제 지점이 어떤 mode 로 묻는지만 기록한다 (#365)."""

    def __init__(self) -> None:
        self.asked: dict[str, Mode] = {}

    async def decide(
        self, presented: str, kind: ResourceKind, target: str, mode: Mode
    ) -> SimpleNamespace:
        self.asked[target] = mode
        return SimpleNamespace(allowed=True, source=DecisionSource.FRESH)


async def test_narrow_asks_and_keeps_an_inherited_space_read_only_on_a_write() -> None:
    """판정이 rw 를 줘도 상속 space 는 읽기로 묻고 읽기로 담는다 — 자기 run space 는 쓰기다."""
    client = _ModeRecordingClient()
    gate = RegistryGate(client=client, catalog=Catalog.under(REPO_ROOT))  # type: ignore[arg-type]
    token = gate._declared(  # noqa: SLF001
        PLANNER,
        "fork-1",
        None,
        [("src", "scratch")],
    )

    narrowed = await gate.narrow("cred", token, ["run:src:scratch"], write=True)

    assert client.asked == {"run:src:scratch": Mode.RO}
    [space] = narrowed.spaces
    assert space.mode is MemoryMode.RO and space.writers == ()


# --- 사용자 에이전트의 global space (#1108) ----------------------------------


class _GlobalWritable:
    """선언에 더해 저장소의 global ``org`` 를 rw 로 연다 — writers 에 적힌 것과 같은 조건."""

    def __init__(self, declared: MemoryBaseline) -> None:
        self.declared = declared

    def allows(self, agent, target, mode, identity=None) -> bool:
        return target == "global:global:org" or self.declared.allows(agent, target, mode, identity)


async def test_a_user_agent_cannot_search_or_append_a_global_space(stack):
    stack.registry.baselines = {
        ResourceKind.MEMORY: _GlobalWritable(stack.registry.baselines[ResourceKind.MEMORY])
    }
    stack.registry.user_owned = lambda agent: agent == RESEARCHER
    user = stack.agent(stack.registry.issue_identity(RESEARCHER, "dep-1"))
    operator = stack.agent(stack.registry.issue_identity(WRITER, "dep-2"))

    await operator.append("global::org", **fact())
    await operator.search("태그", spaces=["global::org"])  # 색인은 비동기 — 거부되지 않는 것만 본다

    assert (await refused(user.search("태그", spaces=["global::org"]))).code == ErrorCode.MEM_001
    assert (await refused(user.append("global::org", **fact("b")))).code == ErrorCode.MEM_001
    assert "global::org" not in {s["space"] for s in await user.spaces()}
