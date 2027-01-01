"""One corrupted row — a user's limits or a deployment — must not stop the control plane (#1261).

재시작한 control plane 이 실제 sqlite 파일을 `create_app` 의 lifespan 으로 읽는다. 손상에 걸린
배포만 ``lost`` 이고 나머지는 붙는다. 저장소 전체 장애는 그대로 기동을 막고 기록을 쓰지 않는다.
"""

from __future__ import annotations

import asyncio
import contextlib
import sqlite3
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import httpx
import pytest
from structlog.testing import capture_logs

from aaestro.access.registry import AccessRegistry
from aaestro.access.store import InMemoryAccessStore
from aaestro.authoring import Author
from aaestro.catalog import Catalog
from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.orchestrator.accounts import SqliteAccountStore
from aaestro.orchestrator.control import create_app
from aaestro.orchestrator.owners import OPERATOR
from aaestro.orchestrator.runstore import InMemoryRunStore
from aaestro.runtime.deployments import (
    DeploymentManager,
    InMemoryDeploymentStore,
    SqliteDeploymentStore,
)
from aaestro.runtime.docker.engine import DockerEngine
from aaestro.runtime.launcher import AgentLauncher
from aaestro.runtime.names import NameKind, NameRow, hashed_name
from aaestro.runtime.secret_source import EnvSecretSource
from aaestro.runtime.sidecars import prehash_sidecar_network
from tests.fixtures.waiting import until
from tests.unit.runtime.test_deployments import (
    ALPHA,
    BETA,
    FIRST,
    PAIR,
    SECOND,
    NoSleep,
    Tick,
    TrackingDocker,
    graph_doc,
    with_sidecar,
    write,
)
from tests.unit.runtime.test_deployments import docker as docker  # noqa: F401
from tests.unit.runtime.test_deployments import healthy as healthy  # noqa: F401
from tests.unit.runtime.test_deployments import workspace as workspace  # noqa: F401
from tests.unit.runtime.test_launcher import HeldClient
from tests.unit.runtime.test_user_limits import two_graphs

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path

MARKER = "corrupt-marker"
BAD_TEXT = b"\xff" + MARKER.encode()
TOKEN = "control-token"  # noqa: S105 — 테스트 대역


@dataclass
class World:
    """한 번 배포한 뒤 내려간 control plane 의 파일과 떠 있는 컨테이너."""

    workspace: Path
    docker: TrackingDocker
    accounts_path: Path
    deployments_path: Path
    access: InMemoryAccessStore
    ids: dict[str, str]

    def manager(self) -> DeploymentManager:
        """`orchestrator/__main__` 과 같은 배선의 새 프로세스."""
        catalog = Catalog.under(self.workspace)
        accounts = SqliteAccountStore(self.accounts_path)
        return DeploymentManager(
            catalog=catalog,
            author=Author(catalog=catalog),
            launcher=AgentLauncher(
                engine=DockerEngine(client=self.docker),
                health_interval_s=10.0,
                health_sleep=Tick(),
                restart_sleep=NoSleep(),
            ),
            store=SqliteDeploymentStore(path=self.deployments_path),
            secrets=EnvSecretSource({"ANTHROPIC_API_KEY": "k"}),
            access=AccessRegistry(store=self.access, catalog=catalog),
            user_limits=lambda p: None if p == OPERATOR else accounts.user_limits(p),
            operator_key_allowed=lambda p: p == OPERATOR or accounts.operator_key_allowed(p),
            ready_timeout_s=5.0,
            ready_poll_s=0.0,
            sleep=NoSleep(),
        )

    def sql(self, path: Path, statement: str, *args: object) -> list[tuple[Any, ...]]:
        with contextlib.closing(sqlite3.connect(path)) as conn, conn:
            conn.text_factory = bytes
            return conn.execute(statement, args).fetchall()

    def spoil_limits(self, value: object, name: str = "alice") -> None:
        slot = "CAST(? AS TEXT)" if value == BAD_TEXT else "?"
        self.sql(
            self.accounts_path,
            f"UPDATE account_limits SET limits = {slot} WHERE name = ?",  # noqa: S608 — 상수
            value,
            name,
        )

    def spoil(self, column: str, value: object, who: str = "alice") -> None:
        slot = "CAST(? AS TEXT)" if value == BAD_TEXT else "?"
        self.sql(
            self.deployments_path,
            f"UPDATE deployments SET {column} = {slot} WHERE deployment_id = ?",  # noqa: S608 — 상수
            value,
            self.ids[who],
        )

    def spoil_names(
        self, column: str, value: object, who: str = "alice", *, kind: str = "agent"
    ) -> None:
        slot = "CAST(? AS TEXT)" if value == BAD_TEXT else "?"
        self.sql(
            self.deployments_path,
            f"UPDATE container_names SET {column} = {slot} "  # noqa: S608 — 상수
            "WHERE deployment_id = ? AND kind = ?",
            value,
            self.ids[who],
            kind,
        )

    def row(self, who: str = "alice") -> list[tuple[Any, ...]]:
        return self.sql(
            self.deployments_path,
            "SELECT * FROM deployments WHERE deployment_id = ?",
            self.ids[who],
        )

    def rows(self) -> list[tuple[Any, ...]]:
        return self.sql(self.deployments_path, "SELECT * FROM deployments ORDER BY deployment_id")

    def live_identities(self) -> set[str]:
        """회수되지 않은 신원이 있는 배포."""
        found = self.access._identities.values()
        return {
            who
            for who, deployment_id in self.ids.items()
            if any(i.deployment_id == deployment_id and i.revoked_at is None for i in found)
        }

    def containers(self, who: str) -> set[str]:
        """그 배포의 라벨을 단 살아 있는 컨테이너 (사이드카 포함)."""
        label = {"aaestro.deployment": self.ids[who]}
        return set(self.docker.labeled(label)) - set(self.docker.removed)


