"""External Qdrant vector DB adapter implementing SemanticCacheStore (pointers-only).

Speaks Qdrant v1.13+ Universal Query REST API over persistent async ``httpx``
with zero mandatory extra client libraries. Supports:
- Named ``dense`` (Cosine + int8 scalar quantization in RAM) + ``sparse`` (IDF BM25)
  vectors for native dense AND hybrid RRF retrieval.
- Multi-tenant ``is_tenant: true`` keyword index on ``scope`` plus strict payload
  isolation on ``filter_hash``, ``embedding_fingerprint``, ``category``, and
  ``expires_at`` (integer range).
- Pointers-only payloads (never stores raw search snippets or PII in Qdrant).
- Automatic dimension-qualified collection isolation when switching embedding
  dimensions so live model changes never collide with older collections.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Sequence
from typing import Any

import httpx

from polyweb.models.cache import (
    CacheBackendKind,
    CacheVolatilityTier,
    SemanticMatch,
    SemanticPointer,
)

_QDRANT_POINT_NAMESPACE = uuid.UUID("6e679b0b-8c53-4c5c-96f6-4c4bc0b44e01")
_HNSW_EF_QUERY = 64


def qdrant_point_id(exact_key: str) -> str:
    """Derive a deterministic UUIDv5 Qdrant point ID from an L1 ``exact_key``."""

    return str(uuid.uuid5(_QDRANT_POINT_NAMESPACE, exact_key))


def _qdrant_filter(
    *,
    scopes: Sequence[str],
    filter_hash: str,
    embedding_fingerprint: str,
    now_epoch: int,
) -> dict[str, Any]:
    return {
        "must": [
            {"key": "scope", "match": {"any": list(scopes)}},
            {"key": "filter_hash", "match": {"value": filter_hash}},
            {"key": "embedding_fingerprint", "match": {"value": embedding_fingerprint}},
            {"key": "expires_at", "range": {"gt": now_epoch}},
        ]
    }


def _collection_spec(dimensions: int) -> dict[str, Any]:
    return {
        "vectors": {
            "dense": {
                "size": dimensions,
                "distance": "Cosine",
                "on_disk": False,
            }
        },
        "sparse_vectors": {
            "sparse": {
                "modifier": "idf",
            }
        },
        "hnsw_config": {
            "m": 16,
            "ef_construct": 128,
            "full_scan_threshold": 10_000,
        },
        "quantization_config": {
            "scalar": {
                "type": "int8",
                "quantile": 0.99,
                "always_ram": True,
            }
        },
    }


def _extract_dense_size(collection_info: dict[str, Any]) -> int | None:
    vectors = (
        collection_info.get("result", {}).get("config", {}).get("params", {}).get("vectors", {})
    )
    if isinstance(vectors, dict):
        dense = vectors.get("dense")
        if isinstance(dense, dict) and isinstance(dense.get("size"), int):
            return int(dense["size"])
        if isinstance(vectors.get("size"), int):
            return int(vectors["size"])
    return None


def _parse_matches(points: Sequence[dict[str, Any]]) -> list[SemanticMatch]:
    matches: list[SemanticMatch] = []
    for pt in points:
        payload = pt.get("payload") or {}
        exact_key = payload.get("exact_key")
        if not exact_key:
            continue
        raw_cat = str(payload.get("category", CacheVolatilityTier.SEMI_STATIC.value))
        category = (
            CacheVolatilityTier(raw_cat)
            if raw_cat in {t.value for t in CacheVolatilityTier}
            else CacheVolatilityTier.SEMI_STATIC
        )
        matches.append(
            SemanticMatch(
                entry_id=str(payload.get("entry_id") or pt.get("id")),
                exact_key=str(exact_key),
                scope=str(payload.get("scope", "")),
                normalized_query=str(payload.get("normalized_query", "")),
                raw_query=str(payload.get("normalized_query", "")),
                score=float(pt.get("score", 0.0)),
                category=category,
            )
        )
    return matches


class QdrantSemanticStore:
    """Qdrant REST-backed pointers-only ``SemanticCacheStore``."""

    def __init__(
        self,
        *,
        url: str,
        collection: str = "polyweb_semantic_cache",
        api_key: str | None = None,
        timeout_seconds: float = 3.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._url = url.rstrip("/")
        self._base_collection = collection.strip() or "polyweb_semantic_cache"
        self._active_collection = self._base_collection
        self._api_key = api_key
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(
            timeout=httpx.Timeout(timeout_seconds),
            limits=httpx.Limits(max_connections=64, max_keepalive_connections=32),
        )
        self._ready_dims: int | None = None
        self._ready_lock = asyncio.Lock()

    @property
    def backend_kind(self) -> CacheBackendKind:
        return CacheBackendKind.QDRANT

    @property
    def active_collection(self) -> str:
        return self._active_collection

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self._api_key:
            headers["api-key"] = self._api_key
        return headers

    async def _create_payload_indexes(self, collection: str) -> None:
        indexes: tuple[dict[str, Any], ...] = (
            {
                "field_name": "scope",
                "field_schema": {"type": "keyword", "is_tenant": True},
            },
            {"field_name": "filter_hash", "field_schema": "keyword"},
            {"field_name": "embedding_fingerprint", "field_schema": "keyword"},
            {"field_name": "category", "field_schema": "keyword"},
            {"field_name": "exact_key", "field_schema": "keyword"},
            {"field_name": "expires_at", "field_schema": "integer"},
        )
        for index_body in indexes:
            resp = await self._client.put(
                f"{self._url}/collections/{collection}/index?wait=true",
                json=index_body,
                headers=self._headers(),
            )
            if resp.status_code not in (200, 202, 409):
                resp.raise_for_status()

    async def _ensure_collection(self, collection: str, dimensions: int) -> None:
        resp = await self._client.put(
            f"{self._url}/collections/{collection}",
            json=_collection_spec(dimensions),
            headers=self._headers(),
        )
        if resp.status_code not in (200, 201, 409):
            resp.raise_for_status()
        await self._create_payload_indexes(collection)

    async def ensure_ready(self, *, dimensions: int) -> None:
        if self._ready_dims == dimensions:
            return
        async with self._ready_lock:
            if self._ready_dims == dimensions:
                return
            target = self._base_collection
            info = await self._client.get(
                f"{self._url}/collections/{target}", headers=self._headers()
            )
            if info.status_code == 200:
                existing_dims = _extract_dense_size(info.json())
                if existing_dims is not None and existing_dims != dimensions:
                    target = f"{self._base_collection}_d{dimensions}"
                    sub_info = await self._client.get(
                        f"{self._url}/collections/{target}", headers=self._headers()
                    )
                    if sub_info.status_code == 404:
                        await self._ensure_collection(target, dimensions)
                    elif sub_info.status_code != 200:
                        sub_info.raise_for_status()
            elif info.status_code == 404:
                await self._ensure_collection(target, dimensions)
            else:
                info.raise_for_status()
            self._active_collection = target
            self._ready_dims = dimensions

    async def upsert_pointer(
        self,
        pointer: SemanticPointer,
        *,
        dense_vector: Sequence[float],
        sparse_indices: Sequence[int] | None = None,
        sparse_values: Sequence[float] | None = None,
    ) -> None:
        if not dense_vector:
            return
        await self.ensure_ready(dimensions=len(dense_vector))
        vectors: dict[str, Any] = {"dense": [float(v) for v in dense_vector]}
        if sparse_indices and sparse_values:
            vectors["sparse"] = {
                "indices": [int(i) for i in sparse_indices],
                "values": [float(v) for v in sparse_values],
            }
        point = {
            "id": qdrant_point_id(pointer.exact_key),
            "vector": vectors,
            "payload": {
                "entry_id": pointer.entry_id,
                "exact_key": pointer.exact_key,
                "scope": pointer.scope,
                "filter_hash": pointer.filter_hash,
                "embedding_fingerprint": pointer.embedding_fingerprint,
                "normalized_query": pointer.normalized_query,
                "category": pointer.category.value,
                "pinned": pointer.pinned,
                "expires_at": pointer.expires_at_epoch,
            },
        }
        resp = await self._client.put(
            f"{self._url}/collections/{self._active_collection}/points?wait=false",
            json={"points": [point]},
            headers=self._headers(),
        )
        resp.raise_for_status()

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
    ) -> list[SemanticMatch]:
        if not scopes or not dense_vector:
            return []
        await self.ensure_ready(dimensions=len(dense_vector))
        flt = _qdrant_filter(
            scopes=scopes,
            filter_hash=filter_hash,
            embedding_fingerprint=embedding_fingerprint,
            now_epoch=now_epoch,
        )
        dense_list = [float(v) for v in dense_vector]
        if hybrid and sparse_indices and sparse_values:
            body: dict[str, Any] = {
                "prefetch": [
                    {
                        "query": dense_list,
                        "using": "dense",
                        "filter": flt,
                        "limit": max(10, limit * 3),
                        "params": {"hnsw_ef": _HNSW_EF_QUERY},
                    },
                    {
                        "query": {
                            "indices": [int(i) for i in sparse_indices],
                            "values": [float(v) for v in sparse_values],
                        },
                        "using": "sparse",
                        "filter": flt,
                        "limit": max(10, limit * 3),
                    },
                ],
                "query": {"fusion": "rrf"},
                "limit": max(1, limit),
                "with_payload": True,
            }
        else:
            body = {
                "query": dense_list,
                "using": "dense",
                "filter": flt,
                "limit": max(1, limit),
                "score_threshold": min_score,
                "params": {"hnsw_ef": _HNSW_EF_QUERY},
                "with_payload": True,
            }
        resp = await self._client.post(
            f"{self._url}/collections/{self._active_collection}/points/query",
            json=body,
            headers=self._headers(),
        )
        resp.raise_for_status()
        points = resp.json().get("result", {}).get("points", [])
        return _parse_matches(points)

    async def update_pointer_metadata(
        self,
        *,
        entry_id: str,
        category: CacheVolatilityTier,
        expires_at_epoch: int,
        pinned: bool | None = None,
    ) -> None:
        if self._ready_dims is None:
            return
        payload: dict[str, Any] = {
            "category": category.value,
            "expires_at": expires_at_epoch,
        }
        if pinned is not None:
            payload["pinned"] = pinned
        resp = await self._client.post(
            f"{self._url}/collections/{self._active_collection}/points/payload?wait=false",
            json={"payload": payload, "points": [qdrant_point_id(entry_id)]},
            headers=self._headers(),
        )
        if resp.status_code != 404:
            resp.raise_for_status()

    async def _post_delete(self, body: dict[str, Any], deleted_count: int) -> int:
        resp = await self._client.post(
            f"{self._url}/collections/{self._active_collection}/points/delete?wait=false",
            json=body,
            headers=self._headers(),
        )
        if resp.status_code == 404:
            return 0
        resp.raise_for_status()
        return deleted_count

    async def delete_pointers(
        self,
        *,
        entry_ids: Sequence[str] | None = None,
        scope_prefix: str | None = None,
        category: CacheVolatilityTier | None = None,
        expired_before_epoch: int | None = None,
    ) -> int:
        del scope_prefix
        if entry_ids:
            point_ids = [qdrant_point_id(key) for key in entry_ids]
            return await self._post_delete({"points": point_ids}, len(point_ids))
        must = _delete_filter_clauses(category, expired_before_epoch)
        if not must:
            return 0
        return await self._post_delete({"filter": {"must": must}}, 1)

    async def health_check(self) -> tuple[bool, str]:
        try:
            resp = await self._client.get(f"{self._url}/healthz", headers=self._headers())
            resp.raise_for_status()
            col = await self._client.get(
                f"{self._url}/collections/{self._active_collection}", headers=self._headers()
            )
            if col.status_code == 200:
                pts = col.json().get("result", {}).get("points_count", 0)
                dims = _extract_dense_size(col.json())
                return (
                    True,
                    f"Qdrant healthy (collection={self._active_collection}, "
                    f"dims={dims}, points={pts})",
                )
            return True, f"Qdrant healthy (collection={self._active_collection} not created yet)"
        except Exception as exc:
            return False, f"Qdrant probe failed: {type(exc).__name__}: {exc}"

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()


def _delete_filter_clauses(
    category: CacheVolatilityTier | None,
    expired_before_epoch: int | None,
) -> list[dict[str, Any]]:
    must: list[dict[str, Any]] = []
    if category is not None:
        must.append({"key": "category", "match": {"value": category.value}})
    if expired_before_epoch is not None:
        must.append({"key": "expires_at", "range": {"lte": expired_before_epoch}})
    return must


__all__ = ["QdrantSemanticStore", "qdrant_point_id"]
