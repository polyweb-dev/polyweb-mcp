"""Durable dispatch settlement ledger and route suspension persistence.

Provides both synchronous ``sqlite3.Connection`` helpers (for single-hop
``BEGIN IMMEDIATE`` fast paths) and async ``AsyncSession`` helpers (for slow
paths, restart recovery, and trustworthy reconciliation). Every transition is
strictly idempotent on ``attempt_id`` and adjusts native balances, CRD grants,
and vault-pool USD budgets inside their originating windows.
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import (
    CHAR,
    BigInteger,
    CheckConstraint,
    ForeignKeyConstraint,
    Index,
    Integer,
    PrimaryKeyConstraint,
    String,
    Text,
    select,
    text,
)
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from polyweb.models.contracts import UsageOperation
from polyweb.models.provider_limits import (
    AuthMode,
    Confidence,
    LimitAuditEvent,
    LimitDebit,
    LimitOperation,
)
from polyweb.models.settlement import (
    DispatchSettlementRecord,
    ScrapeCreatorsProjectPolicy,
    SettlementState,
    SuspendedRouteRecord,
)
from polyweb.models.usage import PendingMeteringSummary
from polyweb.persistence.limit_ledger import (
    SCRAPECREATORS_PROVIDER,
    _decimal,
    _instant,
    _optional_uuid,
    _text,
    pool_sync_generation_sync,
    reconcile_pool_debit,
)
from polyweb.persistence.limit_strict import _strict_payload_json, _strict_spec_payload_of
from polyweb.persistence.storage import Base, _timestamp
from polyweb.persistence.timestamps import stored_timestamp


class DispatchSettlementRow(Base):
    """Durable per-physical-send settlement ledger row."""

    __tablename__ = "dispatch_settlements"
    __table_args__ = (
        PrimaryKeyConstraint("attempt_id", name="dispatch_settlements_pkey"),
        ForeignKeyConstraint(
            ["project_id"],
            ["projects.id"],
            name="dispatch_settlements_project_id_fkey",
            ondelete="SET NULL",
        ),
        ForeignKeyConstraint(
            ["credential_id"],
            ["provider_credentials.id"],
            name="dispatch_settlements_credential_id_fkey",
            ondelete="SET NULL",
        ),
        ForeignKeyConstraint(
            ["binding_id"],
            ["project_provider_bindings.id"],
            name="dispatch_settlements_binding_id_fkey",
            ondelete="SET NULL",
        ),
        ForeignKeyConstraint(
            ["upstream_pool_id"],
            ["upstream_quota_pools.id"],
            name="dispatch_settlements_upstream_pool_id_fkey",
            ondelete="SET NULL",
        ),
        ForeignKeyConstraint(
            ["key_pool_id"],
            ["key_pools.id"],
            name="dispatch_settlements_key_pool_id_fkey",
            ondelete="SET NULL",
        ),
        CheckConstraint(
            "state IN ('reserved', 'pending', 'settled', 'released')",
            name="dispatch_settlements_state_allowed",
        ),
        CheckConstraint(
            "reserved_micros >= 0",
            name="dispatch_settlements_reserved_micros_nonnegative",
        ),
        CheckConstraint(
            "actual_micros IS NULL OR actual_micros >= 0",
            name="dispatch_settlements_actual_micros_nonnegative",
        ),
        CheckConstraint(
            "overcharge_detected IN (0, 1)",
            name="dispatch_settlements_overcharge_flag",
        ),
        Index("dispatch_settlements_provider_state", "provider", "state", "created_at"),
        Index("dispatch_settlements_pool_state", "native_pool_id", "state"),
        Index("dispatch_settlements_project_created", "project_id", "created_at"),
    )

    attempt_id: Mapped[str] = mapped_column(Text, primary_key=True)
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    operation: Mapped[str] = mapped_column(String(16), nullable=False)
    auth_mode: Mapped[str] = mapped_column(String(16), nullable=False)
    route_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    project_id: Mapped[str | None] = mapped_column(CHAR(36), nullable=True)
    credential_id: Mapped[str | None] = mapped_column(CHAR(36), nullable=True)
    binding_id: Mapped[str | None] = mapped_column(CHAR(36), nullable=True)
    upstream_pool_id: Mapped[str | None] = mapped_column(CHAR(36), nullable=True)
    native_pool_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    grant_window_start: Mapped[str | None] = mapped_column(Text, nullable=True)
    key_pool_id: Mapped[str | None] = mapped_column(CHAR(36), nullable=True)
    budget_window_start: Mapped[str | None] = mapped_column(String(10), nullable=True)
    reserved_native_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    reserved_crd_text: Mapped[str] = mapped_column(Text, nullable=False, server_default="0")
    reserved_micros: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default="0")
    sync_generation: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    state: Mapped[str] = mapped_column(String(16), nullable=False)
    actual_native_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    actual_crd_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    actual_micros: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    evidence_source: Mapped[str | None] = mapped_column(String(32), nullable=True)
    reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
    overcharge_detected: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    created_at: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at: Mapped[str] = mapped_column(Text, nullable=False)
    settled_at: Mapped[str | None] = mapped_column(Text, nullable=True)


class ProviderRouteSuspensionRow(Base):
    """Durable overcharge suspension for one provider route."""

    __tablename__ = "provider_route_suspensions"
    __table_args__ = (
        PrimaryKeyConstraint("provider", "route_id", name="provider_route_suspensions_pkey"),
        Index("provider_route_suspensions_active", "provider", "cleared_at"),
    )

    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    route_id: Mapped[str] = mapped_column(String(128), nullable=False)
    reason: Mapped[str] = mapped_column(String(64), nullable=False)
    attempt_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    reserved_native_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    actual_native_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    suspended_at: Mapped[str] = mapped_column(Text, nullable=False)
    cleared_at: Mapped[str | None] = mapped_column(Text, nullable=True)
    cleared_by: Mapped[str | None] = mapped_column(CHAR(36), nullable=True)


@dataclass(frozen=True, slots=True)
class SettlementReserveInput:
    """Inputs for inserting one durable ``reserved`` settlement row."""

    attempt_id: str
    provider: str
    operation: LimitOperation
    auth_mode: AuthMode
    route_id: str | None = None
    project_id: UUID | None = None
    credential_id: UUID | None = None
    binding_id: UUID | None = None
    upstream_pool_id: UUID | None = None
    native_pool_id: str | None = None
    grant_window_start: str | None = None
    key_pool_id: UUID | None = None
    budget_window_start: str | None = None
    reserved_native: Decimal | None = None
    reserved_crd: Decimal = Decimal("0")
    reserved_micros: int = 0
    sync_generation: int = 0
    created_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class SettlementTransitionResult:
    """Outcome of one idempotent settlement transition."""

    applied: bool
    state: SettlementState | None
    overcharge_detected: bool = False
    route_suspended: bool = False


def _record_from_mapping(row: Mapping[str, Any] | sqlite3.Row) -> DispatchSettlementRecord:
    return DispatchSettlementRecord(
        attempt_id=str(row["attempt_id"]),
        provider=str(row["provider"]),
        operation=LimitOperation(str(row["operation"])),
        auth_mode=AuthMode(str(row["auth_mode"])),
        route_id=row["route_id"],
        project_id=_optional_uuid(row["project_id"]),
        credential_id=_optional_uuid(row["credential_id"]),
        binding_id=_optional_uuid(row["binding_id"]),
        upstream_pool_id=_optional_uuid(row["upstream_pool_id"]),
        native_pool_id=row["native_pool_id"],
        grant_window_start=row["grant_window_start"],
        key_pool_id=_optional_uuid(row["key_pool_id"]),
        budget_window_start=row["budget_window_start"],
        reserved_native=_decimal(row["reserved_native_text"]),
        reserved_crd=_decimal(row["reserved_crd_text"]) or Decimal("0"),
        reserved_micros=int(row["reserved_micros"] or 0),
        sync_generation=int(row["sync_generation"] or 0),
        state=SettlementState(str(row["state"])),
        actual_native=_decimal(row["actual_native_text"]),
        actual_crd=_decimal(row["actual_crd_text"]),
        actual_micros=int(row["actual_micros"]) if row["actual_micros"] is not None else None,
        evidence_source=row["evidence_source"],
        reason=row["reason"],
        overcharge_detected=bool(row["overcharge_detected"]),
        created_at=_instant(row["created_at"]) or datetime.now(UTC),
        updated_at=_instant(row["updated_at"]) or datetime.now(UTC),
        settled_at=_instant(row["settled_at"]),
    )


def _record_from_orm(row: DispatchSettlementRow) -> DispatchSettlementRecord:
    return DispatchSettlementRecord(
        attempt_id=row.attempt_id,
        provider=row.provider,
        operation=LimitOperation(row.operation),
        auth_mode=AuthMode(row.auth_mode),
        route_id=row.route_id,
        project_id=_optional_uuid(row.project_id),
        credential_id=_optional_uuid(row.credential_id),
        binding_id=_optional_uuid(row.binding_id),
        upstream_pool_id=_optional_uuid(row.upstream_pool_id),
        native_pool_id=row.native_pool_id,
        grant_window_start=row.grant_window_start,
        key_pool_id=_optional_uuid(row.key_pool_id),
        budget_window_start=row.budget_window_start,
        reserved_native=_decimal(row.reserved_native_text),
        reserved_crd=_decimal(row.reserved_crd_text) or Decimal("0"),
        reserved_micros=int(row.reserved_micros or 0),
        sync_generation=int(row.sync_generation or 0),
        state=SettlementState(row.state),
        actual_native=_decimal(row.actual_native_text),
        actual_crd=_decimal(row.actual_crd_text),
        actual_micros=row.actual_micros,
        evidence_source=row.evidence_source,
        reason=row.reason,
        overcharge_detected=bool(row.overcharge_detected),
        created_at=_instant(row.created_at) or datetime.now(UTC),
        updated_at=_instant(row.updated_at) or datetime.now(UTC),
        settled_at=_instant(row.settled_at),
    )


def _suspension_from_mapping(row: Mapping[str, Any] | sqlite3.Row) -> SuspendedRouteRecord:
    return SuspendedRouteRecord(
        provider=str(row["provider"]),
        route_id=str(row["route_id"]),
        reason=str(row["reason"]),
        attempt_id=row["attempt_id"],
        reserved_native=_decimal(row["reserved_native_text"]),
        actual_native=_decimal(row["actual_native_text"]),
        suspended_at=_instant(row["suspended_at"]) or datetime.now(UTC),
        cleared_at=_instant(row["cleared_at"]),
        cleared_by=_optional_uuid(row["cleared_by"]),
    )


def _suspension_from_orm(row: ProviderRouteSuspensionRow) -> SuspendedRouteRecord:
    return SuspendedRouteRecord(
        provider=row.provider,
        route_id=row.route_id,
        reason=row.reason,
        attempt_id=row.attempt_id,
        reserved_native=_decimal(row.reserved_native_text),
        actual_native=_decimal(row.actual_native_text),
        suspended_at=_instant(row.suspended_at) or datetime.now(UTC),
        cleared_at=_instant(row.cleared_at),
        cleared_by=_optional_uuid(row.cleared_by),
    )


# ----------------------------------------------------------- sync policy & suspension reads


def _decode_json_object(raw: object) -> dict[str, Any]:
    if not isinstance(raw, str) or not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def resolve_scrapecreators_policy_from_docs(
    system_doc: Mapping[str, Any] | None,
    project_overrides: Mapping[str, Any] | None,
) -> ScrapeCreatorsProjectPolicy:
    """Resolve effective ScrapeCreators project policy; fail closed on any corrupt values."""

    sys_exec = system_doc.get("execution") if isinstance(system_doc, Mapping) else None
    prj_exec = (
        project_overrides.get("execution") if isinstance(project_overrides, Mapping) else None
    )
    sys_map = sys_exec if isinstance(sys_exec, Mapping) else {}
    prj_map = prj_exec if isinstance(prj_exec, Mapping) else {}

    raw_cap = prj_map.get("scrapecreators_max_credits_per_call")
    if raw_cap is None:
        raw_cap = sys_map.get("scrapecreators_max_credits_per_call", 1)
    raw_multi = prj_map.get("scrapecreators_multi_credit_enabled")
    if raw_multi is None:
        raw_multi = sys_map.get("scrapecreators_multi_credit_enabled", False)
    raw_paid = prj_map.get("scrapecreators_paid_transcript_enabled")
    if raw_paid is None:
        raw_paid = sys_map.get("scrapecreators_paid_transcript_enabled", False)

    try:
        return ScrapeCreatorsProjectPolicy(
            max_credits_per_call=raw_cap,
            multi_credit_enabled=raw_multi,
            paid_transcript_enabled=raw_paid,
        )
    except Exception:
        return ScrapeCreatorsProjectPolicy()


def read_scrapecreators_policy_sync(
    conn: sqlite3.Connection, project_id: UUID
) -> ScrapeCreatorsProjectPolicy:
    """Read live effective ScrapeCreators project cost policy inside an open SQLite transaction."""

    sys_row = conn.execute(
        "SELECT document FROM system_settings WHERE namespace = 'projects'"
    ).fetchone()
    prj_row = conn.execute(
        "SELECT overrides FROM project_settings WHERE project_id = ? AND namespace = 'projects'",
        (str(project_id),),
    ).fetchone()
    sys_doc = _decode_json_object(sys_row[0]) if sys_row is not None else {}
    prj_doc = _decode_json_object(prj_row[0]) if prj_row is not None else {}
    return resolve_scrapecreators_policy_from_docs(sys_doc, prj_doc)


def get_active_route_suspension_sync(
    conn: sqlite3.Connection, provider: str, route_id: str | None
) -> SuspendedRouteRecord | None:
    """Return active overcharge suspension for ``(provider, route_id)``, or ``None``."""

    if not route_id:
        return None
    row = conn.execute(
        """
        SELECT provider, route_id, reason, attempt_id, reserved_native_text,
               actual_native_text, suspended_at, cleared_at, cleared_by
        FROM provider_route_suspensions
        WHERE provider = ? AND route_id = ? AND cleared_at IS NULL
        """,
        (provider, route_id),
    ).fetchone()
    return None if row is None else _suspension_from_mapping(row)


def suspend_route_sync(
    conn: sqlite3.Connection,
    *,
    provider: str,
    route_id: str,
    reason: str,
    attempt_id: str | None,
    reserved_native: Decimal | None,
    actual_native: Decimal | None,
    now: datetime,
) -> SuspendedRouteRecord:
    """Persist or refresh an active overcharge suspension for one route."""

    stamp = _timestamp(now)
    conn.execute(
        """
        INSERT INTO provider_route_suspensions (
            provider, route_id, reason, attempt_id, reserved_native_text,
            actual_native_text, suspended_at, cleared_at, cleared_by
        ) VALUES (?, ?, ?, ?, ?, ?, ?, NULL, NULL)
        ON CONFLICT(provider, route_id) DO UPDATE SET
            reason = excluded.reason,
            attempt_id = excluded.attempt_id,
            reserved_native_text = excluded.reserved_native_text,
            actual_native_text = excluded.actual_native_text,
            suspended_at = excluded.suspended_at,
            cleared_at = NULL,
            cleared_by = NULL
        """,
        (
            provider,
            route_id,
            reason,
            attempt_id,
            _text(reserved_native),
            _text(actual_native),
            stamp,
        ),
    )
    return SuspendedRouteRecord(
        provider=provider,
        route_id=route_id,
        reason=reason,
        attempt_id=attempt_id,
        reserved_native=reserved_native,
        actual_native=actual_native,
        suspended_at=now,
        cleared_at=None,
        cleared_by=None,
    )


def clear_route_suspension_sync(
    conn: sqlite3.Connection,
    *,
    provider: str,
    route_id: str,
    cleared_by: UUID | None,
    now: datetime,
) -> bool:
    """Clear an active route suspension; returns ``True`` if a suspension was cleared."""

    cursor = conn.execute(
        """
        UPDATE provider_route_suspensions
        SET cleared_at = ?, cleared_by = ?
        WHERE provider = ? AND route_id = ? AND cleared_at IS NULL
        """,
        (
            _timestamp(now),
            str(cleared_by) if cleared_by is not None else None,
            provider,
            route_id,
        ),
    )
    return bool(cursor.rowcount)


def insert_limit_audit_event_sync(conn: sqlite3.Connection, event: LimitAuditEvent) -> None:
    """Persist one limit audit event row idempotently on ``event_id``."""

    conn.execute(
        """
        INSERT OR IGNORE INTO provider_limit_events (
            event_id, provider, operation, auth_mode, pool_id, observed_at,
            source, reason, old_native_text, new_native_text, old_crd_json,
            new_crd_json, crd_debit_text, native_debit_text, actual_usd_text,
            confidence, local_attempt_id, detail_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            event.event_id,
            event.provider,
            event.operation.value if event.operation is not None else None,
            event.auth_mode.value,
            event.pool_id,
            _timestamp(event.observed_at),
            event.source,
            event.reason,
            _text(event.old_native),
            _text(event.new_native),
            _text(event.old_crd),
            _text(event.new_crd),
            _text(event.crd_debit),
            _text(event.native_debit),
            _text(event.actual_usd),
            event.confidence.value,
            event.local_attempt_id,
            json.dumps(event.detail) if event.detail else None,
        ),
    )


