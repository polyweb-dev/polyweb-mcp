"""Unit tests for cache_runtime contracts, pure helpers, spans, and orchestration."""

from __future__ import annotations

import asyncio
import logging
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from uuid import uuid4

import pytest
from pydantic import AnyHttpUrl, TypeAdapter

from polyweb.infrastructure.observability import NO_OP_OBSERVABILITY, NoOpObservability
from polyweb.infrastructure.singleflight import SingleFlightCoalescer
from polyweb.models import cache as cm
from polyweb.models import contracts as ct
from polyweb.models import observability as obs_m
from polyweb.models import provider_options as po
from polyweb.services import cache_runtime as rt
from polyweb.services.cache_policy import evaluate_fetch_policy, evaluate_search_policy
from polyweb.services.cache_telemetry import CacheTelemetryBatcher

T0 = datetime(2026, 12, 12, 9, 0, 0, tzinfo=UTC)
_P, _A, _D0, _D1 = uuid4(), uuid4(), Decimal("0"), Decimal("0.01")
_URL = TypeAdapter(AnyHttpUrl).validate_python("https://example.com/p")
_ATTR = obs_m.ExecutionAttribution(project_id=_P, actor_type=obs_m.ActorType.HUMAN, actor_id=_A)
_POL = cm.EffectiveCachePolicy(lookup_timeout_ms=50)
_HT, _M, _V = cm.CacheHitTier, cm.CacheMode, cm.CacheVolatilityTier
_UK, _UO = ct.UnitKind, ct.UsageOperation
_CLS = cm.ClassificationResult.model_construct(category=_V.EVERGREEN, recommended_ttl_seconds=600)


def _dec(r=True, w=True, u=True, mode=_M.AUTO, reason=None):
    kw = dict(allow_read=r, allow_write=w, allow_upstream=u, cache_mode=mode, bypass_reason=reason)
    sc = dict(read_scopes=("a",) if r else (), write_scope="a" if w else "")
    return cm.CachePolicyDecision(**kw, **sc, effective_ttl_seconds=300)


def _ctx(op="search", dec=None, pol=_POL, now=T0):
    return rt.CallContext(op, pol, dec or _dec(), _A, _ATTR, 10.0, now, "python docs")


def _sresp(u=_D1, k=_UK.USD, p="exa"):
    ev = u and ct.UsageEvent(provider=p, operation=_UO.SEARCH, units=u, unit_kind=k, observed_at=T0)
    return ct.SearchResponse(query="q", results=[], provider=p, usage=ev)


def _fresp(meta=None, pmeta=None):
    doc = ct.FetchedDocument(url=_URL, content="hi", fetched_at=T0, metadata=meta or {})
    ev = ct.UsageEvent(
        provider="exa", operation=_UO.FETCH, units=_D1, unit_kind=_UK.USD, observed_at=T0
    )
    return ct.FetchResponse(provider="exa", document=doc, usage=ev, provider_metadata=pmeta)


def _meta(tier=_HT.EXACT, ms=0.0, sim=None, sav=_D1, p="exa"):
    t = T0 - timedelta(seconds=10)
    return rt.HitMeta("k1", tier, _V.SEMI_STATIC, t, 300, p, sim, 1.5, ms, sav, "exact")


def _freq(mc=None, inm=None, mode=_M.AUTO):
    tf = None if inm is None else po.TinyfishFetchOptions(if_none_match=inm)
    o = None if tf is None else po.FetchProviderOptions(tinyfish=tf)
    return ct.FetchRequest(url=_URL, max_chars=mc, provider_options=o, cache_mode=mode)


class _Sink:
    def __init__(self):
        self.ev, self.us, self.ex, self.dc = [], [], {}, {}

    async def record_events_batch(self, xs):
        return self.ev.extend(xs) or len(xs)

    async def record_usage_batch(self, xs):
        return self.us.extend(xs) or 0

    async def touch_exact_batch(self, xs):
        return self.ex.update(xs) or len(xs)

    async def touch_document_batch(self, xs):
        return self.dc.update(xs) or len(xs)

    def batcher(self):
        kw = dict(event_sink=self, usage_sink=self, touch_sink=self, flush_interval_seconds=60.0)
        return CacheTelemetryBatcher(**kw)


