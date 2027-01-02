"""Deploying a graph — validated, launched as real containers, torn down cleanly.

`AgentLauncher` 는 기동·감시·재시작을 다 갖고 있었지만 **소유자가 없었다** (#243).
컨테이너를 띄우는 것은 compose 뿐이었고, "그래프를 배포한다" 는 동작이 시스템에
존재하지 않았다. 여기가 그 소유자다 — control plane 프로세스가 이것을 들고 있다.

01 Deploy 단계를 그대로 따른다: 검증 → 기동 → health OK → 기록. 하나라도 실패하면
**띄운 것을 되감는다** — 부분 기동은 없다 (03 MCP Startup 과 같은 원칙).
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import dataclasses
import functools
import json
import secrets
import sqlite3
import threading
import time
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Collection,
    Coroutine,
    Iterable,
    Mapping,
    Sequence,
)
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, Final, Protocol, cast, runtime_checkable
from urllib.parse import quote, urlsplit

import httpx
import structlog

from aaestro.access.client import ACCESS_URL_ENV
from aaestro.access.model import ACCESS_CREDENTIAL_ENV
from aaestro.artifacts.delivery import DELIVERED_DIR_MODE, delivered_root
from aaestro.core.errors import (
    AaestroError,
    ErrorCategory,
    ErrorCode,
    RetryPolicy,
)
from aaestro.core.identifiers import new_ulid
from aaestro.core.manifest import MANIFEST_ENV, agent_name
from aaestro.core.sqlite import sqlite_transient
from aaestro.decision import (
    DECISION_KIND_ENV,
    DECISION_PROXY_PREFIX,
    DECISION_TIMEOUT_ENV,
    DECISION_URL_ENV,
)
from aaestro.protocols.a2a.allowlist import ALLOW_TOKEN_MODE_ENV, admit_token_mode
from aaestro.protocols.mcp.transport import ACCESS_ASK_TIMEOUT_ENV, MCP_PROXY_URL_ENV
from aaestro.resilience import retrying
from aaestro.resilience import settle_thread as _settle
from aaestro.runtime.docker.engine import AGENT_LABEL, ContainerHandle
from aaestro.runtime.images import declared_modules, image_tag
from aaestro.runtime.launcher import LaunchedAgent, MemoryEndpoint
from aaestro.runtime.lifecycle import AgentState
from aaestro.runtime.names import (
    ContainerNames,
    InMemoryNames,
    NameKind,
    NameRow,
    hashed_name,
    name_taken,
)
from aaestro.runtime.scope import plan_secrets, proxy_terminated, secret_env
from aaestro.runtime.secret_source import EnvSecretSource, SecretSource
from aaestro.runtime.sidecars import ROLE_LABEL, SIDECAR_ROLE, McpSidecars, sidecars_of
from aaestro.runtime.spec import (
    A2A_EDGES_ENV,
    A2A_PEER_NAMES_ENV,
    A2A_PEERS_ENV,
    A2A_PORT_LABEL,
    A2A_SECRET_ENV,
    ARTIFACT_ROOT_PATH,
    DEFAULT_CONTROL_PORT,
    DEPLOYMENT_LABEL,
    WRITABLE_TMPFS,
    build_container_spec,
    legacy_container_name,
    prehash_container_name,
)

if TYPE_CHECKING:
    from aaestro.access.registry import AccessRegistry
    from aaestro.authoring import Author
    from aaestro.catalog import Catalog
    from aaestro.config import UserLimits
    from aaestro.core.manifest import AgentManifest, GroupManifest, ModelOverride
    from aaestro.core.topology import GraphTopology
    from aaestro.runtime.launcher import AgentLauncher
    from aaestro.runtime.sidecars import ProxyAttachment

log = structlog.get_logger(__name__)

UNWIND_WRITE_RETRY = RetryPolicy(
    max_attempts=3,
    initial_delay_s=0.5,
    max_delay_s=2.0,
    retryable_categories=(ErrorCategory.STORAGE,),
)
"""되감기의 FAILED · LOST, 해체의 기록 맞춤 · LOST · STOPPED 쓰기 재시도.