def _adjust_grant_window_sync(
    conn: sqlite3.Connection,
    *,
    provider: str,
    auth_mode: str,
    operation: str,
    window_start_text: str | None,
    reserved_delta: Decimal = Decimal("0"),
    consumed_delta: Decimal | None = None,
) -> None:
    if window_start_text is None:
        return
    row = conn.execute(
        """
        SELECT consumed_crd_text, reserved_crd_text, version
        FROM provider_crd_grants
        WHERE provider = ? AND operation = ? AND auth_mode = ? AND period_start = ?
        """,
        (provider, operation, auth_mode, window_start_text),
    ).fetchone()
    if row is None:
        return
    reserved = max(Decimal("0"), Decimal(str(row["reserved_crd_text"])) + reserved_delta)
    consumed = Decimal(str(row["consumed_crd_text"]))
    if consumed_delta is not None:
        consumed = max(Decimal("0"), consumed + consumed_delta)
    conn.execute(
        """
        UPDATE provider_crd_grants
        SET reserved_crd_text = ?, consumed_crd_text = ?, version = ?
        WHERE provider = ? AND operation = ? AND auth_mode = ? AND period_start = ?
        """,
        (
            _text(reserved) or "0",
            _text(consumed) or "0",
            int(row["version"]) + 1,
            provider,
            operation,
            auth_mode,
            window_start_text,
        ),
    )


