"""Behavioral unit tests for CacheService L1 search, L2 hook, L3 fetch, and lifecycle."""

import asyncio
import sqlite3
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from functools import partial
from pathlib import Path
from uuid import uuid4

import pytest
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from pydantic import AnyHttpUrl, TypeAdapter

from polyweb.infrastructure.observability import OtelObservability
from polyweb.models import cache as cm
from polyweb.models import contracts as ct
from polyweb.models import observability as om
from polyweb.models import provider_options as po
from polyweb.persistence.cache.sqlite_store import SQLiteCacheStore
from polyweb.services import cache_policy as cp
from polyweb.services import cache_runtime as rt
from polyweb.services.cache_service import CacheService
from polyweb.services.cache_telemetry import CacheTelemetryBatcher

_T0, _TD, _ACC, _PROJ = datetime(2026, 12, 12, 10, 0, 0, tzinfo=UTC), timedelta, uuid4(), uuid4()
_PS, _AS, _U = f"project:{_ACC}:{_PROJ}", f"account:{_ACC}", TypeAdapter(AnyHttpUrl).validate_python
_ATTR = om.ExecutionAttribution(project_id=_PROJ, actor_type=om.ActorType.HUMAN, actor_id=_ACC)
_HT, _M, _VT, _CS = cm.CacheHitTier, cm.CacheMode, cm.CacheVolatilityTier, cm.CacheScope
_RQ, _FQ, _CLK = ct.SearchRequest, ct.FetchRequest, partial(datetime, 2026, 12, 12, 10, tzinfo=UTC)
_SR, _FD, _PT, _EV = ct.SearchResult, ct.FetchedDocument, ct.ProviderTraceItem, ct.UsageEvent
_UK, _UO, _D1, _D2 = ct.UnitKind, ct.UsageOperation, Decimal("0.01"), Decimal("0.02")
_U1, _UW = _U("https://example.com/art"), _U("https://en.wikipedia.org/wiki/Python")
_POL = cm.EffectiveCachePolicy(cache_scope=_CS.PROJECT, cache_semantic_enabled=True)
_PA = _POL.model_copy(update={"cache_scope": _CS.ACCOUNT})
_PP = _POL.model_copy(update={"cache_scope": _CS.PROJECT_PRIVATE_WRITE})


def _dyn(fn, *a, **kw):
    return fn(*a, **kw)


def _break(obj, *names):
    async def _boom(*_, **__):
        raise RuntimeError("injected failure")

    for name in names:
        setattr(obj, name, _boom)


def _sql(db, query, params=()):
    with sqlite3.connect(db) as conn:
        return conn.execute(query, params).fetchall()


def _sr(q="python sorting", n=3, *, p="exa", urls=(), pub=None):
    us = [_U(urls[i] if i < len(urls) else f"https://docs.example.com/p{i}") for i in range(n)]
    rs = [_SR(title=f"D{i}", url=x, snippet="Docs.", published_at=pub) for i, x in enumerate(us)]
    ev = _EV(provider=p, operation=_UO.SEARCH, units=_D1, unit_kind=_UK.USD, observed_at=_T0)
    return ct.SearchResponse(query=q, results=rs, provider=p, usage=ev, waterfall=[_PT(provider=p)])


def _fr(u=_U1, body="A" * 400, *, p="firecrawl", etag='"v1"', md=None):
    doc = _FD(url=u, title="Guide", content=body, fetched_at=_T0, metadata=md or {"etag": etag})
    ev = _EV(provider=p, operation=_UO.FETCH, units=_D2, unit_kind=_UK.USD, observed_at=_T0)
    return ct.FetchResponse(provider=p, document=doc, usage=ev)


