"""Tavily limits unit tests: catalog shared bucket, native Credits, keyless,
usage tiers and plan facts from ``GET /usage``, and the vendor 402 snapshot.

Parallel to tests/unit/adapters/test_brave_limits.py. Mock HTTP only, no
vendor I/O, no database, no provider keys on the wire.
"""

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import httpx
import pytest
from pydantic import SecretStr

from polyweb.adapters.tavily import TavilyAdapter
from polyweb.configuration.provider_limits import (
    TAVILY_DEFAULT_BUCKET_ID,
    provider_limit_defaults,
)
from polyweb.infrastructure.resilience import ProviderOperationError
from polyweb.models.contracts import FetchRequest, QuotaSource, SearchRequest, UnitKind
from polyweb.models.provider_limits import (
    AuthMode,
    Confidence,
    FundingMode,
    LimitOperation,
    ResetRule,
    TierBalance,
    UsageSyncRequest,
)
from polyweb.models.tavily import TavilyExtractParams, TavilySearchParams
from polyweb.services import credit_units as cu


class _FakeSDK:
    def __init__(self) -> None:
        self.search_calls: list[dict[str, object]] = []
        self.extract_calls: list[dict[str, object]] = []

    async def search(self, **kwargs: object) -> object:
        self.search_calls.append(kwargs)
        return {"results": [], "usage": {"credits": 1}}

    async def extract(self, **kwargs: object) -> object:
        self.extract_calls.append(kwargs)
        return {"results": []}


def _records(provider_auth: tuple[str, AuthMode] | None = None):
    records = [r for r in provider_limit_defaults() if r.provider == "tavily"]
    if provider_auth is None:
        return records
    return [r for r in records if r.auth_mode is provider_auth[1]]


def test_tavily_catalog_holds_four_records() -> None:
    records = _records()
    assert len(records) == 4
    assert sum(1 for r in records if r.auth_mode is AuthMode.KEYED) == 2
    assert sum(1 for r in records if r.auth_mode is AuthMode.KEYLESS) == 2


def test_tavily_keyed_records_share_default_bucket() -> None:
    from polyweb.adapters.tavily import TavilyAdapter  # noqa: F401  # seam anchor

    keyed = [r for r in _records() if r.auth_mode is AuthMode.KEYED]
    assert len(keyed) == 2
    buckets = set()
    for record in keyed:
        assert record.rate is not None
        for window in record.rate.windows:
            buckets.add(window.bucket_id)
    assert buckets == {TAVILY_DEFAULT_BUCKET_ID}
    assert TAVILY_DEFAULT_BUCKET_ID == "tavily:keyed:search:requests"
    search = next(r for r in keyed if r.operation is LimitOperation.SEARCH)
    fetch = next(r for r in keyed if r.operation is LimitOperation.FETCH)
    search_bucket = next(w.bucket_id for w in search.rate.windows)
    fetch_bucket = next(w.bucket_id for w in fetch.rate.windows)
    assert search_bucket == fetch_bucket


def test_tavily_native_unit_is_credits() -> None:
    for record in [r for r in _records() if r.auth_mode is AuthMode.KEYED]:
        assert record.native_unit is UnitKind.CREDIT
        assert record.budget is not None
        assert record.budget.allowance_unit == "Credits"


def test_tavily_search_debit_one_and_two_credits() -> None:
    search = next(
        r
        for r in _records()
        if r.operation is LimitOperation.SEARCH and r.auth_mode is AuthMode.KEYED
    )
    assert cu.request_native_cost(
        search, SearchRequest(project_id="00000000-0000-4000-8000-0000000000aa", query="q", limit=2)
    ) == Decimal("1")
    assert cu.request_native_cost(
        search,
        SearchRequest(
            project_id="00000000-0000-4000-8000-0000000000aa", query="q", limit=2, mode="advanced"
        ),
    ) == Decimal("2")


def test_tavily_extract_depth_rule_matches_adapter() -> None:
    fetch = next(
        r
        for r in _records()
        if r.operation is LimitOperation.FETCH and r.auth_mode is AuthMode.KEYED
    )
    basic = FetchRequest(
        project_id="00000000-0000-4000-8000-0000000000aa",
        url="https://example.com/a",
        provider_options={"tavily": TavilyExtractParams(extract_depth="basic")},
    )
    advanced = FetchRequest(
        project_id="00000000-0000-4000-8000-0000000000aa",
        url="https://example.com/a",
        provider_options={"tavily": TavilyExtractParams(extract_depth="advanced")},
    )
    assert cu.request_native_cost(fetch, basic) == Decimal("0.2")
    assert cu.request_native_cost(fetch, advanced) == Decimal("0.4")


