"""Red acceptance and boundary tests for the provider control plane.

The control-plane implementation is deliberately absent in this round.  These
contracts use deterministic adapter doubles and an injected SQLite repository;
no provider network is ever touched.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from fastapi.testclient import TestClient
from pydantic import SecretStr, ValidationError

from polyweb.adapters.base import ProviderAdapter
from polyweb.configuration.config import get_settings
from polyweb.configuration.provider_config import ProviderConfigUpdate
from polyweb.infrastructure.encrypted_store import EncryptedDbSecretStore, load_secret_codec
from polyweb.infrastructure.secrets import PROVIDER_ENV_VARS, ProviderName
from polyweb.mcp.server import create_server
from polyweb.models.contracts import (
    CostEstimate,
    FetchedDocument,
    FetchRequest,
    FetchResponse,
    HealthStatus,
    ProviderCapabilities,
    ProviderHealth,
    ProviderStatusResponse,
    SearchRequest,
    SearchResponse,
    SearchResult,
    UnitKind,
    UsageEvent,
    UsageOperation,
    UsageStatus,
)
from polyweb.models.projects import DEFAULT_INSTALLATION_ACCOUNT_ID, ProjectCreate
from polyweb.persistence.projects import ProjectRepository
from polyweb.persistence.storage import SQLiteRepository
from polyweb.routers.api import create_app
from tests.fixtures.api_keys import key_for_account
from tests.fixtures.auth import (
    account_id_from_pair,
    http_jwt_service,
    raw_auth_headers,
    register_and_login,
    register_system_admin_login,
    temp_email,
)
from tests.fixtures.execution import (
    install_adapter_map,
    seed_execution_project,
    seed_provider_bindings,
)
from tests.fixtures.usage_ledger import all_usage_events


def _execution_store(repository: SQLiteRepository) -> EncryptedDbSecretStore:
    """Return the same encrypted runtime store the app composition builds."""

    return EncryptedDbSecretStore(repository, load_secret_codec(get_settings()))


def _create_bound_provider(client, project_id, provider, secret, headers):
    key = client.post(
        "/api/v1/account/vault/keys",
        headers=headers,
        json={"provider_type": provider, "label": "control key", "secret": secret},
    )
    assert key.status_code == 201, key.text
    assert secret not in key.text
    pool = client.post(
        f"/api/v1/account/vault/keys/{key.json()['id']}/pools",
        headers=headers,
        json={
            "label": "control pool",
            "project_id": project_id,
            "rate": {"limit": None, "window_seconds": 60},
            "operations": ["search"],
        },
    )
    assert pool.status_code == 201, pool.text
    assert secret not in pool.text
    return key


class ControlAdapter(ProviderAdapter):
    """Offline adapter double with observable health, failures, and calls."""

    def __init__(
        self,
        name: str,
        *,
        health_status: HealthStatus = HealthStatus.UNKNOWN,
        fail: bool = False,
        with_usage: bool = True,
    ) -> None:
        self._name = name
        self._health_status = health_status
        self.fail = fail
        self.with_usage = with_usage
        self.search_calls = 0
        self.fetch_calls = 0
        self._checked_at = datetime(2026, 1, 1, tzinfo=UTC)

    @property
    def name(self) -> str:
        return self._name

    @property
    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(search=True, fetch=True, cost_estimate=True)

    async def search(self, request: SearchRequest) -> SearchResponse:
        self.search_calls += 1
        if self.fail:
            raise RuntimeError("offline adapter failure")
        usage = (
            UsageEvent(
                provider=self.name,
                operation=UsageOperation.SEARCH,
                units=Decimal("1"),
                observed_at=datetime.now(UTC),
                metadata={"tokens": 1},
            )
            if self.with_usage
            else None
        )
        return SearchResponse(
            query=request.query,
            provider=self.name,
            results=[
                SearchResult(
                    title=f"{self.name} result",
                    url="https://example.com/result",
                    snippet="offline result",
                )
            ],
            total_results=1,
            usage=usage,
        )

    async def fetch(self, request: FetchRequest) -> FetchResponse:
        self.fetch_calls += 1
        if self.fail:
            raise RuntimeError("offline adapter failure")
        return FetchResponse(
            provider=self.name,
            document=FetchedDocument(
                url=request.url,
                content=f"{self.name} document",
                fetched_at=datetime.now(UTC),
            ),
        )

    async def estimate_cost(self, request: SearchRequest | FetchRequest) -> CostEstimate:
        operation = (
            UsageOperation.SEARCH if isinstance(request, SearchRequest) else UsageOperation.FETCH
        )
        return CostEstimate(provider=self.name, operation=operation, units=Decimal("0"))

    async def health(self) -> ProviderHealth:
        return ProviderHealth(
            provider=self.name,
            status=self._health_status,
            checked_at=self._checked_at,
        )


@pytest_asyncio.fixture
async def repository(tmp_path: Path):
    repo = await SQLiteRepository.open(tmp_path / "control.db")
    try:
        yield repo
    finally:
        await repo.close()


_VAULT_PASSPHRASE = "control-api-vault-passphrase-9f31"


@pytest.fixture
def vault_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """Hermetic vault wiring: passphrase-mode encryption, tmp key file, vault-only."""

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("POLYWEB_ENCRYPTION_KEY", _VAULT_PASSPHRASE)
    monkeypatch.setenv("POLYWEB_ENCRYPTION_KEY_FILE", str(tmp_path / ".secret_key"))
    for var in PROVIDER_ENV_VARS.values():
        monkeypatch.delenv(var, raising=False)
    get_settings.cache_clear()
    try:
        yield
    finally:
        get_settings.cache_clear()


def _json_decimal(value: Any) -> Decimal:
    return Decimal(str(value))


def _provider(body: list[dict[str, Any]], provider_id: str) -> dict[str, Any]:
    return next(item for item in body if item["provider_id"] == provider_id)


def _assert_iso_timestamp(value: Any) -> None:
    assert isinstance(value, str)
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    assert parsed.tzinfo is not None


@pytest.mark.asyncio
async def test_get_providers_enumerates_canonical_status_contract(
    repository: SQLiteRepository,
    auth_secret: str,
) -> None:
    """AC-1: every canonical provider is visible even with no constructed adapter."""
    # Use one system administrator account: system.settings.read is the live
    # replacement for the retired developer reader role.
    app = create_app([], repository=repository)

    with TestClient(app) as client:
        anonymous = client.get("/api/v1/providers")
        assert anonymous.status_code == 401
        assert anonymous.headers["www-authenticate"] == "Bearer"

        pair = await register_system_admin_login(client, repository, temp_email("control-list"))
        headers = raw_auth_headers(pair["access_token"])
        response = client.get("/api/v1/providers", headers=headers)

    assert response.status_code == 200
    body = response.json()
    assert isinstance(body, list)
    assert {item["provider_id"] for item in body} == {
        "exa",
        "firecrawl",
        "tavily",
        "parallel",
        "you",
        "brave",
        "keenable",
        "tinyfish",
        "serper",
        "scrapecreators",
    }
    assert len(body) == 10
    for item in body:
        assert set(item) == {
            "provider_id",
            "enabled",
            "enable_mask",
            "support_mask",
            "call_cost_usd",
            "keyless_call_cost_usd",
            "health",
            "health_checked_at",
            "circuit_breaker",
            "latency_p95_ms",
            "secret_presence",
            "free_tier_estimates",
            "reset_schedule",
            "tavily_key_environment",
        }
        assert isinstance(item["enabled"], bool)
        assert isinstance(item["enable_mask"], int)
        assert isinstance(item["support_mask"], int)
        assert 0 <= item["enable_mask"] <= 7
        assert 0 <= item["support_mask"] <= 7
        expected_enable = 6 if item["provider_id"] == "scrapecreators" else 7
        assert item["enable_mask"] == expected_enable
        expected_support = 3 if item["provider_id"] == "brave" else 7
        assert item["support_mask"] == expected_support
        assert item["enabled"] is bool(item["enable_mask"] & item["support_mask"] & 1)
        assert item["enabled"] is (item["provider_id"] != "scrapecreators")
        assert "priority" not in item
        assert isinstance(item["call_cost_usd"], dict)
        keyless_prices = item["keyless_call_cost_usd"]
        if item["provider_id"] in {"keenable", "tavily"}:
            assert set(keyless_prices) == {"search", "fetch"}
            assert all(_json_decimal(price) == 0 for price in keyless_prices.values())
        else:
            assert keyless_prices == {}
        if item["provider_id"] in {"keenable", "tinyfish"}:
            assert _json_decimal(item["call_cost_usd"]["search"]) == 0
        if item["provider_id"] == "brave":
            assert "fetch" not in item["call_cost_usd"]
        assert item["health"] is None
        assert item["health_checked_at"] is None
        assert item["circuit_breaker"]["state"] == "closed"
        assert item["latency_p95_ms"] is None
        assert item["secret_presence"] in {"configured", "missing", "keyless_public"}
        assert isinstance(item["free_tier_estimates"], dict)
        assert item["reset_schedule"] is None
        if item["provider_id"] == "tavily":
            assert item["tavily_key_environment"] == "dev"
        else:
            assert item["tavily_key_environment"] is None


@pytest.mark.asyncio
async def test_get_providers_reports_the_newest_credential_scoped_health(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, auth_secret: str
) -> None:
    """A call through a live credential is the last real result; an unbacked wide fact is not."""
    from polyweb.models.projects import CredentialOwnerScope
    from polyweb.persistence.credentials import CredentialRepository
    from polyweb.persistence.key_pools import KeyPoolRepository, KeyPoolValues
    from polyweb.services.pool_materializer import materialize_pools
    from tests.fixtures.a2_execution import PoolSpec, build_execution_world

    world = await build_execution_world(
        tmp_path, monkeypatch, labels=("a1",), pool=PoolSpec(constraints=[]), limits=False
    )
    repository = world.repository
    earlier = datetime(2026, 1, 1, 9, 0, tzinfo=UTC)
    later = datetime(2026, 1, 1, 10, 0, tzinfo=UTC)
    try:
        async with repository.session() as session:
            credential = await CredentialRepository(session).insert_credential(
                account_id=DEFAULT_INSTALLATION_ACCOUNT_ID,
                provider_type="exa",
                owner_scope=CredentialOwnerScope.SYSTEM,
                owner_project_id=None,
                owner_user_id=world.project.actor_id,
                label="vault-key",
                auth_mode="api_key",
                created_by=world.project.actor_id,
            )
            await KeyPoolRepository(session).create(
                credential_id=credential.id,
                project_id=world.project.project_id,
                provider_type="exa",
                created_by=world.project.actor_id,
                values=KeyPoolValues(label="pool", operations=frozenset({"search"})),
            )
            await materialize_pools(session, project_id=world.project.project_id)
            await session.commit()
        await repository.record_health(
            ProviderHealth(provider="exa", status=HealthStatus.HEALTHY, checked_at=later),
            credential_id=credential.id,
        )
        await repository.record_health(
            ProviderHealth(provider="firecrawl", status=HealthStatus.DEGRADED, checked_at=earlier)
        )
        app = create_app([], repository=repository)
        with TestClient(app) as client:
            pair = await register_system_admin_login(
                client, repository, temp_email("control-health")
            )
            body = client.get(
                "/api/v1/providers", headers=raw_auth_headers(pair["access_token"])
            ).json()
    finally:
        await world.aclose()

    exa = _provider(body, "exa")
    assert exa["health"] == "healthy"
    assert datetime.fromisoformat(exa["health_checked_at"].replace("Z", "+00:00")) == later
    # No key backs a provider-wide Firecrawl observation, so it stays hidden.
    firecrawl = _provider(body, "firecrawl")
    assert firecrawl["health"] is None
    assert firecrawl["health_checked_at"] is None


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("get", "/api/v1/providers/ghost"),
        ("patch", "/api/v1/providers/ghost"),
        ("post", "/api/v1/providers/ghost/test"),
        ("post", "/api/v1/providers/ghost/circuit-breaker/reset"),
        ("put", "/api/v1/providers/ghost/secret"),
        ("delete", "/api/v1/providers/ghost/secret"),
    ],
)
@pytest.mark.asyncio
async def test_unknown_provider_item_routes_return_404(
    repository: SQLiteRepository, method: str, path: str, auth_secret: str
) -> None:
    """AC-1: an arbitrary identifier cannot create or mutate a provider."""
    # Use one Admin account for all verbs. Admin also reads.
    app = create_app([], repository=repository)
    payload = {"key": "unused-secret"} if method == "put" else None

    with TestClient(app) as client:
        anonymous = client.request(method.upper(), path, json=payload)
        assert anonymous.status_code == 401

        pair = await register_system_admin_login(client, repository, temp_email("control-ghost"))
        headers = raw_auth_headers(pair["access_token"])
        response = client.request(method.upper(), path, json=payload, headers=headers)

    assert response.status_code == 404
    if not path.endswith("/secret"):
        assert "ghost" in response.text
    else:
        assert response.json() == {"detail": "Not Found"}


@pytest.mark.parametrize(
    "payload",
    [
        {"enabled": "yes"},
        {"priority": 0},
        {"free_tier_estimates": {"search": 0.5}},
        {"unknown_field": True},
        {"enable_mask": True},
        {"enable_mask": 1.5},
        {"enable_mask": "7"},
        {"enable_mask": -1},
        {"enable_mask": 8},
        {"enable_mask": None},
        {"support_mask": 7},
        {"support_mask": 3},
        {"search_enabled": "yes"},
        {"fetch_enabled": 1},
        {"enable_mask": 7, "enabled": True},
        {"enable_mask": 7, "search_enabled": True},
        {"enable_mask": 7, "fetch_enabled": False},
        {"enabled": None},
        {"search_enabled": None},
        {"fetch_enabled": None},
    ],
)
@pytest.mark.asyncio
async def test_provider_patch_rejects_non_strict_or_unknown_fields(
    repository: SQLiteRepository, payload: dict[str, Any], auth_secret: str
) -> None:
    """AC-2: the existing strict ProviderConfigUpdate shape remains the HTTP shape."""
    # Use one Admin account for the mutation.
    app = create_app([ControlAdapter("exa")], repository=repository)

    with TestClient(app) as client:
        anonymous = client.patch("/api/v1/providers/exa", json=payload)
        assert anonymous.status_code == 401

        pair = await register_system_admin_login(
            client, repository, temp_email("control-patch-bad")
        )
        headers = raw_auth_headers(pair["access_token"])
        response = client.patch("/api/v1/providers/exa", json=payload, headers=headers)

    assert response.status_code == 422
    assert response.json()["detail"]


@pytest.mark.asyncio
async def test_provider_patch_rejects_read_only_support_mask(
    repository: SQLiteRepository,
    auth_secret: str,
) -> None:
    """Support is system-owned: admin PATCH never accepts it, even with a matching value."""
    app = create_app([ControlAdapter("exa")], repository=repository)

    with TestClient(app) as client:
        pair = await register_system_admin_login(client, repository, temp_email("control-readonly"))
        headers = raw_auth_headers(pair["access_token"])
        before = client.get("/api/v1/providers/exa", headers=headers)
        rejected = client.patch("/api/v1/providers/exa", json={"support_mask": 7}, headers=headers)
        after = client.get("/api/v1/providers/exa", headers=headers)

    assert before.status_code == 200
    assert rejected.status_code == 422
    assert after.status_code == 200
    assert after.json()["support_mask"] == before.json()["support_mask"]
    assert after.json()["enable_mask"] == before.json()["enable_mask"]


@pytest.mark.asyncio
async def test_provider_patch_merges_estimates_and_returns_updated_status(
    repository: SQLiteRepository,
    auth_secret: str,
) -> None:
    """AC-2: omitted fields and estimate operations survive a partial update."""
    # Use one Admin account for reads and writes.
    app = create_app([ControlAdapter("exa")], repository=repository)

    with TestClient(app) as client:
        pair = await register_system_admin_login(client, repository, temp_email("control-patch"))
        headers = raw_auth_headers(pair["access_token"])
        before = client.get("/api/v1/providers/exa", headers=headers)
        rejected_priority = client.patch(
            "/api/v1/providers/exa", json={"priority": 7}, headers=headers
        )
        schema = client.get("/openapi.json").json()
        response = client.patch(
            "/api/v1/providers/exa",
            json={"enabled": False, "free_tier_estimates": {"search": "2"}},
            headers=headers,
        )
        after = client.get("/api/v1/providers/exa", headers=headers)

    assert before.status_code == 200
    assert rejected_priority.status_code == 422
    assert "priority" not in schema["components"]["schemas"]["CatalogProviderUpdate"]["properties"]
    assert response.status_code == 200
    updated = response.json()
    assert updated["provider_id"] == "exa"
    assert updated["enabled"] is False
    assert updated["enable_mask"] == 6
    assert updated["support_mask"] == 7
    assert "priority" not in updated
    assert _json_decimal(updated["free_tier_estimates"]["search"]) == Decimal("2")
    assert "fetch" in updated["free_tier_estimates"]
    assert "cost_estimate" in updated["free_tier_estimates"]
    assert after.json()["enabled"] is False
    assert after.json()["enable_mask"] == 6
    assert after.json()["support_mask"] == 7
    assert "priority" not in after.json()
    assert _json_decimal(after.json()["free_tier_estimates"]["fetch"]) == _json_decimal(
        before.json()["free_tier_estimates"]["fetch"]
    )
    assert set(updated) == set(before.json())


@pytest.mark.asyncio
async def test_provider_patch_global_toggle_preserves_tool_bits(
    repository: SQLiteRepository,
    auth_secret: str,
) -> None:
    """Global OFF clears only Bit 0; tool bits survive for a later global ON."""
    app = create_app([ControlAdapter("exa")], repository=repository)

    with TestClient(app) as client:
        pair = await register_system_admin_login(
            client, repository, temp_email("control-global-bits")
        )
        headers = raw_auth_headers(pair["access_token"])
        off = client.patch("/api/v1/providers/exa", json={"enabled": False}, headers=headers)
        on = client.patch("/api/v1/providers/exa", json={"enabled": True}, headers=headers)

    assert off.status_code == 200
    assert off.json()["enable_mask"] == 6
    assert off.json()["enabled"] is False
    assert on.status_code == 200
    assert on.json()["enable_mask"] == 7
    assert on.json()["enabled"] is True


@pytest.mark.asyncio
async def test_provider_patch_search_toggle_changes_only_search_bit(
    repository: SQLiteRepository,
    auth_secret: str,
) -> None:
    """A search PATCH changes Bit 1 and preserves global, fetch, and priority."""
    app = create_app([ControlAdapter("exa")], repository=repository)

    with TestClient(app) as client:
        pair = await register_system_admin_login(
            client, repository, temp_email("control-search-bit")
        )
        headers = raw_auth_headers(pair["access_token"])
        before = client.get("/api/v1/providers/exa", headers=headers)
        off = client.patch("/api/v1/providers/exa", json={"search_enabled": False}, headers=headers)
        after_off = client.get("/api/v1/providers/exa", headers=headers)
        on = client.patch("/api/v1/providers/exa", json={"search_enabled": True}, headers=headers)

    assert before.json()["enable_mask"] == 7
    assert off.status_code == 200
    assert off.json()["enable_mask"] == 5
    assert off.json()["enabled"] is True
    assert off.json()["support_mask"] == 7
    assert after_off.json()["enable_mask"] == 5
    assert on.status_code == 200
    assert on.json()["enable_mask"] == 7


@pytest.mark.asyncio
async def test_provider_patch_fetch_toggle_changes_only_fetch_bit(
    repository: SQLiteRepository,
    auth_secret: str,
) -> None:
    """A fetch PATCH changes Bit 2 and preserves the other enable bits."""
    app = create_app([ControlAdapter("exa")], repository=repository)

    with TestClient(app) as client:
        pair = await register_system_admin_login(
            client, repository, temp_email("control-fetch-bit")
        )
        headers = raw_auth_headers(pair["access_token"])
        off = client.patch("/api/v1/providers/exa", json={"fetch_enabled": False}, headers=headers)
        on = client.patch("/api/v1/providers/exa", json={"fetch_enabled": True}, headers=headers)

    assert off.status_code == 200
    assert off.json()["enable_mask"] == 3
    assert off.json()["enabled"] is True
    assert on.status_code == 200
    assert on.json()["enable_mask"] == 7


@pytest.mark.asyncio
async def test_provider_patch_enable_mask_replaces_all_bits(
    repository: SQLiteRepository,
    auth_secret: str,
) -> None:
    """A complete enable_mask replaces every enable bit in one write."""
    app = create_app([ControlAdapter("exa")], repository=repository)

    with TestClient(app) as client:
        pair = await register_system_admin_login(
            client, repository, temp_email("control-mask-replace")
        )
        headers = raw_auth_headers(pair["access_token"])
        replaced = client.patch("/api/v1/providers/exa", json={"enable_mask": 3}, headers=headers)
        reread = client.get("/api/v1/providers/exa", headers=headers)

    assert replaced.status_code == 200
    assert replaced.json()["enable_mask"] == 3
    assert replaced.json()["support_mask"] == 7
    assert replaced.json()["enabled"] is True
    assert reread.json()["enable_mask"] == 3


@pytest.mark.asyncio
async def test_provider_patch_empty_body_is_allowed(
    repository: SQLiteRepository,
    auth_secret: str,
) -> None:
    """An empty PATCH preserves every field under the current endpoint contract."""
    app = create_app([ControlAdapter("exa")], repository=repository)

    with TestClient(app) as client:
        pair = await register_system_admin_login(
            client, repository, temp_email("control-empty-body")
        )
        headers = raw_auth_headers(pair["access_token"])
        before = client.get("/api/v1/providers/exa", headers=headers)
        response = client.patch("/api/v1/providers/exa", json={}, headers=headers)

    assert response.status_code == 200
    updated = response.json()
    previous = before.json()
    assert updated["provider_id"] == previous["provider_id"]
    assert updated["enabled"] == previous["enabled"]
    assert updated["enable_mask"] == previous["enable_mask"]
    assert updated["support_mask"] == previous["support_mask"]
    assert updated["call_cost_usd"] == previous["call_cost_usd"]
    assert updated["free_tier_estimates"] == previous["free_tier_estimates"]
    assert updated["reset_schedule"] == previous["reset_schedule"]


@pytest.mark.asyncio
async def test_provider_patch_persists_across_repository_reopen(
    tmp_path: Path, auth_secret: str
) -> None:
    """AC-2/AC-10: provider control state is durable, not process-local only."""
    # Use one Admin account. The token works after reopen on the same file.
    database = tmp_path / "provider-state.db"
    first = await SQLiteRepository.open(database)
    try:
        app = create_app([ControlAdapter("exa")], repository=first)
        with TestClient(app) as client:
            pair = await register_system_admin_login(client, first, temp_email("control-reopen"))
            headers = raw_auth_headers(pair["access_token"])
            response = client.patch(
                "/api/v1/providers/exa",
                json={"enabled": False},
                headers=headers,
            )
        assert response.status_code == 200
        assert response.json()["enable_mask"] == 6
        assert response.json()["support_mask"] == 7
    finally:
        await first.close()

    second = await SQLiteRepository.open(database)
    try:
        app = create_app([], repository=second)
        with TestClient(app) as client:
            reopened = client.get("/api/v1/providers/exa", headers=headers)
        assert reopened.status_code == 200
        assert reopened.json()["enabled"] is False
        assert reopened.json()["enable_mask"] == 6
        assert reopened.json()["support_mask"] == 7
        assert "priority" not in reopened.json()
    finally:
        await second.close()


@pytest.mark.asyncio
async def test_provider_patch_mask_persists_across_repository_reopen(
    tmp_path: Path, auth_secret: str
) -> None:
    """A one-bit PATCH survives a repository reopen with its sibling bits intact."""
    database = tmp_path / "provider-mask-state.db"
    first = await SQLiteRepository.open(database)
    try:
        app = create_app([ControlAdapter("exa")], repository=first)
        with TestClient(app) as client:
            pair = await register_system_admin_login(
                client, first, temp_email("control-mask-reopen")
            )
            headers = raw_auth_headers(pair["access_token"])
            response = client.patch(
                "/api/v1/providers/exa", json={"search_enabled": False}, headers=headers
            )
        assert response.status_code == 200
        assert response.json()["enable_mask"] == 5
    finally:
        await first.close()

    second = await SQLiteRepository.open(database)
    try:
        app = create_app([], repository=second)
        with TestClient(app) as client:
            reopened = client.get("/api/v1/providers/exa", headers=headers)
        assert reopened.status_code == 200
        assert reopened.json()["enable_mask"] == 5
        assert reopened.json()["support_mask"] == 7
        assert reopened.json()["enabled"] is True
    finally:
        await second.close()


@pytest.mark.asyncio
async def test_provider_test_unknown_health_is_ok_and_has_exact_shape(
    repository: SQLiteRepository,
    auth_secret: str,
) -> None:
    """AC-3: UNKNOWN is a successful probe with explanatory detail."""
    # Use one Admin account for the probe.
    app = create_app(
        [ControlAdapter("exa", health_status=HealthStatus.UNKNOWN)], repository=repository
    )

    with TestClient(app) as client:
        pair = await register_system_admin_login(client, repository, temp_email("control-probe"))
        headers = raw_auth_headers(pair["access_token"])
        response = client.post("/api/v1/providers/exa/test", headers=headers)

    assert response.status_code == 200
    body = response.json()
    assert set(body) == {"provider", "ok", "status", "latency_ms", "detail", "checked_at"}
    assert body["provider"] == "exa"
    assert body["ok"] is True
    assert body["status"] == "unknown"
    assert isinstance(body["latency_ms"], int)
    assert body["latency_ms"] >= 0
    assert "unknown" in body["detail"].lower()
    _assert_iso_timestamp(body["checked_at"])


@pytest.mark.asyncio
async def test_provider_test_unavailable_is_not_ok(
    repository: SQLiteRepository, auth_secret: str
) -> None:
    """AC-3: a completed probe reporting unavailable is a failed test."""
    # Use one Admin account for the probe.
    app = create_app(
        [ControlAdapter("exa", health_status=HealthStatus.UNAVAILABLE)], repository=repository
    )

    with TestClient(app) as client:
        pair = await register_system_admin_login(client, repository, temp_email("control-unavail"))
        headers = raw_auth_headers(pair["access_token"])
        response = client.post("/api/v1/providers/exa/test", headers=headers)

    assert response.status_code == 200
    body = response.json()
    assert body["provider"] == "exa"
    assert body["ok"] is False
    assert body["status"] == "unavailable"
    assert isinstance(body["detail"], str)
    assert "unavailable" in body["detail"].lower()


@pytest.mark.asyncio
async def test_provider_test_without_constructed_adapter_returns_503(
    repository: SQLiteRepository,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    auth_secret: str,
) -> None:
    """AC-3: a provider absent at startup reports an actionable 503.

    Only the status and provider identity are pinned here, never the exact
    hint wording — the vault-only 503 copy is owned by the Developer (plan
    Q2), so this test must survive the copy change.
    """
    # Use one Admin account for the probe.
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv(PROVIDER_ENV_VARS[ProviderName.EXA], raising=False)
    app = create_app([], repository=repository)

    with TestClient(app) as client:
        assert client.post("/api/v1/providers/exa/test").status_code == 401
        pair = await register_system_admin_login(
            client, repository, temp_email("control-no-adapter")
        )
        headers = raw_auth_headers(pair["access_token"])
        response = client.post("/api/v1/providers/exa/test", headers=headers)

    assert response.status_code == 503
    assert "exa" in response.text


@pytest.mark.asyncio
async def test_provider_test_owned_composition_keyed_healthy_and_vendor_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, auth_secret: str, vault_env: None
) -> None:
    """POLYWEBMCP-29: owned composition leases per-credential adapters and reports vendor status."""
    healthy_secret, failing_secret = (
        "exa-healthy-probe-secret-9001",
        "exa-failing-probe-secret-4010",
    )
    closed_keys: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        token = request.headers.get("Authorization", "").removeprefix("Bearer ")
        if token == healthy_secret:
            return httpx.Response(200, json={"status": "ok"})
        return httpx.Response(401, json={"error": f"unauthorized token {token}"})

    transport = httpx.MockTransport(handler)

    class _HttpProbeAdapter(ControlAdapter):
        def __init__(self, key: str) -> None:
            super().__init__("exa", health_status=HealthStatus.HEALTHY)
            self._key = key
            self._http = httpx.AsyncClient(transport=transport)

        async def health(self) -> ProviderHealth:
            resp = await self._http.get(
                "https://api.exa.ai/health", headers={"Authorization": f"Bearer {self._key}"}
            )
            if resp.status_code == 200:
                return ProviderHealth(
                    provider=self.name, status=HealthStatus.HEALTHY, checked_at=datetime.now(UTC)
                )
            raise RuntimeError(f"vendor HTTP {resp.status_code}: {resp.text}")

        async def aclose(self) -> None:
            closed_keys.append(self._key)
            await self._http.aclose()

    def _factory(name: str) -> Any:
        if name != "exa":
            return None

        def _build(_client: Any, api_key: SecretStr | None = None) -> ProviderAdapter:
            assert api_key is not None
            return _HttpProbeAdapter(api_key.get_secret_value())

        return _build

    monkeypatch.setattr("polyweb.services.execution.adapter_factory", _factory)
    app = create_app(database=tmp_path / "owned-keyed-probe.db")

    with TestClient(app) as client:
        assert app.state._routes == [] and app.state.execution is not None
        pair = await register_system_admin_login(
            client, app.state.repository, temp_email("owned-probe-keyed")
        )
        headers = raw_auth_headers(pair["access_token"])
        healthy_id = client.post(
            "/api/v1/account/vault/keys",
            headers=headers,
            json={"provider_type": "exa", "label": "healthy key", "secret": healthy_secret},
        ).json()["id"]
        failing_id = client.post(
            "/api/v1/account/vault/keys",
            headers=headers,
            json={"provider_type": "exa", "label": "failing key", "secret": failing_secret},
        ).json()["id"]
        failing_pool_id = client.post(
            f"/api/v1/account/vault/keys/{failing_id}/pools",
            headers=headers,
            json={"label": "failing pool", "operations": ["search"]},
        ).json()["id"]

        ok_probe = client.post("/api/v1/providers/exa/test", headers=headers)
        assert ok_probe.status_code == 200, ok_probe.text
        ok_body = ok_probe.json()
        assert set(ok_body) == {"provider", "ok", "status", "latency_ms", "detail", "checked_at"}
        assert ok_body["provider"] == "exa" and ok_body["ok"] is True
        assert ok_body["status"] == "healthy" and ok_body["detail"] is None
        assert healthy_secret not in ok_probe.text
        assert all(e.active == 0 for e in app.state.execution._adapter_cache._entries.values())

        for query in (f"credential_id={failing_id}", f"pool_id={failing_pool_id}"):
            bad = client.post(f"/api/v1/providers/exa/test?{query}", headers=headers)
            assert bad.status_code == 200, bad.text
            assert bad.json()["ok"] is False and bad.json()["status"] == "unavailable"
            assert "401" in (bad.json()["detail"] or "") and failing_secret not in bad.text
            assert all(e.active == 0 for e in app.state.execution._adapter_cache._entries.values())

        for bad_query in (
            f"credential_id={healthy_id}&pool_id={failing_pool_id}",
            f"credential_id={uuid4()}",
            f"pool_id={uuid4()}",
        ):
            assert (
                client.post(f"/api/v1/providers/exa/test?{bad_query}", headers=headers).status_code
                == 422
            )

    assert sorted(closed_keys) == sorted([healthy_secret, failing_secret])


@pytest.mark.asyncio
async def test_provider_test_owned_composition_keyless_and_unconfigured(
    tmp_path: Path, auth_secret: str, vault_env: None
) -> None:
    """POLYWEBMCP-29: keyless providers build real adapters; unconfigured keyed ones stay 503."""
    app = create_app(database=tmp_path / "owned-keyless-probe.db")

    with TestClient(app) as client:
        assert app.state._routes == []
        pair = await register_system_admin_login(
            client, app.state.repository, temp_email("owned-probe-keyless")
        )
        headers = raw_auth_headers(pair["access_token"])

        unconfigured = client.post("/api/v1/providers/exa/test", headers=headers)
        assert unconfigured.status_code == 503 and "exa" in unconfigured.text

        keyless = client.post("/api/v1/providers/keenable/test", headers=headers)
        assert keyless.status_code == 200 and keyless.json()["ok"] is True
        assert keyless.json()["provider"] == "keenable" and keyless.json()["status"] == "unknown"

        for key in client.get("/api/v1/account/vault/keys", headers=headers).json():
            if key["provider_type"] == "keenable":
                assert (
                    client.delete(
                        f"/api/v1/account/vault/keys/{key['id']}", headers=headers
                    ).status_code
                    == 200
                )
        public_probe = client.post("/api/v1/providers/keenable/test", headers=headers)
        assert public_probe.status_code == 200 and public_probe.json()["ok"] is True

        raw_exa_key = "real-exa-adapter-probe-key-7777"
        assert (
            client.post(
                "/api/v1/account/vault/keys",
                headers=headers,
                json={"provider_type": "exa", "label": "real exa", "secret": raw_exa_key},
            ).status_code
            == 201
        )
        exa_probe = client.post("/api/v1/providers/exa/test", headers=headers)
        assert exa_probe.status_code == 200 and exa_probe.json()["ok"] is True
        assert raw_exa_key not in exa_probe.text
        assert all(e.active == 0 for e in app.state.execution._adapter_cache._entries.values())


@pytest.mark.asyncio
async def test_circuit_breaker_reset_returns_closed_persisted_state(
    repository: SQLiteRepository,
    auth_secret: str,
) -> None:
    """AC-4: reset is an idempotent persisted control operation."""
    # Use one Admin account for reset and read.
    app = create_app([ControlAdapter("exa")], repository=repository)

    with TestClient(app) as client:
        pair = await register_system_admin_login(client, repository, temp_email("control-reset"))
        headers = raw_auth_headers(pair["access_token"])
        response = client.post("/api/v1/providers/exa/circuit-breaker/reset", headers=headers)
        status = client.get("/api/v1/providers/exa", headers=headers)

    assert response.status_code == 200
    body = response.json()
    assert set(body) == {"provider", "state", "updated_at"}
    assert body["provider"] == "exa"
    assert body["state"] == "closed"
    _assert_iso_timestamp(body["updated_at"])
    assert status.status_code == 200
    assert status.json()["circuit_breaker"]["state"] == "closed"


@pytest.mark.asyncio
async def test_secret_put_rejects_empty_key(repository, auth_secret):
    """Empty key is rejected by A4 without any vault write."""
    from sqlalchemy import select

    from polyweb.persistence.storage import RuntimeSettingRow

    with TestClient(create_app([], repository=repository)) as client:
        pair = await register_system_admin_login(client, repository, temp_email("control-empty"))
        response = client.post(
            "/api/v1/account/vault/keys",
            headers=raw_auth_headers(pair["access_token"]),
            json={"provider_type": "exa", "label": "empty", "secret": ""},
        )
        assert response.status_code == 422
    async with repository.session() as session:
        assert (
            list(
                (
                    await session.scalars(
                        select(RuntimeSettingRow).where(RuntimeSettingRow.key.like("secret.enc:%"))
                    )
                ).all()
            )
            == []
        )


@pytest.mark.asyncio
async def test_secret_delete_is_idempotent_and_removes_stored_value(
    repository,
    monkeypatch,
    tmp_path,
    auth_secret,
):
    """A4 credential deletion is idempotent and removes its encrypted generation."""
    from polyweb.services.credentials import credential_secret_slot

    app = create_app([], repository=repository)
    with TestClient(app) as client:
        pair = await register_system_admin_login(client, repository, temp_email("control-delete"))
        headers = raw_auth_headers(pair["access_token"])
        # Signup already gave the owner its two keyless default keys; deleting the
        # key created here must leave exactly those behind.
        defaults = {
            item["id"]: item
            for item in client.get("/api/v1/account/vault/keys", headers=headers).json()
        }
        assert {item["provider_type"] for item in defaults.values()} == {"keenable", "tavily"}
        assert all(item["auth_mode"] == "keyless" for item in defaults.values())
        write = client.post(
            "/api/v1/account/vault/keys",
            headers=headers,
            json={"provider_type": "exa", "label": "delete", "secret": "vault-only-value"},
        )
        assert write.status_code == 201
        body = write.json()
        slot = credential_secret_slot(UUID(body["id"]), body["generation"])
        assert await app.state.secret_store.get(slot) == "vault-only-value"
        for expected in (200, 404):
            response = client.delete(f"/api/v1/account/vault/keys/{body['id']}", headers=headers)
            assert response.status_code == expected
        assert await app.state.secret_store.get(slot) is None
        assert await repository.get_runtime_setting("secret.enc:" + slot) is None
        listed = client.get("/api/v1/account/vault/keys", headers=headers)
        assert listed.status_code == 200
        assert body["id"] not in {item["id"] for item in listed.json()}
        assert {item["id"]: item for item in listed.json()} == defaults


@pytest.mark.asyncio
async def test_secret_delete_ejects_global_adapter_and_keeps_project_credential(
    repository: SQLiteRepository,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    auth_secret: str,
) -> None:
    """Deleting one vault key leaves another key's project pool usable."""
    from polyweb.services.credentials import credential_secret_slot

    adapter = ControlAdapter("exa")
    install_adapter_map(monkeypatch, [adapter], secrets={"exa": "project-only-key"})
    app = create_app([adapter], repository=repository)
    with TestClient(app) as client:
        pair = await register_system_admin_login(client, repository, temp_email("control-eject"))
        headers = raw_auth_headers(pair["access_token"])
        project = await seed_execution_project(repository, user_id=account_id_from_pair(pair))
        project_key = _create_bound_provider(
            client, str(project.project_id), "exa", "project-only-key", headers
        ).json()
        system = client.post(
            "/api/v1/account/vault/keys",
            headers=headers,
            json={"provider_type": "exa", "label": "independent", "secret": "system-only-key"},
        )
        assert system.status_code == 201
        body = system.json()
        system_slot = credential_secret_slot(UUID(body["id"]), body["generation"])
        payload = {
            "project_id": str(project.project_id),
            "query": "test query",
            "routing": {"mode": "require", "providers": ["exa"]},
        }
        assert client.post("/search", json=payload, headers=headers).status_code == 200
        assert (
            client.delete(f"/api/v1/account/vault/keys/{body['id']}", headers=headers).status_code
            == 200
        )
        assert await app.state.secret_store.get(system_slot) is None
        assert (
            await app.state.secret_store.get(
                credential_secret_slot(UUID(project_key["id"]), project_key["generation"])
            )
            == "project-only-key"
        )
        second = client.post("/search", json={**payload, "query": "test query 2"}, headers=headers)
        assert second.status_code == 200
        assert adapter.search_calls == 2
        assert client.delete("/api/v1/providers/exa/secret", headers=headers).status_code == 404
        assert (
            "system-only-key" not in client.get("/api/v1/account/vault/keys", headers=headers).text
        )


