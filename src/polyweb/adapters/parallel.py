"""Parallel provider adapter: direct HTTPX against ``api.parallel.ai``, no SDK.

Wire calls go through the shared :class:`ResilientRunner`; the API key is
resolved once via the process-wide provider secret resolver (absent
credentials fail closed) and travels as a per-request ``x-api-key`` header.
Responses normalize to the shared contracts: ``search_id`` / ``extract_id``
map to the usage request id; any final non-2xx status is a typed error and
malformed payloads are the redaction-safe, non-retryable ``invalid_response``.
"""

import logging
import math
import re
from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, cast

import httpx
from pydantic import SecretStr, ValidationError

from polyweb.adapters.base import ProviderAdapter, parse_error_record
from polyweb.infrastructure.borrowed_transport import BorrowedTransport
from polyweb.infrastructure.dates import month_start as _month_start
from polyweb.infrastructure.dates import parse_iso_datetime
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
    parse_decimal,
)
from polyweb.models.provider_limits import (
    AuthMode,
    Confidence,
    NativeUsageSnapshot,
    UsageSyncRequest,
    native_pool_id,
)
from polyweb.models.provider_options import ParallelSearchOptions

logger = logging.getLogger(__name__)

__all__ = ["ParallelAdapter"]

_NAME = "parallel"
_SEARCH_URL = "https://api.parallel.ai/v1/search"
_EXTRACT_URL = "https://api.parallel.ai/v1/extract"
_STATUS_ERROR_CODES = {
    400: "bad_request",
    401: "invalid_api_key",
    402: "insufficient_balance",
    403: "forbidden",
    422: "invalid_response",
}
#: Safe 402 message: names Parallel and reads as out of credits on every surface
#: (REST detail, MCP error text, and the Playground fetch banner).
PARALLEL_INSUFFICIENT_BALANCE = (
    "Parallel is out of credits (HTTP 402): no balance left on the account of this API key"
)
SEARCH_USD_BY_MODE: dict[str, Decimal] = {
    "turbo": Decimal("0.001"),
    "fast": Decimal("0.001"),
    "basic": Decimal("0.005"),
    "advanced": Decimal("0.005"),
    "extra_bundle": Decimal("0.001"),
}


def _month_end(value: datetime) -> datetime:
    if value.month == 12:
        return datetime(value.year + 1, 1, 1, tzinfo=UTC)
    return datetime(value.year, value.month + 1, 1, tzinfo=UTC)


def search_cost_usd(mode: str | None = None, extra_bundles: int = 0) -> Decimal:
    """Price a Parallel search using the documented mode and bundle table."""

    selected = "advanced" if mode in (None, "omitted") else mode
    if selected not in SEARCH_USD_BY_MODE:
        raise ValueError("unknown Parallel search mode")
    if extra_bundles < 0:
        raise ValueError("extra bundles must be non-negative")
    return SEARCH_USD_BY_MODE[selected] + SEARCH_USD_BY_MODE["extra_bundle"] * Decimal(
        extra_bundles
    )


def extract_cost_usd(url_count: int) -> Decimal:
    """Price Parallel extraction at one thousandth of a dollar per URL."""

    if url_count < 0:
        raise ValueError("url_count must be non-negative")
    return Decimal("0.001") * Decimal(url_count)


_INFERRED_MODES = ("turbo", "fast", "basic")
_ADDITIONAL_RESULTS_SKU = "sku_search_additional_results"


def _sku_tokens(item: Any) -> set[str]:
    """Split one reported SKU name into lowercase word tokens."""

    name = str(item.get("sku") or "") if isinstance(item, dict) else ""
    return {token for token in re.findall(r"[a-z0-9]+", name.lower()) if isinstance(token, str)}


def _mode_from_skus(skus: list[Any]) -> str | None:
    """Infer the billed search mode from whole SKU name tokens (e.g. ``SEARCH_QUERY_TURBO``)."""

    for item in skus:
        tokens = _sku_tokens(item)
        for candidate in _INFERRED_MODES:
            if candidate in tokens:
                return candidate
    return None


