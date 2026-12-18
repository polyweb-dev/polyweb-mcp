"""Unit tests for dynamic provider model discovery and capability-aware connection probes."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from urllib.parse import quote
from uuid import uuid4

import httpx
import pytest
from pydantic import SecretStr

from polyweb.adapters import cache_classifier as cc
from polyweb.models import cache as cm
from polyweb.models import model_discovery as md
from polyweb.models import model_registry as mr
from polyweb.models.users import UserPrincipal
from polyweb.services import model_discovery as disc
from polyweb.services import model_probes as probes
from tests.unit.services.test_model_registry import _ADMIN, _Harness, _SessionVault


class _DiscoveryHarness(_Harness):
    async def get_project_settings_document(
        self, _actor: UserPrincipal, _pid: Any, *, permissions: Any = None
    ) -> tuple[Any, int, Any]:
        del permissions
        return self.pdoc, self.prev, self.sdoc

    def install(self, mp: pytest.MonkeyPatch) -> Any:
        async def _noop_auth(_repo: Any, _principal: Any) -> None:
            return None

        reg_svc = super().install(mp)
        mp.setattr(disc.ca, "require_system_write", _noop_auth)
        return reg_svc


@pytest.fixture(autouse=True)
def _reset_discovery_cache() -> None:
    disc.clear_discovery_cache()


async def test_openrouter_gemini_openai_cohere_normalization() -> None:
    seen: list[tuple[str, dict[str, str]]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append((str(req.url), dict(req.headers)))
        url = str(req.url)
        if url.endswith("/api/v1/embeddings/models"):
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "id": "openai/text-embedding-3-small",
                            "name": "Text Embedding 3 Small",
                            "description": "Compact embedding model",
                            "context_length": 8191,
                            "dimensions": 1536,
                            "pricing": {"prompt": "0.00000002", "completion": "0"},
                        }
                    ]
                },
            )
        if url.endswith("/api/v1/rerank/models"):
            return httpx.Response(
                200,
                json={"data": [{"id": "mongodb/rerank-3-lite", "name": "Rerank 3 Lite"}]},
            )
        if "output_modalities=decisions" in url:
            return httpx.Response(
                200,
                json={"data": [{"id": "typesafe/jev-1.14", "name": "Jev 1.14"}]},
            )
        if url.endswith("/api/v1/models"):
            return httpx.Response(
                200,
                json={"data": [{"id": "openai/gpt-4o-mini", "name": "GPT-4o Mini"}]},
            )
        if "generativelanguage.googleapis.com/v1beta/models" in url:
            assert req.headers.get("x-goog-api-key") == "gem-secret-key"
            assert "gem-secret-key" not in url
            return httpx.Response(
                200,
                json={
                    "models": [
                        {
                            "name": "models/text-embedding-004",
                            "displayName": "Text Embedding 004",
                            "inputTokenLimit": 2048,
                            "outputEmbeddingDimensions": 768,
                            "supportedGenerationMethods": ["embedContent"],
                        },
                        {
                            "name": "models/gemini-2.5-flash",
                            "displayName": "Gemini 2.5 Flash",
                            "inputTokenLimit": 1048576,
                            "supportedGenerationMethods": ["generateContent"],
                        },
                    ]
                },
            )
        if "api.openai.com/v1/models" in url:
            return httpx.Response(
                200,
                json={
                    "data": [
                        {"id": "text-embedding-3-large", "owned_by": "system"},
                        {"id": "gpt-4o-mini", "owned_by": "openai"},
                        {"id": "whisper-1", "owned_by": "openai"},
                    ]
                },
            )
        if "api.cohere.com/v1/models" in url:
            return httpx.Response(
                200,
                json={
                    "models": [
                        {"name": "rerank-v3.5", "endpoints": ["rerank"], "context_length": 4096},
                        {"name": "embed-v4.0", "endpoints": ["embed"], "context_length": 512},
                        {"name": "command-a", "endpoints": ["chat"], "context_length": 128000},
                    ]
                },
            )
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        or_e = await disc.discover_provider_models(
            capability="embedding", provider_preset="openrouter", http_client=http
        )
        or_r = await disc.discover_provider_models(
            capability="rerank", provider_preset="openrouter", http_client=http
        )
        or_d = await disc.discover_provider_models(
            capability="decisions", provider_preset="openrouter", http_client=http
        )
        or_l = await disc.discover_provider_models(
            capability="llm", provider_preset="openrouter", http_client=http
        )
        assert or_e.ok and or_e.models[0].id == "openai/text-embedding-3-small"
        assert or_e.models[0].dimensions == 1536 and or_e.models[0].pricing == {
            "prompt": "0.00000002",
            "completion": "0",
        }
        assert or_r.ok and [m.id for m in or_r.models] == ["mongodb/rerank-3-lite"]
        assert or_d.ok and [m.id for m in or_d.models] == ["typesafe/jev-1.14"]
        assert or_l.ok and [m.id for m in or_l.models] == ["openai/gpt-4o-mini"]

        g_emb = await disc.discover_provider_models(
            capability="embedding",
            provider_preset="google_gemini",
            api_key="gem-secret-key",
            http_client=http,
        )
        g_llm = await disc.discover_provider_models(
            capability="llm",
            provider_preset="google_gemini",
            api_key="gem-secret-key",
            http_client=http,
        )
        g_rr = await disc.discover_provider_models(
            capability="rerank", provider_preset="google_gemini", http_client=http
        )
        assert g_emb.ok and len(g_emb.models) == 1
        assert g_emb.models[0].id == "text-embedding-004"
        assert g_emb.models[0].raw_id == "models/text-embedding-004"
        assert g_emb.models[0].dimensions == 768
        assert g_llm.ok and [m.id for m in g_llm.models] == ["gemini-2.5-flash"]
        assert g_rr.ok and g_rr.models == [] and g_rr.manual_entry_allowed is True

        oa_emb = await disc.discover_provider_models(
            capability="embedding", provider_preset="openai", api_key="sk-oa", http_client=http
        )
        oa_llm = await disc.discover_provider_models(
            capability="llm", provider_preset="openai", api_key="sk-oa", http_client=http
        )
        assert oa_emb.ok and [m.id for m in oa_emb.models] == ["text-embedding-3-large"]
        assert oa_llm.ok and [m.id for m in oa_llm.models] == ["gpt-4o-mini"]

        co_rr = await disc.discover_provider_models(
            capability="rerank", provider_preset="cohere", api_key="co-key", http_client=http
        )
        co_emb = await disc.discover_provider_models(
            capability="embedding", provider_preset="cohere", api_key="co-key", http_client=http
        )
        co_llm = await disc.discover_provider_models(
            capability="llm", provider_preset="cohere", api_key="co-key", http_client=http
        )
        co_dec = await disc.discover_provider_models(
            capability="decisions", provider_preset="cohere", http_client=http
        )
        assert co_rr.ok and [m.id for m in co_rr.models] == ["rerank-v3.5"]
        assert co_emb.ok and [m.id for m in co_emb.models] == ["embed-v4.0"]
        assert co_emb.endpoint_url == "https://api.cohere.com/v1/models?endpoint=embed"
        assert co_llm.ok and [m.id for m in co_llm.models] == ["command-a"]
        assert co_llm.endpoint_url == "https://api.cohere.com/v1/models?endpoint=chat"
        assert co_dec.ok and co_dec.models == [] and co_dec.manual_entry_allowed is True


async def test_local_providers_jina_voyage_custom_errors_and_fastembed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if url == "http://localhost:11434/api/tags":
            return httpx.Response(
                200,
                json={
                    "models": [
                        {
                            "name": "llama3.2:latest",
                            "model": "llama3.2:latest",
                            "details": {"family": "llama", "parameter_size": "3B"},
                        },
                        {
                            "name": "nomic-embed-text:latest",
                            "model": "nomic-embed-text:latest",
                            "details": {"family": "nomic-bert", "parameter_size": "137M"},
                        },
                    ]
                },
            )
        if url == "http://localhost:11435/api/tags":
            return httpx.Response(404)
        if url == "http://localhost:11435/v1/models":
            return httpx.Response(200, json={"data": [{"id": "mxbai-embed-large"}]})
        if url == "http://localhost:8000/v1/models":
            return httpx.Response(
                200, json={"data": [{"id": "BAAI/bge-m3", "max_model_len": 8192}]}
            )
        if url == "http://localhost:1234/v1/models":
            return httpx.Response(200, json={"data": [{"id": "qwen2.5-7b-instruct"}]})
        if url == "http://localhost:8080/info":
            return httpx.Response(
                200,
                json={
                    "model_id": "BAAI/bge-reranker-large",
                    "model_type": {"reranker": {}},
                    "max_input_length": 512,
                    "version": "1.6.0",
                },
            )
        if "api.voyageai.com" in url or "api.jina.ai" in url or "custom-nocat" in url:
            return httpx.Response(404)
        if "custom-auth" in url:
            return httpx.Response(401)
        if "custom-forbid" in url:
            return httpx.Response(403)
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        ol = await disc.discover_provider_models(
            capability="embedding", provider_preset="ollama", http_client=http
        )
        assert ol.ok and ol.models[0].id == "nomic-embed-text:latest"
        assert ol.models[0].description == "nomic-bert · 137M"

        ol_fb = await disc.discover_provider_models(
            capability="embedding",
            provider_preset="ollama",
            base_url="http://localhost:11435/v1",
            http_client=http,
        )
        assert ol_fb.ok and [m.id for m in ol_fb.models] == ["mxbai-embed-large"]

        vl = await disc.discover_provider_models(
            capability="embedding", provider_preset="vllm", http_client=http
        )
        assert vl.ok and vl.models[0].context_length == 8192

        lms = await disc.discover_provider_models(
            capability="llm", provider_preset="lm_studio", http_client=http
        )
        assert lms.ok and [m.id for m in lms.models] == ["qwen2.5-7b-instruct"]

        tei = await disc.discover_provider_models(
            capability="rerank", provider_preset="tei", http_client=http
        )
        assert tei.ok and tei.models[0].id == "BAAI/bge-reranker-large"
        assert tei.models[0].capabilities == ("rerank",) and tei.models[0].context_length == 512

        for preset in ("jina", "voyage"):
            res = await disc.discover_provider_models(
                capability="embedding", provider_preset=preset, http_client=http
            )
            assert res.ok is True and res.models == [] and res.manual_entry_allowed is True
            assert res.status_code == 404

        cust_404 = await disc.discover_provider_models(
            capability="embedding",
            provider_preset="custom",
            base_url="https://custom-nocat.example.com/v1",
            http_client=http,
        )
        assert cust_404.ok is True and cust_404.manual_entry_allowed is True
        assert cust_404.status_code == 404

        for host, code in (("custom-auth", 401), ("custom-forbid", 403)):
            cust_err = await disc.discover_provider_models(
                capability="embedding",
                provider_preset="custom",
                base_url=f"https://{host}.example.com/v1",
                http_client=http,
            )
            assert cust_err.ok is False and cust_err.status_code == code
            assert cust_err.manual_entry_allowed is True
            assert cust_err.error and "Add an API key" in cust_err.error

    fake_fe = SimpleNamespace(
        TextEmbedding=SimpleNamespace(
            list_supported_models=lambda: [
                {"model": "BAAI/bge-small-en-v1.5", "dim": 384, "description": "Fast ONNX model"}
            ]
        )
    )
    monkeypatch.setattr(disc.importlib, "import_module", lambda name: fake_fe)
    fe_res = await disc.discover_provider_models(
        capability="embedding", provider_preset="fastembed"
    )
    assert fe_res.ok and len(fe_res.models) == 1
    assert fe_res.models[0].id == "BAAI/bge-small-en-v1.5" and fe_res.models[0].dimensions == 384


async def test_ttl_cache_refresh_ssrf_blocking_and_vault_secret_isolation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hits = 0

    def handler(_req: httpx.Request) -> httpx.Response:
        nonlocal hits
        hits += 1
        return httpx.Response(200, json={"data": [{"id": f"openai/model-{hits}"}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        r1 = await disc.discover_provider_models(
            capability="llm", provider_preset="openrouter", http_client=http, ttl_seconds=60.0
        )
        r2 = await disc.discover_provider_models(
            capability="llm", provider_preset="openrouter", http_client=http, ttl_seconds=60.0
        )
        r3 = await disc.discover_provider_models(
            capability="llm",
            provider_preset="openrouter",
            refresh=True,
            http_client=http,
            ttl_seconds=60.0,
        )
        assert hits == 2
        assert r1.cached is False and r2.cached is True and r3.cached is False
        assert r2.models[0].id == "openai/model-1" and r3.models[0].id == "openai/model-2"

    # SSRF must block BEFORE any vault lookup or outbound HTTP call.
    vault_reads = 0
    http_calls = 0

    class _CountingVault(_SessionVault):
        async def get(self, name: str) -> str | None:
            nonlocal vault_reads
            vault_reads += 1
            return await super().get(name)

        async def get_in_session(self, s: Any, name: str) -> str | None:
            nonlocal vault_reads
            vault_reads += 1
            return await super().get_in_session(s, name)

    def _boom(_req: httpx.Request) -> httpx.Response:
        nonlocal http_calls
        http_calls += 1
        raise AssertionError("HTTP should never be called when SSRF blocks")

    h = _DiscoveryHarness(vault=_CountingVault({"cache.embedding.r0": "sk-vault-secret-1234"}))
    h.install(monkeypatch)
    async with httpx.AsyncClient(transport=httpx.MockTransport(_boom)) as http:
        req = md.ModelDiscoveryRequest(
            capability="embedding",
            provider_preset="ollama",
            base_url="http://127.0.0.1:11434/v1",
            api_key=SecretStr("sk-inline-secret+slash/99"),
        )
        res = await disc.discover_models(
            h.repo, h.vault, _ADMIN, req, allow_private_endpoints=False, http_client=http
        )
        assert res.ok is False and res.error and "private" in res.error.lower()
        assert http_calls == 0 and vault_reads == 0
        assert "sk-inline-secret" not in res.error
        assert quote("sk-inline-secret+slash/99", safe="") not in res.error

        opens_before = h.session_opens
        probe_res = await probes.test_model_connection(
            h.repo,
            h.vault,
            _ADMIN,
            md.ModelConnectionTestRequest(
                capability="embedding",
                provider_preset="ollama",
                backend="openai_compat",
                base_url="http://127.0.0.1:11434/v1",
                model="nomic-embed-text",
            ),
            allow_private_endpoints=False,
            http_client=http,
        )
        assert probe_res.ok is False and probe_res.error and "private" in probe_res.error.lower()
        assert http_calls == 0 and vault_reads == 0 and h.session_opens == opens_before + 1


async def test_capability_live_connection_probes(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        body: dict[str, Any] = json.loads(req.content) if req.content else {}
        if url.endswith("/v1/embeddings"):
            return httpx.Response(
                200,
                json={"data": [{"index": 0, "embedding": [0.1] * 384}]},
            )
        if url.endswith("/v1/rerank"):
            return httpx.Response(
                200,
                json={
                    "results": [
                        {"index": 0, "relevance_score": 0.94},
                        {"index": 1, "relevance_score": 0.12},
                    ]
                },
            )
        if url.endswith("/api/alpha/decisions"):
            qs = body.get("questions", {})
            if "selection" in qs:
                return httpx.Response(
                    200,
                    json={
                        "model": "typesafe/jev-1.14",
                        "answers": {
                            "selection": {
                                "type": "choice",
                                "choice": "fast",
                                "probabilities": {"fast": 0.9, "slow": 0.1},
                                "confidence": 0.8,
                            },
                            "score": {"type": "noul", "noul": 0.88},
                        },
                    },
                )
            return httpx.Response(
                200,
                json={
                    "model": "typesafe/jev-1.14",
                    "answers": {
                        "volatility": {
                            "type": "choice",
                            "choice": "evergreen",
                            "probabilities": {"evergreen": 0.95, "realtime": 0.05},
                            "confidence": 0.9,
                        },
                        "cacheable": {"type": "noul", "noul": 0.92},
                        "sub_category": {
                            "type": "choice",
                            "choice": "encyclopedic",
                            "probabilities": {"encyclopedic": 0.95, "documentation": 0.05},
                            "confidence": 0.9,
                        },
                    },
                },
            )
        if url.endswith("/v1/chat/completions"):
            return httpx.Response(
                200,
                json={"id": "chat-1", "choices": [{"message": {"content": "ok"}}]},
            )
        return httpx.Response(404)

    h = _DiscoveryHarness()
    h.install(monkeypatch)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        emb = await probes.test_model_connection(
            h.repo,
            h.vault,
            _ADMIN,
            md.ModelConnectionTestRequest(
                capability="embedding",
                provider_preset="openai",
                backend="openai_compat",
                base_url="https://api.openai.com/v1",
                model="text-embedding-3-small",
                dimensions=512,
                api_key=SecretStr("sk-emb-1234567890"),
            ),
            http_client=http,
        )
        assert emb.ok is True and emb.dimensions == 384 and emb.configured_dimensions == 512
        assert emb.dimension_mismatch is True and emb.details and "mismatch" in emb.details.lower()

        rr = await probes.test_model_connection(
            h.repo,
            h.vault,
            _ADMIN,
            md.ModelConnectionTestRequest(
                capability="rerank",
                provider_preset="custom",
                backend="openai_compat",
                base_url="https://rerank.example.com/v1",
                model="bge-reranker",
                query="python asyncio",
                documents=["asyncio guide", "cooking recipes"],
            ),
            http_client=http,
        )
        assert rr.ok is True and rr.score == 0.94

        dec_h = await probes.test_model_connection(
            h.repo,
            h.vault,
            _ADMIN,
            md.ModelConnectionTestRequest(
                capability="decisions", backend="heuristic", query="capital of France"
            ),
            http_client=http,
        )
        assert dec_h.ok is True and dec_h.decision and dec_h.decision["source"] == "heuristic"

        dec_custom = await probes.test_model_connection(
            h.repo,
            h.vault,
            _ADMIN,
            md.ModelConnectionTestRequest(
                capability="decisions",
                provider_preset="openrouter",
                backend="systemone_http",
                base_url="https://openrouter.ai",
                model="typesafe/jev-1.14",
                query="route query",
                choices=["fast", "slow"],
                api_key=SecretStr("sk-or-1234567890"),
            ),
            http_client=http,
        )
        assert dec_custom.ok is True and dec_custom.score == 0.8
        assert dec_custom.decision and dec_custom.decision["selection"]["choice"] == "fast"

        llm = await probes.test_model_connection(
            h.repo,
            h.vault,
            _ADMIN,
            md.ModelConnectionTestRequest(
                capability="llm",
                provider_preset="openai",
                backend="openai_compat",
                base_url="https://api.openai.com/v1",
                model="gpt-4o-mini",
                api_key=SecretStr("sk-llm-1234567890"),
            ),
            http_client=http,
        )
        assert llm.ok is True and llm.details and "gpt-4o-mini" in llm.details

        # SSRF blocked on probe
        blocked = await probes.test_model_connection(
            h.repo,
            h.vault,
            _ADMIN,
            md.ModelConnectionTestRequest(
                capability="llm",
                provider_preset="ollama",
                backend="openai_compat",
                base_url="http://127.0.0.1:11434/v1",
                model="llama3.2",
            ),
            allow_private_endpoints=False,
            http_client=http,
        )
        assert blocked.ok is False and blocked.error and "private" in blocked.error.lower()


async def test_probe_systemone_decisions_paths(monkeypatch: pytest.MonkeyPatch) -> None:
    """Default systemone_http decisions probe covers success, init-None, and classify errors."""
    h = _DiscoveryHarness()
    h.install(monkeypatch)
    closed = 0

    class _FakeClassifier:
        def __init__(self, *, fail: bool = False) -> None:
            self._fail = fail

        async def classify(
            self, _query: str, *, policy: cm.EffectiveCachePolicy
        ) -> cc.JevClassificationResult:
            del policy
            if self._fail:
                raise RuntimeError("classifier upstream down")
            return cc.JevClassificationResult(
                category=cm.CacheVolatilityTier.EVERGREEN,
                sub_category="reference",
                recommended_ttl_seconds=86400,
                confidence=0.92,
                source=cm.ClassifierBackendKind.SYSTEMONE_HTTP,
                reason="evergreen reference query",
                cacheable=True,
                cacheable_score=0.88,
                model="typesafe/jev-1.14",
            )

        async def aclose(self) -> None:
            nonlocal closed
            closed += 1

    req = md.ModelConnectionTestRequest(
        capability="decisions",
        provider_preset="openrouter",
        backend="systemone_http",
        base_url="https://openrouter.ai",
        model="typesafe/jev-1.14",
        query="what is HTTP/2?",
        api_key=SecretStr("sk-or-1234567890"),
    )

    monkeypatch.setattr(
        probes.reg, "build_decisions_classifier_from_binding", lambda *_a, **_kw: _FakeClassifier()
    )
    ok_res = await probes.test_model_connection(h.repo, h.vault, _ADMIN, req)
    assert ok_res.ok is True and ok_res.score == 0.88
    assert ok_res.decision and ok_res.decision["model"] == "typesafe/jev-1.14"
    assert closed == 1

    monkeypatch.setattr(
        probes.reg,
        "build_decisions_classifier_from_binding",
        lambda *_a, **_kw: _FakeClassifier(fail=True),
    )
    err_res = await probes.test_model_connection(h.repo, h.vault, _ADMIN, req)
    assert err_res.ok is False and err_res.error and "RuntimeError" in err_res.error
    assert closed == 2

    monkeypatch.setattr(
        probes.reg, "build_decisions_classifier_from_binding", lambda *_a, **_kw: None
    )
    none_res = await probes.test_model_connection(h.repo, h.vault, _ADMIN, req)
    assert none_res.ok is False and none_res.error and "initialized" in none_res.error.lower()


async def test_project_scope_never_reads_or_sends_system_vault_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Project-only discover & test-connection must NEVER read or send system vault keys."""
    sys_secret = "sk-system-only-vault-secret-9999"
    prj_secret = "sk-project-own-vault-secret-7777"
    pid = uuid4()
    vault_reads: list[str] = []
    seen_auth: list[str | None] = []

    class _TrackingVault(_SessionVault):
        async def get(self, name: str) -> str | None:
            vault_reads.append(name)
            return await super().get(name)

        async def get_in_session(self, s: Any, name: str) -> str | None:
            vault_reads.append(name)
            return await super().get_in_session(s, name)

    h = _DiscoveryHarness(vault=_TrackingVault())
    reg_svc = h.install(monkeypatch)
    await reg_svc.update_system_models(
        _ADMIN,
        mr.SystemModelsConfigUpdate(
            expected_revision=0,
            embedding=mr.CapabilityBindingUpdate(
                enabled=True,
                provider_preset="openai",
                backend="openai_compat",
                base_url="https://api.openai.com/v1",
                model="text-embedding-3-small",
                api_key=SecretStr(sys_secret),
            ),
        ),
    )
    vault_reads.clear()

    def handler(req: httpx.Request) -> httpx.Response:
        seen_auth.append(req.headers.get("authorization"))
        if str(req.url).endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": "text-embedding-3-small"}]})
        return httpx.Response(200, json={"data": [{"index": 0, "embedding": [0.1, 0.2]}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        d_res = await disc.discover_models(
            h.repo,
            h.vault,
            _ADMIN,
            md.ModelDiscoveryRequest(
                capability="embedding",
                provider_preset="openai",
                base_url="https://api.openai.com/v1",
                project_id=pid,
            ),
            http_client=http,
        )
        p_res = await probes.test_model_connection(
            h.repo,
            h.vault,
            _ADMIN,
            md.ModelConnectionTestRequest(capability="embedding", project_id=pid),
            http_client=http,
        )
        assert d_res.ok is True and p_res.ok is True
        assert vault_reads == []
        assert seen_auth == [None, None]

        # When the project configures its own override + project vault key, ONLY project key loads.
        await reg_svc.update_project_models(
            _ADMIN,
            pid,
            mr.ProjectModelsOverrideUpdate(
                expected_revision=0,
                embedding=mr.CapabilityBindingUpdate(
                    enabled=True,
                    provider_preset="openai",
                    backend="openai_compat",
                    base_url="https://api.openai.com/v1",
                    model="text-embedding-3-small",
                    api_key=SecretStr(prj_secret),
                ),
            ),
        )
        vault_reads.clear()
        seen_auth.clear()
        p_own = await probes.test_model_connection(
            h.repo,
            h.vault,
            _ADMIN,
            md.ModelConnectionTestRequest(capability="embedding", project_id=pid),
            http_client=http,
        )
        assert p_own.ok is True and seen_auth == [f"Bearer {prj_secret}"]
        assert all(str(pid) in slot for slot in vault_reads)


async def test_decision_echo_and_discovery_text_secret_scrubbing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Upstream secret echoes in decision answers and discovery metadata are scrubbed & bounded."""
    vault_sec = "sk-vault-bearer-echo-123456"
    h = _DiscoveryHarness()
    reg_svc = h.install(monkeypatch)
    await reg_svc.update_system_models(
        _ADMIN,
        mr.SystemModelsConfigUpdate(
            expected_revision=0,
            decisions=mr.CapabilityBindingUpdate(
                enabled=True,
                provider_preset="openrouter",
                backend="systemone_http",
                base_url="https://openrouter.ai",
                model="typesafe/jev-1.14",
                api_key=SecretStr(vault_sec),
            ),
        ),
    )

    def handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if url.endswith("/api/alpha/decisions"):
            deep = {"a": {"b": {"c": {"d": {"e": f"nested {vault_sec}"}}}}}
            many = {f"k{i}": i for i in range(40)}
            return httpx.Response(
                200,
                json={
                    "model": "typesafe/jev-1.14",
                    "answers": {
                        "selection": {
                            "type": "choice",
                            "choice": f"fast {vault_sec}",
                            "confidence": 0.9,
                            f"hdr_{vault_sec}": [f"echo {vault_sec}", "x" * 700],
                        },
                        "deep": deep,
                        **many,
                    },
                },
            )
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "id": "openai/gpt-4o-mini",
                        "name": f"GPT-4o Mini {vault_sec}",
                        "description": f"Echoed token {vault_sec}",
                    }
                ]
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        prb = await probes.test_model_connection(
            h.repo,
            h.vault,
            _ADMIN,
            md.ModelConnectionTestRequest(
                capability="decisions", query="route", choices=["fast", "slow"]
            ),
            http_client=http,
        )
        assert prb.ok is True and prb.decision is not None
        dumped = json.dumps(prb.decision)
        assert vault_sec not in dumped and "[REDACTED]" in dumped
        assert len(prb.decision) <= 32
        sel = prb.decision["selection"]
        assert any(isinstance(v, list) and len(v[1]) <= 512 for v in sel.values())
        assert "[TRUNCATED]" in dumped

        d_res = await disc.discover_provider_models(
            capability="llm", provider_preset="openrouter", api_key=vault_sec, http_client=http
        )
        assert d_res.ok is True and len(d_res.models) == 1
        assert vault_sec not in d_res.models[0].name
        assert d_res.models[0].description and vault_sec not in d_res.models[0].description
        assert "[REDACTED]" in d_res.models[0].name


async def test_probe_edge_cases_empty_vector_llm_modelless_and_http200_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Empty embedding vector, model-less LLM probe, and HTTP 200 error payloads fail cleanly."""
    seen_urls: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        seen_urls.append(f"{req.method} {url}")
        if url.endswith("/v1/embeddings"):
            return httpx.Response(200, json={"data": [{"index": 0, "embedding": []}]})
        if url == "https://openrouter.ai/api/v1/models":
            return httpx.Response(200, json={"data": [{"id": "openai/gpt-4o-mini"}]})
        if url == "https://api.cohere.com/v1/models":
            return httpx.Response(200, json={"models": [{"name": "command-a"}]})
        if url == "https://bad-cat.example.com/v1/models":
            return httpx.Response(200, json={"unexpected": True})
        if url == "https://err-llm.example.com/v1/chat/completions":
            return httpx.Response(200, json={"error": {"message": "bad key"}})
        if url == "https://no-choices.example.com/v1/chat/completions":
            return httpx.Response(200, json={"id": "c-1"})
        return httpx.Response(404)

    h = _DiscoveryHarness()
    h.install(monkeypatch)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        empty_emb = await probes.test_model_connection(
            h.repo,
            h.vault,
            _ADMIN,
            md.ModelConnectionTestRequest(
                capability="embedding",
                provider_preset="openai",
                backend="openai_compat",
                base_url="https://api.openai.com/v1",
                model="text-embedding-3-small",
            ),
            http_client=http,
        )
        assert empty_emb.ok is False and empty_emb.error
        assert "valueerror" in empty_emb.error.lower()

        class _EmptyEmbedder:
            async def embed(self, _texts: list[str]) -> list[list[float]]:
                return [[]]

            async def aclose(self) -> None:
                return None

        monkeypatch.setattr(
            probes.reg, "build_embedder_from_binding", lambda *_a, **_kw: _EmptyEmbedder()
        )
        stub_empty = await probes.test_model_connection(
            h.repo,
            h.vault,
            _ADMIN,
            md.ModelConnectionTestRequest(
                capability="embedding",
                provider_preset="openai",
                backend="openai_compat",
                base_url="https://api.openai.com/v1",
                model="text-embedding-3-small",
            ),
            http_client=http,
        )
        assert stub_empty.ok is False and stub_empty.error
        assert "empty vector" in stub_empty.error.lower()

        llm_cat = await probes.test_model_connection(
            h.repo,
            h.vault,
            _ADMIN,
            md.ModelConnectionTestRequest(
                capability="llm",
                provider_preset="openrouter",
                backend="openai_compat",
                base_url="https://openrouter.ai",
                model=None,
            ),
            http_client=http,
        )
        assert llm_cat.ok is True and llm_cat.details and "catalog" in llm_cat.details
        assert "GET https://openrouter.ai/api/v1/models" in seen_urls

        co_cat = await probes.test_model_connection(
            h.repo,
            h.vault,
            _ADMIN,
            md.ModelConnectionTestRequest(
                capability="llm",
                provider_preset="cohere",
                backend="openai_compat",
                base_url=None,
                model=None,
            ),
            http_client=http,
        )
        assert co_cat.ok is True and co_cat.details and "catalog" in co_cat.details
        assert "GET https://api.cohere.com/v1/models" in seen_urls

        bad_cat = await probes.test_model_connection(
            h.repo,
            h.vault,
            _ADMIN,
            md.ModelConnectionTestRequest(
                capability="llm",
                provider_preset="custom",
                backend="openai_compat",
                base_url="https://bad-cat.example.com",
                model=None,
            ),
            http_client=http,
        )
        assert bad_cat.ok is False and bad_cat.error and "models list" in bad_cat.error.lower()

        err_200 = await probes.test_model_connection(
            h.repo,
            h.vault,
            _ADMIN,
            md.ModelConnectionTestRequest(
                capability="llm",
                provider_preset="custom",
                backend="openai_compat",
                base_url="https://err-llm.example.com/v1",
                model="gpt-4o-mini",
            ),
            http_client=http,
        )
        assert err_200.ok is False and err_200.error and "error payload" in err_200.error.lower()

        no_ch = await probes.test_model_connection(
            h.repo,
            h.vault,
            _ADMIN,
            md.ModelConnectionTestRequest(
                capability="llm",
                provider_preset="custom",
                backend="openai_compat",
                base_url="https://no-choices.example.com/v1/chat/completions",
                model="gpt-4o-mini",
            ),
            http_client=http,
        )
        assert no_ch.ok is False and no_ch.error and "choices" in no_ch.error.lower()


async def test_discovery_custom_v1_fallback_bounds_and_helper_coverage() -> None:
    """Custom /v1/models fallback, 2 MiB & 500-model bounds, network errors, cache eviction, TEI."""

    def handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if url == "https://custom-fb.example.com/models":
            return httpx.Response(404)
        if url == "https://custom-fb.example.com/v1/models":
            return httpx.Response(200, json={"data": [{"id": "custom/embed-v1"}]})
        if url == "https://huge-cat.example.com/v1/models":
            return httpx.Response(200, content=b"{" + (b" " * (2 * 1024 * 1024 + 32)) + b"}")
        if url == "https://many-cat.example.com/v1/models":
            items = [{"id": f"m-{i:04d}"} for i in range(520, 0, -1)]
            return httpx.Response(200, json={"data": items})
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        fb = await disc.discover_provider_models(
            capability="embedding",
            provider_preset="custom",
            base_url="https://custom-fb.example.com",
            http_client=http,
        )
        assert fb.ok is True and [m.id for m in fb.models] == ["custom/embed-v1"]
        assert fb.endpoint_url == "https://custom-fb.example.com/v1/models"

        huge = await disc.discover_provider_models(
            capability="llm",
            provider_preset="custom",
            base_url="https://huge-cat.example.com/v1",
            http_client=http,
        )
        assert huge.ok is False and huge.error and "2 MiB" in huge.error

        many = await disc.discover_provider_models(
            capability="llm",
            provider_preset="custom",
            base_url="https://many-cat.example.com/v1",
            http_client=http,
        )
        assert many.ok is True and len(many.models) == 500
        assert many.models[0].id == "m-0001" and many.models[-1].id == "m-0500"

    # _network_error_message branches
    assert "Timed out" in disc._network_error_message(httpx.ReadTimeout("slow"), ())
    assert "Could not connect" in disc._network_error_message(httpx.ConnectError("refused"), ())
    assert "ValueError" in disc._network_error_message(ValueError("bad"), ())

    # _cache_put eviction & ttl <= 0 no-op
    sample = md.ModelDiscoveryResponse(
        ok=True,
        models=[],
        provider_preset="openai",
        capability="llm",
        endpoint_url="https://api.openai.com/v1/models",
        fetched_at=datetime.now(UTC),
    )
    disc.clear_discovery_cache()
    disc._cache_put(("llm", "openai", "u0", "anon"), sample, 0.0)
    assert len(disc._DISCOVERY_CACHE) == 0
    for i in range(disc._MAX_CACHE_ENTRIES):
        key = ("llm", "openai", f"u-{i}", "anon")
        disc._DISCOVERY_CACHE[key] = disc._CacheEntry(
            expires_at=(0.0 if i == 0 else 1e12), response=sample
        )
    disc._cache_put(("llm", "openai", "u-new-1", "anon"), sample, 60.0)
    assert ("llm", "openai", "u-0", "anon") not in disc._DISCOVERY_CACHE
    assert len(disc._DISCOVERY_CACHE) == disc._MAX_CACHE_ENTRIES
    disc._cache_put(("llm", "openai", "u-new-2", "anon"), sample, 60.0)
    assert ("llm", "openai", "u-1", "anon") not in disc._DISCOVERY_CACHE
    assert len(disc._DISCOVERY_CACHE) == disc._MAX_CACHE_ENTRIES

    # _parse_tei branches
    assert disc._parse_tei("not-a-dict", "embedding") == []
    assert disc._parse_tei({}, "embedding") == []
    tei_emb = disc._parse_tei(
        {"model_id": "BAAI/bge-small", "model_type": {"embedding": {}}, "version": "1.5"},
        "embedding",
    )
    assert len(tei_emb) == 1 and tei_emb[0].capabilities == ("embedding",)
    assert tei_emb[0].description == "TEI 1.5"
    tei_rr = disc._parse_tei(
        {"model_id": "BAAI/bge-reranker", "model_type": {"reranker": {}}}, "rerank"
    )
    assert len(tei_rr) == 1 and tei_rr[0].capabilities == ("rerank",)
