"""End to end: the real Polyweb Tinyfish adapter against a live mock server.

The mock runs under uvicorn on a free loopback port and Polyweb's startup
interception reroutes both ``https://api.search.tinyfish.ai`` and
``https://api.fetch.tinyfish.ai`` to it; the mock tells them apart by the
preserved ``Host``. Each fault must surface with the classification that
Polyweb's ``tests/unit/adapters/test_tinyfish.py`` asserts for real payloads:
400/422 ``bad_request``, 401 ``invalid_api_key``, 402 ``quota_exhausted``,
403 ``forbidden``, 429 ``rate_limited``, a 429 whose ``details.reason`` is
``free_allowance_exhausted`` (the documented answer when wallet spending is
off) ``quota_exhausted`` and not retried, other statuses ``http_error``
(retryable only for 500/502/503/504), and per-URL fetch errors inside an HTTP
200 mapped by their ``error`` code.
"""

import json
import time
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx
import pytest
from polyweb.adapters.tinyfish import TinyfishAdapter
from polyweb.infrastructure.dates import parse_http_date
from polyweb.infrastructure.http import create_async_client
from polyweb.infrastructure.resilience import ProviderOperationError, ResilientRunner
from polyweb.models.contracts import FetchRequest, ProviderError, SearchRequest
from pydantic import SecretStr

from polyweb_provider_mock.faults import FaultKind, FaultParams, FaultSpec
from polyweb_provider_mock.store import MockStore
from polyweb_provider_mock.windows import WindowSpec
from tests._support.live_server import LiveMock, polyweb_settings

MOCK_RANDOM_SEED = 11
_PROJECT = UUID("00000000-0000-4000-8000-0000000000aa")
_URL = "https://docs.python.org/3/library/json.html"
_RECORDINGS = Path(__file__).resolve().parents[1] / "contract" / "recordings" / "tinyfish"


@pytest.fixture
def key(store: MockStore) -> str:
    return next(item.key for item in store.keys("tinyfish") if item.label == "default")


class _Adapters:
    def __init__(self, origin: str) -> None:
        self.origin = origin
        self.clients: list[httpx.AsyncClient] = []
        self.delays: list[float] = []

    async def _sleep(self, delay: float) -> None:
        self.delays.append(delay)

    def __call__(self, key: str, *, attempts: int = 1) -> TinyfishAdapter:
        client = create_async_client(polyweb_settings(self.origin))
        self.clients.append(client)
        runner = ResilientRunner(client, max_attempts=attempts, sleeper=self._sleep)
        return TinyfishAdapter(client, api_key=SecretStr(key), runner=runner)


@pytest.fixture
async def adapters(mock_server: LiveMock) -> AsyncIterator[_Adapters]:
    factory = _Adapters(mock_server[0])
    yield factory
    for client in factory.clients:
        await client.aclose()


def _search(query: str = "polyweb mock", limit: int = 3) -> SearchRequest:
    return SearchRequest(project_id=_PROJECT, query=query, limit=limit)


async def _error(call: object) -> ProviderOperationError:
    with pytest.raises(ProviderOperationError) as raised:
        await call
    return raised.value


async def test_search_and_fetch_succeed_on_their_hosts(
    store: MockStore, key: str, adapters: _Adapters
) -> None:
    adapter = adapters(key)

    search = await adapter.search(_search())
    fetch = await adapter.fetch(FetchRequest(project_id=_PROJECT, url=_URL))

    assert len(search.results) == 3
    assert search.results[0].metadata["position"] == 1
    assert search.usage is not None and search.usage.units == 1
    assert fetch.document.content.startswith("# ")
    assert fetch.document.metadata["format"] == "markdown"
    logged = store.log_tail("tinyfish")
    assert [(e.operation, e.method, e.path, e.status) for e in logged] == [
        ("search", "GET", "/", 200),
        ("fetch", "POST", "/", 200),
    ]
    assert [e.request_summary["headers"]["host"] for e in logged] == [
        "api.search.tinyfish.ai",
        "api.fetch.tinyfish.ai",
    ]
    assert logged[0].request_summary["headers"]["x-api-key"] == "<redacted>"
    assert [entry.units for entry in store.ledger("tinyfish")] == [1, 1]