class _StubSem:
    def __init__(self, hits=(), *, fi=False, fc=False, ev=None):
        self._h, self.idx, self.fi, self.fc, self.ev = list(hits), [], fi, fc, ev
        self.lookups = self.closes = 0

    async def lookup_semantic(self, *_a):
        self.lookups += 1
        if isinstance(nxt := self._h.pop(0) if self._h else None, Exception):
            raise nxt
        return nxt

    def schedule_index(self, entry, *_a):
        if self.fi:
            raise RuntimeError("idx")
        self.idx.append(entry)

    def schedule_invalidate(self, *_a, **_k): ...

    async def aclose(self):
        self.closes += 1
        _ = self.ev and (self.ev[1].set(), await self.ev[0].wait())
        if self.fc:
            raise RuntimeError("sem close")


def _mk(tmp, name, *, sem=None, iv=0.0, maint=True, obs=None, sp=None):
    st, cnt = SQLiteCacheStore(db := tmp / f"{name}.db"), [0]
    t, m = CacheTelemetryBatcher(event_sink=st, touch_sink=st), (st if maint else None)
    kw = dict(telemetry=t, maintenance=m, semantic=sem, observability=obs, sweep_policy=sp)
    svc = _dyn(CacheService, st, **kw, clock=_CLK, sweep_interval_seconds=iv)
    es = partial(svc.execute_search, account_id=_ACC, attribution=_ATTR, provider_key="e")
    ef = partial(svc.execute_fetch, account_id=_ACC, attribution=_ATTR, provider_key="fc")

    async def _run(is_f, arg, resp, *, pol=_POL, now=None, up=None, **rkw):
        async def _fn():
            return cnt.__setitem__(0, cnt[0] + 1) or resp

        if is_f:
            return await ef(_FQ(url=arg, **rkw), policy=pol, upstream=up or _fn)
        return await es(_RQ(query=arg, **rkw), policy=pol, upstream=up or _fn, now=now)

    return svc, st, db, t, partial(_run, False), partial(_run, True), cnt


