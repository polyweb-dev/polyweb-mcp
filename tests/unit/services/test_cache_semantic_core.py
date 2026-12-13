"""Unit tests for pure L2 semantic/hybrid cache core (vault slots, RRF, 3-zone, TLA-06)."""

from __future__ import annotations

import math
import operator
from collections.abc import Callable
from datetime import UTC, datetime, timedelta, timezone, tzinfo
from uuid import uuid4

import pytest

from polyweb.adapters.cache_embedding import DEFAULT_FASTEMBED_MODEL
from polyweb.models import cache as cm
from polyweb.models.cache import CacheVolatilityTier as _T
from polyweb.models.settings import SystemCacheDefaults as _SCD
from polyweb.services import cache_semantic_core as core
from polyweb.services.cache_policy import embedding_fingerprint as _fp

T0, _PLUS2 = datetime(2026, 12, 12, 12, 0, 0, tzinfo=UTC), timezone(timedelta(hours=2))
_Q, _U1, _U2 = "python 3.12", uuid4(), uuid4()
_SS, _EV, _RT, _DY = _T.SEMI_STATIC, _T.EVERGREEN, _T.REALTIME, _T.DYNAMIC
_B, _M, _H = core.CandidateDecisionBand, cm.CacheRetrievalMode, cm.CacheHitTier
_POL, _POL_NO_RR = cm.EffectiveCachePolicy(), cm.EffectiveCachePolicy(cache_rerank_verify=False)
_PM, _MC = cm.EffectiveCachePolicy.model_construct, _SCD.model_construct


def _raises(exc: type[BaseException], fn: Callable[..., object], *a: object, **kw: object) -> None:
    with pytest.raises(exc):
        fn(*a, **kw)


def _dm(k: str, s: float, *, eid="", raw=_Q, cat=_SS, sc="account:a") -> cm.SemanticMatch:
    q = {"normalized_query": _Q, "raw_query": raw, "scope": sc, "category": cat}
    return cm.SemanticMatch.model_validate(q | {"entry_id": eid or k, "exact_key": k, "score": s})


def _sm(k: str, s: float, *, raw=_Q, cat=_SS, sc="account:a") -> cm.SparseMatch:
    q = {"normalized_query": _Q, "raw_query": raw, "scope": sc, "category": cat}
    return cm.SparseMatch.model_validate(q | {"exact_key": k, "bm25_score": s})


def _cand(k="k1", *, raw=_Q, norm=_Q, dense: float | None = 0.91, d=True, s=False, cat=_SS):
    return core.HybridCandidate(k, k, "account:a", norm, raw, cat, dense, None, 0.02, d, s)


def _entry(**kw: object) -> cm.ExactCacheEntry:
    a = {"cache_key": "k1", "scope": "account:a", "project_id": _U1, "account_id": _U2}
    b = {"provider": "exa", "payload_json": "{}", "payload_bytes": 2, "context_hash": "c1"}
    c = {"created_at": T0, "expires_at": T0 + timedelta(seconds=300), "cached_limit": 5}
    d = {"last_accessed_at": T0, "operation": "search", "normalized_query": _Q, "raw_query": _Q}
    return cm.ExactCacheEntry.model_validate(a | b | c | d | kw)


def test_vault_slots_and_effective_cache_fingerprint() -> None:
    exp = {s: f"cache.{s}" for s in ("qdrant", "embedding", "rerank", "classifier")}
    assert "RuntimeConfigSource" in core.__all__ and dict(core.VAULT_SERVICES) == exp
    _raises(TypeError, operator.setitem, core.VAULT_SERVICES, "x", "y")
    for s, p in exp.items():
        assert core.vault_slot_name(s) == f"{p}.r0" and core.vault_slot_name(s, 4) == f"{p}.r4"
    for bad, exc in ((" qdrant ", ValueError), ("QDRANT", ValueError), (123, TypeError)):
        _raises(exc, core.vault_slot_name, bad)
    for bad_r, exc in ((True, TypeError), ("1", TypeError), (-1, ValueError)):
        _raises(exc, core.vault_slot_name, "qdrant", bad_r)
    ef, eb = core.effective_cache_fingerprint, cm.EmbeddingBackendKind
    assert ef(_MC(embedding_backend="none", embedding_model="m1", embedding_dimensions=512)) is None
    assert ef(_SCD(embedding_backend=eb.OPENAI_COMPAT)) is None
    tei = _MC(embedding_backend="tei", embedding_model=None, embedding_dimensions=256)
    fe = cm.EffectiveCachePolicy(embedding_backend=eb.FASTEMBED, embedding_dimensions=384)
    oai = _SCD(embedding_backend=eb.OPENAI_COMPAT, embedding_model="m1")
    assert ef(tei) == _fp(model_id="default", dimensions=256)
    assert ef(fe) == _fp(model_id=DEFAULT_FASTEMBED_MODEL, dimensions=384)
    assert ef(oai) == _fp(model_id="m1", dimensions=512)
    _raises(TypeError, ef, "bad")
    _raises(ValueError, ef, _MC(embedding_backend=eb.TEI, embedding_model="a\nb"))
    _raises(ValueError, ef, _MC(embedding_backend="bogus", embedding_dimensions=512))


