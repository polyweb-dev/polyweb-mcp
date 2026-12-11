"""Pluggable query volatility classifiers (heuristic, SystemOne mock, SystemOne HTTP).

Volatility classification runs **asynchronously on cache writes** (0 ms read-path
latency) to tag entries with categorical persistence tiers (``realtime``,
``dynamic``, ``semi_static``, ``evergreen``) and structured sub-categories for
targeted categorical cleanup and TTL governance.
"""

from __future__ import annotations

import math
import re
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, Final, Protocol, runtime_checkable

import httpx

from polyweb.models.cache import (
    CacheVolatilityTier,
    ClassificationResult,
    ClassifierBackendKind,
    EffectiveCachePolicy,
)

# Structured SystemOne taxonomy rules: (sub_category, tier, confidence, regex, reason).
_SYSTEMONE_RULES: Final[
    tuple[tuple[str, CacheVolatilityTier, float, re.Pattern[str], str], ...]
] = (
    (
        "market_quotes",
        CacheVolatilityTier.REALTIME,
        0.97,
        re.compile(
            r"\b(?:stock\s+price|share\s+price|crypto\s+price|bitcoin\s+price|"
            r"eth\s+price|exchange\s+rate|market\s+cap\s+today|nasdaq|s&p\s*500\s+now)\b",
            re.IGNORECASE,
        ),
        "Live financial market quote changes second-to-second",
    ),
    (
        "weather_live",
        CacheVolatilityTier.REALTIME,
        0.96,
        re.compile(
            r"\b(?:weather|temperature|forecast|air\s+quality\s+index|current\s+time)\b",
            re.IGNORECASE,
        ),
        "Meteorological conditions are highly time-sensitive",
    ),
    (
        "breaking_events",
        CacheVolatilityTier.REALTIME,
        0.94,
        re.compile(
            r"\b(?:breaking\s+news|live\s+score|live\s+updates?|happening\s+now|"
            r"right\s+now|tonight|today(?:'s)?\s+(?:news|scores?|matches?))\b",
            re.IGNORECASE,
        ),
        "Live or breaking event query requires near-realtime freshness",
    ),
    (
        "software_releases",
        CacheVolatilityTier.DYNAMIC,
        0.91,
        re.compile(
            r"\b(?:latest\s+(?:version|release)|release\s+notes|changelog|"
            r"whats?\s+new\s+in|cve-\d{4}-\d{4,7}|security\s+advisory|outage|status\s+page)\b",
            re.IGNORECASE,
        ),
        "Software release notes, advisories, and status pages update frequently",
    ),
    (
        "pricing_and_benchmarks",
        CacheVolatilityTier.DYNAMIC,
        0.88,
        re.compile(
            r"\b(?:pricing|cost\s+per|plans?\s+and\s+pricing|benchmark|comparison|"
            r"best\s+\w+\s+202\d|recent|latest)\b",
            re.IGNORECASE,
        ),
        "Commercial pricing and product comparisons shift over days/weeks",
    ),
    (
        "reference_and_algorithms",
        CacheVolatilityTier.EVERGREEN,
        0.95,
        re.compile(
            r"\b(?:what\s+is|how\s+does|how\s+to\s+implement|definition\s+of|"
            r"algorithm|theorem|formula|rfc\s*\d+|big[\s-]o|data\s+structure|"
            r"design\s+pattern|history\s+of|difference\s+between|specification)\b",
            re.IGNORECASE,
        ),
        "Foundational reference, specification, or algorithmic knowledge is evergreen",
    ),
    (
        "api_documentation",
        CacheVolatilityTier.SEMI_STATIC,
        0.87,
        re.compile(
            r"\b(?:documentation|docs|tutorial|guide|syntax|example|how\s+to|"
            r"error|exception|configure|install|setup|sqlite|qdrant|python|react)\b",
            re.IGNORECASE,
        ),
        "Technical documentation and implementation guides remain stable across hours",
    ),
)

_NEWS_DOMAINS: Final[frozenset[str]] = frozenset(
    {
        "reuters.com",
        "apnews.com",
        "bloomberg.com",
        "cnbc.com",
        "bbc.com",
        "cnn.com",
        "theverge.com",
        "techcrunch.com",
        "wsj.com",
        "ft.com",
    }
)
_REALTIME_CAP_SECONDS: Final[int] = 120


def _as_utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _ttl_for_tier(tier: CacheVolatilityTier, policy: EffectiveCachePolicy) -> int:
    base = max(0, policy.cache_ttl_seconds)
    if tier is CacheVolatilityTier.REALTIME:
        return min(base, _REALTIME_CAP_SECONDS)
    if tier is CacheVolatilityTier.DYNAMIC:
        return min(base, policy.cache_ttl_dynamic_seconds)
    if tier is CacheVolatilityTier.EVERGREEN:
        return 0 if base <= 0 else max(base, policy.cache_ttl_evergreen_seconds)
    return base


