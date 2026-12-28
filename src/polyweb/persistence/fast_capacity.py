"""Single-hop atomic SQLite capacity pre-dispatch and post-dispatch transactions.

Each entry point runs inside one ``BEGIN IMMEDIATE ... COMMIT`` transaction on
:class:`~polyweb.persistence.sqlite_fast.SQLiteFastExecutor`, replacing dozens
of sequential ``aiosqlite`` round-trips and 4-5 separate write commits per
request with two compact, strictly atomic transactions:

1. :func:`pre_dispatch_sync`: re-verifies live actor authority, binding
   revision, credential generation and secret slot, pool/allocation snapshot,
   and provider config raw JSON, then atomically performs native rate/funds
   checks, strict window/concurrency checks, vault-pool budget reservation,
   and fenced ``execution_dispatches`` recording.
2. :func:`settle_success_sync`: atomically finalizes capacity/strict state,
   settles vault-pool actual spend, resolves the ``execution_dispatches``
   record, and inserts usage, health, and optional quota telemetry inside
   independent SQLite savepoints so telemetry failures never roll back
   capacity settlement.
"""

from __future__ import annotations

import math
import sqlite3
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, Literal, cast
from uuid import UUID

from polyweb.models import budget_period as _bp
from polyweb.models.budget_period import BudgetPeriod, window_bounds, window_start
from polyweb.models.contracts import (
    ProviderHealth,
    QuotaSnapshot,
    UnitKind,
    UsageCost,
    UsageEvent,
)
from polyweb.models.credentials import CredentialOperation
from polyweb.models.observability import ActorType, AttemptBinding, ExecutionAttribution
from polyweb.models.projects import (
    CredentialInstanceRead,
    CredentialOwnerScope,
    ProjectContext,
    ProjectStatus,
)
from polyweb.models.provider_limits import (
    AuthMode,
    Confidence,
    CRDGrantsSummary,
    LimitAdmission,
    LimitAuditEvent,
    LimitDebit,
    LimitDeniedError,
    LimitOperation,
    NativePool,
    RateObservation,
    RateUnit,
    RateWindow,
    RateWindowName,
    local_funds_denial,
    local_rate_denial,
    unpriced_ceiling_error,
)
from polyweb.models.schema_enums import AuthorityState, DispatchState, PoolStatus
from polyweb.persistence.bindings import StoredBinding
from polyweb.persistence.fast_reads import (
    _ENCRYPTED_SECRET_PREFIX,
    _TOMBSTONE_PREFIX,
    _decode_operations,
    _read_credential_slot_info,
    _read_pool_placement_and_cap_sync,
    read_project_context_sync,
    read_runtime_settings_sync,
)
from polyweb.persistence.limit_ledger import (
    _MIN_UTC,
    _WINDOW_SECONDS,
    SCRAPECREATORS_PROVIDER,
    VENDOR_INLINE_SOURCE,
    _admission_values,
    _attribution_values,
    _decimal,
    _instant,
    _load_tiers,
    _pool_values,
    _text,
    is_expired_keenable_402,
    is_parallel_estimated_overage_pool,
    pool_sync_generation_sync,
    reconcile_pool_debit,
    safe_window_cutoff,
    safe_window_expires_at,
    sync_single_tier_json,
)
from polyweb.persistence.limit_strict import (
    StrictAttemptSpec,
    _native_payload,
    _strict_admission,
    _strict_attribution,
    _strict_concurrency_denial,
    _strict_payload_json,
    _strict_provider_label,
    _strict_reservation_time,
    _strict_spec_payload,
    _strict_spec_payload_of,
    _validate_strict_spec,
)
from polyweb.persistence.pools import StoredAllocation, StoredPool
from polyweb.persistence.settlement import (
    SettlementReserveInput,
    insert_limit_audit_event_sync,
    record_settlement_finalized_sync,
    record_settlement_reserved_sync,
)
from polyweb.persistence.storage import _timestamp, sanitized_metadata_json
from polyweb.persistence.timestamps import stored_timestamp

_ACTIVE_STRICT_WHERE = (
    "((state = 'reserved' AND "
    "coalesce(json_extract(rate_reservations_json, '$.dispatch_completed'), 0) = 0) "
    "OR (state = 'finalized' AND "
    "json_extract(rate_reservations_json, '$.outcome') = 'uncertain')) "
    "AND json_extract(rate_reservations_json, '$.kind') = 'strict'"
)
_DAY_SECONDS = 86400
_WEEK_SECONDS = 604800
_MONTH_SECONDS = 2592000


# ------------------------------------------------------------------ contracts


class PreDispatchRejection(Exception):
    """Typed non-SQLite rejection raised inside :func:`pre_dispatch_sync`."""

    def __init__(self, kind: str, message: str) -> None:
        super().__init__(message)
        self.kind = kind
        self.message = message


@dataclass(frozen=True, slots=True)
class LegCheckSpec:
    """Expected live leg snapshot verified immediately before admission."""

    account_id: UUID
    context: ProjectContext
    expected_attribution: ExecutionAttribution
    binding: StoredBinding
    operation: CredentialOperation
    provider: str
    credential_id: UUID
    expected_generation: int
    expected_auth_mode: str
    expected_token_generation: int | None
    expected_secret: str
    expected_pool: StoredPool | None
    expected_allocation: StoredAllocation | None
    expected_config_raw: str | None
    decide_allowed: Callable[[ProjectContext], bool]
    decrypt_slot: Callable[[str, Mapping[str, str]], str | None]
    deadline_passed: Callable[[], bool]


@dataclass(frozen=True, slots=True)
class NativePrecheckInputs:
    """Live durable state read inside ``BEGIN IMMEDIATE`` for native gate decisions."""

    now: datetime
    scoped_pool: NativePool | None
    daily_pool: NativePool | None
    base_daily_pool: NativePool | None
    grants: CRDGrantsSummary | None
    observations: tuple[RateObservation, ...]
    window_used: Mapping[tuple[str, RateWindowName], Decimal]


@dataclass(frozen=True, slots=True)
class NativePrecheckResult:
    """Outcome of the pure domain native gate evaluation."""

    admission: LimitAdmission | None = None
    denial: LimitDeniedError | None = None
    audit_event: LimitAuditEvent | None = None
    unpriced_error: Exception | None = None


@dataclass(frozen=True, slots=True)
class NativeCapacitySpec:
    """Parameters for native pool, rate, grant, and funds checks."""

    provider: str
    operation: LimitOperation
    auth_mode: AuthMode
    scoped_pool_id: str | None
    base_pool_id: str | None
    default_native_unit: UnitKind
    scoped_daily_pool_id: str | None
    base_daily_pool_id: str | None
    rate_windows: tuple[RateWindow, ...]
    evaluate: Callable[[NativePrecheckInputs], NativePrecheckResult]
    credential_generation: int = 0


@dataclass(frozen=True, slots=True)
class BudgetReserveSpec:
    """Parameters for vault-pool calendar-window budget reservation."""

    key_pool_id: UUID
    cost_micros: int | None
    fail_closed_if_capped_and_unpriced: bool = False


@dataclass(frozen=True, slots=True)
class DispatchRecordSpec:
    """Parameters for fenced ``execution_dispatches`` recording."""

    authority_key: str
    ledger_key: str
    fencing_token: int
    request_id: str
    project_id: UUID
    pool_id: UUID
    operation: CredentialOperation
    actor_type: ActorType
    actor_id: UUID
    credential_id: UUID | None
    binding_id: UUID | None


@dataclass(frozen=True, slots=True)
class PreDispatchRequest:
    """Complete input bundle for one atomic pre-dispatch transaction."""

    attempt_id: str
    provider: str
    operation: LimitOperation
    auth_mode: AuthMode
    leg_check: LegCheckSpec
    native_spec: NativeCapacitySpec | None
    strict_spec: StrictAttemptSpec | None
    budget_spec: BudgetReserveSpec | None
    dispatch_spec: DispatchRecordSpec | None
    clock: Callable[[], datetime]
    dispatch_clock: Callable[[], datetime] | None = None
    policy_check: Callable[[sqlite3.Connection], None] | None = None
    route_id: str | None = None


