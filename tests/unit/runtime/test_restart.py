"""Automatic restart of an unhealthy agent.

`RestartPolicy` 와 `plan_restart()`(상한 초과 시 `RT_008`)는 구현되어 있었는데
**부르는 곳이 없었다** (#215). #213 이 상태를 `UNHEALTHY` 까지 옮겼고, 여기서
그 다음을 잇는다.

06 에 따라 실제로 자지 않는다 — backoff 대기를 주입해 기록만 한다.
"""

from __future__ import annotations

import asyncio
import threading
from pathlib import Path

import pytest
import yaml
from prometheus_client import CollectorRegistry

from aaestro.core.agent import HealthState, HealthStatus
from aaestro.core.errors import AaestroError
from aaestro.core.manifest import AgentManifest
from aaestro.observability.metrics import Metrics
from aaestro.runtime.docker.engine import DockerEngine
from aaestro.runtime.docker.errors import ImageMissingError
from aaestro.runtime.launcher import AgentLauncher
from aaestro.runtime.lifecycle import AgentState, RestartPolicy
from tests.fixtures.builders import TEST_DEPLOYMENT
from tests.fixtures.fake_docker import FakeDockerClient
from tests.fixtures.waiting import reached, spin, until

REPO_ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture(autouse=True)
def always_sick(monkeypatch: pytest.MonkeyPatch) -> None:
    """모든 Control 클라이언트를 결정적으로 아프게 만든다.

    재기동된 레플리카는 launcher 가 **새로** 만드는 클라이언트를 쓰므로,
    인스턴스만 갈아끼우면 그 뒤가 실제 네트워크를 두드린다 — Control API
    재시도가 실제로 자면서(#217) 테스트가 실시간에 묶인다.
    """
    from aaestro.runtime.control import ControlClient

    async def sick(self: ControlClient) -> HealthStatus:
        return HealthStatus(status=HealthState.UNHEALTHY)

    monkeypatch.setattr(ControlClient, "health", sick)


def manifest() -> AgentManifest:
    return AgentManifest.model_validate(
        yaml.safe_load((REPO_ROOT / "agents" / "echo" / "manifest.yaml").read_text("utf-8"))
    )


class Recorder:
    """대기를 기록만 하는 sleep 대역 — 실제로 자지 않는다."""

    def __init__(self) -> None:
        self.waits: list[float] = []

    async def __call__(self, delay: float) -> None:
        self.waits.append(delay)


def launcher(client: FakeDockerClient, waits: Recorder, **kwargs) -> AgentLauncher:
    """health 는 매번 통과, 재시작 backoff 만 기록한다."""

    async def health_sleep(_delay: float) -> None:
        await asyncio.sleep(0)

    kwargs.setdefault("health_interval_s", 10.0)
    # 이 파일은 **기동 유예가 끝난 뒤**의 재시작 계약을 본다 — 유예 자체는
    # `test_the_startup_grace_does_not_restart_a_container_that_is_still_starting` 이 본다 (#297)
    kwargs.setdefault("startup_grace_s", 0.0)
    return AgentLauncher(
        engine=DockerEngine(client=client),
        health_sleep=health_sleep,
        restart_sleep=waits,
        **kwargs,
    )


async def start_sick(agents: AgentLauncher) -> tuple:
    """기동한다 — probe 는 fixture 가 클래스 수준에서 아프게 해 두었다."""
    launched = await agents.start(manifest(), deployment=TEST_DEPLOYMENT)
    return launched, None


async def restart_now(agents: AgentLauncher, launched) -> None:
    """재시작을 **직접** 돌린다.

    감시 루프를 기다리면 event loop 회차에 묶여, 스위트 전체가 돌 때 경합한다.
    루프가 실제로 트리거하는지는 아래 `test_the_health_loop_triggers_a_restart`
    가 따로 본다 — 여기서는 재시작 자체의 계약을 결정적으로 확인한다.
    """
    launched.lifecycle.record_health(healthy=False, threshold=1)
    await agents._restart(launched)


async def test_an_unhealthy_agent_is_restarted():
    """#215 — RestartPolicy 를 부르는 곳이 없어 아픈 에이전트가 방치됐다."""
    client = FakeDockerClient()
    agents = launcher(client, Recorder())
    launched, _ = await start_sick(agents)

    await restart_now(agents, launched)

    assert len(client.created) > 1, "컨테이너가 다시 세워지지 않았다"
    await agents.stop_all()


async def test_a_restart_keeps_the_baked_image():
    """#266 — 재시작만 base 이미지로 돌면 커스텀 실행기가 조용히 사라진다."""
    client = FakeDockerClient()
    agents = launcher(client, Recorder())
    launched = await agents.start(
        manifest(), image="aaestro/agent-echo-baked:0.1.0", deployment=TEST_DEPLOYMENT
    )

    await restart_now(agents, launched)

    images = [created["image"] for created in client.created]
    assert images == ["aaestro/agent-echo-baked:0.1.0"] * 2
    await agents.stop_all()


async def test_the_startup_grace_does_not_restart_a_container_that_is_still_starting():
    """기동이 확인 주기보다 길면 뜨는 중인 컨테이너가 재시작돼 배포가 끝내 실패한다 (#297)."""
    client = FakeDockerClient()
    agents = launcher(client, Recorder(), startup_grace_s=1_000.0)
    launched, _ = await start_sick(agents)

    await spin(20)

    assert len(client.created) == 1, "유예 안에서 재시작했다"
    assert launched.lifecycle.state is AgentState.STARTING
    assert launched.lifecycle.consecutive_health_failures > 0, "실패를 세지도 않았다"
    await agents.stop_all()


async def test_the_health_loop_triggers_a_restart():
    """감시 루프가 Unhealthy 를 보면 재시작을 건다 — 이 배선이 #215 의 핵심이다."""
    client = FakeDockerClient()
    agents = launcher(client, Recorder())
    await start_sick(agents)

    await until(lambda: len(client.created) > 1)

    assert len(client.created) > 1
    await agents.stop_all()


async def test_the_restart_waits_for_the_backoff():
    """02 Rule 6 — 즉시 다시 세우면 crash loop 이 그대로 반복된다."""
    waits = Recorder()
    agents = launcher(FakeDockerClient(), waits)
    launched, _ = await start_sick(agents)

    await restart_now(agents, launched)

    assert waits.waits == [RestartPolicy().initial_delay_s]
    await agents.stop_all()


async def test_the_restart_counter_is_filled():
    """05 의 `ContainerRestartLoop` 알림은 이 카운터를 본다."""
    metrics = Metrics(registry=CollectorRegistry())
    waits = Recorder()
    agents = launcher(FakeDockerClient(), waits, metrics=metrics)
    launched, _ = await start_sick(agents)

    await restart_now(agents, launched)

    counter = metrics.counter("aaestro_container_restarts_total").labels(
        agent="echo", reason="unhealthy"
    )
    assert counter._value.get() == 1.0
    await agents.stop_all()


async def test_the_restart_ceiling_marks_the_agent_failed():
    """02 Rule 6 — 상한을 넘으면 Failed 로 가고 재시작을 멈춘다 (`RT_008`)."""
    client = FakeDockerClient()
    waits = Recorder()
    agents = launcher(client, waits)
    launched, _ = await start_sick(agents)
    # `should_give_up` 은 **초과**(>)를 본다 — 상한 0 이면 첫 시도에서
    # 포기하므로 재시작 회차를 기다리지 않고 그 경로를 직접 태운다
    launched.lifecycle.restart_policy = RestartPolicy(max_in_window=0)

    await until(lambda: launched.lifecycle.state is AgentState.FAILED)

    assert launched.lifecycle.state is AgentState.FAILED
    await agents.stop_all()


