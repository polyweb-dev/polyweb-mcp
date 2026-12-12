"""Unit tests for SQLiteVectorCacheStore: cosine scan, TLA-06 CAS, bounds, and fail-safety."""

from __future__ import annotations

import array
import logging
import sqlite3
import sys
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from polyweb.models.cache import CacheBackendKind, CacheVolatilityTier, SemanticPointer
from polyweb.persistence.cache import SemanticCacheStore, SQLiteCacheStore, SQLiteVectorCacheStore
from polyweb.persistence.cache.sqlite_vec_store import (
    MAX_VECTOR_DIMENSIONS,
    _cosine_score,
    encode_normalized_f32,
)

NOW = 1_765_000_000


def _ptr(entry_id: str = "e1", **overrides: Any) -> SemanticPointer:
    base: dict[str, Any] = {
        "entry_id": entry_id,
        "exact_key": f"k-{entry_id}",
        "scope": "project:a1:p1",
        "context_hash": "ctx-1",
        "embedding_fingerprint": "fp-1",
        "normalized_query": f"norm {entry_id}",
        "raw_query": f"raw {entry_id}",
        "created_at_epoch": NOW - 60,
        "expires_at_epoch": NOW + 300,
    }
    return SemanticPointer(**(base | overrides))


def _q(scopes: Any = ("project:a1:p1",), **overrides: Any) -> dict[str, Any]:
    return {
        "scopes": scopes,
        "context_hash": "ctx-1",
        "embedding_fingerprint": "fp-1",
        "dense_vector": [1.0, 0.0],
        "now_epoch": NOW,
        **overrides,
    }


def _sql(db: Path, query: str, params: tuple[Any, ...] = ()) -> list[tuple[Any, ...]]:
    with closing(sqlite3.connect(db)) as conn:
        rows = conn.execute(query, params).fetchall()
        conn.commit()
        return rows


async def test_round_trip_cosine_isolation_expiry_and_tie_break(tmp_path: Path) -> None:
    store = SQLiteVectorCacheStore(tmp_path / "vec.db")
    try:
        assert isinstance(store, SemanticCacheStore)
        assert store.backend_kind is CacheBackendKind.SQLITE and store.dimensions is None
        await store.ensure_ready(dimensions=3)
        assert store.dimensions == 3
        q_vec = [3.0, 4.0, 0.0]
        seed = (
            (_ptr("e-b", exact_key="k-b"), q_vec),
            (_ptr("e-a", exact_key="k-a"), [6.0, 8.0, 0.0]),
            (_ptr("e-acct", scope="account:a1"), [0.8, 0.6, 0.0]),
            (_ptr("e-low"), [0.0, 1.0, 0.0]),
            (_ptr("e-rt", category=CacheVolatilityTier.REALTIME), q_vec),
            (_ptr("e-exp", expires_at_epoch=NOW), q_vec),
            (_ptr("e-pin-exp", pinned=True, expires_at_epoch=NOW - 1), q_vec),
            (_ptr("e-ctx", context_hash="ctx-2"), q_vec),
            (_ptr("e-fp", embedding_fingerprint="fp-2"), q_vec),
            (_ptr("e-other", scope="account:other"), q_vec),
        )
        for ptr, vec in seed:
            assert await store.upsert_pointer(ptr, dense_vector=vec) is True

        sc = ("project:a1:p1", "", "account:a1", "project:a1:p1")
        top2 = await store.query_similar(**_q(sc, dense_vector=q_vec, limit=2, min_score=0.90))
        assert [m.entry_id for m in top2] == ["e-a", "e-b"]
        assert all(m.score == pytest.approx(1.0, abs=1e-6) for m in top2)
        all3 = await store.query_similar(**_q(sc, dense_vector=q_vec, limit=5, min_score=0.90))
        assert [m.entry_id for m in all3] == ["e-a", "e-b", "e-acct"]
        assert all3[2].score == pytest.approx(0.96, abs=1e-5)
        assert await store.query_similar(**_q((), dense_vector=q_vec)) == []
        assert await store.query_similar(**_q(("project:none",), dense_vector=q_vec)) == []

        await store.ensure_ready(dimensions=2)
        assert store.dimensions == 2
        assert await store.upsert_pointer(_ptr("e-2d"), dense_vector=[1.0, 0.0]) is True
        assert [m.entry_id for m in await store.query_similar(**_q())] == ["e-2d"]
    finally:
        await store.aclose()


