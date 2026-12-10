"""Deterministic sparse BM25-compatible term hashing for hybrid dense + sparse retrieval."""

from __future__ import annotations

import hashlib
import math
import re
from collections import Counter

_TERM_RE = re.compile(r"[a-z0-9]+")
_STOPWORDS = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "by",
        "for",
        "from",
        "in",
        "is",
        "it",
        "of",
        "on",
        "or",
        "that",
        "the",
        "to",
        "was",
        "were",
    }
)
# Keep indices comfortably inside Qdrant's uint32 sparse vector index space.
_SPARSE_HASH_SPACE = (1 << 24) - 1


def _term_index(token: str) -> int:
    digest = hashlib.blake2b(token.encode("utf-8"), digest_size=4).digest()
    return int.from_bytes(digest, "big") & _SPARSE_HASH_SPACE


def encode_sparse_terms(text: str) -> tuple[list[int], list[float]]:
    """Convert normalized query text into sorted ``(indices, values)`` sparse BM25 TF weights.

    Qdrant's ``modifier="idf"`` applies corpus-wide IDF on top of these sublinear
    term-frequency weights, providing genuine hybrid BM25 + dense retrieval with
    zero external sparse model required.
    """

    tokens = [
        tok for tok in _TERM_RE.findall(text.lower()) if len(tok) > 1 and tok not in _STOPWORDS
    ]
    if not tokens:
        tokens = _TERM_RE.findall(text.lower())
    if not tokens:
        return [], []
    counts: Counter[int] = Counter(_term_index(tok) for tok in tokens)
    pairs = sorted((idx, 1.0 + math.log(cnt)) for idx, cnt in counts.items())
    return [idx for idx, _ in pairs], [val for _, val in pairs]


__all__ = ["encode_sparse_terms"]
