"""Tiered L1 exact search, L2 semantic hook, and L3 canonical URL fetch cache service."""

from __future__ import annotations

import asyncio
import inspect
import logging
import math
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, Final, Literal
from uuid import UUID

from polyweb.infrastructure import observability as oi
from polyweb.infrastructure.singleflight import SingleFlightCoalescer
from polyweb.infrastructure.trace_payloads import _annotate_root
from polyweb.models import cache as cm
from polyweb.models import contracts as ct
from polyweb.models import observability as om
from polyweb.models.settings import SerperIntentRoutingPolicy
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
type _PolicyFn = Callable[[], _Pol | Awaitable[_Pol]]

_LOGGER = logging.getLogger(__name__)
_PREVIEW_MAX: Final = 160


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


def _num_ok(val: object, hi: float = math.inf) -> bool:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return False
    return math.isfinite(val) and 0.0 <= val <= hi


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
        ms = max(0.0, (time.perf_counter() - ctx.started_monotonic) * 1000.0)
        return item.response, rt.HitMeta(
            "", hit_tier, cat, ctx.now, ttl, p, lookup_ms=ms, savings_usd=cost
        )
    return item.response, _non_hit(dec, cat, ttl)


def _hit_usage(ctx: _Ctx, m: rt.HitMeta, fb: str, obs: _Obs, coal: bool) -> ct.UsageEvent:
    name = m.original_provider.strip() or fb.strip() or "cache"
    res = m if m.original_provider.strip() else replace(m, original_provider=name)
    return rt.build_hit_usage(ctx, res, trace_id=obs.current_trace_id(), coalesced=coal).event


def _entry_meta(e: _Ent, t: cm.CacheHitTier, k: Literal["exact", "document"], f: str) -> rt.HitMeta:
    ttl = max(0, int((_utc(e.expires_at) - _utc(e.created_at)).total_seconds()))
    key, p, c = e.cache_key, e.provider or f, e.estimated_unit_cost_usd
    return rt.HitMeta(key, t, e.category, e.created_at, ttl, p, None, None, 0.0, c, k)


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
    req: _SReq,
    pol: _Pol,
    acc: UUID,
    at: _Attr,
    pkey: str,
    now: datetime,
    obs: _Obs,
    serper_intent_policy: SerperIntentRoutingPolicy | None = None,
) -> tuple[_Call[_SReq], _Cls | None]:
    tight, ev = vol.has_tight_recency_filter(req), cp.evaluate_search_policy
    raw = vol.classify_query_heuristic(req.query, policy=pol, tight_recency=tight, now=now)
    tier = vol.resolve_search_tier(raw.category, request=req)
    ttl = vol.ttl_for_volatility(tier, pol)
    upd = {"category": tier, "recommended_ttl_seconds": ttl, "cacheable": ttl > 0}
    icls = raw.model_copy(update=upd)
    dec = ev(req, policy=pol, account_id=acc, project_id=at.project_id, classification=icls)
    prev = req.query[:_PREVIEW_MAX] if dec.allow_read and not dec.bypass_reason else None
    ctx = rt.CallContext("search", pol, dec, acc, at, time.perf_counter(), now, prev)
    if not (dec.allow_read or dec.allow_write):
        return _Call(ctx, req, obs, "", "", ""), None
    nq = cp.normalize_query(req.query)
    ch = cp.search_context_hash(req, provider_key=pkey, serper_intent_policy=serper_intent_policy)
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
    ws = raw.write_scope if (can_w := raw.allow_write and icls.cacheable) else ""
    upd = {"category": icls.category, "effective_ttl_seconds": ttl, "allow_write": can_w}
    dec = raw.model_copy(update=upd | {"write_scope": ws})
    prev = url[:_PREVIEW_MAX] if dec.allow_read and not dec.bypass_reason else None
    ctx = rt.CallContext("fetch", pol, dec, acc, at, time.perf_counter(), now, prev)
    ph, dk = cp.fetch_extraction_profile_hash(req, provider_key=pkey), cp.document_fetch_key
    wk = dk(scope=ws, canonical_url=url, extraction_profile_hash=ph) if can_w else ""
    return _Call(ctx, req, obs, url, ph, wk), icls