def test_tavily_keyless_transport_available_without_budget() -> None:
    keyless = [r for r in _records() if r.auth_mode is AuthMode.KEYLESS]
    assert len(keyless) == 2
    for record in keyless:
        assert record.transport_available is True
        assert record.budget is None


def test_tavily_keyless_rate_unpublished_without_numeric_window() -> None:
    keyless = [r for r in _records() if r.auth_mode is AuthMode.KEYLESS]
    for record in keyless:
        assert record.rate is not None
        assert record.rate.windows == []
        assert record.rate.published is False
        # Unpublished rail: no priced budget to gate funds.
        assert record.budget is None


def test_tavily_reset_metadata_targets_monthly_first() -> None:
    from polyweb.configuration.provider_limits import provider_tier_defaults

    tiers = provider_tier_defaults()["tavily:keyed"]
    free = next(t for t in tiers if t.tier == "free")
    assert free.native_allowance == Decimal("1000")
    assert str(free.reset_rule.value).lower().startswith("monthly") or "MONTHLY" in str(
        free.reset_rule
    )


def test_tavily_dev_limit_100_prod_limit_1000() -> None:
    from polyweb.configuration.provider_limits import TAVILY_RPM_DEV, TAVILY_RPM_PROD

    assert Decimal("100") == TAVILY_RPM_DEV
    assert Decimal("1000") == TAVILY_RPM_PROD


def _keyless_adapter() -> tuple[object, httpx.AsyncClient]:
    from polyweb.adapters.tavily import TavilyAdapter

    async def _noop(request: httpx.Request) -> httpx.Response:  # pragma: no cover
        return httpx.Response(200, json={})

    client = httpx.AsyncClient(transport=httpx.MockTransport(_noop), timeout=30.0)
    adapter = TavilyAdapter(client, api_key=None, sdk_client=_FakeSDK())
    return adapter, client


def _keyed_adapter() -> tuple[object, httpx.AsyncClient]:
    from polyweb.adapters.tavily import TavilyAdapter

    async def _noop(request: httpx.Request) -> httpx.Response:  # pragma: no cover
        return httpx.Response(200, json={})

    client = httpx.AsyncClient(transport=httpx.MockTransport(_noop), timeout=30.0)
    adapter = TavilyAdapter(
        client,
        api_key=SecretStr("tvly-test-key"),
        sdk_client=_FakeSDK(),
    )
    return adapter, client


async def test_keyless_adapter_reports_keyless_mode() -> None:
    adapter, client = _keyless_adapter()
    try:
        assert adapter.limit_auth_mode is AuthMode.KEYLESS
    finally:
        await client.aclose()


async def test_concurrent_mixed_ops_share_bucket_seam() -> None:
    # Both operations resolve depth without I/O; concurrent gather proves no
    # shared mutable depth state between search and extract paths.
    async def _depth(kind: str) -> str:
        if kind == "search":
            from polyweb.models.tavily import tavily_search_depth

            return tavily_search_depth("advanced", TavilySearchParams(search_depth="advanced"))
        from polyweb.models.tavily import tavily_extract_depth

        return tavily_extract_depth(TavilyExtractParams(extract_depth="advanced"))

    searches = [_depth("search") for _ in range(5)]
    extracts = [_depth("extract") for _ in range(5)]
    results = await asyncio.gather(*searches, *extracts)
    assert results == ["advanced"] * 10


def test_keyless_budget_is_none() -> None:
    keyless_search = next(
        r
        for r in _records()
        if r.operation is LimitOperation.SEARCH and r.auth_mode is AuthMode.KEYLESS
    )
    assert cu.request_native_cost(keyless_search) is None


# --- usage tiers, plan facts, and the vendor 402 ------------------------------

_FREE_TIER = {
    "pool_id": "tavily:keyed:free",
    "tier": "free",
    "native_unit": UnitKind.CREDIT,
    "native_allowance": Decimal("1000"),
    "reset_rule": ResetRule.MONTHLY_FIRST,
    "funding_mode": FundingMode.RECURRING,
    "label": "Free plan Credits (resets on the first)",
}
_PAID_TIER = {
    "pool_id": "tavily:keyed:plan",
    "tier": "paid",
    "native_unit": UnitKind.CREDIT,
    "reset_rule": ResetRule.MONTHLY_FIRST,
    "funding_mode": FundingMode.RECURRING,
    "confidence": Confidence.OBSERVED,
    "label": "Paid plan allowance (plan dependent)",
}
_PAYGO_TIER = {
    "pool_id": "tavily:keyed:paygo",
    "tier": "paid",
    "native_unit": UnitKind.CREDIT,
    "native_remaining": None,
    "native_allowance": None,
    "reset_rule": ResetRule.NEVER,
    "funding_mode": FundingMode.POSTPAID,
    "label": "PAYGO access or an explicit spend cap (not stored credits)",
}


