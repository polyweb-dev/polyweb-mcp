"""Unit tests for the 4-stage 3-zone SemanticCacheEngine (BM25, dense, hybrid, rerank)."""

from __future__ import annotations

import asyncio
import math
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest

from polyweb.adapters.cache_classifier import SystemOneMockClassifier
from polyweb.models.cache import (
    CacheBackendKind,
    CacheHitTier,
    CachePolicyDecision,
    CacheRetrievalMode,
    CacheVolatilityTier,
    ClassifierBackendKind,
    EffectiveCachePolicy,
    EmbeddingBackendKind,
    ExactCacheEntry,
    RerankBackendKind,
    SemanticMatch,
    SemanticPointer,
    SparseMatch,
)
from polyweb.models.contracts import SearchRequest, SearchResponse, SearchResult
from polyweb.persistence.cache.factory import open_sqlite_cache_bundle
from polyweb.services.cache_semantic import SemanticCacheEngine, fuse_dense_and_bm25


class _StubEmbedder:
    """Deterministic test embedder mapping known phrases to controlled cosine angles."""

    def __init__(self, vectors: dict[str, list[float]], *, fail: bool = False) -> None:
        self._vectors = vectors
        self.fail = fail
        self.calls = 0

    async def embed_one(self, text: str, *, dimensions: int | None = None) -> list[float]:
        self.calls += 1
        if self.fail:
            raise RuntimeError("embedder unavailable")
        vec = list(self._vectors.get(text, [0.0, 0.0, 0.0, 1.0]))
        if dimensions is not None and len(vec) < dimensions:
            vec.extend([0.0] * (dimensions - len(vec)))
        norm = math.sqrt(sum(x * x for x in vec))
        return [x / norm for x in vec] if norm > 0 else vec

    async def probe(
        self, *, configured_dimensions: int | None = None
    ) -> tuple[bool, int | None, str]:
        del configured_dimensions
        return True, 4, "stub"

    async def aclose(self) -> None:
        return None


class _StubReranker:
    def __init__(self, score: float) -> None:
        self.score = score
        self.calls = 0

    async def score_pairs(self, query: str, texts: Sequence[str]) -> list[float]:
        del query
        self.calls += 1
        return [max(0.0, self.score - 0.1 * idx) for idx, _ in enumerate(texts)]

    async def score_equivalence(self, incoming_query: str, cached_query: str) -> float:
        del incoming_query, cached_query
        self.calls += 1
        return self.score

    async def probe(self) -> tuple[bool, str]:
        return True, "stub"

    async def aclose(self) -> None:
        return None


def _sample_response(query: str) -> SearchResponse:
    return SearchResponse(
        query=query,
        provider="exa",
        results=[
            SearchResult(
                title="RRF guide",
                url="https://docs.example.com/rrf",
                snippet="Reciprocal rank fusion combines ranked lists cleanly.",
            ),
            SearchResult(
                title="BM25 guide",
                url="https://docs.example.com/bm25",
                snippet="BM25 ranks lexical term matches.",
            ),
        ],
    )


def _exact_entry(
    *,
    key: str,
    scope: str,
    query: str,
    now: datetime,
    context_hash: str = "ctx-1",
    category: CacheVolatilityTier = CacheVolatilityTier.SEMI_STATIC,
) -> ExactCacheEntry:
    resp = _sample_response(query)
    payload = resp.model_dump_json()
    return ExactCacheEntry(
        cache_key=key,
        scope=scope,
        project_id=uuid4(),
        account_id=uuid4(),
        operation="search",
        provider="exa",
        raw_query=query,
        normalized_query=query.lower(),
        context_hash=context_hash,
        cached_limit=5,
        payload_json=payload,
        payload_bytes=len(payload),
        category=category,
        created_at=now,
        expires_at=now + timedelta(hours=1),
        last_accessed_at=now,
    )


