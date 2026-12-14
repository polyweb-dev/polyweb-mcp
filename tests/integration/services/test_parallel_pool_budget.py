"""Integration tests for Parallel pool budgets (POLYWEBMCP-21).

- AC #3, #9: an API-key pool runs search and fetch and debits the SKU price
  (turbo search and one extract URL cost $0.001 each), not the catalog default.
- AC #8: removing, deleting and re-adding the pool leaves no stale state.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from pydantic import AnyHttpUrl, SecretStr

from polyweb.adapters.parallel import usage_event_cost_usd
from polyweb.infrastructure.cryptography import MasterKey, SecretCodec
from polyweb.infrastructure.encrypted_store import EncryptedDbSecretStore
from polyweb.infrastructure.resilience import ProviderOperationError
from polyweb.models.contracts import (
    FetchRequest,
    SearchRequest,
    UnitKind,
    UsageEvent,
    UsageOperation,
)
from polyweb.models.credentials import CredentialAuthMode
from polyweb.models.observability import ActorType, ExecutionAttribution
from polyweb.models.projects import (
    DEFAULT_INSTALLATION_ACCOUNT_ID,
    HumanPrincipal,
    PermissionAction,
    ProjectContext,
    ProjectCreate,
)
from polyweb.models.vault import KeyPoolCreate, PoolBudget, VaultKeyCreate
from polyweb.persistence.key_pools import KeyPoolRepository
from polyweb.services.execution import ExecutionService
from polyweb.services.key_pools import KeyPoolService
from polyweb.services.pool_budget import pool_budget_used_micros
from polyweb.services.projects import ProjectService
from polyweb.services.provider_limits import (
    ProviderLimitsService,
)
from polyweb.services.vault_keys import VaultKeyService
from tests.fixtures.alpha_fixtures import bootstrap_fresh_alpha
from tests.fixtures.auth import temp_principal


def _parallel_search_payload() -> dict[str, Any]:
    return {
        "search_id": "search-parallel-test",
        "results": [
            {
                "url": "https://example.com/one",
                "title": "One",
                "excerpts": ["Excerpt one"],
            }
        ],
        "usage": [{"sku": "SEARCH_QUERY_TURBO", "count": 1}],
    }


def _parallel_extract_payload() -> dict[str, Any]:
    return {
        "extract_id": "extract-parallel-test",
        "results": [
            {
                "url": "https://example.com/one",
                "full_content": "Extracted text content",
            }
        ],
        "usage": [{"sku": "EXTRACT_URL", "count": 1}],
    }


def _mock_parallel_transport(
    search_headers: list[dict[str, str]],
    extract_headers: list[dict[str, str]],
) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        headers_dict = dict(request.headers)
        if "/v1/search" in path:
            search_headers.append(headers_dict)
            return httpx.Response(200, json=_parallel_search_payload())
        if "/v1/extract" in path:
            extract_headers.append(headers_dict)
            return httpx.Response(200, json=_parallel_extract_payload())
        if "/account/service/v1/balance" in path:
            return httpx.Response(
                200,
                json={
                    "org_id": "org-parallel",
                    "credit_balance_cents": 2500,
                    "pending_debit_balance_cents": 0,
                    "will_invoice": False,
                },
            )
        return httpx.Response(404)

    return httpx.MockTransport(handler)


@pytest.mark.asyncio
async def test_ac3_and_ac9_api_key_only_pool_records_actual_cost(tmp_path: Path) -> None:
    boot = await bootstrap_fresh_alpha(tmp_path / "ac3.db")
    try:
        admin = temp_principal(boot.admin_user)
        codec = SecretCodec(MasterKey(b"0" * 32))
        store = EncryptedDbSecretStore(boot.repository, codec)
        vault = VaultKeyService(boot.repository, store)
        project_svc = ProjectService(boot.repository)
        pools_svc = KeyPoolService(boot.repository)

        project = await project_svc.create_project(
            admin, ProjectCreate(name="ProjAPIKey", slug=f"proj-{uuid4().hex[:8]}")
        )
        api_key = await vault.create(
            admin,
            VaultKeyCreate(
                provider_type="parallel",
                label="Parallel Key",
                auth_mode=CredentialAuthMode.API_KEY,
                secret=SecretStr("my-api-key"),
            ),
        )

        pool = await pools_svc.create(
            admin,
            api_key.id,
            KeyPoolCreate(
                label="API Key Pool",
                project_id=project.id,
                budget=PoolBudget(limit=Decimal("10.00"), period="month"),
            ),
        )

        search_headers: list[dict[str, str]] = []
        extract_headers: list[dict[str, str]] = []
        mock_client = httpx.AsyncClient(
            transport=_mock_parallel_transport(search_headers, extract_headers)
        )

        limits = ProviderLimitsService(boot.repository.limits)
        await limits.initialize()
        exec_svc = ExecutionService(
            repository=boot.repository,
            secret_store=store,
            client=mock_client,
            limits=limits,
        )

        context = ProjectContext(
            account_id=DEFAULT_INSTALLATION_ACCOUNT_ID,
            project_id=project.id,
            principal=HumanPrincipal(user_id=admin.id, session_id=uuid4()),
            effective_permissions=frozenset(
                {PermissionAction.SEARCH_EXECUTE, PermissionAction.FETCH_EXECUTE}
            ),
            policy_revision=1,
        )

        attr = ExecutionAttribution(
            project_id=project.id, actor_type=ActorType.HUMAN, actor_id=admin.id
        )

        # Execute search (turbo cost is $0.001)
        search_res = await exec_svc.search(
            SearchRequest(project_id=project.id, query="turbo search"),
            attribution=attr,
            context=context,
        )
        assert search_res.provider == "parallel"

        # Check that actual cost is $0.001 (1000 micro-dollars) in pool budget usage
        async with boot.repository.session() as session:
            used_micros = await pool_budget_used_micros(session, pool.id)
            assert used_micros == 1000  # $0.001 = 1000 microdollars, NOT 5000 (default)

        # Execute fetch (1 URL cost is $0.001)
        fetch_res = await exec_svc.fetch(
            FetchRequest(project_id=project.id, url=AnyHttpUrl("https://example.com/one")),
            attribution=attr,
            context=context,
        )
        assert fetch_res.provider == "parallel"

        # Check that cumulative cost is $0.002 (2000 microdollars)
        async with boot.repository.session() as session:
            used_micros = await pool_budget_used_micros(session, pool.id)
            assert used_micros == 2000  # 1000 search + 1000 fetch = 2000 micros

        # Verify KeyPoolService view reflects actual budget_used_usd
        pool_read = await pools_svc.get(admin, pool.id)
        assert pool_read.budget_used_usd == Decimal("0.002")

        await exec_svc.aclose()
        await mock_client.aclose()
    finally:
        await boot.repository.close()


@pytest.mark.asyncio
async def test_ac8_removing_deleting_readding_pools_leaves_no_stale_state(tmp_path: Path) -> None:
    boot = await bootstrap_fresh_alpha(tmp_path / "ac8.db")
    try:
        admin = temp_principal(boot.admin_user)
        codec = SecretCodec(MasterKey(b"0" * 32))
        store = EncryptedDbSecretStore(boot.repository, codec)
        vault = VaultKeyService(boot.repository, store)
        project_svc = ProjectService(boot.repository)
        pools_svc = KeyPoolService(boot.repository)

        project = await project_svc.create_project(
            admin, ProjectCreate(name="ProjLifecycle", slug=f"proj-{uuid4().hex[:8]}")
        )
        api_key = await vault.create(
            admin,
            VaultKeyCreate(
                provider_type="parallel",
                label="Parallel Key",
                auth_mode=CredentialAuthMode.API_KEY,
                secret=SecretStr("my-api-key"),
            ),
        )

        # Create and assign pool
        pool = await pools_svc.create(
            admin,
            api_key.id,
            KeyPoolCreate(
                label="Pool 1",
                project_id=project.id,
                budget=PoolBudget(limit=Decimal("10.00"), period="month"),
            ),
        )

        # Unassign pool (removes from project)
        await pools_svc.assign(admin, pool.id, None)
        unassigned_pool = await pools_svc.get(admin, pool.id)
        assert unassigned_pool.project_id is None

        # Project now has Parallel available again
        projects = await pools_svc.projects(admin)
        proj_view = next(p for p in projects if p.id == project.id)
        assert "parallel" in proj_view.available_providers

        # Re-assign pool
        await pools_svc.assign(admin, pool.id, project.id)
        reassigned_pool = await pools_svc.get(admin, pool.id)
        assert reassigned_pool.project_id == project.id

        # Delete pool
        await pools_svc.delete(admin, pool.id)
        async with boot.repository.session() as session:
            assert await KeyPoolRepository(session).list_for_project(project.id) == []

        # Re-add pool
        new_pool = await pools_svc.create(
            admin,
            api_key.id,
            KeyPoolCreate(
                label="Pool Recreated",
                project_id=project.id,
                budget=PoolBudget(limit=Decimal("15.00"), period="month"),
            ),
        )
        assert new_pool.project_id == project.id
        assert new_pool.label == "Pool Recreated"
    finally:
        await boot.repository.close()


async def _pool_spend_after_one_failed_call(
    tmp_path: Path,
    provider: str,
    reply: httpx.Response,
    request: Callable[[UUID], SearchRequest | FetchRequest],
) -> int:
    """Run one call that the provider answers with ``reply``; return the pool's spend."""
    boot = await bootstrap_fresh_alpha(tmp_path / f"{provider}-failed.db")
    try:
        admin = temp_principal(boot.admin_user)
        store = EncryptedDbSecretStore(boot.repository, SecretCodec(MasterKey(b"0" * 32)))
        project = await ProjectService(boot.repository).create_project(
            admin, ProjectCreate(name="ProjFailed", slug=f"proj-{uuid4().hex[:8]}")
        )
        api_key = await VaultKeyService(boot.repository, store).create(
            admin,
            VaultKeyCreate(
                provider_type=provider,
                label="Failing Key",
                auth_mode=CredentialAuthMode.API_KEY,
                secret=SecretStr("failing-key"),
            ),
        )
        pool = await KeyPoolService(boot.repository).create(
            admin,
            api_key.id,
            KeyPoolCreate(
                label="Failing Pool",
                project_id=project.id,
                budget=PoolBudget(limit=Decimal("10.00"), period="month"),
            ),
        )
        client = httpx.AsyncClient(transport=httpx.MockTransport(lambda _: reply))
        limits = ProviderLimitsService(boot.repository.limits)
        await limits.initialize()
        execution = ExecutionService(
            repository=boot.repository, secret_store=store, client=client, limits=limits
        )
        context = ProjectContext(
            account_id=DEFAULT_INSTALLATION_ACCOUNT_ID,
            project_id=project.id,
            principal=HumanPrincipal(user_id=admin.id, session_id=uuid4()),
            effective_permissions=frozenset(
                {PermissionAction.SEARCH_EXECUTE, PermissionAction.FETCH_EXECUTE}
            ),
            policy_revision=1,
        )
        attribution = ExecutionAttribution(
            project_id=project.id, actor_type=ActorType.HUMAN, actor_id=admin.id
        )
        try:
            call = request(project.id)
            with pytest.raises(ProviderOperationError):
                if isinstance(call, SearchRequest):
                    await execution.search(call, attribution=attribution, context=context)
                else:
                    await execution.fetch(call, attribution=attribution, context=context)
            async with boot.repository.session() as session:
                return await pool_budget_used_micros(session, pool.id)
        finally:
            await execution.aclose()
            await client.aclose()
    finally:
        await boot.repository.close()


