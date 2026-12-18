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
import json
import logging
import re
from collections.abc import Awaitable, Callable, Sequence
from functools import partial
from ipaddress import ip_address
from typing import Final, Protocol, runtime_checkable
from urllib.parse import SplitResult, quote, urlsplit
from uuid import UUID

from pydantic import SecretStr, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from polyweb.adapters.cache_classifier import DEFAULT_OPENROUTER_BASE_URL
from polyweb.adapters.cache_embedding import DEFAULT_FASTEMBED_MODEL
from polyweb.infrastructure.encrypted_store import (
    ENCRYPTED_SECRET_PREFIX,
    TOMBSTONE_PREFIX,
    SecretSlotConflict,
)
from polyweb.infrastructure.secrets import AsyncSecretStore
from polyweb.models import cache as cm
from polyweb.models import cache_admin as ca
from polyweb.models import projects as pm
from polyweb.models import settings as sm
from polyweb.models.projects import DEFAULT_INSTALLATION_ACCOUNT_ID, PermissionAction
from polyweb.models.users import UserPrincipal
from polyweb.persistence.storage import RuntimeSettingRow, SQLiteRepository
from polyweb.services.authorization import ScopedAuthorizationService
from polyweb.services.cache_policy import embedding_fingerprint, resolve_qdrant_collection_name
from polyweb.services.control_access import require_system_permission, run_control_read
from polyweb.services.settings import (
    SettingsConflict,
    SettingsRevisionConflict,
    SettingsService,
    SettingsStorageUnavailable,
    SettingsValidationError,
)

type _Repo = SQLiteRepository
type _Sec = AsyncSecretStore | None
type _Usr = UserPrincipal
type _PDoc = pm.ProjectSettingsDocument

type ConfigUpdatedCallback = Callable[[sm.SystemSettingsDocument], Awaitable[None] | None]
type _Origin = tuple[str, str, int]
type _SlotPlan = dict[str, tuple[str | None, bool]]
type _BeforeCommitHook = Callable[
    [AsyncSession, sm.SystemSettingsDocument, sm.SystemSettingsDocument | None],
    Awaitable[None],
]

_LOGGER = logging.getLogger(__name__)

VAULT_SLOTS: Final[tuple[str, ...]] = ("qdrant", "embedding", "rerank", "classifier")
PROJECT_VAULT_SLOTS: Final[tuple[str, ...]] = ("rerank", "classifier")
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
_URL_RE: Final[re.Pattern[str]] = re.compile(
    r"(?i)\b(?:https?|ftp|wss?|rediss?|"
    r"postgres(?:ql)?(?:\+\w+)?|mysql(?:\+\w+)?|mariadb(?:\+\w+)?|sqlite(?:\+\w+)?)://\S+"
)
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
class SessionSecretStore(Protocol):
    """Session-scoped encrypted secret store matching ``EncryptedDbSecretStore``."""

    async def get_in_session(self, session: AsyncSession, name: str) -> str | None: ...
    async def create_slot_in_session(
        self, session: AsyncSession, name: str, value: str
    ) -> None: ...
    async def tombstone_in_session(self, session: AsyncSession, name: str) -> None: ...


_SessionSecretStore = SessionSecretStore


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


def project_vault_slot_name(pid: UUID, slot: str, rev: int = 0) -> str:
    if (
        slot not in PROJECT_VAULT_SLOTS
        or not isinstance(rev, int)
        or isinstance(rev, bool)
        or rev < 0
    ):
        raise ValueError("invalid project cache vault slot or revision")
    return f"cache.project.{pid}.{slot}.r{rev}"


def project_slot_url(cfg: pm.ProjectCacheModelOverrides, slot: str) -> str | None:
    if slot not in PROJECT_VAULT_SLOTS:
        raise ValueError("invalid project cache vault slot")
    be = getattr(cfg, f"{slot}_backend")
    if be is None or be is cm.RerankBackendKind.NONE:
        return None
    if slot == "classifier" and be is not cm.ClassifierBackendKind.SYSTEMONE_HTTP:
        return None
    raw: str | None = getattr(cfg, f"{slot}_base_url")
    return DEFAULT_OPENROUTER_BASE_URL if slot == "classifier" and raw is None else raw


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


