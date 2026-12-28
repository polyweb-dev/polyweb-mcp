"""Exact-text codecs, row mapping, and ledger writes of the provider-limit tables.

Money and native amounts are stored as exact decimal text and contract models
as JSON, so a fractional credit-unit value survives a restart unchanged. The
helpers here translate between those stored columns and the domain contracts,
and write the append-only ledger rows (rate attempts, audit events, pool
balances) inside the caller's transaction; none of them commits or opens a
session of its own.
"""

import json
import sqlite3
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import Integer, case, cast, func, select, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from polyweb.models.contracts import UnitKind
from polyweb.models.observability import ActorType
from polyweb.models.provider_limits import (
    AuthMode,
    BudgetBlock,
    Confidence,
    CRDPriceProfile,
    CRDUsageTotal,
    LimitAdmission,
    LimitAuditEvent,
    LimitDebit,
    LimitOperation,
    LimitRecordNotFound,
    LimitRecordUpdate,
    NativePool,
    NativeUsageSnapshot,
    ProviderLimitRecord,
    RateBlock,
    RateReservation,
    RateUnit,
    RateWindowName,
    TierBalance,
)
from polyweb.persistence.limit_rows import (
    LimitAdmissionRow,
    LimitEventRow,
    NativePoolRow,
    ProviderLimitRow,
    RateAttemptRow,
)
from polyweb.persistence.storage import _timestamp

SCRAPECREATORS_PROVIDER = "scrapecreators"
VENDOR_INLINE_SOURCE = "vendor_inline"
_DEBIT_REASONS = ("local_success", "local_failure", "local_uncertain", "local_unknown_charge")

_WINDOW_SECONDS: dict[RateWindowName, int] = {
    RateWindowName.SECOND: 1,
    RateWindowName.MINUTE: 60,
    RateWindowName.HOUR: 3600,
    RateWindowName.DAY: 86400,
}
_MIN_UTC = datetime.min.replace(tzinfo=UTC)
_MAX_UTC = datetime.max.replace(tzinfo=UTC)


def safe_window_cutoff(now: datetime, window_seconds: int) -> datetime | None:
    """Return ``now - timedelta(seconds=window_seconds)``, or ``None`` on underflow."""
    utc_now = now.astimezone(UTC)
    try:
        return utc_now if window_seconds <= 0 else utc_now - timedelta(seconds=window_seconds)
    except OverflowError:
        return None


def safe_window_expires_at(attempted_at: datetime, window_seconds: int) -> datetime:
    """Return ``attempted_at + timedelta(seconds=window_seconds)``, clamped at UTC max."""
    utc_start = attempted_at.astimezone(UTC)
    try:
        return utc_start if window_seconds <= 0 else utc_start + timedelta(seconds=window_seconds)
    except OverflowError:
        return _MAX_UTC


def _instant(text: str | None) -> datetime | None:
    """Parse a stored instant, tolerating a row a newer reader wrote."""

    if not text:
        return None
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def _text(value: Decimal | None) -> str | None:
    """Store an exact decimal as plain text without exponent notation."""

    if value is None:
        return None
    return format(value, "f")


def _decimal(text: str | None) -> Decimal | None:
    """Read exact decimal text, ignoring a malformed or non-finite historical value."""

    if text is None:
        return None
    try:
        value = Decimal(text)
    except (ArithmeticError, ValueError):
        return None
    return value if value.is_finite() else None


def _dump(value: Any) -> str | None:
    """Serialize a contract model or a list of models to JSON text."""

    if value is None:
        return None
    if isinstance(value, list):
        return json.dumps([item.model_dump(mode="json") for item in value])
    return json.dumps(value.model_dump(mode="json"))


def _load(model: Any, text: str | None) -> Any:
    """Decode a stored contract model, returning ``None`` when unusable."""

    if not text:
        return None
    try:
        return model.model_validate_json(text)
    except ValueError:
        return None


