"""Graph state schema utilities and merge rules.

그래프 state 스키마 해석과 병합 규칙. state 는 워크플로 계약 데이터이며,
노드는 선언된 키만 병합할 수 있다 — 전체 덮어쓰기는 금지된다.
"""

from __future__ import annotations

import copy
import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import structlog
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError, create_model

from aaestro.artifacts.delivery import DeliveredArtifactStore, delivered_store
from aaestro.core.agent import SUMMARY_CHARS, DeliveryBudget, is_delivered_value
from aaestro.core.decision import QuestionKind
from aaestro.core.errors import (
    AaestroError,
    ErrorCategory,
    ErrorCode,
    field_problems,
    raise_detached,
    require_encodable,
)
from aaestro.core.manifest import agent_name
from aaestro.core.topology import (
    NULLABLE_DECISION_OUTPUTS,
    GraphTopology,
    NodeSpec,
    StateField,
    StateSpec,
    resolve_import_ref,
)
from aaestro.orchestrator.state_artifacts import delivered_key

log = structlog.get_logger()

_STATE_PREFIX = "state."
_OUTPUT_PREFIX = "output."
_DECISION_PREFIX = "decision."

# 크기 측정용 — 값의 타입과 무관하게 runtime 본문과 같은 JSON 바이트를 낸다
_JSON: TypeAdapter[Any] = TypeAdapter(Any)

MAX_NODE_OUTPUT_BYTES = 1024 * 1024
"""Upper bound on one node's state update, in serialized JSON bytes (1 MiB).

노드 출력 하나 (``merge_output`` 의 갱신) 를 JSON 으로 직렬화한 UTF-8 바이트 상한이다 (#793).
근거: Agent Control API 본문 상한은 4 MiB (``core.body_caps.AGENTD_BODY_MAX_BYTES``) 이고, 직렬화
바이트로 재므로 JSON 이스케이프가 이미 들어 있다 — 한 노드가 상한 크기의 출력 셋 (3 MiB) 과
TaskRequest 봉투를 읽어도 4 MiB 안에 든다. 여러 노드 출력의 누적은 막지 않는다 —
``input_budget`` 과 ``state.compaction`` 의 몫이다.
"""


def _state_error(message: str, **details: Any) -> AaestroError:
    """state 스키마 불일치/병합 실패를 ``GRAPH_003`` 으로 만든다."""
    return AaestroError(
        category=ErrorCategory.GRAPH,
        code=ErrorCode.GRAPH_003,
        message=message,
        details=details,
    )


def resolve_state_schema(ref: str) -> type[BaseModel]:
    """Resolve a graph state schema reference to a pydantic model.

    그래프 state 스키마 참조를 pydantic 모델로 해석합니다.

    Args:
        ref: Importable reference such as ``aaestro.graphs.schemas:ResearchState``.

    Returns:
        The resolved state model class.

    Raises:
        AaestroError: GRAPH/``GRAPH_001`` if the ref cannot be imported,
            GRAPH/``GRAPH_003`` if the target is not a pydantic model.
    """
    target = resolve_import_ref(ref)
    if not (isinstance(target, type) and issubclass(target, BaseModel)):
        raise _state_error(f"state schema is not a pydantic model: {ref}", ref=ref)
    return target


_FIELD_TYPES: dict[str, Any] = {
    "string": str,
    "integer": int,
    "number": float,
    "boolean": bool,
    "array": list[Any],
    "object": dict[str, Any],
}
_EMPTY_FACTORIES: dict[str, Callable[[], Any]] = {"array": list, "object": dict}
_INLINE_MODELS: dict[str, type[BaseModel]] = {}


def resolve_graph_state(state: StateSpec, *, graph: str = "graph") -> type[BaseModel]:
    """The pydantic model for a graph's state, whichever way it was declared.

    그래프 state 의 pydantic 모델 — 인라인 ``fields`` 면 만들고, ``schema`` 면 import 합니다.

    Raises:
        AaestroError: GRAPH/``GRAPH_001`` or ``GRAPH_003`` from :func:`resolve_state_schema`.
    """
    if state.declared_fields is None:
        assert state.schema_ref is not None  # noqa: S101 — StateSpec 이 둘 중 하나를 강제
        return resolve_state_schema(state.schema_ref)
    return inline_state_model(graph, state.declared_fields)


