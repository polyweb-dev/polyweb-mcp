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

from polyweb.adapters._scrapecreators_fetch_dispatch import override_scrapecreators_cache_max_age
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
from polyweb.services import scrapecreators_cache as sc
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
type _OptDec = Decimal | None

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
    icls: _Cls | None = None
    provider_key: str = ""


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
        origin = cm.CacheOrigin.UPSTREAM if item.upstream_hit else cm.CacheOrigin.LOCAL
        tier = hit_tier
        stored_at = (
            item.upstream_cached_at
            if (item.upstream_hit and item.upstream_cached_at is not None)
            else ctx.now
        )
        return item.response, rt.HitMeta(
            "", tier, cat, stored_at, ttl, p, lookup_ms=ms, savings_usd=cost, origin=origin
        )
    return item.response, _non_hit(dec, cat, ttl)


def _hit_usage(ctx: _Ctx, m: rt.HitMeta, fb: str, obs: _Obs, coal: bool) -> ct.UsageEvent:
    name = m.original_provider.strip() or fb.strip() or "cache"
    res = m if m.original_provider.strip() else replace(m, original_provider=name)
    return rt.build_hit_usage(ctx, res, trace_id=obs.current_trace_id(), coalesced=coal).event


def _entry_meta(e: _Ent, t: cm.CacheHitTier, k: Literal["exact", "document"], f: str) -> rt.HitMeta:
    ttl = max(0, int((_utc(e.expires_at) - _utc(e.created_at)).total_seconds()))
    key, p, c = e.cache_key, e.provider or f, e.estimated_unit_cost_usd
    return rt.HitMeta(key, t, e.category, e.created_at, ttl, p, None, None, 0.0, c, k, e.origin)


def _decode[R: (ct.SearchResponse, ct.FetchResponse)](cls: type[R], raw: str, key: str) -> R | None:
    try:
        return cls.model_validate_json(raw)
    except ValueError:
        _LOGGER.warning("cache.decode_payload_failed key=%r; failing open", key)
        return None


def _entry_base(
    ctx: _Ctx,
    p: str,
    body: str,
    cls: _Cls,
    cost: Decimal | None,
    *,
    scope: str | None = None,
    origin: cm.CacheOrigin = cm.CacheOrigin.LOCAL,
    created_at: datetime | None = None,
    expires_at: datetime | None = None,
) -> dict[str, object]:
    now, sub = ctx.now, cls.sub_category
    ws = ctx.decision.write_scope if scope is None else scope
    created = now if created_at is None else _utc(created_at)
    exp = (
        created + timedelta(seconds=cls.recommended_ttl_seconds)
        if expires_at is None
        else _utc(expires_at)
    )
    a = {"scope": ws, "project_id": ctx.project_id, "account_id": ctx.account_id, "provider": p}
    b = {
        "payload_json": body,
        "payload_bytes": len(body.encode()),
        "category": cls.category,
        "origin": origin,
    }
    c = {
        "sub_category": sub,
        "estimated_unit_cost_usd": cost,
        "created_at": created,
        "expires_at": exp,
    }
    return a | b | c | {"last_accessed_at": now}


def _scope_provider_key(pkey: str, scope: str) -> str:
    return sc.shared_account_provider_key(pkey) if scope.startswith("account:") else pkey


def _primary_scope(dec: cm.CachePolicyDecision) -> str:
    return dec.write_scope or (dec.read_scopes[0] if dec.read_scopes else "")


def _scope_hash(c: _Call[Any], scope: str, *, is_search: bool) -> str:
    primary = _primary_scope(c.ctx.decision)
    if scope.startswith("account:") == primary.startswith("account:"):
        return c.k2
    if not sc.provider_key_has_scrapecreators(c.provider_key):
        return c.k2
    pk = _scope_provider_key(c.provider_key, scope)
    hfn = cp.search_context_hash if is_search else cp.fetch_extraction_profile_hash
    return hfn(c.req, provider_key=pk)