일시 저장소 오류 (`STOR_003` retryable) 만 다시 시도한다."""

OPERATOR_DEPLOYER: Final = "@operator"
"""운영자 주체 — `aaestro.orchestrator.owners.OPERATOR` 와 같은 값 (runtime 은 orchestrator 를
import 하지 않는다). 배포 기록의 deployer 기본값이다 (#1109)."""
DEFAULT_READY_TIMEOUT_S = 60.0
DEFAULT_READY_POLL_S = 0.5
DECLARATION_LOCK_POLL_S = 0.05
"""선언 저장이 쥔 잠금을 다시 묻는 간격 — 저장은 짧다 (#849)."""
DECLARATION_LOCK_WARN_S = 5.0
"""잠금을 이만큼 기다리면 WARN 을 한 번 남긴다 — 상한은 두지 않는다 (저장 쪽도 끝없이 기다린다)."""
PROXY_PROVIDERS_PATH = "/v1/providers"
"""프록시가 실제로 중계하는 provider 목록 — ``egress/providers.py`` ``PROVIDERS_PATH`` 와 같다.

runtime 은 egress 패키지 (FastAPI 앱) 를 import 하지 않는다 — 경로 문자열만 공유한다."""
DELIVERED_MOUNT_PATH: Final = f"{ARTIFACT_ROOT_PATH}/delivered"
"""오케스트레이터가 전달한 원문의 컨테이너 안 위치.

agentd 가 ``AAESTRO_ARTIFACT_ROOT/delivered`` 로 읽는다."""
A2A_BUDGETED_ENV: Final = "AAESTRO_A2A_BUDGETED"
"""응답 예산 (``response_budget``) 이 걸린 호출자 이름 — 쉼표로 (#372). 값 (토큰 · overflow) 은
싣지 않는다: control plane 이 토폴로지에서 읽는다. agentd ``a2a_server.BUDGETED_ENV`` 와 같다."""
PROXY_QUERY_TIMEOUT_S = 5.0
"""배포 전 프록시 provider 조회의 **총** 마감 — 목록 하나라 길 이유가 없다."""
PROXY_ANSWER_MAX_BYTES = 64 * 1024
"""프록시 provider 목록 응답의 상한 (풀린 뒤 바이트) — control plane 밖에서 온 입력이다."""


class DeploymentStatus(StrEnum):
    """05 status 어휘를 따른다 — 실패는 한 이름으로."""

    STARTING = "starting"
    READY = "ready"
    FAILED = "failed"
    STOPPED = "stopped"
    LOST = "lost"
    """재시작 후 일부/전부를 다시 붙이지 못했다 — 운영자가 알아야 하므로 지우지 않는다.
    붙은 컨테이너는 그대로 감시하며, 선언도 계속 보호한다. 정리는 teardown 이 한다."""


DEGRADED: Final = "degraded"
"""**보기 전용** 배포 상태 — 저장된 ``ready`` 배포의 레플리카 하나 이상이 Ready 가 아니다 (#487).

`DeploymentStatus` 멤버가 아니다: 저장소에 쓰지 않으므로 저장값과 비교하면 항상 거짓이 되는
조용한 결함이 된다. `DeploymentManager.observe` 만 만들고, 저장된 상태는 ``ready`` 그대로다 —
런 게이트 · 해체 · 재부착은 저장된 상태를 본다."""


class ReplicaState(StrEnum):
    """레플리카 하나의 관측 상태 — launcher 의 lifecycle 에서 읽을 때 계산한다 (#487).

    값은 `AgentState` 와 같은 문자열이고, 실패는 ``failed`` 한 이름이다 (05 status 어휘).
    "모른다" 는 이 어휘에 없다 — `ObservedDeployment.replicas` 의 ``None`` 이 맡는다.
    """

    READY = "ready"
    STARTING = "starting"
    UNHEALTHY = "unhealthy"
    DRAINING = "draining"
    FAILED = "failed"
    ABSENT = "absent"
    """이 자리에 launcher 가 쥔 레플리카가 없다 — 교체 중이거나, 실패한 해체 · 정리로 멈췄다.
    어느 쪽인지는 launcher 만 알아서 추론하지 않는다."""


# DECLARED · BUILT 는 없다: launcher 는 lifecycle 을 STARTING 으로 올린 **뒤에** `launched` 에
# 넣는다 (`start` · `adopt`). 표에 없는 상태가 보이면 KeyError 로 드러난다 — 조용히 고르지 않는다
_OBSERVED: Final[Mapping[AgentState, ReplicaState]] = {
    AgentState.READY: ReplicaState.READY,
    AgentState.STARTING: ReplicaState.STARTING,
    AgentState.UNHEALTHY: ReplicaState.UNHEALTHY,
    AgentState.DRAINING: ReplicaState.DRAINING,
    AgentState.FAILED: ReplicaState.FAILED,
    # 자리는 있는데 컨테이너가 멈춘 것 — 쥔 레플리카가 없다는 점에서 빈자리와 같다
    AgentState.STOPPED: ReplicaState.ABSENT,
}


@dataclass(frozen=True)
class DeployedAgent:
    """배포 안의 에이전트 하나 — 재시작 뒤 다시 붙을 수 있을 만큼만 기록한다.

    `token` 을 저장하는 이유: agentd 는 기동 시 받은 토큰을 바꿀 수 없다 (env).
    control plane 이 재시작한 뒤 그 컨테이너에 다시 말을 걸려면 같은 토큰이
    있어야 한다. 이 토큰은 사설 네트워크 안 Control API 의 per-agent 자격이고,
    저장소 파일은 이미 run 기록과 같은 신뢰 경계 안에 있다.
    """

    name: str
    replica: int
    container_id: str
    image: str
    control_port: int
    token: str
    a2a_port: int | None = None
    access_credential: str = ""
    """레지스트리가 발급한 에이전트 신원 (#277). 해체 후 재부착이 컨테이너를 다시 세울 때 같은
    값을 다시 주입해야 해서 `token` 과 같은 이유로 기록에 둔다. 레지스트리는 해시만 갖는다."""


@dataclass(frozen=True)
class DeploymentRecord:
    deployment_id: str
    graph: str
    version: str
    status: str
    agents: tuple[DeployedAgent, ...] = ()
    error: str | None = None
    updated_at: str = ""
    a2a_secret: str = ""
    """이 배포의 per-edge 토큰 서명 키 — 컨테이너들이 기동 시 받은 값이라
    재시작 뒤 같은 배포에 새 컨테이너를 세우려면 같은 키여야 한다."""
    declared: tuple[str, ...] = ()
    """이 배포가 쓰는 에이전트 이름 — 컨테이너가 서기 **전에** 적는다. `agents` 는
    Ready 가 되어야 채워지므로 그것만 보면 기동 중인 선언을 덮어쓸 수 있다."""
    model_overrides: dict[str, dict[str, Any]] = field(default_factory=dict)
    """배포 요청의 노드별 모델 override — ``exclude_unset`` 으로 덤프한 JSON 형태.
    run 이 토폴로지에 다시 입힐 때 "명시한 키만 덮는다" 가 유지되어야 한다."""
    deployer: str = OPERATOR_DEPLOYER
    """배포를 요청한 주체 (#1109) — 그래프의 주인과 별개다.

    사용자 상한 · 배포 소유가 이것을 본다."""
    unreadable: tuple[str, ...] = ()
    """저장된 행에서 읽지 못한 열 — 비어 있지 않으면 손상된 행이라 LOST 로 보인다 (#1261).
    저장하지 않는다."""


@dataclass(frozen=True)
class ObservedDeployment:
    """배포 기록 + 읽은 순간의 레플리카 상태 — API 응답용 보기다. 저장하지 않는다.

    Attributes:
        record: 저장된 기록 그대로.
        status: 저장된 상태, 또는 ``ready`` 기록의 레플리카가 다 Ready 가 아니면 `DEGRADED`.
        replicas: ``record.agents`` 와 같은 순서의 레플리카 상태. ``None`` 은 "모른다" 에만
            쓴다 — 감시가 꺼졌거나, 기록이 ready · lost 가 아니거나, 해체 중이다. 그때는 전부
            ``None`` 이고, 아니면 하나도 ``None`` 이 아니다.
    """

    record: DeploymentRecord
    status: str
    replicas: tuple[ReplicaState, ...] | tuple[None, ...]


@runtime_checkable
class DeploymentStore(Protocol):
    """Where deployments are recorded so a restarted control plane can find them."""

    def upsert(self, record: DeploymentRecord) -> None: ...
    def get(self, deployment_id: str) -> DeploymentRecord | None: ...
    def list(self) -> Sequence[DeploymentRecord]: ...

    def create(self, record: DeploymentRecord) -> bool:
        """Record a new deployment only if its id is free — True when written.

        확인과 쓰기가 한 연산이라 프로세스 사이에도 원자적이다 (#794). 같은 배포 id 의 기존 기록을
        덮지 않는다 — 이름 점유는 없다 (#476), 배포 id 단위다.
        """
        ...

    def replace(self, seen: DeploymentRecord, record: DeploymentRecord) -> bool:
        """Overwrite the record only if the stored one is still ``seen`` — True when written.

        저장된 기록의 상태 · ``updated_at`` 이 ``seen`` 과 같을 때만 쓴다. 확인과 쓰기가 한 연산이라
        저장소를 함께 쓰는 다른 control plane 이 그 사이 적은 종결 기록을 덮지 않는다 (#1015).
        """
        ...

    # 컨테이너 이름 표 (#889) — `aaestro.runtime.names.NameStore` 와 같은 메서드다
    def ensure_name(self, row: NameRow) -> str: ...
    def names_of(self, deployment_id: str) -> Sequence[NameRow]: ...
    def name_owner(self, name: str) -> NameRow | None: ...
    def drop_names(self, deployment_id: str) -> None: ...

    def repair_names(self, deployment_id: str, rows: Sequence[NameRow]) -> None:
        """Drop a deployment's undecodable rows and add ``rows`` whose key is missing, atomically.

        읽히는 행은 그대로 둔다 — 넘겨받은 옛 이름은 다시 만들 수 없다. 실패하면 전과 같고, 다른
        키가 이미 쥔 이름은 건너뛴다 (#1261).
        """
        ...


def _decode_text(raw: bytes) -> str | bytes:
    """깨진 UTF-8 은 bytes 로 넘긴다 — sqlite 가 올리면 한 칸의 손상이 쿼리 전체의 실패가 되고
    메시지에 행의 값이 실린다 (`orchestrator/accounts.py` 와 같다)."""
    try:
        return raw.decode()
    except UnicodeDecodeError:
        return raw


def _storage_error(message: str, err: sqlite3.Error | None = None, **details: str) -> AaestroError:
    # 잠금류만 일시 장애 — 없는 테이블 · 손상은 다시 걸어도 같다
    return AaestroError(
        category=ErrorCategory.STORAGE,
        code=ErrorCode.STOR_003,
        message=message,
        retryable=err is not None and sqlite_transient(err),
        details=details,
    )


def _undecodable_names() -> AaestroError:
    return _storage_error("container names could not be decoded", kind="row")


def _now() -> str:
    return datetime.now(UTC).isoformat()


class InMemoryDeploymentStore(InMemoryNames):
    """테스트/단일 프로세스용.

    배포 기록도 상속받은 ``_lock`` (이름 표와 같은 RLock) 이 지킨다 — worker 스레드에서
    불리므로 (#996) 확인과 쓰기 · 순회가 겹치지 않게. 재진입은 ``create`` · ``replace`` →
    ``upsert`` 때문이다.
    """

    def __init__(self) -> None:
        super().__init__()
        self._records: dict[str, DeploymentRecord] = {}

    def upsert(self, record: DeploymentRecord) -> None:
        with self._lock:
            self._records[record.deployment_id] = record

    def get(self, deployment_id: str) -> DeploymentRecord | None:
        with self._lock:
            return self._records.get(deployment_id)

    def create(self, record: DeploymentRecord) -> bool:
        """잠금 안이라 검사와 쓰기 사이에 끼어들 수 없다."""
        with self._lock:
            if record.deployment_id in self._records:
                return False
            self.upsert(record)
            return True

    def replace(self, seen: DeploymentRecord, record: DeploymentRecord) -> bool:
        with self._lock:
            stored = self._records.get(seen.deployment_id)
            if stored is None or _version(stored) != _version(seen):
                return False
            self.upsert(record)
            return True

    def repair_names(self, deployment_id: str, rows: Sequence[NameRow]) -> None:
        with self._lock:
            for row in rows:
                if self.name_owner(row.name) is None:
                    self.ensure_name(row)

    def list(self) -> Sequence[DeploymentRecord]:
        with self._lock:
            return sorted(self._records.values(), key=lambda r: r.updated_at)


_SCHEMA = """
CREATE TABLE IF NOT EXISTS deployments (
    deployment_id TEXT PRIMARY KEY,
    graph         TEXT NOT NULL,
    version       TEXT NOT NULL,
    status        TEXT NOT NULL,
    agents        TEXT NOT NULL,
    error         TEXT,
    updated_at    TEXT NOT NULL,
    a2a_secret    TEXT NOT NULL DEFAULT '',
    declared      TEXT NOT NULL DEFAULT '[]',
    model_overrides TEXT NOT NULL DEFAULT '{}',
    deployer      TEXT NOT NULL DEFAULT '@operator'
);
"""

_NAMES_SCHEMA = """
CREATE TABLE IF NOT EXISTS container_names (
    name          TEXT PRIMARY KEY,
    deployment_id TEXT NOT NULL,
    agent         TEXT NOT NULL,
    kind          TEXT NOT NULL,
    member        TEXT NOT NULL,
    UNIQUE (deployment_id, agent, kind, member)
);
"""

_ADDED_COLUMNS = {
    "a2a_secret": "TEXT NOT NULL DEFAULT ''",
    "declared": "TEXT NOT NULL DEFAULT '[]'",
    "model_overrides": "TEXT NOT NULL DEFAULT '{}'",
    # 옛 기록은 운영자 것으로 읽힌다 (#1109) — OPERATOR_DEPLOYER 와 같은 값
    "deployer": "TEXT NOT NULL DEFAULT '@operator'",
}
"""첫 스키마 이후 더해진 컬럼 — `_migrate` 가 옛 DB 에 채운다. 새로 더할 때 여기에도 적는다."""


@dataclass
class SqliteDeploymentStore:
    """runstore 와 같은 배치 — 파일 하나, 프로세스 재시작을 넘긴다.

    Control plane 은 별도 스레드에서 서빙된다 (`SqliteRunStore` 와 같은 사정) —
    연결 생성/마이그레이션과 모든 쿼리를 `_lock` 으로 직렬화해 경쟁 상태를 막는다.
    """

    path: str | Path
    _conn: sqlite3.Connection | None = field(default=None, init=False, repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)

    def _connect(self) -> sqlite3.Connection:
        if self._conn is None:
            conn: sqlite3.Connection | None = None
            try:
                conn = sqlite3.connect(
                    str(self.path), isolation_level=None, check_same_thread=False
                )
                conn.row_factory = sqlite3.Row
                conn.text_factory = _decode_text
                conn.execute(_SCHEMA)
                _migrate(conn)
                self._conn = conn
            except sqlite3.Error as err:
                # 반쯤 초기화된 연결을 남기면 재시도가 스키마 없는 연결을 받는다
                if conn is not None:
                    with contextlib.suppress(sqlite3.Error):
                        conn.close()
                raise _storage_error(
                    "deployment store could not be opened", err, path=str(self.path)
                ) from err
        return self._conn

    def upsert(self, record: DeploymentRecord) -> None:
        try:
            with self._lock:
                _write(self._connect(), record)
        except sqlite3.Error as err:
            raise _storage_error(
                "deployment could not be stored", err, deployment_id=record.deployment_id
            ) from err

    def create(self, record: DeploymentRecord) -> bool:
        """``ON CONFLICT DO NOTHING`` 한 문장 — 자동 커밋 모드라 트랜잭션이 열린 채 남지 않는다."""
        try:
            with self._lock:
                cursor = _insert(self._connect(), record, "ON CONFLICT(deployment_id) DO NOTHING")
        except sqlite3.Error as err:
            raise _storage_error(
                "deployment could not be stored", err, deployment_id=record.deployment_id
            ) from err
        return cursor.rowcount == 1

    def replace(self, seen: DeploymentRecord, record: DeploymentRecord) -> bool:
        """``UPDATE … WHERE status = ? AND updated_at = ?`` 한 문장 — 프로세스 사이에도 원자적."""
        try:
            with self._lock:
                cursor = self._connect().execute(
                    "UPDATE deployments SET graph=?, version=?, status=?, agents=?, error=?, "
                    "updated_at=?, a2a_secret=?, declared=?, model_overrides=?, deployer=? "
                    "WHERE deployment_id=? AND status=? AND updated_at=?",
                    (*_columns(record)[1:], record.deployment_id, seen.status, seen.updated_at),
                )
        except sqlite3.Error as err:
            raise _storage_error(
                "deployment could not be stored", err, deployment_id=record.deployment_id
            ) from err
        return cursor.rowcount == 1

    def get(self, deployment_id: str) -> DeploymentRecord | None:
        try:
            with self._lock:
                row = (
                    self._connect()
                    .execute("SELECT * FROM deployments WHERE deployment_id = ?", (deployment_id,))
                    .fetchone()
                )
        except sqlite3.Error as err:
            raise _storage_error(
                "deployment could not be read", err, deployment_id=deployment_id
            ) from err
        return None if row is None else self._record(row)

    def list(self) -> Sequence[DeploymentRecord]:
        try:
            with self._lock:
                rows = (
                    self._connect()
                    .execute("SELECT * FROM deployments ORDER BY updated_at")
                    .fetchall()
                )
        except sqlite3.Error as err:
            raise _storage_error("deployments could not be listed", err) from err
        return [self._record(r) for r in rows]

    def _record(self, row: sqlite3.Row) -> DeploymentRecord:
        """행 하나의 기록 — 에이전트 이름을 못 읽은 손상 행은 이름 표로 채운다 (#1261).

        `in_use` 와 재부착이 그 이름을 쓴다. 해체는 라벨로 다시 찾는다 (`_labeled_names`).
        """
        record = _row(row)
        if not record.unreadable or record.declared:
            return record
        names = self._read_names("deployment_id = ?", record.deployment_id, readable_only=True)
        return replace(record, declared=tuple(dict.fromkeys(r.agent for r in names)))

    def ensure_name(self, row: NameRow) -> str:
        """키에 행이 없을 때만 넣고 (``INSERT OR IGNORE``) 그 키의 이름을 읽는다 — 한 잠금 안."""
        try:
            with self._lock:
                conn = self._connect()
                conn.execute(
                    "INSERT OR IGNORE INTO container_names VALUES (?,?,?,?,?)",
                    (row.name, row.deployment_id, row.agent, row.kind.value, row.member),
                )
                found = conn.execute(
                    "SELECT name FROM container_names "
                    "WHERE deployment_id = ? AND agent = ? AND kind = ? AND member = ?",
                    (row.deployment_id, row.agent, row.kind.value, row.member),
                ).fetchone()
        except sqlite3.Error as err:
            raise _storage_error(
                "container name could not be stored", err, deployment_id=row.deployment_id
            ) from err
        if found is None:
            # 키가 없는데 넣지 못했다 — 이름이 다른 키에 적혀 있다
            raise name_taken(row)
        name = found["name"]
        if not isinstance(name, str):
            raise _undecodable_names()
        return name

    def names_of(self, deployment_id: str) -> Sequence[NameRow]:
        return self._read_names("deployment_id = ?", deployment_id)

    def name_owner(self, name: str) -> NameRow | None:
        rows = self._read_names("name = ?", name)
        return rows[0] if rows else None

    def drop_names(self, deployment_id: str) -> None:
        try:
            with self._lock:
                self._connect().execute(
                    "DELETE FROM container_names WHERE deployment_id = ?", (deployment_id,)
                )
        except sqlite3.Error as err:
            raise _storage_error(
                "container names could not be dropped", err, deployment_id=deployment_id
            ) from err

    def repair_names(self, deployment_id: str, rows: Sequence[NameRow]) -> None:
        """한 트랜잭션 — ``with conn`` 이 커밋하고, 어떤 예외든 (커밋 실패 포함) 되돌린다."""
        try:
            with self._lock, self._connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                stored = conn.execute(
                    "SELECT * FROM container_names WHERE deployment_id = ?", (deployment_id,)
                ).fetchall()
                conn.execute(
                    "DELETE FROM container_names WHERE deployment_id = ?", (deployment_id,)
                )
                # 읽히는 행이 먼저다 — 같은 키의 새 행은 IGNORE 로 건너뛴다
                kept = [row for r in stored if (row := _name_row(r)) is not None]
                conn.executemany(
                    "INSERT OR IGNORE INTO container_names VALUES (?,?,?,?,?)",
                    [
                        (r.name, r.deployment_id, r.agent, r.kind.value, r.member)
                        for r in (*kept, *rows)
                    ],
                )
        except sqlite3.Error as err:
            raise _storage_error(
                "container names could not be repaired", err, deployment_id=deployment_id
            ) from err

    def _read_names(
        self, where: str, value: str, *, readable_only: bool = False
    ) -> Sequence[NameRow]:
        """``readable_only`` 면 손상된 행을 건너뛰고, 아니면 하나라도 있을 때 ``STOR_003`` 이다."""
        try:
            with self._lock:
                rows = (
                    self._connect()
                    .execute(f"SELECT * FROM container_names WHERE {where}", (value,))  # noqa: S608 — 고정 절만
                    .fetchall()
                )
        except sqlite3.Error as err:
            raise _storage_error("container names could not be read", err) from err
        found = [row for r in rows if (row := _name_row(r)) is not None]
        if len(found) < len(rows) and not readable_only:
            raise _undecodable_names()
        return found


def _name_row(row: sqlite3.Row) -> NameRow | None:
    """이름 표의 행 하나 — 읽지 못하면 None (예외의 메시지는 행의 값을 싣는다)."""
    try:
        return NameRow(
            name=_text(row["name"]),
            deployment_id=_text(row["deployment_id"]),
            agent=_text(row["agent"]),
            kind=NameKind(row["kind"]),
            member=_text(row["member"]),
        )
    except ValueError:
        return None


def _write(conn: sqlite3.Connection, record: DeploymentRecord) -> None:
    _insert(
        conn,
        record,
        "ON CONFLICT(deployment_id) DO UPDATE SET "
        "graph=excluded.graph, version=excluded.version, status=excluded.status, "
        "agents=excluded.agents, error=excluded.error, updated_at=excluded.updated_at, "
        "a2a_secret=excluded.a2a_secret, declared=excluded.declared, "
        "model_overrides=excluded.model_overrides, deployer=excluded.deployer",
    )


def _insert(conn: sqlite3.Connection, record: DeploymentRecord, on_conflict: str) -> sqlite3.Cursor:
    return conn.execute(
        f"INSERT INTO deployments VALUES (?,?,?,?,?,?,?,?,?,?,?) {on_conflict}",  # noqa: S608 — 고정 절만
        _columns(record),
    )


def _columns(record: DeploymentRecord) -> tuple[Any, ...]:
    """``deployments`` 표의 열 순서 그대로의 값."""
    return (
        record.deployment_id,
        record.graph,
        record.version,
        record.status,
        json.dumps([a.__dict__ for a in record.agents]),
        record.error,
        record.updated_at,
        record.a2a_secret,
        json.dumps(list(record.declared)),
        json.dumps(record.model_overrides),
        record.deployer,
    )


def _version(record: DeploymentRecord) -> tuple[str, str]:
    """`DeploymentStore.replace` 가 대조하는 값 — 모든 쓰기가 ``updated_at`` 을 새로 찍는다.

    shortcut: 같은 마이크로초 · 같은 상태의 두 쓰기는 가르지 못한다,
    쓰기 순번 열을 두게 되면 그것으로 바꾼다.
    """
    return record.status, record.updated_at


def _holders(
    records: Iterable[DeploymentRecord], names: Iterable[str]
) -> dict[str, frozenset[str]]:
    """``names`` 중 이름을 쥔 기록이 선언한 것 → 그 배포 id."""
    wanted = frozenset(names)
    found: dict[str, set[str]] = {}
    for record in records:
        if record.status in _HOLDS_DECLARATIONS:
            for name in _agents_declared(record) & wanted:
                found.setdefault(name, set()).add(record.deployment_id)
    return {name: frozenset(ids) for name, ids in found.items()}


def _migrate(conn: sqlite3.Connection) -> None:
    """있는 DB 에 빠진 컬럼을 더한다 — `CREATE TABLE IF NOT EXISTS` 는 그러지 않는다.

    #254: 컬럼이 늘어난 코드로 옛 DB 를 열면 기동이 죽었다. 기본값이 있는 컬럼만 더하므로
    기존 행은 그대로 읽힌다.
    """
    conn.execute(_NAMES_SCHEMA)  # #889 이전 DB 에는 이름 표가 없다
    existing = {row["name"] for row in conn.execute("PRAGMA table_info(deployments)")}
    for name, declaration in _ADDED_COLUMNS.items():
        if name not in existing:
            conn.execute(f"ALTER TABLE deployments ADD COLUMN {name} {declaration}")  # noqa: S608 — 상수


def _expect(value: Any, kind: type | tuple[type, ...], *, nullable: bool = False) -> Any:
    """저장된 값의 타입을 확인한다 — 틀리면 값을 싣지 않고 ValueError (STOR_003 으로 바뀐다)."""
    if value is None and nullable:
        return value
    kinds = kind if isinstance(kind, tuple) else (kind,)
    # bool 은 int 의 하위 타입이다 — 명시하지 않았으면 숫자 자리에 받지 않는다
    if not isinstance(value, kinds) or (isinstance(value, bool) and bool not in kinds):
        raise ValueError("deployment row has a malformed column")
    return value


def _decoded_agent(raw: Any) -> DeployedAgent:
    entry = _expect(raw, dict)
    # 키 이름이 원인 사슬에 실리지 않게 생성 전에 직접 본다
    names = {f.name for f in dataclasses.fields(DeployedAgent)}
    required = {
        f.name
        for f in dataclasses.fields(DeployedAgent)
        if f.default is dataclasses.MISSING and f.default_factory is dataclasses.MISSING
    }
    if not required <= entry.keys() <= names:
        raise ValueError("deployment row has a malformed column")
    agent = DeployedAgent(**entry)
    for field_name, kind in (
        ("name", str),
        ("replica", int),
        ("container_id", str),
        ("image", str),
        ("control_port", int),
        ("token", str),
        ("access_credential", str),
    ):
        _expect(getattr(agent, field_name), kind)
    _expect(agent.a2a_port, int, nullable=True)
    return agent


def _text(value: Any) -> str:
    return cast("str", _expect(value, str))


def _json(value: Any) -> Any:
    parsed = json.loads(_text(value))
    # 짝 없는 surrogate · NaN 은 해독되지만 응답으로 직렬화하지 못한다 — 여기서 ValueError 로 거른다
    json.dumps(parsed, ensure_ascii=False, allow_nan=False).encode()
    return parsed


def _names(value: Any) -> tuple[str, ...]:
    return tuple(_text(name) for name in _expect(_json(value), list))


def _agents(value: Any) -> tuple[DeployedAgent, ...]:
    return tuple(_decoded_agent(a) for a in _expect(_json(value), list))


def _overrides(value: Any) -> dict[str, dict[str, Any]]:
    overrides: dict[str, dict[str, Any]] = _expect(_json(value), dict)
    for override in overrides.values():
        _expect(override, dict)
    return overrides


_COLUMN_READERS: Final[Mapping[str, Callable[[Any], Any]]] = {
    "deployment_id": _text,
    "graph": _text,
    "version": _text,
    # 모르는 상태는 어느 분기에도 들지 않아 떠 있는 컨테이너를 조용히 놓친다 — 손상으로 본다
    "status": lambda value: DeploymentStatus(value).value,
    "agents": _agents,
    "error": lambda value: _expect(value, str, nullable=True),
    "updated_at": _text,
    "a2a_secret": _text,
    "declared": _names,
    "model_overrides": _overrides,
    "deployer": _text,
}


def _row(row: sqlite3.Row) -> DeploymentRecord:
    """컬럼 **이름**으로 읽는다 — 순서에 기대면 컬럼이 늘 때마다 깨진다 (#254).

    저장소 파일은 손으로 고쳐지거나 깨질 수 있다 — 모든 열의 모양을 여기서 확인해, 틀린 값이
    `_holders` 같은 먼 곳의 TypeError 로 터지지 않게 한다. 읽지 못한 열이 있으면 읽은 열만 살려
    LOST 로 돌려준다 (#1261) — 한 행의 손상이 목록 · 기동 전체를 막지 않게. 주체를 읽지 못하면
    기본값 (운영자) 이라 운영자만 본다.

    Raises:
        AaestroError: STORAGE/``STOR_003`` if the deployment id is unreadable — 해체할 길이 없어
            격리하지 못한다.
    """
    found: dict[str, Any] = {"graph": "", "version": ""}
    unreadable = []
    for column, read in _COLUMN_READERS.items():
        try:
            found[column] = read(row[column])
        except (ValueError, TypeError, RecursionError):  # 메시지에 행의 값이 실릴 수 있다
            unreadable.append(column)
    if "deployment_id" in unreadable:
        raise _storage_error("deployment could not be decoded")
    if unreadable:
        found["status"] = DeploymentStatus.LOST
        found["error"] = f"deployment row could not be decoded: {', '.join(unreadable)}"
        found["unreadable"] = tuple(unreadable)
    return DeploymentRecord(**found)


DECLARATION_MOUNT_PATH = "/app/declaration"
"""에이전트 선언 **디렉토리**가 걸리는 자리 (#275).

매니페스트 파일 하나를 바인드하면, 저작 경로의 원자적 교체(임시 파일 + rename)가 떠 있는
컨테이너에 반영되지 않는다 — 바인드는 inode 에 묶여 옛 파일을 계속 보인다. 디렉토리를 걸면
경로 조회가 새 파일을 찾는다 (02 Volumes)."""
MANIFEST_MOUNT_PATH = f"{DECLARATION_MOUNT_PATH}/manifest.yaml"
MODULES_MOUNT_PATH = "/app/modules"
"""agentd 의 기본 `AAESTRO_ROOT` 아래 모듈 자리 — base 이미지 계약.

선언한 ref 의 버전 디렉토리가 ``<종류>/<이름>/<버전>`` 으로 하나씩 걸린다 (#435)."""

IMAGE_CODE_PATH = "/app"
"""base 이미지의 WORKDIR — agentd 매니페스트 · 커스텀 에이전트 코드가 이미지에 실리는 자리."""

SUBSCRIPTION_OVERRIDING_ENV = frozenset(
    {"ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL"}
)
"""``credential: subscription`` 에이전트의 env 에서 빼는 키 — 있으면 구독 토큰을 덮는다 (#1099)."""

RUNTIME_OWNED_PATHS: Final[tuple[tuple[str, str], ...]] = (
    # 구체적인 것부터 — /app 아래의 선언 마운트는 image 보다 먼저 맞아야 종류가 정확하다
    (DECLARATION_MOUNT_PATH, "declaration"),
    (MODULES_MOUNT_PATH, "modules"),
    (IMAGE_CODE_PATH, "image"),
    (ARTIFACT_ROOT_PATH, "artifacts"),
    *((path, "tmpfs") for path in WRITABLE_TMPFS),
)
"""런타임이 컨테이너 안에서 소유하는 경로와 그 종류.

매니페스트 볼륨이 이것과 겹치면 배포를 거절한다 (#524)."""


@dataclass(frozen=True)
class Provision:
    """runtime 이 한 에이전트 컨테이너에 실어 보내는 것 — 선언(mounts)과 배선(env).

    03 Discovery: 에이전트는 peer 주소를 스스로 알아내지 않는다. 그래프의
    `connections` 를 edge/peer env 로 번역해 주는 곳이 여기다 — compose 가
    손으로 적던 값이다.
    """

    env: Mapping[str, str]
    mounts: tuple[Mapping[str, Any], ...]
    a2a_port: int | None
    image: str | None = None
    """구운 태그 — 커스텀 에이전트만. None 이면 매니페스트 선언이나 base 이미지 (#266)."""


@runtime_checkable
class BuiltImages(Protocol):
    """배포가 빌드 단계에 묻는 두 가지 — `ImageBuilder` 가 만족한다 (#266).

    배포는 굽지 않는다 (02 Lifecycle 1). 굽혔는지 **확인만** 한다.
    """

    def needs_build(self, agent: str, version: str) -> bool: ...
    def record_of(self, agent: str, version: str) -> Any: ...


_HOLDS_DECLARATIONS = (DeploymentStatus.STARTING, DeploymentStatus.READY, DeploymentStatus.LOST)
"""컨테이너가 (아직/여전히) 선언을 쓰고 있을 수 있는 상태 — authoring 이 손대면 안 된다."""


# 재부착 선예약 (#1050) — 배포마다 (잡은 레플리카, 사이드카 이름 → 넣은 예약 값)
_Prereserved = tuple[list[tuple[str, int]], dict[str, object]]


def _agents_declared(record: DeploymentRecord) -> frozenset[str]:
    return frozenset(record.declared) | frozenset(a.name for a in record.agents)


def not_deployed(deployment_id: str) -> AaestroError:
    return AaestroError(
        category=ErrorCategory.NOT_FOUND,
        code=ErrorCode.NF_001,
        message=f"unknown deployment: {deployment_id}",
        details={"deployment_id": deployment_id},
    )


@dataclass
class DeploymentManager:
    """Owns the launcher and turns graphs into running agent containers.

    Attributes:
        catalog: 그래프와 매니페스트를 읽는 곳.
        author: 배포 전 검증 (`Author.validate`) — 실패하면 아무것도 기동하지 않는다.
        launcher: 컨테이너를 실제로 띄우는 runtime.
        store: 배포 기록 — 프로세스 재시작을 넘겨야 한다.
        secrets: local/group/global 세 스코프의 값 원천 (`runtime.secrets`, #892). 무엇을
            통과시킬지는 배포 검증과 같은 `plan_secrets` 가 정하고 (#893), 값은 여기서 온다.
            같은 control plane 안의 launcher 재시작은 기동 때 꺼낸 값을 다시 쓴다. control plane
            재시작 뒤 재부착 (`_restart_args_of`) 은 원천을 다시 읽는다 — 그 사이 바뀐 값이
            반영되고, 지워진 키는 그 배포를 lost 로 만든다. 회전의 정식 경로는 재배포다.
        agent_env: 모든 에이전트에 주입하는 **비밀이 아닌** 인프라 env (provider base
            URL 등). secrets 와 달리 allowlist 를 거치지 않는다 — 어디에 provider 가
            있는지는 자격증명이 아니라 배치다. 여기 secret 을 넣으면 allowlist 를 우회하는
            것이므로, 이름이 secret 패턴이거나 `AAESTRO_` 로 시작하면 거부한다.
            프록시가 종단하는 자격 이름 (모델 키 · 원격 MCP 토큰) 은 프록시가 있으면
            env 조립 때 거른다.
        memory_url / memory_tokens: Memory Service 주소와 에이전트별 토큰 파일 내용.
        ready_timeout_s / poll: health 대기. 06 — sleep 은 주입한다.
        images: 빌드 단계 (#266). 재료가 있는 에이전트는 그 버전이 `built` 여야 기동한다.
            None 이면 빌드 표면이 꺼진 것이고 매니페스트의 이미지를 그대로 쓴다.
    """

    catalog: Catalog
    author: Author
    launcher: AgentLauncher
    store: DeploymentStore
    secrets: SecretSource = field(default_factory=lambda: EnvSecretSource({}))
    agent_env: Mapping[str, str] = field(default_factory=dict)
    memory_url: str | None = None
    memory_tokens: Mapping[str, str] = field(default_factory=dict)
    images: BuiltImages | None = None
    access: AccessRegistry | None = None
    """권한 레지스트리 (#277) — 있으면 에이전트마다 신원을 발급해 주입하고,
    해체·되감기 때 폐기한다."""
    access_url: str | None = None
    """에이전트 컨테이너에서 닿는 레지스트리 주소 (#281) — A2A 표를 받고 확인하는 곳."""
    allow_token_mode: bool = False
    """레지스트리 없이 공유 서명 키로 A2A 를 잇는 것을 허용하는가
    (#415, ``AAESTRO_ALLOW_A2A_TOKEN_MODE``). 개발 · 단일 신뢰 영역 전용 — 꺼져 있으면 연결을
    선언한 그래프의 배포를 기동 전에 거절한다."""
    user_owned: Callable[[str], bool] | None = None
    """에이전트 이름 → 일반 사용자 소유인가 (#1108). 참이면 secrets 를 global 스코프에서 해석하지
    않는다 — 배포 검증 (`Author.user_owned`) 과 같은 판정이다. None 이면 모두 운영자 것."""
    user_limits: Callable[[str], UserLimits | None] | None = None
    """배포한 주체 → 사용자 상한 (#1109). None 을 돌려주면 (운영자) 검사하지 않는다 — 배포 수는
    기록을 만들기 전에, CPU · 메모리는 launcher 의 기동 검사 (`AgentLauncher.admit`) 가 센다."""
    operator_key_allowed: Callable[[str], bool] | None = None
    """배포한 주체 → 운영자 키 (프록시 종단 모델 · 결정 provider) 를 써도 되는가 (#1109).
    None 이면 모두 허용 (계정 저장소 없는 구성)."""
    egress: EgressEndpoints | None = None
    """이그레스 프록시 (#293) — 있으면 외부 HTTPS·모델 API 를 프록시로 보내고 모델 키를 넣지
    않는다."""
    proxy_transport: httpx.AsyncBaseTransport | None = None
    """프록시 provider 조회의 전송 (#644) — 테스트가 주입한다. None 이면 실제 네트워크."""
    sidecar_proxy: ProxyAttachment | None = None
    """사이드카 네트워크에 붙일 프록시 컨테이너 (#304) — 프록시를 켠 배포에서 사이드카를 쓰려면
    필요하다. 에이전트가 사이드카에 직접 닿지 않고 프록시의 도구 판정을 거치게 한다."""
    state_artifact_root: Path | None = None
    """오케스트레이터 원문 저장소 (``orchestrator.state_artifact_root``, #372).

    있으면 그 아래 (배포, 에이전트) 의 전달 원문 디렉토리를 컨테이너 ``/artifacts/delivered`` 에
    읽기 전용으로 건다."""
    ready_timeout_s: float = DEFAULT_READY_TIMEOUT_S
    ready_poll_s: float = DEFAULT_READY_POLL_S
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
    clock: Callable[[], float] = time.monotonic
    _teardowns: dict[str, asyncio.Task[DeploymentRecord]] = field(
        default_factory=dict, init=False, repr=False
    )
    """배포 id → 진행 중인 해체. 같은 배포의 두 번째 해체는 새로 돌지 않고 여기에 합류한다.
    task 의 소유자는 이 표다 — 끝나면 `_teardown_done` 이 지운다."""
    _starts: dict[str, asyncio.Task[Any]] = field(default_factory=dict, init=False, repr=False)
    """배포 id → 이 프로세스에서 진행 중인 기록 생성 · 기동 (`_create` · `_start`). 해체가 이것을
    끊고 되감기를 기다린다 (#907). 소유자는 기동을 부른 `deploy` 다 — 끝나면 거기서 지운다.
    다른 프로세스가 구동 중인 기동은 여기 없어 끊지 못한다 — 그 기동은 READY · FAILED · LOST 를
    자기가 적은 기록 위에만 써서 (`DeploymentStore.replace`) 해체의 종결 기록을 덮지 않고 되감는다
    (#1015). shortcut: 그 기동의 컨테이너는 health 대기가 끝날 때까지 (최대 ``ready_timeout_s``) 떠
    있고, 해체의 라벨 정리가 지운 뒤 그 기동이 다시 세우는 것은 막지 못한다 — 기동 소유를 기록하게
    되면 해체가 그 기록으로 기동을 끊는다."""
    _deployers: dict[str, str] = field(default_factory=dict, init=False, repr=False)
    """배포 id → 배포한 주체 (#1109) — 이 프로세스가 만들었거나 재부착한 끝나지 않은 기록.
    launcher 의 사용자 합계가 루프에서 저장소를 읽지 않게 메모리에 둔다.
    모르는 id 는 운영자로 본다."""
    _limits: dict[str, UserLimits | None] = field(default_factory=dict, init=False, repr=False)
    """주체 → 상한 (#1109) — 배포 · 재부착 때 스레드에서 읽어 둔 값. 기동 검사는 이것만 본다
    (저장소는 루프 밖에서 읽는다, #825 · #996). 바뀐 상한은 그 주체의 다음 배포 · 재부착부터
    반영된다."""
    _rolling_back: set[str] = field(default_factory=set, init=False, repr=False)
    """되감기에 들어간 기동의 배포 id — 해체는 이것을 끊지 않고 끝나기만 기다린다."""
    _reattach_reserved: dict[str, list[tuple[str, int, int]]] = field(
        default_factory=dict, init=False, repr=False
    )
    """배포 id → 재부착의 `_reserve_ports` 가 새로 잡은 (에이전트, 레플리카, 포트) — 이미 쥐고 있던
    것은 들지 않는다. `_undo_reattach` 가 이것만 놓는다 (#995)."""
    _record_writes: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)
    """이 매니저의 기록 쓰기를 직렬화한다 (#825). 쓰기는 스레드에서 돌므로 (``_settle``) 다시 읽고
    조건을 보고 쓰는 구간 (`_abandon`) 이 다른 쓰기와 섞이지 않게 한다. 프로세스 사이의 조건부
    쓰기는 저장소의 `DeploymentStore.replace` 가 맡는다 (#1015).
    스레드 안에서만 쥐고 await 를 넘기지 않는다 — 저장소 자신의 잠금보다 바깥이다."""

    def __post_init__(self) -> None:
        # 이름의 근거는 배포 저장소의 표다 (#889) — 재시작한 control plane 도 같은 이름을 쓴다
        self.launcher.names = ContainerNames(self.store)
        if self.launcher.groups is None:
            # 기동 · 재시작 · 재부착이 모두 카탈로그의 **지금** 그룹 선언으로 quota 를 본다 (#474)
            self.launcher.groups = self._current_group
        if self.launcher.deployer_of is None:
            self.launcher.deployer_of = self._deployer_of
        if self.launcher.user_limits is None:
            # 조립이 `user_limits` 를 나중에 잇는다 (진입점) — 부를 때 읽는다
            self.launcher.user_limits = self._user_limits_of
        wiring = [k for k in self.agent_env if k.upper().startswith(WIRING_ENV_PREFIX)]
        if wiring:
            # 배선 키는 프레임워크가 넣는다 — env_allowlist 도 거절하므로 지우라고만 안내한다
            raise AaestroError(
                category=ErrorCategory.CONFIG,
                code=ErrorCode.CFG_002,
                message="agent_env must not carry AAESTRO_* wiring keys — remove them",
                details={"keys": wiring},
            )
        secretish = [k for k in self.agent_env if _looks_secret(k)]
        if secretish:
            raise AaestroError(
                category=ErrorCategory.CONFIG,
                code=ErrorCode.CFG_002,
                message="agent_env must not carry secrets — secrets go through env_allowlist",
                details={"keys": secretish},
            )

    def _deployer_of(self, deployment_id: str) -> str:
        return self._deployers.get(deployment_id, OPERATOR_DEPLOYER)

    def _user_limits_of(self, deployer: str) -> UserLimits | None:
        return self._limits.get(deployer)

    def _forget(self, deployment_id: str) -> None:
        """끝난 (STOPPED · FAILED) 배포의 주체 · 상한 기억을 놓는다 (#1109).

        launcher 가 아직 그 배포의 몫 (지우지 못한 레플리카 · 사이드카 · 정리 중인 기동) 을 세면
        놓지 않는다 — 놓으면 남은 몫이 운영자 몫으로 읽혀 그 사용자 합계에서 빠진다. 그런 배포는
        다음 해체 (끝난 기록에 대한 해체 호출 포함) 가 다시 판정한다.
        """
        if self.launcher.holds(deployment_id):
            return
        deployer = self._deployers.pop(deployment_id, None)
        if deployer is not None and deployer not in self._deployers.values():
            self._limits.pop(deployer, None)

    async def _forget_if_ended(self, deployment_id: str) -> None:
        """재부착이 선예약을 놓은 뒤 — 그 사이 끝난 배포의 주체 기억을 놓는다 (#1109 리뷰).

        `_undo_reattach` 의 `_forget` 은 선예약이 아직 남아 늘 건너뛴다. 몫이 남은 배포는 저장소를
        읽지 않고 넘긴다 (붙인 레플리카가 있는 살아 있는 배포 — 대부분).
        """
        if deployment_id not in self._deployers or self.launcher.holds(deployment_id):
            return
        try:
            ended = await self._ended(deployment_id)
        except Exception as err:  # noqa: BLE001 — 다른 배포의 재부착은 계속한다; 다음 해체가 다시 놓는다
            log.warning(
                "deployer of an ended deployment not forgotten",
                deployment_id=deployment_id,
                error_code=_code(err),
                error=type(err).__name__,
            )
            return
        if ended:
            self._forget(deployment_id)

    def _current_group(self, name: str) -> GroupManifest | None:
        """카탈로그의 지금 그룹 선언 — 없으면 None (그 그룹의 quota 는 보지 않는다)."""
        return self.catalog.groups().items.get(name)

    # --- 조회 --------------------------------------------------------------

    def get(self, deployment_id: str) -> DeploymentRecord:
        """동기 조회 — 동기 호출자 (run 서비스 · authoring) 용. async 경로는 `fetch` 를 쓴다."""
        return self._refresh_now(self._stored(deployment_id))

    def deployments(self) -> Sequence[DeploymentRecord]:
        """동기 목록 — `get` 과 같다. async 경로는 `fetch_all` 을 쓴다."""
        return [self._refresh_now(r) for r in self.store.list()]

    async def fetch(self, deployment_id: str) -> DeploymentRecord:
        """`get` 과 같은 답 — 저장소 호출은 이벤트 루프 밖에서 한다 (#825).

        Raises:
            AaestroError: NOT_FOUND/``NF_001`` if the deployment is unknown.
        """
        return await self._refresh(await self.stored(deployment_id))

    async def stored(self, deployment_id: str) -> DeploymentRecord:
        """The record as stored — `fetch` 와 달리 지금 컨테이너로 맞춰 쓰지 않는다.

        해체 앞의 확인 (상태 · 소유자) 용 — 맞춤 쓰기 실패가 해체를 막지 않게 (#1317).

        Raises:
            AaestroError: NOT_FOUND/``NF_001`` if the deployment is unknown.
        """
        return await asyncio.to_thread(self._stored, deployment_id)

    async def fetch_all(self) -> Sequence[DeploymentRecord]:
        """`deployments` 와 같은 답 — 저장소 호출은 이벤트 루프 밖에서 한다 (#825)."""
        return [await self._refresh(r) for r in await asyncio.to_thread(self.store.list)]

    def _stored(self, deployment_id: str) -> DeploymentRecord:
        record = self.store.get(deployment_id)
        if record is None:
            raise not_deployed(deployment_id)
        return record

    def observe(self, record: DeploymentRecord) -> ObservedDeployment:
        """Compute what the deployment looks like right now, without writing anything.

        레플리카 상태는 launcher 의 lifecycle 에서 계산한다 (#487) — 저장된 ``ready`` 는 기동이
        끝난 순간의 사실일 뿐, 그 뒤의 Unhealthy · Failed 를 말하지 않는다. `DEGRADED` 는 ``ready``
        기록에만 붙는다: ``lost`` 는 운영자가 이미 알아야 할 더 나쁜 상태라 덮지 않는다.
        감시가 꺼진 조립은 lifecycle 이 갱신되지 않으므로 "모른다" (``None``) 로 둔다 —
        `AgentLauncher.route` 와 같은 규칙이다. 해체 중인 배포의 draining 은 고장이 아니다.
        """
        unknown = ObservedDeployment(record, record.status, (None,) * len(record.agents))
        if (
            record.status not in (DeploymentStatus.READY, DeploymentStatus.LOST)
            or self.launcher.health_interval_s is None
            or record.deployment_id in self._teardowns
        ):
            return unknown
        replicas = tuple(self._replica_state(record, agent) for agent in record.agents)
        degraded = record.status == DeploymentStatus.READY and any(
            state is not ReplicaState.READY for state in replicas
        )
        return ObservedDeployment(record, DEGRADED if degraded else record.status, replicas)

    def _replica_state(self, record: DeploymentRecord, agent: DeployedAgent) -> ReplicaState:
        launched = self.launcher.launched.get((record.deployment_id, agent.name, agent.replica))
        if launched is None:
            return ReplicaState.ABSENT
        return _OBSERVED[launched.lifecycle.state]

    def in_use(self, kind: str, name: str) -> bool:
        """authoring 이 묻는다 — 배포 중인 선언은 지우거나 덮어쓰지 못한다 (#242)."""
        # LOST 도 포함한다 — 일부만 다시 붙은 배포의 컨테이너가 아직 그 선언으로 돈다
        live = [r for r in self.store.list() if r.status in _HOLDS_DECLARATIONS]
        if kind == "graph":
            return any(r.graph == name for r in live)
        return any(name in _agents_declared(r) for r in live)

    @contextlib.asynccontextmanager
    async def _declarations_held(self, graph: str) -> AsyncIterator[None]:
        """선언 저장 (`Author`) 과 같은 잠금 (#849).

        블록 안의 await 는 스레드로 넘긴 저장소 · 빌드 조회뿐이다 (#825). 잠금을 쥔 채 기다리는
        것이 안전한 것은 선언을 저장하는 쪽이 모두 루프 밖 (``to_thread``, #848) 이기 때문이다 —
        루프에서 동기로 저장하는 호출자가 다시 생기면 이 블록이 끝나기를 루프가 서서 기다리는
        교착이 된다.

        기다리는 잠금을 스레드에서 잡지 않는다: 잡힌 뒤 이 코루틴이 다시 돌기 전에 같은 루프의
        동기 저장이 잠금을 기다리며 루프를 세우면 교착이다. 대신 잡히지 않으면 놓고 다시 묻는다.
        shortcut: 짧은 간격의 폴링이라 저장이 끊임없이 이어지면 배포가 늦어진다 — 그 지연이
        관측되면 스레드에서 기다리는 잠금으로 바꾼다.
        """
        started: float | None = None
        warned = False
        while True:
            with self.author.declarations_locked() as held:
                if held:
                    yield
                    return
            # 다시 묻은 횟수가 아니라 경과로 잰다 — 바쁜 루프에서 sleep 이 늦게 돌아와도 실제 대기다
            now = self.clock()
            started = now if started is None else started
            if not warned and now - started >= DECLARATION_LOCK_WARN_S:
                warned = True
                log.warning(
                    "deploy waiting for the declaration store lock",
                    graph=graph,
                    waited_ms=round((now - started) * 1000),
                )
            await self.sleep(DECLARATION_LOCK_POLL_S)

    # --- 배포 --------------------------------------------------------------

    async def deploy(
        self,
        graph_name: str,
        *,
        model_overrides: Mapping[str, ModelOverride] | None = None,
        deployer: str = OPERATOR_DEPLOYER,
        visible: Callable[[str, str], bool] | None = None,
    ) -> DeploymentRecord:
        """Validate, launch every agent, wait for health, record.

        01 Deploy: 검증 실패 시 아무것도 기동하지 않는다. 기동 중 하나라도 실패하면
        띄운 것을 전부 되감는다 — 유령 컨테이너는 05 Consistency 3 위반이다.

        ``model_overrides`` (노드 id → 부분 모델 선언) 는 **검증 전에** 토폴로지에 입힌다 —
        override 가 manifest 밖 provider 로 바꾸는 것을 검증이 보고 거절해야 한다.

        ``visible`` 은 사용자 deployer 가 보는 선언 (#1109) — 배포 검증을 저장 · 초안 검증과 같은
        범위로 좁힌다 (#1108). 남의 깨진 선언이 이 배포를 막거나 finding 으로 새지 않는다.
        None 이면 전부 (운영자).

        Raises:
            AaestroError: VALIDATION/``VAL_002`` if an override names an unknown node,
                ``VAL_001`` if the graph fails deployment validation,
                CONFIG/``CFG_001`` if the graph declares connections, the access registry is off
                and token mode is not explicitly allowed (#415),
                RUNTIME/``RT_010`` if a teardown cancelled this start — 되감기가 끝났고 기록은
                해체의 것이다 (#907),
                RUNTIME/``RT_006`` if the deployer is at their deployment limit,
                FORBIDDEN/``ACC_001`` if the deployer may not use operator keys (#1109).
        """
        relayed = await self._relayed_providers()
        author = self.author if visible is None else replace(self.author, visible=visible)
        # 선언 읽기부터 기록까지 선언 저장과 같은 잠금 안에서 — 검증한 선언과 마운트되는 선언이
        # 같고, 기록이 생긴 뒤의 저장은 `in_use` 가 막는다 (#849). 이 구간의 await 는 저장소 ·
        # 빌드 조회를 루프 밖으로 넘긴 것뿐이다 (#825). 기본 executor 가 아니라 이 배포만의
        # 스레드로 넘긴다 — 선언 저장 (`to_thread`) 이 기본 executor 의 worker 를 모두 쥔 채
        # 이 잠금을 기다리면 그 worker 를 기다리는 배포와 교착이다
        held = concurrent.futures.ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="deploy-declarations"
        )
        try:
            record, topology, manifests = await self._record_held(
                graph_name, model_overrides, relayed, held, deployer, author
            )
        finally:
            held.shutdown(wait=False)  # 남은 호출은 끝까지 돌고 스레드가 그 뒤에 끝난다
        # 생성 태스크가 끝난 뒤 여기까지 await 가 없다 — 해체가 추적표에서 빠진 틈을 보지 않는다.
        # 생성이 끝나고 이 요청이 다시 돌기 전에 온 해체는 끝난 생성 태스크만 기다렸다 — 기동을
        # 올리면 그 해체가 모르는 기동이 STOPPED 를 READY 로 덮는다 (#825)
        if record.deployment_id in self._teardowns:
            raise AaestroError(
                category=ErrorCategory.RUNTIME,
                code=ErrorCode.RT_010,
                message="deployment was torn down while it was starting",
                details={"deployment_id": record.deployment_id},
            )
        try:
            return await self._tracked(
                record.deployment_id, self._start(record, topology, manifests)
            )
        finally:
            self._rolling_back.discard(record.deployment_id)

    async def _record_held(
        self,
        graph_name: str,
        model_overrides: Mapping[str, ModelOverride] | None,
        relayed: tuple[frozenset[str], frozenset[str] | None] | None,
        held: concurrent.futures.Executor,
        deployer: str,
        author: Author,
    ) -> tuple[DeploymentRecord, GraphTopology, list[AgentManifest]]:
        """선언 잠금 안에서 검증하고 STARTING 기록을 만든다 — 저장소 호출은 ``held`` 스레드로."""
        async with self._declarations_held(graph_name):
            overrides = dict(model_overrides or {})
            # 선언 파일을 읽는다 — 아래 검증과 같이 이 배포의 스레드에서 끝까지 (#996)
            graph = await _settle_on(held, self.catalog.graph, graph_name)
            topology = graph.with_model_overrides(overrides)
            # 모듈 로드가 파일을 훑는다 — 취소돼도 끝까지 기다려 선언 잠금이 먼저 풀리지 않게 한다
            report = await _settle_on(
                held,
                author.validate,
                graphs=[topology],
                with_saved_graphs=False,
                deploying=True,
            )
            if not report.ok:
                raise AaestroError(
                    category=ErrorCategory.VALIDATION,
                    code=ErrorCode.VAL_001,
                    message="graph failed deployment validation",
                    details={"graph": graph_name, "findings": [f.message for f in report.findings]},
                )

            manifests = await _settle_on(held, self._agents_of, topology)
            # 기록을 남기기 전에 — 거절된 배포는 실패한 배포가 아니라 시작되지 않은 배포다
            await _settle_on(held, self._check_images, manifests)
            _check_volume_paths(manifests)
            self._check_sidecars(manifests)
            self._check_token_mode(topology)
            # 기록 · 점유 전에 — 프록시에 upstream 이 없는 provider 는 기동해도 호출마다 404 다
            # (#644)
            _check_proxy_upstreams(topology, manifests, relayed)
            if self.operator_key_allowed is not None:
                allowed = await _settle_on(held, self.operator_key_allowed, deployer)
                _refuse_operator_keys(topology, manifests, allowed=allowed)
            # 선언 잠금 (flock — 프로세스 사이에도 하나) 안에서 세고 기록한다 — 동시 배포가 함께
            # 통과하지 않는다 (#1109)
            limits = await _settle_on(held, self._check_deployment_count, deployer)
            # 사이드카 · 포트 · 신원 · 기록 어느 것보다 먼저 — 겹치는 배포의 되감기는 떠 있는 배포의
            # 사이드카와 포트 기록을 치운다 (#473). 첫 await 전에 잡아야 동시에 온 배포도 막힌다
            # 배포 id 를 점유 전에 정한다 — 기동 중에 막힌 배포가 무엇을 기다리는지 알 수 있게
            record = DeploymentRecord(
                deployment_id=new_ulid(),
                graph=graph_name,
                version=topology.metadata.version,
                status=DeploymentStatus.STARTING,
                updated_at=_now(),
                a2a_secret=secrets.token_urlsafe(32),
                # 첫 await 전에 적는다 — 기동 중에도 authoring 이 이 선언을 못 건드리게
                declared=tuple(m.name for m in manifests),
                model_overrides={
                    node_id: o.model_dump(mode="json", exclude_unset=True)
                    for node_id, o in overrides.items()
                },
                deployer=deployer,
            )
            # 이름 점유는 없다 — 컨테이너 · 사이드카 · 포트 · 토큰이 배포마다 따로다 (#476).
            # 배포 id 는 없을 때만 만든다 — 충돌한 기존 기록을 덮지 않는다 (#794).
            # 생성도 기동처럼 추적한다 — 생성을 기다리는 사이 온 해체가 끊고 기다리게 (#825).
            # 이미 기동 중인 id 면 그 기록이 있다 — 생성 전에 충돌로 답해 추적표를 덮지 않는다
            created = record.deployment_id not in self._starts
            try:
                if created:
                    created = await self._tracked(record.deployment_id, self._create(record, held))
            except asyncio.CancelledError:
                # 생성 태스크가 끝난 뒤 · 이 요청이 다시 돌기 전에 끊기면 `_create` 의 정리가 돌지
                # 않는다 — 기동하지 않을 STARTING 이 선언을 붙잡지 않게 닫는다 (이미 닫혔거나 남이
                # 바꾼 기록은 `_abandon` 이 건드리지 않는다)
                await _settle_on(held, self._abandon, record)
                raise
            if not created:
                raise AaestroError(
                    category=ErrorCategory.STORAGE,
                    code=ErrorCode.STOR_003,
                    message="deployment id already recorded",
                    retryable=True,  # 다시 보내면 새 id 를 받는다
                    details={"deployment_id": record.deployment_id},
                )
            # 기록이 생긴 뒤에 기억한다 — 생성이 실패 · 취소된 id 가 남지 않게. 기동 검사
            # (`AgentLauncher.admit`) 가 이 배포의 몫을 그 주체에게 센다 (#1109)
            self._deployers[record.deployment_id] = deployer
            self._limits[deployer] = limits
        return record, topology, manifests

    def _check_deployment_count(self, deployer: str) -> UserLimits | None:
        """끝나지 않은 그 주체의 배포 + 이번 것이 사용자 상한을 넘으면 ``RT_006`` (#1109).

        저장소를 읽으므로 배포 스레드에서 부른다. 읽은 상한을 돌려준다 — 기동 검사가 쓸 값이다.
        """
        limits = None if self.user_limits is None else self.user_limits(deployer)
        if limits is None:
            return None
        held = sum(
            1
            for r in self.store.list()
            if r.deployer == deployer and r.status in _HOLDS_DECLARATIONS
        )
        if held + 1 > limits.deployments:
            # 수치만 — 남의 배포 id · 이름은 싣지 않는다
            raise AaestroError(
                category=ErrorCategory.RUNTIME,
                code=ErrorCode.RT_006,
                message="user deployment quota exceeded",
                details={
                    "requested_deployments": held + 1,
                    "quota_deployments": limits.deployments,
                },
            )
        return limits

    async def _tracked[T](self, deployment_id: str, work: Coroutine[Any, Any, T]) -> T:
        """기동 단계를 안쪽 태스크로 돌리고 추적표에 올린다 — 해체가 요청이 아니라 그 단계만 끊는다.

        바깥 취소 (요청 끊김 · 종료) 는 await 가 안쪽으로 넘겨 전과 같이 되감긴다 (#907). 첫 await
        까지 바로 돈다 — 첫 스텝 전에 끊기면 되감기가 돌지 않아 기록이 STARTING 으로 남는다.
        """
        task = asyncio.Task(work, loop=asyncio.get_running_loop(), eager_start=True)
        self._starts[deployment_id] = task
        try:
            return await task
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if not task.cancelled() or (current is not None and current.cancelling()):
                raise
            # 바깥은 취소되지 않았다 — 해체가 기동을 끊었다. 형식 없는 500 대신 상태 충돌로 답한다
            raise AaestroError(
                category=ErrorCategory.RUNTIME,
                code=ErrorCode.RT_010,
                message="deployment was torn down while it was starting",
                details={"deployment_id": deployment_id},
            ) from None
        finally:
            if self._starts.get(deployment_id) is task:
                del self._starts[deployment_id]

    async def _create(self, record: DeploymentRecord, held: concurrent.futures.Executor) -> bool:
        """기록을 만든다 — 끊겨도 스레드의 생성은 끝까지 가므로 그 STARTING 을 FAILED 로 닫는다."""
        try:
            return await _settle_on(held, self.store.create, record)
        except asyncio.CancelledError:
            await _settle_on(held, self._abandon, record)
            raise

    async def _start(
        self,
        record: DeploymentRecord,
        topology: GraphTopology,
        manifests: Sequence[AgentManifest],
    ) -> DeploymentRecord:
        """신원 → 배선 → 기동 → health. 실패하면 이 배포가 만든 것만 되감는다.

        기록은 이미 있다 — `deploy` 가 ``starting`` 으로 만들었다.
        """
        deployment_id, graph_name = record.deployment_id, record.graph
        bound = self._bind_log(record)

        provisions: dict[str, Provision] = {}
        launched: list[LaunchedAgent] = []
        attempted: list[str] = []
        try:
            # 신원 기록은 루프 밖에서 — 끊겨도 기록이 끝난 뒤에 끊겨 되감기의 회수가 그 뒤에 온다
            credentials = await _settle(
                self._issue_identities, manifests, deployment_id, graph_name
            )
            stewards = await self._running_stewards()
            # 포트는 루프에서 잡는다 — 할당기는 루프의 상태다. 이름 표 · 마운트 · 빌드 기록을 읽는
            # 배선은 스레드에서 (#996)
            # 레플리카마다 포트 하나 (#853). peers 에는 레플리카 전부가 레플리카 순서로 든다
            replica_ports: dict[str, list[int]] = {}
            fresh: list[tuple[str, int, int]] = []
            try:
                if self.launcher.ports is not None:
                    for manifest in manifests:
                        if not manifest.spec.a2a.enabled:
                            continue
                        mine = replica_ports.setdefault(manifest.name, [])
                        for replica in range(manifest.spec.runtime.replicas):
                            was_held = self.launcher.ports.held(
                                deployment_id, manifest.name, replica=replica
                            )
                            port = self.launcher.ports.allocate(
                                deployment_id, manifest.name, replica=replica
                            )
                            if was_held is None:
                                fresh.append((manifest.name, replica, port))
                            mine.append(port)
                provisions = await _settle(
                    self._provision,
                    topology,
                    manifests,
                    deployment_id=deployment_id,
                    a2a_secret=record.a2a_secret,
                    stewards=stewards,
                    ports=replica_ports,
                    credentials=credentials,
                )
            except BaseException:
                # 범위가 말랐거나 배선 (권한 에이전트 조회 등) 이 실패했다 — 여기서 새로 잡은 것만
                # 돌려준다. 되감기는 provision 을 받지 못해 놓을 포트를 모른다. 같은 키가
                # 이미 쥐던 포트는 그 주인 (정리 중인 기동 · 넘겨받은 컨테이너) 의 것이다 (#686)
                if self.launcher.ports is not None:
                    for name, replica, port in fresh:
                        self.launcher.ports.release(deployment_id, name, replica=replica, port=port)
                raise
            for manifest in manifests:
                # 사이드카부터 선다 — 반쯤 선 사이드카도 되감기가 치우도록 먼저 적는다
                attempted.append(manifest.name)
                # 뜬 레플리카는 그 자리에서 launched 에 든다 — 뒤 레플리카가 실패해도 되감는다
                await self._launch(
                    manifest,
                    provisions[manifest.name],
                    deployment_id,
                    ports=replica_ports.get(manifest.name, ()),
                    launched=launched,
                )
            await self._wait_ready(launched)
        except BaseException as err:
            await self._unwind_shielded(record, err, launched, attempted, provisions, manifests)
            raise

        ready = DeploymentRecord(
            **{
                **record.__dict__,
                "status": DeploymentStatus.READY,
                "agents": tuple(
                    _deployed(
                        a,
                        self.launcher.issuer.known(a.deployment, a.agent) or "",
                        provisions[a.agent].env.get(ACCESS_CREDENTIAL_ENV, ""),
                    )
                    for a in launched
                ),
                "updated_at": _now(),
            }
        )
        try:
            # 끊겨도 쓰기가 끝난 뒤에 끊긴다 — 그 READY 를 기동 중에 끊긴 배포처럼 되감는다 (#825).
            # 요청 끊김이면 READY 가 남지 않고, 해체면 해체가 되감기를 기다린 뒤 STOPPED 를 적는다.
            # 저장소 오류도 같다 — 띄운 컨테이너를 남긴 채 STARTING 으로 두지 않는다 (#1010).
            # 쓴 뒤에 실패했어도 되감기의 FAILED 가 그 READY 를 덮는다 (``ready`` 도 대조 후보다)
            written = await _settle(self._put_if_unchanged, (record,), ready)
        except BaseException as err:
            await self._unwind_shielded(
                record, err, launched, attempted, provisions, manifests, ready=ready
            )
            raise
        if not written:
            # 저장소를 함께 쓰는 다른 control plane 이 기동 중에 해체해 종결을 적었다 — 그 기록을
            # READY 로 덮지 않고 이 기동이 세운 것을 되감는다 (#1015)
            ended = AaestroError(
                category=ErrorCategory.RUNTIME,
                code=ErrorCode.RT_010,
                message="deployment was torn down while it was starting",
                details={"deployment_id": deployment_id},
            )
            await self._unwind_shielded(record, ended, launched, attempted, provisions, manifests)
            raise ended
        bound.info("deployment ready", agents=len(launched))
        return ready

    async def _unwind_shielded(
        self,
        record: DeploymentRecord,
        err: BaseException,
        launched: Sequence[LaunchedAgent],
        attempted: Sequence[str],
        provisions: Mapping[str, Provision],
        manifests: Sequence[AgentManifest],
        *,
        ready: DeploymentRecord | None = None,
    ) -> None:
        """되감기를 끝까지 돌린다 — 그 사이 온 취소는 끝난 뒤 다시 올린다."""
        # 되감기는 해체가 끊지 않는다 — 기다리기만 한다 (#907)
        self._rolling_back.add(record.deployment_id)
        # 해체 (`teardown`) 와 같은 보호 — 되감기는 태스크로 돌려 다음 취소 (요청 끊김) 에도
        # 포트 · 신원 · 기록까지 끝낸다. 그 취소는 끝난 뒤 다시 올린다
        unwinding = asyncio.ensure_future(
            self._unwind(record, err, launched, attempted, provisions, manifests, ready=ready)
        )
        interrupted = False
        while True:
            try:
                await asyncio.shield(unwinding)
                break
            except asyncio.CancelledError:
                if unwinding.done():
                    raise
                interrupted = True
        if interrupted:
            raise asyncio.CancelledError from err

    async def _unwind(
        self,
        record: DeploymentRecord,
        err: BaseException,
        launched: Sequence[LaunchedAgent],
        attempted: Sequence[str],
        provisions: Mapping[str, Provision],
        manifests: Sequence[AgentManifest],
        *,
        ready: DeploymentRecord | None = None,
    ) -> None:
        """실패 · 취소된 기동의 되감기 — 이 배포가 만든 것만 치우고 FAILED (남으면 LOST) 를 쓴다.

        기록은 이 기동이 적은 것 (STARTING, 썼으면 ``ready``) 일 때만 쓴다 — 저장소를 함께 쓰는
        다른 control plane 의 해체가 적은 종결 기록은 덮지 않는다 (#1015).
        """
        deployment_id = record.deployment_id
        own = (record,) if ready is None else (record, ready)
        bound = self._bind_log(record)
        await self._rollback(launched)
        survivors = []
        for manifest in manifests:
            if manifest.name not in attempted:
                continue
            if await self._stop_sidecars(manifest.name, deployment_id):
                survivors.append(manifest.name)
                # 레플리카가 서지 못했어도 사이드카는 섰을 수 있다 — 남은 몫을 quota 에 센다
                self.launcher.reserve_sidecars(manifest, deployment=deployment_id)
            else:
                self.launcher.release_sidecars(manifest.name, deployment=deployment_id)
        self._release_ports(deployment_id, provisions, manifests)
        # 되감긴 배포의 신원이 살아 있으면 존재하지 않는 컨테이너 이름으로 강제 지점을 통과한다
        unrevoked = self._revoke_before_halt(deployment_id) is not None
        unlisted = False
        try:
            left = await self._left_behind(deployment_id, attempted)
        except Exception as check_err:  # noqa: BLE001 — 확인 실패가 원래 기동 실패와 기록 쓰기를 가리지 않는다
            left, unlisted = [], True  # 남았을 수 있다 — LOST 로 두고 다음 해체가 다시 본다 (#1300)
            bound.warning("rollback leftovers could not be checked", error_code=_code(check_err))
        left = list(dict.fromkeys([*left, *survivors]))

        async def settle_record() -> None:
            if left or unlisted or unrevoked:
                # 되감기가 지우지 못한 레플리카가 남았다 — FAILED 면 teardown 이 바로 반환해 다시
                # 지울 길이 없다. 다시 해체할 수 있게 LOST 로 남긴다 (#623)
                left_reason = _left_reason(left, unlisted=unlisted, unrevoked=unrevoked)
                reason = f"{left_reason} (deploy failed: {err})"
                if not await self._mark_lost(record, reason, [], over=own):
                    await self._mark_lost_over_ended(record, reason)
            else:
                failed = DeploymentRecord(
                    **{
                        **record.__dict__,
                        "status": DeploymentStatus.FAILED,
                        "error": str(err),
                        "updated_at": _now(),
                    }
                )
                written = await _settle(self._put_if_unchanged, own, failed)
                if not written:
                    bound.debug("deployment not marked failed; record changed meanwhile")
                # 끝난 배포의 이름은 다시 쓰이지 않는다 — LOST 는 다음 해체가 이름으로 지워 남긴다.
                # 남이 끝낸 배포도 이 기동이 그 뒤에 적은 이름이 남을 수 있다 — 끝났으면 지운다.
                # 지우지 못하면 기동 실패의 원인을 가리지 않고 남긴다 — 그 배포의 해체가 다시 지운다
                try:
                    if written or await self._ended(deployment_id):
                        self._forget(deployment_id)
                        await _settle(self.store.drop_names, deployment_id)
                except AaestroError as drop_err:
                    bound.warning("container names not dropped", error_code=drop_err.code)

        # 기록 쓰기가 일시 저장소 오류로 실패하면 짧게 다시 시도한다. 끝내 실패해도 호출자가
        # 받을 것은 쓰기 오류가 아니라 원래의 배포 실패다 — 남은 READY 는 재부착이 LOST 로 닫고,
        # STARTING 은 해체가 치울 때까지 선언을 붙잡는다 (#1023)
        try:
            await retrying(
                UNWIND_WRITE_RETRY, settle_record, sleep=self.sleep, deployment_id=deployment_id
            )
        except Exception as write_err:  # noqa: BLE001 — 저장소 구현의 어떤 오류도 원래 실패를 가리지 않는다
            # 예외 문자열은 싣지 않는다 — 저장소 오류에 값이 섞일 수 있다
            bound.error(
                "deployment record not settled after rollback",
                status=record.status,
                **(
                    {"error_code": write_err.code}
                    if isinstance(write_err, AaestroError)
                    else {"exception_type": type(write_err).__name__}
                ),
            )
        bound.error(
            "deployment failed and was rolled back", agents=len(launched), error_code=_code(err)
        )

    async def teardown(self, deployment_id: str) -> DeploymentRecord:
        """Drain then stop every agent (02 Lifecycle 4·5). 기록은 남긴다.

        같은 배포의 해체가 이미 돌고 있으면 새로 돌지 않고 그것에 **합류**해 같은 결과를 받는다 —
        두 해체가 따로 돌면 먼저 끝난 쪽이 점유를 놓은 뒤 늦은 쪽의 정리가 새로 선 배포의 사이드카를
        지운다 (HTTP 재시도 · 이중 클릭). 부른 쪽이 취소돼도 해체는 끝까지 간다 — 반쯤 멈춘 배포를
        남기지 않는다.
        """
        running = self._teardowns.get(deployment_id)
        # 생성 · 기동 중인 배포는 기록이 아직 없을 수 있다 — 조회는 `_teardown` 이 그 뒤에 한다
        if running is None and deployment_id not in self._starts:
            # 상태만 본다 — 기록을 컨테이너에 맞추는 것은 `_teardown` 이 한다 (#1317)
            record = await self.stored(deployment_id)
            # 조회를 기다린 사이 같은 배포의 다른 해체가 섰을 수 있다 — 그것에 합류한다
            running = self._teardowns.get(deployment_id)
            if running is None and record.status in (
                DeploymentStatus.STOPPED,
                DeploymentStatus.FAILED,
            ):
                # 종결을 적은 뒤 이름 표 정리가 실패했을 수 있다 — 해체를 다시 부르면 다시 지운다
                self._forget(deployment_id)
                await _settle(self.store.drop_names, deployment_id)
                return record
        if running is None:
            running = asyncio.create_task(self._teardown(deployment_id))
            self._teardowns[deployment_id] = running
            running.add_done_callback(lambda task: self._teardown_done(deployment_id, task))
        return await asyncio.shield(running)

    def _teardown_done(self, deployment_id: str, task: asyncio.Task[DeploymentRecord]) -> None:
        if self._teardowns.get(deployment_id) is task:
            del self._teardowns[deployment_id]
        if task.cancelled():
            return
        err = task.exception()
        if err is not None:
            # 부른 쪽이 모두 취소됐으면 이 실패를 볼 곳이 여기뿐이다
            log.error(
                "deployment teardown failed",
                deployment_id=deployment_id,
                error_code=_code(err),
            )

    async def _teardown(self, deployment_id: str) -> DeploymentRecord:
        starting = self._starts.get(deployment_id)
        if starting is not None:
            # 진행 중인 생성 · 기동을 끊고 되감기가 끝나야 해체한다 — 놔두면 늦게 끝난 기동이
            # 해체가 적은 STOPPED 를 READY 로 덮고 레플리카를 남긴다 (#907). 이 태스크의 취소는
            # 그대로 전파한다
            if deployment_id not in self._rolling_back:
                starting.cancel()
            await asyncio.wait({starting})
        # 되감기가 적은 FAILED · LOST 를 해체의 결과가 덮는다 — 이름은 그 기록에서 읽는다
        record = await self._fetch_to_stop(deployment_id)
        found: set[str] = set()
        if starting is None and record.status in (
            DeploymentStatus.STOPPED,
            DeploymentStatus.FAILED,
        ):
            # 조회를 기다린 사이 앞선 해체가 끝났다 — 끝난 배포는 다시 정지하지 않는다
            self._forget(deployment_id)
            await _settle(self.store.drop_names, deployment_id)
            return record
        if record.status == DeploymentStatus.LOST:
            # 기록의 이름이 모자랄 수 있다 — 손상됐거나, 앞선 해체가 이름을 다 모르고 새로 썼다
            # (#1261)
            found = self.launcher.agents_held(deployment_id)
            try:
                found |= await self._labeled_names(deployment_id)
            except AaestroError:
                if record.unreadable:
                    raise  # 무엇을 띄웠는지 모른다 — 아니면 `_stop` 이 끝에 다시 묻는다
        # 기동 도중 끊긴 배포는 agents 가 비어 있다 — 선언된 이름이 컨테이너를 찾는 유일한 단서다
        known = [*record.declared, *(a.name for a in record.agents)]
        try:
            await self._repair_names(record, known)
            if record.status == DeploymentStatus.LOST:
                # 컨테이너가 없으면 이름 표의 행이 에이전트를 아는 마지막 단서다 — 해체가 끝나면
                # 지워지므로 지금 읽는다. 손상된 행은 위에서 빠졌다 (#1283)
                found |= {row.agent for row in await _settle(self.store.names_of, deployment_id)}
                record = _with_names(record, found)
                if found - set(known):
                    # 지우기 **전에** 적는다 — 컨테이너만 지우고 끊기면 라벨도 없어 다음 해체가 그
                    # 에이전트의 네트워크를 찾지 못한다 (#1283)
                    await _settle(self._put, replace(record, updated_at=_now()))
        except AaestroError:
            # 정리를 시작하지 않고 멈춘다 — `_stop` 이 할 신원 회수만 여기서 한다
            self._revoke_before_halt(deployment_id)
            raise
        return await self._stop(record, list(dict.fromkeys([*known, *sorted(found)])))

    async def _fetch_to_stop(self, deployment_id: str) -> DeploymentRecord:
        """해체가 쓸 기록 — `fetch` 와 같되 맞춤 쓰기 실패가 해체를 막지 않는다 (#1317).

        해체는 끝에 기록을 조건 없이 새로 쓰므로 맞춤 쓰기가 빠져도 된다. 포기하면 기록을 한 번
        다시 읽는다. 첫 읽기 실패는 올린다.
        """
        record = await self.stored(deployment_id)
        try:
            return await retrying(
                UNWIND_WRITE_RETRY,
                functools.partial(self._refresh, record),
                sleep=self.sleep,
                deployment_id=deployment_id,
            )
        except Exception as err:  # noqa: BLE001 — 저장소 실패가 신원 회수를 건너뛰지 않게
            self._bind_log(record).warning(
                "deployment record not refreshed; teardown continues", error_code=_code(err)
            )
        try:
            # 재시도하는 사이 다른 control plane 이 LOST 와 남은 이름을 적었을 수 있다
            record = await self.stored(deployment_id)
        except Exception as err:  # noqa: BLE001 — 위와 같다
            self._bind_log(record).warning(
                "deployment record not read again; teardown uses the first read",
                error_code=_code(err),
            )
        return self._refreshed(record) or record

    async def _labeled_names(self, deployment_id: str) -> set[str]:
        """이 배포의 라벨을 단 컨테이너의 에이전트 — 기록이 빠뜨린 이름을 찾는다 (#1261).

        Raises:
            AaestroError: STORAGE/``STOR_003`` — 라벨을 다 읽지 못해 무엇을 띄웠는지 모른다. STOPPED
                를 적으면 남은 컨테이너를 찾을 길이 사라지므로 신원을 회수하고 올린다 — 손상된
                기록이면 해체가 멈추고, 아니면 아는 이름을 정리한 뒤 LOST 로 남는다.
        """
        client = self.launcher.engine.client
        try:
            found = await asyncio.to_thread(client.labeled, {DEPLOYMENT_LABEL: deployment_id})
            return {(await asyncio.to_thread(client.labels_of, c))[AGENT_LABEL] for c in found}
        except Exception as err:
            self._revoke_before_halt(deployment_id)
            log.warning(
                "deployment containers could not be identified",
                deployment_id=deployment_id,
                error=type(err).__name__,
            )
            raise _storage_error(
                "containers of a corrupted deployment could not be identified",
                deployment_id=deployment_id,
            ) from err

    async def _repair_names(self, record: DeploymentRecord, names: Sequence[str]) -> None:
        """기록이나 이름 표가 손상됐으면 손상 · 누락된 키를 해시 이름으로 한 번에 채운다 (#1261).

        손상된 행을 두면 네트워크 · 레플리카 조회가 매번 실패해 해체가 끝나지 않고, 그 행을 지우는
        자리에 닿지 못한다. 손상된 기록은 누락된 키도 채운다 — 이름을 못 읽는 기록은 이름 표에서
        에이전트를 읽는다 (`_record`). 읽히는 행은 그대로 둔다 — 넘겨받은 옛 이름일 수 있다.
        채우지 못하면 올린다 — 표는 그대로라 다음 해체가 다시 한다.
        기록에 없는 레플리카의 행은 채우지 못한다 — 그 정리 중인 기동은 `_stop` 이 launcher 로 본다.
        """
        deployment_id = record.deployment_id
        try:
            await _settle(self.store.names_of, deployment_id)
            if not record.unreadable:
                return
        except AaestroError as err:
            if err.details.get("kind") != "row":
                if record.status != DeploymentStatus.LOST:
                    return  # 쿼리 실패는 이름을 쓰는 뒤의 단계가 각자의 닫는 쪽으로 처리한다
                # 기록의 이름이 모자랄 수 있는데 표를 모른 채 지우면 행만 아는 네트워크를 남긴다
                raise
        keys = [
            *((NameKind.NETWORK, name, "") for name in names),
            *((NameKind.AGENT, a.name, str(a.replica)) for a in record.agents),
        ]
        rows = [
            NameRow(
                hashed_name(kind, deployment_id, agent, member), deployment_id, agent, kind, member
            )
            for kind, agent, member in keys
        ]
        await _settle(self.store.repair_names, deployment_id, rows)

    async def _stop(self, record: DeploymentRecord, names: Sequence[str]) -> DeploymentRecord:
        # 하나가 넘어져도 나머지를 끝까지 정지한다 — 건너뛴 쪽은 감시가 살아 있는데 아래
        # `_remove_orphans` 가 컨테이너를 지워, 재시작이 그 자리에 다시 세운다 (#623)
        failures: list[Exception] = []
        broken: set[str] = set()
        survivors: list[str] = []  # 라벨로 지우려다 남은 컨테이너가 있는 이름 (#671)
        try:
            for name in names:
                try:
                    await self.launcher.stop(name, deployment=record.deployment_id)
                except Exception as err:
                    failures.append(err)
                    broken.add(name)
                    self._bind_log(record).error("agent stop failed", agent=name, exc_info=err)
        finally:
            # 에이전트 정지가 실패해도 사이드카는 치운다 — 03 Placement 1, lifecycle 을 함께한다
            # 지우지 못한 사이드카는 다음 배포가 갈아 끼우지 않는다 (이름이 배포마다 다르다) — LOST
            for name in names:
                if await self._stop_sidecars(name, record.deployment_id):
                    survivors.append(name)  # 몫은 launcher 의 예약에 남는다 — 다음 해체가 놓는다
                else:
                    self.launcher.release_sidecars(name, deployment=record.deployment_id)
            # launcher 가 모르는 컨테이너 (control plane 재시작 전에 뜬 것) 도 치운다. 사이드카도
            # 같은 라벨을 달아 sidecars.stop 이 놓친 것이 있으면 여기서 한 번 더 지워진다 (멱등).
            # 정지가 넘어진 이름은 launcher 가 아직 감시하므로 라벨로 지우지 않는다
            for name in names:
                if name not in broken:
                    left_over = await self._remove_orphans(name, record.deployment_id)
                    if await self._release_ports_of(record, name) or left_over:
                        survivors.append(name)
            # 해체를 요청한 이상 신원은 죽인다 — 정지 하나가 실패했다고 모든 신원이 살아 남으면
            # 운영자가 끝냈다고 믿는 배포가 강제 지점을 계속 통과한다
            unrevoked = self._revoke_before_halt(record.deployment_id)
        if unrevoked is not None:
            failures.append(unrevoked)  # 신원이 살아 있을 수 있다 — LOST 로 두고 다시 회수한다
        # 제거에 실패하거나 정지가 넘어진 레플리카는 launcher 에 남는다 — STOPPED 로 적으면
        # teardown 이 바로 반환해 다시 지울 길이 없다. 예외를 올리기 **전에** LOST 로 남긴다
        unlisted = False
        try:
            left = await self._left_behind(record.deployment_id, names)
        except Exception as err:  # noqa: BLE001 — LOST 를 적은 뒤 아래에서 올린다
            failures.append(err)
            left, unlisted = [], True  # 남았을 수 있다 — 다음 해체가 다시 본다 (#1300)
        left = list(dict.fromkeys([*left, *survivors]))
        if record.status == DeploymentStatus.LOST:
            # 기록이 모르는 에이전트는 위가 찾지 못한다 — launcher 가 쥔 것과 라벨로 본다. READY 는
            # 재부착의 선예약도 세므로 보지 않는다 (그 기록의 레플리카는 위가 찾는다)
            held = self.launcher.agents_held(record.deployment_id)
            try:
                held |= await self._labeled_names(record.deployment_id)
            except AaestroError:
                unlisted = True  # 남았을 수 있다 — 다음 해체가 다시 본다
            left = list(dict.fromkeys([*left, *sorted(held)]))
            # 사유에만 적으면 운영자가 그 컨테이너를 직접 지운 뒤의 해체가 네트워크를 모른다 (#1283)
            record = _with_names(record, held)
        touched: list[DeploymentRecord] = []
        if left or unlisted or unrevoked is not None:
            reason = _left_reason(left, unlisted=unlisted, unrevoked=unrevoked is not None)
            try:
                await retrying(
                    UNWIND_WRITE_RETRY,
                    functools.partial(self._mark_lost, record, reason, touched),
                    sleep=self.sleep,
                    deployment_id=record.deployment_id,
                )
            except Exception as err:
                if not failures:
                    raise
                # 올릴 것은 먼저 난 실패다 (#1300)
                self._bind_log(record).error("deployment not marked lost", error_code=_code(err))
        if failures:
            raise failures[0]
        if touched:
            return touched[0]
        stopped = DeploymentRecord(
            **{**record.__dict__, "status": DeploymentStatus.STOPPED, "updated_at": _now()}
        )
        await retrying(
            UNWIND_WRITE_RETRY,
            functools.partial(_settle, self._put, stopped),
            sleep=self.sleep,
            deployment_id=record.deployment_id,
        )
        self._forget(record.deployment_id)
        await _settle(self.store.drop_names, record.deployment_id)
        self._bind_log(stopped).info("deployment stopped", agents=len(record.agents))
        return stopped

    async def _stop_sidecars(self, agent: str, deployment_id: str) -> bool:
        """`McpSidecars.stop` — 예상 밖의 예외도 남은 것으로 센다 (True).

        사이드카 하나의 예외가 나머지 에이전트 · 신원 회수 · 포트 해제를 건너뛰지 않게 한다.
        """
        try:
            return await self.sidecars.stop(agent, deployment=deployment_id)
        except Exception as err:  # noqa: BLE001 — LOST 로 두고 다음 해체가 다시 본다
            log.warning(
                "mcp sidecars not stopped",
                agent=agent,
                deployment_id=deployment_id,
                error_code=_code(err),
                error=type(err).__name__,
            )
            return True

    async def _remove_orphans(self, agent: str, deployment_id: str) -> bool:
        """이 배포의 남은 컨테이너를 에이전트 라벨로 찾아 지운다 — launcher 의 핸들 없이.

        다른 배포의 라벨을 단 컨테이너는 건드리지 않는다 (#676). 배포 라벨이 없는 컨테이너
        (라벨 도입 전에 뜬 것) 는 그 에이전트 이름을 쥔 다른 살아 있는 배포가 없을 때만 이 배포의
        것으로 보고 지운다 (#476 — 이름 점유가 풀려 둘 이상일 수 있다). 라벨이나 주인을
        읽지 못한 컨테이너는 남의 것일 수 있어 지우지 않고 True 를 돌려준다 —
        해체가 LOST 로 남아 다음 해체가 다시 본다.
        목록 조회 실패와 제거 실패도 True 다.
        조회 실패는 신원 회수와 남은 이름의 정리를 막지 않는다 — `McpSidecars.stop` 과 같은 규칙.
        정지·제거 실패의 로그는 `engine.stop` 이 남긴다.
        """
        engine = self.launcher.engine
        try:
            found = await asyncio.to_thread(engine.client.labeled, {AGENT_LABEL: agent})
        except Exception as err:  # noqa: BLE001 — 찾지 못해도 해체는 끝까지 간다; 로그로 드러낸다
            log.warning(
                "orphan containers could not be listed",
                deployment_id=deployment_id,
                agent=agent,
                exc_info=err,
            )
            return True  # 남았을 수 있다 — 라벨을 읽지 못한 것과 같이 LOST 로 남긴다
        left = False
        for container_id in found:
            mine = await self._mine(container_id, deployment_id, agent=agent)
            if mine is None:
                left = True
            if not mine:
                continue
            handle = ContainerHandle(
                agent=agent, container_id=container_id, image="unknown", control_port=0
            )
            # launcher 가 넘겨받은 컨테이너였으면 그 기록도 푼다 — 남으면 지운 것을 계속 센다 (#676)
            if await engine.stop(
                handle, on_removed=functools.partial(self.launcher.orphan_removed, container_id)
            ):
                self.launcher.orphan_removed(container_id)
            else:
                left = True
        return left

    async def reattach(self) -> Sequence[DeploymentRecord]:
        """After a restart, find the containers we left running and pick them back up.

        Docker 가 컨테이너를 들고 있으므로 기록과 대조한다 (05 Consistency 3).
        사라진 컨테이너는 `lost` 로 표시한다 — 조용히 지우면 운영자가 모른다.
        """
        touched: list[DeploymentRecord] = []
        records = await asyncio.to_thread(self.store.list)
        # 기동 검사가 재부착한 몫을 그 배포의 주체에게 센다 (#1109)
        live = [r for r in records if r.status in _HOLDS_DECLARATIONS]
        self._deployers.update({r.deployment_id: r.deployer for r in live})
        limits, limits_unread = await asyncio.to_thread(
            self._read_limits, {r.deployer for r in live}
        )
        self._limits.update(limits)
        # 넘겨받기 전에 살아 있는 배포의 선언 몫을 먼저 센다 — 재부착이 한 배포를 기다리는
        # 동안 들어온 기동이 아직 넘겨받지 않은 몫을 빼고 세지 않게 (#1050)
        readable = await asyncio.to_thread(self._prereservable, records)
        held: dict[str, _Prereserved] = {}
        try:
            self._prereserve(readable, held)
            for record in records:
                if record.unreadable:
                    self._bind_log(record).error(
                        "deployment row could not be decoded; kept as lost until torn down",
                        columns=list(record.unreadable),
                        error_code=ErrorCode.STOR_003,
                    )
                    self._revoke_orphaned_identities(record)
                try:
                    await self._reattach_record(record, touched, held, limits_unread)
                    # 선예약을 놓기 전에 — 놓은 뒤면 그 사이의 기동이 떠 있는 레플리카를 빼고 센다
                    last = touched[-1] if touched else record
                    known = last if last.deployment_id == record.deployment_id else record
                    left = await self._unattached(known)
                    if left is not None:
                        await self._keep_leftovers(*left)
                finally:
                    prereserved = held.pop(record.deployment_id, None)
                    self._release_prereserved(record.deployment_id, prereserved)
                await self._forget_if_ended(record.deployment_id)
                # 선예약을 놓은 뒤에 — 이미 예약된 키는 건너뛴다 (#910)
                if left is not None:
                    await self._restore_left_sidecars(*left)
        finally:
            for deployment_id, prereserved in held.items():
                self._release_prereserved(deployment_id, prereserved)
        # 되돌리기에 쓰이지 않은 기록은 재부착이 끝나면 쓸모가 없다
        self._reattach_reserved.clear()
        return touched

    def _read_limits(
        self, deployers: Iterable[str]
    ) -> tuple[dict[str, UserLimits | None], frozenset[str]]:
        """주체마다의 상한과, 상한 행이 손상된 주체 (#1261) — 저장소를 읽으므로 루프 밖에서 돈다.

        행 하나의 손상만 가른다 (``details.kind: row``). 저장소 전체 장애는 그대로 올려 기동을
        막는다 — 모든 사용자의 배포를 lost 로 만들지 않게.
        """
        limits: dict[str, UserLimits | None] = {}
        damaged: set[str] = set()
        read = self.user_limits
        if read is None:
            return limits, frozenset()
        for deployer in deployers:
            try:
                limits[deployer] = read(deployer)
            except AaestroError as err:
                if err.code != ErrorCode.STOR_003 or err.details.get("kind") != "row":
                    raise
                damaged.add(deployer)
                log.error(
                    "user limits could not be decoded; their deployments are not reattached",
                    deployer=deployer,
                    error_code=err.code,
                )
        return limits, frozenset(damaged)

    async def _reattach_record(
        self,
        record: DeploymentRecord,
        touched: list[DeploymentRecord],
        held: Mapping[str, _Prereserved],
        limits_unread: Collection[str],
    ) -> None:
        """한 배포를 재부착한다 — 붙이거나, lost 로 두거나, 이 재부착이 만든 것을 되돌린다.

        ``limits_unread`` 는 상한을 읽지 못한 주체다 — 그 배포는 붙이지 않는다.
        """
        if record.status in (DeploymentStatus.READY, DeploymentStatus.LOST):
            named = await self._adopt_names(record)
            # 붙기 전에 쥔다 — lost 로 두는 어떤 경로든 컨테이너는 남아 포트를 쥔다 (#671)
            conflict = await self._reserve_ports(record)
            if conflict is not None and record.status == DeploymentStatus.READY:
                if await self._reattach_lost(record, f"a2a port already held: {conflict}", touched):
                    self._revoke_orphaned_identities(record)
                return
            if not named and record.status == DeploymentStatus.READY:
                # 뒤의 단계가 해시 이름을 표에 먼저 적으면 옛 이름을 다시는 넘겨받지 못한다 —
                # 여기서 닫고 다음 재부착 · 해체가 다시 넘겨받는다
                if await self._reattach_lost(record, "former container names not adopted", touched):
                    self._revoke_orphaned_identities(record)
                return
            if record.deployer in limits_unread and record.status == DeploymentStatus.READY:
                # 상한 없이 붙이면 그 사용자의 재기동이 검사를 지나지 않는다 (#1261)
                if await self._reattach_lost(
                    record, "user limits of the deployer could not be decoded", touched
                ):
                    self._revoke_orphaned_identities(record)
                return
        if record.status == DeploymentStatus.STARTING:
            # 기동 도중 죽은 배포다 — 붙일 기록(신원 포함)이 없으니 발급된 신원만 남는다
            self._revoke_orphaned_identities(record)
        if record.status != DeploymentStatus.READY:
            return
        try:
            stewards = await self._running_stewards()
            # 선언 · secrets 파일과 이름 표를 읽는다 — 포트를 넘기므로 할당은 하지 않는다 (#996)
            restart_args = await _settle(self._restart_args_of, record, stewards=stewards)
        except AaestroError as err:
            # 선언이나 secrets 가 사라졌으면 다시 세울 수 없다 — 붙지 않고
            # 운영자에게 보인다. 조용히 붙이면 첫 재시작에서 넘어진다
            if await self._reattach_lost(
                record, f"cannot rebuild from declarations: {err.message}", touched
            ):
                # 격리를 대조하지 못한 컨테이너도 신원으로 메모리·peer·모델에 닿지 못하게 한다
                self._revoke_orphaned_identities(record)
            return
        if not await self._isolated(record, restart_args, touched):
            return
        if not await _settle(self._unchanged, record):
            # 기다리는 사이 해체 · 되감기가 기록을 바꿨다 — 사이드카를 다시 세우지 않는다 (#995)
            await self._undo_reattach(record, adopted=(), sidecars=False)
            return
        # 기록된 이름만 — 배포 뒤 그래프에 더해진 에이전트는 이 배포가 띄우지 않았고 해체도
        # 치우지 않는다. 그 사이드카를 세우거나 예약하면 영영 남는다 (#1041 리뷰)
        declared = _agents_declared(record)
        if record.deployment_id in held:
            # 이제 사이드카 예약은 `_resume_sidecars` 의 것이다 — lost 면 해체까지 남는다 (#1041)
            held[record.deployment_id][1].clear()
        unready = await self._resume_sidecars(
            {name: args for name, args in restart_args.items() if name in declared}
        )
        if unready:
            if await self._reattach_lost(
                record,
                f"mcp sidecars not restored: {', '.join(unready)}",
                touched,
                sidecars=True,
            ):
                # 붙이지 않은 컨테이너가 신원으로 메모리·peer·모델에 닿지 못하게 한다 (#1293)
                self._revoke_orphaned_identities(record)
            return
        missing = []
        adopted: list[DeployedAgent] = []
        for agent in record.agents:
            # 이름으로 찾는다 — launcher 의 재시작이 컨테이너를 갈아 끼우면
            # id 와 control 포트가 바뀌지만 이름은 같은 자리를 가리킨다
            try:
                live = await self._live(record, agent)
            except Exception as err:  # noqa: BLE001 — 조회 실패는 이 배포만 lost 로; 뒤의 배포는 계속 붙는다
                self._bind_log(record).warning(
                    "container lookup failed during reattach",
                    agent=agent.name,
                    error=type(err).__name__,
                )
                missing.append(f"{agent.name} (lookup {type(err).__name__})")
                continue
            if live is None or not await self.launcher.adopt(
                agent.name,
                deployment=record.deployment_id,
                replica=agent.replica,
                container_id=live[0],
                image=agent.image,
                control_host=live[1],
                control_port=live[2],
                token=agent.token,
                a2a_port=agent.a2a_port,
                restart_args=restart_args[agent.name],
            ):
                missing.append(agent.name)
            else:
                adopted.append(agent)
        if missing:
            # 이미 붙인 레플리카도 놓는다 — 신원 없는 컨테이너가 감시 · 라우팅에 남지 않게
            for agent in adopted:
                await self.launcher.release(
                    agent.name, deployment=record.deployment_id, replica=agent.replica
                )
            if await self._reattach_lost(
                record,
                f"containers missing: {', '.join(missing)}",
                touched,
                adopted=adopted,
                sidecars=True,
            ):
                # 붙지 못한 배포의 신원이 남지 않게 — 경화 불일치 lost 와 같다
                self._revoke_orphaned_identities(record)
        elif not await _settle(self._unchanged, record):
            # 붙이는 사이 해체 · 되감기가 끝났다 — 붙인 것을 되돌리고 그 결과를 둔다 (#995)
            await self._undo_reattach(record, adopted=adopted, sidecars=True)
        else:
            touched.append(await self._refresh(record))

    async def _unattached(
        self, record: DeploymentRecord
    ) -> tuple[DeploymentRecord, dict[str, AgentManifest | None]] | None:
        """재부착이 붙이지 않은 배포 (STARTING · LOST) 의 지금 기록과 에이전트 선언 — 아니면 None.

        처음부터 그 상태였든 이번 재부착이 LOST 로 닫았든 같다 — 컨테이너가 떠 있을 수 있어
        해체까지 quota 에 센다 (#1282). ``record`` 는 이 재부착이 아는 마지막 기록이다 — 다시 읽지
        못하면 그것으로 진행한다.
        """
        unattached = (DeploymentStatus.STARTING, DeploymentStatus.LOST)
        stored: DeploymentRecord | None
        try:
            stored = await _settle(self.store.get, record.deployment_id)
        except Exception as err:  # noqa: BLE001 — 다른 배포의 재부착은 계속한다; 로그로 드러낸다
            self._bind_log(record).warning(
                "deployment record not re-read; leftover containers counted by the known one"
                if record.status in unattached
                else "deployment record not re-read after the reattach",
                error_code=_code(err),
                error=type(err).__name__,
            )
            stored = record
        if stored is None or stored.status not in unattached:
            return None
        if stored.unreadable:
            # 이름이 손상됐을 수 있다 — 해체와 같이 라벨로 채운다
            labeled = await self._readable_names(stored.deployment_id)
            stored = replace(stored, declared=(*stored.declared, *sorted(labeled)))
        return stored, await asyncio.to_thread(self._restore_declarations, stored)

    async def _readable_names(self, deployment_id: str) -> set[str]:
        """이 배포의 라벨을 단 컨테이너 중 읽히는 것의 에이전트 — 못 읽은 것은 WARN 하고 건너뛴다.

        `_labeled_names` 는 하나라도 못 읽으면 올린다 — 해체는 모르는 채 끝내면 안 되지만, 세는
        것은 읽히는 만큼이 낫다.
        """
        client = self.launcher.engine.client
        names: set[str] = set()
        try:
            found = await asyncio.to_thread(client.labeled, {DEPLOYMENT_LABEL: deployment_id})
        except Exception as err:  # noqa: BLE001 — 재부착은 계속한다; 로그로 드러낸다
            log.warning(
                "leftover containers could not be listed",
                deployment_id=deployment_id,
                error=type(err).__name__,
            )
            return names
        for container_id in found:
            try:
                names.add((await asyncio.to_thread(client.labels_of, container_id))[AGENT_LABEL])
            except Exception as err:  # noqa: BLE001 — 이 컨테이너만 모른다; 로그로 드러낸다
                log.warning(
                    "leftover container agent unknown; label not read",
                    deployment_id=deployment_id,
                    agent="unknown",
                    container_id=container_id[:12],
                    image="unknown",
                    error=type(err).__name__,
                )
        return names

    async def _restore_left_sidecars(
        self, record: DeploymentRecord, declarations: Mapping[str, AgentManifest | None]
    ) -> None:
        """붙이지 않은 배포 (`_unattached`) 에 남은 사이드카를 quota 에 다시 센다 (#910).

        에이전트가 종료됐어도 사이드카는 떠 있을 수 있다 — 에이전트 자리에 얹혀 세어지지 않는다.
        재시작으로 사라진 예약 (`sidecars_reserved`) 을 되살린다. #1041 이 이미 잡은 키는 launcher
        가 건드리지 않는다. 해체가 사이드카를 지우면 놓는다 (`release_sidecars`).
        """
        for name, manifest in declarations.items():
            await self.launcher.restore_sidecars(record.deployment_id, name, manifest)

    def _restore_declarations(self, record: DeploymentRecord) -> dict[str, AgentManifest | None]:
        """복원할 에이전트와 읽히는 선언 — 파일을 읽으므로 루프 밖 (`to_thread`) 에서 돈다.

        이름은 기록의 것이고, 비어 있으면 (옛 기록) 그래프의 노드 에이전트다. 읽지 못한 선언은
        None — 그 에이전트의 컨테이너는 실제 한도로만 센다 (WARN).
        """
        bound = self._bind_log(record)
        names = set(_agents_declared(record))
        if not names:
            try:
                topology = self.catalog.graph(record.graph)
            except AaestroError as err:
                bound.warning(
                    "deployment names unknown, graph unreadable; left containers not counted",
                    error_code=err.code,
                )
                return {}
            names = {agent_name(n.agent) for n in topology.spec.nodes if n.agent is not None}
        found: dict[str, AgentManifest | None] = {}
        for name in sorted(names):
            try:
                found[name] = self.catalog.agent(name)
            except AaestroError as err:
                bound.warning(
                    "left agent manifest unreadable; its containers counted by their limits",
                    agent=name,
                    error_code=err.code,
                )
                found[name] = None
        return found

    def _prereservable(
        self, records: Sequence[DeploymentRecord]
    ) -> list[tuple[DeploymentRecord, dict[str, AgentManifest]]]:
        """선예약할 READY 배포와 읽히는 선언 — 파일을 읽으므로 루프 밖 (`to_thread`) 에서 돈다.

        읽지 못한 그래프 · 매니페스트는 그 몫만 빠지고 WARN 을 남긴다 — 세지 못한 몫이 있다.
        """
        readable: list[tuple[DeploymentRecord, dict[str, AgentManifest]]] = []
        for record in records:
            if record.status != DeploymentStatus.READY:
                continue
            bound = self._bind_log(record)
            try:
                topology = self.catalog.graph(record.graph)
            except AaestroError as err:
                bound.warning("deployment not prereserved, graph unreadable", error_code=err.code)
                continue
            manifests: dict[str, AgentManifest] = {}
            for node in topology.spec.nodes:
                name = None if node.agent is None else agent_name(node.agent)
                if name is None or name in manifests:
                    continue
                try:
                    manifests[name] = self.catalog.agent(name)
                except AaestroError as err:
                    bound.warning(
                        "agent not prereserved, manifest unreadable",
                        agent=name,
                        error_code=err.code,
                    )
            readable.append((record, manifests))
        return readable

    def _prereserve(
        self,
        readable: Sequence[tuple[DeploymentRecord, Mapping[str, AgentManifest]]],
        held: dict[str, _Prereserved],
    ) -> None:
        """READY 배포마다 레플리카 · 사이드카의 선언 몫을 거절 없이 먼저 잡는다 (#1050).

        대상은 재부착이 다시 붙이는 것과 같다 — 기록의 레플리카, 기록된 에이전트의 사이드카.
        잡는 즉시 ``held`` 에 적는다 — 도중의 예외에도 호출자가 잡은 것을 놓는다. 이미 있던
        예약은 잡지 않는다 — 그 예약의 주인이 따로 있다. await 없이 돈다.
        """
        launcher = self.launcher
        for record, manifests in readable:
            deployment_id = record.deployment_id
            replicas: list[tuple[str, int]] = []
            sidecars: dict[str, object] = {}
            held[deployment_id] = (replicas, sidecars)
            for agent in record.agents:
                manifest = manifests.get(agent.name)
                if manifest is not None and launcher.prereserve(
                    manifest, deployment=deployment_id, replica=agent.replica
                ):
                    replicas.append((agent.name, agent.replica))
            for name in _agents_declared(record) & manifests.keys():
                key = (deployment_id, name)
                if key in launcher.sidecars_reserved:
                    continue
                launcher.reserve_sidecars(manifests[name], deployment=deployment_id)
                if key in launcher.sidecars_reserved:
                    sidecars[name] = launcher.sidecars_reserved[key]

    def _release_prereserved(self, deployment_id: str, prereserved: _Prereserved | None) -> None:
        """`_prereserve` 가 잡은 것을 놓는다 — 넘겨받은 레플리카는 실제 몫이 이미 센다.

        사이드카는 넣은 값이 그대로일 때만 놓는다 — 그 사이 해체가 남은 사이드카로 다시 잡았거나
        넓혔으면 (`reserve_sidecars` 가 새 값을 쓴다) 그 예약은 해체의 것이다.
        """
        if prereserved is None:
            return
        replicas, sidecars = prereserved
        for name, replica in replicas:
            self.launcher.release_launch(name, deployment=deployment_id, replica=replica)
        reserved = self.launcher.sidecars_reserved
        for name, value in sidecars.items():
            if reserved.get((deployment_id, name)) is value:
                del reserved[(deployment_id, name)]

    async def _mine(self, container_id: str, deployment_id: str, *, agent: str) -> bool | None:
        """이 배포의 컨테이너인가 — 라벨이 없으면 다른 holder 가 없을 때만 True.

        라벨이나 다른 holder 를 읽지 못하면 None — 남의 것일 수도 있다는 뜻이다.
        호출자는 지우지도, 사라졌다고 보지도 않는다.
        """
        try:
            labels = await asyncio.to_thread(self.launcher.engine.client.labels_of, container_id)
        except Exception as err:  # noqa: BLE001 — 가르지 못하면 지우지 않는다; 로그로 드러낸다
            log.warning(
                "container labels could not be read; left for the next teardown",
                deployment_id=deployment_id,
                agent=agent,
                container_id=container_id[:12],
                image="unknown",
                error=type(err).__name__,
            )
            return None
        owner = labels.get(DEPLOYMENT_LABEL)
        if owner is not None:
            return owner == deployment_id
        try:
            return await self._sole_holder(deployment_id, agent)
        except Exception as err:  # noqa: BLE001 — 저장소 실패가 신원 회수와 LOST 쓰기를 건너뛰지 않게 (#1310)
            log.warning(
                "container owner could not be checked; left for the next teardown",
                deployment_id=deployment_id,
                agent=agent,
                container_id=container_id[:12],
                image="unknown",
                error_code=_code(err),
            )
            return None

    async def _sole_holder(self, deployment_id: str, name: str) -> bool:
        """라벨 없는 옛 컨테이너는 그 이름을 쥔 다른 살아 있는 배포가 없을 때만 이 배포의 것이다."""
        # 같은 기준을 한 곳에 둔다 — 저장소 목록은 루프 밖에서 읽는다 (#825)
        return not await asyncio.to_thread(self._name_held_by_other, name, deployment_id)

    async def _keep_leftovers(
        self, record: DeploymentRecord, declarations: Mapping[str, AgentManifest | None]
    ) -> None:
        """붙이지 않은 배포의 남은 컨테이너를 launcher 에 넘긴다 — 해체까지 센다 (#676 · #1282).

        종료로 끊긴 기동 (STARTING) 과 LOST 가 대상이다. 이 배포의 것인지는 `DEPLOYMENT_LABEL` 로
        가른다 — 같은 이름을 다른 배포가 쥘 수 있어 이름만으로 넘겨받지 않는다. 가르지 못하면
        넘겨받지 않고 WARN 한다 (해체의 라벨 정리는 그대로 지운다). 재부착이 붙였다가 놓은
        레플리카는 launcher 가 이미 세므로 건너뛴다. 쥔 A2A 포트는 라벨로 읽어 예약한다.
        """
        bound = self._bind_log(record)
        engine = self.launcher.engine
        tracked = {la.handle.container_id for la in self.launcher.launched.values()}
        for name, manifest in declarations.items():
            try:
                found = await asyncio.to_thread(engine.client.labeled, {AGENT_LABEL: name})
            except Exception as err:  # noqa: BLE001 — 찾지 못해도 재부착은 계속; 로그로 드러낸다
                bound.warning("leftover containers could not be listed", agent=name, exc_info=err)
                continue
            for container_id in found:
                if container_id in tracked:
                    continue
                try:
                    labels = await asyncio.to_thread(engine.client.labels_of, container_id)
                except Exception as err:  # noqa: BLE001 — 가르지 못하면 넘겨받지 않는다
                    labels, reason = {}, type(err).__name__
                else:
                    reason = "no deployment label"
                owner = labels.get(DEPLOYMENT_LABEL)
                if owner is not None and owner != record.deployment_id:
                    continue  # 다른 배포의 컨테이너다
                if labels.get(ROLE_LABEL) == SIDECAR_ROLE:
                    continue  # 사이드카는 `sidecars.stop` 이 정리한다
                replica = _label_int(labels.get("aaestro.replica"))
                if owner is None or replica is None:
                    bound.warning(
                        "leftover container not kept; owner or replica unknown",
                        agent=name,
                        container_id=container_id[:12],
                        image="unknown",
                        reason=reason if owner is None else "replica unknown",
                    )
                    continue
                port = self._reserve_leftover_port(record, name, replica, labels, manifest)
                await self.launcher.keep_orphan(
                    ContainerHandle(
                        agent=name, container_id=container_id, image="unknown", control_port=0
                    ),
                    deployment=record.deployment_id,
                    replica=replica,
                    manifest=manifest,
                    a2a_port=port,
                )

    def _reserve_leftover_port(
        self,
        record: DeploymentRecord,
        name: str,
        replica: int,
        labels: Mapping[str, str],
        manifest: AgentManifest | None,
    ) -> int | None:
        """남은 컨테이너가 쥔 A2A 포트를 예약한다 — 예약한 포트 또는 None (#676)."""
        ports = self.launcher.ports
        label = _label_int(labels.get(A2A_PORT_LABEL))
        if ports is None or (manifest is not None and not manifest.spec.a2a.enabled):
            return None
        if label is None:
            self._bind_log(record).warning(
                "a2a port of a leftover container unknown; not reserved", agent=name
            )
            return None
        try:
            ports.reserve(record.deployment_id, name, label, replica=replica)
        except AaestroError as err:
            self._bind_log(record).error(
                "a2a port of a live container is held by another replica",
                agent=name,
                port=label,
                error_code=err.code,
            )
            return None
        return label

    async def _reserve_ports(self, record: DeploymentRecord) -> str | None:
        """떠 있는 컨테이너가 쥔 A2A 포트를 그 레플리카 몫으로 잡는다 — 충돌한 이름 또는 None.

        새 프로세스의 할당기는 비어 있어 잡지 않으면 새 배포가 같은 번호를 받는다 (#671). 컨테이너가
        없으면 쥔 것이 없으니 잡지 않는다 — 조회가 실패하면 쥐고 있다고 본다 (닫는 쪽).
        """
        ports = self.launcher.ports
        if ports is None:
            return None
        conflict: str | None = None
        reserved = self._reattach_reserved[record.deployment_id] = []
        for agent in record.agents:
            if agent.a2a_port is None:
                continue
            try:
                found = await self._find_container(record, agent.name, agent.replica)
            except Exception:  # noqa: BLE001 — 확인하지 못하면 컨테이너가 있다고 보고 포트를 쥔다
                found = "unknown"
            if found is None:
                continue
            held = ports.held(record.deployment_id, agent.name, replica=agent.replica)
            try:
                ports.reserve(
                    record.deployment_id, agent.name, agent.a2a_port, replica=agent.replica
                )
                if held is None:
                    reserved.append((agent.name, agent.replica, agent.a2a_port))
            except AaestroError as err:
                self._bind_log(record).error(
                    "a2a port of a live container is held by another replica",
                    agent=agent.name,
                    port=agent.a2a_port,
                    error_code=err.code,
                )
                conflict = conflict or agent.name
        return conflict

    async def _release_ports_of(self, record: DeploymentRecord, name: str) -> bool:
        """라벨로 지운 컨테이너의 포트를 놓는다 — 실제로 사라진 레플리카만 (#671).

        launcher 가 쥔 레플리카는 launcher 의 정지가 놓는다. 제거에 실패해 남았으면 예약도 남고,
        True 를 돌려줘 해체가 끝나지 않았음을 알린다 (다시 해체하면 같은 컨테이너를 다시 지운다).
        """
        ports = self.launcher.ports
        survived = False
        held = {
            launched.replica
            for launched in self.launcher.replicas_of(name, deployment=record.deployment_id)
        }
        for agent in record.agents:
            if agent.name != name or agent.replica in held:
                continue
            try:
                found = await self._find_container(record, name, agent.replica)
            except Exception:  # noqa: BLE001 — 사라졌는지 확인하지 못하면 놓지 않는다
                survived = True
                continue
            # 같은 이름의 다른 배포 컨테이너는 이 배포의 것이 남은 것이 아니다. 라벨을 읽지 못하면
            # 이 배포의 것이 남았을 수 있다고 본다 (#676)
            mine = (
                None if found is None else await self._mine(found, record.deployment_id, agent=name)
            )
            if found is not None and mine is not False:
                survived = True
            elif ports is not None and agent.a2a_port is not None:
                ports.release(
                    record.deployment_id, name, replica=agent.replica, port=agent.a2a_port
                )
        return survived

    async def _isolated(
        self,
        record: DeploymentRecord,
        restart_args: Mapping[str, Mapping[str, Any]],
        touched: list[DeploymentRecord],
    ) -> bool:
        """재부착 전에 배포의 모든 컨테이너가 runtime 의 격리대로 서 있는지 본다 (#280).

        경화 기대값은 같은 선언(``restart_args``)으로 기동 스펙을 다시 만들어 얻는다 — 기동이 쓴
        출처와 같아야 스펙이 바뀌어도 정상 컨테이너를 거절하지 않는다 (#483).

        하나라도 아니면 아무것도 붙이지 않고 lost 로 두며 그 배포의 신원을 회수한다 — 외부 경로가
        남은 컨테이너가 신원으로 메모리·peer·모델에 계속 닿지 못하게. 컨테이너는 지우지 않는다:
        운영자가 원인을 보고 해체한다.
        """
        engine = self.launcher.engine
        dropped = sorted({agent.name for agent in record.agents} - set(restart_args))
        if dropped:
            # restart_args 는 **지금** 그래프의 노드로 만든다 — 배포 뒤 빠진 노드의 컨테이너는
            # 기대값을 유도할 선언이 없다. 대조의 KeyError 는 "확인 불가" 와 섞이므로 먼저 가른다
            self._bind_log(record).error(
                "deployment not reattached — agent is no longer in the graph", agent=dropped[0]
            )
            if await self._reattach_lost(
                record, "cannot rebuild from declarations: agent is no longer in the graph", touched
            ):
                self._revoke_orphaned_identities(record)
            return False
        for agent in record.agents:
            try:
                container_id = await self._find_container(record, agent.name, agent.replica)
                if container_id is None:
                    continue  # 없는 컨테이너는 아래 대조가 missing 으로 보고한다
                await engine.verify_isolation(
                    agent.name,
                    agent.image,
                    container_id,
                    self._expected_hardening(agent, restart_args),
                )
            except AaestroError as err:
                # 경화 불일치는 어긋난 필드 이름을 함께 남긴다 — 값은 싣지 않는다
                fields = err.details.get("fields")
                reason = "container hardening mismatch" if fields else "network isolation mismatch"
                code = err.code
                extra = {"fields": fields} if fields else {}
            except Exception as err:  # noqa: BLE001 — 격리를 확인하지 못했다: 붙이지 않는 쪽으로 닫는다
                # 조회 사이에 컨테이너가 사라지거나 daemon 이 답하지 않으면 SDK 예외가 온다. 여기서
                # 새면 이 배포는 lost 도 신원 회수도 없이 남고, 뒤의 배포는 재부착조차 되지 않는다
                reason, code = "network isolation unverifiable", type(err).__name__
                extra = {}
            else:
                continue
            self._bind_log(record).error(
                "deployment not reattached — agent network isolation not confirmed",
                agent=agent.name,
                reason=reason,
                error_code=code,
                **extra,
            )
            detail = f" ({', '.join(extra['fields'])})" if extra else ""
            if await self._reattach_lost(record, f"{reason}: {agent.name}{detail}", touched):
                self._revoke_orphaned_identities(record)
            return False
        return True

    async def _find_container(
        self, record: DeploymentRecord, name: str, replica: int
    ) -> str | None:
        """이 레플리카의 컨테이너 id — 표의 이름으로 찾는다 (#889).

        표에 행이 없는 레플리카는 #889 이전 배포의 것이다: #476 이름, 없으면 그 이전 이름의
        컨테이너를 라벨 (배포 · 에이전트 · 레플리카) 이 이 레플리카와 같을 때만 넘겨받고 그 옛
        이름을 표에 적는다 — 재시작 · 프록시 · peers 가 그 이름을 계속 쓴다. 배포 라벨이 없는 더 옛
        컨테이너는
        그 에이전트를 선언한 살아 있는 배포가 이 하나뿐일 때만. 라벨이 맞지 않으면 넘겨받지 않고
        WARN 한다 — 에이전트 이름이 ``dep-<hex>-x`` 꼴이면 옛 이름이 다른 배포의 것과 같아진다.
        조회 실패는 그대로 올린다 — 호출자가 각자의 닫는 쪽으로 처리한다.
        """
        client = self.launcher.engine.client
        names = self.launcher.names
        recorded = await _settle(
            names.find, NameKind.AGENT, record.deployment_id, name, str(replica)
        )
        if recorded is not None:
            return await asyncio.to_thread(client.find, recorded)
        for old in (
            prehash_container_name(record.deployment_id, name, replica),
            legacy_container_name(name, replica),
        ):
            found = await asyncio.to_thread(client.find, old)
            if found is None:
                continue
            labels = await asyncio.to_thread(client.labels_of, found)
            if await self._labels_match(labels, record.deployment_id, name, replica):
                await _settle(
                    names.ensure, NameKind.AGENT, record.deployment_id, name, str(replica), name=old
                )
                return found
            self._bind_log(record).warning(
                "container with a former name not adopted; labels do not match",
                agent=name,
                replica=replica,
                container_id=found[:12],
                image="unknown",
            )
        return None

    async def _labels_match(
        self, labels: Mapping[str, str], deployment_id: str, name: str, replica: int
    ) -> bool:
        """옛 이름의 컨테이너가 이 레플리카의 것인가.

        에이전트 라벨은 같아야 하고 (사이드카와 같은 기준), 레플리카 라벨은 있으면 같아야 한다.
        """
        if labels.get(AGENT_LABEL) != name:
            return False
        if labels.get("aaestro.replica", str(replica)) != str(replica):
            return False
        owner = labels.get(DEPLOYMENT_LABEL)
        if owner is None:
            return await self._sole_holder(deployment_id, name)
        return owner == deployment_id

    async def _adopt_names(self, record: DeploymentRecord) -> bool:
        """#889 이전 배포의 옛 이름을 표에 적는다 — 재부착의 다른 어느 단계보다 먼저.

        배선 (peers · 사이드카 주소 · 네트워크) 이 표의 이름으로 만들어지므로, 그 전에 넘겨받을 옛
        이름이 적혀 있어야 한다. 선언을 읽지 못하면 사이드카는 건너뛴다 — 뒤의 단계가 lost 로 둔다.

        Returns:
            조회 · 표 기록이 하나라도 실패했으면 False — 호출자가 해시 이름을 쓰기 전에 닫는다.
        """
        adopted = True
        # 넘겨받은 에이전트 컨테이너 — 옛 사이드카가 사라져도 그 옛 네트워크를 지키게 한다
        containers: dict[str, list[str]] = {}
        for agent in record.agents:
            try:
                found = await self._find_container(record, agent.name, agent.replica)
                if found is not None:
                    containers.setdefault(agent.name, []).append(found)
            except Exception as err:  # noqa: BLE001 — 이 배포만 닫는다; 다른 배포는 계속 붙는다
                self._bind_log(record).warning(
                    "former container name not adopted; lookup or record failed",
                    agent=agent.name,
                    replica=agent.replica,
                    error_code=err.code
                    if isinstance(err, AaestroError)
                    else ErrorCode.INTERNAL_001,
                    error=type(err).__name__,
                )
                adopted = False
        try:
            manifests = await asyncio.to_thread(self._graph_agents, record)
        except AaestroError:
            return adopted
        sidecars = self.sidecars
        for manifest in manifests:
            if manifest.name in _agents_declared(record) and not await sidecars.adopt(
                manifest,
                deployment=record.deployment_id,
                agent_containers=containers.get(manifest.name, ()),
            ):
                adopted = False
        return adopted

    async def _live(
        self, record: DeploymentRecord, agent: DeployedAgent
    ) -> tuple[str, str, int] | None:
        """이 자리에 지금 서 있는 컨테이너의 (id, control 주소, control 포트) — 없으면 None."""
        engine = self.launcher.engine
        container_id = await self._find_container(record, agent.name, agent.replica)
        if container_id is None:
            return None
        host, port = await engine.control_address(container_id, DEFAULT_CONTROL_PORT)
        return container_id, host, port

    async def _resume_sidecars(self, restart_args: Mapping[str, Mapping[str, Any]]) -> list[str]:
        """재부착 전에 사이드카를 되살린다 — 떠 있으면 그대로, 사라졌으면 같은 선언으로 다시.

        Docker 의 재시작 상한을 넘겨 멈춘 사이드카도 여기서 다시 선다. 세울 수 없으면 그 에이전트
        이름을 돌려준다 — 배포는 lost 로 드러난다.

        세우는 await 동안 다른 배포의 기동이 그 몫을 세도록 먼저 선언 기준으로 예약하고, 떠 있는
        사이드카의 실제 한도를 읽어 큰 쪽으로 넓힌다 — quota 로 거절하지 않는다 (#1041).
        넘겨받으면 `adopt` 가 실제 몫 (`sidecars_held`) 으로 바꾸고, 넘겨받지 못하면 해체가
        사이드카를 지울 때까지 예약이 남는다 (`release_sidecars`).
        """
        for args in restart_args.values():
            self.launcher.reserve_sidecars(args["manifest"], deployment=args["deployment"])
        for args in restart_args.values():
            # 떠 있는 사이드카는 만들 때의 한도를 쥔다 (#649) — 읽지 못하면 선언 예약을 둔다
            held = await self.launcher.read_sidecars_held(
                args["deployment"], args["manifest"].name, args["manifest"], missing_ok=True
            )
            if held is not None:
                self.launcher.reserve_sidecars(
                    args["manifest"], deployment=args["deployment"], held=held
                )
        unready = []
        for name, args in restart_args.items():
            try:
                await self.sidecars.start(
                    args["manifest"], args["secrets"], deployment=args["deployment"], reuse=True
                )
            except AaestroError as err:
                log.error(
                    "mcp sidecars could not be restored",
                    deployment_id=args["deployment"],
                    agent=name,
                    error_code=err.code,
                )
                unready.append(name)
        return unready

    def _refreshed(self, record: DeploymentRecord) -> DeploymentRecord | None:
        """launcher 가 아는 현재 컨테이너로 맞춘 기록 — 바뀐 것이 없으면 None.

        재시작이 id/포트를 바꾼다. launcher 의 표를 읽으므로 루프에서만 부른다.
        """
        # 기동 · 되감기가 끝나지 않은 배포는 그 기동이 기록을 쥔다 — 여기서 READY 를 새로 쓰면
        # 되감기의 조건부 쓰기 (자기가 쓴 READY 위에만) 가 빗나가 컨테이너 없는 READY 가 남는다
        if record.status != DeploymentStatus.READY or record.deployment_id in self._starts:
            return None
        agents = []
        for agent in record.agents:
            launched = self.launcher.launched.get((record.deployment_id, agent.name, agent.replica))
            agents.append(_relaunched(agent, launched) if launched is not None else agent)
        if tuple(agents) == record.agents:
            return None
        return DeploymentRecord(
            **{**record.__dict__, "agents": tuple(agents), "updated_at": _now()}
        )

    def _refresh_now(self, record: DeploymentRecord) -> DeploymentRecord:
        """`_refresh` 의 동기판 — 동기 조회 (`get` · `deployments`) 가 쓴다."""
        refreshed = self._refreshed(record)
        return record if refreshed is None else self._write_refreshed(record, refreshed)

    async def _refresh(self, record: DeploymentRecord) -> DeploymentRecord:
        """기록을 지금 컨테이너로 맞춘다 — 쓰기는 루프 밖에서, 다른 쓰기와 섞이지 않게 (#825)."""
        refreshed = self._refreshed(record)
        if refreshed is None:
            return record
        return await _settle(self._write_refreshed, record, refreshed)

    def _write_refreshed(
        self, seen: DeploymentRecord, refreshed: DeploymentRecord
    ) -> DeploymentRecord:
        """읽은 기록이 그대로일 때만 맞춘 기록을 쓴다 — 아니면 저장된 기록을 돌려준다.

        읽기와 쓰기 사이에 해체 · 되감기가 STOPPED · FAILED · LOST 를 적었으면 그것이 이긴다 —
        옛 READY 로 덮으면 끝난 배포가 살아 있는 것으로 보인다 (#825). 대조와 쓰기는 저장소의 한
        연산이라 저장소를 함께 쓰는 다른 control plane 의 쓰기도 덮지 않는다 (#1015).
        """
        with self._record_writes:
            if self.store.replace(seen, refreshed):
                return refreshed
            stored = self.store.get(seen.deployment_id)
            return seen if stored is None else stored

    def _put(self, record: DeploymentRecord) -> None:
        """기록 쓰기 — 스레드에서 부른다 (`_settle`)."""
        with self._record_writes:
            self.store.upsert(record)

    def _abandon(self, record: DeploymentRecord) -> None:
        """생성을 기다리다 끊긴 배포의 STARTING 기록을 FAILED 로 닫는다 — 기동은 시작하지 않았다.

        이 요청이 만든 기록 (같은 서명 키) 이고 아직 STARTING 일 때만 쓴다. 쓰지 못하면 남기고
        WARN 한다 — 끊긴 요청의 취소를 저장소 오류로 바꾸지 않는다.
        """
        with self._record_writes:
            try:
                stored = self.store.get(record.deployment_id)
                if (
                    stored is None
                    or stored.a2a_secret != record.a2a_secret
                    or stored.status != DeploymentStatus.STARTING
                ):
                    return
                reason = "deploy request was canceled before the agents were started"
                # 읽은 STARTING 위에만 — 그 사이 다른 control plane 이 적은 종결을 덮지 않는다
                # (#1015)
                self.store.replace(
                    stored,
                    DeploymentRecord(
                        **{
                            **stored.__dict__,
                            "status": DeploymentStatus.FAILED,
                            "error": reason,
                            "updated_at": _now(),
                        }
                    ),
                )
            except AaestroError as err:
                self._bind_log(record).warning(
                    "canceled deployment left in starting", error_code=err.code
                )

    def _unchanged(self, seen: DeploymentRecord) -> bool:
        """저장된 기록이 읽은 기록과 같은가 — 스레드에서 부른다 (`_settle`)."""
        with self._record_writes:
            return self.store.get(seen.deployment_id) == seen

    def _put_if_unchanged(self, seen: Sequence[DeploymentRecord], record: DeploymentRecord) -> bool:
        """저장된 기록이 ``seen`` 중 하나일 때만 쓴다 — 아니면 False (`DeploymentStore.replace`).

        대조와 쓰기가 저장소의 한 연산이라 다른 control plane 이 그 사이 적은 기록을 덮지 않는다
        (#1015). 후보마다 따로 대조한다 — 하나가 이기면 나머지는 대조하지 않는다."""
        with self._record_writes:
            return any(self.store.replace(candidate, record) for candidate in seen)

    async def _reattach_lost(
        self,
        record: DeploymentRecord,
        reason: str,
        touched: list[DeploymentRecord],
        *,
        adopted: Sequence[DeployedAgent] = (),
        sidecars: bool = False,
    ) -> bool:
        """재부착의 LOST — 읽은 기록이 그대로일 때만 쓴다. 지면 이 재부착이 만든 것을 되돌린다.

        Returns:
            LOST 를 썼으면 True — 호출자는 그때만 LOST 를 전제로 한 뒷일 (신원 회수) 을 한다.
            지면 False: 이긴 기록 (READY 갱신 · 해체 · 되감기) 이 그 몫을 정한다 (#995).
        """
        if await self._mark_lost(record, reason, touched, over=(record,)):
            return True
        await self._undo_reattach(record, adopted=adopted, sidecars=sidecars)
        return False

    async def _undo_reattach(
        self, record: DeploymentRecord, *, adopted: Sequence[DeployedAgent], sidecars: bool
    ) -> None:
        """기다리는 사이 기록이 바뀐 배포에서 이 재부착이 만든 것만 되돌린다 (#995).

        해체 · 되감기가 끝낸 배포 (STOPPED · FAILED · 기록 없음) 는 다시 치울 쪽이 없다 — 붙인
        레플리카 · 되살린 사이드카 · 새로 잡은 포트 · 이름 표를 지운다. 지우지 못한 레플리카 ·
        사이드카는 launcher 가 포트 · 몫을 쥔 채 남긴다. 그 밖 (READY · LOST) 은 기록을 쓴 쪽이
        이어받으므로 붙인 레플리카만 감시에서 빼고 컨테이너 · 포트는 남긴다 (#671). 정리 하나의
        실패는 WARN 으로 남기고 재부착을 넘어뜨리지 않는다 — 해체가 이미 지운 것일 수 있다.
        shortcut: 지우기 직전마다 기록을 다시 읽지만 그 읽기와 지우기 사이의 변경은 막지 못한다,
        저장소의 조건부 정리로 닫는다 (#1015).
        """
        deployment_id = record.deployment_id
        bound = self._bind_log(record)
        reserved = self._reattach_reserved.pop(deployment_id, [])
        if not await self._ended(deployment_id):
            for agent in adopted:
                try:
                    await self.launcher.release(
                        agent.name, deployment=deployment_id, replica=agent.replica
                    )
                except Exception as err:  # noqa: BLE001 — 다른 배포의 재부착은 계속한다
                    bound.warning(
                        "replica adopted by an outdated reattach not released",
                        agent=agent.name,
                        replica=agent.replica,
                        error_code=_code(err),
                        error=type(err).__name__,
                    )
            return
        for agent in adopted:
            try:
                # 이 재부착이 붙인 레플리카만 — 포트는 제거에 성공했을 때 launcher 가 놓는다
                await self.launcher.stop(
                    agent.name, deployment=deployment_id, replica=agent.replica
                )
            except Exception as err:  # noqa: BLE001 — 다른 정리는 계속한다; 로그로 드러낸다
                bound.warning(
                    "replica adopted by an outdated reattach not stopped",
                    agent=agent.name,
                    replica=agent.replica,
                    error_code=_code(err),
                    error=type(err).__name__,
                )
        ports = self.launcher.ports
        if ports is not None:
            attached = {(agent.name, agent.replica) for agent in adopted}
            for name, replica, port in reserved:
                if (name, replica) not in attached:  # 붙이기 전에 예약만 한 것
                    ports.release(deployment_id, name, replica=replica, port=port)
        if sidecars and await self._ended(deployment_id):
            for name in sorted(_agents_declared(record)):
                if await self._stop_sidecars(name, deployment_id):
                    bound.warning(
                        "sidecars restored by an outdated reattach not removed", agent=name
                    )
                else:
                    self.launcher.release_sidecars(name, deployment=deployment_id)
        if not await self._ended(deployment_id):
            return
        try:
            self._forget(deployment_id)
            await _settle(self.store.drop_names, deployment_id)
        except Exception as err:  # noqa: BLE001 — 다음 해체 · 재배포가 다시 지운다
            bound.warning(
                "container names of an outdated reattach not dropped",
                error_code=_code(err),
                error=type(err).__name__,
            )

    async def _mark_lost_over_ended(self, record: DeploymentRecord, reason: str) -> None:
        """되감기가 남긴 것이 있는데 남의 해체가 끝난 기록을 적었으면 LOST 로 덮는다.

        끝난 기록 (STOPPED · FAILED) 이면 teardown 이 바로 반환해 남은 것을 다시 지울 쪽이 없다
        (#1015). 방금 읽은 기록 위에만 쓰고, 저장된 것이 LOST · READY · STARTING 이면 그대로
        둔다 — 그 기록을 쓴 쪽이 이어받는다. 대조에 지면 한 번만 다시 읽는다."""
        for _ in range(2):
            stored = await _settle(self.store.get, record.deployment_id)
            if stored is None or stored.status not in (
                DeploymentStatus.STOPPED,
                DeploymentStatus.FAILED,
            ):
                return
            if await self._mark_lost(record, reason, [], over=(stored,)):
                return
        self._bind_log(record).warning(
            "deployment not marked lost over an ended record; record kept changing", reason=reason
        )

    async def _ended(self, deployment_id: str) -> bool:
        """저장된 기록이 해체 · 되감기로 끝났는가 (STOPPED · FAILED · 기록 없음)."""
        stored = await _settle(self.store.get, deployment_id)
        return stored is None or stored.status in (
            DeploymentStatus.STOPPED,
            DeploymentStatus.FAILED,
        )

    async def _mark_lost(
        self,
        record: DeploymentRecord,
        reason: str,
        touched: list[DeploymentRecord],
        *,
        over: Sequence[DeploymentRecord] = (),
    ) -> bool:
        """LOST 를 쓴다. ``over`` 가 있으면 저장된 기록이 그중 하나일 때만 — 재부착 · 되감기가
        기다리는 사이 해체 (다른 control plane 의 것 포함) 가 적은 결과를 덮지 않게 (#995 · #1015).
        해체는 자기 결과를 의도적으로 덮으므로 조건 없이 쓴다."""
        lost = DeploymentRecord(
            **{
                **record.__dict__,
                "status": DeploymentStatus.LOST,
                "error": reason,
                "updated_at": _now(),
            }
        )
        if over:
            if not await _settle(self._put_if_unchanged, over, lost):
                self._bind_log(record).debug(
                    "deployment not marked lost; record changed meanwhile", reason=reason
                )
                return False
        else:
            await _settle(self._put, lost)
        touched.append(lost)
        self._bind_log(lost).warning("deployment lost", reason=reason)
        return True

    # --- 내부 --------------------------------------------------------------

    def _check_token_mode(self, topology: GraphTopology) -> None:
        """레지스트리 없이 연결을 이으면 토큰 모드다 — opt-in 이 없으면 기동 전에 거절한다 (#415).

        Raises:
            AaestroError: CONFIG/``CFG_001`` if the graph needs token mode and it is not allowed,
                VALIDATION/``VAL_002`` if it declares a ``response_budget`` in token mode (#372).
        """
        if self.access is not None and self.access_url:
            return
        self._refuse_unbudgetable(topology)
        agents = {node.id for node in topology.spec.nodes if node.agent}
        if any(c.caller in agents and c.callee in agents for c in topology.spec.connections):
            admit_token_mode(
                allowed=self.allow_token_mode, component="deployments", graph=topology.metadata.name
            )

    def _refuse_unbudgetable(self, topology: GraphTopology) -> None:
        """레지스트리 모드가 아닌데 ``response_budget`` 연결이 있으면 거절한다 (#372).

        응답 예산은 control plane 이 피호출자 신원으로 판정한다 — 레지스트리 신원 없이는 적용할 수
        없으므로 조용히 건너뛰지 않는다. 배포 게이트와 재부착 · 재시작 준비 (``_provision``) 가 같이
        부른다 — 레지스트리를 끄고 재시작한 control plane 이 표식 없이 다시 세우지 않게.

        Raises:
            AaestroError: VALIDATION/``VAL_002`` with the graph and the budgeted connections.
        """
        if self.access is not None and self.access_url:
            return
        agents = {node.id for node in topology.spec.nodes if node.agent}
        budgeted = [
            f"{c.caller}>{c.callee}"
            for c in topology.spec.connections
            if c.response_budget is not None and c.caller in agents and c.callee in agents
        ]
        if budgeted:
            raise AaestroError(
                category=ErrorCategory.VALIDATION,
                code=ErrorCode.VAL_002,
                message="response_budget needs the access registry — token mode cannot apply it",
                details={"graph": topology.metadata.name, "connections": budgeted},
            )

    async def _relayed_providers(self) -> tuple[frozenset[str], frozenset[str] | None] | None:
        """프록시가 지금 중계하는 (모델, 결정) provider — 프록시가 없으면 None (묻지 않는다).

        결정 목록 키가 없는 옛 프록시는 결정 목록이 None 이다 (중계하지 않는 것으로 본다).

        배포마다 묻는다 — 프록시의 키는 control plane 재시작 없이 바뀐다. 답하지 못하면 거절한다
        (설정 목록으로 물러나지 않는다).

        Raises:
            AaestroError: NETWORK/``NET_001`` (refused, 5xx — retryable; other statuses, a body
                that is malformed, undecodable or over the size cap — not) or ``NET_002``
                (timeout or the total deadline, retryable).
        """
        if self.egress is None:
            return None
        base = self.egress.control_url or self.egress.providers_url
        url = f"{base.rstrip('/')}{PROXY_PROVIDERS_PATH}"
        details: dict[str, Any] = {"setting": "runtime.egress_proxy.control_url (or providers_url)"}
        try:
            async with asyncio.timeout(PROXY_QUERY_TIMEOUT_S):
                body = await self._read_proxy_answer(url, details)
        except (TimeoutError, httpx.TimeoutException) as err:
            raise _proxy_error(ErrorCode.NET_002, "egress proxy timed out", details) from err
        except httpx.HTTPError as err:
            raise _proxy_error(ErrorCode.NET_001, "egress proxy unreachable", details) from err
        try:
            names = json.loads(body)
        except (ValueError, RecursionError) as err:  # 상한 안에서도 깊은 중첩은 재귀 한도를 넘는다
            raise _malformed(details) from err
        if not isinstance(names, dict):
            raise _malformed(details)
        lists = [names.get("providers"), names.get("decision_providers", ...)]
        for listed in lists:
            if listed is ...:
                continue
            if not isinstance(listed, list) or not all(isinstance(n, str) for n in listed):
                raise _malformed(details)
        return frozenset(lists[0]), (None if lists[1] is ... else frozenset(lists[1]))

    async def _read_proxy_answer(self, url: str, details: dict[str, Any]) -> bytes:
        """상한까지만 읽는다 — 넘으면 거기서 멈춘다."""
        async with (
            httpx.AsyncClient(
                transport=self.proxy_transport, timeout=PROXY_QUERY_TIMEOUT_S
            ) as client,
            client.stream("GET", url, headers={"accept-encoding": "identity"}) as answer,
        ):
            if not answer.is_success:
                # 5xx 는 일시 장애일 수 있다. 4xx 는 이 엔드포인트가 없는 옛 프록시 — 다시 해도 같다
                raise _proxy_error(
                    ErrorCode.NET_001,
                    f"egress proxy answered {answer.status_code} to the provider query",
                    {**details, "status": answer.status_code},
                    retryable=answer.is_server_error,
                )
            # 압축을 풀지 않는다 — 풀면 작은 조각 하나가 상한 검사 전에 메모리에서 부풀어 오른다.
            # identity 를 청했으니 정상 프록시는 압축하지 않는다
            if (answer.headers.get("content-encoding") or "identity").strip().lower() != "identity":
                raise _malformed({**details, "content_encoding": "not identity"})
            body = bytearray()
            async for chunk in answer.aiter_raw():
                body += chunk
                if len(body) > PROXY_ANSWER_MAX_BYTES:
                    raise _malformed({**details, "max_bytes": PROXY_ANSWER_MAX_BYTES})
            return bytes(body)

    def _graph_agents(self, record: DeploymentRecord) -> list[AgentManifest]:
        """기록된 그래프의 에이전트 선언 — 파일을 읽으므로 루프 밖 (`to_thread`) 에서 돈다."""
        return self._agents_of(self.catalog.graph(record.graph))

    def _agents_of(self, topology: GraphTopology) -> list[AgentManifest]:
        """노드별 에이전트 — 여러 노드가 같은 에이전트를 쓰면 **한 번만**."""
        seen: dict[str, AgentManifest] = {}
        for node in topology.spec.nodes:
            if node.agent is None:
                continue
            name = agent_name(node.agent)
            if name not in seen:
                seen[name] = self.catalog.agent(name)
        return list(seen.values())

    def _provision(
        self,
        topology: GraphTopology,
        manifests: Sequence[AgentManifest],
        *,
        deployment_id: str,
        a2a_secret: str,
        stewards: Mapping[str, Sequence[str]],
        ports: Mapping[str, Sequence[int]],
        credentials: Mapping[str, str] | None = None,
    ) -> dict[str, Provision]:
        """그래프 하나의 에이전트 전부에 대한 선언 마운트와 A2A 배선.

        peer 주소에 상대의 포트가 들어가므로 포트는 **기동 전에 전부** 정한다 — ``ports`` (에이전트
        → 레플리카 순서의 포트) 는 부르는 쪽이 정한다 (배포는 루프에서 할당하고, 재부착은 기록의
        포트 — 컨테이너 안의 env 는 이미 그 포트로 굳어 있다). 할당하지 않으므로 루프 밖에서
        부를 수 있다 (#996).
        ``stewards`` 는 부르는 쪽이 `_running_stewards` 로 미리 읽는다 —
        저장소 목록을 루프 밖에서 읽게 (#825).

        Raises:
            AaestroError: VALIDATION/``VAL_002`` for a ``response_budget`` without the registry.
        """
        self._refuse_unbudgetable(topology)
        agent_of_node = {
            node.id: agent_name(node.agent) for node in topology.spec.nodes if node.agent
        }
        edges = [
            (agent_of_node[c.caller], agent_of_node[c.callee])
            for c in topology.spec.connections
            if c.caller in agent_of_node and c.callee in agent_of_node
        ]
        assigned = dict(ports)
        display_names = {m.name: m.metadata.display_name for m in manifests}
        provisions: dict[str, Provision] = {}
        for manifest in manifests:
            # base 이미지 기본값(/app/manifest.yaml)이 아니라 디렉토리 마운트 안을 읽게 한다
            env: dict[str, str] = {MANIFEST_ENV: MANIFEST_MOUNT_PATH}
            credential = (credentials or {}).get(manifest.name)
            if credential:
                # 강제 지점에 내미는 에이전트 신원 (01 Access Control 6) — 배선이라 provision 에
                env[ACCESS_CREDENTIAL_ENV] = credential
                if self.access_url:
                    env[ACCESS_URL_ENV] = self.access_url
                if self.egress is not None:
                    env.update(self.egress.env_for(manifest.name, credential))
                    env.update(self.egress.decision_env(manifest))
            # 권한 에이전트는 그래프 배선이 아니라 설정이 정한다 — 떠 있으면 모두가 요청할 수
            # 있다. 호출은 표로만 증명되므로 레지스트리 모드에서만 잇는다
            reachable = (
                {s: a for s, a in stewards.items() if s != manifest.name}
                if credential and self.access_url
                else {}
            )
            own_edges = [*edges, *((manifest.name, s) for s in reachable)]
            if own_edges:
                env[A2A_EDGES_ENV] = ",".join(f"{caller}>{callee}" for caller, callee in own_edges)
                if not (credential and self.access_url):
                    # 레지스트리 모드에서는 공유 서명 키를 넣지 않는다 — 그래프의 모든
                    # 에이전트가 쥐는 키로는 누구든 다른 에이전트 행세의 토큰을 만든다 (#281)
                    env[A2A_SECRET_ENV] = a2a_secret
                    if self.allow_token_mode:
                        env[ALLOW_TOKEN_MODE_ENV] = "1"
                    else:
                        # 게이트를 거치지 않는 재부착 · 재시작 경로다 (예: 레지스트리를 끄고
                        # 재시작한 control plane). opt-in 을 넘기지 않으므로 agentd 가 거절한다
                        log.warning(
                            "a2a token mode is not allowed — the agent will refuse to start",
                            deployment_id=deployment_id,
                            graph=topology.metadata.name,
                            agent=manifest.name,
                            setting=ALLOW_TOKEN_MODE_ENV,
                        )
            # 피호출자 배포 그래프로 충분하다 — 배포 간 직접 A2A 는 거절된다 (#933)
            # 권한 에이전트는 연결 예산이 없다 (#933)
            budgeted = sorted(
                {
                    agent_of_node[c.caller]
                    for c in topology.spec.connections
                    if c.response_budget is not None
                    and c.caller in agent_of_node
                    and agent_of_node.get(c.callee) == manifest.name
                }
            )
            if budgeted and credential and self.access_url:
                # 표식만 — 예산을 적용하는 것은 control plane 이다. 레지스트리 모드에서만
                # (토큰 모드의 response_budget 은 배포가 거절한다)
                env[A2A_BUDGETED_ENV] = ",".join(budgeted)
            # 피호출자 레플리카 전부를 레플리카 순서로 — 호출자가 위임 task_id 로 고른다 (#853).
            # 같은 에이전트 쌍을 잇는 연결이 여럿이어도 (노드 id 만 다르다) 피호출자는 한 번만
            callees = dict.fromkeys(
                callee
                for caller, callee in edges
                if caller == manifest.name and assigned.get(callee)
            )
            peers = [
                f"{callee}="
                + "|".join(
                    f"{self.launcher.names.agent(deployment_id, callee, replica)}:{port}"
                    for replica, port in enumerate(assigned[callee])
                )
                for callee in callees
            ]
            peers += [
                f"{s}={'|'.join(addresses)}"
                for s, addresses in reachable.items()
                if s not in assigned
            ]
            if peers:
                env[A2A_PEERS_ENV] = ",".join(peers)
            # 모델이 읽는 ask_peer 설명용 — 권한 에이전트는 이 배포의 매니페스트가 없어 키만 보인다
            peer_names = {c: n for c in callees if (n := display_names.get(c))}
            if peer_names:
                env[A2A_PEER_NAMES_ENV] = json.dumps(peer_names, sort_keys=True)
            provisions[manifest.name] = Provision(
                env=env,
                mounts=self._mounts(manifest, deployment_id),
                # 레플리카 0 의 포트 — 되감기가 놓을 포트를 이것으로 안다
                a2a_port=next(iter(assigned.get(manifest.name, ())), None),
                image=self._baked_image(manifest),
            )
        return provisions

    @property
    def sidecars(self) -> McpSidecars:
        """이 배포들의 MCP 사이드카 — 상태가 없으므로 부를 때마다 만든다."""
        return McpSidecars(
            client=self.launcher.engine.client,
            proxy=self.sidecar_proxy,
            holds=self._holds,
            name_held_by_other=self._name_held_by_other,
            names=self.launcher.names,
        )

    def sidecar_hosts(self, deployment_id: str, agent: str) -> dict[str, str]:
        """Server → sidecar host of one deployment's agent — 레지스트리가 이그레스 프록시에 알린다.

        배포 저장소의 이름 표에서 읽는다 (#889) — 이름은 해시라 프록시가 계산할 수 없다.
        """
        return self.launcher.names.sidecars(deployment_id, agent)

    def _holds(self, deployment_id: str) -> bool:
        """이 배포가 지금 살아 있는가 — 기록이 starting · ready · lost 다."""
        record = self.store.get(deployment_id)
        return record is not None and record.status in _HOLDS_DECLARATIONS

    def _name_held_by_other(self, agent: str, deployment_id: str) -> bool:
        """``deployment_id`` 말고 이 에이전트를 선언한 살아 있는 배포가 있는가 — 라벨 없는 옛
        컨테이너 · 사이드카 (#476 이전) 의 주인을 가른다."""
        return bool(_holders(self.store.list(), [agent]).get(agent, frozenset()) - {deployment_id})

    def _check_sidecars(self, manifests: Sequence[AgentManifest]) -> None:
        """프록시를 켠 배포는 프록시를 사이드카 네트워크에 붙일 수 있어야 사이드카를 띄운다 (#304).

        붙일 수 없으면 에이전트를 사이드카에 직접 잇는 수밖에 없는데, 그러면 도구 단위 판정이
        에이전트 컨테이너 안의 검사로 떨어진다 — 강제가 아니다. 띄우지 않는다.

        Raises:
            AaestroError: CONFIG/``CFG_001`` — ``runtime.egress_proxy.container`` 가 없다.
        """
        if self.egress is None or self.sidecar_proxy is not None:
            return
        declaring = [m.name for m in manifests if sidecars_of(m)]
        if declaring:
            raise AaestroError(
                category=ErrorCategory.CONFIG,
                code=ErrorCode.CFG_001,
                message="mcp sidecars behind the egress proxy need runtime.egress_proxy.container",
                details={"agents": declaring, "setting": "runtime.egress_proxy.container"},
            )

    async def _running_stewards(self) -> dict[str, list[str]]:
        """지금 떠 있는 권한 에이전트의 A2A 주소 — 이름 → 레플리카 순서의 ``container:port`` (#853).

        처음 찾은 READY 배포의 정지되지 않은 레플리카 전부다 — 요청이 레플리카로 퍼진다.

        다른 배포에 속한 컨테이너다. 권한 에이전트를 나중에 세우면 이미 떠 있던 에이전트의 env 에는
        없다 — env 는 기동 시 고정되므로 그 에이전트를 다시 배포해야 한다 (운영 문서에 적는다).
        """
        if self.access is None:
            return {}
        # READY 배포의 것이면 어느 배포든 된다 — 권한 에이전트는 배포가 아니라 설정이 정한다 (#476).
        # 해체 중 · 실패한 배포와 제거에 실패해 Stopped 로 남은 레플리카의 포트는 닿지 않는다
        records = await asyncio.to_thread(self.store.list)  # 루프 밖에서 읽는다 (#825)
        ready = {r.deployment_id for r in records if r.status == DeploymentStatus.READY}
        found: dict[str, list[str]] = {}
        for steward in sorted(self.access.stewards):
            chosen: str | None = None
            for launched in self.launcher.replicas_of(steward):  # (배포, replica) 순 — 결정적
                if chosen is not None and launched.deployment != chosen:
                    break  # 처음 고른 배포의 레플리카만
                if (
                    launched.a2a_port is None
                    or launched.deployment not in ready
                    or launched.lifecycle.state is AgentState.STOPPED
                ):
                    continue
                name = await _settle(
                    self.launcher.names.find,
                    NameKind.AGENT,
                    launched.deployment,
                    steward,
                    str(launched.replica),
                )
                if name is None:
                    continue  # 기동된 레플리카는 이름이 표에 있다 — 없으면 고를 수 없다
                found.setdefault(steward, []).append(f"{name}:{launched.a2a_port}")
                chosen = launched.deployment
        return found

    def _issue_identities(
        self, manifests: Sequence[AgentManifest], deployment_id: str, graph: str
    ) -> dict[str, str]:
        """배포할 에이전트마다 신원 하나 — 레지스트리가 없으면 발급하지 않는다."""
        if self.access is None:
            return {}
        return {
            m.name: self.access.issue_identity(m.name, deployment_id, graph=graph)
            for m in manifests
        }

    def _revoke_identities(self, deployment_id: str) -> None:
        if self.access is not None:
            self.access.revoke_deployment(deployment_id)

    def _revoke_before_halt(self, deployment_id: str) -> Exception | None:
        """해체 · 되감기의 신원 회수 — 실패해도 먼저 난 원인을 가리지 않게 올리지 않고 돌려준다."""
        try:
            self._revoke_identities(deployment_id)
        except Exception as err:  # noqa: BLE001 — 로그로 드러내고 호출자가 LOST 로 남긴다
            log.error(
                "deployment identities not revoked",
                deployment_id=deployment_id,
                error_code=_code(err),
            )
            return err
        return None

    def _revoke_orphaned_identities(self, record: DeploymentRecord) -> None:
        if self.access is not None and self.access.revoke_deployment(record.deployment_id):
            self._bind_log(record).warning("identities of an interrupted deployment revoked")

    def _baked_image(self, manifest: AgentManifest) -> str | None:
        """재료가 있으면 프레임워크가 소유한 태그, 없으면 None (declarative agent)."""
        version = manifest.metadata.version
        if self.images is None or not self.images.needs_build(manifest.name, version):
            return None
        return image_tag(manifest.name, version)

    def _check_images(self, manifests: Sequence[AgentManifest]) -> None:
        """굽지 않은 커스텀 에이전트는 기동하지 않는다 (#266).

        배포가 대신 굽지 않는다 — 02 Lifecycle 1 은 런타임 중 빌드를 금지한다.
        재배포(reattach/restart)는 이 검사를 거치지 않는다: 이미 떠 있던 것을 다시
        세우는 일이고, 그 사이 누가 다시 굽다 실패했다고 살아 있는 배포를 잃으면 안 된다.

        Raises:
            AaestroError: VALIDATION/``VAL_002`` 매니페스트가 다른 이미지를 선언,
                RUNTIME/``RT_012`` 그 버전이 아직 `built` 가 아니거나, 기록의 태그가
                띄울 태그와 다름 (HTTP 409).
        """
        materials = self.author.materials
        for manifest in manifests:
            if self.images is None and materials is not None:
                # 재료는 있는데 빌더가 없으면 굽지 못한다 — base 이미지로 뜬다 (#1019)
                found = materials.get(manifest.name, manifest.metadata.version)
                if found and found.files:
                    raise AaestroError(
                        category=ErrorCategory.RUNTIME,
                        code=ErrorCode.RT_012,
                        message="agent image is not built — image builds are disabled",
                        agent=manifest.name,
                        details={
                            "image": image_tag(manifest.name, manifest.metadata.version),
                            "version": manifest.metadata.version,
                            "build_status": None,
                            "build_error": None,
                        },
                    )
            tag = self._baked_image(manifest)
            if tag is None or self.images is None:
                continue
            declared = manifest.spec.runtime.image
            if declared and declared != tag:
                # 두 곳이 다른 이미지를 가리키면 무엇이 도는지 알 수 없다
                raise AaestroError(
                    category=ErrorCategory.VALIDATION,
                    code=ErrorCode.VAL_002,
                    message="manifest declares an image other than its built one",
                    agent=manifest.name,
                    details={"declared": declared, "built": tag},
                )
            record = self.images.record_of(manifest.name, manifest.metadata.version)
            if record is None or not record.ok:
                raise AaestroError(
                    category=ErrorCategory.RUNTIME,
                    code=ErrorCode.RT_012,
                    message="agent image is not built — build it before deploying",
                    agent=manifest.name,
                    details={
                        "image": tag,
                        "version": manifest.metadata.version,
                        "build_status": None if record is None else record.status,
                        "build_error": None if record is None else record.error,
                    },
                )
            if record.image != tag:
                # 태그 규칙이 코드에서 바뀌면 (예: 이미지 접두사 변경) 이전에 구운 기록은
                # 옛 태그를 가리킨 채 `built` 로 남는다 — 상태만 믿으면 런타임이 새 태그를
                # 띄우다 기동 단계에서 터진다
                raise AaestroError(
                    category=ErrorCategory.RUNTIME,
                    code=ErrorCode.RT_012,
                    message="agent image was built under another tag — rebuild it before deploying",
                    agent=manifest.name,
                    details={
                        "image": tag,
                        "recorded_image": record.image,
                        "version": manifest.metadata.version,
                        "build_status": record.status,
                        "build_error": record.error,
                    },
                )

    def _expected_hardening(
        self, agent: DeployedAgent, restart_args: Mapping[str, Mapping[str, Any]]
    ) -> dict[str, Any]:
        """그 레플리카를 다시 세울 스펙의 경화 생성 인자 — launcher 의 기동과 같은 빌더."""
        args = restart_args[agent.name]
        spec = build_container_spec(
            args["manifest"],
            replica=agent.replica,
            deployment=args["deployment"],
            network=self.launcher.engine.network,
            mounts=args["mounts"],
            image=args["image"],
            base_image=self.launcher.base_image,
            extra_networks=args["networks"],
        )
        return spec.hardening_kwargs()

    def _restart_args_of(
        self, record: DeploymentRecord, *, stewards: Mapping[str, Sequence[str]]
    ) -> dict[str, dict[str, Any]]:
        """기록된 배포의 컨테이너를 같은 선언으로 다시 세우는 데 필요한 것 전부.

        ``stewards`` 는 `_running_stewards` 의 답이다 — 부르는 쪽이 루프 밖에서 읽는다 (#825).
        """
        topology = self.catalog.graph(record.graph)
        manifests = self._agents_of(topology)
        # peers 는 피호출자 레플리카 전부의 주소다 — 기동 때와 같은 레플리카 순서로 (#853)
        ports: dict[str, list[int]] = {}
        for a in sorted(record.agents, key=lambda a: (a.name, a.replica)):
            if a.a2a_port is not None:
                ports.setdefault(a.name, []).append(a.a2a_port)
        credentials = {a.name: a.access_credential for a in record.agents if a.access_credential}
        provisions = self._provision(
            topology,
            manifests,
            deployment_id=record.deployment_id,
            a2a_secret=record.a2a_secret,
            stewards=stewards,
            ports=ports,
            credentials=credentials,
        )
        # 이미지는 **기록에서** 가져온다 — 지금 스토어로 다시 유도하면, 재료·빌드 스토어 없이
        # 재시작한 control plane 에서는 None 이 되어 다음 재시작이 base 이미지로 떨어진다
        deployed = {a.name: a.image for a in record.agents}
        return {
            m.name: {
                "manifest": m,
                "secrets": self._env_for(m, provisions[m.name], record.deployment_id),
                "memory": self._memory_for(m, provisions[m.name]),
                "mounts": provisions[m.name].mounts,
                "image": deployed.get(m.name) or provisions[m.name].image,
                "networks": self.sidecars.agent_networks(m, deployment=record.deployment_id),
                "deployment": record.deployment_id,
            }
            for m in manifests
        }

    def _mounts(self, manifest: AgentManifest, deployment_id: str) -> tuple[Mapping[str, Any], ...]:
        """base 이미지에 선언을 들여보낸다 — 선언 디렉토리와 선언한 모듈, 전부 읽기 전용.

        전부 **디렉토리** 마운트다 (#275). 모듈은 선언한 ref 의 버전 디렉토리만 건다 (#435) —
        선언하지 않은 모듈은 컨테이너에 보이지 않는다. 버전 디렉토리를 통째로 갈아 끼우면
        바인드가 옛 디렉토리를 계속 보이므로 재배포해야 한다 (02 Hot Reload). 전달 원문
        디렉토리는 걸기 전에 만든다 — Docker 는 없는 호스트 경로를 root 소유로 만든다 (#372).
        """
        agent = manifest.name
        mounts: list[Mapping[str, Any]] = [
            {
                # 경로 검증을 거친 매니페스트의 디렉토리 — 루트 밖을 걸지 않는다 (#273)
                "name": str(self.catalog.agent_path(agent).parent),
                "mount_path": DECLARATION_MOUNT_PATH,
                "read_only": True,
            }
        ]
        for found in declared_modules(manifest, self.catalog.roots):
            ref = found.ref
            mounts.append(
                {
                    "name": str(found.root.resolve()),
                    "mount_path": f"{MODULES_MOUNT_PATH}/{ref.type}/{ref.name}/{ref.version}",
                    "read_only": True,
                }
            )
        if self.state_artifact_root is not None:
            delivered = _open_delivered(self.state_artifact_root, deployment_id, agent=agent)
            # 레플리카는 같은 디렉토리를 본다 — 쓰는 쪽은 오케스트레이터뿐이다
            mounts.append(
                {"name": str(delivered), "mount_path": DELIVERED_MOUNT_PATH, "read_only": True}
            )
        return tuple(mounts)

    def _env_for(
        self, manifest: AgentManifest, provision: Provision, deployment_id: str
    ) -> dict[str, str]:
        """컨테이너 env — 인프라(agent_env) < 스코프 secrets < 배선(provision) 순으로 겹친다."""
        # 배포 검증과 같은 계획이다 (#893) — 프록시가 종단하는 키는 해석 전에 빠진다 (02)
        plan = plan_secrets(
            manifest,
            groups=self.catalog.groups().items,
            keys=self.secrets.keys,
            proxied=self.egress is not None,
            user_owned=self.user_owned is not None and self.user_owned(manifest.name),
        )
        scoped = secret_env(plan, self.secrets)
        infra = dict(self.agent_env)
        if self.egress is not None:
            # agent_env 도 프록시가 쥐는 키를 거른다 — 매니페스트마다 달라 여기서 거른다
            terminated = proxy_terminated(manifest, proxied=True)
            dropped = sorted(k for k in infra if k in terminated)
            if dropped:
                log.warning(
                    "agent_env keys held by the egress proxy were not injected",
                    deployment_id=deployment_id,
                    agent=manifest.name,
                    keys=dropped,
                )
                infra = {k: v for k, v in infra.items() if k not in terminated}
        env = {**infra, **scoped, **provision.env}
        if manifest.spec.model.credential == "subscription":
            # Claude Code 는 API 키 · base URL 이 있으면 구독 토큰 대신 그쪽을 쓴다 — 하나라도
            # 남으면 구독이 조용히 무시되고 운영자 키 (프록시 종단) 로 돈다 (#1099)
            dropped = sorted(k for k in SUBSCRIPTION_OVERRIDING_ENV if k in env)
            if any(k in infra or k in scoped for k in dropped):
                log.warning(
                    "model provider keys were not injected into a subscription agent",
                    deployment_id=deployment_id,
                    agent=manifest.name,
                    keys=dropped,
                )
            env = {k: v for k, v in env.items() if k not in SUBSCRIPTION_OVERRIDING_ENV}
        return env

    def _memory_for(self, manifest: AgentManifest, provision: Provision) -> MemoryEndpoint | None:
        """Memory Service 주소와 내밀 자격.

        레지스트리가 있으면 자격은 **에이전트 신원**이다 — Memory Service 가 요청마다 레지스트리에
        묻는다. 그때 정적 토큰으로 되돌아가면 회수가 닿지 않는 뒷문이 되므로 쓰지 않는다.
        """
        if self.access is not None:
            credential = provision.env.get(ACCESS_CREDENTIAL_ENV)
            if self.memory_url and credential:
                return MemoryEndpoint(url=self.memory_url, token=credential)
            return None
        token = self.memory_tokens.get(manifest.name)
        if self.memory_url and token:
            return MemoryEndpoint(url=self.memory_url, token=token)
        return None

    async def _launch(
        self,
        manifest: AgentManifest,
        provision: Provision,
        deployment_id: str,
        *,
        ports: Sequence[int],
        launched: list[LaunchedAgent],
    ) -> None:
        """이 에이전트의 레플리카 0..N-1 을 차례로 띄워 ``launched`` 에 더한다 (#853).

        ``ports`` 는 레플리카별 A2A 포트 (A2A 를 끈 에이전트는 비었다).
        """
        # secrets 원천과 그룹 선언을 읽는다 (#996)
        env = await _settle(self._env_for, manifest, provision, deployment_id)
        sidecars = self.sidecars
        replicas = range(manifest.spec.runtime.replicas)
        # quota 에 걸리는 기동은 사이드카도 세우지 않는다 — 통과하면 그 몫을 잡아 사이드카를
        # 세우는 await 동안의 다른 기동이 센다 (#908). 레플리카 전부를 await 없이 먼저 잡는다 —
        # 한 몫은 들어가고 N 몫은 넘는 기동이 사이드카를 세우지 않게 (#853).
        # launcher.start 가 직전에 다시 본다
        reserved: list[int] = []
        try:
            for replica in replicas:
                self.launcher.reserve_launch(manifest, deployment=deployment_id, replica=replica)
                reserved.append(replica)
        except BaseException:
            for replica in reserved:
                self.launcher.release_launch(
                    manifest.name, deployment=deployment_id, replica=replica
                )
            raise
        started = 0
        try:
            # 에이전트보다 먼저 — agentd 가 기동하며 사이드카 세션을 연다 (03 Startup Sequence 3).
            # 사이드카는 (배포, 에이전트) 당 하나를 레플리카가 공유한다
            await sidecars.start(manifest, env, deployment=deployment_id)
            networks = await _settle(sidecars.agent_networks, manifest, deployment=deployment_id)
            for replica in replicas:
                launched.append(
                    await self.launcher.start(
                        manifest,
                        secrets=env,
                        replica=replica,
                        memory=self._memory_for(manifest, provision),
                        mounts=provision.mounts,
                        a2a_port=ports[replica] if ports else None,
                        image=provision.image,
                        networks=networks,
                        deployment=deployment_id,
                    )
                )
                started += 1
        finally:
            if started < len(replicas):
                # 선 사이드카가 남았을 수 있다 — 되감기 (`_unwind`) 가 지울 때까지 남은 사이드카
                # 장부로 넘겨 센다. 예약을 놓기 전에 await 없이 옮긴다 (#908)
                self.launcher.reserve_sidecars(manifest, deployment=deployment_id)
            for replica in replicas:
                self.launcher.release_launch(
                    manifest.name, deployment=deployment_id, replica=replica
                )

    def _release_ports(
        self,
        deployment_id: str,
        provisions: Mapping[str, Provision],
        manifests: Sequence[AgentManifest],
    ) -> None:
        """되감기 뒤 미리 잡아 둔 포트를 돌려준다 — 기동 전에 실패하면 stop 이 안 돌려준다."""
        if self.launcher.ports is None:
            return
        replicas = {m.name: m.spec.runtime.replicas for m in manifests}
        for agent, provision in provisions.items():
            # 제거에 실패해 남은 레플리카 · 넘겨받은 컨테이너 · 엔진이 아직 정리 중인 기동은 포트를
            # 쥔다 — 놓으면 다른 에이전트가 같은 번호를 받는다. 그 포트는 그것을 지우는 쪽 · 정리가
            # 끝나는 쪽이 놓는다 (#676 · #686)
            if provision.a2a_port is None:
                continue
            self.launcher.release_if_unowned(deployment_id, agent, 0, provision.a2a_port)
            for replica in range(1, replicas.get(agent, 1)):
                port = self.launcher.ports.held(deployment_id, agent, replica=replica)
                if port is not None:
                    self.launcher.release_if_unowned(deployment_id, agent, replica, port)

    async def _left_behind(self, deployment_id: str, names: Sequence[str]) -> list[str]:
        """정지 뒤에도 launcher 가 쥔 레플리카 · 컨테이너가 있는 이름 — 제거 실패 · 넘어진 정지.

        넘겨받은 컨테이너 (#654) 도 센다 — 재제거가 실패했는데 STOPPED 로 적으면 다시 지울 길이
        없다 (#676). 엔진이 아직 정리 중인 기동이 있는 이름도 센다 — 그 컨테이너는 생기거나 남을
        수 있고 포트를 쥔다. 남은 것으로 세어 배포를 LOST 로 둔다 (#686). 이름이 배포마다 달라 새
        배포는 막지 않는다 (#476). 레플리카 하나라도 정리 중이면 참이다 (#853).
        """

        def held(name: str) -> bool:
            return bool(
                self.launcher.replicas_of(name, deployment=deployment_id)
                or self.launcher.orphans_of(name, deployment=deployment_id)
            )

        # 이름 표는 루프 밖에서 읽는다 — 모두 쥐고 있으면 읽지 않는다 (예전과 같이)
        rows = (
            ()
            if all(held(name) for name in names)
            else await asyncio.to_thread(self.launcher.names.store.names_of, deployment_id)
        )
        settling = {
            row.agent
            for row in rows
            if row.kind is NameKind.AGENT and self.launcher.engine.pending_cleanups(row.name)
        }
        return [name for name in names if held(name) or name in settling]

    async def _wait_ready(self, launched: Sequence[LaunchedAgent]) -> None:
        deadline = self.clock() + self.ready_timeout_s
        while True:
            # 레플리카마다 같은 이름이 나온다 — 이름 목록 모양은 지키고 순서 유지로 한 번씩 (#853)
            pending = list(
                dict.fromkeys(a.agent for a in launched if not a.lifecycle.accepts_tasks)
            )
            if not pending:
                return
            if self.clock() >= deadline:
                raise AaestroError(
                    category=ErrorCategory.RUNTIME,
                    code=ErrorCode.RT_002,
                    message="agents did not become healthy before the deploy deadline",
                    details={"pending": pending, "timeout_s": self.ready_timeout_s},
                    retryable=True,
                )
            await self.sleep(self.ready_poll_s)

    async def _rollback(self, launched: Sequence[LaunchedAgent]) -> None:
        for agent in launched:
            try:
                await self.launcher.stop(
                    agent.agent, deployment=agent.deployment, replica=agent.replica
                )
            except Exception as err:  # noqa: BLE001 — 되감기 중 하나가 실패해도 나머지를 계속 정리한다
                log.error(
                    "rollback could not stop an agent",
                    deployment_id=agent.deployment,
                    agent=agent.agent,
                    container_id=agent.handle.short_id,
                    image=agent.handle.image,
                    error_code=_code(err),
                )

    def _bind_log(self, record: DeploymentRecord) -> Any:
        return log.bind(deployment_id=record.deployment_id, graph=record.graph)


