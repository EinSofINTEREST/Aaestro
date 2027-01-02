"""What declarations allow — the registry's second decision step.

선언이 기본 권한이다 (01 Access Control 1). 종류마다 선언이 사는 곳이 다르므로 종류별로 둔다.
선언 판정은 그것을 쓰는 강제 지점과 함께 연결한다 — 소비자 없는 판정은 강제와 따로 논다.

선언은 **요청마다 파일에서** 읽는다: 그룹 이동이나 mode 강등이 재시작 없이 다음 판정에 반영되어야
한다. 강제 지점의 캐시는 레지스트리가 선언 변경을 감지해 올리는 버전으로 무효화된다.

요청 신원 (``identity``) 은 배포마다 달라지는 선언 — 그래프의 A2A ``connections`` 와 run space —
에만 쓴다. egress · model · decision · mcp_tool · 영구 memory 선언은 이름당 하나인 매니페스트
(· 그룹 선언) 에서 나오므로 신원을 보지 않는다 (#757, ``AccessRegistry.decide`` 참고).
"""

from __future__ import annotations

import ipaddress
import re
import socket
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol
from urllib.parse import urlsplit

from aaestro.access.model import Mode, ResourceKind, target_is_valid
from aaestro.core.agent import DIRECT_RUN_PREFIX
from aaestro.core.errors import AaestroError, ErrorCode
from aaestro.core.manifest import (
    MEMORY_ALIAS_CHARS,
    RESERVED_GLOBAL_GROUP,
    MemoryMode,
    agent_name,
    ascii_host,
    with_ascii_host,
)

if TYPE_CHECKING:
    from aaestro.access.store import AccessStore, Identity
    from aaestro.catalog import Catalog
    from aaestro.core.manifest import AgentManifest, GroupManifest, McpServerSpec
    from aaestro.core.topology import ConnectionSpec

SPACE_ID = re.compile(
    rf"^(?P<scope>local|group|global):(?P<owner>[^:\s*]+):(?P<alias>{MEMORY_ALIAS_CHARS})$"
)
"""Memory Service 의 영구 space id — ``MemorySpace.space_id`` 와 같은 모양이다.

run scope 는 여기 없다: run space 는 run 이 경계이고 선언이 아니라 run 기록으로 판정한다
(``RUN_SPACE_ID``).
"""

RUN_SPACE_ID = re.compile(rf"^run:(?P<run>.+):(?P<alias>{MEMORY_ALIAS_CHARS})$")
"""run space id — ``run:<run_id>:<alias>``. 별칭은 마지막 조각이다: 재개한 service run 의 id 는
``:`` 를 품는다 (``x:resumed``)."""


class RunParticipation(Protocol):
    """What a run record says about who may reach its run spaces (#608)."""

    @property
    def graph(self) -> str: ...

    @property
    def unfinished(self) -> bool: ...

    @property
    def agents(self) -> tuple[str, ...]: ...

    @property
    def memory_spaces(self) -> Mapping[str, str]: ...


class RunRecords(Protocol):
    """Where run records are read — ``orchestrator.runstore`` 의 저장소가 이 모양이다.

    access 는 orchestrator 에 의존하지 않는다 — 모양만 받는다.
    """

    def get(self, run_id: str) -> RunParticipation | None: ...

    def inherited(self, run_id: str) -> Sequence[InheritedRunSpace]:
        """이 run 이 이어받은 run space (#365)."""
        ...

    def inheritors(self, space_id: str) -> Sequence[str]:
        """이 space 를 이어받은 run id 들 (#365)."""
        ...


class InheritedRunSpace(Protocol):
    """One run space a forked run reads — ``orchestrator.runstore.InheritedSpace`` 의 모양."""

    @property
    def alias(self) -> str: ...

    @property
    def origin_run(self) -> str: ...

    @property
    def origin_alias(self) -> str: ...

    @property
    def space_id(self) -> str: ...


