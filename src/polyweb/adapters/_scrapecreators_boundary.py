"""Pure ScrapeCreators HTTP boundary parser, error normalizer, and observation splitter.

Performs zero I/O. Enforces the fixed HTTPS vendor host before authentication,
parses each HTTP response body at most once (including ``text/plain`` JSON on
``/v1/account/credit-balance``), separates outcome/billing/quota observations,
and builds redacted typed :class:`ProviderOperationError` values with safe
status, scope, and nonnegative whole-second ``retry_after_seconds``.
"""

from __future__ import annotations

import email.utils
import json
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Final, Literal
from urllib.parse import urlsplit

import httpx

from polyweb.adapters._scrapecreators_support import (
    SCRAPECREATORS_API_HOST,
    ScrapeCreatorsNotFoundError,
    ScrapeCreatorsPayloadError,
)
from polyweb.infrastructure import secret_redaction as _sr
from polyweb.infrastructure.logging import redact_secrets
from polyweb.infrastructure.resilience import ProviderOperationError
from polyweb.infrastructure.secret_redaction import REDACTED, redact_credentials
from polyweb.models.contracts import (
    ProviderError,
    QuotaSnapshot,
    QuotaSource,
    UnitKind,
    UsageEvent,
    UsageOperation,
)
from polyweb.models.provider_names import ProviderName

__all__ = [
    "SCRAPECREATORS_PROVIDER",
    "ScrapeCreatorsBillingObservation",
    "ScrapeCreatorsParsedResponse",
    "ScrapeCreatorsQuotaObservation",
    "assert_fixed_scrapecreators_url",
    "build_scrapecreators_usage_and_gap",
    "parse_retry_after_seconds",
    "parse_scrapecreators_credit_balance",
    "parse_scrapecreators_response",
    "payload_billing_details",
    "scrapecreators_error",
    "scrapecreators_payload_error",
    "scrapecreators_redirect_error",
    "scrapecreators_transport_error",
    "scrapecreators_validation_error",
]

SCRAPECREATORS_PROVIDER: Final[str] = ProviderName.SCRAPECREATORS.value

_PRE_SEND_TRANSPORT_ERRORS: Final[tuple[type[BaseException], ...]] = (
    httpx.ConnectError,
    httpx.ConnectTimeout,
    httpx.PoolTimeout,
)
_TEAM_402_ERROR_CODES: Final[frozenset[str]] = frozenset(
    {
        "insufficient_credits",
        "out_of_credits",
        "credit_balance_exhausted",
        "team_credits_exhausted",
    }
)
_PER_KEY_402_ERROR_CODE: Final[str] = "api_key_credit_limit_exceeded"
_URL_QUERY_RE: Final[re.Pattern[str]] = re.compile(r"https?://[^\s'\"<>]+", re.IGNORECASE)
_SC_KEY_RE: Final[re.Pattern[str]] = re.compile(r"\bsc_(?:live_|mock|test_)?[A-Za-z0-9_-]{12,}\b")
_HTML_TAG_RE: Final[re.Pattern[str]] = re.compile(r"<[/!]?[a-zA-Z][^>]*>")
_GENERIC_404: Final[frozenset[str]] = frozenset(
    {"404", "404 not found", "not found", "not_found", "resource not found", REDACTED.lower()}
)


@dataclass(frozen=True, slots=True)
class ScrapeCreatorsBillingObservation:
    """Billing facts extracted once at the HTTP boundary (never exposed publicly)."""

    credits_charged: int | None
    credits_charged_present: bool
    credits_charged_malformed: bool
    upstream_cached: bool
    cached_at: str | None
    cached_at_malformed: bool = False


@dataclass(frozen=True, slots=True)
class ScrapeCreatorsQuotaObservation:
    """Remaining-credit observation extracted once from an upstream payload."""

    credits_remaining: int
    source: Literal["inline", "credit_balance"]
    observed_at: datetime

    def to_quota_snapshot(self, *, provider: str = SCRAPECREATORS_PROVIDER) -> QuotaSnapshot:
        """Project this observation into a cache-only :class:`QuotaSnapshot`."""
        quota_source = (
            QuotaSource.AUTHORITATIVE if self.source == "credit_balance" else QuotaSource.OBSERVED
        )
        return QuotaSnapshot(
            provider=provider,
            source=quota_source,
            remaining=Decimal(self.credits_remaining),
            limit=None,
            reset_at=None,
            observed_at=self.observed_at,
            unit_kind=UnitKind.CREDIT,
            display_unit="credits",
            metadata={"scope": "team", "source": self.source},
        )


