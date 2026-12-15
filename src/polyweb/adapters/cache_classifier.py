"""OpenRouter TypeSafe Jev 1.14 Decisions API adapter for query volatility classification.

Calls ``POST {base_url}/api/alpha/decisions`` (default ``https://openrouter.ai``)
with the verified three-question schema (``volatility``, ``cacheable``,
``sub_category``). Local dev/CI mocking is served by ``polyweb-provider-mock``
on ``/openrouter/api/alpha/decisions``; deterministic heuristic fallback lives
canonically in ``polyweb.services.cache_volatility``.
"""

from __future__ import annotations

import math
import time
from collections.abc import Mapping
from typing import Final, Literal, Protocol, runtime_checkable
from urllib.parse import urlsplit

import httpx
from pydantic import Field

from polyweb.models.cache import (
    CacheVolatilityTier,
    ClassificationResult,
    ClassifierBackendKind,
    EffectiveCachePolicy,
    validate_cache_endpoint_url,
)

DEFAULT_OPENROUTER_BASE_URL: Final[str] = "https://openrouter.ai"
DEFAULT_JEV_MODEL: Final[str] = "typesafe/jev-1.14"
DECISIONS_PATH: Final[str] = "/api/alpha/decisions"
DEFAULT_CACHEABLE_THRESHOLD: Final[float] = 0.5
SENSITIVE_SUB_CATEGORY: Final[str] = "sensitive_or_pii"
MAX_QUERY_CHARS: Final[int] = 8_192

_MAX_UPSTREAM_MODEL_CHARS: Final[int] = 256
_MAX_ERR_TOKEN_CHARS: Final[int] = 48
_OPERATIONS: Final[frozenset[str]] = frozenset({"search", "fetch"})
_VOLATILITY_LABELS: Final[dict[str, CacheVolatilityTier]] = {
    "realtime": CacheVolatilityTier.REALTIME,
    "dynamic": CacheVolatilityTier.DYNAMIC,
    "semi_static": CacheVolatilityTier.SEMI_STATIC,
    "semi-static": CacheVolatilityTier.SEMI_STATIC,
    "evergreen": CacheVolatilityTier.EVERGREEN,
}
_SUB_CATEGORY_CRITERIA: Final[dict[str, str]] = {
    "finance_markets": "Stocks, crypto, exchange rates, market prices.",
    "weather_events": "Weather, flights, sports scores, breaking news, earthquakes.",
    "tech_news_pricing": "Recent tech releases, cloud/SaaS pricing, CVEs, polls, trending tools.",
    "documentation": "Programming docs, API references, developer tutorials, architecture guides.",
    "encyclopedic": "History, science, math, geography, general timeless knowledge.",
    SENSITIVE_SUB_CATEGORY: "Contains personal info, tokens, passwords, SSNs, or private data.",
}
_SUB_CATEGORIES: Final[frozenset[str]] = frozenset(_SUB_CATEGORY_CRITERIA)
_JEV_QUESTIONS: Final[dict[str, dict[str, object]]] = {
    "volatility": {
        "type": "choice",
        "instructions": "Classify temporal volatility of the web query to choose cache TTL.",
        "criteria": {
            "realtime": "Live facts: stock/crypto prices, live weather, scores, breaking news.",
            "dynamic": "Changes daily/weekly: product pricing, releases, CVEs, polls, events.",
            "semi_static": "Changes monthly/slowly: technical docs, library APIs, tutorials.",
            "evergreen": "Timeless facts: history, math, physics, algorithms, geography.",
        },
    },
    "cacheable": {
        "type": "noul",
        "instructions": "Should the results for this query be stored in a shared cache?",
        "criteria": {
            "true": "Public informational query safe to share (no PII, secrets, or live state).",
            "false": "Contains PII, credentials, API keys, private secrets, or live data.",
        },
    },
    "sub_category": {
        "type": "choice",
        "instructions": "Classify the domain category of this query.",
        "criteria": _SUB_CATEGORY_CRITERIA,
    },
}