def _load_tiers(text: str | None) -> list[TierBalance]:
    """Decode stored tier declarations, ignoring an unreadable value."""

    if not text:
        return []
    try:
        raw = json.loads(text)
    except ValueError:
        return []
    tiers: list[TierBalance] = []
    for item in raw if isinstance(raw, list) else []:
        try:
            tiers.append(TierBalance.model_validate(item))
        except ValueError:
            continue
    return tiers


def sync_single_tier_list(
    ts: list[TierBalance], pid: str, rem: Decimal | None, **upd: Any
) -> list[TierBalance]:
    if len(ts) != 1 or ts[0].pool_id != pid.split("#", 1)[0]:
        return ts
    p = {"native_remaining": rem} | {k: v for k, v in upd.items() if v is not None}
    return [ts[0].model_copy(update=p)]


def sync_single_tier_json(raw: str | None, pid: str, rem: Decimal | None, **upd: Any) -> str | None:
    if not raw:
        return raw
    ts = _load_tiers(raw)
    res = sync_single_tier_list(ts, pid, rem, **upd)
    return raw if res is ts else _dump(res)


def _load_reservations(text: str | None) -> list[RateReservation]:
    """Decode stored rate reservations, ignoring an unreadable value."""

    if not text:
        return []
    try:
        raw = json.loads(text)
    except ValueError:
        return []
    reservations: list[RateReservation] = []
    for item in raw if isinstance(raw, list) else []:
        try:
            reservations.append(RateReservation.model_validate(item))
        except ValueError:
            continue
    return reservations


def _require_actor(actor_type: ActorType | None, actor_id: UUID | None) -> None:
    """Refuse a capacity write that does not carry the verified actor."""

    if actor_type is None or actor_id is None:
        raise ValueError("a capacity reservation must carry the verified actor")


def _optional_text(value: UUID | None) -> str | None:
    return None if value is None else str(value)


def _record_values(record: ProviderLimitRecord) -> dict[str, Any]:
    return {
        "provider": record.provider,
        "operation": record.operation.value,
        "auth_mode": record.auth_mode.value,
        "supported": 1 if record.supported else 0,
        "transport_available": 1 if record.transport_available else 0,
        "rate_json": _dump(record.rate),
        "budget_json": _dump(record.budget),
        "native_unit": record.native_unit.value if record.native_unit else None,
        "native_pool_id": record.native_pool_id,
        "conversion_profile_json": _dump(record.conversion_profile) or "{}",
        "plan_name": record.plan_name,
        "usage_url": record.usage_url,
        "version": record.version,
    }


def _record_from_row(row: ProviderLimitRow) -> ProviderLimitRecord:
    return ProviderLimitRecord(
        provider=row.provider,
        operation=LimitOperation(row.operation),
        auth_mode=AuthMode(row.auth_mode),
        supported=bool(row.supported),
        transport_available=bool(row.transport_available),
        rate=_load(RateBlock, row.rate_json),
        budget=_load(BudgetBlock, row.budget_json),
        native_unit=UnitKind(row.native_unit) if row.native_unit else None,
        native_pool_id=row.native_pool_id,
        conversion_profile=_load(CRDPriceProfile, row.conversion_profile_json) or CRDPriceProfile(),
        plan_name=row.plan_name,
        usage_url=row.usage_url,
        version=row.version,
    )


async def _require_record_row(session: AsyncSession, change: LimitRecordUpdate) -> ProviderLimitRow:
    row = await session.get(
        ProviderLimitRow,
        (change.provider, change.operation.value, change.auth_mode.value),
    )
    if row is None:
        raise LimitRecordNotFound(change.provider, change.operation.value, change.auth_mode.value)
    return row