@dataclass(frozen=True)
class MemoryBaseline:
    """Declared memory permissions — manifest (local), group.yaml (group), global.yaml (global).

    run scope space (``run:<run_id>:<alias>``) 는 선언 파일이 아니라 run 기록으로 판정한다 (#608):
    그 run 의 시작 시점 그래프에서 이 에이전트가 노드이고 그 별칭을 선언했으면, 진행 중에는 rw,
    끝난 뒤에는 ro (09 Scope Rule 1). 모르는 run · ``direct-`` run · 다른 그래프에 배포된 신원은
    거부한다. 영구 space (local · group · global) 는 ``identity`` 를 보지 않는다 — 선언이 이름당
    하나인 매니페스트와 그룹 선언에 있다 (모듈 docstring).

    Attributes:
        catalog: 선언을 읽는 곳 — 매 판정마다 읽는다.
        runs: run 기록 — 없으면 run space 는 아무에게도 열리지 않는다.
    """

    catalog: Catalog
    runs: RunRecords | None = None

    def allows(
        self, agent: str, target: str, mode: Mode | None, identity: Identity | None = None
    ) -> bool:
        run_space = RUN_SPACE_ID.fullmatch(target)
        if run_space is not None:
            return self._run_allows(agent, run_space["run"], run_space["alias"], mode, identity)
        matched = SPACE_ID.fullmatch(target)
        if matched is None:
            return False
        try:
            manifest = self.catalog.agent(agent)
        except AaestroError as err:
            if err.code == ErrorCode.NF_001:
                return False
            raise
        scope, owner, alias = matched["scope"], matched["owner"], matched["alias"]
        writing = mode is Mode.RW

        if scope == "local":
            # 자기 이름의 space 만 — 남의 local space 는 선언으로 열리지 않는다
            return owner == agent and any(
                s.alias == alias and (not writing or s.mode is MemoryMode.RW)
                for s in manifest.spec.memory.spaces
            )

        if scope == "group":
            if manifest.metadata.group != owner:
                return False  # 소속이 곧 경계다 — 비멤버는 읽기도 못 한다
            group = self._group(owner)
            return group is not None and any(
                s.alias == alias and (not writing or s.mode is MemoryMode.RW)
                for s in group.spec.memory.spaces
            )

        if owner != RESERVED_GLOBAL_GROUP:
            return False
        declared = self._group(RESERVED_GLOBAL_GROUP)
        return declared is not None and any(
            s.alias == alias and (not writing or agent in s.writers)
            for s in declared.spec.memory.spaces
        )

    def _run_allows(
        self, agent: str, run_id: str, alias: str, mode: Mode | None, identity: Identity | None
    ) -> bool:
        record = self.participation(agent, run_id, identity)
        if (
            record is not None
            and alias in record.memory_spaces
            and (mode is not Mode.RW or record.unfinished)
        ):
            return True
        if mode is Mode.RW or self.runs is None:
            return False
        # fork 가 이어받은 space (#365) — 그 fork 의 노드에게 읽기만. 원본 기록이 없어도 표가 근거다
        space_id = f"run:{run_id}:{alias}"
        return any(
            self.participation(agent, fork, identity) is not None
            for fork in self.runs.inheritors(space_id)
        )

    def participation(
        self, agent: str, run_id: str, identity: Identity | None = None
    ) -> RunParticipation | None:
        """이 에이전트가 노드로 참여한 run 의 기록 — 참여자가 아니면 None (#609).

        모르는 run · ``direct-`` run · 노드가 아닌 에이전트 · 다른 그래프로 배포된 신원은 참여자가
        아니다. run space 판정과 Memory Service 의 run 조회가 이 한 규칙을 쓴다.
        """
        if self.runs is None or run_id.startswith(DIRECT_RUN_PREFIX):
            return None
        record = self.runs.get(run_id)
        if record is None or agent not in record.agents:
            return None
        if identity is not None and identity.graph != record.graph:
            # 같은 에이전트가 다른 그래프로도 배포돼 있으면 그 배포의 신원은 이 run 의 참여자가
            # 아니다
            return None
        return record

    def declared_for(self, agent: str) -> list[tuple[str, Mode | None]]:
        """이 에이전트에게 선언이 주는 space 와 mode — 운영자 화면이 보여 주는 기본 권한.

        run space 는 싣지 않는다 — 선언이 아니라 run 마다 생기고 사라지는 참여다.
        """
        manifest = _manifest(self.catalog, agent)
        if manifest is None:
            return []
        rw, ro = Mode.RW, Mode.RO
        found: list[tuple[str, Mode | None]] = [
            (f"local:{agent}:{s.alias}", rw if s.mode is MemoryMode.RW else ro)
            for s in manifest.spec.memory.spaces
        ]
        group_name = manifest.metadata.group
        group = self._group(group_name) if group_name else None
        if group is not None:
            found += [
                (f"group:{group_name}:{s.alias}", rw if s.mode is MemoryMode.RW else ro)
                for s in group.spec.memory.spaces
            ]
        declared = self._group(RESERVED_GLOBAL_GROUP)
        if declared is not None:
            found += [
                (f"global:{RESERVED_GLOBAL_GROUP}:{s.alias}", rw if agent in s.writers else ro)
                for s in declared.spec.memory.spaces
            ]
        return found

    def _group(self, name: str) -> GroupManifest | None:
        try:
            return self.catalog.group(name)
        except AaestroError as err:
            if err.code == ErrorCode.NF_001:
                return None
            raise