def inline_state_model(graph: str, fields: Mapping[str, StateField]) -> type[BaseModel]:
    """YAML 필드 선언으로 state 모델을 만든다 — 같은 선언이면 같은 클래스를 돌려준다.

    레포의 state 모델과 같은 규칙이다: 불변(frozen), 목록·객체는 비어 있는 채로 시작한다.
    """
    key = json.dumps(
        [graph, {name: spec.model_dump(mode="json") for name, spec in fields.items()}],
        sort_keys=True,
    )
    cached = _INLINE_MODELS.get(key)
    if cached is not None:
        return cached
    definitions: dict[str, Any] = {name: _field_definition(spec) for name, spec in fields.items()}
    model: type[BaseModel] = create_model(
        f"{_class_name(graph)}State", __config__=ConfigDict(frozen=True), **definitions
    )
    _INLINE_MODELS[key] = model
    return model


def _field_definition(spec: StateField) -> tuple[Any, Any]:
    kind = _FIELD_TYPES[spec.type]
    description = spec.description
    # nullable 판정은 토폴로지 검증 (decision 출력) 과 같은 규칙이다 — StateField.nullable 한 곳
    if spec.nullable:
        return kind | None, Field(default=None, description=description)
    if spec.required:
        return kind, Field(..., description=description)
    if spec.default is not None:
        default = spec.default
        return kind, Field(default_factory=lambda: copy.deepcopy(default), description=description)
    return kind, Field(default_factory=_EMPTY_FACTORIES[spec.type], description=description)


def _class_name(graph: str) -> str:
    return "".join(part.capitalize() for part in graph.replace("_", "-").split("-")) or "Graph"


def state_fields(schema: type[BaseModel]) -> frozenset[str]:
    """List the declared field names of a state schema.

    state 스키마의 선언된 필드 이름을 반환합니다 — ``input_map`` 검증에 쓰입니다.
    """
    return frozenset(schema.model_fields)


def schema_defaults(schema: type[BaseModel] | None) -> dict[str, Any]:
    """Collect the schema's declared default values.

    state schema 가 선언한 기본값을 모읍니다 — LangGraph 채널은 값이 설정되기
    전까지 키를 만들지 않으므로, 기본값이 있는 필드도 state dict 에는 없습니다.
    """
    if schema is None:
        return {}
    return {
        name: field.get_default(call_default_factory=True)
        for name, field in schema.model_fields.items()
        if not field.is_required()
    }


def extract_input(
    node: NodeSpec, state: dict[str, Any], *, schema: type[BaseModel] | None = None
) -> dict[str, Any]:
    """Build a task input mapping from graph state.

    ``input_map`` 선언에 따라 state 에서 태스크 입력을 추출합니다. decision 노드는
    ``decision.state`` (질문의 조각 이름 → ``state.<field>``) 를 같은 규칙으로 읽습니다.
    ``state.<field>`` 형식만 state 를 참조하며, 그 외 값은 리터럴로 취급합니다.

    ``schema`` 를 주면 **선언된 기본값을 사용**합니다. LangGraph 채널은 값이
    설정되기 전까지 키를 만들지 않으므로, 기본값이 있는 필드를 읽는 노드가
    첫 실행에서 ``GRAPH_003`` 으로 막히는 것을 방지합니다 — 04 규칙은
    "``input_map`` 의 키가 **schema 에 존재**" 만 요구합니다.

    Args:
        node: The node whose ``input_map`` drives extraction.
        state: Current graph state.
        schema: State schema supplying declared defaults.

    Returns:
        The task input mapping.

    Raises:
        AaestroError: GRAPH/``GRAPH_003`` if a referenced field is absent from
            state and the schema declares no default for it.
    """
    defaults = schema_defaults(schema)
    extracted: dict[str, Any] = {}
    sources = node.decision.state if node.decision is not None else node.input_map
    for key, source in sources.items():
        # state 참조는 문자열 `state.<path>` 뿐 — 숫자/불리언/리스트 등은 리터럴
        if not (isinstance(source, str) and source.startswith(_STATE_PREFIX)):
            extracted[key] = source
            continue
        path = source.removeprefix(_STATE_PREFIX)
        extracted[key] = _read_path(state, path, node_id=node.id, source=source, defaults=defaults)
    return extracted


