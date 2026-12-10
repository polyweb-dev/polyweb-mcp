"""Embedded SQLite int8 scalar-quantized vector store implementing SemanticCacheStore.

Stores pointers-only quantized vectors in the ``semantic_vectors`` table of
``polyweb-cache.db`` with zero external infrastructure or binary dependencies.
Ideal for single-node local/small deployments and unit/integration testing;
enterprise deployments swap in :class:`QdrantSemanticStore` via config.
"""

from __future__ import annotations

import array
import math
import sqlite3
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from polyweb.models.cache import (
    CacheBackendKind,
    CacheVolatilityTier,
    SemanticMatch,
    SemanticPointer,
)
from polyweb.persistence.cache.sqlite_schema import ensure_cache_database
from polyweb.persistence.sqlite_fast import SQLiteFastExecutor


def quantize_int8(vector: Sequence[float]) -> tuple[bytes, float]:
    """Symmetric int8 scalar quantization of a unit-normalized float vector."""

    if not vector:
        return b"", 1.0
    max_abs = max(abs(float(v)) for v in vector)
    scale = max_abs / 127.0 if max_abs > 1e-12 else 1.0
    inv = 1.0 / scale
    arr = array.array("b", (max(-127, min(127, round(float(v) * inv))) for v in vector))
    return arr.tobytes(), float(scale)


def _cosine_with_quantized(
    query_vec: Sequence[float],
    query_norm: float,
    blob: bytes,
    scale: float,
) -> float:
    if not blob or query_norm <= 1e-12:
        return 0.0
    stored = array.array("b")
    stored.frombytes(blob)
    if len(stored) != len(query_vec):
        return 0.0
    dot = 0.0
    stored_sq = 0.0
    for q_val, s_int in zip(query_vec, stored, strict=True):
        s_val = s_int * scale
        dot += q_val * s_val
        stored_sq += s_val * s_val
    if stored_sq <= 1e-12:
        return 0.0
    return max(-1.0, min(1.0, dot / (query_norm * math.sqrt(stored_sq))))


