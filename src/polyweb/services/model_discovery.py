"""Dynamic provider model catalog discovery with SSRF checks, secret scrubbing, and TTL caching."""

from __future__ import annotations

import asyncio
import hashlib
import importlib
import json
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final
from urllib.parse import urlsplit

import httpx

from polyweb.adapters.cache_embedding import resolve_cache_http_client, validate_cache_api_key
from polyweb.infrastructure.secrets import AsyncSecretStore
from polyweb.models import cache as cm
from polyweb.models import model_discovery as md
from polyweb.models import model_registry as mr
from polyweb.models.projects import PermissionAction
from polyweb.models.users import UserPrincipal
from polyweb.persistence.storage import SQLiteRepository
from polyweb.services import cache_admin as ca
from polyweb.services import model_registry as reg
from polyweb.services import settings as ss

DEFAULT_DISCOVERY_TTL_S: Final[float] = 60.0
DEFAULT_DISCOVERY_TIMEOUT_S: Final[float] = 8.0
_MAX_CACHE_ENTRIES: Final[int] = 128
_MAX_DISCOVERY_BODY_BYTES: Final[int] = 2 * 1024 * 1024
_MAX_DISCOVERED_MODELS: Final[int] = 500
_OPTIONAL_CATALOG_PRESETS: Final[frozenset[str]] = frozenset(
    {"custom", "jina", "voyage", "local_systemone"}
)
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
_EMBED_HINT_TOKENS: Final[tuple[str, ...]] = (
    "embed",
    "bge",
    "e5",
    "minilm",
    "mxbai",
    "snowflake-arctic",
    "nomic",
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
class _CacheEntry:
    expires_at: float
    response: md.ModelDiscoveryResponse


@dataclass(frozen=True, slots=True)
class _CatalogTarget:
    endpoint_url: str
    fallback_url: str | None = None
    headers: dict[str, str] | None = None
    unsupported_reason: str | None = None


_DISCOVERY_CACHE: dict[tuple[str, str, str, str], _CacheEntry] = {}


def clear_discovery_cache() -> None:
    """Clear the in-memory provider model discovery cache."""
    _DISCOVERY_CACHE.clear()


def _key_fingerprint(api_key: str | None) -> str:
    if not api_key:
        return "anon"
    return hashlib.sha256(api_key.encode("utf-8")).hexdigest()[:16]


def _cache_get(key: tuple[str, str, str, str]) -> md.ModelDiscoveryResponse | None:
    entry = _DISCOVERY_CACHE.get(key)
    if entry is None:
        return None
    if entry.expires_at <= time.monotonic():
        _DISCOVERY_CACHE.pop(key, None)
        return None
    return entry.response.model_copy(update={"cached": True})


def _cache_put(
    key: tuple[str, str, str, str], response: md.ModelDiscoveryResponse, ttl_seconds: float
) -> None:
    if ttl_seconds <= 0.0:
        return
    now = time.monotonic()
    if len(_DISCOVERY_CACHE) >= _MAX_CACHE_ENTRIES:
        for k in [ck for ck, cv in _DISCOVERY_CACHE.items() if cv.expires_at <= now]:
            _DISCOVERY_CACHE.pop(k, None)
        if len(_DISCOVERY_CACHE) >= _MAX_CACHE_ENTRIES:
            _DISCOVERY_CACHE.pop(next(iter(_DISCOVERY_CACHE)), None)
    _DISCOVERY_CACHE[key] = _CacheEntry(
        expires_at=now + ttl_seconds, response=response.model_copy(update={"cached": False})
    )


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
    root = _strip_suffixes(base_url, ("/v2", "/v1"))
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
) -> md.DiscoveredModel | None:
    clean_id = _clean_text(model_id, limit=256)
    if clean_id is None:
        return None
    clean_raw = _clean_text(raw_id or clean_id, limit=256) or clean_id
    clean_name = _clean_text(name or clean_id, limit=256) or clean_id
    return md.DiscoveredModel(
        id=clean_id,
        name=clean_name,
        provider=provider[:64],
        description=_clean_text(description, limit=2048),
        context_length=context_length,
        dimensions=dimensions,
        pricing=pricing,
        capabilities=capabilities if capabilities is not None else (capability,),
        raw_id=clean_raw,
    )