@pytest.mark.parametrize(
    ("url", "code", "status", "retryable"),
    [
        ("https://timeout.example.org/a", "timeout", 504, True),
        ("https://blocked.example.org/a", "bot_blocked", 403, False),
        ("https://login.example.org/a", "bot_blocked", 403, False),
        ("https://empty.example.org/a", "fetch_failed", 404, False),
        ("https://unreachable.example.org/a", "transport_error", 502, True),
        ("https://site.invalid/a", "bad_request", 400, False),
        ("http://127.0.0.1/", "bad_request", 400, False),
        ("https://missing.example.org/a", "not_found", 404, False),
        ("https://status-503.example.org/a", "http_error", 503, True),
    ],
)
async def test_per_url_fetch_errors(
    store: MockStore,
    key: str,
    adapters: _Adapters,
    url: str,
    code: str,
    status: int,
    retryable: bool,
) -> None:
    error = (await _error(adapters(key).fetch(FetchRequest(url=url)))).error

    assert (error.code, error.status_code, error.retryable) == (code, status, retryable)
    assert store.log_tail("tinyfish")[-1].status == 200


async def test_minute_limit_is_rate_limited_and_retried(
    store: MockStore, key: str, adapters: _Adapters, monkeypatch: pytest.MonkeyPatch
) -> None:
    frozen = datetime(2026, 11, 17, 12, 0, 15, tzinfo=UTC)
    monkeypatch.setattr(store, "now", lambda: frozen)
    account = store.account("tinyfish").id
    store.count_window(WindowSpec(f"tinyfish:{account}:search:minute", 30, 60, aligned=True), 30)

    error = (await _error(adapters(key, attempts=2).search(_search()))).error

    assert (error.code, error.status_code, error.retryable) == ("rate_limited", 429, True)
    assert [e.status for e in store.log_tail("tinyfish")] == [429, 429]
    assert adapters.delays[0] == 45.0


async def test_rate_limit_fault_is_retried_with_retry_after(
    store: MockStore, key: str, adapters: _Adapters
) -> None:
    store.add_fault(
        FaultSpec(
            provider="tinyfish",
            operation="fetch",
            kind=FaultKind.RATE_LIMIT,
            params=FaultParams(retry_after=2),
            count=1,
        )
    )

    fetch = await adapters(key, attempts=3).fetch(FetchRequest(url=_URL))

    assert fetch.document.content
    assert adapters.delays[:1] == [2.0]
    assert [e.status for e in store.log_tail("tinyfish")] == [429, 200]


@pytest.mark.parametrize(
    ("status", "retryable"), [(500, True), (502, True), (503, True), (504, True), (501, False)]
)
async def test_server_errors(
    store: MockStore, key: str, adapters: _Adapters, status: int, retryable: bool
) -> None:
    store.add_fault(
        FaultSpec(provider="tinyfish", kind=FaultKind.HTTP_ERROR, params=FaultParams(status=status))
    )
    error = (await _error(adapters(key).search(_search()))).error

    assert (error.code, error.status_code, error.retryable) == ("http_error", status, retryable)


def _use_fetch_allowance(store: MockStore) -> None:
    account = store.account("tinyfish").id
    store.count_window(WindowSpec(f"tinyfish:{account}:fetch:day", 1000, 86400, aligned=True), 1000)


@pytest.mark.parametrize("how", ["credits", "allowance", "fault"])
async def test_exhaustion_is_terminal_quota_exhausted(
    store: MockStore, key: str, adapters: _Adapters, how: str
) -> None:
    if how == "credits":
        store.set_credits("tinyfish", Decimal(0))
    elif how == "allowance":
        # Wallet spending on with an empty wallet: the documented 402.
        store.set_account_attributes("tinyfish", {"wallet_spending": True})
        _use_fetch_allowance(store)
    else:
        store.add_fault(
            FaultSpec(
                provider="tinyfish",
                kind=FaultKind.QUOTA_EXHAUSTED,
                params=FaultParams(scope="wallet"),
            )
        )

    error = (await _error(adapters(key, attempts=3).fetch(FetchRequest(url=_URL)))).error

    assert (error.code, error.status_code, error.retryable) == ("quota_exhausted", 402, False)
    assert len(store.log_tail("tinyfish")) == 1


