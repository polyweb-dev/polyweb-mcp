"""Unit tests for cache_runtime contracts, pure helpers, spans, and orchestration."""

from __future__ import annotations

import asyncio
import logging
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest
from pydantic import AnyHttpUrl, TypeAdapter

from polyweb.infrastructure.observability import NO_OP_OBSERVABILITY
from polyweb.infrastructure.singleflight import SingleFlightCoalescer as _SF
from polyweb.models import cache as cm
from polyweb.models import contracts as ct
from polyweb.models import observability as obs_m
from polyweb.models import provider_options as po
from polyweb.services import cache_runtime as rt
from polyweb.services.cache_policy import evaluate_fetch_policy, evaluate_search_policy
from polyweb.services.cache_telemetry import CacheTelemetryBatcher as _CTB

T0, _TD = datetime(2026, 12, 12, 9, 0, 0, tzinfo=UTC), timedelta
_P, _P2, _A, _D0, _D1 = uuid4(), uuid4(), uuid4(), Decimal("0"), Decimal("0.01")
_URL = TypeAdapter(AnyHttpUrl).validate_python("https://example.com/p")
_AT1 = obs_m.ExecutionAttribution(project_id=_P, actor_type=obs_m.ActorType.HUMAN, actor_id=_A)
_AT2 = obs_m.ExecutionAttribution(project_id=_P2, actor_type=obs_m.ActorType.HUMAN, actor_id=_A)
_POL, _HT, _M = cm.EffectiveCachePolicy(lookup_timeout_ms=50), cm.CacheHitTier, cm.CacheMode
_V, _UK, _UO, _SHK = cm.CacheVolatilityTier, ct.UnitKind, ct.UsageOperation, rt.SemanticEngineHook
_CLS = cm.ClassificationResult.model_construct(category=_V.EVERGREEN, recommended_ttl_seconds=600)


def _dec(r=True, w=True, u=True, mode=_M.AUTO, reason=None):
    kw = dict(allow_read=r, allow_write=w, allow_upstream=u, cache_mode=mode, bypass_reason=reason)
    sc = dict(read_scopes=("a",) if r else (), write_scope="a" if w else "")
    return cm.CachePolicyDecision(**kw, **sc, effective_ttl_seconds=300)


def _ctx(op="search", dec=None, pol=_POL, now=T0, attr=_AT1, prev="python docs"):
    return rt.CallContext(op, pol, dec or _dec(), _A, attr, 10.0, now, prev)


def _sresp(u=_D1, k=_UK.USD, p="exa"):
    ev = u and ct.UsageEvent(provider=p, operation=_UO.SEARCH, units=u, unit_kind=k, observed_at=T0)
    return ct.SearchResponse(query="q", results=[], provider=p, usage=ev)


def _meta(tier=_HT.EXACT, ms=0.0, sim=None, sav=_D1, p="exa", eid="k1"):
    t = T0 - _TD(seconds=10)
    return rt.HitMeta(eid, tier, _V.SEMI_STATIC, t, 300, p, sim, 1.5, ms, sav, "exact")


def _freq(mc=None, inm=None, mode=_M.AUTO):
    tf = None if inm is None else po.TinyfishFetchOptions(if_none_match=inm)
    o = None if tf is None else po.FetchProviderOptions(tinyfish=tf)
    return ct.FetchRequest(url=_URL, max_chars=mc, provider_options=o, cache_mode=mode)


def _sink():
    ev, us, ex, dc = [], [], {}, {}

    async def _w(d, xs, r):
        return (d.update(xs) if isinstance(d, dict) else d.extend(xs)) or r

    c1 = dict(record_events_batch=lambda x: _w(ev, x, 1), record_usage_batch=lambda x: _w(us, x, 0))
    c2 = dict(touch_exact_batch=lambda x: _w(ex, x, 1), touch_document_batch=lambda x: _w(dc, x, 1))
    s = SimpleNamespace(ev=ev, us=us, ex=ex, dc=dc, **c1, **c2)
    return s, _CTB(event_sink=s, usage_sink=s, touch_sink=s, flush_interval_seconds=60.0)