@dataclass(frozen=True, slots=True)
class ScrapeCreatorsParsedResponse:
    """Single-parse boundary envelope separating payload, billing, quota, and error."""

    status_code: int
    payload: Any
    json_valid: bool
    billing: ScrapeCreatorsBillingObservation
    quota: ScrapeCreatorsQuotaObservation | None
    retry_after_seconds: int | None
    error: ProviderOperationError | None


def scrapecreators_error(
    code: str,
    message: str,
    *,
    retryable: bool = False,
    status_code: int | None = None,
    details: dict[str, Any] | None = None,
) -> ProviderOperationError:
    """Build one redacted, typed :class:`ProviderOperationError` for ScrapeCreators."""
    return ProviderOperationError(
        ProviderError(
            provider=SCRAPECREATORS_PROVIDER,
            code=code,
            message=message,
            retryable=retryable,
            status_code=status_code,
            details=dict(details) if details is not None else {},
        )
    )


def assert_fixed_scrapecreators_url(url: str) -> None:
    """Fail closed unless ``url`` targets the fixed HTTPS ScrapeCreators API host."""
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError:
        raise scrapecreators_error(
            "configuration_error",
            "refusing ScrapeCreators request outside fixed HTTPS vendor host",
            details={"scope": "upstream"},
        ) from None
    host = (parsed.hostname or "").lower()
    path = parsed.path or ""
    if (
        parsed.scheme.lower() != "https"
        or host != SCRAPECREATORS_API_HOST
        or port not in (None, 443)
        or parsed.username is not None
        or parsed.password is not None
        or not path.startswith("/")
        or ".." in path.split("/")
    ):
        raise scrapecreators_error(
            "configuration_error",
            "refusing ScrapeCreators request outside fixed HTTPS vendor host",
            details={"scope": "upstream"},
        )


def parse_retry_after_seconds(headers: Mapping[str, str], now: datetime) -> int | None:
    """Parse ``Retry-After`` (seconds or HTTP-date) into whole seconds without shortening."""
    raw = _header_ci(headers, "retry-after")
    if raw is None:
        return None
    text = raw.strip()
    if not text:
        return None
    try:
        numeric = float(text)
    except (ValueError, OverflowError):
        numeric = None
    if numeric is not None:
        if not math.isfinite(numeric) or numeric < 0:
            return None
        return math.ceil(numeric)
    try:
        target = email.utils.parsedate_to_datetime(text)
    except (TypeError, ValueError, OverflowError):
        return None
    if target.tzinfo is None:
        target = target.replace(tzinfo=UTC)
    now_utc = now.astimezone(UTC) if now.tzinfo is not None else now.replace(tzinfo=UTC)
    delta = (target.astimezone(UTC) - now_utc).total_seconds()
    if not math.isfinite(delta):
        return None
    return math.ceil(max(0.0, delta))


def _header_ci(headers: Mapping[str, str], name: str) -> str | None:
    direct = headers.get(name)
    if direct is not None:
        return direct
    target = name.lower()
    for key, value in headers.items():
        if key.lower() == target:
            return value
    return None


