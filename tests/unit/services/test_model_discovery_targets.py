"""Unit tests for model discovery URL target builders, HTTP feedback, and result scrubbing."""

from __future__ import annotations

import pytest

from polyweb.models import model_discovery as md
from polyweb.models import model_registry as mr
from polyweb.services import model_discovery_targets as tgt

_GEMINI_BASE = "https://generativelanguage.googleapis.com/v1beta/openai"
_GEMINI_MODELS = "https://generativelanguage.googleapis.com/v1beta/models"


def test_scalar_pricing_control_chars_and_url_normalization() -> None:
    assert tgt._pos_int(128) == 128
    assert tgt._pos_int("256") is None
    assert tgt._pos_int(True) is None
    assert tgt._pos_int(0) is None
    assert tgt._opt_str({"a": "  ok  "}, "a") == "ok"
    assert tgt._opt_str({"a": "   "}, "a") is None
    assert tgt._clean_text("hello\n\tworld", limit=20) == "hello world"
    assert tgt._clean_text("gpt-4\x00evil\x1b[31m", limit=256) == "gpt-4 evil [31m"
    assert tgt._clean_text("\x00\x01\x1b", limit=256) is None
    assert tgt._clean_text("a" * 30, limit=10) == "a" * 10
    raw_pricing = {
        "prompt": 0.1,
        "completion": "0.2",
        "bad": True,
        "input": float("nan"),
        "output": float("inf"),
    }
    assert tgt._normalize_pricing(raw_pricing) == {"prompt": "0.1", "completion": "0.2"}
    assert tgt._normalize_pricing("not-a-map") is None

    # Single-label hostnames must not be misread as path suffixes.
    assert tgt._openai_models_url("https://api.openai.com/v1") == "https://api.openai.com/v1/models"
    assert tgt._openai_models_url("http://models") == "http://models/v1/models"
    assert tgt._openai_models_url("http://v1") == "http://v1/v1/models"
    assert tgt._gemini_models_url("http://v1beta") == "http://v1beta/v1beta/models"
    assert tgt._gemini_models_url(_GEMINI_BASE) == _GEMINI_MODELS
    assert tgt._gemini_models_url(f"{_GEMINI_BASE}/embeddings") == _GEMINI_MODELS
    cust_host = tgt._build_catalog_target("custom", "llm", "http://models", None)
    assert cust_host.endpoint_url == "http://models/models"
    assert cust_host.fallback_url == "http://models/v1/models"


@pytest.mark.parametrize(
    ("preset", "cap", "url", "key", "want_ep"),
    [
        (
            "openrouter",
            "embedding",
            "https://openrouter.ai/api/v1",
            "k",
            "https://openrouter.ai/api/v1/embeddings/models",
        ),
        ("google_gemini", "embedding", f"{_GEMINI_BASE}/embeddings", "g", _GEMINI_MODELS),
        (
            "openai",
            "embedding",
            "https://api.openai.com/v1",
            "k",
            "https://api.openai.com/v1/models",
        ),
        (
            "cohere",
            "rerank",
            "https://api.cohere.com/v2/rerank",
            "c",
            "https://api.cohere.com/v1/models?endpoint=rerank",
        ),
        (
            "cohere",
            "llm",
            "https://api.cohere.com/v1/models",
            "c",
            "https://api.cohere.com/v1/models?endpoint=chat",
        ),
        ("jina", "embedding", "https://api.jina.ai/v1", "k", "https://api.jina.ai/v1/models"),
        (
            "voyage",
            "embedding",
            "https://api.voyageai.com/v1",
            "k",
            "https://api.voyageai.com/v1/models",
        ),
        ("ollama", "llm", "http://localhost:11434/v1", None, "http://localhost:11434/api/tags"),
        ("vllm", "llm", "http://localhost:8000/v1", None, "http://localhost:8000/v1/models"),
        ("lm_studio", "llm", "http://localhost:1234/v1", None, "http://localhost:1234/v1/models"),
        ("tei", "embedding", "http://localhost:8080/embed", None, "http://localhost:8080/info"),
        (
            "local_systemone",
            "decisions",
            "http://localhost:8080",
            None,
            "http://localhost:8080/models",
        ),
        ("custom", "llm", "https://custom.example", "k", "https://custom.example/models"),
    ],
)
def test_all_remote_presets_target_urls(
    preset: mr.ProviderPresetId, cap: mr.CapabilitySlot, url: str, key: str | None, want_ep: str
) -> None:
    target = tgt._build_catalog_target(preset, cap, url, key)
    assert target.unsupported_reason is None
    assert target.endpoint_url == want_ep
    if preset == "google_gemini":
        assert target.headers == {"Accept": "application/json", "x-goog-api-key": "g"}
        assert "Authorization" not in target.headers
        assert "key=" not in target.endpoint_url
    elif key is not None:
        assert target.headers == {"Accept": "application/json", "Authorization": f"Bearer {key}"}
    else:
        assert target.headers == {"Accept": "application/json"}
    if preset == "ollama":
        assert target.fallback_url == "http://localhost:11434/v1/models"
    elif preset == "local_systemone":
        assert target.fallback_url is None