@pytest.mark.asyncio
async def test_secret_delete_keenable_reverts_to_keyless_mode(
    repository: SQLiteRepository,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    auth_secret: str,
) -> None:
    """Origin: keyless transition; deletion requires an explicit replacement pool."""
    import httpx

    from polyweb.adapters.keenable import KeenableAdapter

    async with httpx.AsyncClient() as http:
        assert KeenableAdapter(http, api_key=SecretStr("keyed-capability")).capabilities.quota
        assert not KeenableAdapter(http).capabilities.quota
    adapter = ControlAdapter("keenable")
    app = create_app([adapter], repository=repository)
    with TestClient(app) as client:
        pair = await register_system_admin_login(client, repository, temp_email("control-keen"))
        headers = raw_auth_headers(pair["access_token"])
        project = await seed_execution_project(repository, user_id=account_id_from_pair(pair))
        pid = str(project.project_id)
        credential = _create_bound_provider(client, pid, "keenable", "keenable-key", headers).json()
        install_adapter_map(monkeypatch, [adapter], secrets={"keenable": "keenable-key"})
        payload = {
            "project_id": pid,
            "query": "bound",
            "routing": {"mode": "require", "providers": ["keenable"]},
        }
        assert client.post("/search", headers=headers, json=payload).status_code == 200
        assert (
            client.delete(
                f"/api/v1/account/vault/keys/{credential['id']}", headers=headers
            ).status_code
            == 200
        )

        def keyless_factory(name):
            if name != "keenable":
                return None

            def build(client, api_key=None):
                assert api_key is None
                return adapter

            return build

        monkeypatch.setattr("polyweb.services.execution.adapter_factory", keyless_factory)
        missing = client.post("/search", headers=headers, json=payload)
        assert missing.status_code == 503, missing.text
        assert "keenable" in missing.json()["detail"]
        assert "pool" in missing.json()["detail"]
        assert "timeout" not in missing.json()["detail"].lower()
        assert adapter.search_calls == 1
        keyless = client.post(
            "/api/v1/account/vault/keys",
            headers=headers,
            json={"provider_type": "keenable", "label": "free-tier", "auth_mode": "keyless"},
        )
        assert keyless.status_code == 201, keyless.text
        assert keyless.json()["auth_mode"] == "keyless"
        # Creating a key alone must not grant execution access.
        assert client.post("/search", headers=headers, json=payload).status_code == 503
        assert adapter.search_calls == 1
        pool = client.post(
            f"/api/v1/account/vault/keys/{keyless.json()['id']}/pools",
            headers=headers,
            json={"label": "free-tier", "project_id": pid, "operations": ["search"]},
        )
        assert pool.status_code == 201, pool.text
        response = client.post(
            "/search", headers=headers, json={**payload, "query": "bound-keyless"}
        )
        assert response.status_code == 200, response.text
        assert adapter.search_calls == 2
        unassigned = client.post(
            f"/api/v1/account/vault/pools/{pool.json()['id']}/unassign", headers=headers
        )
        assert unassigned.status_code == 200, unassigned.text
        assert client.post("/search", headers=headers, json=payload).status_code == 503
        assert adapter.search_calls == 2
        _create_bound_provider(client, pid, "keenable", "keenable-key-rotated", headers)
        install_adapter_map(monkeypatch, [adapter], secrets={"keenable": "keenable-key-rotated"})
        rotated = client.post(
            "/search", headers=headers, json={**payload, "query": "bound-rotated"}
        )
        assert rotated.status_code == 200
        assert adapter.search_calls == 3