def _usage_adapter(payload: object, *, paygo_enabled: bool = False) -> TavilyAdapter:
    """A keyed adapter whose ``GET /usage`` answers ``payload`` over a mock transport.

    The injected SDK seam builds no adapter-owned client, so the usage client
    is installed the way ``_build_sdk`` would have built it.
    """

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=payload)

    adapter = TavilyAdapter(
        httpx.AsyncClient(),
        sdk_client=_FakeSDK(),
        api_key=SecretStr("tvly-usage"),
        paygo_enabled=paygo_enabled,
    )
    adapter._owned_http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return adapter


def _usage_request() -> UsageSyncRequest:
    return UsageSyncRequest(
        provider="tavily", auth_mode=AuthMode.KEYED, observed_at=datetime.now(UTC)
    )


async def _snapshot(payload: object):
    adapter = _usage_adapter(payload)
    snapshot = await adapter.usage_snapshot(_usage_request())
    assert snapshot is not None
    return adapter, snapshot


def _next_month_start(value: datetime) -> datetime:
    if value.month == 12:
        return datetime(value.year + 1, 1, 1, tzinfo=UTC)
    return datetime(value.year, value.month + 1, 1, tzinfo=UTC)


async def test_free_plan_carries_the_remaining_credits_in_the_free_tier() -> None:
    _, snapshot = await _snapshot(
        {"account": {"current_plan": "Researcher", "plan_usage": 100, "plan_limit": 1000}}
    )

    assert snapshot.tiers == [
        TierBalance(**_FREE_TIER, native_remaining=Decimal("900"), confidence=Confidence.OBSERVED),
        TierBalance(**_PAYGO_TIER, confidence=Confidence.UNKNOWN),
    ]
    assert snapshot.plan_name == "Researcher"
    assert snapshot.tier_split_known is True


async def test_free_plan_without_figures_keeps_the_free_tier_unknown() -> None:
    _, snapshot = await _snapshot({"account": {"current_plan": "free"}})

    assert snapshot.tiers == [
        TierBalance(**_FREE_TIER, native_remaining=None, confidence=Confidence.UNKNOWN),
        TierBalance(**_PAYGO_TIER, confidence=Confidence.UNKNOWN),
    ]
    assert snapshot.tier_split_known is False


async def test_paid_plan_empties_the_free_tier_and_carries_the_paid_balance() -> None:
    _, snapshot = await _snapshot(
        {"account": {"current_plan": "bootstrap", "plan_usage": 10, "plan_limit": 4000}}
    )

    assert snapshot.tiers == [
        TierBalance(**_FREE_TIER, native_remaining=Decimal("0"), confidence=Confidence.OBSERVED),
        TierBalance(
            **_PAID_TIER, native_remaining=Decimal("3990"), native_allowance=Decimal("4000")
        ),
        TierBalance(**_PAYGO_TIER, confidence=Confidence.UNKNOWN),
    ]
    assert (snapshot.remaining, snapshot.allowance) == (Decimal("3990"), Decimal("4000"))


@pytest.mark.parametrize("paygo_limit", [None, 0], ids=["null-limit", "zero-limit"])
async def test_free_zero_paygo_usage_without_limit_does_not_confirm_paygo(
    paygo_limit: int | None,
) -> None:
    """Free Researcher payload (paygo_limit=None) or a $0 PAYGO cap does not confirm PAYGO."""
    adapter, snapshot = await _snapshot(
        {
            "account": {
                "current_plan": "Researcher",
                "plan_usage": 1,
                "plan_limit": 1000,
                "paygo_usage": 0,
                "paygo_limit": paygo_limit,
            },
            "key": {"usage": 1, "limit": None},
        }
    )

    assert snapshot.tiers == [
        TierBalance(**_FREE_TIER, native_remaining=Decimal("999"), confidence=Confidence.OBSERVED),
        TierBalance(**_PAYGO_TIER, confidence=Confidence.UNKNOWN),
    ]
    quota = await adapter.quota()
    assert quota is not None and "paygo_confirmed" not in quota.metadata


@pytest.mark.parametrize(
    "account",
    [{"paygo_limit": 500}, {"paygo_usage": 1}],
)
async def test_paygo_limit_or_nonzero_usage_marks_paygo_access_observed(
    account: dict[str, int],
) -> None:
    adapter, snapshot = await _snapshot({"account": account})

    assert snapshot.tiers == [
        TierBalance(**_FREE_TIER, native_remaining=None, confidence=Confidence.UNKNOWN),
        TierBalance(**_PAYGO_TIER, confidence=Confidence.OBSERVED),
    ]
    quota = await adapter.quota()
    assert quota is not None and quota.metadata.get("paygo_confirmed") is True


