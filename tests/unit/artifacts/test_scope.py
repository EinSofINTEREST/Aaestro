"""Scoped artifact access tests.

01 은 artifact 를 global/group/local 3계층 리소스로 규정한다. 경계를 강제하지
않으면 artifact 가 graph state 를 우회하는 **사이드채널**이 된다 (#140).
"""

from __future__ import annotations

import asyncio
import fcntl
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from aaestro.artifacts.scope import DELIVERED_SCOPE, ArtifactScope, ScopedArtifacts
from aaestro.artifacts.store import FilesystemArtifactStore
from aaestro.core.errors import AaestroError, ErrorCode


def scoped(tmp_path, *, group=True, global_=True, quotas=None) -> ScopedArtifacts:
    stores = {ArtifactScope.LOCAL: FilesystemArtifactStore(root=tmp_path, scope="researcher")}
    if group:
        stores[ArtifactScope.GROUP] = FilesystemArtifactStore(root=tmp_path, scope="research")
    if global_:
        stores[ArtifactScope.GLOBAL] = FilesystemArtifactStore(root=tmp_path, scope="org")
    return ScopedArtifacts(stores=stores, quotas=quotas or {})


# --- 쓰기는 local 로만 -------------------------------------------------------------


async def test_a_write_lands_in_the_local_scope(tmp_path):
    """어느 스코프에 쓸지 호출자가 고르게 하면 group/global 을 임의로 오염시킨다."""
    access = scoped(tmp_path)

    ref = await access.put("out.txt", b"mine")

    assert ref == "artifact://researcher/out.txt"


async def test_a_write_without_a_local_scope_is_denied(tmp_path):
    access = ScopedArtifacts(stores={})

    with pytest.raises(AaestroError) as exc_info:
        await access.put("out.txt", b"x")

    assert exc_info.value.code == ErrorCode.ART_001


# --- 읽기는 선언된 스코프만 ---------------------------------------------------------


@pytest.mark.parametrize(
    ("scope_name", "expected"),
    [("researcher", b"local"), ("research", b"group"), ("org", b"global")],
)
async def test_a_declared_scope_can_be_read(tmp_path, scope_name, expected):
    access = scoped(tmp_path)
    for name, payload in (("researcher", b"local"), ("research", b"group"), ("org", b"global")):
        await FilesystemArtifactStore(root=tmp_path, scope=name).put("shared", payload)

    assert await access.get(f"artifact://{scope_name}/shared") == expected


async def test_an_undeclared_scope_is_denied(tmp_path):
    """비멤버가 그룹 산출물을 읽으면 artifact 가 사이드채널이 된다."""
    access = scoped(tmp_path, group=False)
    await FilesystemArtifactStore(root=tmp_path, scope="research").put("secret", b"theirs")

    with pytest.raises(AaestroError) as exc_info:
        await access.get("artifact://research/secret")

    assert exc_info.value.code == ErrorCode.ART_001


async def test_a_completely_unknown_scope_is_denied(tmp_path):
    access = scoped(tmp_path)

    with pytest.raises(AaestroError) as exc_info:
        await access.get("artifact://someone-else/thing")

    assert exc_info.value.code == ErrorCode.ART_001


# --- 해석 순서 -----------------------------------------------------------------


def test_the_resolution_order_is_nearest_first():
    """01 Resource Scoping — 가까운 스코프가 이긴다."""
    from aaestro.artifacts.scope import RESOLUTION_ORDER

    assert RESOLUTION_ORDER == (
        ArtifactScope.LOCAL,
        ArtifactScope.GROUP,
        ArtifactScope.GLOBAL,
        ArtifactScope.DELIVERED,
    )


# --- delivered — 전달 예산의 원문, 읽기 전용 (#372) -------------------------------------


def delivered(tmp_path) -> ScopedArtifacts:
    access = scoped(tmp_path)
    access.stores[ArtifactScope.DELIVERED] = FilesystemArtifactStore(
        root=tmp_path / "delivered", scope=DELIVERED_SCOPE
    )
    return access


async def test_a_delivered_original_can_be_read(tmp_path):
    original = tmp_path / "delivered" / DELIVERED_SCOPE / "run-1" / "doc"
    original.parent.mkdir(parents=True)
    original.write_bytes(b"full text")

    assert await delivered(tmp_path).get(f"artifact://{DELIVERED_SCOPE}/run-1/doc") == b"full text"


