"""Unit tests for SemanticCacheEngine: hot-swap, hybrid lookup, TLA-06, lifecycle."""

import asyncio
import math
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from pydantic import AnyHttpUrl

from polyweb.adapters import cache_classifier as cc
from polyweb.adapters import cache_embedding as ce
from polyweb.adapters import cache_reranker as cr
from polyweb.models import cache as cm
from polyweb.models import contracts as ct
from polyweb.models import observability as om
from polyweb.persistence import cache as pc
from polyweb.services import cache_runtime as rt
from polyweb.services import cache_semantic as sem
from polyweb.services import cache_semantic_core as core

_T0, _Q = datetime(2026, 12, 12, 12, 0, tzinfo=UTC), "python 3.12 guide"
_ACC, _PRJ = uuid4(), uuid4()
_PS, _AS = f"project:{_ACC}:{_PRJ}", f"account:{_ACC}"
_ATTR = om.ExecutionAttribution(project_id=_PRJ, actor_type=om.ActorType.HUMAN, actor_id=_ACC)
_M, _T, _H, _B = cm.CacheRetrievalMode, cm.CacheVolatilityTier, cm.CacheHitTier, cm.CacheBackendKind
_EB, _RB, _CB = cm.EmbeddingBackendKind, cm.RerankBackendKind, cm.ClassifierBackendKind
_REQ = ct.SearchRequest(query=_Q, limit=2)
_R = ct.SearchResult(title="R", url=AnyHttpUrl("https://docs.python.org/3/"), snippet="G")
_RESP = ct.SearchResponse(query=_Q, results=[_R, _R], provider="exa")
_OV = {"emb": "embedding", "vec": "vector_store", "rr": "reranker", "clf": "classifier"}


def _eng(s, **kw) -> sem.SemanticCacheEngine:
    m = {f"{_OV[k]}_override" if k in _OV else k: v for k, v in kw.items()}
    return sem.SemanticCacheEngine(s, **m)


def _ent(k="k1", *, ver=1, cat=_T.SEMI_STATIC, **kw) -> cm.ExactCacheEntry:
    a = {"cache_key": k, "scope": _PS, "project_id": _PRJ, "account_id": _ACC, "provider": "exa"}
    b = {"payload_json": _RESP.model_dump_json(), "payload_bytes": 10, "category": cat}
    c = {"created_at": _T0, "expires_at": _T0 + timedelta(seconds=300), "last_accessed_at": _T0}
    d = {"operation": "search", "normalized_query": _Q, "raw_query": _Q, "context_hash": "ch1"}
    e = {"cached_limit": 5, "entry_version": ver}
    return cm.ExactCacheEntry.model_validate(a | b | c | d | e | kw)


def _pol(**kw: object) -> cm.EffectiveCachePolicy:
    a = {"cache_semantic_enabled": True, "retrieval_mode": _M.HYBRID, "embedding_backend": _EB.TEI}
    b = {"embedding_base_url": "http://e:8080", "embedding_dimensions": 64}
    return cm.EffectiveCachePolicy.model_validate(a | b | {"cache_rerank_verify": True} | kw)


def _ctx(pol, *, scopes=(_PS,), now=_T0) -> rt.CallContext:
    d = {"allow_read": True, "allow_write": True, "allow_semantic": True, "read_scopes": scopes}
    dec = cm.CachePolicyDecision.model_validate(d)
    return rt.CallContext("search", pol, dec, _ACC, _ATTR, 0.0, now)


def _dm(k, s, *, sc=_PS, rq=_Q) -> cm.SemanticMatch:
    a = {"entry_id": k, "exact_key": k, "scope": sc, "normalized_query": rq, "raw_query": rq}
    return cm.SemanticMatch.model_validate(a | {"score": s})


