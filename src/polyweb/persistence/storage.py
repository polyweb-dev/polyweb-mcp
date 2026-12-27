"""Async SQLite persistence for provider-neutral operational data."""

import asyncio
import contextlib
import json
import math
import sqlite3
import unicodedata
from collections.abc import AsyncGenerator, Callable, Iterable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar, NoReturn, Self, cast, overload
from uuid import UUID

from sqlalchemy import (
    CHAR,
    URL,
    CheckConstraint,
    ColumnElement,
    ForeignKeyConstraint,
    Index,
    Integer,
    Text,
    and_,
    event,
    func,
    insert,
    or_,
    select,
    text,
    union_all,
)
from sqlalchemy import cast as sa_cast
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import Row
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from polyweb.configuration.version import db_auto_upgrade_enabled
from polyweb.models.cache import CacheHitTier, CacheMode, CacheOrigin, CacheVolatilityTier
from polyweb.models.contracts import (
    AGGREGATED_PROVIDER,
    CostSource,
    HealthStatus,
    ProviderHealth,
    QuotaSnapshot,
    QuotaSource,
    UnitKind,
    UsageCost,
    UsageEvent,
    UsageOperation,
    UsageStatus,
)
from polyweb.models.observability import (
    ActorType,
    ExecutionAttribution,
    TraceAttribute,
    TraceDetail,
    TraceEventDetail,
    TraceOperation,
    TraceOutcome,
    TraceRequestedRouting,
    TraceSpanDetail,
    TraceSpanKind,
    TraceSpanName,
    TraceSummary,
    display_stage,
    parse_trace_output,
    sanitize_cache_code,
    trace_error,
)
from polyweb.models.projects import PROJECT_API_KEY_PREFIX
from polyweb.persistence.database_migrations import (
    absolute_database_path,
    upgrade_database,
)
from polyweb.persistence.timestamps import stored_timestamp

if TYPE_CHECKING:
    from polyweb.persistence.limit_repository import LimitRepository
    from polyweb.persistence.sqlite_fast import SQLiteFastExecutor

_DECIMAL_METADATA_TAG = "__polyweb_decimal__"

_FORBIDDEN_METADATA_KEYS = frozenset(
    {
        "accesstoken",
        "apikey",
        "accesskey",
        "auth",
        "authcredential",
        "authcredentials",
        "authheader",
        "authkey",
        "authentication",
        "authorization",
        "authtoken",
        "authvalue",
        "bearer",
        "bearertoken",
        "body",
        "content",
        "cookie",
        "credentials",
        "credential",
        "document",
        "key",
        "password",
        "passwd",
        "privatekey",
        "clientsecret",
        "xapikey",
        "idtoken",
        "query",
        "refreshtoken",
        "request",
        "secret",
        "secretkey",
        "session",
        "sessionid",
        "sessiontoken",
        "token",
        "url",
    }
)


def _timestamp(value: datetime) -> str:
    """Return a UTC timestamp that SQLite can sort lexicographically."""

    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("timestamps must be timezone-aware")
    return value.astimezone(UTC).isoformat()


def _optional_id(value: UUID | None) -> str | None:
    return None if value is None else str(value)


#: Substrings that make a key secret-like in strict (audit) mode.
_STRICT_FORBIDDEN_KEY_PARTS = (
    "token",
    "secret",
    "password",
    "passwd",
    "apikey",
    "privatekey",
    "credential",
    "authorization",
    "cookie",
    "digest",
    "verifier",
    "bearer",
    "session",
)
#: Exact strict-mode keys that contain a forbidden part but name no secret.
_STRICT_ALLOWED_KEYS = frozenset(
    {"tokengeneration", "credentialgeneration", "credentialid", "credentialscope"}
)
#: Strict-mode key endings that name identifiers, counts, or states, not secrets.
#: They exempt a key from the substring rule only, never from the exact denylist.
_STRICT_ALLOWED_KEY_SUFFIXES = ("id", "ids", "count", "label", "generation", "scope", "status")
#: Value prefixes (case-insensitive) of credentials that strict mode rejects.
_STRICT_FORBIDDEN_VALUE_PREFIXES = (PROJECT_API_KEY_PREFIX.lower(), "bearer ")
_SENSITIVE_KEY_ERROR = "metadata must not contain sensitive or request-content fields"


def _folded_key(key: str) -> str:
    """Return the lowercase ASCII alphanumerics of a key after NFKD folding."""

    ascii_key = unicodedata.normalize("NFKD", key).encode("ascii", "ignore").decode("ascii")
    return "".join(character for character in ascii_key.lower() if character.isalnum())


def _is_forbidden_key(key: str, *, strict: bool) -> bool:
    canonical = "".join(character for character in key.lower() if character.isalnum())
    if canonical in _FORBIDDEN_METADATA_KEYS:
        return True
    if not strict:
        return False
    folded = _folded_key(key)
    if folded in _FORBIDDEN_METADATA_KEYS:
        return True
    if folded in _STRICT_ALLOWED_KEYS or folded.endswith(_STRICT_ALLOWED_KEY_SUFFIXES):
        return False
    return any(part in folded for part in _STRICT_FORBIDDEN_KEY_PARTS)


def _normalized_number(value: Decimal | float) -> object:
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ValueError("metadata decimals must be finite")
        return {_DECIMAL_METADATA_TAG: str(value)}
    if math.isfinite(value):
        return value
    raise ValueError("metadata floats must be finite")


def _normalized_string(value: str, *, strict: bool) -> str:
    if strict and value.lstrip().lower().startswith(_STRICT_FORBIDDEN_VALUE_PREFIXES):
        raise ValueError("metadata must not contain credential values")
    return value


def _normalized_metadata(value: object, *, strict: bool) -> object:
    if isinstance(value, str):
        return _normalized_string(value, strict=strict)
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, (Decimal, float)):
        return _normalized_number(value)
    if isinstance(value, list):
        return [_normalized_metadata(item, strict=strict) for item in value]
    if isinstance(value, dict):
        normalized: dict[str, object] = {}
        for child_key, item in value.items():
            if not isinstance(child_key, str):
                raise ValueError("metadata keys must be strings")
            if _is_forbidden_key(child_key, strict=strict):
                raise ValueError(_SENSITIVE_KEY_ERROR)
            normalized[child_key] = _normalized_metadata(item, strict=strict)
        return normalized
    raise ValueError("metadata values must be JSON telemetry, not custom objects")


def sanitized_metadata_json(metadata: dict[str, object], *, strict: bool = False) -> str:
    """Serialize bounded telemetry while rejecting request content and secrets.

    Shared by usage and quota telemetry and by audit event details: a key that
    canonicalizes to a forbidden name raises ``ValueError`` before anything is
    written. ``strict`` (always used for audit details) additionally rejects
    any key whose NFKD-folded ASCII form contains a secret-like part, unless
    the key is one of a few exact identifier keys or ends with an identifier,
    count, label, generation, scope, or status suffix, and any string value
    that starts with a project API key prefix or a ``Bearer`` credential.
    """

    normalized = _normalized_metadata(metadata, strict=strict)
    return json.dumps(normalized, separators=(",", ":"), allow_nan=False)


class Base(DeclarativeBase):
    """Declarative base for the SQLite persistence schema."""


#: Execution principal classes a telemetry row may record.
TELEMETRY_ACTOR_CHECK = "actor_type IN ('human', 'project_api_key')"