def _extract_item_dims(item: Mapping[str, Any]) -> int | None:
    for key in ("dimensions", "output_dimensions", "embedding_dimensions", "dim"):
        if (val := _pos_int(item.get(key))) is not None:
            return val
    return None


def _extract_item_ctx(item: Mapping[str, Any]) -> int | None:
    for key in ("context_length", "max_model_len", "max_input_length", "inputTokenLimit"):
        if (val := _pos_int(item.get(key))) is not None:
            return val
    return None


def _matches_openai_capability(model_id: str, capability: mr.CapabilitySlot) -> bool:
    low = model_id.lower()
    if capability == "embedding":
        return "embed" in low
    if capability == "rerank":
        return "rerank" in low
    return not any(tok in low for tok in _OPENAI_NON_TEXT_TOKENS)


def _iter_mapping_items(body: object, *keys: str) -> list[Mapping[str, Any]]:
    if not isinstance(body, Mapping):
        return []
    for key in keys:
        val = body.get(key)
        if isinstance(val, list):
            return [item for item in val if isinstance(item, Mapping)]
    return []


def _parse_openrouter(body: object, capability: mr.CapabilitySlot) -> list[md.DiscoveredModel]:
    out: list[md.DiscoveredModel] = []
    for item in _iter_mapping_items(body, "data"):
        if (raw_id := _opt_str(item, "id")) is None:
            continue
        model = _make_model(
            model_id=raw_id,
            raw_id=raw_id,
            name=_opt_str(item, "name") or raw_id,
            provider="openrouter",
            capability=capability,
            description=_opt_str(item, "description"),
            context_length=_extract_item_ctx(item),
            dimensions=_extract_item_dims(item),
            pricing=_normalize_pricing(item.get("pricing")),
        )
        if model is not None:
            out.append(model)
    return out


def _gemini_supports(methods: object, capability: mr.CapabilitySlot) -> bool:
    if not isinstance(methods, list):
        return False
    mset = {str(m) for m in methods}
    if capability == "embedding":
        return bool(mset & {"embedContent", "batchEmbedContents"})
    return capability in ("decisions", "llm") and "generateContent" in mset


def _parse_gemini(body: object, capability: mr.CapabilitySlot) -> list[md.DiscoveredModel]:
    out: list[md.DiscoveredModel] = []
    for item in _iter_mapping_items(body, "models"):
        if not _gemini_supports(item.get("supportedGenerationMethods"), capability):
            continue
        if (raw_name := _opt_str(item, "name")) is None:
            continue
        clean_id = raw_name.removeprefix("models/")
        dims = _pos_int(item.get("outputEmbeddingDimensions")) or _extract_item_dims(item)
        model = _make_model(
            model_id=clean_id,
            raw_id=raw_name,
            name=_opt_str(item, "displayName") or clean_id,
            provider="google_gemini",
            capability=capability,
            description=_opt_str(item, "description"),
            context_length=_extract_item_ctx(item),
            dimensions=dims,
        )
        if model is not None:
            out.append(model)
    return out


def _parse_cohere(body: object, capability: mr.CapabilitySlot) -> list[md.DiscoveredModel]:
    wanted_ep = _COHERE_ENDPOINTS[capability]
    out: list[md.DiscoveredModel] = []
    for item in _iter_mapping_items(body, "models", "data"):
        endpoints = item.get("endpoints")
        if wanted_ep and isinstance(endpoints, list) and wanted_ep not in endpoints:
            continue
        if (raw_id := _opt_str(item, "name", "id")) is None:
            continue
        model = _make_model(
            model_id=raw_id,
            raw_id=raw_id,
            name=raw_id,
            provider="cohere",
            capability=capability,
            context_length=_extract_item_ctx(item),
            dimensions=_extract_item_dims(item),
        )
        if model is not None:
            out.append(model)
    return out


def _ollama_description(item: Mapping[str, Any]) -> str | None:
    details = item.get("details")
    if not isinstance(details, Mapping):
        return None
    keys = ("family", "parameter_size", "quantization_level")
    parts = [v for k in keys if (v := _opt_str(details, k))]
    return " · ".join(parts) if parts else None