class _Fake:
    def __init__(self, entries=None, sparse=None, **kw):
        g = kw.get
        self.entries, self.sparse = dict(entries or {}), list(sparse or [])
        self.hits, self.score, self.res = list(g("hits", ())), g("score", 0.95), g("res")
        self.vals, self.err, self.hook = dict(g("vals", {})), g("err", False), g("hook")
        self.ptrs, self.del_ver, self.del_keys, self.fail = {}, [], [], set()
        self.calls, self.closed, self.seen = 0, 0, []

    async def _go(self, tag="", arg=None, **_k):
        if self.hook is not None and asyncio.iscoroutine(r := self.hook(arg)):
            await r
        if tag in self.fail or (tag == "e" and self.err):
            raise RuntimeError(tag)

    ensure_ready = _go

    def _m(self, ck, ev, ip=False):
        c = self.entries.get(ck)
        return None if c is None or (not ip and c.pinned) or (ev and c.entry_version != ev) else c

    async def get(self, name):
        return self.seen.append(name) or await self._go("e", name) or self.vals.get(name)

    async def get_exact_by_key(self, *, cache_key, now, **_k):
        return await self._go("get") or (now.tzinfo and self.entries.get(cache_key))

    async def search_fts(self, *, now, **_k):
        return await self._go("fts") or (list(self.sparse) if now.tzinfo else None)

    async def update_exact_classification(self, **k):
        c = self._m(ck := k["cache_key"], k.get("expected_entry_version"))
        u = {"category": k["category"], "expires_at": k["expires_at"]}
        return c is not None and self.entries.__setitem__(ck, c.model_copy(update=u)) is None

    async def delete_exact_by_key(self, ck, **k):
        c = self._m(ck, k.get("expected_entry_version"), k.get("include_pinned", True))
        return c is not None and self.entries.pop(ck) is not None

    async def upsert_pointer(self, p, **_k):
        return self.ptrs.__setitem__(p.entry_id, p) is None and await self._go("", p) is None

    async def query_similar(self, **_k):
        return await self._go("q") or list(self.hits)

    async def delete_by_keys(self, keys):
        return await self._go("del") or self.del_keys.append(list(keys)) or len(keys)

    async def delete_if_version(self, *, entry_id, expected_entry_version):
        await self._go("dv"), self.del_ver.append((entry_id, expected_entry_version))
        p = self.ptrs.get(entry_id)
        return bool(p and p.entry_version == expected_entry_version and self.ptrs.pop(entry_id))

    async def embed_one(self, text):
        return await self._go("e", text) or [1.0, 0.0, 0.0, 0.0]

    async def score_equivalence(self, a, b):
        return setattr(self, "calls", self.calls + 1) or await self._go("e") or self.score

    async def classify(self, q, **_k):
        return await self._go("e" if (self.err or self.res is None) else "") or self.res

    async def aclose(self):
        return setattr(self, "closed", self.closed + 1) or await self._go("close")


async def test_init_builders_vault_slots_and_ssrf(tmp_path: Path) -> None:
    l1, sql = _Fake(), pc.SQLiteCacheStore(tmp_path / "vec.db")
    bad = (({"allow_private_endpoints": 1}, TypeError), ({"max_background_tasks": True}, TypeError))
    for kw, exc in (*bad, ({"max_background_tasks": 0}, ValueError)):
        with pytest.raises(exc):
            _eng(l1, **kw)
    http = httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200)))
    sec = _Fake(vals={core.vault_slot_name(s, 3): f"t-{s}" for s in core.VAULT_SERVICES})
    eng = _eng(sql, secret_store=sec, http_client=http)
    ep = _eng(l1, secret_store=_Fake(err=True), allow_private_endpoints=False, http_client=http)
    en, u, n = _eng(l1, http_client=http), "http://127.0.0.1:8080", type(None)
    assert isinstance(eng, rt.SemanticEngineHook) and "SemanticCacheEngine" in sem.__all__
    d = {"backend": _B.QDRANT, "qdrant_url": u, "embedding_backend": _EB.OPENAI_COMPAT}
    d |= {"embedding_base_url": u, "embedding_model": "m1", "rerank_backend": _RB.TEI}
    d |= {"rerank_base_url": u, "classifier_backend": _CB.SYSTEMONE_HTTP, "classifier_base_url": u}
    pf, fe = _pol(**(d | {"vault_revision": 3})), _pol(embedding_backend=_EB.FASTEMBED)
    pu = _pol(backend=_B.QDRANT, qdrant_url=None, embedding_backend=_EB.OPENAI_COMPAT)
    t_q = (pc.QdrantVectorCacheStore, ce.OpenAICompatibleEmbeddingAdapter)
    t_a = (cr.HttpRerankerAdapter, cc.OpenRouterJevClassifierAdapter)
    t_fe = (pc.SQLiteVectorCacheStore, ce.FastEmbedAdapter, n, n)
    for e, p, x in ((eng, pf, t_q + t_a), (eng, fe, t_fe), (ep, pf, (n,) * 4), (en, pu, (n,) * 4)):
        async with e._runtime_lease(p) as r:
            assert r is not None and (type(r.vector_store), type(r.embedder)) == x[:2]
            assert (type(r.reranker), type(r.classifier)) == x[2:]
    assert sec.seen == [f"cache.{s}.r3" for s in core.VAULT_SERVICES]
    await asyncio.gather(*(x.aclose() for x in (eng, ep, en, http, sql)))


