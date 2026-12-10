"""Embedded SQLite float32 vector store implementing SemanticCacheStore.

Stores pointers-only L2-normalized ``array('f')`` vectors in ``semantic_vectors``
of ``polyweb-cache.db`` and scores candidates via C-level ``math.sumprod()`` with
zero external dependencies. Atomic existence checks against ``exact_search_cache``
inside ``write_tx`` prevent orphan resurrection after purges and preserve live
``pinned`` flags.
"""

from __future__ import annotations

import array
import math
import sqlite3
from collections.abc import Iterator, Sequence
from pathlib import Path

from polyweb.models.cache import (
    CacheBackendKind,
    CacheVolatilityTier,
    SemanticMatch,
    SemanticPointer,
)
from polyweb.persistence.cache.sqlite_schema import ensure_cache_database
from polyweb.persistence.sqlite_fast import SQLiteFastExecutor

_SQLITE_IN_CHUNK = 400


def _chunks(items: Sequence[str], size: int = _SQLITE_IN_CHUNK) -> Iterator[Sequence[str]]:
    for idx in range(0, len(items), size):
        yield items[idx : idx + size]


def encode_normalized_f32(vector: Sequence[float]) -> bytes:
    """Validate finiteness, L2-normalize, and pack into IEEE-754 float32 bytes."""

    if not vector:
        return b""
    floats = [float(v) for v in vector]
    if not all(math.isfinite(v) for v in floats):
        raise ValueError("vector contains non-finite values (NaN or Inf)")
    norm = math.sqrt(math.sumprod(floats, floats))
    if not math.isfinite(norm) or norm <= 1e-12:
        return array.array("f", (0.0 for _ in floats)).tobytes()
    inv = 1.0 / norm
    return array.array("f", (v * inv for v in floats)).tobytes()


def _prepare_unit_query(dense_vector: Sequence[float]) -> array.array[float] | None:
    if not dense_vector:
        return None
    floats = [float(v) for v in dense_vector]
    if not all(math.isfinite(v) for v in floats):
        return None
    norm = math.sqrt(math.sumprod(floats, floats))
    if not math.isfinite(norm) or norm <= 1e-12:
        return None
    inv = 1.0 / norm
    return array.array("f", (v * inv for v in floats))


def _cosine_f32(query_unit: array.array[float], blob: bytes) -> float:
    if not blob:
        return 0.0
    stored = array.array("f")
    stored.frombytes(blob)
    if len(stored) != len(query_unit):
        return 0.0
    dot = math.sumprod(query_unit, stored)
    if not math.isfinite(dot):
        return 0.0
    return max(-1.0, min(1.0, dot))