def _obs(tid="a" * 32):
    spans = []

    @contextmanager
    def _span(name, *, attributes=None, **_):
        s = SimpleNamespace(name=name, attrs=dict(attributes or {}), excs=[])
        s.set_attributes, s.record_exception = s.attrs.update, s.excs.append
        yield spans.append(s) or s

    return SimpleNamespace(spans=spans, span=_span, current_trace_id=lambda: tid)


def _hooks(calls, hit=None, cls=_CLS, cached=True, gate=None, st=None, prov="exa", k="fk", ex=None):
    async def _up():
        calls[0] += 1
        st.set() if st else None
        await gate.wait() if gate else None
        if ex is not None:
            raise ex
        return rt.FlightOutcome({"items": [calls[0]]}, cls, cached, 25.0, Decimal("0.04"))

    a = (lambda: asyncio.sleep(0, result=hit), _up, lambda h: {**h[0], "hit": True})
    b = (lambda o, *, is_follower: {"items": list(o.response["items"]), "f": is_follower},)
    return rt.OpHooks(*a, *b, lambda: k, lambda o: rt.MissContext(prov if o else None, 1.2))


def test_contracts_pure_helpers_and_entry_satisfaction() -> None:
    def _fr(m=None, pm=None):
        doc = ct.FetchedDocument(url=_URL, content="hi", fetched_at=T0, metadata=m or {})
        ev = _sresp().usage.model_copy(update={"operation": _UO.FETCH})
        return ct.FetchResponse(provider="exa", document=doc, usage=ev, provider_metadata=pm)

    def _ts(a):
        return dict(created_at=T0 - _TD(seconds=a), expires_at=T0 + _TD(seconds=300 - a))

    cme, slh, ex = rt.CacheOnlyMissError, rt.SemanticLookupHit, cm.ExactCacheEntry.model_construct
    err, en0 = cme("search", " cache_miss "), ex(cached_limit=10, **_ts(0))
    sh = slh(en0, _sresp(), 0.93, 4.2)
    assert (err.operation, err.reason, err.cache_mode) == ("search", "cache_miss", _M.CACHED)
    assert (err.category, err.tier) == ("cache_only_miss", _HT.MISS)
    assert cme("fetch", "compliance:zdr").tier is _HT.BYPASS
    assert "cache_miss" in str(err) and sh.similarity == 0.93 and sh.tier is _HT.SEMANTIC
    assert slh(en0, _sresp(), 0.8, tier=_HT.HYBRID).tier is _HT.HYBRID
    ns = dict.fromkeys(("lookup_semantic", "schedule_index", "schedule_invalidate", "aclose"), str)
    assert isinstance(SimpleNamespace(**ns), _SHK) and not isinstance(1, _SHK)
    c, est, ext = _ctx(), rt.estimate_response_cost_usd, rt.extract_fetch_etag
    assert c.project_id == _P and c.lookup_timeout_s == pytest.approx(0.05) and not c.should_replace
    bad_u = _sresp().usage.model_copy(update={"units": Decimal("-1")})
    bad_r = _sresp().model_copy(update={"usage": bad_u})
    assert est(_sresp(None)) is None and est(_sresp()) == _D1 and est(_fr()) == _D1
    assert est(_sresp(Decimal("1"), _UK.REQUEST, "unk")) is None and est(bad_r) is None
    free_ev = ct.UsageEvent(
        provider="tinyfish",
        operation=_UO.SEARCH,
        units=Decimal("1"),
        unit_kind=_UK.REQUEST,
        observed_at=T0,
        metadata={"cost_usd": _D0},
    )
    keyless_tav = ct.UsageEvent(
        provider="tavily",
        operation=_UO.SEARCH,
        units=Decimal("1"),
        unit_kind=_UK.CREDIT,
        observed_at=T0,
        metadata={"auth_mode": "keyless"},
    )
    bk_ev = ct.UsageEvent(
        provider=ct.AGGREGATED_PROVIDER, operation=_UO.SEARCH, units=_D0, observed_at=T0
    )
    wf_paid = [
        ct.ProviderTraceItem(provider="keenable", status="success", cost_usd=Decimal("0.004")),
        ct.ProviderTraceItem(provider="brave", status="success", cost_usd=Decimal("0.005")),
    ]
    wf_bill_fail = [
        ct.ProviderTraceItem(
            provider="exa", status="failed", cost_usd=Decimal("0.004"), billed=True
        ),
        ct.ProviderTraceItem(provider="brave", status="success", cost_usd=Decimal("0.005")),
    ]
    wf_free_unk = [
        ct.ProviderTraceItem(provider="tinyfish", status="success", cost_usd=_D0),
        ct.ProviderTraceItem(provider="mystery", status="success", cost_usd=None),
    ]
    assert est(ct.SearchResponse(query="q", results=[], provider="tinyfish", usage=free_ev)) == _D0
    assert (
        est(ct.SearchResponse(query="q", results=[], provider="tavily", usage=keyless_tav)) is None
    )
    assert (
        est(ct.SearchResponse(query="q", results=[], provider=ct.AGGREGATED_PROVIDER, usage=bk_ev))
        is None
    )
    assert est(
        ct.SearchResponse(
            query="q", results=[], provider=ct.AGGREGATED_PROVIDER, usage=bk_ev, waterfall=wf_paid
        )
    ) == Decimal("0.009")
    assert est(
        ct.SearchResponse(query="q", results=[], provider="brave", waterfall=wf_bill_fail)
    ) == Decimal("0.009")
    assert (
        est(
            ct.SearchResponse(
                query="q", results=[], provider=ct.AGGREGATED_PROVIDER, waterfall=wf_free_unk
            )
        )
        is None
    )
    from polyweb.configuration.provider_limits import scrapecreators_price_profile

    biz = scrapecreators_price_profile("business")
    ent_unk = scrapecreators_price_profile("enterprise")
    sc_up = _fr().model_copy(
        update={
            "provider": "scrapecreators",
            "usage": ct.UsageEvent(
                provider="scrapecreators",
                operation=_UO.FETCH,
                units=_D0,
                unit_kind=_UK.CREDIT,
                cost_usd=_D0,
                observed_at=T0,
            ),
            "upstream_cache": cm.UpstreamCacheObservation(
                cached=True, credits_charged=0, estimated_live_credits=1
            ),
        }
    )
    assert est(sc_up) == Decimal("0.00188")
    assert est(sc_up, conversion_profile=biz) == Decimal("0.000994")
    assert est(sc_up, conversion_profile=ent_unk) is None
    assert (
        est(
            sc_up.model_copy(
                update={
                    "upstream_cache": cm.UpstreamCacheObservation(
                        cached=True, credits_charged=0, estimated_live_credits=None
                    )
                }
            )
        )
        is None
    )
    sc_zero = sc_up.model_copy(
        update={
            "upstream_cache": cm.UpstreamCacheObservation(
                cached=True, credits_charged=0, estimated_live_credits=0
            )
        }
    )
    assert est(sc_zero) == _D0 and est(sc_zero, conversion_profile=ent_unk) == _D0
    fail_zero = ct.UsageEvent(
        provider="scrapecreators",
        operation=_UO.SEARCH,
        units=_D0,
        unit_kind=_UK.CREDIT,
        cost_usd=Decimal("0.004"),
        observed_at=T0,
        status=ct.UsageStatus.FAILURE,
    )
    from polyweb.services.usage_cost import usage_cost

    assert usage_cost(fail_zero, conversion_profile=ent_unk) is None
    assert (p_biz := usage_cost(fail_zero, conversion_profile=biz)) and p_biz.usd == Decimal(
        "0.004"
    )
    fail_resp = ct.SearchResponse(query="q", results=[], provider="scrapecreators", usage=fail_zero)
    assert est(fail_resp, conversion_profile=ent_unk) is None
    assert est(fail_resp, conversion_profile=biz) == Decimal("0.004")
    sc_ev = ct.UsageEvent(
        provider="scrapecreators",
        operation=_UO.SEARCH,
        units=Decimal("1"),
        unit_kind=_UK.CREDIT,
        observed_at=T0,
    )
    wf_sc = [
        ct.ProviderTraceItem(provider="brave", status="success", cost_usd=Decimal("0.005")),
        ct.ProviderTraceItem(provider="scrapecreators", status="success", usage=sc_ev),
    ]
    mix_sc = ct.SearchResponse(
        query="q", results=[], provider=ct.AGGREGATED_PROVIDER, waterfall=wf_sc
    )
    assert est(
        mix_sc, pricing_profile=lambda p, _o, _m: biz if p == "scrapecreators" else None
    ) == Decimal("0.005994")
    assert est(
        mix_sc, pricing_profile=lambda p, _o, _m: ent_unk if p == "scrapecreators" else None
    ) == Decimal("0.005")
    assert (
        est(
            ct.SearchResponse(query="q", results=[], provider="scrapecreators", usage=sc_ev),
            pricing_profile=lambda p, _o, _m: ent_unk if p == "scrapecreators" else None,
        )
        is None
    )
    assert ext(_fr({"other": "x", "ETAG": ' "v1" '})) == '"v1"' and ext(_fr({"etag": 7})) is None
    assert ext(_fr({"etag": " "}, {"Etag": 'W/"v2"'})) == 'W/"v2"'
    v = '"v1"'
    e1 = [(None, v, 0), (" ", v, 0), (v, None, 1), ('W/"v1"', v, 0), (v, 'w/"v1"', 0), ("v1", v, 0)]
    e2 = [('"v0", , W/"v1"', v, 0), ('"V1"', v, 1), ('W/"a,b", "c"', 'W/"a,b"', 0)]
    e3 = [("*", v, 0), ("*", None, 1), ("*", "W/", 1), ('"*"', v, 1), ("W/", '""', 1), ('"', v, 1)]
    e4 = [('"x,"y",z"', '"y"', 1), ('W/w/"v1"', v, 1), ('W/""', '""', 0), ('"v1", "bad', v, 1)]
    assert all(rt.etag_mismatch(_freq(inm=r), t) is bool(w) for r, t, w in (*e1, *e2, *e3, *e4))
    sr = [(10, 10, 10, 60, 1), (5, 10, 10, 60, 0), (10, 5, 400, None, 0), (10, 5, 90, 60, 0)]
    for lim, rl, age, ma, w in sr:
        en, rq = ex(cached_limit=lim, **_ts(age)), ct.SearchRequest(query="q", limit=rl)
        assert rt.exact_entry_satisfies(en, rq, max_age_seconds=ma, now=T0) == w
    n, fk, ve, te = None, rt.flight_key, ValueError, TypeError
    d1 = [(n, n, n, n, 10, 1), (n, 500, n, n, 10, 1), (1000, 500, 'W/"a"', '"a"', 10, 1)]
    d2 = [(500, 1000, n, n, 10, 0), (500, n, n, n, 10, 0), (n, n, '"a"', '"b"', 10, 0)]
    for em, rm, et0, rt0, da, dw in (*d1, *d2, (n, n, n, n, 400, 0)):
        d = cm.DocumentCacheEntry.model_construct(max_chars=em, etag=et0, **_ts(da))
        assert rt.document_entry_satisfies(d, _freq(rm, rt0), max_age_seconds=60, now=T0) == dw
    assert fk("a|b", "c", 10) != fk("a", "b|c", 10)
    assert fk(f"a|{_P}", "k", 10) != fk("a", "k", 10, project_id=_P) != fk("a", "k", 10)
    assert fk("s", "k", 5, project_id=_P) == fk("s", "k", 5, project_id=_P) != fk("s", "k")
    b1 = [(cme, ("bad", "x"), ve), (cme, ("search", " "), ve), (fk, (" ", "k"), ve)]
    b2 = [(slh, (en0, _sresp(), 0.8, None, _HT.EXACT), ve), (fk, ("s", " "), ve)]
    b3 = [(fk, ("s", "k", True), te), (fk, ("s", "k", 0), ve), (fk, ("s", "k", -5), ve)]
    for fn, args, exc in (*b1, *b2, *b3):
        with pytest.raises(exc):
            fn(*args)
    with pytest.raises(ValueError, match="tier"):
        cme("search", "cache_miss", tier=_HT.EXACT)