async def test_runtime_hotswap_and_invalidate(monkeypatch: pytest.MonkeyPatch) -> None:
    st, rel, created = asyncio.Event(), asyncio.Event(), []
    sec = _Fake(vals={"cache.qdrant.r1": "k1"}, hook=lambda _: (st.set(), rel.wait())[1])
    eng = _eng(_Fake(), secret_store=sec)

    async def _mk(pol):
        await eng._secret("qdrant", pol.vault_revision), created.append(v := _Fake())
        return (len(created) == 1 and v.fail.add("close")) or v

    monkeypatch.setattr(eng, "_build_vec", _mk)
    d = {"backend": _B.QDRANT, "qdrant_url": "http://q:6333", "embedding_backend": _EB.NONE}
    p1, p2 = _pol(**(d | {"vault_revision": 1})), _pol(**(d | {"vault_revision": 2}))
    p3 = _pol(**(d | {"embedding_backend": _EB.TEI, "vault_revision": 3}))
    t1, _ = asyncio.create_task(eng._ensure_runtime(p1)), await st.wait()
    t2, _ = asyncio.create_task(eng._ensure_runtime(p1)), await asyncio.sleep(0)
    b1a, b1b = rel.set() or await asyncio.gather(t1, t2)
    assert b1a and b1b and b1a.core is b1b.core and len(created) == 1 and b1a.core.in_flight == 2
    b2 = setattr(sec, "hook", None) or await eng._ensure_runtime(p2)
    assert b2 and len(created) == 2 and created[0].closed == 0 and await b1a.release() is None
    assert created[0].closed == 0 and await b1b.release() is None and await b2.release() is None
    created[1].hook = lambda _: (st.set(), rel.wait())[1]
    for pol, want in ((p1, ""), (p3, "cache.embedding.r3")):
        st.clear(), rel.clear()
        sec.hook = lambda n, w=want: (st.set(), rel.wait())[1] if n == w else None
        t, _ = asyncio.create_task(eng._ensure_runtime(pol)), await st.wait()
        with pytest.raises(asyncio.CancelledError):
            t.cancel(), await t
    assert eng._core_runtime and eng._core_runtime.in_flight == 0 and created[0].closed == 1
    b3 = await eng._ensure_runtime(p1)
    assert b3 and created[3].closed == 1 and await eng.invalidate_runtime() is None
    assert created[2].closed == 0 and await b3.release() is None
    st.clear(), rel.clear(), setattr(sec, "hook", lambda _: (st.set(), rel.wait())[1])
    tl, _ = asyncio.create_task(eng.lookup_semantic(_ctx(p2), _REQ, "ch1")), await st.wait()
    ta, _ = asyncio.create_task(eng.aclose()), await asyncio.sleep(0)
    assert rel.set() is None and await tl is None and await ta is None and created[2].closed == 1
    assert created[4].closed == 1 and await eng._index_entry(_ent(), p1) is None