def test_runtime_config_key_detects_every_field_swap_and_normalizes() -> None:
    ck = core.compute_runtime_config_key
    eb, rb, cb = cm.EmbeddingBackendKind, cm.RerankBackendKind, cm.ClassifierBackendKind

    def _cfg(t: str, b, e, r, c, dim: int, rev: int, s: str = "") -> _SCD:
        p = {"backend": b, "qdrant_url": f"http://q{t}:6333{s}", "qdrant_collection": f"c{t}"}
        q = {"embedding_backend": e, "embedding_base_url": f"http://e{t}:8080{s}"}
        u = {"embedding_model": f"e{t}", "embedding_dimensions": dim, "rerank_backend": r}
        v = {"rerank_base_url": f"http://r{t}:8081{s}", "rerank_model": f"r{t}"}
        w = {"classifier_backend": c, "classifier_base_url": f"http://c{t}:8082{s}"}
        x = {"classifier_model": f"c{t}", "vault_revision": rev}
        return _SCD.model_validate(p | q | u | v | w | x)

    q_b, s_b = cm.CacheBackendKind.QDRANT, cm.CacheBackendKind.SQLITE
    base = _cfg("1", q_b, eb.OPENAI_COMPAT, rb.TEI, cb.SYSTEMONE_HTTP, 512, 2, "/")
    alt = _cfg("2", s_b, eb.TEI, rb.COHERE_V2, cb.SYSTEMONE_MOCK, 768, 3)
    d0 = base.model_dump()
    eq = cm.EffectiveCachePolicy.model_validate(d0 | {"cache_ttl_seconds": 999})
    k0, h0 = core.SemanticRuntimeKey.from_config(base), ck(base)
    assert k0 == core.SemanticRuntimeKey.from_config(eq) and k0.qdrant == ("http://q1:6333", "c1")
    diffs = {k: v for k, v in alt.model_dump().items() if v != d0[k]}
    assert h0 == ck(eq) and len(h0) == 64 and len(diffs) == 14
    assert all(ck(base.model_copy(update={k: v})) != h0 for k, v in diffs.items())
    assert ck(base, allow_private_endpoints=False) != h0 and ck(base, vault_revision=5) != h0
    assert core.SemanticRuntimeKey.from_config(_MC(**(d0 | {"backend": "qdrant"}))) == k0
    _raises(TypeError, ck, base, allow_private_endpoints=1)
    _raises(ValueError, ck, base, vault_revision=-1)
    _raises(ValueError, ck, _MC(qdrant_collection=" "))
    _raises(ValueError, ck, _MC(**(d0 | {"backend": "bogus"})))


