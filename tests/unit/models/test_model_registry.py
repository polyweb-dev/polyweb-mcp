"""Unit tests for Model Registry Pydantic domain contracts and provider presets."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import SecretStr, ValidationError

from polyweb.adapters import cache_classifier as cc
from polyweb.adapters import cache_embedding as ce
from polyweb.models import model_registry as mr


def _bind(**kw: Any) -> mr.CapabilityBindingUpdate:
    return mr.CapabilityBindingUpdate.model_validate(kw)


def test_presets_and_domain_contracts() -> None:
    expected = {
        "openrouter",
        "google_gemini",
        "openai",
        "cohere",
        "jina",
        "voyage",
        "ollama",
        "vllm",
        "lm_studio",
        "tei",
        "fastembed",
        "local_systemone",
        "custom",
    }
    assert {p.id for p in mr.MODEL_PROVIDER_PRESETS} == expected
    or_preset = mr.get_provider_preset("openrouter")
    assert or_preset.protocol_for("decisions") == "systemone_http"
    assert or_preset.default_base_url == "https://openrouter.ai/api/v1"
    assert or_preset.base_url_for("embedding") == "https://openrouter.ai/api/v1"
    assert or_preset.base_url_for("decisions") == "https://openrouter.ai"
    emb_url = or_preset.base_url_for("embedding") or ""
    dec_url = or_preset.base_url_for("decisions") or ""
    assert ce._embedding_urls(emb_url)[0] == "https://openrouter.ai/api/v1/embeddings"
    dec_ep = cc._resolve_endpoint(dec_url, allow_private=False)
    assert dec_ep == "https://openrouter.ai/api/alpha/decisions"
    assert mr.get_provider_preset("cohere").protocol_for("rerank") == "cohere_v2"
    assert mr.get_provider_preset("ollama").supports_keyless is True
    assert mr.get_provider_preset("openai").requires_api_key is True
    assert all(not hasattr(p, "models") for p in mr.MODEL_PROVIDER_PRESETS)
    assert mr.make_api_key_hint(None) is None
    assert mr.make_api_key_hint("short") == "****"
    assert mr.make_api_key_hint("sk-proj-1234567890abcd") == "****abcd"

    upd = _bind(
        enabled=True,
        provider_preset="ollama",
        backend="openai_compat",
        base_url="http://localhost:11434/v1",
        api_key="sk-123456789012",
    )
    assert upd.deployment_mode == "local"
    with pytest.raises(ValidationError) as err:
        _bind(api_key="sk-secret-with space")
    assert "sk-secret-with space" not in str(err.value)
    with pytest.raises(ValidationError):
        _bind(api_key=SecretStr("sk-123456789012"), clear_api_key=True)
    with pytest.raises(ValidationError):
        mr.SystemModelsConfigUpdate(expected_revision=0)
    with pytest.raises(ValidationError):
        mr.SystemModelsConfigUpdate(
            expected_revision=0, rerank=_bind(enabled=True, backend="fastembed")
        )
    with pytest.raises(ValidationError):
        mr.ProjectModelsOverrideUpdate(
            expected_revision=0, rerank=_bind(enabled=True, backend="tei", dimensions=512)
        )
    with pytest.raises(ValidationError):
        mr.ProjectModelsOverrideUpdate(expected_revision=0)
    with pytest.raises(ValidationError):
        mr.SystemModelsConfigUpdate.model_validate({"expected_revision": 0, "embedding": None})