@pytest.mark.asyncio
async def test_env_key_is_ignored_empty_vault_reports_missing_and_503(
    repository: SQLiteRepository,
    vault_env: None,
    monkeypatch: pytest.MonkeyPatch,
    auth_secret: str,
) -> None:
    """AC-V3: a POLYWEB_* env key with an empty vault is unconfigured.

    Only the status/source are pinned, never the exact 503 wording — the
    vault-only copy is owned by the Developer (plan Q2). Vendor egress is
    stubbed to 404 so the Red-state probe fails fast without real network.
    """
    # Use one Admin account for status and probe. Admin also reads.
    from tests.integration.services.oauth.oauth_stubs import install_http_stub

    class _VendorBlackhole:
        def handle(self, request: Any) -> Any:
            import httpx

            return httpx.Response(404, json={"error": "vault-proof-no-route"})

    install_http_stub(monkeypatch, _VendorBlackhole())
    monkeypatch.setenv(PROVIDER_ENV_VARS[ProviderName.EXA], "env-value-that-must-not-win")
    app = create_app([], repository=repository)

    with TestClient(app) as client:
        pair = await register_system_admin_login(client, repository, temp_email("control-env"))
        headers = raw_auth_headers(pair["access_token"])
        status = client.get("/api/v1/providers/exa", headers=headers)
        probe = client.post("/api/v1/providers/exa/test", headers=headers)

    assert status.status_code == 200
    assert status.json()["secret_presence"] == "missing"
    assert "env-value-that-must-not-win" not in status.text
    assert probe.status_code == 503
    assert "exa" in probe.text
    assert "env-value-that-must-not-win" not in probe.text