@pytest.mark.parametrize("how", ["allowance", "fault"])
async def test_free_allowance_429_is_terminal_quota_exhausted(
    store: MockStore, key: str, adapters: _Adapters, how: str
) -> None:
    if how == "allowance":
        _use_fetch_allowance(store)
    else:
        store.add_fault(FaultSpec(provider="tinyfish", kind=FaultKind.QUOTA_EXHAUSTED))

    error = (await _error(adapters(key, attempts=3).fetch(FetchRequest(url=_URL)))).error

    assert (error.code, error.status_code, error.retryable) == ("quota_exhausted", 429, False)
    assert error.details.get("reason") == "free_allowance_exhausted"
    reset_at = datetime.fromisoformat(str(error.details["reset_at"]))
    assert (reset_at.hour, reset_at.minute, reset_at.second, reset_at.tzinfo) == (0, 0, 0, UTC)
    assert reset_at > datetime.now(UTC)
    assert len(store.log_tail("tinyfish")) == 1
    assert adapters.delays == []


async def test_invalid_and_revoked_keys(store: MockStore, key: str, adapters: _Adapters) -> None:
    unknown = (await _error(adapters("not-a-tinyfish-key").search(_search()))).error
    assert (unknown.code, unknown.status_code, unknown.retryable) == ("invalid_api_key", 401, False)

    store.set_key_status("tinyfish", "default", "revoked")
    revoked = (await _error(adapters(key).fetch(FetchRequest(url=_URL)))).error
    assert (revoked.code, revoked.status_code, revoked.retryable) == ("invalid_api_key", 401, False)


async def test_auth_invalid_fault(store: MockStore, key: str, adapters: _Adapters) -> None:
    store.add_fault(FaultSpec(provider="tinyfish", kind=FaultKind.AUTH_INVALID))
    error = (await _error(adapters(key).fetch(FetchRequest(url=_URL)))).error
    assert (error.code, error.status_code) == ("invalid_api_key", 401)


async def test_latency_fault_delays_the_call(
    store: MockStore, key: str, adapters: _Adapters
) -> None:
    adapter = adapters(key)
    await adapter.search(_search())
    store.set_latency("tinyfish", 400, 0)

    started = time.perf_counter()
    await adapter.search(_search())

    assert time.perf_counter() - started >= 0.4


@pytest.mark.parametrize(
    "fault",
    [
        FaultSpec(provider="tinyfish", kind=FaultKind.TIMEOUT, params=FaultParams(seconds=4)),
        FaultSpec(provider="tinyfish", kind=FaultKind.CONNECTION_DROP),
    ],
)
async def test_timeout_and_drop_are_transport_errors(
    store: MockStore, key: str, adapters: _Adapters, fault: FaultSpec
) -> None:
    store.add_fault(fault)
    error = (await _error(adapters(key).search(_search()))).error
    assert (error.code, error.retryable, error.status_code) == ("transport_error", True, None)


@pytest.mark.parametrize("variant", ["invalid_json", "missing_field", "wrong_content_type"])
async def test_malformed_bodies(
    store: MockStore, key: str, adapters: _Adapters, variant: str
) -> None:
    store.add_fault(
        FaultSpec(
            provider="tinyfish",
            kind=FaultKind.MALFORMED,
            params=FaultParams.model_validate({"variant": variant}),
        )
    )
    adapter = adapters(key)

    if variant == "wrong_content_type":
        # The adapter parses JSON regardless of the content type, as real code would.
        assert len((await adapter.search(_search())).results) == 3
        return
    search = (await _error(adapter.search(_search()))).error
    fetch = (await _error(adapter.fetch(FetchRequest(url=_URL)))).error

    assert (search.code, search.retryable) == ("invalid_response", False)
    assert (fetch.code, fetch.retryable) == ("invalid_response", False)


