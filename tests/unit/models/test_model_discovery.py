"""Unit tests for Model Discovery wire contracts."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from polyweb.models import cache_admin as ca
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

    for model_cls in (md.ModelDiscoveryRequest, md.ModelConnectionTestRequest):
        with pytest.raises(ValidationError) as err:
            model_cls.model_validate({"capability": "embedding", "api_key": "sk-bad with space"})
        assert "sk-bad with space" not in str(err.value)
        with pytest.raises(ValidationError):
            model_cls.model_validate("not-a-dict")
        with pytest.raises(ValidationError):
            model_cls.model_validate({"capability": "embedding", "unknown_extra": 1})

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
        {"capability": "rerank", "documents": ["x" * (ca.MAX_CLASSIFY_QUERY_CHARS + 1)]},
        {"capability": "decisions", "choices": []},
        {"capability": "decisions", "choices": ["x" * (ca.MAX_MODEL_ID_CHARS + 1)]},
        {"capability": "rerank", "backend": "fastembed"},
        {"capability": "rerank", "dimensions": 512},
    ):
        with pytest.raises(ValidationError):
            md.ModelConnectionTestRequest.model_validate(bad_payload)

    now = datetime.now(UTC)
    resp = md.ModelConnectionTestResponse(
        ok=True, capability="rerank", latency_ms=12.5, score=0.95, tested_at=now
    )
    assert resp.score == 0.95
    with pytest.raises(ValidationError):
        md.ModelConnectionTestResponse(
            ok=True, capability="rerank", latency_ms=float("nan"), tested_at=now
        )
    with pytest.raises(ValidationError):
        md.ModelConnectionTestResponse(
            ok=True, capability="rerank", latency_ms=1.0, score=float("inf"), tested_at=now
        )
    with pytest.raises(ValidationError):
        md.ModelDiscoveryResponse(
            ok=True,
            provider_preset="openai",
            capability="embedding",
            endpoint_url="https://x.io/" + "a" * ca.MAX_URL_PREFIX_CHARS,
            fetched_at=now,
        )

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
