"""A2A response budget at the control plane — ``POST /v1/access/a2a/deliver`` (#372).

피호출자가 응답 ``output`` 을 넘기면 control plane 이 (호출자 → 이 신원) 연결의 예산을 적용한다.
``reference`` 원문은 **호출자** 의 전달 디렉토리에만 남는다.
"""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from aaestro.access.baselines import A2ABaseline
from aaestro.access.model import ResourceKind
from aaestro.access.registry import (
    TICKET_TTL_S,
    VERIFIED_TICKET_KEEP_S,
    AccessRegistry,
    credential_hash,
)
from aaestro.access.store import TICKETS_PER_EDGE, InMemoryAccessStore
from aaestro.artifacts.delivery import DeliveredArtifactStore, delivered_store
from aaestro.artifacts.scope import DELIVERED_SCOPE
from aaestro.catalog import Catalog
from aaestro.core.agent import DELIVERED_KEYS, TRUNCATED_KEYS
from aaestro.orchestrator.access_api import DELIVER_BODY_LIMIT, DELIVER_ROUTE
from aaestro.orchestrator.control import create_app
from aaestro.orchestrator.runstore import InMemoryRunStore
from aaestro.protocols.a2a.server import _config
from tests.fixtures.access import agent, write
from tests.fixtures.keys import KEY_1, KEY_2, KEY_3
from tests.unit.runtime.test_deployments import graph_doc

# 선언 키는 ULID 다 (#1137) — 에이전트 셋과 예산별 그래프 넷
ALPHA, BETA, GAMMA = KEY_1, KEY_2, KEY_3
REFS = "01mahqfhm0m6dx39cf9s01crsf"
CUTS = "01mahqfhv3s20zfpm89ygf49an"
FAILS = "01mahqfj261kv70jm0nn8x1ex1"
PLAIN = "01mahqfj99b6a8xdvdsg4cbv75"
CONTROL = "control-token"
ENFORCER = "enforcer-token"
BIG = {"report": "word " * 2000, "note": "ok"}
BUDGETS = {
    REFS: {"tokens": 50, "overflow": "reference"},
    CUTS: {"tokens": 50, "overflow": "truncate"},
    FAILS: {"tokens": 50, "overflow": "fail"},
    PLAIN: None,
}


def workspace(tmp_path: Path) -> Catalog:
    """그래프마다 alpha(n1) → beta(n0) 한 연결 — gamma 는 노드지만 연결이 없다."""
    for name in (ALPHA, BETA, GAMMA):
        write(tmp_path / "agents" / name / "manifest.yaml", agent(name))
    for graph, budget in BUDGETS.items():
        doc = graph_doc(graph, [BETA, ALPHA, GAMMA])
        connection: dict = {"caller": "n1", "callee": "n0"}
        if budget is not None:
            connection["response_budget"] = budget
        doc["spec"]["connections"] = [connection]
        write(tmp_path / "graphs" / f"{graph}.yaml", doc)
    return Catalog.under(tmp_path)


@pytest.fixture
def state_root(tmp_path: Path) -> Path:
    return tmp_path / "state"


@pytest.fixture
def registry(tmp_path: Path, state_root: Path) -> AccessRegistry:
    catalog = workspace(tmp_path / "ws")
    store = InMemoryAccessStore()
    return AccessRegistry(
        store=store,
        catalog=catalog,
        baselines={ResourceKind.A2A: A2ABaseline(catalog, store)},
        delivery_root=state_root,
    )


@pytest.fixture
async def api(registry):
    app = create_app(
        InMemoryRunStore(),
        catalog=registry.catalog,
        token=CONTROL,
        access=registry,
        enforcer_token=ENFORCER,
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://cp"
    ) as client:
        yield client


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


FORGED = "0" * 64


def body(output: dict, ticket: str = FORGED) -> dict:
    return {"ticket_hash": ticket, "run_id": "run-1", "a2a_task_id": "t-1", "output": output}


def call(
    registry: AccessRegistry,
    graph: str,
    *,
    caller: str = ALPHA,
    callee: str = BETA,
    caller_deployment: str = "dep-1",
    callee_deployment: str = "dep-1",
    callee_graph: str | None = None,
) -> tuple[str, str]:
    """호출자가 표를 받고 피호출자가 그것을 확인한 호출 — (피호출자 자격, 표 해시).

    전달은 이 확인 기록으로만 호출자를 정한다 — 피호출자가 내미는 것은 표 해시뿐이다.
    """
    caller_credential = registry.issue_identity(caller, caller_deployment, graph=graph)
    callee_credential = registry.issue_identity(
        callee, callee_deployment, graph=callee_graph or graph
    )
    ticket, _ = registry.issue_ticket(caller_credential, callee)
    registry.verify_ticket(callee_credential, ticket)
    return callee_credential, credential_hash(ticket)


