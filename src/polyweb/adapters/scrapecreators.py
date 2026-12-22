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
    ScrapeCreatorsPayloadError,
    ScrapeCreatorsWireRequest,
)
from polyweb.adapters.base import ProviderAdapter
from polyweb.infrastructure.observability import suppress_payload_capture
from polyweb.infrastructure.resilience import ProviderOperationError, ResilientRunner
from polyweb.models.contracts import (
    CostEstimate,
    FetchRequest,
    FetchResponse,
    ProviderCapabilities,
    ProviderError,
    QuotaSnapshot,
    QuotaSource,
    SearchRequest,
    SearchResponse,
    UnitKind,
    UsageOperation,
)
from polyweb.models.provider_limits import NativeUsageSnapshot, UsageSyncRequest

__all__ = ["ScrapeCreatorsAdapter", "parse_scrapecreators_credit_balance"]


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
        self._fetch_quotas: dict[int, tuple[weakref.ref[FetchResponse], QuotaSnapshot]] = {}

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

    def _clear_stale_exhaustion(self) -> None:
        if (
            self._last_quota_snapshot is not None
            and self._last_quota_snapshot.metadata.get("exhaustion") is True
        ):
            self._last_quota = None
            self._last_quota_snapshot = None

    def _record_observations(self, parsed: ScrapeCreatorsParsedResponse) -> None:
        self._last_billing = parsed.billing
        if parsed.quota is None:
            if parsed.error is None:
                self._clear_stale_exhaustion()
            return
        if parsed.error is not None and parsed.error.error.details.get("scope") not in {
            "team",
            "resource",
        }:
            return
        self._last_quota = parsed.quota
        self._last_quota_snapshot = parsed.quota.to_quota_snapshot()

    async def _send_once(self, wire: ScrapeCreatorsWireRequest) -> httpx.Response:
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
            self._record_observations(parsed)
            assert parsed.error is not None
            raise parsed.error
        return response

    async def _execute_wire(self, wire: ScrapeCreatorsWireRequest) -> ScrapeCreatorsParsedResponse:
        response = await self._runner.run(self.name, lambda: self._send_once(wire))
        parsed = parse_scrapecreators_response(response, now=self._clock())
        self._record_observations(parsed)
        if parsed.error is not None:
            raise parsed.error
        return parsed

    async def search(self, request: SearchRequest) -> SearchResponse:
        suppress_payload_capture()
        try:
            wire = build_scrapecreators_search_request(request)
        except ValueError as exc:
            raise scrapecreators_validation_error(
                exc, secret=self._api_key.get_secret_value()
            ) from None

        parsed = await self._execute_wire(wire)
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
            raise scrapecreators_payload_error(
                exc, status_code=parsed.status_code, billing=parsed.billing
            ) from None
        except ProviderOperationError:
            raise
        except Exception:
            raise scrapecreators_error(
                "invalid_response",
                "ScrapeCreators returned an invalid search response",
                retryable=False,
                status_code=parsed.status_code,
                details=payload_billing_details("upstream", parsed.billing),
            ) from None

        usage, usage_gap = build_scrapecreators_usage_and_gap(
            UsageOperation.SEARCH,
            wire_max_credits=wire.max_credits,
            billing=parsed.billing,
            now=now,
            parse_errors=normalized.parse_errors,
        )
        quota_snapshot = parsed.quota.to_quota_snapshot() if parsed.quota is not None else None
        return SearchResponse(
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

    async def fetch(self, request: FetchRequest) -> FetchResponse:
        suppress_payload_capture()
        try:
            wire = build_scrapecreators_fetch_request(request)
        except ValueError as exc:
            raise scrapecreators_validation_error(
                exc, secret=self._api_key.get_secret_value()
            ) from None

        parsed = await self._execute_wire(wire)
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
            raise scrapecreators_payload_error(
                exc, status_code=parsed.status_code, billing=parsed.billing
            ) from None
        except ProviderOperationError:
            raise
        except Exception:
            raise scrapecreators_error(
                "invalid_response",
                "ScrapeCreators returned an invalid fetch response",
                retryable=False,
                status_code=parsed.status_code,
                details=payload_billing_details("upstream", parsed.billing),
            ) from None

        usage, usage_gap = build_scrapecreators_usage_and_gap(
            UsageOperation.FETCH,
            wire_max_credits=wire.max_credits,
            billing=parsed.billing,
            now=now,
        )
        response = FetchResponse(
            provider=self.name,
            document=normalized.document,
            usage=usage,
            usage_gap=usage_gap,
            provider_metadata=dict(normalized.provider_metadata),
        )
        if parsed.quota is not None:
            self._bind_fetch_quota(response, parsed.quota.to_quota_snapshot())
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
        snapshot = QuotaSnapshot(
            provider=self.name,
            source=QuotaSource.OBSERVED,
            remaining=Decimal("0"),
            limit=None,
            reset_at=None,
            observed_at=self._clock(),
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

    async def usage_snapshot(self, request: UsageSyncRequest) -> NativeUsageSnapshot | None:
        """Deferred to Delivery 06 (POLYWEBMCP-162) authoritative balance sync.

        ``parse_scrapecreators_credit_balance`` already parses ``text/plain`` JSON
        from ``GET /v1/account/credit-balance`` at the boundary; Delivery 06
        wires native credit-limit catalog records, team-coalesced sync, and
        generation-sequenced inline reconciliation.
        """
        del request
        return None