def _adjust_pool_budget_window_sync(
    conn: sqlite3.Connection,
    *,
    key_pool_id: str | None,
    window_start: str | None,
    reserved_micros: int,
    actual_micros: int,
    now: datetime,
) -> None:
    if key_pool_id is None or window_start is None or reserved_micros <= 0:
        return
    delta = actual_micros - reserved_micros
    if delta == 0:
        return
    conn.execute(
        """
        UPDATE pool_budget_usage
        SET spent_micros = MAX(0, spent_micros + ?), updated_at = ?
        WHERE pool_id = ? AND window_start = ?
        """,
        (delta, now.astimezone(UTC).isoformat(), key_pool_id, window_start),
    )


def _mark_admission_dispatch_completed_sync(conn: sqlite3.Connection, attempt_id: str) -> None:
    """Release strict concurrency slot while keeping native/CRD funds conservatively reserved."""

    row = conn.execute(
        "SELECT state, rate_reservations_json FROM provider_limit_admissions WHERE attempt_id = ?",
        (attempt_id,),
    ).fetchone()
    if row is None or row["state"] != "reserved":
        return
    payload = _strict_spec_payload_of(row["rate_reservations_json"])
    if payload is None or payload.get("dispatch_completed"):
        return
    payload["dispatch_completed"] = True
    conn.execute(
        "UPDATE provider_limit_admissions SET rate_reservations_json = ? WHERE attempt_id = ?",
        (_strict_payload_json(payload), attempt_id),
    )