@pytest.mark.asyncio
async def test_semantic_engine_3zone_fast_accept_gray_zone_stage2_guard_and_hybrid(
    tmp_path: Path,
) -> None:
    bundle = open_sqlite_cache_bundle(tmp_path / "sem.db")
    now = datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC)
    scope = "account:1"
    embedder = _StubEmbedder(
        {
            "what is reciprocal rank fusion": [1.0, 0.0, 0.0, 0.0],
            "explain reciprocal rank fusion": [0.99, 0.14, 0.0, 0.0],
            "how to merge ranked search lists": [0.91, 0.415, 0.0, 0.0],
            "python 3.12 release features": [0.0, 0.0, 1.0, 0.0],
            "python 3.13 release features": [0.0, 0.0, 0.995, 0.1],
            "fix econnrefused error": [0.0, 1.0, 0.0, 0.0],
            "fix etimedout error": [0.0, 0.995, 0.1, 0.0],
        }
    )
    reranker = _StubReranker(score=0.94)
    engine = SemanticCacheEngine(
        bundle,
        embedding_override=embedder,
        reranker_override=reranker,
        classifier_override=SystemOneMockClassifier(),
    )
    # Also verifies TEI with embedding_model=None computes effective fingerprint cleanly.
    policy = EffectiveCachePolicy(
        cache_enabled=True,
        cache_semantic_enabled=True,
        retrieval_mode=CacheRetrievalMode.HYBRID,
        embedding_backend=EmbeddingBackendKind.TEI,
        embedding_model=None,
        embedding_dimensions=64,
        rerank_backend=RerankBackendKind.TEI,
        classifier_backend=ClassifierBackendKind.SYSTEMONE_MOCK,
        cache_similarity_threshold=0.86,
        cache_fast_accept_threshold=0.96,
        cache_rerank_verify=True,
        cache_rerank_threshold=0.90,
    )
    decision = CachePolicyDecision(
        allow_read=True,
        allow_write=True,
        allow_semantic=True,
        read_scopes=(scope,),
        write_scope=scope,
    )
    try:
        # 1) Index evergreen, versioned, POSIX errno, and realtime queries
        for key, query in (
            ("k-rrf", "what is reciprocal rank fusion"),
            ("k-py312", "python 3.12 release features"),
            ("k-errno", "fix ECONNREFUSED error"),
            ("k-rt", "AAPL stock price"),
        ):
            entry = _exact_entry(key=key, scope=scope, query=query, now=now)
            await bundle.store.put_exact(entry)
            await engine.index_entry(entry=entry, policy=policy, response=_sample_response(query))

        updated = await bundle.store.get_exact_by_key(cache_key="k-rrf", now=now)
        assert updated is not None and updated.category is CacheVolatilityTier.EVERGREEN
        rt_updated = await bundle.store.get_exact_by_key(cache_key="k-rt", now=now)
        assert rt_updated is not None and rt_updated.category is CacheVolatilityTier.REALTIME

        # 2) Fast-accept hit (>= 0.96) skips reranker completely!
        outcome, infer_ms = await engine.lookup(
            request=SearchRequest(query="explain reciprocal rank fusion", limit=3),
            policy=policy,
            decision=decision,
            context_hash="ctx-1",
            now=now,
        )
        assert outcome is not None and outcome.entry.cache_key == "k-rrf"
        assert outcome.tier in (CacheHitTier.SEMANTIC, CacheHitTier.HYBRID)
        assert reranker.calls == 0
        assert infer_ms >= 0.0

        # 3) Different context_hash (different binding_id / extra_bundles) is strictly isolated!
        ctx_miss, _ = await engine.lookup(
            request=SearchRequest(query="explain reciprocal rank fusion", limit=3),
            policy=policy,
            decision=decision,
            context_hash="ctx-different-binding",
            now=now,
        )
        assert ctx_miss is None

        # 4) Gray-zone hit (0.91) verified by symmetric reranker -> HIT; low score -> MISS.
        gray_hit, _ = await engine.lookup(
            request=SearchRequest(query="how to merge ranked search lists", limit=3),
            policy=policy,
            decision=decision,
            context_hash="ctx-1",
            now=now,
        )
        assert gray_hit is not None and gray_hit.entry.cache_key == "k-rrf"
        assert reranker.calls == 1

        reranker.score = 0.40
        gray_miss, _ = await engine.lookup(
            request=SearchRequest(query="how to merge ranked search lists", limit=3),
            policy=policy,
            decision=decision,
            context_hash="ctx-1",
            now=now,
        )
        assert gray_miss is None

        # 5) Stage 2 lexical guard blocks version mismatch AND POSIX errno mismatch,
        # while matching ECONNREFUSED <-> econnrefused case-insensitively.
        assert (
            await engine.lookup(
                request=SearchRequest(query="python 3.13 release features", limit=3),
                policy=policy,
                decision=decision,
                context_hash="ctx-1",
                now=now,
            )
        )[0] is None
        errno_hit, _ = await engine.lookup(
            request=SearchRequest(query="fix econnrefused error", limit=3),
            policy=policy,
            decision=decision,
            context_hash="ctx-1",
            now=now,
        )
        assert errno_hit is not None and errno_hit.entry.cache_key == "k-errno"
        assert (
            await engine.lookup(
                request=SearchRequest(query="fix ETIMEDOUT error", limit=3),
                policy=policy,
                decision=decision,
                context_hash="ctx-1",
                now=now,
            )
        )[0] is None

        # 6) REALTIME entries are excluded from BM25 & dense L2 retrieval.
        rt_policy = policy.model_copy(
            update={"retrieval_mode": CacheRetrievalMode.BM25, "cache_rerank_verify": False}
        )
        assert (
            await engine.lookup(
                request=SearchRequest(query="AAPL stock price", limit=3),
                policy=rt_policy,
                decision=decision,
                context_hash="ctx-1",
                now=now,
            )
        )[0] is None

        # 7) BM25-only mode matches exact content tokens without calling embedder!
        embed_before = embedder.calls
        bm25_hit, _ = await engine.lookup(
            request=SearchRequest(query="reciprocal rank fusion", limit=3),
            policy=rt_policy,
            decision=decision,
            context_hash="ctx-1",
            now=now,
        )
        assert bm25_hit is not None and bm25_hit.tier is CacheHitTier.BM25
        assert embedder.calls == embed_before

        # 8) Delete exact keys removes vector pointers
        assert await engine.delete_exact_keys(["k-rrf"]) >= 1
    finally:
        await engine.aclose()
        await bundle.aclose()


