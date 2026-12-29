"""Unit tests for USD pricing of recorded usage events."""

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest

from polyweb.models.contracts import (
    CostSource,
    FetchRequest,
    SearchRequest,
    UnitKind,
    UsageCost,
    UsageEvent,
    UsageOperation,
    UsageStatus,
)
from polyweb.models.provider_limits import AuthMode
from polyweb.services.usage_cost import catalog_usage_event, usage_cost

_AT = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)


def _event(
    provider: str,
    units: str,
    kind: UnitKind | None,
    *,
    operation: UsageOperation = UsageOperation.SEARCH,
    metadata: dict[str, Any] | None = None,
    status: UsageStatus = UsageStatus.SUCCESS,
) -> UsageEvent:
    return UsageEvent(
        provider=provider,
        operation=operation,
        units=Decimal(units),
        unit_kind=kind,
        observed_at=_AT,
        metadata=metadata or {},
        status=status,
    )


def _estimated(usd: str) -> UsageCost:
    return UsageCost(usd=Decimal(usd), source=CostSource.ESTIMATED)


def test_vendor_reported_usd_is_reported() -> None:
    assert usage_cost(_event("exa", "0.0042", UnitKind.USD)) == UsageCost(
        usd=Decimal("0.0042"), source=CostSource.REPORTED
    )


def test_estimated_usd_gap_event_stays_estimated() -> None:
    metadata = {"estimated": True, "metering_gap": True}
    event = _event("you", "0.005", UnitKind.USD, metadata=metadata)

    assert usage_cost(event) == _estimated("0.005")


def test_exa_pricing_fallback_usd_event_is_estimated() -> None:
    metadata = {
        "provenance": "exa_pricing_fallback",
        "source": "estimated",
        "pricing_date": "2026-01-01",
    }
    event = _event("exa", "0.007", UnitKind.USD, metadata=metadata)

    assert usage_cost(event) == _estimated("0.007")


def test_free_unit_costs_zero() -> None:
    assert usage_cost(_event("anything", "3", UnitKind.FREE)) == _estimated("0")


@pytest.mark.parametrize(
    ("provider", "metadata"),
    [
        ("keenable", {"mode": "keyless", "cost_usd": Decimal("0")}),
        ("tinyfish", {"cost_usd": Decimal("0")}),
    ],
)
def test_adapter_metadata_cost_wins_over_the_catalog(
    provider: str, metadata: dict[str, Any]
) -> None:
    event = _event(provider, "1", UnitKind.REQUEST, metadata=metadata)

    assert usage_cost(event, auth_mode=AuthMode.KEYLESS) == _estimated("0")
    assert usage_cost(event) == _estimated("0")


@pytest.mark.parametrize("raw", ["-1", "NaN", "Infinity", "not-a-number", True, [1]])
def test_invalid_metadata_cost_falls_back_to_the_catalog(raw: object) -> None:
    event = _event("brave", "1", UnitKind.REQUEST, metadata={"cost_usd": raw})

    assert usage_cost(event) == _estimated("0.005")


def test_brave_request_uses_the_per_call_price() -> None:
    assert usage_cost(_event("brave", "1", UnitKind.REQUEST)) == _estimated("0.005")
    assert usage_cost(_event("brave", "3", UnitKind.REQUEST)) == _estimated("0.015")


@pytest.mark.parametrize(
    ("provider", "operation", "units", "expected"),
    [
        ("tavily", UsageOperation.SEARCH, "2", "0.016"),
        ("tavily", UsageOperation.FETCH, "1", "0.008"),
        ("firecrawl", UsageOperation.SEARCH, "2", "0.0076"),
        ("firecrawl", UsageOperation.FETCH, "1", "0.0038"),
    ],
)
def test_credit_events_use_the_catalog_credit_price(
    provider: str, operation: UsageOperation, units: str, expected: str
) -> None:
    event = _event(provider, units, UnitKind.CREDIT, operation=operation)

    assert usage_cost(event) == _estimated(expected)


def test_keenable_keyed_credits_price_on_the_request_record() -> None:
    assert usage_cost(_event("keenable", "2", UnitKind.CREDIT)) == _estimated("0.008")