class JevClassificationResult(ClassificationResult):
    """Typed OpenRouter Jev classification outcome with inference telemetry."""

    inference_ms: float = Field(default=0.0, ge=0.0, allow_inf_nan=False)
    cacheable_score: float | None = Field(default=None, ge=0.0, le=1.0, allow_inf_nan=False)
    model: str | None = None


@runtime_checkable
class QueryClassifierAdapter(Protocol):
    """Provider-neutral async query volatility and cacheability classifier contract."""

    async def classify(
        self,
        query: str,
        *,
        policy: EffectiveCachePolicy | None = None,
        operation: Literal["search", "fetch"] = "search",
    ) -> ClassificationResult: ...

    async def health_check(self) -> tuple[bool, str]: ...

    async def aclose(self) -> None: ...


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 0x20 or 0x7F <= ord(ch) <= 0x9F or ch in "\u2028\u2029" for ch in value)


def _require_nonempty_str(value: str, *, field: str, forbid_controls: bool = True) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{field} must be a string")
    if forbid_controls and _has_control_chars(value):
        raise ValueError(f"{field} must not contain control characters")
    if not (cleaned := value.strip()):
        raise ValueError(f"{field} must be a non-empty string")
    return cleaned


def _validate_api_key(api_key: str | None) -> str | None:
    if api_key is None:
        return None
    if not isinstance(api_key, str):
        raise TypeError("api_key must be a string or None")
    if _has_control_chars(api_key):
        raise ValueError("api_key must not contain control characters")
    if not (cleaned := api_key.strip()):
        return None
    if not cleaned.isascii() or any(ch.isspace() for ch in cleaned):
        raise ValueError("api_key must be a printable ASCII token without whitespace")
    return cleaned


def _resolve_endpoint(base_url: str, *, allow_private: bool) -> str:
    if not isinstance(base_url, str):
        raise TypeError("base_url must be a string")
    if not isinstance(allow_private, bool):
        raise TypeError("allow_private_endpoints must be a bool")
    validated = validate_cache_endpoint_url(base_url, allow_private=allow_private)
    if validated is None:
        raise ValueError("base_url must be a non-empty HTTP(S) URL")
    path = urlsplit(validated).path
    if path.endswith("/decisions"):
        return validated
    if path.endswith("/api/alpha"):
        return f"{validated}/decisions"
    suffix = "/alpha/decisions" if path.endswith("/api") else DECISIONS_PATH
    return f"{validated}{suffix}"


def _parse_finite_float(value: object, *, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field} must be a finite number")
    try:
        parsed = float(value)
    except OverflowError as exc:
        raise ValueError(f"{field} overflows float") from exc
    if not math.isfinite(parsed):
        raise ValueError(f"{field} must be finite")
    return 0.0 if parsed == 0.0 else parsed


def _parse_unit_float(value: object, *, field: str) -> float:
    parsed = _parse_finite_float(value, field=field)
    if not (0.0 <= parsed <= 1.0):
        raise ValueError(f"{field} must be within [0.0, 1.0]")
    return parsed


def _parse_probabilities(raw_probs: object) -> dict[str, float]:
    if not isinstance(raw_probs, dict) or not raw_probs:
        raise ValueError("OpenRouter Jev volatility.probabilities must be a non-empty object")
    probs: dict[str, float] = {}
    for key, val in raw_probs.items():
        if not isinstance(key, str) or not key.strip():
            raise ValueError("OpenRouter Jev probability keys must be non-empty strings")
        norm_key = key.strip().lower()
        if norm_key in probs:
            raise ValueError(
                f"Duplicate OpenRouter Jev probability key: {norm_key[:_MAX_ERR_TOKEN_CHARS]!r}"
            )
        probs[norm_key] = _parse_unit_float(
            val, field=f"volatility.probabilities[{key[:_MAX_ERR_TOKEN_CHARS]!r}]"
        )
    return probs