async def test_search_parses_recorded_and_mock_mixed_dates(
    store: MockStore, key: str, adapters: _Adapters
) -> None:
    adapter = adapters(key)
    captured_dates: list[str | None] = []

    async def capture_date(response: httpx.Response) -> None:
        captured_dates.append(response.headers.get("date"))

    adapters.clients[-1].event_hooks["response"].append(capture_date)

    news = await adapter.search(
        SearchRequest(
            project_id=_PROJECT,
            query="web search api",
            limit=5,
            provider_options={"tinyfish": {"domain_type": "news"}},
        )
    )
    assert len(news.results) == 5
    assert all(r.published_at is not None and r.metadata.get("date") for r in news.results)

    recorded = json.loads((_RECORDINGS / "search__filters.json").read_text(encoding="utf-8"))
    store.save_fixture("tinyfish", "search", "python asyncio", recorded["response_body"])
    captured_dates.clear()
    filtered = await adapter.search(
        SearchRequest(project_id=_PROJECT, query="python asyncio", limit=10)
    )

    assert len(captured_dates) == 1
    captured_date = captured_dates[0]
    assert captured_date is not None
    expected_response_time = parse_http_date(captured_date)
    assert expected_response_time is not None

    assert filtered.results[0].metadata["date"] == "Sep 7, 2026"
    assert filtered.results[0].published_at == datetime(2026, 9, 7, 0, 0, tzinfo=UTC)
    assert filtered.results[1].metadata["date"] == "4 days ago"
    assert filtered.results[1].published_at == expected_response_time - timedelta(days=4)
    assert filtered.results[6].metadata["date"] == "2026-03-20T13:03:48Z"
    assert filtered.results[6].published_at == datetime(2026, 3, 20, 13, 3, 48, tzinfo=UTC)


async def test_fetch_selector_and_forbidden_errors_preserve_diagnostics(
    store: MockStore, key: str, adapters: _Adapters
) -> None:
    adapter = adapters(key)

    async def fetch_err(opts: dict[str, object]) -> ProviderError:
        req = FetchRequest(project_id=_PROJECT, url=_URL, provider_options={"tinyfish": opts})
        return (await _error(adapter.fetch(req))).error

    unmatched = await fetch_err({"include_selectors": [".nav"]})
    assert (unmatched.code, unmatched.status_code, unmatched.retryable) == (
        "selector_not_matched",
        422,
        False,
    )
    assert ".nav" in unmatched.message
    assert unmatched.details == {
        "unmatched_selectors": [".nav"],
        "candidate_selectors": ["main", "article", "#content"],
    }

    bad_selector = await fetch_err({"include_selectors": ["{bad"]})
    assert (bad_selector.code, bad_selector.status_code, bad_selector.retryable) == (
        "bad_request",
        422,
        False,
    )
    assert "unsupported CSS selector ('{bad')" in bad_selector.message

    store.set_account_attributes("tinyfish", {"highlights_beta": False})
    forbidden = await fetch_err({"highlights": {"query": "domain examples", "max_snippets": 2}})
    assert (forbidden.code, forbidden.status_code, forbidden.retryable) == ("forbidden", 403, False)
    assert forbidden.message == "highlights is not enabled for this account"


async def _open_limits_env(tmp_path: Path) -> tuple[Any, Any, UUID]:
    from polyweb.configuration.provider_limits import provider_limit_defaults
    from polyweb.models.projects import DEFAULT_INSTALLATION_ACCOUNT_ID
    from polyweb.models.schema_enums import UpstreamScope
    from polyweb.persistence.pools import UpstreamPoolRepository
    from polyweb.persistence.storage import SQLiteRepository
    from polyweb.services.provider_limits import ProviderLimitsService

    repo = await SQLiteRepository.open(tmp_path / "polyweb-tinyfish.db")
    records = [r for r in provider_limit_defaults() if r.provider == "tinyfish"]
    limits = ProviderLimitsService(repo.limits, records=records)
    await limits.initialize()
    async with repo.session() as session:
        pool = await UpstreamPoolRepository(session).create_pool(
            account_id=DEFAULT_INSTALLATION_ACCOUNT_ID,
            provider_type="tinyfish",
            upstream_scope=UpstreamScope.ACCOUNT,
            pool_key="tinyfish-e2e-org",
            label="tinyfish-e2e-org",
            constraints=[],
        )
        await session.commit()
    return repo, limits, pool.id