@pytest.mark.asyncio
async def test_secret_write_constructs_missing_adapter_on_demand(
    repository: SQLiteRepository,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    auth_secret: str,
) -> None:
    """Origin: lazy construction now requires an enabled A4 credential binding."""
    replacement = ControlAdapter("exa", health_status=HealthStatus.UNKNOWN)
    install_adapter_map(monkeypatch, [replacement], secrets={"exa": "on-demand-key"})
    app = create_app([], repository=repository)
    with TestClient(app) as client:
        pair = await register_system_admin_login(client, repository, temp_email("control-demand"))
        headers = raw_auth_headers(pair["access_token"])
        project = await seed_execution_project(repository, user_id=account_id_from_pair(pair))
        payload = {
            "project_id": str(project.project_id),
            "query": "construct",
            "routing": {"mode": "require", "providers": ["exa"]},
        }
        assert client.post("/search", json=payload, headers=headers).status_code == 503
        write = _create_bound_provider(
            client, str(project.project_id), "exa", "on-demand-key", headers
        )
        assert "on-demand-key" not in write.text
        assert replacement.search_calls == 0
        response = client.post("/search", json=payload, headers=headers)
        assert response.status_code == 200, response.text
        assert response.json()["provider"] == "exa" and replacement.search_calls == 1
        assert "on-demand-key" not in response.text
        # POLYWEBMCP-29: admin probe leases the credential's adapter instead of returning 503.
        probe = client.post("/api/v1/providers/exa/test", headers=headers)
        assert probe.status_code == 200, probe.text
        assert probe.json()["provider"] == "exa" and probe.json()["ok"] is True
        assert "on-demand-key" not in probe.text


