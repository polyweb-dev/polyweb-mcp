"""Unit tests for pluggable vector stores (SQLiteVectorStore and QdrantSemanticStore)."""

from __future__ import annotations

import json
import math
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import pytest

from polyweb.models.cache import (
    CacheBackendKind,
    CacheVolatilityTier,
    ExactCacheEntry,
    SemanticPointer,
)
from polyweb.persistence.cache.factory import open_sqlite_cache_bundle
from polyweb.persistence.cache.qdrant_store import QdrantSemanticStore, qdrant_point_id
from polyweb.persistence.cache.sqlite_vec_store import _cosine_f32, encode_normalized_f32


def _unit_vec(a: float, b: float, c: float = 0.0, d: float = 0.0) -> list[float]:
    norm = math.sqrt(a * a + b * b + c * c + d * d)
    return [a / norm, b / norm, c / norm, d / norm]


def _make_exact(
    *,
    key: str,
    scope: str,
    query: str,
    created_at: datetime,
    expires_at: datetime,
    context_hash: str = "ctx-1",
    pinned: bool = False,
) -> ExactCacheEntry:
    return ExactCacheEntry(
        cache_key=key,
        scope=scope,
        project_id=uuid4(),
        account_id=uuid4(),
        operation="search",
        provider="exa",
        normalized_query=query.lower(),
        raw_query=query,
        context_hash=context_hash,
        cached_limit=5,
        payload_json="{}",
        payload_bytes=2,
        category=CacheVolatilityTier.EVERGREEN,
        pinned=pinned,
        created_at=created_at,
        expires_at=expires_at,
        last_accessed_at=created_at,
    )


