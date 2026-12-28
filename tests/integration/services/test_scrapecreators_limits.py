"""ScrapeCreators limits & quota sync integration tests against real SQLite.

Covers Delivery 06 (POLYWEBMCP-162): keyed prepaid UnitKind.CREDIT shared across
Search and Fetch, zero vs unknown, malformed fields, out-of-order concurrent
responses without double debiting, authoritative refresh replenishment, team-
coalesced refreshes, empty charged vs empty free results, actual vs estimated
USD (Freelance/Business/Enterprise), and zero implicit balance calls on retrieval.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
import pytest_asyncio
from pydantic import AnyHttpUrl, SecretStr

from polyweb.adapters.scrapecreators import ScrapeCreatorsAdapter
from polyweb.configuration.config import get_settings
from polyweb.configuration.provider_config import ProviderName, get_provider_configs
from polyweb.configuration.provider_limits import (
    provider_limit_defaults,
    provider_tier_defaults,
    scrapecreators_price_profile,
)
from polyweb.infrastructure.encrypted_store import EncryptedDbSecretStore, load_secret_codec
from polyweb.infrastructure.resilience import ProviderOperationError
from polyweb.models.contracts import (
    CostSource,
    FetchRequest,
    ProviderError,
    QuotaSnapshot,
    QuotaSource,
    SearchRequest,
    SearchResponse,
    UnitKind,
    UsageEvent,
    UsageOperation,
)
from polyweb.models.credentials import CredentialOperation
from polyweb.models.observability import ExecutionAttribution
from polyweb.models.projects import DEFAULT_INSTALLATION_ACCOUNT_ID
from polyweb.models.provider_limits import (
    AuthMode,
    Confidence,
    CRDState,
    LimitCallContext,
    LimitDeniedError,
    LimitOperation,
    LimitRecordUpdate,
    ProviderObservationScope,
    ResetRule,
    UsageSyncRequest,
)
from polyweb.models.provider_options import (
    FetchProviderOptions,
    ScrapeCreatorsFetchOptions,
)
from polyweb.models.schema_enums import UpstreamScope
from polyweb.models.vault import VaultKeyCreate
from polyweb.persistence.fast_capacity import (
    QuotaWriteSpec,
    SettleSuccessRequest,
    settle_success_sync,
)
from polyweb.persistence.pools import UpstreamPoolRepository
from polyweb.persistence.storage import SQLiteRepository
from polyweb.services.execution import ExecutionService
from polyweb.services.limits_sync import LimitSyncService
from polyweb.services.monitoring import tracked_call
from polyweb.services.provider_limits import ProviderLimitsService
from polyweb.services.vault_keys import VaultKeyService
from tests.fixtures.auth import create_temp_user, temp_email, temp_principal
from tests.fixtures.execution import FIXTURE_ACTOR, seed_execution_project

FIXED_AT = datetime(2026, 6, 10, 12, 0, 0, tzinfo=UTC)
SC_POOL = "scrapecreators:keyed:credit"
_PID = "00000000-0000-4000-8000-0000000000aa"
_KEY_A1 = "sc_test_alpha_key_1_00000000000001"
_KEY_A2 = "sc_test_alpha_key_2_00000000000002"
_KEY_B1 = "sc_test_beta_key_1_000000000000003"
_KEY_B2 = "sc_test_beta_key_2_000000000000005"
_KEY_U1 = "sc_test_unpooled_1_000000000000004"


@pytest_asyncio.fixture
async def repository(tmp_path: Path):
    repo = await SQLiteRepository.open(tmp_path / "sc-limits.db")
    try:
        yield repo
    finally:
        await repo.close()


def _sc_service(repo: SQLiteRepository, clock=lambda: FIXED_AT) -> ProviderLimitsService:
    records = [r for r in provider_limit_defaults() if r.provider == "scrapecreators"]
    return ProviderLimitsService(
        repo.limits,
        records=records,
        tier_defaults={"scrapecreators:keyed": provider_tier_defaults()["scrapecreators:keyed"]},
        clock=clock,
    )


async def test_prepaid_catalog_zero_vs_unknown_and_no_monthly_auto_refill(
    repository: SQLiteRepository,
) -> None:
    now = FIXED_AT
    service = _sc_service(repository, clock=lambda: now)
    await service.initialize()

    # Default installation enablement is ON (enable_mask=7)
    default_cfg = get_provider_configs()[ProviderName.SCRAPECREATORS]
    assert default_cfg.enabled is True
    assert default_cfg.enable_mask == 7

    # Before any balance observation: unknown (None), NOT 0 and NOT an assumed free balance
    view = await service.provider_view("scrapecreators")
    assert len(view.auths) == 1
    keyed = view.auths[0]
    assert keyed.auth_mode is AuthMode.KEYED
    assert keyed.aggregate_pool is None
    assert keyed.detail is not None
    assert keyed.detail.native_balance is None
    assert keyed.detail.native_allowance is None
    assert keyed.detail.reset_rule is ResetRule.NEVER
    assert all(v.state is CRDState.UNKNOWN for v in keyed.crd_views)

    # Unknown balance permits admission (never falsely blocked as 0)
    adm = await service.admit(
        LimitCallContext(
            **FIXTURE_ACTOR,
            provider="scrapecreators",
            operation=LimitOperation.SEARCH,
            auth_mode=AuthMode.KEYED,
            attempt_id="unknown-ok",
            requested_at=now,
            request=SearchRequest(project_id=_PID, query="unknown balance"),
        )
    )
    assert adm.reserved_native == Decimal("1")
    await service.release_admission(adm)

    # Authoritative sync returning creditCount=0 records FINITE zero (distinct from unknown)
    async def zero_handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content=b'{"success":true,"creditCount":0,"message":"You have 0 credits remaining."}',
            headers={"Content-Type": "text/plain; charset=utf-8"},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(zero_handler)) as http:
        adapter = ScrapeCreatorsAdapter(http, api_key=SecretStr(_KEY_A1), clock=lambda: now)
        sync = LimitSyncService(repository.limits, service, lambda: [adapter], clock=lambda: now)
        res = await sync.sync_provider("scrapecreators", now)
        assert res.status == "synced"

    zero_view = (await service.provider_view("scrapecreators")).auths[0]
    assert zero_view.aggregate_pool is not None
    assert zero_view.aggregate_pool.remaining == Decimal("0")
    assert zero_view.aggregate_pool.reset_at is None
    assert all(
        v.state is CRDState.FINITE and v.remaining_crd == Decimal("0") for v in zero_view.crd_views
    )

    # Zero balance denies BOTH Search and Fetch locally with HTTP 402
    for op, req in (
        (LimitOperation.SEARCH, SearchRequest(project_id=_PID, query="blocked")),
        (LimitOperation.FETCH, FetchRequest(project_id=_PID, url=AnyHttpUrl("https://x.com/acme"))),
    ):
        with pytest.raises(LimitDeniedError) as exc_info:
            await service.admit(
                LimitCallContext(
                    **FIXTURE_ACTOR,
                    provider="scrapecreators",
                    operation=op,
                    auth_mode=AuthMode.KEYED,
                    attempt_id=f"zero-{op.value}",
                    requested_at=now,
                    request=req,
                )
            )
        assert exc_info.value.status_code == 402

    # Advancing into next month NEVER auto-refills prepaid credits (no recurring allowance)
    now = FIXED_AT + timedelta(days=40)
    later_view = (await service.provider_view("scrapecreators")).auths[0]
    assert later_view.aggregate_pool is not None
    assert later_view.aggregate_pool.remaining == Decimal("0")

    # Unpriced Enterprise (native_usd_per_unit=None): native credits stay authoritative
    s_rec = next(r for r in service.records if r.operation is LimitOperation.SEARCH)
    f_rec = next(r for r in service.records if r.operation is LimitOperation.FETCH)
    await service.update_record(
        LimitRecordUpdate(
            provider="scrapecreators",
            operation=LimitOperation.SEARCH,
            auth_mode=AuthMode.KEYED,
            version=s_rec.version,
            conversion_profile=scrapecreators_price_profile("enterprise"),
        )
    )
    await service.update_record(
        LimitRecordUpdate(
            provider="scrapecreators",
            operation=LimitOperation.FETCH,
            auth_mode=AuthMode.KEYED,
            version=f_rec.version,
            conversion_profile=scrapecreators_price_profile("enterprise"),
        )
    )
    # At 0 credits, unpriced Enterprise still denies with funds_exhausted (not budget_price_unknown)
    with pytest.raises(LimitDeniedError) as ent_zero_exc:
        await service.admit(
            LimitCallContext(
                **FIXTURE_ACTOR,
                provider="scrapecreators",
                operation=LimitOperation.SEARCH,
                auth_mode=AuthMode.KEYED,
                attempt_id="ent-zero",
                requested_at=now,
                request=SearchRequest(project_id=_PID, query="ent-zero"),
            )
        )
    assert ent_zero_exc.value.error.code == "budget_exhausted"
    # At 100 credits, unpriced Enterprise admits known native cost (1 credit) on both paths
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _: httpx.Response(
                200,
                content=b'{"success":true,"creditCount":100}',
                headers={"Content-Type": "text/plain; charset=utf-8"},
            )
        )
    ) as ent_http:
        ent_snap = await ScrapeCreatorsAdapter(ent_http, api_key=SecretStr(_KEY_A1)).usage_snapshot(
            UsageSyncRequest(provider="scrapecreators", auth_mode=AuthMode.KEYED, observed_at=now)
        )
    await repository.limits.apply_snapshot(ent_snap)
    ent_ctx = LimitCallContext(
        **FIXTURE_ACTOR,
        provider="scrapecreators",
        operation=LimitOperation.SEARCH,
        auth_mode=AuthMode.KEYED,
        attempt_id="ent-ok",
        requested_at=now,
        request=SearchRequest(project_id=_PID, query="ent-ok"),
    )
    ent_adm = await service.admit(ent_ctx)
    assert ent_adm.reserved_native == Decimal("1")
    await repository.limits.release(ent_adm.attempt_id, "cleanup")
    # Unpriced Enterprise still fails closed when route native cost itself is unknown
    bad_fetch = FetchRequest.model_construct(
        url=AnyHttpUrl("https://www.instagram.com/p/ABC/"),
        provider_options=FetchProviderOptions.model_construct(
            scrapecreators=ScrapeCreatorsFetchOptions.model_construct(
                resource="transcript", allow_long_transcription=True
            )
        ),
    )
    with pytest.raises(LimitDeniedError) as ent_unpriced_exc:
        await service.admit(
            LimitCallContext.model_construct(
                **FIXTURE_ACTOR,
                provider="scrapecreators",
                operation=LimitOperation.FETCH,
                auth_mode=AuthMode.KEYED,
                attempt_id="ent-unpriced-route",
                requested_at=now,
                request=bad_fetch,
            )
        )
    assert ent_unpriced_exc.value.error.code == "budget_price_unknown"


async def test_shared_search_fetch_out_of_order_no_double_debit_and_replenishment(
    repository: SQLiteRepository,
) -> None:
    clock_now = FIXED_AT
    service = _sc_service(repository, clock=lambda: clock_now)
    await service.initialize()
    project = await seed_execution_project(repository)
    attr = ExecutionAttribution(
        project_id=project.project_id,
        actor_type=FIXTURE_ACTOR["actor_type"],
        actor_id=FIXTURE_ACTOR["actor_id"],
    )

    balance_calls = 0
    credit_balance = 100
    gate_req1_started = asyncio.Event()
    gate_req2_finished = asyncio.Event()
    gate_pre_sync_started = asyncio.Event()
    gate_replenish_finished = asyncio.Event()
    gate_fail_started = asyncio.Event()
    gate_fail_release = asyncio.Event()

    async def wire(request: httpx.Request) -> httpx.Response:
        nonlocal balance_calls
        if request.url.path == "/v1/account/credit-balance":
            balance_calls += 1
            return httpx.Response(
                200,
                content=f'{{"success":true,"creditCount":{credit_balance}}}'.encode(),
                headers={"Content-Type": "text/plain; charset=utf-8"},
            )
        if request.url.path == "/v1/google/search":
            q = request.url.params.get("query", "")
            if q == "ooo-first":
                gate_req1_started.set()
                await gate_req2_finished.wait()
                return httpx.Response(
                    200,
                    json={
                        "success": True,
                        "credits_charged": 1,
                        "credits_remaining": 99,
                        "results": [{"title": "S1", "url": "https://example.com/s1"}],
                    },
                )
            if q == "stale-upward":
                return httpx.Response(
                    200,
                    json={
                        "success": True,
                        "credits_charged": 1,
                        "credits_remaining": 500,
                        "results": [{"title": "Jump", "url": "https://example.com/jump"}],
                    },
                )
            if q == "pre-replenish":
                gate_pre_sync_started.set()
                await gate_replenish_finished.wait()
                return httpx.Response(
                    200,
                    json={
                        "success": True,
                        "credits_charged": 1,
                        "credits_remaining": 0,
                        "results": [{"title": "Old", "url": "https://example.com/old"}],
                    },
                )
            if q == "missing-remaining":
                return httpx.Response(
                    200,
                    json={
                        "success": True,
                        "credits_charged": 1,
                        "credits_remaining": True,  # invalid boolean -> ignored
                        "results": [{"title": "NoRem", "url": "https://example.com/nr"}],
                    },
                )
            if q == "ooo-after-fail":
                return httpx.Response(
                    200,
                    json={
                        "success": True,
                        "credits_charged": 1,
                        "credits_remaining": 494,
                        "results": [{"title": "Fast", "url": "https://example.com/fast"}],
                    },
                )
            if q == "empty-charged":
                return httpx.Response(
                    200,
                    json={
                        "success": True,
                        "credits_charged": 1,
                        "credits_remaining": 497,
                        "results": [],
                    },
                )
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "credits_charged": 1,
                    "credits_remaining": 499,
                    "results": [{"title": "Ok", "url": "https://example.com/ok"}],
                },
            )
        if request.url.path == "/v1/twitter/profile":
            if request.url.params.get("handle") == "ooo_nonexistent":
                gate_fail_started.set()
                await gate_fail_release.wait()
                return httpx.Response(
                    200,
                    json={
                        "success": True,
                        "credits_charged": 1,
                        "credits_remaining": 495,
                        "handle": "ooo_nonexistent",
                        "userId": None,
                        "message": "Account doesn't exist",
                    },
                )
            if request.url.params.get("handle") == "nonexistent_user":
                return httpx.Response(
                    200,
                    json={
                        "success": True,
                        "credits_charged": 1,
                        "credits_remaining": 496,
                        "handle": "nonexistent_user",
                        "userId": None,
                        "message": "Account doesn't exist",
                    },
                )
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "credits_charged": 1,
                    "credits_remaining": 98,
                    "legacy": {"name": "Acme", "screen_name": "acme", "description": "Bio"},
                },
            )
        if request.url.path == "/v2/instagram/post/comments":
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "credits_charged": 0,
                    "credits_remaining": 496,
                    "comment_count": 0,
                    "comments": [],
                },
            )
        return httpx.Response(404, json={"success": False, "error": "not_found"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(wire)) as http:
        adapter = ScrapeCreatorsAdapter(http, api_key=SecretStr(_KEY_A1), clock=lambda: clock_now)
        sync = LimitSyncService(
            repository.limits, service, lambda: [adapter], clock=lambda: clock_now
        )

        # 1. Explicit authoritative sync sets balance=100 (1 balance request)
        assert (await sync.sync_provider("scrapecreators", clock_now)).status == "synced"
        assert balance_calls == 1
        assert (await repository.limits.get_pool(SC_POOL)).remaining == Decimal("100")  # type: ignore[union-attr]

        # 2. Out-of-order concurrent Search (99) + Fetch (98) sharing one pool:
        #    Fetch finishes FIRST -> 98; Search finishes SECOND -> stale 99 discarded (not 97).
        s_req = SearchRequest(project_id=project.project_id, query="ooo-first")
        f_req = FetchRequest(project_id=project.project_id, url=AnyHttpUrl("https://x.com/acme"))
        s_ctx = LimitCallContext(
            **FIXTURE_ACTOR,
            provider="scrapecreators",
            operation=LimitOperation.SEARCH,
            auth_mode=AuthMode.KEYED,
            attempt_id="ooo-s1",
            requested_at=clock_now,
            request=s_req,
        )
        f_ctx = LimitCallContext(
            **FIXTURE_ACTOR,
            provider="scrapecreators",
            operation=LimitOperation.FETCH,
            auth_mode=AuthMode.KEYED,
            attempt_id="ooo-f2",
            requested_at=clock_now,
            request=f_req,
        )
        s_task = asyncio.create_task(
            tracked_call(
                repository,
                adapter,
                lambda a: a.search(s_req),
                operation=UsageOperation.SEARCH,
                attribution=attr,
                request=s_req,
                limits=service,
                context=s_ctx,
            )
        )
        await gate_req1_started.wait()
        await tracked_call(
            repository,
            adapter,
            lambda a: a.fetch(f_req),
            operation=UsageOperation.FETCH,
            attribution=attr,
            request=f_req,
            limits=service,
            context=f_ctx,
        )
        assert (await repository.limits.get_pool(SC_POOL)).remaining == Decimal("98")  # type: ignore[union-attr]
        gate_req2_finished.set()
        await s_task
        assert (await repository.limits.get_pool(SC_POOL)).remaining == Decimal("98")  # type: ignore[union-attr]
        # Zero implicit balance requests happened on Search or Fetch
        assert balance_calls == 1

        # 3. Inline upward jump (500 > 98) in same sync generation is discarded (no silent top-up)
        jump_req = SearchRequest(project_id=project.project_id, query="stale-upward")
        await tracked_call(
            repository,
            adapter,
            lambda a: a.search(jump_req),
            operation=UsageOperation.SEARCH,
            attribution=attr,
            request=jump_req,
            limits=service,
            context=LimitCallContext(
                **FIXTURE_ACTOR,
                provider="scrapecreators",
                operation=LimitOperation.SEARCH,
                auth_mode=AuthMode.KEYED,
                attempt_id="jump-1",
                requested_at=clock_now,
                request=jump_req,
            ),
        )
        assert (await repository.limits.get_pool(SC_POOL)).remaining == Decimal("98")  # type: ignore[union-attr]

        # 4. Pre-replenishment in-flight request returning 0 arrives AFTER refresh (500):
        #    Authoritative refresh bumps sync_generation; stale 0 is discarded.
        pre_req = SearchRequest(project_id=project.project_id, query="pre-replenish")
        pre_task = asyncio.create_task(
            tracked_call(
                repository,
                adapter,
                lambda a: a.search(pre_req),
                operation=UsageOperation.SEARCH,
                attribution=attr,
                request=pre_req,
                limits=service,
                context=LimitCallContext(
                    **FIXTURE_ACTOR,
                    provider="scrapecreators",
                    operation=LimitOperation.SEARCH,
                    auth_mode=AuthMode.KEYED,
                    attempt_id="pre-sync-1",
                    requested_at=clock_now,
                    request=pre_req,
                ),
            )
        )
        await gate_pre_sync_started.wait()
        credit_balance = 500
        clock_now = FIXED_AT + timedelta(minutes=2)
        assert (await sync.sync_provider("scrapecreators", clock_now)).status == "synced"
        assert balance_calls == 2
        pool_sync = await repository.limits.get_pool(SC_POOL)
        assert pool_sync is not None and pool_sync.remaining == Decimal("500")
        assert pool_sync.tiers and pool_sync.tiers[0].native_remaining == Decimal("500")
        gate_replenish_finished.set()
        await pre_task
        assert (await repository.limits.get_pool(SC_POOL)).remaining == Decimal("500")  # type: ignore[union-attr]

        # 5. Post-sync request updates (500 -> 499), and malformed boolean credits_remaining
        #    falls back cleanly to exact local debit (499 -> 498)
        for attempt_id, q, expected in (
            ("post-sync-1", "normal", Decimal("499")),
            ("bad-rem-1", "missing-remaining", Decimal("498")),
            ("empty-charged-1", "empty-charged", Decimal("497")),
        ):
            req = SearchRequest(project_id=project.project_id, query=q)
            resp = await tracked_call(
                repository,
                adapter,
                lambda a, r=req: a.search(r),
                operation=UsageOperation.SEARCH,
                attribution=attr,
                request=req,
                limits=service,
                context=LimitCallContext(
                    **FIXTURE_ACTOR,
                    provider="scrapecreators",
                    operation=LimitOperation.SEARCH,
                    auth_mode=AuthMode.KEYED,
                    attempt_id=attempt_id,
                    requested_at=clock_now,
                    request=req,
                ),
            )
            pool_now = await repository.limits.get_pool(SC_POOL)
            assert pool_now is not None and pool_now.remaining == expected
            assert pool_now.tiers and pool_now.tiers[0].native_remaining == expected
            if q == "ooo-after-fail":
                return httpx.Response(
                    200,
                    json={
                        "success": True,
                        "credits_charged": 1,
                        "credits_remaining": 494,
                        "results": [{"title": "Fast", "url": "https://example.com/fast"}],
                    },
                )
            if q == "empty-charged":
                assert resp.results == []
                assert resp.usage is not None
                assert resp.usage.units == Decimal("1")
                assert resp.usage.cost_usd == Decimal("0.00188")
                assert resp.usage.cost_source is CostSource.ESTIMATED

        # 6. Empty charged 200 not_found (nonexistent X profile, credits_charged=1): debits 1 -> 496
        ne_req = FetchRequest(
            project_id=project.project_id, url=AnyHttpUrl("https://x.com/nonexistent_user")
        )
        with pytest.raises(ProviderOperationError) as ne_exc:
            await tracked_call(
                repository,
                adapter,
                lambda a: a.fetch(ne_req),
                operation=UsageOperation.FETCH,
                attribution=attr,
                request=ne_req,
                limits=service,
                context=LimitCallContext(
                    **FIXTURE_ACTOR,
                    provider="scrapecreators",
                    operation=LimitOperation.FETCH,
                    auth_mode=AuthMode.KEYED,
                    attempt_id="empty-x-charged",
                    requested_at=clock_now,
                    request=ne_req,
                ),
            )
        assert ne_exc.value.error.code == "not_found"
        assert "credits_remaining" not in ne_exc.value.error.details
        assert (await repository.limits.get_pool(SC_POOL)).remaining == Decimal("496")  # type: ignore[union-attr]

        # 6b. B1 regression: late out-of-order charged X 200-null failure (495) arriving after
        #     fast Search (494) MUST NOT double-debit to 493 and never leaks balance in error.
        ooo_fail_req = FetchRequest(
            project_id=project.project_id, url=AnyHttpUrl("https://x.com/ooo_nonexistent")
        )
        ooo_fast_req = SearchRequest(project_id=project.project_id, query="ooo-after-fail")
        fail_task = asyncio.create_task(
            tracked_call(
                repository,
                adapter,
                lambda a: a.fetch(ooo_fail_req),
                operation=UsageOperation.FETCH,
                attribution=attr,
                request=ooo_fail_req,
                limits=service,
                context=LimitCallContext(
                    **FIXTURE_ACTOR,
                    provider="scrapecreators",
                    operation=LimitOperation.FETCH,
                    auth_mode=AuthMode.KEYED,
                    attempt_id="ooo-charged-fail",
                    requested_at=clock_now,
                    request=ooo_fail_req,
                ),
            )
        )
        await gate_fail_started.wait()
        await tracked_call(
            repository,
            adapter,
            lambda a: a.search(ooo_fast_req),
            operation=UsageOperation.SEARCH,
            attribution=attr,
            request=ooo_fast_req,
            limits=service,
            context=LimitCallContext(
                **FIXTURE_ACTOR,
                provider="scrapecreators",
                operation=LimitOperation.SEARCH,
                auth_mode=AuthMode.KEYED,
                attempt_id="ooo-fast-search",
                requested_at=clock_now,
                request=ooo_fast_req,
            ),
        )
        assert (await repository.limits.get_pool(SC_POOL)).remaining == Decimal("494")  # type: ignore[union-attr]
        gate_fail_release.set()
        with pytest.raises(ProviderOperationError) as ooo_fail_exc:
            await fail_task
        assert ooo_fail_exc.value.error.code == "not_found"
        assert "credits_remaining" not in ooo_fail_exc.value.error.details
        assert (await repository.limits.get_pool(SC_POOL)).remaining == Decimal("494")  # type: ignore[union-attr]

        # 7. Empty FREE Instagram comments (reserved 15 for replies, settled 0 -> stays 496)
        ig_empty = FetchRequest(
            project_id=project.project_id,
            url=AnyHttpUrl("https://www.instagram.com/p/EMPTY123/"),
            provider_options=FetchProviderOptions(
                scrapecreators=ScrapeCreatorsFetchOptions(resource="comments", include_replies=True)
            ),
        )
        ig_resp = await tracked_call(
            repository,
            adapter,
            lambda a: a.fetch(ig_empty),
            operation=UsageOperation.FETCH,
            attribution=attr,
            request=ig_empty,
            limits=service,
            context=LimitCallContext(
                **FIXTURE_ACTOR,
                provider="scrapecreators",
                operation=LimitOperation.FETCH,
                auth_mode=AuthMode.KEYED,
                attempt_id="ig-empty-free",
                requested_at=clock_now,
                request=ig_empty,
            ),
        )
        assert ig_resp.usage is not None and ig_resp.usage.units == Decimal("0")
        assert (await repository.limits.get_pool(SC_POOL)).remaining == Decimal("494")  # type: ignore[union-attr]

        # 8. Live Business ($0.000994) and Enterprise ($0.0005) pricing updates flow into usage_cost
        search_rec = next(
            r
            for r in service.records
            if r.provider == "scrapecreators" and r.operation is LimitOperation.SEARCH
        )
        await service.update_record(
            LimitRecordUpdate(
                provider="scrapecreators",
                operation=LimitOperation.SEARCH,
                auth_mode=AuthMode.KEYED,
                version=search_rec.version,
                conversion_profile=scrapecreators_price_profile("business"),
            )
        )
        biz_req = SearchRequest(project_id=project.project_id, query="biz-price")
        biz_resp = await tracked_call(
            repository,
            adapter,
            lambda a: a.search(biz_req),
            operation=UsageOperation.SEARCH,
            attribution=attr,
            request=biz_req,
            limits=service,
            context=LimitCallContext(
                **FIXTURE_ACTOR,
                provider="scrapecreators",
                operation=LimitOperation.SEARCH,
                auth_mode=AuthMode.KEYED,
                attempt_id="biz-1",
                requested_at=clock_now,
                request=biz_req,
            ),
        )
        assert biz_resp.usage is not None
        assert biz_resp.usage.units == Decimal("1")
        assert biz_resp.usage.cost_usd == Decimal("0.000994")
        assert biz_resp.usage.cost_source is CostSource.ESTIMATED
        assert balance_calls == 2  # Still ZERO implicit balance requests on retrieval!


async def test_team_coalesced_refreshes_and_402_replenishment_via_execution_service(
    repository: SQLiteRepository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("POLYWEB_ENCRYPTION_KEY", "sc-team-coalesce-passphrase-162")
    monkeypatch.setenv("POLYWEB_ENCRYPTION_KEY_FILE", str(tmp_path / ".secret"))
    get_settings.cache_clear()
    try:
        user = await create_temp_user(repository, temp_email("sc-team-owner"), system_admin=True)
        actor = temp_principal(user)
        secret_store = EncryptedDbSecretStore(repository, load_secret_codec(get_settings()))
        vault_service = VaultKeyService(repository, secret_store)
        service = _sc_service(repository, clock=lambda: FIXED_AT)
        await service.initialize()

        # Two keys explicitly linked to Team Alpha, one on Team Beta, one unpooled
        k_a1 = await vault_service.create(
            actor,
            VaultKeyCreate(
                provider_type="scrapecreators",
                label="Alpha Primary",
                secret=SecretStr(_KEY_A1),
            ),
        )
        k_a2 = await vault_service.create(
            actor,
            VaultKeyCreate(
                provider_type="scrapecreators",
                label="Alpha Secondary",
                secret=SecretStr(_KEY_A2),
            ),
        )
        k_b1 = await vault_service.create(
            actor,
            VaultKeyCreate(
                provider_type="scrapecreators",
                label="Beta Primary",
                secret=SecretStr(_KEY_B1),
            ),
        )
        k_b2 = await vault_service.create(
            actor,
            VaultKeyCreate(
                provider_type="scrapecreators",
                label="Beta Secondary",
                secret=SecretStr(_KEY_B2),
            ),
        )
        k_u1 = await vault_service.create(
            actor,
            VaultKeyCreate(
                provider_type="scrapecreators",
                label="Unpooled Key",
                secret=SecretStr(_KEY_U1),
            ),
        )
        async with repository.session() as session:
            pools = UpstreamPoolRepository(session)
            pool_alpha = await pools.create_pool(
                account_id=DEFAULT_INSTALLATION_ACCOUNT_ID,
                provider_type="scrapecreators",
                upstream_scope=UpstreamScope.ACCOUNT,
                pool_key="sc-team-alpha",
                label="Team Alpha",
                constraints=[],
            )
            pool_beta = await pools.create_pool(
                account_id=DEFAULT_INSTALLATION_ACCOUNT_ID,
                provider_type="scrapecreators",
                upstream_scope=UpstreamScope.ACCOUNT,
                pool_key="sc-team-beta",
                label="Team Beta",
                constraints=[],
            )
            for cid, pid in (
                (k_a1.id, pool_alpha.id),
                (k_a2.id, pool_alpha.id),
                (k_b1.id, pool_beta.id),
                (k_b2.id, pool_beta.id),
            ):
                for op in (CredentialOperation.SEARCH, CredentialOperation.FETCH):
                    await pools.link_credential(
                        credential_id=cid, operation=op, pool_id=pid, provider_type="scrapecreators"
                    )
            await session.commit()

        in_flight = asyncio.Event()
        release = asyncio.Event()
        balances = {_KEY_A1: 25000, _KEY_A2: 25000, _KEY_B1: 100, _KEY_B2: 100, _KEY_U1: 77}
        key_errors: dict[str, tuple[int, dict[str, object]]] = {}
        calls_by_key: dict[str, int] = {}
        block_alpha_once = True

        async def mock_balance(request: httpx.Request) -> httpx.Response:
            nonlocal block_alpha_once
            key = request.headers["x-api-key"]
            if request.url.path == "/v1/google/search":
                rem = balances[key] - 1
                balances[key] = rem
                return httpx.Response(
                    200,
                    json={
                        "success": True,
                        "credits_charged": 1,
                        "credits_remaining": rem,
                        "results": [{"title": "Post", "url": "https://example.com/post"}],
                    },
                )
            assert request.url.path == "/v1/account/credit-balance"
            calls_by_key[key] = calls_by_key.get(key, 0) + 1
            if key in (_KEY_A1, _KEY_A2) and block_alpha_once:
                block_alpha_once = False
                in_flight.set()
                await release.wait()
            if key in key_errors:
                status, err_body = key_errors[key]
                return httpx.Response(status, json=err_body)
            rem = balances[key]
            return httpx.Response(
                200,
                content=f'{{"success":true,"creditCount":{rem}}}'.encode(),
                headers={"Content-Type": "text/plain; charset=utf-8"},
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(mock_balance)) as http:
            execution = ExecutionService(
                repository=repository,
                secret_store=secret_store,
                client=http,
                limits=service,
            )
            try:
                # 0. Pre-sync fast-path inline settlement stamps credential_generation so both
                #    Team Alpha keys see live inline balance before any vendor_api sync, and
                #    stale inline updates skip quota_snapshots without double-debiting.
                pre_ctx = LimitCallContext(
                    **FIXTURE_ACTOR,
                    provider="scrapecreators",
                    operation=LimitOperation.SEARCH,
                    auth_mode=AuthMode.KEYED,
                    attempt_id="fast-inline-1",
                    requested_at=FIXED_AT,
                    credential_id=k_a1.id,
                    upstream_pool_id=pool_alpha.id,
                    credential_generation=1,
                    request=SearchRequest(query="pre-sync-fast"),
                )
                assert service.build_native_capacity_spec(pre_ctx).credential_generation == 1
                adm_fast_1 = await service.admit(pre_ctx)
                fast_resp_1 = SearchResponse(
                    query="pre-sync-fast",
                    provider="scrapecreators",
                    results=[],
                    usage=UsageEvent(
                        provider="scrapecreators",
                        operation=UsageOperation.SEARCH,
                        units=Decimal("1"),
                        unit_kind=UnitKind.CREDIT,
                        observed_at=FIXED_AT,
                    ),
                )
                debit_1 = service.build_success_debit(
                    adm_fast_1,
                    fast_resp_1,
                    request=SearchRequest(query="pre-sync-fast"),
                    observed_remaining=Decimal("24999"),
                )
                assert repository.fast is not None
                await repository.fast.write_tx(
                    lambda conn: settle_success_sync(
                        conn,
                        SettleSuccessRequest(
                            now=FIXED_AT,
                            debit=debit_1,
                            strict_attempt_id=None,
                            budget_settle=None,
                            dispatch_project_id=None,
                            dispatch_attempt_id=None,
                            usage=None,
                            health=None,
                            health_credential_id=None,
                            quota=QuotaWriteSpec(
                                snapshot=QuotaSnapshot(
                                    provider="scrapecreators",
                                    remaining=Decimal("24999"),
                                    unit_kind=UnitKind.CREDIT,
                                    observed_at=FIXED_AT,
                                    source=QuotaSource.OBSERVED,
                                ),
                                credential_id=k_a1.id,
                                pool_id=pool_alpha.id,
                            ),
                        ),
                    )
                )
                # Stale inline (25000 > 24999) via fast path must neither overwrite nor double-debit
                adm_fast_2 = await service.admit(
                    pre_ctx.model_copy(update={"attempt_id": "fast-inline-stale"})
                )
                debit_stale = service.build_success_debit(
                    adm_fast_2,
                    fast_resp_1,
                    request=SearchRequest(query="pre-sync-fast"),
                    observed_remaining=Decimal("25000"),
                )
                await repository.fast.write_tx(
                    lambda conn: settle_success_sync(
                        conn,
                        SettleSuccessRequest(
                            now=FIXED_AT + timedelta(seconds=1),
                            debit=debit_stale,
                            strict_attempt_id=None,
                            budget_settle=None,
                            dispatch_project_id=None,
                            dispatch_attempt_id=None,
                            usage=None,
                            health=None,
                            health_credential_id=None,
                            quota=QuotaWriteSpec(
                                snapshot=QuotaSnapshot(
                                    provider="scrapecreators",
                                    remaining=Decimal("25000"),
                                    unit_kind=UnitKind.CREDIT,
                                    observed_at=FIXED_AT + timedelta(seconds=1),
                                    source=QuotaSource.OBSERVED,
                                ),
                                credential_id=k_a2.id,
                                pool_id=pool_alpha.id,
                            ),
                        ),
                    )
                )
                pre_sync_views = {
                    item.key_id: item.balance
                    for item in await execution.vault_key_usage("scrapecreators", user.id)
                }
                assert pre_sync_views[k_a1.id] is not None
                assert pre_sync_views[k_a1.id].remaining == Decimal("24999")
                assert pre_sync_views[k_a2.id] is not None
                assert pre_sync_views[k_a2.id].remaining == Decimal("24999")
                latest_pre = await repository.latest_quota(
                    "scrapecreators", credential_id=k_a1.id, pool_id=pool_alpha.id
                )
                assert latest_pre is not None and latest_pre.remaining == Decimal("24999")

                # 1. Concurrent per-key refreshes on Team Alpha coalesce into 1 HTTP request
                t1 = asyncio.create_task(
                    execution.sync_vault_key_limits("scrapecreators", k_a1.id, FIXED_AT)
                )
                await in_flight.wait()
                t2 = asyncio.create_task(
                    execution.sync_vault_key_limits("scrapecreators", k_a2.id, FIXED_AT)
                )
                await asyncio.sleep(0.02)
                release.set()
                r1, r2 = await asyncio.gather(t1, t2)
                assert r1.status == "synced" and r2.status == "synced"
                assert calls_by_key.get(_KEY_A1, 0) + calls_by_key.get(_KEY_A2, 0) == 1

                # Both Team Alpha keys see the shared team balance in vault_key_usage
                key_views = {
                    item.key_id: item.balance
                    for item in await execution.vault_key_usage("scrapecreators", user.id)
                }
                assert key_views[k_a1.id] is not None and key_views[k_a1.id].remaining == Decimal(
                    "25000"
                )
                assert key_views[k_a2.id] is not None and key_views[k_a2.id].remaining == Decimal(
                    "25000"
                )

                # 2. System-wide refresh after cadence polls once per team + once per unpooled key
                t_later = FIXED_AT + timedelta(minutes=2)
                calls_by_key.clear()
                sys_res = await execution.sync_system_limits("scrapecreators", t_later)
                assert sys_res.status == "synced"
                assert calls_by_key.get(_KEY_A1, 0) + calls_by_key.get(_KEY_A2, 0) == 1
                assert calls_by_key.get(_KEY_B1, 0) == 1
                assert calls_by_key.get(_KEY_U1, 0) == 1
                post_sys_views = {
                    item.key_id: item.balance
                    for item in await execution.vault_key_usage("scrapecreators", user.id)
                }
                assert post_sys_views[k_u1.id] is not None
                assert post_sys_views[k_u1.id].remaining == Decimal("77")

                # 2b. B2 regression: single-claim team sibling fallback against real SQLite!
                #     Beta Primary returns 401 invalid_api_key (then 402 key cap); Beta Secondary
                #     succeeds inside the SAME DB claim without hitting lease_held.
                beta_pool_id = ProviderObservationScope(
                    credential_id=k_b1.id, upstream_pool_id=pool_beta.id, credential_generation=1
                ).native_pool_id(SC_POOL)
                for step_idx, (err_status, err_code, expected_bal) in enumerate(
                    (
                        (401, "invalid_api_key", 777),
                        (402, "api_key_credit_limit_exceeded", 888),
                    ),
                    start=1,
                ):
                    key_errors[_KEY_B1] = (err_status, {"success": False, "error": err_code})
                    balances[_KEY_B2] = expected_bal
                    calls_by_key.clear()
                    t_fb = t_later + timedelta(minutes=2 * step_idx)
                    fb_res = await execution.sync_system_limits("scrapecreators", t_fb)
                    assert fb_res.status == "synced"
                    assert calls_by_key.get(_KEY_B1, 0) == 1
                    assert calls_by_key.get(_KEY_B2, 0) == 1
                    beta_pool = await repository.limits.get_pool(beta_pool_id)
                    assert beta_pool is not None
                    assert beta_pool.remaining == Decimal(str(expected_bal))
                    assert beta_pool.stale is False
                    assert fb_res.error_code is None
                key_errors.clear()

                # 2c. B4 regression: SingleFlightCoalescer leader cancellation!
                #     (a) Leader cancels with follower waiting -> follower succeeds, lease intact.
                t_cancel = t_later + timedelta(minutes=6)
                in_flight.clear()
                release.clear()
                block_alpha_once = True
                calls_by_key.clear()
                c1 = asyncio.create_task(
                    execution.sync_vault_key_limits("scrapecreators", k_a1.id, t_cancel)
                )
                await in_flight.wait()
                c2 = asyncio.create_task(
                    execution.sync_vault_key_limits("scrapecreators", k_a2.id, t_cancel)
                )
                await asyncio.sleep(0.02)
                c1.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await c1
                release.set()
                c2_res = await c2
                assert c2_res.status == "synced"
                assert calls_by_key.get(_KEY_A1, 0) + calls_by_key.get(_KEY_A2, 0) == 1

                #     (b) Solo leader cancels -> releases DB claim & adapter lease -> next caller
                #         succeeds and sibling retirement drains without pinning retired adapters.
                t_solo = t_cancel + timedelta(minutes=2)
                in_flight.clear()
                release.clear()
                block_alpha_once = True
                solo = asyncio.create_task(
                    execution.sync_vault_key_limits("scrapecreators", k_a1.id, t_solo)
                )
                await in_flight.wait()
                solo.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await solo
                assert all(
                    entry.active == 0 for entry in execution._adapter_cache._entries.values()
                )
                release.set()
                immediate_next = await execution.sync_vault_key_limits(
                    "scrapecreators", k_a2.id, t_solo
                )
                assert immediate_next.status == "synced"
                assert all(
                    entry.active == 0 for entry in execution._adapter_cache._entries.values()
                )
                assert execution._adapter_cache._draining == []

                # 3. Team 402 zeroes Team Alpha pool (reset_at=None); concurrent inline 0 must NOT
                #    overwrite vendor_402: True in quota_snapshots; stale pre-402 sync rejected;
                #    sibling post-402 sync recognizes replenishment and unsticks cached adapters!
                t_402 = t_solo + timedelta(minutes=2)
                service._clock = lambda: t_402
                # In-flight request admitted on Team Alpha right BEFORE team 402 arrives:
                adm_zero_race = await service.admit(
                    pre_ctx.model_copy(
                        update={"attempt_id": "zero-after-402-race", "requested_at": t_402}
                    )
                )
                await service.record_terminal_402(
                    "scrapecreators", AuthMode.KEYED, upstream_pool_id=pool_alpha.id
                )
                alpha_pool_id = ProviderObservationScope(
                    credential_id=k_a1.id, upstream_pool_id=pool_alpha.id, credential_generation=1
                ).native_pool_id(SC_POOL)
                exhausted = await repository.limits.get_pool(alpha_pool_id)
                assert exhausted is not None
                assert exhausted.remaining == Decimal("0")
                assert exhausted.source == "vendor_402"
                assert exhausted.reset_at is None
                await repository.record_quota(
                    QuotaSnapshot(
                        provider="scrapecreators",
                        remaining=Decimal("0"),
                        unit_kind=UnitKind.CREDIT,
                        observed_at=t_402,
                        source=QuotaSource.OBSERVED,
                        metadata={"vendor_402": True, "exhaustion": True, "exhaustion_status": 402},
                    ),
                    credential_id=k_a1.id,
                    pool_id=pool_alpha.id,
                )
                # Concurrent inline 0 via fast path right after vendor_402 preserves vendor_402!
                debit_zero_race = service.build_success_debit(
                    adm_zero_race,
                    fast_resp_1,
                    request=SearchRequest(query="race"),
                    observed_remaining=Decimal("0"),
                )
                await repository.fast.write_tx(
                    lambda conn: settle_success_sync(
                        conn,
                        SettleSuccessRequest(
                            now=t_402 + timedelta(seconds=1),
                            debit=debit_zero_race,
                            strict_attempt_id=None,
                            budget_settle=None,
                            dispatch_project_id=None,
                            dispatch_attempt_id=None,
                            usage=None,
                            health=None,
                            health_credential_id=None,
                            quota=QuotaWriteSpec(
                                snapshot=QuotaSnapshot(
                                    provider="scrapecreators",
                                    remaining=Decimal("0"),
                                    unit_kind=UnitKind.CREDIT,
                                    observed_at=t_402 + timedelta(seconds=1),
                                    source=QuotaSource.OBSERVED,
                                ),
                                credential_id=k_a1.id,
                                pool_id=pool_alpha.id,
                            ),
                        ),
                    )
                )
                q_after_race = await repository.latest_quota(
                    "scrapecreators", credential_id=k_a1.id, pool_id=pool_alpha.id
                )
                assert q_after_race is not None
                assert q_after_race.metadata.get("vendor_402") is True

                # Stale sync stamped BEFORE the 402 is discarded
                adapter_stale = ScrapeCreatorsAdapter(http, api_key=SecretStr(_KEY_A1))
                stale_snap = (
                    await adapter_stale.usage_snapshot(
                        UsageSyncRequest(
                            provider="scrapecreators",
                            auth_mode=AuthMode.KEYED,
                            observed_at=t_402 - timedelta(seconds=30),
                            credential_generation=1,
                        )
                    )
                ).model_copy(
                    update={
                        "pool_id": alpha_pool_id,
                        "credential_id": k_a1.id,
                        "upstream_pool_id": pool_alpha.id,
                    }
                )
                assert await repository.limits.apply_snapshot(stale_snap) is False
                assert (await repository.limits.get_pool(alpha_pool_id)).remaining == Decimal("0")  # type: ignore[union-attr]

                # Replenish Team Alpha to 30000 and sync via SIBLING k_a2 -> lifts 402 & unsticks
                # cached/cross-process k_a1 adapter stuck at 0 / exhaustion=True (B3 regression)!
                stuck_now = t_402
                stuck_a1 = ScrapeCreatorsAdapter(
                    http, api_key=SecretStr(_KEY_A1), clock=lambda: stuck_now
                )
                stuck_a1.quota_after_error(
                    402,
                    error=ProviderOperationError(
                        ProviderError(
                            provider="scrapecreators",
                            code="quota_exhausted",
                            message="exhausted",
                            status_code=402,
                            details={"scope": "team"},
                        )
                    ).error,
                )
                assert (await stuck_a1.quota()).remaining == Decimal("0")  # type: ignore[union-attr]

                balances[_KEY_A1] = 30000
                balances[_KEY_A2] = 30000
                t_replenish = t_402 + timedelta(minutes=2)
                service._clock = lambda: t_replenish
                replenish_res = await execution.sync_vault_key_limits(
                    "scrapecreators", k_a2.id, t_replenish
                )
                assert replenish_res.status == "synced"
                restored = await repository.limits.get_pool(alpha_pool_id)
                assert restored is not None
                assert restored.remaining == Decimal("30000")
                assert restored.source == "vendor_api"
                assert restored.confidence is Confidence.AUTHORITATIVE

                # Un-retired cross-process adapter stuck at 0 accepts 29999 after sync gen advances!
                stuck_now = t_replenish + timedelta(seconds=1)
                project_b3 = await seed_execution_project(repository)
                b3_req = SearchRequest(project_id=project_b3.project_id, query="post-sibling-sync")
                b3_resp = await tracked_call(
                    repository,
                    stuck_a1,
                    lambda a: a.search(b3_req),
                    operation=UsageOperation.SEARCH,
                    attribution=ExecutionAttribution(
                        project_id=project_b3.project_id,
                        actor_type=FIXTURE_ACTOR["actor_type"],
                        actor_id=FIXTURE_ACTOR["actor_id"],
                    ),
                    request=b3_req,
                    limits=service,
                    context=LimitCallContext(
                        **FIXTURE_ACTOR,
                        provider="scrapecreators",
                        operation=LimitOperation.SEARCH,
                        auth_mode=AuthMode.KEYED,
                        attempt_id="b3-post-sibling-sync",
                        requested_at=t_replenish,
                        credential_id=k_a1.id,
                        upstream_pool_id=pool_alpha.id,
                        credential_generation=1,
                        request=b3_req,
                    ),
                )
                assert b3_resp.quota_snapshot is not None
                assert b3_resp.quota_snapshot.remaining == Decimal("29999")
                assert (await stuck_a1.quota()).remaining == Decimal("29999")  # type: ignore[union-attr]
                assert (await repository.limits.get_pool(alpha_pool_id)).remaining == Decimal(
                    "29999"
                )  # type: ignore[union-attr]
                latest_q = await repository.latest_quota(
                    "scrapecreators", credential_id=k_a1.id, pool_id=pool_alpha.id
                )
                assert latest_q is not None
                assert latest_q.remaining == Decimal("29999")
            finally:
                await execution.aclose()
    finally:
        get_settings.cache_clear()
