"""Price recorded usage events in USD from vendor reports or the provider catalog.

The pricing is pure: it reads one usage event and the static provider limit
catalog and never touches storage or the network. A vendor-reported USD charge
is kept as reported, and so is a call the vendor reports as unpaid (drawn on a
free allowance), which costs nothing; every other price is an estimate. An event
whose price is unknown returns ``None`` so unknown cost never becomes zero.
"""

from datetime import datetime
from decimal import Decimal
from functools import lru_cache
from typing import TYPE_CHECKING

from polyweb.adapters.parallel import request_cost_usd as parallel_request_cost_usd
from polyweb.adapters.parallel import usage_event_cost_usd as parallel_usage_cost_usd
from polyweb.configuration.provider_limits import provider_limit_defaults
from polyweb.infrastructure.trace_payloads import _failure_billing
from polyweb.models.contracts import (
    CostSource,
    FetchRequest,
    ProviderError,
    QuotaSource,
    SearchRequest,
    UnitKind,
    UsageCost,
    UsageEvent,
    UsageOperation,
    UsageStatus,
)
from polyweb.models.provider_limits import (
    AuthMode,
    CRDPriceProfile,
    LimitOperation,
    ProviderLimitRecord,
)
from polyweb.services.credit_units import request_native_cost
from polyweb.services.pool_budget import failure_price

if TYPE_CHECKING:
    from polyweb.services.provider_limits import ProviderLimitsService

__all__ = ["catalog_usage_event", "failed_attempt_cost", "usage_cost"]

_DISPLAY_UNITS = {
    UnitKind.REQUEST: "requests",
    UnitKind.CREDIT: "credits",
    UnitKind.USD: "USD",
    UnitKind.FREE: "free",
}


def _explicit_event_cost(
    ev: UsageEvent, mode: AuthMode, profile: CRDPriceProfile | None = None, *, pos: bool = False
) -> UsageCost | None:
    if (profile and profile.native_usd_per_unit is None) or mode is not AuthMode.KEYED:
        return None
    if (c := ev.cost_usd) is None or not c.is_finite() or (c <= 0 if pos else c < 0):
        return None
    est = _is_estimated(ev.metadata)
    src = ev.cost_source or (CostSource.ESTIMATED if est else CostSource.REPORTED)
    return UsageCost(usd=c, source=src)


def usage_cost(
    event: UsageEvent,
    *,
    auth_mode: AuthMode = AuthMode.KEYED,
    conversion_profile: CRDPriceProfile | None = None,
) -> UsageCost | None:
    """Return the USD cost of ``event`` on the ``auth_mode`` rail, or ``None`` when unknown.

    When ``conversion_profile`` is supplied (for example a live Business or
    Enterprise pack profile from :class:`ProviderLimitsService`), its exact
    ``native_usd_per_unit`` overrides the static catalog default without
    silently falling back to a default pack price when ``None``.
    """

    if event.status is UsageStatus.FAILURE and event.units == 0:
        return _explicit_event_cost(event, auth_mode, conversion_profile, pos=True)
    if event.unit_kind is UnitKind.USD:
        return UsageCost(
            usd=event.units,
            source=CostSource.ESTIMATED if _is_estimated(event.metadata) else CostSource.REPORTED,
        )
    if event.unit_kind is UnitKind.FREE:
        return UsageCost(usd=Decimal("0"), source=CostSource.ESTIMATED)
    if event.metadata.get("paid") is False:
        # The vendor reports that the call drew on its free allowance (Keenable's
        # per-call ``paid`` flag), so nothing was charged whatever the list price.
        return UsageCost(usd=Decimal("0"), source=CostSource.REPORTED)
    explicit = _metadata_cost(event.metadata.get("cost_usd"))
    if explicit is not None:
        return UsageCost(usd=explicit, source=CostSource.ESTIMATED)
    if _is_parallel_sku_event(event):
        parallel = parallel_usage_cost_usd(event)
        if parallel is None:
            return None
        return UsageCost(usd=parallel, source=CostSource.ESTIMATED)
    price = _catalog_unit_price(event, auth_mode, conversion_profile=conversion_profile)
    if price is None:
        if (
            event.units == 0
            and event.status is UsageStatus.SUCCESS
            and _is_priced_credit_zero(event, auth_mode)
        ):
            return UsageCost(usd=Decimal("0"), source=CostSource.ESTIMATED)
        return _explicit_event_cost(event, auth_mode, conversion_profile)
    return UsageCost(usd=event.units * price, source=CostSource.ESTIMATED)


