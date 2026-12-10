"""Pluggable embedding adapters for L2 semantic cache (OpenAI-compat, HF TEI, FastEmbed).

Zero mandatory extra dependencies: HTTP embedding servers (Hugging Face TEI,
Infinity, OpenAI, Voyage, Jina, Ollama, llama-server) run directly over async
``httpx`` with keep-alive pooling. Optional local ``fastembed`` is loaded lazily
when installed via ``polyweb[semantic-cache]``.
"""

from __future__ import annotations

import asyncio
import importlib
import math
from collections.abc import Sequence
from typing import Any, Protocol, runtime_checkable

import httpx

from polyweb.models.cache import EmbeddingBackendKind


def l2_normalize(vector: Sequence[float]) -> list[float]:
    """L2-normalize a vector to unit length so dot product equals cosine similarity."""

    norm = math.sqrt(sum(val * val for val in vector))
    if norm <= 1e-12:
        return [0.0 for _ in vector]
    inv = 1.0 / norm
    return [float(val) * inv for val in vector]


def slice_and_normalize(vector: Sequence[float], *, dimensions: int | None) -> list[float]:
    """Apply optional Matryoshka (MRL) prefix slicing followed by mandatory L2 normalization."""

    raw = list(vector)
    if dimensions is not None and 0 < dimensions < len(raw):
        raw = raw[:dimensions]
    return l2_normalize(raw)


@runtime_checkable
class EmbeddingProvider(Protocol):
    """Provider-neutral embedding interface for semantic caching."""

    async def embed_batch(
        self, texts: Sequence[str], *, dimensions: int | None = None
    ) -> list[list[float]]: ...

    async def embed_one(self, text: str, *, dimensions: int | None = None) -> list[float]: ...

    async def probe(
        self, *, configured_dimensions: int | None = None
    ) -> tuple[bool, int | None, str]: ...

    async def aclose(self) -> None: ...