async def test_hybrid_lookup_zones_guards_and_fail_open() -> None:
    r1 = [("sc", "scope", "project:x:y"), ("pr", "project_id", uuid4()), ("lm", "cached_limit", 1)]
    r2 = [("ac", "account_id", uuid4()), ("rt", "cat", _T.REALTIME), ("js", "payload_json", "{")]
    bad = {k: _ent(k, **{f: v}) for k, f, v in r1 + r2}
    sp_d = {"exact_key": "k_ok", "scope": _PS, "normalized_query": _Q, "raw_query": _Q}
    ok = {"k_ok": _ent("k_ok"), "k_acc": _ent("k_acc", scope=_AS, project_id=uuid4())}
    l1 = _Fake(ok | bad, [cm.SparseMatch.model_validate(sp_d | {"bm25_score": 4.0})])
    emb, vec, rr = _Fake(), _Fake(), _Fake(score=0.95)
    eng, p_d = _eng(l1, emb=emb, rr=rr, vec=vec), _pol(retrieval_mode=_M.DENSE)
    lk, bh = eng.lookup_semantic, [_dm(k, 0.99, sc=e.scope) for k, e in bad.items()]
    h_lex = [_dm("k_l", 0.99, rq="python 3.13 guide"), _dm("lm", 0.90), _dm("k_ok", 0.90)]
    p_bm, p_ex = _pol(retrieval_mode=_M.BM25), _pol(retrieval_mode=_M.EXACT_ONLY)
    p_nr = _pol(retrieval_mode=_M.DENSE, cache_rerank_verify=False)
    p_no = _pol(embedding_backend=_EB.NONE, retrieval_mode=_M.DENSE)
    k98, k90, qb = [_dm("k_ok", 0.98)], [_dm("k_ok", 0.90)], ct.SearchRequest(query="?")
    o1 = [(_pol(), k98, (_PS,), datetime(2026, 12, 12, 12, 0), _H.HYBRID, "k_ok")]
    o2 = [(p_d, h_lex, (_PS,), _T0, _H.SEMANTIC, "k_ok"), (p_bm, [], (_PS,), _T0, _H.BM25, "k_ok")]
    o3 = [(p_d, [*bh[4:], _dm("k_acc", 0.99, sc=_AS)], (_PS, _AS), _T0, _H.SEMANTIC, "k_acc")]
    for pol, hits, scs, now, tier, key in o1 + o2 + o3:
        vec.hits = hits
        h = await lk(_ctx(pol, scopes=scs, now=now), _REQ, "ch1")
        assert h is not None and h.tier is tier and h.entry.cache_key == key
    assert rr.calls == 2
    dup, bd = [_dm("k_ok", 0.98, sc=_PS), _dm("k_ok", 0.97, sc=_AS)], [_dm("k_m", 0.99), *bh[:4]]
    m1 = [(p_nr, _REQ, set(), k90), (p_bm, _REQ, {"low"}, []), (p_ex, _REQ, set(), k98)]
    m2 = [(_pol(), qb, set(), k98), (p_d, _REQ, {"emb"}, k98), (_pol(), _REQ, {"q", "fts"}, k98)]
    m3 = [(p_d, _REQ, {"rr"}, k90), (p_d, _REQ, {"nan"}, k90), (p_d, _REQ, set(), dup)]
    m4 = [(p_d, _REQ, {"get"}, k98), (p_no, _REQ, set(), k98), (p_d, _REQ, set(), bd)]
    for pol, rq, errs, hits in m1 + m2 + m3 + m4:
        emb.err, rr.err, vec.fail, l1.fail, vec.hits = "emb" in errs, "rr" in errs, errs, errs, hits
        rr.score = math.nan if "nan" in errs else (0.5 if "low" in errs else 0.95)
        assert await lk(_ctx(pol), rq, "ch1") is None
    assert await eng.aclose() is None and await lk(_ctx(_pol()), _REQ, "ch1") is None