def _search_plan(
    req: _SReq, pol: _Pol, acc: UUID, at: _Attr, pkey: str, now: datetime, obs: _Obs
) -> tuple[_Call[_SReq], _Cls | None]:
    tight, ev = vol.has_tight_recency_filter(req), cp.evaluate_search_policy
    raw = vol.classify_query_heuristic(req.query, policy=pol, tight_recency=tight, now=now)
    tier = vol.resolve_search_tier(raw.category, request=req)
    ttl = vol.ttl_for_volatility(tier, pol)
    if sc.request_uses_scrapecreators(req, provider_key=pkey):
        ttl = min(ttl, sc.SCRAPECREATORS_SEARCH_MAX_TTL_SECONDS)
    upd = {"category": tier, "recommended_ttl_seconds": ttl, "cacheable": ttl > 0}
    icls = raw.model_copy(update=upd)
    dec = ev(
        req,
        policy=pol,
        account_id=acc,
        project_id=at.project_id,
        classification=icls,
        provider_key=pkey,
    )
    prev = (
        req.query[:_PREVIEW_MAX]
        if dec.allow_read
        and not dec.bypass_reason
        and not sc.provider_key_has_scrapecreators(pkey)
        and not sc.request_uses_scrapecreators(req)
        else None
    )
    ctx = rt.CallContext("search", pol, dec, acc, at, time.perf_counter(), now, prev)
    if not (dec.allow_read or dec.allow_write):
        return _Call(ctx, req, obs, "", "", "", icls=icls, provider_key=pkey), icls
    k2_pk = _scope_provider_key(pkey, _primary_scope(dec))
    nq, ch = cp.normalize_query(req.query), cp.search_context_hash(req, provider_key=k2_pk)
    ek, ws = cp.exact_search_key, dec.write_scope
    wk = ek(scope=ws, normalized_query=nq, context_hash=ch) if dec.allow_write else ""
    return _Call(ctx, req, obs, nq, ch, wk, icls=icls, provider_key=pkey), icls


def _fetch_plan(
    req: _FReq, pol: _Pol, acc: UUID, at: _Attr, pkey: str, now: datetime, obs: _Obs
) -> tuple[_Call[_FReq], _Cls | None]:
    raw = cp.evaluate_fetch_policy(
        req, policy=pol, account_id=acc, project_id=at.project_id, provider_key=pkey
    )
    if not (raw.allow_read or raw.allow_write):
        ctx = rt.CallContext("fetch", pol, raw, acc, at, time.perf_counter(), now)
        return _Call(ctx, req, obs, "", "", "", provider_key=pkey), None
    url = cp.canonical_fetch_url(req, provider_key=pkey)
    sc_cls = (
        sc.classify_scrapecreators_fetch_volatility(req, policy=pol)
        if sc.request_uses_scrapecreators(req, provider_key=pkey)
        else None
    )
    if sc_cls is not None:
        icls, ttl = sc_cls, sc_cls.recommended_ttl_seconds
    else:
        ucls = vol.classify_fetch_url_volatility(url, policy=pol)
        ttl = vol.resolve_fetch_ttl(ucls.category, policy=pol)
        icls = ucls.model_copy(update={"recommended_ttl_seconds": ttl, "cacheable": ttl > 0})
    ws = raw.write_scope if (can_w := raw.allow_write and icls.cacheable) else ""
    upd = {"category": icls.category, "effective_ttl_seconds": ttl, "allow_write": can_w}
    dec = raw.model_copy(update=upd | {"write_scope": ws})
    prev = (
        url[:_PREVIEW_MAX]
        if dec.allow_read
        and not dec.bypass_reason
        and not sc.provider_key_has_scrapecreators(pkey)
        and not sc.request_uses_scrapecreators(req)
        else None
    )
    ctx = rt.CallContext("fetch", pol, dec, acc, at, time.perf_counter(), now, prev)
    k2_pk = _scope_provider_key(pkey, _primary_scope(dec))
    ph, dk = cp.fetch_extraction_profile_hash(req, provider_key=k2_pk), cp.document_fetch_key
    wk = dk(scope=ws, canonical_url=url, extraction_profile_hash=ph) if can_w else ""
    return _Call(ctx, req, obs, url, ph, wk, icls=icls, provider_key=pkey), icls


