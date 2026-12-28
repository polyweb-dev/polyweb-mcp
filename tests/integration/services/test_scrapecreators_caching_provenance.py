"""Integration tests for ScrapeCreators Delivery 09 (POLYWEBMCP-165).

Covers real SQLite + polyweb-cache.db + ExecutionService + REST + Local MCP +
Forwarded MCP end-to-end parity:
- Parent freshness bucket wire transmission (0, 12h->omit, 5d->3d, 10d->7d,
  20d->14d, 30d->30d, admin opt-in OFF vs ON, CacheMode.LIVE).
- Confirmed 0-credit upstream hits: 100% micro/native/CRD refund, zero double
  usage counting, origin anchoring, and subsequent local L3 origin preservation.
- Stale and future ``cached_at`` handling without local re-caching or replay.
- Separation of 0-credit non-cached responses (empty IG comments) from L4 hits.
- Canonical URL aliases, different cursors, cross-project misses, revoked/swapped
  bindings, and policy refusal before cache reads.
- Strict local-only ``cache_mode="cached"`` with zero upstream traffic/probes.
- 1:1 REST == Local MCP == Forwarded MCP provenance parity, cache metrics
  analytics (``hits_by_tier["upstream"]``, ``upstream_hits``), and traces
  (``cache_hit_tier``, ``cache_origin``, ``billed=False``, content suppressed).
"""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, cast
from uuid import UUID

import httpx
import pytest
import pytest_asyncio
from mcp.server.fastmcp import FastMCP
from pydantic import SecretStr
from sqlalchemy import text

from polyweb.configuration.config import get_settings
from polyweb.configuration.provider_config import ProviderConfig, ProviderName
from polyweb.configuration.provider_limits import provider_limit_defaults, provider_tier_defaults
from polyweb.infrastructure.encrypted_store import EncryptedDbSecretStore, load_secret_codec
from polyweb.mcp.server import create_server, shutdown_injected_observability
from polyweb.models.cache import (
    CacheHitTier,
    CacheMode,
    CacheOrigin,
    CacheScope,
    EffectiveCachePolicy,
)
from polyweb.models.contracts import (
    FetchedDocument,
    FetchRequest,
    FetchResponse,
    RoutingMode,
    RoutingPreference,
    SearchRequest,
    SearchResponse,
    SearchResult,
    UnitKind,
)
from polyweb.models.credentials import CredentialOperation
from polyweb.models.execution_failures import ExecutionBindingMissing
from polyweb.models.projects import (
    CredentialOwnerScope,
    ExecutionSettings,
    PermissionAction,
    ProjectCreate,
    ProjectRolloutState,
)
from polyweb.models.provider_limits import (
    AuthMode,
    Confidence,
    LimitDeniedError,
    NativeUsageSnapshot,
    ProviderObservationScope,
    native_pool_id,
)
from polyweb.models.provider_options import FetchProviderOptions, ScrapeCreatorsFetchOptions
from polyweb.models.providers import PoolCreate
from polyweb.models.schema_enums import UpstreamScope
from polyweb.models.settings import (
    ProjectSettingsUpdate,
    SystemExecutionDefaults,
    SystemSettingsUpdate,
)
from polyweb.models.users import UserPrincipal
from polyweb.models.vault import VaultKeyCreate
from polyweb.persistence.bindings import ProjectBindingRepository
from polyweb.persistence.credentials import CredentialRepository
from polyweb.persistence.key_pools import KeyPoolRepository, KeyPoolValues
from polyweb.persistence.storage import SQLiteRepository
from polyweb.routers.api import create_app
from polyweb.services.authorization import human_principal
from polyweb.services.cache_runtime import CacheOnlyMissError
from polyweb.services.execution import ExecutionService
from polyweb.services.execution_forward import ExecutionForwarder
from polyweb.services.execution_scope import execution_attribution, resolve_execution_boundary
from polyweb.services.pool_materializer import materialize_pools
from polyweb.services.pools import PoolService
from polyweb.services.projects import ProjectService
from polyweb.services.provider_limits import ProviderLimitsService
from polyweb.services.provider_runtime import persist_provider_config
from polyweb.services.settings import SettingsService
from polyweb.services.vault_keys import VaultKeyService
from tests.fixtures.api_keys import issue_project_key
from tests.fixtures.auth import (
    TEMP_PASSWORD,
    auth_headers,
    create_temp_user,
    raw_auth_headers,
    temp_email,
    temp_principal,
)

NOW = datetime(2026, 12, 22, 12, 0, 0, tzinfo=UTC)
_KEY_A = "sc_test_d09_alpha_1_000000000001"
_KEY_B = "sc_test_d09_alpha_2_000000000002"
_SC_BASE_POOL = native_pool_id("scrapecreators", AuthMode.KEYED, UnitKind.CREDIT)