def catalog_usage_event(
    provider: str,
    operation: UsageOperation,
    auth_mode: AuthMode,
    request: SearchRequest | FetchRequest | None,
    observed_at: datetime,
) -> UsageEvent | None:
    """Estimate one unmetered call's usage from the catalog, or ``None`` when unknown.

    The event carries the native cost the catalog expects ``request`` to
    consume on the ``auth_mode`` rail. Parallel prices ``request`` by its search
    mode, extra bundles and URL count, in dollars like its catalog record. A
    provider without a supported record, a record without a native unit, or an
    unknown native cost yields ``None``.
    """

    try:
        limit_operation = LimitOperation(operation.value)
    except ValueError:
        return None
    record = _catalog_record(provider, limit_operation, auth_mode)
    if record is None or record.native_unit is None:
        return None
    if provider == "parallel" and record.native_unit is UnitKind.USD and request is not None:
        units: Decimal | None = parallel_request_cost_usd(request)
    else:
        units = request_native_cost(record, request)
    if units is None:
        return None
    return UsageEvent(
        provider=provider,
        operation=operation,
        units=units,
        unit_kind=record.native_unit,
        display_unit=_DISPLAY_UNITS[record.native_unit],
        observed_at=observed_at,
        metadata={"estimated": True, "metering_gap": True, "catalog_fallback": True},
    )


def _is_estimated(metadata: dict[str, object]) -> bool:
    """Return whether a USD event's metadata marks its dollar amount as a local estimate.

    Gap and catalog events set ``estimated``; the Exa pricing fallback sets
    ``source`` to ``QuotaSource.ESTIMATED``. Migration ``0009_usage_event_cost``
    mirrors this rule when it backfills stored rows.
    """

    return (
        metadata.get("estimated") is True or metadata.get("source") == QuotaSource.ESTIMATED.value
    )


def _is_parallel_sku_event(event: UsageEvent) -> bool:
    """Return whether ``event`` is a Parallel SKU request event priced by its own table."""

    return (
        event.provider == "parallel"
        and event.unit_kind is UnitKind.REQUEST
        and isinstance(event.metadata.get("skus"), list)
    )


def _metadata_cost(value: object) -> Decimal | None:
    """Parse an adapter-supplied ``cost_usd`` metadata value when it is a valid amount."""

    if value is None or isinstance(value, bool):
        return None
    if not isinstance(value, (Decimal, int, float, str)):
        return None
    try:
        parsed = value if isinstance(value, Decimal) else Decimal(str(value))
    except ArithmeticError:
        return None
    if not parsed.is_finite() or parsed < 0:
        return None
    return parsed


def _is_priced_credit_zero(event: UsageEvent, auth_mode: AuthMode) -> bool:
    """Return whether ``event`` is a confirmed 0-unit call on a supported credit rail."""

    try:
        operation = LimitOperation(event.operation.value)
    except ValueError:
        return False
    record = _catalog_record(event.provider, operation, auth_mode)
    return (
        record is not None
        and record.native_unit is UnitKind.CREDIT
        and event.unit_kind is UnitKind.CREDIT
    )


def _catalog_unit_price(
    event: UsageEvent,
    auth_mode: AuthMode,
    *,
    conversion_profile: CRDPriceProfile | None = None,
) -> Decimal | None:
    """Return the catalog USD price of one unit of ``event``, or ``None`` when unknown."""

    try:
        operation = LimitOperation(event.operation.value)
    except ValueError:
        return None
    record = _catalog_record(event.provider, operation, auth_mode)
    if record is None:
        return None
    profile = conversion_profile if conversion_profile is not None else record.conversion_profile
    price = profile.native_usd_per_unit
    if price is None:
        return None
    if price == 0:
        return Decimal("0")
    kind = event.unit_kind
    if kind is None:
        return None
    if kind is record.native_unit and kind in (UnitKind.REQUEST, UnitKind.CREDIT):
        return price
    if kind is UnitKind.REQUEST and record.native_unit is UnitKind.USD:
        return record.budget.standard_native_cost if record.budget is not None else None
    if (
        record.provider == "keenable"
        and record.auth_mode is AuthMode.KEYED
        and record.native_unit is UnitKind.REQUEST
        and kind is UnitKind.CREDIT
    ):
        return price
    return None


@lru_cache(maxsize=64)
def _catalog_record(
    provider: str, operation: LimitOperation, auth_mode: AuthMode
) -> ProviderLimitRecord | None:
    """Return the supported catalog record for one provider rail, if any."""

    for record in provider_limit_defaults():
        if record.key == (provider, operation, auth_mode) and record.supported:
            return record
    return None


def _charged_document_cost(
    pe: ProviderError, op: UsageOperation, mode: AuthMode, cp: CRDPriceProfile | None, lim: object
) -> UsageCost | None:
    lop = LimitOperation(op.value) if op.value in LimitOperation else None
    if lop is None or (rec := _catalog_record(pe.provider, lop, mode)) is None:
        return None
    if cp is None and callable(fn := getattr(lim, "pricing_profile", None)):
        cp = got if isinstance(got := fn(pe.provider, lop, mode), CRDPriceProfile) else None
    usd = failure_price(rec.model_copy(update={"conversion_profile": cp}) if cp else rec, pe)
    return None if usd is None or usd <= 0 else UsageCost(usd=usd, source=CostSource.ESTIMATED)


def failed_attempt_cost(
    error: BaseException,
    *,
    operation: UsageOperation | None = None,
    auth_mode: AuthMode = AuthMode.KEYED,
    conversion_profile: CRDPriceProfile | None = None,
    limits: "ProviderLimitsService | None" = None,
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
        return True, _charged_document_cost(pe, operation, auth_mode, conversion_profile, limits)
    return True, None
