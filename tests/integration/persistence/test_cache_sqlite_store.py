"""Real-SQLite integration tests for the sibling WAL cache store (L1, FTS5, L3, factory)."""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import MagicMock
from uuid import UUID, uuid4

import pytest

from polyweb.models.cache import (
    CacheVolatilityTier,
    DocumentCacheEntry,
    ExactCacheEntry,
)
from polyweb.persistence.cache import (
    CACHE_SCHEMA_VERSION,
    ExactDocumentCacheStore,
    ExactPutResult,
    SemanticCacheStore,
    SQLiteCacheStore,
    ensure_cache_database,
    open_sqlite_cache_store,
)
from polyweb.persistence.cache.sqlite_store import compress_payload, decompress_payload

BASE_NOW = datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC)


def _exact(
    *,
    key: str,
    scope: str,
    project_id: UUID,
    account_id: UUID,
    query: str = "sqlite wal caching",
    context_hash: str = "ctx-1",
    cached_limit: int = 10,
    payload: str | None = None,
    category: CacheVolatilityTier = CacheVolatilityTier.SEMI_STATIC,
    sub_category: str | None = None,
    pinned: bool = False,
    entry_version: int = 1,
    created_at: datetime = BASE_NOW,
    ttl_seconds: int = 300,
    last_accessed_at: datetime | None = None,
    hit_count: int = 0,
    cost: Decimal = Decimal("0.005"),
) -> ExactCacheEntry:
    body = payload if payload is not None else f'{{"query":"{query}"}}'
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
        payload_json=body,
        payload_bytes=len(body.encode("utf-8")),
        category=category,
        sub_category=sub_category,
        pinned=pinned,
        entry_version=entry_version,
        created_at=created_at,
        expires_at=created_at + timedelta(seconds=ttl_seconds),
        last_accessed_at=last_accessed_at or created_at,
        hit_count=hit_count,
        estimated_unit_cost_usd=cost,
    )


def _doc(
    *,
    key: str,
    scope: str,
    project_id: UUID,
    account_id: UUID,
    url: str = "https://example.com/guide",
    payload: str = '{"ok":true}',
    etag: str | None = '"v1"',
    max_chars: int | None = 4000,
    pinned: bool = False,
    created_at: datetime = BASE_NOW,
    ttl_seconds: int = 3600,
) -> DocumentCacheEntry:
    return DocumentCacheEntry(
        cache_key=key,
        scope=scope,
        project_id=project_id,
        account_id=account_id,
        provider="exa",
        canonical_url=url,
        extraction_profile_hash="ep-1",
        max_chars=max_chars,
        payload_json=payload,
        payload_bytes=len(payload.encode("utf-8")),
        etag=etag,
        category=CacheVolatilityTier.SEMI_STATIC,
        pinned=pinned,
        created_at=created_at,
        expires_at=created_at + timedelta(seconds=ttl_seconds),
        last_accessed_at=created_at,
        estimated_unit_cost_usd=Decimal("0.002"),
    )


def _insert_vector(
    db_path: Path,
    *,
    entry_id: str,
    exact_key: str,
    scope: str,
    entry_version: int = 1,
    category: str = "semi_static",
    expires_at: int = int((BASE_NOW + timedelta(seconds=300)).timestamp()),
) -> None:
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO semantic_vectors ("
            "entry_id, exact_key, scope, context_hash, embedding_fingerprint, "
            "normalized_query, raw_query, category, pinned, entry_version, "
            "created_at, expires_at, dimensions, vector_f32"
            ") VALUES (?, ?, ?, 'ctx-1', 'fp-1', 'q', 'q', ?, 0, ?, ?, ?, 2, X'0000803F00000000')",
            (
                entry_id,
                exact_key,
                scope,
                category,
                entry_version,
                int(BASE_NOW.timestamp()),
                expires_at,
            ),
        )
        conn.commit()