class HttpEmbeddingAdapter:
    """Async HTTP embedding adapter supporting OpenAI ``/v1/embeddings`` and HF TEI ``/embed``."""

    def __init__(
        self,
        *,
        backend: EmbeddingBackendKind,
        base_url: str,
        model: str | None = None,
        api_key: str | None = None,
        timeout_seconds: float = 5.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._backend = backend
        self._base_url = base_url.rstrip("/")
        self._model = model
        self._api_key = api_key
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(
            timeout=httpx.Timeout(timeout_seconds),
            limits=httpx.Limits(max_connections=32, max_keepalive_connections=16),
        )

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        return headers

    async def _embed_openai_compat(
        self, texts: Sequence[str], *, dimensions: int | None
    ) -> list[list[float]]:
        url = (
            self._base_url
            if self._base_url.endswith("/embeddings")
            else f"{self._base_url}/v1/embeddings"
        )
        payload: dict[str, Any] = {"input": list(texts)}
        if self._model:
            payload["model"] = self._model
        if dimensions is not None and self._backend is EmbeddingBackendKind.OPENAI_COMPAT:
            payload["dimensions"] = dimensions
        resp = await self._client.post(url, json=payload, headers=self._headers())
        resp.raise_for_status()
        body = resp.json()
        data = body.get("data", [])
        ordered = sorted(data, key=lambda item: int(item.get("index", 0)))
        return [list(item["embedding"]) for item in ordered]

    async def _embed_tei(self, texts: Sequence[str]) -> list[list[float]]:
        url = self._base_url if self._base_url.endswith("/embed") else f"{self._base_url}/embed"
        payload: dict[str, Any] = {"inputs": list(texts), "normalize": True, "truncate": True}
        resp = await self._client.post(url, json=payload, headers=self._headers())
        if resp.status_code == 404:
            return await self._embed_openai_compat(texts, dimensions=None)
        resp.raise_for_status()
        body = resp.json()
        if isinstance(body, list) and body and isinstance(body[0], (int, float)):
            return [[float(v) for v in body]]
        return [[float(v) for v in row] for row in body]

    async def embed_raw(
        self, texts: Sequence[str], *, dimensions: int | None = None
    ) -> list[list[float]]:
        """Fetch raw un-sliced embeddings to allow dimension detection during probes."""

        if not texts:
            return []
        if self._backend is EmbeddingBackendKind.TEI:
            return await self._embed_tei(texts)
        return await self._embed_openai_compat(texts, dimensions=dimensions)

    async def embed_batch(
        self, texts: Sequence[str], *, dimensions: int | None = None
    ) -> list[list[float]]:
        raw = await self.embed_raw(texts, dimensions=dimensions)
        return [slice_and_normalize(vec, dimensions=dimensions) for vec in raw]

    async def embed_one(self, text: str, *, dimensions: int | None = None) -> list[float]:
        batch = await self.embed_batch([text], dimensions=dimensions)
        if not batch:
            raise ValueError("embedding server returned an empty vector list")
        return batch[0]

    async def probe(
        self, *, configured_dimensions: int | None = None
    ) -> tuple[bool, int | None, str]:
        try:
            vectors = await self.embed_raw(["polyweb cache probe"], dimensions=None)
            if not vectors or not vectors[0]:
                return False, None, "Embedding server returned an empty vector"
            detected = len(vectors[0])
            if configured_dimensions is not None and detected < configured_dimensions:
                return (
                    False,
                    detected,
                    f"Model returned {detected}d vectors, smaller than configured "
                    f"{configured_dimensions}d",
                )
            note = (
                f"Connected ({detected}d native -> MRL sliced to {configured_dimensions}d)"
                if configured_dimensions is not None and detected > configured_dimensions
                else f"Connected ({detected}d vectors)"
            )
            return True, detected, note
        except Exception as exc:
            return False, None, f"Embedding probe failed: {type(exc).__name__}: {exc}"

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()


class FastEmbedAdapter:
    """Optional local ONNX CPU embedding adapter backed by ``fastembed``."""

    def __init__(self, *, model: str = "BAAI/bge-small-en-v1.5") -> None:
        self._model_name = model
        self._model: Any = None

    def _load(self) -> Any:
        if self._model is None:
            try:
                fastembed = importlib.import_module("fastembed")
            except ImportError as exc:
                raise RuntimeError(
                    "fastembed is not installed; install with "
                    "`uv pip install polyweb[semantic-cache]`"
                ) from exc
            self._model = fastembed.TextEmbedding(model_name=self._model_name)
        return self._model

    async def embed_batch(
        self, texts: Sequence[str], *, dimensions: int | None = None
    ) -> list[list[float]]:
        if not texts:
            return []

        def _run() -> list[list[float]]:
            model = self._load()
            return [
                slice_and_normalize([float(x) for x in vec], dimensions=dimensions)
                for vec in model.embed(list(texts))
            ]

        return await asyncio.to_thread(_run)

    async def embed_one(self, text: str, *, dimensions: int | None = None) -> list[float]:
        batch = await self.embed_batch([text], dimensions=dimensions)
        return batch[0]

    async def probe(
        self, *, configured_dimensions: int | None = None
    ) -> tuple[bool, int | None, str]:
        try:
            vec = await self.embed_one("polyweb cache probe", dimensions=None)
            detected = len(vec)
            if configured_dimensions is not None and detected < configured_dimensions:
                return (
                    False,
                    detected,
                    f"FastEmbed model returned {detected}d < configured {configured_dimensions}d",
                )
            return True, detected, f"FastEmbed ready ({self._model_name}, {detected}d)"
        except Exception as exc:
            return False, None, f"FastEmbed probe failed: {type(exc).__name__}: {exc}"

    async def aclose(self) -> None:
        self._model = None


def build_embedding_provider(
    *,
    backend: EmbeddingBackendKind,
    base_url: str | None,
    model: str | None,
    api_key: str | None = None,
    timeout_seconds: float = 5.0,
    client: httpx.AsyncClient | None = None,
) -> EmbeddingProvider | None:
    """Construct an embedding provider from system cache settings, or ``None`` if disabled."""

    if backend is EmbeddingBackendKind.NONE:
        return None
    if backend is EmbeddingBackendKind.FASTEMBED:
        return FastEmbedAdapter(model=model or "BAAI/bge-small-en-v1.5")
    if not base_url:
        return None
    return HttpEmbeddingAdapter(
        backend=backend,
        base_url=base_url,
        model=model,
        api_key=api_key,
        timeout_seconds=timeout_seconds,
        client=client,
    )


__all__ = [
    "EmbeddingProvider",
    "FastEmbedAdapter",
    "HttpEmbeddingAdapter",
    "build_embedding_provider",
    "l2_normalize",
    "slice_and_normalize",
]