def test_fuse_hybrid_candidates_rrf_dedupe_sorting_and_validation() -> None:
    fuse = core.fuse_hybrid_candidates
    assert fuse([], []) == []
    d_both = [_dm("k_both", s, eid="e_both", raw="", cat=_EV) for s in (0.87, 0.92, 0.80)]
    dense = [*d_both, _dm("k_tie_d", -0.0, raw="")]
    s_both = [_sm("k_both", s, raw="Python 3.12!", cat=_DY) for s in (2.0, 4.5, 1.0)]
    sparse = [*s_both, _sm("k_sparse_b", 3.0), _sm("k_sparse_a", 2.5)]
    out = fuse(dense, sparse, rrf_k=10, max_candidates=4)
    assert [c.exact_key for c in out] == ["k_both", "k_tie_d", "k_sparse_b", "k_sparse_a"]
    top, d1 = out[0], out[1].dense_score
    assert (top.entry_id, top.dense_score, top.bm25_score) == ("e_both", 0.92, 4.5)
    assert top.rrf_score == pytest.approx(2 / 11) and top.category is _DY
    assert top.from_dense and top.from_sparse and top.raw_query == "Python 3.12!"
    assert out[1].raw_query == _Q and isinstance(d1, float) and math.copysign(1.0, d1) == 1.0
    assert out[2].dense_score is None and len(fuse(dense, sparse, max_candidates=2)) == 2
    ties = fuse([_dm("k_z", 0.9), _dm("k_a", 0.9)], [_sm("k_a", 1.0), _sm("k_z", 1.0)])
    assert [c.exact_key for c in ties] == ["k_a", "k_z"]
    dp = [_dm("k1", 0.85, raw="Real Q", cat=_RT), _dm("k1", 0.95, raw="", cat=_EV)]
    sp = [_sm("k1", 2.0, raw="Sparse Q", cat=_RT), _sm("k1", 5.0, raw="", cat=_EV)]
    for rev in (False, True):
        a, b = fuse(dp[::-1] if rev else dp, [])[0], fuse([], sp[::-1] if rev else sp)[0]
        assert (a.category, a.dense_score, a.raw_query) == (_RT, 0.95, "Real Q")
        assert (b.category, b.bm25_score, b.raw_query) == (_RT, 5.0, "Sparse Q")
    sample = _dm("k", 0.5)
    for d_bad, s_bad in (
        ([_dm("k1", 0.9), _dm("k1", 0.8, sc="account:b")], []),
        ([_dm("k1", 0.9, eid="e1"), _dm("k1", 0.8, eid="e2")], []),
        ([_dm("k1", 0.9)], [_sm("k1", 4.0, sc="account:b")]),
        ([_dm(" ", 0.9)], []),
        ([sample.model_copy(update={"score": 10**400})], []),
        *(([_dm("k", b)], []) for b in (math.nan, 1.1, -1.1)),
        *(([], [_sm("k", b)]) for b in (-0.1, math.inf)),
    ):
        _raises(ValueError, fuse, d_bad, s_bad)
    for d_t, s_t in (("bad", []), ([], b"bad"), ([1], [])):
        _raises(TypeError, fuse, d_t, s_t)
    _raises(TypeError, fuse, [sample.model_copy(update={"score": True})], [])
    for kw in ({"rrf_k": 0}, {"max_candidates": 0}):
        _raises(ValueError, fuse, [], [], **kw)


def test_filter_lexical_candidates_reuses_volatility_guard() -> None:
    flt = core.filter_lexical_candidates
    assert flt([], raw_query="q") == []
    cands = [
        _cand("ok", raw="Python 3.12 guide", norm="python 3.12 guide"),
        _cand("bad_year", raw="Python 3.13 guide", norm="python 3.13 guide"),
        _cand("bad_norm", raw="Python 3.12 guide", norm="python 3.11 guide"),
        _cand("blank", raw="  ", norm=""),
        _cand("ws_raw", raw="   ", norm="python 3.12 guide"),
        _cand("norm_empty", raw="Python 3.12 guide", norm=""),
    ]
    raw_only = flt(cands, raw_query="What is\tPython\n3.12?")
    assert [c.exact_key for c in raw_only] == ["ok", "bad_norm", "ws_raw", "norm_empty"]
    both = flt(cands, raw_query="What is Python 3.12?", normalized_query="what is python 3.12")
    assert [c.exact_key for c in both] == ["ok", "ws_raw", "norm_empty"]
    _raises(TypeError, flt, "bad", raw_query="q")
    _raises(ValueError, flt, [_cand()], raw_query="  ")
    _raises(TypeError, flt, [_cand()], raw_query=123)
    _raises(ValueError, flt, [_cand()], raw_query="q", normalized_query=" ")


