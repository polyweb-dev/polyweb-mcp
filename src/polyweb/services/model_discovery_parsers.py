"""Pure provider catalog payload parsers for dynamic model discovery."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, Final

from polyweb.models import model_discovery as md
from polyweb.models import model_registry as mr
from polyweb.services import model_discovery_targets as tgt

_MAX_PARSED_ITEMS: Final[int] = 2_000
_OPENAI_NON_TEXT_TOKENS: Final[tuple[str, ...]] = (
    "embed",
    "whisper",
    "tts",
    "dall-e",
    "moderation",
    "transcribe",
    "audio",
    "sora",
    "babbage",
    "davinci",
)


def _make_model(
    *,
    model_id: str,
    raw_id: str | None = None,
    name: str | None = None,
    provider: str,
    capability: mr.CapabilitySlot,
    description: str | None = None,
    context_length: int | None = None,
    dimensions: int | None = None,
    pricing: dict[str, str] | None = None,
    capabilities: tuple[mr.CapabilitySlot, ...] | None = None,
    secrets: Sequence[str | None] = (),
) -> md.DiscoveredModel | None:
    clean_id = tgt._clean_text(model_id, limit=256, secrets=secrets)
    if clean_id is None:
        return None
    clean_raw = tgt._clean_text(raw_id or clean_id, limit=256, secrets=secrets) or clean_id
    clean_name = tgt._clean_text(name or clean_id, limit=256, secrets=secrets) or clean_id
    return md.DiscoveredModel(
        id=clean_id,
        name=clean_name,
        provider=provider[:64],
        description=tgt._clean_text(description, limit=2048, secrets=secrets),
        context_length=context_length,
        dimensions=dimensions,
        pricing=pricing,
        capabilities=capabilities if capabilities is not None else (capability,),
        raw_id=clean_raw,
    )


def _extract_item_dims(item: Mapping[str, Any]) -> int | None:
    for key in ("dimensions", "output_dimensions", "embedding_dimensions", "dim"):
        if (val := tgt._pos_int(item.get(key))) is not None:
            return val
    return None


def _extract_item_ctx(item: Mapping[str, Any]) -> int | None:
    for key in ("context_length", "max_model_len", "max_input_length", "inputTokenLimit"):
        if (val := tgt._pos_int(item.get(key))) is not None:
            return val
    return None


def _matches_openai_capability(
    model_id: str, capability: mr.CapabilitySlot, preset: mr.ProviderPresetId = "openai"
) -> bool:
    low = model_id.lower()
    if capability == "rerank":
        return "rerank" in low
    if capability == "embedding":
        if preset in ("voyage", "jina"):
            return "rerank" not in low
        return "embed" in low
    return not any(tok in low for tok in _OPENAI_NON_TEXT_TOKENS)


def _iter_mapping_items(body: object, *keys: str) -> list[Mapping[str, Any]]:
    if not isinstance(body, Mapping):
        return []
    for key in keys:
        val = body.get(key)
        if isinstance(val, list):
            items: list[Mapping[str, Any]] = []
            for item in val:
                if isinstance(item, Mapping):
                    items.append(item)
                    if len(items) >= _MAX_PARSED_ITEMS:
                        break
            return items
    return []


def _dedupe_models(models: list[md.DiscoveredModel]) -> list[md.DiscoveredModel]:
    seen: set[str] = set()
    out: list[md.DiscoveredModel] = []
    for m in models:
        if m.id not in seen:
            seen.add(m.id)
            out.append(m)
    return out


def _parse_openrouter(
    body: object, capability: mr.CapabilitySlot, secrets: Sequence[str | None] = ()
) -> list[md.DiscoveredModel]:
    out: list[md.DiscoveredModel] = []
    for item in _iter_mapping_items(body, "data"):
        if (raw_id := tgt._opt_str(item, "id")) is None:
            continue
        model = _make_model(
            model_id=raw_id,
            raw_id=raw_id,
            name=tgt._opt_str(item, "name") or raw_id,
            provider="openrouter",
            capability=capability,
            description=tgt._opt_str(item, "description"),
            context_length=_extract_item_ctx(item),
            dimensions=_extract_item_dims(item),
            pricing=tgt._normalize_pricing(item.get("pricing"), secrets=secrets),
            secrets=secrets,
        )
        if model is not None:
            out.append(model)
    return _dedupe_models(out)


def _gemini_supports(methods: object, capability: mr.CapabilitySlot) -> bool:
    if not isinstance(methods, list):
        return False
    mset = {str(m) for m in methods}
    if capability == "embedding":
        return bool(mset & {"embedContent", "batchEmbedContents"})
    return capability in ("decisions", "llm") and "generateContent" in mset


def _parse_gemini(
    body: object, capability: mr.CapabilitySlot, secrets: Sequence[str | None] = ()
) -> list[md.DiscoveredModel]:
    out: list[md.DiscoveredModel] = []
    for item in _iter_mapping_items(body, "models"):
        if not _gemini_supports(item.get("supportedGenerationMethods"), capability):
            continue
        if (raw_name := tgt._opt_str(item, "name")) is None:
            continue
        clean_id = raw_name.removeprefix("models/")
        dims = tgt._pos_int(item.get("outputEmbeddingDimensions")) or _extract_item_dims(item)
        model = _make_model(
            model_id=clean_id,
            raw_id=raw_name,
            name=tgt._opt_str(item, "displayName") or clean_id,
            provider="google_gemini",
            capability=capability,
            description=tgt._opt_str(item, "description"),
            context_length=_extract_item_ctx(item),
            dimensions=dims,
            secrets=secrets,
        )
        if model is not None:
            out.append(model)
    return _dedupe_models(out)


def _parse_cohere(
    body: object, capability: mr.CapabilitySlot, secrets: Sequence[str | None] = ()
) -> list[md.DiscoveredModel]:
    wanted_ep = tgt._COHERE_ENDPOINTS[capability]
    if wanted_ep is None:
        return []
    out: list[md.DiscoveredModel] = []
    for item in _iter_mapping_items(body, "models", "data"):
        endpoints = item.get("endpoints")
        if isinstance(endpoints, list) and wanted_ep not in endpoints:
            continue
        if (raw_id := tgt._opt_str(item, "name", "id")) is None:
            continue
        model = _make_model(
            model_id=raw_id,
            raw_id=raw_id,
            name=raw_id,
            provider="cohere",
            capability=capability,
            context_length=_extract_item_ctx(item),
            dimensions=_extract_item_dims(item),
            secrets=secrets,
        )
        if model is not None:
            out.append(model)
    return _dedupe_models(out)


def _ollama_description(item: Mapping[str, Any]) -> str | None:
    details = item.get("details")
    if not isinstance(details, Mapping):
        return None
    keys = ("family", "parameter_size", "quantization_level")
    parts = [v for k in keys if (v := tgt._opt_str(details, k))]
    return " · ".join(parts) if parts else None


def _parse_ollama(
    body: object, capability: mr.CapabilitySlot, secrets: Sequence[str | None] = ()
) -> list[md.DiscoveredModel]:
    if isinstance(body, Mapping) and isinstance(body.get("data"), list):
        return _parse_openai_list(
            body, preset="ollama", capability=capability, filter_cap=False, secrets=secrets
        )
    out: list[md.DiscoveredModel] = []
    for item in _iter_mapping_items(body, "models"):
        if (raw_id := tgt._opt_str(item, "model", "name")) is None:
            continue
        model = _make_model(
            model_id=raw_id,
            raw_id=raw_id,
            name=tgt._opt_str(item, "name") or raw_id,
            provider="ollama",
            capability=capability,
            description=_ollama_description(item),
            context_length=_extract_item_ctx(item),
            dimensions=_extract_item_dims(item),
            secrets=secrets,
        )
        if model is not None:
            out.append(model)
    return _dedupe_models(out)


def _parse_tei(
    body: object, capability: mr.CapabilitySlot, secrets: Sequence[str | None] = ()
) -> list[md.DiscoveredModel]:
    if not isinstance(body, Mapping) or (raw_id := tgt._opt_str(body, "model_id", "id")) is None:
        return []
    caps: tuple[mr.CapabilitySlot, ...] = (capability,)
    mtype = body.get("model_type")
    if isinstance(mtype, Mapping):
        if "reranker" in mtype or "classifier" in mtype:
            caps = ("rerank",)
        elif "embedding" in mtype:
            caps = ("embedding",)
    ver = tgt._opt_str(body, "version")
    model = _make_model(
        model_id=raw_id,
        raw_id=raw_id,
        name=raw_id,
        provider="tei",
        capability=capability,
        description=f"TEI {ver}" if ver else None,
        context_length=_extract_item_ctx(body),
        dimensions=_extract_item_dims(body),
        capabilities=caps,
        secrets=secrets,
    )
    return [model] if model is not None else []


def _parse_openai_list(
    body: object,
    *,
    preset: mr.ProviderPresetId,
    capability: mr.CapabilitySlot,
    filter_cap: bool,
    secrets: Sequence[str | None] = (),
) -> list[md.DiscoveredModel]:
    out: list[md.DiscoveredModel] = []
    for item in _iter_mapping_items(body, "data", "models"):
        if (raw_id := tgt._opt_str(item, "id", "name")) is None:
            continue
        if filter_cap and not _matches_openai_capability(raw_id, capability, preset):
            continue
        owner = tgt._opt_str(item, "owned_by")
        desc = tgt._opt_str(item, "description") or (f"Owned by {owner}" if owner else None)
        model = _make_model(
            model_id=raw_id,
            raw_id=raw_id,
            name=tgt._opt_str(item, "name") or raw_id,
            provider=preset,
            capability=capability,
            description=desc,
            context_length=_extract_item_ctx(item),
            dimensions=_extract_item_dims(item),
            pricing=tgt._normalize_pricing(item.get("pricing"), secrets=secrets),
            secrets=secrets,
        )
        if model is not None:
            out.append(model)
    return _dedupe_models(out)


def _parse_catalog_body(
    preset: mr.ProviderPresetId,
    capability: mr.CapabilitySlot,
    body: object,
    *,
    secrets: Sequence[str | None] = (),
) -> list[md.DiscoveredModel]:
    if preset == "openrouter":
        return _parse_openrouter(body, capability, secrets)
    if preset == "google_gemini":
        return _parse_gemini(body, capability, secrets)
    if preset == "cohere":
        return _parse_cohere(body, capability, secrets)
    if preset == "ollama":
        return _parse_ollama(body, capability, secrets)
    if preset == "tei":
        return _parse_tei(body, capability, secrets)
    filter_cap = preset in ("openai", "jina", "voyage")
    return _parse_openai_list(
        body, preset=preset, capability=capability, filter_cap=filter_cap, secrets=secrets
    )


__all__ = [
    "_parse_catalog_body",
    "_parse_tei",
]