# ----------------------------------------------------------- sync settlement ledger mutations


def record_settlement_reserved_sync(conn: sqlite3.Connection, spec: SettlementReserveInput) -> bool:
    """Insert one durable ``reserved`` settlement row idempotently on ``attempt_id``."""

    stamp = _timestamp(spec.created_at or datetime.now(UTC))
    cursor = conn.execute(
        """
        INSERT OR IGNORE INTO dispatch_settlements (
            attempt_id, provider, operation, auth_mode, route_id,
            project_id, credential_id, binding_id, upstream_pool_id,
            native_pool_id, grant_window_start, key_pool_id, budget_window_start,
            reserved_native_text, reserved_crd_text, reserved_micros,
            sync_generation, state, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'reserved', ?, ?)
        """,
        (
            spec.attempt_id,
            spec.provider,
            spec.operation.value,
            spec.auth_mode.value,
            spec.route_id,
            str(spec.project_id) if spec.project_id is not None else None,
            str(spec.credential_id) if spec.credential_id is not None else None,
            str(spec.binding_id) if spec.binding_id is not None else None,
            str(spec.upstream_pool_id) if spec.upstream_pool_id is not None else None,
            spec.native_pool_id,
            spec.grant_window_start,
            str(spec.key_pool_id) if spec.key_pool_id is not None else None,
            spec.budget_window_start,
            _text(spec.reserved_native),
            _text(spec.reserved_crd) or "0",
            max(0, int(spec.reserved_micros)),
            int(spec.sync_generation),
            stamp,
            stamp,
        ),
    )
    return bool(cursor.rowcount)


def attach_settlement_budget_sync(
    conn: sqlite3.Connection,
    *,
    attempt_id: str,
    key_pool_id: UUID,
    reserved_micros: int,
    budget_window_start: str,
    now: datetime,
) -> bool:
    """Attach vault-pool USD reservation coordinates onto an open settlement row."""

    cursor = conn.execute(
        """
        UPDATE dispatch_settlements
        SET key_pool_id = ?, reserved_micros = ?, budget_window_start = ?, updated_at = ?
        WHERE attempt_id = ? AND state IN ('reserved', 'pending')
        """,
        (
            str(key_pool_id),
            max(0, int(reserved_micros)),
            budget_window_start,
            _timestamp(now),
            attempt_id,
        ),
    )
    return bool(cursor.rowcount)