def test_classify_candidate_band_three_zone_and_fail_closed() -> None:
    cb, FA, GZ, RJ = core.classify_candidate_band, _B.FAST_ACCEPT, _B.GREY_ZONE, _B.REJECT
    for sc, rr, sp, lg, c, p, band, acc, req, reason in (
        (0.96, False, False, True, _SS, _POL_NO_RR, FA, True, False, "dense_fast_accept"),
        (0.86, True, False, True, _SS, _POL, GZ, False, True, "dense_grey_zone"),
        (0.90, False, False, True, _SS, _POL, RJ, False, False, "rerank_unavailable"),
        (0.90, True, False, True, _SS, _POL_NO_RR, RJ, False, False, "rerank_unavailable"),
        (0.859, True, False, True, _SS, _POL, RJ, False, False, "below_similarity_threshold"),
        (None, True, True, True, _SS, _POL, GZ, False, True, "sparse_grey_zone"),
        (None, True, False, True, _SS, _POL, RJ, False, False, "no_signal"),
        (0.99, True, False, False, _SS, _POL, RJ, False, False, "lexical_guard_rejected"),
        (0.99, True, False, True, _RT, _POL, RJ, False, False, "realtime_category"),
        (math.nan, True, False, True, _SS, _POL, RJ, False, False, "invalid_dense_score"),
    ):
        d = cb(sc, p, reranker_available=rr, from_sparse=sp, passed_lexical_guard=lg, category=c)
        assert (d.band, d.accepted, d.requires_rerank, d.reason) == (band, acc, req, reason)
    for bad_pol in (
        _PM(cache_similarity_threshold=math.nan),
        _PM(cache_fast_accept_threshold=math.nan),
        _PM(cache_similarity_threshold=-0.5, cache_fast_accept_threshold=-0.2),
        _PM(cache_similarity_threshold=0.95, cache_fast_accept_threshold=0.80),
    ):
        _raises(ValueError, cb, 0.9, bad_pol, reranker_available=True)
    for sc, pol in ((True, _POL), (0.9, "bad-pol"), (0.9, _PM(cache_rerank_verify=1))):
        _raises(TypeError, cb, sc, pol, reranker_available=True)


def test_evaluate_rerank_candidate_and_resolve_hit_tier() -> None:
    ev, tier = core.evaluate_rerank_candidate, core.resolve_hit_tier
    exp_ok = core.ZoneDecision(_B.GREY_ZONE, True, False, 0.91, "rerank_accepted")
    assert ev(_cand(dense=0.91), rerank_score=0.90, policy=_POL) == exp_ok
    assert ev(_cand(dense=None, d=False, s=True), rerank_score=0.95, policy=_POL).similarity == 0.95
    for cand, sc, pol, lg, reason in (
        (_cand(dense=-0.2), 0.95, _POL, True, "below_similarity_threshold"),
        (_cand(dense=None, d=False, s=False), 0.95, _POL, True, "no_signal"),
        (_cand(dense=0.91), 0.95, _POL, False, "lexical_guard_rejected"),
        (_cand(cat=_RT), 0.99, _POL, True, "realtime_category"),
        (_cand(), 0.99, _POL_NO_RR, True, "rerank_disabled"),
        (_cand(), 0.89, _POL, True, "below_rerank_threshold"),
    ):
        dec = ev(cand, rerank_score=sc, policy=pol, passed_lexical_guard=lg)
        assert not dec.accepted and dec.reason == reason
    for kw in ({"rerank_score": True}, {"rerank_score": 0.95, "passed_lexical_guard": 1}):
        _raises(TypeError, ev, _cand(), policy=_POL, **kw)
    for b in (math.nan, -0.01, 1.01):
        _raises(ValueError, ev, _cand(), rerank_score=b, policy=_POL)
    _raises(ValueError, ev, _cand(dense=math.nan), rerank_score=0.95, policy=_POL)
    _raises(ValueError, ev, _cand(), rerank_score=0.0, policy=_PM(cache_rerank_threshold=math.nan))
    for d_f, s_f, mode, exp_tier in (
        (True, False, _M.HYBRID, _H.SEMANTIC),
        (True, False, _M.DENSE, _H.SEMANTIC),
        (True, True, _M.HYBRID, _H.HYBRID),
        (False, True, _M.HYBRID, _H.BM25),
        (False, True, _M.BM25, _H.BM25),
    ):
        for ver in (False, True):
            assert tier(_cand(d=d_f, s=s_f), retrieval_mode=mode, rerank_verified=ver) is exp_tier
    T, F = True, False
    bad_t = ((T, F, _M.EXACT_ONLY), (F, F, _M.HYBRID), (F, T, _M.DENSE), (T, F, _M.BM25))
    for d_f, s_f, m in bad_t:
        _raises(ValueError, tier, _cand(d=d_f, s=s_f), retrieval_mode=m)
    _raises(TypeError, tier, "bad")
    _raises(TypeError, tier, _cand(), rerank_verified=1)