@dataclass(frozen=True)
class A2ABaseline:
    """Declared A2A connections — the graph the caller is deployed in.

    그래프의 ``connections`` 가 기본 권한이다 (03 Enforcement). 호출자가 **지금 배포된** 그래프만
    본다 — 같은 두 에이전트를 잇는 그래프가 저장소에 있어도 배포되지 않았으면 연결이 아니다.

    권한 에이전트(``stewards``)는 예외다: 운영자가 설정으로 지정한 권한 에이전트에게는 모든
    에이전트가 확장을 **요청**할 수 있어야 한다 (01 Access Control 3). 요청일 뿐 — 무엇을 줄지는
    권한 에이전트의 규칙과 확장 상한이 정한다. 권한 에이전트가 자기 자신을 부르는 것은 아니다.

    Attributes:
        catalog: 그래프 선언.
        store: 호출자의 살아 있는 신원이 어느 그래프에 배포됐는지.
        stewards: 운영자가 지정한 권한 에이전트 이름.
    """

    catalog: Catalog
    store: AccessStore
    stewards: frozenset[str] = frozenset()

    def allows(
        self, agent: str, target: str, mode: Mode | None, identity: Identity | None = None
    ) -> bool:
        if target in self.stewards and target != agent:
            return True
        if identity is not None:
            # 요청한 신원의 배포 그래프만 본다 — 같은 이름으로 다른 그래프에 배포된 신원이 있어도
            # 그 그래프의 연결을 빌려 쓰지 못한다
            graphs = {identity.graph} if identity.graph else set()
        else:
            graphs = set(self.store.live_graphs(agent))
        return any(self._connected(graph, agent, target) for graph in sorted(graphs))

    def declared_for(self, agent: str) -> list[tuple[str, Mode | None]]:
        """지금 배포된 그래프의 연결과 권한 에이전트 — 이 에이전트가 부를 수 있는 피호출자."""
        callees = {s for s in self.stewards if s != agent}
        for graph in self.store.live_graphs(agent):
            try:
                topology = self.catalog.graph(graph)
            except AaestroError as err:
                if err.code == ErrorCode.NF_001:
                    continue
                raise
            agent_of = {n.id: agent_name(n.agent) for n in topology.spec.nodes if n.agent}
            callees |= {
                agent_of[c.callee]
                for c in topology.spec.connections
                if agent_of.get(c.caller) == agent and c.callee in agent_of
            }
        return [(callee, None) for callee in sorted(callees)]

    def _connected(self, graph: str, caller: str, callee: str) -> bool:
        return self.connection(graph, caller, callee) is not None

    def connection(self, graph: str, caller: str, callee: str) -> ConnectionSpec | None:
        """The declared ``caller → callee`` connection in ``graph`` — 없으면 None.

        같은 두 에이전트를 잇는 연결이 여럿이면 응답 예산이 있는 것 중 가장 작은 예산을 고른다 —
        예산은 호출자를 지키는 장치라 선언 순서로 느슨한 쪽이 이기지 않게 (#372).
        """
        try:
            topology = self.catalog.graph(graph)
        except AaestroError as err:
            if err.code == ErrorCode.NF_001:
                return None
            raise
        # connections 는 **노드 id** 를 잇는다 — 노드의 에이전트로 풀어서 비교한다
        agent_of = {n.id: agent_name(n.agent) for n in topology.spec.nodes if n.agent}
        found = [
            c
            for c in topology.spec.connections
            if agent_of.get(c.caller) == caller and agent_of.get(c.callee) == callee
        ]
        budgeted = [c for c in found if c.response_budget is not None]
        if budgeted:
            return min(budgeted, key=lambda c: c.response_budget.tokens)  # type: ignore[union-attr]
        return found[0] if found else None


