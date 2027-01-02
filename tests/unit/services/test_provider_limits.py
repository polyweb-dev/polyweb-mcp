from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any, cast
from uuid import UUID, uuid4

import pytest

from polyweb.configuration.provider_limits import provider_limit_defaults
from polyweb.models.contracts import UnitKind
from polyweb.models.provider_limits import (
    AuthMode,
    BudgetBlock,
    Confidence,
    CRDGrantsSummary,
    LimitCallContext,
    LimitDeniedError,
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
from polyweb.persistence.fast_capacity import NativeCapacitySpec, NativePrecheckInputs
from polyweb.services.provider_limits import (
    _KEENABLE_AUTH_MODE_CACHE_LIMIT,
    ProviderLimitsService,
    _detail,
    _funds_detail,
    _with_scoped_observations,
)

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


async def test_keenable_per_credential_rails_stay_independent_and_preserve_legacy_fallback() -> (
    None
):
    """POLYWEBMCP-32: per-credential Keenable rails never flip one another across views or specs."""

    now = datetime(2026, 3, 10, 12, 0, tzinfo=UTC)
    records = [r for r in provider_limit_defaults() if r.provider == "keenable"]
    svc = ProviderLimitsService(None, records=records, tier_defaults={}, clock=lambda: now)
    keyed_id, keyless_id = uuid4(), uuid4()

    svc.apply_keenable_auth_mode(AuthMode.KEYLESS)
    assert svc.keenable_auth_mode() is AuthMode.KEYLESS
    assert (await svc.provider_view("keenable")).active_auth_mode is AuthMode.KEYLESS
    svc.apply_keenable_auth_mode(AuthMode.KEYED)
    assert (await svc.provider_view("keenable")).active_auth_mode is AuthMode.KEYED

    svc.apply_keenable_auth_mode(AuthMode.KEYED, credential_id=keyed_id)
    svc.apply_keenable_auth_mode(AuthMode.KEYLESS, credential_id=keyless_id)
    assert (svc.keenable_auth_mode(keyed_id), svc.keenable_auth_mode(keyless_id)) == (
        AuthMode.KEYED,
        AuthMode.KEYLESS,
    )
    assert (await svc.provider_view("keenable")).active_auth_mode is AuthMode.KEYED
    assert (
        await svc.provider_view("keenable", credential_id=keyless_id)
    ).active_auth_mode is AuthMode.KEYLESS

    def _spec(op: LimitOperation, mode: AuthMode, cid: UUID) -> NativeCapacitySpec:
        return svc.build_native_capacity_spec(
            LimitCallContext(
                provider="keenable",
                operation=op,
                auth_mode=mode,
                attempt_id=f"s-{op.value}-{cid}",
                requested_at=now,
                credential_id=cid,
            )
        )

    k_spec = _spec(LimitOperation.SEARCH, AuthMode.KEYLESS, keyed_id)
    assert (k_spec.auth_mode, k_spec.scoped_pool_id) == (
        AuthMode.KEYED,
        f"keenable:keyed:request#cred:{keyed_id}",
    )
    assert [(w.bucket_id, w.window, w.limit) for w in k_spec.rate_windows] == [
        (f"keenable:keyed:requests#cred:{keyed_id}", RateWindowName.SECOND, Decimal("10"))
    ]
    for op in (LimitOperation.SEARCH, LimitOperation.FETCH):
        kl_spec = _spec(op, AuthMode.KEYED, keyless_id)
        bucket = f"keenable:keyless:{op.value}:requests#cred:{keyless_id}"
        assert (kl_spec.auth_mode, kl_spec.scoped_pool_id) == (AuthMode.KEYLESS, None)
        assert [(w.bucket_id, w.window, w.limit) for w in kl_spec.rate_windows] == [
            (bucket, RateWindowName.SECOND, Decimal("10")),
            (bucket, RateWindowName.HOUR, Decimal("1000")),
        ]

    svc.clear_keenable_auth_mode(keyed_id)
    assert svc.keenable_auth_mode(keyed_id) is None
    assert (await svc.provider_view("keenable")).active_auth_mode is AuthMode.KEYLESS


def test_keenable_credential_auth_modes_lru_bounded() -> None:
    """POLYWEBMCP-32: per-credential Keenable rail map is LRU-bounded without unbounded growth."""

    records = [r for r in provider_limit_defaults() if r.provider == "keenable"]
    svc = ProviderLimitsService(None, records=records, tier_defaults={})
    hot_id, cold_id = uuid4(), uuid4()
    svc.apply_keenable_auth_mode(AuthMode.KEYED, credential_id=hot_id)
    svc.apply_keenable_auth_mode(AuthMode.KEYED, credential_id=cold_id)
    for _ in range(_KEENABLE_AUTH_MODE_CACHE_LIMIT - 2):
        svc.apply_keenable_auth_mode(AuthMode.KEYLESS, credential_id=uuid4())

    # Reading hot_id refreshes its LRU position so cold_id is evicted first.
    assert svc.keenable_auth_mode(hot_id) is AuthMode.KEYED
    svc.apply_keenable_auth_mode(AuthMode.KEYLESS, credential_id=uuid4())
    assert len(svc._keenable_credential_auth_modes) == _KEENABLE_AUTH_MODE_CACHE_LIMIT
    assert svc.keenable_auth_mode(cold_id) is None
    assert svc.keenable_auth_mode(hot_id) is AuthMode.KEYED

    for _ in range(_KEENABLE_AUTH_MODE_CACHE_LIMIT):
        svc.apply_keenable_auth_mode(AuthMode.KEYLESS, credential_id=uuid4())
    assert len(svc._keenable_credential_auth_modes) == _KEENABLE_AUTH_MODE_CACHE_LIMIT


class _StubFundsRepo:
    def __init__(self, pool: NativePool | None, grants: CRDGrantsSummary) -> None:
        self._pool, self._grants = pool, grants

    @asynccontextmanager
    async def session(self) -> Any:
        yield None

    async def get_pool(self, pool_id: str, *, session: Any = None) -> NativePool | None:
        del pool_id, session
        return self._pool

    async def grants(
        self, provider: str, auth_mode: AuthMode, *, now: datetime, session: Any = None
    ) -> CRDGrantsSummary:
        del provider, auth_mode, now, session
        return self._grants

    async def record_event(self, event: Any) -> None:
        del event

    async def list_observations(self, *args: Any, **kwargs: Any) -> list[Any]:
        del args, kwargs
        return []

    async def count_attempts(self, *args: Any, **kwargs: Any) -> Decimal:
        del args, kwargs
        return Decimal("0")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "pool",
    [
        None,
        NativePool(
            pool_id="exa:keyed",
            provider="exa",
            auth_mode=AuthMode.KEYED,
            native_unit=UnitKind.USD,
            allowance=None,
            remaining=None,
            confidence=Confidence.UNKNOWN,
        ),
        NativePool(
            pool_id="exa:keyed",
            provider="exa",
            auth_mode=AuthMode.KEYED,
            native_unit=UnitKind.USD,
            allowance=Decimal("50"),
            remaining=Decimal("40"),
            confidence=Confidence.AUTHORITATIVE,
        ),
    ],
    ids=["no_pool", "declared_unfunded_pool", "funded_pool_grant_binds"],
)
async def test_async_admission_funds_denial_includes_budget_context(
    pool: NativePool | None,
) -> None:
    now = datetime(2026, 4, 10, 12, 0, tzinfo=UTC)
    grants = CRDGrantsSummary(
        provider="exa",
        auth_mode=AuthMode.KEYED,
        period_start=date(2026, 4, 1),
        period_end=date(2026, 4, 30),
        period="month",
        search_granted_crd=Decimal("100"),
        search_consumed_crd=Decimal("100"),
    )
    records = [r for r in provider_limit_defaults() if r.provider == "exa"]
    svc = ProviderLimitsService(
        cast(Any, _StubFundsRepo(pool, grants)),
        records=records,
        tier_defaults={},
        clock=lambda: now,
    )
    ctx = LimitCallContext(
        provider="exa",
        operation=LimitOperation.SEARCH,
        auth_mode=AuthMode.KEYED,
        attempt_id="async-budget-ctx",
        requested_at=now,
    )
    with pytest.raises(LimitDeniedError) as exc_info:
        await svc._admission_candidate(ctx)
    details = exc_info.value.error.details
    sync_res = svc.build_native_capacity_spec(ctx).evaluate(
        NativePrecheckInputs(
            now=now,
            scoped_pool=pool,
            daily_pool=None,
            base_daily_pool=None,
            grants=grants,
            observations=(),
            window_used={},
        )
    )
    assert sync_res.denial is not None
    assert details == sync_res.denial.error.details
    assert details["rate_denied"] is False
    assert (details["cap_usd"], details["remaining_usd"], details["window"]) == (
        "0.1",
        "0",
        "month",
    )
    assert details["reset_at"] == "2026-05-01T00:00:00+00:00"


