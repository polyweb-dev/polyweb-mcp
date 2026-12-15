"""Pluggable async embedding adapters for Polyweb's L2 semantic cache.

Provides :class:`OpenAICompatibleEmbeddingAdapter` (OpenAI ``/v1/embeddings`` and
TEI ``/embed`` over pure ``httpx`` with SEC-13 URL checks and ``follow_redirects=False``)
and :class:`FastEmbedAdapter` (local ONNX CPU embeddings offloaded via ``asyncio.to_thread``
so the event loop never blocks on ``threading.Lock``, fixing ARCH-06).
"""

from __future__ import annotations

import asyncio
import hashlib
import importlib
import math
import numbers
import threading
from collections.abc import Callable, Iterable, Mapping, Sequence, Set
from typing import Final, Protocol, runtime_checkable
from urllib.parse import urlsplit

import httpx

from polyweb.models.cache import EmbeddingBackendKind, validate_cache_endpoint_url

DEFAULT_FASTEMBED_MODEL: Final[str] = "BAAI/bge-small-en-v1.5"
MAX_EMBEDDING_DIMENSIONS: Final[int] = 16_384
_NORM_SQ_EPSILON: Final[float] = 1e-24
_HEALTH_PROBE_TEXT: Final[str] = "polyweb cache health probe"
_NON_SEQUENCE_TEXT_TYPES: Final = (str, bytes, bytearray, memoryview)
_NON_VECTOR_TYPES: Final = (*_NON_SEQUENCE_TEXT_TYPES, Mapping, Set)


class _AdapterClosedError(RuntimeError):
    """Internal RuntimeError subtype raised on post-close embed() calls."""


@runtime_checkable
class EmbeddingAdapter(Protocol):
    """Provider-neutral async text embedding adapter contract for L2 semantic cache."""

    @property
    def fingerprint(self) -> str: ...
    @property
    def dimensions(self) -> int | None: ...
    async def embed(self, texts: Sequence[str]) -> list[list[float]]: ...
    async def embed_one(self, text: str) -> list[float]: ...
    async def health_check(self) -> tuple[bool, str]: ...
    async def aclose(self) -> None: ...


@runtime_checkable
class _FastEmbedModel(Protocol):
    def embed(self, documents: Sequence[str]) -> Iterable[Sequence[object]]: ...


def _require_nonempty_str(value: object, name: str) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{name} must be a string")
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"{name} must be a non-empty string")
    return cleaned


def _validate_optional_dimensions(dimensions: object) -> int | None:
    if dimensions is None:
        return None
    if isinstance(dimensions, bool) or not isinstance(dimensions, int):
        raise TypeError("dimensions must be an integer or None")
    if not (1 <= dimensions <= MAX_EMBEDDING_DIMENSIONS):
        raise ValueError(f"dimensions must be between 1 and {MAX_EMBEDDING_DIMENSIONS}")
    return dimensions


def _to_finite_float(
    value: object, *, label: str, type_error: type[Exception] = TypeError
) -> float:
    if isinstance(value, bool) or not isinstance(value, numbers.Real):
        raise type_error(f"{label} must be a finite real number")
    try:
        num = float(value)
    except OverflowError as exc:
        raise ValueError(f"{label} must be finite") from exc
    if not math.isfinite(num):
        raise ValueError(f"{label} must be finite")
    return num


def validate_cache_api_key(api_key: str | None) -> str | None:
    """Validate an optional cache service API key against header injection."""
    if api_key is None:
        return None
    if not isinstance(api_key, str):
        raise TypeError("api_key must be a string or None")
    if any(ord(ch) < 0x20 or ord(ch) >= 0x7F for ch in api_key):
        raise ValueError("api_key must contain only printable ASCII characters")
    cleaned = api_key.strip()
    if any(ch.isspace() for ch in cleaned):
        raise ValueError("api_key must not contain internal whitespace")
    return cleaned or None


def validate_cache_timeout(timeout_seconds: float) -> float:
    """Validate a finite positive timeout in seconds."""
    timeout = _to_finite_float(timeout_seconds, label="timeout_seconds")
    if timeout <= 0.0:
        raise ValueError("timeout_seconds must be positive")
    return timeout