def _parse_ollama(body: object, capability: mr.CapabilitySlot) -> list[md.DiscoveredModel]:
    if isinstance(body, Mapping) and isinstance(body.get("data"), list):
        return _parse_openai_list(body, preset="ollama", capability=capability, filter_cap=False)
    out: list[md.DiscoveredModel] = []
    for item in _iter_mapping_items(body, "models"):
        if (raw_id := _opt_str(item, "model", "name")) is None:
            continue
        model = _make_model(
            model_id=raw_id,
            raw_id=raw_id,
            name=_opt_str(item, "name") or raw_id,
            provider="ollama",
            capability=capability,
            description=_ollama_description(item),
            context_length=_extract_item_ctx(item),
            dimensions=_extract_item_dims(item),
        )
        if model is not None:
            out.append(model)
    if capability == "embedding":
        out.sort(key=lambda m: (not any(t in m.id.lower() for t in _EMBED_HINT_TOKENS), m.id))
    return out


def _parse_tei(body: object, capability: mr.CapabilitySlot) -> list[md.DiscoveredModel]:
    if not isinstance(body, Mapping) or (raw_id := _opt_str(body, "model_id", "id")) is None:
        return []
    caps: tuple[mr.CapabilitySlot, ...] = (capability,)
    mtype = body.get("model_type")
    if isinstance(mtype, Mapping):
        if "reranker" in mtype:
            caps = ("rerank",)
        elif "embedding" in mtype or "classifier" in mtype:
            caps = ("embedding",)
    ver = _opt_str(body, "version")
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
    )
    return [model] if model is not None else []


def _parse_openai_list(
    body: object,
    *,
    preset: mr.ProviderPresetId,
    capability: mr.CapabilitySlot,
    filter_cap: bool,
) -> list[md.DiscoveredModel]:
    out: list[md.DiscoveredModel] = []
    for item in _iter_mapping_items(body, "data", "models"):
        if (raw_id := _opt_str(item, "id", "name")) is None:
            continue
        if filter_cap and not _matches_openai_capability(raw_id, capability):
            continue
        owner = _opt_str(item, "owned_by")
        desc = _opt_str(item, "description") or (f"Owned by {owner}" if owner else None)
        model = _make_model(
            model_id=raw_id,
            raw_id=raw_id,
            name=_opt_str(item, "name") or raw_id,
            provider=preset,
            capability=capability,
            description=desc,
            context_length=_extract_item_ctx(item),
            dimensions=_extract_item_dims(item),
            pricing=_normalize_pricing(item.get("pricing")),
        )
        if model is not None:
            out.append(model)
    return out


def _parse_catalog_body(
    preset: mr.ProviderPresetId, capability: mr.CapabilitySlot, body: object
) -> list[md.DiscoveredModel]:
    if preset == "openrouter":
        return _parse_openrouter(body, capability)
    if preset == "google_gemini":
        return _parse_gemini(body, capability)
    if preset == "cohere":
        return _parse_cohere(body, capability)
    if preset == "ollama":
        return _parse_ollama(body, capability)
    if preset == "tei":
        return _parse_tei(body, capability)
    filter_cap = preset in ("openai", "jina", "voyage")
    return _parse_openai_list(body, preset=preset, capability=capability, filter_cap=filter_cap)


def _list_fastembed_models_sync() -> list[dict[str, Any]]:
    module = importlib.import_module("fastembed")
    cls = getattr(module, "TextEmbedding", None)
    lister = getattr(cls, "list_supported_models", None)
    if not callable(lister):
        raise RuntimeError("fastembed.TextEmbedding.list_supported_models is unavailable")
    return [dict(item) for item in lister() if isinstance(item, Mapping)]