@pytest.mark.asyncio
async def test_bm25_rejects_entity_swap_and_hybrid_dense_rejection_and_falls_back_on_error(
    tmp_path: Path,
) -> None:
    """Stopword-inflated Jaccard must never serve France for Germany; embedder outage falls back."""

    bundle = open_sqlite_cache_bundle(tmp_path / "bm25-guard.db")
    now = datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC)
    scope = "account:1"
    embedder = _StubEmbedder(
        {
            "what is the capital of france": [1.0, 0.0, 0.0, 0.0],
            # Dense explicitly rejects Germany vs France (orthogonal = 0.0 cosine)
            "what is the capital of germany": [0.0, 1.0, 0.0, 0.0],
            # Even identical content tokens rejected by dense must NOT bypass dense in HYBRID!
            "capital of france": [0.0, 0.0, 1.0, 0.0],
        }
    )
    engine = SemanticCacheEngine(bundle, embedding_override=embedder)
    decision = CachePolicyDecision(
        allow_read=True,
        allow_write=True,
        allow_semantic=True,
        read_scopes=(scope,),
        write_scope=scope,
    )
    hybrid_no_rerank = EffectiveCachePolicy(
        cache_enabled=True,
        cache_semantic_enabled=True,
        retrieval_mode=CacheRetrievalMode.HYBRID,
        embedding_backend=EmbeddingBackendKind.TEI,
        embedding_dimensions=64,
        cache_rerank_verify=False,
    )
    bm25_no_rerank = hybrid_no_rerank.model_copy(update={"retrieval_mode": CacheRetrievalMode.BM25})
    try:
        entry = _exact_entry(
            key="k-france", scope=scope, query="what is the capital of france", now=now
        )
        await bundle.store.put_exact(entry)
        await engine.index_entry(
            entry=entry, policy=hybrid_no_rerank, response=_sample_response(entry.raw_query)
        )

        # 1) Pure BM25 without reranker MUST reject France -> Germany!
        assert (
            await engine.lookup(
                request=SearchRequest(query="what is the capital of germany", limit=3),
                policy=bm25_no_rerank,
                decision=decision,
                context_hash="ctx-1",
                now=now,
            )
        )[0] is None

        # 2) Pure BM25 DOES accept stopword-only rephrasing ("capital of france").
        exact_tokens_hit, _ = await engine.lookup(
            request=SearchRequest(query="capital of france", limit=3),
            policy=bm25_no_rerank,
            decision=decision,
            context_hash="ctx-1",
            now=now,
        )
        assert exact_tokens_hit is not None and exact_tokens_hit.entry.cache_key == "k-france"

        # 3) In HYBRID mode when dense ran and rejected candidate, BM25-only must NOT accept it.
        assert (
            await engine.lookup(
                request=SearchRequest(query="capital of france", limit=3),
                policy=hybrid_no_rerank,
                decision=decision,
                context_hash="ctx-1",
                now=now,
            )
        )[0] is None

        # 4) When embedder/Qdrant raises an error in HYBRID mode, fall back cleanly to BM25!
        embedder.fail = True
        fallback_hit, _ = await engine.lookup(
            request=SearchRequest(query="capital of france", limit=3),
            policy=hybrid_no_rerank,
            decision=decision,
            context_hash="ctx-1",
            now=now,
        )
        assert fallback_hit is not None and fallback_hit.tier is CacheHitTier.BM25
    finally:
        await engine.aclose()
        await bundle.aclose()


