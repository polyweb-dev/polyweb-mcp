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
type _Match = cm.SemanticMatch | cm.SparseMatch

DEFAULT_RRF_K: Final[int] = 60
DEFAULT_MAX_CANDIDATES: Final[int] = 5
_Tier = cm.CacheVolatilityTier
_VOL_RANK: Final = {tier: idx for idx, tier in enumerate(_Tier)}
_EMBED_DEFAULTS: Final = {
    cm.EmbeddingBackendKind.TEI: "default",
    cm.EmbeddingBackendKind.FASTEMBED: DEFAULT_FASTEMBED_MODEL,
}
VAULT_SERVICES: Final[Mapping[str, str]] = MappingProxyType(
    {s: f"cache.{s}" for s in ("qdrant", "embedding", "rerank", "classifier")}
)


class CandidateDecisionBand(StrEnum):
    FAST_ACCEPT = "fast_accept"
    GREY_ZONE = "grey_zone"
    REJECT = "reject"


_Band = CandidateDecisionBand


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
        priv = _req_type(allow_private_endpoints, "allow_private_endpoints", bool)
        raw_rev = cfg.vault_revision if vault_revision is None else vault_revision
        q_url = _opt_str(cfg.qdrant_url, "qdrant_url", strip_slash=True)
        q_col = _req_str(cfg.qdrant_collection, "qdrant_collection")
        e_url = _opt_str(cfg.embedding_base_url, "embedding_base_url", strip_slash=True)
        e_mod = _opt_str(cfg.embedding_model, "embedding_model")
        e_dim = _req_int(cfg.embedding_dimensions, "embedding_dimensions", 1)
        r_url = _opt_str(cfg.rerank_base_url, "rerank_base_url", strip_slash=True)
        r_mod = _opt_str(cfg.rerank_model, "rerank_model")
        c_url = _opt_str(cfg.classifier_base_url, "classifier_base_url", strip_slash=True)
        c_mod = _opt_str(cfg.classifier_model, "classifier_model")
        return cls(
            cfg.backend,
            (q_url, q_col),
            (cfg.embedding_backend, e_url, e_mod, e_dim),
            (cfg.rerank_backend, r_url, r_mod),
            (cfg.classifier_backend, c_url, c_mod),
            priv,
            _req_int(raw_rev, "vault_revision", 0),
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


def _req_int(value: object, name: str, minimum: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an integer")
    if minimum is not None and value < minimum:
        raise ValueError(f"{name} must be >= {minimum}")
    return value


def _opt_str(value: object, name: str, *, strip_slash: bool = False) -> str | None:
    if value is None:
        return None
    text = _req_type(value, name, str)
    if any(ord(c) < 0x20 or 0x7F <= ord(c) <= 0x9F or c in "\u2028\u2029" for c in text):
        raise ValueError(f"{name} must not contain control characters")
    return (text.strip().rstrip("/") if strip_slash else text.strip()) or None


def _req_str(value: object, name: str) -> str:
    if (cleaned := _opt_str(_req_type(value, name, str), name)) is None:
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
    if cfg.embedding_backend is cm.EmbeddingBackendKind.NONE:
        return None
    raw = _opt_str(cfg.embedding_model, "embedding_model")
    if (model := raw or _EMBED_DEFAULTS.get(cfg.embedding_backend)) is None:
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


def _dedupe_channel[MatchT: (cm.SemanticMatch, cm.SparseMatch)](
    matches: Sequence[MatchT], item_type: type[MatchT], name: str
) -> list[tuple[str, MatchT, float]]:
    ordered: dict[str, tuple[str, MatchT, float]] = {}
    for match in _req_seq(matches, name, item_type):
        key, _ = _req_str(match.exact_key, "exact_key"), _req_str(match.scope, "scope")
        if isinstance(match, cm.SemanticMatch):
            _req_str(match.entry_id, "entry_id")
            score = _req_score(match.score, "dense score", low=-1.0, high=1.0)
        else:
            score = _req_score(match.bm25_score, "bm25_score", low=0.0)
        if (prev := ordered.get(key)) is None or score > prev[2]:
            ordered[key] = (key, match, score)
    return list(ordered.values())


def _to_cand(
    key: str, m: _Match, eid: str, dense: float | None, bm25: float | None, rrf: float
) -> HybridCandidate:
    raw = m.raw_query.strip() or m.normalized_query.strip()
    base = (eid, key, m.scope.strip(), m.normalized_query, raw)
    return HybridCandidate(*base, m.category, dense, bm25, rrf, dense is not None, bm25 is not None)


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
        key: _to_cand(key, dm, dm.entry_id.strip(), score, None, 1.0 / (k + rank))
        for rank, (key, dm, score) in enumerate(dense, start=1)
    }
    for rank, (key, sm, bm25) in enumerate(sparse, start=1):
        inc = 1.0 / (k + rank)
        if (cur := fused.get(key)) is None:
            fused[key] = _to_cand(key, sm, key, None, bm25, inc)
        else:
            cat = min(cur.category, sm.category, key=_VOL_RANK.__getitem__)
            rq = cur.raw_query or sm.raw_query or sm.normalized_query
            rrf = cur.rrf_score + inc
            fused[key] = replace(
                cur, category=cat, bm25_score=bm25, rrf_score=rrf, from_sparse=True, raw_query=rq
            )
    return sorted(
        fused.values(),
        key=lambda c: (
            -c.rrf_score,
            math.inf if c.dense_score is None else -c.dense_score,
            c.exact_key,
        ),
    )[:top_k]


def _passes_lexical(cand: HybridCandidate, raw_q: str, norm_q: str | None) -> bool:
    cand_raw = cand.raw_query.strip() or cand.normalized_query.strip()
    if not cand_raw or not passes_lexical_entity_guard(raw_q, cand_raw):
        return False
    return norm_q is None or passes_lexical_entity_guard(
        norm_q, cand.normalized_query.strip() or cand_raw
    )


def filter_lexical_candidates(
    candidates: Sequence[HybridCandidate], *, raw_query: str, normalized_query: str | None = None
) -> list[HybridCandidate]:
    """Stage 2 deterministic lexical & entity guard reusing ``cache_volatility``."""
    items = _req_seq(candidates, "candidates", HybridCandidate)
    if not (raw_q := _req_type(raw_query, "raw_query", str)).strip():
        raise ValueError("raw_query must be a non-empty string")
    nq = normalized_query
    if nq is not None and not _req_type(nq, "normalized_query", str).strip():
        raise ValueError("normalized_query must be a non-empty string")
    return [c for c in items if _passes_lexical(c, raw_q, nq)]


def _zone(band: CandidateDecisionBand, sim: float | None, reason: str) -> ZoneDecision:
    return ZoneDecision(band, band is _Band.FAST_ACCEPT, band is _Band.GREY_ZONE, sim, reason)


def _band_precheck(
    dense_score: float | None, *, lexical_ok: bool, category: cm.CacheVolatilityTier
) -> tuple[ZoneDecision | None, float | None]:
    score, valid = None, True
    if dense_score is not None:
        try:
            score = _req_score(dense_score, "dense_score", low=-1.0, high=1.0)
        except ValueError:
            valid = False
    if not lexical_ok:
        return _zone(_Band.REJECT, None, "lexical_guard_rejected"), None
    if category is _Tier.REALTIME:
        return _zone(_Band.REJECT, None, "realtime_category"), None
    if not valid:
        return _zone(_Band.REJECT, None, "invalid_dense_score"), None
    return None, score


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
    pol = _req_type(policy, "policy", cm.EffectiveCachePolicy)
    can_rerank = (
        _req_type(reranker_available, "reranker_available", bool) and pol.cache_rerank_verify
    )
    sparse = _req_type(from_sparse, "from_sparse", bool)
    lex_ok = _req_type(passed_lexical_guard, "passed_lexical_guard", bool)
    rejected, score = _band_precheck(dense_score, lexical_ok=lex_ok, category=_Tier(category))
    if rejected is not None:
        return rejected
    if score is None:
        if not sparse:
            return _zone(_Band.REJECT, None, "no_signal")
        grey_reason = "sparse_grey_zone"
    elif score >= max(pol.cache_similarity_threshold, pol.cache_fast_accept_threshold):
        return _zone(_Band.FAST_ACCEPT, score, "dense_fast_accept")
    elif score < pol.cache_similarity_threshold:
        return _zone(_Band.REJECT, None, "below_similarity_threshold")
    else:
        grey_reason = "dense_grey_zone"
    if not can_rerank:
        return _zone(_Band.REJECT, None, "rerank_unavailable")
    return _zone(_Band.GREY_ZONE, score, grey_reason)


def evaluate_rerank_candidate(
    candidate: HybridCandidate, *, rerank_score: float, policy: cm.EffectiveCachePolicy
) -> ZoneDecision:
    """Stage 4 symmetric reranker acceptance gate (strict ``[0.0, 1.0]`` score validation)."""
    cand = _req_type(candidate, "candidate", HybridCandidate)
    pol = _req_type(policy, "policy", cm.EffectiveCachePolicy)
    score = _req_score(rerank_score, "rerank_score", low=0.0, high=1.0)
    raw_d = cand.dense_score
    dense = (
        None if raw_d is None else _req_score(raw_d, "candidate.dense_score", low=-1.0, high=1.0)
    )
    if _Tier(cand.category) is _Tier.REALTIME:
        return _zone(_Band.REJECT, None, "realtime_category")
    if not pol.cache_rerank_verify:
        return _zone(_Band.REJECT, None, "rerank_disabled")
    if score < pol.cache_rerank_threshold:
        return _zone(_Band.REJECT, None, "below_rerank_threshold")
    sim = dense if dense is not None and dense >= 0.0 else score
    return ZoneDecision(_Band.GREY_ZONE, True, False, sim, "rerank_accepted")


def resolve_hit_tier(
    candidate: HybridCandidate,
    *,
    retrieval_mode: cm.CacheRetrievalMode = cm.CacheRetrievalMode.HYBRID,
    rerank_verified: bool = False,
) -> cm.CacheHitTier:
    """Resolve L2 hit tier attribution (``HYBRID``, ``SEMANTIC``, or ``BM25``)."""
    cand = _req_type(candidate, "candidate", HybridCandidate)
    verified = _req_type(rerank_verified, "rerank_verified", bool)
    mode = cm.CacheRetrievalMode(retrieval_mode)
    if mode is cm.CacheRetrievalMode.EXACT_ONLY:
        raise ValueError("cannot resolve L2 hit tier in exact_only retrieval mode")
    origin = (cand.from_dense, cand.from_sparse)
    if origin == (False, False):
        raise ValueError("candidate must originate from dense and/or sparse retrieval")
    if mode is cm.CacheRetrievalMode.BM25:
        return cm.CacheHitTier.BM25
    if verified or origin == (True, True):
        return cm.CacheHitTier.HYBRID
    return cm.CacheHitTier.SEMANTIC if cand.from_dense else cm.CacheHitTier.BM25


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
    ver = _req_int(entry_version, "entry_version", 1)
    fp = _req_str(embedding_fingerprint, "embedding_fingerprint")
    key, scope = _req_str(src.cache_key, "entry.cache_key"), _req_str(src.scope, "entry.scope")
    ctx_hash = _req_str(src.context_hash, "entry.context_hash")
    tier = _Tier(src.category if category is None else category)
    if tier is _Tier.REALTIME:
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
        context_hash=ctx_hash,
        embedding_fingerprint=fp,
        normalized_query=src.normalized_query,
        raw_query=src.raw_query,
        category=tier,
        pinned=src.pinned,
        entry_version=ver,
        created_at_epoch=created_ep,
        expires_at_epoch=expires_ep,
    )