def _manifest(catalog: Catalog, agent: str) -> AgentManifest | None:
    try:
        return catalog.agent(agent)
    except AaestroError as err:
        if err.code == ErrorCode.NF_001:
            return None
        raise


ALL_TOOLS = "*"
"""화면에 보이는 "서버의 모든 도구" — 판정 대상 이름이 아니다 (도구 판정은 이름 하나씩)."""

HTTPS_PORT = 443
HTTP_PORT = 80

MODEL_PROVIDERS = frozenset({"anthropic", "openai-compat"})
"""이그레스 프록시가 종단하는 모델 provider — ``model`` 판정의 대상 이름이다 (#399).

호스트가 아니라 provider 이름으로 판정한다: 운영자가 회수하는 것은 "그 provider 의 모델 API" 이고,
``egress`` (CONNECT 목적지) 와 판정 공간이 갈려 ``runtime.egress`` 의 호스트 목록으로 운영자 키를
쓰는 종단이 열리지 않는다. 반대로 provider 선언이 같은 이름의 CONNECT 터널을 열지도 않는다."""

LEGACY_PROVIDER_HOSTS = {
    "anthropic": "api.anthropic.com",
    "openai-compat": "openai-compat.invalid",
}
"""#399 전에 모델 API 종단을 판정하던 ``egress`` 대상 — 그 이름의 운영자 회수를 잇는 데만 쓴다.

그 이름에 대한 ``egress`` 회수는 만든 시점과 무관하게 ``model`` 판정에서도 거부로 센다 (업그레이드가
회수를 조용히 풀지 않게 — 시점을 가르지 않으므로 터널만 막는 회수는 없다). 부여는 잇지 않는다 —
``egress`` 부여로 모델 키를 쓰게 되는 것이 #399 의 결함이다."""


def legacy_egress_target(kind: ResourceKind, target: str) -> str | None:
    """The ``egress`` target that decided ``kind``/``target`` before it got its own kind.

    옛 운영자 회수를 잇는 데만 쓴다 (``registry._legacy_revocation``) — 부여는 잇지 않는다.

    - ``model`` (#399): ``LEGACY_PROVIDER_HOSTS``
    - ``decision`` (#740): ``{provider}.decision.invalid`` — #595 가 결정 종단을 판정하던 이름
    """
    if kind is ResourceKind.MODEL:
        return LEGACY_PROVIDER_HOSTS.get(target)
    if kind is ResourceKind.DECISION:
        return f"{target}.decision.invalid"
    return None


_COLONS = str.maketrans("：﹕", "::")
"""nameprep 이 ``:`` 로 바꾸는 글자 — 먼저 바꿔야 이름에 콜론이 남지 않는다 (#1301)."""


def egress_target(host: str, port: int = HTTPS_PORT) -> str:
    """판정 대상 이름 — 443 은 생략한다. 선언과 CONNECT 가 같은 이름을 쓰게 한 곳에서 정한다.

    주소로 읽히는 호스트는 표준형이다 (#1312) — ``1572395042`` 로 적힌 선언이 ``93.184.216.34`` 의
    회수를 비껴가지 않게. 포트가 붙은 IPv6 는 대괄호로 묶는다 — 이어 붙이면 다른 주소로 읽힌다.
    낸 대상을 ``declared_egress_target`` 에 도로 넣으면 같은 대상이다: 표시된 그대로 회수한다.
    """
    host = _standard_address(host.lower())
    if port == HTTPS_PORT:
        return host
    return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"


