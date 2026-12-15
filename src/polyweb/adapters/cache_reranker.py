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

MAX_TEXT_CHARS: Final[int] = 8_192
MAX_DOCUMENTS: Final[int] = 128
_MAX_MODEL_CHARS: Final[int] = 256
_SCORE_EPSILON: Final[float] = 1e-6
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


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 0x20 or 0x7F <= ord(ch) <= 0x9F or ch in "\u2028\u2029" for ch in value)


def _is_blank_plain_str(value: object) -> bool:
    return isinstance(value, str) and not _has_control_chars(value) and not value.strip()


def _validate_model(model: object) -> str | None:
    if model is None:
        return None
    if not isinstance(model, str):
        raise TypeError("model must be a string or None")
    if _has_control_chars(model):
        raise ValueError("model must not contain control characters")
    cleaned = model.strip()
    if not cleaned:
        raise ValueError("model must be a non-empty string")
    if len(cleaned) > _MAX_MODEL_CHARS:
        raise ValueError(f"model must be at most {_MAX_MODEL_CHARS} characters")
    return cleaned


def _validate_text(value: object, name: str = "query") -> str:
    if not isinstance(value, str):
        raise TypeError(f"{name} must be a string")
    if not value.strip():
        raise ValueError(f"{name} must be a non-empty string")
    if len(value) > MAX_TEXT_CHARS:
        raise ValueError(f"{name} must be at most {MAX_TEXT_CHARS} characters")
    return value


def _validate_documents(documents: Sequence[str]) -> list[str]:
    if isinstance(documents, _NON_DOCUMENT_SEQUENCE_TYPES) or not isinstance(documents, Sequence):
        raise TypeError("documents must be a sequence of strings")
    if len(documents) > MAX_DOCUMENTS:
        raise ValueError(f"documents must contain at most {MAX_DOCUMENTS} items")
    return [_validate_text(item, "documents element") for item in documents]


def _validate_score(raw: object) -> float:
    if isinstance(raw, bool) or not isinstance(raw, numbers.Real):
        raise ValueError("rerank score must be a finite real number")
    try:
        value = float(raw)
    except OverflowError as exc:
        raise ValueError("rerank score must be finite") from exc
    if not math.isfinite(value):
        raise ValueError("rerank score must be finite")
    if not (-_SCORE_EPSILON <= value <= 1.0 + _SCORE_EPSILON):
        raise ValueError("rerank score must be within [0.0, 1.0]")
    return 0.0 + min(1.0, max(0.0, value))


_OPENAI_SCORE_KEYS: Final[tuple[str, ...]] = ("relevance_score", "relevanceScore", "score")


def _resolve_backend(path: str, backend: RerankBackendKind | None) -> RerankBackendKind:
    if backend is None:
        if path.endswith(("/v2/rerank", "/v2")):
            return RerankBackendKind.COHERE_V2
        if path.endswith(("/v1/rerank", "/v1")):
            return RerankBackendKind.OPENAI_COMPAT
        return RerankBackendKind.TEI
    if not isinstance(backend, RerankBackendKind):
        raise TypeError("backend must be a RerankBackendKind or None")
    if backend is RerankBackendKind.NONE:
        raise ValueError("backend must be 'tei', 'cohere_v2', or 'openai_compat'")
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
    if resolved is RerankBackendKind.OPENAI_COMPAT and not path.endswith("/v1"):
        return resolved, f"{origin}{path}/v1/rerank"
    return resolved, f"{origin}{path}/rerank"


def _require_json_body(resp: httpx.Response) -> object:
    if 300 <= resp.status_code < 400:
        raise httpx.HTTPStatusError(
            f"Reranker endpoint redirect blocked (HTTP {resp.status_code})",
            request=resp.request,
            response=resp,
        )
    if not resp.is_success:
        raise httpx.HTTPStatusError(
            f"Reranker endpoint error (HTTP {resp.status_code})",
            request=resp.request,
            response=resp,
        )
    try:
        return resp.json()
    except ValueError as exc:
        raise ValueError("reranker server returned invalid JSON") from exc


def _extract_indexed_score(
    item: object, *, count: int, score_keys: tuple[str, ...]
) -> tuple[int, float]:
    if not isinstance(item, Mapping):
        raise ValueError("reranker response item must be a JSON object")
    idx = item.get("index")
    if isinstance(idx, bool) or not isinstance(idx, int) or not (0 <= idx < count):
        raise ValueError(f"reranker item index must be an integer in 0..{count - 1}")
    for key in score_keys:
        if key in item and item[key] is not None:
            return idx, _validate_score(item[key])
    raise ValueError(f"reranker item missing required field {score_keys[0]!r}")


def _parse_indexed_scores(
    items: list[object], *, count: int, score_keys: tuple[str, ...]
) -> list[float]:
    if len(items) != count:
        raise ValueError(f"reranker response must contain exactly {count} items")
    slots: dict[int, float] = {}
    for item in items:
        idx, score = _extract_indexed_score(item, count=count, score_keys=score_keys)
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
        return _parse_indexed_scores(items, count=count, score_keys=("relevance_score",))
    if backend is RerankBackendKind.OPENAI_COMPAT:
        if not isinstance(body, Mapping):
            raise ValueError("OpenAI-compatible rerank response must be a JSON object")
        items = body["results"] if body.get("results") is not None else body.get("data")
        if not isinstance(items, list):
            raise ValueError("OpenAI-compatible rerank response must contain a results/data list")
        return _parse_indexed_scores(items, count=count, score_keys=_OPENAI_SCORE_KEYS)
    if not isinstance(body, list):
        raise ValueError("TEI rerank response must be a JSON array")
    return _parse_indexed_scores(body, count=count, score_keys=("score",))


class HttpRerankerAdapter:
    """Pure-``httpx`` cross-encoder reranker supporting TEI, Cohere v2, and OpenAI-compat APIs."""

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
        self._model = _validate_model(model)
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
        if self._backend in (RerankBackendKind.COHERE_V2, RerankBackendKind.OPENAI_COMPAT):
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
        _validate_text(query, "query")
        docs = _validate_documents(documents)
        if not docs:
            return []
        resp = await self._post_json(self._build_payload(query, docs))
        body = _require_json_body(resp)
        return _parse_response(body, backend=self._backend, count=len(docs))

    async def score_equivalence(self, incoming_query: str, cached_query: str) -> float:
        """Compute symmetric equivalence ``min(s(q1, q2), s(q2, q1))`` in parallel."""
        self._ensure_open()
        incoming = _validate_text(incoming_query, "incoming_query")
        cached = _validate_text(cached_query, "cached_query")
        if incoming == cached:
            return (await self.rerank(incoming, [cached]))[0]
        fwd, rev = await asyncio.gather(
            self.rerank(incoming, [cached]),
            self.rerank(cached, [incoming]),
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
    if backend is RerankBackendKind.NONE or base_url is None or _is_blank_plain_str(base_url):
        return None
    return HttpRerankerAdapter(
        base_url,
        backend=backend,
        model=None if _is_blank_plain_str(model) else model,
        api_key=api_key,
        timeout_seconds=timeout_seconds,
        allow_private_endpoints=allow_private_endpoints,
        client=client,
    )


__all__ = [
    "MAX_DOCUMENTS",
    "MAX_TEXT_CHARS",
    "HttpRerankerAdapter",
    "RerankerAdapter",
    "build_reranker_adapter",
]
