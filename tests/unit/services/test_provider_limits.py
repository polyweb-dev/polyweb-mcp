from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from polyweb.models.contracts import UnitKind
from polyweb.models.provider_limits import (
    AuthMode,
    BudgetBlock,
    Confidence,
    CRDGrantsSummary,
    LimitOperation,
    NativePool,
    ProviderLimitRecord,
    RateBlock,
    RateScope,
    RateWindow,
    RateWindowName,
    ResetRule,
    TierBalance,
)
from polyweb.services.provider_limits import _detail, _with_scoped_observations

IDENTITIES = {"cred:1": ("cred:1", {0})}


def test_newer_scoped_balance_supersedes_old_catalog_without_double_counting() -> None:
    now = datetime(2026, 1, 1, tzinfo=UTC)
    base = NativePool(
        pool_id="vendor:keyed:usd",
        provider="vendor",
        auth_mode=AuthMode.KEYED,
        native_unit=UnitKind.USD,
        remaining=Decimal("100"),
        observed_at=now,
    )
    scoped = base.model_copy(
        update={
            "pool_id": "vendor:keyed:usd#cred:1",
            "remaining": Decimal("20"),
            "observed_at": now + timedelta(seconds=1),
        }
    )
    pools = {base.pool_id: base, scoped.pool_id: scoped}

    assert _with_scoped_observations(pools, IDENTITIES)[base.pool_id].remaining == Decimal("20")
    assert pools[base.pool_id].remaining == Decimal("100")


def test_newer_catalog_balance_is_not_replaced() -> None:
    now = datetime(2026, 1, 1, tzinfo=UTC)
    base = NativePool(
        pool_id="vendor:keyed:usd",
        provider="vendor",
        auth_mode=AuthMode.KEYED,
        native_unit=UnitKind.USD,
        remaining=Decimal("100"),
        observed_at=now,
    )
    scoped = base.model_copy(
        update={
            "pool_id": "vendor:keyed:usd#cred:1",
            "remaining": Decimal("20"),
            "observed_at": now - timedelta(seconds=1),
        }
    )

    assert _with_scoped_observations({base.pool_id: base, scoped.pool_id: scoped}, IDENTITIES)[
        base.pool_id
    ].remaining == Decimal("100")


def test_manual_catalog_anchor_is_not_replaced_by_newer_scoped_balance() -> None:
    now = datetime(2026, 1, 1, tzinfo=UTC)
    base = NativePool(
        pool_id="vendor:keyed:usd",
        provider="vendor",
        auth_mode=AuthMode.KEYED,
        native_unit=UnitKind.USD,
        remaining=Decimal("100"),
        observed_at=now,
        manual_anchor=True,
    )
    scoped = base.model_copy(
        update={
            "pool_id": "vendor:keyed:usd#cred:1",
            "remaining": Decimal("20"),
            "observed_at": now + timedelta(seconds=1),
            "manual_anchor": False,
        }
    )

    assert _with_scoped_observations({base.pool_id: base, scoped.pool_id: scoped}, IDENTITIES)[
        base.pool_id
    ].remaining == Decimal("100")


def test_projection_deduplicates_current_identity_and_excludes_stale_generations() -> None:
    now = datetime(2026, 1, 1, tzinfo=UTC)
    old = NativePool(
        pool_id="vendor:keyed:usd#cred:1",
        provider="vendor",
        auth_mode=AuthMode.KEYED,
        native_unit=UnitKind.USD,
        remaining=Decimal("10"),
        observed_at=now,
        credential_generation=1,
    )
    assigned = old.model_copy(
        update={
            "pool_id": "vendor:keyed:usd#pool:1",
            "remaining": Decimal("9"),
            "observed_at": now + timedelta(seconds=1),
        }
    )
    deleted = old.model_copy(update={"pool_id": "vendor:keyed:usd#cred:deleted"})
    pools = {p.pool_id: p for p in (old, assigned, deleted)}
    identities = {"cred:1": ("pool:1", {1}), "pool:1": ("pool:1", {1})}
    assert _with_scoped_observations(pools, identities)["vendor:keyed:usd"].remaining == Decimal(
        "9"
    )
    rotated = {"cred:1": ("pool:1", {2}), "pool:1": ("pool:1", {2})}
    assert "vendor:keyed:usd" not in _with_scoped_observations(pools, rotated)
    assert "vendor:keyed:usd" not in _with_scoped_observations(pools, {})


