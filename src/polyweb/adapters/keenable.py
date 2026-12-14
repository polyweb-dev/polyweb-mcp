"""Keenable provider adapter: keyless or API-key search/fetch over HTTPX.

The adapter sends per-request headers through the caller-owned shared HTTPX
client (never mutating or closing it), running every call through the shared
:class:`ResilientRunner`. The key is resolved lazily per request: absent or
blank keys select keyless ``/public`` endpoints with ``X-Keenable-Title``; a
key selects private endpoints with ``X-API-Key`` only. Keenable's public tier
has zero monetary cost, while usage events still count one request against its
rolling hourly rate limit.
"""

import math
from collections import deque
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, cast
from urllib.parse import urlsplit

import httpx
from pydantic import SecretStr, ValidationError

from polyweb.adapters.base import ProviderAdapter, parse_error_record
from polyweb.infrastructure.dates import (
    monthly_period_bounds,
    monthly_period_start,
    next_monthly_reset,
    parse_iso_datetime,
    reset_day_from_manual_payload,
    validate_reset_day,
)
from polyweb.infrastructure.observability import SpanKindName, current_observability
from polyweb.infrastructure.resilience import (
    RETRYABLE_STATUS_CODES,
    ProviderOperationError,
    ResilientRunner,
)
from polyweb.models.contracts import (
    CostEstimate,
    FetchedDocument,
    FetchRequest,
    FetchResponse,
    ProviderCapabilities,
    ProviderError,
    QuotaSnapshot,
    QuotaSource,
    SearchRequest,
    SearchResponse,
    SearchResult,
    UnitKind,
    UsageEvent,
    UsageOperation,
)
from polyweb.models.observability import TraceAttribute, TraceSpanName
from polyweb.models.provider_limits import (
    AuthMode,
    Confidence,
    NativeUsageSnapshot,
    UsageSyncRequest,
    native_pool_id,
)

__all__ = ["KeenableAdapter"]

_NAME = "keenable"
_BASE_URL = "https://api.keenable.ai"
_MAX_SEARCH_RESULTS = 50
_KEYLESS = "keyless"
_KEYED = "keyed"
_TITLE_HEADER = "X-Keenable-Title"
_API_KEY_HEADER = "X-API-Key"
# Credential headers a caller client may set as defaults; stripped after
# merging so exactly the adapter-selected header is sent.
_CREDENTIAL_HEADERS = frozenset({_TITLE_HEADER, _API_KEY_HEADER, "Authorization"})
_BILLING_USAGE_KEYS = frozenset({"credits", "amount", "paid", "credits_remaining"})
_PATHS = {
    _KEYLESS: ("/v1/search/public", "/v1/fetch/public"),
    _KEYED: ("/v1/search", "/v1/fetch"),
}
# The keyless public tier runs one fixed search mode; the paid ``pro`` and
# ``realtime`` modes exist only on the keyed ``/v1/search`` endpoint.
_PUBLIC_MODE = "public"
_KEYLESS_HOURLY_LIMIT = Decimal("1000")
_KEYLESS_PER_SECOND_LIMIT = Decimal("10")
_SERVER = urlsplit(_BASE_URL)
_SERVER_ADDRESS = _SERVER.hostname or "api.keenable.ai"
_SERVER_PORT = _SERVER.port or 443


def _reported_balance(latest: QuotaSnapshot | None) -> object:
    """Return the vendor-reported credits a stored snapshot carries, if any.

    A billed response stores ``credits_remaining`` in its metadata. A scoped
    sync projection stores the pool value instead, and names the pool source:
    only a ``vendor_api`` pool holds the reported balance.
    """

    if latest is None:
        return None
    reported = latest.metadata.get("credits_remaining")
    if reported is not None:
        return reported
    if latest.metadata.get("native_source") == "vendor_api":
        return latest.remaining
    return None


def _credits_remaining(value: object) -> Decimal | None:
    """Parse a reported ``credits_remaining``; an absent or malformed value stays unknown."""

    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = Decimal(str(value))
    except (ArithmeticError, ValueError):
        return None
    return parsed if parsed.is_finite() and parsed >= 0 else None


def _response_metadata(payload: dict[str, Any], excluded: set[str]) -> dict[str, Any] | None:
    """Keep useful top-level Keenable fields outside normalized result data."""

    metadata = {
        key: value for key, value in payload.items() if key not in excluded and value is not None
    }
    return metadata or None