def files_under(root: Path) -> list[Path]:
    return sorted(p for p in root.rglob("*") if p.is_file()) if root.exists() else []


async def test_a_large_reference_response_is_substituted_and_kept_for_the_caller_only(
    api, registry, state_root
):
    callee, ticket = call(registry, REFS)

    answered = await api.post(DELIVER_ROUTE, json=body(BIG, ticket), headers=bearer(callee))

    assert answered.status_code == 200, answered.text
    output = answered.json()["output"]
    assert output["note"] == "ok"
    assert set(output["report"]) == DELIVERED_KEYS
    written = files_under(state_root)
    caller_dir = state_root / DELIVERED_SCOPE / "dep-1" / ALPHA / DELIVERED_SCOPE
    assert written and all(caller_dir in path.parents for path in written)
    assert written[0].read_text(encoding="utf-8") == BIG["report"]


@pytest.mark.parametrize("graph", [REFS, PLAIN])
async def test_a_response_within_budget_or_without_one_is_unchanged(
    api, registry, graph, state_root
):
    callee, ticket = call(registry, graph)
    output = BIG if graph == PLAIN else {"report": "short"}

    answered = await api.post(DELIVER_ROUTE, json=body(output, ticket), headers=bearer(callee))

    assert answered.status_code == 200, answered.text
    assert answered.json()["output"] == output
    assert files_under(state_root) == []


async def test_truncate_cuts_without_writing(api, registry, state_root):
    callee, ticket = call(registry, CUTS)

    answered = await api.post(DELIVER_ROUTE, json=body(BIG, ticket), headers=bearer(callee))

    assert answered.status_code == 200, answered.text
    assert set(answered.json()["output"]["report"]) == TRUNCATED_KEYS
    assert files_under(state_root) == []


async def test_fail_is_a_budget_val_002(api, registry):
    callee, ticket = call(registry, FAILS)

    answered = await api.post(DELIVER_ROUTE, json=body(BIG, ticket), headers=bearer(callee))

    assert answered.status_code == 400
    error = answered.json()["error"]
    assert (error["code"], error["details"]["kind"]) == ("VAL_002", "budget")
    assert "word" not in answered.text


@pytest.mark.parametrize(("who", "caller"), [(GAMMA, ALPHA), (BETA, GAMMA)])
async def test_an_identity_outside_the_connection_is_refused_and_writes_nothing(
    api, registry, state_root, who, caller
):
    """연결의 피호출자가 아닌 신원 · 선언되지 않은 호출자 — 남의 디렉토리에 쓰지 못한다."""
    credential, ticket = call(registry, REFS, caller=caller, callee=who)

    answered = await api.post(DELIVER_ROUTE, json=body(BIG, ticket), headers=bearer(credential))

    assert answered.status_code == 403
    assert answered.json()["error"]["code"] == "ACC_001"
    assert files_under(state_root) == []


async def test_a_ticket_across_deployments_is_never_delivered(api, registry, state_root):
    """배포 간 직접 호출은 verify 에서 거절돼 확인 기록이 없다 — 전달도 ACC_001 이다 (#933)."""
    callee, ticket = call(registry, REFS, callee_deployment="dep-2")

    answered = await api.post(DELIVER_ROUTE, json=body(BIG, ticket), headers=bearer(callee))

    assert answered.status_code == 403
    assert answered.json()["error"]["code"] == "ACC_001"
    assert files_under(state_root) == []


@pytest.mark.parametrize("token", [None, "made-up", ENFORCER])
async def test_no_agent_credential_is_401_before_routing(api, token):
    headers = bearer(token) if token else {}

    answered = await api.post(DELIVER_ROUTE, json=body(BIG), headers=headers)

    assert answered.status_code == 401


async def test_the_control_token_is_not_an_agent_identity(api):
    answered = await api.post(DELIVER_ROUTE, json=body(BIG), headers=bearer(CONTROL))

    assert answered.status_code == 403
    assert answered.json()["error"]["code"] == "ACC_001"