def require_session_secret_store(secret_store: AsyncSecretStore | None) -> SessionSecretStore:
    """Validate that ``secret_store`` supports transactional session-scoped vault mutations."""

    if secret_store is None:
        raise SettingsStorageUnavailable("encrypted secret store is not configured")
    if not isinstance(secret_store, SessionSecretStore):
        raise SettingsStorageUnavailable(
            "transactional secret store is required for atomic cache config updates"
        )
    return secret_store


_require_session_secret_store = require_session_secret_store


async def apply_vault_plan(
    session: AsyncSession,
    store: SessionSecretStore,
    plan: _SlotPlan,
    *,
    prev_rev: int,
    next_rev: int,
    slots: Sequence[str] = VAULT_SLOTS,
    slot_fn: Callable[[str, int], str] = vault_slot_name,
) -> None:
    """Apply revisioned vault slot creation, copy-forward, and tombstoning inside one session."""

    for slot in slots:
        old_slot, new_slot = slot_fn(slot, prev_rev), slot_fn(slot, next_rev)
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


_apply_vault_plan = apply_vault_plan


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


async def notify_config_updated(
    callback: ConfigUpdatedCallback | None, saved: sm.SystemSettingsDocument
) -> None:
    """Invoke the optional post-commit cache reload hook without failing the HTTP response."""

    if callback is None:
        return
    try:
        res = callback(saved)
        if inspect.isawaitable(res):
            await res
    except Exception:
        _LOGGER.warning("cache_admin.on_config_updated_failed; continuing", exc_info=True)


_notify_config_updated = notify_config_updated


def _eff_col(cfg: sm.SystemCacheDefaults, fp: str | None) -> str | None:
    if cfg.backend is not cm.CacheBackendKind.QDRANT:
        return None
    return resolve_qdrant_collection_name(cfg.qdrant_collection, fp)


async def build_cache_config_response(
    doc: sm.SystemSettingsDocument,
    secret_store: AsyncSecretStore | None,
    *,
    namespace_reset_notice: bool = False,
) -> ca.CacheSystemConfigResponse:
    """Build a ``CacheSystemConfigResponse`` from a committed ``SystemSettingsDocument``."""

    fp = _config_fingerprint(doc.cache)
    return ca.CacheSystemConfigResponse(
        revision=doc.revision,
        config=doc.cache,
        embedding_fingerprint=fp,
        effective_qdrant_collection=_eff_col(doc.cache, fp),
        secrets=await _secret_slots_status(secret_store, vault_revision=doc.cache.vault_revision),
        namespace_reset_notice=namespace_reset_notice,
    )


def _json_row_present(row: RuntimeSettingRow | None, *, default_on_error: bool) -> bool:
    if row is None:
        return False
    try:
        return json.loads(row.value_json) is not None
    except (TypeError, ValueError):
        return default_on_error


async def _has_active_encrypted_slot_row(session: AsyncSession, slot_name: str) -> bool:
    tomb_row = await session.get(RuntimeSettingRow, TOMBSTONE_PREFIX + slot_name)
    if _json_row_present(tomb_row, default_on_error=False):
        return False
    enc_row = await session.get(RuntimeSettingRow, ENCRYPTED_SECRET_PREFIX + slot_name)
    return _json_row_present(enc_row, default_on_error=True)