@dataclass(frozen=True, slots=True)
class PreDispatchOutcome:
    """Result of one atomic :func:`pre_dispatch_sync` transaction."""

    refreshed_project_cap: int | None = None
    created_at: datetime | None = None
    admission: LimitAdmission | None = None
    budget_window: str | None = None
    config_drift: bool = False
    fenced: bool = False
    denial: LimitDeniedError | None = None


@dataclass(frozen=True, slots=True)
class BudgetSettleSpec:
    """Parameters for settling vault-pool actual spend."""

    key_pool_id: UUID
    reserved_micros: int
    actual_micros: int
    window_start: str


@dataclass(frozen=True, slots=True)
class UsageWriteSpec:
    """Parameters for persisting one usage event row."""

    event: UsageEvent
    attribution: ExecutionAttribution
    trace_id: str | None
    binding: AttemptBinding | None
    cost: UsageCost | None


@dataclass(frozen=True, slots=True)
class QuotaWriteSpec:
    """Parameters for persisting one local adapter quota snapshot."""

    snapshot: QuotaSnapshot
    credential_id: UUID | None
    pool_id: UUID | None


@dataclass(frozen=True, slots=True)
class SettleSuccessRequest:
    """Complete input bundle for one atomic post-dispatch success transaction."""

    now: datetime
    debit: LimitDebit | None
    strict_attempt_id: str | None
    budget_settle: BudgetSettleSpec | None
    dispatch_project_id: UUID | None
    dispatch_attempt_id: str | None
    usage: UsageWriteSpec | None
    health: ProviderHealth | None
    health_credential_id: UUID | None
    quota: QuotaWriteSpec | None = None


# ----------------------------------------------------------- row helpers


def _native_pool_from_row(row: sqlite3.Row) -> NativePool:
    return NativePool.model_construct(
        pool_id=str(row["pool_id"]),
        provider=str(row["provider"]),
        auth_mode=AuthMode(str(row["auth_mode"])),
        native_unit=UnitKind(str(row["native_unit"])),
        remaining=_decimal(row["remaining_text"]),
        allowance=_decimal(row["allowance_text"]),
        actual_spend_usd=_decimal(row["actual_spend_usd_text"]),
        source=str(row["source"]),
        confidence=Confidence(str(row["confidence"])),
        reset_at=_instant(row["reset_at"]),
        observed_at=_instant(row["observed_at"]),
        version=int(row["version"]),
        credential_generation=int(row["credential_generation"]),
        next_sync_at=_instant(row["next_sync_at"]),
        stale=bool(row["stale"]),
        manual_anchor=bool(row["manual_anchor"]),
        tiers=_load_tiers(row["tier_json"]),
        tier_split_known=bool(row["tier_split_known"]),
    )


def _get_native_pool_sync(conn: sqlite3.Connection, pool_id: str) -> NativePool | None:
    row = conn.execute(
        """
        SELECT pool_id, provider, auth_mode, native_unit, remaining_text,
               allowance_text, actual_spend_usd_text, source, confidence,
               reset_at, observed_at, version, credential_generation,
               next_sync_at, stale, manual_anchor, tier_json, tier_split_known
        FROM provider_native_pools
        WHERE pool_id = ?
        """,
        (pool_id,),
    ).fetchone()
    return None if row is None else _native_pool_from_row(row)


def _ensure_native_pool_sync(conn: sqlite3.Connection, pool: NativePool) -> NativePool:
    existing = _get_native_pool_sync(conn, pool.pool_id)
    if existing is not None:
        return existing
    values = _pool_values(pool)
    cols = ", ".join(values)
    placeholders = ", ".join("?" for _ in values)
    conn.execute(
        f"INSERT OR IGNORE INTO provider_native_pools ({cols}) VALUES ({placeholders})",
        tuple(values.values()),
    )
    return _get_native_pool_sync(conn, pool.pool_id) or pool


def _read_observations_sync(conn: sqlite3.Connection, provider: str) -> tuple[RateObservation, ...]:
    rows = conn.execute(
        """
        SELECT bucket_id, provider, auth_mode, window, unit, operation,
               limit_text, remaining_text, reset_at, observed_at, source,
               confidence, stale
        FROM provider_rate_observations
        WHERE provider = ?
        """,
        (provider,),
    ).fetchall()
    result: list[RateObservation] = []
    for row in rows:
        observed_at = _instant(row["observed_at"])
        if observed_at is None:
            continue
        result.append(
            RateObservation.model_construct(
                bucket_id=str(row["bucket_id"]),
                provider=str(row["provider"]),
                auth_mode=AuthMode(str(row["auth_mode"])),
                window=RateWindowName(str(row["window"])),
                unit=RateUnit(str(row["unit"])),
                limit=_decimal(row["limit_text"]),
                remaining=_decimal(row["remaining_text"]),
                reset_at=_instant(row["reset_at"]),
                observed_at=observed_at,
                operation=(
                    LimitOperation(str(row["operation"])) if row["operation"] is not None else None
                ),
                source=str(row["source"]),
                confidence=Confidence(str(row["confidence"])),
                stale=bool(row["stale"]),
            )
        )
    return tuple(result)


def _rate_used_batch_sync(
    conn: sqlite3.Connection,
    queries: Sequence[tuple[str, datetime]],
) -> list[Decimal]:
    """Sum rate-attempt units for several ``(bucket_id, start)`` pairs in one SQLite call."""

    if not queries:
        return []
    if len(queries) == 1:
        bucket_id, start = queries[0]
        row = conn.execute(
            """
            SELECT COALESCE(SUM(CAST(units_text AS NUMERIC)), 0)
            FROM provider_rate_attempts
            WHERE bucket_id = ? AND attempted_at >= ?
            """,
            (bucket_id, _timestamp(start)),
        ).fetchone()
        return [Decimal(str(row[0] if row is not None else 0))]
    parts: list[str] = []
    params: list[Any] = []
    for idx, (bucket_id, start) in enumerate(queries):
        parts.append(
            f"SELECT {idx} AS idx, COALESCE(SUM(CAST(units_text AS NUMERIC)), 0) AS total "
            "FROM provider_rate_attempts WHERE bucket_id = ? AND attempted_at >= ?"
        )
        params.extend((bucket_id, _timestamp(start)))
    totals = [Decimal("0")] * len(queries)
    for row in conn.execute(" UNION ALL ".join(parts), params).fetchall():
        totals[int(row[0])] = Decimal(str(row[1]))
    return totals


def _window_retry_after_sync(
    conn: sqlite3.Connection,
    bucket_id: str,
    *,
    window_seconds: int,
    now: datetime,
    over: Decimal,
) -> int:
    start = safe_window_cutoff(now, window_seconds) or _MIN_UTC
    rows = conn.execute(
        """
        SELECT attempted_at, CAST(units_text AS NUMERIC)
        FROM provider_rate_attempts
        WHERE bucket_id = ? AND attempted_at >= ?
        ORDER BY attempted_at
        """,
        (bucket_id, _timestamp(start)),
    ).fetchall()
    freed = Decimal("0")
    sufficient_at: datetime | None = None
    for row in rows:
        attempted = _instant(row[0])
        if attempted is None:
            continue
        freed += Decimal(str(row[1]))
        if freed >= over:
            sufficient_at = attempted
            break
    if sufficient_at is None or freed < over:
        return window_seconds
    ready_at = safe_window_expires_at(sufficient_at, window_seconds)
    return max(1, math.ceil((ready_at - now).total_seconds()))