@dataclass(frozen=True)
class DeliveryTarget:
    """Where a ``reference`` node's originals go — the mount source and the run's deployment.

    ``reference`` 치환의 원문을 둘 곳. 쓰는 쪽과 runtime 의 읽기 전용 마운트가 같은 절대 경로를
    봐야 하므로 루트는 만들 때 한 번 절대 경로로 굳힌다.
    """

    state_root: Path
    deployment_of: Callable[[str], str | None]
    """run id → 배포 id. 라우팅이 쓰는 run 기록과 같은 값이어야 마운트가 맞다."""

    def __post_init__(self) -> None:
        object.__setattr__(self, "state_root", Path(self.state_root).resolve())


def _delivery_error(message: str, **details: Any) -> AaestroError:
    return AaestroError(
        category=ErrorCategory.GRAPH,
        code=ErrorCode.GRAPH_001,
        message=message,
        details=details,
    )


def delivery_needs_root(topology: GraphTopology) -> list[str]:
    """Ids of the nodes whose ``overflow: reference`` needs somewhere to keep originals.

    원문을 둘 곳이 있어야 하는 노드 — 배포 검증과 run 시작이 같은 판정을 쓴다.
    """
    return [
        node.id
        for node in topology.spec.nodes
        if node.input_budget is not None and node.input_budget.overflow == "reference"
    ]


def _substitute(text: str, tokens: int, ref: str | None) -> dict[str, Any]:
    summary = text[:SUMMARY_CHARS]
    if ref is None:
        return {"summary": summary, "tokens": tokens}
    return {"summary": summary, "artifact_ref": ref, "tokens": tokens}


async def fit_budget(
    values: dict[str, Any],
    budget: DeliveryBudget,
    *,
    store: DeliveredArtifactStore | None,
    key_of: Callable[[bytes], str],
) -> tuple[dict[str, Any], int]:
    """Substitute the biggest top-level values until ``values`` fit ``budget``.

    노드 입력과 A2A 응답이 같이 쓰는 치환 규칙 — 큰 값부터, 실제로 전달될 객체 (ref 포함) 의
    크기로 쓰기 전에 판정하고, 줄지 않으면 그대로 둔다. 같은 값은 바이트까지 같은 결과다.
    예산 안이면 ``values`` 를 **그대로** (같은 객체) 돌려준다. ``store`` 가 있으면 원문을
    ``key_of(원문)`` 에 쓰고 ``artifact_ref`` 를 싣는다 (``reference``), 없으면 발췌만
    (``truncate``).

    Raises:
        AaestroError: VALIDATION/``VAL_002`` (``details.kind: budget``) for ``overflow: fail``.
    """
    # 오케스트레이터 계층이 memory 를 모듈 수준에서 끌어오지 않게 lazy import
    from aaestro.memory.recall import estimate_tokens, token_text

    sizes = {key: estimate_tokens(value) for key, value in values.items()}
    total = sum(sizes.values())
    if total <= budget.tokens:
        return values, total
    if budget.overflow == "fail":
        raise AaestroError(
            category=ErrorCategory.VALIDATION,
            code=ErrorCode.VAL_002,
            message="delivered values exceed the declared budget",
            retryable=False,
            details={
                "kind": "budget",
                "fields": sorted(values),
                "tokens": total,
                "limit": budget.tokens,
            },
        )

    if store is not None:
        # 쓰기 전에 전부 검사한다 — 뒤 값의 거절이 앞 값의 고아 원문을 남기지 않게. 바꿔 쓰지 않고
        # 거절한다: 원문이 달라지면 artifact_read 가 다른 내용을 돌려준다
        for key, value in values.items():
            if not is_delivered_value(value):
                require_encodable(
                    token_text(value),
                    message="delivered value is not encodable",
                    details={"field": key},
                )

    delivered = dict(values)
    # 큰 값부터 — 키 이름으로 동률을 깨서 같은 입력이 늘 같은 치환을 낳게 한다
    for key in sorted(values, key=lambda k: (-sizes[k], k)):
        if total <= budget.tokens:
            break
        value = values[key]
        if is_delivered_value(value):
            continue
        text = token_text(value)
        # 쓰기 전에, 실제로 전달될 객체 (ref 포함) 의 크기로 판정 — 줄지 않으면 원문도 쓰지 않는다
        ref = data = name = None
        if store is not None:
            data = text.encode("utf-8")
            name = key_of(data)
            ref = store.ref_for(name)
        substitute = _substitute(text, sizes[key], ref)
        smaller = estimate_tokens(substitute)
        if smaller >= sizes[key]:
            continue
        if store is not None and data is not None and name is not None:
            await store.put(name, data)
        delivered[key] = substitute
        total += smaller - sizes[key]
    return delivered, total