async def test_reference_without_a_root_is_graph_001(tmp_path):
    catalog = workspace(tmp_path / "ws")
    store = InMemoryAccessStore()
    registry = AccessRegistry(
        store=store, catalog=catalog, baselines={ResourceKind.A2A: A2ABaseline(catalog, store)}
    )
    app = create_app(
        InMemoryRunStore(), catalog=catalog, token=CONTROL, access=registry, enforcer_token=ENFORCER
    )
    callee, ticket = call(registry, REFS)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://cp"
    ) as client:
        answered = await client.post(DELIVER_ROUTE, json=body(BIG, ticket), headers=bearer(callee))

    assert answered.json()["error"]["code"] == "GRAPH_001"


@pytest.mark.parametrize("field", ["ticket_hash", "run_id", "a2a_task_id"])
async def test_identifiers_are_checked_and_not_echoed(api, registry, field):
    callee, ticket = call(registry, REFS)
    sent = body({"a": "b"}, ticket) | {field: " evil\n"}

    answered = await api.post(DELIVER_ROUTE, json=sent, headers=bearer(callee))

    assert answered.status_code == 400
    assert answered.json()["error"]["code"] == "VAL_002"
    assert "evil" not in answered.text


async def test_the_body_cap_is_4_mib_and_matches_agentd(api, registry):
    from aaestro.agentd.server import MAX_BODY_BYTES

    callee, ticket = call(registry, PLAIN)
    # 1 MiB (control plane 기본 상한) 를 넘어도 이 라우트는 받는다
    fits = await api.post(
        DELIVER_ROUTE,
        json=body({"report": "x" * (2 * 1024 * 1024)}, ticket),
        headers=bearer(callee),
    )
    over = await api.post(
        DELIVER_ROUTE,
        content=b'{"output": "' + b"x" * DELIVER_BODY_LIMIT + b'"}',
        headers=bearer(callee) | {"Content-Type": "application/json"},
    )

    assert DELIVER_BODY_LIMIT == MAX_BODY_BYTES
    assert fits.status_code == 200, fits.text[:200]
    assert over.status_code == 413
    assert over.json()["error"]["code"] == "VAL_002"


@pytest.mark.parametrize("sent", ["absent", "", "A" * 64, "x"])
async def test_a_missing_or_malformed_ticket_hash_is_refused_before_anything_is_written(
    api, registry, state_root, sent
):
    callee, _ = call(registry, REFS)
    payload = body(BIG)
    if sent == "absent":
        del payload["ticket_hash"]
    else:
        payload["ticket_hash"] = sent

    answered = await api.post(DELIVER_ROUTE, json=payload, headers=bearer(callee))

    assert answered.status_code == 400
    assert answered.json()["error"]["code"] in ("VAL_001", "VAL_002")
    assert "word" not in answered.text
    assert files_under(state_root) == []


async def test_a_callee_cannot_claim_a_call_it_never_verified(api, registry, state_root):
    """침해된 피호출자 (다른 배포 dep-X) 가 정당한 호출 (dep-Y) 의 디렉토리에 쓰지 못한다.

    호출자 · 배포는 본문이 아니라 이 피호출자 신원이 확인한 표의 기록이 정한다 — 다른 신원이 확인한
    표 (같은 이름의 beta 라도) 와 지어낸 해시는 기록이 없다.
    """
    _, others_ticket = call(registry, REFS, caller_deployment="dep-Y", callee_deployment="dep-Y")
    rogue = registry.issue_identity(BETA, "dep-X", graph=PLAIN)

    for ticket in (others_ticket, FORGED):
        answered = await api.post(DELIVER_ROUTE, json=body(BIG, ticket), headers=bearer(rogue))

        assert answered.status_code == 403
        assert answered.json()["error"]["code"] == "ACC_001"
    assert files_under(state_root) == []


async def test_a_ticket_that_was_never_allowed_leaves_no_record(api, registry, state_root):
    """확인했지만 거부된 표 (연결 없음) 는 기록되지 않는다."""
    caller = registry.issue_identity(GAMMA, "dep-1", graph=REFS)
    callee = registry.issue_identity(BETA, "dep-1", graph=REFS)
    ticket, _ = registry.issue_ticket(caller, BETA)
    assert not registry.verify_ticket(callee, ticket).allowed

    answered = await api.post(
        DELIVER_ROUTE, json=body(BIG, credential_hash(ticket)), headers=bearer(callee)
    )

    assert answered.json()["error"]["code"] == "ACC_001"
    assert files_under(state_root) == []


