"""Shared cache orchestration runtime: contracts, pure helpers, and SingleFlight/OTel core."""

from __future__ import annotations

import asyncio
import logging
import math
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from decimal import Decimal
from typing import Final, Literal, NoReturn, Protocol, runtime_checkable
from uuid import UUID

from polyweb.infrastructure import observability as obs_mod
from polyweb.infrastructure.singleflight import SingleFlightCoalescer
from polyweb.models import cache as cm
from polyweb.models import contracts as ct
from polyweb.models.cache import CacheHitTier, CacheMode, DocumentCacheEntry, ExactCacheEntry
from polyweb.models.contracts import FetchRequest, SearchRequest
from polyweb.models.observability import ExecutionAttribution, TraceSpanName
from polyweb.models.observability import TraceAttribute as TA
from polyweb.models.provider_limits import AuthMode
from polyweb.persistence.storage import UsageBatchEntry
from polyweb.services.cache_telemetry import CacheTelemetryBatcher
from polyweb.services.cache_volatility import is_entry_fresh
from polyweb.services.usage_cost import usage_cost

_LOGGER = logging.getLogger(__name__)
_ZERO: Final = Decimal("0")
_HIT_TIERS: Final = frozenset(CacheHitTier) - {CacheHitTier.MISS, CacheHitTier.BYPASS}
_USAGE_OPS: Final = {"search": ct.UsageOperation.SEARCH, "fetch": ct.UsageOperation.FETCH}

type CacheOperation = Literal["search", "fetch"]
type SearchUpstreamFn = Callable[[], Awaitable[ct.SearchResponse]]
type FetchUpstreamFn = Callable[[], Awaitable[ct.FetchResponse]]
type _LookupFn[RespT] = Callable[[], Awaitable[tuple[RespT, HitMeta] | None]]
type _Batcher = CacheTelemetryBatcher | None
type _Obs = obs_mod.ObservabilityRuntime
type _Pol = cm.EffectiveCachePolicy
type _SResp = ct.SearchResponse
type _Deps = tuple[SingleFlightCoalescer | None, _Batcher, _Obs]


class CacheOnlyMissError(Exception):
    """Raised when ``cache_mode='cached'`` cannot satisfy a request from cache."""

    def __init__(
        self,
        operation: CacheOperation,
        reason: str = "cache_miss",
        cache_mode: CacheMode = CacheMode.CACHED,
    ) -> None:
        if operation not in _USAGE_OPS or not (cleaned := reason.strip()):
            raise ValueError(f"invalid cache-only miss: operation={operation!r}, reason={reason!r}")
        self.operation, self.reason, self.cache_mode = operation, cleaned, CacheMode(cache_mode)
        super().__init__(f"Cache-only {operation} miss ({self.cache_mode.value}: {cleaned})")


@dataclass(frozen=True, slots=True)
class SemanticLookupHit:
    entry: ExactCacheEntry
    response: _SResp
    similarity: float
    model_inference_ms: float | None = None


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
    attribution: ExecutionAttribution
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
    cost_usd: Decimal = _ZERO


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
    savings_usd: Decimal = _ZERO
    touch_kind: Literal["exact", "document"] | None = None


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


def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _nonneg_dec(value: Decimal | None) -> Decimal:
    return value if value is not None and value.is_finite() and value >= 0 else _ZERO


def _nonneg_ms(value: float | None) -> float:
    return round(value, 3) if value is not None and math.isfinite(value) and value > 0 else 0.0


def _clean(value: str | None, limit: int | None = None) -> str | None:
    cleaned = value.strip() if value else ""
    return (cleaned[:limit] if limit is not None else cleaned) if cleaned else None


def _fresh(e: ExactCacheEntry | DocumentCacheEntry, age: int | None, now: datetime) -> bool:
    return is_entry_fresh(
        created_at=e.created_at, expires_at=e.expires_at, now=now, caller_max_age_seconds=age
    )


def estimate_response_cost_usd(response: _SResp | ct.FetchResponse) -> Decimal:
    """Return finite non-negative estimated USD cost for ``response`` (``0`` if unknown)."""
    priced = usage_cost(response.usage, auth_mode=AuthMode.KEYED) if response.usage else None
    return _nonneg_dec(priced.usd if priced is not None else None)


def extract_fetch_etag(response: ct.FetchResponse) -> str | None:
    """Extract a non-empty ETag value from fetch document or provider metadata."""
    for mapping in (response.document.metadata, response.provider_metadata):
        for key in ("etag", "ETag"):
            raw: object = mapping.get(key) if mapping else None
            if isinstance(raw, str) and (cleaned := raw.strip()):
                return cleaned
    return None


