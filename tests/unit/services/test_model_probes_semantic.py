"""Unit tests for semantic capability probes (embedding, rerank, decisions)."""

from __future__ import annotations

import httpx
import pytest

from polyweb.models import model_discovery as md
from polyweb.models import model_registry as mr
from polyweb.services import model_probes_semantic as sem


def test_draft_merge_and_url_helpers() -> None:
    assert (
        sem._llm_endpoint_url("https://api.cohere.com/v2", "cohere", "/models")
        == "https://api.cohere.com/v1/models"
    )
    assert (
        sem._llm_endpoint_url("https://api.openai.com/v1", "openai", "/chat/completions")
        == "https://api.openai.com/v1/chat/completions"
    )
    req = md.ModelConnectionTestRequest(
        capability="embedding",
        provider_preset="openai",
        model="text-embedding-3-small",
        dimensions=1536,
    )
    merged = sem._merge_draft_binding("embedding", None, req)
    assert merged.provider_preset == "openai"
    assert merged.base_url == "https://api.openai.com/v1"
    assert merged.dimensions == 1536
    assert sem._unit_score(0.75) == 0.75
    assert sem._unit_score(float("nan")) is None
    assert sem._unit_score(True) is None


@pytest.mark.asyncio
async def test_semantic_probes_embedding_rerank_and_decisions() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/embeddings"):
            return httpx.Response(
                200, json={"data": [{"index": 0, "embedding": [0.1, 0.2, 0.3, 0.4]}]}
            )
        if req.url.path.endswith("/rerank"):
            return httpx.Response(
                200,
                json={
                    "results": [
                        {"index": 0, "relevance_score": 0.91},
                        {"index": 1, "relevance_score": 0.12},
                    ]
                },
            )
        if req.url.path.endswith("/api/alpha/decisions"):
            raw = req.content.decode("utf-8", errors="ignore")
            if "fail-probe" in raw:
                return httpx.Response(500, text="boom")
            if '"selection"' in raw:
                return httpx.Response(
                    200,
                    json={"answers": {"selection": {"choice": "yes", "confidence": 0.88}}},
                )
            return httpx.Response(
                200,
                json={
                    "model": "openrouter/auto",
                    "answers": {
                        "volatility": {"type": "choice", "choice": "evergreen", "confidence": 0.9},
                        "sub_category": {
                            "type": "choice",
                            "choice": "tech_news_pricing",
                            "confidence": 0.9,
                        },
                        "cacheable": {"type": "noul", "noul": 0.85},
                    },
                },
            )
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        emb_b = mr.CapabilityBinding(
            enabled=True,
            deployment_mode="cloud",
            provider_preset="openai",
            backend="openai_compat",
            base_url="https://api.openai.com/v1",
            model="text-embedding-3-small",
            dimensions=512,
        )
        emb = await sem._probe_embedding(emb_b, "sk-k", True, query="hi", http_client=http)
        assert emb.ok is True
        assert emb.dimensions == 4
        assert emb.dimension_mismatch is True

        rr_b = mr.CapabilityBinding(
            enabled=True,
            deployment_mode="cloud",
            provider_preset="cohere",
            backend="cohere_v2",
            base_url="https://api.cohere.com/v2",
            model="rerank-v3.5",
        )
        rr = await sem._probe_rerank(
            rr_b, "sk-k", True, query="q", documents=("a", "b"), http_client=http
        )
        assert rr.ok is True and rr.score == pytest.approx(0.91)

        dec_h = mr.CapabilityBinding(
            enabled=True,
            deployment_mode="local",
            provider_preset="custom",
            backend="heuristic",
        )
        h_out = await sem._probe_decisions(
            dec_h, None, True, query="latest news today", choices=None, http_client=http
        )
        assert h_out.ok is True and h_out.decision is not None

        dec_b = mr.CapabilityBinding(
            enabled=True,
            deployment_mode="cloud",
            provider_preset="openrouter",
            backend="systemone_http",
            base_url="https://openrouter.ai",
            model="openrouter/auto",
        )
        c_out = await sem._probe_decisions(
            dec_b, "sk-k", True, query="q", choices=("yes", "no"), http_client=http
        )
        assert c_out.ok is True and c_out.score == pytest.approx(0.88)

        # SystemOne decisions probe (choices=None): happy path, 500 error, disabled.
        s_out = await sem._probe_decisions(
            dec_b, "sk-k", True, query="python docs", choices=None, http_client=http
        )
        assert s_out.ok is True and s_out.score == pytest.approx(0.85)
        e_out = await sem._probe_decisions(
            dec_b, "sk-k", True, query="fail-probe", choices=None, http_client=http
        )
        assert e_out.ok is False and e_out.error and "500" in e_out.error
        off_dec = dec_b.model_copy(update={"enabled": False})
        d_out = await sem._probe_systemone_decisions(
            off_dec, "sk-k", True, probe_query="q", http_client=http
        )
        assert d_out.ok is False and d_out.error