async def test_the_restart_window_survives_the_restart():
    """재시작이 lifecycle 을 **이어받아야** crash-loop 상한이 성립한다.

    새로 만들면 `RestartPolicy` 의 창(window)이 매번 리셋되어
    `should_give_up()` 이 영원히 참이 되지 않는다 — 무한히 되살아난다.

    감시 루프가 걸어 주기를 기다리지 않고 재시작을 **직접** 돌린다 —
    교체 도중에는 `replicas_of` 가 잠시 비므로, 그 틈을 폴링으로 넘겨다보면
    빈 목록을 집는다. 루프가 실제로 트리거하는지는
    `test_the_health_loop_triggers_a_restart` 가 따로 본다.
    """
    waits = Recorder()
    agents = launcher(FakeDockerClient(), waits)
    launched, _ = await start_sick(agents)
    before = launched.lifecycle

    await restart_now(agents, launched)

    revived = agents.replicas_of("echo")[0]
    assert revived.lifecycle is before, "재시작이 lifecycle 을 새로 만들면 상한이 리셋된다"
    assert before.restart_policy.restarts_in_window() == 1
    await agents.stop_all()


async def test_a_failed_agent_stops_being_watched():
    """포기한 에이전트를 계속 두드리면 runtime 이 그 대기에 묶인다."""
    waits = Recorder()
    agents = launcher(FakeDockerClient(), waits)
    launched, _ = await start_sick(agents)
    launched.lifecycle.restart_policy = RestartPolicy(max_in_window=0)

    await restart_now(agents, launched)

    # 감시가 남아 있으면 포기한 에이전트를 계속 두드린다
    assert not agents._monitors


async def test_routing_skips_an_unhealthy_replica():
    """재시작 중인 레플리카로 보내면 그 태스크가 전부 실패한다."""
    waits = Recorder()
    agents = launcher(FakeDockerClient(), waits)
    healthy = await agents.start(manifest(), replica=0, deployment=TEST_DEPLOYMENT)
    healthy.client.health = _always_well  # type: ignore[method-assign]
    sick, _ = await start_sick_replica(agents, replica=1)

    await until(lambda: not sick.lifecycle.accepts_tasks)

    assert all(agents.route("echo") is healthy.client for _ in range(3))
    await agents.stop_all()


async def _always_well() -> HealthStatus:
    return HealthStatus(status=HealthState.HEALTHY)


async def start_sick_replica(agents: AgentLauncher, *, replica: int) -> tuple:
    launched = await agents.start(manifest(), replica=replica, deployment=TEST_DEPLOYMENT)
    return launched, None


class HangingSleep(Recorder):
    """대기를 기록하고 **영원히 붙잡는다** — 재시작이 끝나지 않게 고정한다."""

    def __init__(self) -> None:
        super().__init__()
        self._blocked = asyncio.Event()

    async def __call__(self, delay: float) -> None:
        self.waits.append(delay)
        await self._blocked.wait()


class RecoveringSleep(Recorder):
    """backoff 대기 중 감시가 회복을 보고한 것처럼 Unhealthy → Ready 로 되돌린다."""

    def __init__(self, launched_ref: list) -> None:
        super().__init__()
        self._launched = launched_ref

    async def __call__(self, delay: float) -> None:
        self.waits.append(delay)
        self._launched[0].lifecycle.record_health(healthy=True)


async def test_a_replica_that_recovers_during_the_backoff_is_not_replaced():
    """대기 중 Ready 로 돌아온 레플리카를 교체하면 컨테이너 없는 Ready 가 남는다 (PR #541).

    교체는 컨테이너를 지운 뒤 Ready 에서 STARTING 으로 못 가 `RT_007` 로 넘어지고, 로그 · 메트릭도
    남지 않는다 — 회복한 레플리카는 컨테이너 · 감시 · Ready 를 그대로 둔다.
    """
    metrics = Metrics(registry=CollectorRegistry())
    client = FakeDockerClient()
    ref: list = []
    agents = launcher(client, RecoveringSleep(ref), metrics=metrics)
    launched, _ = await start_sick(agents)
    ref.append(launched)

    await restart_now(agents, launched)

    assert launched.lifecycle.state is AgentState.READY
    assert len(client.created) == 1, "회복한 레플리카를 교체했다"
    assert not client.stopped and not client.removed, "회복한 컨테이너를 멈췄다"
    assert agents.launched[TEST_DEPLOYMENT, "echo", 0] is launched
    monitor = agents._monitors.get((TEST_DEPLOYMENT, "echo", 0))
    assert monitor is not None and not monitor.done(), "회복한 레플리카의 감시를 멈췄다"
    counter = metrics.counter("aaestro_container_restarts_total")
    for reason in ("unhealthy", "failed", "gave_up", "permanent"):
        assert counter.labels(agent="echo", reason=reason)._value.get() == 0.0
    await agents.stop_all()


async def test_recoveries_during_the_backoff_do_not_use_up_the_restart_ceiling():
    """교체 없는 회복이 창을 채우면 재시작 한 번 없이 RT_008 로 Failed 가 된다 (PR #541).

    시계를 고정해 모든 기록이 한 창 안에 있게 한다 — 회복을 상한보다 많이 반복해도 창은 비어
    있어야 하고, 그 뒤의 진짜 장애에는 상한이 그대로 걸려야 한다.
    """
    metrics = Metrics(registry=CollectorRegistry())
    client = FakeDockerClient()
    ref: list = []
    agents = launcher(client, RecoveringSleep(ref), metrics=metrics)
    launched, _ = await start_sick(agents)
    ref.append(launched)
    policy = launched.lifecycle.restart_policy
    policy.clock = FakeClock()

    for _ in range(policy.max_in_window + 2):
        await restart_now(agents, launched)
        assert launched.lifecycle.state is AgentState.READY

    assert policy.restarts_in_window() == 0
    assert len(client.created) == 1
    gave_up = metrics.counter("aaestro_container_restarts_total").labels(
        agent="echo", reason="gave_up"
    )
    assert gave_up._value.get() == 0.0

    # 회복은 상한을 지우지 않는다 — 기록이 찬 창에서는 진짜 장애가 여전히 포기된다
    for _ in range(policy.max_in_window):
        policy.record_restart()
    await restart_now(agents, launched)
    assert launched.lifecycle.state is AgentState.FAILED
    assert gave_up._value.get() == 1.0
    await agents.stop_all()


async def test_restart_is_not_scheduled_twice():
    """감시 루프는 Unhealthy 를 **매 확인마다** 보고한다 — 겹쳐 걸면 컨테이너가 난립한다.

    재시작을 backoff 에서 붙잡아 두면, 그 사이 들어오는 보고가 새 재시작을
    거는지 대기 횟수로 바로 드러난다.
    """
    waits = HangingSleep()
    agents = launcher(FakeDockerClient(), waits)
    await start_sick(agents)

    await until(lambda: bool(waits.waits))
    await spin(200)

    assert waits.waits == [RestartPolicy().initial_delay_s]


async def test_restart_is_off_without_supervision():
    """감시를 켜지 않은 조립은 재시작도 하지 않는다 — 루프의 소유자가 없다."""
    agents = AgentLauncher(engine=DockerEngine(client=FakeDockerClient()))

    await agents.start(manifest(), deployment=TEST_DEPLOYMENT)
    await spin(30)

    assert not agents._restarts


