"""Read-only monitoring telemetry: recording and JSON snapshot reads.

Recording is best-effort by contract: a monitoring failure must never fail the
user-facing request it observes, so every repository write is wrapped and
swallowed with a payload-free warning. Reads assemble the ``StatsResponse``
contract served by ``/stats`` and the ``DashboardResponse`` contract served by
``/dashboard``: the same snapshot plus a ``generated_at`` instant, serialized
as JSON for the future React dashboard. Every entry is a privacy projection,
so request ids, metadata, query text, and diagnostic messages never leave the
storage layer.
"""

import asyncio
import contextlib
import contextvars
import inspect
import logging
import math
import os
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any
from uuid import UUID, uuid4

from pydantic import AwareDatetime, Field, model_serializer, model_validator
from sqlalchemy.ext.asyncio import AsyncSession

from polyweb.adapters.base import ProviderAdapter
from polyweb.adapters.brave import COST_USD_PER_REQUEST, FREE_CREDITS_USD, brave_spend_usd
from polyweb.configuration.database import DB_ENV_VAR as DB_ENV_VAR
from polyweb.configuration.database import DEFAULT_DB_FILENAME as DEFAULT_DB_FILENAME
from polyweb.configuration.database import resolve_database_path as resolve_database_path
from polyweb.infrastructure.dates import next_monthly_reset
from polyweb.infrastructure.observability import current_observability
from polyweb.infrastructure.resilience import (
    ProviderOperationError,
    install_dispatch_observer,
    reset_dispatch_observer,
)
from polyweb.infrastructure.secrets import ProviderName
from polyweb.infrastructure.trace_payloads import _failure_billing
from polyweb.models import usage as um
from polyweb.models.contracts import (
    ContractModel,
    CostSource,
    FetchRequest,
    FetchResponse,
    HealthStatus,
    ProviderError,
    ProviderHealth,
    QuotaSnapshot,
    QuotaSource,
    SearchRequest,
    SearchResponse,
    UnitKind,
    UsageCost,
    UsageEvent,
    UsageOperation,
    UsageStatus,
    is_soft_quota_zero,
)
from polyweb.models.execution_failures import ExecutionError
from polyweb.models.observability import AttemptBinding, ExecutionAttribution, TraceAttribute
from polyweb.models.projects import PermissionAction
from polyweb.models.provider_limits import (
    AuthMode,
    CRDUsageTotal,
    LimitCallContext,
    LimitDeniedError,
    LimitOperation,
    LimitStoreUnavailable,
    ProviderObservationScope,
    local_rate_denial,
)
from polyweb.models.quota_api import USDProviderLimits, USDUsageTotal
from polyweb.models.users import UserPrincipal
from polyweb.persistence.fast_capacity import (
    QuotaWriteSpec,
    SettleSuccessRequest,
    UsageWriteSpec,
    settle_success_sync,
)
from polyweb.persistence.limit_repository import LimitRepository
from polyweb.persistence.settlement import pending_metering_for_project
from polyweb.persistence.sqlite_fast import is_unpatched_method
from polyweb.persistence.storage import (
    LegacyUsageTotal,
    SQLiteRepository,
    UsageAnalyticsRow,
    UsageTotal,
)
from polyweb.services.authorization import ScopedAuthorizationService
from polyweb.services.control_access import require_project_permission, run_control_read
from polyweb.services.control_errors import ControlStorageUnavailable
from polyweb.services.manual_quota import resolve_manual_reset_day
from polyweb.services.pool_budget import failure_price
from polyweb.services.usage_analytics import build_usage_analytics
from polyweb.services.usage_cost import _catalog_record, catalog_usage_event, usage_cost

if TYPE_CHECKING:
    from polyweb.services.provider_limits import ProviderLimitsService

logger = logging.getLogger(__name__)

#: Queue wait accumulated by the authority for the attempt in this task.
_QUEUE_WAIT_MS: contextvars.ContextVar[int] = contextvars.ContextVar(
    "polyweb_queue_wait_ms", default=-1
)


def add_queue_wait(milliseconds: int) -> None:
    """Accumulate one scheduler grant's wait for the current request task."""

    current = _QUEUE_WAIT_MS.get()
    _QUEUE_WAIT_MS.set(max(0, current) + max(0, milliseconds))


def consume_queue_wait() -> int | None:
    """Return and clear the request task's accumulated queue wait."""

    value = _QUEUE_WAIT_MS.get()
    _QUEUE_WAIT_MS.set(-1)
    return None if value < 0 else value


CANONICAL_PROVIDER_NAMES: frozenset[str] = frozenset(provider.value for provider in ProviderName)

MONITORING_NOTICE = (
    "Usage, quota, and health shown here are local-observed only; vendor /usage "
    # The en dash below is contractual: the monitoring tests assert the
    # "10 to 15 min" vendor-lag wording with an en dash verbatim.
    "endpoints lag 10–15 min, so balances can drift until reconciliation runs."  # noqa: RUF001
)
DEFAULT_RECENT_LIMIT: int = 20
MAX_RECENT_LIMIT: int = 100
# Vendor quota endpoints are account reads, not request instrumentation.
QUOTA_POLL_TTL_SECONDS: int = 120
QUOTA_FAILURE_BACKOFF_SECONDS: int = 5
_quota_poll_cache: dict[tuple[int, int, str], datetime] = {}
_quota_failure_cache: dict[tuple[int, int, str], datetime] = {}
_quota_poll_locks: dict[tuple[int, int, str], asyncio.Lock] = {}
_quota_refresh_cooldown: dict[tuple[int, UUID, int], float] = {}
_MAX_QUOTA_COOLDOWN_SECONDS: float = 15.0


def is_quota_refresh_due(
    repository: SQLiteRepository | None, credential_id: UUID, generation: int
) -> bool:
    """Return whether background quota refresh for ``(credential_id, generation)`` is due."""

    if repository is None:
        return False
    until = _quota_refresh_cooldown.get((id(repository), credential_id, generation))
    return until is None or time.monotonic() >= until


def _record_quota_cooldown(
    repository: SQLiteRepository,
    scope: ProviderObservationScope | None,
    seconds: float,
) -> None:
    if scope is None or seconds <= 0:
        return
    bounded = min(_MAX_QUOTA_COOLDOWN_SECONDS, seconds)
    _quota_refresh_cooldown[(id(repository), scope.credential_id, scope.credential_generation)] = (
        time.monotonic() + bounded
    )


def _quota_ttl_seconds() -> int:
    raw = os.environ.get("POLYWEB_QUOTA_POLL_TTL_SECONDS")
    try:
        configured = int(raw) if raw is not None else QUOTA_POLL_TTL_SECONDS
    except ValueError:
        configured = QUOTA_POLL_TTL_SECONDS
    return max(60, min(300, configured))


def _quota_failure_backoff_seconds() -> int:
    raw = os.environ.get("POLYWEB_QUOTA_FAILURE_BACKOFF_SECONDS")
    try:
        configured = int(raw) if raw is not None else QUOTA_FAILURE_BACKOFF_SECONDS
    except ValueError:
        configured = QUOTA_FAILURE_BACKOFF_SECONDS
    return max(1, min(30, configured))


def clear_quota_poll_cache(
    repository: SQLiteRepository | None = None,
    adapters: Sequence[ProviderAdapter] = (),
) -> None:
    """Evict bounded-poll state when a repository or adapter generation closes."""

    if repository is None and not adapters:
        _quota_poll_cache.clear()
        _quota_failure_cache.clear()
        _quota_poll_locks.clear()
        _quota_refresh_cooldown.clear()
        return
    repository_id = id(repository) if repository is not None else None
    if repository_id is not None:
        for cooldown_key in [k for k in _quota_refresh_cooldown if k[0] == repository_id]:
            _quota_refresh_cooldown.pop(cooldown_key, None)
    adapter_ids = {id(adapter) for adapter in adapters}
    all_keys = set(_quota_poll_cache) | set(_quota_failure_cache) | set(_quota_poll_locks)
    keys = [
        key
        for key in all_keys
        if (repository_id is None or key[0] == repository_id)
        and (not adapter_ids or key[1] in adapter_ids)
    ]
    for key in keys:
        _quota_poll_cache.pop(key, None)
        _quota_failure_cache.pop(key, None)
        _quota_poll_locks.pop(key, None)


class ProviderUsageTotal(ContractModel):
    """Aggregated usage units for one provider and operation.

    ``cost_usd`` sums the USD cost of the priced events and is ``None`` when no
    event in the group is priced; ``cost_estimated`` marks a sum that includes
    an estimate, and ``unpriced_event_count`` counts the events without a cost.
    """

    provider: str
    operation: UsageOperation
    total_units: Decimal
    event_count: int
    unit_kind: UnitKind | None = None
    cost_usd: Decimal | None = None
    cost_estimated: bool = False
    unpriced_event_count: int = 0

    @model_serializer(mode="wrap")
    def _serialize_compat(self, handler: Any) -> Any:
        payload = handler(self)
        _drop_unknown_units(payload)
        return payload


class RecentUsageEntry(ContractModel):
    """Privacy-projected recent usage event: no request id, no metadata."""

    provider: str
    operation: UsageOperation
    units: Decimal
    observed_at: datetime
    latency_ms: int | None = None
    status: UsageStatus = UsageStatus.SUCCESS
    unit_kind: UnitKind | None = None
    display_unit: str | None = None

    @model_serializer(mode="wrap")
    def _serialize_compat(self, handler: Any) -> Any:
        payload = handler(self)
        _drop_unknown_units(payload)
        return payload


class LatestHealthEntry(ContractModel):
    """Privacy-projected health observation: no diagnostic message."""

    provider: str
    status: HealthStatus
    checked_at: datetime


def _drop_unknown_units(payload: dict[str, Any]) -> None:
    if payload.get("unit_kind") is None:
        payload.pop("unit_kind", None)
        payload.pop("display_unit", None)


class StatsResponse(ContractModel):
    """Read-only monitoring snapshot served by the stats and dashboard reads."""

    notice: str
    usage_totals: list[ProviderUsageTotal]
    recent_usage: list[RecentUsageEntry]
    latest_quota: list[QuotaSnapshot]
    latest_health: list[LatestHealthEntry]
    spend_totals: list[USDUsageTotal] = Field(default_factory=list)

    @model_serializer(mode="wrap")
    def _serialize_compat(self, handler: Any) -> Any:
        payload = handler(self)
        for snapshot in payload.get("latest_quota", []):
            _drop_unknown_units(snapshot)
        for total in payload.get("usage_totals", []):
            _drop_unknown_units(total)
        for event in payload.get("recent_usage", []):
            _drop_unknown_units(event)
        return payload


class DashboardResponse(StatsResponse):
    """JSON dashboard snapshot: the stats read plus its generation instant."""

    generated_at: AwareDatetime
    provider_limits: list[USDProviderLimits] = Field(default_factory=list)


class ProjectUsageResponse(ContractModel):
    """Project-scoped usage totals, windowed rollups, and privacy-projected recent ledger."""

    project_id: UUID
    totals: list[ProviderUsageTotal] = Field(default_factory=list)
    recent_usage: list[RecentUsageEntry] = Field(default_factory=list)
    generated_at: AwareDatetime
    window: um.UsageWindow = um.UsageWindow.ALL
    window_start: AwareDatetime | None = None
    window_end: AwareDatetime
    summary: um.UsageWindowSummary = Field(default_factory=um.UsageWindowSummary)
    by_provider: list[um.UsageProviderRollup] = Field(default_factory=list)
    by_operation: list[um.UsageOperationRollup] = Field(default_factory=list)
    daily_buckets: list[um.UsageTimelineBucket] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def _default_window_end(cls, value: Any) -> Any:
        if isinstance(value, dict) and "window_end" not in value and "generated_at" in value:
            return {**value, "window_end": value["generated_at"]}
        return value


def _response_instant(response: SearchResponse | FetchResponse) -> datetime:
    """Return the instant the adapter produced ``response``.

    ``response.usage.observed_at`` is authoritative when the adapter reported
    usage. Without a usage event a fetch still carries ``document.fetched_at``;
    anything else falls back to the recording time.
    """

    if response.usage is not None:
        return response.usage.observed_at
    if isinstance(response, FetchResponse):
        return response.document.fetched_at
    return datetime.now(UTC)


