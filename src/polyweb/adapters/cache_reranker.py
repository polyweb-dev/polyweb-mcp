"""Pluggable HTTP reranker adapters for gray-zone semantic cache verification.

Supports Hugging Face TEI ``/rerank`` and Cohere ``/v2/rerank`` cross-encoder
APIs over async ``httpx``. Query-to-query equivalence scoring is **symmetric**
(``min(score(q1, q2), score(q2, q1))``) so asymmetric entailment cannot cause
false-positive cache hits.
"""

from __future__ import annotations

import asyncio
import math
from collections.abc import Sequence
from typing import Any, Protocol, runtime_checkable

import httpx

from polyweb.models.cache import RerankBackendKind


@runtime_checkable
class RerankerProvider(Protocol):
    """Provider-neutral reranker / equivalence verifier interface."""

    async def score_pairs(self, query: str, texts: Sequence[str]) -> list[float]: ...

    async def score_equivalence(self, incoming_query: str, cached_query: str) -> float: ...

    async def probe(self) -> tuple[bool, str]: ...

    async def aclose(self) -> None: ...


def _clamp_score(value: float) -> float:
    fval = float(value)
    if not math.isfinite(fval) or fval < 0.0:
        return 0.0
    if fval > 1.0:
        return 1.0
    return fval


def _extract_indexed_scores(items: Sequence[dict[str, Any]], count: int) -> list[float]:
    scores = [0.0] * count
    for item in items:
        idx = int(item.get("index", -1))
        if 0 <= idx < count:
            raw = item.get("score", item.get("relevance_score", 0.0))
            scores[idx] = _clamp_score(float(raw))
    return scores


def _cohere_rerank_url(base_url: str) -> str:
    trimmed = base_url.rstrip("/")
    if trimmed.endswith("/rerank"):
        return trimmed
    if trimmed.endswith("/v2"):
        return f"{trimmed}/rerank"
    return f"{trimmed}/v2/rerank"


class HttpRerankerAdapter:
    """Async HTTP cross-encoder reranker speaking HF TEI or Cohere v2 APIs."""

    def __init__(
        self,
        *,
        backend: RerankBackendKind,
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

    async def _score_tei(self, query: str, texts: Sequence[str]) -> list[float]:
        url = self._base_url if self._base_url.endswith("/rerank") else f"{self._base_url}/rerank"
        payload: dict[str, Any] = {
            "query": query,
            "texts": list(texts),
            "truncate": True,
        }
        resp = await self._client.post(url, json=payload, headers=self._headers())
        resp.raise_for_status()
        body = resp.json()
        items = body.get("results", body) if isinstance(body, dict) else body
        return _extract_indexed_scores(items, len(texts))

    async def _score_cohere_v2(self, query: str, texts: Sequence[str]) -> list[float]:
        url = _cohere_rerank_url(self._base_url)
        payload: dict[str, Any] = {
            "query": query,
            "documents": list(texts),
            "top_n": len(texts),
        }
        if self._model:
            payload["model"] = self._model
        resp = await self._client.post(url, json=payload, headers=self._headers())
        resp.raise_for_status()
        body = resp.json()
        return _extract_indexed_scores(body.get("results", []), len(texts))

    async def score_pairs(self, query: str, texts: Sequence[str]) -> list[float]:
        if not texts:
            return []
        if self._backend is RerankBackendKind.COHERE_V2:
            return await self._score_cohere_v2(query, texts)
        return await self._score_tei(query, texts)

    async def score_equivalence(self, incoming_query: str, cached_query: str) -> float:
        """Compute symmetric equivalence ``min(s(q1, q2), s(q2, q1))`` in parallel."""

        fwd, rev = await asyncio.gather(
            self.score_pairs(incoming_query, [cached_query]),
            self.score_pairs(cached_query, [incoming_query]),
        )
        s_fwd = fwd[0] if fwd else 0.0
        s_rev = rev[0] if rev else 0.0
        return min(s_fwd, s_rev)

    async def probe(self) -> tuple[bool, str]:
        try:
            scores = await self.score_pairs(
                "what is reciprocal rank fusion",
                ["reciprocal rank fusion explanation", "weather forecast paris"],
            )
            if len(scores) != 2:
                return False, f"Unexpected reranker response length: {len(scores)}"
            return (
                True,
                f"Connected ({self._backend.value}: match={scores[0]:.3f}, "
                f"unrelated={scores[1]:.3f})",
            )
        except Exception as exc:
            return False, f"Reranker probe failed: {type(exc).__name__}: {exc}"

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()


def build_reranker_provider(
    *,
    backend: RerankBackendKind,
    base_url: str | None,
    model: str | None,
    api_key: str | None = None,
    timeout_seconds: float = 5.0,
    client: httpx.AsyncClient | None = None,
) -> RerankerProvider | None:
    """Construct a reranker provider from system cache settings, or ``None`` if disabled."""

    if backend is RerankBackendKind.NONE or not base_url:
        return None
    return HttpRerankerAdapter(
        backend=backend,
        base_url=base_url,
        model=model,
        api_key=api_key,
        timeout_seconds=timeout_seconds,
        client=client,
    )


__all__ = [
    "HttpRerankerAdapter",
    "RerankerProvider",
    "build_reranker_provider",
]
