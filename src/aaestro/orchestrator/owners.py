"""Request principals and ownership checks (#1107).

요청 주체 (운영자 하나 | 사용자 이름) 와 소유 판정. 소유자 기록은 계정 저장소
(`accounts.SqliteAccountStore.owners`) 에 있다. 남의 자원은 없는 자원과 같은 ``NF_001`` 로 답한다 —
응답으로 남의 키 존재가 드러나지 않게.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from aaestro.catalog import not_found

if TYPE_CHECKING:
    from aaestro.orchestrator.accounts import SqliteAccountStore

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


def require_deployment_owner(
    store: SqliteAccountStore, principal: str, deployment_id: str, graph: str
) -> None:
    """A deployment belongs to its graph's owner — refuse like an unknown deployment."""
    from aaestro.runtime.deployments import not_deployed

    if not _owns(store, principal, "graph", graph):
        raise not_deployed(deployment_id)


def _owns(store: SqliteAccountStore, principal: str, kind: str, key: str) -> bool:
    return principal == OPERATOR or store.owner(kind, key) == principal
