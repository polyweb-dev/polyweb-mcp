"""Unit tests for ScrapeCreators routing eligibility, deadlines, failover, and concurrency."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock
from uuid import uuid4

import httpx
import pytest
from pydantic import AnyHttpUrl, SecretStr, ValidationError

from polyweb.adapters.scrapecreators import ScrapeCreatorsAdapter
from polyweb.configuration.config import (
    SCRAPECREATORS_DEFAULT_MAX_CONCURRENCY,
    SCRAPECREATORS_MAX_CONCURRENCY_CEILING,
    Settings,
)
from polyweb.infrastructure.resilience import ProviderOperationError
from polyweb.infrastructure.trace_payloads import _request_could_route_to_scrapecreators
from polyweb.mcp.tool_errors import McpToolError, tool_error
from polyweb.models.contracts import (
    FetchRequest,
    HealthStatus,
    ProviderCapabilities,
    ProviderError,
    RoutingMode,
    RoutingPreference,
    SearchRequest,
    UsageOperation,
)
from polyweb.models.credentials import CredentialOperation
from polyweb.models.execution_failures import (
    ExecutionAuthorityUnavailable,
    ExecutionQueueExpired,
    ExecutionQueueSaturated,
    ExecutionRequestInvalid,
)
from polyweb.models.provider_limits import LimitDeniedError
from polyweb.models.provider_options import (
    FetchProviderOptions,
    ScrapeCreatorsFetchOptions,
    ScrapeCreatorsSearchOptions,
    SearchProviderOptions,
)
from polyweb.persistence.storage import SQLiteRepository
from polyweb.services.execution_authority import ExecutionAuthority, QueuePolicy
from polyweb.services.routing import select_route
from polyweb.services.scrapecreators_routing import (
    provider_eligible_for_request,
    scrapecreators_deadline_spec,
    scrapecreators_failover_action,
    scrapecreators_leg_deadline,
    scrapecreators_locks_provider,
    scrapecreators_mcp_timeout_seconds,
    scrapecreators_route_compatible,
    validate_scrapecreators_routing,
)

_KEY = "sc_test_unit_routing_000000000001"


@pytest.mark.parametrize(
    ("request_obj", "expected_sc", "expected_other", "expected_locked"),
    [
        (FetchRequest(url=AnyHttpUrl("https://example.com/blog")), False, True, False),
        (FetchRequest(url=AnyHttpUrl("https://x.com/acme")), True, True, False),
        (FetchRequest(url=AnyHttpUrl("https://www.instagram.com/p/ABC123/")), True, True, False),
        (
            FetchRequest(
                url=AnyHttpUrl("https://x.com/acme"),
                zero_data_retention=True,
            ),
            False,
            True,
            False,
        ),
        (
            FetchRequest(
                url=AnyHttpUrl("https://x.com/acme"),
                pdf_pages=2,
            ),
            False,
            True,
            False,
        ),
        (
            FetchRequest(
                url=AnyHttpUrl("https://www.instagram.com/p/ABC123/"),
                provider_options=FetchProviderOptions(
                    scrapecreators=ScrapeCreatorsFetchOptions(cache_max_age="7d")
                ),
            ),
            True,
            True,
            False,
        ),
        (
            FetchRequest(
                url=AnyHttpUrl("https://www.instagram.com/p/ABC123/"),
                provider_options=FetchProviderOptions(
                    scrapecreators=ScrapeCreatorsFetchOptions(resource="comments")
                ),
            ),
            True,
            False,
            True,
        ),
        (
            FetchRequest(
                url=AnyHttpUrl("https://www.youtube.com/watch?v=dQw4w9WgXcQ"),
                provider_options=FetchProviderOptions(
                    scrapecreators=ScrapeCreatorsFetchOptions(resource="transcript")
                ),
            ),
            True,
            False,
            True,
        ),
        (SearchRequest(query="rust async"), True, True, False),
        (SearchRequest(query="rust async", country_code="US"), True, True, False),
        (SearchRequest(query="rust async", language="en"), False, True, False),
        (SearchRequest(query="rust async", mode="turbo"), False, True, False),
        (SearchRequest(query="rust async", domains=("rust-lang.org",)), False, True, False),
        (SearchRequest(query="rust async", extra_bundles=1), False, True, False),
        (
            SearchRequest(
                query="rust",
                provider_options=SearchProviderOptions(
                    scrapecreators=ScrapeCreatorsSearchOptions(platform="google")
                ),
            ),
            True,
            True,
            False,
        ),
        (
            SearchRequest(
                query="rust",
                provider_options=SearchProviderOptions(
                    scrapecreators=ScrapeCreatorsSearchOptions(platform="linkedin", resource="jobs")
                ),
            ),
            True,
            False,
            True,
        ),
        (
            SearchRequest(
                query="rust",
                provider_options=SearchProviderOptions(
                    scrapecreators=ScrapeCreatorsSearchOptions(platform="google", cursor="2")
                ),
            ),
            True,
            False,
            True,
        ),
        (
            SearchRequest(
                query="rust",
                provider_options=SearchProviderOptions(
                    scrapecreators=ScrapeCreatorsSearchOptions(
                        platform="google", date_posted="last-week"
                    )
                ),
            ),
            True,
            False,
            True,
        ),
    ],
)
def test_route_eligibility_and_explicit_semantic_locking(
    request_obj: SearchRequest | FetchRequest,
    expected_sc: bool,
    expected_other: bool,
    expected_locked: bool,
) -> None:
    assert scrapecreators_locks_provider(request_obj) is expected_locked
    assert provider_eligible_for_request("scrapecreators", request_obj) is expected_sc
    assert provider_eligible_for_request("firecrawl", request_obj) is expected_other


def test_auto_never_selects_paid_multiplier_without_explicit_options(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from polyweb.adapters._scrapecreators_fetch_dispatch import build_scrapecreators_fetch_request

    req = FetchRequest(url=AnyHttpUrl("https://www.instagram.com/p/ABC123/"))
    real_wire = build_scrapecreators_fetch_request(req)
    fake_expensive = type(real_wire)(**{**real_wire.__dict__, "max_credits": 10})
    monkeypatch.setattr(
        "polyweb.services.scrapecreators_routing.build_scrapecreators_fetch_request",
        lambda _r: fake_expensive,
    )
    ok, reason = scrapecreators_route_compatible(req)
    assert ok is False
    assert reason is not None and "multiplier" in reason


def test_validate_routing_rejects_incompatible_pins_and_select_route_filters() -> None:
    bad_url_pin = FetchRequest(
        url=AnyHttpUrl("https://example.com/nope"),
        routing=RoutingPreference(mode=RoutingMode.REQUIRE, providers=("scrapecreators",)),
    )
    with pytest.raises(ExecutionRequestInvalid):
        validate_scrapecreators_routing(bad_url_pin, UsageOperation.FETCH)

    bad_search_pin = SearchRequest(
        query="rust",
        mode="turbo",
        routing=RoutingPreference(mode=RoutingMode.REQUIRE, providers=("scrapecreators",)),
    )
    with pytest.raises(ExecutionRequestInvalid):
        validate_scrapecreators_routing(bad_search_pin, UsageOperation.SEARCH)

    contradictory = SearchRequest(
        query="rust",
        routing=RoutingPreference(mode=RoutingMode.REQUIRE, providers=("exa",)),
        provider_options=SearchProviderOptions(
            scrapecreators=ScrapeCreatorsSearchOptions(platform="linkedin", resource="jobs")
        ),
    )
    with pytest.raises(ExecutionRequestInvalid):
        validate_scrapecreators_routing(contradictory, UsageOperation.SEARCH)

    contradictory_fanout = SearchRequest(
        query="rust",
        fanout=True,
        routing=RoutingPreference(mode=RoutingMode.FANOUT, providers=("exa",)),
        provider_options=SearchProviderOptions(
            scrapecreators=ScrapeCreatorsSearchOptions(platform="google", cursor="2")
        ),
    )
    with pytest.raises(ExecutionRequestInvalid):
        validate_scrapecreators_routing(contradictory_fanout, UsageOperation.SEARCH)

    # Pure select_route filters incompatible routes before ranking
    sc_stub = MagicMock()
    sc_stub.name = "scrapecreators"
    sc_stub.capabilities = ProviderCapabilities(search=True, fetch=True)
    fc_stub = MagicMock()
    fc_stub.name = "firecrawl"
    fc_stub.capabilities = ProviderCapabilities(search=True, fetch=True)

    generic_fetch = select_route(
        FetchRequest(url=AnyHttpUrl("https://example.com/article")),
        [sc_stub, fc_stub],
        {},
        {},
    )
    assert [c.adapter.name for c in generic_fetch] == ["firecrawl"]

    comments_fetch = select_route(
        FetchRequest(
            url=AnyHttpUrl("https://www.instagram.com/p/ABC123/"),
            routing=RoutingPreference(
                mode=RoutingMode.PREFER, providers=("scrapecreators",), allow_fallback=True
            ),
            provider_options=FetchProviderOptions(
                scrapecreators=ScrapeCreatorsFetchOptions(resource="comments")
            ),
        ),
        [fc_stub, sc_stub],
        {},
        {},
    )
    assert [c.adapter.name for c in comments_fetch] == ["scrapecreators"]

    # PR #376 nit: RoutingMode.FANOUT without fanout=True still marks ScrapeCreators eligible
    fanout_mode_req = SearchRequest(
        query="fanout mode",
        routing=RoutingPreference(mode=RoutingMode.FANOUT),
    )
    assert _request_could_route_to_scrapecreators(fanout_mode_req) is True


def test_deadlines_mcp_timeout_and_settings_concurrency_bounds() -> None:
    std_search = SearchRequest(
        query="standard",
        routing=RoutingPreference(mode=RoutingMode.REQUIRE, providers=("scrapecreators",)),
    )
    std_spec = scrapecreators_deadline_spec(std_search)
    assert std_spec is not None
    assert (std_spec.provider_timeout_seconds, std_spec.outer_budget_seconds) == (35, 45)

    transcript_fetch = FetchRequest(
        url=AnyHttpUrl("https://www.youtube.com/watch?v=dQw4w9WgXcQ"),
        routing=RoutingPreference(mode=RoutingMode.REQUIRE, providers=("scrapecreators",)),
        provider_options=FetchProviderOptions(
            scrapecreators=ScrapeCreatorsFetchOptions(resource="transcript")
        ),
    )
    tr_spec = scrapecreators_deadline_spec(transcript_fetch)
    assert tr_spec is not None
    assert (tr_spec.provider_timeout_seconds, tr_spec.outer_budget_seconds) == (90, 100)

    # Clamps wide REST server budget to 45s / 100s, NEVER extends shorter caller deadlines
    assert scrapecreators_leg_deadline(std_search, 400.0, 100.0) == 145.0
    assert scrapecreators_leg_deadline(std_search, 110.0, 100.0) == 110.0
    assert scrapecreators_leg_deadline(transcript_fetch, 400.0, 100.0) == 200.0
    assert scrapecreators_leg_deadline(transcript_fetch, 125.0, 100.0) == 125.0

    # MCP default timeout gives 45s/100s for ScrapeCreators, 30s for others, never extends overrides
    defaults = Settings(_env_file=None)
    assert defaults.scrapecreators_max_concurrency == SCRAPECREATORS_DEFAULT_MAX_CONCURRENCY == 16
    assert scrapecreators_mcp_timeout_seconds(std_search, defaults) == 45.0
    assert scrapecreators_mcp_timeout_seconds(transcript_fetch, defaults) == 100.0
    other_req = SearchRequest(
        query="other", routing=RoutingPreference(mode=RoutingMode.REQUIRE, providers=("exa",))
    )
    assert scrapecreators_mcp_timeout_seconds(other_req, defaults, scrapecreators_enabled=True) == (
        30.0
    )
    auto_req = SearchRequest(query="auto")
    assert scrapecreators_mcp_timeout_seconds(auto_req, defaults, scrapecreators_enabled=False) == (
        30.0
    )
    assert scrapecreators_mcp_timeout_seconds(auto_req, defaults, scrapecreators_enabled=True) == (
        45.0
    )
    tight = Settings(_env_file=None, execution_forward_timeout_seconds=12.0)
    assert scrapecreators_mcp_timeout_seconds(std_search, tight) == 12.0
    assert scrapecreators_mcp_timeout_seconds(transcript_fetch, tight) == 12.0
    explicit_30 = Settings(_env_file=None, execution_forward_timeout_seconds=30.0)
    assert scrapecreators_mcp_timeout_seconds(transcript_fetch, explicit_30) == 30.0

    # Settings enforces 1..499 ceiling for scrapecreators_max_concurrency
    assert (
        Settings(
            _env_file=None, scrapecreators_max_concurrency=SCRAPECREATORS_MAX_CONCURRENCY_CEILING
        ).scrapecreators_max_concurrency
        == 499
    )
    for invalid in (0, -1, 500, 1000):
        with pytest.raises(ValidationError):
            Settings(_env_file=None, scrapecreators_max_concurrency=invalid)


@pytest.mark.parametrize(
    ("error", "expected_action"),
    [
        (
            ProviderOperationError(
                ProviderError(
                    provider="scrapecreators",
                    code="timeout_error",
                    message="timed out",
                    details={"scope": "transport", "dispatch_phase": "post_send"},
                )
            ),
            "stop",
        ),
        (
            ProviderOperationError(
                ProviderError(
                    provider="scrapecreators",
                    code="invalid_response",
                    message="bad 2xx",
                    status_code=200,
                    details={"scope": "upstream", "charged_document": True},
                )
            ),
            "stop",
        ),
        (
            ProviderOperationError(
                ProviderError(
                    provider="scrapecreators",
                    code="invalid_response",
                    message="gap",
                    status_code=200,
                    details={"scope": "upstream", "billing_gap": "missing"},
                )
            ),
            "stop",
        ),
        (
            ProviderOperationError(
                ProviderError(
                    provider="scrapecreators",
                    code="not_found",
                    message="missing",
                    status_code=404,
                    details={"scope": "resource"},
                )
            ),
            "stop",
        ),
        (
            ProviderOperationError(
                ProviderError(
                    provider="scrapecreators",
                    code="bad_request",
                    message="invalid",
                    status_code=400,
                    details={"scope": "request", "invalid_request": True},
                )
            ),
            "stop",
        ),
        (
            ProviderOperationError(
                ProviderError(
                    provider="scrapecreators",
                    code="http_error",
                    message="gw timeout",
                    status_code=504,
                    details={"scope": "upstream"},
                )
            ),
            "stop",
        ),
        (
            ProviderOperationError(
                ProviderError(
                    provider="scrapecreators",
                    code="api_key_credit_limit_exceeded",
                    message="key limit",
                    status_code=402,
                    details={"scope": "key"},
                )
            ),
            "skip_credential",
        ),
        (
            ProviderOperationError(
                ProviderError(
                    provider="scrapecreators",
                    code="invalid_api_key",
                    message="bad key",
                    status_code=401,
                    details={"scope": "credential"},
                )
            ),
            "skip_credential",
        ),
        (
            ProviderOperationError(
                ProviderError(
                    provider="scrapecreators",
                    code="quota_exhausted",
                    message="team empty",
                    status_code=402,
                    details={"scope": "team"},
                )
            ),
            "skip_pool",
        ),
        (
            ProviderOperationError(
                ProviderError(
                    provider="scrapecreators",
                    code="quota_exhausted",
                    message="unknown 402",
                    status_code=402,
                    details={"scope": "unknown"},
                )
            ),
            "skip_pool",
        ),
        (
            ProviderOperationError(
                ProviderError(
                    provider="scrapecreators",
                    code="rate_limited",
                    message="429",
                    status_code=429,
                    details={"scope": "rate_limit", "retry_after_seconds": 5},
                )
            ),
            "skip_pool",
        ),
        (
            ProviderOperationError(
                ProviderError(
                    provider="scrapecreators",
                    code="http_error",
                    message="503",
                    retryable=True,
                    status_code=503,
                    details={"scope": "upstream"},
                )
            ),
            "skip_provider",
        ),
        (
            ProviderOperationError(
                ProviderError(
                    provider="scrapecreators",
                    code="network_error",
                    message="connect",
                    details={"scope": "transport", "dispatch_phase": "pre_send"},
                )
            ),
            "skip_provider",
        ),
        (
            LimitDeniedError(
                ProviderError(
                    provider="scrapecreators",
                    code="policy_denied",
                    message="blocked",
                    status_code=403,
                ),
                refusal="funds",
                reasons=["multi_credit_disabled"],
            ),
            "stop",
        ),
        (
            LimitDeniedError(
                ProviderError(
                    provider="scrapecreators",
                    code="budget_exhausted",
                    message="team empty",
                    status_code=402,
                ),
                refusal="funds",
                reasons=["funds_exhausted"],
            ),
            "skip_pool",
        ),
        (
            ProviderOperationError(
                ProviderError(
                    provider="exa",
                    code="timeout_error",
                    message="exa timeout",
                    details={"dispatch_phase": "post_send"},
                )
            ),
            "allow",
        ),
    ],
)
def test_failover_action_respects_scope_and_send_certainty(
    error: Exception, expected_action: str
) -> None:
    assert scrapecreators_failover_action(error) == expected_action


async def test_authority_provider_wide_concurrency_caps_cancellation_and_close(
    tmp_path: Path,
) -> None:
    repo = await SQLiteRepository.open(tmp_path / "auth-sc-cap.db")
    clock = [100.0]
    try:
        default_auth = ExecutionAuthority(repo, monotonic=lambda: clock[0])
        assert default_auth.provider_cap("scrapecreators") == 16
        assert default_auth.provider_cap("exa") is None
        clamped = ExecutionAuthority(
            repo, monotonic=lambda: clock[0], provider_max_concurrency={"scrapecreators": 900}
        )
        assert clamped.provider_cap("scrapecreators") == 499
        await default_auth.aclose()
        await clamped.aclose()

        # Cap = 2 shared across two pools + provider_slot (unpooled/probe/sync)
        auth = ExecutionAuthority(
            repo,
            monotonic=lambda: clock[0],
            default_max_wait_ms=5_000,
            default_max_requests=2,
            provider_max_concurrency={"scrapecreators": 2},
        )
        pool_a, pool_b = uuid4(), uuid4()
        proj_a, proj_b = uuid4(), uuid4()
        in_flight = 0
        max_in_flight = 0
        release_a = asyncio.Event()
        entered_a = asyncio.Event()

        def _policy(proj: Any) -> QueuePolicy:
            return QueuePolicy(
                provider="scrapecreators",
                project_id=proj,
                operation=CredentialOperation.SEARCH,
                weight=1,
                base_rate=10,
                rate_window_seconds=60,
                max_rate=10,
                borrow_enabled=False,
                best_effort=False,
                max_concurrency=10,
                max_queued_requests=10,
                max_queued_bytes=100_000,
                max_queue_wait_ms=5_000,
                pool_max_concurrency=50,
                pool_max_queued_requests=10,
            )

        async def _hold_pool(grant: Any) -> str:
            nonlocal in_flight, max_in_flight
            grant.started.set()
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
            entered_a.set()
            try:
                await release_a.wait()
                return "pool-ok"
            finally:
                in_flight -= 1
                grant.finish()

        t_pool = asyncio.create_task(
            auth.submit(
                pool_id=pool_a,
                operation=CredentialOperation.SEARCH,
                policy=_policy(proj_a),
                attempt=_hold_pool,
            )
        )
        await entered_a.wait()
        assert auth.provider_inflight("scrapecreators") == 1

        # Second slot taken by a probe/sync provider_slot
        slot_grant = await auth.acquire_provider_slot("scrapecreators")
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        assert auth.provider_inflight("scrapecreators") == 2

        # Third caller (different pool B) AND fourth caller (provider_slot) MUST queue
        pool_b_started = asyncio.Event()

        async def _run_pool_b(grant: Any) -> str:
            nonlocal in_flight, max_in_flight
            grant.started.set()
            pool_b_started.set()
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
            try:
                return "pool-b-ok"
            finally:
                in_flight -= 1
                grant.finish()

        t_pool_b = asyncio.create_task(
            auth.submit(
                pool_id=pool_b,
                operation=CredentialOperation.SEARCH,
                policy=_policy(proj_b),
                attempt=_run_pool_b,
            )
        )
        t_waiter = asyncio.create_task(auth.acquire_provider_slot("scrapecreators", deadline=105.0))
        await asyncio.sleep(0.02)
        assert not pool_b_started.is_set()
        assert not t_waiter.done()

        # Saturation bound (default_max_requests=2): 3rd waiter refuses immediately
        with pytest.raises(ExecutionQueueSaturated):
            await auth.acquire_provider_slot("scrapecreators", deadline=105.0)

        # Cancelling a queued waiter cleans up its budget entry and never leaks a slot
        t_waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t_waiter

        # Unrelated provider (exa) is NOT blocked by ScrapeCreators cap
        async with auth.provider_slot("exa") as exa_grant:
            assert exa_grant.base is True

        # Releasing the held slots wakes Pool B cleanly and returns inflight to 0
        in_flight -= 1
        slot_grant.finish()
        release_a.set()
        assert await t_pool == "pool-ok"
        assert await t_pool_b == "pool-b-ok"
        assert max_in_flight == 2
        assert auth.provider_inflight("scrapecreators") == 0

        # BaseException inside provider_slot releases cleanly
        with pytest.raises(BaseException, match="boom"):
            async with auth.provider_slot("scrapecreators"):
                assert auth.provider_inflight("scrapecreators") == 1
                raise KeyboardInterrupt("boom")
        assert auth.provider_inflight("scrapecreators") == 0

        # not_before honors Retry-After on fake clock and deadline expiry refuses cleanly
        with pytest.raises(ExecutionQueueExpired):
            await auth.acquire_provider_slot("scrapecreators", deadline=99.0)

        # Closing fails pending waiters cleanly
        g1 = await auth.acquire_provider_slot("scrapecreators")
        g2 = await auth.acquire_provider_slot("scrapecreators")
        pending = asyncio.create_task(auth.acquire_provider_slot("scrapecreators"))
        await asyncio.sleep(0.02)
        await auth.aclose()
        with pytest.raises(ExecutionAuthorityUnavailable):
            await pending
        g1.finish()
        g2.finish()
    finally:
        await repo.close()


async def test_scrapecreators_health_probe_and_mcp_bad_request_parity() -> None:
    now = datetime(2026, 12, 22, 12, 0, 0, tzinfo=UTC)
    responses = [
        httpx.Response(
            200,
            headers={"content-type": "text/plain; charset=utf-8"},
            content=b'{"success": true, "creditCount": 999, "message": "999 remaining"}',
        ),
        httpx.Response(401, json={"success": False, "error": "unauthorized"}),
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/account/credit-balance"
        assert request.headers["x-api-key"] == _KEY
        return responses.pop(0)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        adapter = ScrapeCreatorsAdapter(client, api_key=SecretStr(_KEY), clock=lambda: now)
        ok = await adapter.health()
        assert ok.status is HealthStatus.HEALTHY
        assert ok.message is None
        assert adapter.sync_generation == 0  # health probe does not mutate sync generation

        bad = await adapter.health()
        assert bad.status is HealthStatus.UNAVAILABLE
        assert bad.message is not None and _KEY not in bad.message and "999" not in bad.message

    # Local MCP maps bad_request / 400 / 422 ProviderOperationError to request_rejected
    err = ProviderOperationError(
        ProviderError(
            provider="scrapecreators",
            code="bad_request",
            message="invalid params",
            status_code=400,
            details={"scope": "request", "invalid_request": True},
        )
    )
    projected = tool_error(err)
    assert isinstance(projected, McpToolError)
    payload = json.loads(str(projected))
    assert payload["code"] == "request_rejected"
    assert payload["provider"] == "scrapecreators"
    assert payload["retryable"] is False
    assert payload["billed"] is False
