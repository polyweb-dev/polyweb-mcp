"""Pure L2 semantic/hybrid cache core: vault slots, config keys, 4-stage RRF/3-zone, TLA-06."""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import astuple, dataclass, replace
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from types import MappingProxyType
from typing import Final, Literal

from polyweb.adapters.cache_embedding import DEFAULT_FASTEMBED_MODEL
from polyweb.models import cache as cm
from polyweb.models.settings import SystemCacheDefaults
from polyweb.services.cache_policy import embedding_fingerprint
from polyweb.services.cache_volatility import passes_lexical_entity_guard, ttl_for_volatility

type RuntimeConfigSource = SystemCacheDefaults | cm.EffectiveCachePolicy
type _Vol = cm.CacheVolatilityTier
type _Pol = cm.EffectiveCachePolicy
type _ChannelHit = tuple[str, str, str, str, str, _Vol, float]


class CandidateDecisionBand(StrEnum):
    FAST_ACCEPT = "fast_accept"
    GREY_ZONE = "grey_zone"
    REJECT = "reject"


DEFAULT_RRF_K: Final[int] = 60
DEFAULT_MAX_CANDIDATES: Final[int] = 5
_MAX_INT64: Final[int] = (1 << 63) - 1
_Band, _Emb = CandidateDecisionBand, cm.EmbeddingBackendKind
_Tier, _Mode, _Hit = cm.CacheVolatilityTier, cm.CacheRetrievalMode, cm.CacheHitTier
_VOL_RANK: Final = {tier: idx for idx, tier in enumerate(_Tier)}
_EMBED_DEFAULTS: Final = {_Emb.TEI: "default", _Emb.FASTEMBED: DEFAULT_FASTEMBED_MODEL}
VAULT_SERVICES: Final[Mapping[str, str]] = MappingProxyType(
    {s: f"cache.{s}" for s in ("qdrant", "embedding", "rerank", "classifier")}
)


@dataclass(frozen=True, slots=True)
class SemanticRuntimeKey:
    backend: cm.CacheBackendKind
    qdrant: tuple[str | None, str]
    embedding: tuple[cm.EmbeddingBackendKind, str | None, str | None, int]
    rerank: tuple[cm.RerankBackendKind, str | None, str | None]
    classifier: tuple[cm.ClassifierBackendKind, str | None, str | None]
    allow_private_endpoints: bool
    vault_revision: int

    @classmethod
    def from_config(
        cls,
        config: RuntimeConfigSource,
        *,
        vault_revision: int | None = None,
        allow_private_endpoints: bool = True,
    ) -> SemanticRuntimeKey:
        """Build a normalized immutable runtime key detecting live adapter swaps."""
        cfg = _req_config(config)
        q_url = _opt_str(cfg.qdrant_url, "qdrant_url", strip_slash=True)
        q_col = _req_str(cfg.qdrant_collection, "qdrant_collection")
        e_url = _opt_str(cfg.embedding_base_url, "embedding_base_url", strip_slash=True)
        e_mod = _opt_str(cfg.embedding_model, "embedding_model")
        e_dim = _req_int(cfg.embedding_dimensions, "embedding_dimensions", 1)
        r_url = _opt_str(cfg.rerank_base_url, "rerank_base_url", strip_slash=True)
        r_mod = _opt_str(cfg.rerank_model, "rerank_model")
        c_url = _opt_str(cfg.classifier_base_url, "classifier_base_url", strip_slash=True)
        c_mod = _opt_str(cfg.classifier_model, "classifier_model")
        rev = cfg.vault_revision if vault_revision is None else vault_revision
        return cls(
            cm.CacheBackendKind(cfg.backend),
            (q_url, q_col),
            (_Emb(cfg.embedding_backend), e_url, e_mod, e_dim),
            (cm.RerankBackendKind(cfg.rerank_backend), r_url, r_mod),
            (cm.ClassifierBackendKind(cfg.classifier_backend), c_url, c_mod),
            _req_type(allow_private_endpoints, "allow_private_endpoints", bool),
            _req_int(rev, "vault_revision", 0),
        )


@dataclass(frozen=True, slots=True)
class HybridCandidate:
    entry_id: str
    exact_key: str
    scope: str
    normalized_query: str
    raw_query: str
    category: cm.CacheVolatilityTier
    dense_score: float | None
    bm25_score: float | None
    rrf_score: float
    from_dense: bool
    from_sparse: bool


