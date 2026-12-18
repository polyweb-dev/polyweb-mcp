"""Pure Pydantic wire contracts for dynamic model discovery and live capability probes."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Self
from uuid import UUID

import pydantic as py

from polyweb.models import cache_admin as ca
from polyweb.models import model_registry as mr


def _mask_api_key_payload(data: object) -> object:
    if not isinstance(data, Mapping):
        raise ca._redacted_error("input must be a valid dictionary")
    return {k: ca._mask_secret_value(v) if k == "api_key" else v for k, v in data.items()}


def _clean_sample_texts(values: list[str] | None, *, label: str) -> list[str] | None:
    if values is None:
        return None
    cleaned: list[str] = []
    for item in values:
        if not isinstance(item, str) or ca._has_control_chars(item, allow_multiline=True):
            raise ValueError(f"{label} items must be valid text without control characters")
        text = item.strip()
        if not text:
            raise ValueError(f"{label} items must not be blank")
        cleaned.append(text)
    if not cleaned:
        raise ValueError(f"{label} must contain at least one item")
    return cleaned


class SystemModelsConfigResponse(mr.SystemModelsConfig):
    """System-wide capability bindings together with backend-supplied provider presets."""

    presets: list[mr.ModelProviderPreset] = py.Field(
        default_factory=lambda: list(mr.MODEL_PROVIDER_PRESETS)
    )


class DiscoveredModel(ca._AdminBaseModel):
    """Normalized model metadata returned by dynamic provider catalog discovery."""

    id: ca._ModelId
    name: str = py.Field(min_length=1, max_length=256)
    provider: str = py.Field(min_length=1, max_length=64)
    description: str | None = py.Field(default=None, max_length=2048)
    context_length: py.StrictInt | None = py.Field(default=None, ge=1)
    dimensions: py.StrictInt | None = py.Field(default=None, ge=1)
    pricing: dict[str, str] | None = None
    capabilities: tuple[mr.CapabilitySlot, ...] = ()
    raw_id: str = py.Field(min_length=1, max_length=256)


class ModelDiscoveryRequest(ca._AdminBaseModel):
    """Request to dynamically discover models from a cloud, local, or custom provider."""

    capability: mr.CapabilitySlot
    provider_preset: mr.ProviderPresetId = "custom"
    deployment_mode: mr.DeploymentMode | None = None
    base_url: ca._EndpointUrl = None
    api_key: ca._ApiKeySecret = None
    refresh: py.StrictBool = False
    project_id: UUID | None = None

    @py.model_validator(mode="before")
    @classmethod
    def _mask_secret_input(cls, data: object) -> object:
        return _mask_api_key_payload(data)


class ModelDiscoveryResponse(ca._AdminBaseModel):
    """Structured outcome of a live provider model catalog discovery request."""

    ok: py.StrictBool
    models: list[DiscoveredModel] = py.Field(default_factory=list)
    provider_preset: mr.ProviderPresetId
    capability: mr.CapabilitySlot
    endpoint_url: str | None = None
    cached: py.StrictBool = False
    fetched_at: py.AwareDatetime
    manual_entry_allowed: py.StrictBool = True
    error: str | None = py.Field(default=None, max_length=ca.MAX_DETAIL_CHARS)
    status_code: py.StrictInt | None = py.Field(default=None, ge=100, le=599)


class ModelConnectionTestRequest(ca._AdminBaseModel):
    """Draft-capable connection probe request for one capability slot."""

    capability: mr.CapabilitySlot
    provider_preset: mr.ProviderPresetId | None = None
    deployment_mode: mr.DeploymentMode | None = None
    backend: mr.ModelProtocol | None = None
    base_url: ca._EndpointUrl = None
    model: ca._OptionalModelId = None
    dimensions: py.StrictInt | None = py.Field(default=None, ge=64, le=4096)
    timeout_ms: py.StrictInt | None = py.Field(default=None, ge=100, le=60000)
    api_key: ca._ApiKeySecret = None
    project_id: UUID | None = None
    query: ca._QueryText | None = None
    documents: list[str] | None = py.Field(default=None, max_length=16)
    choices: list[str] | None = py.Field(default=None, max_length=16)

    @py.model_validator(mode="before")
    @classmethod
    def _mask_secret_input(cls, data: object) -> object:
        return _mask_api_key_payload(data)

    @py.field_validator("documents")
    @classmethod
    def _validate_documents(cls, value: list[str] | None) -> list[str] | None:
        return _clean_sample_texts(value, label="documents")

    @py.field_validator("choices")
    @classmethod
    def _validate_choices(cls, value: list[str] | None) -> list[str] | None:
        return _clean_sample_texts(value, label="choices")

    @py.model_validator(mode="after")
    def _validate_slot_constraints(self) -> Self:
        if (
            self.backend is not None
            and self.backend not in mr.SLOT_ALLOWED_PROTOCOLS[self.capability]
        ):
            raise ValueError(
                f"backend {self.backend!r} is not valid for {self.capability!r} capability"
            )
        if self.capability != "embedding" and self.dimensions is not None:
            raise ValueError(f"dimensions is only valid for 'embedding', not {self.capability!r}")
        return self


class ModelConnectionTestResponse(ca._AdminBaseModel):
    """Structured result of a capability-aware live model connection probe."""

    ok: py.StrictBool
    capability: mr.CapabilitySlot
    latency_ms: ca._NonNegFloat
    dimensions: py.StrictInt | None = py.Field(default=None, ge=1)
    configured_dimensions: py.StrictInt | None = py.Field(default=None, ge=1)
    dimension_mismatch: py.StrictBool = False
    score: ca._UnitFloat | None = None
    decision: dict[str, Any] | None = None
    details: str | None = py.Field(default=None, max_length=ca.MAX_DETAIL_CHARS)
    error: str | None = py.Field(default=None, max_length=ca.MAX_DETAIL_CHARS)
    tested_at: py.AwareDatetime


__all__ = [
    "DiscoveredModel",
    "ModelConnectionTestRequest",
    "ModelConnectionTestResponse",
    "ModelDiscoveryRequest",
    "ModelDiscoveryResponse",
    "SystemModelsConfigResponse",
]