def mark_settlement_pending_sync(
    conn: sqlite3.Connection,
    *,
    attempt_id: str,
    reason: str,
    now: datetime,
    release_concurrency: bool = True,
) -> SettlementTransitionResult:
    """Transition an open reservation to durable ``pending`` while keeping all holds intact."""

    row = conn.execute(
        """
        SELECT provider, operation, auth_mode, native_pool_id, state
        FROM dispatch_settlements
        WHERE attempt_id = ?
        """,
        (attempt_id,),
    ).fetchone()
    if row is None:
        return SettlementTransitionResult(applied=False, state=None)
    current = SettlementState(str(row["state"]))
    if current is not SettlementState.RESERVED:
        return SettlementTransitionResult(applied=False, state=current)
    stamp = _timestamp(now)
    cursor = conn.execute(
        """
        UPDATE dispatch_settlements
        SET state = 'pending', reason = ?, updated_at = ?
        WHERE attempt_id = ? AND state = 'reserved'
        """,
        (reason, stamp, attempt_id),
    )
    if not cursor.rowcount:
        return SettlementTransitionResult(applied=False, state=current)
    if release_concurrency:
        _mark_admission_dispatch_completed_sync(conn, attempt_id)
    insert_limit_audit_event_sync(
        conn,
        LimitAuditEvent.model_construct(
            event_id=uuid.uuid4().hex,
            provider=str(row["provider"]),
            auth_mode=AuthMode(str(row["auth_mode"])),
            operation=LimitOperation(str(row["operation"])),
            pool_id=row["native_pool_id"],
            observed_at=now,
            source="local",
            reason="settlement_pending",
            confidence=Confidence.ESTIMATED,
            local_attempt_id=attempt_id,
            detail={"reason": reason},
        ),
    )
    return SettlementTransitionResult(applied=True, state=SettlementState.PENDING)


def record_settlement_finalized_sync(
    conn: sqlite3.Connection,
    *,
    attempt_id: str,
    actual_native: Decimal | None,
    actual_crd: Decimal | None,
    actual_micros: int | None,
    evidence_source: str,
    reason: str,
    now: datetime,
    check_overcharge: bool = True,
) -> SettlementTransitionResult:
    """Mark a settlement ``settled`` idempotently and suspend route on overcharge.

    Used when native/CRD settlement is already executing inside the same
    transaction (e.g. ``settle_success_sync`` or slow-path ``record_success``).
    """

    row = conn.execute(
        """
        SELECT provider, operation, auth_mode, route_id, native_pool_id,
               reserved_native_text, state
        FROM dispatch_settlements
        WHERE attempt_id = ?
        """,
        (attempt_id,),
    ).fetchone()
    if row is None:
        return SettlementTransitionResult(applied=False, state=None)
    current = SettlementState(str(row["state"]))
    if current not in (SettlementState.RESERVED, SettlementState.PENDING):
        return SettlementTransitionResult(applied=False, state=current)

    reserved_native = _decimal(row["reserved_native_text"])
    overcharge = bool(
        check_overcharge
        and reserved_native is not None
        and actual_native is not None
        and actual_native > reserved_native
    )
    stamp = _timestamp(now)
    cursor = conn.execute(
        """
        UPDATE dispatch_settlements
        SET state = 'settled',
            actual_native_text = ?,
            actual_crd_text = ?,
            actual_micros = ?,
            evidence_source = ?,
            reason = ?,
            overcharge_detected = ?,
            updated_at = ?,
            settled_at = ?
        WHERE attempt_id = ? AND state IN ('reserved', 'pending')
        """,
        (
            _text(actual_native),
            _text(actual_crd),
            actual_micros,
            evidence_source,
            reason,
            1 if overcharge else 0,
            stamp,
            stamp,
            attempt_id,
        ),
    )
    if not cursor.rowcount:
        return SettlementTransitionResult(applied=False, state=current)

    route_suspended = False
    route_id = row["route_id"]
    if overcharge:
        if isinstance(route_id, str) and route_id:
            suspend_route_sync(
                conn,
                provider=str(row["provider"]),
                route_id=route_id,
                reason="overcharge_detected",
                attempt_id=attempt_id,
                reserved_native=reserved_native,
                actual_native=actual_native,
                now=now,
            )
            route_suspended = True
        insert_limit_audit_event_sync(
            conn,
            LimitAuditEvent.model_construct(
                event_id=uuid.uuid4().hex,
                provider=str(row["provider"]),
                auth_mode=AuthMode(str(row["auth_mode"])),
                operation=LimitOperation(str(row["operation"])),
                pool_id=row["native_pool_id"],
                observed_at=now,
                source=evidence_source,
                reason="overcharge_detected",
                native_debit=actual_native,
                crd_debit=actual_crd,
                confidence=Confidence.OBSERVED,
                local_attempt_id=attempt_id,
                detail={
                    "route_id": route_id,
                    "reserved_native": _text(reserved_native),
                    "actual_native": _text(actual_native),
                    "route_suspended": route_suspended,
                },
            ),
        )
    return SettlementTransitionResult(
        applied=True,
        state=SettlementState.SETTLED,
        overcharge_detected=overcharge,
        route_suspended=route_suspended,
    )


def record_settlement_released_sync(
    conn: sqlite3.Connection,
    *,
    attempt_id: str,
    evidence_source: str,
    reason: str,
    now: datetime,
) -> SettlementTransitionResult:
    """Mark a settlement ``released`` idempotently (0 actual charge)."""

    row = conn.execute(
        "SELECT state FROM dispatch_settlements WHERE attempt_id = ?",
        (attempt_id,),
    ).fetchone()
    if row is None:
        return SettlementTransitionResult(applied=False, state=None)
    current = SettlementState(str(row["state"]))
    if current not in (SettlementState.RESERVED, SettlementState.PENDING):
        return SettlementTransitionResult(applied=False, state=current)
    stamp = _timestamp(now)
    cursor = conn.execute(
        """
        UPDATE dispatch_settlements
        SET state = 'released',
            actual_native_text = '0',
            actual_crd_text = '0',
            actual_micros = 0,
            evidence_source = ?,
            reason = ?,
            updated_at = ?,
            settled_at = ?
        WHERE attempt_id = ? AND state IN ('reserved', 'pending')
        """,
        (evidence_source, reason, stamp, stamp, attempt_id),
    )
    return SettlementTransitionResult(
        applied=bool(cursor.rowcount),
        state=SettlementState.RELEASED if cursor.rowcount else current,
    )