def _update_values(change: LimitRecordUpdate) -> dict[str, Any]:
    """Translate a partial update into stored column values."""

    values: dict[str, Any] = {}
    if change.touched("rate"):
        values["rate_json"] = _dump(change.rate)
    if change.touched("budget"):
        values["budget_json"] = _dump(change.budget)
    if change.touched("conversion_profile"):
        values["conversion_profile_json"] = _dump(change.conversion_profile) or "{}"
    if change.touched("plan_name"):
        values["plan_name"] = change.plan_name
    if change.touched("usage_url"):
        values["usage_url"] = change.usage_url
    if change.touched("supported") and change.supported is not None:
        values["supported"] = 1 if change.supported else 0
    if change.touched("transport_available") and change.transport_available is not None:
        values["transport_available"] = 1 if change.transport_available else 0
    return values


def _pool_values(pool: NativePool) -> dict[str, Any]:
    return {
        "pool_id": pool.pool_id,
        "provider": pool.provider,
        "auth_mode": pool.auth_mode.value,
        "native_unit": pool.native_unit.value,
        "remaining_text": _text(pool.remaining),
        "allowance_text": _text(pool.allowance),
        "actual_spend_usd_text": _text(pool.actual_spend_usd),
        "source": pool.source,
        "confidence": pool.confidence.value,
        "reset_at": _timestamp(pool.reset_at) if pool.reset_at else None,
        "observed_at": _timestamp(pool.observed_at) if pool.observed_at else None,
        "version": pool.version,
        "credential_generation": pool.credential_generation,
        "next_sync_at": _timestamp(pool.next_sync_at) if pool.next_sync_at else None,
        "lease_owner": None,
        "lease_until": None,
        "sync_error_code": None,
        "stale": 1 if pool.stale else 0,
        "manual_anchor": 1 if pool.manual_anchor else 0,
        "tier_json": _dump(pool.tiers) if pool.tiers else None,
        "tier_split_known": 1 if pool.tier_split_known else 0,
        "last_tier_observed_at": None,
    }


def _pool_from_row(row: NativePoolRow) -> NativePool:
    return NativePool(
        pool_id=row.pool_id,
        provider=row.provider,
        auth_mode=AuthMode(row.auth_mode),
        native_unit=UnitKind(row.native_unit),
        remaining=_decimal(row.remaining_text),
        allowance=_decimal(row.allowance_text),
        actual_spend_usd=_decimal(row.actual_spend_usd_text),
        source=row.source,
        confidence=Confidence(row.confidence),
        reset_at=_instant(row.reset_at),
        observed_at=_instant(row.observed_at),
        version=row.version,
        credential_generation=row.credential_generation,
        next_sync_at=_instant(row.next_sync_at),
        stale=bool(row.stale),
        manual_anchor=bool(row.manual_anchor),
        tiers=_load_tiers(row.tier_json),
        tier_split_known=bool(row.tier_split_known),
    )


async def _write_pool(
    session: AsyncSession,
    row: NativePoolRow | None,
    snapshot: NativeUsageSnapshot,
    *,
    manual_anchor: bool = False,
) -> None:
    """Insert or update one pool row from a vendor observation."""

    values: dict[str, Any] = {
        "provider": snapshot.provider,
        "auth_mode": snapshot.auth_mode.value,
        "native_unit": snapshot.native_unit.value,
        "remaining_text": _text(snapshot.remaining),
        "allowance_text": _text(snapshot.allowance),
        "actual_spend_usd_text": _text(snapshot.actual_spend_usd),
        "source": snapshot.source,
        "confidence": snapshot.confidence.value,
        "reset_at": _timestamp(snapshot.reset_at) if snapshot.reset_at else None,
        "observed_at": _timestamp(snapshot.observed_at),
        "version": (row.version + 1) if row is not None else 1,
        "credential_generation": snapshot.credential_generation,
        "stale": 1 if snapshot.stale else 0,
        "sync_error_code": snapshot.error_code,
    }
    if manual_anchor:
        values["manual_anchor"] = 1
    if snapshot.tiers:
        values["tier_json"] = _dump(snapshot.tiers)
        values["tier_split_known"] = 1 if snapshot.tier_split_known else 0
        values["last_tier_observed_at"] = _timestamp(snapshot.observed_at)
    elif row is not None and row.tier_json:
        s = snapshot
        values["tier_json"] = sync_single_tier_json(
            row.tier_json, s.pool_id, s.remaining, source=s.source, confidence=s.confidence
        )
    if row is None:
        # A first observation creates the row, so every NOT NULL column needs a
        # value: an observed pool is not a manual anchor, it holds no sync lease,
        # and it has no observed tier split unless the snapshot carries one.
        insert_values = {
            "pool_id": snapshot.pool_id,
            "manual_anchor": 1 if manual_anchor else 0,
            "tier_split_known": 1 if snapshot.tier_split_known else 0,
            "lease_owner": None,
            "lease_until": None,
            "next_sync_at": None,
            **values,
        }
        await session.execute(sqlite_insert(NativePoolRow).values(**insert_values))
        return
    await session.execute(
        update(NativePoolRow).where(NativePoolRow.pool_id == snapshot.pool_id).values(**values)
    )


