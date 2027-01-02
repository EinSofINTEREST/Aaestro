"""The access registry — identities, rules, ceilings, and decisions.

01 Access Control 의 판정 지점. 판정 순서:

1. 운영자의 **회수**가 해당하면 거부 — 선언도 부여도 이기지 못한다
2. **선언**(기본 권한)이 허용하면 허용
3. 권한 에이전트의 유효한 **부여**가 해당하면 허용
4. 그 밖에는 거부

넓히는 것은 권한 에이전트만, 그리고 **확장 상한** 안에서만 한다. 상한은 여기서 결정적으로
강제한다 — 확장 요청은 신뢰할 수 없는 입력이다 (03/09).
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import secrets
import time
import uuid
from collections import deque
from collections.abc import Awaitable, Callable, Hashable, Mapping
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

import structlog

from aaestro.access.baselines import (
    A2ABaseline,
    MemoryBaseline,
    declared_egress_target,
    legacy_egress_target,
)
from aaestro.access.model import (
    ASKABLE_KINDS,
    DECLARATION,
    OPERATOR,
    REMEMBER_ALWAYS,
    SYSTEM_REMEMBERED,
    AskStatus,
    Decision,
    Effect,
    Mode,
    Outcome,
    PendingAsk,
    ResourceKind,
    Rule,
    ask_summary,
    mode_problem,
)
from aaestro.access.store import Identity, Ticket, VerifiedTicket
from aaestro.core.agent import CONTROL_OVERHEAD_S, DEFAULT_TASK_TIMEOUT_S
from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode, raise_detached
from aaestro.core.manifest import RESERVED_GLOBAL_GROUP, AccessCeiling

if TYPE_CHECKING:
    from pathlib import Path

    from aaestro.access.store import AccessStore
    from aaestro.catalog import Catalog
    from aaestro.core.agent import DeliveryBudget
    from aaestro.observability.metrics import Metrics

log = structlog.get_logger(__name__)

UNKNOWN_RESOURCE = "unknown"
"""본문을 읽기 전에 거절해 자원 종류를 알 수 없는 부여 거절의 ``resource`` 라벨 (#462).

호출자가 고른 값을 라벨로 쓰지 않는다 — 깨진 본문에는 종류가 없고, 있어도 신뢰하지 않는다."""

UNKNOWN_TARGET = "unknown"
"""같은 거절의 ``target`` 로그 필드 — 대상도 본문에 있다 (05 의 access 필수 필드)."""

DEFAULT_ASK_TIMEOUT_S = 300.0
"""보류 (#1072) 의 마감 기본값 — 설정 ``access.ask_timeout_s`` 가 덮는다."""

DEFAULT_ASK_REMEMBER_S = 600.0
"""승인 기억 (``remember: task``, #1074) 이 승인 뒤 유효한 시간 기본값 —
설정 ``access.ask_remember_s`` 가 덮는다."""

PENDING_POLL_S = 1.0
"""보류 대기가 저장소를 다시 읽는 간격 — 다른 프로세스의 결정은 이벤트가 깨우지 않는다."""

DEFAULT_OUTCOME_SOURCE = "default"
"""어느 규칙에도 해당하지 않아 거부된 판정의 출처."""


@runtime_checkable
class Baseline(Protocol):
    """What declarations allow for one resource kind.

    선언된 기본 권한. 종류마다 선언이 사는 곳이 다르다 — 메모리는 매니페스트·그룹, A2A 는 그래프의
    ``connections`` — 그래서 종류별로 꽂는다.
    """

    def allows(
        self, agent: str, target: str, mode: Mode | None, identity: Identity | None = None
    ) -> bool:
        """``identity`` 는 요청을 보낸 **그 신원** — 배포마다 다른 선언을 고를 때만 쓴다.

        배포마다 달라지는 선언은 그래프 쪽뿐이다 (A2A ``connections``, run space). egress ·
        model · decision · mcp_tool · 영구 memory 선언은 이름당 하나인 매니페스트 (· 그룹 선언)
        에서 나오므로 그 baseline 은 ``identity`` 를 보지 않는다 (#757).
        """
        ...


@runtime_checkable
class RunLiveness(Protocol):
    """Where run starts and ends show up — ``orchestrator.runstore`` 의 저장소가 이 모양이다."""

    def liveness(self) -> Hashable:
        """run 의 시작 · 종료마다 바뀌는 값 — 바뀌면 run space 판정 캐시를 버린다 (#608)."""
        ...


@dataclass(frozen=True)
class RunView:
    """What the registry says about one identity in one run — ``run_participation`` 의 답."""

    agent: str
    node: bool
    spaces: dict[str, str]
    """run 스냅샷의 run scope 별칭 → memoryset ref — 노드가 아니면 비어 있다."""
    version: int
    valid_until: float | None = None
    """이 답을 쓸 수 있는 마지막 시각 (epoch 초) — 표에 기댄 답 (``caller_in_run``) 만 채운다."""
    inherited: tuple[tuple[str, str], ...] = ()
    """fork 가 이어받은 run space — ``(원본 run, 별칭)`` (#365).

    노드가 아니면 비어 있다."""


DECLARATIONS_POLL_S = 2.0
RECENT_DENIALS = 50
"""에이전트마다 기억하는 최근 거부 수 — 화면이 원인을 보는 데 충분하고 메모리가 늘지 않는다."""


@dataclass(frozen=True)
class Denial:
    """One refused decision, as the operator sees it."""

    kind: ResourceKind
    target: str
    mode: Mode | None
    decided_by: str
    at: float


TICKET_TTL_S = 300.0
"""A2A 호출 표의 수명 — 호출자는 만료 전까지 같은 피호출자에게 재사용한다."""

VERIFIED_TICKET_KEEP_S = DEFAULT_TASK_TIMEOUT_S + CONTROL_OVERHEAD_S
"""표 확인 기록이 표의 만료 **뒤에** 남는 시간 (#372) — 응답 전달이 이 기록으로 호출자를 정한다.

표는 만료 직전까지 재사용되고 (강제 지점이 판정을 표의 만료까지 캐시한다), 받은 A2A 태스크의 마감은
피호출자의 기본 상한 (``DEFAULT_TASK_TIMEOUT_S`` — 본문의 마감은 줄이기만 한다) 을 넘지 않는다.
여유는 Control API 왕복 몫 (``CONTROL_OVERHEAD_S``) 이다."""

INVALID_TICKET = "invalid-ticket"
"""표가 없거나, 만료됐거나, 다른 피호출자의 것이거나, 발급받은 신원이 폐기된 판정의 출처."""


def declaration_fingerprint(catalog: Catalog) -> tuple[tuple[str, int, int, int], ...]:
    """선언 판정과 상한이 읽는 파일의 (경로, inode, 크기, mtime) — 원자적 교체는 inode 가 바뀐다.

    그래프를 포함하는 이유: A2A 연결(``connections``)의 회수도 보안 조작이라 다른 선언과 같은
    즉시성(변경 알림)을 가져야 한다 — 빠지면 피호출자 캐시는 재확인 주기로만 갱신된다.
    """
    paths = sorted(
        [
            *catalog.roots.agents.glob("*/manifest.yaml"),
            *catalog.roots.groups.glob("*.yaml"),
            *catalog.roots.graphs.glob("*.yaml"),
        ]
    )
    found = []
    for path in paths:
        with contextlib.suppress(FileNotFoundError):
            stat = path.stat()
            found.append((str(path), stat.st_ino, stat.st_size, stat.st_mtime_ns))
    return tuple(found)


def credential_hash(credential: str) -> str:
    """저장하고 대조하는 것은 해시다 — 저장 파일이 새도 사칭할 수 없다."""
    return hashlib.sha256(credential.encode()).hexdigest()


def _refused(message: str, **details: Any) -> AaestroError:
    return AaestroError(
        category=ErrorCategory.FORBIDDEN,
        code=ErrorCode.ACC_003,
        message=message,
        details=details,
    )


def _check_mode(kind: ResourceKind, mode: Mode | None, *, memory_needs_mode: bool) -> None:
    problem = mode_problem(kind, mode, memory_needs_mode=memory_needs_mode)
    if problem is not None:
        raise AaestroError(
            category=ErrorCategory.VALIDATION,
            code=ErrorCode.VAL_002,
            message=problem,
            details={"resource": kind.value, "mode": mode.value if mode else None},
        )


def _unknown_identity() -> AaestroError:
    return AaestroError(
        category=ErrorCategory.FORBIDDEN,
        code=ErrorCode.ACC_001,
        message="not a recognised agent credential",
    )


@dataclass
class AccessRegistry:
    """Decides who may do what, and records every change.

    Attributes:
        store: 신원과 기록 — 재시작을 넘는다.
        catalog: 확장 상한(그룹·global 선언)과 에이전트 소속의 출처.
        stewards: 권한 에이전트로 지정된 에이전트 이름 — **운영자 설정**이다. 에이전트가 스스로
            자신을 지정할 방법은 없다.
        baselines: 종류별 선언 기본 권한. 없는 종류는 선언이 아무것도 허용하지 않는다.
        clock: epoch 초 — 테스트는 주입한다 (06).
    """

    store: AccessStore
    catalog: Catalog
    stewards: frozenset[str] = frozenset()
    baselines: Mapping[ResourceKind, Baseline] = field(default_factory=dict)
    clock: Callable[[], float] = time.time
    metrics: Metrics | None = None
    declarations_poll_s: float = DECLARATIONS_POLL_S
    """선언 파일 변경을 몇 초마다 보는가 — 변경 알림 긴 폴링도 이 간격으로 깨어 확인한다."""
    runs: RunLiveness | None = None
    """run 의 시작 · 종료 — 선언 파일과 같은 간격으로 보고, 바뀌면 버전을 올린다 (#608).
    run space 판정 (``MemoryBaseline.runs``) 은 run 상태에 달렸는데 run 은 선언 파일을 바꾸지
    않는다."""
    delivery_root: Path | None = None
    """A2A 응답 원문 (``response_budget`` 의 ``reference``) 을 둘 루트 —
    ``orchestrator.state_artifact_root`` (#372). 레지스트리는 쓰지 않고 deliver 라우트에 건넨다."""
    ask_timeout_s: float = DEFAULT_ASK_TIMEOUT_S
    """보류의 마감 — 만든 시각 + 이 값 (#1072, 설정 ``access.ask_timeout_s``)."""
    ask_remember_s: float = DEFAULT_ASK_REMEMBER_S
    """승인 기억의 유효 시간 — 운영자가 결정한 시각 + 이 값 (#1074, ``access.ask_remember_s``)."""
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
    """보류 대기의 폴링 대기 — 테스트는 실제로 자지 않게 주입한다."""
    user_owned: Callable[[str], bool] | None = None
    """에이전트가 일반 사용자 소유인가 (#1108) — 계정 저장소의 소유자 표. 사용자 에이전트의 global
    memory space 는 선언 (``writers``) · 부여와 무관하게 거부한다. 없으면 모두 운영자 것이다."""
    _runs_seen: Hashable = field(default=None, init=False, repr=False)
    _asks_changed: asyncio.Event | None = field(default=None, init=False, repr=False)
    _changed: asyncio.Event | None = field(default=None, init=False, repr=False)
    _declarations: tuple[tuple[str, int, int, int], ...] | None = field(
        default=None, init=False, repr=False
    )
    _declarations_seen_at: float = field(default=float("-inf"), init=False, repr=False)
    _denials: dict[str, deque[Denial]] = field(default_factory=dict, init=False, repr=False)
    """에이전트별 최근 거부 — 운영자 화면용. 프로세스 메모리에만 두고 재시작하면 비운다."""
    _user_agents: set[str] = field(default_factory=set, init=False, repr=False)
    """사용자 소유로 확인된 에이전트 — 소유자 행은 처음 기록뿐이라 바뀌지 않는다. 운영자 (행
    없음) 는 나중에 사용자가 같은 이름으로 만들 수 있어 캐시하지 않는다."""

    # --- 신원 ---------------------------------------------------------------

    def issue_identity(self, agent: str, deployment_id: str, *, graph: str = "") -> str:
        """Mint a credential for one agent in one deployment and return it once.

        값은 여기서 한 번만 돌려준다 — 레지스트리는 해시만 저장한다. ``graph`` 는 A2A 선언 판정이
        이 에이전트의 ``connections`` 를 찾는 곳이다.
        """
        credential = secrets.token_urlsafe(32)
        self.store.put_identity(
            Identity(
                credential_hash=credential_hash(credential),
                agent=agent,
                deployment_id=deployment_id,
                issued_at=self.clock(),
                graph=graph,
            )
        )
        log.info("agent identity issued", agent=agent, deployment_id=deployment_id)
        return credential

    def revoke_deployment(self, deployment_id: str) -> int:
        """배포를 해체하면 그 신원은 더 이상 아무 강제 지점도 통과하지 못한다."""
        revoked = self.store.revoke_identities(deployment_id, self.clock())
        if revoked:
            self._wake_waiters()
            log.info("agent identities revoked", deployment_id=deployment_id, count=revoked)
        return revoked

    def identify(self, credential: str) -> str:
        """The agent behind a credential.

        Raises:
            AaestroError: FORBIDDEN/``ACC_001`` if the credential is unknown or revoked.
        """
        return self.identity_of(credential).agent

    def identity_of(self, credential: str) -> Identity:
        """The live identity record behind a credential — agent, deployment, graph.

        Raises:
            AaestroError: FORBIDDEN/``ACC_001`` if the credential is unknown or revoked.
        """
        found = self.store.identity(credential_hash(credential)) if credential else None
        if found is None or found.revoked_at is not None:
            raise _unknown_identity()
        return found

    # --- 판정 ---------------------------------------------------------------

    def decide(
        self,
        agent: str,
        kind: ResourceKind,
        target: str,
        mode: Mode | None = None,
        *,
        identity: Identity | None = None,
    ) -> Decision:
        """Decide one request — revocation, then declaration or grant, then ask.

        ``identity`` 가 있으면 그래프 쪽 선언 (A2A ``connections``, run space) 이 그 신원의 배포
        그래프를 본다 — 같은 이름이 다른 그래프로 배포된 신원의 연결 · run 을 빌려 쓰지 않는다.
        egress · model · decision · mcp_tool · 영구 memory 선언은 이름당 하나인 매니페스트
        (· 그룹 선언) 에서 나와 배포와 무관하다 (#757). 이것은 한 이름에 살아 있는 배포가 하나이고
        배포 중인 매니페스트를 고치지 못한다는 것 (``RT_010``, authoring ``in_use``) 에 기댄다 —
        다만 ``RT_010`` 의 점유 검사는 한 control plane 프로세스 안에서만 원자적이다: 같은 배포
        저장소를 쓰는 프로세스 둘이 동시에 배포하면 둘 다 통과한다. 같은 이름을 여러 배포로 띄우게
        되면 선언을 배포에 묶어야 한다.

        Raises:
            AaestroError: VALIDATION/``VAL_002`` if the mode does not fit the kind.
        """
        _check_mode(kind, mode, memory_needs_mode=True)
        self._sync_declarations()
        now = self.clock()
        active = [
            r
            for r in self.store.rules(agent)
            if r.active(now)
            # 승인을 기다리는 부여는 판정에 쓰이지 않는다 — 허용도, 캐시 만료도 아니다 (#1183)
            and r.effect is not Effect.PENDING
            and (r.covers(kind, target, mode) or _legacy_revocation(r, kind, target))
        ]
        version = self.store.version()
        valid_until = min((r.expires_at for r in active if r.expires_at is not None), default=None)

        def answer(outcome: Outcome, decided_by: str) -> Decision:
            self._count_decision(kind, outcome)
            if outcome is Outcome.DENY:
                recent = self._denials.setdefault(agent, deque(maxlen=RECENT_DENIALS))
                recent.appendleft(Denial(kind, target, mode, decided_by, now))
            return Decision(agent, kind, target, mode, outcome, decided_by, version, valid_until)

        denial = next((r for r in active if r.effect is Effect.DENY), None)
        if denial is not None:
            return answer(Outcome.DENY, denial.decided_by)
        if kind is ResourceKind.MEMORY and self._global_closed(agent, target):
            return answer(Outcome.DENY, DEFAULT_OUTCOME_SOURCE)
        baseline = self.baselines.get(kind)
        if baseline is not None and baseline.allows(agent, target, mode, identity):
            allowed_by = DECLARATION
        else:
            grant = next((r for r in active if r.effect is Effect.ALLOW), None)
            if grant is None:
                return answer(Outcome.DENY, DEFAULT_OUTCOME_SOURCE)
            allowed_by = grant.decided_by
        # 물어보기는 허용된 것만 좁힌다 — 허용이 없는 대상은 위에서 이미 거부다 (#1071)
        ask = next((r for r in active if r.effect is Effect.ASK), None)
        if ask is not None:
            return answer(Outcome.ASK, ask.decided_by)
        return answer(Outcome.ALLOW, allowed_by)

    def _global_closed(self, agent: str, target: str) -> bool:
        """사용자 에이전트의 global space 인가 — 무조건 닫는다 (#1108)."""
        return target.startswith("global:") and self._user_agent(agent)

    def _user_agent(self, agent: str) -> bool:
        """일반 사용자가 소유한 에이전트인가 — 사용자 소유만 캐시한다 (운영자로 바뀌지 않는다)."""
        if self.user_owned is None:
            return False
        if agent not in self._user_agents and self.user_owned(agent):
            self._user_agents.add(agent)
        return agent in self._user_agents

    def run_participation(self, credential: str, run_id: str) -> RunView:
        """Whether this identity is a node of a run, and that run's run-scope spaces (#609).

        Memory Service 가 run space 후보를 조립하는 근거다 — run 시작 시점의 스냅샷 (#608) 그대로.
        후보일 뿐 권한이 아니다: space 마다의 판정은 여전히 ``decide`` 가 한다 (회수 포함).
        참여자가 아니면 (모르는 run · ``direct-`` run · 노드 아님 · 다른 그래프의 신원) 빈 답이다.

        Raises:
            AaestroError: FORBIDDEN/``ACC_001`` if the credential is unknown or revoked.
        """
        identity = self.identity_of(credential)
        self._sync_declarations()
        version = self.store.version()
        baseline = self.baselines.get(ResourceKind.MEMORY)
        record = (
            baseline.participation(identity.agent, run_id, identity)
            if isinstance(baseline, MemoryBaseline)
            else None
        )
        if record is None:
            return RunView(identity.agent, node=False, spaces={}, version=version)
        runs = baseline.runs if isinstance(baseline, MemoryBaseline) else None
        inherited = tuple(
            (row.origin_run, row.origin_alias)
            for row in (runs.inherited(run_id) if runs is not None else ())
        )
        return RunView(
            identity.agent,
            node=True,
            spaces=dict(record.memory_spaces),
            version=version,
            inherited=inherited,
        )

    # --- A2A 호출 표 ------------------------------------------------------------

    def issue_ticket(self, caller_credential: str, callee: str) -> tuple[str, float]:
        """Mint a ticket the caller presents to one callee.

        표는 **신원 증명**일 뿐 허가가 아니다 — 허가는 피호출자가 표를 들고 물을 때 판정한다.
        그래서 연결이 회수돼도 표 발급은 되고, 피호출자가 거부한다.

        Raises:
            AaestroError: FORBIDDEN/``ACC_001`` unknown caller, NOT_FOUND/``NF_001`` unknown callee.
        """
        caller = self.identify(caller_credential)
        self.catalog.agent(callee)
        ticket = secrets.token_urlsafe(32)
        now = self.clock()
        self.store.put_ticket(
            Ticket(
                ticket_hash=credential_hash(ticket),
                caller_hash=credential_hash(caller_credential),
                caller=caller,
                callee=callee,
                issued_at=now,
                expires_at=now + TICKET_TTL_S,
            )
        )
        return ticket, now + TICKET_TTL_S

    def verify_ticket(self, callee_credential: str, ticket: str) -> Decision:
        """Decide an inbound A2A call for the callee holding ``callee_credential``.

        표가 이 피호출자의 것이 아니면 거부한다 — 표를 받은 피호출자가 그것을 들고 다른 에이전트를
        호출자 행세로 부르지 못하게 한다.

        Raises:
            AaestroError: FORBIDDEN/``ACC_001`` if the callee credential is unknown.
        """
        callee, held = self._valid_ticket(callee_credential, ticket)
        if held is None:
            self._count_decision(ResourceKind.A2A, Outcome.DENY)
            return Decision(
                agent="",
                kind=ResourceKind.A2A,
                target=callee,
                mode=None,
                outcome=Outcome.DENY,
                decided_by=INVALID_TICKET,
                version=self.store.version(),
            )
        found, caller_identity = held
        # 판정은 표를 발급받은 **그 신원**의 배포 선언으로 한다
        decision = self.decide(found.caller, ResourceKind.A2A, callee, identity=caller_identity)
        until = found.expires_at
        if decision.valid_until is not None:
            until = min(until, decision.valid_until)
        if decision.allowed:
            # 응답 전달이 쓸 호출자 — 피호출자의 주장이 아니라 이 확인이 정한다 (#372)
            now = self.clock()
            self.store.put_verified(
                VerifiedTicket(
                    callee_hash=credential_hash(callee_credential),
                    ticket_hash=found.ticket_hash,
                    caller_hash=found.caller_hash,
                    expires_at=found.expires_at + VERIFIED_TICKET_KEEP_S,
                ),
                now,
            )
        return replace(decision, valid_until=until)

    def caller_in_run(self, callee_credential: str, ticket: str, run_id: str) -> RunView:
        """Whether the caller behind a ticket is a node of ``run_id`` (#765).

        피호출자가 위임 태스크의 run 으로 run space 를 써도 되는지 — run id 는 호출자가 보낸 값이라
        **표를 발급받은 그 신원** 이 그 run 의 노드일 때만 참이다. 표 검사는 ``verify_ticket`` 과
        같다 (이 피호출자의 표 · 만료 전 · 회수되지 않은 신원). 실패도 거절이 아니라
        ``node=False`` 다 — 강제 지점이 캐시할 수 있어야 한다. ``spaces`` 는 싣지 않는다
        (피호출자 쪽 Memory Service 가 피호출자 신원으로 다시 조립한다).

        Raises:
            AaestroError: FORBIDDEN/``ACC_001`` if the callee credential is unknown.
        """
        _, held = self._valid_ticket(callee_credential, ticket)
        self._sync_declarations()
        version = self.store.version()
        if held is None:
            return RunView("", node=False, spaces={}, version=version)
        found, caller_identity = held
        baseline = self.baselines.get(ResourceKind.MEMORY)
        record = (
            baseline.participation(found.caller, run_id, caller_identity)
            if isinstance(baseline, MemoryBaseline)
            else None
        )
        # 답은 표에 기댄다 — 캐시가 표보다 오래 살지 못하게 표의 만료를 싣는다
        return RunView(
            found.caller,
            node=record is not None,
            spaces={},
            version=version,
            valid_until=found.expires_at,
        )

    def response_budget(
        self, callee_credential: str, ticket_hash: str
    ) -> tuple[Identity, Identity, DeliveryBudget | None]:
        """The callee's and the caller's identities and the budget of the call's connection (#372).

        호출자는 이 피호출자가 확인한 표의 기록 (``verify_ticket``) 이 정한다 — 피호출자는 표의
        해시만 내민다. 예산은 그 호출을 허가한 연결 — **호출자 신원의 배포 그래프** 의
        ``caller → callee`` — 에서 고른다. 기록이 없거나 (다른 피호출자의 표 · 지어낸 해시 포함)
        만료됐거나, 호출자 신원이 회수됐거나, 연결이 없으면 거절한다. 단 피호출자가 권한 에이전트면
        연결이 없어도 거절하지 않고 예산 없음 (``None``) 이다.

        Raises:
            AaestroError: FORBIDDEN/``ACC_001`` if the credential is unknown, there is no live
                verification of this ticket by this callee, the caller identity is revoked or no
                such connection is declared in its graph.
        """
        identity = self.identity_of(callee_credential)
        record = self.store.verified(identity.credential_hash, ticket_hash)
        caller = (
            self.store.identity(record.caller_hash)
            if record is not None and self.clock() < record.expires_at
            else None
        )
        baseline = self.baselines.get(ResourceKind.A2A)
        found = (
            baseline.connection(caller.graph, caller.agent, identity.agent)
            if isinstance(baseline, A2ABaseline)
            and caller is not None
            and caller.revoked_at is None
            and caller.graph
            else None
        )
        if (
            caller is not None
            and caller.revoked_at is None
            and found is None
            and identity.agent in self.stewards
        ):
            # 권한 에이전트 호출은 연결이 아니라 설정이 허가한다 — 적용할 연결 예산이 없다 (#933)
            return identity, caller, None
        if caller is None or found is None:
            raise AaestroError(
                category=ErrorCategory.FORBIDDEN,
                code=ErrorCode.ACC_001,
                message="no verified call to deliver this response on",
                agent=identity.agent,
            )
        return identity, caller, found.response_budget

    def _valid_ticket(
        self, callee_credential: str, ticket: str
    ) -> tuple[str, tuple[Ticket, Identity] | None]:
        """피호출자 이름과, 쓸 수 있는 표면 (표, 호출자 신원) — 아니면 None.

        남의 표 · 다른 배포의 표 · 만료된 표 · 회수되거나 사라진 호출자 신원은 None 이다.
        """
        callee_identity = self.identity_of(callee_credential)
        callee = callee_identity.agent
        found = self.store.ticket(credential_hash(ticket)) if ticket else None
        caller_identity = self.store.identity(found.caller_hash) if found else None
        if (
            found is None
            or found.callee != callee
            # 배포 간 직접 호출은 거절한다 (#933) — 권한 에이전트만 설정이 정한 예외다
            or (
                caller_identity is not None
                and caller_identity.deployment_id != callee_identity.deployment_id
                and callee not in self.stewards
            )
            or self.clock() >= found.expires_at
            or caller_identity is None
            or caller_identity.revoked_at is not None
        ):
            return callee, None
        return callee, (found, caller_identity)

    # --- 운영자: 좁히기 --------------------------------------------------------

    def revoke(
        self,
        agent: str,
        kind: ResourceKind,
        target: str,
        *,
        reason: str,
        mode: Mode | None = None,
        expires_in_s: float | None = None,
    ) -> Rule:
        """Narrow an agent's permission — declared ones included (operator only).

        ``mode=rw`` 로 memory 를 회수하면 쓰기만 막고 읽기는 남긴다 (rw → ro 강등).

        Raises:
            AaestroError: VALIDATION/``VAL_002`` if the mode does not fit the kind, or an egress
                target does not read as ``host[:port]``.
        """
        _check_mode(kind, mode, memory_needs_mode=False)
        self.catalog.agent(agent)  # 없는 에이전트에 대한 기록은 만들지 않는다
        now = self.clock()
        rule = Rule(
            rule_id=f"rule-{uuid.uuid4().hex[:16]}",
            agent=agent,
            kind=kind,
            target=_rule_target(kind, target),
            mode=mode,
            effect=Effect.DENY,
            decided_by=OPERATOR,
            reason=reason,
            created_at=now,
            expires_at=None if expires_in_s is None else now + expires_in_s,
        )
        return self._record(rule, op="revoke")

    def ask(
        self,
        agent: str,
        kind: ResourceKind,
        target: str,
        *,
        reason: str,
        expires_in_s: float | None = None,
    ) -> Rule:
        """Require a human approval for an allowed target (operator only, #1071).

        회수의 형제다 — 같은 기록 · 같은 해제 (``lift``) · 같은 변경 알림. 허용되지 않은 대상에는
        효과가 없다 (판정은 여전히 거부).

        Raises:
            AaestroError: VALIDATION/``VAL_002`` if the kind cannot be asked, or an egress target
                does not read as ``host[:port]``.
        """
        if kind not in ASKABLE_KINDS:
            raise AaestroError(
                category=ErrorCategory.VALIDATION,
                code=ErrorCode.VAL_002,
                message="ask applies to mcp_tool and egress only",
                details={"resource": kind.value},
            )
        self.catalog.agent(agent)
        now = self.clock()
        rule = Rule(
            rule_id=f"rule-{uuid.uuid4().hex[:16]}",
            agent=agent,
            kind=kind,
            target=_rule_target(kind, target),
            effect=Effect.ASK,
            decided_by=OPERATOR,
            reason=reason,
            created_at=now,
            expires_at=None if expires_in_s is None else now + expires_in_s,
        )
        return self._record(rule, op="ask")

    def lift(self, rule_id: str) -> Rule:
        """End a rule early — restores a revocation, or cuts a grant short (operator only).

        Raises:
            AaestroError: NOT_FOUND/``NF_001`` if no such rule.
        """
        return self._lift(rule_id)[0]

    def _lift(self, rule_id: str) -> tuple[Rule, bool]:
        """``lift`` 의 본체 — 두 번째 값은 이번 호출이 ``lifted_at`` 을 썼는가."""
        found = self._rule(rule_id)
        # 닫힌 대기의 거절은 거절한다 — 승인에 졌으면 허용이 살아 있다는 것을 운영자가 알아야 한다
        if found.lifted_at is not None:
            if found.effect is Effect.PENDING:
                raise _grant_not_decidable()
            return found, False
        # 조건부로 닫는다 — 같은 대기의 승인과 겹치면 하나만 이긴다 (#1183)
        lifted = self.store.lift_rule(rule_id, self.clock())
        if lifted is None:
            if found.effect is Effect.PENDING:
                raise _grant_not_decidable()
            return self.store.rule(rule_id) or found, False
        return self._announce(lifted, op="lift"), True

    def approve(self, rule_id: str) -> Rule:
        """Turn a pending grant into an allow, re-checked against today's ceiling (operator only).

        대기를 닫고 같은 쓰기에서 허용을 남긴다. 허용의 만료는 승인 시각 + 요청한 TTL 이고 결정
        주체는 ``operator`` 다 (#1183).

        Raises:
            AaestroError: NOT_FOUND/``NF_001`` unknown rule, FORBIDDEN/``ACC_004`` not a live
                pending grant (closed, expired, or lost a race), FORBIDDEN/``ACC_003`` the
                ceiling, TTL or an operator revocation no longer allows it.
        """
        found = self._rule(rule_id)
        now = self.clock()
        if not self._pending_alive(found, now) or found.expires_at is None:
            raise _grant_not_decidable()
        ttl_s = found.expires_at - found.created_at
        # 기다리는 동안 상한이 좁아졌거나 운영자가 회수했으면 부여하지 않는다. 권한 에이전트의
        # 거절이 아니므로 refuse 로 세지 않는다 — 결정 주체는 운영자다
        try:
            self._check_grant(
                found.decided_by, found.agent, found.kind, found.target, found.mode, ttl_s
            )
        except AaestroError as err:
            if err.code == ErrorCode.NF_001:
                # 대상 에이전트가 삭제됐다 — 모르는 rule id 와 운영자 화면에서 갈라 보인다 (#1207)
                raise AaestroError(
                    category=err.category,
                    code=err.code,
                    message="agent of the pending grant no longer exists",
                    details={"missing": "agent", "rule_id": rule_id, "agent": found.agent},
                ) from err
            if err.code == ErrorCode.ACC_003:
                _log_refusal(err, found.agent, found.kind, found.target, OPERATOR)
            raise
        allowed = Rule(
            rule_id=f"rule-{uuid.uuid4().hex[:16]}",
            agent=found.agent,
            kind=found.kind,
            target=found.target,
            mode=found.mode,
            effect=Effect.ALLOW,
            decided_by=OPERATOR,
            requested_by=found.requested_by,
            reason=found.reason,
            created_at=now,
            expires_at=now + ttl_s,
        )
        # 마감은 쓰기 잠금을 쥔 뒤 다시 본다 — 판정 뒤 잠금 대기로 넘긴 승인은 커밋하지 않는다
        open_until = min(found.expires_at, found.created_at + self.ask_timeout_s)
        lifted = self.store.lift_rule(
            rule_id, now, then=allowed, open_until=open_until, clock=self.clock
        )
        if lifted is None:
            raise _grant_not_decidable()
        return self._announce(allowed, op="grant")

    def _rule(self, rule_id: str) -> Rule:
        found = self.store.rule(rule_id)
        if found is None:
            raise AaestroError(
                category=ErrorCategory.NOT_FOUND,
                code=ErrorCode.NF_001,
                message="unknown access rule",
                details={"missing": "rule", "rule_id": rule_id},
            )
        return found

    def _pending_alive(self, rule: Rule, now: float) -> bool:
        """승인을 기다리는 대기인가 — 요청 TTL 과 물어보기 상한 중 먼저 끝나는 쪽까지."""
        return (
            rule.effect is Effect.PENDING
            and rule.active(now)
            and now < rule.created_at + self.ask_timeout_s
        )

    # --- 보류: 물어보기로 붙잡힌 호출 (#1072) --------------------------------------

    def hold(
        self,
        agent: str,
        kind: ResourceKind,
        target: str,
        summary: str,
        *,
        claimed_task_id: str | None = None,
        claimed_caller: str | None = None,
    ) -> PendingAsk:
        """Record a call an enforcement point holds for an operator decision.

        강제 지점만 부른다. 마감은 레지스트리 설정이 정하고, 요약은 가리고 잘라 저장한다.
        같은 (에이전트, 종류, 대상, 주장한 호출자 · 태스크 id) 에 아직 유효한 승인 기억 (#1074) 이
        있으면 기다리지 않는 승인 기록을 새로 남겨 돌려준다 — 감사 추적이 보류마다 한 줄이게.
        호출자 · 태스크 id 는 컨테이너의 주장이라 편의이지 강제가 아니다 (같은 에이전트 · 대상의
        재호출만 열린다).

        Raises:
            AaestroError: VALIDATION/``VAL_002`` if the kind cannot be asked.
        """
        if kind not in ASKABLE_KINDS:
            raise AaestroError(
                category=ErrorCategory.VALIDATION,
                code=ErrorCode.VAL_002,
                message="ask applies to mcp_tool and egress only",
                details={"resource": kind.value},
            )
        now = self.clock()
        ask = PendingAsk(
            pending_id=uuid.uuid4().hex,
            agent=agent,
            kind=kind,
            target=target,
            summary=ask_summary(summary),
            created_at=now,
            deadline=now + self.ask_timeout_s,
            claimed_task_id=claimed_task_id,
            claimed_caller=claimed_caller,
        )
        origin = (
            self.store.remembered(
                agent, kind, target, claimed_caller, claimed_task_id, now - self.ask_remember_s
            )
            if claimed_task_id is not None
            else None
        )
        # 기억의 원 보류가 지금 묻게 만든 ask 지정 이후에 만들어졌을 때만 쓴다 (같은 시각은 유효).
        # 재지정 뒤 해제 · 만료된 ask 도 기억을 막는다 — 활성 여부를 보지 않는다.
        # 버린 기억이 최신이라 더 오래된 유효한 기억이 가려질 수 있다 — 다시 묻는 쪽이라 받아들인다
        if origin is not None and any(
            r.effect is Effect.ASK
            and r.covers(kind, target, None)
            and r.created_at > origin.created_at
            for r in self.store.rules(agent)
        ):
            origin = None
        if origin is not None:
            ask = replace(
                ask,
                deadline=now,
                status=AskStatus.APPROVED,
                decided_by=SYSTEM_REMEMBERED,
                decided_at=now,
            )
            self.store.put_pending(ask)
            log.info(
                "access ask remembered",
                agent=agent,
                resource=kind.value,
                target=target,
                pending_id=ask.pending_id,
                remembered_pending_id=origin.pending_id,
            )
            self._settled(ask)
            return ask
        self.store.put_pending(ask)
        log.info(
            "access ask pending",
            agent=agent,
            resource=kind.value,
            target=target,
            pending_id=ask.pending_id,
        )
        return ask

    def pendings(self) -> list[PendingAsk]:
        """Calls still waiting for a decision, oldest first — 마감이 지난 것은 먼저 만료시킨다.

        결말 난 기록은 싣지 않는다 — 정리 경로가 없어 함께 실으면 목록이 끝없이 커진다.
        """
        self._expire()
        return list(self.store.pendings(AskStatus.PENDING))

    def pending(self, pending_id: str) -> PendingAsk:
        """One held call — 마감이 지났으면 만료시킨 뒤 돌려준다.

        Raises:
            AaestroError: NOT_FOUND/``NF_001`` if no such call.
        """
        return self._pending_at(pending_id, self.clock())

    def _pending_at(self, pending_id: str, now: float) -> PendingAsk:
        self._expire(now)
        found = self.store.pending(pending_id)
        if found is None:
            raise AaestroError(
                category=ErrorCategory.NOT_FOUND,
                code=ErrorCode.NF_001,
                message="unknown pending ask",
            )
        return found

    def decide_pending(
        self,
        pending_id: str,
        *,
        approve: bool,
        reason: str | None = None,
        remember: str | None = None,
    ) -> PendingAsk:
        """Settle a held call (operator only) — 조건부 갱신이라 동시 결정 중 하나만 이긴다.

        ``remember`` (``task``, 승인만 — 라우트가 반려와의 조합을 거절한다) 는 같은 태스크의
        다음 보류를 ``ask_remember_s`` 동안 곧바로 승인하게 남긴다 (#1074). ``always`` (#1075) 는
        그 보류의 (종류, 대상) 에 걸린 이 에이전트의 ask 규칙을 ``lift`` 로 해제한다 — 새 권한이
        아니라 묻기만 멈춘다. 승인은 이미 기록된 뒤라 ``lift`` 가 실패하면 오류만 올라가고 승인은
        남는다 (운영자가 규칙을 직접 해제한다). 보류 뒤에 다시 지정한 ask 는 해제하지 않는다.

        Raises:
            AaestroError: NOT_FOUND/``NF_001`` if no such call, ``ACC_004`` if it is not pending
                (already decided, expired, or lost a concurrent decision).
        """
        self.pending(pending_id)
        status = AskStatus.APPROVED if approve else AskStatus.DENIED
        settled = self.store.decide_pending(
            pending_id, status, OPERATOR, reason, self.clock, remember if approve else None
        )
        if settled is None:
            raise _not_decidable()
        self._settled(settled)
        if approve and remember == REMEMBER_ALWAYS:
            now = self.clock()
            for rule in self.store.rules(settled.agent):
                if (
                    rule.effect is Effect.ASK
                    and rule.active(now)
                    and rule.covers(settled.kind, settled.target, None)
                    and rule.created_at <= settled.created_at
                ):
                    # 스냅샷 뒤 다른 쪽이 먼저 해제했으면 쓰지 않았으니 감사 줄도 남기지 않는다
                    if not self._lift(rule.rule_id)[1]:
                        continue
                    log.info(
                        "access ask lifted by approval",
                        agent=settled.agent,
                        resource=settled.kind.value,
                        target=settled.target,
                        grant_id=rule.rule_id,
                        pending_id=settled.pending_id,
                        decided_by=OPERATOR,
                    )
        return settled

    async def wait_pending(self, pending_id: str, wait_s: float) -> PendingAsk:
        """Return the held call once settled, at its deadline, or after ``wait_s`` (still pending).

        같은 프로세스의 결정은 이벤트가 깨우고, 다른 프로세스의 결정은 ``PENDING_POLL_S`` 마다
        저장소를 다시 읽어 본다. 시간은 주입된 ``clock`` · ``sleep`` 으로 잰다.

        Raises:
            AaestroError: NOT_FOUND/``NF_001`` if no such call.
        """
        until = self.clock() + wait_s
        while True:
            # 만료와 반환 판정을 같은 시각으로 — 마감과 wait_s 가 겹쳐도 pending 을 내지 않는다
            now = self.clock()
            found = self._pending_at(pending_id, now)
            if found.status is not AskStatus.PENDING or now >= until:
                return found
            if self._asks_changed is None:
                self._asks_changed = asyncio.Event()
            event = self._asks_changed
            nap = min(PENDING_POLL_S, until - now, max(found.deadline - now, 0.0))
            napping = asyncio.ensure_future(self.sleep(nap))
            woken = asyncio.ensure_future(event.wait())
            try:
                await asyncio.wait({napping, woken}, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for task in (napping, woken):
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await task

    # --- 권한 에이전트: 넓히기 ---------------------------------------------------

    def admit_grant_caller(self, credential: str) -> str:
        """Admit a grant request's caller before its body is read.

        부여 요청의 호출자를 본문을 읽기 **전에** 확인합니다. 권한 에이전트가 아니면 본문과 무관하게
        ``ACC_003`` 이고, 거절은 ``grant`` 의 거절과 같이 기록됩니다 (WARN + ``op="refuse"``) —
        깨진 본문으로 거절 기록과 ``AccessGrantRefusalsSpike`` 를 피하지 못하게. 자원 종류는 아직
        모르므로 ``resource`` · ``target`` 은 ``unknown`` 이고, 받은 값은 싣지 않습니다.

        로그 메시지는 ``grant`` 의 거절과 구분한다 (``access grant refused before body``): 여기서
        ``agent`` 는 부여 **대상** 이 아니라 **호출자** 다 (대상은 본문에 있어 아직 모른다).
        ``decided_by`` 도 호출자다 — ``grant`` 의 거절과 같은 뜻 (거절을 부른 쪽).

        Returns:
            The permission agent's name.

        Raises:
            AaestroError: FORBIDDEN/``ACC_001`` unknown credential,
                FORBIDDEN/``ACC_003`` the caller is not a permission agent.
        """
        caller = self.identify(credential)
        if caller in self.stewards:
            return caller
        err = _refused("only a permission agent may grant", caller=caller)
        self._count_grant_refusal(UNKNOWN_RESOURCE, caller)
        log.warning(
            "access grant refused before body",
            agent=caller,
            resource=UNKNOWN_RESOURCE,
            target=UNKNOWN_TARGET,
            decided_by=caller,
            error_code=str(err.code),
            reason="caller is not a permission agent",
        )
        raise err

    def grant(
        self,
        steward_credential: str,
        agent: str,
        kind: ResourceKind,
        target: str,
        *,
        ttl_s: float,
        reason: str,
        requested_by: str,
        mode: Mode | None = None,
    ) -> Rule:
        """Widen an agent's permission within its expansion ceiling.

        Raises:
            AaestroError: FORBIDDEN/``ACC_001`` unknown credential,
                FORBIDDEN/``ACC_003`` the caller is not a permission agent, grants to itself,
                exceeds the ceiling or its TTL, the permission is revoked by an operator, or the
                agent has no reference for the memory space (not its own, its group's or global),
                VALIDATION/``VAL_002`` an egress target that does not read as ``host[:port]``,
                NOT_FOUND/``NF_001`` unknown agent.
        """
        steward = self.identify(steward_credential)
        _check_mode(kind, mode, memory_needs_mode=True)
        target = _rule_target(kind, target)
        self._checked_grant(steward, agent, kind, target, mode, ttl_s)
        now = self.clock()
        # 사용자 에이전트에게 넓히는 것은 운영자가 승인한다 — 그때까지는 대기 기록이다 (#1183)
        held = self._user_agent(agent)
        rule = Rule(
            rule_id=f"rule-{uuid.uuid4().hex[:16]}",
            agent=agent,
            kind=kind,
            target=target,
            mode=mode,
            effect=Effect.PENDING if held else Effect.ALLOW,
            decided_by=steward,
            requested_by=requested_by,
            reason=reason,
            created_at=now,
            # 대기의 만료는 요청 TTL 을 담는다 — 승인 때 승인 시각 + TTL 로 다시 센다
            expires_at=now + ttl_s,
        )
        if not held:
            return self._record(rule, op="grant")
        # 같은 대기가 살아 있으면 그것 — 확인과 쓰기가 한 트랜잭션이다 (레지스트리 여럿이 함께 써도)
        stored = self.store.put_pending_rule(rule, clock=self.clock, max_age_s=self.ask_timeout_s)
        if stored.rule_id != rule.rule_id:
            return stored
        # 대기는 아직 부여가 아니라 세지 않는다 — 승인이 op=grant 로 센다
        return self._announce(rule, op="grant", count=False)

    def _checked_grant(
        self,
        steward: str,
        agent: str,
        kind: ResourceKind,
        target: str,
        mode: Mode | None,
        ttl_s: float,
    ) -> None:
        try:
            self._check_grant(steward, agent, kind, target, mode, ttl_s)
        except AaestroError as err:
            if err.code == ErrorCode.ACC_003:
                self._count_grant(kind, "refuse", steward)
                _log_refusal(err, agent, kind, target, steward)
            raise

    def _check_grant(
        self,
        steward: str,
        agent: str,
        kind: ResourceKind,
        target: str,
        mode: Mode | None,
        ttl_s: float,
    ) -> None:
        if steward not in self.stewards:
            raise _refused("only a permission agent may grant", caller=steward)
        if steward == agent:
            raise _refused("a permission agent may not grant to itself", agent=agent)
        group = self.catalog.agent(agent).metadata.group
        # 상한보다 먼저 — 상한이 이런 space 를 적어 두었어도 에이전트가 부를 참조가 없다 (#1324)
        if kind is ResourceKind.MEMORY and not _callable_space(agent, group, target):
            raise _refused(
                "memory grant must be the agent's own, its group's or a global space",
                agent=agent,
                resource=kind.value,
                target=target,
            )
        ceilings = self._ceilings_for(agent, kind, target, mode)
        if not ceilings:
            raise _refused(
                "grant exceeds the expansion ceiling",
                agent=agent,
                resource=kind.value,
                target=target,
            )
        # 여러 상한이 같은 대상을 덮으면 가장 엄한 만료가 이긴다 — 먼저 찾은 것을 쓰면 global 의
        # 넉넉한 TTL 이 그룹이 좁혀 둔 TTL 을 건너뛴다
        max_ttl_s = min(ceiling.max_ttl_s for ceiling in ceilings)
        if not 0 < ttl_s <= max_ttl_s:
            raise _refused(
                "grant lifetime exceeds the ceiling",
                agent=agent,
                ttl_s=ttl_s,
                max_ttl_s=max_ttl_s,
            )
        now = self.clock()
        if any(
            r.effect is Effect.DENY and r.active(now) and r.covers(kind, target, mode)
            for r in self.store.rules(agent)
        ):
            # 운영자가 회수한 것을 권한 에이전트가 되살리지 못한다 — 되돌리는 것은 운영자다
            raise _refused("permission is revoked by an operator", agent=agent, target=target)

    def _ceilings_for(
        self, agent: str, kind: ResourceKind, target: str, mode: Mode | None
    ) -> list[AccessCeiling]:
        """요청을 덮는 상한 **전부** — 운영자에게 보이는 ``ceilings`` 그대로에서 찾는다."""
        return [
            ceiling
            for ceiling in self.ceilings(agent).values()
            if _ceiling_covers(ceiling, kind, target, mode)
        ]

    # --- 조회와 변경 알림 --------------------------------------------------------

    def rules(self, agent: str) -> list[Rule]:
        return list(self.store.rules(agent))

    def approve_until(self, rule: Rule) -> float:
        """The last moment a pending grant can be approved — one formula for every route (#1207)."""
        deadline = rule.created_at + self.ask_timeout_s
        return deadline if rule.expires_at is None else min(rule.expires_at, deadline)

    def pending_grants(self) -> list[tuple[Rule, float]]:
        """Live pending grants across agents, oldest first, each with its approve deadline (#1207).

        승인할 수 있는 마지막 시각은 요청 TTL 끝과 물어보기 상한 중 이른 쪽이다.
        """
        rules = self.store.pending_rules()
        now = self.clock()  # 읽기가 기다린 만큼 지난 시각으로 판정한다
        return [
            (rule, self.approve_until(rule))
            for rule in rules
            if rule.expires_at is not None and self._pending_alive(rule, now)
        ]

    def declared(self, agent: str) -> dict[ResourceKind, list[tuple[str, Mode | None]]]:
        """What declarations give this agent, per kind — the baseline the operator narrows.

        강제 지점이 연결된 종류만 — 선언 판정이 없는 종류는 선언이 아무것도 주지 않는다.
        """
        self._sync_declarations()
        found = {
            kind: baseline.declared_for(agent)
            for kind, baseline in self.baselines.items()
            if hasattr(baseline, "declared_for")
        }
        # 판정이 늘 거부하는 것은 보이지 않는다 (#1108)
        if ResourceKind.MEMORY in found:
            found[ResourceKind.MEMORY] = [
                (space, mode)
                for space, mode in found[ResourceKind.MEMORY]
                if not self._global_closed(agent, space)
            ]
        return found

    def ceilings(self, agent: str) -> dict[str, AccessCeiling]:
        """확장 상한 — 소속 그룹과 global 에서, 선언한 곳의 이름으로."""
        group = self.catalog.agent(agent).metadata.group
        found: dict[str, AccessCeiling] = {}
        for name in [RESERVED_GLOBAL_GROUP] + ([group] if group else []):
            try:
                ceiling = self.catalog.group(name).spec.access.ceiling
            except AaestroError as err:
                if err.code == ErrorCode.NF_001:
                    continue
                raise
            if ceiling is not None:
                # 사용자 에이전트의 global space 는 판정이 늘 거부한다 — 부여할 수도 없다 (#1108)
                found[name] = ceiling.model_copy(
                    update={
                        "memory": tuple(
                            m for m in ceiling.memory if not self._global_closed(agent, m.space)
                        )
                    }
                )
        return found

    def recent_denials(self, agent: str) -> list[Denial]:
        """이 프로세스가 내린 최근 거부 — 새것부터. 강제 지점의 캐시 적중은 여기 오지 않는다."""
        return list(self._denials.get(agent, ()))

    def version(self) -> int:
        self._sync_declarations()
        return self.store.version()

    async def wait_for_change(self, after: int, timeout_s: float) -> int:
        """Return the registry version once it moves past ``after``, or at the timeout.

        강제 지점의 변경 알림 (01 Access Control — 캐시 + 변경 알림). 긴 폴링이라 알림을 받는 쪽이
        연결을 끊어도 레지스트리에 남는 상태가 없다.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_s
        while True:
            current = self.version()
            remaining = deadline - loop.time()
            if current > after or remaining <= 0:
                return current
            if self._changed is None:
                self._changed = asyncio.Event()
            event = self._changed
            # 기록 변경은 이벤트가 깨우지만 선언 파일 변경은 아무도 알려주지 않는다 — 짧게 끊어 본다
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(
                    event.wait(), timeout=min(remaining, max(self.declarations_poll_s, 0.05))
                )

    # --- 내부 ---------------------------------------------------------------

    def _sync_declarations(self) -> None:
        """선언 파일이 바뀌었으면 버전을 올린다 — 선언 판정을 캐시한 강제 지점이 버리게.

        처음 볼 때도 올린다: 레지스트리가 멈춘 동안 파일이 바뀌었는지 알 수 없고, 강제 지점은
        재시작 전 버전의 캐시를 들고 있을 수 있다.
        """
        now = self.clock()
        if now - self._declarations_seen_at < self.declarations_poll_s:
            return
        self._declarations_seen_at = now
        current = declaration_fingerprint(self.catalog)
        runs = self._run_liveness()
        if current == self._declarations and runs == self._runs_seen:
            return
        first = self._declarations is None
        files_changed = current != self._declarations
        self._declarations = current
        self._runs_seen = runs
        self.store.touch()
        self._wake_waiters()
        if files_changed and not first:
            log.info("access declarations changed", files=len(current))

    def _run_liveness(self) -> Hashable:
        """run 저장소가 읽히지 않으면 지난 값을 쓴다 — 놓친 전이는 다시 읽힐 때 드러난다.

        run 저장소 장애가 다른 종류 (egress · a2a) 의 판정까지 멈추게 두지 않는다.
        """
        if self.runs is None:
            return None
        try:
            return self.runs.liveness()
        except AaestroError as err:
            log.warning(
                "run liveness unreadable, keeping the last seen",
                resource=ResourceKind.MEMORY.value,
                target="run",
                error_code=str(err.code),
            )
            return self._runs_seen

    def _record(self, rule: Rule, *, op: str, count: bool = True) -> Rule:
        self.store.put_rule(rule)
        return self._announce(rule, op=op, count=count)

    def _announce(self, rule: Rule, *, op: str, count: bool = True) -> Rule:
        """기록이 저장된 뒤 — 기다리는 쪽을 깨우고 세고 남긴다."""
        self._wake_waiters()
        if count:
            self._count_grant(rule.kind, op, rule.decided_by)
        log.info(
            "access rule recorded",
            agent=rule.agent,
            resource=rule.kind.value,
            target=rule.target,
            grant_id=rule.rule_id,
            decided_by=rule.decided_by,
            op=op,
            effect=rule.effect.value,
        )
        return rule

    def _expire(self, now: float | None = None) -> None:
        for expired in self.store.expire_pendings(self.clock() if now is None else now):
            self._settled(expired)

    def _settled(self, ask: PendingAsk) -> None:
        """조건부 갱신을 이긴 쪽만 부른다 — 결말은 한 보류당 한 번이다."""
        if self.metrics is not None:
            self.metrics.counter("aaestro_access_asks_total").labels(
                resource=ask.kind.value, outcome=ask.status.value
            ).inc()
        log.info(
            "access ask decided",
            agent=ask.agent,
            resource=ask.kind.value,
            target=ask.target,
            pending_id=ask.pending_id,
            decided_by=ask.decided_by,
            outcome=ask.status.value,
        )
        if self._asks_changed is not None:
            self._asks_changed.set()
            self._asks_changed = None

    def _wake_waiters(self) -> None:
        """버전은 저장소가 기록과 함께 올렸다 — 여기서는 기다리는 쪽만 깨운다."""
        if self._changed is not None:
            # 기다리던 쪽을 모두 깨우고, 다음 대기는 새 이벤트로 — set 된 채 두면 계속 깨어난다
            self._changed.set()
            self._changed = None

    def _count_decision(self, kind: ResourceKind, outcome: Outcome) -> None:
        if self.metrics is not None:
            self.metrics.counter("aaestro_access_decisions_total").labels(
                resource=kind.value, decision=outcome.value, source="fresh"
            ).inc()

    def _count_grant(self, kind: ResourceKind, op: str, decided_by: str) -> None:
        self._count_grant_resource(kind.value, op, decided_by)

    def _count_grant_refusal(self, resource: str, decided_by: str) -> None:
        self._count_grant_resource(resource, "refuse", decided_by)

    def _count_grant_resource(self, resource: str, op: str, decided_by: str) -> None:
        if self.metrics is not None:
            self.metrics.counter("aaestro_access_grants_total").labels(
                resource=resource, op=op, decided_by=decided_by
            ).inc()


def _not_decidable() -> AaestroError:
    return AaestroError(
        category=ACC_004_CATEGORY,
        code=ErrorCode.ACC_004,
        message="pending ask is not decidable",
        retryable=False,
    )


ACC_004_CATEGORY = ErrorCategory.FORBIDDEN
"""``ACC_004`` 의 카테고리 — 접근 도메인의 비재시도 거절이라 ACC_003 과 같은 결. HTTP 409 는
``http_errors.CODE_STATUS`` 가 덮는다 (GRAPH_006 · RT_010 과 같은 방식)."""


def _log_refusal(
    err: AaestroError, agent: str, kind: ResourceKind, target: str, decided_by: str
) -> None:
    log.warning(
        "access grant refused",
        agent=agent,
        resource=kind.value,
        target=target,
        decided_by=decided_by,
        error_code=str(err.code),
        reason=err.message,
    )


def _grant_not_decidable() -> AaestroError:
    return AaestroError(
        category=ACC_004_CATEGORY,
        code=ErrorCode.ACC_004,
        message="pending grant is not decidable",
        retryable=False,
    )


def _legacy_revocation(rule: Rule, kind: ResourceKind, target: str) -> bool:
    """옛 ``egress`` 회수가 ``model`` (#399) · ``decision`` (#740) 판정에도 닿는가.

    회수만 잇고 부여는 잇지 않는다."""
    host = legacy_egress_target(kind, target)
    return (
        host is not None
        and rule.effect is Effect.DENY
        and rule.covers(ResourceKind.EGRESS, host, None)
    )


def _rule_target(kind: ResourceKind, target: str) -> str:
    """규칙의 egress 대상을 판정과 같은 이름으로 — ``host:443`` 이 ``host`` 에 걸리게 (#1071).

    Raises:
        AaestroError: VALIDATION/``VAL_002`` if the target does not read as ``host[:port]`` —
            기록하면 어떤 판정과도 맞지 않는 규칙이 된다 (#1312).
    """
    if kind is not ResourceKind.EGRESS:
        return target
    try:
        return declared_egress_target(target)
    except ValueError:
        raise_detached(  # 예외의 글에 받은 값이 들 수 있다
            AaestroError(
                category=ErrorCategory.VALIDATION,
                code=ErrorCode.VAL_002,
                message="egress target must be host or host:port",
                details={"resource": kind.value, "field": "target"},
            )
        )


def _callable_space(agent: str, group: str | None, target: str) -> bool:
    """참조로 부를 수 있는 영구 space 인가 — 자기 · 소속 그룹 · 전역 (09 Space References)."""
    owned = {f"local:{agent}", f"global:{RESERVED_GLOBAL_GROUP}"}
    if group:
        owned.add(f"group:{group}")
    return target.rpartition(":")[0] in owned


def _ceiling_covers(
    ceiling: AccessCeiling, kind: ResourceKind, target: str, mode: Mode | None
) -> bool:
    if kind is ResourceKind.MEMORY:
        return any(
            entry.space == target and (entry.mode.value == "rw" or mode is not Mode.RW)
            for entry in ceiling.memory
        )
    listed = {
        ResourceKind.EGRESS: ceiling.egress,
        ResourceKind.MCP_TOOL: ceiling.mcp_tool,
        ResourceKind.A2A: ceiling.a2a,
    }.get(kind, ())
    # model · decision 은 상한에 없다 — 운영자 키를 쓰는 provider 는 manifest 선언으로만 열린다
    # (#399, #740)
    return target in listed


__all__ = [
    "INVALID_TICKET",
    "TICKET_TTL_S",
    "AccessRegistry",
    "Baseline",
    "RunLiveness",
    "RunView",
    "credential_hash",
]