def _apply_reconciliation_release_sync(
    conn: sqlite3.Connection,
    *,
    row: sqlite3.Row,
    attempt_id: str,
    evidence_source: str,
    reason: str,
    now: datetime,
    verification_ref: str | None,
) -> SettlementTransitionResult:
    res = record_settlement_released_sync(
        conn,
        attempt_id=attempt_id,
        evidence_source=evidence_source,
        reason=reason,
        now=now,
    )
    if not res.applied:
        return res
    provider = str(row["provider"])
    operation = LimitOperation(str(row["operation"]))
    auth_mode = AuthMode(str(row["auth_mode"]))
    reserved_crd = _decimal(row["reserved_crd_text"]) or Decimal("0")
    adm_row = conn.execute(
        "SELECT state, grant_window_start, reserved_crd_text "
        "FROM provider_limit_admissions WHERE attempt_id = ?",
        (attempt_id,),
    ).fetchone()
    if adm_row is not None and adm_row["state"] == "reserved":
        _adjust_grant_window_sync(
            conn,
            provider=provider,
            auth_mode=auth_mode.value,
            operation=operation.value,
            window_start_text=adm_row["grant_window_start"] or row["grant_window_start"],
            reserved_delta=-(_decimal(adm_row["reserved_crd_text"]) or reserved_crd),
        )
        conn.execute(
            "UPDATE provider_limit_admissions SET state = 'released' WHERE attempt_id = ?",
            (attempt_id,),
        )
    _adjust_pool_budget_window_sync(
        conn,
        key_pool_id=row["key_pool_id"],
        window_start=row["budget_window_start"],
        reserved_micros=int(row["reserved_micros"] or 0),
        actual_micros=0,
        now=now,
    )
    _resolve_execution_dispatch_sync(conn, attempt_id=attempt_id, final_state="failed", now=now)
    insert_limit_audit_event_sync(
        conn,
        LimitAuditEvent.model_construct(
            event_id=uuid.uuid4().hex,
            provider=provider,
            auth_mode=auth_mode,
            operation=operation,
            pool_id=row["native_pool_id"],
            observed_at=now,
            source=evidence_source,
            reason="reconciled_release",
            crd_debit=Decimal("0"),
            native_debit=Decimal("0"),
            confidence=Confidence.OBSERVED,
            local_attempt_id=attempt_id,
            detail={"reason": reason, "verification_ref": verification_ref},
        ),
    )
    return res


def _apply_reconciled_pool_debit_sync(
    conn: sqlite3.Connection,
    *,
    attempt_id: str,
    provider: str,
    operation: LimitOperation,
    auth_mode: AuthMode,
    pool_id: str | None,
    actual_native: Decimal,
    actual_crd: Decimal,
    evidence_source: str,
    sync_gen: int,
    now: datetime,
) -> tuple[Decimal | None, Decimal | None]:
    if pool_id is None:
        return None, None
    pool_row = conn.execute(
        "SELECT remaining_text, version, source FROM provider_native_pools WHERE pool_id = ?",
        (pool_id,),
    ).fetchone()
    if pool_row is None:
        return None, None
    old_native = _decimal(pool_row["remaining_text"])
    debit = LimitDebit.model_construct(
        attempt_id=attempt_id,
        provider=provider,
        operation=operation,
        auth_mode=auth_mode,
        pool_id=pool_id,
        outcome="success",
        native_units=actual_native,
        crd_debit=actual_crd,
        reason="reconciled_settlement",
        audit_source=evidence_source,
        sync_generation=sync_gen,
    )
    pool_sync_gen = (
        pool_sync_generation_sync(conn, pool_id) if provider == SCRAPECREATORS_PROVIDER else 0
    )
    new_native, _overspend, _used_inline, _stale = reconcile_pool_debit(
        provider=provider,
        old_native=old_native,
        debit=debit,
        pool_sync_generation=pool_sync_gen,
        old_source=str(pool_row["source"]),
    )
    conn.execute(
        "UPDATE provider_native_pools "
        "SET remaining_text = ?, version = ?, observed_at = ? WHERE pool_id = ?",
        (_text(new_native), int(pool_row["version"]) + 1, _timestamp(now), pool_id),
    )
    return old_native, new_native


