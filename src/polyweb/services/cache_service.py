"""Tiered L1 exact search, L2 semantic hook, and L3 canonical URL fetch cache service."""

from __future__ import annotations

import asyncio
import logging
import math
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Final, Literal, Protocol
from uuid import UUID

from polyweb.infrastructure import observability as oi
from polyweb.infrastructure.singleflight import SingleFlightCoalescer
from polyweb.infrastructure.trace_payloads import _annotate_root
from polyweb.models import cache as cm
from polyweb.models import contracts as ct
from polyweb.models import observability as om
from polyweb.persistence.cache import protocols as pr
from polyweb.services import cache_policy as cp
from polyweb.services import cache_provenance as prov
from polyweb.services import cache_runtime as rt
from polyweb.services import cache_volatility as vol
from polyweb.services.cache_telemetry import CacheTelemetryBatcher

type _Pol = cm.EffectiveCachePolicy
type _Cls = cm.ClassificationResult
type _Obs = oi.ObservabilityRuntime
type _Ctx = rt.CallContext
type _Attr = om.ExecutionAttribution
type _Ent = cm.ExactCacheEntry | cm.DocumentCacheEntry
type _SReq = ct.SearchRequest
type _SResp = ct.SearchResponse
type _FReq = ct.FetchRequest
type _FResp = ct.FetchResponse
type _Miss = tuple[cm.CacheVolatilityTier, int | None, cm.CacheHitTier, str | None]
type _Item[R] = tuple[R, rt.HitMeta] | rt.FlightOutcome[R]

_LOGGER = logging.getLogger(__name__)
_PREVIEW_MAX: Final = 160


class _Closable(Protocol):
    async def aclose(self) -> None: ...


@dataclass(slots=True)
class _Call[ReqT]:
    ctx: rt.CallContext
    req: ReqT
    obs: _Obs
    k1: str
    k2: str
    wkey: str
    extra: str | None = None


def _utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


async def _close_one(name: str, obj: _Closable | None) -> None:
    if obj is not None:
        try:
            await obj.aclose()
        except Exception:
            _LOGGER.warning("cache.close_%s_failed; continuing", name, exc_info=True)


def _non_hit(dec: cm.CachePolicyDecision, cat: cm.CacheVolatilityTier, ttl: int) -> _Miss:
    ttl_out = ttl if (dec.allow_read or dec.allow_write) else None
    if dec.allow_read:
        return cat, ttl_out, cm.CacheHitTier.MISS, None
    reason = (dec.bypass_reason or "").strip() or "cache_mode_live"
    return cat, ttl_out, cm.CacheHitTier.BYPASS, reason


def _resolve[R: (ct.SearchResponse, ct.FetchResponse)](
    ctx: _Ctx, item: _Item[R], hit_tier: cm.CacheHitTier, is_f: bool
) -> tuple[R, rt.HitMeta | _Miss]:
    if isinstance(item, tuple):
        return item
    dec, cls = ctx.decision, item.classification
    cat = cls.category if cls is not None else dec.category
    ttl = cls.recommended_ttl_seconds if cls is not None else dec.effective_ttl_seconds
    if is_f and item.cached_at_store:
        p, cost = item.response.provider, item.cost_usd
        return item.response, rt.HitMeta("", hit_tier, cat, ctx.now, ttl, p, savings_usd=cost)
    return item.response, _non_hit(dec, cat, ttl)


def _hit_usage(ctx: _Ctx, m: rt.HitMeta, fb: str, obs: _Obs, coal: bool) -> ct.UsageEvent:
    name = m.original_provider.strip() or fb.strip() or "cache"
    res = m if m.original_provider.strip() else replace(m, original_provider=name)
    return rt.build_hit_usage(ctx, res, trace_id=obs.current_trace_id(), coalesced=coal).event


def _entry_meta(
    e: _Ent, tier: cm.CacheHitTier, kind: Literal["exact", "document"], fb: str
) -> rt.HitMeta:
    ttl = max(0, int((_utc(e.expires_at) - _utc(e.created_at)).total_seconds()))
    k, p, c = e.cache_key, e.provider or fb, e.estimated_unit_cost_usd
    return rt.HitMeta(k, tier, e.category, e.created_at, ttl, p, None, None, 0.0, c, kind)