async def _discover_fastembed(
    capability: mr.CapabilitySlot, *, refresh: bool, ttl_seconds: float
) -> md.ModelDiscoveryResponse:
    cache_key = (capability, "fastembed", "local://fastembed", "anon")
    if not refresh and (hit := _cache_get(cache_key)) is not None:
        return hit
    now = datetime.now(UTC)
    if capability != "embedding":
        return md.ModelDiscoveryResponse(
            ok=True,
            models=[],
            provider_preset="fastembed",
            capability=capability,
            endpoint_url="local://fastembed",
            cached=False,
            fetched_at=now,
            manual_entry_allowed=True,
            error="FastEmbed only supports the 'embedding' capability.",
        )
    try:
        rows = await asyncio.to_thread(_list_fastembed_models_sync)
    except (ImportError, RuntimeError, OSError, ValueError) as exc:
        return _error_response(
            "fastembed",
            capability,
            "local://fastembed",
            f"FastEmbed local catalog unavailable ({type(exc).__name__}). "
            "Install fastembed or enter a model ID manually.",
        )
    models = [
        item
        for row in rows
        if (mid := _opt_str(row, "model")) is not None
        and (
            item := _make_model(
                model_id=mid,
                raw_id=mid,
                name=mid,
                provider="fastembed",
                capability="embedding",
                description=_opt_str(row, "description"),
                dimensions=_extract_item_dims(row),
                capabilities=("embedding",),
            )
        )
        is not None
    ]
    res = md.ModelDiscoveryResponse(
        ok=True,
        models=_finalize_models(models, preset="fastembed", capability=capability, secrets=()),
        provider_preset="fastembed",
        capability=capability,
        endpoint_url="local://fastembed",
        cached=False,
        fetched_at=now,
        manual_entry_allowed=True,
    )
    _cache_put(cache_key, res, ttl_seconds)
    return res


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


class _CatalogTooLargeError(ValueError):
    """Raised when a provider catalog HTTP body exceeds _MAX_DISCOVERY_BODY_BYTES."""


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


async def _send_get(
    client: httpx.AsyncClient,
    url: str,
    headers: dict[str, str],
    timeout: httpx.Timeout,
) -> httpx.Response:
    req = httpx.Request("GET", url, headers=headers, extensions={"timeout": timeout.as_dict()})
    return await client.send(req, auth=None, follow_redirects=False, stream=True)


async def _read_bounded_body(resp: httpx.Response) -> bytes:
    raw_cl = resp.headers.get("content-length")
    if raw_cl is not None:
        stripped = raw_cl.strip()
        if stripped.isdigit() and int(stripped) > _MAX_DISCOVERY_BODY_BYTES:
            raise _CatalogTooLargeError()
    buf = bytearray()
    async for chunk in resp.aiter_bytes():
        buf.extend(chunk)
        if len(buf) > _MAX_DISCOVERY_BODY_BYTES:
            raise _CatalogTooLargeError()
    return bytes(buf)


async def _fetch_catalog_response(
    client: httpx.AsyncClient,
    target: _CatalogTarget,
    timeout: httpx.Timeout,
) -> tuple[int, bytes | None, str]:
    headers = target.headers or {"Accept": "application/json"}
    used_url = target.endpoint_url
    resp = await _send_get(client, used_url, headers, timeout)
    try:
        if resp.status_code in (404, 405) and target.fallback_url is not None:
            await resp.aclose()
            used_url = target.fallback_url
            resp = await _send_get(client, used_url, headers, timeout)
        if not (200 <= resp.status_code < 300):
            return resp.status_code, None, used_url
        return resp.status_code, await _read_bounded_body(resp), used_url
    finally:
        await resp.aclose()


def _network_error_message(exc: Exception, secrets: Sequence[str | None]) -> str:
    if isinstance(exc, httpx.TimeoutException):
        raw = "Timed out querying model catalog endpoint. Check connectivity or enter a model ID."
    elif isinstance(exc, httpx.ConnectError):
        raw = "Could not connect to the endpoint. Verify the base URL and that the server is up."
    else:
        raw = f"Model discovery failed ({type(exc).__name__}). Enter a model ID manually."
    return reg.sanitize_model_error(raw, secrets=secrets, fallback="Model discovery failed.")