async def _prepare_key(
    mode: cm.CacheMode,
    c: _Call[Any],
    prep: Callable[[], Awaitable[str]] | None,
    *,
    is_search: bool,
    serper_intent_policy: SerperIntentRoutingPolicy | None = None,
) -> Callable[[], Awaitable[None]] | None:
    if prep is None:
        return None
    dec = c.ctx.decision

    async def _run() -> None:
        pk = await prep()
        if not (dec.allow_read or dec.allow_write):
            return
        c.k2 = (
            cp.search_context_hash(
                c.req, provider_key=pk, serper_intent_policy=serper_intent_policy
            )
            if is_search
            else cp.fetch_extraction_profile_hash(c.req, provider_key=pk)
        )
        if dec.allow_write:
            ws = dec.write_scope
            c.wkey = (
                cp.exact_search_key(scope=ws, normalized_query=c.k1, context_hash=c.k2)
                if is_search
                else cp.document_fetch_key(
                    scope=ws, canonical_url=c.k1, extraction_profile_hash=c.k2
                )
            )

    if dec.allow_read:
        return _run
    if mode is cm.CacheMode.CACHED or dec.allow_write:
        await _run()
    return None


def _refine_search(ic: _Cls | None, q: _SReq, rs: _SResp, pol: _Pol, now: datetime) -> _Cls | None:
    if ic is None:
        return None
    ref = vol.refine_volatility_from_results(ic, rs, policy=pol, now=now)
    tier = vol.resolve_search_tier(ref.category, request=q)
    res = vol.ttl_for_volatility(tier, pol)
    ttl = min(ref.recommended_ttl_seconds, res) if ref.cacheable else 0
    upd = {"category": tier, "recommended_ttl_seconds": ttl, "cacheable": ttl > 0}
    return ref.model_copy(update=upd)


def _semantic_ok(c: _Call[_SReq], e: cm.ExactCacheEntry) -> bool:
    ctx, dec, ma = c.ctx, c.ctx.decision, c.ctx.decision.caller_max_age_seconds
    if e.operation != "search" or e.account_id != ctx.account_id:
        return False
    if e.scope.startswith("project:") and e.project_id != ctx.project_id:
        return False
    if e.scope not in dec.read_scopes or e.context_hash != c.k2:
        return False
    if e.category is cm.CacheVolatilityTier.REALTIME:
        return False
    return rt.exact_entry_satisfies(e, c.req, max_age_seconds=ma, now=ctx.now)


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