async def deliver_inputs(
    node: NodeSpec,
    values: dict[str, Any],
    *,
    graph: str,
    run_id: str,
    delivery: DeliveryTarget | None,
) -> dict[str, Any]:
    """Fit a node's input into its ``input_budget`` — substitute the biggest values first.

    예산을 넘긴 입력의 큰 값부터 치환 객체로 갈아 끼운다 (같은 입력은 바이트까지 같은 결과 —
    agentd 의 멱등 합류가 입력이 아니라 task_id 로 합치므로 재시도가 같은 입력을 봐야 한다).
    ``fail`` 이면 ``VAL_002``. 예산 안이면 입력을 그대로 돌려준다.

    Raises:
        AaestroError: VALIDATION/``VAL_002`` (``overflow: fail``), GRAPH/``GRAPH_001`` if a
            ``reference`` node has nowhere to keep originals.
    """
    budget = node.input_budget
    if budget is None:
        return values
    # 목적지는 예산 판정보다 먼저 — 입력 크기로 결과가 갈리지 않게 (디렉토리는 put 에서만 생긴다)
    store = _delivered_store(node, run_id, delivery) if budget.overflow == "reference" else None
    delivered, total = await fit_budget(
        values, budget, store=store, key_of=lambda data: delivered_key(graph, run_id, node.id, data)
    )
    if delivered is values:
        return values
    log.info(
        "node input delivered under budget",
        graph=graph,
        run_id=run_id,
        node_id=node.id,
        agent=agent_name(node.agent) if node.agent else None,
        overflow=budget.overflow,
        fields=sorted(k for k in delivered if delivered[k] is not values[k]),
        within_budget=total <= budget.tokens,
    )
    return delivered


def _delivered_store(
    node: NodeSpec, run_id: str, delivery: DeliveryTarget | None
) -> DeliveredArtifactStore:
    """The store the receiving agent mounts — 배포를 알 수 없으면 조용히 건너뛰지 않고 거절한다."""
    if delivery is None or node.agent is None:
        raise _delivery_error(
            "reference delivery needs somewhere to keep the originals", node_id=node.id
        )
    deployment = delivery.deployment_of(run_id)
    if not deployment:
        raise _delivery_error(
            "reference delivery needs the run's deployment", node_id=node.id, run_id=run_id
        )
    return delivered_store(delivery.state_root, deployment, agent_name(node.agent))


def _read_path(
    state: dict[str, Any],
    path: str,
    *,
    node_id: str,
    source: str,
    defaults: dict[str, Any] | None = None,
) -> Any:
    """점 표기 경로로 state 값을 읽는다 — 없으면 schema 기본값으로 떨어진다."""
    parts = path.split(".")
    current: Any = state
    for index, part in enumerate(parts):
        if isinstance(current, dict) and part in current:
            current = current[part]
            continue
        # 최상위 필드이고 schema 가 기본값을 선언했으면 그것을 쓴다
        if index == 0 and defaults is not None and part in defaults:
            current = defaults[part]
            continue
        raise _state_error(
            f"state field not found: {source}",
            node_id=node_id,
        )
    return current