def _preserve_known_values(
    row: NativePoolRow | None, snapshot: NativeUsageSnapshot
) -> NativeUsageSnapshot:
    """Keep a stored balance or allowance when the observation omits it.

    A vendor field that is absent means "not reported", not "zero". A failed
    sync therefore keeps the last valid balance and marks the pool stale.
    """

    if row is None:
        return snapshot
    stored_remaining = _decimal(row.remaining_text)
    stored_allowance = _decimal(row.allowance_text)
    remaining = snapshot.remaining if snapshot.remaining is not None else stored_remaining
    allowance = snapshot.allowance if snapshot.allowance is not None else stored_allowance
    if remaining == snapshot.remaining and allowance == snapshot.allowance:
        return snapshot
    return snapshot.model_copy(
        update={
            "remaining": remaining,
            "allowance": allowance,
            "stale": snapshot.stale or snapshot.error_code is not None,
        }
    )


def _to_utc(value: datetime) -> datetime:
    return value.astimezone(UTC) if value.tzinfo is not None else value.replace(tzinfo=UTC)


def is_expired_keenable_402(
    *,
    provider: str,
    auth_mode: AuthMode | str,
    source: str,
    reset_at: datetime | None,
    observed_at: datetime | None,
    now: datetime,
) -> bool:
    """Return whether a keyed Keenable terminal 402 has passed its reset instant."""
    mode = auth_mode.value if isinstance(auth_mode, AuthMode) else auth_mode
    if provider != "keenable" or mode != AuthMode.KEYED.value or source != "vendor_402":
        return False
    now_utc = _to_utc(now)
    if reset_at is not None:
        return now_utc >= _to_utc(reset_at)
    return observed_at is not None and (_to_utc(observed_at).year, _to_utc(observed_at).month) < (
        now_utc.year,
        now_utc.month,
    )


def is_parallel_estimated_overage_pool(
    *,
    provider: str,
    auth_mode: AuthMode | str,
    source: str,
    confidence: Confidence | str,
) -> bool:
    """Return whether a keyed Parallel pool is an estimated local ledger allowing card overage."""
    mode = auth_mode.value if isinstance(auth_mode, AuthMode) else auth_mode
    conf = confidence.value if isinstance(confidence, Confidence) else confidence
    return (
        provider == "parallel"
        and mode == AuthMode.KEYED.value
        and source == "local_ledger"
        and conf == Confidence.ESTIMATED.value
    )


async def _pool_remaining(session: AsyncSession, pool_id: str | None) -> Decimal | None:
    if pool_id is None:
        return None
    row = await session.get(NativePoolRow, pool_id)
    return _decimal(row.remaining_text) if row is not None else None


def _debited(
    old_native: Decimal | None, debit: LimitDebit
) -> tuple[Decimal | None, Decimal | None]:
    """Return the pool balance after one debit and any clamped overspend.

    A confirmed vendor charge can exceed the last known balance. The stored
    balance clamps at zero, and the difference stays in the audit detail so the
    clamp never hides real spend. An exact payment that spends the whole balance
    is not an overspend, and an unknown balance stays unknown.
    """

    if old_native is None or debit.native_units is None:
        return old_native, None
    value = old_native - debit.native_units
    if value >= 0:
        return value, None
    return Decimal("0"), -value