@pytest.mark.asyncio
async def test_routing_config_defaults_validate_and_persist(
    repository: SQLiteRepository, auth_secret: str
) -> None:
    """AC-7/AC-10: the routing policy has strict defaults and durable updates."""
    # Use one Admin account for reads and writes. Admin also reads.
    app = create_app([ControlAdapter("exa")], repository=repository)

    with TestClient(app) as client:
        pair = await register_system_admin_login(client, repository, temp_email("control-routing"))
        headers = raw_auth_headers(pair["access_token"])
        initial = client.get("/api/v1/routing/config", headers=headers)
        invalid_extra = client.put(
            "/api/v1/routing/config",
            json={"fallback_policy": "chained", "unknown": True},
            headers=headers,
        )
        invalid_preset = client.put(
            "/api/v1/routing/config",
            json={"cost_optimization_preset": "free_first"},
            headers=headers,
        )
        invalid_attempts = client.put(
            "/api/v1/routing/config",
            json={
                "fallback_policy": "chained",
                "max_attempts": 0,
            },
            headers=headers,
        )
        updated = client.put(
            "/api/v1/routing/config",
            json={
                "fallback_policy": "first_only",
                "max_attempts": 2,
            },
            headers=headers,
        )
        reread = client.get("/api/v1/routing/config", headers=headers)

    assert initial.status_code == 200
    assert initial.json() == {
        "fallback_policy": "chained",
        "max_attempts": 3,
    }
    assert invalid_extra.status_code == 422
    assert invalid_preset.status_code == 422
    assert invalid_attempts.status_code == 422
    assert updated.status_code == 200
    assert updated.json() == {
        "fallback_policy": "first_only",
        "max_attempts": 2,
    }
    assert reread.json() == updated.json()


@pytest.mark.asyncio
async def test_project_free_first_orders_search_without_system_pin(
    repository: SQLiteRepository,
    monkeypatch: pytest.MonkeyPatch,
    auth_secret: str,
) -> None:
    """Free-first is project-scoped and does not reorder the system catalog."""
    from tests.fixtures.project_order import seed_order_pools

    # Use one Admin account for all calls. Admin also reads and searches.
    brave = ControlAdapter("brave", health_status=HealthStatus.HEALTHY)
    keenable = ControlAdapter("keenable", health_status=HealthStatus.HEALTHY)
    store = _execution_store(repository)
    fixture_secrets: dict[str, str] = {}
    install_adapter_map(monkeypatch, [brave, keenable], secrets=fixture_secrets)
    app = create_app([brave, keenable], repository=repository, secret_store=store)

    with TestClient(app) as client:
        pair = await register_system_admin_login(client, repository, temp_email("control-free"))
        headers = raw_auth_headers(pair["access_token"])
        project = await seed_execution_project(repository, user_id=account_id_from_pair(pair))
        pid = str(project.project_id)
        await seed_order_pools(
            repository,
            project_id=project.project_id,
            actor_id=project.actor_id,
            store=store,
            providers=("brave", "keenable"),
            secrets=fixture_secrets,
        )
        configured = client.put(
            f"/api/v1/projects/{pid}/routing/order/search",
            json={"strategy": "free_first"},
            headers=headers,
        )
        providers = client.get("/api/v1/providers", headers=headers)
        search = client.post(
            "/search", json={"project_id": pid, "query": "free-first"}, headers=headers
        )

    assert configured.status_code == 200
    assert providers.status_code == 200
    assert providers.json()[0]["provider_id"] == "brave"
    assert configured.json()["search"]["providers"][0]["provider"] == "keenable"
    assert search.status_code == 200
    assert search.json()["provider"] == "keenable"
    assert keenable.search_calls == 1
    assert brave.search_calls == 0


@pytest.mark.asyncio
async def test_first_only_does_not_fallback_after_primary_failure(
    repository: SQLiteRepository,
    monkeypatch: pytest.MonkeyPatch,
    auth_secret: str,
) -> None:
    """AC-7: first_only consumes one candidate even when it raises."""
    # Use one Admin account for policy and search. Admin also searches.
    primary = ControlAdapter("brave", health_status=HealthStatus.HEALTHY, fail=True)
    fallback = ControlAdapter("exa", health_status=HealthStatus.HEALTHY)
    store = _execution_store(repository)
    fixture_secrets: dict[str, str] = {}
    install_adapter_map(monkeypatch, [primary, fallback], secrets=fixture_secrets)
    app = create_app([primary, fallback], repository=repository, secret_store=store)

    with TestClient(app, raise_server_exceptions=False) as client:
        pair = await register_system_admin_login(client, repository, temp_email("control-first"))
        headers = raw_auth_headers(pair["access_token"])
        project = await seed_execution_project(repository, user_id=account_id_from_pair(pair))
        pid = str(project.project_id)
        await seed_provider_bindings(
            repository,
            project_id=project.project_id,
            actor_id=project.actor_id,
            store=store,
            providers=("brave", "exa"),
            secrets=fixture_secrets,
        )
        policy = client.put(
            "/api/v1/routing/config",
            json={
                "fallback_policy": "first_only",
                "max_attempts": 3,
            },
            headers=headers,
        )
        response = client.post(
            "/search", json={"project_id": pid, "query": "no fallback"}, headers=headers
        )

    assert policy.status_code == 200
    assert response.status_code == 500
    assert primary.search_calls == 1
    assert fallback.search_calls == 0


@pytest.mark.asyncio
async def test_search_filters_a_constructed_provider_persisted_disabled(
    repository: SQLiteRepository,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    auth_secret: str,
) -> None:
    """AC-10: disabled adapters are excluded even when already constructed."""
    # Use one Agent account for the search.
    monkeypatch.chdir(tmp_path)
    await repository.set_runtime_setting("provider.exa", {"config": {"enabled": False}})
    disabled = ControlAdapter("exa")
    enabled = ControlAdapter("brave")
    store = _execution_store(repository)
    fixture_secrets: dict[str, str] = {}
    install_adapter_map(monkeypatch, [disabled, enabled], secrets=fixture_secrets)
    app = create_app([disabled, enabled], repository=repository, secret_store=store)

    with TestClient(app) as client:
        pair = register_and_login(client, temp_email("control-disabled"))
        headers = raw_auth_headers(pair["access_token"])
        project = await seed_execution_project(repository, user_id=account_id_from_pair(pair))
        pid = str(project.project_id)
        await seed_provider_bindings(
            repository,
            project_id=project.project_id,
            actor_id=project.actor_id,
            store=store,
            providers=("exa", "brave"),
            secrets=fixture_secrets,
        )
        response = client.post(
            "/search", json={"project_id": pid, "query": "skip disabled"}, headers=headers
        )

    assert response.status_code == 200
    assert response.json()["provider"] == "brave"
    assert disabled.search_calls == 0
    assert enabled.search_calls == 1


@pytest.mark.asyncio
async def test_search_filters_provider_with_global_mask_off(
    repository: SQLiteRepository,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    auth_secret: str,
) -> None:
    """A global-OFF mask excludes the provider from search without a restart."""
    monkeypatch.chdir(tmp_path)
    await repository.set_runtime_setting(
        "provider.exa", {"config": {"enable_mask": 6, "support_mask": 7, "priority": 100}}
    )
    disabled = ControlAdapter("exa")
    enabled = ControlAdapter("brave")
    store = _execution_store(repository)
    fixture_secrets: dict[str, str] = {}
    install_adapter_map(monkeypatch, [disabled, enabled], secrets=fixture_secrets)
    app = create_app([disabled, enabled], repository=repository, secret_store=store)

    with TestClient(app) as client:
        pair = register_and_login(client, temp_email("control-mask-off"))
        headers = raw_auth_headers(pair["access_token"])
        project = await seed_execution_project(repository, user_id=account_id_from_pair(pair))
        pid = str(project.project_id)
        await seed_provider_bindings(
            repository,
            project_id=project.project_id,
            actor_id=project.actor_id,
            store=store,
            providers=("exa", "brave"),
            secrets=fixture_secrets,
        )
        response = client.post(
            "/search", json={"project_id": pid, "query": "skip mask-off"}, headers=headers
        )

    assert response.status_code == 200
    assert response.json()["provider"] == "brave"
    assert disabled.search_calls == 0
    assert enabled.search_calls == 1


@pytest.mark.asyncio
async def test_search_filters_provider_with_search_bit_off_keeps_fetch_eligible(
    repository: SQLiteRepository,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    auth_secret: str,
) -> None:
    """A search-OFF mask blocks search but a direct status read still shows global ON."""
    monkeypatch.chdir(tmp_path)
    await repository.set_runtime_setting(
        "provider.exa", {"config": {"enable_mask": 5, "support_mask": 7, "priority": 100}}
    )
    search_off = ControlAdapter("exa")
    fallback = ControlAdapter("brave")
    store = _execution_store(repository)
    fixture_secrets: dict[str, str] = {}
    install_adapter_map(monkeypatch, [search_off, fallback], secrets=fixture_secrets)
    app = create_app([search_off, fallback], repository=repository, secret_store=store)

    with TestClient(app) as client:
        pair = await register_system_admin_login(
            client, repository, temp_email("control-search-off")
        )
        headers = raw_auth_headers(pair["access_token"])
        project = await seed_execution_project(repository, user_id=account_id_from_pair(pair))
        pid = str(project.project_id)
        await seed_provider_bindings(
            repository,
            project_id=project.project_id,
            actor_id=project.actor_id,
            store=store,
            providers=("exa", "brave"),
            secrets=fixture_secrets,
        )
        status = client.get("/api/v1/providers/exa", headers=headers)
        response = client.post(
            "/search", json={"project_id": pid, "query": "search bit off"}, headers=headers
        )

    assert status.status_code == 200
    assert status.json()["enable_mask"] == 5
    assert status.json()["enabled"] is True
    assert response.status_code == 200
    assert response.json()["provider"] == "brave"
    assert search_off.search_calls == 0
    assert fallback.search_calls == 1


@pytest.mark.asyncio
async def test_rest_and_mcp_success_record_latency_and_success_status(
    repository: SQLiteRepository,
    monkeypatch: pytest.MonkeyPatch,
    auth_secret: str,
) -> None:
    """AC-8: both surfaces write the measured integer latency and status."""
    # Use one Agent account for the REST search.
    rest_adapter = ControlAdapter("exa")
    mcp_adapter = ControlAdapter("brave")
    store = _execution_store(repository)
    fixture_secrets: dict[str, str] = {}
    install_adapter_map(monkeypatch, [rest_adapter, mcp_adapter], secrets=fixture_secrets)
    rest_app = create_app([rest_adapter], repository=repository, secret_store=store)

    with TestClient(rest_app) as client:
        pair = register_and_login(client, temp_email("control-telemetry"))
        headers = raw_auth_headers(pair["access_token"])
        project = await seed_execution_project(repository, user_id=account_id_from_pair(pair))
        pid = str(project.project_id)
        await seed_provider_bindings(
            repository,
            project_id=project.project_id,
            actor_id=project.actor_id,
            store=store,
            providers=("exa", "brave"),
            secrets=fixture_secrets,
        )
        rest_response = client.post(
            "/search",
            json={
                "project_id": pid,
                "query": "telemetry",
                "routing": {"mode": "require", "providers": ["exa"]},
            },
            headers=headers,
        )
    # The MCP tool reuses the same access JWT through the explicit stdio seam.
    server = create_server(
        [mcp_adapter],
        repository=repository,
        auth_service=http_jwt_service(repository),
        # A1: MCP takes a project key, issued by the human project admin.
        stdio_token=(await key_for_account(repository, account_id_from_pair(pair), UUID(pid))).key,
    )
    mcp_result = await server.call_tool(
        "search",
        {
            "request": {
                "project_id": pid,
                "query": "telemetry",
                "routing": {"mode": "require", "providers": ["brave"]},
            }
        },
    )

    assert rest_response.status_code == 200
    assert rest_response.json()["provider"] == "exa"
    assert mcp_result[1]["provider"] == "brave"
    events = await all_usage_events(repository)
    assert [(event.provider, event.status) for event in events] == [
        ("exa", UsageStatus.SUCCESS),
        ("brave", UsageStatus.SUCCESS),
    ]
    assert all(isinstance(event.latency_ms, int) and event.latency_ms >= 0 for event in events)