def test_exact_put_result_invariants_compression_and_public_exports() -> None:
    ok_written = ExactPutResult(written=True, entry_version=1)
    ok_skipped = ExactPutResult(written=False)
    assert ok_written == ExactPutResult(written=True, entry_version=1)
    assert ok_skipped == ExactPutResult(written=False, entry_version=None)

    with pytest.raises(TypeError, match="written must be a bool"):
        ExactPutResult(written=1, entry_version=1)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="entry_version=None"):
        ExactPutResult(written=False, entry_version=1)
    for bad_ver in (None, 0, -2, True, "1"):
        with pytest.raises(ValueError, match="entry_version >= 1"):
            ExactPutResult(written=True, entry_version=bad_ver)  # type: ignore[arg-type]

    sample = '{"text":"café 🚀 ' + ("polyweb " * 40) + '"}'
    blob = compress_payload(sample)
    assert blob.startswith(b"PWZ1")
    assert len(blob) < len(sample.encode("utf-8"))
    assert decompress_payload(blob) == sample
    assert decompress_payload(b'{"legacy":true}') == '{"legacy":true}'

    assert CACHE_SCHEMA_VERSION == 1
    assert callable(ensure_cache_database)
    assert SemanticCacheStore is not None


async def test_exact_round_trip_scope_precedence_expiry_and_hit_counters(tmp_path: Path) -> None:
    store = SQLiteCacheStore(tmp_path / "cache.db")
    assert isinstance(store, ExactDocumentCacheStore)
    acct, proj = uuid4(), uuid4()
    proj_scope, acct_scope = f"project:{acct}:{proj}", f"account:{acct}"
    try:
        r_proj = await store.put_exact(
            _exact(
                key="k-proj",
                scope=proj_scope,
                project_id=proj,
                account_id=acct,
                payload='{"tier":"project"}',
                ttl_seconds=120,
            )
        )
        r_acct = await store.put_exact(
            _exact(
                key="k-acct",
                scope=acct_scope,
                project_id=proj,
                account_id=acct,
                payload='{"tier":"account"}',
                ttl_seconds=600,
            )
        )
        assert r_proj == ExactPutResult(written=True, entry_version=1)
        assert r_acct == ExactPutResult(written=True, entry_version=1)

        # PROJECT shadows ACCOUNT; hit_count and last_accessed_at bump atomically on hit only.
        t1 = BASE_NOW + timedelta(seconds=30)
        got1 = await store.get_exact(
            scopes=(proj_scope, acct_scope, proj_scope),
            cache_key_by_scope={proj_scope: "k-proj", acct_scope: "k-acct"},
            now=t1,
        )
        assert got1 is not None
        assert got1.cache_key == "k-proj"
        assert got1.payload_json == '{"tier":"project"}'
        assert got1.entry_version == 1
        assert got1.hit_count == 1
        assert got1.last_accessed_at == t1

        # Account entry was never bumped; record_hit=False leaves counters unchanged.
        acct_peek = await store.get_exact(
            scopes=(acct_scope,),
            cache_key_by_scope={acct_scope: "k-acct"},
            now=t1,
            record_hit=False,
        )
        assert acct_peek is not None
        assert acct_peek.hit_count == 0
        assert acct_peek.last_accessed_at == BASE_NOW

        # Earlier clock reading never moves last_accessed_at backwards (monotonic MAX).
        earlier = BASE_NOW + timedelta(seconds=10)
        got2 = await store.get_exact(
            scopes=(proj_scope,),
            cache_key_by_scope={proj_scope: "k-proj"},
            now=earlier,
        )
        assert got2 is not None
        assert got2.hit_count == 2
        assert got2.last_accessed_at == t1

        # Exact expiry boundary: expires_at - 1s hits; expires_at misses (falls through to account).
        almost_exp = BASE_NOW + timedelta(seconds=119)
        assert (await store.get_exact_by_key(cache_key="k-proj", now=almost_exp)) is not None
        at_exp = (BASE_NOW + timedelta(seconds=120)).astimezone(timezone(timedelta(hours=2)))
        assert await store.get_exact_by_key(cache_key="k-proj", now=at_exp) is None
        fallback = await store.get_exact(
            scopes=(proj_scope, acct_scope),
            cache_key_by_scope={proj_scope: "k-proj", acct_scope: "k-acct"},
            now=at_exp,
        )
        assert fallback is not None
        assert fallback.cache_key == "k-acct"
        assert fallback.hit_count == 1

        # Expired project entry was NOT hit-bumped during fallthrough, and include_expired reads it.
        expired_proj = await store.get_exact(
            scopes=(proj_scope,),
            cache_key_by_scope={proj_scope: "k-proj"},
            now=at_exp,
            include_expired=True,
            record_hit=False,
        )
        assert expired_proj is not None
        assert expired_proj.hit_count == 2
        assert (
            await store.get_exact_by_key(cache_key="k-proj", now=at_exp, include_expired=True)
        ) is not None

        # SQL-level scope isolation: wrong scope for existing key returns None.
        assert (
            await store.get_exact(
                scopes=(acct_scope,),
                cache_key_by_scope={acct_scope: "k-proj"},
                now=t1,
            )
            is None
        )
        assert await store.get_exact(scopes=(), cache_key_by_scope={}, now=t1) is None

        # Naive timestamps are rejected consistently across read/write APIs.
        naive = datetime(2026, 12, 10, 12, 5, 0)
        with pytest.raises(ValueError, match="timezone-aware"):
            await store.get_exact(scopes=(), cache_key_by_scope={}, now=naive)
        with pytest.raises(ValueError, match="timezone-aware"):
            await store.get_exact_by_key(cache_key="k-proj", now=naive)
    finally:
        await store.aclose()