async def test_a_write_to_the_delivered_scope_is_denied(tmp_path):
    """원문은 오케스트레이터가 쓴다 — 에이전트가 덮어쓰면 다른 노드가 받을 원문이 바뀐다."""
    with pytest.raises(AaestroError) as exc_info:
        await delivered(tmp_path).put("doc", b"x", scope=ArtifactScope.DELIVERED)

    assert exc_info.value.code == ErrorCode.ART_001
    assert not (tmp_path / "delivered").exists()


def test_the_delivered_scope_is_not_probed_for_writes(tmp_path):
    """읽기 전용 마운트를 쓰기 검사하면 health 가 늘 degraded 다."""
    access = delivered(tmp_path)

    assert ArtifactScope.DELIVERED not in access.writable
    assert access.probe_writable() == ()
    assert not (tmp_path / "delivered").exists()


async def test_the_same_key_resolves_to_the_nearest_scope(tmp_path):
    """세 스코프에 같은 이름이 있어도 참조가 스코프를 명시하므로 섞이지 않는다."""
    access = scoped(tmp_path)
    for name, payload in (("researcher", b"near"), ("research", b"mid"), ("org", b"far")):
        await FilesystemArtifactStore(root=tmp_path, scope=name).put("same", payload)

    assert await access.get("artifact://researcher/same") == b"near"
    assert await access.get("artifact://org/same") == b"far"


# --- quota -------------------------------------------------------------------


async def test_a_write_within_quota_succeeds(tmp_path):
    access = scoped(tmp_path, quotas={ArtifactScope.LOCAL: 1024})

    ref = await access.put("small", b"x" * 100)

    assert await access.get(ref) == b"x" * 100


async def test_a_write_over_quota_is_refused(tmp_path):
    """상한을 넘겨 쓰고 나서 지우면 이미 디스크를 먹은 뒤다 — 쓰기 전에 막는다."""
    access = scoped(tmp_path, quotas={ArtifactScope.LOCAL: 100})

    with pytest.raises(AaestroError) as exc_info:
        await access.put("big", b"x" * 200)

    assert exc_info.value.code == ErrorCode.ART_002


async def test_quota_counts_what_is_already_stored(tmp_path):
    """한 번에 넘지 않아도 누적으로 넘으면 거부해야 한다."""
    access = scoped(tmp_path, quotas={ArtifactScope.LOCAL: 150})
    await access.put("first", b"x" * 100)

    with pytest.raises(AaestroError) as exc_info:
        await access.put("second", b"x" * 100)

    assert exc_info.value.code == ErrorCode.ART_002
    assert exc_info.value.details["used_bytes"] == "100"


async def test_overwriting_a_key_frees_its_old_size(tmp_path):
    """한도 100 에 80바이트 key 를 90바이트로 덮어쓰면 순증은 10 이다."""
    access = scoped(tmp_path, quotas={ArtifactScope.LOCAL: 100})
    await access.put("k", b"x" * 80)

    ref = await access.put("k", b"y" * 90)

    assert await access.get(ref) == b"y" * 90
    with pytest.raises(AaestroError) as exc_info:
        await access.put("other", b"z" * 90)
    assert exc_info.value.code == ErrorCode.ART_002


async def test_an_overwrite_that_grows_past_the_limit_is_refused(tmp_path):
    """옛 크기는 한 번만 뺀다 — 80 → 101 은 순증 21 로 한도 100 을 넘는다."""
    access = scoped(tmp_path, quotas={ArtifactScope.LOCAL: 100})
    await access.put("k", b"x" * 80)

    with pytest.raises(AaestroError) as exc_info:
        await access.put("k", b"y" * 101)

    assert exc_info.value.code == ErrorCode.ART_002


async def test_a_file_in_the_key_path_is_a_storage_error_under_quota(tmp_path):
    """quota 스코프에서도 경로 조각이 파일이면 날 OSError 가 아니라 STOR_003 이다."""
    access = scoped(tmp_path, quotas={ArtifactScope.LOCAL: 100})
    await access.put("a", b"x")

    with pytest.raises(AaestroError) as exc_info:
        await access.put("a/b", b"y")

    assert exc_info.value.code == ErrorCode.STOR_003


async def test_a_file_deleted_while_sizing_the_overwrite_counts_as_absent(tmp_path, monkeypatch):
    """delete 는 quota 잠금을 잡지 않는다 — 크기를 읽는 사이 지워져도 쓰기는 성공한다."""
    access = scoped(tmp_path, quotas={ArtifactScope.LOCAL: 100})
    await access.put("k", b"x" * 10)
    store = FilesystemArtifactStore(root=tmp_path, scope="researcher")
    real = store._plain_path

    def plain_then_deleted(key):
        path = real(key)
        path.unlink()  # `_plain_path` 가 돌아온 직후 다른 쪽이 지운다
        return path

    monkeypatch.setattr(
        FilesystemArtifactStore, "_plain_path", lambda self, key: plain_then_deleted(key)
    )

    assert store.size_of("k") == 0