def _requested_search_mode(request: SearchRequest) -> str | None:
    options = request.provider_options.keenable if request.provider_options is not None else None
    return options.mode if options is not None else None


def _search_tier_metadata(
    tier: str, requested_mode: str | None, upstream: dict[str, Any] | None
) -> dict[str, Any]:
    """Describe the access tier and the search mode that actually ran.

    ``mode`` is kept as the vendor's echo on the keyed tier. On the keyless
    tier the public endpoint cannot run a paid mode, so ``mode`` is pinned to
    ``public`` (overriding any echo) and a requested paid mode is reported as
    ignored with an explicit warning instead of looking like a pro/realtime run.
    """

    metadata: dict[str, Any] = dict(upstream or {})
    metadata["access_tier"] = tier
    if requested_mode is not None:
        metadata["requested_mode"] = requested_mode
    if tier == _KEYLESS:
        metadata["applied_mode"] = _PUBLIC_MODE
        if "mode" in metadata:
            metadata["mode"] = _PUBLIC_MODE
        if requested_mode is not None:
            metadata["ignored_options"] = ["mode"]
            metadata["warnings"] = [
                f"Keenable mode {requested_mode!r} was ignored: keyless access uses the free "
                "public endpoint /v1/search/public, which does not support the paid "
                "'pro'/'realtime' modes; the search ran on the public tier at zero cost. "
                "Configure a Keenable API key to use paid modes."
            ]
        return metadata
    echoed = metadata.get("mode")
    applied = echoed if isinstance(echoed, str) and echoed else requested_mode
    if applied is not None:
        metadata["applied_mode"] = applied
    return metadata


