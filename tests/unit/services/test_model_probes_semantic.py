"""Unit tests for semantic capability probes (embedding, rerank, decisions)."""

from __future__ import annotations

import httpx
import pytest

from polyweb.adapters import cache_embedding as ce
from polyweb.models import model_discovery as md
from polyweb.models import model_registry as mr
from polyweb.services import model_probes_semantic as sem


def test_draft_merge_and_unit_score_edge_cases() -> None:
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

    # Repeating the saved preset must NOT clobber saved backend/deployment_mode.
    saved_dec = mr.CapabilityBinding(
        enabled=True,
        deployment_mode="local",
        provider_preset="custom",
        backend="heuristic",
        timeout_ms=3000,
    )
    same_preset = sem._merge_draft_binding(
        "decisions",
        saved_dec,
        md.ModelConnectionTestRequest(capability="decisions", provider_preset="custom"),
    )
    assert same_preset.backend == "heuristic"
    assert same_preset.deployment_mode == "local"

    # Switching to a different preset updates backend, mode, and default base_url.
    changed_preset = sem._merge_draft_binding(
        "decisions",
        saved_dec,
        md.ModelConnectionTestRequest(capability="decisions", provider_preset="openrouter"),
    )
    assert changed_preset.backend == "systemone_http"
    assert changed_preset.deployment_mode == "cloud"
    assert changed_preset.base_url == "https://openrouter.ai"

    # _unit_score guards OverflowError, NaN, inf, bool, out-of-range, and -0.0.
    assert sem._unit_score(0.75) == 0.75
    assert sem._unit_score(-0.0) == 0.0
    assert sem._unit_score(10**400) is None
    assert sem._unit_score(float("nan")) is None
    assert sem._unit_score(float("inf")) is None
    assert sem._unit_score(1.5) is None
    assert sem._unit_score(-0.1) is None
    assert sem._unit_score(True) is None