async def test_a_file_deleted_while_measuring_usage_is_skipped(tmp_path, monkeypatch):
    """rglob 이 본 파일이 stat 전에 지워지면 건너뛴다."""
    access = scoped(tmp_path, quotas={ArtifactScope.LOCAL: 100})
    await access.put("gone", b"x" * 50)
    await access.put("kept", b"y" * 30)
    real_stat = Path.stat
    seen = []

    def racy_stat(self, *args, **kwargs):
        if self.name == "gone":
            seen.append(self)
            if len(seen) > 1:  # 첫 호출은 is_file — 그 뒤 크기를 읽을 때 지워진 것으로 본다
                raise FileNotFoundError(self)
        return real_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", racy_stat)

    ref = await access.put("new", b"z" * 60)  # 30 + 60 <= 100

    monkeypatch.undo()
    assert len(seen) > 1
    assert await access.get(ref) == b"z" * 60


async def test_leftover_temp_files_do_not_count_toward_quota(tmp_path):
    """쓰다 죽은 프로세스의 `.tmp-` 잔재가 한도를 갉지 않는다."""
    access = scoped(tmp_path, quotas={ArtifactScope.LOCAL: 100})
    scope_dir = tmp_path / "researcher"
    scope_dir.mkdir(parents=True, exist_ok=True)
    (scope_dir / ".tmp-dead").write_bytes(b"x" * 100)

    ref = await access.put("k", b"y" * 100)

    assert await access.get(ref) == b"y" * 100


async def test_no_quota_means_no_limit(tmp_path):
    access = scoped(tmp_path)

    ref = await access.put("large", b"x" * 100_000)

    assert len(await access.get(ref)) == 100_000


# --- 스키마 -------------------------------------------------------------------


def test_a_group_quota_is_parsed_from_its_declaration():
    """`dict[str, Any]` 로 두면 오타가 조용히 통과하고 quota 가 강제되지 않는다."""
    from aaestro.core.manifest import ArtifactSpec

    assert ArtifactSpec(quota="50Gi").quota_bytes == 50 * 1024**3


@pytest.mark.parametrize("bad", ["50GB", "fifty", "50", "-5Gi", "50gi"])
def test_a_malformed_quota_is_rejected(bad):
    from pydantic import ValidationError

    from aaestro.core.manifest import ArtifactSpec

    with pytest.raises(ValidationError):
        ArtifactSpec(quota=bad)


def test_no_quota_declared_means_unlimited():
    from aaestro.core.manifest import ArtifactSpec

    assert ArtifactSpec().quota_bytes is None


async def test_concurrent_writes_cannot_both_pass_the_quota_check(tmp_path):
    """쓰기가 스레드로 넘어가도 검사와 쓰기가 한 덩어리여야 상한을 넘지 않는다."""
    access = scoped(tmp_path, quotas={ArtifactScope.LOCAL: 100})

    results = await asyncio.gather(
        access.put("a", b"x" * 80), access.put("b", b"y" * 80), return_exceptions=True
    )

    failed = [r for r in results if isinstance(r, AaestroError)]
    assert len(failed) == 1
    assert failed[0].code == ErrorCode.ART_002


async def test_a_cancelled_put_keeps_the_lock_until_its_write_finishes(tmp_path, monkeypatch):
    """취소돼도 쓰기 스레드는 계속 돈다 — 그 사이 다음 저장이 낡은 사용량으로 통과하면 안 된다."""
    access = scoped(tmp_path, quotas={ArtifactScope.LOCAL: 100})
    store = access.stores[ArtifactScope.LOCAL]
    started, release = threading.Event(), threading.Event()
    real_write = store._write_atomic

    def held_write(key, data):
        started.set()
        release.wait(timeout=10)
        real_write(key, data)

    monkeypatch.setattr(store, "_write_atomic", held_write)

    first = asyncio.create_task(access.put("a", b"x" * 80))
    await asyncio.to_thread(started.wait, 10)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first

    second = asyncio.create_task(access.put("b", b"y" * 80))
    for _ in range(20):
        await asyncio.sleep(0)
    assert not second.done()  # 첫 쓰기가 끝나기 전에는 quota 검사에 들어가지 못한다

    release.set()
    with pytest.raises(AaestroError) as exc_info:
        await second
    assert exc_info.value.code == ErrorCode.ART_002