def _sku_count(skus: list[Any], matches: Callable[[Any], bool]) -> int | None:
    """Return the summed count of the SKUs that ``matches`` selects, or ``None`` if none do."""

    counts = [
        _whole_count(item.get("count")) for item in skus if isinstance(item, dict) and matches(item)
    ]
    return sum(counts) if counts else None


def _whole_count(value: Any) -> int:
    """Round a reported SKU count up to whole units; a bool or a missing count is zero."""

    if isinstance(value, bool) or value is None:
        return 0
    return math.ceil(float(value))


def usage_event_cost_usd(event: UsageEvent) -> Decimal | None:
    """Price one recorded Parallel SKU usage event from its mode, results, and URL count.

    A mode the caller chose is kept; a SKU name only fills in an omitted mode.
    Reported ``sku_search_additional_results`` and extract SKU counts take
    precedence over the requested bundle and URL counts. Return ``None`` when
    the event is not a SKU request event, carries an unknown legacy search
    mode, or has malformed pricing metadata.
    """

    metadata = event.metadata
    skus = metadata.get("skus")
    if event.unit_kind is not UnitKind.REQUEST or not isinstance(skus, list):
        return None
    try:
        if event.operation is UsageOperation.FETCH:
            urls = _sku_count(skus, lambda item: "extract" in _sku_tokens(item))
            return extract_cost_usd(urls if urls is not None else int(metadata.get("url_count", 1)))
        mode = metadata.get("mode")
        if mode in (None, "omitted"):
            mode = _mode_from_skus(skus) or mode
        if isinstance(mode, str) and mode not in SEARCH_USD_BY_MODE and mode != "omitted":
            return None
        extra = _sku_count(
            skus, lambda item: str(item.get("sku") or "").lower() == _ADDITIONAL_RESULTS_SKU
        )
        bundles = extra if extra is not None else int(metadata.get("extra_bundles", 0))
        return search_cost_usd(mode if isinstance(mode, str) else None, bundles)
    except (TypeError, ValueError):
        return None


def _search_mode(request: SearchRequest) -> str | None:
    """Return the Parallel search mode: the provider option first, then the request's mode."""

    options = request.provider_options.parallel if request.provider_options is not None else None
    if options is not None and options.mode is not None:
        return options.mode
    return request.mode


def request_cost_usd(request: SearchRequest | FetchRequest) -> Decimal:
    """Price one Parallel request locally from its mode, extra bundles, or URL count."""

    if isinstance(request, SearchRequest):
        return search_cost_usd(_search_mode(request), request.extra_bundles)
    return extract_cost_usd(request.url_count)


def parse_seed(value: Decimal | None) -> Decimal | None:
    """Validate an optional exact, non-negative local seed."""

    return None if value is None else parse_decimal(value)