@pytest.mark.asyncio
async def test_concurrent_purge_during_index_leaves_zero_orphans_and_cold_qdrant_delete(
    tmp_path: Path,
) -> None:
    bundle = open_sqlite_cache_bundle(tmp_path / "race.db")
    now = datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC)
    scope = "account:1"

    class _TrackingExternalStore:
        backend_kind = CacheBackendKind.QDRANT

        def __init__(self) -> None:
            self.live_keys: set[str] = set()
            self.deleted: list[str] = []
            self.on_upsert_hook: asyncio.Event | None = None
            self.proceed_upsert: asyncio.Event | None = None

        async def ensure_ready(self, *, dimensions: int) -> None:
            del dimensions

        async def upsert_pointer(
            self, pointer: SemanticPointer, *, dense_vector: Sequence[float]
        ) -> None:
            del dense_vector
            if self.on_upsert_hook is not None and self.proceed_upsert is not None:
                self.on_upsert_hook.set()
                await self.proceed_upsert.wait()
            self.live_keys.add(pointer.exact_key)

        async def query_similar(self, **_kwargs: object) -> list[SemanticMatch]:
            return []

        async def delete_by_keys(self, entry_ids: Sequence[str]) -> int:
            for key in entry_ids:
                self.deleted.append(key)
                self.live_keys.discard(key)
            return len(entry_ids)

        async def health_check(self) -> tuple[bool, str]:
            return True, "ok"

        async def aclose(self) -> None:
            return None

    ext_store = _TrackingExternalStore()
    ext_store.on_upsert_hook = asyncio.Event()
    ext_store.proceed_upsert = asyncio.Event()

    embedder = _StubEmbedder({"how does wal work": [1.0, 0.0, 0.0, 0.0]})
    policy = EffectiveCachePolicy(
        cache_enabled=True,
        cache_semantic_enabled=True,
        backend=CacheBackendKind.QDRANT,
        qdrant_url="http://127.0.0.1:6333",
        retrieval_mode=CacheRetrievalMode.DENSE,
        embedding_backend=EmbeddingBackendKind.TEI,
        embedding_dimensions=64,
    )
    engine = SemanticCacheEngine(
        bundle,
        embedding_override=embedder,
        vector_store_override=ext_store,
        policy_loader=lambda: asyncio.sleep(0, result=policy),
    )
    try:
        entry = _exact_entry(key="k-race", scope=scope, query="how does wal work", now=now)
        await bundle.store.put_exact(entry)

        # Start indexing; pause mid-upsert to Qdrant, purge L1 while network upsert is in flight!
        idx_task = asyncio.create_task(
            engine.index_entry(entry=entry, policy=policy, response=_sample_response("wal"))
        )
        await ext_store.on_upsert_hook.wait()
        await bundle.store.purge_exact(include_pinned=True)
        ext_store.proceed_upsert.set()
        await idx_task

        # Post-upsert compensation deleted the orphaned Qdrant pointer!
        assert "k-race" not in ext_store.live_keys
        assert "k-race" in ext_store.deleted

        # Cold-start delete_exact_keys works even without explicit policy passed in.
        ext_store.live_keys.add("k-cold")
        removed = await engine.delete_exact_keys(["k-cold"])
        assert removed >= 1
        assert "k-cold" not in ext_store.live_keys
    finally:
        await engine.aclose()
        await bundle.aclose()


