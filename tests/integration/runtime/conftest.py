"""runtime 통합 테스트 공용 fixture."""

from __future__ import annotations

import subprocess
from collections.abc import Iterator

import pytest

ARTIFACT_VOLUME_SUFFIX = ".artifacts"
# runtime 이 거는 이름: `aaestro-<agent>.artifacts` · `aaestro.group|global.….artifacts`
ARTIFACT_VOLUME_PREFIXES = ("aaestro-", "aaestro.")


def _artifact_volumes() -> set[str] | None:
    """지금 있는 artifact 스코프 볼륨 이름 — docker 가 없으면 None."""
    try:
        result = subprocess.run(  # noqa: S603
            ["docker", "volume", "ls", "-q"],  # noqa: S607
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    return {
        n
        for n in result.stdout.split()
        if n.startswith(ARTIFACT_VOLUME_PREFIXES) and n.endswith(ARTIFACT_VOLUME_SUFFIX)
    }


@pytest.fixture(scope="session", autouse=True)
def _remove_artifact_volumes_the_session_created() -> Iterator[None]:
    """`rm -v` 는 이름 있는 볼륨을 지우지 않는다 — 세션이 만든 artifact 볼륨만 지운다 (#719).

    세션 전에 있던 볼륨 (개발 스택의 것) 은 건드리지 않는다. 같은 daemon 의 다른 세션이 그 사이에
    만든 볼륨까지 지울 수 있다 — 접두사로 좁힐 뿐 테스트별 이름은 알 수 없다 (한계).
    """
    before = _artifact_volumes()
    yield
    after = _artifact_volumes()
    if before is None or after is None:
        return
    created = sorted(after - before)
    if created:
        subprocess.run(  # noqa: S603
            ["docker", "volume", "rm", "-f", *created],  # noqa: S607
            capture_output=True,
            check=False,
            timeout=120,
        )