class KeenableAdapter(ProviderAdapter):
    """Search, fetch, and cost-estimate operations against the Keenable API."""

    _AUTO_PARSE_SPAN = False

    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        runner: ResilientRunner | None = None,
        api_key: SecretStr | None = None,
        reset_day: int | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        """Wrap the caller-owned ``client`` in the shared resilience runner."""
        self._client = client
        self._runner = runner or ResilientRunner(client)
        self._api_key = api_key
        self._clock = clock or (lambda: datetime.now(UTC))
        self._reset_day = validate_reset_day(reset_day)
        self._reset_day_configured = reset_day is not None
        self._allowance_limit = Decimal("100000")
        self._allowance_spend = Decimal("0")
        self._paid_spend = Decimal("0")
        self._paid_usage_seen = False
        self._hard_exhausted = False
        self._credits_remaining: Decimal | None = None
        self._ledger_month = monthly_period_start(self._clock(), reset_day=self._reset_day)
        self._hydrated_month: datetime | None = None
        # Keyless access has separate per-IP rolling rate-limit pools for
        # search and fetch rather than a monthly credit allowance.  Keep only
        # local successful-call times per operation so a tracked request can
        # expose an honest observed headroom snapshot; vendor traffic from
        # other clients on the same IP remains unknown.
        self._keyless_calls: dict[UsageOperation, deque[datetime]] = {
            UsageOperation.SEARCH: deque(),
            UsageOperation.FETCH: deque(),
        }

    def set_reset_day(self, reset_day: int | None) -> None:
        """Apply the organization monthly reset day (1..31), or ``None`` for calendar month."""
        validated = validate_reset_day(reset_day)
        self._reset_day_configured = True
        if validated == self._reset_day:
            return
        self._reset_day = validated
        self._ledger_month = monthly_period_start(self._clock(), reset_day=self._reset_day)
        self._hydrated_month = None

    @property
    def name(self) -> str:
        return _NAME

    _CAPABILITIES_KEYED = ProviderCapabilities(
        search=True, fetch=True, cost_estimate=True, quota=True
    )
    _CAPABILITIES_KEYLESS = ProviderCapabilities(
        search=True, fetch=True, cost_estimate=True, quota=False
    )

    @property
    def capabilities(self) -> ProviderCapabilities:
        keyed, _headers = self._auth()
        return self._CAPABILITIES_KEYED if keyed == _KEYED else self._CAPABILITIES_KEYLESS

    @property
    def limit_auth_mode(self) -> AuthMode:
        """Return the rail of this instance: keyless without a key, else keyed."""

        return AuthMode.KEYED if self._auth()[0] == _KEYED else AuthMode.KEYLESS

    def _auth(self) -> tuple[str, dict[str, str]]:
        """Resolve the API key lazily; absent or blank keys select keyless mode."""
        resolved = self._api_key
        if resolved is None or not resolved.get_secret_value():
            return _KEYLESS, {_TITLE_HEADER: "polyweb"}
        return _KEYED, {_API_KEY_HEADER: resolved.get_secret_value()}

    def _endpoint(self, mode: str, operation: str) -> str:
        search_path, fetch_path = _PATHS[mode]
        return f"{_BASE_URL}{search_path if operation == 'search' else fetch_path}"

    async def _send_request(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        *,
        json: dict[str, Any] | None = None,
        params: dict[str, str] | None = None,
    ) -> httpx.Response:
        """Send with client defaults merged, then exactly our auth header."""
        request = self._client.build_request(method, url, json=json, params=params, headers=headers)
        for name in _CREDENTIAL_HEADERS:
            if name in request.headers:
                del request.headers[name]
        request.headers.update(headers)
        # auth=None so a caller client's default auth cannot add Authorization.
        return await self._client.send(request, auth=None)

    @staticmethod
    def _http_span_attributes(method: str, url: str) -> dict[str, Any]:
        """Outbound HTTP child attributes; auth headers are never recorded."""

        return {
            TraceAttribute.HTTP_REQUEST_METHOD: method,
            TraceAttribute.SERVER_ADDRESS: _SERVER_ADDRESS,
            TraceAttribute.SERVER_PORT: _SERVER_PORT,
            TraceAttribute.REQUEST_URL: url,
        }

    async def _send_traced_http(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        *,
        json: dict[str, Any] | None = None,
        params: dict[str, str] | None = None,
    ) -> httpx.Response:
        """Send one outbound HTTP attempt inside its own ``PROVIDER_HTTP`` span.

        Opening the span inside the runner operation excludes local admission,
        queue wait, and retry backoff so ``polyweb.provider.http`` measures
        only the actual wire round trip.
        """

        observability = current_observability()
        with observability.span(
            TraceSpanName.PROVIDER_HTTP,
            kind=SpanKindName.CLIENT,
            attributes=self._http_span_attributes(method, url),
        ) as http_span:
            response = await self._send_request(method, url, headers, json=json, params=params)
            http_span.set_attributes(
                {TraceAttribute.HTTP_RESPONSE_STATUS_CODE: response.status_code}
            )
            if response.is_error:
                raise self._http_error(response) from None
            return response

    async def search(self, request: SearchRequest) -> SearchResponse:
        observability = current_observability()
        mode, _headers = self._auth()
        response = await self._runner.run(self.name, lambda: self._search_request(request))
        if response.is_error:
            raise self._http_error(response) from None
        with observability.span(
            TraceSpanName.PROVIDER_PARSE,
            attributes={TraceAttribute.OPERATION: UsageOperation.SEARCH.value},
        ) as parse_span:
            try:
                payload = response.json()
                items = payload["results"]
                if not isinstance(items, list):
                    raise self._error("invalid_response", "malformed search response") from None
                results: list[SearchResult] = []
                parse_errors: list[dict[str, object]] = []
                for index, item in enumerate(items):
                    try:
                        results.append(self._normalize_result(item))
                    except ValidationError:
                        parse_errors.append(parse_error_record(index))
                    except ProviderOperationError as exc:
                        if exc.error.code != "invalid_response":
                            raise
                        parse_errors.append(parse_error_record(index))
                results = results[: request.limit]
                parse_span.set_attributes({TraceAttribute.RESPONSE_RESULT_COUNT: len(results)})
                usage = self._usage_event(UsageOperation.SEARCH, payload)
                if parse_errors:
                    usage.metadata["parse_errors"] = parse_errors
                return SearchResponse(
                    query=request.query,
                    provider=self.name,
                    results=results,
                    total_results=len(results),
                    usage=usage,
                    quota_snapshot=(
                        self._keyless_snapshot(UsageOperation.SEARCH) if mode == _KEYLESS else None
                    ),
                    provider_metadata=_search_tier_metadata(
                        mode,
                        _requested_search_mode(request),
                        _response_metadata(payload, {"results"}),
                    ),
                )
            except ProviderOperationError:
                raise
            except Exception:
                # A structurally malformed payload must not escape as a raw
                # AttributeError/KeyError/ValidationError/JSONDecodeError.
                raise self._error("invalid_response", "malformed search response") from None

    async def _search_request(self, request: SearchRequest) -> httpx.Response:
        mode, headers = self._auth()
        option_model = (
            request.provider_options.keenable if request.provider_options is not None else None
        )
        options = (
            option_model.model_dump(mode="json", exclude_none=True)
            if option_model is not None
            else {}
        )
        if mode == _KEYLESS:
            # The public endpoint has no paid modes; never send one upstream.
            # ``search`` reports the ignored option on the response.
            options.pop("mode", None)
        if len(request.domains) == 1 and (
            option_model is None or "site" not in option_model.model_fields_set
        ):
            options["site"] = request.domains[0]
        return await self._send_traced_http(
            "POST",
            self._endpoint(mode, "search"),
            headers,
            json={
                "query": request.query,
                "max_results": min(request.limit, _MAX_SEARCH_RESULTS),
                **options,
            },
        )

    def _normalize_result(self, item: Any) -> SearchResult:
        if not isinstance(item, dict):
            raise self._error("invalid_response", "malformed search result item")
        url = item.get("url")
        if not isinstance(url, str) or not url:
            raise self._error("invalid_response", "malformed search result item")
        metadata = {
            key: value
            for key, value in item.items()
            if key not in {"title", "url", "snippet", "published_at", "source", "content"}
            and value is not None
        }
        source = item.get("source")
        return SearchResult(
            title=item.get("title") or "",
            url=cast(Any, url),
            snippet=item.get("snippet") or item.get("description") or item.get("content") or "",
            published_at=parse_iso_datetime(item.get("published_at")),
            source=source if isinstance(source, str) else None,
            metadata=metadata,
        )

    async def fetch(self, request: FetchRequest) -> FetchResponse:
        observability = current_observability()
        mode, _headers = self._auth()
        response = await self._runner.run(self.name, lambda: self._fetch_request(request))
        if response.is_error:
            raise self._http_error(response) from None
        with observability.span(
            TraceSpanName.PROVIDER_PARSE,
            attributes={TraceAttribute.OPERATION: UsageOperation.FETCH.value},
        ) as parse_span:
            try:
                payload = response.json()
                content = payload["content"]
                if not isinstance(content, str):
                    raise self._error("invalid_response", "malformed fetch response") from None
                title = payload.get("title") if isinstance(payload.get("title"), str) else None
                truncated = request.max_chars is not None and len(content) > request.max_chars
                if truncated:
                    content = content[: request.max_chars]
                parse_span.set_attributes(
                    {
                        TraceAttribute.RESPONSE_RESULT_COUNT: 1,
                        TraceAttribute.RESPONSE_CONTENT_LENGTH: len(content),
                    }
                )
                return FetchResponse(
                    provider=self.name,
                    document=FetchedDocument(
                        url=request.url,
                        content=content,
                        title=title,
                        fetched_at=datetime.now(UTC),
                        metadata={
                            **{
                                key: value
                                for key, value in payload.items()
                                if key not in {"content", "title", "url"} and value is not None
                            },
                            **({"truncated": True} if truncated else {}),
                        },
                    ),
                    usage=self._usage_event(UsageOperation.FETCH, payload),
                    provider_metadata={
                        **(
                            _response_metadata(
                                payload,
                                {"content", "title", "url", "description", "published_at"},
                            )
                            or {}
                        ),
                        "access_tier": mode,
                    },
                )
            except ProviderOperationError:
                raise
            except Exception:
                # A structurally malformed payload must not escape as a raw
                # AttributeError/KeyError/TypeError/JSONDecodeError.
                raise self._error("invalid_response", "malformed fetch response") from None

    async def _fetch_request(self, request: FetchRequest) -> httpx.Response:
        mode, headers = self._auth()
        params: dict[str, str] = {"url": str(request.url)}
        if request.max_chars is not None:
            params["max_chars"] = str(request.max_chars)
        option_model = (
            request.provider_options.keenable if request.provider_options is not None else None
        )
        options = (
            option_model.model_dump(mode="json", exclude_none=True)
            if option_model is not None
            else {}
        )
        if request.enhanced and (
            option_model is None or "live" not in option_model.model_fields_set
        ):
            params["live"] = "true"
        for key, value in options.items():
            if key == "live":
                params[key] = str(value).lower()
            elif key == "prompt":
                params[key] = str(value)
        return await self._send_traced_http(
            "GET", self._endpoint(mode, "fetch"), headers, params=params
        )

    async def estimate_cost(self, request: SearchRequest | FetchRequest) -> CostEstimate:
        operation = (
            UsageOperation.SEARCH if isinstance(request, SearchRequest) else UsageOperation.FETCH
        )
        keyed, _headers = self._auth()
        amount = Decimal("0.004") if keyed == _KEYED else Decimal("0")
        return CostEstimate(
            provider=self.name,
            operation=operation,
            units=amount,
            currency="USD",
            notes="estimated keyed cloud request price" if amount else "keyless public tier",
        )

    def _usage_event(
        self, operation: UsageOperation, payload: dict[str, Any] | None = None
    ) -> UsageEvent:
        mode, _headers = self._auth()
        if mode != _KEYED:
            self._record_keyless_call(operation)
            return UsageEvent(
                provider=self.name,
                operation=operation,
                # The public tier is free in dollars, but it still consumes
                # one request from that operation's rolling hourly rate limit.
                # Keep the usage dimension aligned with that limit and expose
                # the monetary zero as metadata rather than conflating FREE
                # with an unmetered/no-request event.
                units=Decimal("1"),
                unit_kind=UnitKind.REQUEST,
                display_unit="requests",
                observed_at=self._clock(),
                # ``mode`` is the historical access-tier key read by quota
                # hydration; ``access_tier`` names it unambiguously.
                metadata={"mode": mode, "access_tier": mode, "cost_usd": Decimal("0")},
            )
        credits, paid, metadata = self._reported_usage(payload)
        self.apply_usage(credits=credits, paid=paid)
        self._observe_credits(credits, metadata.get("credits_remaining"))
        return UsageEvent(
            provider=self.name,
            operation=operation,
            units=credits,
            unit_kind=UnitKind.CREDIT,
            display_unit="credits",
            observed_at=self._clock(),
            metadata={"mode": mode, "access_tier": mode, **metadata},
        )

    @staticmethod
    def _reported_usage(payload: dict[str, Any] | None) -> tuple[Decimal, bool, dict[str, Any]]:
        """Read one billed response's usage: the HTTP ``usage`` object or the MCP ``_meta``.

        ``credits_remaining`` (unused free plus purchased credits after the
        call) is kept as exact text when the vendor reports it.
        """

        raw = payload.get("usage") if payload else None
        if not (isinstance(raw, dict) and _BILLING_USAGE_KEYS.intersection(raw)):
            meta = payload.get("_meta") if payload else None
            raw = meta.get("keenable/usage") if isinstance(meta, dict) else None
        if not isinstance(raw, dict):
            return Decimal("1"), False, {}
        credits = raw.get("credits", raw.get("amount", 1))
        if isinstance(credits, bool):
            raise ValueError("malformed Keenable usage")
        try:
            parsed = Decimal(str(credits))
        except (ArithmeticError, ValueError):
            raise ValueError("malformed Keenable usage") from None
        if not parsed.is_finite() or parsed < 0:
            raise ValueError("malformed Keenable usage")
        paid = raw.get("paid", False)
        if not isinstance(paid, bool):
            raise ValueError("malformed Keenable usage")
        metadata = {key: raw[key] for key in ("sku", "paid") if key in raw}
        remaining = _credits_remaining(raw.get("credits_remaining"))
        if remaining is not None:
            metadata["credits_remaining"] = str(remaining)
        return parsed, paid, metadata

    async def _discover_reset_day(self, repository: Any) -> None:
        reader = (
            None if self._reset_day_configured else getattr(repository, "get_runtime_setting", None)
        )
        if not callable(reader):
            return
        try:
            discovered = reset_day_from_manual_payload(await reader(f"manual_quota:{_NAME}"))
        except Exception:
            return
        if discovered is not None and discovered != self._reset_day:
            self._reset_day = discovered
            self._ledger_month = monthly_period_start(self._clock(), reset_day=self._reset_day)
            self._hydrated_month = None

    async def hydrate_quota(self, repository: Any) -> QuotaSnapshot | None:
        """Restore keyed allowance or keyless rolling-window counters.

        A keyed key also restores its newest vendor-reported balance of this
        month, minus the credits recorded after that report. The balance comes
        from a billed response's snapshot, or from a scoped sync projection of
        a stored ``vendor_api`` pool, which is the newest snapshot after a sync.
        """

        mode, _headers = self._auth()
        if mode == _KEYLESS:
            # Rebuild the per-operation local rolling-hour observations after
            # an adapter or process restart.  These rows are deliberately
            # filtered by their explicit keyless/request metadata; keyed
            # credits must never be interpreted as public-pool rate usage.
            now = self._clock()
            cutoff = now - timedelta(hours=1)
            events = await repository.list_provider_usage(provider=self.name, since=cutoff)
            for calls in self._keyless_calls.values():
                calls.clear()
            keyless_events = sorted(
                (
                    event
                    for event in events
                    if event.status.value == "success"
                    and event.unit_kind is UnitKind.REQUEST
                    and event.metadata.get("mode") == _KEYLESS
                    and event.operation in self._keyless_calls
                ),
                key=lambda event: event.observed_at,
            )
            for event in keyless_events:
                self._keyless_calls[event.operation].append(event.observed_at)
            return self._keyless_snapshot(UsageOperation.SEARCH)
        await self._discover_reset_day(repository)
        now = self._clock()
        period_start, period_end = monthly_period_bounds(now, reset_day=self._reset_day)
        self._rollover_if_needed(now)
        if self._hydrated_month == period_start:
            return None
        latest = await repository.latest_quota(self.name)
        events = await repository.list_provider_usage(provider=self.name, since=period_start)
        current = [
            event
            for event in events
            if period_start <= event.observed_at < period_end
            and event.status.value == "success"
            and event.unit_kind is UnitKind.CREDIT
        ]
        self._allowance_spend = sum(
            (event.units for event in current if event.metadata.get("paid") is not True),
            Decimal("0"),
        )
        self._paid_spend = sum(
            (event.units for event in current if event.metadata.get("paid") is True),
            Decimal("0"),
        )
        self._paid_usage_seen = any(event.metadata.get("paid") is True for event in current)
        later_success = any(
            event.observed_at > latest.observed_at for event in current if latest is not None
        )
        in_period = (
            latest is not None
            and period_start <= latest.observed_at < period_end
            and (latest.reset_at is None or now < latest.reset_at)
        )
        self._hard_exhausted = bool(
            in_period
            and latest is not None
            and latest.remaining == Decimal("0")
            and not later_success
        )
        reported = _reported_balance(latest)
        self._credits_remaining = None
        if reported is not None and in_period and latest is not None:
            later = sum(
                (event.units for event in current if event.observed_at > latest.observed_at),
                Decimal("0"),
            )
            self._credits_remaining = max(Decimal("0"), Decimal(str(reported)) - later)
        self._hydrated_month = period_start
        return self._snapshot_sync(now=now)

    async def quota(self) -> QuotaSnapshot | None:
        """Return the keyed local monthly allowance; keyless has no quota."""

        mode, _headers = self._auth()
        if mode != _KEYED:
            return None
        now = self._clock()
        self._rollover_if_needed(now)
        return self._snapshot_sync(now=now)

    async def usage_snapshot(self, request: UsageSyncRequest) -> NativeUsageSnapshot | None:
        """Return the keyed monthly request ledger; keyless has no budget.

        The keyed rail draws the shared monthly request allowance. The local
        ledger holds the reported usage of that allowance. The ledger keeps the
        free allowance and the paid SKU spend in separate counters. A key with
        paid usage reports an unknown aggregate, not a fabricated balance. A
        vendor 402 is a hard observation, so its reported remaining is zero.
        A billed response's ``credits_remaining`` is a vendor fact, published
        as an observed ``vendor_api`` balance (free plus purchased credits)
        minus the credits of later responses that did not report it. It is
        stamped at the sync instant, because a local debit after the response
        re-stamps the stored pool and an older stamp would be rejected.
        Keyless access is unmetered, so it returns no snapshot.
        """

        auth_mode = self.limit_auth_mode
        if auth_mode is not AuthMode.KEYED:
            return None
        self._rollover_if_needed(self._clock())
        if (
            monthly_period_start(request.observed_at, reset_day=self._reset_day)
            > self._ledger_month
        ):
            self._rollover_if_needed(request.observed_at)
        quota = self._snapshot_sync(now=request.observed_at)
        source = "local_ledger"
        if self._hard_exhausted:
            confidence = Confidence.OBSERVED
        elif self._credits_remaining is not None:
            source, confidence = "vendor_api", Confidence.OBSERVED
        elif self._paid_usage_seen:
            confidence = Confidence.UNKNOWN
        else:
            confidence = Confidence.ESTIMATED
        return NativeUsageSnapshot(
            pool_id=native_pool_id(self.name, auth_mode, UnitKind.REQUEST),
            provider=self.name,
            auth_mode=auth_mode,
            native_unit=UnitKind.REQUEST,
            observed_at=request.observed_at,
            source=source,
            confidence=confidence,
            remaining=quota.remaining,
            allowance=quota.limit,
            reset_at=quota.reset_at,
            credential_generation=request.credential_generation,
        )

    async def quota_after_success(
        self, response: object, *, operation: UsageOperation | None = None
    ) -> QuotaSnapshot | None:
        mode, _headers = self._auth()
        if mode == _KEYLESS:
            # This method is invoked by ``tracked_call`` after a successful
            # operation.  Keyless ``quota()`` intentionally stays ``None`` so
            # refresh_quotas never treats the public pools as a pollable
            # monthly balance; this observed rolling view is request-driven.
            resolved = self._resolve_keyless_operation(response, operation)
            return self._keyless_snapshot(resolved)
        del response
        return await self.quota()

    def _resolve_keyless_operation(
        self, response: object, operation: UsageOperation | None
    ) -> UsageOperation:
        if operation is not None:
            return operation
        if isinstance(response, FetchResponse):
            return UsageOperation.FETCH
        usage = getattr(response, "usage", None)
        usage_op = getattr(usage, "operation", None)
        if isinstance(usage_op, UsageOperation) and usage_op in self._keyless_calls:
            return usage_op
        return UsageOperation.SEARCH

    async def quota_after_error(self, status: int | None) -> QuotaSnapshot | None:
        if status == 402 and self._auth()[0] == _KEYED:
            now = self._clock()
            self._rollover_if_needed(now)
            self._hard_exhausted = True
            self._credits_remaining = None
            return self._snapshot_sync(now=now)
        return None

    def _observe_credits(self, credits: Decimal, reported: object) -> None:
        """Track the key's vendor-reported balance: the newest report minus later use.

        A billed response's ``credits_remaining`` replaces the tracked value. A
        response without it subtracts its own credits from the last report, and
        with no report yet the local allowance count stays the estimate.
        """

        if isinstance(reported, str):
            self._credits_remaining = Decimal(reported)
        elif self._credits_remaining is not None:
            self._credits_remaining = max(Decimal("0"), self._credits_remaining - credits)

    def apply_usage(self, *, credits: Decimal, paid: bool = False) -> QuotaSnapshot | None:
        """Apply a reported paid/free usage detail without mixing counters."""

        mode, _headers = self._auth()
        if mode != _KEYED:
            return None
        if not credits.is_finite() or credits < 0:
            raise ValueError("usage credits must be finite and non-negative")
        now = self._clock()
        self._rollover_if_needed(now)
        # A valid successful usage report proves the vendor still serves this
        # key, so a previously recorded hard exhaustion no longer stands.
        self._hard_exhausted = False
        if paid:
            self._paid_spend += credits
            self._paid_usage_seen = True
        else:
            self._allowance_spend += credits
        return self._snapshot_sync(now=now)

    def _rollover_if_needed(self, now: datetime) -> None:
        period = monthly_period_start(now, reset_day=self._reset_day)
        if period == self._ledger_month:
            return
        self._ledger_month = period
        self._allowance_spend = Decimal("0")
        self._paid_spend = Decimal("0")
        self._paid_usage_seen = False
        self._hard_exhausted = False
        self._credits_remaining = None
        self._hydrated_month = None

    def _snapshot_sync(self, *, now: datetime | None = None) -> QuotaSnapshot:
        """Project the keyed balance from the strongest fact this adapter holds.

        A vendor 402 hard exhaustion outranks everything: the remaining is a
        firm zero. A vendor-reported ``credits_remaining`` comes next. Without
        one, paid use leaves the aggregate unknown, and so does a spent free
        allowance, because purchased credits may still remain.

        Rule (TASK-000070, A10): a keyed key with its free allowance spent, no
        paid use and no ``credits_remaining`` reports an unknown balance, not
        zero, so the pre-call rail does not block it. Polyweb never blocks the
        large free tier on a guess; the vendor 402 is the hard stop.
        """

        free = max(Decimal("0"), self._allowance_limit - self._allowance_spend)
        remaining: Decimal | None
        if self._hard_exhausted:
            remaining = Decimal("0")
        elif self._credits_remaining is not None:
            remaining = self._credits_remaining
        elif self._paid_usage_seen or free == 0:
            remaining = None
        else:
            remaining = free
        observed_at = now or self._clock()
        metadata: dict[str, object] = {
            "free": free,
            "free_spend": self._allowance_spend,
            "soft_zero": False,
            "window": "monthly",
        }
        if self._hard_exhausted:
            metadata["vendor_402"] = True
            metadata["exhaustion"] = True
        if self._paid_usage_seen:
            metadata["paid"] = self._paid_spend
            metadata["paid_spend"] = self._paid_spend
        if self._credits_remaining is not None and not self._hard_exhausted:
            metadata["credits_remaining"] = self._credits_remaining
        return QuotaSnapshot(
            provider=self.name,
            source=QuotaSource.OBSERVED,
            remaining=remaining,
            limit=max(self._allowance_limit, remaining or Decimal("0")),
            reset_at=next_monthly_reset(observed_at, reset_day=self._reset_day),
            observed_at=observed_at,
            unit_kind=UnitKind.CREDIT,
            display_unit="credits",
            metadata=metadata,
        )

    def _record_keyless_call(self, operation: UsageOperation) -> None:
        """Record one local keyless call for ``operation`` and prune entries older than 1 hour."""

        now = self._clock()
        cutoff = now - timedelta(hours=1)
        calls = self._keyless_calls.setdefault(operation, deque())
        while calls and calls[0] <= cutoff:
            calls.popleft()
        calls.append(now)

    def _keyless_snapshot(self, operation: UsageOperation = UsageOperation.SEARCH) -> QuotaSnapshot:
        """Project local rolling-hour observations for one public-tier operation pool."""

        now = self._clock()
        cutoff = now - timedelta(hours=1)
        calls = self._keyless_calls.setdefault(operation, deque())
        while calls and calls[0] <= cutoff:
            calls.popleft()
        remaining = max(Decimal("0"), _KEYLESS_HOURLY_LIMIT - Decimal(len(calls)))
        reset_at = calls[0] + timedelta(hours=1) if calls else now + timedelta(hours=1)
        return QuotaSnapshot(
            provider=self.name,
            source=QuotaSource.OBSERVED,
            remaining=remaining,
            limit=_KEYLESS_HOURLY_LIMIT,
            reset_at=reset_at,
            observed_at=now,
            unit_kind=UnitKind.REQUEST,
            display_unit="requests",
            metadata={
                "mode": _KEYLESS,
                "operation": operation.value,
                "window": "hourly",
                "per_second_limit": _KEYLESS_PER_SECOND_LIMIT,
                "scope": "shared_pool_local_observation",
            },
        )

    def _http_error(self, response: httpx.Response) -> ProviderOperationError:
        status = response.status_code
        code = "quota_exhausted" if status == 402 and self._auth()[0] == _KEYED else "http_error"
        retry_after = (
            self._runner._retry_after_seconds(response)
            if isinstance(self._runner, ResilientRunner)
            else None
        )
        details = (
            {"retry_after_seconds": math.ceil(retry_after)} if retry_after is not None else None
        )
        return self._error(
            code,
            f"HTTP {status}",
            retryable=status in RETRYABLE_STATUS_CODES,
            status=status,
            details=details,
        )

    def _error(
        self,
        code: str,
        message: str,
        *,
        retryable: bool = False,
        status: int | None = None,
        details: dict[str, Any] | None = None,
    ) -> ProviderOperationError:
        return ProviderOperationError(
            ProviderError(
                provider=self.name,
                code=code,
                message=message,
                retryable=retryable,
                status_code=status,
                details=details or {},
            )
        )
