"""Unit tests for core cache domain models, SEC-13 URL validation, and cache metadata contracts."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from pydantic import ValidationError

from polyweb.models.cache import (
    CACHE_SCOPE_CONSTRAINT_ORDER,
    CacheBackendKind,
    CacheCategoryStats,
    CacheCleanupResult,
    CacheEntrySummary,
    CacheEventRecord,
    CacheHitTier,
    CacheMetricsSnapshot,
    CacheMode,
    CachePolicyDecision,
    CacheRetrievalMode,
    CacheScope,
    CacheTimeBucket,
    CacheVolatilityTier,
    ClassificationResult,
    ClassifierBackendKind,
    DocumentCacheEntry,
    EffectiveCachePolicy,
    EmbeddingBackendKind,
    ExactCacheEntry,
    HotQueryStat,
    ItemCacheInfo,
    RerankBackendKind,
    ResponseCacheInfo,
    SemanticMatch,
    SemanticPointer,
    SparseMatch,
    compute_age_seconds,
    validate_cache_endpoint_url,
)
from polyweb.models.contracts import (
    FetchedDocument,
    FetchRequest,
    FetchResponse,
    SearchRequest,
    SearchResponse,
    SearchResult,
)
from polyweb.models.observability import (
    TraceAttribute,
    TraceFetchOutput,
    TraceOutcome,
    TraceSearchOutput,
    TraceSearchResult,
    TraceSpanName,
    TraceSummary,
    display_stage,
)
from polyweb.models.projects import ExecutionSettings


def _aware(offset_seconds: int = 0) -> datetime:
    return datetime(2026, 12, 11, 12, 0, 0, tzinfo=UTC) + timedelta(seconds=offset_seconds)


def test_cache_enums_and_scope_constraint_order() -> None:
    assert {m.value for m in CacheMode} == {"auto", "live", "cached"}
    assert {m.value for m in CacheHitTier} == {
        "exact",
        "semantic",
        "bm25",
        "hybrid",
        "url",
        "miss",
        "bypass",
    }
    assert {m.value for m in CacheScope} == {"project", "project_private_write", "account"}
    assert CACHE_SCOPE_CONSTRAINT_ORDER == ("project", "project_private_write", "account")
    assert {m.value for m in CacheVolatilityTier} == {
        "realtime",
        "dynamic",
        "semi_static",
        "evergreen",
    }
    assert {m.value for m in CacheBackendKind} == {"sqlite", "qdrant"}
    assert {m.value for m in CacheRetrievalMode} == {"exact_only", "dense", "bm25", "hybrid"}
    assert {m.value for m in EmbeddingBackendKind} == {
        "none",
        "openai_compat",
        "tei",
        "fastembed",
    }
    assert {m.value for m in RerankBackendKind} == {"none", "tei", "cohere_v2"}
    assert {m.value for m in ClassifierBackendKind} == {
        "heuristic",
        "systemone_mock",
        "systemone_http",
    }


def test_provenance_models_omit_none_fields_and_enforce_bounds() -> None:
    minimal_item = ItemCacheInfo(cached=False)
    assert minimal_item.model_dump() == {"cached": False}

    populated_item = ItemCacheInfo(
        cached=True,
        tier=CacheHitTier.SEMANTIC,
        cached_at=_aware(),
        age_seconds=42,
        category=CacheVolatilityTier.EVERGREEN,
        similarity=0.95,
        matched_query="python asyncio",
    )
    dumped_item = populated_item.model_dump(mode="json")
    assert dumped_item["tier"] == "semantic"
    assert dumped_item["age_seconds"] == 42
    assert dumped_item["similarity"] == 0.95

    minimal_resp = ResponseCacheInfo(cached=False, tier=CacheHitTier.MISS)
    assert minimal_resp.model_dump() == {
        "cached": False,
        "tier": CacheHitTier.MISS,
        "cached_item_count": 0,
        "live_item_count": 0,
    }

    populated_resp = ResponseCacheInfo(
        cached=True,
        tier=CacheHitTier.EXACT,
        cached_at=_aware(),
        age_seconds=12,
        ttl_seconds=300,
        category=CacheVolatilityTier.SEMI_STATIC,
        cached_item_count=5,
        live_item_count=0,
        estimated_savings_usd=Decimal("0.005"),
        model_inference_ms=1.5,
    )
    dumped_resp = populated_resp.model_dump(mode="json")
    assert dumped_resp["cached"] is True
    assert dumped_resp["tier"] == "exact"
    assert "bypass_reason" not in dumped_resp
    assert "etag" not in dumped_resp

    with pytest.raises(ValidationError):
        ItemCacheInfo(cached=True, similarity=1.01)
    with pytest.raises(ValidationError):
        ResponseCacheInfo(cached=True, tier=CacheHitTier.EXACT, age_seconds=-1)
    with pytest.raises(ValidationError):
        ItemCacheInfo(cached=False, unexpected="nope")  # type: ignore[call-arg]


def test_contract_requests_and_responses_support_cache_mode_and_provenance() -> None:
    default_search = SearchRequest(query="polyweb")
    assert default_search.cache_mode is CacheMode.AUTO
    default_fetch = FetchRequest(url="https://example.com/doc")
    assert default_fetch.cache_mode is CacheMode.AUTO

    for mode_value, expected in (
        ("auto", CacheMode.AUTO),
        ("live", CacheMode.LIVE),
        ("cached", CacheMode.CACHED),
    ):
        assert SearchRequest(query="q", cache_mode=mode_value).cache_mode is expected
        assert FetchRequest(url="https://example.com", cache_mode=mode_value).cache_mode is expected

    for bad_mode in ("bypass", "force", "AUTO", "", 123):
        with pytest.raises(ValidationError):
            SearchRequest.model_validate({"query": "q", "cache_mode": bad_mode})
        with pytest.raises(ValidationError):
            FetchRequest.model_validate({"url": "https://example.com", "cache_mode": bad_mode})

    result_without_cache = SearchResult(title="T", url="https://example.com/1", snippet="S")
    assert "cache" not in result_without_cache.model_dump()
    assert "cache" not in result_without_cache.model_dump(mode="json")

    result_with_cache = SearchResult(
        title="T",
        url="https://example.com/1",
        cache=ItemCacheInfo(cached=True, tier=CacheHitTier.EXACT, age_seconds=5),
    )
    assert result_with_cache.model_dump(mode="json")["cache"] == {
        "cached": True,
        "tier": "exact",
        "age_seconds": 5,
    }

    search_no_cache = SearchResponse(query="q", results=[result_without_cache], provider="brave")
    assert "cache" not in search_no_cache.model_dump()
    assert "provider_metadata" not in search_no_cache.model_dump()

    search_with_cache = SearchResponse(
        query="q",
        results=[result_with_cache],
        provider="brave",
        provider_metadata={"vendor_id": "1"},
        cache=ResponseCacheInfo(cached=True, tier=CacheHitTier.EXACT, cached_item_count=1),
    )
    assert search_with_cache.model_dump(mode="json")["cache"]["tier"] == "exact"
    assert search_with_cache.model_dump(mode="json")["provider_metadata"] == {"vendor_id": "1"}

    doc = FetchedDocument(url="https://example.com/1", content="hello", fetched_at=_aware())
    fetch_no_cache = FetchResponse(provider="firecrawl", document=doc)
    assert "cache" not in fetch_no_cache.model_dump()
    assert "provider_metadata" not in fetch_no_cache.model_dump()

    fetch_with_cache = FetchResponse(
        provider="firecrawl",
        document=doc,
        cache=ResponseCacheInfo(cached=True, tier=CacheHitTier.URL, etag='"abc"'),
    )
    assert fetch_with_cache.model_dump(mode="json")["cache"]["etag"] == '"abc"'


def test_effective_cache_policy_validates_and_normalizes_endpoint_urls() -> None:
    policy = EffectiveCachePolicy(
        qdrant_url="  http://127.0.0.1:6333/  ",
        embedding_base_url="https://api.openai.com/v1/",
        rerank_base_url="   ",
        classifier_base_url=None,
    )
    assert policy.qdrant_url == "http://127.0.0.1:6333"
    assert policy.embedding_base_url == "https://api.openai.com/v1"
    assert policy.rerank_base_url is None
    assert policy.classifier_base_url is None

    # Control chars must be rejected BEFORE str_strip_whitespace can silently strip them.
    with pytest.raises(ValidationError):
        EffectiveCachePolicy(qdrant_url="http://127.0.0.1:6333\r\n")
    with pytest.raises(ValidationError):
        EffectiveCachePolicy(embedding_base_url="http://[fe80::1%25eth0]:8081")
    with pytest.raises(ValidationError):
        EffectiveCachePolicy(rerank_base_url="http://user:pass@rerank:8082")
    with pytest.raises(ValidationError):
        EffectiveCachePolicy.model_validate({"classifier_base_url": 12345})


def test_storage_policy_metrics_and_classification_models() -> None:
    now = _aware()
    later = _aware(300)
    proj_id = uuid4()
    acct_id = uuid4()

    decision = CachePolicyDecision(allow_read=True, allow_write=True, effective_ttl_seconds=300)
    assert decision.category is CacheVolatilityTier.SEMI_STATIC
    assert decision.read_scopes == ()

    exact = ExactCacheEntry(
        cache_key="k1",
        scope="account:1",
        project_id=proj_id,
        account_id=acct_id,
        operation="search",
        provider="brave",
        normalized_query="polyweb",
        raw_query="Polyweb",
        context_hash="ctx1",
        cached_limit=10,
        payload_json="{}",
        payload_bytes=2,
        created_at=now,
        expires_at=later,
        last_accessed_at=now,
    )
    assert exact.entry_version == 1
    with pytest.raises(ValidationError):
        ExactCacheEntry(**{**exact.model_dump(), "entry_version": 0})

    doc_entry = DocumentCacheEntry(
        cache_key="d1",
        scope="project:1",
        project_id=proj_id,
        account_id=acct_id,
        provider="firecrawl",
        canonical_url="https://example.com/a",
        extraction_profile_hash="ep1",
        payload_json="{}",
        payload_bytes=2,
        etag='"v1"',
        created_at=now,
        expires_at=later,
        last_accessed_at=now,
    )
    assert doc_entry.etag == '"v1"'

    pointer = SemanticPointer(
        entry_id="p1",
        exact_key="k1",
        scope="account:1",
        context_hash="ctx1",
        embedding_fingerprint="fp1",
        normalized_query="polyweb",
        raw_query="Polyweb",
        expires_at_epoch=1_800_000_000,
    )
    assert pointer.entry_version == 1
    with pytest.raises(ValidationError):
        SemanticPointer(**{**pointer.model_dump(), "entry_version": 0})

    sem_match = SemanticMatch(
        entry_id="p1",
        exact_key="k1",
        scope="account:1",
        normalized_query="polyweb",
        raw_query="Polyweb",
        score=0.92,
    )
    sparse_match = SparseMatch(
        exact_key="k1",
        scope="account:1",
        normalized_query="polyweb",
        raw_query="Polyweb",
        bm25_score=4.5,
    )
    assert sem_match.exact_key == sparse_match.exact_key

    event = CacheEventRecord(
        project_id=proj_id,
        account_id=acct_id,
        operation="search",
        tier=CacheHitTier.EXACT,
        hit=True,
        observed_at=now,
    )
    assert event.estimated_savings_usd == Decimal("0")

    cleanup = CacheCleanupResult(expired_removed=2, freed_bytes=1024, ran_at=now)
    assert cleanup.expired_removed == 2

    summary = CacheEntrySummary(
        entry_id="k1",
        kind="search",
        scope="account:1",
        provider="brave",
        label="polyweb",
        category=CacheVolatilityTier.EVERGREEN,
        pinned=True,
        hit_count=5,
        payload_bytes=512,
        created_at=now,
        expires_at=later,
        last_accessed_at=now,
        age_seconds=10,
    )
    assert summary.pinned is True

    cat_stat = CacheCategoryStats(category=CacheVolatilityTier.DYNAMIC, entries=3, hit_rate=0.5)
    bucket = CacheTimeBucket(bucket_start=now, exact_hits=4, misses=1, hit_rate=0.8)
    hot = HotQueryStat(
        label="polyweb",
        kind="search",
        provider="brave",
        category=CacheVolatilityTier.EVERGREEN,
        hit_count=9,
        last_accessed_at=now,
    )
    snapshot = CacheMetricsSnapshot(
        total_lookups=5,
        total_hits=4,
        total_misses=1,
        hit_rate=0.8,
        categories=[cat_stat],
        timeline=[bucket],
        hot_queries=[hot],
        generated_at=now,
    )
    assert snapshot.active_backend is CacheBackendKind.SQLITE
    assert snapshot.active_retrieval_mode is CacheRetrievalMode.EXACT_ONLY

    clf = ClassificationResult(
        category=CacheVolatilityTier.REALTIME,
        sub_category="live_sports",
        recommended_ttl_seconds=0,
        confidence=0.98,
        source=ClassifierBackendKind.HEURISTIC,
        reason="matched score keyword",
        cacheable=False,
    )
    assert clf.cacheable is False


def test_compute_age_seconds_clamps_negative_clock_skew() -> None:
    base = _aware(0)
    assert compute_age_seconds(base, _aware(45)) == 45
    assert compute_age_seconds(base, base) == 0
    assert compute_age_seconds(_aware(30), base) == 0


@pytest.mark.parametrize("empty_value", [None, "", "   "])
def test_validate_cache_endpoint_url_returns_none_for_empty_or_spaces(
    empty_value: str | None,
) -> None:
    assert validate_cache_endpoint_url(empty_value) is None


@pytest.mark.parametrize(
    ("raw_url", "expected"),
    [
        ("http://127.0.0.1:6333", "http://127.0.0.1:6333"),
        ("http://127.0.0.1:6333/", "http://127.0.0.1:6333"),
        ("  http://[::1]:8081/  ", "http://[::1]:8081"),
        ("http://localhost:8082", "http://localhost:8082"),
        ("http://qdrant:6333", "http://qdrant:6333"),
        ("https://openrouter.ai", "https://openrouter.ai"),
        ("https://api.openai.com/v1", "https://api.openai.com/v1"),
        ("https://api.openai.com/v1///", "https://api.openai.com/v1"),
        ("http://10.0.0.5:8081", "http://10.0.0.5:8081"),
        ("http://[::ffff:127.0.0.1]:6333", "http://[::ffff:127.0.0.1]:6333"),
        ("https://[2606:4700:4700::1111]/v1/", "https://[2606:4700:4700::1111]/v1"),
        ("https://8.8.8.8/v1", "https://8.8.8.8/v1"),
    ],
)
def test_validate_cache_endpoint_url_allows_and_normalizes_valid_endpoints(
    raw_url: str, expected: str
) -> None:
    assert validate_cache_endpoint_url(raw_url) == expected


@pytest.mark.parametrize(
    "public_url",
    [
        "https://openrouter.ai",
        "https://api.openai.com/v1",
        "https://8.8.8.8/v1",
        "https://[2606:4700:4700::1111]/v1",
    ],
)
def test_validate_cache_endpoint_url_allow_private_false_permits_public_endpoints(
    public_url: str,
) -> None:
    assert validate_cache_endpoint_url(public_url, allow_private=False) == public_url


@pytest.mark.parametrize(
    "private_url",
    [
        "http://127.0.0.1:6333",
        "http://[::1]:8081",
        "http://10.0.0.5:8081",
        "http://192.168.1.5:8081",
        "http://172.16.0.2:8081",
        "http://[fc00::1]:6333",
        "http://[::ffff:127.0.0.1]:6333",
        "http://localhost:8082",
        "http://api.localhost:8082",
        "http://qdrant:6333",
    ],
)
def test_validate_cache_endpoint_url_allow_private_false_rejects_private_endpoints(
    private_url: str,
) -> None:
    with pytest.raises(ValueError):
        validate_cache_endpoint_url(private_url, allow_private=False)


@pytest.mark.parametrize(
    "attack_url",
    [
        # 1. Non-http/https schemes, missing/empty hosts, malformed IPv6
        "ftp://qdrant:6333",
        "file:///etc/passwd",
        "gopher://127.0.0.1:6333",
        "javascript:alert(1)",
        "ws://qdrant:6333",
        "http://",
        "https:///",
        "http://:6333",
        "http://...",
        "http:127.0.0.1:6333",
        "http://[::1",
        "http://[bad]:6333",
        "http://[127.0.0.1]:6333",
        # 2. URL userinfo credentials
        "http://user:pass@qdrant:6333",
        "http://user@qdrant:6333",
        "http://:pass@qdrant:6333",
        "http://@qdrant:6333",
        "https://sk-secret@api.openai.com/v1",
        # 3. Query strings, fragments, backslashes, internal spaces
        "http://qdrant:6333?token=abc",
        "http://qdrant:6333?",
        "http://qdrant:6333#section",
        "http://qdrant:6333#",
        "http://169.254.169.254\\@example.com",
        "http://qdrant:6333/path with space",
        # 4. ASCII control characters (leading, trailing, embedded, DEL)
        "http://qdrant:6333\r\n",
        "http://qdrant:6333\nX-Injected: 1",
        "\thttp://qdrant:6333",
        "http://qdrant:6333\x00",
        "http://qdrant:6333\x1f",
        "http://qdrant:6333\x7f",
        "\r\n",
        # 5. Port 0 and invalid/empty ports
        "http://qdrant:0",
        "http://qdrant:0000",
        "http://qdrant:65536",
        "http://qdrant:99999",
        "http://qdrant:-1",
        "http://qdrant:abc",
        "http://qdrant:",
        "http://[::1]:",
        # 6. IPv6 %zone scope IDs and percent-encoded hosts (SEC-13)
        "http://[fe80::1%25eth0]:6333",
        "http://[fe80::1%eth0]:6333",
        "http://[::1%25lo]:8081",
        "http://[::ffff:169.254.169.254%25eth0]/latest/meta-data",
        "http://metadata%2egoogle%2einternal/",
        # 7. Cloud metadata / IMDS, link-local, unspecified, multicast, alternate encodings
        "http://169.254.169.254/latest/meta-data",
        "http://169.254.169.254./latest/meta-data",
        "http://169.254.170.2/v2/credentials",
        "http://169.254.0.1/",
        "http://2852039166/latest/meta-data",
        "http://0xa9fea9fe/latest/meta-data",
        "http://0251.0376.0251.0376/latest/meta-data",
        "http://169.254.43518/latest/meta-data",
        "http://[::ffff:169.254.169.254]/latest/meta-data",
        "http://[::ffff:a9fe:a9fe]/latest/meta-data",
        "http://[::ffff:169.254.170.2]/v2/credentials",
        "http://[::ffff:169.254.0.1]/",
        "http://[::ffff:0.0.0.0]/",
        "http://[::ffff:100.100.100.200]/latest/meta-data",
        "http://[2002:a9fe:a9fe::1]/",
        "http://[64:ff9b::169.254.169.254]/",
        "http://[::ffff:0:169.254.169.254]/",
        "http://[::169.254.169.254]/",
        "http://[fd00:ec2::254]/latest/meta-data",
        "http://[fd00:0ec2::0254]/latest/meta-data",
        "http://100.100.100.200/latest/meta-data",
        "http://0x646464c8/latest/meta-data",
        "http://[fe80::1]:6333",
        "http://[febf::1]:6333",
        "http://0.0.0.0:6333",
        "http://0/status",
        "http://[::]:6333",
        "http://224.0.0.1:6333",
        "http://[ff02::1]:6333",
        "http://metadata.google.internal/computeMetadata/v1",
        "http://metadata.google.internal./computeMetadata/v1",
        "http://METADATA.GOOGLE.INTERNAL./computeMetadata/v1",
        "http://sub.metadata.google.internal/computeMetadata/v1",
        "http://metadata.goog/computeMetadata/v1",
        "http://metadata.goog./computeMetadata/v1",
        "http://instance-data/latest/meta-data",
        "http://instance-data./latest/meta-data",
    ],
)
def test_validate_cache_endpoint_url_rejects_sec13_attack_vectors(attack_url: str) -> None:
    with pytest.raises(ValueError):
        validate_cache_endpoint_url(attack_url)


def test_observability_and_project_execution_cache_fields() -> None:
    assert TraceAttribute.CACHE_HIT_TIER == "polyweb.cache.hit_tier"
    assert TraceAttribute.CACHE_CACHED_AT == "polyweb.cache.cached_at"
    assert TraceAttribute.CACHE_AGE_SECONDS == "polyweb.cache.age_seconds"
    assert TraceAttribute.CACHE_CATEGORY == "polyweb.cache.category"
    assert TraceAttribute.CACHE_SAVINGS_USD == "polyweb.cache.savings_usd"
    assert TraceAttribute.CACHE_SIMILARITY == "polyweb.cache.similarity"
    assert TraceSpanName.CACHE_LOOKUP == "polyweb.cache.lookup"
    assert display_stage(TraceSpanName.CACHE_LOOKUP) == "Cache lookup"

    now = _aware()
    result = TraceSearchResult(
        url="https://example.com/a",
        cached=True,
        cache_tier="exact",
        cached_at=now,
        cache_age_seconds=15,
    )
    search_out = TraceSearchOutput(
        query="polyweb",
        results=[result],
        cache_hit_tier="exact",
        cached_at=now,
        cache_age_seconds=15,
        cache_category="evergreen",
    )
    fetch_out = TraceFetchOutput(
        url="https://example.com/a",
        cache_hit_tier="url",
        cached_at=now,
        cache_age_seconds=5,
        cache_category="semi_static",
    )
    summary = TraceSummary(
        trace_id="a" * 32,
        started_at=now,
        duration_ms=4,
        outcome=TraceOutcome.SUCCESS,
        cache_hit_tier="exact",
        cached_at=now,
        cache_age_seconds=15,
        cache_category="evergreen",
        cache_savings_usd="0.005",
    )
    assert search_out.cache_hit_tier == "exact"
    assert fetch_out.cache_hit_tier == "url"
    assert summary.cache_savings_usd == "0.005"

    with pytest.raises(ValidationError):
        TraceSearchResult(url="https://example.com/a", cache_age_seconds=-1)
    with pytest.raises(ValidationError):
        TraceSummary(
            trace_id="a" * 32,
            started_at=now,
            duration_ms=4,
            outcome=TraceOutcome.SUCCESS,
            cache_age_seconds=-1,
        )

    exec_settings = ExecutionSettings(
        fetch_cache_ttl_seconds=3600,
        cache_scope=CacheScope.PROJECT,
        cache_semantic_enabled=True,
        cache_similarity_threshold=0.88,
        cache_fast_accept_threshold=0.96,
        cache_rerank_verify=True,
        cache_rerank_threshold=0.90,
        cache_ttl_dynamic_seconds=180,
        cache_ttl_evergreen_seconds=604800,
    )
    assert exec_settings.cache_scope is CacheScope.PROJECT
    assert ExecutionSettings().cache_scope is None
    with pytest.raises(ValidationError):
        ExecutionSettings(cache_similarity_threshold=0.49)
    with pytest.raises(ValidationError):
        ExecutionSettings(cache_fast_accept_threshold=0.79)
    with pytest.raises(ValidationError):
        ExecutionSettings(cache_ttl_evergreen_seconds=2_592_001)