def test_detail_returns_none_when_record_is_missing() -> None:
    assert _detail(None, {}, [], None) is None


def test_detail_projects_observed_pool_cooldown_and_provider_notes() -> None:
    now = datetime(2026, 4, 10, 12, 0, tzinfo=UTC)
    reset_at = now + timedelta(days=5)
    pool = NativePool(
        pool_id="firecrawl:keyed:credits",
        provider="firecrawl",
        auth_mode=AuthMode.KEYED,
        native_unit=UnitKind.CREDIT,
        remaining=Decimal("420"),
        allowance=Decimal("500"),
        actual_spend_usd=Decimal("1.25"),
        source="vendor_api",
        confidence=Confidence.AUTHORITATIVE,
        reset_at=reset_at,
        observed_at=now - timedelta(minutes=2),
        stale=True,
    )
    record = ProviderLimitRecord(
        provider="firecrawl",
        operation=LimitOperation.FETCH,
        auth_mode=AuthMode.KEYED,
        supported=True,
        transport_available=True,
        native_unit=UnitKind.CREDIT,
        native_pool_id=pool.pool_id,
        plan_name="Hobby",
        usage_url="https://firecrawl.dev/usage",
        budget=BudgetBlock(usd_per_call=Decimal("0.008")),
    )
    tier = TierBalance(
        pool_id=pool.pool_id,
        tier="paid",
        native_unit=UnitKind.CREDIT,
        native_remaining=Decimal("420"),
        reset_rule=ResetRule.MONTHLY_FIRST,
    )
    cooldown_window = RateWindow(
        bucket_id="firecrawl:rpm",
        limit=Decimal("20"),
        window=RateWindowName.MINUTE,
        scope=RateScope.KEY,
        source="vendor_retry_after",
        reset_at=now + timedelta(seconds=17),
    )

    detail = _detail(
        record,
        {pool.pool_id: pool},
        [tier],
        None,
        rate_windows=[cooldown_window],
        now=now,
    )

    assert detail is not None
    assert detail.plan_name == "Hobby"
    assert detail.native_unit is UnitKind.CREDIT
    assert detail.native_balance == Decimal("420")
    assert detail.native_allowance == Decimal("500")
    assert detail.usd_per_call == Decimal("0.008")
    assert detail.actual_spend_usd == Decimal("1.25")
    assert detail.reset_at == reset_at
    assert detail.reset_rule is ResetRule.MONTHLY_FIRST
    assert detail.usage_url == "https://firecrawl.dev/usage"
    assert detail.source == "vendor_api"
    assert detail.confidence is Confidence.AUTHORITATIVE
    assert detail.last_sync_at == now - timedelta(minutes=2)
    assert detail.stale is True
    assert detail.crd_split_note is not None
    assert detail.rate_windows == [cooldown_window]
    assert detail.retry_after_seconds == 17
    assert detail.tier_split_known is True
    assert detail.aggregate_pool_id == pool.pool_id

    # An invalid_or_usage cooldown must never leak into ProviderLimitDetail.retry_after_seconds.
    invalid_cooldown = RateWindow(
        bucket_id="tinyfish:keyed:invalid_or_usage:requests",
        limit=Decimal("60"),
        window=RateWindowName.MINUTE,
        scope=RateScope.ORG,
        source="vendor_retry_after",
        reset_at=now + timedelta(seconds=60),
        kind="invalid_or_usage",
    )
    isolated = _detail(
        record, {pool.pool_id: pool}, [tier], None, rate_windows=[invalid_cooldown], now=now
    )
    mixed = _detail(
        record,
        {pool.pool_id: pool},
        [tier],
        None,
        rate_windows=[cooldown_window, invalid_cooldown],
        now=now,
    )
    assert isolated is not None and isolated.retry_after_seconds is None
    assert mixed is not None and mixed.retry_after_seconds == 17


