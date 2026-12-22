"""Integration tests for ScrapeCreators Delivery 08 (POLYWEBMCP-164).

Covers pre-ranking/pre-cache route eligibility filtering, explicit resource and
cursor preservation through fallback, compatible Search fanout with attribution,
provider-wide concurrency across concurrent API, forwarded/local MCP, probes,
balance sync, and retries (with cancellation & slot release), 35s/45s standard
vs 90s/100s approved transcript budgets without extending caller deadlines,
Retry-After within deadline, zero extra sends after ambiguous/post-send failure,
independent team fallback, pinned binding_id restriction, and 1:1 REST == Local
MCP == Forwarded MCP error/behavior parity.
"""

from __future__ import annotations

import asyncio
import json
import time
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx
import pytest
import pytest_asyncio
from mcp.server.fastmcp.exceptions import ToolError
from pydantic import AnyHttpUrl, SecretStr

from polyweb.configuration.config import get_settings
from polyweb.configuration.provider_config import ProviderConfig, ProviderName
from polyweb.configuration.provider_limits import provider_limit_defaults, provider_tier_defaults
from polyweb.infrastructure.encrypted_store import EncryptedDbSecretStore, load_secret_codec
from polyweb.infrastructure.resilience import ProviderOperationError
from polyweb.mcp.server import create_server, shutdown_injected_observability
from polyweb.models.cache import CacheHitTier, EffectiveCachePolicy
from polyweb.models.contracts import (
    FetchRequest,
    RoutingMode,
    RoutingPreference,
    SearchRequest,
    UnitKind,
)
from polyweb.models.credentials import CredentialOperation
from polyweb.models.execution_failures import ExecutionBindingMissing, ExecutionRequestInvalid
from polyweb.models.projects import (
    CredentialOwnerScope,
    PermissionAction,
    ProjectCreate,
    ProjectRolloutState,
)
from polyweb.models.provider_limits import (
    AuthMode,
    Confidence,
    NativeUsageSnapshot,
    ProviderObservationScope,
    native_pool_id,
)
from polyweb.models.provider_options import (
    FetchProviderOptions,
    ScrapeCreatorsFetchOptions,
    ScrapeCreatorsSearchOptions,
    SearchProviderOptions,
)
from polyweb.models.providers import PoolCreate
from polyweb.models.schema_enums import UpstreamScope
from polyweb.models.settlement import SettlementState
from polyweb.models.users import UserPrincipal
from polyweb.models.vault import VaultKeyCreate
from polyweb.persistence.bindings import ProjectBindingRepository
from polyweb.persistence.credentials import CredentialRepository
from polyweb.persistence.key_pools import KeyPoolRepository, KeyPoolValues
from polyweb.persistence.storage import SQLiteRepository
from polyweb.routers.api import create_app
from polyweb.services.authorization import human_principal
from polyweb.services.execution import ExecutionService
from polyweb.services.execution_authority import ExecutionAuthority
from polyweb.services.execution_forward import DEADLINE_HEADER, ExecutionForwarder
from polyweb.services.execution_scope import execution_attribution, resolve_execution_boundary
from polyweb.services.pool_materializer import materialize_pools
from polyweb.services.pools import PoolService
from polyweb.services.projects import ProjectService
from polyweb.services.provider_limits import ProviderLimitsService
from polyweb.services.provider_probe import probe_provider_connection
from polyweb.services.provider_runtime import persist_provider_config
from polyweb.services.settlement import SettlementService
from polyweb.services.vault_keys import VaultKeyService
from tests.fixtures.api_keys import issue_project_key
from tests.fixtures.auth import create_temp_user, temp_email, temp_principal

NOW = datetime(2026, 12, 22, 12, 0, 0, tzinfo=UTC)
_KEY_A1 = "sc_test_d08_alpha_1_000000000001"
_KEY_A2 = "sc_test_d08_alpha_2_000000000002"
_KEY_B1 = "sc_test_d08_beta__1_000000000003"
_KEY_SERPER = "serper_test_d08_key_000000000001"
_SC_BASE_POOL = native_pool_id("scrapecreators", AuthMode.KEYED, UnitKind.CREDIT)


@pytest_asyncio.fixture
async def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("POLYWEB_ENCRYPTION_KEY", "sc-d08-integration-passphrase-164")
    monkeypatch.setenv("POLYWEB_ENCRYPTION_KEY_FILE", str(tmp_path / ".secret"))
    monkeypatch.setenv("POLYWEB_AUTH_JWT_SECRET", "j" * 40)
    get_settings.cache_clear()
    repo = await SQLiteRepository.open(tmp_path / "sc-d08.db")
    try:
        secret_store = EncryptedDbSecretStore(repo, load_secret_codec(get_settings()))
        limits = ProviderLimitsService(
            repo.limits,
            records=[
                r for r in provider_limit_defaults() if r.provider in {"scrapecreators", "serper"}
            ],
            tier_defaults={
                k: v
                for k, v in provider_tier_defaults().items()
                if k in {"scrapecreators:keyed", "serper:keyed"}
            },
            clock=lambda: NOW,
        )
        await limits.initialize()
        for disabled in (ProviderName.KEENABLE, ProviderName.TAVILY):
            await persist_provider_config(repo, disabled, ProviderConfig(enable_mask=0))
        await persist_provider_config(
            repo, ProviderName.SCRAPECREATORS, ProviderConfig(enable_mask=7)
        )
        await persist_provider_config(repo, ProviderName.SERPER, ProviderConfig(enable_mask=7))
        admin_user = await create_temp_user(repo, temp_email("sc-d08-admin"), system_admin=True)
        admin = temp_principal(admin_user)
        proj = await ProjectService(
            repo, rollout_state=ProjectRolloutState.PROJECTS_STRICT
        ).create_project(admin, ProjectCreate(name="D08 Project"))
        yield {
            "repo": repo,
            "secret_store": secret_store,
            "limits": limits,
            "admin": admin,
            "project_id": proj.id,
        }
    finally:
        await repo.close()
        get_settings.cache_clear()