async def test_l1_search_and_l3_fetch_hits_scopes_bypasses_and_pinned(tmp_path: Path) -> None:
    def _ek(q, s=_PS):
        ch = cp.search_context_hash(_RQ(query=q), provider_key="e")
        return cp.exact_search_key(scope=s, normalized_query=q, context_hash=ch)

    exp, tp = InMemorySpanExporter(), TracerProvider()
    tp.add_span_processor(SimpleSpanProcessor(exp))
    svc, st, db, tel, rs, rf, n = _mk(tmp_path, "s1", obs=OtelObservability(tp.get_tracer("t"), tp))
    r1 = await rs("Python Sorting?", _sr("q", 5), limit=5)
    r2 = await rs("Python Sorting", _sr(), limit=2)
    assert n[0] == 1 and not r1.cache.cached and r2.cache.cached and r2.cache.tier is _HT.EXACT
    assert (len(r2.results), r2.query, r2.waterfall, r2.usage.units) == (2, "Python Sorting", [], 0)
    at, ta = (sp := exp.get_finished_spans()[-1]).attributes or {}, om.TraceAttribute
    assert r2.usage.unit_kind is _UK.FREE and sp.name == om.TraceSpanName.CACHE_LOOKUP
    assert at[ta.CACHE_HIT_TIER] == "exact" and at[ta.CACHE_SAVINGS_USD] == "0.01"
    assert (await rs("python sorting", _sr(), limit=2, cache_mode=_M.CACHED)).cache.cached
    with pytest.raises(rt.CacheOnlyMissError):
        await rs("unseen", _sr(), cache_mode=_M.CACHED)
    zdr = po.SearchProviderOptions(firecrawl=po.FirecrawlSearchOptions(enterprise=["zdr"]))
    hip = po.SearchProviderOptions(exa=po.ExaSearchOptions(compliance="hipaa"))
    for q, opt in (("zdr s", zdr), ("hip s", hip), ("ssn 123-45-6789", None)):
        assert (await rs(q, _sr(q, 1), provider_options=opt)).cache.tier is _HT.BYPASS
    await rs("empty", _sr("empty", 0)), await rs("ppw only", _sr("ppw only", 2), pol=_PP, limit=2)
    gk, kp, ka = partial(st.get_exact_by_key, now=_T0), _ek("ppw only"), _ek("ppw only", _AS)
    assert await gk(cache_key=kp) is not None and await gk(cache_key=ka) is None
    await rs("fb", _sr("fb", 4), pol=_PA, limit=4), await rs("fb", _sr("fb", 3), limit=3)
    _sql(db, "UPDATE exact_search_cache SET payload_blob=? WHERE cache_key=?", (b"{bad", _ek("fb")))
    c0, rfb = n[0], await rs("fb", _sr("fb", 3), pol=_PP, limit=3)
    assert n[0] == c0 and len(rfb.results) == 3 and rfb.cache.cached
    q0, pin = "python sorting", partial(st.set_entry_pinned, scope=_PS, pinned=True)
    nc = po.SearchProviderOptions(brave=po.BraveSearchOptions(no_cache=True))
    k0, _ = _ek(q0), await rs(q0, _sr(p="brave"), limit=1, provider_options=nc)
    assert (await gk(cache_key=k0)).provider == "brave" and await pin(kind="exact", cache_key=k0)
    await rs(q0, _sr(p="tav"), limit=1, provider_options=nc)
    assert (await gk(cache_key=k0)).provider == "brave"
    fp, tf, n0 = po.FetchProviderOptions, po.TinyfishFetchOptions, n[0]
    o1, o2 = fp(tinyfish=tf(if_none_match='W/"v1"')), fp(tinyfish=tf(if_none_match='"v2"'))
    f1 = await rf(_U1, _fr(), max_chars=300)
    c2, d2 = (f2 := await rf(_U1, _fr(), max_chars=120, provider_options=o1)).cache, f2.document
    assert n[0] == n0 + 1 and f1.cache.etag == '"v1"' and c2.cached and c2.tier is _HT.URL
    assert len(d2.content) == 120 and d2.metadata["truncated"] is True
    f3 = await rf(_U1, _fr(etag='"v2"'), max_chars=120, provider_options=o2)
    assert n[0] == n0 + 2 and not f3.cache.cached and f3.cache.etag == '"v2"'
    assert (await rf(_U1, _fr(), cache_mode=_M.LIVE)).cache.tier is _HT.BYPASS and n[0] == n0 + 3
    with pytest.raises(rt.CacheOnlyMissError):
        await rf(_UW, _fr(), cache_mode=_M.CACHED)
    r_rt, r_ev = await rf(u := _U("https://weather.com/forecast"), _fr(u)), await rf(_UW, _fr(_UW))
    assert (r_rt.cache.category, r_rt.cache.ttl_seconds) == (_VT.REALTIME, 0)
    assert (r_ev.cache.category, r_ev.cache.ttl_seconds) == (_VT.EVERGREEN, 604800)
    await rf(_U("https://cfblock.test/p"), _fr(body="Verify you are human"))
    assert (await st.list_entries(kind="document", query_filter="cfblock.test", now=_T0))[1] == 0
    uq, kl, sc = _FQ(url=_UW), fp(keenable=po.KeenableFetchOptions(live=True)), (_PS,)
    cu, ph = cp.canonical_fetch_url(uq), cp.fetch_extraction_profile_hash(uq, provider_key="fc")
    dk = cp.document_fetch_key(scope=_PS, canonical_url=cu, extraction_profile_hash=ph)
    assert await pin(kind="document", cache_key=dk)
    await rf(_UW, _fr(_UW, p="exa"), provider_options=kl)
    dr = await st.get_document(scopes=sc, cache_key_by_scope={_PS: dk}, now=_T0, record_hit=False)
    assert dr and dr.provider == "firecrawl"
    _sql(db, "UPDATE document_fetch_cache SET payload_blob=? WHERE cache_key=?", (b"{bad", dk))
    assert (c1 := n[0]) >= 0 and await rf(_UW, _fr(_UW)) and n[0] == c1 + 1
    _, (ens, _) = await tel.flush(), await st.list_entries(now=_T0)
    assert not _sql(db, "SELECT 1 FROM cache_events WHERE tier='bypass' AND query_preview NOTNULL")
    assert all("123-45" not in e.label and "zdr s" not in e.label for e in ens)
    tp.shutdown(), await svc.aclose()


