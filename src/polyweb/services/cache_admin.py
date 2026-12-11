"""System cache admin service: atomic vault+settings CAS, probes, and SystemOne tester."""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from urllib.parse import urlsplit

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from polyweb.adapters.cache_classifier import build_query_classifier, classify_systemone_mock
from polyweb.adapters.cache_embedding import build_embedding_provider, effective_embedding_model
from polyweb.adapters.cache_reranker import build_reranker_provider
from polyweb.infrastructure.encrypted_store import EncryptedDbSecretStore
from polyweb.infrastructure.secrets import AsyncSecretStore
from polyweb.models.cache import (
    CacheBackendKind,
    ClassificationResult,
    ClassifierBackendKind,
    EffectiveCachePolicy,
    EmbeddingBackendKind,
    RerankBackendKind,
)
from polyweb.models.cache_admin import (
    CacheConnectionTestRequest,
    CacheConnectionTestResult,
    CacheSecretSlotsStatus,
    CacheSystemConfigResponse,
    CacheSystemConfigUpdate,
    CacheTestTarget,
)
from polyweb.models.projects import DEFAULT_INSTALLATION_ACCOUNT_ID, PermissionAction
from polyweb.models.settings import (
    SystemCacheDefaults,
    SystemSettingsDocument,
    SystemSettingsUpdate,
)
from polyweb.models.users import UserPrincipal
from polyweb.persistence.cache.qdrant_store import QdrantSemanticStore
from polyweb.persistence.storage import SQLiteRepository
from polyweb.services.authorization import ScopedAuthorizationService, system_query
from polyweb.services.cache_policy import classify_query_heuristic, embedding_fingerprint
from polyweb.services.cache_semantic import VAULT_SERVICES, vault_slot_name
from polyweb.services.cache_service import CacheService
from polyweb.services.control_access import run_control_read
from polyweb.services.settings import SettingsService


class CacheClassifierError(RuntimeError):
    """Raised when an external SystemOne HTTP classifier cannot be invoked or fails."""


def _normalized_origin(url: str | None) -> tuple[str, str, int] | None:
    if not url or not url.strip():
        return None
    parsed = urlsplit(url.strip())
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    if scheme not in ("http", "https") or not host:
        return None
    try:
        port = parsed.port
    except ValueError:
        return None
    if port is None:
        port = 443 if scheme == "https" else 80
    return (scheme, host, port)


def _config_fingerprint(cfg: SystemCacheDefaults) -> str | None:
    model_id = effective_embedding_model(cfg.embedding_backend, cfg.embedding_model)
    return embedding_fingerprint(model_id=model_id, dimensions=cfg.embedding_dimensions)


async def _slot_configured(store: AsyncSecretStore | None, slot: str) -> bool:
    if store is None:
        return False
    val = await store.get(slot)
    return bool(val)


async def _secret_slots_status(
    store: AsyncSecretStore | None,
    *,
    vault_revision: int,
) -> CacheSecretSlotsStatus:
    return CacheSecretSlotsStatus(
        qdrant_configured=await _slot_configured(store, vault_slot_name("qdrant", vault_revision)),
        embedding_configured=await _slot_configured(
            store, vault_slot_name("embedding", vault_revision)
        ),
        rerank_configured=await _slot_configured(store, vault_slot_name("rerank", vault_revision)),
        classifier_configured=await _slot_configured(
            store, vault_slot_name("classifier", vault_revision)
        ),
    )


def _extract_secret_mutations(
    update: CacheSystemConfigUpdate,
) -> dict[str, tuple[str | None, bool]]:
    def _clean(secret: object) -> str | None:
        if secret is None:
            return None
        raw = str(getattr(secret, "get_secret_value", lambda: "")()).strip()
        return raw or None

    return {
        "qdrant": (_clean(update.qdrant_api_key), update.clear_qdrant_api_key),
        "embedding": (_clean(update.embedding_api_key), update.clear_embedding_api_key),
        "rerank": (_clean(update.rerank_api_key), update.clear_rerank_api_key),
        "classifier": (_clean(update.classifier_api_key), update.clear_classifier_api_key),
    }


async def _apply_vault_mutations_in_session(
    session: AsyncSession,
    secret_store: EncryptedDbSecretStore,
    mutations: dict[str, tuple[str | None, bool]],
    *,
    prev_rev: int,
    next_rev: int,
) -> None:
    """Write revision-scoped immutable slots inside the settings ``BEGIN IMMEDIATE`` tx."""

    for service in VAULT_SERVICES:
        old_slot = vault_slot_name(service, prev_rev)
        new_slot = vault_slot_name(service, next_rev)
        new_val, clear = mutations[service]
        if clear:
            await secret_store.tombstone_in_session(session, old_slot)
            await secret_store.tombstone_in_session(session, new_slot)
        elif new_val is not None:
            await secret_store.create_slot_in_session(session, new_slot, new_val)
        else:
            existing = await secret_store.get_in_session(session, old_slot)
            if existing:
                await secret_store.create_slot_in_session(session, new_slot, existing)


