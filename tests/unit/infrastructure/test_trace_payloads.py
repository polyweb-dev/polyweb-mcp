"""Unit tests for the shared trace payload helpers (P5).

These helpers are pure projections between the provider contracts and the
root-span attributes. No test touches the network or the database.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import httpx
import pytest

from polyweb.infrastructure.observability import (
    NO_OP_OBSERVABILITY,
    bind_trace_capture,
    error_reason_of,
    error_type_of,
    use_observability,
)
from polyweb.infrastructure.resilience import ProviderOperationError
from polyweb.infrastructure.trace_payloads import (
    _aggregate_failure_billing,
    _annotate_cache_miss_root,
    _annotate_root,
    _annotate_root_error,
    _failure_billing,
    _operation_name,
    _request_attributes,
    _request_is_zdr,
    _search_results_payload,
    resolve_failure_billed,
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
    ProviderError,
    RoutingMode,
    RoutingPreference,
    SearchRequest,
    SearchResponse,
    SearchResult,
)
from polyweb.models.execution_failures import (
    ExecutionAllFailed,
    ExecutionAuthorityUnavailable,
    ExecutionBindingMissing,
    ExecutionQueueExpired,
)
from polyweb.models.observability import (
    TraceAttribute,
    TraceFetchOutput,
    TraceOperation,
    TraceSearchOutput,
    parse_trace_output,
)
from polyweb.models.projects import ProjectTracePolicy, TraceDetailPolicy
from polyweb.models.provider_limits import (
    LimitOperation,
    LimitStoreUnavailable,
    local_funds_denial,
)
from polyweb.services.execution_forward import ExecutionForwardError
from polyweb.services.execution_legs import (
    _failed_fanout_outcome,
    _provider_request_event_for_span,
    _provider_response_event_for_span,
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


def test_annotate_root_error_populates_provider_reason_billing_routing_and_sanitized_options() -> (
    None
):
    rt, ta = _RecordingRuntime(), TraceAttribute
    req = SearchRequest(
        query="replay probe",
        limit=8,
        routing=RoutingPreference(
            mode=RoutingMode.REQUIRE, providers=["firecrawl"], allow_fallback=False
        ),
        provider_options={
            "firecrawl": {
                "country": "US",
                "location": "token pw_secret_12345678",
                "scrape_options": {
                    "formats": ["markdown"],
                    "headers": {"Authorization": "Bearer secret-header-val"},
                },
            }
        },
    )
    _annotate_root_error(rt, ExecutionBindingMissing("no pool"), request=req)
    a = rt.annotations[-1]
    assert (a[ta.PROVIDER], a[ta.ERROR_TYPE], a[ta.BILLED], a[ta.COST_USD]) == (
        "firecrawl",
        "provider_not_configured",
        False,
        "0",
    )
    assert a[ta.ERROR_REASON] == "No eligible Firecrawl pool is configured for this project"
    assert (a[ta.ROUTING_MODE], a[ta.ROUTING_PROVIDERS], a[ta.ROUTING_FALLBACK]) == (
        "require",
        ["firecrawl"],
        False,
    )
    opts_raw = a[ta.REQUEST_OPTIONS]
    assert a[ta.REQUEST_QUERY] == "replay probe"
    assert "secret-header-val" not in opts_raw and "pw_secret_12345678" not in opts_raw
    opts = json.loads(opts_raw)
    assert (
        opts["limit"] == 8
        and "headers" not in opts["provider_options"]["firecrawl"]["scrape_options"]
    )

    fetch_req = FetchRequest(
        url="https://example.com/probe-402",
        routing=RoutingPreference(mode=RoutingMode.REQUIRE, providers=["firecrawl"]),
    )
    quota_err = ProviderOperationError(
        ProviderError(provider="firecrawl", code="quota_exhausted", status_code=402, message="x")
    )
    charged_err = ProviderOperationError(
        ProviderError(
            provider="firecrawl",
            code="fetch_failed",
            message="post-charge",
            details={"charged_document": True, "cost_usd": "0.002"},
        )
    )
    actual_only_err = ProviderOperationError(
        ProviderError(
            provider="firecrawl",
            code="fetch_failed",
            message="actual",
            details={"actual_usd": "0.004"},
        )
    )
    actual_doc_err = ProviderOperationError(
        ProviderError(
            provider="firecrawl",
            code="fetch_failed",
            message="actual-doc",
            details={"charged_document": True, "actual_usd": "0.005"},
        )
    )
    doc_no_usd_err = ProviderOperationError(
        ProviderError(
            provider="firecrawl",
            code="fetch_failed",
            message="doc-only",
            details={"charged_document": True},
        )
    )
    timeout_err = ProviderOperationError(
        ProviderError(provider="firecrawl", code="timeout_error", message="timed out")
    )
    budget_err = local_funds_denial(
        "firecrawl", operation=LimitOperation.SEARCH, reasons=["budget_exhausted"]
    )

    def _pe(code: str, status: int | None = None, details: dict[str, Any] | None = None):
        return ProviderOperationError(
            ProviderError(
                provider="firecrawl",
                code=code,
                status_code=status,
                message="m",
                details=details or {},
            )
        )

    def _fwd(cause: Exception) -> ExecutionForwardError:
        err = ExecutionForwardError("down", category="authority_unavailable")
        err.__cause__ = cause
        return err

    quota_from_http = _pe("quota_exhausted", 402)
    quota_from_http.__cause__ = httpx.HTTPStatusError(
        "402",
        request=httpx.Request("POST", "https://api.firecrawl.dev/v1/scrape"),
        response=httpx.Response(402),
    )

    start_idx = len(rt.annotations)
    for err, r, exp_code, exp_msg, exp_bill in (
        (
            quota_err,
            fetch_req,
            "quota_exhausted",
            "Firecrawl quota or credits exhausted (HTTP 402)",
            (False, "0"),
        ),
        (quota_from_http, fetch_req, "quota_exhausted", None, (False, "0")),
        (
            charged_err,
            fetch_req,
            "fetch_failed",
            "Firecrawl failed to fetch the target page",
            (True, "0.002"),
        ),
        (actual_only_err, fetch_req, "fetch_failed", None, (True, "0.004")),
        (actual_doc_err, fetch_req, "fetch_failed", None, (True, "0.005")),
        (doc_no_usd_err, fetch_req, "fetch_failed", None, (True, None)),
        (timeout_err, req, "timeout_error", "Firecrawl request timed out", (None, None)),
        (_pe("http_error", 408), req, "http_error", None, (None, None)),
        (_pe("http_error", 502), req, "http_error", None, (None, None)),
        (_pe("http_error", 504), req, "http_error", None, (None, None)),
        (_pe("scrape_timeout", 408), fetch_req, "scrape_timeout", None, (None, None)),
        (_pe("scrape_timeout"), fetch_req, "scrape_timeout", None, (None, None)),
        (_pe("invalid_response", 422), req, "invalid_response", None, (None, None)),
        (_pe("bad_request", 422), req, "bad_request", None, (False, "0")),
        (
            ExecutionForwardError("gw", category="authority_unavailable", status_code=502),
            req,
            "authority_unavailable",
            None,
            (None, None),
        ),
        (
            ExecutionForwardError("gw", category="authority_unavailable", status_code=504),
            req,
            "authority_unavailable",
            None,
            (None, None),
        ),
        (
            _fwd(httpx.ConnectError("refused")),
            req,
            "authority_unavailable",
            None,
            (False, "0"),
        ),
        (
            _fwd(httpx.ConnectTimeout("connect timed out")),
            req,
            "authority_unavailable",
            None,
            (False, "0"),
        ),
        (
            _fwd(httpx.PoolTimeout("pool exhausted")),
            req,
            "authority_unavailable",
            None,
            (False, "0"),
        ),
        (
            _fwd(httpx.ReadTimeout("read timed out")),
            req,
            "authority_unavailable",
            None,
            (None, None),
        ),
        (
            _fwd(httpx.RemoteProtocolError("peer closed")),
            req,
            "authority_unavailable",
            None,
            (None, None),
        ),
        (
            _fwd(httpx.ReadError("reset")),
            req,
            "authority_unavailable",
            None,
            (None, None),
        ),
        (
            _fwd(httpx.WriteTimeout("write timed out")),
            req,
            "authority_unavailable",
            None,
            (None, None),
        ),
        (
            ExecutionAuthorityUnavailable("local authority down"),
            req,
            "authority_unavailable",
            None,
            (False, "0"),
        ),
        (
            ExecutionQueueExpired("expired during upstream"),
            req,
            "queue_expired",
            None,
            (None, None),
        ),
        (
            ExecutionQueueExpired("expired before dispatch"),
            req,
            "queue_expired",
            None,
            (False, "0"),
        ),
        (
            budget_err,
            req,
            "budget_exhausted",
            "Firecrawl budget exhausted; vendor call skipped",
            (False, "0"),
        ),
    ):
        _annotate_root_error(rt, err, request=r)
        cur = rt.annotations[-1]
        assert cur[ta.ERROR_TYPE] == exp_code
        if exp_msg is not None:
            assert cur[ta.ERROR_REASON] == exp_msg
        assert (cur.get(ta.BILLED), cur.get(ta.COST_USD)) == exp_bill
    assert rt.annotations[start_idx][ta.REQUEST_URL] == "https://example.com/probe-402"

    # ZDR enforcement on top-level and Firecrawl provider-level options (success, failure, events).
    zdr_reqs = (
        FetchRequest(url="https://example.com/probe-402", zero_data_retention=True),
        FetchRequest(
            url="https://example.com/probe-402",
            provider_options={"firecrawl": {"zero_data_retention": True}},
        ),
        SearchRequest(query="zdr q", provider_options={"firecrawl": {"enterprise": ["zdr"]}}),
        SearchRequest(
            query="zdr q",
            provider_options={"firecrawl": {"scrape_options": {"zero_data_retention": True}}},
        ),
    )
    _, s_resp = _search_pair()
    _, f_resp = _fetch_pair()
    full_policy = ProjectTracePolicy(detail=TraceDetailPolicy.FULL)
    with use_observability(NO_OP_OBSERVABILITY):
        bind_trace_capture(full_policy)
        for zreq in zdr_reqs:
            assert _request_is_zdr(zreq) is True
            _annotate_root_error(rt, quota_err, request=zreq)
            err_a = rt.annotations[-1]
            assert not ({ta.REQUEST_URL, ta.REQUEST_QUERY, ta.REQUEST_OPTIONS} & err_a.keys())
            resp_obj = f_resp if isinstance(zreq, FetchRequest) else s_resp
            _annotate_root(rt, zreq, resp_obj)
            ok_a = rt.annotations[-1]
            assert not (
                {ta.REQUEST_URL, ta.REQUEST_QUERY, ta.REQUEST_OPTIONS, ta.RESPONSE_OUTPUT_JSON}
                & ok_a.keys()
            )
            ev = _provider_request_event_for_span(zreq)
            assert "url" not in ev and "query" not in ev
            rev = _provider_response_event_for_span(resp_obj, zreq)
            assert not ({"url", "title", "results", "content_preview"} & rev.keys())

    # Fan-out & multi-leg failure billing aggregation.
    o_402 = _failed_fanout_outcome("a", quota_err, 5)
    o_429 = _failed_fanout_outcome("b", _pe("rate_limited", 429), 5)
    o_502 = _failed_fanout_outcome("c", _pe("http_error", 502), 5)
    o_chg = _failed_fanout_outcome("d", actual_only_err, 5)
    assert _aggregate_failure_billing(
        [(o_402.billed, o_402.cost_usd), (o_429.billed, o_429.cost_usd)]
    ) == (False, "0")
    assert _aggregate_failure_billing(
        [(o_502.billed, o_502.cost_usd), (o_402.billed, o_402.cost_usd)]
    ) == (None, None)
    assert _aggregate_failure_billing(
        [(o_chg.billed, o_chg.cost_usd), (o_402.billed, o_402.cost_usd)]
    ) == (True, "0.004")
    assert _aggregate_failure_billing(
        [(o_chg.billed, o_chg.cost_usd), (o_502.billed, o_502.cost_usd)]
    ) == (True, None)
    assert _failure_billing(_pe("rate_limited", 429)) == (False, "0")

    # Non-finite retry_after_seconds must not raise OverflowError/ValueError.
    for bad_retry in (float("inf"), float("nan")):
        bad_rate = _pe("rate_limited", 429, {"retry_after_seconds": bad_retry})
        assert error_reason_of(bad_rate) == "Firecrawl rate limit reached (HTTP 429)"
    sc_err = ProviderOperationError(
        ProviderError(provider="scrapecreators", code="rate_limited", status_code=429, message="x")
    )
    assert error_reason_of(sc_err) == "ScrapeCreators rate limit reached (HTTP 429)"
    assert error_reason_of(RuntimeError("secret raw msg")) is None
    store_err = LimitStoreUnavailable("sqlite busy")
    assert error_type_of(store_err) == "execution_unavailable"
    assert error_reason_of(store_err) == "Execution backend or store is temporarily unavailable"


def test_annotate_root_error_preserves_recorded_billing_under_noop_observability() -> None:
    req = SearchRequest(
        query="failover probe",
        routing=RoutingPreference(mode=RoutingMode.PREFER, providers=["firecrawl", "exa"]),
    )
    failover_err = ProviderOperationError(
        ProviderError(provider="exa", code="rate_limited", status_code=429, message="slow")
    )
    all_failed_err = ExecutionAllFailed("all providers failed")
    unbilled_err = ExecutionBindingMissing("no pool")

    _annotate_root_error(NO_OP_OBSERVABILITY, failover_err, request=req, billing=(True, "0.004"))
    _annotate_root_error(NO_OP_OBSERVABILITY, failover_err, request=req)
    assert resolve_failure_billed(failover_err) is True

    _annotate_root_error(NO_OP_OBSERVABILITY, all_failed_err, request=req, billing=(True, None))
    _annotate_root_error(NO_OP_OBSERVABILITY, all_failed_err, request=req)
    assert resolve_failure_billed(all_failed_err) is True

    _annotate_root_error(NO_OP_OBSERVABILITY, unbilled_err, request=req)
    assert resolve_failure_billed(unbilled_err) is False


def test_scrapecreators_trace_privacy_and_billing_attributes() -> None:
    from polyweb.infrastructure.observability import _payload_capture_allowed
    from polyweb.infrastructure.trace_payloads import scrubbed_json_dumps
    from polyweb.models.contracts import ProviderTraceItem, UnitKind, UsageEvent, UsageOperation
    from polyweb.models.provider_options import (
        FetchProviderOptions,
        ScrapeCreatorsFetchOptions,
        ScrapeCreatorsSearchOptions,
        SearchProviderOptions,
    )

    key_sentinel = "sc_live_secret_token_9911223344"
    assert key_sentinel not in scrubbed_json_dumps({"msg": f"failed auth with {key_sentinel}"})

    query_sentinel = "sc_query_sentinel_7788"
    cursor_sentinel = "cur_secret_cursor_5544"
    url_sentinel = "https://www.instagram.com/p/SC_URL_SENTINEL_3322/?x=1"
    body_sentinel = "SC_RESPONSE_BODY_SENTINEL_1100"
    diag_sentinel = "vendor_raw_diag_9900"

    sc_search_req = SearchRequest(
        project_id="00000000-0000-4000-8000-0000000000aa",
        query=query_sentinel,
        routing=RoutingPreference(mode=RoutingMode.REQUIRE, providers=["scrapecreators"]),
        providerOptions=SearchProviderOptions(
            scrapecreators=ScrapeCreatorsSearchOptions(
                platform="facebook", resource="ad_library", cursor=cursor_sentinel
            )
        ),
    )
    sc_search_resp = SearchResponse(
        query=query_sentinel,
        provider="scrapecreators",
        results=[
            SearchResult(
                title=body_sentinel,
                url=url_sentinel,
                snippet=body_sentinel,
            )
        ],
        total_results=1,
        usage=UsageEvent(
            provider="scrapecreators",
            operation=UsageOperation.SEARCH,
            units=Decimal("1"),
            unit_kind=UnitKind.CREDIT,
            cost_usd=Decimal("0.00188"),
            cost_source="estimated",
            observed_at=datetime(2026, 12, 22, 12, 0, tzinfo=UTC),
            metadata={"pending_settlement": True},
        ),
        waterfall=[
            ProviderTraceItem(
                provider="scrapecreators",
                latency_ms=120,
                status="failed",
                results_count=0,
                error=diag_sentinel,
            ),
            ProviderTraceItem(
                provider="scrapecreators",
                latency_ms=80,
                status="success",
                results_count=1,
                cost_credits=1.0,
            ),
        ],
    )
    rt = _RecordingRuntime()
    with use_observability(NO_OP_OBSERVABILITY):
        bind_trace_capture(ProjectTracePolicy(detail=TraceDetailPolicy.FULL))
        _annotate_root(rt, sc_search_req, sc_search_resp)
        assert _payload_capture_allowed()
        attrs = rt.annotations[-1]
        assert attrs[TraceAttribute.PENDING_METERING] is True
        assert attrs[TraceAttribute.RETRY_COUNT] == 1
        assert TraceAttribute.NATIVE_UNITS not in attrs
        assert attrs[TraceAttribute.REQUEST_QUERY] == query_sentinel
        assert body_sentinel in str(attrs[TraceAttribute.RESPONSE_OUTPUT_JSON])
        assert diag_sentinel not in json.dumps(attrs, default=str)

    # Metadata-only policy suppresses ScrapeCreators payloads under OtelObservability.
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    from polyweb.infrastructure.observability import OtelObservability, SpanKindName, TraceSpanName

    mem = InMemorySpanExporter()
    tp = TracerProvider()
    tp.add_span_processor(SimpleSpanProcessor(mem))
    otel_rt = OtelObservability(tp.get_tracer("test.sc.meta"), tp)
    try:
        with use_observability(otel_rt):
            bind_trace_capture(ProjectTracePolicy(detail=TraceDetailPolicy.METADATA))
            with otel_rt.span(TraceSpanName.PROVIDER, kind=SpanKindName.SERVER):
                _annotate_root(otel_rt, sc_search_req, sc_search_resp)
                assert not _payload_capture_allowed()
        meta_attrs = dict(mem.get_finished_spans()[-1].attributes or {})
        assert TraceAttribute.REQUEST_QUERY not in meta_attrs
        assert TraceAttribute.RESPONSE_OUTPUT_JSON not in meta_attrs
        for sentinel in (query_sentinel, cursor_sentinel, url_sentinel, body_sentinel):
            assert sentinel not in json.dumps(meta_attrs, default=str)
    finally:
        tp.shutdown()

    confirmed_resp = sc_search_resp.model_copy(
        update={
            "usage": sc_search_resp.usage.model_copy(update={"metadata": {}})
            if sc_search_resp.usage
            else None
        }
    )
    with use_observability(NO_OP_OBSERVABILITY):
        bind_trace_capture(ProjectTracePolicy(detail=TraceDetailPolicy.FULL))
        _annotate_root(rt, sc_search_req, confirmed_resp)
        confirmed_attrs = rt.annotations[-1]
        assert confirmed_attrs[TraceAttribute.NATIVE_UNITS] == "1"
        assert confirmed_attrs[TraceAttribute.UNIT_KIND] == "CREDIT"
        assert confirmed_attrs[TraceAttribute.COST_ESTIMATED] is True
        assert confirmed_attrs[TraceAttribute.RETRY_COUNT] == 1

    sc_fetch_req = FetchRequest(
        project_id="00000000-0000-4000-8000-0000000000aa",
        url=url_sentinel,
        routing=RoutingPreference(mode=RoutingMode.REQUIRE, providers=["scrapecreators"]),
        providerOptions=FetchProviderOptions(
            scrapecreators=ScrapeCreatorsFetchOptions(platform="instagram", resource="post")
        ),
    )
    sc_err = ProviderOperationError(
        ProviderError(
            provider="scrapecreators",
            code="http_error",
            status_code=502,
            message=f"{diag_sentinel} {key_sentinel}",
            details={"creditCount": 987654, "dispatch_phase": "post_send"},
        )
    )
    with use_observability(NO_OP_OBSERVABILITY):
        bind_trace_capture(ProjectTracePolicy(detail=TraceDetailPolicy.FULL))
        _annotate_root_error(rt, sc_err, request=sc_fetch_req)
        assert _payload_capture_allowed()
        err_attrs = rt.annotations[-1]
        assert err_attrs[TraceAttribute.PENDING_METERING] is True
        assert err_attrs[TraceAttribute.REQUEST_URL] == url_sentinel
        dumped_err = json.dumps(err_attrs, default=str)
        for sentinel in (diag_sentinel, key_sentinel, "987654"):
            assert sentinel not in dumped_err

    # Per-request zero_data_retention suppresses ScrapeCreators payloads even under FULL policy.
    zdr_req = sc_fetch_req.model_copy(update={"zero_data_retention": True})
    with use_observability(NO_OP_OBSERVABILITY):
        bind_trace_capture(ProjectTracePolicy(detail=TraceDetailPolicy.FULL))
        _annotate_root_error(rt, sc_err, request=zdr_req)
        assert not _payload_capture_allowed()
        zdr_attrs = rt.annotations[-1]
        assert TraceAttribute.REQUEST_URL not in zdr_attrs
        assert url_sentinel not in json.dumps(zdr_attrs, default=str)
