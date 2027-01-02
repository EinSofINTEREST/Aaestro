"""Memory Service — space registration and access control.

space 접근 권한은 **선언 위치**가 정한다: manifest=local, 그래프=run,
group.yaml=group, global.yaml=global. 저장소 자격증명은 이 서비스만 보유하며
에이전트 컨테이너에 주입하지 않는다 (09 Access Enforcement).
"""

from __future__ import annotations

import re
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Final

import structlog

from aaestro.access.client import DecisionSource
from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.core.identifiers import target_is_valid
from aaestro.core.manifest import MEMORY_ALIAS_CHARS, MemoryMode
from aaestro.memory.index import index_error
from aaestro.memory.store import TombstoneOp
from aaestro.memory.telemetry import UNDECLARED_SPACE_LABEL, space_label
from aaestro.modules.memoryset import MemoryScope

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping, Sequence

    from aaestro.memory.entry import MemoryDraft, MemoryEntry
    from aaestro.memory.recall import ScoredEntry
    from aaestro.memory.store import MemoryStore
    from aaestro.modules.memoryset import MemoryKind
    from aaestro.observability.metrics import Metrics

_SPACE_REF = re.compile(
    rf"(?P<scope>local|run|group|global):(?P<owner>.*):(?P<alias>{MEMORY_ALIAS_CHARS})"
)

SPACE_REF_PROBLEM: Final = "space reference must be <scope>::<alias> or run:<run id>:<alias>"
"""참조 형식 거절의 문구 — 모델이 이것을 보고 고친다. HTTP 와 in-process 가 함께 쓴다."""

SPACES_PROBLEM: Final = (
    "spaces must be a non-empty list, omit it to search the declared and inherited spaces; "
    f"each {SPACE_REF_PROBLEM}"
)
"""검색의 ``spaces`` 가 목록이 아니거나 비었을 때 (09 Space References)."""


def parse_space_ref(ref: str) -> tuple[MemoryScope, str]:
    """Check a space reference — ``<scope>:<owner>:<alias>``, the owner left empty for one's own.

    space 를 부르는 유일한 형식이고, 검증도 이 함수 하나다 (09 Space References). 소유자는 신원이
    정하므로 비운다 — run 스코프만 이어받은 run 의 id 를 적는다 (run id 는 ``:`` 를 품을 수 있어
    별칭이 마지막 조각이다). 어느 space 에 닿는지는 ``AccessToken`` 이 정한다.

    Returns:
        The scope and the alias.

    Raises:
        AaestroError: VALIDATION/``VAL_002`` for anything else — 받은 값은 싣지 않는다.
    """
    matched = _SPACE_REF.fullmatch(ref) if target_is_valid(ref) else None
    if matched is None or (matched["owner"] and matched["scope"] != MemoryScope.RUN):
        raise AaestroError(
            category=ErrorCategory.VALIDATION,
            code=ErrorCode.VAL_002,
            message=SPACE_REF_PROBLEM,
            details={"field": "space"},
        )
    return MemoryScope(matched["scope"]), matched["alias"]


TOKEN_DECISION_SOURCE: Final = "token"  # noqa: S105 — 판정 출처의 이름이지 값이 아니다
"""판정 출처 — 레지스트리에 묻지 않고, 기동 시 발급한 토큰의 선언으로 정한 접근이다.

05 의 ``decision_source`` 어휘에 있다."""

OPERATOR_DECIDED_BY: Final = "operator"
"""운영자 조작의 결정 주체 — 05 의 ``decided_by`` 어휘. 관리 자격은 사람마다 갈리지 않는다."""

OP_DELETE: Final = "delete"
"""운영자 delete 의 감사 ``op`` — 비활성화 · 복원은 ``TombstoneOp`` 값을 그대로 쓴다."""
SUPERSEDES_STORED_ENTRY: Final = "supersedes_stored_entry"
"""운영자 delete 거절 사유 — 저장된 항목을 대체하는 항목 (09 Entry Rules 1). 중계가 옮긴다."""

OP_REINDEX: Final = "reindex"
"""운영자 space 재인덱싱의 감사 ``op`` — 메트릭은 세지 않는다 (운영자 조작은 감사 로그만)."""

log = structlog.get_logger(__name__)


def _utc_now() -> datetime:
    return datetime.now(UTC)


def access_denied(message: str, *, agent: str, space: str, **details: str) -> AaestroError:
    """접근 거부를 구조화 에러로 만든다."""
    return AaestroError(
        category=ErrorCategory.MEMORY,
        code=ErrorCode.MEM_001,
        message=message,
        agent=agent,
        details={"memory_space": space, **details},
    )


