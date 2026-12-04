"""Shared test builders.

테스트용 객체 빌더 — 기본값은 유효한 최소 구성이고, 필요한 필드만 override 한다.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from aaestro.core.agent import TaskConfig, TaskRequest, TraceContext
from aaestro.core.manifest import AgentManifest

TEST_DEPLOYMENT = "dep-000000000000"
"""단위 테스트가 launcher · spec 에 쓰는 배포 id — 형식은 실제 id (`dep-` + 12 hex) 와 같다."""


def _merge_mapping(base: dict[str, Any], overrides: dict[str, Any]) -> dict[str, Any]:
    """중첩 매핑을 재귀 병합한다 — 호출자가 필요한 필드만 override 하도록."""
    merged = dict(base)
    for key, value in overrides.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _merge_mapping(merged[key], value)
        else:
            merged[key] = value
    return merged


def manifest_dict(**overrides: Any) -> dict[str, Any]:
    """Build a raw manifest mapping (as loaded from YAML).

    YAML 로부터 로드된 형태의 manifest 매핑을 만듭니다 — 스키마 검증
    테스트가 원시 입력을 다루기 위해 사용합니다.
    """
    base: dict[str, Any] = {
        "apiVersion": "aaestro/v1",
        "kind": "Agent",
        "metadata": {"name": "test-agent", "version": "0.1.0"},
        "spec": {
            "model": {"provider": "anthropic", "name": "claude-sonnet-5"},
            "promptset": {"ref": "promptsets/test@0.1.0"},
        },
    }
    return _merge_mapping(base, overrides)


def make_manifest(**overrides: Any) -> AgentManifest:
    """Build a valid agent manifest.

    유효한 에이전트 manifest 를 만듭니다.
    """
    return AgentManifest.model_validate(manifest_dict(**overrides))


def make_task(**overrides: Any) -> TaskRequest:
    """Build a task request.

    태스크 요청을 만듭니다.
    """
    base: dict[str, Any] = {
        "task_id": "task-0001",
        "run_id": "run-0001",
        "node_id": "planner",
        "input": {"query": "test"},
        "config": TaskConfig(),
        "trace": TraceContext(trace_id="trace-0001"),
    }
    base.update(overrides)
    return TaskRequest.model_validate(base)


def async_render(render: Callable[[TaskRequest], str]) -> Callable[[TaskRequest], Awaitable[str]]:
    """동기 렌더 대역을 실행기의 비동기 렌더 계약으로 (#715 — 렌더는 자식 프로세스에서 기다린다)."""

    async def rendered(task: TaskRequest) -> str:
        return render(task)

    return rendered


def is_container(created: Any, agent: str, replica: int = 0) -> bool:
    """`created` (fake docker 의 생성 인자 · `ContainerSpec`) 가 그 에이전트 레플리카의 것인가.

    이름은 해시라 (#889) 라벨로 가른다 — 사이드카는 레플리카 라벨이 없다.
    """
    labels = created["labels"] if isinstance(created, dict) else created.labels
    return labels.get("aaestro.agent") == agent and labels.get("aaestro.replica") == str(replica)


def created_name(docker: Any, agent: str, replica: int = 0) -> str:
    """fake docker 가 가장 나중에 만든 그 레플리카의 컨테이너 이름."""
    return next(c["name"] for c in reversed(docker.created) if is_container(c, agent, replica))


def launched_key(launcher: Any, agent: str, replica: int = 0) -> tuple[str, str, int]:
    """launcher 가 쥔 그 레플리카의 키 — 배포 id 를 모르는 테스트가 찾는다 (하나여야 한다)."""
    (found,) = [k for k in launcher.launched if k[1:] == (agent, replica)]
    return found


def has_launched(launcher: Any, agent: str, replica: int = 0) -> bool:
    """launcher 가 어느 배포의 그 레플리카든 쥐는가."""
    return any(k[1:] == (agent, replica) for k in launcher.launched)


def port_of(ports: Any, agent: str, replica: int = 0) -> int | None:
    """어느 배포든 그 레플리카가 쥔 포트 (배포가 하나뿐인 테스트용)."""
    found = [p for k, p in ports.assigned.items() if k.split("/", 1)[1] == f"{agent}/{replica}"]
    return found[0] if found else None


def launched_names(launcher: Any) -> list[tuple[str, int]]:
    """launcher 가 쥔 (에이전트, 레플리카) 목록 — 배포는 떼고 정렬."""
    return sorted(k[1:] for k in launcher.launched)