def _strict_nonneg_int(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _decode_json_once(content: bytes) -> tuple[Any, bool]:
    """Decode JSON bytes once regardless of Content-Type (supports ``text/plain`` JSON)."""
    if not content or not content.strip():
        return None, False
    try:
        return json.loads(content.decode("utf-8")), True
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return None, False


def _extract_billing(payload: Any) -> ScrapeCreatorsBillingObservation:
    if not isinstance(payload, Mapping):
        return ScrapeCreatorsBillingObservation(
            credits_charged=None,
            credits_charged_present=False,
            credits_charged_malformed=False,
            upstream_cached=False,
            cached_at=None,
        )
    present = "credits_charged" in payload
    charged = _strict_nonneg_int(payload.get("credits_charged")) if present else None
    malformed = present and charged is None
    raw_cached_at = payload.get("cached_at")
    cached_at = (
        raw_cached_at.strip() if isinstance(raw_cached_at, str) and raw_cached_at.strip() else None
    )
    cached_at_malformed = "cached_at" in payload and raw_cached_at is not None and cached_at is None
    return ScrapeCreatorsBillingObservation(
        credits_charged=charged,
        credits_charged_present=present,
        credits_charged_malformed=malformed,
        upstream_cached=payload.get("cached") is True,
        cached_at=cached_at,
        cached_at_malformed=cached_at_malformed,
    )


def _extract_inline_quota(payload: Any, *, now: datetime) -> ScrapeCreatorsQuotaObservation | None:
    if not isinstance(payload, Mapping):
        return None
    remaining = _strict_nonneg_int(payload.get("credits_remaining"))
    if remaining is None:
        return None
    return ScrapeCreatorsQuotaObservation(
        credits_remaining=remaining,
        source="inline",
        observed_at=now,
    )


def scrapecreators_redirect_error(status_code: int) -> ProviderOperationError:
    """Return a redacted error for any rejected 3xx HTTP redirect (never reflects Location)."""
    return scrapecreators_error(
        "redirect_rejected",
        "ScrapeCreators HTTP redirect rejected",
        retryable=False,
        status_code=status_code,
        details={"scope": "upstream"},
    )


def _classify_402(payload: Any) -> ProviderOperationError:
    raw_err = payload.get("error") if isinstance(payload, Mapping) else None
    norm = raw_err.strip().lower() if isinstance(raw_err, str) else ""
    if norm == _PER_KEY_402_ERROR_CODE:
        return scrapecreators_error(
            _PER_KEY_402_ERROR_CODE,
            "ScrapeCreators API key credit limit exceeded",
            retryable=False,
            status_code=402,
            details={"scope": "key", "reason": _PER_KEY_402_ERROR_CODE},
        )
    if norm in _TEAM_402_ERROR_CODES:
        return scrapecreators_error(
            "quota_exhausted",
            "ScrapeCreators team credits exhausted",
            retryable=False,
            status_code=402,
            details={"scope": "team", "reason": norm},
        )
    return scrapecreators_error(
        "quota_exhausted",
        "ScrapeCreators credit or payment error",
        retryable=False,
        status_code=402,
        details={"scope": "unknown"},
    )


def _retry_details(scope: str, retry_after: int | None) -> dict[str, Any]:
    details: dict[str, Any] = {"scope": scope}
    if retry_after is not None:
        details["retry_after_seconds"] = retry_after
    return details


_SIMPLE_HTTP_ERRORS: Final[dict[int, tuple[str, str, dict[str, Any]]]] = {
    400: (
        "bad_request",
        "ScrapeCreators rejected the request parameters",
        {"scope": "request", "invalid_request": True},
    ),
    401: ("invalid_api_key", "ScrapeCreators rejected the API key", {"scope": "credential"}),
    403: ("forbidden", "ScrapeCreators access forbidden", {"scope": "access"}),
    422: (
        "bad_request",
        "ScrapeCreators rejected the request parameters",
        {"scope": "request", "invalid_request": True},
    ),
}
_RETRYABLE_5XX_MESSAGES: Final[dict[int, str]] = {
    500: "ScrapeCreators internal server error",
    503: "ScrapeCreators service temporarily unavailable",
}


def _not_found_message(payload: Any) -> str:
    base = "ScrapeCreators target resource not found"
    if not isinstance(payload, Mapping):
        return base
    blocked = (_HTML_TAG_RE, _URL_QUERY_RE, _SC_KEY_RE, _sr.VENDOR_TOKEN_RE, _sr.PEM_BLOCK_RE)
    for key in ("message", "detail", "error"):
        raw = payload.get(key)
        if not isinstance(raw, str) or len(raw) > 2_000 or not (s := " ".join(raw.split())):
            continue
        if any(p.search(s) for p in blocked) or redact_credentials(redact_secrets(s)) != s:
            continue
        out = s[:160].rstrip()
        low = out.rstrip(".").lower()
        if low and low not in _GENERIC_404 and not low.endswith("target resource not found"):
            return f"{base}: {out}"
    return base


def _classify_http_error(
    status: int, payload: Any, retry_after: int | None
) -> ProviderOperationError:
    if 300 <= status < 400:
        return scrapecreators_redirect_error(status)
    if status == 402:
        return _classify_402(payload)
    if status == 404:
        return scrapecreators_error(
            "not_found", _not_found_message(payload), status_code=404, details={"scope": "resource"}
        )
    if status == 429:
        return scrapecreators_error(
            "rate_limited",
            "ScrapeCreators rate limit exceeded",
            retryable=False,
            status_code=429,
            details=_retry_details("rate_limit", retry_after),
        )
    if (simple := _SIMPLE_HTTP_ERRORS.get(status)) is not None:
        code, message, details = simple
        return scrapecreators_error(code, message, status_code=status, details=details)
    if (retry_msg := _RETRYABLE_5XX_MESSAGES.get(status)) is not None:
        return scrapecreators_error(
            "http_error",
            retry_msg,
            retryable=True,
            status_code=status,
            details=_retry_details("upstream", retry_after),
        )
    return scrapecreators_error(
        "http_error",
        f"ScrapeCreators returned HTTP {status}",
        retryable=False,
        status_code=status,
        details={"scope": "upstream"},
    )


def parse_scrapecreators_response(
    response: httpx.Response, *, now: datetime
) -> ScrapeCreatorsParsedResponse:
    """Parse one ScrapeCreators HTTP response once and split payload, billing, quota, and error."""
    status = response.status_code
    retry_after = parse_retry_after_seconds(response.headers, now)
    if 300 <= status < 400:
        return ScrapeCreatorsParsedResponse(
            status_code=status,
            payload=None,
            json_valid=False,
            billing=_extract_billing(None),
            quota=None,
            retry_after_seconds=retry_after,
            error=scrapecreators_redirect_error(status),
        )
    payload, json_valid = _decode_json_once(response.content)
    billing = _extract_billing(payload)
    quota = _extract_inline_quota(payload, now=now)
    if status < 200 or status >= 300:
        return ScrapeCreatorsParsedResponse(
            status_code=status,
            payload=payload,
            json_valid=json_valid,
            billing=billing,
            quota=quota,
            retry_after_seconds=retry_after,
            error=_classify_http_error(status, payload, retry_after),
        )
    if not json_valid:
        return ScrapeCreatorsParsedResponse(
            status_code=status,
            payload=None,
            json_valid=False,
            billing=billing,
            quota=None,
            retry_after_seconds=retry_after,
            error=scrapecreators_error(
                "invalid_response",
                "ScrapeCreators returned malformed JSON",
                retryable=False,
                status_code=status,
                details={"scope": "upstream"},
            ),
        )
    return ScrapeCreatorsParsedResponse(
        status_code=status,
        payload=payload,
        json_valid=True,
        billing=billing,
        quota=quota,
        retry_after_seconds=retry_after,
        error=None,
    )


def parse_scrapecreators_credit_balance(
    response: httpx.Response, *, now: datetime
) -> ScrapeCreatorsQuotaObservation:
    """Parse ``GET /v1/account/credit-balance`` (including ``text/plain`` JSON) once at boundary."""
    parsed = parse_scrapecreators_response(response, now=now)
    if parsed.error is not None:
        raise parsed.error
    if (
        not isinstance(parsed.payload, Mapping)
        or parsed.payload.get("success") is False
        or (isinstance(parsed.payload.get("error"), str) and parsed.payload["error"].strip())
    ):
        raise scrapecreators_error(
            "invalid_response",
            "ScrapeCreators credit-balance payload is invalid",
            retryable=False,
            status_code=parsed.status_code,
            details={"scope": "account"},
        )
    credit_count = _strict_nonneg_int(parsed.payload.get("creditCount"))
    if credit_count is None:
        raise scrapecreators_error(
            "invalid_response",
            "ScrapeCreators credit-balance response is missing a valid creditCount",
            retryable=False,
            status_code=parsed.status_code,
            details={"scope": "account"},
        )
    return ScrapeCreatorsQuotaObservation(
        credits_remaining=credit_count,
        source="credit_balance",
        observed_at=now,
    )


def scrapecreators_transport_error(exc: httpx.TransportError) -> ProviderOperationError:
    """Map an HTTPX transport error onto a redacted, non-leaking typed provider error."""
    phase = "pre_send" if isinstance(exc, _PRE_SEND_TRANSPORT_ERRORS) else "post_send"
    if isinstance(exc, httpx.TimeoutException):
        code = "timeout_error"
        message = (
            "ScrapeCreators connection timed out"
            if phase == "pre_send"
            else "ScrapeCreators request timed out"
        )
    else:
        code = "network_error"
        message = (
            "ScrapeCreators connection failed"
            if phase == "pre_send"
            else "ScrapeCreators transport error"
        )
    return scrapecreators_error(
        code,
        message,
        retryable=False,
        status_code=None,
        details={"scope": "transport", "dispatch_phase": phase},
    )


def scrapecreators_validation_error(
    exc: ValueError, *, secret: str | None = None
) -> ProviderOperationError:
    """Convert pre-wire request validation errors into redacted ``bad_request`` errors."""
    raw = str(exc).strip()
    cleaned = redact_secrets(raw, secrets=(secret,) if secret else ())
    cleaned = redact_credentials(cleaned)
    cleaned = _SC_KEY_RE.sub(REDACTED, cleaned)
    cleaned = _URL_QUERY_RE.sub(REDACTED, cleaned)
    if not cleaned or len(cleaned) > 240:
        cleaned = "invalid ScrapeCreators request parameters"
    return scrapecreators_error(
        "bad_request",
        cleaned,
        retryable=False,
        status_code=400,
        details={"scope": "request", "invalid_request": True},
    )


def payload_billing_details(
    scope: str, billing: ScrapeCreatorsBillingObservation
) -> dict[str, Any]:
    """Build error details preserving confirmed credit charges or billing gaps."""
    details: dict[str, Any] = {"scope": scope}
    if billing.credits_charged is not None and billing.credits_charged > 0:
        details["native_credits"] = billing.credits_charged
        details["charged_document"] = True
    elif billing.credits_charged is None:
        details["billing_gap"] = "malformed" if billing.credits_charged_malformed else "missing"
    return details


def scrapecreators_payload_error(
    exc: ScrapeCreatorsPayloadError,
    *,
    status_code: int,
    billing: ScrapeCreatorsBillingObservation,
) -> ProviderOperationError:
    """Map a 2xx payload/not-found failure into a redacted error preserving confirmed charges."""
    if isinstance(exc, ScrapeCreatorsNotFoundError):
        code, scope, message = "not_found", "resource", "ScrapeCreators target resource not found"
    else:
        code, scope, message = (
            "invalid_response",
            "upstream",
            "ScrapeCreators returned an invalid response",
        )
    return scrapecreators_error(
        code,
        message,
        retryable=False,
        status_code=status_code,
        details=payload_billing_details(scope, billing),
    )


def build_scrapecreators_usage_and_gap(
    operation: UsageOperation,
    *,
    wire_max_credits: int,
    billing: ScrapeCreatorsBillingObservation,
    now: datetime,
    parse_errors: Sequence[dict[str, object]] = (),
) -> tuple[UsageEvent | None, dict[str, Any] | None]:
    """Emit authoritative ``UsageEvent`` when billed credits are valid, else a conservative gap."""
    if billing.credits_charged is not None:
        metadata: dict[str, Any] = {}
        if billing.upstream_cached:
            metadata["upstream_cached"] = True
        if parse_errors:
            metadata["parse_errors"] = list(parse_errors)
        return (
            UsageEvent(
                provider=SCRAPECREATORS_PROVIDER,
                operation=operation,
                units=Decimal(billing.credits_charged),
                unit_kind=UnitKind.CREDIT,
                display_unit="credits",
                observed_at=now,
                metadata=metadata,
            ),
            None,
        )
    gap: dict[str, Any] = {
        "reason": (
            "malformed-credits-charged"
            if billing.credits_charged_malformed
            else "missing-credits-charged"
        ),
        "estimated": True,
        "units": wire_max_credits,
        "currency": "CREDIT",
    }
    if parse_errors:
        gap["parse_errors"] = list(parse_errors)
    return None, gap
