"""External Qdrant REST v1.13+ vector store implementing :class:`SemanticCacheStore`.

Speaks Qdrant's Universal Query REST API over pure ``httpx`` (no SDK dependency),
stores pointers-only payloads, enforces SEC-13 URL validation without redirects,
and uses ``has_id`` + ``entry_version`` filter deletes for TLA-06 CAS safety.
"""

from __future__ import annotations

import asyncio
import logging
import math
import re
import uuid
from collections.abc import Mapping, Sequence
from typing import Final

import httpx

from polyweb.models import cache as cm
from polyweb.persistence.cache import sqlite_vec_store as _sv

_LOGGER = logging.getLogger(__name__)
DEFAULT_QDRANT_COLLECTION: Final[str] = "polyweb_semantic_cache"
_HNSW_EF_QUERY: Final[int] = 64
_MAX_COSINE_ABS: Final[float] = 1.001
_COLLECTION_NAME_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
_PAYLOAD_INDEXES: Final[tuple[tuple[str, str | dict[str, object]], ...]] = (
    ("scope", {"type": "keyword", "is_tenant": True}),
    *((k, "keyword") for k in ("context_hash", "embedding_fingerprint", "exact_key", "category")),
    ("expires_at", "integer"),
    ("pinned", "bool"),
    ("entry_version", "integer"),
)


def qdrant_point_id(entry_id: str) -> str:
    """Derive a deterministic UUIDv5 Qdrant point ID from an L1 ``entry_id``."""
    eid = _sv._require_nonempty_str(entry_id, "entry_id")
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"polyweb:cache:{eid}"))


def _validate_endpoint(
    base_url: object, collection: object, timeout_seconds: object, *, allow_private: object
) -> tuple[str, str, float]:
    allow_priv = _sv._require_bool(allow_private, "allow_private")
    validated = cm.validate_cache_endpoint_url(
        _sv._require_str(base_url, "base_url"), allow_private=allow_priv
    )
    if validated is None:
        raise ValueError("base_url must be a non-empty http or https URL")
    name = _sv._require_str(collection, "collection")
    if not _COLLECTION_NAME_RE.fullmatch(name) or ".." in name:
        raise ValueError("collection must match ^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$ without '..'")
    timeout = _sv._finite_float(timeout_seconds, "timeout_seconds")
    if timeout <= 0.0:
        raise ValueError("timeout_seconds must be positive")
    return validated, name, timeout


def _validate_api_key(api_key: object) -> str | None:
    if api_key is None:
        return None
    raw = _sv._require_str(api_key, "api_key")
    if any(ord(ch) < 0x20 or ord(ch) >= 0x7F for ch in raw):
        raise ValueError("api_key must contain only printable ASCII characters")
    return raw.strip() or None


def _str_dict(value: object) -> dict[str, object] | None:
    return {str(k): v for k, v in value.items()} if isinstance(value, Mapping) else None


def _nested_dict(data: object, *keys: str) -> dict[str, object] | None:
    current = _str_dict(data)
    for key in keys:
        current = _str_dict(current.get(key)) if current is not None else None
    return current


def _response_dict(resp: httpx.Response, *keys: str) -> dict[str, object] | None:
    try:
        return _nested_dict(resp.json(), *keys)
    except ValueError:
        return None


def _dense_size(result: Mapping[str, object] | None) -> int | None:
    dense = _nested_dict(result, "config", "params", "vectors", "dense")
    size = dense.get("size") if dense is not None else None
    return size if isinstance(size, int) and not isinstance(size, bool) and size >= 1 else None


def _pointer_payload(pointer: cm.SemanticPointer) -> tuple[str, dict[str, object]]:
    if not isinstance(pointer, cm.SemanticPointer):
        raise TypeError("pointer must be a SemanticPointer")
    eid = _sv._require_nonempty_str(pointer.entry_id, "entry_id")
    return qdrant_point_id(eid), {
        "entry_id": eid,
        "exact_key": _sv._require_nonempty_str(pointer.exact_key, "exact_key"),
        "scope": _sv._require_nonempty_str(pointer.scope, "scope"),
        "context_hash": _sv._require_nonempty_str(pointer.context_hash, "context_hash"),
        "embedding_fingerprint": _sv._require_nonempty_str(
            pointer.embedding_fingerprint, "embedding_fingerprint"
        ),
        "normalized_query": _sv._require_str(pointer.normalized_query, "normalized_query"),
        "raw_query": _sv._require_str(pointer.raw_query, "raw_query"),
        "category": cm.CacheVolatilityTier(pointer.category).value,
        "pinned": _sv._require_bool(pointer.pinned, "pinned"),
        "entry_version": _sv._require_int(pointer.entry_version, "entry_version", minimum=1),
        "created_at": _sv._require_int(pointer.created_at_epoch, "created_at_epoch"),
        "expires_at": _sv._require_int(pointer.expires_at_epoch, "expires_at_epoch"),
    }


