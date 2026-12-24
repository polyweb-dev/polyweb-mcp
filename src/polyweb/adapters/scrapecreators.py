"""ScrapeCreators provider adapter: Search and Fetch over fixed-host HTTPX.

Dispatches one deterministic, validated wire operation per logical request
against ``https://api.scrapecreators.com`` with ``x-api-key`` authentication,
explicit redirect refusal (``follow_redirects=False``), single-pass boundary
parsing separating outcome/billing/quota observations, and content capture
suppression from the first request (including errors). ``ExecutionService``
owns retries; the default runner executes a single physical attempt.
"""

from __future__ import annotations

import weakref
from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import httpx
from pydantic import SecretStr

from polyweb.adapters._scrapecreators_boundary import (
    SCRAPECREATORS_PROVIDER,
    ScrapeCreatorsBillingObservation,
    ScrapeCreatorsParsedResponse,
    ScrapeCreatorsQuotaObservation,
    assert_fixed_scrapecreators_url,
    build_scrapecreators_usage_and_gap,
    parse_scrapecreators_credit_balance,
    parse_scrapecreators_response,
    payload_billing_details,
    scrapecreators_error,
    scrapecreators_payload_error,
    scrapecreators_redirect_error,
    scrapecreators_transport_error,
    scrapecreators_validation_error,
)
from polyweb.adapters._scrapecreators_fetch_dispatch import build_scrapecreators_fetch_request
from polyweb.adapters._scrapecreators_fetch_normalize import (
    normalize_scrapecreators_fetch_response,
)
from polyweb.adapters._scrapecreators_search_dispatch import build_scrapecreators_search_request
from polyweb.adapters._scrapecreators_search_normalize import (
    normalize_scrapecreators_search_response,
)
from polyweb.adapters._scrapecreators_support import (
    SCRAPECREATORS_API_KEY_HEADER,
    SCRAPECREATORS_BASE_URL,
    ScrapeCreatorsPayloadError,
    ScrapeCreatorsWireRequest,
)
from polyweb.adapters.base import ProviderAdapter
from polyweb.infrastructure.observability import suppress_payload_capture
from polyweb.infrastructure.resilience import ProviderOperationError, ResilientRunner
from polyweb.models.cache import UpstreamCacheObservation
from polyweb.models.contracts import (
    CostEstimate,
    FetchRequest,
    FetchResponse,
    HealthStatus,
    ProviderCapabilities,
    ProviderError,
    ProviderHealth,
    QuotaSnapshot,
    QuotaSource,
    SearchRequest,
    SearchResponse,
    UnitKind,
    UsageOperation,
)
from polyweb.models.provider_limits import (
    AuthMode,
    Confidence,
    FundingMode,
    NativeUsageSnapshot,
    ResetRule,
    TierBalance,
    UsageSyncRequest,
    native_pool_id,
)
from polyweb.models.scrapecreators.inventory import ROUTE_BY_METHOD_PATH

__all__ = [
    "ScrapeCreatorsAdapter",
    "parse_scrapecreators_credit_balance",
    "scrapecreators_request_credits",
]

_CREDIT_BALANCE_ROUTE = ROUTE_BY_METHOD_PATH[("GET", "/v1/account/credit-balance")]
_CREDIT_BALANCE_URL = f"{SCRAPECREATORS_BASE_URL}{_CREDIT_BALANCE_ROUTE.path}"
_SCRAPECREATORS_USAGE_URL = "https://app.scrapecreators.com/"
_SCRAPECREATORS_PLAN_NAME = "Prepaid credits"


def scrapecreators_request_credits(request: SearchRequest | FetchRequest) -> Decimal | None:
    """Derive exact pre-dispatch max credit reservation from the adapter's pure wire rules.

    Returns ``None`` when options or route inputs cannot be validated or priced
    (for example ``allow_long_transcription=true`` or incompatible filters), so
    admission fails closed rather than inventing a reservation.
    """

    try:
        wire = (
            build_scrapecreators_search_request(request)
            if isinstance(request, SearchRequest)
            else build_scrapecreators_fetch_request(request)
        )
    except ValueError:
        return None
    return Decimal(wire.max_credits)


