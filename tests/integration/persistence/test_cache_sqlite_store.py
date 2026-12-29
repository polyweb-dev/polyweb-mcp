"""Real-SQLite integration tests for the sibling WAL cache store (L1, FTS5, L3, factory)."""

from __future__ import annotations

import asyncio
import inspect
import logging
import sqlite3
import zlib
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, closing
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock
from uuid import UUID, uuid4

import pytest

from polyweb.models import cache as cm
from polyweb.models import contracts as co
from polyweb.models.cache import CacheVolatilityTier, DocumentCacheEntry, ExactCacheEntry
from polyweb.persistence.cache import (
    CACHE_SCHEMA_VERSION,
    ExactDocumentCacheStore,
    ExactPutResult,
    SemanticCacheStore,
    SQLiteCacheStore,
    ensure_cache_database,
    open_sqlite_cache_store,
)
from polyweb.persistence.cache.sqlite_store import (
    MAX_DECOMPRESSED_PAYLOAD_BYTES,
    compress_payload,
    decompress_payload,
)
from polyweb.persistence.storage import SQLiteRepository, UsageBatchEntry
from polyweb.services import cache_telemetry as ct
from tests.fixtures.execution import seed_execution_project
from tests.fixtures.usage_ledger import all_usage_events

BASE_NOW = datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC)


