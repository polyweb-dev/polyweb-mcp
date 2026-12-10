"""Pluggable reranker adapters for gray-zone semantic cache verification & fanout reranking.

Supports Hugging Face TEI ``/rerank``, Cohere ``/v2/rerank``, and OpenAI-compatible
micro-LLM equivalence judges over async ``httpx``. Query-to-query equivalence
scoring is **symmetric** (``min(score(q1, q2), score(q2, q1))``) so asymmetric
entailment cannot cause false-positive cache hits.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from typing import Any, Protocol, runtime_checkable

import httpx

from polyweb.models.cache import RerankBackendKind, RerankProtocolKind


@runtime_checkable
class RerankerProvider(Protocol):
    """Provider-neutral reranker / equivalence verifier interface."""

    async def score_pairs(self, query: str, texts: Sequence[str]) -> list[float]: ...

    async def score_equivalence(self, incoming_query: str, cached_query: str) -> float: ...

    async def probe(self) -> tuple[bool, str]: ...

    async def aclose(self) -> None: ...


def _clamp_score(value: float) -> float:
    if value < 0.0:
        return 0.0
    if value > 1.0:
        return 1.0
    return float(value)


def _extract_indexed_scores(items: Sequence[dict[str, Any]], count: int) -> list[float]:
    scores = [0.0] * count
    for item in items:
        idx = int(item.get("index", -1))
        if 0 <= idx < count:
            raw = item.get("score", item.get("relevance_score", 0.0))
            scores[idx] = _clamp_score(float(raw))
    return scores


class HttpRerankerAdapter:
    """Async HTTP reranker speaking HF TEI, Cohere v2, or OpenAI-compatible judge APIs."""

    def __init__(
        self,
        *,
        protocol: RerankProtocolKind,
        base_url: str,
        model: str | None = None,
        api_key: str | None = None,
        timeout_seconds: float = 5.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._protocol = protocol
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
        url = (
            self._base_url if self._base_url.endswith("/rerank") else f"{self._base_url}/v2/rerank"
        )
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

    async def _score_openai_judge_one(self, query: str, candidate: str) -> float:
        url = (
            self._base_url
            if self._base_url.endswith("/chat/completions")
            else f"{self._base_url}/v1/chat/completions"
        )
        payload: dict[str, Any] = {
            "model": self._model or "gpt-4o-mini",
            "temperature": 0.0,
            "max_tokens": 4,
            "messages": [
                {
                    "role": "system",
                    "content": (
                        "Answer ONLY YES or NO. Do these two web search queries ask for the "
                        "exact same factual information?"
                    ),
                },
                {"role": "user", "content": f"Query A: {query}\nQuery B: {candidate}"},
            ],
        }
        resp = await self._client.post(url, json=payload, headers=self._headers())
        resp.raise_for_status()
        choices = resp.json().get("choices", [])
        if not choices:
            return 0.0
        content = str(choices[0].get("message", {}).get("content", "")).strip().upper()
        return 1.0 if content.startswith("YES") else 0.0

    async def score_pairs(self, query: str, texts: Sequence[str]) -> list[float]:
        if not texts:
            return []
        if self._protocol is RerankProtocolKind.COHERE_V2:
            return await self._score_cohere_v2(query, texts)
        if self._protocol is RerankProtocolKind.OPENAI_COMPAT:
            return list(
                await asyncio.gather(*(self._score_openai_judge_one(query, t) for t in texts))
            )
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
                f"Connected ({self._protocol.value}: match={scores[0]:.3f}, "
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
    protocol: RerankProtocolKind,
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
        protocol=protocol,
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