def _gap_unit(currency: object) -> tuple[UnitKind, str]:
    """Map an explicit ``usage_gap['currency']`` tag onto its native unit and display label."""
    if isinstance(currency, str):
        upper = currency.strip().upper()
        if upper == UnitKind.CREDIT.value:
            return UnitKind.CREDIT, "credits"
        if upper == UnitKind.REQUEST.value:
            return UnitKind.REQUEST, "requests"
    return UnitKind.USD, "USD"


def _estimated_gap_event(response: SearchResponse | FetchResponse) -> UsageEvent | None:
    """Turn an explicit vendor-metering gap into a local estimated event."""

    gap = response.usage_gap
    if not isinstance(gap, dict):
        return None
    raw_units = gap.get("units")
    if isinstance(raw_units, bool):
        return None
    try:
        units = raw_units if isinstance(raw_units, Decimal) else Decimal(str(raw_units))
    except (ArithmeticError, TypeError, ValueError):
        return None
    if not units.is_finite() or units < 0:
        return None
    operation = (
        UsageOperation.SEARCH if isinstance(response, SearchResponse) else UsageOperation.FETCH
    )
    unit_kind, display_unit = _gap_unit(gap.get("currency"))
    metadata: dict[str, Any] = {"estimated": True, "metering_gap": True}
    if response.provider == ProviderName.SCRAPECREATORS.value and gap.get("reason") in {
        "missing-credits-charged",
        "malformed-credits-charged",
    }:
        metadata["pending_settlement"] = True
    return UsageEvent(
        provider=response.provider,
        operation=operation,
        units=units,
        unit_kind=unit_kind,
        display_unit=display_unit,
        observed_at=_response_instant(response),
        metadata=metadata,
    )


def _catalog_fallback_event(
    response: SearchResponse | FetchResponse,
    auth_mode: AuthMode,
    request: SearchRequest | FetchRequest | None,
) -> UsageEvent | None:
    """Estimate usage from the catalog for a success the vendor did not meter."""

    operation = (
        UsageOperation.SEARCH if isinstance(response, SearchResponse) else UsageOperation.FETCH
    )
    return catalog_usage_event(
        response.provider, operation, auth_mode, request, _response_instant(response)
    )


def _live_conversion_profile(
    event: UsageEvent, auth_mode: AuthMode, limits: "ProviderLimitsService | None"
) -> Any:
    """Read the live conversion profile for ``event`` from ``limits``, if configured."""

    if limits is None:
        return None
    lookup = getattr(limits, "pricing_profile", None)
    if not callable(lookup):
        return None
    try:
        limit_op = LimitOperation(event.operation.value)
    except ValueError:
        return None
    profile = lookup(event.provider, limit_op, auth_mode)
    return profile if hasattr(profile, "native_usd_per_unit") else None


def _priced_usage(
    event: UsageEvent,
    auth_mode: AuthMode,
    *,
    limits: "ProviderLimitsService | None" = None,
) -> UsageCost | None:
    """Price one usage event; a pricing fault stores the event without a cost."""

    try:
        profile = _live_conversion_profile(event, auth_mode, limits)
        if profile is not None:
            return usage_cost(event, auth_mode=auth_mode, conversion_profile=profile)
        return usage_cost(event, auth_mode=auth_mode)
    except Exception:
        logger.warning("usage cost could not be computed")
        return None


def resolve_response_usage(
    response: SearchResponse | FetchResponse,
    *,
    auth_mode: AuthMode = AuthMode.KEYED,
    request: SearchRequest | FetchRequest | None = None,
    latency_ms: int | None = None,
    status: UsageStatus = UsageStatus.SUCCESS,
    queue_wait_ms: int | None = None,
    request_id: str | None = None,
    limits: "ProviderLimitsService | None" = None,
) -> tuple[UsageEvent | None, UsageCost | None]:
    """Resolve one successful response's canonical usage event and USD cost."""

    usage = (
        response.usage
        or _estimated_gap_event(response)
        or _catalog_fallback_event(response, auth_mode, request)
    )
    if usage is None:
        return None, None
    metadata = dict(usage.metadata)
    kl = AuthMode.KEYLESS.value
    if auth_mode is AuthMode.KEYLESS and kl not in (
        metadata.get("auth_mode"),
        metadata.get("mode"),
        metadata.get("access_tier"),
    ):
        metadata["auth_mode"] = kl
    if queue_wait_ms is not None:
        metadata["queue_wait_ms"] = max(0, queue_wait_ms)
    measured = usage.model_copy(
        update={"latency_ms": latency_ms, "status": status, "metadata": metadata}
    ).with_request_context(request_id)
    cost = _priced_usage(measured, auth_mode, limits=limits)
    priced = measured.model_copy(
        update={
            "cost_usd": None if cost is None else cost.usd,
            "cost_source": None if cost is None else cost.source,
        }
    )
    return priced, cost


def _attach_response_usage[ResponseT: SearchResponse | FetchResponse](
    response: ResponseT,
    *,
    auth_mode: AuthMode,
    request: SearchRequest | FetchRequest | None,
    ms: int | None = None,
    limits: "ProviderLimitsService | None" = None,
) -> ResponseT:
    if response.usage is None and response.usage_gap is None and request is None:
        return response
    lat = max(0, ms) if ms is not None else (response.usage.latency_ms if response.usage else None)
    usage, _ = resolve_response_usage(
        response,
        auth_mode=auth_mode,
        request=request,
        latency_ms=lat,
        status=response.usage.status if response.usage is not None else UsageStatus.SUCCESS,
        request_id=current_observability().current_trace_id(),
        limits=limits,
    )
    return response if usage is None else response.model_copy(update={"usage": usage})


def _annotate_leg_cost(
    req: SearchRequest | FetchRequest | None,
    cost: UsageCost | None,
    usage: UsageEvent | None = None,
) -> None:
    if req and (getattr(req, "fanout", False) or req.routing.mode.value == "fanout"):
        return
    ta = TraceAttribute
    if usage is not None and usage.metadata.get("pending_settlement") is True:
        current_observability().annotate_root({ta.PENDING_METERING: True})
        return
    attrs: dict[str, object] = {}
    if cost is not None:
        attrs[ta.BILLED] = cost.usd > 0
        attrs[ta.COST_USD] = str(cost.usd)
        attrs[ta.COST_ESTIMATED] = cost.source is CostSource.ESTIMATED
    if usage is not None:
        attrs[ta.NATIVE_UNITS] = str(usage.units)
        if usage.unit_kind is not None:
            attrs[ta.UNIT_KIND] = usage.unit_kind.value
        if cost is None and usage.unit_kind is UnitKind.CREDIT:
            attrs[ta.BILLED] = usage.units > 0
    if attrs:
        current_observability().annotate_root(attrs)


async def record_response_telemetry(
    repository: SQLiteRepository | None,
    response: SearchResponse | FetchResponse,
    *,
    attribution: ExecutionAttribution,
    latency_ms: int | None = None,
    status: UsageStatus = UsageStatus.SUCCESS,
    binding: AttemptBinding | None = None,
    queue_wait_ms: int | None = None,
    auth_mode: AuthMode = AuthMode.KEYED,
    request: SearchRequest | FetchRequest | None = None,
    limits: "ProviderLimitsService | None" = None,
) -> None:
    """Persist ``response.usage`` and a healthy observation; never raise.

    Telemetry failures are logged without payload, response content, or
    exception text (which may embed query or URL data) and then swallowed, so a
    monitoring outage can never fail the user request being observed. Usage and
    health persistence are independent: a rejected usage write must never skip
    the healthy observation. When usage is present, the measured ``latency_ms``
    and ``status`` are attached to the stored event, which is owned by the
    execution ``attribution`` and linked to the request trace when one is live.
    The credential/binding/pool ``binding`` attributes both writes to the exact
    attempt that produced them. The stored event carries its USD cost on the
    ``auth_mode`` rail when it can be priced. A success with neither vendor
    usage nor a usage gap records the catalog estimate for ``request``, if any.
    """

    if repository is None:
        return
    try:
        usage = (
            response.usage
            or _estimated_gap_event(response)
            or _catalog_fallback_event(response, auth_mode, request)
        )
        if usage is not None:
            metadata = dict(usage.metadata)
            if queue_wait_ms is not None:
                metadata["queue_wait_ms"] = max(0, queue_wait_ms)
            measured = usage.model_copy(
                update={"latency_ms": latency_ms, "status": status, "metadata": metadata}
            )
            cost = _priced_usage(measured, auth_mode, limits=limits)
            _annotate_leg_cost(request, cost, measured)
            await repository.record_usage(
                measured,
                attribution=attribution,
                trace_id=current_observability().current_trace_id(),
                credential_id=binding.credential_id if binding is not None else None,
                binding_id=binding.binding_id if binding is not None else None,
                pool_id=binding.pool_id if binding is not None else None,
                cost=cost,
            )
    except Exception:
        logger.warning("response telemetry could not be persisted")
    try:
        await repository.record_health(
            ProviderHealth(
                provider=response.provider,
                status=HealthStatus.HEALTHY,
                checked_at=_response_instant(response),
                message=None,
            ),
            credential_id=binding.credential_id if binding is not None else None,
        )
    except Exception:
        logger.warning("response telemetry could not be persisted")


async def record_failure_telemetry(
    repository: SQLiteRepository | None,
    *,
    provider: str | None,
    credential_id: UUID | None = None,
) -> None:
    """Persist a degraded health observation for ``provider``; never raise.

    This helper records health only; the zero-unit failure usage event is
    written by :func:`_record_failure_usage` from :func:`tracked_call`. A call
    through one credential fails that credential, never an unrelated one: the
    degraded observation is credential-scoped when the binding is known.
    """

    if repository is None or provider is None:
        return
    try:
        await repository.record_health(
            ProviderHealth(
                provider=provider,
                status=HealthStatus.DEGRADED,
                checked_at=datetime.now(UTC),
                message=None,
            ),
            credential_id=credential_id,
        )
    except Exception:
        logger.warning("failure telemetry could not be persisted")


def _charged_document_cost(
    pe: ProviderError, operation: UsageOperation, auth_mode: AuthMode
) -> UsageCost | None:
    try:
        record = _catalog_record(pe.provider, LimitOperation(operation.value), auth_mode)
    except ValueError:
        return None
    if record is None or (usd := failure_price(record, pe)) is None or usd <= 0:
        return None
    return UsageCost(usd=usd, source=CostSource.ESTIMATED)


def failed_attempt_cost(
    error: BaseException,
    *,
    operation: UsageOperation | None = None,
    auth_mode: AuthMode = AuthMode.KEYED,
) -> tuple[bool | None, UsageCost | None]:
    """Return ``(billed, cost)`` for one failed attempt according to actual billability."""
    billed, raw_cost = _failure_billing(error)
    if billed is not True:
        return billed, None
    pe = getattr(error, "error", None)
    details = pe.details if isinstance(pe, ProviderError) and isinstance(pe.details, dict) else {}
    if raw_cost is not None:
        src = CostSource.REPORTED if details.get("actual_usd") is not None else CostSource.ESTIMATED
        return True, UsageCost(usd=Decimal(raw_cost), source=src)
    if isinstance(pe, ProviderError) and operation is not None and details.get("charged_document"):
        return True, _charged_document_cost(pe, operation, auth_mode)
    return True, None


