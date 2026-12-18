"""Unit tests for Model Discovery wire contracts and probe context isolation."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from polyweb.models import model_discovery as md
from polyweb.models import model_registry as mr


def test_discovery_and_probe_contract_validation() -> None:
    req = md.ModelDiscoveryRequest.model_validate(
        {
            "capability": "embedding",
            "provider_preset": "openrouter",
            "api_key": "sk-or-secret-123456",
        }
    )
    assert req.api_key is not None
    assert req.api_key.get_secret_value() == "sk-or-secret-123456"
    assert "sk-or-secret-123456" not in repr(req)

    with pytest.raises(ValidationError) as err:
        md.ModelDiscoveryRequest.model_validate(
            {"capability": "embedding", "api_key": "sk-bad with space"}
        )
    assert "sk-bad with space" not in str(err.value)

    with pytest.raises(ValidationError):
        md.ModelDiscoveryRequest.model_validate("not-a-dict")

    probe = md.ModelConnectionTestRequest.model_validate(
        {
            "capability": "rerank",
            "backend": "cohere_v2",
            "documents": ["  doc one  ", "doc two"],
            "choices": [" yes ", "no"],
        }
    )
    assert probe.documents == ["doc one", "doc two"]
    assert probe.choices == ["yes", "no"]

    for bad_payload in (
        {"capability": "rerank", "documents": []},
        {"capability": "rerank", "documents": ["   "]},
        {"capability": "rerank", "documents": ["bad\x00char"]},
        {"capability": "rerank", "backend": "fastembed"},
        {"capability": "rerank", "dimensions": 512},
    ):
        with pytest.raises(ValidationError):
            md.ModelConnectionTestRequest.model_validate(bad_payload)

    assert "rerank" in mr.get_provider_preset("openrouter").supported_capabilities
    sys_resp = md.SystemModelsConfigResponse.model_validate(
        {
            "revision": 0,
            "vault_revision": 0,
            "allow_private_endpoints": True,
            "embedding": mr.CapabilityBinding(
                enabled=False, deployment_mode="custom", provider_preset="custom", backend="none"
            ),
            "rerank": mr.CapabilityBinding(
                enabled=False, deployment_mode="custom", provider_preset="custom", backend="none"
            ),
            "decisions": mr.CapabilityBinding(
                enabled=False,
                deployment_mode="local",
                provider_preset="custom",
                backend="heuristic",
            ),
            "llm": None,
        }
    )
    assert len(sys_resp.presets) == len(mr.MODEL_PROVIDER_PRESETS)