class _Obs(NoOpObservability):
    def __init__(self, tid="a" * 32):
        self.spans, self._tid = [], tid

    @contextmanager
    def span(self, name, *, attributes=None, **_):
        s = type("_S", (), {"name": name, "attrs": dict(attributes or {}), "excs": []})()
        s.set_attributes, s.record_exception = s.attrs.update, s.excs.append
        self.spans.append(s)
        yield s

    def current_trace_id(self):
        return self._tid


def _hooks(calls, hit=None, cls=_CLS, cached=True, gate=None, started=None, prov="exa", key="fk"):
    async def _up():
        calls[0] += 1
        if started:
            started.set()
        if gate:
            await gate.wait()
        return rt.FlightOutcome({"items": [calls[0]]}, cls, cached, 25.0, Decimal("0.04"))

    def _fm(o, *, is_follower):
        return {"items": list(o.response["items"]), "f": is_follower}

    async def _lu():
        return hit

    def _mc(o):
        return rt.MissContext(prov if o else None, 1.2)

    return rt.OpHooks(_lu, _up, lambda h: {**h[0], "hit": True}, _fm, lambda: key, _mc)


def test_contracts_pure_helpers_and_entry_satisfaction() -> None:
    err = rt.CacheOnlyMissError("search", " cache_miss ")
    assert (err.operation, err.reason, err.cache_mode) == ("search", "cache_miss", _M.CACHED)
    assert "cache_miss" in str(err)
    for bad in (("bad", "x"), ("search", "  ")):
        with pytest.raises(ValueError):
            rt.CacheOnlyMissError(*bad)
    ex = cm.ExactCacheEntry.model_construct(cached_limit=10, created_at=T0, expires_at=T0)
    assert rt.SemanticLookupHit(ex, _sresp(), 0.93, 4.2).similarity == 0.93
    names = ("lookup_semantic", "schedule_index", "schedule_invalidate", "aclose")
    obj = type("_H", (), dict.fromkeys(names, lambda *a: None))()
    assert isinstance(obj, rt.SemanticEngineHook) and not isinstance(1, rt.SemanticEngineHook)
    c, est, ext = _ctx(), rt.estimate_response_cost_usd, rt.extract_fetch_etag
    assert c.project_id == _P and c.lookup_timeout_s == pytest.approx(0.05) and not c.should_replace
    assert est(_sresp(None)) == _D0 and est(_sresp()) == _D1 and est(_fresp()) == _D1
    assert est(_sresp(Decimal("1"), ct.UnitKind.REQUEST, "unk")) == _D0
    assert ext(_fresp({"etag": ' "v1" '})) == '"v1"' and ext(_fresp({"etag": 7}, None)) is None
    assert ext(_fresp({"etag": "  "}, {"ETag": 'W/"v2"'})) == 'W/"v2"'
    t1 = [(None, '"v1"', 0), ("  ", '"v1"', 0), ('"v1"', None, 1), ('W/"v1"', '"v1"', 0)]
    t2 = [('"v1"', 'w/"v1"', 0), ("v1", '"v1"', 0), ('"v0", , W/"v1"', '"v1"', 0)]
    assert all(rt.etag_mismatch(_freq(inm=r), t) is bool(w) for r, t, w in (*t1, *t2))
    assert rt.etag_mismatch(_freq(inm='"V1"'), '"v1"') is True

    def _ts(a):
        c, e = T0 - timedelta(seconds=a), T0 + timedelta(seconds=300 - a)
        return {"created_at": c, "expires_at": e}

    s_rows = [(10, 10, 10, 60, 1), (5, 10, 10, 60, 0), (10, 5, 400, None, 0), (10, 5, 90, 60, 0)]
    for lim, rl, age, ma, w in s_rows:
        en = cm.ExactCacheEntry.model_construct(cached_limit=lim, **_ts(age))
        req = ct.SearchRequest(query="q", limit=rl)
        assert rt.exact_entry_satisfies(en, req, max_age_seconds=ma, now=T0) == w
    d1 = [(None, None, None, None, 10, 1), (None, 500, None, None, 10, 1)]
    d2 = [(1000, 500, 'W/"a"', '"a"', 10, 1), (500, 1000, None, None, 10, 0)]
    d3 = [(500, None, None, None, 10, 0), (None, None, '"a"', '"b"', 10, 0)]
    for em, rm, et, rt0, da, dw in (*d1, *d2, *d3, (None, None, None, None, 400, 0)):
        d = cm.DocumentCacheEntry.model_construct(max_chars=em, etag=et, **_ts(da))
        assert rt.document_entry_satisfies(d, _freq(rm, rt0), max_age_seconds=60, now=T0) == dw
    assert rt.flight_key("s", "k", 10) == "s|k|10" and rt.flight_key("s", "k") == "s|k|unbounded"
    assert rt.flight_key("s", "k", 5, project_id=_P) == f"s|{_P}|k|5"
    for a, b in ((" ", "k"), ("s", " ")):
        with pytest.raises(ValueError):
            rt.flight_key(a, b)