async def _record_failure_usage(
    repository: SQLiteRepository | None,
    *,
    attribution: ExecutionAttribution,
    provider: str,
    operation: UsageOperation,
    latency_ms: int | None,
    binding: AttemptBinding | None = None,
    queue_wait_ms: int | None = None,
    failure: BaseException | None = None,
    auth_mode: AuthMode = AuthMode.KEYED,
) -> None:
    """Persist failure usage (zero-unit normally, or confirmed billed USD when charged)."""

    if repository is None:
        return
    try:
        metadata = {"queue_wait_ms": max(0, queue_wait_ms)} if queue_wait_ms is not None else {}
        billed = (
            failed_attempt_cost(failure, operation=operation, auth_mode=auth_mode)[1]
            if failure is not None
            else None
        )
        charged = billed if billed is not None and billed.usd > 0 else None
        await repository.record_usage(
            UsageEvent(
                provider=provider,
                operation=operation,
                units=charged.usd if charged is not None else Decimal("0"),
                unit_kind=UnitKind.USD if charged is not None else None,
                display_unit="USD" if charged is not None else None,
                cost_usd=charged.usd if charged is not None else None,
                cost_source=charged.source if charged is not None else None,
                observed_at=datetime.now(UTC),
                request_id=current_observability().current_trace_id(),
                latency_ms=latency_ms,
                status=UsageStatus.FAILURE,
                metadata=metadata,
            ),
            attribution=attribution,
            trace_id=current_observability().current_trace_id(),
            credential_id=binding.credential_id if binding is not None else None,
            binding_id=binding.binding_id if binding is not None else None,
            pool_id=binding.pool_id if binding is not None else None,
            cost=charged,
        )
    except Exception:
        logger.warning("failure usage telemetry could not be persisted")


def _measured_latency_ms(adapter_name: str, latency_ms: int) -> int | None:
    """Attach the measured latency only for the canonical provider surface.

    Usage rows recorded through :func:`tracked_call` for canonical providers
    (the control plane and routing registry) carry the measured latency and
    status; adapters outside that registry (synthetic doubles and custom
    integrations) keep the verbatim usage contract pinned by the Stage 4.5
    ledger tests. Direct :func:`record_response_telemetry` callers are never
    instrumented."""

    return latency_ms if adapter_name in CANONICAL_PROVIDER_NAMES else None


class ProviderTiming:
    """Actual provider-send time shared across retries and child tasks.

    The mutable object travels with the attempt, so an adapter runner's send
    observations update the same accumulator the parent task reads. Queue
    wait, admission, retry backoff, and settlement are never included.
    """

    __slots__ = ("_open_started", "has_send", "seconds")

    def __init__(self) -> None:
        self.seconds = 0.0
        self._open_started: float | None = None
        self.has_send = False

    def begin_send(self) -> None:
        """Mark one actual send as started."""

        self.has_send = True
        self._open_started = time.perf_counter()

    def end_send(self) -> None:
        """Finish the currently open send and accumulate its duration."""

        if self._open_started is None:
            return
        self.seconds += max(0.0, time.perf_counter() - self._open_started)
        self._open_started = None

    @property
    def latency_ms(self) -> int:
        """Return the accumulated actual send duration in whole milliseconds."""

        return int(max(0.0, self.seconds) * 1000)

    @property
    def measured_latency_ms(self) -> int | None:
        """Return accumulated send duration in ms, or ``None`` when no send started."""

        return self.latency_ms if self.has_send else None


class _DispatchSend:
    """One actual upstream send observed inside an adapter call."""

    __slots__ = (
        "dispatch_completed",
        "error",
        "finalized",
        "outcome",
        "reservation",
        "resolved",
        "response",
        "started",
    )

    def __init__(self, reservation: Any) -> None:
        self.reservation = reservation
        self.dispatch_completed = False
        self.finalized = False
        self.resolved = False
        self.started = False
        self.outcome = "open"
        self.response: Any = None
        self.error: BaseException | None = None

    @property
    def attempt_id(self) -> str:
        return str(
            getattr(self.reservation, "attempt_id", None)
            or getattr(getattr(self.reservation, "strict", None), "attempt_id", "")
        )

    @property
    def dispatch_id(self) -> str | None:
        value = getattr(self.reservation, "dispatch_id", None)
        if value is not None:
            return str(value)
        strict = getattr(self.reservation, "strict", None)
        strict_dispatch = getattr(strict, "dispatch_id", None)
        return None if strict_dispatch is None else str(strict_dispatch)


class _CapacityCharger:
    """Charge every actual provider send and finalize each logical attempt once.

    A runner adapter may retry internally; each retry calls ``begin`` before
    its HTTP operation, so a cap with no room denies the resend before it is
    sent. The same exception may reuse an idempotent reservation id (a caller
    hook that keeps one attempt id); those sends group under one attempt and
    settle once. Distinct attempt ids are charged and settled independently.
    """

    def __init__(
        self,
        *,
        reserve: Callable[[], Awaitable[Any]],
        settle: Callable[[str], Awaitable[None]] | None,
        release: Callable[[Any], Awaitable[None]] | None,
        limits: "ProviderLimitsService | None",
        request: SearchRequest | FetchRequest | None,
        resolve_dispatch: Callable[[str, str], Awaitable[None]] | None = None,
        timing: ProviderTiming | None = None,
        adapter: ProviderAdapter | None = None,
        repository: SQLiteRepository | None = None,
    ) -> None:
        self._reserve = reserve
        self._settle = settle
        self._release = release
        self._limits = limits
        self._request = request
        self._resolve_dispatch = resolve_dispatch
        self._timing = timing or ProviderTiming()
        self._adapter = adapter
        self._repository = repository
        self._sends: list[_DispatchSend] = []

    def mark_started(self, token: object) -> None:
        """Mark a non-runner send as actually starting now."""

        if isinstance(token, _DispatchSend):
            token.started = True
            self._timing.begin_send()

    async def begin(self, *, mark_started: bool = True) -> object:
        reservation = await _reserve_attempt(self._reserve)
        if getattr(reservation, "idempotent", False):
            native = getattr(reservation, "admission", None)
            if native is not None:
                # A native replay can identify an existing reservation, but
                # cannot fund an additional send. Execution retries must obtain
                # a fresh combined admission through the service.
                raise local_rate_denial(
                    native.provider,
                    operation=native.operation,
                    reasons=["attempt_requires_fresh_identity"],
                )
            charge_next = getattr(reservation, "charge_next_dispatch", None)
            if callable(charge_next):
                reservation = await charge_next()
        send = _DispatchSend(reservation)
        _sync_adapter_pool_generation(self._adapter, getattr(reservation, "admission", None))
        # The runner observer calls begin immediately before the actual HTTP
        # operation, so this send has started. The non-runner path marks the
        # send explicitly after its pre-send deadline check instead.
        if mark_started:
            send.started = True
            self._timing.begin_send()
        self._sends.append(send)
        return send

    async def end(
        self,
        token: object,
        *,
        result: object | None = None,
        error: BaseException | None = None,
        retryable: bool = False,
    ) -> None:
        if not isinstance(token, _DispatchSend):
            return
        self._timing.end_send()
        if error is not None or retryable:
            token.outcome = "failure"
            token.error = error or ProviderOperationError(
                ProviderError(
                    provider="upstream",
                    code="http_error",
                    message="retryable upstream response",
                    retryable=True,
                    status_code=getattr(result, "status_code", None),
                )
            )
            if not token.started:
                # The deadline/pre-send check refused before any provider
                # operation: release the reservation and close its recovery
                # record as failed, never as an uncertain upstream attempt.
                await self._release_unsent(token)
                return
            # A received HTTP response proves that this send completed. Settle
            # its own debit and release both durable and fair-queue
            # concurrency before the runner attempts a retry; otherwise the
            # retry queues behind the slot this send already finished holding.
            # Transport failures have uncertain receipts and retain their hold.
            if retryable and (
                result is not None
                or getattr(getattr(error, "error", None), "status_code", None) is not None
            ):
                from polyweb.services.settlement import is_proven_free_failure

                free_failure = is_proven_free_failure(token.error)
                complete = getattr(token.reservation, "complete_dispatch", None)
                if getattr(token.reservation, "admission", None) is None and callable(complete):
                    settle_pool = getattr(token.reservation, "settle_pool_failure", None)
                    if callable(settle_pool):
                        await settle_pool(token.error, refused=free_failure)
                    await complete()
                    token.dispatch_completed = True
                    await self._resolve(token, "failed")
                else:
                    await self._failure(token, token.error, refused=free_failure)
                    token.finalized = True
                    await self._resolve(token, "failed")
            elif (
                error is not None
                and getattr(getattr(error, "error", None), "status_code", None) is None
                and not _is_pre_send_error(error)
            ):
                token.outcome = "open"
            return
        token.outcome = "success"
        token.response = result

    async def finalize(
        self,
        *,
        response: SearchResponse | FetchResponse | None = None,
        error: BaseException | None = None,
    ) -> None:
        groups: dict[str, list[_DispatchSend]] = {}
        for send in self._sends:
            groups.setdefault(send.attempt_id, []).append(send)
        for sends in groups.values():
            await self._finalize_group(sends, response=response, error=error)

    async def _finalize_group(
        self,
        sends: list[_DispatchSend],
        *,
        response: SearchResponse | FetchResponse | None,
        error: BaseException | None,
    ) -> None:
        started = [send for send in sends if send.started]
        for send in sends:
            if not send.started and not send.finalized:
                await self._release_unsent(send, resolve=not started)
        if started:
            await self._finalize_started(started, response=response, error=error)

    async def _finalize_started(
        self,
        started: list[_DispatchSend],
        *,
        response: SearchResponse | FetchResponse | None,
        error: BaseException | None,
    ) -> None:
        winner = next((send for send in reversed(started) if send.outcome == "success"), None)
        if winner is None:
            winner = next((send for send in reversed(started) if send.outcome == "open"), None)
        if winner is None:
            winner = started[-1]
        if winner.finalized:
            return
        winner.finalized = True
        if winner.outcome == "open":
            self._timing.end_send()
            await self._uncertain(winner, error=error)
            await self._resolve(winner, "uncertain")
        elif winner.outcome == "success":
            await self._finalize_success_send(winner, response=response, error=error)
        elif winner.dispatch_completed:
            await _settle_reservation(winner.reservation, "failed", self._settle)
            await self._resolve(winner, "failed")
        else:
            await self._finalize_failed_send(winner, winner.error or error)

    async def _finalize_success_send(
        self,
        winner: _DispatchSend,
        *,
        response: SearchResponse | FetchResponse | None,
        error: BaseException | None,
    ) -> None:
        from polyweb.services.settlement import (
            is_scrapecreators_billing_gap,
            is_scrapecreators_error_billing_gap,
            is_scrapecreators_proven_free_2xx_error,
            scrapecreators_billing_gap_reason,
        )

        if response is None and _status_refused(getattr(winner.response, "status_code", None)):
            await self._failure(winner, error, refused=True)
            await self._resolve(winner, "failed")
            return
        if is_scrapecreators_billing_gap(response) or (
            response is None and is_scrapecreators_error_billing_gap(error)
        ):
            reason = scrapecreators_billing_gap_reason(response=response, error=error)
            await self._mark_scrapecreators_pending(winner, reason=reason, release_concurrency=True)
            await self._resolve(winner, "uncertain")
            return
        if (
            response is None
            and isinstance(error, ProviderOperationError)
            and error.error.status_code is not None
        ):
            await self._failure(
                winner, error, refused=is_scrapecreators_proven_free_2xx_error(error)
            )
            await self._resolve(winner, "failed")
            return
        await self._success(winner, response)
        await self._resolve(winner, "completed")

    async def _finalize_failed_send(
        self, winner: _DispatchSend, failure: BaseException | None
    ) -> None:
        from polyweb.services.settlement import (
            is_proven_free_failure,
            is_scrapecreators_error_billing_gap,
            scrapecreators_billing_gap_reason,
        )

        if is_scrapecreators_error_billing_gap(failure):
            reason = scrapecreators_billing_gap_reason(error=failure)
            await self._mark_scrapecreators_pending(winner, reason=reason, release_concurrency=True)
            await self._resolve(winner, "uncertain")
            return
        await self._failure(winner, failure, refused=is_proven_free_failure(failure))
        await self._resolve(winner, "failed")

    async def _release_unsent(self, send: _DispatchSend, *, resolve: bool | None = None) -> None:
        """Undo a reservation or retry dispatch that provably never began a provider send."""

        if send.finalized:
            return
        send.finalized = True
        send.outcome = "released"
        own_release = getattr(send.reservation, "release_dispatch", None)
        if send.dispatch_id is not None and callable(own_release):
            with contextlib.suppress(Exception):
                await own_release()
        elif self._release is not None:
            with contextlib.suppress(Exception):
                await self._release(send.reservation)
        should_resolve = not self._has_started_sibling(send) if resolve is None else resolve
        if should_resolve:
            await self._resolve(send, "failed")
        else:
            finish = getattr(send.reservation, "finish", None)
            if callable(finish):
                finish()

    def _has_started_sibling(self, send: _DispatchSend) -> bool:
        return any(
            other is not send and other.attempt_id == send.attempt_id and other.started
            for other in self._sends
        )

    async def _resolve(self, send: _DispatchSend, outcome: str) -> None:
        """Resolve the authority recovery record and free the fair-queue slot."""

        if send.resolved:
            return
        send.resolved = True
        try:
            attempt_id = send.attempt_id
            if attempt_id and self._resolve_dispatch is not None:
                with contextlib.suppress(Exception):
                    await self._resolve_dispatch(attempt_id, outcome)
        finally:
            finish = getattr(send.reservation, "finish", None)
            if callable(finish):
                finish()

    async def _success(
        self, send: _DispatchSend, response: SearchResponse | FetchResponse | None
    ) -> None:
        admission = getattr(send.reservation, "admission", None)
        if admission is not None and self._limits is not None and response is not None:
            obs_rem = _scrapecreators_inline_remaining(self._adapter, response)
            kwargs: dict[str, Any] = {"request": self._request}
            if obs_rem is not None:
                kwargs["observed_remaining"] = obs_rem
            await self._limits.record_success(admission, response, **kwargs)
            settle_pool = getattr(send.reservation, "settle_pool_actual", None)
            if callable(settle_pool):
                await settle_pool(response)
            from polyweb.services.settlement import sync_scrapecreators_settlement_after_success

            await sync_scrapecreators_settlement_after_success(
                self._repository,
                self._limits,
                admission,
                request=self._request,
                response=response,
                reservation=send.reservation,
            )
            return
        if admission is not None and self._limits is not None:
            if admission.provider == "scrapecreators" and self._repository is not None:
                await self._mark_scrapecreators_pending(
                    send, reason="missing_response", release_concurrency=True
                )
                return
            await self._limits.record_uncertain(
                admission, reason="missing_response", upstream_complete=True
            )
            return
        if response is not None:
            settle_pool = getattr(send.reservation, "settle_pool_actual", None)
            if callable(settle_pool):
                await settle_pool(response)
        await _settle_reservation(send.reservation, "completed", self._settle)

    async def _failure(
        self, send: _DispatchSend, error: BaseException | None, *, refused: bool = False
    ) -> None:
        """Settle a failed send; ``refused`` means the vendor proved zero charge."""
        admission = getattr(send.reservation, "admission", None)
        if admission is not None and self._limits is not None:
            if _is_pre_send_error(error):
                await self._limits.release_admission(admission)
            else:
                await _finalize_native_failure(
                    self._limits, admission, error, request=self._request, adapter=self._adapter
                )
            settle_pool = getattr(send.reservation, "settle_pool_failure", None)
            if callable(settle_pool):
                await settle_pool(error, refused=refused)
            from polyweb.services.settlement import sync_scrapecreators_settlement_after_failure

            await sync_scrapecreators_settlement_after_failure(
                self._repository,
                self._limits,
                admission,
                request=self._request,
                error=error,
                reservation=send.reservation,
            )
            return
        settle_pool = getattr(send.reservation, "settle_pool_failure", None)
        if callable(settle_pool):
            await settle_pool(error, refused=refused)
        await _settle_reservation(send.reservation, "failed", self._settle)

    async def _uncertain(self, send: _DispatchSend, *, error: BaseException | None) -> None:
        admission = getattr(send.reservation, "admission", None)
        if admission is not None and admission.provider == "scrapecreators":
            reason = "post_send_transport" if error is not None else "cancelled"
            await self._mark_scrapecreators_pending(send, reason=reason, release_concurrency=False)
            return
        if admission is not None and self._limits is not None:
            with contextlib.suppress(Exception):
                await self._limits.record_uncertain(admission, reason="cancelled")
            return
        await _settle_reservation(send.reservation, "uncertain", self._settle)

    async def _mark_scrapecreators_pending(
        self, send: _DispatchSend, *, reason: str, release_concurrency: bool
    ) -> None:
        admission = getattr(send.reservation, "admission", None)
        if admission is None or self._repository is None:
            return
        from polyweb.services.settlement import record_scrapecreators_pending_hold

        await record_scrapecreators_pending_hold(
            self._repository,
            self._limits,
            admission,
            request=self._request,
            reservation=send.reservation,
            reason=reason,
            release_concurrency=release_concurrency,
        )


