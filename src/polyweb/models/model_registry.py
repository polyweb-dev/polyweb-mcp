"""Pure Pydantic domain contracts for Polyweb's shared Model & Intelligence Registry."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Final, Literal, Self, cast
from uuid import UUID

import pydantic as py

from polyweb.models import cache_admin as ca
from polyweb.models.cache import (
    ClassifierBackendKind,
    EmbeddingBackendKind,
    RerankBackendKind,
)

type CapabilitySlot = Literal["embedding", "rerank", "decisions", "llm"]
type ActiveCapabilitySlot = Literal["embedding", "rerank", "decisions"]
type DeploymentMode = Literal["cloud", "local", "self_hosted", "custom"]
type _P1 = Literal["none", "openai_compat", "tei", "fastembed", "cohere_v2"]
type _P2 = Literal["heuristic", "systemone_http", "systemone_mock", "gemini"]
type ModelProtocol = _P1 | _P2
type _D1 = Literal["openai_models", "openrouter_models", "cohere_models", "ollama_tags"]
type _D2 = Literal["tei_info", "fastembed_local", "static_none", "custom_openai_models"]
type DiscoveryStrategy = _D1 | _D2
type _CloudP = Literal["openrouter", "google_gemini", "openai", "cohere", "jina", "voyage"]
type _LocalP = Literal["ollama", "vllm", "lm_studio", "tei", "fastembed", "local_systemone"]
type ProviderPresetId = _CloudP | _LocalP | Literal["custom"]

CAPABILITY_SLOTS: Final[tuple[CapabilitySlot, ...]] = ("embedding", "rerank", "decisions", "llm")
ACTIVE_CAPABILITY_SLOTS: Final = ("embedding", "rerank", "decisions")
MODELS_NAMESPACE: Final[str] = "models"
SLOT_ALLOWED_PROTOCOLS: Final[dict[CapabilitySlot, frozenset[str]]] = {
    "embedding": frozenset(k.value for k in EmbeddingBackendKind),
    "rerank": frozenset(k.value for k in RerankBackendKind),
    "decisions": frozenset({"none", *(k.value for k in ClassifierBackendKind)}),
    "llm": frozenset({"none", "openai_compat"}),
}


class ModelProviderPreset(ca.AdminBaseModel):
    """Metadata describing a cloud, local, or self-hosted model provider preset."""

    id: ProviderPresetId
    label: str
    deployment_mode: DeploymentMode
    protocol: ModelProtocol
    capability_protocols: dict[CapabilitySlot, ModelProtocol] = py.Field(default_factory=dict)
    default_base_url: str | None = None
    capability_base_urls: dict[CapabilitySlot, str] = py.Field(default_factory=dict)
    discovery_strategy: DiscoveryStrategy
    requires_api_key: py.StrictBool
    supports_keyless: py.StrictBool
    docs_url: str | None = None
    api_key_url: str | None = None
    supported_capabilities: tuple[CapabilitySlot, ...]

    def protocol_for(self, slot: CapabilitySlot) -> ModelProtocol:
        return self.capability_protocols.get(slot, self.protocol)

    def base_url_for(self, slot: CapabilitySlot) -> str | None:
        return self.capability_base_urls.get(slot, self.default_base_url)

    @py.model_validator(mode="after")
    def _validate_invariants(self) -> Self:
        if self.requires_api_key and self.supports_keyless:
            raise ValueError("preset cannot both require an API key and support keyless use")
        supported = set(self.supported_capabilities)
        if not (set(self.capability_protocols) <= supported):
            raise ValueError("capability_protocols keys must be in supported_capabilities")
        for slot in self.supported_capabilities:
            proto = self.protocol_for(slot)
            if proto not in SLOT_ALLOWED_PROTOCOLS[slot]:
                raise ValueError(f"preset {self.id!r} protocol {proto!r} is invalid for {slot!r}")
        return self


_CAP_BASE_URLS: Final[dict[str, dict[str, str]]] = {
    "openrouter": {"decisions": "https://openrouter.ai"},
    "google_gemini": {
        "embedding": "https://generativelanguage.googleapis.com/v1beta/openai/embeddings",
        "decisions": "https://generativelanguage.googleapis.com/v1beta",
    },
    "cohere": {
        "embedding": "https://api.cohere.com/compatibility/v1",
        "llm": "https://api.cohere.com/compatibility/v1",
    },
}
_PRESET_ROWS: Final[tuple[str, ...]] = (
    "openrouter|OpenRouter|cloud||openrouter.ai/api/v1|openrouter_models|1|erdl|"
    "openrouter.ai/docs|openrouter.ai/keys|d=systemone_http",
    "google_gemini|Google Gemini|cloud||generativelanguage.googleapis.com/v1beta/openai||"
    "1|edl|ai.google.dev/gemini-api/docs/openai|aistudio.google.com/apikey|d=gemini",
    "openai|OpenAI|cloud||api.openai.com/v1||1|el|"
    "platform.openai.com/docs/api-reference|platform.openai.com/api-keys|",
    "cohere|Cohere|cloud||api.cohere.com|cohere_models|1|erl|"
    "docs.cohere.com|dashboard.cohere.com/api-keys|r=cohere_v2",
    "jina|Jina AI|cloud||api.jina.ai/v1||1|er|"
    "jina.ai/embeddings/|jina.ai/api-dashboard/key-manager|",
    "voyage|Voyage AI|cloud||api.voyageai.com/v1||1|er|"
    "docs.voyageai.com|dash.voyageai.com/api-keys|",
    "ollama|Ollama|local||http://localhost:11434/v1|ollama_tags|0|el|"
    "github.com/ollama/ollama/blob/main/docs/openai.md||",
    "vllm|vLLM|self_hosted||http://localhost:8000/v1||0|erl|docs.vllm.ai||",
    "lm_studio|LM Studio|local||http://localhost:1234/v1||0|el|"
    "lmstudio.ai/docs/developer/openai-compat||",
    "tei|Text Embeddings Inference (TEI)|self_hosted|tei|http://localhost:8080|tei_info|"
    "0|er|huggingface.co/docs/text-embeddings-inference||",
    "fastembed|FastEmbed (Local ONNX)|local|fastembed||fastembed_local|0|e|"
    "qdrant.github.io/fastembed/||",
    "local_systemone|Local SystemOne / Decisions|self_hosted|systemone_http|"
    "http://localhost:8080|static_none|0|d|openrouter.ai/docs||",
    "custom|Custom Endpoint|custom|||custom_openai_models|0|erdl|||d=systemone_http",
)


def _parse_preset(row: str) -> ModelProviderPreset:
    ck = {"e": "embedding", "r": "rerank", "d": "decisions", "l": "llm"}
    pid, lbl, mode, pr, u, disc, req, caps, docs, kurl, cp = row.split("|")
    u0, d0, k0 = (
        (v if v.startswith(("http://", "https://")) else f"https://{v}") if v else None
        for v in (u, docs, kurl)
    )
    a = {"id": pid, "label": lbl, "deployment_mode": mode, "protocol": pr or "openai_compat"}
    b = {"default_base_url": u0, "discovery_strategy": disc or "openai_models", "docs_url": d0}
    c = {"requires_api_key": req == "1", "supports_keyless": req != "1", "api_key_url": k0}
    cproto = {ck[k]: v for x in cp.split(",") if x for k, v in [x.split("=", 1)]}
    d = {
        "capability_protocols": cproto,
        "capability_base_urls": _CAP_BASE_URLS.get(pid, {}),
        "supported_capabilities": tuple(ck[ch] for ch in caps),
    }
    return ModelProviderPreset.model_validate(a | b | c | d)


MODEL_PROVIDER_PRESETS: Final = tuple(_parse_preset(r) for r in _PRESET_ROWS)
MODEL_PROVIDER_PRESETS_BY_ID: Final = {p.id: p for p in MODEL_PROVIDER_PRESETS}


def get_provider_preset(preset_id: ProviderPresetId) -> ModelProviderPreset:
    return MODEL_PROVIDER_PRESETS_BY_ID[preset_id]


def make_api_key_hint(secret: str | None) -> str | None:
    s = secret.strip() if secret is not None else ""
    return (f"****{s[-4:]}" if len(s) >= 12 else "****") if s else None


def mask_api_key_payload(data: object, *, title: str = "model_registry") -> dict[str, object]:
    """Mask raw api_key fields in mapping inputs before Pydantic validation runs."""

    if not isinstance(data, Mapping):
        raise ca.redacted_error("input must be a valid dictionary", title=title)
    return {k: ca.mask_secret_value(v) if k == "api_key" else v for k, v in data.items()}


def validate_slot_protocol(slot: CapabilitySlot, backend: str | None) -> None:
    """Validate that a protocol backend is permitted for the target capability slot."""

    if backend is not None and backend not in SLOT_ALLOWED_PROTOCOLS[slot]:
        raise ValueError(f"backend {backend!r} is not valid for {slot!r} capability")


class _BindingBase(ca.AdminBaseModel):
    enabled: py.StrictBool = False
    deployment_mode: DeploymentMode = "custom"
    provider_preset: ProviderPresetId = "custom"
    backend: ModelProtocol = "none"
    base_url: ca.ModelEndpointUrl = None
    model: ca.OptionalModelId = None
    dimensions: py.StrictInt | None = py.Field(default=None, ge=64, le=4096)
    timeout_ms: py.StrictInt = py.Field(default=5000, ge=100, le=60000)


class CapabilityBinding(_BindingBase):
    """Read-only binding configuration for a single capability slot."""

    api_key_configured: py.StrictBool = False
    api_key_hint: str | None = py.Field(default=None, max_length=16)
    vault_slot: str | None = py.Field(default=None, max_length=128)
    vault_origin: str | None = py.Field(default=None, max_length=512)


class CapabilityBindingUpdate(_BindingBase):
    """Write contract for a capability binding with write-only secret handling."""

    api_key: ca.ApiKeySecret = None
    clear_api_key: py.StrictBool = False

    @py.model_validator(mode="before")
    @classmethod
    def _mask_secret_input(cls, data: object) -> object:
        out = mask_api_key_payload(data)
        pid = out.get("provider_preset")
        presets_by_str = cast(Mapping[str, ModelProviderPreset], MODEL_PROVIDER_PRESETS_BY_ID)
        if (
            "deployment_mode" not in out
            and isinstance(pid, str)
            and (pr := presets_by_str.get(pid))
        ):
            out["deployment_mode"] = pr.deployment_mode
        return out

    @py.model_validator(mode="after")
    def _validate_secret_flags(self) -> Self:
        if self.clear_api_key and self.api_key is not None:
            msg = "cannot both set and clear api_key"
            raise ca.redacted_error(
                msg, loc=("clear_api_key",), input_value=True, title="model_registry"
            )
        return self


class _HasSlots(ca.AdminBaseModel):
    @py.model_validator(mode="after")
    def _check_slots(self) -> Self:
        for s in CAPABILITY_SLOTS:
            if (b := getattr(self, s)) is None:
                continue
            validate_slot_protocol(s, b.backend)
            if s != "embedding" and b.dimensions is not None:
                raise ValueError(f"dimensions is only valid for 'embedding', not {s!r}")
        return self


class _SlotRead(_HasSlots):
    revision: py.StrictInt = py.Field(default=0, ge=0)
    vault_revision: py.StrictInt = py.Field(default=0, ge=0)
    llm: CapabilityBinding | None = None

    def binding_for(self, slot: CapabilitySlot) -> CapabilityBinding | None:
        return cast(CapabilityBinding | None, getattr(self, slot))


class SystemModelsConfig(_SlotRead):
    """System-wide capability bindings and SSRF private-endpoint policy."""

    embedding: CapabilityBinding = CapabilityBinding(enabled=False, backend="none", dimensions=512)
    rerank: CapabilityBinding = py.Field(default_factory=CapabilityBinding)
    decisions: CapabilityBinding = CapabilityBinding(
        enabled=True, deployment_mode="local", backend="heuristic", timeout_ms=3000
    )
    allow_private_endpoints: py.StrictBool = True
    embedding_fingerprint: ca.ShortText | None = None


class ProjectModelsOverrideConfig(_SlotRead):
    """Project-scoped capability overrides generalizing legacy cache_models."""

    project_id: UUID
    embedding: CapabilityBinding | None = None
    rerank: CapabilityBinding | None = None
    decisions: CapabilityBinding | None = None
    system_defaults: SystemModelsConfig | None = None


class ProjectModelsOverrideUpdate(_HasSlots):
    """CAS-protected write contract for project-level capability overrides."""

    expected_revision: py.StrictInt = py.Field(ge=0)
    embedding: CapabilityBindingUpdate | None = None
    rerank: CapabilityBindingUpdate | None = None
    decisions: CapabilityBindingUpdate | None = None
    llm: CapabilityBindingUpdate | None = None

    @py.model_validator(mode="after")
    def _require_any(self) -> Self:
        if not (self.model_fields_set - {"expected_revision"}):
            raise ValueError("models update must specify at least one capability or policy")
        return self


class SystemModelsConfigUpdate(ProjectModelsOverrideUpdate):
    """CAS-protected write contract for system-wide capability bindings."""

    allow_private_endpoints: py.StrictBool | None = None

    @py.model_validator(mode="after")
    def _reject_null_active_slots(self) -> Self:
        if (
            "allow_private_endpoints" in self.model_fields_set
            and self.allow_private_endpoints is None
        ):
            raise ValueError("allow_private_endpoints cannot be null")
        for slot in ACTIVE_CAPABILITY_SLOTS:
            if slot in self.model_fields_set and getattr(self, slot) is None:
                raise ValueError(f"system {slot} binding cannot be null; disable it instead")
        return self


__all__ = [
    "ACTIVE_CAPABILITY_SLOTS",
    "CAPABILITY_SLOTS",
    "MODELS_NAMESPACE",
    "MODEL_PROVIDER_PRESETS",
    "MODEL_PROVIDER_PRESETS_BY_ID",
    "SLOT_ALLOWED_PROTOCOLS",
    "ActiveCapabilitySlot",
    "CapabilityBinding",
    "CapabilityBindingUpdate",
    "CapabilitySlot",
    "DeploymentMode",
    "DiscoveryStrategy",
    "ModelProtocol",
    "ModelProviderPreset",
    "ProjectModelsOverrideConfig",
    "ProjectModelsOverrideUpdate",
    "ProviderPresetId",
    "SystemModelsConfig",
    "SystemModelsConfigUpdate",
    "get_provider_preset",
    "make_api_key_hint",
    "mask_api_key_payload",
    "validate_slot_protocol",
]