def _parse_category(raw: object) -> cm.CacheVolatilityTier | None:
    if not isinstance(raw, str):
        return None
    try:
        cat = cm.CacheVolatilityTier(raw)
    except ValueError:
        return None
    return None if cat is cm.CacheVolatilityTier.REALTIME else cat


def _parse_score(raw: object) -> float | None:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    try:
        score = float(raw)
    except OverflowError:
        return None
    if not math.isfinite(score) or abs(score) > _MAX_COSINE_ABS:
        return None
    return max(-1.0, min(1.0, score))


def _nonempty_str(value: object) -> str | None:
    return value if isinstance(value, str) and value.strip() else None


def _build_match(payload: Mapping[str, object], score: float) -> cm.SemanticMatch | None:
    eid = _nonempty_str(payload.get("entry_id"))
    key = _nonempty_str(payload.get("exact_key"))
    scope = _nonempty_str(payload.get("scope"))
    norm_q, raw_q = payload.get("normalized_query"), payload.get("raw_query")
    cat = _parse_category(payload.get("category"))
    if eid is None or key is None or scope is None or cat is None:
        return None
    if not isinstance(norm_q, str) or not isinstance(raw_q, str):
        return None
    return cm.SemanticMatch(
        entry_id=eid,
        exact_key=key,
        scope=scope,
        normalized_query=norm_q,
        raw_query=raw_q,
        category=cat,
        score=score,
    )


def _parse_point(point: object) -> cm.SemanticMatch | None:
    pmap = _str_dict(point)
    score = _parse_score(pmap.get("score")) if pmap is not None else None
    payload = _str_dict(pmap.get("payload")) if pmap is not None else None
    return _build_match(payload, score) if score is not None and payload is not None else None


def _parse_query_matches(
    resp: httpx.Response, *, min_score: float, limit: int
) -> list[cm.SemanticMatch]:
    result = _response_dict(resp, "result")
    points = result.get("points") if result is not None else None
    if not isinstance(points, list):
        _LOGGER.warning("Qdrant query returned malformed response payload")
        return []
    matches: list[cm.SemanticMatch] = []
    for point in points:
        match = _parse_point(point)
        if match is None:
            _LOGGER.warning("Skipping malformed Qdrant semantic point")
        elif match.score >= min_score:
            matches.append(match)
    matches.sort(key=lambda item: (-item.score, item.entry_id))
    return matches[:limit]


def _format_collection_health(collection: str, col: httpx.Response) -> tuple[bool, str]:
    if col.status_code == 404:
        return True, f"Qdrant ready (collection={collection} not created yet)"
    if col.status_code != 200:
        return False, f"Qdrant collection check failed (HTTP {col.status_code})"
    res = _response_dict(col, "result")
    raw_pts = res.get("points_count") if res is not None else None
    is_count = isinstance(raw_pts, int) and not isinstance(raw_pts, bool) and raw_pts >= 0
    pts = raw_pts if is_count else 0
    return True, f"Qdrant ready (collection={collection}, dims={_dense_size(res)}, points={pts})"


def _qdrant_query_filter(
    scopes: Sequence[str], context_hash: str, embedding_fingerprint: str, now_epoch: int
) -> dict[str, object]:
    ctx = _sv._require_nonempty_str(context_hash, "context_hash")
    fp = _sv._require_nonempty_str(embedding_fingerprint, "embedding_fingerprint")
    now_ep = _sv._require_int(now_epoch, "now_epoch")
    return {
        "must": [
            {"key": "scope", "match": {"any": list(scopes)}},
            {"key": "context_hash", "match": {"value": ctx}},
            {"key": "embedding_fingerprint", "match": {"value": fp}},
            {
                "should": [
                    {"key": "pinned", "match": {"value": True}},
                    {"key": "expires_at", "range": {"gt": now_ep}},
                ]
            },
        ],
        "must_not": [
            {"key": "category", "match": {"value": cm.CacheVolatilityTier.REALTIME.value}}
        ],
    }


