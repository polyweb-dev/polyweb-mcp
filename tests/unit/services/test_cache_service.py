"""Behavioral unit tests for CacheService L1 search, L2 hook, L3 fetch, and lifecycle."""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from functools import partial
from pathlib import Path
from uuid import uuid4

import pytest
from pydantic import AnyHttpUrl, TypeAdapter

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
_PS = f"project:{_ACC}:{_PROJ}"
_ATTR = om.ExecutionAttribution(project_id=_PROJ, actor_type=om.ActorType.HUMAN, actor_id=_ACC)
_UA, _HT, _M, _VT = TypeAdapter(AnyHttpUrl), cm.CacheHitTier, cm.CacheMode, cm.CacheVolatilityTier
_U1 = _UA.validate_python("https://example.com/art")
_UW = _UA.validate_python("https://en.wikipedia.org/wiki/Python")
_UL = _UA.validate_python("https://weather.com/forecast")
_RQ, _FQ, _CS = ct.SearchRequest, ct.FetchRequest, cm.CacheScope
_POL = cm.EffectiveCachePolicy(cache_scope=_CS.PROJECT, cache_semantic_enabled=True)
_Q_BP = "SELECT 1 FROM cache_events WHERE tier='bypass' AND query_preview IS NOT NULL"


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
    mk, sn, sr = _UA.validate_python, "Clean documentation about algorithms.", ct.SearchResult
    us = [mk(urls[i] if i < len(urls) else f"https://docs.example.com/p{i}") for i in range(n)]
    rs = [sr(title=f"D{i}", url=u, snippet=sn, published_at=pub) for i, u in enumerate(us)]
    u, k, op = Decimal("0.01"), ct.UnitKind.USD, ct.UsageOperation.SEARCH
    ev = ct.UsageEvent(provider=p, operation=op, units=u, unit_kind=k, observed_at=_T0)
    wf = [ct.ProviderTraceItem(provider=p)]
    return ct.SearchResponse(query=q, results=rs, provider=p, usage=ev, waterfall=wf)


def _fr(u=_U1, body="A" * 400, *, p="firecrawl", etag='"v1"', title="Guide"):
    md = {"etag": etag} if etag is not None else {}
    doc = ct.FetchedDocument(url=u, title=title, content=body, fetched_at=_T0, metadata=md)
    u0, k, op = Decimal("0.02"), ct.UnitKind.USD, ct.UsageOperation.FETCH
    ev = ct.UsageEvent(provider=p, operation=op, units=u0, unit_kind=k, observed_at=_T0)
    return ct.FetchResponse(provider=p, document=doc, usage=ev)


class _StubSem:
    def __init__(self, hits=(), *, fi=False, fc=False):
        self._h, self.indexed, self.fi, self.fc, self.closed = list(hits), [], fi, fc, False

    async def lookup_semantic(self, ctx, request, context_hash):
        if isinstance(nxt := self._h.pop(0) if self._h else None, Exception):
            raise nxt
        return nxt

    def schedule_index(self, entry, resp, policy):
        if self.fi:
            raise RuntimeError("idx")
        self.indexed.append(entry)

    def schedule_invalidate(self, keys, policy=None):
        return None

    async def record_usage_batch(self, entries):
        return 0

    async def aclose(self):
        self.closed = True
        if self.fc:
            raise RuntimeError("sem close")


def _mk(tmp, name, *, sem=None, iv=0.0, maint=True):
    st, cnt = SQLiteCacheStore(db := tmp / f"{name}.db"), [0]
    t = CacheTelemetryBatcher(event_sink=st, usage_sink=_StubSem(), touch_sink=st)
    cs, m, c = CacheService, (st if maint else None), lambda: _T0
    svc = cs(st, telemetry=t, maintenance=m, semantic=sem, clock=c, sweep_interval_seconds=iv)
    es = partial(svc.execute_search, account_id=_ACC, attribution=_ATTR, provider_key="e")
    ef = partial(svc.execute_fetch, account_id=_ACC, attribution=_ATTR, provider_key="fc")

    async def _run(is_f, arg, resp, *, pol=_POL, now=None, up=None, **rkw):
        async def _fn():
            cnt[0] += 1
            return resp

        if is_f:
            return await ef(_FQ(url=arg, **rkw), policy=pol, upstream=up or _fn)
        return await es(_RQ(query=arg, **rkw), policy=pol, upstream=up or _fn, now=now)

    return svc, st, db, t, partial(_run, False), partial(_run, True), cnt