async def test_tla06_entry_version_cas_pin_preservation_and_delete(tmp_path: Path) -> None:
    db = tmp_path / "cas.db"
    store = SQLiteVectorCacheStore(db)
    try:
        assert await store.upsert_pointer(_ptr("e1", entry_version=1), dense_vector=[1, 0]) is True
        _sql(db, "UPDATE semantic_vectors SET pinned = 1 WHERE entry_id = 'e1'")
        retry = _ptr("e1", entry_version=1, pinned=False, raw_query="retry")
        assert await store.upsert_pointer(retry, dense_vector=[1, 0]) is True
        row_q = "SELECT entry_version, pinned, raw_query FROM semantic_vectors WHERE entry_id='e1'"
        assert _sql(db, row_q) == [(1, 1, "retry")]

        v2 = _ptr("e1", entry_version=2, pinned=False, raw_query="v2")
        assert await store.upsert_pointer(v2, dense_vector=[0, 1]) is True
        assert await store.upsert_pointer(_ptr("e1", entry_version=1), dense_vector=[1, 0]) is False
        assert await store.delete_if_version(entry_id="missing", expected_entry_version=1) is False
        assert await store.delete_if_version(entry_id="e1", expected_entry_version=1) is False
        assert _sql(db, row_q) == [(2, 0, "v2")]
        assert await store.delete_if_version(entry_id="e1", expected_entry_version=2) is True
        assert await store.delete_if_version(entry_id="e1", expected_entry_version=2) is False
    finally:
        await store.aclose()


async def test_delete_by_keys_chunking_and_empty_noop(tmp_path: Path) -> None:
    store = SQLiteVectorCacheStore(tmp_path / "chunk.db")
    try:
        assert await store.delete_by_keys([]) == 0 == await store.delete_by_keys(["", ""])
        for idx in range(420):
            await store.upsert_pointer(_ptr(f"e-{idx}", exact_key=f"k-{idx}"), dense_vector=[1, 0])
        await store.upsert_pointer(_ptr("keep", exact_key="k-keep"), dense_vector=[1, 0])
        assert await store.delete_by_keys(["", "k-0", *(f"k-{i}" for i in range(420))]) == 420
        assert [m.entry_id for m in await store.query_similar(**_q())] == ["keep"]
    finally:
        await store.aclose()


async def test_max_scan_rows_prioritizes_pinned_and_newest(tmp_path: Path) -> None:
    store = SQLiteVectorCacheStore(tmp_path / "cap.db", max_scan_rows=2)
    try:
        await store.upsert_pointer(_ptr("e-old", created_at_epoch=NOW - 100), dense_vector=[1, 0])
        await store.upsert_pointer(
            _ptr("e-new", created_at_epoch=NOW - 10), dense_vector=[0.9, 0.43589]
        )
        await store.upsert_pointer(
            _ptr("e-pin", pinned=True, created_at_epoch=NOW - 500), dense_vector=[0.85, 0.52678]
        )
        matches = await store.query_similar(**_q(limit=5, min_score=0.50))
        assert [m.entry_id for m in matches] == ["e-new", "e-pin"]
    finally:
        await store.aclose()