def _grant_rows_current(
    rows: Sequence[sqlite3.Row],
    *,
    version: int,
    end: str,
    amounts: dict[str, str],
) -> bool:
    if len(rows) != 2:
        return False
    return all(
        int(row["version"]) == version
        and str(row["period_end"]) == end
        and str(row["granted_crd_text"]) == amounts.get(str(row["operation"]))
        for row in rows
    )


def _upsert_grant_rows(
    conn: sqlite3.Connection,
    *,
    provider: str,
    auth_mode: AuthMode,
    start: str,
    end: str,
    version: int,
    amounts: dict[str, str],
) -> None:
    conn.executemany(
        """
        INSERT INTO provider_crd_grants (
            provider, operation, auth_mode, period_start, period_end,
            granted_crd_text, consumed_crd_text, reserved_crd_text, version
        ) VALUES (?, ?, ?, ?, ?, ?, '0', '0', ?)
        ON CONFLICT(provider, operation, auth_mode, period_start) DO UPDATE SET
            period_end = excluded.period_end,
            granted_crd_text = excluded.granted_crd_text,
            version = excluded.version
        """,
        [
            (provider, op_name, auth_mode.value, start, end, granted, version)
            for op_name, granted in amounts.items()
        ],
    )


def _budget_grants_sync(
    conn: sqlite3.Connection, provider: str, auth_mode: AuthMode, *, now: datetime
) -> tuple[list[sqlite3.Row], CRDGrantsSummary | None]:
    config = conn.execute(
        """
        SELECT period, search_crd_text, fetch_crd_text, version
        FROM provider_budgets
        WHERE provider = ? AND auth_mode = ?
        """,
        (provider, auth_mode.value),
    ).fetchone()
    if config is None:
        return [], None
    period = cast(BudgetPeriod, str(config["period"]))
    start, end = window_bounds(now, period)
    version = int(config["version"])
    amounts = {
        "search": str(config["search_crd_text"]),
        "fetch": str(config["fetch_crd_text"]),
    }
    rows = _select_grant_rows(conn, provider, auth_mode, start)
    if not _grant_rows_current(rows, version=version, end=end, amounts=amounts):
        _upsert_grant_rows(
            conn,
            provider=provider,
            auth_mode=auth_mode,
            start=start,
            end=end,
            version=version,
            amounts=amounts,
        )
        rows = _select_grant_rows(conn, provider, auth_mode, start)
    return rows, _summary_from_grant_rows(provider, auth_mode, rows)


def _select_grant_rows(
    conn: sqlite3.Connection, provider: str, auth_mode: AuthMode, period_start: str
) -> list[sqlite3.Row]:
    rows = conn.execute(
        """
        SELECT operation, period_start, period_end, granted_crd_text,
               consumed_crd_text, reserved_crd_text, version
        FROM provider_crd_grants
        WHERE provider = ? AND auth_mode = ? AND period_start = ?
        """,
        (provider, auth_mode.value, period_start),
    ).fetchall()
    return cast(list[sqlite3.Row], rows)


def _summary_from_grant_rows(
    provider: str, auth_mode: AuthMode, rows: Sequence[sqlite3.Row]
) -> CRDGrantsSummary | None:
    if not rows:
        return None
    summary = CRDGrantsSummary(
        provider=provider,
        auth_mode=auth_mode,
        period_start=datetime.fromisoformat(str(rows[0]["period_start"])).date(),
        period_end=datetime.fromisoformat(str(rows[0]["period_end"])).date(),
        version=int(rows[0]["version"]),
    )
    for row in rows:
        op = LimitOperation(str(row["operation"]))
        granted = _decimal(row["granted_crd_text"]) or Decimal("0")
        consumed = _decimal(row["consumed_crd_text"]) or Decimal("0")
        reserved = _decimal(row["reserved_crd_text"]) or Decimal("0")
        if op is LimitOperation.SEARCH:
            summary.search_granted_crd = granted
            summary.search_consumed_crd = consumed
            summary.search_reserved_crd = reserved
        else:
            summary.fetch_granted_crd = granted
            summary.fetch_consumed_crd = consumed
            summary.fetch_reserved_crd = reserved
    return summary


def _adjust_grant_sync(
    conn: sqlite3.Connection,
    provider: str,
    auth_mode: AuthMode,
    operation: LimitOperation,
    *,
    window_start_text: str | None,
    reserved_delta: Decimal | None = None,
    consumed_delta: Decimal | None = None,
) -> None:
    if reserved_delta in (None, Decimal("0")) and consumed_delta in (None, Decimal("0")):
        return
    if window_start_text is None:
        return
    row = conn.execute(
        """
        SELECT reserved_crd_text, consumed_crd_text
        FROM provider_crd_grants
        WHERE provider = ? AND operation = ? AND auth_mode = ? AND period_start = ?
        """,
        (provider, operation.value, auth_mode.value, window_start_text),
    ).fetchone()
    if row is None:
        return
    reserved = (_decimal(row["reserved_crd_text"]) or Decimal("0")) + (
        reserved_delta or Decimal("0")
    )
    consumed = (_decimal(row["consumed_crd_text"]) or Decimal("0")) + (
        consumed_delta or Decimal("0")
    )
    conn.execute(
        """
        UPDATE provider_crd_grants
        SET reserved_crd_text = ?, consumed_crd_text = ?
        WHERE provider = ? AND operation = ? AND auth_mode = ? AND period_start = ?
        """,
        (
            _text(reserved if reserved > 0 else Decimal("0")),
            _text(consumed if consumed > 0 else Decimal("0")),
            provider,
            operation.value,
            auth_mode.value,
            window_start_text,
        ),
    )


# ------------------------------------------------------- pre-dispatch helpers


def _verify_live_leg_sync(
    conn: sqlite3.Connection, spec: LegCheckSpec, *, now: datetime
) -> tuple[int | None, bool]:
    """Re-verify live authority, binding, credential, secret, pool, and config.

    Returns ``(refreshed_project_cap, config_drifted)``.
    """

    live, status = read_project_context_sync(
        conn,
        account_id=spec.account_id,
        project_id=spec.context.project_id,
        principal=spec.context.principal,
        reverify_api_key=True,
        now=now,
    )
    if (
        live is None
        or status is not ProjectStatus.ACTIVE
        or not spec.decide_allowed(live)
        or (
            live.project_id != spec.expected_attribution.project_id
            or live.principal.actor_type != spec.expected_attribution.actor_type
            or live.principal.actor_id != spec.expected_attribution.actor_id
        )
    ):
        raise PreDispatchRejection("not_permitted", "execution is no longer permitted")

    credential = _verify_live_binding_and_credential(conn, spec, now=now)
    config_drifted = _verify_secret_and_config(conn, spec, credential, now=now)
    if config_drifted:
        return None, True
    refreshed_cap = _verify_live_pool_and_cap(conn, spec)
    return refreshed_cap, False


