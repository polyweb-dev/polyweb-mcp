"""Integration tests for ScrapeCreators Delivery 07 (POLYWEBMCP-163).

Covers team quota pools, separate key caps/allocations/grants/vault USD budgets,
project-admin cost controls and non-bypassable ceilings, per-send reservations,
2-request race vs 1 credit, duplicate settlement idempotency, originating-window
rollover, full refunds (including 500/503 and 503->200), durable pending records
across cancellation and restart, trustworthy-only reconciliation, per-key vs
shared-team vs separate-team vs unknown 402 routing, unpriced fail-closed rules,
and overcharge route suspension.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx
import pytest
import pytest_asyncio
from pydantic import AnyHttpUrl, SecretStr
from sqlalchemy import text

from polyweb.configuration.config import get_settings
from polyweb.configuration.provider_config import ProviderConfig, ProviderName
from polyweb.configuration.provider_limits import (
    provider_limit_defaults,
    provider_tier_defaults,
    scrapecreators_price_profile,
)
from polyweb.infrastructure.encrypted_store import EncryptedDbSecretStore, load_secret_codec
from polyweb.infrastructure.resilience import ProviderOperationError
from polyweb.models.contracts import FetchRequest, SearchRequest, UnitKind
from polyweb.models.credentials import CredentialOperation
from polyweb.models.projects import (
    CredentialOwnerScope,
    ExecutionSettings,
    ProjectCreate,
    ProjectMemberAdd,
    ProjectRolloutState,
)
from polyweb.models.provider_limits import (
    AuthMode,
    Confidence,
    CRDGrantUpdate,
    LimitDeniedError,
    LimitOperation,
    LimitRecordUpdate,
    NativeUsageSnapshot,
    ProviderObservationScope,
    native_pool_id,
)
from polyweb.models.provider_options import (
    FetchProviderOptions,
    ScrapeCreatorsFetchOptions,
)
from polyweb.models.providers import PoolCreate, PoolUpdate
from polyweb.models.schema_enums import UpstreamScope
from polyweb.models.settings import ProjectSettingsUpdate
from polyweb.models.settlement import SettlementState
from polyweb.models.users import UserPrincipal
from polyweb.models.vault import VaultKeyCreate
from polyweb.persistence.bindings import ProjectBindingRepository
from polyweb.persistence.credentials import CredentialRepository
from polyweb.persistence.fast_capacity import (
    BudgetSettleSpec,
    SettleSuccessRequest,
    settle_success_sync,
)
from polyweb.persistence.key_pools import KeyPoolRepository, KeyPoolValues
from polyweb.persistence.pools import PoolAllocationRepository, UpstreamPoolRepository
from polyweb.persistence.settlement import SettlementReserveInput
from polyweb.persistence.storage import SQLiteRepository
from polyweb.services.authorization import AuthorizationDenied, human_principal
from polyweb.services.execution import ExecutionService
from polyweb.services.execution_scope import execution_attribution, resolve_execution_boundary
from polyweb.services.pool_budget import pool_budget_used_micros, reserve_with_window
from polyweb.services.pool_materializer import materialize_pools
from polyweb.services.pools import TEAM_POOL_SCOPE_REQUIRED, PoolService
from polyweb.services.projects import ProjectService
from polyweb.services.provider_limits import ProviderLimitsService
from polyweb.services.provider_runtime import persist_provider_config
from polyweb.services.settings import SettingsService, SettingsValidationError
from polyweb.services.settlement import SettlementService, UntrustworthyEvidenceError
from polyweb.services.vault_keys import VaultKeyService
from tests.fixtures.auth import create_temp_user, temp_email, temp_principal

JUNE_END = datetime(2026, 6, 30, 23, 55, 0, tzinfo=UTC)
JULY_NOW = datetime(2026, 7, 5, 12, 0, 0, tzinfo=UTC)
_KEY_A1 = "sc_test_d07_alpha_primary_0000001"
_KEY_A2 = "sc_test_d07_alpha_sibling_0000002"
_KEY_AC = "sc_test_d07_alpha_capped__0000003"
_KEY_B1 = "sc_test_d07_beta_primary__0000004"
_SC_BASE_POOL = native_pool_id("scrapecreators", AuthMode.KEYED, UnitKind.CREDIT)


@pytest_asyncio.fixture
async def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("POLYWEB_ENCRYPTION_KEY", "sc-d07-integration-passphrase-163")
    monkeypatch.setenv("POLYWEB_ENCRYPTION_KEY_FILE", str(tmp_path / ".secret"))
    get_settings.cache_clear()
    repo = await SQLiteRepository.open(tmp_path / "sc-d07.db")
    try:
        secret_store = EncryptedDbSecretStore(repo, load_secret_codec(get_settings()))
        clock_box = [JUNE_END]
        limits = ProviderLimitsService(
            repo.limits,
            records=[r for r in provider_limit_defaults() if r.provider == "scrapecreators"],
            tier_defaults={
                "scrapecreators:keyed": provider_tier_defaults()["scrapecreators:keyed"]
            },
            clock=lambda: clock_box[0],
        )
        await limits.initialize()
        await persist_provider_config(
            repo, ProviderName.SCRAPECREATORS, ProviderConfig(enable_mask=7)
        )
        admin_user = await create_temp_user(repo, temp_email("sc-d07-admin"), system_admin=True)
        member_user = await create_temp_user(repo, temp_email("sc-d07-member"), system_admin=False)
        admin = temp_principal(admin_user)
        member = temp_principal(member_user)
        proj_svc = ProjectService(repo, rollout_state=ProjectRolloutState.PROJECTS_STRICT)
        proj_a = await proj_svc.create_project(admin, ProjectCreate(name="Project Alpha"))
        proj_b = await proj_svc.create_project(admin, ProjectCreate(name="Project Beta"))
        await proj_svc.add_member(
            admin,
            proj_a.id,
            ProjectMemberAdd(user_id=member_user.id, initial_role="project_member"),
        )
        yield {
            "repo": repo,
            "secret_store": secret_store,
            "limits": limits,
            "clock_box": clock_box,
            "admin": admin,
            "member": member,
            "proj_a": proj_a.id,
            "proj_b": proj_b.id,
        }
    finally:
        await repo.close()
        get_settings.cache_clear()


async def _seed_native_balance(
    repo: SQLiteRepository,
    *,
    upstream_pool_id: UUID,
    remaining: int,
    now: datetime,
    credential_id: UUID | None = None,
) -> str:
    pool_id = ProviderObservationScope(
        credential_id=credential_id or upstream_pool_id,
        upstream_pool_id=upstream_pool_id,
        credential_generation=1,
    ).native_pool_id(_SC_BASE_POOL)
    await repo.limits.apply_snapshot(
        NativeUsageSnapshot(
            pool_id=pool_id,
            provider="scrapecreators",
            auth_mode=AuthMode.KEYED,
            native_unit=UnitKind.CREDIT,
            observed_at=now,
            source="vendor_api",
            confidence=Confidence.AUTHORITATIVE,
            remaining=Decimal(remaining),
            allowance=None,
            reset_at=None,
            credential_generation=1,
            upstream_pool_id=upstream_pool_id,
        )
    )
    return pool_id


async def _boundary(repo: SQLiteRepository, actor: UserPrincipal, project_id: UUID, action: Any):
    res = await resolve_execution_boundary(
        repo, human_principal(actor), project_id=project_id, action=action
    )
    return execution_attribution(res.context), res.context


async def _bind_direct(
    repo: SQLiteRepository,
    *,
    project_id: UUID,
    credential_id: UUID,
    actor_id: UUID,
    route_label: str,
    priority: int,
) -> UUID:
    ops = frozenset({CredentialOperation.SEARCH, CredentialOperation.FETCH})
    async with repo.session() as session:
        await CredentialRepository(session).upsert_grant(
            credential_id=credential_id,
            project_id=project_id,
            permitted_operations=ops,
            granted_by=actor_id,
        )
        bindings = ProjectBindingRepository(session)
        binding = await bindings.create(
            project_id=project_id,
            credential_id=credential_id,
            credential_scope=CredentialOwnerScope.SYSTEM,
            route_label=route_label,
            priority=priority,
            created_by=actor_id,
        )
        await bindings.set_enabled_operations(
            project_id=project_id,
            binding_id=binding.id,
            operations=ops,
            expected_version=binding.version,
        )
        await session.commit()
        return binding.id


@pytest.mark.asyncio
async def test_shared_config_requires_explicit_team_mapping_and_separates_budgets(
    env: dict[str, Any],
) -> None:
    repo: SQLiteRepository = env["repo"]
    secret_store: EncryptedDbSecretStore = env["secret_store"]
    limits: ProviderLimitsService = env["limits"]
    admin: UserPrincipal = env["admin"]
    proj_a: UUID = env["proj_a"]
    proj_b: UUID = env["proj_b"]

    vault = VaultKeyService(repo, secret_store)
    k_a1 = await vault.create(
        admin, VaultKeyCreate(provider_type="scrapecreators", label="A1", secret=SecretStr(_KEY_A1))
    )
    k_a2 = await vault.create(
        admin, VaultKeyCreate(provider_type="scrapecreators", label="A2", secret=SecretStr(_KEY_A2))
    )

    # Bind BOTH keys into proj_a without explicit team mapping -> fails closed (422) before I/O
    await _bind_direct(
        repo,
        project_id=proj_a,
        credential_id=k_a1.id,
        actor_id=admin.id,
        route_label="sc-1",
        priority=1,
    )
    await _bind_direct(
        repo,
        project_id=proj_a,
        credential_id=k_a2.id,
        actor_id=admin.id,
        route_label="sc-2",
        priority=2,
    )

    vendor_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal vendor_calls
        vendor_calls += 1
        return httpx.Response(
            200,
            json={
                "success": True,
                "credits_charged": 1,
                "credits_remaining": 499,
                "results": [{"title": "Hit", "url": "https://example.com/1"}],
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        execution = ExecutionService(
            repository=repo, secret_store=secret_store, client=http, limits=limits
        )
        try:
            from polyweb.models.projects import PermissionAction

            attr_a, ctx_a = await _boundary(repo, admin, proj_a, PermissionAction.SEARCH_EXECUTE)
            with pytest.raises(LimitDeniedError) as unmapped_exc:
                await execution.search(
                    SearchRequest(project_id=proj_a, query="unmapped shared"),
                    attribution=attr_a,
                    context=ctx_a,
                )
            assert unmapped_exc.value.error.status_code == 422
            assert "explicit_team_pool_required" in unmapped_exc.value.reasons
            assert vendor_calls == 0

            # PoolService rejects linking 2nd ScrapeCreators key to a credential-scoped pool
            pool_svc = PoolService(repo)
            cred_pool = await pool_svc.create_pool(
                admin,
                PoolCreate(
                    provider_type="scrapecreators",
                    upstream_scope=UpstreamScope.CREDENTIAL,
                    pool_key="sc-cred-only",
                    label="Cred Only",
                    constraints=[],
                ),
            )
            await pool_svc.put_link(admin, cred_pool.id, k_a1.id, CredentialOperation.SEARCH)
            with pytest.raises(Exception) as scope_exc:
                await pool_svc.put_link(admin, cred_pool.id, k_a2.id, CredentialOperation.SEARCH)
            assert getattr(scope_exc.value, "code", None) == TEAM_POOL_SCOPE_REQUIRED

            # Create explicit ACCOUNT team pool and link both keys across search + fetch
            team_alpha = await pool_svc.create_pool(
                admin,
                PoolCreate(
                    provider_type="scrapecreators",
                    upstream_scope=UpstreamScope.ACCOUNT,
                    pool_key="sc-team-alpha-d07",
                    label="Team Alpha",
                    constraints=[],
                ),
            )
            await pool_svc.link_scrapecreators_team_credential(admin, team_alpha.id, k_a1.id)
            await pool_svc.link_scrapecreators_team_credential(admin, team_alpha.id, k_a2.id)
            # Refuses downgrading shared team pool back to credential scope
            with pytest.raises(Exception) as downgrade_exc:
                await pool_svc.update_pool(
                    admin, team_alpha.id, PoolUpdate(upstream_scope=UpstreamScope.CREDENTIAL)
                )
            assert getattr(downgrade_exc.value, "code", None) == TEAM_POOL_SCOPE_REQUIRED

            # Create separate vault key_pools for proj_a (tight USD cap) and proj_b (larger USD cap)
            async with repo.session() as session:
                kp_repo = KeyPoolRepository(session)
                kp_a = await kp_repo.create(
                    credential_id=k_a1.id,
                    project_id=proj_a,
                    provider_type="scrapecreators",
                    created_by=admin.id,
                    values=KeyPoolValues(
                        label="Alpha Vault A",
                        budget_limit=2_000,  # $0.002 -> allows 1 credit ($0.00188 = 1880 micros)
                        budget_window_seconds=2_592_000,
                        operations=["search", "fetch"],
                    ),
                )
                kp_b = await kp_repo.create(
                    credential_id=k_a2.id,
                    project_id=proj_b,
                    provider_type="scrapecreators",
                    created_by=admin.id,
                    values=KeyPoolValues(
                        label="Alpha Vault B",
                        budget_limit=20_000,  # $0.02 -> allows 10 credits
                        budget_window_seconds=2_592_000,
                        operations=["search", "fetch"],
                    ),
                )
                # Materialization preserves explicit team_alpha link instead of vault-key:
                await materialize_pools(session)
                link_a1 = await UpstreamPoolRepository(session).pool_for_credential(
                    credential_id=k_a1.id, operation=CredentialOperation.SEARCH
                )
                assert link_a1 is not None and link_a1.pool_id == team_alpha.id
                alloc_a = await PoolAllocationRepository(session).get(
                    project_id=proj_a, pool_id=team_alpha.id, operation=CredentialOperation.SEARCH
                )
                alloc_b = await PoolAllocationRepository(session).get(
                    project_id=proj_b, pool_id=team_alpha.id, operation=CredentialOperation.SEARCH
                )
                assert alloc_a is not None and alloc_a.key_pool_id == kp_a.id
                assert alloc_b is not None and alloc_b.key_pool_id == kp_b.id
                await session.commit()

            native_pid = await _seed_native_balance(
                repo, upstream_pool_id=team_alpha.id, remaining=500, now=JUNE_END
            )

            # Project A uses 1 credit (1880 micros -> 120 left); 2nd call hits vault USD cap!
            attr_a, ctx_a = await _boundary(repo, admin, proj_a, PermissionAction.SEARCH_EXECUTE)
            resp_a1 = await execution.search(
                SearchRequest(project_id=proj_a, query="alpha-a1"),
                attribution=attr_a,
                context=ctx_a,
            )
            assert resp_a1.provider == "scrapecreators"
            with pytest.raises(LimitDeniedError) as usd_exc:
                await execution.search(
                    SearchRequest(project_id=proj_a, query="alpha-a2"),
                    attribution=attr_a,
                    context=ctx_a,
                )
            assert usd_exc.value.status_code == 402
            assert "budget_exhausted" in usd_exc.value.reasons

            # Project B still succeeds on the SAME Team Alpha native pool (separate vault USD cap!)
            attr_b, ctx_b = await _boundary(repo, admin, proj_b, PermissionAction.SEARCH_EXECUTE)
            resp_b1 = await execution.search(
                SearchRequest(project_id=proj_b, query="alpha-b1"),
                attribution=attr_b,
                context=ctx_b,
            )
            assert resp_b1.provider == "scrapecreators"
            async with repo.session() as session:
                assert await pool_budget_used_micros(session, kp_a.id, now=JUNE_END) == 1_880
                assert await pool_budget_used_micros(session, kp_b.id, now=JUNE_END) == 1_880

            # Separate CRD grant ceiling denies cleanly even while Team Alpha native balance > 0
            await limits.save_grant(
                "scrapecreators",
                CRDGrantUpdate(
                    period="month",
                    search_crd=Decimal("0"),
                    fetch_crd=Decimal("100"),
                    version=0,
                ),
                auth_mode=AuthMode.KEYED,
            )
            with pytest.raises(LimitDeniedError) as grant_exc:
                await execution.search(
                    SearchRequest(project_id=proj_b, query="grant-denied"),
                    attribution=attr_b,
                    context=ctx_b,
                )
            assert grant_exc.value.status_code == 402
            pool_after = await repo.limits.get_pool(native_pid)
            assert pool_after is not None and pool_after.remaining == Decimal("499")
        finally:
            await execution.aclose()


@pytest.mark.asyncio
async def test_two_request_race_vs_one_credit_and_duplicate_settlement_idempotency(
    env: dict[str, Any],
) -> None:
    repo: SQLiteRepository = env["repo"]
    secret_store: EncryptedDbSecretStore = env["secret_store"]
    limits: ProviderLimitsService = env["limits"]
    admin: UserPrincipal = env["admin"]
    proj_a: UUID = env["proj_a"]
    proj_b: UUID = env["proj_b"]

    vault = VaultKeyService(repo, secret_store)
    k_a1 = await vault.create(
        admin, VaultKeyCreate(provider_type="scrapecreators", label="R1", secret=SecretStr(_KEY_A1))
    )
    k_a2 = await vault.create(
        admin, VaultKeyCreate(provider_type="scrapecreators", label="R2", secret=SecretStr(_KEY_A2))
    )
    pool_svc = PoolService(repo)
    team = await pool_svc.create_pool(
        admin,
        PoolCreate(
            provider_type="scrapecreators",
            upstream_scope=UpstreamScope.ACCOUNT,
            pool_key="sc-race-team",
            label="Race Team",
            constraints=[],
        ),
    )
    await pool_svc.link_scrapecreators_team_credential(admin, team.id, k_a1.id)
    await pool_svc.link_scrapecreators_team_credential(admin, team.id, k_a2.id)

    async with repo.session() as session:
        kp_repo = KeyPoolRepository(session)
        kp_a = await kp_repo.create(
            credential_id=k_a1.id,
            project_id=proj_a,
            provider_type="scrapecreators",
            created_by=admin.id,
            values=KeyPoolValues(
                label="Race Vault A",
                budget_limit=50_000,
                budget_window_seconds=2_592_000,
                operations=["search", "fetch"],
            ),
        )
        await kp_repo.create(
            credential_id=k_a2.id,
            project_id=proj_b,
            provider_type="scrapecreators",
            created_by=admin.id,
            values=KeyPoolValues(
                label="Race Vault B",
                budget_limit=50_000,
                budget_window_seconds=2_592_000,
                operations=["search", "fetch"],
            ),
        )
        await materialize_pools(session)
        await session.commit()

    # Exactly 1 credit on the shared team pool
    native_pid = await _seed_native_balance(
        repo, upstream_pool_id=team.id, remaining=1, now=JUNE_END
    )

    started = asyncio.Event()
    release = asyncio.Event()
    vendor_calls = 0

    async def slow_handler(request: httpx.Request) -> httpx.Response:
        nonlocal vendor_calls
        vendor_calls += 1
        started.set()
        await release.wait()
        return httpx.Response(
            200,
            json={
                "success": True,
                "credits_charged": 1,
                "credits_remaining": 0,
                "results": [{"title": "Winner", "url": "https://example.com/win"}],
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(slow_handler)) as http:
        execution = ExecutionService(
            repository=repo, secret_store=secret_store, client=http, limits=limits
        )
        try:
            from polyweb.models.projects import PermissionAction

            attr_a, ctx_a = await _boundary(repo, admin, proj_a, PermissionAction.SEARCH_EXECUTE)
            attr_b, ctx_b = await _boundary(repo, admin, proj_b, PermissionAction.SEARCH_EXECUTE)

            t1 = asyncio.create_task(
                execution.search(
                    SearchRequest(project_id=proj_a, query="race-1"),
                    attribution=attr_a,
                    context=ctx_a,
                )
            )
            await started.wait()
            # Second concurrent request on sibling key of SAME team hits reserved 1-credit hold!
            t2 = asyncio.create_task(
                execution.search(
                    SearchRequest(project_id=proj_b, query="race-2"),
                    attribution=attr_b,
                    context=ctx_b,
                )
            )
            await asyncio.sleep(0.03)
            release.set()
            outcomes = await asyncio.gather(t1, t2, return_exceptions=True)

            successes = [item for item in outcomes if not isinstance(item, BaseException)]
            denials = [item for item in outcomes if isinstance(item, LimitDeniedError)]
            assert len(successes) == 1
            assert len(denials) == 1
            assert denials[0].status_code == 402
            assert vendor_calls == 1
            final_pool = await repo.limits.get_pool(native_pid)
            assert final_pool is not None and final_pool.remaining == Decimal("0")

            # Duplicate fast-path settlement must NOT double-adjust pool_budget_usage or native pool
            async with repo.session() as session:
                row = (
                    await session.execute(
                        text("SELECT attempt_id FROM dispatch_settlements LIMIT 1")
                    )
                ).first()
                assert row is not None
                settled_aid = str(row[0])
                spent_before = await pool_budget_used_micros(session, kp_a.id, now=JUNE_END)

            from polyweb.models.provider_limits import LimitDebit

            dup_debit = LimitDebit(
                attempt_id=settled_aid,
                provider="scrapecreators",
                operation=LimitOperation.SEARCH,
                auth_mode=AuthMode.KEYED,
                pool_id=native_pid,
                outcome="success",
                native_units=Decimal("1"),
                crd_debit=Decimal("1.88"),
                reason="local_success",
            )
            assert repo.fast is not None
            await repo.fast.write_tx(
                lambda conn: settle_success_sync(
                    conn,
                    SettleSuccessRequest(
                        now=JUNE_END,
                        debit=dup_debit,
                        strict_attempt_id=None,
                        budget_settle=BudgetSettleSpec(
                            key_pool_id=kp_a.id,
                            reserved_micros=1_880,
                            actual_micros=0,
                            window_start="2026-06-01",
                        ),
                        dispatch_project_id=proj_a,
                        dispatch_attempt_id=settled_aid,
                        usage=None,
                        health=None,
                        health_credential_id=None,
                    ),
                )
            )
            async with repo.session() as session:
                assert await pool_budget_used_micros(session, kp_a.id, now=JUNE_END) == spent_before
        finally:
            await execution.aclose()


@pytest.mark.asyncio
async def test_full_refunds_including_503_retry_and_empty_free_vs_empty_charged(
    env: dict[str, Any],
) -> None:
    repo: SQLiteRepository = env["repo"]
    secret_store: EncryptedDbSecretStore = env["secret_store"]
    limits: ProviderLimitsService = env["limits"]
    admin: UserPrincipal = env["admin"]
    proj_a: UUID = env["proj_a"]

    # Raise project ceiling to 15 so empty-free Instagram comments with include_replies=True can run
    settings_svc = SettingsService(repo, rollout_state=ProjectRolloutState.PROJECTS_STRICT)
    await settings_svc.update_project_settings(
        admin,
        proj_a,
        ProjectSettingsUpdate(
            expected_revision=0,
            execution=ExecutionSettings(
                scrapecreators_max_credits_per_call=15,
                scrapecreators_multi_credit_enabled=True,
            ),
        ),
    )

    vault = VaultKeyService(repo, secret_store)
    k_a1 = await vault.create(
        admin,
        VaultKeyCreate(provider_type="scrapecreators", label="Ref1", secret=SecretStr(_KEY_A1)),
    )
    pool_svc = PoolService(repo)
    team = await pool_svc.create_pool(
        admin,
        PoolCreate(
            provider_type="scrapecreators",
            upstream_scope=UpstreamScope.ACCOUNT,
            pool_key="sc-refund-team",
            label="Refund Team",
            constraints=[],
        ),
    )
    await pool_svc.link_scrapecreators_team_credential(admin, team.id, k_a1.id)
    async with repo.session() as session:
        kp = await KeyPoolRepository(session).create(
            credential_id=k_a1.id,
            project_id=proj_a,
            provider_type="scrapecreators",
            created_by=admin.id,
            values=KeyPoolValues(
                label="Refund Vault",
                budget_limit=500_000,
                budget_window_seconds=2_592_000,
                operations=["search", "fetch"],
            ),
        )
        await materialize_pools(session)
        await session.commit()

    native_pid = await _seed_native_balance(
        repo, upstream_pool_id=team.id, remaining=100, now=JUNE_END
    )
    balance = 100
    retry_attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal balance, retry_attempts
        if request.url.path == "/v2/instagram/post/comments":
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "credits_charged": 0,
                    "credits_remaining": balance,
                    "comment_count": 0,
                    "comments": [],
                },
            )
        if request.url.path == "/v1/instagram/post":
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "cached": True,
                    "cached_at": "2026-06-30T23:50:00.000Z",
                    "credits_charged": 0,
                    "credits_remaining": balance,
                    "data": {"xdt_shortcode_media": {"id": "1", "caption": "Cached"}},
                },
            )
        q = request.url.params.get("query", "")
        if q == "pre-send-fail":
            raise httpx.ConnectError("connection refused")
        if q == "vendor-500":
            return httpx.Response(
                500,
                json={"success": False, "credits_charged": 0, "error": "internal_error"},
            )
        if q == "retry-503-then-200":
            retry_attempts += 1
            if retry_attempts == 1:
                return httpx.Response(
                    503,
                    headers={"Retry-After": "0"},
                    json={"success": False, "credits_charged": 0, "error": "service_unavailable"},
                )
            balance -= 1
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "credits_charged": 1,
                    "credits_remaining": balance,
                    "results": [{"title": "Recovered", "url": "https://example.com/ok"}],
                },
            )
        if q == "empty-google":
            balance -= 1
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "credits_charged": 1,
                    "credits_remaining": balance,
                    "results": [],
                },
            )
        return httpx.Response(
            404, json={"success": False, "credits_charged": 0, "error": "not_found"}
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        execution = ExecutionService(
            repository=repo,
            secret_store=secret_store,
            client=http,
            limits=limits,
            retry_backoff=lambda: 0.0,
        )
        try:
            from polyweb.models.projects import PermissionAction

            attr_s, ctx_s = await _boundary(repo, admin, proj_a, PermissionAction.SEARCH_EXECUTE)
            attr_f, ctx_f = await _boundary(repo, admin, proj_a, PermissionAction.FETCH_EXECUTE)

            # 1. Upstream cache hit (0 credits) -> full USD + native refund
            cache_resp = await execution.fetch(
                FetchRequest(
                    project_id=proj_a,
                    url=AnyHttpUrl("https://www.instagram.com/p/CACHED1/"),
                    provider_options=FetchProviderOptions(
                        scrapecreators=ScrapeCreatorsFetchOptions(cache_max_age="7d")
                    ),
                ),
                attribution=attr_f,
                context=ctx_f,
            )
            assert cache_resp.usage is not None and cache_resp.usage.units == Decimal("0")

            # 2. Empty-free Instagram comments with include_replies=True (reserved 15, settled 0)
            ig_resp = await execution.fetch(
                FetchRequest(
                    project_id=proj_a,
                    url=AnyHttpUrl("https://www.instagram.com/p/EMPTY1/"),
                    provider_options=FetchProviderOptions(
                        scrapecreators=ScrapeCreatorsFetchOptions(
                            resource="comments", include_replies=True
                        )
                    ),
                ),
                attribution=attr_f,
                context=ctx_f,
            )
            assert ig_resp.usage is not None and ig_resp.usage.units == Decimal("0")

            # 3. Pre-send ConnectError -> full refund
            with pytest.raises(ProviderOperationError):
                await execution.search(
                    SearchRequest(project_id=proj_a, query="pre-send-fail"),
                    attribution=attr_s,
                    context=ctx_s,
                )

            # 4. Vendor 500 -> full refund (including vault USD micros!)
            with pytest.raises(ProviderOperationError):
                await execution.search(
                    SearchRequest(project_id=proj_a, query="vendor-500"),
                    attribution=attr_s,
                    context=ctx_s,
                )

            async with repo.session() as session:
                assert await pool_budget_used_micros(session, kp.id, now=JUNE_END) == 0
            assert (await repo.limits.get_pool(native_pid)).remaining == Decimal("100")  # type: ignore[union-attr]

            # 5. 503 followed by retry 200 -> net charge = 1 credit + 1 credit USD micros!
            ok_resp = await execution.search(
                SearchRequest(project_id=proj_a, query="retry-503-then-200"),
                attribution=attr_s,
                context=ctx_s,
            )
            assert retry_attempts == 2
            assert ok_resp.usage is not None and ok_resp.usage.units == Decimal("1")

            # 6. Empty Google search -> charged 1 credit
            empty_resp = await execution.search(
                SearchRequest(project_id=proj_a, query="empty-google"),
                attribution=attr_s,
                context=ctx_s,
            )
            assert empty_resp.results == []
            assert empty_resp.usage is not None and empty_resp.usage.units == Decimal("1")

            async with repo.session() as session:
                assert await pool_budget_used_micros(session, kp.id, now=JUNE_END) == 2 * 1_880
            assert (await repo.limits.get_pool(native_pid)).remaining == Decimal("98")  # type: ignore[union-attr]
        finally:
            await execution.aclose()


@pytest.mark.asyncio
async def test_uncertain_pending_restart_recovery_window_rollover_and_reconciliation(
    env: dict[str, Any],
) -> None:
    repo: SQLiteRepository = env["repo"]
    secret_store: EncryptedDbSecretStore = env["secret_store"]
    limits: ProviderLimitsService = env["limits"]
    clock_box: list[datetime] = env["clock_box"]
    admin: UserPrincipal = env["admin"]
    proj_a: UUID = env["proj_a"]

    vault = VaultKeyService(repo, secret_store)
    k_a1 = await vault.create(
        admin, VaultKeyCreate(provider_type="scrapecreators", label="P1", secret=SecretStr(_KEY_A1))
    )
    k_b1 = await vault.create(
        admin, VaultKeyCreate(provider_type="scrapecreators", label="P2", secret=SecretStr(_KEY_B1))
    )
    pool_svc = PoolService(repo)
    team_a = await pool_svc.create_pool(
        admin,
        PoolCreate(
            provider_type="scrapecreators",
            upstream_scope=UpstreamScope.ACCOUNT,
            pool_key="sc-pending-alpha",
            label="Pending Alpha",
            constraints=[],
        ),
    )
    team_b = await pool_svc.create_pool(
        admin,
        PoolCreate(
            provider_type="scrapecreators",
            upstream_scope=UpstreamScope.ACCOUNT,
            pool_key="sc-pending-beta",
            label="Pending Beta",
            constraints=[],
        ),
    )
    await pool_svc.link_scrapecreators_team_credential(admin, team_a.id, k_a1.id)
    await pool_svc.link_scrapecreators_team_credential(admin, team_b.id, k_b1.id)
    await _bind_direct(
        repo,
        project_id=proj_a,
        credential_id=k_a1.id,
        actor_id=admin.id,
        route_label="p-a",
        priority=1,
    )
    await _bind_direct(
        repo,
        project_id=proj_a,
        credential_id=k_b1.id,
        actor_id=admin.id,
        route_label="p-b",
        priority=2,
    )
    native_a = await _seed_native_balance(
        repo, upstream_pool_id=team_a.id, remaining=1, now=JUNE_END
    )
    await _seed_native_balance(repo, upstream_pool_id=team_b.id, remaining=10, now=JUNE_END)

    calls_by_key: dict[str, int] = {}

    def timeout_handler(request: httpx.Request) -> httpx.Response:
        key = request.headers["x-api-key"]
        calls_by_key[key] = calls_by_key.get(key, 0) + 1
        q = request.url.params.get("query", "")
        if q == "post-send-timeout":
            raise httpx.ReadTimeout("upstream read timed out")
        if q == "missing-charged":
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "results": [{"title": "Gap", "url": "https://example.com/g"}],
                },
            )
        return httpx.Response(
            200,
            json={
                "success": True,
                "credits_charged": 1,
                "credits_remaining": 9,
                "results": [{"title": "Ok", "url": "https://example.com/ok"}],
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(timeout_handler)) as http:
        execution = ExecutionService(
            repository=repo, secret_store=secret_store, client=http, limits=limits
        )
        try:
            from polyweb.models.projects import PermissionAction

            attr_s, ctx_s = await _boundary(repo, admin, proj_a, PermissionAction.SEARCH_EXECUTE)

            # 1. Post-send ReadTimeout on Team Alpha -> NO retry, NO failover to Team Beta!
            with pytest.raises(ProviderOperationError) as to_exc:
                await execution.search(
                    SearchRequest(project_id=proj_a, query="post-send-timeout"),
                    attribution=attr_s,
                    context=ctx_s,
                )
            assert to_exc.value.error.details.get("dispatch_phase") == "post_send"
            assert calls_by_key == {_KEY_A1: 1}  # Zero failover calls to Team Beta!

            settlements = SettlementService(repo, limits=limits, clock=lambda: clock_box[0])
            pending = await settlements.list_pending(provider="scrapecreators")
            assert len(pending) == 1
            pending_aid = pending[0].attempt_id
            assert pending[0].state is SettlementState.PENDING

            # Pending hold protects the 1 credit on Team Alpha: pinning Team Alpha fails closed!
            with pytest.raises(LimitDeniedError):
                await execution.search(
                    SearchRequest(
                        project_id=proj_a,
                        query="blocked-by-pending",
                        routing={"providers": ["scrapecreators"], "allow_fallback": False},
                    ),
                    attribution=attr_s,
                    context=ctx_s,
                )

            # Untrustworthy evidence (result_count / current_balance) is rejected & audited
            for bad_kind in ("result_count", "current_balance", "balance_snapshot"):
                with pytest.raises(UntrustworthyEvidenceError):
                    await settlements.reconcile_pending(
                        pending_aid, {"kind": bad_kind, "actual_credits": 1}
                    )
            still_pending = await settlements.get(pending_aid)
            assert still_pending is not None and still_pending.state is SettlementState.PENDING

            # Trustworthy refund releases the pending hold; duplicate reconcile is a no-op
            rec1 = await settlements.reconcile_pending(
                pending_aid, {"kind": "vendor_refund_confirmed"}
            )
            assert rec1.applied is True and rec1.state is SettlementState.RELEASED
            rec2 = await settlements.reconcile_pending(
                pending_aid, {"kind": "vendor_refund_confirmed"}
            )
            assert rec2.applied is False
            assert (await repo.limits.get_pool(native_a)).remaining == Decimal("1")  # type: ignore[union-attr]

            # 2. Missing credits_charged on 2xx keeps reservation durably pending
            gap_resp = await execution.search(
                SearchRequest(
                    project_id=proj_a,
                    query="missing-charged",
                    routing={"providers": ["scrapecreators"], "allow_fallback": False},
                ),
                attribution=attr_s,
                context=ctx_s,
            )
            assert gap_resp.usage_gap is not None
            assert gap_resp.usage_gap.get("reason") == "missing-credits-charged"
            gap_pending = await settlements.list_pending(provider="scrapecreators")
            assert len(gap_pending) == 1
            assert gap_pending[0].reason == "missing-credits-charged"
            await settlements.reconcile_pending(
                gap_pending[0].attempt_id,
                {"kind": "vendor_receipt", "actual_credits": 1},
            )
            assert (await repo.limits.get_pool(native_a)).remaining == Decimal("0")  # type: ignore[union-attr]
        finally:
            await execution.aclose()

    # 3. Restart recovery & cross-month window rollover (reserved in June, reconciled in July)
    async with repo.session() as session:
        kp_roll = await KeyPoolRepository(session).create(
            credential_id=k_a1.id,
            project_id=proj_a,
            provider_type="scrapecreators",
            created_by=admin.id,
            values=KeyPoolValues(
                label="Rollover Vault",
                budget_limit=50_000,
                budget_window_seconds=2_592_000,
                operations=["search", "fetch"],
            ),
        )
        ok_res, june_window = await reserve_with_window(session, kp_roll.id, 18_800, now=JUNE_END)
        assert ok_res is True and june_window == "2026-06-01"
        await session.commit()

    await limits.save_grant(
        "scrapecreators",
        CRDGrantUpdate(
            period="month", search_crd=Decimal("50"), fetch_crd=Decimal("50"), version=0
        ),
        auth_mode=AuthMode.KEYED,
    )
    await _seed_native_balance(repo, upstream_pool_id=team_a.id, remaining=20, now=JUNE_END)
    settlements = SettlementService(repo, limits=limits, clock=lambda: clock_box[0])
    crash_aid = "crash-june-attempt"
    await settlements.record_reserved(
        SettlementReserveInput(
            attempt_id=crash_aid,
            provider="scrapecreators",
            operation=LimitOperation.SEARCH,
            auth_mode=AuthMode.KEYED,
            route_id="google.search.search",
            project_id=proj_a,
            credential_id=k_a1.id,
            upstream_pool_id=team_a.id,
            native_pool_id=native_a,
            grant_window_start="2026-06-01T00:00:00+00:00",
            key_pool_id=kp_roll.id,
            budget_window_start="2026-06-01",
            reserved_native=Decimal("10"),
            reserved_crd=Decimal("18.8"),
            reserved_micros=18_800,
            sync_generation=0,
            created_at=JUNE_END,
        )
    )
    # Seed real ExecutionAuthority pooled flights alongside orphaned crash_aid:
    # - live_aid: active unexpired pool lease (execution-authority:<team_a>, token=1) -> kept
    # - expired_aid: expired pool lease (execution-authority:<team_exp>) -> recovered to pending
    # - stale_aid: active unexpired pool lease whose fencing_token advanced 1->2 -> recovered
    live_aid = "live-sibling-inflight"
    expired_aid = "expired-sibling-crashed"
    stale_aid = "stale-token-crashed"
    from contextlib import suppress
    from datetime import timedelta

    from polyweb.models.credentials import CredentialOperation
    from polyweb.models.observability import ActorType
    from polyweb.persistence.timestamps import stored_timestamp
    from polyweb.services.execution_authority import AUTHORITY_KEY, ExecutionAuthority

    team_exp = await pool_svc.create_pool(
        admin,
        PoolCreate(
            provider_type="scrapecreators",
            upstream_scope=UpstreamScope.ACCOUNT,
            pool_key="sc-rec-expired",
            label="Rec Expired",
            constraints=[],
        ),
    )
    team_stale = await pool_svc.create_pool(
        admin,
        PoolCreate(
            provider_type="scrapecreators",
            upstream_scope=UpstreamScope.ACCOUNT,
            pool_key="sc-rec-stale",
            label="Rec Stale",
            constraints=[],
        ),
    )
    live_authority = ExecutionAuthority(
        repo, holder_id="mcp-live", clock=lambda: JUNE_END, lease_seconds=300.0
    )
    expired_authority = ExecutionAuthority(
        repo,
        holder_id="mcp-dead",
        clock=lambda: JUNE_END - timedelta(minutes=10),
        lease_seconds=30.0,
    )
    stale_authority = ExecutionAuthority(
        repo, holder_id="mcp-stale", clock=lambda: JUNE_END, lease_seconds=300.0
    )
    live_exp = stored_timestamp(JUNE_END + timedelta(minutes=5))
    now_ts = stored_timestamp(JUNE_END)
    try:
        for auth, aid, pid in (
            (live_authority, live_aid, team_a.id),
            (expired_authority, expired_aid, team_exp.id),
            (stale_authority, stale_aid, team_stale.id),
        ):
            await auth.record_dispatch(
                attempt_id=aid,
                request_id=aid,
                project_id=proj_a,
                pool_id=pid,
                operation=CredentialOperation.SEARCH,
                actor_type=ActorType.HUMAN,
                actor_id=admin.id,
                credential_id=k_a1.id,
            )
        # Stop background renewal tasks so test clocks remain deterministic without vacating leases
        for auth in (live_authority, expired_authority, stale_authority):
            if auth._renewal is not None:
                auth._renewal.cancel()
                with suppress(asyncio.CancelledError):
                    await auth._renewal
                auth._renewal = None
        async with repo.session() as session:
            # Verify the real ExecutionAuthority schema split (vacant ledger anchor + pool lease)
            live_dispatch_key = (
                await session.execute(
                    text("SELECT authority_key FROM execution_dispatches WHERE attempt_id = :aid"),
                    {"aid": live_aid},
                )
            ).scalar_one()
            assert live_dispatch_key == AUTHORITY_KEY
            lease_rows = dict(
                (
                    await session.execute(
                        text(
                            "SELECT authority_key, state FROM execution_authority_leases "
                            "WHERE authority_key IN (:base, :pool_key)"
                        ),
                        {"base": AUTHORITY_KEY, "pool_key": f"{AUTHORITY_KEY}:{team_a.id}"},
                    )
                ).all()
            )
            assert lease_rows == {
                AUTHORITY_KEY: "vacant",
                f"{AUTHORITY_KEY}:{team_a.id}": "active",
            }
            # Advance team_stale's active lease fencing_token 1 -> 2 while stale_aid stays at 1
            await session.execute(
                text(
                    "UPDATE execution_authority_leases SET fencing_token = 2 "
                    "WHERE authority_key = :pool_key"
                ),
                {"pool_key": f"{AUTHORITY_KEY}:{team_stale.id}"},
            )
            for aid, pid in (
                (live_aid, team_a.id),
                (expired_aid, team_exp.id),
                (stale_aid, team_stale.id),
            ):
                await session.execute(
                    text(
                        "INSERT INTO provider_limit_admissions "
                        "(attempt_id, provider, operation, auth_mode, pool_id, "
                        "reserved_native_text, reserved_crd_text, grant_window_start, "
                        "rate_reservations_json, state, created_at, expires_at, "
                        "upstream_pool_id, local_only, actor_type, actor_id) "
                        "VALUES (:aid, 'scrapecreators', 'search', 'keyed', :npid, '1', '1', "
                        "'2026-06-01T00:00:00+00:00', :rjson, 'reserved', :now, :live_exp, "
                        ":pool, 0, 'human', :uid)"
                    ),
                    {
                        "aid": aid,
                        "npid": native_a,
                        "rjson": '{"kind":"strict","dispatch_completed":false}',
                        "now": now_ts,
                        "live_exp": live_exp,
                        "pool": str(pid),
                        "uid": str(admin.id),
                    },
                )
            await session.commit()
        for aid, pid in (
            (live_aid, team_a.id),
            (expired_aid, team_exp.id),
            (stale_aid, team_stale.id),
        ):
            await settlements.record_reserved(
                SettlementReserveInput(
                    attempt_id=aid,
                    provider="scrapecreators",
                    operation=LimitOperation.SEARCH,
                    auth_mode=AuthMode.KEYED,
                    route_id="google.search.search",
                    project_id=proj_a,
                    credential_id=k_a1.id,
                    upstream_pool_id=pid,
                    native_pool_id=native_a,
                    grant_window_start="2026-06-01T00:00:00+00:00",
                    key_pool_id=kp_roll.id,
                    budget_window_start="2026-06-01",
                    reserved_native=Decimal("1"),
                    reserved_crd=Decimal("1"),
                    reserved_micros=0,
                    sync_generation=0,
                    created_at=JUNE_END,
                )
            )

        # Simulate process restart -> orphan, expired, and stale-token recover; live_aid stays!
        recovered = await settlements.recover_on_restart()
        assert {crash_aid, expired_aid, stale_aid}.issubset(set(recovered))
        assert live_aid not in recovered
        rec_row = await settlements.get(crash_aid)
        live_row = await settlements.get(live_aid)
        stale_row = await settlements.get(stale_aid)
        assert rec_row is not None and rec_row.state is SettlementState.PENDING
        assert stale_row is not None and stale_row.state is SettlementState.PENDING
        assert live_row is not None and live_row.state is SettlementState.RESERVED
        async with repo.session() as session:
            live_json = (
                await session.execute(
                    text(
                        "SELECT rate_reservations_json FROM provider_limit_admissions "
                        "WHERE attempt_id = :aid"
                    ),
                    {"aid": live_aid},
                )
            ).scalar_one()
            assert '"dispatch_completed":false' in str(live_json)
    finally:
        await live_authority.aclose()
        await expired_authority.aclose()
        await stale_authority.aclose()

    # Reconciling expired_aid via refund transitions execution_dispatches -> 'failed' (resolved_at)
    rel_exp = await settlements.reconcile_pending(expired_aid, {"kind": "vendor_refund_confirmed"})
    assert rel_exp.applied is True and rel_exp.state is SettlementState.RELEASED
    async with repo.session() as session:
        exp_disp = (
            await session.execute(
                text("SELECT state, resolved_at FROM execution_dispatches WHERE attempt_id = :aid"),
                {"aid": expired_aid},
            )
        ).first()
        assert exp_disp is not None and exp_disp[0] == "failed" and exp_disp[1] is not None

    # Advance wall clock into JULY, then settle actual=1 cr (1880 micros) in JUNE window!
    # Also attach a matching execution_dispatches row to verify reconciliation marks it 'completed'
    async with repo.session() as session:
        await session.execute(
            text(
                "INSERT INTO execution_dispatches "
                "(attempt_id, request_id, project_id, pool_id, credential_id, binding_id, "
                "operation, actor_type, actor_id, authority_key, fencing_token, state, "
                "dispatched_at, resolved_at) VALUES "
                "(:aid, :aid, :pid, :pool, :cid, NULL, 'search', 'human', :uid, :akey, 1, "
                "'uncertain', :now, NULL)"
            ),
            {
                "aid": crash_aid,
                "pid": str(proj_a),
                "pool": str(team_a.id),
                "cid": str(k_a1.id),
                "uid": str(admin.id),
                "akey": AUTHORITY_KEY,
                "now": now_ts,
            },
        )
        await session.commit()
    clock_box[0] = JULY_NOW
    settled = await settlements.reconcile_pending(
        crash_aid,
        {"kind": "operator_verified", "actual_credits": 1, "verification_ref": "OPS-77"},
    )
    assert settled.applied is True and settled.state is SettlementState.SETTLED
    async with repo.session() as session:
        assert await pool_budget_used_micros(session, kp_roll.id, now=JUNE_END) == 1_880
        assert await pool_budget_used_micros(session, kp_roll.id, now=JULY_NOW) == 0
        crash_disp = (
            await session.execute(
                text("SELECT state, resolved_at FROM execution_dispatches WHERE attempt_id = :aid"),
                {"aid": crash_aid},
            )
        ).first()
        assert crash_disp is not None and crash_disp[0] == "completed" and crash_disp[1] is not None


@pytest.mark.asyncio
async def test_402_scopes_per_key_vs_team_vs_separate_team_vs_unknown(
    env: dict[str, Any],
) -> None:
    repo: SQLiteRepository = env["repo"]
    secret_store: EncryptedDbSecretStore = env["secret_store"]
    limits: ProviderLimitsService = env["limits"]
    admin: UserPrincipal = env["admin"]
    proj_a: UUID = env["proj_a"]

    vault = VaultKeyService(repo, secret_store)
    k_cap = await vault.create(
        admin,
        VaultKeyCreate(provider_type="scrapecreators", label="Capped", secret=SecretStr(_KEY_AC)),
    )
    k_sib = await vault.create(
        admin,
        VaultKeyCreate(provider_type="scrapecreators", label="Sibling", secret=SecretStr(_KEY_A2)),
    )
    k_beta = await vault.create(
        admin,
        VaultKeyCreate(provider_type="scrapecreators", label="Beta", secret=SecretStr(_KEY_B1)),
    )
    pool_svc = PoolService(repo)
    team_a = await pool_svc.create_pool(
        admin,
        PoolCreate(
            provider_type="scrapecreators",
            upstream_scope=UpstreamScope.ACCOUNT,
            pool_key="sc-402-alpha",
            label="Team Alpha 402",
            constraints=[],
        ),
    )
    team_b = await pool_svc.create_pool(
        admin,
        PoolCreate(
            provider_type="scrapecreators",
            upstream_scope=UpstreamScope.ACCOUNT,
            pool_key="sc-402-beta",
            label="Team Beta 402",
            constraints=[],
        ),
    )
    await pool_svc.link_scrapecreators_team_credential(admin, team_a.id, k_cap.id)
    await pool_svc.link_scrapecreators_team_credential(admin, team_a.id, k_sib.id)
    await pool_svc.link_scrapecreators_team_credential(admin, team_b.id, k_beta.id)
    await _bind_direct(
        repo,
        project_id=proj_a,
        credential_id=k_cap.id,
        actor_id=admin.id,
        route_label="k1-cap",
        priority=1,
    )
    await _bind_direct(
        repo,
        project_id=proj_a,
        credential_id=k_sib.id,
        actor_id=admin.id,
        route_label="k2-sib",
        priority=2,
    )
    await _bind_direct(
        repo,
        project_id=proj_a,
        credential_id=k_beta.id,
        actor_id=admin.id,
        route_label="k3-beta",
        priority=3,
    )
    native_a = await _seed_native_balance(
        repo, upstream_pool_id=team_a.id, remaining=100, now=JUNE_END
    )
    await _seed_native_balance(repo, upstream_pool_id=team_b.id, remaining=50, now=JUNE_END)

    mode = "key_402"
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        key = request.headers["x-api-key"]
        calls.append(key)
        if mode == "key_402" and key == _KEY_AC:
            return httpx.Response(
                402,
                json={
                    "success": False,
                    "credits_charged": 0,
                    "credits_remaining": 100,
                    "error": "api_key_credit_limit_exceeded",
                },
            )
        if mode == "unknown_402" and key == _KEY_A2:
            return httpx.Response(
                402,
                json={"success": False, "credits_charged": 0, "error": "payment_review"},
            )
        if mode == "team_402" and key in (_KEY_AC, _KEY_A2):
            return httpx.Response(
                402,
                json={
                    "success": False,
                    "credits_charged": 0,
                    "credits_remaining": 0,
                    "error": "insufficient_credits",
                },
            )
        return httpx.Response(
            200,
            json={
                "success": True,
                "credits_charged": 1,
                "credits_remaining": 99 if key != _KEY_B1 else 49,
                "results": [{"title": f"By {key[-4:]}", "url": "https://example.com/ok"}],
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        execution = ExecutionService(
            repository=repo, secret_store=secret_store, client=http, limits=limits
        )
        try:
            from polyweb.models.projects import PermissionAction

            attr_s, ctx_s = await _boundary(repo, admin, proj_a, PermissionAction.SEARCH_EXECUTE)

            # 1. Per-key 402 on k_cap -> fails over to sibling k_sib; Team Alpha stays funded
            r1 = await execution.search(
                SearchRequest(project_id=proj_a, query="per-key-1"),
                attribution=attr_s,
                context=ctx_s,
            )
            assert r1.results[0].title.endswith(_KEY_A2[-4:])
            assert calls == [_KEY_AC, _KEY_A2]
            assert (await repo.limits.get_pool(native_a)).remaining == Decimal("99")  # type: ignore[union-attr]

            # 2. Next request skips capped k_cap immediately (0 vendor calls to k_cap)
            calls.clear()
            r2 = await execution.search(
                SearchRequest(project_id=proj_a, query="per-key-2"),
                attribution=attr_s,
                context=ctx_s,
            )
            assert r2.results[0].title.endswith(_KEY_A2[-4:])
            assert calls == [_KEY_A2]

            # 3. Unknown 402 on k_sib -> 0 cost, skips Team Alpha without zeroing Team Alpha balance
            mode = "unknown_402"
            calls.clear()
            r_unk = await execution.search(
                SearchRequest(project_id=proj_a, query="unknown-402"),
                attribution=attr_s,
                context=ctx_s,
            )
            assert r_unk.results[0].title.endswith(_KEY_B1[-4:])
            assert calls == [_KEY_A2, _KEY_B1]
            # Team Alpha balance was NOT zeroed by unknown 402!
            assert (await repo.limits.get_pool(native_a)).remaining == Decimal("99")  # type: ignore[union-attr]

            # 4. Rotate k_cap -> clears per-key lockout so k_cap is eligible again!
            from polyweb.models.contracts import HealthStatus, ProviderHealth
            from polyweb.models.credentials import CredentialRotate
            from polyweb.services.execution_capacity import read_scrapecreators_leg_quota

            rotated_key = "sc_test_d07_alpha_rotated_0000009"
            await vault.rotate(
                admin,
                k_cap.id,
                CredentialRotate(secret=SecretStr(rotated_key), expected_generation=1),
            )
            gen1_quota = await read_scrapecreators_leg_quota(
                repo, credential_id=k_cap.id, credential_generation=1, pool_id=team_a.id
            )
            gen2_quota = await read_scrapecreators_leg_quota(
                repo, credential_id=k_cap.id, credential_generation=2, pool_id=team_a.id
            )
            assert gen1_quota is not None and gen1_quota.metadata.get("scope") == "key"
            assert gen2_quota is None or gen2_quota.metadata.get("scope") != "key"
            # Mark rotated key healthy (post-rotation probe) so priority 1 outranks priority 3 Beta
            await repo.record_health(
                ProviderHealth(
                    provider="scrapecreators",
                    status=HealthStatus.HEALTHY,
                    checked_at=datetime.now(UTC),
                ),
                credential_id=k_cap.id,
            )

            # 5. Team Alpha team 402 on rotated k_cap -> skips k_sib (0 calls!) -> Team Beta wins
            mode = "team_402"
            calls.clear()

            def team402_handler(request: httpx.Request) -> httpx.Response:
                key = request.headers["x-api-key"]
                calls.append(key)
                if key in (rotated_key, _KEY_A2):
                    return httpx.Response(
                        402,
                        json={
                            "success": False,
                            "credits_charged": 0,
                            "credits_remaining": 0,
                            "error": "insufficient_credits",
                        },
                    )
                return httpx.Response(
                    200,
                    json={
                        "success": True,
                        "credits_charged": 1,
                        "credits_remaining": 48,
                        "results": [{"title": "Beta Won", "url": "https://example.com/beta"}],
                    },
                )

            http._transport = httpx.MockTransport(team402_handler)
            r3 = await execution.search(
                SearchRequest(project_id=proj_a, query="team-402-failover"),
                attribution=attr_s,
                context=ctx_s,
            )
            assert r3.results[0].title == "Beta Won"
            # k_sib (_KEY_A2) received ZERO calls!
            assert calls == [rotated_key, _KEY_B1]
            assert (await repo.limits.get_pool(native_a)).remaining == Decimal("0")  # type: ignore[union-attr]
        finally:
            await execution.aclose()


@pytest.mark.asyncio
async def test_admin_ceilings_unpriced_vault_cap_and_overcharge_route_suspension(
    env: dict[str, Any],
) -> None:
    repo: SQLiteRepository = env["repo"]
    secret_store: EncryptedDbSecretStore = env["secret_store"]
    limits: ProviderLimitsService = env["limits"]
    admin: UserPrincipal = env["admin"]
    member: UserPrincipal = env["member"]
    proj_a: UUID = env["proj_a"]

    settings_svc = SettingsService(repo, rollout_state=ProjectRolloutState.PROJECTS_STRICT)
    # Non-admin member cannot change ceilings (403 AuthorizationDenied)
    with pytest.raises(AuthorizationDenied):
        await settings_svc.update_project_settings(
            member,
            proj_a,
            ProjectSettingsUpdate(
                expected_revision=0,
                execution=ExecutionSettings(
                    scrapecreators_max_credits_per_call=10,
                    scrapecreators_multi_credit_enabled=True,
                ),
            ),
        )

    # Merged cross-field validation rejects setting multi_credit=True while default cap stays 1
    with pytest.raises(SettingsValidationError):
        await settings_svc.update_project_settings(
            admin,
            proj_a,
            ProjectSettingsUpdate(
                expected_revision=0,
                execution=ExecutionSettings(scrapecreators_multi_credit_enabled=True),
            ),
        )

    vault = VaultKeyService(repo, secret_store)
    k_a1 = await vault.create(
        admin,
        VaultKeyCreate(provider_type="scrapecreators", label="Pol1", secret=SecretStr(_KEY_A1)),
    )
    pool_svc = PoolService(repo)
    team = await pool_svc.create_pool(
        admin,
        PoolCreate(
            provider_type="scrapecreators",
            upstream_scope=UpstreamScope.ACCOUNT,
            pool_key="sc-policy-team",
            label="Policy Team",
            constraints=[],
        ),
    )
    await pool_svc.link_scrapecreators_team_credential(admin, team.id, k_a1.id)
    async with repo.session() as session:
        kp = await KeyPoolRepository(session).create(
            credential_id=k_a1.id,
            project_id=proj_a,
            provider_type="scrapecreators",
            created_by=admin.id,
            values=KeyPoolValues(
                label="Policy Vault",
                budget_limit=500_000,
                budget_window_seconds=2_592_000,
                operations=["search", "fetch"],
            ),
        )
        await materialize_pools(session)
        await session.commit()

    native_pid = await _seed_native_balance(
        repo, upstream_pool_id=team.id, remaining=100, now=JUNE_END
    )
    vendor_calls = 0
    overcharge_next = False
    vendor_balance = 100

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal vendor_calls, vendor_balance
        vendor_calls += 1
        if request.url.path == "/v1/instagram/post":
            charged = (
                5
                if overcharge_next
                else (10 if request.url.params.get("download_media") == "true" else 1)
            )
            vendor_balance -= charged
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "credits_charged": charged,
                    "credits_remaining": vendor_balance,
                    "data": {"xdt_shortcode_media": {"id": "p1", "caption": "Post"}},
                },
            )
        vendor_balance -= 1
        return httpx.Response(
            200,
            json={
                "success": True,
                "credits_charged": 1,
                "credits_remaining": vendor_balance,
                "results": [{"title": "Search OK", "url": "https://example.com/s"}],
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        execution = ExecutionService(
            repository=repo, secret_store=secret_store, client=http, limits=limits
        )
        try:
            from polyweb.models.projects import PermissionAction

            attr_f, ctx_f = await _boundary(repo, admin, proj_a, PermissionAction.FETCH_EXECUTE)
            attr_s, ctx_s = await _boundary(repo, admin, proj_a, PermissionAction.SEARCH_EXECUTE)

            dl_req = FetchRequest(
                project_id=proj_a,
                url=AnyHttpUrl("https://www.instagram.com/p/DL1/"),
                provider_options=FetchProviderOptions(
                    scrapecreators=ScrapeCreatorsFetchOptions(download_media=True)
                ),
            )
            # 1. Default ceiling (1, False, False) blocks download_media (10 cr) with 0 vendor calls
            with pytest.raises(LimitDeniedError) as dl_exc:
                await execution.fetch(dl_req, attribution=attr_f, context=ctx_f)
            assert dl_exc.value.error.status_code == 403
            assert vendor_calls == 0

            # 2. Admin raises ceiling -> download_media succeeds; lowering blocks immediately
            res = await settings_svc.update_project_settings(
                admin,
                proj_a,
                ProjectSettingsUpdate(
                    expected_revision=0,
                    execution=ExecutionSettings(
                        scrapecreators_max_credits_per_call=10,
                        scrapecreators_multi_credit_enabled=True,
                    ),
                ),
            )
            await execution.fetch(dl_req, attribution=attr_f, context=ctx_f)
            assert vendor_calls == 1
            await settings_svc.update_project_settings(
                admin,
                proj_a,
                ProjectSettingsUpdate(
                    expected_revision=res.project_revision or 1,
                    execution=ExecutionSettings(
                        scrapecreators_max_credits_per_call=1,
                        scrapecreators_multi_credit_enabled=False,
                    ),
                ),
            )
            with pytest.raises(LimitDeniedError) as lowered_exc:
                await execution.fetch(dl_req, attribution=attr_f, context=ctx_f)
            assert lowered_exc.value.error.status_code == 403
            assert vendor_calls == 1

            # 3. Overcharge detection: reserve 1 credit on instagram.post, vendor bills 5 ->
            #    settles 5 credits, audits overcharge_detected, suspends instagram.post only!
            overcharge_next = True
            base_ig = FetchRequest(
                project_id=proj_a, url=AnyHttpUrl("https://www.instagram.com/p/OVER1/")
            )
            await execution.fetch(base_ig, attribution=attr_f, context=ctx_f)
            assert vendor_calls == 2
            assert (await repo.limits.get_pool(native_pid)).remaining == Decimal("85")  # type: ignore[union-attr]

            # Next call to instagram.post is refused BEFORE vendor I/O (503 route_suspended)
            with pytest.raises(LimitDeniedError) as susp_exc:
                await execution.fetch(base_ig, attribution=attr_f, context=ctx_f)
            assert susp_exc.value.error.status_code == 503
            assert susp_exc.value.error.code == "route_suspended"
            assert vendor_calls == 2

            # Other route (google.search.search) remains operational!
            s_resp = await execution.search(
                SearchRequest(project_id=proj_a, query="other-route-ok"),
                attribution=attr_s,
                context=ctx_s,
            )
            assert s_resp.results[0].title == "Search OK"
            assert vendor_calls == 3

            # Clearing suspension restores instagram.post
            overcharge_next = False
            settlements = SettlementService(repo, limits=limits)
            assert await settlements.clear_route_suspension(
                provider="scrapecreators", route_id="instagram.post", cleared_by=admin.id
            )
            await execution.fetch(base_ig, attribution=attr_f, context=ctx_f)
            assert vendor_calls == 4

            # 4. Unpriced Enterprise against finite vault pool USD budget fails closed (422)
            s_rec = next(r for r in limits.records if r.operation is LimitOperation.SEARCH)
            await limits.update_record(
                LimitRecordUpdate(
                    provider="scrapecreators",
                    operation=LimitOperation.SEARCH,
                    auth_mode=AuthMode.KEYED,
                    version=s_rec.version,
                    conversion_profile=scrapecreators_price_profile("enterprise"),
                )
            )
            with pytest.raises(LimitDeniedError) as unpriced_exc:
                await execution.search(
                    SearchRequest(project_id=proj_a, query="enterprise-capped"),
                    attribution=attr_s,
                    context=ctx_s,
                )
            assert unpriced_exc.value.error.status_code == 422
            assert unpriced_exc.value.error.code == "budget_price_unknown"
            assert vendor_calls == 4
            assert kp.budget_limit == 500_000
        finally:
            await execution.aclose()


@pytest.mark.asyncio
async def test_slow_path_team_mapping_settlement_and_standalone_mcp_restart(
    env: dict[str, Any],
) -> None:
    """Exercise repository.fast=None slow path and standalone MCP restart recovery."""

    repo: SQLiteRepository = env["repo"]
    secret_store: EncryptedDbSecretStore = env["secret_store"]
    limits: ProviderLimitsService = env["limits"]
    admin: UserPrincipal = env["admin"]
    proj_a: UUID = env["proj_a"]

    vault = VaultKeyService(repo, secret_store)
    k1 = await vault.create(
        admin,
        VaultKeyCreate(provider_type="scrapecreators", label="Slow1", secret=SecretStr(_KEY_A1)),
    )
    k2 = await vault.create(
        admin,
        VaultKeyCreate(provider_type="scrapecreators", label="Slow2", secret=SecretStr(_KEY_A2)),
    )
    await _bind_direct(
        repo,
        project_id=proj_a,
        credential_id=k1.id,
        actor_id=admin.id,
        route_label="s1",
        priority=1,
    )
    await _bind_direct(
        repo,
        project_id=proj_a,
        credential_id=k2.id,
        actor_id=admin.id,
        route_label="s2",
        priority=2,
    )

    # Disable fast SQLite executor to force async slow-path policy, mapping, and settlement writes
    saved_fast = repo._fast
    repo._fast = None
    vendor_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal vendor_calls
        vendor_calls += 1
        return httpx.Response(
            200,
            json={
                "success": True,
                "credits_charged": 1,
                "credits_remaining": 49,
                "results": [{"title": "Slow OK", "url": "https://example.com/slow"}],
            },
        )

    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            execution = ExecutionService(
                repository=repo, secret_store=secret_store, client=http, limits=limits
            )
            try:
                from polyweb.models.projects import PermissionAction

                attr_s, ctx_s = await _boundary(
                    repo, admin, proj_a, PermissionAction.SEARCH_EXECUTE
                )
                # 1. Slow path rejects unmapped shared credentials (422, 0 calls)
                with pytest.raises(LimitDeniedError) as unmapped_exc:
                    await execution.search(
                        SearchRequest(project_id=proj_a, query="slow-unmapped"),
                        attribution=attr_s,
                        context=ctx_s,
                    )
                assert unmapped_exc.value.status_code == 422
                assert unmapped_exc.value.error.code == "team_pool_mapping_required"
                assert vendor_calls == 0

                # 2. Explicit ACCOUNT team pool permits slow-path execution + durable settlement
                pool_svc = PoolService(repo)
                team = await pool_svc.create_pool(
                    admin,
                    PoolCreate(
                        provider_type="scrapecreators",
                        upstream_scope=UpstreamScope.ACCOUNT,
                        pool_key="sc-slow-team",
                        label="Slow Team",
                        constraints=[],
                    ),
                )
                await pool_svc.link_scrapecreators_team_credential(admin, team.id, k1.id)
                await pool_svc.link_scrapecreators_team_credential(admin, team.id, k2.id)
                await _seed_native_balance(
                    repo, upstream_pool_id=team.id, remaining=50, now=JUNE_END
                )

                ok_resp = await execution.search(
                    SearchRequest(project_id=proj_a, query="slow-mapped"),
                    attribution=attr_s,
                    context=ctx_s,
                )
                assert ok_resp.results[0].title == "Slow OK"
                assert vendor_calls == 1

                # 3. Verify slow-path _run_write (to_thread) + standalone MCP startup recovery
                settlements = SettlementService(repo, limits=limits, clock=lambda: JUNE_END)
                orphan_aid = "mcp-standalone-orphan"
                await settlements.record_reserved(
                    SettlementReserveInput(
                        attempt_id=orphan_aid,
                        provider="scrapecreators",
                        operation=LimitOperation.SEARCH,
                        auth_mode=AuthMode.KEYED,
                        route_id="google.search.search",
                        project_id=proj_a,
                        credential_id=k1.id,
                        upstream_pool_id=team.id,
                        reserved_native=Decimal("1"),
                        reserved_crd=Decimal("1"),
                        reserved_micros=0,
                        created_at=JUNE_END,
                    )
                )
                from polyweb.mcp.server import _open_generation

                mcp_state: dict[str, Any] = {
                    "repository": repo,
                    "secret_store": None,
                    "limits": None,
                    "execution": None,
                    "observability": None,
                    "stop_limits": asyncio.Event(),
                    "limit_task": None,
                }
                await _open_generation(
                    mcp_state,  # type: ignore[arg-type]
                    http,
                    database=repo.database_path,
                    owns_repository=False,
                )
                try:
                    rec = await settlements.get(orphan_aid)
                    assert rec is not None and rec.state is SettlementState.PENDING
                finally:
                    if mcp_state["execution"] is not None:
                        await mcp_state["execution"].aclose()
            finally:
                await execution.aclose()
    finally:
        repo._fast = saved_fast