def _canonical_etag(raw: str) -> str:
    token = raw.strip().removeprefix("W/").removeprefix("w/").strip()
    return token[1:-1] if len(token) >= 2 and token[0] == '"' and token[-1] == '"' else token


def etag_mismatch(request: FetchRequest, cached_etag: str | None) -> bool:
    """Return whether caller ``If-None-Match`` fails weak ETag comparison."""
    tf = request.provider_options.tinyfish if request.provider_options else None
    if (req := _clean(tf.if_none_match if tf else None)) is None:
        return False
    if (cached := _clean(cached_etag)) is None:
        return True
    return _canonical_etag(cached) not in [_canonical_etag(p) for p in req.split(",") if p.strip()]


def exact_entry_satisfies(
    entry: ExactCacheEntry, request: SearchRequest, *, max_age_seconds: int | None, now: datetime
) -> bool:
    """Return whether L1 ``entry`` is fresh and wide enough to satisfy ``request``."""
    return entry.cached_limit >= request.limit and _fresh(entry, max_age_seconds, now)


def document_entry_satisfies(
    entry: DocumentCacheEntry, request: FetchRequest, *, max_age_seconds: int | None, now: datetime
) -> bool:
    """Return whether L3 ``entry`` is fresh, wide enough, and ETag-compatible."""
    e_max, r_max = entry.max_chars, request.max_chars
    wide = e_max is None or (r_max is not None and e_max >= r_max)
    return wide and not etag_mismatch(request, entry.etag) and _fresh(entry, max_age_seconds, now)


def flight_key(
    write_scope: str, cache_key: str, bound: int | None = None, *, project_id: UUID | None = None
) -> str:
    """Build a deterministic SingleFlight key incorporating width ``bound`` and optional project."""
    if (scope := _clean(write_scope)) is None or (key := _clean(cache_key)) is None:
        raise ValueError("write_scope and cache_key must be non-empty strings")
    width = "unbounded" if bound is None else str(bound)
    return f"{scope}|{project_id}|{key}|{width}" if project_id else f"{scope}|{key}|{width}"


def build_hit_usage(
    ctx: CallContext, meta: HitMeta, *, trace_id: str | None = None, coalesced: bool = False
) -> UsageBatchEntry:
    """Build a zero-unit cached-hit ``UsageBatchEntry`` for batched ledger persistence."""
    tier, provider = CacheHitTier(meta.tier), _clean(meta.original_provider)
    if tier not in _HIT_TIERS or provider is None:
        raise ValueError(f"invalid hit usage: tier={tier!r}, provider={meta.original_provider!r}")
    now_utc = _as_utc(ctx.now)
    ev = ct.UsageEvent(
        provider=provider,
        operation=_USAGE_OPS[ctx.operation],
        units=_ZERO,
        unit_kind=ct.UnitKind.FREE,
        display_unit="free",
        observed_at=now_utc,
        latency_ms=round(_nonneg_ms(meta.lookup_ms)),
        metadata={
            "cached": True,
            "cache_hit_tier": tier.value,
            "cache_age_seconds": cm.compute_age_seconds(_as_utc(meta.stored_at), now_utc),
            "cache_category": cm.CacheVolatilityTier(meta.category).value,
            "estimated_savings_usd": str(_nonneg_dec(meta.savings_usd)),
            **({"coalesced": True} if coalesced else {}),
        },
    )
    cost = ct.UsageCost(usd=_ZERO, source=ct.CostSource.ESTIMATED)
    return UsageBatchEntry(event=ev, attribution=ctx.attribution, trace_id=trace_id, cost=cost)


def build_cache_event(
    ctx: CallContext,
    tier: CacheHitTier,
    *,
    provider: str | None = None,
    bypass_reason: str | None = None,
    category: cm.CacheVolatilityTier | None = None,
    lookup_ms: float = 0.0,
    model_inference_ms: float | None = 0.0,
    upstream_ms: float | None = None,
    estimated_savings_usd: Decimal | None = None,
    query_preview: str | None = None,
) -> cm.CacheEventRecord:
    """Build a ``CacheEventRecord`` matching ``sqlite_metrics.py`` invariants."""
    is_hit = (resolved := CacheHitTier(tier)) in _HIT_TIERS
    return cm.CacheEventRecord(
        project_id=ctx.project_id,
        account_id=ctx.account_id,
        operation=ctx.operation,
        provider=_clean(provider),
        tier=resolved,
        hit=is_hit,
        bypass_reason=None if is_hit else _clean(bypass_reason),
        category=cm.CacheVolatilityTier(category) if category is not None else None,
        lookup_ms=_nonneg_ms(lookup_ms),
        model_inference_ms=_nonneg_ms(model_inference_ms),
        upstream_ms=None if upstream_ms is None else _nonneg_ms(upstream_ms),
        estimated_savings_usd=_nonneg_dec(estimated_savings_usd) if is_hit else _ZERO,
        query_preview=_clean(ctx.query_preview if query_preview is None else query_preview, 160),
        observed_at=_as_utc(ctx.now),
    )


