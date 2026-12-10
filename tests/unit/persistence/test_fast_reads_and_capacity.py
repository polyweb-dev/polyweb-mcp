"""Unit tests for single-hop fast reads, latency indexes, and atomic capacity transactions."""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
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


async def _setup_fast_execution_fixture(
    tmp_path: Path, name: str
) -> tuple[SQLiteRepository, Any, Any, Any, Any, Any, Any]:
    """Build a real file-backed ExecutionService with pooled budget, strict caps, and authority."""

    from polyweb.models.contracts import SearchRequest, UsageOperation
    from polyweb.services.execution import ExecutionService, _AttemptSeam
    from polyweb.services.execution_authority import ExecutionAuthority
    from polyweb.services.provider_limits import ProviderLimitsService

    db_path = tmp_path / f"{name}.db"
    repo = await SQLiteRepository.open(db_path)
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
        secrets={"exa": "test-exa-secret"},
    )
    # Enable vault-pool dollar budget, strict pool concurrency, and borrowed fair-queue dispatch,
    # plus a native grant balance so native + strict + budget + dispatch rows are all exercised.
    await repo.fast.write_tx(
        lambda conn: (
            conn.execute(
                "UPDATE key_pools SET budget_limit = 100000000, budget_window_seconds = 2592000"
            ),
            conn.execute(
                "UPDATE project_pool_allocations "
                "SET borrow_enabled = 1, base_rate = 10, max_rate = 20, max_concurrency = 2"
            ),
            conn.execute(
                """
                INSERT INTO provider_budgets (
                    provider, auth_mode, period, search_crd_text, fetch_crd_text, version
                ) VALUES ('exa', 'keyed', 'month', '100', '50', 1)
                """
            ),
        )
    )
    key = await key_for_account(repo, project.actor_id, project.project_id)
    principal = ProjectApiKeyPrincipal(
        api_key_id=key.api_key_id,
        project_id=key.project_id,
        scopes=API_KEY_SCOPES,
    )
    limits = ProviderLimitsService(repo.limits)
    await limits.initialize()
    authority = ExecutionAuthority(repo)
    service = ExecutionService(
        repository=repo,
        secret_store=store,
        limits=limits,
        authority=authority,
    )
    context = await repo.fast.read(
        lambda conn: read_project_context_sync(
            conn,
            account_id=DEFAULT_INSTALLATION_ACCOUNT_ID,
            project_id=key.project_id,
            principal=principal,
            reverify_api_key=True,
            now=datetime.now(UTC),
        )[0]
    )
    assert context is not None
    request = SearchRequest(project_id=key.project_id, query="cancel-and-drift-probe")
    _policy, live_ctx, project_cap, candidates = await service._ranked_candidates_fast(
        context, request, UsageOperation.SEARCH
    )
    assert candidates
    cand = candidates[0]
    leg = await service._resolve_binding(
        live_ctx,
        cand.binding,
        CredentialOperation.SEARCH,
        providers=None,
        project_max_concurrency=project_cap,
        prefetched_leg=cand.prefetched_leg,
    )
    assert leg is not None
    attribution = ExecutionAttribution(
        project_id=key.project_id,
        actor_type=principal.actor_type,
        actor_id=principal.actor_id,
    )
    seam = _AttemptSeam(service, leg, request, UsageOperation.SEARCH, attribution, deadline=None)
    return repo, service, authority, limits, leg, seam, db_path