def access_undecided(*, agent: str | None = None, **details: str) -> AaestroError:
    """레지스트리 판정을 얻지 못해 닫은 접근 — 거부 (``MEM_001``) 가 아니라 장애다 (#1319).

    이그레스 · A2A 의 판정 불가와 같은 코드다. 레지스트리가 돌아오면 같은 요청이 통할 수 있다.
    """
    return AaestroError(
        category=ErrorCategory.NETWORK,
        code=ErrorCode.ACC_002,
        message="memory access could not be decided",
        agent=agent,
        retryable=True,
        details=dict(details),
    )


def _run_of(token: AccessToken, claimed: str | None, ref: str) -> str | None:
    """기억의 ``source.run_id`` — 토큰이 아는 run 이다. 호출자가 실은 값은 그것과 같을 때만 받는다.

    run 을 모르는 토큰 (direct 태스크) 은 run 을 실을 수 없다. 거절은 다른 run 과 없는 run 을
    가르지 않고, 값도 싣지 않는다 — run 은 다른 run 의 space 를 고르는 열쇠다.

    Raises:
        AaestroError: VALIDATION/``VAL_002`` if the claim differs from the token's run,
            NETWORK/``ACC_002`` if the run could not be looked up.
    """
    if claimed is None or claimed == token.run_id:
        return token.run_id
    if token.run_undecided:
        # 주장이 맞는지 모른다 — 장애를 호출자의 잘못 (비재시도) 으로 답하지 않는다
        raise access_undecided(agent=token.agent, memory_space=ref)
    raise AaestroError(
        category=ErrorCategory.VALIDATION,
        code=ErrorCode.VAL_002,
        message="source run_id must be the run this token belongs to",
        agent=token.agent,
        details={"space": ref, "field": "source.run_id"},
    )


@dataclass(frozen=True)
class MemorySpace:
    """One declared memory space.

    선언된 space 하나. ``scope`` 는 선언 위치에서 나오며, ``owner`` 는
    scope 에 따라 에이전트 이름(local) / 그룹 이름(group) / run id(run) 다.
    """

    alias: str
    scope: MemoryScope
    owner: str
    mode: MemoryMode = MemoryMode.RW
    writers: tuple[str, ...] = ()
    """global scope 에서 write 가 허용된 에이전트 — 미지정 시 read-only."""
    decision_source: str = TOKEN_DECISION_SOURCE
    """이 space 에 닿아도 된다는 판정이 어디서 왔는지 — 레지스트리 입구가 판정의 출처로 채운다."""
    inherited: bool = False
    """fork 가 이어받은 다른 run 의 space (#365) — 판정이 무엇이든 읽기만 한다."""

    @property
    def space_id(self) -> str:
        """저장소가 쓰는 실제 식별자 — ``(scope, owner, alias)`` 로 유일하다.

        같은 별칭이 스코프마다 달라야 서로의 기억을 덮어쓰지 않는다.
        """
        return f"{self.scope}:{self.owner}:{self.alias}"

    @property
    def ref(self) -> str:
        """에이전트가 부르는 참조 — 이어받은 space 만 소유자 (원본 run id) 를 적는다."""
        return f"{self.scope}:{self.owner if self.inherited else ''}:{self.alias}"

    def may_write(self, agent: str) -> bool:
        """이 에이전트가 쓸 수 있는지."""
        if self.inherited:
            return False
        if self.scope is MemoryScope.GLOBAL:
            # 전역은 기본 read-only — writers 에 명시된 에이전트만 쓴다
            return agent in self.writers
        return self.mode is MemoryMode.RW