async def test_a_reattached_agent_is_restarted_without_waiting_for_a_startup_grace():
    """재부착은 이미 Ready 였던 기록만 붙인다 — 유예를 다시 주면 고장이 늦게 드러난다."""
    client = FakeDockerClient()
    agents = launcher(client, Recorder(), startup_grace_s=1_000.0)
    first = await agents.start(manifest(), deployment=TEST_DEPLOYMENT)
    await agents.stop_all()

    adopted = await agents.adopt(
        first.agent,
        replica=0,
        container_id=first.handle.container_id,
        image=first.handle.image,
        control_port=first.handle.control_port,
        token="remembered",  # noqa: S106 — 테스트 값
        restart_args={"manifest": manifest()},
        deployment=TEST_DEPLOYMENT,
    )

    assert adopted is True
    await until(lambda: len(client.created) > 1)
    await agents.stop_all()


class FakeClock:
    """재시작 창(window)이 읽는 시계 — backoff 대기만큼만 흐른다."""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


class ClockedSleep(Recorder):
    """대기를 기록하고 그만큼 시계를 흘린다 — 실제로 자지 않는다.

    `heal_after` 회 대기한 뒤 재기동이 다시 성공하게 엔진을 고친다.
    """

    def __init__(
        self, clock: FakeClock, client: FakeDockerClient, *, heal_after: int | None = None
    ) -> None:
        super().__init__()
        self._clock = clock
        self._client = client
        self._heal_after = heal_after

    async def __call__(self, delay: float) -> None:
        self.waits.append(delay)
        self._clock.now += delay
        if self._heal_after is not None and len(self.waits) > self._heal_after:
            self._client._start_error = None


class HangOnSecondSleep(HangingSleep):
    """첫 backoff 는 그냥 지나고 두 번째부터 붙잡는다 — 첫 재기동 실패 **뒤**에 고정한다."""

    async def __call__(self, delay: float) -> None:
        if not self.waits:
            self.waits.append(delay)
            return
        await super().__call__(delay)


def break_restarts(client: FakeDockerClient) -> None:
    """다음 재기동부터 `engine.start` 가 실패하게 한다 (`RT_001`)."""
    client._start_error = RuntimeError("daemon refused to start the container")


def restart_count(metrics: Metrics, reason: str) -> float:
    return (
        metrics.counter("aaestro_container_restarts_total")
        .labels(agent="echo", reason=reason)
        ._value.get()
    )


async def test_a_failed_restart_is_retried_with_backoff():
    """#482 — 재기동이 한 번 실패하면 감시도 재시도도 없이 그 레플리카가 사라졌다."""
    client = FakeDockerClient()
    clock = FakeClock()
    metrics = Metrics(registry=CollectorRegistry())
    waits = ClockedSleep(clock, client, heal_after=2)
    # 재시작을 직접 돌린다 — 감시 루프가 같은 재시작을 겹쳐 걸지 않게 끈다
    agents = launcher(client, waits, metrics=metrics, health_interval_s=None)
    launched, _ = await start_sick(agents)
    launched.lifecycle.restart_policy = RestartPolicy(clock=clock)
    break_restarts(client)

    await restart_now(agents, launched)

    # 첫 두 번의 재기동이 실패하고, 세 번째가 선다 — 매번 backoff 가 늘어난다
    assert waits.waits == [1.0, 2.0, 4.0]
    revived = agents.replicas_of("echo")
    assert len(revived) == 1, "재기동이 끝내 서지 않았다"
    assert revived[0].lifecycle is launched.lifecycle, "같은 lifecycle 을 이어붙여야 상한이 선다"
    assert revived[0].handle is not launched.handle
    assert restart_count(metrics, "failed") == 2.0
    assert restart_count(metrics, "unhealthy") == 1.0
    await agents.stop_all()


async def test_a_failed_restart_does_not_stop_the_same_container_twice():
    """#491 — 교체 실패 뒤의 재시도가 이미 정지·제거한 원래 컨테이너를 또 정지시키지 않는다.

    `_replace` 는 원래 컨테이너를 정지한 **뒤** `engine.start` 가 실패해도 같은
    `launched` 를 자리에 되돌린다 — 그 handle 로 다음 재시도가 다시 `engine.stop` 을
    부르면 이미 없는 컨테이너에 대한 거짓 WARN (`container stop failed` /
    `container removal failed`) 이 재시도마다 쌓인다.
    """
    client = FakeDockerClient()
    clock = FakeClock()
    metrics = Metrics(registry=CollectorRegistry())
    waits = ClockedSleep(clock, client, heal_after=2)
    agents = launcher(client, waits, metrics=metrics, health_interval_s=None)
    launched, _ = await start_sick(agents)
    launched.lifecycle.restart_policy = RestartPolicy(clock=clock)
    break_restarts(client)

    await restart_now(agents, launched)

    # 세 번 시도했지만(재기동 실패 2회 + 성공 1회), 원래 컨테이너는 한 번만 정지·제거된다.
    # 실패한 재시도마다 반쯤 만들어진 **새** 컨테이너도 따로 지워지므로 (`_discard`),
    # 원래 handle 의 id 가 몇 번 나오는지로만 본다
    original_id = launched.handle.container_id
    assert len(waits.waits) == 3
    assert [cid for cid, _ in client.stopped if cid == original_id] == [original_id]
    assert [cid for cid in client.removed if cid == original_id] == [original_id]
    await agents.stop_all()


async def test_a_failed_removal_is_retried_by_the_next_restart():
    """#491 — 제거가 실패한 원래 컨테이너는 "정지함" 으로 표시되지 않고 다음 재시도가 다시 지운다.

    `engine.stop` 은 제거 실패를 로그만 남긴다 — 정지를 시도했다는 이유로 건너뛰면 제거되지
    않은 컨테이너가 미아로 남는다.
    """
    client = FakeDockerClient(remove_failures=1)
    clock = FakeClock()
    waits = ClockedSleep(clock, client, heal_after=2)
    agents = launcher(client, waits, health_interval_s=None)
    launched, _ = await start_sick(agents)
    launched.lifecycle.restart_policy = RestartPolicy(clock=clock)
    original_id = launched.handle.container_id
    break_restarts(client)

    await restart_now(agents, launched)

    assert len(waits.waits) == 3
    assert [cid for cid in client.removed if cid == original_id] == [original_id]
    await agents.stop_all()


async def test_a_replacement_does_not_start_before_the_old_container_is_removed():
    """#493 — 제거가 실패해도 교체가 새 컨테이너를 세워, 옛 컨테이너를 쥔 곳이 없어졌다 (미아)."""
    client = FakeDockerClient(remove_failures=1)
    clock = FakeClock()
    metrics = Metrics(registry=CollectorRegistry())
    waits = ClockedSleep(clock, client, heal_after=0)
    agents = launcher(client, waits, metrics=metrics, health_interval_s=None)
    launched, _ = await start_sick(agents)
    launched.lifecycle.restart_policy = RestartPolicy(clock=clock)
    original_id = launched.handle.container_id

    await restart_now(agents, launched)

    # 첫 시도는 제거에 실패해 새 컨테이너를 세우지 않고, 다음 backoff 의 시도가 지우고 세운다
    assert len(waits.waits) == 2
    assert len(client.created) == 2
    assert [cid for cid in client.removed if cid == original_id] == [original_id]
    assert restart_count(metrics, "failed") == 1.0
    await agents.stop_all()
    assert client.labeled({}) == (), "지워지지 않은 컨테이너가 남았다"


async def test_stop_retries_a_removal_that_failed_during_a_restart():
    """#491 — 교체가 제거에 실패하고 되돌린 레플리카를 정지가 다시 지운다."""
    client = FakeDockerClient(remove_failures=1)
    waits = HangOnSecondSleep()
    agents = launcher(client, waits)
    launched, _ = await start_sick(agents)
    original_id = launched.handle.container_id
    break_restarts(client)
    launched.lifecycle.record_health(healthy=False, threshold=1)
    agents._schedule_restart(launched)
    await until(lambda: len(waits.waits) == 2)
    assert original_id not in client.removed

    await agents.stop_all()

    assert [cid for cid in client.removed if cid == original_id] == [original_id]