def _limit_context(operation: str, pool_id: UUID, attempt_id: str) -> Any:
    from polyweb.models.observability import ActorType
    from polyweb.models.provider_limits import AuthMode, LimitCallContext, LimitOperation

    return LimitCallContext(
        provider="tinyfish",
        operation=LimitOperation(operation),
        auth_mode=AuthMode.KEYED,
        attempt_id=attempt_id,
        requested_at=datetime.now(UTC),
        upstream_pool_id=pool_id,
        actor_type=ActorType.HUMAN,
        actor_id=UUID("00000000-0000-4000-8000-000000000001"),
    )


async def test_org_scoped_limits_shared_across_keys_and_search_daily_allowance(
    store: MockStore, key: str, adapters: _Adapters, tmp_path: Path
) -> None:
    from polyweb.models.contracts import UsageOperation
    from polyweb.models.observability import ActorType, ExecutionAttribution
    from polyweb.models.provider_limits import AuthMode, RateWindowName
    from polyweb.services.monitoring import tracked_call

    secondary = next(item.key for item in store.keys("tinyfish") if item.label == "secondary")
    repo, limits, pool_id = await _open_limits_env(tmp_path)
    attribution = ExecutionAttribution(
        project_id=_PROJECT,
        actor_type=ActorType.HUMAN,
        actor_id=UUID("00000000-0000-4000-8000-000000000001"),
    )
    try:
        # Both keys belong to the same Tinyfish account and share one org pool.
        store.set_account_attributes("tinyfish", {"search_per_minute": 1})
        res = await tracked_call(
            None,
            adapters(key),
            lambda a: a.search(_search("org key 1")),
            operation=UsageOperation.SEARCH,
            attribution=attribution,
            limits=limits,
            context=_limit_context("search", pool_id, "e2e-org-1"),
        )
        assert len(res.results) == 3

        # Secondary key hits the same org 1-minute window in the mock.
        err = (
            await _error(
                tracked_call(
                    None,
                    adapters(secondary),
                    lambda a: a.search(_search("org key 2")),
                    operation=UsageOperation.SEARCH,
                    attribution=attribution,
                    limits=limits,
                    context=_limit_context("search", pool_id, "e2e-org-2"),
                )
            )
        ).error
        assert (err.code, err.status_code) == ("rate_limited", 429)
        assert isinstance(err.details.get("retry_after_seconds"), int)

        # Exhausting the 12,000/day search allowance in the mock surfaces terminal quota_exhausted.
        store.set_account_attributes("tinyfish", {"search_per_minute": 30})
        account = store.account("tinyfish").id
        store.count_window(
            WindowSpec(f"tinyfish:{account}:search:day", 12_000, 86400, aligned=True), 12_000
        )
        adapter = adapters(key)
        daily_err = (await _error(adapter.search(_search("over daily")))).error
        assert (daily_err.code, daily_err.status_code, daily_err.retryable) == (
            "quota_exhausted",
            429,
            False,
        )
        snap = adapter.quota_after_error(429, operation=UsageOperation.SEARCH, error=daily_err)
        assert snap is not None and snap.limit == Decimal("12000")

        details = await limits.rate_limits.window_details(
            "tinyfish", AuthMode.KEYED, datetime.now(UTC), upstream_pool_id=pool_id
        )
        day_search = next(
            w
            for w in details
            if w.bucket_id.startswith("tinyfish:keyed:search:requests")
            and w.window is RateWindowName.DAY
        )
        assert day_search.limit == Decimal("12000")
        assert day_search.remaining == Decimal("11998")
    finally:
        await repo.close()