def apply_reconciliation_sync(
    conn: sqlite3.Connection,
    *,
    attempt_id: str,
    release: bool,
    actual_native: Decimal,
    actual_crd: Decimal,
    actual_micros: int,
    evidence_source: str,
    reason: str,
    now: datetime,
    verification_ref: str | None = None,
) -> SettlementTransitionResult:
    """Atomically reconcile one ``pending`` or ``reserved`` dispatch in its originating windows."""

    row = conn.execute(
        """
        SELECT attempt_id, provider, operation, auth_mode, route_id,
               native_pool_id, grant_window_start, key_pool_id, budget_window_start,
               reserved_native_text, reserved_crd_text, reserved_micros,
               sync_generation, state
        FROM dispatch_settlements
        WHERE attempt_id = ?
        """,
        (attempt_id,),
    ).fetchone()
    if row is None:
        return SettlementTransitionResult(applied=False, state=None)
    current = SettlementState(str(row["state"]))
    if current not in (SettlementState.RESERVED, SettlementState.PENDING):
        return SettlementTransitionResult(applied=False, state=current)
    if release:
        return _apply_reconciliation_release_sync(
            conn,
            row=row,
            attempt_id=attempt_id,
            evidence_source=evidence_source,
            reason=reason,
            now=now,
            verification_ref=verification_ref,
        )

    res = record_settlement_finalized_sync(
        conn,
        attempt_id=attempt_id,
        actual_native=actual_native,
        actual_crd=actual_crd,
        actual_micros=actual_micros,
        evidence_source=evidence_source,
        reason=reason,
        now=now,
        check_overcharge=True,
    )
    if not res.applied:
        return res

    provider = str(row["provider"])
    operation = LimitOperation(str(row["operation"]))
    auth_mode = AuthMode(str(row["auth_mode"]))
    reserved_crd = _decimal(row["reserved_crd_text"]) or Decimal("0")
    adm_row = conn.execute(
        "SELECT state, pool_id, grant_window_start, reserved_crd_text "
        "FROM provider_limit_admissions WHERE attempt_id = ?",
        (attempt_id,),
    ).fetchone()
    pool_id = (
        adm_row["pool_id"]
        if adm_row is not None and adm_row["pool_id"] is not None
        else row["native_pool_id"]
    )
    old_native: Decimal | None = None
    new_native: Decimal | None = None
    if adm_row is None or adm_row["state"] == "reserved":
        old_native, new_native = _apply_reconciled_pool_debit_sync(
            conn,
            attempt_id=attempt_id,
            provider=provider,
            operation=operation,
            auth_mode=auth_mode,
            pool_id=pool_id,
            actual_native=actual_native,
            actual_crd=actual_crd,
            evidence_source=evidence_source,
            sync_gen=int(row["sync_generation"] or 0),
            now=now,
        )
        held_crd = (
            (_decimal(adm_row["reserved_crd_text"]) or reserved_crd)
            if adm_row is not None
            else reserved_crd
        )
        _adjust_grant_window_sync(
            conn,
            provider=provider,
            auth_mode=auth_mode.value,
            operation=operation.value,
            window_start_text=(
                adm_row["grant_window_start"]
                if adm_row is not None and adm_row["grant_window_start"] is not None
                else row["grant_window_start"]
            ),
            reserved_delta=-held_crd,
            consumed_delta=actual_crd,
        )
        if adm_row is not None:
            conn.execute(
                "UPDATE provider_limit_admissions SET state = 'finalized' WHERE attempt_id = ?",
                (attempt_id,),
            )

    _adjust_pool_budget_window_sync(
        conn,
        key_pool_id=row["key_pool_id"],
        window_start=row["budget_window_start"],
        reserved_micros=int(row["reserved_micros"] or 0),
        actual_micros=actual_micros,
        now=now,
    )
    _resolve_execution_dispatch_sync(conn, attempt_id=attempt_id, final_state="completed", now=now)
    insert_limit_audit_event_sync(
        conn,
        LimitAuditEvent.model_construct(
            event_id=uuid.uuid4().hex,
            provider=provider,
            auth_mode=auth_mode,
            operation=operation,
            pool_id=pool_id,
            observed_at=now,
            source=evidence_source,
            reason="reconciled_settlement",
            old_native=old_native,
            new_native=new_native,
            crd_debit=actual_crd,
            native_debit=actual_native,
            confidence=Confidence.OBSERVED,
            local_attempt_id=attempt_id,
            detail={
                "reason": reason,
                "verification_ref": verification_ref,
                "overcharge_detected": res.overcharge_detected,
                "route_suspended": res.route_suspended,
            },
        ),
    )
    return res


_LIVE_AUTHORITY_LEASE_FILTER = (
    "NOT EXISTS ("
    "SELECT 1 FROM execution_dispatches d "
    "JOIN execution_authority_leases l "
    "ON (l.authority_key = d.authority_key || ':' || d.pool_id "
    "OR l.authority_key = d.authority_key) "
    "WHERE d.attempt_id = dispatch_settlements.attempt_id "
    "AND d.state = 'dispatched' "
    "AND l.state = 'active' "
    "AND l.fencing_token = d.fencing_token "
    "AND l.expires_at > ?"
    ")"
)


def _resolve_execution_dispatch_sync(
    conn: sqlite3.Connection,
    *,
    attempt_id: str,
    final_state: Literal["completed", "failed"],
    now: datetime,
) -> None:
    """Resolve an open ``execution_dispatches`` row inside the reconciliation commit."""

    conn.execute(
        """
        UPDATE execution_dispatches
        SET state = ?, resolved_at = ?
        WHERE attempt_id = ? AND state IN ('dispatched', 'uncertain')
        """,
        (final_state, stored_timestamp(now), attempt_id),
    )


def recover_open_settlements_sync(
    conn: sqlite3.Connection,
    *,
    provider: str = SCRAPECREATORS_PROVIDER,
    attempt_ids: tuple[str, ...] | None = None,
    now: datetime,
    reason: str = "process_restart",
) -> list[str]:
    """Transition open ``reserved`` settlements to durable ``pending`` on restart recovery.

    Excludes attempts currently ``dispatched`` under an active unexpired
    ``execution_authority_leases`` row so starting or restarting a sibling
    process never clobbers another process's live in-flight dispatch or frees
    its strict concurrency slot prematurely.
    """

    now_ts = stored_timestamp(now)
    if attempt_ids is not None:
        if not attempt_ids:
            return []
        placeholders = ",".join("?" for _ in attempt_ids)
        rows = conn.execute(
            f"SELECT attempt_id FROM dispatch_settlements "
            f"WHERE provider = ? AND state = 'reserved' "
            f"AND attempt_id IN ({placeholders}) AND {_LIVE_AUTHORITY_LEASE_FILTER}",
            (provider, *attempt_ids, now_ts),
        ).fetchall()
    else:
        rows = conn.execute(
            f"SELECT attempt_id FROM dispatch_settlements "
            f"WHERE provider = ? AND state = 'reserved' AND {_LIVE_AUTHORITY_LEASE_FILTER}",
            (provider, now_ts),
        ).fetchall()
    transitioned: list[str] = []
    for row in rows:
        aid = str(row["attempt_id"])
        outcome = mark_settlement_pending_sync(
            conn, attempt_id=aid, reason=reason, now=now, release_concurrency=True
        )
        if outcome.applied:
            transitioned.append(aid)
    return transitioned