def test_keenable_call_on_the_free_allowance_costs_nothing() -> None:
    event = _event("keenable", "2", UnitKind.CREDIT, metadata={"mode": "keyed", "paid": False})

    assert usage_cost(event) == UsageCost(usd=Decimal("0"), source=CostSource.REPORTED)


def test_keenable_paid_call_keeps_the_catalog_price() -> None:
    event = _event("keenable", "2", UnitKind.CREDIT, metadata={"mode": "keyed", "paid": True})

    assert usage_cost(event) == _estimated("0.008")


def test_parallel_search_prices_mode_and_bundles() -> None:
    advanced = _event(
        "parallel",
        "1",
        UnitKind.REQUEST,
        metadata={"skus": [{"sku": "search", "count": 1}], "mode": "advanced", "extra_bundles": 0},
    )
    turbo = _event(
        "parallel",
        "1",
        UnitKind.REQUEST,
        metadata={"skus": [{"sku": "search", "count": 1}], "mode": "turbo", "extra_bundles": 2},
    )

    assert usage_cost(advanced) == _estimated("0.005")
    assert usage_cost(turbo) == _estimated("0.003")


def test_parallel_fetch_prices_each_url() -> None:
    event = _event(
        "parallel",
        "3",
        UnitKind.REQUEST,
        operation=UsageOperation.FETCH,
        metadata={"skus": [{"sku": "extract", "count": 3}], "url_count": 3},
    )

    assert usage_cost(event) == _estimated("0.003")


def test_parallel_unknown_legacy_mode_is_unknown_not_zero() -> None:
    event = _event(
        "parallel",
        "1",
        UnitKind.REQUEST,
        metadata={"skus": [{"sku": "search", "count": 1}], "mode": "ultra-mega"},
    )

    assert usage_cost(event) is None


@pytest.mark.parametrize("provider", ["tavily", "firecrawl", "parallel"])
def test_keyless_rails_without_a_price_are_unknown(provider: str) -> None:
    event = _event(provider, "1", UnitKind.CREDIT)

    assert usage_cost(event, auth_mode=AuthMode.KEYLESS) is None


def test_unknown_provider_is_unknown() -> None:
    assert usage_cost(_event("mystery", "1", UnitKind.REQUEST)) is None


def test_unit_kind_the_catalog_does_not_price_is_unknown() -> None:
    assert usage_cost(_event("tavily", "1", UnitKind.REQUEST)) is None
    assert usage_cost(_event("brave", "1", None)) is None


def test_zero_unit_failure_is_unknown() -> None:
    event = _event("brave", "0", UnitKind.REQUEST, status=UsageStatus.FAILURE)

    assert usage_cost(event) is None


def test_cost_estimate_operation_is_unknown() -> None:
    event = _event("brave", "1", UnitKind.REQUEST, operation=UsageOperation.COST_ESTIMATE)

    assert usage_cost(event) is None


@pytest.mark.parametrize(("limit", "credits", "usd"), [(10, "2", "0.0076"), (15, "4", "0.0152")])
def test_catalog_event_prices_firecrawl_search_bundles(limit: int, credits: str, usd: str) -> None:
    request = SearchRequest(query="q", limit=limit)

    event = catalog_usage_event("firecrawl", UsageOperation.SEARCH, AuthMode.KEYED, request, _AT)

    assert event == UsageEvent(
        provider="firecrawl",
        operation=UsageOperation.SEARCH,
        units=Decimal(credits),
        unit_kind=UnitKind.CREDIT,
        display_unit="credits",
        observed_at=_AT,
        metadata={"estimated": True, "metering_gap": True, "catalog_fallback": True},
    )
    assert usage_cost(event) == _estimated(usd)


def test_catalog_event_for_a_usd_rail_is_estimated() -> None:
    event = catalog_usage_event("exa", UsageOperation.SEARCH, AuthMode.KEYED, None, _AT)

    assert event is not None
    assert (event.units, event.unit_kind, event.display_unit) == (
        Decimal("0.007"),
        UnitKind.USD,
        "USD",
    )
    assert usage_cost(event) == _estimated("0.007")


