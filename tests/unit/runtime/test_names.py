"""메모리 이름 표의 스레드 안전 (#996) — 런타임이 이름 표를 worker 스레드에서 부른다."""

from __future__ import annotations

from aaestro.core.errors import AaestroError, ErrorCode
from aaestro.runtime.deployments import DeploymentRecord, InMemoryDeploymentStore
from aaestro.runtime.names import InMemoryNames, NameKind, NameRow
from tests.unit.orchestrator.test_runstore import (
    MeetBeforeWrite,
    Rendezvous,
    both_at_once,
    meeting,
)


class MeetAfterTheOwnerScan(MeetBeforeWrite):
    """이름 주인 확인 (``values`` 를 돈다) 이 마지막 읽기다 — 그 뒤에 만난다."""

    def get(self, key, default=None):
        return dict.get(self, key, default)

    def values(self):
        found = list(super().values())
        self.rendezvous.read()
        return found


def test_two_threads_recording_one_name_for_two_keys_record_it_once():
    names = InMemoryNames()
    rendezvous = Rendezvous()
    names._rows = MeetAfterTheOwnerScan({}, rendezvous)  # noqa: SLF001
    names._lock = rendezvous.guard(names._lock)  # noqa: SLF001
    rows = iter(
        [
            NameRow("aaestro-same", "dep-1", "a", NameKind.AGENT, "0"),
            NameRow("aaestro-same", "dep-2", "b", NameKind.AGENT, "0"),
        ]
    )

    def record() -> str | AaestroError:
        try:
            return names.ensure_name(next(rows))
        except AaestroError as err:
            return err

    outcomes = both_at_once(record)

    refused = [o for o in outcomes if isinstance(o, AaestroError)]
    assert len(refused) == 1 and refused[0].code == ErrorCode.RT_010
    assert len(names.names_of("dep-1")) + len(names.names_of("dep-2")) == 1


def test_two_threads_creating_the_same_memory_deployment_create_it_once():
    """배포 기록도 worker 스레드에서 만든다 (#996) — 확인 (``in``) 과 쓰기가 갈리면 둘 다 이긴다."""
    store = InMemoryDeploymentStore()
    meeting(store, "_records", {})

    created = both_at_once(
        lambda: store.create(DeploymentRecord("dep-1", "g", "1.0.0", "starting"))
    )

    assert sorted(created) == [False, True]