def reconcile_pool_debit(
    *,
    provider: str,
    old_native: Decimal | None,
    debit: LimitDebit,
    pool_sync_generation: int,
    old_source: str | None = None,
) -> tuple[Decimal | None, Decimal | None, bool, bool]:
    """Compute post-settlement native balance, sequencing ScrapeCreators inline observations.

    Returns ``(new_native, overspend, used_inline_observation, stale_inline_discarded)``.

    For ScrapeCreators:
    - A dispatch admitted in an older ``sync_generation`` than the pool's latest
      authoritative refresh is discarded so pre-replenishment responses never
      clobber post-replenishment truth or double-debit it.
    - Inside the active ``sync_generation``, a concurrent inline ``0`` arriving
      after a confirmed ``vendor_402`` is treated as stale so it never overwrites
      the ``vendor_402: True`` exhaustion snapshot in ``quota_snapshots``.
    - Inside the active ``sync_generation``, a valid inline ``observed_remaining``
      that is lower than or equal to the current balance (or populates an unknown
      balance) is applied directly without subtracting ``native_units`` again.
    - Inside the active ``sync_generation``, an inline ``observed_remaining``
      strictly higher than the current balance is discarded as stale/out-of-order
      without double-debiting; only an authoritative refresh recognizes
      replenishment.
    - When ``observed_remaining`` is absent, standard local debit arithmetic runs.
    """

    if provider != SCRAPECREATORS_PROVIDER:
        new_native, overspend = _debited(old_native, debit)
        return new_native, overspend, False, False
    if debit.sync_generation is not None and debit.sync_generation < pool_sync_generation:
        return old_native, None, False, debit.observed_remaining is not None
    if debit.observed_remaining is not None:
        if (
            old_source == "vendor_402"
            and old_native == Decimal("0")
            and debit.observed_remaining == Decimal("0")
        ):
            return old_native, None, False, True
        if old_native is None or debit.observed_remaining <= old_native:
            return debit.observed_remaining, None, True, False
        return old_native, None, False, True
    new_native, overspend = _debited(old_native, debit)
    return new_native, overspend, False, False


async def pool_remaining_and_source(
    session: AsyncSession, pool_id: str | None
) -> tuple[Decimal | None, str | None]:
    """Return ``(remaining, source)`` for ``pool_id`` inside the current transaction."""

    if pool_id is None:
        return None, None
    row = await session.get(NativePoolRow, pool_id)
    if row is None:
        return None, None
    return _decimal(row.remaining_text), row.source


async def release_sync_lease(
    session: AsyncSession, *, provider: str, owner: str, pool_id: str | None = None
) -> None:
    """Release an active sync claim owned by ``owner`` without stamping cadence backoff."""

    await session.execute(
        update(NativePoolRow)
        .where(
            NativePoolRow.provider == provider,
            NativePoolRow.lease_owner == owner,
            NativePoolRow.pool_id == pool_id
            if pool_id is not None
            else ~NativePoolRow.pool_id.contains("#"),
        )
        .values(lease_owner=None, lease_until=None, next_sync_at=None)
    )


async def complete_sync_lease(
    session: AsyncSession,
    *,
    provider: str,
    pool_id: str | None,
    next_sync_at: datetime | None,
    error_code: str | None,
    stale: bool,
) -> None:
    """Clear the sync lease and stamp the next cadence instant and error state."""

    await session.execute(
        update(NativePoolRow)
        .where(
            NativePoolRow.provider == provider,
            NativePoolRow.pool_id == pool_id
            if pool_id is not None
            else ~NativePoolRow.pool_id.contains("#"),
        )
        .values(
            lease_owner=None,
            lease_until=None,
            next_sync_at=_timestamp(next_sync_at) if next_sync_at else None,
            sync_error_code=error_code,
            stale=1 if stale else 0,
        )
    )