async def test_builders_and_emit_telemetry() -> None:
    naive, off = datetime(2026, 12, 12, 9, 0, 0), T0.astimezone(timezone(_TD(hours=2)))
    c0, hu, ce, rm = _ctx(), rt.build_hit_usage, rt.build_cache_event, rt.raise_cache_only_miss
    hm = _meta(_HT.URL, float("nan"), None, Decimal("-0.0"))
    u = hu(_ctx("fetch", now=naive), hm, trace_id="t1", coalesced=True)
    assert u.event.units == _D0 and u.event.unit_kind is _UK.FREE and u.trace_id == "t1"
    assert u.event.request_id == "t1" and u.event.latency_ms == 0
    assert u.cost and u.cost.usd == _D0 and u.event.observed_at.tzinfo is UTC
    assert u.event.metadata["coalesced"] and u.event.metadata["estimated_savings_usd"] == "0"
    u_none = hu(c0, _meta(sav=None), trace_id="t2")
    assert "estimated_savings_usd" not in u_none.event.metadata
    assert ce(c0, _HT.EXACT, estimated_savings_usd=None).estimated_savings_usd is None
    assert [hu(c0, _meta(ms=v)).event.latency_ms for v in (1e20, True)] == [(1 << 63) - 1, 0]
    k1 = dict(provider=" exa ", bypass_reason="no", category=_V.EVERGREEN, lookup_ms=True)
    k1 |= dict(model_inference_ms=-1.0, estimated_savings_usd=Decimal("0.03"))
    e1 = ce(c0, _HT.EXACT, **k1, query_preview="x" * 200)
    assert e1.hit and e1.bypass_reason is None and e1.estimated_savings_usd == Decimal("0.03")
    assert isinstance(e1.lookup_ms, float) and e1.lookup_ms == 0.0 and len(e1.query_preview) == 160
    k2 = dict(upstream_ms=12.3456, estimated_savings_usd=Decimal("5"), query_preview="secret")
    for bp in ("compliance:zdr", "compliance:hipaa", "pii:ssn", "sensitive:openai_key", None):
        eb = ce(_ctx(now=off, prev="sk"), _HT.BYPASS, bypass_reason=bp, **k2)
        assert not eb.hit and eb.estimated_savings_usd == _D0 and eb.query_preview is None
        assert eb.upstream_ms == 12.346 and eb.observed_at == T0
    assert ce(c0, _HT.MISS, bypass_reason="pii:email").query_preview is None
    em = ce(c0, _HT.MISS, lookup_ms=1e20)
    assert em.query_preview == "python docs" and em.lookup_ms <= (1 << 63) - 1
    sink, batcher, cf = *_sink(), _ctx("fetch")
    v1 = [(hu, (c0, _meta(_HT.MISS))), (hu, (c0, _meta(_HT.URL))), (hu, (c0, _meta(p=" ")))]
    v2 = [(hu, (cf, _meta(_HT.EXACT))), (ce, (c0, _HT.URL)), (ce, (cf, _HT.SEMANTIC))]
    v3 = [(rm, (c0, "empty", _HT.EXACT, batcher)), (rm, (c0, " ", _HT.MISS, batcher))]
    for fn, args in (*v1, *v2, *v3):
        with pytest.raises(ValueError):
            fn(*args)
    with pytest.raises(rt.CacheOnlyMissError, match="empty"):
        rm(c0, "empty", _HT.MISS)
    rt.emit_telemetry(None, event=e1, usage_entry=u, touch=("exact", "k1", T0))
    rt.emit_telemetry(batcher, event=e1, usage_entry=u, touch=("exact", "   ", T0))
    rt.emit_telemetry(batcher, touch=("exact", "k1", T0))
    rt.emit_telemetry(batcher, touch=("document", "d1", naive))
    await batcher.aclose()
    assert len(sink.ev) == 1 and len(sink.us) == 1 and "k1" in sink.ex and "d1" in sink.dc


