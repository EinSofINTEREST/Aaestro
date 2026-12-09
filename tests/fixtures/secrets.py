"""Fake secret source — 스코프 · 주인별 값을 손으로 정한다 (#893)."""

from __future__ import annotations

from typing import TYPE_CHECKING

from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.runtime.scope import SecretScope

if TYPE_CHECKING:
    from collections.abc import Mapping


class FakeSecretSource:
    """``SecretSource`` 대역 — local 은 에이전트별, group 은 그룹별, global 은 하나."""

    def __init__(
        self,
        *,
        local: Mapping[str, Mapping[str, str]] | None = None,
        group: Mapping[str, Mapping[str, str]] | None = None,
        global_: Mapping[str, str] | None = None,
    ) -> None:
        self._local = {k: dict(v) for k, v in (local or {}).items()}
        self._group = {k: dict(v) for k, v in (group or {}).items()}
        self._global = dict(global_ or {})
        self.reads: list[tuple[SecretScope, str | None, str]] = []

    def _values(self, scope: SecretScope, owner: str | None) -> dict[str, str]:
        if scope is SecretScope.GLOBAL:
            return self._global
        table = self._local if scope is SecretScope.LOCAL else self._group
        return table.get(owner or "", {})

    def keys(self, scope: SecretScope, owner: str | None) -> frozenset[str]:
        return frozenset(self._values(scope, owner))

    def value(
        self, scope: SecretScope, owner: str | None, key: str, *, index: int | None = None
    ) -> str:
        values = self._values(scope, owner)
        if key not in values:
            raise AaestroError(
                category=ErrorCategory.CONFIG,
                code=ErrorCode.CFG_002,
                message="secret key is not in the source",
                details={"scope": str(scope), "index": index},
            )
        self.reads.append((scope, owner, key))
        return values[key]

    def check(
        self, scope: SecretScope, owner: str | None, key: str, *, index: int | None = None
    ) -> None:
        return