@pytest.mark.parametrize(
    ("parallel_options", "mode", "extra_bundles", "expected"),
    [
        ({"mode": "turbo"}, None, 0, "0.001"),
        ({"mode": "turbo"}, None, 2, "0.003"),
        (None, "turbo", 0, "0.001"),
        ({"mode": "turbo"}, "advanced", 0, "0.001"),
        (None, None, 0, "0.005"),
        (None, "advanced", 0, "0.005"),
    ],
)
def test_catalog_event_prices_parallel_search_by_mode_and_bundles(
    parallel_options: dict[str, Any] | None,
    mode: str | None,
    extra_bundles: int,
    expected: str,
) -> None:
    provider_options = None if parallel_options is None else {"parallel": parallel_options}
    request = SearchRequest.model_validate(
        {
            "query": "q",
            "mode": mode,
            "extra_bundles": extra_bundles,
            "provider_options": provider_options,
        }
    )

    event = catalog_usage_event("parallel", UsageOperation.SEARCH, AuthMode.KEYED, request, _AT)

    assert event is not None
    assert (event.units, event.unit_kind, event.display_unit) == (
        Decimal(expected),
        UnitKind.USD,
        "USD",
    )
    assert event.metadata["estimated"] is True
    assert usage_cost(event) == _estimated(expected)


def test_catalog_event_prices_parallel_extract_per_url() -> None:
    request = FetchRequest(url="https://example.com/", url_count=3)

    event = catalog_usage_event("parallel", UsageOperation.FETCH, AuthMode.KEYED, request, _AT)

    assert event is not None
    assert (event.units, event.unit_kind) == (Decimal("0.003"), UnitKind.USD)
    assert usage_cost(event) == _estimated("0.003")


def test_catalog_event_for_parallel_without_a_request_uses_the_standard_cost() -> None:
    event = catalog_usage_event("parallel", UsageOperation.SEARCH, AuthMode.KEYED, None, _AT)

    assert event is not None
    assert (event.units, event.unit_kind) == (Decimal("0.005"), UnitKind.USD)


def test_catalog_event_for_an_unknown_provider_is_none() -> None:
    request = SearchRequest(query="q", limit=10)

    assert (
        catalog_usage_event("mystery", UsageOperation.SEARCH, AuthMode.KEYED, request, _AT) is None
    )


@pytest.mark.parametrize("provider", ["tavily", "firecrawl", "parallel", "keenable"])
def test_catalog_event_for_an_unpriced_keyless_rail_is_none(provider: str) -> None:
    request = SearchRequest(query="q", limit=10)

    assert (
        catalog_usage_event(provider, UsageOperation.SEARCH, AuthMode.KEYLESS, request, _AT) is None
    )


def test_catalog_event_without_a_native_unit_is_none() -> None:
    assert catalog_usage_event("tinyfish", UsageOperation.SEARCH, AuthMode.KEYED, None, _AT) is None


def test_catalog_event_for_a_cost_estimate_operation_is_none() -> None:
    assert (
        catalog_usage_event("firecrawl", UsageOperation.COST_ESTIMATE, AuthMode.KEYED, None, _AT)
        is None
    )