@pytest.fixture
async def world(workspace, docker, healthy, tmp_path) -> World:  # noqa: F811
    """alice · 운영자가 같은 에이전트 (사이드카 포함) 를, bob 이 다른 에이전트를 띄웠다."""
    two_graphs(workspace)
    with_sidecar(workspace, ALPHA)
    built = World(
        workspace=workspace,
        docker=docker,
        accounts_path=tmp_path / "accounts.db",
        deployments_path=tmp_path / "deployments.db",
        access=InMemoryAccessStore(),
        ids={},
    )
    accounts = SqliteAccountStore(built.accounts_path)
    for name in ("alice", "bob"):
        accounts.create(name, "h", accounts.issue_invite().code, max_accounts=10)
        accounts.set_limits(name, {}, operator_key=True)
    manager = built.manager()
    for who, graph, deployer in (
        ("alice", FIRST, "alice"),
        ("bob", SECOND, "bob"),
        ("operator", FIRST, OPERATOR),
    ):
        built.ids[who] = (await manager.deploy(graph, deployer=deployer)).deployment_id
    # 프로세스가 죽은 것과 같다 — 감시만 멈추고 컨테이너는 남긴다
    for launched in list(manager.launcher.launched.values()):
        await manager.launcher.release(
            launched.agent, deployment=launched.deployment, replica=launched.replica
        )
    return built


@contextlib.asynccontextmanager
async def running(
    manager: DeploymentManager,
) -> AsyncIterator[httpx.AsyncClient]:
    """lifespan 을 지난 control plane 의 운영자 클라이언트."""
    app = create_app(InMemoryRunStore(), token=TOKEN, deployments=manager)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://control",
            headers={"Authorization": f"Bearer {TOKEN}"},
        ) as client,
    ):
        yield client


async def statuses(client: httpx.AsyncClient, world: World) -> dict[str, str]:
    response = await client.get("/v1/deployments")
    assert response.status_code == 200, response.text
    assert MARKER not in response.text
    by_id = {item["deployment_id"]: item["status"] for item in response.json()["items"]}
    return {who: by_id[deployment_id] for who, deployment_id in world.ids.items()}


def attached(manager: DeploymentManager, world: World) -> set[str]:
    live = {deployment for deployment, _agent, _replica in manager.launcher.launched}
    return {who for who, deployment_id in world.ids.items() if deployment_id in live}


def errors(logs: list[Any], event: str) -> list[Any]:
    assert MARKER not in repr(logs)
    return [e for e in logs if e["event"] == event and e["log_level"] == "error"]


# --- 상한 행 --------------------------------------------------------------------------

LIMITS = [
    pytest.param(MARKER, id="broken-json"),
    pytest.param("true", id="true"),
    pytest.param('"3"', id="string"),
    pytest.param('{"agents": true}', id="bool-count"),
    pytest.param('{"agents": "3"}', id="string-count"),
    pytest.param(f'{{"{MARKER}": 1}}', id="unknown-key"),
    pytest.param(f'{{"cpu": "{MARKER}"}}', id="bad-cpu"),
    pytest.param(b"{}", id="blob"),
    pytest.param(BAD_TEXT, id="bad-utf8"),
]
LIMITS_EVENT = "user limits could not be decoded; their deployments are not reattached"
ROW_EVENT = "deployment row could not be decoded; kept as lost until torn down"


@pytest.mark.parametrize("value", LIMITS)
async def test_startup_with_a_corrupted_limits_row_loses_only_that_users_deployments(world, value):
    world.spoil_limits(value)
    manager = world.manager()

    with capture_logs() as logs:
        async with running(manager) as client:
            assert await statuses(client, world) == {
                "alice": "lost",
                "bob": "ready",
                "operator": "ready",
            }
            assert attached(manager, world) == {"bob", "operator"}

    [logged] = errors(logs, LIMITS_EVENT)
    assert (logged["deployer"], logged["error_code"]) == ("alice", ErrorCode.STOR_003)
    assert MARKER not in repr(world.row())
    # lost 로 둔 배포의 신원은 강제 지점을 통과하지 못하고, 붙은 배포의 것은 그대로다
    assert world.live_identities() == {"bob", "operator"}


async def test_corrupted_limits_are_logged_once_per_account_and_still_refuse_new_deployments(world):
    other = world.manager()
    world.ids["alice-2"] = (await other.deploy(SECOND, deployer="alice")).deployment_id
    world.spoil_limits(MARKER)
    manager = world.manager()

    with capture_logs() as logs:
        async with running(manager) as client:
            found = await statuses(client, world)
            with pytest.raises(AaestroError) as refused:
                await manager.deploy(SECOND, deployer="alice")

    assert (found["alice"], found["alice-2"]) == ("lost", "lost")
    assert len(errors(logs, LIMITS_EVENT)) == 1
    assert refused.value.code == ErrorCode.STOR_003
    await other.launcher.stop_all()


async def test_corrupted_limits_leave_an_already_lost_row_as_it_is(world):
    world.spoil("status", "lost")
    world.spoil("error", "an earlier reason")
    world.spoil_limits(MARKER)
    before = world.row()

    async with running(world.manager()) as client:
        assert (await statuses(client, world))["alice"] == "lost"
        assert world.row() == before


async def test_corrupted_limits_and_deployment_row_together_leave_the_row_untouched(world):
    world.spoil("version", BAD_TEXT)
    world.spoil_limits(MARKER)
    before = world.row()

    async with running(world.manager()) as client:
        assert await statuses(client, world) == {
            "alice": "lost",
            "bob": "ready",
            "operator": "ready",
        }
        assert world.row() == before


@pytest.mark.parametrize("how", ["unopenable", "query"])
async def test_an_account_store_outage_blocks_startup_and_loses_nothing(world, how):
    before = world.rows()
    if how == "query":
        manager = world.manager()
        world.sql(world.accounts_path, "ALTER TABLE account_limits RENAME COLUMN limits TO gone")
    else:
        world.accounts_path.unlink()
        world.accounts_path.mkdir()
        manager = world.manager()

    with pytest.raises(AaestroError) as caught:
        async with running(manager):
            pass

    assert caught.value.code == ErrorCode.STOR_003
    assert world.rows() == before


# --- 배포 행 --------------------------------------------------------------------------

COLUMNS = (
    "agents",
    "declared",
    "model_overrides",
    "deployer",
    "graph",
    "version",
    "status",
    "error",
    "updated_at",
    "a2a_secret",
)
ROWS = [
    *(pytest.param(c, BAD_TEXT, id=f"{c}-bad-utf8") for c in COLUMNS),
    *(pytest.param(c, MARKER.encode(), id=f"{c}-blob") for c in COLUMNS),
    *(pytest.param(c, MARKER, id=f"{c}-text") for c in ("agents", "declared", "model_overrides")),
    pytest.param("status", MARKER, id="status-unknown"),
    pytest.param("declared", '["\\ud800"]', id="declared-surrogate"),
    pytest.param("model_overrides", '{"\\ud800": {}}', id="model_overrides-surrogate"),
    pytest.param("model_overrides", '{"n": {"name": "\\udfff"}}', id="model_overrides-value"),
    pytest.param("model_overrides", '{"n": {"max_tokens": NaN}}', id="model_overrides-nan"),
]