async def _settle_reservation(
    reservation: Any,
    outcome: str,
    settle: Callable[[str], Awaitable[None]] | None,
) -> None:
    """Settle one reservation through its own hook when it provides one."""

    own = getattr(reservation, "settle", None)
    if callable(own):
        await own(outcome)
        return
    if settle is not None:
        await settle(outcome)


def _status_refused(status: object) -> bool:
    """Return whether a vendor HTTP status is a refusal it does not bill (4xx except 408)."""

    return isinstance(status, int) and 400 <= status < 500 and status != 408


def _error_refused(error: BaseException | None) -> bool:
    """Return whether a send's own failure carries the vendor's 4xx refusal.

    Only errors raised inside the HTTP exchange reach here; a target-site status
    read from a returned document (a billed Firecrawl page that answered 404) is
    raised after a successful exchange and is settled as a possible charge.
    """

    provider_error = getattr(error, "error", None)
    return isinstance(provider_error, ProviderError) and _status_refused(provider_error.status_code)


def _is_pre_send_error(error: BaseException | None) -> bool:
    from polyweb.services.settlement import is_scrapecreators_pre_send

    return is_scrapecreators_pre_send(error)


async def _finalize_native_failure(
    limits: "ProviderLimitsService",
    admission: Any,
    error: BaseException | None,
    *,
    request: SearchRequest | FetchRequest | None,
    adapter: ProviderAdapter | None = None,
) -> None:
    """Record one dispatched native failure with the existing charge policy."""

    if error is None:
        await limits.record_failure(
            admission,
            ProviderError(
                provider=admission.provider,
                code="upstream_error",
                message="upstream call failed",
                retryable=False,
            ),
        )
        return
    provider_error = getattr(error, "error", None)
    if not isinstance(provider_error, ProviderError):
        await limits.record_failure(
            admission,
            ProviderError(
                provider=admission.provider,
                code=type(error).__name__,
                message="local call failure",
                retryable=False,
            ),
        )
        return
    details = provider_error.details if isinstance(provider_error.details, dict) else {}
    obs_rem = _scrapecreators_inline_remaining(adapter, error, provider=admission.provider)
    kwargs: dict[str, Any] = {
        "charged_native": _charged_native(details),
        "charged_document": bool(details.get("charged_document")),
    }
    if obs_rem is not None:
        kwargs["observed_remaining"] = obs_rem
    await limits.record_failure(admission, provider_error, **kwargs)


def _sync_adapter_pool_generation(adapter: ProviderAdapter | None, admission: Any) -> None:
    """Sync a cached ScrapeCreators adapter to durable pool sync_generation before dispatch."""

    if adapter is None or admission is None:
        return
    sync_gen = getattr(admission, "sync_generation", None)
    observer = getattr(adapter, "observe_pool_sync_generation", None)
    if isinstance(sync_gen, int) and callable(observer):
        observer(sync_gen)


def _scrapecreators_inline_remaining(
    adapter: ProviderAdapter | None,
    outcome: SearchResponse | FetchResponse | BaseException | None,
    *,
    provider: str | None = None,
) -> Decimal | None:
    """Read parsed ScrapeCreators inline ``credits_remaining`` without vendor I/O."""

    resolved = provider or getattr(outcome, "provider", None)
    if resolved != "scrapecreators" or adapter is None or outcome is None:
        return None
    observed_fn = getattr(adapter, "observed_remaining_for_response", None)
    raw = observed_fn(outcome) if callable(observed_fn) else None
    return raw if isinstance(raw, Decimal) else None


async def _finalize_direct_failure(
    *,
    repository: SQLiteRepository | None,
    limits: "ProviderLimitsService",
    admission: Any,
    failure: Exception,
    request: SearchRequest | FetchRequest | None,
    adapter: ProviderAdapter | None,
) -> None:
    from polyweb.services.settlement import (
        is_scrapecreators_error_billing_gap,
        is_scrapecreators_post_send,
        is_scrapecreators_pre_send,
        record_scrapecreators_pending_hold,
        scrapecreators_billing_gap_reason,
        sync_scrapecreators_settlement_after_failure,
    )

    if (
        admission.provider == "scrapecreators"
        and repository is not None
        and (is_scrapecreators_post_send(failure) or is_scrapecreators_error_billing_gap(failure))
    ):
        reason = (
            "post_send_transport"
            if is_scrapecreators_post_send(failure)
            else scrapecreators_billing_gap_reason(error=failure)
        )
        await asyncio.shield(
            record_scrapecreators_pending_hold(
                repository,
                limits,
                admission,
                request=request,
                reservation=None,
                reason=reason,
                release_concurrency=is_scrapecreators_error_billing_gap(failure),
            )
        )
        return
    if is_scrapecreators_pre_send(failure):
        await asyncio.shield(limits.release_admission(admission))
    else:
        await asyncio.shield(
            _finalize_failure(limits, admission, failure, request=request, adapter=adapter)
        )
    await asyncio.shield(
        sync_scrapecreators_settlement_after_failure(
            repository, limits, admission, request=request, error=failure
        )
    )


async def _finalize_direct_success(
    *,
    repository: SQLiteRepository | None,
    limits: "ProviderLimitsService",
    admission: Any,
    response: SearchResponse | FetchResponse,
    request: SearchRequest | FetchRequest | None,
    adapter: ProviderAdapter | None,
) -> None:
    from polyweb.services.settlement import (
        is_scrapecreators_billing_gap,
        record_scrapecreators_pending_hold,
        scrapecreators_billing_gap_reason,
        sync_scrapecreators_settlement_after_success,
    )

    if is_scrapecreators_billing_gap(response) and repository is not None:
        await asyncio.shield(
            record_scrapecreators_pending_hold(
                repository,
                limits,
                admission,
                request=request,
                reservation=None,
                reason=scrapecreators_billing_gap_reason(response=response),
                release_concurrency=True,
            )
        )
        return
    obs_rem = _scrapecreators_inline_remaining(adapter, response)
    kwargs: dict[str, Any] = {"request": request}
    if obs_rem is not None:
        kwargs["observed_remaining"] = obs_rem
    await asyncio.shield(limits.record_success(admission, response, **kwargs))
    await asyncio.shield(
        sync_scrapecreators_settlement_after_success(
            repository, limits, admission, request=request, response=response
        )
    )


async def _finalize_capacity_path(
    *,
    charger: _CapacityCharger | None,
    admission: Any,
    limits: "ProviderLimitsService | None",
    cancelled: bool,
    failure: BaseException | None,
    response: SearchResponse | FetchResponse | None,
    request: SearchRequest | FetchRequest | None,
    adapter: ProviderAdapter | None = None,
    repository: SQLiteRepository | None = None,
) -> None:
    """Finalize the capacity obligations of one call exactly once."""

    if charger is not None:
        await asyncio.shield(charger.finalize(response=response, error=failure))
        return
    if admission is None or limits is None:
        return
    with contextlib.suppress(Exception):
        if cancelled:
            if admission.provider == "scrapecreators" and repository is not None:
                from polyweb.services.settlement import record_scrapecreators_pending_hold

                await asyncio.shield(
                    record_scrapecreators_pending_hold(
                        repository,
                        limits,
                        admission,
                        request=request,
                        reservation=None,
                        reason="cancelled",
                        release_concurrency=False,
                    )
                )
            else:
                await asyncio.shield(limits.record_uncertain(admission, reason="cancelled"))
        elif isinstance(failure, Exception):
            await _finalize_direct_failure(
                repository=repository,
                limits=limits,
                admission=admission,
                failure=failure,
                request=request,
                adapter=adapter,
            )
        elif response is not None:
            await _finalize_direct_success(
                repository=repository,
                limits=limits,
                admission=admission,
                response=response,
                request=request,
                adapter=adapter,
            )