@pytest_asyncio.fixture
async def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("POLYWEB_ENCRYPTION_KEY", "sc-d09-integration-passphrase-165")
    monkeypatch.setenv("POLYWEB_ENCRYPTION_KEY_FILE", str(tmp_path / ".secret"))
    monkeypatch.setenv("POLYWEB_AUTH_JWT_SECRET", "k" * 40)
    get_settings.cache_clear()
    repo = await SQLiteRepository.open(tmp_path / "sc-d09.db")
    try:
        secret_store = EncryptedDbSecretStore(repo, load_secret_codec(get_settings()))
        limits = ProviderLimitsService(
            repo.limits,
            records=[r for r in provider_limit_defaults() if r.provider == "scrapecreators"],
            tier_defaults={
                k: v for k, v in provider_tier_defaults().items() if k == "scrapecreators:keyed"
            },
            clock=lambda: NOW,
        )
        await limits.initialize()
        for disabled in (ProviderName.KEENABLE, ProviderName.TAVILY):
            await persist_provider_config(repo, disabled, ProviderConfig(enable_mask=0))
        await persist_provider_config(
            repo, ProviderName.SCRAPECREATORS, ProviderConfig(enable_mask=7)
        )
        admin_user = await create_temp_user(repo, temp_email("sc-d09-admin"), system_admin=True)
        admin = temp_principal(admin_user)
        ps = ProjectService(repo, rollout_state=ProjectRolloutState.PROJECTS_STRICT)
        proj_a = await ps.create_project(admin, ProjectCreate(name="D09 Project A"))
        proj_b = await ps.create_project(admin, ProjectCreate(name="D09 Project B"))

        # Provision team pool + two keys on the same team + micro budget, granted & bound cleanly.
        pools = PoolService(repo)
        pool = await pools.create_pool(
            admin,
            PoolCreate(
                provider_type="scrapecreators",
                label="Team Alpha",
                upstream_scope=UpstreamScope.ACCOUNT,
                pool_key="team-alpha-d09",
                constraints=[],
            ),
        )
        vault = VaultKeyService(repo, secret_store)
        cred_a = await vault.create(
            admin,
            VaultKeyCreate(
                provider_type="scrapecreators",
                label="sc-a",
                secret=SecretStr(_KEY_A),
            ),
        )
        cred_b = await vault.create(
            admin,
            VaultKeyCreate(
                provider_type="scrapecreators",
                label="sc-b",
                secret=SecretStr(_KEY_B),
            ),
        )
        await pools.link_scrapecreators_team_credential(admin, pool.id, cred_a.id)
        await pools.link_scrapecreators_team_credential(admin, pool.id, cred_b.id)
        async with repo.session() as session:
            kp_repo = KeyPoolRepository(session)
            kp_a = await kp_repo.create(
                credential_id=cred_a.id,
                project_id=proj_a.id,
                provider_type="scrapecreators",
                created_by=admin.id,
                values=KeyPoolValues(
                    label="D09 Budget A",
                    budget_limit=50_000,  # $0.05 micro budget to verify 100% refund
                    budget_window_seconds=2_592_000,
                    operations=["search", "fetch"],
                ),
            )
            await materialize_pools(session)
            await session.commit()
        pool_id = ProviderObservationScope(
            credential_id=cred_a.id,
            upstream_pool_id=pool.id,
            credential_generation=1,
        ).native_pool_id(_SC_BASE_POOL)
        await repo.limits.apply_snapshot(
            NativeUsageSnapshot(
                pool_id=pool_id,
                provider="scrapecreators",
                auth_mode=AuthMode.KEYED,
                native_unit=UnitKind.CREDIT,
                observed_at=NOW,
                source="vendor_api",
                confidence=Confidence.AUTHORITATIVE,
                remaining=Decimal("500"),
                allowance=None,
                reset_at=None,
                credential_generation=1,
                upstream_pool_id=pool.id,
            )
        )
        binding_a = await _bind(
            repo, project_id=proj_a.id, credential_id=cred_a.id, actor_id=admin.id, label="sc-a"
        )
        binding_b = await _bind(
            repo, project_id=proj_b.id, credential_id=cred_a.id, actor_id=admin.id, label="sc-b"
        )
        yield {
            "repo": repo,
            "secret_store": secret_store,
            "limits": limits,
            "admin": admin,
            "admin_user": admin_user,
            "proj_a": proj_a.id,
            "proj_b": proj_b.id,
            "pool_id": pool.id,
            "key_pool_a": kp_a.id,
            "native_pool_id": pool_id,
            "cred_a": cred_a.id,
            "cred_b": cred_b.id,
            "binding_a": binding_a,
            "binding_b": binding_b,
        }
    finally:
        await repo.close()
        get_settings.cache_clear()