def _read_scopes(c: _Call[Any]) -> tuple[str, ...]:
    scopes = c.ctx.decision.read_scopes
    if not sc.provider_key_has_scrapecreators(c.provider_key):
        return scopes
    _, project = cp.resolve_scope_keys(
        scope=cm.CacheScope.PROJECT, account_id=c.ctx.account_id, project_id=c.ctx.project_id
    )
    return tuple(dict.fromkeys((*scopes, project)))


async def _prepare_replan(
    mode: cm.CacheMode,
    c: _Call[Any],
    prep: Callable[[], Awaitable[str]] | None,
    *,
    is_search: bool,
) -> Callable[[], Awaitable[None]] | None:
    if prep is None:
        return None

    async def _run() -> None:
        pk = await prep()
        ctx = c.ctx
        planned, icls = (
            _search_plan(c.req, ctx.policy, ctx.account_id, ctx.attribution, pk, ctx.now, c.obs)
            if is_search
            else _fetch_plan(c.req, ctx.policy, ctx.account_id, ctx.attribution, pk, ctx.now, c.obs)
        )
        c.ctx = replace(planned.ctx, started_monotonic=ctx.started_monotonic)
        c.k1, c.k2, c.wkey, c.icls, c.provider_key = (
            planned.k1,
            planned.k2,
            planned.wkey,
            icls,
            pk,
        )

    if c.ctx.decision.allow_read:
        return _run
    if mode is cm.CacheMode.CACHED or c.ctx.decision.allow_write:
        await _run()
    return None