async def test_the_record_outlives_the_ticket_by_the_task_deadline_and_then_expires(
    api, registry, state_root, monkeypatch
):
    """표가 만료되고 엣지당 정리로 지워져도 진행 중 태스크는 전달한다 — 기록의 만료까지만."""
    caller = registry.issue_identity(ALPHA, "dep-1", graph=REFS)
    callee = registry.issue_identity(BETA, "dep-1", graph=REFS)
    issued = registry.clock()
    first, _ = registry.issue_ticket(caller, BETA)
    assert registry.verify_ticket(callee, first).allowed
    ticket = credential_hash(first)
    for _ in range(TICKETS_PER_EDGE):
        registry.issue_ticket(caller, BETA)  # 같은 엣지의 새 표가 옛 표를 밀어낸다
    assert registry.store.ticket(ticket) is None
    # 받은 태스크의 마감 상한은 피호출자 입구가 정한다 — 기록은 그 끝까지 살아 있어야 한다
    deadline = _config({"timeout_s": 10.0**12}).timeout_s

    monkeypatch.setattr(registry, "clock", lambda: issued + TICKET_TTL_S + deadline)
    kept = await api.post(DELIVER_ROUTE, json=body(BIG, ticket), headers=bearer(callee))
    last = issued + TICKET_TTL_S + VERIFIED_TICKET_KEEP_S
    monkeypatch.setattr(registry, "clock", lambda: last + 1)
    expired = await api.post(DELIVER_ROUTE, json=body(BIG, ticket), headers=bearer(callee))

    assert kept.status_code == 200, kept.text
    assert set(kept.json()["output"]["report"]) == DELIVERED_KEYS
    assert expired.json()["error"]["code"] == "ACC_001"


async def test_a_revoked_caller_identity_cannot_be_delivered_to(api, registry, state_root):
    callee, ticket = call(registry, REFS, caller_deployment="dep-gone")
    registry.revoke_deployment("dep-gone")

    answered = await api.post(DELIVER_ROUTE, json=body(BIG, ticket), headers=bearer(callee))

    assert answered.json()["error"]["code"] == "ACC_001"
    assert files_under(state_root) == []


@pytest.mark.parametrize(
    ("caller_graph", "callee_graph", "substituted"),
    [(PLAIN, REFS, False), (REFS, PLAIN, True)],
)
async def test_the_callers_graph_picks_the_budget_and_the_directory(
    api, registry, state_root, caller_graph, callee_graph, substituted
):
    """같은 배포의 호출 — 호출을 허가한 쪽 (호출자 그래프의 연결) 의 예산이 적용되고 원문은
    호출자 배포 디렉토리에 남는다. 같은 배포에 두 그래프는 실제 발급에서는 나오지 않는 인위적
    조합이다 — 호출자 그래프 기준 선택만 떼어 본다."""
    callee, ticket = call(registry, caller_graph, callee_graph=callee_graph)

    answered = await api.post(DELIVER_ROUTE, json=body(BIG, ticket), headers=bearer(callee))

    assert answered.status_code == 200, answered.text
    output = answered.json()["output"]
    if not substituted:
        assert output == BIG
        assert files_under(state_root) == []
        return
    assert set(output["report"]) == DELIVERED_KEYS
    written = files_under(state_root)
    caller_dir = state_root / DELIVERED_SCOPE / "dep-1" / ALPHA
    assert written and all(caller_dir in path.parents for path in written)


# --- 넘겨받은 전달 참조 (항목 5) ---------------------------------------------------


async def own_original(state_root: Path, deployment: str = "dep-1") -> str:
    """피호출자 beta 가 앞서 받은 원문 — 자기 배포 · 자기 디렉토리에 있다."""
    own = delivered_store(state_root, deployment, BETA)
    return await own.put(f"delivery/g/run/a2a.{BETA}/prior", b"the forwarded original")


@pytest.mark.parametrize("graph", [REFS, CUTS, PLAIN])
async def test_a_forwarded_reference_is_copied_to_the_callers_directory(
    api, registry, state_root, graph
):
    callee, ticket = call(registry, graph)
    ref = await own_original(state_root)
    value = {"summary": "the forwarded", "artifact_ref": ref, "tokens": 6}

    answered = await api.post(
        DELIVER_ROUTE, json=body({"report": value, "note": "ok"}, ticket), headers=bearer(callee)
    )

    assert answered.status_code == 200, answered.text
    output = answered.json()["output"]
    assert output["note"] == "ok"
    moved = output["report"]
    assert {k: v for k, v in moved.items() if k != "artifact_ref"} == {
        "summary": "the forwarded",
        "tokens": 6,
    }
    assert moved["artifact_ref"] != ref
    mine = delivered_store(state_root, "dep-1", ALPHA)
    assert await mine.get(moved["artifact_ref"]) == b"the forwarded original"


