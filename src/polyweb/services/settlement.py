"""Trustworthy settlement reconciliation, restart recovery, and route suspension management.

Ensures uncertain upstream charges remain durably pending across cancellations
and process restarts until resolved by trustworthy evidence (never inferred from
result count or current balance alone), settles or refunds exactly once inside
the originating window, and suspends routes when observed charges exceed the
pre-dispatch ceiling.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import uuid
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from pydantic import ValidationError

from polyweb.configuration.provider_limits import provider_limit_defaults
from polyweb.models.contracts import UnitKind
from polyweb.models.provider_limits import (
    AuthMode,
    Confidence,
    LimitAuditEvent,
    LimitOperation,
    ProviderLimitRecord,
)
from polyweb.models.settlement import (
    UNTRUSTWORTHY_EVIDENCE_KINDS,
    DispatchSettlementRecord,
    ReconciliationEvidenceKind,
    SettlementReconciliationEvidence,
    SuspendedRouteRecord,
)
from polyweb.persistence.limit_ledger import SCRAPECREATORS_PROVIDER
from polyweb.persistence.settlement import (
    SettlementReserveInput,
    SettlementTransitionResult,
    apply_reconciliation_sync,
    attach_settlement_budget_sync,
    clear_route_suspension_sync,
    get_active_route_suspension,
    get_settlement,
    get_settlement_sync,
    insert_limit_audit_event_sync,
    list_pending_settlements,
    mark_settlement_pending_sync,
    record_settlement_finalized_sync,
    record_settlement_released_sync,
    record_settlement_reserved_sync,
    recover_open_settlements_sync,
)
from polyweb.persistence.storage import SQLiteRepository
from polyweb.services.credit_units import priced_crd_debit
from polyweb.services.pool_budget import price_micros
from polyweb.services.provider_limits import ProviderLimitsService

logger = logging.getLogger(__name__)


class UntrustworthyEvidenceError(ValueError):
    """Raised when reconciliation receives non-trustworthy evidence (e.g. balance or count)."""

    def __init__(self, message: str, *, rejected_kind: str = "unknown") -> None:
        super().__init__(message)
        self.rejected_kind = rejected_kind


def validate_reconciliation_evidence(
    evidence: SettlementReconciliationEvidence | Mapping[str, Any],
) -> SettlementReconciliationEvidence:
    """Validate reconciliation evidence; refuse heuristics like result count or current balance."""

    if isinstance(evidence, SettlementReconciliationEvidence):
        return evidence
    if not isinstance(evidence, Mapping):
        raise UntrustworthyEvidenceError(
            "reconciliation evidence must be a structured trustworthy evidence object"
        )
    raw_kind = evidence.get("kind")
    if isinstance(raw_kind, str) and raw_kind.strip().lower() in UNTRUSTWORTHY_EVIDENCE_KINDS:
        raise UntrustworthyEvidenceError(
            f"evidence kind {raw_kind!r} is not trustworthy for settlement reconciliation; "
            "pending charge remains held",
            rejected_kind=raw_kind.strip().lower(),
        )
    try:
        return SettlementReconciliationEvidence.model_validate(dict(evidence))
    except ValidationError as exc:
        kind_label = str(raw_kind) if raw_kind is not None else "invalid"
        raise UntrustworthyEvidenceError(
            f"invalid reconciliation evidence: {exc}",
            rejected_kind=kind_label,
        ) from exc


class SettlementService:
    """Lifecycle service for durable dispatch settlements and overcharge suspensions."""

    def __init__(
        self,
        repository: SQLiteRepository,
        *,
        limits: ProviderLimitsService | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._repository = repository
        self._limits = limits
        self._clock = clock or (lambda: datetime.now(UTC))

    async def _run_write[T](self, fn: Callable[[sqlite3.Connection], T]) -> T:
        if self._repository.fast is not None:
            return await self._repository.fast.write_tx(fn)
        db_path = str(self._repository.database_path)

        def _exec_sync() -> T:
            conn = sqlite3.connect(db_path, timeout=30.0)
            conn.row_factory = sqlite3.Row
            try:
                conn.execute("PRAGMA busy_timeout = 30000")
                conn.execute("PRAGMA foreign_keys = ON")
                conn.execute("BEGIN IMMEDIATE")
                result = fn(conn)
                conn.commit()
                return result
            except BaseException:
                conn.rollback()
                raise
            finally:
                conn.close()

        return await asyncio.to_thread(_exec_sync)

    def _limit_record(
        self, provider: str, operation: LimitOperation, auth_mode: AuthMode
    ) -> ProviderLimitRecord | None:
        records = self._limits.records if self._limits is not None else provider_limit_defaults()
        return next(
            (
                item
                for item in records
                if item.provider == provider
                and item.operation is operation
                and item.auth_mode is auth_mode
            ),
            None,
        )

    def _convert_actual_amounts(
        self,
        record: DispatchSettlementRecord,
        actual_credits: int,
    ) -> tuple[Decimal, Decimal, int]:
        actual_native = Decimal(actual_credits)
        if actual_credits == 0:
            return Decimal("0"), Decimal("0"), 0
        limit_rec = self._limit_record(record.provider, record.operation, record.auth_mode)
        if limit_rec is None:
            return actual_native, Decimal("0"), 0
        profile = limit_rec.conversion_profile
        unit = limit_rec.native_unit or UnitKind.CREDIT
        from polyweb.models.provider_limits import NativeDebit

        crd = priced_crd_debit(
            NativeDebit(
                provider=record.provider,
                operation=record.operation,
                auth_mode=record.auth_mode,
                native_unit=unit,
                native_units=actual_native,
            ),
            profile,
        )
        actual_crd = crd if crd is not None else Decimal("0")
        actual_micros = (
            price_micros(actual_crd * profile.reference_usd_per_crd)
            if crd is not None and record.key_pool_id is not None
            else 0
        )
        return actual_native, actual_crd, actual_micros

    async def get(self, attempt_id: str) -> DispatchSettlementRecord | None:
        """Read one durable settlement record by ``attempt_id``."""

        async with self._repository.session() as session:
            return await get_settlement(session, attempt_id)

    async def list_pending(self, *, provider: str | None = None) -> list[DispatchSettlementRecord]:
        """List all open ``pending`` settlement records."""

        async with self._repository.session() as session:
            return await list_pending_settlements(session, provider=provider)

    async def get_active_suspension(
        self, provider: str, route_id: str
    ) -> SuspendedRouteRecord | None:
        """Return the active overcharge suspension for ``(provider, route_id)``, if any."""

        async with self._repository.session() as session:
            return await get_active_route_suspension(session, provider, route_id)

    async def record_reserved(self, spec: SettlementReserveInput) -> bool:
        """Persist a ``reserved`` settlement row idempotently on ``attempt_id``."""

        return await self._run_write(lambda conn: record_settlement_reserved_sync(conn, spec))

    async def attach_budget(
        self,
        *,
        attempt_id: str,
        key_pool_id: UUID,
        reserved_micros: int,
        budget_window_start: str,
    ) -> bool:
        """Attach vault-pool USD reservation window and micros to an open settlement row."""

        now = self._clock()
        return await self._run_write(
            lambda conn: attach_settlement_budget_sync(
                conn,
                attempt_id=attempt_id,
                key_pool_id=key_pool_id,
                reserved_micros=reserved_micros,
                budget_window_start=budget_window_start,
                now=now,
            )
        )

    async def mark_pending(
        self,
        attempt_id: str,
        *,
        reason: str,
        release_concurrency: bool = True,
    ) -> SettlementTransitionResult:
        """Transition an open reservation to durable ``pending`` while keeping holds intact."""

        now = self._clock()
        return await self._run_write(
            lambda conn: mark_settlement_pending_sync(
                conn,
                attempt_id=attempt_id,
                reason=reason,
                now=now,
                release_concurrency=release_concurrency,
            )
        )

    async def record_finalized(
        self,
        *,
        attempt_id: str,
        actual_native: Decimal | None,
        actual_crd: Decimal | None,
        actual_micros: int | None,
        evidence_source: str,
        reason: str,
    ) -> SettlementTransitionResult:
        """Finalize one settlement record idempotently and suspend the route on overcharge."""

        now = self._clock()
        result = await self._run_write(
            lambda conn: record_settlement_finalized_sync(
                conn,
                attempt_id=attempt_id,
                actual_native=actual_native,
                actual_crd=actual_crd,
                actual_micros=actual_micros,
                evidence_source=evidence_source,
                reason=reason,
                now=now,
            )
        )
        if result.overcharge_detected:
            logger.warning(
                "Observed provider overcharge on attempt %s; route suspended=%s",
                attempt_id,
                result.route_suspended,
            )
        return result

    async def record_released(
        self, *, attempt_id: str, evidence_source: str, reason: str
    ) -> SettlementTransitionResult:
        """Mark one settlement record released (proven 0-credit attempt)."""

        now = self._clock()
        return await self._run_write(
            lambda conn: record_settlement_released_sync(
                conn,
                attempt_id=attempt_id,
                evidence_source=evidence_source,
                reason=reason,
                now=now,
            )
        )

    async def recover_on_restart(
        self,
        *,
        provider: str = SCRAPECREATORS_PROVIDER,
        attempt_ids: tuple[str, ...] | None = None,
        reason: str = "process_restart",
    ) -> list[str]:
        """Transition open ``reserved`` rows to durable ``pending`` across process restart."""

        now = self._clock()
        return await self._run_write(
            lambda conn: recover_open_settlements_sync(
                conn,
                provider=provider,
                attempt_ids=attempt_ids,
                now=now,
                reason=reason,
            )
        )

    async def reconcile_pending(
        self,
        attempt_id: str,
        evidence: SettlementReconciliationEvidence | Mapping[str, Any],
    ) -> SettlementTransitionResult:
        """Resolve one ``pending`` charge using trustworthy evidence only, at most once.

        Untrustworthy evidence (result counts, balance snapshots, malformed
        inputs) is audited and rejected without releasing or settling the hold.
        Trustworthy evidence applies native, CRD-grant, and vault-pool budget
        adjustments strictly inside their originating windows.
        """

        now = self._clock()
        try:
            validated = validate_reconciliation_evidence(evidence)
        except UntrustworthyEvidenceError as exc:
            await self._audit_rejected_evidence(attempt_id, exc.rejected_kind, now)
            raise

        def _tx(conn: sqlite3.Connection) -> SettlementTransitionResult:
            record = get_settlement_sync(conn, attempt_id)
            if record is None:
                return SettlementTransitionResult(applied=False, state=None)
            release = validated.kind is ReconciliationEvidenceKind.VENDOR_REFUND_CONFIRMED
            actual_credits = 0 if release else int(validated.actual_credits or 0)
            actual_native, actual_crd, actual_micros = self._convert_actual_amounts(
                record, actual_credits
            )
            return apply_reconciliation_sync(
                conn,
                attempt_id=attempt_id,
                release=release,
                actual_native=actual_native,
                actual_crd=actual_crd,
                actual_micros=actual_micros,
                evidence_source=validated.kind.value,
                reason="reconciled_refund" if release else "reconciled_receipt",
                now=now,
                verification_ref=validated.verification_ref,
            )

        result = await self._run_write(_tx)
        if result.overcharge_detected:
            logger.warning(
                "Observed provider overcharge during reconciliation of attempt %s; "
                "route suspended=%s",
                attempt_id,
                result.route_suspended,
            )
        return result

    async def _audit_rejected_evidence(
        self, attempt_id: str, rejected_kind: str, now: datetime
    ) -> None:
        def _tx(conn: sqlite3.Connection) -> None:
            record = get_settlement_sync(conn, attempt_id)
            if record is None:
                return
            insert_limit_audit_event_sync(
                conn,
                LimitAuditEvent.model_construct(
                    event_id=uuid.uuid4().hex,
                    provider=record.provider,
                    auth_mode=record.auth_mode,
                    operation=record.operation,
                    pool_id=record.native_pool_id,
                    observed_at=now,
                    source="local",
                    reason="reconciliation_rejected_untrustworthy_evidence",
                    confidence=Confidence.UNKNOWN,
                    local_attempt_id=attempt_id,
                    detail={"rejected_kind": rejected_kind},
                ),
            )

        await self._run_write(_tx)

    async def clear_route_suspension(
        self,
        *,
        provider: str,
        route_id: str,
        cleared_by: UUID | None = None,
    ) -> bool:
        """Clear an active overcharge route suspension after operator investigation."""

        now = self._clock()
        return await self._run_write(
            lambda conn: clear_route_suspension_sync(
                conn,
                provider=provider,
                route_id=route_id,
                cleared_by=cleared_by,
                now=now,
            )
        )


__all__ = [
    "SettlementService",
    "UntrustworthyEvidenceError",
    "ensure_settlement_reserved",
    "is_proven_free_failure",
    "is_scrapecreators_billing_gap",
    "is_scrapecreators_error_billing_gap",
    "is_scrapecreators_post_send",
    "is_scrapecreators_pre_send",
    "is_scrapecreators_proven_free_2xx_error",
    "record_scrapecreators_key_402_quota",
    "record_scrapecreators_pending_hold",
    "scrapecreators_billing_gap_reason",
    "sync_scrapecreators_settlement_after_failure",
    "sync_scrapecreators_settlement_after_success",
    "validate_reconciliation_evidence",
]


def _has_scrapecreators_dispatch_phase(error: BaseException | None, phase: str) -> bool:
    from polyweb.models.contracts import ProviderError

    pe = getattr(error, "error", None)
    return bool(
        isinstance(pe, ProviderError)
        and pe.provider == SCRAPECREATORS_PROVIDER
        and pe.details.get("dispatch_phase") == phase
    )


def is_scrapecreators_pre_send(error: BaseException | None) -> bool:
    """Return True when ``error`` is a proven pre-send ScrapeCreators transport error."""

    return _has_scrapecreators_dispatch_phase(error, "pre_send")


def is_scrapecreators_post_send(error: BaseException | None) -> bool:
    """Return True when ``error`` is an uncertain post-send ScrapeCreators transport error."""

    return _has_scrapecreators_dispatch_phase(error, "post_send")


def is_scrapecreators_billing_gap(response: Any) -> bool:
    """Return True when a 2xx ScrapeCreators response lacks a valid ``credits_charged``."""

    if response is None or getattr(response, "provider", None) != SCRAPECREATORS_PROVIDER:
        return False
    usage = getattr(response, "usage", None)
    if usage is not None:
        meta = getattr(usage, "metadata", None)
        if not (isinstance(meta, dict) and meta.get("metering_gap")):
            return False
    gap = getattr(response, "usage_gap", None)
    return isinstance(gap, dict) and gap.get("reason") in {
        "missing-credits-charged",
        "malformed-credits-charged",
    }


def is_scrapecreators_error_billing_gap(error: BaseException | None) -> bool:
    """Return True when a ScrapeCreators 2xx error carries a missing/malformed billing gap."""

    from polyweb.models.contracts import ProviderError

    pe = getattr(error, "error", None)
    return bool(
        isinstance(pe, ProviderError)
        and pe.provider == SCRAPECREATORS_PROVIDER
        and pe.details.get("billing_gap") in {"missing", "malformed"}
    )


def scrapecreators_billing_gap_reason(
    *, response: Any = None, error: BaseException | None = None
) -> str:
    """Return a concise durable pending reason for a ScrapeCreators billing gap."""

    if response is not None:
        gap = getattr(response, "usage_gap", None)
        if isinstance(gap, dict) and gap.get("reason"):
            return str(gap["reason"])
    pe = getattr(error, "error", None)
    details = getattr(pe, "details", None)
    if isinstance(details, dict) and details.get("billing_gap"):
        return f"billing_gap_{details['billing_gap']}"
    return "missing-credits-charged"


def is_proven_free_failure(error: BaseException | None) -> bool:
    """Return True when a vendor failure proves zero billable charge (incl. ScrapeCreators 5xx)."""

    from polyweb.models.contracts import ProviderError

    pe = getattr(error, "error", None)
    if not isinstance(pe, ProviderError):
        return False
    if pe.details.get("charged_document") or pe.details.get("billing_gap") is not None:
        return False
    status = pe.status_code
    if isinstance(status, int) and 400 <= status < 500 and status != 408:
        return True
    if pe.provider != SCRAPECREATORS_PROVIDER:
        return False
    if pe.details.get("dispatch_phase") == "pre_send":
        return True
    return isinstance(status, int) and ((500 <= status < 600) or (200 <= status < 300))


def is_scrapecreators_proven_free_2xx_error(error: BaseException | None) -> bool:
    """Return True only when a ScrapeCreators 2xx-envelope failure proves zero billable credits.

    Non-ScrapeCreators providers (such as Firecrawl returning a scraped target-404
    inside HTTP 200) must never have their pool hold refunded on a 2xx transport send.
    """

    from polyweb.models.contracts import ProviderError

    pe = getattr(error, "error", None)
    if not isinstance(pe, ProviderError) or pe.provider != SCRAPECREATORS_PROVIDER:
        return False
    return not (pe.details.get("charged_document") or pe.details.get("billing_gap") is not None)


async def ensure_settlement_reserved(
    repository: SQLiteRepository,
    limits: ProviderLimitsService | None,
    admission: Any,
    *,
    request: Any = None,
    reservation: Any = None,
) -> SettlementService:
    from contextlib import suppress

    from sqlalchemy import text as sa_text

    from polyweb.services.execution_capacity import _budget_reservation_of
    from polyweb.services.scrapecreators_policy import scrapecreators_route_plan

    service = SettlementService(repository, limits=limits)
    route_id = scrapecreators_route_plan(request).route_id if request is not None else None
    budget = _budget_reservation_of(reservation) if reservation is not None else None
    grant_window_start: str | None = None
    with suppress(Exception):
        async with repository.session() as session:
            row = (
                await session.execute(
                    sa_text(
                        "SELECT grant_window_start FROM provider_limit_admissions "
                        "WHERE attempt_id = :aid"
                    ),
                    {"aid": admission.attempt_id},
                )
            ).first()
            grant_window_start = str(row[0]) if row and row[0] is not None else None
    await service.record_reserved(
        SettlementReserveInput(
            attempt_id=admission.attempt_id,
            provider=admission.provider,
            operation=admission.operation,
            auth_mode=admission.auth_mode,
            route_id=route_id,
            project_id=admission.project_id,
            credential_id=admission.credential_id,
            binding_id=admission.binding_id,
            upstream_pool_id=admission.upstream_pool_id,
            native_pool_id=admission.pool_id,
            grant_window_start=grant_window_start,
            key_pool_id=budget.pool_id if budget is not None else None,
            budget_window_start=budget.window if budget is not None else None,
            reserved_native=admission.reserved_native,
            reserved_crd=admission.reserved_crd,
            reserved_micros=budget.cost if budget is not None else 0,
            sync_generation=admission.sync_generation or 0,
            created_at=admission.created_at,
        )
    )
    return service


async def record_scrapecreators_pending_hold(
    repository: SQLiteRepository,
    limits: ProviderLimitsService | None,
    admission: Any,
    *,
    request: Any,
    reservation: Any,
    reason: str,
    release_concurrency: bool,
) -> None:
    """Keep a ScrapeCreators reservation durably ``pending`` across cancellation or gaps."""

    from contextlib import suppress

    with suppress(Exception):
        service = await ensure_settlement_reserved(
            repository, limits, admission, request=request, reservation=reservation
        )
        await service.mark_pending(
            admission.attempt_id,
            reason=reason,
            release_concurrency=release_concurrency,
        )


async def sync_scrapecreators_settlement_after_success(
    repository: SQLiteRepository | None,
    limits: ProviderLimitsService | None,
    admission: Any,
    *,
    request: Any,
    response: Any,
    reservation: Any = None,
) -> None:
    """Finalize a slow-path ScrapeCreators settlement and suspend on overcharge."""

    from contextlib import suppress

    if repository is None or admission.provider != SCRAPECREATORS_PROVIDER or limits is None:
        return
    with suppress(Exception):
        from polyweb.services.execution_capacity import actual_budget_settle_spec

        debit = limits.build_success_debit(admission, response, request=request)
        bs = actual_budget_settle_spec(reservation, response) if reservation is not None else None
        service = await ensure_settlement_reserved(
            repository, limits, admission, request=request, reservation=reservation
        )
        await service.record_finalized(
            attempt_id=admission.attempt_id,
            actual_native=debit.native_units,
            actual_crd=debit.crd_debit,
            actual_micros=bs.actual_micros if bs is not None else 0,
            evidence_source="vendor_receipt",
            reason=debit.reason,
        )


async def sync_scrapecreators_settlement_after_failure(
    repository: SQLiteRepository | None,
    limits: ProviderLimitsService | None,
    admission: Any,
    *,
    request: Any,
    error: BaseException | None,
    reservation: Any = None,
) -> None:
    """Release a proven-free ScrapeCreators failure or settle a confirmed charged failure."""

    from contextlib import suppress

    from polyweb.models.contracts import ProviderError
    from polyweb.services.pool_budget import failure_price

    if repository is None or admission.provider != SCRAPECREATORS_PROVIDER:
        return
    with suppress(Exception):
        service = await ensure_settlement_reserved(
            repository, limits, admission, request=request, reservation=reservation
        )
        pe = getattr(error, "error", None)
        details = pe.details if isinstance(pe, ProviderError) else {}
        raw_native = details.get("native_credits")
        charged = (
            Decimal(str(raw_native))
            if raw_native is not None and not isinstance(raw_native, bool)
            else None
        )
        if bool(details.get("charged_document")) and charged is not None:
            rec = next(
                (
                    item
                    for item in (limits.records if limits is not None else ())
                    if item.provider == admission.provider
                    and item.operation == admission.operation
                    and item.auth_mode == admission.auth_mode
                ),
                None,
            )
            usd = (
                failure_price(rec, pe)
                if rec is not None and isinstance(pe, ProviderError)
                else None
            )
            actual_crd = (
                usd / rec.conversion_profile.reference_usd_per_crd
                if usd is not None and rec is not None
                else Decimal("0")
            )
            await service.record_finalized(
                attempt_id=admission.attempt_id,
                actual_native=charged,
                actual_crd=actual_crd,
                actual_micros=price_micros(usd) if usd is not None else 0,
                evidence_source="vendor_receipt",
                reason="local_failure_charged",
            )
        else:
            code = pe.code if isinstance(pe, ProviderError) else "failure"
            await service.record_released(
                attempt_id=admission.attempt_id,
                evidence_source="vendor_error" if isinstance(pe, ProviderError) else "local",
                reason=code,
            )


async def record_scrapecreators_key_402_quota(
    repository: SQLiteRepository | None,
    *,
    provider_error: Any,
    credential_id: UUID | None,
    credential_generation: int | None = None,
) -> None:
    """Persist credential-scoped key-cap 402 lockout without touching the shared team pool."""

    from contextlib import suppress

    from polyweb.models.contracts import ProviderError, QuotaSnapshot, QuotaSource

    if (
        repository is None
        or not isinstance(provider_error, ProviderError)
        or provider_error.provider != SCRAPECREATORS_PROVIDER
        or provider_error.status_code != 402
        or provider_error.details.get("scope") != "key"
        or credential_id is None
    ):
        return
    key_meta: dict[str, Any] = {
        "scope": "key",
        "vendor_402": True,
        "exhaustion": True,
        "exhaustion_status": 402,
        "reason": str(provider_error.details.get("reason") or "api_key_credit_limit_exceeded"),
    }
    if credential_generation is not None:
        key_meta["credential_generation"] = credential_generation
    with suppress(Exception):
        await repository.record_quota(
            QuotaSnapshot(
                provider=SCRAPECREATORS_PROVIDER,
                source=QuotaSource.OBSERVED,
                remaining=Decimal("0"),
                limit=None,
                reset_at=None,
                observed_at=datetime.now(UTC),
                unit_kind=UnitKind.CREDIT,
                display_unit="credits",
                metadata=key_meta,
            ),
            credential_id=credential_id,
            pool_id=None,
        )
