"""Pure Pydantic wire contracts for dynamic model discovery and live capability probes."""

from __future__ import annotations

from typing import Any, Self
from uuid import UUID

import pydantic as py

from polyweb.models import cache_admin as ca
from polyweb.models import model_registry as mr


class SystemModelsConfigResponse(mr.SystemModelsConfig):
    """System-wide capability bindings together with backend-supplied provider presets."""

    presets: list[mr.ModelProviderPreset] = py.Field(
        default_factory=lambda: list(mr.MODEL_PROVIDER_PRESETS)
    )


class DiscoveredModel(ca.AdminBaseModel):
    """Normalized model metadata returned by dynamic provider catalog discovery."""

    id: ca.ModelId
    name: str = py.Field(min_length=1, max_length=256)
    provider: str = py.Field(min_length=1, max_length=64)
    description: str | None = py.Field(default=None, max_length=2048)
    context_length: py.StrictInt | None = py.Field(default=None, ge=1)
    dimensions: py.StrictInt | None = py.Field(default=None, ge=1)
    pricing: dict[str, str] | None = None
    capabilities: tuple[mr.CapabilitySlot, ...] = ()
    raw_id: str = py.Field(min_length=1, max_length=256)


class ModelDiscoveryRequest(ca.AdminBaseModel):
    """Request to dynamically discover models from a cloud, local, or custom provider."""

    capability: mr.CapabilitySlot
    provider_preset: mr.ProviderPresetId = "custom"
    deployment_mode: mr.DeploymentMode | None = None
    base_url: ca.ModelEndpointUrl = None
    api_key: ca.ApiKeySecret = None
    refresh: py.StrictBool = False
    project_id: UUID | None = None

    @py.model_validator(mode="before")
    @classmethod
    def _mask_secret_input(cls, data: object) -> object:
        return mr.mask_api_key_payload(data, title="model_discovery")


class ModelDiscoveryResponse(ca.AdminBaseModel):
    """Structured outcome of a live provider model catalog discovery request."""

    ok: py.StrictBool
    models: list[DiscoveredModel] = py.Field(default_factory=list)
    provider_preset: mr.ProviderPresetId
    capability: mr.CapabilitySlot
    endpoint_url: str | None = py.Field(default=None, max_length=ca.MAX_URL_PREFIX_CHARS)
    cached: py.StrictBool = False
    fetched_at: py.AwareDatetime
    manual_entry_allowed: py.StrictBool = True
    error: str | None = py.Field(default=None, max_length=ca.MAX_DETAIL_CHARS)
    status_code: py.StrictInt | None = py.Field(default=None, ge=100, le=599)


class ModelConnectionTestRequest(ca.AdminBaseModel):
    """Draft-capable connection probe request for one capability slot."""

    capability: mr.CapabilitySlot
    provider_preset: mr.ProviderPresetId | None = None
    deployment_mode: mr.DeploymentMode | None = None
    backend: mr.ModelProtocol | None = None
    base_url: ca.ModelEndpointUrl = None
    model: ca.OptionalModelId = None
    dimensions: py.StrictInt | None = py.Field(default=None, ge=64, le=4096)
    timeout_ms: py.StrictInt | None = py.Field(default=None, ge=100, le=60000)
    api_key: ca.ApiKeySecret = None
    project_id: UUID | None = None
    query: ca.QueryText | None = None
    documents: list[ca.QueryText] | None = py.Field(default=None, min_length=1, max_length=16)
    choices: list[ca.ModelId] | None = py.Field(default=None, min_length=1, max_length=16)

    @py.model_validator(mode="before")
    @classmethod
    def _mask_secret_input(cls, data: object) -> object:
        return mr.mask_api_key_payload(data, title="model_discovery")

    @py.model_validator(mode="after")
    def _validate_slot_constraints(self) -> Self:
        mr.validate_slot_protocol(self.capability, self.backend)
        if self.capability != "embedding" and self.dimensions is not None:
            raise ValueError(f"dimensions is only valid for 'embedding', not {self.capability!r}")
        return self


class ModelConnectionTestResponse(ca.AdminBaseModel):
    """Structured result of a capability-aware live model connection probe."""

    ok: py.StrictBool
    capability: mr.CapabilitySlot
    latency_ms: ca.NonNegFloat
    dimensions: py.StrictInt | None = py.Field(default=None, ge=1)
    configured_dimensions: py.StrictInt | None = py.Field(default=None, ge=1)
    dimension_mismatch: py.StrictBool = False
    score: ca.UnitFloat | None = None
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
