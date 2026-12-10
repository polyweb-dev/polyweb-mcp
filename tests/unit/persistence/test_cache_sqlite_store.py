"""Unit tests for the dedicated SQLite WAL cache store (polyweb-cache.db)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

from polyweb.models.cache import (
    CacheBackendKind,
    CacheEventRecord,
    CacheHitTier,
    CacheRetrievalMode,
    CacheVolatilityTier,
    DocumentCacheEntry,
    ExactCacheEntry,
)
from polyweb.persistence.cache.sqlite_store import SQLiteCacheStore


def _make_exact(
    *,
    key: str,
    scope: str,
    project_id,
    account_id,
    query: str,
    filter_hash: str = "fh1",
    category: CacheVolatilityTier = CacheVolatilityTier.SEMI_STATIC,
    pinned: bool = False,
    now: datetime,
    ttl_seconds: int = 300,
    hit_count: int = 0,
    payload_size: int = 128,
) -> ExactCacheEntry:
    payload = '{"query":"' + query + '","pad":"' + ("x" * payload_size) + '"}'
    return ExactCacheEntry(
        cache_key=key,
        scope=scope,
        project_id=project_id,
        account_id=account_id,
        operation="search",
        provider="exa",
        normalized_query=query.lower(),
        raw_query=query,
        filter_hash=filter_hash,
        shape_hash="sh1",
        routing_hash="rh1",
        cached_limit=10,
        payload_json=payload,
        payload_bytes=len(payload),
        category=category,
        pinned=pinned,
        created_at=now,
        expires_at=now + timedelta(seconds=ttl_seconds),
        stale_at=now + timedelta(seconds=ttl_seconds // 2),
        last_accessed_at=now,
        hit_count=hit_count,
        estimated_unit_cost_usd=Decimal("0.005"),
    )


async def test_sqlite_cache_exact_document_bm25_and_expiry(tmp_path: Path) -> None:
    store = SQLiteCacheStore(tmp_path / "polyweb-cache.db")
    now = datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC)
    acct, proj = uuid4(), uuid4()
    scope = f"project:{acct}:{proj}"
    try:
        e1 = _make_exact(
            key="k1",
            scope=scope,
            project_id=proj,
            account_id=acct,
            query="qdrant hybrid search bm25",
            now=now,
            ttl_seconds=300,
        )
        await store.put_exact(e1)

        got = await store.get_exact(
            scopes=(scope,), cache_key_by_scope={scope: "k1"}, now=now + timedelta(seconds=10)
        )
        assert got is not None
        assert got.raw_query == "qdrant hybrid search bm25"

        # Expired entry is invisible at read time
        expired = await store.get_exact(
            scopes=(scope,), cache_key_by_scope={scope: "k1"}, now=now + timedelta(seconds=301)
        )
        assert expired is None

        # FTS5 BM25 lexical search finds the active entry within filter_hash + scope
        matches = await store.search_bm25(
            scopes=(scope,),
            filter_hash="fh1",
            query="qdrant bm25",
            now=now + timedelta(seconds=10),
        )
        assert len(matches) == 1
        assert matches[0].exact_key == "k1"
        assert matches[0].bm25_score > 0.0

        # Different filter_hash isolates BM25 candidates
        other_fh = await store.search_bm25(
            scopes=(scope,), filter_hash="fh2", query="qdrant bm25", now=now + timedelta(seconds=10)
        )
        assert other_fh == []

        # L3 Document put/get
        doc = DocumentCacheEntry(
            cache_key="d1",
            scope=scope,
            project_id=proj,
            account_id=acct,
            provider="exa",
            canonical_url="https://example.com/guide",
            extraction_profile_hash="ep1",
            max_chars=None,
            payload_json='{"ok":true}',
            payload_bytes=11,
            etag='"etag-1"',
            created_at=now,
            expires_at=now + timedelta(seconds=3600),
            last_accessed_at=now,
            estimated_unit_cost_usd=Decimal("0.002"),
        )
        await store.put_document(doc)
        got_doc = await store.get_document(
            scopes=(scope,), cache_key_by_scope={scope: "d1"}, now=now + timedelta(seconds=5)
        )
        assert got_doc is not None
        assert got_doc.etag == '"etag-1"'
    finally:
        await store.aclose()


async def test_sqlite_cache_categorical_purge_pinning_eviction_and_metrics(tmp_path: Path) -> None:
    store = SQLiteCacheStore(tmp_path / "polyweb-cache.db")
    now = datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC)
    acct, proj = uuid4(), uuid4()
    scope = f"project:{acct}:{proj}"
    try:
        # Insert evergreen pinned, evergreen head (5 hits), dynamic unpinned, and expired entry
        await store.put_exact(
            _make_exact(
                key="pinned-evergreen",
                scope=scope,
                project_id=proj,
                account_id=acct,
                query="rfc 9110 http caching",
                category=CacheVolatilityTier.EVERGREEN,
                pinned=True,
                now=now,
                ttl_seconds=3600,
                hit_count=2,
            )
        )
        await store.put_exact(
            _make_exact(
                key="head-query",
                scope=scope,
                project_id=proj,
                account_id=acct,
                query="fastapi lifespan docs",
                category=CacheVolatilityTier.SEMI_STATIC,
                now=now,
                ttl_seconds=3600,
                hit_count=8,
            )
        )
        await store.put_exact(
            _make_exact(
                key="tail-dynamic",
                scope=scope,
                project_id=proj,
                account_id=acct,
                query="release notes 2026",
                category=CacheVolatilityTier.DYNAMIC,
                now=now - timedelta(seconds=60),
                ttl_seconds=3600,
                hit_count=0,
            )
        )
        await store.put_exact(
            _make_exact(
                key="expired-entry",
                scope=scope,
                project_id=proj,
                account_id=acct,
                query="old weather",
                category=CacheVolatilityTier.REALTIME,
                now=now - timedelta(seconds=500),
                ttl_seconds=60,
            )
        )

        # Value-aware sweep removes expired + evicts 0-hit tail first, preserving pinned & head
        res, removed_keys = await store.sweep(
            now=now, max_cache_bytes=10_000_000, max_entries=2, batch_size=50
        )
        assert res.expired_removed == 1
        assert res.evicted_removed == 1
        assert "expired-entry" in removed_keys
        assert "tail-dynamic" in removed_keys
        assert await store.get_exact_by_key(cache_key="pinned-evergreen", now=now) is not None
        assert await store.get_exact_by_key(cache_key="head-query", now=now) is not None

        # Purge without include_pinned leaves pinned entry intact
        purged_cnt, _bytes, _keys = await store.purge_exact(project_id=proj, include_pinned=False)
        assert purged_cnt == 1
        assert await store.get_exact_by_key(cache_key="pinned-evergreen", now=now) is not None

        # Pin/unpin, entry listing filters, and single-entry delete
        assert (
            await store.set_entry_pinned(
                entry_id="pinned-evergreen", project_id=proj, account_id=acct, pinned=False
            )
            is True
        )
        assert (
            await store.set_entry_pinned(
                entry_id="pinned-evergreen", project_id=proj, account_id=acct, pinned=True
            )
            is True
        )
        all_entries = await store.list_entries(
            project_id=proj,
            account_id=acct,
            category=CacheVolatilityTier.EVERGREEN,
            kind=None,
            pinned_only=True,
            limit=10,
            now=now,
        )
        assert len(all_entries) == 1
        assert all_entries[0].entry_id == "pinned-evergreen"
        assert (
            await store.list_entries(
                project_id=proj,
                account_id=acct,
                category=None,
                kind="unknown",
                pinned_only=False,
                limit=10,
                now=now,
            )
            == []
        )
        assert (
            await store.delete_entry(entry_id="missing-key", project_id=proj, account_id=acct)
            is False
        )

        # Record events and read metrics snapshot
        await store.record_event(
            CacheEventRecord(
                project_id=proj,
                account_id=acct,
                operation="search",
                provider="exa",
                tier=CacheHitTier.EXACT,
                hit=True,
                category=CacheVolatilityTier.EVERGREEN,
                lookup_ms=1.2,
                estimated_savings_usd=Decimal("0.005"),
                observed_at=now,
            )
        )
        await store.record_event(
            CacheEventRecord(
                project_id=proj,
                account_id=acct,
                operation="search",
                provider="exa",
                tier=CacheHitTier.MISS,
                hit=False,
                category=CacheVolatilityTier.EVERGREEN,
                lookup_ms=0.8,
                upstream_ms=420.0,
                observed_at=now,
            )
        )
        metrics = await store.get_metrics(
            project_id=proj,
            account_id=acct,
            window_hours=24,
            max_cache_bytes=10_000_000,
            max_entries=1000,
            active_backend=CacheBackendKind.SQLITE,
            active_retrieval_mode=CacheRetrievalMode.EXACT_ONLY,
            embedding_fingerprint=None,
            now=now,
        )
        assert metrics.total_hits == 1
        assert metrics.total_misses == 1
        assert metrics.hit_rate == 0.5
        assert metrics.estimated_savings_usd == Decimal("0.005")
        assert metrics.speedup_factor is not None and metrics.speedup_factor > 100.0
    finally:
        await store.aclose()
