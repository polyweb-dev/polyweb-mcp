"""Unit tests for Model Registry Pydantic domain contracts and provider presets."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import SecretStr, ValidationError

from polyweb.adapters import cache_classifier as cc
from polyweb.adapters import cache_embedding as ce
from polyweb.adapters import cache_reranker as cr
from polyweb.models import model_registry as mr
from polyweb.models.cache import RerankBackendKind


def _bind(**kw: Any) -> mr.CapabilityBindingUpdate:
    return mr.CapabilityBindingUpdate.model_validate(kw)


def test_all_presets_satisfy_capability_and_key_invariants() -> None:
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
    for preset in mr.MODEL_PROVIDER_PRESETS:
        assert not hasattr(preset, "models")
        assert preset.requires_api_key != preset.supports_keyless
        assert set(preset.capability_protocols) <= set(preset.supported_capabilities)
        for slot in preset.supported_capabilities:
            assert preset.protocol_for(slot) in mr.SLOT_ALLOWED_PROTOCOLS[slot]

    assert mr.get_provider_preset("custom").protocol_for("decisions") == "systemone_http"
    assert mr.get_provider_preset("cohere").protocol_for("rerank") == "cohere_v2"
    assert mr.get_provider_preset("ollama").supports_keyless is True
    assert mr.get_provider_preset("openai").requires_api_key is True

    with pytest.raises(ValidationError, match="invalid for 'decisions'"):
        mr.ModelProviderPreset(
            id="custom",
            label="Bad",
            deployment_mode="custom",
            protocol="openai_compat",
            discovery_strategy="custom_openai_models",
            requires_api_key=False,
            supports_keyless=True,
            supported_capabilities=("decisions",),
        )
    with pytest.raises(ValidationError, match="keyless"):
        mr.ModelProviderPreset(
            id="openai",
            label="Bad",
            deployment_mode="cloud",
            protocol="openai_compat",
            discovery_strategy="openai_models",
            requires_api_key=True,
            supports_keyless=True,
            supported_capabilities=("embedding",),
        )


def test_http_presets_resolve_valid_adapter_urls() -> None:
    or_p = mr.get_provider_preset("openrouter")
    assert or_p.default_base_url == "https://openrouter.ai/api/v1"
    assert or_p.base_url_for("embedding") == "https://openrouter.ai/api/v1"
    assert or_p.base_url_for("decisions") == "https://openrouter.ai"

    emb_expected: dict[mr.ProviderPresetId, str] = {
        "openrouter": "https://openrouter.ai/api/v1/embeddings",
        "google_gemini": "https://generativelanguage.googleapis.com/v1beta/openai/embeddings",
        "openai": "https://api.openai.com/v1/embeddings",
        "cohere": "https://api.cohere.com/compatibility/v1/embeddings",
        "jina": "https://api.jina.ai/v1/embeddings",
        "voyage": "https://api.voyageai.com/v1/embeddings",
        "ollama": "http://localhost:11434/v1/embeddings",
        "vllm": "http://localhost:8000/v1/embeddings",
        "lm_studio": "http://localhost:1234/v1/embeddings",
    }
    for pid, want in emb_expected.items():
        url = mr.get_provider_preset(pid).base_url_for("embedding")
        assert url is not None
        assert ce._embedding_urls(url)[0] == want

    assert cr._resolve_rerank_url(
        mr.get_provider_preset("cohere").base_url_for("rerank") or "",
        RerankBackendKind.COHERE_V2,
    ) == (RerankBackendKind.COHERE_V2, "https://api.cohere.com/v2/rerank")
    assert cr._resolve_rerank_url(
        mr.get_provider_preset("tei").base_url_for("rerank") or "",
        RerankBackendKind.TEI,
    ) == (RerankBackendKind.TEI, "http://localhost:8080/rerank")
    assert (
        cc._resolve_endpoint(or_p.base_url_for("decisions") or "", allow_private=False)
        == "https://openrouter.ai/api/alpha/decisions"
    )
    assert (
        cc._resolve_endpoint(
            mr.get_provider_preset("local_systemone").base_url_for("decisions") or "",
            allow_private=True,
        )
        == "http://localhost:8080/api/alpha/decisions"
    )
    gem_p = mr.get_provider_preset("google_gemini")
    assert gem_p.protocol_for("decisions") == "gemini"
    assert gem_p.base_url_for("decisions") == "https://generativelanguage.googleapis.com/v1beta"
    assert cc._resolve_gemini_endpoint(
        gem_p.base_url_for("decisions") or "", "gemini-2.5-flash", allow_private=False
    ) == (
        "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent",
        "gemini-2.5-flash",
    )


def test_secret_redaction_hints_and_extra_forbid() -> None:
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
        mr.CapabilityBindingUpdate.model_validate("not-a-dict")
    with pytest.raises(ValidationError):
        _bind(api_key=SecretStr("sk-123456789012"), clear_api_key=True)
    with pytest.raises(ValidationError):
        _bind(unknown_field="x")


def test_update_null_and_slot_validation_contracts() -> None:
    with pytest.raises(ValidationError):
        mr.SystemModelsConfigUpdate(expected_revision=0)
    with pytest.raises(ValidationError):
        mr.ProjectModelsOverrideUpdate(expected_revision=0)
    with pytest.raises(ValidationError):
        mr.SystemModelsConfigUpdate(
            expected_revision=0, rerank=_bind(enabled=True, backend="fastembed")
        )
    with pytest.raises(ValidationError):
        mr.ProjectModelsOverrideUpdate(
            expected_revision=0, rerank=_bind(enabled=True, backend="tei", dimensions=512)
        )
    with pytest.raises(ValidationError):
        mr.SystemModelsConfigUpdate.model_validate({"expected_revision": 0, "embedding": None})
    with pytest.raises(ValidationError, match="allow_private_endpoints"):
        mr.SystemModelsConfigUpdate.model_validate(
            {"expected_revision": 0, "allow_private_endpoints": None}
        )
    # System llm slot and project overrides may be explicitly cleared via null.
    sys_clear_llm = mr.SystemModelsConfigUpdate.model_validate(
        {"expected_revision": 0, "llm": None}
    )
    assert "llm" in sys_clear_llm.model_fields_set and sys_clear_llm.llm is None
    proj_reset = mr.ProjectModelsOverrideUpdate.model_validate(
        {"expected_revision": 0, "rerank": None}
    )
    assert "rerank" in proj_reset.model_fields_set and proj_reset.rerank is None