async def test_restarts_that_keep_failing_end_in_failed():
    """02 Rule 6 — 재기동 실패도 창 안의 재시작으로 센다: 상한을 넘으면 Failed + 알림."""
    client = FakeDockerClient()
    clock = FakeClock()
    metrics = Metrics(registry=CollectorRegistry())
    waits = ClockedSleep(clock, client)
    agents = launcher(client, waits, metrics=metrics, health_interval_s=None)
    launched, _ = await start_sick(agents)
    launched.lifecycle.restart_policy = RestartPolicy(clock=clock)
    break_restarts(client)

    await restart_now(agents, launched)

    # 1 → 2 → 4 → 8 → 16 — 여섯 번째 계획이 10분 안 5회 상한을 넘는다
    assert waits.waits == [1.0, 2.0, 4.0, 8.0, 16.0]
    assert launched.lifecycle.state is AgentState.FAILED
    assert restart_count(metrics, "failed") == 5.0
    assert restart_count(metrics, "gave_up") == 1.0
    assert agents.replicas_of("echo") == [launched], "포기한 레플리카가 목록에서 사라졌다"
    await agents.stop_all()


async def test_a_restart_that_cannot_succeed_is_not_retried():
    """#520 — 재시도 불가 기동 실패 (이미지 없음, `RT_004`) 를 상한까지 반복하지 않는다."""
    client = FakeDockerClient()
    clock = FakeClock()
    metrics = Metrics(registry=CollectorRegistry())
    waits = ClockedSleep(clock, client)
    agents = launcher(client, waits, metrics=metrics, health_interval_s=None)
    launched, _ = await start_sick(agents)
    launched.lifecycle.restart_policy = RestartPolicy(clock=clock)
    client._image_error = ImageMissingError("aaestro/agent-echo:0.1.0")

    await restart_now(agents, launched)

    assert waits.waits == [1.0], "재시도 불가 실패 뒤에 다시 기동을 시도했다"
    assert launched.lifecycle.state is AgentState.FAILED
    assert restart_count(metrics, "permanent") == 1.0
    assert restart_count(metrics, "failed") == 0.0
    assert restart_count(metrics, "gave_up") == 0.0
    assert agents.replicas_of("echo") == [launched], "포기한 레플리카가 목록에서 사라졌다"
    await agents.stop_all()


async def test_a_permanent_restart_failure_logs_its_cause(monkeypatch: pytest.MonkeyPatch):
    """원인 코드가 로그에 있어야 운영자가 crash-loop 와 설정 문제를 구분한다."""
    import aaestro.runtime.launcher as launcher_module

    logged: list[tuple[str, str, dict]] = []

    class Capture:
        def __getattr__(self, level: str):
            return lambda event, **fields: logged.append((level, event, fields))

    monkeypatch.setattr(launcher_module, "log", Capture())
    client = FakeDockerClient()
    agents = launcher(client, Recorder(), health_interval_s=None)
    launched, _ = await start_sick(agents)
    client._image_error = ImageMissingError("aaestro/agent-echo:0.1.0")

    await restart_now(agents, launched)

    failed = [(lvl, f) for lvl, event, f in logged if event == "agent restart failed permanently"]
    assert len(failed) == 1
    level, fields = failed[0]
    assert level == "error"
    assert fields["error_code"] == "RT_004"
    assert fields["agent"] == "echo"
    await agents.stop_all()


@pytest.mark.parametrize(
    ("state", "oom"),
    [
        ({"Running": False, "OOMKilled": True, "ExitCode": 137}, True),
        ({"Running": True, "OOMKilled": False, "ExitCode": 0}, False),
        # SIGKILL (stop 유예 초과 · kill -9) 도 137 이다 — 플래그 없이는 OOM 이 아니다
        ({"Running": False, "OOMKilled": False, "ExitCode": 137}, False),
    ],
)
async def test_a_restart_of_an_oom_killed_container_logs_rt_003(
    monkeypatch: pytest.MonkeyPatch, state: dict, oom: bool
):
    """#493 — `check_exit` 를 부르는 곳이 없어 OOM 이 교체된 컨테이너와 함께 사라졌다."""
    import aaestro.runtime.launcher as launcher_module

    logged: list[tuple[str, str, dict]] = []

    class Capture:
        def __getattr__(self, level: str):
            return lambda event, **fields: logged.append((level, event, fields))

    monkeypatch.setattr(launcher_module, "log", Capture())
    client = FakeDockerClient(state=state)
    agents = launcher(client, Recorder(), health_interval_s=None)
    launched, _ = await start_sick(agents)

    await restart_now(agents, launched)

    found = [
        (lvl, f)
        for lvl, event, f in logged
        if event == "agent container was oom killed; restarting"
    ]
    assert len(found) == (1 if oom else 0)
    if oom:
        level, fields = found[0]
        assert level == "warning"
        assert fields["error_code"] == "RT_003"
        assert fields["container_id"] == launched.handle.short_id
    assert len(client.created) == 2, "분류가 교체를 막았다"
    await agents.stop_all()


async def test_an_exit_classified_as_something_else_is_not_logged_as_oom(
    monkeypatch: pytest.MonkeyPatch,
):
    """#493 — OOM 로그는 RT_003 일 때만이다 — 다른 분류를 OOM 으로 남기지 않는다."""
    import aaestro.runtime.launcher as launcher_module
    from aaestro.runtime.docker.errors import start_failed

    logged: list[tuple[str, str, dict]] = []

    class Capture:
        def __getattr__(self, level: str):
            return lambda event, **fields: logged.append((level, event, fields))

    async def other(_self, handle) -> None:
        raise start_failed(handle.agent, handle.image)

    monkeypatch.setattr(launcher_module, "log", Capture())
    monkeypatch.setattr(DockerEngine, "check_exit", other)
    client = FakeDockerClient()
    agents = launcher(client, Recorder(), health_interval_s=None)
    launched, _ = await start_sick(agents)

    await restart_now(agents, launched)

    assert not [e for _, e, _ in logged if e == "agent container was oom killed; restarting"]
    assert len(client.created) == 2
    await agents.stop_all()


async def test_a_replacement_stopped_by_a_failed_removal_says_so(monkeypatch: pytest.MonkeyPatch):
    """#493 — 제거 실패를 기동 실패 문구로 알리면 운영자가 새 이미지 · daemon 을 의심한다."""
    import aaestro.runtime.launcher as launcher_module

    logged: list[tuple[str, str, dict]] = []

    class Capture:
        def __getattr__(self, level: str):
            return lambda event, **fields: logged.append((level, event, fields))

    monkeypatch.setattr(launcher_module, "log", Capture())
    client = FakeDockerClient(remove_failures=1)
    clock = FakeClock()
    agents = launcher(client, ClockedSleep(clock, client, heal_after=0), health_interval_s=None)
    launched, _ = await start_sick(agents)
    launched.lifecycle.restart_policy = RestartPolicy(clock=clock)

    await restart_now(agents, launched)

    retried = [f for _, e, f in logged if e == "agent restart failed; retrying"]
    assert len(retried) == 1
    err = retried[0]["exc_info"]
    assert (err.code, err.retryable) == ("RT_001", True)
    assert err.message == "previous container not removed; replacement not started"
    await agents.stop_all()


async def test_an_exit_state_that_cannot_be_read_does_not_block_the_restart():
    """분류는 최선의 시도다 — 조회 실패로 아픈 레플리카를 교체하지 못하면 안 된다."""
    client = FakeDockerClient()

    def broken(_container_id: str) -> dict:
        raise RuntimeError("daemon unreachable")

    client.inspect = broken  # type: ignore[method-assign]
    agents = launcher(client, Recorder(), health_interval_s=None)
    launched, _ = await start_sick(agents)

    await restart_now(agents, launched)

    assert len(client.created) == 2
    await agents.stop_all()


