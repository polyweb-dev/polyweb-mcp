"""System cache admin service: atomic vault+settings CAS and same-origin secret resolution.

Implements every safety invariant modeled in ``formal/tla/CacheAdminVaultCAS.tla``:
immutable revision-scoped vault slots (``cache.<slot>.r<vault_revision>``), atomic
``BEGIN IMMEDIATE`` vault mutations via ``SettingsService.update_system_settings(...,
before_commit=...)``, automatic tombstoning on origin change without a new key
(``change_url_no_key``), and same-origin SSRF-safe probe secret resolution
(``resolve_probe_secret`` / ``_resolve_probe_secret``). Public helper hooks are
exported in ``__all__`` so ``cache_admin_probes.py`` can compose without importing
private internals or duplicating redaction/authorization logic.
"""

from __future__ import annotations

import inspect
import logging
import re
from collections.abc import Awaitable, Callable, Sequence
from ipaddress import ip_address
from typing import Final, Protocol, runtime_checkable
from urllib.parse import SplitResult, quote, urlsplit

from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncSession

from polyweb.adapters.cache_classifier import DEFAULT_OPENROUTER_BASE_URL
from polyweb.adapters.cache_embedding import DEFAULT_FASTEMBED_MODEL
from polyweb.infrastructure.encrypted_store import SecretSlotConflict
from polyweb.infrastructure.secrets import AsyncSecretStore
from polyweb.models import cache as cm
from polyweb.models import cache_admin as ca
from polyweb.models import settings as sm
from polyweb.models.projects import DEFAULT_INSTALLATION_ACCOUNT_ID, PermissionAction
from polyweb.models.users import UserPrincipal
from polyweb.persistence.storage import SQLiteRepository
from polyweb.services.authorization import ScopedAuthorizationService
from polyweb.services.cache_policy import embedding_fingerprint, resolve_qdrant_collection_name
from polyweb.services.control_access import require_system_permission, run_control_read
from polyweb.services.settings import (
    SettingsConflict,
    SettingsRevisionConflict,
    SettingsService,
    SettingsStorageUnavailable,
)

type ConfigUpdatedCallback = Callable[[sm.SystemSettingsDocument], Awaitable[None] | None]
type _Origin = tuple[str, str, int]
type _SlotPlan = dict[str, tuple[str | None, bool]]
type _BeforeCommitHook = Callable[
    [AsyncSession, sm.SystemSettingsDocument, sm.SystemSettingsDocument | None],
    Awaitable[None],
]

_LOGGER = logging.getLogger(__name__)

VAULT_SLOTS: Final[tuple[str, ...]] = ("qdrant", "embedding", "rerank", "classifier")
_EMBED_DEFAULT_MODELS: Final[dict[cm.EmbeddingBackendKind, str]] = {
    cm.EmbeddingBackendKind.TEI: "default",
    cm.EmbeddingBackendKind.FASTEMBED: DEFAULT_FASTEMBED_MODEL,
}
_SLOT_URL_ATTRS: Final[dict[str, str]] = {
    "qdrant": "qdrant_url",
    "embedding": "embedding_base_url",
    "rerank": "rerank_base_url",
    "classifier": "classifier_base_url",
}
_URL_RE: Final[re.Pattern[str]] = re.compile(r"(?i)\b(?:https?|ftp|wss?|rediss?)://\S+")
_QVAL: Final[str] = r"""(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*')"""
_AUTH_RE: Final[re.Pattern[str]] = re.compile(
    r"(?i)(?:"
    r"""(["']?)\bauthorization\1\s*[:=]\s*"""
    rf"(?:{_QVAL}|(?:bearer|basic|token|apikey|api-key|digest)\s+\S+|\S+)"
    r"|\bbearer\s+\S+"
    r"""|(["']?)\b(?:x[-_])?(?:api[-_]?key|token|password|secret)\2\s*[=:]\s*"""
    rf"(?:{_QVAL}|\S+)"
    r")"
)
_CTRL_RE: Final[re.Pattern[str]] = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]+")
_BAD_ORIGIN_CHAR_RE: Final[re.Pattern[str]] = re.compile(r"[\s?#\\\x00-\x1f\x7f-\x9f\u2028\u2029]")
_TRACEBACK_RE: Final[re.Pattern[str]] = re.compile(r"(?i)traceback\s*\(most recent call last\).*")
_PCT_HEX_RE: Final[re.Pattern[str]] = re.compile(r"%[0-9A-F]{2}")


@runtime_checkable
class _SessionSecretStore(Protocol):
    """Session-scoped encrypted secret store matching ``EncryptedDbSecretStore``."""

    async def get_in_session(self, session: AsyncSession, name: str) -> str | None: ...
    async def create_slot_in_session(
        self, session: AsyncSession, name: str, value: str
    ) -> None: ...
    async def tombstone_in_session(self, session: AsyncSession, name: str) -> None: ...