@pytest.mark.parametrize(("column", "value"), ROWS)
async def test_a_corrupted_deployment_row_is_lost_alone_and_can_be_torn_down(world, column, value):
    world.spoil(column, value)
    before, others = world.row(), world.containers("operator") | world.containers("bob")
    assert len(world.containers("alice")) == 2, "에이전트와 사이드카가 떠 있어야 한다"
    manager = world.manager()
    alice = world.ids["alice"]

    with capture_logs() as logs:
        async with running(manager) as client:
            expected = {"alice": "lost", "bob": "ready", "operator": "ready"}
            assert await statuses(client, world) == expected
            assert attached(manager, world) == {"bob", "operator"}
            shown = (await client.get(f"/v1/deployments/{alice}")).json()
            assert (shown["status"], column in shown["error"]) == ("lost", True)
            assert world.row() == before, "해체 전에 손상 행을 고쳐 썼다"
            # 해체 전에도 손상 배포의 신원은 강제 지점을 통과하지 못한다
            assert world.live_identities() == {"bob", "operator"}

            torn = await client.delete(f"/v1/deployments/{alice}")

            assert (torn.status_code, torn.json()["status"]) == (200, "stopped"), torn.text
            assert (await client.get(f"/v1/deployments/{alice}")).json()["status"] == "stopped"
            assert world.containers("alice") == set()
            assert world.containers("operator") | world.containers("bob") == others
            assert manager.store.names_of(alice) == []

    [logged] = errors(logs, ROW_EVENT)
    assert (logged["deployment_id"], logged["columns"]) == (alice, [column])


@pytest.mark.parametrize(("column", "value"), ROWS)
async def test_a_corrupted_deployment_row_alone_keeps_its_agent_in_use_until_torn_down(
    world, column, value
):
    await world.manager().teardown(world.ids["operator"])  # 같은 에이전트를 쥔 다른 배포를 뺀다
    world.spoil(column, value)
    manager = world.manager()

    async with running(manager) as client:
        assert manager.in_use("agent", ALPHA)
        torn = await client.delete(f"/v1/deployments/{world.ids['alice']}")

        assert torn.json()["status"] == "stopped", torn.text
        assert not manager.in_use("agent", ALPHA)


async def test_a_row_corrupted_while_serving_does_not_fail_the_list_or_other_users_deploys(world):
    manager = world.manager()

    async with running(manager) as client:
        world.spoil("agents", MARKER)

        assert (await statuses(client, world))["alice"] == "lost"
        created = await client.post("/v1/deployments", json={"graph": SECOND})
        assert created.status_code == 201, created.text


@pytest.mark.parametrize("columns", [("declared",), ("declared", "agents")], ids=["one", "both"])
async def test_a_corrupted_row_of_a_stopped_deployment_is_lost_until_torn_down(world, columns):
    first = world.manager()
    await first.teardown(world.ids["alice"])
    for column in columns:
        world.spoil(column, BAD_TEXT)
    manager = world.manager()

    async with running(manager) as client:
        assert (await statuses(client, world))["alice"] == "lost"
        torn = await client.delete(f"/v1/deployments/{world.ids['alice']}")
        assert torn.json()["status"] == "stopped"


async def test_teardown_finds_containers_by_the_name_table_when_both_name_columns_are_corrupted(
    world,
):
    world.spoil("agents", BAD_TEXT)
    world.spoil("declared", MARKER)
    others = world.containers("operator")
    manager = world.manager()

    async with running(manager) as client:
        torn = await client.delete(f"/v1/deployments/{world.ids['alice']}")

        assert torn.json()["status"] == "stopped", torn.text
        assert world.containers("alice") == set()
        assert world.containers("operator") == others


NAME_COLUMNS = ("agent", "kind", "name", "member", "deployment_id")


@pytest.mark.parametrize("value", [BAD_TEXT, MARKER.encode(), None], ids=["utf8", "blob", "gone"])
@pytest.mark.parametrize("column", NAME_COLUMNS)
async def test_teardown_finds_containers_by_label_when_no_name_is_readable(world, column, value):
    world.spoil("agents", BAD_TEXT)
    world.spoil("declared", BAD_TEXT)
    if value is None:
        world.sql(world.deployments_path, "DELETE FROM container_names")
    else:
        world.spoil_names(column, value)
    before, others = world.row(), world.containers("operator")
    manager, alice = world.manager(), world.ids["alice"]

    with capture_logs() as logs:
        async with running(manager) as client:
            assert (await statuses(client, world))["alice"] == "lost"
            assert world.row() == before
            torn = await client.delete(f"/v1/deployments/{alice}")

    assert (torn.status_code, torn.json()["status"]) == (200, "stopped"), torn.text
    assert MARKER not in torn.text
    assert world.containers("alice") == set()
    assert world.containers("operator") == others
    assert hashed_name(NameKind.NETWORK, alice, ALPHA) in world.docker.removed_networks
    assert manager.store.names_of(alice) == []
    assert len(errors(logs, ROW_EVENT)) == 1


async def test_teardown_reads_agents_from_the_name_rows_that_are_still_readable(world):
    """컨테이너가 없으면 라벨도 없다 — 남은 네트워크 행이 에이전트를 아는 유일한 단서다."""
    await world.manager().teardown(world.ids["operator"])  # 같은 에이전트를 쥔 다른 배포를 뺀다
    for column in ("agents", "declared"):
        world.spoil(column, BAD_TEXT)
    world.spoil_names("kind", BAD_TEXT)
    for container in world.containers("alice"):
        world.docker.remove(container)
    manager, alice = world.manager(), world.ids["alice"]

    async with running(manager) as client:
        assert manager.in_use("agent", ALPHA)
        torn = await client.delete(f"/v1/deployments/{alice}")

    assert torn.json()["status"] == "stopped", torn.text
    assert not manager.in_use("agent", ALPHA)
    assert hashed_name(NameKind.NETWORK, alice, ALPHA) in world.docker.removed_networks


