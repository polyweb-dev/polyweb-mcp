"""System cache admin service: config CRUD, encrypted vault keys, and live connection probes."""

from __future__ import annotations

import time
from datetime import UTC, datetime

from polyweb.adapters.cache_classifier import build_query_classifier, classify_systemone_mock
from polyweb.adapters.cache_embedding import build_embedding_provider
from polyweb.adapters.cache_reranker import build_reranker_provider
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
from polyweb.models.settings import SystemCacheDefaults, SystemSettingsUpdate
from polyweb.models.users import UserPrincipal
from polyweb.persistence.cache.qdrant_store import QdrantSemanticStore
from polyweb.persistence.storage import SQLiteRepository
from polyweb.services.cache_policy import classify_query_heuristic, embedding_fingerprint
from polyweb.services.cache_semantic import (
    VAULT_SLOT_CLASSIFIER,
    VAULT_SLOT_EMBEDDING,
    VAULT_SLOT_QDRANT,
    VAULT_SLOT_RERANK,
)
from polyweb.services.cache_service import CacheService
from polyweb.services.settings import SettingsService


async def _slot_configured(store: AsyncSecretStore | None, slot: str) -> bool:
    if store is None:
        return False
    val = await store.get(slot)
    return bool(val)


async def _secret_slots_status(store: AsyncSecretStore | None) -> CacheSecretSlotsStatus:
    return CacheSecretSlotsStatus(
        qdrant_configured=await _slot_configured(store, VAULT_SLOT_QDRANT),
        embedding_configured=await _slot_configured(store, VAULT_SLOT_EMBEDDING),
        rerank_configured=await _slot_configured(store, VAULT_SLOT_RERANK),
        classifier_configured=await _slot_configured(store, VAULT_SLOT_CLASSIFIER),
    )


async def _apply_vault_key(
    store: AsyncSecretStore | None,
    slot: str,
    *,
    new_value: str | None,
    clear: bool,
) -> str | None:
    if store is None:
        return None
    if clear:
        await store.delete(slot)
        return None
    if new_value is not None and new_value.strip():
        await store.set(slot, new_value.strip())
        return slot
    return slot if await _slot_configured(store, slot) else None


async def get_system_cache_config(
    repository: SQLiteRepository,
    secret_store: AsyncSecretStore | None,
    principal: UserPrincipal,
) -> CacheSystemConfigResponse:
    """Read current system cache infrastructure settings and vault slot status."""

    doc = await SettingsService(repository).get_system_settings(principal)
    fp = embedding_fingerprint(
        model_id=doc.cache.embedding_model,
        dimensions=doc.cache.embedding_dimensions,
    )
    return CacheSystemConfigResponse(
        revision=doc.revision,
        config=doc.cache,
        embedding_fingerprint=fp,
        secrets=await _secret_slots_status(secret_store),
        namespace_reset_notice=False,
    )


async def update_system_cache_config(
    repository: SQLiteRepository,
    secret_store: AsyncSecretStore | None,
    principal: UserPrincipal,
    update: CacheSystemConfigUpdate,
) -> CacheSystemConfigResponse:
    """Update system cache settings atomically and persist any supplied vault API keys."""

    settings_svc = SettingsService(repository)
    current = await settings_svc.get_system_settings(principal)
    old_fp = embedding_fingerprint(
        model_id=current.cache.embedding_model,
        dimensions=current.cache.embedding_dimensions,
    )

    qdrant_slot = await _apply_vault_key(
        secret_store,
        VAULT_SLOT_QDRANT,
        new_value=update.qdrant_api_key.get_secret_value() if update.qdrant_api_key else None,
        clear=update.clear_qdrant_api_key,
    )
    embed_slot = await _apply_vault_key(
        secret_store,
        VAULT_SLOT_EMBEDDING,
        new_value=(
            update.embedding_api_key.get_secret_value() if update.embedding_api_key else None
        ),
        clear=update.clear_embedding_api_key,
    )
    rerank_slot = await _apply_vault_key(
        secret_store,
        VAULT_SLOT_RERANK,
        new_value=update.rerank_api_key.get_secret_value() if update.rerank_api_key else None,
        clear=update.clear_rerank_api_key,
    )
    classifier_slot = await _apply_vault_key(
        secret_store,
        VAULT_SLOT_CLASSIFIER,
        new_value=(
            update.classifier_api_key.get_secret_value() if update.classifier_api_key else None
        ),
        clear=update.clear_classifier_api_key,
    )

    next_cache = update.config.model_copy(
        update={
            "qdrant_credential_id": qdrant_slot,
            "embedding_credential_id": embed_slot,
            "rerank_credential_id": rerank_slot,
            "classifier_credential_id": classifier_slot,
        }
    )
    saved = await settings_svc.update_system_settings(
        principal,
        SystemSettingsUpdate(
            expected_revision=update.expected_revision,
            routing=current.routing,
            execution=current.execution,
            trace=current.trace,
            safety_limits=current.safety_limits,
            cache=next_cache,
        ),
    )
    new_fp = embedding_fingerprint(
        model_id=saved.cache.embedding_model,
        dimensions=saved.cache.embedding_dimensions,
    )
    return CacheSystemConfigResponse(
        revision=saved.revision,
        config=saved.cache,
        embedding_fingerprint=new_fp,
        secrets=await _secret_slots_status(secret_store),
        namespace_reset_notice=bool(old_fp and new_fp and old_fp != new_fp),
    )