class ParallelAdapter(ProviderAdapter):
    """Search, fetch, and cost-estimate operations against the Parallel API."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        runner: ResilientRunner | None = None,
        free_seed: Decimal | None = None,
        api_key: SecretStr | None = None,
    ) -> None:
        """Wrap the caller-owned ``client`` in the shared resilience runner."""
        resolved = api_key
        if resolved is None:
            raise self._error("configuration_error", "no Parallel API key configured")
        self._api_key = resolved.get_secret_value()
        self._http = httpx.AsyncClient(
            transport=BorrowedTransport(client, reassert_timeout=False),
            timeout=client.timeout,
            follow_redirects=client.follow_redirects,
            max_redirects=client.max_redirects,
        )
        self._runner = runner or ResilientRunner(client)
        self._free_seed = parse_seed(free_seed)
        self._spend = Decimal("0")
        self._soft_zero = False
        self._ledger_month = _month_start(datetime.now(UTC))
        self._hydrated_seed: Decimal | None = None
        self._hydrated_month: datetime | None = None

    async def aclose(self) -> None:
        await self._http.aclose()

    @property
    def name(self) -> str:
        return _NAME

    _CAPABILITIES = ProviderCapabilities(search=True, fetch=True, cost_estimate=True)

    @property
    def capabilities(self) -> ProviderCapabilities:
        return self._CAPABILITIES

    @property
    def limit_auth_mode(self) -> AuthMode:
        """Return the keyed rail this adapter instance uses for limit records."""

        return AuthMode.KEYED

    async def usage_snapshot(self, request: UsageSyncRequest) -> NativeUsageSnapshot | None:
        """Return the local seed ledger as the native USD observation.

        No vendor usage poll exists, so the seeded monthly ledger is the
        observation: remaining, allowance, and reset come from the existing
        local snapshot. An unseeded account reports no snapshot.
        """

        if self._free_seed is None:
            return None
        self._rollover_if_needed(datetime.now(UTC))
        quota = self._local_snapshot()
        source = "vendor_402" if self._soft_zero else "local_ledger"
        confidence = Confidence.OBSERVED if self._soft_zero else Confidence.ESTIMATED
        return NativeUsageSnapshot(
            pool_id=native_pool_id(self.name, AuthMode.KEYED, UnitKind.USD),
            provider=self.name,
            auth_mode=AuthMode.KEYED,
            native_unit=UnitKind.USD,
            observed_at=request.observed_at,
            source=source,
            confidence=confidence,
            remaining=quota.remaining,
            allowance=quota.limit,
            reset_at=quota.reset_at,
            credential_generation=request.credential_generation,
            rate_observations=[],
        )

    async def search(self, request: SearchRequest) -> SearchResponse:
        if request.extra_bundles:
            raise self._error(
                "bad_request",
                "Parallel /v1/search does not support extra_bundles",
            )
        response = await self._runner.run(
            self.name, lambda: self._request(_SEARCH_URL, self._search_body(request))
        )
        try:
            return self._search_response(request, self._normalize_response(response))
        except ProviderOperationError:
            raise
        except Exception:
            raise self._error("invalid_response", "malformed search response") from None

    def _parallel_search_options(self, request: SearchRequest) -> ParallelSearchOptions | None:
        provider_options = request.provider_options
        return None if provider_options is None else provider_options.parallel

    def _search_limit(self, request: SearchRequest) -> int:
        options = self._parallel_search_options(request)
        advanced = None if options is None else options.advanced_settings
        configured_limit = None if advanced is None else advanced.max_results
        return min(request.limit if configured_limit is None else configured_limit, 20)

    def _search_body(self, request: SearchRequest) -> dict[str, Any]:
        settings: dict[str, Any] = {"max_results": self._search_limit(request)}
        if request.domains:
            settings["source_policy"] = {"include_domains": list(request.domains)}
        if request.country_code is not None:
            settings["location"] = request.country_code.lower()
        body: dict[str, Any] = {
            "objective": request.query,
            "search_queries": [request.query],
            "advanced_settings": settings,
        }
        mode = _search_mode(request)
        if mode is not None:
            body["mode"] = mode

        options = self._parallel_search_options(request)
        if options is not None:
            overrides = options.model_dump(mode="json", exclude_none=True)
            advanced_overrides = overrides.pop("advanced_settings", None)
            body.update(overrides)
            if isinstance(advanced_overrides, dict):
                configured_limit = advanced_overrides.get("max_results")
                if isinstance(configured_limit, int):
                    advanced_overrides["max_results"] = min(configured_limit, 20)
                settings.update(advanced_overrides)
        return body

    async def _request(self, url: str, body: dict[str, Any]) -> httpx.Response:
        return await self._traced_http(
            "POST",
            url,
            lambda: self._http.post(url, headers={"x-api-key": self._api_key}, json=body),
        )

    def _search_response(self, request: SearchRequest, payload: dict[str, Any]) -> SearchResponse:
        request_id = self._require(payload, "search_id", str)
        results: list[SearchResult] = []
        parse_errors: list[dict[str, object]] = []
        for index, item in enumerate(self._require(payload, "results", list)):
            try:
                results.append(self._normalize_search_result(item))
            except ValidationError:
                parse_errors.append(parse_error_record(index))
            except ProviderOperationError as exc:
                if exc.error.code != "invalid_response":
                    raise
                parse_errors.append(parse_error_record(index))
        results = results[: self._search_limit(request)]
        # Usage validation stays outside item recovery: malformed vendor usage
        # is still fatal for the whole response.
        usage = self._usage_event(
            payload,
            UsageOperation.SEARCH,
            request_id,
            mode=_search_mode(request),
            extra_bundles=request.extra_bundles,
        )
        usage_gap: dict[str, Any] | None = None
        if parse_errors:
            if usage is not None:
                usage.metadata["parse_errors"] = parse_errors
            else:
                # No vendor usage: the record-only gap supplies the items and
                # never fabricates a monetary event.
                usage_gap = {"reason": "metering-unavailable", "parse_errors": parse_errors}
        return SearchResponse(
            query=request.query,
            provider=self.name,
            results=results,
            total_results=len(results),
            usage=usage,
            usage_gap=usage_gap,
            provider_metadata=self._provider_metadata(payload),
        )

    def _normalize_search_result(self, item: Any) -> SearchResult:
        if not isinstance(item, dict):
            raise self._error("invalid_response", "malformed search result item")
        url = item.get("url")
        if not isinstance(url, str) or not url:
            raise self._error("invalid_response", "malformed search result item")
        excerpts = item.get("excerpts")
        if not isinstance(excerpts, list) or any(not isinstance(e, str) for e in excerpts):
            raise self._error("invalid_response", "malformed search result item")
        return SearchResult(
            title=item.get("title") or "",
            url=cast(Any, url),
            # The joined excerpts are the snippet; repeating them in metadata
            # doubled the payload (POLYWEBMCP-84).
            snippet="\n\n".join(excerpts),
            published_at=parse_iso_datetime(item.get("publish_date")),
        )

    async def fetch(self, request: FetchRequest) -> FetchResponse:
        advanced_settings: dict[str, Any] = {"full_content": True}
        body: dict[str, Any] = {
            "urls": [str(request.url)],
            "advanced_settings": advanced_settings,
        }
        provider_options = request.provider_options
        options = None if provider_options is None else provider_options.parallel
        if options is not None:
            overrides = options.model_dump(mode="json", exclude_none=True)
            advanced_overrides = overrides.pop("advanced_settings", None)
            body.update(overrides)
            if isinstance(advanced_overrides, dict):
                advanced_settings.update(advanced_overrides)
        response = await self._runner.run(self.name, lambda: self._request(_EXTRACT_URL, body))
        try:
            return self._fetch_response(request, self._normalize_response(response))
        except ProviderOperationError:
            raise
        except Exception:
            raise self._error("invalid_response", "malformed fetch response") from None

    def _fetch_response(self, request: FetchRequest, payload: dict[str, Any]) -> FetchResponse:
        request_id = self._require(payload, "extract_id", str)
        match = self._matching_result(self._require(payload, "results", list), str(request.url))
        content = match.get("full_content")
        options = None if request.provider_options is None else request.provider_options.parallel
        extract_settings = None if options is None else options.advanced_settings
        if (
            not isinstance(content, str)
            and extract_settings is not None
            and extract_settings.full_content is False
        ):
            excerpts = match.get("excerpts")
            if isinstance(excerpts, list) and all(isinstance(item, str) for item in excerpts):
                content = "\n\n".join(excerpts)
        if not isinstance(content, str):
            raise self._error("invalid_response", "malformed fetch response")
        truncated = request.max_chars is not None and len(content) > request.max_chars
        if truncated:
            content = content[: request.max_chars]
        return FetchResponse(
            provider=self.name,
            document=FetchedDocument(
                url=request.url,
                content=content,
                title=match.get("title") if isinstance(match.get("title"), str) else None,
                fetched_at=datetime.now(UTC),
                metadata={
                    **(
                        {"publish_date": match["publish_date"]}
                        if isinstance(match.get("publish_date"), str)
                        else {}
                    ),
                    **(
                        {"excerpts": match["excerpts"]}
                        if isinstance(match.get("excerpts"), list) and match["excerpts"]
                        else {}
                    ),
                    **({"truncated": True} if truncated else {}),
                },
            ),
            usage=self._usage_event(
                payload,
                UsageOperation.FETCH,
                request_id,
                url_count=request.url_count,
            ),
            provider_metadata=self._provider_metadata(payload),
        )

    @staticmethod
    def _provider_metadata(payload: dict[str, Any]) -> dict[str, Any] | None:
        """Preserve documented response fields outside normalized results/usage."""
        metadata = {key: value for key, value in payload.items() if key not in {"results", "usage"}}
        return metadata or None

    def _matching_result(self, results: list[Any], target: str) -> dict[str, Any]:
        for item in results:
            if isinstance(item, dict) and str(item.get("url") or "") == target:
                return item
        raise self._error("fetch_failed", "no successful extraction result") from None

    async def estimate_cost(self, request: SearchRequest | FetchRequest) -> CostEstimate:
        units = request_cost_usd(request)
        if isinstance(request, SearchRequest):
            operation = UsageOperation.SEARCH
            notes = "mode-aware local estimate"
        else:
            operation = UsageOperation.FETCH
            notes = "estimated per extracted URL"
        return CostEstimate(
            provider=self.name,
            operation=operation,
            units=units,
            currency="USD",
            notes=notes,
        )

    def _normalize_response(self, response: httpx.Response) -> dict[str, Any]:
        if not 200 <= response.status_code < 300:
            status = response.status_code
            raise self._error(
                _STATUS_ERROR_CODES.get(status, "http_error"),
                PARALLEL_INSUFFICIENT_BALANCE if status == 402 else f"HTTP {status}",
                retryable=status in RETRYABLE_STATUS_CODES,
                status=status,
            ) from None
        payload = response.json()
        if not isinstance(payload, dict):
            raise self._error("invalid_response", "malformed response payload")
        return payload

    def _require(self, payload: dict[str, Any], key: str, expected: type) -> Any:
        value = payload.get(key)
        if not isinstance(value, expected):
            raise self._error("invalid_response", "malformed response payload")
        return value

    def _usage_event(
        self,
        payload: dict[str, Any],
        operation: UsageOperation,
        request_id: str | None,
        *,
        mode: str | None = None,
        extra_bundles: int = 0,
        url_count: int = 1,
    ) -> UsageEvent | None:
        """Sum documented ``usage`` SKU counts; malformed usage is invalid_response."""
        usage = payload.get("usage")
        if usage is None:
            return None
        if not isinstance(usage, list) or any(not isinstance(e, dict) for e in usage):
            raise self._error("invalid_response", "malformed usage in response")
        units = Decimal(0)
        skus: list[dict[str, object]] = []
        for entry in usage:
            count = entry.get("count")
            if isinstance(count, bool) or not isinstance(count, (int, float)):
                raise self._error("invalid_response", "malformed usage in response")
            sku = entry.get("sku", entry.get("name"))
            if not isinstance(sku, str) or not sku:
                raise self._error("invalid_response", "malformed usage in response")
            amount = Decimal(str(count))
            if not amount.is_finite() or amount < 0:
                raise self._error("invalid_response", "malformed usage in response")
            units += amount
            skus.append({"sku": sku, "count": amount})
        metadata: dict[str, Any] = {"skus": skus}
        if operation is UsageOperation.SEARCH:
            metadata.update({"mode": mode or "omitted", "extra_bundles": extra_bundles})
        else:
            metadata["url_count"] = url_count
        return UsageEvent(
            provider=self.name,
            operation=operation,
            units=units,
            unit_kind=UnitKind.REQUEST,
            display_unit="requests",
            observed_at=datetime.now(UTC),
            request_id=request_id,
            metadata=metadata,
        )

    async def quota(self) -> QuotaSnapshot | None:
        """Return the local opt-in seed ledger, never an OAuth balance poll."""

        if self._free_seed is None:
            return None
        self._rollover_if_needed(datetime.now(UTC))
        return self._local_snapshot()

    def set_free_seed(self, seed: Decimal | None) -> None:
        """Apply a validated local seed without changing provider capabilities."""

        parsed = parse_seed(seed)
        if parsed == self._free_seed:
            return
        self._free_seed = parsed
        self._spend = Decimal("0")
        self._soft_zero = False
        self._ledger_month = _month_start(datetime.now(UTC))
        self._hydrated_seed = None
        self._hydrated_month = None

    async def hydrate_quota(self, repository: Any) -> QuotaSnapshot | None:
        """Rebuild local spend from the current-month snapshot and USD ledger.

        A newer manual record outranks the local ledger: the spend becomes the
        seed minus the recorded remaining, plus the spend recorded after it.
        """

        if self._free_seed is None:
            return None
        now = datetime.now(UTC)
        month_start = _month_start(now)
        self._rollover_if_needed(now)
        if self._hydrated_seed == self._free_seed and self._hydrated_month == month_start:
            return None
        snapshot = await repository.latest_quota(self.name)
        events = await repository.list_provider_usage(provider=self.name)
        current_events = [
            event
            for event in events
            if event.observed_at >= month_start and event.status.value == "success"
        ]
        ledger_spend = sum((self._event_spend(event) for event in current_events), Decimal("0"))
        expired = snapshot is not None and self._snapshot_expired(snapshot, now)
        snapshot_spend = Decimal("0") if expired else self._snapshot_spend(snapshot)
        later_spend = sum(
            (
                self._event_spend(event)
                for event in current_events
                if snapshot is None or event.observed_at > snapshot.observed_at
            ),
            Decimal("0"),
        )
        manual = (
            snapshot is not None and not expired and snapshot.metadata.get("manual_anchor") is True
        )
        self._spend = (
            snapshot_spend + later_spend
            if manual
            else max(ledger_spend, snapshot_spend + later_spend)
        )
        self._soft_zero = bool(
            snapshot is not None
            and not expired
            and later_spend == Decimal("0")
            and (
                bool(snapshot.metadata.get("soft_zero", False))
                or snapshot.metadata.get("exhaustion_status") == 402
            )
        )
        self._hydrated_seed = self._free_seed
        self._hydrated_month = month_start
        return self._local_snapshot()

    def record_success_spend(self, amount: Decimal) -> QuotaSnapshot | None:
        """Record successful local spend, materializing only seeded balances."""

        parsed = parse_decimal(amount)
        if self._free_seed is None:
            return None
        self._rollover_if_needed(datetime.now(UTC))
        self._spend += parsed
        self._soft_zero = False
        return self._local_snapshot()

    def quota_after_success(
        self, response: object, *, operation: UsageOperation | None = None
    ) -> QuotaSnapshot | None:
        usage = getattr(response, "usage", None)
        reported = getattr(usage, "operation", None)
        selected = operation or (
            reported if isinstance(reported, UsageOperation) else UsageOperation.SEARCH
        )
        amount = self._project_success_spend(usage, selected)
        return self.record_success_spend(amount)

    @staticmethod
    def _project_success_spend(usage: object, operation: UsageOperation) -> Decimal:
        if isinstance(usage, UsageEvent):
            reported = usage_event_cost_usd(usage)
            if reported is not None:
                return reported
        metadata = getattr(usage, "metadata", {})
        if not isinstance(metadata, dict):
            metadata = {}
        if operation is UsageOperation.FETCH:
            count = metadata.get("url_count", 1)
            return extract_cost_usd(int(count))
        mode = metadata.get("mode")
        bundles = metadata.get("extra_bundles", 0)
        if isinstance(mode, str) and mode not in SEARCH_USD_BY_MODE and mode != "omitted":
            logger.warning("skipping Parallel usage with unknown legacy mode: %s", mode)
            return Decimal("0")
        try:
            return search_cost_usd(mode if isinstance(mode, str) else None, int(bundles))
        except (TypeError, ValueError):
            logger.warning("skipping malformed Parallel usage pricing metadata")
            return Decimal("0")

    def quota_after_error(self, status: int | None) -> QuotaSnapshot | None:
        if status != 402:
            return None
        observed_at = datetime.now(UTC)
        if self._free_seed is not None:
            self._rollover_if_needed(observed_at)
            self._soft_zero = True
        return QuotaSnapshot(
            provider=self.name,
            source=QuotaSource.OBSERVED,
            remaining=Decimal("0"),
            limit=self._free_seed,
            reset_at=_month_end(observed_at),
            observed_at=observed_at,
            unit_kind=UnitKind.USD,
            display_unit="USD",
            metadata={
                "soft_zero": True,
                "window": "monthly",
                "exhaustion": True,
                "exhaustion_status": 402,
            },
        )

    def _rollover_if_needed(self, now: datetime) -> None:
        month = _month_start(now)
        if month != self._ledger_month:
            self._ledger_month = month
            self._spend = Decimal("0")
            self._soft_zero = False
            self._hydrated_month = None

    @staticmethod
    def _event_spend(event: UsageEvent) -> Decimal:
        if event.unit_kind is UnitKind.USD:
            return event.units
        cost = usage_event_cost_usd(event)
        if cost is not None:
            return cost
        if event.unit_kind is UnitKind.REQUEST and isinstance(event.metadata.get("skus"), list):
            logger.warning(
                "skipping Parallel usage with unknown legacy mode or malformed pricing metadata"
            )
        return Decimal("0")

    def _snapshot_spend(self, snapshot: QuotaSnapshot | None) -> Decimal:
        if snapshot is None or snapshot.remaining is None or self._free_seed is None:
            return Decimal("0")
        return max(Decimal("0"), self._free_seed - snapshot.remaining)

    @staticmethod
    def _snapshot_expired(snapshot: QuotaSnapshot, now: datetime) -> bool:
        return _month_start(snapshot.observed_at) != _month_start(now) or (
            snapshot.reset_at is not None and now >= snapshot.reset_at
        )

    def _local_snapshot(self) -> QuotaSnapshot:
        seed = self._free_seed
        assert seed is not None
        remaining = Decimal("0") if self._soft_zero else max(Decimal("0"), seed - self._spend)
        observed_at = datetime.now(UTC)
        source = QuotaSource.OBSERVED if self._soft_zero else QuotaSource.ESTIMATED
        metadata: dict[str, Any] = {"soft_zero": self._soft_zero, "window": "monthly"}
        if self._soft_zero:
            metadata["exhaustion"] = True
            metadata["exhaustion_status"] = 402
        return QuotaSnapshot(
            provider=self.name,
            source=source,
            remaining=remaining,
            limit=seed,
            reset_at=_month_end(observed_at),
            observed_at=observed_at,
            unit_kind=UnitKind.USD,
            display_unit="USD",
            metadata=metadata,
        )

    def _error(
        self, code: str, message: str, *, retryable: bool = False, status: int | None = None
    ) -> ProviderOperationError:
        error = ProviderError(
            provider=self.name, code=code, message=message, retryable=retryable, status_code=status
        )
        return ProviderOperationError(error)
