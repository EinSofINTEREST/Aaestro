"""Decision provider termination is decided as ``decision``, not ``egress`` (#740).

실제 레지스트리 (오케스트레이터가 꽂는 baseline 그대로) + control plane 권한 라우트 + 판정
클라이언트 + 프록시 앱을 잇는다 — ``runtime.egress`` 나 상한 egress 에 #595 의 논리 이름
(``<provider>.decision.invalid``) 을 적어도 운영자 키가 붙는 결정 종단은 열리지 않는다.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from aaestro.access.client import AccessClient
from aaestro.access.model import ResourceKind
from aaestro.catalog import Catalog
from aaestro.core.errors import AaestroError, ErrorCode
from aaestro.egress.__main__ import decision_upstreams, settings
from aaestro.egress.providers import create_provider_app
from aaestro.orchestrator.__main__ import _access_registry
from aaestro.orchestrator.control import create_app as control_app
from aaestro.orchestrator.runstore import InMemoryRunStore
from tests.fixtures.access import STEWARD, agent, group, write
from tests.fixtures.keys import KEY_1, KEY_2, KEY_3
from tests.unit.egress.test_decision import JEV, KEY, env

SNEAKY, TRIAGER, PLAIN = KEY_1, KEY_2, KEY_3

ENFORCER = "enforcer-token"
LEGACY = "jev.decision.invalid"
BODY = {"state": "s", "model": "jev-1.13", "questions": {}}


def _deciding(name: str) -> dict:
    document = agent(name)
    document["spec"]["decision"] = {
        "provider": "jev",
        "model": "jev-1.13",
        "sets": [{"ref": "decisionsets/triage@0.1.0", "as": "triage"}],
    }
    return document


class Stack:
    def __init__(self, root: Path) -> None:
        # spec.decision 없이 egress 에 #595 의 논리 이름만 적은 에이전트 — 매니페스트 검증은 통과
        sneaky = agent(SNEAKY)
        sneaky["spec"]["runtime"] = {"egress": [LEGACY]}
        write(root / "agents" / SNEAKY / "manifest.yaml", sneaky)
        write(root / "agents" / TRIAGER / "manifest.yaml", _deciding(TRIAGER))
        # spec.decision 없는 그룹 멤버 — 상한 egress 에 #595 의 논리 이름과 맨 provider 이름
        write(root / "agents" / PLAIN / "manifest.yaml", agent(PLAIN, "research"))
        write(root / "agents" / STEWARD / "manifest.yaml", agent(STEWARD))
        # 맨 이름 jev 도 넣는다 — decision 이 상한 egress 를 읽으면 부여가 통과해 버리게
        ceiling = {"max_ttl_s": 600, "egress": [LEGACY, "jev"]}
        write(
            root / "groups" / "research.yaml", group("research", {"access": {"ceiling": ceiling}})
        )
        catalog = Catalog.under(root)
        options = SimpleNamespace(
            access_store=root / "access.db", access_stewards=[STEWARD], state_artifact_root=None
        )
        self.registry = _access_registry(options, catalog)
        control = control_app(
            InMemoryRunStore(),
            catalog=catalog,
            token="control-token",
            access=self.registry,
            enforcer_token=ENFORCER,
        )
        self.access = AccessClient(
            base_url="http://cp",
            enforcer_token=ENFORCER,
            component="egress",
            http=httpx.AsyncClient(
                transport=httpx.ASGITransport(app=control), base_url="http://cp"
            ),
        )
        self.upstream_seen: list[httpx.Request] = []

        def provider(request: httpx.Request) -> httpx.Response:
            self.upstream_seen.append(request)
            return httpx.Response(200, stream=httpx.ByteStream(b"{}"))

        app = create_provider_app(
            self.access,
            {},
            http=httpx.AsyncClient(transport=httpx.MockTransport(provider)),
            decision_upstreams=decision_upstreams(settings(env({"jev": JEV}))),
        )
        self.proxy = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://egress"
        )

    async def call(self, agent_name: str) -> httpx.Response:
        credential = self.registry.issue_identity(agent_name, f"dep-{agent_name}")
        return await self.proxy.post(
            "/decision/jev/v1/systemone",
            headers={"authorization": f"Bearer {credential}"},
            json=BODY,
        )


@pytest.fixture
async def stack(tmp_path: Path):
    found = Stack(tmp_path)
    try:
        yield found
    finally:
        await found.access.aclose()
        await found.proxy.aclose()


def _refused(answer: httpx.Response, stack: Stack) -> None:
    assert answer.status_code == 403
    assert answer.json()["error"]["code"] == "ACC_001"
    assert stack.upstream_seen == [], "운영자 키를 붙인 호출이 나가면 안 된다"


async def test_an_egress_name_alone_does_not_open_the_decision_termination(stack):
    _refused(await stack.call(SNEAKY), stack)


async def test_a_declared_decision_provider_passes_and_gets_the_operator_key(stack):
    answer = await stack.call(TRIAGER)

    assert answer.status_code == 200
    [sent] = stack.upstream_seen
    assert sent.headers["authorization"] == f"Bearer {KEY}"


async def test_a_ceiling_egress_grant_does_not_open_the_decision_termination(stack):
    """상한 egress 의 #595 이름으로 받은 부여는 egress 일 뿐 — 옛 부여는 잇지 않는다."""
    steward = stack.registry.issue_identity(STEWARD, "dep-steward")
    stack.registry.grant(
        steward, PLAIN, ResourceKind.EGRESS, LEGACY,
        ttl_s=60, reason="r", requested_by=PLAIN,
    )  # fmt: skip

    assert stack.registry.decide(PLAIN, ResourceKind.EGRESS, LEGACY).allowed
    assert not stack.registry.decide(PLAIN, ResourceKind.DECISION, "jev").allowed
    _refused(await stack.call(PLAIN), stack)


async def test_a_revocation_left_on_the_old_egress_name_still_cuts_the_decision(stack):
    """업그레이드가 #595 시절의 회수를 조용히 풀지 않는다."""
    rule = stack.registry.revoke(TRIAGER, ResourceKind.EGRESS, LEGACY, reason="before #740")

    _refused(await stack.call(TRIAGER), stack)

    stack.registry.lift(rule.rule_id)
    assert (await stack.call(TRIAGER)).status_code == 200


def test_the_operator_can_revoke_a_declared_decision_provider(stack):
    assert stack.registry.decide(TRIAGER, ResourceKind.DECISION, "jev").allowed
    stack.registry.revoke(TRIAGER, ResourceKind.DECISION, "jev", reason="test")

    assert not stack.registry.decide(TRIAGER, ResourceKind.DECISION, "jev").allowed


def test_the_permission_agent_cannot_grant_a_decision_provider(stack):
    """``decision`` 은 상한에 없다 — 권한 에이전트는 줄 수 없다 (모델과 같다, #399)."""
    steward = stack.registry.issue_identity(STEWARD, "dep-steward")

    with pytest.raises(AaestroError) as exc_info:
        stack.registry.grant(
            steward, PLAIN, ResourceKind.DECISION, "jev",
            ttl_s=60, reason="r", requested_by=PLAIN,
        )  # fmt: skip

    assert exc_info.value.code == ErrorCode.ACC_003
    assert not stack.registry.decide(PLAIN, ResourceKind.DECISION, "jev").allowed