async def _bind(
    repo: SQLiteRepository,
    *,
    project_id: UUID,
    credential_id: UUID,
    actor_id: UUID,
    label: str,
    priority: int = 1,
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
            route_label=label,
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


async def _boundary(repo: SQLiteRepository, actor: UserPrincipal, project_id: UUID):
    res = await resolve_execution_boundary(
        repo, human_principal(actor), project_id=project_id, action=PermissionAction.FETCH_EXECUTE
    )
    return execution_attribution(res.context), res.context


def _sc_fetch_req(
    url: str,
    *,
    opts: ScrapeCreatorsFetchOptions | None = None,
    cache_mode: CacheMode = CacheMode.AUTO,
) -> FetchRequest:
    return FetchRequest(
        url=url,  # type: ignore[arg-type]
        routing=RoutingPreference(mode=RoutingMode.REQUIRE, providers=["scrapecreators"]),
        provider_options=FetchProviderOptions(scrapecreators=opts) if opts else None,
        cache_mode=cache_mode,
    )


async def _tool(srv: FastMCP, op: str, req: dict[str, object]) -> dict[str, Any]:
    res = await srv.call_tool(op, {"request": req})
    assert isinstance(res, tuple)
    return cast(dict[str, Any], res[1])


async def test_freshness_buckets_upstream_hit_100pct_refund_and_origin_anchoring(
    world: dict[str, Any],
) -> None:
    repo: SQLiteRepository = world["repo"]
    seen_requests: list[httpx.Request] = []
    mode_state: dict[str, Any] = {"kind": "upstream_fresh"}
    origin_fresh = NOW - timedelta(days=2)
    origin_stale = NOW - timedelta(days=10)
    origin_future = NOW + timedelta(hours=3)

    def _handler(request: httpx.Request) -> httpx.Response:
        seen_requests.append(request)
        path = request.url.path
        if path == "/v1/youtube/video/transcript":
            kind = mode_state["kind"]
            if kind == "upstream_fresh":
                return httpx.Response(
                    200,
                    json={
                        "success": True,
                        "credits_charged": 0,
                        "credits_remaining": 500,
                        "cached": True,
                        "cached_at": origin_fresh.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
                        "transcript_only_text": "Synthetic transcript body.",
                    },
                )
            if kind == "upstream_stale":
                return httpx.Response(
                    200,
                    json={
                        "success": True,
                        "credits_charged": 0,
                        "credits_remaining": 500,
                        "cached": True,
                        "cached_at": origin_stale.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
                        "transcript_only_text": "Stale transcript body.",
                    },
                )
            if kind == "upstream_future":
                return httpx.Response(
                    200,
                    json={
                        "success": True,
                        "credits_charged": 0,
                        "credits_remaining": 500,
                        "cached": True,
                        "cached_at": origin_future.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
                        "transcript_only_text": "Future transcript body.",
                    },
                )
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "credits_charged": 1,
                    "credits_remaining": 499,
                    "transcript_only_text": "Fresh live transcript.",
                },
            )
        if path == "/v2/instagram/post/comments":
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "credits_charged": 0,
                    "credits_remaining": 500,
                    "comments": [],
                },
            )
        if path == "/v1/twitter/profile":
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "credits_charged": 1,
                    "credits_remaining": 499,
                    "legacy": {"screen_name": "acme", "name": "Acme", "description": "Hello"},
                },
            )
        if path == "/v1/reddit/subreddit":
            cur = request.url.params.get("after", "p1")
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "credits_charged": 1,
                    "credits_remaining": 499,
                    "posts": [
                        {
                            "title": f"Post {cur}",
                            "permalink": f"/r/python/comments/{cur}/post/",
                            "selftext": f"Body for {cur}",
                        }
                    ],
                },
            )
        return httpx.Response(404, json={"success": False, "error": "not_found"})

    client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
    svc = ExecutionService(
        repository=repo,
        secret_store=world["secret_store"],
        limits=world["limits"],
        client=client,
    )
    assert svc.cache_service is not None
    svc.cache_service._clock = lambda: NOW
    attr_a, ctx_a = await _boundary(repo, world["admin"], world["proj_a"])
    attr_b, ctx_b = await _boundary(repo, world["admin"], world["proj_b"])

    try:
        # 1. Verify parent freshness buckets on the actual HTTP wire (0, 12h, 5d, 10d, 20d, 30d).
        mode_state["kind"] = "live"
        bucket_cases = [
            (0, False, None),
            (43_200, True, None),  # 12h -> omit
            (432_000, True, "3d"),  # 5d -> 3d
            (864_000, True, "7d"),  # 10d -> 7d
            (1_728_000, True, "14d"),  # 20d -> 14d
            (2_592_000, True, "30d"),  # 30d -> 30d
            (2_592_000, False, None),  # admin opt-in OFF -> omit
        ]
        for idx, (ttl_s, opt_in, expected_wire) in enumerate(bucket_cases):
            pol = EffectiveCachePolicy(
                cache_enabled=True,
                scrapecreators_upstream_cache_enabled=opt_in,
                scrapecreators_fetch_cache_ttl_seconds=ttl_s,
            )
            seen_requests.clear()
            await svc.fetch(
                _sc_fetch_req(
                    f"https://www.youtube.com/watch?v=vid{idx:08d}",
                    opts=ScrapeCreatorsFetchOptions(resource="transcript"),
                ),
                attribution=attr_a,
                context=ctx_a,
                cache_policy=pol,
            )
            assert len(seen_requests) == 1
            assert seen_requests[0].url.params.get("cache_max_age") == expected_wire

        # Explicit CacheMode.LIVE omits cache_max_age even when opted in with 30d TTL.
        pol_30d = EffectiveCachePolicy(
            cache_enabled=True,
            cache_scope=CacheScope.ACCOUNT,
            scrapecreators_upstream_cache_enabled=True,
            scrapecreators_fetch_cache_ttl_seconds=2_592_000,
        )
        seen_requests.clear()
        await svc.fetch(
            _sc_fetch_req(
                "https://www.youtube.com/watch?v=vidlive0001",
                opts=ScrapeCreatorsFetchOptions(resource="transcript", cache_max_age="30d"),
                cache_mode=CacheMode.LIVE,
            ),
            attribution=attr_a,
            context=ctx_a,
            cache_policy=pol_30d,
        )
        assert len(seen_requests) == 1
        assert "cache_max_age" not in seen_requests[0].url.params

        # 2. Confirmed 0-credit upstream hit -> 100% refund + L4 UPSTREAM -> L3 preserves origin.
        async with repo.session() as session:
            before_micros = int(
                (
                    await session.execute(
                        text(
                            "SELECT COALESCE(SUM(spent_micros), 0) "
                            "FROM pool_budget_usage WHERE pool_id = :pid"
                        ),
                        {"pid": str(world["key_pool_a"])},
                    )
                ).scalar_one()
            )
            before_attempts = {
                str(r[0])
                for r in (
                    await session.execute(text("SELECT attempt_id FROM dispatch_settlements"))
                ).all()
            }
        mode_state["kind"] = "upstream_fresh"
        seen_requests.clear()
        tx_req = _sc_fetch_req(
            "https://www.youtube.com/watch?v=viduphit001",
            opts=ScrapeCreatorsFetchOptions(resource="transcript"),
        )
        r_up = await svc.fetch(tx_req, attribution=attr_a, context=ctx_a, cache_policy=pol_30d)
        assert len(seen_requests) == 1
        assert seen_requests[0].url.params.get("cache_max_age") == "30d"
        assert r_up.cache is not None
        assert r_up.cache.cached is True
        assert r_up.cache.tier is CacheHitTier.UPSTREAM
        assert r_up.cache.origin is CacheOrigin.UPSTREAM
        assert r_up.cache.cached_at == origin_fresh
        assert r_up.cache.estimated_savings_usd == Decimal("0.00188")
        assert r_up.usage is not None and r_up.usage.units == Decimal("0")
        assert r_up.usage.metadata.get("upstream_cached") is True

        # Verify 100% micro & native refund in DB for the upstream-hit dispatch!
        async with repo.session() as session:
            after_micros = int(
                (
                    await session.execute(
                        text(
                            "SELECT COALESCE(SUM(spent_micros), 0) "
                            "FROM pool_budget_usage WHERE pool_id = :pid"
                        ),
                        {"pid": str(world["key_pool_a"])},
                    )
                ).scalar_one()
            )
            assert after_micros == before_micros
            all_settle = (
                (
                    await session.execute(
                        text(
                            "SELECT attempt_id, reserved_micros, actual_native_text, "
                            "actual_crd_text, actual_micros, state "
                            "FROM dispatch_settlements ORDER BY rowid DESC"
                        )
                    )
                )
                .mappings()
                .all()
            )
            new_rows = [r for r in all_settle if str(r["attempt_id"]) not in before_attempts]
            assert len(new_rows) == 1
            settle_row = new_rows[0]
            assert int(settle_row["reserved_micros"]) == 1880
            assert Decimal(str(settle_row["actual_native_text"])) == Decimal("0")
            assert Decimal(str(settle_row["actual_crd_text"])) == Decimal("0")
            assert int(settle_row["actual_micros"]) == 0
            assert settle_row["state"] == "settled"

            usage_rows = (
                (
                    await session.execute(
                        text(
                            "SELECT units, cost_usd, unit_kind, metadata "
                            "FROM usage_events WHERE provider = 'scrapecreators' AND units = '0'"
                        )
                    )
                )
                .mappings()
                .all()
            )
            # Exactly one 0-credit usage row for the upstream hit (no double-counting!).
            assert len(usage_rows) == 1
            assert Decimal(str(usage_rows[0]["cost_usd"])) == Decimal("0")
            assert json.loads(str(usage_rows[0]["metadata"])).get("upstream_cached") is True

        # Second call hits local L3 (zero upstream calls) and preserves origin=UPSTREAM & cached_at!
        seen_requests.clear()
        r_l3 = await svc.fetch(tx_req, attribution=attr_a, context=ctx_a, cache_policy=pol_30d)
        assert seen_requests == []
        assert r_l3.cache is not None
        assert r_l3.cache.cached is True
        assert r_l3.cache.tier is CacheHitTier.URL
        assert r_l3.cache.origin is CacheOrigin.UPSTREAM
        assert r_l3.cache.cached_at == origin_fresh

        # 3. Cross-project read misses even though cache_scope=ACCOUNT!
        r_proj_b = await svc.fetch(tx_req, attribution=attr_b, context=ctx_b, cache_policy=pol_30d)
        assert len(seen_requests) == 1
        assert r_proj_b.cache is not None and r_proj_b.cache.tier is CacheHitTier.UPSTREAM

        # 4. Stale & future cached_at -> NOT stored locally, NO paid replay!
        pol_7d = EffectiveCachePolicy(
            cache_enabled=True,
            scrapecreators_upstream_cache_enabled=True,
            scrapecreators_fetch_cache_ttl_seconds=604_800,
        )
        for kind, vid, expect_ts in (
            ("upstream_stale", "vidstale001", origin_stale),
            ("upstream_future", "vidfuture01", None),
        ):
            mode_state["kind"] = kind
            req_bad = _sc_fetch_req(
                f"https://www.youtube.com/watch?v={vid}",
                opts=ScrapeCreatorsFetchOptions(resource="transcript"),
            )
            seen_requests.clear()
            resp_bad = await svc.fetch(
                req_bad, attribution=attr_a, context=ctx_a, cache_policy=pol_7d
            )
            assert len(seen_requests) == 1  # No paid replay!
            assert resp_bad.cache is not None
            assert resp_bad.cache.tier is CacheHitTier.UPSTREAM
            assert resp_bad.cache.origin is CacheOrigin.UPSTREAM
            assert resp_bad.cache.cached_at == expect_ts
            # Cache-only read must MISS (was not stored locally) with zero upstream calls!
            seen_requests.clear()
            with pytest.raises(CacheOnlyMissError):
                await svc.fetch(
                    req_bad.model_copy(update={"cache_mode": CacheMode.CACHED}),
                    attribution=attr_a,
                    context=ctx_a,
                    cache_policy=pol_7d,
                )
            assert seen_requests == []

        # 5. 0-credit non-cached empty Instagram comments -> MISS (NOT UPSTREAM!), origin=LOCAL.
        ig_req = _sc_fetch_req(
            "https://www.instagram.com/p/EMPTY001/",
            opts=ScrapeCreatorsFetchOptions(resource="comments"),
        )
        seen_requests.clear()
        r_ig1 = await svc.fetch(ig_req, attribution=attr_a, context=ctx_a, cache_policy=pol_7d)
        assert len(seen_requests) == 1
        assert r_ig1.usage is not None and r_ig1.usage.units == Decimal("0")
        assert r_ig1.cache is not None
        assert r_ig1.cache.cached is False
        assert r_ig1.cache.tier is CacheHitTier.MISS
        assert r_ig1.cache.origin is None
        seen_requests.clear()
        r_ig2 = await svc.fetch(ig_req, attribution=attr_a, context=ctx_a, cache_policy=pol_7d)
        assert seen_requests == []
        assert r_ig2.cache is not None
        assert r_ig2.cache.tier is CacheHitTier.URL
        assert r_ig2.cache.origin is CacheOrigin.LOCAL

        # 6. Canonical URL aliases hit same L3 entry; different cursors miss!
        seen_requests.clear()
        await svc.fetch(
            _sc_fetch_req("https://twitter.com/Acme"),
            attribution=attr_a,
            context=ctx_a,
            cache_policy=pol_7d,
        )
        assert len(seen_requests) == 1
        r_alias = await svc.fetch(
            _sc_fetch_req("https://x.com/acme/"),
            attribution=attr_a,
            context=ctx_a,
            cache_policy=pol_7d,
        )
        assert len(seen_requests) == 1
        assert r_alias.cache is not None and r_alias.cache.tier is CacheHitTier.URL

        seen_requests.clear()
        await svc.fetch(
            _sc_fetch_req(
                "https://www.reddit.com/r/python", opts=ScrapeCreatorsFetchOptions(cursor="c1")
            ),
            attribution=attr_a,
            context=ctx_a,
            cache_policy=pol_7d,
        )
        await svc.fetch(
            _sc_fetch_req(
                "https://www.reddit.com/r/python", opts=ScrapeCreatorsFetchOptions(cursor="c2")
            ),
            attribution=attr_a,
            context=ctx_a,
            cache_policy=pol_7d,
        )
        assert len(seen_requests) == 2

        # 7. Policy denial fails closed BEFORE cache read (15-cr IG replies blocked at cap=1).
        seen_requests.clear()
        with pytest.raises(LimitDeniedError):
            await svc.fetch(
                _sc_fetch_req(
                    "https://www.instagram.com/p/EMPTY001/",
                    opts=ScrapeCreatorsFetchOptions(resource="comments", include_replies=True),
                    cache_mode=CacheMode.CACHED,
                ),
                attribution=attr_a,
                context=ctx_a,
                cache_policy=pol_7d,
            )
        assert seen_requests == []

        # 8. Revoking all project A bindings fails closed before cache read!
        async with repo.session() as session:
            await session.execute(
                text("DELETE FROM project_provider_bindings WHERE project_id = :pid"),
                {"pid": str(world["proj_a"])},
            )
            await session.commit()
        seen_requests.clear()
        with pytest.raises(ExecutionBindingMissing):
            await svc.fetch(
                _sc_fetch_req("https://x.com/acme", cache_mode=CacheMode.CACHED),
                attribution=attr_a,
                context=ctx_a,
                cache_policy=pol_7d,
            )
        assert seen_requests == []

        # Re-binding to credential B (new binding UUID) isolates cache -> cold miss!
        await _bind(
            repo,
            project_id=world["proj_a"],
            credential_id=world["cred_b"],
            actor_id=world["admin"].id,
            label="sc-a-rebound",
        )
        seen_requests.clear()
        with pytest.raises(CacheOnlyMissError):
            await svc.fetch(
                _sc_fetch_req("https://x.com/acme", cache_mode=CacheMode.CACHED),
                attribution=attr_a,
                context=ctx_a,
                cache_policy=pol_7d,
            )
        assert seen_requests == []
    finally:
        await svc.aclose()
        await client.aclose()