async def test_guarded_lookup_spans_fail_open_and_cancellation(caplog) -> None:
    obs, ctx, ta, sn = _obs(), _ctx(), obs_m.TraceAttribute, obs_m.TraceSpanName.CACHE_LOOKUP

    async def _lu(v, c=ctx, o=obs):
        fn = v if callable(v) else (lambda: asyncio.sleep(0, result=v))
        return await rt.guarded_lookup(c, fn, observability=o)

    res = await _lu((_sresp(), _meta(_HT.SEMANTIC, sim=0.91)))
    assert res and obs.spans[-1].name == sn and obs.spans[-1].attrs[ta.CACHE_SIMILARITY] == 0.91
    for bad_ms in (float("nan"), float("inf"), -1.0, True):
        r_san = await _lu((_sresp(), _meta(ms=bad_ms)))
        assert r_san and 0.0 <= r_san[1].lookup_ms < 10_000.0
    r2 = await _lu((_sresp(), _meta(ms=4.5)))
    assert r2 and r2[1].lookup_ms == 4.5 and ta.CACHE_SIMILARITY not in obs.spans[-1].attrs
    assert obs.spans[-1].attrs[ta.CACHE_SAVINGS_USD] == "0.01"
    r_unk = await _lu((_sresp(), _meta(ms=3.0, sav=None)))
    assert r_unk and ta.CACHE_SAVINGS_USD not in obs.spans[-1].attrs
    assert await _lu(None) is None and obs.spans[-1].attrs[ta.CACHE_HIT_TIER] == "miss"
    with caplog.at_level(logging.WARNING, logger="polyweb.services.cache_runtime"):
        short = _ctx(pol=cm.EffectiveCachePolicy(lookup_timeout_ms=20))
        assert await _lu(lambda: asyncio.sleep(0.2, result=None), short) is None
        assert await _lu(_hooks([0], ex=RuntimeError("db down")).run_upstream) is None
    assert "lookup_timeout" in caplog.text and "lookup_failed" in caplog.text and obs.spans[-1].excs
    task = asyncio.create_task(rt.guarded_lookup(ctx, asyncio.Event().wait))
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await _lu(None, ctx, NO_OP_OBSERVABILITY) is None


