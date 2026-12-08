"""Integration tests for PoolService.update_pool against real SQLite."""

from __future__ import annotations

import json
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select

from polyweb.models.credentials import CredentialOperation
from polyweb.models.providers import AllocationPut, PoolCreate, PoolUpdate, RateConstraint
from polyweb.models.schema_enums import PoolStatus, UpstreamScope
from polyweb.persistence.audit import SystemAuditEventRow
from polyweb.services.authorization import AuthorizationDenied
from polyweb.services.control_errors import ResourceConflict, ResourceNotFound
from polyweb.services.pools import (
    ALLOCATION_INFEASIBLE,
    POOL_CONFLICT,
    POOL_UPDATED,
    PoolService,
)
from tests.fixtures.alpha_fixtures import bootstrap_fresh_alpha
from tests.fixtures.auth import create_temp_user, temp_principal
from tests.fixtures.execution import seed_execution_project


async def _pool_audit_events(repository, pool_id: UUID) -> list[SystemAuditEventRow]:
    async with repository.session() as session:
        rows = await session.scalars(
            select(SystemAuditEventRow)
            .where(
                SystemAuditEventRow.target_type == "pool",
                SystemAuditEventRow.target_id == str(pool_id),
            )
            .order_by(SystemAuditEventRow.occurred_at, SystemAuditEventRow.id)
        )
        return list(rows)


@pytest.mark.asyncio
async def test_update_pool_authorization_and_missing_pool(tmp_path: Path) -> None:
    """Authorization runs before pool lookup, and unknown pools raise ResourceNotFound."""

    boot = await bootstrap_fresh_alpha(tmp_path / "pools-auth.db")
    try:
        admin = temp_principal(boot.admin_user)
        non_admin_row = await create_temp_user(
            boot.repository,
            "no-pools@example.test",
        )
        non_admin = temp_principal(non_admin_row)
        service = PoolService(boot.repository)
        pool = await service.create_pool(
            admin,
            PoolCreate(
                provider_type="tavily",
                upstream_scope=UpstreamScope.ACCOUNT,
                pool_key="auth-pool",
                label="Auth Pool",
            ),
        )

        # Unauthorized actor is denied on both existing and nonexistent pools.
        for target_id in (pool.id, uuid4()):
            with pytest.raises(AuthorizationDenied):
                await service.update_pool(non_admin, target_id, PoolUpdate(label="Denied"))

        # Authorized actor gets ResourceNotFound for missing pool or wrong account.
        with pytest.raises(ResourceNotFound):
            await service.update_pool(admin, uuid4(), PoolUpdate(label="Missing"))

        other_account = PoolService(boot.repository, account_id=uuid4())
        with pytest.raises(AuthorizationDenied):
            await other_account.update_pool(admin, pool.id, PoolUpdate(label="OtherAccount"))

        events = await _pool_audit_events(boot.repository, pool.id)
        assert [event.action for event in events] == ["pool.created"]
    finally:
        await boot.repository.close()


@pytest.mark.asyncio
async def test_update_pool_fields_unset_vs_explicit_none_and_audit(tmp_path: Path) -> None:
    """Partial updates preserve unset limits, clear explicit nulls, keep zero, and emit audits."""

    boot = await bootstrap_fresh_alpha(tmp_path / "pools-fields.db")
    try:
        admin = temp_principal(boot.admin_user)
        service = PoolService(boot.repository)
        initial_constraint = RateConstraint(algorithm="fixed_window", window_seconds=60, limit=100)
        pool = await service.create_pool(
            admin,
            PoolCreate(
                provider_type="tavily",
                upstream_scope=UpstreamScope.ACCOUNT,
                pool_key="fields-k1",
                label="Initial",
                constraints=[initial_constraint],
                max_concurrency=5,
                max_queued_requests=20,
            ),
        )

        # Omitted fields preserve existing limits, constraints, scope, key, and status.
        renamed = await service.update_pool(admin, pool.id, PoolUpdate(label="Renamed"))
        assert renamed.label == "Renamed"
        assert renamed.upstream_scope is UpstreamScope.ACCOUNT
        assert renamed.pool_key == "fields-k1"
        assert renamed.constraints == [initial_constraint]
        assert renamed.max_concurrency == 5
        assert renamed.max_queued_requests == 20
        assert renamed.status is PoolStatus.ACTIVE
        assert renamed.version == 2

        # Explicit None clears max_concurrency without touching max_queued_requests.
        cleared_concurrency = await service.update_pool(
            admin, pool.id, PoolUpdate(max_concurrency=None)
        )
        assert cleared_concurrency.max_concurrency is None
        assert cleared_concurrency.max_queued_requests == 20

        # Explicit None clears max_queued_requests without touching max_concurrency.
        cleared_queue = await service.update_pool(
            admin, pool.id, PoolUpdate(max_queued_requests=None)
        )
        assert cleared_queue.max_concurrency is None
        assert cleared_queue.max_queued_requests is None

        # Explicit 0 for max_queued_requests is preserved (not treated as falsy/unset).
        with_zero_queue = await service.update_pool(
            admin, pool.id, PoolUpdate(max_concurrency=3, max_queued_requests=0)
        )
        assert with_zero_queue.max_concurrency == 3
        assert with_zero_queue.max_queued_requests == 0

        # Updating scope, key, status, and emptying constraints preserves numeric limits.
        disabled = await service.update_pool(
            admin,
            pool.id,
            PoolUpdate(
                upstream_scope=UpstreamScope.CREDENTIAL,
                pool_key="fields-k2",
                status=PoolStatus.DISABLED,
                constraints=[],
            ),
        )
        assert disabled.upstream_scope is UpstreamScope.CREDENTIAL
        assert disabled.pool_key == "fields-k2"
        assert disabled.label == "Renamed"
        assert disabled.constraints == []
        assert disabled.max_concurrency == 3
        assert disabled.max_queued_requests == 0
        assert disabled.status is PoolStatus.DISABLED
        assert disabled.version == 6

        events = await _pool_audit_events(boot.repository, pool.id)
        updated_details = [
            json.loads(event.detail) for event in events if event.action == POOL_UPDATED
        ]
        assert len(updated_details) == 5
        assert {
            "provider_type": "tavily",
            "upstream_scope": "credential",
            "label": "Renamed",
            "status": "disabled",
            "constraint_count": 0,
        } in updated_details
        assert (
            updated_details.count(
                {
                    "provider_type": "tavily",
                    "upstream_scope": "account",
                    "label": "Renamed",
                    "status": "active",
                    "constraint_count": 1,
                }
            )
            == 4
        )
    finally:
        await boot.repository.close()