async def resolve_vault_plan_in_session(
    session: AsyncSession,
    secret_store: AsyncSecretStore | None,
    raw_plan: Sequence[tuple[str, str | None, bool]],
    *,
    prev_rev: int,
    slot_fn: Callable[[str, int], str] = vault_slot_name,
) -> tuple[_SlotPlan, bool]:
    """Resolve raw vault updates/tombstones inside a session without bumping empty slots."""

    plan: _SlotPlan = {}
    needs_bump = False
    for slot, raw_val, wants_tomb in raw_plan:
        val = _strip_or_none(raw_val)
        if val is not None:
            plan[slot] = (val, False)
            needs_bump = True
        elif wants_tomb:
            old_slot = slot_fn(slot, prev_rev)
            if secret_store is not None:
                tx_store = require_session_secret_store(secret_store)
                tomb = _strip_or_none(await tx_store.get_in_session(session, old_slot))
                has_secret = tomb is not None or await _has_active_encrypted_slot_row(
                    session, old_slot
                )
            else:
                if await _has_active_encrypted_slot_row(session, old_slot):
                    require_session_secret_store(secret_store)
                has_secret = False
            plan[slot] = (None, has_secret)
            needs_bump = needs_bump or has_secret
        else:
            plan[slot] = (None, False)
    return plan, needs_bump


async def _resolve_in_session_plan(
    session: AsyncSession,
    secret_store: AsyncSecretStore | None,
    current_cache: sm.SystemCacheDefaults,
    next_cache: sm.SystemCacheDefaults,
    update: ca.CacheSystemConfigUpdate,
) -> tuple[_SlotPlan, bool]:
    actions = _plan_vault_actions(current_cache, next_cache, update)
    raw_plan = [(slot, val, wants_tomb) for slot, (val, wants_tomb) in actions.items()]
    return await resolve_vault_plan_in_session(
        session, secret_store, raw_plan, prev_rev=current_cache.vault_revision
    )


async def read_system_cache_in_session(
    repository: SQLiteRepository, session: AsyncSession
) -> sm.SystemCacheDefaults:
    """Read the live ``SystemCacheDefaults`` inside a caller-owned transaction."""

    return (await SettingsService(repository).read_system_settings_in_session(session)).cache


async def sync_system_cache_vector_in_session(
    repository: SQLiteRepository,
    session: AsyncSession,
    secret_store: AsyncSecretStore | None,
    principal: UserPrincipal,
    *,
    backend: cm.CacheBackendKind,
    qdrant_url: str | None,
    qdrant_collection: str,
    qdrant_api_key: SecretStr | None = None,
    clear_qdrant_api_key: bool = False,
    allow_private_endpoints: bool = True,
) -> sm.SystemSettingsDocument:
    """Atomically sync vector settings and Qdrant vault slot inside a caller's transaction."""

    allow_priv = require_bool(allow_private_endpoints, "allow_private_endpoints")
    await require_system_permission(
        session,
        ScopedAuthorizationService(repository),
        principal,
        PermissionAction.SYSTEM_SETTINGS_WRITE,
        account_id=DEFAULT_INSTALLATION_ACCOUNT_ID,
    )
    settings_svc = SettingsService(repository)
    current = await settings_svc.read_system_settings_in_session(session)
    raw_cache = current.cache.model_dump()
    raw_cache.update(
        backend=backend,
        qdrant_url=qdrant_url,
        qdrant_collection=qdrant_collection,
    )
    try:
        cache_cfg = sm.SystemCacheDefaults.model_validate(raw_cache)
        _validate_config_endpoints(cache_cfg, allow_private=allow_priv)
        cache_upd = ca.CacheSystemConfigUpdate.model_validate(
            {
                "expected_revision": current.revision,
                "config": cache_cfg,
                "qdrant_api_key": qdrant_api_key,
                "clear_qdrant_api_key": clear_qdrant_api_key,
            }
        )
    except ValidationError as exc:
        msg = exc.errors()[0]["msg"] if exc.errors() else "invalid vector configuration"
        raise SettingsValidationError(
            sanitize_detail(msg, fallback="invalid vector configuration")
        ) from None
    except ValueError as exc:
        raise SettingsValidationError(
            sanitize_detail(str(exc), fallback="invalid vector configuration")
        ) from None
    plan, needs_bump = await _resolve_in_session_plan(
        session, secret_store, current.cache, cache_cfg, cache_upd
    )
    hook: _BeforeCommitHook | None = None
    if needs_bump:
        tx_store = require_session_secret_store(secret_store)

        async def _hook(
            ses: AsyncSession,
            saved_doc: sm.SystemSettingsDocument,
            prev_doc: sm.SystemSettingsDocument | None,
        ) -> None:
            prev_rev = prev_doc.cache.vault_revision if prev_doc else current.cache.vault_revision
            await apply_vault_plan(
                ses,
                tx_store,
                plan,
                prev_rev=prev_rev,
                next_rev=saved_doc.cache.vault_revision,
            )

        hook = _hook
    try:
        return await settings_svc.apply_system_settings_in_session(
            session,
            principal,
            sm.SystemSettingsUpdate(
                expected_revision=current.revision,
                routing=current.routing,
                execution=current.execution,
                trace=current.trace,
                safety_limits=current.safety_limits,
                cache=cache_cfg,
            ),
            bump_cache_vault_revision=needs_bump,
            before_commit=hook,
        )
    except SecretSlotConflict as error:
        raise SettingsConflict(
            "SETTINGS_CONFLICT",
            "the settings operation conflicts with existing data",
        ) from error