@pytest.mark.parametrize("how", ["list", "read", "unlabeled"])
async def test_teardown_that_cannot_identify_containers_writes_nothing_until_it_can(
    world, how, monkeypatch
):
    world.spoil("agents", BAD_TEXT)
    world.spoil("declared", BAD_TEXT)
    world.sql(world.deployments_path, "DELETE FROM container_names")
    before, containers = world.row(), world.containers("alice")
    manager, alice = world.manager(), world.ids["alice"]

    def unreachable(*_args: object) -> object:
        raise RuntimeError("daemon hiccup")

    async with running(manager) as client:
        with monkeypatch.context() as patched:
            if how == "unlabeled":
                patched.setattr(
                    world.docker, "labels_of", lambda _id: {"aaestro.deployment": alice}
                )
            else:
                method = "labeled" if how == "list" else "labels_of"
                patched.setattr(world.docker, method, unreachable)
            refused = await client.delete(f"/v1/deployments/{alice}")

        assert refused.status_code == 500
        assert refused.json()["error"]["code"] == ErrorCode.STOR_003
        assert world.row() == before
        assert world.containers("alice") == containers
        assert "alice" not in world.live_identities()

        torn = await client.delete(f"/v1/deployments/{alice}")

    assert torn.json()["status"] == "stopped", torn.text
    assert world.containers("alice") == set()


async def test_teardown_that_cannot_identify_containers_still_revokes_the_identities(
    world, monkeypatch
):
    """떠 있는 동안 손상된 배포는 재부착의 회수를 지나지 않았다 — 해체가 회수한다."""
    manager = world.manager()

    async with running(manager) as client:
        world.spoil("declared", BAD_TEXT)
        assert "alice" in world.live_identities()
        with monkeypatch.context() as patched:
            patched.setattr(world.docker, "labels_of", lambda _id: {})
            refused = await client.delete(f"/v1/deployments/{world.ids['alice']}")

        assert refused.status_code == 500
        assert "alice" not in world.live_identities()


async def test_a_container_that_survives_teardown_keeps_a_corrupted_deployment_lost(
    world, monkeypatch
):
    """제거에 실패하면 ``stopped`` 가 아니고, 다음 해체가 같은 이름으로 다시 지운다."""
    for column in ("agents", "declared", "graph"):
        world.spoil(column, BAD_TEXT)
    world.sql(world.deployments_path, "DELETE FROM container_names")
    manager, alice = world.manager(), world.ids["alice"]

    def refuse(_container_id: str) -> None:
        raise RuntimeError("device busy")

    async with running(manager) as client:
        with monkeypatch.context() as patched:
            patched.setattr(world.docker, "remove", refuse)
            torn = await client.delete(f"/v1/deployments/{alice}")
        assert torn.json()["status"] == "lost", torn.text
        stored = manager.store.get(alice)
        assert (stored.status, stored.declared, stored.unreadable) == ("lost", (ALPHA,), ())

        torn = await client.delete(f"/v1/deployments/{alice}")

    assert torn.json()["status"] == "stopped", torn.text
    assert world.containers("alice") == set()


async def test_remove_orphans_counts_a_failed_removal_as_left(world, monkeypatch):
    def refuse(_container_id: str) -> None:
        raise RuntimeError("device busy")

    manager = world.manager()
    monkeypatch.setattr(world.docker, "remove", refuse)

    assert await manager._remove_orphans(ALPHA, world.ids["alice"]) is True


@pytest.mark.parametrize("value", [BAD_TEXT, MARKER.encode()], ids=["bad-utf8", "blob"])
@pytest.mark.parametrize("kind", ["agent", "network", "sidecar"])
@pytest.mark.parametrize("column", NAME_COLUMNS)
async def test_a_corrupted_name_row_does_not_keep_an_intact_deployment_from_stopping(
    world, column, kind, value
):
    world.spoil_names(column, value, kind=kind)
    others = world.containers("operator")
    manager, alice = world.manager(), world.ids["alice"]

    async with running(manager) as client:
        torn = await client.delete(f"/v1/deployments/{alice}")

        assert (torn.status_code, torn.json()["status"]) == (200, "stopped"), torn.text
        assert world.containers("alice") == set()
        assert world.containers("operator") == others
        assert manager.store.names_of(alice) == []
        assert hashed_name(NameKind.NETWORK, alice, ALPHA) in world.docker.removed_networks


@pytest.mark.parametrize("record", ["intact", "damaged"])
@pytest.mark.parametrize("kind", ["agent", "sidecar"])
async def test_a_damaged_name_row_leaves_the_names_of_readable_rows_alone(world, kind, record):
    """재부착이 넘겨받은 옛 이름은 해시로 다시 만들 수 없다 — 다른 행의 손상이 지우면 안 된다."""
    former = "aaestro-former--mcp"
    world.spoil_names("name", former, kind="network")
    world.spoil_names("member", BAD_TEXT, kind=kind)
    if record == "damaged":
        for column in ("agents", "declared"):
            world.spoil(column, BAD_TEXT)
    manager, alice = world.manager(), world.ids["alice"]

    async with running(manager) as client:
        torn = await client.delete(f"/v1/deployments/{alice}")

    assert torn.json()["status"] == "stopped", torn.text
    assert former in world.docker.removed_networks
    assert world.containers("alice") == set()
    assert manager.store.names_of(alice) == []


async def test_teardown_ends_when_a_damaged_row_also_holds_a_name_to_rebuild(world):
    world.spoil_names("deployment_id", MARKER.encode(), kind="network")
    world.spoil_names("kind", BAD_TEXT)
    manager = world.manager()

    async with running(manager) as client:
        torn = await client.delete(f"/v1/deployments/{world.ids['alice']}")

        assert torn.json()["status"] == "stopped", torn.text
        assert world.containers("alice") == set()


@pytest.mark.parametrize("declared", ["readable", "unreadable"])
@pytest.mark.parametrize("removal_fails", [False, True])
async def test_a_damaged_name_row_does_not_hide_a_start_still_being_cleaned_up(
    world, removal_fails, declared
):
    """취소된 기동의 정리가 끝나기 전에는 몇 번을 해체해도 ``stopped`` 가 아니다."""
    held = world.docker = HeldClient("create")
    manager = world.manager()
    manager.launcher.engine.cancel_wait_s = 0.01  # 취소된 기동의 정리를 엔진이 넘겨받게 한다
    deploying = asyncio.create_task(manager.deploy(SECOND))
    try:
        await until(lambda: len(held.held) >= 1)
        deploying.cancel()
        await until(deploying.done, timeout_s=1.0)
        [record] = [r for r in manager.store.list() if r.deployment_id not in world.ids.values()]
        assert (record.status, record.agents, record.declared) == ("lost", (), (BETA,))
        world.ids["cut"] = record.deployment_id
        world.spoil_names("agent", BAD_TEXT, "cut")
        if declared == "unreadable":
            world.spoil("declared", BAD_TEXT, "cut")

        for _ in range(2):
            assert (await manager.teardown(record.deployment_id)).status == "lost"
        held._remove_failures = int(removal_fails)
    finally:
        held.release()
    await manager.launcher.engine.settle_cleanups()
    assert bool(world.containers("cut")) is removal_fails

    assert (await manager.teardown(record.deployment_id)).status == "stopped"
    assert world.containers("cut") == set()