def _verify_live_binding_and_credential(
    conn: sqlite3.Connection, spec: LegCheckSpec, *, now: datetime
) -> CredentialInstanceRead:
    del now
    project_str = str(spec.context.project_id)
    row = conn.execute(
        """
        SELECT b.enabled_operations, b.version, b.credential_id,
               c.id AS c_id, c.account_id AS c_account_id, c.provider_type AS c_provider_type,
               c.owner_scope AS c_owner_scope, c.owner_project_id AS c_owner_project_id,
               c.label AS c_label, c.auth_mode AS c_auth_mode,
               c.generation AS c_generation, c.status AS c_status,
               g.permitted_operations AS grant_ops
        FROM project_provider_bindings b
        LEFT JOIN provider_credentials c ON c.id = b.credential_id
        LEFT JOIN credential_project_grants g
               ON g.credential_id = c.id AND g.project_id = b.project_id
        WHERE b.id = ? AND b.project_id = ?
        """,
        (str(spec.binding.id), project_str),
    ).fetchone()
    if (
        row is None
        or int(row["version"]) != spec.binding.version
        or row["credential_id"] != str(spec.credential_id)
        or spec.operation not in _decode_operations(row["enabled_operations"])
    ):
        raise PreDispatchRejection("binding_missing", "the binding is no longer enabled and usable")

    if (
        row["c_id"] is None
        or row["c_account_id"] != str(spec.account_id)
        or row["c_status"] != "active"
        or int(row["c_generation"]) != spec.expected_generation
    ):
        raise PreDispatchRejection(
            "binding_missing", "the credential is no longer usable for this attempt"
        )
    scope = row["c_owner_scope"]
    if scope == CredentialOwnerScope.PROJECT.value:
        if row["c_owner_project_id"] != project_str:
            raise PreDispatchRejection(
                "binding_missing", "the credential is no longer usable for this attempt"
            )
    elif scope == CredentialOwnerScope.SYSTEM.value:
        if spec.operation not in _decode_operations(row["grant_ops"]):
            raise PreDispatchRejection(
                "binding_missing", "the credential is no longer usable for this attempt"
            )
    else:
        raise PreDispatchRejection(
            "binding_missing", "the credential is no longer usable for this attempt"
        )
    owner_project = row["c_owner_project_id"]
    return CredentialInstanceRead.model_construct(
        id=spec.credential_id,
        provider_type=row["c_provider_type"],
        owner_scope=CredentialOwnerScope(scope),
        owner_project_id=UUID(owner_project) if owner_project else None,
        label=row["c_label"],
        auth_mode=row["c_auth_mode"],
        generation=int(row["c_generation"]),
        status=row["c_status"],
    )


def _verify_secret_and_config(
    conn: sqlite3.Connection, spec: LegCheckSpec, credential: Any, *, now: datetime
) -> bool:
    """Verify secret material and check whether raw provider config drifted."""

    slot_name: str | None = None
    token_gen: int | None = None
    if spec.expected_auth_mode != "keyless":
        slot_name, token_gen, oauth_ok = _read_credential_slot_info(conn, credential, now=now)
        if not oauth_ok or token_gen != spec.expected_token_generation or slot_name is None:
            raise PreDispatchRejection(
                "binding_missing", "the credential material changed before dispatch"
            )
    config_key = f"provider.{spec.provider}"
    keys = [config_key]
    if slot_name is not None:
        keys.extend((_TOMBSTONE_PREFIX + slot_name, _ENCRYPTED_SECRET_PREFIX + slot_name))
    raw_settings = read_runtime_settings_sync(conn, keys)
    if slot_name is not None:
        plaintext = spec.decrypt_slot(slot_name, raw_settings)
        if plaintext is None or plaintext != spec.expected_secret:
            raise PreDispatchRejection(
                "binding_missing", "the credential material changed before dispatch"
            )
    live_config_raw = raw_settings.get(config_key)
    return spec.expected_config_raw is None or live_config_raw != spec.expected_config_raw


def _verify_live_pool_and_cap(conn: sqlite3.Connection, spec: LegCheckSpec) -> int | None:
    refreshed_cap, link, pool, allocation = _read_pool_placement_and_cap_sync(
        conn,
        account_id=spec.account_id,
        project_id=spec.context.project_id,
        credential_id=spec.credential_id,
        operation=spec.operation,
    )
    if spec.expected_pool is None:
        if link is not None:
            raise PreDispatchRejection(
                "binding_missing", "the provider configuration changed before dispatch"
            )
        return refreshed_cap
    if (
        link is None
        or link.pool_id != spec.expected_pool.id
        or pool is None
        or pool.status is not PoolStatus.ACTIVE
        or pool != spec.expected_pool
        or allocation != spec.expected_allocation
    ):
        raise PreDispatchRejection(
            "binding_missing", "the provider configuration changed before dispatch"
        )
    return refreshed_cap


def _collect_window_used_sync(
    conn: sqlite3.Connection,
    spec: NativeCapacitySpec,
    observations: tuple[RateObservation, ...],
    *,
    now: datetime,
) -> dict[tuple[str, RateWindowName], Decimal]:
    rate_keys: list[tuple[str, RateWindowName]] = []
    rate_queries: list[tuple[str, datetime]] = []
    for window in spec.rate_windows:
        if window.kind != "rate":
            continue
        matching = [
            obs
            for obs in observations
            if obs.bucket_id == window.bucket_id and obs.window is window.window
        ]
        latest = max(matching, key=lambda o: o.observed_at) if matching else None
        if latest is not None and latest.reset_at is not None and latest.reset_at <= now:
            latest = None
        start = (
            latest.observed_at
            if latest is not None
            else (now - timedelta(seconds=_WINDOW_SECONDS[window.window]))
        )
        rate_keys.append((window.bucket_id, window.window))
        rate_queries.append((window.bucket_id, start))
    if not rate_queries:
        return {}
    return dict(zip(rate_keys, _rate_used_batch_sync(conn, rate_queries), strict=True))


def _resolve_scoped_native_pool_sync(
    conn: sqlite3.Connection, spec: NativeCapacitySpec
) -> NativePool | None:
    if spec.scoped_pool_id is None:
        return None
    scoped_pool = _get_native_pool_sync(conn, spec.scoped_pool_id)
    if scoped_pool is not None or spec.scoped_pool_id == spec.base_pool_id:
        return scoped_pool
    return _ensure_native_pool_sync(
        conn,
        NativePool(
            pool_id=spec.scoped_pool_id,
            provider=spec.provider,
            auth_mode=spec.auth_mode,
            native_unit=spec.default_native_unit,
            source="credential_scope",
            confidence=Confidence.UNKNOWN,
            credential_generation=spec.credential_generation,
        ),
    )


def _scoped_daily_seed(
    pool_id: str, spec: NativeCapacitySpec, base_daily: NativePool | None
) -> NativePool:
    if base_daily is None:
        return NativePool(
            pool_id=pool_id,
            provider=spec.provider,
            auth_mode=spec.auth_mode,
            native_unit=spec.default_native_unit,
            source="credential_scope",
            confidence=Confidence.UNKNOWN,
        )
    return NativePool(
        pool_id=pool_id,
        provider=spec.provider,
        auth_mode=spec.auth_mode,
        native_unit=base_daily.native_unit,
        remaining=base_daily.remaining,
        allowance=base_daily.allowance,
        source=base_daily.source,
        confidence=base_daily.confidence,
        reset_at=base_daily.reset_at,
    )


def _resolve_daily_pools_sync(
    conn: sqlite3.Connection, spec: NativeCapacitySpec
) -> tuple[NativePool | None, NativePool | None]:
    if spec.base_daily_pool_id is None:
        return None, None
    base_daily = _get_native_pool_sync(conn, spec.base_daily_pool_id)
    if spec.scoped_daily_pool_id == spec.base_daily_pool_id:
        return base_daily, base_daily
    if spec.scoped_daily_pool_id is None:
        return base_daily, None
    daily_pool = _get_native_pool_sync(conn, spec.scoped_daily_pool_id)
    if daily_pool is None:
        daily_pool = _ensure_native_pool_sync(
            conn, _scoped_daily_seed(spec.scoped_daily_pool_id, spec, base_daily)
        )
    return base_daily, daily_pool


def _collect_native_inputs_sync(
    conn: sqlite3.Connection,
    spec: NativeCapacitySpec,
    *,
    now: datetime,
) -> tuple[NativePrecheckInputs, list[sqlite3.Row]]:
    scoped_pool = _resolve_scoped_native_pool_sync(conn, spec)
    base_daily, daily_pool = _resolve_daily_pools_sync(conn, spec)
    observations = _read_observations_sync(conn, spec.provider)
    window_used = _collect_window_used_sync(conn, spec, observations, now=now)
    grant_rows, grants = _budget_grants_sync(conn, spec.provider, spec.auth_mode, now=now)
    return (
        NativePrecheckInputs(
            now=now,
            scoped_pool=scoped_pool,
            daily_pool=daily_pool,
            base_daily_pool=base_daily,
            grants=grants,
            observations=observations,
            window_used=window_used,
        ),
        grant_rows,
    )