async def _apply_vault_mutations_fallback(
    secret_store: AsyncSecretStore,
    mutations: dict[str, tuple[str | None, bool]],
    *,
    prev_rev: int,
    next_rev: int,
) -> None:
    """Fallback for non-DB ``AsyncSecretStore`` test doubles after CAS has committed."""

    for service in VAULT_SERVICES:
        old_slot = vault_slot_name(service, prev_rev)
        new_slot = vault_slot_name(service, next_rev)
        new_val, clear = mutations[service]
        if clear:
            await secret_store.delete(old_slot)
            await secret_store.delete(new_slot)
        elif new_val is not None:
            await secret_store.set(new_slot, new_val)
        else:
            existing = await secret_store.get(old_slot)
            if existing:
                await secret_store.set(new_slot, existing)


async def get_system_cache_config(
    repository: SQLiteRepository,
    secret_store: AsyncSecretStore | None,
    principal: UserPrincipal,
) -> CacheSystemConfigResponse:
    """Read current system cache infrastructure settings and vault slot status."""

    doc = await SettingsService(repository).get_system_settings(principal)
    return CacheSystemConfigResponse(
        revision=doc.revision,
        config=doc.cache,
        embedding_fingerprint=_config_fingerprint(doc.cache),
        secrets=await _secret_slots_status(secret_store, vault_revision=doc.cache.vault_revision),
        namespace_reset_notice=False,
    )


def _has_secret_mutation(mutations: dict[str, tuple[str | None, bool]]) -> bool:
    return any(new_val is not None or clear for new_val, clear in mutations.values())


def _make_tx_vault_hook(
    secret_store: AsyncSecretStore | None,
    mutations: dict[str, tuple[str | None, bool]],
) -> (
    Callable[[AsyncSession, SystemSettingsDocument, SystemSettingsDocument | None], Awaitable[None]]
    | None
):
    if not isinstance(secret_store, EncryptedDbSecretStore) or not _has_secret_mutation(mutations):
        return None
    db_store = secret_store

    async def _before_commit(
        session: AsyncSession,
        saved_doc: SystemSettingsDocument,
        prev_doc: SystemSettingsDocument | None,
    ) -> None:
        prev_rev = prev_doc.cache.vault_revision if prev_doc is not None else 0
        await _apply_vault_mutations_in_session(
            session,
            db_store,
            mutations,
            prev_rev=prev_rev,
            next_rev=saved_doc.cache.vault_revision,
        )

    return _before_commit


async def _apply_vault_fallback_if_needed(
    secret_store: AsyncSecretStore | None,
    mutations: dict[str, tuple[str | None, bool]],
    *,
    prev_rev: int,
    next_rev: int,
) -> None:
    if (
        secret_store is None
        or isinstance(secret_store, EncryptedDbSecretStore)
        or not _has_secret_mutation(mutations)
    ):
        return
    await _apply_vault_mutations_fallback(
        secret_store, mutations, prev_rev=prev_rev, next_rev=next_rev
    )


async def update_system_cache_config(
    repository: SQLiteRepository,
    secret_store: AsyncSecretStore | None,
    principal: UserPrincipal,
    update: CacheSystemConfigUpdate,
) -> CacheSystemConfigResponse:
    """Update system cache settings and vault keys atomically in one CAS transaction."""

    settings_svc = SettingsService(repository)
    current = await settings_svc.get_system_settings(principal)
    old_fp = _config_fingerprint(current.cache)
    mutations = _extract_secret_mutations(update)
    has_secrets = _has_secret_mutation(mutations)

    saved = await settings_svc.update_system_settings(
        principal,
        SystemSettingsUpdate(
            expected_revision=update.expected_revision,
            routing=current.routing,
            execution=current.execution,
            trace=current.trace,
            safety_limits=current.safety_limits,
            cache=update.config,
        ),
        bump_cache_vault_revision=has_secrets and secret_store is not None,
        before_commit=_make_tx_vault_hook(secret_store, mutations),
    )
    await _apply_vault_fallback_if_needed(
        secret_store,
        mutations,
        prev_rev=current.cache.vault_revision,
        next_rev=saved.cache.vault_revision,
    )
    new_fp = _config_fingerprint(saved.cache)
    return CacheSystemConfigResponse(
        revision=saved.revision,
        config=saved.cache,
        embedding_fingerprint=new_fp,
        secrets=await _secret_slots_status(secret_store, vault_revision=saved.cache.vault_revision),
        namespace_reset_notice=old_fp is not None and new_fp is not None and old_fp != new_fp,
    )


