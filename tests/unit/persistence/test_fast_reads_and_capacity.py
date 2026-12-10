"""Unit tests for single-hop fast reads, latency indexes, and atomic capacity transactions."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import pytest
from tests.fixtures.api_keys import key_for_account
from tests.fixtures.execution import seed_execution_project
from tests.fixtures.latency import seed_latency_pools

from polyweb.configuration.config import get_settings
from polyweb.infrastructure.encrypted_store import EncryptedDbSecretStore, load_secret_codec
from polyweb.models.contracts import (
    HealthStatus,
    ProviderHealth,
    UnitKind,
    UsageEvent,
    UsageOperation,
    UsageStatus,
)
from polyweb.models.credentials import CredentialOperation
from polyweb.models.observability import ExecutionAttribution
from polyweb.models.projects import (
    API_KEY_SCOPES,
    DEFAULT_INSTALLATION_ACCOUNT_ID,
    ProjectApiKeyPrincipal,
    ProjectStatus,
)
from polyweb.models.provider_limits import (
    AuthMode,
    LimitAdmission,
    LimitDebit,
    LimitOperation,
)
from polyweb.models.settings import SETTINGS_NAMESPACE
from polyweb.persistence.fast_capacity import (
    LegCheckSpec,
    NativeCapacitySpec,
    NativePrecheckInputs,
    NativePrecheckResult,
    PreDispatchRejection,
    PreDispatchRequest,
    SettleSuccessRequest,
    UsageWriteSpec,
    pre_dispatch_sync,
    settle_success_sync,
)
from polyweb.persistence.fast_reads import (
    _read_pool_placement_and_cap_sync,
    read_api_key_auth_sync,
    read_api_key_boundary_sync,
    read_execution_plan_sync,
    read_health_batch_sync,
    read_project_context_sync,
)
from polyweb.persistence.storage import SQLiteRepository
from polyweb.services.api_keys import ApiKeyService
from polyweb.services.provider_runtime import initialize_provider_configs


async def test_migration_0010_latency_indexes_used_by_sqlite_planner(tmp_path: Path) -> None:
    repo = await SQLiteRepository.open(tmp_path / "indexes.db")
    try:
        assert repo.fast is not None

        def _plans(conn: sqlite3.Connection) -> dict[str, str]:
            queries = {
                "health": (
                    "SELECT id, provider, status, checked_at, message FROM provider_health "
                    "WHERE provider = 'exa' AND credential_id = 'c1' "
                    "ORDER BY checked_at DESC, id DESC LIMIT 1"
                ),
                "quota": (
                    "SELECT id FROM quota_snapshots "
                    "WHERE provider = 'exa' AND pool_id = 'p1' "
                    "ORDER BY observed_at DESC, id DESC LIMIT 1"
                ),
                "reserved": (
                    "SELECT reserved_native_text FROM provider_limit_admissions "
                    "WHERE pool_id = 'exa:keyed:account' AND state = 'reserved'"
                ),
                "rate": (
                    "SELECT SUM(CAST(units_text AS NUMERIC)) FROM provider_rate_attempts "
                    "WHERE bucket_id = 'b1' AND attempted_at >= '2026-01-01T00:00:00'"
                ),
                "strict": (
                    "SELECT attempt_id FROM provider_limit_admissions "
                    "WHERE upstream_pool_id = 'up1' AND project_id = 'p1' "
                    "AND ((state = 'reserved' AND "
                    "coalesce(json_extract(rate_reservations_json, "
                    "'$.dispatch_completed'), 0) = 0) "
                    "OR (state = 'finalized' AND "
                    "json_extract(rate_reservations_json, '$.outcome') = 'uncertain')) "
                    "AND json_extract(rate_reservations_json, '$.kind') = 'strict'"
                ),
            }
            return {
                name: " | ".join(
                    str(row["detail"])
                    for row in conn.execute(f"EXPLAIN QUERY PLAN {sql}").fetchall()
                )
                for name, sql in queries.items()
            }

        plans = await repo.fast.read(_plans)
        assert "provider_health_provider_cred_checked" in plans["health"]
        assert "quota_snapshots_pool_observed_at" in plans["quota"]
        assert "provider_limit_admissions_pool_reserved" in plans["reserved"]
        assert "provider_rate_attempts_bucket_attempted" in plans["rate"]
        assert "provider_limit_admissions_active_strict" in plans["strict"]
    finally:
        await repo.close()


async def test_fast_reads_live_truth_and_revocation_visibility(tmp_path: Path) -> None:
    repo = await SQLiteRepository.open(tmp_path / "fast_reads.db")
    try:
        assert repo.fast is not None
        await initialize_provider_configs(repo)
        store = EncryptedDbSecretStore(repo, load_secret_codec(get_settings()))
        project = await seed_execution_project(repo)
        await seed_latency_pools(
            repo,
            project_id=project.project_id,
            actor_id=project.actor_id,
            store=store,
            providers=("exa", "tavily"),
            secrets={},
        )
        key = await key_for_account(repo, project.actor_id, project.project_id)
        principal = ProjectApiKeyPrincipal(
            api_key_id=key.api_key_id,
            project_id=key.project_id,
            scopes=API_KEY_SCOPES,
        )
        now = datetime.now(UTC)

        # Auth + boundary + plan with single-leg prefetch all succeed live.
        stored, reachable = await repo.fast.read(
            lambda conn: read_api_key_auth_sync(
                conn, prefix=key.prefix, account_id=DEFAULT_INSTALLATION_ACCOUNT_ID
            )
        )
        assert stored is not None and stored.id == key.api_key_id and reachable is True

        boundary = await repo.fast.read(
            lambda conn: read_api_key_boundary_sync(
                conn,
                account_id=DEFAULT_INSTALLATION_ACCOUNT_ID,
                principal=principal,
                requested_project_id=key.project_id,
                with_policy=True,
                settings_namespace=SETTINGS_NAMESPACE,
                now=now,
            ),
            snapshot=True,
        )
        assert boundary.context is not None
        assert boundary.project_status is ProjectStatus.ACTIVE

        plan = await repo.fast.read(
            lambda conn: read_execution_plan_sync(
                conn,
                account_id=DEFAULT_INSTALLATION_ACCOUNT_ID,
                project_id=key.project_id,
                principal=principal,
                operation=CredentialOperation.SEARCH,
                provider_filter=frozenset({"exa"}),
                order_namespace="routing",
                prefetch_single_leg=True,
            ),
            snapshot=True,
            priority=True,
        )
        assert plan.context is not None
        assert len(plan.bindings) == 1
        assert plan.prefetched_leg is not None
        assert plan.prefetched_leg.credential is not None
        assert plan.prefetched_leg.credential.provider_type == "exa"
        assert plan.prefetched_leg.pool is not None
        assert plan.prefetched_leg.allocation is not None

        # Combined pool placement + cap query matches plan snapshot.
        cap, link, pool, alloc = await repo.fast.read(
            lambda conn: _read_pool_placement_and_cap_sync(
                conn,
                account_id=DEFAULT_INSTALLATION_ACCOUNT_ID,
                project_id=key.project_id,
                credential_id=plan.prefetched_leg.credential.id,  # type: ignore[union-attr]
                operation=CredentialOperation.SEARCH,
            )
        )
        assert cap == plan.project_max_concurrency
        assert link is not None and pool == plan.prefetched_leg.pool
        assert alloc == plan.prefetched_leg.allocation

        # Single-entry UNION ALL health query picks the newer of shared vs credential health.
        binding = plan.bindings[0]
        cred_id = plan.prefetched_leg.credential.id
        older = now - timedelta(seconds=10)
        await repo.record_health(
            ProviderHealth(provider="exa", status=HealthStatus.DEGRADED, checked_at=older),
            credential_id=cred_id,
        )
        await repo.record_health(
            ProviderHealth(provider="exa", status=HealthStatus.HEALTHY, checked_at=now)
        )
        health = await repo.fast.read(
            lambda conn: read_health_batch_sync(conn, [(binding.id, "exa", cred_id)])
        )
        assert health[binding.id].status is HealthStatus.HEALTHY

        # Revoking the key is immediately reflected with zero staleness.
        await ApiKeyService(repo).revoke(key.owner, key.project_id, key.api_key_id)
        revoked_ctx, revoked_status = await repo.fast.read(
            lambda conn: read_project_context_sync(
                conn,
                account_id=DEFAULT_INSTALLATION_ACCOUNT_ID,
                project_id=key.project_id,
                principal=principal,
                reverify_api_key=True,
                now=datetime.now(UTC),
            )
        )
        assert revoked_ctx is None and revoked_status is None
    finally:
        await repo.close()


async def test_pre_dispatch_atomic_rollback_and_settle_success_isolation(tmp_path: Path) -> None:
    repo = await SQLiteRepository.open(tmp_path / "capacity.db")
    try:
        assert repo.fast is not None
        await initialize_provider_configs(repo)
        store = EncryptedDbSecretStore(repo, load_secret_codec(get_settings()))
        project = await seed_execution_project(repo)
        await seed_latency_pools(
            repo,
            project_id=project.project_id,
            actor_id=project.actor_id,
            store=store,
            providers=("exa",),
            secrets={},
        )
        key = await key_for_account(repo, project.actor_id, project.project_id)
        principal = ProjectApiKeyPrincipal(
            api_key_id=key.api_key_id,
            project_id=key.project_id,
            scopes=API_KEY_SCOPES,
        )
        plan = await repo.fast.read(
            lambda conn: read_execution_plan_sync(
                conn,
                account_id=DEFAULT_INSTALLATION_ACCOUNT_ID,
                project_id=key.project_id,
                principal=principal,
                operation=CredentialOperation.SEARCH,
                provider_filter=frozenset({"exa"}),
                order_namespace="routing",
                prefetch_single_leg=True,
            ),
            snapshot=True,
        )
        assert plan.context is not None and plan.prefetched_leg is not None
        leg = plan.prefetched_leg
        assert leg.binding is not None and leg.credential is not None
        assert leg.secret_slot_name is not None
        expected_secret = store.decrypt_slot_values(leg.secret_slot_name, leg.runtime_settings)
        assert expected_secret is not None

        now = datetime.now(UTC)
        attribution = ExecutionAttribution(
            project_id=key.project_id,
            actor_type=principal.actor_type,
            actor_id=principal.actor_id,
        )
        attempt_id = uuid4().hex

        def _make_req(*, expire_after_reserve: bool, current_attempt: str) -> PreDispatchRequest:
            calls = [0]

            def _deadline_passed() -> bool:
                calls[0] += 1
                return expire_after_reserve and calls[0] >= 2

            def _eval(inputs: NativePrecheckInputs) -> NativePrecheckResult:
                adm = LimitAdmission(
                    attempt_id=current_attempt,
                    provider="exa",
                    operation=LimitOperation.SEARCH,
                    auth_mode=AuthMode.KEYED,
                    pool_id=None,
                    reserved_native=Decimal("1"),
                    reserved_crd=Decimal("0"),
                    created_at=inputs.now,
                    expires_at=inputs.now + timedelta(seconds=60),
                    project_id=key.project_id,
                    credential_id=leg.credential.id,  # type: ignore[union-attr]
                    binding_id=leg.binding.id,  # type: ignore[union-attr]
                    upstream_pool_id=leg.pool.id if leg.pool else None,
                    actor_type=principal.actor_type,
                    actor_id=principal.actor_id,
                )
                return NativePrecheckResult(admission=adm)

            return PreDispatchRequest(
                attempt_id=current_attempt,
                provider="exa",
                operation=LimitOperation.SEARCH,
                auth_mode=AuthMode.KEYED,
                leg_check=LegCheckSpec(
                    account_id=DEFAULT_INSTALLATION_ACCOUNT_ID,
                    context=plan.context,  # type: ignore[arg-type]
                    expected_attribution=attribution,
                    binding=leg.binding,  # type: ignore[arg-type]
                    operation=CredentialOperation.SEARCH,
                    provider="exa",
                    credential_id=leg.credential.id,  # type: ignore[union-attr]
                    expected_generation=leg.credential.generation,  # type: ignore[union-attr]
                    expected_auth_mode=leg.credential.auth_mode,  # type: ignore[union-attr]
                    expected_token_generation=leg.oauth_token_generation,
                    expected_secret=expected_secret,
                    expected_pool=leg.pool,
                    expected_allocation=leg.allocation,
                    expected_config_raw=leg.runtime_settings.get("provider.exa"),
                    decide_allowed=lambda _ctx: True,
                    decrypt_slot=store.decrypt_slot_values,
                    deadline_passed=_deadline_passed,
                ),
                native_spec=NativeCapacitySpec(
                    provider="exa",
                    operation=LimitOperation.SEARCH,
                    auth_mode=AuthMode.KEYED,
                    scoped_pool_id=None,
                    base_pool_id=None,
                    default_native_unit=UnitKind.REQUEST,
                    scoped_daily_pool_id=None,
                    base_daily_pool_id=None,
                    rate_windows=(),
                    evaluate=_eval,
                ),
                strict_spec=None,
                budget_spec=None,
                dispatch_spec=None,
                clock=lambda: now,
            )

        # Late deadline expiry inside pre_dispatch_sync rolls back the admission row atomically.
        with pytest.raises(PreDispatchRejection) as exc_info:
            await repo.fast.write_tx(
                lambda conn: pre_dispatch_sync(
                    conn, _make_req(expire_after_reserve=True, current_attempt=uuid4().hex)
                )
            )
        assert exc_info.value.kind == "queue_expired"
        admitted_count = await repo.fast.read(
            lambda conn: int(
                conn.execute("SELECT COUNT(*) FROM provider_limit_admissions").fetchone()[0]
            )
        )
        assert admitted_count == 0

        # Valid pre_dispatch_sync commits admission; settle_success_sync finalizes and writes usage.
        outcome = await repo.fast.write_tx(
            lambda conn: pre_dispatch_sync(
                conn, _make_req(expire_after_reserve=False, current_attempt=attempt_id)
            )
        )
        assert outcome.admission is not None and outcome.denial is None

        await repo.fast.write_tx(
            lambda conn: settle_success_sync(
                conn,
                SettleSuccessRequest(
                    now=now,
                    debit=LimitDebit(
                        attempt_id=attempt_id,
                        provider="exa",
                        operation=LimitOperation.SEARCH,
                        auth_mode=AuthMode.KEYED,
                        pool_id=None,
                        outcome="success",
                        native_units=Decimal("1"),
                        successful_urls=0,
                        crd_debit=Decimal("0"),
                        reason="completed",
                        audit_source="local",
                    ),
                    strict_attempt_id=None,
                    budget_settle=None,
                    dispatch_project_id=None,
                    dispatch_attempt_id=None,
                    usage=UsageWriteSpec(
                        event=UsageEvent(
                            provider="exa",
                            operation=UsageOperation.SEARCH,
                            units=Decimal("1"),
                            observed_at=now,
                            latency_ms=3,
                            status=UsageStatus.SUCCESS,
                            unit_kind=UnitKind.REQUEST,
                        ),
                        attribution=attribution,
                        trace_id=None,
                        binding=None,
                        cost=None,
                    ),
                    health=ProviderHealth(
                        provider="exa",
                        status=HealthStatus.HEALTHY,
                        checked_at=now,
                    ),
                    health_credential_id=leg.credential.id,
                ),
            )
        )

        state, usage_rows = await repo.fast.read(
            lambda conn: (
                conn.execute(
                    "SELECT state FROM provider_limit_admissions WHERE attempt_id = ?",
                    (attempt_id,),
                ).fetchone()[0],
                int(conn.execute("SELECT COUNT(*) FROM usage_events").fetchone()[0]),
            )
        )
        assert state == "finalized"
        assert usage_rows == 1
    finally:
        await repo.close()


async def test_budget_grants_sync_seeds_upserts_and_summarizes(tmp_path: Path) -> None:
    from polyweb.persistence.fast_capacity import _budget_grants_sync, _summary_from_grant_rows

    repo = await SQLiteRepository.open(tmp_path / "grants.db")
    try:
        assert repo.fast is not None
        now = datetime(2026, 4, 15, 12, 0, tzinfo=UTC)

        # Without a provider_budgets row, both rows and summary are empty/None.
        empty_rows, empty_summary = await repo.fast.write_tx(
            lambda conn: _budget_grants_sync(conn, "exa", AuthMode.KEYED, now=now)
        )
        assert empty_rows == []
        assert empty_summary is None
        assert _summary_from_grant_rows("exa", AuthMode.KEYED, []) is None

        # Seed provider_budgets row -> _budget_grants_sync materializes both search & fetch grants.
        await repo.fast.write_tx(
            lambda conn: conn.execute(
                """
                INSERT INTO provider_budgets (
                    provider, auth_mode, period, search_crd_text, fetch_crd_text, version
                ) VALUES ('exa', 'keyed', 'month', '100', '50', 1)
                """
            )
        )
        rows, summary = await repo.fast.write_tx(
            lambda conn: _budget_grants_sync(conn, "exa", AuthMode.KEYED, now=now)
        )
        assert len(rows) == 2
        assert summary is not None
        assert summary.search_granted_crd == Decimal("100")
        assert summary.fetch_granted_crd == Decimal("50")
        assert summary.version == 1

        # Re-reading at same version hits the already-current fast branch without upserting.
        rows2, summary2 = await repo.fast.write_tx(
            lambda conn: _budget_grants_sync(conn, "exa", AuthMode.KEYED, now=now)
        )
        assert len(rows2) == 2 and summary2 is not None and summary2.version == 1

        # Bumping provider_budgets version refreshes existing grant rows cleanly.
        await repo.fast.write_tx(
            lambda conn: conn.execute(
                """
                UPDATE provider_budgets
                SET search_crd_text = '200', fetch_crd_text = '75', version = 2
                WHERE provider = 'exa' AND auth_mode = 'keyed'
                """
            )
        )
        rows3, summary3 = await repo.fast.write_tx(
            lambda conn: _budget_grants_sync(conn, "exa", AuthMode.KEYED, now=now)
        )
        assert len(rows3) == 2
        assert summary3 is not None
        assert summary3.search_granted_crd == Decimal("200")
        assert summary3.fetch_granted_crd == Decimal("75")
        assert summary3.version == 2
    finally:
        await repo.close()


async def test_sync_background_writers_cover_api_key_audit_and_dispatch_resolution(
    tmp_path: Path,
) -> None:
    from uuid import UUID

    from polyweb.models.observability import ActorType
    from polyweb.models.schema_enums import (
        AuditActorType,
        AuditCategory,
        AuditOutcome,
        DispatchState,
    )
    from polyweb.persistence.api_keys import record_api_key_use_sync
    from polyweb.persistence.audit import append_system_audit_event_sync
    from polyweb.persistence.execution_authority import (
        ExecutionAuthorityRepository,
        resolve_dispatch_sync,
    )

    repo = await SQLiteRepository.open(tmp_path / "bg-sync.db")
    try:
        assert repo.fast is not None
        store = EncryptedDbSecretStore(repo, load_secret_codec(get_settings()))
        project = await seed_execution_project(repo)
        await seed_latency_pools(
            repo,
            project_id=project.project_id,
            actor_id=project.actor_id,
            store=store,
            providers=("exa",),
            secrets={},
        )
        key = await key_for_account(repo, project.actor_id, project.project_id)
        now = datetime(2026, 4, 15, 12, 0, tzinfo=UTC)
        later = now + timedelta(minutes=2)

        assert await repo.fast.write_tx(
            lambda conn: record_api_key_use_sync(
                conn, project_id=key.project_id, api_key_id=key.api_key_id, used_at=later
            )
        )
        assert await repo.fast.write_tx(
            lambda conn: record_api_key_use_sync(
                conn, project_id=key.project_id, api_key_id=key.api_key_id, used_at=now
            )
        )
        stamped = await repo.fast.read(
            lambda conn: conn.execute(
                "SELECT last_used_at FROM project_api_keys WHERE id = ?", (str(key.api_key_id),)
            ).fetchone()[0]
        )
        assert stamped.startswith("2026-04-15T12:02:00")

        await repo.fast.write_tx(
            lambda conn: append_system_audit_event_sync(
                conn,
                account_id=DEFAULT_INSTALLATION_ACCOUNT_ID,
                category=AuditCategory.SECURITY,
                action="api_key.authentication_denied",
                actor_type=AuditActorType.PROJECT_API_KEY,
                actor_id=key.api_key_id,
                outcome=AuditOutcome.DENIED,
                target_type="api_key",
                target_id=key.prefix,
                detail={"reason": "revoked"},
                occurred_at=now,
            )
        )
        audit_count = await repo.fast.read(
            lambda conn: int(
                conn.execute(
                    "SELECT COUNT(*) FROM system_audit_events WHERE action = ?",
                    ("api_key.authentication_denied",),
                ).fetchone()[0]
            )
        )
        assert audit_count == 1

        pool_id = await repo.fast.read(
            lambda conn: UUID(
                str(conn.execute("SELECT id FROM upstream_quota_pools LIMIT 1").fetchone()[0])
            )
        )
        attempt_id = uuid4().hex
        async with repo.session() as session:
            auth_repo = ExecutionAuthorityRepository(session)
            lease = await auth_repo.acquire(
                authority_key="k",
                holder_id="h",
                now=now,
                ttl=timedelta(seconds=30),
                recovery=timedelta(seconds=5),
            )
            assert lease is not None
            recorded = await auth_repo.record_dispatch(
                authority_key="k",
                ledger_key="k",
                fencing_token=lease.fencing_token,
                attempt_id=attempt_id,
                request_id="req-1",
                project_id=key.project_id,
                pool_id=pool_id,
                operation=CredentialOperation.SEARCH,
                actor_type=ActorType.PROJECT_API_KEY,
                actor_id=key.api_key_id,
                now=now,
            )
            assert recorded
            await session.commit()

        with pytest.raises(ValueError, match="completed, failed, or uncertain"):
            await repo.fast.write_tx(
                lambda conn: resolve_dispatch_sync(
                    conn,
                    project_id=key.project_id,
                    attempt_id=attempt_id,
                    state=DispatchState.DISPATCHED,
                    now=now,
                )
            )

        assert await repo.fast.write_tx(
            lambda conn: resolve_dispatch_sync(
                conn,
                project_id=key.project_id,
                attempt_id=attempt_id,
                state=DispatchState.UNCERTAIN,
                now=now,
            )
        )
        row_u = await repo.fast.read(
            lambda conn: conn.execute(
                "SELECT state, resolved_at FROM execution_dispatches WHERE attempt_id = ?",
                (attempt_id,),
            ).fetchone()
        )
        assert (row_u[0], row_u[1]) == ("uncertain", None)

        assert await repo.fast.write_tx(
            lambda conn: resolve_dispatch_sync(
                conn,
                project_id=key.project_id,
                attempt_id=attempt_id,
                state=DispatchState.COMPLETED,
                now=later,
            )
        )
        row_c = await repo.fast.read(
            lambda conn: conn.execute(
                "SELECT state, resolved_at FROM execution_dispatches WHERE attempt_id = ?",
                (attempt_id,),
            ).fetchone()
        )
        assert row_c[0] == "completed" and row_c[1] is not None
    finally:
        await repo.close()