def _decode[R: (ct.SearchResponse, ct.FetchResponse)](cls: type[R], raw: str, key: str) -> R | None:
    try:
        return cls.model_validate_json(raw)
    except ValueError:
        _LOGGER.warning("cache.decode_payload_failed key=%r; failing open", key)
        return None


def _entry_base(ctx: _Ctx, p: str, body: str, cls: _Cls, cost: Decimal) -> dict[str, object]:
    now, sub, ws = ctx.now, cls.sub_category, ctx.decision.write_scope
    exp = now + timedelta(seconds=cls.recommended_ttl_seconds)
    a = {"scope": ws, "project_id": ctx.project_id, "account_id": ctx.account_id, "provider": p}
    b = {"payload_json": body, "payload_bytes": len(body.encode()), "category": cls.category}
    c = {"sub_category": sub, "estimated_unit_cost_usd": cost, "created_at": now, "expires_at": exp}
    return a | b | c | {"last_accessed_at": now}


def _search_plan(
    req: _SReq, pol: _Pol, acc: UUID, at: _Attr, pkey: str, now: datetime, obs: _Obs
) -> tuple[_Call[_SReq], _Cls | None]:
    tight, ev = vol.has_tight_recency_filter(req), cp.evaluate_search_policy
    raw = vol.classify_query_heuristic(req.query, policy=pol, tight_recency=tight, now=now)
    ttl = vol.resolve_search_ttl(raw.category, policy=pol, request=req)
    icls = raw.model_copy(update={"recommended_ttl_seconds": ttl, "cacheable": ttl > 0})
    dec = ev(req, policy=pol, account_id=acc, project_id=at.project_id, classification=icls)
    prev = req.query[:_PREVIEW_MAX] if dec.allow_read and not dec.bypass_reason else None
    ctx = rt.CallContext("search", pol, dec, acc, at, time.perf_counter(), now, prev)
    if not (dec.allow_read or dec.allow_write):
        return _Call(ctx, req, obs, "", "", ""), None
    nq, ch = cp.normalize_query(req.query), cp.search_context_hash(req, provider_key=pkey)
    ek, ws = cp.exact_search_key, dec.write_scope
    wk = ek(scope=ws, normalized_query=nq, context_hash=ch) if dec.allow_write else ""
    return _Call(ctx, req, obs, nq, ch, wk), icls


def _fetch_plan(
    req: _FReq, pol: _Pol, acc: UUID, at: _Attr, pkey: str, now: datetime, obs: _Obs
) -> tuple[_Call[_FReq], _Cls | None]:
    raw = cp.evaluate_fetch_policy(req, policy=pol, account_id=acc, project_id=at.project_id)
    if not (raw.allow_read or raw.allow_write):
        ctx = rt.CallContext("fetch", pol, raw, acc, at, time.perf_counter(), now)
        return _Call(ctx, req, obs, "", "", ""), None
    url = cp.canonical_fetch_url(req)
    ucls = vol.classify_fetch_url_volatility(url, policy=pol)
    ttl = vol.resolve_fetch_ttl(ucls.category, policy=pol)
    icls = ucls.model_copy(update={"recommended_ttl_seconds": ttl, "cacheable": ttl > 0})
    can_w = raw.allow_write and icls.cacheable
    ws = raw.write_scope if can_w else ""
    upd = {"category": icls.category, "effective_ttl_seconds": ttl, "allow_write": can_w}
    dec = raw.model_copy(update=upd | {"write_scope": ws})
    prev = url[:_PREVIEW_MAX] if dec.allow_read and not dec.bypass_reason else None
    ctx = rt.CallContext("fetch", pol, dec, acc, at, time.perf_counter(), now, prev)
    ph, dk = cp.fetch_extraction_profile_hash(req, provider_key=pkey), cp.document_fetch_key
    wk = dk(scope=ws, canonical_url=url, extraction_profile_hash=ph) if can_w else ""
    return _Call(ctx, req, obs, url, ph, wk), icls