async def test_reg07_coalescing_and_write_fail_open(tmp_path: Path) -> None:
    svc, st, db, tel, rs, rf, n = _mk(tmp_path, "c1")

    async def _race(fn, a1, a2, resp, **kw):
        g, s = asyncio.Event(), asyncio.Event()

        async def _up():
            return n.__setitem__(0, n[0] + 1) or s.set() or (await g.wait() and resp)

        t1, _ = asyncio.create_task(fn(a1, None, up=_up, **kw)), await s.wait()
        t2, _ = asyncio.create_task(fn(a2, None, up=_up, **kw)), await asyncio.sleep(0)
        return g.set() or await asyncio.gather(t1, t2)

    news = ("https://reuters.com/t/1", "https://bbc.com/n/2", "https://example.com/3")
    ld, fl = await _race(rs, "what is bfs", "What Is BFS?", _sr("q", 3, urls=news), limit=3)
    assert n[0] == 1 and ld is not fl and fl.query == "What Is BFS?"
    assert (ld.cache.category, ld.cache.ttl_seconds) == (_VT.DYNAMIC, 180)
    assert fl.cache.cached and fl.cache.ttl_seconds == 180 and fl.usage.metadata["coalesced"]
    sr_r = _sr("what is dfs", 2, urls=news[:2], pub=_T0 - _TD(minutes=5))
    rl, rf1 = await _race(rs, "what is dfs", "What Is DFS?", sr_r, limit=2)
    assert (rl.cache.category, rl.cache.ttl_seconds) == (_VT.REALTIME, 0) and not rf1.cache.cached
    fl_ld, fl_f = await _race(rf, _U1, _U1, _fr(body="X" * 300, etag='"e7"'), max_chars=200)
    assert n[0] == 3 and fl_ld is not fl_f and fl_f.cache.cached and fl_f.cache.etag == '"e7"'
    assert len(fl_f.document.content) == 200 and fl_f.usage.metadata["coalesced"]
    bad_s = _sr("bs", 1).model_copy(update={"provider_metadata": {"x": object()}})
    bad_f = _fr(_UW, md={"x": object()})
    assert not (await rs("bs", bad_s)).cache.cached and not (await rf(_UW, bad_f)).cache.cached
    _break(st, "put_exact", "put_document")
    _, f_fl = await _race(rf, _UW, _UW, _fr(_UW, body="Y" * 200), max_chars=50)
    r_s = await rs("wfail", _sr("wfail", 1), now=datetime(2026, 12, 12, 10, 0, 0))
    assert not f_fl.cache.cached and len(f_fl.document.content) == 50 and not r_s.cache.cached
    await tel.flush(), await svc.aclose()
    assert ("miss", "dynamic") in _sql(db, "SELECT tier, category FROM cache_events")


