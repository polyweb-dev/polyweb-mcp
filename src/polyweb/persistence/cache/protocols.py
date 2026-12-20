"""Typed persistence protocols and return contracts for Polyweb's tiered cache."""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Literal, Protocol, runtime_checkable

from polyweb.models import cache as cm


@dataclass(frozen=True, slots=True)
class ExactPutResult:
    """Outcome of an atomic conditional L1 exact-cache upsert."""

    written: bool
    entry_version: int | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.written, bool):
            raise TypeError("written must be a bool")
        ver = self.entry_version
        if not self.written and ver is not None:
            raise ValueError("ExactPutResult(written=False) must have entry_version=None")
        if self.written and (isinstance(ver, bool) or not isinstance(ver, int) or ver < 1):
            raise ValueError("ExactPutResult(written=True) requires integer entry_version >= 1")


@runtime_checkable
class ExactDocumentCacheStore(Protocol):
    """Core contract for L1 exact search, FTS5 sparse lookup, and L3 document storage."""

    async def get_exact(
        self,
        *,
        scopes: Sequence[str],
        cache_key_by_scope: Mapping[str, str],
        now: datetime,
        include_expired: bool = False,
        record_hit: bool = True,
    ) -> cm.ExactCacheEntry | None: ...
    async def get_exact_by_key(
        self, *, cache_key: str, now: datetime, include_expired: bool = False
    ) -> cm.ExactCacheEntry | None: ...
    async def put_exact(
        self, entry: cm.ExactCacheEntry, *, replace: bool = False
    ) -> ExactPutResult: ...
    async def touch_exact_batch(self, touches: Mapping[str, tuple[int, datetime]]) -> int: ...
    async def update_exact_classification(
        self,
        *,
        cache_key: str,
        category: cm.CacheVolatilityTier,
        sub_category: str | None,
        expires_at: datetime,
        expected_entry_version: int | None = None,
    ) -> bool: ...
    async def delete_exact_by_key(
        self,
        cache_key: str,
        *,
        expected_entry_version: int | None = None,
        include_pinned: bool = True,
    ) -> bool: ...
    async def search_fts(
        self, *, scopes: Sequence[str], context_hash: str, query: str, now: datetime, limit: int = 5
    ) -> list[cm.SparseMatch]: ...
    async def get_document(
        self,
        *,
        scopes: Sequence[str],
        cache_key_by_scope: Mapping[str, str],
        now: datetime,
        record_hit: bool = True,
    ) -> cm.DocumentCacheEntry | None: ...
    async def put_document(
        self, entry: cm.DocumentCacheEntry, *, replace: bool = False
    ) -> bool: ...
    async def touch_document_batch(self, touches: Mapping[str, tuple[int, datetime]]) -> int: ...
    async def delete_document_by_key(
        self, cache_key: str, *, include_pinned: bool = True
    ) -> bool: ...
    async def invalidate_scope(
        self, *, scope: str, include_pinned: bool = False
    ) -> tuple[int, int, list[str]]: ...
    async def aclose(self) -> None: ...


@runtime_checkable
class SemanticCacheStore(Protocol):
    """Pluggable pointers-only L2 vector store with ``entry_version`` CAS support."""

    @property
    def backend_kind(self) -> cm.CacheBackendKind: ...
    async def ensure_ready(self, *, dimensions: int) -> None: ...
    async def upsert_pointer(
        self, pointer: cm.SemanticPointer, *, dense_vector: Sequence[float]
    ) -> bool: ...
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
    ) -> list[cm.SemanticMatch]: ...
    async def delete_by_keys(self, exact_keys: Sequence[str]) -> int: ...
    async def delete_if_version(self, *, entry_id: str, expected_entry_version: int) -> bool: ...
    async def health_check(self) -> tuple[bool, str]: ...
    async def aclose(self) -> None: ...


@runtime_checkable
class CacheMetricsStore(Protocol):
    """Contract for batched cache event ingestion and SQL GROUP BY metrics snapshots."""

    async def record_events_batch(self, events: Iterable[cm.CacheEventRecord]) -> int: ...
    async def get_metrics_snapshot(
        self,
        *,
        scope: str | None = None,
        window_seconds: int | None = 86_400,
        bucket_seconds: int = 3_600,
        top_queries: int = 10,
        now: datetime | None = None,
    ) -> cm.CacheMetricsSnapshot: ...


type EntryKind = Literal["exact", "document", "search", "fetch"]
type EntryFilterKind = Literal["exact", "document", "search", "fetch", "all"]


@runtime_checkable
class CacheMaintenanceStore(Protocol):
    """Contract for tenant-isolated entry inspection, pin/delete, and expiry/LRU sweeping."""

    async def list_entries(
        self,
        *,
        scope: str | None = None,
        kind: EntryFilterKind = "all",
        query_filter: str | None = None,
        pinned_only: bool = False,
        include_expired: bool = False,
        limit: int = 50,
        offset: int = 0,
        now: datetime | None = None,
    ) -> tuple[list[cm.CacheEntrySummary], int]: ...
    async def set_entry_pinned(
        self, *, scope: str | None, kind: EntryKind, cache_key: str, pinned: bool
    ) -> bool: ...
    async def delete_entry(self, *, scope: str | None, kind: EntryKind, cache_key: str) -> bool: ...
    async def cleanup_expired_and_enforce_limits(
        self,
        *,
        scope: str | None = None,
        max_entries: int | None = None,
        max_bytes: int | None = None,
        event_retention_days: int | None = 30,
        now: datetime | None = None,
    ) -> cm.CacheCleanupResult: ...
