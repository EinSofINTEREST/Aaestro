"""Memory access wiring for an agent.

선언된 memory space 로부터 접근 토큰을 조립하고, 에이전트가 쓰는
``MemoryAccess`` 어댑터를 만든다.

토큰은 **runtime 이 발급한다** — 에이전트 컨테이너에 저장소 자격증명을 주지
않기 위해서다 (09 Access Enforcement). 별칭 해석은 토큰이 담당하므로
어댑터는 그것을 다시 구현하지 않는다 — 순서는 ``SCOPE_PRECEDENCE``
(local > run > group > global) 가 정본이다.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.memory.entry import draft_from, search_filter_from
from aaestro.memory.recall import AutoRecall, render_context

if TYPE_CHECKING:
    from collections.abc import Sequence

    from aaestro.memory.entry import MemoryEntry
    from aaestro.memory.recall import Recall
    from aaestro.memory.service import AccessToken, MemoryService
    from aaestro.modules.memoryset import MemoryKind, RecallSpec


@dataclass
class ServiceMemoryAccess:
    """The ``MemoryAccess`` implementation backed by the Memory Service.

    ``AgentContext.memory`` 에 주입되는 어댑터. 토큰을 함께 실어 호출하므로
    에이전트는 자신이 무엇에 접근할 수 있는지 따로 알 필요가 없습니다.
    """

    service: MemoryService
    token: AccessToken
    recall: Recall
    """검색은 인덱스가 담당한다 — 서비스는 저장소 경유 연산만 갖는다."""

    async def search(self, query: str, **kwargs: Any) -> list[Any]:
        """Search the spaces this agent may read.

        접근 가능한 space 로 한정해 검색합니다 — space 를 지정하지 않으면
        토큰이 허용하는 전부를 봅니다.

        선언되지 않은 space 를 요청하면 ``MEM_001`` 로 거부합니다 — 인덱스는
        서비스를 거치지 않으므로 여기서 경계를 지켜야 합니다.

        Args:
            query: The search text.
            **kwargs: ``spaces`` / ``k`` / ``filters`` — HTTP 클라이언트와 같은 인자다.

        Returns:
            Scored entries, best-first.
        """
        # run 은 토큰이 정한다 (발급 때 고정) — 호출의 run 은 HTTP 클라이언트의 헤더용이라 버린다
        unknown = set(kwargs) - {"spaces", "k", "filters", "run_id"}
        if unknown:
            # 경계 검사 (searchable) 전에 거절한다 — HTTP 클라이언트와 같은 허용 집합
            self.service.record_malformed(self.token, op="search")
            raise AaestroError(
                category=ErrorCategory.VALIDATION,
                code=ErrorCode.VAL_002,
                message="memory search got unknown arguments",
                agent=self.token.agent,
                details={"unknown_count": len(unknown)},
            )
        raw = kwargs.get("filters")
        try:
            filters = search_filter_from({} if raw is None else raw, agent=self.token.agent)
        except AaestroError:
            # HTTP 의 본문 검증 거절과 같은 감사 줄 · 메트릭 — 값은 싣지 않는다
            self.service.record_malformed(self.token, op="search")
            raise
        requested: Sequence[str] | None = kwargs.get("spaces")
        if requested is not None and (
            not isinstance(requested, (list, tuple))
            or not all(isinstance(a, str) for a in requested)
        ):
            # 받은 값은 싣지 않는다 — 형태가 틀린 인자도 본문 검증 거절과 같은 기록
            self.service.record_malformed(self.token, op="search")
            raise AaestroError(
                category=ErrorCategory.VALIDATION,
                code=ErrorCode.VAL_002,
                message="memory search spaces must be a list of strings",
                agent=self.token.agent,
                details={"field": "spaces"},
            )
        if requested is None:
            requested = [space.alias for space in self.token.spaces]
        # 같은 별칭을 두 번 넘겨도 한 번만 본다 — 중복 검색은 비용만 늘린다
        requested = list(dict.fromkeys(requested))

        # 별칭 해석이 곧 경계 검사다 — 선언되지 않은 별칭은 여기서 MEM_001 (감사 줄 포함)
        resolved = self.service.searchable(self.token, requested)
        try:
            found = list(
                self.recall.search(
                    query,
                    spaces=resolved,
                    **({"k": kwargs["k"]} if "k" in kwargs else {}),
                    kinds=filters.kinds or None,
                    tags=filters.tags or None,
                )
            )
        except AaestroError:
            self.service.record_search(self.token, requested, status="failed")
            raise
        self.service.record_search(self.token, requested)
        return found

    async def recall_for_task(
        self, query: str, *, policy: RecallSpec, run_id: str | None = None
    ) -> str:
        """Recall once at task entry and render it for the prompt.

        태스크 진입 시 1회 회상해 프롬프트에 넣을 형태로 렌더링합니다 —
        루프마다 재검색하지 않습니다 (09 Rule 7).

        Args:
            query: The task input to recall against.
            policy: The memoryset recall policy (k / min_score / budget_tokens).
            run_id: Ignored — 이 어댑터의 run 은 토큰이 정한다. HTTP 클라이언트의 ``run_id`` 와
                같은 자리지만 회상 필터 ``refine`` 은 받지 않는다 — 문턱과 예산을 ``AutoRecall`` 이
                한 번에 적용해 그 사이에 설 자리가 없다 (agentd 는 HTTP 클라이언트만 쓴다).

        Returns:
            The rendered context, or an empty string when nothing survives the
            threshold and budget.
        """
        if not policy.auto:
            # 정책이 껐는데 검색하면 아무 것도 쓰지 않을 데이터를 읽는다
            return ""

        # 같은 별칭이 여러 스코프에 있을 수 있다 — dedup 하지 않으면 중복 읽기와
        # 중복 히트로 예산이 낭비된다 (해석은 토큰이 하므로 결과는 같다)
        aliases = list(dict.fromkeys(space.alias for space in self.token.spaces))
        if not aliases:
            # space 가 없어도 회상 시도는 감사에 한 줄 남긴다 (#1048)
            self.service.record_search(self.token, aliases, op="recall")
            return ""

        auto = AutoRecall(recall=self.recall, policy=policy)
        resolved = self.service.searchable(self.token, aliases, op="recall")
        try:
            selected = auto.for_task(query, spaces=resolved)
        except AaestroError:
            self.service.record_search(self.token, aliases, op="recall", status="failed")
            raise
        self.service.record_search(self.token, aliases, op="recall")
        return render_context(selected)

    async def append(self, space: str, **kwargs: Any) -> MemoryEntry:
        """Append one entry to a writable space — the service issues the id and provenance.

        rw 권한이 있는 space 에만 추가합니다 — 아니면 ``MEM_001``. 인자는 HTTP 클라이언트와
        같은 초안 검증을 지납니다 (형제 — 같은 입력은 같은 결과).
        """
        try:
            draft = draft_from(kwargs, agent=self.token.agent)
        except AaestroError:
            # 신원이 있는 경로다 — 형식 거절도 감사에 남긴다 (HTTP 는 인증 전에 본문을 검증한다)
            self.service.record_failure(self.token, space, op="append")
            raise
        return self.service.append(self.token, space, draft)

    async def latest(self, space: str, entry_id: str) -> MemoryEntry | None:
        """정정 체인의 최신 항목 — 대체된 기억을 다시 믿지 않게 한다."""
        return self.service.latest(self.token, space, entry_id)

    async def read(
        self, space: str, *, kinds: Sequence[MemoryKind] | None = None, limit: int = 100
    ) -> tuple[MemoryEntry, ...]:
        """space 의 항목을 최신순으로 읽는다."""
        return self.service.read(self.token, space, kinds=kinds, limit=limit)


__all__ = ["ServiceMemoryAccess"]
