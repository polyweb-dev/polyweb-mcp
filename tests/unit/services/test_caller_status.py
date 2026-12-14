"""Unit tests for caller budget/health classification and breaker snapshots."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest

from polyweb.configuration.provider_config import ProviderConfig
from polyweb.infrastructure.resilience import (
    BreakerSnapshot,
    ProviderOperationError,
    ResilientRunner,
)
from polyweb.models.caller_status import (
    CallerProviderHealthEntry,
    ProviderBudgetEntry,
    ProviderQuotaBalance,
)
from polyweb.models.contracts import (
    BreakerState,
    HealthStatus,
    ProviderHealth,
    QuotaSnapshot,
    QuotaSource,
    UnitKind,
)
from polyweb.models.credentials import CredentialOperation
from polyweb.models.provider_limits import (
    AuthMode,
    Confidence,
    LimitOperation,
    NativePool,
    RateAdmission,
    RateDenial,
    RateWindowName,
    TierBalance,
)
from polyweb.services.caller_status import (
    HealthSignals,
    _Reader,
    aggregate_provider_health,
    classify_binding_health,
    window_reset_at,
)
from polyweb.services.provider_limits import ProviderLimitsService

NOW = datetime(2026, 3, 18, 12, 30, tzinfo=UTC)


def _entry(**overrides) -> ProviderBudgetEntry:
    base = {
        "provider": "you",
        "binding_id": uuid4(),
        "route_label": "primary",
        "operations": (CredentialOperation.SEARCH, CredentialOperation.FETCH),
    }
    base.update(overrides)
    return ProviderBudgetEntry(**base)


@pytest.mark.parametrize(
    ("instant", "period", "expected"),
    [
        (datetime(2026, 3, 18, 12, 30, tzinfo=UTC), "day", datetime(2026, 3, 19, tzinfo=UTC)),
        (datetime(2026, 3, 18, 12, 30, tzinfo=UTC), "week", datetime(2026, 3, 23, tzinfo=UTC)),
        (datetime(2026, 12, 31, 23, 59, tzinfo=UTC), "month", datetime(2027, 1, 1, tzinfo=UTC)),
        (datetime(2024, 2, 28, 10, 0, tzinfo=UTC), "month", datetime(2024, 3, 1, tzinfo=UTC)),
    ],
)
def test_window_reset_at(instant, period, expected):
    assert window_reset_at(instant, period) == expected


@pytest.mark.parametrize(
    ("entry_kw", "sig_kw", "status", "routable", "reason", "cb", "retry", "reset_at"),
    [
        (
            {},
            {"system_enabled": False},
            "unavailable",
            False,
            "provider_disabled",
            BreakerState.CLOSED,
            None,
            None,
        ),
        (
            {"operations": ()},
            {},
            "unavailable",
            False,
            "provider_disabled",
            BreakerState.CLOSED,
            None,
            None,
        ),
        (
            {
                "cap_usd": Decimal("5"),
                "remaining_usd": Decimal("0"),
                "reset_at": NOW + timedelta(seconds=90),
                "exhausted": True,
            },
            {"budget_exhausted": True},
            "exhausted",
            False,
            "budget_exhausted",
            BreakerState.CLOSED,
            90,
            NOW + timedelta(seconds=90),
        ),
        (
            {
                "exhausted": True,
                "provider_quota": ProviderQuotaBalance(
                    exhausted=True, reset_at=NOW + timedelta(seconds=120)
                ),
            },
            {},
            "exhausted",
            False,
            "quota_exhausted",
            BreakerState.CLOSED,
            120,
            NOW + timedelta(seconds=120),
        ),
        (
            {},
            {"breaker": BreakerSnapshot("open", 5, 45, None)},
            "unavailable",
            False,
            "circuit_open",
            BreakerState.OPEN,
            45,
            NOW + timedelta(seconds=45),
        ),
        (
            {},
            {
                "breaker": BreakerSnapshot("closed", 0, None, 20),
                "rate": (35, NOW + timedelta(seconds=35)),
            },
            "rate_limited",
            False,
            "rate_limited",
            BreakerState.CLOSED,
            35,
            NOW + timedelta(seconds=35),
        ),
        (
            {},
            {
                "breaker": BreakerSnapshot("closed", 0, None, 60),
                "rate": (15, NOW + timedelta(seconds=15)),
            },
            "rate_limited",
            False,
            "rate_limited",
            BreakerState.CLOSED,
            60,
            NOW + timedelta(seconds=60),
        ),
        (
            {},
            {
                "rate": (45, NOW + timedelta(seconds=45)),
                "rate_partial": True,
            },
            "degraded",
            True,
            "partial_rate_limited",
            BreakerState.CLOSED,
            45,
            NOW + timedelta(seconds=45),
        ),
        (
            {},
            {
                "health": (
                    ProviderHealth(provider="you", status=HealthStatus.UNAVAILABLE, checked_at=NOW),
                    None,
                    NOW,
                )
            },
            "unavailable",
            False,
            "provider_unavailable",
            BreakerState.CLOSED,
            None,
            None,
        ),
        (
            {},
            {"breaker": BreakerSnapshot("half_open", 5, None, None)},
            "degraded",
            True,
            "circuit_half_open",
            BreakerState.HALF_OPEN,
            None,
            None,
        ),
        (
            {},
            {"breaker": BreakerSnapshot("closed", 2, None, None)},
            "degraded",
            True,
            "recent_failures",
            BreakerState.CLOSED,
            None,
            None,
        ),
        (
            {},
            {
                "health": (
                    ProviderHealth(provider="you", status=HealthStatus.HEALTHY, checked_at=NOW),
                    NOW,
                    None,
                )
            },
            "healthy",
            True,
            None,
            BreakerState.CLOSED,
            None,
            None,
        ),
        ({}, {}, "unknown", True, None, BreakerState.CLOSED, None, None),
    ],
)
def test_classify_binding_health(entry_kw, sig_kw, status, routable, reason, cb, retry, reset_at):
    result = classify_binding_health(_entry(**entry_kw), HealthSignals(now=NOW, **sig_kw))
    assert (
        result.status,
        result.routable,
        result.reason,
        result.circuit_state,
        result.retry_after_seconds,
        result.reset_at,
    ) == (
        status,
        routable,
        reason,
        cb,
        retry,
        reset_at,
    )


def test_aggregate_provider_health():
    unconf = aggregate_provider_health("you", ())
    assert (unconf.configured, unconf.status, unconf.routable, unconf.reason) == (
        False,
        "unconfigured",
        False,
        "unconfigured",
    )
    ok = CallerProviderHealthEntry(
        provider="you",
        configured=True,
        search_enabled=True,
        status="healthy",
        routable=True,
        last_success_at=NOW,
    )
    open_cb = CallerProviderHealthEntry(
        provider="you",
        configured=True,
        fetch_enabled=True,
        status="unavailable",
        routable=False,
        reason="circuit_open",
        circuit_state=BreakerState.OPEN,
        retry_after_seconds=45,
        last_error_at=NOW + timedelta(seconds=5),
    )
    rate_lim = CallerProviderHealthEntry(
        provider="you",
        configured=True,
        search_enabled=True,
        status="rate_limited",
        routable=False,
        reason="rate_limited",
        retry_after_seconds=12,
    )
    partial = aggregate_provider_health("you", [ok, open_cb])
    assert (
        partial.status,
        partial.routable,
        partial.reason,
        partial.search_enabled,
        partial.fetch_enabled,
    ) == (
        "degraded",
        True,
        "partial_degradation",
        True,
        True,
    )
    assert partial.last_success_at == NOW and partial.last_error_at == NOW + timedelta(seconds=5)
    all_blocked = aggregate_provider_health("you", [open_cb, rate_lim])
    assert (all_blocked.routable, all_blocked.status, all_blocked.retry_after_seconds) == (
        False,
        "rate_limited",
        12,
    )


@pytest.mark.asyncio
async def test_resilient_runner_breaker_snapshot():
    clock = [100.0]

    async def no_sleep(_seconds: float) -> None:
        return None

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/rl":
            return httpx.Response(429, headers={"Retry-After": "15"})
        return httpx.Response(503)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        runner = ResilientRunner(
            client,
            max_attempts=1,
            circuit_failure_threshold=2,
            circuit_cooldown=30.0,
            clock=lambda: clock[0],
            sleeper=no_sleep,
        )
        assert runner.breaker_snapshot("you") is None
        with pytest.raises(ProviderOperationError):
            await runner.run("you", lambda: client.get("https://api.example/search"))
        assert runner.breaker_snapshot("you") == BreakerSnapshot("closed", 1, None, None)
        with pytest.raises(ProviderOperationError):
            await runner.run("you", lambda: client.get("https://api.example/search"))
        assert runner.breaker_snapshot("you") == BreakerSnapshot("open", 0, 30, None)
        clock[0] += 31.0
        assert runner.breaker_snapshot("you") == BreakerSnapshot("half_open", 0, None, None)
        with pytest.raises(ProviderOperationError):
            await runner.run("brave", lambda: client.get("https://api.example/rl"))
        rl_snap = runner.breaker_snapshot("brave")
        assert rl_snap is not None and rl_snap.rate_limited_retry_after_seconds == 15


class _QuotaRepoStub:
    def __init__(self, snap: QuotaSnapshot | None = None, pool: NativePool | None = None) -> None:
        self._snap = snap
        self.limits = SimpleNamespace(get_pool=self._get_pool)
        self._pool = pool

    async def _get_pool(self, _pool_id: str) -> NativePool | None:
        return self._pool

    async def latest_quota(self, _provider: str, **_kwargs) -> QuotaSnapshot | None:
        return self._snap


def _snap(prov: str, source: QuotaSource, **kw) -> QuotaSnapshot:
    base = {"provider": prov, "source": source, "unit_kind": UnitKind.CREDIT, "observed_at": NOW}
    return QuotaSnapshot(**(base | kw))


def _pool(prov: str, **kw) -> NativePool:
    base = {
        "pool_id": f"{prov}:keyed:credits",
        "provider": prov,
        "auth_mode": AuthMode.KEYED,
        "native_unit": UnitKind.CREDIT,
        "allowance": Decimal("1000"),
        "remaining": Decimal("0"),
        "observed_at": NOW,
        "source": "vendor_api",
        "confidence": Confidence.OBSERVED,
    }
    return NativePool(**(base | kw))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("prov", "snap", "pool", "cfg", "exp_rem", "exp_allow", "exp_ex"),
    [
        (
            "firecrawl",
            _snap(
                "firecrawl",
                QuotaSource.AUTHORITATIVE,
                limit=Decimal("0"),
                remaining=Decimal("0"),
                reset_at=NOW + timedelta(days=5),
            ),
            None,
            ProviderConfig(),
            None,
            None,
            False,
        ),
        (
            "firecrawl",
            _snap("firecrawl", QuotaSource.AUTHORITATIVE, limit=None, remaining=Decimal("0")),
            None,
            ProviderConfig(),
            Decimal("0"),
            None,
            False,
        ),
        (
            "tavily",
            _snap(
                "tavily",
                QuotaSource.OBSERVED,
                limit=Decimal("1000"),
                remaining=Decimal("0"),
                reset_at=NOW - timedelta(seconds=1),
                observed_at=NOW - timedelta(days=5),
                metadata={"exhaustion": True, "vendor_402": True},
            ),
            None,
            ProviderConfig(),
            None,
            Decimal("1000"),
            False,
        ),
        (
            "keenable",
            None,
            _pool(
                "keenable",
                allowance=Decimal("500"),
                reset_at=None,
                observed_at=datetime(2026, 2, 15, tzinfo=UTC),
                source="vendor_402",
            ),
            ProviderConfig(),
            None,
            Decimal("500"),
            False,
        ),
        (
            "keenable",
            None,
            _pool(
                "keenable",
                allowance=Decimal("500"),
                reset_at=None,
                observed_at=datetime(2026, 3, 2, tzinfo=UTC),
                source="vendor_402",
            ),
            ProviderConfig(),
            Decimal("0"),
            Decimal("500"),
            True,
        ),
        (
            "tavily",
            None,
            _pool(
                "tavily",
                tiers=[
                    TierBalance(
                        pool_id="tavily:keyed:paygo",
                        tier="paid",
                        native_unit=UnitKind.CREDIT,
                        confidence=Confidence.OBSERVED,
                    )
                ],
            ),
            ProviderConfig(),
            Decimal("0"),
            Decimal("1000"),
            False,
        ),
        (
            "tavily",
            None,
            _pool("tavily", source="vendor_402"),
            ProviderConfig(tavily_paygo_enabled=True),
            Decimal("0"),
            Decimal("1000"),
            False,
        ),
        (
            "tavily",
            None,
            _pool(
                "tavily",
                tiers=[
                    TierBalance(
                        pool_id="tavily:keyed:plan",
                        tier="paid",
                        native_unit=UnitKind.CREDIT,
                        native_allowance=Decimal("1000"),
                        native_remaining=Decimal("400"),
                        confidence=Confidence.OBSERVED,
                    )
                ],
            ),
            ProviderConfig(tavily_paygo_enabled=True),
            Decimal("0"),
            Decimal("1000"),
            True,
        ),
    ],
)
async def test_reader_quota_exhaustion_parity(prov, snap, pool, cfg, exp_rem, exp_allow, exp_ex):
    cr = SimpleNamespace(id=uuid4(), provider_type=prov, auth_mode="keyed", generation=1)
    reader = _Reader(_QuotaRepoStub(snap, pool), ProviderLimitsService(None), None, NOW)
    quota = await reader._quota(cr, None, AuthMode.KEYED, cfg)
    assert (quota.remaining, quota.allowance, quota.exhausted) == (exp_rem, exp_allow, exp_ex)


@pytest.mark.asyncio
async def test_reader_rate_wait_partial_vs_full():
    cr = SimpleNamespace(id=uuid4(), provider_type="parallel", auth_mode="keyed", generation=1)
    ops = (CredentialOperation.SEARCH, CredentialOperation.FETCH)
    results: dict[LimitOperation, RateAdmission] = {}

    async def admit(ctx):
        return results[ctx.operation]

    lim = SimpleNamespace(rate_limits=SimpleNamespace(admit=admit))
    reader = _Reader(SimpleNamespace(), lim, None, NOW)
    ok = RateAdmission(
        admitted=True, provider="parallel", auth_mode=AuthMode.KEYED, attempt_id="status"
    )
    deny_45 = RateAdmission(
        admitted=False,
        provider="parallel",
        auth_mode=AuthMode.KEYED,
        attempt_id="status",
        retry_after_seconds=45,
        denials=[
            RateDenial(
                bucket_id="b1", window=RateWindowName.MINUTE, reset_at=NOW + timedelta(seconds=45)
            )
        ],
    )
    deny_20 = RateAdmission(
        admitted=False,
        provider="parallel",
        auth_mode=AuthMode.KEYED,
        attempt_id="status",
        retry_after_seconds=20,
        denials=[
            RateDenial(
                bucket_id="b2", window=RateWindowName.MINUTE, reset_at=NOW + timedelta(seconds=20)
            )
        ],
    )

    results = {LimitOperation.SEARCH: deny_45, LimitOperation.FETCH: ok}
    assert await reader._rate_wait(cr, AuthMode.KEYED, ops, None) == (
        (45, NOW + timedelta(seconds=45)),
        True,
    )

    results = {LimitOperation.SEARCH: deny_45, LimitOperation.FETCH: deny_20}
    assert await reader._rate_wait(cr, AuthMode.KEYED, ops, None) == (
        (20, NOW + timedelta(seconds=20)),
        False,
    )

    results = {LimitOperation.SEARCH: ok, LimitOperation.FETCH: ok}
    assert await reader._rate_wait(cr, AuthMode.KEYED, ops, None) == ((None, None), False)
