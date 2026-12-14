"""Unit tests for caller budget/health classification and breaker snapshots."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import httpx
import pytest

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
from polyweb.models.contracts import BreakerState, HealthStatus, ProviderHealth
from polyweb.models.credentials import CredentialOperation
from polyweb.services.caller_status import (
    HealthSignals,
    aggregate_provider_health,
    classify_binding_health,
    window_reset_at,
)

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
    ("entry_kw", "sig_kw", "status", "routable", "reason", "cb", "retry"),
    [
        (
            {},
            {"system_enabled": False},
            "unavailable",
            False,
            "provider_disabled",
            BreakerState.CLOSED,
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
        ),
        (
            {},
            {"breaker": BreakerSnapshot("open", 5, 45, None)},
            "unavailable",
            False,
            "circuit_open",
            BreakerState.OPEN,
            45,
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
        ),
        (
            {},
            {"breaker": BreakerSnapshot("half_open", 5, None, None)},
            "degraded",
            True,
            "circuit_half_open",
            BreakerState.HALF_OPEN,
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
        ),
        ({}, {}, "unknown", True, None, BreakerState.CLOSED, None),
    ],
)
def test_classify_binding_health(entry_kw, sig_kw, status, routable, reason, cb, retry):
    result = classify_binding_health(_entry(**entry_kw), HealthSignals(now=NOW, **sig_kw))
    assert (
        result.status,
        result.routable,
        result.reason,
        result.circuit_state,
        result.retry_after_seconds,
    ) == (
        status,
        routable,
        reason,
        cb,
        retry,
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