def require_bool(value: object, name: str) -> bool:
    """Validate that a boolean policy flag is a strict ``bool`` (never ``int``)."""

    if not isinstance(value, bool):
        raise TypeError(f"{name} must be a bool")
    return value


def vault_slot_name(slot: str, vault_revision: int = 0) -> str:
    """Return the canonical immutable vault slot name ``cache.<slot>.r<vault_revision>``."""

    if not isinstance(slot, str):
        raise TypeError("slot must be a string")
    if slot not in VAULT_SLOTS:
        raise ValueError(f"unknown cache vault slot: {slot!r}")
    if isinstance(vault_revision, bool) or not isinstance(vault_revision, int):
        raise TypeError("vault_revision must be an integer")
    if vault_revision < 0:
        raise ValueError("vault_revision must be >= 0")
    return f"cache.{slot}.r{vault_revision}"


def _normalize_origin_host(raw: str) -> str | None:
    host = raw.strip().strip("[]")
    if not host:
        return None
    if not host.isascii():
        try:
            host = host.encode("idna").decode("ascii")
        except UnicodeError:
            return None
    cleaned = host.rstrip(".").lower()
    if not cleaned:
        return None
    try:
        return str(ip_address(cleaned))
    except ValueError:
        return cleaned


def _parse_origin_port(parsed: SplitResult, scheme: str) -> int | None:
    if "@" in parsed.netloc or "%" in parsed.netloc or parsed.netloc.endswith(":"):
        return None
    try:
        port = parsed.port
    except ValueError:
        return None
    if port == 0:
        return None
    if port is not None:
        return port
    return 443 if scheme == "https" else 80


def _normalized_origin(url: str | None) -> _Origin | None:
    cleaned = url.strip() if url else ""
    if not cleaned or _BAD_ORIGIN_CHAR_RE.search(cleaned):
        return None
    try:
        parsed = urlsplit(cleaned)
    except ValueError:
        return None
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        return None
    port = _parse_origin_port(parsed, scheme)
    host = _normalize_origin_host(parsed.hostname or "")
    return (scheme, host, port) if port is not None and host is not None else None


def slot_url(cfg: sm.SystemCacheDefaults, slot: str) -> str | None:
    """Return the effective configured endpoint URL for one cache vault slot."""

    if slot not in _SLOT_URL_ATTRS:
        raise ValueError(f"unknown cache vault slot: {slot!r}")
    raw: str | None = getattr(cfg, _SLOT_URL_ATTRS[slot])
    return DEFAULT_OPENROUTER_BASE_URL if slot == "classifier" and raw is None else raw


def _config_fingerprint(cfg: sm.SystemCacheDefaults) -> str | None:
    if cfg.embedding_backend is cm.EmbeddingBackendKind.NONE:
        return None
    model = cfg.embedding_model or _EMBED_DEFAULT_MODELS.get(cfg.embedding_backend)
    return embedding_fingerprint(model_id=model, dimensions=cfg.embedding_dimensions)


def _strip_or_none(value: str | None) -> str | None:
    return value.strip() or None if value is not None else None


def clean_secret(secret: SecretStr | None) -> str | None:
    """Extract a stripped non-empty secret string from ``SecretStr | None``."""

    return _strip_or_none(secret.get_secret_value()) if secret is not None else None


def _secret_pattern(secrets: Sequence[str | None]) -> re.Pattern[str] | None:
    patterns: dict[str, int] = {}
    for item in secrets:
        if (cleaned := _strip_or_none(item)) is None:
            continue
        patterns[re.escape(cleaned)] = len(cleaned)
        if (quoted := quote(cleaned, safe="")) != cleaned:
            encoded = _PCT_HEX_RE.sub(lambda m: f"(?i:{m.group(0)})", re.escape(quoted))
            patterns[encoded] = len(quoted)
    if not patterns:
        return None
    ordered = sorted(patterns, key=lambda p: (patterns[p], p), reverse=True)
    return re.compile("|".join(ordered))


def sanitize_detail(
    raw: str,
    *,
    secrets: Sequence[str | None] = (),
    fallback: str = "Connection probe failed",
) -> str:
    """Scrub secrets, URLs, auth headers, control chars, and tracebacks from detail text."""

    text = _TRACEBACK_RE.sub("", _CTRL_RE.sub(" ", raw))
    if (secret_re := _secret_pattern(secrets)) is not None:
        text = secret_re.sub("[REDACTED]", text)
    text = _AUTH_RE.sub("[REDACTED]", _URL_RE.sub("[URL]", text))
    cleaned_text = " ".join(text.split())
    return cleaned_text[: ca.MAX_DETAIL_CHARS].rstrip() if cleaned_text else fallback