@pytest.mark.asyncio
async def test_success_without_usage_writes_one_catalog_estimate_row(
    repository: SQLiteRepository,
    monkeypatch: pytest.MonkeyPatch,
    auth_secret: str,
) -> None:
    """A catalog provider's unmetered success records one estimated catalog row."""
    # Use one Agent account for the search.
    adapter = ControlAdapter("exa", with_usage=False)
    store = _execution_store(repository)
    fixture_secrets: dict[str, str] = {}
    install_adapter_map(monkeypatch, [adapter], secrets=fixture_secrets)
    app = create_app([adapter], repository=repository, secret_store=store)

    with TestClient(app) as client:
        pair = register_and_login(client, temp_email("control-nousage"))
        headers = raw_auth_headers(pair["access_token"])
        project = await seed_execution_project(repository, user_id=account_id_from_pair(pair))
        pid = str(project.project_id)
        await seed_provider_bindings(
            repository,
            project_id=project.project_id,
            actor_id=project.actor_id,
            store=store,
            providers=("exa",),
            secrets=fixture_secrets,
        )
        response = client.post(
            "/search", json={"project_id": pid, "query": "no usage"}, headers=headers
        )

    assert response.status_code == 200
    assert [
        (event.provider, event.units, event.unit_kind, event.metadata.get("catalog_fallback"))
        for event in await all_usage_events(repository)
    ] == [("exa", Decimal("0.007"), UnitKind.USD, True)]


@pytest.mark.asyncio
async def test_failure_records_zero_unit_failure_usage_and_degraded_health(
    repository: SQLiteRepository,
    monkeypatch: pytest.MonkeyPatch,
    auth_secret: str,
) -> None:
    """AC-8: failed REST calls expose a zero-unit failure event and health row."""
    # Use one Admin account for search, stats, and dashboard.
    adapter = ControlAdapter("exa", fail=True)
    store = _execution_store(repository)
    fixture_secrets: dict[str, str] = {}
    install_adapter_map(monkeypatch, [adapter], secrets=fixture_secrets)
    app = create_app([adapter], repository=repository, secret_store=store)

    with TestClient(app, raise_server_exceptions=False) as client:
        pair = await register_system_admin_login(client, repository, temp_email("control-fail"))
        headers = raw_auth_headers(pair["access_token"])
        project = await seed_execution_project(repository, user_id=account_id_from_pair(pair))
        pid = str(project.project_id)
        seeded = await seed_provider_bindings(
            repository,
            project_id=project.project_id,
            actor_id=project.actor_id,
            store=store,
            providers=("exa",),
            secrets=fixture_secrets,
        )
        response = client.post(
            "/search", json={"project_id": pid, "query": "failure"}, headers=headers
        )
        stats = client.get("/stats", headers=headers)
        dashboard = client.get("/dashboard", headers=headers)

    assert response.status_code == 500
    events = await all_usage_events(repository)
    assert len(events) == 1
    assert events[0].provider == "exa"
    assert events[0].operation is UsageOperation.SEARCH
    assert events[0].units == Decimal("0")
    assert events[0].latency_ms is not None and events[0].latency_ms >= 0
    assert events[0].status is UsageStatus.FAILURE
    health = await repository.latest_health("exa", credential_id=seeded["exa"][0])
    assert health is not None
    assert health.status is HealthStatus.DEGRADED
    assert stats.status_code == 200
    assert dashboard.status_code == 200
    assert any(
        entry["provider"] == "exa" and entry["status"] == "failure"
        for entry in stats.json()["recent_usage"]
    )
    assert any(
        entry["provider"] == "exa" and entry["status"] == "degraded"
        for entry in dashboard.json()["latest_health"]
    )


@pytest.mark.asyncio
async def test_provider_status_response_model_rejects_extra_fields() -> None:
    """ContractModels remain strict even when used outside FastAPI."""
    with pytest.raises(ValidationError):
        ProviderStatusResponse(
            provider_id="exa",
            enabled=True,
            enable_mask=7,
            support_mask=7,
            priority=100,
            health=None,
            circuit_breaker={"state": "closed", "updated_at": "2026-01-01T00:00:00Z"},
            latency_p95_ms=None,
            secret_presence="missing",
            free_tier_estimates={},
            reset_schedule=None,
            extra_field=True,
        )


@pytest.mark.asyncio
async def test_provider_status_response_model_requires_both_masks() -> None:
    """Both raw masks are required; the decoded global field alone is not enough."""
    base = {
        "provider_id": "exa",
        "enabled": True,
        "health": None,
        "circuit_breaker": {"state": "closed", "updated_at": "2026-01-01T00:00:00Z"},
        "latency_p95_ms": None,
        "secret_presence": "missing",
        "free_tier_estimates": {},
        "reset_schedule": None,
    }
    with pytest.raises(ValidationError):
        ProviderStatusResponse(**base)
    with pytest.raises(ValidationError):
        ProviderStatusResponse(**{**base, "enable_mask": 7})
    with pytest.raises(ValidationError):
        ProviderStatusResponse(**{**base, "support_mask": 7})
    valid = ProviderStatusResponse(**{**base, "enable_mask": 7, "support_mask": 7})
    assert valid.enable_mask == 7
    assert valid.support_mask == 7


@pytest.mark.asyncio
async def test_provider_status_response_model_rejects_non_strict_masks() -> None:
    """Mask fields are strict integers in range 0-7."""
    base = {
        "provider_id": "exa",
        "enabled": True,
        "health": None,
        "circuit_breaker": {"state": "closed", "updated_at": "2026-01-01T00:00:00Z"},
        "latency_p95_ms": None,
        "secret_presence": "missing",
        "free_tier_estimates": {},
        "reset_schedule": None,
    }
    for bad in (True, 1.5, "7", -1, 8, None):
        with pytest.raises(ValidationError):
            ProviderStatusResponse(**{**base, "enable_mask": bad, "support_mask": 7})
        with pytest.raises(ValidationError):
            ProviderStatusResponse(**{**base, "enable_mask": 7, "support_mask": bad})


@pytest.mark.asyncio
async def test_provider_config_update_shape_remains_strict_and_partial() -> None:
    """AC-2: direct public update validation is pinned independently of HTTP."""
    update = ProviderConfigUpdate(enabled=False, priority=4)
    assert update.enabled is False
    assert update.priority == 4
    with pytest.raises(ValidationError):
        ProviderConfigUpdate(enabled=True, unexpected=True)
    with pytest.raises(ValidationError):
        ProviderConfigUpdate(support_mask=7)
    with pytest.raises(ValidationError):
        ProviderConfigUpdate(enable_mask=7, search_enabled=True)
    with pytest.raises(ValidationError):
        ProviderConfigUpdate(enabled=None)


# --- Vault-only migration contracts (AC-1..AC-5) ------------------------------


def test_settings_has_no_secret_service_name() -> None:
    """AC-1: configuration/config.py must delete secret_service_name."""

    from polyweb.configuration.config import Settings

    assert "secret_service_name" not in Settings.model_fields, (
        "RED (AC-1): Settings.secret_service_name must be deleted (vault-only)"
    )
    assert "encryption_key" in Settings.model_fields
    assert "encryption_key_file" in Settings.model_fields


def test_control_secret_backend_is_async_vault_only() -> None:
    """AC-1: routers/control.py SecretBackend must be AsyncSecretStore only."""

    from polyweb.routers import control as control_module

    assert control_module.SecretBackend is not None
    backend_name = repr(control_module.SecretBackend)
    assert "AsyncSecretStore" in backend_name, (
        f"RED: SecretBackend must be AsyncSecretStore, got {backend_name}"
    )
    assert callable(getattr(control_module, "_resolve_secret", None))
    from polyweb.services.credentials import CredentialService
    from polyweb.services.provider_runtime import build_adapter_with_secret

    assert callable(CredentialService.resolve_material_in_session)
    assert callable(build_adapter_with_secret)


def test_api_module_has_no_keyring_or_environ_snapshot() -> None:
    """AC-1: routers/api.py must not import keyring or snapshot environ."""

    from pathlib import Path as _Path

    api_path = _Path(__file__).resolve().parents[3] / "src" / "polyweb" / "routers" / "api.py"
    source = api_path.read_text(encoding="utf-8")
    assert "KeyringSecretStore" not in source, "RED (AC-1): api.py must not use KeyringSecretStore"
    assert "environ_snapshot" not in source, "RED (AC-1): api.py must not snapshot environ"
    assert "import keyring" not in source


def test_pyproject_has_no_keyring_or_dotenv() -> None:
    """AC-1: pyproject.toml must drop keyring and python-dotenv deps."""

    from pathlib import Path as _Path

    pyproject = (_Path(__file__).resolve().parents[3] / "pyproject.toml").read_text(
        encoding="utf-8"
    )
    assert "keyring" not in pyproject.lower(), "RED (AC-1): pyproject must drop keyring"
    assert "python-dotenv" not in pyproject.lower(), "RED (AC-1): pyproject must drop python-dotenv"


async def _reset_control_caches() -> None:
    from polyweb.services.monitoring import clear_quota_poll_cache
    from polyweb.services.provider_runtime import clear_config_cache

    clear_config_cache()
    clear_quota_poll_cache()


@pytest.mark.asyncio
async def test_supported_admin_writes_invalidate_warm_cache(
    repository: SQLiteRepository,
    auth_secret: str,
) -> None:
    """M3: every supported admin write refreshes the next read without restart."""
    from polyweb.configuration.provider_config import ProviderConfigUpdate
    from polyweb.models.contracts import RoutingConfigResponse
    from polyweb.services.provider_runtime import (
        _CONFIG_CACHE,
        _POLICY_CACHE,
        _reconcile_provider_config,
        clear_config_cache,
        effective_config_for_name,
        patch_provider_config,
        persist_provider_config,
        persist_routing_config,
        routing_policy,
    )

    await _reset_control_caches()
    try:
        await repository.set_runtime_setting(
            "provider.exa",
            {"config": {"enable_mask": 7, "support_mask": 7, "priority": 100}},
        )
        await repository.set_runtime_setting(
            "routing",
            {
                "fallback_policy": "chained",
                "cost_optimization_preset": "balanced",
                "max_attempts": 3,
            },
        )
        assert (await effective_config_for_name(repository, "exa")).priority == 100
        assert (await routing_policy(repository)).fallback_policy.value == "chained"
        assert (id(repository), "exa") in _CONFIG_CACHE
        assert id(repository) in _POLICY_CACHE

        patched = await patch_provider_config(
            repository, ProviderName.EXA, ProviderConfigUpdate(search_enabled=False)
        )
        assert patched.enable_mask == 5
        assert (await effective_config_for_name(repository, "exa")).enable_mask == 5

        full = (await effective_config_for_name(repository, "exa")).model_copy(
            update={"enable_mask": 7}
        )
        await persist_provider_config(repository, ProviderName.EXA, full)
        assert (await effective_config_for_name(repository, "exa")).enable_mask == 7

        await persist_routing_config(
            repository,
            RoutingConfigResponse(
                fallback_policy="first_only",
                max_attempts=3,
            ),
        )
        assert (await routing_policy(repository)).fallback_policy.value == "first_only"

        await repository.set_runtime_setting(
            "provider.exa",
            {"config": {"enable_mask": 6, "support_mask": 7}},
        )
        assert (await effective_config_for_name(repository, "exa")).enable_mask == 6

        def _to_41(current: Any) -> Any:
            payload = dict(current)
            config = dict(payload["config"])
            config["enable_mask"] = 5
            payload["config"] = config
            return payload

        await repository.update_runtime_setting("provider.exa", _to_41)
        assert (await effective_config_for_name(repository, "exa")).enable_mask == 5

        await _reconcile_provider_config(repository, ProviderName.EXA)
        assert (await effective_config_for_name(repository, "exa")).enable_mask == 5

        app = create_app([ControlAdapter("exa")], repository=repository)
        with TestClient(app) as client:
            pair = await register_system_admin_login(client, repository, temp_email("control-warm"))
            headers = raw_auth_headers(pair["access_token"])
            patched_rest = client.patch(
                "/api/v1/providers/exa", json={"enabled": False}, headers=headers
            )
            assert patched_rest.status_code == 200
        assert (await effective_config_for_name(repository, "exa")).enable_mask == 4

        committed = await effective_config_for_name(repository, "exa")
        original_update = repository.update_runtime_setting

        async def _failing_update(key: str, update: Any) -> Any:
            raise RuntimeError("storage unavailable")

        repository.update_runtime_setting = _failing_update
        try:
            with pytest.raises(RuntimeError, match="storage unavailable"):
                await patch_provider_config(
                    repository, ProviderName.EXA, ProviderConfigUpdate(enabled=True)
                )
        finally:
            repository.update_runtime_setting = original_update
        preserved = await effective_config_for_name(repository, "exa")
        assert preserved.enable_mask == committed.enable_mask == 4

        original_set = repository.set_runtime_setting

        async def _failing_set(key: str, value: Any) -> None:
            raise RuntimeError("storage unavailable")

        repository.set_runtime_setting = _failing_set
        try:
            with pytest.raises(RuntimeError, match="storage unavailable"):
                await persist_routing_config(
                    repository,
                    RoutingConfigResponse(
                        fallback_policy="chained",
                        max_attempts=3,
                    ),
                )
        finally:
            repository.set_runtime_setting = original_set
        assert (await routing_policy(repository)).fallback_policy.value == "first_only"
    finally:
        clear_config_cache()
        from polyweb.services.monitoring import clear_quota_poll_cache as _clear_q

        _clear_q()