async def _pool_sync_generation(session: AsyncSession, pool_id: str | None) -> int:
    """Return the highest authoritative sync generation recorded for ``pool_id``."""

    if pool_id is None:
        return 0
    extracted = case(
        (
            func.json_valid(LimitEventRow.detail_json) == 1,
            cast(func.json_extract(LimitEventRow.detail_json, "$.sync_generation"), Integer),
        ),
        else_=None,
    )
    value = await session.scalar(
        select(func.max(extracted)).where(
            LimitEventRow.pool_id == pool_id,
            LimitEventRow.reason.in_(("vendor_sync", "sync_failed")),
        )
    )
    return int(value) if value is not None else 0


def pool_sync_generation_sync(conn: sqlite3.Connection, pool_id: str | None) -> int:
    """Synchronous SQLite equivalent of :func:`_pool_sync_generation` for fast capacity paths."""

    if pool_id is None:
        return 0
    row = conn.execute(
        """
        SELECT MAX(
            CASE WHEN json_valid(detail_json) = 1
                 THEN CAST(json_extract(detail_json, '$.sync_generation') AS INTEGER)
                 ELSE NULL END
        )
        FROM provider_limit_events
        WHERE pool_id = ? AND reason IN ('vendor_sync', 'sync_failed')
        """,
        (pool_id,),
    ).fetchone()
    return int(row[0]) if row is not None and row[0] is not None else 0


async def _stamp_sync_generation(
    session: AsyncSession, admission: LimitAdmission
) -> LimitAdmission:
    """Stamp the active durable sync generation onto a ScrapeCreators admission."""

    if admission.provider != SCRAPECREATORS_PROVIDER or admission.pool_id is None:
        return admission
    sync_gen = await _pool_sync_generation(session, admission.pool_id)
    return admission.model_copy(update={"sync_generation": sync_gen})


async def _scrapecreators_debits_started_after(
    session: AsyncSession, pool_id: str, observed_at: datetime
) -> Decimal:
    """Sum settled debits for ScrapeCreators admissions dispatched after ``observed_at``."""

    statement = (
        select(LimitEventRow.native_debit_text)
        .join(LimitAdmissionRow, LimitAdmissionRow.attempt_id == LimitEventRow.local_attempt_id)
        .where(
            LimitEventRow.pool_id == pool_id,
            LimitAdmissionRow.created_at > _timestamp(observed_at),
            LimitEventRow.reason.in_(_DEBIT_REASONS),
        )
    )
    rows = (await session.scalars(statement)).all()
    return sum((_decimal(text) or Decimal("0") for text in rows), Decimal("0"))


async def _apply_pool_debit(
    session: AsyncSession,
    pool_id: str,
    new_native: Decimal | None,
    debit: LimitDebit,
    *,
    used_inline: bool = False,
) -> None:
    row = await session.get(NativePoolRow, pool_id)
    if row is None:
        return
    values: dict[str, Any] = {
        "remaining_text": _text(new_native),
        "version": row.version + 1,
        "observed_at": _timestamp(datetime.now(UTC)),
    }
    if used_inline and row.source in ("declared", "credential_scope"):
        values["source"] = VENDOR_INLINE_SOURCE
        values["confidence"] = Confidence.OBSERVED.value
    if row.tier_json:
        c = Confidence(values["confidence"]) if "confidence" in values else None
        values["tier_json"] = sync_single_tier_json(
            row.tier_json, pool_id, new_native, source=values.get("source"), confidence=c
        )
    if debit.actual_usd is not None:
        current = _decimal(row.actual_spend_usd_text) or Decimal("0")
        values["actual_spend_usd_text"] = _text(current + debit.actual_usd)
    await session.execute(
        update(NativePoolRow).where(NativePoolRow.pool_id == pool_id).values(**values)
    )


def _remaining_after(remaining: Decimal | None, used: Decimal) -> Decimal | None:
    """Return a stored remaining count minus local use, floored at zero."""

    if remaining is None:
        return None
    value = remaining - used
    return value if value > 0 else Decimal("0")