def _standard_address(host: str) -> str:
    """주소면 표준형, 이름이면 그대로 — 같은 호스트에 닿는 표기는 한 이름이 된다."""
    if ":" not in host:
        host = host.rstrip(".")  # 이름의 끝 점만 — IPv6 의 끝 점은 zone 의 글자다
        return _ipv4(host) or host
    try:
        address = ipaddress.IPv6Address(host)
    except ValueError:
        return host
    if address.ipv4_mapped is not None:
        return str(address.ipv4_mapped)
    # zone 은 링크 로컬에서만 호스트를 가른다 — 해석기에 물으면 인터페이스 유무로 답이 갈린다
    return str(address) if address.is_link_local else str(address).partition("%")[0]


def _ipv4(host: str) -> str | None:
    """점 넷 십진 표준형 — 이름이면 None.

    ``ipaddress`` 는 숫자 하나 · 16진 · 8진 · 점 셋 미만을 주소로 읽지 않아 해석기와 어긋난다 —
    연결할 때와 같은 해석기에 DNS 질의 없이 묻는다.
    """
    try:
        found = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM, flags=socket.AI_NUMERICHOST)
    except (OSError, ValueError):  # 이름이거나 인코딩할 수 없는 값
        return None
    return str(found[0][4][0])


def target_host(host: str | None) -> str:
    """해석기가 찾는 이름 (``ascii_host``) — 선언 URL · 운영자 규칙 · CONNECT 가 함께 쓴다 (#1312).

    한쪽만 받는 이름은 선언되고도 회수할 수 없다.

    Raises:
        ValueError: 인코딩할 수 없거나, URL 구분자가 들었거나, 콜론이 들었는데 IPv6 가 아니거나,
            숫자 주소 뒤에 끝 점이 붙었다.
    """
    name = ascii_host(host)
    if set(name) & set("/?#@[]"):
        raise ValueError("host has a url delimiter")
    if ":" in name:
        ipaddress.IPv6Address(name)
    elif name.endswith(".") and _ipv4(name.rstrip(".")) is not None:
        # 대상은 주소가 되는데 해석기는 DNS 이름으로 묻는다 — 판정한 곳과 다른 곳에 닿을 수 있다
        raise ValueError("numeric address has a trailing dot")
    return name


def target_port(port: str) -> int:
    """포트 — ASCII 숫자만. ``int`` 는 ``4_43`` · ``+443`` · 전각 숫자도 받는다.

    Raises:
        ValueError: 숫자가 아니거나 범위 밖이다.
    """
    if not re.fullmatch("[0-9]{1,5}", port) or not 0 < int(port) < 65536:
        raise ValueError("port is not a valid port number")
    return int(port)


def declared_egress_target(value: str) -> str:
    """``host[:port]`` 선언 · 운영자 규칙을 판정 대상 이름으로 — ``:443`` · 빈 포트를 뗀다.

    비ASCII 이름은 ``url_target`` 과 같은 ASCII 이름이 된다 (#1249) — URL 에 적힌 대로 회수한 규칙이
    조용히 비껴가지 않게.

    Raises:
        ValueError: ``host[:port]`` 로 읽히지 않는다 (#1312) — 어떤 판정과도 맞지 않을 대상이다.
    """
    value = value.translate(_COLONS)
    # CONNECT 의 _split_authority 와 같게 대괄호를 벗긴다 — 닫는 대괄호가 없는 깨진 값은 아래로 둔다
    if value.startswith("[") and "]" in value:
        host, _, rest = value[1:].partition("]")
        if rest and not rest.startswith(":"):
            raise ValueError("bracketed host is followed by something other than a port")
        port = rest[1:]
    elif value.count(":") > 1 and not value.startswith("["):
        host, port = value, ""  # 대괄호 없는 IPv6 — 끝 조각은 포트가 아니다
    else:
        host, _, port = value.rpartition(":") if ":" in value else (value, "", "")
    # 포트를 뗀 이름만 바꾼다 — url_target 과 같은 순서다 (대괄호 안의 zone 이름 포함)
    target = egress_target(target_host(host), target_port(port) if port else HTTPS_PORT)
    if not target_is_valid(target):
        raise ValueError("egress target is not host[:port]")
    return target


