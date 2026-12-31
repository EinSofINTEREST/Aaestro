"""Memory curation pass — ask the decision model which entries to deactivate.

메모리 정리 회차 (#1220, 상위 #599). 질문 ref (버전 포함) 당 항목마다 한 번 묻고, ``reject`` 만
비활성화한다 — ``act`` · ``uncertain`` · unavailable 은 남긴다.
기본은 기록만 하는 ``record`` 모드다.

순서는 읽기 → 판정 → 기록 → 효과다. 판정은 한 트랜잭션으로 기록한 **뒤에** 비활성화하므로, 비활성화
도중 끊겨도 다음 회차가 저장된 reject (``pending_rejects``) 로 마저 끝낸다.

Memory Service 가 설정 ``memory.curation`` 으로 ``curation_loop`` 를 띄운다 (#1232) — space 마다
회차를 직렬로 부르고, ``enforce`` 면 유예가 지난 정리 비활성화 항목을 지운다 (``purge_expired``).
"""

from __future__ import annotations

import asyncio
import json
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Final, Protocol
from uuid import uuid4

import structlog

from aaestro.core.decision import Band, QuestionKind
from aaestro.core.errors import AaestroError
from aaestro.core.markers import defang
from aaestro.memory.service import aware_utc
from aaestro.memory.store import TombstoneOp
from aaestro.memory.telemetry import space_label
from aaestro.observability.logging import LogField

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence

    from aaestro.core.decision import Decision, Question
    from aaestro.decision.client import DecisionClient
    from aaestro.memory.entry import MemoryEntry
    from aaestro.memory.store import MemoryStore
    from aaestro.modules.memoryset import CurationSpec, MemoryKind
    from aaestro.observability.metrics import Metrics

log = structlog.get_logger(__name__)

CURATION: Final = "curation"
"""05 의 ``decision_use`` 값."""
DEFAULT_MAX_CANDIDATES: Final = 50
"""한 회차에 물을 후보 수 기본값 — provider 의 ``max_questions`` 가 더 작으면 그쪽."""
MAX_CONTENT_CHARS: Final = 2000
"""결정 모델에 보내는 본문 상한 (글자) — 판정에 원문 전체가 필요하지 않다."""
MIN_CONTENT_SHARE: Final = 200
"""후보마다 남길 본문 몫 (글자) — 이 몫으로도 state 상한을 넘으면 최신 후보를 다음 회차로 미룬다."""
MAX_REJECT_RATIO: Final = 0.5
"""한 회차의 새 판정 중 reject 비율이 이것을 넘으면 회차를 멈춘다 — 질문 · 구간이 틀린 것이다."""
MIN_RATIO_SAMPLE: Final = 10
"""비율 검사를 하는 최소 새 판정 수 — 새 기억이 한두 건씩 드는 space 가 매번 멈추지 않게."""
DEACTIVATION_REASON: Final = "rejected by memory curation question"
"""비활성화 기록의 사유 — 고정 문구 (본문을 싣지 않는다)."""
STATUS_COMPLETED: Final = "completed"
STATUS_HALTED: Final = "halted"
STATUS_FAILED: Final = "failed"
DECIDED_BY_PREFIX: Final = "curation:"
"""정리 비활성화 기록의 ``decided_by`` 접두 — 유예 뒤 삭제는 이 기록만 본다 (운영자는
``operator``)."""


class StoreRunner(Protocol):
    """Runs a store call somewhere and awaits it — the store worker in the service."""

    def __call__[T](self, fn: Callable[..., T], /, *args: Any, **kwargs: Any) -> Awaitable[T]: ...


async def run_inline[T](fn: Callable[..., T], /, *args: Any, **kwargs: Any) -> T:
    """저장소를 그 자리에서 부른다 — worker 없는 호출 (테스트 · 단독 실행) 의 기본값."""
    return fn(*args, **kwargs)


class CurationMode(StrEnum):
    """``record`` stores judgments only; ``enforce`` also deactivates stored rejects."""

    RECORD = "record"
    ENFORCE = "enforce"


@dataclass(frozen=True)
class CurationResult:
    """What one pass did.

    ``unavailable`` 은 결정 모델에 물었지만 답을 받지 못한 회차다 — 판정을 기록하지 않았다.
    """

    status: str
    bands: Counter[str]
    unavailable: bool
    deactivated: int


