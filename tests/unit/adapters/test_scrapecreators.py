"""Focused unit tests for ScrapeCreatorsAdapter and its HTTP boundary parser.

Covers registration, capabilities, absent credentials, fixed HTTPS host
enforcement, header hygiene, redirect refusal, single-pass boundary parsing
(including ``text/plain`` JSON on ``/v1/account/credit-balance``, Snapchat 404
with ``success: true``, and X 200 with ``userId: null``), separated billing and
quota observations, redacted typed errors with scope and ``retry_after_seconds``,
single-attempt non-looping dispatch, quota hooks, and content-capture suppression.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx
import pytest
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from pydantic import AnyHttpUrl, SecretStr

from polyweb.adapters._scrapecreators_boundary import (
    assert_fixed_scrapecreators_url,
    parse_retry_after_seconds,
    parse_scrapecreators_credit_balance,
    parse_scrapecreators_response,
)
from polyweb.adapters._scrapecreators_support import SCRAPECREATORS_API_KEY_HEADER
from polyweb.adapters.registry import adapter_factory
from polyweb.adapters.scrapecreators import ScrapeCreatorsAdapter
from polyweb.configuration.provider_config import (
    PROVIDER_SUPPORT_MASKS,
    default_enable_mask,
    get_provider_configs,
)
from polyweb.infrastructure.observability import (
    OtelObservability,
    SpanKindName,
    _AttributionSpanProcessor,
    bind_execution_attribution,
    bind_trace_capture,
    use_observability,
)
from polyweb.infrastructure.resilience import ProviderOperationError
from polyweb.infrastructure.secrets import PROVIDER_ENV_VARS, ProviderName
from polyweb.models.contracts import (
    FetchRequest,
    ProviderCapabilities,
    QuotaSource,
    RoutingMode,
    RoutingPreference,
    SearchRequest,
    UnitKind,
    UsageOperation,
)
from polyweb.models.observability import (
    ActorType,
    ExecutionAttribution,
    TraceAttribute,
    TraceRootSpan,
    TraceSpanName,
)
from polyweb.models.projects import ProjectTracePolicy, TraceDetailPolicy
from polyweb.models.provider_limits import AuthMode, UsageSyncRequest
from polyweb.models.provider_options import FetchProviderOptions, SearchProviderOptions
from polyweb.models.scrapecreators.options import (
    ScrapeCreatorsFetchOptions,
    ScrapeCreatorsSearchOptions,
)
from polyweb.persistence.otel_exporter import SQLiteSpanExporter
from polyweb.persistence.storage import SQLiteRepository
from polyweb.services.result_replay import ResultReplayStore, should_suppress_replay
from tests.fixtures.execution import seed_execution_project

_PID = UUID("00000000-0000-4000-8000-0000000000aa")
_ACTOR = UUID("00000000-0000-4000-8000-0000000000bb")
_FIXED_NOW = datetime(2026, 12, 22, 12, 0, 0, tzinfo=UTC)
_SECRET = "sc_test_sentinel_key_0123456789abcdef"
_SECRET_KEY = SecretStr(_SECRET)


def _make_adapter(
    handler: Any,
    *,
    api_key: SecretStr | None = _SECRET_KEY,
    client_headers: dict[str, str] | None = None,
) -> tuple[ScrapeCreatorsAdapter, httpx.AsyncClient]:
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        headers=client_headers or {"User-Agent": "POLYWEB-TEST/1.0"},
    )
    return ScrapeCreatorsAdapter(client, api_key=api_key, clock=lambda: _FIXED_NOW), client


# ------------------------------------------------ registration & credentials


def test_registration_defaults_and_absent_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    assert ProviderName.SCRAPECREATORS.value == "scrapecreators"
    assert adapter_factory("scrapecreators") is ScrapeCreatorsAdapter
    assert PROVIDER_ENV_VARS[ProviderName.SCRAPECREATORS] == "POLYWEB_SCRAPECREATORS_API_KEY"
    assert PROVIDER_SUPPORT_MASKS[ProviderName.SCRAPECREATORS] == 7
    assert default_enable_mask(ProviderName.SCRAPECREATORS) == 7

    get_provider_configs.cache_clear()
    cfg = get_provider_configs()[ProviderName.SCRAPECREATORS]
    assert cfg.enabled is True
    assert cfg.enable_mask == 7
    assert cfg.support_mask == 7
    assert cfg.allows(UsageOperation.SEARCH) is True
    assert cfg.allows(UsageOperation.FETCH) is True

    monkeypatch.setenv("POLYWEB_SCRAPECREATORS_API_KEY", _SECRET)
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200)))
    for bad_key in (None, SecretStr(""), SecretStr("   ")):
        with pytest.raises(ProviderOperationError) as exc_info:
            ScrapeCreatorsAdapter(client, api_key=bad_key)
        err = exc_info.value.error
        assert err.provider == "scrapecreators"
        assert err.code == "configuration_error"
        assert err.retryable is False
        assert err.details == {"scope": "credential"}
        assert _SECRET not in repr(err)


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://api.scrapecreators.com/v1/google/search",
        "https://evil.example.com/v1/google/search",
        "https://api.scrapecreators.com:8443/v1/google/search",
        "https://user:pass@api.scrapecreators.com/v1/google/search",
        "https://api.scrapecreators.com/v1/../secret",
        "https://api.scrapecreators.com.attacker.invalid/v1/google/search",
        "not-a-url",
    ],
)
def test_fixed_host_guard_rejects_unsafe_targets(bad_url: str) -> None:
    with pytest.raises(ProviderOperationError) as exc_info:
        assert_fixed_scrapecreators_url(bad_url)
    assert exc_info.value.error.code == "configuration_error"
    assert exc_info.value.error.details == {"scope": "upstream"}
    assert bad_url not in exc_info.value.error.message


def test_fixed_host_guard_accepts_vendor_https() -> None:
    assert_fixed_scrapecreators_url("https://api.scrapecreators.com/v1/google/search")
    assert_fixed_scrapecreators_url("https://api.scrapecreators.com:443/v1/twitter/profile")


# ----------------------------------------- wire headers, search, fetch, POST


async def test_search_google_and_social_wire_headers_and_billing_separation() -> None:
    seen: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        if req.url.path == "/v1/google/search":
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "credits_charged": 1,
                    "credits_remaining": 24999,
                    "next_page": 3,
                    "results": [
                        {
                            "title": "Polyweb Docs",
                            "url": "https://example.com/docs",
                            "description": "Fast routing",
                        }
                    ],
                },
            )
        return httpx.Response(
            200,
            json={
                "success": True,
                "credits_charged": 1,
                "credits_remaining": 24998,
                "cursor": "20",
                "jobs": [
                    {
                        "id": "job-1",
                        "title": "Staff Engineer",
                        "url": "https://www.linkedin.com/jobs/view/101",
                        "company": {"name": "Acme"},
                        "location": "Remote",
                        "date_posted": "2026-12-20",
                    }
                ],
            },
        )

    adapter, client = _make_adapter(
        handler,
        client_headers={
            "User-Agent": "POLYWEB-TEST/1.0",
            "Authorization": "Bearer leak-me-never",
            "Cookie": "session=secret-cookie",
        },
    )
    try:
        assert adapter.name == "scrapecreators"
        assert adapter.capabilities == ProviderCapabilities(
            search=True, fetch=True, cost_estimate=True, quota=False
        )

        # Default Google SERP search
        google_resp = await adapter.search(
            SearchRequest(project_id=_PID, query="developer tools", country_code="US", limit=5)
        )
        assert google_resp.provider == "scrapecreators"
        assert len(google_resp.results) == 1
        assert google_resp.usage is not None
        assert google_resp.usage.units == Decimal("1")
        assert google_resp.usage.unit_kind is UnitKind.CREDIT
        assert google_resp.provider_metadata is not None
        assert google_resp.provider_metadata["next_cursor"] == "3"
        assert "credits_charged" not in google_resp.provider_metadata
        assert "credits_remaining" not in google_resp.provider_metadata
        assert adapter.last_billing_observation is not None
        assert adapter.last_billing_observation.credits_charged == 1
        assert adapter.last_quota_observation is not None
        assert adapter.last_quota_observation.credits_remaining == 24999

        # Strict header hygiene on the wire
        first = seen[0]
        assert first.method == "GET"
        assert first.url.scheme == "https"
        assert first.url.host == "api.scrapecreators.com"
        assert first.url.path == "/v1/google/search"
        assert first.headers[SCRAPECREATORS_API_KEY_HEADER] == _SECRET
        assert first.headers["accept"] == "application/json"
        assert first.headers["user-agent"] == "POLYWEB-TEST/1.0"
        assert "authorization" not in first.headers
        assert "cookie" not in first.headers
        assert "content-type" not in first.headers
        assert first.extensions["timeout"]["read"] == 35.0

        # Social search (LinkedIn jobs)
        li_resp = await adapter.search(
            SearchRequest(
                project_id=_PID,
                query="infrastructure",
                limit=5,
                provider_options=SearchProviderOptions(
                    scrapecreators=ScrapeCreatorsSearchOptions(
                        platform="linkedin", resource="jobs", cursor="10"
                    )
                ),
            )
        )
        assert li_resp.results[0].title == "Staff Engineer"
        assert li_resp.provider_metadata is not None
        assert li_resp.provider_metadata["next_cursor"] == "20"
        assert seen[1].url.path == "/v1/linkedin/search/jobs"
        assert adapter.quota_after_success(li_resp) is not None
        assert adapter.quota_after_success(li_resp).remaining == Decimal("24998")  # type: ignore[union-attr]
        assert (await adapter.quota()).remaining == Decimal("24998")  # type: ignore[union-attr]
        assert len(seen) == 2  # quota() performed zero vendor I/O
    finally:
        await client.aclose()


async def test_fetch_post_overflow_cache_hit_and_missing_credits_gap() -> None:
    seen: list[httpx.Request] = []
    long_cursor = "c" * 8_500

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        if req.method == "POST" and req.url.path == "/v1/reddit/post/comments":
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "credits_charged": 1,
                    "credits_remaining": 900,
                    "post": {
                        "id": "abc",
                        "title": "Long Thread",
                        "selftext": "Discussion",
                        "permalink": "/r/python/comments/abc/long_thread/",
                    },
                    "comments": [{"id": "c1", "author": "dev", "body": "Great point", "score": 5}],
                    "more": {"has_more": False, "cursor": None},
                },
            )
        if req.url.path == "/v1/twitter/profile":
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "cached": True,
                    "cached_at": "2026-12-22T10:00:00.000Z",
                    "credits_charged": 0,
                    "credits_remaining": 900,
                    "legacy": {
                        "name": "Example Corp",
                        "screen_name": "example",
                        "description": "Cached profile",
                    },
                },
            )
        return httpx.Response(404, json={"error": "not_found"})

    adapter, client = _make_adapter(handler)
    try:
        # >8 KiB cursor switches Reddit comments to POST with JSON body
        reddit_resp = await adapter.fetch(
            FetchRequest(
                project_id=_PID,
                url=AnyHttpUrl("https://www.reddit.com/r/python/comments/abc/long_thread/"),
                provider_options=FetchProviderOptions(
                    scrapecreators=ScrapeCreatorsFetchOptions(
                        resource="comments", cursor=long_cursor
                    )
                ),
            )
        )
        assert seen[0].method == "POST"
        assert seen[0].headers["content-type"] == "application/json"
        assert json.loads(seen[0].content)["cursor"] == long_cursor
        assert reddit_resp.usage is not None and reddit_resp.usage.units == Decimal("1")
        assert reddit_resp.usage_gap is None

        # Upstream cache hit settles 0 credits
        cached_resp = await adapter.fetch(
            FetchRequest(project_id=_PID, url=AnyHttpUrl("https://x.com/example"))
        )
        assert cached_resp.usage is not None
        assert cached_resp.usage.units == Decimal("0")
        assert cached_resp.usage.metadata == {"upstream_cached": True}
        assert adapter.last_billing_observation is not None
        assert adapter.last_billing_observation.upstream_cached is True
        assert adapter.last_billing_observation.cached_at == "2026-12-22T10:00:00.000Z"
    finally:
        await client.aclose()


async def test_malformed_or_missing_credits_charged_emits_usage_gap() -> None:
    payloads = iter(
        [
            {"success": True, "results": [{"title": "A", "url": "https://example.com/a"}]},
            {
                "success": True,
                "credits_charged": True,
                "results": [{"title": "B", "url": "https://example.com/b"}],
            },
            {
                "success": True,
                "credits_charged": -1,
                "results": [{"title": "C", "url": "https://example.com/c"}],
            },
        ]
    )
    adapter, client = _make_adapter(lambda _: httpx.Response(200, json=next(payloads)))
    try:
        req = SearchRequest(project_id=_PID, query="gap check", limit=2)
        for expected_reason in (
            "missing-credits-charged",
            "malformed-credits-charged",
            "malformed-credits-charged",
        ):
            resp = await adapter.search(req)
            assert resp.usage is None
            assert resp.usage_gap is not None
            assert resp.usage_gap["reason"] == expected_reason
            assert resp.usage_gap["units"] == 1
            assert resp.usage_gap["currency"] == "CREDIT"
    finally:
        await client.aclose()


# ----------------------------------------- estimate_cost & usage_snapshot


async def test_estimate_cost_matches_pure_reservation_and_usage_snapshot_reads_credit_balance() -> (
    None
):
    from polyweb.adapters.scrapecreators import scrapecreators_request_credits
    from polyweb.models.provider_limits import Confidence, FundingMode, ResetRule
    from polyweb.models.scrapecreators.inventory import ALL_ROUTES

    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path == "/v1/account/credit-balance":
            return httpx.Response(
                200,
                content=(
                    b'{"success":true,"creditCount":25000,'
                    b'"message":"You have 25000 credits remaining."}'
                ),
                headers={"Content-Type": "text/plain; charset=utf-8"},
            )
        return httpx.Response(404, json={"success": False, "error": "not_found"})

    adapter, client = _make_adapter(handler)
    try:
        search_std = SearchRequest(project_id=_PID, query="q")
        s_est = await adapter.estimate_cost(search_std)
        assert (s_est.units, s_est.currency, s_est.operation) == (
            Decimal("1"),
            "CREDIT",
            UsageOperation.SEARCH,
        )
        assert scrapecreators_request_credits(search_std) == s_est.units

        ads_req = SearchRequest(
            project_id=_PID,
            query="acme",
            provider_options=SearchProviderOptions(
                scrapecreators=ScrapeCreatorsSearchOptions(
                    platform="google",
                    resource="company_ads",
                    domain="acme.com",
                    get_ad_details=True,
                )
            ),
        )
        ads_est = await adapter.estimate_cost(ads_req)
        assert ads_est.units == Decimal("25")
        assert scrapecreators_request_credits(ads_req) == Decimal("25")

        ig_req = FetchRequest(
            project_id=_PID,
            url=AnyHttpUrl("https://www.instagram.com/p/ABC123/"),
            provider_options=FetchProviderOptions(
                scrapecreators=ScrapeCreatorsFetchOptions(resource="comments", include_replies=True)
            ),
        )
        ig_est = await adapter.estimate_cost(ig_req)
        assert (ig_est.units, ig_est.operation) == (Decimal("15"), UsageOperation.FETCH)
        assert scrapecreators_request_credits(ig_req) == Decimal("15")

        aud_req = FetchRequest(
            project_id=_PID,
            url=AnyHttpUrl("https://www.tiktok.com/@creator"),
            provider_options=FetchProviderOptions(
                scrapecreators=ScrapeCreatorsFetchOptions(resource="audience")
            ),
        )
        aud_est = await adapter.estimate_cost(aud_req)
        assert aud_est.units == Decimal("26")
        assert scrapecreators_request_credits(aud_req) == Decimal("26")

        # Cache-only quota() makes zero network calls before sync
        assert await adapter.quota() is None
        assert seen == []

        # Authoritative usage_snapshot calls free GET /v1/account/credit-balance once
        snap = await adapter.usage_snapshot(
            UsageSyncRequest(
                provider="scrapecreators",
                auth_mode=AuthMode.KEYED,
                observed_at=_FIXED_NOW,
                credential_generation=3,
            )
        )
        assert len(seen) == 1
        assert seen[0].method == "GET"
        assert str(seen[0].url) == "https://api.scrapecreators.com/v1/account/credit-balance"
        assert seen[0].headers["x-api-key"] == _SECRET
        assert snap.pool_id == "scrapecreators:keyed:credit"
        assert snap.provider == "scrapecreators"
        assert snap.native_unit is UnitKind.CREDIT
        assert snap.source == "vendor_api"
        assert snap.confidence is Confidence.AUTHORITATIVE
        assert snap.remaining == Decimal("25000")
        assert snap.allowance is None and snap.reset_at is None
        assert snap.credential_generation == 3
        assert len(snap.tiers) == 1
        assert snap.tiers[0].funding_mode is FundingMode.PREPAID
        assert snap.tiers[0].reset_rule is ResetRule.NEVER
        assert adapter.sync_generation == 1

        cached = await adapter.quota()
        assert cached is not None
        assert cached.source is QuotaSource.AUTHORITATIVE
        assert cached.remaining == Decimal("25000")
        assert len(seen) == 1

        # Other 3 account operations remain internal and dormant
        dormant = [
            r for r in ALL_ROUTES if r.family == "account" and r.resource != "credit_balance"
        ]
        assert {r.path for r in dormant} == {
            "/v1/account/get-api-usage",
            "/v1/account/get-daily-usage-count",
            "/v1/account/get-most-used-routes",
        }
        assert all(r.exposure == "internal" and r.primitive == "internal" for r in dormant)
    finally:
        await client.aclose()


async def test_usage_snapshot_zero_vs_malformed_and_concurrent_generation_sequencing() -> None:
    import asyncio

    gate_req1 = asyncio.Event()
    gate_req2_done = asyncio.Event()
    gate_pre_sync = asyncio.Event()
    gate_sync_done = asyncio.Event()
    requests_seen: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests_seen.append(request.url.path)
        if request.url.path == "/v1/account/credit-balance":
            if len([p for p in requests_seen if p == "/v1/account/credit-balance"]) == 1:
                return httpx.Response(
                    200,
                    content=b'{"success":true,"creditCount":0}',
                    headers={"Content-Type": "text/plain; charset=utf-8"},
                )
            return httpx.Response(
                200,
                content=b'{"success":true,"creditCount":500}',
                headers={"Content-Type": "text/plain; charset=utf-8"},
            )
        q = request.url.params.get("query", "")
        if q == "slow-first":
            gate_req1.set()
            await gate_req2_done.wait()
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "credits_charged": 1,
                    "credits_remaining": 99,
                    "results": [{"title": "R1", "url": "https://example.com/1"}],
                },
            )
        if q == "fast-second":
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "credits_charged": 1,
                    "credits_remaining": 98,
                    "results": [{"title": "R2", "url": "https://example.com/2"}],
                },
            )
        if q == "pre-replenish":
            gate_pre_sync.set()
            await gate_sync_done.wait()
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "credits_charged": 1,
                    "credits_remaining": 0,
                    "results": [{"title": "Old", "url": "https://example.com/old"}],
                },
            )
        return httpx.Response(
            200,
            json={
                "success": True,
                "credits_charged": 1,
                "credits_remaining": 499,
                "results": [{"title": "Fresh", "url": "https://example.com/fresh"}],
            },
        )

    transport = httpx.MockTransport(handler)
    client = httpx.AsyncClient(transport=transport)
    adapter = ScrapeCreatorsAdapter(client, api_key=SecretStr(_SECRET), clock=lambda: _FIXED_NOW)
    try:
        # 1. Out-of-order concurrent responses: req1 (99) arrives AFTER req2 (98) -> 99 discarded!
        task1 = asyncio.create_task(
            adapter.search(SearchRequest(project_id=_PID, query="slow-first"))
        )
        await gate_req1.wait()
        resp2 = await adapter.search(SearchRequest(project_id=_PID, query="fast-second"))
        assert resp2.quota_snapshot is not None
        assert resp2.quota_snapshot.remaining == Decimal("98")
        gate_req2_done.set()
        resp1 = await task1
        assert resp1.quota_snapshot is None
        assert adapter.quota_after_success(resp1) is None
        assert (await adapter.quota()).remaining == Decimal("98")  # type: ignore[union-attr]

        # 2. Zero creditCount is explicit zero (distinct from unknown)
        zero_snap = await adapter.usage_snapshot(
            UsageSyncRequest(
                provider="scrapecreators", auth_mode=AuthMode.KEYED, observed_at=_FIXED_NOW
            )
        )
        assert zero_snap.remaining == Decimal("0")
        assert (await adapter.quota()).remaining == Decimal("0")  # type: ignore[union-attr]

        # 3. Pre-replenishment in-flight response (0) arrives AFTER authoritative refresh (500)
        pre_task = asyncio.create_task(
            adapter.search(SearchRequest(project_id=_PID, query="pre-replenish"))
        )
        await gate_pre_sync.wait()
        replenish_snap = await adapter.usage_snapshot(
            UsageSyncRequest(
                provider="scrapecreators", auth_mode=AuthMode.KEYED, observed_at=_FIXED_NOW
            )
        )
        assert replenish_snap.remaining == Decimal("500")
        gate_sync_done.set()
        stale_resp = await pre_task
        assert stale_resp.quota_snapshot is None
        assert (await adapter.quota()).remaining == Decimal("500")  # type: ignore[union-attr]

        # 4. Subsequent post-sync request in new sync generation updates normally (500 -> 499)
        fresh = await adapter.search(SearchRequest(project_id=_PID, query="post-replenish"))
        assert fresh.quota_snapshot is not None
        assert fresh.quota_snapshot.remaining == Decimal("499")
    finally:
        await client.aclose()


@pytest.mark.parametrize(
    ("status", "body"),
    [
        (200, b'{"success":true,"creditCount":true}'),
        (200, b'{"success":true,"creditCount":false}'),
        (200, b'{"success":true,"creditCount":-1}'),
        (200, b'{"success":true}'),
        (200, b'{"success":true,"error":"not_found","creditCount":10}'),
        (302, b""),
        (401, b'{"success":false,"error":"unauthorized"}'),
    ],
)
async def test_usage_snapshot_rejects_malformed_redirect_and_error_without_zeroing(
    status: int, body: bytes
) -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        headers = {"Content-Type": "text/plain; charset=utf-8"}
        if status == 302:
            headers["Location"] = "https://evil.example/steal"
        return httpx.Response(status, content=body, headers=headers)

    adapter, client = _make_adapter(handler)
    try:
        with pytest.raises(ProviderOperationError) as exc_info:
            await adapter.usage_snapshot(
                UsageSyncRequest(
                    provider="scrapecreators", auth_mode=AuthMode.KEYED, observed_at=_FIXED_NOW
                )
            )
        assert _SECRET not in str(exc_info.value)
        assert await adapter.quota() is None
    finally:
        await client.aclose()


# ----------------------------- boundary parsing: credit-balance, 404, 200-null


@pytest.mark.parametrize(
    ("body", "expected_credits"),
    [
        (b'{"success":true,"creditCount":25000,"message":"25000 remaining"}', 25000),
        (b'{"success":true,"creditCount":0}', 0),
    ],
)
def test_parse_credit_balance_handles_text_plain_json(body: bytes, expected_credits: int) -> None:
    response = httpx.Response(
        200, content=body, headers={"Content-Type": "text/plain; charset=utf-8"}
    )
    obs = parse_scrapecreators_credit_balance(response, now=_FIXED_NOW)
    assert obs.credits_remaining == expected_credits
    assert obs.source == "credit_balance"
    snap = obs.to_quota_snapshot()
    assert snap.source is QuotaSource.AUTHORITATIVE
    assert snap.remaining == Decimal(expected_credits)
    assert snap.unit_kind is UnitKind.CREDIT


@pytest.mark.parametrize(
    "bad_body",
    [
        b'{"success":true,"creditCount":true}',
        b'{"success":true,"creditCount":false}',
        b'{"success":true,"creditCount":-5}',
        b'{"success":true,"creditCount":"100"}',
        b'{"success":true}',
        b'{"success":false,"creditCount":10}',
        b'{"success":true,"error":"not_found","creditCount":10}',
        b"not json at all",
    ],
)
def test_parse_credit_balance_rejects_malformed_payloads(bad_body: bytes) -> None:
    response = httpx.Response(
        200, content=bad_body, headers={"Content-Type": "text/plain; charset=utf-8"}
    )
    with pytest.raises(ProviderOperationError) as exc_info:
        parse_scrapecreators_credit_balance(response, now=_FIXED_NOW)
    assert exc_info.value.error.code == "invalid_response"
    assert exc_info.value.error.retryable is False


async def test_snapchat_404_with_success_true_and_x_200_with_null_userid() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v1/snapchat/profile":
            return httpx.Response(
                404,
                json={
                    "success": True,
                    "credits_charged": 0,
                    "credits_remaining": 42,
                    "error": "not_found",
                    "errorStatus": 404,
                    "message": "Profile not found for secret_handle?token=abc",
                },
            )
        return httpx.Response(
            200,
            json={
                "success": True,
                "credits_charged": 1,
                "credits_remaining": 41,
                "handle": "nonexistent_user",
                "userId": None,
                "message": "Account doesn't exist",
            },
        )

    adapter, client = _make_adapter(handler)
    try:
        # Snapchat 404-with-success:true -> not_found, 0 billed, team balance preserved
        with pytest.raises(ProviderOperationError) as snap_exc:
            await adapter.fetch(
                FetchRequest(
                    project_id=_PID, url=AnyHttpUrl("https://www.snapchat.com/add/missing")
                )
            )
        snap_err = snap_exc.value.error
        assert snap_err.code == "not_found"
        assert snap_err.status_code == 404
        assert snap_err.retryable is False
        assert snap_err.details == {"scope": "resource"}
        assert "secret_handle" not in snap_err.message
        assert adapter.last_billing_observation is not None
        assert adapter.last_billing_observation.credits_charged == 0
        assert adapter.last_quota_observation is not None
        assert adapter.last_quota_observation.credits_remaining == 42

        # X 200-with-userId:null -> not_found, preserves confirmed 1-credit charge
        with pytest.raises(ProviderOperationError) as x_exc:
            await adapter.fetch(
                FetchRequest(project_id=_PID, url=AnyHttpUrl("https://x.com/nonexistent_user"))
            )
        x_err = x_exc.value.error
        assert x_err.code == "not_found"
        assert x_err.status_code == 200
        assert x_err.retryable is False
        assert x_err.details == {"scope": "resource", "native_credits": 1, "charged_document": True}
        assert "nonexistent_user" not in x_err.message
        assert adapter.last_quota_observation.credits_remaining == 41
    finally:
        await client.aclose()


@pytest.mark.parametrize(
    ("payload", "expected_details"),
    [
        (
            {"success": False, "credits_charged": 1, "error": "scrape_failed"},
            {"scope": "upstream", "native_credits": 1, "charged_document": True},
        ),
        (
            {"success": False, "credits_charged": 0, "error": "scrape_failed"},
            {"scope": "upstream"},
        ),
        (
            {"success": True},
            {"scope": "upstream", "billing_gap": "missing"},
        ),
        (
            {"success": True, "credits_charged": True},
            {"scope": "upstream", "billing_gap": "malformed"},
        ),
    ],
)
async def test_2xx_payload_errors_preserve_charge_or_billing_gap(
    monkeypatch: pytest.MonkeyPatch,
    payload: dict[str, Any],
    expected_details: dict[str, Any],
) -> None:
    adapter, client = _make_adapter(lambda _: httpx.Response(200, json=payload))
    try:
        with pytest.raises(ProviderOperationError) as exc_info:
            await adapter.search(SearchRequest(project_id=_PID, query="charged-error-check"))
        err = exc_info.value.error
        assert err.code == "invalid_response"
        assert err.status_code == 200
        assert err.retryable is False
        assert err.details == expected_details

        # Unexpected non-ScrapeCreatorsPayloadError normalizer crashes also preserve billing details
        def _boom(*_args: Any, **_kwargs: Any) -> Any:
            raise RuntimeError("unexpected parser crash")

        monkeypatch.setattr(
            "polyweb.adapters.scrapecreators.normalize_scrapecreators_search_response", _boom
        )
        with pytest.raises(ProviderOperationError) as crash_exc:
            await adapter.search(SearchRequest(project_id=_PID, query="charged-crash-check"))
        assert crash_exc.value.error.code == "invalid_response"
        assert crash_exc.value.error.details == expected_details
    finally:
        await client.aclose()


# ------------------------------- error matrix, 402s, Retry-After, no retries


@pytest.mark.parametrize(
    ("status", "headers", "body", "code", "retryable", "scope", "retry_after"),
    [
        (
            302,
            {"Location": "https://evil.invalid/?x-api-key=leak"},
            None,
            "redirect_rejected",
            False,
            "upstream",
            None,
        ),
        (
            400,
            {},
            {"error": "bad_request", "message": "bad param cursor=tok123"},
            "bad_request",
            False,
            "request",
            None,
        ),
        (
            401,
            {},
            {"error": "unauthorized", "message": f"bad key {_SECRET}"},
            "invalid_api_key",
            False,
            "credential",
            None,
        ),
        (
            402,
            {},
            {"error": "api_key_credit_limit_exceeded", "credits_remaining": 25000},
            "api_key_credit_limit_exceeded",
            False,
            "key",
            None,
        ),
        (
            402,
            {},
            {"error": "insufficient_credits", "credits_remaining": 0},
            "quota_exhausted",
            False,
            "team",
            None,
        ),
        (
            402,
            {},
            {"error": "billing_hold", "credits_remaining": 0},
            "quota_exhausted",
            False,
            "unknown",
            None,
        ),
        (403, {}, {"error": "forbidden"}, "forbidden", False, "access", None),
        (
            429,
            {"Retry-After": "60"},
            {"error": "rate_limited"},
            "rate_limited",
            False,
            "rate_limit",
            60,
        ),
        (
            429,
            {"Retry-After": "1.2"},
            {"error": "rate_limited"},
            "rate_limited",
            False,
            "rate_limit",
            2,
        ),
        (
            429,
            {"Retry-After": "Tue, 22 Dec 2026 12:00:45 GMT"},
            {"error": "rate_limited"},
            "rate_limited",
            False,
            "rate_limit",
            45,
        ),
        (500, {"Retry-After": "3"}, {"error": "internal_error"}, "http_error", True, "upstream", 3),
        (
            503,
            {"Retry-After": "5"},
            {"error": "service_unavailable"},
            "http_error",
            True,
            "upstream",
            5,
        ),
        (502, {}, {"error": "bad_gateway"}, "http_error", False, "upstream", None),
        (504, {}, {"error": "gateway_timeout"}, "http_error", False, "upstream", None),
    ],
)
async def test_error_taxonomy_redaction_and_single_attempt(
    status: int,
    headers: dict[str, str],
    body: dict[str, Any] | None,
    code: str,
    retryable: bool,
    scope: str,
    retry_after: int | None,
) -> None:
    calls = 0

    def handler(_: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return (
            httpx.Response(status, headers=headers, json=body)
            if body is not None
            else httpx.Response(status, headers=headers)
        )

    adapter, client = _make_adapter(handler)
    try:
        with pytest.raises(ProviderOperationError) as exc_info:
            await adapter.search(
                SearchRequest(
                    project_id=_PID,
                    query="sensitive-query-needle",
                    provider_options=SearchProviderOptions(
                        scrapecreators=ScrapeCreatorsSearchOptions(platform="google", cursor="2")
                    ),
                )
            )
        # Default runner must NEVER loop retries internally (ExecutionService owns retries).
        assert calls == 1
        err = exc_info.value.error
        assert err.provider == "scrapecreators"
        assert err.code == code
        assert err.status_code == status
        assert err.retryable is retryable
        assert err.details["scope"] == scope
        assert err.details.get("retry_after_seconds") == retry_after

        # Strict redaction: zero secrets, URLs, queries, cursors, Location, or balances in errors.
        rendered = f"{err.message} {err.details}"
        for forbidden in (
            _SECRET,
            "evil.invalid",
            "leak",
            "tok123",
            "sensitive-query-needle",
            "25000",
        ):
            assert forbidden not in rendered
    finally:
        await client.aclose()


async def test_quota_after_error_distinguishes_per_key_team_and_unknown_402() -> None:
    responses = iter(
        [
            httpx.Response(
                200,
                json={
                    "success": True,
                    "credits_charged": 1,
                    "credits_remaining": 500,
                    "results": [{"title": "OK", "url": "https://example.com/ok"}],
                },
            ),
            httpx.Response(
                402,
                json={
                    "success": False,
                    "credits_charged": 0,
                    "credits_remaining": 0,
                    "error": "api_key_credit_limit_exceeded",
                },
            ),
            httpx.Response(
                402,
                json={
                    "success": False,
                    "credits_charged": 0,
                    "credits_remaining": 0,
                    "error": "weird",
                },
            ),
            httpx.Response(
                402,
                json={
                    "success": False,
                    "credits_charged": 0,
                    "credits_remaining": 0,
                    "error": "insufficient_credits",
                },
            ),
            # 200 OK Fetch omitting credits_remaining after team 402 -> no stale exhaustion leak
            httpx.Response(
                200,
                json={
                    "success": True,
                    "credits_charged": 1,
                    "legacy": {"name": "Acme", "screen_name": "acme", "description": "Bio"},
                },
            ),
            # 200 OK Search omitting credits_remaining -> quota_after_success returns None
            httpx.Response(
                200,
                json={
                    "success": True,
                    "credits_charged": 1,
                    "results": [{"title": "NoQuota", "url": "https://example.com/nq"}],
                },
            ),
            # 200 OK Fetch WITH credits_remaining followed by team 402 -> isolated per response
            httpx.Response(
                200,
                json={
                    "success": True,
                    "credits_charged": 1,
                    "credits_remaining": 420,
                    "legacy": {"name": "Acme", "screen_name": "acme", "description": "Bio"},
                },
            ),
            httpx.Response(
                402,
                json={
                    "success": False,
                    "credits_charged": 0,
                    "credits_remaining": 0,
                    "error": "insufficient_credits",
                },
            ),
        ]
    )
    adapter, client = _make_adapter(lambda _: next(responses))
    req = SearchRequest(project_id=_PID, query="q")
    fetch_req = FetchRequest(project_id=_PID, url=AnyHttpUrl("https://x.com/acme"))
    try:
        await adapter.search(req)
        assert (await adapter.quota()).remaining == Decimal("500")  # type: ignore[union-attr]

        # Per-key 402 (even with credits_remaining=0) MUST NOT zero shared team balance
        with pytest.raises(ProviderOperationError) as key_exc:
            await adapter.search(req)
        assert adapter.quota_after_error(402, error=key_exc.value.error) is None
        assert (await adapter.quota()).remaining == Decimal("500")  # type: ignore[union-attr]

        # Unknown 402 MUST NOT zero shared team balance
        with pytest.raises(ProviderOperationError) as unk_exc:
            await adapter.search(req)
        assert adapter.quota_after_error(402, error=unk_exc.value.error) is None
        assert (await adapter.quota()).remaining == Decimal("500")  # type: ignore[union-attr]

        # Confirmed team 402 DOES zero team balance
        with pytest.raises(ProviderOperationError) as team_exc:
            await adapter.search(req)
        team_snap = adapter.quota_after_error(402, error=team_exc.value.error)
        assert team_snap is not None
        assert team_snap.remaining == Decimal("0")
        assert team_snap.metadata["vendor_402"] is True
        assert team_snap.metadata["scope"] == "team"

        # Succeeding Fetch/Search omitting credits_remaining never inherits stale 402 exhaustion
        fetch_no_quota = await adapter.fetch(fetch_req)
        assert adapter.quota_after_success(fetch_no_quota) is None
        assert await adapter.quota() is None
        search_no_quota = await adapter.search(req)
        assert adapter.quota_after_success(search_no_quota) is None

        # Per-response Fetch quota stays isolated even if a concurrent/later call hits team 402
        fetch_with_quota = await adapter.fetch(fetch_req)
        with pytest.raises(ProviderOperationError) as later_team_exc:
            await adapter.search(req)
        assert adapter.quota_after_error(402, error=later_team_exc.value.error) is not None
        isolated = adapter.quota_after_success(fetch_with_quota)
        assert isolated is not None and isolated.remaining == Decimal("420")
    finally:
        await client.aclose()


@pytest.mark.parametrize(
    ("exc_factory", "expected_code", "expected_phase"),
    [
        (
            lambda r: httpx.ConnectTimeout(
                "connect timed out https://api.scrapecreators.com/?cursor=secret_cur", request=r
            ),
            "timeout_error",
            "pre_send",
        ),
        (
            lambda r: httpx.ConnectError(f"failed key={_SECRET}", request=r),
            "network_error",
            "pre_send",
        ),
        (
            lambda r: httpx.ReadTimeout("read timed out ?query=private_q", request=r),
            "timeout_error",
            "post_send",
        ),
        (
            lambda r: httpx.RemoteProtocolError("disconnected mid-stream", request=r),
            "network_error",
            "post_send",
        ),
    ],
)
async def test_transport_errors_are_redacted_and_mark_dispatch_phase(
    exc_factory: Any, expected_code: str, expected_phase: str
) -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        raise exc_factory(req)

    adapter, client = _make_adapter(handler)
    try:
        with pytest.raises(ProviderOperationError) as exc_info:
            await adapter.search(SearchRequest(project_id=_PID, query="private_q"))
        err = exc_info.value.error
        assert err.code == expected_code
        assert err.retryable is False
        assert err.status_code is None
        assert err.details == {"scope": "transport", "dispatch_phase": expected_phase}
        for leak in (_SECRET, "secret_cur", "private_q", "api.scrapecreators.com"):
            assert leak not in err.message
    finally:
        await client.aclose()


def test_parse_retry_after_edge_cases() -> None:
    assert parse_retry_after_seconds({"Retry-After": "-5"}, _FIXED_NOW) is None
    assert parse_retry_after_seconds({"Retry-After": "NaN"}, _FIXED_NOW) is None
    assert parse_retry_after_seconds({"Retry-After": "inf"}, _FIXED_NOW) is None
    assert parse_retry_after_seconds({"Retry-After": "nonsense"}, _FIXED_NOW) is None
    assert (
        parse_retry_after_seconds({"Retry-After": "Tue, 22 Dec 2026 11:59:00 GMT"}, _FIXED_NOW) == 0
    )
    parsed = parse_scrapecreators_response(httpx.Response(200, content=b"{bad"), now=_FIXED_NOW)
    assert parsed.json_valid is False and parsed.error is not None
    assert parsed.error.error.code == "invalid_response"


# ------------------------------------ content capture & replay suppression


async def test_content_capture_disabled_on_success_and_error_even_under_full_policy(
    tmp_path: Path,
) -> None:
    secret_query = "confidential-search-needle-991"
    secret_url = "https://x.com/confidential_handle_991"
    responses = iter(
        [
            httpx.Response(
                200,
                json={
                    "success": True,
                    "credits_charged": 1,
                    "credits_remaining": 100,
                    "results": [
                        {
                            "title": "Secret Title 991",
                            "url": "https://example.com/secret-doc-991",
                            "description": "Secret snippet 991",
                        }
                    ],
                },
            ),
            httpx.Response(
                503, headers={"Retry-After": "5"}, json={"error": "service_unavailable"}
            ),
        ]
    )
    adapter, client = _make_adapter(lambda _: next(responses))
    exporter = InMemorySpanExporter()
    tp = TracerProvider()
    tp.add_span_processor(_AttributionSpanProcessor())
    tp.add_span_processor(SimpleSpanProcessor(exporter))
    rt = OtelObservability(tp.get_tracer("test.sc.capture"), tp)
    full_policy = ProjectTracePolicy(detail=TraceDetailPolicy.FULL)
    attr = ExecutionAttribution(project_id=_PID, actor_type=ActorType.HUMAN, actor_id=_ACTOR)

    try:
        metadata_policy = ProjectTracePolicy(detail=TraceDetailPolicy.METADATA)
        # 1. Successful search under FULL project trace policy retains capture (secrets stripped)
        with use_observability(rt):
            bind_execution_attribution(attr)
            bind_trace_capture(full_policy)
            with rt.span(TraceSpanName.PROVIDER):
                resp = await adapter.search(SearchRequest(project_id=_PID, query=secret_query))

        # 2. Failed fetch under METADATA project trace policy suppresses payload capture
        with use_observability(rt):
            bind_execution_attribution(attr)
            bind_trace_capture(metadata_policy)
            with rt.span(TraceSpanName.PROVIDER), pytest.raises(ProviderOperationError):
                await adapter.fetch(FetchRequest(project_id=_PID, url=AnyHttpUrl(secret_url)))

        all_spans = exporter.get_finished_spans()
        assert all_spans
        for span in all_spans:
            blob = repr(dict(span.attributes or {})) + repr([e.attributes for e in span.events])
            assert _SECRET not in blob
        assert any(
            (s.attributes or {}).get(TraceAttribute.CAPTURE_PAYLOAD) is True for s in all_spans
        )
        assert any(
            (s.attributes or {}).get(TraceAttribute.CAPTURE_PAYLOAD) is False for s in all_spans
        )

        # 3. Cross-batch scrubbing still enforces METADATA policy across sibling spans
        repo = await SQLiteRepository.open(tmp_path / "cross-batch.db")
        try:
            seeded = await seed_execution_project(repo)
            exporter.clear()
            sibling_needle = "sibling-fallback-query-needle-992"
            with use_observability(rt):
                bind_execution_attribution(seeded)
                bind_trace_capture(metadata_policy)
                with rt.span(TraceRootSpan.SEARCH, kind=SpanKindName.SERVER):
                    with rt.span(
                        TraceSpanName.PROVIDER, attributes={TraceAttribute.PROVIDER: "serper"}
                    ) as serper_span:
                        serper_span.add_event("polyweb.provider.request", {"query": sibling_needle})
                    with rt.span(
                        TraceSpanName.PROVIDER,
                        attributes={TraceAttribute.PROVIDER: "scrapecreators"},
                    ):
                        pass
            sibling_spans = exporter.get_finished_spans()
            rows, skipped = SQLiteSpanExporter._render_rows(sibling_spans)
            assert skipped == 0 and len(rows) == 3
            assert sibling_needle not in json.dumps(rows)

            sql_exporter = SQLiteSpanExporter(repo.database_path)
            serper_only = [
                s
                for s in sibling_spans
                if (s.attributes or {}).get(TraceAttribute.PROVIDER) == "serper"
            ]
            rest = [s for s in sibling_spans if s not in serper_only]
            sql_exporter.export(serper_only)
            sql_exporter.export(rest)
            sql_exporter.shutdown()
            with sqlite3.connect(repo.database_path) as conn:
                persisted = conn.execute(
                    "SELECT input_text, output_json, attributes_json, events_json FROM trace_spans"
                ).fetchall()
            assert len(persisted) == 3
            assert sibling_needle not in repr(persisted)
        finally:
            await repo.close()

        # Replay follows project trace policy & ZDR identically to other providers
        replay = ResultReplayStore()
        auto_req = SearchRequest(project_id=_PID, query=secret_query)
        pinned_req = SearchRequest(
            project_id=_PID,
            query=secret_query,
            routing=RoutingPreference(mode=RoutingMode.REQUIRE, providers=("scrapecreators",)),
        )
        assert should_suppress_replay(pinned_req, policy=full_policy) is False
        assert should_suppress_replay(pinned_req, policy=metadata_policy) is True
        zdr_fetch = FetchRequest(
            project_id=_PID,
            url=AnyHttpUrl(secret_url),
            zero_data_retention=True,
            routing=RoutingPreference(mode=RoutingMode.REQUIRE, providers=("scrapecreators",)),
        )
        assert should_suppress_replay(zdr_fetch, policy=full_policy) is True
        assert (
            replay.record_eligible(auto_req, resp, _PID, policy=full_policy, fallback_id="req-1")
            is True
        )
        assert (
            replay.record_eligible(
                auto_req, resp, _PID, policy=metadata_policy, fallback_id="req-2"
            )
            is False
        )
        assert replay.entry_count == 1
    finally:
        await client.aclose()


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ({"message": "Post not found"}, "ScrapeCreators target resource not found: Post not found"),
        (
            {"detail": "Subreddit\n  is private"},
            "ScrapeCreators target resource not found: Subreddit is private",
        ),
        (
            {"error": "not_found", "message": "Profile not found"},
            "ScrapeCreators target resource not found: Profile not found",
        ),
        (
            {"error": "not_found", "message": "Not Found"},
            "ScrapeCreators target resource not found",
        ),
        ({"message": "<html>404 Not Found</html>"}, "ScrapeCreators target resource not found"),
        (
            {"message": "Missing https://internal.corp/secret?a=1"},
            "ScrapeCreators target resource not found",
        ),
        (
            {"message": "Bad key sc_live_1234567890abcdef1234"},
            "ScrapeCreators target resource not found",
        ),
        (
            {"message": "Post missing api_key=supersecretvalue999"},
            "ScrapeCreators target resource not found",
        ),
        ({"message": "x" * 220}, f"ScrapeCreators target resource not found: {'x' * 160}"),
    ],
)
def test_404_error_message_sanitization(body: dict[str, Any], expected: str) -> None:
    parsed = parse_scrapecreators_response(httpx.Response(404, json=body), now=_FIXED_NOW)
    assert parsed.error is not None
    assert parsed.error.error.code == "not_found"
    assert parsed.error.error.details == {"scope": "resource"}
    assert parsed.error.error.message == expected
