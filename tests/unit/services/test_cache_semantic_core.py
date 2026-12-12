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
_SS, _EV, _RT = _T.SEMI_STATIC, _T.EVERGREEN, _T.REALTIME
_B, _M, _H = core.CandidateDecisionBand, cm.CacheRetrievalMode, cm.CacheHitTier
_POL, _POL_NO_RR = cm.EffectiveCachePolicy(), cm.EffectiveCachePolicy(cache_rerank_verify=False)


class _NullTz(tzinfo):
    def _none(self, _dt: datetime | None) -> None:
        return None

    utcoffset = dst = tzname = _none


def _raises(exc: type[BaseException], fn: Callable[..., object], *a: object, **kw: object) -> None:
    with pytest.raises(exc):
        fn(*a, **kw)


def _dm(k: str, s: float, *, eid: str = "", raw: str = _Q, cat=_SS) -> cm.SemanticMatch:
    q = {"normalized_query": _Q, "raw_query": raw, "scope": "account:a", "category": cat}
    return cm.SemanticMatch.model_validate(q | {"entry_id": eid or k, "exact_key": k, "score": s})


def _sm(k: str, s: float, *, raw: str = _Q, cat=_SS) -> cm.SparseMatch:
    q = {"normalized_query": _Q, "raw_query": raw, "scope": "account:a", "category": cat}
    return cm.SparseMatch.model_validate(q | {"exact_key": k, "bm25_score": s})


def _cand(k="k1", *, raw=_Q, norm=_Q, dense: float | None = 0.91, d=True, s=False, cat=_SS):
    return core.HybridCandidate(k, k, "account:a", norm, raw, cat, dense, None, 0.02, d, s)


def _entry(**kw: object) -> cm.ExactCacheEntry:
    a = {"cache_key": "k1", "scope": "account:a", "project_id": _U1, "account_id": _U2}
    b = {"provider": "exa", "payload_json": "{}", "payload_bytes": 2, "category": _T.SEMI_STATIC}
    c = {"pinned": False, "created_at": T0, "expires_at": T0 + timedelta(seconds=300)}
    d = {"last_accessed_at": T0, "operation": "search", "normalized_query": _Q, "raw_query": _Q}
    e = {"context_hash": "c1", "cached_limit": 5}
    return cm.ExactCacheEntry.model_validate(a | b | c | d | e | kw)


def test_vault_slots_and_effective_cache_fingerprint() -> None:
    exp = {s: f"cache.{s}" for s in ("qdrant", "embedding", "rerank", "classifier")}
    assert dict(core.VAULT_SERVICES) == exp
    _raises(TypeError, operator.setitem, core.VAULT_SERVICES, "x", "y")
    for slot, prefix in exp.items():
        assert core.vault_slot_name(slot) == f"{prefix}.r0"
        assert core.vault_slot_name(slot, 4) == f"{prefix}.r4"
    _raises(TypeError, core.vault_slot_name, 123)
    for bad in (" qdrant ", "QDRANT", "unknown"):
        _raises(ValueError, core.vault_slot_name, bad)
    for bad_r, exc in ((True, TypeError), ("1", TypeError), (-1, ValueError)):
        _raises(exc, core.vault_slot_name, "qdrant", bad_r)

    ef, eb = core.effective_cache_fingerprint, cm.EmbeddingBackendKind
    assert ef(_SCD(embedding_backend=eb.NONE, embedding_model="m")) is None
    assert ef(_SCD(embedding_backend=eb.OPENAI_COMPAT)) is None
    assert ef(_SCD(embedding_backend=eb.TEI, embedding_dimensions=256)) == _fp(
        model_id="default", dimensions=256
    )
    fe = cm.EffectiveCachePolicy(embedding_backend=eb.FASTEMBED, embedding_dimensions=384)
    assert ef(fe) == _fp(model_id=DEFAULT_FASTEMBED_MODEL, dimensions=384)
    oai = _SCD(embedding_backend=eb.OPENAI_COMPAT, embedding_model="m1")
    assert ef(oai) == _fp(model_id="m1", dimensions=512)
    _raises(TypeError, ef, "bad")
    _raises(ValueError, ef, _SCD.model_construct(embedding_backend=eb.TEI, embedding_model="a\nb"))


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
    eq = cm.EffectiveCachePolicy.model_validate(
        d0 | {"cache_ttl_seconds": 999, "retrieval_mode": _M.DENSE}
    )
    k0, h0 = core.SemanticRuntimeKey.from_config(base), ck(base)
    assert k0 == core.SemanticRuntimeKey.from_config(eq) and k0.qdrant == ("http://q1:6333", "c1")
    assert h0 == ck(eq) and len(h0) == 64

    diffs = {k: v for k, v in alt.model_dump().items() if v != d0[k]}
    assert len(diffs) == 14
    assert all(ck(base.model_copy(update={k: v})) != h0 for k, v in diffs.items())
    assert ck(base, allow_private_endpoints=False) != h0 and ck(base, vault_revision=5) != h0
    _raises(TypeError, ck, "not-cfg")
    _raises(TypeError, ck, base, allow_private_endpoints=1)
    _raises(TypeError, ck, base, vault_revision=True)
    _raises(ValueError, ck, base, vault_revision=-1)
    _raises(ValueError, ck, _SCD.model_construct(qdrant_collection=" "))


