"""4-stage 3-zone semantic, BM25, and hybrid (RRF) cache engine + async SystemOne indexing.

Implements :class:`~polyweb.services.cache_service.SemanticEngineHook`:
- Stage 1: candidate retrieval per ``retrieval_mode`` (``exact_only``, ``bm25``,
  ``dense``, ``hybrid`` RRF fusing dense vector similarity + FTS5 BM25).
- Stage 2: deterministic lexical & entity equivalence guard (<0.5 ms) on raw queries.
- Stage 3: 3-zone decision gate (fast-accept >= ``fast_accept_threshold``,
  gray-zone symmetric reranker verification >= ``rerank_threshold``, else miss).
- Write path (async, 0 ms read impact): SystemOne / heuristic volatility
  classification -> updates L1 TTL/category with ``(cache_key, created_at)`` CAS
  -> embeds & upserts pointer into the active pluggable vector store (embedded
  SQLite or external Qdrant).

Concurrency safety:
- One shared :class:`httpx.AsyncClient` is owned by :class:`SemanticCacheEngine`
  and closed once in :meth:`aclose` after :class:`CacheService` drains all flights
  and background tasks, eliminating use-after-close races on live config swaps.
- Secrets are read from immutable revision-scoped vault slots
  (``cache.<service>.r<vault_revision>``), eliminating stale cross-endpoint key
  leakage across rotations.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Final
from urllib.parse import urlparse

import httpx

from polyweb.adapters.cache_classifier import QueryClassifier, build_query_classifier
from polyweb.adapters.cache_embedding import (
    DEFAULT_FASTEMBED_MODEL,
    EmbeddingProvider,
    FastEmbedAdapter,
    build_embedding_provider,
    effective_embedding_model,
)
from polyweb.adapters.cache_reranker import RerankerProvider, build_reranker_provider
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
    compute_age_seconds,
)
from polyweb.models.contracts import SearchRequest, SearchResponse
from polyweb.persistence.cache.protocols import CacheStoreBundle, SemanticCacheStore
from polyweb.persistence.cache.qdrant_store import QdrantSemanticStore
from polyweb.services.cache_policy import (
    embedding_fingerprint,
    normalize_query,
    passes_lexical_entity_guard,
)
from polyweb.services.cache_service import SemanticEngineHook, SemanticLookupOutcome

logger = logging.getLogger(__name__)

_RRF_K: Final[float] = 60.0
_MAX_QDRANT_CLIENTS: Final[int] = 8
_MAX_SECRET_CACHE: Final[int] = 64

VAULT_SERVICES: Final[tuple[str, ...]] = ("qdrant", "embedding", "rerank", "classifier")

_TOKEN_RE = re.compile(r"[^\W_]+")
_STOPWORDS: Final[frozenset[str]] = frozenset(
    {
        "a",
        "about",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "by",
        "can",
        "did",
        "do",
        "does",
        "for",
        "from",
        "has",
        "have",
        "i",
        "in",
        "is",
        "it",
        "of",
        "on",
        "or",
        "that",
        "the",
        "their",
        "them",
        "there",
        "these",
        "they",
        "this",
        "to",
        "was",
        "we",
        "were",
        "what",
        "which",
        "will",
        "with",
        "would",
        "you",
        "your",
    }
)


def vault_slot_name(service: str, vault_revision: int) -> str:
    """Return the immutable revision-scoped vault slot name for one cache service."""

    if service not in VAULT_SERVICES:
        raise ValueError(f"unknown cache vault service: {service!r}")
    return f"cache.{service}.r{max(0, int(vault_revision))}"


def _content_tokens(text: str) -> frozenset[str]:
    """Return stopword-stripped content tokens for strict BM25-only equivalence."""

    return frozenset(tok for tok in _TOKEN_RE.findall(text.lower()) if tok not in _STOPWORDS)


@dataclass(frozen=True)
class _RankedCandidate:
    exact_key: str
    normalized_query: str
    raw_query: str
    dense_score: float | None
    bm25_score: float | None
    rrf_score: float
    from_dense: bool
    from_bm25: bool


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
                "raw_query": dm.raw_query or dm.normalized_query,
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
                "raw_query": sm.raw_query or sm.normalized_query,
                "dense_score": None,
                "bm25_score": None,
                "rrf": 0.0,
                "from_dense": False,
                "from_bm25": False,
            },
        )
        slot["bm25_score"] = sm.bm25_score
        if sm.raw_query:
            slot["raw_query"] = sm.raw_query
        slot["rrf"] += 1.0 / (_RRF_K + rank)
        slot["from_bm25"] = True

    ranked = [
        _RankedCandidate(
            exact_key=item["exact_key"],
            normalized_query=item["normalized_query"],
            raw_query=item["raw_query"],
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
        host = (urlparse(str(item.url)).hostname or "").lower().removeprefix("www.")
        if host and host not in domains:
            domains.append(host)
    return tuple(domains)


def _extract_published_dates(response: SearchResponse) -> tuple[datetime, ...]:
    return tuple(item.published_at for item in response.results if item.published_at is not None)


def effective_cache_fingerprint(policy: EffectiveCachePolicy) -> str | None:
    model_id = effective_embedding_model(policy.embedding_backend, policy.embedding_model)
    return embedding_fingerprint(model_id=model_id, dimensions=policy.embedding_dimensions)


class SemanticCacheEngine(SemanticEngineHook):
    """Dynamic semantic/BM25/hybrid lookup + async SystemOne write-path indexer."""

    def __init__(
        self,
        bundle: CacheStoreBundle,
        *,
        secret_store: AsyncSecretStore | None = None,
        policy_loader: Callable[[], Awaitable[EffectiveCachePolicy]] | None = None,
        embedding_override: EmbeddingProvider | None = None,
        reranker_override: RerankerProvider | None = None,
        classifier_override: QueryClassifier | None = None,
        vector_store_override: SemanticCacheStore | None = None,
    ) -> None:
        self._bundle = bundle
        self._secret_store = secret_store
        self._policy_loader = policy_loader
        self._embedding_override = embedding_override
        self._reranker_override = reranker_override
        self._classifier_override = classifier_override
        self._vector_store_override = vector_store_override

        # Shared client owned for the full engine lifetime (closed once in aclose).
        self._http_client = httpx.AsyncClient(
            timeout=httpx.Timeout(5.0),
            limits=httpx.Limits(max_connections=64, max_keepalive_connections=32),
        )
        self._qdrant_stores: dict[tuple[str, str, str | None], QdrantSemanticStore] = {}
        self._fastembed_cache: dict[str, FastEmbedAdapter] = {}
        # Keyed strictly by immutable revision-scoped slot names (e.g. cache.embedding.r3).
        self._secret_cache: dict[str, str | None] = {}

    async def _secret(self, service: str, policy: EffectiveCachePolicy) -> str | None:
        if self._secret_store is None:
            return None
        slot = vault_slot_name(service, policy.vault_revision)
        if slot in self._secret_cache:
            return self._secret_cache[slot]
        try:
            val = await self._secret_store.get(slot)
        except Exception:
            return None
        if len(self._secret_cache) >= _MAX_SECRET_CACHE:
            self._secret_cache.clear()
        self._secret_cache[slot] = val
        return val

    async def _get_embedder(self, policy: EffectiveCachePolicy) -> EmbeddingProvider | None:
        if self._embedding_override is not None:
            return self._embedding_override
        if policy.embedding_backend is EmbeddingBackendKind.NONE:
            return None
        if policy.embedding_backend is EmbeddingBackendKind.FASTEMBED:
            model_name = policy.embedding_model or DEFAULT_FASTEMBED_MODEL
            adapter = self._fastembed_cache.get(model_name)
            if adapter is None:
                adapter = FastEmbedAdapter(model=model_name)
                self._fastembed_cache[model_name] = adapter
            return adapter
        api_key = await self._secret("embedding", policy)
        return build_embedding_provider(
            backend=policy.embedding_backend,
            base_url=policy.embedding_base_url,
            model=policy.embedding_model,
            api_key=api_key,
            client=self._http_client,
        )

    async def _get_reranker(self, policy: EffectiveCachePolicy) -> RerankerProvider | None:
        if self._reranker_override is not None:
            return self._reranker_override
        if policy.rerank_backend is RerankBackendKind.NONE:
            return None
        api_key = await self._secret("rerank", policy)
        return build_reranker_provider(
            backend=policy.rerank_backend,
            base_url=policy.rerank_base_url,
            model=policy.rerank_model,
            api_key=api_key,
            client=self._http_client,
        )

    async def _get_classifier(self, policy: EffectiveCachePolicy) -> QueryClassifier | None:
        if self._classifier_override is not None:
            return self._classifier_override
        if policy.classifier_backend is ClassifierBackendKind.HEURISTIC:
            return None
        api_key = await self._secret("classifier", policy)
        return build_query_classifier(
            backend=policy.classifier_backend,
            base_url=policy.classifier_base_url,
            model=policy.classifier_model,
            api_key=api_key,
            client=self._http_client,
        )

    async def _get_vector_store(self, policy: EffectiveCachePolicy) -> SemanticCacheStore | None:
        if self._vector_store_override is not None:
            return self._vector_store_override
        if policy.backend is CacheBackendKind.QDRANT and policy.qdrant_url:
            api_key = await self._secret("qdrant", policy)
            key = (policy.qdrant_url.rstrip("/"), policy.qdrant_collection, api_key)
            store = self._qdrant_stores.get(key)
            if store is None:
                store = QdrantSemanticStore(
                    url=policy.qdrant_url,
                    collection=policy.qdrant_collection,
                    api_key=api_key,
                    client=self._http_client,
                )
                if len(self._qdrant_stores) >= _MAX_QDRANT_CLIENTS:
                    oldest_key = next(iter(self._qdrant_stores))
                    self._qdrant_stores.pop(oldest_key, None)
                self._qdrant_stores[key] = store
            return store
        return self._bundle.semantic

    async def _run_dense_stage1(
        self,
        *,
        norm_query: str,
        policy: EffectiveCachePolicy,
        decision: CachePolicyDecision,
        context_hash: str,
        now: datetime,
    ) -> tuple[list[SemanticMatch], float, bool]:
        embedder = await self._get_embedder(policy)
        vec_store = await self._get_vector_store(policy)
        fp = effective_cache_fingerprint(policy)
        if embedder is None or vec_store is None or fp is None:
            return [], 0.0, False
        e0 = time.perf_counter()
        vector = await embedder.embed_one(norm_query, dimensions=policy.embedding_dimensions)
        elapsed_ms = (time.perf_counter() - e0) * 1000.0
        matches = await vec_store.query_similar(
            scopes=decision.read_scopes,
            context_hash=context_hash,
            embedding_fingerprint=fp,
            dense_vector=vector,
            now_epoch=int(now.timestamp()),
            limit=5,
            min_score=policy.cache_similarity_threshold,
        )
        return matches, elapsed_ms, True

    async def _stage1_candidates(
        self,
        *,
        norm_query: str,
        policy: EffectiveCachePolicy,
        decision: CachePolicyDecision,
        context_hash: str,
        now: datetime,
    ) -> tuple[list[_RankedCandidate], float, bool]:
        mode = policy.retrieval_mode
        if mode is CacheRetrievalMode.EXACT_ONLY:
            return [], 0.0, False

        want_bm25 = mode in (CacheRetrievalMode.BM25, CacheRetrievalMode.HYBRID)
        want_dense = mode in (CacheRetrievalMode.DENSE, CacheRetrievalMode.HYBRID)

        async def _run_bm25() -> list[SparseMatch]:
            if not want_bm25:
                return []
            return await self._bundle.store.search_bm25(
                scopes=decision.read_scopes,
                context_hash=context_hash,
                query=norm_query,
                now=now,
                limit=5,
            )

        async def _run_dense() -> tuple[list[SemanticMatch], float, bool]:
            if not want_dense:
                return [], 0.0, False
            return await self._run_dense_stage1(
                norm_query=norm_query,
                policy=policy,
                decision=decision,
                context_hash=context_hash,
                now=now,
            )

        bm25_res, dense_res = await asyncio.gather(
            _run_bm25(), _run_dense(), return_exceptions=True
        )
        bm25_matches = _unwrap_stage1(bm25_res, "L2 BM25 retrieval failed; continuing", [])
        dense_matches, infer_ms, dense_ran = _unwrap_stage1(
            dense_res,
            "L2 dense retrieval failed; falling back to BM25",
            ([], 0.0, False),
        )
        return fuse_dense_and_bm25(dense_matches, bm25_matches, limit=5), infer_ms, dense_ran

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
        dense_ran: bool,
    ) -> tuple[bool, float | None, float]:
        """Apply Stage 2 lexical/entity guard + Stage 3 3-zone fast-accept/rerank gate."""

        if not passes_lexical_entity_guard(raw_query, candidate.raw_query):
            return False, None, 0.0
        dense_score = candidate.dense_score

        # Zone 1: Fast-accept when dense cosine >= fast_accept_threshold.
        if dense_score is not None and dense_score >= policy.cache_fast_accept_threshold:
            return True, dense_score, 0.0

        # Reject candidates whose dense similarity fell below threshold.
        if dense_score is not None and dense_score < policy.cache_similarity_threshold:
            return False, None, 0.0

        # Zone 2: Gray zone (dense in [sim, fast_accept) OR BM25-only match).
        if policy.cache_rerank_verify and reranker is not None:
            r0 = time.perf_counter()
            eq_score = await reranker.score_equivalence(norm_query, candidate.normalized_query)
            rerank_ms = (time.perf_counter() - r0) * 1000.0
            if eq_score >= policy.cache_rerank_threshold:
                return True, (dense_score if dense_score is not None else eq_score), rerank_ms
            return False, None, rerank_ms

        # No reranker configured: accept dense hits above similarity threshold.
        if dense_score is not None and dense_score >= policy.cache_similarity_threshold:
            return True, dense_score, 0.0

        # In HYBRID mode when dense retrieval ran and rejected this candidate,
        # never let a BM25-only match bypass dense rejection without a reranker.
        if dense_ran:
            return False, None, 0.0

        # Pure BM25 (or degraded dense fallback): require exact content-token equivalence.
        in_tokens = _content_tokens(norm_query)
        cand_tokens = _content_tokens(candidate.normalized_query)
        if in_tokens and in_tokens == cand_tokens:
            return True, 1.0, 0.0
        return False, None, 0.0

    async def lookup(
        self,
        *,
        request: SearchRequest,
        policy: EffectiveCachePolicy,
        decision: CachePolicyDecision,
        context_hash: str,
        now: datetime,
    ) -> tuple[SemanticLookupOutcome | None, float]:
        norm_query = normalize_query(request.query)
        candidates, infer_ms, dense_ran = await self._stage1_candidates(
            norm_query=norm_query,
            policy=policy,
            decision=decision,
            context_hash=context_hash,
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
                dense_ran=dense_ran,
            )
            infer_ms += r_ms
            if not accepted:
                continue
            entry = await self._bundle.store.get_exact_by_key(cache_key=cand.exact_key, now=now)
            if not _entry_valid_for_lookup(
                entry,
                request=request,
                decision=decision,
                context_hash=context_hash,
                now=now,
            ):
                continue
            assert entry is not None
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
    ) -> tuple[CacheVolatilityTier, datetime, bool]:
        classifier = await self._get_classifier(policy)
        if classifier is None:
            return entry.category, entry.expires_at, True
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
            return entry.category, entry.expires_at, True

        category = result.category
        ttl_seconds = result.recommended_ttl_seconds if result.cacheable else 0
        # Never relax a result-verified heuristic DYNAMIC entry to a longer tier.
        if entry.category is CacheVolatilityTier.DYNAMIC and category in (
            CacheVolatilityTier.SEMI_STATIC,
            CacheVolatilityTier.EVERGREEN,
        ):
            category = CacheVolatilityTier.DYNAMIC
            ttl_seconds = min(
                ttl_seconds,
                max(0, int((entry.expires_at - entry.created_at).total_seconds())),
            )

        if not result.cacheable or ttl_seconds <= 0:
            deleted = await self._bundle.store.delete_exact_if_version(
                cache_key=entry.cache_key,
                expected_created_at=entry.created_at,
            )
            return CacheVolatilityTier.REALTIME, entry.created_at, deleted

        new_expires = entry.created_at + timedelta(seconds=ttl_seconds)
        updated = await self._bundle.store.update_exact_classification(
            cache_key=entry.cache_key,
            category=category,
            sub_category=result.sub_category,
            expires_at=new_expires,
            expected_created_at=entry.created_at,
        )
        return category, new_expires, updated

    async def index_entry(
        self,
        *,
        entry: ExactCacheEntry,
        policy: EffectiveCachePolicy,
        response: SearchResponse,
    ) -> None:
        category, expires_at, still_current = await self._reclassify_async(
            entry=entry, policy=policy, response=response
        )
        if not still_current:
            return
        if category is CacheVolatilityTier.REALTIME:
            await self.delete_exact_keys([entry.cache_key], policy=policy)
            return
        if policy.retrieval_mode in (CacheRetrievalMode.EXACT_ONLY, CacheRetrievalMode.BM25):
            return
        embedder = await self._get_embedder(policy)
        vec_store = await self._get_vector_store(policy)
        fp = effective_cache_fingerprint(policy)
        if embedder is None or vec_store is None or fp is None:
            return

        created_epoch = int(entry.created_at.timestamp())
        vector = await embedder.embed_one(
            entry.normalized_query, dimensions=policy.embedding_dimensions
        )
        if not await self._bundle.store.exact_entry_matches_version(
            cache_key=entry.cache_key, created_at_epoch=created_epoch
        ):
            return
        pointer = SemanticPointer(
            entry_id=entry.cache_key,
            exact_key=entry.cache_key,
            scope=entry.scope,
            context_hash=entry.context_hash,
            embedding_fingerprint=fp,
            normalized_query=entry.normalized_query,
            raw_query=entry.raw_query,
            category=category,
            pinned=entry.pinned,
            created_at_epoch=created_epoch,
            expires_at_epoch=int(expires_at.timestamp()),
        )
        await vec_store.upsert_pointer(pointer, dense_vector=vector)
        # For external vector DBs (e.g. Qdrant), compensate if L1 was purged
        # or superseded while the network upsert was in flight.
        if vec_store.backend_kind is not CacheBackendKind.SQLITE and not (
            await self._bundle.store.exact_entry_matches_version(
                cache_key=entry.cache_key, created_at_epoch=created_epoch
            )
        ):
            await vec_store.delete_by_keys([entry.cache_key])

    async def delete_exact_keys(
        self,
        exact_keys: list[str],
        *,
        policy: EffectiveCachePolicy | None = None,
    ) -> int:
        if not exact_keys:
            return 0
        active_policy = policy
        if active_policy is None and self._policy_loader is not None:
            try:
                active_policy = await self._policy_loader()
            except Exception:
                active_policy = None

        targets: list[SemanticCacheStore] = []
        seen_ids: set[int] = set()

        def _add(store: SemanticCacheStore | None) -> None:
            if store is not None and id(store) not in seen_ids:
                seen_ids.add(id(store))
                targets.append(store)

        _add(self._vector_store_override)
        _add(self._bundle.semantic)
        if (
            active_policy is not None
            and active_policy.backend is CacheBackendKind.QDRANT
            and active_policy.qdrant_url
        ):
            _add(await self._get_vector_store(active_policy))
        for store in self._qdrant_stores.values():
            _add(store)

        removed = 0
        for store in targets:
            try:
                removed += await store.delete_by_keys(exact_keys)
            except Exception:
                logger.warning("vector store delete_by_keys failed", exc_info=True)
        return removed

    async def aclose(self) -> None:
        for adapter in self._fastembed_cache.values():
            await adapter.aclose()
        self._fastembed_cache.clear()
        self._qdrant_stores.clear()
        self._secret_cache.clear()
        await self._http_client.aclose()


def _unwrap_stage1[T](result: T | BaseException, message: str, default: T) -> T:
    if isinstance(result, asyncio.CancelledError):
        raise result
    if isinstance(result, BaseException):
        logger.warning("%s: %s", message, result)
        return default
    return result


def _entry_valid_for_lookup(
    entry: ExactCacheEntry | None,
    *,
    request: SearchRequest,
    decision: CachePolicyDecision,
    context_hash: str,
    now: datetime,
) -> bool:
    if entry is None:
        return False
    if entry.cached_limit < request.limit:
        return False
    if entry.scope not in decision.read_scopes:
        return False
    if entry.context_hash != context_hash:
        return False
    if entry.category is CacheVolatilityTier.REALTIME:
        return False
    max_age = decision.caller_max_age_seconds
    return not (max_age is not None and compute_age_seconds(entry.created_at, now) > max_age)


__all__ = [
    "VAULT_SERVICES",
    "SemanticCacheEngine",
    "effective_cache_fingerprint",
    "fuse_dense_and_bm25",
    "vault_slot_name",
]