async def run_curation_pass(
    store: MemoryStore,
    decision: DecisionClient | None,
    *,
    space: str,
    description: str,
    question: Question,
    question_ref: str,
    keep_kinds: Sequence[MemoryKind],
    max_deactivations: int,
    max_candidates: int = DEFAULT_MAX_CANDIDATES,
    mode: CurationMode = CurationMode.RECORD,
    clock: Callable[[], datetime],
    metrics: Metrics | None = None,
    run: StoreRunner = run_inline,
) -> CurationResult:
    """Run one curation pass over ``space``.

    한 회차: 판정되지 않은 후보를 오래된 순으로 묶음 한 요청에 묻고 (결정 모델이 있을 때만), 새
    판정이 ``MIN_RATIO_SAMPLE`` 건 이상이고 reject 비율이 ``MAX_REJECT_RATIO`` 를 넘으면 아무것도
    기록 · 적용하지 않고 ``halted`` 로 끝난다 (그보다 적으면 비율을 보지 않는다). 아니면 판정을
    한 트랜잭션으로 기록하고, ``enforce`` 면 저장된 reject (이번 것 포함, record 때 기록된 것
    포함) 를 ``max_deactivations`` 개까지 비활성화한다 — 넘는 것은 다음 회차.

    결정 모델이 없거나 답하지 못하면 (unavailable) 판정을 기록하지 않는다 — 다음 회차에 다시
    후보다. 저장된 reject 의 적용은 결정 모델 없이 한다 (이미 내린 판정이다) — 지금의
    ``keep_kinds`` 는 다시 보고 (기록 때 보호되지 않았어도 뺀다), 비활성화 · 복원 기록이 있는
    항목은 건드리지 않는다. 같은 (space, question ref) 의 회차가 겹치면 항목마다 먼저 기록된
    판정만 남는다 (저장소의 유일 제약 — 프로세스 안 잠금이 아니다). 유일 제약이 보장하는 것은
    "판정은 먼저 온 하나" 뿐이다 — 겹치면 충돌로 버려진 판정도 그 회차의 ``bands`` · 로그 · 비율
    계산에 들어 (그런 후보가 10건 이상이면 ``halted`` 가 날 수 있다) 보고 수가 부풀고, 같은 pending
    reject 를 둘이 함께 적용하면 비활성화 기록 · ``deactivated`` · 메트릭이 두 번 센다 (상태는
    맞다). 그래서 루프 등록 단계는 space 마다 회차를 직렬로 부른다.

    정지는 그 회차 하나에만 걸린다 — 다음 회차는 후보 구성이 달라 비율이 내려가거나 새 판정이
    ``MIN_RATIO_SAMPLE`` 건 미만이면 다시 기록 · 적용하고, 이미 저장된 reject 는 결정 모델 ·
    비율 검사 없이 적용한다. 질문이 의심스러우면 호출 쪽이 ``record`` 모드로 돌린다.

    비율 검사가 꺼지는 경우 (알려진 한계): ``max_candidates`` 가 ``MIN_RATIO_SAMPLE`` 보다 작으면
    ``ValueError`` 다. provider 의 ``max_questions`` 가 그보다 작으면 회차마다 WARN 을 남기고
    상한만 지킨다 (프로세스에 한 번만 남기려면 모듈 상태가 필요하다 — 07 전역 상태 금지). 큰
    태그 · 본문으로 ``max_state_chars`` 에 들도록 후보가 10건 미만으로 줄어든 회차도 비율을 보지
    않는다 — 회차 상한 (``max_deactivations``) 만 지킨다.

    저장소 호출은 ``run`` 으로 돈다 — Memory Service 는 저장소 worker (09 Write Path 5) 를 넘기고,
    결정 호출은 그 밖에서 기다린다 (worker 를 쥐고 provider 를 기다리지 않는다). 후보 읽기 하나와
    기록 · 적용 하나, 두 worker 작업이다.

    Raises:
        AaestroError: 저장소 실패 (``MEM_00x``) — 결정 모델 실패는 던지지 않는다 (unavailable).
            회차 메트릭은 ``failed`` 로 센다. 기록 실패면 아무것도 바뀌지 않았고, 비활성화 도중
            실패면 남은 것은 다음 회차가 적용한다.
    """
    mode = CurationMode(mode)  # 모르는 값은 ValueError — 호출 코드의 오류다
    clock = _utc_clock(clock)
    for name, value in (
        ("max_deactivations", max_deactivations),
        ("max_candidates", max_candidates),
    ):
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise ValueError(f"{name} must be a positive integer")
    if max_candidates < MIN_RATIO_SAMPLE:
        # 비율 검사가 영영 돌지 않는 설정이다 — 호출 코드의 오류다
        raise ValueError(f"max_candidates must be at least {MIN_RATIO_SAMPLE}")
    if question.kind is not QuestionKind.PREDICATE:
        # choice 의 reject 는 uncertain 과 같다 (01) — 비활성화의 근거가 되지 못한다
        raise ValueError("curation question must be a predicate")
    _expose_statuses(metrics, space)
    pass_id = str(uuid4())
    context: dict[str, object] = {
        LogField.MEMORY_SPACE: space,
        LogField.DECISION_USE: CURATION,
        LogField.QUESTION: question_ref,
        LogField.TASK_ID: pass_id,
        "curation_mode": str(mode),
    }
    if decision is not None:
        context[LogField.AGENT] = decision.agent
        if decision.provider.max_questions < MIN_RATIO_SAMPLE:
            log.warning(
                "memory curation reject ratio check is off, provider asks too few questions",
                **context,
                max_questions=decision.provider.max_questions,
                min_sample=MIN_RATIO_SAMPLE,
            )
    try:
        decisions, candidates, unavailable = await _judge(
            store,
            decision,
            space=space,
            description=description,
            question=question,
            question_ref=question_ref,
            keep_kinds=keep_kinds,
            limit=max_candidates,
            now=clock(),
            pass_id=pass_id,
            run=run,
        )
        bands = Counter(str(d.band) for d in decisions)
        if (
            len(decisions) >= MIN_RATIO_SAMPLE
            and bands[Band.REJECT] / len(decisions) > MAX_REJECT_RATIO
        ):
            log.error(
                "memory curation pass halted, reject ratio above limit",
                **context,
                **_band_fields(bands),
                limit=MAX_REJECT_RATIO,
            )
            _count_pass(metrics, space, STATUS_HALTED)
            return CurationResult(STATUS_HALTED, bands, unavailable, 0)
        deactivated = await run(
            _record_and_apply,
            store,
            space=space,
            question_ref=question_ref,
            judgments=[
                (e.entry_id, str(d.band), d.probability)
                for e, d in zip(candidates, decisions, strict=True)
            ],
            enforce=mode is CurationMode.ENFORCE,
            keep_kinds=keep_kinds,
            max_deactivations=max_deactivations,
            clock=clock,
            metrics=metrics,
        )
    except AaestroError as err:
        log.error("memory curation pass failed", **context, **{LogField.ERROR_CODE: err.code})
        _count_pass(metrics, space, STATUS_FAILED)
        raise
    log.info(
        "memory curation pass completed",
        **context,
        **_band_fields(bands),
        unavailable=unavailable,
        deactivated=deactivated,
    )
    _count_pass(metrics, space, STATUS_COMPLETED)
    return CurationResult(STATUS_COMPLETED, bands, unavailable, deactivated)


