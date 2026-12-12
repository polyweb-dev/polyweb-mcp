"""Embedded SQLite WAL float32 vector store implementing :class:`SemanticCacheStore`.

Stores pointers-only, L2-normalized little-endian IEEE-754 ``float32`` vectors
in ``semantic_vectors`` of ``polyweb-cache.db`` and scores candidate rows via
C-level ``math.sumprod()`` with zero third-party dependencies. Atomic conditional
upserts and versioned CAS deletes uphold TLA-06 ``entry_version`` monotonicity.
"""

from __future__ import annotations

import array
import logging
import math
import sqlite3
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Final

from polyweb.models import cache as cm
from polyweb.persistence.cache.sqlite_schema import ensure_cache_database
from polyweb.persistence.sqlite_fast import SQLiteFastExecutor

_LOGGER = logging.getLogger(__name__)
MAX_VECTOR_DIMENSIONS: Final[int] = 16_384
DEFAULT_MAX_SCAN_ROWS: Final[int] = 10_000
_MAX_SCOPE_FILTERS: Final[int] = 400
_DELETE_CHUNK_SIZE: Final[int] = 400
_F32_ITEMSIZE: Final[int] = array.array("f").itemsize
_NORM_EPSILON: Final[float] = 1e-12
_UNIT_NORM_SQ_TOL: Final[float] = 1e-2
_MAX_COSINE_ABS: Final[float] = 1.001
_MIN_SQLITE_INT: Final[int] = -(1 << 63)
_MAX_SQLITE_INT: Final[int] = (1 << 63) - 1

_UPSERT_SQL: Final[str] = """
INSERT INTO semantic_vectors (
    entry_id, exact_key, scope, context_hash, embedding_fingerprint, normalized_query,
    raw_query, category, pinned, entry_version, created_at, expires_at, dimensions, vector_f32
) VALUES (
    :entry_id, :exact_key, :scope, :context_hash, :embedding_fingerprint, :normalized_query,
    :raw_query, :category, :pinned, :entry_version, :created_at, :expires_at, :dimensions,
    :vector_f32
)
ON CONFLICT(entry_id) DO UPDATE SET
    exact_key = excluded.exact_key, scope = excluded.scope, context_hash = excluded.context_hash,
    embedding_fingerprint = excluded.embedding_fingerprint,
    normalized_query = excluded.normalized_query, raw_query = excluded.raw_query,
    category = excluded.category,
    pinned = CASE WHEN excluded.entry_version > semantic_vectors.entry_version
        THEN excluded.pinned ELSE MAX(semantic_vectors.pinned, excluded.pinned) END,
    entry_version = excluded.entry_version, created_at = excluded.created_at,
    expires_at = excluded.expires_at, dimensions = excluded.dimensions,
    vector_f32 = excluded.vector_f32
WHERE excluded.entry_version >= semantic_vectors.entry_version
"""

_QUERY_SQL_TEMPLATE: Final[str] = (
    "SELECT entry_id, exact_key, scope, normalized_query, raw_query, category, vector_f32 "
    "FROM semantic_vectors WHERE scope IN ({placeholders}) AND context_hash = ? "
    "AND embedding_fingerprint = ? AND expires_at > ? AND dimensions = ? "
    "AND category != 'realtime' ORDER BY pinned DESC, created_at DESC, entry_id ASC LIMIT ?"
)

_DELETE_IF_VERSION_SQL: Final[str] = (
    "DELETE FROM semantic_vectors WHERE entry_id = ? AND entry_version = ?"
)


def _require_bool(value: object, name: str) -> bool:
    if not isinstance(value, bool):
        raise TypeError(f"{name} must be a bool")
    return value


def _require_str(value: object, name: str) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{name} must be a string")
    return value


def _require_nonempty_str(value: object, name: str) -> str:
    text = _require_str(value, name)
    if not text.strip():
        raise ValueError(f"{name} must be a non-empty string")
    return text


