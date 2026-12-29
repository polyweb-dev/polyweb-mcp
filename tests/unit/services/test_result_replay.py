"""Unit tests for ResultReplayStore, summaries, ZDR suppression, and forwarder replay."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import httpx
import pytest
from pydantic import SecretStr

from polyweb.models.cache import CacheHitTier, ResponseCacheInfo
from polyweb.models.contracts import (
    FetchedDocument,
    FetchRequest,
    FetchResponse,
    SearchRequest,
    SearchResponse,
    SearchResult,
    UsageEvent,
    UsageOperation,
)
from polyweb.models.projects import ProjectTracePolicy, TraceDetailPolicy
from polyweb.models.provider_options import (
    ExaContentsOptions,
    ExaFetchOptions,
    ExaSearchOptions,
    FetchProviderOptions,
    FirecrawlFetchOptions,
    FirecrawlScrapeOptions,
    FirecrawlSearchOptions,
    SearchProviderOptions,
)
from polyweb.models.result_replay import (
    FetchResultSummary,
    SearchResultSummary,
    is_valid_request_id,
)
from polyweb.services.execution_forward import ExecutionForwarder, ExecutionForwardError
from polyweb.services.result_replay import (
    ResultReplayStore,
    build_result_summary,
    should_suppress_replay,
)

_T0 = datetime(2026, 12, 14, 10, 0, 0, tzinfo=UTC)


def _search_resp(
    query: str = "polyweb", *, count: int = 2, snippet: str = "alpha snippet", cached: bool = False
) -> SearchResponse:
    results = [
        SearchResult(
            title=f"Title {i}",
            url=f"https://example.com/{i}",
            snippet=f"{snippet} {i}",
        )
        for i in range(count)
    ]
    return SearchResponse(
        query=query,
        provider="exa",
        results=results,
        usage=UsageEvent(
            provider="exa",
            operation=UsageOperation.SEARCH,
            units=Decimal("1"),
            cost_usd=Decimal("0") if cached else Decimal("0.005"),
            observed_at=_T0,
            request_id="4bf92f3577b34da6a3ce929d0e0e4736",
            latency_ms=123,
        ),
        cache=ResponseCacheInfo(cached=True, tier=CacheHitTier.EXACT) if cached else None,
    )


def _fetch_resp(content: str = "hello world", *, status_code: int | None = 200) -> FetchResponse:
    return FetchResponse(
        provider="firecrawl",
        document=FetchedDocument(
            url="https://example.com/doc",
            title="Doc Title",
            content=content,
            fetched_at=_T0,
            metadata={"status_code": status_code} if status_code is not None else {},
        ),
        usage=UsageEvent(
            provider="firecrawl",
            operation=UsageOperation.FETCH,
            units=Decimal("1"),
            cost_usd=Decimal("0.01"),
            observed_at=_T0,
            request_id="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            latency_ms=250,
        ),
    )


def test_store_idempotent_reads_ttl_expiry_and_immutability() -> None:
    now = [_T0]
    store = ResultReplayStore(ttl_seconds=60, clock=lambda: now[0])
    pid_a, pid_b = uuid4(), uuid4()
    rid = "4bf92f3577b34da6a3ce929d0e0e4736"
    original = _search_resp(count=2)

    assert store.record(project_id=pid_a, request_id=rid, response=original) is True
    # Mutating caller's input after record does not affect stored bytes.
    original.results.clear()

    # Cross-project miss is non-revealing None; same-project summary and full reads are idempotent.
    assert store.get(pid_b, rid) is None
    assert store.get(pid_a, rid, allowed_operations={"fetch"}) is None

    summary = store.get(pid_a, rid, view="summary")
    assert summary is not None and summary.result is None and summary.operation == "search"
    assert summary.stored_at == _T0 and summary.expires_at == _T0 + timedelta(seconds=60)
    assert isinstance(summary.summary, SearchResultSummary) and summary.summary.result_count == 2

    first_full = store.get(pid_a, rid, view="full")
    assert first_full is not None and isinstance(first_full.result, SearchResponse)
    assert len(first_full.result.results) == 2
    # Mutating returned result copy does not corrupt subsequent reads.
    first_full.result.results.clear()
    second_full = store.get(pid_a, rid, view="full")
    assert second_full is not None and isinstance(second_full.result, SearchResponse)
    assert len(second_full.result.results) == 2

    # Still valid at t + 59s; expired and purged at t + 60s.
    now[0] = _T0 + timedelta(seconds=59)
    assert store.get(pid_a, rid, view="summary") is not None
    now[0] = _T0 + timedelta(seconds=60)
    assert store.get(pid_a, rid, view="summary") is None
    assert (store.entry_count, store.total_bytes) == (0, 0)


def test_store_lru_and_byte_bounds() -> None:
    now = [_T0]
    pid = uuid4()
    r1, r2, r3 = _search_resp("q1"), _search_resp("q2"), _search_resp("q3")

    # max_entries LRU: touch id1 so id2 is evicted when id3 arrives.
    lru = ResultReplayStore(ttl_seconds=60, max_entries=2, clock=lambda: now[0])
    assert lru.record(project_id=pid, request_id="id1", response=r1)
    assert lru.record(project_id=pid, request_id="id2", response=r2)
    assert lru.get(pid, "id1", view="summary") is not None
    assert lru.record(project_id=pid, request_id="id3", response=r3)
    assert lru.get(pid, "id1", view="summary") is not None
    assert lru.get(pid, "id2", view="summary") is None
    assert lru.get(pid, "id3", view="summary") is not None

    # max_entry_bytes rejects oversized entry without evicting existing entries.
    small_size = len(r1.model_dump_json().encode("utf-8"))
    big = _fetch_resp("x" * (small_size + 500))
    bounded = ResultReplayStore(
        ttl_seconds=60,
        max_entries=10,
        max_entry_bytes=small_size + 20,
        max_total_bytes=small_size * 2 + 40,
    )
    assert bounded.record(project_id=pid, request_id="ok1", response=r1) is True
    assert bounded.record(project_id=pid, request_id="too_big", response=big) is False
    assert bounded.get(pid, "ok1", view="summary") is not None
    # max_total_bytes evicts oldest to make room for new fit entry.
    assert bounded.record(project_id=pid, request_id="ok2", response=r2) is True
    assert bounded.record(project_id=pid, request_id="ok3", response=r3) is True
    assert bounded.get(pid, "ok1", view="summary") is None
    assert bounded.total_bytes <= small_size * 2 + 40

    # ttl_seconds=0 disables recording; invalid request_id is rejected.
    disabled = ResultReplayStore(ttl_seconds=0)
    assert disabled.record(project_id=pid, request_id="id1", response=r1) is False
    assert not is_valid_request_id("../secret") and not is_valid_request_id("a b")


def test_compact_summaries_and_zdr_suppression() -> None:
    s_resp = _search_resp(count=8, snippet="word " * 80, cached=True)
    s_sum = build_result_summary(s_resp, 1024)
    assert isinstance(s_sum, SearchResultSummary)
    assert (s_sum.provider, s_sum.result_count, len(s_sum.items), s_sum.cached) == (
        "exa",
        8,
        5,
        True,
    )
    assert s_sum.cost_usd == Decimal("0") and s_sum.latency_ms == 123 and s_sum.total_bytes == 1024
    assert (
        s_sum.items[0].snippet_preview.endswith("…") and len(s_sum.items[0].snippet_preview) <= 200
    )

    f_resp = _fetch_resp(content="body " * 200, status_code=200)
    f_sum = build_result_summary(f_resp, 2048)
    assert isinstance(f_sum, FetchResultSummary)
    assert (f_sum.provider, f_sum.title, f_sum.status_code, f_sum.content_chars) == (
        "firecrawl",
        "Doc Title",
        200,
        len(f_resp.document.content),
    )
    assert f_sum.cost_usd == Decimal("0.01") and f_sum.latency_ms == 250 and f_sum.cached is False
    assert f_sum.content_preview.endswith("…") and len(f_sum.content_preview) <= 400

    # Large / whitespace-heavy preview edge cases (prefix-sliced without full-document split).
    ws_only = build_result_summary(_fetch_resp(content="  \n\t  "), 64)
    assert isinstance(ws_only, FetchResultSummary) and ws_only.content_preview == ""
    padded = build_result_summary(
        _fetch_resp(content=" " * 2000 + "hello   world" + " " * 2000), 64
    )
    assert isinstance(padded, FetchResultSummary) and padded.content_preview == "hello world"
    exact = build_result_summary(_fetch_resp(content="a" * 400), 400)
    assert isinstance(exact, FetchResultSummary) and exact.content_preview == "a" * 400
    sparse = build_result_summary(_fetch_resp(content="head" + " " * 2000 + "tail"), 2048)
    assert isinstance(sparse, FetchResultSummary) and sparse.content_preview == "head…"
    huge = build_result_summary(_fetch_resp(content="word   " * 200_000), 1_400_000)
    assert isinstance(huge, FetchResultSummary)
    assert huge.content_preview.endswith("…") and len(huge.content_preview) == 400

    # ZDR / HIPAA / metadata-only policy suppression matrix.
    full_pol = ProjectTracePolicy(detail=TraceDetailPolicy.FULL)
    meta_pol = ProjectTracePolicy(detail=TraceDetailPolicy.METADATA)
    assert should_suppress_replay(SearchRequest(query="ok"), policy=full_pol) is False
    assert should_suppress_replay(SearchRequest(query="ok"), policy=meta_pol) is True
    assert should_suppress_replay(SearchRequest(query="ok"), capture=False) is True
    assert should_suppress_replay(FetchRequest(url="https://example.com", zero_data_retention=True))
    assert should_suppress_replay(
        FetchRequest(
            url="https://example.com",
            provider_options=FetchProviderOptions(
                firecrawl=FirecrawlFetchOptions(zero_data_retention=True)
            ),
        )
    )
    assert should_suppress_replay(
        SearchRequest(
            query="q",
            provider_options=SearchProviderOptions(
                firecrawl=FirecrawlSearchOptions(enterprise=("zdr",))
            ),
        )
    )
    assert should_suppress_replay(
        SearchRequest(
            query="q",
            provider_options=SearchProviderOptions(
                firecrawl=FirecrawlSearchOptions(
                    scrape_options=FirecrawlScrapeOptions(zero_data_retention=True)
                )
            ),
        )
    )
    assert should_suppress_replay(
        SearchRequest(
            query="q",
            provider_options=SearchProviderOptions(
                exa=ExaSearchOptions(contents=ExaContentsOptions(compliance="hipaa"))
            ),
        )
    )
    assert should_suppress_replay(
        FetchRequest(
            url="https://example.com",
            provider_options=FetchProviderOptions(exa=ExaFetchOptions(compliance="hipaa")),
        )
    )


@pytest.mark.asyncio
async def test_execution_forwarder_get_result_paths() -> None:
    store = ResultReplayStore(clock=lambda: _T0)
    pid = uuid4()
    rid = "4bf92f3577b34da6a3ce929d0e0e4736"
    store.record(project_id=pid, request_id=rid, response=_search_resp())
    payload = store.get(pid, rid, view="summary")
    assert payload is not None
    seen: list[tuple[str, str, str | None]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append((req.method, str(req.url), req.headers.get("authorization")))
        if req.url.path == f"/results/{rid}":
            return httpx.Response(200, json=payload.model_dump(mode="json"))
        if req.url.path == "/results/missing":
            return httpx.Response(404, json={"detail": "result not found"})
        if req.url.path == "/results/unauth":
            return httpx.Response(401, json={"detail": "not authenticated"})
        return httpx.Response(503, json={"detail": "unavailable"})

    async with httpx.AsyncClient(
        base_url="http://authority.local", transport=httpx.MockTransport(handler)
    ) as client:
        fwd = ExecutionForwarder("http://authority.local", client=client)
        got = await fwd.get_result(rid, view="summary", credential=SecretStr("fs_live_test"))
        assert got.request_id == rid and got.result is None
        assert seen[0] == (
            "GET",
            f"http://authority.local/results/{rid}?view=summary",
            "Bearer fs_live_test",
        )

        with pytest.raises(ExecutionForwardError) as bad:
            await fwd.get_result("../budget", credential=SecretStr("fs_live_test"))
        assert bad.value.category == "request_rejected" and bad.value.billed is False
        assert len(seen) == 1  # Rejected before any HTTP request was sent.

        with pytest.raises(ExecutionForwardError) as nf:
            await fwd.get_result("missing", credential=SecretStr("fs_live_test"))
        assert (nf.value.category, nf.value.retryable, nf.value.billed) == (
            "not_found",
            False,
            False,
        )

        with pytest.raises(ExecutionForwardError) as unauth:
            await fwd.get_result("unauth", credential=SecretStr("fs_live_test"))
        assert (unauth.value.category, unauth.value.billed) == ("authentication_required", False)

        with pytest.raises(ExecutionForwardError) as srv:
            await fwd.get_result("err503", credential=SecretStr("fs_live_test"))
        assert (srv.value.category, srv.value.retryable, srv.value.billed) == (
            "authority_unavailable",
            True,
            False,
        )


def test_build_result_summary_reconciles_waterfall_partial_unpriced_and_billed_failures() -> None:
    from polyweb.models.contracts import ProviderTraceItem

    u5 = UsageEvent(
        provider="brave",
        operation=UsageOperation.SEARCH,
        units=Decimal("1"),
        cost_usd=Decimal("0.005"),
        observed_at=_T0,
    )
    cases = [
        (
            [
                ProviderTraceItem(provider="brave", cost_usd=Decimal("0.005")),
                ProviderTraceItem(provider="tavily"),
            ],
            u5,
            Decimal("0.005"),
        ),
        (
            [
                ProviderTraceItem(provider="keenable", cost_usd=Decimal("0")),
                ProviderTraceItem(provider="tavily"),
            ],
            None,
            None,
        ),
        (
            [
                ProviderTraceItem(
                    provider="exa", status="failed", billed=True, cost_usd=Decimal("0.004")
                ),
                ProviderTraceItem(provider="brave", cost_usd=Decimal("0.005")),
            ],
            u5,
            Decimal("0.009"),
        ),
        (
            [
                ProviderTraceItem(
                    provider="a", status="failed", billed=False, cost_usd=Decimal("0")
                ),
                ProviderTraceItem(provider="b", cost_usd=Decimal("0.005")),
            ],
            u5,
            Decimal("0.005"),
        ),
        ([ProviderTraceItem(provider="a", usage=u5), ProviderTraceItem(provider="b")], u5, None),
        ([ProviderTraceItem(provider="exa")], u5, Decimal("0.005")),
    ]
    for wf, usage, expected in cases:
        resp = SearchResponse(
            query="q", provider="aggregated", results=[], waterfall=wf, usage=usage
        )
        assert build_result_summary(resp, 10).cost_usd == expected