def _has_dynamic_result_signals(
    published_dates: Sequence[datetime],
    result_domains: Sequence[str],
    *,
    now: datetime | None = None,
) -> bool:
    ref = _as_utc(now) if now is not None else datetime.now(UTC)
    recent_cutoff = ref - timedelta(days=3)
    recent_hits = sum(1 for dt in published_dates if _as_utc(dt) >= recent_cutoff)
    news_hits = sum(1 for dom in result_domains if dom.lower() in _NEWS_DOMAINS)
    return recent_hits >= 2 or news_hits >= 2


def classify_systemone_mock(
    query: str,
    *,
    policy: EffectiveCachePolicy,
    tight_recency: bool = False,
    published_dates: Sequence[datetime] = (),
    result_domains: Sequence[str] = (),
    now: datetime | None = None,
) -> ClassificationResult:
    """Deterministic SystemOne mock classifier suitable for CPU-only VPS deployments."""

    if tight_recency:
        ttl = _ttl_for_tier(CacheVolatilityTier.REALTIME, policy)
        return ClassificationResult(
            category=CacheVolatilityTier.REALTIME,
            sub_category="recency_filter",
            recommended_ttl_seconds=ttl,
            confidence=0.98,
            source=ClassifierBackendKind.SYSTEMONE_MOCK,
            reason="Explicit tight recency/news filter clamps persistence to realtime",
            cacheable=ttl > 0,
        )
    dynamic_signals = _has_dynamic_result_signals(published_dates, result_domains, now=now)
    for sub_cat, tier, confidence, pattern, reason in _SYSTEMONE_RULES:
        if not pattern.search(query):
            continue
        # Never extend a result-verified dynamic breaking-news query to semi_static/evergreen.
        if dynamic_signals and tier in (
            CacheVolatilityTier.SEMI_STATIC,
            CacheVolatilityTier.EVERGREEN,
        ):
            tier = CacheVolatilityTier.DYNAMIC
            sub_cat = "news_or_recent_results"
            reason = "Recent publication dates or news sources clamp persistence to dynamic"
        ttl = _ttl_for_tier(tier, policy)
        return ClassificationResult(
            category=tier,
            sub_category=sub_cat,
            recommended_ttl_seconds=ttl,
            confidence=confidence,
            source=ClassifierBackendKind.SYSTEMONE_MOCK,
            reason=reason,
            cacheable=ttl > 0,
        )
    if dynamic_signals:
        ttl = _ttl_for_tier(CacheVolatilityTier.DYNAMIC, policy)
        return ClassificationResult(
            category=CacheVolatilityTier.DYNAMIC,
            sub_category="news_or_recent_results",
            recommended_ttl_seconds=ttl,
            confidence=0.84,
            source=ClassifierBackendKind.SYSTEMONE_MOCK,
            reason="Recent publication dates or news sources clamp persistence to dynamic",
            cacheable=ttl > 0,
        )
    ttl = _ttl_for_tier(CacheVolatilityTier.SEMI_STATIC, policy)
    return ClassificationResult(
        category=CacheVolatilityTier.SEMI_STATIC,
        sub_category="general_knowledge",
        recommended_ttl_seconds=ttl,
        confidence=0.72,
        source=ClassifierBackendKind.SYSTEMONE_MOCK,
        reason="Default semi-static persistence for general informational query",
        cacheable=ttl > 0,
    )


@runtime_checkable
class QueryClassifier(Protocol):
    """Volatility classifier contract for categorical persistence and TTL assignment."""

    async def classify(
        self,
        query: str,
        *,
        policy: EffectiveCachePolicy,
        tight_recency: bool = False,
        published_dates: Sequence[datetime] = (),
        result_domains: Sequence[str] = (),
    ) -> ClassificationResult: ...

    async def probe(self) -> tuple[bool, str]: ...

    async def aclose(self) -> None: ...


class SystemOneMockClassifier:
    """Built-in mock SystemOne classifier (zero external model/GPU required)."""

    async def classify(
        self,
        query: str,
        *,
        policy: EffectiveCachePolicy,
        tight_recency: bool = False,
        published_dates: Sequence[datetime] = (),
        result_domains: Sequence[str] = (),
    ) -> ClassificationResult:
        return classify_systemone_mock(
            query,
            policy=policy,
            tight_recency=tight_recency,
            published_dates=published_dates,
            result_domains=result_domains,
        )

    async def probe(self) -> tuple[bool, str]:
        sample = classify_systemone_mock(
            "what is reciprocal rank fusion", policy=EffectiveCachePolicy()
        )
        return (
            True,
            f"SystemOne mock classifier ready ({sample.category.value}/{sample.sub_category})",
        )

    async def aclose(self) -> None:
        return None