async def test_a_replica_whose_restart_failed_stays_visible():
    """재기동 실패 뒤 레플리카가 목록에서 빠지면 배포는 READY 로만 보이고 정지도 못 한다."""
    client = FakeDockerClient()
    waits = HangOnSecondSleep()
    agents = launcher(client, waits)
    launched, _ = await start_sick(agents)
    break_restarts(client)
    launched.lifecycle.record_health(healthy=False, threshold=1)
    agents._schedule_restart(launched)

    # 첫 재기동이 실패하고 두 번째 backoff 에서 붙잡힌다
    await until(lambda: len(waits.waits) == 2)

    replicas = agents.replicas_of("echo")
    assert replicas == [launched], "재시도 중인 레플리카가 목록에서 사라졌다"
    assert launched.lifecycle.state is AgentState.UNHEALTHY
    assert not launched.lifecycle.accepts_tasks
    with pytest.raises(AaestroError) as caught:
        agents.route("echo")
    assert caught.value.code == "RT_009"

    # 정지가 재시도를 끊어야 한다 — 놔두면 정지한 자리에 컨테이너를 다시 세운다
    await agents.stop_all()
    assert not agents._restarts
    assert not agents.launched
    assert launched.lifecycle.state is AgentState.STOPPED


class GatedDockerClient(FakeDockerClient):
    """`create` 를 문 앞에 붙잡는 대역 — 교체가 레플리카를 목록에서 뺀 틈을 고정한다.

    실제 Docker 처럼 create 는 스레드에서 돈다: 기다리던 쪽이 취소돼도 스레드는 문이
    열리면 컨테이너를 끝까지 만든다.
    """

    def __init__(self) -> None:
        super().__init__()
        self.gate: threading.Event | None = None
        self.entered = threading.Event()

    def create(self, **kwargs):
        if self.gate is not None:
            self.entered.set()
            self.gate.wait(GATE_TIMEOUT_S)
        return super().create(**kwargs)


GATE_TIMEOUT_S = 5.0
SECOND_CONTAINER = "container-0002" + "0" * 20


async def hold_a_replacement(agents: AgentLauncher, client: GatedDockerClient, launched) -> None:
    """재시작을 걸고, 교체가 새 컨테이너의 create 에 들어선 자리에서 멈춘다."""
    client.gate = threading.Event()
    launched.lifecycle.record_health(healthy=False, threshold=1)
    agents._schedule_restart(launched)
    await until(client.entered.is_set)
    assert (TEST_DEPLOYMENT, "echo", 0) not in agents.launched, (
        "교체가 레플리카를 목록에서 빼지 않았다 — 전제가 틀렸다"
    )


async def stop_while_held(client: GatedDockerClient, stopping) -> None:
    """정지를 걸어 둔 채 create 를 놓아 준다 — 정지는 create 가 끝나길 기다린다."""
    task = asyncio.create_task(stopping)
    await spin(5)
    assert client.gate is not None
    client.gate.set()
    await task


@pytest.mark.parametrize("stop_all", [False, True], ids=["stop", "stop_all"])
async def test_stopping_during_a_replacement_leaves_nothing_behind(stop_all: bool):
    """#482 — 교체가 목록에서 뺀 틈의 정지가 재시작을 놓치면, 정지한 자리에 컨테이너가 다시 선다."""
    client = GatedDockerClient()
    agents = launcher(client, Recorder(), health_interval_s=None)
    launched = await agents.start(manifest(), deployment=TEST_DEPLOYMENT)
    await hold_a_replacement(agents, client, launched)

    await stop_while_held(
        client, agents.stop_all() if stop_all else agents.stop("echo", deployment=TEST_DEPLOYMENT)
    )
    await spin(20)

    assert not agents.launched, "정지 뒤 재시작이 레플리카를 다시 세웠다"
    assert not agents._restarts, "재시작 태스크가 소유자 없이 남았다"
    assert len(client.created) == 2, "취소된 교체가 만든 컨테이너가 있어야 한다 — 전제가 틀렸다"
    assert SECOND_CONTAINER in client.removed, "취소된 교체가 만든 컨테이너가 미아로 남았다"
    assert launched.lifecycle.state is AgentState.STOPPED


async def test_restart_reasons_exist_before_the_first_restart():
    """`increase()` 는 새로 생긴 계열의 첫 값을 증가로 보지 않는다 — 미리 0 으로 있어야 울린다."""
    registry = CollectorRegistry()
    metrics = Metrics(registry=registry)
    agents = launcher(FakeDockerClient(), Recorder(), metrics=metrics, health_interval_s=None)

    await agents.start(manifest(), deployment=TEST_DEPLOYMENT)

    for reason in ("unhealthy", "failed", "gave_up", "permanent"):
        sample = registry.get_sample_value(
            "aaestro_container_restarts_total", {"agent": "echo", "reason": reason}
        )
        assert sample == 0.0, f"{reason} 계열이 없다"
    await agents.stop_all()


async def test_a_stop_stuck_behind_a_hung_docker_call_still_times_out():
    """#482 — 끊은 태스크를 기다리며 바깥 취소까지 삼켜 `wait_for(stop)` 이 timeout 을 잃었다."""
    client = GatedDockerClient()
    agents = launcher(client, Recorder(), health_interval_s=None)
    launched = await agents.start(manifest(), deployment=TEST_DEPLOYMENT)
    await hold_a_replacement(agents, client, launched)
    assert client.gate is not None

    try:
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(agents.stop("echo", deployment=TEST_DEPLOYMENT), STOP_DEADLINE_S)
        assert (TEST_DEPLOYMENT, "echo", 0) in agents._restarts, "끊다 만 재시작이 소유자를 잃었다"
    finally:
        client.gate.set()

    # 종료가 남은 재시작과 넘겨받은 컨테이너 정리를 끝까지 처리한다
    await agents.stop_all()
    assert not agents.launched
    assert not agents._restarts
    assert not agents.engine._cleanups
    assert SECOND_CONTAINER in client.removed, "걸렸던 기동이 만든 컨테이너가 미아로 남았다"


STOP_DEADLINE_S = 0.2


async def test_giving_up_logs_the_last_restart_failure(monkeypatch: pytest.MonkeyPatch):
    """상한에 닿기 직전 기동이 왜 실패했는지 포기 로그에 남아야 원인을 고친다."""
    import aaestro.runtime.launcher as launcher_module

    logged: list[tuple[str, dict]] = []

    class Capture:
        def __getattr__(self, level: str):
            return lambda event, **fields: logged.append((event, fields))

    monkeypatch.setattr(launcher_module, "log", Capture())
    client = FakeDockerClient()
    clock = FakeClock()
    agents = launcher(client, ClockedSleep(clock, client), health_interval_s=None)
    launched, _ = await start_sick(agents)
    launched.lifecycle.restart_policy = RestartPolicy(clock=clock)
    break_restarts(client)

    await restart_now(agents, launched)

    gave_up = [fields for event, fields in logged if event == "agent restart limit exceeded"]
    assert len(gave_up) == 1
    assert gave_up[0]["last_error_code"] == "RT_001"
    await agents.stop_all()