def test_fuse_hybrid_candidates_rrf_dedupe_sorting_and_validation() -> None:
    fuse = core.fuse_hybrid_candidates
    assert fuse([], []) == []
    d_both = [_dm("k_both", s, eid="e_both", raw="", cat=_T.EVERGREEN) for s in (0.87, 0.92, 0.80)]
    dense = [*d_both, _dm("k_tie_d", -0.0)]
    s_both = [_sm("k_both", s, raw="Python 3.12!", cat=_T.DYNAMIC) for s in (2.0, 4.5, 1.0)]
    sparse = [*s_both, _sm("k_sparse_b", 3.0), _sm("k_sparse_a", 2.5)]
    out = fuse(dense, sparse, rrf_k=10, max_candidates=4)
    assert [c.exact_key for c in out] == ["k_both", "k_tie_d", "k_sparse_b", "k_sparse_a"]
    top, d1 = out[0], out[1].dense_score
    assert (top.entry_id, top.dense_score, top.bm25_score) == ("e_both", 0.92, 4.5)
    assert top.rrf_score == pytest.approx(2 / 11) and top.category is _T.DYNAMIC
    assert top.from_dense and top.from_sparse and top.raw_query == _Q
    assert isinstance(d1, float) and d1 == 0.0 and math.copysign(1.0, d1) == 1.0
    assert out[2].dense_score is None and out[2].entry_id == "k_sparse_b"
    assert len(fuse(dense, sparse, max_candidates=2)) == 2
    ties = fuse([_dm("k_z", 0.9), _dm("k_a", 0.9)], [_sm("k_a", 1.0), _sm("k_z", 1.0)])
    assert [c.exact_key for c in ties] == ["k_a", "k_z"]

    sample = _dm("k", 0.5)
    for bad_s in (math.nan, 1.1, -1.1):
        _raises(ValueError, fuse, [_dm("k", bad_s)], [])
    _raises(ValueError, fuse, [_dm(" ", 0.9)], [])
    _raises(TypeError, fuse, [sample.model_copy(update={"score": True})], [])
    _raises(ValueError, fuse, [sample.model_copy(update={"score": 10**400})], [])
    for bad_bm in (-0.1, math.inf):
        _raises(ValueError, fuse, [], [_sm("k", bad_bm)])
    for d_in, s_in in (("bad", []), ([], b"bad"), ([1], [])):
        _raises(TypeError, fuse, d_in, s_in)
    _raises(ValueError, fuse, [], [], rrf_k=0)
    _raises(TypeError, fuse, [], [], rrf_k=True)
    _raises(ValueError, fuse, [], [], max_candidates=0)


