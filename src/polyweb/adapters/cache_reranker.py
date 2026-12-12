"""Pluggable async HTTP reranker adapters for Polyweb's L2 semantic cache.

Provides :class:`RerankerAdapter` and :class:`HttpRerankerAdapter` supporting
Hugging Face TEI ``/rerank`` and Cohere v2 ``/v2/rerank`` cross-encoder APIs
over pure ``httpx`` with SEC-13 URL checks, borrowed-client request isolation,
strict input/response validation, and symmetric ``min(forward, reverse)``
equivalence scoring to prevent asymmetric entailment false hits.
"""

from __future__ import annotations

import asyncio
import math
import numbers
from collections.abc import Mapping, Sequence, Set
from typing import Final, Protocol, runtime_checkable
from urllib.parse import urlsplit

import httpx

from polyweb.adapters.cache_embedding import (
    build_cache_json_headers,
    resolve_cache_http_client,
    validate_cache_api_key,
    validate_cache_base_url,
)
from polyweb.models.cache import RerankBackendKind

_NON_DOCUMENT_SEQUENCE_TYPES: Final = (str, bytes, bytearray, memoryview, Mapping, Set)
_HEALTH_PROBE_QUERY: Final[str] = "what is reciprocal rank fusion"
_HEALTH_PROBE_DOCS: Final[tuple[str, str]] = (
    "reciprocal rank fusion explanation",
    "weather forecast paris",
)


class _AdapterClosedError(RuntimeError):
    """Internal RuntimeError subtype raised on post-close reranker calls."""


@runtime_checkable
class RerankerAdapter(Protocol):
    """Provider-neutral async cross-encoder reranker and equivalence verifier."""

    @property
    def model(self) -> str | None: ...
    async def rerank(self, query: str, documents: Sequence[str]) -> list[float]: ...
    async def score_equivalence(self, incoming_query: str, cached_query: str) -> float: ...
    async def health_check(self) -> tuple[bool, str]: ...
    async def aclose(self) -> None: ...


def _validate_query(value: object, name: str = "query") -> str:
    if not isinstance(value, str):
        raise TypeError(f"{name} must be a string")
    if not value.strip():
        raise ValueError(f"{name} must be a non-empty string")
    return value


def _validate_documents(documents: Sequence[str]) -> list[str]:
    if isinstance(documents, _NON_DOCUMENT_SEQUENCE_TYPES) or not isinstance(documents, Sequence):
        raise TypeError("documents must be a sequence of strings")
    if not all(isinstance(item, str) for item in documents):
        raise TypeError("documents elements must be strings")
    return list(documents)


def _validate_score(raw: object) -> float:
    if isinstance(raw, bool) or not isinstance(raw, numbers.Real):
        raise ValueError("rerank score must be a finite real number")
    try:
        value = float(raw)
    except OverflowError as exc:
        raise ValueError("rerank score must be finite") from exc
    if not math.isfinite(value):
        raise ValueError("rerank score must be finite")
    if value <= 0.0:
        return 0.0
    if value >= 1.0:
        return 1.0
    return value


def _resolve_backend(path: str, backend: RerankBackendKind | None) -> RerankBackendKind:
    if backend is None:
        return (
            RerankBackendKind.COHERE_V2
            if path.endswith(("/v2/rerank", "/v2"))
            else RerankBackendKind.TEI
        )
    if not isinstance(backend, RerankBackendKind):
        raise TypeError("backend must be a RerankBackendKind or None")
    if backend is RerankBackendKind.NONE:
        raise ValueError("backend must be 'tei' or 'cohere_v2'")
    return backend


def _resolve_rerank_url(
    base_url: str, backend: RerankBackendKind | None
) -> tuple[RerankBackendKind, str]:
    """Resolve backend kind and endpoint URL while preserving custom base path prefixes."""
    parsed = urlsplit(base_url)
    origin, path = f"{parsed.scheme}://{parsed.netloc}", parsed.path.rstrip("/")
    resolved = _resolve_backend(path, backend)
    if path.endswith("/rerank"):
        return resolved, f"{origin}{path}"
    if resolved is RerankBackendKind.COHERE_V2 and not path.endswith("/v2"):
        return resolved, f"{origin}{path}/v2/rerank"
    return resolved, f"{origin}{path}/rerank"


def _require_json_body(resp: httpx.Response) -> object:
    resp.raise_for_status()
    try:
        return resp.json()
    except ValueError as exc:
        raise ValueError("reranker server returned invalid JSON") from exc


def _extract_indexed_score(item: object, *, count: int, score_key: str) -> tuple[int, float]:
    if not isinstance(item, Mapping):
        raise ValueError("reranker response item must be a JSON object")
    idx = item.get("index")
    if isinstance(idx, bool) or not isinstance(idx, int) or not (0 <= idx < count):
        raise ValueError(f"reranker item index must be an integer in 0..{count - 1}")
    if score_key not in item:
        raise ValueError(f"reranker item missing required field {score_key!r}")
    return idx, _validate_score(item[score_key])


def _parse_indexed_scores(items: list[object], *, count: int, score_key: str) -> list[float]:
    if len(items) != count:
        raise ValueError(f"reranker response must contain exactly {count} items")
    slots: dict[int, float] = {}
    for item in items:
        idx, score = _extract_indexed_score(item, count=count, score_key=score_key)
        if idx in slots:
            raise ValueError(f"reranker response contains duplicate index {idx}")
        slots[idx] = score
    return [slots[i] for i in range(count)]