@dataclass(frozen=True, slots=True)
class ZoneDecision:
    band: CandidateDecisionBand
    accepted: bool
    requires_rerank: bool
    similarity: float | None
    reason: str


@dataclass(frozen=True, slots=True)
class ReclassifyOutcome:
    action: Literal["update", "delete"]
    category: cm.CacheVolatilityTier
    sub_category: str | None
    ttl_seconds: int
    expires_at: datetime | None
    reason: str


def _req_config(config: object) -> RuntimeConfigSource:
    if not isinstance(config, (SystemCacheDefaults, cm.EffectiveCachePolicy)):
        raise TypeError("config must be a SystemCacheDefaults or EffectiveCachePolicy")
    return config


def _req_type[T](value: object, name: str, expected: type[T]) -> T:
    if not isinstance(value, expected):
        raise TypeError(f"{name} must be a {expected.__name__}")
    return value


def _req_int(value: object, name: str, lo: int | None = None, hi: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an integer")
    if (lo is not None and value < lo) or (hi is not None and value > hi):
        raise ValueError(f"{name} must be within [{lo}, {hi}]")
    return value


def _opt_str(value: object, name: str, *, strip_slash: bool = False) -> str | None:
    if value is None:
        return None
    text = _req_type(value, name, str)
    if any(ord(c) < 0x20 or 0x7F <= ord(c) <= 0x9F or c in "\u2028\u2029" for c in text):
        raise ValueError(f"{name} must not contain control characters")
    return (text.strip().rstrip("/") if strip_slash else text.strip()) or None


def _req_str(value: object, name: str, *, multiline: bool = False) -> str:
    text = _req_type(value, name, str)
    cleaned = text if multiline else _opt_str(text, name)
    if not cleaned or not cleaned.strip():
        raise ValueError(f"{name} must be a non-empty string")
    return cleaned


def _req_score(value: object, name: str, *, low: float, high: float = math.inf) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a finite number")
    try:
        num = float(value)
    except OverflowError as exc:
        raise ValueError(f"{name} must be finite") from exc
    if not math.isfinite(num) or not (low <= num <= high):
        raise ValueError(f"{name} must be finite and within [{low}, {high}]")
    return 0.0 if num == 0.0 else num


def _req_seq[T](value: object, name: str, item_type: type[T]) -> tuple[T, ...]:
    if isinstance(value, (str, bytes, bytearray, memoryview)) or not isinstance(value, Sequence):
        raise TypeError(f"{name} must be a sequence, not str or bytes")
    return tuple(_req_type(item, f"{name} element", item_type) for item in value)


def _req_utc(value: object, name: str) -> datetime:
    dt = _req_type(value, name, datetime)
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError(f"{name} must be timezone-aware")
    return dt.astimezone(UTC)


def vault_slot_name(slot: str, vault_revision: int = 0) -> str:
    """Return the immutable revision-scoped vault slot name for one cache service."""
    key = _req_type(slot, "slot", str)
    if (prefix := VAULT_SERVICES.get(key)) is None:
        raise ValueError(f"unknown cache vault service: {key!r}")
    return f"{prefix}.r{_req_int(vault_revision, 'vault_revision', 0)}"


def effective_cache_fingerprint(config: RuntimeConfigSource) -> str | None:
    """Return the active cosine vector-space fingerprint, or ``None`` when unconfigured."""
    cfg = _req_config(config)
    if (backend := _Emb(cfg.embedding_backend)) is _Emb.NONE:
        return None
    raw = _opt_str(cfg.embedding_model, "embedding_model")
    if (model := raw or _EMBED_DEFAULTS.get(backend)) is None:
        return None
    dims = _req_int(cfg.embedding_dimensions, "embedding_dimensions", 1)
    return embedding_fingerprint(model_id=model, dimensions=dims)


def compute_runtime_config_key(
    config: RuntimeConfigSource,
    *,
    vault_revision: int | None = None,
    allow_private_endpoints: bool = True,
) -> str:
    """Return a deterministic SHA-256 hex digest for safe L2 adapter hot-swaps."""
    key = SemanticRuntimeKey.from_config(
        config, vault_revision=vault_revision, allow_private_endpoints=allow_private_endpoints
    )
    return hashlib.sha256(json.dumps(astuple(key), separators=(",", ":")).encode()).hexdigest()


def _hash_parts(parts: object) -> str:
    return hashlib.sha256(json.dumps(parts, separators=(",", ":")).encode()).hexdigest()


def compute_core_runtime_key(
    cfg: RuntimeConfigSource, *, allow_private_endpoints: bool = True
) -> str:
    cfg_priv = getattr(cfg, "allow_private_endpoints", True)
    eff_priv = (
        allow_private_endpoints and cfg_priv
        if isinstance(allow_private_endpoints, bool) and isinstance(cfg_priv, bool)
        else allow_private_endpoints
    )
    k = SemanticRuntimeKey.from_config(cfg, allow_private_endpoints=eff_priv)
    emb_t = getattr(cfg, "embedding_timeout_ms", 5000)
    return _hash_parts(
        (k.backend, k.qdrant, k.embedding, emb_t, k.allow_private_endpoints, k.vault_revision)
    )


def compute_aux_runtime_key(cfg: _Pol, *, allow_private_endpoints: bool = True) -> str:
    eff_priv = (
        allow_private_endpoints and cfg.allow_private_endpoints
        if isinstance(allow_private_endpoints, bool)
        else allow_private_endpoints
    )
    k = SemanticRuntimeKey.from_config(cfg, allow_private_endpoints=eff_priv)
    r = cfg.rerank_vault_slot
    c = cfg.classifier_vault_slot
    rs = r if r is not None else vault_slot_name("rerank", k.vault_revision)
    cs = c if c is not None else vault_slot_name("classifier", k.vault_revision)
    return _hash_parts(
        (
            k.rerank,
            cfg.rerank_timeout_ms,
            rs,
            k.classifier,
            cfg.classifier_timeout_ms,
            cs,
            k.allow_private_endpoints,
        )
    )


def _dedupe_channel[MatchT: (cm.SemanticMatch, cm.SparseMatch)](
    matches: Sequence[MatchT], item_type: type[MatchT], name: str
) -> list[_ChannelHit]:
    ordered: dict[str, _ChannelHit] = {}
    for m in _req_seq(matches, name, item_type):
        key, scope = _req_str(m.exact_key, "exact_key"), _req_str(m.scope, "scope")
        norm = _req_type(m.normalized_query, "normalized_query", str)
        raw = _req_type(m.raw_query, "raw_query", str).strip()
        if isinstance(m, cm.SemanticMatch):
            eid = _req_str(m.entry_id, "entry_id")
            score = _req_score(m.score, "dense score", low=-1.0, high=1.0)
        else:
            eid, score = key, _req_score(m.bm25_score, "bm25_score", low=0.0)
        hit: _ChannelHit = (key, eid, scope, norm, raw, _Tier(m.category), score)
        if (prev := ordered.get(key)) is None:
            ordered[key] = hit
            continue
        if scope != prev[2] or eid != prev[1]:
            raise ValueError(f"conflicting scope or entry_id for exact_key {key!r}")
        hi, lo = (hit, prev) if score > prev[6] else (prev, hit)
        cat = min(prev[5], hit[5], key=_VOL_RANK.__getitem__)
        ordered[key] = (key, eid, scope, hi[3] or lo[3], hi[4] or lo[4], cat, hi[6])
    return list(ordered.values())


def _rank_key(c: HybridCandidate) -> tuple[float, float, str]:
    return (-c.rrf_score, math.inf if c.dense_score is None else -c.dense_score, c.exact_key)


def fuse_hybrid_candidates(
    dense_matches: Sequence[cm.SemanticMatch],
    sparse_matches: Sequence[cm.SparseMatch],
    *,
    rrf_k: int = DEFAULT_RRF_K,
    max_candidates: int = DEFAULT_MAX_CANDIDATES,
) -> list[HybridCandidate]:
    """Stage 1 Reciprocal Rank Fusion over dense and sparse matches with deterministic sort."""
    k, top_k = _req_int(rrf_k, "rrf_k", 1), _req_int(max_candidates, "max_candidates", 1)
    dense = _dedupe_channel(dense_matches, cm.SemanticMatch, "dense_matches")
    sparse = _dedupe_channel(sparse_matches, cm.SparseMatch, "sparse_matches")
    fused = {
        key: HybridCandidate(eid, key, sc, nq, rq, cat, score, None, 1.0 / (k + r), True, False)
        for r, (key, eid, sc, nq, rq, cat, score) in enumerate(dense, start=1)
    }
    for r, (key, _eid, sc, nq, rq, cat, bm25) in enumerate(sparse, start=1):
        inc = 1.0 / (k + r)
        if (cur := fused.get(key)) is None:
            fused[key] = HybridCandidate(key, key, sc, nq, rq, cat, None, bm25, inc, False, True)
            continue
        if sc != cur.scope:
            raise ValueError(f"conflicting scope for exact_key {key!r}")
        cat_m = min(cur.category, cat, key=_VOL_RANK.__getitem__)
        nq_m, rq_m = cur.normalized_query or nq, cur.raw_query or rq
        rrf = cur.rrf_score + inc
        fused[key] = HybridCandidate(
            cur.entry_id, key, sc, nq_m, rq_m, cat_m, cur.dense_score, bm25, rrf, True, True
        )
    ranked = sorted(fused.values(), key=_rank_key)[:top_k]
    return [c if c.raw_query else replace(c, raw_query=c.normalized_query.strip()) for c in ranked]


def filter_lexical_candidates(
    candidates: Sequence[HybridCandidate], *, raw_query: str, normalized_query: str | None = None
) -> list[HybridCandidate]:
    """Stage 2 deterministic lexical & entity guard reusing ``cache_volatility``."""
    items = _req_seq(candidates, "candidates", HybridCandidate)
    raw_q, nq_in = _req_str(raw_query, "raw_query", multiline=True), normalized_query
    nq = None if nq_in is None else _req_str(nq_in, "normalized_query", multiline=True)
    kept: list[HybridCandidate] = []
    for c in items:
        cand_raw = c.raw_query.strip() or c.normalized_query.strip()
        if not cand_raw or not passes_lexical_entity_guard(raw_q, cand_raw):
            continue
        if nq is None or passes_lexical_entity_guard(nq, c.normalized_query.strip() or cand_raw):
            kept.append(c)
    return kept


def _zone(band: CandidateDecisionBand, sim: float | None, reason: str) -> ZoneDecision:
    return ZoneDecision(band, band is _Band.FAST_ACCEPT, band is _Band.GREY_ZONE, sim, reason)


def _validate_policy_thresholds(policy: _Pol) -> tuple[float, float, float, bool]:
    pol = _req_type(policy, "policy", cm.EffectiveCachePolicy)
    sim = _req_score(pol.cache_similarity_threshold, "similarity_threshold", low=0.0, high=1.0)
    fast = _req_score(pol.cache_fast_accept_threshold, "fast_accept_threshold", low=0.0, high=1.0)
    rr = _req_score(pol.cache_rerank_threshold, "rerank_threshold", low=0.0, high=1.0)
    cm.validate_threshold_order(sim, fast)
    return sim, fast, rr, _req_type(pol.cache_rerank_verify, "cache_rerank_verify", bool)


def _precheck_zone(
    dense: float | None, lex_ok: bool, cat: _Vol, valid_d: bool, f_d: bool, f_s: bool, sim_t: float
) -> ZoneDecision | None:
    checks = (
        (not lex_ok, "lexical_guard_rejected"),
        (_Tier(cat) is _Tier.REALTIME, "realtime_category"),
        (not valid_d, "invalid_dense_score"),
        (not f_s and (not f_d or dense is None), "no_signal"),
        (dense is not None and dense < sim_t, "below_similarity_threshold"),
    )
    return next((_zone(_Band.REJECT, None, reason) for failed, reason in checks if failed), None)


def classify_candidate_band(
    dense_score: float | None,
    policy: cm.EffectiveCachePolicy,
    *,
    reranker_available: bool,
    from_sparse: bool = False,
    passed_lexical_guard: bool = True,
    category: cm.CacheVolatilityTier = _Tier.SEMI_STATIC,
) -> ZoneDecision:
    """Stage 3 3-zone threshold classifier (fail-closed on grey zone without reranker)."""
    sim_t, fast_t, _rr_t, verify = _validate_policy_thresholds(policy)
    can_rerank = _req_type(reranker_available, "reranker_available", bool) and verify
    sparse = _req_type(from_sparse, "from_sparse", bool)
    lex_ok = _req_type(passed_lexical_guard, "passed_lexical_guard", bool)
    score, valid = None, True
    if dense_score is not None:
        try:
            score = _req_score(dense_score, "dense_score", low=-1.0, high=1.0)
        except ValueError:
            valid = False
    if (rej := _precheck_zone(score, lex_ok, category, valid, True, sparse, sim_t)) is not None:
        return rej
    if score is not None and score >= fast_t:
        return _zone(_Band.FAST_ACCEPT, score, "dense_fast_accept")
    if not can_rerank:
        return _zone(_Band.REJECT, None, "rerank_unavailable")
    return _zone(_Band.GREY_ZONE, score, "sparse_grey_zone" if score is None else "dense_grey_zone")


def evaluate_rerank_candidate(
    candidate: HybridCandidate,
    *,
    rerank_score: float,
    policy: cm.EffectiveCachePolicy,
    passed_lexical_guard: bool = True,
) -> ZoneDecision:
    """Stage 4 symmetric reranker acceptance gate (strict ``[0.0, 1.0]`` score validation)."""
    cand = _req_type(candidate, "candidate", HybridCandidate)
    sim_t, _fast_t, rr_t, verify = _validate_policy_thresholds(policy)
    score = _req_score(rerank_score, "rerank_score", low=0.0, high=1.0)
    lex_ok = _req_type(passed_lexical_guard, "passed_lexical_guard", bool)
    f_d = _req_type(cand.from_dense, "candidate.from_dense", bool)
    f_s = _req_type(cand.from_sparse, "candidate.from_sparse", bool)
    dense = None if (d := cand.dense_score) is None else _req_score(d, "dense", low=-1.0, high=1.0)
    if (rej := _precheck_zone(dense, lex_ok, cand.category, True, f_d, f_s, sim_t)) is not None:
        return rej
    if not verify or score < rr_t:
        why = "rerank_disabled" if not verify else "below_rerank_threshold"
        return _zone(_Band.REJECT, None, why)
    sim = score if dense is None else dense
    return ZoneDecision(_Band.GREY_ZONE, True, False, sim, "rerank_accepted")


def resolve_hit_tier(
    candidate: HybridCandidate,
    *,
    retrieval_mode: cm.CacheRetrievalMode = cm.CacheRetrievalMode.HYBRID,
    rerank_verified: bool = False,
) -> cm.CacheHitTier:
    """Resolve L2 hit tier attribution (``HYBRID``, ``SEMANTIC``, or ``BM25``)."""
    cand, mode = _req_type(candidate, "candidate", HybridCandidate), _Mode(retrieval_mode)
    _req_type(rerank_verified, "rerank_verified", bool)
    dense = _req_type(cand.from_dense, "candidate.from_dense", bool)
    sparse = _req_type(cand.from_sparse, "candidate.from_sparse", bool)
    if mode is _Mode.HYBRID and dense and sparse:
        return _Hit.HYBRID
    if dense and mode in (_Mode.DENSE, _Mode.HYBRID):
        return _Hit.SEMANTIC
    if sparse and mode in (_Mode.BM25, _Mode.HYBRID):
        return _Hit.BM25
    raise ValueError(f"incompatible retrieval_mode={mode!r} and origin={(dense, sparse)}")


def build_semantic_pointer(
    entry: cm.ExactCacheEntry,
    *,
    entry_version: int,
    embedding_fingerprint: str,
    category: cm.CacheVolatilityTier | None = None,
    expires_at: datetime | None = None,
) -> cm.SemanticPointer:
    """Build a TLA-06 version-tagged ``SemanticPointer`` from an L1 ``ExactCacheEntry``."""
    src = _req_type(entry, "entry", cm.ExactCacheEntry)
    key, scope = _req_str(src.cache_key, "entry.cache_key"), _req_str(src.scope, "entry.scope")
    tier = _Tier(src.category) if category is None else _Tier(category)
    if _Tier.REALTIME in (_Tier(src.category), tier):
        raise ValueError("cannot build semantic pointer for REALTIME entry")
    created_ep = int(_req_utc(src.created_at, "entry.created_at").timestamp())
    exp_dt = src.expires_at if expires_at is None else expires_at
    expires_ep = int(_req_utc(exp_dt, "expires_at").timestamp())
    if expires_ep <= created_ep:
        raise ValueError("expires_at must be strictly after created_at")
    return cm.SemanticPointer(
        entry_id=key,
        exact_key=key,
        scope=scope,
        context_hash=_req_str(src.context_hash, "entry.context_hash"),
        embedding_fingerprint=_req_str(embedding_fingerprint, "embedding_fingerprint"),
        normalized_query=_req_str(src.normalized_query, "entry.normalized_query"),
        raw_query=_req_str(src.raw_query, "entry.raw_query", multiline=True),
        category=tier,
        pinned=_req_type(src.pinned, "entry.pinned", bool),
        entry_version=_req_int(entry_version, "entry_version", 1, _MAX_INT64),
        created_at_epoch=created_ep,
        expires_at_epoch=expires_ep,
    )


def _reclassify_ttl(
    cur: _Vol, nxt: _Vol, ttl: int, pol: _Pol, t0: datetime, exp: datetime | None
) -> tuple[_Vol, int, str]:
    if _Tier.REALTIME in (cur, nxt):
        return _Tier.REALTIME, 0, "realtime_category"
    tier = _Tier.DYNAMIC if cur is _Tier.DYNAMIC else nxt
    if (cap := ttl_for_volatility(tier, pol)) <= 0:
        return tier, 0, "policy_disallows_caching"
    cur_cap = max(0, int((exp - t0).total_seconds())) if cur is _Tier.DYNAMIC and exp else cap
    if (clamped := min(ttl, cap, cur_cap)) <= 0:
        return tier, 0, "non_positive_ttl"
    if tier is not nxt or clamped < min(ttl, cap):
        return tier, clamped, "dynamic_floor_preserved"
    return tier, clamped, "reclassified"


def plan_reclassification_update(
    *,
    current_category: cm.CacheVolatilityTier,
    new_category: cm.CacheVolatilityTier,
    new_sub_category: str | None,
    cacheable: bool,
    recommended_ttl_seconds: int,
    created_at: datetime,
    policy: cm.EffectiveCachePolicy,
    now: datetime | None = None,
    current_expires_at: datetime | None = None,
) -> ReclassifyOutcome:
    """Plan an atomic L1/L2 reclassification update or versioned delete (UI-09 + TLA-06)."""
    cur, nxt = _Tier(current_category), _Tier(new_category)
    sub = _opt_str(new_sub_category, "new_sub_category")
    is_ok = _req_type(cacheable, "cacheable", bool)
    ttl = _req_int(recommended_ttl_seconds, "recommended_ttl_seconds")
    t0, exp_in = _req_utc(created_at, "created_at"), current_expires_at
    pol = _req_type(policy, "policy", cm.EffectiveCachePolicy)
    now_utc = None if now is None else _req_utc(now, "now")
    cur_exp = None if exp_in is None else _req_utc(exp_in, "current_expires_at")
    if not is_ok:
        return ReclassifyOutcome("delete", _Tier.REALTIME, sub, 0, None, "not_cacheable")
    tier, clamped, reason = _reclassify_ttl(cur, nxt, ttl, pol, t0, cur_exp)
    if clamped <= 0:
        return ReclassifyOutcome("delete", _Tier.REALTIME, sub, 0, None, reason)
    try:
        expires_at = t0 + timedelta(seconds=clamped)
    except OverflowError as exc:
        raise ValueError("computed expires_at exceeds datetime range") from exc
    if now_utc is not None and expires_at <= now_utc:
        return ReclassifyOutcome("delete", _Tier.REALTIME, sub, 0, None, "already_expired")
    return ReclassifyOutcome("update", tier, sub, clamped, expires_at, reason)


__all__ = [
    "DEFAULT_MAX_CANDIDATES",
    "DEFAULT_RRF_K",
    "VAULT_SERVICES",
    "CandidateDecisionBand",
    "HybridCandidate",
    "ReclassifyOutcome",
    "RuntimeConfigSource",
    "SemanticRuntimeKey",
    "ZoneDecision",
    "build_semantic_pointer",
    "classify_candidate_band",
    "compute_aux_runtime_key",
    "compute_core_runtime_key",
    "compute_runtime_config_key",
    "effective_cache_fingerprint",
    "evaluate_rerank_candidate",
    "filter_lexical_candidates",
    "fuse_hybrid_candidates",
    "plan_reclassification_update",
    "resolve_hit_tier",
    "vault_slot_name",
]