# --- 같은 그룹 디렉토리를 쓰는 다른 인스턴스 · 프로세스 (#679) ----------------------------


async def test_two_instances_on_one_group_directory_cannot_both_pass_the_quota(tmp_path):
    """asyncio 락은 인스턴스 안만 직렬화한다 — 디렉토리의 flock 이 인스턴스 사이를 막는다."""
    quotas = {ArtifactScope.GROUP: 100}
    first, second = (scoped(tmp_path, quotas=quotas) for _ in range(2))

    results = await asyncio.gather(
        first.put("a", b"x" * 80, scope=ArtifactScope.GROUP),
        second.put("b", b"y" * 80, scope=ArtifactScope.GROUP),
        return_exceptions=True,
    )

    failed = [r for r in results if isinstance(r, AaestroError)]
    assert len(failed) == 1
    assert failed[0].code == ErrorCode.ART_002


async def test_the_lock_file_is_not_an_artifact(tmp_path):
    access = scoped(tmp_path, quotas={ArtifactScope.GROUP: 100})
    await access.put("a", b"x" * 10, scope=ArtifactScope.GROUP)

    store = access.stores[ArtifactScope.GROUP]
    assert (tmp_path / "research" / ".quota.lock").exists()
    assert list(store.stored_keys()) == ["a"]
    assert store.used_bytes() == 10


async def test_a_scope_without_quota_takes_no_lock_file(tmp_path):
    access = scoped(tmp_path)
    await access.put("a", b"x")

    assert not (tmp_path / "researcher" / ".quota.lock").exists()


async def test_a_lock_failure_is_a_typed_error_and_nothing_is_written(tmp_path):
    access = scoped(tmp_path, quotas={ArtifactScope.GROUP: 100})
    (tmp_path / "research").mkdir()
    (tmp_path / "research" / ".quota.lock").symlink_to(tmp_path / "elsewhere")  # O_NOFOLLOW 거절

    with pytest.raises(AaestroError) as exc_info:
        await access.put("a", b"x", scope=ArtifactScope.GROUP)

    assert exc_info.value.code == ErrorCode.STOR_003
    assert list(access.stores[ArtifactScope.GROUP].stored_keys()) == []


async def test_a_read_only_lock_file_still_locks_and_writes(tmp_path):
    """다른 uid 가 만든 잠금 파일은 쓰기 권한이 없다 — flock 은 읽기 전용 fd 로 건다."""
    access = scoped(tmp_path, quotas={ArtifactScope.GROUP: 100})
    (tmp_path / "research").mkdir()
    lock = tmp_path / "research" / ".quota.lock"
    lock.touch()
    lock.chmod(0o444)

    await access.put("a", b"x" * 10, scope=ArtifactScope.GROUP)

    assert list(access.stores[ArtifactScope.GROUP].stored_keys()) == ["a"]


def _open_fds() -> int:
    return len(list(Path("/proc/self/fd").iterdir()))


async def test_a_cancelled_lock_wait_does_not_leak_the_lock(tmp_path):
    """잠금 대기 중 취소돼도 잡은 fd 가 남지 않아야 다음 쓰기가 막히지 않는다."""
    first = scoped(tmp_path, quotas={ArtifactScope.GROUP: 100})
    second = scoped(tmp_path, quotas={ArtifactScope.GROUP: 100})
    (tmp_path / "research").mkdir()
    held = os.open(tmp_path / "research" / ".quota.lock", os.O_RDONLY | os.O_CREAT, 0o644)
    fcntl.flock(held, fcntl.LOCK_EX)

    fds_before = _open_fds()
    put = asyncio.create_task(first.put("a", b"x" * 10, scope=ArtifactScope.GROUP))
    for _ in range(20):
        await asyncio.sleep(0.01)
    assert _open_fds() == fds_before + 1  # 대기 중인 잠금 파일 fd
    for write in list(first._writes):
        write.cancel()  # 잠금 대기 중인 쓰기 태스크를 취소한다
    with pytest.raises(asyncio.CancelledError):
        await put
    assert _open_fds() == fds_before  # 취소된 대기의 fd 는 닫혔다
    os.close(held)

    await asyncio.wait_for(second.put("b", b"y" * 10, scope=ArtifactScope.GROUP), timeout=10)