def _validate_config_endpoints(cfg: sm.SystemCacheDefaults, *, allow_private: bool) -> None:
    for attr in _SLOT_URL_ATTRS.values():
        if (url := getattr(cfg, attr)) is not None:
            cm.validate_cache_endpoint_url(url, allow_private=allow_private)


async def require_system_write(repository: SQLiteRepository, principal: UserPrincipal) -> None:
    """Enforce live ``SYSTEM_SETTINGS_WRITE`` permission for cache admin mutations/probes."""

    authz = ScopedAuthorizationService(repository)
    await run_control_read(
        repository,
        lambda session: require_system_permission(
            session,
            authz,
            principal,
            PermissionAction.SYSTEM_SETTINGS_WRITE,
            account_id=DEFAULT_INSTALLATION_ACCOUNT_ID,
        ),
    )


async def _slot_configured(store: AsyncSecretStore | None, slot: str, vault_revision: int) -> bool:
    if store is None:
        return False
    return _strip_or_none(await store.get(vault_slot_name(slot, vault_revision))) is not None


async def _secret_slots_status(
    store: AsyncSecretStore | None, *, vault_revision: int
) -> ca.CacheSecretSlotsStatus:
    return ca.CacheSecretSlotsStatus(
        qdrant_configured=await _slot_configured(store, "qdrant", vault_revision),
        embedding_configured=await _slot_configured(store, "embedding", vault_revision),
        rerank_configured=await _slot_configured(store, "rerank", vault_revision),
        classifier_configured=await _slot_configured(store, "classifier", vault_revision),
    )


def _plan_vault_actions(
    prev_cfg: sm.SystemCacheDefaults,
    next_cfg: sm.SystemCacheDefaults,
    update: ca.CacheSystemConfigUpdate,
) -> _SlotPlan:
    plan: _SlotPlan = {}
    for slot in VAULT_SLOTS:
        new_val = clean_secret(getattr(update, f"{slot}_api_key"))
        clear = bool(getattr(update, f"clear_{slot}_api_key"))
        origin_changed = _normalized_origin(slot_url(prev_cfg, slot)) != _normalized_origin(
            slot_url(next_cfg, slot)
        )
        tombstone = clear or (origin_changed and new_val is None)
        plan[slot] = (None if tombstone else new_val, tombstone)
    return plan


def _require_session_secret_store(secret_store: AsyncSecretStore | None) -> _SessionSecretStore:
    if secret_store is None:
        raise SettingsStorageUnavailable("encrypted secret store is not configured")
    if not isinstance(secret_store, _SessionSecretStore):
        raise SettingsStorageUnavailable(
            "transactional secret store is required for atomic cache config updates"
        )
    return secret_store


async def _apply_vault_plan(
    session: AsyncSession,
    store: _SessionSecretStore,
    plan: _SlotPlan,
    *,
    prev_rev: int,
    next_rev: int,
) -> None:
    for slot in VAULT_SLOTS:
        old_slot, new_slot = vault_slot_name(slot, prev_rev), vault_slot_name(slot, next_rev)
        new_val, tombstone = plan[slot]
        if tombstone:
            await store.tombstone_in_session(session, old_slot)
            await store.tombstone_in_session(session, new_slot)
        elif new_val is not None:
            await store.create_slot_in_session(session, new_slot, new_val)
        elif (
            existing := _strip_or_none(await store.get_in_session(session, old_slot))
        ) is not None:
            await store.create_slot_in_session(session, new_slot, existing)


def _make_before_commit(
    secret_store: _SessionSecretStore,
    fallback_prev_cfg: sm.SystemCacheDefaults,
    update: ca.CacheSystemConfigUpdate,
) -> _BeforeCommitHook:
    async def _before_commit(
        session: AsyncSession,
        saved_doc: sm.SystemSettingsDocument,
        prev_doc: sm.SystemSettingsDocument | None,
    ) -> None:
        prev_cache = prev_doc.cache if prev_doc is not None else fallback_prev_cfg
        plan = _plan_vault_actions(prev_cache, saved_doc.cache, update)
        await _apply_vault_plan(
            session,
            secret_store,
            plan,
            prev_rev=prev_cache.vault_revision,
            next_rev=saved_doc.cache.vault_revision,
        )

    return _before_commit


async def _notify_config_updated(
    callback: ConfigUpdatedCallback | None, saved: sm.SystemSettingsDocument
) -> None:
    if callback is None:
        return
    try:
        res = callback(saved)
        if inspect.isawaitable(res):
            await res
    except Exception:
        _LOGGER.warning("cache_admin.on_config_updated_failed; continuing", exc_info=True)