async def _dispatch_provider_call[ResponseT](
    *,
    charger: _CapacityCharger | None,
    runner: object | None,
    adapter: ProviderAdapter,
    call: Callable[[ProviderAdapter], Awaitable[ResponseT]],
    pre_send: Callable[[], None] | None,
) -> ResponseT:
    """Run one adapter call with the correct per-send charging shape."""

    if charger is not None and runner is not None:
        if pre_send is not None:
            pre_send()
        observer_token = install_dispatch_observer(charger)
        try:
            return await call(adapter)
        finally:
            reset_dispatch_observer(observer_token)
    if charger is not None:
        send = await charger.begin(mark_started=False)
        try:
            if pre_send is not None:
                pre_send()
            charger.mark_started(send)
            response = await call(adapter)
        except asyncio.CancelledError:
            raise
        except BaseException as exc:
            await charger.end(send, error=exc, retryable=False)
            raise
        else:
            await charger.end(send, result=response)
            return response
    if pre_send is not None:
        pre_send()
    return await call(adapter)


async def tracked_call[ResponseT: SearchResponse | FetchResponse](
    repository: SQLiteRepository | None,
    adapter: ProviderAdapter,
    call: Callable[[ProviderAdapter], Awaitable[ResponseT]],
    *,
    operation: UsageOperation,
    attribution: ExecutionAttribution,
    request: SearchRequest | FetchRequest | None = None,
    limits: "ProviderLimitsService | None" = None,
    binding: AttemptBinding | None = None,
    reserve: Callable[[], Awaitable[Any]] | None = None,
    settle: Callable[[str], Awaitable[None]] | None = None,
    release: Callable[[Any], Awaitable[None]] | None = None,
    context: "LimitCallContext | None" = None,
    resolve_dispatch: Callable[[str, str], Awaitable[None]] | None = None,
    timing: ProviderTiming | None = None,
    pre_send: Callable[[], None] | None = None,
    fast_resolve_dispatch: bool = False,
) -> ResponseT:
    """Await ``call(adapter)`` recording success and failure telemetry around it.

    A routing failure never reaches this helper, so it records no telemetry.
    Adapter failures record a zero-unit failure usage event with the measured
    latency plus a degraded observation, then re-raise the original error;
    successful responses record the measured latency and success status with
    their usage event (when present) and a healthy observation.

    When ``limits`` is supplied, a durable funds and rate admission runs after
    the unchanged route selection and before the vendor call. A local denial is
    raised before any vendor I/O, so it consumes no rate capacity and never
    counts as a provider health failure. A vendor 429 additionally records a
    credential-scoped rate-state cooldown carrying the vendor Retry-After
    delay; a local denial never records one.

    The optional ``reserve``/``settle``/``release`` triple owns the strict
    pool+project reservation. Every actual upstream send is charged with a
    fresh attempt identity, including retries inside the adapter's resilience
    runner. A cancellation retains an uncertain send's debit; only a
    provably non-dispatched reservation is released.
    """

    provider_timing = timing or ProviderTiming()
    credential_id = binding.credential_id if binding is not None else None
    upstream_pool_id = (
        context.upstream_pool_id
        if context is not None and context.upstream_pool_id is not None
        else (binding.pool_id if binding is not None else None)
    )
    admission: Any = None
    charger: _CapacityCharger | None = None
    if reserve is None:
        admission = await _admit_call(limits, adapter, operation, request, context=context)
        _sync_adapter_pool_generation(adapter, admission)
        provider_timing.begin_send()
    else:
        charger = _CapacityCharger(
            reserve=reserve,
            settle=settle,
            release=release,
            limits=limits,
            request=request,
            resolve_dispatch=resolve_dispatch,
            timing=provider_timing,
            adapter=adapter,
            repository=repository,
        )
    response: ResponseT | None = None
    cancelled = False
    runner = getattr(adapter, "dispatch_runner", None)
    try:
        response = await _dispatch_provider_call(
            charger=charger,
            runner=runner,
            adapter=adapter,
            call=call,
            pre_send=pre_send,
        )
    except asyncio.CancelledError:
        cancelled = True
        await _finalize_capacity_path(
            charger=charger,
            admission=admission,
            limits=limits,
            cancelled=True,
            failure=None,
            response=None,
            request=request,
            repository=repository,
        )
        raise
    except BaseException as exc:
        await _finalize_capacity_path(
            charger=charger,
            admission=admission,
            limits=limits,
            cancelled=False,
            failure=exc,
            response=None,
            request=request,
            adapter=adapter,
            repository=repository,
        )
        if isinstance(exc, (ExecutionError, LimitDeniedError, LimitStoreUnavailable)):
            # A local admission/store/queue failure is not provider health and
            # writes no usage event, whether it happened before the first send
            # or before a retry.
            raise
        if charger is None:
            provider_timing.end_send()
        if _is_caller_bad_request(exc):
            # Caller-caused 400/422 bad_request rejections reflect invalid input,
            # not provider health: leave global health and failure telemetry untouched.
            consume_queue_wait()
            raise
        await _record_failure_telemetry_for(
            repository,
            adapter,
            attribution,
            operation,
            provider_timing.latency_ms,
            binding,
            exc,
            request=request,
            limits=limits,
            credential_id=credential_id,
            upstream_pool_id=upstream_pool_id,
            credential_generation=(context.credential_generation if context is not None else None),
        )
        raise
    provider_timing.end_send()
    ms = provider_timing.latency_ms
    if response is not None and await _try_fast_settle_success(
        repository=repository,
        adapter=adapter,
        charger=charger,
        limits=limits,
        response=response,
        request=request,
        operation=operation,
        attribution=attribution,
        binding=binding,
        latency_ms=provider_timing.latency_ms,
        credential_id=credential_id,
        upstream_pool_id=upstream_pool_id,
        fast_resolve_dispatch=fast_resolve_dispatch,
    ):
        return _attach_response_usage(
            response,
            auth_mode=_adapter_auth_mode(adapter),
            request=request,
            ms=ms,
            limits=limits,
        )
    await _finalize_capacity_path(
        charger=charger,
        admission=admission,
        limits=limits,
        cancelled=cancelled,
        failure=None,
        response=response,
        request=request,
        adapter=adapter,
        repository=repository,
    )
    if response is None:  # pragma: no cover - a completed call always has one
        raise LimitStoreUnavailable(adapter.name)
    if charger is None:
        provider_timing.end_send()
    await _record_success_telemetry_for(
        repository,
        adapter,
        attribution,
        operation,
        provider_timing.latency_ms,
        binding,
        response,
        request=request,
        limits=limits,
        credential_id=credential_id,
        upstream_pool_id=upstream_pool_id,
    )
    return _attach_response_usage(
        response,
        auth_mode=_adapter_auth_mode(adapter),
        request=request,
        ms=ms,
        limits=limits,
    )


def _can_fast_settle_success(
    *,
    repository: SQLiteRepository | None,
    charger: _CapacityCharger | None,
    limits: "ProviderLimitsService | None",
    fast_resolve_dispatch: bool,
) -> bool:
    if (
        repository is None
        or repository.fast is None
        or charger is None
        or not fast_resolve_dispatch
        or len(charger._sends) != 1
    ):
        return False
    send = charger._sends[0]
    if send.finalized or send.resolved or send.outcome != "success":
        return False
    if not (
        is_unpatched_method(repository, "session", SQLiteRepository)
        and is_unpatched_method(repository, "record_usage", SQLiteRepository)
        and is_unpatched_method(repository, "record_health", SQLiteRepository)
        and is_unpatched_method(repository, "record_quota", SQLiteRepository)
        and is_unpatched_method(repository.limits, "finalize", LimitRepository)
        and is_unpatched_method(repository.limits, "settle_strict", LimitRepository)
    ):
        return False
    if limits is not None:
        from polyweb.services.provider_limits import ProviderLimitsService

        if not is_unpatched_method(limits, "record_success", ProviderLimitsService):
            return False
    return True


async def _compute_adapter_quota_snapshot(
    adapter: ProviderAdapter,
    response: SearchResponse | FetchResponse,
    *,
    operation: UsageOperation,
) -> QuotaSnapshot | None:
    method = getattr(adapter, "quota_after_success", None)
    if not callable(method):
        return None
    try:
        parameters = inspect.signature(method).parameters
        if "operation" in parameters:
            result = method(response, operation=operation)
        else:
            result = method(response)
        snapshot = await result if inspect.isawaitable(result) else result
        return snapshot if isinstance(snapshot, QuotaSnapshot) else None
    except Exception:
        logger.warning("local quota state could not be persisted")
        return None


def _build_usage_write_spec(
    *,
    response: SearchResponse | FetchResponse,
    adapter_name: str,
    auth_mode: AuthMode,
    request: SearchRequest | FetchRequest | None,
    attribution: ExecutionAttribution,
    binding: AttemptBinding | None,
    latency_ms: int,
    queue_wait_ms: int | None,
    limits: "ProviderLimitsService | None" = None,
) -> UsageWriteSpec | None:
    try:
        measured, cost = resolve_response_usage(
            response,
            auth_mode=auth_mode,
            request=request,
            latency_ms=_measured_latency_ms(adapter_name, latency_ms),
            queue_wait_ms=queue_wait_ms,
            limits=limits,
        )
        if measured is None:
            return None
        _annotate_leg_cost(request, cost, measured)
        return UsageWriteSpec(
            event=measured,
            attribution=attribution,
            trace_id=current_observability().current_trace_id(),
            binding=binding,
            cost=cost,
        )
    except Exception:
        logger.warning("response telemetry could not be persisted")
        return None


async def _try_fast_settle_success(
    *,
    repository: SQLiteRepository | None,
    adapter: ProviderAdapter,
    charger: _CapacityCharger | None,
    limits: "ProviderLimitsService | None",
    response: SearchResponse | FetchResponse,
    request: SearchRequest | FetchRequest | None,
    operation: UsageOperation,
    attribution: ExecutionAttribution,
    binding: AttemptBinding | None,
    latency_ms: int,
    credential_id: UUID | None,
    upstream_pool_id: UUID | None,
    fast_resolve_dispatch: bool,
) -> bool:
    """Fold capacity finalize, budget settle, dispatch resolve, and telemetry into one commit."""

    from polyweb.services.settlement import is_scrapecreators_billing_gap

    if is_scrapecreators_billing_gap(response) or not _can_fast_settle_success(
        repository=repository,
        charger=charger,
        limits=limits,
        fast_resolve_dispatch=fast_resolve_dispatch,
    ):
        return False
    assert repository is not None and repository.fast is not None and charger is not None
    from polyweb.services.execution_capacity import (
        actual_budget_settle_spec,
        mark_budget_settled,
    )

    send = charger._sends[0]
    admission = getattr(send.reservation, "admission", None)
    strict = getattr(send.reservation, "strict", None)
    quota_snapshot = await _compute_adapter_quota_snapshot(adapter, response, operation=operation)
    obs_rem = _scrapecreators_inline_remaining(adapter, response)
    debit = (
        limits.build_success_debit(admission, response, request=request, observed_remaining=obs_rem)
        if admission is not None and limits is not None
        else None
    )
    strict_attempt_id = strict.attempt_id if debit is None and strict is not None else None
    budget_settle = actual_budget_settle_spec(send.reservation, response)
    dispatch_project_id = getattr(send.reservation, "dispatch_project_id", None)
    dispatch_attempt_id = (
        send.attempt_id if dispatch_project_id is not None and send.attempt_id else None
    )
    auth_mode = _adapter_auth_mode(adapter)
    usage_spec = _build_usage_write_spec(
        response=response,
        adapter_name=adapter.name,
        auth_mode=auth_mode,
        request=request,
        attribution=attribution,
        binding=binding,
        latency_ms=latency_ms,
        queue_wait_ms=consume_queue_wait(),
        limits=limits,
    )
    health = ProviderHealth(
        provider=response.provider,
        status=HealthStatus.HEALTHY,
        checked_at=_response_instant(response),
        message=None,
    )
    quota_spec = (
        QuotaWriteSpec(
            snapshot=quota_snapshot,
            credential_id=credential_id,
            pool_id=upstream_pool_id,
        )
        if quota_snapshot is not None
        else None
    )
    settle_req = SettleSuccessRequest(
        now=datetime.now(UTC),
        debit=debit,
        strict_attempt_id=strict_attempt_id,
        budget_settle=budget_settle,
        dispatch_project_id=dispatch_project_id,
        dispatch_attempt_id=dispatch_attempt_id,
        usage=usage_spec,
        health=health,
        health_credential_id=binding.credential_id if binding is not None else None,
        quota=quota_spec,
    )
    task = asyncio.create_task(
        repository.fast.write_tx(lambda conn: settle_success_sync(conn, settle_req))
    )
    try:
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            try:
                await task
            except Exception:
                logger.exception("Cancelled fast settlement failed")
            else:
                _mark_fast_settled(send, budget_settle, mark_budget_settled)
            raise
        _mark_fast_settled(send, budget_settle, mark_budget_settled)
    finally:
        finish = getattr(send.reservation, "finish", None)
        if callable(finish):
            finish()
    return True