async def _race(fn, a1, a2, resp, cnt, **kw):
    g, st = asyncio.Event(), asyncio.Event()

    async def _up():
        cnt[0] += 1
        st.set()
        await g.wait()
        return resp

    t1 = asyncio.create_task(fn(a1, None, up=_up, **kw))
    await st.wait()
    t2 = asyncio.create_task(fn(a2, None, up=_up, **kw))
    await asyncio.sleep(0)
    g.set()
    return await asyncio.gather(t1, t2)


async def test_l1_search_hit_slicing_scopes_and_bypasses(tmp_path: Path) -> None:
    svc, st, db, tel, rs, _, n = _mk(tmp_path, "s1")
    r1 = await rs("Python Sorting?", _sr("q", 5), limit=5)
    r2 = await rs("Python Sorting", _sr(), limit=2)
    assert n[0] == 1 and not r1.cache.cached and r2.cache.cached and r2.cache.tier is _HT.EXACT
    assert (len(r2.results), r2.query, r2.waterfall) == (2, "Python Sorting", [])
    assert r2.usage.unit_kind is ct.UnitKind.FREE
    assert (await rs("python sorting", _sr(), limit=2, cache_mode=_M.CACHED)).cache.cached
    with pytest.raises(rt.CacheOnlyMissError):
        await rs("unseen", _sr(), cache_mode=_M.CACHED)
    rl = await rs("python sorting", _sr(), cache_mode=_M.LIVE)
    assert n[0] == 2 and rl.cache.tier is _HT.BYPASS and rl.cache.ttl_seconds is None
    zdr = po.SearchProviderOptions(firecrawl=po.FirecrawlSearchOptions(enterprise=["zdr"]))
    hip = po.SearchProviderOptions(exa=po.ExaSearchOptions(compliance="hipaa"))
    for q, opt in (("zdr s", zdr), ("hip s", hip), ("ssn 123-45-6789", None)):
        assert (await rs(q, _sr(q, 1), provider_options=opt)).cache.tier is _HT.BYPASS
    await rs("empty", _sr("empty", 0))
    pa = _POL.model_copy(update={"cache_scope": _CS.ACCOUNT})
    pp = _POL.model_copy(update={"cache_scope": _CS.PROJECT_PRIVATE_WRITE})
    await rs("fb", _sr("fb", 4), pol=pa, limit=4)
    await rs("fb", _sr("fb", 3), limit=3)
    ch = cp.search_context_hash(_RQ(query="fb"), provider_key="e")
    pk = cp.exact_search_key(scope=_PS, normalized_query="fb", context_hash=ch)
    _sql(db, "UPDATE exact_search_cache SET payload_blob=? WHERE cache_key=?", (b"{bad", pk))
    c0, rfb = n[0], await rs("fb", _sr("fb", 3), pol=pp, limit=3)
    assert n[0] == c0 and len(rfb.results) == 3 and rfb.cache.cached
    nc = po.SearchProviderOptions(brave=po.BraveSearchOptions(no_cache=True))
    ch0 = cp.search_context_hash(_RQ(query="python sorting"), provider_key="e")
    ek = cp.exact_search_key(scope=_PS, normalized_query="python sorting", context_hash=ch0)
    await rs("python sorting", _sr(p="brave"), limit=1, provider_options=nc)
    assert (await st.get_exact_by_key(cache_key=ek, now=_T0)).provider == "brave"
    assert await st.set_entry_pinned(scope=_PS, kind="exact", cache_key=ek, pinned=True)
    await rs("python sorting", _sr(p="tav"), limit=1, provider_options=nc)
    assert (await st.get_exact_by_key(cache_key=ek, now=_T0)).provider == "brave"
    await tel.flush()
    assert not _sql(db, _Q_BP)
    ens, _ = await st.list_entries(now=_T0)
    assert all("123-45" not in e.label and "zdr s" not in e.label for e in ens)
    await svc.aclose()


