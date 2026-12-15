"""OpenRouter SystemOne (Jev) adapter for Serper search-intent vertical routing.

Calls ``POST {base_url}/api/alpha/decisions`` (default ``https://openrouter.ai``,
automatically intercepted by ``POLYWEB_PROVIDER_MOCK_URL`` in mock mode) to map
a search query to one of the nine Serper Google Search verticals.

Every failure path is strictly fail-open: missing credentials, timeouts, HTTP or
transport errors, malformed responses, unknown choices, or confidence below the
configured threshold return ``search_type="search"`` with a structured
``fallback_reason`` so a search request never fails because of intent routing.
"""

from __future__ import annotations

import asyncio
import math
import time
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import dataclass
from ipaddress import ip_address
from typing import Final, cast
from urllib.parse import urlsplit

import httpx

from polyweb.adapters.cache_classifier import (
    DECISIONS_PATH,
    DEFAULT_JEV_MODEL,
    DEFAULT_OPENROUTER_BASE_URL,
    MAX_QUERY_CHARS,
)
from polyweb.models.cache import validate_cache_endpoint_url
from polyweb.models.provider_options import SerperSearchType

DEFAULT_SERPER_INTENT_MODEL: Final[str] = DEFAULT_JEV_MODEL
DEFAULT_SERPER_INTENT_MIN_CONFIDENCE: Final[float] = 0.70
DEFAULT_SERPER_INTENT_TIMEOUT_MS: Final[int] = 800
DEFAULT_SEARCH_TYPE: Final[SerperSearchType] = "search"

SERPER_SEARCH_TYPE_CRITERIA: Final[dict[SerperSearchType, str]] = {
    "search": (
        "General web search, documentation, facts, explanations, or mixed informational queries."
    ),
    "news": "Breaking news, current events, recent headlines, announcements, or journalism.",
    "images": (
        "Explicit requests for photos, pictures, wallpapers, logos, diagrams, or visual images."
    ),
    "videos": (
        "Explicit requests for videos, tutorials to watch, clips, trailers, or YouTube content."
    ),
    "scholar": (
        "Academic papers, peer-reviewed research, citations, arXiv/DOI studies, or scholarly work."
    ),
    "patents": "Patents, patent filings, USPTO/EPO/WIPO numbers, prior art, or invention claims.",
    "shopping": (
        "Buying products, comparing prices, deals, store listings, or e-commerce shopping."
    ),
    "places": ("Local businesses, restaurants, hotels, opening hours, reviews, or nearby places."),
    "maps": "Geographic locations, addresses, coordinates, directions, routes, or map lookups.",
}
SERPER_SEARCH_TYPES: Final[frozenset[str]] = frozenset(SERPER_SEARCH_TYPE_CRITERIA)

_SEARCH_TYPE_INSTRUCTIONS: Final[str] = (
    "Select the best Google Search vertical (Serper search_type) for this query. "
    "Default to 'search' unless the query clearly targets a specialized vertical."
)
_MAX_UPSTREAM_MODEL_CHARS: Final[int] = 256


@dataclass(frozen=True, slots=True)
class SearchIntentDecision:
    """Typed Serper search-intent classification result."""

    search_type: SerperSearchType
    confidence: float
    model: str
    latency_ms: float
    fallback_reason: str | None = None


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 0x20 or 0x7F <= ord(ch) <= 0x9F or ch in "\u2028\u2029" for ch in value)


def _clean_model(model: str) -> str | None:
    if not isinstance(model, str) or _has_control_chars(model):
        return None
    cleaned = model.strip()
    if not cleaned or len(cleaned) > _MAX_UPSTREAM_MODEL_CHARS or not cleaned.isascii():
        return None
    return cleaned