async def _judge(
    store: MemoryStore,
    decision: DecisionClient | None,
    *,
    space: str,
    description: str,
    question: Question,
    question_ref: str,
    keep_kinds: Sequence[MemoryKind],
    limit: int,
    now: datetime,
    pass_id: str,
    run: StoreRunner,
) -> tuple[list[Decision], tuple[MemoryEntry, ...], bool]:
    """후보를 묶음 한 요청에 묻는다 — ``(판정, 후보, unavailable)``. 모델 없으면 묻지 않는다."""
    if decision is None:
        return [], (), False
    candidates, corrected = await run(
        _candidates,
        store,
        space,
        question_ref,
        keep_kinds,
        min(limit, decision.provider.max_questions),
    )
    if not candidates:
        return [], (), False
    items = [_item(e, now=now, corrected=e.entry_id in corrected) for e in candidates]
    # 본문은 신뢰하지 않는 데이터다 — 자른 뒤 프레임워크 표기를 무력화한다
    contents = [defang(e.content[:MAX_CONTENT_CHARS]) for e in candidates]

    def build_for(count: int) -> Callable[[int], str]:
        def build(share: int) -> str:
            pairs = zip(items[:count], contents[:count], strict=True)
            memory = {
                str(i): {**item, "content": content[:share]}
                for i, (item, content) in enumerate(pairs, start=1)
            }
            return json.dumps({"space": description[:share], "memory": memory}, ensure_ascii=False)

        return build

    # 항목마다 고정 필드는 줄지 않는다 — 최소 본문 몫으로도 넘치면 최신 후보부터 다음 회차로 미룬다
    limit_chars = decision.provider.max_state_chars
    count = len(candidates)
    while count and len(build_for(count)(MIN_CONTENT_SHARE)) > limit_chars:
        count -= 1
    if not count:
        log.warning(
            "memory curation candidate does not fit the decision state limit",
            **{LogField.MEMORY_SPACE: space, LogField.QUESTION: question_ref},
            limit=limit_chars,
        )
        return [], (), False
    candidates = candidates[:count]

    try:
        decisions = await decision.decide(
            _fit(build_for(count), limit_chars),
            _per_memory(question, len(candidates)),
            task_id=pass_id,
            use=CURATION,
        )
    except AaestroError:
        # 사유 · 메트릭은 DecisionClient 가 남겼다 — 판정 없이 지나간다
        return [], (), True
    if decision.metrics is not None:
        for d in decisions:
            decision.metrics.counter("aaestro_decision_bands_total").labels(
                agent=decision.agent, use=CURATION, question=question.name, band=d.band
            ).inc()
    return decisions, candidates, False