@pytest.mark.asyncio
async def test_a_parallel_402_is_not_counted_against_the_pool_budget(tmp_path: Path) -> None:
    """Parallel refusing a call for insufficient balance charges nothing, so the budget stays 0."""
    spent = await _pool_spend_after_one_failed_call(
        tmp_path,
        "parallel",
        httpx.Response(402, json={"error": "insufficient_balance"}),
        lambda project_id: SearchRequest(project_id=project_id, query="refused"),
    )
    assert spent == 0


@pytest.mark.asyncio
async def test_a_billed_firecrawl_document_with_a_target_404_keeps_its_charge(
    tmp_path: Path,
) -> None:
    """Firecrawl bills a scraped page whose site answered 404, so the hold is not refunded."""
    spent = await _pool_spend_after_one_failed_call(
        tmp_path,
        "firecrawl",
        httpx.Response(
            200,
            json={
                "success": True,
                "data": {
                    "markdown": "Not Found",
                    "metadata": {"statusCode": 404, "error": "Not Found"},
                },
            },
        ),
        lambda project_id: FetchRequest(
            project_id=project_id, url=AnyHttpUrl("https://example.com/missing")
        ),
    )
    assert spent > 0


@pytest.mark.asyncio
async def test_a_serper_402_refusal_is_not_counted_against_the_pool_budget(
    tmp_path: Path,
) -> None:
    """PR #198 Major #1: 4xx refusals raised inside runner.run (Serper/SDKs) must refund pools."""
    spent = await _pool_spend_after_one_failed_call(
        tmp_path,
        "serper",
        httpx.Response(402, json={"message": "Not enough credits"}),
        lambda project_id: SearchRequest(project_id=project_id, query="refused"),
    )
    assert spent == 0