def _refine_search(
    init: _Cls | None, req: _SReq, resp: _SResp, pol: _Pol, now: datetime
) -> _Cls | None:
    if init is None:
        return None
    ref = vol.refine_volatility_from_results(init, resp, policy=pol, now=now)
    res = vol.resolve_search_ttl(ref.category, policy=pol, request=req)
    ttl = min(ref.recommended_ttl_seconds, res) if ref.cacheable else 0
    return ref.model_copy(update={"recommended_ttl_seconds": ttl, "cacheable": ttl > 0})


def _semantic_ok(c: _Call[_SReq], e: cm.ExactCacheEntry) -> bool:
    dec, ma = c.ctx.decision, c.ctx.decision.caller_max_age_seconds
    if e.scope not in dec.read_scopes or e.context_hash != c.k2:
        return False
    if e.category is cm.CacheVolatilityTier.REALTIME:
        return False
    return rt.exact_entry_satisfies(e, c.req, max_age_seconds=ma, now=c.ctx.now)


async def _timed_up[R: (ct.SearchResponse, ct.FetchResponse)](
    up: Callable[[], Awaitable[R]],
    ref: Callable[[R], _Cls | None],
    wr: Callable[[R, _Cls | None, Decimal], Awaitable[bool]],
) -> rt.FlightOutcome[R]:
    t0 = time.perf_counter()
    raw = await up()
    elapsed = (time.perf_counter() - t0) * 1000.0
    fcls, cost = ref(raw), rt.estimate_response_cost_usd(raw)
    return rt.FlightOutcome(raw, fcls, await wr(raw, fcls, cost), elapsed, cost)


def _finish_search(c: _Call[_SReq], item: _Item[_SResp], is_f: bool = False) -> _SResp:
    resp, info = _resolve(c.ctx, item, cm.CacheHitTier.EXACT, is_f)
    if isinstance(info, rt.HitMeta):
        sl = prov.slice_search_response(resp, limit=c.req.limit)
        usage = _hit_usage(c.ctx, info, sl.provider, c.obs, is_f)
        base = sl.model_copy(update={"query": c.req.query, "usage": usage, "waterfall": []})
        tier, cat, ttl, ts = info.tier, info.category, info.ttl_seconds, info.stored_at
        sim, sav, ims = info.similarity, info.savings_usd, info.model_inference_ms
        mq, reason, mode = (None if is_f else c.extra), None, None
    else:
        sl = prov.slice_search_response(resp, limit=c.req.limit) if is_f else None
        base = sl.model_copy(update={"query": c.req.query}) if sl is not None else resp
        (cat, ttl, tier, reason), mode, ts = info, c.ctx.decision.cache_mode, None
        sim = mq = sav = ims = None
    stamped = prov.stamp_search_cache_info(
        base,
        cached=isinstance(info, rt.HitMeta),
        tier=tier,
        now=c.ctx.now,
        cached_at=ts,
        ttl_seconds=ttl,
        category=cat,
        similarity=sim,
        matched_query=mq,
        estimated_savings_usd=sav,
        bypass_reason=reason,
        model_inference_ms=ims,
        cache_mode=mode,
    )
    _annotate_root(c.obs, c.req, stamped)
    return stamped