def validate_cache_base_url(base_url: str, *, allow_private: bool = True) -> str:
    """Validate a non-empty cache service base URL via SEC-13 endpoint checks."""
    if not isinstance(allow_private, bool):
        raise TypeError("allow_private must be a bool")
    if not isinstance(base_url, str):
        raise TypeError("base_url must be a string")
    validated = validate_cache_endpoint_url(base_url, allow_private=allow_private)
    if validated is None:
        raise ValueError("base_url must be a non-empty http or https URL")
    return validated


def build_cache_json_headers(api_key: str | None) -> dict[str, str]:
    """Build JSON request headers with optional Bearer authorization."""
    cleaned = validate_cache_api_key(api_key)
    headers = {"Content-Type": "application/json"}
    if cleaned is not None:
        headers["Authorization"] = f"Bearer {cleaned}"
    return headers


def resolve_cache_http_client(
    timeout_seconds: float, client: httpx.AsyncClient | None
) -> tuple[httpx.AsyncClient, bool, httpx.Timeout]:
    """Validate timeout and return ``(client, owns_client, timeout)`` with redirects disabled."""
    timeout = httpx.Timeout(validate_cache_timeout(timeout_seconds))
    if client is not None:
        if not isinstance(client, httpx.AsyncClient):
            raise TypeError("client must be an httpx.AsyncClient")
        return client, False, timeout
    limits = httpx.Limits(max_connections=32, max_keepalive_connections=16)
    return httpx.AsyncClient(timeout=timeout, follow_redirects=False, limits=limits), True, timeout


def compute_embedding_fingerprint(model_id: str, *, dimensions: int | None = None) -> str:
    """Return a deterministic 16-char cosine vector-space fingerprint."""
    cleaned = _require_nonempty_str(model_id, "model_id")
    dims = _validate_optional_dimensions(dimensions)
    dim_part = "auto" if dims is None else dims
    return hashlib.sha256(f"{cleaned}|{dim_part}|v1|cosine".encode()).hexdigest()[:16]


def _normalize_checked_vector(
    values: list[float], norm_sq: float, expected_dimensions: int | None
) -> list[float]:
    if not values:
        raise ValueError("embedding vector must not be empty")
    if expected_dimensions is not None and len(values) != expected_dimensions:
        raise ValueError(f"embedding vector has {len(values)} dims, expected {expected_dimensions}")
    if not math.isfinite(norm_sq) or norm_sq <= _NORM_SQ_EPSILON:
        raise ValueError("embedding vector must have a finite non-zero norm")
    inv = 1.0 / math.sqrt(norm_sq)
    return [val * inv for val in values]


def validate_embedding_vector(
    raw: object, *, expected_dimensions: int | None = None
) -> list[float]:
    """Validate one embedding vector in a single pass and L2-normalize to unit length."""
    expected = _validate_optional_dimensions(expected_dimensions)
    if isinstance(raw, _NON_VECTOR_TYPES) or not isinstance(raw, Iterable):
        raise ValueError("embedding vector must be an iterable of finite real numbers")
    values: list[float] = []
    norm_sq = 0.0
    for item in raw:
        val = _to_finite_float(item, label="embedding vector element", type_error=ValueError)
        values.append(val)
        if len(values) > MAX_EMBEDDING_DIMENSIONS:
            raise ValueError(f"embedding vector exceeds {MAX_EMBEDDING_DIMENSIONS} dimensions")
        norm_sq += val * val
    return _normalize_checked_vector(values, norm_sq, expected)


def _validate_texts(texts: Sequence[str]) -> list[str]:
    if isinstance(texts, _NON_SEQUENCE_TEXT_TYPES) or not isinstance(texts, Sequence):
        raise TypeError("texts must be a sequence of strings, not str or bytes")
    if not all(isinstance(item, str) for item in texts):
        raise TypeError("texts elements must be strings")
    return list(texts)


def _validate_vector_batch(
    raw_vectors: Sequence[object], *, count: int, expected_dim: int | None
) -> list[list[float]]:
    if len(raw_vectors) != count:
        raise ValueError(f"embedding backend returned {len(raw_vectors)} vectors for {count}")
    dim = expected_dim
    vectors: list[list[float]] = []
    for raw in raw_vectors:
        vectors.append(vec := validate_embedding_vector(raw, expected_dimensions=dim))
        dim = len(vec)
    return vectors


