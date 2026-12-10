"""Add partial and composite indexes for low-latency capacity and health reads."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0010_latency_indexes"
down_revision: str | None = "0009_usage_event_cost"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_ACTIVE_STRICT_WHERE = (
    "((state = 'reserved' AND "
    "coalesce(json_extract(rate_reservations_json, '$.dispatch_completed'), 0) = 0) "
    "OR (state = 'finalized' AND "
    "json_extract(rate_reservations_json, '$.outcome') = 'uncertain')) "
    "AND json_extract(rate_reservations_json, '$.kind') = 'strict'"
)


def upgrade() -> None:
    op.create_index(
        "provider_limit_admissions_active_strict",
        "provider_limit_admissions",
        ["upstream_pool_id", "project_id"],
        unique=False,
        sqlite_where=sa.text(_ACTIVE_STRICT_WHERE),
    )
    op.create_index(
        "provider_limit_admissions_pool_reserved",
        "provider_limit_admissions",
        ["pool_id"],
        unique=False,
        sqlite_where=sa.text("state = 'reserved'"),
    )
    op.create_index(
        "provider_health_provider_cred_checked",
        "provider_health",
        ["provider", "credential_id", "checked_at", "id"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("provider_health_provider_cred_checked", table_name="provider_health")
    op.drop_index("provider_limit_admissions_pool_reserved", table_name="provider_limit_admissions")
    op.drop_index("provider_limit_admissions_active_strict", table_name="provider_limit_admissions")