@pytest.mark.asyncio
async def test_a_retried_parallel_429_is_not_counted_against_the_pool_budget(
    tmp_path: Path,
) -> None:
    """PR #198 Major #1: retried vendor 429 attempts must refund pool holds, not debit retries."""
    spent = await _pool_spend_after_one_failed_call(
        tmp_path,
        "parallel",
        httpx.Response(429, headers={"Retry-After": "0"}, json={"error": "rate_limited"}),
        lambda project_id: SearchRequest(project_id=project_id, query="rate-limited"),
    )
    assert spent == 0


@pytest.mark.asyncio
async def test_a_parallel_408_request_timeout_keeps_its_pool_budget_hold(
    tmp_path: Path,
) -> None:
    """PR #198 Minor #6: HTTP 408 Request Timeout is uncertain, not a guaranteed free refusal."""
    spent = await _pool_spend_after_one_failed_call(
        tmp_path,
        "parallel",
        httpx.Response(408, json={"error": "request_timeout"}),
        lambda project_id: SearchRequest(project_id=project_id, query="timeout"),
    )
    assert spent > 0


def test_usage_event_cost_usd_preserves_explicit_advanced_mode() -> None:
    """PR #198 Major #3: explicit advanced mode is not clobbered by substring SKU matches."""
    now = datetime(2026, 12, 14, tzinfo=UTC)
    explicit_advanced = UsageEvent(
        provider="parallel",
        operation=UsageOperation.SEARCH,
        units=Decimal(1),
        unit_kind=UnitKind.REQUEST,
        observed_at=now,
        metadata={
            "mode": "advanced",
            "extra_bundles": 0,
            "skus": [{"sku": "sku_search_fast_path", "count": 1}],
        },
    )
    assert usage_event_cost_usd(explicit_advanced) == Decimal("0.005")


def test_usage_event_cost_usd_prices_additional_result_skus() -> None:
    """PR #198 Major #3: Parallel's sku_search_additional_results count must be priced."""
    now = datetime(2026, 12, 14, tzinfo=UTC)
    with_extra_results = UsageEvent(
        provider="parallel",
        operation=UsageOperation.SEARCH,
        units=Decimal(6),
        unit_kind=UnitKind.REQUEST,
        observed_at=now,
        metadata={
            "mode": "omitted",
            "extra_bundles": 0,
            "skus": [
                {"sku": "sku_search", "count": 1},
                {"sku": "sku_search_additional_results", "count": 5},
            ],
        },
    )
    assert usage_event_cost_usd(with_extra_results) == Decimal("0.010")