def _validate_optional_api_key(raw_key: str | None) -> tuple[str | None, bool]:
    """Validate an optional API key; returns ``(cleaned_key, is_valid)``."""
    if raw_key is None:
        return None, True
    if not isinstance(raw_key, str) or _has_control_chars(raw_key):
        return None, False
    cleaned = raw_key.strip()
    if not cleaned:
        return None, True
    if not cleaned.isascii() or any(ch.isspace() for ch in cleaned):
        return None, False
    return cleaned, True


def _endpoint_origin(url: str) -> tuple[str, str, int] | None:
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError:
        return None
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        return None
    host = (parsed.hostname or "").strip().strip("[]").rstrip(".").lower()
    if not host:
        return None
    with suppress(ValueError):
        host = str(ip_address(host))
    resolved_port = port if port is not None else (443 if scheme == "https" else 80)
    return (scheme, host, resolved_port)


def resolve_intent_endpoint_url(base_url: str | None, *, allow_private: bool = True) -> str | None:
    """Resolve and validate a SystemOne/OpenRouter Decisions URL (SEC-13 SSRF-checked).

    Accepts a bare origin/base URL, a ``/api`` suffix, a ``/decisions`` suffix,
    or a full ``/api/alpha/decisions`` endpoint URL.
    """
    raw = DEFAULT_OPENROUTER_BASE_URL if base_url is None else base_url
    if not isinstance(raw, str):
        return None
    try:
        validated = validate_cache_endpoint_url(raw, allow_private=allow_private)
    except ValueError:
        return None
    if validated is None:
        return None
    path = urlsplit(validated).path.rstrip("/")
    if path.endswith(DECISIONS_PATH) or path.endswith("/decisions"):
        return validated
    if path.endswith("/api"):
        return f"{validated}/alpha/decisions"
    return f"{validated}{DECISIONS_PATH}"