@pytest.mark.asyncio
async def test_funds_detail_pool_bound_and_missing_operation_grant() -> None:
    now = datetime(2026, 4, 10, 12, 0, tzinfo=UTC)
    reset_at = datetime(2026, 5, 1, 0, 0, tzinfo=UTC)
    exa_records = [r for r in provider_limit_defaults() if r.provider == "exa"]
    exa_fetch = next(r for r in exa_records if r.operation is LimitOperation.FETCH)
    search_only_grant = CRDGrantsSummary(
        provider="exa",
        auth_mode=AuthMode.KEYED,
        period_start=date(2026, 4, 1),
        period_end=date(2026, 4, 30),
        period="month",
        search_granted_crd=Decimal("100"),
        search_consumed_crd=Decimal("0"),
    )
    assert _funds_detail(exa_fetch, search_only_grant, None, ["funds_exhausted"], False) == {
        "rate_denied": False
    }

    exhausted_pool = NativePool(
        pool_id="exa:keyed",
        provider="exa",
        auth_mode=AuthMode.KEYED,
        native_unit=UnitKind.USD,
        allowance=Decimal("50"),
        remaining=Decimal("0"),
        reset_at=reset_at,
        confidence=Confidence.AUTHORITATIVE,
    )
    svc = ProviderLimitsService(
        cast(Any, _StubFundsRepo(exhausted_pool, search_only_grant)),
        records=exa_records,
        tier_defaults={},
        clock=lambda: now,
    )
    ctx = LimitCallContext(
        provider="exa",
        operation=LimitOperation.SEARCH,
        auth_mode=AuthMode.KEYED,
        attempt_id="pool-bound-ctx",
        requested_at=now,
    )
    with pytest.raises(LimitDeniedError) as exc_info:
        await svc._admission_candidate(ctx)
    sync_res = svc.build_native_capacity_spec(ctx).evaluate(
        NativePrecheckInputs(
            now=now,
            scoped_pool=exhausted_pool,
            daily_pool=None,
            base_daily_pool=None,
            grants=search_only_grant,
            observations=(),
            window_used={},
        )
    )
    assert sync_res.denial is not None
    assert exc_info.value.error.details == sync_res.denial.error.details
    assert exc_info.value.error.details == {
        "origin": "local",
        "refusal": "funds",
        "operation": "search",
        "reasons": ["funds_exhausted"],
        "rate_denied": False,
        "cap_usd": "50",
        "remaining_usd": "0",
        "reset_at": "2026-05-01T00:00:00+00:00",
    }

    tavily_search = next(
        r
        for r in provider_limit_defaults()
        if r.provider == "tavily" and r.operation is LimitOperation.SEARCH
    )
    tavily_pool = NativePool(
        pool_id="tavily:keyed",
        provider="tavily",
        auth_mode=AuthMode.KEYED,
        native_unit=UnitKind.CREDIT,
        allowance=Decimal("1000"),
        remaining=Decimal("0"),
        reset_at=reset_at,
        source="vendor_402",
        confidence=Confidence.AUTHORITATIVE,
    )
    tavily_grant = search_only_grant.model_copy(
        update={"provider": "tavily", "search_consumed_crd": Decimal("100")}
    )
    for reason in ("credits_exhausted", "key_cap_exhausted"):
        assert _funds_detail(tavily_search, tavily_grant, tavily_pool, [reason], False) == {
            "rate_denied": False,
            "cap_usd": "8",
            "remaining_usd": "0",
            "reset_at": "2026-05-01T00:00:00+00:00",
        }