async def test_l2_semantic_lookup_guards_indexing_and_fail_open(tmp_path: Path) -> None:
    svc, st, db, tel, rs, _, _ = _mk(tmp_path, "s3", sem=(sem := _StubSem()))
    with pytest.raises(TypeError):
        _dyn(svc.set_semantic_engine, "not-a-hook")
    await rs("cache guide", _sr("cache guide", 3), limit=3)
    en, sh, nan, inf = sem.idx[0], rt.SemanticLookupHit, float("nan"), float("inf")
    assert svc.semantic_engine is sem and en.entry_version >= 1
    u1 = ({"scope": "p:o"}, {"context_hash": "x"}, {"category": _VT.REALTIME}, {"cached_limit": 1})
    u2 = ({"account_id": uuid4()}, {"project_id": uuid4()}, {"operation": "fetch"})
    n1 = ((1.0000001, None), (-0.01, None), (nan, None), (inf, None), (True, None))
    n2 = ((0.95, -1.0), (0.95, nan), (0.95, inf), (0.95, True))
    b1 = [RuntimeError("e"), None, *(sh(en.model_copy(update=u), _sr(), 0.95) for u in u1 + u2)]
    svc.set_semantic_engine(_StubSem(bs := [*b1, *(sh(en, _sr(), s, m) for s, m in n1 + n2)]))
    for i in range(len(bs)):
        assert not (await rs(f"sm {i}", _sr(f"sm {i}", 3), limit=3)).cache.cached
    assert await tel.flush() is None and not _sql(db, "SELECT 1 FROM cache_events WHERE hit=1")
    ah = sh(en.model_copy(update={"scope": _AS, "project_id": uuid4()}), _sr(), 0.92)
    br = _sr("cache guide", 3).model_copy(update={"provider": " "})
    hit = sh(en.model_copy(update={"provider": " "}), br, 0.94, 3.5, _HT.HYBRID)
    svc.set_semantic_engine(_StubSem([ah, hit], fi=True))
    assert (await rs("shared hit", _sr("x", 1), pol=_PA, limit=2)).cache.cached
    c = (r := await rs("invalidate cache", _sr("x", 1), limit=2)).cache
    assert (c.cached, c.tier, c.similarity, c.model_inference_ms) == (True, _HT.HYBRID, 0.94, 3.5)
    assert (c.matched_query, len(r.results), r.usage.provider) == ("cache guide", 2, "cache")
    p_no = _POL.model_copy(update={"cache_semantic_enabled": False})
    await rs("idx fail", _sr("idx fail", 2), limit=2), await rs("no sem", _sr("q", 2), pol=p_no)
    _break(st, "get_exact", "put_exact"), svc.set_semantic_engine(sl := _StubSem())
    rl = await rs("live", _sr(), cache_mode=_M.LIVE)
    assert rl.cache.tier is _HT.BYPASS and rl.cache.ttl_seconds is None and not sl.lookups
    assert not sl.idx and await svc.aclose() is None


async def test_lifecycle_validation_sweeper_and_aclose(tmp_path: Path) -> None:
    svc0, st0, *_ = _mk(tmp_path, "lc0", maint=False)
    for bad in (True, "1", -1.0, float("nan"), float("inf")):
        with pytest.raises(TypeError if isinstance(bad, (bool, str)) else ValueError):
            _dyn(CacheService, st0, sweep_interval_seconds=bad)
    _break(st0, "cleanup_expired_and_enforce_limits")
    svc0._sweep_task = asyncio.create_task(st0.cleanup_expired_and_enforce_limits())
    assert await svc0.sweep_now(_POL) is None and await asyncio.sleep(0) is None
    svc0.start(), await svc0.aclose(), await svc0.aclose(), svc0.start()
    ev, pc, ev1 = asyncio.Event(), [0], (asyncio.Event(), asyncio.Event())
    svc3, st3, _, tel3, *_ = _mk(tmp_path, "lc3", sem=(sem3 := _StubSem(ev=ev1)), iv=10.0)
    tc, otc = [0], tel3.aclose

    def _fp():
        pc[0] += 1
        if pc[0] == 1:
            raise RuntimeError("transient")
        return asyncio.sleep(0, result=_POL) if pc[0] == 3 else (pc[0] > 3 and ev.set()) or _POL

    async def _slow():
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            await asyncio.sleep(0.01)
            raise

    async def _canc(coro, wait=None):
        t, _ = asyncio.create_task(coro), await (wait.wait() if wait else asyncio.sleep(0))
        t.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t

    async def _tc():
        return tc.__setitem__(0, tc[0] + 1) or await otc()

    svc, st1, *_ = _mk(tmp_path, "lc1", sem=(sem := _StubSem(fc=True)), iv=0.005, sp=_fp)
    svc.start(), svc.start(), await asyncio.wait_for(ev.wait(), timeout=1.0)
    assert pc[0] >= 4 and svc._sweep_task and not svc._sweep_task.done()
    assert (res := await svc.sweep_now(_POL, now=_T0 + _TD(days=2))) and res.expired_removed >= 0
    _break(st1, "cleanup_expired_and_enforce_limits")
    assert await svc.sweep_now(_POL) is None and await svc.aclose() is None and sem.closes == 1
    tel3.aclose, svc3._sweep_task = _tc, asyncio.create_task(_slow())
    assert await svc.sweep_now(_POL) is None and await asyncio.sleep(0) is None
    assert await _canc(svc3.aclose()) is None and tc[0] == 0
    assert await _canc(svc3.aclose(), ev1[1]) is None
    sem3.ev = (g2 := asyncio.Event(), s2 := asyncio.Event())
    r1, _ = asyncio.create_task(svc3.aclose()), await s2.wait()
    r2, _ = asyncio.create_task(svc3.aclose()), await asyncio.sleep(0)
    assert not r2.done() and g2.set() is None and await asyncio.gather(r1, r2) == [None, None]
    assert tc[0] == 1 and sem3.closes == 2
    with pytest.raises(RuntimeError):
        await st3.list_entries(now=_T0)


