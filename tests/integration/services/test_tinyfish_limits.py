"""Tinyfish integration: Polyweb MCP and fetch preserve rate plus null budget split.

Tinyfish slice only. Real adapter with real catalog records and mock-transport
HTTP. No vendor I/O, no live keys, no wallet calls.
"""

import asyncio
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, cast
from uuid import UUID

import httpx
import pytest
import pytest_asyncio
from pydantic import SecretStr

from polyweb.adapters.tinyfish import TinyfishAdapter
from polyweb.configuration.provider_limits import (
    TINYFISH_FETCH_DAILY_BUCKET_ID,
    TINYFISH_INVALID_OR_USAGE_BUCKET_ID,
    provider_limit_defaults,
)
from polyweb.models.contracts import FetchRequest, ProviderError, SearchRequest, UsageOperation
from polyweb.models.provider_limits import (
    AuthMode,
    LimitCallContext,
    LimitDeniedError,
    LimitOperation,
    ProviderLimitRecord,
    RateBlock,
    RateObservation,
    RateScope,
    RateUnit,
    RateWindow,
    RateWindowName,
    UsageSyncRequest,
)
from polyweb.persistence.storage import SQLiteRepository
from polyweb.services.provider_limits import ProviderLimitsService
from tests.fixtures.database_lifecycle import unlink_with_retries
from tests.fixtures.execution import FIXTURE_ACTOR

FIXED_AT = datetime(2026, 3, 10, 12, 0, 0, tzinfo=UTC)


@pytest_asyncio.fixture
async def repository(tmp_path: Path) -> AsyncIterator[SQLiteRepository]:
    db_path = tmp_path / "tinyfish-limits.db"
    repo = await SQLiteRepository.open(db_path)
    try:
        yield repo
    finally:
        await repo.close()
        for extra in (db_path, Path(f"{db_path}.migration.lock")):
            unlink_with_retries(extra)


def _search_payload() -> dict[str, object]:
    return {
        "query": "free proof",
        "results": [
            {
                "position": 1,
                "site_name": "Example Site",
                "title": "Example Result",
                "snippet": "A test snippet from Tinyfish.",
                "url": "https://example.com/item",
                "date": "2026-06-01T12:00:00Z",
            }
        ],
        "total_results": 1,
        "page": 0,
    }


def _fetch_payload() -> dict[str, object]:
    return {
        "results": [
            {
                "url": "https://example.com/page",
                "final_url": "https://example.com/page/final",
                "title": "Sample Doc",
                "description": "Doc description",
                "language": "en",
                "text": "# Sample Content\n\nExtracted markdown content.",
                "published_date": "2026-06-01",
            }
        ],
        "errors": [],
    }