async def test_reg07_coalescing_and_write_fail_open(tmp_path: Path) -> None:
    svc, st, db, tel, rs, rf, n = _mk(tmp_path, "c1")
    news = ("https://reuters.com/t/1", "https://bbc.com/n/2", "https://example.com/3")
    ld, fl = await _race(rs, "what is bfs", "What Is BFS?", _sr("q", 3, urls=news), n, limit=3)
    assert n[0] == 1 and ld is not fl and fl.query == "What Is BFS?"
    assert (ld.cache.category, ld.cache.ttl_seconds) == (_VT.DYNAMIC, 180)
    assert fl.cache.cached and fl.cache.ttl_seconds == 180 and fl.usage.metadata["coalesced"]
    sr_r = _sr("what is dfs", 2, urls=news[:2], pub=_T0 - _TD(minutes=5))
    rl, rf1 = await _race(rs, "what is dfs", "What Is DFS?", sr_r, n, limit=2)
    assert (rl.cache.category, rl.cache.ttl_seconds) == (_VT.REALTIME, 0)
    assert not rf1.cache.cached and rf1.query == "What Is DFS?"
    fl_ld, fl_f = await _race(rf, _U1, _U1, _fr(body="X" * 300, etag='"e7"'), n, max_chars=200)
    assert n[0] == 3 and fl_ld is not fl_f and fl_f.cache.cached and fl_f.cache.etag == '"e7"'
    assert len(fl_f.document.content) == 200 and fl_f.usage.metadata["coalesced"]
    _break(st, "put_exact", "put_document")
    _, f_fl = await _race(rf, _UW, _UW, _fr(_UW, body="Y" * 200), n, max_chars=50)
    r_s = await rs("wfail", _sr("wfail", 1), now=datetime(2026, 12, 12, 10, 0, 0))
    assert not f_fl.cache.cached and len(f_fl.document.content) == 50 and not r_s.cache.cached
    await tel.flush()
    assert ("miss", "dynamic") in _sql(db, "SELECT tier, category FROM cache_events")
    await svc.aclose()


async def test_l2_semantic_lookup_guards_indexing_and_fail_open(tmp_path: Path) -> None:
    svc, _, _, _, rs, _, _ = _mk(tmp_path, "s3", sem=(sem := _StubSem()))
    with pytest.raises(TypeError):
        _dyn(svc.set_semantic_engine, "not-a-hook")
    await rs("cache guide", _sr("cache guide", 3), limit=3)
    en, sh = sem.indexed[0], rt.SemanticLookupHit
    assert svc.semantic_engine is sem and en.entry_version >= 1
    up = ({"scope": "p:o"}, {"context_hash": "x"}, {"category": _VT.REALTIME}, {"cached_limit": 1})
    bads = [RuntimeError("embed"), None, *(sh(en.model_copy(update=u), _sr(), 0.95) for u in up)]
    svc.set_semantic_engine(_StubSem(bads))
    for i in range(len(bads)):
        assert not (await rs(f"sm {i}", _sr(f"sm {i}", 3), limit=3)).cache.cached
    br = _sr("cache guide", 3).model_copy(update={"provider": " "})
    hit = sh(en.model_copy(update={"provider": " "}), br, 0.94, 3.5, _HT.HYBRID)
    svc.set_semantic_engine(_StubSem([hit], fi=True))
    c = (r := await rs("invalidate cache", _sr("x", 1), limit=2)).cache
    assert (c.cached, c.tier, c.similarity, c.model_inference_ms) == (True, _HT.HYBRID, 0.94, 3.5)
    assert (c.matched_query, len(r.results), r.usage.provider) == ("cache guide", 2, "cache")
    await rs("idx fail", _sr("idx fail", 2), limit=2)
    await rs("no sem", _sr("q", 2), pol=_POL.model_copy(update={"cache_semantic_enabled": False}))
    await svc.aclose()


