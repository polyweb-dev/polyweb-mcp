"""System cache admin connection probes and interactive volatility classification.

Composes with :mod:`polyweb.services.cache_admin` helpers to provide
``build_embedding_adapter``, SSRF-first ephemeral ``test_connection`` probes,
and interactive OpenRouter Jev ``classify_query`` with heuristic fallback.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import time
from collections.abc import Callable, Sequence
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Final, Literal, Protocol
from uuid import UUID

import httpx
from pydantic import SecretStr

from polyweb.adapters import cache_classifier as cc
from polyweb.adapters import cache_embedding as ce
from polyweb.adapters.cache_reranker import build_reranker_adapter
from polyweb.configuration.database import normalize_real_database_path
from polyweb.infrastructure.secrets import AsyncSecretStore
from polyweb.models import cache as cm
from polyweb.models import cache_admin as ca
from polyweb.models import settings as sm
from polyweb.models.projects import PermissionAction, ProjectSettingsDocument
from polyweb.models.users import UserPrincipal
from polyweb.persistence.cache.protocols import SemanticCacheStore
from polyweb.persistence.cache.qdrant_store import QdrantVectorCacheStore
from polyweb.persistence.cache.sqlite_vec_store import SQLiteVectorCacheStore
from polyweb.persistence.sqlite_fast import active_fast_executor
from polyweb.persistence.storage import SQLiteRepository
from polyweb.services import cache_admin as admin
from polyweb.services import cache_volatility as cv
from polyweb.services.cache_policy import resolve_qdrant_collection_name
from polyweb.services.settings import SettingsService

_LOGGER = logging.getLogger(__name__)
_SQLITE_PROBE_TIMEOUT_S: Final[float] = 1.0

type _SimpleProbe = tuple[bool, str, str | None]
type _ProbeResult = tuple[bool, int | None, int | None, str, str | None]


class _Probeable(Protocol):
    async def health_check(self) -> tuple[bool, str]: ...
    async def aclose(self) -> None: ...


@dataclass(frozen=True, slots=True)
class _ProbeCtx:
    saved: sm.SystemCacheDefaults
    secret_store: AsyncSecretStore | None
    allow_private: bool
    client: httpx.AsyncClient | None = None
    vector_store: SemanticCacheStore | None = None
    cache_db_path: Path | str | None = None
    project_id: UUID | None = None
    project_doc: ProjectSettingsDocument | None = None
    is_project_ov: bool = False


@dataclass(frozen=True, slots=True)
class _PreparedTarget:
    url: str
    api_key: str | None


def build_embedding_adapter(
    *,
    backend: cm.EmbeddingBackendKind,
    base_url: str | None = None,
    model: str | None = None,
    api_key: str | None = None,
    dimensions: int | None = None,
    strict_dimensions: bool = True,
    timeout_seconds: float = 5.0,
    allow_private_endpoints: bool = True,
    client: httpx.AsyncClient | None = None,
) -> ce.EmbeddingAdapter | None:
    """Build an embedding adapter from cache settings, or ``None`` when disabled/unconfigured."""

    allow_priv = admin.require_bool(allow_private_endpoints, "allow_private_endpoints")
    if not isinstance(backend, cm.EmbeddingBackendKind):
        raise TypeError("backend must be an EmbeddingBackendKind")
    if backend is cm.EmbeddingBackendKind.NONE:
        return None
    if backend is cm.EmbeddingBackendKind.FASTEMBED:
        return ce.FastEmbedAdapter(model=model or ce.DEFAULT_FASTEMBED_MODEL, dimensions=dimensions)
    validated_url = cm.validate_cache_endpoint_url(base_url, allow_private=allow_priv)
    if validated_url is None:
        return None
    return ce.OpenAICompatibleEmbeddingAdapter(
        validated_url,
        model=model,
        api_key=api_key,
        dimensions=dimensions,
        backend=backend,
        strict_dimensions=strict_dimensions,
        timeout_seconds=timeout_seconds,
        allow_private=allow_priv,
        client=client,
    )


async def _resolve_probe_api_key(
    ctx: _ProbeCtx, slot: str, inline_key: SecretStr | None, valid_url: str, saved_url: str | None
) -> str | None:
    if ctx.is_project_ov and ctx.project_doc is not None and ctx.project_id is not None:
        api_key = admin.clean_secret(inline_key)
        orig = getattr(ctx.project_doc, f"cache_models_{slot}_vault_origin")
        if (
            api_key is None
            and ctx.secret_store is not None
            and orig is not None
            and cm.cache_endpoint_origin(valid_url) == orig
            and cm.cache_endpoint_origin(saved_url) == orig
        ):
            sn = admin.project_vault_slot_name(
                ctx.project_id, slot, ctx.project_doc.cache_models_vault_revision
            )
            raw_k = await ctx.secret_store.get(sn)
            api_key = raw_k.strip() or None if raw_k is not None else None
        return api_key
    return await admin.resolve_probe_secret(
        inline_key,
        ctx.secret_store,
        slot=slot,
        vault_revision=ctx.saved.vault_revision,
        target_url=valid_url,
        saved_url=saved_url,
    )


async def _prepare_http_probe(
    ctx: _ProbeCtx,
    slot: str,
    override_url: str | None,
    inline_key: SecretStr | None,
    missing_detail: str,
) -> _PreparedTarget | str:
    """Validate target URL against SSRF before reading any same-origin vault secret."""

    saved_url = (
        admin.project_slot_url(ctx.project_doc.cache_models, slot)
        if ctx.is_project_ov and ctx.project_doc is not None
        else admin.slot_url(ctx.saved, slot)
    )
    raw_url = override_url if override_url is not None else saved_url
    if raw_url is None and ctx.is_project_ov and slot == "classifier":
        def_u = cm.default_classifier_base_url(ctx.saved.classifier_backend)
        raw_url = def_u or cm.DEFAULT_CLASSIFIER_BASE_URL
    try:
        valid_url = cm.validate_cache_endpoint_url(raw_url, allow_private=ctx.allow_private)
    except ValueError as exc:
        return str(exc)
    if valid_url is None:
        return missing_detail
    api_key = await _resolve_probe_api_key(ctx, slot, inline_key, valid_url, saved_url)
    return _PreparedTarget(url=valid_url, api_key=api_key)


async def _probe_ephemeral[T: _Probeable](
    factory: Callable[[], T | None], *, missing_detail: str
) -> tuple[bool, str, T | None]:
    try:
        target = factory()
    except ValueError as exc:
        return False, str(exc), None
    if target is None:
        return False, missing_detail, None
    try:
        ok, detail = await target.health_check()
        return ok, detail, target
    finally:
        await target.aclose()


async def _probe_http_target[T: _Probeable](
    ctx: _ProbeCtx,
    slot: str,
    override_url: str | None,
    inline_key: SecretStr | None,
    make_target: Callable[[_PreparedTarget], T | None],
    *,
    missing_url: str,
) -> tuple[bool, str, str | None, T | None]:
    prep = await _prepare_http_probe(ctx, slot, override_url, inline_key, missing_url)
    if isinstance(prep, str):
        return False, prep, None, None
    ok, detail, target = await _probe_ephemeral(
        partial(make_target, prep), missing_detail=missing_url
    )
    return ok, detail, prep.api_key, target


def _request_inline_secrets(req: ca.CacheConnectionTestRequest) -> tuple[str | None, ...]:
    return (
        admin.clean_secret(req.qdrant_api_key),
        admin.clean_secret(req.embedding_api_key),
        admin.clean_secret(req.rerank_api_key),
        admin.clean_secret(req.classifier_api_key),
    )


async def _probe_embedding(req: ca.CacheConnectionTestRequest, ctx: _ProbeCtx) -> _ProbeResult:
    backend = req.embedding_backend or ctx.saved.embedding_backend
    dims = req.embedding_dimensions or ctx.saved.embedding_dimensions
    if backend is cm.EmbeddingBackendKind.NONE:
        return False, None, dims, "Embedding backend is set to 'none'", None
    model = req.embedding_model or ctx.saved.embedding_model
    if backend is cm.EmbeddingBackendKind.FASTEMBED:
        ok, detail, adapter = await _probe_ephemeral(
            partial(build_embedding_adapter, backend=backend, model=model, dimensions=None),
            missing_detail="Embedding adapter unavailable",
        )
        api_key: str | None = None
    else:
        ok, detail, api_key, adapter = await _probe_http_target(
            ctx,
            "embedding",
            req.embedding_base_url,
            req.embedding_api_key,
            lambda prep: build_embedding_adapter(
                backend=backend,
                base_url=prep.url,
                model=model,
                api_key=prep.api_key,
                dimensions=dims,
                strict_dimensions=False,
                allow_private_endpoints=ctx.allow_private,
                client=ctx.client,
            ),
            missing_url="Embedding base URL is required for HTTP embedding backends",
        )
    detected = adapter.dimensions if adapter is not None and ok else None
    return ok, detected, dims, detail, api_key


async def _probe_rerank(req: ca.CacheConnectionTestRequest, ctx: _ProbeCtx) -> _SimpleProbe:
    backend = req.rerank_backend or ctx.saved.rerank_backend
    if backend is cm.RerankBackendKind.NONE:
        return False, "Reranker backend is set to 'none'", None
    model = req.rerank_model or ctx.saved.rerank_model
    ok, detail, api_key, _ = await _probe_http_target(
        ctx,
        "rerank",
        req.rerank_base_url,
        req.rerank_api_key,
        lambda prep: build_reranker_adapter(
            backend=backend,
            base_url=prep.url,
            model=model,
            api_key=prep.api_key,
            allow_private_endpoints=ctx.allow_private,
            client=ctx.client,
        ),
        missing_url="Reranker base URL is required",
    )
    return ok, detail, api_key


def _probe_sqlite_file_readonly(path: Path) -> tuple[bool, str]:
    try:
        resolved = path.resolve()
        if not resolved.exists():
            return True, "Embedded SQLite cache ready (database not initialized yet)"
        if not resolved.is_file():
            return False, "SQLite cache database path must be a file"
        uri = f"{resolved.as_uri()}?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=_SQLITE_PROBE_TIMEOUT_S)) as conn:
            conn.execute("PRAGMA query_only = ON")
            count = int(conn.execute("SELECT COUNT(*) FROM semantic_vectors").fetchone()[0])
        return True, f"SQLite vector store ready ({count} pointers)"
    except (sqlite3.Error, OSError):
        return False, "SQLite vector store unavailable"


async def _probe_sqlite_vector_store(ctx: _ProbeCtx) -> _SimpleProbe:
    store = ctx.vector_store
    if store is not None and store.backend_kind is cm.CacheBackendKind.SQLITE:
        ok, detail = await store.health_check()
        return ok, detail, None
    if ctx.cache_db_path is None:
        return True, "Embedded SQLite cache ready", None
    normalized = normalize_real_database_path(ctx.cache_db_path)
    if normalized is None:
        return False, "SQLite cache database path is invalid", None
    executor = active_fast_executor(normalized)
    if executor is not None:
        ok, detail = await SQLiteVectorCacheStore(executor=executor).health_check()
        return ok, detail if ok else "SQLite vector store unavailable", None
    ok, detail = await asyncio.to_thread(_probe_sqlite_file_readonly, normalized)
    return ok, detail, None


async def _probe_vector_store(req: ca.CacheConnectionTestRequest, ctx: _ProbeCtx) -> _SimpleProbe:
    if (req.backend or ctx.saved.backend) is cm.CacheBackendKind.SQLITE:
        return await _probe_sqlite_vector_store(ctx)
    collection = resolve_qdrant_collection_name(
        req.qdrant_collection or ctx.saved.qdrant_collection, admin.config_fingerprint(ctx.saved)
    )
    ok, detail, api_key, _ = await _probe_http_target(
        ctx,
        "qdrant",
        req.qdrant_url,
        req.qdrant_api_key,
        lambda prep: QdrantVectorCacheStore(
            prep.url,
            collection=collection,
            api_key=prep.api_key,
            allow_private=ctx.allow_private,
            client=ctx.client,
        ),
        missing_url="Qdrant URL is required when backend is 'qdrant'",
    )
    return ok, detail, api_key


async def _probe_classifier(req: ca.CacheConnectionTestRequest, ctx: _ProbeCtx) -> _SimpleProbe:
    backend = req.classifier_backend or ctx.saved.classifier_backend
    if backend is cm.ClassifierBackendKind.HEURISTIC:
        return True, "Built-in deterministic heuristic classifier ready (<0.1 ms)", None
    if backend not in cm.REMOTE_CLASSIFIER_BACKENDS:
        return False, "Classifier backend 'systemone_mock' is not supported", None
    same_be = backend is ctx.saved.classifier_backend
    model = req.classifier_model or (ctx.saved.classifier_model if same_be else None)
    ov = req.classifier_base_url or (None if same_be else cm.default_classifier_base_url(backend))
    ok, detail, api_key, _ = await _probe_http_target(
        ctx,
        "classifier",
        ov,
        req.classifier_api_key,
        lambda prep: cc.build_query_classifier(
            backend=backend,
            base_url=prep.url,
            model=model,
            api_key=prep.api_key,
            allow_private_endpoints=ctx.allow_private,
            client=ctx.client,
        ),
        missing_url=f"Classifier base URL is required for {backend.value}",
    )
    return ok, detail, api_key


async def _dispatch_probe(req: ca.CacheConnectionTestRequest, ctx: _ProbeCtx) -> _ProbeResult:
    if req.target is ca.CacheTestTarget.EMBEDDING:
        return await _probe_embedding(req, ctx)
    if req.target is ca.CacheTestTarget.RERANK:
        ok, detail, key = await _probe_rerank(req, ctx)
    elif req.target is ca.CacheTestTarget.VECTOR_STORE:
        ok, detail, key = await _probe_vector_store(req, ctx)
    else:
        ok, detail, key = await _probe_classifier(req, ctx)
    return ok, None, None, detail, key


async def test_connection(
    repository: SQLiteRepository,
    secret_store: AsyncSecretStore | None,
    principal: UserPrincipal,
    request: ca.CacheConnectionTestRequest,
    *,
    allow_private_endpoints: bool = True,
    vector_store: SemanticCacheStore | None = None,
    cache_db_path: Path | str | None = None,
    http_client: httpx.AsyncClient | None = None,
) -> ca.CacheConnectionTestResponse:
    """Validate reachability, auth, and vector dimensions for one cache subsystem."""

    allow_priv = admin.require_bool(allow_private_endpoints, "allow_private_endpoints")
    await admin.require_system_write(repository, principal)
    saved = (await admin.get_system_cache_config(repository, None, principal)).config
    ctx = _ProbeCtx(saved, secret_store, allow_priv, http_client, vector_store, cache_db_path)
    return await _run_probe_response(request, ctx)


async def _run_probe_response(
    request: ca.CacheConnectionTestRequest, ctx: _ProbeCtx
) -> ca.CacheConnectionTestResponse:
    t0 = time.perf_counter()
    detected: int | None = None
    configured: int | None = None
    resolved_key: str | None = None
    try:
        ok, detected, configured, detail, resolved_key = await _dispatch_probe(request, ctx)
    except Exception as exc:
        ok, detail = False, f"Connection probe failed ({type(exc).__name__})"

    elapsed_ms = round(max(0.0, (time.perf_counter() - t0) * 1000.0), 2)
    mismatch = configured is not None and detected is not None and detected != configured
    fallback = "Connection probe succeeded" if ok else "Connection probe failed"
    secrets = (*_request_inline_secrets(request), resolved_key)
    return ca.CacheConnectionTestResponse(
        target=request.target,
        ok=ok,
        latency_ms=elapsed_ms,
        detail=admin.sanitize_detail(detail, secrets=secrets, fallback=fallback),
        detected_dimensions=detected,
        configured_dimensions=configured,
        dimension_mismatch=mismatch,
        tested_at=datetime.now(UTC),
    )


async def test_project_cache_model_connection(
    repository: SQLiteRepository,
    secret_store: AsyncSecretStore | None,
    principal: UserPrincipal,
    project_id: UUID,
    request: ca.ProjectCacheModelProbeRequest,
    *,
    allow_private_endpoints: bool = True,
    http_client: httpx.AsyncClient | None = None,
) -> ca.CacheConnectionTestResponse:
    """Validate reachability and auth for one project's reranker or SystemOne classifier."""
    allow_priv = admin.require_bool(allow_private_endpoints, "allow_private_endpoints")
    has_k = request.rerank_api_key is not None or request.classifier_api_key is not None
    perms = (
        (PermissionAction.SETTINGS_WRITE, PermissionAction.CREDENTIALS_MANAGE_PRIVATE)
        if has_k
        else (PermissionAction.SETTINGS_WRITE,)
    )
    proj, _, sys_d = await SettingsService(repository).get_project_settings_document(
        principal, project_id, permissions=perms
    )
    sl = request.target
    is_ov = (
        getattr(request, f"{sl}_backend") is not None
        or getattr(proj.cache_models, f"{sl}_backend") is not None
    )
    if not is_ov and (
        getattr(request, f"{sl}_base_url") is not None
        or getattr(request, f"{sl}_model") is not None
    ):
        return ca.CacheConnectionTestResponse(
            target=ca.CacheTestTarget(sl),
            ok=False,
            latency_ms=0.0,
            detail=f"Select a project {sl} backend before overriding {sl} URL or model.",
            tested_at=datetime.now(UTC),
        )
    saved = sys_d.cache
    if is_ov:
        ov_data = proj.cache_models.model_dump()
        if ov_data[f"{sl}_backend"] is None:
            ov_data[f"{sl}_backend"] = getattr(request, f"{sl}_backend")
        saved = sys_d.cache.model_copy(
            update={k: v for k, v in ov_data.items() if k.startswith(f"{sl}_")}
        )
    req_sys = ca.CacheConnectionTestRequest(
        target=ca.CacheTestTarget(sl), **request.model_dump(exclude={"target"})
    )
    ctx = _ProbeCtx(
        saved, secret_store, allow_priv, http_client, None, None, project_id, proj, is_ov
    )
    return await _run_probe_response(req_sys, ctx)