def _parse_unit_float(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        parsed = float(value)
    except OverflowError:
        return None
    if not math.isfinite(parsed) or not (0.0 <= parsed <= 1.0):
        return None
    return 0.0 if parsed == 0.0 else parsed


def _parse_confidence(raw_conf: object, raw_probs: object) -> float | None:
    if raw_conf is not None:
        return _parse_unit_float(raw_conf)
    if not isinstance(raw_probs, Mapping) or not raw_probs:
        return None
    probs: list[float] = []
    for key, val in raw_probs.items():
        if not isinstance(key, str) or not key.strip():
            return None
        parsed = _parse_unit_float(val)
        if parsed is None:
            return None
        probs.append(parsed)
    k = len(probs)
    if k == 1:
        return probs[0]
    return round(min(1.0, max(0.0, (max(probs) - 1.0 / k) / (1.0 - 1.0 / k))), 4)


def _fallback(
    *,
    model: str,
    latency_ms: float,
    reason: str,
    confidence: float = 0.0,
) -> SearchIntentDecision:
    return SearchIntentDecision(
        search_type=DEFAULT_SEARCH_TYPE,
        confidence=confidence,
        model=model,
        latency_ms=latency_ms,
        fallback_reason=reason,
    )


def _parse_intent_response(
    body: object,
    *,
    requested_model: str,
    min_confidence: float,
    latency_ms: float,
) -> SearchIntentDecision:
    if not isinstance(body, Mapping):
        return _fallback(model=requested_model, latency_ms=latency_ms, reason="invalid_response")
    raw_model = body.get("model")
    resolved_model = _clean_model(raw_model) if isinstance(raw_model, str) else None
    model = resolved_model or requested_model

    answers = body.get("answers")
    if not isinstance(answers, Mapping):
        return _fallback(model=model, latency_ms=latency_ms, reason="invalid_response")
    ans = answers.get("search_type")
    if not isinstance(ans, Mapping) or ans.get("type") != "choice":
        return _fallback(model=model, latency_ms=latency_ms, reason="invalid_response")

    raw_choice = ans.get("choice")
    if not isinstance(raw_choice, str):
        return _fallback(model=model, latency_ms=latency_ms, reason="invalid_choice")
    choice = raw_choice.strip().lower()
    if choice not in SERPER_SEARCH_TYPES:
        return _fallback(model=model, latency_ms=latency_ms, reason="invalid_choice")

    confidence = _parse_confidence(ans.get("confidence"), ans.get("probabilities"))
    if confidence is None:
        return _fallback(model=model, latency_ms=latency_ms, reason="invalid_response")
    if confidence < min_confidence:
        return _fallback(
            model=model,
            latency_ms=latency_ms,
            reason="low_confidence",
            confidence=confidence,
        )
    return SearchIntentDecision(
        search_type=cast(SerperSearchType, choice),
        confidence=confidence,
        model=model,
        latency_ms=latency_ms,
        fallback_reason=None,
    )


class SearchIntentClassifier:
    """Fail-open SystemOne/OpenRouter classifier for Serper search verticals."""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        client: httpx.AsyncClient | None = None,
        allow_private_endpoints: bool = True,
    ) -> None:
        self._api_key = api_key
        self._base_url = base_url
        self._allow_private_endpoints = allow_private_endpoints
        self._owns_client = client is None
        self._closed = False
        self._client = client or httpx.AsyncClient(
            limits=httpx.Limits(max_connections=16, max_keepalive_connections=8),
            follow_redirects=False,
        )

    @property
    def allow_private_endpoints(self) -> bool:
        """Whether private/loopback classifier endpoints are allowed for SSRF checks."""
        return self._allow_private_endpoints

    def __repr__(self) -> str:
        return (
            f"SearchIntentClassifier(base_url={self._base_url or DEFAULT_OPENROUTER_BASE_URL!r}, "
            f"has_api_key={self._api_key is not None})"
        )

    def _resolve_call_api_key(
        self,
        *,
        call_api_key: str | None,
        call_base_url: str | None,
        resolved_endpoint: str,
    ) -> tuple[str | None, bool]:
        if call_api_key is not None:
            return _validate_optional_api_key(call_api_key)
        if self._api_key is None:
            return None, True
        if call_base_url is not None:
            default_ep = resolve_intent_endpoint_url(
                self._base_url, allow_private=self._allow_private_endpoints
            )
            if default_ep is None or _endpoint_origin(default_ep) != _endpoint_origin(
                resolved_endpoint
            ):
                return None, True
        return _validate_optional_api_key(self._api_key)

    def _prepare_request(
        self,
        *,
        query: str,
        model: str,
        timeout_ms: int,
        base_url: str | None = None,
        api_key: str | None = None,
    ) -> tuple[str, httpx.Request | None, str | None]:
        cleaned_model = _clean_model(model)
        fallback_model = cleaned_model or DEFAULT_SERPER_INTENT_MODEL
        if cleaned_model is None:
            return fallback_model, None, "invalid_model"
        if self._closed or self._client.is_closed:
            return cleaned_model, None, "classifier_closed"
        cleaned_query = query.strip() if isinstance(query, str) else ""
        if not cleaned_query or len(cleaned_query) > MAX_QUERY_CHARS:
            return cleaned_model, None, "invalid_query"
        target_base = base_url if base_url is not None else self._base_url
        endpoint = resolve_intent_endpoint_url(
            target_base, allow_private=self._allow_private_endpoints
        )
        if endpoint is None:
            return cleaned_model, None, "invalid_endpoint"
        resolved_key, key_valid = self._resolve_call_api_key(
            call_api_key=api_key,
            call_base_url=base_url,
            resolved_endpoint=endpoint,
        )
        if not key_valid:
            return cleaned_model, None, "invalid_api_key"
        timeout_seconds = max(0.05, float(timeout_ms) / 1000.0)
        payload: dict[str, object] = {
            "model": cleaned_model,
            "state": {"query": cleaned_query, "operation": "search", "provider": "serper"},
            "questions": {
                "search_type": {
                    "type": "choice",
                    "instructions": _SEARCH_TYPE_INSTRUCTIONS,
                    "criteria": SERPER_SEARCH_TYPE_CRITERIA,
                }
            },
        }
        headers: dict[str, str] = {
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        if resolved_key is not None:
            headers["Authorization"] = f"Bearer {resolved_key}"
        request = httpx.Request(
            "POST",
            endpoint,
            json=payload,
            headers=headers,
            extensions={"timeout": httpx.Timeout(timeout_seconds).as_dict()},
        )
        return cleaned_model, request, None

    async def _send_request(
        self,
        request: httpx.Request,
        *,
        model: str,
        timeout_seconds: float,
    ) -> tuple[httpx.Response | None, float, SearchIntentDecision | None]:
        started = time.perf_counter()
        try:
            response = await asyncio.wait_for(
                self._client.send(request, auth=None, follow_redirects=False),
                timeout=timeout_seconds,
            )
            latency_ms = round(max(0.0, (time.perf_counter() - started) * 1000.0), 3)
            return response, latency_ms, None
        except (httpx.TimeoutException, TimeoutError):
            reason = "timeout"
        except httpx.HTTPError:
            reason = "network_error"
        except asyncio.CancelledError:
            raise
        except Exception:
            reason = "classifier_error"
        latency_ms = round(max(0.0, (time.perf_counter() - started) * 1000.0), 3)
        return None, latency_ms, _fallback(model=model, latency_ms=latency_ms, reason=reason)

    async def classify(
        self,
        query: str,
        *,
        model: str = DEFAULT_SERPER_INTENT_MODEL,
        min_confidence: float = DEFAULT_SERPER_INTENT_MIN_CONFIDENCE,
        timeout_ms: int = DEFAULT_SERPER_INTENT_TIMEOUT_MS,
        base_url: str | None = None,
        api_key: str | None = None,
    ) -> SearchIntentDecision:
        """Classify a search query into a Serper vertical; always fails open to ``search``."""
        resolved_model, request, error_reason = self._prepare_request(
            query=query,
            model=model,
            timeout_ms=timeout_ms,
            base_url=base_url,
            api_key=api_key,
        )
        if request is None:
            return _fallback(
                model=resolved_model,
                latency_ms=0.0,
                reason=error_reason or "classifier_error",
            )
        timeout_seconds = max(0.05, float(timeout_ms) / 1000.0)
        response, latency_ms, failed = await self._send_request(
            request, model=resolved_model, timeout_seconds=timeout_seconds
        )
        if failed is not None or response is None:
            return failed or _fallback(
                model=resolved_model, latency_ms=latency_ms, reason="classifier_error"
            )
        if response.status_code != 200:
            return _fallback(
                model=resolved_model,
                latency_ms=latency_ms,
                reason=f"http_{response.status_code}",
            )
        try:
            body: object = response.json()
        except ValueError:
            return _fallback(model=resolved_model, latency_ms=latency_ms, reason="invalid_response")
        return _parse_intent_response(
            body,
            requested_model=resolved_model,
            min_confidence=min_confidence,
            latency_ms=latency_ms,
        )

    async def aclose(self) -> None:
        """Close the underlying HTTP client if owned by this adapter (idempotent)."""
        if self._closed:
            return
        self._closed = True
        if self._owns_client:
            await self._client.aclose()


__all__ = [
    "DEFAULT_OPENROUTER_BASE_URL",
    "DEFAULT_SEARCH_TYPE",
    "DEFAULT_SERPER_INTENT_MIN_CONFIDENCE",
    "DEFAULT_SERPER_INTENT_MODEL",
    "DEFAULT_SERPER_INTENT_TIMEOUT_MS",
    "SERPER_SEARCH_TYPES",
    "SERPER_SEARCH_TYPE_CRITERIA",
    "SearchIntentClassifier",
    "SearchIntentDecision",
    "resolve_intent_endpoint_url",
]