@pytest.mark.parametrize("hold", ["finished", "backoff", "engine_start"])
async def test_stop_restart_scheduled_while_stopping_another_replica_leaves_no_orphan(
    monkeypatch: pytest.MonkeyPatch, hold: str
):
    """#491 리뷰 — 정지가 재시작 목록을 먼저 찍고 나면, 다른 레플리카를 정지하는 동안
    그 레플리카의 감시가 건 재시작이 컨테이너를 다시 세워 정지 뒤에 미아로 남았다.

    정지가 그 레플리카에 닿을 때 재시작이 이미 끝났는지 (`finished`), backoff 에서
    (`backoff`) 또는 기동 진입에서 (`engine_start`) 아직 돌고 있는지를 나눠 본다.
    """
    client = FakeDockerClient()
    restart_entered, restart_release = asyncio.Event(), asyncio.Event()

    async def restart_sleep(_delay: float) -> None:
        if hold == "backoff":
            restart_entered.set()
            await restart_release.wait()

    agents = launcher(client, restart_sleep, health_interval_s=None)
    first = await agents.start(manifest(), replica=0, deployment=TEST_DEPLOYMENT)
    second = await agents.start(manifest(), replica=1, deployment=TEST_DEPLOYMENT)

    if hold == "engine_start":
        engine_start = agents.engine.start

        async def held_start(spec):
            restart_entered.set()
            await restart_release.wait()
            return await engine_start(spec)

        monkeypatch.setattr(agents.engine, "start", held_start)

    # 첫 레플리카의 Docker 정지를 붙잡는다 — 그 틈이 경쟁 창이다
    stop_entered, stop_release = asyncio.Event(), asyncio.Event()
    engine_stop = agents.engine.stop

    async def held_stop(handle, *args, **kwargs):
        if handle is first.handle:
            stop_entered.set()
            await stop_release.wait()
        return await engine_stop(handle, *args, **kwargs)

    monkeypatch.setattr(agents.engine, "stop", held_stop)
    stopping = asyncio.create_task(agents.stop("echo", deployment=TEST_DEPLOYMENT))
    await reached(stop_entered, stopping)

    # 둘째 레플리카의 감시 루프가 Unhealthy 를 보고한 것과 같은 콜백
    second.lifecycle.record_health(healthy=False, threshold=1)
    agents._promote(second, AgentState.UNHEALTHY, healthy=False)
    if hold == "finished":
        await until(agents._restarts[TEST_DEPLOYMENT, "echo", 1].done)
        assert len(client.created) == 3, "재시작이 새 컨테이너를 세우지 않았다 — 전제가 틀렸다"
    else:
        await until(restart_entered.is_set)

    stop_release.set()
    await stopping
    restart_release.set()
    await spin(50)
    await agents.engine.settle_cleanups()

    orphans = client.labeled({})
    assert not orphans, f"정지 중 재시작이 세운 컨테이너가 미아로 남았다: {orphans}"
    assert not agents.launched, "정지 뒤에 레플리카가 남았다"
    assert not agents._restarts, "재시작 태스크가 소유자 없이 남았다"


# --- aaestro_agent_health 시계열 수명 (#528) -----------------------------------


def health_value(metrics: Metrics, replica: str) -> float | None:
    # labels() 는 없는 시계열을 만들어 버리므로 registry 를 직접 읽는다
    return metrics.registry.get_sample_value(
        "aaestro_agent_health",
        {"agent": "echo", "replica": replica, "deployment": TEST_DEPLOYMENT},
    )


async def test_a_failed_replica_keeps_its_health_series_at_zero():
    """Failed 는 컨테이너가 남은 아픈 레플리카다 — 시계열이 사라지면 AgentDown 이 침묵한다."""
    metrics = Metrics(registry=CollectorRegistry())
    agents = launcher(FakeDockerClient(), Recorder(), metrics=metrics)
    launched, _ = await start_sick(agents)
    launched.lifecycle.restart_policy = RestartPolicy(max_in_window=0)

    await until(lambda: launched.lifecycle.state is AgentState.FAILED)

    assert health_value(metrics, "0") == 0.0
    await agents.stop_all()


async def test_the_health_series_does_not_vanish_while_the_replica_is_replaced():
    """교체는 같은 레플리카 번호를 이어 쓴다 — 공백이 생기면 AgentDown 의 `for` 가 리셋된다."""
    metrics = Metrics(registry=CollectorRegistry())
    # 자동 재시작은 backoff 에서 영원히 붙잡아 둔다 — 수동 교체와 같은 레플리카를 동시에
    # 교체하면 순서에 따라 넘어지거나 태스크가 남는다. 교체는 `_replace` 를 직접 돌린다
    agents = launcher(FakeDockerClient(), HangingSleep(), metrics=metrics)
    launched, _ = await start_sick(agents)
    gate, entered = asyncio.Event(), asyncio.Event()
    real_start = agents.start

    async def gated_start(*args, **kwargs):
        entered.set()
        await gate.wait()
        return await real_start(*args, **kwargs)

    agents.start = gated_start  # type: ignore[method-assign]
    task: asyncio.Task | None = None
    try:
        await until(lambda: health_value(metrics, "0") == 0.0)
        task = asyncio.create_task(agents._replace(launched))
        await entered.wait()

        assert health_value(metrics, "0") == 0.0, "교체 중에 시계열이 비었다"
    finally:
        gate.set()
        if task is not None:
            await task
        await agents.stop_all()


async def test_a_failed_stop_pins_the_health_series_to_zero(monkeypatch: pytest.MonkeyPatch):
    """정지 · 제거가 실패하면 추적 못 하는 컨테이너가 남는다 — 감시는 멈췄으니 마지막 값 1 이
    남으면 미아가 healthy 로 보인다. 0 으로 고정해 AgentDown 이 정리를 부른다."""
    from aaestro.runtime.control import ControlClient

    async def well(self: ControlClient) -> HealthStatus:
        return HealthStatus(status=HealthState.HEALTHY)

    monkeypatch.setattr(ControlClient, "health", well)
    metrics = Metrics(registry=CollectorRegistry())
    agents = launcher(FakeDockerClient(), HangingSleep(), metrics=metrics)
    await start_sick(agents)
    await until(lambda: health_value(metrics, "0") == 1.0)

    async def failed_stop(handle, **kwargs) -> bool:
        return False

    agents.engine.stop = failed_stop  # type: ignore[method-assign]
    await agents.stop("echo", deployment=TEST_DEPLOYMENT)

    assert health_value(metrics, "0") == 0.0, "정지가 실패했는데 값이 0 이 아니다"


@pytest.mark.parametrize("health_interval_s", [10.0, None], ids=["watched", "unwatched"])
async def test_a_failed_stop_keeps_the_replica_for_a_retry(health_interval_s: float | None):
    """제거에 실패한 레플리카는 목록 · 포트 · 토큰을 쥔 채 남고, 다음 stop 이 같은 handle 로
    정리를 끝낸다 (#623). 먼저 놓으면 미아 컨테이너를 다시 지울 수단이 없고, 포트가 다른
    레플리카에 재할당된다."""
    from aaestro.runtime.ports import A2APortAllocator

    ports = A2APortAllocator(port_range=(9100, 9105))
    agents = launcher(
        FakeDockerClient(), HangingSleep(), ports=ports, health_interval_s=health_interval_s
    )
    document = yaml.safe_load((REPO_ROOT / "agents" / "echo" / "manifest.yaml").read_text("utf-8"))
    document["spec"]["a2a"] = {"enabled": True}
    launched = await agents.start(
        AgentManifest.model_validate(document), deployment=TEST_DEPLOYMENT
    )
    port = launched.a2a_port
    results = iter([False, True])
    tried: list[str] = []

    async def flaky_stop(handle, **kwargs) -> bool:
        tried.append(handle.container_id)
        return next(results)

    agents.engine.stop = flaky_stop  # type: ignore[method-assign]
    await agents.stop("echo", deployment=TEST_DEPLOYMENT)

    assert agents.replicas_of("echo") == [launched], "제거 실패한 레플리카를 목록에서 뺐다"
    assert ports.allocate(TEST_DEPLOYMENT, "other") != port, "쥔 포트가 다른 에이전트에 재할당됐다"
    assert agents.issuer.known(TEST_DEPLOYMENT, "echo") is not None, (
        "레플리카가 남았는데 토큰을 버렸다"
    )
    with pytest.raises(AaestroError):
        agents.route("echo")  # 제거되지 않은 컨테이너로 태스크를 보내지 않는다

    await agents.stop("echo", deployment=TEST_DEPLOYMENT)

    assert tried == [launched.handle.container_id] * 2, "같은 handle 로 재시도하지 않았다"
    assert not agents.replicas_of("echo")
    assert f"{TEST_DEPLOYMENT}/echo/0" not in ports.assigned
    assert agents.issuer.known(TEST_DEPLOYMENT, "echo") is None