def _eff_col(cfg: sm.SystemCacheDefaults, fp: str | None) -> str | None:
    if cfg.backend is not cm.CacheBackendKind.QDRANT:
        return None
    return resolve_qdrant_collection_name(cfg.qdrant_collection, fp)


async def get_system_cache_config(
    repository: SQLiteRepository,
    secret_store: AsyncSecretStore | None,
    principal: UserPrincipal,
) -> ca.CacheSystemConfigResponse:
    """Read current system cache infrastructure settings and vault slot presence flags."""

    doc = await SettingsService(repository).get_system_settings(principal)
    fp = _config_fingerprint(doc.cache)
    return ca.CacheSystemConfigResponse(
        revision=doc.revision,
        config=doc.cache,
        embedding_fingerprint=fp,
        effective_qdrant_collection=_eff_col(doc.cache, fp),
        secrets=await _secret_slots_status(secret_store, vault_revision=doc.cache.vault_revision),
        namespace_reset_notice=False,
    )


async def update_system_cache_config(
    repository: SQLiteRepository,
    secret_store: AsyncSecretStore | None,
    principal: UserPrincipal,
    update: ca.CacheSystemConfigUpdate,
    *,
    allow_private_endpoints: bool = True,
    on_config_updated: ConfigUpdatedCallback | None = None,
) -> ca.CacheSystemConfigResponse:
    """Atomically update system cache settings and revision-scoped vault slots via CAS."""

    allow_priv = require_bool(allow_private_endpoints, "allow_private_endpoints")
    await require_system_write(repository, principal)
    _validate_config_endpoints(update.config, allow_private=allow_priv)

    settings_svc = SettingsService(repository)
    current = await settings_svc.get_system_settings(principal)
    if current.revision != update.expected_revision:
        raise SettingsRevisionConflict()

    old_fp = _config_fingerprint(current.cache)
    sanitized_cache = update.config.model_copy(
        update={"vault_revision": current.cache.vault_revision}
    )
    plan = _plan_vault_actions(current.cache, sanitized_cache, update)
    needs_bump = any(val is not None or tomb for val, tomb in plan.values())
    hook = (
        _make_before_commit(_require_session_secret_store(secret_store), current.cache, update)
        if needs_bump
        else None
    )

    try:
        saved = await settings_svc.update_system_settings(
            principal,
            sm.SystemSettingsUpdate(
                expected_revision=update.expected_revision,
                routing=current.routing,
                execution=current.execution,
                trace=current.trace,
                safety_limits=current.safety_limits,
                cache=sanitized_cache,
            ),
            bump_cache_vault_revision=hook is not None,
            before_commit=hook,
        )
    except SecretSlotConflict as error:
        raise SettingsConflict(
            "SETTINGS_CONFLICT",
            "the settings operation conflicts with existing data",
        ) from error
    await _notify_config_updated(on_config_updated, saved)

    new_fp = _config_fingerprint(saved.cache)
    return ca.CacheSystemConfigResponse(
        revision=saved.revision,
        config=saved.cache,
        embedding_fingerprint=new_fp,
        effective_qdrant_collection=_eff_col(saved.cache, new_fp),
        secrets=await _secret_slots_status(secret_store, vault_revision=saved.cache.vault_revision),
        namespace_reset_notice=old_fp is not None and new_fp is not None and old_fp != new_fp,
    )


async def resolve_probe_secret(
    inline: SecretStr | None,
    secret_store: AsyncSecretStore | None,
    *,
    slot: str,
    vault_revision: int,
    target_url: str | None,
    saved_url: str | None,
) -> str | None:
    """Resolve an inline probe key or load the vault slot only on exact same-origin match."""

    if (inline_val := clean_secret(inline)) is not None:
        return inline_val
    if secret_store is None:
        return None
    target_origin = _normalized_origin(target_url)
    if target_origin is None or target_origin != _normalized_origin(saved_url):
        return None
    return _strip_or_none(await secret_store.get(vault_slot_name(slot, vault_revision)))


# Preserve the symbol name cited by formal/tla/CacheAdminVaultCAS.tla:13.
_resolve_probe_secret = resolve_probe_secret
config_fingerprint = _config_fingerprint


__all__ = [
    "VAULT_SLOTS",
    "ConfigUpdatedCallback",
    "clean_secret",
    "config_fingerprint",
    "get_system_cache_config",
    "require_bool",
    "require_system_write",
    "resolve_probe_secret",
    "sanitize_detail",
    "slot_url",
    "update_system_cache_config",
    "vault_slot_name",
]