def emit_telemetry(
    telemetry: _Batcher,
    *,
    event: cm.CacheEventRecord | None = None,
    usage_entry: UsageBatchEntry | None = None,
    touch: tuple[Literal["exact", "document"], str, datetime] | None = None,
) -> None:
    """Enqueue optional coalesced touch, cache event, and zero-unit usage."""
    if telemetry is None:
        return
    if touch is not None:
        t = telemetry
        fn = t.record_exact_touch if touch[0] == "exact" else t.record_document_touch
        fn(touch[1], _as_utc(touch[2]))
    if event is not None:
        telemetry.record_event(event)
    if usage_entry is not None:
        telemetry.record_usage(usage_entry)


def _emit_non_hit[RespT](
    ctx: CallContext,
    tier: CacheHitTier,
    tel: _Batcher,
    miss: MissContext | None = None,
    out: FlightOutcome[RespT] | None = None,
    ms: float = 0.0,
    bypass: str | None = None,
) -> None:
    mc = miss or MissContext()
    cat = out.classification.category if out and out.classification else ctx.decision.category
    ev = build_cache_event(
        ctx,
        tier,
        provider=mc.provider,
        bypass_reason=bypass,
        category=cat,
        lookup_ms=ms,
        model_inference_ms=mc.model_inference_ms,
        upstream_ms=out.upstream_ms if out else None,
    )
    emit_telemetry(tel, event=ev)


def raise_cache_only_miss(
    ctx: CallContext,
    reason: str,
    tier: CacheHitTier,
    telemetry: _Batcher = None,
    *,
    lookup_ms: float = 0.0,
    miss: MissContext | None = None,
) -> NoReturn:
    """Emit a cache-only miss or bypass event and raise :class:`CacheOnlyMissError`."""
    bypass = reason if tier is CacheHitTier.BYPASS else None
    _emit_non_hit(ctx, tier, telemetry, miss, None, lookup_ms, bypass)
    raise CacheOnlyMissError(ctx.operation, reason, cache_mode=ctx.decision.cache_mode)


def _annotate_span(span: obs_mod.SpanHandle, meta: HitMeta | None, now: datetime) -> None:
    if meta is None:
        span.set_attributes({TA.CACHE_HIT_TIER: CacheHitTier.MISS.value})
        return
    stored = _as_utc(meta.stored_at)
    span.set_attributes(
        {
            TA.CACHE_HIT_TIER: meta.tier.value,
            TA.CACHE_CATEGORY: meta.category.value,
            TA.CACHE_CACHED_AT: stored.isoformat(),
            TA.CACHE_AGE_SECONDS: cm.compute_age_seconds(stored, _as_utc(now)),
            TA.CACHE_SAVINGS_USD: str(_nonneg_dec(meta.savings_usd)),
            **({TA.CACHE_SIMILARITY: meta.similarity} if meta.similarity is not None else {}),
        }
    )


async def guarded_lookup[RespT](
    ctx: CallContext, lookup_fn: _LookupFn[RespT], *, observability: _Obs | None = None
) -> tuple[RespT, HitMeta] | None:
    """Run ``lookup_fn`` inside ``CACHE_LOOKUP`` span with fail-open timeout handling."""
    obs, t0 = observability or obs_mod.current_observability(), time.perf_counter()
    with obs.span(TraceSpanName.CACHE_LOOKUP, attributes={TA.OPERATION: ctx.operation}) as span:
        try:
            hit = await asyncio.wait_for(lookup_fn(), timeout=ctx.lookup_timeout_s)
        except Exception as exc:
            timed_out = isinstance(exc, TimeoutError)
            span.record_exception(exc)
            kind, msg = ("timeout" if timed_out else "failed"), "cache.%s_lookup_%s; failing open"
            _LOGGER.warning(msg, ctx.operation, kind, exc_info=not timed_out)
            hit = None
        if hit is not None and hit[1].lookup_ms <= 0.0:
            hit = (hit[0], replace(hit[1], lookup_ms=_nonneg_ms((time.perf_counter() - t0) * 1000)))
        _annotate_span(span, hit[1] if hit is not None else None, ctx.now)
        return hit