def test_target_validation_unsupported_presets_and_header_guards() -> None:
    fast = tgt._build_catalog_target("fastembed", "embedding", "", None)
    assert fast.unsupported_reason is not None
    gem_rr = tgt._build_catalog_target("google_gemini", "rerank", _GEMINI_BASE, "g")
    assert gem_rr.unsupported_reason is not None
    gem_dec = tgt._build_catalog_target("google_gemini", "decisions", _GEMINI_BASE, "g")
    assert gem_dec.unsupported_reason is None
    assert gem_dec.endpoint_url == _GEMINI_MODELS
    assert gem_dec.headers == {"Accept": "application/json", "x-goog-api-key": "g"}
    coh_dec = tgt._build_catalog_target("cohere", "decisions", "https://api.cohere.com/v2", "c")
    assert coh_dec.unsupported_reason is not None

    # Blank keys omit auth headers; CRLF/whitespace keys and invalid base_urls fail closed.
    blank_open = tgt._build_catalog_target("openai", "llm", "https://api.openai.com/v1", "   ")
    assert blank_open.headers == {"Accept": "application/json"}
    blank_gem = tgt._build_catalog_target("google_gemini", "llm", _GEMINI_BASE, "")
    assert blank_gem.headers == {"Accept": "application/json"}
    with pytest.raises(ValueError):
        tgt._build_catalog_target("openai", "llm", "https://api.openai.com/v1", "bad\r\nkey")
    with pytest.raises(ValueError):
        tgt._build_catalog_target("google_gemini", "llm", _GEMINI_BASE, "bad\r\nkey")
    coh_compat = tgt._build_catalog_target(
        "cohere", "llm", "https://api.cohere.com/compatibility/v1/models", "c"
    )
    assert coh_compat.endpoint_url == "https://api.cohere.com/v1/models?endpoint=chat"
    with pytest.raises(ValueError):
        tgt._build_catalog_target("custom", "llm", "ftp://evil.example", None)
    with pytest.raises(ValueError):
        tgt._build_catalog_target("custom", "llm", "https://user:pass@evil.example/v1", None)
    with pytest.raises(ValueError):
        tgt._build_catalog_target("custom", "llm", "http://169.254.169.254/latest", None)


def test_http_error_feedback_sorting_cap_and_model_scrubbing() -> None:
    assert tgt._http_error_feedback("openai", 401)[0] is False
    assert tgt._http_error_feedback("openai", 403)[0] is False
    assert tgt._http_error_feedback("openai", 302)[0] is False
    assert "blocked for security" in tgt._http_error_feedback("openai", 302)[1]
    assert tgt._http_error_feedback("openai", 429)[0] is False
    assert tgt._http_error_feedback("custom", 404)[0] is True
    assert tgt._http_error_feedback("jina", 405)[0] is True
    assert tgt._http_error_feedback("openai", 404)[0] is False
    assert tgt._http_error_feedback("openai", 503)[0] is False

    secret = "sk-top-secret-12345678"
    models = [
        md.DiscoveredModel(
            id=f"z-{secret}",
            name=f"Z {secret}",
            provider="ollama",
            description=f"desc {secret}",
            raw_id=f"z-{secret}",
        ),
        md.DiscoveredModel(
            id="nomic-embed-text",
            name="Nomic",
            provider="ollama",
            pricing={"prompt": f"cost {secret}"},
            raw_id="nomic-embed-text",
        ),
    ]
    final = tgt._finalize_models(models, preset="ollama", capability="embedding", secrets=(secret,))
    # Ollama embedding sorting puts embedding-hint models first and scrubs all text fields.
    assert final[0].id == "nomic-embed-text"
    for m in final:
        assert secret not in m.id and secret not in m.raw_id and secret not in m.name
    assert final[0].pricing is not None and secret not in final[0].pricing["prompt"]
    assert final[1].description is not None and secret not in final[1].description

    # Cap at _MAX_DISCOVERED_MODELS (500).
    many = [
        md.DiscoveredModel(id=f"m-{i:04d}", name=f"M {i}", provider="custom", raw_id=f"m-{i:04d}")
        for i in range(tgt._MAX_DISCOVERED_MODELS + 25)
    ]
    capped = tgt._finalize_models(many, preset="custom", capability="llm", secrets=())
    assert len(capped) == tgt._MAX_DISCOVERED_MODELS