def _mark_fast_settled(send: _DispatchSend, budget_settle: Any, mark_budget_settled: Any) -> None:
    send.finalized = True
    send.resolved = True
    if budget_settle is not None:
        mark_budget_settled(send.reservation)


async def _record_success_telemetry_for(
    repository: SQLiteRepository | None,
    adapter: ProviderAdapter,
    attribution: ExecutionAttribution,
    operation: UsageOperation,
    latency_ms: int,
    binding: AttemptBinding | None,
    response: SearchResponse | FetchResponse,
    *,
    request: SearchRequest | FetchRequest | None,
    limits: "ProviderLimitsService | None",
    credential_id: UUID | None,
    upstream_pool_id: UUID | None,
) -> None:
    """Record success telemetry and local quota state for one completed call."""

    await record_response_telemetry(
        repository,
        response,
        attribution=attribution,
        latency_ms=_measured_latency_ms(adapter.name, latency_ms),
        binding=binding,
        queue_wait_ms=consume_queue_wait(),
        auth_mode=_adapter_auth_mode(adapter),
        request=request,
        limits=limits,
    )
    await _record_adapter_quota(
        repository,
        adapter,
        "quota_after_success",
        response,
        operation=operation,
        credential_id=credential_id,
        upstream_pool_id=upstream_pool_id,
        limits=limits,
    )


async def _record_failure_telemetry_for(
    repository: SQLiteRepository | None,
    adapter: ProviderAdapter,
    attribution: ExecutionAttribution,
    operation: UsageOperation,
    latency_ms: int,
    binding: AttemptBinding | None,
    failure: BaseException,
    *,
    request: SearchRequest | FetchRequest | None,
    limits: "ProviderLimitsService | None",
    credential_id: UUID | None,
    upstream_pool_id: UUID | None,
    credential_generation: int | None = None,
) -> None:
    """Record failure telemetry, health, cooldown, and terminal 402 state."""

    exc = failure
    if not isinstance(exc, Exception):
        return
    await _record_failure_usage(
        repository,
        attribution=attribution,
        provider=adapter.name,
        operation=operation,
        latency_ms=_measured_latency_ms(adapter.name, latency_ms),
        binding=binding,
        queue_wait_ms=consume_queue_wait(),
        failure=exc,
        auth_mode=_adapter_auth_mode(adapter),
    )
    await record_failure_telemetry(
        repository,
        provider=adapter.name,
        credential_id=credential_id,
    )
    await _record_vendor_cooldown(
        limits,
        adapter,
        exc,
        operation=operation,
        credential_id=credential_id,
        upstream_pool_id=upstream_pool_id,
    )
    provider_error = getattr(exc, "error", None)
    status = getattr(provider_error, "status_code", None)
    error_quota = await _record_adapter_quota(
        repository,
        adapter,
        "quota_after_error",
        status,
        operation=operation,
        error=provider_error if isinstance(provider_error, ProviderError) else None,
        credential_id=credential_id,
        upstream_pool_id=upstream_pool_id,
    )
    from polyweb.services.settlement import record_scrapecreators_key_402_quota

    await record_scrapecreators_key_402_quota(
        repository,
        provider_error=provider_error,
        credential_id=credential_id,
        credential_generation=credential_generation,
    )
    if _terminal_quota_402(exc) and limits is not None:
        with contextlib.suppress(Exception):
            await _record_terminal_402_with_reset(
                repository,
                limits,
                adapter,
                error_quota,
                credential_id=credential_id,
                upstream_pool_id=upstream_pool_id,
            )


async def _reserve_attempt(reserve: Callable[[], Awaitable[Any]] | None) -> Any:
    """Reserve strict capacity for one attempt, or raise a typed failure.

    A denial (window or concurrency shortage) propagates unchanged before any
    vendor I/O; a store failure becomes :class:`LimitStoreUnavailable`, so a
    failed capacity check rejects the execution instead of admitting blindly.
    """

    if reserve is None:
        return None
    try:
        return await reserve()
    except LimitStoreUnavailable:
        raise
    except ExecutionError:
        # A typed local refusal (queue expiry, revoked authority, changed
        # binding) keeps its own shape so transports can project it.
        raise
    except LimitDeniedError:
        raise
    except Exception as error:
        raise LimitStoreUnavailable("pool cap reservation") from error


def _adapter_auth_mode(adapter: ProviderAdapter) -> AuthMode:
    """Return an adapter's limit rail, defaulting to the keyed rail."""

    mode = getattr(adapter, "limit_auth_mode", None)
    return mode if isinstance(mode, AuthMode) else AuthMode.KEYED


def _resolve_attempt_context(
    context: "LimitCallContext | None",
    *,
    provider: str,
    operation: LimitOperation,
    auth_mode: AuthMode,
    request: SearchRequest | FetchRequest | None,
) -> LimitCallContext:
    """Validate a caller-supplied limit context or create a fresh legacy one."""

    if context is None:
        return LimitCallContext(
            provider=provider,
            operation=operation,
            auth_mode=auth_mode,
            attempt_id=uuid4().hex,
            request=request,
            requested_at=datetime.now(UTC),
        )
    if (context.provider, context.operation, context.auth_mode) != (provider, operation, auth_mode):
        # Abort on a mismatched preview context; legacy owns its context.
        raise LimitStoreUnavailable(provider)
    return context


async def _admit_call(
    limits: "ProviderLimitsService | None",
    adapter: ProviderAdapter,
    operation: UsageOperation,
    request: SearchRequest | FetchRequest | None,
    *,
    context: "LimitCallContext | None" = None,
) -> Any:
    """Reserve funds and rate capacity for one call, or raise a local denial.

    An execution service supplies ``context`` with its own attempt id and the
    trusted attribution; the legacy path builds an unattributed context.
    """

    if limits is None or operation is UsageOperation.COST_ESTIMATE:
        return None
    auth_mode = _adapter_auth_mode(adapter)
    limit_operation = LimitOperation(operation.value)
    if not limits.supports(adapter.name, limit_operation, auth_mode):
        # A synthetic adapter without a catalog record stays ungated.
        return None
    attempt_context = _resolve_attempt_context(
        context,
        provider=adapter.name,
        operation=limit_operation,
        auth_mode=auth_mode,
        request=request,
    )
    try:
        return await limits.admit(attempt_context)
    except LimitDeniedError:
        raise
    except Exception as error:
        raise LimitStoreUnavailable(adapter.name) from error


async def _finalize_failure(
    limits: "ProviderLimitsService | None",
    admission: Any,
    error: Exception,
    *,
    request: SearchRequest | FetchRequest | None,
    adapter: ProviderAdapter | None = None,
) -> None:
    """Settle one failed legacy-path admission through the native failure rule."""

    if limits is None or admission is None:
        return
    await _finalize_native_failure(limits, admission, error, request=request, adapter=adapter)


async def _record_terminal_402_with_reset(
    repository: SQLiteRepository | None,
    limits: "ProviderLimitsService",
    adapter: ProviderAdapter,
    error_quota: QuotaSnapshot | None,
    *,
    credential_id: UUID | None,
    upstream_pool_id: UUID | None,
) -> None:
    auth_mode = _adapter_auth_mode(adapter)
    reset_at = error_quota.reset_at if error_quota is not None else None
    if (
        reset_at is None
        and adapter.name == ProviderName.KEENABLE.value
        and auth_mode is AuthMode.KEYED
    ):
        day = await resolve_manual_reset_day(
            repository, ProviderName.KEENABLE, credential_id=credential_id, pool_id=upstream_pool_id
        )
        reset_at = next_monthly_reset(datetime.now(UTC), reset_day=day) if day else None
    fn = limits.record_terminal_402
    kw: dict[str, Any] = {"credential_id": credential_id, "upstream_pool_id": upstream_pool_id}
    if reset_at is not None and "reset_at" in inspect.signature(fn).parameters:
        kw["reset_at"] = reset_at
    await fn(adapter.name, auth_mode, **kw)


def _is_caller_bad_request(exc: BaseException) -> bool:
    """Return whether one failure is a caller-caused 400/422 ``bad_request``.

    Invalid caller inputs (for example Brave ``llm_context`` + ``offset``,
    Parallel ``extra_bundles``, or an upstream 400/422 validation rejection)
    reflect the request rather than provider health, so they must not degrade
    global provider health or provider failure rates. Genuine upstream failures
    (5xx, network/timeout, 401/402/403/429, or ``invalid_response``) return
    ``False`` and continue updating provider health normally.
    """

    if not isinstance(exc, ProviderOperationError):
        return False
    error = exc.error
    if error.code == "bad_request":
        return True
    return error.status_code in (400, 422) and error.code != "invalid_response"


def _terminal_quota_402(exc: BaseException) -> bool:
    """Return whether one failure is a terminal vendor out-of-credits 402.

    The shape mirrors ``_terminal_quota_402`` in ``routers/api.py``: a
    ``ProviderOperationError`` whose stored error names ``code="quota_exhausted"``
    and ``status_code=402`` for providers with credit pools (Tavily, Firecrawl,
    Exa, and keyed Keenable, whose 402 ``insufficient_credits`` must not be
    retried). The monitoring layer must not import from the router, so the
    predicate is repeated here.
    """

    if not isinstance(exc, ProviderOperationError):
        return False
    error = exc.error
    if error.code != "quota_exhausted" or error.status_code != 402:
        return False
    if error.provider == "scrapecreators":
        return bool(error.details.get("scope") == "team")
    return error.provider in ("tavily", "firecrawl", "exa", "keenable", "serper")


def _charged_native(details: dict[str, Any]) -> Decimal | None:
    """Return a confirmed native charge reported by an adapter failure."""

    value = details.get("native_credits")
    if value is None or isinstance(value, bool):
        return None
    try:
        return Decimal(str(value))
    except (ArithmeticError, ValueError):
        return None


def _vendor_retry_after_seconds(details: dict[str, Any]) -> int | None:
    """Return a real, finite, nonnegative integer Retry-After delay.

    Bools are rejected even though ``bool`` subclasses ``int``; any other
    shape yields ``None``."""

    value = details.get("retry_after_seconds")
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


async def _record_vendor_cooldown(
    limits: "ProviderLimitsService | None",
    adapter: ProviderAdapter,
    error: Exception,
    *,
    operation: UsageOperation | None = None,
    credential_id: UUID | None = None,
    upstream_pool_id: UUID | None = None,
) -> None:
    """Record a vendor 429 as rate-state cooldown; additive and never raising.

    Only a vendor response carries the normalized 429 with its Retry-After
    seconds: the local denial raised before the vendor call exits in
    :func:`_admit_call` and never reaches the failure path of
    :func:`tracked_call`. The rate-service write stays defensive - a missing
    service or method, or a failed write, is skipped without touching the
    recorded failure.
    """

    if limits is None:
        return
    provider_error = getattr(error, "error", None)
    if (
        not isinstance(provider_error, ProviderError)
        or provider_error.status_code != 429
        or provider_error.code == "quota_exhausted"
    ):
        return
    retry_after = _vendor_retry_after_seconds(provider_error.details)
    if retry_after is None:
        return
    record = getattr(getattr(limits, "rate_limits", None), "record_vendor_cooldown", None)
    if not callable(record):
        return
    kwargs: dict[str, Any] = {
        "provider": adapter.name,
        "auth_mode": _adapter_auth_mode(adapter),
        "retry_after_seconds": retry_after,
        "attempted_at": datetime.now(UTC),
        "credential_id": credential_id,
        "upstream_pool_id": upstream_pool_id,
    }
    params = inspect.signature(record).parameters
    accepts_varkw = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())
    if (
        operation is not None
        and operation is not UsageOperation.COST_ESTIMATE
        and ("operation" in params or accepts_varkw)
    ):
        kwargs["operation"] = LimitOperation(operation.value)
    if provider_error.details.get("reason") == "invalid_or_usage_limit" and (
        "bucket_kind" in params or accepts_varkw
    ):
        kwargs["bucket_kind"] = "invalid_or_usage"
    with contextlib.suppress(Exception):
        await record(**kwargs)