async def _resolve_probe_secret(
    inline: str | None,
    secret_store: AsyncSecretStore | None,
    *,
    service: str,
    vault_revision: int,
    probe_url: str | None,
    saved_url: str | None,
) -> str | None:
    if inline is not None and inline.strip():
        return inline.strip()
    if secret_store is None:
        return None
    # Never send a stored vault secret to a caller-overridden origin.
    if probe_url is not None:
        probe_origin = _normalized_origin(probe_url)
        saved_origin = _normalized_origin(saved_url)
        if probe_origin is None or probe_origin != saved_origin:
            return None
    return await secret_store.get(vault_slot_name(service, vault_revision))


def _pick[T](override: T | None, fallback: T) -> T:
    return override if override is not None else fallback


async def _probe_embedding(
    req: CacheConnectionTestRequest,
    saved: SystemCacheDefaults,
    secret_store: AsyncSecretStore | None,
) -> tuple[bool, int | None, int | None, str]:
    backend = req.embedding_backend or saved.embedding_backend
    dims = req.embedding_dimensions or saved.embedding_dimensions
    if backend is EmbeddingBackendKind.NONE:
        return False, None, dims, "Embedding backend is set to 'none'"
    inline_key = req.embedding_api_key.get_secret_value() if req.embedding_api_key else None
    api_key = await _resolve_probe_secret(
        inline_key,
        secret_store,
        service="embedding",
        vault_revision=saved.vault_revision,
        probe_url=req.embedding_base_url,
        saved_url=saved.embedding_base_url,
    )
    provider = build_embedding_provider(
        backend=backend,
        base_url=_pick(req.embedding_base_url, saved.embedding_base_url),
        model=_pick(req.embedding_model, saved.embedding_model),
        api_key=api_key,
    )
    if provider is None:
        return False, None, dims, "Embedding base URL is required for HTTP embedding backends"
    try:
        ok, detected, detail = await provider.probe(configured_dimensions=dims)
        return ok, detected, dims, detail
    finally:
        await provider.aclose()


async def _probe_rerank(
    req: CacheConnectionTestRequest,
    saved: SystemCacheDefaults,
    secret_store: AsyncSecretStore | None,
) -> tuple[bool, str]:
    backend = req.rerank_backend or saved.rerank_backend
    if backend is RerankBackendKind.NONE:
        return False, "Reranker backend is set to 'none'"
    inline_key = req.rerank_api_key.get_secret_value() if req.rerank_api_key else None
    api_key = await _resolve_probe_secret(
        inline_key,
        secret_store,
        service="rerank",
        vault_revision=saved.vault_revision,
        probe_url=req.rerank_base_url,
        saved_url=saved.rerank_base_url,
    )
    provider = build_reranker_provider(
        backend=backend,
        base_url=_pick(req.rerank_base_url, saved.rerank_base_url),
        model=_pick(req.rerank_model, saved.rerank_model),
        api_key=api_key,
    )
    if provider is None:
        return False, "Reranker base URL is required"
    try:
        return await provider.probe()
    finally:
        await provider.aclose()


async def _probe_vector_store(
    req: CacheConnectionTestRequest,
    saved: SystemCacheDefaults,
    cache: CacheService,
    secret_store: AsyncSecretStore | None,
) -> tuple[bool, str]:
    backend = req.backend or saved.backend
    if backend is CacheBackendKind.SQLITE:
        if cache.bundle.semantic is None:
            return True, "Embedded SQLite exact/URL cache ready"
        return await cache.bundle.semantic.health_check()
    url = req.qdrant_url if req.qdrant_url is not None else saved.qdrant_url
    if not url:
        return False, "Qdrant URL is required when backend is 'qdrant'"
    collection = req.qdrant_collection or saved.qdrant_collection
    api_key = await _resolve_probe_secret(
        req.qdrant_api_key.get_secret_value() if req.qdrant_api_key else None,
        secret_store,
        service="qdrant",
        vault_revision=saved.vault_revision,
        probe_url=req.qdrant_url,
        saved_url=saved.qdrant_url,
    )
    store = QdrantSemanticStore(url=url, collection=collection, api_key=api_key)
    try:
        return await store.health_check()
    finally:
        await store.aclose()