def _handler(calls: list[httpx.Request]) -> Callable[[httpx.Request], httpx.Response]:
    def handle(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        host = request.url.host
        if host == "api.search.tinyfish.ai":
            return httpx.Response(200, json=_search_payload())
        if host == "api.fetch.tinyfish.ai":
            return httpx.Response(200, json=_fetch_payload())
        return httpx.Response(404, json={"error": "unexpected-egress"})

    return handle


async def test_tinyfish_free_operations_preserve_rate_budget_split() -> None:
    calls: list[httpx.Request] = []
    client = httpx.AsyncClient(transport=httpx.MockTransport(_handler(calls)), timeout=30.0)
    try:
        adapter = TinyfishAdapter(client, api_key=SecretStr("tinyfish-test-secret"))

        search = await adapter.search(
            SearchRequest(
                project_id="00000000-0000-4000-8000-0000000000aa", query="free proof", limit=2
            )
        )
        assert search.provider == "tinyfish"
        assert len(search.results) == 1
        assert str(search.results[0].url) == "https://example.com/item"
        assert search.usage is not None
        assert search.usage.units == Decimal("1")
        assert search.usage.metadata["cost_usd"] == Decimal("0")

        fetch = await adapter.fetch(
            FetchRequest(
                project_id="00000000-0000-4000-8000-0000000000aa",
                url=cast(Any, "https://example.com/page"),
            ),
        )
        assert fetch.provider == "tinyfish"
        assert str(fetch.document.url) == "https://example.com/page"
        assert fetch.document.content == "# Sample Content\n\nExtracted markdown content."
        assert fetch.usage is not None
        assert fetch.usage.units == Decimal("1")
        assert fetch.usage.metadata["cost_usd"] == Decimal("0")

        assert len(calls) == 2
        hosts = sorted(r.url.host for r in calls)
        assert hosts == ["api.fetch.tinyfish.ai", "api.search.tinyfish.ai"]
        for req in calls:
            text = str(req.url).lower()
            assert "wallet" not in text
            assert "usage" not in text
            assert "agent" not in text
            assert "browser" not in text

        before = len(calls)
        snapshot = await adapter.usage_snapshot(
            UsageSyncRequest(
                provider="tinyfish",
                auth_mode=AuthMode.KEYED,
                observed_at=FIXED_AT,
            )
        )
        assert snapshot is None
        assert len(calls) == before
    finally:
        await client.aclose()


def _tinyfish_records() -> list[ProviderLimitRecord]:
    return [r for r in provider_limit_defaults() if r.provider == "tinyfish"]


async def _create_org_pool(repository: SQLiteRepository, key: str) -> UUID:
    from polyweb.models.projects import DEFAULT_INSTALLATION_ACCOUNT_ID
    from polyweb.models.schema_enums import UpstreamScope
    from polyweb.persistence.pools import UpstreamPoolRepository

    async with repository.session() as session:
        pool = await UpstreamPoolRepository(session).create_pool(
            account_id=DEFAULT_INSTALLATION_ACCOUNT_ID,
            provider_type="tinyfish",
            upstream_scope=UpstreamScope.ACCOUNT,
            pool_key=key,
            label=key,
            constraints=[],
        )
        await session.commit()
    return pool.id


async def test_tinyfish_catalog_reconciles_v1_rows_to_v2_org_scoped_windows(
    repository: SQLiteRepository,
) -> None:
    legacy_v1 = [
        ProviderLimitRecord(
            provider="tinyfish",
            operation=LimitOperation.SEARCH,
            auth_mode=AuthMode.KEYED,
            supported=True,
            transport_available=True,
            rate=RateBlock(
                windows=[
                    RateWindow(
                        bucket_id="tinyfish:keyed:search:requests",
                        limit=Decimal("30"),
                        window=RateWindowName.MINUTE,
                        scope=RateScope.KEY,
                        unit=RateUnit.REQUESTS,
                    ),
                    RateWindow(
                        bucket_id="tinyfish:keyed:search:requests",
                        limit=Decimal("500"),
                        window=RateWindowName.HOUR,
                        scope=RateScope.KEY,
                        unit=RateUnit.REQUESTS,
                    ),
                ],
                published=True,
            ),
            version=1,
        ),
        ProviderLimitRecord(
            provider="tinyfish",
            operation=LimitOperation.FETCH,
            auth_mode=AuthMode.KEYED,
            supported=True,
            transport_available=True,
            rate=RateBlock(
                windows=[
                    RateWindow(
                        bucket_id="tinyfish:keyed:fetch:urls",
                        limit=Decimal("150"),
                        window=RateWindowName.MINUTE,
                        scope=RateScope.KEY,
                        unit=RateUnit.URLS,
                    ),
                    RateWindow(
                        bucket_id="tinyfish:keyed:fetch:urls",
                        limit=Decimal("1000"),
                        window=RateWindowName.DAY,
                        scope=RateScope.KEY,
                        unit=RateUnit.URLS,
                    ),
                ],
                published=True,
            ),
            version=1,
        ),
    ]
    await repository.limits.seed_records(legacy_v1)

    svc = ProviderLimitsService(
        repository.limits, records=_tinyfish_records(), clock=lambda: FIXED_AT
    )
    await svc.initialize()

    refreshed = {r.operation: r for r in svc.records if r.provider == "tinyfish"}
    assert refreshed[LimitOperation.SEARCH].version == 2
    assert refreshed[LimitOperation.FETCH].version == 2
    search_rate = refreshed[LimitOperation.SEARCH].rate
    fetch_rate = refreshed[LimitOperation.FETCH].rate
    assert search_rate is not None and fetch_rate is not None
    search_windows = search_rate.windows
    fetch_windows = fetch_rate.windows
    assert all(w.scope is RateScope.ORG for w in (*search_windows, *fetch_windows))
    assert any(
        w.window is RateWindowName.DAY and w.limit == Decimal("12000") for w in search_windows
    )
    day_fetch = next(w for w in fetch_windows if w.window is RateWindowName.DAY)
    assert day_fetch.bucket_id == TINYFISH_FETCH_DAILY_BUCKET_ID
    assert day_fetch.successful_only is True
    assert any(w.kind == "invalid_or_usage" and w.limit == Decimal("60") for w in search_windows)


async def test_tinyfish_org_shared_pool_and_search_daily_window_enforcement(
    repository: SQLiteRepository,
) -> None:
    svc = ProviderLimitsService(
        repository.limits, records=_tinyfish_records(), clock=lambda: FIXED_AT
    )
    await svc.initialize()
    pool_id = await _create_org_pool(repository, "tinyfish-org-search")

    # Seed vendor observation leaving 1 remaining on the 12,000/day search window.
    scoped_bucket = f"tinyfish:keyed:search:requests#pool:{pool_id}"
    await svc.rate_limits.observe(
        RateObservation(
            bucket_id=scoped_bucket,
            provider="tinyfish",
            auth_mode=AuthMode.KEYED,
            window=RateWindowName.DAY,
            unit=RateUnit.REQUESTS,
            limit=Decimal("12000"),
            remaining=Decimal("1"),
            reset_at=FIXED_AT + timedelta(hours=12),
            observed_at=FIXED_AT - timedelta(seconds=5),
            operation=LimitOperation.SEARCH,
        )
    )

    admitted = await svc.admit(
        LimitCallContext(
            **FIXTURE_ACTOR,
            provider="tinyfish",
            operation=LimitOperation.SEARCH,
            auth_mode=AuthMode.KEYED,
            attempt_id="tf-org-1",
            requested_at=FIXED_AT,
            upstream_pool_id=pool_id,
        )
    )
    assert admitted.attempt_id == "tf-org-1"

    # A second search sharing the same org pool hits the 12,000/day ceiling locally.
    with pytest.raises(LimitDeniedError) as denied:
        await svc.admit(
            LimitCallContext(
                **FIXTURE_ACTOR,
                provider="tinyfish",
                operation=LimitOperation.SEARCH,
                auth_mode=AuthMode.KEYED,
                attempt_id="tf-org-2",
                requested_at=FIXED_AT,
                upstream_pool_id=pool_id,
            )
        )
    assert denied.value.status_code == 429

    bars = {
        (bar.bucket_id, bar.window): bar
        for bar in (await svc.provider_view("tinyfish")).auths[0].rate_progress
    }
    assert bars[("tinyfish:keyed:search:requests", "1d")].limit == Decimal("12000")
    assert bars[("tinyfish:keyed:search:requests", "1d")].remaining == Decimal("11999")
    assert bars[(scoped_bucket, "1d")].remaining == Decimal("0")
    assert bars[("tinyfish:keyed:search:requests", "1h")].remaining == Decimal("499")


async def test_tinyfish_fetch_daily_counts_successful_urls_only_and_tracks_invalid_limit(
    repository: SQLiteRepository,
) -> None:
    svc = ProviderLimitsService(
        repository.limits, records=_tinyfish_records(), clock=lambda: FIXED_AT
    )
    await svc.initialize()
    pool_id = await _create_org_pool(repository, "tinyfish-org-fetch")

    def _ctx(attempt_id: str) -> LimitCallContext:
        return LimitCallContext(
            **FIXTURE_ACTOR,
            provider="tinyfish",
            operation=LimitOperation.FETCH,
            auth_mode=AuthMode.KEYED,
            attempt_id=attempt_id,
            requested_at=FIXED_AT,
            upstream_pool_id=pool_id,
        )

    # Failed fetches (per-URL errors + HTTP 422 invalid CSS selector + HTTP 503) never
    # consume the 1,000/day fetch window, while still consuming the 150/min window.
    failures = [
        (
            "fail-selector",
            ProviderError(
                provider="tinyfish",
                code="selector_not_matched",
                message="unmatched",
                status_code=422,
            ),
        ),
        (
            "fail-url",
            ProviderError(
                provider="tinyfish", code="bad_request", message="invalid URL", status_code=400
            ),
        ),
        (
            "fail-503",
            ProviderError(
                provider="tinyfish",
                code="http_error",
                message="HTTP 503",
                status_code=503,
                retryable=True,
            ),
        ),
        (
            "fail-invalid-css",
            ProviderError(
                provider="tinyfish",
                code="bad_request",
                message="unsupported CSS selector",
                status_code=422,
                details={"invalid_request": True},
            ),
        ),
    ]
    for attempt_id, err in failures:
        adm = await svc.admit(_ctx(attempt_id))
        await svc.record_failure(adm, err)

    details_before = {
        (w.bucket_id.split("#", 1)[0], w.window): w
        for w in await svc.rate_limits.window_details(
            "tinyfish", AuthMode.KEYED, FIXED_AT, upstream_pool_id=pool_id
        )
    }
    assert details_before[
        ("tinyfish:keyed:fetch:urls", RateWindowName.MINUTE)
    ].remaining == Decimal("146")
    assert details_before[
        (TINYFISH_FETCH_DAILY_BUCKET_ID, RateWindowName.DAY)
    ].remaining == Decimal("1000")
    assert details_before[
        (TINYFISH_INVALID_OR_USAGE_BUCKET_ID, RateWindowName.MINUTE)
    ].remaining == Decimal("59")

    # Only a successful fetch consumes the 1,000/day window.
    ok_adm = await svc.admit(_ctx("ok-1"))
    from polyweb.models.contracts import FetchedDocument, FetchResponse, UnitKind, UsageEvent

    await svc.record_success(
        ok_adm,
        FetchResponse(
            provider="tinyfish",
            document=FetchedDocument(
                url=cast(Any, "https://example.com/page"),
                content="# ok",
                fetched_at=FIXED_AT,
            ),
            usage=UsageEvent(
                provider="tinyfish",
                operation=UsageOperation.FETCH,
                units=Decimal("1"),
                unit_kind=UnitKind.REQUEST,
                observed_at=FIXED_AT,
            ),
        ),
    )

    details_after = {
        (w.bucket_id.split("#", 1)[0], w.window): w
        for w in await svc.rate_limits.window_details(
            "tinyfish", AuthMode.KEYED, FIXED_AT, upstream_pool_id=pool_id
        )
    }
    assert details_after[("tinyfish:keyed:fetch:urls", RateWindowName.MINUTE)].remaining == Decimal(
        "145"
    )
    assert details_after[(TINYFISH_FETCH_DAILY_BUCKET_ID, RateWindowName.DAY)].remaining == Decimal(
        "999"
    )
    bars = {
        (bar.operation, bar.window): bar
        for bar in (await svc.provider_view("tinyfish")).auths[0].rate_progress
    }
    assert bars[(LimitOperation.FETCH, "1d")].bucket_id == TINYFISH_FETCH_DAILY_BUCKET_ID
    assert bars[(LimitOperation.FETCH, "1d")].remaining == Decimal("999")


async def test_tinyfish_capacity_charger_and_uncertain_failure_accounting(
    repository: SQLiteRepository,
) -> None:
    """Exercise real _CapacityCharger + ResilientRunner and uncertain failure retention."""
    from polyweb.infrastructure.resilience import ProviderOperationError, ResilientRunner
    from polyweb.models.observability import ActorType, ExecutionAttribution
    from polyweb.services.monitoring import tracked_call

    svc = ProviderLimitsService(
        repository.limits, records=_tinyfish_records(), clock=lambda: FIXED_AT
    )
    await svc.initialize()
    pool_id = await _create_org_pool(repository, "tinyfish-org-charger")
    attribution = ExecutionAttribution(
        project_id=UUID("00000000-0000-4000-8000-0000000000aa"),
        actor_type=ActorType.HUMAN,
        actor_id=UUID("00000000-0000-4000-8000-000000000001"),
    )

    def _ctx(attempt_id: str) -> LimitCallContext:
        return LimitCallContext(
            **FIXTURE_ACTOR,
            provider="tinyfish",
            operation=LimitOperation.FETCH,
            auth_mode=AuthMode.KEYED,
            attempt_id=attempt_id,
            requested_at=FIXED_AT,
            upstream_pool_id=pool_id,
        )

    async def _remaining() -> dict[tuple[str, RateWindowName], Decimal | None]:
        return {
            (w.bucket_id.split("#", 1)[0], w.window): w.remaining
            for w in await svc.rate_limits.window_details(
                "tinyfish", AuthMode.KEYED, FIXED_AT, upstream_pool_id=pool_id
            )
        }

    mode = "selector"
    calls = 0
    in_flight = asyncio.Event()
    never = asyncio.Event()

    async def handle(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if mode == "selector":
            return httpx.Response(
                200,
                json={"results": [], "errors": [{"error": "selector_not_matched"}]},
            )
        if mode == "422":
            return httpx.Response(422, json={"error": {"message": "unsupported CSS selector"}})
        if mode == "invalid_response":
            return httpx.Response(200, json={"results": [], "errors": []})
        if mode == "timeout":
            raise httpx.ReadTimeout("timed out", request=request)
        if mode == "cancel":
            in_flight.set()
            await never.wait()
        return httpx.Response(500)

    sleeps: list[float] = []
    resolved: list[tuple[str, str]] = []

    async def _sleep(delay: float) -> None:
        sleeps.append(delay)

    async def _resolve(attempt_id: str, outcome: str) -> None:
        resolved.append((attempt_id, outcome))

    req = FetchRequest(
        project_id=UUID("00000000-0000-4000-8000-0000000000aa"),
        url=cast(Any, "https://example.com/page"),
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        adapter = TinyfishAdapter(
            client,
            runner=ResilientRunner(client, max_attempts=2, sleeper=_sleep),
            api_key=SecretStr("tinyfish-test-secret"),
        )
        # 1. _CapacityCharger + ResilientRunner: HTTP 200 per-URL selector_not_matched refunds
        #    1,000/day; HTTP 422 refunds 1,000/day & debits 60/min invalid_or_usage; HTTP 200
        #    invalid_response (status_code=None) keeps record_uncertain("missing_response").
        for attempt_id, fail_mode, exp_code, exp_status, exp_min, exp_day, exp_inv in (
            ("cap-selector", "selector", "selector_not_matched", 422, "149", "1000", "60"),
            ("cap-422", "422", "bad_request", 422, "148", "1000", "59"),
            ("cap-invalid-body", "invalid_response", "invalid_response", None, "147", "999", "59"),
        ):
            mode = fail_mode
            with pytest.raises(ProviderOperationError) as raised:
                await tracked_call(
                    None,
                    adapter,
                    lambda a: a.fetch(req),
                    operation=UsageOperation.FETCH,
                    attribution=attribution,
                    limits=svc,
                    reserve=lambda aid=attempt_id: svc.admit_attempt(_ctx(aid), None),
                    resolve_dispatch=_resolve,
                )
            assert (raised.value.error.code, raised.value.error.status_code) == (
                exp_code,
                exp_status,
            )
            rem = await _remaining()
            assert rem[("tinyfish:keyed:fetch:urls", RateWindowName.MINUTE)] == Decimal(exp_min)
            assert rem[(TINYFISH_FETCH_DAILY_BUCKET_ID, RateWindowName.DAY)] == Decimal(exp_day)
            assert rem[(TINYFISH_INVALID_OR_USAGE_BUCKET_ID, RateWindowName.MINUTE)] == Decimal(
                exp_inv
            )
        assert calls == 3
        assert sleeps == []
        assert resolved == [
            ("cap-selector", "failed"),
            ("cap-422", "failed"),
            ("cap-invalid-body", "completed"),
        ]

        # 2. Legacy reserve=None tracked_call: transport_error, invalid_response, and CancelledError
        #    all have uncertain receipt (status_code=None) and MUST keep successful_urls debited.
        single_attempt = TinyfishAdapter(
            client,
            runner=ResilientRunner(client, max_attempts=1, sleeper=_sleep),
            api_key=SecretStr("tinyfish-test-secret"),
        )
        for attempt_id, fail_mode, expected_code, expected_daily in (
            ("uncertain-timeout", "timeout", "transport_error", Decimal("998")),
            ("uncertain-invalid", "invalid_response", "invalid_response", Decimal("997")),
        ):
            mode = fail_mode
            with pytest.raises(ProviderOperationError) as raised:
                await tracked_call(
                    None,
                    single_attempt,
                    lambda a: a.fetch(req),
                    operation=UsageOperation.FETCH,
                    attribution=attribution,
                    limits=svc,
                    context=_ctx(attempt_id),
                )
            assert (raised.value.error.code, raised.value.error.status_code) == (
                expected_code,
                None,
            )
            assert (await _remaining())[
                (TINYFISH_FETCH_DAILY_BUCKET_ID, RateWindowName.DAY)
            ] == expected_daily

        mode = "cancel"
        in_flight.clear()
        task = asyncio.create_task(
            tracked_call(
                None,
                single_attempt,
                lambda a: a.fetch(req),
                operation=UsageOperation.FETCH,
                attribution=attribution,
                limits=svc,
                context=_ctx("uncertain-cancel"),
            )
        )
        await in_flight.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert (await _remaining())[
            (TINYFISH_FETCH_DAILY_BUCKET_ID, RateWindowName.DAY)
        ] == Decimal("996")