def _left_reason(left: Sequence[str], *, unlisted: bool, unrevoked: bool) -> str:
    """해체 · 되감기가 LOST 로 남기는 사유 — 신원 회수 실패는 컨테이너 쪽 사유에 덧붙인다."""
    reasons = []
    if left:
        reasons.append(f"agent containers not removed: {', '.join(left)}")
    elif unlisted:
        reasons.append("deployment containers could not be listed")
    if unrevoked:
        reasons.append("agent identities not revoked")
    return "; ".join(reasons)


def _with_names(record: DeploymentRecord, names: set[str]) -> DeploymentRecord:
    """찾은 에이전트를 ``declared`` 에 더한 기록 — LOST 로 남으면 다음 해체가 그 이름을 쓴다."""
    return replace(record, declared=tuple(dict.fromkeys([*record.declared, *sorted(names)])))


def _label_int(value: str | None) -> int | None:
    """라벨 값의 음이 아닌 정수 — ASCII 숫자만. `'²'` 는 isdigit 이지만 int() 가 거절한다 (#676)."""
    return int(value) if value is not None and value.isascii() and value.isdecimal() else None


def _deployed(launched: LaunchedAgent, token: str, access_credential: str = "") -> DeployedAgent:
    return DeployedAgent(
        name=launched.agent,
        replica=launched.replica,
        container_id=launched.handle.container_id,
        image=launched.handle.image,
        control_port=launched.handle.control_port,
        token=token,
        a2a_port=launched.a2a_port,
        access_credential=access_credential,
    )


