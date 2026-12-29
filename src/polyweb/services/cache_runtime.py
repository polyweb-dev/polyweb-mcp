"""Shared cache orchestration runtime: contracts, pure helpers, and SingleFlight/OTel core."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from decimal import Decimal
from typing import Final, Literal, NoReturn, Protocol, runtime_checkable
from uuid import UUID

from polyweb.infrastructure.observability import ObservabilityRuntime, current_observability
from polyweb.infrastructure.singleflight import SingleFlightCoalescer
from polyweb.models import cache as cm
from polyweb.models import contracts as ct
from polyweb.models import observability as om
from polyweb.models.cache import (
    CacheHitTier,
    CacheMode,
    CacheOrigin,
    DocumentCacheEntry,
    ExactCacheEntry,
)
from polyweb.models.contracts import FetchRequest, SearchRequest
from polyweb.models.provider_limits import AuthMode, CRDPriceProfile, LimitOperation
from polyweb.persistence.storage import UsageBatchEntry
from polyweb.services.cache_telemetry import CacheTelemetryBatcher
from polyweb.services.cache_volatility import is_entry_fresh
from polyweb.services.scrapecreators_cache import is_confirmed_upstream_hit
from polyweb.services.usage_cost import usage_cost

type CacheOperation = Literal["search", "fetch"]
type PricingProfileLookup = Callable[[str, LimitOperation, AuthMode], CRDPriceProfile | None]
type _Prof = CRDPriceProfile | PricingProfileLookup | None
type _Resp = _SResp | ct.FetchResponse
type SearchUpstreamFn = Callable[[], Awaitable[ct.SearchResponse]]
type FetchUpstreamFn = Callable[[], Awaitable[ct.FetchResponse]]
type _LookupFn[RespT] = Callable[[], Awaitable[tuple[RespT, HitMeta] | None]]
type _Batcher = CacheTelemetryBatcher | None
type _Obs = ObservabilityRuntime
type _Pol = cm.EffectiveCachePolicy
type _SResp = ct.SearchResponse
type _MC = MissContext | None
type _Out[RespT] = FlightOutcome[RespT] | None
type _Deps = tuple[SingleFlightCoalescer | None, _Batcher, _Obs]

_LOGGER = logging.getLogger(__name__)
_ZERO: Final = Decimal("0")
_MAX_MS_F: Final = math.nextafter(float(1 << 63), 0.0)
_NON_HIT_TIERS: Final = frozenset({CacheHitTier.MISS, CacheHitTier.BYPASS})
_L2_TIERS: Final = frozenset({CacheHitTier.SEMANTIC, CacheHitTier.BM25, CacheHitTier.HYBRID})
_OP_HT: Final = {
    "search": _L2_TIERS | {CacheHitTier.EXACT},
    "fetch": frozenset({CacheHitTier.URL, CacheHitTier.UPSTREAM}),
}
_USAGE_OPS: Final = {"search": ct.UsageOperation.SEARCH, "fetch": ct.UsageOperation.FETCH}


class CacheOnlyMissError(Exception):
    category: Final[str] = "cache_only_miss"

    def __init__(
        self,
        operation: CacheOperation,
        reason: str = "cache_miss",
        cache_mode: CacheMode = CacheMode.CACHED,
        *,
        tier: CacheHitTier | None = None,
    ) -> None:
        if operation not in _USAGE_OPS or not (cleaned := reason.strip()):
            raise ValueError(f"invalid cache-only miss: operation={operation!r}, reason={reason!r}")
        resolved_tier = (
            CacheHitTier(tier)
            if tier is not None
            else (CacheHitTier.MISS if cleaned == "cache_miss" else CacheHitTier.BYPASS)
        )
        if resolved_tier not in _NON_HIT_TIERS:
            raise ValueError(f"invalid cache-only miss tier: {resolved_tier!r}")
        self.operation, self.reason = operation, cleaned
        self.cache_mode, self.tier = CacheMode(cache_mode), resolved_tier
        super().__init__(f"Cache-only {operation} miss ({self.cache_mode.value}: {cleaned})")


@dataclass(frozen=True, slots=True)
class SemanticLookupHit:
    entry: ExactCacheEntry
    response: _SResp
    similarity: float
    model_inference_ms: float | None = None
    tier: CacheHitTier = CacheHitTier.SEMANTIC

    def __post_init__(self) -> None:
        if CacheHitTier(self.tier) not in _L2_TIERS:
            raise ValueError(f"invalid semantic hit tier: {self.tier!r}")


@runtime_checkable
class SemanticEngineHook(Protocol):
    async def lookup_semantic(
        self, ctx: CallContext, request: SearchRequest, context_hash: str
    ) -> SemanticLookupHit | None: ...
    def schedule_index(self, entry: ExactCacheEntry, resp: _SResp, policy: _Pol) -> None: ...
    def schedule_invalidate(self, keys: Sequence[str], policy: _Pol | None = None) -> None: ...
    async def aclose(self) -> None: ...


@dataclass(frozen=True, slots=True)
class CallContext:
    operation: CacheOperation
    policy: _Pol
    decision: cm.CachePolicyDecision
    account_id: UUID
    attribution: om.ExecutionAttribution
    started_monotonic: float
    now: datetime
    query_preview: str | None = None

    @property
    def project_id(self) -> UUID:
        return self.attribution.project_id

    @property
    def lookup_timeout_s(self) -> float:
        return max(0.001, self.policy.lookup_timeout_ms / 1000.0)

    @property
    def should_replace(self) -> bool:
        return self.decision.allow_write and not self.decision.allow_read


@dataclass(frozen=True, slots=True)
class FlightOutcome[RespT]:
    response: RespT
    classification: cm.ClassificationResult | None
    cached_at_store: bool
    upstream_ms: float
    cost_usd: Decimal | None = None
    upstream_hit: bool = False
    upstream_cached_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class HitMeta:
    entry_id: str
    tier: CacheHitTier
    category: cm.CacheVolatilityTier
    stored_at: datetime
    ttl_seconds: int
    original_provider: str
    similarity: float | None = None
    model_inference_ms: float | None = None
    lookup_ms: float = 0.0
    savings_usd: Decimal | None = None
    touch_kind: Literal["exact", "document"] | None = None
    origin: CacheOrigin = CacheOrigin.LOCAL


@dataclass(frozen=True, slots=True)
class MissContext:
    provider: str | None = None
    model_inference_ms: float = 0.0


class _FinishMissFn[RespT](Protocol):
    def __call__(self, outcome: FlightOutcome[RespT], *, is_follower: bool) -> RespT: ...


@dataclass(frozen=True, slots=True)
class OpHooks[RespT]:
    lookup: _LookupFn[RespT]
    run_upstream: Callable[[], Awaitable[FlightOutcome[RespT]]]
    finish_hit: Callable[[tuple[RespT, HitMeta]], RespT]
    finish_miss: _FinishMissFn[RespT]
    flight_key: Callable[[], str]
    miss_context: Callable[[FlightOutcome[RespT] | None], MissContext]
    prepare_lookup: Callable[[], Awaitable[None]] | None = None
    current_context: Callable[[], CallContext] | None = None


def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _opt_nonneg_dec(v: Decimal | None) -> Decimal | None:
    return None if v is None or not v.is_finite() or v < 0 else (_ZERO if v == 0 else v)


def _nonneg_dec(value: Decimal | None) -> Decimal:
    return value if value is not None and value.is_finite() and value > 0 else _ZERO


def _nonneg_ms(value: float | None) -> float:
    if value is None or isinstance(value, bool) or not math.isfinite(value) or value <= 0.0:
        return 0.0
    return min(_MAX_MS_F, round(float(value), 3))


def _clean(value: str | None, limit: int | None = None) -> str | None:
    return (s[:limit] if limit is not None else s) if value and (s := value.strip()) else None


def _fresh(e: ExactCacheEntry | DocumentCacheEntry, age: int | None, now: datetime) -> bool:
    return is_entry_fresh(
        created_at=e.created_at, expires_at=e.expires_at, now=now, caller_max_age_seconds=age
    )


def _event_auth_mode(event: ct.UsageEvent, response: _SResp | ct.FetchResponse) -> AuthMode:
    m, pm, kl = event.metadata, response.provider_metadata or {}, AuthMode.KEYLESS.value
    vals = (m.get("auth_mode"), m.get("access_tier"), m.get("mode"), pm.get("access_tier"))
    return AuthMode.KEYLESS if kl in vals else AuthMode.KEYED


def _pick_profile(p: str, op: str, m: AuthMode, prof: _Prof) -> CRDPriceProfile | None:
    if not callable(prof):
        return prof
    got = prof(p, LimitOperation(op), m) if op in LimitOperation else None
    return got if isinstance(got, CRDPriceProfile) else None


def _usage_event_cost_usd(
    ev: ct.UsageEvent | None, resp: _Resp, prof: _Prof = None
) -> Decimal | None:
    agg = ct.AGGREGATED_PROVIDER
    if ev is None or (ev.provider == agg and ev.unit_kind is None and ev.cost_usd is None):
        return None
    mode, c = _event_auth_mode(ev, resp), ev.cost_usd
    if c is not None and not isinstance(prof, CRDPriceProfile):
        return None if mode is AuthMode.KEYLESS and c > 0 else _opt_nonneg_dec(c)
    if ev.status is ct.UsageStatus.FAILURE and ev.units == 0:
        return None
    cp = _pick_profile(ev.provider, ev.operation.value, mode, prof)
    priced = usage_cost(ev, auth_mode=mode, conversion_profile=cp)
    return None if priced is None else _opt_nonneg_dec(priced.usd)


def _waterfall_cost_usd(resp: _Resp, prof: _Prof = None) -> tuple[bool, Decimal | None]:
    if not (wf := resp.waterfall):
        return False, None
    billable = [w for w in wf if w.is_billable_attempt]
    if not billable:
        return True, None
    ov = isinstance(prof, CRDPriceProfile)
    priced = [
        c
        for w in billable
        if (
            c := _opt_nonneg_dec(w.cost_usd)
            if w.cost_usd is not None and (not ov or w.usage is None)
            else _usage_event_cost_usd(w.usage, resp, prof)
        )
        is not None
    ]
    if not priced:
        f, n = billable[0], len(billable)
        bare = n == 1 and f.status == "success" and f.usage is None and f.cost_usd is None
        return (False, None) if bare and resp.usage is not None else (True, None)
    total = sum(priced, _ZERO)
    return True, (None if total == 0 and len(priced) < len(billable) else total or _ZERO)


def estimate_response_cost_usd(
    response: _SResp | ct.FetchResponse,
    *,
    conversion_profile: CRDPriceProfile | None = None,
    pricing_profile: PricingProfileLookup | None = None,
) -> Decimal | None:
    prof: _Prof = conversion_profile if conversion_profile is not None else pricing_profile
    try:
        if isinstance(response, ct.FetchResponse) and is_confirmed_upstream_hit(
            response.upstream_cache
        ):
            obs = response.upstream_cache
            if obs is None or not (live_credits := obs.estimated_live_credits):
                return None
            synth = ct.UsageEvent(
                provider=response.provider,
                operation=ct.UsageOperation.FETCH,
                units=Decimal(live_credits),
                unit_kind=ct.UnitKind.CREDIT,
                observed_at=datetime.now(UTC),
            )
            cp = _pick_profile(response.provider, "fetch", AuthMode.KEYED, prof)
            priced = usage_cost(synth, auth_mode=AuthMode.KEYED, conversion_profile=cp)
            return None if priced is None else _opt_nonneg_dec(priced.usd)
        handled, wf_cost = _waterfall_cost_usd(response, prof)
        return wf_cost if handled else _usage_event_cost_usd(response.usage, response, prof)
    except Exception:
        _LOGGER.warning("cache.estimate_cost_failed; pricing unavailable", exc_info=True)
        return None


def extract_fetch_etag(response: ct.FetchResponse) -> str | None:
    for mapping in (response.document.metadata, response.provider_metadata):
        for key, raw in (mapping or {}).items():
            if key.lower() == "etag" and isinstance(raw, str) and (cleaned := raw.strip()):
                return str(cleaned)
    return None


def _canonical_etag(raw: str) -> str | None:
    token = raw.strip()
    weak = token[:2] in ("W/", "w/")
    body = token[2:] if weak else token
    if len(body) >= 2 and body[0] == body[-1] == '"':
        return None if '"' in (inner := body[1:-1]) else inner
    return None if weak or '"' in body or not body else body


def _split_etags(header: str) -> list[str]:
    parts, start, quoted = [], 0, False
    for idx, ch in enumerate(header):
        if ch == '"':
            quoted = not quoted
        elif ch == "," and not quoted:
            parts.append(header[start:idx])
            start = idx + 1
    return [] if quoted else [*parts, header[start:]]


def etag_mismatch(request: FetchRequest, cached_etag: str | None) -> bool:
    tf = request.provider_options.tinyfish if request.provider_options else None
    if (req := _clean(tf.if_none_match if tf else None)) is None:
        return False
    if (cached := _canonical_etag(cached_etag or "")) is None:
        return True
    return req != "*" and cached not in {_canonical_etag(p) for p in _split_etags(req)}


def exact_entry_satisfies(
    entry: ExactCacheEntry, request: SearchRequest, *, max_age_seconds: int | None, now: datetime
) -> bool:
    return entry.cached_limit >= request.limit and _fresh(entry, max_age_seconds, now)


def document_entry_satisfies(
    entry: DocumentCacheEntry, request: FetchRequest, *, max_age_seconds: int | None, now: datetime
) -> bool:
    e_max, r_max = entry.max_chars, request.max_chars
    wide = e_max is None or (r_max is not None and e_max >= r_max)
    return wide and not etag_mismatch(request, entry.etag) and _fresh(entry, max_age_seconds, now)


def flight_key(
    write_scope: str, cache_key: str, bound: int | None = None, *, project_id: UUID | None = None
) -> str:
    if (scope := _clean(write_scope)) is None or (key := _clean(cache_key)) is None:
        raise ValueError("write_scope and cache_key must be non-empty strings")
    if bound is not None:
        if isinstance(bound, bool) or not isinstance(bound, int):
            raise TypeError("bound must be a positive integer")
        if bound < 1:
            raise ValueError("bound must be >= 1")
    proj = str(project_id) if project_id is not None else None
    return json.dumps([scope, proj, key, bound], separators=(",", ":"))


def build_hit_usage(
    ctx: CallContext, meta: HitMeta, *, trace_id: str | None = None, coalesced: bool = False
) -> UsageBatchEntry:
    tier, prov = CacheHitTier(meta.tier), _clean(meta.original_provider)
    if tier not in _OP_HT.get(ctx.operation, frozenset()) or prov is None:
        raise ValueError(f"invalid hit usage: {ctx.operation!r}/{tier!r}/{prov!r}")
    now, ms = _as_utc(ctx.now), _nonneg_ms(meta.lookup_ms)
    savings = _opt_nonneg_dec(meta.savings_usd)
    cost = ct.UsageCost(usd=_ZERO, source=ct.CostSource.ESTIMATED)
    ev = ct.UsageEvent(
        provider=prov,
        operation=_USAGE_OPS[ctx.operation],
        units=_ZERO,
        unit_kind=ct.UnitKind.FREE,
        display_unit="free",
        cost_usd=cost.usd,
        cost_source=cost.source,
        observed_at=now,
        request_id=trace_id,
        latency_ms=(1 << 63) - 1 if ms >= _MAX_MS_F else round(ms),
        metadata={
            "cached": True,
            "cache_hit_tier": tier.value,
            "cache_origin": CacheOrigin(meta.origin).value,
            "cache_age_seconds": cm.compute_age_seconds(_as_utc(meta.stored_at), now),
            "cache_category": cm.CacheVolatilityTier(meta.category).value,
            **({"estimated_savings_usd": str(savings)} if savings is not None else {}),
            **({"coalesced": True} if coalesced else {}),
        },
    )
    return UsageBatchEntry(event=ev, attribution=ctx.attribution, trace_id=trace_id, cost=cost)


def build_cache_event(
    ctx: CallContext,
    tier: CacheHitTier,
    *,
    provider: str | None = None,
    origin: CacheOrigin | None = None,
    bypass_reason: str | None = None,
    category: cm.CacheVolatilityTier | None = None,
    lookup_ms: float = 0.0,
    model_inference_ms: float | None = 0.0,
    upstream_ms: float | None = None,
    estimated_savings_usd: Decimal | None = None,
    query_preview: str | None = None,
) -> cm.CacheEventRecord:
    allowed, resolved = _OP_HT.get(ctx.operation, frozenset()), CacheHitTier(tier)
    if resolved not in (allowed | _NON_HIT_TIERS):
        raise ValueError(f"invalid cache event tier {resolved!r} for {ctx.operation!r}")
    is_hit, bp = (h := resolved in allowed), None if h else _clean(bypass_reason)
    resolved_origin = (
        (
            CacheOrigin(origin)
            if origin is not None
            else (CacheOrigin.UPSTREAM if resolved is CacheHitTier.UPSTREAM else CacheOrigin.LOCAL)
        )
        if is_hit
        else None
    )
    resolved_provider = _clean(provider)
    raw_prev = ctx.query_preview if query_preview is None else query_preview
    prev = None if resolved is CacheHitTier.BYPASS or bp else _clean(raw_prev, 160)
    return cm.CacheEventRecord(
        project_id=ctx.project_id,
        account_id=ctx.account_id,
        operation=ctx.operation,
        provider=resolved_provider,
        tier=resolved,
        hit=is_hit,
        origin=resolved_origin,
        bypass_reason=bp,
        category=cm.CacheVolatilityTier(category) if category is not None else None,
        lookup_ms=_nonneg_ms(lookup_ms),
        model_inference_ms=_nonneg_ms(model_inference_ms),
        upstream_ms=None if upstream_ms is None else _nonneg_ms(upstream_ms),
        estimated_savings_usd=_opt_nonneg_dec(estimated_savings_usd) if is_hit else _ZERO,
        query_preview=prev,
        observed_at=_as_utc(ctx.now),
    )


def emit_telemetry(
    telemetry: _Batcher,
    *,
    event: cm.CacheEventRecord | None = None,
    usage_entry: UsageBatchEntry | None = None,
    touch: tuple[Literal["exact", "document"], str, datetime] | None = None,
) -> None:
    if telemetry is None:
        return
    t, calls = telemetry, []
    if touch is not None:
        fn = t.record_exact_touch if touch[0] == "exact" else t.record_document_touch
        calls.append(("touch", lambda: fn(touch[1], _as_utc(touch[2]))))
    if event is not None:
        calls.append(("event", lambda: t.record_event(event)))
    if usage_entry is not None:
        calls.append(("usage", lambda: t.record_usage(usage_entry)))
    for kind, call in calls:
        try:
            call()
        except Exception:
            _LOGGER.warning("cache.telemetry_%s_failed; failing open", kind, exc_info=True)


def _emit_non_hit[T](
    c: CallContext, t: CacheHitTier, tel: _Batcher, mc: _MC, out: _Out[T], ms: float, bp: str | None
) -> None:
    if tel is None:
        return
    try:
        m = mc or MissContext()
        cat = out.classification.category if out and out.classification else c.decision.category
        ev = build_cache_event(
            c,
            t,
            provider=m.provider,
            bypass_reason=bp,
            category=cat,
            lookup_ms=ms,
            model_inference_ms=m.model_inference_ms,
            upstream_ms=out.upstream_ms if out else None,
        )
        emit_telemetry(tel, event=ev)
    except Exception:
        _LOGGER.warning("cache.telemetry_non_hit_failed; failing open", exc_info=True)


def raise_cache_only_miss(
    ctx: CallContext,
    reason: str,
    tier: CacheHitTier,
    telemetry: _Batcher = None,
    *,
    lookup_ms: float = 0.0,
    miss: MissContext | None = None,
) -> NoReturn:
    if (resolved := CacheHitTier(tier)) not in _NON_HIT_TIERS:
        raise ValueError(f"cache-only miss requires miss or bypass tier, got {resolved!r}")
    err = CacheOnlyMissError(
        ctx.operation, reason, cache_mode=ctx.decision.cache_mode, tier=resolved
    )
    bypass = err.reason if resolved is CacheHitTier.BYPASS else None
    _emit_non_hit(ctx, resolved, telemetry, miss, None, lookup_ms, bypass)
    raise err


async def guarded_lookup[RespT](
    ctx: CallContext,
    lookup_fn: _LookupFn[RespT],
    *,
    observability: _Obs | None = None,
    prepare_fn: Callable[[], Awaitable[None]] | None = None,
    current_ctx: Callable[[], CallContext] | None = None,
) -> tuple[RespT, HitMeta] | None:
    """Run optional fail-closed prep then ``lookup_fn`` inside ``CACHE_LOOKUP``."""
    obs, ta = observability or current_observability(), om.TraceAttribute
    with obs.span(om.TraceSpanName.CACHE_LOOKUP, attributes={ta.OPERATION: ctx.operation}) as span:
        if prepare_fn is not None:
            await prepare_fn()
            if current_ctx is not None:
                ctx = current_ctx()
        if not ctx.decision.allow_read:
            span.set_attributes({ta.CACHE_HIT_TIER: CacheHitTier.BYPASS.value})
            return None
        t0 = time.perf_counter()
        try:
            hit = await asyncio.wait_for(lookup_fn(), timeout=ctx.lookup_timeout_s)
        except Exception as exc:
            timed_out = isinstance(exc, TimeoutError)
            span.record_exception(exc)
            kind, msg = ("timeout" if timed_out else "failed"), "cache.%s_lookup_%s; failing open"
            _LOGGER.warning(msg, ctx.operation, kind, exc_info=not timed_out)
            hit = None
        if hit is None:
            span.set_attributes({ta.CACHE_HIT_TIER: CacheHitTier.MISS.value})
            return None
        meta, stored = hit[1], _as_utc(hit[1].stored_at)
        if _nonneg_ms(meta.lookup_ms) == 0.0:
            meta = replace(meta, lookup_ms=_nonneg_ms((time.perf_counter() - t0) * 1000))
        savings = _opt_nonneg_dec(meta.savings_usd)
        attrs = {
            ta.CACHE_HIT_TIER: meta.tier.value,
            ta.CACHE_ORIGIN: CacheOrigin(meta.origin).value,
            ta.CACHE_CATEGORY: meta.category.value,
            ta.CACHE_CACHED_AT: stored.isoformat(),
            ta.CACHE_AGE_SECONDS: cm.compute_age_seconds(stored, _as_utc(ctx.now)),
            **({ta.CACHE_SAVINGS_USD: str(savings)} if savings is not None else {}),
            **({ta.CACHE_SIMILARITY: meta.similarity} if meta.similarity is not None else {}),
        }
        span.set_attributes(attrs)
        return (hit[0], meta)


def _emit_hit(ctx: CallContext, m: HitMeta, d: _Deps, *, coalesced: bool = False) -> None:
    if (tel := d[1]) is None:
        return
    try:
        ev = build_cache_event(
            ctx,
            m.tier,
            provider=m.original_provider,
            origin=m.origin,
            category=m.category,
            lookup_ms=m.lookup_ms,
            model_inference_ms=m.model_inference_ms,
            estimated_savings_usd=m.savings_usd,
        )
        um = m if _clean(m.original_provider) else replace(m, original_provider="cache")
        usage = build_hit_usage(ctx, um, trace_id=d[2].current_trace_id(), coalesced=coalesced)
        touch = (m.touch_kind, e, ctx.now) if m.touch_kind and (e := _clean(m.entry_id)) else None
        emit_telemetry(tel, event=ev, usage_entry=usage, touch=touch)
    except Exception:
        _LOGGER.warning("cache.telemetry_hit_failed; failing open", exc_info=True)


def _emit_upstream_hit[T](
    c: CallContext, out: FlightOutcome[T], mc: _MC, tel: _Batcher, ms: float
) -> None:
    if tel is None:
        return
    try:
        m = mc or MissContext()
        cat = out.classification.category if out.classification else c.decision.category
        ev = build_cache_event(
            c,
            CacheHitTier.UPSTREAM,
            provider=m.provider,
            origin=CacheOrigin.UPSTREAM,
            category=cat,
            lookup_ms=ms,
            model_inference_ms=m.model_inference_ms,
            upstream_ms=out.upstream_ms,
            estimated_savings_usd=out.cost_usd,
        )
        emit_telemetry(tel, event=ev)
    except Exception:
        _LOGGER.warning("cache.telemetry_upstream_hit_failed; failing open", exc_info=True)


async def _handle_bypass[RespT](ctx: CallContext, hooks: OpHooks[RespT], tel: _Batcher) -> RespT:
    dec = ctx.decision
    live = "cache_mode_live" if dec.cache_mode is CacheMode.LIVE else None
    reason = _clean(dec.bypass_reason) or live
    if not dec.allow_upstream:
        mc = hooks.miss_context(None)
        raise_cache_only_miss(ctx, reason or "cache_bypass", CacheHitTier.BYPASS, tel, miss=mc)
    out = await hooks.run_upstream()
    if out.upstream_hit:
        _emit_upstream_hit(ctx, out, hooks.miss_context(out), tel, 0.0)
    else:
        tier = CacheHitTier.BYPASS if reason else CacheHitTier.MISS
        _emit_non_hit(ctx, tier, tel, hooks.miss_context(out), out, 0.0, reason)
    return hooks.finish_miss(out, is_follower=False)


async def _run_miss[RespT](c: CallContext, hooks: OpHooks[RespT], d: _Deps, ms: float) -> RespT:
    coalescer, tel, bp = d[0], d[1], c.decision.bypass_reason

    async def _flight() -> FlightOutcome[RespT]:
        out = await hooks.run_upstream()
        if out.upstream_hit:
            _emit_upstream_hit(c, out, hooks.miss_context(out), tel, ms)
        else:
            _emit_non_hit(c, CacheHitTier.MISS, tel, hooks.miss_context(out), out, ms, bp)
        return out

    if coalescer is not None and c.decision.allow_write:
        k = json.dumps([c.operation, str(c.project_id), hooks.flight_key()], separators=(",", ":"))
        o, is_f = await coalescer.do(k, _flight)
    else:
        o, is_f = await _flight(), False
    if is_f:
        mc = hooks.miss_context(o)
        if o.cached_at_store:
            cls, dec, prov = o.classification, c.decision, _clean(mc.provider) or "cache"
            origin = CacheOrigin.UPSTREAM if o.upstream_hit else CacheOrigin.LOCAL
            t = CacheHitTier.EXACT if c.operation == "search" else CacheHitTier.URL
            stored_at = o.upstream_cached_at if (o.upstream_hit and o.upstream_cached_at) else c.now
            cat = cls.category if cls else dec.category
            ttl = cls.recommended_ttl_seconds if cls else dec.effective_ttl_seconds
            m = HitMeta(
                "",
                t,
                cat,
                stored_at,
                ttl,
                prov,
                None,
                mc.model_inference_ms,
                ms,
                o.cost_usd,
                origin=origin,
            )
            _emit_hit(c, m, d, coalesced=True)
        else:
            _emit_non_hit(c, CacheHitTier.MISS, tel, mc, o, ms, bp)
    return hooks.finish_miss(o, is_follower=is_f)


async def orchestrate_cached_call[RespT](
    ctx: CallContext,
    hooks: OpHooks[RespT],
    *,
    coalescer: SingleFlightCoalescer | None = None,
    telemetry: _Batcher = None,
    observability: _Obs | None = None,
) -> RespT:
    """Coordinate policy gates, fail-open lookup, SingleFlight miss, and telemetry."""
    obs, dec, tel = observability or current_observability(), ctx.decision, telemetry
    if not dec.allow_read:
        return await _handle_bypass(ctx, hooks, tel)
    t0 = time.perf_counter()
    hit = await guarded_lookup(
        ctx,
        hooks.lookup,
        observability=obs,
        prepare_fn=hooks.prepare_lookup,
        current_ctx=hooks.current_context,
    )
    if hooks.current_context is not None:
        ctx = hooks.current_context()
        dec = ctx.decision
    if not dec.allow_read:
        return await _handle_bypass(ctx, hooks, tel)
    if hit is not None:
        _emit_hit(ctx, hit[1], (coalescer, tel, obs))
        return hooks.finish_hit(hit)
    ms = (time.perf_counter() - t0) * 1000.0
    if not dec.allow_upstream:
        mc = hooks.miss_context(None)
        raise_cache_only_miss(ctx, "cache_miss", CacheHitTier.MISS, tel, lookup_ms=ms, miss=mc)
    return await _run_miss(ctx, hooks, (coalescer, tel, obs), ms)