def _classify_heuristic(
    request: ca.CacheClassifyRequest,
    policy: cm.EffectiveCachePolicy,
    *,
    fallback_note: str | None = None,
) -> ca.CacheClassifyResponse:
    t0 = time.perf_counter()
    res = (
        cv.classify_fetch_url_volatility(request.query, policy=policy)
        if request.operation == "fetch"
        else cv.classify_query_heuristic(request.query, policy=policy)
    )
    elapsed_ms = round(max(0.0, (time.perf_counter() - t0) * 1000.0), 3)
    raw_reason = (
        f"Fallback to heuristic ({fallback_note}): {res.reason}" if fallback_note else res.reason
    )
    return ca.CacheClassifyResponse(
        category=res.category,
        sub_category=res.sub_category,
        recommended_ttl_seconds=res.recommended_ttl_seconds,
        confidence=res.confidence,
        source=cm.ClassifierBackendKind.HEURISTIC,
        reason=admin.sanitize_detail(raw_reason, fallback="Heuristic classification"),
        cacheable=res.cacheable,
        inference_ms=elapsed_ms,
    )


def _sanitize_model(raw: str | None, *, secrets: Sequence[str | None], fallback: str) -> str | None:
    if raw is None:
        return None
    cleaned = admin.sanitize_detail(raw, secrets=secrets, fallback=fallback)
    return cleaned[: ca.MAX_MODEL_ID_CHARS].rstrip() if cleaned == raw else fallback