def _relaunched(agent: DeployedAgent, launched: LaunchedAgent) -> DeployedAgent:
    """컨테이너가 바뀐 자리 — 바뀌는 것은 컨테이너뿐이다.

    나머지는 **기록에서** 잇는다: 새로 만들면 기록에만 있는 값(토큰, 신원)이 조용히 빈 값이 되고,
    다음 재시작이 신원 없는 컨테이너를 세운다.
    """
    return replace(
        agent,
        container_id=launched.handle.container_id,
        image=launched.handle.image,
        control_port=launched.handle.control_port,
        a2a_port=launched.a2a_port,
    )


def _open_delivered(root: Path, deployment_id: str, *, agent: str) -> Path:
    """전달 원문 디렉토리를 만들고 원문 저장소 루트 아래 단계를 0755 로 연다 — umask 와 무관하게.

    컨테이너는 uid 1000 으로 읽는다 — umask 077 의 0700 이면 마운트는 되지만 읽히지 않는다.
    저장소 루트 자체는 건드리지 않는다 (바인드 마운트는 출처의 상위 권한을 보지 않는다).
    루트 아래 단계가 심볼릭 링크면 거절한다 — chmod · 바인드가 링크 대상 (state 원문 · 다른
    에이전트의 원문) 에 걸려 격리가 깨진다.
    """
    try:
        # 절대 경로여야 한다 — 상대 경로는 Docker 가 이름 있는 볼륨으로 읽는다
        state_root = root.resolve()
        path = delivered_root(state_root, deployment_id, agent)
        levels = [p for p in (path, *path.parents) if state_root in p.parents]
        if any(p.is_symlink() for p in levels):
            raise AaestroError(
                category=ErrorCategory.RUNTIME,
                code=ErrorCode.RT_001,
                message="delivered artifact directory is a symbolic link",
                agent=agent,
                details={"error": "symlink"},
            )
        path.mkdir(parents=True, exist_ok=True)
        for part in (path, *path.parents):
            if part == state_root:
                break
            part.chmod(DELIVERED_DIR_MODE)
    # resolve() 는 링크 순환에서 OSError 가 아니라 RuntimeError 를 던진다
    except (OSError, RuntimeError) as err:
        raise AaestroError(
            category=ErrorCategory.RUNTIME,
            code=ErrorCode.RT_001,
            message="delivered artifact directory could not be prepared",
            agent=agent,
            details={"error": type(err).__name__},
        ) from err
    return path