async def test_orchestrate_policy_matrix_hit_bypass_and_cache_only() -> None:
    sink, batcher, obs, sf, calls = *_sink(), _obs("b" * 32), _SF(), [0]

    async def _run(c, h=None, use_sf=False, o=obs, tel=batcher):
        kw = dict(coalescer=sf if use_sf else None, telemetry=tel, observability=o)
        return await rt.orchestrate_cached_call(c, h or _hooks(calls), **kw)

    hits = [(0, _meta(), None), (1, _meta(p=" ", eid=" "), batcher), (2, _meta(_HT.URL), batcher)]
    for v, m, t in (*hits, (3, _meta(), batcher)):
        assert await _run(_ctx(), _hooks(calls, ({"v": v}, m)), tel=t) == {"v": v, "hit": True}
    pk = dict(policy=_POL, account_id=_A, project_id=_P)
    p0 = cm.EffectiveCachePolicy(cache_enabled=False)
    d_c = evaluate_search_policy(ct.SearchRequest(query="q", cache_mode=_M.CACHED), **pk)
    d_dis = evaluate_fetch_policy(_freq(mode=_M.CACHED), **{**pk, "policy": p0})
    d_bp0 = _dec(False, False, False, _M.CACHED, " ")
    cm_cases = (("search", d_c, "miss"), ("fetch", d_dis, "disabled"), ("search", d_bp0, "bypass"))
    for op, dec, pat in cm_cases:
        with pytest.raises(rt.CacheOnlyMissError, match=pat):
            await _run(_ctx(op, dec))
    c_live = _ctx("search", _dec(False, False, True, _M.LIVE, None), prev="secret zdr")
    assert calls[0] == 0 and not c_live.should_replace
    assert await _run(c_live, use_sf=True) == {"items": [1], "f": False}
    nc = po.SearchProviderOptions(brave=po.BraveSearchOptions(no_cache=True))
    d_bp = evaluate_search_policy(ct.SearchRequest(query="q", provider_options=nc), **pk)
    c_bp = _ctx("search", d_bp, prev="secret")
    assert c_bp.should_replace and await _run(c_bp, use_sf=True) == {"items": [2], "f": False}
    await _run(_ctx("search", _dec(False, True, True)), o=None)
    bad_cls = cm.ClassificationResult.model_construct(category="bad", recommended_ttl_seconds=60)
    await _run(_ctx("search", _dec(True, False, True)), _hooks(calls, cls=bad_cls), use_sf=True)
    await asyncio.gather(sf.aclose(), batcher.aclose())
    want = ["exact", "exact", "miss", "bypass", "bypass", "bypass", "bypass", "miss"]
    assert [e.tier.value for e in sink.ev] == want and len(sink.us) == 2
    assert [u.event.provider for u in sink.us] == ["cache", "exa"] and "k1" in sink.ex
    assert all(e.query_preview is None for e in sink.ev if e.tier is _HT.BYPASS)
    assert sink.ev[5].bypass_reason == "cache_mode_live" and sink.us[1].trace_id == "b" * 32