def _check_native_funds_sync(
    conn: sqlite3.Connection,
    admission: LimitAdmission,
    *,
    scoped_pool: NativePool | None = None,
) -> None:
    pool_id = admission.pool_id
    if pool_id is None:
        return
    if scoped_pool is not None and scoped_pool.pool_id == pool_id:
        if is_expired_keenable_402(
            provider=scoped_pool.provider,
            auth_mode=scoped_pool.auth_mode,
            source=scoped_pool.source,
            reset_at=scoped_pool.reset_at,
            observed_at=scoped_pool.observed_at,
            now=admission.created_at,
        ) or is_parallel_estimated_overage_pool(
            provider=scoped_pool.provider,
            auth_mode=scoped_pool.auth_mode,
            source=scoped_pool.source,
            confidence=scoped_pool.confidence,
        ):
            return
        stored = scoped_pool.remaining
    else:
        pool_row = conn.execute(
            "SELECT provider, auth_mode, source, confidence, remaining_text, reset_at, observed_at "
            "FROM provider_native_pools WHERE pool_id = ?",
            (pool_id,),
        ).fetchone()
        if pool_row is None:
            return
        if is_expired_keenable_402(
            provider=pool_row["provider"],
            auth_mode=pool_row["auth_mode"],
            source=pool_row["source"],
            reset_at=_instant(pool_row["reset_at"]),
            observed_at=_instant(pool_row["observed_at"]),
            now=admission.created_at,
        ) or is_parallel_estimated_overage_pool(
            provider=pool_row["provider"],
            auth_mode=pool_row["auth_mode"],
            source=pool_row["source"],
            confidence=pool_row["confidence"],
        ):
            return
        stored = _decimal(pool_row["remaining_text"])
    if stored is None:
        return
    rows = conn.execute(
        """
        SELECT reserved_native_text
        FROM provider_limit_admissions
        WHERE pool_id = ? AND state = 'reserved' AND attempt_id != ?
        """,
        (pool_id, admission.attempt_id),
    ).fetchall()
    reserved = sum(
        (_decimal(row["reserved_native_text"]) or Decimal("0") for row in rows),
        Decimal("0"),
    )
    own = admission.reserved_native if admission.reserved_native is not None else Decimal("0")
    if stored - reserved - own < 0:
        raise local_funds_denial(
            provider=admission.provider,
            operation=admission.operation,
            reasons=["funds_exhausted"],
        )


def _check_strict_capacity_sync(
    conn: sqlite3.Connection,
    spec: StrictAttemptSpec,
    *,
    operation: LimitOperation,
    created: datetime,
) -> None:
    units = spec.units_per_attempt
    if spec.windows:
        window_totals = _rate_used_batch_sync(
            conn,
            [
                (
                    window.bucket_id,
                    safe_window_cutoff(created, window.window_seconds) or _MIN_UTC,
                )
                for window in spec.windows
            ],
        )
        for window, used in zip(spec.windows, window_totals, strict=True):
            limit = Decimal(window.limit_units)
            if used + units > limit:
                wait = _window_retry_after_sync(
                    conn,
                    window.bucket_id,
                    window_seconds=window.window_seconds,
                    now=created,
                    over=used + units - limit,
                )
                raise local_rate_denial(
                    provider=_strict_provider_label(spec),
                    operation=operation,
                    reasons=[window.bucket_id],
                    retry_after_seconds=wait,
                )
    if spec.pool_id is not None:
        row = conn.execute(
            f"""
            SELECT
                COUNT(*) AS pool_open,
                COALESCE(SUM(CASE WHEN project_id = ? THEN 1 ELSE 0 END), 0) AS project_open
            FROM provider_limit_admissions
            WHERE upstream_pool_id = ? AND {_ACTIVE_STRICT_WHERE}
            """,
            (str(spec.project_id), str(spec.pool_id)),
        ).fetchone()
        pool_open = int(row["pool_open"]) if row is not None else 0
        project_open = int(row["project_open"]) if row is not None else 0
        if spec.pool_max_concurrency is not None and pool_open + 1 > spec.pool_max_concurrency:
            raise _strict_concurrency_denial(spec, "pool_concurrent_cap")
        if (
            spec.project_max_concurrency is not None
            and project_open + 1 > spec.project_max_concurrency
        ):
            raise _strict_concurrency_denial(spec, "project_concurrent_cap")
    elif spec.project_max_concurrency is not None:
        row = conn.execute(
            f"""
            SELECT COUNT(*)
            FROM provider_limit_admissions
            WHERE project_id = ? AND {_ACTIVE_STRICT_WHERE}
            """,
            (str(spec.project_id),),
        ).fetchone()
        project_open = int(row[0]) if row is not None else 0
        if project_open + 1 > spec.project_max_concurrency:
            raise _strict_concurrency_denial(spec, "project_concurrent_cap")


def _build_rate_attempt_rows(
    *,
    attempt_id: str,
    provider: str,
    operation: LimitOperation,
    auth_mode: AuthMode,
    spec: StrictAttemptSpec | None,
    core: LimitAdmission,
    created: datetime,
) -> list[tuple[Any, ...]]:
    attribution = _attribution_values(core)
    rate_rows: list[tuple[Any, ...]] = []
    created_ts = _timestamp(created)
    for res in core.rate_reservations:
        rate_rows.append(
            _rate_attempt_params(
                attempt_id=attempt_id,
                bucket_id=res.bucket_id,
                provider=provider,
                auth_mode=auth_mode,
                operation=operation,
                window_text=res.window.value,
                window_seconds=_WINDOW_SECONDS[res.window],
                units=res.units,
                attempted_at=created,
                attempted_ts=created_ts,
                attribution=attribution,
            )
        )
    if spec is not None:
        strict_attr = _strict_attribution(spec, request_id=core.request_id)
        for window in spec.windows:
            rate_rows.append(
                _rate_attempt_params(
                    attempt_id=attempt_id,
                    bucket_id=window.bucket_id,
                    provider=provider,
                    auth_mode=auth_mode,
                    operation=operation,
                    window_text=str(window.window_seconds),
                    window_seconds=window.window_seconds,
                    units=spec.units_per_attempt,
                    attempted_at=created,
                    attempted_ts=created_ts,
                    attribution=strict_attr,
                )
            )
    return rate_rows


def _insert_attempt_and_rates_sync(
    conn: sqlite3.Connection,
    *,
    attempt_id: str,
    provider: str,
    operation: LimitOperation,
    auth_mode: AuthMode,
    admission: LimitAdmission | None,
    spec: StrictAttemptSpec | None,
    core: LimitAdmission,
    created: datetime,
    grant_rows: Sequence[sqlite3.Row],
) -> None:
    for row in grant_rows:
        if str(row["operation"]) != core.operation.value:
            continue
        available = (
            Decimal(str(row["granted_crd_text"]))
            - Decimal(str(row["consumed_crd_text"]))
            - Decimal(str(row["reserved_crd_text"]))
        )
        if core.reserved_crd > available:
            raise local_funds_denial(
                provider=core.provider,
                operation=core.operation,
                reasons=["budget_exhausted"],
            )
    grant_window_start = str(grant_rows[0]["period_start"]) if grant_rows else None
    values = _admission_values(core)
    values["grant_window_start"] = grant_window_start
    if spec is not None:
        payload = _strict_spec_payload(spec)
        if admission is not None:
            payload["native"] = _native_payload(admission)
        values["rate_reservations_json"] = _strict_payload_json(payload)
    cols = ", ".join(values)
    placeholders = ", ".join("?" for _ in values)
    conn.execute(
        f"INSERT INTO provider_limit_admissions ({cols}) VALUES ({placeholders})",
        tuple(values.values()),
    )
    rate_rows = _build_rate_attempt_rows(
        attempt_id=attempt_id,
        provider=provider,
        operation=operation,
        auth_mode=auth_mode,
        spec=spec,
        core=core,
        created=created,
    )
    if rate_rows:
        conn.executemany(_INSERT_RATE_ATTEMPT_SQL, rate_rows)
    if core.reserved_crd > 0 and grant_window_start is not None:
        _adjust_grant_sync(
            conn,
            core.provider,
            core.auth_mode,
            core.operation,
            window_start_text=grant_window_start,
            reserved_delta=core.reserved_crd,
        )