@dataclass(frozen=True)
class EgressEndpoints:
    """The egress proxy as agent containers reach it."""

    connect_url: str
    providers_url: str
    control_url: str | None = None
    """control plane 이 프록시 provider 창구에 닿는 주소 (#644) — 비우면 ``providers_url``.
    에이전트 env 에는 실리지 않는다."""
    decision_kinds: Mapping[str, str] = field(default_factory=dict)
    """설정 ``decision.providers`` 의 이름 → 어댑터 kind (#595) — 결정 provider 도 프록시가 종단."""
    decision_timeout_s: float = 5.0
    """설정 ``decision.timeout_s`` — agentd 는 설정 파일을 읽지 않는다."""
    ask_timeout_s: float = 300.0
    """설정 ``access.ask_timeout_s`` — 프록시의 `ask` 보류 상한 (agentd 원격 MCP 상한이 따른다)."""

    def env_for(self, agent: str, credential: str) -> dict[str, str]:
        """이 에이전트의 외부 호출 배선 — 프록시 자격은 **그 에이전트의 신원**이다."""
        parts = urlsplit(self.connect_url)
        user = f"{quote(agent, safe='')}:{quote(credential, safe='')}"
        # netloc 을 그대로 쓴다 — hostname 은 IPv6 괄호를 벗겨 `@::1:8080` 같은 깨진 주소가 된다.
        # 설정 검증이 userinfo 를 막으므로 netloc 은 host[:port] 뿐이다
        proxy = f"{parts.scheme}://{user}@{parts.netloc}"
        return {
            # 대소문자 둘 다 — 도구마다 읽는 쪽이 다르다. http 는 프록시로 보내지 않는다: 프레임워크
            # 서비스(메모리·레지스트리·peer)는 사설 네트워크의 http 다
            "HTTPS_PROXY": proxy,
            "https_proxy": proxy,
            "ANTHROPIC_BASE_URL": f"{self.providers_url.rstrip('/')}/anthropic",
            # 원격 MCP 서버도 프록시가 종단한다 — 도구 단위 판정과 자격 주입 (#282)
            MCP_PROXY_URL_ENV: f"{self.providers_url.rstrip('/')}/mcp",
            ACCESS_ASK_TIMEOUT_ENV: str(self.ask_timeout_s),
            # 키 자리에 신원을 싣는다 — 프록시가 떼고 진짜 키를 붙인다
            "ANTHROPIC_API_KEY": credential,
            # OpenAI 호환 provider 도 같은 방식이다 — 주소는 프록시 종단 창구, 키 자리는 신원
            "OPENAI_COMPAT_BASE_URL": f"{self.providers_url.rstrip('/')}/openai-compat",
            "OPENAI_COMPAT_API_KEY": credential,
        }

    def decision_env(self, manifest: AgentManifest) -> dict[str, str]:
        """결정 provider 배선 — 주소는 프록시 창구, 자격은 신원 (``ACCESS_CREDENTIAL_ENV``) 이다.

        설정에 없는 provider 는 배포 검증이 이미 거절했다 (``VAL_002``) — 여기서는 싣지 않는다.
        """
        declared = manifest.spec.decision
        kind = None if declared is None else self.decision_kinds.get(declared.provider)
        if declared is None or kind is None:
            return {}
        return {
            DECISION_URL_ENV: (
                f"{self.providers_url.rstrip('/')}/{DECISION_PROXY_PREFIX}/{declared.provider}"
            ),
            DECISION_KIND_ENV: kind,
            DECISION_TIMEOUT_ENV: str(self.decision_timeout_s),
        }