async def test_corrupt_rows_fail_safe_and_big_endian_round_trip(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "corrupt.db"
    store = SQLiteVectorCacheStore(db)
    try:
        for cid in ("good", "bad-type", "bad-len", "bad-nan", "bad-inf"):
            await store.upsert_pointer(_ptr(cid), dense_vector=[1.0, 0.0])
        _sql(db, "UPDATE semantic_vectors SET category = 'bogus' WHERE entry_id = 'good'")
        for blob, eid in (
            ("not-bytes", "bad-type"),
            (b"\x00\x00", "bad-len"),
            (array.array("f", [float("nan"), 1.0]).tobytes(), "bad-nan"),
            (array.array("f", [float("inf"), 0.0]).tobytes(), "bad-inf"),
        ):
            _sql(db, "UPDATE semantic_vectors SET vector_f32 = ? WHERE entry_id = ?", (blob, eid))

        with caplog.at_level(logging.WARNING, logger="polyweb.persistence.cache.sqlite_vec_store"):
            matches = await store.query_similar(**_q(min_score=-1.0))
        assert len(matches) == 1 and matches[0].entry_id == "good"
        assert matches[0].category is CacheVolatilityTier.SEMI_STATIC
        assert "Skipping corrupt semantic vector" in caplog.text

        le_bytes = encode_normalized_f32([1.0, 0.0])
        with monkeypatch.context() as mp:
            mp.setattr(sys, "byteorder", "big")
            swapped = encode_normalized_f32([1.0, 0.0])
            assert swapped != le_bytes
            assert _cosine_score(array.array("f", [1.0, 0.0]), swapped) == pytest.approx(1.0)
    finally:
        await store.aclose()


async def test_executor_ownership_and_health_check(tmp_path: Path) -> None:
    db = tmp_path / "shared.db"
    with pytest.raises(ValueError, match="required"):
        SQLiteVectorCacheStore()
    cache_store = SQLiteCacheStore(db)
    try:
        with pytest.raises(ValueError, match="not both"):
            SQLiteVectorCacheStore(db, executor=cache_store.executor)
        borrowed = SQLiteVectorCacheStore(executor=cache_store.executor)
        await borrowed.ensure_ready(dimensions=2)
        assert await borrowed.upsert_pointer(_ptr("shared-1"), dense_vector=[1.0, 0.0]) is True
        ok, msg = await borrowed.health_check()
        assert ok is True and "1 pointers" in msg
        await borrowed.aclose()
        assert cache_store.executor.is_closed is False
    finally:
        await cache_store.aclose()

    owned = SQLiteVectorCacheStore(tmp_path / "owned.db")
    assert (await owned.health_check())[0] is True
    _sql(owned.database_path, "DROP TABLE semantic_vectors")
    ok_missing, msg_missing = await owned.health_check()
    assert ok_missing is False and "unavailable" in msg_missing
    await owned.aclose()
    await owned.aclose()
    assert owned.executor.is_closed is True and (await owned.health_check())[0] is False


@pytest.mark.parametrize(
    ("bad_vec", "exc_type"),
    [
        ("12", TypeError),
        (b"12", TypeError),
        ([], ValueError),
        ([1.0] * (MAX_VECTOR_DIMENSIONS + 1), ValueError),
        ([True, 0.0], TypeError),
        (["1", 0.0], TypeError),
        ([float("nan"), 1.0], ValueError),
        ([float("inf"), 1.0], ValueError),
        ([10**400, 1.0], ValueError),
        ([0.0, 0.0], ValueError),
        ([1e200, 1e200], ValueError),
    ],
)
def test_encode_normalized_f32_rejects_invalid_vectors(
    bad_vec: Any, exc_type: type[Exception]
) -> None:
    with pytest.raises(exc_type):
        encode_normalized_f32(bad_vec)


async def test_store_boundary_validation_rejects_invalid_inputs(tmp_path: Path) -> None:
    store = SQLiteVectorCacheStore(tmp_path / "val.db")
    await store.ensure_ready(dimensions=2)
    bad: Any = None

    def _bad_ptr(**upd: Any) -> Any:
        return store.upsert_pointer(_ptr().model_copy(update=upd), dense_vector=[1, 0])

    checks: tuple[tuple[Callable[[], Any], type[Exception]], ...] = (
        (lambda: SQLiteVectorCacheStore(tmp_path / "x.db", max_scan_rows=True), TypeError),
        (lambda: SQLiteVectorCacheStore(tmp_path / "x.db", max_scan_rows=0), ValueError),
        (lambda: store.ensure_ready(dimensions=True), TypeError),
        (lambda: store.ensure_ready(dimensions=0), ValueError),
        (lambda: store.ensure_ready(dimensions=MAX_VECTOR_DIMENSIONS + 1), ValueError),
        (lambda: store.upsert_pointer(bad, dense_vector=[1, 0]), TypeError),
        (lambda: store.upsert_pointer(_ptr(), dense_vector=[1, 0, 0]), ValueError),
        (lambda: store.upsert_pointer(_ptr("   "), dense_vector=[1, 0]), ValueError),
        (lambda: _bad_ptr(entry_id=123), TypeError),
        (lambda: _bad_ptr(pinned=2), TypeError),
        (lambda: _bad_ptr(entry_version=0), ValueError),
        (lambda: _bad_ptr(expires_at_epoch=1 << 63), ValueError),
        (lambda: store.query_similar(**_q("project:a1:p1")), TypeError),
        (lambda: store.query_similar(**_q([123])), TypeError),
        (lambda: store.query_similar(**_q(context_hash="  ")), ValueError),
        (lambda: store.query_similar(**_q(now_epoch=True)), TypeError),
        (lambda: store.query_similar(**_q(limit=0)), ValueError),
        (lambda: store.query_similar(**_q(min_score=True)), TypeError),
        (lambda: store.query_similar(**_q(min_score=float("nan"))), ValueError),
        (lambda: store.query_similar(**_q(dense_vector=[1, 0, 0])), ValueError),
        (lambda: store.delete_by_keys("k-1"), TypeError),
        (lambda: store.delete_by_keys(b"k-1"), TypeError),
        (lambda: store.delete_if_version(entry_id=" ", expected_entry_version=1), ValueError),
        (lambda: store.delete_if_version(entry_id="e1", expected_entry_version=0), ValueError),
        (lambda: store.delete_if_version(entry_id="e1", expected_entry_version=True), TypeError),
    )
    try:
        for fn, exc_type in checks:
            with pytest.raises(exc_type):
                res = fn()
                if hasattr(res, "__await__"):
                    await res
    finally:
        await store.aclose()