async def test_fetch_daily_counts_successful_urls_only_and_invalid_limit_is_isolated(
    store: MockStore, key: str, adapters: _Adapters, tmp_path: Path
) -> None:
    from polyweb.configuration.provider_limits import (
        TINYFISH_FETCH_DAILY_BUCKET_ID,
        TINYFISH_INVALID_OR_USAGE_BUCKET_ID,
    )
    from polyweb.models.contracts import UsageOperation
    from polyweb.models.observability import ActorType, ExecutionAttribution
    from polyweb.models.provider_limits import AuthMode, RateWindowName
    from polyweb.services.monitoring import tracked_call

    repo, limits, pool_id = await _open_limits_env(tmp_path)
    attribution = ExecutionAttribution(
        project_id=_PROJECT,
        actor_type=ActorType.HUMAN,
        actor_id=UUID("00000000-0000-4000-8000-000000000001"),
    )
    try:
        # Mock allows 1 successful fetch URL/day and 1 invalid request/minute.
        store.set_account_attributes("tinyfish", {"fetch_daily_free": 1, "invalid_per_minute": 1})
        adapter = adapters(key, attempts=3)

        async def _call_fetch(
            attempt_id: str, url: str = _URL, opts: dict[str, object] | None = None
        ) -> Any:
            req = (
                FetchRequest(project_id=_PROJECT, url=url, provider_options={"tinyfish": opts})
                if opts is not None
                else FetchRequest(project_id=_PROJECT, url=url)
            )
            return await tracked_call(
                None,
                adapter,
                lambda a: a.fetch(req),
                operation=UsageOperation.FETCH,
                attribution=attribution,
                limits=limits,
                context=_limit_context("fetch", pool_id, attempt_id),
            )

        # Failed URLs (blocked, invalid_url, unmatched selector) consume 0 daily fetch units.
        for idx, (url, opts) in enumerate(
            [
                ("https://blocked.example.org/a", None),
                ("https://site.invalid/a", None),
                (_URL, {"include_selectors": [".nav"]}),
            ]
        ):
            await _error(_call_fetch(f"e2e-fail-{idx}", url=url, opts=opts))

        # 1st bad CSS selector -> HTTP 422 (spends 1 invalid_or_usage slot, 0 fetch daily units).
        css_422 = (
            await _error(_call_fetch("e2e-css-1", opts={"include_selectors": ["{bad"]}))
        ).error
        assert (css_422.code, css_422.status_code) == ("bad_request", 422)
        assert css_422.details.get("invalid_request") is True

        # 2nd bad CSS selector -> HTTP 429 invalid_or_usage_limit (non-retryable, isolated).
        css_429 = (
            await _error(_call_fetch("e2e-css-2", opts={"include_selectors": ["{bad"]}))
        ).error
        assert (css_429.code, css_429.status_code, css_429.retryable) == (
            "rate_limited",
            429,
            False,
        )
        assert css_429.details.get("reason") == "invalid_or_usage_limit"
        assert isinstance(css_429.details.get("retry_after_seconds"), int)
        assert adapters.delays == []

        # Before any successful fetch, Polyweb's fetch 1d bucket is still untouched (1000/1000),
        # while invalid_or_usage holds the 429 cooldown (remaining=0) and valid calls stay admitted.
        before_ok = {
            (w.bucket_id.split("#", 1)[0], w.window): w
            for w in await limits.rate_limits.window_details(
                "tinyfish", AuthMode.KEYED, datetime.now(UTC), upstream_pool_id=pool_id
            )
        }
        assert before_ok[(TINYFISH_FETCH_DAILY_BUCKET_ID, RateWindowName.DAY)].remaining == Decimal(
            "1000"
        )
        assert before_ok[
            (TINYFISH_INVALID_OR_USAGE_BUCKET_ID, RateWindowName.MINUTE)
        ].remaining == Decimal("0")

        # Valid search and valid fetch both still succeed immediately with zero backoff sleep!
        ok_search = await tracked_call(
            None,
            adapter,
            lambda a: a.search(_search("valid after invalid 429")),
            operation=UsageOperation.SEARCH,
            attribution=attribution,
            limits=limits,
            context=_limit_context("search", pool_id, "e2e-search-ok"),
        )
        assert len(ok_search.results) == 3
        assert adapters.delays == []

        ok_fetch = await _call_fetch("e2e-fetch-ok")
        assert ok_fetch.document.content.startswith("# ")
        assert adapters.delays == []

        # Now 1 successful URL consumed both the mock's fetch_daily_free=1 and Polyweb's 1d bucket.
        after_ok = {
            (w.bucket_id.split("#", 1)[0], w.window): w
            for w in await limits.rate_limits.window_details(
                "tinyfish", AuthMode.KEYED, datetime.now(UTC), upstream_pool_id=pool_id
            )
        }
        assert after_ok[(TINYFISH_FETCH_DAILY_BUCKET_ID, RateWindowName.DAY)].remaining == Decimal(
            "999"
        )
        exhausted = (await _error(_call_fetch("e2e-fetch-exhausted"))).error
        assert (exhausted.code, exhausted.status_code) == ("quota_exhausted", 429)
    finally:
        await repo.close()