async def cut_while_creating(
    world: World, manager: DeploymentManager, held: HeldClient, graph: str, *, created: int
) -> str:
    """컨테이너 ``created`` 개를 세운 뒤 다음 생성이 붙잡힌 배포를 취소한다 — ``lost`` 로 남는다."""
    manager.launcher.engine.cancel_wait_s = 0.01
    deploying = asyncio.create_task(manager.deploy(graph))
    for index in range(created):
        await until(lambda index=index: len(held.held) > index)
        held.held[index].set()
    await until(lambda: len(held.held) > created)
    deploying.cancel()
    await until(deploying.done, timeout_s=2.0)
    [record] = [r for r in manager.store.list() if r.deployment_id not in world.ids.values()]
    assert (record.status, record.agents) == ("lost", ())
    world.ids["cut"] = record.deployment_id
    world.spoil("declared", BAD_TEXT, "cut")
    return record.deployment_id


@pytest.mark.parametrize("restarted", [False, True])
async def test_teardown_still_finds_an_agent_it_could_not_name_at_first(world, restarted):
    """이름을 일부만 읽은 해체 뒤에 나타난 컨테이너도 다음 해체 (새 프로세스 포함) 가 지운다."""
    write(world.workspace / "graphs" / f"{PAIR}.yaml", graph_doc(PAIR, [ALPHA, BETA]))
    held = world.docker = HeldClient("create")
    manager = world.manager()
    try:
        # alpha 의 사이드카 · 에이전트가 서고 beta 의 생성이 붙잡혔다
        cut = await cut_while_creating(world, manager, held, PAIR, created=2)
        world.sql(
            world.deployments_path,
            "UPDATE container_names SET agent = CAST(? AS TEXT) "
            "WHERE deployment_id = ? AND agent = ?",
            BAD_TEXT,
            cut,
            BETA,
        )
        lost = await manager.teardown(cut)
        assert (lost.status, lost.error) == ("lost", f"agent containers not removed: {BETA}")
        held._remove_failures = 1
    finally:
        held.release()
    await manager.launcher.engine.settle_cleanups()
    assert world.containers("cut"), "정리가 실패해 컨테이너가 남아야 한다"

    torn = await (world.manager() if restarted else manager).teardown(cut)

    assert torn.status == "stopped", torn.error
    assert world.containers("cut") == set()
    assert restarted or not manager.launcher.holds(cut)


async def test_a_leftover_removed_by_hand_does_not_keep_the_deployment_lost(world):
    held = world.docker = HeldClient("create")
    manager = world.manager()
    try:
        cut = await cut_while_creating(world, manager, held, SECOND, created=0)
        world.spoil_names("agent", BAD_TEXT, "cut")
        held._remove_failures = 1
    finally:
        held.release()
    await manager.launcher.engine.settle_cleanups()
    assert manager.launcher.orphans_of(BETA, deployment=cut)
    for container in world.containers("cut"):
        held.remove(container)  # docker rm

    torn = await manager.teardown(cut)

    assert torn.status == "stopped", torn.error
    assert not manager.launcher.holds(cut)


async def test_sidecars_removed_by_hand_do_not_keep_an_unnamed_deployment_lost(world):
    for column in ("agents", "declared"):
        world.spoil(column, BAD_TEXT)
    world.sql(world.deployments_path, "DELETE FROM container_names")
    manager, alice = world.manager(), world.ids["alice"]
    await manager.reattach()
    assert (alice, ALPHA) in manager.launcher.sidecars_reserved
    for container in world.containers("alice"):
        world.docker.remove(container)  # docker rm

    torn = await manager.teardown(alice)

    assert torn.status == "stopped", torn.error
    assert not manager.launcher.holds(alice)


async def test_teardown_of_an_intact_lost_record_finds_the_agents_it_does_not_name(world):
    """앞선 프로세스의 해체가 이름을 다 모르고 새로 쓴 기록 — launcher 도 모르니 라벨로 찾는다."""
    world.spoil("status", "lost")
    world.spoil("agents", "[]")
    world.spoil("declared", f'["{BETA}"]')
    others = world.containers("bob") | world.containers("operator")

    torn = await world.manager().teardown(world.ids["alice"])

    assert torn.status == "stopped", torn.error
    assert world.containers("alice") == set()
    assert world.containers("bob") | world.containers("operator") == others


async def test_an_intact_lost_deployment_stays_lost_while_docker_cannot_be_asked(
    world, monkeypatch
):
    world.spoil("status", "lost")
    manager, alice = world.manager(), world.ids["alice"]

    with monkeypatch.context() as patched:
        patched.setattr(world.docker, "labeled", unlisted_by_deployment(world))
        torn = await manager.teardown(alice)
    assert (torn.status, torn.error) == ("lost", "deployment containers could not be listed")
    assert "alice" not in world.live_identities()

    assert (await manager.teardown(alice)).status == "stopped"


def forget_alpha(world: World, *, damaged: tuple[str, ...] = ()) -> None:
    """ALPHA 를 모르는 손상 없는 ``lost`` 기록 — ``damaged`` 종류의 이름 행은 에이전트 열을 깬다."""
    world.spoil("status", "lost")
    world.spoil("agents", "[]")
    world.spoil("declared", f'["{BETA}"]')
    for kind in damaged:
        world.spoil_names("agent", BAD_TEXT, kind=kind)


def unlisted_by_deployment(world: World, *, times: int | None = None) -> Any:
    """배포 라벨 조회만 (``times`` 번, 없으면 늘) 실패하는 ``labeled``."""
    real, asked = world.docker.labeled, []

    def labeled(labels: dict[str, str]) -> tuple[str, ...]:
        if "aaestro.deployment" in labels:
            asked.append(labels)
            if times is None or len(asked) <= times:
                raise RuntimeError("daemon hiccup")
        return real(labels)

    return labeled