async def _seed_sc_balance(
    repo: SQLiteRepository, *, upstream_pool_id: UUID, remaining: int, credential_id: UUID
) -> None:
    pool_id = ProviderObservationScope(
        credential_id=credential_id,
        upstream_pool_id=upstream_pool_id,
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
            remaining=Decimal(remaining),
            allowance=None,
            reset_at=None,
            credential_generation=1,
            upstream_pool_id=upstream_pool_id,
        )
    )


async def _bind(
    repo: SQLiteRepository,
    *,
    project_id: UUID,
    credential_id: UUID,
    actor_id: UUID,
    label: str,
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


async def _boundary(
    repo: SQLiteRepository, actor: UserPrincipal, project_id: UUID, action: PermissionAction
):
    res = await resolve_execution_boundary(
        repo, human_principal(actor), project_id=project_id, action=action
    )
    return execution_attribution(res.context), res.context


def _sc_ok_response(request: httpx.Request, *, balance: int = 99) -> httpx.Response:
    path = request.url.path
    if path == "/v1/account/credit-balance":
        return httpx.Response(
            200,
            headers={"content-type": "text/plain; charset=utf-8"},
            content=json.dumps({"success": True, "creditCount": balance}).encode(),
        )
    if path == "/v1/google/search":
        return httpx.Response(
            200,
            json={
                "success": True,
                "credits_charged": 1,
                "credits_remaining": balance,
                "results": [
                    {
                        "title": "SC Google Result",
                        "url": "https://example.org/sc-result",
                        "description": "SC snippet",
                    }
                ],
            },
        )
    if path == "/v1/linkedin/search/jobs":
        return httpx.Response(
            200,
            json={
                "success": True,
                "credits_charged": 1,
                "credits_remaining": balance,
                "jobs": [
                    {
                        "title": "Staff Infra Engineer",
                        "url": "https://www.linkedin.com/jobs/view/123456/",
                        "company": "Acme",
                    }
                ],
            },
        )
    if path == "/v2/instagram/post/comments":
        return httpx.Response(
            200,
            json={
                "success": True,
                "credits_charged": 1,
                "credits_remaining": balance,
                "comments": [{"id": "c1", "text": "Great breakdown"}],
            },
        )
    if path == "/v1/youtube/video/transcript":
        return httpx.Response(
            200,
            json={
                "success": True,
                "credits_charged": 1,
                "credits_remaining": balance,
                "transcript_only_text": "Transcript body text",
            },
        )
    return httpx.Response(
        200,
        json={
            "success": True,
            "credits_charged": 1,
            "credits_remaining": balance,
            "legacy": {"name": "Acme", "screen_name": "acme", "description": "Profile bio"},
        },
    )


def _serper_ok_response(request: httpx.Request) -> httpx.Response:
    if request.url.host == "scrape.serper.dev":
        return httpx.Response(200, json={"text": "Serper scraped page", "metadata": {"title": "S"}})
    return httpx.Response(
        200,
        json={
            "organic": [
                {
                    "title": "Serper Web Result",
                    "link": "https://example.org/serper-result",
                    "snippet": "Serper snippet",
                }
            ]
        },
    )


async def test_routing_eligibility_pre_cache_filtering_semantic_fallback_and_fanout(
    world: dict[str, Any],
) -> None:
    repo: SQLiteRepository = world["repo"]
    secret_store: EncryptedDbSecretStore = world["secret_store"]
    limits: ProviderLimitsService = world["limits"]
    admin: UserPrincipal = world["admin"]
    pid: UUID = world["project_id"]

    vault = VaultKeyService(repo, secret_store)
    pools = PoolService(repo)
    k_a1 = await vault.create(
        admin, VaultKeyCreate(provider_type="scrapecreators", label="A1", secret=SecretStr(_KEY_A1))
    )
    k_b1 = await vault.create(
        admin, VaultKeyCreate(provider_type="scrapecreators", label="B1", secret=SecretStr(_KEY_B1))
    )
    k_sp = await vault.create(
        admin, VaultKeyCreate(provider_type="serper", label="SP", secret=SecretStr(_KEY_SERPER))
    )
    team_a = await pools.create_pool(
        admin,
        PoolCreate(
            provider_type="scrapecreators",
            upstream_scope=UpstreamScope.ACCOUNT,
            pool_key="d08-team-alpha",
            label="Team Alpha",
            constraints=[],
        ),
    )
    team_b = await pools.create_pool(
        admin,
        PoolCreate(
            provider_type="scrapecreators",
            upstream_scope=UpstreamScope.ACCOUNT,
            pool_key="d08-team-beta",
            label="Team Beta",
            constraints=[],
        ),
    )
    await pools.link_scrapecreators_team_credential(admin, team_a.id, k_a1.id)
    await pools.link_scrapecreators_team_credential(admin, team_b.id, k_b1.id)
    await _bind(
        repo, project_id=pid, credential_id=k_a1.id, actor_id=admin.id, label="a1", priority=1
    )
    await _bind(
        repo, project_id=pid, credential_id=k_b1.id, actor_id=admin.id, label="b1", priority=2
    )
    await _bind(
        repo, project_id=pid, credential_id=k_sp.id, actor_id=admin.id, label="sp", priority=3
    )
    await _seed_sc_balance(repo, upstream_pool_id=team_a.id, remaining=20, credential_id=k_a1.id)
    await _seed_sc_balance(repo, upstream_pool_id=team_b.id, remaining=20, credential_id=k_b1.id)

    sc_calls: list[httpx.Request] = []
    serper_calls: list[httpx.Request] = []
    fail_sc_keys: set[str] = set()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.scrapecreators.com":
            sc_calls.append(request)
            if request.headers.get("x-api-key") in fail_sc_keys:
                return httpx.Response(
                    402,
                    json={
                        "success": False,
                        "credits_charged": 0,
                        "credits_remaining": 0,
                        "error": "insufficient_credits",
                    },
                )
            return _sc_ok_response(request)
        serper_calls.append(request)
        return _serper_ok_response(request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        svc = ExecutionService(
            repository=repo, secret_store=secret_store, client=http, limits=limits
        )
        try:
            policy = EffectiveCachePolicy()
            attr_s, ctx_s = await _boundary(repo, admin, pid, PermissionAction.SEARCH_EXECUTE)
            attr_f, ctx_f = await _boundary(repo, admin, pid, PermissionAction.FETCH_EXECUTE)

            # 1. Generic non-social URL filters out SC BEFORE ranking & cache lookup (0 SC calls)
            f1 = await svc.fetch(
                FetchRequest(project_id=pid, url=AnyHttpUrl("https://example.com/blog")),
                attribution=attr_f,
                context=ctx_f,
                cache_policy=policy,
            )
            f2 = await svc.fetch(
                FetchRequest(project_id=pid, url=AnyHttpUrl("https://example.com/blog")),
                attribution=attr_f,
                context=ctx_f,
                cache_policy=policy,
            )
            assert f1.provider == "serper"
            assert f2.cache is not None and f2.cache.cached and f2.cache.tier is CacheHitTier.URL
            assert len(sc_calls) == 0 and len(serper_calls) == 1

            # 2. Incompatible Search flag (domains) filters out SC before ranking/cache lookup
            s_dom = await svc.search(
                SearchRequest(project_id=pid, query="rust", domains=("rust-lang.org",)),
                attribution=attr_s,
                context=ctx_s,
                cache_policy=policy,
            )
            assert s_dom.provider == "serper" and len(sc_calls) == 0

            # 3. Explicit require on incompatible URL fails closed (422) before cache or vendor I/O
            with pytest.raises(ExecutionRequestInvalid):
                await svc.fetch(
                    FetchRequest(
                        project_id=pid,
                        url=AnyHttpUrl("https://example.com/blog"),
                        routing=RoutingPreference(
                            mode=RoutingMode.REQUIRE, providers=("scrapecreators",)
                        ),
                    ),
                    attribution=attr_f,
                    context=ctx_f,
                    cache_policy=policy,
                )
            assert len(sc_calls) == 0

            # 4. Compatible Search fanout fuses SC + Serper and preserves provider attribution
            fan = await svc.search(
                SearchRequest(
                    project_id=pid,
                    query="developer infra",
                    routing=RoutingPreference(mode=RoutingMode.FANOUT),
                ),
                attribution=attr_s,
                context=ctx_s,
            )
            assert set(fan.participating_providers) == {"scrapecreators", "serper"}
            assert {w.provider for w in fan.waterfall} == {"scrapecreators", "serper"}
            assert len(sc_calls) == 2

            # 5. Explicit resource preserved across SC team fallback; never falls back to Serper
            fail_sc_keys.add(_KEY_A1)
            jobs_ok = await svc.search(
                SearchRequest(
                    project_id=pid,
                    query="infra",
                    routing=RoutingPreference(
                        mode=RoutingMode.PREFER,
                        providers=("scrapecreators",),
                        allow_fallback=True,
                    ),
                    provider_options=SearchProviderOptions(
                        scrapecreators=ScrapeCreatorsSearchOptions(
                            platform="linkedin", resource="jobs"
                        )
                    ),
                ),
                attribution=attr_s,
                context=ctx_s,
            )
            assert jobs_ok.provider == "scrapecreators"
            assert sc_calls[-1].headers["x-api-key"] == _KEY_B1
            assert sc_calls[-1].url.path == "/v1/linkedin/search/jobs"

            # When BOTH SC teams are exhausted, explicit comments/jobs NEVER fall back to Serper
            fail_sc_keys.add(_KEY_B1)
            serper_before = len(serper_calls)
            with pytest.raises(ProviderOperationError) as locked_err:
                await svc.fetch(
                    FetchRequest(
                        project_id=pid,
                        url=AnyHttpUrl("https://www.instagram.com/p/LOCKED/"),
                        routing=RoutingPreference(
                            mode=RoutingMode.PREFER,
                            providers=("scrapecreators",),
                            allow_fallback=True,
                        ),
                        provider_options=FetchProviderOptions(
                            scrapecreators=ScrapeCreatorsFetchOptions(resource="comments")
                        ),
                    ),
                    attribution=attr_f,
                    context=ctx_f,
                )
            assert locked_err.value.error.provider == "scrapecreators"
            assert len(serper_calls) == serper_before
        finally:
            await svc.aclose()


async def test_retry_after_deadlines_send_certainty_team_fallback_and_pinned_key(
    world: dict[str, Any],
) -> None:
    repo: SQLiteRepository = world["repo"]
    secret_store: EncryptedDbSecretStore = world["secret_store"]
    limits: ProviderLimitsService = world["limits"]
    admin: UserPrincipal = world["admin"]
    pid: UUID = world["project_id"]

    vault = VaultKeyService(repo, secret_store)
    pools = PoolService(repo)
    k_a1 = await vault.create(
        admin, VaultKeyCreate(provider_type="scrapecreators", label="A1", secret=SecretStr(_KEY_A1))
    )
    k_a2 = await vault.create(
        admin, VaultKeyCreate(provider_type="scrapecreators", label="A2", secret=SecretStr(_KEY_A2))
    )
    k_b1 = await vault.create(
        admin, VaultKeyCreate(provider_type="scrapecreators", label="B1", secret=SecretStr(_KEY_B1))
    )
    k_sp = await vault.create(
        admin, VaultKeyCreate(provider_type="serper", label="SP", secret=SecretStr(_KEY_SERPER))
    )
    team_a = await pools.create_pool(
        admin,
        PoolCreate(
            provider_type="scrapecreators",
            upstream_scope=UpstreamScope.ACCOUNT,
            pool_key="d08-r-alpha",
            label="Team Alpha",
            constraints=[],
        ),
    )
    team_b = await pools.create_pool(
        admin,
        PoolCreate(
            provider_type="scrapecreators",
            upstream_scope=UpstreamScope.ACCOUNT,
            pool_key="d08-r-beta",
            label="Team Beta",
            constraints=[],
        ),
    )
    await pools.link_scrapecreators_team_credential(admin, team_a.id, k_a1.id)
    await pools.link_scrapecreators_team_credential(admin, team_a.id, k_a2.id)
    await pools.link_scrapecreators_team_credential(admin, team_b.id, k_b1.id)
    bind_a1 = await _bind(
        repo, project_id=pid, credential_id=k_a1.id, actor_id=admin.id, label="a1", priority=1
    )
    await _bind(
        repo, project_id=pid, credential_id=k_a2.id, actor_id=admin.id, label="a2", priority=2
    )
    await _bind(
        repo, project_id=pid, credential_id=k_b1.id, actor_id=admin.id, label="b1", priority=3
    )
    await _bind(
        repo, project_id=pid, credential_id=k_sp.id, actor_id=admin.id, label="sp", priority=4
    )
    await _seed_sc_balance(repo, upstream_pool_id=team_a.id, remaining=50, credential_id=k_a1.id)
    await _seed_sc_balance(repo, upstream_pool_id=team_b.id, remaining=50, credential_id=k_b1.id)

    mono = [1000.0]
    authority = ExecutionAuthority(
        repo,
        limits=limits,
        monotonic=lambda: mono[0],
        clock=lambda: NOW,
        provider_max_concurrency={"scrapecreators": 4},
    )
    scripted: list[httpx.Response | Exception] = []
    sent: list[tuple[str, str, float, dict[str, Any]]] = []
    first_503_sent = asyncio.Event()

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(
            (
                request.url.host,
                request.headers.get("x-api-key", ""),
                mono[0],
                dict(request.extensions.get("timeout", {})),
            )
        )
        if request.url.host != "api.scrapecreators.com":
            return _serper_ok_response(request)
        if scripted:
            nxt = scripted.pop(0)
            if isinstance(nxt, Exception):
                raise nxt
            if nxt.status_code == 503 and nxt.headers.get("Retry-After") == "3":
                first_503_sent.set()
            return nxt
        return _sc_ok_response(request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        svc = ExecutionService(
            repository=repo,
            secret_store=secret_store,
            client=http,
            limits=limits,
            authority=authority,
            retry_backoff=lambda: 0.01,
        )
        try:
            attr_s, ctx_s = await _boundary(repo, admin, pid, PermissionAction.SEARCH_EXECUTE)
            attr_f, ctx_f = await _boundary(repo, admin, pid, PermissionAction.FETCH_EXECUTE)

            # 1. Retry-After beyond caller deadline -> ZERO retry (1 send only)
            scripted.append(
                httpx.Response(503, headers={"Retry-After": "20"}, json={"error": "unavailable"})
            )
            sent.clear()
            with pytest.raises(ProviderOperationError) as err_503:
                await svc.search(
                    SearchRequest(
                        project_id=pid,
                        query="deadline-before-retry",
                        routing=RoutingPreference(
                            mode=RoutingMode.REQUIRE,
                            providers=("scrapecreators",),
                            allow_fallback=True,
                        ),
                    ),
                    attribution=attr_s,
                    context=ctx_s,
                    deadline=mono[0] + 10.0,
                )
            assert err_503.value.error.status_code == 503
            # Also proves 503 skips other SC keys/teams (zero blind replay to A2 or B1!)
            assert len(sent) == 1

            # 2. Retry-After within deadline honors exact delay on authority clock, 1 retry -> 200
            first_503_sent.clear()
            scripted.append(
                httpx.Response(503, headers={"Retry-After": "3"}, json={"error": "unavailable"})
            )
            sent.clear()

            async def _advance_clock() -> None:
                await first_503_sent.wait()
                # Wait until the retry attempt is queued on the authority before advancing clock
                while not any(
                    st.pending for q in authority._queues.values() for st in q._projects.values()
                ):
                    await asyncio.sleep(0.005)
                mono[0] += 3.0
                for q in authority._queues.values():
                    q._event.set()

            adv = asyncio.create_task(_advance_clock())
            ok = await svc.search(
                SearchRequest(
                    project_id=pid,
                    query="retry-after-within-deadline",
                    routing=RoutingPreference(
                        mode=RoutingMode.REQUIRE, providers=("scrapecreators",)
                    ),
                ),
                attribution=attr_s,
                context=ctx_s,
                deadline=mono[0] + 20.0,
            )
            await adv
            assert ok.provider == "scrapecreators"
            assert len(sent) == 2
            assert sent[1][2] - sent[0][2] == 3.0
            assert sent[0][3].get("read") == 35.0

            # 3. Approved transcript gets 90s HTTP timeout (vs 35s standard)
            sent.clear()
            tr_resp = await svc.fetch(
                FetchRequest(
                    project_id=pid,
                    url=AnyHttpUrl("https://www.youtube.com/watch?v=dQw4w9WgXcQ"),
                    routing=RoutingPreference(
                        mode=RoutingMode.REQUIRE, providers=("scrapecreators",)
                    ),
                    provider_options=FetchProviderOptions(
                        scrapecreators=ScrapeCreatorsFetchOptions(resource="transcript")
                    ),
                ),
                attribution=attr_f,
                context=ctx_f,
            )
            assert tr_resp.provider == "scrapecreators"
            assert sent[-1][3].get("read") == 90.0

            # 3b. Retry-After > standard 45s outer budget (with no caller deadline) -> 1 send only
            scripted.append(
                httpx.Response(503, headers={"Retry-After": "60"}, json={"error": "busy"})
            )
            sent.clear()
            with pytest.raises(ProviderOperationError) as outer_503:
                await svc.search(
                    SearchRequest(
                        project_id=pid,
                        query="retry-after-exceeds-outer-45s",
                        routing=RoutingPreference(
                            mode=RoutingMode.REQUIRE, providers=("scrapecreators",)
                        ),
                    ),
                    attribution=attr_s,
                    context=ctx_s,
                )
            assert outer_503.value.error.status_code == 503
            assert len(sent) == 1

            # 4. Ambiguous/post-send failure (ReadTimeout): 0 extra sends, 0 fallback, pending row
            scripted.append(httpx.ReadTimeout("upstream socket stalled after send"))
            sent.clear()
            with pytest.raises(ProviderOperationError) as post_err:
                await svc.search(
                    SearchRequest(
                        project_id=pid,
                        query="post-send-ambiguous",
                        routing=RoutingPreference(
                            mode=RoutingMode.PREFER,
                            providers=("scrapecreators",),
                            allow_fallback=True,
                        ),
                    ),
                    attribution=attr_s,
                    context=ctx_s,
                )
            assert post_err.value.error.code == "timeout_error"
            assert len(sent) == 1  # ZERO retries, ZERO fallback to A2/B1/Serper
            pending = await SettlementService(repo).list_pending(provider="scrapecreators")
            assert any(rec.state is SettlementState.PENDING for rec in pending)

            # 5. Pinned binding_id -> key 402 NEVER falls back to sibling A2 or Team B
            scripted.append(
                httpx.Response(
                    402,
                    json={
                        "success": False,
                        "credits_charged": 0,
                        "credits_remaining": 40,
                        "error": "api_key_credit_limit_exceeded",
                    },
                )
            )
            sent.clear()
            with pytest.raises(ProviderOperationError) as pin_err:
                await svc.search(
                    SearchRequest(
                        project_id=pid,
                        query="pinned-key-only",
                        routing=RoutingPreference(
                            mode=RoutingMode.AUTO,
                            allow_fallback=True,
                            binding_id=bind_a1,
                        ),
                    ),
                    attribution=attr_s,
                    context=ctx_s,
                )
            assert pin_err.value.error.code == "api_key_credit_limit_exceeded"
            assert len(sent) == 1 and sent[0][1] == _KEY_A1

            # 6. Team 402 on A2 (Alpha) skips Alpha siblings and falls back to independent Team Beta
            scripted.append(
                httpx.Response(
                    402,
                    json={
                        "success": False,
                        "credits_charged": 0,
                        "credits_remaining": 0,
                        "error": "insufficient_credits",
                    },
                )
            )
            sent.clear()
            team_fb = await svc.search(
                SearchRequest(
                    project_id=pid,
                    query="team-alpha-to-beta",
                    routing=RoutingPreference(
                        mode=RoutingMode.REQUIRE,
                        providers=("scrapecreators",),
                        allow_fallback=True,
                    ),
                ),
                attribution=attr_s,
                context=ctx_s,
            )
            assert team_fb.provider == "scrapecreators"
            assert [s[1] for s in sent] == [_KEY_A2, _KEY_B1]

            # 7. allow_fallback=False blocks fallback even on per-key 402
            scripted.append(
                httpx.Response(
                    402,
                    json={
                        "success": False,
                        "credits_charged": 0,
                        "credits_remaining": 40,
                        "error": "api_key_credit_limit_exceeded",
                    },
                )
            )
            sent.clear()
            with pytest.raises(ProviderOperationError) as no_fb:
                await svc.search(
                    SearchRequest(
                        project_id=pid,
                        query="no-fallback-key-402",
                        routing=RoutingPreference(
                            mode=RoutingMode.REQUIRE,
                            providers=("scrapecreators",),
                            allow_fallback=False,
                        ),
                    ),
                    attribution=attr_s,
                    context=ctx_s,
                )
            assert no_fb.value.error.code == "api_key_credit_limit_exceeded"
            assert len(sent) == 1

            # 8. Unrelated provider (Serper) retains its own timeout (not SC 35s)
            sent.clear()
            sp_ok = await svc.search(
                SearchRequest(
                    project_id=pid,
                    query="serper-keeps-defaults",
                    routing=RoutingPreference(mode=RoutingMode.REQUIRE, providers=("serper",)),
                ),
                attribution=attr_s,
                context=ctx_s,
            )
            assert sp_ok.provider == "serper"
            assert sent[-1][3].get("read") != 35.0

            # 10. Revoked authorization blocks deterministic require pin before vendor I/O
            async with repo.session() as session:
                creds = CredentialRepository(session)
                await creds.delete_grant(credential_id=k_a1.id, project_id=pid)
                await creds.delete_grant(credential_id=k_a2.id, project_id=pid)
                await creds.delete_grant(credential_id=k_b1.id, project_id=pid)
                await session.commit()
            sent.clear()
            with pytest.raises(ExecutionBindingMissing):
                await svc.search(
                    SearchRequest(
                        project_id=pid,
                        query="revoked-require",
                        routing=RoutingPreference(
                            mode=RoutingMode.REQUIRE, providers=("scrapecreators",)
                        ),
                    ),
                    attribution=attr_s,
                    context=ctx_s,
                )
            assert len(sent) == 0
        finally:
            await svc.aclose()


async def test_concurrent_api_forwarded_and_local_mcp_probes_sync_and_parity(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo: SQLiteRepository = world["repo"]
    secret_store: EncryptedDbSecretStore = world["secret_store"]
    admin: UserPrincipal = world["admin"]
    pid: UUID = world["project_id"]

    # Enforce strict cap = 2 across ALL surfaces (REST API, forwarded MCP, probe, sync)
    monkeypatch.setenv("POLYWEB_SCRAPECREATORS_MAX_CONCURRENCY", "2")
    get_settings.cache_clear()

    vault = VaultKeyService(repo, secret_store)
    k_a1 = await vault.create(
        admin, VaultKeyCreate(provider_type="scrapecreators", label="A1", secret=SecretStr(_KEY_A1))
    )
    async with repo.session() as session:
        await KeyPoolRepository(session).create(
            credential_id=k_a1.id,
            project_id=pid,
            provider_type="scrapecreators",
            created_by=admin.id,
            values=KeyPoolValues(
                label="sc-live-pool",
                operations=frozenset({"search", "fetch"}),
                rate_limit=100,
                rate_window_seconds=3600,
            ),
        )
        await materialize_pools(session, project_id=pid)
        await session.commit()
    api_key = await issue_project_key(
        repo,
        owner=admin,
        project_id=pid,
        label="d08-key",
        scopes=("search.execute", "fetch.execute"),
    )
    bearer = api_key.key

    in_flight = 0
    max_in_flight = 0
    seen_paths: list[str] = []
    gate = asyncio.Event()
    two_entered = asyncio.Event()
    scripted_upstream: list[httpx.Response | Exception] = []

    async def upstream_handler(request: httpx.Request) -> httpx.Response:
        nonlocal in_flight, max_in_flight
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        seen_paths.append(request.url.path)
        if in_flight >= 2:
            two_entered.set()
        try:
            await gate.wait()
            if scripted_upstream and request.url.path != "/v1/account/credit-balance":
                nxt = scripted_upstream.pop(0)
                if isinstance(nxt, Exception):
                    raise nxt
                return nxt
            return _sc_ok_response(request, balance=88)
        finally:
            in_flight -= 1

    upstream_transport = httpx.MockTransport(upstream_handler)
    monkeypatch.setattr(
        "polyweb.routers.api.create_async_client",
        lambda: httpx.AsyncClient(transport=upstream_transport),
    )
    monkeypatch.setattr(
        "polyweb.mcp.server.create_async_client",
        lambda: httpx.AsyncClient(transport=upstream_transport),
    )

    app = create_app(None, repository=repo, secret_store=secret_store)
    async with app.router.lifespan_context(app):
        assert app.state.execution._authority.provider_cap("scrapecreators") == 2
        api_transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=api_transport, base_url="http://api.test") as api:
            fwd = ExecutionForwarder("http://api.test", client=api)
            headers = api_key.headers()

            # Fire concurrent REST /search + Forwarded MCP + probe + sync + cancelled waiter
            req_body = {
                "query": "concurrent-d08",
                "routing": {"mode": "require", "providers": ["scrapecreators"]},
            }
            t_rest = asyncio.create_task(api.post("/search", json=req_body, headers=headers))
            t_fwd = asyncio.create_task(
                fwd.search(
                    SearchRequest(
                        query="concurrent-fwd",
                        routing=RoutingPreference(
                            mode=RoutingMode.REQUIRE, providers=("scrapecreators",)
                        ),
                    ),
                    credential=bearer,
                    project_id=pid,
                    deadline_ms=int(time.time() * 1000) + 15_000,
                )
            )
            t_probe = asyncio.create_task(
                probe_provider_connection(
                    ProviderName.SCRAPECREATORS, routes=[], execution=app.state.execution
                )
            )
            t_sync = asyncio.create_task(
                app.state.execution.sync_system_limits("scrapecreators", NOW)
            )

            await asyncio.wait_for(two_entered.wait(), timeout=5.0)
            # Queue one more waiter and cancel it mid-wait -> slot accounting must stay exact
            t_cancelled = asyncio.create_task(
                fwd.search(
                    SearchRequest(
                        query="cancelled-waiter",
                        routing=RoutingPreference(
                            mode=RoutingMode.REQUIRE, providers=("scrapecreators",)
                        ),
                    ),
                    credential=bearer,
                    project_id=pid,
                    deadline_ms=int(time.time() * 1000) + 15_000,
                )
            )
            await asyncio.sleep(0.05)
            t_cancelled.cancel()
            with pytest.raises(asyncio.CancelledError):
                await t_cancelled

            # Strict invariant: NEVER > 2 concurrent upstream ScrapeCreators calls!
            assert max_in_flight == 2
            assert app.state.execution._authority.provider_inflight("scrapecreators") == 2

            gate.set()
            r_rest, r_fwd, r_probe, r_sync = await asyncio.gather(t_rest, t_fwd, t_probe, t_sync)
            assert r_rest.status_code == 200 and r_rest.json()["provider"] == "scrapecreators"
            assert r_fwd.provider == "scrapecreators"
            assert r_probe.ok is True
            assert r_sync.status == "synced"
            assert max_in_flight <= 2
            assert app.state.execution._authority.provider_inflight("scrapecreators") == 0
            assert "/v1/google/search" in seen_paths and "/v1/account/credit-balance" in seen_paths

            # 1:1 REST == Forwarded MCP == Local MCP error parity (422 + 402 + post-send timeout)
            bad_req = {
                "url": "https://example.com/unsupported",
                "routing": {"mode": "require", "providers": ["scrapecreators"]},
            }
            rest_422 = await api.post("/fetch", json=bad_req, headers=headers)
            assert rest_422.status_code == 422

            # Caller deadline header on REST is never extended (uncached query -> 429)
            expired_dl = str(int(time.time() * 1000) - 1000)
            exp_resp = await api.post(
                "/search",
                json={
                    "query": "expired-deadline-rest",
                    "routing": {"mode": "require", "providers": ["scrapecreators"]},
                },
                headers={**headers, DEADLINE_HEADER: expired_dl},
            )
            assert exp_resp.status_code == 429

            orig_forwarder = ExecutionForwarder

            class _AsgiForwarder(orig_forwarder):
                def __init__(
                    self,
                    base_url: str,
                    *,
                    client: httpx.AsyncClient | None = None,
                    timeout_seconds: float = 30.0,
                ) -> None:
                    super().__init__(
                        base_url,
                        client=httpx.AsyncClient(transport=api_transport, base_url=base_url),
                        timeout_seconds=timeout_seconds,
                    )

            monkeypatch.setattr("polyweb.mcp.server.ExecutionForwarder", _AsgiForwarder)
            monkeypatch.setenv("POLYWEB_EXECUTION_AUTHORITY_URL", "http://api.test")
            monkeypatch.setenv("POLYWEB_EXECUTION_MCP_STANDALONE", "false")
            get_settings.cache_clear()

            srv_fwd = create_server(None, repository=repo, stdio_token=bearer)
            async with srv_fwd._mcp_server.lifespan(srv_fwd._mcp_server):
                with pytest.raises(ToolError) as fwd_exc:
                    await srv_fwd.call_tool("fetch", {"request": bad_req})
                fwd_err = json.loads(
                    str(fwd_exc.value).split("Error executing tool fetch: ", 1)[-1]
                )
                assert fwd_err["code"] == "request_rejected"
                assert fwd_err["retryable"] is False
                assert fwd_err["billed"] is False

                # Post-send timeout parity
                req_to_fwd = {
                    "query": "parity-to-fwd",
                    "routing": {"mode": "require", "providers": ["scrapecreators"]},
                }
                scripted_upstream.append(httpx.ReadTimeout("post-send stall"))
                with pytest.raises(ToolError) as fwd_to:
                    await srv_fwd.call_tool("search", {"request": req_to_fwd})
                fwd_to_err = json.loads(
                    str(fwd_to.value).split("Error executing tool search: ", 1)[-1]
                )

                # 402 quota exhaustion parity (fresh query avoids cache hit)
                req_402_fwd = {
                    "query": "parity-402-fwd",
                    "routing": {"mode": "require", "providers": ["scrapecreators"]},
                }
                scripted_upstream.append(
                    httpx.Response(
                        402,
                        json={
                            "success": False,
                            "credits_charged": 0,
                            "credits_remaining": 0,
                            "error": "insufficient_credits",
                        },
                    )
                )
                with pytest.raises(ToolError) as fwd_402:
                    await srv_fwd.call_tool("search", {"request": req_402_fwd})
                fwd_402_err = json.loads(
                    str(fwd_402.value).split("Error executing tool search: ", 1)[-1]
                )
            await shutdown_injected_observability(srv_fwd)

    # Reset observed 402 state from Forwarded MCP's 402 check so standalone Local MCP
    # exercises fresh upstream ReadTimeout, 200 OK, and live 402 parity deterministically.
    async with repo.session() as session:
        from sqlalchemy import text as sa_text

        await session.execute(
            sa_text("DELETE FROM quota_snapshots WHERE provider = 'scrapecreators'")
        )
        await session.execute(
            sa_text("DELETE FROM provider_native_pools WHERE provider = 'scrapecreators'")
        )
        await session.commit()

    # After REST API closes and releases its A3 authority fence, standalone Local MCP
    # takes authority and reproduces identical 1:1 error categories & success shape.
    monkeypatch.delenv("POLYWEB_EXECUTION_AUTHORITY_URL", raising=False)
    monkeypatch.setenv("POLYWEB_EXECUTION_MCP_STANDALONE", "true")
    get_settings.cache_clear()
    srv_local = create_server(None, repository=repo, stdio_token=bearer)
    async with srv_local._mcp_server.lifespan(srv_local._mcp_server):
        with pytest.raises(ToolError) as loc_exc:
            await srv_local.call_tool("fetch", {"request": bad_req})
        loc_err = json.loads(str(loc_exc.value).split("Error executing tool fetch: ", 1)[-1])
        assert loc_err["code"] == fwd_err["code"] == "request_rejected"
        assert loc_err["retryable"] is False
        assert loc_err["billed"] is False

        req_to_loc = {
            "query": "parity-to-loc",
            "routing": {"mode": "require", "providers": ["scrapecreators"]},
        }
        scripted_upstream.append(httpx.ReadTimeout("post-send stall"))
        with pytest.raises(ToolError) as loc_to:
            await srv_local.call_tool("search", {"request": req_to_loc})
        loc_to_err = json.loads(str(loc_to.value).split("Error executing tool search: ", 1)[-1])
        assert loc_to_err["code"] == fwd_to_err["code"]

        # Valid Local MCP search succeeds with 1:1 shape (before exhausting 402)
        loc_ok = await srv_local.call_tool(
            "search",
            {
                "request": {
                    "query": "parity-ok-loc",
                    "routing": {"mode": "require", "providers": ["scrapecreators"]},
                }
            },
        )
        assert isinstance(loc_ok, tuple) and loc_ok[1]["provider"] == "scrapecreators"

        req_402_loc = {
            "query": "parity-402-loc",
            "routing": {"mode": "require", "providers": ["scrapecreators"]},
        }
        scripted_upstream.append(
            httpx.Response(
                402,
                json={
                    "success": False,
                    "credits_charged": 0,
                    "credits_remaining": 0,
                    "error": "insufficient_credits",
                },
            )
        )
        with pytest.raises(ToolError) as loc_402:
            await srv_local.call_tool("search", {"request": req_402_loc})
        loc_402_err = json.loads(str(loc_402.value).split("Error executing tool search: ", 1)[-1])
        assert loc_402_err["code"] == fwd_402_err["code"] == "spend_exhausted"
    await shutdown_injected_observability(srv_local)