@pytest.mark.asyncio
async def test_semantic_probes_embedding_rerank_decisions_and_fastembed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret = "sk-probe-secret-99999999"

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/embeddings"):
            if "empty-vec" in req.content.decode("utf-8", errors="ignore"):
                return httpx.Response(200, json={"data": [{"index": 0, "embedding": []}]})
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
            if "redir-probe" in raw:
                return httpx.Response(302, headers={"location": "https://evil.example"})
            if "huge-probe" in raw:
                return httpx.Response(200, content=b"{" + b" " * (300 * 1024) + b"}")
            if '"selection"' in raw:
                return httpx.Response(
                    200,
                    json={
                        "answers": {
                            "selection": {"choice": f"yes {secret}", "confidence": 0.88},
                            "nested": {"a": {"b": {"c": {"d": {"e": "too-deep"}}}}},
                        }
                    },
                )
            return httpx.Response(
                200,
                json={
                    "model": f"openrouter/auto-{secret}",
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
        if req.url.path.endswith(":generateContent"):
            raw = req.content.decode("utf-8", errors="ignore")
            if "fail-probe" in raw:
                return httpx.Response(500, text="boom")
            if '"choice"' in raw:
                out = '{"choice": "news", "confidence": 0.91}'
            else:
                out = (
                    '{"volatility": "dynamic", "cacheable": true, "cacheable_score": 0.82, '
                    '"confidence": 0.89, "sub_category": "tech_news_pricing"}'
                )
            return httpx.Response(
                200,
                json={
                    "candidates": [{"content": {"parts": [{"text": out}]}}],
                    "modelVersion": f"gemini-2.5-flash-{secret}",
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
        emb = await sem._probe_embedding(emb_b, secret, True, query="hi", http_client=http)
        assert emb.ok is True and emb.dimensions == 4 and emb.dimension_mismatch is True

        empty_v = await sem._probe_embedding(
            emb_b, secret, True, query="empty-vec", http_client=http
        )
        assert empty_v.ok is False and empty_v.error and "empty" in empty_v.error.lower()

        # Backend none & unsupported protocol return clean ok=False without raising.
        none_emb = await sem._probe_embedding(
            emb_b.model_copy(update={"backend": "none"}), None, True, query="hi", http_client=http
        )
        assert none_emb.ok is False
        bad_proto = await sem._probe_embedding(
            emb_b.model_copy(update={"backend": "systemone_http"}),
            None,
            True,
            query="hi",
            http_client=http,
        )
        assert bad_proto.ok is False and bad_proto.error and "not supported" in bad_proto.error

        # SSRF rejection on private URLs returns clean ok=False (never raises ValueError).
        priv_emb = emb_b.model_copy(update={"base_url": "http://127.0.0.1:8080/v1"})
        ssrf_emb = await sem._probe_embedding(priv_emb, secret, False, query="hi", http_client=http)
        assert ssrf_emb.ok is False and ssrf_emb.error and secret not in ssrf_emb.error
        assert "cache endpoint" not in ssrf_emb.error.lower()

        rr_b = mr.CapabilityBinding(
            enabled=True,
            deployment_mode="cloud",
            provider_preset="cohere",
            backend="cohere_v2",
            base_url="https://api.cohere.com/v2",
            model="rerank-v3.5",
        )
        rr = await sem._probe_rerank(
            rr_b, secret, True, query="q", documents=("a", "b"), http_client=http
        )
        assert rr.ok is True and rr.score == pytest.approx(0.91)
        ssrf_rr = await sem._probe_rerank(
            rr_b.model_copy(update={"base_url": "http://127.0.0.1:8080"}),
            secret,
            False,
            query="q",
            documents=("a",),
            http_client=http,
        )
        assert ssrf_rr.ok is False and ssrf_rr.error
        assert "cache endpoint" not in ssrf_rr.error.lower()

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
            dec_b, secret, True, query="q", choices=("yes", "no"), http_client=http
        )
        assert c_out.ok is True and c_out.score == pytest.approx(0.88)
        assert c_out.details is not None and secret not in c_out.details
        assert c_out.decision is not None and secret not in str(c_out.decision)
        assert "too-deep" not in str(c_out.decision) and "[TRUNCATED]" in str(c_out.decision)

        # Redirect and oversized response in custom decisions probe fail cleanly.
        redir_out = await sem._probe_decisions(
            dec_b, secret, True, query="redir-probe", choices=("yes",), http_client=http
        )
        assert redir_out.ok is False and redir_out.error and "redirect" in redir_out.error.lower()
        huge_out = await sem._probe_decisions(
            dec_b, secret, True, query="huge-probe", choices=("yes",), http_client=http
        )
        assert huge_out.ok is False and huge_out.error and "size limit" in huge_out.error.lower()
        ssrf_dec = await sem._probe_decisions(
            dec_b.model_copy(update={"base_url": "http://127.0.0.1:8080"}),
            secret,
            False,
            query="q",
            choices=("yes",),
            http_client=http,
        )
        assert ssrf_dec.ok is False and ssrf_dec.error
        assert "cache endpoint" not in ssrf_dec.error.lower()

        # SystemOne decisions probe scrubs upstream model ID and handles 500/disabled.
        s_out = await sem._probe_decisions(
            dec_b, secret, True, query="python docs", choices=None, http_client=http
        )
        assert s_out.ok is True and s_out.score == pytest.approx(0.85)
        assert s_out.decision is not None and secret not in str(s_out.decision["model"])
        e_out = await sem._probe_decisions(
            dec_b, secret, True, query="fail-probe", choices=None, http_client=http
        )
        assert e_out.ok is False and e_out.error and "500" in e_out.error
        off_dec = dec_b.model_copy(update={"enabled": False})
        d_out = await sem._probe_systemone_decisions(
            off_dec, secret, True, probe_query="q", http_client=http
        )
        assert d_out.ok is False and d_out.error

        # Native Google Gemini decisions probe (volatility, custom choices, SSRF, and 500).
        gem_b = mr.CapabilityBinding(
            enabled=True,
            deployment_mode="cloud",
            provider_preset="google_gemini",
            backend="gemini",
            base_url="https://generativelanguage.googleapis.com/v1beta",
            model="gemini-2.5-flash",
        )
        g_vol = await sem._probe_decisions(
            gem_b, secret, True, query="latest release", choices=None, http_client=http
        )
        assert g_vol.ok is True and g_vol.score == pytest.approx(0.82)
        assert g_vol.decision is not None and g_vol.decision["category"] == "dynamic"
        assert secret not in str(g_vol.decision["model"])
        g_ch = await sem._probe_decisions(
            gem_b, secret, True, query="breaking news", choices=("news", "web"), http_client=http
        )
        assert g_ch.ok is True and g_ch.score == pytest.approx(0.91)
        assert g_ch.decision is not None and g_ch.decision["selection"]["choice"] == "news"
        g_err = await sem._probe_decisions(
            gem_b, secret, True, query="fail-probe", choices=None, http_client=http
        )
        assert g_err.ok is False and g_err.error and "500" in g_err.error
        g_ssrf = await sem._probe_decisions(
            gem_b.model_copy(update={"base_url": "http://127.0.0.1:8202/gemini"}),
            secret,
            False,
            query="q",
            choices=None,
            http_client=http,
        )
        assert g_ssrf.ok is False and g_ssrf.error and secret not in g_ssrf.error

        # Switching OpenRouter -> Gemini with model=None drops stale saved model.
        switched = sem._merge_draft_binding(
            "decisions",
            dec_b,
            md.ModelConnectionTestRequest(
                capability="decisions", provider_preset="google_gemini", model=None
            ),
        )
        assert switched.backend == "gemini" and switched.model is None
        kept = sem._merge_draft_binding(
            "decisions", dec_b, md.ModelConnectionTestRequest(capability="decisions")
        )
        assert kept.model == dec_b.model

    # FastEmbed probe clears dimensions=None for adapter construction so mismatch is detected.
    seen_dims: list[int | None] = []

    class _FakeFastEmbed:
        def __init__(self, *, model: str, dimensions: int | None = None) -> None:
            del model
            seen_dims.append(dimensions)

        async def embed(self, _texts: list[str]) -> list[list[float]]:
            return [[0.1] * 384]

        async def aclose(self) -> None:
            return None

    monkeypatch.setattr(ce, "FastEmbedAdapter", _FakeFastEmbed)
    fe_bind = mr.CapabilityBinding(
        enabled=True,
        deployment_mode="local",
        provider_preset="fastembed",
        backend="fastembed",
        model="BAAI/bge-small-en-v1.5",
        dimensions=512,
    )
    fe_out = await sem._probe_embedding(fe_bind, None, True, query="hi", http_client=None)
    assert seen_dims == [None]
    assert fe_out.ok is True and fe_out.dimensions == 384
    assert fe_out.configured_dimensions == 512 and fe_out.dimension_mismatch is True