# Cache-only quota contract: a ``quota()`` read in this module must never
# issue vendor I/O in the request path. Tavily spends its documented usage
# endpoint budget only through the scheduler-driven ``usage_snapshot``
# (services/limits_sync.py); every read below is a cached snapshot or an
# unknown state, and the ``quota_after_success``/``quota_after_error``
# projections are local recomputes over cached state that never poll the
# vendor.
async def refresh_quotas(
    repository: SQLiteRepository | None,
    adapters: Sequence[ProviderAdapter],
    *,
    force: bool = False,
    now: datetime | None = None,
    scopes: Mapping[int, ProviderObservationScope] | None = None,
    limits: "ProviderLimitsService | None" = None,
    return_snapshots: bool = True,
) -> list[QuotaSnapshot]:
    """Poll quota-capable adapters once per bounded TTL and persist snapshots."""

    if repository is None:
        return []
    observed_at = now or datetime.now(UTC)
    snapshots: list[QuotaSnapshot] = []
    for adapter in adapters:
        try:
            if not adapter.capabilities.quota:
                continue
            scope = scopes.get(id(adapter)) if scopes is not None else None
            if (
                scope is not None
                and limits is not None
                and (type(adapter).usage_snapshot is not ProviderAdapter.usage_snapshot)
            ):
                from polyweb.services.limits_sync import LimitSyncService

                def scoped_adapters(adapter: ProviderAdapter = adapter) -> list[ProviderAdapter]:
                    return [adapter]

                sync_result = await LimitSyncService(
                    repository.limits,
                    limits,
                    scoped_adapters,
                    scope=scope,
                    quota_repository=repository,
                ).sync_provider(adapter.name, observed_at)
                if not return_snapshots:
                    delay = (
                        (sync_result.next_sync_at - observed_at).total_seconds()
                        if sync_result.next_sync_at is not None
                        else float(_quota_failure_backoff_seconds())
                    )
                    _record_quota_cooldown(repository, scope, delay)
                    continue
                snapshot = await repository.latest_quota(
                    adapter.name, credential_id=scope.credential_id, pool_id=scope.upstream_pool_id
                )
            else:
                snapshot = await _poll_one_quota(
                    repository,
                    adapter,
                    force,
                    observed_at,
                    scope,
                    return_snapshot=return_snapshots,
                )
                if not return_snapshots and scope is not None:
                    _record_quota_cooldown(
                        repository, scope, float(_quota_failure_backoff_seconds())
                    )

        except Exception:
            logger.warning("quota poll could not be completed")
            continue
        if snapshot is not None:
            snapshots.append(snapshot)
    return snapshots


async def _cached_quota_snapshot(
    repository: SQLiteRepository,
    adapter: ProviderAdapter,
    scope: ProviderObservationScope | None,
    *,
    return_snapshot: bool,
) -> QuotaSnapshot | None:
    if not return_snapshot:
        return None
    try:
        if scope is None:
            return await repository.latest_quota(adapter.name)
        return await repository.latest_quota(
            adapter.name, credential_id=scope.credential_id, pool_id=scope.upstream_pool_id
        )
    except Exception:
        return None


async def _poll_one_quota(
    repository: SQLiteRepository,
    adapter: ProviderAdapter,
    force: bool,
    observed_at: datetime,
    scope: ProviderObservationScope | None = None,
    *,
    return_snapshot: bool = True,
) -> QuotaSnapshot | None:
    scope_key = scope.model_dump_json() if scope is not None else ""
    cache_key = (id(repository), id(adapter), scope_key)
    credential_id = scope.credential_id if scope is not None else None
    pool_id = scope.upstream_pool_id if scope is not None else None
    lock = _quota_poll_locks.setdefault(cache_key, asyncio.Lock())
    was_running = lock.locked()
    async with lock:
        failure_at = _quota_failure_cache.get(cache_key)
        if failure_at is not None:
            backoff = timedelta(seconds=_quota_failure_backoff_seconds())
            if observed_at - failure_at < backoff:
                return await _cached_quota_snapshot(
                    repository, adapter, scope, return_snapshot=return_snapshot
                )
            _quota_failure_cache.pop(cache_key, None)
        cached_at = _quota_poll_cache.get(cache_key)
        ttl = _quota_ttl_seconds()
        within_ttl = cached_at is not None and observed_at - cached_at < timedelta(seconds=ttl)
        if within_ttl and (not force or was_running):
            return await _cached_quota_snapshot(
                repository, adapter, scope, return_snapshot=return_snapshot
            )
        try:
            snapshot = await adapter.quota()
        except Exception:
            _quota_failure_cache[cache_key] = observed_at
            return None
        if snapshot is None:
            return None
        try:
            if scope is None:
                await repository.record_quota(snapshot)
            else:
                await repository.record_quota(
                    snapshot,
                    credential_id=credential_id,
                    pool_id=pool_id,
                    credential_generation=scope.credential_generation,
                )
        except Exception:
            _quota_failure_cache[cache_key] = observed_at
            return None
        _quota_failure_cache.pop(cache_key, None)
        _quota_poll_cache[cache_key] = observed_at
        return snapshot


def normalize_degenerate_quota(snapshot: QuotaSnapshot) -> QuotaSnapshot:
    """Return a copy that treats a zero quota limit as unknown."""

    if snapshot.limit == Decimal("0"):
        return snapshot.model_copy(update={"remaining": None, "limit": None, "reset_at": None})
    return snapshot.model_copy()


def _free_zero_due(provider: str, snapshot: QuotaSnapshot, now: datetime) -> bool:
    """Return True when a terminal free zero has passed its reset instant.

    Covers monthly-resetting free allowances (Tavily, Firecrawl, Exa, keyed
    Keenable on its organization creation day, Parallel) and Tinyfish's daily
    00:00 UTC free-allowance reset. The stored exhaustion mark (``vendor_402``
    or the generic ``exhaustion`` flag) identifies the terminal zero; the reset
    instant is the only trigger, so no vendor read is needed to expire it.
    """

    if (
        provider not in ("tavily", "firecrawl", "exa", "tinyfish", "keenable", "parallel")
        or snapshot.remaining != Decimal("0")
        or snapshot.reset_at is None
    ):
        return False
    metadata = snapshot.metadata
    exhausted = metadata.get("vendor_402") is True or metadata.get("exhaustion") is True
    return exhausted and now >= snapshot.reset_at


def is_hard_quota_exhausted(
    provider: str,
    quota: QuotaSnapshot,
    *,
    now: datetime | None = None,
) -> bool:
    """Return whether a known positive allowance or observed exhaustion has reached a hard zero.

    Soft zeros and terminal free zeros whose reset instant has elapsed (monthly
    resets for Tavily/Firecrawl/Exa/Keenable/Parallel, daily 00:00 UTC reset
    for Tinyfish) do not block routing or leg admission.
    """

    bounded = quota.limit is not None and quota.limit > Decimal("0")
    observed_exhaustion = quota.source is QuotaSource.OBSERVED and bool(
        quota.metadata.get("exhaustion")
    )
    authoritative_prepaid_zero = (
        provider == "scrapecreators" and quota.source is QuotaSource.AUTHORITATIVE
    )
    return (
        quota.remaining == Decimal("0")
        and (bounded or observed_exhaustion or authoritative_prepaid_zero)
        and not is_soft_quota_zero(provider, quota)
        and not _free_zero_due(provider, quota, now or datetime.now(UTC))
    )


def is_observed_402_exhaustion(
    provider: str,
    quota: QuotaSnapshot,
    *,
    now: datetime | None = None,
) -> bool:
    """Return whether ``quota`` records an active observed vendor-402 funds exhaustion.

    Unlike generic quota-only zeros (which exclude a leg as ineligible / 503),
    an active observed 402 records confirmed provider funds exhaustion that
    surfaces locally as a 402 ``budget_exhausted`` denial (and as a failed
    fanout waterfall leg) without issuing another vendor attempt.
    """

    if not is_hard_quota_exhausted(provider, quota, now=now):
        return False
    if provider == "scrapecreators" and quota.source is QuotaSource.AUTHORITATIVE:
        return True
    return bool(
        quota.source is QuotaSource.OBSERVED
        and (
            quota.metadata.get("vendor_402") is True
            or quota.metadata.get("exhaustion_status") == 402
        )
    )


async def _expire_free_zero(
    repository: SQLiteRepository, snapshot: QuotaSnapshot, now: datetime
) -> QuotaSnapshot:
    """Persist and return the snapshot that expires Tavily's free zero.

    The cleared view keeps every metadata mark plus ``free_zero_expired`` and
    reports an unknown remaining balance; a failed write keeps the stored zero.
    """

    cleared = snapshot.model_copy(
        update={
            "remaining": None,
            "observed_at": now,
            "metadata": {**snapshot.metadata, "free_zero_expired": True},
        }
    )
    try:
        await repository.record_quota(cleared)
    except Exception:
        return snapshot
    return cleared


async def _expire_soft_zero(
    repository: SQLiteRepository, provider: str, snapshot: QuotaSnapshot
) -> QuotaSnapshot:
    """Persist and return the snapshot that clears a proven-soft zero.

    The clear path behind :func:`effective_quota`: a later successful usage
    event proves the balance, so the zero is marked non-soft and the unknown
    state is stored.
    Persistence failures raise; callers keep their stored snapshot.
    """

    events = await repository.list_provider_usage(provider=provider)
    successful = [
        event
        for event in events
        if event.status is UsageStatus.SUCCESS and event.observed_at > snapshot.observed_at
    ]
    if not successful:
        return snapshot
    cleared = snapshot.model_copy(
        update={
            "remaining": None,
            "observed_at": max(event.observed_at for event in successful),
            "metadata": {**snapshot.metadata, "soft_zero": False},
        }
    )
    await repository.record_quota(cleared)
    return cleared


async def effective_quota(
    repository: SQLiteRepository | None,
    provider: str,
    *,
    now: datetime | None = None,
) -> QuotaSnapshot | None:
    """Return the routable quota view with stale zero states expired locally.

    No vendor read happens on this path: Parallel's soft zero clears once a
    later successful event proves balance, and terminal free zeros expire at
    their monthly or daily 00:00 UTC reset instant.
    """

    if repository is None:
        return None
    observed_at = now or datetime.now(UTC)
    snapshot = await repository.latest_quota(provider)
    if snapshot is None:
        return None
    snapshot = normalize_degenerate_quota(snapshot)
    if snapshot.remaining != Decimal("0"):
        return snapshot
    if _free_zero_due(provider, snapshot, observed_at):
        return await _expire_free_zero(repository, snapshot, observed_at)
    if not is_soft_quota_zero(provider, snapshot):
        return snapshot
    try:
        return await _expire_soft_zero(repository, provider, snapshot)
    except Exception:
        return snapshot


async def _is_stale_scrapecreators_quota(
    repository: SQLiteRepository,
    snapshot: QuotaSnapshot,
    *,
    limits: "ProviderLimitsService | None",
    credential_id: UUID | None,
    upstream_pool_id: UUID | None,
) -> bool:
    """Return True when a ScrapeCreators inline quota snapshot was superseded in native storage."""

    if (
        snapshot.provider != "scrapecreators"
        or snapshot.source is not QuotaSource.OBSERVED
        or snapshot.metadata.get("vendor_402") is True
        or snapshot.remaining is None
        or limits is None
    ):
        return False
    base = limits.observation_pool_id("scrapecreators", AuthMode.KEYED)
    if base is None:
        return False
    if upstream_pool_id is not None:
        pool_id = f"{base}#pool:{upstream_pool_id}"
    elif credential_id is not None:
        pool_id = f"{base}#cred:{credential_id}"
    else:
        pool_id = base
    pool = await repository.limits.get_pool(pool_id)
    if pool is None or pool.remaining is None:
        return False
    if (
        pool.source == "vendor_402"
        and pool.remaining == Decimal("0")
        and snapshot.remaining == Decimal("0")
    ):
        return True
    return snapshot.remaining != pool.remaining


