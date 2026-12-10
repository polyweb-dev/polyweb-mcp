"""Integration tests for PR 1 tiered search & fetch caching across REST, MCP, and CLI init."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import text

from polyweb.configuration.config import get_settings
from polyweb.configuration.database import resolve_cache_database_path
from polyweb.infrastructure.encrypted_store import EncryptedDbSecretStore, load_secret_codec
from polyweb.mcp.server import create_server
from polyweb.models.cache import CacheHitTier, CacheVolatilityTier
from polyweb.models.contracts import (
    FetchedDocument,
    FetchRequest,
    FetchResponse,
    SearchRequest,
    SearchResponse,
    SearchResult,
    UnitKind,
    UsageEvent,
    UsageOperation,
    UsageStatus,
)
from polyweb.models.projects import ProjectMemberAdd
from polyweb.persistence.database_cli import _run as db_cli_run
from polyweb.persistence.storage import SQLiteRepository
from polyweb.routers.api import create_app
from polyweb.services.monitoring import clear_quota_poll_cache
from polyweb.services.projects import ProjectService
from polyweb.services.provider_runtime import clear_config_cache
from tests.fixtures.a2_execution import RecordingAdapter
from tests.fixtures.api_keys import mcp_project_key
from tests.fixtures.auth import (
    TEMP_PASSWORD,
    create_temp_user,
    raw_auth_headers,
    temp_email,
    temp_principal,
)
from tests.fixtures.execution import install_adapter_map, seed_execution_project
from tests.fixtures.latency import drain_background_tasks, seed_latency_pools, seed_repository
from tests.fixtures.latency_servers import lift_repository_rate_windows


def _make_search_adapter(name: str = "exa") -> RecordingAdapter:
    adapter = RecordingAdapter(name)

    async def _search(self: RecordingAdapter, request: SearchRequest) -> SearchResponse:
        now = datetime.now(UTC)
        results = [
            SearchResult(
                title=f"Result {idx} for {request.query}",
                url=f"https://docs.example.com/item-{idx}",
                snippet=f"Detailed snippet {idx} explaining {request.query}.",
                source=self.name,
            )
            for idx in range(1, max(1, request.limit) + 1)
        ]
        return SearchResponse(
            query=request.query,
            provider=self.name,
            results=results,
            usage=UsageEvent(
                provider=self.name,
                operation=UsageOperation.SEARCH,
                units=Decimal("1"),
                unit_kind=UnitKind.REQUEST,
                display_unit="request",
                observed_at=now,
                latency_ms=42,
                status=UsageStatus.SUCCESS,
            ),
        )

    async def _fetch(self: RecordingAdapter, request: FetchRequest) -> FetchResponse:
        now = datetime.now(UTC)
        body = (
            "Comprehensive technical specification document for Polyweb caching verification. " * 20
        ).strip()
        if request.max_chars is not None:
            body = body[: request.max_chars]
        return FetchResponse(
            provider=self.name,
            document=FetchedDocument(
                url=request.url,
                title="Polyweb Spec",
                content=body,
                fetched_at=now,
            ),
            usage=UsageEvent(
                provider=self.name,
                operation=UsageOperation.FETCH,
                units=Decimal("1"),
                unit_kind=UnitKind.REQUEST,
                display_unit="request",
                observed_at=now,
                latency_ms=55,
                status=UsageStatus.SUCCESS,
            ),
        )

    adapter.search_handler = _search
    adapter.fetch_handler = _fetch
    return adapter


async def _login_headers(client: httpx.AsyncClient, email: str) -> dict[str, str]:
    response = await client.post(
        "/auth/jwt/login",
        data={"username": email, "password": TEMP_PASSWORD},
    )
    assert response.status_code == 200, response.text
    return raw_auth_headers(response.json()["access_token"])


@pytest.mark.asyncio
async def test_rest_and_mcp_l1_l3_caching_provenance_bypasses_rbac_and_revocation(
    tmp_path: Path, auth_secret: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    del auth_secret
    clear_config_cache()
    clear_quota_poll_cache()
    monkeypatch.setenv("POLYWEB_ENCRYPTION_KEY", "cache-integration-secret-passphrase")
    get_settings.cache_clear()

    db_path = tmp_path / "cache-api.db"
    repository = await SQLiteRepository.open(db_path)
    adapter = _make_search_adapter("exa")
    try:
        await seed_repository(repository, ["exa"])
        await lift_repository_rate_windows(repository, ["exa"])
        store = EncryptedDbSecretStore(repository, load_secret_codec(get_settings()))
        secrets: dict[str, str] = {}
        install_adapter_map(monkeypatch, [adapter], secrets=secrets)
        app = create_app([adapter], repository=repository, secret_store=store)

        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client,
        ):
            admin_row = await create_temp_user(
                repository, temp_email("cache-admin"), system_admin=True
            )
            admin_headers = await _login_headers(client, admin_row.email)
            admin_id = admin_row.id
            seeded = await seed_execution_project(repository, user_id=admin_id)
            project_id = seeded.project_id
            await seed_latency_pools(
                repository,
                project_id=project_id,
                actor_id=admin_id,
                store=store,
                providers=("exa",),
                secrets=secrets,
            )

            # Also add a standard non-admin member to verify cache RBAC.
            member_row = await create_temp_user(repository, temp_email("cache-member"))
            member_headers = await _login_headers(client, member_row.email)
            await ProjectService(repository).add_member(
                temp_principal(admin_row),
                project_id,
                ProjectMemberAdd(user_id=member_row.id),
            )

            # 1) Search miss -> L1 write -> L1 exact hit with superset limit slicing.
            q_evergreen = "what is reciprocal rank fusion algorithm"
            miss = await client.post(
                "/search",
                headers=admin_headers,
                json={
                    "query": q_evergreen,
                    "limit": 5,
                    "project_id": str(project_id),
                    "routing": {"mode": "require", "providers": ["exa"]},
                },
            )
            assert miss.status_code == 200, miss.text
            miss_body = miss.json()
            assert adapter.search_calls == 1
            assert miss_body["cache"]["cached"] is False
            assert miss_body["cache"]["tier"] == CacheHitTier.MISS.value
            assert miss_body["cache"]["category"] == CacheVolatilityTier.EVERGREEN.value
            assert len(miss_body["results"]) == 5
            assert all(item["cache"]["cached"] is False for item in miss_body["results"])

            # Normalized query with uppercase + trailing '?' + smaller limit hits L1!
            hit = await client.post(
                "/search",
                headers=admin_headers,
                json={
                    "query": "  What is Reciprocal Rank Fusion Algorithm? ",
                    "limit": 3,
                    "project_id": str(project_id),
                    "routing": {"mode": "require", "providers": ["exa"]},
                },
            )
            assert hit.status_code == 200, hit.text
            hit_body = hit.json()
            assert adapter.search_calls == 1  # Zero upstream calls on hit!
            assert len(hit_body["results"]) == 3
            assert hit_body["cache"]["cached"] is True
            assert hit_body["cache"]["tier"] == CacheHitTier.EXACT.value
            assert hit_body["cache"]["cached_at"] is not None
            assert hit_body["cache"]["age_seconds"] >= 0
            assert hit_body["cache"]["category"] == CacheVolatilityTier.EVERGREEN.value
            assert hit_body["usage"]["units"] == "0"
            assert hit_body["usage"]["unit_kind"] == UnitKind.FREE.value
            for item in hit_body["results"]:
                assert item["cache"]["cached"] is True
                assert item["cache"]["tier"] == CacheHitTier.EXACT.value
                assert item["cache"]["cached_at"] is not None
                assert item["cache"]["age_seconds"] >= 0

            # 2) Fetch miss -> L3 canonical URL hit (UTM stripped + max_chars sliced).
            f_miss = await client.post(
                "/fetch",
                headers=admin_headers,
                json={
                    "url": "https://docs.example.com/spec?utm_source=newsletter&ref=top",
                    "max_chars": 500,
                    "project_id": str(project_id),
                    "routing": {"mode": "require", "providers": ["exa"]},
                },
            )
            assert f_miss.status_code == 200, f_miss.text
            assert adapter.fetch_calls == 1
            assert f_miss.json()["cache"]["cached"] is False

            f_hit = await client.post(
                "/fetch",
                headers=admin_headers,
                json={
                    "url": "https://DOCS.EXAMPLE.COM/spec?ref=top&utm_medium=social",
                    "max_chars": 120,
                    "project_id": str(project_id),
                    "routing": {"mode": "require", "providers": ["exa"]},
                },
            )
            assert f_hit.status_code == 200, f_hit.text
            f_hit_body = f_hit.json()
            assert adapter.fetch_calls == 1
            assert f_hit_body["cache"]["cached"] is True
            assert f_hit_body["cache"]["tier"] == CacheHitTier.URL.value
            assert f_hit_body["cache"]["cached_at"] is not None
            assert len(f_hit_body["document"]["content"]) == 120

            # 3) Bypass enforcement: PII query never reads/writes cache; no_cache skips read.
            pii_1 = await client.post(
                "/search",
                headers=admin_headers,
                json={
                    "query": "invoice for alice@example.com",
                    "limit": 2,
                    "project_id": str(project_id),
                    "routing": {"mode": "require", "providers": ["exa"]},
                },
            )
            pii_2 = await client.post(
                "/search",
                headers=admin_headers,
                json={
                    "query": "invoice for alice@example.com",
                    "limit": 2,
                    "project_id": str(project_id),
                    "routing": {"mode": "require", "providers": ["exa"]},
                },
            )
            assert pii_1.status_code == 200 and pii_2.status_code == 200
            assert adapter.search_calls == 3  # Both bypassed cache!
            assert pii_1.json()["cache"]["tier"] == CacheHitTier.BYPASS.value
            assert pii_1.json()["cache"]["bypass_reason"] == "pii:email"

            # 4) Verify background telemetry flushed & metrics endpoint reports hit stats.
            await drain_background_tasks()
            await asyncio.sleep(0.05)

            metrics_res = await client.get(
                f"/api/v1/projects/{project_id}/cache/metrics",
                headers=member_headers,  # Standard member can view metrics (SETTINGS_READ)
            )
            assert metrics_res.status_code == 200, metrics_res.text
            metrics = metrics_res.json()
            assert metrics["active_backend"] == "sqlite"
            assert metrics["total_hits"] >= 2
            assert metrics["hits_by_tier"].get("exact", 0) >= 1
            assert metrics["hits_by_tier"].get("url", 0) >= 1
            assert metrics["total_misses"] >= 2
            assert metrics["total_bypasses"] >= 2
            assert metrics["storage_entries"] >= 2
            assert any(c["category"] == "evergreen" for c in metrics["categories"])

            # 5) Activity trace carries cache provenance fields & lookup span!
            app.state.observability.force_flush()
            traces_res = await client.get(
                f"/api/v1/projects/{project_id}/traces",
                headers=admin_headers,
            )
            assert traces_res.status_code == 200, traces_res.text
            trace_items = traces_res.json().get("items", [])
            cached_traces = [
                item for item in trace_items if item.get("cache_hit_tier") in ("exact", "url")
            ]
            assert len(cached_traces) >= 2
            exact_trace = next(t for t in cached_traces if t["cache_hit_tier"] == "exact")
            assert exact_trace["cached_at"] is not None
            assert exact_trace["cache_age_seconds"] >= 0
            detail_res = await client.get(
                f"/api/v1/projects/{project_id}/traces/{exact_trace['trace_id']}",
                headers=admin_headers,
            )
            assert detail_res.status_code == 200, detail_res.text
            detail_body = detail_res.json()
            span_names = {span["name"] for span in detail_body["spans"]}
            assert "polyweb.cache.lookup" in span_names
            assert detail_body["output"]["cache_hit_tier"] == "exact"
            assert all(r["cached"] is True for r in detail_body["output"]["results"])

            # 6) Cross-transport & account-scope sharing: MCP from another bound project
            # shares polyweb-cache.db with REST!
            mcp_auth, mcp_key = await mcp_project_key(repository, "cache-mcp-share")
            await seed_latency_pools(
                repository,
                project_id=mcp_key.project_id,
                actor_id=mcp_key.owner.id,
                store=store,
                providers=("exa",),
                secrets=secrets,
            )
            mcp_server = create_server(
                [adapter],
                repository=repository,
                auth_service=mcp_auth,
                stdio_token=SecretStr(mcp_key.raw),
            )
            _blocks, mcp_structured = await mcp_server.call_tool(
                "search",
                {
                    "request": {
                        "query": q_evergreen,
                        "limit": 2,
                        "project_id": str(mcp_key.project_id),
                        "routing": {"mode": "require", "providers": ["exa"]},
                    }
                },
            )
            assert adapter.search_calls == 3  # Still 3 — MCP hit the REST-warmed cache!
            assert isinstance(mcp_structured, dict)
            assert mcp_structured["cache"]["cached"] is True
            assert mcp_structured["cache"]["tier"] == CacheHitTier.EXACT.value
            assert len(mcp_structured["results"]) == 2
            assert all(r["cache"]["cached"] is True for r in mcp_structured["results"])

            # 7) RBAC & categorical purge / cleanup.
            forbidden_purge = await client.delete(
                f"/api/v1/projects/{project_id}/cache",
                headers=member_headers,
            )
            assert forbidden_purge.status_code == 403

            forbidden_cleanup = await client.post(
                f"/api/v1/projects/{project_id}/cache/cleanup",
                headers=member_headers,
            )
            assert forbidden_cleanup.status_code == 403

            forbidden_acct = await client.delete(
                "/api/v1/account/cache",
                headers=member_headers,
            )
            assert forbidden_acct.status_code == 403

            cleanup_res = await client.post(
                f"/api/v1/projects/{project_id}/cache/cleanup",
                headers=admin_headers,
            )
            assert cleanup_res.status_code == 200

            # Purge dynamic only -> evergreen entry survives!
            purge_dynamic = await client.delete(
                f"/api/v1/projects/{project_id}/cache",
                params={"category": "dynamic"},
                headers=admin_headers,
            )
            assert purge_dynamic.status_code == 200
            assert purge_dynamic.json()["purged_removed"] == 0

            # Purge evergreen -> removes our search entry!
            purge_evergreen = await client.delete(
                f"/api/v1/projects/{project_id}/cache",
                params={"category": "evergreen"},
                headers=admin_headers,
            )
            assert purge_evergreen.status_code == 200
            assert purge_evergreen.json()["purged_removed"] >= 1

            # 8) Fail-closed binding check: re-populate cache, then disable binding -> 503!
            repop = await client.post(
                "/search",
                headers=admin_headers,
                json={
                    "query": q_evergreen,
                    "limit": 2,
                    "project_id": str(project_id),
                    "routing": {"mode": "require", "providers": ["exa"]},
                },
            )
            assert repop.status_code == 200
            assert adapter.search_calls == 4

            async with repository.session() as session:
                await session.execute(
                    text(
                        "UPDATE project_provider_bindings SET enabled_operations = '[]' "
                        "WHERE project_id = :pid"
                    ),
                    {"pid": str(project_id)},
                )
                await session.commit()
            clear_config_cache(repository)

            revoked = await client.post(
                "/search",
                headers=admin_headers,
                json={
                    "query": q_evergreen,
                    "limit": 2,
                    "project_id": str(project_id),
                    "routing": {"mode": "require", "providers": ["exa"]},
                },
            )
            assert revoked.status_code == 503
            assert adapter.search_calls == 4  # Rejected before cache hit or upstream!

            # System admin can purge account cache cleanly.
            acct_purge = await client.delete("/api/v1/account/cache", headers=admin_headers)
            assert acct_purge.status_code == 200
            assert acct_purge.json()["purged_removed"] >= 1
    finally:
        await drain_background_tasks()
        clear_config_cache()
        clear_quota_poll_cache()
        await repository.close()


def test_polyweb_db_upgrade_initializes_sibling_cache_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`polyweb-db upgrade` creates polyweb.db and its sibling polyweb-cache.db."""

    monkeypatch.delenv("POLYWEB_DB", raising=False)
    monkeypatch.delenv("POLYWEB_CACHE_DB", raising=False)
    main_db = tmp_path / "fresh-polyweb.db"
    cache_db = resolve_cache_database_path(main_db)
    assert not cache_db.exists()

    rc = db_cli_run(["--database", str(main_db), "upgrade"])
    assert rc == 0
    assert main_db.exists()
    assert cache_db.exists()