class ScrapeCreatorsAdapter(ProviderAdapter):
    """Search, Fetch, cost-estimate, and quota-hook adapter for ScrapeCreators."""

    _CAPABILITIES = ProviderCapabilities(search=True, fetch=True, cost_estimate=True, quota=False)

    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        runner: ResilientRunner | None = None,
        api_key: SecretStr | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        if api_key is None or not api_key.get_secret_value().strip():
            raise scrapecreators_error(
                "configuration_error",
                "no ScrapeCreators API key configured",
                retryable=False,
                details={"scope": "credential"},
            )
        self._client = client
        # ExecutionService owns retries; default runner never loops internally.
        self._runner = runner or ResilientRunner(client, max_attempts=1)
        self._api_key = api_key
        self._clock = clock or (lambda: datetime.now(UTC))
        self._last_billing: ScrapeCreatorsBillingObservation | None = None
        self._last_quota: ScrapeCreatorsQuotaObservation | None = None
        self._last_quota_snapshot: QuotaSnapshot | None = None
        self._sync_generation: int = 0
        self._dispatch_generation: int = 0
        self._last_quota_sync_gen: int = -1
        self._last_quota_dispatch_gen: int = 0
        self._last_402_dispatch_gen: int = 0
        self._fetch_quotas: dict[int, tuple[weakref.ref[FetchResponse], QuotaSnapshot]] = {}
        self._response_remaining: dict[int, tuple[weakref.ref[Any], Decimal]] = {}

    @property
    def name(self) -> str:
        return SCRAPECREATORS_PROVIDER

    @property
    def capabilities(self) -> ProviderCapabilities:
        return self._CAPABILITIES

    @property
    def last_billing_observation(self) -> ScrapeCreatorsBillingObservation | None:
        """Return the most recent separated billing observation, if any."""
        return self._last_billing

    @property
    def last_quota_observation(self) -> ScrapeCreatorsQuotaObservation | None:
        """Return the most recent separated remaining-credit observation, if any."""
        return self._last_quota

    @property
    def sync_generation(self) -> int:
        """Return the adapter's authoritative credit-balance sync generation."""
        return self._sync_generation

    @property
    def dispatch_generation(self) -> int:
        """Return the adapter's monotonic dispatch counter."""
        return self._dispatch_generation

    def _begin_dispatch(self) -> tuple[int, int]:
        """Allocate the next dispatch generation and snapshot the active sync generation."""
        self._dispatch_generation += 1
        return self._dispatch_generation, self._sync_generation

    def observe_pool_sync_generation(self, pool_sync_gen: int) -> None:
        """Advance adapter sync generation when durable storage reflects a newer sync.

        Prevents cached sibling adapters (same-process or cross-process) from
        rejecting post-replenishment inline ``credits_remaining`` observations.
        """
        if pool_sync_gen > self._sync_generation:
            self._sync_generation = pool_sync_gen
            self._last_quota = None
            self._last_quota_snapshot = None
            self._last_quota_sync_gen = -1

    def _headers(self, *, has_json_body: bool) -> dict[str, str]:
        headers: dict[str, str] = {
            SCRAPECREATORS_API_KEY_HEADER: self._api_key.get_secret_value(),
            "Accept": "application/json",
        }
        if has_json_body:
            headers["Content-Type"] = "application/json"
        user_agent = self._client.headers.get("User-Agent")
        if isinstance(user_agent, str):
            headers["User-Agent"] = user_agent
        return headers

    def _build_httpx_request(self, wire: ScrapeCreatorsWireRequest) -> httpx.Request:
        assert_fixed_scrapecreators_url(wire.url)
        has_json_body = wire.json_body is not None
        params = dict(wire.query_params) if wire.query_params else None
        body = dict(wire.json_body) if wire.json_body is not None else None
        timeout = httpx.Timeout(float(wire.timeout_seconds)).as_dict()
        return httpx.Request(
            wire.method,
            wire.url,
            params=params,
            json=body,
            headers=self._headers(has_json_body=has_json_body),
            extensions={"timeout": timeout},
        )

    def _bind_fetch_quota(self, response: FetchResponse, snapshot: QuotaSnapshot) -> None:
        key = id(response)
        self._fetch_quotas[key] = (weakref.ref(response), snapshot)
        weakref.finalize(response, self._fetch_quotas.pop, key, None)

    def _bind_observed_remaining(self, outcome: Any, remaining: Decimal) -> None:
        key = id(outcome)
        self._response_remaining[key] = (weakref.ref(outcome), remaining)
        weakref.finalize(outcome, self._response_remaining.pop, key, None)

    def _bind_error_remaining(
        self, error: ProviderOperationError, parsed: ScrapeCreatorsParsedResponse
    ) -> ProviderOperationError:
        """Bind parsed team ``credits_remaining`` onto a raised error without leaking to payload."""
        if parsed.quota is None:
            return error
        scope = error.error.details.get("scope")
        if scope == "key" or (error.error.status_code == 402 and scope != "team"):
            return error
        self._bind_observed_remaining(error, Decimal(parsed.quota.credits_remaining))
        return error

    def observed_remaining_for_response(self, outcome: Any) -> Decimal | None:
        """Return the valid raw inline ``credits_remaining`` parsed for ``outcome``, if any."""
        entry = self._response_remaining.get(id(outcome))
        if entry is not None and entry[0]() is outcome:
            return entry[1]
        return None

    def _clear_stale_exhaustion(self) -> None:
        if (
            self._last_quota_snapshot is not None
            and self._last_quota_snapshot.metadata.get("exhaustion") is True
        ):
            self._last_quota = None
            self._last_quota_snapshot = None
            self._last_quota_sync_gen = -1

    def _record_observations(
        self,
        parsed: ScrapeCreatorsParsedResponse,
        *,
        dispatch_gen: int,
        start_sync_gen: int,
    ) -> ScrapeCreatorsQuotaObservation | None:
        self._last_billing = parsed.billing
        if parsed.quota is None:
            if (
                parsed.error is None
                and start_sync_gen == self._sync_generation
                and dispatch_gen >= self._last_402_dispatch_gen
            ):
                self._clear_stale_exhaustion()
            return None
        if parsed.error is not None and parsed.error.error.details.get("scope") not in {
            "team",
            "resource",
        }:
            return None
        if start_sync_gen < self._sync_generation:
            return None
        if (
            self._last_quota is not None
            and self._last_quota_sync_gen == start_sync_gen
            and parsed.quota.credits_remaining > self._last_quota.credits_remaining
        ):
            return None
        self._last_quota = parsed.quota
        self._last_quota_sync_gen = start_sync_gen
        self._last_quota_dispatch_gen = max(self._last_quota_dispatch_gen, dispatch_gen)
        self._last_quota_snapshot = parsed.quota.to_quota_snapshot()
        return parsed.quota

    async def _send_once(
        self,
        wire: ScrapeCreatorsWireRequest,
        *,
        dispatch_gen: int,
        start_sync_gen: int,
    ) -> httpx.Response:
        httpx_request = self._build_httpx_request(wire)

        async def _dispatch() -> httpx.Response:
            response = await self._client.send(httpx_request, auth=None, follow_redirects=False)
            if 300 <= response.status_code < 400:
                raise scrapecreators_redirect_error(response.status_code)
            return response

        try:
            response = await self._traced_http(wire.method, wire.url, _dispatch)
        except httpx.TransportError as exc:
            raise scrapecreators_transport_error(exc) from None

        if response.status_code < 200 or response.status_code >= 300:
            parsed = parse_scrapecreators_response(response, now=self._clock())
            self._record_observations(
                parsed, dispatch_gen=dispatch_gen, start_sync_gen=start_sync_gen
            )
            assert parsed.error is not None
            raise self._bind_error_remaining(parsed.error, parsed)
        return response

    async def _execute_wire(
        self, wire: ScrapeCreatorsWireRequest
    ) -> tuple[ScrapeCreatorsParsedResponse, ScrapeCreatorsQuotaObservation | None]:
        captured: list[tuple[int, int]] = []

        async def _attempt() -> httpx.Response:
            dispatch_gen, start_sync_gen = self._begin_dispatch()
            captured.append((dispatch_gen, start_sync_gen))
            return await self._send_once(
                wire, dispatch_gen=dispatch_gen, start_sync_gen=start_sync_gen
            )

        response = await self._runner.run(self.name, _attempt)
        dispatch_gen, start_sync_gen = captured[-1]
        parsed = parse_scrapecreators_response(response, now=self._clock())
        accepted = self._record_observations(
            parsed, dispatch_gen=dispatch_gen, start_sync_gen=start_sync_gen
        )
        if parsed.error is not None:
            raise self._bind_error_remaining(parsed.error, parsed)
        return parsed, accepted

    async def search(self, request: SearchRequest) -> SearchResponse:
        suppress_payload_capture()
        try:
            wire = build_scrapecreators_search_request(request)
        except ValueError as exc:
            raise scrapecreators_validation_error(
                exc, secret=self._api_key.get_secret_value()
            ) from None

        parsed, accepted_quota = await self._execute_wire(wire)
        now = self._clock()
        try:
            normalized = normalize_scrapecreators_search_response(
                parsed.payload,
                descriptor=wire.descriptor,
                query=request.query,
                limit=request.limit,
                continuation_binding=wire.continuation_binding,
                now=now,
            )
        except ScrapeCreatorsPayloadError as exc:
            err = scrapecreators_payload_error(
                exc, status_code=parsed.status_code, billing=parsed.billing
            )
            raise self._bind_error_remaining(err, parsed) from None
        except ProviderOperationError as err:
            raise self._bind_error_remaining(err, parsed) from None
        except Exception:
            err = scrapecreators_error(
                "invalid_response",
                "ScrapeCreators returned an invalid search response",
                retryable=False,
                status_code=parsed.status_code,
                details=payload_billing_details("upstream", parsed.billing),
            )
            raise self._bind_error_remaining(err, parsed) from None

        usage, usage_gap = build_scrapecreators_usage_and_gap(
            UsageOperation.SEARCH,
            wire_max_credits=wire.max_credits,
            billing=parsed.billing,
            now=now,
            parse_errors=normalized.parse_errors,
        )
        quota_snapshot = accepted_quota.to_quota_snapshot() if accepted_quota is not None else None
        response = SearchResponse(
            query=request.query,
            provider=self.name,
            results=normalized.results,
            total_results=normalized.total_results,
            usage=usage,
            usage_gap=usage_gap,
            quota_snapshot=quota_snapshot,
            provider_metadata=dict(normalized.provider_metadata),
            truncated=normalized.truncated,
        )
        if parsed.quota is not None:
            self._bind_observed_remaining(response, Decimal(parsed.quota.credits_remaining))
        return response

    async def fetch(self, request: FetchRequest) -> FetchResponse:
        suppress_payload_capture()
        try:
            wire = build_scrapecreators_fetch_request(request)
        except ValueError as exc:
            raise scrapecreators_validation_error(
                exc, secret=self._api_key.get_secret_value()
            ) from None

        parsed, accepted_quota = await self._execute_wire(wire)
        now = self._clock()
        try:
            normalized = normalize_scrapecreators_fetch_response(
                parsed.payload,
                descriptor=wire.descriptor,
                requested_url=str(request.url),
                max_chars=request.max_chars,
                fetched_at=now,
            )
        except ScrapeCreatorsPayloadError as exc:
            err = scrapecreators_payload_error(
                exc, status_code=parsed.status_code, billing=parsed.billing
            )
            raise self._bind_error_remaining(err, parsed) from None
        except ProviderOperationError as err:
            raise self._bind_error_remaining(err, parsed) from None
        except Exception:
            err = scrapecreators_error(
                "invalid_response",
                "ScrapeCreators returned an invalid fetch response",
                retryable=False,
                status_code=parsed.status_code,
                details=payload_billing_details("upstream", parsed.billing),
            )
            raise self._bind_error_remaining(err, parsed) from None

        usage, usage_gap = build_scrapecreators_usage_and_gap(
            UsageOperation.FETCH,
            wire_max_credits=wire.max_credits,
            billing=parsed.billing,
            now=now,
        )
        upstream_cache = UpstreamCacheObservation(
            cached=parsed.billing.upstream_cached,
            cached_at_raw=parsed.billing.cached_at,
            cached_at_malformed=parsed.billing.cached_at_malformed,
            credits_charged=parsed.billing.credits_charged,
            estimated_live_credits=wire.max_credits,
        )
        response = FetchResponse(
            provider=self.name,
            document=normalized.document,
            usage=usage,
            usage_gap=usage_gap,
            upstream_cache=upstream_cache,
            provider_metadata=dict(normalized.provider_metadata),
        )
        if accepted_quota is not None:
            self._bind_fetch_quota(response, accepted_quota.to_quota_snapshot())
        if parsed.quota is not None:
            self._bind_observed_remaining(response, Decimal(parsed.quota.credits_remaining))
        return response

    async def estimate_cost(self, request: SearchRequest | FetchRequest) -> CostEstimate:
        try:
            if isinstance(request, SearchRequest):
                wire = build_scrapecreators_search_request(request)
                op = UsageOperation.SEARCH
                notes = "ScrapeCreators search max credit estimate"
            else:
                wire = build_scrapecreators_fetch_request(request)
                op = UsageOperation.FETCH
                notes = "ScrapeCreators fetch max credit estimate"
        except ValueError as exc:
            raise scrapecreators_validation_error(
                exc, secret=self._api_key.get_secret_value()
            ) from None
        return CostEstimate(
            provider=self.name,
            operation=op,
            units=Decimal(wire.max_credits),
            currency="CREDIT",
            notes=notes,
        )

    async def health(self) -> ProviderHealth:
        """Probe connectivity and API key validity via free ``GET /v1/account/credit-balance``."""
        suppress_payload_capture()
        checked_at = self._clock()
        try:
            response = await self._send_credit_balance_once()
            parse_scrapecreators_credit_balance(response, now=checked_at)
        except ProviderOperationError as exc:
            return ProviderHealth(
                provider=self.name,
                status=HealthStatus.UNAVAILABLE,
                checked_at=checked_at,
                message=exc.error.message,
            )
        return ProviderHealth(
            provider=self.name,
            status=HealthStatus.HEALTHY,
            checked_at=checked_at,
            message=None,
        )

    async def quota(self) -> QuotaSnapshot | None:
        """Return the last inline observed credit snapshot without performing vendor I/O."""
        return self._last_quota_snapshot

    def quota_after_success(self, response: SearchResponse | FetchResponse) -> QuotaSnapshot | None:
        """Return the separated inline credit observation for ``response``, if present."""
        if isinstance(response, SearchResponse):
            return response.quota_snapshot
        entry = self._fetch_quotas.get(id(response))
        if entry is not None and entry[0]() is response:
            return entry[1]
        return None

    def quota_after_error(
        self,
        status: int | None,
        *,
        operation: UsageOperation | None = None,
        error: ProviderError | None = None,
    ) -> QuotaSnapshot | None:
        """Record zero team balance only for confirmed team-scoped 402 responses.

        Per-key spend caps (``api_key_credit_limit_exceeded``, ``scope="key"``)
        and unknown 402 payloads never zero the shared team balance.
        """
        del operation
        if status != 402 or error is None or error.details.get("scope") != "team":
            return None
        now = self._clock()
        self._last_402_dispatch_gen = max(self._last_402_dispatch_gen, self._dispatch_generation)
        self._last_quota = ScrapeCreatorsQuotaObservation(
            credits_remaining=0, source="inline", observed_at=now
        )
        self._last_quota_sync_gen = self._sync_generation
        self._last_quota_dispatch_gen = self._dispatch_generation
        snapshot = QuotaSnapshot(
            provider=self.name,
            source=QuotaSource.OBSERVED,
            remaining=Decimal("0"),
            limit=None,
            reset_at=None,
            observed_at=now,
            unit_kind=UnitKind.CREDIT,
            display_unit="credits",
            metadata={
                "scope": "team",
                "vendor_402": True,
                "exhaustion": True,
                "exhaustion_status": 402,
            },
        )
        self._last_quota_snapshot = snapshot
        return snapshot

    async def _send_credit_balance_once(self) -> httpx.Response:
        assert_fixed_scrapecreators_url(_CREDIT_BALANCE_URL)
        timeout = httpx.Timeout(float(_CREDIT_BALANCE_ROUTE.deadline.provider_timeout_seconds))
        httpx_request = httpx.Request(
            "GET",
            _CREDIT_BALANCE_URL,
            headers=self._headers(has_json_body=False),
            extensions={"timeout": timeout.as_dict()},
        )

        async def _dispatch() -> httpx.Response:
            response = await self._client.send(httpx_request, auth=None, follow_redirects=False)
            if 300 <= response.status_code < 400:
                raise scrapecreators_redirect_error(response.status_code)
            return response

        try:
            return await self._traced_http("GET", _CREDIT_BALANCE_URL, _dispatch)
        except httpx.TransportError as exc:
            raise scrapecreators_transport_error(exc) from None

    async def usage_snapshot(self, request: UsageSyncRequest) -> NativeUsageSnapshot:
        """Read authoritative team credit balance via free ``GET /v1/account/credit-balance``.

        Executes strictly one fixed-host GET with redirect refusal and content
        capture suppression, parses nonnegative ``creditCount`` (including
        ``text/plain`` JSON), and advances the sync generation when not
        superseded by a newer sync or post-start team 402. The three other
        account routes remain internal and dormant.
        """
        suppress_payload_capture()
        sync_start_dispatch_gen = self._dispatch_generation
        base_sync_gen = self._sync_generation
        response = await self._send_credit_balance_once()
        observation = parse_scrapecreators_credit_balance(response, now=request.observed_at)
        remaining = Decimal(observation.credits_remaining)
        if (
            self._sync_generation == base_sync_gen
            and self._last_402_dispatch_gen <= sync_start_dispatch_gen
        ):
            self._sync_generation += 1
            self._last_quota = observation
            self._last_quota_sync_gen = self._sync_generation
            self._last_quota_dispatch_gen = self._dispatch_generation
            self._last_quota_snapshot = observation.to_quota_snapshot()
        pool_id = native_pool_id(self.name, AuthMode.KEYED, UnitKind.CREDIT)
        return NativeUsageSnapshot(
            pool_id=pool_id,
            provider=self.name,
            auth_mode=AuthMode.KEYED,
            native_unit=UnitKind.CREDIT,
            observed_at=request.observed_at,
            source="vendor_api",
            confidence=Confidence.AUTHORITATIVE,
            remaining=remaining,
            allowance=None,
            reset_at=None,
            credential_generation=request.credential_generation,
            plan_name=_SCRAPECREATORS_PLAN_NAME,
            usage_url=_SCRAPECREATORS_USAGE_URL,
            tiers=[
                TierBalance(
                    pool_id=pool_id,
                    tier="paid",
                    native_unit=UnitKind.CREDIT,
                    native_remaining=remaining,
                    native_allowance=None,
                    reset_rule=ResetRule.NEVER,
                    funding_mode=FundingMode.PREPAID,
                    source="vendor_api",
                    confidence=Confidence.AUTHORITATIVE,
                    label="Prepaid credits (never expire; shared across Search and Fetch)",
                )
            ],
            tier_split_known=True,
        )

    def usage_snapshot_stored(self, snapshot: NativeUsageSnapshot) -> None:
        """Align adapter cache when the durable store accepts an authoritative sync."""
        if snapshot.source != "vendor_api" or snapshot.remaining is None:
            return
        remaining_int = int(snapshot.remaining)
        obs = ScrapeCreatorsQuotaObservation(
            credits_remaining=max(0, remaining_int),
            source="credit_balance",
            observed_at=snapshot.observed_at,
        )
        self._last_quota = obs
        self._last_quota_sync_gen = self._sync_generation
        self._last_quota_snapshot = obs.to_quota_snapshot()
