"""4-stage 3-zone semantic, BM25, and hybrid (RRF) cache engine + async SystemOne indexing.

Implements :class:`~polyweb.services.cache_service.SemanticEngineHook`:
- Stage 1: candidate retrieval per ``retrieval_mode`` (``exact_only``, ``bm25``,
  ``dense``, ``hybrid`` RRF fusing dense vector similarity + FTS5 BM25).
- Stage 2: deterministic lexical & entity equivalence guard (<0.5 ms).
- Stage 3: 3-zone decision gate (fast-accept >= ``fast_accept_threshold``,
  gray-zone symmetric reranker verification >= ``rerank_threshold``, else miss).
- Write path (async, 0 ms read impact): SystemOne / heuristic volatility
  classification -> updates L1 TTL/category -> embeds & upserts pointer into
  the active pluggable vector store (embedded SQLite or external Qdrant).
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import urlparse

from polyweb.adapters.cache_classifier import (
    QueryClassifier,
    build_query_classifier,
)
from polyweb.adapters.cache_embedding import (
    EmbeddingProvider,
    build_embedding_provider,
)
from polyweb.adapters.cache_reranker import (
    RerankerProvider,
    build_reranker_provider,
)
from polyweb.infrastructure.secrets import AsyncSecretStore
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
from polyweb.persistence.cache.protocols import CacheStoreBundle, SemanticCacheStore
from polyweb.persistence.cache.qdrant_store import QdrantSemanticStore
from polyweb.persistence.cache.sparse_encoding import encode_sparse_terms
from polyweb.services.cache_policy import (
    embedding_fingerprint,
    normalize_query,
    passes_lexical_entity_guard,
)
from polyweb.services.cache_service import SemanticEngineHook, SemanticLookupOutcome

logger = logging.getLogger(__name__)

_RRF_K = 60.0
_BM25_ONLY_ACCEPT_MIN_OVERLAP = 0.65

VAULT_SLOT_QDRANT = "cache.qdrant.api_key"
VAULT_SLOT_EMBEDDING = "cache.embedding.api_key"
VAULT_SLOT_RERANK = "cache.rerank.api_key"
VAULT_SLOT_CLASSIFIER = "cache.classifier.api_key"


@dataclass(frozen=True)
class _RankedCandidate:
    exact_key: str
    normalized_query: str
    dense_score: float | None
    bm25_score: float | None
    rrf_score: float
    from_dense: bool
    from_bm25: bool


def _token_jaccard(a: str, b: str) -> float:
    sa = {t for t in a.lower().split() if len(t) > 1}
    sb = {t for t in b.lower().split() if len(t) > 1}
    if not sa or not sb:
        return 0.0
    return len(sa & sb) / len(sa | sb)


def fuse_dense_and_bm25(
    dense_matches: Sequence[SemanticMatch],
    bm25_matches: Sequence[SparseMatch],
    *,
    limit: int = 5,
) -> list[_RankedCandidate]:
    """Fuse dense vector matches and BM25 lexical matches with Reciprocal Rank Fusion."""

    by_key: dict[str, dict[str, Any]] = {}
    for rank, dm in enumerate(dense_matches, start=1):
        slot = by_key.setdefault(
            dm.exact_key,
            {
                "exact_key": dm.exact_key,
                "normalized_query": dm.normalized_query,
                "dense_score": None,
                "bm25_score": None,
                "rrf": 0.0,
                "from_dense": False,
                "from_bm25": False,
            },
        )
        slot["dense_score"] = max(slot["dense_score"] or 0.0, dm.score)
        slot["rrf"] += 1.0 / (_RRF_K + rank)
        slot["from_dense"] = True

    for rank, sm in enumerate(bm25_matches, start=1):
        slot = by_key.setdefault(
            sm.exact_key,
            {
                "exact_key": sm.exact_key,
                "normalized_query": sm.normalized_query,
                "dense_score": None,
                "bm25_score": None,
                "rrf": 0.0,
                "from_dense": False,
                "from_bm25": False,
            },
        )
        slot["bm25_score"] = sm.bm25_score
        slot["rrf"] += 1.0 / (_RRF_K + rank)
        slot["from_bm25"] = True

    ranked = [
        _RankedCandidate(
            exact_key=item["exact_key"],
            normalized_query=item["normalized_query"],
            dense_score=item["dense_score"],
            bm25_score=item["bm25_score"],
            rrf_score=item["rrf"],
            from_dense=item["from_dense"],
            from_bm25=item["from_bm25"],
        )
        for item in by_key.values()
    ]
    ranked.sort(key=lambda c: (c.rrf_score, c.dense_score or 0.0), reverse=True)
    return ranked[: max(1, limit)]


def _extract_result_domains(response: SearchResponse) -> tuple[str, ...]:
    domains: list[str] = []
    for item in response.results[:8]:
        host = (urlparse(str(item.url)).hostname or "").lower()
        if host and host not in domains:
            domains.append(host)
    return tuple(domains)


def _extract_published_dates(response: SearchResponse) -> tuple[datetime, ...]:
    return tuple(item.published_at for item in response.results if item.published_at is not None)


class SemanticCacheEngine(SemanticEngineHook):
    """Dynamic semantic/BM25/hybrid lookup + async SystemOne write-path indexer."""

    def __init__(
        self,
        bundle: CacheStoreBundle,
        *,
        secret_store: AsyncSecretStore | None = None,
        embedding_override: EmbeddingProvider | None = None,
        reranker_override: RerankerProvider | None = None,
        classifier_override: QueryClassifier | None = None,
        vector_store_override: SemanticCacheStore | None = None,
    ) -> None:
        self._bundle = bundle
        self._secret_store = secret_store
        self._embedding_override = embedding_override
        self._reranker_override = reranker_override
        self._classifier_override = classifier_override
        self._vector_store_override = vector_store_override

        self._embed_cache: tuple[tuple[Any, ...], EmbeddingProvider | None] = ((), None)
        self._rerank_cache: tuple[tuple[Any, ...], RerankerProvider | None] = ((), None)
        self._classifier_cache: tuple[tuple[Any, ...], QueryClassifier | None] = ((), None)
        self._qdrant_cache: tuple[tuple[Any, ...], QdrantSemanticStore | None] = ((), None)
        self._secret_cache: dict[str, tuple[float, str | None]] = {}

    async def _secret(self, slot: str | None) -> str | None:
        if not slot or self._secret_store is None:
            return None
        now = time.monotonic()
        cached = self._secret_cache.get(slot)
        if cached is not None and (now - cached[0]) < 30.0:
            return cached[1]
        try:
            val = await self._secret_store.get(slot)
        except Exception:
            return None
        self._secret_cache[slot] = (now, val)
        return val

    async def _get_embedder(self, policy: EffectiveCachePolicy) -> EmbeddingProvider | None:
        if self._embedding_override is not None:
            return self._embedding_override
        if policy.embedding_backend is EmbeddingBackendKind.NONE:
            return None
        api_key = await self._secret(policy.embedding_credential_id)
        sig = (
            policy.embedding_backend,
            policy.embedding_base_url,
            policy.embedding_model,
            api_key,
        )
        if self._embed_cache[0] == sig:
            return self._embed_cache[1]
        old = self._embed_cache[1]
        provider = build_embedding_provider(
            backend=policy.embedding_backend,
            base_url=policy.embedding_base_url,
            model=policy.embedding_model,
            api_key=api_key,
        )
        self._embed_cache = (sig, provider)
        if old is not None:
            await old.aclose()
        return provider

    async def _get_reranker(self, policy: EffectiveCachePolicy) -> RerankerProvider | None:
        if self._reranker_override is not None:
            return self._reranker_override
        if policy.rerank_backend is RerankBackendKind.NONE:
            return None
        api_key = await self._secret(policy.rerank_credential_id)
        sig = (
            policy.rerank_backend,
            policy.rerank_protocol,
            policy.rerank_base_url,
            policy.rerank_model,
            api_key,
        )
        if self._rerank_cache[0] == sig:
            return self._rerank_cache[1]
        old = self._rerank_cache[1]
        provider = build_reranker_provider(
            backend=policy.rerank_backend,
            protocol=policy.rerank_protocol,
            base_url=policy.rerank_base_url,
            model=policy.rerank_model,
            api_key=api_key,
        )
        self._rerank_cache = (sig, provider)
        if old is not None:
            await old.aclose()
        return provider

    async def _get_classifier(self, policy: EffectiveCachePolicy) -> QueryClassifier | None:
        if self._classifier_override is not None:
            return self._classifier_override
        if policy.classifier_backend is ClassifierBackendKind.HEURISTIC:
            return None
        api_key = await self._secret(policy.classifier_credential_id)
        sig = (
            policy.classifier_backend,
            policy.classifier_base_url,
            policy.classifier_model,
            api_key,
        )
        if self._classifier_cache[0] == sig:
            return self._classifier_cache[1]
        old = self._classifier_cache[1]
        classifier = build_query_classifier(
            backend=policy.classifier_backend,
            base_url=policy.classifier_base_url,
            model=policy.classifier_model,
            api_key=api_key,
        )
        self._classifier_cache = (sig, classifier)
        if old is not None:
            await old.aclose()
        return classifier

    async def _get_vector_store(self, policy: EffectiveCachePolicy) -> SemanticCacheStore | None:
        if self._vector_store_override is not None:
            return self._vector_store_override
        if policy.backend is CacheBackendKind.QDRANT and policy.qdrant_url:
            api_key = await self._secret(policy.qdrant_credential_id)
            sig = (policy.qdrant_url, policy.qdrant_collection, api_key)
            if self._qdrant_cache[0] == sig:
                return self._qdrant_cache[1]
            old = self._qdrant_cache[1]
            store = QdrantSemanticStore(
                url=policy.qdrant_url,
                collection=policy.qdrant_collection,
                api_key=api_key,
            )
            self._qdrant_cache = (sig, store)
            if old is not None:
                await old.aclose()
            return store
        return self._bundle.semantic

    async def _stage1_candidates(
        self,
        *,
        norm_query: str,
        policy: EffectiveCachePolicy,
        decision: CachePolicyDecision,
        filter_hash: str,
        now: datetime,
    ) -> tuple[list[_RankedCandidate], float]:
        mode = policy.retrieval_mode
        if mode is CacheRetrievalMode.EXACT_ONLY:
            return [], 0.0

        bm25_matches: list[SparseMatch] = []
        dense_matches: list[SemanticMatch] = []
        infer_ms = 0.0

        want_bm25 = mode in (CacheRetrievalMode.BM25, CacheRetrievalMode.HYBRID)
        want_dense = mode in (CacheRetrievalMode.DENSE, CacheRetrievalMode.HYBRID)

        async def _run_bm25() -> list[SparseMatch]:
            if not want_bm25 or self._bundle.sparse is None:
                return []
            return await self._bundle.sparse.search_bm25(
                scopes=decision.read_scopes,
                filter_hash=filter_hash,
                query=norm_query,
                now=now,
                limit=5,
            )

        async def _run_dense() -> tuple[list[SemanticMatch], float]:
            if not want_dense:
                return [], 0.0
            embedder = await self._get_embedder(policy)
            vec_store = await self._get_vector_store(policy)
            fp = embedding_fingerprint(
                model_id=policy.embedding_model,
                dimensions=policy.embedding_dimensions,
            )
            if embedder is None or vec_store is None or fp is None:
                return [], 0.0
            e0 = time.perf_counter()
            vector = await embedder.embed_one(norm_query, dimensions=policy.embedding_dimensions)
            elapsed_ms = (time.perf_counter() - e0) * 1000.0
            matches = await vec_store.query_similar(
                scopes=decision.read_scopes,
                filter_hash=filter_hash,
                embedding_fingerprint=fp,
                dense_vector=vector,
                now_epoch=int(now.timestamp()),
                limit=5,
                min_score=policy.cache_similarity_threshold,
                hybrid=False,
            )
            return matches, elapsed_ms

        bm25_matches, (dense_matches, infer_ms) = await asyncio.gather(_run_bm25(), _run_dense())
        return fuse_dense_and_bm25(dense_matches, bm25_matches, limit=5), infer_ms

    def _hit_tier_for(self, candidate: _RankedCandidate, mode: CacheRetrievalMode) -> CacheHitTier:
        if mode is CacheRetrievalMode.BM25 or (candidate.from_bm25 and not candidate.from_dense):
            return CacheHitTier.BM25
        if mode is CacheRetrievalMode.HYBRID and candidate.from_dense and candidate.from_bm25:
            return CacheHitTier.HYBRID
        return CacheHitTier.SEMANTIC

    async def _evaluate_candidate(
        self,
        *,
        raw_query: str,
        norm_query: str,
        candidate: _RankedCandidate,
        policy: EffectiveCachePolicy,
        reranker: RerankerProvider | None,
    ) -> tuple[bool, float | None, float]:
        """Apply Stage 2 lexical/entity guard + Stage 3 3-zone fast-accept/rerank gate."""

        if not passes_lexical_entity_guard(raw_query, candidate.normalized_query):
            return False, None, 0.0
        dense_score = candidate.dense_score

        # Zone 1: Fast-accept when dense cosine >= fast_accept_threshold.
        if dense_score is not None and dense_score >= policy.cache_fast_accept_threshold:
            return True, dense_score, 0.0

        # Zone 2: Gray zone (dense between [sim, fast_accept) OR BM25-only match).
        if dense_score is not None and dense_score < policy.cache_similarity_threshold:
            return False, None, 0.0

        if policy.cache_rerank_verify and reranker is not None:
            r0 = time.perf_counter()
            eq_score = await reranker.score_equivalence(norm_query, candidate.normalized_query)
            rerank_ms = (time.perf_counter() - r0) * 1000.0
            if eq_score >= policy.cache_rerank_threshold:
                return True, (dense_score if dense_score is not None else eq_score), rerank_ms
            return False, None, rerank_ms

        # No reranker configured: dense matches >= similarity threshold accept;
        # BM25-only matches require high token overlap to prevent false positives.
        if dense_score is not None and dense_score >= policy.cache_similarity_threshold:
            return True, dense_score, 0.0
        overlap = _token_jaccard(norm_query, candidate.normalized_query)
        if overlap >= _BM25_ONLY_ACCEPT_MIN_OVERLAP:
            return True, round(overlap, 4), 0.0
        return False, None, 0.0

    async def lookup(
        self,
        *,
        request: SearchRequest,
        policy: EffectiveCachePolicy,
        decision: CachePolicyDecision,
        filter_hash: str,
        now: datetime,
    ) -> tuple[SemanticLookupOutcome | None, float]:
        norm_query = normalize_query(request.query)
        candidates, infer_ms = await self._stage1_candidates(
            norm_query=norm_query,
            policy=policy,
            decision=decision,
            filter_hash=filter_hash,
            now=now,
        )
        if not candidates:
            return None, infer_ms

        reranker = await self._get_reranker(policy) if policy.cache_rerank_verify else None
        for cand in candidates:
            accepted, sim_score, r_ms = await self._evaluate_candidate(
                raw_query=request.query,
                norm_query=norm_query,
                candidate=cand,
                policy=policy,
                reranker=reranker,
            )
            infer_ms += r_ms
            if not accepted:
                continue
            entry = await self._bundle.exact.get_exact_by_key(cache_key=cand.exact_key, now=now)
            if entry is None or entry.cached_limit < request.limit:
                continue
            tier = self._hit_tier_for(cand, policy.retrieval_mode)
            return (
                SemanticLookupOutcome(
                    entry=entry,
                    tier=tier,
                    similarity=sim_score,
                    model_inference_ms=infer_ms,
                ),
                infer_ms,
            )
        return None, infer_ms

    async def _reclassify_async(
        self,
        *,
        entry: ExactCacheEntry,
        policy: EffectiveCachePolicy,
        response: SearchResponse,
    ) -> tuple[CacheVolatilityTier, datetime]:
        classifier = await self._get_classifier(policy)
        if classifier is None:
            return entry.category, entry.expires_at
        try:
            result = await classifier.classify(
                entry.raw_query,
                policy=policy,
                published_dates=_extract_published_dates(response),
                result_domains=_extract_result_domains(response),
            )
        except Exception:
            logger.warning(
                "async SystemOne classification failed; keeping heuristic", exc_info=True
            )
            return entry.category, entry.expires_at
        new_expires = entry.created_at + timedelta(seconds=max(1, result.recommended_ttl_seconds))
        new_stale = entry.created_at + timedelta(seconds=max(0, result.stale_after_seconds))
        await self._bundle.exact.update_exact_classification(
            cache_key=entry.cache_key,
            category=result.category,
            sub_category=result.sub_category,
            expires_at=new_expires,
            stale_at=new_stale,
        )
        return result.category, new_expires

    async def index_entry(
        self,
        *,
        entry: ExactCacheEntry,
        policy: EffectiveCachePolicy,
        response: SearchResponse,
    ) -> None:
        category, expires_at = await self._reclassify_async(
            entry=entry, policy=policy, response=response
        )
        if category is CacheVolatilityTier.REALTIME:
            return
        if policy.retrieval_mode in (CacheRetrievalMode.EXACT_ONLY, CacheRetrievalMode.BM25):
            return
        embedder = await self._get_embedder(policy)
        vec_store = await self._get_vector_store(policy)
        fp = embedding_fingerprint(
            model_id=policy.embedding_model,
            dimensions=policy.embedding_dimensions,
        )
        if embedder is None or vec_store is None or fp is None:
            return
        vector = await embedder.embed_one(
            entry.normalized_query, dimensions=policy.embedding_dimensions
        )
        sparse_indices, sparse_values = encode_sparse_terms(entry.normalized_query)
        pointer = SemanticPointer(
            entry_id=entry.cache_key,
            exact_key=entry.cache_key,
            scope=entry.scope,
            filter_hash=entry.filter_hash,
            embedding_fingerprint=fp,
            normalized_query=entry.normalized_query,
            raw_query=entry.raw_query,
            category=category,
            pinned=entry.pinned,
            expires_at_epoch=int(expires_at.timestamp()),
        )
        await vec_store.upsert_pointer(
            pointer,
            dense_vector=vector,
            sparse_indices=sparse_indices,
            sparse_values=sparse_values,
        )

    async def delete_exact_keys(self, exact_keys: list[str]) -> int:
        if not exact_keys:
            return 0
        removed = 0
        if self._vector_store_override is not None:
            removed += await self._vector_store_override.delete_pointers(entry_ids=exact_keys)
        if self._bundle.semantic is not None:
            removed += await self._bundle.semantic.delete_pointers(entry_ids=exact_keys)
        qdrant = self._qdrant_cache[1]
        if qdrant is not None:
            removed += await qdrant.delete_pointers(entry_ids=exact_keys)
        return removed

    async def rerank_results(
        self,
        query: str,
        results: Sequence[SearchResult],
        *,
        policy: EffectiveCachePolicy,
    ) -> list[SearchResult]:
        """Optional post-RRF snippet reranking for multi-provider fanout search."""

        if not policy.fanout_rerank_enabled or len(results) < 2:
            return list(results)
        reranker = await self._get_reranker(policy)
        if reranker is None:
            return list(results)
        texts = [f"{r.title}. {r.snippet}".strip() for r in results]
        try:
            scores = await reranker.score_pairs(query, texts)
        except Exception:
            logger.warning("fanout snippet reranking failed; keeping RRF order", exc_info=True)
            return list(results)
        paired = sorted(
            zip(results, scores, strict=True),
            key=lambda item: item[1],
            reverse=True,
        )
        return [item.model_copy(update={"score": round(score, 4)}) for item, score in paired]

    async def aclose(self) -> None:
        for obj in (
            self._embed_cache[1],
            self._rerank_cache[1],
            self._classifier_cache[1],
            self._qdrant_cache[1],
        ):
            if obj is not None:
                await obj.aclose()
        self._embed_cache = ((), None)
        self._rerank_cache = ((), None)
        self._classifier_cache = ((), None)
        self._qdrant_cache = ((), None)


__all__ = [
    "VAULT_SLOT_CLASSIFIER",
    "VAULT_SLOT_EMBEDDING",
    "VAULT_SLOT_QDRANT",
    "VAULT_SLOT_RERANK",
    "SemanticCacheEngine",
    "fuse_dense_and_bm25",
]
