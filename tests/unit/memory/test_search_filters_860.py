"""Search filters (kinds · tags) reach the index through client and service (#860, #748)."""

from __future__ import annotations

import pytest

from aaestro.core.agent import TaskMemory
from aaestro.core.errors import AaestroError, ErrorCode
from aaestro.memory.entry import MemoryFilter
from aaestro.memory.http import SearchRequest
from aaestro.modules.memoryset import MemoryKind
from tests.unit.memory.test_http import served  # noqa: F401  (fixture)


async def _seed(served):  # noqa: F811
    access, _service, _token, _space, indexer, _tokens = served
    items = {
        "fact_mcp": await access.append(
            "local::longterm", kind=MemoryKind.FACT, content="sidecar note one", tags=["mcp", "a"]
        ),
        "obs_mcp": await access.append(
            "local::longterm", kind=MemoryKind.OBSERVATION, content="sidecar note two", tags=["mcp"]
        ),
        "fact_other": await access.append(
            "local::longterm", kind=MemoryKind.FACT, content="sidecar note three", tags=["other"]
        ),
    }
    indexer.drain()
    return access, {name: item.entry_id for name, item in items.items()}


async def _ids(access, **kwargs):
    return {hit.entry.entry_id for hit in await access.search("sidecar note", **kwargs)}


async def test_kinds_filter_keeps_only_those_kinds(served):  # noqa: F811
    access, ids = await _seed(served)
    found = await _ids(access, filters=MemoryFilter(kinds=[MemoryKind.FACT]))
    assert found == {ids["fact_mcp"], ids["fact_other"]}


async def test_tags_filter_requires_every_tag(served):  # noqa: F811
    access, ids = await _seed(served)
    assert await _ids(access, filters=MemoryFilter(tags=["mcp"])) == {
        ids["fact_mcp"],
        ids["obs_mcp"],
    }
    assert await _ids(access, filters=MemoryFilter(tags=["mcp", "a"])) == {ids["fact_mcp"]}


async def test_kinds_and_tags_combine(served):  # noqa: F811
    access, ids = await _seed(served)
    found = await _ids(access, filters=MemoryFilter(kinds=[MemoryKind.OBSERVATION], tags=["mcp"]))
    assert found == {ids["obs_mcp"]}


async def test_filter_applies_before_k_selection(served):  # noqa: F811
    """k=1 이어도 필터에 맞는 항목이 (점수가 더 높은 다른 항목에 밀려) 사라지지 않는다."""
    access, _service, *_rest, indexer, _tokens = served
    for _ in range(3):
        await access.append(
            "local::longterm", kind=MemoryKind.FACT, content="sidecar note", tags=["x"]
        )
    target = await access.append(
        "local::longterm", kind=MemoryKind.SUMMARY, content="sidecar", tags=["y"]
    )
    indexer.drain()
    only_summary = MemoryFilter(kinds=[MemoryKind.SUMMARY])
    found = await access.search("sidecar note", k=1, filters=only_summary)
    assert [hit.entry.entry_id for hit in found] == [target.entry_id]


async def test_http_wire_carries_filters(served):  # noqa: F811
    access, ids = await _seed(served)
    # 클라이언트 검증을 지나지 않는 원시 요청 — 서비스 단계의 적용을 따로 지킨다
    raw = await access._post(
        "/v1/search", {"query": "sidecar note", "filters": {"kinds": ["observation"]}}
    )
    assert {item["entry"]["entry_id"] for item in raw} == {ids["obs_mcp"]}


def test_request_model_rejects_unknown_filter_keys():
    with pytest.raises(ValueError):
        SearchRequest.model_validate({"query": "q", "filters": {"kind": ["fact"]}})


@pytest.mark.parametrize(
    "bad", [{"kinds": ["nope"]}, {"tags": [" pad"]}, {"tags": [""]}, {"extra": 1}]
)
async def test_bad_filters_are_val_002_without_the_value(served, bad):  # noqa: F811
    access, *_ = served
    with pytest.raises(AaestroError) as exc_info:
        await access.search("q", filters=bad)
    assert exc_info.value.code == ErrorCode.VAL_002
    assert "pad" not in str(exc_info.value.details) + exc_info.value.message


async def test_unknown_search_arguments_are_refused(served):  # noqa: F811
    access, *_ = served
    with pytest.raises(AaestroError) as exc_info:
        await access.search("q", kind=["fact"])
    assert exc_info.value.code == ErrorCode.VAL_002

    with pytest.raises(AaestroError) as exc_info:
        await TaskMemory(access, None).search("q", kind=["fact"])
    assert exc_info.value.code == ErrorCode.VAL_002