def _parse_choice_answer(answers: Mapping[object, object], name: str) -> tuple[object, object, str]:
    ans: object = answers.get(name)
    if not isinstance(ans, dict) or ans.get("type") != "choice":
        raise ValueError(f"OpenRouter Jev response missing valid {name} choice")
    raw_choice: object = ans.get("choice")
    if not isinstance(raw_choice, str):
        raise ValueError(f"OpenRouter Jev {name}.choice must be a string")
    return ans.get("probabilities"), ans.get("confidence"), raw_choice.strip().lower()


def _parse_volatility_confidence(raw_probs: object, raw_conf: object) -> float:
    probs = _parse_probabilities(raw_probs) if raw_probs is not None else None
    if raw_conf is not None:
        return _parse_unit_float(raw_conf, field="volatility.confidence")
    if probs is None:
        raise ValueError("OpenRouter Jev volatility decision missing confidence and probabilities")
    k = len(probs)
    if k == 1:
        return next(iter(probs.values()))
    return round(min(1.0, max(0.0, (max(probs.values()) - 1.0 / k) / (1.0 - 1.0 / k))), 4)


def _parse_volatility(answers: Mapping[object, object]) -> tuple[CacheVolatilityTier, float]:
    raw_probs, raw_conf, label = _parse_choice_answer(answers, "volatility")
    tier = _VOLATILITY_LABELS.get(label)
    if tier is None:
        raise ValueError(
            f"Unknown OpenRouter Jev volatility label: {label[:_MAX_ERR_TOKEN_CHARS]!r}"
        )
    return tier, _parse_volatility_confidence(raw_probs, raw_conf)


def _parse_cacheable_score(answers: Mapping[object, object]) -> float:
    ans: object = answers.get("cacheable")
    if not isinstance(ans, dict) or ans.get("type") != "noul":
        raise ValueError("OpenRouter Jev response missing valid cacheable noul decision")
    return _parse_unit_float(ans.get("noul"), field="cacheable.noul")


def _ttl_for_tier(
    tier: CacheVolatilityTier,
    policy: EffectiveCachePolicy,
    *,
    operation: Literal["search", "fetch"],
) -> int:
    base_ttl = policy.fetch_cache_ttl_seconds if operation == "fetch" else policy.cache_ttl_seconds
    if not policy.cache_enabled or tier is CacheVolatilityTier.REALTIME or base_ttl <= 0:
        return 0
    if tier is CacheVolatilityTier.DYNAMIC:
        return min(base_ttl, policy.cache_ttl_dynamic_seconds)
    if tier is CacheVolatilityTier.EVERGREEN:
        return max(base_ttl, policy.cache_ttl_evergreen_seconds)
    return base_ttl


def _build_reason(
    tier: CacheVolatilityTier, sub_category: str, cacheable_score: float, threshold: float
) -> str:
    if sub_category == SENSITIVE_SUB_CATEGORY:
        return f"OpenRouter Jev flagged {SENSITIVE_SUB_CATEGORY} (cacheable={cacheable_score:.2f})"
    if cacheable_score < threshold:
        return (
            f"OpenRouter Jev cacheable score {cacheable_score:.2f} below threshold {threshold:.2f}"
        )
    if tier is CacheVolatilityTier.REALTIME:
        return "OpenRouter Jev classified query as realtime; caching disabled (TTL=0)"
    return f"OpenRouter Jev classified {tier.value}/{sub_category} ({cacheable_score:.2f})"


def _resolve_response_model(raw_model: object, default_model: str) -> str:
    if not isinstance(raw_model, str) or _has_control_chars(raw_model):
        return default_model
    cleaned = raw_model.strip()
    if not cleaned or len(cleaned) > _MAX_UPSTREAM_MODEL_CHARS or not cleaned.isascii():
        return default_model
    return cleaned