def _candidates(
    store: MemoryStore,
    space: str,
    question_ref: str,
    keep_kinds: Sequence[MemoryKind],
    limit: int,
) -> tuple[tuple[MemoryEntry, ...], set[str]]:
    """후보와 그중 정정으로 대체된 id — worker 작업 하나."""
    candidates = store.curation_candidates(
        space, question_ref, exclude_kinds=keep_kinds, limit=limit
    )
    if not candidates:
        return (), set()
    return candidates, store.superseded(space, [e.entry_id for e in candidates])


def _record_and_apply(
    store: MemoryStore,
    *,
    space: str,
    question_ref: str,
    judgments: Sequence[tuple[str, str, float]],
    enforce: bool,
    keep_kinds: Sequence[MemoryKind],
    max_deactivations: int,
    clock: Callable[[], datetime],
    metrics: Metrics | None,
) -> int:
    """판정을 기록하고 ``enforce`` 면 저장된 reject 를 상한까지 비활성화한다 — worker 작업 하나."""
    store.record_judgments(space, question_ref, judgments, at=clock())
    if not enforce:
        return 0
    deactivated = 0
    for entry_id in store.pending_rejects(
        space, question_ref, exclude_kinds=keep_kinds, limit=max_deactivations
    ):
        store.tombstone(
            space,
            entry_id,
            op=TombstoneOp.DEACTIVATE,
            reason=DEACTIVATION_REASON,
            decided_by=f"{DECIDED_BY_PREFIX}{question_ref}",
            at=clock(),
        )
        deactivated += 1
        if metrics is not None:
            metrics.counter("aaestro_memory_curation_deactivations_total").labels(
                space=space_label(space)
            ).inc()
    return deactivated


def _item(entry: MemoryEntry, *, now: datetime, corrected: bool) -> dict[str, object]:
    return {
        "kind": str(entry.kind),
        "tags": [defang(t) for t in entry.tags],  # 태그도 출력 가능한 글이라 표기를 만들 수 있다
        "age_days": (now - entry.created_at).days,
        "importance": entry.importance,
        "corrected": corrected,
    }


def _per_memory(question: Question, count: int) -> list[Question]:
    # decision.uses.per_memory 와 같다 — memory 이미지에 decision.uses 가 없어 옮겨 적는다
    return [
        question.model_copy(update={"ask": f"{question.ask} (memory {i})"})
        for i in range(1, count + 1)
    ]


