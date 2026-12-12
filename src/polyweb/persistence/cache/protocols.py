"""Typed persistence protocols and return contracts for Polyweb's tiered cache."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol, runtime_checkable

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
    async def put_exact(
        self, entry: cm.ExactCacheEntry, *, replace: bool = False
    ) -> ExactPutResult: ...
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
    async def put_document(self, entry: cm.DocumentCacheEntry) -> bool: ...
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
    async def delete_by_keys(self, entry_ids: Sequence[str]) -> int: ...
    async def delete_if_version(self, *, entry_id: str, expected_entry_version: int) -> bool: ...
    async def health_check(self) -> tuple[bool, str]: ...
    async def aclose(self) -> None: ...


__all__ = ["ExactDocumentCacheStore", "ExactPutResult", "SemanticCacheStore"]