class _ScopeFixture:
    """Bound factory closing over tenant/scope identifiers and SQLite inspection helpers."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.acct: UUID = uuid4()
        self.proj: UUID = uuid4()
        self.proj_scope = f"project:{self.acct}:{self.proj}"
        self.acct_scope = f"account:{self.acct}"

    def exact(self, key: str, **kw: Any) -> ExactCacheEntry:
        query = str(kw.pop("query", "sqlite wal caching"))
        created = kw.pop("created_at", BASE_NOW)
        ttl = int(kw.pop("ttl_seconds", 300))
        body = str(kw.pop("payload", f'{{"query":"{query}"}}'))
        return ExactCacheEntry(
            cache_key=key,
            scope=kw.pop("scope", self.proj_scope),
            project_id=self.proj,
            account_id=self.acct,
            operation="search",
            provider="exa",
            normalized_query=query.lower(),
            raw_query=query,
            context_hash=kw.pop("context_hash", "ctx-1"),
            cached_limit=kw.pop("cached_limit", 10),
            payload_json=body,
            payload_bytes=len(body.encode("utf-8")),
            created_at=created,
            expires_at=created + timedelta(seconds=ttl),
            last_accessed_at=created,
            estimated_unit_cost_usd=Decimal("0.005"),
            **kw,
        )

    def doc(self, key: str, **kw: Any) -> DocumentCacheEntry:
        created = kw.pop("created_at", BASE_NOW)
        ttl = int(kw.pop("ttl_seconds", 3600))
        body = str(kw.pop("payload", '{"ok":true}'))
        return DocumentCacheEntry(
            cache_key=key,
            scope=kw.pop("scope", self.proj_scope),
            project_id=self.proj,
            account_id=self.acct,
            provider="exa",
            canonical_url="https://example.com/guide",
            extraction_profile_hash="ep-1",
            max_chars=kw.pop("max_chars", 4000),
            payload_json=body,
            payload_bytes=len(body.encode("utf-8")),
            etag=kw.pop("etag", '"v1"'),
            created_at=created,
            expires_at=created + timedelta(seconds=ttl),
            last_accessed_at=created,
            estimated_unit_cost_usd=Decimal("0.002"),
            **kw,
        )

    def sql_all(self, sql: str, params: tuple[Any, ...] = ()) -> list[tuple[Any, ...]]:
        with closing(sqlite3.connect(self.db_path)) as conn:
            return conn.execute(sql, params).fetchall()

    def sql_exec(self, sql: str, params: tuple[Any, ...] = ()) -> None:
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute(sql, params)
            conn.commit()

    def insert_vector(
        self, entry_id: str, exact_key: str, *, scope: str | None = None, entry_version: int = 1
    ) -> None:
        exp = int((BASE_NOW + timedelta(seconds=300)).timestamp())
        self.sql_exec(
            "INSERT INTO semantic_vectors (entry_id, exact_key, scope, context_hash, "
            "embedding_fingerprint, normalized_query, raw_query, category, pinned, "
            "entry_version, created_at, expires_at, dimensions, vector_f32) VALUES "
            "(?, ?, ?, 'ctx-1', 'fp-1', 'q', 'q', 'semi_static', 0, ?, ?, ?, 2, "
            "X'0000803F00000000')",
            (
                entry_id,
                exact_key,
                scope or self.proj_scope,
                entry_version,
                int(BASE_NOW.timestamp()),
                exp,
            ),
        )


@asynccontextmanager
async def _open_store(db_path: Path) -> AsyncIterator[tuple[SQLiteCacheStore, _ScopeFixture]]:
    store = SQLiteCacheStore(db_path)
    try:
        yield store, _ScopeFixture(db_path)
    finally:
        await store.aclose()


def test_exact_put_result_compression_bounds_and_protocol_surface() -> None:
    assert ExactPutResult(written=True, entry_version=1).entry_version == 1
    assert ExactPutResult(written=False) == ExactPutResult(written=False, entry_version=None)

    sample = '{"text":"café 🚀 ' + ("polyweb " * 40) + '"}'
    blob = compress_payload(sample)
    assert blob.startswith(b"PWZ1") and len(blob) < len(sample.encode("utf-8"))
    assert decompress_payload(blob) == sample
    assert decompress_payload(b'{"legacy":true}') == '{"legacy":true}'
    assert decompress_payload(compress_payload("A" * 64), max_bytes=64) == "A" * 64

    bomb = b"PWZ1" + zlib.compress(b"A" * (MAX_DECOMPRESSED_PAYLOAD_BYTES + 4096), level=9)
    for bad_blob, limit, match in (
        (bomb, MAX_DECOMPRESSED_PAYLOAD_BYTES, "size limit"),
        (compress_payload("A" * 65), 64, "size limit"),
        (compress_payload("hello world")[:-3], 64, "truncated"),
        (b"A" * 65, 64, "size limit"),
    ):
        with pytest.raises(ValueError, match=match):
            decompress_payload(bad_blob, max_bytes=limit)

    assert CACHE_SCHEMA_VERSION == 1 and callable(ensure_cache_database)
    expected_methods = {
        "get_exact",
        "get_exact_by_key",
        "put_exact",
        "update_exact_classification",
        "delete_exact_by_key",
        "search_fts",
        "get_document",
        "put_document",
        "delete_document_by_key",
        "invalidate_scope",
        "aclose",
    }
    assert expected_methods.issubset(dir(ExactDocumentCacheStore))
    assert list(inspect.signature(SemanticCacheStore.delete_by_keys).parameters) == [
        "self",
        "exact_keys",
    ]


@pytest.mark.parametrize(
    ("written", "entry_version", "exc_type", "pattern"),
    [
        (1, 1, TypeError, "written must be a bool"),
        (False, 1, ValueError, "entry_version=None"),
        (True, None, ValueError, "entry_version >= 1"),
        (True, 0, ValueError, "entry_version >= 1"),
        (True, -2, ValueError, "entry_version >= 1"),
        (True, True, ValueError, "entry_version >= 1"),
        (True, "1", ValueError, "entry_version >= 1"),
    ],
)
def test_exact_put_result_rejects_invalid_invariants(
    written: Any, entry_version: Any, exc_type: type[Exception], pattern: str
) -> None:
    with pytest.raises(exc_type, match=pattern):
        ExactPutResult(written=written, entry_version=entry_version)


async def test_exact_round_trip_scope_precedence_expiry_and_no_expired_hit_bump(
    tmp_path: Path,
) -> None:
    async with _open_store(tmp_path / "exact.db") as (store, fx):
        proto: ExactDocumentCacheStore = store
        assert isinstance(proto, ExactDocumentCacheStore)
        keys = {fx.proj_scope: "k-proj", fx.acct_scope: "k-acct"}

        r_proj = await store.put_exact(fx.exact("k-proj", payload='{"t":"proj"}', ttl_seconds=120))
        r_acct = await store.put_exact(
            fx.exact("k-acct", scope=fx.acct_scope, payload='{"t":"acct"}', ttl_seconds=600)
        )
        assert (r_proj, r_acct) == (ExactPutResult(True, 1), ExactPutResult(True, 2))

        t1 = BASE_NOW + timedelta(seconds=30)
        got1 = await store.get_exact(
            scopes=("unused", fx.proj_scope, fx.acct_scope, fx.proj_scope),
            cache_key_by_scope=keys,
            now=t1,
        )
        assert got1 is not None
        assert (got1.cache_key, got1.payload_json, got1.entry_version, got1.hit_count) == (
            "k-proj",
            '{"t":"proj"}',
            1,
            1,
        )
        assert got1.last_accessed_at == t1

        acct_peek = await store.get_exact(
            scopes=(fx.acct_scope,), cache_key_by_scope=keys, now=t1, record_hit=False
        )
        assert acct_peek is not None and acct_peek.hit_count == 0
        got2 = await store.get_exact(
            scopes=(fx.proj_scope,), cache_key_by_scope=keys, now=BASE_NOW + timedelta(seconds=10)
        )
        assert got2 is not None and got2.hit_count == 2 and got2.last_accessed_at == t1

        assert await store.get_exact_by_key(
            cache_key="k-proj", now=BASE_NOW + timedelta(seconds=119)
        )
        at_exp = (BASE_NOW + timedelta(seconds=120)).astimezone(timezone(timedelta(hours=2)))
        assert await store.get_exact_by_key(cache_key="k-proj", now=at_exp) is None
        fb = await store.get_exact(
            scopes=(fx.proj_scope, fx.acct_scope), cache_key_by_scope=keys, now=at_exp
        )
        assert fb is not None and fb.cache_key == "k-acct" and fb.hit_count == 1

        # M2: include_expired=True never bumps hit_count or last_accessed_at.
        expired = await store.get_exact(
            scopes=(fx.proj_scope,),
            cache_key_by_scope=keys,
            now=BASE_NOW + timedelta(seconds=600),
            include_expired=True,
            record_hit=True,
        )
        assert expired is not None and expired.hit_count == 2 and expired.last_accessed_at == t1
        persisted = await store.get_exact_by_key(
            cache_key="k-proj", now=at_exp, include_expired=True
        )
        assert (
            persisted is not None and persisted.hit_count == 2 and persisted.last_accessed_at == t1
        )

        assert (
            await store.get_exact(
                scopes=(fx.acct_scope,), cache_key_by_scope={fx.acct_scope: "k-proj"}, now=t1
            )
            is None
        )
        assert await store.get_exact(scopes=(), cache_key_by_scope={}, now=t1) is None

        naive = datetime(2026, 12, 10, 12, 5, 0)
        with pytest.raises(ValueError, match="timezone-aware"):
            await store.get_exact(scopes=(), cache_key_by_scope={}, now=naive)
        with pytest.raises(ValueError, match="timezone-aware"):
            await store.get_exact_by_key(cache_key="k-proj", now=naive)


async def test_m2_lock_free_cache_misses_and_concurrent_delete_resilience(tmp_path: Path) -> None:
    db_path = tmp_path / "lockfree.db"
    async with _open_store(db_path) as (store, fx):
        await store.put_exact(fx.exact("k-exp", ttl_seconds=10))
        await store.put_exact(fx.exact("k-race", ttl_seconds=300))

        ext = sqlite3.connect(db_path, isolation_level=None)
        try:
            ext.execute("BEGIN IMMEDIATE")
            sc = (fx.proj_scope,)
            miss_e = await asyncio.wait_for(
                store.get_exact(
                    scopes=sc, cache_key_by_scope={fx.proj_scope: "none"}, now=BASE_NOW
                ),
                0.5,
            )
            miss_d = await asyncio.wait_for(
                store.get_document(
                    scopes=sc, cache_key_by_scope={fx.proj_scope: "none"}, now=BASE_NOW
                ),
                0.5,
            )
            exp_e = await asyncio.wait_for(
                store.get_exact(
                    scopes=sc,
                    cache_key_by_scope={fx.proj_scope: "k-exp"},
                    now=BASE_NOW + timedelta(seconds=60),
                    include_expired=True,
                ),
                0.5,
            )
            assert miss_e is None and miss_d is None and exp_e is not None

            # Concurrent delete between WAL read and hit-bump write_tx returns entry cleanly.
            task = asyncio.create_task(
                store.get_exact(
                    scopes=sc,
                    cache_key_by_scope={fx.proj_scope: "k-race"},
                    now=BASE_NOW + timedelta(seconds=5),
                )
            )
            await asyncio.sleep(0)
            ext.execute("DELETE FROM exact_search_cache WHERE cache_key = 'k-race'")
            ext.execute("COMMIT")
            raced = await asyncio.wait_for(task, 2.0)
            assert raced is not None and raced.cache_key == "k-race" and raced.hit_count == 0
        finally:
            if ext.in_transaction:
                ext.execute("ROLLBACK")
            ext.close()


async def test_arch03_pinned_protection_zero_churn_and_m3_vector_pruning(tmp_path: Path) -> None:
    async with _open_store(tmp_path / "arch03.db") as (store, fx):
        r1 = await store.put_exact(
            fx.exact("k-pin", query="quantum compiler", cached_limit=5, pinned=True)
        )
        assert r1 == ExactPutResult(True, 1)
        fx.insert_vector("sv-pin", "k-pin", entry_version=1)
        fts_sql = "SELECT rowid, normalized_query FROM exact_search_fts WHERE cache_key='k-pin'"
        seq_sql = "SELECT value FROM cache_meta WHERE key='entry_version_seq'"
        fts_before, seq_before = fx.sql_all(fts_sql), fx.sql_all(seq_sql)

        for replace_flag, created in (
            (False, BASE_NOW),
            (True, BASE_NOW),
            (True, BASE_NOW + timedelta(seconds=900)),
        ):
            res = await store.put_exact(
                fx.exact("k-pin", query="rogue", cached_limit=50, created_at=created),
                replace=replace_flag,
            )
            assert res == ExactPutResult(False)

        assert fx.sql_all(fts_sql) == fts_before and fx.sql_all(seq_sql) == seq_before
        assert fx.sql_all("SELECT entry_id FROM semantic_vectors WHERE exact_key='k-pin'") == [
            ("sv-pin",)
        ]

        # M3: blocked downgrade preserves vectors; successful overwrite prunes stale vectors.
        assert await store.put_exact(fx.exact("k-lim", cached_limit=20)) == ExactPutResult(True, 2)
        fx.insert_vector("sv-lim-v2", "k-lim", entry_version=2)
        fx.insert_vector("sv-other", "k-other", entry_version=1)
        assert await store.put_exact(fx.exact("k-lim", cached_limit=5)) == ExactPutResult(False)
        assert fx.sql_all("SELECT entry_id FROM semantic_vectors WHERE exact_key='k-lim'") == [
            ("sv-lim-v2",)
        ]

        r3 = await store.put_exact(
            fx.exact("k-lim", cached_limit=5, category=CacheVolatilityTier.REALTIME), replace=True
        )
        assert r3 == ExactPutResult(True, 3)
        assert fx.sql_all("SELECT entry_id FROM semantic_vectors ORDER BY entry_id") == [
            ("sv-other",),
            ("sv-pin",),
        ]


async def test_b1_tla06_monotonic_aba_safety_reopen_reclassify_and_concurrency(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "tla06.db"
    async with _open_store(db_path) as (store, fx):
        v1 = await store.put_exact(fx.exact("k-aba", payload='{"v":1}', entry_version=99))
        v2 = await store.put_exact(fx.exact("k-aba", payload='{"v":2}'))
        assert (v1, v2) == (ExactPutResult(True, 1), ExactPutResult(True, 2))
        assert await store.delete_exact_by_key("k-aba")

    # B1: Reopen after delete + re-insert same key -> strictly monotonic v3 (never resets to 1).
    async with _open_store(db_path) as (store, fx):
        assert await store.put_exact(fx.exact("k-aba", payload='{"v":"fresh"}')) == ExactPutResult(
            True, 3
        )
        new_exp = BASE_NOW + timedelta(seconds=3600)
        assert not await store.update_exact_classification(
            cache_key="k-aba",
            category=CacheVolatilityTier.REALTIME,
            sub_category="stale",
            expires_at=new_exp,
            expected_entry_version=1,
        )
        assert not await store.delete_exact_by_key("k-aba", expected_entry_version=2)

        fx.insert_vector("vec-v3", "k-aba", entry_version=3)
        assert await store.update_exact_classification(
            cache_key="k-aba",
            category=CacheVolatilityTier.EVERGREEN,
            sub_category="docs",
            expires_at=new_exp,
            expected_entry_version=3,
        )
        assert fx.sql_all("SELECT category, expires_at FROM semantic_vectors") == [
            ("evergreen", int(new_exp.timestamp()))
        ]
        assert await store.update_exact_classification(
            cache_key="k-aba",
            category=CacheVolatilityTier.REALTIME,
            sub_category="live",
            expires_at=BASE_NOW + timedelta(seconds=30),
        )
        assert fx.sql_all("SELECT COUNT(*) FROM semantic_vectors") == [(0,)]
        for exp_ver in (3, None):
            assert not await store.update_exact_classification(
                cache_key="k-aba",
                category=CacheVolatilityTier.EVERGREEN,
                sub_category="resurrect",
                expires_at=new_exp,
                expected_entry_version=exp_ver,
            )
        assert fx.sql_all("SELECT category FROM exact_search_cache WHERE cache_key='k-aba'") == [
            ("realtime",)
        ]

        await store.put_exact(fx.exact("k-pin-cls", pinned=True))
        assert not await store.update_exact_classification(
            cache_key="k-pin-cls",
            category=CacheVolatilityTier.DYNAMIC,
            sub_category=None,
            expires_at=new_exp,
            expected_entry_version=4,
        )

        fx.sql_exec("UPDATE exact_search_cache SET entry_version=50 WHERE cache_key='k-aba'")
        assert await store.put_exact(fx.exact("k-after-manual")) == ExactPutResult(True, 51)

        results = await asyncio.gather(
            *(store.put_exact(fx.exact("k-conc", payload=f'{{"i":{i}}}')) for i in range(10))
        )
        assert all(r.written for r in results)
        assert sorted(r.entry_version for r in results if r.entry_version) == list(range(52, 62))


async def test_search_fts_ranking_isolation_expiry_and_adversarial_queries(tmp_path: Path) -> None:
    async with _open_store(tmp_path / "fts.db") as (store, fx):
        for entry in (
            fx.exact("k-strong", query="sqlite fts5 bm25 ranking sqlite bm25"),
            fx.exact("k-weak", scope=fx.acct_scope, query="sqlite overview introduction"),
            fx.exact("k-rt", query="sqlite bm25 live", category=CacheVolatilityTier.REALTIME),
            fx.exact("k-exp", query="sqlite bm25 expired", ttl_seconds=10),
            fx.exact("k-ctx2", query="sqlite bm25 other ctx", context_hash="ctx-2"),
            fx.exact("k-other", scope="account:other", query="sqlite bm25 other tenant"),
            fx.exact("k-cpp", query="c++ memory model café münchen"),
        ):
            await store.put_exact(entry)

        now = BASE_NOW + timedelta(seconds=30)

        async def _fts(query: str, scopes: tuple[str, ...], limit: int = 5) -> list[str]:
            rows = await store.search_fts(
                scopes=scopes, context_hash="ctx-1", query=query, now=now, limit=limit
            )
            return [m.exact_key for m in rows]

        ranked = await store.search_fts(
            scopes=(fx.proj_scope, fx.acct_scope, fx.proj_scope),
            context_hash="ctx-1",
            query="sqlite bm25",
            now=now,
        )
        assert [m.exact_key for m in ranked] == ["k-strong", "k-weak"]
        assert ranked[0].bm25_score >= ranked[1].bm25_score >= 0.0
        assert await _fts("sqlite bm25", (fx.proj_scope, fx.acct_scope), limit=1) == ["k-strong"]
        assert await _fts("C++", (fx.proj_scope,)) == ["k-cpp"]
        assert await _fts("café", (fx.proj_scope,)) == ["k-cpp"]
        assert await _fts("sqlite", ()) == []

        for bad_q in ('"unbalanced', "foo:bar", "OR", "NOT * NEAR ()", "", "*** ()", 'a:b"c*d'):
            assert isinstance(await _fts(bad_q, (fx.proj_scope,), limit=100), list)


async def test_m2_document_max_chars_downgrade_guard_pin_and_delete(tmp_path: Path) -> None:
    async with _open_store(tmp_path / "docs.db") as (store, fx):
        assert await store.put_document(
            fx.doc("d-acct", scope=fx.acct_scope, payload='{"src":"acct"}', ttl_seconds=600)
        )
        cases: list[tuple[dict[str, Any], bool, bool]] = [
            ({"max_chars": None, "payload": '{"s":"full"}', "ttl_seconds": 120}, False, True),
            ({"max_chars": 500, "payload": '{"s":"narrow"}'}, False, False),
            ({"max_chars": 500, "payload": '{"s":"forced"}'}, True, True),
            ({"max_chars": 200}, False, False),
            ({"max_chars": 500}, False, True),
            ({"max_chars": 4000}, False, True),
            ({"max_chars": None, "payload": '{"s":"unbounded"}', "ttl_seconds": 120}, False, True),
            (
                {
                    "max_chars": 100,
                    "payload": '{"s":"exp-pin"}',
                    "created_at": BASE_NOW + timedelta(seconds=120),
                    "ttl_seconds": 120,
                    "pinned": True,
                },
                False,
                True,
            ),
            ({"max_chars": None, "created_at": BASE_NOW + timedelta(seconds=900)}, True, False),
        ]
        for kwargs, replace_flag, expected in cases:
            assert (
                await store.put_document(fx.doc("d-full", **kwargs), replace=replace_flag)
                is expected
            )

        t1 = BASE_NOW + timedelta(seconds=150)
        keys = {fx.proj_scope: "d-full", fx.acct_scope: "d-acct"}
        got = await store.get_document(
            scopes=(fx.proj_scope, fx.acct_scope), cache_key_by_scope=keys, now=t1
        )
        assert got is not None and got.payload_json == '{"s":"exp-pin"}'
        assert got.pinned is True and got.hit_count == 1 and got.last_accessed_at == t1

        fb = await store.get_document(
            scopes=(fx.proj_scope, fx.acct_scope),
            cache_key_by_scope=keys,
            now=BASE_NOW + timedelta(seconds=300),
            record_hit=False,
        )
        assert fb is not None and fb.cache_key == "d-acct" and fb.hit_count == 0
        assert not await store.delete_document_by_key("d-full", include_pinned=False)
        assert await store.delete_document_by_key("d-full", include_pinned=True)
        assert not await store.delete_document_by_key("d-full")


async def test_m4_atomic_delete_chunked_and_single_statement_invalidate_scope(
    tmp_path: Path,
) -> None:
    async with _open_store(tmp_path / "inv.db") as (store, fx):
        assert await store.invalidate_scope(scope="project:empty", include_pinned=False) == (
            0,
            0,
            [],
        )

        await store.put_exact(fx.exact("k1", query="alpha beta"))
        await store.put_exact(fx.exact("k1", query="alpha v2"))
        fx.insert_vector("v1", "k1", entry_version=2)
        assert not await store.delete_exact_by_key("k1", expected_entry_version=1)
        assert await store.delete_exact_by_key("k1", expected_entry_version=2)

        await store.put_exact(fx.exact("k-pin", pinned=True))
        await store.put_exact(fx.exact("k-acct", scope=fx.acct_scope))
        await store.put_document(fx.doc("d-unpin"))
        await store.put_document(fx.doc("d-pin", pinned=True))
        await store.put_document(fx.doc("d-acct", scope=fx.acct_scope))
        fx.insert_vector("v-acct", "k-acct", scope=fx.acct_scope)

        for idx in range(505):
            await store.put_exact(fx.exact(f"bulk-{idx}", query=f"bulk item {idx}"))
        fx.insert_vector("v-bulk", "bulk-504")

        ex_del, doc_del, keys = await store.invalidate_scope(
            scope=fx.proj_scope, include_pinned=False
        )
        assert (ex_del, doc_del, len(keys)) == (505, 1, 505)
        assert await store.get_exact_by_key(cache_key="k-pin", now=BASE_NOW) is not None
        assert not await store.delete_exact_by_key("k-pin", include_pinned=False)

        # m4: include_pinned=True deletes all scope FTS5 & vector rows in one statement.
        fx.sql_exec(
            "INSERT INTO exact_search_fts (cache_key, scope, context_hash, normalized_query) "
            "VALUES ('orphan-fts', ?, 'ctx-1', 'orphan')",
            (fx.proj_scope,),
        )
        fx.insert_vector("v-orphan", "orphan-key")
        assert await store.invalidate_scope(scope=fx.proj_scope, include_pinned=True) == (
            1,
            1,
            ["k-pin"],
        )
        assert fx.sql_all("SELECT cache_key FROM exact_search_fts") == [("k-acct",)]
        assert fx.sql_all("SELECT entry_id FROM semantic_vectors") == [("v-acct",)]


async def test_m1_corrupt_rows_fallback_without_bumping_and_soft_coercion(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    async with _open_store(tmp_path / "corrupt.db") as (store, fx):
        await store.put_exact(fx.exact("good-acct", scope=fx.acct_scope, payload='{"ok":"exact"}'))
        await store.put_document(fx.doc("good-doc", scope=fx.acct_scope, payload='{"ok":"doc"}'))
        for key in ("bad-zlib", "bad-bomb", "bad-utf8", "bad-uuid", "soft-1", "soft-2", "soft-3"):
            await store.put_exact(fx.exact(key))
        await store.put_document(fx.doc("bad-doc"))

        bomb = b"PWZ1" + zlib.compress(b"A" * (MAX_DECOMPRESSED_PAYLOAD_BYTES + 4096), level=9)
        for col, val, key in (
            ("payload_blob", b"PWZ1notvalidzlib", "bad-zlib"),
            ("payload_blob", bomb, "bad-bomb"),
            ("payload_blob", b"\xff\xfe\xfd", "bad-utf8"),
            ("project_id", "not-a-uuid", "bad-uuid"),
        ):
            fx.sql_exec(f"UPDATE exact_search_cache SET {col} = ? WHERE cache_key = ?", (val, key))
        fx.sql_exec(
            "UPDATE document_fetch_cache SET payload_blob = ? WHERE cache_key = 'bad-doc'",
            (b"PWZ1corruptdoc",),
        )
        for key, cat, cost in (
            ("soft-1", "unknown", "not-a-num"),
            ("soft-2", "", "-5"),
            ("soft-3", "evergreen", ""),
        ):
            fx.sql_exec(
                "UPDATE exact_search_cache SET payload_blob=?, category=?, "
                "estimated_unit_cost_usd=? WHERE cache_key=?",
                (b'{"raw":true}', cat, cost, key),
            )

        with caplog.at_level(logging.WARNING, logger="polyweb.persistence.cache.sqlite_store"):
            for bad_key in ("bad-zlib", "bad-bomb", "bad-utf8", "bad-uuid"):
                assert await store.get_exact_by_key(cache_key=bad_key, now=BASE_NOW) is None
                got = await store.get_exact(
                    scopes=(fx.proj_scope, fx.acct_scope),
                    cache_key_by_scope={fx.proj_scope: bad_key, fx.acct_scope: "good-acct"},
                    now=BASE_NOW,
                )
                assert got is not None and got.cache_key == "good-acct"
            got_doc = await store.get_document(
                scopes=(fx.proj_scope, fx.acct_scope),
                cache_key_by_scope={fx.proj_scope: "bad-doc", fx.acct_scope: "good-doc"},
                now=BASE_NOW,
            )
            assert (
                got_doc is not None and got_doc.cache_key == "good-doc" and got_doc.hit_count == 1
            )
            assert (
                await store.get_exact(
                    scopes=(fx.proj_scope,),
                    cache_key_by_scope={fx.proj_scope: "bad-zlib"},
                    now=BASE_NOW,
                )
                is None
            )
        assert "Skipping corrupt" in caplog.text
        assert fx.sql_all(
            "SELECT hit_count FROM exact_search_cache "
            "WHERE cache_key IN ('bad-zlib','bad-bomb','bad-utf8','bad-uuid')"
        ) == [(0,), (0,), (0,), (0,)]
        assert fx.sql_all(
            "SELECT hit_count FROM document_fetch_cache WHERE cache_key='bad-doc'"
        ) == [(0,)]

        s1 = await store.get_exact_by_key(cache_key="soft-1", now=BASE_NOW)
        s2 = await store.get_exact_by_key(cache_key="soft-2", now=BASE_NOW)
        s3 = await store.get_exact_by_key(cache_key="soft-3", now=BASE_NOW)
        assert s1 is not None and s1.category is CacheVolatilityTier.SEMI_STATIC
        assert s1.estimated_unit_cost_usd == Decimal("0")
        assert s2 is not None and s2.estimated_unit_cost_usd == Decimal("0")
        assert s3 is not None and s3.category is CacheVolatilityTier.EVERGREEN
        assert s3.estimated_unit_cost_usd == Decimal("0")
        unp = fx.exact("unpriced-1").model_copy(update={"estimated_unit_cost_usd": None})
        assert (await store.put_exact(unp)).written is True
        got_unp = await store.get_exact_by_key(cache_key="unpriced-1", now=BASE_NOW)
        assert got_unp is not None and got_unp.estimated_unit_cost_usd is None
        assert fx.sql_all(
            "SELECT estimated_unit_cost_usd FROM exact_search_cache WHERE cache_key='unpriced-1'"
        ) == [("unavailable",)]


@pytest.mark.parametrize("bad_scopes", ["account:1", b"account:1", bytearray(b"account:1")])
async def test_m1_rejects_bare_string_or_bytes_scopes(tmp_path: Path, bad_scopes: Any) -> None:
    async with _open_store(tmp_path / "scopes.db") as (store, _):
        for fn in (
            lambda: store.get_exact(scopes=bad_scopes, cache_key_by_scope={}, now=BASE_NOW),
            lambda: store.get_document(scopes=bad_scopes, cache_key_by_scope={}, now=BASE_NOW),
            lambda: store.search_fts(scopes=bad_scopes, context_hash="c", query="q", now=BASE_NOW),
        ):
            with pytest.raises(TypeError, match="not str or bytes"):
                await fn()


async def test_m1_rejects_non_bool_flags_and_invalid_ints(tmp_path: Path) -> None:
    async with _open_store(tmp_path / "flags.db") as (store, fx):
        bad: Any = 2
        bool_checks = (
            (lambda: store.put_exact(fx.exact("k"), replace=bad), "replace"),
            (lambda: store.put_document(fx.doc("d"), replace=bad), "replace"),
            (lambda: store.put_exact(fx.exact("k").model_copy(update={"pinned": bad})), "pinned"),
            (
                lambda: store.get_exact(
                    scopes=(), cache_key_by_scope={}, now=BASE_NOW, include_expired=bad
                ),
                "include_expired",
            ),
            (
                lambda: store.get_exact(
                    scopes=(), cache_key_by_scope={}, now=BASE_NOW, record_hit=bad
                ),
                "record_hit",
            ),
            (
                lambda: store.get_exact_by_key(cache_key="k", now=BASE_NOW, include_expired=bad),
                "include_expired",
            ),
            (lambda: store.delete_exact_by_key("k", include_pinned=bad), "include_pinned"),
            (lambda: store.delete_document_by_key("d", include_pinned=bad), "include_pinned"),
            (
                lambda: store.invalidate_scope(scope=fx.proj_scope, include_pinned=bad),
                "include_pinned",
            ),
        )
        for fn, flag in bool_checks:
            with pytest.raises(TypeError, match=f"{flag} must be a bool"):
                await fn()

        for bad_int, exc_type, match in ((True, TypeError, "integer"), (0, ValueError, ">= 1")):
            with pytest.raises(exc_type, match=match):
                await store.search_fts(
                    scopes=(fx.proj_scope,),
                    context_hash="c",
                    query="q",
                    now=BASE_NOW,
                    limit=bad_int,
                )
            with pytest.raises(exc_type, match=match):
                await store.update_exact_classification(
                    cache_key="k",
                    category=CacheVolatilityTier.DYNAMIC,
                    sub_category=None,
                    expires_at=BASE_NOW,
                    expected_entry_version=bad_int,
                )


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

    primary_db = tmp_path / "app.db"
    store = open_sqlite_cache_store(primary_db)
    assert store is not None
    try:
        assert store.database_path == tmp_path / "app-cache.db" and store.database_path.is_file()
        assert store.executor.database_path == store.database_path
        with closing(sqlite3.connect(store.database_path)) as conn:
            assert str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower() == "wal"
    finally:
        await store.aclose()
        await store.aclose()

    with pytest.raises(RuntimeError, match="closed"):
        await store.get_exact_by_key(cache_key="k1", now=BASE_NOW)

    custom = tmp_path / "custom" / "override.db"
    explicit_store = open_sqlite_cache_store(primary_db, explicit_cache_database=custom)
    assert explicit_store is not None
    try:
        assert explicit_store.database_path == custom and custom.is_file()
    finally:
        await explicit_store.aclose()

    bad_dir = tmp_path / "dir-target"
    bad_dir.mkdir()
    with pytest.raises(ValueError, match="directory"):
        open_sqlite_cache_store(explicit_cache_database=bad_dir)


async def test_touch_batch_and_telemetry_batcher_real_sqlite_integration(tmp_path: Path) -> None:
    db_path = tmp_path / "telemetry-cache.db"
    async with (
        _open_store(db_path) as (store, fx),
        await SQLiteRepository.open(tmp_path / "app.db") as repo,
    ):
        assert isinstance(store, (ExactDocumentCacheStore, ct.CacheEventSink, ct.CacheTouchSink))
        assert isinstance(repo, ct.UsageBatchSink)
        attr = await seed_execution_project(repo)
        fx.proj, fx.proj_scope = attr.project_id, f"project:{fx.acct}:{attr.project_id}"
        for suffix, ttl in (("live", 300), ("exp", 10)):
            await store.put_exact(fx.exact(f"ex-{suffix}", ttl_seconds=ttl))
            await store.put_document(fx.doc(f"doc-{suffix}", ttl_seconds=ttl))

        naive, k, t0 = datetime(2026, 12, 10, 12, 1, 0), "ex-live", BASE_NOW
        with closing(sqlite3.connect(db_path, isolation_level=None)) as ext:
            ext.execute("BEGIN IMMEDIATE")
            try:
                assert (
                    await store.touch_exact_batch({}) == 0 == await store.touch_document_batch({})
                )
                for bad in ("x", {1: (1, t0)}, {k: "x"}, {k: (1,)}, {k: (True, t0)}, {k: (1, "x")}):
                    with pytest.raises(TypeError):
                        await store.touch_exact_batch(bad)
                for bad in ({" ": (1, t0)}, {k: (0, t0)}, {k: (1 << 63, t0)}, {k: (1, naive)}):
                    with pytest.raises(ValueError):
                        await store.touch_exact_batch(bad)
            finally:
                ext.execute("ROLLBACK")

        t_hit = (BASE_NOW + timedelta(seconds=60)).astimezone(timezone(timedelta(hours=2)))
        t_old = BASE_NOW + timedelta(seconds=5)
        assert (
            await store.touch_exact_batch({k: (1, t_old), "ex-exp": (2, t_hit), "x": (1, t_hit)})
            == 1
        )
        async with ct.CacheTelemetryBatcher(
            event_sink=store, usage_sink=repo, touch_sink=store, flush_interval_seconds=60.0
        ) as batcher:
            for key, ts in ((k, t_old), (k, t_hit), ("ex-exp", t_hit)):
                assert batcher.record_exact_touch(key, ts)
            for key, ts in (("doc-live", t_hit), ("doc-live", t_old), ("doc-exp", t_hit)):
                assert batcher.record_document_touch(key, ts)
            ev_kw: dict[str, Any] = {
                "project_id": fx.proj,
                "account_id": fx.acct,
                "operation": "search",
                "provider": "exa",
                "tier": "exact",
                "hit": True,
                "estimated_savings_usd": "0.005",
                "observed_at": t_hit,
            }
            assert batcher.record_event(cm.CacheEventRecord.model_validate(ev_kw))
            u_ev = co.UsageEvent(
                provider="exa",
                operation=co.UsageOperation.SEARCH,
                units=Decimal("0"),
                observed_at=t_hit,
            )
            for a in (attr, attr.model_copy(update={"project_id": uuid4()})):
                assert batcher.record_usage(UsageBatchEntry(event=u_ev, attribution=a))

        t0_e, th_e = int(BASE_NOW.timestamp()), int(t_hit.timestamp())
        for table, expected in (
            ("exact_search_cache", [("ex-exp", 0, t0_e), ("ex-live", 3, th_e)]),
            ("document_fetch_cache", [("doc-exp", 0, t0_e), ("doc-live", 2, th_e)]),
        ):
            sql = f"SELECT cache_key, hit_count, last_accessed_at FROM {table} ORDER BY 1"
            assert fx.sql_all(sql) == expected
        snap = await store.get_metrics_snapshot(scope=fx.proj_scope, now=t_hit)
        assert snap.total_hits == 1 and snap.estimated_savings_usd == Decimal("0.005")
        assert len(await all_usage_events(repo)) == 1

        max_i64 = (1 << 63) - 1
        fx.sql_exec(
            "UPDATE exact_search_cache SET last_accessed_at = 'corrupt' WHERE cache_key = ?", (k,)
        )
        assert await store.touch_exact_batch({k: (max_i64, t_hit)}) == 1
        sat = await store.get_exact(
            scopes=(fx.proj_scope,), cache_key_by_scope={fx.proj_scope: k}, now=t_hit
        )
        assert (
            sat is not None
            and sat.hit_count == max_i64
            and sat.last_accessed_at == t_hit.astimezone(UTC)
        )
        got_by_key = await store.get_exact_by_key(cache_key=k, now=t_hit)
        assert got_by_key is not None and got_by_key.hit_count == max_i64
        assert fx.sql_all(
            "SELECT typeof(hit_count), hit_count, typeof(last_accessed_at), last_accessed_at "
            "FROM exact_search_cache WHERE cache_key = ?",
            (k,),
        ) == [("integer", max_i64, "integer", th_e)]
