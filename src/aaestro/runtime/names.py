"""Container names — fixed-length hashes recorded in the deployment store (#889).

컨테이너 · 사이드카 · 사이드카 네트워크의 이름을 (종류, 배포, 에이전트, 멤버) 의 해시로 짓고, 배포
저장소의 매핑 표에 적는다. 이름은 결정적으로 만들지만 **신원의 근거는 표다** — 재부착이 넘겨받은
옛 이름 (#476 · 그 이전) 의 컨테이너는 그 옛 이름 그대로 표에 오르고, 배포가 사는 동안 같은 키는
같은 이름을 쓴다 (재시작 · 재생성 포함). 사람이 읽을 정보는 라벨 (``aaestro.deployment`` ·
``aaestro.agent`` · ``aaestro.replica``) 에 남는다.

이름이 에이전트 이름에서 나오지 않으므로 길이 상한이 없고, 에이전트 이름을 ``dep-<hex>-x`` 꼴로
지어도 다른 배포의 이름과 겹치지 않는다.
"""

from __future__ import annotations

import hashlib
import threading
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, Final, Protocol

from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode

if TYPE_CHECKING:
    from collections.abc import Sequence

NAME_PREFIX: Final = "aaestro-"
NAME_HASH_CHARS: Final = 20
"""sha256 hex 앞부분의 길이 — 이름은 접두사와 합쳐 28자다."""


class NameKind(StrEnum):
    """이름이 가리키는 것 — 해시 입력과 표의 ``kind`` 열에 같은 값이 든다."""

    AGENT = "agent"
    SIDECAR = "sidecar"
    NETWORK = "network"


def hashed_name(kind: NameKind, deployment: str, agent: str, member: str = "") -> str:
    """The fixed-length name for one (kind, deployment, agent, member) key.

    ``member`` 는 레플리카 번호 · 서버 이름이고, 네트워크는 빈 문자열이다.
    """
    key = f"{kind}\0{deployment}\0{agent}\0{member}".encode()
    return NAME_PREFIX + hashlib.sha256(key).hexdigest()[:NAME_HASH_CHARS]


@dataclass(frozen=True)
class NameRow:
    """매핑 표의 한 행 — 이름과 그 이름의 주인."""

    name: str
    deployment_id: str
    agent: str
    kind: NameKind
    member: str = ""

    @property
    def key(self) -> tuple[str, str, str, str]:
        return (self.deployment_id, self.agent, self.kind.value, self.member)


class NameStore(Protocol):
    """Where the container name table lives — the deployment store implements it."""

    def ensure_name(self, row: NameRow) -> str:
        """The recorded name of ``row.key`` — records ``row`` first when the key has none.

        확인과 쓰기가 한 연산이다. 이름이 이미 다른 키의 것이면 RUNTIME/``RT_010`` (상태 충돌).
        """
        ...

    def names_of(self, deployment_id: str) -> Sequence[NameRow]: ...
    def name_owner(self, name: str) -> NameRow | None: ...
    def drop_names(self, deployment_id: str) -> None: ...


def name_taken(row: NameRow) -> AaestroError:
    """이름이 다른 키에 이미 적혀 있다 — 해시 충돌이거나 다른 배포가 넘겨받은 옛 이름이다."""
    return AaestroError(
        category=ErrorCategory.RUNTIME,
        code=ErrorCode.RT_010,
        message="container name is recorded for another key",
        agent=row.agent,
        details={"deployment_id": row.deployment_id, "kind": row.kind.value},
    )


class InMemoryNames:
    """한 프로세스 안의 매핑 표 — 테스트와 저장소 없는 조립용."""

    def __init__(self) -> None:
        self._rows: dict[tuple[str, str, str, str], NameRow] = {}
        # 표를 지킨다 — 런타임이 worker 스레드에서 부르므로 (#996) 확인과 쓰기 · 순회가 겹치지
        # 않게 잠근다. 재진입은 `ensure_name` → `name_owner` 때문이다
        self._lock = threading.RLock()

    def ensure_name(self, row: NameRow) -> str:
        with self._lock:
            found = self._rows.get(row.key)
            if found is not None:
                return found.name
            if self.name_owner(row.name) is not None:
                raise name_taken(row)
            self._rows[row.key] = row
            return row.name

    def names_of(self, deployment_id: str) -> Sequence[NameRow]:
        with self._lock:
            return [r for r in self._rows.values() if r.deployment_id == deployment_id]

    def name_owner(self, name: str) -> NameRow | None:
        with self._lock:
            return next((r for r in self._rows.values() if r.name == name), None)

    def drop_names(self, deployment_id: str) -> None:
        with self._lock:
            for key in [k for k, r in self._rows.items() if r.deployment_id == deployment_id]:
                del self._rows[key]


@dataclass
class ContainerNames:
    """Resolves the names the runtime creates and calls — always through the table.

    만들기 **전에** `ensure` 류로 이름을 얻는다 — 표에 있으면 그 이름, 없으면 해시를 적고 돌려준다.
    `find` 류는 적지 않는다: 이름을 찾기만 하는 쪽 (정리 · 조회) 이 행을 만들면 재부착이 옛 이름을
    넘겨받을 자리를 잃는다.
    """

    store: NameStore = field(default_factory=InMemoryNames)

    def ensure(
        self,
        kind: NameKind,
        deployment: str,
        agent: str,
        member: str = "",
        *,
        name: str | None = None,
    ) -> str:
        """표의 이름 — 없으면 ``name`` (생략하면 해시) 을 적는다."""
        chosen = name or hashed_name(kind, deployment, agent, member)
        return self.store.ensure_name(NameRow(chosen, deployment, agent, kind, member))

    def find(self, kind: NameKind, deployment: str, agent: str, member: str = "") -> str | None:
        """표의 이름 — 없으면 None (적지 않는다)."""
        wanted = (deployment, agent, kind.value, member)
        return next((r.name for r in self.store.names_of(deployment) if r.key == wanted), None)

    def agent(self, deployment: str, agent: str, replica: int) -> str:
        return self.ensure(NameKind.AGENT, deployment, agent, str(replica))

    def sidecar(self, deployment: str, agent: str, server: str) -> str:
        return self.ensure(NameKind.SIDECAR, deployment, agent, server)

    def network(self, deployment: str, agent: str) -> str:
        return self.ensure(NameKind.NETWORK, deployment, agent)

    def sidecars(self, deployment: str, agent: str) -> dict[str, str]:
        """이 배포 · 에이전트의 사이드카 서버 → 이름 (표에 있는 것만)."""
        return {
            r.member: r.name
            for r in self.store.names_of(deployment)
            if r.agent == agent and r.kind is NameKind.SIDECAR
        }


__all__ = [
    "NAME_HASH_CHARS",
    "NAME_PREFIX",
    "ContainerNames",
    "InMemoryNames",
    "NameKind",
    "NameRow",
    "NameStore",
    "hashed_name",
    "name_taken",
]