async def test_cancelled_fast_pre_dispatch_releases_capacity_and_finishes_grant_once(
    tmp_path: Path,
) -> None:
    """Cancelling while the writer thread is blocked in pre_dispatch_sync must leak nothing."""

    import time

    from polyweb.services.execution_authority import DispatchGrant

    repo, service, authority, _limits, leg, seam, db_path = await _setup_fast_execution_fixture(
        tmp_path, "cancel-predispatch"
    )
    ext = sqlite3.connect(db_path, isolation_level=None)
    try:
        assert repo.fast is not None
        assert seam._pool_id is not None
        # Acquire the authority lease before blocking SQLite so pre_dispatch_sync itself blocks.
        await authority.ensure_borrowed(seam._pool_id)

        finish_calls = 0

        def _on_finished() -> None:
            nonlocal finish_calls
            finish_calls += 1

        grant = DispatchGrant(base=True, queue_wait_ms=0, on_finished=_on_finished)

        # Hold SQLite's write lock externally so write_tx hands pre_dispatch_sync to the writer.
        ext.execute("BEGIN IMMEDIATE")
        dispatch_task = asyncio.create_task(seam._dispatch_current(leg, grant))

        # Wait deterministically until the writer thread dequeued the job and holds _write_lock.
        deadline = time.monotonic() + 5.0
        while not (
            repo.fast._writer and repo.fast._write_queue.empty() and repo.fast._write_lock.locked()
        ):
            assert time.monotonic() < deadline, "writer thread never dequeued pre_dispatch_sync"
            await asyncio.sleep(0.005)

        dispatch_task.cancel()
        await asyncio.sleep(0)
        # Release the external lock so the writer commits pre_dispatch_sync.
        ext.execute("ROLLBACK")

        with pytest.raises(asyncio.CancelledError):
            await dispatch_task

        # Ensure any still-running background writer commit has settled before asserting DB state.
        settle_deadline = time.monotonic() + 5.0
        while repo.fast._write_lock.locked():
            assert time.monotonic() < settle_deadline, "writer thread never finished blocked tx"
            await asyncio.sleep(0.005)

        reserved_admissions = await repo.fast.read(
            lambda conn: int(
                conn.execute(
                    "SELECT COUNT(*) FROM provider_limit_admissions WHERE state = 'reserved'"
                ).fetchone()[0]
            )
        )
        budget_spent = await repo.fast.read(
            lambda conn: int(
                conn.execute(
                    "SELECT COALESCE(SUM(spent_micros), 0) FROM pool_budget_usage"
                ).fetchone()[0]
            )
        )
        grant_reserved = await repo.fast.read(
            lambda conn: [
                Decimal(str(r[0]))
                for r in conn.execute(
                    "SELECT reserved_crd_text FROM provider_crd_grants"
                ).fetchall()
            ]
        )
        dispatch_states = await repo.fast.read(
            lambda conn: [
                str(r[0]) for r in conn.execute("SELECT state FROM execution_dispatches").fetchall()
            ]
        )
        rate_rows = await repo.fast.read(
            lambda conn: int(
                conn.execute("SELECT COUNT(*) FROM provider_rate_attempts").fetchone()[0]
            )
        )
        assert reserved_admissions == 0
        assert budget_spent == 0
        assert all(val == Decimal("0") for val in grant_reserved)
        assert dispatch_states == ["failed"]
        assert rate_rows == 0
        assert finish_calls == 1
    finally:
        if ext.in_transaction:
            ext.execute("ROLLBACK")
        ext.close()
        leg.lease.release()
        await service.aclose()
        await authority.aclose()
        await repo.close()


async def test_cancelled_fast_settle_waits_for_commit_before_finishing_grant(
    tmp_path: Path,
) -> None:
    """Cancelling during fast settle must keep the concurrency slot until the commit finishes."""

    import time

    from polyweb.models.contracts import SearchResponse, SearchResult, UsageOperation
    from polyweb.services.execution_authority import DispatchGrant
    from polyweb.services.monitoring import (
        AttemptBinding,
        _CapacityCharger,
        _DispatchSend,
        _try_fast_settle_success,
    )

    repo, service, authority, limits, leg, seam, db_path = await _setup_fast_execution_fixture(
        tmp_path, "cancel-settle"
    )
    ext = sqlite3.connect(db_path, isolation_level=None)
    try:
        assert repo.fast is not None
        assert seam._pool_id is not None
        await authority.ensure_borrowed(seam._pool_id)

        finish_events: list[tuple[bool, str | None]] = []

        def _on_finished() -> None:
            # Inspect durable DB state at the exact instant finish() releases the slot.
            probe = sqlite3.connect(db_path)
            try:
                row = probe.execute(
                    "SELECT state FROM provider_limit_admissions WHERE attempt_id = ?",
                    (attempt_id,),
                ).fetchone()
                finish_events.append((True, None if row is None else str(row[0])))
            finally:
                probe.close()

        grant = DispatchGrant(base=True, queue_wait_ms=0, on_finished=_on_finished)
        reservation = await seam._dispatch_current(leg, grant)
        attempt_id = str(reservation.attempt_id)

        charger = _CapacityCharger(
            reserve=lambda: asyncio.sleep(0),
            settle=None,
            release=None,
            limits=limits,
            request=seam._request,
        )
        send = _DispatchSend(reservation)
        send.started = True
        send.outcome = "success"
        charger._sends.append(send)

        response = SearchResponse(
            provider="exa",
            query="cancel-and-drift-probe",
            results=[SearchResult(title="r", url="https://example.com", snippet="s")],
        )
        binding = AttemptBinding(
            credential_id=leg.credential.credential_id,
            binding_id=leg.binding.id,
            pool_id=leg.pool.id if leg.pool else None,
        )

        # Hold SQLite's write lock so settle_success_sync falls back to the writer thread.
        ext.execute("BEGIN IMMEDIATE")
        settle_task = asyncio.create_task(
            _try_fast_settle_success(
                repository=repo,
                adapter=leg.adapter,
                charger=charger,
                limits=limits,
                response=response,
                request=seam._request,
                operation=UsageOperation.SEARCH,
                attribution=seam._attribution,
                binding=binding,
                latency_ms=5,
                credential_id=leg.credential.credential_id,
                upstream_pool_id=leg.pool.id if leg.pool else None,
                fast_resolve_dispatch=True,
            )
        )

        deadline = time.monotonic() + 5.0
        while not (
            repo.fast._writer and repo.fast._write_queue.empty() and repo.fast._write_lock.locked()
        ):
            assert time.monotonic() < deadline, "writer thread never dequeued settle_success_sync"
            await asyncio.sleep(0.005)

        settle_task.cancel()
        # Yield multiple turns while the blocker STILL prevents settle_success_sync from committing.
        for _ in range(5):
            await asyncio.sleep(0.01)

        assert finish_events == [], "grant.finish() ran BEFORE settle_success_sync committed!"

        ext.execute("ROLLBACK")
        with pytest.raises(asyncio.CancelledError):
            await settle_task

        assert finish_events == [(True, "finalized")]
        assert send.finalized is True
        assert send.resolved is True
    finally:
        if ext.in_transaction:
            ext.execute("ROLLBACK")
        ext.close()
        leg.lease.release()
        await service.aclose()
        await authority.aclose()
        await repo.close()


