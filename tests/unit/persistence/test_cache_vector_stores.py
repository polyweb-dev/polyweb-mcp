"""Unit tests for pluggable vector stores (SQLiteVectorStore, QdrantSemanticStore) & sparse BM25."""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

import httpx
import pytest

from polyweb.models.cache import CacheBackendKind, CacheVolatilityTier, SemanticPointer
from polyweb.persistence.cache.qdrant_store import QdrantSemanticStore, qdrant_point_id
from polyweb.persistence.cache.sparse_encoding import encode_sparse_terms
from polyweb.persistence.cache.sqlite_vec_store import SQLiteVectorStore, quantize_int8


def _unit_vec(a: float, b: float, c: float = 0.0, d: float = 0.0) -> list[float]:
    norm = math.sqrt(a * a + b * b + c * c + d * d)
    return [a / norm, b / norm, c / norm, d / norm]


def test_sparse_encoding_is_deterministic_and_filters_stopwords() -> None:
    idx1, val1 = encode_sparse_terms("How does the Reciprocal Rank Fusion algorithm work?")
    idx2, val2 = encode_sparse_terms("reciprocal rank fusion algorithm work how does")
    assert idx1 == idx2
    assert val1 == pytest.approx(val2)
    assert len(idx1) >= 4
    assert encode_sparse_terms("   ") == ([], [])


@pytest.mark.asyncio
async def test_sqlite_vector_store_isolation_quantization_and_lifecycle(tmp_path: Path) -> None:
    blob, scale = quantize_int8(_unit_vec(1.0, 0.0))
    assert len(blob) == 4 and scale > 0

    store = SQLiteVectorStore(tmp_path / "vec-cache.db")
    try:
        assert store.backend_kind is CacheBackendKind.SQLITE
        p1 = SemanticPointer(
            entry_id="k1",
            exact_key="k1",
            scope="project:alpha",
            filter_hash="fh-1",
            embedding_fingerprint="fp-512",
            normalized_query="reciprocal rank fusion",
            raw_query="Reciprocal Rank Fusion",
            category=CacheVolatilityTier.EVERGREEN,
            expires_at_epoch=2_000_000_000,
        )
        p2 = SemanticPointer(
            entry_id="k2",
            exact_key="k2",
            scope="project:beta",
            filter_hash="fh-1",
            embedding_fingerprint="fp-512",
            normalized_query="reciprocal rank fusion",
            raw_query="Reciprocal Rank Fusion",
            category=CacheVolatilityTier.EVERGREEN,
            expires_at_epoch=2_000_000_000,
        )
        p_expired = SemanticPointer(
            entry_id="k3",
            exact_key="k3",
            scope="project:alpha",
            filter_hash="fh-1",
            embedding_fingerprint="fp-512",
            normalized_query="expired query",
            raw_query="expired query",
            category=CacheVolatilityTier.DYNAMIC,
            expires_at_epoch=100,
        )
        await store.upsert_pointer(p1, dense_vector=_unit_vec(0.95, 0.31))
        await store.upsert_pointer(p2, dense_vector=_unit_vec(0.95, 0.31))
        await store.upsert_pointer(p_expired, dense_vector=_unit_vec(0.95, 0.31))

        # Only project:alpha non-expired matches with matching fingerprint & filter_hash
        hits = await store.query_similar(
            scopes=("project:alpha",),
            filter_hash="fh-1",
            embedding_fingerprint="fp-512",
            dense_vector=_unit_vec(0.96, 0.28),
            now_epoch=1_000_000,
            min_score=0.90,
        )
        assert [h.exact_key for h in hits] == ["k1"]
        assert hits[0].score > 0.98

        # Different embedding fingerprint is completely isolated
        assert (
            await store.query_similar(
                scopes=("project:alpha",),
                filter_hash="fh-1",
                embedding_fingerprint="fp-other",
                dense_vector=_unit_vec(0.96, 0.28),
                now_epoch=1_000_000,
                min_score=0.80,
            )
            == []
        )

        # Metadata update & delete
        await store.update_pointer_metadata(
            entry_id="k1",
            category=CacheVolatilityTier.DYNAMIC,
            expires_at_epoch=1_500_000,
            pinned=True,
        )
        ok, detail = await store.health_check()
        assert ok is True and "3 pointers" in detail

        removed = await store.delete_pointers(entry_ids=["k1"])
        assert removed == 1
        removed_exp = await store.delete_pointers(expired_before_epoch=500)
        assert removed_exp == 1
    finally:
        await store.aclose()