@dataclass(frozen=True)
class EgressBaseline:
    """Declared egress destinations.

    - 매니페스트 ``runtime.egress``
    - external MCP 서버 ``url`` 의 호스트

    모델 · 결정 provider 는 여기 없다 — 그 종단은 ``model`` · ``decision`` 판정이다
    (``ModelBaseline`` #399, ``DecisionBaseline`` #740).

    선언을 요청마다 읽는다 — 목적지 추가·삭제가 재시작 없이 다음 판정에 반영된다.
    ``identity`` 는 보지 않는다 — 선언이 이름당 하나인 매니페스트에 있다 (모듈 docstring).
    """

    catalog: Catalog

    def allows(
        self, agent: str, target: str, mode: Mode | None, identity: Identity | None = None
    ) -> bool:
        try:
            manifest = self.catalog.agent(agent)
        except AaestroError as err:
            if err.code == ErrorCode.NF_001:
                return False
            raise
        return target in self.declared(manifest)

    def declared_for(self, agent: str) -> list[tuple[str, Mode | None]]:
        manifest = _manifest(self.catalog, agent)
        return [] if manifest is None else [(t, None) for t in sorted(self.declared(manifest))]

    @staticmethod
    def declared(manifest: AgentManifest) -> frozenset[str]:
        # 읽히지 않는 항목은 매니페스트 스키마가 거절했다 (RuntimeSpec.egress)
        targets = {declared_egress_target(entry) for entry in manifest.spec.runtime.egress}
        for server in manifest.spec.mcp.servers:
            target = url_target(server.url) if server.url is not None else None
            if target is not None:
                targets.add(target)
        return frozenset(targets)


@dataclass(frozen=True)
class ModelBaseline:
    """Declared model providers — ``spec.model`` (primary and fallbacks) only (#399).

    노드 · 배포 override 는 manifest 가 선언한 provider 집합 안에서만 provider 를 바꾸므로
    (02 Manifest Rules 9) 이 집합이 곧 override 까지 덮는다. ``runtime.egress`` 는 보지 않는다.
    ``identity`` 도 보지 않는다 — 배포의 override 가 집합을 넓히지 못하고 선언은 이름당 하나인
    매니페스트에 있다 (모듈 docstring). ``DecisionBaseline`` 도 같다.
    """

    catalog: Catalog

    def allows(
        self, agent: str, target: str, mode: Mode | None, identity: Identity | None = None
    ) -> bool:
        manifest = _manifest(self.catalog, agent)
        return manifest is not None and target in self.declared(manifest)

    def declared_for(self, agent: str) -> list[tuple[str, Mode | None]]:
        manifest = _manifest(self.catalog, agent)
        return [] if manifest is None else [(t, None) for t in sorted(self.declared(manifest))]

    @staticmethod
    def declared(manifest: AgentManifest) -> frozenset[str]:
        # 구독 직결 (#1099) 은 프록시 종단을 쓰지 않는다 — 열어 두면 신원으로 운영자 키를 쓴다
        if manifest.spec.model.credential == "subscription":
            return frozenset()
        # fallback provider 도 선언이다 — 빠지면 전환한 호출을 프록시가 거부한다
        return manifest.spec.model.providers() & MODEL_PROVIDERS


@dataclass(frozen=True)
class DecisionBaseline(ModelBaseline):
    """Declared decision provider — ``spec.decision.provider`` only (#740).

    ``ModelBaseline`` 과 판정 규칙이 같고 선언을 읽는 자리만 다르다. 대상은 설정
    ``decision.providers`` 의 이름이다 — 레지스트리는 설정을 읽지 않으므로 매니페스트만으로
    정해진다.
    ``runtime.egress`` 는 보지 않는다 — ``<provider>.decision.invalid`` 를 적어도 열리지 않는다.
    """

    @staticmethod
    def declared(manifest: AgentManifest) -> frozenset[str]:
        decision = manifest.spec.decision
        return frozenset() if decision is None else frozenset({decision.provider})


def url_target(url: str) -> str | None:
    """An http(s) URL's egress target — the name a remote MCP server is decided under.

    선언 판정과 프록시의 원격 MCP 종단이 같은 이름을 쓰게 한 곳에서 정한다. 실제로 해석 · 연결하는
    ASCII 이름이다 (#1249) — 적힌 표기로 판정하면 ``ｅvil.example`` 이 ``evil.example`` 의 회수를
    비껴간다. 풀 수 없는 URL · 해석할 수 없는 호스트 · 판정 대상의 형식을 어기는 이름은 None —
    한 에이전트의 잘못된 선언으로 판정이 터지면 안 된다. 호출자는 None 을 거절로 다룬다.
    """
    try:
        parts = with_ascii_host(urlsplit(url))
        host, port = target_host(parts.hostname), parts.port
    except ValueError:  # UnicodeError 포함
        return None
    default = HTTPS_PORT if parts.scheme == "https" else HTTP_PORT
    target = egress_target(host, port or default)
    return target if target_is_valid(target) else None