async def test_builders_and_emit_telemetry() -> None:
    naive, off = datetime(2026, 12, 12, 9, 0, 0), T0.astimezone(timezone(timedelta(hours=2)))
    hm = _meta(_HT.URL, float("nan"), None, Decimal("-2"))
    u = rt.build_hit_usage(_ctx("fetch", now=naive), hm, trace_id="t1", coalesced=True)
    assert u.event.units == _D0 and u.event.unit_kind is ct.UnitKind.FREE and u.trace_id == "t1"
    assert u.cost is not None and u.cost.usd == _D0 and u.event.observed_at.tzinfo is UTC
    assert u.event.metadata["coalesced"] and u.event.metadata["estimated_savings_usd"] == "0"
    for bad in (_meta(_HT.MISS), _meta(p="  ")):
        with pytest.raises(ValueError):
            rt.build_hit_usage(_ctx(), bad)
    k1 = dict(provider=" exa ", bypass_reason="no", category=_V.EVERGREEN, lookup_ms=float("inf"))
    k1 |= dict(model_inference_ms=-1.0, estimated_savings_usd=Decimal("0.03"))
    e1 = rt.build_cache_event(_ctx(), _HT.EXACT, **k1, query_preview="x" * 200)
    assert e1.hit and e1.bypass_reason is None and e1.estimated_savings_usd == Decimal("0.03")
    assert e1.lookup_ms == 0.0 and len(e1.query_preview or "") == 160
    k2 = dict(bypass_reason=" zdr ", upstream_ms=12.3456, estimated_savings_usd=Decimal("5"))
    e2 = rt.build_cache_event(_ctx(now=off), _HT.BYPASS, **k2)
    assert not e2.hit and e2.bypass_reason == "zdr" and e2.estimated_savings_usd == _D0
    assert e2.upstream_ms == 12.346 and e2.observed_at == T0 and e2.query_preview == "python docs"
    with pytest.raises(rt.CacheOnlyMissError, match="empty"):
        rt.raise_cache_only_miss(_ctx(), "empty", _HT.MISS)
    sink, batcher = (s := _Sink()), s.batcher()
    rt.emit_telemetry(None, event=e1, usage_entry=u, touch=("exact", "k1", T0))
    rt.emit_telemetry(batcher, event=e1, usage_entry=u, touch=("exact", "k1", T0))
    rt.emit_telemetry(batcher, touch=("document", "d1", naive))
    await batcher.aclose()
    assert len(sink.ev) == 1 and len(sink.us) == 1 and "k1" in sink.ex and "d1" in sink.dc


async def test_guarded_lookup_spans_fail_open_and_cancellation(caplog) -> None:
    obs, ctx, ta = _Obs(), _ctx(), obs_m.TraceAttribute

    async def _lu(fn, c=ctx, o=obs):
        return await rt.guarded_lookup(c, fn, observability=o)

    res = await _lu(lambda: asyncio.sleep(0, result=(_sresp(), _meta(_HT.SEMANTIC, sim=0.91))))
    s = obs.spans[-1]
    assert res and s.name == obs_m.TraceSpanName.CACHE_LOOKUP
    assert s.attrs[ta.CACHE_HIT_TIER] == "semantic" and s.attrs[ta.CACHE_SIMILARITY] == 0.91
    r2 = await _lu(lambda: asyncio.sleep(0, result=(_sresp(), _meta(ms=4.5))))
    assert r2 and r2[1].lookup_ms == 4.5 and ta.CACHE_SIMILARITY not in obs.spans[-1].attrs
    assert await _lu(lambda: asyncio.sleep(0, result=None)) is None
    assert obs.spans[-1].attrs[ta.CACHE_HIT_TIER] == "miss"
    with caplog.at_level(logging.WARNING, logger="polyweb.services.cache_runtime"):
        short = _ctx(pol=cm.EffectiveCachePolicy(lookup_timeout_ms=20))
        assert await _lu(lambda: asyncio.sleep(0.2, result=None), short) is None

        async def _boom():
            raise RuntimeError("db down")

        assert await _lu(_boom) is None
    txt = caplog.text
    assert "lookup_timeout" in txt and "lookup_failed" in txt and len(obs.spans[-1].excs) == 1
    task = asyncio.create_task(rt.guarded_lookup(ctx, asyncio.Event().wait))
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await _lu(lambda: asyncio.sleep(0, result=None), ctx, NO_OP_OBSERVABILITY) is None