def _build_classify_response(
    res: cm.ClassificationResult,
    *,
    policy: cm.EffectiveCachePolicy,
    operation: Literal["search", "fetch"],
    secrets: Sequence[str | None],
    default_model: str,
) -> ca.CacheClassifyResponse:
    base_ttl = policy.fetch_cache_ttl_seconds if operation == "fetch" else policy.cache_ttl_seconds
    ceiling = cv.ttl_for_volatility(res.category, policy, base_ttl_seconds=base_ttl)
    ttl = min(max(0, res.recommended_ttl_seconds), ceiling) if res.cacheable else 0
    is_jev = isinstance(res, cc.RemoteClassificationResult)
    raw_model = res.model if is_jev else None
    return ca.CacheClassifyResponse(
        category=res.category,
        sub_category=res.sub_category,
        recommended_ttl_seconds=ttl,
        confidence=res.confidence,
        source=res.source,
        reason=admin.sanitize_detail(res.reason, secrets=secrets, fallback="Classified query"),
        cacheable=ttl > 0,
        inference_ms=res.inference_ms if is_jev else None,
        cacheable_score=res.cacheable_score if is_jev else None,
        model=_sanitize_model(raw_model, secrets=secrets, fallback=default_model),
    )


async def _classify_systemone_http(
    request: ca.CacheClassifyRequest, policy: cm.EffectiveCachePolicy, ctx: _ProbeCtx
) -> ca.CacheClassifyResponse:
    be = request.backend or ctx.saved.classifier_backend
    same_be = be is ctx.saved.classifier_backend
    model = ctx.saved.classifier_model if same_be else None
    ov = None if same_be else cm.default_classifier_base_url(be)
    try:
        prep = await _prepare_http_probe(ctx, "classifier", ov, None, "classifier not configured")
        if isinstance(prep, str):
            return _classify_heuristic(request, policy, fallback_note=prep)
        clf = cc.build_query_classifier(
            backend=be,
            base_url=prep.url,
            model=model,
            api_key=prep.api_key,
            allow_private_endpoints=ctx.allow_private,
            client=ctx.client,
        )
        if clf is None:
            return _classify_heuristic(request, policy, fallback_note="classifier not configured")
        try:
            res = await clf.classify(request.query, policy=policy, operation=request.operation)
        finally:
            await clf.aclose()
    except (httpx.HTTPError, OSError, ValueError, TypeError, RuntimeError) as exc:
        err_name = type(exc).__name__
        _LOGGER.warning(
            "cache_admin_probes.classify_failed (%s); falling back to heuristic", err_name
        )
        return _classify_heuristic(request, policy, fallback_note=f"classifier error: {err_name}")
    is_g = be is cm.ClassifierBackendKind.GEMINI
    def_m = cc.DEFAULT_GEMINI_DECISIONS_MODEL if is_g else cc.DEFAULT_JEV_MODEL
    return _build_classify_response(
        res,
        policy=policy,
        operation=request.operation,
        secrets=(prep.api_key,),
        default_model=model or def_m,
    )