async def test_key_figures_alone_leave_every_tier_unknown() -> None:
    adapter, snapshot = await _snapshot({"key": {"usage": 5, "limit": 50}})

    assert snapshot.tiers == [
        TierBalance(**_FREE_TIER, native_remaining=None, confidence=Confidence.UNKNOWN),
        TierBalance(**_PAYGO_TIER, confidence=Confidence.UNKNOWN),
    ]
    assert (snapshot.remaining, snapshot.allowance, snapshot.plan_name) == (
        Decimal("45"),
        Decimal("50"),
        None,
    )
    quota = await adapter.quota()
    assert quota is not None and "paygo_confirmed" not in quota.metadata


async def test_non_string_plan_name_is_dropped() -> None:
    _, snapshot = await _snapshot({"account": {"current_plan": 123, "plan_limit": 1000}})

    assert snapshot.plan_name is None
    # A 1000-Credit allowance is the documented free plan even without a name.
    assert [tier.pool_id for tier in snapshot.tiers] == ["tavily:keyed:free", "tavily:keyed:paygo"]


async def test_non_mapping_account_is_a_redacted_invalid_response() -> None:
    adapter = _usage_adapter({"account": ["plan"]})

    with pytest.raises(ProviderOperationError) as excinfo:
        await adapter.usage_snapshot(_usage_request())

    error = excinfo.value.error
    assert (error.code, error.message, error.retryable) == (
        "invalid_response",
        "malformed usage response",
        False,
    )


@pytest.mark.parametrize("status", [None, 400, 429, 432, 500])
async def test_only_a_vendor_402_publishes_exhaustion(status: int | None) -> None:
    adapter, _ = await _snapshot({"account": {"plan_usage": 1, "plan_limit": 1000}})

    assert await adapter.quota_after_error(status) is None
    quota = await adapter.quota()
    assert quota is not None and quota.remaining == Decimal("999")


async def test_keyless_402_publishes_nothing() -> None:
    adapter, client = _keyless_adapter()
    try:
        assert await adapter.quota_after_error(402) is None
        assert await adapter.quota() is None
    finally:
        await client.aclose()


async def test_402_without_cache_publishes_zero_until_next_month() -> None:
    adapter, _ = _keyed_adapter()

    snapshot = await adapter.quota_after_error(402)

    assert snapshot is not None
    assert (snapshot.provider, snapshot.source) == ("tavily", QuotaSource.OBSERVED)
    assert (snapshot.remaining, snapshot.limit) == (Decimal("0"), None)
    assert (snapshot.unit_kind, snapshot.display_unit) == (UnitKind.CREDIT, "Credits")
    assert snapshot.observed_at.utcoffset() == timedelta(0)
    assert snapshot.reset_at == _next_month_start(snapshot.observed_at)
    assert snapshot.metadata == {
        "window": "monthly",
        "exhaustion": True,
        "exhaustion_status": 402,
        "vendor_402": True,
    }
    assert await adapter.quota() == snapshot


@pytest.mark.parametrize(
    ("plan_limit", "limit"),
    [(1000, Decimal("1000")), (1, Decimal("1")), (0, None)],
)
async def test_402_keeps_a_positive_cached_allowance(
    plan_limit: int, limit: Decimal | None
) -> None:
    adapter, _ = await _snapshot(
        {"account": {"current_plan": "free", "plan_usage": 0, "plan_limit": plan_limit}}
    )

    snapshot = await adapter.quota_after_error(402)

    assert snapshot is not None
    assert (snapshot.remaining, snapshot.limit) == (Decimal("0"), limit)
    assert "paygo_confirmed" not in snapshot.metadata


async def test_402_keeps_a_cached_paygo_confirmation() -> None:
    adapter, _ = await _snapshot({"account": {"plan_usage": 0, "plan_limit": 4000}})

    snapshot = await adapter.quota_after_error(402)

    assert snapshot is not None and snapshot.metadata["paygo_confirmed"] is True


async def test_402_reports_the_operator_paygo_confirmation() -> None:
    adapter = TavilyAdapter(
        httpx.AsyncClient(), sdk_client=_FakeSDK(), api_key=SecretStr("k"), paygo_enabled=True
    )

    snapshot = await adapter.quota_after_error(402)

    assert snapshot is not None and snapshot.metadata["paygo_confirmed"] is True