@dataclass(frozen=True)
class AccessToken:
    """What one agent may touch.

    runtime 이 발급하는 per-agent 접근 토큰. 접근 가능 space 와 mode 를 담으며,
    그룹 이동이나 mode/writers 변경 시 재발급된다.
    """

    agent: str
    group: str | None
    spaces: tuple[MemorySpace, ...]
    decision_source: str = TOKEN_DECISION_SOURCE
    """space 별 판정이 없는 접근 (미선언 참조) 의 출처.

    레지스트리 입구는 신원 확인의 출처를 싣는다."""
    refusals: tuple[tuple[str, str], ...] = ()
    """레지스트리가 거부한 ``(참조, 판정 출처)``.

    거부된 space 는 ``spaces`` 에 없으므로 감사 줄이 출처를 잃지 않게 따로 싣는다."""
    run_id: str | None = None
    """이 토큰이 속한 graph run — direct 태스크 · 에이전트 단위 토큰은 None.

    기억의 출처 ``source.run_id`` 는 호출자가 아니라 이 값이 정한다 (09 Entry Rules 4). space 를
    좁혀도 (``narrow``) 그대로 남는다 — run space 가 빠진 토큰도 run 을 안다."""
    run_undecided: bool = False
    """요청이 고른 run 의 참여를 레지스트리에 묻지 못했다 — 해석되지 않는 run 참조가 그 run 의
    space 일 수 있어 미선언이라 답하지 못한다 (#1319)."""

    @property
    def undecided(self) -> bool:
        """판정하지 못한 space 가 있는지 — 레지스트리에 닿지 못했고 캐시도 없었다."""
        return self.run_undecided or any(
            source == DecisionSource.UNREACHABLE for _alias, source in self.refusals
        )

    def source_of(self, ref: str) -> str:
        """이 참조에 대한 접근의 판정 출처 — 감사 줄에 싣는다 (09 Access Enforcement 6)."""
        space = self.resolve(ref)
        if space is not None:
            return space.decision_source
        return dict(self.refusals).get(ref, self.decision_source)

    def resolve(self, ref: str) -> MemorySpace | None:
        """Find the space a reference names — never one of another scope.

        참조가 가리키는 space 를 찾습니다. 참조와 space 는 일대일이라, 없으면 다른 스코프의 같은
        별칭으로 넘어가지 않고 None 입니다.
        """
        return next((space for space in self.spaces if space.ref == ref), None)

    def named(self, found: Sequence[ScoredEntry]) -> list[ScoredEntry]:
        """검색 결과의 출처를 space id 에서 이 에이전트가 부르는 참조로 바꾼다."""
        refs = {space.space_id: space.ref for space in self.spaces}
        return [replace(hit, space=refs[hit.space]) for hit in found]


