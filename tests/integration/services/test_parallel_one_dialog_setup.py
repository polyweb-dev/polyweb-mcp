"""Integration test for the one-dialog Parallel setup (POLYWEBMCP-21).

Parallel's OAuth grant is balance-read only (the live API answers 401 when the
token is sent to /v1/search or /v1/extract). The Add Parallel key dialog
therefore creates two vault keys at once: the API key, which becomes the
project's only Parallel pool and runs search and fetch, and an optional OAuth
key that is never pooled and only reads the account balance.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import pytest
from pydantic import AnyHttpUrl, SecretStr

from polyweb.infrastructure.cryptography import MasterKey, SecretCodec
from polyweb.infrastructure.encrypted_store import EncryptedDbSecretStore
from polyweb.models.contracts import (
    FetchRequest,
    SearchRequest,
    UnitKind,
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
from polyweb.models.schema_enums import OAuthGrantStatus
from polyweb.models.vault import KeyPoolCreate, VaultKeyCreate
from polyweb.persistence.key_pools import KeyPoolRepository
from polyweb.persistence.oauth_grants import CredentialOAuthGrantRow, oauth_secret_slot
from polyweb.services.control_errors import ResourceConflict, ResourceInvalid
from polyweb.services.execution import ExecutionService
from polyweb.services.key_pools import KeyPoolService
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
async def test_api_key_pool_runs_calls_and_oauth_key_reads_the_balance(tmp_path: Path) -> None:
    boot = await bootstrap_fresh_alpha(tmp_path / "one-dialog.db")
    try:
        admin = temp_principal(boot.admin_user)
        store = EncryptedDbSecretStore(boot.repository, SecretCodec(MasterKey(b"0" * 32)))
        vault = VaultKeyService(boot.repository, store)
        pools_svc = KeyPoolService(boot.repository)
        project = await ProjectService(boot.repository).create_project(
            admin, ProjectCreate(name="ProjParallel", slug=f"proj-{uuid4().hex[:8]}")
        )
        api_key = await vault.create(
            admin,
            VaultKeyCreate(
                provider_type="parallel",
                label="Parallel key",
                auth_mode=CredentialAuthMode.API_KEY,
                secret=SecretStr("my-api-key"),
            ),
        )
        oauth_key = await vault.create(
            admin,
            VaultKeyCreate(
                provider_type="parallel",
                label="Parallel key balance",
                auth_mode=CredentialAuthMode.OAUTH,
            ),
        )
        async with boot.repository.session() as session:
            session.add(
                CredentialOAuthGrantRow(
                    credential_id=str(oauth_key.id),
                    auth_mode="oauth",
                    credential_generation=1,
                    token_generation=1,
                    status=OAuthGrantStatus.CONNECTED.value,
                    updated_at=datetime.now(UTC).isoformat(),
                    version=1,
                )
            )
            await session.commit()
        await store.set(oauth_secret_slot(oauth_key.id, "access", 1), "oauth-token-secret")
        await pools_svc.create(
            admin, api_key.id, KeyPoolCreate(label="Parallel pool", project_id=project.id)
        )

        # The project holds exactly one Parallel pool, and it is the API key's.
        async with boot.repository.session() as session:
            pools = await KeyPoolRepository(session).list_for_project(project.id)
        assert [pool.credential_id for pool in pools] == [api_key.id]
        view = next(p for p in await pools_svc.projects(admin) if p.id == project.id)
        assert "parallel" not in view.available_providers

        search_headers: list[dict[str, str]] = []
        extract_headers: list[dict[str, str]] = []
        client = httpx.AsyncClient(
            transport=_mock_parallel_transport(search_headers, extract_headers)
        )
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
            await execution.search(
                SearchRequest(project_id=project.id, query="q"),
                attribution=attribution,
                context=context,
            )
            await execution.fetch(
                FetchRequest(project_id=project.id, url=AnyHttpUrl("https://example.com/one")),
                attribution=attribution,
                context=context,
            )
            # Calls carry only the API key; the balance token never reaches /v1/*.
            sent = search_headers + extract_headers
            assert [headers["x-api-key"] for headers in sent] == ["my-api-key", "my-api-key"]
            assert all("oauth-token-secret" not in str(headers) for headers in sent)

            result = await execution.sync_vault_key_limits(
                "parallel", oauth_key.id, datetime.now(UTC)
            )
            assert result.status == "synced", result
            balances = {
                item.key_id: item for item in await execution.vault_key_usage("parallel", admin.id)
            }
            balance = balances[oauth_key.id].balance
            assert balance is not None
            assert balance.remaining == Decimal("25")
            assert balance.native_unit is UnitKind.USD
        finally:
            await execution.aclose()
            await client.aclose()
    finally:
        await boot.repository.close()


@pytest.mark.asyncio
async def test_a_new_pool_names_the_rule_it_breaks(tmp_path: Path) -> None:
    boot = await bootstrap_fresh_alpha(tmp_path / "pool-conflicts.db")
    try:
        admin = temp_principal(boot.admin_user)
        store = EncryptedDbSecretStore(boot.repository, SecretCodec(MasterKey(b"0" * 32)))
        vault = VaultKeyService(boot.repository, store)
        pools = KeyPoolService(boot.repository)
        project = await ProjectService(boot.repository).create_project(
            admin, ProjectCreate(name="ProjConflict", slug=f"proj-{uuid4().hex[:8]}")
        )
        first, second = [
            await vault.create(
                admin,
                VaultKeyCreate(
                    provider_type="parallel",
                    label=label,
                    auth_mode=CredentialAuthMode.API_KEY,
                    secret=SecretStr(f"secret-{label}"),
                ),
            )
            for label in ("first", "second")
        ]
        await pools.create(admin, first.id, KeyPoolCreate(label="Leftover"))
        with pytest.raises(ResourceConflict) as name_taken:
            await pools.create(
                admin, first.id, KeyPoolCreate(label="Leftover", project_id=project.id)
            )
        assert name_taken.value.code == "POOL_NAME_TAKEN"

        await pools.create(admin, first.id, KeyPoolCreate(label="Live", project_id=project.id))
        with pytest.raises(ResourceConflict) as taken:
            await pools.create(
                admin, second.id, KeyPoolCreate(label="Other", project_id=project.id)
            )
        assert taken.value.code == "PROJECT_HAS_PROVIDER_POOL"
    finally:
        await boot.repository.close()


@pytest.mark.asyncio
async def test_oauth_balance_only_key_cannot_back_a_pool_server_side(tmp_path: Path) -> None:
    """PR #199 Blocker #3: Parallel's balance-only OAuth key must be rejected by KeyPoolService."""
    boot = await bootstrap_fresh_alpha(tmp_path / "oauth-pool-reject.db")
    try:
        admin = temp_principal(boot.admin_user)
        store = EncryptedDbSecretStore(boot.repository, SecretCodec(MasterKey(b"0" * 32)))
        vault = VaultKeyService(boot.repository, store)
        pools = KeyPoolService(boot.repository)
        project = await ProjectService(boot.repository).create_project(
            admin, ProjectCreate(name="ProjOAuthReject", slug=f"proj-{uuid4().hex[:8]}")
        )
        oauth_key = await vault.create(
            admin,
            VaultKeyCreate(
                provider_type="parallel",
                label="Parallel balance",
                auth_mode=CredentialAuthMode.OAUTH,
            ),
        )
        with pytest.raises((ResourceInvalid, ResourceConflict)):
            await pools.create(
                admin, oauth_key.id, KeyPoolCreate(label="Illegal", project_id=project.id)
            )
    finally:
        await boot.repository.close()