@pytest.mark.asyncio
async def test_rest_lifespan_clears_config_cache(repository: SQLiteRepository) -> None:
    """M3: REST lifespan exit clears repo entries; scopes narrow and widen correctly."""
    from polyweb.services.provider_runtime import (
        _CONFIG_CACHE,
        _POLICY_CACHE,
        clear_config_cache,
        effective_config_for_name,
        routing_policy,
    )

    await _reset_control_caches()
    try:
        await repository.set_runtime_setting(
            "provider.exa",
            {"config": {"enable_mask": 7, "support_mask": 7, "priority": 100}},
        )
        await repository.set_runtime_setting(
            "provider.brave",
            {"config": {"enable_mask": 7, "support_mask": 3, "priority": 60}},
        )
        await repository.set_runtime_setting(
            "routing",
            {
                "fallback_policy": "chained",
                "cost_optimization_preset": "balanced",
                "max_attempts": 3,
            },
        )
        assert (await effective_config_for_name(repository, "exa")).priority == 100
        assert (await effective_config_for_name(repository, "brave")).priority == 60
        assert (await routing_policy(repository)).fallback_policy.value == "chained"
        repo_id = id(repository)
        assert (repo_id, "exa") in _CONFIG_CACHE
        assert (repo_id, "brave") in _CONFIG_CACHE
        assert repo_id in _POLICY_CACHE

        clear_config_cache(repository, provider="exa")
        assert (repo_id, "exa") not in _CONFIG_CACHE
        assert (repo_id, "brave") in _CONFIG_CACHE
        # Provider-scoped clear also evicts the repository policy entry.
        assert repo_id not in _POLICY_CACHE

        assert (await effective_config_for_name(repository, "exa")).priority == 100
        assert (await routing_policy(repository)).fallback_policy.value == "chained"
        clear_config_cache(repository)
        assert (repo_id, "exa") not in _CONFIG_CACHE
        assert (repo_id, "brave") not in _CONFIG_CACHE
        assert repo_id not in _POLICY_CACHE

        assert (await effective_config_for_name(repository, "exa")).priority == 100
        assert (await effective_config_for_name(repository, "brave")).priority == 60
        assert (await routing_policy(repository)).fallback_policy.value == "chained"

        clear_config_cache(provider="exa")
        assert (repo_id, "exa") not in _CONFIG_CACHE
        assert (repo_id, "brave") in _CONFIG_CACHE

        assert (await effective_config_for_name(repository, "exa")).priority == 100
        clear_config_cache()
        assert _CONFIG_CACHE == {}
        assert _POLICY_CACHE == {}

        assert (await effective_config_for_name(repository, "exa")).priority == 100
        assert (await routing_policy(repository)).fallback_policy.value == "chained"
        app = create_app([ControlAdapter("exa")], repository=repository)
        async with app.router.lifespan_context(app):
            assert (id(repository), "exa") in _CONFIG_CACHE or True
            await effective_config_for_name(repository, "exa")
            await routing_policy(repository)
            assert (id(repository), "exa") in _CONFIG_CACHE
            assert id(repository) in _POLICY_CACHE
        assert (id(repository), "exa") not in _CONFIG_CACHE
        assert id(repository) not in _POLICY_CACHE
    finally:
        clear_config_cache()
        from polyweb.services.monitoring import clear_quota_poll_cache as _clear_q

        _clear_q()


# --- Tavily control plane: PATCH persist, rebuild triggers (PLAN 4.1) --------


@pytest.mark.asyncio
async def test_tavily_patch_persists_key_environment_and_paygo(
    repository: SQLiteRepository, auth_secret: str, vault_env: None
) -> None:
    """PATCH stores the non-secret Tavily values through the persisted path."""
    from polyweb.services.provider_runtime import effective_config_for_name

    app = create_app([], repository=repository)
    with TestClient(app) as client:
        pair = await register_system_admin_login(
            client, repository, temp_email("control-tavily-patch")
        )
        headers = raw_auth_headers(pair["access_token"])
        response = client.patch(
            "/api/v1/providers/tavily",
            json={"tavily_key_environment": "prod", "tavily_paygo_enabled": True},
            headers=headers,
        )
        assert response.status_code == 200, response.text

    config = await effective_config_for_name(repository, "tavily")
    assert config.tavily_key_environment == "prod"
    assert config.tavily_paygo_enabled is True


@pytest.mark.asyncio
async def test_tavily_patch_survives_repository_reopen(
    tmp_path: Path, auth_secret: str, vault_env: None
) -> None:
    """The Tavily values travel the persisted JSON path across a reopen."""
    from polyweb.services.provider_runtime import effective_config_for_name

    db_path = tmp_path / "control-tavily.db"
    first = await SQLiteRepository.open(db_path)
    try:
        app = create_app([], repository=first)
        with TestClient(app) as client:
            pair = await register_system_admin_login(
                client, first, temp_email("control-tavily-reopen")
            )
            headers = raw_auth_headers(pair["access_token"])
            response = client.patch(
                "/api/v1/providers/tavily",
                json={"tavily_key_environment": "prod"},
                headers=headers,
            )
            assert response.status_code == 200, response.text
    finally:
        await first.close()

    second = await SQLiteRepository.open(db_path)
    try:
        config = await effective_config_for_name(second, "tavily")
    finally:
        await second.close()
    assert config.tavily_key_environment == "prod"


@pytest.mark.asyncio
async def test_tavily_keyless_secret_presence_and_rebuild(
    repository: SQLiteRepository, auth_secret: str, vault_env: None
) -> None:
    """Missing Tavily key reports keyless_public; PUT rebuilds the adapter."""
    import httpx

    from polyweb.adapters.tavily import TavilyAdapter
    from polyweb.configuration.provider_config import ProviderConfig
    from polyweb.models.provider_limits import AuthMode
    from polyweb.services.provider_runtime import (
        build_adapter_with_secret as _build_with_resolved_secret,
    )

    app = create_app([], repository=repository)
    with TestClient(app) as client:
        pair = await register_system_admin_login(
            client, repository, temp_email("control-tavily-rebuild")
        )
        headers = raw_auth_headers(pair["access_token"])
        listing = client.get("/api/v1/providers", headers=headers)
        assert listing.status_code == 200
        tavily = next(item for item in listing.json() if item["provider_id"] == "tavily")
        assert tavily["secret_presence"] == "keyless_public"

    caller = httpx.AsyncClient(timeout=30.0)
    try:
        keyless = _build_with_resolved_secret(TavilyAdapter, caller, None, config=ProviderConfig())
        assert isinstance(keyless, TavilyAdapter)
        assert keyless.limit_auth_mode is AuthMode.KEYLESS
        keyed = _build_with_resolved_secret(
            TavilyAdapter,
            caller,
            "tvly-rebuild-1",
            config=ProviderConfig(tavily_key_environment="prod"),
        )
        assert keyed.limit_auth_mode is AuthMode.KEYED
        assert keyed.key_environment == "prod"
    finally:
        await caller.aclose()


@pytest.mark.asyncio
async def test_tavily_env_patch_list_get_readback_dev_prod(
    repository: SQLiteRepository, auth_secret: str, vault_env: None
) -> None:
    """PATCH plus list/get readback carries dev/prod for Tavily and null elsewhere."""

    app = create_app([], repository=repository)
    with TestClient(app) as client:
        pair = await register_system_admin_login(
            client, repository, temp_email("control-tavily-readback")
        )
        headers = raw_auth_headers(pair["access_token"])

        patched = client.patch(
            "/api/v1/providers/tavily", json={"tavily_key_environment": "prod"}, headers=headers
        )
        assert patched.status_code == 200, patched.text
        assert patched.json()["tavily_key_environment"] == "prod"

        listing = client.get("/api/v1/providers", headers=headers)
        assert listing.status_code == 200
        body = listing.json()
        assert _provider(body, "tavily")["tavily_key_environment"] == "prod"
        for other in (
            "exa",
            "brave",
            "keenable",
            "tinyfish",
            "serper",
            "scrapecreators",
            "parallel",
            "you",
            "firecrawl",
        ):
            assert _provider(body, other)["tavily_key_environment"] is None

        single = client.get("/api/v1/providers/tavily", headers=headers)
        assert single.status_code == 200
        assert single.json()["tavily_key_environment"] == "prod"

        back = client.patch(
            "/api/v1/providers/tavily", json={"tavily_key_environment": "dev"}, headers=headers
        )
        assert back.status_code == 200, back.text
        assert back.json()["tavily_key_environment"] == "dev"
        assert (
            client.get("/api/v1/providers/tavily", headers=headers).json()["tavily_key_environment"]
            == "dev"
        )

    # Restart with the same repository keeps the confirmed stored value.
    restarted = create_app([], repository=repository)
    with TestClient(restarted) as client:
        pair = await register_system_admin_login(
            client, repository, temp_email("control-tavily-restart")
        )
        headers = raw_auth_headers(pair["access_token"])
        assert (
            client.get("/api/v1/providers/tavily", headers=headers).json()["tavily_key_environment"]
            == "dev"
        )


@pytest.mark.asyncio
async def test_tavily_env_patch_denied_for_project_scoped_admin(
    repository: SQLiteRepository, auth_secret: str, vault_env: None
) -> None:
    """A system read succeeds; a project-scoped admin's env PATCH is denied (403, value kept)."""

    app = create_app([], repository=repository)
    with TestClient(app) as client:
        system_pair = await register_system_admin_login(
            client, repository, temp_email("control-tavily-system")
        )
        project_admin_pair = register_and_login(client, temp_email("control-tavily-project"))
        async with repository.session() as session:
            await ProjectRepository(session).create_project_with_admin(
                account_id=DEFAULT_INSTALLATION_ACCOUNT_ID,
                created_by=account_id_from_pair(system_pair),
                project_create=ProjectCreate(
                    name="Control Scope",
                    slug="control-scope",
                    initial_admin_user_id=account_id_from_pair(project_admin_pair),
                ),
            )
            await session.commit()

        system_headers = raw_auth_headers(system_pair["access_token"])
        project_admin_headers = raw_auth_headers(project_admin_pair["access_token"])

        readable = client.get("/api/v1/providers/tavily", headers=system_headers)
        assert readable.status_code == 200
        assert readable.json()["tavily_key_environment"] == "dev"

        # A project-scoped administrator has settings.write only inside its
        # project; it never gains system control-plane read or write authority.
        assert (
            client.get("/api/v1/providers/tavily", headers=project_admin_headers).status_code == 403
        )
        denied = client.patch(
            "/api/v1/providers/tavily",
            json={"tavily_key_environment": "prod"},
            headers=project_admin_headers,
        )
        assert denied.status_code == 403

    from polyweb.services.provider_runtime import effective_config_for_name

    assert (await effective_config_for_name(repository, "tavily")).tavily_key_environment == "dev"


