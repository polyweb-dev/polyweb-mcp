"""Unit tests for the dedicated SQLite WAL cache store (polyweb-cache.db)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import pytest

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
    context_hash: str = "fh1",
    category: CacheVolatilityTier = CacheVolatilityTier.SEMI_STATIC,
    pinned: bool = False,
    now: datetime,
    ttl_seconds: int = 300,
    hit_count: int = 0,
    payload_size: int = 128,
    cached_limit: int = 10,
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
        context_hash=context_hash,
        cached_limit=cached_limit,
        payload_json=payload,
        payload_bytes=len(payload),
        category=category,
        pinned=pinned,
        created_at=now,
        expires_at=now + timedelta(seconds=ttl_seconds),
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

        # FTS5 BM25 lexical search finds the active entry within context_hash + scope
        matches = await store.search_bm25(
            scopes=(scope,),
            context_hash="fh1",
            query="qdrant bm25",
            now=now + timedelta(seconds=10),
        )
        assert len(matches) == 1
        assert matches[0].exact_key == "k1"
        assert matches[0].bm25_score > 0.0

        # Different context_hash isolates BM25 candidates
        other_fh = await store.search_bm25(
            scopes=(scope,),
            context_hash="fh2",
            query="qdrant bm25",
            now=now + timedelta(seconds=10),
        )
        assert other_fh == []

        # REALTIME entries are excluded from BM25 fuzzy retrieval
        await store.put_exact(
            _make_exact(
                key="k-rt",
                scope=scope,
                project_id=proj,
                account_id=acct,
                query="qdrant realtime bm25 live",
                context_hash="fh1",
                category=CacheVolatilityTier.REALTIME,
                now=now,
                ttl_seconds=120,
            )
        )
        rt_matches = await store.search_bm25(
            scopes=(scope,),
            context_hash="fh1",
            query="realtime live",
            now=now + timedelta(seconds=5),
        )
        assert rt_matches == []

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


async def test_sqlite_cache_preserves_pinned_and_hit_count_chunks_purge_and_scopes_sweep(
    tmp_path: Path,
) -> None:
    with pytest.raises(ValueError, match="filesystem path"):
        SQLiteCacheStore(Path(":memory:"))

    store = SQLiteCacheStore(tmp_path / "polyweb-cache-reg.db")
    now = datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC)
    acct, proj_a, proj_b = uuid4(), uuid4(), uuid4()
    scope_a = f"project:{acct}:{proj_a}"
    scope_b = f"project:{acct}:{proj_b}"
    try:
        # 1) Refresh via put_exact preserves pinned=True, hit_count, and superset cached_limit
        await store.put_exact(
            _make_exact(
                key="pin-keep",
                scope=scope_a,
                project_id=proj_a,
                account_id=acct,
                query="pinned query",
                pinned=True,
                hit_count=5,
                cached_limit=10,
                now=now,
                ttl_seconds=600,
            )
        )
        await store.put_exact(
            _make_exact(
                key="pin-keep",
                scope=scope_a,
                project_id=proj_a,
                account_id=acct,
                query="pinned query",
                pinned=False,
                hit_count=0,
                cached_limit=3,
                now=now + timedelta(seconds=30),
                ttl_seconds=600,
            )
        )
        refreshed = await store.get_exact_by_key(
            cache_key="pin-keep", now=now + timedelta(seconds=35)
        )
        assert refreshed is not None
        assert refreshed.pinned is True
        assert refreshed.hit_count == 5
        assert refreshed.cached_limit == 10

        # 2) url_prefix escapes LIKE wildcards (% and _)
        for key, url in (
            ("d-pct", "https://example.com/100%/guide"),
            ("d-other", "https://example.com/100abc/guide"),
        ):
            await store.put_document(
                DocumentCacheEntry(
                    cache_key=key,
                    scope=scope_a,
                    project_id=proj_a,
                    account_id=acct,
                    provider="exa",
                    canonical_url=url,
                    extraction_profile_hash="ep",
                    payload_json='{"ok":true}',
                    payload_bytes=11,
                    created_at=now,
                    expires_at=now + timedelta(seconds=600),
                    last_accessed_at=now,
                )
            )
        purged_docs, _ = await store.purge_documents(
            project_id=proj_a, url_prefix="https://example.com/100%"
        )
        assert purged_docs == 1
        assert (
            await store.get_document(
                scopes=(scope_a,), cache_key_by_scope={scope_a: "d-other"}, now=now
            )
            is not None
        )

        # 3) Project-scoped sweep only evicts & counts proj_a, never proj_b
        await store.put_exact(
            _make_exact(
                key="proj-b-entry",
                scope=scope_b,
                project_id=proj_b,
                account_id=acct,
                query="project b private query",
                now=now - timedelta(seconds=500),
                ttl_seconds=60,  # expired, owned by proj_b
            )
        )
        await store.put_exact(
            _make_exact(
                key="proj-b-live",
                scope=scope_b,
                project_id=proj_b,
                account_id=acct,
                query="project b live query",
                now=now,
                ttl_seconds=600,
            )
        )
        # Old cache_events (>30d) for proj_a get pruned on sweep, proj_b kept untouched
        await store.record_event(
            CacheEventRecord(
                project_id=proj_a,
                account_id=acct,
                operation="search",
                provider="exa",
                tier=CacheHitTier.MISS,
                hit=False,
                lookup_ms=1.0,
                observed_at=now - timedelta(days=45),
            )
        )
        sweep_a, _ = await store.sweep(
            now=now,
            max_cache_bytes=10_000_000,
            max_entries=100,
            project_id=proj_a,
            account_id=acct,
        )
        assert sweep_a.expired_removed == 0
        assert sweep_a.remaining_entries == 2  # pin-keep + d-other only (not proj_b)
        assert await store.get_exact_by_key(cache_key="proj-b-live", now=now) is not None

        # 4) purge_exact chunks >1,000 keys cleanly (no too-many-SQL-variables error)
        for i in range(1100):
            await store.put_exact(
                _make_exact(
                    key=f"bulk-{i}",
                    scope=scope_b,
                    project_id=proj_b,
                    account_id=acct,
                    query=f"bulk query {i}",
                    now=now,
                    ttl_seconds=600,
                )
            )
        purged_cnt, _freed, purged_keys = await store.purge_exact(
            project_id=proj_b, include_pinned=True
        )
        assert purged_cnt >= 1100
        assert len(purged_keys) == purged_cnt

        # 5) put_exact smaller-limit write preserves existing unexpired larger-limit payload AND
        #    metadata (created_at/expires_at/provider/category); replace=True replaces both while
        #    preserving pinned & hit_count.
        base_entry = _make_exact(
            key="limit-guard-key",
            scope=scope_a,
            project_id=proj_a,
            account_id=acct,
            query="limit guard query",
            now=now,
            ttl_seconds=600,
        ).model_copy(
            update={
                "cached_limit": 10,
                "payload_json": '{"results": 10}',
                "provider": "tavily",
                "category": CacheVolatilityTier.EVERGREEN,
                "pinned": True,
                "hit_count": 7,
            }
        )
        await store.put_exact(base_entry)
        smaller_later = base_entry.model_copy(
            update={
                "cached_limit": 5,
                "payload_json": '{"results": 5}',
                "provider": "brave",
                "category": CacheVolatilityTier.DYNAMIC,
                "created_at": now + timedelta(seconds=120),
                "expires_at": now + timedelta(seconds=1200),
                "pinned": False,
                "hit_count": 0,
            }
        )
        await store.put_exact(smaller_later, replace=False)
        kept = await store.get_exact_by_key(
            cache_key="limit-guard-key", now=now + timedelta(seconds=120)
        )
        assert kept is not None
        assert kept.cached_limit == 10
        assert kept.payload_json == '{"results": 10}'
        assert kept.created_at == now
        assert kept.expires_at == now + timedelta(seconds=600)
        assert kept.provider == "tavily"
        assert kept.category is CacheVolatilityTier.EVERGREEN
        assert kept.pinned is True
        assert kept.hit_count == 7

        await store.put_exact(smaller_later, replace=True)
        replaced = await store.get_exact_by_key(
            cache_key="limit-guard-key", now=now + timedelta(seconds=120)
        )
        assert replaced is not None
        assert replaced.cached_limit == 5
        assert replaced.payload_json == '{"results": 5}'
        assert replaced.created_at == now + timedelta(seconds=120)
        assert replaced.expires_at == now + timedelta(seconds=1200)
        assert replaced.provider == "brave"
        assert replaced.category is CacheVolatilityTier.DYNAMIC
        assert replaced.pinned is True
        assert replaced.hit_count == 7
    finally:
        await store.aclose()
