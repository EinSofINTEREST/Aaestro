"""Running tasks across an agent's replicas — list, steer by ref, read steer records (#936).

한 에이전트의 진행 중 실행을 그 에이전트의 모든 레플리카에 물어 합치고, ref 로 지목한 실행을 가진
레플리카 하나에 개입 (steer) 을 전달하고, 개입 기록을 찾는다. 상태를 쥐지 않는다 — 매번 레플리카에
묻는다 (ref 는 agentd 가 실행마다 발급하는 값이라 레플리카 사이에 겹치지 않는다).

한 레플리카의 실패가 전체를 실패시키지 않는다: 답하지 못한 곳은 ``unreachable``, 이 경로를 모르는
옛 agentd (코드 없는 404) 는 ``agentd_outdated`` 로 결과에 실린다 — 호출자가 "없음" 과 "모름" 을
가른다.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, TypeVar

import structlog
from pydantic import BaseModel, ConfigDict

from aaestro.core.agent import SteerRecord, TaskProgress, steer_issuer_problem
from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.core.identifiers import identifier_problem
from aaestro.core.manifest import NAME_PATTERN
from aaestro.runtime.control import NO_ROUTE, NOT_A_SEGMENT, is_path_segment
from aaestro.runtime.lifecycle import AgentState

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from aaestro.runtime.control import ControlClient
    from aaestro.runtime.launcher import AgentLauncher, LaunchedAgent

REPLICA_QUERY_TIMEOUT_S = 3.0
"""레플리카 하나에 묻는 상한 — 한 곳이 멈춰도 fan-out 전체가 이 안에 끝난다."""

T = TypeVar("T")

log = structlog.get_logger(__name__)


class ReplicaRef(BaseModel):
    """A replica that could not answer — 오류 문자열 · 값은 싣지 않는다 (코드만)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    deployment_id: str
    replica: int
    error_code: str | None = None


class ReplicaTask(TaskProgress):
    """A running task and the replica that runs it."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    deployment_id: str
    replica: int


class TaskListing(BaseModel):
    """Running tasks merged across replicas, and the replicas that did not answer."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    tasks: list[ReplicaTask]
    unreachable: list[ReplicaRef]
    agentd_outdated: list[ReplicaRef]


class TaskSteerReceipt(BaseModel):
    """Where a steer went — ``supported`` False 면 그 실행기가 steer 를 모른다 (대기되지 않았다)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    task_id: str | None
    """agentd 가 답한 값 — 식별자 규칙을 지나지 못하면 None (받은 값은 싣지 않는다)."""
    deployment_id: str
    replica: int
    supported: bool


class SteerRecordLookup(BaseModel):
    """A steer record and where it was found.

    ``record`` 가 None 이면 답한 레플리카에는 없었고 일부가 답하지 못했다 (``unreachable`` ·
    ``agentd_outdated``) — "없음" 이 아니라 "모름" 이다.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    record: SteerRecord | None
    deployment_id: str | None = None
    replica: int | None = None
    unreachable: list[ReplicaRef]
    agentd_outdated: list[ReplicaRef]