def _error_response(
    preset: mr.ProviderPresetId,
    capability: mr.CapabilitySlot,
    endpoint_url: str | None,
    error: str,
    *,
    ok: bool = False,
    status_code: int | None = None,
    secrets: Sequence[str | None] = (),
) -> md.ModelDiscoveryResponse:
    return md.ModelDiscoveryResponse(
        ok=ok,
        models=[],
        provider_preset=preset,
        capability=capability,
        endpoint_url=endpoint_url,
        cached=False,
        fetched_at=datetime.now(UTC),
        manual_entry_allowed=True,
        error=reg.sanitize_model_error(error, secrets=secrets, fallback="Model discovery failed."),
        status_code=status_code,
    )


async def _fetch_and_parse_catalog(
    *,
    preset: mr.ProviderPresetId,
    capability: mr.CapabilitySlot,
    target: _CatalogTarget,
    http_client: httpx.AsyncClient | None,
    timeout_seconds: float,
    secrets: Sequence[str | None],
) -> md.ModelDiscoveryResponse:
    client, owns_client, timeout = resolve_cache_http_client(timeout_seconds, http_client)
    try:
        status_code, raw_body, used_url = await _fetch_catalog_response(client, target, timeout)
    except _CatalogTooLargeError:
        return _error_response(
            preset,
            capability,
            target.endpoint_url,
            "Model catalog response exceeded the 2 MiB size limit. Enter a model ID manually.",
            secrets=secrets,
        )
    except (httpx.HTTPError, OSError, ValueError) as exc:
        return _error_response(
            preset,
            capability,
            target.endpoint_url,
            _network_error_message(exc, secrets),
            secrets=secrets,
        )
    finally:
        if owns_client:
            await client.aclose()

    if raw_body is None:
        ok_flag, msg = _http_error_feedback(preset, status_code)
        return _error_response(
            preset,
            capability,
            used_url,
            msg,
            ok=ok_flag,
            status_code=status_code,
            secrets=secrets,
        )

    try:
        body: object = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return _error_response(
            preset,
            capability,
            used_url,
            "Endpoint returned invalid JSON for model catalog. Enter a model ID manually.",
            status_code=status_code,
            secrets=secrets,
        )

    parsed = _parse_catalog_body(preset, capability, body)
    models = _finalize_models(parsed, preset=preset, capability=capability, secrets=secrets)
    return md.ModelDiscoveryResponse(
        ok=True,
        models=models,
        provider_preset=preset,
        capability=capability,
        endpoint_url=used_url,
        cached=False,
        fetched_at=datetime.now(UTC),
        manual_entry_allowed=True,
        status_code=status_code,
    )


def _validate_target_inputs(
    preset: mr.ProviderPresetId,
    capability: mr.CapabilitySlot,
    base_url: str | None,
    api_key: str | None,
    *,
    allow_priv: bool,
    secrets: Sequence[str | None],
) -> tuple[str, str | None] | md.ModelDiscoveryResponse:
    preset_meta = mr.get_provider_preset(preset)
    raw_base = base_url if base_url is not None else preset_meta.base_url_for(capability)
    try:
        valid_base = cm.validate_cache_endpoint_url(raw_base, allow_private=allow_priv)
    except ValueError as exc:
        return _error_response(preset, capability, None, str(exc), secrets=secrets)
    if valid_base is None:
        return _error_response(
            preset,
            capability,
            None,
            "Endpoint base URL is required for model discovery.",
            secrets=secrets,
        )
    try:
        return valid_base, validate_cache_api_key(api_key)
    except ValueError as exc:
        return _error_response(preset, capability, valid_base, str(exc), secrets=secrets)