async def test_a_cancelled_write_keeps_the_flock_until_its_thread_finishes(tmp_path, monkeypatch):
    """취소돼도 워커 스레드는 계속 쓴다 — 쓰기가 반영되기 전에는 다른 쓰기가 잠금을 못 얻는다."""
    access = scoped(tmp_path, quotas={ArtifactScope.GROUP: 100})
    store = access.stores[ArtifactScope.GROUP]
    entered, release = threading.Event(), threading.Event()
    real_write = store._write_atomic

    def held_write(key: str, data: bytes) -> None:
        entered.set()
        assert release.wait(10)
        real_write(key, data)

    monkeypatch.setattr(store, "_write_atomic", held_write)
    put = asyncio.create_task(access.put("a", b"x" * 80, scope=ArtifactScope.GROUP))
    assert await asyncio.to_thread(entered.wait, 10)
    for write in list(access._writes):
        write.cancel()
    with pytest.raises(asyncio.CancelledError):
        await put

    other = os.open(tmp_path / "research" / ".quota.lock", os.O_RDONLY)
    try:
        with pytest.raises(BlockingIOError):
            fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)  # 스레드가 아직 쓰는 중이다
        release.set()
        for _ in range(500):
            try:
                fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                await asyncio.sleep(0.01)
        else:
            pytest.fail("flock was never released after the write finished")
    finally:
        os.close(other)
    assert store.used_bytes() == 80  # 쓰기는 끝까지 반영됐다


async def test_a_write_cancelled_while_queued_still_releases_the_flock(tmp_path):
    """워커가 모두 바쁠 때 제출된 쓰기가 취소돼도 work item 은 살아 있어 fd 를 닫는다."""
    from concurrent.futures import ThreadPoolExecutor

    asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(max_workers=1))
    access = scoped(tmp_path, quotas={ArtifactScope.GROUP: 100})
    gate = threading.Event()
    busy = asyncio.ensure_future(asyncio.to_thread(gate.wait, 10))  # 유일한 워커를 점유한다
    await asyncio.sleep(0.05)
    put = asyncio.create_task(access.put("a", b"x" * 10, scope=ArtifactScope.GROUP))
    await asyncio.sleep(0.05)  # flock 을 얻고 work item 이 큐에 대기한다
    for write in list(access._writes):
        write.cancel()
    with pytest.raises(asyncio.CancelledError):
        await put
    gate.set()
    await busy

    await asyncio.wait_for(access.put("b", b"y" * 10, scope=ArtifactScope.GROUP), timeout=5)


_STARVE_CHILD = """
import asyncio, sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from aaestro.artifacts.scope import ArtifactScope, ScopedArtifacts
from aaestro.artifacts.store import FilesystemArtifactStore
from aaestro.core.errors import AaestroError

async def main():
    asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(max_workers=2))
    def make():
        store = FilesystemArtifactStore(root=Path(sys.argv[1]), scope="research")
        return ScopedArtifacts(
            stores={ArtifactScope.GROUP: store}, quotas={ArtifactScope.GROUP: 100}
        )
    results = await asyncio.gather(
        *(make().put(f"k{i}", b"x" * 40, scope=ArtifactScope.GROUP) for i in range(4)),
        return_exceptions=True,
    )
    print(sorted(str(r.code) for r in results if isinstance(r, AaestroError)), flush=True)

asyncio.run(main())
"""