async def test_a_late_retry_does_not_clear_the_replica_that_took_its_place():
    """제거 실패로 남은 레플리카를 두 정지가 동시에 재시도한다 (#623 리뷰).

    늦게 끝난 쪽이 키로 정리하면, 그 사이 같은 자리에 선 **새** 레플리카의 추적 · 포트 · 토큰을
    지운다. 정리는 지금 그 자리에 있는 객체가 자기일 때만 한다.
    """
    from aaestro.runtime.ports import A2APortAllocator

    ports = A2APortAllocator(port_range=(9100, 9105))
    agents = launcher(FakeDockerClient(), HangingSleep(), ports=ports)
    document = yaml.safe_load((REPO_ROOT / "agents" / "echo" / "manifest.yaml").read_text("utf-8"))
    document["spec"]["a2a"] = {"enabled": True}
    declared = AgentManifest.model_validate(document)
    await agents.start(declared, deployment=TEST_DEPLOYMENT)
    entered, gate = asyncio.Event(), asyncio.Event()
    calls = 0

    async def scripted_stop(handle, **kwargs) -> bool:
        nonlocal calls
        calls += 1
        if calls == 1:
            return False  # 첫 정지는 제거에 실패해 레플리카를 남긴다
        if calls == 2:
            entered.set()
            await gate.wait()  # 늦게 끝날 재시도
        return True

    agents.engine.stop = scripted_stop  # type: ignore[method-assign]
    await agents.stop("echo", deployment=TEST_DEPLOYMENT)
    late = asyncio.create_task(agents.stop("echo", deployment=TEST_DEPLOYMENT))
    await entered.wait()
    await agents.stop("echo", deployment=TEST_DEPLOYMENT)  # 먼저 끝나는 재시도
    fresh = await agents.start(declared, deployment=TEST_DEPLOYMENT)

    gate.set()
    await late

    assert agents.launched.get((TEST_DEPLOYMENT, "echo", 0)) is fresh, "새 레플리카의 추적을 지웠다"
    assert ports.allocate(TEST_DEPLOYMENT, "other") != fresh.a2a_port, "새 레플리카의 포트를 놓았다"
    assert agents.issuer.known(TEST_DEPLOYMENT, "echo") is not None, "새 레플리카의 토큰을 버렸다"
    agents.engine.stop = DockerEngine.stop.__get__(agents.engine)  # type: ignore[method-assign]
    await agents.stop_all()


async def test_a_late_retry_keeps_the_token_of_a_replica_still_starting():
    """늦은 정지가 끝나는 순간 새 레플리카가 **기동 중** 이면 (#623 재검).

    기동 중인 레플리카는 아직 목록에 없어 "남은 레플리카 없음" 으로 보인다 — 이때 토큰을 버리면
    컨테이너에 주입한 토큰과 클라이언트가 내미는 토큰이 갈라져 호출이 전부 막힌다.
    """
    from aaestro.runtime.tokens import AGENT_TOKEN_ENV

    docker = FakeDockerClient()
    agents = launcher(docker, HangingSleep())
    declared = AgentManifest.model_validate(
        yaml.safe_load((REPO_ROOT / "agents" / "echo" / "manifest.yaml").read_text("utf-8"))
    )
    await agents.start(declared, deployment=TEST_DEPLOYMENT)
    stop_entered, stop_gate = asyncio.Event(), asyncio.Event()
    calls = 0

    async def scripted_stop(handle, **kwargs) -> bool:
        nonlocal calls
        calls += 1
        if calls == 1:
            return False  # 첫 정지는 제거에 실패해 레플리카를 남긴다
        if calls == 2:
            stop_entered.set()
            await stop_gate.wait()  # 늦게 끝날 재시도
        return True

    agents.engine.stop = scripted_stop  # type: ignore[method-assign]
    await agents.stop("echo", deployment=TEST_DEPLOYMENT)
    late = asyncio.create_task(agents.stop("echo", deployment=TEST_DEPLOYMENT))
    await stop_entered.wait()
    await agents.stop("echo", deployment=TEST_DEPLOYMENT)  # 먼저 끝나는 재시도

    start_entered, start_gate = asyncio.Event(), asyncio.Event()
    real_start = agents.engine.start

    async def held_start(spec):
        start_entered.set()
        await start_gate.wait()  # 토큰은 이미 주입됐고 아직 목록에 없다
        return await real_start(spec)

    agents.engine.start = held_start  # type: ignore[method-assign]
    starting = asyncio.create_task(agents.start(declared, deployment=TEST_DEPLOYMENT))
    await start_entered.wait()
    stop_gate.set()
    await late
    start_gate.set()
    fresh = await starting

    injected = docker.created[-1]["environment"][AGENT_TOKEN_ENV]
    assert fresh.client._token == injected, "기동 중 레플리카의 토큰을 버려 주입값과 갈라졌다"
    assert agents.issuer.known(TEST_DEPLOYMENT, "echo") == injected
    agents.engine.stop = DockerEngine.stop.__get__(agents.engine)  # type: ignore[method-assign]
    await agents.stop_all()


@pytest.mark.parametrize("ending", ["error", "cancel"])
async def test_a_deferred_token_release_finishes_when_the_held_start_fails(ending: str):
    """정지가 기동 중 레플리카 때문에 토큰 해제를 미뤘는데 그 기동이 실패 · 취소되면 (#623 재검).

    미룬 해제를 끝낼 주체가 없으면 레플리카 0 개인 에이전트의 토큰이 남는다.
    """
    agents = launcher(FakeDockerClient(), HangingSleep())
    declared = AgentManifest.model_validate(
        yaml.safe_load((REPO_ROOT / "agents" / "echo" / "manifest.yaml").read_text("utf-8"))
    )
    await agents.start(declared, deployment=TEST_DEPLOYMENT)
    start_entered, start_gate = asyncio.Event(), asyncio.Event()

    async def held_start(spec):
        start_entered.set()
        await start_gate.wait()
        raise RuntimeError("engine start failed")

    agents.engine.start = held_start  # type: ignore[method-assign]
    starting = asyncio.create_task(agents.start(declared, replica=1, deployment=TEST_DEPLOYMENT))
    await start_entered.wait()
    await agents.stop("echo", deployment=TEST_DEPLOYMENT)  # 기동 중이라 토큰 해제를 미룬다
    assert agents.issuer.known(TEST_DEPLOYMENT, "echo") is not None

    if ending == "error":
        start_gate.set()
        with pytest.raises(RuntimeError):
            await starting
    else:
        starting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await starting

    assert not agents.replicas_of("echo")
    assert agents.issuer.known(TEST_DEPLOYMENT, "echo") is None, "미룬 토큰 해제가 끝나지 않았다"