@pytest.mark.asyncio
async def test_seed_dev_initializes_cache_database_and_system_cache_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`scripts/seed_dev.py` initializes sibling cache DB and v4 system cache defaults."""

    import importlib.util

    monkeypatch.setenv("POLYWEB_ENCRYPTION_KEY", "seed-dev-cache-test-passphrase")
    get_settings.cache_clear()

    spec = importlib.util.spec_from_file_location("seed_dev_mod", Path("scripts/seed_dev.py"))
    assert spec is not None and spec.loader is not None
    seed_dev = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(seed_dev)

    db_path = tmp_path / "polyweb.dev.db"
    cache_path = resolve_cache_database_path(db_path)
    from polyweb.configuration.config import Settings

    settings = Settings(_env_file=None)
    await seed_dev.seed_database(
        db_path,
        settings,
        keys={},
        password=SecretStr("PolywebDev123!"),
        embedding_base_url="http://127.0.0.1:8081",
        embedding_model="jinaai/jina-embeddings-v2-small-en",
        rerank_base_url="http://127.0.0.1:8082",
        rerank_model="cross-encoder/ms-marco-MiniLM-L6-v2",
    )
    assert db_path.exists()
    assert cache_path.exists()

    repo = await SQLiteRepository.open(db_path)
    try:
        from polyweb.persistence.settings import SystemSettingsRepository

        async with repo.session() as session:
            stored = await SystemSettingsRepository(session).get("projects")
        assert stored is not None
        assert stored.schema_version == 4
        assert stored.document["cache"]["embedding_backend"] == "openai_compat"
        assert stored.document["cache"]["embedding_base_url"] == "http://127.0.0.1:8081"
        assert stored.document["cache"]["rerank_backend"] == "tei"
        assert stored.document["cache"]["rerank_base_url"] == "http://127.0.0.1:8082"
    finally:
        await repo.close()
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_cache_verified_plan_enforces_live_pool_secret_binding_and_fanout_providers(
    tmp_path: Path, auth_secret: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Warm cache must still fail closed on paused pool, revoked secret, OAuth, or bad binding."""

    from uuid import uuid4

    del auth_secret
    clear_config_cache()
    clear_quota_poll_cache()
    monkeypatch.setenv("POLYWEB_ENCRYPTION_KEY", "test-cache-plan-passphrase")
    monkeypatch.delenv("POLYWEB_CACHE_DB", raising=False)
    monkeypatch.setenv("POLYWEB_CACHE_ENABLED", "true")
    get_settings.cache_clear()

    db_path = tmp_path / "cache-plan.db"
    repository = await SQLiteRepository.open(db_path)
    exa_adapter = _make_search_adapter("exa")
    tavily_adapter = _make_search_adapter("tavily")
    try:
        await seed_repository(repository, ["exa", "tavily"])
        await lift_repository_rate_windows(repository, ["exa", "tavily"])
        store = EncryptedDbSecretStore(repository, load_secret_codec(get_settings()))
        secrets: dict[str, str] = {}
        install_adapter_map(monkeypatch, [exa_adapter, tavily_adapter], secrets=secrets)
        app = create_app([exa_adapter, tavily_adapter], repository=repository, secret_store=store)

        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://test",
            ) as client,
        ):
            admin_row = await create_temp_user(
                repository, temp_email("cache-plan-admin"), system_admin=True
            )
            headers = await _login_headers(client, admin_row.email)
            seeded = await seed_execution_project(repository, user_id=admin_row.id)
            project_id = seeded.project_id
            await seed_latency_pools(
                repository,
                project_id=project_id,
                actor_id=admin_row.id,
                store=store,
                providers=("exa", "tavily"),
                secrets=secrets,
            )

            # 1) fanout=True + routing.providers=["tavily"] (default mode="auto") must ONLY
            # dispatch tavily, never exa, and cache under fanout:tavily.
            r_fan1 = await client.post(
                "/search",
                headers=headers,
                json={
                    "query": "what is fanout provider filtering algorithm",
                    "limit": 3,
                    "fanout": True,
                    "project_id": str(project_id),
                    "routing": {"providers": ["tavily"]},
                },
            )
            assert r_fan1.status_code == 200, r_fan1.text
            assert tavily_adapter.search_calls == 1
            assert exa_adapter.search_calls == 0

            r_fan2 = await client.post(
                "/search",
                headers=headers,
                json={
                    "query": "what is fanout provider filtering algorithm",
                    "limit": 3,
                    "fanout": True,
                    "project_id": str(project_id),
                    "routing": {"providers": ["tavily"]},
                },
            )
            assert r_fan2.status_code == 200, r_fan2.text
            assert r_fan2.json()["cache"]["cached"] is True
            assert tavily_adapter.search_calls == 1
            assert exa_adapter.search_calls == 0

            # 2) Warm single-provider cache on exa, then verify foreign/missing binding_id -> 503
            r_warm = await client.post(
                "/search",
                headers=headers,
                json={
                    "query": "what is consistent hashing algorithm",
                    "limit": 2,
                    "project_id": str(project_id),
                    "routing": {"mode": "require", "providers": ["exa"]},
                },
            )
            assert r_warm.status_code == 200, r_warm.text
            assert exa_adapter.search_calls == 1

            bad_binding = await client.post(
                "/search",
                headers=headers,
                json={
                    "query": "what is consistent hashing algorithm",
                    "limit": 2,
                    "project_id": str(project_id),
                    "routing": {
                        "mode": "require",
                        "providers": ["exa"],
                        "binding_id": str(uuid4()),
                    },
                },
            )
            assert bad_binding.status_code == 503
            assert exa_adapter.search_calls == 1

            # 3) Disabled pool must fail closed (503) even with warm L1 cache
            async with repository.session() as session:
                await session.execute(
                    text(
                        "UPDATE upstream_quota_pools SET status = 'disabled' "
                        "WHERE provider_type = 'exa'"
                    )
                )
                await session.commit()
            clear_config_cache(repository)

            paused_res = await client.post(
                "/search",
                headers=headers,
                json={
                    "query": "what is consistent hashing algorithm",
                    "limit": 2,
                    "project_id": str(project_id),
                    "routing": {"mode": "require", "providers": ["exa"]},
                },
            )
            assert paused_res.status_code == 503
            assert exa_adapter.search_calls == 1

            # Reactivate pool, then tombstone exa secret -> fail closed (503)
            from uuid import UUID

            from polyweb.services.credentials import credential_secret_slot

            async with repository.session() as session:
                await session.execute(
                    text(
                        "UPDATE upstream_quota_pools SET status = 'active' "
                        "WHERE provider_type = 'exa'"
                    )
                )
                row = (
                    await session.execute(
                        text(
                            "SELECT id, generation FROM provider_credentials "
                            "WHERE provider_type = 'exa' LIMIT 1"
                        )
                    )
                ).fetchone()
                assert row is not None
                slot_name = credential_secret_slot(UUID(str(row[0])), int(row[1]))
                await store.tombstone_in_session(session, slot_name)
                await session.commit()
            clear_config_cache(repository)

            tombstoned_res = await client.post(
                "/search",
                headers=headers,
                json={
                    "query": "what is consistent hashing algorithm",
                    "limit": 2,
                    "project_id": str(project_id),
                    "routing": {"mode": "require", "providers": ["exa"]},
                },
            )
            assert tombstoned_res.status_code == 503
            assert exa_adapter.search_calls == 1

            # 4) Disconnected OAuth credential -> fail closed (503) on warm tavily cache
            r_t_warm = await client.post(
                "/search",
                headers=headers,
                json={
                    "query": "what is paxos consensus algorithm",
                    "limit": 2,
                    "project_id": str(project_id),
                    "routing": {"mode": "require", "providers": ["tavily"]},
                },
            )
            assert r_t_warm.status_code == 200
            async with repository.session() as session:
                await session.execute(
                    text(
                        "UPDATE provider_credentials "
                        "SET auth_mode = 'oauth', created_by = :uid "
                        "WHERE provider_type = 'tavily'"
                    ),
                    {"uid": str(admin_row.id)},
                )
                await session.commit()
            clear_config_cache(repository)

            oauth_disc_res = await client.post(
                "/search",
                headers=headers,
                json={
                    "query": "what is paxos consensus algorithm",
                    "limit": 2,
                    "project_id": str(project_id),
                    "routing": {"mode": "require", "providers": ["tavily"]},
                },
            )
            assert oauth_disc_res.status_code == 503
    finally:
        await drain_background_tasks()
        clear_config_cache()
        clear_quota_poll_cache()
        await repository.close()
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_project_cleanup_tenant_isolation_tier_422_and_rest_trace_parity(
    tmp_path: Path, auth_secret: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Project cleanup cannot touch sibling projects, invalid tier -> 422, REST misses trace."""

    del auth_secret
    clear_config_cache()
    clear_quota_poll_cache()
    monkeypatch.setenv("POLYWEB_ENCRYPTION_KEY", "test-cache-iso-passphrase")
    monkeypatch.delenv("POLYWEB_CACHE_DB", raising=False)
    monkeypatch.setenv("POLYWEB_CACHE_ENABLED", "true")
    get_settings.cache_clear()

    db_path = tmp_path / "cache-iso.db"
    repository = await SQLiteRepository.open(db_path)
    adapter = _make_search_adapter("exa")
    try:
        await seed_repository(repository, ["exa"])
        await lift_repository_rate_windows(repository, ["exa"])
        store = EncryptedDbSecretStore(repository, load_secret_codec(get_settings()))
        secrets: dict[str, str] = {}
        install_adapter_map(monkeypatch, [adapter], secrets=secrets)
        app = create_app([adapter], repository=repository, secret_store=store)

        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://test",
            ) as client,
        ):
            admin_row = await create_temp_user(
                repository, temp_email("cache-iso-admin"), system_admin=True
            )
            headers = await _login_headers(client, admin_row.email)
            proj_a = (
                await seed_execution_project(repository, user_id=admin_row.id, name="Project A")
            ).project_id
            proj_b = (
                await seed_execution_project(repository, user_id=admin_row.id, name="Project B")
            ).project_id
            secrets_a: dict[str, str] = {}
            secrets_b: dict[str, str] = {}
            install_adapter_map(monkeypatch, [adapter], secrets=secrets_a)
            install_adapter_map(monkeypatch, [adapter], secrets=secrets_b)
            await seed_latency_pools(
                repository,
                project_id=proj_a,
                actor_id=admin_row.id,
                store=store,
                providers=("exa",),
                secrets=secrets_a,
            )
            await seed_latency_pools(
                repository,
                project_id=proj_b,
                actor_id=admin_row.id,
                store=store,
                providers=("exa",),
                secrets=secrets_b,
            )

            # Warm cache in Project A (miss) and Project B (miss with different query)
            miss_a = await client.post(
                "/search",
                headers=headers,
                json={
                    "query": "what is btree indexing algorithm",
                    "limit": 2,
                    "project_id": str(proj_a),
                    "routing": {"mode": "require", "providers": ["exa"]},
                },
            )
            assert miss_a.status_code == 200 and miss_a.json()["cache"]["tier"] == "miss"

            hit_a = await client.post(
                "/search",
                headers=headers,
                json={
                    "query": "what is btree indexing algorithm",
                    "limit": 2,
                    "project_id": str(proj_a),
                    "routing": {"mode": "require", "providers": ["exa"]},
                },
            )
            assert hit_a.status_code == 200 and hit_a.json()["cache"]["tier"] == "exact"

            bypass_a = await client.post(
                "/search",
                headers=headers,
                json={
                    "query": "user alice@example.com private query",
                    "limit": 2,
                    "project_id": str(proj_a),
                    "routing": {"mode": "require", "providers": ["exa"]},
                },
            )
            assert bypass_a.status_code == 200 and bypass_a.json()["cache"]["tier"] == "bypass"

            miss_b = await client.post(
                "/search",
                headers=headers,
                json={
                    "query": "what is lsm tree compaction algorithm",
                    "limit": 2,
                    "project_id": str(proj_b),
                    "routing": {"mode": "require", "providers": ["exa"]},
                },
            )
            assert miss_b.status_code == 200

            # Project A cleanup must count ONLY Project A's entries (1), never Project B's
            clean_a = await client.post(
                f"/api/v1/projects/{proj_a}/cache/cleanup",
                headers=headers,
            )
            assert clean_a.status_code == 200
            assert clean_a.json()["remaining_entries"] == 1

            # Unknown tier query param returns HTTP 422
            bad_tier = await client.delete(
                f"/api/v1/projects/{proj_a}/cache",
                params={"tier": "bogus_tier"},
                headers=headers,
            )
            assert bad_tier.status_code == 422

            # Flush traces & background cache telemetry; verify REST miss/bypass root span parity
            # and trace_id populated on cache-hit usage_events.
            await drain_background_tasks()
            cache_svc = app.state.execution.cache
            assert cache_svc is not None
            await asyncio.gather(*list(cache_svc._background_tasks), return_exceptions=True)
            await cache_svc.flush_touches()
            app.state.observability.force_flush()
            traces_res = await client.get(
                f"/api/v1/projects/{proj_a}/traces",
                headers=headers,
            )
            assert traces_res.status_code == 200
            tiers = {item.get("cache_hit_tier") for item in traces_res.json()["items"]}
            assert {"miss", "exact", "bypass"} <= tiers

            async with repository.session() as session:
                hit_rows = (
                    await session.execute(
                        text(
                            "SELECT trace_id, unit_kind FROM usage_events "
                            "WHERE project_id = :pid AND unit_kind = 'FREE'"
                        ),
                        {"pid": str(proj_a)},
                    )
                ).fetchall()
            assert len(hit_rows) >= 1
            assert any(row[0] is not None for row in hit_rows)
    finally:
        await drain_background_tasks()
        clear_config_cache()
        clear_quota_poll_cache()
        await repository.close()
        get_settings.cache_clear()
