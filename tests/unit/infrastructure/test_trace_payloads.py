"""Unit tests for the shared trace payload helpers (P5).

These helpers are pure projections between the provider contracts and the
root-span attributes. No test touches the network or the database.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest

from polyweb.infrastructure.trace_payloads import (
    _annotate_root,
    _annotate_root_error,
    _operation_name,
    _request_attributes,
    _search_results_payload,
)
from polyweb.models.cache import (
    CacheHitTier,
    CacheVolatilityTier,
    ItemCacheInfo,
    ResponseCacheInfo,
)
from polyweb.models.contracts import (
    FetchedDocument,
    FetchRequest,
    FetchResponse,
    SearchRequest,
    SearchResponse,
    SearchResult,
)
from polyweb.models.observability import (
    TraceAttribute,
    TraceFetchOutput,
    TraceOperation,
    TraceSearchOutput,
    parse_trace_output,
)


class _RecordingRuntime:
    """Minimal runtime double that captures root annotations."""

    def __init__(self) -> None:
        self.annotations: list[dict[str, Any]] = []

    def annotate_root(self, attributes: dict[str, Any]) -> None:
        self.annotations.append(dict(attributes))


def _search_pair() -> tuple[SearchRequest, SearchResponse]:
    request = SearchRequest(project_id="00000000-0000-4000-8000-0000000000aa", query="consensus")
    response = SearchResponse(
        query="consensus",
        provider="keenable",
        results=[
            SearchResult(
                title="Consensus",
                url="https://example.com/consensus",
                snippet="Raft and Paxos.",
            )
        ],
        total_results=1,
    )
    return request, response


def _fetch_pair() -> tuple[FetchRequest, FetchResponse]:
    request = FetchRequest(
        project_id="00000000-0000-4000-8000-0000000000aa", url="https://example.com/page"
    )
    response = FetchResponse(
        provider="keenable",
        document=FetchedDocument(
            url="https://example.com/page",
            content="hello world",
            fetched_at=datetime.now(UTC),
        ),
    )
    return request, response


def test_operation_name_follows_request_type() -> None:
    search, _ = _search_pair()
    fetch, _ = _fetch_pair()

    assert _operation_name(search) is TraceOperation.SEARCH
    assert _operation_name(fetch) is TraceOperation.FETCH


def test_request_attributes_carry_operation_routing_and_bound() -> None:
    search, _ = _search_pair()
    fetch, _ = _fetch_pair()

    search_attributes = _request_attributes(search)
    assert search_attributes[TraceAttribute.OPERATION] == "search"
    assert search_attributes[TraceAttribute.REQUEST_LIMIT] == search.limit

    fetch_attributes = _request_attributes(fetch)
    assert fetch_attributes[TraceAttribute.OPERATION] == "fetch"
    assert fetch_attributes[TraceAttribute.REQUEST_LIMIT] == fetch.max_chars


def test_search_results_payload_projects_each_result() -> None:
    _, response = _search_pair()

    (payload,) = _search_results_payload(response)

    assert payload.title == "Consensus"
    assert payload.url == "https://example.com/consensus"
    assert payload.snippet == "Raft and Paxos."


def test_annotate_search_root_writes_summary_attributes() -> None:
    runtime = _RecordingRuntime()
    request, response = _search_pair()

    _annotate_root(runtime, request, response)

    (attributes,) = runtime.annotations
    assert attributes[TraceAttribute.OPERATION] == "search"
    assert attributes[TraceAttribute.PROVIDER] == "keenable"
    assert attributes[TraceAttribute.REQUEST_QUERY] == "consensus"
    assert attributes[TraceAttribute.RESPONSE_RESULT_COUNT] == 1
    output = json.loads(attributes[TraceAttribute.RESPONSE_OUTPUT_JSON])
    assert output["kind"] == "search_results"
    assert output["results"][0]["title"] == "Consensus"


def test_annotate_fetch_root_writes_summary_attributes() -> None:
    runtime = _RecordingRuntime()
    request, response = _fetch_pair()

    _annotate_root(runtime, request, response)

    (attributes,) = runtime.annotations
    assert attributes[TraceAttribute.OPERATION] == "fetch"
    assert attributes[TraceAttribute.PROVIDER] == "keenable"
    assert attributes[TraceAttribute.REQUEST_URL] == "https://example.com/page"
    assert attributes[TraceAttribute.RESPONSE_RESULT_COUNT] == 1
    output = json.loads(attributes[TraceAttribute.RESPONSE_OUTPUT_JSON])
    assert output["kind"] == "fetch_document"
    assert output["content"] == "hello world"


def test_annotate_root_ignores_mismatched_pairs() -> None:
    runtime = _RecordingRuntime()
    search, _ = _search_pair()
    _, fetch_response = _fetch_pair()

    _annotate_root(runtime, search, fetch_response)

    assert runtime.annotations == []


def test_annotate_root_error_marks_type_and_message() -> None:
    runtime = _RecordingRuntime()
    error = RuntimeError("provider exploded")

    _annotate_root_error(runtime, error)

    (attributes,) = runtime.annotations
    assert attributes[TraceAttribute.ERROR_TYPE] == "RuntimeError"
    assert "error.message" not in attributes
    assert "provider exploded" not in str(attributes)


def test_output_projection_keeps_provider_contracts() -> None:
    _, search_response = _search_pair()
    _, fetch_response = _fetch_pair()

    assert search_response.model_dump(mode="json")["results"][0]["title"] == "Consensus"
    assert fetch_response.model_dump(mode="json")["document"]["content"] == "hello world"


@pytest.mark.parametrize("with_opt", [True, False])
def test_annotate_root_projects_cache_attributes_output_and_item_provenance(with_opt: bool) -> None:
    moment = datetime(2026, 9, 29, 12, 0, tzinfo=UTC)
    iso = moment.isoformat()
    rc = ResponseCacheInfo(cached=True, tier=CacheHitTier.EXACT)
    ic = ItemCacheInfo(cached=True)
    if with_opt:
        rc = ResponseCacheInfo(
            cached=True,
            tier=CacheHitTier.SEMANTIC,
            cached_at=moment,
            age_seconds=15,
            category=CacheVolatilityTier.EVERGREEN,
            estimated_savings_usd=Decimal("0.0025"),
            similarity=0.94,
        )
        ic = ItemCacheInfo(cached=True, tier=CacheHitTier.EXACT, cached_at=moment, age_seconds=12)
    s_req, s_res = _search_pair()
    f_req, f_res = _fetch_pair()
    results = [
        s_res.results[0].model_copy(update={"cache": ic}),
        SearchResult(title="Fresh", url="https://example.com/fresh"),
    ]
    rt = _RecordingRuntime()
    for pair in (
        (s_req, s_res.model_copy(update={"cache": rc, "results": results})),
        (f_req, f_res.model_copy(update={"cache": rc})),
        (s_req, s_res),
        (f_req, f_res),
    ):
        _annotate_root(rt, *pair)

    def _chk(m: dict[str, Any], exp: dict[str, Any]) -> None:
        assert (exp.items() <= m.items()) if with_opt else not (exp.keys() & m)

    s_a, f_a, raw_s, raw_f = rt.annotations
    opt_attrs = {
        TraceAttribute.CACHE_CACHED_AT: iso,
        TraceAttribute.CACHE_AGE_SECONDS: 15,
        TraceAttribute.CACHE_CATEGORY: "evergreen",
        TraceAttribute.CACHE_SAVINGS_USD: "0.0025",
        TraceAttribute.CACHE_SIMILARITY: 0.94,
    }
    opt_out = {"cached_at": iso, "cache_age_seconds": 15, "cache_category": "evergreen"}
    for attrs, cls, raw in ((s_a, TraceSearchOutput, raw_s), (f_a, TraceFetchOutput, raw_f)):
        assert attrs[TraceAttribute.CACHE_HIT_TIER] == rc.tier.value
        _chk(attrs, opt_attrs)
        raw_json = attrs[TraceAttribute.RESPONSE_OUTPUT_JSON]
        out = json.loads(raw_json)
        assert out["cache_hit_tier"] == rc.tier.value and isinstance(
            parse_trace_output(raw_json), cls
        )
        _chk(out, opt_out)
        assert TraceAttribute.CACHE_HIT_TIER not in raw
        assert "cache_hit_tier" not in json.loads(raw[TraceAttribute.RESPONSE_OUTPUT_JSON])
    cached_item, fresh_item = json.loads(s_a[TraceAttribute.RESPONSE_OUTPUT_JSON])["results"]
    assert cached_item["cached"] is True and "cached" not in fresh_item
    _chk(cached_item, {"cache_tier": "exact", "cached_at": iso, "cache_age_seconds": 12})