async def test_tla06_reclassification_and_guarded_indexing() -> None:
    async def _run(e, ent, pol=None):
        e.schedule_index(ent, _RESP, pol or _pol()), await e.drain()

    e1, e2, vec, l1 = _ent(ver=1), _ent(ver=2), _Fake(), _Fake({"k1": _ent(ver=1)})
    a = {"category": _T.EVERGREEN, "sub_category": "d", "recommended_ttl_seconds": 600}
    b = {"confidence": 0.9, "source": _CB.SYSTEMONE_HTTP, "reason": "e", "cacheable": True}
    ev = cm.ClassificationResult.model_validate(a | b)
    rt_c, clf = ev.model_copy(update={"category": _T.REALTIME, "cacheable": False}), _Fake(res=ev)
    eng = _eng(l1, clock=lambda: datetime(2026, 12, 12, 12, 0), emb=_Fake(), clf=clf, vec=vec)
    assert await _run(eng, e1) is None and vec.ptrs["k1"].entry_version == 1
    assert vec.ptrs["k1"].category is _T.EVERGREEN
    l1.entries["k1"], clf.res = e2, rt_c
    assert await _run(eng, e1) is None and l1.entries["k1"].entry_version == 2
    assert ("k1", 1) in vec.del_ver and vec.fail.add("dv") is None
    assert await _run(eng, e2) is None and "k1" not in l1.entries
    await _run(eng_nv := _eng(_Fake({"k1": e1}), clf=_Fake(res=rt_c)), e1)
    l1.entries["k1"], clf.res = e2, ev
    assert await _run(eng, e1) is None and l1.entries["k1"].category is _T.SEMI_STATIC
    clf.err, g1, g2, n = True, asyncio.Event(), asyncio.Event(), 0

    async def _on_up(_p):
        nonlocal n
        if (n := n + 1) == 1:
            g1.set(), await g2.wait(), l1.entries.pop("k1", None)

    vec.fail, vec.hook = set(), _on_up
    eng.schedule_index(e2, _RESP, _pol()), await g1.wait(), eng.schedule_index(e2, _RESP, _pol())
    assert await asyncio.sleep(0) is None and eng._key_locks["k1"][1] == 2 and g2.set() is None
    assert await eng.drain() is None and "k1" not in vec.ptrs and ("k1", 2) in vec.del_ver
    l1.entries["k1"], vec.hook, clf.err = e1.model_copy(update={"pinned": True}), None, False
    for res in (ev, rt_c):
        clf.res, n_del = res, len(vec.del_ver)
        assert await _run(eng, e1) is None and "k1" in l1.entries and len(vec.del_ver) == n_del
        assert vec.ptrs["k1"].pinned and vec.ptrs["k1"].category is _T.SEMI_STATIC
    l1.entries["k2"], p_bm = (k2 := _ent("k2")), _pol(retrieval_mode=_M.BM25)
    eng2 = _eng(l1, emb=_Fake(hook=lambda _: l1.entries.pop("k2", None)), vec=vec)
    sk = [(k2, _pol()), (_ent("k_g"), _pol()), (_ent("k2", cat=_T.REALTIME), _pol()), (k2, p_bm)]
    for ent, pol in (*sk, (k2, _pol(embedding_backend=_EB.NONE))):
        eng2.schedule_index(ent, _RESP, pol)
    assert await eng2.drain() is None and "k2" not in vec.ptrs
    await asyncio.gather(*(e.aclose() for e in (eng, eng_nv, eng2)))


async def test_bounded_queue_invalidation_and_aclose() -> None:
    st, never, l1, vec = asyncio.Event(), asyncio.Event(), _Fake({"k1": _ent()}), _Fake()
    emb = _Fake(hook=lambda _: (st.set(), never.wait())[1])
    eng = _eng(l1, max_background_tasks=1, emb=emb, vec=vec)
    eng.schedule_index(_ent(), _RESP, _pol()), await st.wait()
    assert eng.schedule_index(_ent(), _RESP, _pol()) is None and len(eng._tasks) == 1
    eng.schedule_invalidate(["k_sat"], _pol()), await asyncio.gather(*list(eng._inv_tasks))
    await eng.aclose(), eng.schedule_invalidate(["k1"]), l1.fail.add("p")

    async def _p(ok):
        return await (asyncio.sleep(0) if ok else l1._go("p")) or _pol(embedding_backend=_EB.NONE)

    ei, ec = _eng(l1, policy_loader=lambda: _p(False), vec=vec), _eng(l1)
    ew, er = _eng(l1, policy_loader=lambda: _p(True), vec=vec), _eng(l1, vec=vec)
    b_er = await er._ensure_runtime(_pol())
    assert b_er is not None and await b_er.release() is None
    inv = [(ei, [""], None, 0), (ei, ["k1", "k1"], None, 0), (ei, ["k2"], _pol(), 1)]
    for e, k, p, fd in (*inv, (ec, ["k3"], None, 1), (ew, ["k4"], None, 0), (er, ["k5"], None, 0)):
        setattr(vec, "fail", {"del"} if fd else set()), e.schedule_invalidate(k, p), await e.drain()
    assert vec.del_keys == [["k_sat"], ["k1"], ["k4"], ["k5"]]
    await asyncio.gather(*(e.aclose() for e in (ei, ec, ew, er)))