async def get_system_cache_config(
    repository: SQLiteRepository,
    secret_store: AsyncSecretStore | None,
    principal: UserPrincipal,
) -> ca.CacheSystemConfigResponse:
    """Read current system cache infrastructure settings and vault slot presence flags."""

    doc = await SettingsService(repository).get_system_settings(principal)
    return await build_cache_config_response(doc, secret_store)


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
    await notify_config_updated(on_config_updated, saved)

    new_fp = _config_fingerprint(saved.cache)
    return await build_cache_config_response(
        saved,
        secret_store,
        namespace_reset_notice=old_fp is not None and new_fp is not None and old_fp != new_fp,
    )


async def _proj_resp(
    pid: UUID, rev: int, doc: _PDoc, sys_c: sm.SystemCacheDefaults, store: _Sec
) -> ca.ProjectCacheModelsResponse:
    vr, flds = doc.cache_models_vault_revision, set(ca.ProjectCacheModelsSystemSummary.model_fields)
    has = [
        store is not None
        and _strip_or_none(await store.get(project_vault_slot_name(pid, s, vr))) is not None
        for s in PROJECT_VAULT_SLOTS
    ]
    sd = ca.ProjectCacheModelsSystemSummary.model_validate(sys_c.model_dump(include=flds))
    sec = ca.ProjectCacheModelsSecretsStatus(rerank_configured=has[0], classifier_configured=has[1])
    return ca.ProjectCacheModelsResponse(
        project_id=pid, revision=rev, config=doc.cache_models, system_defaults=sd, secrets=sec
    )


async def get_project_cache_models(
    repository: _Repo, secret_store: _Sec, principal: _Usr, project_id: UUID
) -> ca.ProjectCacheModelsResponse:
    svc = SettingsService(repository)
    doc, rev, sys_d = await svc.get_project_settings_document(principal, project_id)
    return await _proj_resp(project_id, rev, doc, sys_d.cache, secret_store)


async def _plan_proj(
    s: AsyncSession, pid: UUID, cur: _PDoc, upd: ca.ProjectCacheModelsUpdate, store: _Sec
) -> tuple[_SlotPlan, dict[str, str | None]]:
    plan: _SlotPlan = {}
    origs: dict[str, str | None] = {}
    vr = cur.cache_models_vault_revision
    for sl in PROJECT_VAULT_SLOTS:
        nv = clean_secret(getattr(upd, f"{sl}_api_key"))
        clr = bool(getattr(upd, f"clear_{sl}_api_key"))
        no = cm.cache_endpoint_origin(project_slot_url(upd.config, sl))
        if nv is not None and no is None:
            raise SettingsValidationError(f"{sl}_api_key requires an active project {sl} endpoint")
        ps = getattr(cur, f"cache_models_{sl}_vault_origin")
        pc = cm.cache_endpoint_origin(project_slot_url(cur.cache_models, sl))
        chg = (ps != no) if ps is not None else (pc != no)
        old_n = project_vault_slot_name(pid, sl, vr)
        has = ps is not None
        if not has and chg and isinstance(store, _SessionSecretStore):
            has = _strip_or_none(await store.get_in_session(s, old_n)) is not None
        tomb = clr or (chg and nv is None and has)
        plan[sl] = (None if tomb else nv, tomb)
        origs[sl] = None if tomb else (no if nv is not None else ps)
    return plan, origs


