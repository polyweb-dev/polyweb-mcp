"""Model discovery target URL builders, HTTP feedback helpers, and result scrubbing."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Final
from urllib.parse import urlsplit

from polyweb.models import model_discovery as md
from polyweb.models import model_registry as mr
from polyweb.services import model_registry as reg

_MAX_DISCOVERED_MODELS: Final[int] = 500
_EMBED_HINT_TOKENS: Final[tuple[str, ...]] = (
    "embed",
    "bge",
    "e5",
    "minilm",
    "mxbai",
    "snowflake-arctic",
    "nomic",
)
_OPTIONAL_CATALOG_PRESETS: Final[frozenset[str]] = frozenset(
    {"custom", "jina", "voyage", "local_systemone"}
)
_COHERE_ENDPOINTS: Final[dict[mr.CapabilitySlot, str | None]] = {
    "embedding": "embed",
    "rerank": "rerank",
    "llm": "chat",
    "decisions": None,
}
_OPENROUTER_PATHS: Final[dict[mr.CapabilitySlot, str]] = {
    "embedding": "/api/v1/embeddings/models",
    "rerank": "/api/v1/rerank/models",
    "decisions": "/api/v1/models?output_modalities=decisions",
    "llm": "/api/v1/models",
}


@dataclass(frozen=True, slots=True)
class _CatalogTarget:
    endpoint_url: str
    fallback_url: str | None = None
    headers: dict[str, str] | None = None
    unsupported_reason: str | None = None


def _pos_int(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        return None
    return value


def _opt_str(mapping: Mapping[str, object], *keys: str) -> str | None:
    for key in keys:
        val = mapping.get(key)
        if isinstance(val, str):
            clean = val.strip()
            if clean:
                return clean
    return None


def _clean_text(value: object, *, limit: int) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = " ".join(value.split())
    return cleaned[:limit] if cleaned else None


def _normalize_pricing(raw: object) -> dict[str, str] | None:
    if not isinstance(raw, Mapping):
        return None
    out: dict[str, str] = {}
    for field in ("prompt", "completion", "request", "image", "input", "output"):
        val = raw.get(field)
        if (
            isinstance(val, (str, int, float))
            and not isinstance(val, bool)
            and (text := str(val).strip())
        ):
            out[field] = text[:64]
    return out or None


def _strip_suffixes(base_url: str, suffixes: tuple[str, ...]) -> str:
    clean = base_url.rstrip("/")
    path = urlsplit(clean).path
    for suffix in suffixes:
        if path.endswith(suffix):
            return clean.removesuffix(suffix)
    return clean


def _openai_models_url(base_url: str) -> str:
    clean = base_url.rstrip("/")
    if clean.endswith("/models"):
        return clean
    if clean.endswith("/v1") or urlsplit(clean).path.endswith("/openai"):
        return f"{clean}/models"
    return f"{clean}/v1/models"


def _gemini_models_url(base_url: str) -> str:
    clean = base_url.rstrip("/")
    if clean.endswith("/v1beta/models"):
        return clean
    if clean.endswith("/v1beta/openai"):
        return f"{clean.removesuffix('/openai')}/models"
    if clean.endswith("/v1beta"):
        return f"{clean}/models"
    return f"{clean}/v1beta/models"


def _bearer_headers(api_key: str | None) -> dict[str, str]:
    headers = {"Accept": "application/json"}
    if api_key is not None:
        headers["Authorization"] = f"Bearer {api_key}"
    return headers


def _gemini_target(
    capability: mr.CapabilitySlot, base_url: str, api_key: str | None
) -> _CatalogTarget:
    url = _gemini_models_url(base_url)
    if capability == "rerank":
        return _CatalogTarget(
            endpoint_url=url,
            unsupported_reason=(
                "Google Gemini does not expose rerank models in its catalog. "
                "Enter a model ID manually or select a rerank provider."
            ),
        )
    headers = {"Accept": "application/json"}
    if api_key is not None:
        headers["x-goog-api-key"] = api_key
    return _CatalogTarget(endpoint_url=url, headers=headers)


def _cohere_target(
    capability: mr.CapabilitySlot, base_url: str, api_key: str | None
) -> _CatalogTarget:
    ep = _COHERE_ENDPOINTS[capability]
    root = _strip_suffixes(base_url, ("/compatibility/v1", "/compatibility", "/v2", "/v1"))
    if ep is None:
        return _CatalogTarget(
            endpoint_url=f"{root}/v1/models",
            unsupported_reason=(
                "Cohere does not expose decisions models in its catalog. "
                "Enter a model ID manually or select a decisions provider."
            ),
        )
    return _CatalogTarget(
        endpoint_url=f"{root}/v1/models?endpoint={ep}", headers=_bearer_headers(api_key)
    )


def _custom_target(
    preset: mr.ProviderPresetId, base_url: str, api_key: str | None
) -> _CatalogTarget:
    root = _strip_suffixes(base_url, ("/api/alpha/decisions", "/decisions"))
    url = root if root.endswith("/models") else f"{root}/models"
    path = urlsplit(root).path
    needs_v1 = preset == "custom" and not root.endswith("/models") and not path.endswith("/v1")
    fallback = f"{root}/v1/models" if needs_v1 else None
    return _CatalogTarget(endpoint_url=url, fallback_url=fallback, headers=_bearer_headers(api_key))


def _build_catalog_target(
    preset: mr.ProviderPresetId,
    capability: mr.CapabilitySlot,
    base_url: str,
    api_key: str | None,
) -> _CatalogTarget:
    if preset == "openrouter":
        root = _strip_suffixes(base_url, ("/api/v1", "/v1", "/api/alpha/decisions", "/api/alpha"))
        return _CatalogTarget(
            endpoint_url=f"{root}{_OPENROUTER_PATHS[capability]}", headers=_bearer_headers(api_key)
        )
    if preset == "google_gemini":
        return _gemini_target(capability, base_url, api_key)
    if preset == "cohere":
        return _cohere_target(capability, base_url, api_key)
    if preset == "ollama":
        root = _strip_suffixes(base_url, ("/v1", "/api/tags"))
        return _CatalogTarget(
            endpoint_url=f"{root}/api/tags",
            fallback_url=f"{root}/v1/models",
            headers=_bearer_headers(api_key),
        )
    if preset == "tei":
        root = _strip_suffixes(base_url, ("/embed", "/rerank", "/v1", "/info"))
        return _CatalogTarget(endpoint_url=f"{root}/info", headers=_bearer_headers(api_key))
    if preset in ("local_systemone", "custom"):
        return _custom_target(preset, base_url, api_key)
    return _CatalogTarget(
        endpoint_url=_openai_models_url(base_url), headers=_bearer_headers(api_key)
    )


def _http_error_feedback(preset: mr.ProviderPresetId, status_code: int) -> tuple[bool, str]:
    if status_code in (401, 403):
        return (
            False,
            f"Endpoint rejected the request ({status_code}). "
            "Add an API key or adjust server auth settings.",
        )
    if status_code in (404, 405):
        if preset in _OPTIONAL_CATALOG_PRESETS:
            return (
                True,
                f"Endpoint does not expose a live model catalog (HTTP {status_code}). "
                "Enter a model ID manually.",
            )
        return (
            False,
            f"Model catalog endpoint was not found (HTTP {status_code}). "
            "Verify the base URL or enter a model ID manually.",
        )
    if 300 <= status_code < 400:
        return (
            False,
            f"Endpoint returned redirect (HTTP {status_code}), which is blocked for security.",
        )
    if status_code == 429:
        return (
            False,
            "Endpoint rate-limited the catalog request (429). "
            "Retry shortly or enter a model ID manually.",
        )
    return (
        False,
        f"Endpoint returned HTTP {status_code}. Verify server health or enter a model ID manually.",
    )


def _scrub_discovered_model(
    model: md.DiscoveredModel, secrets: Sequence[str | None]
) -> md.DiscoveredModel:
    mid = reg.sanitize_model_error(model.id, secrets=secrets, fallback="[REDACTED]")[:256]
    raw_id = reg.sanitize_model_error(model.raw_id, secrets=secrets, fallback="[REDACTED]")[:256]
    name = reg.sanitize_model_error(model.name, secrets=secrets, fallback="[REDACTED]")[:256]
    desc = (
        reg.sanitize_model_error(model.description, secrets=secrets, fallback="[REDACTED]")[:2048]
        if model.description is not None
        else None
    )
    pricing = (
        {
            k: reg.sanitize_model_error(v, secrets=secrets, fallback="[REDACTED]")[:64]
            for k, v in model.pricing.items()
        }
        if model.pricing is not None
        else None
    )
    return model.model_copy(
        update={"id": mid, "raw_id": raw_id, "name": name, "description": desc, "pricing": pricing}
    )


def _model_sort_key(
    model: md.DiscoveredModel, *, preset: mr.ProviderPresetId, capability: mr.CapabilitySlot
) -> tuple[bool, str, str]:
    if preset == "ollama" and capability == "embedding":
        return (
            not any(t in model.id.lower() for t in _EMBED_HINT_TOKENS),
            model.id.lower(),
            model.id,
        )
    return (False, model.id.lower(), model.id)


def _finalize_models(
    models: list[md.DiscoveredModel],
    *,
    preset: mr.ProviderPresetId,
    capability: mr.CapabilitySlot,
    secrets: Sequence[str | None],
) -> list[md.DiscoveredModel]:
    ordered = sorted(models, key=lambda m: _model_sort_key(m, preset=preset, capability=capability))
    return [_scrub_discovered_model(m, secrets) for m in ordered[:_MAX_DISCOVERED_MODELS]]