def merge_output(
    node: NodeSpec,
    output: dict[str, Any],
    *,
    schema: type[BaseModel] | None = None,
) -> dict[str, Any]:
    """Project a task output onto declared state keys.

    ``output_map`` 에 선언된 키만 state 갱신 대상으로 투영합니다 —
    노드가 state 전체를 덮어쓰는 패턴을 구조적으로 차단합니다.

    Args:
        node: The node whose ``output_map`` drives the projection.
        output: The task result output.
        schema: Optional state schema used to reject undeclared target keys.

    Returns:
        The partial state update (only declared keys).

    Raises:
        AaestroError: GRAPH/``GRAPH_003`` if a mapped source is absent from the
            output, a target key is not declared in the state schema, or the
            serialized update exceeds ``MAX_NODE_OUTPUT_BYTES`` (``details.kind: size``).
    """
    update: dict[str, Any] = {}
    known = state_fields(schema) if schema is not None else None
    # decision 노드의 출력은 결정 결과다 — 토폴로지 검증이 ``decision.`` 만 받았다
    prefix = _DECISION_PREFIX if node.decision is not None else _OUTPUT_PREFIX

    for state_key, source in node.output_map.items():
        if known is not None and state_key not in known:
            raise _state_error(
                f"output_map targets unknown state field: {state_key}",
                node_id=node.id,
            )
        path = source.removeprefix(prefix)
        value = _read_path(output, path, node_id=node.id, source=source)
        if schema is not None:
            # **변환 결과**를 쓴다: 검증만 하고 원값을 넣으면 "3" 이 int 필드에
            # 문자열로 남아, 계약을 강제한다면서 계약과 다른 값을 넣게 된다
            value = _coerced(schema, state_key, value, node_id=node.id)
        update[state_key] = value

    _check_output_size(update, node_id=node.id)
    return update


def _json_size(value: Any) -> int:
    """runtime 이 보낼 본문과 같은 모양의 바이트 수.

    ``model_dump(mode="json")`` + 압축 JSON, UTF-8 (비 ASCII 를 이스케이프하지 않는다).

    JSON 으로 만들 수 없는 값은 ``str`` 로 잰다 — 크기 검사가 새 실패를 만들지 않게.
    그래도 잴 수 없으면 (짝 없는 surrogate · 순환 참조) 0 으로 센다.
    """
    try:
        return len(_JSON.dump_json(value, fallback=str))
    except (ValueError, RecursionError):
        return 0


def _check_output_size(update: dict[str, Any], *, node_id: str) -> None:
    """노드 출력 하나가 상한을 넘으면 병합 전에 ``GRAPH_003`` 으로 거절한다 (값은 싣지 않는다).

    필드마다 잰다 — 잴 수 없는 필드 하나가 같은 갱신의 다른 필드를 검사에서 빼지 않게.
    합 + 봉투 (``{`` ``}``, 키, ``:``, ``,``) 는 갱신 전체를 직렬화한 길이와 같다.
    """
    sizes = {key: _json_size(value) for key, value in update.items()}
    envelope = 2 + max(len(sizes) - 1, 0) + sum(_json_size(key) + 1 for key in sizes)
    size = envelope + sum(sizes.values())
    if size <= MAX_NODE_OUTPUT_BYTES:
        return
    raise _state_error(
        f"node output exceeds state size limit: {node_id}",
        kind="size",
        field=max(sizes, key=sizes.__getitem__),
        size_bytes=size,
        limit=MAX_NODE_OUTPUT_BYTES,
        node_id=node_id,
    )


def _coerced(schema: type[BaseModel], field: str, value: Any, *, node_id: str) -> Any:
    """Validate one projected value against its declared field.

    투영값 하나를 선언된 필드로 검증하고, **변환된 값**을 돌려줍니다.

    **모델 전체가 아니라 필드 단위로 본다**: 노드는 state 일부만 돌려주므로,
    전체를 검증하면 아직 채워지지 않은 필수 필드에 걸린다.

    Returns:
        The value as the declared type sees it.

    Raises:
        AaestroError: GRAPH/``GRAPH_003`` if the value does not satisfy the
            declared type — 선언과 다른 타입이 들어가면 그것을 소비하는 노드가
            런타임에 깨지고, 원인이 몇 단계 뒤에서 드러난다.
    """
    declared = schema.model_fields.get(field)
    if declared is None:  # 앞선 known 검사가 이미 걸렀다
        return value
    try:
        return TypeAdapter(declared.annotation).validate_python(value)
    except ValidationError as err:
        raise_detached(
            _state_error(
                f"output does not satisfy the state field: {field}",
                node_id=node_id,
                field=field,
                problem=(field_problems(err) or [{"problem": "type mismatch"}])[0]["problem"],
            )
        )