def plan_reclassification_update(
    *,
    current_category: cm.CacheVolatilityTier,
    new_category: cm.CacheVolatilityTier,
    new_sub_category: str | None,
    cacheable: bool,
    recommended_ttl_seconds: int,
    created_at: datetime,
    policy: cm.EffectiveCachePolicy,
) -> ReclassifyOutcome:
    """Plan an atomic L1/L2 reclassification update or versioned delete (UI-09 + TLA-06)."""
    cur, nxt = _Tier(current_category), _Tier(new_category)
    sub = _opt_str(new_sub_category, "new_sub_category")
    is_cacheable = _req_type(cacheable, "cacheable", bool)
    ttl = _req_int(recommended_ttl_seconds, "recommended_ttl_seconds")
    created_utc = _req_utc(created_at, "created_at")
    pol = _req_type(policy, "policy", cm.EffectiveCachePolicy)
    if not is_cacheable:
        return ReclassifyOutcome("delete", _Tier.REALTIME, sub, 0, None, "not_cacheable")
    if _Tier.REALTIME in (cur, nxt):
        return ReclassifyOutcome("delete", _Tier.REALTIME, sub, 0, None, "realtime_category")
    if ttl <= 0:
        return ReclassifyOutcome("delete", _Tier.REALTIME, sub, 0, None, "non_positive_ttl")
    tier = _Tier.DYNAMIC if cur is _Tier.DYNAMIC else nxt
    if (ceiling := ttl_for_volatility(tier, pol)) <= 0:
        return ReclassifyOutcome("delete", _Tier.REALTIME, sub, 0, None, "policy_disallows_caching")
    clamped = min(ttl, ceiling)
    reason = "dynamic_floor_preserved" if tier is not nxt else "reclassified"
    expires_at = created_utc + timedelta(seconds=clamped)
    return ReclassifyOutcome("update", tier, sub, clamped, expires_at, reason)


__all__ = [
    "DEFAULT_MAX_CANDIDATES",
    "DEFAULT_RRF_K",
    "VAULT_SERVICES",
    "CandidateDecisionBand",
    "HybridCandidate",
    "ReclassifyOutcome",
    "SemanticRuntimeKey",
    "ZoneDecision",
    "build_semantic_pointer",
    "classify_candidate_band",
    "compute_runtime_config_key",
    "effective_cache_fingerprint",
    "evaluate_rerank_candidate",
    "filter_lexical_candidates",
    "fuse_hybrid_candidates",
    "plan_reclassification_update",
    "resolve_hit_tier",
    "vault_slot_name",
]
