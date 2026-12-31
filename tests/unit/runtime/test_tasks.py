"""Unit tests for runtime/tasks.py — 레플리카 fan-out (#936)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

import pytest
from structlog.testing import capture_logs

from aaestro.core.agent import SteerRecord, SteerState, TaskProgress, TaskSource
from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.runtime import tasks as tasks_module
from aaestro.runtime.control import NO_ROUTE
from aaestro.runtime.lifecycle import AgentState
from aaestro.runtime.tasks import ReplicaTasks
from tests.fixtures.keys import ECHO

NOW = datetime(2026, 12, 10, tzinfo=UTC)


def progress(ref: str, task_id: str = "t-1") -> TaskProgress:
    return TaskProgress(
        ref=ref,
        task_id=task_id,
        source=TaskSource.GRAPH,
        run_id="run-1",
        started_at=NOW,
        steerable=True,
    )


def record(steer_id: str) -> SteerRecord:
    return SteerRecord(
        steer_id=steer_id, task_id="t-1", state=SteerState.QUEUED, text_chars=3, queued_at=NOW
    )


class FakeClient:
    """ControlClient 대역 — 진행 중 태스크 · 개입 기록을 스크립트한다."""

    def __init__(
        self,
        running: list[TaskProgress] | None = None,
        *,
        failure: AaestroError | None = None,
        hang: bool = False,
        crash: bool = False,
        steer_failure: AaestroError | None = None,
        records: dict[str, SteerRecord] | None = None,
        release: asyncio.Event | None = None,
    ) -> None:
        self.running = running or []
        self.failure = failure
        self.hang = hang
        self.crash = crash
        self.steer_failure = steer_failure
        self.records = records or {}
        self.steers: list[tuple[str, str, str, str]] = []
        self.release = release or asyncio.Event()
        self.entered = asyncio.Event()
        self.cancelled = False

    async def _gate(self) -> None:
        self.entered.set()
        if self.hang:
            try:
                await self.release.wait()
            except asyncio.CancelledError:
                self.cancelled = True
                raise
        if self.crash:
            raise RuntimeError("secret detail")
        if self.failure is not None:
            raise self.failure

    async def tasks(self) -> list[TaskProgress]:
        await self._gate()
        return self.running

    async def steer_task(self, ref, text, *, by, steer_id) -> bool:
        self.steers.append((ref, text, by, steer_id))
        if self.steer_failure is not None:
            raise self.steer_failure
        return True

    async def steer_record(self, steer_id) -> SteerRecord:
        await self._gate()
        if steer_id not in self.records:
            raise _not_found()
        return self.records[steer_id]


def _not_found(*, codeless: bool = False) -> AaestroError:
    return AaestroError(
        category=ErrorCategory.NOT_FOUND,
        code=ErrorCode.NF_001,
        message="not found",
        details={"kind": NO_ROUTE} if codeless else {},
    )


def _unhealthy() -> AaestroError:
    return AaestroError(category=ErrorCategory.RUNTIME, code=ErrorCode.RT_002, message="bad body")


async def _echo(*deployments: str, replicas: int = 1):
    from aaestro.runtime.docker.engine import DockerEngine
    from aaestro.runtime.launcher import AgentLauncher
    from tests.fixtures.fake_docker import FakeDockerClient
    from tests.unit.runtime.test_replicas import manifest

    launcher = AgentLauncher(engine=DockerEngine(client=FakeDockerClient()))
    for deployment in deployments:
        for replica in range(replicas):
            await launcher.start(manifest(), replica=replica, deployment=deployment)
    return launcher


async def _with_clients(*clients: FakeClient):
    """한 배포에 레플리카 len(clients) 개 — 차례로 대역 클라이언트를 끼운다."""
    launcher = await _echo("dep-a", replicas=len(clients))
    for launched, client in zip(launcher.replicas_of(ECHO), clients, strict=True):
        launched.client = client  # type: ignore[assignment]
    return launcher


async def test_list_tasks_merges_both_replicas():
    first = FakeClient([progress("r-a", "t-1")])
    second = FakeClient([progress("r-b", "t-2"), progress("r-c", "t-3")])
    listing = await ReplicaTasks(await _with_clients(first, second)).list_tasks(ECHO)

    assert [(t.ref, t.deployment_id, t.replica) for t in listing.tasks] == [
        ("r-a", "dep-a", 0),
        ("r-b", "dep-a", 1),
        ("r-c", "dep-a", 1),
    ]
    assert listing.unreachable == []
    assert listing.agentd_outdated == []


async def test_list_tasks_sorts_failures_and_keeps_the_rest(monkeypatch):
    monkeypatch.setattr(tasks_module, "REPLICA_QUERY_TIMEOUT_S", 0.01)
    clients = (
        FakeClient([progress("r-a")]),
        FakeClient(hang=True),
        FakeClient(failure=_not_found(codeless=True)),
        FakeClient(failure=_unhealthy()),
    )
    listing = await ReplicaTasks(await _with_clients(*clients)).list_tasks(ECHO)

    assert [t.ref for t in listing.tasks] == ["r-a"]
    assert [(r.replica, r.error_code) for r in listing.unreachable] == [
        (1, "NET_002"),
        (3, "RT_002"),
    ]
    assert [r.replica for r in listing.agentd_outdated] == [2]


async def test_steer_posts_only_to_the_replica_running_the_ref():
    first = FakeClient([progress("r-a", "t-1")])
    second = FakeClient([progress("r-b", "t-2")])
    tasks = ReplicaTasks(await _with_clients(first, second))

    with capture_logs() as logs:
        receipt = await tasks.steer(ECHO, "r-b", "turn left", by="ops", steer_id="s-1")

    assert (receipt.task_id, receipt.deployment_id, receipt.replica) == ("t-2", "dep-a", 1)
    assert receipt.supported is True
    assert first.steers == []
    assert second.steers == [("r-b", "turn left", "ops", "s-1")]
    line = next(entry for entry in logs if entry["event"] == "steer forwarded to agent")
    assert line["text_chars"] == len("turn left")
    assert "turn left" not in repr(line)


async def test_steer_unknown_ref_is_nf_001_with_counts():
    clients = (FakeClient([progress("r-a")]), FakeClient(failure=_unhealthy()))
    tasks = ReplicaTasks(await _with_clients(*clients))

    with pytest.raises(AaestroError) as caught:
        await tasks.steer(ECHO, "r-zzz", "x", by="ops", steer_id="s-1")

    assert caught.value.code == ErrorCode.NF_001
    assert caught.value.details == {"unreachable": 1, "agentd_outdated": 0}
    assert clients[0].steers == []


async def test_steer_malformed_steer_id_is_val_002_without_the_value():
    tasks = ReplicaTasks(await _with_clients(FakeClient()))

    with pytest.raises(AaestroError) as caught:
        await tasks.steer(ECHO, "r-a", "x", by="ops", steer_id="bad\nid")

    assert caught.value.code == ErrorCode.VAL_002
    assert caught.value.details["field"] == "steer_id"
    assert "bad" not in str(caught.value)


async def test_steer_record_finds_the_owning_replica():
    clients = (FakeClient(), FakeClient(records={"s-1": record("s-1")}))
    lookup = await ReplicaTasks(await _with_clients(*clients)).steer_record(ECHO, "s-1")

    assert lookup.record is not None
    assert (lookup.deployment_id, lookup.replica) == ("dep-a", 1)


async def test_steer_record_missing_everywhere_is_nf_001():
    tasks = ReplicaTasks(await _with_clients(FakeClient(), FakeClient()))

    with pytest.raises(AaestroError) as caught:
        await tasks.steer_record(ECHO, "s-1")

    assert caught.value.code == ErrorCode.NF_001


async def test_steer_record_unknown_when_a_replica_did_not_answer():
    clients = (FakeClient(), FakeClient(failure=_not_found(codeless=True)))
    lookup = await ReplicaTasks(await _with_clients(*clients)).steer_record(ECHO, "s-1")

    assert lookup.record is None
    assert [r.replica for r in lookup.agentd_outdated] == [1]


async def test_several_deployments_need_a_selector():
    tasks = ReplicaTasks(await _echo("dep-a", "dep-b"))

    with pytest.raises(AaestroError) as caught:
        await tasks.list_tasks(ECHO)

    assert caught.value.code == ErrorCode.RT_010
    assert caught.value.details["deployments"] == ["dep-a", "dep-b"]


async def test_selector_asks_only_that_deployment():
    launcher = await _echo("dep-a", "dep-b")
    for launched in launcher.replicas_of(ECHO):
        launched.client = FakeClient([progress(f"r-{launched.deployment}")])  # type: ignore[assignment]

    listing = await ReplicaTasks(launcher).list_tasks(ECHO, deployment="dep-b")

    assert [(t.ref, t.deployment_id) for t in listing.tasks] == [("r-dep-b", "dep-b")]


@pytest.mark.parametrize("deployment", [None, "dep-other"])
async def test_undeployed_agent_is_nf_001(deployment):
    tasks = ReplicaTasks(await _echo("dep-a"))

    with pytest.raises(AaestroError) as caught:
        await tasks.list_tasks("nobody" if deployment is None else ECHO, deployment=deployment)

    assert caught.value.code == ErrorCode.NF_001


async def test_malformed_agent_name_is_val_002():
    with pytest.raises(AaestroError) as caught:
        await ReplicaTasks(await _echo("dep-a")).list_tasks("Not A Name")

    assert caught.value.code == ErrorCode.VAL_002
    assert caught.value.details == {"field": "name"}


async def test_stopped_replicas_are_not_asked():
    stopped, live = FakeClient(failure=_unhealthy()), FakeClient([progress("r-b")])
    launcher = await _with_clients(stopped, live)
    launcher.replicas_of(ECHO)[0].lifecycle.state = AgentState.STOPPED

    listing = await ReplicaTasks(launcher).list_tasks(ECHO)

    assert [t.ref for t in listing.tasks] == ["r-b"]
    assert listing.unreachable == []


async def test_unexpected_replica_failure_is_internal_001_and_the_rest_returns():
    clients = (FakeClient(crash=True), FakeClient([progress("r-b")]))

    with capture_logs() as logs:
        listing = await ReplicaTasks(await _with_clients(*clients)).list_tasks(ECHO)

    assert [t.ref for t in listing.tasks] == ["r-b"]
    assert [(r.replica, r.error_code) for r in listing.unreachable] == [(0, "INTERNAL_001")]
    assert "secret detail" not in repr(logs)
    assert any(entry.get("exception_type") == "RuntimeError" for entry in logs)


async def test_outer_cancellation_propagates():
    client = FakeClient(hang=True)
    task = asyncio.create_task(ReplicaTasks(await _with_clients(client)).list_tasks(ECHO))
    await client.entered.wait()

    with capture_logs() as logs:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    # 취소가 레플리카 조회에 닿았고, 실패로 접혀 (INTERNAL_001 WARN) 삼켜지지 않았다
    assert client.cancelled
    assert not any(entry["log_level"] == "warning" for entry in logs)


async def test_replicas_are_asked_in_parallel(monkeypatch):
    """둘이 모두 요청에 들어와야 풀린다 — 순차면 첫 조회가 둘째를 기다리며 막힌다."""
    monkeypatch.setattr(tasks_module, "REPLICA_QUERY_TIMEOUT_S", 30.0)
    release = asyncio.Event()
    clients = (
        FakeClient([progress("r-a")], hang=True, release=release),
        FakeClient([progress("r-b")], hang=True, release=release),
    )
    tasks = ReplicaTasks(await _with_clients(*clients))

    async def open_when_both_entered() -> None:
        await clients[0].entered.wait()
        await clients[1].entered.wait()
        release.set()

    async with asyncio.timeout(5), asyncio.TaskGroup() as group:
        group.create_task(open_when_both_entered())
        listing = group.create_task(tasks.list_tasks(ECHO))

    assert [t.ref for t in listing.result().tasks] == ["r-a", "r-b"]


async def test_steer_task_nf_001_after_lookup_is_raised_as_is():
    gone = _not_found()
    client = FakeClient([progress("r-a")], steer_failure=gone)

    with pytest.raises(AaestroError) as caught:
        await ReplicaTasks(await _with_clients(client)).steer(
            ECHO, "r-a", "x", by="ops", steer_id="s-1"
        )

    assert caught.value is gone


async def test_steer_untrusted_task_id_is_left_out_of_log_and_receipt():
    client = FakeClient([progress("r-a", task_id="forged\nline " + "x" * 300)])

    with capture_logs() as logs:
        receipt = await ReplicaTasks(await _with_clients(client)).steer(
            ECHO, "r-a", "x", by="ops", steer_id="s-1"
        )

    assert receipt.task_id is None
    line = next(entry for entry in logs if entry["event"] == "steer forwarded to agent")
    assert "task_id" not in line
    assert "forged" not in repr(logs)


async def test_steer_malformed_issuer_is_val_002_before_post():
    client = FakeClient([progress("r-a")])

    with pytest.raises(AaestroError) as caught:
        await ReplicaTasks(await _with_clients(client)).steer(
            ECHO, "r-a", "x", by="ops\nforged", steer_id="s-1"
        )

    assert caught.value.code == ErrorCode.VAL_002
    assert caught.value.details["field"] == "by"
    assert "forged" not in str(caught.value) + repr(caught.value.details)
    assert client.steers == []


async def test_steer_record_found_while_another_replica_hangs(monkeypatch):
    monkeypatch.setattr(tasks_module, "REPLICA_QUERY_TIMEOUT_S", 0.01)
    clients = (FakeClient(records={"s-1": record("s-1")}), FakeClient(hang=True))
    lookup = await ReplicaTasks(await _with_clients(*clients)).steer_record(ECHO, "s-1")

    assert lookup.record is not None
    assert lookup.replica == 0


@pytest.mark.parametrize("value", [".", "..", "a/b"])
async def test_non_segment_ids_are_refused_before_any_replica_is_asked(value):
    client = FakeClient([progress("r-a")], records={value: record("s-1")})
    tasks = ReplicaTasks(await _with_clients(client))

    for call in (
        tasks.steer_record(ECHO, value),
        tasks.steer(ECHO, value, "x", by="ops", steer_id="s-1"),
        tasks.steer(ECHO, "r-a", "x", by="ops", steer_id=value),
    ):
        with pytest.raises(AaestroError) as caught:
            await call
        assert caught.value.details["reason"] == "not_a_segment"
    assert client.steers == []


# --- 깨진 식별자를 낸 레플리카는 unreachable 로 들고 나머지 결과는 남는다 ---------------------


async def _real_client_replica(launcher, index: int, payload: dict) -> None:
    """레플리카 하나에 실제 ControlClient (MockTransport) 를 끼운다 — 검증 배선까지 지난다."""
    import httpx

    from aaestro.runtime.control import ControlClient

    transport = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json=payload))
    )
    launched = launcher.replicas_of(ECHO)[index]
    launched.client = ControlClient(  # type: ignore[assignment]
        "http://agent:8080", agent=ECHO, token="t", client=transport
    )


_BROKEN_PROGRESS = {
    "ref": "r-x",
    "task_id": "\nFAKE",
    "source": "graph",
    "run_id": "run-1",
    "started_at": "2026-12-10T00:00:00Z",
    "steerable": True,
}


async def test_list_tasks_replica_with_a_broken_identifier_is_unreachable():
    launcher = await _with_clients(FakeClient([progress("r-a")]), FakeClient())
    await _real_client_replica(launcher, 1, {"tasks": [_BROKEN_PROGRESS]})

    listing = await ReplicaTasks(launcher).list_tasks(ECHO)

    assert [t.ref for t in listing.tasks] == ["r-a"]
    assert [(r.replica, r.error_code) for r in listing.unreachable] == [(1, "RT_002")]


async def test_steer_record_replica_with_a_broken_identifier_is_unreachable():
    launcher = await _with_clients(FakeClient(), FakeClient())
    await _real_client_replica(
        launcher,
        1,
        {
            "steer_id": "s-1",
            "task_id": "\nFAKE",
            "state": "queued",
            "text_chars": 3,
            "queued_at": "2026-12-10T00:00:00Z",
        },
    )

    lookup = await ReplicaTasks(launcher).steer_record(ECHO, "s-1")

    # 하나는 없다고 답하고 하나는 깨진 값을 냈다 — 모름 (record null) 이지 NF_001 이 아니다
    assert lookup.record is None
    assert [(r.replica, r.error_code) for r in lookup.unreachable] == [(1, "RT_002")]


async def test_steer_agent_refusal_is_raised_as_is_and_logged_with_the_target():
    """ref 를 가진 레플리카가 거절해도 대상이 WARN 에 남는다 — control plane 줄과 steer_id 로."""
    refusal = AaestroError(
        category=ErrorCategory.VALIDATION,
        code=ErrorCode.VAL_002,
        message="too many pending steers SECRET-MESSAGE",
        details={"limit": "SECRET-DETAIL"},
    )
    clients = (
        FakeClient([progress("r-a", "t-a")]),
        FakeClient([progress("r-b", "t-b")], steer_failure=refusal),
    )
    tasks = ReplicaTasks(await _with_clients(*clients))

    with capture_logs() as logs, pytest.raises(AaestroError) as caught:
        await tasks.steer(ECHO, "r-b", "SECRET-TEXT", by="ops", steer_id="s-1")

    assert caught.value is refusal
    (line,) = [e for e in logs if e["event"] == "steer refused by agent"]
    assert line["log_level"] == "warning"
    assert {k: line[k] for k in ("agent", "deployment_id", "replica", "task_id", "ref")} == {
        "agent": ECHO,
        "deployment_id": "dep-a",
        "replica": 1,
        "task_id": "t-b",
        "ref": "r-b",
    }
    assert (line["steer_id"], line["steered_by"], line["text_chars"], line["error_code"]) == (
        "s-1",
        "ops",
        len("SECRET-TEXT"),
        "VAL_002",
    )
    assert "SECRET" not in repr(logs)
    assert not [e for e in logs if e["event"] == "steer forwarded to agent"]


async def test_list_tasks_carries_compaction_and_accepts_an_old_agentd_answer():
    from aaestro.core.agent import TaskCompaction

    compacted = progress("r-new").model_copy(
        update={
            "compactions": 2,
            "last_compaction": TaskCompaction(
                stage="summarize", trigger="overflow", turn=3, tokens_before=900, tokens_after=300
            ),
        }
    )
    # 두 필드가 없는 옛 agentd 의 답 — 기본값으로 읽힌다
    old = TaskProgress.model_validate(
        {k: v for k, v in progress("r-old").model_dump().items() if k not in _NEW_FIELDS}
    )

    listing = await ReplicaTasks(
        await _with_clients(FakeClient([compacted]), FakeClient([old]))
    ).list_tasks(ECHO)

    by_ref = {t.ref: t for t in listing.tasks}
    assert by_ref["r-new"].compactions == 2
    assert by_ref["r-new"].last_compaction.tokens_after == 300
    assert (by_ref["r-old"].compactions, by_ref["r-old"].last_compaction) == (0, None)


_NEW_FIELDS = {"compactions", "last_compaction"}