def _emit_hit(ctx: CallContext, m: HitMeta, d: _Deps, *, coalesced: bool = False) -> None:
    _, tel, obs = d
    ev = build_cache_event(
        ctx,
        m.tier,
        provider=m.original_provider,
        category=m.category,
        lookup_ms=m.lookup_ms,
        model_inference_ms=m.model_inference_ms,
        estimated_savings_usd=m.savings_usd,
    )
    usage = build_hit_usage(ctx, m, trace_id=obs.current_trace_id(), coalesced=coalesced)
    touch = (m.touch_kind, m.entry_id, ctx.now) if m.touch_kind and m.entry_id else None
    emit_telemetry(tel, event=ev, usage_entry=usage, touch=touch)


async def _handle_bypass[RespT](ctx: CallContext, hooks: OpHooks[RespT], tel: _Batcher) -> RespT:
    dec = ctx.decision
    if not dec.allow_upstream:
        mc, reason = hooks.miss_context(None), dec.bypass_reason or "cache_bypass"
        raise_cache_only_miss(ctx, reason, CacheHitTier.BYPASS, tel, miss=mc)
    outcome = await hooks.run_upstream()
    tier = CacheHitTier.BYPASS if dec.bypass_reason else CacheHitTier.MISS
    _emit_non_hit(ctx, tier, tel, hooks.miss_context(outcome), outcome, 0.0, dec.bypass_reason)
    return hooks.finish_miss(outcome, is_follower=False)


async def _run_miss[RespT](ctx: CallContext, hooks: OpHooks[RespT], d: _Deps, ms: float) -> RespT:
    coalescer, tel, _ = d
    if coalescer is not None and ctx.decision.allow_write:
        outcome, is_follower = await coalescer.do(hooks.flight_key(), hooks.run_upstream)
    else:
        outcome, is_follower = await hooks.run_upstream(), False
    mc = hooks.miss_context(outcome)
    if is_follower and outcome.cached_at_store:
        cls = outcome.classification
        meta = HitMeta(
            "",
            CacheHitTier.EXACT if ctx.operation == "search" else CacheHitTier.URL,
            cls.category if cls else ctx.decision.category,
            ctx.now,
            ctx.decision.effective_ttl_seconds,
            mc.provider or "cache",
            model_inference_ms=mc.model_inference_ms,
            lookup_ms=ms,
            savings_usd=outcome.cost_usd,
        )
        _emit_hit(ctx, meta, d, coalesced=True)
    else:
        _emit_non_hit(ctx, CacheHitTier.MISS, tel, mc, outcome, ms, ctx.decision.bypass_reason)
    return hooks.finish_miss(outcome, is_follower=is_follower)


async def orchestrate_cached_call[RespT](
    ctx: CallContext,
    hooks: OpHooks[RespT],
    *,
    coalescer: SingleFlightCoalescer | None = None,
    telemetry: _Batcher = None,
    observability: _Obs | None = None,
) -> RespT:
    """Coordinate policy gates, fail-open lookup, SingleFlight miss, and telemetry."""
    obs, dec, tel = observability or obs_mod.current_observability(), ctx.decision, telemetry
    if not dec.allow_read:
        return await _handle_bypass(ctx, hooks, tel)
    t0 = time.perf_counter()
    hit = await guarded_lookup(ctx, hooks.lookup, observability=obs)
    ms = (time.perf_counter() - t0) * 1000.0
    if hit is not None:
        _emit_hit(ctx, hit[1], (coalescer, tel, obs))
        return hooks.finish_hit(hit)
    if not dec.allow_upstream:
        mc = hooks.miss_context(None)
        raise_cache_only_miss(ctx, "cache_miss", CacheHitTier.MISS, tel, lookup_ms=ms, miss=mc)
    return await _run_miss(ctx, hooks, (coalescer, tel, obs), ms)


__all__ = [
    "CacheOnlyMissError",
    "CacheOperation",
    "CallContext",
    "FetchUpstreamFn",
    "FlightOutcome",
    "HitMeta",
    "MissContext",
    "OpHooks",
    "SearchUpstreamFn",
    "SemanticEngineHook",
    "SemanticLookupHit",
    "build_cache_event",
    "build_hit_usage",
    "document_entry_satisfies",
    "emit_telemetry",
    "estimate_response_cost_usd",
    "etag_mismatch",
    "exact_entry_satisfies",
    "extract_fetch_etag",
    "flight_key",
    "guarded_lookup",
    "orchestrate_cached_call",
    "raise_cache_only_miss",
]