async def discover_provider_models(
    *,
    capability: mr.CapabilitySlot,
    provider_preset: mr.ProviderPresetId,
    base_url: str | None = None,
    api_key: str | None = None,
    refresh: bool = False,
    allow_private_endpoints: bool = True,
    http_client: httpx.AsyncClient | None = None,
    timeout_seconds: float = DEFAULT_DISCOVERY_TIMEOUT_S,
    ttl_seconds: float = DEFAULT_DISCOVERY_TTL_S,
    extra_secrets: Sequence[str | None] = (),
) -> md.ModelDiscoveryResponse:
    """Discover models dynamically from a provider preset without any hardcoded catalogs."""
    allow_priv = ca.require_bool(allow_private_endpoints, "allow_private_endpoints")
    if provider_preset == "fastembed":
        return await _discover_fastembed(capability, refresh=refresh, ttl_seconds=ttl_seconds)

    secrets = (*extra_secrets, api_key)
    checked = _validate_target_inputs(
        provider_preset, capability, base_url, api_key, allow_priv=allow_priv, secrets=secrets
    )
    if isinstance(checked, md.ModelDiscoveryResponse):
        return checked
    valid_base, clean_key = checked

    target = _build_catalog_target(provider_preset, capability, valid_base, clean_key)
    if target.unsupported_reason is not None:
        return _error_response(
            provider_preset,
            capability,
            target.endpoint_url,
            target.unsupported_reason,
            ok=True,
            secrets=secrets,
        )

    cache_key = (capability, provider_preset, target.endpoint_url, _key_fingerprint(clean_key))
    if not refresh and (hit := _cache_get(cache_key)) is not None:
        return hit

    result = await _fetch_and_parse_catalog(
        preset=provider_preset,
        capability=capability,
        target=target,
        http_client=http_client,
        timeout_seconds=timeout_seconds,
        secrets=secrets,
    )
    if result.ok and result.status_code == 200:
        _cache_put(cache_key, result, ttl_seconds)
    return result


async def discover_models(
    repository: SQLiteRepository,
    secret_store: AsyncSecretStore | None,
    principal: UserPrincipal,
    request: md.ModelDiscoveryRequest,
    *,
    allow_private_endpoints: bool = True,
    http_client: httpx.AsyncClient | None = None,
    timeout_seconds: float = DEFAULT_DISCOVERY_TIMEOUT_S,
    ttl_seconds: float = DEFAULT_DISCOVERY_TTL_S,
) -> md.ModelDiscoveryResponse:
    """Authorize caller, enforce SSRF before secret lookup, and discover provider models."""
    allow_priv = ca.require_bool(allow_private_endpoints, "allow_private_endpoints")
    if request.project_id is None:
        await ca.require_system_write(repository, principal)
    else:
        perms: tuple[PermissionAction, ...] = (
            (PermissionAction.SETTINGS_WRITE, PermissionAction.CREDENTIALS_MANAGE_PRIVATE)
            if request.api_key is not None
            else (PermissionAction.SETTINGS_WRITE,)
        )
        await ss.SettingsService(repository).get_project_settings_document(
            principal, request.project_id, permissions=perms
        )

    registry = reg.ModelRegistryService(
        repository, secret_store, allow_private_endpoints=allow_priv
    )
    _, eff_priv = await registry.resolve_probe_context(
        request.capability, project_id=request.project_id
    )
    inline_secret = ca.clean_secret(request.api_key)
    if request.provider_preset == "fastembed":
        return await discover_provider_models(
            capability=request.capability,
            provider_preset="fastembed",
            refresh=request.refresh,
            allow_private_endpoints=eff_priv,
            ttl_seconds=ttl_seconds,
            extra_secrets=(inline_secret,),
        )

    preset_meta = mr.get_provider_preset(request.provider_preset)
    raw_base = (
        request.base_url
        if request.base_url is not None
        else preset_meta.base_url_for(request.capability)
    )
    checked = _validate_target_inputs(
        request.provider_preset,
        request.capability,
        raw_base,
        None,
        allow_priv=eff_priv,
        secrets=(inline_secret,),
    )
    if isinstance(checked, md.ModelDiscoveryResponse):
        return checked
    valid_base, _ = checked

    resolved_key = await registry.resolve_probe_secret(
        request.capability,
        inline_key=request.api_key,
        target_url=valid_base,
        project_id=request.project_id,
    )
    return await discover_provider_models(
        capability=request.capability,
        provider_preset=request.provider_preset,
        base_url=valid_base,
        api_key=resolved_key,
        refresh=request.refresh,
        allow_private_endpoints=eff_priv,
        http_client=http_client,
        timeout_seconds=timeout_seconds,
        ttl_seconds=ttl_seconds,
        extra_secrets=(inline_secret,),
    )


__all__ = [
    "DEFAULT_DISCOVERY_TIMEOUT_S",
    "DEFAULT_DISCOVERY_TTL_S",
    "clear_discovery_cache",
    "discover_models",
    "discover_provider_models",
]