def test_detail_falls_back_to_catalog_defaults_when_pool_and_overrides_absent() -> None:
    catalog_window = RateWindow(
        bucket_id="exa:rpm",
        limit=Decimal("60"),
        window=RateWindowName.MINUTE,
        scope=RateScope.KEY,
    )
    with_rate = ProviderLimitRecord(
        provider="exa",
        operation=LimitOperation.SEARCH,
        auth_mode=AuthMode.KEYED,
        supported=True,
        transport_available=True,
        native_unit=UnitKind.USD,
        native_pool_id="exa:keyed:usd",
        rate=RateBlock(windows=[catalog_window]),
    )
    unknown_tier = TierBalance(
        pool_id="exa:other",
        tier="unknown",
        native_unit=UnitKind.USD,
        native_remaining=None,
    )
    grants = CRDGrantsSummary(
        provider="exa",
        auth_mode=AuthMode.KEYED,
        period_start=date(2026, 4, 1),
        period_end=date(2026, 4, 30),
        search_granted_crd=Decimal("100"),
    )

    detail_with_grants = _detail(with_rate, {}, [unknown_tier], grants)
    assert detail_with_grants is not None
    assert detail_with_grants.native_balance is None
    assert detail_with_grants.native_allowance is None
    assert detail_with_grants.usd_per_call is None
    assert detail_with_grants.actual_spend_usd is None
    assert detail_with_grants.reset_at is None
    assert detail_with_grants.reset_rule is ResetRule.UNKNOWN
    assert detail_with_grants.source == "catalog"
    assert detail_with_grants.confidence is Confidence.UNKNOWN
    assert detail_with_grants.last_sync_at is None
    assert detail_with_grants.stale is False
    assert detail_with_grants.crd_split_note is None
    assert detail_with_grants.rate_windows == [catalog_window]
    assert detail_with_grants.retry_after_seconds is None
    assert detail_with_grants.tier_split_known is True

    without_rate = with_rate.model_copy(update={"rate": None, "native_pool_id": None})
    detail_plain = _detail(without_rate, {}, [unknown_tier], None)
    assert detail_plain is not None
    assert detail_plain.rate_windows == []
    assert detail_plain.tier_split_known is False
    assert detail_plain.aggregate_pool_id is None


def test_parallel_local_estimated_zero_admits_while_vendor_402_denies() -> None:
    from polyweb.configuration.provider_limits import (
        provider_limit_defaults,
        provider_tier_defaults,
    )
    from polyweb.persistence.fast_capacity import NativePrecheckInputs
    from polyweb.services.provider_limits import _FUNDS_DENIED, _FUNDS_OK, ProviderLimitsService

    service = ProviderLimitsService(
        None, records=provider_limit_defaults(), tier_defaults=provider_tier_defaults()
    )
    record = next(
        r
        for r in provider_limit_defaults()
        if r.provider == "parallel"
        and r.auth_mode is AuthMode.KEYED
        and r.operation is LimitOperation.SEARCH
    )
    now = datetime(2026, 4, 10, 12, 0, tzinfo=UTC)
    inputs = NativePrecheckInputs(
        now=now,
        scoped_pool=None,
        daily_pool=None,
        base_daily_pool=None,
        grants=None,
        observations=(),
        window_used={},
    )
    estimated_zero = NativePool(
        pool_id="parallel:keyed:usd",
        provider="parallel",
        auth_mode=AuthMode.KEYED,
        native_unit=UnitKind.USD,
        remaining=Decimal("0"),
        allowance=Decimal("5"),
        source="local_ledger",
        confidence=Confidence.ESTIMATED,
    )
    vendor_402 = estimated_zero.model_copy(
        update={"source": "vendor_402", "confidence": Confidence.OBSERVED}
    )

    assert service._funds_decision_from_snapshot(
        record, request=None, pool_id=None, active_pool=estimated_zero, inputs=inputs
    ) == (_FUNDS_OK, [])
    assert service._funds_decision_from_snapshot(
        record, request=None, pool_id=None, active_pool=vendor_402, inputs=inputs
    ) == (_FUNDS_DENIED, ["funds_exhausted"])

    you_keyed_search = next(
        r
        for r in provider_limit_defaults()
        if r.provider == "you"
        and r.auth_mode is AuthMode.KEYED
        and r.operation is LimitOperation.SEARCH
    )
    assert service._daily_pool_id(you_keyed_search) is None
    assert "you:keyless:free" not in {pool.pool_id for pool in service._declared_pools()}