def _validate_http_backend(backend: object) -> EmbeddingBackendKind | None:
    if backend is None:
        return None
    if not isinstance(backend, EmbeddingBackendKind):
        raise TypeError("backend must be an EmbeddingBackendKind or None")
    if backend not in (EmbeddingBackendKind.OPENAI_COMPAT, EmbeddingBackendKind.TEI):
        raise ValueError("backend must be 'openai_compat' or 'tei'")
    return backend


def _embedding_urls(base_url: str) -> tuple[str, str, bool]:
    """Derive ``(openai_url, tei_url, prefer_tei)`` while preserving base path prefixes."""
    parsed = urlsplit(base_url)
    origin, path = f"{parsed.scheme}://{parsed.netloc}", parsed.path.rstrip("/")
    if path.endswith("/embed"):
        return f"{origin}{path.removesuffix('/embed')}/v1/embeddings", f"{origin}{path}", True
    for suffix in ("/v1/embeddings", "/embeddings"):
        if path.endswith(suffix):
            return f"{origin}{path}", f"{origin}{path.removesuffix(suffix)}/embed", False
    if path.endswith("/v1"):
        return f"{origin}{path}/embeddings", f"{origin}{path.removesuffix('/v1')}/embed", False
    return f"{origin}{path}/v1/embeddings", f"{origin}{path}/embed", False


def _require_json_body(resp: httpx.Response) -> object:
    resp.raise_for_status()
    try:
        return resp.json()
    except ValueError as exc:
        raise ValueError("embedding server returned invalid JSON") from exc


def _extract_openai_item(item: object, count: int) -> tuple[int, object]:
    if not isinstance(item, Mapping):
        raise ValueError("embedding data item must be a JSON object")
    idx = item.get("index")
    if isinstance(idx, bool) or not isinstance(idx, int) or not (0 <= idx < count):
        raise ValueError(f"embedding item index must be an integer in 0..{count - 1}")
    return idx, item.get("embedding")


def _parse_openai_response(
    body: object, *, count: int, expected_dim: int | None
) -> list[list[float]]:
    if not isinstance(body, Mapping):
        raise ValueError("embedding response must be a JSON object")
    data = body.get("data")
    if not isinstance(data, list) or len(data) != count:
        raise ValueError(f"embedding response must contain exactly {count} data items")
    slots: dict[int, object] = {}
    for item in data:
        idx, raw_vec = _extract_openai_item(item, count)
        if idx in slots:
            raise ValueError(f"embedding response contains duplicate index {idx}")
        slots[idx] = raw_vec
    ordered = [slots[i] for i in range(count)]
    return _validate_vector_batch(ordered, count=count, expected_dim=expected_dim)


