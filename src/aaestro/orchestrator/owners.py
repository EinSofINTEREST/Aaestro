"""Request principals and ownership checks (#1107).

요청 주체 (운영자 하나 | 사용자 이름) 와 소유 판정. 소유자 기록은 계정 저장소
(`accounts.SqliteAccountStore.owners`) 에 있다. 남의 자원은 없는 자원과 같은 ``NF_001`` 로 답한다 —
응답으로 남의 키 존재가 드러나지 않게.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from aaestro.catalog import not_found
from aaestro.core.compaction import SummarizePolicy
from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.core.manifest import agent_ref_parts
from aaestro.runtime.images import image_tag

if TYPE_CHECKING:
    from aaestro.core.manifest import AgentManifest
    from aaestro.core.topology import GraphTopology
    from aaestro.orchestrator.accounts import SqliteAccountStore
    from aaestro.runtime.deployments import DeploymentRecord

# 사용자 이름 규칙 (`login.USERNAME_PATTERN`) 이 받지 않는 `@` 로 시작해 어떤 이름과도 겹치지 않는다
OPERATOR = "@operator"
"""The operator principal — operator token, operator session, channel token or no token."""


def require_owner(store: SqliteAccountStore, principal: str, kind: str, key: str) -> None:
    """Pass the operator always; a user only for a key they own, else ``NF_001`` like a missing key.

    운영자는 언제나 통과한다. 사용자는 그 키의 주인이 자기일 때만 — 남의 키 (운영자 것 포함) 와
    없는 키는 같은 ``NF_001`` 이다. 저장소 오류 (``STOR_003``) 는 그대로 올린다.
    """
    if not _owns(store, principal, kind, key):
        raise not_found(kind, key)


def require_run_owner(store: SqliteAccountStore, principal: str, run_id: str, graph: str) -> None:
    """A run belongs to its graph's owner — refuse like an unknown run (`RunRecord.graph`)."""
    # 순환 import 를 피해 함수 안에서 — control 이 이 모듈의 OPERATOR 를 쓴다
    from aaestro.orchestrator.control import unknown_run

    # 그래프 키가 새지 않게 run 의 없음과 같은 응답이다
    if not _owns(store, principal, "graph", graph):
        raise unknown_run(run_id)


def owns_deployment(principal: str, record: DeploymentRecord) -> bool:
    """A deployment belongs to whoever deployed it (#1109) — not to its graph's owner.

    운영자는 모든 배포를 본다. 운영자가 사용자 그래프를 배포하면 그 배포는 운영자 것이다.
    """
    return principal == OPERATOR or record.deployer == principal


def owned_deployments(
    principal: str, records: Iterable[DeploymentRecord]
) -> list[DeploymentRecord]:
    """The deployments ``principal`` sees — every one for the operator (#1109)."""
    return [r for r in records if owns_deployment(principal, r)]


def require_deployment_owner(principal: str, record: DeploymentRecord) -> None:
    """Refuse someone else's deployment like an unknown one (``NF_001``, #1109)."""
    from aaestro.runtime.deployments import not_deployed

    if not owns_deployment(principal, record):
        raise not_deployed(record.deployment_id)


def external_access(store: SqliteAccountStore | None, manifest: AgentManifest) -> dict[str, Any]:
    """An agent's outside-reach approval state (#1108): not_required, pending or approved.

    운영자 소유 · 대상 없음 · 계정 저장소 없는 구성은 ``not_required`` 다. 승인은 지금 지문과
    같을 때만 ``approved`` — 대상이 바뀌면 다시 ``pending`` 이다.
    """
    from aaestro.deploy import external_fingerprint, external_targets, shown_targets

    targets = external_targets(manifest)
    fingerprint = external_fingerprint(targets)
    state = "not_required"
    if store is not None and targets and store.owner("agent", manifest.name) != OPERATOR:
        approved = store.external_approval(manifest.name) == fingerprint
        state = "approved" if approved else "pending"
    return {"state": state, "targets": shown_targets(targets), "fingerprint": fingerprint}


def _owns(store: SqliteAccountStore, principal: str, kind: str, key: str) -> bool:
    return principal == OPERATOR or store.owner(kind, key) == principal


@dataclass(frozen=True)
class UserScope:
    """What one user sees and may reference (#1108) — their own keys and their member groups.

    한 요청 안에서 한 번 읽어 고정한다. 운영자 · 계정 저장소 없는 구성에는 만들지 않는다.
    """

    principal: str
    agents: frozenset[str]
    graphs: frozenset[str]
    groups: frozenset[str]

    @classmethod
    def of(cls, store: SqliteAccountStore, principal: str) -> UserScope:
        return cls(
            principal=principal,
            agents=store.owned_keys("agent", principal),
            graphs=store.owned_keys("graph", principal),
            groups=store.member_groups(principal),
        )

    def sees(self, kind: str, key: str) -> bool:
        """``kind`` 는 ``agent`` · ``graph`` · ``group`` — 그 밖은 보이지 않는다."""
        keys = {"agent": self.agents, "graph": self.graphs, "group": self.groups}.get(kind)
        return keys is not None and key in keys

    def check_graph(
        self,
        topology: GraphTopology,
        *,
        agents: Iterable[str] = (),
        graphs: Iterable[str] = (),
    ) -> None:
        """노드 에이전트 · 서브그래프 · compactor 가 자기 키만 가리키는지.

        아니면 없는 키와 같은 ``NF_001`` 이다.

        ``agents`` · ``graphs`` 는 같은 요청의 초안 키 (validate · 일괄 PUT) — 저장된 것처럼 본다.
        """
        own_agents = self.agents | frozenset(agents)
        own_graphs = self.graphs | frozenset(graphs)
        refs = [("agent", node.agent) for node in topology.spec.nodes if node.agent]
        refs += [("graph", node.graph) for node in topology.spec.nodes if node.graph]
        refs += [
            ("agent", policy.compactor)
            for policy in topology.spec.state.compaction.values()
            if isinstance(policy, SummarizePolicy)
        ]
        for kind, ref in refs:
            key = agent_ref_parts(ref)[0]
            if key not in (own_agents if kind == "agent" else own_graphs):
                raise not_found(kind, key)

    def check_agent(self, manifest: AgentManifest, *, base_image: str | None) -> None:
        """그룹은 멤버 그룹 (``NF_001``), 이미지는 미선언 · base · 자기 태그 (``VAL_002``)."""
        group = manifest.metadata.group
        if group is not None and group not in self.groups:
            raise not_found("group", group)
        image = manifest.spec.runtime.image
        if image is None or image in {
            base_image,
            image_tag(manifest.name, manifest.metadata.version),
        }:
            return
        # 받은 값은 싣지 않는다 — 사유만
        raise AaestroError(
            category=ErrorCategory.VALIDATION,
            code=ErrorCode.VAL_002,
            message="runtime.image must be unset, the agent base image or this agent's build tag",
            details={"field": "runtime.image", "reason": "not_allowed"},
        )