_INSERT_RATE_ATTEMPT_SQL = """
INSERT OR IGNORE INTO provider_rate_attempts (
    attempt_id, bucket_id, provider, auth_mode, operation, window,
    unit, units_text, attempted_at, expires_at,
    project_id, credential_id, binding_id, upstream_pool_id,
    request_id, actor_type, actor_id
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""


def _rate_attempt_params(
    *,
    attempt_id: str,
    bucket_id: str,
    provider: str,
    auth_mode: AuthMode,
    operation: LimitOperation,
    window_text: str,
    window_seconds: int,
    units: Decimal,
    attempted_at: datetime,
    attempted_ts: str,
    attribution: Mapping[str, Any],
) -> tuple[Any, ...]:
    return (
        attempt_id,
        bucket_id,
        provider,
        auth_mode.value,
        operation.value,
        window_text,
        RateUnit.REQUESTS.value,
        _text(units) or "0",
        attempted_ts,
        _timestamp(safe_window_expires_at(attempted_at, window_seconds)),
        attribution["project_id"],
        attribution["credential_id"],
        attribution["binding_id"],
        attribution["upstream_pool_id"],
        attribution["request_id"],
        attribution["actor_type"],
        attribution["actor_id"],
    )


POOL_BUDGET_SNAPSHOT_SQL = (
    "SELECT p.budget_limit, p.budget_window_seconds, COALESCE(u.spent_micros, 0) FROM key_pools p "
    "LEFT JOIN pool_budget_usage u ON u.pool_id=p.id AND u.window_start="
    "CASE p.budget_window_seconds WHEN 86400 THEN :day WHEN 604800 THEN :week ELSE :month END "
    "WHERE p.id=:pool"
)


def _reserve_pool_budget_sync(
    conn: sqlite3.Connection,
    spec: BudgetReserveSpec,
    *,
    now: datetime,
    provider: str = "",
    operation: LimitOperation = LimitOperation.SEARCH,
) -> tuple[bool, str | None]:
    pool_str = str(spec.key_pool_id)
    if spec.cost_micros is None:
        cap = conn.execute(
            "SELECT budget_limit FROM key_pools WHERE id = ?", (pool_str,)
        ).fetchone()
        if cap is None:
            raise ValueError("vault pool no longer exists")
        if cap[0] is not None and spec.fail_closed_if_capped_and_unpriced:
            raise unpriced_ceiling_error(provider, operation)
        return True, None
    if spec.cost_micros < 0:
        raise ValueError("cost must be nonnegative")
    if spec.cost_micros == 0:
        return True, None
    params = {
        "pool": pool_str,
        "cost": spec.cost_micros,
        "day": window_start(now, _DAY_SECONDS),
        "week": window_start(now, _WEEK_SECONDS),
        "month": window_start(now, _MONTH_SECONDS),
        "updated": now.astimezone(UTC).isoformat(),
    }
    row = conn.execute(
        """
        INSERT INTO pool_budget_usage (pool_id, window_start, spent_micros, updated_at)
        SELECT id,
               CASE budget_window_seconds WHEN 86400 THEN :day
                    WHEN 604800 THEN :week ELSE :month END,
               :cost, :updated
        FROM key_pools
        WHERE id = :pool AND budget_limit IS NOT NULL AND :cost <= budget_limit
        ON CONFLICT(pool_id, window_start) DO UPDATE SET
            spent_micros = pool_budget_usage.spent_micros + excluded.spent_micros,
            updated_at = excluded.updated_at
        WHERE pool_budget_usage.spent_micros <=
            (SELECT budget_limit FROM key_pools WHERE id = :pool) - excluded.spent_micros
        RETURNING window_start
        """,
        params,
    ).fetchone()
    if row is not None:
        return True, str(row[0])
    cap = conn.execute("SELECT budget_limit FROM key_pools WHERE id = ?", (pool_str,)).fetchone()
    if cap is None:
        raise ValueError("vault pool no longer exists")
    return cap[0] is None, None


def _record_dispatch_fenced_sync(
    conn: sqlite3.Connection,
    spec: DispatchRecordSpec,
    *,
    attempt_id: str,
    now: datetime,
) -> bool:
    stamp = stored_timestamp(now)
    cursor = conn.execute(
        """
        INSERT INTO execution_dispatches (
            attempt_id, request_id, project_id, pool_id, credential_id,
            binding_id, operation, actor_type, actor_id, authority_key,
            fencing_token, state, dispatched_at
        )
        SELECT ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
        FROM execution_authority_leases
        WHERE authority_key = ?
          AND fencing_token = ?
          AND state = ?
          AND expires_at > ?
        """,
        (
            attempt_id,
            spec.request_id,
            str(spec.project_id),
            str(spec.pool_id),
            str(spec.credential_id) if spec.credential_id is not None else None,
            str(spec.binding_id) if spec.binding_id is not None else None,
            spec.operation.value,
            spec.actor_type.value,
            str(spec.actor_id),
            spec.ledger_key,
            spec.fencing_token,
            DispatchState.DISPATCHED.value,
            stamp,
            spec.authority_key,
            spec.fencing_token,
            AuthorityState.ACTIVE.value,
            stamp,
        ),
    )
    return bool(cursor.rowcount)


def _build_attempt_core(
    req: PreDispatchRequest,
    *,
    admission: LimitAdmission | None,
    created: datetime,
) -> LimitAdmission | None:
    if req.strict_spec is not None:
        _validate_strict_spec(req.strict_spec)
        if admission is None:
            return _strict_admission(
                attempt_id=req.attempt_id,
                provider=req.provider,
                operation=req.operation,
                auth_mode=req.auth_mode,
                spec=req.strict_spec,
                created_at=created,
            )
        return admission.model_copy(
            update={
                "created_at": created,
                "expires_at": created + (admission.expires_at - admission.created_at),
            }
        )
    if admission is None:
        return None
    return admission.model_copy(
        update={
            "created_at": created,
            "expires_at": created + (admission.expires_at - admission.created_at),
        }
    )


def _evaluate_and_reserve_capacity(
    conn: sqlite3.Connection,
    req: PreDispatchRequest,
    *,
    created: datetime,
) -> tuple[LimitAdmission | None, LimitAdmission | None, LimitDeniedError | None]:
    """Run native precheck, strict checks, and write admission + rate rows."""

    native_admission: LimitAdmission | None = None
    scoped_pool: NativePool | None = None
    grant_rows: list[sqlite3.Row] = []
    if req.native_spec is not None:
        inputs, grant_rows = _collect_native_inputs_sync(conn, req.native_spec, now=created)
        scoped_pool = inputs.scoped_pool
        decision = req.native_spec.evaluate(inputs)
        if decision.unpriced_error is not None:
            raise decision.unpriced_error
        if decision.denial is not None:
            if decision.audit_event is not None:
                insert_limit_audit_event_sync(conn, decision.audit_event)
            return None, None, decision.denial
        native_admission = decision.admission

    core = _build_attempt_core(req, admission=native_admission, created=created)
    if req.strict_spec is not None:
        _check_strict_capacity_sync(conn, req.strict_spec, operation=req.operation, created=created)
    if native_admission is not None and core is not None:
        _check_native_funds_sync(conn, core, scoped_pool=scoped_pool)
        if core.provider == SCRAPECREATORS_PROVIDER and core.pool_id is not None:
            core = core.model_copy(
                update={"sync_generation": pool_sync_generation_sync(conn, core.pool_id)}
            )
    if core is not None:
        _insert_attempt_and_rates_sync(
            conn,
            attempt_id=req.attempt_id,
            provider=req.provider,
            operation=req.operation,
            auth_mode=core.auth_mode,
            admission=native_admission,
            spec=req.strict_spec,
            core=core,
            created=created,
            grant_rows=grant_rows,
        )
    return native_admission, core, None


def pre_dispatch_sync(conn: sqlite3.Connection, req: PreDispatchRequest) -> PreDispatchOutcome:
    """Execute live check, native/strict reservation, budget, and dispatch in one transaction."""

    now = req.clock()
    refreshed_cap, config_drifted = _verify_live_leg_sync(conn, req.leg_check, now=now)
    if config_drifted:
        return PreDispatchOutcome(config_drift=True)
    if req.leg_check.deadline_passed():
        raise PreDispatchRejection(
            "queue_expired", "the execution request deadline expired before dispatch"
        )
    if req.policy_check is not None:
        req.policy_check(conn)

    created = _strict_reservation_time(None, now)
    native_admission, core, denial = _evaluate_and_reserve_capacity(conn, req, created=created)
    if denial is not None:
        return PreDispatchOutcome(refreshed_project_cap=refreshed_cap, denial=denial)

    budget_window: str | None = None
    if req.budget_spec is not None and (
        req.budget_spec.cost_micros is None or req.budget_spec.cost_micros > 0
    ):
        allowed, budget_window = _reserve_pool_budget_sync(
            conn,
            req.budget_spec,
            now=created,
            provider=req.provider,
            operation=req.operation,
        )
        if not allowed:
            p = _bp.pool_window_params(req.budget_spec.key_pool_id, created)
            r = conn.execute(POOL_BUDGET_SNAPSHOT_SQL, p).fetchone()
            d = _bp.pool_budget_detail(r, created) or None
            raise local_funds_denial(
                req.provider, operation=req.operation, reasons=["budget_exhausted"], detail=d
            )

    dispatch_now = req.dispatch_clock() if req.dispatch_clock is not None else now
    if (
        req.dispatch_spec is not None
        and core is not None
        and not _record_dispatch_fenced_sync(
            conn, req.dispatch_spec, attempt_id=req.attempt_id, now=dispatch_now
        )
    ):
        raise PreDispatchRejection("fenced", "the execution authority lease was fenced")

    if req.leg_check.deadline_passed():
        raise PreDispatchRejection(
            "queue_expired", "the execution request deadline expired before the provider call"
        )

    if req.provider == SCRAPECREATORS_PROVIDER and core is not None:
        grant_row = conn.execute(
            "SELECT grant_window_start FROM provider_limit_admissions WHERE attempt_id = ?",
            (req.attempt_id,),
        ).fetchone()
        record_settlement_reserved_sync(
            conn,
            SettlementReserveInput(
                attempt_id=req.attempt_id,
                provider=req.provider,
                operation=req.operation,
                auth_mode=core.auth_mode,
                route_id=req.route_id,
                project_id=core.project_id,
                credential_id=core.credential_id,
                binding_id=core.binding_id,
                upstream_pool_id=core.upstream_pool_id,
                native_pool_id=core.pool_id,
                grant_window_start=grant_row["grant_window_start"] if grant_row else None,
                key_pool_id=(
                    req.budget_spec.key_pool_id
                    if req.budget_spec is not None and budget_window is not None
                    else None
                ),
                budget_window_start=budget_window,
                reserved_native=core.reserved_native,
                reserved_crd=core.reserved_crd,
                reserved_micros=(
                    req.budget_spec.cost_micros
                    if req.budget_spec is not None
                    and req.budget_spec.cost_micros is not None
                    and budget_window is not None
                    else 0
                ),
                sync_generation=core.sync_generation or 0,
                created_at=created,
            ),
        )

    return PreDispatchOutcome(
        refreshed_project_cap=refreshed_cap,
        created_at=created,
        admission=core if native_admission is not None else None,
        budget_window=budget_window,
    )


# ----------------------------------------------------- post-dispatch settlement


def _finalize_debit_sync(
    conn: sqlite3.Connection, debit: LimitDebit, *, now: datetime
) -> tuple[bool, bool]:
    row = conn.execute(
        """
        SELECT state, pool_id, reserved_crd_text, grant_window_start, rate_reservations_json
        FROM provider_limit_admissions
        WHERE attempt_id = ?
        """,
        (debit.attempt_id,),
    ).fetchone()
    if row is None or row["state"] != "reserved":
        return False, False
    raw_json = row["rate_reservations_json"]
    payload = _strict_spec_payload_of(raw_json)
    if payload is not None and debit.reason == "local_uncertain":
        payload["outcome"] = "uncertain"
        raw_json = _strict_payload_json(payload)
    pool_id = row["pool_id"]
    old_native: Decimal | None = None
    pool_row: sqlite3.Row | None = None
    if pool_id is not None:
        pool_row = conn.execute(
            """
            SELECT remaining_text, version, actual_spend_usd_text, source, confidence, tier_json
            FROM provider_native_pools
            WHERE pool_id = ?
            """,
            (pool_id,),
        ).fetchone()
        if pool_row is not None:
            old_native = _decimal(pool_row["remaining_text"])
    pool_sync_gen = (
        pool_sync_generation_sync(conn, pool_id) if debit.provider == SCRAPECREATORS_PROVIDER else 0
    )
    new_native, overspend, used_inline, stale_inline = reconcile_pool_debit(
        provider=debit.provider,
        old_native=old_native,
        debit=debit,
        pool_sync_generation=pool_sync_gen,
        old_source=str(pool_row["source"]) if pool_row is not None else None,
    )
    if pool_id is not None and pool_row is not None:
        actual_spend = pool_row["actual_spend_usd_text"]
        if debit.actual_usd is not None:
            current = _decimal(actual_spend) or Decimal("0")
            actual_spend = _text(current + debit.actual_usd)
        source_val = str(pool_row["source"])
        confidence_val = str(pool_row["confidence"])
        upgraded = used_inline and source_val in ("declared", "credential_scope")
        if upgraded:
            source_val = VENDOR_INLINE_SOURCE
            confidence_val = Confidence.OBSERVED.value
        t_src, t_conf = (source_val, Confidence(confidence_val)) if upgraded else (None, None)
        new_tier_json = sync_single_tier_json(
            pool_row["tier_json"], pool_id, new_native, source=t_src, confidence=t_conf
        )
        conn.execute(
            """
            UPDATE provider_native_pools
            SET remaining_text = ?, version = ?, observed_at = ?, actual_spend_usd_text = ?,
                source = ?, confidence = ?, tier_json = ?
            WHERE pool_id = ?
            """,
            (
                _text(new_native),
                int(pool_row["version"]) + 1,
                _timestamp(now),
                actual_spend,
                source_val,
                confidence_val,
                new_tier_json,
                pool_id,
            ),
        )
    _adjust_grant_sync(
        conn,
        debit.provider,
        debit.auth_mode,
        debit.operation,
        window_start_text=row["grant_window_start"],
        reserved_delta=-(_decimal(row["reserved_crd_text"]) or Decimal("0")),
        consumed_delta=debit.crd_debit,
    )
    conn.execute(
        """
        UPDATE provider_limit_admissions
        SET state = 'finalized', rate_reservations_json = ?
        WHERE attempt_id = ?
        """,
        (raw_json, debit.attempt_id),
    )
    detail: dict[str, Any] = {
        "outcome": debit.outcome,
        "charged_document": debit.charged_document,
        "clamped": overspend is not None,
        "overspend": _text(overspend),
    }
    if debit.provider == SCRAPECREATORS_PROVIDER:
        detail["used_inline_remaining"] = used_inline
        detail["stale_inline_discarded"] = stale_inline
    insert_limit_audit_event_sync(
        conn,
        LimitAuditEvent.model_construct(
            event_id=uuid.uuid4().hex,
            provider=debit.provider,
            auth_mode=debit.auth_mode,
            operation=debit.operation,
            pool_id=debit.pool_id or pool_id,
            observed_at=now,
            source=debit.audit_source,
            reason=debit.reason,
            old_native=old_native,
            new_native=new_native,
            old_crd=None,
            new_crd=None,
            crd_debit=debit.crd_debit,
            native_debit=debit.native_units,
            actual_usd=debit.actual_usd,
            confidence=Confidence.OBSERVED,
            local_attempt_id=debit.attempt_id,
            detail=detail,
        ),
    )
    return True, stale_inline


def _settle_strict_sync(
    conn: sqlite3.Connection,
    attempt_id: str,
    *,
    outcome: Literal["completed", "failed", "uncertain"],
) -> bool:
    row = conn.execute(
        "SELECT state, rate_reservations_json FROM provider_limit_admissions WHERE attempt_id = ?",
        (attempt_id,),
    ).fetchone()
    if row is None:
        return False
    payload = _strict_spec_payload_of(row["rate_reservations_json"])
    if row["state"] != "reserved" and not (
        row["state"] == "finalized"
        and payload is not None
        and payload.get("outcome") == "uncertain"
        and outcome != "uncertain"
    ):
        return False
    raw_json = row["rate_reservations_json"]
    if payload is not None:
        payload["outcome"] = outcome
        raw_json = _strict_payload_json(payload)
    conn.execute(
        """
        UPDATE provider_limit_admissions
        SET state = 'finalized', rate_reservations_json = ?
        WHERE attempt_id = ?
        """,
        (raw_json, attempt_id),
    )
    return True


def _insert_usage_savepoint_sync(conn: sqlite3.Connection, spec: UsageWriteSpec) -> bool:
    conn.execute("SAVEPOINT sp_usage")
    try:
        event = spec.event
        binding = spec.binding
        cost = spec.cost
        conn.execute(
            """
            INSERT INTO usage_events (
                provider, operation, units, observed_at, request_id, metadata,
                latency_ms, status, unit_kind, project_id, actor_type, actor_id,
                trace_id, credential_id, binding_id, pool_id, cost_usd, cost_source
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                event.provider,
                event.operation.value,
                str(event.units),
                _timestamp(event.observed_at),
                event.request_id,
                sanitized_metadata_json(event.metadata),
                event.latency_ms,
                event.status.value,
                event.unit_kind.value if event.unit_kind is not None else None,
                str(spec.attribution.project_id),
                spec.attribution.actor_type.value,
                str(spec.attribution.actor_id),
                spec.trace_id,
                str(binding.credential_id) if binding is not None else None,
                str(binding.binding_id) if binding is not None else None,
                str(binding.pool_id)
                if binding is not None and binding.pool_id is not None
                else None,
                str(cost.usd) if cost is not None else None,
                cost.source.value if cost is not None else None,
            ),
        )
        conn.execute("RELEASE SAVEPOINT sp_usage")
        return True
    except Exception:
        conn.execute("ROLLBACK TO SAVEPOINT sp_usage")
        conn.execute("RELEASE SAVEPOINT sp_usage")
        return False