async def test_serper_scholar_and_patents_preserve_evergreen_tier_through_refine(
    tmp_path: Path,
) -> None:
    svc, st, _, _, rs, _, _ = _mk(tmp_path, "serper_ev")
    pol = _POL.model_copy(
        update={
            "cache_ttl_seconds": 600,
            "cache_ttl_dynamic_seconds": 180,
            "cache_ttl_evergreen_seconds": 604800,
        }
    )
    for stype in ("scholar", "patents"):
        opts = po.SearchProviderOptions(serper=po.SerperSearchOptions(search_type=stype))
        res = await rs(
            f"distributed consensus {stype}", _sr(p="serper"), pol=pol, provider_options=opts
        )
        assert (res.cache.category, res.cache.ttl_seconds) == (_VT.EVERGREEN, 604800)
        hit = await rs(
            f"distributed consensus {stype}", _sr(p="serper"), pol=pol, provider_options=opts
        )
        assert hit.cache.cached and (hit.cache.category, hit.cache.ttl_seconds) == (
            _VT.EVERGREEN,
            604800,
        )

    # Result signals still tighten scholar from EVERGREEN -> DYNAMIC
    sch = po.SearchProviderOptions(serper=po.SerperSearchOptions(search_type="scholar"))
    news = ("https://reuters.com/t/1", "https://bbc.com/n/2", "https://example.com/3")
    tight = await rs(
        "distributed consensus fresh", _sr(p="serper", urls=news), pol=pol, provider_options=sch
    )
    assert (tight.cache.category, tight.cache.ttl_seconds) == (_VT.DYNAMIC, 180)

    # Live query, dynamic query, and tight tbs still override scholar EVERGREEN
    live = await rs("stock price today", _sr(p="serper"), pol=pol, provider_options=sch)
    dyn = await rs("latest release notes", _sr(p="serper"), pol=pol, provider_options=sch)
    tbs_d = po.SearchProviderOptions(
        serper=po.SerperSearchOptions(search_type="scholar", tbs="qdr:d")
    )
    rec = await rs("distributed consensus tbs", _sr(p="serper"), pol=pol, provider_options=tbs_d)
    assert (live.cache.category, live.cache.ttl_seconds) == (_VT.REALTIME, 0)
    assert (dyn.cache.category, dyn.cache.ttl_seconds) == (_VT.DYNAMIC, 180)
    assert (rec.cache.category, rec.cache.ttl_seconds) == (_VT.REALTIME, 0)
    entries, _ = await st.list_entries(kind="exact", now=_T0)
    by_q = {e.label: e for e in entries}
    assert by_q["distributed consensus scholar"].category is _VT.EVERGREEN
    assert by_q["distributed consensus patents"].category is _VT.EVERGREEN
    await svc.aclose()