async def test_rest_local_mcp_forwarded_mcp_parity_traces_and_analytics(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo: SQLiteRepository = world["repo"]
    origin_ts = datetime.now(UTC).replace(microsecond=0) - timedelta(hours=6)
    origin_iso = origin_ts.strftime("%Y-%m-%dT%H:%M:%S.000Z")
    seen_paths: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        seen_paths.append(request.url.path)
        if request.url.path == "/v1/youtube/video/transcript":
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "credits_charged": 0,
                    "credits_remaining": 500,
                    "cached": True,
                    "cached_at": origin_iso,
                    "transcript_only_text": "Synthetic parity transcript.",
                },
            )
        return httpx.Response(404, json={"success": False, "error": "not_found"})

    # Configure project A with upstream cache opt-in + 30d ScrapeCreators Fetch TTL.
    settings_svc = SettingsService(repo)
    sys_doc = await settings_svc.get_system_settings(world["admin"])
    await settings_svc.update_system_settings(
        world["admin"],
        SystemSettingsUpdate(
            expected_revision=sys_doc.revision,
            execution=SystemExecutionDefaults(
                scrapecreators_upstream_cache_enabled=True,
                scrapecreators_fetch_cache_ttl_seconds=2_592_000,
            ),
        ),
    )
    prj_doc = await settings_svc.get_project_settings(world["admin"], world["proj_a"])
    await settings_svc.update_project_settings(
        world["admin"],
        world["proj_a"],
        ProjectSettingsUpdate(
            expected_revision=prj_doc.project_revision,
            execution=ExecutionSettings(
                scrapecreators_upstream_cache_enabled=True,
                scrapecreators_fetch_cache_ttl_seconds=2_592_000,
            ),
        ),
    )

    upstream_transport = httpx.MockTransport(_handler)
    monkeypatch.setattr(
        "polyweb.routers.api.create_async_client",
        lambda: httpx.AsyncClient(transport=upstream_transport),
    )
    monkeypatch.setattr(
        "polyweb.mcp.server.create_async_client",
        lambda: httpx.AsyncClient(transport=upstream_transport),
    )
    app = create_app(None, repository=repo, secret_store=world["secret_store"])
    issued = await issue_project_key(
        repo,
        owner=world["admin"],
        project_id=world["proj_a"],
    )
    key_token = issued.key
    pid_str = str(world["proj_a"])
    req_body: dict[str, object] = {
        "project_id": pid_str,
        "url": "https://www.youtube.com/watch?v=parity00001",
        "routing": {"mode": "require", "providers": ["scrapecreators"]},
        "providerOptions": {"scrapecreators": {"resource": "transcript"}},
    }

    def _stable_cache(c: dict[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in c.items() if k != "age_seconds"}

    async with app.router.lifespan_context(app):
        assert app.state.cache is not None
        api_tr = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=api_tr, base_url="http://api.test") as api:
            # 1. REST call -> L4 upstream hit!
            r_rest_up = await api.post("/fetch", json=req_body, headers=auth_headers(key_token))
            assert r_rest_up.status_code == 200
            rest_up_cache = r_rest_up.json()["cache"]
            assert rest_up_cache["cached"] is True
            assert rest_up_cache["tier"] == "upstream"
            assert rest_up_cache["origin"] == "upstream"
            assert rest_up_cache["cached_at"].startswith(origin_ts.strftime("%Y-%m-%dT%H:%M:%S"))
            assert rest_up_cache["estimated_savings_usd"] == "0.00188"
            assert len(seen_paths) == 1

            # 2. REST second call -> L3 local hit preserving origin="upstream"!
            r_rest_l3 = await api.post("/fetch", json=req_body, headers=auth_headers(key_token))
            assert r_rest_l3.status_code == 200
            rest_l3_cache = r_rest_l3.json()["cache"]
            assert rest_l3_cache["cached"] is True
            assert rest_l3_cache["tier"] == "url"
            assert rest_l3_cache["origin"] == "upstream"
            assert rest_l3_cache["cached_at"] == rest_up_cache["cached_at"]
            assert len(seen_paths) == 1

            # 3. Forwarded MCP -> 1:1 parity on L3 hit + L4 upstream hit on a fresh video!
            orig_fwd = ExecutionForwarder

            class _AsgiForwarder(orig_fwd):
                def __init__(self, base_url: str, **kw: Any) -> None:
                    super().__init__(
                        base_url,
                        client=httpx.AsyncClient(transport=api_tr, base_url=base_url),
                        timeout_seconds=kw.get("timeout_seconds", 30.0),
                    )

            monkeypatch.setattr("polyweb.mcp.server.ExecutionForwarder", _AsgiForwarder)
            monkeypatch.setenv("POLYWEB_EXECUTION_AUTHORITY_URL", "http://api.test")
            monkeypatch.setenv("POLYWEB_EXECUTION_MCP_STANDALONE", "false")
            get_settings.cache_clear()

            srv_fwd = create_server(None, repository=repo, stdio_token=key_token)
            async with srv_fwd._mcp_server.lifespan(srv_fwd._mcp_server):
                fwd_l3 = await _tool(srv_fwd, "fetch", req_body)
                assert _stable_cache(fwd_l3["cache"]) == _stable_cache(rest_l3_cache)

                req_fwd_up = {
                    **req_body,
                    "url": "https://www.youtube.com/watch?v=parity00002",
                }
                fwd_up = await _tool(srv_fwd, "fetch", req_fwd_up)
                assert _stable_cache(fwd_up["cache"]) == _stable_cache(rest_up_cache)
            await shutdown_injected_observability(srv_fwd)

            # 4. Cache analytics endpoint reports hits_by_tier["upstream"] & upstream_hits!
            login_resp = await api.post(
                "/auth/jwt/login",
                data={"username": world["admin_user"].email, "password": TEMP_PASSWORD},
            )
            assert login_resp.status_code == 200
            admin_hdr = raw_auth_headers(login_resp.json()["access_token"])
            metrics_resp = await api.get(
                f"/api/v1/projects/{pid_str}/cache/metrics", headers=admin_hdr
            )
            assert metrics_resp.status_code == 200
            snap = metrics_resp.json()
            assert snap["hits_by_tier"].get("upstream", 0) >= 2
            assert snap["hits_by_tier"].get("url", 0) >= 2
            assert any(b["upstream_hits"] >= 2 for b in snap["timeline"])

            # 5. Traces report cache_hit_tier, cache_origin, billed=False, full content, no secrets
            traces_resp = await api.get(f"/api/v1/projects/{pid_str}/traces", headers=admin_hdr)
            assert traces_resp.status_code == 200
            items = traces_resp.json()["items"]
            up_traces = [t for t in items if t.get("cache_hit_tier") == "upstream"]
            l3_traces = [t for t in items if t.get("cache_hit_tier") == "url"]
            assert up_traces and l3_traces
            assert all(t["cache_origin"] == "upstream" for t in up_traces)
            assert all(t["cache_origin"] == "upstream" for t in l3_traces)
            assert all(t["billed"] is False and t["cost_usd"] == "0" for t in up_traces)
            # Default Full requests captures public transcript while stripping secrets/billing.
            assert repo.database_path is not None
            with sqlite3.connect(repo.database_path) as conn:
                bodies = conn.execute(
                    "SELECT attributes_json FROM trace_spans WHERE provider = 'scrapecreators'"
                ).fetchall()
                assert bodies
                assert any(
                    "Synthetic parity transcript" in (raw_attrs or "") for (raw_attrs,) in bodies
                )
                for (raw_attrs,) in bodies:
                    blob = raw_attrs or ""
                    assert "credits_remaining" not in blob
                    assert "x-api-key" not in blob.lower()

    # 6. After REST closes & releases A3 authority, standalone Local MCP achieves 1:1 parity!
    monkeypatch.delenv("POLYWEB_EXECUTION_AUTHORITY_URL", raising=False)
    monkeypatch.setenv("POLYWEB_EXECUTION_MCP_STANDALONE", "true")
    get_settings.cache_clear()

    srv_local = create_server(None, repository=repo, stdio_token=key_token)
    async with srv_local._mcp_server.lifespan(srv_local._mcp_server):
        req_local_up = {
            **req_body,
            "url": "https://www.youtube.com/watch?v=parity00003",
        }
        local_up = await _tool(srv_local, "fetch", req_local_up)
        local_l3 = await _tool(srv_local, "fetch", req_local_up)
        assert _stable_cache(local_up["cache"]) == _stable_cache(rest_up_cache)
        assert _stable_cache(local_l3["cache"]) == _stable_cache(rest_l3_cache)
    await shutdown_injected_observability(srv_local)


