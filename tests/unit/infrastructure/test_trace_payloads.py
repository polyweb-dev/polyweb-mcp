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

from polyweb.infrastructure.observability import NO_OP_OBSERVABILITY
from polyweb.infrastructure.trace_payloads import (
    _annotate_cache_miss_root,
    _annotate_root,
    _annotate_root_error,
    _operation_name,
    _request_attributes,
    _search_results_payload,
)
from polyweb.models.cache import (
    CacheHitTier,
    CacheMode,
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

    s_req, _ = _search_pair()
    f_req, _ = _fetch_pair()
    s_cached = s_req.model_copy(update={"cache_mode": CacheMode.CACHED})
    f_cached = f_req.model_copy(update={"cache_mode": CacheMode.CACHED})
    f_zdr = f_cached.model_copy(update={"zero_data_retention": True})
    miss_err = type(
        "MissErr", (Exception,), {"category": "cache_only_miss", "reason": "cache_miss"}
    )("miss")
    pii_err = type("MissErr", (Exception,), {"category": "cache_only_miss", "reason": "pii:email"})(
        "pii"
    )
    unsafe_err = type(
        "MissErr", (Exception,), {"category": "cache_only_miss", "reason": "jane@example.org"}
    )("raw")
    _annotate_cache_miss_root(runtime, s_cached, miss_err, cache_hit_tier="miss")
    _annotate_cache_miss_root(runtime, f_cached, miss_err, cache_hit_tier="miss")
    _annotate_cache_miss_root(runtime, s_cached, pii_err, cache_hit_tier="bypass")
    _annotate_cache_miss_root(runtime, f_cached, unsafe_err, cache_hit_tier="bypass")
    _annotate_cache_miss_root(runtime, f_zdr, miss_err, cache_hit_tier="miss")
    _annotate_cache_miss_root(NO_OP_OBSERVABILITY, s_cached, miss_err, cache_hit_tier="miss")
    s_m, f_m, s_b, f_b, f_z = runtime.annotations[-5:]
    assert s_m[TraceAttribute.ERROR_TYPE] == "cache_only_miss"
    assert s_m[TraceAttribute.CACHE_HIT_TIER] == "miss"
    assert s_m[TraceAttribute.CACHE_MODE] == "cached"
    assert s_m[TraceAttribute.CACHE_BYPASS_REASON] == "cache_miss"
    assert s_m[TraceAttribute.REQUEST_QUERY] == "consensus"
    assert f_m[TraceAttribute.REQUEST_URL] == "https://example.com/page"
    assert s_b[TraceAttribute.CACHE_HIT_TIER] == "bypass"
    assert s_b[TraceAttribute.CACHE_BYPASS_REASON] == "pii:email"
    assert TraceAttribute.REQUEST_QUERY not in s_b and TraceAttribute.REQUEST_URL not in f_b
    assert f_b[TraceAttribute.CACHE_HIT_TIER] == "bypass"
    assert TraceAttribute.CACHE_BYPASS_REASON not in f_b
    assert f_z[TraceAttribute.CACHE_HIT_TIER] == "miss" and TraceAttribute.REQUEST_URL not in f_z


def test_output_projection_keeps_provider_contracts() -> None:
    _, search_response = _search_pair()
    _, fetch_response = _fetch_pair()

    assert search_response.model_dump(mode="json")["results"][0]["title"] == "Consensus"
    assert fetch_response.model_dump(mode="json")["document"]["content"] == "hello world"


@pytest.mark.parametrize(
    ("cached", "tier", "opt"),
    [
        (True, CacheHitTier.SEMANTIC, "full"),
        (True, CacheHitTier.EXACT, "none"),
        (False, CacheHitTier.MISS, "zero"),
        (False, CacheHitTier.BYPASS, "none"),
    ],
)
def test_annotate_root_projects_cache_attributes_output_and_item_provenance(
    cached: bool, tier: CacheHitTier, opt: str
) -> None:
    m, ta = datetime(2026, 9, 29, 12, 0, tzinfo=UTC), TraceAttribute
    iso = m.isoformat()
    a_k = (
        ta.CACHE_CACHED_AT,
        ta.CACHE_AGE_SECONDS,
        ta.CACHE_CATEGORY,
        ta.CACHE_SAVINGS_USD,
        ta.CACHE_SIMILARITY,
        ta.CACHE_BYPASS_REASON,
        ta.CACHE_MODE,
        ta.CACHE_TTL_REMAINING_SECONDS,
        ta.CACHE_SOURCE_PROVIDER,
    )
    o_k = (
        "cached_at",
        "cache_age_seconds",
        "cache_category",
        "cache_similarity",
        "cache_bypass_reason",
        "cache_mode",
        "cache_ttl_remaining_seconds",
        "cache_source_provider",
    )
    i_k = ("cache_tier", "cached_at", "cache_age_seconds")
    rc, ic = ResponseCacheInfo(cached=cached, tier=tier), ItemCacheInfo(cached=cached)
    req_mode = CacheMode.LIVE if tier is CacheHitTier.BYPASS else CacheMode.AUTO
    exp_a: dict[str, Any] = {ta.CACHE_MODE: req_mode.value}
    exp_o: dict[str, Any] = {"cache_mode": req_mode.value}
    exp_i: dict[str, Any] = {}
    if cached:
        exp_a[ta.CACHE_SOURCE_PROVIDER] = "keenable"
        exp_o["cache_source_provider"] = "keenable"
    if opt == "full":
        rc = rc.model_copy(
            update={
                "cached_at": m,
                "age_seconds": 15,
                "ttl_seconds": 300,
                "category": CacheVolatilityTier.EVERGREEN,
                "estimated_savings_usd": Decimal("0.0025"),
                "similarity": 0.94,
            }
        )
        ic = ItemCacheInfo(cached=cached, tier=CacheHitTier.EXACT, cached_at=m, age_seconds=12)
        exp_a |= {
            ta.CACHE_CACHED_AT: iso,
            ta.CACHE_AGE_SECONDS: 15,
            ta.CACHE_CATEGORY: "evergreen",
            ta.CACHE_SAVINGS_USD: "0.0025",
            ta.CACHE_SIMILARITY: 0.94,
            ta.CACHE_TTL_REMAINING_SECONDS: 285,
        }
        exp_o |= {
            "cached_at": iso,
            "cache_age_seconds": 15,
            "cache_category": "evergreen",
            "cache_similarity": 0.94,
            "cache_ttl_remaining_seconds": 285,
        }
        exp_i = dict(zip(i_k, ("exact", iso, 12), strict=True))
    elif opt == "zero":
        rc = rc.model_copy(
            update={"age_seconds": 0, "estimated_savings_usd": Decimal("0"), "similarity": 0.0}
        )
        ic = ic.model_copy(update={"age_seconds": 0})
        exp_a |= {ta.CACHE_AGE_SECONDS: 0, ta.CACHE_SAVINGS_USD: "0", ta.CACHE_SIMILARITY: 0.0}
        exp_o |= {"cache_age_seconds": 0, "cache_similarity": 0.0}
        exp_i = {"cache_age_seconds": 0}
    elif tier is CacheHitTier.BYPASS:
        rc = rc.model_copy(update={"bypass_reason": "cache_mode_live"})
        exp_a[ta.CACHE_BYPASS_REASON] = "cache_mode_live"
        exp_o["cache_bypass_reason"] = "cache_mode_live"
    s_req, s_res = _search_pair()
    f_req, f_res = _fetch_pair()
    s_req = s_req.model_copy(update={"cache_mode": req_mode})
    f_req = f_req.model_copy(update={"cache_mode": req_mode})
    items = [
        s_res.results[0].model_copy(update={"cache": ic}),
        SearchResult(title="Fresh", url="https://example.com/fresh"),
    ]
    cached_s = s_res.model_copy(update={"cache": rc, "results": items})
    cached_f = f_res.model_copy(update={"cache": rc})
    rt = _RecordingRuntime()
    for req, res in ((s_req, cached_s), (f_req, cached_f), (s_req, s_res), (f_req, f_res)):
        _annotate_root(rt, req, res)
    s_a, f_a, raw_s, raw_f = rt.annotations
    for attrs, cls, raw in ((s_a, TraceSearchOutput, raw_s), (f_a, TraceFetchOutput, raw_f)):
        assert attrs[ta.CACHE_HIT_TIER] == tier.value
        assert exp_a.items() <= attrs.items() and not ((set(a_k) - exp_a.keys()) & attrs.keys())
        raw_j = attrs[ta.RESPONSE_OUTPUT_JSON]
        out = json.loads(raw_j)
        assert out["cache_hit_tier"] == tier.value and isinstance(parse_trace_output(raw_j), cls)
        assert exp_o.items() <= out.items() and not ((set(o_k) - exp_o.keys()) & out.keys())
        assert ta.CACHE_HIT_TIER not in raw
        assert "cache_hit_tier" not in json.loads(raw[ta.RESPONSE_OUTPUT_JSON])
    c_item, f_item = json.loads(s_a[ta.RESPONSE_OUTPUT_JSON])["results"]
    assert c_item["cached"] is cached and "cached" not in f_item
    assert exp_i.items() <= c_item.items() and not ((set(i_k) - exp_i.keys()) & c_item.keys())
    p_c, p_f = _search_results_payload(cached_s)
    assert p_c.cached is cached and p_c.cached_at == ic.cached_at and p_f.cached is None
    assert (p_c.cache_tier, p_c.cache_age_seconds) == (
        ic.tier.value if ic.tier else None,
        ic.age_seconds,
    )
