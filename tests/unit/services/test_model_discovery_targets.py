"""Unit tests for model discovery URL target builders, HTTP feedback, and result scrubbing."""

from __future__ import annotations

from polyweb.models import model_discovery as md
from polyweb.services import model_discovery_targets as tgt


def test_scalar_pricing_and_url_target_builders() -> None:
    assert tgt._pos_int(128) == 128
    assert tgt._pos_int("256") is None
    assert tgt._pos_int(True) is None
    assert tgt._pos_int(0) is None
    assert tgt._pos_int("bad") is None
    assert tgt._opt_str({"a": "  ok  "}, "a") == "ok"
    assert tgt._opt_str({"a": "   "}, "a") is None
    assert tgt._clean_text("hello\n\tworld", limit=20) == "hello world"
    assert tgt._clean_text("a" * 30, limit=10) == "a" * 10
    assert tgt._normalize_pricing({"prompt": 0.1, "completion": "0.2", "bad": True}) == {
        "prompt": "0.1",
        "completion": "0.2",
    }
    assert tgt._normalize_pricing("not-a-map") is None

    assert tgt._openai_models_url("https://api.openai.com/v1") == "https://api.openai.com/v1/models"
    assert (
        tgt._gemini_models_url("https://generativelanguage.googleapis.com/v1beta/openai")
        == "https://generativelanguage.googleapis.com/v1beta/models"
    )

    or_t = tgt._build_catalog_target("openrouter", "embedding", "https://openrouter.ai/api/v1", "k")
    assert or_t.endpoint_url == "https://openrouter.ai/api/v1/embeddings/models"
    assert or_t.headers == {"Accept": "application/json", "Authorization": "Bearer k"}

    gem_ok = tgt._build_catalog_target(
        "google_gemini", "embedding", "https://generativelanguage.googleapis.com/v1beta/openai", "g"
    )
    assert gem_ok.headers == {"Accept": "application/json", "x-goog-api-key": "g"}
    gem_rr = tgt._build_catalog_target(
        "google_gemini", "rerank", "https://generativelanguage.googleapis.com/v1beta/openai", "g"
    )
    assert gem_rr.unsupported_reason is not None

    coh_ok = tgt._build_catalog_target("cohere", "rerank", "https://api.cohere.com/v2", "c")
    assert "endpoint=rerank" in coh_ok.endpoint_url
    coh_dec = tgt._build_catalog_target("cohere", "decisions", "https://api.cohere.com/v2", "c")
    assert coh_dec.unsupported_reason is not None

    ol_t = tgt._build_catalog_target("ollama", "llm", "http://localhost:11434/v1", None)
    assert ol_t.endpoint_url == "http://localhost:11434/api/tags"
    assert ol_t.fallback_url == "http://localhost:11434/v1/models"

    tei_t = tgt._build_catalog_target("tei", "embedding", "http://localhost:8080/embed", None)
    assert tei_t.endpoint_url == "http://localhost:8080/info"

    cust_t = tgt._build_catalog_target("custom", "llm", "https://custom.example", "k")
    assert cust_t.endpoint_url == "https://custom.example/models"
    assert cust_t.fallback_url == "https://custom.example/v1/models"


def test_http_error_feedback_and_model_scrubbing() -> None:
    assert tgt._http_error_feedback("openai", 401)[0] is False
    assert tgt._http_error_feedback("openai", 429)[0] is False
    assert tgt._http_error_feedback("custom", 404)[0] is True
    assert tgt._http_error_feedback("openai", 404)[0] is False
    assert tgt._http_error_feedback("openai", 503)[0] is False

    secret = "sk-top-secret-12345678"
    models = [
        md.DiscoveredModel(
            id="b-model",
            name=f"B {secret}",
            provider="custom",
            description=f"desc {secret}",
            raw_id="b-model",
        ),
        md.DiscoveredModel(
            id="a-model",
            name="A Model",
            provider="custom",
            pricing={"prompt": f"cost {secret}"},
            raw_id="a-model",
        ),
    ]
    final = tgt._finalize_models(models, preset="custom", capability="llm", secrets=(secret,))
    assert [m.id for m in final] == ["a-model", "b-model"]
    assert all(secret not in m.name for m in final)
    assert final[0].pricing is not None and secret not in final[0].pricing["prompt"]
    assert final[1].description is not None and secret not in final[1].description
