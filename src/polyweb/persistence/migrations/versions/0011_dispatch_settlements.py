"""Add durable dispatch_settlements and provider_route_suspensions tables."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0011_dispatch_settlements"
down_revision: str | None = "0010_latency_indexes"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "dispatch_settlements",
        sa.Column("attempt_id", sa.Text(), nullable=False),
        sa.Column("provider", sa.String(length=32), nullable=False),
        sa.Column("operation", sa.String(length=16), nullable=False),
        sa.Column("auth_mode", sa.String(length=16), nullable=False),
        sa.Column("route_id", sa.String(length=128), nullable=True),
        sa.Column("project_id", sa.CHAR(length=36), nullable=True),
        sa.Column("credential_id", sa.CHAR(length=36), nullable=True),
        sa.Column("binding_id", sa.CHAR(length=36), nullable=True),
        sa.Column("upstream_pool_id", sa.CHAR(length=36), nullable=True),
        sa.Column("native_pool_id", sa.Text(), nullable=True),
        sa.Column("grant_window_start", sa.Text(), nullable=True),
        sa.Column("key_pool_id", sa.CHAR(length=36), nullable=True),
        sa.Column("budget_window_start", sa.String(length=10), nullable=True),
        sa.Column("reserved_native_text", sa.Text(), nullable=True),
        sa.Column("reserved_crd_text", sa.Text(), nullable=False, server_default="0"),
        sa.Column("reserved_micros", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("sync_generation", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("state", sa.String(length=16), nullable=False),
        sa.Column("actual_native_text", sa.Text(), nullable=True),
        sa.Column("actual_crd_text", sa.Text(), nullable=True),
        sa.Column("actual_micros", sa.BigInteger(), nullable=True),
        sa.Column("evidence_source", sa.String(length=32), nullable=True),
        sa.Column("reason", sa.String(length=64), nullable=True),
        sa.Column("overcharge_detected", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.Text(), nullable=False),
        sa.Column("updated_at", sa.Text(), nullable=False),
        sa.Column("settled_at", sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint("attempt_id", name="dispatch_settlements_pkey"),
        sa.ForeignKeyConstraint(
            ["project_id"],
            ["projects.id"],
            name="dispatch_settlements_project_id_fkey",
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["credential_id"],
            ["provider_credentials.id"],
            name="dispatch_settlements_credential_id_fkey",
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["binding_id"],
            ["project_provider_bindings.id"],
            name="dispatch_settlements_binding_id_fkey",
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["upstream_pool_id"],
            ["upstream_quota_pools.id"],
            name="dispatch_settlements_upstream_pool_id_fkey",
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["key_pool_id"],
            ["key_pools.id"],
            name="dispatch_settlements_key_pool_id_fkey",
            ondelete="SET NULL",
        ),
        sa.CheckConstraint(
            "state IN ('reserved', 'pending', 'settled', 'released')",
            name="dispatch_settlements_state_allowed",
        ),
        sa.CheckConstraint(
            "reserved_micros >= 0",
            name="dispatch_settlements_reserved_micros_nonnegative",
        ),
        sa.CheckConstraint(
            "actual_micros IS NULL OR actual_micros >= 0",
            name="dispatch_settlements_actual_micros_nonnegative",
        ),
        sa.CheckConstraint(
            "overcharge_detected IN (0, 1)",
            name="dispatch_settlements_overcharge_flag",
        ),
    )
    op.create_index(
        "dispatch_settlements_provider_state",
        "dispatch_settlements",
        ["provider", "state", "created_at"],
        unique=False,
    )
    op.create_index(
        "dispatch_settlements_pool_state",
        "dispatch_settlements",
        ["native_pool_id", "state"],
        unique=False,
    )
    op.create_index(
        "dispatch_settlements_project_created",
        "dispatch_settlements",
        ["project_id", "created_at"],
        unique=False,
    )

    op.create_table(
        "provider_route_suspensions",
        sa.Column("provider", sa.String(length=32), nullable=False),
        sa.Column("route_id", sa.String(length=128), nullable=False),
        sa.Column("reason", sa.String(length=64), nullable=False),
        sa.Column("attempt_id", sa.Text(), nullable=True),
        sa.Column("reserved_native_text", sa.Text(), nullable=True),
        sa.Column("actual_native_text", sa.Text(), nullable=True),
        sa.Column("suspended_at", sa.Text(), nullable=False),
        sa.Column("cleared_at", sa.Text(), nullable=True),
        sa.Column("cleared_by", sa.CHAR(length=36), nullable=True),
        sa.PrimaryKeyConstraint("provider", "route_id", name="provider_route_suspensions_pkey"),
    )
    op.create_index(
        "provider_route_suspensions_active",
        "provider_route_suspensions",
        ["provider", "cleared_at"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("provider_route_suspensions_active", table_name="provider_route_suspensions")
    op.drop_table("provider_route_suspensions")
    op.drop_index("dispatch_settlements_project_created", table_name="dispatch_settlements")
    op.drop_index("dispatch_settlements_pool_state", table_name="dispatch_settlements")
    op.drop_index("dispatch_settlements_provider_state", table_name="dispatch_settlements")
    op.drop_table("dispatch_settlements")
