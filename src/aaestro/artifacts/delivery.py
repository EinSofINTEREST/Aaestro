"""Delivered originals — what a delivery budget replaced, readable by the receiving agent.

전달 예산이 치환한 값의 원문 저장소. 받는 에이전트 컨테이너 (uid 1000) 가 읽어야 하므로
state 원문 (0700 / 0600) 과 달리 0755 디렉토리 / 0644 파일로 둔다.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

from aaestro.artifacts.scope import DELIVERED_SCOPE
from aaestro.artifacts.store import (
    ArtifactRef,
    FilesystemArtifactStore,
    invalid_key,
    storage_error,
    validate_key,
)

if TYPE_CHECKING:
    from pathlib import Path

DELIVERED_DIR_MODE: Final = 0o755
DELIVERED_FILE_MODE: Final = 0o644


def delivered_root(state_root: Path, deployment: str, agent: str) -> Path:
    """The per-(deployment, agent) directory the runtime mounts read-only into the agent.

    (배포, 에이전트) 단위 디렉토리 — runtime 이 이것을 에이전트의 ``/artifacts/delivered`` 에
    읽기 전용으로 건다. 두 이름은 경로 조각 하나여야 한다 — 신원에서 온 값이 배포 영역을
    벗어나지 못하게.

    Raises:
        AaestroError: VALIDATION/``VAL_002`` if a name is empty, ``.`` / ``..`` or has a separator.
    """
    for name in (deployment, agent):
        if not isinstance(name, str) or name in ("", ".", "..") or "/" in name or "\\" in name:
            raise invalid_key("delivered directory names must be single path segments")
    return state_root / DELIVERED_SCOPE / deployment / agent


@dataclass(frozen=True)
class DeliveredArtifactStore:
    """The delivered twin of ``PrivateArtifactStore`` — world-readable originals.

    ``PrivateArtifactStore`` 의 짝 — 받는 에이전트가 읽도록 0755 / 0644 로 둔다.
    """

    inner: FilesystemArtifactStore

    def ref_for(self, key: str) -> str:
        """The reference ``put`` will return for this key — 쓰지 않고 크기를 미리 재는 용도."""
        return str(ArtifactRef(scope=self.inner.scope, key=validate_key(key, for_write=True)))

    async def put(self, key: str, data: bytes) -> str:
        """Store an original and return its reference.

        원문을 저장하고 참조를 돌려줍니다 — 저장소 구현의 오류는 그대로 전파합니다.
        """
        key = validate_key(key, for_write=True)
        # 파일은 inner 가 교체 전에 0644 로 만들므로 링크 거절을 쓰기 전에 한다 (대상에 읽을 수 있는
        # 파일이 남지 않게). 쓴 뒤 취소돼도 파일은 이미 읽을 수 있고 디렉토리는 다음 put 이 연다
        await asyncio.to_thread(self._levels, key)
        ref = await self.inner.put(key, data)
        await asyncio.to_thread(self._open_up, key)
        return ref

    def _levels(self, key: str) -> list[Path]:
        """루트부터 파일까지의 경로 — 링크가 하나라도 있으면 거절한다."""
        *dirs, name = key.split("/")
        path = self.inner.root / self.inner.scope
        levels = [self.inner.root, path]
        for part in dirs:
            path /= part
            levels.append(path)
        levels.append(path / name)
        # chmod 는 링크를 따른다 — 링크 대상 (state 원문 등) 이 0755 / 0644 로 열린다
        if any(level.is_symlink() for level in levels):
            raise storage_error("delivered artifact path is a symbolic link")
        return levels

    def _open_up(self, key: str) -> None:
        # 새 디렉토리는 umask 로 만들어진다 — 네임스페이스부터 파일까지 연다
        # inner.root 는 runtime 이 bind-mount 하는 디렉토리 — 모드를 그대로 가져가므로 같이 연다
        levels = self._levels(key)
        for level in levels[:-1]:
            level.chmod(DELIVERED_DIR_MODE)
        levels[-1].chmod(DELIVERED_FILE_MODE)

    async def get(self, ref: str) -> bytes:
        """Read an original by reference. / 참조로 원문을 읽는다."""
        return await self.inner.get(ref)


def delivered_store(state_root: Path, deployment: str, agent: str) -> DeliveredArtifactStore:
    """The store for one (deployment, agent). / 한 (배포, 에이전트) 의 저장소."""
    root = delivered_root(state_root, deployment, agent)
    inner = FilesystemArtifactStore(root=root, scope=DELIVERED_SCOPE, file_mode=DELIVERED_FILE_MODE)
    return DeliveredArtifactStore(inner)