def _refine_search(ic: _Cls | None, q: _SReq, rs: _SResp, pol: _Pol, now: datetime) -> _Cls | None:
    if ic is None:
        return None
    ref = vol.refine_volatility_from_results(ic, rs, policy=pol, now=now)
    tier = vol.resolve_search_tier(ref.category, request=q)
    res = vol.ttl_for_volatility(tier, pol)
    ttl = min(ref.recommended_ttl_seconds, res) if ref.cacheable else 0
    if rs.provider == sc.SCRAPECREATORS_PROVIDER or sc.request_uses_scrapecreators(q):
        ttl = min(ttl, sc.SCRAPECREATORS_SEARCH_MAX_TTL_SECONDS)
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
    wr: Callable[[R, _Cls | None, _OptDec], Awaitable[bool]],
    prof: rt.PricingProfileLookup | None = None,
) -> rt.FlightOutcome[R]:
    t0 = time.perf_counter()
    raw = await up()
    elapsed = (time.perf_counter() - t0) * 1000.0
    fcls, cost = ref(raw), rt.estimate_response_cost_usd(raw, pricing_profile=prof)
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
        origin, sim, sav = info.origin, info.similarity, info.savings_usd
        ims = info.model_inference_ms
        mq, reason, mode = (None if is_f else c.extra), None, None
    else:
        sl = prov.slice_search_response(resp, limit=c.req.limit) if is_f else None
        base = sl.model_copy(update={"query": c.req.query}) if sl is not None else resp
        base = _rebind_follower_usage(base, c.obs, is_f)
        (cat, ttl, tier, reason), mode, ts = info, c.ctx.decision.cache_mode, None
        origin = sim = mq = sav = ims = None
    stamped = prov.stamp_search_cache_info(
        base,
        cached=isinstance(info, rt.HitMeta),
        tier=tier,
        now=c.ctx.now,
        cached_at=ts,
        ttl_seconds=ttl,
        category=cat,
        origin=origin,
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
    if isinstance(item, rt.FlightOutcome) and item.upstream_hit and not is_f:
        dec, cls = c.ctx.decision, item.classification
        cat = cls.category if cls is not None else dec.category
        ttl = cls.recommended_ttl_seconds if cls is not None else dec.effective_ttl_seconds
        stamped = prov.stamp_fetch_cache_info(
            item.response,
            cached=True,
            tier=cm.CacheHitTier.UPSTREAM,
            now=c.ctx.now,
            cached_at=item.upstream_cached_at,
            ttl_seconds=ttl,
            category=cat,
            origin=cm.CacheOrigin.UPSTREAM,
            estimated_savings_usd=item.cost_usd,
            etag=rt.extract_fetch_etag(item.response),
            cache_mode=None,
        )
        _annotate_root(c.obs, c.req, stamped)
        return stamped
    resp, info = _resolve(c.ctx, item, cm.CacheHitTier.URL, is_f)
    etag = None if isinstance(item, tuple) else rt.extract_fetch_etag(resp)
    if isinstance(info, rt.HitMeta):
        sl = prov.slice_fetch_response(resp, max_chars=c.req.max_chars)
        usage = _hit_usage(c.ctx, info, sl.provider, c.obs, is_f)
        base = sl.model_copy(update={"usage": usage, "waterfall": []})
        tier, cat, ttl, ts = info.tier, info.category, info.ttl_seconds, info.stored_at
        origin = info.origin
        if is_f and isinstance(item, rt.FlightOutcome) and item.upstream_hit:
            ts = item.upstream_cached_at
        sav, tag, reason, mode = info.savings_usd, (etag if is_f else c.extra), None, None
    else:
        base = prov.slice_fetch_response(resp, max_chars=c.req.max_chars) if is_f else resp
        base = _rebind_follower_usage(base, c.obs, is_f)
        (cat, ttl, tier, reason), mode, tag = info, c.ctx.decision.cache_mode, etag
        origin = ts = sav = None
    stamped = prov.stamp_fetch_cache_info(
        base,
        cached=isinstance(info, rt.HitMeta),
        tier=tier,
        now=c.ctx.now,
        cached_at=ts,
        ttl_seconds=ttl,
        category=cat,
        origin=origin,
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
        pricing_profile: rt.PricingProfileLookup | None = None,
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
        self._pricing_profile = pricing_profile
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
    ) -> _SResp:
        now_utc, obs = _utc(now or self._clock()), self._observability or oi.current_observability()
        c, _ = _search_plan(request, policy, account_id, attribution, provider_key, now_utc, obs)
        prep = await _prepare_replan(request.cache_mode, c, prepare_provider_key, is_search=True)
        hooks = rt.OpHooks(
            lambda: self._lookup_search(c),
            lambda: _timed_up(
                upstream,
                lambda r: _refine_search(c.icls, request, r, policy, now_utc),
                lambda r, cl, cost: self._write_search(c, r, cl, cost),
                self._pricing_profile,
            ),
            lambda hit: _finish_search(c, hit),
            lambda outcome, *, is_follower: _finish_search(c, outcome, is_follower),
            lambda: rt.flight_key(
                c.ctx.decision.write_scope, c.wkey, request.limit, project_id=c.ctx.project_id
            ),
            lambda out: rt.MissContext(out.response.provider if out else None),
            prepare_lookup=prep,
            current_context=lambda: c.ctx,
        )
        sf, tel, orch = self._search_sf, self._telemetry, rt.orchestrate_cached_call
        return await orch(c.ctx, hooks, coalescer=sf, telemetry=tel, observability=obs)

    async def _lookup_search(self, c: _Call[_SReq]) -> tuple[_SResp, rt.HitMeta] | None:
        ctx, ma, fn = c.ctx, c.ctx.decision.caller_max_age_seconds, self._store.get_exact
        if not ctx.decision.allow_read:
            return None
        for s in _read_scopes(c):
            h = _scope_hash(c, s, is_search=True)
            k = cp.exact_search_key(scope=s, normalized_query=c.k1, context_hash=h)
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

    async def _write_search(self, c: _Call[_SReq], r: _SResp, cl: _Cls | None, d: _OptDec) -> bool:
        ctx, ok = c.ctx, prov.is_cacheable_search_response
        ttl = cl.recommended_ttl_seconds if cl is not None else 0
        if not ctx.decision.allow_write or cl is None or not ok(r, ttl_seconds=ttl):
            return False
        write_scope, cache_key, ctx_hash = ctx.decision.write_scope, c.wkey, c.k2
        if r.provider == sc.SCRAPECREATORS_PROVIDER:
            _, proj_scope = cp.resolve_scope_keys(
                scope=cm.CacheScope.PROJECT,
                account_id=ctx.account_id,
                project_id=ctx.project_id,
            )
            if write_scope != proj_scope:
                write_scope = proj_scope
                ctx_hash = _scope_hash(c, write_scope, is_search=True)
                cache_key = cp.exact_search_key(
                    scope=write_scope, normalized_query=c.k1, context_hash=ctx_hash
                )
        try:
            base = _entry_base(ctx, r.provider, r.model_dump_json(), cl, d, scope=write_scope)
            ex1 = {"cache_key": cache_key, "operation": "search", "normalized_query": c.k1}
            ex2 = {"raw_query": c.req.query, "context_hash": ctx_hash, "cached_limit": c.req.limit}
            entry = cm.ExactCacheEntry.model_validate(base | ex1 | ex2)
            put = await self._store.put_exact(entry, replace=ctx.should_replace)
        except Exception:
            _LOGGER.warning("cache.search_write_failed; failing open", exc_info=True)
            return False
        if not put.written or put.entry_version is None:
            return False
        if ctx.decision.allow_semantic and not (
            r.provider == sc.SCRAPECREATORS_PROVIDER
            and sc.scrapecreators_disables_semantic_lookup(c.req, provider_key=r.provider)
        ):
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
        c, _ = _fetch_plan(request, policy, account_id, attribution, provider_key, now_utc, obs)
        prep = await _prepare_replan(request.cache_mode, c, prepare_provider_key, is_search=False)
        hooks = rt.OpHooks(
            lambda: self._lookup_fetch(c),
            lambda: self._run_fetch_upstream(c, upstream),
            lambda hit: _finish_fetch(c, hit),
            lambda outcome, *, is_follower: _finish_fetch(c, outcome, is_follower),
            lambda: rt.flight_key(
                c.ctx.decision.write_scope,
                c.wkey
                + ":freshness="
                + str(
                    (c.ctx.decision.caller_max_age_seconds, c.ctx.decision.effective_ttl_seconds)
                ),
                request.max_chars,
                project_id=c.ctx.project_id,
            ),
            lambda out: rt.MissContext(out.response.provider if out else None),
            prepare_lookup=prep,
            current_context=lambda: c.ctx,
        )
        sf, tel, orch = self._fetch_sf, self._telemetry, rt.orchestrate_cached_call
        return await orch(c.ctx, hooks, coalescer=sf, telemetry=tel, observability=obs)

    async def _run_fetch_upstream(
        self, c: _Call[_FReq], upstream: rt.FetchUpstreamFn
    ) -> rt.FlightOutcome[_FResp]:
        opts = c.req.provider_options.scrapecreators if c.req.provider_options else None
        descriptor = sc.resolve_scrapecreators_fetch_descriptor(c.req)
        sc_cls = sc.classify_scrapecreators_fetch_volatility(c.req, policy=c.ctx.policy)
        sc_ttl = sc_cls.recommended_ttl_seconds if sc_cls is not None else 0
        selected_max_age = (
            sc.select_upstream_cache_max_age(
                descriptor,
                policy=c.ctx.policy,
                cache_mode=c.req.cache_mode,
                effective_ttl_seconds=sc_ttl,
                caller_max_age_seconds=c.ctx.decision.caller_max_age_seconds,
                download_media=bool(opts is not None and opts.download_media),
            )
            if c.ctx.decision.allow_read
            else None
        )
        t0 = time.perf_counter()
        with override_scrapecreators_cache_max_age(selected_max_age):
            raw = await upstream()
        elapsed = (time.perf_counter() - t0) * 1000.0
        fcls = sc_cls if raw.provider == sc.SCRAPECREATORS_PROVIDER else c.icls
        effective_ttl = (
            fcls.recommended_ttl_seconds
            if fcls is not None
            else c.ctx.decision.effective_ttl_seconds
        )
        cost = rt.estimate_response_cost_usd(raw, pricing_profile=self._pricing_profile)
        if sc.is_confirmed_upstream_hit(raw.upstream_cache):
            assert raw.upstream_cache is not None
            check = sc.validate_upstream_origin_timestamp(
                raw.upstream_cache,
                now=c.ctx.now,
                effective_ttl_seconds=effective_ttl,
                caller_max_age_seconds=c.ctx.decision.caller_max_age_seconds,
            )
            if check.can_store_locally:
                stored = await self._write_fetch(
                    c,
                    raw,
                    fcls,
                    cost,
                    origin=cm.CacheOrigin.UPSTREAM,
                    created_at=check.cached_at,
                    expires_at=check.expires_at,
                )
            else:
                _LOGGER.warning(
                    "cache.upstream_origin_%s provider=%s; skipping local store",
                    check.status,
                    raw.provider,
                )
                stored = False
            return rt.FlightOutcome(
                raw,
                fcls,
                stored,
                elapsed,
                cost,
                upstream_hit=True,
                upstream_cached_at=check.cached_at,
            )
        stored = await self._write_fetch(c, raw, fcls, cost)
        return rt.FlightOutcome(raw, fcls, stored, elapsed, cost)

    async def _lookup_fetch(self, c: _Call[_FReq]) -> tuple[_FResp, rt.HitMeta] | None:
        ctx, ma = c.ctx, c.ctx.decision.caller_max_age_seconds
        if not ctx.decision.allow_read:
            return None
        fn, now = self._store.get_document, ctx.now
        for s in _read_scopes(c):
            h = _scope_hash(c, s, is_search=False)
            k = cp.document_fetch_key(scope=s, canonical_url=c.k1, extraction_profile_hash=h)
            e = await fn(scopes=(s,), cache_key_by_scope={s: k}, now=now, record_hit=False)
            entry_ma = ma
            if e is not None and e.provider == sc.SCRAPECREATORS_PROVIDER:
                cls = sc.classify_scrapecreators_fetch_volatility(c.req, policy=ctx.policy)
                cap = cls.recommended_ttl_seconds if cls is not None else 0
                entry_ma = cap if entry_ma is None else min(entry_ma, cap)
                if cap <= 0:
                    continue
            if e is None or not rt.document_entry_satisfies(
                e, c.req, max_age_seconds=entry_ma, now=now
            ):
                continue
            if (dec := _decode(ct.FetchResponse, e.payload_json, e.cache_key)) is not None:
                c.extra = e.etag
                return dec, _entry_meta(e, cm.CacheHitTier.URL, "document", dec.provider)
        return None

    async def _write_fetch(
        self,
        c: _Call[_FReq],
        r: _FResp,
        cl: _Cls | None,
        d: Decimal | None,
        *,
        origin: cm.CacheOrigin = cm.CacheOrigin.LOCAL,
        created_at: datetime | None = None,
        expires_at: datetime | None = None,
    ) -> bool:
        ctx, ok = c.ctx, prov.is_cacheable_fetch_response
        ttl = cl.recommended_ttl_seconds if cl is not None else 0
        if not ctx.decision.allow_write or cl is None or not ok(r, ttl_seconds=ttl):
            return False
        write_scope, cache_key, prof_hash = ctx.decision.write_scope, c.wkey, c.k2
        if r.provider == sc.SCRAPECREATORS_PROVIDER:
            _, proj_scope = cp.resolve_scope_keys(
                scope=cm.CacheScope.PROJECT,
                account_id=ctx.account_id,
                project_id=ctx.project_id,
            )
            if write_scope != proj_scope:
                write_scope = proj_scope
                prof_hash = _scope_hash(c, write_scope, is_search=False)
                cache_key = cp.document_fetch_key(
                    scope=write_scope, canonical_url=c.k1, extraction_profile_hash=prof_hash
                )
        try:
            base = _entry_base(
                ctx,
                r.provider,
                r.model_dump_json(),
                cl,
                d,
                scope=write_scope,
                origin=origin,
                created_at=created_at,
                expires_at=expires_at,
            )
            ex1 = {
                "cache_key": cache_key,
                "canonical_url": c.k1,
                "extraction_profile_hash": prof_hash,
            }
            ex2 = {"max_chars": c.req.max_chars, "etag": rt.extract_fetch_etag(r)}
            entry = cm.DocumentCacheEntry.model_validate(base | ex1 | ex2)
            return await self._store.put_document(entry, replace=ctx.should_replace)
        except Exception:
            _LOGGER.warning("cache.fetch_write_failed; failing open", exc_info=True)
            return False


__all__ = ["CacheService"]