def _finish_fetch(c: _Call[_FReq], item: _Item[_FResp], is_f: bool = False) -> _FResp:
    resp, info = _resolve(c.ctx, item, cm.CacheHitTier.URL, is_f)
    etag = None if isinstance(item, tuple) else rt.extract_fetch_etag(resp)
    if isinstance(info, rt.HitMeta):
        sl = prov.slice_fetch_response(resp, max_chars=c.req.max_chars)
        usage = _hit_usage(c.ctx, info, sl.provider, c.obs, is_f)
        base = sl.model_copy(update={"usage": usage})
        tier, cat, ttl = cm.CacheHitTier.URL, info.category, info.ttl_seconds
        ts, sav, reason, mode = info.stored_at, info.savings_usd, None, None
        tag = etag if is_f else c.extra
    else:
        base = prov.slice_fetch_response(resp, max_chars=c.req.max_chars) if is_f else resp
        (cat, ttl, tier, reason), mode, tag = info, c.ctx.decision.cache_mode, etag
        ts = sav = None
    stamped = prov.stamp_fetch_cache_info(
        base,
        cached=isinstance(info, rt.HitMeta),
        tier=tier,
        now=c.ctx.now,
        cached_at=ts,
        ttl_seconds=ttl,
        category=cat,
        estimated_savings_usd=sav,
        bypass_reason=reason,
        etag=tag,
        cache_mode=mode,
    )
    _annotate_root(c.obs, c.req, stamped)
    return stamped