def _insert_health_savepoint_sync(
    conn: sqlite3.Connection,
    health: ProviderHealth,
    credential_id: UUID | None,
) -> bool:
    conn.execute("SAVEPOINT sp_health")
    try:
        conn.execute(
            """
            INSERT INTO provider_health (provider, status, checked_at, message, credential_id)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                health.provider,
                health.status.value,
                _timestamp(health.checked_at),
                health.message,
                str(credential_id) if credential_id is not None else None,
            ),
        )
        conn.execute("RELEASE SAVEPOINT sp_health")
        return True
    except Exception:
        conn.execute("ROLLBACK TO SAVEPOINT sp_health")
        conn.execute("RELEASE SAVEPOINT sp_health")
        return False


def _insert_quota_savepoint_sync(conn: sqlite3.Connection, spec: QuotaWriteSpec) -> bool:
    conn.execute("SAVEPOINT sp_quota")
    try:
        snap = spec.snapshot
        conn.execute(
            """
            INSERT INTO quota_snapshots (
                provider, source, remaining, limit_units, reset_at, observed_at,
                unit_kind, display_unit, metadata, credential_id, pool_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                snap.provider,
                snap.source.value,
                str(snap.remaining) if snap.remaining is not None else None,
                str(snap.limit) if snap.limit is not None else None,
                _timestamp(snap.reset_at) if snap.reset_at is not None else None,
                _timestamp(snap.observed_at),
                snap.unit_kind.value if snap.unit_kind is not None else None,
                snap.display_unit,
                sanitized_metadata_json(snap.metadata),
                str(spec.credential_id) if spec.credential_id is not None else None,
                str(spec.pool_id) if spec.pool_id is not None else None,
            ),
        )
        conn.execute("RELEASE SAVEPOINT sp_quota")
        return True
    except Exception:
        conn.execute("ROLLBACK TO SAVEPOINT sp_quota")
        conn.execute("RELEASE SAVEPOINT sp_quota")
        return False