def _fit(build: Callable[[int], str], limit: int) -> str:
    # decision.uses._fit 과 같다 — 넘칠 때만 조각마다 같은 상한을 이분 탐색한다
    state = build(limit)
    if len(state) <= limit:
        return state
    low, high = 0, limit
    while high - low > 1:
        mid = (low + high) // 2
        if len(build(mid)) <= limit:
            low = mid
        else:
            high = mid
    return build(low)


def _band_fields(bands: Counter[str]) -> dict[str, int]:
    return {band.value: bands[band] for band in Band}


def _expose_statuses(metrics: Metrics | None, space: str) -> None:
    # increase() 는 첫 샘플을 보지 못한다 — 회차 시작에 상태 셋과 비활성화 수를 0 으로 세운다.
    # 같은 회차의 inc 가 첫 스크레이프 전에 오면 1 로 처음 나타날 수 있다 — 경보가 새 시계열도 본다
    if metrics is None:
        return
    label = space_label(space)
    passes = metrics.counter("aaestro_memory_curation_passes_total")
    for status in (STATUS_COMPLETED, STATUS_HALTED, STATUS_FAILED):
        passes.labels(space=label, status=status)
    metrics.counter("aaestro_memory_curation_deactivations_total").labels(space=label)


def _count_pass(metrics: Metrics | None, space: str, status: str) -> None:
    if metrics is not None:
        metrics.counter("aaestro_memory_curation_passes_total").labels(
            space=space_label(space), status=status
        ).inc()


@dataclass(frozen=True)
class CurationTarget:
    """One space the loop curates, with its memoryset policy and resolved question.

    정리 루프가 도는 space 하나 — ``question_ref`` 는 선언의 ``curation.question`` 그대로
    (버전 포함).
    """

    space: str
    description: str
    question: Question
    question_ref: str
    policy: CurationSpec


def _utc_clock(clock: Callable[[], datetime]) -> Callable[[], datetime]:
    """``clock`` 을 UTC 로 정규화한 시계 — 비활성화 기록과 유예 비교가 같은 형식으로 비교된다."""
    return lambda: aware_utc(clock())


def utc_now() -> datetime:
    """서비스 시계 — 비활성화 기록 · 유예 비교가 같은 UTC 문자열 형식을 쓴다."""
    return datetime.now(UTC)


STATUS_UNAVAILABLE: Final = "unavailable"
"""미리보기의 상태 — provider 가 없거나 답하지 못해 새 판정이 없다."""
STATUS_BELOW_TRIGGER: Final = "below_trigger"
"""미리보기의 상태 — 저장 항목 수가 trigger 이하라 실제 루프는 회차를 돌지 않는다."""