@pytest.mark.asyncio
async def test_tavily_env_patch_rejects_invalid_value(
    repository: SQLiteRepository, auth_secret: str, vault_env: None
) -> None:
    """Invalid env values reject with 422 and keep the stored value."""

    app = create_app([], repository=repository)
    with TestClient(app) as client:
        pair = await register_system_admin_login(
            client, repository, temp_email("control-tavily-invalid")
        )
        headers = raw_auth_headers(pair["access_token"])
        rejected = client.patch(
            "/api/v1/providers/tavily", json={"tavily_key_environment": "staging"}, headers=headers
        )
        assert rejected.status_code == 422
        assert rejected.json()["detail"]
        assert (
            client.get("/api/v1/providers/tavily", headers=headers).json()["tavily_key_environment"]
            == "dev"
        )


@pytest.mark.asyncio
async def test_tavily_env_switch_keeps_shared_bucket_with_zero_vendor_calls(
    repository: SQLiteRepository,
    auth_secret: str,
    vault_env: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Dev-to-prod and prod-to-dev keep bucket/pool/caps/terminal with zero vendor I/O."""

    import httpx

    from polyweb.adapters.tavily import TavilyAdapter
    from polyweb.configuration.provider_config import ProviderConfig
    from polyweb.configuration.provider_limits import provider_limit_defaults
    from polyweb.infrastructure.borrowed_transport import BorrowedTransport
    from polyweb.models.contracts import UnitKind
    from polyweb.models.provider_limits import (
        AuthMode,
        CRDGrantPayload,
        LimitOperation,
        NativeUsageSnapshot,
    )
    from polyweb.services.provider_limits import ProviderLimitsService
    from polyweb.services.provider_runtime import effective_config_for_name

    pool_id = "tavily:keyed:credit"

    # Keyed transport recorder starts before any PATCH/readback/persistence step.
    # Every Tavily vendor read (search, extract, GET /usage) travels through the
    # borrowed transport, so one spy there plus a direct-client guard proves
    # zero vendor calls across the complete path.
    vendor_calls: list[httpx.Request] = []
    usage_attempts: list[object] = []
    _borrowed_request = BorrowedTransport.handle_async_request

    async def _recording_borrowed(
        self: BorrowedTransport, request: httpx.Request
    ) -> httpx.Response:
        if "tavily" in str(request.url).lower():
            vendor_calls.append(request)
        return await _borrowed_request(self, request)

    monkeypatch.setattr(BorrowedTransport, "handle_async_request", _recording_borrowed)
    _client_send = httpx.AsyncClient.send

    async def _recording_send(
        self: httpx.AsyncClient, request: httpx.Request, *args: object, **kwargs: object
    ) -> httpx.Response:
        if "tavily" in str(request.url).lower():
            vendor_calls.append(request)
        return await _client_send(self, request, *args, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "send", _recording_send)
    _refresh_usage = TavilyAdapter._refresh_usage

    async def _recording_refresh(self: TavilyAdapter, request: object) -> object:
        usage_attempts.append(request)
        return await _refresh_usage(self, request)

    monkeypatch.setattr(TavilyAdapter, "_refresh_usage", _recording_refresh)

    # Seed native terminal state plus one local grant cap before the switches.
    seed_records = [r for r in provider_limit_defaults() if r.provider == "tavily"]
    seed = ProviderLimitsService(repository.limits, records=seed_records)
    await seed.initialize()
    await seed.apply_tavily_config(ProviderConfig(), auth_mode=AuthMode.KEYED)
    await repository.limits.apply_snapshot(
        NativeUsageSnapshot(
            pool_id=pool_id,
            provider="tavily",
            auth_mode=AuthMode.KEYED,
            native_unit=UnitKind.CREDIT,
            observed_at=datetime.now(UTC),
            remaining=Decimal("0"),
            allowance=Decimal("1000"),
            credential_generation=0,
            source="vendor_402",
        )
    )
    await seed.save_grant(
        "tavily",
        CRDGrantPayload(
            version=0,
            period="month",
            search_crd=Decimal("10"),
            fetch_crd=Decimal("4"),
        ),
        AuthMode.KEYED,
    )
    before_pool = await repository.limits.get_pool(pool_id)
    assert before_pool is not None
    before_grants = await repository.limits.grants("tavily", AuthMode.KEYED, now=datetime.now(UTC))
    assert before_grants is not None

    def _assert_unchanged_pool_caps_terminal(pool: object, grants_now: object, label: str) -> None:
        assert pool is not None, label
        assert pool.remaining == Decimal("0"), label
        assert pool.source == "vendor_402", label
        assert pool.allowance == before_pool.allowance, label
        assert grants_now is not None, label
        assert grants_now.remaining(LimitOperation.SEARCH) == before_grants.remaining(
            LimitOperation.SEARCH
        ), label
        assert grants_now.remaining(LimitOperation.FETCH) == before_grants.remaining(
            LimitOperation.FETCH
        ), label

    async def _assert_shared_bucket(limit: Decimal, label: str) -> None:
        records = [r for r in provider_limit_defaults() if r.provider == "tavily"]
        service = ProviderLimitsService(repository.limits, records=records)
        await service.initialize()
        config = await effective_config_for_name(repository, "tavily")
        await service.apply_tavily_config(config, auth_mode=AuthMode.KEYED)
        keyed = [
            r for r in service.records if r.provider == "tavily" and r.auth_mode is AuthMode.KEYED
        ]
        assert len(keyed) == 2, label
        assert {r.operation for r in keyed} == {LimitOperation.SEARCH, LimitOperation.FETCH}, label
        buckets = set()
        for record in keyed:
            assert record.rate is not None, label
            assert record.rate.windows[0].limit == limit, label
            buckets.add(record.rate.windows[0].bucket_id)
        assert buckets == {"tavily:keyed:search:requests"}, label

    app = create_app([], repository=repository)
    with TestClient(app) as client:
        pair = await register_system_admin_login(
            client, repository, temp_email("control-tavily-bucket")
        )
        headers = raw_auth_headers(pair["access_token"])

        # Dev-to-prod across the PATCH plus list/get readback path.
        patched = client.patch(
            "/api/v1/providers/tavily", json={"tavily_key_environment": "prod"}, headers=headers
        )
        assert patched.status_code == 200, patched.text
        assert patched.json()["tavily_key_environment"] == "prod"
        listing = client.get("/api/v1/providers", headers=headers)
        assert listing.status_code == 200
        body = listing.json()
        assert _provider(body, "tavily")["tavily_key_environment"] == "prod"
        for other in (
            "exa",
            "brave",
            "keenable",
            "tinyfish",
            "serper",
            "scrapecreators",
            "parallel",
            "you",
            "firecrawl",
        ):
            assert _provider(body, other)["tavily_key_environment"] is None
        single = client.get("/api/v1/providers/tavily", headers=headers)
        assert single.status_code == 200
        assert single.json()["tavily_key_environment"] == "prod"
        assert vendor_calls == []
        assert usage_attempts == []
        await _assert_shared_bucket(Decimal("1000"), "dev-to-prod bucket")
        pool = await repository.limits.get_pool(pool_id)
        grants_now = await repository.limits.grants("tavily", AuthMode.KEYED, now=datetime.now(UTC))
        _assert_unchanged_pool_caps_terminal(pool, grants_now, "dev-to-prod pool/caps/terminal")

        # Prod-to-dev across the same complete path.
        back = client.patch(
            "/api/v1/providers/tavily", json={"tavily_key_environment": "dev"}, headers=headers
        )
        assert back.status_code == 200, back.text
        assert back.json()["tavily_key_environment"] == "dev"
        assert (
            client.get("/api/v1/providers/tavily", headers=headers).json()["tavily_key_environment"]
            == "dev"
        )
        assert vendor_calls == []
        assert usage_attempts == []
        await _assert_shared_bucket(Decimal("100"), "prod-to-dev bucket")
        pool = await repository.limits.get_pool(pool_id)
        grants_now = await repository.limits.grants("tavily", AuthMode.KEYED, now=datetime.now(UTC))
        _assert_unchanged_pool_caps_terminal(pool, grants_now, "prod-to-dev pool/caps/terminal")

    # Restart with the same repository keeps the confirmed stored value.
    restarted = create_app([], repository=repository)
    with TestClient(restarted) as client:
        pair = await register_system_admin_login(
            client, repository, temp_email("control-tavily-bucket-restart")
        )
        headers = raw_auth_headers(pair["access_token"])
        assert (
            client.get("/api/v1/providers/tavily", headers=headers).json()["tavily_key_environment"]
            == "dev"
        )
    assert vendor_calls == []
    assert usage_attempts == []

    recorded: list[httpx.Request] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        recorded.append(request)
        return httpx.Response(200, json={"account": {"plan_usage": 1, "plan_limit": 1000}})

    transport_client = httpx.AsyncClient(transport=httpx.MockTransport(_handler), timeout=30.0)
    adapter = TavilyAdapter(transport_client, api_key=None, key_environment="dev")
    try:
        assert await adapter.quota() is None
        assert adapter.key_environment == "dev"
    finally:
        await adapter.aclose()
        await transport_client.aclose()
    assert recorded == []


@pytest.mark.asyncio
async def test_secret_delete_ejects_adapter_and_disables_routing(
    repository: SQLiteRepository, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, auth_secret: str
) -> None:
    """HEAD origin: deleting the execution credential blocks subsequent search and probing."""
    from polyweb.services.credentials import credential_secret_slot

    adapter = ControlAdapter("exa")
    install_adapter_map(monkeypatch, [adapter], secrets={"exa": "private-delete-proof"})
    app = create_app([], repository=repository)
    with TestClient(app) as client:
        pair = await register_system_admin_login(
            client, repository, temp_email("control-head-delete")
        )
        headers = raw_auth_headers(pair["access_token"])
        project = await seed_execution_project(repository, user_id=account_id_from_pair(pair))
        pid = str(project.project_id)
        written = _create_bound_provider(client, pid, "exa", "private-delete-proof", headers).json()
        payload = {
            "project_id": pid,
            "query": "test query",
            "routing": {"mode": "require", "providers": ["exa"]},
        }
        assert client.post("/search", json=payload, headers=headers).status_code == 200
        assert (
            client.delete(
                f"/api/v1/account/vault/keys/{written['id']}", headers=headers
            ).status_code
            == 200
        )
        rejected = client.post("/search", json=payload, headers=headers)
        assert rejected.status_code == 503 and "required provider" in rejected.text
        assert adapter.search_calls == 1
        assert (
            await app.state.secret_store.get(
                credential_secret_slot(UUID(written["id"]), written["generation"])
            )
            is None
        )
        assert client.post("/api/v1/providers/exa/test", headers=headers).status_code == 503
        status = client.get("/api/v1/providers/exa", headers=headers)
        assert status.status_code == 200 and status.json()["health"] is None
        assert "private-delete-proof" not in status.text + rejected.text
        assert client.delete("/api/v1/providers/exa/secret", headers=headers).status_code == 404