class ReplicaTasks:
    """Asks every replica of an agent about its running tasks.

    에이전트의 모든 레플리카에 진행 중 실행을 묻는다 (``DirectDispatcher`` 와 같은 결 —
    launcher 만 쥔다).
    """

    def __init__(self, launcher: AgentLauncher) -> None:
        self._launcher = launcher

    def deployed(self) -> list[tuple[str, str]]:
        """(배포, 에이전트) 쌍마다 하나 — 같은 에이전트를 여러 배포가 띄워도 배포마다 따로 묻게."""
        return sorted({(dep, name) for dep, name, _ in self._launcher.launched})

    async def list_tasks(self, agent: str, *, deployment: str | None = None) -> TaskListing:
        """List the agent's running tasks across its replicas.

        모든 레플리카에 동시에 묻고 합칩니다. 한 곳의 실패는 ``unreachable`` ·
        ``agentd_outdated`` 로 남고 나머지 결과는 돌아옵니다.

        Raises:
            AaestroError: ``VAL_002`` for a malformed agent name; ``NF_001`` if the agent has no
                live replica here (or none in the named deployment); ``RT_010`` if several
                deployments run it and none is named.
        """
        answers = await self._ask(agent, deployment, lambda client: client.tasks())
        return _listing(answers)

    async def steer(
        self,
        agent: str,
        ref: str,
        text: str,
        *,
        by: str,
        steer_id: str,
        deployment: str | None = None,
    ) -> TaskSteerReceipt:
        """Forward an operator instruction to the replica running ``ref``.

        ref 를 가진 레플리카를 fan-out 조회로 찾아 그 하나에만 보냅니다. 접수이지 반영이 아닙니다 —
        결말은 ``steer_record`` 로 봅니다. 재시도하지 않습니다 (``ControlClient.steer_task``).

        Raises:
            AaestroError: ``VAL_002`` for a malformed ``ref`` or ``steer_id``; ``NF_001`` if no
                replica that answered runs ``ref`` (``details`` 에 답하지 못한 레플리카 수);
                as ``list_tasks`` for the agent; the agent's refusals via ``ControlClient``.
        """
        _require_identifier("ref", ref)
        _require_identifier("steer_id", steer_id)
        issuer = steer_issuer_problem(by)
        if issuer is not None:
            # 로그 줄 위조를 막는다 — control plane 과 같은 규칙, 값은 싣지 않는다
            raise AaestroError(
                category=ErrorCategory.VALIDATION,
                code=ErrorCode.VAL_002,
                message="steer issuer is malformed",
                details={"field": "by", "reason": str(issuer)},
            )
        answers = await self._ask(agent, deployment, lambda client: client.tasks())
        found = next(
            (
                (launched, item)
                for launched, answer in answers
                if not isinstance(answer, AaestroError)
                for item in answer
                if item.ref == ref
            ),
            None,
        )
        if found is None:
            listing = _listing(answers)
            raise AaestroError(
                category=ErrorCategory.NOT_FOUND,
                code=ErrorCode.NF_001,
                message="no replica runs a task with this ref",
                agent=agent,
                details={
                    "unreachable": len(listing.unreachable),
                    "agentd_outdated": len(listing.agentd_outdated),
                },
            )
        launched, item = found
        # agentd 본문의 값이다 — 식별자 규칙을 지날 때만 로그 · 결과에 싣는다
        task_id = item.task_id if identifier_problem(item.task_id) is None else None
        target = {
            "agent": agent,
            **({"task_id": task_id} if task_id is not None else {}),
            "deployment_id": launched.deployment,
            "replica": launched.replica,
            "ref": ref,
            "steer_id": steer_id,
            "steered_by": by,
            "text_chars": len(text),
        }
        try:
            supported = await launched.client.steer_task(ref, text, by=by, steer_id=steer_id)
        except AaestroError as err:
            # 대상은 여기서 확정된다 — 거절돼도 어느 레플리카였는지 남긴다 (메시지 · details 없이)
            log.warning("steer refused by agent", error_code=str(err.code), **target)
            raise
        log.info("steer forwarded to agent", supported=supported, **target)
        return TaskSteerReceipt(
            task_id=task_id,
            deployment_id=launched.deployment,
            replica=launched.replica,
            supported=supported,
        )

    async def steer_record(
        self, agent: str, steer_id: str, *, deployment: str | None = None
    ) -> SteerRecordLookup:
        """Find an identified steer's record on the agent's replicas.

        모든 레플리카에 동시에 묻습니다. 일부가 답하지 못해 찾지 못하면 ``record=None`` 으로
        돌려줍니다 — 모두 답했는데 없을 때만 ``NF_001`` 입니다.

        Raises:
            AaestroError: ``VAL_002`` for a malformed ``steer_id``; ``NF_001`` if every replica
                answered and none has the record; as ``list_tasks`` for the agent.
        """
        _require_identifier("steer_id", steer_id)
        answers = await self._ask(agent, deployment, lambda client: client.steer_record(steer_id))
        unreachable: list[ReplicaRef] = []
        outdated: list[ReplicaRef] = []
        for launched, answer in answers:
            if not isinstance(answer, AaestroError):
                return SteerRecordLookup(
                    record=answer,
                    deployment_id=launched.deployment,
                    replica=launched.replica,
                    unreachable=[],
                    agentd_outdated=[],
                )
            if answer.code == ErrorCode.NF_001 and answer.details.get("kind") != NO_ROUTE:
                continue  # 답했다 — 이 레플리카에는 없다
            (outdated if _is_outdated(answer) else unreachable).append(_ref(launched, answer))
        if not unreachable and not outdated:
            raise AaestroError(
                category=ErrorCategory.NOT_FOUND,
                code=ErrorCode.NF_001,
                message="no steer record for this id",
                agent=agent,
            )
        return SteerRecordLookup(record=None, unreachable=unreachable, agentd_outdated=outdated)

    async def _ask(
        self,
        agent: str,
        deployment: str | None,
        call: Callable[[ControlClient], Awaitable[T]],
    ) -> list[tuple[LaunchedAgent, T | AaestroError]]:
        """대상 레플리카 전부에 동시에 묻는다 — 레플리카마다 답 또는 그 실패 (상한 초과 포함)."""
        replicas = self._targets(agent, deployment)

        async def one(launched: LaunchedAgent) -> T | AaestroError:
            try:
                async with asyncio.timeout(REPLICA_QUERY_TIMEOUT_S):
                    return await call(launched.client)
            except AaestroError as err:
                return err
            except TimeoutError:
                return AaestroError(
                    category=ErrorCategory.TIMEOUT,
                    code=ErrorCode.NET_002,
                    message="replica did not answer in time",
                    agent=agent,
                    retryable=True,
                )
            except Exception as err:  # noqa: BLE001 — 한 레플리카의 결함이 fan-out 전체를 실패시키지 않게
                log.warning(
                    "replica task query failed unexpectedly",
                    agent=agent,
                    deployment_id=launched.deployment,
                    replica=launched.replica,
                    error_code=ErrorCode.INTERNAL_001,
                    exception_type=type(err).__name__,
                )
                return AaestroError(
                    category=ErrorCategory.INTERNAL,
                    code=ErrorCode.INTERNAL_001,
                    message="replica query failed",
                    agent=agent,
                )

        # 레플리카마다 실패를 값으로 접는다 — TaskGroup 을 깨는 것은 취소 (BaseException) 뿐이다
        async with asyncio.TaskGroup() as group:
            pending = [group.create_task(one(launched)) for launched in replicas]
        return [(launched, task.result()) for launched, task in zip(replicas, pending, strict=True)]

    def _targets(self, agent: str, deployment: str | None) -> list[LaunchedAgent]:
        """물을 레플리카 — 배포 지목 규칙은 direct 경로와 같다. 제거 실패로 남은 STOPPED 는 뺀다."""
        if not NAME_PATTERN.fullmatch(agent):
            # 경로의 값은 호출자가 고른 문자열이다 — 싣지 않는다
            raise AaestroError(
                category=ErrorCategory.VALIDATION,
                code=ErrorCode.VAL_002,
                message="invalid agent name",
                details={"field": "name"},
            )
        # RT_010 규칙은 launcher 의 것 하나를 쓴다 — 라우팅과 갈라지지 않게
        deployment = self._launcher.single_deployment(agent, deployment)
        replicas = [
            r
            for r in self._launcher.replicas_of(agent, deployment=deployment)
            if r.lifecycle.state is not AgentState.STOPPED
        ]
        if not replicas:
            # 지목한 배포 id 는 호출자 문자열이다 — 싣지 않는다
            raise AaestroError(
                category=ErrorCategory.NOT_FOUND,
                code=ErrorCode.NF_001,
                message="agent is not deployed",
                agent=agent,
            )
        return replicas