async def test_fast_dispatch_rejects_stale_leg_after_provider_config_change_and_cache_refresh(
    tmp_path: Path,
) -> None:
    """Refreshing the global config cache after an operator change must not hide leg drift."""

    from polyweb.configuration.provider_config import ProviderConfigUpdate, ProviderName
    from polyweb.models.execution_failures import ExecutionBindingMissing
    from polyweb.services.execution_authority import DispatchGrant
    from polyweb.services.provider_runtime import effective_config_for_name, patch_provider_config

    repo, service, authority, _limits, leg, seam, _db_path = await _setup_fast_execution_fixture(
        tmp_path, "config-drift"
    )
    try:
        assert repo.fast is not None
        assert seam._pool_id is not None
        await authority.ensure_borrowed(seam._pool_id)

        # Operator disables search on exa AFTER the leg was planned with search enabled.
        await patch_provider_config(
            repo, ProviderName.EXA, ProviderConfigUpdate(search_enabled=False)
        )
        # Another request resolves exa's config, refreshing the process-wide cache to the new row.
        refreshed = await effective_config_for_name(repo, "exa", strict=True)
        assert refreshed.enable_mask == 5

        grant = DispatchGrant(base=True, queue_wait_ms=0)
        with pytest.raises(ExecutionBindingMissing, match="configuration changed"):
            await seam._dispatch_current(leg, grant)

        reserved_admissions = await repo.fast.read(
            lambda conn: int(
                conn.execute(
                    "SELECT COUNT(*) FROM provider_limit_admissions WHERE state = 'reserved'"
                ).fetchone()[0]
            )
        )
        assert reserved_admissions == 0
    finally:
        leg.lease.release()
        await service.aclose()
        await authority.aclose()
        await repo.close()


async def test_cleanup_cancelled_fast_dispatch_handles_uncommitted_errors_and_release_failures(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Cleanup skips release on uncommitted errors and logs/swallows release failures."""

    from types import SimpleNamespace

    from polyweb.persistence.fast_capacity import PreDispatchOutcome
    from polyweb.services.execution_capacity import _cleanup_cancelled_fast_dispatch

    release_calls: list[object] = []

    async def _release_ok(res: object) -> None:
        release_calls.append(res)

    async def _release_boom(_res: object) -> None:
        raise RuntimeError("release store failed")

    async def _raise_rej() -> PreDispatchOutcome:
        raise PreDispatchRejection("fenced", "lease fenced")

    async def _raise_unexpected() -> PreDispatchOutcome:
        raise RuntimeError("unexpected boom")

    async def _return_drift() -> PreDispatchOutcome:
        return PreDispatchOutcome(config_drift=True)

    async def _return_committed() -> PreDispatchOutcome:
        return PreDispatchOutcome(created_at=datetime.now(UTC))

    seam = SimpleNamespace(
        _supports_native=False,
        _repository_limits=SimpleNamespace(
            _dispatch_completion=lambda _aid: None,
            _dispatch_charger=lambda **_kw: None,
        ),
        _service=SimpleNamespace(_repository=SimpleNamespace()),
        _attribution=SimpleNamespace(project_id=uuid4()),
        _pool_id=None,
        _authority=None,
        release=_release_ok,
    )

    for coro in (_raise_rej(), _raise_unexpected(), _return_drift()):
        task = asyncio.create_task(coro)
        await _cleanup_cancelled_fast_dispatch(
            task,
            seam=seam,
            attempt_id="att-1",
            spec=None,
            budget_pool_id=None,
            budget_cost=0,
            budget_record=None,
            dispatch_spec=None,
        )
    assert release_calls == []

    # When a committed reservation fails to release, log and swallow cleanly.
    caplog.set_level("ERROR")
    seam.release = _release_boom
    fake_spec = SimpleNamespace(pool_id=uuid4(), windows=())
    committed_task = asyncio.create_task(_return_committed())
    await _cleanup_cancelled_fast_dispatch(
        committed_task,
        seam=seam,
        attempt_id="att-2",
        spec=fake_spec,  # type: ignore[arg-type]
        budget_pool_id=None,
        budget_cost=0,
        budget_record=None,
        dispatch_spec=None,
    )
    assert "Could not release a cancelled fast pre-dispatch reservation" in caplog.text