def _require_int(
    value: object,
    name: str,
    *,
    minimum: int = _MIN_SQLITE_INT,
    maximum: int = _MAX_SQLITE_INT,
) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an integer")
    if value < minimum or value > maximum:
        raise ValueError(f"{name} must be between {minimum} and {maximum}")
    return value


def _finite_float(value: object, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a finite number")
    try:
        num = float(value)
    except OverflowError as exc:
        raise ValueError(f"{name} must be finite") from exc
    if not math.isfinite(num):
        raise ValueError(f"{name} must be finite")
    return num


def _unique_strings(values: Sequence[str], name: str) -> list[str]:
    if isinstance(values, (str, bytes, bytearray, memoryview)) or not isinstance(values, Sequence):
        raise TypeError(f"{name} must be a sequence of strings, not str or bytes")
    seen: set[str] = set()
    out: list[str] = []
    for item in values:
        if not isinstance(item, str):
            raise TypeError(f"{name} elements must be strings")
        if item and item not in seen:
            seen.add(item)
            out.append(item)
    return out


def _category(raw: object) -> cm.CacheVolatilityTier:
    try:
        return cm.CacheVolatilityTier(str(raw or ""))
    except ValueError:
        return cm.CacheVolatilityTier.SEMI_STATIC


def _swap_if_big_endian(values: array.array[float]) -> array.array[float]:
    if sys.byteorder == "big":
        values.byteswap()
    return values


def _normalize_f32(
    vector: Sequence[float], *, expected_dim: int | None = None
) -> array.array[float]:
    if isinstance(vector, (str, bytes, bytearray, memoryview)) or not isinstance(vector, Sequence):
        raise TypeError("dense_vector must be a sequence of finite numbers")
    dim = len(vector)
    if dim < 1 or dim > MAX_VECTOR_DIMENSIONS:
        raise ValueError(f"dense_vector length must be between 1 and {MAX_VECTOR_DIMENSIONS}")
    if expected_dim is not None and dim != expected_dim:
        raise ValueError(
            f"dense_vector length {dim} does not match expected dimensions {expected_dim}"
        )
    floats = [_finite_float(item, "dense_vector") for item in vector]
    norm = math.sqrt(math.sumprod(floats, floats))
    if not math.isfinite(norm) or norm <= _NORM_EPSILON:
        raise ValueError("dense_vector must have a finite non-zero norm")
    inv = 1.0 / norm
    return array.array("f", (val * inv for val in floats))


def encode_normalized_f32(vector: Sequence[float], *, expected_dim: int | None = None) -> bytes:
    """Validate, L2-normalize, and encode a vector as canonical little-endian float32."""
    return _swap_if_big_endian(_normalize_f32(vector, expected_dim=expected_dim)).tobytes()


def _cosine_score(query_unit: array.array[float], blob: object) -> float | None:
    if not isinstance(blob, (bytes, bytearray, memoryview)):
        return None
    raw = bytes(blob)
    if len(raw) != len(query_unit) * _F32_ITEMSIZE:
        return None
    stored = array.array("f")
    stored.frombytes(raw)
    _swap_if_big_endian(stored)
    norm_sq = math.sumprod(stored, stored)
    if not math.isfinite(norm_sq) or abs(norm_sq - 1.0) > _UNIT_NORM_SQ_TOL:
        return None
    dot = math.sumprod(query_unit, stored)
    if not math.isfinite(dot) or abs(dot) > _MAX_COSINE_ABS:
        return None
    return max(-1.0, min(1.0, dot))


def _upsert_params(
    pointer: cm.SemanticPointer,
    *,
    dense_vector: Sequence[float],
    expected_dim: int | None,
) -> dict[str, int | str | bytes]:
    if not isinstance(pointer, cm.SemanticPointer):
        raise TypeError("pointer must be a SemanticPointer")
    blob = encode_normalized_f32(dense_vector, expected_dim=expected_dim)
    return {
        "entry_id": _require_nonempty_str(pointer.entry_id, "entry_id"),
        "exact_key": _require_nonempty_str(pointer.exact_key, "exact_key"),
        "scope": _require_nonempty_str(pointer.scope, "scope"),
        "context_hash": _require_nonempty_str(pointer.context_hash, "context_hash"),
        "embedding_fingerprint": _require_nonempty_str(
            pointer.embedding_fingerprint, "embedding_fingerprint"
        ),
        "normalized_query": _require_str(pointer.normalized_query, "normalized_query"),
        "raw_query": _require_str(pointer.raw_query, "raw_query"),
        "category": cm.CacheVolatilityTier(pointer.category).value,
        "pinned": int(_require_bool(pointer.pinned, "pinned")),
        "entry_version": _require_int(pointer.entry_version, "entry_version", minimum=1),
        "created_at": _require_int(pointer.created_at_epoch, "created_at_epoch"),
        "expires_at": _require_int(pointer.expires_at_epoch, "expires_at_epoch"),
        "dimensions": len(blob) // _F32_ITEMSIZE,
        "vector_f32": blob,
    }


def _score_rows(
    rows: Sequence[sqlite3.Row],
    query_unit: array.array[float],
    *,
    min_score: float,
    limit: int,
) -> list[cm.SemanticMatch]:
    matches: list[cm.SemanticMatch] = []
    for row in rows:
        score = _cosine_score(query_unit, row["vector_f32"])
        if score is None:
            _LOGGER.warning("Skipping corrupt semantic vector %r", row["entry_id"])
            continue
        if score < min_score:
            continue
        matches.append(
            cm.SemanticMatch(
                entry_id=str(row["entry_id"]),
                exact_key=str(row["exact_key"]),
                scope=str(row["scope"]),
                normalized_query=str(row["normalized_query"]),
                raw_query=str(row["raw_query"]),
                category=_category(row["category"]),
                score=score,
            )
        )
    matches.sort(key=lambda item: (-item.score, item.entry_id))
    return matches[:limit]


class SQLiteVectorCacheStore:
    """Embedded SQLite WAL ``SemanticCacheStore`` using pure-stdlib float32 scans."""

    def __init__(
        self,
        database_path: Path | str | None = None,
        *,
        executor: SQLiteFastExecutor | None = None,
        max_scan_rows: int = DEFAULT_MAX_SCAN_ROWS,
    ) -> None:
        self._max_scan_rows = _require_int(max_scan_rows, "max_scan_rows", minimum=1)
        if executor is not None:
            if not isinstance(executor, SQLiteFastExecutor):
                raise TypeError("executor must be a SQLiteFastExecutor")
            if database_path is not None:
                raise ValueError("Provide either database_path or executor, not both")
            self.database_path = executor.database_path
            self.executor = executor
            self._owns_executor = False
        elif database_path is not None:
            self.database_path = ensure_cache_database(database_path)
            self.executor = SQLiteFastExecutor(self.database_path)
            self._owns_executor = True
        else:
            raise ValueError("Either database_path or executor is required")
        self._dimensions: int | None = None

    @property
    def backend_kind(self) -> cm.CacheBackendKind:
        return cm.CacheBackendKind.SQLITE

    @property
    def dimensions(self) -> int | None:
        return self._dimensions

    async def ensure_ready(self, *, dimensions: int) -> None:
        """Validate active vector dimensions and verify executor and schema readiness."""
        dims = _require_int(dimensions, "dimensions", minimum=1, maximum=MAX_VECTOR_DIMENSIONS)
        await self.executor.read(
            lambda conn: conn.execute("SELECT 1 FROM semantic_vectors LIMIT 1").fetchone()
        )
        self._dimensions = dims

    async def upsert_pointer(
        self, pointer: cm.SemanticPointer, *, dense_vector: Sequence[float]
    ) -> bool:
        """Atomically upsert a vector pointer unless a newer ``entry_version`` won the race."""
        params = _upsert_params(pointer, dense_vector=dense_vector, expected_dim=self._dimensions)
        return await self.executor.write_tx(
            lambda conn: conn.execute(_UPSERT_SQL, params).rowcount > 0
        )

    async def query_similar(
        self,
        *,
        scopes: Sequence[str],
        context_hash: str,
        embedding_fingerprint: str,
        dense_vector: Sequence[float],
        now_epoch: int,
        limit: int = 5,
        min_score: float = 0.80,
    ) -> list[cm.SemanticMatch]:
        """Run a lock-free WAL cosine scan over bounded, unexpired candidate pointers."""
        unique_scopes = _unique_strings(scopes, "scopes")
        if len(unique_scopes) > _MAX_SCOPE_FILTERS:
            raise ValueError(f"scopes must contain at most {_MAX_SCOPE_FILTERS} unique entries")
        ctx_hash = _require_nonempty_str(context_hash, "context_hash")
        fingerprint = _require_nonempty_str(embedding_fingerprint, "embedding_fingerprint")
        now_ep = _require_int(now_epoch, "now_epoch")
        top_k = _require_int(limit, "limit", minimum=1)
        threshold = _finite_float(min_score, "min_score")
        query_unit = _normalize_f32(dense_vector, expected_dim=self._dimensions)
        if not unique_scopes:
            return []
        sql = _QUERY_SQL_TEMPLATE.format(placeholders=",".join("?" for _ in unique_scopes))
        args = (*unique_scopes, ctx_hash, fingerprint, now_ep, len(query_unit), self._max_scan_rows)
        rows = await self.executor.read(
            lambda conn: conn.execute(sql, args).fetchall(), priority=True
        )
        return _score_rows(rows, query_unit, min_score=threshold, limit=top_k)

    async def delete_by_keys(self, exact_keys: Sequence[str]) -> int:
        """Delete all vector pointers for ``exact_keys`` in bounded SQLite parameter chunks."""
        keys = _unique_strings(exact_keys, "exact_keys")
        if not keys:
            return 0

        def _write(conn: sqlite3.Connection) -> int:
            removed = 0
            for start in range(0, len(keys), _DELETE_CHUNK_SIZE):
                chunk = keys[start : start + _DELETE_CHUNK_SIZE]
                placeholders = ",".join("?" for _ in chunk)
                cur = conn.execute(
                    f"DELETE FROM semantic_vectors WHERE exact_key IN ({placeholders})",
                    chunk,
                )
                removed += int(cur.rowcount)
            return removed

        return await self.executor.write_tx(_write)

    async def delete_if_version(self, *, entry_id: str, expected_entry_version: int) -> bool:
        """Atomically delete ``entry_id`` only when its stored ``entry_version`` matches."""
        eid = _require_nonempty_str(entry_id, "entry_id")
        ver = _require_int(expected_entry_version, "expected_entry_version", minimum=1)
        return await self.executor.write_tx(
            lambda conn: conn.execute(_DELETE_IF_VERSION_SQL, (eid, ver)).rowcount > 0
        )

    async def health_check(self) -> tuple[bool, str]:
        """Run a lightweight WAL count query, failing open on SQLite or lifecycle errors."""
        try:
            count = await self.executor.read(
                lambda conn: int(
                    conn.execute("SELECT COUNT(*) FROM semantic_vectors").fetchone()[0]
                )
            )
        except (sqlite3.Error, RuntimeError, OSError) as exc:
            return False, f"SQLite vector store unavailable: {exc}"
        return True, f"SQLite vector store ready ({count} pointers)"

    async def aclose(self) -> None:
        """Close the executor only when owned by this store; idempotent."""
        if self._owns_executor:
            self.executor.close()


__all__ = [
    "DEFAULT_MAX_SCAN_ROWS",
    "MAX_VECTOR_DIMENSIONS",
    "SQLiteVectorCacheStore",
    "encode_normalized_f32",
]