async def test_a_failed_restart_keeps_the_token():
    """재시작 교체의 start 실패는 정지가 미룬 해제가 아니다 — 원래 레플리카가 되돌아오므로
    토큰을 지킨다 (버리면 다음 재시작이 새 토큰을 굽고 저장된 재부착 기록과 갈라진다)."""
    agents = launcher(FakeDockerClient(), HangingSleep())
    declared = AgentManifest.model_validate(
        yaml.safe_load((REPO_ROOT / "agents" / "echo" / "manifest.yaml").read_text("utf-8"))
    )
    launched = await agents.start(declared, deployment=TEST_DEPLOYMENT)
    token = agents.issuer.known(TEST_DEPLOYMENT, "echo")

    async def failing_start(spec):
        raise RuntimeError("engine start failed")

    agents.engine.start = failing_start  # type: ignore[method-assign]
    with pytest.raises(RuntimeError):
        await agents._replace(launched)

    assert agents.replicas_of("echo") == [launched]
    assert agents.issuer.known(TEST_DEPLOYMENT, "echo") == token


async def test_a_start_that_registers_cancels_the_deferred_token_release():
    """정지가 해제를 미룬 뒤 기동 하나가 성공하면 그 레플리카가 토큰을 쓴다 — 미룬 해제는 무효다
    (#623 재검). 남겨 두면 뒤의 재시작 교체가 실패하는 순간 (원래 레플리카가 되돌아오기 전)
    토큰을 버린다."""
    agents = launcher(FakeDockerClient(), HangingSleep())
    declared = AgentManifest.model_validate(
        yaml.safe_load((REPO_ROOT / "agents" / "echo" / "manifest.yaml").read_text("utf-8"))
    )
    real_start = agents.engine.start
    gates = {0: asyncio.Event(), 1: asyncio.Event()}
    entered = {0: asyncio.Event(), 1: asyncio.Event()}
    outcome = {0: "ok", 1: "fail"}

    async def held_start(spec):
        replica = int(spec.labels["aaestro.replica"])  # 이름은 해시다 (#889)
        entered[replica].set()
        await gates[replica].wait()
        if outcome[replica] == "fail":
            raise RuntimeError("engine start failed")
        return await real_start(spec)

    agents.engine.start = held_start  # type: ignore[method-assign]
    first = asyncio.create_task(agents.start(declared, replica=0, deployment=TEST_DEPLOYMENT))
    second = asyncio.create_task(agents.start(declared, replica=1, deployment=TEST_DEPLOYMENT))
    await entered[0].wait()
    await entered[1].wait()
    await agents.stop("echo", deployment=TEST_DEPLOYMENT)  # 둘 다 기동 중 — 해제를 미룬다
    gates[0].set()
    survivor = await first  # 성공한 레플리카가 토큰을 쓴다
    token = agents.issuer.known(TEST_DEPLOYMENT, "echo")

    gates[0] = asyncio.Event()
    outcome[0] = "fail"
    entered[0].clear()
    replacing = asyncio.create_task(agents._replace(survivor))
    await entered[0].wait()  # 교체 기동이 보류된 채 원래 레플리카는 목록 밖
    gates[1].set()
    with pytest.raises(RuntimeError):
        await second
    gates[0].set()
    with pytest.raises(RuntimeError):
        await replacing

    assert agents.replicas_of("echo") == [survivor]
    assert agents.issuer.known(TEST_DEPLOYMENT, "echo") == token, (
        "되돌아온 레플리카의 토큰을 버렸다"
    )


async def test_release_leaves_no_restart_the_watch_scheduled_while_it_was_cancelling():
    """재시작을 끊는 동안 감시가 새 재시작을 걸 수 있다 — 감시를 끈 뒤 한 번 더 끊는다 (#659)."""
    waits = HangingSleep()
    agents = launcher(FakeDockerClient(), waits)
    launched, _ = await start_sick(agents)
    await until(lambda: bool(waits.waits))
    first = agents._restarts[TEST_DEPLOYMENT, "echo", 0]

    # 첫 재시작이 끊기는 사이 감시가 한 번 더 Unhealthy 를 보고하게 한다
    original = agents._cancel_restart

    async def cancel_then_report(key: tuple[str, int]) -> None:
        await original(key)
        if agents._monitors.get(key) is not None and not reported:
            reported.append(True)
            agents._schedule_restart(launched)

    reported: list[bool] = []
    agents._cancel_restart = cancel_then_report  # type: ignore[method-assign]
    await agents.release("echo", replica=0, deployment=TEST_DEPLOYMENT)
    await spin(50)

    assert reported, "경합이 재현되지 않았다"
    assert first.done()
    assert not [t for t in agents._restarts.values() if not t.done()]
    assert launched.lifecycle.state is AgentState.STOPPED
    await agents.stop_all()


async def test_release_during_a_replacement_cancels_it_and_keeps_the_original_stopped():
    """교체가 레플리카를 목록에서 뺀 틈의 `release` 도 재시작을 끊는다 (#659)."""
    client = GatedDockerClient()
    agents = launcher(client, Recorder(), health_interval_s=None)
    launched = await agents.start(manifest(), deployment=TEST_DEPLOYMENT)
    await hold_a_replacement(agents, client, launched)
    replacing = agents._restarts[TEST_DEPLOYMENT, "echo", 0]

    await stop_while_held(client, agents.release("echo", replica=0, deployment=TEST_DEPLOYMENT))
    await spin(20)

    assert replacing.done(), "재시작이 끊기지 않았다"
    assert agents.launched == {(TEST_DEPLOYMENT, "echo", 0): launched}, (
        "원래 레플리카가 목록에 돌아오지 않았다"
    )
    assert launched.lifecycle.state is AgentState.STOPPED
    assert not agents._restarts
    # 취소된 교체가 만든 컨테이너는 정리되고, 놓은 원래 컨테이너는 그대로다 (#648)
    assert SECOND_CONTAINER in client.removed, "교체가 만든 컨테이너가 남았다"
    await agents.stop_all()


async def _failed_task() -> asyncio.Task[None]:
    async def boom() -> None:
        raise RuntimeError("boom")

    task = asyncio.create_task(boom(), name="restart-failed-echo")
    await asyncio.wait([task])
    return task


@pytest.mark.parametrize(
    ("registry", "cleanup"), [("_restarts", "_cancel_restart"), ("_monitors", "_unwatch")]
)
async def test_cleanup_reports_the_error_of_an_already_failed_task(registry, cleanup):
    """이미 예외로 끝난 재시작 · 감시 태스크의 예외가 조용히 사라지지 않는다 (#499)."""
    from structlog.testing import capture_logs

    agents = launcher(FakeDockerClient(), Recorder())
    launched, _ = await start_sick(agents)
    await agents._unwatch(launched)
    key = (TEST_DEPLOYMENT, "echo", 0)
    getattr(agents, registry)[key] = await _failed_task()

    with capture_logs() as logs:
        arg = key if cleanup == "_cancel_restart" else launched
        await getattr(agents, cleanup)(arg)

    warnings = [e for e in logs if e["event"] == "task had already failed"]
    assert len(warnings) == 1 and warnings[0]["task"] == "restart-failed-echo"
    assert warnings[0]["log_level"] == "warning"
    assert isinstance(warnings[0]["exc_info"], RuntimeError)
    assert key not in getattr(agents, registry)
    await agents.stop_all()


async def test_the_tasks_the_launcher_creates_carry_the_agent_and_replica_in_their_names():
    """WARN `task had already failed` 의 `task=` 로 어느 에이전트의 태스크인지 읽힌다 (#499)."""
    waits = HangingSleep()
    agents = launcher(FakeDockerClient(), waits)
    await start_sick(agents)
    await until(lambda: bool(waits.waits))
    key = (TEST_DEPLOYMENT, "echo", 0)

    assert agents._monitors[key].get_name() == f"health-{TEST_DEPLOYMENT}-echo-0"
    assert agents._restarts[key].get_name() == f"restart-{TEST_DEPLOYMENT}-echo-0"
    await agents.stop_all()
