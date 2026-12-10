"""Pluggable vector-store Protocol seam for Polyweb's tiered cache.

L1 exact search, L3 URL fetch, FTS5 BM25, and metrics live directly on
:class:`~polyweb.persistence.cache.sqlite_store.SQLiteCacheStore`. Only the
optional L2 vector backend is abstracted behind :class:`SemanticCacheStore` so
enterprise deployments can swap SQLite, Qdrant, pgvector, or Milvus without
touching orchestration code.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol, runtime_checkable

from polyweb.models.cache import (
    CacheBackendKind,
    SemanticMatch,
    SemanticPointer,
)

if TYPE_CHECKING:
    from polyweb.persistence.cache.sqlite_store import SQLiteCacheStore


@runtime_checkable
class SemanticCacheStore(Protocol):
    """Pluggable pointers-only L2 vector store (SQLite / Qdrant / enterprise)."""

    @property
    def backend_kind(self) -> CacheBackendKind: ...

    async def ensure_ready(self, *, dimensions: int) -> None: ...

    async def upsert_pointer(
        self,
        pointer: SemanticPointer,
        *,
        dense_vector: Sequence[float],
    ) -> None: ...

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
    ) -> list[SemanticMatch]: ...

    async def delete_by_keys(self, entry_ids: Sequence[str]) -> int: ...

    async def health_check(self) -> tuple[bool, str]: ...

    async def aclose(self) -> None: ...


@dataclass
class CacheStoreBundle:
    """Coordinated cache persistence handle sharing one lifecycle."""

    store: SQLiteCacheStore
    semantic: SemanticCacheStore | None = None

    async def aclose(self) -> None:
        """Close underlying connections cleanly."""

        await self.store.aclose()
        if self.semantic is not None:
            await self.semantic.aclose()


__all__ = [
    "CacheStoreBundle",
    "SemanticCacheStore",
]
