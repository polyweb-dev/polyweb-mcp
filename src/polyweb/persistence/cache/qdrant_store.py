"""External Qdrant vector DB adapter implementing SemanticCacheStore (pointers-only).

Speaks Qdrant v1.13+ Universal Query REST API over persistent async ``httpx``
with zero mandatory extra client libraries. Supports:
- Named ``dense`` (Cosine + int8 scalar quantization in RAM) vector retrieval.
- Multi-tenant ``is_tenant: true`` keyword index on ``scope`` plus strict payload
  isolation on ``context_hash``, ``embedding_fingerprint``, ``category``, and
  ``expires_at`` (integer range).
- Pointers-only payloads (never stores raw search snippets or PII in Qdrant).
"""

from __future__ import annotations

import asyncio
import math
import uuid
from collections.abc import Iterator, Sequence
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
_DELETE_CHUNK = 400


def _chunks(items: Sequence[str], size: int = _DELETE_CHUNK) -> Iterator[Sequence[str]]:
    for idx in range(0, len(items), size):
        yield items[idx : idx + size]


def qdrant_point_id(exact_key: str) -> str:
    """Derive a deterministic UUIDv5 Qdrant point ID from an L1 ``exact_key``."""

    return str(uuid.uuid5(_QDRANT_POINT_NAMESPACE, exact_key))


def _qdrant_filter(
    *,
    scopes: Sequence[str],
    context_hash: str,
    embedding_fingerprint: str,
    now_epoch: int,
) -> dict[str, Any]:
    return {
        "must": [
            {"key": "scope", "match": {"any": list(scopes)}},
            {"key": "context_hash", "match": {"value": context_hash}},
            {"key": "embedding_fingerprint", "match": {"value": embedding_fingerprint}},
            {"key": "expires_at", "range": {"gt": now_epoch}},
        ],
        "must_not": [
            {"key": "category", "match": {"value": CacheVolatilityTier.REALTIME.value}},
        ],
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


def _clamp_cosine(raw: Any) -> float | None:
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(val):
        return None
    return max(0.0, min(1.0, val))


def _parse_matches(points: Sequence[dict[str, Any]]) -> list[SemanticMatch]:
    matches: list[SemanticMatch] = []
    for pt in points:
        payload = pt.get("payload") or {}
        exact_key = payload.get("exact_key")
        score = _clamp_cosine(pt.get("score", 0.0))
        if not exact_key or score is None:
            continue
        raw_cat = str(payload.get("category", CacheVolatilityTier.SEMI_STATIC.value))
        category = (
            CacheVolatilityTier(raw_cat)
            if raw_cat in {t.value for t in CacheVolatilityTier}
            else CacheVolatilityTier.SEMI_STATIC
        )
        norm_q = str(payload.get("normalized_query", ""))
        raw_q = str(payload.get("raw_query") or norm_q)
        matches.append(
            SemanticMatch(
                entry_id=str(payload.get("entry_id") or pt.get("id")),
                exact_key=str(exact_key),
                scope=str(payload.get("scope", "")),
                normalized_query=norm_q,
                raw_query=raw_q,
                score=score,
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
        self._collection = collection.strip() or "polyweb_semantic_cache"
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
        return self._collection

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
            {"field_name": "context_hash", "field_schema": "keyword"},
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
            info = await self._client.get(
                f"{self._url}/collections/{self._collection}", headers=self._headers()
            )
            if info.status_code == 200:
                existing_dims = _extract_dense_size(info.json())
                if existing_dims is not None and existing_dims != dimensions:
                    raise ValueError(
                        f"Qdrant collection {self._collection!r} has {existing_dims}d vectors, "
                        f"which does not match configured {dimensions}d; switch collection name "
                        "or recreate the collection"
                    )
            elif info.status_code == 404:
                await self._ensure_collection(self._collection, dimensions)
            else:
                info.raise_for_status()
            self._ready_dims = dimensions

    async def upsert_pointer(
        self,
        pointer: SemanticPointer,
        *,
        dense_vector: Sequence[float],
    ) -> None:
        if not dense_vector:
            return
        vec = [float(v) for v in dense_vector]
        if not all(math.isfinite(v) for v in vec):
            raise ValueError("dense vector contains non-finite values")
        await self.ensure_ready(dimensions=len(vec))
        point = {
            "id": qdrant_point_id(pointer.exact_key),
            "vector": {"dense": vec},
            "payload": {
                "entry_id": pointer.entry_id,
                "exact_key": pointer.exact_key,
                "scope": pointer.scope,
                "context_hash": pointer.context_hash,
                "embedding_fingerprint": pointer.embedding_fingerprint,
                "normalized_query": pointer.normalized_query,
                "raw_query": pointer.raw_query,
                "category": pointer.category.value,
                "pinned": pointer.pinned,
                "expires_at": pointer.expires_at_epoch,
            },
        }
        resp = await self._client.put(
            f"{self._url}/collections/{self._collection}/points?wait=false",
            json={"points": [point]},
            headers=self._headers(),
        )
        resp.raise_for_status()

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
    ) -> list[SemanticMatch]:
        if not scopes or not dense_vector:
            return []
        vec = [float(v) for v in dense_vector]
        if not all(math.isfinite(v) for v in vec):
            return []
        await self.ensure_ready(dimensions=len(vec))
        flt = _qdrant_filter(
            scopes=scopes,
            context_hash=context_hash,
            embedding_fingerprint=embedding_fingerprint,
            now_epoch=now_epoch,
        )
        body = {
            "query": vec,
            "using": "dense",
            "filter": flt,
            "limit": max(1, limit),
            "score_threshold": min_score,
            "params": {"hnsw_ef": _HNSW_EF_QUERY},
            "with_payload": True,
        }
        resp = await self._client.post(
            f"{self._url}/collections/{self._collection}/points/query",
            json=body,
            headers=self._headers(),
        )
        resp.raise_for_status()
        points = resp.json().get("result", {}).get("points", [])
        return _parse_matches(points)

    async def delete_by_keys(self, entry_ids: Sequence[str]) -> int:
        if not entry_ids:
            return 0
        total = 0
        for chunk in _chunks(entry_ids):
            point_ids = [qdrant_point_id(key) for key in chunk]
            resp = await self._client.post(
                f"{self._url}/collections/{self._collection}/points/delete?wait=false",
                json={"points": point_ids},
                headers=self._headers(),
            )
            if resp.status_code == 404:
                return total
            resp.raise_for_status()
            total += len(point_ids)
        return total

    async def health_check(self) -> tuple[bool, str]:
        try:
            resp = await self._client.get(f"{self._url}/healthz", headers=self._headers())
            resp.raise_for_status()
            col = await self._client.get(
                f"{self._url}/collections/{self._collection}", headers=self._headers()
            )
            if col.status_code == 200:
                pts = col.json().get("result", {}).get("points_count", 0)
                dims = _extract_dense_size(col.json())
                return (
                    True,
                    f"Qdrant healthy (collection={self._collection}, dims={dims}, points={pts})",
                )
            if col.status_code == 404:
                return True, f"Qdrant healthy (collection={self._collection} not created yet)"
            return (
                False,
                f"Qdrant collection check failed with HTTP {col.status_code}",
            )
        except Exception as exc:
            return False, f"Qdrant probe failed: {type(exc).__name__}: {exc}"

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()


__all__ = ["QdrantSemanticStore", "qdrant_point_id"]