class UsageEventRow(Base):
    """Row model for provider usage events.

    ``credential_id``, ``binding_id``, and ``pool_id`` attribute the usage to
    the credential, binding, and upstream pool that served it; they become
    ``NULL`` when that row is removed so the usage history survives.
    """

    __tablename__ = "usage_events"
    __table_args__ = (
        ForeignKeyConstraint(["project_id"], ["projects.id"], name="usage_events_project_id_fkey"),
        ForeignKeyConstraint(
            ["credential_id"],
            ["provider_credentials.id"],
            name="usage_events_credential_id_fkey",
            ondelete="SET NULL",
        ),
        ForeignKeyConstraint(
            ["binding_id"],
            ["project_provider_bindings.id"],
            name="usage_events_binding_id_fkey",
            ondelete="SET NULL",
        ),
        ForeignKeyConstraint(
            ["pool_id"],
            ["upstream_quota_pools.id"],
            name="usage_events_pool_id_fkey",
            ondelete="SET NULL",
        ),
        CheckConstraint(TELEMETRY_ACTOR_CHECK, name="usage_events_actor_type_allowed"),
        Index("usage_events_provider_observed_at", "provider", "observed_at"),
        Index("usage_events_project_observed_at", "project_id", "observed_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, nullable=True)
    provider: Mapped[str] = mapped_column(Text)
    operation: Mapped[str] = mapped_column(Text)
    units: Mapped[str] = mapped_column(Text)
    observed_at: Mapped[str] = mapped_column(Text)
    request_id: Mapped[str | None] = mapped_column(Text)
    metadata_json: Mapped[str] = mapped_column("metadata", Text)
    latency_ms: Mapped[int | None] = mapped_column(Integer)
    status: Mapped[str | None] = mapped_column(Text)
    unit_kind: Mapped[str | None] = mapped_column(Text)
    # Non-null execution ownership: the verified project and acting principal.
    project_id: Mapped[str] = mapped_column(CHAR(36))
    actor_type: Mapped[str] = mapped_column(Text)
    actor_id: Mapped[str] = mapped_column(CHAR(36))
    trace_id: Mapped[str | None] = mapped_column(Text)
    credential_id: Mapped[str | None] = mapped_column(CHAR(36))
    binding_id: Mapped[str | None] = mapped_column(CHAR(36))
    pool_id: Mapped[str | None] = mapped_column(CHAR(36))
    # Exact USD cost text and its ``CostSource``; both NULL when unpriced.
    cost_usd: Mapped[str | None] = mapped_column(Text)
    cost_source: Mapped[str | None] = mapped_column(Text)


class RuntimeSettingRow(Base):
    """Row model for persisted runtime settings (providers, secrets, routing)."""

    __tablename__ = "runtime_settings"

    key: Mapped[str] = mapped_column(Text, primary_key=True, nullable=True)
    value_json: Mapped[str] = mapped_column(Text)


class QuotaSnapshotRow(Base):
    """Row model for quota observations of a provider, upstream pool, or credential."""

    __tablename__ = "quota_snapshots"
    __table_args__ = (
        ForeignKeyConstraint(
            ["pool_id"],
            ["upstream_quota_pools.id"],
            name="quota_snapshots_pool_id_fkey",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["credential_id"],
            ["provider_credentials.id"],
            name="quota_snapshots_credential_id_fkey",
            ondelete="CASCADE",
        ),
        Index("quota_snapshots_provider_source_observed_at", "provider", "source", "observed_at"),
        Index("quota_snapshots_pool_observed_at", "pool_id", "observed_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, nullable=True)
    provider: Mapped[str] = mapped_column(Text)
    source: Mapped[str] = mapped_column(Text)
    remaining: Mapped[str | None] = mapped_column(Text)
    limit_units: Mapped[str | None] = mapped_column(Text)
    reset_at: Mapped[str | None] = mapped_column(Text)
    observed_at: Mapped[str] = mapped_column(Text)
    unit_kind: Mapped[str | None] = mapped_column(Text)
    display_unit: Mapped[str | None] = mapped_column(Text)
    metadata_json: Mapped[str | None] = mapped_column("metadata", Text)
    pool_id: Mapped[str | None] = mapped_column(CHAR(36))
    credential_id: Mapped[str | None] = mapped_column(CHAR(36))


def _quota_scope(
    provider: str, *, credential_id: UUID | None, pool_id: UUID | None
) -> tuple[ColumnElement[bool], ...]:
    """Select one balance owner's quota rows: a pool, an unpooled key, or the provider.

    Provider-wide reads select only unattributed, unpooled rows, so an
    unattributed funds zero never disables unrelated credentials.
    """

    if pool_id is not None:
        return (QuotaSnapshotRow.provider == provider, QuotaSnapshotRow.pool_id == str(pool_id))
    if credential_id is not None:
        return (
            QuotaSnapshotRow.provider == provider,
            QuotaSnapshotRow.credential_id == str(credential_id),
            QuotaSnapshotRow.pool_id.is_(None),
        )
    return (
        QuotaSnapshotRow.provider == provider,
        QuotaSnapshotRow.credential_id.is_(None),
        QuotaSnapshotRow.pool_id.is_(None),
    )


def _stored_instant(text_value: str | None) -> datetime | None:
    if not text_value:
        return None
    try:
        return datetime.fromisoformat(text_value)
    except ValueError:
        return None


@dataclass(frozen=True)
class QuotaWriteGuard:
    """Preconditions a quota write checks inside its own transaction (TASK-000070).

    ``marker`` is the scope's :meth:`SQLiteRepository.quota_marker` read before
    the writer read the state it records. A newer row of the scope means
    another writer (a manual record) landed since, so the stale write is
    skipped. ``still_current`` tells whether the writer, a cached adapter, is
    still the one the cache serves.
    """

    marker: int | None
    still_current: Callable[[], bool] | None = None

    async def holds(self, session: AsyncSession, scope: Sequence[ColumnElement[bool]]) -> bool:
        if self.still_current is not None and not self.still_current():
            return False
        latest = await session.scalar(select(func.max(QuotaSnapshotRow.id)).where(*scope))
        return latest == self.marker


class ProviderHealthRow(Base):
    """Row model for provider health observations.

    A ``NULL`` ``credential_id`` is a provider-wide fact.
    """

    __tablename__ = "provider_health"
    __table_args__ = (
        ForeignKeyConstraint(
            ["credential_id"],
            ["provider_credentials.id"],
            name="provider_health_credential_id_fkey",
            ondelete="CASCADE",
        ),
        Index("provider_health_provider_checked_at", "provider", "checked_at"),
        Index("provider_health_credential_checked_at", "credential_id", "checked_at"),
        Index(
            "provider_health_provider_cred_checked",
            "provider",
            "credential_id",
            "checked_at",
            "id",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True, nullable=True)
    provider: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text)
    checked_at: Mapped[str] = mapped_column(Text)
    message: Mapped[str | None] = mapped_column(Text)
    credential_id: Mapped[str | None] = mapped_column(CHAR(36))


class TraceSpanRow(Base):
    """Row model for persisted OpenTelemetry spans (one row per span).

    Root rows (``parent_span_id IS NULL``) double as the Activity summary, so
    the list query reads only the summary columns (plus low-cardinality
    ``attributes_json``, which excludes content attributes on root spans) and
    never touches ``input_text``/``output_json``/``events_json``/``resource_json``.
    Rows are written by :class:`polyweb.persistence.otel_exporter.SQLiteSpanExporter`.
    """

    __tablename__ = "trace_spans"
    __table_args__ = (
        ForeignKeyConstraint(["project_id"], ["projects.id"], name="trace_spans_project_id_fkey"),
        CheckConstraint(TELEMETRY_ACTOR_CHECK, name="trace_spans_actor_type_allowed"),
        Index("trace_spans_trace_started_at", "trace_id", "started_at"),
        Index(
            "trace_spans_project_root_started_at",
            "project_id",
            "parent_span_id",
            "started_at",
        ),
        Index(
            "trace_spans_root_started_at",
            "started_at",
            sqlite_where=text("parent_span_id IS NULL"),
        ),
        Index(
            "trace_spans_user_root_started_at",
            "user_id",
            "started_at",
            "span_id",
            sqlite_where=text("parent_span_id IS NULL"),
        ),
    )

    span_id: Mapped[str] = mapped_column(Text, primary_key=True, nullable=True)
    trace_id: Mapped[str] = mapped_column(Text)
    parent_span_id: Mapped[str | None] = mapped_column(Text)
    # Canonical account UUID of the trace root. Child rows and historical rows
    # keep ``None``; the root row is the only ownership authority.
    user_id: Mapped[str | None] = mapped_column(CHAR(36))
    # Non-null execution ownership stamped by the trusted attribution binder.
    project_id: Mapped[str] = mapped_column(CHAR(36))
    actor_type: Mapped[str] = mapped_column(Text)
    actor_id: Mapped[str] = mapped_column(CHAR(36))
    name: Mapped[str] = mapped_column(Text)
    kind: Mapped[str] = mapped_column(Text)
    started_at: Mapped[str] = mapped_column(Text)
    ended_at: Mapped[str] = mapped_column(Text)
    duration_ms: Mapped[int] = mapped_column(Integer)
    status_code: Mapped[str] = mapped_column(Text)
    status_message: Mapped[str | None] = mapped_column(Text)
    outcome: Mapped[str] = mapped_column(Text)
    error_type: Mapped[str | None] = mapped_column(Text)
    operation: Mapped[str | None] = mapped_column(Text)
    provider: Mapped[str | None] = mapped_column(Text)
    input_text: Mapped[str | None] = mapped_column(Text)
    output_json: Mapped[str | None] = mapped_column(Text)
    result_count: Mapped[int | None] = mapped_column(Integer)
    attributes_json: Mapped[str] = mapped_column(Text)
    events_json: Mapped[str] = mapped_column(Text)
    resource_json: Mapped[str] = mapped_column(Text)


@dataclass(frozen=True)
class UsageTotal:
    """Usage units aggregated for one provider, operation, and unit kind.

    ``cost_usd`` sums the priced events and stays ``None`` when none is priced.
    """

    provider: str
    operation: UsageOperation
    total_units: Decimal
    event_count: int
    unit_kind: UnitKind
    cost_usd: Decimal | None = None
    cost_estimated: bool = False
    unpriced_event_count: int = 0


@dataclass(frozen=True)
class LegacyUsageTotal:
    """Compatibility aggregate for rows written before unit dimensions existed."""

    provider: str
    operation: UsageOperation
    total_units: Decimal
    event_count: int
    cost_usd: Decimal | None = None
    cost_estimated: bool = False
    unpriced_event_count: int = 0


@dataclass(frozen=True, slots=True)
class UsageAnalyticsRow:
    """One included usage event projected for windowed rollups and timeline buckets."""

    provider: str
    operation: UsageOperation
    units: Decimal
    unit_kind: UnitKind | None
    cost_usd: Decimal | None
    cost_estimated: bool
    observed_at: datetime
    unknown_credit: bool = False
    zero_credit: bool = False


@dataclass
class _TotalAccumulator:
    """Mutable running sum for one usage-total group."""

    total_units: Decimal = Decimal("0")
    event_count: int = 0
    cost_usd: Decimal | None = None
    cost_estimated: bool = False
    unpriced_event_count: int = 0

    def add(self, units: Decimal, cost: Decimal | None, estimated: bool) -> None:
        self.total_units += units
        self.event_count += 1
        if cost is None:
            self.unpriced_event_count += 1
            return
        self.cost_usd = cost if self.cost_usd is None else self.cost_usd + cost
        self.cost_estimated = self.cost_estimated or estimated


def _row_cost(raw_cost: object, raw_source: object) -> tuple[Decimal | None, bool]:
    """Return a stored usage cost and whether it is an estimate; bad text is unpriced."""

    if raw_cost is None:
        return None, False
    try:
        cost = Decimal(str(raw_cost))
    except ArithmeticError:
        return None, False
    if not cost.is_finite() or cost < 0:
        return None, False
    return cost, raw_source != CostSource.REPORTED.value


def _display_unit(raw_kind: str | None) -> str | None:
    """Derive a stable label for legacy usage rows without storing UI text."""

    if raw_kind is None:
        return None
    labels = {"REQUEST": "requests", "CREDIT": "credits", "USD": "USD", "FREE": "free"}
    return labels.get(raw_kind)


def _decode_metadata(value: object) -> object:
    """Restore tagged Decimal telemetry without changing ordinary strings."""

    if isinstance(value, list):
        return [_decode_metadata(item) for item in value]
    if isinstance(value, dict):
        if set(value) == {_DECIMAL_METADATA_TAG} and isinstance(value[_DECIMAL_METADATA_TAG], str):
            try:
                parsed = Decimal(value[_DECIMAL_METADATA_TAG])
            except (ArithmeticError, ValueError):
                return value
            return parsed if parsed.is_finite() else value
        return {key: _decode_metadata(item) for key, item in value.items()}
    return value


def decode_metadata_json(raw: str) -> dict[str, object]:
    """Decode text written by :func:`sanitized_metadata_json` back into a mapping."""

    value = _decode_metadata(json.loads(raw))
    return cast(dict[str, object], value) if isinstance(value, dict) else {}


_SUMMARY_COLUMNS = (
    TraceSpanRow.trace_id,
    TraceSpanRow.project_id,
    TraceSpanRow.user_id,
    TraceSpanRow.actor_type,
    TraceSpanRow.actor_id,
    TraceSpanRow.operation,
    TraceSpanRow.started_at,
    TraceSpanRow.duration_ms,
    TraceSpanRow.provider,
    TraceSpanRow.outcome,
    TraceSpanRow.result_count,
    TraceSpanRow.status_message,
    TraceSpanRow.error_type,
    TraceSpanRow.attributes_json,
)


@dataclass(frozen=True)
class TraceProfile:
    """Saved human identity for one trace actor (never for API keys)."""

    username: str | None
    first_name: str | None
    last_name: str | None


MIN_TRACE_LIMIT = 1
MAX_TRACE_LIMIT = 100
#: One extra row past the public page size lets the reader tell whether another
#: page exists without a second query. It is never returned to a caller.
TRACE_LOOKAHEAD = 1

#: Exclusive Activity paging cursor: ``(started_at, trace_id)`` of the last row seen.
TraceCursor = tuple[datetime, str]


def _trace_operation(raw: str | None) -> TraceOperation | None:
    """Parse a stored operation, tolerating rows written by another reader."""

    try:
        return TraceOperation(raw) if raw else None
    except ValueError:
        return None


def _trace_outcome(raw: str) -> TraceOutcome:
    """Parse a stored outcome; an unknown value is surfaced as a failure."""

    try:
        return TraceOutcome(raw)
    except ValueError:
        return TraceOutcome.ERROR


def _trace_actor_type(raw: str | None) -> ActorType | None:
    """Parse a stored actor type, tolerating rows written by another reader."""

    try:
        return ActorType(raw) if raw else None
    except ValueError:
        return None


@dataclass(frozen=True, slots=True)
class _ProjectedTraceCacheFields:
    """Validated scalar cache fields projected onto a trace summary or detail."""

    cache_hit_tier: str | None = None
    cache_origin: str | None = None
    cached_at: datetime | None = None
    cache_age_seconds: int | None = None
    cache_category: str | None = None
    cache_savings_usd: str | None = None
    cache_bypass_reason: str | None = None
    cache_mode: str | None = None
    cache_ttl_remaining_seconds: int | None = None
    cache_source_provider: str | None = None
    cache_similarity: float | None = None


_SQLITE_MAX_INT64 = (1 << 63) - 1


def _reject_json_constant(token: str) -> NoReturn:
    raise ValueError(f"unsupported JSON constant: {token}")


def _optional_enum_str(raw: object, enum_cls: type[StrEnum]) -> str | None:
    if not isinstance(raw, str):
        return None
    try:
        return enum_cls(raw.strip()).value
    except ValueError:
        return None


def _optional_nonneg_int(raw: object) -> int | None:
    if isinstance(raw, int) and not isinstance(raw, bool) and 0 <= raw <= _SQLITE_MAX_INT64:
        return raw
    return None


def _optional_unit_float(raw: object) -> float | None:
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        value = float(raw)
        if math.isfinite(value) and 0.0 <= value <= 1.0:
            return value
    return None


def _optional_nonneg_decimal_str(raw: object) -> str | None:
    if not isinstance(raw, str):
        return None
    try:
        parsed = Decimal(raw.strip())
    except ArithmeticError:
        return None
    if not parsed.is_finite() or parsed.is_signed() or not math.isfinite(float(parsed)):
        return None
    return str(parsed)


def _parse_iso_optional(raw: object) -> datetime | None:
    if not isinstance(raw, str) or not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw)
        if parsed.tzinfo is None:
            return None
        return parsed.astimezone(UTC)
    except (ValueError, OverflowError):
        return None


def _trace_cache_fields(attributes_json: object) -> _ProjectedTraceCacheFields:
    """Extract validated cache summary scalars from a root span's attributes JSON."""

    if not isinstance(attributes_json, str) or not attributes_json:
        return _ProjectedTraceCacheFields()
    try:
        attrs = json.loads(attributes_json, parse_constant=_reject_json_constant)
    except ValueError:
        return _ProjectedTraceCacheFields()
    if not isinstance(attrs, dict):
        return _ProjectedTraceCacheFields()
    return _ProjectedTraceCacheFields(
        cache_hit_tier=_optional_enum_str(attrs.get(TraceAttribute.CACHE_HIT_TIER), CacheHitTier),
        cache_origin=_optional_enum_str(attrs.get(TraceAttribute.CACHE_ORIGIN), CacheOrigin),
        cached_at=_parse_iso_optional(attrs.get(TraceAttribute.CACHE_CACHED_AT)),
        cache_age_seconds=_optional_nonneg_int(attrs.get(TraceAttribute.CACHE_AGE_SECONDS)),
        cache_category=_optional_enum_str(
            attrs.get(TraceAttribute.CACHE_CATEGORY), CacheVolatilityTier
        ),
        cache_savings_usd=_optional_nonneg_decimal_str(attrs.get(TraceAttribute.CACHE_SAVINGS_USD)),
        cache_bypass_reason=sanitize_cache_code(attrs.get(TraceAttribute.CACHE_BYPASS_REASON)),
        cache_mode=_optional_enum_str(attrs.get(TraceAttribute.CACHE_MODE), CacheMode),
        cache_ttl_remaining_seconds=_optional_nonneg_int(
            attrs.get(TraceAttribute.CACHE_TTL_REMAINING_SECONDS)
        ),
        cache_source_provider=sanitize_cache_code(attrs.get(TraceAttribute.CACHE_SOURCE_PROVIDER)),
        cache_similarity=_optional_unit_float(attrs.get(TraceAttribute.CACHE_SIMILARITY)),
    )


def _json_dict(raw: object) -> dict[str, Any]:
    with contextlib.suppress(ValueError):
        d = json.loads(raw, parse_constant=_reject_json_constant) if isinstance(raw, str) else raw
        return d if isinstance(d, dict) else {}
    return {}


def _trace_extra(raw: object) -> dict[str, Any]:
    a, ta = _json_dict(raw), TraceAttribute
    b, m, ps = a.get(ta.BILLED), a.get(ta.ROUTING_MODE), a.get(ta.ROUTING_PROVIDERS)
    provs = [p for p in ps if isinstance(p, str) and p.strip()] if isinstance(ps, list) else []
    fb, m_s = a.get(ta.ROUTING_FALLBACK) is not False, m.strip() if isinstance(m, str) else ""
    r = TraceRequestedRouting(mode=m_s, providers=provs, fallback=fb) if m_s else None
    po = _json_dict(a.get(ta.REQUEST_OPTIONS)).get("provider_options")
    ce = a.get(ta.COST_ESTIMATED)
    rc = _optional_nonneg_int(a.get(ta.RETRY_COUNT))
    out: dict[str, Any] = {"billed": b if isinstance(b, bool) else None, "routing": r}
    out["cost_usd"] = _optional_nonneg_decimal_str(a.get(ta.COST_USD))
    out["native_units"] = _optional_nonneg_decimal_str(a.get(ta.NATIVE_UNITS))
    out["unit_kind"] = _optional_enum_str(a.get(ta.UNIT_KIND), UnitKind)
    out["cost_estimated"] = ce if isinstance(ce, bool) else None
    out["retry_count"] = rc if rc is not None else 0
    out["pending_metering"] = a.get(ta.PENDING_METERING) is True
    out["provider_options"] = po if isinstance(po, dict) and po else None
    return out


def _trace_summary(
    row: Any, profile: TraceProfile | None = None, key: tuple[str, str] | None = None
) -> TraceSummary:
    """Project a root row's summary columns into the list/detail summary.

    Accepts either the column projection returned by ``list_trace_summaries``
    or a whole :class:`TraceSpanRow`, so the list read can stay column-only.
    ``profile`` carries the saved human identity for ``human`` actors; API-key
    actors never receive one, so a key is never labeled as a human.
    """

    cache = _trace_cache_fields(getattr(row, "attributes_json", None))
    return TraceSummary(
        trace_id=str(row.trace_id),
        request_id=str(row.trace_id),
        user_id=row.user_id,
        actor_type=_trace_actor_type(getattr(row, "actor_type", None)),
        actor_id=getattr(row, "actor_id", None),
        username=profile.username if profile is not None else None,
        first_name=profile.first_name if profile is not None else None,
        last_name=profile.last_name if profile is not None else None,
        api_key_name=key[0] if key is not None else None,
        api_key_prefix=key[1] if key is not None else None,
        operation=_trace_operation(row.operation),
        started_at=datetime.fromisoformat(str(row.started_at)),
        duration_ms=int(row.duration_ms),
        provider=row.provider,
        outcome=_trace_outcome(str(row.outcome)),
        result_count=row.result_count,
        error=trace_error(row.status_message, row.error_type),
        **_trace_extra(getattr(row, "attributes_json", None)),
        cache_hit_tier=cache.cache_hit_tier,
        cache_origin=cache.cache_origin,
        cached_at=cache.cached_at,
        cache_age_seconds=cache.cache_age_seconds,
        cache_category=cache.cache_category,
        cache_savings_usd=cache.cache_savings_usd,
        cache_bypass_reason=cache.cache_bypass_reason,
        cache_mode=cache.cache_mode,
        cache_ttl_remaining_seconds=cache.cache_ttl_remaining_seconds,
        cache_source_provider=cache.cache_source_provider,
        cache_similarity=cache.cache_similarity,
    )


def _trace_span_detail(row: TraceSpanRow) -> TraceSpanDetail:
    """Project one stored span row into the Activity timeline entry."""

    try:
        kind = TraceSpanKind(row.kind)
    except ValueError:
        kind = TraceSpanKind.INTERNAL
    return TraceSpanDetail(
        span_id=row.span_id,
        parent_span_id=row.parent_span_id,
        name=row.name,
        stage=display_stage(row.name),
        provider=row.provider,
        kind=kind,
        started_at=datetime.fromisoformat(row.started_at),
        ended_at=datetime.fromisoformat(row.ended_at),
        duration_ms=row.duration_ms,
        outcome=_trace_outcome(row.outcome),
        error=trace_error(row.status_message, row.error_type),
        events=_trace_events(row.events_json),
    )


def _trace_events(events_json: str) -> list[TraceEventDetail]:
    """Decode stored span events, ignoring rows a newer schema wrote."""

    try:
        raw = json.loads(events_json)
    except ValueError:
        return []
    if not isinstance(raw, list):
        return []
    events: list[TraceEventDetail] = []
    for item in raw:
        try:
            event = TraceEventDetail.model_validate(item)
            results = event.attributes.get("results")
            if isinstance(results, str):
                try:
                    decoded = json.loads(results)
                except ValueError:
                    pass
                else:
                    if isinstance(decoded, (list, dict)):
                        event.attributes["results"] = decoded
            events.append(event)
        except ValueError:
            continue
    return events


def _parse_metadata_dict(raw: object) -> dict[str, Any] | None:
    if not isinstance(raw, str) or not raw:
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _is_cached_usage_metadata(raw: object) -> bool:
    if not isinstance(raw, str) or "cached" not in raw:
        return False
    data = _parse_metadata_dict(raw)
    return data is not None and (data.get("cached") is True or data.get("upstream_cached") is True)


def _is_pending_settlement_metadata(raw: object) -> bool:
    if not isinstance(raw, str) or "pending_settlement" not in raw:
        return False
    data = _parse_metadata_dict(raw)
    return data is not None and data.get("pending_settlement") is True


def _metadata_retry_count(raw: object) -> int:
    if not isinstance(raw, str) or "retry_count" not in raw:
        return 0
    data = _parse_metadata_dict(raw)
    val = data.get("retry_count") if data is not None else None
    return val if isinstance(val, int) and not isinstance(val, bool) and val > 0 else 0


def _count_window_retries(rows: Sequence[Row[Any]]) -> dict[tuple[str, UsageOperation], int]:
    """Count retry attempts per ``(provider, operation)`` without double-counting calls."""

    by_trace: dict[tuple[str, str, UsageOperation], int] = {}
    by_trace_explicit: dict[tuple[str, str, UsageOperation], int] = {}
    out: dict[tuple[str, UsageOperation], int] = {}
    for row in rows:
        provider = str(row.provider)
        if provider == AGGREGATED_PROVIDER or _is_cached_usage_metadata(row.metadata_json):
            continue
        try:
            op = UsageOperation(str(row.operation))
        except ValueError:
            continue
        explicit = _metadata_retry_count(row.metadata_json)
        tid = getattr(row, "trace_id", None)
        if isinstance(tid, str) and tid:
            key = (tid, provider, op)
            by_trace[key] = by_trace.get(key, 0) + 1
            if explicit > by_trace_explicit.get(key, 0):
                by_trace_explicit[key] = explicit
        elif explicit > 0:
            out[(provider, op)] = out.get((provider, op), 0) + explicit
    for key, count in by_trace.items():
        retries = max(count - 1, by_trace_explicit.get(key, 0))
        if retries > 0:
            _, provider, op = key
            out[(provider, op)] = out.get((provider, op), 0) + retries
    return out


def _decode_usage_row(
    row: Row[Any],
) -> tuple[str, UsageOperation, Decimal, UnitKind | None, Decimal | None, bool, bool, bool] | None:
    units = Decimal(str(row.units))
    if (
        (row.status == UsageStatus.FAILURE.value and units == 0)
        or row.provider == AGGREGATED_PROVIDER
        or _is_cached_usage_metadata(row.metadata_json)
    ):
        return None
    kind_str = _optional_enum_str(row.unit_kind, UnitKind)
    kind = UnitKind(kind_str) if kind_str is not None else None
    if _is_pending_settlement_metadata(row.metadata_json):
        return (
            str(row.provider),
            UsageOperation(str(row.operation)),
            Decimal("0"),
            kind,
            None,
            False,
            True,
            False,
        )
    cost, estimated = _row_cost(row.cost_usd, row.cost_source)
    if cost is None:
        if kind is UnitKind.USD and units.is_finite() and units >= 0:
            cost = units
        elif kind is UnitKind.FREE:
            cost = Decimal("0")
    zero_credit = kind is UnitKind.CREDIT and units == 0
    return (
        str(row.provider),
        UsageOperation(str(row.operation)),
        units,
        kind,
        cost,
        estimated,
        False,
        zero_credit,
    )


def _known_total_sort_key(total: UsageTotal) -> tuple[str, str, str]:
    return (total.provider, total.operation.value, total.unit_kind.value)


def _sum_usage_rows(
    rows: Sequence[Row[Any]], *, analytics: list[UsageAnalyticsRow] | None = None
) -> list[UsageTotal | LegacyUsageTotal]:
    """Group known dimensions and retain all-legacy totals for compatibility.

    The fan-out bookkeeping row is not provider usage, so totals skip it.
    """

    groups: dict[tuple[str, UsageOperation, UnitKind], _TotalAccumulator] = {}
    legacy_groups: dict[tuple[str, UsageOperation], _TotalAccumulator] = {}
    for row in rows:
        if (decoded := _decode_usage_row(row)) is None:
            continue
        provider, op, units, kind, cost, estimated, unknown_credit, zero_credit = decoded
        if analytics is not None:
            if (ts := _parse_iso_optional(row.observed_at)) is None:
                continue
            analytics.append(
                UsageAnalyticsRow(
                    provider,
                    op,
                    units,
                    kind,
                    cost,
                    estimated,
                    ts,
                    unknown_credit=unknown_credit,
                    zero_credit=zero_credit,
                )
            )
        key_base = (provider, op)
        if kind is None:
            legacy_groups.setdefault(key_base, _TotalAccumulator()).add(units, cost, estimated)
        else:
            groups.setdefault((*key_base, kind), _TotalAccumulator()).add(units, cost, estimated)
    totals = [
        UsageTotal(
            provider=provider,
            operation=operation,
            total_units=group.total_units,
            event_count=group.event_count,
            unit_kind=unit_kind,
            cost_usd=group.cost_usd,
            cost_estimated=group.cost_estimated,
            unpriced_event_count=group.unpriced_event_count,
        )
        for (provider, operation, unit_kind), group in groups.items()
    ]
    legacy = [
        LegacyUsageTotal(
            provider=provider,
            operation=operation,
            total_units=group.total_units,
            event_count=group.event_count,
            cost_usd=group.cost_usd,
            cost_estimated=group.cost_estimated,
            unpriced_event_count=group.unpriced_event_count,
        )
        for (provider, operation), group in legacy_groups.items()
    ]
    known_totals: list[UsageTotal] = sorted(totals, key=_known_total_sort_key)
    legacy_totals = sorted(legacy, key=lambda total: (total.provider, total.operation.value))
    return [*known_totals, *legacy_totals]


_CONFIGURED_ENGINES_TAG = "_polyweb_sqlite_configured"


def configure_sqlite_engine(engine: AsyncEngine) -> None:
    """Attach connection hooks to configure SQLite WAL and performance PRAGMAs."""

    sync_engine = engine.sync_engine
    if getattr(sync_engine, _CONFIGURED_ENGINES_TAG, False):
        return
    setattr(sync_engine, _CONFIGURED_ENGINES_TAG, True)

    @event.listens_for(sync_engine, "connect")
    def _set_sqlite_pragmas(dbapi_connection: Any, connection_record: Any) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode = WAL;")
        cursor.execute("PRAGMA synchronous = NORMAL;")
        cursor.execute("PRAGMA busy_timeout = 30000;")
        cursor.execute("PRAGMA cache_size = -64000;")
        cursor.execute("PRAGMA mmap_size = 268435456;")
        cursor.execute("PRAGMA temp_store = MEMORY;")
        # A checkpoint copies the whole WAL back into the main file and can
        # stall the next commit. The default 1,000-page threshold fires often
        # enough to show up as request-tail latency; 8,000 pages makes automatic
        # checkpoints rarer. Long-lived readers can delay them, so neither this
        # threshold nor journal_size_limit is a strict bound on WAL size.
        cursor.execute("PRAGMA wal_autocheckpoint = 8000;")
        cursor.execute("PRAGMA journal_size_limit = 67108864;")
        # Account session families depend on foreign-key cascades, and SQLite
        # keeps foreign-key checks off by default on every new connection.
        cursor.execute("PRAGMA foreign_keys = ON;")
        cursor.close()


_SETTING_LISTENERS: list[Callable[[Any, str], None]] = []


def register_setting_listener(listener: Callable[[Any, str], None]) -> None:
    """Register a callback for runtime setting changes."""
    _SETTING_LISTENERS.append(listener)


def _notify_setting_changed(repo: Any, key: str) -> None:
    for listener in _SETTING_LISTENERS:
        with contextlib.suppress(Exception):
            listener(repo, key)


@dataclass(frozen=True, slots=True)
class UsageBatchEntry:
    """One usage row queued for batched persistence via ``record_usage_batch``."""

    event: UsageEvent
    attribution: ExecutionAttribution
    trace_id: str | None = None
    credential_id: UUID | None = None
    binding_id: UUID | None = None
    pool_id: UUID | None = None
    cost: UsageCost | None = None


_INSERT_USAGE_SQL = """
INSERT INTO usage_events (
    provider, operation, units, observed_at, request_id, metadata,
    latency_ms, status, unit_kind, project_id, actor_type, actor_id,
    trace_id, credential_id, binding_id, pool_id, cost_usd, cost_source
) VALUES (
    :provider, :operation, :units, :observed_at, :request_id, :metadata_json,
    :latency_ms, :status, :unit_kind, :project_id, :actor_type, :actor_id,
    :trace_id, :credential_id, :binding_id, :pool_id, :cost_usd, :cost_source
)
"""


def _coerce_usage_batch(entries: Iterable[UsageBatchEntry]) -> tuple[UsageBatchEntry, ...]:
    """Validate and materialize a usage batch iterable before starting any write."""

    if isinstance(entries, (str, bytes, bytearray, memoryview, Mapping)) or not isinstance(
        entries, Iterable
    ):
        raise TypeError("entries must be an iterable of UsageBatchEntry")
    batch = tuple(entries)
    if any(not isinstance(entry, UsageBatchEntry) for entry in batch):
        raise TypeError("entries must contain only UsageBatchEntry instances")
    return batch


def _validated_nonneg_decimal(value: object, field: str) -> str:
    if not isinstance(value, Decimal) or not value.is_finite() or value < 0:
        raise ValueError(f"{field} must be a finite non-negative Decimal")
    return str(value)


def _validated_latency_ms(value: object) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= _SQLITE_MAX_INT64:
        raise ValueError("latency_ms must be a non-negative 64-bit integer")
    return value


def _usage_row_values(entry: UsageBatchEntry) -> dict[str, object]:
    event = entry.event
    return {
        "provider": event.provider,
        "operation": event.operation.value,
        "units": _validated_nonneg_decimal(event.units, "units"),
        "observed_at": _timestamp(event.observed_at),
        "request_id": event.request_id,
        "metadata_json": sanitized_metadata_json(event.metadata),
        "latency_ms": _validated_latency_ms(event.latency_ms),
        "status": event.status.value,
        "unit_kind": event.unit_kind.value if event.unit_kind is not None else None,
        "project_id": str(entry.attribution.project_id),
        "actor_type": entry.attribution.actor_type.value,
        "actor_id": str(entry.attribution.actor_id),
        "trace_id": entry.trace_id,
        "credential_id": _optional_id(entry.credential_id),
        "binding_id": _optional_id(entry.binding_id),
        "pool_id": _optional_id(entry.pool_id),
        "cost_usd": (
            _validated_nonneg_decimal(entry.cost.usd, "cost.usd")
            if entry.cost is not None
            else None
        ),
        "cost_source": entry.cost.source.value if entry.cost is not None else None,
    }


def _insert_usage_batch_sync(conn: sqlite3.Connection, rows: Sequence[dict[str, object]]) -> int:
    """Persist a batch of usage rows with per-row savepoints; return count of failed rows."""

    failed = 0
    for row in rows:
        conn.execute("SAVEPOINT sp_usage_batch")
        try:
            conn.execute(_INSERT_USAGE_SQL, row)
        except sqlite3.IntegrityError:
            conn.execute("ROLLBACK TO SAVEPOINT sp_usage_batch")
            conn.execute("RELEASE SAVEPOINT sp_usage_batch")
            failed += 1
        else:
            conn.execute("RELEASE SAVEPOINT sp_usage_batch")
    return failed


class SQLiteRepository:
    """Persist shared operational models without provider-specific dependencies."""

    @overload
    def __init__(self, engine: AsyncEngine) -> None: ...

    @overload
    def __init__(
        self, engine: AsyncEngine, session_factory: async_sessionmaker[AsyncSession]
    ) -> None: ...

    def __init__(
        self,
        engine: AsyncEngine,
        session_factory: async_sessionmaker[AsyncSession] | None = None,
    ) -> None:
        """Wrap an engine; the session factory defaults to one bound to it.

        Every row module is loaded first, so string foreign keys between rows
        declared in different modules resolve in any process, whatever that
        process imported. The import stays local because the schema module
        imports this one.
        """

        from polyweb.persistence.schema import load_all_rows
        from polyweb.persistence.sqlite_fast import SQLiteFastExecutor

        load_all_rows()
        configure_sqlite_engine(engine)
        self._engine = engine
        self._session_factory = session_factory or async_sessionmaker(
            engine, expire_on_commit=False
        )
        database = engine.url.database
        self._fast: SQLiteFastExecutor | None = (
            SQLiteFastExecutor(Path(database))
            if session_factory is None and database and database != ":memory:"
            else None
        )
        self._limits: LimitRepository | None = None

    @property
    def fast(self) -> "SQLiteFastExecutor | None":
        """Return the single-hop SQLite executor for open file-backed repositories."""

        if self._fast is None or self._fast.is_closed:
            return None
        return self._fast

    @property
    def limits(self) -> "LimitRepository":
        """Return the provider-limit repository bound to this session factory.

        The import stays local so the limit row definitions can keep importing
        ``Base`` from this module without an upward dependency cycle.
        """

        from polyweb.persistence.limit_repository import LimitRepository

        if self._limits is None:
            self._limits = LimitRepository(self._session_factory, fast=self._fast)
        return self._limits

    @classmethod
    async def open(cls, database: str | Path) -> Self:
        """Migrate, validate, and open a database at the canonical absolute path."""

        database_path = absolute_database_path(database)
        await asyncio.to_thread(
            upgrade_database, database_path, auto_upgrade=db_auto_upgrade_enabled()
        )
        engine = create_async_engine(
            URL.create(drivername="sqlite+aiosqlite", database=str(database_path))
        )
        return cls(engine)

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.close()

    async def initialize(self) -> None:
        """Validate that this repository was opened against Alembic head."""

        database = self._engine.url.database
        if database is None:
            raise ValueError("SQLiteRepository requires a file-backed database")
        await asyncio.to_thread(
            upgrade_database, Path(database), auto_upgrade=db_auto_upgrade_enabled()
        )

    async def close(self) -> None:
        """Dispose the engine, releasing pooled connections; safe to call repeatedly."""

        # The trace exporter owns a separate connection to the same file. Close
        # it first so a caller that never shut its trace runtime down still
        # releases the database handle (Windows otherwise cannot remove it).
        from polyweb.persistence.otel_exporter import close_trace_exporters

        database = self._engine.url.database
        if database is not None:
            close_trace_exporters(Path(database))
        if self._fast is not None:
            self._fast.close()
        await self._engine.dispose()

    @property
    def database_path(self) -> Path:
        """Return the file this repository is bound to (trace-exporter seam)."""

        database = self._engine.url.database
        if database is None:
            raise ValueError("SQLiteRepository requires a file-backed database")
        return Path(database)

    @asynccontextmanager
    async def session(self) -> AsyncGenerator[AsyncSession, None]:
        """Yield one short-lived session on this repository's own engine.

        Account persistence reuses the operational engine instead of opening a
        second database. The caller owns its commit boundary; the session is
        always closed, and a failed block rolls back.
        """

        async with self._session_factory() as session:
            try:
                yield session
            except BaseException:
                await session.rollback()
                raise

    async def list_trace_summaries(
        self,
        *,
        user_id: UUID,
        limit: int = 50,
        operation: TraceOperation | None = None,
        outcome: TraceOutcome | None = None,
    ) -> list[TraceSummary]:
        """Return the account's own root traces newest first, summary columns only.

        The owner predicate is applied before the order and the limit, so a
        foreign or historical row can never displace an owned row in the window.
        The projection deliberately excludes ``input_text``, ``output_json``,
        ``events_json``, and ``resource_json`` so the Activity list stays fast
        and never carries request content (root ``attributes_json`` holds only
        low-cardinality metadata).
        """

        return await self._trace_summaries(
            TraceSpanRow.user_id == str(user_id),
            limit=limit,
            operation=operation,
            outcome=outcome,
        )

    async def list_project_trace_summaries(
        self,
        *,
        project_id: UUID,
        limit: int = 50,
        operation: TraceOperation | None = None,
        outcome: TraceOutcome | None = None,
        provider: str | None = None,
        request_id: str | None = None,
        before: TraceCursor | None = None,
    ) -> list[TraceSummary]:
        """Return one project's root traces newest first, summary columns only.

        The project predicate is applied in SQL before the order and the limit,
        so another project's traces can never appear or displace a row. The
        cursor is applied inside the same project predicate, so a cursor
        crafted from another project can only filter this project's rows.
        ``limit`` may be one past the public page size so the caller can detect
        a next page; the caller never returns that lookahead row.
        """

        return await self._trace_summaries(
            TraceSpanRow.project_id == str(project_id),
            limit=limit,
            operation=operation,
            outcome=outcome,
            provider=provider,
            request_id=request_id,
            before=before,
        )

    async def get_trace(self, trace_id: str, *, user_id: UUID) -> TraceDetail | None:
        """Return one owned trace's summary, full content, and ordered spans.

        The root is found in SQL with both the trace id and the account UUID, so
        an absent, foreign-owned, and historical unowned trace all give the same
        ``None``. Child spans are read only after that owned-root check succeeds.
        Spans are ordered by ``(started_at, span_id)`` so the timeline is stable
        even when fanout children ran concurrently.
        """

        return await self._trace_detail(trace_id, TraceSpanRow.user_id == str(user_id))

    async def get_project_trace(self, trace_id: str, *, project_id: UUID) -> TraceDetail | None:
        """Return one trace of this project with its ordered spans, else ``None``.

        The root is found in SQL with both the trace id and the project id, so
        an absent and a foreign-project trace give the same ``None``; child
        spans are read only after that scoped root check, and only the spans
        stamped with the root's project.
        """

        return await self._trace_detail(trace_id, TraceSpanRow.project_id == str(project_id))

    async def _trace_summaries(
        self,
        scope: ColumnElement[bool],
        *,
        limit: int,
        operation: TraceOperation | None,
        outcome: TraceOutcome | None,
        provider: str | None = None,
        request_id: str | None = None,
        before: TraceCursor | None = None,
    ) -> list[TraceSummary]:
        statement = (
            select(*_SUMMARY_COLUMNS)
            .where(TraceSpanRow.parent_span_id.is_(None))
            .where(scope)
            .order_by(TraceSpanRow.started_at.desc(), TraceSpanRow.trace_id.desc())
            .limit(min(max(limit, MIN_TRACE_LIMIT), MAX_TRACE_LIMIT + TRACE_LOOKAHEAD))
        )
        if before is not None:
            at = stored_timestamp(before[0])
            statement = statement.where(
                or_(
                    TraceSpanRow.started_at < at,
                    and_(
                        TraceSpanRow.started_at == at,
                        TraceSpanRow.trace_id < before[1],
                    ),
                )
            )
        if operation is not None:
            statement = statement.where(TraceSpanRow.operation == operation.value)
        if outcome is not None:
            statement = statement.where(TraceSpanRow.outcome == outcome.value)
        if provider and provider.strip():
            statement = statement.where(TraceSpanRow.provider == provider.strip())
        if request_id and request_id.strip():
            statement = statement.where(TraceSpanRow.trace_id == request_id.strip())
        async with self._session_factory() as session:
            rows = (await session.execute(statement)).all()
            keys = await self._trace_keys_in_session(
                session, [(row.project_id, row.actor_type, row.actor_id) for row in rows]
            )
            profiles = await self._trace_profiles_in_session(
                session,
                [
                    (str(row.actor_type), str(row.actor_id), row.user_id)
                    for row in rows
                    if row.user_id is not None or row.actor_id is not None
                ],
            )
        summaries: list[TraceSummary] = []
        for row in rows:
            key = (
                str(row.user_id)
                if row.actor_type == ActorType.HUMAN.value and row.user_id is not None
                else None
            )
            if key is None and row.actor_type == ActorType.HUMAN.value and row.actor_id:
                key = str(row.actor_id)
            api_key = (
                keys.get((str(row.project_id), str(row.actor_id)))
                if row.actor_type == ActorType.PROJECT_API_KEY.value
                else None
            )
            summaries.append(_trace_summary(row, profiles.get(key) if key else None, api_key))
        return summaries

    @staticmethod
    async def _trace_keys_in_session(
        session: AsyncSession, identities: Sequence[tuple[str | None, str | None, str | None]]
    ) -> dict[tuple[str, str], tuple[str, str]]:
        """Resolve API key labels and public prefixes in one query per page."""
        from polyweb.persistence.api_keys import ProjectApiKeyRow

        ids = {
            str(actor_id)
            for _, actor_type, actor_id in identities
            if actor_type == ActorType.PROJECT_API_KEY.value and actor_id
        }
        if not ids:
            return {}
        rows = (
            await session.execute(
                select(
                    ProjectApiKeyRow.project_id,
                    ProjectApiKeyRow.id,
                    ProjectApiKeyRow.label,
                    ProjectApiKeyRow.prefix,
                ).where(ProjectApiKeyRow.id.in_(ids))
            )
        ).all()
        return {
            (str(project_id), str(key_id)): (label, prefix)
            for project_id, key_id, label, prefix in rows
        }

    @staticmethod
    async def _trace_profiles_in_session(
        session: AsyncSession,
        identities: Sequence[tuple[str, str, str | None]],
    ) -> dict[str, TraceProfile]:
        """Return saved human profiles for one trace window in one query.

        Only ``human`` actors resolve to the ``user`` row keyed by the stored
        account UUID (``user_id`` first, ``actor_id`` for rows that predate the
        legacy column convention). ``project_api_key`` actors keep the key UUID
        as their stable identity and never resolve to a human profile, so a key
        is never labeled as a person. Missing or incomplete rows resolve to a
        nullable profile and keep the existing ID fallback.
        """

        from polyweb.persistence.users import UserRow

        user_ids = {
            user_id if user_id is not None else actor_id
            for actor_type, actor_id, user_id in identities
            if actor_type == ActorType.HUMAN.value and (user_id or actor_id)
        }
        if not user_ids:
            return {}
        user_rows = (
            (
                await session.execute(
                    select(UserRow).where(
                        sa_cast(UserRow.id, CHAR(36)).in_(sorted(user_ids)),
                    )
                )
            )
            .scalars()
            .all()
        )
        return {
            str(user.id): TraceProfile(
                username=user.username,
                first_name=user.first_name,
                last_name=user.last_name,
            )
            for user in user_rows
        }

    async def _trace_detail(self, trace_id: str, scope: ColumnElement[bool]) -> TraceDetail | None:
        root_statement = select(TraceSpanRow).where(
            TraceSpanRow.trace_id == trace_id,
            TraceSpanRow.parent_span_id.is_(None),
            scope,
        )
        async with self._session_factory() as session:
            root = (await session.scalars(root_statement)).first()
            if root is None:
                return None
            span_statement = (
                select(TraceSpanRow)
                .where(
                    TraceSpanRow.trace_id == trace_id,
                    TraceSpanRow.project_id == root.project_id,
                )
                .order_by(TraceSpanRow.started_at, TraceSpanRow.span_id)
            )
            rows = (await session.scalars(span_statement)).all()
            keys = await self._trace_keys_in_session(
                session, [(root.project_id, root.actor_type, root.actor_id)]
            )
            profiles = await self._trace_profiles_in_session(
                session,
                [(str(root.actor_type), str(root.actor_id), root.user_id)],
            )
        key = (
            str(root.user_id)
            if root.actor_type == ActorType.HUMAN.value and root.user_id is not None
            else None
        )
        if key is None and root.actor_type == ActorType.HUMAN.value and root.actor_id:
            key = str(root.actor_id)
        profile = profiles.get(key) if key else None
        api_key = (
            keys.get((str(root.project_id), str(root.actor_id)))
            if root.actor_type == ActorType.PROJECT_API_KEY.value
            else None
        )
        summary = _trace_summary(root, profile, api_key)
        ps = [s.provider for s in reversed(rows) if s.name == TraceSpanName.PROVIDER and s.provider]
        if summary.provider is None and ps:
            summary = summary.model_copy(update={"provider": ps[0]})
        opts = _json_dict(_json_dict(root.attributes_json).get(TraceAttribute.REQUEST_OPTIONS))
        return TraceDetail(
            **summary.model_dump(),
            input=root.input_text,
            output=parse_trace_output(root.output_json),
            request_options=opts or None,
            spans=[_trace_span_detail(row) for row in rows],
        )

    async def record_usage(
        self,
        event: UsageEvent,
        *,
        attribution: ExecutionAttribution,
        trace_id: str | None = None,
        credential_id: UUID | None = None,
        binding_id: UUID | None = None,
        pool_id: UUID | None = None,
        cost: UsageCost | None = None,
    ) -> None:
        """Append a provider usage event owned by ``attribution``'s project.

        ``credential_id``, ``binding_id``, and ``pool_id`` attribute the event
        to the credential, binding, and upstream pool that served it. ``cost``
        is the event's USD cost when it is priced.
        """

        async with self._session_factory() as session:
            await session.execute(
                insert(UsageEventRow).values(
                    **_usage_row_values(
                        UsageBatchEntry(
                            event=event,
                            attribution=attribution,
                            trace_id=trace_id,
                            credential_id=credential_id,
                            binding_id=binding_id,
                            pool_id=pool_id,
                            cost=cost,
                        )
                    )
                )
            )
            await session.commit()

    async def record_usage_batch(self, entries: Iterable[UsageBatchEntry]) -> int:
        """Append usage rows in one transaction with per-row savepoint isolation.

        Uses the single-hop ``SQLiteFastExecutor`` when available and falls back
        to an async SQLAlchemy session otherwise. Returns the number of rows
        whose savepoint rolled back on an integrity/FK error while sibling rows
        still committed. Empty iterables return ``0`` without taking any lock.
        """

        batch = _coerce_usage_batch(entries)
        if not batch:
            return 0
        rows = tuple(_usage_row_values(entry) for entry in batch)
        fast = self.fast
        if fast is not None:
            return await fast.write_tx(lambda conn: _insert_usage_batch_sync(conn, rows))
        failed = 0
        async with self._session_factory() as session:
            async with session.begin_nested():
                for row in rows:
                    try:
                        async with session.begin_nested():
                            await session.execute(insert(UsageEventRow).values(**row))
                    except IntegrityError:
                        failed += 1
            await session.commit()
        return failed

    async def list_provider_usage(
        self,
        *,
        provider: str,
        operation: UsageOperation | None = None,
        since: datetime | None = None,
        credential_id: UUID | None = None,
        pool_id: UUID | None = None,
    ) -> list[UsageEvent]:
        """Return one provider's usage ledger in chronological (observed_at, id) order.

        A provider's ledger is a shared provider fact (quota sync and latency
        reads), so the provider is required; project reads use
        :meth:`list_project_usage`.

        Attribution follows current pool membership: rows recorded with a
        ``pool_id`` belong permanently to that pool, while unpooled rows
        (``pool_id IS NULL``) follow their credential's current pool link. An
        explicit ``pool_id`` therefore returns rows tagged with that pool plus
        unpooled rows from its current members (usage recorded before joining):
        when a member leaves, its pre-join unpooled rows return to its own
        credential ledger while its pool-tagged rows stay in the pool; when it
        rejoins, those unpooled rows count in the pool again; when it transfers
        to another pool, those unpooled rows move to the destination pool while
        rows tagged with the prior pool remain there. Otherwise a
        ``credential_id`` narrows the ledger to that credential's unpooled
        usage (``pool_id IS NULL``), the same balance owner
        :meth:`latest_quota` reads. Legacy rows without a credential or pool
        stay in every narrowed ledger, so a rebuilt adapter over-counts rather
        than forgets old usage. With one key per provider those rows are that
        key's own usage. With several keys the owner is unknown and each key
        counts them, which fails safe but can block a key early until the
        period ends.
        """

        scope: ColumnElement[bool] = UsageEventRow.provider == provider
        if pool_id is not None:
            from polyweb.persistence.pools import CredentialPoolLinkRow

            members = select(CredentialPoolLinkRow.credential_id).where(
                CredentialPoolLinkRow.pool_id == str(pool_id)
            )
            owner = or_(
                UsageEventRow.pool_id == str(pool_id),
                and_(UsageEventRow.pool_id.is_(None), UsageEventRow.credential_id.in_(members)),
            )
        elif credential_id is not None:
            owner = and_(
                UsageEventRow.credential_id == str(credential_id),
                UsageEventRow.pool_id.is_(None),
            )
        else:
            return await self._usage_ledger(scope, operation=operation, since=since)
        legacy = and_(UsageEventRow.credential_id.is_(None), UsageEventRow.pool_id.is_(None))
        return await self._usage_ledger(
            and_(scope, or_(owner, legacy)), operation=operation, since=since
        )

    async def list_project_usage(
        self,
        *,
        project_id: UUID,
        provider: str | None = None,
        operation: UsageOperation | None = None,
        since: datetime | None = None,
    ) -> list[UsageEvent]:
        """Return one project's usage ledger in chronological (observed_at, id) order."""

        scope = UsageEventRow.project_id == str(project_id)
        if provider is not None:
            scope = and_(scope, UsageEventRow.provider == provider)
        return await self._usage_ledger(scope, operation=operation, since=since)

    async def installation_usage_totals(
        self, *, since: datetime | None = None
    ) -> list[UsageTotal | LegacyUsageTotal]:
        """Return installation-wide per-provider, per-operation usage totals.

        This is a system aggregate across every project. Units are stored as
        exact decimal text and summed with :class:`Decimal` (never through
        floats); ``since`` filters on the UTC-normalized ``observed_at``
        instant, inclusively.
        """

        return await self._usage_totals(None, since=since)

    async def project_usage_totals(
        self, *, project_id: UUID, since: datetime | None = None
    ) -> list[UsageTotal | LegacyUsageTotal]:
        """Return one project's per-provider, per-operation usage totals."""

        return await self._usage_totals(UsageEventRow.project_id == str(project_id), since=since)

    async def project_usage_window_data(
        self,
        *,
        project_id: UUID,
        since: datetime | None = None,
        until: datetime | None = None,
        provider: str | None = None,
        retries: dict[tuple[str, UsageOperation], int] | None = None,
    ) -> tuple[list[UsageTotal | LegacyUsageTotal], list[UsageAnalyticsRow]]:
        """Read one project's windowed totals and analytics rows in a single indexed scan."""

        u = UsageEventRow
        c = (u.provider, u.operation, u.units, u.status, u.unit_kind, u.cost_usd, u.cost_source)
        p = [u.project_id == str(project_id)]
        if provider is not None:
            p.append(u.provider == provider)
        if since is not None:
            p.append(u.observed_at >= _timestamp(since))
        if until is not None:
            p.append(u.observed_at <= _timestamp(until))
        stmt = (
            select(*c, u.metadata_json, u.observed_at, u.trace_id)
            .where(*p)
            .order_by(u.observed_at, u.id)
        )
        async with self._session_factory() as session:
            rows = (await session.execute(stmt)).all()
        if retries is not None:
            retries.update(_count_window_retries(rows))
        analytics: list[UsageAnalyticsRow] = []
        return _sum_usage_rows(rows, analytics=analytics), analytics

    async def recent_installation_usage(self, *, limit: int = 20) -> list[UsageEvent]:
        """Return the installation's newest usage events first (a system aggregate)."""

        return await self._recent_usage(None, limit=limit)

    async def recent_project_usage(
        self,
        *,
        project_id: UUID,
        limit: int = 20,
        since: datetime | None = None,
        until: datetime | None = None,
        provider: str | None = None,
    ) -> list[UsageEvent]:
        """Return one project's newest usage events first, up to ``limit`` rows."""

        scope: ColumnElement[bool] = UsageEventRow.project_id == str(project_id)
        if provider is not None:
            scope = and_(scope, UsageEventRow.provider == provider)
        return await self._recent_usage(scope, limit=limit, since=since, until=until)

    async def _usage_ledger(
        self,
        scope: ColumnElement[bool],
        *,
        operation: UsageOperation | None,
        since: datetime | None,
    ) -> list[UsageEvent]:
        statement = (
            select(UsageEventRow).where(scope).order_by(UsageEventRow.observed_at, UsageEventRow.id)
        )
        if operation is not None:
            statement = statement.where(UsageEventRow.operation == operation.value)
        if since is not None:
            statement = statement.where(UsageEventRow.observed_at >= _timestamp(since))
        async with self._session_factory() as session:
            rows = (await session.scalars(statement)).all()
        return [self._usage_from_row(row) for row in rows]

    async def _usage_totals(
        self, scope: ColumnElement[bool] | None, *, since: datetime | None
    ) -> list[UsageTotal | LegacyUsageTotal]:
        statement = select(
            UsageEventRow.provider,
            UsageEventRow.operation,
            UsageEventRow.units,
            UsageEventRow.status,
            UsageEventRow.unit_kind,
            UsageEventRow.cost_usd,
            UsageEventRow.cost_source,
            UsageEventRow.metadata_json,
        )
        if scope is not None:
            statement = statement.where(scope)
        if since is not None:
            statement = statement.where(UsageEventRow.observed_at >= _timestamp(since))
        async with self._session_factory() as session:
            rows = (await session.execute(statement)).all()
        return _sum_usage_rows(rows)

    async def _recent_usage(
        self,
        scope: ColumnElement[bool] | None,
        *,
        limit: int,
        since: datetime | None = None,
        until: datetime | None = None,
    ) -> list[UsageEvent]:
        statement = select(UsageEventRow)
        if scope is not None:
            statement = statement.where(scope)
        if since is not None:
            statement = statement.where(UsageEventRow.observed_at >= _timestamp(since))
        if until is not None:
            statement = statement.where(UsageEventRow.observed_at <= _timestamp(until))
        statement = statement.order_by(
            UsageEventRow.observed_at.desc(), UsageEventRow.id.desc()
        ).limit(limit)
        async with self._session_factory() as session:
            rows = (await session.scalars(statement)).all()
        return [self._usage_from_row(row) for row in rows]

    async def recent_latencies(self, provider: str, *, limit: int = 100) -> list[int]:
        """Return the newest measured latencies for ``provider``, newest first.

        Rows without a measured latency (legacy or unmeasured events) are
        excluded so latency statistics only see real samples.
        """

        statement = (
            select(UsageEventRow.latency_ms)
            .where(
                UsageEventRow.provider == provider,
                UsageEventRow.latency_ms.is_not(None),
            )
            .order_by(UsageEventRow.observed_at.desc(), UsageEventRow.id.desc())
            .limit(limit)
        )
        async with self._session_factory() as session:
            values = (await session.scalars(statement)).all()
        return [int(value) for value in values if value is not None]

    async def record_quota(
        self,
        snapshot: QuotaSnapshot,
        *,
        credential_id: UUID | None = None,
        pool_id: UUID | None = None,
        credential_generation: int | None = None,
        guard: QuotaWriteGuard | None = None,
        newest: bool = False,
    ) -> bool:
        """Append a provider quota observation and return whether it was written.

        A ``credential_id`` scopes the snapshot to one credential instance; a
        shared provider-rail observation stays unattributed so an unrelated
        credential never inherits its balance.

        A ``guard`` is checked inside the write transaction: the write is
        skipped when another observation of the same scope was recorded
        after the guard's read, or when its writer is no longer current. With
        ``newest`` the snapshot is stamped no earlier than the scope's newest
        stored observation, so it becomes that scope's newest observation.
        """

        async with self._session_factory() as session:
            if (
                guard is not None
                or newest
                or (credential_id is not None and credential_generation is not None)
            ):
                await session.execute(text("BEGIN IMMEDIATE"))
            if credential_id is not None and credential_generation is not None:
                from polyweb.persistence.credentials import ProviderCredentialRow

                credential = await session.get(ProviderCredentialRow, str(credential_id))
                if (
                    credential is None
                    or credential.status != "active"
                    or (credential.generation != credential_generation)
                ):
                    return False
            scope = _quota_scope(snapshot.provider, credential_id=credential_id, pool_id=pool_id)
            if guard is not None and not await guard.holds(session, scope):
                return False
            if newest:
                stored = _stored_instant(
                    await session.scalar(
                        select(func.max(QuotaSnapshotRow.observed_at)).where(*scope)
                    )
                )
                if stored is not None and stored > snapshot.observed_at:
                    snapshot = snapshot.model_copy(update={"observed_at": stored})
            await session.execute(
                insert(QuotaSnapshotRow).values(
                    provider=snapshot.provider,
                    source=snapshot.source.value,
                    remaining=str(snapshot.remaining) if snapshot.remaining is not None else None,
                    limit_units=str(snapshot.limit) if snapshot.limit is not None else None,
                    reset_at=(
                        _timestamp(snapshot.reset_at) if snapshot.reset_at is not None else None
                    ),
                    observed_at=_timestamp(snapshot.observed_at),
                    unit_kind=snapshot.unit_kind.value if snapshot.unit_kind is not None else None,
                    display_unit=snapshot.display_unit,
                    metadata_json=sanitized_metadata_json(snapshot.metadata),
                    credential_id=_optional_id(credential_id),
                    pool_id=_optional_id(pool_id),
                )
            )
            await session.commit()
        return True

    async def quota_marker(
        self,
        provider: str,
        *,
        credential_id: UUID | None = None,
        pool_id: UUID | None = None,
    ) -> int | None:
        """Return the id of the newest-written quota row of one scope, or ``None``.

        A :class:`QuotaWriteGuard` holds this marker so a later write can tell
        whether another observation of the scope landed after its read.
        """

        scope = _quota_scope(provider, credential_id=credential_id, pool_id=pool_id)
        async with self._session_factory() as session:
            marker = await session.scalar(select(func.max(QuotaSnapshotRow.id)).where(*scope))
        return None if marker is None else int(marker)

    async def latest_quota(
        self,
        provider: str,
        *,
        source: QuotaSource | None = None,
        credential_id: UUID | None = None,
        pool_id: UUID | None = None,
    ) -> QuotaSnapshot | None:
        """Return the newest quota snapshot for one provider.

        Quotas are funds observations, never provider-outage facts. An explicit
        pool reads only that pool; an unpooled credential reads only its own
        balance. Provider-wide reads select only unattributed, unpooled rows.
        Provider outages belong to health observations and are read separately;
        an unattributed funds zero must never disable unrelated credentials.
        """

        statement = (
            select(QuotaSnapshotRow)
            .where(*_quota_scope(provider, credential_id=credential_id, pool_id=pool_id))
            .order_by(QuotaSnapshotRow.observed_at.desc(), QuotaSnapshotRow.id.desc())
            .limit(1)
        )
        if source is not None:
            statement = statement.where(QuotaSnapshotRow.source == source.value)
        async with self._session_factory() as session:
            row = await session.scalar(statement)
        return self._quota_from_row(row) if row is not None else None

    async def latest_quota_batch(self, providers: Sequence[str]) -> dict[str, QuotaSnapshot]:
        """Return the newest quota snapshot for each requested provider.

        One statement with one indexed ``LIMIT 1`` branch per provider, so route
        planning does not scan the whole historical quota ledger as polls
        accumulate.
        """

        unique = list(dict.fromkeys(providers))
        if not unique:
            return {}
        branches = [
            select(
                QuotaSnapshotRow.id.label("id"),
                QuotaSnapshotRow.provider.label("provider"),
                QuotaSnapshotRow.source.label("source"),
                QuotaSnapshotRow.remaining.label("remaining"),
                QuotaSnapshotRow.limit_units.label("limit_units"),
                QuotaSnapshotRow.reset_at.label("reset_at"),
                QuotaSnapshotRow.observed_at.label("observed_at"),
                QuotaSnapshotRow.unit_kind.label("unit_kind"),
                QuotaSnapshotRow.display_unit.label("display_unit"),
                QuotaSnapshotRow.metadata_json.label("metadata_json"),
            )
            .where(
                QuotaSnapshotRow.provider == provider,
                QuotaSnapshotRow.credential_id.is_(None),
                QuotaSnapshotRow.pool_id.is_(None),
            )
            .order_by(
                QuotaSnapshotRow.observed_at.desc(),
                QuotaSnapshotRow.id.desc(),
            )
            .limit(1)
            .subquery()
            for provider in unique
        ]
        statement = union_all(*(select(branch) for branch in branches))
        async with self._session_factory() as session:
            rows = (await session.execute(statement)).all()
        return {row.provider: self._quota_from_row(row) for row in rows}

    async def record_health(
        self, health: ProviderHealth, *, credential_id: UUID | None = None
    ) -> None:
        """Append a provider health observation.

        A ``credential_id`` scopes the observation to one credential instance;
        an unattributed observation is a shared provider-wide fact such as a
        control-plane probe or an outage.
        """

        async with self._session_factory() as session:
            await session.execute(
                insert(ProviderHealthRow).values(
                    provider=health.provider,
                    status=health.status.value,
                    checked_at=_timestamp(health.checked_at),
                    message=health.message,
                    credential_id=_optional_id(credential_id),
                )
            )
            await session.commit()

    async def latest_health(
        self, provider: str, *, credential_id: UUID | None = None
    ) -> ProviderHealth | None:
        """Return the newest health observation for one provider.

        Without a credential id this is a strictly provider-wide fact. With
        one, the newest fact of that credential wins, but a newer
        unattributed observation (for example a provider-wide outage or a
        control-plane probe) still applies, so one credential failing never
        hides a real outage and stays isolated from another credential's
        own observation.
        """

        statement = (
            select(ProviderHealthRow)
            .where(ProviderHealthRow.provider == provider)
            .order_by(ProviderHealthRow.checked_at.desc(), ProviderHealthRow.id.desc())
            .limit(1)
        )
        if credential_id is not None:
            statement = statement.where(
                or_(
                    ProviderHealthRow.credential_id == str(credential_id),
                    ProviderHealthRow.credential_id.is_(None),
                )
            )
        else:
            statement = statement.where(ProviderHealthRow.credential_id.is_(None))
        async with self._session_factory() as session:
            row = await session.scalar(statement)
        return self._health_from_row(row) if row is not None else None

    async def has_active_vault_secret(self, provider: str) -> bool:
        sql = (
            "SELECT 1 FROM provider_credentials c LEFT JOIN credential_oauth_grants g"
            " ON g.credential_id=c.id WHERE c.provider_type=:p AND c.status='active' AND"
            " (c.auth_mode='api_key' OR (c.auth_mode='oauth' AND g.status='connected')) LIMIT 1"
        )
        async with self._session_factory() as s:
            return (await s.execute(text(sql), {"p": provider})).first() is not None

    async def latest_active_credential_health(self, provider: str) -> ProviderHealth | None:
        h = ProviderHealthRow
        c = text("credential_id IN (SELECT id FROM provider_credentials WHERE status = 'active')")
        q = select(h).where(h.provider == provider, c).order_by(h.checked_at.desc(), h.id.desc())
        async with self._session_factory() as s:
            row = await s.scalar(q.limit(1))
        return self._health_from_row(row) if row is not None else None

    async def latest_live_credential_health(self, provider: str) -> ProviderHealth | None:
        """Return the newest observation recorded through a live bound credential.

        Calls through a system or project credential record credential-scoped
        observations; an unbound or disabled credential no longer serves a
        project, so its observations are left out.
        """

        live = text(
            "SELECT c.id FROM provider_credentials c "
            "JOIN project_provider_bindings b ON b.credential_id = c.id "
            "WHERE c.status = 'active' AND json_array_length(b.enabled_operations) > 0"
        ).columns(id=CHAR(36))
        statement = (
            select(ProviderHealthRow)
            .where(
                ProviderHealthRow.provider == provider,
                ProviderHealthRow.credential_id.in_(select(live.subquery().c.id)),
            )
            .order_by(ProviderHealthRow.checked_at.desc(), ProviderHealthRow.id.desc())
            .limit(1)
        )
        async with self._session_factory() as session:
            row = await session.scalar(statement)
        return self._health_from_row(row) if row is not None else None

    async def latest_health_batch(self, providers: Sequence[str]) -> dict[str, ProviderHealth]:
        """Return the newest health observation for each requested provider.

        One statement, one indexed ``LIMIT 1`` branch per provider. A
        window-function scan over every historical observation grows with the
        request history, and route planning runs this read on every request;
        each ``UNION ALL`` branch uses the ``(provider, checked_at)`` index and
        stops at its newest row instead.
        """

        unique = list(dict.fromkeys(providers))
        if not unique:
            return {}
        branches = [
            select(
                ProviderHealthRow.id.label("id"),
                ProviderHealthRow.provider.label("provider"),
                ProviderHealthRow.status.label("status"),
                ProviderHealthRow.checked_at.label("checked_at"),
                ProviderHealthRow.message.label("message"),
            )
            .where(
                ProviderHealthRow.provider == provider,
                ProviderHealthRow.credential_id.is_(None),
            )
            .order_by(ProviderHealthRow.checked_at.desc(), ProviderHealthRow.id.desc())
            .limit(1)
            .subquery()
            for provider in unique
        ]
        statement = union_all(*(select(branch) for branch in branches))
        async with self._session_factory() as session:
            rows = (await session.execute(statement)).all()
        return {row.provider: self._health_from_row(row) for row in rows}

    async def latest_health_scopes(self, providers: Sequence[str]) -> list[ProviderHealth]:
        """Return the newest health observation of every provider scope.

        One row per provider and credential (including the unattributed
        provider-wide scope), so the dashboard can build an intentional
        aggregate without hiding a degraded credential behind a healthy
        provider-wide row. The projection carries no credential id.
        """

        if not providers:
            return []
        subq = (
            select(
                ProviderHealthRow.id,
                ProviderHealthRow.provider,
                ProviderHealthRow.status,
                ProviderHealthRow.checked_at,
                ProviderHealthRow.message,
                ProviderHealthRow.credential_id,
                func.row_number()
                .over(
                    partition_by=(ProviderHealthRow.provider, ProviderHealthRow.credential_id),
                    order_by=(ProviderHealthRow.checked_at.desc(), ProviderHealthRow.id.desc()),
                )
                .label("rn"),
            )
            .where(ProviderHealthRow.provider.in_(providers))
            .subquery()
        )
        statement = select(
            subq.c.id,
            subq.c.provider,
            subq.c.status,
            subq.c.checked_at,
            subq.c.message,
        ).where(subq.c.rn == 1)
        async with self._session_factory() as session:
            rows = (await session.execute(statement)).all()
        return [self._health_from_row(row) for row in rows]

    async def get_runtime_setting(self, key: str) -> Any:
        """Return the JSON-decoded runtime setting stored under ``key``."""

        async with self._session_factory() as session:
            row = await session.get(RuntimeSettingRow, key)
        return json.loads(row.value_json) if row is not None else None

    async def runtime_setting_snapshot(self, key: str) -> Any:
        """Read one durable setting value for cross-process cache validation.

        The fresh transaction observes direct SQL commits too, while unrelated
        usage and trace writes cannot invalidate this setting's value.
        """

        async with self._session_factory() as session:
            value = await session.scalar(
                select(RuntimeSettingRow.value_json).where(RuntimeSettingRow.key == key)
            )
        return json.loads(value) if value is not None else None

    async def set_runtime_setting(self, key: str, value: Any) -> None:
        """Create or replace the JSON-encoded runtime setting under ``key``."""

        payload = json.dumps(value, separators=(",", ":"), allow_nan=False)
        statement = sqlite_insert(RuntimeSettingRow).values(key=key, value_json=payload)
        statement = statement.on_conflict_do_update(
            index_elements=[RuntimeSettingRow.key],
            set_={"value_json": statement.excluded.value_json},
        )
        async with self._session_factory() as session:
            await session.execute(statement)
            await session.commit()
        _notify_setting_changed(self, key)

    async def update_runtime_setting(self, key: str, update: Callable[[Any], Any]) -> Any:
        """Read, change, and store one runtime setting in a single write transaction.

        ``update`` is a synchronous pure callback. The helper reserves the
        SQLite write lock with ``BEGIN IMMEDIATE``, reads the current payload
        inside that transaction, and commits the new payload once. A callback,
        encoding, or database error rolls the transaction back and keeps the
        stored payload. The new payload is the return value.
        """

        async with self._engine.connect() as connection:
            await connection.exec_driver_sql("BEGIN IMMEDIATE")
            try:
                row = await connection.execute(
                    select(RuntimeSettingRow.value_json).where(RuntimeSettingRow.key == key)
                )
                current_json = row.scalar_one_or_none()
                current = json.loads(current_json) if current_json is not None else None
                value = update(current)
                payload = json.dumps(value, separators=(",", ":"), allow_nan=False)
                statement = sqlite_insert(RuntimeSettingRow).values(key=key, value_json=payload)
                statement = statement.on_conflict_do_update(
                    index_elements=[RuntimeSettingRow.key],
                    set_={"value_json": statement.excluded.value_json},
                )
                await connection.execute(statement)
                await connection.commit()
            except BaseException:
                await connection.rollback()
                raise
        _notify_setting_changed(self, key)
        return value

    @staticmethod
    def _usage_from_row(row: UsageEventRow) -> UsageEvent:
        try:
            unit_kind = UnitKind(row.unit_kind) if row.unit_kind else None
        except ValueError:
            unit_kind = None
        return UsageEvent(
            provider=row.provider,
            operation=UsageOperation(row.operation),
            units=Decimal(row.units),
            observed_at=datetime.fromisoformat(row.observed_at),
            request_id=row.request_id,
            metadata=cast(dict[str, Any], _decode_metadata(json.loads(row.metadata_json))),
            latency_ms=row.latency_ms,
            status=UsageStatus(row.status) if row.status else UsageStatus.SUCCESS,
            unit_kind=unit_kind,
            display_unit=_display_unit(row.unit_kind) if unit_kind is not None else None,
        )

    @staticmethod
    def _quota_from_row(row: QuotaSnapshotRow | Row[Any]) -> QuotaSnapshot:
        try:
            kind = UnitKind(row.unit_kind) if row.unit_kind else None
        except ValueError:
            kind = None
        return QuotaSnapshot(
            provider=row.provider,
            source=QuotaSource(row.source),
            remaining=Decimal(row.remaining) if row.remaining is not None else None,
            limit=Decimal(row.limit_units) if row.limit_units is not None else None,
            unit_kind=kind,
            display_unit=row.display_unit,
            reset_at=datetime.fromisoformat(row.reset_at) if row.reset_at else None,
            observed_at=datetime.fromisoformat(row.observed_at),
            metadata=(
                cast(dict[str, Any], _decode_metadata(json.loads(row.metadata_json)))
                if row.metadata_json
                else {}
            ),
        )

    @staticmethod
    def _health_from_row(row: ProviderHealthRow | Row[Any]) -> ProviderHealth:
        return ProviderHealth(
            provider=row.provider,
            status=HealthStatus(row.status),
            checked_at=datetime.fromisoformat(row.checked_at),
            message=row.message,
        )

    _FAST_PATH_ORIGINALS: ClassVar[dict[str, object]] = {
        "session": session,
        "latest_health": latest_health,
        "latest_health_batch": latest_health_batch,
        "latest_quota": latest_quota,
        "latest_quota_batch": latest_quota_batch,
        "record_usage": record_usage,
        "record_health": record_health,
        "record_quota": record_quota,
    }