async def test_l3_fetch_hit_slicing_etag_bypasses_and_pinned(tmp_path: Path) -> None:
    svc, st, db, tel, _, rf, n = _mk(tmp_path, "f1")
    fp, tf = po.FetchProviderOptions, po.TinyfishFetchOptions
    o1, o2 = fp(tinyfish=tf(if_none_match='W/"v1"')), fp(tinyfish=tf(if_none_match='"v2"'))
    r1 = await rf(_U1, _fr(), max_chars=300)
    r2 = await rf(_U1, _fr(), max_chars=120, provider_options=o1)
    assert n[0] == 1 and r1.cache.etag == '"v1"' and r2.cache.cached and r2.cache.tier is _HT.URL
    assert len(r2.document.content) == 120 and r2.document.metadata["truncated"] is True
    r3 = await rf(_U1, _fr(etag='"v2"'), max_chars=120, provider_options=o2)
    assert n[0] == 2 and not r3.cache.cached and r3.cache.etag == '"v2"'
    assert (await rf(_U1, _fr(), cache_mode=_M.LIVE)).cache.tier is _HT.BYPASS and n[0] == 3
    with pytest.raises(rt.CacheOnlyMissError):
        await rf(_UW, _fr(), cache_mode=_M.CACHED)
    r_rt, r_ev = await rf(_UL, _fr(_UL)), await rf(_UW, _fr(_UW))
    assert (r_rt.cache.category, r_rt.cache.ttl_seconds) == (_VT.REALTIME, 0)
    assert (r_ev.cache.category, r_ev.cache.ttl_seconds) == (_VT.EVERGREEN, 604800)
    await rf(_UA.validate_python("https://cfblock.test/p"), _fr(body="Verify you are human"))
    assert (await st.list_entries(kind="document", query_filter="cfblock.test", now=_T0))[1] == 0
    cu = cp.canonical_fetch_url(_FQ(url=_UW))
    ph = cp.fetch_extraction_profile_hash(_FQ(url=_UW), provider_key="fc")
    dk = cp.document_fetch_key(scope=_PS, canonical_url=cu, extraction_profile_hash=ph)
    assert await st.set_entry_pinned(scope=_PS, kind="document", cache_key=dk, pinned=True)
    kl = fp(keenable=po.KeenableFetchOptions(live=True))
    await rf(_UW, _fr(_UW, p="exa"), provider_options=kl)
    sc = (_PS,)
    dr = await st.get_document(scopes=sc, cache_key_by_scope={_PS: dk}, now=_T0, record_hit=False)
    assert dr and dr.provider == "firecrawl"
    _sql(db, "UPDATE document_fetch_cache SET payload_blob=? WHERE cache_key=?", (b"{bad", dk))
    c0, _ = n[0], await rf(_UW, _fr(_UW))
    assert n[0] == c0 + 1
    await tel.flush()
    assert not _sql(db, _Q_BP)
    await svc.aclose()


async def test_lifecycle_validation_sweeper_and_aclose(tmp_path: Path) -> None:
    svc0, st0, *_ = _mk(tmp_path, "lc0", maint=False)
    for bad in (True, "1", -1.0, float("nan"), float("inf")):
        with pytest.raises(TypeError if isinstance(bad, (bool, str)) else ValueError):
            _dyn(CacheService, st0, sweep_interval_seconds=bad)
    assert await svc0.sweep_now(_POL) is None
    svc0.start(), await svc0.aclose(), await svc0.aclose(), svc0.start()
    svc, *_ = _mk(tmp_path, "lc1", sem=(sem := _StubSem(fc=True)), iv=0.005)
    svc.start(), svc.start()
    await asyncio.sleep(0.02)
    assert (res := await svc.sweep_now(_POL, now=_T0 + _TD(days=2))) and res.expired_removed >= 0
    await svc.aclose()
    assert sem.closed
    svc2, st2, *_ = _mk(tmp_path, "lc2", iv=10.0)
    _break(st2, "cleanup_expired_and_enforce_limits")
    assert await svc2.sweep_now(_POL) is None

    async def _task(crash):
        if crash:
            raise RuntimeError("sweeper crash")
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            await asyncio.sleep(0.01)
            raise

    svc2._sweep_task = asyncio.create_task(_task(True))
    await asyncio.sleep(0)
    await svc2.aclose()
    svc3, st3, *_ = _mk(tmp_path, "lc3", iv=10.0)
    svc3._sweep_task = asyncio.create_task(_task(False))
    await asyncio.sleep(0)
    ctask = asyncio.create_task(svc3.aclose())
    await asyncio.sleep(0)
    ctask.cancel()
    with pytest.raises(asyncio.CancelledError):
        await ctask
    await st3.aclose()