async def classify_query(
    repository: SQLiteRepository,
    secret_store: AsyncSecretStore | None,
    principal: UserPrincipal,
    request: ca.CacheClassifyRequest,
    *,
    allow_private_endpoints: bool = True,
    http_client: httpx.AsyncClient | None = None,
) -> ca.CacheClassifyResponse:
    """Classify one query via OpenRouter Jev when configured, falling back cleanly to heuristic."""

    allow_priv = admin.require_bool(allow_private_endpoints, "allow_private_endpoints")
    system_doc = await SettingsService(repository).get_system_settings(principal)
    policy = sm.resolve_cache_policy(system=system_doc, project=ProjectSettingsDocument())
    backend = request.backend or system_doc.cache.classifier_backend

    if backend is cm.ClassifierBackendKind.HEURISTIC:
        return _classify_heuristic(request, policy)
    if backend not in cm.REMOTE_CLASSIFIER_BACKENDS:
        return _classify_heuristic(request, policy, fallback_note="systemone_mock unsupported")

    await admin.require_system_write(repository, principal)
    ctx = _ProbeCtx(system_doc.cache, secret_store, allow_priv, http_client)
    return await _classify_systemone_http(request, policy, ctx)


__all__ = [
    "build_embedding_adapter",
    "classify_query",
    "test_connection",
    "test_project_cache_model_connection",
]