def test_filter_lexical_candidates_reuses_volatility_guard() -> None:
    flt = core.filter_lexical_candidates
    assert flt([], raw_query="q") == []
    cands = [
        _cand("ok", raw="Python 3.12 guide", norm="python 3.12 guide"),
        _cand("bad_year", raw="Python 3.13 guide", norm="python 3.13 guide"),
        _cand("bad_neg", raw="not python 3.12 guide", norm="not python 3.12 guide"),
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
    for exc, kw in ((ValueError, {"raw_query": "  "}), (TypeError, {"raw_query": 123})):
        _raises(exc, flt, [_cand()], **kw)
    for exc, bad_n in ((ValueError, " "), (TypeError, 123)):
        _raises(exc, flt, [_cand()], raw_query="q", normalized_query=bad_n)


def test_classify_candidate_band_three_zone_and_fail_closed() -> None:
    cb, FA, GZ, RJ = core.classify_candidate_band, _B.FAST_ACCEPT, _B.GREY_ZONE, _B.REJECT
    rows = (
        (0.96, False, False, True, _SS, _POL_NO_RR, FA, True, False, "dense_fast_accept"),
        (0.86, True, False, True, _SS, _POL, GZ, False, True, "dense_grey_zone"),
        (0.90, False, False, True, _SS, _POL, RJ, False, False, "rerank_unavailable"),
        (0.90, True, False, True, _SS, _POL_NO_RR, RJ, False, False, "rerank_unavailable"),
        (0.859, True, False, True, _SS, _POL, RJ, False, False, "below_similarity_threshold"),
        (None, True, True, True, _SS, _POL, GZ, False, True, "sparse_grey_zone"),
        (None, False, True, True, _SS, _POL, RJ, False, False, "rerank_unavailable"),
        (None, True, False, True, _SS, _POL, RJ, False, False, "no_signal"),
        (0.99, True, False, False, _SS, _POL, RJ, False, False, "lexical_guard_rejected"),
        (0.99, True, False, True, _RT, _POL, RJ, False, False, "realtime_category"),
        (math.inf, True, False, True, _SS, _POL, RJ, False, False, "invalid_dense_score"),
        (math.nan, True, False, True, _SS, _POL, RJ, False, False, "invalid_dense_score"),
        (1.5, True, False, True, _SS, _POL, RJ, False, False, "invalid_dense_score"),
    )
    for sc, rr, sp, lg, c, p, band, acc, req, reason in rows:
        d = cb(sc, p, reranker_available=rr, from_sparse=sp, passed_lexical_guard=lg, category=c)
        assert (d.band, d.accepted, d.requires_rerank, d.reason) == (band, acc, req, reason)
    _raises(TypeError, cb, True, _POL, reranker_available=True)
    _raises(TypeError, cb, 0.9, "bad-pol", reranker_available=True)


def test_evaluate_rerank_candidate_and_resolve_hit_tier() -> None:
    ev, tier = core.evaluate_rerank_candidate, core.resolve_hit_tier
    exp_ok = core.ZoneDecision(_B.GREY_ZONE, True, False, 0.91, "rerank_accepted")
    assert ev(_cand(dense=0.91), rerank_score=0.90, policy=_POL) == exp_ok
    ok_s = ev(_cand(dense=None, d=False, s=True), rerank_score=0.95, policy=_POL)
    ok_n = ev(_cand(dense=-0.2), rerank_score=0.92, policy=_POL)
    assert ok_s.accepted and ok_s.similarity == 0.95 and ok_n.accepted and ok_n.similarity == 0.92
    assert ev(_cand(), rerank_score=0.89, policy=_POL).reason == "below_rerank_threshold"
    assert ev(_cand(cat=_T.REALTIME), rerank_score=0.99, policy=_POL).reason == "realtime_category"
    assert ev(_cand(), rerank_score=0.99, policy=_POL_NO_RR).reason == "rerank_disabled"
    _raises(TypeError, ev, _cand(), rerank_score=True, policy=_POL)
    for bad in (math.nan, -0.01, 1.01):
        _raises(ValueError, ev, _cand(), rerank_score=bad, policy=_POL)
    _raises(ValueError, ev, _cand(dense=math.nan), rerank_score=0.95, policy=_POL)

    for d_f, s_f, mode, ver, exp_tier in (
        (True, False, _M.HYBRID, False, _H.SEMANTIC),
        (True, False, _M.DENSE, False, _H.SEMANTIC),
        (True, True, _M.HYBRID, False, _H.HYBRID),
        (True, False, _M.HYBRID, True, _H.HYBRID),
        (False, True, _M.HYBRID, True, _H.HYBRID),
        (False, True, _M.HYBRID, False, _H.BM25),
        (True, True, _M.BM25, True, _H.BM25),
    ):
        assert tier(_cand(d=d_f, s=s_f), retrieval_mode=mode, rerank_verified=ver) is exp_tier
    _raises(ValueError, tier, _cand(), retrieval_mode=_M.EXACT_ONLY)
    _raises(ValueError, tier, _cand(d=False, s=False))
    _raises(TypeError, tier, "bad")
    _raises(TypeError, tier, _cand(), rerank_verified=1)


def test_tla06_pointer_builder_and_reclassification_planner() -> None:
    ent, ep0 = _entry(pinned=True, created_at=T0.astimezone(_PLUS2)), int(T0.timestamp())
    RO, SS, EV = core.ReclassifyOutcome, _T.SEMI_STATIC, _T.EVERGREEN

    def _bp(e=ent, ver=7, fp="fp", cat: _T | None = None, exp: datetime | None = None):
        return core.build_semantic_pointer(
            e, entry_version=ver, embedding_fingerprint=fp, category=cat, expires_at=exp
        )

    ptr = _bp(fp="fp123")
    assert (ptr.entry_id, ptr.exact_key, ptr.entry_version, ptr.pinned) == ("k1", "k1", 7, True)
    assert (ptr.created_at_epoch, ptr.expires_at_epoch) == (ep0, ep0 + 300)
    ptr2 = _bp(ver=8, cat=EV, exp=T0 + timedelta(seconds=600))
    assert ptr2.category is EV and ptr2.expires_at_epoch == ep0 + 600
    naive, null_tz = datetime(2026, 12, 12, 13, 0), datetime(2026, 12, 12, 13, 0, tzinfo=_NullTz())
    for kw in ({"e": "bad"}, {"ver": True}, {"exp": "2026"}):
        _raises(TypeError, _bp, **kw)
    for k, v in (("ver", 0), ("fp", ""), ("e", _entry(category=_T.REALTIME)), ("cat", _T.REALTIME)):
        _raises(ValueError, _bp, **{k: v})
    for bad_exp in (T0, naive, null_tz):
        _raises(ValueError, _bp, exp=bad_exp)

    def _p(cur=SS, nxt=EV, sub: str | None = "s", ok=True, ttl=300, at=T0, pol=_POL):
        return core.plan_reclassification_update(
            current_category=cur,
            new_category=nxt,
            new_sub_category=sub,
            cacheable=ok,
            recommended_ttl_seconds=ttl,
            created_at=at,
            policy=pol,
        )

    assert _p(sub="  docs  ", ttl=9_999_999, at=T0.astimezone(_PLUS2)) == RO(
        "update", EV, "docs", 604800, T0 + timedelta(seconds=604800), "reclassified"
    )
    assert _p(cur=_T.DYNAMIC, sub="", ttl=900) == RO(
        "update", _T.DYNAMIC, None, 180, T0 + timedelta(seconds=180), "dynamic_floor_preserved"
    )
    pol_off = cm.EffectiveCachePolicy(cache_enabled=False)
    for args, reason in (
        ((SS, EV, "s", False, 300, T0, _POL), "not_cacheable"),
        ((SS, _T.REALTIME, "s", True, 300, T0, _POL), "realtime_category"),
        ((_T.REALTIME, EV, "s", True, 300, T0, _POL), "realtime_category"),
        ((SS, EV, "s", True, 0, T0, _POL), "non_positive_ttl"),
        ((SS, EV, "s", True, 300, T0, pol_off), "policy_disallows_caching"),
    ):
        assert _p(*args) == RO("delete", _T.REALTIME, "s", 0, None, reason)
    _raises(TypeError, _p, ttl=True)
    _raises(TypeError, _p, sub=123)