def _upsert_vector_sync(
    conn: sqlite3.Connection,
    pointer: SemanticPointer,
    blob: bytes,
    scale: float,
    dimensions: int,
) -> None:
    conn.execute(
        """
        INSERT OR REPLACE INTO semantic_vectors (
            entry_id, exact_key, scope, filter_hash, embedding_fingerprint,
            normalized_query, raw_query, category, pinned, expires_at,
            dimensions, scale, vector_int8
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            pointer.entry_id,
            pointer.exact_key,
            pointer.scope,
            pointer.filter_hash,
            pointer.embedding_fingerprint,
            pointer.normalized_query,
            pointer.raw_query,
            pointer.category.value,
            int(pointer.pinned),
            pointer.expires_at_epoch,
            dimensions,
            scale,
            sqlite3.Binary(blob),
        ),
    )


def _query_vectors_sync(
    conn: sqlite3.Connection,
    *,
    scopes: Sequence[str],
    filter_hash: str,
    embedding_fingerprint: str,
    dense_vector: Sequence[float],
    now_epoch: int,
    limit: int,
    min_score: float,
) -> list[SemanticMatch]:
    if not scopes or not dense_vector:
        return []
    placeholders = ",".join("?" for _ in scopes)
    rows = conn.execute(
        f"""
        SELECT entry_id, exact_key, scope, normalized_query, raw_query, category,
               scale, vector_int8
        FROM semantic_vectors
        WHERE scope IN ({placeholders})
          AND filter_hash = ?
          AND embedding_fingerprint = ?
          AND dimensions = ?
          AND expires_at > ?
        """,
        (*scopes, filter_hash, embedding_fingerprint, len(dense_vector), now_epoch),
    ).fetchall()
    q_norm = math.sqrt(sum(v * v for v in dense_vector))
    scored: list[SemanticMatch] = []
    for row in rows:
        score = _cosine_with_quantized(dense_vector, q_norm, bytes(row[7]), float(row[6]))
        if score >= min_score:
            scored.append(
                SemanticMatch(
                    entry_id=str(row[0]),
                    exact_key=str(row[1]),
                    scope=str(row[2]),
                    normalized_query=str(row[3]),
                    raw_query=str(row[4]),
                    score=round(score, 6),
                    category=CacheVolatilityTier(str(row[5])),
                )
            )
    scored.sort(key=lambda item: item.score, reverse=True)
    return scored[: max(1, limit)]


def _delete_vectors_sync(
    conn: sqlite3.Connection,
    *,
    entry_ids: Sequence[str] | None,
    scope_prefix: str | None,
    category: CacheVolatilityTier | None,
    expired_before_epoch: int | None,
) -> int:
    clauses: list[str] = []
    params: list[Any] = []
    if entry_ids:
        placeholders = ",".join("?" for _ in entry_ids)
        clauses.append(f"(entry_id IN ({placeholders}) OR exact_key IN ({placeholders}))")
        params.extend(entry_ids)
        params.extend(entry_ids)
    if scope_prefix:
        clauses.append("scope LIKE ?")
        params.append(f"{scope_prefix}%")
    if category is not None:
        clauses.append("category = ?")
        params.append(category.value)
    if expired_before_epoch is not None:
        clauses.append("expires_at <= ?")
        params.append(expired_before_epoch)
    if not clauses:
        return 0
    cur = conn.execute(f"DELETE FROM semantic_vectors WHERE {' AND '.join(clauses)}", params)
    return max(0, cur.rowcount)


class SQLiteVectorStore:
    """Embedded SQLite-backed ``SemanticCacheStore`` sharing ``polyweb-cache.db``."""

    def __init__(
        self,
        database_path: str | Path,
        *,
        executor: SQLiteFastExecutor | None = None,
    ) -> None:
        self._path = ensure_cache_database(Path(database_path))
        self._owns_executor = executor is None
        self._executor = executor or SQLiteFastExecutor(self._path, reader_count=2)

    @property
    def backend_kind(self) -> CacheBackendKind:
        return CacheBackendKind.SQLITE

    async def ensure_ready(self, *, dimensions: int) -> None:
        del dimensions

    async def upsert_pointer(
        self,
        pointer: SemanticPointer,
        *,
        dense_vector: Sequence[float],
        sparse_indices: Sequence[int] | None = None,
        sparse_values: Sequence[float] | None = None,
    ) -> None:
        del sparse_indices, sparse_values
        blob, scale = quantize_int8(dense_vector)
        dims = len(dense_vector)
        await self._executor.write_tx(
            lambda conn: _upsert_vector_sync(conn, pointer, blob, scale, dims)
        )

    async def query_similar(
        self,
        *,
        scopes: Sequence[str],
        filter_hash: str,
        embedding_fingerprint: str,
        dense_vector: Sequence[float],
        now_epoch: int,
        limit: int = 5,
        min_score: float = 0.80,
        sparse_indices: Sequence[int] | None = None,
        sparse_values: Sequence[float] | None = None,
        hybrid: bool = False,
    ) -> list[SemanticMatch]:
        del sparse_indices, sparse_values, hybrid
        return await self._executor.read(
            lambda conn: _query_vectors_sync(
                conn,
                scopes=scopes,
                filter_hash=filter_hash,
                embedding_fingerprint=embedding_fingerprint,
                dense_vector=dense_vector,
                now_epoch=now_epoch,
                limit=limit,
                min_score=min_score,
            )
        )

    async def update_pointer_metadata(
        self,
        *,
        entry_id: str,
        category: CacheVolatilityTier,
        expires_at_epoch: int,
        pinned: bool | None = None,
    ) -> None:
        def _update(conn: sqlite3.Connection) -> None:
            if pinned is None:
                conn.execute(
                    "UPDATE semantic_vectors SET category = ?, expires_at = ? "
                    "WHERE entry_id = ? OR exact_key = ?",
                    (category.value, expires_at_epoch, entry_id, entry_id),
                )
            else:
                conn.execute(
                    "UPDATE semantic_vectors SET category = ?, expires_at = ?, pinned = ? "
                    "WHERE entry_id = ? OR exact_key = ?",
                    (category.value, expires_at_epoch, int(pinned), entry_id, entry_id),
                )

        await self._executor.write_tx(_update)

    async def delete_pointers(
        self,
        *,
        entry_ids: Sequence[str] | None = None,
        scope_prefix: str | None = None,
        category: CacheVolatilityTier | None = None,
        expired_before_epoch: int | None = None,
    ) -> int:
        return await self._executor.write_tx(
            lambda conn: _delete_vectors_sync(
                conn,
                entry_ids=entry_ids,
                scope_prefix=scope_prefix,
                category=category,
                expired_before_epoch=expired_before_epoch,
            )
        )

    async def health_check(self) -> tuple[bool, str]:
        try:
            count = await self._executor.read(
                lambda conn: int(
                    conn.execute("SELECT COUNT(*) FROM semantic_vectors").fetchone()[0]
                )
            )
            return True, f"SQLite embedded vector store ready ({count} pointers)"
        except Exception as exc:
            return False, f"SQLite vector store error: {exc}"

    async def aclose(self) -> None:
        if self._owns_executor:
            self._executor.close()


__all__ = ["SQLiteVectorStore", "quantize_int8"]