def test_tla06_pointer_builder_and_reclassification_planner() -> None:
    class _NullTz(tzinfo):
        utcoffset = dst = tzname = staticmethod(lambda _dt: None)

    t2, ep0, m64 = T0.astimezone(_PLUS2), int(T0.timestamp()), (1 << 63) - 1
    t60, t119, t180, t600 = (T0 + timedelta(seconds=s) for s in (60, 119, 180, 600))
    ent = _entry(pinned=True, created_at=t2, raw_query="What is\tPython\n3.12?")

    def _bp(e=ent, ver=7, fp="fp", cat=None, exp=None):
        return core.build_semantic_pointer(
            e, entry_version=ver, embedding_fingerprint=fp, category=cat, expires_at=exp
        )

    ptr, ptr2 = _bp(fp="fp123"), _bp(ver=m64, cat=_EV, exp=t600)
    assert (ptr.entry_id, ptr.exact_key, ptr.entry_version, ptr.pinned) == ("k1", "k1", 7, True)
    assert (ptr.created_at_epoch, ptr.expires_at_epoch) == (ep0, ep0 + 300)
    assert (ptr2.category, ptr2.expires_at_epoch, ptr2.entry_version) == (_EV, ep0 + 600, m64)
    naive, null_tz = datetime(2026, 12, 12, 13, 0), datetime(2026, 12, 12, 13, 0, tzinfo=_NullTz())
    bad_pin = cm.ExactCacheEntry.model_construct(**(ent.model_dump() | {"pinned": 1}))
    for kw in ({"e": "bad"}, {"ver": True}, {"exp": "2026"}, {"e": bad_pin}):
        _raises(TypeError, _bp, **kw)
    for kw in ({"ver": 0}, {"ver": 1 << 63}, {"fp": ""}, {"cat": _RT}, {"exp": T0}):
        _raises(ValueError, _bp, **kw)
    for kw in ({"exp": naive}, {"exp": null_tz}, {"e": _entry(category=_RT), "cat": _EV}):
        _raises(ValueError, _bp, **kw)
    for q in ("  ", ""):
        _raises(ValueError, _bp, e=_entry(raw_query=q, normalized_query=_Q if q else q))

    def _p(cur=_SS, nxt=_EV, sub="s", ok=True, ttl=300, at=T0, pol=_POL, now=None, cexp=None):
        return core.plan_reclassification_update(
            current_category=cur,
            new_category=nxt,
            new_sub_category=sub,
            cacheable=ok,
            recommended_ttl_seconds=ttl,
            created_at=at,
            policy=pol,
            now=now,
            current_expires_at=cexp,
        )

    RO, p_off = core.ReclassifyOutcome, cm.EffectiveCachePolicy(cache_enabled=False)
    df, rc = "dynamic_floor_preserved", "reclassified"
    for cur, nxt, sub, ok, ttl, at, pol, now, cexp, e_t, e_s, e_ttl, e_why in (
        (_SS, _EV, " docs ", True, 9_999_999, t2, _POL, None, None, _EV, "docs", 604800, rc),
        (_DY, _EV, "", True, 900, T0, _POL, None, None, _DY, None, 180, df),
        (_DY, _DY, "s", True, 150, T0, _POL, None, t60, _DY, "s", 60, df),
        (_DY, _DY, "s", True, 120, T0, _POL, t119, t180, _DY, "s", 120, rc),
        (_SS, _EV, "s", False, 300, T0, _POL, None, None, _RT, "s", 0, "not_cacheable"),
        (_SS, _RT, "s", True, 300, T0, _POL, None, None, _RT, "s", 0, "realtime_category"),
        (_RT, _EV, "s", True, 300, T0, _POL, None, None, _RT, "s", 0, "realtime_category"),
        (_SS, _EV, "s", True, 0, T0, _POL, None, None, _RT, "s", 0, "non_positive_ttl"),
        (_DY, _DY, "s", True, 150, T0, _POL, None, T0, _RT, "s", 0, "non_positive_ttl"),
        (_SS, _EV, "s", True, 300, T0, p_off, None, None, _RT, "s", 0, "policy_disallows_caching"),
        (_SS, _DY, "s", True, 180, T0, _POL, t180, None, _RT, "s", 0, "already_expired"),
    ):
        e_dt, act = (T0 + timedelta(seconds=e_ttl), "update") if e_ttl else (None, "delete")
        got = _p(cur, nxt, sub, ok, ttl, at, pol, now, cexp)
        assert got == RO(act, e_t, e_s, e_ttl, e_dt, e_why)
    _raises(ValueError, _p, at=datetime.max.replace(tzinfo=UTC))
    _raises(ValueError, _p, now=naive)
    _raises(TypeError, _p, ttl=True)