def _owned_overlap(mount_path: str) -> str | None:
    """정규화된 ``mount_path`` 가 런타임 소유 경로와 같거나 · 상위 · 하위면 그 종류.

    tmpfs 의 **하위** 는 허용한다 — tmpfs 위에 걸린 볼륨은 런타임이 쓰는 내용을 가리지 않고
    (Docker 는 얕은 마운트부터 건다) — ``/tmp/.claude`` 같은 경로다.
    """
    path = PurePosixPath(mount_path)
    for owned, kind in RUNTIME_OWNED_PATHS:
        owned_path = PurePosixPath(owned)
        # is_relative_to 는 구성 요소 단위다 — /apple 은 /app 의 하위가 아니다
        if owned_path.is_relative_to(path):
            return kind
        if path.is_relative_to(owned_path) and kind != "tmpfs":
            return kind
    return None


def _check_volume_paths(manifests: Sequence[AgentManifest]) -> None:
    """런타임 소유 경로와 겹치는 매니페스트 볼륨은 기동하지 않는다 (#524).

    같은 경로는 Docker 가 기동 때 "duplicate mount point" 로 거절하고, ``/app`` 같은 상위
    경로의 쓰기 가능한 새 볼륨은 이미지 내용을 복사받아 읽기 전용 rootfs 를 넘어 코드를
    재시작 너머로 바꾸는 자리가 된다. 스키마가 아니라 여기서 보는 이유: 목록이 runtime
    상수이고 core 는 runtime 을 import 하지 않는다 (07 Module Design 3).

    Raises:
        AaestroError: VALIDATION/``VAL_002`` — details 에 필드 위치와 겹친 경로 종류만 싣는다.
    """
    for manifest in manifests:
        for index, volume in enumerate(manifest.spec.runtime.volumes):
            kind = _owned_overlap(volume.mount_path)
            if kind is None:
                continue
            raise AaestroError(
                category=ErrorCategory.VALIDATION,
                code=ErrorCode.VAL_002,
                message="volume mount path overlaps a runtime-owned path",
                agent=manifest.name,
                details={
                    "field": f"spec.runtime.volumes[{index}].mount_path",
                    "runtime_path": kind,
                },
            )