async def _record_adapter_quota(
    repository: SQLiteRepository | None,
    adapter: ProviderAdapter,
    method_name: str,
    argument: object,
    *,
    operation: UsageOperation | None = None,
    error: ProviderError | None = None,
    credential_id: UUID | None = None,
    upstream_pool_id: UUID | None = None,
    limits: "ProviderLimitsService | None" = None,
) -> QuotaSnapshot | None:
    """Persist local quota state exposed by an adapter without vendor polling.

    A quota snapshot written through a credential-scoped attempt is attributed
    to that credential, so one credential's balance never becomes another
    credential's routing state.
    """

    if repository is None:
        return None
    method = getattr(adapter, method_name, None)
    if not callable(method):
        return None
    try:
        parameters = inspect.signature(method).parameters
        kwargs: dict[str, Any] = {}
        if operation is not None and "operation" in parameters:
            kwargs["operation"] = operation
        if error is not None and "error" in parameters:
            kwargs["error"] = error
        result = method(argument, **kwargs)
        snapshot = await result if inspect.isawaitable(result) else result
        if isinstance(snapshot, QuotaSnapshot):
            if await _is_stale_scrapecreators_quota(
                repository,
                snapshot,
                limits=limits,
                credential_id=credential_id,
                upstream_pool_id=upstream_pool_id,
            ):
                return None
            # A key-scoped exhaustion (e.g. You.com spend_cap_exceeded) affects
            # only that API key, never a shared upstream account pool.
            target_pool_id = (
                None
                if credential_id is not None and snapshot.metadata.get("scope") == "key"
                else upstream_pool_id
            )
            await repository.record_quota(
                snapshot, credential_id=credential_id, pool_id=target_pool_id
            )
            return snapshot
    except Exception:
        logger.warning("local quota state could not be persisted")
    return None


async def latency_p95_ms(
    repository: SQLiteRepository | None, provider: str, *, window: int = 100
) -> int | None:
    """Return the nearest-rank 95th percentile latency for ``provider``.

    Samples are the last ``window`` measured (non-null) latencies in the usage
    ledger. ``None`` is reported when no samples exist; read failures degrade
    to ``None`` without raising."""

    if repository is None:
        return None
    try:
        samples = await repository.recent_latencies(provider, limit=window)
    except Exception:
        logger.warning("latency sample read could not be collected")
        return None
    if not samples:
        return None
    ordered = sorted(samples)
    rank = math.ceil(0.95 * len(ordered))
    return ordered[rank - 1]


async def collect_stats(
    repository: SQLiteRepository | None,
    *,
    adapter_names: Sequence[str] = (),
    recent_limit: int = DEFAULT_RECENT_LIMIT,
    limits: "ProviderLimitsService | None" = None,
) -> StatsResponse:
    """Read the monitoring snapshot; every read path is failure-safe."""

    if repository is None:
        return _empty_stats()
    try:
        totals = await repository.installation_usage_totals()
        recent = await repository.recent_installation_usage(limit=recent_limit)
        providers = sorted(
            set(adapter_names)
            | {total.provider for total in totals}
            | {event.provider for event in recent}
        )
        latest_quota = await _latest_quotas(repository, providers, totals=totals)
        latest_health = await _latest_health(repository, providers)
    except Exception:
        logger.warning("monitoring reads could not be collected")
        return _empty_stats()
    crd_totals = await _crd_usage_totals(limits)
    return StatsResponse(
        notice=MONITORING_NOTICE,
        usage_totals=_contract_totals(totals),
        recent_usage=_contract_recent(recent),
        latest_quota=latest_quota,
        latest_health=_contract_health(latest_health),
        spend_totals=[USDUsageTotal.model_validate(row) for row in crd_totals],
    )


def clamp_recent_limit(limit: int) -> int:
    return min(max(limit, 1), MAX_RECENT_LIMIT)


async def _require_usage_read(
    repository: SQLiteRepository, actor: UserPrincipal, project_id: UUID
) -> None:
    """Require live project ``usage.read``; unknown projects are not found."""

    async def operation(session: AsyncSession) -> None:
        await require_project_permission(
            session,
            ScopedAuthorizationService(repository),
            actor,
            project_id,
            PermissionAction.USAGE_READ,
        )

    await run_control_read(repository, operation)


async def _project_usage_rows(
    repository: SQLiteRepository,
    *,
    project_id: UUID,
    recent_limit: int,
    since: datetime | None = None,
    until: datetime | None = None,
    provider: str | None = None,
) -> tuple[
    list[UsageTotal | LegacyUsageTotal],
    list[UsageAnalyticsRow],
    list[UsageEvent],
    dict[tuple[str, UsageOperation], int],
    dict[tuple[str, UsageOperation], um.PendingMeteringSummary],
]:
    retries: dict[tuple[str, UsageOperation], int] = {}
    try:
        totals, rows = await repository.project_usage_window_data(
            project_id=project_id,
            since=since,
            until=until,
            provider=provider,
            retries=retries,
        )
        recent = await repository.recent_project_usage(
            project_id=project_id,
            limit=clamp_recent_limit(recent_limit),
            since=since,
            until=until,
            provider=provider,
        )
        async with repository.session() as session:
            pending = await pending_metering_for_project(
                session,
                project_id=project_id,
                since=since,
                until=until,
                provider=provider,
            )
    except Exception as error:
        logger.warning("project usage reads could not be collected")
        raise ControlStorageUnavailable("project usage is unavailable") from error
    return totals, rows, recent, retries, pending


async def collect_project_usage(
    repository: SQLiteRepository,
    actor: UserPrincipal,
    project_id: UUID,
    *,
    recent_limit: int = DEFAULT_RECENT_LIMIT,
    window: um.UsageWindow = um.UsageWindow.ALL,
    provider: str | None = None,
    now: datetime | None = None,
) -> ProjectUsageResponse:
    """Return the authorized project's windowed usage totals, rollups, and recent ledger."""

    await _require_usage_read(repository, actor, project_id)
    window_start, window_end = um.resolve_usage_window(window, now or datetime.now(UTC))
    clean_provider = provider.strip() or None if provider is not None else None
    totals, analytics_rows, recent, retries, pending = await _project_usage_rows(
        repository,
        project_id=project_id,
        recent_limit=recent_limit,
        since=window_start,
        until=window_end,
        provider=clean_provider,
    )
    rollups = build_usage_analytics(
        analytics_rows,
        window=window,
        window_start=window_start,
        window_end=window_end,
        retry_counts=retries,
        pending_metering=pending,
    )
    return ProjectUsageResponse(
        project_id=project_id,
        totals=_contract_totals(totals),
        recent_usage=_contract_recent(recent),
        generated_at=window_end,
        window=window,
        window_start=window_start,
        window_end=window_end,
        summary=rollups.summary,
        by_provider=rollups.by_provider,
        by_operation=rollups.by_operation,
        daily_buckets=rollups.daily_buckets,
    )


async def _crd_usage_totals(
    limits: "ProviderLimitsService | None",
) -> list[CRDUsageTotal]:
    """Read the credit-unit totals best effort; a failure yields no totals."""

    if limits is None:
        return []
    try:
        return await limits.usage_totals()
    except Exception:
        logger.warning("credit-unit totals could not be collected")
        return []


def _brave_request_success_total(
    totals: Sequence[UsageTotal | LegacyUsageTotal],
) -> Decimal:
    """Sum Brave REQUEST success units without mixing other dimensions."""
    total = Decimal("0")
    for item in totals:
        if item.provider != "brave":
            continue
        if getattr(item, "unit_kind", None) is not UnitKind.REQUEST:
            continue
        total += item.total_units
    return total


def _enrich_brave_snapshot(snapshot: QuotaSnapshot, success_total: Decimal) -> QuotaSnapshot:
    """Attach derived USD spend metadata without touching throttle fields."""
    if snapshot.provider != "brave":
        return snapshot
    metadata: dict[str, Any] = dict(snapshot.metadata)
    metadata.setdefault("cost_per_req", COST_USD_PER_REQUEST)
    metadata.setdefault("allowance_usd", FREE_CREDITS_USD)
    try:
        metadata["spend_usd"] = brave_spend_usd(success_total)
    except (ArithmeticError, TypeError, ValueError):
        return snapshot.model_copy(update={"metadata": metadata})
    return snapshot.model_copy(update={"metadata": metadata})


async def _latest_quotas(
    repository: SQLiteRepository,
    providers: Sequence[str],
    *,
    totals: Sequence[UsageTotal | LegacyUsageTotal],
) -> list[QuotaSnapshot]:
    """Return each provider's newest quota snapshot, keeping its provenance."""
    brave_total = _brave_request_success_total(totals)
    snapshots: list[QuotaSnapshot] = []
    for provider in providers:
        snapshot = await repository.latest_quota(provider)
        if snapshot is not None:
            normalized = normalize_degenerate_quota(snapshot)
            if normalized.provider == "brave":
                normalized = _enrich_brave_snapshot(normalized, brave_total)
            snapshots.append(normalized)
    return snapshots


async def _latest_health(
    repository: SQLiteRepository, providers: Sequence[str]
) -> list[ProviderHealth]:
    """Return one intentional aggregate health entry per provider.

    The aggregate combines the newest observation of every credential scope
    with the newest provider-wide fact. The worst status wins (unavailable
    over degraded over unknown over healthy), so a degraded credential is
    never hidden while the aggregate still exposes no credential ids or
    diagnostic messages. A failed aggregate read degrades to no entry.
    """

    loader = getattr(repository, "latest_health_scopes", None)
    try:
        if callable(loader):
            observations = await loader(providers)
        else:
            observations = [
                observation
                for provider in providers
                if (observation := await repository.latest_health(provider)) is not None
            ]
    except Exception:
        return []
    severity = {
        HealthStatus.HEALTHY: 0,
        HealthStatus.UNKNOWN: 1,
        HealthStatus.DEGRADED: 2,
        HealthStatus.UNAVAILABLE: 3,
    }
    aggregated: dict[str, ProviderHealth] = {}
    for observation in observations:
        current = aggregated.get(observation.provider)
        if (
            current is None
            or severity[observation.status] > severity[current.status]
            or (
                severity[observation.status] == severity[current.status]
                and observation.checked_at > current.checked_at
            )
        ):
            aggregated[observation.provider] = observation
    return [aggregated[provider] for provider in providers if provider in aggregated]


def _contract_totals(
    totals: Sequence[UsageTotal | LegacyUsageTotal],
) -> list[ProviderUsageTotal]:
    """Convert storage usage totals into their contract model."""

    return [
        ProviderUsageTotal(
            provider=total.provider,
            operation=total.operation,
            total_units=total.total_units,
            event_count=total.event_count,
            unit_kind=getattr(total, "unit_kind", None),
            cost_usd=total.cost_usd,
            cost_estimated=total.cost_estimated,
            unpriced_event_count=total.unpriced_event_count,
        )
        for total in totals
    ]


def _contract_recent(events: Sequence[UsageEvent]) -> list[RecentUsageEntry]:
    """Convert usage events into their privacy-projected entry model."""

    return [
        RecentUsageEntry(
            provider=event.provider,
            operation=event.operation,
            units=event.units,
            observed_at=event.observed_at,
            latency_ms=event.latency_ms,
            status=event.status,
            unit_kind=event.unit_kind,
            display_unit=event.display_unit,
        )
        for event in events
    ]


def _contract_health(observations: Sequence[ProviderHealth]) -> list[LatestHealthEntry]:
    """Convert health observations into their privacy-projected entry model."""

    return [
        LatestHealthEntry(
            provider=observation.provider,
            status=observation.status,
            checked_at=observation.checked_at,
        )
        for observation in observations
    ]


def _empty_stats() -> StatsResponse:
    """Return the empty monitoring snapshot used before any read succeeds."""

    return StatsResponse(
        notice=MONITORING_NOTICE,
        usage_totals=[],
        recent_usage=[],
        latest_quota=[],
        latest_health=[],
    )