class OpenAICompatibleEmbeddingAdapter:
    """Pure-``httpx`` embedding adapter supporting OpenAI ``/v1/embeddings`` and TEI ``/embed``."""

    def __init__(
        self,
        base_url: str,
        *,
        model: str | None = None,
        api_key: str | None = None,
        dimensions: int | None = None,
        backend: EmbeddingBackendKind | None = None,
        strict_dimensions: bool = True,
        timeout_seconds: float = 5.0,
        allow_private: bool = True,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        if not isinstance(strict_dimensions, bool):
            raise TypeError("strict_dimensions must be a bool")
        self._backend = _validate_http_backend(backend)
        self._base_url = validate_cache_base_url(base_url, allow_private=allow_private)
        self._openai_url, self._tei_url, prefer_tei = _embedding_urls(self._base_url)
        if self._backend is EmbeddingBackendKind.OPENAI_COMPAT:
            prefer_tei = False
        elif self._backend is EmbeddingBackendKind.TEI and not urlsplit(self._base_url).path.rstrip(
            "/"
        ).endswith(("/v1/embeddings", "/embeddings")):
            prefer_tei = True
        self._prefer_tei = prefer_tei
        self._model = None if model is None else _require_nonempty_str(model, "model")
        self._api_key = validate_cache_api_key(api_key)
        self._configured_dimensions = _validate_optional_dimensions(dimensions)
        self._strict_dimensions = strict_dimensions
        self._dimensions: int | None = self._configured_dimensions if strict_dimensions else None
        self._client, self._owns_client, self._timeout = resolve_cache_http_client(
            timeout_seconds, client
        )
        self._closed = False

    def __repr__(self) -> str:
        return (
            f"{type(self).__name__}(base_url={self._base_url!r}, model={self._model!r}, "
            f"dimensions={self._dimensions!r}, has_api_key={self._api_key is not None})"
        )

    @property
    def base_url(self) -> str:
        return self._base_url

    @property
    def model(self) -> str | None:
        return self._model

    @property
    def backend(self) -> EmbeddingBackendKind | None:
        return self._backend

    @property
    def dimensions(self) -> int | None:
        return self._dimensions

    @property
    def fingerprint(self) -> str:
        return compute_embedding_fingerprint(self._model or "default", dimensions=self._dimensions)

    def _expected_dimensions(self) -> int | None:
        return self._dimensions if self._strict_dimensions else None

    async def _post_json(self, url: str, payload: dict[str, object]) -> httpx.Response:
        headers = build_cache_json_headers(self._api_key)
        request = httpx.Request(
            "POST",
            url,
            json=payload,
            headers=headers,
            extensions={"timeout": self._timeout.as_dict()},
        )
        return await self._client.send(request, auth=None, follow_redirects=False)

    async def _embed_tei(self, texts: list[str]) -> list[list[float]]:
        payload: dict[str, object] = {"inputs": texts, "normalize": True, "truncate": True}
        body = _require_json_body(await self._post_json(self._tei_url, payload))
        if not isinstance(body, list):
            raise ValueError("TEI embedding response must be a JSON array")
        return _validate_vector_batch(
            body, count=len(texts), expected_dim=self._expected_dimensions()
        )

    async def _fetch_vectors(self, texts: list[str]) -> list[list[float]]:
        if self._prefer_tei:
            return await self._embed_tei(texts)
        payload: dict[str, object] = {"input": texts}
        if self._model is not None:
            payload["model"] = self._model
        if self._configured_dimensions is not None:
            payload["dimensions"] = self._configured_dimensions
        resp = await self._post_json(self._openai_url, payload)
        if resp.status_code == 404 and self._backend is not EmbeddingBackendKind.OPENAI_COMPAT:
            vectors = await self._embed_tei(texts)
            self._prefer_tei = True
            return vectors
        body = _require_json_body(resp)
        return _parse_openai_response(
            body, count=len(texts), expected_dim=self._expected_dimensions()
        )

    async def embed(self, texts: Sequence[str]) -> list[list[float]]:
        """Embed a batch of texts into validated unit-L2 float vectors."""
        if self._closed or self._client.is_closed:
            raise _AdapterClosedError("OpenAICompatibleEmbeddingAdapter is closed")
        items = _validate_texts(texts)
        if not items:
            return []
        vectors = await self._fetch_vectors(items)
        self._dimensions = len(vectors[0])
        return vectors

    async def embed_one(self, text: str) -> list[float]:
        """Embed a single string into a validated unit-L2 float vector."""
        return (await self.embed([text]))[0]

    async def health_check(self) -> tuple[bool, str]:
        """Probe the embedding endpoint; fail open without leaking credentials."""
        try:
            vectors = await self.embed([_HEALTH_PROBE_TEXT])
        except _AdapterClosedError:
            return False, "adapter closed"
        except httpx.HTTPStatusError as exc:
            return False, f"Embedding endpoint error (HTTP {exc.response.status_code})"
        except (httpx.HTTPError, OSError, ValueError, RuntimeError) as exc:
            return False, f"Embedding endpoint unavailable ({type(exc).__name__})"
        label = self._model or "default"
        return True, f"Embedding adapter ready (model={label}, dims={len(vectors[0])})"

    async def aclose(self) -> None:
        """Mark closed and release the HTTP client only when owned; idempotent."""
        if not self._closed:
            self._closed = True
            if self._owns_client:
                await self._client.aclose()


def _require_fastembed_model(
    candidate: object, error_type: type[Exception], message: str
) -> _FastEmbedModel:
    embed = getattr(candidate, "embed", None)
    if not isinstance(candidate, _FastEmbedModel) or not callable(embed):
        raise error_type(message)
    return candidate


def _load_default_fastembed(model_name: str) -> _FastEmbedModel:
    try:
        module = importlib.import_module("fastembed")
        ctor: object = getattr(module, "TextEmbedding", None)
        instance: object = ctor(model_name=model_name) if callable(ctor) else None
    except ImportError as exc:
        raise RuntimeError("fastembed is not installed") from exc
    msg = "fastembed.TextEmbedding did not return a valid embedding model"
    return _require_fastembed_model(instance, RuntimeError, msg)


class FastEmbedAdapter:
    """Optional local ONNX CPU embedding adapter serialized off the event loop (ARCH-06)."""

    def __init__(
        self,
        model: str = DEFAULT_FASTEMBED_MODEL,
        *,
        dimensions: int | None = None,
        model_factory: Callable[[str], _FastEmbedModel] | None = None,
    ) -> None:
        self._model_name = _require_nonempty_str(model, "model")
        self._dimensions = _validate_optional_dimensions(dimensions)
        if model_factory is not None and not callable(model_factory):
            raise TypeError("model_factory must be callable or None")
        self._model_factory = _load_default_fastembed if model_factory is None else model_factory
        self._model: _FastEmbedModel | None = None
        self._closed = False
        self._lock = threading.Lock()

    def __repr__(self) -> str:
        return (
            f"{type(self).__name__}(model={self._model_name!r}, "
            f"dimensions={self._dimensions!r}, closed={self._closed})"
        )

    @property
    def model(self) -> str:
        return self._model_name

    @property
    def dimensions(self) -> int | None:
        return self._dimensions

    @property
    def fingerprint(self) -> str:
        return compute_embedding_fingerprint(self._model_name, dimensions=self._dimensions)

    def _embed_sync(self, items: list[str]) -> list[list[float]]:
        with self._lock:
            if self._closed:
                raise _AdapterClosedError("FastEmbedAdapter is closed")
            if not items:
                return []
            if self._model is None:
                msg = "model_factory must return a model with a callable embed method"
                self._model = _require_fastembed_model(
                    self._model_factory(self._model_name), TypeError, msg
                )
            raw = list(self._model.embed(items))
            vectors = _validate_vector_batch(raw, count=len(items), expected_dim=self._dimensions)
            self._dimensions = len(vectors[0])
            return vectors

    def _close_sync(self) -> None:
        with self._lock:
            self._closed = True
            self._model = None

    async def embed(self, texts: Sequence[str]) -> list[list[float]]:
        """Embed texts off the event loop with serialized model access."""
        items = _validate_texts(texts)
        return await asyncio.to_thread(self._embed_sync, items)

    async def embed_one(self, text: str) -> list[float]:
        """Embed a single string off the event loop."""
        return (await self.embed([text]))[0]

    async def health_check(self) -> tuple[bool, str]:
        """Probe local FastEmbed availability off the event loop; fail open."""
        try:
            vectors = await self.embed([_HEALTH_PROBE_TEXT])
        except _AdapterClosedError:
            return False, "adapter closed"
        except (ImportError, RuntimeError, ValueError, TypeError, OSError) as exc:
            return False, f"FastEmbed unavailable ({type(exc).__name__})"
        return True, f"FastEmbed ready (model={self._model_name}, dims={len(vectors[0])})"

    async def aclose(self) -> None:
        """Close the adapter and release the ONNX model off the event loop; idempotent."""
        await asyncio.to_thread(self._close_sync)


__all__ = [
    "DEFAULT_FASTEMBED_MODEL",
    "MAX_EMBEDDING_DIMENSIONS",
    "EmbeddingAdapter",
    "FastEmbedAdapter",
    "OpenAICompatibleEmbeddingAdapter",
    "build_cache_json_headers",
    "compute_embedding_fingerprint",
    "resolve_cache_http_client",
    "validate_cache_api_key",
    "validate_cache_base_url",
    "validate_cache_timeout",
    "validate_embedding_vector",
]