@pytest.mark.asyncio
async def test_update_pool_rejects_infeasible_tightening_and_conflict_atomically(
    tmp_path: Path,
) -> None:
    """Tightening below standing base rates or colliding pool_key rolls back with no audit."""

    boot = await bootstrap_fresh_alpha(tmp_path / "pools-feasible.db")
    try:
        admin = temp_principal(boot.admin_user)
        service = PoolService(boot.repository)
        first_project = await seed_execution_project(boot.repository, user_id=admin.id)
        second_project = await seed_execution_project(boot.repository, user_id=admin.id)

        initial = RateConstraint(algorithm="fixed_window", window_seconds=60, limit=120)
        pool = await service.create_pool(
            admin,
            PoolCreate(
                provider_type="tavily",
                upstream_scope=UpstreamScope.ACCOUNT,
                pool_key="cap-primary",
                label="Primary",
                constraints=[initial],
            ),
        )
        other = await service.create_pool(
            admin,
            PoolCreate(
                provider_type="tavily",
                upstream_scope=UpstreamScope.ACCOUNT,
                pool_key="cap-other",
                label="Other",
            ),
        )
        await service.put_allocation(
            admin,
            first_project.project_id,
            pool.id,
            CredentialOperation.SEARCH,
            AllocationPut(base_rate=60, rate_window_seconds=60),
        )
        await service.put_allocation(
            admin,
            second_project.project_id,
            pool.id,
            CredentialOperation.SEARCH,
            AllocationPut(base_rate=40, rate_window_seconds=60),
        )

        # Same-window sum (100/60s) rejects tightening to 99/60s.
        with pytest.raises(ResourceConflict) as same_window:
            await service.update_pool(
                admin,
                pool.id,
                PoolUpdate(
                    label="ShouldNotCommit",
                    constraints=[
                        RateConstraint(algorithm="fixed_window", window_seconds=60, limit=99)
                    ],
                ),
            )
        assert same_window.value.code == ALLOCATION_INFEASIBLE

        # Per-second envelope (100/60s = 5/3 req/s) rejects tightening to 1/1s.
        with pytest.raises(ResourceConflict) as per_second:
            await service.update_pool(
                admin,
                pool.id,
                PoolUpdate(
                    constraints=[
                        RateConstraint(algorithm="rolling_window", window_seconds=1, limit=1)
                    ],
                ),
            )
        assert per_second.value.code == ALLOCATION_INFEASIBLE

        # Colliding pool_key for the same provider raises POOL_CONFLICT.
        with pytest.raises(ResourceConflict) as conflict:
            await service.update_pool(
                admin,
                pool.id,
                PoolUpdate(pool_key=other.pool_key, label="Collision"),
            )
        assert conflict.value.code == POOL_CONFLICT

        # Failed updates left stored pool intact and wrote no POOL_UPDATED audit event.
        unchanged = await service.get_pool(admin, pool.id)
        assert unchanged.label == "Primary"
        assert unchanged.pool_key == "cap-primary"
        assert unchanged.constraints == [initial]
        assert unchanged.version == 1
        events = await _pool_audit_events(boot.repository, pool.id)
        assert [event.action for event in events] == ["pool.created"]

        # Exact boundary (sum == limit == 100/60s) succeeds and records one audit event.
        exact = RateConstraint(algorithm="fixed_window", window_seconds=60, limit=100)
        tightened = await service.update_pool(
            admin,
            pool.id,
            PoolUpdate(label="Tightened", constraints=[exact]),
        )
        assert tightened.label == "Tightened"
        assert tightened.constraints == [exact]
        assert tightened.version == 2
        events_after = await _pool_audit_events(boot.repository, pool.id)
        assert [event.action for event in events_after] == ["pool.created", POOL_UPDATED]
    finally:
        await boot.repository.close()