async def lose_the_name_of_alpha(
    world: World, manager: DeploymentManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    """첫 해체가 ALPHA 의 손상된 이름 행을 버린다 — 라벨 조회가 실패해 ALPHA 를 모른 채로."""
    forget_alpha(world, damaged=("agent", "network", "sidecar"))
    with monkeypatch.context() as patched:
        patched.setattr(world.docker, "labeled", unlisted_by_deployment(world))
        torn = await manager.teardown(world.ids["alice"])
    assert (torn.status, torn.error) == ("lost", "deployment containers could not be listed")
    assert ALPHA not in {r.agent for r in manager.store.names_of(world.ids["alice"])}


@pytest.mark.parametrize("stuck", [None, "hashed", "former"])
async def test_teardown_removes_the_network_of_an_agent_whose_name_row_is_gone(
    world, monkeypatch, stuck
):
    """행이 없어도 실제 해시 이름을 지운다 — 두 이름 중 하나라도 못 지우면 ``lost`` 다 (#1283)."""
    manager, alice = world.manager(), world.ids["alice"]
    await lose_the_name_of_alpha(world, manager, monkeypatch)
    networks = {
        "hashed": hashed_name(NameKind.NETWORK, alice, ALPHA),
        "former": prehash_sidecar_network(alice, ALPHA),
    }
    real = world.docker.remove_network

    def busy(name: str) -> None:
        if name == networks[stuck]:
            raise RuntimeError("network has active endpoints")
        real(name)

    if stuck:
        with monkeypatch.context() as patched:
            patched.setattr(world.docker, "remove_network", busy)
            torn = await manager.teardown(alice)
        assert (torn.status, torn.error) == ("lost", f"agent containers not removed: {ALPHA}")
        assert networks[stuck] not in world.docker.removed_networks

    torn = await manager.teardown(alice)

    assert torn.status == "stopped", torn.error
    assert set(networks.values()) <= set(world.docker.removed_networks)
    assert world.containers("alice") == set()


@pytest.mark.parametrize("damaged", [(), ("network",), ("network", "agent")])
async def test_teardown_reads_the_agents_only_the_name_table_still_knows(world, damaged):
    """컨테이너가 없어 라벨도 없다 — 읽히는 행이 하나라도 있으면 그 에이전트의 네트워크를 지운다."""
    forget_alpha(world, damaged=damaged)
    for container in world.containers("alice"):
        world.docker.remove(container)

    torn = await world.manager().teardown(world.ids["alice"])

    assert torn.status == "stopped", torn.error
    network = hashed_name(NameKind.NETWORK, world.ids["alice"], ALPHA)
    assert network in world.docker.removed_networks


async def test_an_agent_found_only_at_the_end_of_teardown_is_recorded_for_the_next_one(
    world, monkeypatch
):
    """사유에만 적으면 운영자가 그 컨테이너를 직접 지운 뒤의 해체가 네트워크를 남긴다 (#1283)."""
    forget_alpha(world, damaged=("agent", "network", "sidecar"))
    manager, alice = world.manager(), world.ids["alice"]
    with monkeypatch.context() as patched:
        patched.setattr(world.docker, "labeled", unlisted_by_deployment(world, times=1))
        torn = await manager.teardown(alice)
    assert (torn.status, torn.error) == ("lost", f"agent containers not removed: {ALPHA}")
    for container in world.containers("alice"):
        world.docker.remove(container)  # docker rm

    torn = await world.manager().teardown(alice)

    assert torn.status == "stopped", torn.error
    assert hashed_name(NameKind.NETWORK, alice, ALPHA) in world.docker.removed_networks


@pytest.mark.parametrize("record", ["intact", "damaged"])
@pytest.mark.parametrize("failing", ["repair", "read", "stop", "stop-on"])
async def test_a_failed_name_query_does_not_lose_the_network_of_an_agent_found_by_label(
    world, monkeypatch, failing, record
):
    """이름 표 조회가 어디서 실패하든 ``lost`` 이고 다음 프로세스의 해체가 네트워크를 지운다.

    정리를 시작하기 전이면 아무것도 지우지 않는다. 컨테이너를 지운 뒤에는 라벨도 없으므로 기록에
    적힌 이름으로만 찾는다 (#1283).
    """
    manager, alice = world.manager(), world.ids["alice"]
    await lose_the_name_of_alpha(world, manager, monkeypatch)
    network, real = hashed_name(NameKind.NETWORK, alice, ALPHA), manager.store.names_of
    if record == "damaged":
        world.spoil("error", BAD_TEXT)  # declared 는 읽힌다 — 이름 표로 채우지 않는다
    containers, asked = world.containers("alice"), []

    def unavailable(deployment_id: str) -> Any:
        asked.append(deployment_id)
        fails = {
            "repair": len(asked) == 1,
            "read": len(asked) == 2,
            "stop": len(asked) > 2 and bool(world.containers("alice")),
            "stop-on": len(asked) > 2,
        }
        if fails[failing]:
            raise AaestroError(
                category=ErrorCategory.STORAGE, code=ErrorCode.STOR_003, message="locked"
            )
        return real(deployment_id)

    with monkeypatch.context() as patched:
        patched.setattr(manager.store, "names_of", unavailable)
        with contextlib.nullcontext() if failing == "stop" else pytest.raises(AaestroError):
            await manager.teardown(alice)
    assert manager.store.get(alice).status == "lost"
    assert network not in world.docker.removed_networks
    untouched = failing in ("repair", "read")
    assert world.containers("alice") == (containers if untouched else set())

    torn = await world.manager().teardown(alice)

    assert torn.status == "stopped", torn.error
    assert network in world.docker.removed_networks


@pytest.mark.parametrize("failing", ["names_of", "upsert"])
async def test_a_lost_teardown_that_cannot_use_the_store_only_revokes_the_identities(
    world, monkeypatch, failing
):
    """찾은 이름을 읽거나 적지 못한 채 컨테이너를 지우면 다음 해체가 그 에이전트를 모른다."""
    forget_alpha(world)
    manager, alice = world.manager(), world.ids["alice"]
    before, containers = world.row(), world.containers("alice")
    assert "alice" in world.live_identities()

    with monkeypatch.context() as patched:
        patched.setattr(manager.store, failing, locked)
        with pytest.raises(AaestroError):
            await manager.teardown(alice)
    assert world.row() == before
    assert world.containers("alice") == containers
    assert "alice" not in world.live_identities()

    assert (await manager.teardown(alice)).status == "stopped"


def locked(*_args: object) -> None:
    raise AaestroError(category=ErrorCategory.STORAGE, code=ErrorCode.STOR_003, message="locked")


async def test_a_failed_revocation_does_not_keep_a_lost_teardown_from_removing_containers(
    world, monkeypatch
):
    world.spoil("status", "lost")
    manager, alice = world.manager(), world.ids["alice"]

    with monkeypatch.context() as patched:
        patched.setattr(world.access, "revoke_identities", locked)
        with pytest.raises(AaestroError):
            await manager.teardown(alice)
    assert world.containers("alice") == set()
    assert manager.store.get(alice).status == "lost"

    assert (await manager.teardown(alice)).status == "stopped"
    assert "alice" not in world.live_identities()


async def test_a_failed_revocation_does_not_hide_why_a_lost_teardown_halted(world, monkeypatch):
    forget_alpha(world)
    manager = world.manager()

    def denied(*_args: object) -> None:
        raise AaestroError(
            category=ErrorCategory.STORAGE, code=ErrorCode.STOR_003, message="access store"
        )

    monkeypatch.setattr(manager.store, "names_of", locked)
    monkeypatch.setattr(world.access, "revoke_identities", denied)

    with capture_logs() as logs, pytest.raises(AaestroError) as caught:
        await manager.teardown(world.ids["alice"])

    assert caught.value.message == "locked"
    [logged] = errors(logs, "deployment identities not revoked")
    assert (logged["deployment_id"], logged["error_code"]) == (
        world.ids["alice"],
        ErrorCode.STOR_003,
    )


@pytest.mark.parametrize("status", ["ready", "starting"])
async def test_a_failed_name_query_does_not_halt_the_teardown_of_a_deployment_that_is_not_lost(
    world, monkeypatch, status
):
    """기록이 이름을 다 안다 — 이름 표를 한 번 못 읽었다고 정리를 시작하지 않을 이유가 없다."""
    world.spoil("status", status)
    manager, alice = world.manager(), world.ids["alice"]
    real, asked = manager.store.names_of, []

    def once(deployment_id: str) -> Any:
        asked.append(deployment_id)
        return locked() if len(asked) == 1 else real(deployment_id)

    monkeypatch.setattr(manager.store, "names_of", once)

    assert (await manager.teardown(alice)).status == "stopped"
    assert world.containers("alice") == set()


async def test_teardown_of_an_intact_ready_deployment_does_not_look_up_containers_by_deployment(
    world, monkeypatch
):
    manager, asked, real = world.manager(), [], world.docker.labeled

    def spy(labels: dict[str, str]) -> tuple[str, ...]:
        asked.append(labels)
        return real(labels)

    monkeypatch.setattr(world.docker, "labeled", spy)

    assert (await manager.teardown(world.ids["alice"])).status == "stopped"
    assert asked
    assert not [labels for labels in asked if "aaestro.deployment" in labels]


async def test_a_failed_name_query_does_not_skip_the_repair_of_a_corrupted_deployment(
    world, monkeypatch
):
    """복구를 건너뛰면 행이 없어 옛 이름의 네트워크를 지우고 실제 것을 남긴 채 끝난다."""
    for column in ("agents", "declared"):
        world.spoil(column, BAD_TEXT)
    world.sql(world.deployments_path, "DELETE FROM container_names")
    manager, alice = world.manager(), world.ids["alice"]
    before = world.row()

    def unavailable(_deployment_id: str) -> None:
        raise AaestroError(
            category=ErrorCategory.STORAGE, code=ErrorCode.STOR_003, message="locked"
        )

    with monkeypatch.context() as patched:
        patched.setattr(manager.store, "names_of", unavailable)
        with pytest.raises(AaestroError) as caught:
            await manager.teardown(alice)
    assert caught.value.code == ErrorCode.STOR_003
    assert world.row() == before
    assert "alice" not in world.live_identities()

    assert (await manager.teardown(alice)).status == "stopped"
    assert hashed_name(NameKind.NETWORK, alice, ALPHA) in world.docker.removed_networks


async def test_teardown_during_reattach_does_not_count_the_prereserved_share_as_left(
    world, monkeypatch
):
    """재부착이 미리 잡은 몫은 남은 기동이 아니다 — 차례를 기다리던 정상 배포도 바로 끝난다."""
    manager, operator = world.manager(), world.ids["operator"]
    reattach, torn = manager._reattach_record, []

    async def after_teardown(*args: Any) -> None:
        if not torn:
            torn.append(await manager.teardown(operator))
        await reattach(*args)

    monkeypatch.setattr(manager, "_reattach_record", after_teardown)
    await manager.reattach()

    assert torn[0].status == "stopped", torn[0].error


async def test_a_failed_name_rebuild_changes_no_row_and_the_next_teardown_finishes(world):
    """이름 표를 갈아 끼우다 실패해도 멀쩡한 네트워크 이름이 사라지지 않는다."""
    manager, alice = world.manager(), world.ids["alice"]
    network = hashed_name(NameKind.NETWORK, alice, ALPHA)
    select = "SELECT * FROM container_names ORDER BY name"

    async with running(manager) as client:
        world.spoil_names("kind", BAD_TEXT)
        before = world.sql(world.deployments_path, select)
        world.sql(
            world.deployments_path,
            # 네트워크 행을 다시 적은 뒤 에이전트 행에서 실패한다
            "CREATE TRIGGER refuse BEFORE INSERT ON container_names WHEN NEW.kind = 'agent' "
            "BEGIN SELECT RAISE(ABORT, 'refused'); END",
        )
        refused = await client.delete(f"/v1/deployments/{alice}")

        assert refused.status_code == 500
        assert refused.json()["error"]["code"] == ErrorCode.STOR_003
        assert world.sql(world.deployments_path, select) == before
        assert not manager.store._conn.in_transaction
        assert "alice" not in world.live_identities()
        assert network not in world.docker.removed_networks

        world.sql(world.deployments_path, "DROP TRIGGER refuse")
        torn = await client.delete(f"/v1/deployments/{alice}")

    assert torn.json()["status"] == "stopped", torn.text
    assert network in world.docker.removed_networks
    assert world.containers("alice") == set()


async def test_teardown_cut_right_after_the_name_rebuild_is_finished_by_a_new_process(
    world, monkeypatch
):
    world.spoil_names("kind", BAD_TEXT)
    alice = world.ids["alice"]
    network = hashed_name(NameKind.NETWORK, alice, ALPHA)
    first = world.manager()

    async def cut(*_args: object) -> None:
        raise RuntimeError("process died")

    monkeypatch.setattr(first, "_stop", cut)
    with pytest.raises(RuntimeError):
        await first.teardown(alice)
    assert network not in world.docker.removed_networks

    async with running(world.manager()) as client:
        torn = await client.delete(f"/v1/deployments/{alice}")

    assert torn.json()["status"] == "stopped", torn.text
    assert network in world.docker.removed_networks
    assert world.containers("alice") == set()


@pytest.mark.parametrize("make", [InMemoryDeploymentStore, None], ids=["memory", "sqlite"])
def test_repair_names_adds_missing_keys_keeps_recorded_ones_and_skips_a_taken_name(tmp_path, make):
    store = make() if make else SqliteDeploymentStore(path=tmp_path / "names.db")
    other = NameRow("aaestro-taken", "dep-2", ALPHA, NameKind.AGENT, "0")
    old = NameRow("aaestro-old", "dep-1", ALPHA, NameKind.AGENT, "0")
    store.ensure_name(old)
    store.ensure_name(other)
    new = NameRow("aaestro-new", "dep-1", ALPHA, NameKind.NETWORK)
    same_key = NameRow("aaestro-hash", "dep-1", ALPHA, NameKind.AGENT, "0")
    taken = NameRow("aaestro-taken", "dep-1", ALPHA, NameKind.AGENT, "1")

    store.repair_names("dep-1", [same_key, taken, new])

    assert sorted(store.names_of("dep-1"), key=lambda r: r.name) == [new, old]
    assert store.names_of("dep-2") == [other]


@pytest.mark.parametrize("column", ["name", "agent", "kind", "member"])
def test_repair_names_drops_an_undecodable_row_and_refills_its_key(tmp_path, column):
    path = tmp_path / "names.db"
    store = SqliteDeploymentStore(path=path)
    kept = NameRow("aaestro-former", "dep-1", ALPHA, NameKind.NETWORK)
    store.ensure_name(kept)
    store.ensure_name(NameRow("aaestro-damaged", "dep-1", ALPHA, NameKind.AGENT, "0"))
    with contextlib.closing(sqlite3.connect(path)) as conn, conn:
        conn.execute(
            f"UPDATE container_names SET {column} = CAST(? AS TEXT) "  # noqa: S608 — 상수
            "WHERE name = 'aaestro-damaged'",
            (BAD_TEXT,),
        )
    new = NameRow("aaestro-hash", "dep-1", ALPHA, NameKind.AGENT, "0")

    store.repair_names("dep-1", [NameRow("aaestro-other", "dep-1", ALPHA, NameKind.NETWORK), new])

    assert sorted(store.names_of("dep-1"), key=lambda r: r.name) == [kept, new]


async def test_teardown_still_fails_when_the_name_table_cannot_be_queried(world):
    manager = world.manager()

    async with running(manager) as client:
        world.sql(world.deployments_path, "DROP TABLE container_names")
        torn = await client.delete(f"/v1/deployments/{world.ids['alice']}")

        assert torn.status_code == 500
        assert torn.json()["error"]["code"] == ErrorCode.STOR_003
        assert manager.store.get(world.ids["alice"]).status != "stopped"


async def test_ensure_name_refuses_a_stored_name_that_is_not_text(world):
    world.spoil_names("name", BAD_TEXT)
    store = world.manager().store

    with pytest.raises(AaestroError) as caught:
        store.ensure_name(NameRow("aaestro-new", world.ids["alice"], ALPHA, NameKind.AGENT, "0"))

    err = caught.value
    assert (err.code, err.details) == (ErrorCode.STOR_003, {"kind": "row"})
    assert MARKER not in str(err)


async def test_an_undecodable_name_row_raises_without_its_value(world):
    world.spoil_names("kind", MARKER)  # NameKind 의 메시지가 값을 싣는다

    with pytest.raises(AaestroError) as caught:
        world.manager().store.names_of(world.ids["alice"])

    err = caught.value
    assert (err.code, err.__cause__, err.__context__) == (ErrorCode.STOR_003, None, None)
    assert MARKER not in f"{err} {err.details}"


async def test_a_corrupted_name_row_alone_loses_only_its_deployment(world):
    world.spoil_names("name", BAD_TEXT)
    manager = world.manager()

    with capture_logs() as logs:
        async with running(manager) as client:
            found = await statuses(client, world)

    assert found == {"alice": "lost", "bob": "ready", "operator": "ready"}
    assert MARKER not in repr(logs)


@pytest.mark.parametrize("value", [None, b"x", BAD_TEXT], ids=["null", "blob", "bad-utf8"])
async def test_a_deployment_id_that_is_not_text_blocks_startup_without_its_value(world, value):
    slot = "CAST(? AS TEXT)" if value == BAD_TEXT else "?"
    world.sql(
        world.deployments_path,
        f"UPDATE deployments SET deployment_id = {slot} WHERE deployment_id = ?",  # noqa: S608
        value,
        world.ids["alice"],
    )
    before = world.rows()

    with pytest.raises(AaestroError) as caught:
        async with running(world.manager()):
            pass

    err = caught.value
    assert (err.code, err.retryable) == (ErrorCode.STOR_003, False)
    assert (err.__cause__, err.__context__) == (None, None)
    assert MARKER not in f"{err} {err.details}"
    assert world.rows() == before


@pytest.mark.parametrize("how", ["unopenable", "query", "names-query"])
async def test_a_deployment_store_outage_blocks_startup(world, how):
    manager = world.manager()
    if how == "unopenable":
        world.deployments_path.unlink()
        world.deployments_path.mkdir()
    elif how == "query":
        manager.store.list()  # 연결을 연 뒤 표가 사라진다
        world.sql(world.deployments_path, "DROP TABLE deployments")
    else:
        # 이름을 채우려 읽는 표의 쿼리 실패는 행 손상이 아니다 — lost 로 덮지 않는다
        world.spoil("declared", MARKER)
        manager.store.list()
        world.sql(world.deployments_path, "DROP TABLE container_names")

    with pytest.raises(AaestroError) as caught:
        async with running(manager):
            pass

    assert caught.value.code == ErrorCode.STOR_003


async def test_a_corrupted_deployment_row_still_counts_toward_the_deployers_limit(world):
    accounts = SqliteAccountStore(world.accounts_path)
    accounts.set_limits("alice", {"deployments": 1}, operator_key=True)
    world.spoil("version", BAD_TEXT)
    manager = world.manager()

    with pytest.raises(AaestroError) as caught:
        await manager.deploy(SECOND, deployer="alice")

    assert caught.value.code == ErrorCode.RT_006
    record = await manager.deploy(SECOND, deployer="bob")  # 남의 손상 행이 막지 않는다
    await manager.teardown(record.deployment_id)


async def test_a_deployment_whose_deployer_is_unreadable_belongs_to_the_operator(world):
    world.spoil("deployer", BAD_TEXT)

    assert world.manager().store.get(world.ids["alice"]).deployer == OPERATOR