def _rebind_follower_usage[R: (ct.SearchResponse, ct.FetchResponse)](r: R, obs: _Obs, f: bool) -> R:
    if not f or r.usage is None or not (tid := obs.current_trace_id()):
        return r
    u = r.usage.with_request_context(tid, vendor=False)
    return r if u is r.usage else r.model_copy(update={"usage": u})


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
        base = _rebind_follower_usage(base, c.obs, is_f)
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
        base = sl.model_copy(update={"usage": usage, "waterfall": []})
        tier, cat, ttl, ts = cm.CacheHitTier.URL, info.category, info.ttl_seconds, info.stored_at
        sav, tag, reason, mode = info.savings_usd, (etag if is_f else c.extra), None, None
    else:
        base = prov.slice_fetch_response(resp, max_chars=c.req.max_chars) if is_f else resp
        base = _rebind_follower_usage(base, c.obs, is_f)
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
        sweep_policy: _PolicyFn | None = None,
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
        self._close_lock = asyncio.Lock()
        self._closed_parts: set[str] = set()
        self._closed = self._fully_closed = False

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
            self._sweep_task = asyncio.create_task(self._sweep_loop(), name="polyweb-cache-sweeper")

    async def sweep_now(
        self, policy: _Pol, *, scope: str | None = None, now: datetime | None = None
    ) -> cm.CacheCleanupResult | None:
        if self._closed or (m := self._maintenance) is None:
            return None
        ts, ce, cb = _utc(now or self._clock()), policy.max_entries, policy.max_cache_bytes
        try:
            fn = m.cleanup_expired_and_enforce_limits
            return await fn(scope=scope, max_entries=ce, max_bytes=cb, now=ts)
        except Exception:
            _LOGGER.warning("cache.sweep_failed; failing open", exc_info=True)
            return None

    async def _sweep_loop(self) -> None:
        while True:
            await asyncio.sleep(self._sweep_iv)
            try:
                res = self._sweep_policy()
                pol = await res if inspect.isawaitable(res) else res
            except Exception:
                _LOGGER.warning("cache.sweep_policy_failed; continuing", exc_info=True)
                continue
            await self.sweep_now(pol)

    async def _stop_sweeper(self) -> None:
        if (task := self._sweep_task) is None:
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            if (cur := asyncio.current_task()) is not None and cur.cancelling():
                raise
        except Exception:
            _LOGGER.warning("cache.sweeper_close_failed; continuing", exc_info=True)
        self._sweep_task = None

    async def aclose(self) -> None:
        self._closed = True
        async with self._close_lock:
            if self._fully_closed:
                return
            await self._stop_sweeper()
            r1 = (("search_coalescer", self._search_sf), ("fetch_coalescer", self._fetch_sf))
            r2 = (("telemetry", self._telemetry), ("semantic", self._semantic))
            for name, obj in (*r1, *r2, ("store", self._store)):
                if obj is None or name in self._closed_parts:
                    continue
                try:
                    await obj.aclose()
                except Exception:
                    _LOGGER.warning("cache.close_%s_failed; continuing", name, exc_info=True)
                self._closed_parts.add(name)
            self._fully_closed = True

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
        prepare_provider_key: Callable[[], Awaitable[str]] | None = None,
        serper_intent_policy: SerperIntentRoutingPolicy | None = None,
    ) -> _SResp:
        now_utc, obs = _utc(now or self._clock()), self._observability or oi.current_observability()
        c, icls = _search_plan(
            request,
            policy,
            account_id,
            attribution,
            provider_key,
            now_utc,
            obs,
            serper_intent_policy,
        )
        ctx, ws = c.ctx, c.ctx.decision.write_scope
        prep = await _prepare_key(
            request.cache_mode,
            c,
            prepare_provider_key,
            is_search=True,
            serper_intent_policy=serper_intent_policy,
        )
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
            prepare_lookup=prep,
        )
        sf, tel, orch = self._search_sf, self._telemetry, rt.orchestrate_cached_call
        return await orch(ctx, hooks, coalescer=sf, telemetry=tel, observability=obs)

    async def _lookup_search(self, c: _Call[_SReq]) -> tuple[_SResp, rt.HitMeta] | None:
        ctx, ma, fn = c.ctx, c.ctx.decision.caller_max_age_seconds, self._store.get_exact
        for s in ctx.decision.read_scopes:
            k = cp.exact_search_key(scope=s, normalized_query=c.k1, context_hash=c.k2)
            e = await fn(scopes=(s,), cache_key_by_scope={s: k}, now=ctx.now, record_hit=False)
            if e is None or not rt.exact_entry_satisfies(e, c.req, max_age_seconds=ma, now=ctx.now):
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
        sim, ims = hit.similarity, hit.model_inference_ms
        if not _num_ok(sim, 1.0) or (ims is not None and not _num_ok(ims)):
            return None
        c.extra = hit.entry.raw_query
        base_m = _entry_meta(hit.entry, hit.tier, "exact", hit.response.provider)
        return hit.response, replace(base_m, similarity=sim, model_inference_ms=ims)

    async def _write_search(self, c: _Call[_SReq], r: _SResp, cl: _Cls | None, d: Decimal) -> bool:
        ctx, ok = c.ctx, prov.is_cacheable_search_response
        ttl = cl.recommended_ttl_seconds if cl is not None else 0
        if not ctx.decision.allow_write or cl is None or not ok(r, ttl_seconds=ttl):
            return False
        try:
            base = _entry_base(ctx, r.provider, r.model_dump_json(), cl, d)
            ex1 = {"cache_key": c.wkey, "operation": "search", "normalized_query": c.k1}
            ex2 = {"raw_query": c.req.query, "context_hash": c.k2, "cached_limit": c.req.limit}
            entry = cm.ExactCacheEntry.model_validate(base | ex1 | ex2)
            put = await self._store.put_exact(entry, replace=ctx.should_replace)
        except Exception:
            _LOGGER.warning("cache.search_write_failed; failing open", exc_info=True)
            return False
        if not put.written or put.entry_version is None:
            return False
        self._index_semantic(entry, put.entry_version, r, ctx.policy)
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
        prepare_provider_key: Callable[[], Awaitable[str]] | None = None,
    ) -> _FResp:
        now_utc, obs = _utc(now or self._clock()), self._observability or oi.current_observability()
        c, icls = _fetch_plan(request, policy, account_id, attribution, provider_key, now_utc, obs)
        ctx, ws = c.ctx, c.ctx.decision.write_scope
        prep = await _prepare_key(request.cache_mode, c, prepare_provider_key, is_search=False)
        hooks = rt.OpHooks(
            lambda: self._lookup_fetch(c),
            lambda: _timed_up(
                upstream, lambda _r: icls, lambda r, cl, cost: self._write_fetch(c, r, cl, cost)
            ),
            lambda hit: _finish_fetch(c, hit),
            lambda outcome, *, is_follower: _finish_fetch(c, outcome, is_follower),
            lambda: rt.flight_key(ws, c.wkey, request.max_chars, project_id=ctx.project_id),
            lambda out: rt.MissContext(out.response.provider if out else None),
            prepare_lookup=prep,
        )
        sf, tel, orch = self._fetch_sf, self._telemetry, rt.orchestrate_cached_call
        return await orch(ctx, hooks, coalescer=sf, telemetry=tel, observability=obs)

    async def _lookup_fetch(self, c: _Call[_FReq]) -> tuple[_FResp, rt.HitMeta] | None:
        ctx, ma = c.ctx, c.ctx.decision.caller_max_age_seconds
        fn, now = self._store.get_document, ctx.now
        for s in ctx.decision.read_scopes:
            k = cp.document_fetch_key(scope=s, canonical_url=c.k1, extraction_profile_hash=c.k2)
            e = await fn(scopes=(s,), cache_key_by_scope={s: k}, now=now, record_hit=False)
            if e is None or not rt.document_entry_satisfies(e, c.req, max_age_seconds=ma, now=now):
                continue
            if (dec := _decode(ct.FetchResponse, e.payload_json, e.cache_key)) is not None:
                c.extra = e.etag
                return dec, _entry_meta(e, cm.CacheHitTier.URL, "document", dec.provider)
        return None

    async def _write_fetch(self, c: _Call[_FReq], r: _FResp, cl: _Cls | None, d: Decimal) -> bool:
        ctx, ok = c.ctx, prov.is_cacheable_fetch_response
        ttl = cl.recommended_ttl_seconds if cl is not None else 0
        if not ctx.decision.allow_write or cl is None or not ok(r, ttl_seconds=ttl):
            return False
        try:
            base = _entry_base(ctx, r.provider, r.model_dump_json(), cl, d)
            ex1 = {"cache_key": c.wkey, "canonical_url": c.k1, "extraction_profile_hash": c.k2}
            ex2 = {"max_chars": c.req.max_chars, "etag": rt.extract_fetch_etag(r)}
            entry = cm.DocumentCacheEntry.model_validate(base | ex1 | ex2)
            return await self._store.put_document(entry, replace=ctx.should_replace)
        except Exception:
            _LOGGER.warning("cache.fetch_write_failed; failing open", exc_info=True)
            return False


__all__ = ["CacheService"]