@pytest.mark.asyncio
async def test_sqlite_vector_store_f32_sumprod_isolation_version_guard_and_nan(
    tmp_path: Path,
) -> None:
    blob = encode_normalized_f32(_unit_vec(1.0, 0.0))
    assert len(blob) == 16  # 4 float32s
    with pytest.raises(ValueError, match="non-finite"):
        encode_normalized_f32([1.0, float("nan"), 0.0, 0.0])

    bundle = open_sqlite_cache_bundle(tmp_path / "vec-cache.db")
    assert bundle.semantic is not None
    vec_store = bundle.semantic
    now = datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC)
    created_epoch = int(now.timestamp())
    future_epoch = int((now + timedelta(hours=2)).timestamp())
    try:
        assert vec_store.backend_kind is CacheBackendKind.SQLITE

        # Seed backing L1 entries so version-guarded upsert succeeds and preserves pinned.
        await bundle.store.put_exact(
            _make_exact(
                key="k1",
                scope="project:alpha",
                query="Reciprocal Rank Fusion",
                created_at=now,
                expires_at=now + timedelta(hours=2),
                pinned=True,
            )
        )
        await bundle.store.put_exact(
            _make_exact(
                key="k2",
                scope="project:beta",
                query="Reciprocal Rank Fusion",
                created_at=now,
                expires_at=now + timedelta(hours=2),
            )
        )

        p1 = SemanticPointer(
            entry_id="k1",
            exact_key="k1",
            scope="project:alpha",
            context_hash="ctx-1",
            embedding_fingerprint="fp-512",
            normalized_query="reciprocal rank fusion",
            raw_query="Reciprocal Rank Fusion",
            category=CacheVolatilityTier.EVERGREEN,
            created_at_epoch=created_epoch,
            expires_at_epoch=future_epoch,
        )
        p2 = SemanticPointer(
            entry_id="k2",
            exact_key="k2",
            scope="project:beta",
            context_hash="ctx-1",
            embedding_fingerprint="fp-512",
            normalized_query="reciprocal rank fusion",
            raw_query="Reciprocal Rank Fusion",
            category=CacheVolatilityTier.EVERGREEN,
            created_at_epoch=created_epoch,
            expires_at_epoch=future_epoch,
        )
        # Orphan pointer whose L1 key does not exist must be silently skipped (NoOrphanVector)!
        p_orphan = SemanticPointer(
            entry_id="k-purged",
            exact_key="k-purged",
            scope="project:alpha",
            context_hash="ctx-1",
            embedding_fingerprint="fp-512",
            normalized_query="purged query",
            raw_query="purged query",
            category=CacheVolatilityTier.EVERGREEN,
            created_at_epoch=created_epoch,
            expires_at_epoch=future_epoch,
        )
        await vec_store.upsert_pointer(p1, dense_vector=_unit_vec(0.95, 0.31))
        await vec_store.upsert_pointer(p2, dense_vector=_unit_vec(0.95, 0.31))
        await vec_store.upsert_pointer(p_orphan, dense_vector=_unit_vec(0.95, 0.31))

        # Only project:alpha matches with matching fingerprint & context_hash; orphan never stored.
        hits = await vec_store.query_similar(
            scopes=("project:alpha",),
            context_hash="ctx-1",
            embedding_fingerprint="fp-512",
            dense_vector=_unit_vec(0.96, 0.28),
            now_epoch=created_epoch + 10,
            min_score=0.90,
        )
        assert [h.exact_key for h in hits] == ["k1"]
        assert hits[0].score > 0.98
        assert hits[0].raw_query == "Reciprocal Rank Fusion"

        # Non-finite query vector never scores 1.0 (returns empty).
        assert (
            await vec_store.query_similar(
                scopes=("project:alpha",),
                context_hash="ctx-1",
                embedding_fingerprint="fp-512",
                dense_vector=[float("nan"), 0.0, 0.0, 0.0],
                now_epoch=created_epoch + 10,
                min_score=0.50,
            )
            == []
        )

        # Different context_hash and embedding_fingerprint are isolated.
        assert (
            await vec_store.query_similar(
                scopes=("project:alpha",),
                context_hash="ctx-other",
                embedding_fingerprint="fp-512",
                dense_vector=_unit_vec(0.96, 0.28),
                now_epoch=created_epoch + 10,
                min_score=0.80,
            )
            == []
        )
        assert (
            await vec_store.query_similar(
                scopes=("project:alpha",),
                context_hash="ctx-1",
                embedding_fingerprint="fp-other",
                dense_vector=_unit_vec(0.96, 0.28),
                now_epoch=created_epoch + 10,
                min_score=0.80,
            )
            == []
        )

        ok, detail = await vec_store.health_check()
        assert ok is True and "2 pointers" in detail

        # Chunked delete handles > 400 keys cleanly.
        bulk_keys = ["k1"] + [f"nonexistent-{i}" for i in range(450)]
        removed = await vec_store.delete_by_keys(bulk_keys)
        assert removed == 1

        # Corrupt/truncated blob length returns 0.0 instead of raising ValueError in array.frombytes
        import array

        query_unit = array.array("f", _unit_vec(1.0, 0.0))
        assert _cosine_f32(query_unit, b"\x00\x01\x02") == 0.0
        assert _cosine_f32(query_unit, b"") == 0.0
    finally:
        await bundle.aclose()