def _decode_cursor(cursor: str | None) -> tuple[str, str] | None:
    """Decode the opaque history cursor into its instant and event ID."""

    if not cursor or "|" not in cursor:
        return None
    observed_at, _, event_id = cursor.partition("|")
    return (observed_at, event_id)


def _before_cursor(cursor: tuple[str, str]) -> Any:
    """Return the stable keyset predicate for one history page."""

    observed_at, event_id = cursor
    return (LimitEventRow.observed_at < observed_at) | (
        (LimitEventRow.observed_at == observed_at) & (LimitEventRow.event_id < event_id)
    )


def _usage_totals(rows: Sequence[Any]) -> list[CRDUsageTotal]:
    """Aggregate audit rows into credit-unit cost and operation volume."""

    totals: dict[tuple[str, LimitOperation], CRDUsageTotal] = {}
    attempts: dict[tuple[str, LimitOperation], int] = {}
    for row in rows:
        operation = LimitOperation(row.operation) if row.operation else LimitOperation.SEARCH
        key = (str(row.provider), operation)
        current = totals.get(key)
        debit = _decimal(row.crd_debit_text) or Decimal("0")
        attempts[key] = attempts.get(key, 0) + 1
        totals[key] = CRDUsageTotal(
            provider=key[0],
            operation=operation,
            normalized_crd=(current.normalized_crd if current else Decimal("0")) + debit,
            attempt_count=attempts[key],
            volume_count=(current.volume_count if current else 0)
            + (1 if row.reason == "local_success" else 0),
        )
    return [totals[key] for key in sorted(totals, key=lambda item: (item[0], item[1].value))]


def _attribution_values(admission: LimitAdmission) -> dict[str, Any]:
    """Return the consumer-attribution column values of one admission.

    ``None`` for a consumer key stays ``NULL`` in storage, so the capacity
    record survives with attribution missing rather than a wrong project
    claim. The verified actor is required (revision 0002): an admission
    without one is refused before any row is written.
    """

    _require_actor(admission.actor_type, admission.actor_id)

    values: dict[str, Any] = {
        "project_id": None,
        "credential_id": None,
        "binding_id": None,
        "upstream_pool_id": None,
        "request_id": None,
        "actor_type": None,
        "actor_id": None,
    }
    if admission.project_id is not None:
        values["project_id"] = str(admission.project_id)
    if admission.credential_id is not None:
        values["credential_id"] = str(admission.credential_id)
    if admission.binding_id is not None:
        values["binding_id"] = str(admission.binding_id)
    if admission.upstream_pool_id is not None:
        values["upstream_pool_id"] = str(admission.upstream_pool_id)
    if admission.request_id is not None:
        values["request_id"] = admission.request_id
    if admission.actor_type is not None:
        values["actor_type"] = admission.actor_type.value
    if admission.actor_id is not None:
        values["actor_id"] = str(admission.actor_id)
    return values


def _admission_values(admission: LimitAdmission) -> dict[str, Any]:
    return {
        "attempt_id": admission.attempt_id,
        "provider": admission.provider,
        "operation": admission.operation.value,
        "auth_mode": admission.auth_mode.value,
        "pool_id": admission.pool_id,
        "reserved_crd_text": _text(admission.reserved_crd) or "0",
        "reserved_native_text": _text(admission.reserved_native),
        "state": admission.state,
        "created_at": _timestamp(admission.created_at),
        "expires_at": _timestamp(admission.expires_at),
        "rate_reservations_json": _dump(list(admission.rate_reservations)),
        "local_only": 1 if admission.local_only else 0,
        **_attribution_values(admission),
    }


def _optional_uuid(value: str | None) -> UUID | None:
    """Decode a stored UUID column, ignoring malformed historical values."""

    if not value:
        return None
    try:
        return UUID(value)
    except ValueError:
        return None