@pytest.mark.asyncio
async def test_config_swap_during_inflight_request_and_vault_revision_secret_isolation(
    tmp_path: Path,
) -> None:
    """Shared AsyncClient never closes mid-request; vault_revision prevents secret leakage."""

    import httpx

    from polyweb.services.cache_semantic import vault_slot_name

    bundle = open_sqlite_cache_bundle(tmp_path / "swap.db")
    now = datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC)
    started_a = asyncio.Event()
    release_a = asyncio.Event()
    seen_calls: list[tuple[str, str | None]] = []

    class _MemSecretStore:
        def __init__(self, values: dict[str, str]) -> None:
            self.values = values

        async def get(self, name: str) -> str | None:
            return self.values.get(name)

        async def set(self, name: str, value: str) -> None:
            self.values[name] = value

        async def delete(self, name: str) -> None:
            self.values.pop(name, None)

    async def handler(req: httpx.Request) -> httpx.Response:
        seen_calls.append((str(req.url), req.headers.get("Authorization")))
        if req.url.host == "embed-a.local":
            started_a.set()
            await release_a.wait()
        return httpx.Response(200, json=[[1.0] + [0.0] * 63])

    secrets = _MemSecretStore(
        {
            vault_slot_name("embedding", 1): "secret-A",
            vault_slot_name("embedding", 2): "secret-B",
        }
    )
    engine = SemanticCacheEngine(bundle, secret_store=secrets)
    await engine._http_client.aclose()
    engine._http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    decision = CachePolicyDecision(
        allow_read=True,
        allow_write=True,
        allow_semantic=True,
        read_scopes=("account:1",),
        write_scope="account:1",
    )
    policy_a = EffectiveCachePolicy(
        cache_enabled=True,
        cache_semantic_enabled=True,
        retrieval_mode=CacheRetrievalMode.DENSE,
        embedding_backend=EmbeddingBackendKind.TEI,
        embedding_base_url="http://embed-a.local",
        embedding_dimensions=64,
        vault_revision=1,
    )
    policy_b = policy_a.model_copy(
        update={"embedding_base_url": "http://embed-b.local", "vault_revision": 2}
    )
    try:
        # Start slow request on policy_a; while in-flight, complete a request on policy_b!
        task_a = asyncio.create_task(
            engine.lookup(
                request=SearchRequest(query="query one", limit=3),
                policy=policy_a,
                decision=decision,
                context_hash="ctx-1",
                now=now,
            )
        )
        await started_a.wait()
        await engine.lookup(
            request=SearchRequest(query="query two", limit=3),
            policy=policy_b,
            decision=decision,
            context_hash="ctx-1",
            now=now,
        )
        release_a.set()
        # Neither request raises a closed-client error during live config swap.
        await task_a
        assert ("http://embed-a.local/embed", "Bearer secret-A") in seen_calls
        assert ("http://embed-b.local/embed", "Bearer secret-B") in seen_calls
        # Secret A was NEVER sent to endpoint B!
        assert ("http://embed-b.local/embed", "Bearer secret-A") not in seen_calls
    finally:
        await engine.aclose()
        await bundle.aclose()