@pytest.mark.asyncio
async def test_qdrant_semantic_store_pointers_only_indexes_and_dimension_isolation() -> None:
    collections: dict[str, dict[str, Any]] = {
        # Pre-existing collection with 384d to test automatic _d512 namespace isolation!
        "polyweb_semantic_cache": {
            "config": {"params": {"vectors": {"dense": {"size": 384}}}},
            "points_count": 10,
        }
    }
    created_indexes: list[tuple[str, str]] = []
    upserted_points: list[dict[str, Any]] = []
    query_bodies: list[dict[str, Any]] = []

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
            body = json.loads(req.content)
            query_bodies.append(body)
            return httpx.Response(
                200,
                json={
                    "result": {
                        "points": [
                            {
                                "id": qdrant_point_id("exact-1"),
                                "score": 0.97,
                                "payload": {
                                    "entry_id": "exact-1",
                                    "exact_key": "exact-1",
                                    "scope": "account:1",
                                    "normalized_query": "reciprocal rank fusion",
                                    "category": "evergreen",
                                },
                            }
                        ]
                    }
                },
            )
        if req.method == "POST" and (
            path.endswith("/points/payload") or path.endswith("/points/delete")
        ):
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
            filter_hash="fh-1",
            embedding_fingerprint="fp-512",
            normalized_query="reciprocal rank fusion",
            raw_query="Reciprocal Rank Fusion",
            category=CacheVolatilityTier.EVERGREEN,
            expires_at_epoch=2_000_000_000,
        )
        vec_4d = _unit_vec(1.0, 0.0)
        idx, vals = encode_sparse_terms("reciprocal rank fusion")
        await store.upsert_pointer(ptr, dense_vector=vec_4d, sparse_indices=idx, sparse_values=vals)

        # Switched transparently to polyweb_semantic_cache_d4 because existing was 384d!
        assert store.active_collection == "polyweb_semantic_cache_d4"
        assert ("polyweb_semantic_cache_d4", "scope") in created_indexes
        assert ("polyweb_semantic_cache_d4", "embedding_fingerprint") in created_indexes

        # Verify pointers-only payload (no raw snippets or response blobs!)
        assert len(upserted_points) == 1
        payload_keys = set(upserted_points[0]["payload"])
        assert "payload_json" not in payload_keys
        assert "snippets" not in payload_keys
        assert "sparse" in upserted_points[0]["vector"]

        # Dense query
        matches = await store.query_similar(
            scopes=("account:1",),
            filter_hash="fh-1",
            embedding_fingerprint="fp-512",
            dense_vector=vec_4d,
            now_epoch=100,
            min_score=0.85,
            hybrid=False,
        )
        assert len(matches) == 1 and matches[0].exact_key == "exact-1"

        # Hybrid RRF query
        hybrid_matches = await store.query_similar(
            scopes=("account:1",),
            filter_hash="fh-1",
            embedding_fingerprint="fp-512",
            dense_vector=vec_4d,
            now_epoch=100,
            sparse_indices=idx,
            sparse_values=vals,
            hybrid=True,
        )
        assert len(hybrid_matches) == 1
        assert query_bodies[-1]["query"] == {"fusion": "rrf"}

        await store.update_pointer_metadata(
            entry_id="exact-1",
            category=CacheVolatilityTier.SEMI_STATIC,
            expires_at_epoch=2_500_000_000,
            pinned=True,
        )
        assert await store.delete_pointers(entry_ids=["exact-1"]) == 1
        assert (
            await store.delete_pointers(
                category=CacheVolatilityTier.DYNAMIC,
                expired_before_epoch=12345,
            )
            == 1
        )
        assert await store.delete_pointers() == 0
        ok, detail = await store.health_check()
        assert ok is True and "Qdrant healthy" in detail


@pytest.mark.asyncio
async def test_qdrant_delete_pointers_returns_zero_on_missing_collection() -> None:
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _req: httpx.Response(404))
    ) as client:
        store = QdrantSemanticStore(
            url="http://qdrant.local:6333",
            collection="missing_col",
            client=client,
        )
        assert await store.delete_pointers(entry_ids=["e1"]) == 0
        assert await store.delete_pointers(category=CacheVolatilityTier.EVERGREEN) == 0