def test_scrapecreators_decimal_estimates_and_actual_vs_estimated_usd() -> None:
    from pydantic import AnyHttpUrl

    from polyweb.configuration.provider_limits import scrapecreators_price_profile
    from polyweb.models.contracts import SearchResponse
    from polyweb.models.provider_options import (
        FetchProviderOptions,
        ScrapeCreatorsFetchOptions,
    )
    from polyweb.services.monitoring import resolve_response_usage

    # Default Freelance ($0.00188/cr) — always ESTIMATED (native credits authoritative)
    one_credit = _event("scrapecreators", "1", UnitKind.CREDIT)
    twenty_six = _event("scrapecreators", "26", UnitKind.CREDIT, operation=UsageOperation.FETCH)
    zero_credit = _event("scrapecreators", "0", UnitKind.CREDIT)
    assert usage_cost(one_credit) == _estimated("0.00188")
    assert usage_cost(twenty_six) == _estimated("0.04888")
    assert usage_cost(zero_credit) == _estimated("0.00000")

    # Business ($0.000994/cr) and explicit Enterprise pricing
    biz = scrapecreators_price_profile("business")
    ent = scrapecreators_price_profile("enterprise", enterprise_usd_per_credit="0.0005")
    ent_unknown = scrapecreators_price_profile("enterprise")
    assert usage_cost(one_credit, conversion_profile=biz) == _estimated("0.000994")
    assert usage_cost(twenty_six, conversion_profile=biz) == _estimated("0.025844")
    assert usage_cost(one_credit, conversion_profile=ent) == _estimated("0.0005")
    assert usage_cost(one_credit, conversion_profile=ent_unknown) is None
    assert usage_cost(zero_credit, conversion_profile=ent_unknown) == _estimated("0")
    stale_priced = one_credit.model_copy(update={"cost_usd": Decimal("0.00188")})
    assert usage_cost(stale_priced, conversion_profile=ent_unknown) is None

    # Reported actual USD remains REPORTED, contrasting with ScrapeCreators ESTIMATED USD
    actual_usd = usage_cost(_event("exa", "0.00188", UnitKind.USD))
    est_usd = usage_cost(one_credit)
    assert actual_usd is not None and actual_usd.source is CostSource.REPORTED
    assert est_usd is not None and est_usd.source is CostSource.ESTIMATED
    assert actual_usd.usd == est_usd.usd

    # Catalog fallback and CREDIT usage_gap stay in CREDIT units (never mispriced as USD)
    ig_req = FetchRequest(
        url=AnyHttpUrl("https://www.instagram.com/p/ABC123/"),
        provider_options=FetchProviderOptions(
            scrapecreators=ScrapeCreatorsFetchOptions(resource="comments", include_replies=True)
        ),
    )
    fallback = catalog_usage_event(
        "scrapecreators", UsageOperation.FETCH, AuthMode.KEYED, ig_req, _AT
    )
    assert fallback is not None
    assert (fallback.units, fallback.unit_kind, fallback.display_unit) == (
        Decimal("15"),
        UnitKind.CREDIT,
        "credits",
    )
    assert usage_cost(fallback) == _estimated("0.02820")

    gap_resp = SearchResponse(
        query="q",
        provider="scrapecreators",
        results=[],
        total_results=0,
        usage=None,
        usage_gap={
            "reason": "missing-credits-charged",
            "estimated": True,
            "units": 25,
            "currency": "CREDIT",
        },
    )
    resolved_event, resolved_cost = resolve_response_usage(gap_resp, auth_mode=AuthMode.KEYED)
    assert resolved_event is not None
    assert resolved_event.unit_kind is UnitKind.CREDIT
    assert resolved_event.units == Decimal("25")
    assert resolved_cost == _estimated("0.04700")


@pytest.mark.parametrize(
    ("provider", "kind", "cost_usd", "mode", "expected"),
    [
        ("tavily", UnitKind.CREDIT, Decimal("0.008"), AuthMode.KEYED, Decimal("0.008")),
        ("tavily", UnitKind.CREDIT, Decimal("0"), AuthMode.KEYED, None),
        ("tavily", UnitKind.CREDIT, None, AuthMode.KEYED, None),
        ("exa", UnitKind.USD, Decimal("0.004"), AuthMode.KEYED, Decimal("0.004")),
        ("exa", UnitKind.USD, Decimal("0"), AuthMode.KEYED, None),
        ("exa", UnitKind.USD, None, AuthMode.KEYED, None),
        ("custom", UnitKind.REQUEST, Decimal("0"), AuthMode.KEYED, None),
        ("tavily", UnitKind.CREDIT, Decimal("0.008"), AuthMode.KEYLESS, None),
    ],
)
def test_zero_unit_failure_only_prices_positive_keyed_cost_usd(
    provider: str,
    kind: UnitKind,
    cost_usd: Decimal | None,
    mode: AuthMode,
    expected: Decimal | None,
) -> None:
    ev = UsageEvent(
        provider=provider,
        operation=UsageOperation.SEARCH,
        units=Decimal("0"),
        unit_kind=kind,
        cost_usd=cost_usd,
        observed_at=_AT,
        status=UsageStatus.FAILURE,
    )
    got = usage_cost(ev, auth_mode=mode)
    assert (None if got is None else got.usd) == expected