async def test_arch03_pinned_exact_entry_blocks_overwrite_and_zero_fts_churn(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "arch03.db"
    store = SQLiteCacheStore(db_path)
    acct, proj = uuid4(), uuid4()
    scope = f"project:{acct}:{proj}"
    try:
        initial = await store.put_exact(
            _exact(
                key="k-pin",
                scope=scope,
                project_id=proj,
                account_id=acct,
                query="pinned quantum compiler guide",
                payload='{"body":"v1-pinned"}',
                cached_limit=5,
                pinned=True,
                ttl_seconds=60,
            )
        )
        assert initial == ExactPutResult(written=True, entry_version=1)

        with sqlite3.connect(db_path) as conn:
            fts_before = conn.execute(
                "SELECT rowid, normalized_query FROM exact_search_fts WHERE cache_key = 'k-pin'"
            ).fetchall()
        assert len(fts_before) == 1

        # Pinned entry blocks normal overwrite, replace=True, larger limit, and post-expiry writes.
        for replace_flag, created in (
            (False, BASE_NOW),
            (True, BASE_NOW),
            (True, BASE_NOW + timedelta(seconds=600)),
        ):
            blocked = await store.put_exact(
                _exact(
                    key="k-pin",
                    scope=scope,
                    project_id=proj,
                    account_id=acct,
                    query="rogue overwritten tokens",
                    payload='{"body":"v2-rogue"}',
                    cached_limit=50,
                    pinned=False,
                    created_at=created,
                    ttl_seconds=900,
                ),
                replace=replace_flag,
            )
            assert blocked == ExactPutResult(written=False, entry_version=None)

        stored = await store.get_exact_by_key(
            cache_key="k-pin", now=BASE_NOW + timedelta(seconds=10)
        )
        assert stored is not None
        assert stored.pinned is True
        assert stored.entry_version == 1
        assert stored.payload_json == '{"body":"v1-pinned"}'

        # Zero FTS5 churn: exact same rowid and tokens; rogue tokens do not match.
        with sqlite3.connect(db_path) as conn:
            fts_after = conn.execute(
                "SELECT rowid, normalized_query FROM exact_search_fts WHERE cache_key = 'k-pin'"
            ).fetchall()
        assert fts_after == fts_before

        old_hits = await store.search_fts(
            scopes=(scope,),
            context_hash="ctx-1",
            query="quantum compiler",
            now=BASE_NOW + timedelta(seconds=10),
        )
        rogue_hits = await store.search_fts(
            scopes=(scope,),
            context_hash="ctx-1",
            query="rogue overwritten",
            now=BASE_NOW + timedelta(seconds=10),
        )
        assert [m.exact_key for m in old_hits] == ["k-pin"]
        assert rogue_hits == []

        # Unpinned smaller cached_limit downgrade is also skipped with zero FTS churn.
        assert await store.put_exact(
            _exact(
                key="k-lim",
                scope=scope,
                project_id=proj,
                account_id=acct,
                query="original broad query",
                cached_limit=20,
            )
        ) == ExactPutResult(written=True, entry_version=1)
        assert await store.put_exact(
            _exact(
                key="k-lim",
                scope=scope,
                project_id=proj,
                account_id=acct,
                query="narrower replacement",
                cached_limit=5,
            ),
            replace=False,
        ) == ExactPutResult(written=False, entry_version=None)
        assert await store.put_exact(
            _exact(
                key="k-lim",
                scope=scope,
                project_id=proj,
                account_id=acct,
                query="forced replacement",
                cached_limit=5,
            ),
            replace=True,
        ) == ExactPutResult(written=True, entry_version=2)
    finally:
        await store.aclose()


async def test_tla06_monotonic_entry_version_and_stale_reclassification(tmp_path: Path) -> None:
    db_path = tmp_path / "tla06.db"
    store = SQLiteCacheStore(db_path)
    acct, proj = uuid4(), uuid4()
    scope = f"project:{acct}:{proj}"
    try:
        # Even forged entry_version=99 starts at 1, and same-second writes bump 1 -> 2 -> 3.
        v1 = await store.put_exact(
            _exact(
                key="k-ver",
                scope=scope,
                project_id=proj,
                account_id=acct,
                payload='{"v":1}',
                entry_version=99,
                created_at=BASE_NOW,
            )
        )
        v2 = await store.put_exact(
            _exact(
                key="k-ver",
                scope=scope,
                project_id=proj,
                account_id=acct,
                payload='{"v":2}',
                created_at=BASE_NOW,
            )
        )
        v3 = await store.put_exact(
            _exact(
                key="k-ver",
                scope=scope,
                project_id=proj,
                account_id=acct,
                payload='{"v":3}',
                created_at=BASE_NOW,
            )
        )
        assert (v1, v2, v3) == (
            ExactPutResult(written=True, entry_version=1),
            ExactPutResult(written=True, entry_version=2),
            ExactPutResult(written=True, entry_version=3),
        )
        got = await store.get_exact(
            scopes=(scope,),
            cache_key_by_scope={scope: "k-ver"},
            now=BASE_NOW + timedelta(seconds=1),
        )
        assert got is not None
        assert got.entry_version == 3
        assert got.payload_json == '{"v":3}'

        # Seed a vector pointer at v3; stale v2 reclassify must fail and leave L1 & vector intact.
        _insert_vector(db_path, entry_id="vec-1", exact_key="k-ver", scope=scope, entry_version=3)
        new_exp = BASE_NOW + timedelta(seconds=3600)
        assert (
            await store.update_exact_classification(
                cache_key="k-ver",
                category=CacheVolatilityTier.EVERGREEN,
                sub_category="stale",
                expires_at=new_exp,
                expected_entry_version=2,
            )
            is False
        )
        assert (
            await store.update_exact_classification(
                cache_key="k-ver",
                category=CacheVolatilityTier.EVERGREEN,
                sub_category="reference_docs",
                expires_at=new_exp,
                expected_entry_version=3,
            )
            is True
        )
        updated = await store.get_exact_by_key(cache_key="k-ver", now=BASE_NOW)
        assert updated is not None
        assert updated.category is CacheVolatilityTier.EVERGREEN
        assert updated.sub_category == "reference_docs"
        assert updated.entry_version == 3
        with sqlite3.connect(db_path) as conn:
            vec_row = conn.execute(
                "SELECT category, expires_at FROM semantic_vectors WHERE entry_id = 'vec-1'"
            ).fetchone()
        assert vec_row == ("evergreen", int(new_exp.timestamp()))

        # Reclassifying to REALTIME deletes semantic vector pointer; version remains intact.
        assert (
            await store.update_exact_classification(
                cache_key="k-ver",
                category=CacheVolatilityTier.REALTIME,
                sub_category="live_price",
                expires_at=BASE_NOW + timedelta(seconds=30),
                expected_entry_version=None,
            )
            is True
        )
        with sqlite3.connect(db_path) as conn:
            assert conn.execute("SELECT COUNT(*) FROM semantic_vectors").fetchone() == (0,)

        # Pinned entry blocks reclassification completely.
        await store.put_exact(
            _exact(key="k-pin-cls", scope=scope, project_id=proj, account_id=acct, pinned=True)
        )
        assert (
            await store.update_exact_classification(
                cache_key="k-pin-cls",
                category=CacheVolatilityTier.DYNAMIC,
                sub_category="news",
                expires_at=BASE_NOW + timedelta(seconds=60),
                expected_entry_version=1,
            )
            is False
        )

        # Invalid expected_entry_version values fail fast.
        with pytest.raises(TypeError, match="integer"):
            await store.update_exact_classification(
                cache_key="k-ver",
                category=CacheVolatilityTier.DYNAMIC,
                sub_category=None,
                expires_at=new_exp,
                expected_entry_version=True,
            )
        with pytest.raises(ValueError, match=">= 1"):
            await store.update_exact_classification(
                cache_key="k-ver",
                category=CacheVolatilityTier.DYNAMIC,
                sub_category=None,
                expires_at=new_exp,
                expected_entry_version=0,
            )

        # Concurrent writes converge monotonically with strictly distinct versions.
        results = await asyncio.gather(
            *(
                store.put_exact(
                    _exact(
                        key="k-conc",
                        scope=scope,
                        project_id=proj,
                        account_id=acct,
                        payload=f'{{"i":{idx}}}',
                    )
                )
                for idx in range(12)
            )
        )
        assert all(res.written for res in results)
        assert sorted(
            res.entry_version for res in results if res.entry_version is not None
        ) == list(range(1, 13))
    finally:
        await store.aclose()


async def test_search_fts_ranking_isolation_expiry_and_adversarial_queries(tmp_path: Path) -> None:
    store = SQLiteCacheStore(tmp_path / "fts.db")
    acct, proj = uuid4(), uuid4()
    proj_scope, acct_scope, other_scope = (
        f"project:{acct}:{proj}",
        f"account:{acct}",
        "account:other",
    )
    try:
        entries = [
            _exact(
                key="k-strong",
                scope=proj_scope,
                project_id=proj,
                account_id=acct,
                query="sqlite fts5 bm25 ranking sqlite bm25",
            ),
            _exact(
                key="k-weak",
                scope=acct_scope,
                project_id=proj,
                account_id=acct,
                query="sqlite overview introduction",
            ),
            _exact(
                key="k-rt",
                scope=proj_scope,
                project_id=proj,
                account_id=acct,
                query="sqlite bm25 live breaking",
                category=CacheVolatilityTier.REALTIME,
            ),
            _exact(
                key="k-exp",
                scope=proj_scope,
                project_id=proj,
                account_id=acct,
                query="sqlite bm25 expired",
                ttl_seconds=10,
            ),
            _exact(
                key="k-other-ctx",
                scope=proj_scope,
                project_id=proj,
                account_id=acct,
                query="sqlite bm25 other context",
                context_hash="ctx-2",
            ),
            _exact(
                key="k-other-scope",
                scope=other_scope,
                project_id=proj,
                account_id=acct,
                query="sqlite bm25 other tenant",
            ),
            _exact(
                key="k-cpp",
                scope=proj_scope,
                project_id=proj,
                account_id=acct,
                query="c++ memory model café münchen",
            ),
        ]
        for entry in entries:
            await store.put_exact(entry)

        now = BASE_NOW + timedelta(seconds=30)
        ranked = await store.search_fts(
            scopes=(proj_scope, acct_scope, proj_scope),
            context_hash="ctx-1",
            query="sqlite bm25",
            now=now,
            limit=5,
        )
        assert [m.exact_key for m in ranked] == ["k-strong", "k-weak"]
        assert ranked[0].bm25_score >= ranked[1].bm25_score >= 0.0

        limited = await store.search_fts(
            scopes=(proj_scope, acct_scope),
            context_hash="ctx-1",
            query="sqlite bm25",
            now=now,
            limit=1,
        )
        assert [m.exact_key for m in limited] == ["k-strong"]

        # Single-char fallback & Unicode queries match cleanly without FTS syntax errors.
        cpp_hits = await store.search_fts(
            scopes=(proj_scope,), context_hash="ctx-1", query="C++", now=now
        )
        assert [m.exact_key for m in cpp_hits] == ["k-cpp"]
        unicode_hits = await store.search_fts(
            scopes=(proj_scope,), context_hash="ctx-1", query="café", now=now
        )
        assert [m.exact_key for m in unicode_hits] == ["k-cpp"]

        # Adversarial punctuation & FTS5 boolean operators never raise sqlite3.OperationalError.
        adversarial = (
            "C++",
            '"unbalanced',
            "foo:bar",
            "OR",
            "AND",
            "NOT",
            "NEAR",
            "*",
            "^",
            "(",
            ")",
            "NOT * NEAR ()",
            "",
            "   ",
            "*** +++ () ::",
            'a:b"c*d^e(f)g',
        )
        for bad_query in adversarial:
            matches = await store.search_fts(
                scopes=(proj_scope, acct_scope),
                context_hash="ctx-1",
                query=bad_query,
                now=now,
                limit=100,
            )
            assert isinstance(matches, list)

        assert (
            await store.search_fts(scopes=(), context_hash="ctx-1", query="sqlite", now=now) == []
        )
        with pytest.raises(TypeError, match="integer"):
            await store.search_fts(
                scopes=(proj_scope,), context_hash="ctx-1", query="sqlite", now=now, limit=True
            )
        with pytest.raises(ValueError, match=">= 1"):
            await store.search_fts(
                scopes=(proj_scope,), context_hash="ctx-1", query="sqlite", now=now, limit=0
            )
    finally:
        await store.aclose()


async def test_document_cache_round_trip_pin_protection_precedence_and_delete(
    tmp_path: Path,
) -> None:
    store = SQLiteCacheStore(tmp_path / "docs.db")
    acct, proj = uuid4(), uuid4()
    proj_scope, acct_scope = f"project:{acct}:{proj}", f"account:{acct}"
    try:
        assert (
            await store.put_document(
                _doc(
                    key="d-acct",
                    scope=acct_scope,
                    project_id=proj,
                    account_id=acct,
                    payload='{"src":"acct"}',
                    ttl_seconds=600,
                )
            )
            is True
        )
        assert (
            await store.put_document(
                _doc(
                    key="d-proj",
                    scope=proj_scope,
                    project_id=proj,
                    account_id=acct,
                    payload='{"src":"proj-v1"}',
                    ttl_seconds=120,
                )
            )
            is True
        )
        # Unpinned update succeeds and can promote entry to pinned.
        assert (
            await store.put_document(
                _doc(
                    key="d-proj",
                    scope=proj_scope,
                    project_id=proj,
                    account_id=acct,
                    payload='{"src":"proj-pinned"}',
                    etag='"pinned"',
                    pinned=True,
                    ttl_seconds=120,
                )
            )
            is True
        )
        # Pinned document blocks subsequent overwrite and returns False.
        assert (
            await store.put_document(
                _doc(
                    key="d-proj",
                    scope=proj_scope,
                    project_id=proj,
                    account_id=acct,
                    payload='{"src":"rogue"}',
                    etag='"rogue"',
                    pinned=False,
                    ttl_seconds=900,
                )
            )
            is False
        )

        t1 = BASE_NOW + timedelta(seconds=20)
        got = await store.get_document(
            scopes=(proj_scope, acct_scope),
            cache_key_by_scope={proj_scope: "d-proj", acct_scope: "d-acct"},
            now=t1,
        )
        assert got is not None
        assert got.payload_json == '{"src":"proj-pinned"}'
        assert got.etag == '"pinned"'
        assert got.pinned is True
        assert got.hit_count == 1
        assert got.last_accessed_at == t1

        # Expiry skips project doc and falls back to account doc.
        t_exp = BASE_NOW + timedelta(seconds=120)
        fallback = await store.get_document(
            scopes=(proj_scope, acct_scope),
            cache_key_by_scope={proj_scope: "d-proj", acct_scope: "d-acct"},
            now=t_exp,
            record_hit=False,
        )
        assert fallback is not None
        assert fallback.cache_key == "d-acct"
        assert fallback.hit_count == 0

        # Delete respects include_pinned flag.
        assert await store.delete_document_by_key("d-proj", include_pinned=False) is False
        assert await store.delete_document_by_key("d-proj", include_pinned=True) is True
        assert await store.delete_document_by_key("d-proj") is False
    finally:
        await store.aclose()


async def test_atomic_delete_exact_and_invalidate_scope_including_large_chunk(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "delete.db"
    store = SQLiteCacheStore(db_path)
    acct, proj = uuid4(), uuid4()
    proj_scope, acct_scope = f"project:{acct}:{proj}", f"account:{acct}"
    try:
        await store.put_exact(
            _exact(key="k1", scope=proj_scope, project_id=proj, account_id=acct, query="alpha beta")
        )
        await store.put_exact(
            _exact(key="k1", scope=proj_scope, project_id=proj, account_id=acct, query="alpha v2")
        )
        _insert_vector(db_path, entry_id="v1", exact_key="k1", scope=proj_scope, entry_version=2)

        # Stale version delete returns False and leaves L1, FTS5, and vector untouched.
        assert await store.delete_exact_by_key("k1", expected_entry_version=1) is False
        assert await store.get_exact_by_key(cache_key="k1", now=BASE_NOW) is not None
        assert await store.delete_exact_by_key("k1", expected_entry_version=2) is True
        with sqlite3.connect(db_path) as conn:
            assert conn.execute("SELECT COUNT(*) FROM exact_search_cache").fetchone() == (0,)
            assert conn.execute("SELECT COUNT(*) FROM exact_search_fts").fetchone() == (0,)
            assert conn.execute("SELECT COUNT(*) FROM semantic_vectors").fetchone() == (0,)

        # Scope invalidation honors include_pinned and isolates other scopes.
        await store.put_exact(
            _exact(key="k-pin", scope=proj_scope, project_id=proj, account_id=acct, pinned=True)
        )
        await store.put_exact(
            _exact(key="k-acct", scope=acct_scope, project_id=proj, account_id=acct)
        )
        await store.put_document(
            _doc(key="d-unpin", scope=proj_scope, project_id=proj, account_id=acct)
        )
        await store.put_document(
            _doc(key="d-pin", scope=proj_scope, project_id=proj, account_id=acct, pinned=True)
        )
        await store.put_document(
            _doc(key="d-acct", scope=acct_scope, project_id=proj, account_id=acct)
        )

        # Seed 505 unpinned exact rows in proj_scope to exercise >500-item sidecar chunking.
        for idx in range(505):
            await store.put_exact(
                _exact(
                    key=f"bulk-{idx}",
                    scope=proj_scope,
                    project_id=proj,
                    account_id=acct,
                    query=f"bulk item {idx}",
                )
            )
        _insert_vector(db_path, entry_id="v-bulk", exact_key="bulk-504", scope=proj_scope)

        exact_del, doc_del, deleted_keys = await store.invalidate_scope(
            scope=proj_scope, include_pinned=False
        )
        assert exact_del == 505
        assert doc_del == 1
        assert len(deleted_keys) == 505
        assert await store.get_exact_by_key(cache_key="k-pin", now=BASE_NOW) is not None
        assert await store.get_exact_by_key(cache_key="k-acct", now=BASE_NOW) is not None
        assert await store.delete_exact_by_key("k-pin", include_pinned=False) is False

        # include_pinned=True removes remaining pinned project entries while keeping account intact.
        pin_exact, pin_doc, pin_keys = await store.invalidate_scope(
            scope=proj_scope, include_pinned=True
        )
        assert (pin_exact, pin_doc, pin_keys) == (1, 1, ["k-pin"])
        with sqlite3.connect(db_path) as conn:
            assert conn.execute("SELECT cache_key FROM exact_search_fts").fetchall() == [
                ("k-acct",)
            ]
            assert conn.execute("SELECT COUNT(*) FROM semantic_vectors").fetchone() == (0,)
    finally:
        await store.aclose()


async def test_corrupt_category_decimal_and_uncompressed_blob_fallback(tmp_path: Path) -> None:
    db_path = tmp_path / "fallback.db"
    store = SQLiteCacheStore(db_path)
    acct, proj = uuid4(), uuid4()
    scope = f"project:{acct}:{proj}"
    now_epoch = int(BASE_NOW.timestamp())
    try:
        with sqlite3.connect(db_path) as conn:
            conn.executemany(
                "INSERT INTO exact_search_cache ("
                "cache_key, scope, project_id, account_id, operation, provider, "
                "normalized_query, raw_query, context_hash, cached_limit, "
                "payload_blob, payload_bytes, category, pinned, entry_version, "
                "created_at, expires_at, last_accessed_at, hit_count, estimated_unit_cost_usd"
                ") VALUES (?, ?, ?, ?, 'search', 'exa', 'q', 'q', 'ctx', 5, "
                "?, 12, ?, 0, 1, ?, ?, ?, 0, ?)",
                [
                    (
                        "k-bad-dec",
                        scope,
                        str(proj),
                        str(acct),
                        b'{"raw":true}',
                        "unknown",
                        now_epoch,
                        now_epoch + 60,
                        now_epoch,
                        "not-a-num",
                    ),
                    (
                        "k-neg-dec",
                        scope,
                        str(proj),
                        str(acct),
                        b'{"raw":true}',
                        "",
                        now_epoch,
                        now_epoch + 60,
                        now_epoch,
                        "-5",
                    ),
                    (
                        "k-empty-dec",
                        scope,
                        str(proj),
                        str(acct),
                        b'{"raw":true}',
                        "evergreen",
                        now_epoch,
                        now_epoch + 60,
                        now_epoch,
                        "",
                    ),
                ],
            )
            conn.commit()

        bad = await store.get_exact_by_key(cache_key="k-bad-dec", now=BASE_NOW)
        neg = await store.get_exact_by_key(cache_key="k-neg-dec", now=BASE_NOW)
        empty = await store.get_exact_by_key(cache_key="k-empty-dec", now=BASE_NOW)
        assert bad is not None and bad.payload_json == '{"raw":true}'
        assert bad.category is CacheVolatilityTier.SEMI_STATIC
        assert bad.estimated_unit_cost_usd == Decimal("0")
        assert neg is not None and neg.estimated_unit_cost_usd == Decimal("0")
        assert empty is not None and empty.category is CacheVolatilityTier.EVERGREEN
        assert empty.estimated_unit_cost_usd == Decimal("0")
    finally:
        await store.aclose()


async def test_factory_rb_bug_1_memory_mock_safety_and_lifecycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    monkeypatch.delenv("POLYWEB_CACHE_DB", raising=False)

    for unsafe in (
        ":memory:",
        Path(":memory:"),
        "file::memory:?cache=shared",
        MagicMock(),
        MagicMock(spec=Path),
        "   ",
    ):
        assert open_sqlite_cache_store(unsafe) is None
    assert open_sqlite_cache_store(tmp_path / "app.db", explicit_cache_database=":memory:") is None
    assert list(cwd.iterdir()) == []

    # Valid primary DB path resolves sibling <stem>-cache.db in WAL mode.
    primary_db = tmp_path / "app.db"
    store = open_sqlite_cache_store(primary_db)
    assert store is not None
    try:
        assert store.database_path == tmp_path / "app-cache.db"
        assert store.database_path.is_file()
        assert store.executor.database_path == store.database_path
        with sqlite3.connect(store.database_path) as conn:
            assert str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower() == "wal"
    finally:
        await store.aclose()
        await store.aclose()  # idempotent

    # Operations after aclose raise cleanly.
    with pytest.raises(RuntimeError, match="closed"):
        await store.get_exact_by_key(cache_key="k1", now=BASE_NOW)

    # Explicit override ignores sibling derivation.
    custom = tmp_path / "custom" / "override.db"
    explicit_store = open_sqlite_cache_store(primary_db, explicit_cache_database=custom)
    assert explicit_store is not None
    try:
        assert explicit_store.database_path == custom
        assert custom.is_file()
    finally:
        await explicit_store.aclose()

    # Directory path fails cleanly in ensure_cache_database before creating any executor.
    bad_dir = tmp_path / "dir-target"
    bad_dir.mkdir()
    with pytest.raises(ValueError, match="directory"):
        open_sqlite_cache_store(explicit_cache_database=bad_dir)
