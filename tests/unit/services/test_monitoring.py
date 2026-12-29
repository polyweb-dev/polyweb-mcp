"""Failure settlement must follow one rule on the legacy and native paths.

The ``error is None`` branch of ``_finalize_native_failure`` is not covered here:
the legacy path only settles an ``Exception``, so it never passes ``None``.
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, cast

import pytest

from polyweb.adapters.base import ProviderAdapter
from polyweb.models.contracts import (
    ProviderError,
    QuotaSnapshot,
    QuotaSource,
    SearchRequest,
    UnitKind,
    UsageOperation,
)
from polyweb.models.provider_limits import (
    AuthMode,
    LimitCallContext,
    LimitDeniedError,
    LimitOperation,
    LimitStoreUnavailable,
    local_rate_denial,
)
from polyweb.services.monitoring import (
    _admit_call,
    _finalize_capacity_path,
    _finalize_native_failure,
    _free_zero_due,
    is_hard_quota_exhausted,
    is_observed_402_exhaustion,
)
from polyweb.services.provider_limits import ProviderLimitsService

PROVIDER = "tavily"
CHARGE_DETAILS = {"native_credits": "2", "charged_document": True, "actual_usd": "0.01"}


@dataclass(frozen=True)
class FakeAdmission:
    provider: str = PROVIDER


@dataclass
class SpyLimits:
    failures: list[tuple[Any, ProviderError, dict[str, Any]]] = field(default_factory=list)

    async def record_failure(self, admission: Any, error: ProviderError, **charges: Any) -> None:
        self.failures.append((admission, error, charges))


class PayloadError(Exception):
    def __init__(self, payload: object) -> None:
        super().__init__("payload failure")
        self.error = payload


class BareError(Exception):
    pass


@dataclass
class DuckProviderError:
    details: dict[str, Any] = field(default_factory=lambda: dict(CHARGE_DETAILS))


async def _settle_legacy(limits: SpyLimits, admission: FakeAdmission, exc: Exception) -> None:
    await _finalize_capacity_path(
        charger=None,
        limits=limits,
        admission=admission,
        cancelled=False,
        failure=exc,
        response=None,
        request=None,
    )


async def _settle_native(limits: SpyLimits, admission: FakeAdmission, exc: Exception) -> None:
    await _finalize_native_failure(limits, admission, exc, request=None)


def _uncharged(charges: dict[str, Any]) -> bool:
    return charges.get("charged_native") is None and not charges.get("charged_document")


Settle = Callable[[SpyLimits, FakeAdmission, Exception], Awaitable[None]]
PATHS = pytest.mark.parametrize(
    "settle", [_settle_legacy, _settle_native], ids=["legacy", "native"]
)


@PATHS
@pytest.mark.parametrize(
    "exc",
    [
        PayloadError("rate limited"),
        PayloadError({"code": "upstream_error", **CHARGE_DETAILS}),
        PayloadError(DuckProviderError()),
        BareError("no payload"),
    ],
    ids=["str", "dict", "duck", "missing"],
)
async def test_non_provider_error_payload_records_uncharged_local_failure(
    settle: Settle, exc: Exception
) -> None:
    limits, admission = SpyLimits(), FakeAdmission()

    await settle(limits, admission, exc)

    assert len(limits.failures) == 1, "record_failure must run exactly once"
    [(recorded_admission, error, charges)] = limits.failures
    assert recorded_admission == admission
    assert error == ProviderError(
        provider=PROVIDER,
        code=type(exc).__name__,
        message="local call failure",
        retryable=False,
    )
    assert _uncharged(charges)


@PATHS
async def test_provider_error_with_charge_details_records_confirmed_charge(
    settle: Settle,
) -> None:
    limits, admission = SpyLimits(), FakeAdmission()
    provider_error = ProviderError(
        provider=PROVIDER,
        code="upstream_error",
        message="vendor failed",
        retryable=True,
        status_code=502,
        details=dict(CHARGE_DETAILS),
    )

    await settle(limits, admission, PayloadError(provider_error))

    assert limits.failures == [
        (
            admission,
            provider_error,
            {"charged_native": Decimal("2"), "charged_document": True},
        )
    ]


@PATHS
async def test_provider_error_without_charge_details_records_no_charge(settle: Settle) -> None:
    limits, admission = SpyLimits(), FakeAdmission()
    provider_error = ProviderError(provider=PROVIDER, code="timeout", message="slow")

    await settle(limits, admission, PayloadError(provider_error))

    assert len(limits.failures) == 1, "record_failure must run exactly once"
    [(recorded_admission, error, charges)] = limits.failures
    assert recorded_admission == admission
    assert error == provider_error
    assert _uncharged(charges)


@dataclass
class FakeAdapter:
    name: str = PROVIDER
    limit_auth_mode: AuthMode | None = None


@dataclass
class SpyAdmitLimits:
    supported: bool = True
    result: object = field(default_factory=lambda: {"admitted": True})
    error: BaseException | None = None
    support_checks: list[tuple[str, LimitOperation, AuthMode]] = field(default_factory=list)
    admitted_contexts: list[LimitCallContext] = field(default_factory=list)

    def supports(self, provider: str, operation: LimitOperation, auth_mode: AuthMode) -> bool:
        self.support_checks.append((provider, operation, auth_mode))
        return self.supported

    async def admit(self, context: LimitCallContext) -> Any:
        self.admitted_contexts.append(context)
        if self.error is not None:
            raise self.error
        return self.result


@pytest.mark.asyncio
async def test_admit_call_skips_when_limits_absent_or_cost_estimate() -> None:
    adapter = cast(ProviderAdapter, FakeAdapter())
    limits = SpyAdmitLimits()

    assert await _admit_call(None, adapter, UsageOperation.SEARCH, None) is None
    assert (
        await _admit_call(
            cast(ProviderLimitsService, limits), adapter, UsageOperation.COST_ESTIMATE, None
        )
        is None
    )
    assert limits.support_checks == []
    assert limits.admitted_contexts == []


@pytest.mark.asyncio
async def test_admit_call_skips_unsupported_synthetic_adapter() -> None:
    adapter = cast(ProviderAdapter, FakeAdapter(name="synthetic"))
    limits = SpyAdmitLimits(supported=False)

    result = await _admit_call(
        cast(ProviderLimitsService, limits), adapter, UsageOperation.SEARCH, None
    )

    assert result is None
    assert limits.support_checks == [("synthetic", LimitOperation.SEARCH, AuthMode.KEYED)]
    assert limits.admitted_contexts == []


@pytest.mark.asyncio
async def test_admit_call_builds_legacy_context_with_adapter_auth_mode() -> None:
    adapter = cast(ProviderAdapter, FakeAdapter(name="keenable", limit_auth_mode=AuthMode.KEYLESS))
    expected = {"admission_id": "adm-1"}
    limits = SpyAdmitLimits(result=expected)
    request = SearchRequest(query="polyweb")

    result = await _admit_call(
        cast(ProviderLimitsService, limits), adapter, UsageOperation.SEARCH, request
    )

    assert result is expected
    assert len(limits.admitted_contexts) == 1
    ctx = limits.admitted_contexts[0]
    assert ctx.provider == "keenable"
    assert ctx.operation is LimitOperation.SEARCH
    assert ctx.auth_mode is AuthMode.KEYLESS
    assert ctx.request == request
    assert len(ctx.attempt_id) == 32


@pytest.mark.asyncio
async def test_admit_call_forwards_matching_context_verbatim() -> None:
    adapter = cast(ProviderAdapter, FakeAdapter(name="tavily", limit_auth_mode=AuthMode.KEYED))
    expected = {"admission_id": "adm-2"}
    limits = SpyAdmitLimits(result=expected)
    context = LimitCallContext(
        provider="tavily",
        operation=LimitOperation.FETCH,
        auth_mode=AuthMode.KEYED,
        attempt_id="attempt-123",
        requested_at=datetime(2026, 1, 1, tzinfo=UTC),
    )

    result = await _admit_call(
        cast(ProviderLimitsService, limits),
        adapter,
        UsageOperation.FETCH,
        None,
        context=context,
    )

    assert result is expected
    assert limits.admitted_contexts == [context]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("provider", "operation", "auth_mode"),
    [
        ("exa", LimitOperation.SEARCH, AuthMode.KEYED),
        ("tavily", LimitOperation.FETCH, AuthMode.KEYED),
        ("tavily", LimitOperation.SEARCH, AuthMode.KEYLESS),
    ],
    ids=["provider", "operation", "auth_mode"],
)
async def test_admit_call_rejects_mismatched_context(
    provider: str, operation: LimitOperation, auth_mode: AuthMode
) -> None:
    adapter = cast(ProviderAdapter, FakeAdapter(name="tavily", limit_auth_mode=AuthMode.KEYED))
    limits = SpyAdmitLimits()
    mismatched = LimitCallContext(
        provider=provider,
        operation=operation,
        auth_mode=auth_mode,
        attempt_id="attempt-bad",
        requested_at=datetime(2026, 1, 1, tzinfo=UTC),
    )

    with pytest.raises(LimitStoreUnavailable):
        await _admit_call(
            cast(ProviderLimitsService, limits),
            adapter,
            UsageOperation.SEARCH,
            None,
            context=mismatched,
        )

    assert limits.admitted_contexts == []


@pytest.mark.asyncio
async def test_admit_call_propagates_denial_and_wraps_unexpected_store_errors() -> None:
    adapter = cast(ProviderAdapter, FakeAdapter(name="tavily"))
    denial = local_rate_denial("tavily", operation=LimitOperation.SEARCH, reasons=["rpm"])
    denied_limits = SpyAdmitLimits(error=denial)

    with pytest.raises(LimitDeniedError) as exc_info:
        await _admit_call(
            cast(ProviderLimitsService, denied_limits), adapter, UsageOperation.SEARCH, None
        )
    assert exc_info.value is denial

    broken_limits = SpyAdmitLimits(error=RuntimeError("db locked"))
    with pytest.raises(LimitStoreUnavailable) as store_exc:
        await _admit_call(
            cast(ProviderLimitsService, broken_limits), adapter, UsageOperation.SEARCH, None
        )
    assert isinstance(store_exc.value.__cause__, RuntimeError)


@pytest.mark.asyncio
async def test_key_scoped_429_quota_exhaustion_scopes_to_credential_and_skips_cooldown() -> None:
    from uuid import uuid4

    from polyweb.infrastructure.resilience import ProviderOperationError
    from polyweb.services.monitoring import (
        _record_adapter_quota,
        _record_vendor_cooldown,
    )

    cred_id = uuid4()
    pool_id = uuid4()
    recorded: list[tuple[QuotaSnapshot, Any, Any]] = []

    class _Repo:
        async def record_quota(
            self, snapshot: QuotaSnapshot, *, credential_id: Any = None, pool_id: Any = None
        ) -> bool:
            recorded.append((snapshot, credential_id, pool_id))
            return True

    class _KeyCappedAdapter:
        name = "you"

        def quota_after_error(
            self, status: int | None, *, error: ProviderError | None = None
        ) -> QuotaSnapshot | None:
            if status != 429 or error is None or error.code != "quota_exhausted":
                return None
            return QuotaSnapshot(
                provider="you",
                source=QuotaSource.OBSERVED,
                remaining=Decimal("0"),
                observed_at=datetime(2026, 11, 17, 12, 0, tzinfo=UTC),
                unit_kind=UnitKind.USD,
                display_unit="USD",
                metadata={"exhaustion": True, "scope": "key", "reason": "spend_cap_exceeded"},
            )

    err = ProviderError(
        provider="you",
        code="quota_exhausted",
        message="API key spend cap exceeded",
        retryable=False,
        status_code=429,
        details={"reason": "spend_cap_exceeded", "scope": "key", "retry_after_seconds": 60},
    )
    await _record_adapter_quota(
        cast(Any, _Repo()),
        cast(ProviderAdapter, _KeyCappedAdapter()),
        "quota_after_error",
        429,
        error=err,
        credential_id=cred_id,
        upstream_pool_id=pool_id,
    )
    assert len(recorded) == 1
    assert recorded[0][1] == cred_id
    assert recorded[0][2] is None

    cooldown_calls: list[Any] = []

    class _RateLimits:
        async def record_vendor_cooldown(self, **kwargs: Any) -> None:
            cooldown_calls.append(kwargs)

    class _Limits:
        rate_limits = _RateLimits()

    await _record_vendor_cooldown(
        cast(Any, _Limits()),
        cast(ProviderAdapter, _KeyCappedAdapter()),
        ProviderOperationError(err),
        credential_id=cred_id,
        upstream_pool_id=pool_id,
    )
    assert cooldown_calls == []

    tinyfish_snap = QuotaSnapshot(
        provider="tinyfish",
        source=QuotaSource.OBSERVED,
        remaining=Decimal("0"),
        limit=Decimal("1000"),
        reset_at=datetime(2026, 11, 18, 0, 0, tzinfo=UTC),
        observed_at=datetime(2026, 11, 17, 15, 0, tzinfo=UTC),
        metadata={"exhaustion": True, "exhaustion_status": 429},
    )
    assert (
        _free_zero_due("tinyfish", tinyfish_snap, datetime(2026, 11, 17, 23, 59, tzinfo=UTC))
        is False
    )
    assert (
        _free_zero_due("tinyfish", tinyfish_snap, datetime(2026, 11, 18, 0, 0, tzinfo=UTC)) is True
    )


@pytest.mark.parametrize(
    ("now", "expected_due"),
    [
        (datetime(2026, 4, 1, 0, 0, tzinfo=UTC), False),
        (datetime(2026, 4, 14, 23, 59, 59, tzinfo=UTC), False),
        (datetime(2026, 4, 15, 0, 0, tzinfo=UTC), True),
    ],
    ids=["calendar-month-1st-still-blocked", "second-before-org-reset", "at-org-reset-lifts"],
)
def test_free_zero_due_lifts_keenable_402_at_org_reset_not_month_start(
    now: datetime, expected_due: bool
) -> None:
    """POLYWEBMCP-27: Keenable keyed 402 expires at its org reset instant, not April 1st."""

    snapshot = QuotaSnapshot(
        provider="keenable",
        source=QuotaSource.OBSERVED,
        remaining=Decimal("0"),
        limit=Decimal("100000"),
        observed_at=datetime(2026, 3, 20, 12, 0, tzinfo=UTC),
        reset_at=datetime(2026, 4, 15, 0, 0, tzinfo=UTC),
        unit_kind=UnitKind.CREDIT,
        display_unit="credits",
        metadata={"window": "monthly", "soft_zero": False, "vendor_402": True, "exhaustion": True},
    )
    assert _free_zero_due("keenable", snapshot, now) is expected_due
    assert is_hard_quota_exhausted("keenable", snapshot, now=now) is (not expected_due)


def test_is_hard_quota_exhausted_recognizes_observed_exhaustion_without_limit() -> None:
    """Observed exhaustion snapshots with limit=None block unless expired by reset_at."""

    parallel_no_card = QuotaSnapshot(
        provider="parallel",
        source=QuotaSource.OBSERVED,
        remaining=Decimal("0"),
        limit=None,
        observed_at=datetime(2026, 4, 10, 12, 0, tzinfo=UTC),
        reset_at=datetime(2026, 5, 1, 0, 0, tzinfo=UTC),
        unit_kind=UnitKind.USD,
        display_unit="USD",
        metadata={"exhaustion": True, "exhaustion_status": 402, "soft_zero": True},
    )
    assert (
        is_hard_quota_exhausted(
            "parallel", parallel_no_card, now=datetime(2026, 4, 30, 23, 59, tzinfo=UTC)
        )
        is True
    )

    exa_unbudgeted_402 = QuotaSnapshot(
        provider="exa",
        source=QuotaSource.OBSERVED,
        remaining=Decimal("0"),
        limit=None,
        observed_at=datetime(2026, 4, 10, 12, 0, tzinfo=UTC),
        reset_at=datetime(2026, 5, 1, 0, 0, tzinfo=UTC),
        unit_kind=UnitKind.USD,
        display_unit="USD",
        metadata={"exhaustion": True, "exhaustion_status": 402, "soft_zero": True},
    )
    assert (
        is_hard_quota_exhausted(
            "exa", exa_unbudgeted_402, now=datetime(2026, 4, 30, 23, 59, tzinfo=UTC)
        )
        is True
    )
    assert (
        is_hard_quota_exhausted(
            "exa", exa_unbudgeted_402, now=datetime(2026, 5, 1, 0, 0, tzinfo=UTC)
        )
        is False
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("provider", "usage", "usage_gap", "expected_usd", "expected_source"),
    [
        ("exa", ("0.0042", UnitKind.USD, {}), None, Decimal("0.0042"), "reported"),
        (
            "exa",
            ("0.010", UnitKind.USD, {"source": "estimated"}),
            None,
            Decimal("0.010"),
            "estimated",
        ),
        ("brave", ("1", UnitKind.REQUEST, {}), None, Decimal("0.005"), "estimated"),
        ("firecrawl", ("5", UnitKind.CREDIT, {}), None, Decimal("0.0190"), "estimated"),
        (
            "you",
            None,
            {"units": Decimal("0.007"), "estimated": True},
            Decimal("0.007"),
            "estimated",
        ),
        (
            "tinyfish",
            ("1", UnitKind.REQUEST, {"cost_usd": Decimal("0")}),
            None,
            Decimal("0"),
            "estimated",
        ),
        ("keenable", ("2", UnitKind.CREDIT, {"paid": False}), None, Decimal("0"), "reported"),
        ("custom", ("1", UnitKind.REQUEST, {}), None, None, None),
    ],
)
async def test_tracked_call_attaches_normalized_cost_usd_and_source(
    provider: str,
    usage: tuple[str, UnitKind, dict[str, Any]] | None,
    usage_gap: dict[str, Any] | None,
    expected_usd: Decimal | None,
    expected_source: str | None,
) -> None:
    from uuid import UUID

    from polyweb.models.contracts import SearchResponse, UsageEvent
    from polyweb.models.observability import ExecutionAttribution
    from polyweb.services.monitoring import tracked_call

    now = datetime(2026, 4, 10, 12, 0, tzinfo=UTC)
    event = (
        UsageEvent(
            provider=provider,
            operation=UsageOperation.SEARCH,
            units=Decimal(usage[0]),
            unit_kind=usage[1],
            observed_at=now,
            metadata=usage[2],
        )
        if usage is not None
        else None
    )

    class _Adapter:
        name = provider
        limit_auth_mode = AuthMode.KEYED

        async def search(self, req: SearchRequest) -> SearchResponse:
            return SearchResponse(
                query=req.query, provider=provider, results=[], usage=event, usage_gap=usage_gap
            )

    req = SearchRequest(query="pricing")
    attr = ExecutionAttribution(
        project_id=UUID("00000000-0000-4000-8000-0000000000aa"),
        actor_type="human",
        actor_id=UUID("00000000-0000-4000-8000-0000000000bb"),
    )
    resp = await tracked_call(
        None,
        cast(ProviderAdapter, _Adapter()),
        lambda a: a.search(req),
        operation=UsageOperation.SEARCH,
        attribution=attr,
        request=req,
    )
    assert resp.usage is not None
    assert resp.usage.cost_usd == expected_usd
    assert (resp.usage.cost_source.value if resp.usage.cost_source else None) == expected_source
    if usage is not None:
        assert (resp.usage.units, resp.usage.unit_kind) == (Decimal(usage[0]), usage[1])


def test_is_observed_402_exhaustion_distinguishes_vendor_402_from_quota_only_zeros() -> None:
    """Only active observed 402 exhaustions map to local 402 denials."""

    before_reset = datetime(2026, 4, 30, 23, 59, tzinfo=UTC)
    at_reset = datetime(2026, 5, 1, 0, 0, tzinfo=UTC)
    tavily_402 = QuotaSnapshot(
        provider="tavily",
        source=QuotaSource.OBSERVED,
        remaining=Decimal("0"),
        limit=None,
        observed_at=datetime(2026, 4, 10, 12, 0, tzinfo=UTC),
        reset_at=at_reset,
        unit_kind=UnitKind.CREDIT,
        display_unit="Credits",
        metadata={
            "window": "monthly",
            "exhaustion": True,
            "exhaustion_status": 402,
            "vendor_402": True,
        },
    )
    assert is_observed_402_exhaustion("tavily", tavily_402, now=before_reset) is True
    assert is_observed_402_exhaustion("tavily", tavily_402, now=at_reset) is False

    tavily_paygo_402 = tavily_402.model_copy(
        update={"metadata": {**tavily_402.metadata, "paygo_confirmed": True}}
    )
    assert is_observed_402_exhaustion("tavily", tavily_paygo_402, now=before_reset) is False

    authoritative_zero = QuotaSnapshot(
        provider="exa",
        source=QuotaSource.AUTHORITATIVE,
        remaining=Decimal("0"),
        limit=Decimal("10"),
        observed_at=datetime(2026, 4, 10, 12, 0, tzinfo=UTC),
    )
    assert is_hard_quota_exhausted("exa", authoritative_zero, now=before_reset) is True
    assert is_observed_402_exhaustion("exa", authoritative_zero, now=before_reset) is False

    tinyfish_429 = QuotaSnapshot(
        provider="tinyfish",
        source=QuotaSource.OBSERVED,
        remaining=Decimal("0"),
        limit=Decimal("12000"),
        observed_at=datetime(2026, 4, 10, 12, 0, tzinfo=UTC),
        reset_at=at_reset,
        metadata={"exhaustion": True, "exhaustion_status": 429},
    )
    assert is_observed_402_exhaustion("tinyfish", tinyfish_429, now=before_reset) is False


def test_parallel_observed_402_expires_at_reset_instant() -> None:
    """Parallel observed-402 snapshots block before reset_at and clear at/after reset_at."""

    before = datetime(2026, 4, 30, 23, 59, tzinfo=UTC)
    at_reset = datetime(2026, 5, 1, 0, 0, tzinfo=UTC)
    after = datetime(2026, 5, 1, 0, 0, 1, tzinfo=UTC)
    snap = QuotaSnapshot(
        provider="parallel",
        source=QuotaSource.OBSERVED,
        remaining=Decimal("0"),
        limit=None,
        observed_at=datetime(2026, 4, 10, 12, 0, tzinfo=UTC),
        reset_at=at_reset,
        unit_kind=UnitKind.USD,
        display_unit="USD",
        metadata={
            "soft_zero": True,
            "window": "monthly",
            "exhaustion": True,
            "exhaustion_status": 402,
        },
    )
    assert is_hard_quota_exhausted("parallel", snap, now=before) is True
    assert is_observed_402_exhaustion("parallel", snap, now=before) is True
    for ts in (at_reset, after):
        assert is_hard_quota_exhausted("parallel", snap, now=ts) is False
        assert is_observed_402_exhaustion("parallel", snap, now=ts) is False


@pytest.mark.asyncio
async def test_target_resource_404_does_not_mark_provider_health_degraded() -> None:
    """Target-URL 404 misses leave provider health untouched; real provider errors still degrade."""
    from polyweb.infrastructure.resilience import ProviderOperationError
    from polyweb.models.contracts import HealthStatus, ProviderError
    from polyweb.services.monitoring import record_failure_telemetry

    recorded: list[Any] = []

    class _FakeRepo:
        async def record_health(self, obs: Any, *, credential_id: Any = None) -> None:
            recorded.append((obs, credential_id))

    not_found_err = ProviderOperationError(
        ProviderError(
            provider="scrapecreators",
            code="not_found",
            message="ScrapeCreators target resource not found: Post not found",
            status_code=404,
            details={"scope": "resource"},
        )
    )
    resource_scope_err = ProviderOperationError(
        ProviderError(
            provider="scrapecreators",
            code="fetch_failed",
            message="target missing",
            status_code=404,
            details={"scope": "resource"},
        )
    )
    upstream_500 = ProviderOperationError(
        ProviderError(
            provider="scrapecreators",
            code="http_error",
            message="upstream 500",
            status_code=500,
            details={"scope": "upstream"},
        )
    )

    await record_failure_telemetry(
        cast(Any, _FakeRepo()), provider="scrapecreators", failure=not_found_err
    )
    await record_failure_telemetry(
        cast(Any, _FakeRepo()), provider="scrapecreators", failure=resource_scope_err
    )
    assert recorded == []

    await record_failure_telemetry(
        cast(Any, _FakeRepo()), provider="scrapecreators", failure=upstream_500
    )
    assert len(recorded) == 1
    assert recorded[0][0].status is HealthStatus.DEGRADED


def test_failed_attempt_cost_reconciles_billability_and_charged_documents() -> None:
    """failed_attempt_cost prices explicit USD and charged_document credits, ignoring unbilled."""
    from polyweb.infrastructure.resilience import ProviderOperationError
    from polyweb.models.contracts import CostSource, ProviderError
    from polyweb.services.monitoring import failed_attempt_cost

    def _op(
        provider: str = "tavily",
        code: str = "fetch_failed",
        status: int | None = None,
        **details: object,
    ) -> Exception:
        return ProviderOperationError(
            ProviderError(
                provider=provider, code=code, message="err", status_code=status, details=details
            )
        )

    assert failed_attempt_cost(_op(code="rate_limited", status=429)) == (False, None)
    b1, c1 = failed_attempt_cost(_op(actual_usd="0.004"))
    assert (
        b1 is True
        and c1 is not None
        and c1.usd == Decimal("0.004")
        and c1.source is CostSource.REPORTED
    )
    b2, c2 = failed_attempt_cost(_op(cost_usd="0.005"))
    assert (
        b2 is True
        and c2 is not None
        and c2.usd == Decimal("0.005")
        and c2.source is CostSource.ESTIMATED
    )
    b3, c3 = failed_attempt_cost(
        _op("tavily", charged_document=True, native_credits="1"), operation=UsageOperation.SEARCH
    )
    assert b3 is True and c3 is not None and c3.usd == Decimal("0.008")
    b4, c4 = failed_attempt_cost(
        _op("exa", charged_document=True, native_credits="0.005"), operation=UsageOperation.SEARCH
    )
    assert b4 is True and c4 is not None and c4.usd == Decimal("0.005")
    assert failed_attempt_cost(
        _op("tavily", charged_document=True, native_credits=True), operation=UsageOperation.SEARCH
    ) == (True, None)
    assert failed_attempt_cost(_op(charged_document=True)) == (True, None)


@pytest.mark.asyncio
async def test_scrapecreators_failed_attempt_pricing_profiles_and_fanout() -> None:
    """Live Business / Enterprise unknown limits propagate to failure pricing & fan-out."""
    from types import SimpleNamespace
    from uuid import UUID

    from polyweb.configuration.provider_limits import (
        provider_limit_defaults,
        scrapecreators_price_profile,
    )
    from polyweb.infrastructure.resilience import ProviderOperationError
    from polyweb.models.contracts import (
        CostSource,
        ProviderError,
        SearchResponse,
        UsageCost,
        UsageEvent,
    )
    from polyweb.models.observability import ActorType, ExecutionAttribution
    from polyweb.services.cache_runtime import estimate_response_cost_usd
    from polyweb.services.execution_legs import (
        _failed_fanout_outcome,
        _fanout_waterfall,
        _record_failed_attempt,
        _succeeded_fanout_outcome,
    )
    from polyweb.services.monitoring import (
        ProviderTiming,
        _record_failure_usage,
        failed_attempt_cost,
    )
    from polyweb.services.provider_limits import ProviderLimitsService

    def _sc_limits(profile: Any) -> ProviderLimitsService:
        recs = [
            r.model_copy(update={"conversion_profile": profile})
            for r in provider_limit_defaults()
            if r.provider == "scrapecreators"
        ]
        return ProviderLimitsService(None, records=recs, tier_defaults={})

    biz = scrapecreators_price_profile("business")
    ent_unk = scrapecreators_price_profile("enterprise")
    biz_lim, ent_lim = _sc_limits(biz), _sc_limits(ent_unk)

    def _sc_err(credits: int) -> ProviderOperationError:
        return ProviderOperationError(
            ProviderError(
                provider="scrapecreators",
                code="fetch_failed",
                message="charged error",
                status_code=500,
                details={"charged_document": True, "native_credits": credits},
            )
        )

    err1, err25 = _sc_err(1), _sc_err(25)
    # Freelance default, Business profile/limits, Enterprise unknown profile/limits
    b_def, c_def = failed_attempt_cost(err1, operation=UsageOperation.SEARCH)
    b_biz1, c_biz1 = failed_attempt_cost(err1, operation=UsageOperation.SEARCH, limits=biz_lim)
    b_biz25, c_biz25 = failed_attempt_cost(
        err25, operation=UsageOperation.SEARCH, conversion_profile=biz
    )
    b_ent1, c_ent1 = failed_attempt_cost(err1, operation=UsageOperation.SEARCH, limits=ent_lim)
    b_ent_cp, c_ent_cp = failed_attempt_cost(
        err25, operation=UsageOperation.SEARCH, conversion_profile=ent_unk
    )
    assert b_def is True and c_def == UsageCost(usd=Decimal("0.00188"), source=CostSource.ESTIMATED)
    assert b_biz1 is True and c_biz1 == UsageCost(
        usd=Decimal("0.000994"), source=CostSource.ESTIMATED
    )
    assert b_biz25 is True and c_biz25 == UsageCost(
        usd=Decimal("0.024850"), source=CostSource.ESTIMATED
    )
    assert (b_ent1, c_ent1) == (True, None) and (b_ent_cp, c_ent_cp) == (True, None)

    # _record_failure_usage persists live profile cost or unpriced zero-unit for Enterprise unknown
    recorded: list[tuple[UsageEvent, UsageCost | None]] = []

    class _FakeRepo:
        async def record_usage(
            self, event: UsageEvent, *, cost: UsageCost | None = None, **_kw: Any
        ) -> None:
            recorded.append((event, cost))

    attr = ExecutionAttribution(
        project_id=UUID("11111111-1111-4111-8111-111111111111"),
        actor_type=ActorType.HUMAN,
        actor_id=UUID("00000000-0000-4000-8000-000000000001"),
    )
    for lim in (biz_lim, ent_lim, None):
        await _record_failure_usage(
            cast(Any, _FakeRepo()),
            attribution=attr,
            provider="scrapecreators",
            operation=UsageOperation.SEARCH,
            latency_ms=42,
            failure=err1,
            limits=lim,
        )
    (ev_biz, cost_biz), (ev_ent, cost_ent), (ev_def, cost_def) = recorded
    assert ev_biz.cost_usd == Decimal("0.000994") and ev_biz.unit_kind is UnitKind.USD
    assert cost_biz is not None and cost_biz.usd == Decimal("0.000994")
    assert ev_ent.units == Decimal("0") and ev_ent.unit_kind is None and ev_ent.cost_usd is None
    assert cost_ent is None
    assert ev_def.cost_usd == Decimal("0.00188") and cost_def is not None

    # Fallback _record_failed_attempt forwards chain._service.limits
    leg = SimpleNamespace(provider="scrapecreators", adapter=SimpleNamespace(access_tier="keyed"))
    for lim, expected in ((biz_lim, Decimal("0.000994")), (ent_lim, None)):
        chain = SimpleNamespace(_service=SimpleNamespace(limits=lim), attempts=[])
        _record_failed_attempt(
            cast(Any, chain), cast(Any, leg), err1, 0, ProviderTiming(), UsageOperation.SEARCH
        )
        got = chain.attempts[0]
        assert got.billed is True and (None if got.cost is None else got.cost.usd) == expected

    # Fan-out estimate: ScrapeCreators charged failure + Brave $0.005
    brave_resp = SearchResponse(
        query="q",
        provider="brave",
        results=[],
        usage=UsageEvent(
            provider="brave",
            operation=UsageOperation.SEARCH,
            units=Decimal("1"),
            unit_kind=UnitKind.REQUEST,
            observed_at=datetime.now(UTC),
        ),
    )
    ok_brave = _succeeded_fanout_outcome("brave", brave_resp, 40)
    for lim, exp_total in ((biz_lim, Decimal("0.005994")), (ent_lim, Decimal("0.005"))):
        fail_sc = _failed_fanout_outcome(
            "scrapecreators", err1, 50, operation=UsageOperation.SEARCH, limits=lim
        )
        wf = _fanout_waterfall([fail_sc, ok_brave])[0]
        combined = SearchResponse(query="q", provider="aggregated", results=[], waterfall=wf)
        assert estimate_response_cost_usd(combined) == exp_total