def _providers_of(
    topology: GraphTopology, manifests: Sequence[AgentManifest]
) -> set[tuple[str, str]]:
    """(에이전트, provider) — 배포 검증 ``model_providers`` 가 보는 것과 같은 집합.

    manifest 의 primary · fallback 에, 노드 ``model`` (배포 ``model_overrides`` 가 이미 입혀진 것)
    으로 해석된 모델의 provider 를 더한다. 검증을 지난 뒤라 override 는 해석된다.
    """
    # 구독 직결 (#1099) 은 프록시가 모델을 종단하지 않는다 — override 도 credential 을 못 바꾼다
    by_name = {m.name: m for m in manifests if m.spec.model.credential == "proxy"}
    pairs = {(m.name, p) for m in by_name.values() for p in m.spec.model.providers()}
    for node in topology.spec.nodes:
        if node.agent is None or node.model is None:
            continue
        manifest = by_name.get(agent_name(node.agent))
        if manifest is not None:
            resolved = manifest.spec.model.overridden(node.model)
            pairs |= {(manifest.name, p) for p in resolved.providers()}
    return pairs


def _check_proxy_upstreams(
    topology: GraphTopology,
    manifests: Sequence[AgentManifest],
    relayed: tuple[frozenset[str], frozenset[str] | None] | None,
) -> None:
    """배포가 쓰는 모델 · 결정 provider 가 프록시에 upstream 으로 있는지 — 동기 대조만.

    조회는 선언 읽기 전에 한 번 했다 (#644, #713).

    Raises:
        AaestroError: VALIDATION/``VAL_002`` if a provider has no upstream on the proxy.
    """
    if relayed is None:
        return
    models, reported = relayed
    decisions_reported = reported is not None
    decisions = reported or frozenset()
    for manifest in sorted(manifests, key=lambda m: m.name):
        declared = manifest.spec.decision
        if declared is not None and declared.provider not in decisions:
            # 키가 없으면 옛 프록시일 수 있다 — 운영자가 provider 설정이 아니라 프록시를 보게 한다
            reason = (
                f"decision provider has no upstream on the egress proxy: {declared.provider}"
                if decisions_reported
                else "the egress proxy does not report decision upstreams (older proxy?): "
                f"{declared.provider}"
            )
            raise AaestroError(
                category=ErrorCategory.VALIDATION,
                code=ErrorCode.VAL_002,
                message=reason,
                details={"agent": manifest.name, "provider": declared.provider},
            )
    for agent, provider in sorted(_providers_of(topology, manifests)):
        if provider not in models:
            raise AaestroError(
                category=ErrorCategory.VALIDATION,
                code=ErrorCode.VAL_002,
                message=f"model provider has no upstream on the egress proxy: {provider}",
                details={"agent": agent, "provider": provider},
            )