def _validate_classify_args(
    query: str,
    policy: EffectiveCachePolicy | None,
    operation: Literal["search", "fetch"],
) -> tuple[str, EffectiveCachePolicy]:
    cleaned_query = _require_nonempty_str(query, field="query", forbid_controls=False)
    if len(cleaned_query) > MAX_QUERY_CHARS:
        raise ValueError(f"query must not exceed {MAX_QUERY_CHARS} characters")
    if operation not in _OPERATIONS:
        raise ValueError(f"Unsupported classifier operation: {operation!r}")
    if policy is not None and not isinstance(policy, EffectiveCachePolicy):
        raise TypeError("policy must be an EffectiveCachePolicy instance or None")
    return cleaned_query, EffectiveCachePolicy() if policy is None else policy


def _check_response_status(response: httpx.Response) -> None:
    if 300 <= response.status_code < 400:
        raise ValueError(f"OpenRouter Jev unexpected redirect HTTP {response.status_code}")
    response.raise_for_status()
    if response.status_code != 200:
        raise ValueError(f"OpenRouter Jev returned unexpected HTTP {response.status_code}")


def _parse_decisions_response(
    body: object,
    *,
    policy: EffectiveCachePolicy,
    operation: Literal["search", "fetch"],
    cacheable_threshold: float,
    default_model: str,
    inference_ms: float,
) -> JevClassificationResult:
    if not isinstance(body, dict) or not isinstance(answers := body.get("answers"), dict):
        raise ValueError("OpenRouter Jev response must be a JSON object with an answers mapping")
    tier, confidence = _parse_volatility(answers)
    cacheable_score = _parse_cacheable_score(answers)
    _, _, sub_category = _parse_choice_answer(answers, "sub_category")
    if sub_category not in _SUB_CATEGORIES:
        raise ValueError(
            f"Unknown OpenRouter Jev sub_category: {sub_category[:_MAX_ERR_TOKEN_CHARS]!r}"
        )
    allowed = sub_category != SENSITIVE_SUB_CATEGORY and cacheable_score >= cacheable_threshold
    ttl = _ttl_for_tier(tier, policy, operation=operation) if allowed else 0
    return JevClassificationResult(
        category=tier,
        sub_category=sub_category,
        recommended_ttl_seconds=ttl,
        confidence=confidence,
        source=ClassifierBackendKind.SYSTEMONE_HTTP,
        reason=_build_reason(tier, sub_category, cacheable_score, cacheable_threshold),
        cacheable=ttl > 0,
        inference_ms=inference_ms,
        cacheable_score=cacheable_score,
        model=_resolve_response_model(body.get("model"), default_model),
    )


