"""Pluggable storage Protocol seams for Polyweb's tiered cache.

Services depend exclusively on these protocols so deployments can swap
embedded SQLite, Qdrant, Valkey, Postgres + pgvector, Milvus, or S3-backed
stores without changing domain or orchestration code.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol, runtime_checkable
from uuid import UUID

from polyweb.models.cache import (
    CacheBackendKind,
    CacheCleanupResult,
    CacheEntrySummary,
    CacheEventRecord,
    CacheMetricsSnapshot,
    CacheRetrievalMode,
    CacheVolatilityTier,
    DocumentCacheEntry,
    ExactCacheEntry,
    SemanticMatch,
    SemanticPointer,
    SparseMatch,
)


@runtime_checkable
class ExactCacheStore(Protocol):
    """L1 exact search response store."""

    async def get_exact(
        self,
        *,
        scopes: Sequence[str],
        cache_key_by_scope: dict[str, str],
        now: datetime,
    ) -> ExactCacheEntry | None: ...

    async def get_exact_by_key(
        self,
        *,
        cache_key: str,
        now: datetime,
    ) -> ExactCacheEntry | None: ...

    async def put_exact(self, entry: ExactCacheEntry) -> None: ...

    async def update_exact_classification(
        self,
        *,
        cache_key: str,
        category: CacheVolatilityTier,
        sub_category: str | None,
        expires_at: datetime,
        stale_at: datetime | None,
    ) -> bool: ...

    async def touch_exact_batch(self, touches: Sequence[tuple[str, datetime, int]]) -> None: ...

    async def purge_exact(
        self,
        *,
        project_id: UUID | None = None,
        account_id: UUID | None = None,
        category: CacheVolatilityTier | None = None,
        include_pinned: bool = False,
        expired_only: bool = False,
        now: datetime | None = None,
    ) -> tuple[int, int, list[str]]: ...


@runtime_checkable
class DocumentCacheStore(Protocol):
    """L3 canonical URL/document fetch cache store."""

    async def get_document(
        self,
        *,
        scopes: Sequence[str],
        cache_key_by_scope: dict[str, str],
        now: datetime,
    ) -> DocumentCacheEntry | None: ...

    async def put_document(self, entry: DocumentCacheEntry) -> None: ...

    async def touch_document_batch(self, touches: Sequence[tuple[str, datetime, int]]) -> None: ...

    async def purge_documents(
        self,
        *,
        project_id: UUID | None = None,
        account_id: UUID | None = None,
        category: CacheVolatilityTier | None = None,
        url_prefix: str | None = None,
        include_pinned: bool = False,
        expired_only: bool = False,
        now: datetime | None = None,
    ) -> tuple[int, int]: ...


@runtime_checkable
class SparseSearchStore(Protocol):
    """Lexical BM25 / keyword candidate retrieval store over L1 search entries."""

    async def search_bm25(
        self,
        *,
        scopes: Sequence[str],
        filter_hash: str,
        query: str,
        now: datetime,
        limit: int = 5,
    ) -> list[SparseMatch]: ...


@runtime_checkable
class SemanticCacheStore(Protocol):
    """Pluggable pointers-only L2 vector store (SQLite-vec / Qdrant / enterprise)."""

    @property
    def backend_kind(self) -> CacheBackendKind: ...

    async def ensure_ready(self, *, dimensions: int) -> None: ...

    async def upsert_pointer(
        self,
        pointer: SemanticPointer,
        *,
        dense_vector: Sequence[float],
        sparse_indices: Sequence[int] | None = None,
        sparse_values: Sequence[float] | None = None,
    ) -> None: ...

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
    ) -> list[SemanticMatch]: ...

    async def update_pointer_metadata(
        self,
        *,
        entry_id: str,
        category: CacheVolatilityTier,
        expires_at_epoch: int,
        pinned: bool | None = None,
    ) -> None: ...

    async def delete_pointers(
        self,
        *,
        entry_ids: Sequence[str] | None = None,
        scope_prefix: str | None = None,
        category: CacheVolatilityTier | None = None,
        expired_before_epoch: int | None = None,
    ) -> int: ...

    async def health_check(self) -> tuple[bool, str]: ...

    async def aclose(self) -> None: ...


@runtime_checkable
class CacheMetricsStore(Protocol):
    """Hit-rate metrics, entry browser, pinning, and bounded capacity sweeper."""

    async def record_event(self, event: CacheEventRecord) -> None: ...

    async def get_metrics(
        self,
        *,
        project_id: UUID | None,
        account_id: UUID,
        window_hours: int,
        max_cache_bytes: int,
        max_entries: int,
        active_backend: CacheBackendKind,
        active_retrieval_mode: CacheRetrievalMode,
        embedding_fingerprint: str | None,
        now: datetime,
    ) -> CacheMetricsSnapshot: ...

    async def list_entries(
        self,
        *,
        project_id: UUID | None,
        account_id: UUID,
        category: CacheVolatilityTier | None = None,
        kind: str | None = None,
        pinned_only: bool = False,
        limit: int = 50,
        now: datetime,
    ) -> list[CacheEntrySummary]: ...

    async def set_entry_pinned(
        self,
        *,
        entry_id: str,
        project_id: UUID | None,
        account_id: UUID,
        pinned: bool,
    ) -> bool: ...

    async def delete_entry(
        self,
        *,
        entry_id: str,
        project_id: UUID | None,
        account_id: UUID,
    ) -> bool: ...

    async def sweep(
        self,
        *,
        now: datetime,
        max_cache_bytes: int,
        max_entries: int,
        batch_size: int = 500,
    ) -> tuple[CacheCleanupResult, list[str]]: ...


@dataclass
class CacheStoreBundle:
    """Coordinated set of pluggable cache stores sharing one lifecycle."""

    exact: ExactCacheStore
    documents: DocumentCacheStore
    sparse: SparseSearchStore
    metrics: CacheMetricsStore
    semantic: SemanticCacheStore | None = None

    async def aclose(self) -> None:
        """Close underlying connections cleanly."""

        close_exact = getattr(self.exact, "aclose", None)
        if callable(close_exact):
            await close_exact()
        if self.semantic is not None:
            await self.semantic.aclose()


__all__ = [
    "CacheMetricsStore",
    "CacheStoreBundle",
    "DocumentCacheStore",
    "ExactCacheStore",
    "SemanticCacheStore",
    "SparseSearchStore",
]