async def _resolve_probe_secret(
    inline: str | None,
    secret_store: AsyncSecretStore | None,
    slot: str,
) -> str | None:
    if inline is not None and inline.strip():
        return inline.strip()
    if secret_store is None:
        return None
    return await secret_store.get(slot)


async def _probe_embedding(
    req: CacheConnectionTestRequest,
    saved: SystemCacheDefaults,
    secret_store: AsyncSecretStore | None,
) -> tuple[bool, int | None, int | None, str]:
    backend = req.embedding_backend or saved.embedding_backend
    base_url = (
        req.embedding_base_url if req.embedding_base_url is not None else saved.embedding_base_url
    )
    model = req.embedding_model if req.embedding_model is not None else saved.embedding_model
    dims = req.embedding_dimensions or saved.embedding_dimensions
    if backend is EmbeddingBackendKind.NONE:
        return False, None, dims, "Embedding backend is set to 'none'"
    api_key = await _resolve_probe_secret(
        req.embedding_api_key.get_secret_value() if req.embedding_api_key else None,
        secret_store,
        VAULT_SLOT_EMBEDDING,
    )
    provider = build_embedding_provider(
        backend=backend, base_url=base_url, model=model, api_key=api_key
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
    protocol = req.rerank_protocol or saved.rerank_protocol
    base_url = req.rerank_base_url if req.rerank_base_url is not None else saved.rerank_base_url
    model = req.rerank_model if req.rerank_model is not None else saved.rerank_model
    if backend is RerankBackendKind.NONE:
        return False, "Reranker backend is set to 'none'"
    api_key = await _resolve_probe_secret(
        req.rerank_api_key.get_secret_value() if req.rerank_api_key else None,
        secret_store,
        VAULT_SLOT_RERANK,
    )
    provider = build_reranker_provider(
        backend=backend, protocol=protocol, base_url=base_url, model=model, api_key=api_key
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
        VAULT_SLOT_QDRANT,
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
    base_url = (
        req.classifier_base_url
        if req.classifier_base_url is not None
        else saved.classifier_base_url
    )
    model = req.classifier_model if req.classifier_model is not None else saved.classifier_model
    api_key = await _resolve_probe_secret(
        req.classifier_api_key.get_secret_value() if req.classifier_api_key else None,
        secret_store,
        VAULT_SLOT_CLASSIFIER,
    )
    clf = build_query_classifier(backend=backend, base_url=base_url, model=model, api_key=api_key)
    if clf is None:
        return True, "Built-in deterministic heuristic classifier ready"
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
    *,
    query: str,
    backend_override: ClassifierBackendKind | None = None,
) -> ClassificationResult:
    """Classify one sample query via SystemOne mock, SystemOne HTTP, or heuristic."""

    from polyweb.persistence.settings import SystemSettingsRepository
    from polyweb.services.settings import _system_document

    async with repository.session() as session:
        stored = await SystemSettingsRepository(session).get("projects")
    system_doc, _ = _system_document(stored)
    backend = backend_override or system_doc.cache.classifier_backend
    policy = EffectiveCachePolicy(
        cache_ttl_seconds=system_doc.execution.cache_ttl_seconds,
        cache_ttl_dynamic_seconds=system_doc.execution.cache_ttl_dynamic_seconds,
        cache_ttl_semi_static_seconds=system_doc.execution.cache_ttl_semi_static_seconds,
        cache_ttl_evergreen_seconds=system_doc.execution.cache_ttl_evergreen_seconds,
    )
    if backend is ClassifierBackendKind.HEURISTIC:
        return classify_query_heuristic(query, policy=policy)
    if backend is ClassifierBackendKind.SYSTEMONE_MOCK:
        return classify_systemone_mock(query, policy=policy)
    api_key = await _resolve_probe_secret(None, secret_store, VAULT_SLOT_CLASSIFIER)
    clf = build_query_classifier(
        backend=backend,
        base_url=system_doc.cache.classifier_base_url,
        model=system_doc.cache.classifier_model,
        api_key=api_key,
    )
    if clf is None:
        return classify_systemone_mock(query, policy=policy)
    try:
        return await clf.classify(query, policy=policy)
    finally:
        await clf.aclose()


__all__ = [
    "classify_query_interactive",
    "get_system_cache_config",
    "test_cache_connection",
    "update_system_cache_config",
]