def _parse_response(body: object, *, backend: RerankBackendKind, count: int) -> list[float]:
    if backend is RerankBackendKind.COHERE_V2:
        if not isinstance(body, Mapping):
            raise ValueError("Cohere rerank response must be a JSON object")
        items = body.get("results")
        if not isinstance(items, list):
            raise ValueError("Cohere rerank response must contain a results list")
        return _parse_indexed_scores(items, count=count, score_key="relevance_score")
    if not isinstance(body, list):
        raise ValueError("TEI rerank response must be a JSON array")
    return _parse_indexed_scores(body, count=count, score_key="score")


class HttpRerankerAdapter:
    """Pure-``httpx`` cross-encoder reranker supporting TEI and Cohere v2 APIs."""

    def __init__(
        self,
        base_url: str,
        *,
        backend: RerankBackendKind | None = None,
        model: str | None = None,
        api_key: str | None = None,
        timeout_seconds: float = 5.0,
        allow_private_endpoints: bool = True,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._base_url = validate_cache_base_url(base_url, allow_private=allow_private_endpoints)
        self._backend, self._url = _resolve_rerank_url(self._base_url, backend)
        self._model = None if model is None else _validate_query(model, "model").strip()
        self._api_key = validate_cache_api_key(api_key)
        self._client, self._owns_client, self._timeout = resolve_cache_http_client(
            timeout_seconds, client
        )
        self._closed = False

    def __repr__(self) -> str:
        return (
            f"{type(self).__name__}(backend={self._backend.value!r}, "
            f"base_url={self._base_url!r}, model={self._model!r}, "
            f"has_api_key={self._api_key is not None})"
        )

    @property
    def base_url(self) -> str:
        return self._base_url

    @property
    def endpoint_url(self) -> str:
        return self._url

    @property
    def backend(self) -> RerankBackendKind:
        return self._backend

    @property
    def model(self) -> str | None:
        return self._model

    def _ensure_open(self) -> None:
        if self._closed or self._client.is_closed:
            raise _AdapterClosedError("HttpRerankerAdapter is closed")

    def _build_payload(self, query: str, documents: list[str]) -> dict[str, object]:
        if self._backend is RerankBackendKind.COHERE_V2:
            payload: dict[str, object] = {
                "query": query,
                "documents": documents,
                "top_n": len(documents),
            }
            if self._model is not None:
                payload["model"] = self._model
            return payload
        return {"query": query, "texts": documents, "truncate": True, "raw_scores": False}

    async def _post_json(self, payload: dict[str, object]) -> httpx.Response:
        headers = build_cache_json_headers(self._api_key)
        request = httpx.Request(
            "POST",
            self._url,
            json=payload,
            headers=headers,
            extensions={"timeout": self._timeout.as_dict()},
        )
        return await self._client.send(request, auth=None, follow_redirects=False)

    async def rerank(self, query: str, documents: Sequence[str]) -> list[float]:
        """Score ``documents`` against ``query`` and return scores in input order."""
        self._ensure_open()
        _validate_query(query, "query")
        docs = _validate_documents(documents)
        if not docs:
            return []
        resp = await self._post_json(self._build_payload(query, docs))
        body = _require_json_body(resp)
        return _parse_response(body, backend=self._backend, count=len(docs))

    async def score_equivalence(self, incoming_query: str, cached_query: str) -> float:
        """Compute symmetric equivalence ``min(s(q1, q2), s(q2, q1))`` in parallel."""
        self._ensure_open()
        _validate_query(incoming_query, "incoming_query")
        _validate_query(cached_query, "cached_query")
        fwd, rev = await asyncio.gather(
            self.rerank(incoming_query, [cached_query]),
            self.rerank(cached_query, [incoming_query]),
        )
        return min(fwd[0], rev[0])

    async def health_check(self) -> tuple[bool, str]:
        """Probe the reranker endpoint; fail open without leaking credentials or paths."""
        try:
            scores = await self.rerank(_HEALTH_PROBE_QUERY, _HEALTH_PROBE_DOCS)
        except _AdapterClosedError:
            return False, "adapter closed"
        except httpx.HTTPStatusError as exc:
            return False, f"Reranker endpoint error (HTTP {exc.response.status_code})"
        except (httpx.HTTPError, OSError, ValueError, RuntimeError) as exc:
            return False, f"Reranker endpoint unavailable ({type(exc).__name__})"
        label = self._model or "default"
        return (
            True,
            f"Reranker adapter ready (backend={self._backend.value}, model={label}, "
            f"match={scores[0]:.3f}, unrelated={scores[1]:.3f})",
        )

    async def aclose(self) -> None:
        """Mark closed and release the HTTP client only when owned; idempotent."""
        if not self._closed:
            self._closed = True
            if self._owns_client:
                await self._client.aclose()


def build_reranker_adapter(
    *,
    backend: RerankBackendKind,
    base_url: str | None,
    model: str | None = None,
    api_key: str | None = None,
    timeout_seconds: float = 5.0,
    allow_private_endpoints: bool = True,
    client: httpx.AsyncClient | None = None,
) -> RerankerAdapter | None:
    """Construct an HTTP reranker adapter from cache policy settings, or ``None`` if disabled."""
    if not isinstance(backend, RerankBackendKind):
        raise TypeError("backend must be a RerankBackendKind")
    if backend is RerankBackendKind.NONE:
        return None
    if base_url is None or (isinstance(base_url, str) and not base_url.strip()):
        return None
    return HttpRerankerAdapter(
        base_url,
        backend=backend,
        model=model,
        api_key=api_key,
        timeout_seconds=timeout_seconds,
        allow_private_endpoints=allow_private_endpoints,
        client=client,
    )


__all__ = ["HttpRerankerAdapter", "RerankerAdapter", "build_reranker_adapter"]
