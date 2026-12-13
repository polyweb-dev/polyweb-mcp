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
import os
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final, cast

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

OPENROUTER_API_KEY_ENV: Final[str] = "OPENROUTER_API_KEY"
OPENROUTER_BASE_URL_ENV: Final[str] = "OPENROUTER_BASE_URL"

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
_UNSET: Final[object] = object()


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


def _clean_api_key(raw_key: str | None) -> str | None:
    if not isinstance(raw_key, str) or _has_control_chars(raw_key):
        return None
    cleaned = raw_key.strip()
    if not cleaned or not cleaned.isascii() or any(ch.isspace() for ch in cleaned):
        return None
    return cleaned


def _resolve_endpoint(base_url: str, *, allow_private: bool) -> str | None:
    try:
        validated = validate_cache_endpoint_url(base_url, allow_private=allow_private)
    except ValueError:
        return None
    if validated is None:
        return None
    return validated if validated.endswith(DECISIONS_PATH) else f"{validated}{DECISIONS_PATH}"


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
    """Fail-open OpenRouter SystemOne classifier for Serper search verticals."""

    def __init__(
        self,
        *,
        api_key: str | object | None = _UNSET,
        base_url: str | None = None,
        client: httpx.AsyncClient | None = None,
        allow_private_endpoints: bool = True,
    ) -> None:
        self._explicit_api_key = api_key
        self._base_url = base_url
        self._allow_private_endpoints = allow_private_endpoints
        self._owns_client = client is None
        self._closed = False
        self._client = client or httpx.AsyncClient(
            limits=httpx.Limits(max_connections=16, max_keepalive_connections=8),
            follow_redirects=False,
        )

    def _resolve_api_key(self) -> str | None:
        raw = (
            os.environ.get(OPENROUTER_API_KEY_ENV)
            if self._explicit_api_key is _UNSET
            else self._explicit_api_key
        )
        return _clean_api_key(raw if isinstance(raw, str) else None)

    def _resolve_endpoint_url(self) -> str | None:
        raw = (
            self._base_url
            if self._base_url is not None
            else os.environ.get(OPENROUTER_BASE_URL_ENV, "").strip() or DEFAULT_OPENROUTER_BASE_URL
        )
        return _resolve_endpoint(raw, allow_private=self._allow_private_endpoints)

    def _prepare_request(
        self,
        *,
        query: str,
        model: str,
        timeout_ms: int,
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
        api_key = self._resolve_api_key()
        if api_key is None:
            return cleaned_model, None, "missing_api_key"
        endpoint = self._resolve_endpoint_url()
        if endpoint is None:
            return cleaned_model, None, "invalid_endpoint"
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
        request = httpx.Request(
            "POST",
            endpoint,
            json=payload,
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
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
    ) -> SearchIntentDecision:
        """Classify a search query into a Serper vertical; always fails open to ``search``."""
        resolved_model, request, error_reason = self._prepare_request(
            query=query, model=model, timeout_ms=timeout_ms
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
    "DEFAULT_SEARCH_TYPE",
    "DEFAULT_SERPER_INTENT_MIN_CONFIDENCE",
    "DEFAULT_SERPER_INTENT_MODEL",
    "DEFAULT_SERPER_INTENT_TIMEOUT_MS",
    "OPENROUTER_API_KEY_ENV",
    "OPENROUTER_BASE_URL_ENV",
    "SERPER_SEARCH_TYPES",
    "SERPER_SEARCH_TYPE_CRITERIA",
    "SearchIntentClassifier",
    "SearchIntentDecision",
]
