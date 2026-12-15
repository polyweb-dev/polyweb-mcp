"""Async L2 semantic/hybrid cache engine with safe hot-swap and TLA-06 indexing."""

from __future__ import annotations

import asyncio
import logging
import time
from collections import OrderedDict
from collections.abc import AsyncGenerator, Awaitable, Callable, Coroutine, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Final, Protocol

import httpx

from polyweb.adapters import cache_classifier as cc
from polyweb.adapters import cache_embedding as ce
from polyweb.adapters import cache_reranker as cr
from polyweb.infrastructure.secrets import AsyncSecretStore
from polyweb.models import cache as cm
from polyweb.models.contracts import SearchRequest, SearchResponse
from polyweb.persistence import cache as pc
from polyweb.services import cache_runtime as rt
from polyweb.services import cache_semantic_core as core
from polyweb.services.cache_policy import normalize_query, resolve_qdrant_collection_name

type _Pol = cm.EffectiveCachePolicy
type _Ctx = rt.CallContext
type _Ent = cm.ExactCacheEntry
type _Cand = core.HybridCandidate
type _Tasks = set[asyncio.Task[None]]

_LOGGER = logging.getLogger(__name__)
DEFAULT_MAX_BACKGROUND_TASKS: Final[int] = 64
DEFAULT_MAX_AUX_RUNTIMES: Final[int] = 64
_Mode, _Tier = cm.CacheRetrievalMode, cm.CacheVolatilityTier
_Emb, _Rerank, _Clf = cm.EmbeddingBackendKind, cm.RerankBackendKind, cm.ClassifierBackendKind


class _Closable(Protocol):
    async def aclose(self) -> None: ...


@dataclass(slots=True)
class _RuntimeBundle:
    key: str
    vector_store: pc.SemanticCacheStore | None
    embedder: ce.EmbeddingAdapter | None
    reranker: cr.RerankerAdapter | None
    classifier: cc.QueryClassifierAdapter | None
    owned: tuple[_Closable, ...]
    in_flight: int = 0
    retired: bool = False

    def retire(self) -> _RuntimeBundle | None:
        self.retired = True
        return self if self.in_flight == 0 else None

    async def close(self) -> None:
        await _RuntimeBundle.close_all(self.owned)

    @staticmethod
    async def close_all(resources: Sequence[_Closable]) -> None:
        await asyncio.gather(*(_safe_call("close", res.aclose(), None) for res in resources))

    async def release(self) -> None:
        self.in_flight -= 1
        if self.retired and self.in_flight == 0:
            await self.close()


class _LeasedRuntime:
    __slots__ = ("aux", "classifier", "core", "embedder", "reranker", "vector_store")

    def __init__(self, core: _RuntimeBundle, aux: _RuntimeBundle | None = None) -> None:
        self.core, self.aux = core, aux
        self.vector_store, self.embedder = core.vector_store, core.embedder
        self.reranker = aux.reranker if aux else None
        self.classifier = aux.classifier if aux else None

    async def release(self) -> None:
        try:
            await self.core.release()
        finally:
            if self.aux is not None:
                await self.aux.release()


def _utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _safe_build[T, **P](name: str, fn: Callable[P, T], *a: P.args, **kw: P.kwargs) -> T | None:
    try:
        return fn(*a, **kw)
    except Exception as exc:
        _LOGGER.warning("cache.semantic_%s_init_failed err=%s", name, type(exc).__name__)
        return None


async def _safe_call[T](label: str, coro: Awaitable[T], default: T) -> T:
    try:
        return await coro
    except Exception as exc:
        _LOGGER.warning("cache.semantic_%s_failed err=%s", label, type(exc).__name__)
        return default


async def _decide(
    zone: core.ZoneDecision, cand: _Cand, norm_q: str, pol: _Pol, rr: cr.RerankerAdapter | None
) -> tuple[bool, float, float, bool]:
    if zone.accepted:
        return True, zone.similarity or 0.0, 0.0, False
    assert rr is not None
    t0 = time.perf_counter()
    target = cand.normalized_query.strip() or cand.raw_query
    eq = await _safe_call("rerank", rr.score_equivalence(norm_q, target), None)
    r_ms = (time.perf_counter() - t0) * 1000.0
    fn = core.evaluate_rerank_candidate
    v = None if eq is None else _safe_build("rerank", fn, cand, rerank_score=eq, policy=pol)
    return (v.accepted, v.similarity or 0.0, r_ms, v.accepted) if v else (False, 0.0, r_ms, False)