def _upsert_vector_sync(
    conn: sqlite3.Connection,
    pointer: SemanticPointer,
    blob: bytes,
    dimensions: int,
) -> None:
    """Upsert vector only if matching ``(cache_key, created_at)`` still exists in L1.

    Copying live ``e.pinned`` from ``exact_search_cache`` inside the same write
    transaction prevents both orphan resurrection after purge and stale ``pinned``
    clobbering.
    """

    if pointer.created_at_epoch > 0:
        conn.execute(
            """
            INSERT INTO semantic_vectors (
                entry_id, exact_key, scope, context_hash, embedding_fingerprint,
                normalized_query, raw_query, category, pinned, created_at, expires_at,
                dimensions, vector_f32
            )
            SELECT ?, ?, ?, ?, ?, ?, ?, ?, e.pinned, e.created_at, ?, ?, ?
            FROM exact_search_cache e
            WHERE e.cache_key = ? AND e.created_at = ?
            ON CONFLICT(entry_id) DO UPDATE SET
                exact_key = excluded.exact_key,
                scope = excluded.scope,
                context_hash = excluded.context_hash,
                embedding_fingerprint = excluded.embedding_fingerprint,
                normalized_query = excluded.normalized_query,
                raw_query = excluded.raw_query,
                category = excluded.category,
                pinned = excluded.pinned,
                created_at = excluded.created_at,
                expires_at = excluded.expires_at,
                dimensions = excluded.dimensions,
                vector_f32 = excluded.vector_f32
            WHERE semantic_vectors.created_at <= excluded.created_at
            """,
            (
                pointer.entry_id,
                pointer.exact_key,
                pointer.scope,
                pointer.context_hash,
                pointer.embedding_fingerprint,
                pointer.normalized_query,
                pointer.raw_query,
                pointer.category.value,
                pointer.expires_at_epoch,
                dimensions,
                sqlite3.Binary(blob),
                pointer.exact_key,
                pointer.created_at_epoch,
            ),
        )
        return
    conn.execute(
        """
        INSERT INTO semantic_vectors (
            entry_id, exact_key, scope, context_hash, embedding_fingerprint,
            normalized_query, raw_query, category, pinned, created_at, expires_at,
            dimensions, vector_f32
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(entry_id) DO UPDATE SET
            exact_key = excluded.exact_key,
            scope = excluded.scope,
            context_hash = excluded.context_hash,
            embedding_fingerprint = excluded.embedding_fingerprint,
            normalized_query = excluded.normalized_query,
            raw_query = excluded.raw_query,
            category = excluded.category,
            pinned = MAX(semantic_vectors.pinned, excluded.pinned),
            created_at = excluded.created_at,
            expires_at = excluded.expires_at,
            dimensions = excluded.dimensions,
            vector_f32 = excluded.vector_f32
        """,
        (
            pointer.entry_id,
            pointer.exact_key,
            pointer.scope,
            pointer.context_hash,
            pointer.embedding_fingerprint,
            pointer.normalized_query,
            pointer.raw_query,
            pointer.category.value,
            int(pointer.pinned),
            pointer.created_at_epoch,
            pointer.expires_at_epoch,
            dimensions,
            sqlite3.Binary(blob),
        ),
    )


def _query_vectors_sync(
    conn: sqlite3.Connection,
    *,
    scopes: Sequence[str],
    context_hash: str,
    embedding_fingerprint: str,
    dense_vector: Sequence[float],
    now_epoch: int,
    limit: int,
    min_score: float,
) -> list[SemanticMatch]:
    q_unit = _prepare_unit_query(dense_vector)
    if not scopes or q_unit is None:
        return []
    placeholders = ",".join("?" for _ in scopes)
    rows = conn.execute(
        f"""
        SELECT entry_id, exact_key, scope, normalized_query, raw_query, category, vector_f32
        FROM semantic_vectors
        WHERE scope IN ({placeholders})
          AND context_hash = ?
          AND embedding_fingerprint = ?
          AND dimensions = ?
          AND category != 'realtime'
          AND expires_at > ?
        """,
        (*scopes, context_hash, embedding_fingerprint, len(q_unit), now_epoch),
    ).fetchall()
    scored: list[SemanticMatch] = []
    for row in rows:
        score = _cosine_f32(q_unit, bytes(row[6]))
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


def _delete_vectors_by_keys_sync(conn: sqlite3.Connection, entry_ids: Sequence[str]) -> int:
    if not entry_ids:
        return 0
    total = 0
    for chunk in _chunks(entry_ids):
        placeholders = ",".join("?" for _ in chunk)
        cur = conn.execute(
            f"DELETE FROM semantic_vectors "
            f"WHERE entry_id IN ({placeholders}) OR exact_key IN ({placeholders})",
            (*chunk, *chunk),
        )
        total += max(0, cur.rowcount)
    return total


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
    ) -> None:
        blob = encode_normalized_f32(dense_vector)
        dims = len(dense_vector)
        await self._executor.write_tx(lambda conn: _upsert_vector_sync(conn, pointer, blob, dims))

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
    ) -> list[SemanticMatch]:
        return await self._executor.read(
            lambda conn: _query_vectors_sync(
                conn,
                scopes=scopes,
                context_hash=context_hash,
                embedding_fingerprint=embedding_fingerprint,
                dense_vector=dense_vector,
                now_epoch=now_epoch,
                limit=limit,
                min_score=min_score,
            )
        )

    async def delete_by_keys(self, entry_ids: Sequence[str]) -> int:
        keys = list(entry_ids)
        return await self._executor.write_tx(lambda conn: _delete_vectors_by_keys_sync(conn, keys))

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


__all__ = ["SQLiteVectorStore", "encode_normalized_f32"]