@pytest.mark.asyncio
async def test_qdrant_semantic_store_clamps_scores_rejects_dim_mismatch_and_chunks_deletes() -> (
    None
):
    collections: dict[str, dict[str, Any]] = {}
    created_indexes: list[tuple[str, str]] = []
    upserted_points: list[dict[str, Any]] = []
    delete_batches: list[list[str]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        path = req.url.path
        if path == "/healthz":
            return httpx.Response(200, text="healthz check passed")
        if req.method == "GET" and path.startswith("/collections/"):
            col = path.split("/")[2]
            if col in collections:
                return httpx.Response(200, json={"result": collections[col]})
            return httpx.Response(404)
        if req.method == "PUT" and path.endswith("/index"):
            col = path.split("/")[2]
            body = json.loads(req.content)
            created_indexes.append((col, body["field_name"]))
            return httpx.Response(200, json={"result": {"status": "completed"}})
        if req.method == "PUT" and path.endswith("/points"):
            body = json.loads(req.content)
            upserted_points.extend(body["points"])
            return httpx.Response(200, json={"result": {"status": "acknowledged"}})
        if req.method == "PUT" and path.startswith("/collections/"):
            col = path.split("/")[2]
            body = json.loads(req.content)
            collections[col] = {"config": {"params": body}, "points_count": 0}
            return httpx.Response(200, json={"result": True})
        if req.method == "POST" and path.endswith("/points/query"):
            return httpx.Response(
                200,
                json={
                    "result": {
                        "points": [
                            {
                                "id": qdrant_point_id("exact-1"),
                                # Float32 cosine overshoot > 1.0 must clamp cleanly to 1.0!
                                "score": 1.0000004,
                                "payload": {
                                    "entry_id": "exact-1",
                                    "exact_key": "exact-1",
                                    "scope": "account:1",
                                    "normalized_query": "reciprocal rank fusion",
                                    "raw_query": "Reciprocal Rank Fusion",
                                    "category": "evergreen",
                                },
                            }
                        ]
                    }
                },
            )
        if req.method == "POST" and path.endswith("/points/delete"):
            body = json.loads(req.content)
            delete_batches.append(body["points"])
            return httpx.Response(200, json={"result": {"status": "acknowledged"}})
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        store = QdrantSemanticStore(
            url="http://qdrant.local:6333",
            collection="polyweb_semantic_cache",
            api_key="qdrant-secret",
            client=client,
        )
        assert store.backend_kind is CacheBackendKind.QDRANT
        ptr = SemanticPointer(
            entry_id="exact-1",
            exact_key="exact-1",
            scope="account:1",
            context_hash="ctx-1",
            embedding_fingerprint="fp-512",
            normalized_query="reciprocal rank fusion",
            raw_query="Reciprocal Rank Fusion",
            category=CacheVolatilityTier.EVERGREEN,
            expires_at_epoch=2_000_000_000,
        )
        vec_4d = _unit_vec(1.0, 0.0)
        await store.upsert_pointer(ptr, dense_vector=vec_4d)

        assert store.active_collection == "polyweb_semantic_cache"
        assert ("polyweb_semantic_cache", "scope") in created_indexes
        assert ("polyweb_semantic_cache", "context_hash") in created_indexes
        assert ("polyweb_semantic_cache", "embedding_fingerprint") in created_indexes

        # Pointers-only payload (no raw snippets, no dead sparse vectors)
        assert len(upserted_points) == 1
        assert "payload_json" not in upserted_points[0]["payload"]
        assert "sparse" not in upserted_points[0]["vector"]
        assert upserted_points[0]["payload"]["context_hash"] == "ctx-1"
        assert upserted_points[0]["payload"]["raw_query"] == "Reciprocal Rank Fusion"

        # Cosine overshoot 1.0000004 clamped to 1.0 without validation error.
        matches = await store.query_similar(
            scopes=("account:1",),
            context_hash="ctx-1",
            embedding_fingerprint="fp-512",
            dense_vector=vec_4d,
            now_epoch=100,
            min_score=0.85,
        )
        assert len(matches) == 1
        assert matches[0].exact_key == "exact-1"
        assert matches[0].score == 1.0
        assert matches[0].raw_query == "Reciprocal Rank Fusion"

        # Dimension mismatch raises clear ValueError instead of silently forking collection.
        mismatch_store = QdrantSemanticStore(
            url="http://qdrant.local:6333",
            collection="polyweb_semantic_cache",
            client=client,
        )
        with pytest.raises(ValueError, match="does not match configured"):
            await mismatch_store.ensure_ready(dimensions=384)

        # Chunked delete_by_keys splits > 400 IDs into multiple requests.
        assert await store.delete_by_keys([f"k-{i}" for i in range(450)]) == 450
        assert len(delete_batches) == 2
        assert len(delete_batches[0]) == 400 and len(delete_batches[1]) == 50

        ok, detail = await store.health_check()
        assert ok is True and "Qdrant healthy" in detail


@pytest.mark.asyncio
async def test_qdrant_health_check_fails_on_401_403_500_and_passes_on_404() -> None:
    for status_code, expect_ok in ((404, True), (401, False), (403, False), (500, False)):

        def handler(req: httpx.Request, code: int = status_code) -> httpx.Response:
            if req.url.path == "/healthz":
                return httpx.Response(200, text="ok")
            return httpx.Response(code)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            store = QdrantSemanticStore(
                url="http://qdrant.local:6333",
                collection="polyweb_semantic_cache",
                client=client,
            )
            ok, _detail = await store.health_check()
            assert ok is expect_ok, f"expected ok={expect_ok} for HTTP {status_code}"
            if status_code == 404:
                assert await store.delete_by_keys(["e1"]) == 0
            else:
                with pytest.raises(httpx.HTTPStatusError):
                    await store.delete_by_keys(["e1"])