def null_rejecting_decision_outputs(
    topology: GraphTopology, schema: type[BaseModel]
) -> list[tuple[str, str]]:
    """decision 노드가 null 일 수 있는 결과를 None 을 받지 않는 필드에 옮기는 곳 — (node_id, 키).

    인라인 ``fields`` 는 토폴로지 검증이 닫는다. ``schema`` ref 는 모델의 타입을 봐야 알 수 있다.
    """
    found: list[tuple[str, str]] = []
    for node in topology.spec.nodes:
        if node.decision is None:
            continue
        for state_key, source in node.output_map.items():
            declared = schema.model_fields.get(state_key)
            if declared is None or source.removeprefix(_DECISION_PREFIX) not in (
                NULLABLE_DECISION_OUTPUTS
            ):
                continue
            try:
                TypeAdapter(declared.annotation).validate_python(None)
            except ValidationError:
                found.append((node.id, state_key))
    return found


def decision_output_type_mismatches(
    node: NodeSpec,
    kind: QuestionKind,
    options: tuple[str, ...],
    state: StateSpec,
    schema: type[BaseModel] | None,
) -> list[tuple[str, str, str]]:
    """decision 노드가 결과를 그 타입을 받지 못하는 필드에 옮기는 곳 — (키, 출력, 기대 타입).

    인라인 ``fields`` 는 ``value`` 만 본다 (나머지는 토폴로지 검증이 spec 만으로 닫는다).
    ``schema`` 는 출력 종류별로 나올 수 있는 값 전부를 필드 타입에 넣고, 하나라도 거절하면 낸다.
    모르는 출력 (``output.x`` · ``decision.foo``) 은 건너뛴다 — 토폴로지 검증이 GRAPH_001 이다.
    """
    keys = options or ("true", "false")
    samples: dict[str, tuple[str, list[Any]]] = {
        "value": (
            ("boolean", [True, False])
            if kind is QuestionKind.PREDICATE
            else ("string", list(options))
        ),
        "probability": ("number", [0.5]),
        "distribution": ("object", [dict.fromkeys(keys, 0.5)]),
        "band": ("string", ["act", "uncertain", "reject"]),
    }
    found: list[tuple[str, str, str]] = []
    for state_key, source in node.output_map.items():
        output = source.removeprefix(_DECISION_PREFIX)
        if output == source or output not in samples:
            continue
        expected, values = samples[output]
        if state.declared_fields is not None:
            declared_field = state.declared_fields.get(state_key)
            if output == "value" and declared_field is not None and declared_field.type != expected:
                found.append((state_key, output, expected))
            continue
        declared = schema.model_fields.get(state_key) if schema is not None else None
        if declared is None:
            continue
        adapter: TypeAdapter[Any] = TypeAdapter(declared.annotation)
        if not all(_accepts(adapter, value) for value in values):
            found.append((state_key, output, expected))
    return found


def _accepts(adapter: TypeAdapter[Any], value: Any) -> bool:
    try:
        adapter.validate_python(value)
    except ValidationError:
        return False
    return True


def validate_state(schema: type[BaseModel], state: dict[str, Any]) -> dict[str, Any]:
    """Validate a state mapping against the graph state schema.

    state 매핑을 그래프 state 스키마로 검증합니다.

    Args:
        schema: The graph state model.
        state: The state mapping to validate.

    Returns:
        The validated state as a plain mapping.

    Raises:
        AaestroError: GRAPH/``GRAPH_003`` if the state does not satisfy the schema.
    """
    try:
        return schema.model_validate(state).model_dump()
    except ValidationError as err:
        # 어느 필드가 왜 틀렸는지 알려주지 않으면 운영자가 고칠 수 없다
        # (config.py 의 CFG_001 과 같은 수준으로 맞춘다)
        raise_detached(
            _state_error(
                "state does not satisfy the graph schema",
                schema=schema.__name__,
                errors=field_problems(err),
            )
        )