def _refuse_operator_keys(
    topology: GraphTopology, manifests: Sequence[AgentManifest], *, allowed: bool
) -> None:
    """운영자 키 자격이 없는 주체의 배포를 거절한다 — 판정은 이 한 곳이다 (#1109).

    프록시가 종단하는 모델 (``credential: subscription`` 이 아닌 것 — 노드 · 배포 override 를 입힌
    최종 모델) 과 결정 provider 는 운영자 키를 쓴다.
    """
    # 후속 #1114: 사용자 자신의 키가 있으면 여기서 통과시킨다
    if allowed:
        return
    by_name = {m.name: m for m in manifests}
    for node in topology.spec.nodes:
        manifest = None if node.agent is None else by_name.get(agent_name(node.agent))
        if manifest is None:
            continue
        if manifest.spec.model.overridden(node.model).credential != "subscription":
            raise _operator_key_refused(
                manifest.name,
                "spec.model.credential" if node.model is None else f"nodes.{node.id}.model",
                "operator_key_not_allowed",
            )
    for manifest in sorted(manifests, key=lambda m: m.name):
        if manifest.spec.decision is not None:
            raise _operator_key_refused(
                manifest.name, "spec.decision", "decision_operator_key_not_allowed"
            )


def _operator_key_refused(agent: str, field_name: str, reason: str) -> AaestroError:
    return AaestroError(
        category=ErrorCategory.FORBIDDEN,
        code=ErrorCode.ACC_001,
        message="this account may not deploy agents that use operator keys",
        details={"field": field_name, "reason": reason, "agent": agent},
    )


def _proxy_error(
    code: ErrorCode, message: str, details: dict[str, Any], *, retryable: bool = True
) -> AaestroError:
    return AaestroError(
        category=ErrorCategory.NETWORK,
        code=code,
        message=message,
        retryable=retryable,
        details=details,
    )


def _malformed(details: dict[str, Any]) -> AaestroError:
    # 모양이 틀린 답은 다시 물어도 같다 — 프록시 버전 · 배치 문제다
    return _proxy_error(
        ErrorCode.NET_001, "egress proxy provider list is malformed", details, retryable=False
    )


async def _settle_on[**P, T](
    executor: concurrent.futures.Executor, call: Callable[P, T], *args: P.args, **kwargs: P.kwargs
) -> T:
    """`_settle` 과 같되 기본 executor 가 아니라 ``executor`` 의 스레드에서 돈다."""
    loop = asyncio.get_running_loop()
    return await _finish(loop.run_in_executor(executor, functools.partial(call, *args, **kwargs)))


async def _finish[T](running: asyncio.Future[T]) -> T:
    """스레드의 호출을 끝까지 기다리고, 그 사이 온 취소는 호출이 끝난 뒤에 올린다."""
    interrupted = False
    while not running.done():
        try:
            await asyncio.wait({running})
        except asyncio.CancelledError:
            interrupted = True
    if interrupted:
        running.exception()  # 실패를 거둔다 — 볼 곳이 없다는 경고를 남기지 않게
        raise asyncio.CancelledError
    return running.result()


def _code(err: BaseException) -> str:
    return str(getattr(err, "code", type(err).__name__))


# 프레임워크 배선 키 (`AAESTRO_EGRESS_*` 포함) — 운영자 공용 env 로 못 준다 (#927)
WIRING_ENV_PREFIX = "AAESTRO_"


def _looks_secret(key: str) -> bool:
    upper = key.upper()
    return any(
        marker in upper
        for marker in (
            "SECRET",
            "TOKEN",
            "PASSWORD",
            "PASSWD",
            "API_KEY",
            "APIKEY",
            "CREDENTIAL",
            "PRIVATE_KEY",
        )
    )


__all__ = [
    "DEGRADED",
    "DeployedAgent",
    "DeploymentManager",
    "DeploymentRecord",
    "DeploymentStatus",
    "DeploymentStore",
    "InMemoryDeploymentStore",
    "ObservedDeployment",
    "ReplicaState",
    "SqliteDeploymentStore",
    "not_deployed",
]