async def test_real_two_project_mixed_auto_account_sharing_and_sc_binding_isolation(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Prove real ExecutionService shares ACCOUNT cache for Tavily across projects with distinct
    ScrapeCreators binding UUIDs while isolating ScrapeCreators entries by project and binding."""
    from polyweb.adapters.base import ProviderAdapter, ProviderCapabilities
    from polyweb.infrastructure.resilience import ProviderError, ProviderOperationError
    from polyweb.models.project_routing import (
        OperationOrderUpdate,
        RoutingOperation,
        RoutingStrategy,
    )
    from polyweb.services.project_routing import ProjectRoutingService

    repo: SQLiteRepository = world["repo"]
    secret_store: EncryptedDbSecretStore = world["secret_store"]
    admin: UserPrincipal = world["admin"]
    proj_a: UUID = world["proj_a"]
    proj_b: UUID = world["proj_b"]
    limits: ProviderLimitsService = world["limits"]
    assert world["binding_a"] != world["binding_b"]
    await persist_provider_config(repo, ProviderName.TAVILY, ProviderConfig(enable_mask=7))

    tav_state = {"search": 0, "fetch": 0, "fail_fetch": False}
    sc_state = {"fetch": 0}

    class _StubTavily(ProviderAdapter):
        @property
        def name(self) -> str:
            return "tavily"

        @property
        def capabilities(self) -> ProviderCapabilities:
            return ProviderCapabilities(search=True, fetch=True, cost_estimate=False)

        async def estimate_cost(self, *_a: Any, **_kw: Any) -> Any:
            return None

        async def search(self, request: SearchRequest) -> SearchResponse:
            tav_state["search"] += 1
            return SearchResponse(
                query=request.query,
                provider="tavily",
                results=[
                    SearchResult(
                        title="Asyncio",
                        url="https://docs.python.org/3/library/asyncio.html",
                        snippet="Python asyncio event loop guide.",
                    )
                ],
            )

        async def fetch(self, request: FetchRequest) -> FetchResponse:
            tav_state["fetch"] += 1
            if tav_state["fail_fetch"]:
                raise ProviderOperationError(
                    ProviderError(
                        provider="tavily",
                        code="provider_error",
                        message="transient tavily failure",
                        retryable=False,
                        status_code=503,
                    )
                )
            return FetchResponse(
                provider="tavily",
                document=FetchedDocument(
                    url=request.url,
                    content="Tavily extracted YouTube page content.",
                    fetched_at=NOW,
                ),
            )

    class _StubSC(ProviderAdapter):
        @property
        def name(self) -> str:
            return "scrapecreators"

        @property
        def capabilities(self) -> ProviderCapabilities:
            return ProviderCapabilities(search=True, fetch=True, cost_estimate=False)

        async def estimate_cost(self, *_a: Any, **_kw: Any) -> Any:
            return None

        async def search(self, request: SearchRequest) -> SearchResponse:
            return SearchResponse(
                query=request.query,
                provider="scrapecreators",
                results=[
                    SearchResult(
                        title="SC",
                        url="https://example.org/sc",
                        snippet="SC search result.",
                    )
                ],
            )

        async def fetch(self, request: FetchRequest) -> FetchResponse:
            sc_state["fetch"] += 1
            return FetchResponse(
                provider="scrapecreators",
                document=FetchedDocument(
                    url=request.url,
                    content="ScrapeCreators failover transcript.",
                    fetched_at=NOW,
                    metadata={"platform": "youtube", "resource": "video"},
                ),
                provider_metadata={
                    "route_id": "youtube.video.fetch",
                    "platform": "youtube",
                    "resource": "video",
                },
            )

    # Bind Tavily to both real projects (each already has its own distinct SC binding UUID!).
    vk = VaultKeyService(repo, secret_store)
    tav_key = await vk.create(
        admin,
        VaultKeyCreate(
            provider_type="tavily",
            label="Tavily Shared",
            secret=SecretStr("tvly-test-key-0000000001"),
        ),
    )
    async with repo.session() as session:
        kp_repo = KeyPoolRepository(session)
        for pid, lbl in ((proj_a, "Tavily Pool A"), (proj_b, "Tavily Pool B")):
            await kp_repo.create(
                credential_id=tav_key.id,
                project_id=pid,
                provider_type="tavily",
                created_by=admin.id,
                values=KeyPoolValues(label=lbl, operations=["search", "fetch"]),
            )
        await kp_repo.create(
            credential_id=world["cred_a"],
            project_id=proj_b,
            provider_type="scrapecreators",
            created_by=admin.id,
            values=KeyPoolValues(
                label="D09 Budget B",
                budget_limit=50_000,
                budget_window_seconds=2_592_000,
                operations=["search", "fetch"],
            ),
        )
        await materialize_pools(session)
        await session.commit()
    for pid, lbl in ((proj_a, "tav-a"), (proj_b, "tav-b")):
        await _bind(
            repo,
            project_id=pid,
            credential_id=tav_key.id,
            actor_id=admin.id,
            label=lbl,
        )
    routing_svc = ProjectRoutingService(repo)
    for pid in (proj_a, proj_b):
        for op in (RoutingOperation.SEARCH, RoutingOperation.FETCH):
            await routing_svc.set(
                admin,
                pid,
                op,
                OperationOrderUpdate(
                    strategy=RoutingStrategy.CUSTOM, order=["tavily", "scrapecreators"]
                ),
            )

    tav_adapter, sc_adapter = _StubTavily(), _StubSC()

    def _build_stub(factory: Any, *_a: Any, **_kw: Any) -> ProviderAdapter:
        return tav_adapter if "tavily" in repr(factory).lower() else sc_adapter

    monkeypatch.setattr("polyweb.services.execution.build_adapter_with_secret", _build_stub)
    assert world["binding_a"] != world["binding_b"]
    svc = ExecutionService(
        repository=repo,
        secret_store=secret_store,
        limits=limits,
        enable_cache=True,
    )
    assert svc.cache_service is not None
    svc.cache_service._clock = lambda: NOW
    pol = EffectiveCachePolicy(
        cache_enabled=True,
        cache_scope=CacheScope.ACCOUNT,
        fetch_cache_ttl_seconds=3600,
        scrapecreators_fetch_cache_ttl_seconds=2_592_000,
    )
    try:
        sres_a = await resolve_execution_boundary(
            repo, human_principal(admin), project_id=proj_a, action=PermissionAction.SEARCH_EXECUTE
        )
        sres_b = await resolve_execution_boundary(
            repo, human_principal(admin), project_id=proj_b, action=PermissionAction.SEARCH_EXECUTE
        )
        ctx_a, ctx_b = sres_a.context, sres_b.context
        attr_a, attr_b = execution_attribution(ctx_a), execution_attribution(ctx_b)

        # 1. Mixed auto Search served by Tavily shares ACCOUNT cache across Alpha -> Beta!
        sq = SearchRequest(query="what is python asyncio event loop")
        sa = await svc.search(sq, attribution=attr_a, context=ctx_a, cache_policy=pol)
        sb = await svc.search(sq, attribution=attr_b, context=ctx_b, cache_policy=pol)
        assert sa.provider == "tavily" and sa.cache and sa.cache.tier is CacheHitTier.MISS
        assert sb.provider == "tavily" and sb.cache and sb.cache.tier is CacheHitTier.EXACT
        assert tav_state["search"] == 1

        # 2. Mixed auto 98-host Fetch served by Tavily shares ACCOUNT cache across Alpha -> Beta!
        fattr_a, fctx_a = await _boundary(repo, admin, proj_a)
        fattr_b, fctx_b = await _boundary(repo, admin, proj_b)
        fq_tav = FetchRequest(url="https://www.youtube.com/watch?v=realmixedtav1")
        fa = await svc.fetch(fq_tav, attribution=fattr_a, context=fctx_a, cache_policy=pol)
        fb = await svc.fetch(fq_tav, attribution=fattr_b, context=fctx_b, cache_policy=pol)
        assert fa.provider == "tavily" and fa.cache and fa.cache.ttl_seconds == 3600
        assert fb.provider == "tavily" and fb.cache and fb.cache.tier is CacheHitTier.URL
        assert tav_state["fetch"] == 1

        # 3. Failover to ScrapeCreators on Alpha stays strictly PROJECT + binding isolated!
        tav_state["fail_fetch"] = True
        fq_sc = FetchRequest(url="https://www.youtube.com/watch?v=realmixedsc01")
        sc_a1 = await svc.fetch(fq_sc, attribution=fattr_a, context=fctx_a, cache_policy=pol)
        assert sc_a1.provider == "scrapecreators" and sc_state["fetch"] == 1
        sc_a2 = await svc.fetch(fq_sc, attribution=fattr_a, context=fctx_a, cache_policy=pol)
        assert sc_a2.provider == "scrapecreators" and sc_a2.cache and sc_a2.cache.cached is True
        assert sc_state["fetch"] == 1
        # Project B misses Alpha's ScrapeCreators failover entry!
        sc_b = await svc.fetch(fq_sc, attribution=fattr_b, context=fctx_b, cache_policy=pol)
        assert sc_b.provider == "scrapecreators" and sc_b.cache and sc_b.cache.cached is False
        assert sc_state["fetch"] == 2

        # 4. Revoking Alpha's ScrapeCreators binding prevents Alpha from reading its prior SC entry!
        async with repo.session() as session:
            await session.execute(
                text(
                    "DELETE FROM project_provider_bindings "
                    "WHERE project_id = :pid AND credential_id = :cid"
                ),
                {"pid": str(proj_a), "cid": str(world["cred_a"])},
            )
            await session.commit()
        with pytest.raises(CacheOnlyMissError) as miss_after_revoke:
            await svc.fetch(
                fq_sc.model_copy(update={"cache_mode": CacheMode.CACHED}),
                attribution=fattr_a,
                context=fctx_a,
                cache_policy=pol,
            )
        assert miss_after_revoke.value.tier is CacheHitTier.MISS

        # Binding a new SC credential (new UUID) must still miss prior binding_a entry.
        await _bind(
            repo,
            project_id=proj_a,
            credential_id=world["cred_b"],
            actor_id=admin.id,
            label="sc-a-replacement",
        )
        with pytest.raises(CacheOnlyMissError) as miss_after_swap:
            await svc.fetch(
                fq_sc.model_copy(update={"cache_mode": CacheMode.CACHED}),
                attribution=fattr_a,
                context=fctx_a,
                cache_policy=pol,
            )
        assert miss_after_swap.value.tier is CacheHitTier.MISS
    finally:
        await svc.aclose()