async def _insert_attempt_units(
    session: AsyncSession,
    *,
    attempt_id: str,
    bucket_id: str,
    provider: str,
    auth_mode: AuthMode,
    operation: LimitOperation | None,
    window_text: str,
    window_seconds: int,
    units: Decimal,
    attempted_at: datetime,
    attribution: dict[str, Any] | None = None,
) -> None:
    """Insert one consumed rate unit; a duplicate attempt/bucket pair is a no-op."""

    values: dict[str, Any] = {
        "attempt_id": attempt_id,
        "bucket_id": bucket_id,
        "provider": provider,
        "auth_mode": auth_mode.value,
        "operation": operation.value if operation is not None else None,
        "window": window_text,
        "unit": RateUnit.REQUESTS.value,
        "units_text": _text(units) or "0",
        "attempted_at": _timestamp(attempted_at),
        "expires_at": _timestamp(safe_window_expires_at(attempted_at, window_seconds)),
    }
    if attribution is not None:
        values.update(attribution)
    await session.execute(
        sqlite_insert(RateAttemptRow)
        .values(**values)
        .on_conflict_do_nothing(index_elements=["attempt_id", "bucket_id"])
    )


async def _insert_rate_attempt(
    session: AsyncSession,
    *,
    attempt_id: str,
    bucket_id: str,
    provider: str,
    auth_mode: AuthMode,
    operation: LimitOperation | None,
    window: RateWindowName,
    units: Decimal,
    attempted_at: datetime,
    attribution: dict[str, Any] | None = None,
) -> None:
    await _insert_attempt_units(
        session,
        attempt_id=attempt_id,
        bucket_id=bucket_id,
        provider=provider,
        auth_mode=auth_mode,
        operation=operation,
        window_text=window.value,
        window_seconds=_WINDOW_SECONDS[window],
        units=units,
        attempted_at=attempted_at,
        attribution=attribution,
    )


async def _insert_event(session: AsyncSession, event: LimitAuditEvent) -> None:
    await session.execute(
        sqlite_insert(LimitEventRow)
        .values(
            event_id=event.event_id,
            provider=event.provider,
            operation=event.operation.value if event.operation is not None else None,
            auth_mode=event.auth_mode.value,
            pool_id=event.pool_id,
            observed_at=_timestamp(event.observed_at),
            source=event.source,
            reason=event.reason,
            old_native_text=_text(event.old_native),
            new_native_text=_text(event.new_native),
            old_crd_json=_text(event.old_crd),
            new_crd_json=_text(event.new_crd),
            crd_debit_text=_text(event.crd_debit),
            native_debit_text=_text(event.native_debit),
            actual_usd_text=_text(event.actual_usd),
            confidence=event.confidence.value,
            local_attempt_id=event.local_attempt_id,
            detail_json=json.dumps(event.detail) if event.detail else None,
        )
        .on_conflict_do_nothing(index_elements=["event_id"])
    )


def _event_from_row(row: LimitEventRow) -> LimitAuditEvent:
    return LimitAuditEvent(
        event_id=row.event_id,
        provider=row.provider,
        auth_mode=AuthMode(row.auth_mode),
        operation=LimitOperation(row.operation) if row.operation else None,
        pool_id=row.pool_id,
        observed_at=_instant(row.observed_at) or datetime.now(UTC),
        source=row.source,
        reason=row.reason,
        old_native=_decimal(row.old_native_text),
        new_native=_decimal(row.new_native_text),
        old_crd=_decimal(row.old_crd_json),
        new_crd=_decimal(row.new_crd_json),
        crd_debit=_decimal(row.crd_debit_text),
        native_debit=_decimal(row.native_debit_text),
        actual_usd=_decimal(row.actual_usd_text),
        confidence=Confidence(row.confidence),
        local_attempt_id=row.local_attempt_id,
        detail=_decode_detail(row.detail_json),
    )


def _decode_detail(text: str | None) -> dict[str, Any]:
    """Decode an event's detail payload, ignoring an unreadable value."""

    if not text:
        return {}
    try:
        raw = json.loads(text)
    except ValueError:
        return {}
    return raw if isinstance(raw, dict) else {}