def test_gap_native_handles_usd_credit_and_invalid_payloads() -> None:
    from polyweb.models.contracts import SearchResponse
    from polyweb.services.provider_limits import _gap_native

    def _resp(gap: Any) -> SearchResponse:
        return SearchResponse(query="q", provider="scrapecreators", results=[], usage_gap=gap)

    assert _gap_native(_resp({"units": Decimal("15"), "currency": "CREDIT"}), UnitKind.CREDIT) == (
        Decimal("15")
    )
    assert _gap_native(_resp({"units": "0.005"}), UnitKind.USD) == Decimal("0.005")
    assert _gap_native(_resp({"units": "0.005", "currency": "usd"}), UnitKind.USD) == Decimal(
        "0.005"
    )
    assert _gap_native(_resp({"units": "15"}), UnitKind.CREDIT) is None
    assert _gap_native(_resp({"units": "15", "currency": "USD"}), UnitKind.CREDIT) is None
    assert _gap_native(_resp({"units": "15", "currency": "CREDIT"}), UnitKind.USD) is None
    for bad in (None, True, -1, "NaN", "not-a-number"):
        assert _gap_native(_resp({"units": bad, "currency": "CREDIT"}), UnitKind.CREDIT) is None
    assert _gap_native(_resp(None), UnitKind.CREDIT) is None
