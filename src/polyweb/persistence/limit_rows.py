"""SQLAlchemy row models for the provider limit catalog, pools, and audit.

Money and native amounts are stored as exact text. One native pool holds a
shared vendor balance once, and both operation views project that single row, so
a shared Firecrawl, Tavily, or Keenable balance is never duplicated across
operation rows. Rate observations and rate attempts live in their own tables so
the REST and MCP processes count the same window from one durable record.
"""

from sqlalchemy import (
    CHAR,
    CheckConstraint,
    ForeignKeyConstraint,
    Index,
    Integer,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from polyweb.persistence.storage import Base


class ProviderLimitRow(Base):
    """Catalog row: one provider, operation, and auth mode."""

    __tablename__ = "provider_limits"

    provider: Mapped[str] = mapped_column(Text, primary_key=True, nullable=True)
    operation: Mapped[str] = mapped_column(Text, primary_key=True, nullable=True)
    auth_mode: Mapped[str] = mapped_column(Text, primary_key=True, nullable=True)
    supported: Mapped[int] = mapped_column(Integer)
    transport_available: Mapped[int] = mapped_column(Integer)
    rate_json: Mapped[str | None] = mapped_column(Text)
    budget_json: Mapped[str | None] = mapped_column(Text)
    native_unit: Mapped[str | None] = mapped_column(Text)
    native_pool_id: Mapped[str | None] = mapped_column(Text)
    conversion_profile_json: Mapped[str] = mapped_column(Text)
    plan_name: Mapped[str | None] = mapped_column(Text)
    usage_url: Mapped[str | None] = mapped_column(Text)
    version: Mapped[int] = mapped_column(Integer)


class NativePoolRow(Base):
    """Durable native funds shared by one or more operation views."""

    __tablename__ = "provider_native_pools"

    pool_id: Mapped[str] = mapped_column(Text, primary_key=True, nullable=True)
    provider: Mapped[str] = mapped_column(Text)
    auth_mode: Mapped[str] = mapped_column(Text)
    native_unit: Mapped[str] = mapped_column(Text)
    remaining_text: Mapped[str | None] = mapped_column(Text)
    allowance_text: Mapped[str | None] = mapped_column(Text)
    actual_spend_usd_text: Mapped[str | None] = mapped_column(Text)
    source: Mapped[str] = mapped_column(Text)
    confidence: Mapped[str] = mapped_column(Text)
    reset_at: Mapped[str | None] = mapped_column(Text)
    observed_at: Mapped[str | None] = mapped_column(Text)
    version: Mapped[int] = mapped_column(Integer)
    credential_generation: Mapped[int] = mapped_column(Integer)
    next_sync_at: Mapped[str | None] = mapped_column(Text)
    lease_owner: Mapped[str | None] = mapped_column(Text)
    lease_until: Mapped[str | None] = mapped_column(Text)
    sync_error_code: Mapped[str | None] = mapped_column(Text)
    stale: Mapped[int] = mapped_column(Integer)
    manual_anchor: Mapped[int] = mapped_column(Integer)
    tier_json: Mapped[str | None] = mapped_column(Text)
    tier_split_known: Mapped[int] = mapped_column(Integer)
    last_tier_observed_at: Mapped[str | None] = mapped_column(Text)


class CRDGrantRow(Base):
    """Operator grant of credit units per provider, operation, and period."""

    __tablename__ = "provider_crd_grants"

    provider: Mapped[str] = mapped_column(Text, primary_key=True, nullable=True)
    operation: Mapped[str] = mapped_column(Text, primary_key=True, nullable=True)
    auth_mode: Mapped[str] = mapped_column(Text, primary_key=True, nullable=True)
    period_start: Mapped[str] = mapped_column(Text, primary_key=True, nullable=True)
    period_end: Mapped[str] = mapped_column(Text)
    granted_crd_text: Mapped[str] = mapped_column(Text)
    consumed_crd_text: Mapped[str] = mapped_column(Text)
    reserved_crd_text: Mapped[str] = mapped_column(Text)
    version: Mapped[int] = mapped_column(Integer)


class ProviderBudgetRow(Base):
    """Recurring provider budget configuration, separate from each window's spend."""

    __tablename__ = "provider_budgets"

    provider: Mapped[str] = mapped_column(Text, primary_key=True)
    auth_mode: Mapped[str] = mapped_column(Text, primary_key=True)
    period: Mapped[str] = mapped_column(Text)
    search_crd_text: Mapped[str] = mapped_column(Text)
    fetch_crd_text: Mapped[str] = mapped_column(Text)
    version: Mapped[int] = mapped_column(Integer)


class LimitEventRow(Base):
    """Immutable balance-change, denial, grant, or reset record."""

    __tablename__ = "provider_limit_events"
    __table_args__ = (
        UniqueConstraint("local_attempt_id", "reason", name="uq_limit_event_attempt_reason"),
        Index(
            "provider_limit_events_provider_auth_observed",
            "provider",
            "auth_mode",
            "observed_at",
            "event_id",
        ),
    )

    event_id: Mapped[str] = mapped_column(Text, primary_key=True, nullable=True)
    provider: Mapped[str] = mapped_column(Text)
    operation: Mapped[str | None] = mapped_column(Text)
    auth_mode: Mapped[str] = mapped_column(Text)
    pool_id: Mapped[str | None] = mapped_column(Text)
    observed_at: Mapped[str] = mapped_column(Text)
    source: Mapped[str] = mapped_column(Text)
    reason: Mapped[str] = mapped_column(Text)
    old_native_text: Mapped[str | None] = mapped_column(Text)
    new_native_text: Mapped[str | None] = mapped_column(Text)
    old_crd_json: Mapped[str | None] = mapped_column(Text)
    new_crd_json: Mapped[str | None] = mapped_column(Text)
    crd_debit_text: Mapped[str | None] = mapped_column(Text)
    native_debit_text: Mapped[str | None] = mapped_column(Text)
    actual_usd_text: Mapped[str | None] = mapped_column(Text)
    confidence: Mapped[str] = mapped_column(Text)
    local_attempt_id: Mapped[str | None] = mapped_column(Text)
    detail_json: Mapped[str | None] = mapped_column(Text)


def _attribution_foreign_keys(table: str) -> tuple[ForeignKeyConstraint, ...]:
    """Return the consumer-attribution keys an admission or rate attempt declares.

    ``project_id`` names the project whose execution consumed the shared
    capacity; it is never an owner, so every key falls back to ``NULL`` when
    the referenced row is removed and the capacity record survives.
    """

    targets = (
        ("project_id", "projects.id"),
        ("credential_id", "provider_credentials.id"),
        ("binding_id", "project_provider_bindings.id"),
        ("upstream_pool_id", "upstream_quota_pools.id"),
    )
    return tuple(
        ForeignKeyConstraint([column], [target], name=f"{table}_{column}_fkey", ondelete="SET NULL")
        for column, target in targets
    )


def _actor_type_check(table: str) -> CheckConstraint:
    """Return the actor-class constraint revision 0002 declares on ``table``."""

    return CheckConstraint(
        "actor_type IN ('human', 'project_api_key')", name=f"{table}_actor_type_allowed"
    )


class LimitAdmissionRow(Base):
    """Durable reservation that finalizes or releases exactly once."""

    __tablename__ = "provider_limit_admissions"
    __table_args__ = (
        *_attribution_foreign_keys("provider_limit_admissions"),
        _actor_type_check("provider_limit_admissions"),
        Index("provider_limit_admissions_created_at", "created_at"),
        Index("provider_limit_admissions_upstream_pool_state", "upstream_pool_id", "state"),
        Index(
            "provider_limit_admissions_active_strict",
            "upstream_pool_id",
            "project_id",
            sqlite_where=text(
                "((state = 'reserved' AND "
                "coalesce(json_extract(rate_reservations_json, '$.dispatch_completed'), 0) = 0) "
                "OR (state = 'finalized' AND "
                "json_extract(rate_reservations_json, '$.outcome') = 'uncertain')) "
                "AND json_extract(rate_reservations_json, '$.kind') = 'strict'"
            ),
        ),
        Index(
            "provider_limit_admissions_pool_reserved",
            "pool_id",
            sqlite_where=text("state = 'reserved'"),
        ),
    )

    attempt_id: Mapped[str] = mapped_column(Text, primary_key=True, nullable=True)
    provider: Mapped[str] = mapped_column(Text)
    operation: Mapped[str] = mapped_column(Text)
    auth_mode: Mapped[str] = mapped_column(Text)
    pool_id: Mapped[str | None] = mapped_column(Text)
    grant_window_start: Mapped[str | None] = mapped_column(Text)
    reserved_crd_text: Mapped[str] = mapped_column(Text)
    reserved_native_text: Mapped[str | None] = mapped_column(Text)
    state: Mapped[str] = mapped_column(Text)
    created_at: Mapped[str] = mapped_column(Text)
    expires_at: Mapped[str] = mapped_column(Text)
    rate_reservations_json: Mapped[str | None] = mapped_column(Text)
    local_only: Mapped[int] = mapped_column(Integer)
    project_id: Mapped[str | None] = mapped_column(CHAR(36))
    credential_id: Mapped[str | None] = mapped_column(CHAR(36))
    binding_id: Mapped[str | None] = mapped_column(CHAR(36))
    upstream_pool_id: Mapped[str | None] = mapped_column(CHAR(36))
    request_id: Mapped[str | None] = mapped_column(Text)
    # The verified actor (revision 0002): required, constrained to the two
    # principal classes, and deliberately without a foreign key.
    actor_type: Mapped[str] = mapped_column(Text, nullable=False)
    actor_id: Mapped[str] = mapped_column(CHAR(36), nullable=False)


class RateWindowObservationRow(Base):
    """Newest durable observation of one rate bucket and window."""

    __tablename__ = "provider_rate_observations"

    bucket_id: Mapped[str] = mapped_column(Text, primary_key=True, nullable=True)
    provider: Mapped[str] = mapped_column(Text, primary_key=True, nullable=True)
    auth_mode: Mapped[str] = mapped_column(Text, primary_key=True, nullable=True)
    window: Mapped[str] = mapped_column(Text, primary_key=True, nullable=True)
    unit: Mapped[str] = mapped_column(Text, primary_key=True, nullable=True)
    operation: Mapped[str | None] = mapped_column(Text)
    limit_text: Mapped[str | None] = mapped_column(Text)
    remaining_text: Mapped[str | None] = mapped_column(Text)
    reset_at: Mapped[str | None] = mapped_column(Text)
    observed_at: Mapped[str] = mapped_column(Text)
    source: Mapped[str] = mapped_column(Text)
    confidence: Mapped[str] = mapped_column(Text)
    stale: Mapped[int] = mapped_column(Integer)


class RateAttemptRow(Base):
    """One consumed rate unit, expiring by its own age or the vendor reset."""

    __tablename__ = "provider_rate_attempts"
    __table_args__ = (
        *_attribution_foreign_keys("provider_rate_attempts"),
        _actor_type_check("provider_rate_attempts"),
        Index("provider_rate_attempts_bucket_attempted", "bucket_id", "attempted_at"),
        Index("provider_rate_attempts_expires_at", "expires_at"),
        Index("provider_rate_attempts_upstream_pool_attempted", "upstream_pool_id", "attempted_at"),
    )

    attempt_id: Mapped[str] = mapped_column(Text, primary_key=True, nullable=True)
    bucket_id: Mapped[str] = mapped_column(Text, primary_key=True, nullable=True)
    provider: Mapped[str] = mapped_column(Text)
    auth_mode: Mapped[str] = mapped_column(Text)
    operation: Mapped[str | None] = mapped_column(Text)
    window: Mapped[str] = mapped_column(Text)
    unit: Mapped[str] = mapped_column(Text)
    units_text: Mapped[str] = mapped_column(Text)
    attempted_at: Mapped[str] = mapped_column(Text)
    expires_at: Mapped[str] = mapped_column(Text)
    project_id: Mapped[str | None] = mapped_column(CHAR(36))
    credential_id: Mapped[str | None] = mapped_column(CHAR(36))
    binding_id: Mapped[str | None] = mapped_column(CHAR(36))
    upstream_pool_id: Mapped[str | None] = mapped_column(CHAR(36))
    request_id: Mapped[str | None] = mapped_column(Text)
    # The verified actor (revision 0002): required, constrained to the two
    # principal classes, and deliberately without a foreign key.
    actor_type: Mapped[str] = mapped_column(Text, nullable=False)
    actor_id: Mapped[str] = mapped_column(CHAR(36), nullable=False)