def get_settlement_sync(
    conn: sqlite3.Connection, attempt_id: str
) -> DispatchSettlementRecord | None:
    row = conn.execute(
        "SELECT * FROM dispatch_settlements WHERE attempt_id = ?", (attempt_id,)
    ).fetchone()
    return None if row is None else _record_from_mapping(row)


def list_pending_settlements_sync(
    conn: sqlite3.Connection, *, provider: str | None = None
) -> list[DispatchSettlementRecord]:
    if provider is not None:
        rows = conn.execute(
            "SELECT * FROM dispatch_settlements WHERE state = 'pending' AND provider = ? "
            "ORDER BY created_at, attempt_id",
            (provider,),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM dispatch_settlements WHERE state = 'pending' "
            "ORDER BY created_at, attempt_id"
        ).fetchall()
    return [_record_from_mapping(row) for row in rows]


# ----------------------------------------------------------- async session reads & helpers


async def get_settlement(session: AsyncSession, attempt_id: str) -> DispatchSettlementRecord | None:
    """Return one stored settlement record by ``attempt_id``, or ``None``."""

    row = await session.get(DispatchSettlementRow, attempt_id)
    return None if row is None else _record_from_orm(row)


async def list_pending_settlements(
    session: AsyncSession, *, provider: str | None = None
) -> list[DispatchSettlementRecord]:
    """Return all durable ``pending`` settlements, optionally filtered by provider."""

    stmt = select(DispatchSettlementRow).where(
        DispatchSettlementRow.state == SettlementState.PENDING.value
    )
    if provider is not None:
        stmt = stmt.where(DispatchSettlementRow.provider == provider)
    rows = (
        await session.scalars(
            stmt.order_by(DispatchSettlementRow.created_at, DispatchSettlementRow.attempt_id)
        )
    ).all()
    return [_record_from_orm(row) for row in rows]


async def get_active_route_suspension(
    session: AsyncSession, provider: str, route_id: str | None
) -> SuspendedRouteRecord | None:
    """Return the active route suspension for ``(provider, route_id)``, or ``None``."""

    if not route_id:
        return None
    row = await session.get(ProviderRouteSuspensionRow, (provider, route_id))
    if row is None or row.cleared_at is not None:
        return None
    return _suspension_from_orm(row)


async def read_scrapecreators_policy(
    session: AsyncSession, project_id: UUID
) -> ScrapeCreatorsProjectPolicy:
    """Read live effective ScrapeCreators project cost policy inside an async session."""

    sys_raw = (
        await session.execute(
            text("SELECT document FROM system_settings WHERE namespace = 'projects'")
        )
    ).scalar_one_or_none()
    prj_raw = (
        await session.execute(
            text(
                "SELECT overrides FROM project_settings "
                "WHERE project_id = :pid AND namespace = 'projects'"
            ),
            {"pid": str(project_id)},
        )
    ).scalar_one_or_none()
    return resolve_scrapecreators_policy_from_docs(
        _decode_json_object(sys_raw),
        _decode_json_object(prj_raw),
    )


async def pending_metering_for_project(
    session: AsyncSession,
    *,
    project_id: UUID,
    since: datetime | None = None,
    until: datetime | None = None,
    provider: str | None = None,
) -> dict[tuple[str, UsageOperation], PendingMeteringSummary]:
    """Summarize open reserved/pending dispatch settlements in one project usage window."""

    stmt = select(
        DispatchSettlementRow.provider,
        DispatchSettlementRow.operation,
        DispatchSettlementRow.reserved_native_text,
        DispatchSettlementRow.reserved_micros,
    ).where(
        DispatchSettlementRow.project_id == str(project_id),
        DispatchSettlementRow.state.in_(
            (SettlementState.RESERVED.value, SettlementState.PENDING.value)
        ),
    )
    if provider is not None:
        stmt = stmt.where(DispatchSettlementRow.provider == provider)
    if since is not None:
        stmt = stmt.where(DispatchSettlementRow.created_at >= _timestamp(since))
    if until is not None:
        stmt = stmt.where(DispatchSettlementRow.created_at <= _timestamp(until))
    rows = (await session.execute(stmt)).all()
    acc: dict[tuple[str, UsageOperation], tuple[int, Decimal, int]] = {}
    for row_provider, row_op, reserved_native_text, reserved_micros in rows:
        try:
            op = UsageOperation(str(row_op))
        except ValueError:
            continue
        key = (str(row_provider), op)
        prev_count, prev_credits, prev_micros = acc.get(key, (0, Decimal("0"), 0))
        native = _decimal(reserved_native_text) or Decimal("0")
        micros = max(0, int(reserved_micros or 0))
        acc[key] = (prev_count + 1, prev_credits + native, prev_micros + micros)
    return {
        key: PendingMeteringSummary(
            count=count,
            reserved_credits=credits,
            reserved_cost_usd=Decimal(micros) / Decimal("1000000"),
        )
        for key, (count, credits, micros) in acc.items()
    }


__all__ = [
    "DispatchSettlementRow",
    "ProviderRouteSuspensionRow",
    "SettlementReserveInput",
    "SettlementTransitionResult",
    "apply_reconciliation_sync",
    "attach_settlement_budget_sync",
    "clear_route_suspension_sync",
    "get_active_route_suspension",
    "get_active_route_suspension_sync",
    "get_settlement",
    "get_settlement_sync",
    "insert_limit_audit_event_sync",
    "list_pending_settlements",
    "list_pending_settlements_sync",
    "mark_settlement_pending_sync",
    "pending_metering_for_project",
    "read_scrapecreators_policy",
    "read_scrapecreators_policy_sync",
    "record_settlement_finalized_sync",
    "record_settlement_released_sync",
    "record_settlement_reserved_sync",
    "recover_open_settlements_sync",
    "resolve_scrapecreators_policy_from_docs",
    "suspend_route_sync",
]