def _parse_classifier_ttl(raw_ttl: object, *, tier_cap: int) -> int:
    if raw_ttl is None:
        return tier_cap
    if isinstance(raw_ttl, bool) or not isinstance(raw_ttl, (int, float)):
        raise ValueError("SystemOne HTTP recommended_ttl_seconds must be a finite number")
    if not math.isfinite(raw_ttl):
        raise ValueError("SystemOne HTTP recommended_ttl_seconds must be finite")
    return min(max(0, int(raw_ttl)), tier_cap)


def _parse_classifier_confidence(raw_conf: object) -> float:
    if isinstance(raw_conf, bool) or not isinstance(raw_conf, (int, float)):
        raise ValueError("SystemOne HTTP confidence must be a finite number")
    val = float(raw_conf)
    if not math.isfinite(val):
        raise ValueError("SystemOne HTTP confidence must be finite")
    return min(1.0, max(0.0, val))


class SystemOneHttpClassifier:
    """External HTTP SystemOne endpoint client with strict policy clamping."""

    def __init__(
        self,
        *,
        base_url: str,
        model: str | None = None,
        api_key: str | None = None,
        timeout_seconds: float = 3.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._model = model
        self._api_key = api_key
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(
            timeout=httpx.Timeout(timeout_seconds),
            limits=httpx.Limits(max_connections=16, max_keepalive_connections=8),
        )

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        return headers

    def _endpoint(self) -> str:
        if self._base_url.endswith("/classify"):
            return self._base_url
        return f"{self._base_url}/classify"

    async def classify(
        self,
        query: str,
        *,
        policy: EffectiveCachePolicy,
        tight_recency: bool = False,
        published_dates: Sequence[datetime] = (),
        result_domains: Sequence[str] = (),
    ) -> ClassificationResult:
        if tight_recency:
            return classify_systemone_mock(query, policy=policy, tight_recency=True)
        payload: dict[str, Any] = {
            "query": query,
            "result_domains": list(result_domains)[:8],
            "published_dates": [dt.isoformat() for dt in published_dates][:5],
        }
        if self._model:
            payload["model"] = self._model
        resp = await self._client.post(self._endpoint(), json=payload, headers=self._headers())
        resp.raise_for_status()
        body = resp.json()
        if not isinstance(body, dict):
            raise ValueError("SystemOne HTTP response must be a JSON object")
        raw_cat = str(body.get("category", "")).strip().lower()
        # Fail closed to DYNAMIC on unknown categories instead of long semi-static TTLs.
        tier = (
            CacheVolatilityTier(raw_cat)
            if raw_cat in {t.value for t in CacheVolatilityTier}
            else CacheVolatilityTier.DYNAMIC
        )
        cacheable = bool(body.get("cacheable", True))
        tier_cap = _ttl_for_tier(tier, policy)
        ttl = _parse_classifier_ttl(body.get("recommended_ttl_seconds"), tier_cap=tier_cap)
        if not cacheable:
            ttl = 0
        conf = _parse_classifier_confidence(body.get("confidence", 0.85))
        return ClassificationResult(
            category=tier,
            sub_category=str(body.get("sub_category", "systemone")),
            recommended_ttl_seconds=ttl,
            confidence=conf,
            source=ClassifierBackendKind.SYSTEMONE_HTTP,
            reason=str(body.get("reason", "Classified by SystemOne HTTP endpoint")),
            cacheable=cacheable and ttl > 0,
        )

    async def probe(self) -> tuple[bool, str]:
        try:
            res = await self.classify(
                "what is reciprocal rank fusion", policy=EffectiveCachePolicy()
            )
            return True, f"SystemOne HTTP connected ({res.category.value}/{res.sub_category})"
        except Exception as exc:
            return False, f"SystemOne HTTP probe failed: {type(exc).__name__}: {exc}"

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()


def build_query_classifier(
    *,
    backend: ClassifierBackendKind,
    base_url: str | None = None,
    model: str | None = None,
    api_key: str | None = None,
    timeout_seconds: float = 3.0,
    client: httpx.AsyncClient | None = None,
) -> QueryClassifier | None:
    """Build the configured query classifier, or ``None`` if disabled/unconfigured."""

    if backend is ClassifierBackendKind.HEURISTIC:
        return None
    if backend is ClassifierBackendKind.SYSTEMONE_MOCK:
        return SystemOneMockClassifier()
    if not base_url:
        return None
    return SystemOneHttpClassifier(
        base_url=base_url,
        model=model,
        api_key=api_key,
        timeout_seconds=timeout_seconds,
        client=client,
    )


__all__ = [
    "QueryClassifier",
    "SystemOneHttpClassifier",
    "SystemOneMockClassifier",
    "build_query_classifier",
    "classify_systemone_mock",
]