def settle_success_sync(conn: sqlite3.Connection, req: SettleSuccessRequest) -> None:
    """Finalize capacity, budget, dispatch resolution, and telemetry in one commit."""

    stale_inline = False
    capacity_applied = True
    if req.debit is not None:
        capacity_applied, stale_inline = _finalize_debit_sync(conn, req.debit, now=req.now)
    elif req.strict_attempt_id is not None:
        capacity_applied = _settle_strict_sync(conn, req.strict_attempt_id, outcome="completed")

    if capacity_applied and req.debit is not None and req.debit.provider == SCRAPECREATORS_PROVIDER:
        record_settlement_finalized_sync(
            conn,
            attempt_id=req.debit.attempt_id,
            actual_native=req.debit.native_units,
            actual_crd=req.debit.crd_debit,
            actual_micros=(req.budget_settle.actual_micros if req.budget_settle is not None else 0),
            evidence_source="vendor_receipt",
            reason=req.debit.reason,
            now=req.now,
            check_overcharge=True,
        )

    if (
        capacity_applied
        and req.budget_settle is not None
        and req.budget_settle.actual_micros != req.budget_settle.reserved_micros
    ):
        bs = req.budget_settle
        conn.execute(
            """
            UPDATE pool_budget_usage
            SET spent_micros = MAX(0, spent_micros + ?), updated_at = ?
            WHERE pool_id = ? AND window_start = ? AND spent_micros >= ?
            """,
            (
                bs.actual_micros - bs.reserved_micros,
                req.now.astimezone(UTC).isoformat(),
                str(bs.key_pool_id),
                bs.window_start,
                bs.reserved_micros,
            ),
        )

    if req.dispatch_project_id is not None and req.dispatch_attempt_id is not None:
        conn.execute(
            """
            UPDATE execution_dispatches
            SET state = 'completed', resolved_at = ?
            WHERE attempt_id = ? AND project_id = ? AND state IN ('dispatched', 'uncertain')
            """,
            (
                stored_timestamp(req.now),
                req.dispatch_attempt_id,
                str(req.dispatch_project_id),
            ),
        )

    if req.usage is not None:
        _insert_usage_savepoint_sync(conn, req.usage)
    if req.health is not None:
        _insert_health_savepoint_sync(conn, req.health, req.health_credential_id)
    if req.quota is not None and not stale_inline:
        _insert_quota_savepoint_sync(conn, req.quota)


__all__ = [
    "BudgetReserveSpec",
    "BudgetSettleSpec",
    "DispatchRecordSpec",
    "LegCheckSpec",
    "NativeCapacitySpec",
    "NativePrecheckInputs",
    "NativePrecheckResult",
    "PreDispatchOutcome",
    "PreDispatchRejection",
    "PreDispatchRequest",
    "QuotaWriteSpec",
    "SettleSuccessRequest",
    "UsageWriteSpec",
    "pre_dispatch_sync",
    "settle_success_sync",
]