async def update_project_cache_models(
    repository: _Repo,
    secret_store: _Sec,
    principal: _Usr,
    project_id: UUID,
    update: ca.ProjectCacheModelsUpdate,
    *,
    allow_private_endpoints: bool = True,
) -> ca.ProjectCacheModelsResponse:
    allow_priv = require_bool(allow_private_endpoints, "allow_private_endpoints")
    sec_op = any(
        getattr(update, f"{s}_api_key") is not None or getattr(update, f"clear_{s}_api_key")
        for s in PROJECT_VAULT_SLOTS
    )
    extra = (PermissionAction.CREDENTIALS_MANAGE_PRIVATE,) if sec_op else ()

    async def _tx(
        s: AsyncSession,
        cur: _PDoc,
        require_perms: Callable[[Sequence[PermissionAction]], Awaitable[None]],
    ) -> tuple[_PDoc, list[str]]:
        for u in (update.config.rerank_base_url, update.config.classifier_base_url):
            if u is not None:
                cm.validate_cache_endpoint_url(u, allow_private=allow_priv)
        plan, origs = await _plan_proj(s, project_id, cur, update, secret_store)
        pv = cur.cache_models_vault_revision
        bump = any(v is not None or t for v, t in plan.values())
        if bump and not sec_op:
            await require_perms((PermissionAction.CREDENTIALS_MANAGE_PRIVATE,))
        nv = pv + 1 if bump else pv
        if bump:
            tx_s = _require_session_secret_store(secret_store)
            fn = partial(project_vault_slot_name, project_id)
            await _apply_vault_plan(
                s, tx_s, plan, prev_rev=pv, next_rev=nv, slots=PROJECT_VAULT_SLOTS, slot_fn=fn
            )
        u_map = {
            "cache_models": update.config,
            "cache_models_vault_revision": nv,
            "cache_models_rerank_vault_origin": origs["rerank"],
            "cache_models_classifier_vault_origin": origs["classifier"],
        }
        flds = pm.ProjectCacheModelOverrides.model_fields
        chg = [
            f"cache_models.{k}"
            for k in flds
            if getattr(cur.cache_models, k) != getattr(update.config, k)
        ]
        return cur.model_copy(update=u_map), [
            *chg,
            *(["cache_models.vault_revision"] if bump else []),
        ]

    svc = SettingsService(repository)
    saved, rev, sys_d = await svc.mutate_project_settings_document(
        principal,
        project_id,
        expected_revision=update.expected_revision,
        extra_permissions=extra,
        transform=_tx,
    )
    return await _proj_resp(project_id, rev, saved, sys_d.cache, secret_store)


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
    "PROJECT_VAULT_SLOTS",
    "VAULT_SLOTS",
    "ConfigUpdatedCallback",
    "SessionSecretStore",
    "apply_vault_plan",
    "build_cache_config_response",
    "clean_secret",
    "config_fingerprint",
    "get_project_cache_models",
    "get_system_cache_config",
    "notify_config_updated",
    "project_slot_url",
    "project_vault_slot_name",
    "read_system_cache_in_session",
    "require_bool",
    "require_session_secret_store",
    "require_system_write",
    "resolve_probe_secret",
    "resolve_vault_plan_in_session",
    "sanitize_detail",
    "slot_url",
    "sync_system_cache_vector_in_session",
    "update_project_cache_models",
    "update_system_cache_config",
    "vault_slot_name",
]
