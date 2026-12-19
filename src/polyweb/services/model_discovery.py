"""Dynamic provider model catalog discovery with SSRF checks, secret scrubbing, and TTL caching."""

from __future__ import annotations

import asyncio
import hashlib
import importlib
import json
import math
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final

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
from polyweb.services import model_discovery_parsers as parsers
from polyweb.services import model_discovery_targets as tgt
from polyweb.services import model_registry as reg
from polyweb.services import settings as ss

DEFAULT_DISCOVERY_TTL_S: Final[float] = 60.0
DEFAULT_DISCOVERY_TIMEOUT_S: Final[float] = 8.0
_MAX_CACHE_ENTRIES: Final[int] = 128
_MAX_DISCOVERY_BODY_BYTES: Final[int] = 2 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class _CacheEntry:
    expires_at: float
    response: md.ModelDiscoveryResponse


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
    return entry.response.model_copy(update={"cached": True}, deep=True)


def _cache_put(
    key: tuple[str, str, str, str], response: md.ModelDiscoveryResponse, ttl_seconds: float
) -> None:
    if isinstance(ttl_seconds, bool) or not math.isfinite(ttl_seconds) or ttl_seconds <= 0.0:
        return
    now = time.monotonic()
    if key not in _DISCOVERY_CACHE and len(_DISCOVERY_CACHE) >= _MAX_CACHE_ENTRIES:
        for k in [ck for ck, cv in _DISCOVERY_CACHE.items() if cv.expires_at <= now]:
            _DISCOVERY_CACHE.pop(k, None)
        if len(_DISCOVERY_CACHE) >= _MAX_CACHE_ENTRIES:
            _DISCOVERY_CACHE.pop(next(iter(_DISCOVERY_CACHE)), None)
    _DISCOVERY_CACHE[key] = _CacheEntry(
        expires_at=now + ttl_seconds,
        response=response.model_copy(update={"cached": False}, deep=True),
    )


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
        if (mid := tgt._opt_str(row, "model")) is not None
        and (
            item := parsers._make_model(
                model_id=mid,
                raw_id=mid,
                name=mid,
                provider="fastembed",
                capability="embedding",
                description=tgt._opt_str(row, "description"),
                dimensions=parsers._extract_item_dims(row),
                capabilities=("embedding",),
            )
        )
        is not None
    ]
    res = md.ModelDiscoveryResponse(
        ok=True,
        models=tgt._finalize_models(models, preset="fastembed", capability=capability, secrets=()),
        provider_preset="fastembed",
        capability=capability,
        endpoint_url="local://fastembed",
        cached=False,
        fetched_at=now,
        manual_entry_allowed=True,
    )
    _cache_put(cache_key, res, ttl_seconds)
    return res


class CatalogTooLargeError(ValueError):
    """Raised when an upstream HTTP body exceeds the configured byte cap."""


async def _send_get(
    client: httpx.AsyncClient, url: str, headers: Mapping[str, str], timeout: httpx.Timeout
) -> httpx.Response:
    req_headers = {**headers, "Accept-Encoding": "identity"}
    req = httpx.Request("GET", url, headers=req_headers, extensions={"timeout": timeout.as_dict()})
    return await client.send(req, auth=None, follow_redirects=False, stream=True)


def _check_body_size(size: int, max_bytes: int) -> None:
    if size > max_bytes:
        raise CatalogTooLargeError()


async def read_bounded_body(
    resp: httpx.Response, *, max_bytes: int = _MAX_DISCOVERY_BODY_BYTES
) -> bytes:
    """Stream an HTTP response body while enforcing a strict upper byte bound."""
    encoding = (resp.headers.get("content-encoding") or "").strip().lower()
    if encoding not in ("", "identity"):
        raise CatalogTooLargeError("unexpected compressed response body")
    raw_cl = (resp.headers.get("content-length") or "").strip()
    if raw_cl.isdigit():
        _check_body_size(int(raw_cl), max_bytes)
    if resp.is_stream_consumed:
        _check_body_size(len(resp.content), max_bytes)
        return resp.content
    buf = bytearray()
    async for chunk in resp.aiter_raw():
        _check_body_size(len(buf) + len(chunk), max_bytes)
        buf.extend(chunk)
    return bytes(buf)


async def _fetch_catalog_response(
    client: httpx.AsyncClient,
    target: tgt._CatalogTarget,
    timeout: httpx.Timeout,
    url_box: list[str],
) -> tuple[int, bytes | None, str]:
    headers = target.headers or {"Accept": "application/json"}
    url_box[0] = target.endpoint_url
    resp = await _send_get(client, url_box[0], headers, timeout)
    try:
        if resp.status_code in (404, 405) and target.fallback_url is not None:
            await resp.aclose()
            url_box[0] = target.fallback_url
            resp = await _send_get(client, url_box[0], headers, timeout)
        if not (200 <= resp.status_code < 300):
            return resp.status_code, None, url_box[0]
        return resp.status_code, await read_bounded_body(resp), url_box[0]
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
    target: tgt._CatalogTarget,
    http_client: httpx.AsyncClient | None,
    timeout_seconds: float,
    secrets: Sequence[str | None],
) -> md.ModelDiscoveryResponse:
    client, owns_client, timeout = resolve_cache_http_client(timeout_seconds, http_client)
    url_box = [target.endpoint_url]
    try:
        status_code, raw_body, used_url = await _fetch_catalog_response(
            client, target, timeout, url_box
        )
    except CatalogTooLargeError:
        msg = "Model catalog response exceeded the 2 MiB size limit. Enter a model ID manually."
        return _error_response(preset, capability, url_box[0], msg, secrets=secrets)
    except (httpx.HTTPError, OSError, ValueError) as exc:
        msg = _network_error_message(exc, secrets)
        return _error_response(preset, capability, url_box[0], msg, secrets=secrets)
    finally:
        if owns_client:
            await client.aclose()

    if raw_body is None:
        ok_flag, msg = tgt._http_error_feedback(preset, status_code)
        return _error_response(
            preset, capability, used_url, msg, ok=ok_flag, status_code=status_code, secrets=secrets
        )

    try:
        body: object = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        msg = "Endpoint returned invalid JSON for model catalog. Enter a model ID manually."
        return _error_response(
            preset, capability, used_url, msg, status_code=status_code, secrets=secrets
        )

    parsed = parsers._parse_catalog_body(preset, capability, body, secrets=secrets)
    models = tgt._finalize_models(parsed, preset=preset, capability=capability, secrets=secrets)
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
        msg = "Endpoint base URL is required for model discovery."
        return _error_response(preset, capability, None, msg, secrets=secrets)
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

    target = tgt._build_catalog_target(provider_preset, capability, valid_base, clean_key)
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
    preview = tgt._build_catalog_target(
        request.provider_preset, request.capability, valid_base, None
    )
    if preview.unsupported_reason is not None:
        return _error_response(
            request.provider_preset,
            request.capability,
            preview.endpoint_url,
            preview.unsupported_reason,
            ok=True,
            secrets=(inline_secret,),
        )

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
    "CatalogTooLargeError",
    "clear_discovery_cache",
    "discover_models",
    "discover_provider_models",
    "read_bounded_body",
]