def _entry_ok(e: _Ent, ctx: _Ctx, req: SearchRequest, ch: str, scope: str) -> bool:
    d = ctx.decision
    if e.scope != scope or e.scope not in d.read_scopes:
        return False
    if e.scope.startswith("project:") and e.project_id != ctx.project_id:
        return False
    if (e.operation, e.account_id, e.context_hash) != ("search", ctx.account_id, ch):
        return False
    if e.category is _Tier.REALTIME or e.entry_version < 1:
        return False
    return rt.exact_entry_satisfies(e, req, max_age_seconds=d.caller_max_age_seconds, now=ctx.now)


class SemanticCacheEngine:
    """Async L2 semantic/BM25/hybrid engine implementing :class:`SemanticEngineHook`."""

    def __init__(
        self,
        store: pc.ExactDocumentCacheStore,
        *,
        secret_store: AsyncSecretStore | None = None,
        policy_loader: Callable[[], Awaitable[_Pol]] | None = None,
        allow_private_endpoints: bool = True,
        max_background_tasks: int = DEFAULT_MAX_BACKGROUND_TASKS,
        clock: Callable[[], datetime] | None = None,
        http_client: httpx.AsyncClient | None = None,
        embedding_override: ce.EmbeddingAdapter | None = None,
        reranker_override: cr.RerankerAdapter | None = None,
        classifier_override: cc.QueryClassifierAdapter | None = None,
        vector_store_override: pc.SemanticCacheStore | None = None,
    ) -> None:
        if not isinstance(allow_private_endpoints, bool):
            raise TypeError("allow_private_endpoints must be a bool")
        if isinstance(max_background_tasks, bool) or not isinstance(max_background_tasks, int):
            raise TypeError("max_background_tasks must be an integer")
        if max_background_tasks < 1:
            raise ValueError("max_background_tasks must be >= 1")
        self._store, self._secret_store, self._policy_loader = store, secret_store, policy_loader
        self._allow_private, self._max_tasks = allow_private_endpoints, max_background_tasks
        self._clock, self._http = clock or (lambda: datetime.now(UTC)), http_client
        self._vec_ov, self._emb_ov = vector_store_override, embedding_override
        self._rr_ov, self._clf_ov = reranker_override, classifier_override
        self._core_runtime: _RuntimeBundle | None = None
        self._aux_runtimes: OrderedDict[str, _RuntimeBundle] = OrderedDict()
        self._runtime_lock, self._closed = asyncio.Lock(), False
        self._tasks: _Tasks = set()
        self._inv_tasks: _Tasks = set()
        self._key_locks: dict[str, tuple[asyncio.Lock, int]] = {}

    async def _secret_slot(self, slot_name: str) -> str | None:
        if not slot_name or (store := self._secret_store) is None:
            return None
        return await _safe_call("secret", store.get(slot_name), None)

    async def _secret(self, slot: str, rev: int) -> str | None:
        return await self._secret_slot(core.vault_slot_name(slot, rev))

    async def _build_vec(self, pol: _Pol) -> pc.SemanticCacheStore | None:
        if self._vec_ov is not None:
            return self._vec_ov
        if pol.backend is cm.CacheBackendKind.QDRANT:
            if not (url := pol.qdrant_url):
                return None
            fp = core.effective_cache_fingerprint(pol)
            return _safe_build(
                "qdrant",
                pc.QdrantVectorCacheStore,
                url,
                collection=resolve_qdrant_collection_name(pol.qdrant_collection, fp),
                api_key=await self._secret("qdrant", pol.vault_revision),
                allow_private=self._allow_private,
                client=self._http,
            )
        if isinstance(self._store, pc.SQLiteCacheStore):
            return pc.SQLiteVectorCacheStore(executor=self._store.executor)
        return None

    async def _build_emb(self, pol: _Pol) -> ce.EmbeddingAdapter | None:
        if self._emb_ov is not None or pol.embedding_backend is _Emb.NONE:
            return self._emb_ov
        dims = pol.embedding_dimensions
        if pol.embedding_backend is _Emb.FASTEMBED:
            model = pol.embedding_model or ce.DEFAULT_FASTEMBED_MODEL
            return _safe_build("embedding", ce.FastEmbedAdapter, model=model, dimensions=dims)
        if not (url := pol.embedding_base_url) or core.effective_cache_fingerprint(pol) is None:
            return None
        return _safe_build(
            "embedding",
            ce.OpenAICompatibleEmbeddingAdapter,
            url,
            model=pol.embedding_model,
            api_key=await self._secret("embedding", pol.vault_revision),
            dimensions=dims,
            backend=pol.embedding_backend,
            allow_private=self._allow_private,
            client=self._http,
        )

    async def _build_aux(
        self, pol: _Pol, owned: list[_Closable]
    ) -> tuple[cr.RerankerAdapter | None, cc.QueryClassifierAdapter | None]:
        rr, clf = self._rr_ov, self._clf_ov
        if rr is None and pol.rerank_backend is not _Rerank.NONE and pol.rerank_base_url:
            rs = pol.rerank_vault_slot
            r_k = await self._secret_slot(
                rs if rs is not None else core.vault_slot_name("rerank", pol.vault_revision)
            )
            rr = _safe_build(
                "rerank",
                cr.build_reranker_adapter,
                backend=pol.rerank_backend,
                base_url=pol.rerank_base_url,
                model=pol.rerank_model,
                api_key=r_k,
                allow_private_endpoints=self._allow_private,
                client=self._http,
            )
            if rr is not None:
                owned.append(rr)
        if clf is None and pol.classifier_backend is _Clf.SYSTEMONE_HTTP:
            cs = pol.classifier_vault_slot
            c_k = await self._secret_slot(
                cs if cs is not None else core.vault_slot_name("classifier", pol.vault_revision)
            )
            clf = _safe_build(
                "classifier",
                cc.build_query_classifier,
                backend=pol.classifier_backend,
                base_url=pol.classifier_base_url,
                model=pol.classifier_model,
                api_key=c_k,
                allow_private_endpoints=self._allow_private,
                client=self._http,
            )
            if clf is not None:
                owned.append(clf)
        return rr, clf

    async def _build_part(self, key: str, pol: _Pol, *, is_aux: bool) -> _RuntimeBundle:
        owned: list[_Closable] = []
        try:
            if is_aux:
                rr, clf = await self._build_aux(pol, owned)
                return _RuntimeBundle(key, None, None, rr, clf, tuple(owned))
            if (vec := await self._build_vec(pol)) is not None and self._vec_ov is None:
                owned.append(vec)
            if (emb := await self._build_emb(pol)) is not None and self._emb_ov is None:
                owned.append(emb)
            return _RuntimeBundle(key, vec, emb, None, None, tuple(owned))
        except BaseException:
            await _RuntimeBundle.close_all(owned)
            raise

    def _try_lease(self, key: str | None = None, *, is_aux: bool = False) -> _RuntimeBundle | None:
        if self._closed:
            return None
        if is_aux:
            if key is None or (cur := self._aux_runtimes.get(key)) is None:
                return None
            self._aux_runtimes.move_to_end(key)
        elif (cur := self._core_runtime) is None or (key is not None and cur.key != key):
            return None
        cur.in_flight += 1
        return cur

    def _swap_part(self, key: str, new_b: _RuntimeBundle, *, is_aux: bool) -> list[_RuntimeBundle]:
        if not is_aux:
            old, self._core_runtime = self._core_runtime, new_b
            return [r] if old is not None and (r := old.retire()) is not None else []
        self._aux_runtimes[key] = new_b
        ev: list[_RuntimeBundle] = []
        while len(self._aux_runtimes) > DEFAULT_MAX_AUX_RUNTIMES:
            if (r := self._aux_runtimes.popitem(last=False)[1].retire()) is not None:
                ev.append(r)
        return ev

    async def _ensure_part(self, key: str, pol: _Pol, *, is_aux: bool) -> _RuntimeBundle | None:
        if (cur := self._try_lease(key, is_aux=is_aux)) is not None:
            return cur
        async with self._runtime_lock:
            if self._closed or (cur := self._try_lease(key, is_aux=is_aux)) is not None:
                return None if self._closed else cur
            new_b = await self._build_part(key, pol, is_aux=is_aux)
            if self._closed:
                await new_b.close()
                return None
            new_b.in_flight = 1
            to_close = self._swap_part(key, new_b, is_aux=is_aux)
        if to_close:
            try:
                await asyncio.gather(*(b.close() for b in to_close))
            except BaseException:
                await new_b.release()
                raise
        return new_b

    async def _ensure_runtime(self, policy: _Pol) -> _LeasedRuntime | None:
        ck = core.compute_core_runtime_key(policy, allow_private_endpoints=self._allow_private)
        if (core_b := await self._ensure_part(ck, policy, is_aux=False)) is None:
            return None
        ak = core.compute_aux_runtime_key(policy, allow_private_endpoints=self._allow_private)
        try:
            aux_b = await self._ensure_part(ak, policy, is_aux=True)
        except BaseException:
            await core_b.release()
            raise
        if aux_b is None:
            await core_b.release()
            return None
        return _LeasedRuntime(core_b, aux_b)

    @asynccontextmanager
    async def _runtime_lease(self, policy: _Pol | None) -> AsyncGenerator[_LeasedRuntime | None]:
        if policy is not None:
            bundle = await self._ensure_runtime(policy)
        else:
            bundle = None if (c := self._try_lease()) is None else _LeasedRuntime(c)
        try:
            yield bundle
        finally:
            if bundle is not None:
                await bundle.release()

    async def invalidate_aux_runtimes(self) -> None:
        """Retire cached aux bundles (reranker/classifier) while keeping core intact."""
        async with self._runtime_lock:
            aux = list(self._aux_runtimes.values())
            self._aux_runtimes.clear()
            to_close = [b for b in aux if b.retire() is not None]
        if to_close:
            await asyncio.gather(*(b.close() for b in to_close))

    async def invalidate_runtime(self) -> None:
        """Retire cached core and aux runtime bundles so the next call rebuilds adapters/secrets."""
        async with self._runtime_lock:
            cur, self._core_runtime = self._core_runtime, None
            aux = list(self._aux_runtimes.values())
            self._aux_runtimes.clear()
            to_close = [b for b in (cur, *aux) if b is not None and b.retire() is not None]
        if to_close:
            await asyncio.gather(*(b.close() for b in to_close))

    async def drain(self) -> None:
        """Await completion of all currently scheduled background tasks."""
        while pending := (*self._tasks, *self._inv_tasks):
            await asyncio.gather(*pending, return_exceptions=True)

    async def aclose(self) -> None:
        """Stop accepting work, cancel background tasks, and close owned runtimes."""
        self._closed = True
        if tasks := [*self._tasks, *self._inv_tasks]:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        await self.invalidate_runtime()

    @asynccontextmanager
    async def _key_guard(self, key: str) -> AsyncGenerator[None]:
        lock, refs = self._key_locks.get(key) or (asyncio.Lock(), 0)
        self._key_locks[key] = (lock, refs + 1)
        try:
            async with lock:
                yield
        finally:
            if (rem := self._key_locks[key][1] - 1) <= 0:
                del self._key_locks[key]
            else:
                self._key_locks[key] = (lock, rem)

    def _spawn(self, coro: Coroutine[object, object, None], label: str, bucket: _Tasks) -> None:
        if len(bucket) >= self._max_tasks:
            coro.close()
            _LOGGER.warning("cache.semantic_queue_full; dropping %s", label)
            return
        task = asyncio.create_task(_safe_call(label, coro, None), name=f"polyweb-cache-{label}")
        bucket.add(task)
        task.add_done_callback(bucket.discard)

    async def _search_dense(
        self, bundle: _LeasedRuntime, norm_q: str, ctx: _Ctx, ch: str
    ) -> tuple[list[cm.SemanticMatch], float]:
        pol, fp = ctx.policy, core.effective_cache_fingerprint(ctx.policy)
        emb, vs = bundle.embedder, bundle.vector_store
        if pol.retrieval_mode is _Mode.BM25 or emb is None or vs is None or fp is None:
            return [], 0.0
        t0 = time.perf_counter()
        if (vec := await _safe_call("embed", emb.embed_one(norm_q), None)) is None:
            return [], 0.0
        ms = (time.perf_counter() - t0) * 1000.0
        coro = vs.query_similar(
            scopes=ctx.decision.read_scopes,
            context_hash=ch,
            embedding_fingerprint=fp,
            dense_vector=vec,
            now_epoch=int(ctx.now.timestamp()),
            limit=core.DEFAULT_MAX_CANDIDATES,
            min_score=pol.cache_similarity_threshold,
        )
        return await _safe_call("dense", coro, []), ms

    async def _search_sparse(self, norm_q: str, ctx: _Ctx, ch: str) -> list[cm.SparseMatch]:
        if ctx.policy.retrieval_mode is _Mode.DENSE:
            return []
        st, scopes, lim = self._store, ctx.decision.read_scopes, core.DEFAULT_MAX_CANDIDATES
        coro = st.search_fts(scopes=scopes, context_hash=ch, query=norm_q, now=ctx.now, limit=lim)
        return await _safe_call("sparse", coro, [])

    async def _resolve_candidate(
        self, cand: _Cand, ctx: _Ctx, req: SearchRequest, ch: str, rr: cr.RerankerAdapter | None
    ) -> tuple[core.ZoneDecision, _Ent, SearchResponse] | None:
        d_s, sp, cat = cand.dense_score, cand.from_sparse, cand.category
        zone = core.classify_candidate_band(
            d_s, ctx.policy, reranker_available=rr is not None, from_sparse=sp, category=cat
        )
        if zone.band is core.CandidateDecisionBand.REJECT:
            return None
        coro = self._store.get_exact_by_key(cache_key=cand.exact_key, now=ctx.now)
        entry = await _safe_call("l1_read", coro, None)
        if entry is None or not _entry_ok(entry, ctx, req, ch, cand.scope):
            return None
        resp = _safe_build("decode", SearchResponse.model_validate_json, entry.payload_json)
        return None if resp is None else (zone, entry, resp)

    def _can_lookup(self, ctx: _Ctx) -> bool:
        p, d = ctx.policy, ctx.decision
        ok = not self._closed and p.cache_semantic_enabled and d.allow_semantic
        return ok and bool(d.read_scopes) and p.retrieval_mode is not _Mode.EXACT_ONLY

    async def lookup_semantic(
        self, ctx: _Ctx, request: SearchRequest, context_hash: str
    ) -> rt.SemanticLookupHit | None:
        """Run 4-stage 3-zone hybrid L2 search lookup; fail open on transient errors."""
        if not self._can_lookup(ctx) or not (norm_q := normalize_query(request.query)):
            return None
        ctx = replace(ctx, now=_utc(ctx.now))
        pol, mode, raw_q = ctx.policy, ctx.policy.retrieval_mode, request.query
        async with self._runtime_lease(pol) as bundle:
            if bundle is None:
                return None
            (dense, infer_ms), sparse = await asyncio.gather(
                self._search_dense(bundle, norm_q, ctx, context_hash),
                self._search_sparse(norm_q, ctx, context_hash),
            )
            fused = _safe_build("fuse", core.fuse_hybrid_candidates, dense, sparse) or []
            cands = core.filter_lexical_candidates(fused, raw_query=raw_q, normalized_query=norm_q)
            rr = bundle.reranker if pol.cache_rerank_verify else None
            for cand in cands:
                if not (res := await self._resolve_candidate(cand, ctx, request, context_hash, rr)):
                    continue
                ok, sim, r_ms, verified = await _decide(res[0], cand, norm_q, pol, rr)
                infer_ms += r_ms
                if ok:
                    t = core.resolve_hit_tier(cand, retrieval_mode=mode, rerank_verified=verified)
                    ms = round(max(0.0, infer_ms), 3)
                    return rt.SemanticLookupHit(res[1], res[2], sim, ms, t)
            return None

    async def _live_entry(self, key: str, ver: int) -> _Ent | None:
        e = await self._store.get_exact_by_key(cache_key=key, now=_utc(self._clock()))
        return e if e and e.entry_version == ver and e.category is not _Tier.REALTIME else None

    async def _reclassify_entry(
        self, bundle: _LeasedRuntime, entry: _Ent, pol: _Pol
    ) -> tuple[cm.CacheVolatilityTier, datetime, bool]:
        if (clf := bundle.classifier) is None:
            return entry.category, entry.expires_at, True
        coro = clf.classify(entry.raw_query, policy=pol, operation="search")
        if (cls := await _safe_call("classify", coro, None)) is None:
            return entry.category, entry.expires_at, True
        p = core.plan_reclassification_update(
            current_category=entry.category,
            new_category=cls.category,
            new_sub_category=cls.sub_category,
            cacheable=cls.cacheable,
            recommended_ttl_seconds=cls.recommended_ttl_seconds,
            created_at=entry.created_at,
            policy=pol,
            now=_utc(self._clock()),
            current_expires_at=entry.expires_at,
        )
        st, key, ver = self._store, entry.cache_key, entry.entry_version
        if p.action == "delete":
            ok = await st.delete_exact_by_key(key, expected_entry_version=ver, include_pinned=False)
            if not ok and (live := await self._live_entry(key, ver)) is not None:
                return live.category, live.expires_at, live.pinned
            if (vs := bundle.vector_store) is not None:
                coro_del = vs.delete_if_version(entry_id=key, expected_entry_version=ver)
                await _safe_call("delete_ver", coro_del, False)
            return _Tier.REALTIME, entry.expires_at, False
        assert p.expires_at is not None
        ok = await st.update_exact_classification(
            cache_key=key,
            category=p.category,
            sub_category=p.sub_category,
            expires_at=p.expires_at,
            expected_entry_version=ver,
        )
        if not ok and (live := await self._live_entry(key, ver)) is not None:
            return live.category, live.expires_at, live.pinned
        return p.category, p.expires_at, ok

    async def _upsert_guarded(
        self, store: pc.SemanticCacheStore, ptr: cm.SemanticPointer, vec: Sequence[float]
    ) -> None:
        p, k, v = ptr, ptr.exact_key, ptr.entry_version
        async with self._key_guard(k):
            if (live := await self._live_entry(k, v)) is None:
                return
            eff = p if live.pinned == p.pinned else p.model_copy(update={"pinned": live.pinned})
            await store.ensure_ready(dimensions=len(vec))
            await store.upsert_pointer(eff, dense_vector=vec)
            if await self._live_entry(k, v) is None:
                await store.delete_if_version(entry_id=p.entry_id, expected_entry_version=v)

    async def _index_entry(self, entry: _Ent, pol: _Pol) -> None:
        async with self._runtime_lease(pol) as bundle:
            if bundle is None:
                return
            cat, exp, keep = await self._reclassify_entry(bundle, entry, pol)
            if not keep or pol.retrieval_mode in (_Mode.EXACT_ONLY, _Mode.BM25):
                return
            fp, k, v = core.effective_cache_fingerprint(pol), entry.cache_key, entry.entry_version
            emb, vs = bundle.embedder, bundle.vector_store
            if emb is None or vs is None or fp is None or await self._live_entry(k, v) is None:
                return
            vec = await emb.embed_one(entry.normalized_query)
            ptr = core.build_semantic_pointer(
                entry, entry_version=v, embedding_fingerprint=fp, category=cat, expires_at=exp
            )
            await self._upsert_guarded(vs, ptr, vec)

    def schedule_index(self, entry: _Ent, resp: SearchResponse, policy: _Pol) -> None:
        """Schedule bounded background reclassification + L2 vector indexing (TLA-06)."""
        if self._closed or not policy.cache_semantic_enabled or entry.category is _Tier.REALTIME:
            return
        self._spawn(self._index_entry(entry, policy), "index", self._tasks)

    async def _invalidate_keys(self, keys: list[str], policy: _Pol | None) -> None:
        if policy is None and self._policy_loader is not None:
            policy = await _safe_call("policy_load", self._policy_loader(), None)
        async with self._runtime_lease(policy) as leased:
            if (store := leased.vector_store if leased else self._vec_ov) is not None:
                await _safe_call("invalidate", store.delete_by_keys(keys), 0)

    def schedule_invalidate(self, keys: Sequence[str], policy: _Pol | None = None) -> None:
        """Schedule bounded background L2 vector deletion for invalidated L1 keys."""
        if self._closed or not (cleaned := list(dict.fromkeys(k for k in keys if k))):
            return
        self._spawn(self._invalidate_keys(cleaned, policy), "invalidate", self._inv_tasks)


__all__ = ["DEFAULT_MAX_BACKGROUND_TASKS", "SemanticCacheEngine"]