def test_fuse_dense_and_bm25_promotes_consensus_candidates() -> None:
    dense = [
        SemanticMatch(
            entry_id="a",
            exact_key="a",
            scope="s",
            normalized_query="alpha",
            raw_query="Alpha",
            score=0.92,
        ),
        SemanticMatch(
            entry_id="b",
            exact_key="b",
            scope="s",
            normalized_query="beta",
            raw_query="Beta",
            score=0.90,
        ),
    ]
    sparse = [
        SparseMatch(
            exact_key="b", scope="s", normalized_query="beta", raw_query="Beta", bm25_score=-2.0
        )
    ]
    fused = fuse_dense_and_bm25(dense, sparse, limit=5)
    assert fused[0].exact_key == "b"
    assert fused[0].from_dense and fused[0].from_bm25
    assert fused[0].dense_score == pytest.approx(0.90)
    assert fused[0].raw_query == "Beta"


@pytest.mark.asyncio
async def test_bm25_only_strict_tokens_and_uncacheable_reclassification_deletes_l1(
    tmp_path: Path,
) -> None:
    from polyweb.models.cache import ClassificationResult

    bundle = open_sqlite_cache_bundle(tmp_path / "bm25-strict.db")
    now = datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC)
    scope = "account:1"

    class _UncacheableClassifier:
        async def classify(
            self,
            query: str,
            *,
            policy: EffectiveCachePolicy,
            tight_recency: bool = False,
            published_dates: Sequence[datetime] = (),
            result_domains: Sequence[str] = (),
        ) -> ClassificationResult:
            del policy, tight_recency, published_dates, result_domains
            if query == "ephemeral secret token":
                return ClassificationResult(
                    category=CacheVolatilityTier.REALTIME,
                    sub_category="ephemeral",
                    recommended_ttl_seconds=0,
                    confidence=0.99,
                    source=ClassifierBackendKind.SYSTEMONE_HTTP,
                    reason="uncacheable",
                    cacheable=False,
                )
            return ClassificationResult(
                category=CacheVolatilityTier.EVERGREEN,
                sub_category="reference",
                recommended_ttl_seconds=3600,
                confidence=0.95,
                source=ClassifierBackendKind.SYSTEMONE_MOCK,
                reason="ok",
                cacheable=True,
            )

        async def probe(self) -> tuple[bool, str]:
            return True, "ok"

        async def aclose(self) -> None:
            return None

    engine = SemanticCacheEngine(bundle, classifier_override=_UncacheableClassifier())
    bm25_policy = EffectiveCachePolicy(
        cache_enabled=True,
        cache_semantic_enabled=True,
        retrieval_mode=CacheRetrievalMode.BM25,
        classifier_backend=ClassifierBackendKind.SYSTEMONE_HTTP,
        cache_rerank_verify=False,
    )
    decision = CachePolicyDecision(
        allow_read=True,
        allow_write=True,
        allow_semantic=True,
        read_scopes=(scope,),
        write_scope=scope,
    )
    try:
        for key, query in (
            ("k-vit-c", "vitamin c benefits"),
            ("k-who-eiffel", "who built the eiffel tower"),
            ("k-tokyo", "東京 python"),
            ("k-uncacheable", "ephemeral secret token"),
        ):
            entry = _exact_entry(key=key, scope=scope, query=query, now=now)
            await bundle.store.put_exact(entry)
            await engine.index_entry(
                entry=entry, policy=bm25_policy, response=_sample_response(query)
            )

        # Single-letter tokens, interrogatives, and non-ASCII terms must NEVER collide in BM25!
        for incoming in (
            "vitamin d benefits",
            "when was the eiffel tower built",
            "大阪 python",
        ):
            hit, _ = await engine.lookup(
                request=SearchRequest(query=incoming, limit=3),
                policy=bm25_policy,
                decision=decision,
                context_hash="ctx-1",
                now=now,
            )
            assert hit is None, f"unexpected BM25 collision for {incoming!r}"

        # Uncacheable reclassification physically removes the L1 row from SQLite!
        assert await bundle.store.get_exact_by_key(cache_key="k-uncacheable", now=now) is None
        assert (
            await bundle.store.exact_entry_matches_version(
                cache_key="k-uncacheable", created_at_epoch=int(now.timestamp())
            )
            is False
        )
    finally:
        await engine.aclose()
        await bundle.aclose()
