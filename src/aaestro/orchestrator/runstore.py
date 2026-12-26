"""Cross-process run registry.

``RunHandle`` 은 run 을 구동하는 **프로세스의 메모리에만** 있다. 그래서 다른
프로세스는 그 run 을 조회할 수도, drain 을 요청할 수도 없다 (#102).

이 저장소는 그 격차만 메운다 — **state 는 담지 않는다**. state 는 checkpointer
소관이고, 두 곳에 두면 어느 쪽이 진실인지 모호해진다.
"""

from __future__ import annotations

import contextlib
import json
import sqlite3
import threading
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.core.manifest import agent_name
from aaestro.core.sqlite import sqlite_transient

if TYPE_CHECKING:
    from collections.abc import Sequence

    from aaestro.core.topology import GraphTopology

_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    run_id         TEXT PRIMARY KEY,
    graph          TEXT NOT NULL,
    mode           TEXT NOT NULL,
    status         TEXT NOT NULL,
    iteration      INTEGER NOT NULL DEFAULT 0,
    failure_streak INTEGER NOT NULL DEFAULT 0,
    drain          INTEGER NOT NULL DEFAULT 0,
    updated_at     TEXT NOT NULL,
    model_overrides TEXT NOT NULL DEFAULT '{}',
    memory_spaces  TEXT NOT NULL DEFAULT '{}',
    agents         TEXT NOT NULL DEFAULT '[]',
    transitions    INTEGER NOT NULL DEFAULT 0,
    owner          TEXT NOT NULL DEFAULT '',
    lease_until    REAL NOT NULL DEFAULT 0,
    epoch          INTEGER NOT NULL DEFAULT 0,
    origin_iteration INTEGER NOT NULL DEFAULT -1,
    origin_attempt INTEGER NOT NULL DEFAULT 0,
    nonce          TEXT NOT NULL DEFAULT '',
    deployment_id  TEXT NOT NULL DEFAULT '',
    forked_from    TEXT NOT NULL DEFAULT '{}',
    pending_gate   TEXT NOT NULL DEFAULT '',
    pending        TEXT NOT NULL DEFAULT '{}',
    graph_version  TEXT NOT NULL DEFAULT ''
);
"""

_INHERITED_SCHEMA = """
CREATE TABLE IF NOT EXISTS inherited_spaces (
    run_id       TEXT NOT NULL,
    alias        TEXT NOT NULL,
    origin_run   TEXT NOT NULL,
    origin_alias TEXT NOT NULL,
    space_id     TEXT NOT NULL,
    PRIMARY KEY (run_id, alias)
)
"""
"""fork 가 이어받은 run space (#365) — 행은 fork 기록과 한 트랜잭션에서만 생기고 바뀌지 않는다."""

_DECISIONS_SCHEMA = """
CREATE TABLE IF NOT EXISTS run_decisions (
    seq            INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id         TEXT NOT NULL,
    gate_id        TEXT NOT NULL,
    node_id        TEXT NOT NULL,
    gate           TEXT NOT NULL,
    iteration      INTEGER NOT NULL,
    requested_at   REAL NOT NULL,
    verdict        TEXT NOT NULL,
    decided_by     TEXT NOT NULL,
    reason         TEXT NOT NULL,
    patched_fields TEXT NOT NULL,
    decided_at     REAL NOT NULL,
    skipped        INTEGER NOT NULL DEFAULT 0
)
"""
"""승인 게이트의 결정 이력 (#1000) — 행은 ``decide`` 가 run 갱신과 한 트랜잭션에서만 남기고
바뀌지 않는다. 한 대기에 결정이 하나뿐인 것은 run 갱신의 조건이, 게이트 id 가 run 안에서 한 번뿐인
것은 ``park`` 의 조건이 지킨다 — 그래서 이 표에는 유일 제약을 두지 않는다 (decide 의 삽입이 충돌로
실패해 run 이 대기에 갇히지 않게). 순서는 삽입 순서 (``seq``) 다."""
_DECISIONS_INDEX = "CREATE INDEX IF NOT EXISTS run_decisions_run ON run_decisions (run_id)"

_ADDED_DECISION_COLUMNS: dict[str, tuple[str, Any]] = {
    # 회차 건너뛰기가 없던 시절의 결정은 run 을 이었거나 끝냈다 (#998)
    "skipped": ("INTEGER NOT NULL DEFAULT 0", 0),
}
"""결정 이력 표에 더해진 컬럼 — `_ADDED_COLUMNS` 와 같은 규칙."""

_INHERITED_INDEX = (
    "CREATE INDEX IF NOT EXISTS inherited_spaces_by_space ON inherited_spaces (space_id)"
)

_ADDED_COLUMNS: dict[str, tuple[str, Any]] = {
    "model_overrides": ("TEXT NOT NULL DEFAULT '{}'", "{}"),
    # 이 컬럼이 없던 시절의 run 은 빈 스냅샷 — run space 가 없다 (#608)
    "memory_spaces": ("TEXT NOT NULL DEFAULT '{}'", "{}"),
    "agents": ("TEXT NOT NULL DEFAULT '[]'", "[]"),
    "transitions": ("INTEGER NOT NULL DEFAULT 0", 0),
    # 임대가 없던 시절의 run 은 소유자 없음 · 만료된 임대 — running 이면 재개할 수 있다 (#662)
    "owner": ("TEXT NOT NULL DEFAULT ''", ""),
    "lease_until": ("REAL NOT NULL DEFAULT 0", 0.0),
    # task_id 범위가 없던 시절의 run — 옛 소유자는 무작위 id 를 썼으니 어느 값이든 겹치지 않는다
    "epoch": ("INTEGER NOT NULL DEFAULT 0", 0),
    "origin_iteration": ("INTEGER NOT NULL DEFAULT -1", -1),
    "origin_attempt": ("INTEGER NOT NULL DEFAULT 0", 0),
    # nonce 없는 옛 기록은 그 run 을 처음 다시 쓰는 소유자가 채운다 (upsert)
    "nonce": ("TEXT NOT NULL DEFAULT ''", ""),
    # 배포가 run 을 묶지 않던 시절의 run — 재개가 그 그래프의 유일한 READY 배포로 채운다 (#476)
    "deployment_id": ("TEXT NOT NULL DEFAULT ''", ""),
    # fork 가 없던 시절의 run 은 분기된 run 이 아니다 (#365)
    "forked_from": ("TEXT NOT NULL DEFAULT '{}'", "{}"),
    # 승인 게이트가 없던 시절의 run 은 결정을 기다리지 않는다 (#1000)
    "pending_gate": ("TEXT NOT NULL DEFAULT ''", ""),
    "pending": ("TEXT NOT NULL DEFAULT '{}'", "{}"),
    # 그래프 버전을 남기지 않던 시절의 run — 재개가 버전을 대조하지 않는다 (#975)
    "graph_version": ("TEXT NOT NULL DEFAULT ''", ""),
    # 실패 코드를 남기지 않던 시절의 run — 끝난 failed run 의 조회가 error 없이 답한다 (#1079)
    "error_code": ("TEXT NOT NULL DEFAULT ''", ""),
    "error_category": ("TEXT NOT NULL DEFAULT ''", ""),
    "error_retryable": ("INTEGER NOT NULL DEFAULT 0", 0),
    # 제출 주체를 남기지 않던 시절의 run 은 운영자 것이다 — 채널 토큰에 열리지 않는다 (#1080)
    "submitted_by": ("TEXT NOT NULL DEFAULT 'operator'", "operator"),
    # 세션 없이 제출된 run (#1163)
    "session_id": ("TEXT NOT NULL DEFAULT ''", ""),
    # 회차 건너뛰기가 없던 시절의 run 은 건너뛴 적이 없다 (#998)
    "skip_streak": ("INTEGER NOT NULL DEFAULT 0", 0),
}
"""첫 스키마 이후 더해진 컬럼 — 이름 → (선언, 그 기본값). `_migrate` 가 옛 DB 에 선언을 채우고,
읽기 전용 저장소는 마이그레이션 없이 옛 DB 를 기본값으로 읽는다. 새로 더할 때 여기에도 적는다."""


_NO_FAILURE: dict[str, Any] = {"error_code": "", "error_category": "", "error_retryable": False}
"""재개가 지우는 실패 코드 (#1079) — 끝난 뒤 남는 코드는 그 끝의 것이어야 한다."""


def _storage_error(message: str, err: sqlite3.Error | None = None, **details: str) -> AaestroError:
    """Run 레지스트리 실패를 STORAGE 카테고리로 옮긴다 — sqlite 잠금류만 retryable."""
    return AaestroError(
        category=ErrorCategory.STORAGE,
        code=ErrorCode.STOR_003,
        message=message,
        retryable=err is not None and sqlite_transient(err),
        details=details,
    )


WAITING_HUMAN = "waiting_human"
"""``RunStatus.WAITING_HUMAN`` — 사람의 결정을 기다리는 run (#1000). 임대 · 슬롯을 쥐지 않는다."""

GATE_KINDS = frozenset({"before", "after"})
VERDICTS = frozenset({"approve", "reject", "edit", "timeout", "drained"})
RESUMING_VERDICTS = frozenset({"approve", "edit"})
"""대기한 회차를 그대로 잇는 결정 — ``GateDecision.resumes`` 가 건너뛰기와 함께 본다."""
SKIPPING_VERDICTS = frozenset({"reject", "timeout"})
"""``on_reject: skip_iteration`` 게이트에서 회차를 건너뛸 수 있는 결정 (#998)."""


@dataclass(frozen=True)
class Gate:
    """A pending human decision on one node (#1000).

    run 이 기다리는 승인 게이트 한 건 — 값은 싣지 않는다 (``summary`` 는 필드 이름 → 추정 토큰 수).
    ``gate_id`` 는 run 안에서 한 번만 쓴다 — 결정 요청이 대기 한 번을 가리키게 저장소의 ``park`` 가
    결정된 id 를 거절한다. 다음 조각의 호출자가 대기마다 새 id 를 만든다.
    """

    gate_id: str
    node_id: str
    kind: str
    """``before`` (노드 실행 전) | ``after`` (노드 출력 병합 전)."""
    iteration: int
    requested_at: float
    deadline: float | None = None
    """결정 마감 (epoch 초) — 없으면 기다린다."""
    summary: Mapping[str, int] = field(default_factory=dict)
    skips: bool = False
    """반려 · 만료가 run 을 멈추지 않고 그 service 회차만 건너뛴다 (#998) — park 하는 구동이 run 의
    기록된 버전의 ``on_reject`` 로 정한다. 결정 · 만료는 카탈로그가 아니라 이 값을 본다."""

    def __post_init__(self) -> None:
        if not self.gate_id:
            raise ValueError("gate id must not be empty")
        if self.kind not in GATE_KINDS:
            raise ValueError("gate kind must be before or after")
        object.__setattr__(self, "summary", MappingProxyType(dict(self.summary)))

    def pending(self) -> dict[str, Any]:
        """``pending`` 컬럼의 JSON 모양."""
        return {
            "node_id": self.node_id,
            "kind": self.kind,
            "iteration": self.iteration,
            "requested_at": self.requested_at,
            "deadline": self.deadline,
            "summary": dict(self.summary),
        }


@dataclass(frozen=True)
class GateDecision:
    """A human (or timeout · drain) decision on a gate (#1000)."""

    verdict: str
    decided_by: str
    decided_at: float
    reason: str = ""
    patched_fields: tuple[str, ...] = ()
    """``edit`` 가 고친 state 필드 이름 — 값은 싣지 않는다."""
    skipped: bool = False
    """반려 · 만료가 run 을 끝내지 않고 그 service 회차만 건너뛰었다 (#998) — 게이트 노드의
    ``on_reject`` 선언을 보고 결정을 내리는 쪽이 정한다."""

    def __post_init__(self) -> None:
        if self.verdict not in VERDICTS:
            raise ValueError("unknown gate verdict")
        if self.skipped and self.verdict not in SKIPPING_VERDICTS:
            raise ValueError("only reject or timeout can skip an iteration")
        object.__setattr__(self, "patched_fields", tuple(self.patched_fields))

    @property
    def resumes(self) -> bool:
        """run 을 ``running`` 으로 두고 이긴 쪽이 임대를 쥐는가 — 아니면 ``stopped`` 로 끝낸다."""
        return self.verdict in RESUMING_VERDICTS or self.skipped


def drained_at(gate: Gate) -> GateDecision:
    """park 하는 순간 drain 요청이 있던 게이트의 닫기 — 대기 중 drain 과 같은 결정 (#1003)."""
    return GateDecision(verdict="drained", decided_by="operator", decided_at=gate.requested_at)


@dataclass(frozen=True)
class DecisionEntry:
    """One line of a run's gate decision history."""

    run_id: str
    gate: Gate
    decision: GateDecision


@dataclass(frozen=True)
class RunRecord:
    """One run as other processes can see it.

    다른 프로세스가 볼 수 있는 run 한 건. ``drain`` 은 **요청 플래그**이고,
    실제 정지는 구동 프로세스가 iteration 경계에서 수행한다.
    """

    run_id: str
    graph: str
    mode: str
    status: str
    iteration: int = 0
    failure_streak: int = 0
    skip_streak: int = 0
    """service: 승인 게이트의 반려 · 만료로 연속해 건너뛴 회차 수 (#998) — 건너뛰는 ``decide`` 가
    올리고 회차가 끝까지 가면 0 이다. 실패한 회차는 바꾸지 않는다. 건너뛴 뒤의 대기 단계다."""
    drain: bool = False
    updated_at: str = ""
    model_overrides: dict[str, dict[str, Any]] = field(default_factory=dict)
    """제출 시 배포에서 **복사**한 노드별 모델 override — resume 이 같은 모델로 잇는다.
    배포 기록을 다시 찾지 않으므로 배포가 사라져도 run 은 시작할 때의 모델을 쓴다.

    한 번 정해지면 바뀌지 않는다: 빈 값으로 갱신하면 기존 값을 보존한다. run 기록은
    핸들만 아는 여러 곳(슬롯 · iteration 진행)이 다시 쓰므로, 그 갱신이 지우면 안 된다."""
    memory_spaces: Mapping[str, str] = field(default_factory=dict)
    """run 이 시작할 때 그래프가 선언한 run scope space — 별칭 → memoryset ref (#608).

    처음 기록할 때만 쓰이고 그 뒤의 갱신은 바꾸지 않는다: run space 는 run 이 시작할 때의 그래프
    버전으로 정해지고 (#468 결정 a), 재개가 현재 카탈로그의 그래프로 덮으면 안 된다."""
    agents: tuple[str, ...] = ()
    """같은 시점의 노드 에이전트 이름 — run space 에 닿는 참여자. ``memory_spaces`` 와 같이
    고정이다."""
    transitions: int = 0
    """상태가 바뀐 횟수 — 저장소가 센다 (쓰는 쪽이 준 값은 무시한다). 단조 증가라 한 폴링 주기
    안에 끝 → 재개 → 끝이 몰려도 ``liveness`` 가 달라진다 (#608)."""
    owner: str = ""
    """run 을 구동하는 소유자 (``RunLease.owner``) — 빈 값은 소유자 없음 (옛 기록, #662).

    mission 과 service 가 같은 임대를 쓴다 (#723). 소유자가 없는 기록에 소유자가 있는 갱신이 오면
    그 소유자가 처음 소유자가 된다 (임대도 같이).
    그 뒤로는 ``claim`` 만 바꾼다. 소유자가 있는 기록은 같은 소유자의 갱신만 받는다 — 임대를 잃은
    옛 소유자가 새 소유자의 기록을 덮지 못한다."""
    lease_until: float = 0.0
    """소유자의 임대 만료 시각 (epoch 초) — 소유자가 ``renew`` 로 미룬다. 이 시각이 지난 ``running``
    run 은 소유자가 죽은 것으로 보고 다른 프로세스가 ``claim`` 으로 가져갈 수 있다."""
    epoch: int = 0
    """끝난 run 을 다시 연 횟수 — 저장소가 센다 (``reopen`` 이 끝난 run 을 가져갈 때만 오른다, 쓰는
    쪽이 준 값은 처음 기록 뒤 무시한다). 노드 task_id 의 범위에 든다 (#743): 오르지 않으면 재개가
    agentd 완료 캐시의 영구 실패를 그 자리에서 돌려받는다. 임대 만료로 가져간 재개는 올리지 않는다 —
    죽은 소유자가 보낸 실행에 합류해야 한다."""
    origin_iteration: int = -1
    """service: 지금 (또는 마지막으로) 시작한 iteration 의 입력이 나온 iteration — 첫 입력은 시작
    회차 − 1. 소유자가 iteration 을 시작하기 **전에** 쓴다 (#743)."""
    origin_attempt: int = 0
    """service: 같은 입력으로 다시 돈 횟수 (실패 뒤 재시도마다 +1). ``origin_iteration`` 과
    함께 노드 task_id 의 범위다 — 임대 만료로 가져간 재개는 이 둘을 그대로 써서 죽은 소유자와
    같은 id 가 된다."""
    nonce: str = ""
    """run 기록을 처음 만들 때 정한 무작위 값 — 노드 task_id 의 범위다 (#743).

    저장소가 초기화돼 같은 run id 를 다시 쓰는 run 이 앞선 run 의 agentd 완료 결과에 합류하지
    않게 한다. 한 번 정해지면 바뀌지 않는다: 갱신은 빈 값 (옛 기록) 만 채운다 — 소유자만 갱신할
    수 있으므로 claim · reopen 을 이긴 쪽 하나가 채운다. 재개는 기록의 값을 읽어 죽은 소유자와 같은
    id 를 낸다."""
    deployment_id: str = ""
    """run 의 노드 태스크가 가는 배포 (#476) — 같은 그래프를 여러 배포가 띄워도 run 은 자기 배포의
    레플리카로만 간다. ``nonce`` 와 같이 빈 값 (옛 기록) 만 채우고 그 뒤로는 바뀌지 않는다."""
    forked_from: Mapping[str, str] = field(default_factory=dict)
    """이 run 이 분기된 곳 — ``{"run_id", "checkpoint"}`` (#365), 분기된 run 이 아니면 빈 값.

    ``memory_spaces`` 와 같이 처음 기록에서만 정해지고 그 뒤의 갱신은 바꾸지 않는다."""
    graph_version: str = ""
    """run 이 시작할 때 쓴 그래프의 ``metadata.version`` (#975) — 재개는 카탈로그의 현재 버전과
    다르면 거절한다. ``memory_spaces`` 와 같이 처음 기록에서만 정해진다.
    빈 값은 옛 기록 (대조 없음)."""
    gate: Gate | None = None
    """기다리는 승인 게이트 — ``park`` 가 정하고 ``decide`` 가 비운다 (#1000).
    갱신 (upsert) 은 바꾸지 않는다."""
    error_code: str = ""
    """run 을 failed 로 끝낸 실패의 코드 (#1079) — 빈 값은 없음. ``record_failure`` 만 쓰고
    ``reopen`` · ``claim`` 이 지운다 (갱신은 바꾸지 않는다). message · details 는 값이 섞여
    남기지 않는다."""
    error_category: str = ""
    error_retryable: bool = False
    submitted_by: str = "operator"
    """run 을 제출한 쪽 — ``operator`` | ``channel`` (#1080).
    채널 토큰은 ``channel`` run 에만 닿는다.
    ``memory_spaces`` 와 같이 처음 기록에서만 정해지고 그 뒤의 갱신 · 재개는 바꾸지 않는다."""
    session_id: str = ""
    """이 run 을 낳은 대화 세션 (#1163) — 빈 값은 세션 없음. ``submitted_by`` 와 같이 처음
    기록에서만 정해지고 그 뒤의 갱신 · 재개는 바꾸지 않는다."""

    def __post_init__(self) -> None:
        # 스냅샷은 권한 판정의 근거다 — 넘겨준 dict 나 읽어 간 값을 바꿔 run space 가 늘면 안 된다
        object.__setattr__(self, "memory_spaces", MappingProxyType(dict(self.memory_spaces)))
        object.__setattr__(self, "agents", tuple(self.agents))
        object.__setattr__(self, "forked_from", MappingProxyType(dict(self.forked_from)))

    def orphaned(self, now: float) -> bool:
        """소유자가 죽은 run 인가 — ``running`` 인데 임대가 ``now`` 에 만료됐다 (#662).

        draining 은 대상이 아니다: 정지를 요청받은 run 이라 재개하지 않는다. 임대가 없는
        옛 기록 (``lease_until`` 0) 은 만료로 본다.
        """
        return self.status == "running" and self.lease_until <= now

    @property
    def live(self) -> bool:
        """진행 중인가 — run space 를 쓸 수 있는 동안 (끝난 run 은 읽기만, 09 Scope Rule 1)."""
        return self.status in LIVE_STATUSES

    @property
    def unfinished(self) -> bool:
        """끝나지 않았는가 — 진행 중이거나 결정을 기다린다 (선언 고정 · run space rw)."""
        return self.status in UNFINISHED_STATUSES


@dataclass(frozen=True)
class InheritedSpace:
    """One run space a forked run reads from another run (#365).

    fork 가 ``inherit_run_memory`` 로 이어받은 run space 한 행 — fork 기록과 함께 한 번 정해지고
    바뀌지 않는다. 판정 · 조립은 이 행만 읽는다 (``forked_from`` 계보를 따라가지 않는다).
    """

    run_id: str
    """이어받은 run (fork)."""
    alias: str
    """fork 의 노드가 부르는 별칭 — ``origin.<원본 별칭>``."""
    origin_run: str
    origin_alias: str
    space_id: str
    """원본 space id — ``run:<origin_run>:<origin_alias>``. 판정 대상이 이것이다."""


LIVE_STATUSES = frozenset({"running", "draining"})
"""진행 중인 run 의 상태 — ``RunStatus`` 의 RUNNING · DRAINING (run.py 가 이 모듈을 import 해
여기서는 enum 을 쓰지 못한다. 두 집합이 같다는 것은 테스트가 지킨다)."""

UNFINISHED_STATUSES = LIVE_STATUSES | {WAITING_HUMAN}
"""끝나지 않은 run 의 상태 — 진행 중 + 결정 대기. 대기 중인 run 은 live 가 아니다
(임대 · 슬롯 없음)."""


def participation(topology: GraphTopology) -> dict[str, Any]:
    """The run-start snapshot a record keeps — run scope spaces and node agents (#608).

    run 시작 시점의 참여 스냅샷 — ``RunRecord`` 의 ``memory_spaces`` · ``agents`` ·
    ``graph_version`` 인자.
    서브그래프 노드는 에이전트가 아니라 들어가지 않는다.
    """
    return {
        "memory_spaces": {s.alias: s.ref for s in topology.spec.memory.spaces},
        "agents": tuple(sorted({agent_name(n.agent) for n in topology.spec.nodes if n.agent})),
        "graph_version": topology.metadata.version,
    }


def refuse_version_drift(record: RunRecord, topology: GraphTopology) -> None:
    """Refuse to resume a run on a graph version other than the one it started with (#975).

    run 이 시작한 그래프 버전과 카탈로그의 현재 버전이 다르면 ``GRAPH_006`` — 재개는 같은
    checkpoint 를 이어 쓰므로 다른 토폴로지로 잇지 않는다. 버전을 남기지 않은 옛 기록은 대조하지
    않는다. 버전을 올리지 않고 내용만 바꾼 그래프는 잡지 못한다.
    """
    current = topology.metadata.version
    if record.graph_version and record.graph_version != current:
        raise AaestroError(
            category=ErrorCategory.GRAPH,
            code=ErrorCode.GRAPH_006,
            message="graph version differs from the one the run started with",
            details={"recorded": record.graph_version, "current": current},
        )


@runtime_checkable
class RunStore(Protocol):
    """Where run records live so other processes can reach them."""

    def upsert(self, record: RunRecord) -> bool:
        """run 기록을 남긴다 (없으면 생성, 있으면 갱신).

        소유자가 있는 기록을 다른 소유자가 갱신하면 쓰지 않고 False — 호출자는 이것을 무시하지
        않는다 (#662). 소유자 · 임대는 처음 기록 (또는 소유자 없는 기록을 넘겨받는 첫 갱신) 에서만
        정해지고 그 뒤로는 ``claim`` · ``renew`` 가 바꾼다.
        """
        ...

    def create(self, record: RunRecord, *, inherited: Sequence[InheritedSpace] = ()) -> bool:
        """새 run 의 기록을 만든다 — 같은 id 의 기록이 없을 때만 (insert-if-absent).

        확인과 쓰기가 한 연산이라 프로세스 사이에도 원자적이다: 같은 id 로 동시에 만들면 하나만
        True (#711). 새 제출은 ``get`` + ``upsert`` 가 아니라 이것으로 확인 + 기록한다.
        ``inherited`` (fork 의 상속 행, #365) 는 기록을 만들었을 때만 같은 연산으로 남는다.
        """
        ...

    def inherited(self, run_id: str) -> tuple[InheritedSpace, ...]:
        """이 run 이 이어받은 run space — 없으면 빈 값 (#365)."""
        ...

    def inheritors(self, space_id: str) -> tuple[str, ...]:
        """이 space 를 이어받은 run id 들 — 판정의 역조회 (#365)."""
        ...

    def claim(self, run_id: str, owner: str, lease_until: float, *, now: float) -> bool:
        """소유자가 죽은 run 을 가져온다 — 원자적 조건부 갱신 (compare-and-set).

        ``RunRecord.orphaned(now)`` 일 때만 소유자와 임대를 바꾸고 True. 동시에 둘이 가져가려 해도
        하나만 이긴다: 이긴 쪽의 임대가 진 쪽의 조건을 거짓으로 만든다.
        """
        ...

    def reopen(self, run_id: str, owner: str, lease_until: float, *, now: float) -> bool:
        """mission run 을 ``running`` 으로 가져온다 — 재개의 시작, 원자적 조건부 갱신 (#723).

        끝난 run 이거나 진행 중이어도 임대가 ``now`` 에 만료됐으면 (소유자가 죽었다, 임대 없는 옛
        기록 포함) 상태를 ``running`` 으로, 소유자와 임대를 ``owner`` 로 바꾸고 True. 앞선 구동의
        drain 요청은 지운다. 조건과 쓰기가
        한 연산이라 같은 run 을 동시에 재개해도 하나만 이긴다. service 기록은 건드리지 않는다 —
        소유자가 죽은 service 는 ``claim``, 정지한 service 는 새 id 로 잇는다.
        """
        ...

    def renew(self, run_id: str, owner: str, lease_until: float) -> bool:
        """임대를 미룬다 — ``owner`` 가 아직 소유자일 때만. False 면 임대를 잃었다."""
        ...

    def park(self, run_id: str, owner: str, gate: Gate) -> str | None:
        """run 을 사람의 결정 대기로 둔다 — 원자적 조건부 갱신 (#1000).

        ``owner`` 가 소유자이고 run 이 진행 중 (running · draining) 일 때만 ``waiting_human`` 으로
        바꾸고 임대를 놓으며 (만료 0) 게이트를 남긴다. 아니면 아무것도 바꾸지 않고 None.
        게이트 id 는 run 안에서 한 번만 쓴다 — 결정 이력에 같은 id 가 있으면 None 이다 (앞선 대기를
        겨냥한 늦은 결정이 다음 대기를 결정하지 못하게). 다음 조각의 호출자가 대기마다
        새 id 를 만든다.

        기록에 drain 요청이 있으면 같은 연산 안에서 그 게이트를 ``drained`` 로 닫고 ``stopped`` 로
        끝낸다 (#1003) — 대기 중 drain 과 같은 결과다. 요청은 플래그를 쓴 **뒤에** 상태를 읽으므로
        (``RunService.drain``) 어느 순서로 겹쳐도 대기에 갇히지 않는다.

        Returns:
            바뀐 상태 (``waiting_human`` 또는 ``stopped``) — 바꾸지 못했으면 None.
        """
        ...

    def decide(
        self,
        run_id: str,
        gate_id: str,
        decision: GateDecision,
        *,
        owner: str,
        lease_until: float,
    ) -> bool:
        """기다리는 게이트에 결정을 내린다 — run 갱신과 이력 한 줄이 한 연산이다 (#1000).

        run 이 ``waiting_human`` 이고 기다리는 게이트가 ``gate_id`` 일 때만. approve · edit 이면
        ``running`` 으로 ``owner`` · ``lease_until`` 을 쥐고, 그 밖의 결정은 ``stopped``
        (임대 0) 다.
        같은 게이트의 결정이 동시에 와도 하나만 True 이고 이력도 그 한 줄만 남는다.
        """
        ...

    def decisions(self, run_id: str) -> tuple[DecisionEntry, ...]:
        """이 run 의 게이트 결정 이력 — 결정 순서대로."""
        ...

    def release(self, run_id: str, owner: str, lease_until: float) -> None:
        """임대를 놓는다 (만료 0) — ``owner`` 가 아직 소유자이고 만료가 ``lease_until`` 일 때만.

        만료까지 맞춰 보는 것은 같은 프로세스 안의 겹친 시도를 가르기 위해서다 — 소유자가
        같아도 임대를 다시 가져간 나중 시도는 더 늦은 만료를 썼으므로, 앞선 시도의 정리가
        그것을 놓지 못한다. 곧바로 다시 가져갈 수 있다."""
        ...

    def record_failure(
        self,
        run_id: str,
        owner: str,
        lease_until: float,
        *,
        code: str,
        category: str,
        retryable: bool,
    ) -> bool:
        """run 을 끝낸 실패의 코드를 남긴다 (#1079) — ``owner`` 가 아직 소유자이고 만료가 같을 때만.

        재개 (``reopen`` · ``claim``) 가 지운다 — 남은 코드는 마지막 끝의 것이다.
        """
        ...

    def get(self, run_id: str) -> RunRecord | None:
        """run 기록 — 없으면 None."""
        ...

    def list(self, *, mode: str | None = None) -> Sequence[RunRecord]:
        """기록된 run 목록 — mode 로 좁힐 수 있다."""
        ...

    def waiting(self) -> Sequence[RunRecord]:
        """사람의 결정을 기다리는 (``waiting_human``) run 만 — 게이트 만료 훑기가 쓴다 (#1004)."""
        ...

    def request_drain(self, run_id: str) -> bool:
        """drain 요청을 남긴다 — 미지의 run 이면 False."""
        ...

    def liveness(self) -> tuple[int, int]:
        """기록 수와 상태 전이 수의 합 — run 의 시작 · 상태 전이마다 오른다.

        iteration 진행 (상태 불변) 으로는 오르지 않는다.

        권한 레지스트리가 이 값의 변화로 판정 캐시를 버린다 (#608). 저장소를 쓰는 프로세스가
        여럿이라 (CLI 구동 run) 쓰는 자리가 아니라 읽는 자리에서 알아챈다.
        """
        ...


@dataclass
class InMemoryRunStore:
    """A run store for a single process.

    한 프로세스 안에서만 쓰는 저장소 — 테스트와 dev 용입니다.
    """

    _records: dict[str, RunRecord] = field(default_factory=dict, init=False)
    _inherited: dict[str, tuple[InheritedSpace, ...]] = field(default_factory=dict, init=False)
    _decisions: dict[str, tuple[DecisionEntry, ...]] = field(default_factory=dict, init=False)
    _lock: threading.RLock = field(default_factory=threading.RLock, init=False, repr=False)
    """세 표를 지킨다 — 생성은 인스턴스마다. `RunService` 가 worker 스레드에서 부르므로 (#996)
    확인과 쓰기가 한 연산이려면 잠가야 한다. 재진입은 `park` → `decide` · `create` → `upsert` ·
    `release` → `renew` 때문이다."""

    def upsert(self, record: RunRecord) -> bool:
        """기록을 남긴다 — drain 요청은 보존한다."""
        with self._lock:
            existing = self._records.get(record.run_id)
            if existing is not None and (
                existing.owner not in ("", record.owner)
                or existing.mode != record.mode
                # 결정 대기에서 나가는 길은 decide 뿐이다
                or existing.status == WAITING_HUMAN
            ):
                return False
            owner, lease_until = record.owner, record.lease_until
            if existing is not None and existing.owner:
                owner, lease_until = existing.owner, existing.lease_until
            # 구동 프로세스의 갱신이 다른 프로세스의 drain 요청을 지우면
            # 그 요청은 영원히 전달되지 않는다
            drain = record.drain or (existing.drain if existing else False)
            overrides = record.model_overrides or (existing.model_overrides if existing else {})
            snapshot = existing if existing is not None else record
            transitions = (
                0 if existing is None else existing.transitions + (existing.status != record.status)
            )
            self._records[record.run_id] = RunRecord(
                **{
                    **record.__dict__,
                    "drain": drain,
                    "model_overrides": overrides,
                    "memory_spaces": snapshot.memory_spaces,
                    "agents": snapshot.agents,
                    "forked_from": snapshot.forked_from,
                    "graph_version": snapshot.graph_version,
                    "submitted_by": snapshot.submitted_by,
                    "session_id": snapshot.session_id,
                    # 게이트는 park · decide 만 바꾼다
                    "gate": snapshot.gate,
                    # 실패 코드는 record_failure · reopen · claim 만 바꾼다 (#1079)
                    "error_code": snapshot.error_code,
                    "error_category": snapshot.error_category,
                    "error_retryable": snapshot.error_retryable,
                    "transitions": transitions,
                    # 소유자 없는 기록만 처음 온 소유자가 넘겨받는다 — 그 뒤는 claim · reopen 만
                    "owner": owner,
                    "lease_until": lease_until,
                    "epoch": existing.epoch if existing is not None else record.epoch,
                    "nonce": (existing.nonce if existing is not None else "") or record.nonce,
                    "deployment_id": (existing.deployment_id if existing is not None else "")
                    or record.deployment_id,
                    "updated_at": _now(),
                }
            )
            return True

    def create(self, record: RunRecord, *, inherited: Sequence[InheritedSpace] = ()) -> bool:
        """없을 때만 기록을 만든다."""
        with self._lock:
            if record.run_id in self._records:
                return False
            if inherited:
                self._inherited[record.run_id] = tuple(inherited)
            return self.upsert(record)

    def inherited(self, run_id: str) -> tuple[InheritedSpace, ...]:
        """이 run 이 이어받은 run space."""
        with self._lock:
            return self._inherited.get(run_id, ())

    def inheritors(self, space_id: str) -> tuple[str, ...]:
        """이 space 를 이어받은 run id 들."""
        with self._lock:
            return tuple(
                run
                for run, rows in self._inherited.items()
                if any(r.space_id == space_id for r in rows)
            )

    def claim(self, run_id: str, owner: str, lease_until: float, *, now: float) -> bool:
        """소유자가 죽은 run 을 가져온다 — 잠금 안이라 검사와 쓰기 사이에 끼어들 수 없다."""
        with self._lock:
            existing = self._records.get(run_id)
            if existing is None or not existing.orphaned(now):
                return False
            self._records[run_id] = RunRecord(
                **{
                    **existing.__dict__,
                    **_NO_FAILURE,
                    "owner": owner,
                    "lease_until": lease_until,
                }
            )
            return True

    def reopen(self, run_id: str, owner: str, lease_until: float, *, now: float) -> bool:
        """mission 을 가져온다 — 잠금 안이라 검사와 쓰기 사이에 끼어들 수 없다."""
        with self._lock:
            existing = self._records.get(run_id)
            if existing is None or existing.mode != "mission" or existing.status == WAITING_HUMAN:
                return False
            if existing.live and existing.lease_until > now:
                return False
            self._records[run_id] = RunRecord(
                **{
                    **existing.__dict__,
                    "status": "running",
                    # 앞선 drain 요청은 끝난 (또는 죽은) 구동의 것이다 — 이어받으면 재개가 곧바로
                    # 멈춘다
                    "drain": False,
                    "transitions": existing.transitions + (existing.status != "running"),
                    # 끝난 run 을 다시 열 때만 — 죽은 소유자의 run 은 같은 task_id 로 잇는다 (#743)
                    "epoch": existing.epoch + (not existing.live),
                    **_NO_FAILURE,
                    "owner": owner,
                    "lease_until": lease_until,
                    "updated_at": _now(),
                }
            )
            return True

    def renew(self, run_id: str, owner: str, lease_until: float) -> bool:
        """임대를 미룬다 — 소유자일 때만."""
        with self._lock:
            existing = self._records.get(run_id)
            # 결정 대기는 임대를 쥐지 않는다 — 옛 소유자의 갱신이 임대를 되살리지 않게
            if existing is None or existing.owner != owner or existing.status == WAITING_HUMAN:
                return False
            self._records[run_id] = RunRecord(**{**existing.__dict__, "lease_until": lease_until})
            return True

    def record_failure(
        self,
        run_id: str,
        owner: str,
        lease_until: float,
        *,
        code: str,
        category: str,
        retryable: bool,
    ) -> bool:
        """실패 코드를 남긴다 — 소유자이고 만료가 같을 때만.

        같은 소유자가 다시 연 새 시도는 만료가 달라 앞선 시도의 늦은 쓰기가 닿지 않는다.
        """
        with self._lock:
            existing = self._records.get(run_id)
            if existing is None or existing.owner != owner or existing.lease_until != lease_until:
                return False
            self._records[run_id] = RunRecord(
                **{
                    **existing.__dict__,
                    "error_code": code,
                    "error_category": category,
                    "error_retryable": retryable,
                }
            )
            return True

    def release(self, run_id: str, owner: str, lease_until: float) -> None:
        """임대를 놓는다 — 소유자이고 만료가 같을 때만."""
        with self._lock:
            existing = self._records.get(run_id)
            if existing is not None and existing.lease_until == lease_until:
                self.renew(run_id, owner, 0.0)

    def park(self, run_id: str, owner: str, gate: Gate) -> str | None:
        """결정 대기로 둔다 — 잠금 안이라 검사와 쓰기 사이에 끼어들 수 없다.

        게이트 id 는 run 안에서 한 번만 쓴다 — 다음 조각의 호출자가 대기마다 새 id 를 만든다.
        """
        with self._lock:
            existing = self._records.get(run_id)
            if existing is None or existing.owner != owner or not existing.live:
                return None
            if any(e.gate.gate_id == gate.gate_id for e in self._decisions.get(run_id, ())):
                return None
            self._records[run_id] = RunRecord(
                **{
                    **existing.__dict__,
                    "status": WAITING_HUMAN,
                    "lease_until": 0.0,
                    "gate": gate,
                    "transitions": existing.transitions + 1,
                    "updated_at": _now(),
                }
            )
            if existing.drain:
                self.decide(run_id, gate.gate_id, drained_at(gate), owner=owner, lease_until=0.0)
                return "stopped"
            return WAITING_HUMAN

    def decide(
        self,
        run_id: str,
        gate_id: str,
        decision: GateDecision,
        *,
        owner: str,
        lease_until: float,
    ) -> bool:
        """결정을 내린다 — 잠금 안이라 검사와 쓰기 사이에 끼어들 수 없다."""
        with self._lock:
            existing = self._records.get(run_id)
            if (
                existing is None
                or existing.status != WAITING_HUMAN
                or existing.gate is None
                or existing.gate.gate_id != gate_id
            ):
                return False
            resumed = decision.resumes
            step = 1 if decision.skipped else 0
            self._records[run_id] = RunRecord(
                **{
                    **existing.__dict__,
                    "status": "running" if resumed else "stopped",
                    # 건너뛴 회차의 다음 회차 · 같은 입력의 다음 시도 — 결정과 한 연산이다
                    "iteration": existing.iteration + step,
                    "origin_attempt": existing.origin_attempt + step,
                    "skip_streak": existing.skip_streak + step,
                    # 거절 쪽도 소유자를 바꾼다 — 옛 소유자의 갱신이 끝난 run 을 되살리지 않게
                    "owner": owner,
                    "lease_until": lease_until if resumed else 0.0,
                    "gate": None,
                    "transitions": existing.transitions + 1,
                    "updated_at": _now(),
                }
            )
            entry = DecisionEntry(run_id=run_id, gate=existing.gate, decision=decision)
            self._decisions[run_id] = (*self._decisions.get(run_id, ()), entry)
            return True

    def decisions(self, run_id: str) -> tuple[DecisionEntry, ...]:
        """결정 이력."""
        with self._lock:
            return self._decisions.get(run_id, ())

    def get(self, run_id: str) -> RunRecord | None:
        """기록 조회."""
        with self._lock:
            return self._records.get(run_id)

    def list(self, *, mode: str | None = None) -> Sequence[RunRecord]:
        """기록 목록."""
        with self._lock:
            found = list(self._records.values())
            return [record for record in found if mode is None or record.mode == mode]

    def waiting(self) -> Sequence[RunRecord]:
        """결정 대기 중인 기록."""
        with self._lock:
            return [record for record in self._records.values() if record.status == WAITING_HUMAN]

    def request_drain(self, run_id: str) -> bool:
        """drain 요청 플래그를 세운다."""
        with self._lock:
            existing = self._records.get(run_id)
            if existing is None:
                return False
            self._records[run_id] = RunRecord(
                **{**existing.__dict__, "drain": True, "updated_at": _now()}
            )
            return True

    def liveness(self) -> tuple[int, int]:
        """기록 수와 상태 전이 수의 합."""
        with self._lock:
            return len(self._records), sum(r.transitions for r in self._records.values())


@dataclass
class SqliteRunStore:
    """A run store other processes can read.

    같은 파일을 여는 프로세스끼리 run 을 공유합니다 — #102 의 cross-process
    조작이 성립하는 지점입니다.
    """

    path: str | Path = ":memory:"
    read_only: bool = False
    """True 면 sqlite 를 ``mode=ro`` 로 연다 — 파일을 만들지도 스키마를 쓰지도 않는다 (#665)."""
    _conn: sqlite3.Connection = field(init=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False)
    _has_inherited: bool = field(default=False, init=False)
    _has_decisions: bool = field(default=False, init=False)

    def __post_init__(self) -> None:
        try:
            # Control Plane 은 별도 스레드에서 서빙된다 — 기본값(스레드 고정)이면
            # 서버 스레드의 첫 질의가 ProgrammingError 로 죽는다. 쓰기는 아래
            # 락으로 직렬화한다
            if self.read_only:
                self._conn = sqlite3.connect(
                    f"{Path(self.path).resolve().as_uri()}?mode=ro",
                    uri=True,
                    isolation_level=None,
                    check_same_thread=False,
                )
                self._conn.row_factory = sqlite3.Row
                # 옛 DB 에는 상속 · 결정 표가 없다 — 읽기 전용은 만들지 못하므로 빈 값으로 읽는다
                self._has_inherited = self._has_table("inherited_spaces")
                self._has_decisions = self._has_table("run_decisions")
                return
            self._conn = sqlite3.connect(
                str(self.path), isolation_level=None, check_same_thread=False
            )
            self._conn.row_factory = sqlite3.Row
            self._conn.execute(_SCHEMA)
            _migrate(self._conn)
            self._conn.execute(_INHERITED_SCHEMA)
            self._conn.execute(_INHERITED_INDEX)
            self._conn.execute(_DECISIONS_SCHEMA)
            _migrate(self._conn, "run_decisions", _ADDED_DECISION_COLUMNS)
            self._conn.execute(_DECISIONS_INDEX)
            self._has_inherited = self._has_decisions = True
        except sqlite3.Error as err:
            # 반쯤 초기화된 연결을 남기지 않는다
            conn = getattr(self, "_conn", None)
            if conn is not None:
                with contextlib.suppress(sqlite3.Error):
                    conn.close()
            raise _storage_error("run store could not be opened", err, path=str(self.path)) from err

    def _has_table(self, name: str) -> bool:
        return (
            self._conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
            ).fetchone()
            is not None
        )

    def upsert(self, record: RunRecord) -> bool:
        """기록을 남긴다 — 기존 drain 요청은 보존한다."""
        try:
            with self._lock:
                cursor = self._conn.execute(
                    """
                INSERT INTO runs (run_id, graph, mode, status, iteration,
                                  failure_streak, drain, updated_at, model_overrides,
                                  memory_spaces, agents, transitions, owner, lease_until,
                                  epoch, origin_iteration, origin_attempt, nonce,
                                  deployment_id, forked_from, pending_gate, pending,
                                  graph_version, submitted_by, session_id, skip_streak)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0,
                        ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(run_id) DO UPDATE SET
                    -- 오른쪽은 갱신 전 행을 읽는다 — status 가 바뀐 갱신만 센다
                    transitions = runs.transitions + (runs.status <> excluded.status),
                    status = excluded.status,
                    iteration = excluded.iteration,
                    failure_streak = excluded.failure_streak,
                    skip_streak = excluded.skip_streak,
                    -- epoch 는 갱신하지 않는다 — reopen 만 올린다 (#743)
                    origin_iteration = excluded.origin_iteration,
                    origin_attempt = excluded.origin_attempt,
                    -- nonce 는 처음 정해진 뒤 바뀌지 않는다 — 옛 기록 (빈 값) 만 채운다
                    nonce = CASE WHEN runs.nonce = '' THEN excluded.nonce ELSE runs.nonce END,
                    -- 배포도 nonce 와 같다 — 핸들만 아는 갱신 (빈 값) 이 지우지 않는다 (#476)
                    deployment_id = CASE WHEN runs.deployment_id = ''
                        THEN excluded.deployment_id ELSE runs.deployment_id END,
                    -- 구동 프로세스의 갱신이 다른 프로세스의 drain 요청을
                    -- 덮어쓰면 그 요청은 영원히 전달되지 않는다
                    drain = MAX(runs.drain, excluded.drain),
                    -- 핸들만 아는 갱신(슬롯 · iteration)이 제출 때 복사한 override 를 지우면
                    -- resume 이 다른 모델로 이어진다
                    model_overrides = CASE WHEN excluded.model_overrides = '{}'
                        THEN runs.model_overrides ELSE excluded.model_overrides END,
                    -- memory_spaces · agents · forked_from · graph_version · submitted_by ·
                    -- session_id 는 갱신하지 않는다 —
                    -- 시작 스냅샷이다.
                    -- pending_gate · pending 도 갱신하지 않는다 — park · decide 만 바꾼다 (#1000).
                    -- owner · lease_until 은 소유자 없는 기록만 넘겨받는다 (그 뒤는 claim · renew)
                    owner = CASE WHEN runs.owner = ''
                        THEN excluded.owner ELSE runs.owner END,
                    lease_until = CASE WHEN runs.owner = ''
                        THEN excluded.lease_until ELSE runs.lease_until END,
                    updated_at = excluded.updated_at
                -- 임대를 잃은 옛 소유자의 갱신이 새 소유자의 기록을 덮지 않는다 (#662)
                -- mode 가 다른 갱신은 다른 run 이다 — 같은 id 를 먼저 쓴 mission 을 덮지 않는다
                WHERE (runs.owner = '' OR runs.owner = excluded.owner)
                    AND runs.mode = excluded.mode
                    -- 결정 대기에서 나가는 길은 decide 뿐이다 (#1000)
                    AND runs.status <> ?
                """,
                    (*_row(record), WAITING_HUMAN),
                )
        except sqlite3.Error as err:
            raise _storage_error(
                "run record could not be stored", err, run_id=record.run_id
            ) from err
        return cursor.rowcount > 0

    def create(self, record: RunRecord, *, inherited: Sequence[InheritedSpace] = ()) -> bool:
        """없을 때만 기록을 만든다 — 한 트랜잭션이라 같은 파일을 여는 프로세스 사이에도 원자적.

        상속 행은 기록과 같은 트랜잭션이다 — 행 없는 fork 기록이 다른 프로세스에 보이지 않게.
        """
        try:
            with self._lock:
                self._conn.execute("BEGIN IMMEDIATE")
                try:
                    cursor = self._conn.execute(
                        """
                    INSERT INTO runs (run_id, graph, mode, status, iteration,
                                      failure_streak, drain, updated_at, model_overrides,
                                      memory_spaces, agents, transitions, owner, lease_until,
                                      epoch, origin_iteration, origin_attempt, nonce,
                                      deployment_id, forked_from, pending_gate, pending,
                                  graph_version, submitted_by, session_id, skip_streak)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0,
                            ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(run_id) DO NOTHING
                    """,
                        _row(record),
                    )
                    created = cursor.rowcount > 0
                    if created:
                        self._conn.executemany(
                            "INSERT INTO inherited_spaces VALUES (?, ?, ?, ?, ?)",
                            [
                                (r.run_id, r.alias, r.origin_run, r.origin_alias, r.space_id)
                                for r in inherited
                            ],
                        )
                    self._conn.execute("COMMIT")
                except BaseException:
                    with contextlib.suppress(sqlite3.Error):
                        self._conn.execute("ROLLBACK")
                    raise
        except sqlite3.Error as err:
            raise _storage_error(
                "run record could not be created", err, run_id=record.run_id
            ) from err
        return created

    def inherited(self, run_id: str) -> tuple[InheritedSpace, ...]:
        """이 run 이 이어받은 run space — 표 없는 옛 DB (읽기 전용) 는 빈 값."""
        rows = self._inherited_rows("run_id = ?", run_id)
        try:
            return tuple(
                InheritedSpace(
                    run_id=_expect(row["run_id"], str),
                    alias=_expect(row["alias"], str),
                    origin_run=_expect(row["origin_run"], str),
                    origin_alias=_expect(row["origin_alias"], str),
                    space_id=_expect(row["space_id"], str),
                )
                for row in rows
            )
        except ValueError as err:
            raise _storage_error(
                "inherited run spaces could not be decoded", run_id=run_id
            ) from err

    def inheritors(self, space_id: str) -> tuple[str, ...]:
        """이 space 를 이어받은 run id 들."""
        rows = self._inherited_rows("space_id = ?", space_id)
        try:
            return tuple(_expect(row["run_id"], str) for row in rows)
        except ValueError as err:
            raise _storage_error("inherited run spaces could not be decoded") from err

    def _inherited_rows(self, where: str, value: str) -> list[sqlite3.Row]:
        if not self._has_inherited:
            return []
        try:
            with self._lock:
                return self._conn.execute(
                    f"SELECT * FROM inherited_spaces WHERE {where} ORDER BY alias",  # noqa: S608 — 상수
                    (value,),
                ).fetchall()
        except sqlite3.Error as err:
            raise _storage_error("inherited run spaces could not be read", err) from err

    def claim(self, run_id: str, owner: str, lease_until: float, *, now: float) -> bool:
        """소유자가 죽은 run 을 가져온다 — 조건과 쓰기가 한 UPDATE 라 프로세스 사이에도 원자적."""
        try:
            with self._lock:
                cursor = self._conn.execute(
                    """
                UPDATE runs SET owner = ?, lease_until = ?, updated_at = ?,
                                error_code = '', error_category = '', error_retryable = 0
                WHERE run_id = ? AND status = 'running' AND lease_until <= ?
                """,
                    (owner, lease_until, _now(), run_id, now),
                )
        except sqlite3.Error as err:
            raise _storage_error("run could not be claimed", err, run_id=run_id) from err
        return cursor.rowcount > 0

    def reopen(self, run_id: str, owner: str, lease_until: float, *, now: float) -> bool:
        """mission 을 가져온다 — 조건과 쓰기가 한 UPDATE 라 프로세스 사이에도 원자적."""
        live = sorted(LIVE_STATUSES)
        marks = ", ".join("?" for _ in live)
        try:
            with self._lock:
                cursor = self._conn.execute(
                    f"""
                UPDATE runs SET transitions = transitions + (status <> 'running'),
                                -- 오른쪽은 갱신 전 행 — 끝난 run 을 다시 열 때만 오른다 (#743)
                                epoch = epoch + (status NOT IN ({marks})),
                                status = 'running', drain = 0,
                                error_code = '', error_category = '', error_retryable = 0,
                                owner = ?, lease_until = ?, updated_at = ?
                WHERE run_id = ? AND mode = 'mission' AND status <> ?
                    AND (status NOT IN ({marks}) OR lease_until <= ?)
                """,  # noqa: S608 — 자리표시자 개수만 만든다, 값은 바인딩
                    (*live, owner, lease_until, _now(), run_id, WAITING_HUMAN, *live, now),
                )
        except sqlite3.Error as err:
            raise _storage_error("run could not be reopened", err, run_id=run_id) from err
        return cursor.rowcount > 0

    def renew(self, run_id: str, owner: str, lease_until: float) -> bool:
        """임대를 미룬다 — 소유자일 때만. 갱신 순서 (``updated_at``) 는 건드리지 않는다."""
        try:
            with self._lock:
                cursor = self._conn.execute(
                    # 결정 대기는 임대를 쥐지 않는다 — 옛 소유자의 갱신이 임대를 되살리지 않게
                    "UPDATE runs SET lease_until = ?"
                    " WHERE run_id = ? AND owner = ? AND status <> ?",
                    (lease_until, run_id, owner, WAITING_HUMAN),
                )
        except sqlite3.Error as err:
            raise _storage_error("run lease could not be renewed", err, run_id=run_id) from err
        return cursor.rowcount > 0

    def record_failure(
        self,
        run_id: str,
        owner: str,
        lease_until: float,
        *,
        code: str,
        category: str,
        retryable: bool,
    ) -> bool:
        """실패 코드를 남긴다 — 소유자이고 만료가 같을 때만 (한 UPDATE 라 원자적)."""
        try:
            with self._lock:
                cursor = self._conn.execute(
                    "UPDATE runs SET error_code = ?, error_category = ?, error_retryable = ?"
                    " WHERE run_id = ? AND owner = ? AND lease_until = ?",
                    (code, category, int(retryable), run_id, owner, lease_until),
                )
        except sqlite3.Error as err:
            raise _storage_error("run failure could not be recorded", err, run_id=run_id) from err
        return cursor.rowcount > 0

    def release(self, run_id: str, owner: str, lease_until: float) -> None:
        """임대를 놓는다 — 소유자이고 만료가 같을 때만."""
        try:
            with self._lock:
                self._conn.execute(
                    "UPDATE runs SET lease_until = 0"
                    " WHERE run_id = ? AND owner = ? AND lease_until = ?",
                    (run_id, owner, lease_until),
                )
        except sqlite3.Error as err:
            raise _storage_error("run lease could not be released", err, run_id=run_id) from err

    def park(self, run_id: str, owner: str, gate: Gate) -> str | None:
        """결정 대기로 둔다 — 대기와 (drain 요청이 있으면) 그 닫기가 한 트랜잭션이라 프로세스
        사이에도 원자적.

        게이트 id 는 run 안에서 한 번만 쓴다 — 다음 조각의 호출자가 대기마다 새 id 를 만든다.
        """
        live = sorted(LIVE_STATUSES)
        marks = ", ".join("?" for _ in live)
        try:
            with self._lock:
                self._conn.execute("BEGIN IMMEDIATE")
                try:
                    status = self._park_locked(run_id, owner, gate, live, marks)
                    self._conn.execute("COMMIT")
                except BaseException:
                    with contextlib.suppress(sqlite3.Error):
                        self._conn.execute("ROLLBACK")
                    raise
        except sqlite3.Error as err:
            raise _storage_error("run could not be parked", err, run_id=run_id) from err
        except (ValueError, TypeError, RecursionError) as err:
            raise _storage_error("run gate could not be decoded", run_id=run_id) from err
        return status

    def _park_locked(
        self, run_id: str, owner: str, gate: Gate, live: list[str], marks: str
    ) -> str | None:
        """`park` 의 본문 — 열린 트랜잭션 안에서 부른다."""
        cursor = self._conn.execute(
            f"""
            UPDATE runs SET status = ?, lease_until = 0, pending_gate = ?, pending = ?,
                            transitions = transitions + 1, updated_at = ?
            WHERE run_id = ? AND owner = ? AND status IN ({marks})
                AND NOT EXISTS (
                    SELECT 1 FROM run_decisions WHERE run_id = ? AND gate_id = ?
                )
            """,  # noqa: S608 — 자리표시자 개수만 만든다, 값은 바인딩
            (
                WAITING_HUMAN,
                gate.gate_id,
                _stored_pending(gate),
                _now(),
                run_id,
                owner,
                *live,
                run_id,
                gate.gate_id,
            ),
        )
        if cursor.rowcount == 0:
            return None
        row = self._conn.execute("SELECT drain FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        if not row["drain"]:
            return WAITING_HUMAN
        self._decide_locked(run_id, gate.gate_id, drained_at(gate), owner=owner, lease_until=0.0)
        return "stopped"

    def decide(
        self,
        run_id: str,
        gate_id: str,
        decision: GateDecision,
        *,
        owner: str,
        lease_until: float,
    ) -> bool:
        """결정을 내린다 — run 갱신과 이력 삽입이 한 트랜잭션이라 프로세스 사이에도 하나만
        이긴다."""
        try:
            with self._lock:
                self._conn.execute("BEGIN IMMEDIATE")
                try:
                    decided = self._decide_locked(
                        run_id, gate_id, decision, owner=owner, lease_until=lease_until
                    )
                    self._conn.execute("COMMIT")
                except BaseException:
                    with contextlib.suppress(sqlite3.Error):
                        self._conn.execute("ROLLBACK")
                    raise
        except sqlite3.Error as err:
            raise _storage_error("run gate could not be decided", err, run_id=run_id) from err
        except (ValueError, TypeError, RecursionError) as err:
            raise _storage_error("run gate could not be decoded", run_id=run_id) from err
        return decided

    def _decide_locked(
        self,
        run_id: str,
        gate_id: str,
        decision: GateDecision,
        *,
        owner: str,
        lease_until: float,
    ) -> bool:
        """`decide` 의 본문 — 열린 트랜잭션 안에서 부른다 (`park` 의 drain 닫기도 쓴다)."""
        resumed = decision.resumes
        # 건너뛰기는 기록을 다음 회차 · 같은 입력의 다음 시도로 옮긴다 — 결정과 한 트랜잭션이라
        # 구동이 뜨기 전에 끊겨도 재개가 건너뛴 회차를 다시 묻지 않는다 (#998)
        step = 1 if decision.skipped else 0
        row = self._conn.execute(
            "SELECT pending_gate, pending FROM runs WHERE run_id = ?", (run_id,)
        ).fetchone()
        cursor = self._conn.execute(
            """
            UPDATE runs SET status = ?, owner = ?, lease_until = ?,
                            pending_gate = '', pending = '{}',
                            iteration = iteration + ?, origin_attempt = origin_attempt + ?,
                            skip_streak = skip_streak + ?,
                            transitions = transitions + 1, updated_at = ?
            WHERE run_id = ? AND status = ? AND pending_gate = ?
            """,
            (
                "running" if resumed else "stopped",
                # 거절 쪽도 소유자를 바꾼다 — 옛 소유자의 갱신이 끝난 run 을 못 살리게
                owner,
                lease_until if resumed else 0.0,
                step,
                step,
                step,
                _now(),
                run_id,
                WAITING_HUMAN,
                gate_id,
            ),
        )
        if cursor.rowcount == 0:
            return False
        gate = _gate(row["pending_gate"], row["pending"])
        self._conn.execute(
            """
            INSERT INTO run_decisions (run_id, gate_id, node_id, gate, iteration,
                                       requested_at, verdict, decided_by, reason,
                                       patched_fields, decided_at, skipped)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                run_id,
                gate.gate_id,
                gate.node_id,
                gate.kind,
                gate.iteration,
                gate.requested_at,
                decision.verdict,
                decision.decided_by,
                decision.reason,
                json.dumps(list(decision.patched_fields)),
                decision.decided_at,
                int(decision.skipped),
            ),
        )
        return True

    def decisions(self, run_id: str) -> tuple[DecisionEntry, ...]:
        """결정 이력 — 표 없는 옛 DB (읽기 전용) 는 빈 값."""
        if not self._has_decisions:
            return ()
        try:
            with self._lock:
                rows = self._conn.execute(
                    "SELECT * FROM run_decisions WHERE run_id = ? ORDER BY seq",
                    (run_id,),
                ).fetchall()
            return tuple(_decision(row) for row in rows)
        except sqlite3.Error as err:
            raise _storage_error("run decisions could not be read", err, run_id=run_id) from err
        except (ValueError, TypeError, RecursionError) as err:
            raise _storage_error("run decisions could not be decoded", run_id=run_id) from err

    def get(self, run_id: str) -> RunRecord | None:
        """기록 조회 — 다른 프로세스가 쓴 것도 보인다."""
        try:
            with self._lock:
                row = self._conn.execute(
                    "SELECT * FROM runs WHERE run_id = ?", (run_id,)
                ).fetchone()
            return _record(row) if row is not None else None
        except sqlite3.Error as err:
            raise _storage_error("run record could not be read", err, run_id=run_id) from err
        except (ValueError, TypeError, RecursionError) as err:
            # 손상된 행(깨진 JSON · 틀린 모양)도 저장소 읽기 실패다
            raise _storage_error("run record could not be decoded", run_id=run_id) from err

    def list(self, *, mode: str | None = None) -> Sequence[RunRecord]:
        """기록 목록 — 최근 갱신 순."""
        try:
            with self._lock:
                if mode is None:
                    rows = self._conn.execute(
                        "SELECT * FROM runs ORDER BY updated_at DESC"
                    ).fetchall()
                else:
                    rows = self._conn.execute(
                        "SELECT * FROM runs WHERE mode = ? ORDER BY updated_at DESC", (mode,)
                    ).fetchall()
            return [_record(row) for row in rows]
        except sqlite3.Error as err:
            raise _storage_error("run records could not be listed", err) from err
        except (ValueError, TypeError, RecursionError) as err:
            raise _storage_error("run records could not be decoded") from err

    def waiting(self) -> Sequence[RunRecord]:
        """결정 대기 중인 기록 — status 로 SQL 에서 거른다."""
        try:
            with self._lock:
                rows = self._conn.execute(
                    "SELECT * FROM runs WHERE status = ?", (WAITING_HUMAN,)
                ).fetchall()
            return [_record(row) for row in rows]
        except sqlite3.Error as err:
            raise _storage_error("waiting run records could not be listed", err) from err
        except (ValueError, TypeError, RecursionError) as err:
            raise _storage_error("waiting run records could not be decoded") from err

    def request_drain(self, run_id: str) -> bool:
        """drain 요청을 남긴다 — 구동 프로세스가 iteration 경계에서 읽는다."""
        try:
            with self._lock:
                cursor = self._conn.execute(
                    "UPDATE runs SET drain = 1, updated_at = ? WHERE run_id = ?",
                    (_now(), run_id),
                )
        except sqlite3.Error as err:
            raise _storage_error("drain request could not be recorded", err, run_id=run_id) from err
        return cursor.rowcount > 0

    def liveness(self) -> tuple[int, int]:
        """기록 수와 상태 전이 수의 합 — 다른 프로세스가 쓴 전이도 보인다."""
        try:
            with self._lock:
                count, transitions = self._conn.execute(
                    "SELECT COUNT(*), COALESCE(SUM(transitions), 0) FROM runs"
                ).fetchone()
        except sqlite3.Error as err:
            raise _storage_error("run liveness could not be read", err) from err
        return int(count), int(transitions)

    def close(self) -> None:
        """연결을 닫는다."""
        try:
            self._conn.close()
        except sqlite3.Error as err:
            raise _storage_error("run store could not be closed", err) from err


def _row(record: RunRecord) -> tuple[Any, ...]:
    """INSERT 의 값 — ``upsert`` 와 ``create`` 가 같은 열 순서를 쓴다."""
    return (
        record.run_id,
        record.graph,
        record.mode,
        record.status,
        record.iteration,
        record.failure_streak,
        int(record.drain),
        _now(),
        json.dumps(record.model_overrides),
        json.dumps(dict(record.memory_spaces)),
        json.dumps(list(record.agents)),
        record.owner,
        record.lease_until,
        record.epoch,
        record.origin_iteration,
        record.origin_attempt,
        record.nonce,
        record.deployment_id,
        json.dumps(dict(record.forked_from)),
        record.gate.gate_id if record.gate is not None else "",
        _stored_pending(record.gate) if record.gate is not None else "{}",
        record.graph_version,
        record.submitted_by,
        record.session_id,
        record.skip_streak,
    )


def _expect(value: Any, kind: type | tuple[type, ...]) -> Any:
    """저장된 값의 타입을 확인한다 — 틀리면 값을 싣지 않고 ValueError (STOR_003 으로 바뀐다)."""
    kinds = kind if isinstance(kind, tuple) else (kind,)
    # bool 은 int 의 하위 타입이다 — 숫자 자리에 받지 않는다
    if not isinstance(value, kinds) or isinstance(value, bool):
        raise ValueError("run row has a malformed column")
    return value


def _record(row: sqlite3.Row) -> RunRecord:
    """저장 행을 기록으로 — 마이그레이션 전 DB (읽기 전용) 의 없는 컬럼은 기본값으로 읽는다.

    저장소 파일은 손으로 고쳐지거나 깨질 수 있다 — 모든 열의 모양을 확인해 틀린 값이 먼 곳에서
    터지지 않게 한다 (ValueError · TypeError → STOR_003).
    """
    present = set(row.keys())

    def column(name: str) -> Any:
        return row[name] if name in present else _ADDED_COLUMNS[name][1]

    overrides = _expect(json.loads(_expect(column("model_overrides"), str)), dict)
    for node, override in overrides.items():
        _expect(node, str)
        _expect(override, dict)
    spaces = _expect(json.loads(_expect(column("memory_spaces"), str)), dict)
    for alias, ref in spaces.items():
        _expect(alias, str)
        _expect(ref, str)
    agents = _expect(json.loads(_expect(column("agents"), str)), list)
    for name in agents:
        _expect(name, str)
    forked_from = _expect(json.loads(_expect(column("forked_from"), str)), dict)
    for key, value in forked_from.items():
        _expect(key, str)
        _expect(value, str)
    gate_id = _expect(column("pending_gate"), str)
    return RunRecord(
        run_id=_expect(row["run_id"], str),
        graph=_expect(row["graph"], str),
        mode=_expect(row["mode"], str),
        status=_expect(row["status"], str),
        iteration=_expect(row["iteration"], int),
        failure_streak=_expect(row["failure_streak"], int),
        drain=bool(_expect(row["drain"], int)),
        updated_at=_expect(row["updated_at"], str),
        model_overrides=overrides,
        memory_spaces=spaces,
        agents=tuple(agents),
        transitions=_expect(column("transitions"), int),
        owner=_expect(column("owner"), str),
        lease_until=_expect(column("lease_until"), (int, float)),
        epoch=_expect(column("epoch"), int),
        origin_iteration=_expect(column("origin_iteration"), int),
        origin_attempt=_expect(column("origin_attempt"), int),
        nonce=_expect(column("nonce"), str),
        deployment_id=_expect(column("deployment_id"), str),
        forked_from=forked_from,
        graph_version=_expect(column("graph_version"), str),
        gate=_gate(gate_id, column("pending")) if gate_id else None,
        error_code=_expect(column("error_code"), str),
        error_category=_expect(column("error_category"), str),
        error_retryable=bool(_expect(column("error_retryable"), int)),
        submitted_by=_expect(column("submitted_by"), str),
        session_id=_expect(column("session_id"), str),
        skip_streak=_expect(column("skip_streak"), int),
    )


_PENDING_KEYS = frozenset({"node_id", "kind", "iteration", "requested_at", "deadline", "summary"})


def _stored_pending(gate: Gate) -> str:
    """``pending`` 컬럼 — API 의 ``pending()`` 모양에 건너뛰기 표시를 더한다 (#998)."""
    return json.dumps({**gate.pending(), "skips": gate.skips})


def _gate(gate_id: str, pending: Any) -> Gate:
    """``pending`` 컬럼을 게이트로 — 모양이 틀리면 ValueError (STOR_003 으로 바뀐다)."""
    data = _expect(json.loads(_expect(pending, str)), dict)
    # skips 가 없는 행은 #998 전에 park 한 게이트다 — 건너뛰지 않는다
    if set(data) - {"skips"} != _PENDING_KEYS:
        raise ValueError("run row has a malformed column")
    summary = _expect(data["summary"], dict)
    for name, tokens in summary.items():
        _expect(name, str)
        _expect(tokens, int)
    deadline = data["deadline"]
    return Gate(
        gate_id=gate_id,
        node_id=_expect(data["node_id"], str),
        kind=_expect(data["kind"], str),
        iteration=_expect(data["iteration"], int),
        requested_at=_expect(data["requested_at"], (int, float)),
        deadline=None if deadline is None else _expect(deadline, (int, float)),
        summary=summary,
        skips=_flag(data.get("skips", False)),
    )


def _flag(value: Any) -> bool:
    """저장된 불리언 — `_expect` 는 숫자 자리의 bool 을 막느라 bool 을 받지 않는다."""
    if not isinstance(value, bool):
        raise ValueError("run row has a malformed column")
    return value


def _decision(row: sqlite3.Row) -> DecisionEntry:
    """이력 행을 항목으로 — 모양이 틀리면 ValueError."""
    patched = _expect(json.loads(_expect(row["patched_fields"], str)), list)
    # 읽기 전용 저장소는 마이그레이션하지 않는다 — 옛 표는 기본값으로 읽는다 (`_record` 와 같다)
    present = set(row.keys())
    skipped = row["skipped"] if "skipped" in present else _ADDED_DECISION_COLUMNS["skipped"][1]
    return DecisionEntry(
        run_id=_expect(row["run_id"], str),
        gate=Gate(
            gate_id=_expect(row["gate_id"], str),
            node_id=_expect(row["node_id"], str),
            kind=_expect(row["gate"], str),
            iteration=_expect(row["iteration"], int),
            requested_at=_expect(row["requested_at"], (int, float)),
        ),
        decision=GateDecision(
            verdict=_expect(row["verdict"], str),
            decided_by=_expect(row["decided_by"], str),
            decided_at=_expect(row["decided_at"], (int, float)),
            reason=_expect(row["reason"], str),
            patched_fields=tuple(_expect(name, str) for name in patched),
            skipped=bool(_expect(skipped, int)),
        ),
    )


def _migrate(
    conn: sqlite3.Connection,
    table: str = "runs",
    added: dict[str, tuple[str, Any]] = _ADDED_COLUMNS,
) -> None:
    """있는 DB 에 빠진 컬럼을 더한다 — `CREATE TABLE IF NOT EXISTS` 는 그러지 않는다 (#254)."""
    for name, (declaration, _default) in added.items():
        if name in _columns(conn, table):
            continue
        try:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {declaration}")  # noqa: S608 — 상수
        except sqlite3.OperationalError:
            # 같은 옛 DB 를 연 다른 프로세스가 먼저 더했으면 성공이다 — 아니면 진짜 실패
            if name not in _columns(conn, table):
                raise


def _columns(conn: sqlite3.Connection, table: str = "runs") -> set[str]:
    return {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}  # noqa: S608 — 상수


def _now() -> str:
    """갱신 시각 — 정렬과 관측에 쓴다."""
    return datetime.now(UTC).isoformat()


__all__ = [
    "LIVE_STATUSES",
    "UNFINISHED_STATUSES",
    "WAITING_HUMAN",
    "DecisionEntry",
    "Gate",
    "GateDecision",
    "InMemoryRunStore",
    "InheritedSpace",
    "RunRecord",
    "RunStore",
    "SqliteRunStore",
    "participation",
]
