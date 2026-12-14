"""Integration tests for Parallel pool budgets (POLYWEBMCP-21).

- AC #3, #9: an API-key pool runs search and fetch and debits the SKU price
  (turbo search and one extract URL cost $0.001 each), not the catalog default.
- A vendor's own 4xx refusal (402, retried 429) is not billed, so its hold is
  refunded; a 408 or a billed target-site 404 keeps its charge.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from pydantic import AnyHttpUrl, SecretStr

from polyweb.adapters.firecrawl import FirecrawlAdapter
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


@dataclass
class _PoolWorld:
    """One project with one budgeted pool on one provider key, behind a mock transport."""

    boot: Any
    execution: ExecutionService
    pool_id: UUID
    attribution: ExecutionAttribution
    context: ProjectContext

    async def spent_micros(self) -> int:
        async with self.boot.repository.session() as session:
            return await pool_budget_used_micros(session, self.pool_id)


@asynccontextmanager
async def _pool_world(
    tmp_path: Path, provider: str, transport: httpx.MockTransport
) -> AsyncGenerator[_PoolWorld]:
    boot = await bootstrap_fresh_alpha(tmp_path / f"{provider}.db")
    try:
        admin = temp_principal(boot.admin_user)
        store = EncryptedDbSecretStore(boot.repository, SecretCodec(MasterKey(b"0" * 32)))
        project = await ProjectService(boot.repository).create_project(
            admin, ProjectCreate(name="ProjBudget", slug=f"proj-{uuid4().hex[:8]}")
        )
        api_key = await VaultKeyService(boot.repository, store).create(
            admin,
            VaultKeyCreate(
                provider_type=provider,
                label="Budget Key",
                auth_mode=CredentialAuthMode.API_KEY,
                secret=SecretStr("budget-key"),
            ),
        )
        pool = await KeyPoolService(boot.repository).create(
            admin,
            api_key.id,
            KeyPoolCreate(
                label="Budget Pool",
                project_id=project.id,
                budget=PoolBudget(limit=Decimal("10.00"), period="month"),
            ),
        )
        client = httpx.AsyncClient(transport=transport)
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
            yield _PoolWorld(boot, execution, pool.id, attribution, context)
        finally:
            await execution.aclose()
            await client.aclose()
    finally:
        await boot.repository.close()


@pytest.mark.asyncio
async def test_ac3_and_ac9_api_key_only_pool_records_actual_cost(tmp_path: Path) -> None:
    """A turbo search and one extract URL debit their SKU price ($0.001), not $0.005."""
    async with _pool_world(tmp_path, "parallel", _mock_parallel_transport([], [])) as world:
        search = await world.execution.search(
            SearchRequest(project_id=world.context.project_id, query="turbo search"),
            attribution=world.attribution,
            context=world.context,
        )
        assert search.provider == "parallel"
        assert await world.spent_micros() == 1000
        fetch = await world.execution.fetch(
            FetchRequest(
                project_id=world.context.project_id, url=AnyHttpUrl("https://example.com/one")
            ),
            attribution=world.attribution,
            context=world.context,
        )
        assert fetch.provider == "parallel"
        assert await world.spent_micros() == 2000


async def _pool_spend_after_one_failed_call(
    tmp_path: Path,
    provider: str,
    reply: httpx.Response,
    request: Callable[[UUID], SearchRequest | FetchRequest],
) -> int:
    """Run one call that the provider answers with ``reply``; return the pool's spend."""
    transport = httpx.MockTransport(lambda _: reply)
    async with _pool_world(tmp_path, provider, transport) as world:
        call = request(world.context.project_id)
        with pytest.raises(ProviderOperationError):
            if isinstance(call, SearchRequest):
                await world.execution.search(
                    call, attribution=world.attribution, context=world.context
                )
            else:
                await world.execution.fetch(
                    call, attribution=world.attribution, context=world.context
                )
        return await world.spent_micros()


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
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Firecrawl bills a scraped page whose site answered 404, so the hold is not refunded."""

    class _ScrapedNotFound:
        async def scrape(self, **_kwargs: Any) -> dict[str, Any]:
            return {"markdown": "Not Found", "metadata": {"statusCode": 404, "error": "Not Found"}}

    monkeypatch.setattr(FirecrawlAdapter, "_build_sdk", lambda *_args: _ScrapedNotFound())
    spent = await _pool_spend_after_one_failed_call(
        tmp_path,
        "firecrawl",
        httpx.Response(500),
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


@pytest.mark.parametrize(
    ("extra_sku", "expected"),
    [
        ({"sku": "SKU_SEARCH_ADDITIONAL_RESULTS", "count": 5}, Decimal("0.010")),
        ({"sku": "sku_search_additional_results", "count": 4.5}, Decimal("0.010")),
        ({"sku": "sku_search_additional_results", "count": True}, Decimal("0.005")),
    ],
)
def test_usage_event_cost_usd_counts_additional_results_safely(
    extra_sku: dict[str, object], expected: Decimal
) -> None:
    """SKU names match in any case; a fractional count rounds up and a bool counts as zero."""
    event = UsageEvent(
        provider="parallel",
        operation=UsageOperation.SEARCH,
        units=Decimal(6),
        unit_kind=UnitKind.REQUEST,
        observed_at=datetime(2026, 12, 14, tzinfo=UTC),
        metadata={
            "mode": "omitted",
            "extra_bundles": 0,
            "skus": [{"sku": "sku_search", "count": 1}, extra_sku],
        },
    )
    assert usage_event_cost_usd(event) == expected