class OpenRouterJevClassifierAdapter:
    """Async HTTP adapter for OpenRouter TypeSafe Jev 1.14 Decisions API."""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        base_url: str = DEFAULT_OPENROUTER_BASE_URL,
        model: str = DEFAULT_JEV_MODEL,
        timeout_seconds: float = 3.0,
        cacheable_threshold: float = DEFAULT_CACHEABLE_THRESHOLD,
        allow_private_endpoints: bool = True,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._api_key = _validate_api_key(api_key)
        self._endpoint = _resolve_endpoint(base_url, allow_private=allow_private_endpoints)
        self._model = _require_nonempty_str(model, field="model")
        self._cacheable_threshold = _parse_unit_float(
            cacheable_threshold, field="cacheable_threshold"
        )
        timeout = _parse_finite_float(timeout_seconds, field="timeout_seconds")
        if timeout <= 0.0:
            raise ValueError("timeout_seconds must be positive")
        if client is not None and not isinstance(client, httpx.AsyncClient):
            raise TypeError("client must be an httpx.AsyncClient instance or None")
        self._timeout = httpx.Timeout(timeout)
        self._owns_client = client is None
        self._closed = False
        self._client = client or httpx.AsyncClient(
            timeout=self._timeout,
            limits=httpx.Limits(max_connections=16, max_keepalive_connections=8),
            follow_redirects=False,
        )

    @property
    def endpoint(self) -> str:
        return self._endpoint

    @property
    def model(self) -> str:
        return self._model

    def _is_closed(self) -> bool:
        return self._closed or self._client.is_closed

    def __repr__(self) -> str:
        return f"OpenRouterJevClassifierAdapter(endpoint={self._endpoint!r}, model={self._model!r})"

    async def classify(
        self,
        query: str,
        *,
        policy: EffectiveCachePolicy | None = None,
        operation: Literal["search", "fetch"] = "search",
    ) -> JevClassificationResult:
        """Classify query volatility and cacheability via OpenRouter Jev 1.14."""
        if self._is_closed():
            raise RuntimeError("OpenRouterJevClassifierAdapter is closed")
        cleaned_query, resolved_policy = _validate_classify_args(query, policy, operation)
        state_key = "url" if operation == "fetch" else "query"
        payload: dict[str, object] = {
            "model": self._model,
            "state": {state_key: cleaned_query, "operation": operation},
            "questions": _JEV_QUESTIONS,
        }
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if self._api_key is not None:
            headers["Authorization"] = f"Bearer {self._api_key}"
        request = httpx.Request(
            "POST",
            self._endpoint,
            json=payload,
            headers=headers,
            extensions={"timeout": self._timeout.as_dict()},
        )
        started = time.perf_counter()
        response = await self._client.send(request, auth=None, follow_redirects=False)
        inference_ms = round(max(0.0, (time.perf_counter() - started) * 1000.0), 3)
        _check_response_status(response)
        return _parse_decisions_response(
            response.json(),
            policy=resolved_policy,
            operation=operation,
            cacheable_threshold=self._cacheable_threshold,
            default_model=self._model,
            inference_ms=inference_ms,
        )

    async def health_check(self) -> tuple[bool, str]:
        """Probe OpenRouter Jev reachability; fail-open without raising or leaking secrets."""
        if self._is_closed():
            return False, "OpenRouter Jev classifier adapter is closed"
        try:
            res = await self.classify("what is reciprocal rank fusion")
        except httpx.HTTPStatusError as exc:
            return False, f"OpenRouter Jev classifier returned HTTP {exc.response.status_code}"
        except Exception as exc:
            return False, f"OpenRouter Jev classifier check failed ({type(exc).__name__})"
        return True, f"OpenRouter Jev classifier ready ({res.category.value}/{res.sub_category})"

    async def aclose(self) -> None:
        """Close the underlying HTTP client iff owned by this adapter (idempotent)."""
        if self._closed:
            return
        self._closed = True
        if self._owns_client:
            await self._client.aclose()


def build_query_classifier(
    *,
    backend: ClassifierBackendKind,
    base_url: str | None = None,
    model: str | None = None,
    api_key: str | None = None,
    timeout_seconds: float = 3.0,
    cacheable_threshold: float = DEFAULT_CACHEABLE_THRESHOLD,
    allow_private_endpoints: bool = True,
    client: httpx.AsyncClient | None = None,
) -> QueryClassifierAdapter | None:
    """Build an OpenRouter Jev classifier adapter, or ``None`` when disabled/unconfigured."""
    if backend is not ClassifierBackendKind.SYSTEMONE_HTTP:
        return None
    return OpenRouterJevClassifierAdapter(
        api_key=api_key,
        base_url=DEFAULT_OPENROUTER_BASE_URL if base_url is None else base_url,
        model=DEFAULT_JEV_MODEL if model is None else model,
        timeout_seconds=timeout_seconds,
        cacheable_threshold=cacheable_threshold,
        allow_private_endpoints=allow_private_endpoints,
        client=client,
    )


__all__ = [
    "DECISIONS_PATH",
    "DEFAULT_CACHEABLE_THRESHOLD",
    "DEFAULT_JEV_MODEL",
    "DEFAULT_OPENROUTER_BASE_URL",
    "MAX_QUERY_CHARS",
    "SENSITIVE_SUB_CATEGORY",
    "JevClassificationResult",
    "OpenRouterJevClassifierAdapter",
    "QueryClassifierAdapter",
    "build_query_classifier",
]