async def test_orchestrate_policy_matrix_hit_bypass_and_cache_only() -> None:
    sink, batcher = (s := _Sink()), s.batcher()
    obs, sf, calls = _Obs("b" * 32), SingleFlightCoalescer(), [0]

    async def _run(c, h=None, use_sf=False, o=obs):
        kw = dict(coalescer=sf if use_sf else None, telemetry=batcher, observability=o)
        return await rt.orchestrate_cached_call(c, h or _hooks(calls), **kw)

    def _sp(req):
        return evaluate_search_policy(req, policy=_POL, account_id=_A, project_id=_P)

    assert await _run(_ctx(), _hooks(calls, ({"v": 0}, _meta()))) == {"v": 0, "hit": True}
    d_c = _sp(ct.SearchRequest(query="q", cache_mode=_M.CACHED))
    p0 = cm.EffectiveCachePolicy(cache_enabled=False)
    d_dis = evaluate_fetch_policy(_freq(mode=_M.CACHED), policy=p0, account_id=_A, project_id=_P)
    cs = [("search", d_c, "cache_miss"), ("fetch", d_dis, "cache_disabled")]
    for op, dec, pat in (*cs, ("search", _dec(False, False, False, _M.CACHED), "cache_bypass")):
        with pytest.raises(rt.CacheOnlyMissError, match=pat):
            await _run(_ctx(op, dec))
    assert calls[0] == 0
    c_live = _ctx("search", _sp(ct.SearchRequest(query="q", cache_mode=_M.LIVE)))
    r_live = await _run(c_live, use_sf=True)
    assert not c_live.should_replace and r_live == {"items": [1], "f": False}
    nc = po.SearchProviderOptions(brave=po.BraveSearchOptions(no_cache=True))
    c_bp = _ctx("search", _sp(ct.SearchRequest(query="q", provider_options=nc)))
    assert c_bp.should_replace and await _run(c_bp, use_sf=True) == {"items": [2], "f": False}
    await _run(_ctx("search", _dec(False, True, True)), o=None)
    await _run(_ctx("search", _dec(True, False, True)), use_sf=True)
    await asyncio.gather(sf.aclose(), batcher.aclose())
    want = ["exact", "miss", "bypass", "bypass", "bypass", "bypass", "miss", "miss"]
    assert [e.tier.value for e in sink.ev] == want and len(sink.us) == 1
    assert sink.us[0].trace_id == "b" * 32 and "k1" in sink.ex


async def test_orchestrate_singleflight_coalescing_and_isolation() -> None:
    sink, batcher = (s := _Sink()), s.batcher()
    sf, obs = SingleFlightCoalescer(), _Obs("c" * 32)
    pairs = [("search", True, _CLS, "exa"), ("fetch", True, None, None), ("search", 0, _CLS, "exa")]
    for op, cached, cls, prov in pairs:
        gate, started, n = asyncio.Event(), asyncio.Event(), [0]
        h = _hooks(n, None, cls, bool(cached), gate, started, prov, f"{op}:{cached}")
        kw = dict(coalescer=sf, telemetry=batcher, observability=obs)
        t1 = asyncio.create_task(rt.orchestrate_cached_call(_ctx(op), h, **kw))
        await started.wait()
        t2 = asyncio.create_task(rt.orchestrate_cached_call(_ctx(op), h, **kw))
        await asyncio.sleep(0)
        gate.set()
        r1, r2 = await asyncio.gather(t1, t2)
        assert n[0] == 1 and not r1["f"] and r2["f"] and r1["items"] is not r2["items"]
    await asyncio.gather(sf.aclose(), batcher.aclose())
    assert [e.tier.value for e in sink.ev] == ["miss", "exact", "miss", "url", "miss", "miss"]
    assert len(sink.us) == 2 and all(u.event.metadata["coalesced"] for u in sink.us)
    assert [u.event.provider for u in sink.us] == ["exa", "cache"] and not sink.ex and not sink.dc