@dataclass
class MemoryService:
    """The framework-side memory gateway.

    프레임워크 측 메모리 게이트웨이. 에이전트는 이 서비스를 통해서만 저장소에
    닿는다 — DB 자격증명은 컨테이너로 나가지 않는다.
    """

    store: MemoryStore
    metrics: Metrics | None = None
    clock: Callable[[], datetime] = _utc_now
    """항목의 ``created_at`` 을 정하는 시계 — 출처의 시각은 호출자가 아니라 서비스가 정한다."""
    _audit: list[dict[str, str]] = field(default_factory=list, init=False)
    _last_issued: datetime | None = field(default=None, init=False, repr=False)

    def _authorize(self, token: AccessToken, ref: str, *, write: bool) -> MemorySpace:
        """접근을 검사하고 대상 space 를 돌려준다."""
        space = token.resolve(ref)
        if space is None and token.source_of(ref) == DecisionSource.UNREACHABLE:
            raise access_undecided(agent=token.agent, memory_space=ref)
        if space is None:
            # 선언되지 않은 space 는 존재조차 알려주지 않는다
            raise access_denied(
                "memory space is not declared for this agent",
                agent=token.agent,
                space=ref,
            )
        if write and not space.may_write(token.agent):
            raise access_denied(
                "memory space is not writable by this agent",
                agent=token.agent,
                space=ref,
                scope=str(space.scope),
            )
        return space

    def _record(
        self,
        token: AccessToken,
        ref: str,
        *,
        op: str,
        status: str,
        count_metric: bool = True,
        audit_space: str | None = None,
    ) -> None:
        """감사 로그 — 모든 접근이 추적 가능해야 한다.

        로그의 ``memory_space`` 는 에이전트가 부른 참조이고, 메트릭의 ``space`` 는 space id 다 —
        참조는 에이전트 관점의 이름이라 서로 다른 space 가 한 시계열로 합쳐진다.

        ``count_metric=False`` 는 연산 카운터를 다른 곳이 이미 세는 경우 (검색은 ``Recall`` 이 센다)
        이중 집계를 피한다. ``audit_space`` 는 감사 줄 ``memory_space`` 에 참조 대신 쓸 고정값이다.
        """
        entry = {
            "agent": token.agent,
            "group": token.group or "",
            "memory_space": ref if audit_space is None else audit_space,
            "op": op,
            "status": status,
            "decision_source": token.source_of(ref),
        }
        self._audit.append(entry)
        log.info("memory access", **entry)
        if self.metrics is not None and count_metric:
            space = token.resolve(ref)
            self.metrics.counter("aaestro_memory_operations_total").labels(
                space=space_label(space.space_id) if space is not None else UNDECLARED_SPACE_LABEL,
                op=op,
                status=status,
            ).inc()

    def _admitted(self, token: AccessToken, ref: str, *, op: str, write: bool) -> MemorySpace:
        """접근을 검사한다 — 거부도 감사 줄로 남긴다."""
        self._well_formed(token, [ref], op=op)
        try:
            return self._authorize(token, ref, write=write)
        except AaestroError:
            self._record(token, ref, op=op, status="denied")
            raise

    def _well_formed(self, token: AccessToken, refs: Sequence[str], *, op: str) -> None:
        """형식이 틀린 참조는 판정 전에 거절한다 — 감사 줄에는 받은 값 대신 고정값이 남는다."""
        try:
            for ref in refs:
                if token.resolve(ref) is None:
                    parse_space_ref(ref)
        except AaestroError:
            self.record_malformed(token, op=op)
            raise

    @contextmanager
    def _failing(self, token: AccessToken, ref: str, *, op: str) -> Iterator[None]:
        """허용된 접근이 실패로 끝나면 감사 줄을 남긴다 — 저장소 실패와 검증 실패 모두.

        권한 거부가 아니다 — ``denied`` 는 memory ACL 전용 어휘다 (05).
        """
        try:
            yield
        except AaestroError:
            self._record(token, ref, op=op, status="failed")
            raise

    def searchable(
        self, token: AccessToken, refs: Sequence[str], *, op: str = "search"
    ) -> list[str]:
        """Resolve the refs a search names into space ids — the boundary check for search.

        검색은 인덱스를 직접 쓰므로 ``read`` 의 검사를 지나지 않는다. 참조 해석이 곧 경계다:
        해석되지 않는 참조 (미선언, 레지스트리가 거부한 space) 은 참조마다 ``denied`` 한 줄을
        남기고 거부한다 — 형제인 ``read`` 와 같은 흔적이다.

        참조가 비었는데 (space 를 지정하지 않은 검색에서 허용된 것이 없다) 판정하지 못한 space 가
        있으면 빈 결과 대신 ``ACC_002`` 다 — "기억이 없다" 로 읽히지 않게 (#1319).

        Args:
            token: The agent's access token, already narrowed by the gate.
            refs: The refs the search names — empty if an unscoped search may touch nothing.
            op: ``search`` or ``recall``.

        Returns:
            The space ids, in the order of ``refs``.

        Raises:
            AaestroError: MEMORY/``MEM_001`` if any ref does not resolve, NETWORK/``ACC_002`` if
                the registry could not decide any of the unresolved ones.
        """
        self._well_formed(token, refs, op=op)
        if not refs and token.undecided:
            if token.refusals:
                refusals = [ref for ref, _source in token.refusals]
                self.record_search(token, refusals, op=op, status="denied")
            if token.run_undecided:
                # run space 의 참조는 모른다 — 고정값 줄이 이 호출이 닫힌 사유를 남긴다
                unreachable = replace(token, decision_source=DecisionSource.UNREACHABLE.value)
                self.record_search(unreachable, [], op=op, status="denied")
            raise access_undecided(agent=token.agent)
        spaces = [token.resolve(ref) for ref in refs]
        refused = [ref for ref, space in zip(refs, spaces, strict=True) if space is None]
        if refused:
            self.record_search(token, refused, op=op, status="denied")
            # 확정된 거부가 하나라도 있으면 거부다 — 레지스트리가 돌아와도 같은 답이다
            denied = [a for a in refused if token.source_of(a) != DecisionSource.UNREACHABLE]
            if not denied:
                raise access_undecided(agent=token.agent, memory_space=refused[0])
            raise access_denied(
                "memory space is not declared for this agent", agent=token.agent, space=denied[0]
            )
        return [space.space_id for space in spaces if space is not None]

    def record_search(
        self,
        token: AccessToken,
        refs: Sequence[str],
        *,
        op: str = "search",
        status: str = "ok",
    ) -> None:
        """검색의 감사 로그를 space 마다 한 줄 남긴다 (09 Access Enforcement 6).

        검색은 저장소 조회가 id 점조회라 ``read`` 를 거치지 않는다 — 여기서 남기지 않으면
        검색이 감사에서 사라진다. 실패한 검색은 호출 측이 ``status="failed"`` 로 남긴다.

        연산 카운터는 인덱스에 닿은 검색이면 ``Recall`` 이 센다. 거부는 인덱스에 닿지 않으므로
        여기서 센다 — 아니면 검색으로 경계를 두드리는 시도가 메트릭에서 빠진다.

        본 참조가 하나도 없는 호출 (space 가 없는 토큰) 은 성공이든 실패든 한 줄이다 — 반복문이
        비면 감사에서 사라진다 (#1043 · #1048). 참조가 없으므로 ``memory_space`` 는 고정값
        ``undeclared`` 다. ``Recall`` 은 본 space 가 없으면 아무것도 세지 않아 실패만 여기서 세고,
        성공은 감사 줄만 남기고 메트릭을 세지 않는다.
        """
        if not refs:
            # 성공한 빈 검색은 Recall 이 세지 않는다 — 메트릭은 올리지 않는다 (#1048)
            self._record(
                token,
                "",
                op=op,
                status=status,
                count_metric=status != "ok",
                audit_space=UNDECLARED_SPACE_LABEL,
            )
            return
        for ref in refs:
            self._record(token, ref, op=op, status=status, count_metric=status == "denied")

    def record_malformed(self, token: AccessToken, *, op: str) -> None:
        """본문 검증에서 거절된 요청의 감사 줄 — 신원은 확인됐지만 space 는 파싱하지 못했다.

        참조를 모르므로 감사 줄 ``memory_space`` 와 메트릭 라벨 모두 ``undeclared`` 다 (09 메트릭).
        """
        self._record(token, "", op=op, status="failed", audit_space=UNDECLARED_SPACE_LABEL)

    @property
    def audit_log(self) -> tuple[dict[str, str], ...]:
        """기록된 접근 감사 로그."""
        return tuple(self._audit)

    def append(
        self,
        token: AccessToken,
        ref: str,
        draft: MemoryDraft,
    ) -> MemoryEntry:
        """Append one entry to a declared space — the service issues its id and provenance.

        선언된 space 에 항목을 추가합니다. ``entry_id`` · ``created_at`` · 출처의 ``agent`` 는
        서비스가 정합니다 (#456) — 호출자는 내용과 자기 문맥 (run · task · node) 만 싣습니다.
        id 를 호출자가 고르면 전역 기본 키의 충돌로 다른 space 의 항목 존재가 드러납니다.

        Args:
            token: The agent's access token.
            ref: The space reference to write to.
            draft: What the caller says about the entry.

        Returns:
            The stored entry — 정정 (``supersedes``) 은 여기 담긴 id 로 합니다.

        Raises:
            AaestroError: MEMORY/``MEM_001`` if the space is undeclared or
                read-only for this agent, NETWORK/``ACC_002`` if the registry could not
                decide, MEMORY/``MEM_002`` on storage failure,
                ``MEM_004`` if the correction target could not be looked up,
                VALIDATION/``VAL_002`` if ``supersedes`` points outside the space or the
                claimed ``source.run_id`` is not the token's run.
        """
        space = self._admitted(token, ref, op="append", write=True)
        with self._failing(token, ref, op="append"):
            run_id = _run_of(token, draft.source.run_id, ref)
            self._require_same_space_correction(token, ref, draft.supersedes, space.space_id)
            entry = draft.issue(
                space=space.space_id, agent=token.agent, run_id=run_id, created_at=self._now()
            )
            stored = self.store.append(entry)
        self._record(token, ref, op="append", status="ok")
        return stored

    def record_failure(self, token: AccessToken, ref: str, *, op: str) -> None:
        """Audit an operation refused before it reached the store — e.g. a malformed draft.

        저장소에 닿기 전에 거절된 연산의 감사 줄 (``failed``) — 신원이 있는 경로 (in-process
        어댑터) 의 형식 거절이 감사에서 빠지지 않게 한다.
        """
        self._well_formed(token, [ref], op=op)
        self._record(token, ref, op=op, status="failed")

    def _now(self) -> datetime:
        """발급할 ``created_at`` — UTC 로 정규화하고, 직전 발급보다 뒤로 가지 않는다.

        저장소는 ``created_at`` 의 ISO 문자열로 정렬한다: 오프셋이 섞이면 문자열 순서가 시각 순서와
        어긋나고, 시계가 역행하면 나중에 쓴 정정이 ``latest`` 에서 밀린다. 같은 순간은 저장 순서
        (rowid) 가 가른다.

        Raises:
            AaestroError: MEMORY/``MEM_002`` if the clock returns a naive timestamp.
        """
        now = aware_utc(self.clock())
        if self._last_issued is not None and now < self._last_issued:
            now = self._last_issued
        self._last_issued = now
        return now

    def _require_same_space_correction(
        self, token: AccessToken, ref: str, supersedes: str | None, space_id: str
    ) -> None:
        """정정은 이 space 에서 지금 읽을 수 있는 항목만 가리킬 수 있다.

        읽기만 되는 space 의 id 를 ``supersedes`` 로 달면 그 space 의 기억을 숨길 수 있다.
        대상이 없는 경우와 다른 space 에 있는 경우는 같은 거절이다 — 다르게 답하면 호출자가
        다른 space 의 id 존재 여부를 알아낼 수 있다. 대상 id 와 다른 space 이름도 싣지 않는다.
        """
        if supersedes is None:
            return
        # 대상의 space 만 본다 — 행을 만들면 남의 space 의 손상된 행이 다른 답을 낸다
        if self.store.space_of(supersedes) == space_id:
            return
        raise AaestroError(
            category=ErrorCategory.VALIDATION,
            code=ErrorCode.VAL_002,
            message="supersedes must reference an entry in the same space",
            agent=token.agent,
            details={"space": ref},
        )

    def read(
        self,
        token: AccessToken,
        ref: str,
        *,
        kinds: Sequence[MemoryKind] | None = None,
        limit: int = 100,
    ) -> tuple[MemoryEntry, ...]:
        """Read entries from a declared space.

        선언된 space 의 항목을 읽습니다 — 검색은 space 경계를 넘지 않습니다.

        Args:
            token: The agent's access token.
            ref: The space reference to read.
            kinds: Optional kind filter.
            limit: Maximum entries.

        Returns:
            Entries, newest first.

        Raises:
            AaestroError: MEMORY/``MEM_001`` if the space is not declared,
                NETWORK/``ACC_002`` if the registry could not decide,
                MEMORY/``MEM_004`` if the store could not be queried.
        """
        space = self._admitted(token, ref, op="read", write=False)
        with self._failing(token, ref, op="read"):
            # 비활성화된 항목은 에이전트에게 보이지 않는다 (D7) — 저장소가 빼고 세야 limit 이 찬다
            entries = self.store.list_space(
                space.space_id, kinds=kinds, limit=limit, active_only=True
            )
        self._record(token, ref, op="read", status="ok")
        return entries

    def latest(self, token: AccessToken, ref: str, entry_id: str) -> MemoryEntry | None:
        """Follow a correction chain to its newest entry.

        정정 체인의 최신 항목을 찾습니다 — 대체된 기억은 주입 대상이 아닙니다.

        체인은 요청한 space 안에서만 따라갑니다 (저장소 계약). entry_id 만으로 따라가면
        id 를 아는 것만으로 다른 space 의 기억을 읽거나, 다른 space 에서 낸 정정으로 이 space 의
        기억을 가릴 수 있습니다.

        Args:
            token: The agent's access token.
            ref: The space reference the entry must belong to.
            entry_id: Any entry id in the chain.

        Returns:
            The newest entry in the chain, or None if the id is unknown or
            belongs to another space — 두 경우의 답은 같습니다.

        Raises:
            AaestroError: MEMORY/``MEM_001`` if the space is not declared,
                NETWORK/``ACC_002`` if the registry could not decide,
                MEMORY/``MEM_004`` if the store could not be queried.
        """
        space = self._admitted(token, ref, op="latest", write=False)
        with self._failing(token, ref, op="latest"):
            # 시작 항목의 space 만 묻는다 — 남의 행을 만들면 그 내용 (손상 여부) 이 답을 가른다
            origin = self.store.space_of(entry_id)
            foreign = origin is not None and origin != space.space_id
            entry = None if foreign else self.store.latest_of_chain(space.space_id, entry_id)
            # 체인의 최신이 비활성화돼 있으면 답이 없다 (D7) — 앞 항목으로 물러나지 않는다:
            # 비활성화된 정정도 원본을 계속 가린다 (D6)
            if entry is not None and self.store.deactivated(space.space_id, [entry.entry_id]):
                entry = None
        # 다른 space 의 id 로 물은 것은 경계를 두드린 것이다 — 응답은 없는 id 와 같고
        # 감사에만 남는다
        self._record(token, ref, op="latest", status="denied" if foreign else "ok")
        return entry

    def tombstone(self, entry_id: str, *, op: TombstoneOp, reason: str) -> str:
        """Deactivate or restore one entry on an operator's behalf.

        운영자 조작으로 항목 하나를 비활성화 · 복원합니다 (#1031). 기록은 쌓기만 하고 마지막 기록이
        상태입니다 — 이미 그 상태여도 기록 한 줄이 더해집니다 (누가 언제 다시 했는지가 남는다).

        Args:
            entry_id: The entry, already shape-checked by the caller.
            op: Deactivate or restore.
            reason: Why — stored with the record, never logged.

        Returns:
            The space id the entry lives in.

        Raises:
            AaestroError: NOT_FOUND/``NF_001`` if the entry does not exist,
                MEMORY/``MEM_002`` · ``MEM_004`` on storage failure.
        """
        space = self._operator_target(entry_id, op=str(op))
        with self._operating(entry_id, space, op=str(op)):
            self.store.tombstone(
                space,
                entry_id,
                op=op,
                reason=reason,
                decided_by=OPERATOR_DECIDED_BY,
                at=self._now(),
            )
        return space

    def delete(self, entry_id: str, *, forget: Callable[[str, str], None] | None = None) -> str:
        """Remove one entry and its tombstones for good, on an operator's behalf.

        항목과 그 비활성화 기록을 지웁니다 (#1031) — 되돌릴 수 없습니다. 아직 저장된 항목을
        ``supersedes`` 로 대체하고 있는 항목은 지우지 않습니다 — 지우면 그것이 가리던 옛 내용이
        검색 · latest 에 되살아납니다 (오래된 쪽부터 지우거나 비활성화를 씁니다).

        Args:
            entry_id: The entry, already shape-checked by the caller.
            forget: 저장소에서 지운 뒤 색인 쪽 정리 — ``(space, entry_id)`` 로 부른다. 실패하면
                감사가 failed 로 남고 에러가 올라간다.

        Returns:
            The space id the entry lived in.

        Raises:
            AaestroError: NOT_FOUND/``NF_001`` if the entry does not exist,
                VALIDATION/``VAL_002`` if it still replaces a stored entry of its space,
                MEMORY/``MEM_002`` · ``MEM_004`` on storage failure.
        """
        space = self._operator_target(entry_id, op=OP_DELETE)
        with self._operating(entry_id, space, op=OP_DELETE):
            entry = self.store.get(entry_id)
            replaced = entry.supersedes if entry is not None else None
            if replaced is not None and self.store.space_of(replaced) == space:
                raise AaestroError(
                    category=ErrorCategory.VALIDATION,
                    code=ErrorCode.VAL_002,
                    message="entry still replaces a stored entry",
                    details={"field": "entry_id", "reason": SUPERSEDES_STORED_ENTRY},
                )
            self.store.purge([entry_id])
            if forget is not None:
                forget(space, entry_id)
        return space

    def reindex(
        self, space: str, *, rebuild: Callable[[list[MemoryEntry]], int] | None, indexed: bool
    ) -> int:
        """Rebuild one space's index from every stored entry, on an operator's behalf.

        저장된 항목 전부 (오래된 것부터) 로 space 인덱스를 다시 만듭니다 (#1191). 감사 줄은 성공 ·
        실패 모두 남습니다.

        Args:
            space: The space id, already shape-checked by the caller.
            rebuild: 항목 목록으로 인덱스를 만들어 교체하고 색인한 항목 수를 돌려준다. ``None`` 은
                색인을 끈 서비스다 — space 판정 전에 ``MEM_003`` 이다.
            indexed: 그 space 의 인덱스가 이미 있는지 — 항목이 다 지워진 space 도 다시 만들 수 있다.

        Returns:
            The number of entries indexed.

        Raises:
            AaestroError: NOT_FOUND/``NF_001`` if the space has neither entries nor an index,
                MEMORY/``MEM_003`` if indexing is off or rebuilding fails, ``MEM_004`` on storage
                failure.
        """
        with self._operating(None, space, op=OP_REINDEX):
            if rebuild is None:
                raise index_error(
                    ErrorCode.MEM_003, "memory indexing is disabled in this service", space=space
                )
            entries = list(reversed(self.store.list_space(space, limit=None)))
            if not entries and not indexed:
                raise AaestroError(
                    category=ErrorCategory.NOT_FOUND,
                    code=ErrorCode.NF_001,
                    message="memory space not found",
                    details={"field": "space"},
                )
            return rebuild(entries)

    def _operator_target(self, entry_id: str, *, op: str) -> str:
        """조작 대상 항목의 space — 없으면 ``NF_001`` (운영자에게는 숨길 space 경계가 없다)."""
        with self._operating(entry_id, "", op=op, record_ok=False):
            found = self.store.space_of(entry_id)
            if found is None:
                raise AaestroError(
                    category=ErrorCategory.NOT_FOUND,
                    code=ErrorCode.NF_001,
                    message="memory entry not found",
                    details={"field": "entry_id"},
                )
        return found

    @contextmanager
    def _operating(
        self, entry_id: str | None, space: str, *, op: str, record_ok: bool = True
    ) -> Iterator[None]:
        """운영자 조작의 감사 줄 — 성공 · 실패 모두 남긴다. 사유 본문은 싣지 않는다."""
        fields = {"memory_space": space, "op": op, "decided_by": OPERATOR_DECIDED_BY}
        if entry_id is not None:
            fields["entry_id"] = entry_id
        try:
            yield
        except AaestroError as err:
            log.warning(
                "memory operator action failed", status="failed", error_code=err.code, **fields
            )
            raise
        except Exception as err:
            # 색인 정리 같은 저장소 밖 단계의 실패도 감사에서 빠지지 않게 — 종류 이름만 싣는다
            log.warning(
                "memory operator action failed",
                status="failed",
                exception_type=type(err).__name__,
                **fields,
            )
            raise
        if record_ok:
            log.info("memory operator action", status="ok", **fields)

    def refuse_operator(self, *, op: str, error: AaestroError) -> None:
        """Audit an operator request refused before it reached the store.

        경로 id 형식 거절처럼 서비스에 닿기 전의 거절도 감사에 남깁니다 — 받은 id 는 싣지 않습니다.
        """
        log.warning(
            "memory operator action failed",
            status="failed",
            error_code=error.code,
            memory_space="",
            op=op,
            decided_by=OPERATOR_DECIDED_BY,
        )