async def test_split_core_and_aux_runtimes_eviction_and_keyless_sentinel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    u = "http://127.0.0.1:9"
    sec = _Fake(
        vals={
            "cache.qdrant.r1": "kq",
            "cache.embedding.r1": "ke",
            "cache.rerank.r1": "k-sys-rr",
            "cache.project.p1.rerank.r2": "k-p1-rr",
            "cache.project.p2.classifier.r1": "k-p2-clf",
        }
    )
    http = httpx.AsyncClient()
    eng = _eng(_Fake(), secret_store=sec, http_client=http)
    base = {
        "backend": _B.QDRANT,
        "qdrant_url": u,
        "qdrant_collection": "poly_sem",
        "embedding_backend": _EB.OPENAI_COMPAT,
        "embedding_base_url": u,
        "embedding_model": "embed-v1",
        "embedding_dimensions": 512,
        "vault_revision": 1,
    }
    p_a = _pol(
        **(
            base
            | {
                "rerank_backend": _RB.OPENAI_COMPAT,
                "rerank_base_url": "http://127.0.0.1:10",
                "rerank_model": "rr-a",
                "rerank_vault_slot": "cache.project.p1.rerank.r2",
            }
        )
    )
    p_b = _pol(
        **(
            base
            | {
                "rerank_backend": _RB.TEI,
                "rerank_base_url": "http://127.0.0.1:11",
                "rerank_vault_slot": "",
                "classifier_backend": _CB.SYSTEMONE_HTTP,
                "classifier_base_url": "http://127.0.0.1:12",
                "classifier_vault_slot": "cache.project.p2.classifier.r1",
            }
        )
    )
    async with eng._runtime_lease(p_a) as la:
        assert la is not None and isinstance(la.vector_store, pc.QdrantVectorCacheStore)
        core_a = la.core
        async with eng._runtime_lease(p_b) as lb:
            assert lb is not None
            # Different project rerankers/classifiers reuse the exact same core runtime!
            assert lb.core is core_a and lb.core.in_flight == 2
            assert lb.aux is not la.aux and lb.reranker is not la.reranker
    assert "cache.rerank.r1" not in sec.seen
    assert "cache.project.p1.rerank.r2" in sec.seen and "cache.project.p2.classifier.r1" in sec.seen

    # Aux-only invalidation drops aux adapters without rebuilding _core_runtime.
    await eng.invalidate_aux_runtimes()
    assert eng._aux_runtimes == {}
    async with eng._runtime_lease(p_a) as la2:
        assert la2 is not None and la2.core is core_a

    # Switching embedding dimensions rebuilds core runtime cleanly.
    p_dims = _pol(**(base | {"embedding_dimensions": 1024}))
    async with eng._runtime_lease(p_dims) as ld:
        assert ld is not None and isinstance(ld.vector_store, pc.QdrantVectorCacheStore)
        assert ld.core is not core_a

    # Bounded aux LRU eviction is refcount-safe (does not close an in-flight evicted aux bundle,
    # and immediately closes an idle evicted aux bundle).
    await eng.invalidate_runtime()
    monkeypatch.setattr("polyweb.services.cache_semantic.DEFAULT_MAX_AUX_RUNTIMES", 1)
    pinned = await eng._ensure_runtime(p_a)
    assert pinned is not None and pinned.aux is not None
    evictor = await eng._ensure_runtime(p_b)
    assert evictor is not None and pinned.aux.retired is True and pinned.aux.in_flight == 1
    await pinned.release()
    await evictor.release()

    # Now evictor's aux bundle is idle (in_flight == 0): re-acquiring p_a evicts and closes it.
    idle_aux = next(iter(eng._aux_runtimes.values()))
    async with eng._runtime_lease(p_a) as la3:
        assert la3 is not None and idle_aux.retired is True and idle_aux.in_flight == 0

    # _ensure_runtime releases core_b if building aux raises or returns None.
    orig_ensure_part = eng._ensure_part

    async def _fail_aux(key: str, pol: cm.EffectiveCachePolicy, *, is_aux: bool) -> object:
        if is_aux:
            raise RuntimeError("aux boom")
        return await orig_ensure_part(key, pol, is_aux=False)

    monkeypatch.setattr(eng, "_ensure_part", _fail_aux)
    with pytest.raises(RuntimeError, match="aux boom"):
        await eng._ensure_runtime(p_a)
    assert eng._core_runtime is not None and eng._core_runtime.in_flight == 0

    async def _none_aux(key: str, pol: cm.EffectiveCachePolicy, *, is_aux: bool) -> object:
        if is_aux:
            return None
        return await orig_ensure_part(key, pol, is_aux=False)

    monkeypatch.setattr(eng, "_ensure_part", _none_aux)
    assert await eng._ensure_runtime(p_a) is None
    assert eng._core_runtime is not None and eng._core_runtime.in_flight == 0

    await eng.aclose()
    await http.aclose()