def test_lock_waiters_do_not_starve_the_executor(tmp_path):
    """대기자가 기본 executor 워커를 쥐면 잠금을 쥔 쪽의 쓰기가 워커를 못 얻어 교착한다.

    교착하면 루프 종료도 막히므로 별도 프로세스로 돌리고 시간 상한에서 실패시킨다.
    """
    try:
        done = subprocess.run(  # noqa: S603 — 고정 인자의 테스트용 자식 프로세스
            [sys.executable, "-I", "-c", _STARVE_CHILD, str(tmp_path)],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
    except subprocess.TimeoutExpired:
        pytest.fail("lock waiters starved the default executor (deadlock)")

    assert done.stdout.split("\n")[0] == "['ART_002', 'ART_002']", done.stderr


_CHILD = """
import asyncio, sys, time
from pathlib import Path
from aaestro.artifacts.scope import ArtifactScope, ScopedArtifacts
from aaestro.artifacts.store import FilesystemArtifactStore
from aaestro.core.errors import AaestroError

base, name, rounds = Path(sys.argv[1]), sys.argv[2], int(sys.argv[3])

async def main():
    (base / f"ready-{name}").touch()
    for r in range(rounds):
        while not (base / f"go-{r}").exists():
            time.sleep(0.001)
        store = FilesystemArtifactStore(root=base / f"r{r}", scope="research")
        access = ScopedArtifacts(
            stores={ArtifactScope.GROUP: store}, quotas={ArtifactScope.GROUP: 100}
        )
        try:
            await access.put(name, b"x" * 80, scope=ArtifactScope.GROUP)
            print("ok", flush=True)
        except AaestroError as err:
            print(err.code, flush=True)

asyncio.run(main())
"""


def test_two_processes_cannot_both_pass_the_group_quota(tmp_path):
    """서로 다른 프로세스의 동시 저장 — 라운드마다 하나만 성공하고 하나는 ART_002 다."""
    rounds = 15
    procs = [
        subprocess.Popen(  # noqa: S603 — 고정 인자의 테스트용 자식 프로세스
            [sys.executable, "-I", "-c", _CHILD, str(tmp_path), name, str(rounds)],
            stdout=subprocess.PIPE,
            text=True,
        )
        for name in ("a", "b")
    ]
    try:
        deadline = time.monotonic() + 30
        while not all((tmp_path / f"ready-{n}").exists() for n in ("a", "b")):
            if time.monotonic() > deadline:
                for p in procs:
                    p.kill()
                pytest.fail(f"children not ready: {[p.communicate()[0] for p in procs]}")
            time.sleep(0.01)
        for r in range(rounds):
            (tmp_path / f"go-{r}").touch()
            time.sleep(0.05)
        outputs = [p.communicate(timeout=60)[0].split() for p in procs]
    finally:
        for p in procs:
            p.kill()

    for r in range(rounds):
        assert sorted(out[r] for out in outputs) == ["ART_002", "ok"], f"round {r}"


@pytest.mark.parametrize("fail", [False, True], ids=["written", "write-failed"])
@pytest.mark.parametrize("quota", [None, 1000], ids=["no-quota", "quota"])
def test_a_write_failing_after_loop_shutdown_is_still_reported(tmp_path, monkeypatch, fail, quota):
    """#843 — 루프 종료가 쓰기 태스크를 취소하면 그 뒤 스레드의 쓰기 실패가 삼켜졌다.

    루프 종료는 pytest-asyncio 루프 안에서 만들 수 없어 asyncio.run 을 따로 돌린다. 문은 실행기
    종료가 시작된 뒤 (태스크 일괄 취소 이후) 연다.
    """
    import structlog
    import structlog.testing

    from aaestro.artifacts import scope as scope_module

    monkeypatch.setattr(scope_module, "log", structlog.get_logger("test"))
    arts = scoped(tmp_path, group=False, global_=False, quotas={ArtifactScope.LOCAL: quota})
    store = arts.stores[ArtifactScope.LOCAL]
    gate, entered, finished = threading.Event(), threading.Event(), threading.Event()
    real_put = store.put_blocking

    def held_put(key: str, data: bytes) -> str:
        entered.set()
        try:
            assert gate.wait(5), "gate never opened"
            if fail:
                raise OSError("disk gone")
            return real_put(key, data)
        finally:
            finished.set()

    monkeypatch.setattr(store, "put_blocking", held_put)

    async def main() -> None:
        loop = asyncio.get_running_loop()
        asyncio.create_task(arts.put("a", b"x"))
        assert await asyncio.to_thread(entered.wait, 5)

        def watch() -> None:
            for _ in range(5000):
                if loop._executor_shutdown_called:  # type: ignore[attr-defined]
                    gate.set()
                    return
                time.sleep(0.001)

        threading.Thread(target=watch, daemon=True).start()

    with structlog.testing.capture_logs() as logs:
        asyncio.run(main())

    assert gate.is_set() and finished.is_set(), "문이 열리지 않았다 — 재현이 성립하지 않는다"
    failed = [e for e in logs if e["event"] == "artifact write failed"]
    if fail:
        assert len(failed) == 1, "루프 종료 뒤의 쓰기 실패가 보고되지 않았다"
    else:
        assert failed == []
        assert (tmp_path / "researcher" / "a").read_bytes() == b"x"


async def test_get_undeclared_scope_details_omit_the_ref():
    access = ScopedArtifacts(stores={})

    with pytest.raises(AaestroError) as exc_info:
        await access.get("artifact://nowhere/MARKER")

    assert exc_info.value.code == ErrorCode.ART_001
    assert exc_info.value.details == {"scope": "nowhere"}