async def test_one_original_behind_several_fields_is_copied_once(
    api, registry, state_root, monkeypatch
):
    callee, ticket = call(registry, REFS)
    ref = await own_original(state_root)
    puts: list[str] = []
    real_put = DeliveredArtifactStore.put

    async def counting_put(self, key, data):
        puts.append(key)
        return await real_put(self, key, data)

    monkeypatch.setattr(DeliveredArtifactStore, "put", counting_put)
    value = {"summary": "the forwarded", "artifact_ref": ref, "tokens": 6}

    answered = await api.post(
        DELIVER_ROUTE, json=body({"a": value, "b": dict(value)}, ticket), headers=bearer(callee)
    )

    assert answered.status_code == 200, answered.text
    output = answered.json()["output"]
    assert output["a"]["artifact_ref"] == output["b"]["artifact_ref"] != ref
    assert len(puts) == 1


@pytest.mark.parametrize(
    "ref",
    [
        f"artifact://orchestrator--delivered/delivery/g/run/a2a.{BETA}/missing",
        "artifact://orchestrator--delivered/" + "x" * 4000,
    ],
    ids=["missing", "oversized"],
)
async def test_a_reference_without_the_callees_original_is_budgeted_as_a_raw_value(
    api, registry, state_root, ref
):
    """원문이 없는 참조는 모양만 같은 값이다 — 면제받지 못하고 원시 값으로 예산을 받는다."""
    callee, ticket = call(registry, REFS)
    value = {"summary": "s", "artifact_ref": ref, "tokens": 1}

    answered = await api.post(
        DELIVER_ROUTE,
        json=body({"report": value, "pad": "word " * 30}, ticket),
        headers=bearer(callee),
    )

    assert answered.status_code == 200, answered.text
    report = answered.json()["output"]["report"]
    if len(ref) > 1000:
        # 큰 가짜 참조는 치환된다 — 원문 (그 값의 글) 은 호출자 디렉토리에 남는다
        assert set(report) == DELIVERED_KEYS and report["artifact_ref"] != ref
        mine = delivered_store(state_root, "dep-1", ALPHA)
        assert ref in (await mine.get(report["artifact_ref"])).decode()
    else:
        # 작은 값은 치환해도 줄지 않는다 — 그대로 간다 (복사하지 않는다)
        assert report == value
        assert files_under(state_root / DELIVERED_SCOPE / "dep-1" / ALPHA) == []


async def test_several_references_without_originals_all_lose_the_exemption(
    api, registry, state_root
):
    """원문 없는 참조가 여럿이어도 각각 원시 값이다 — 치환 객체 모양이라고 면제받지 않는다."""
    callee, ticket = call(registry, CUTS)
    prefix = f"artifact://orchestrator--delivered/delivery/g/run/a2a.{BETA}/"
    output = {
        f"r{n}": {
            "summary": "s" * 200,
            "artifact_ref": prefix + f"missing-{n}-" + "k" * 120,
            "tokens": 10**6,
        }
        for n in range(3)
    }

    answered = await api.post(DELIVER_ROUTE, json=body(output, ticket), headers=bearer(callee))

    assert answered.status_code == 200, answered.text
    cut = answered.json()["output"]
    assert all(set(value) == TRUNCATED_KEYS for value in cut.values())
    assert all(value["tokens"] < 10**6 for value in cut.values())


@pytest.mark.parametrize("graph", [REFS, CUTS, PLAIN])
async def test_a_caller_without_a_deployment_has_no_directory(api, registry, state_root, graph):
    """배포 없는 호출자 — reference 만 원문을 둘 곳이 없어 GRAPH_001, 나머지는 전달된다."""
    callee, ticket = call(registry, graph, caller_deployment="", callee_deployment="")

    answered = await api.post(DELIVER_ROUTE, json=body(BIG, ticket), headers=bearer(callee))

    assert files_under(state_root) == []
    if graph == REFS:
        assert answered.json()["error"]["code"] == "GRAPH_001"
        return
    assert answered.status_code == 200, answered.text
    report = answered.json()["output"]["report"]
    if graph == PLAIN:
        assert report == BIG["report"]
    else:
        assert set(report) == TRUNCATED_KEYS