@pytest.mark.asyncio
async def test_assigning_pool_to_project_with_provider_pool_names_conflict_code(
    tmp_path: Path,
) -> None:
    """PR #199 Major #8: assign() must emit PROJECT_HAS_PROVIDER_POOL, not generic POOL_CONFLICT."""
    boot = await bootstrap_fresh_alpha(tmp_path / "assign-conflict.db")
    try:
        admin = temp_principal(boot.admin_user)
        store = EncryptedDbSecretStore(boot.repository, SecretCodec(MasterKey(b"0" * 32)))
        vault = VaultKeyService(boot.repository, store)
        pools = KeyPoolService(boot.repository)
        project = await ProjectService(boot.repository).create_project(
            admin, ProjectCreate(name="ProjAssignConflict", slug=f"proj-{uuid4().hex[:8]}")
        )
        first, second = [
            await vault.create(
                admin,
                VaultKeyCreate(
                    provider_type="parallel",
                    label=label,
                    auth_mode=CredentialAuthMode.API_KEY,
                    secret=SecretStr(f"secret-{label}"),
                ),
            )
            for label in ("first", "second")
        ]
        await pools.create(admin, first.id, KeyPoolCreate(label="Live", project_id=project.id))
        unassigned = await pools.create(admin, second.id, KeyPoolCreate(label="Waiting"))
        with pytest.raises(ResourceConflict) as conflict:
            await pools.assign(admin, unassigned.id, project.id)
        assert conflict.value.code == "PROJECT_HAS_PROVIDER_POOL"
    finally:
        await boot.repository.close()