async def preview_curation_pass(
    store: MemoryStore,
    decision: DecisionClient | None,
    target: CurationTarget,
    *,
    clock: Callable[[], datetime] = utc_now,
    run: StoreRunner = run_inline,
) -> dict[str, Any]:
    """Show what one curation pass over ``target`` would judge and deactivate — writes nothing.

    회차 하나의 미리보기 (#1238). ``run_curation_pass`` 와 같은 후보 · 묶음 질문 (``_judge``) 을
    쓰되 판정 기록 · 비활성화 · 삭제 · 회차 메트릭을 남기지 않는다 — 결정 호출 자체의 메트릭은
    남는다 (실제 호출이다). ``would_deactivate`` 는 enforce 였다면 비활성화될 항목이다: 저장된
    pending reject 와 이번 새 reject (판정 순) 를 회차 상한까지, 넘는 수는 ``deferred``. 비율 정지
    조건에 걸리면 ``halted``, 항목 수가 ``trigger_entries`` 이하면 ``below_trigger`` 이고 둘 다
    실제 루프처럼 아무것도 넣지 않는다 (저장된 reject 도). 운영자가 비활성화 · 복원한 항목은 뺀다.
    응답에 기억 본문은 싣지 않는다.

    Raises:
        AaestroError: 저장소 실패 (``MEM_00x``) — 결정 모델 실패는 ``unavailable`` 이다.
    """
    policy = target.policy
    space, ref = target.space, target.question_ref
    now = _utc_clock(clock)()
    decisions, candidates, unavailable = await _judge(
        store,
        decision,
        space=space,
        description=target.description,
        question=target.question,
        question_ref=ref,
        keep_kinds=policy.keep_kinds,
        limit=DEFAULT_MAX_CANDIDATES,
        now=now,
        pass_id=str(uuid4()),
        run=run,
    )
    rejects = sum(d.band == Band.REJECT for d in decisions)
    halted = len(decisions) >= MIN_RATIO_SAMPLE and rejects / len(decisions) > MAX_REJECT_RATIO
    new_rejects = [
        e.entry_id for e, d in zip(candidates, decisions, strict=True) if d.band == Band.REJECT
    ]
    stored, pending, still_new = await run(
        _preview_reads, store, space, ref, policy.keep_kinds, new_rejects
    )
    below_trigger = stored <= policy.trigger_entries
    # 실제 루프는 trigger 이하면 회차를 돌지 않고, 정지하면 저장된 reject 도 적용하지 않는다.
    would = [] if below_trigger or halted else [*pending, *still_new]
    if below_trigger:
        status = STATUS_BELOW_TRIGGER
    elif decision is None or unavailable:
        status = STATUS_UNAVAILABLE
    else:
        status = STATUS_HALTED if halted else STATUS_COMPLETED
    return {
        "space": space,
        "question": ref,
        "status": status,
        "trigger_entries": policy.trigger_entries,
        "stored_entries": stored,
        "max_tombstones_per_pass": policy.max_tombstones_per_pass,
        "reject_ratio_limit": MAX_REJECT_RATIO,
        "min_ratio_sample": MIN_RATIO_SAMPLE,
        "judgments": [
            {
                "entry_id": e.entry_id,
                "kind": str(e.kind),
                "age_days": (now - e.created_at).days,
                "band": str(d.band),
                "probability": d.probability,
            }
            for e, d in zip(candidates, decisions, strict=True)
        ],
        "would_deactivate": would[: policy.max_tombstones_per_pass],
        "deferred": max(0, len(would) - policy.max_tombstones_per_pass),
    }


def _preview_reads(
    store: MemoryStore,
    space: str,
    question_ref: str,
    keep_kinds: Sequence[MemoryKind],
    new_rejects: Sequence[str],
) -> tuple[int, tuple[str, ...], list[str]]:
    """저장 항목 수 · 저장된 pending reject 전부 · 실제 회차도 적용할 새 reject — 읽기만 한다.

    새 reject 는 provider 를 기다리기 전의 후보다 — 그 사이 바뀐 것을 한 worker 작업 안에서 거른다.
    운영자가 손댄 (비활성화 · 복원 기록이 있는) 항목과 같은 질문으로 이미 판정이 저장된 항목
    (같은 대상의 실제 회차가 기록 — reject 면 pending 에 이미 있고 act 면 적용되지 않는다),
    그 사이 지워진 항목은 실제 적용 (``pending_rejects``) 이 다루지 않으므로 뺀다.
    """
    stored = store.count_space(space)
    # pending reject 는 저장 항목보다 많을 수 없다 — 항목 수가 곧 전부를 읽는 상한이다
    pending = (
        store.pending_rejects(space, question_ref, exclude_kinds=keep_kinds, limit=stored)
        if stored
        else ()
    )
    dropped = store.tombstoned(space, new_rejects) | store.judged(space, question_ref, new_rejects)
    present = {
        entry_id for entry_id, entry in store.get_many(new_rejects).items() if entry.space == space
    }
    return stored, pending, [i for i in new_rejects if i in present and i not in dropped]