def _listing(answers: list[tuple[LaunchedAgent, list[TaskProgress] | AaestroError]]) -> TaskListing:
    """레플리카별 답을 합친다 — 실패는 outdated · unreachable 로 가른다."""
    tasks: list[ReplicaTask] = []
    unreachable: list[ReplicaRef] = []
    outdated: list[ReplicaRef] = []
    for launched, answer in answers:
        if isinstance(answer, AaestroError):
            (outdated if _is_outdated(answer) else unreachable).append(_ref(launched, answer))
            continue
        tasks.extend(
            ReplicaTask(
                **item.model_dump(), deployment_id=launched.deployment, replica=launched.replica
            )
            for item in answer
        )
    return TaskListing(tasks=tasks, unreachable=unreachable, agentd_outdated=outdated)


def _is_outdated(err: AaestroError) -> bool:
    """코드 없는 404 — 이 경로를 모르는 옛 agentd."""
    return err.code == ErrorCode.NF_001 and err.details.get("kind") == NO_ROUTE


def _ref(launched: LaunchedAgent, err: AaestroError) -> ReplicaRef:
    return ReplicaRef(
        deployment_id=launched.deployment, replica=launched.replica, error_code=str(err.code)
    )


def _require_identifier(field: str, value: str) -> None:
    """식별자 규칙 (core.identifiers) 으로 거른다 — 값은 싣지 않는다.

    한 경로 segment 로 라우팅될 수 없는 값 (``control.is_path_segment``) 도 — 레플리카마다 거절돼
    모두 답하지 못한 것으로 보이지 않게 묻기 전에 거른다.
    """
    problem = identifier_problem(value)
    reason = NOT_A_SEGMENT if not is_path_segment(value) else problem.value if problem else None
    if reason is not None:
        raise AaestroError(
            category=ErrorCategory.VALIDATION,
            code=ErrorCode.VAL_002,
            message="task identifier is malformed",
            details={"field": field, "reason": reason},
        )