async def test_orchestrate_singleflight_coalescing_and_isolation(monkeypatch) -> None:
    sink, batcher, sf, ttls, orig = *_sink(), _SF(), [], rt._emit_hit
    kw = dict(coalescer=sf, telemetry=batcher, observability=_obs("c" * 32))

    async def _pair(op, cls=_CLS, cached=True, prov="exa", k="k", ex=None):
        g, st, n = asyncio.Event(), asyncio.Event(), [0]
        h = _hooks(n, None, cls, cached, g, st, prov, k, ex)
        t1 = asyncio.create_task(rt.orchestrate_cached_call(_ctx(op), h, **kw))
        await st.wait()
        t2 = asyncio.create_task(rt.orchestrate_cached_call(_ctx(op), h, **kw))
        await asyncio.sleep(0)
        return g, n, t1, t2

    def _spy(c, m, d, *, coalesced=False):
        ttls.append(m.ttl_seconds) or orig(c, m, d, coalesced=coalesced)

    monkeypatch.setattr(rt, "_emit_hit", _spy)
    ps = [("search", 1, _CLS, "exa"), ("fetch", 1, None, " "), ("search", 0, _CLS, "exa")]
    for op, cached, cls, prov in ps:
        g, n, t1, t2 = await _pair(op, cls, bool(cached), prov, f"{op}{cached}")
        g.set()
        r1, r2 = await asyncio.gather(t1, t2)
        assert n[0] == 1 and not r1["f"] and r2["f"] and r1["items"] is not r2["items"]
    for who in ("lead", "fol"):
        g, n, t1, t2 = await _pair("search", k=who)
        victim, survivor = (t1, t2) if who == "lead" else (t2, t1)
        victim.cancel()
        with pytest.raises(asyncio.CancelledError):
            await victim
        g.set()
        assert (await survivor)["f"] is (who == "lead") and n[0] == 1
    g, n3, la, fa = await _pair("search", k="shared", ex=RuntimeError("up down"))
    rb = await rt.orchestrate_cached_call(_ctx(attr=_AT2), _hooks(nb := [0], k="shared"), **kw)
    g.set()
    for t in (la, fa):
        with pytest.raises(RuntimeError, match="up down"):
            await t
    assert rb == {"items": [1], "f": False} and nb[0] == 1 and n3[0] == 1
    await asyncio.gather(sf.aclose(), batcher.aclose())
    want = ["miss", "exact", "miss", "url", "miss", "miss", "miss", "exact", "miss", "miss"]
    assert [e.tier.value for e in sink.ev] == want and ttls == [600, 300, 600] and not sink.ex
    assert [u.event.provider for u in sink.us] == ["exa", "cache", "exa"]
    assert all(u.event.metadata["coalesced"] for u in sink.us)