def aware_utc(now: datetime) -> datetime:
    """Normalize a service clock reading to UTC.

    저장소는 시각을 ISO 문자열로 비교 · 정렬한다 — 오프셋이 섞이면 글자 순서가 시각 순서와 어긋난다.

    Raises:
        AaestroError: MEMORY/``MEM_002`` if the clock returns a naive timestamp.
    """
    if now.tzinfo is None or now.utcoffset() is None:
        raise AaestroError(
            category=ErrorCategory.MEMORY,
            code=ErrorCode.MEM_002,
            message="memory service clock returned a naive timestamp",
        )
    return now.astimezone(UTC)


def build_token(
    *,
    agent: str,
    group: str | None,
    local: Sequence[tuple[str, str]] = (),
    group_spaces: Sequence[tuple[str, MemoryMode]] = (),
    global_spaces: Sequence[tuple[str, tuple[str, ...]]] = (),
    run_spaces: Sequence[tuple[str, str]] = (),
    local_modes: Mapping[str, MemoryMode] | None = None,
    run_id: str | None = None,
    inherited_spaces: Sequence[tuple[str, str]] = (),
) -> AccessToken:
    """Issue an access token from the declarations that apply to an agent.

    에이전트에게 적용되는 선언들로부터 접근 토큰을 발급합니다.
    **run scope 는 direct 태스크에 부여하지 않습니다** — 그래프 run 과 무관한
    태스크가 run 의 기억을 건드리면 격리가 무너집니다.

    Args:
        agent: The owning agent.
        group: The agent's group, or None if global-only.
        local: ``(alias, owner)`` pairs from the agent manifest.
        group_spaces: ``(alias, mode)`` pairs from ``group.yaml``.
        global_spaces: ``(alias, writers)`` pairs from ``groups/global.yaml``.
        run_spaces: ``(alias, run_id)`` pairs — omit for direct tasks.
        local_modes: 매니페스트가 선언한 local space 의 mode — 없으면 rw.
        run_id: 이 토큰이 속한 run — 없으면 ``run_spaces`` 의 run 이 하나일 때 그것.
            run space 가 둘 이상의 run 에 걸치면 ValueError.
        inherited_spaces: fork 가 이어받은 run space — ``(원본 run, 별칭)`` (#365).
            원본 space id 로 읽기 전용이다. 토큰의 run 은 바꾸지 않는다 (fork 의 run).

    Returns:
        The access token.
    """
    modes = local_modes or {}
    spaces: list[MemorySpace] = [
        MemorySpace(
            alias=alias,
            scope=MemoryScope.LOCAL,
            owner=owner,
            mode=modes.get(alias, MemoryMode.RW),
        )
        for alias, owner in local
    ]
    if group is not None:
        spaces.extend(
            MemorySpace(alias=alias, scope=MemoryScope.GROUP, owner=group, mode=mode)
            for alias, mode in group_spaces
        )
    spaces.extend(
        MemorySpace(alias=alias, scope=MemoryScope.GLOBAL, owner="global", writers=tuple(writers))
        for alias, writers in global_spaces
    )
    spaces.extend(
        MemorySpace(alias=alias, scope=MemoryScope.RUN, owner=run_id)
        for alias, run_id in run_spaces
    )
    # 상속은 한-run 검사에 들지 않는다 — 다른 run 의 space 를 읽기만 하고,
    # 출처의 run 은 토큰의 run 이다
    spaces.extend(
        MemorySpace(
            alias=alias,
            scope=MemoryScope.RUN,
            owner=origin_run,
            mode=MemoryMode.RO,
            inherited=True,
        )
        for origin_run, alias in inherited_spaces
    )
    runs = {owner for _alias, owner in run_spaces}
    if run_id is None and len(runs) == 1:
        run_id = next(iter(runs))
    # 한 토큰은 한 run 에 속한다 — run 이 둘 이상이면 run_id 가 없어도 출처의 run 이 모호해진다
    if len(runs) > 1 or (run_id is not None and runs - {run_id}):
        raise ValueError("run spaces must belong to the token's run")
    return AccessToken(agent=agent, group=group, spaces=tuple(spaces), run_id=run_id)


__all__ = [
    "aware_utc",
    "OPERATOR_DECIDED_BY",
    "OP_DELETE",
    "SUPERSEDES_STORED_ENTRY",
    "OP_REINDEX",
    "TOKEN_DECISION_SOURCE",
    "UNDECLARED_SPACE_LABEL",
    "AccessToken",
    "MemoryService",
    "MemorySpace",
    "access_denied",
    "access_undecided",
    "build_token",
    "parse_space_ref",
]