async def _probe_classifier(
    req: CacheConnectionTestRequest,
    saved: SystemCacheDefaults,
    secret_store: AsyncSecretStore | None,
) -> tuple[bool, str]:
    backend = req.classifier_backend or saved.classifier_backend
    if backend is ClassifierBackendKind.HEURISTIC:
        return True, "Built-in deterministic heuristic classifier ready (<0.1 ms)"
    base_url = _pick(req.classifier_base_url, saved.classifier_base_url)
    model = _pick(req.classifier_model, saved.classifier_model)
    api_key = await _resolve_probe_secret(
        req.classifier_api_key.get_secret_value() if req.classifier_api_key else None,
        secret_store,
        service="classifier",
        vault_revision=saved.vault_revision,
        probe_url=req.classifier_base_url,
        saved_url=saved.classifier_base_url,
    )
    clf = build_query_classifier(backend=backend, base_url=base_url, model=model, api_key=api_key)
    if clf is None:
        return False, "SystemOne HTTP base URL is required"
    try:
        return await clf.probe()
    finally:
        await clf.aclose()


async def test_cache_connection(
    repository: SQLiteRepository,
    cache: CacheService,
    secret_store: AsyncSecretStore | None,
    principal: UserPrincipal,
    req: CacheConnectionTestRequest,
) -> CacheConnectionTestResult:
    """Validate reachability, auth, and vector dimensions for one cache subsystem."""

    saved = (await SettingsService(repository).get_system_settings(principal)).cache
    t0 = time.perf_counter()
    detected: int | None = None
    configured: int | None = None
    if req.target is CacheTestTarget.EMBEDDING:
        ok, detected, configured, detail = await _probe_embedding(req, saved, secret_store)
    elif req.target is CacheTestTarget.RERANK:
        ok, detail = await _probe_rerank(req, saved, secret_store)
    elif req.target is CacheTestTarget.VECTOR_STORE:
        ok, detail = await _probe_vector_store(req, saved, cache, secret_store)
    else:
        ok, detail = await _probe_classifier(req, saved, secret_store)
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    mismatch = bool(detected is not None and configured is not None and detected != configured)
    return CacheConnectionTestResult(
        target=req.target,
        ok=ok,
        latency_ms=elapsed_ms,
        detail=detail,
        detected_dimensions=detected,
        configured_dimensions=configured,
        dimension_mismatch=mismatch,
        tested_at=datetime.now(UTC),
    )


async def classify_query_interactive(
    repository: SQLiteRepository,
    secret_store: AsyncSecretStore | None,
    principal: UserPrincipal,
    *,
    query: str,
    backend_override: ClassifierBackendKind | None = None,
) -> ClassificationResult:
    """Classify one sample query via SystemOne mock, SystemOne HTTP, or heuristic."""

    system_doc = await SettingsService(repository).get_system_settings(principal)
    backend = backend_override or system_doc.cache.classifier_backend
    policy = EffectiveCachePolicy(
        cache_ttl_seconds=system_doc.execution.cache_ttl_seconds,
        cache_ttl_dynamic_seconds=system_doc.execution.cache_ttl_dynamic_seconds,
        cache_ttl_evergreen_seconds=system_doc.execution.cache_ttl_evergreen_seconds,
    )
    if backend is ClassifierBackendKind.HEURISTIC:
        return classify_query_heuristic(query, policy=policy)
    if backend is ClassifierBackendKind.SYSTEMONE_MOCK:
        return classify_systemone_mock(query, policy=policy)

    async def _require_write(session: AsyncSession) -> None:
        await ScopedAuthorizationService(repository).require_in_session(
            session,
            system_query(
                principal,
                PermissionAction.SYSTEM_SETTINGS_WRITE,
                account_id=DEFAULT_INSTALLATION_ACCOUNT_ID,
            ),
        )

    await run_control_read(repository, _require_write)
    api_key = await _resolve_probe_secret(
        None,
        secret_store,
        service="classifier",
        vault_revision=system_doc.cache.vault_revision,
        probe_url=None,
        saved_url=system_doc.cache.classifier_base_url,
    )
    clf = build_query_classifier(
        backend=backend,
        base_url=system_doc.cache.classifier_base_url,
        model=system_doc.cache.classifier_model,
        api_key=api_key,
    )
    if clf is None:
        raise CacheClassifierError("SystemOne HTTP base URL is not configured")
    try:
        return await clf.classify(query, policy=policy)
    except (httpx.HTTPError, ValueError, TypeError) as exc:
        raise CacheClassifierError(f"SystemOne HTTP classifier failed: {exc}") from exc
    finally:
        await clf.aclose()


__all__ = [
    "CacheClassifierError",
    "classify_query_interactive",
    "get_system_cache_config",
    "test_cache_connection",
    "update_system_cache_config",
]