def connects_to(url: str) -> dict[str, str | None]:
    """What a screen shows next to a declared http(s) URL (#1303) — 표시용이다.

    적힌 원문의 authority 와 견준다 — 파서가 지우거나 바꾼 글자 (탭 · 개행 · 켈빈 기호) 도 차이다.

    Returns:
        ``{}`` when the written host is the decided name up to ASCII case and the default port,
        ``{"connects_to": <target>}`` otherwise, ``None`` as the name when there is none.
    """
    target = url_target(url)
    if target is None:
        return {"connects_to": None}
    scheme, _, rest = url.partition("://")
    written = re.split("[/?#]", rest, maxsplit=1)[0]
    # 대상은 443 을 생략하고, 그때 IPv6 는 대괄호가 없다
    name = f"[{target}]" if target.count(":") > 1 and not target.startswith("[") else target
    same = {name, f"{name}:{HTTPS_PORT}"}
    if scheme.lower() == "http":
        same.add(name.removesuffix(f":{HTTP_PORT}"))
    # isascii 먼저 — lower() 가 켈빈 기호를 k 로 바꾼다
    if written.isascii() and written.lower() in same:
        return {}
    return {"connects_to": target}


@dataclass(frozen=True)
class McpToolBaseline:
    """Declared MCP tools the proxy terminates — ``server/tool`` (#282, #304).

    프록시가 종단하는 서버(external, sidecar)만 대상이다 — stdio 서버의 도구는 컨테이너 안에서 돌아
    프록시가 보지 못한다. ``allowed_tools`` 를 선언했으면 그 목록만, 아니면 그 서버의 모든 도구가
    기본 권한이다. ``identity`` 는 보지 않는다 — 선언이 이름당 하나인 매니페스트에 있다
    (모듈 docstring).
    """

    catalog: Catalog

    def allows(
        self, agent: str, target: str, mode: Mode | None, identity: Identity | None = None
    ) -> bool:
        server, _, tool = target.partition("/")
        if not (server and tool):
            return False
        try:
            manifest = self.catalog.agent(agent)
        except AaestroError as err:
            if err.code == ErrorCode.NF_001:
                return False
            raise
        for declared in manifest.spec.mcp.servers:
            if declared.name == server and _terminated(declared):
                return not declared.allowed_tools or tool in declared.allowed_tools
        return False

    def declared_for(self, agent: str) -> list[tuple[str, Mode | None]]:
        """프록시가 종단하는 서버의 선언 도구 — ``allowed_tools`` 가 없으면 ``server/*``."""
        manifest = _manifest(self.catalog, agent)
        if manifest is None:
            return []
        found: list[tuple[str, Mode | None]] = []
        for server in manifest.spec.mcp.servers:
            if not _terminated(server):
                continue
            tools = server.allowed_tools or (ALL_TOOLS,)
            found += [(f"{server.name}/{tool}", None) for tool in tools]
        return found


def _terminated(server: McpServerSpec) -> bool:
    """프록시가 종단하는 서버인가 — external 이거나 사이드카. stdio 는 컨테이너 안이다."""
    return server.url is not None or server.sidecar is not None


__all__ = [
    "DIRECT_RUN_PREFIX",
    "LEGACY_PROVIDER_HOSTS",
    "MODEL_PROVIDERS",
    "RUN_SPACE_ID",
    "SPACE_ID",
    "A2ABaseline",
    "DecisionBaseline",
    "EgressBaseline",
    "McpToolBaseline",
    "ModelBaseline",
    "MemoryBaseline",
    "RunParticipation",
    "InheritedRunSpace",
    "RunRecords",
    "connects_to",
    "declared_egress_target",
    "egress_target",
    "legacy_egress_target",
    "target_host",
    "target_port",
    "url_target",
]