class CacheService:
    """Orchestrates L1 exact search, optional L2 semantic hook, and L3 URL fetch caching."""

    def __init__(
        self,
        store: pr.ExactDocumentCacheStore,
        *,
        telemetry: CacheTelemetryBatcher | None = None,
        maintenance: pr.CacheMaintenanceStore | None = None,
        semantic: rt.SemanticEngineHook | None = None,
        observability: _Obs | None = None,
        clock: Callable[[], datetime] | None = None,
        sweep_interval_seconds: float = 0.0,
        sweep_policy: Callable[[], _Pol] | None = None,
    ) -> None:
        iv = sweep_interval_seconds
        if isinstance(iv, bool) or not isinstance(iv, (int, float)):
            raise TypeError("sweep_interval_seconds must be a non-negative finite number")
        if not math.isfinite(interval := float(iv)) or interval < 0.0:
            raise ValueError("sweep_interval_seconds must be a non-negative finite number")
        self._store, self._telemetry, self._maintenance = store, telemetry, maintenance
        self._semantic: rt.SemanticEngineHook | None = None
        self.set_semantic_engine(semantic)
        self._observability, self._clock = observability, clock or (lambda: datetime.now(UTC))
        self._sweep_iv, self._sweep_policy = interval, sweep_policy or cm.EffectiveCachePolicy
        self._search_sf, self._fetch_sf = SingleFlightCoalescer(), SingleFlightCoalescer()
        self._sweep_task: asyncio.Task[None] | None = None
        self._closed = False

    @property
    def semantic_engine(self) -> rt.SemanticEngineHook | None:
        return self._semantic

    def set_semantic_engine(self, engine: rt.SemanticEngineHook | None) -> None:
        if engine is not None and not isinstance(engine, rt.SemanticEngineHook):
            raise TypeError("semantic engine must implement SemanticEngineHook")
        self._semantic = engine

    def start(self) -> None:
        if self._closed or self._maintenance is None or self._sweep_iv <= 0.0:
            return
        if self._sweep_task is None or self._sweep_task.done():
            loop = asyncio.get_running_loop()
            self._sweep_task = loop.create_task(self._sweep_loop(), name="polyweb-cache-sweeper")

    async def sweep_now(
        self, policy: _Pol, *, scope: str | None = None, now: datetime | None = None
    ) -> cm.CacheCleanupResult | None:
        if (m := self._maintenance) is None:
            return None
        ts, ce, cb = _utc(now or self._clock()), policy.max_entries, policy.max_cache_bytes
        try:
            fn = m.cleanup_expired_and_enforce_limits
            return await fn(scope=scope, max_entries=ce, max_bytes=cb, now=ts)
        except Exception:
            _LOGGER.warning("cache.sweep_failed; failing open", exc_info=True)
            return None

    async def _sweep_loop(self) -> None:
        while not self._closed:
            await asyncio.sleep(self._sweep_iv)
            if not self._closed:
                await self.sweep_now(self._sweep_policy())

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        if (task := self._sweep_task) is not None:
            self._sweep_task = None
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                if (cur := asyncio.current_task()) is not None and cur.cancelling():
                    raise
            except Exception:
                _LOGGER.warning("cache.sweeper_close_failed; continuing", exc_info=True)
        r1 = (("search_coalescer", self._search_sf), ("fetch_coalescer", self._fetch_sf))
        r2 = (("telemetry", self._telemetry), ("semantic", self._semantic), ("store", self._store))
        for name, obj in (*r1, *r2):
            await _close_one(name, obj)

    async def execute_search(
        self,
        request: _SReq,
        *,
        policy: _Pol,
        account_id: UUID,
        attribution: _Attr,
        provider_key: str,
        upstream: rt.SearchUpstreamFn,
        now: datetime | None = None,
    ) -> _SResp:
        now_utc, obs = _utc(now or self._clock()), self._observability or oi.current_observability()
        c, icls = _search_plan(request, policy, account_id, attribution, provider_key, now_utc, obs)
        ctx, ws = c.ctx, c.ctx.decision.write_scope
        hooks = rt.OpHooks(
            lambda: self._lookup_search(c),
            lambda: _timed_up(
                upstream,
                lambda r: _refine_search(icls, request, r, policy, now_utc),
                lambda r, cl, cost: self._write_search(c, r, cl, cost),
            ),
            lambda hit: _finish_search(c, hit),
            lambda outcome, *, is_follower: _finish_search(c, outcome, is_follower),
            lambda: rt.flight_key(ws, c.wkey, request.limit, project_id=ctx.project_id),
            lambda out: rt.MissContext(out.response.provider if out else None),
        )
        sf, tel, orch = self._search_sf, self._telemetry, rt.orchestrate_cached_call
        return await orch(ctx, hooks, coalescer=sf, telemetry=tel, observability=obs)

    async def _lookup_search(self, c: _Call[_SReq]) -> tuple[_SResp, rt.HitMeta] | None:
        ctx, ma, nq, ch, now = c.ctx, c.ctx.decision.caller_max_age_seconds, c.k1, c.k2, c.ctx.now
        get_ex = self._store.get_exact
        for s in ctx.decision.read_scopes:
            k = cp.exact_search_key(scope=s, normalized_query=nq, context_hash=ch)
            e = await get_ex(scopes=(s,), cache_key_by_scope={s: k}, now=now, record_hit=False)
            if e is None or not rt.exact_entry_satisfies(e, c.req, max_age_seconds=ma, now=now):
                continue
            if (dec := _decode(ct.SearchResponse, e.payload_json, e.cache_key)) is not None:
                return dec, _entry_meta(e, cm.CacheHitTier.EXACT, "exact", dec.provider)
        return await self._lookup_semantic(c)

    async def _lookup_semantic(self, c: _Call[_SReq]) -> tuple[_SResp, rt.HitMeta] | None:
        ctx, sem = c.ctx, self._semantic
        if sem is None or not ctx.decision.allow_semantic:
            return None
        try:
            hit = await sem.lookup_semantic(ctx, c.req, c.k2)
        except Exception:
            _LOGGER.warning("cache.semantic_lookup_failed; failing open", exc_info=True)
            return None
        if hit is None or not _semantic_ok(c, hit.entry):
            return None
        c.extra = hit.entry.raw_query
        base_m = _entry_meta(hit.entry, hit.tier, "exact", hit.response.provider)
        sim, ims = hit.similarity, hit.model_inference_ms
        return hit.response, replace(base_m, similarity=sim, model_inference_ms=ims)

    async def _write_search(
        self, c: _Call[_SReq], resp: _SResp, cls: _Cls | None, cost: Decimal
    ) -> bool:
        ctx, ok = c.ctx, prov.is_cacheable_search_response
        ttl = cls.recommended_ttl_seconds if cls is not None else 0
        if not ctx.decision.allow_write or cls is None or not ok(resp, ttl_seconds=ttl):
            return False
        base = _entry_base(ctx, resp.provider, resp.model_dump_json(), cls, cost)
        ex1 = {"cache_key": c.wkey, "operation": "search", "normalized_query": c.k1}
        ex2 = {"raw_query": c.req.query, "context_hash": c.k2, "cached_limit": c.req.limit}
        entry = cm.ExactCacheEntry.model_validate(base | ex1 | ex2)
        try:
            put = await self._store.put_exact(entry, replace=ctx.should_replace)
        except Exception:
            _LOGGER.warning("cache.search_write_failed; failing open", exc_info=True)
            return False
        if not put.written or put.entry_version is None:
            return False
        self._index_semantic(entry, put.entry_version, resp, ctx.policy)
        return True

    def _index_semantic(self, e: cm.ExactCacheEntry, ver: int, resp: _SResp, pol: _Pol) -> None:
        if (sem := self._semantic) is None or not pol.cache_semantic_enabled:
            return
        try:
            sem.schedule_index(e.model_copy(update={"entry_version": ver}), resp, pol)
        except Exception:
            _LOGGER.warning("cache.semantic_index_failed; failing open", exc_info=True)

    async def execute_fetch(
        self,
        request: _FReq,
        *,
        policy: _Pol,
        account_id: UUID,
        attribution: _Attr,
        provider_key: str,
        upstream: rt.FetchUpstreamFn,
        now: datetime | None = None,
    ) -> _FResp:
        now_utc, obs = _utc(now or self._clock()), self._observability or oi.current_observability()
        c, icls = _fetch_plan(request, policy, account_id, attribution, provider_key, now_utc, obs)
        ctx, ws = c.ctx, c.ctx.decision.write_scope
        hooks = rt.OpHooks(
            lambda: self._lookup_fetch(c),
            lambda: _timed_up(
                upstream, lambda _r: icls, lambda r, cl, cost: self._write_fetch(c, r, cl, cost)
            ),
            lambda hit: _finish_fetch(c, hit),
            lambda outcome, *, is_follower: _finish_fetch(c, outcome, is_follower),
            lambda: rt.flight_key(ws, c.wkey, request.max_chars, project_id=ctx.project_id),
            lambda out: rt.MissContext(out.response.provider if out else None),
        )
        sf, tel, orch = self._fetch_sf, self._telemetry, rt.orchestrate_cached_call
        return await orch(ctx, hooks, coalescer=sf, telemetry=tel, observability=obs)

    async def _lookup_fetch(self, c: _Call[_FReq]) -> tuple[_FResp, rt.HitMeta] | None:
        ctx, ma, url, ph, now = c.ctx, c.ctx.decision.caller_max_age_seconds, c.k1, c.k2, c.ctx.now
        get_doc = self._store.get_document
        for s in ctx.decision.read_scopes:
            k = cp.document_fetch_key(scope=s, canonical_url=url, extraction_profile_hash=ph)
            e = await get_doc(scopes=(s,), cache_key_by_scope={s: k}, now=now, record_hit=False)
            if e is None or not rt.document_entry_satisfies(e, c.req, max_age_seconds=ma, now=now):
                continue
            if (dec := _decode(ct.FetchResponse, e.payload_json, e.cache_key)) is not None:
                c.extra = e.etag
                return dec, _entry_meta(e, cm.CacheHitTier.URL, "document", dec.provider)
        return None

    async def _write_fetch(
        self, c: _Call[_FReq], resp: _FResp, cls: _Cls | None, cost: Decimal
    ) -> bool:
        ctx, ok = c.ctx, prov.is_cacheable_fetch_response
        ttl = cls.recommended_ttl_seconds if cls is not None else 0
        if not ctx.decision.allow_write or cls is None or not ok(resp, ttl_seconds=ttl):
            return False
        base = _entry_base(ctx, resp.provider, resp.model_dump_json(), cls, cost)
        ex1 = {"cache_key": c.wkey, "canonical_url": c.k1, "extraction_profile_hash": c.k2}
        ex2 = {"max_chars": c.req.max_chars, "etag": rt.extract_fetch_etag(resp)}
        entry = cm.DocumentCacheEntry.model_validate(base | ex1 | ex2)
        try:
            return await self._store.put_document(entry, replace=ctx.should_replace)
        except Exception:
            _LOGGER.warning("cache.fetch_write_failed; failing open", exc_info=True)
            return False


__all__ = ["CacheService"]