class QdrantVectorCacheStore:
    """Pure-``httpx`` Qdrant REST v1.13+ pointers-only ``SemanticCacheStore``."""

    def __init__(
        self,
        base_url: str,
        *,
        collection: str = DEFAULT_QDRANT_COLLECTION,
        api_key: str | None = None,
        timeout_seconds: float = 3.0,
        allow_private: bool = True,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._base_url, self._collection, timeout = _validate_endpoint(
            base_url, collection, timeout_seconds, allow_private=allow_private
        )
        self._col_path = f"/collections/{self._collection}"
        self._api_key = _validate_api_key(api_key)
        if client is not None:
            if not isinstance(client, httpx.AsyncClient):
                raise TypeError("client must be an httpx.AsyncClient")
            self._client, self._owns_client = client, False
        else:
            limits = httpx.Limits(max_connections=64, max_keepalive_connections=32)
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(timeout), follow_redirects=False, limits=limits
            )
            self._owns_client = True
        self._closed = False
        self._dimensions: int | None = None
        self._ready_lock = asyncio.Lock()

    def __repr__(self) -> str:
        return (
            f"{type(self).__name__}(base_url={self._base_url!r}, "
            f"collection={self._collection!r}, has_api_key={self._api_key is not None})"
        )

    @property
    def backend_kind(self) -> cm.CacheBackendKind:
        return cm.CacheBackendKind.QDRANT

    @property
    def base_url(self) -> str:
        return self._base_url

    @property
    def collection(self) -> str:
        return self._collection

    @property
    def dimensions(self) -> int | None:
        return self._dimensions

    def _require_open(self) -> None:
        if self._closed or self._client.is_closed:
            raise RuntimeError("QdrantVectorCacheStore client is closed")

    async def _request(
        self, method: str, path: str, *, json: dict[str, object] | None = None
    ) -> httpx.Response:
        self._require_open()
        headers: dict[str, str] = {"Content-Type": "application/json"} if json is not None else {}
        if self._api_key is not None:
            headers["api-key"] = self._api_key
        return await self._client.request(
            method, f"{self._base_url}{path}", json=json, headers=headers, follow_redirects=False
        )

    def _verify_collection_dims(self, resp: httpx.Response, dims: int) -> None:
        resp.raise_for_status()
        existing_dims = _dense_size(_response_dict(resp, "result"))
        if existing_dims != dims:
            raise ValueError(
                f"Qdrant collection {self._collection!r} has {existing_dims!r}d vectors, "
                f"expected {dims}d; switch collection name or recreate the collection"
            )

    async def _create_collection(self, dims: int) -> None:
        spec: dict[str, object] = {
            "vectors": {"dense": {"size": dims, "distance": "Cosine", "on_disk": False}},
            "hnsw_config": {"m": 16, "ef_construct": 128, "full_scan_threshold": 10_000},
            "quantization_config": {
                "scalar": {"type": "int8", "quantile": 0.99, "always_ram": True}
            },
        }
        resp = await self._request("PUT", self._col_path, json=spec)
        if resp.status_code == 409:
            self._verify_collection_dims(await self._request("GET", self._col_path), dims)
        elif resp.status_code not in (200, 201):
            resp.raise_for_status()
        for field_name, field_schema in _PAYLOAD_INDEXES:
            idx = await self._request(
                "PUT",
                f"{self._col_path}/index?wait=true",
                json={"field_name": field_name, "field_schema": field_schema},
            )
            if idx.status_code not in (200, 202, 409):
                idx.raise_for_status()

    async def _delete_by_filter(self, flt: dict[str, object]) -> bool:
        resp = await self._request(
            "POST", f"{self._col_path}/points/delete?wait=true", json={"filter": flt}
        )
        if resp.status_code == 404:
            return False
        resp.raise_for_status()
        return True

    async def ensure_ready(self, *, dimensions: int) -> None:
        """Ensure the collection and payload indexes exist and match ``dimensions``."""
        self._require_open()
        dims = _sv._require_int(
            dimensions, "dimensions", minimum=1, maximum=_sv.MAX_VECTOR_DIMENSIONS
        )
        if self._dimensions == dims:
            return
        async with self._ready_lock:
            if self._dimensions == dims:
                return
            info = await self._request("GET", self._col_path)
            if info.status_code == 404:
                await self._create_collection(dims)
            else:
                self._verify_collection_dims(info, dims)
            self._dimensions = dims

    async def upsert_pointer(
        self, pointer: cm.SemanticPointer, *, dense_vector: Sequence[float]
    ) -> bool:
        """Upsert a pointers-only Qdrant point with ``wait=true`` durability."""
        self._require_open()
        point_id, payload = _pointer_payload(pointer)
        vec = list(_sv._normalize_f32(dense_vector, expected_dim=self._dimensions))
        await self.ensure_ready(dimensions=len(vec))
        point: dict[str, object] = {"id": point_id, "vector": {"dense": vec}, "payload": payload}
        resp = await self._request(
            "PUT", f"{self._col_path}/points?wait=true", json={"points": [point]}
        )
        resp.raise_for_status()
        return True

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
    ) -> list[cm.SemanticMatch]:
        """Run a filtered Qdrant Universal Query with strict fail-safe result parsing."""
        self._require_open()
        unique_scopes = _sv._unique_strings(scopes, "scopes")
        if len(unique_scopes) > _sv._MAX_SCOPE_FILTERS:
            raise ValueError(f"scopes must contain at most {_sv._MAX_SCOPE_FILTERS} unique entries")
        flt = _qdrant_query_filter(unique_scopes, context_hash, embedding_fingerprint, now_epoch)
        top_k = _sv._require_int(limit, "limit", minimum=1)
        threshold = _sv._finite_float(min_score, "min_score")
        vec = list(_sv._normalize_f32(dense_vector, expected_dim=self._dimensions))
        if not unique_scopes:
            return []
        await self.ensure_ready(dimensions=len(vec))
        body: dict[str, object] = {
            "query": vec,
            "using": "dense",
            "filter": flt,
            "limit": top_k,
            "score_threshold": threshold,
            "params": {"hnsw_ef": _HNSW_EF_QUERY},
            "with_payload": True,
        }
        resp = await self._request("POST", f"{self._col_path}/points/query", json=body)
        resp.raise_for_status()
        return _parse_query_matches(resp, min_score=threshold, limit=top_k)

    async def delete_by_keys(self, exact_keys: Sequence[str]) -> int:
        """Delete Qdrant points matching ``exact_keys`` in bounded filter chunks."""
        self._require_open()
        keys = _sv._unique_strings(exact_keys, "exact_keys")
        if not keys:
            return 0
        removed = 0
        for start in range(0, len(keys), _sv._DELETE_CHUNK_SIZE):
            chunk = keys[start : start + _sv._DELETE_CHUNK_SIZE]
            if not await self._delete_by_filter(
                {"must": [{"key": "exact_key", "match": {"any": chunk}}]}
            ):
                return removed
            removed += len(chunk)
        return removed

    async def delete_if_version(self, *, entry_id: str, expected_entry_version: int) -> bool:
        """Delete ``entry_id`` only when Qdrant's stored ``entry_version`` matches (TLA-06)."""
        self._require_open()
        point_id = qdrant_point_id(entry_id)
        ver = _sv._require_int(expected_entry_version, "expected_entry_version", minimum=1)
        return await self._delete_by_filter(
            {"must": [{"has_id": [point_id]}, {"key": "entry_version", "match": {"value": ver}}]}
        )

    async def health_check(self) -> tuple[bool, str]:
        """Check Qdrant readiness and collection access; fail open without leaking secrets."""
        if self._closed or self._client.is_closed:
            return False, "Qdrant store is closed"
        try:
            ready = await self._request("GET", "/readyz")
            if ready.status_code != 200:
                return False, f"Qdrant readiness check failed (HTTP {ready.status_code})"
            col = await self._request("GET", self._col_path)
        except (httpx.HTTPError, OSError, RuntimeError) as exc:
            return False, f"Qdrant unavailable ({type(exc).__name__})"
        return _format_collection_health(self._collection, col)

    async def aclose(self) -> None:
        """Close the HTTP client only when owned by this store; idempotent."""
        if self._owns_client and not self._closed:
            self._closed = True
            await self._client.aclose()


__all__ = ["DEFAULT_QDRANT_COLLECTION", "QdrantVectorCacheStore", "qdrant_point_id"]
