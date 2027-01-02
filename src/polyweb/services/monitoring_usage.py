"""Pure projection of vendor metering gaps into estimated usage events."""

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from polyweb.models.contracts import (
    FetchResponse,
    SearchResponse,
    UnitKind,
    UsageEvent,
    UsageOperation,
)
from polyweb.models.provider_names import ProviderName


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