async def curation_loop(
    targets: Sequence[CurationTarget],
    *,
    store: MemoryStore,
    decision: DecisionClient | None,
    mode: CurationMode,
    interval_s: float,
    forget: Callable[[str, str], None],
    run: StoreRunner = run_inline,
    clock: Callable[[], datetime] = utc_now,
    metrics: Metrics | None = None,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> None:
    """Curate every target every ``interval_s`` until cancelled.

    ``interval_s`` 마다 ``curate_once`` 를 부른다 — 끝나지 않는다 (취소로 멈춘다).
    shortcut: 대상 · 정책은 기동 때 한 번 정한다, 선언을 바꾸면 재시작해야 반영된다.
    """
    while True:
        await sleep(interval_s)
        await curate_once(
            targets,
            store=store,
            decision=decision,
            mode=mode,
            forget=forget,
            run=run,
            clock=clock,
            metrics=metrics,
        )


async def curate_once(
    targets: Sequence[CurationTarget],
    *,
    store: MemoryStore,
    decision: DecisionClient | None,
    mode: CurationMode,
    forget: Callable[[str, str], None],
    run: StoreRunner = run_inline,
    clock: Callable[[], datetime] = utc_now,
    metrics: Metrics | None = None,
) -> None:
    """One sweep: for each space in turn, a pass (over the trigger) then, in enforce, the purge.

    space 를 하나씩 **직렬로** 돈다 — 같은 space 의 회차가 겹치지 않게 (``run_curation_pass``).
    회차는 저장 항목 수가 ``trigger_entries`` 를 넘을 때만 (09 Curation 2), 유예 뒤 삭제는
    ``enforce`` 에서 항목 수와 무관하게 돈다. space 하나의 실패는 WARN 으로 남기고 다음 space 로
    간다 — 취소는 그대로 올라간다.
    """
    clock = _utc_clock(clock)
    for target in targets:
        policy = target.policy
        try:
            if await run(store.count_space, target.space) > policy.trigger_entries:
                await run_curation_pass(
                    store,
                    decision,
                    space=target.space,
                    description=target.description,
                    question=target.question,
                    question_ref=target.question_ref,
                    keep_kinds=policy.keep_kinds,
                    max_deactivations=policy.max_tombstones_per_pass,
                    mode=mode,
                    clock=clock,
                    metrics=metrics,
                    run=run,
                )
            if mode is CurationMode.ENFORCE:
                await run(
                    purge_expired,
                    store,
                    target.space,
                    grace_days=policy.grace_days,
                    keep_kinds=policy.keep_kinds,
                    limit=policy.max_tombstones_per_pass,
                    now=clock(),
                    forget=forget,
                )
        except Exception as err:  # noqa: BLE001 — space 하나의 실패가 다음 space 를 막지 않는다
            code = err.code if isinstance(err, AaestroError) else None
            log.warning(
                "memory curation space skipped after failure",
                **{
                    LogField.MEMORY_SPACE: target.space,
                    LogField.DECISION_USE: CURATION,
                    LogField.ERROR_CODE: code,
                },
                exc_info=err,
            )


def purge_expired(
    store: MemoryStore,
    space: str,
    *,
    grace_days: int,
    keep_kinds: Sequence[MemoryKind],
    limit: int,
    now: datetime,
    forget: Callable[[str, str], None],
) -> int:
    """Delete entries curation deactivated more than ``grace_days`` ago — one worker job.

    정리가 비활성화했고 (마지막 기록) 유예가 지난 항목을 지운다 — 판정 · 비활성화 기록과 색인까지.
    운영자 비활성화 · 복원 · 유예 안 · 같은 space 의 저장된 항목을 대체 중인 항목과 지금의 보호 kind
    (``keep_kinds``) 항목은 남는다
    (``MemoryStore.curation_purgeable``). 조회와 삭제가 한 worker 작업이라 그 사이 HTTP 의 복원이
    끼지 않는다 (같은 프로세스 안).
    """
    ids = store.curation_purgeable(
        space,
        decided_by_prefix=DECIDED_BY_PREFIX,
        before=aware_utc(now) - timedelta(days=grace_days),
        exclude_kinds=keep_kinds,
        limit=limit,
    )
    if not ids:
        return 0
    removed = store.purge(ids)
    for entry_id in ids:
        forget(space, entry_id)
    log.info(
        "memory curation purged deactivated entries",
        **{LogField.MEMORY_SPACE: space, LogField.DECISION_USE: CURATION},
        purged=removed,
        grace_days=grace_days,
    )
    return removed


__all__ = [
    "CURATION",
    "DECIDED_BY_PREFIX",
    "CurationMode",
    "CurationResult",
    "CurationTarget",
    "StoreRunner",
    "curate_once",
    "curation_loop",
    "preview_curation_pass",
    "purge_expired",
    "run_curation_pass",
    "run_inline",
    "utc_now",
]
