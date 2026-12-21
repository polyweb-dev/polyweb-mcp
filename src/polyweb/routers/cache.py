"""System cache administration HTTP router and shared cache-transport primitives.

Thin transport layer over :mod:`polyweb.services.cache_admin`,
:mod:`polyweb.services.cache_admin_probes`, :mod:`polyweb.services.cache_service`,
and :mod:`polyweb.services.settings`.

Every route uses :class:`_SecretSafeRoute` so FastAPI ``RequestValidationError``
responses never echo ``input``, ``ctx``, or secret ``*_api_key`` values (including
malformed JSON, raw non-dict payloads, and invalid secret fields), and domain
exceptions map cleanly to stable HTTP statuses. Shared resolution, telemetry
flush, metrics query, and cleanup helpers are exported in ``__all__`` for
zero-duplication reuse by project-scoped cache routes.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Coroutine, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Final, Protocol, runtime_checkable
from uuid import UUID

import httpx
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request, Response, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute

from polyweb.configuration.config import get_settings
from polyweb.configuration.database import resolve_cache_database_path
from polyweb.infrastructure.secrets import AsyncSecretStore
from polyweb.models import cache as cm
from polyweb.models import cache_admin as ca
from polyweb.models import settings as sm
from polyweb.models import usage as um
from polyweb.models.projects import ProjectSettingsDocument
from polyweb.models.users import UserPrincipal
from polyweb.persistence.cache.protocols import CacheMetricsStore
from polyweb.persistence.storage import SQLiteRepository
from polyweb.routers.auth import current_principal
from polyweb.services import cache_admin, cache_admin_probes
from polyweb.services import control_errors as ce
from polyweb.services import settings as ss
from polyweb.services.authorization import AuthorizationDenied
from polyweb.services.cache_semantic_core import effective_cache_fingerprint
from polyweb.services.cache_service import CacheService

CachePrincipal = Annotated[UserPrincipal, Depends(current_principal)]
MetricsWindowHours = Annotated[int, Query(ge=1, le=um.MAX_METRICS_WINDOW_HOURS)]

_LOGGER = logging.getLogger(__name__)
_HOUR_S: Final[int] = 3_600
_DAY_S: Final[int] = 86_400
_HOURLY_BUCKET_MAX_HOURS: Final[int] = 48
_503: Final[int] = status.HTTP_503_SERVICE_UNAVAILABLE
_DOMAIN_ERRORS: Final[tuple[type[Exception], ...]] = (
    AuthorizationDenied,
    ss.SettingsConflict,
    ce.ResourceConflict,
    ss.SettingsCorrupt,
    ss.SettingsStorageUnavailable,
    ce.ControlStorageUnavailable,
    ss.SettingsNotFound,
    ce.ResourceNotFound,
    ss.SettingsValidationError,
    ce.ResourceInvalid,
)


@runtime_checkable
class _SecretStoreLike(Protocol):
    async def get(self, name: str) -> str | None: ...
    async def set(self, name: str, value: str) -> None: ...
    async def delete(self, name: str) -> None: ...


@runtime_checkable
class _Flushable(Protocol):
    async def flush(self) -> None: ...


@runtime_checkable
class _ConfigReloadable(Protocol):
    def reload_config(self, document: sm.SystemSettingsDocument) -> Awaitable[None] | None: ...


@runtime_checkable
class _RuntimeInvalidatable(Protocol):
    def invalidate_runtime(self) -> Awaitable[None] | None: ...


@runtime_checkable
class _AuxInvalidatable(Protocol):
    def invalidate_aux_runtimes(self) -> Awaitable[None] | None: ...


_SEC_KEYS: Final = frozenset({"password", "dsn", "api_key", "auth_headers"})


def _extract_secret_values(body: object) -> tuple[str, ...]:
    secrets: list[str] = []
    stack: list[tuple[object, bool]] = [(body, False)]
    while stack:
        node, in_secret = stack.pop()
        if isinstance(node, str):
            if in_secret:
                secrets.append(node)
        elif isinstance(node, Mapping):
            for k, v in node.items():
                is_s = in_secret or (
                    isinstance(k, str) and (k in _SEC_KEYS or k.endswith("_api_key"))
                )
                stack.append((v, is_s))
        elif isinstance(node, (list, tuple)):
            stack.extend((item, in_secret) for item in node)
    return tuple(secrets)


def _inline_api_keys(body: ca.CacheSystemConfigUpdate) -> tuple[str | None, ...]:
    return tuple(
        cache_admin.clean_secret(getattr(body, f"{slot}_api_key"))
        for slot in cache_admin.VAULT_SLOTS
    )


def _validation_error_response(exc: RequestValidationError) -> JSONResponse:
    """Build a secret-free HTTP 422 response stripping ``input``, ``ctx``, and secrets."""
    secrets = _extract_secret_values(exc.body)
    scrub = cache_admin.sanitize_detail
    sanitized: list[dict[str, object]] = [
        {
            "loc": [scrub(str(p), secrets=secrets, fallback="body") for p in err.get("loc", ())],
            "msg": scrub(
                str(err.get("msg", "Invalid request")), secrets=secrets, fallback="Invalid request"
            ),
            "type": str(err.get("type", "value_error")),
        }
        for err in exc.errors()
    ]
    return JSONResponse(status_code=422, content={"detail": sanitized})


def _domain_error_response(exc: Exception) -> JSONResponse:
    """Map typed cache domain errors to stable, sanitized HTTP responses."""
    if isinstance(exc, AuthorizationDenied):
        return JSONResponse(status_code=status.HTTP_403_FORBIDDEN, content={"detail": "forbidden"})
    if isinstance(exc, (ss.SettingsConflict, ce.ResourceConflict)):
        body = {"detail": {"code": exc.code, "message": str(exc)}}
        return JSONResponse(status_code=status.HTTP_409_CONFLICT, content=body)
    if isinstance(exc, ss.SettingsCorrupt):
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={"detail": "stored settings are corrupt"},
        )
    if isinstance(exc, (ss.SettingsStorageUnavailable, ce.ControlStorageUnavailable)):
        detail = cache_admin.sanitize_detail(str(exc), fallback="cache service unavailable")
        return JSONResponse(status_code=_503, content={"detail": detail})
    if isinstance(exc, (ss.SettingsNotFound, ce.ResourceNotFound)):
        return JSONResponse(status_code=status.HTTP_404_NOT_FOUND, content={"detail": "not found"})
    detail = cache_admin.sanitize_detail(str(exc), fallback="invalid request")
    return JSONResponse(status_code=422, content={"detail": detail})


class SecretSafeRoute(APIRoute):
    """APIRoute subclass that redacts 422 validation errors and translates domain errors."""

    def get_route_handler(self) -> Callable[[Request], Coroutine[object, object, Response]]:
        handler = super().get_route_handler()

        async def _safe_handler(request: Request) -> Response:
            try:
                return await handler(request)
            except RequestValidationError as exc:
                return _validation_error_response(exc)
            except _DOMAIN_ERRORS as exc:
                return _domain_error_response(exc)

        return _safe_handler


_SecretSafeRoute = SecretSafeRoute


def resolve_cache_repository(request: Request) -> SQLiteRepository:
    """Return the app's shared ``SQLiteRepository``, or HTTP 503 when unconfigured."""
    repo = getattr(request.app.state, "repository", None)
    if isinstance(repo, SQLiteRepository):
        return repo
    fallback = getattr(getattr(request.app.state, "auth_service", None), "repository", None)
    if isinstance(fallback, SQLiteRepository):
        return fallback
    raise HTTPException(status_code=_503, detail="cache repository is not configured")


def resolve_cache_service(request: Request) -> CacheService | None:
    """Return the active ``CacheService`` from app state or execution service, else ``None``."""
    cache = getattr(request.app.state, "cache", None)
    if isinstance(cache, CacheService):
        return cache
    fallback = getattr(getattr(request.app.state, "execution", None), "cache_service", None)
    return fallback if isinstance(fallback, CacheService) else None


def require_cache_service(request: Request) -> CacheService:
    """Return the active ``CacheService``, or HTTP 503 when caching is unavailable."""
    if (cache := resolve_cache_service(request)) is None:
        raise HTTPException(status_code=_503, detail="cache service is not configured")
    return cache


def resolve_secret_store(request: Request) -> AsyncSecretStore | None:
    """Return the app's configured encrypted secret store, else ``None``."""
    store = getattr(request.app.state, "secret_store", None)
    return store if isinstance(store, _SecretStoreLike) else None


def resolve_allow_private_endpoints(request: Request) -> bool:
    """Resolve whether configured endpoints and probes may target private/loopback hosts."""
    for attr in ("allow_private_endpoints", "cache_allow_private_endpoints"):
        override = getattr(request.app.state, attr, None)
        if isinstance(override, bool):
            return override
    cfg = get_settings()
    canonical = getattr(cfg, "allow_private_endpoints", None)
    legacy = getattr(cfg, "cache_allow_private_endpoints", None)
    return (canonical is True) or (legacy is True)


def resolve_metrics_store(cache: CacheService) -> CacheMetricsStore:
    """Return the ``CacheMetricsStore`` backing ``cache``, or HTTP 503 when absent."""
    store = getattr(cache, "_store", None)
    if isinstance(store, CacheMetricsStore):
        return store
    raise HTTPException(status_code=_503, detail="cache metrics store is not configured")


async def flush_cache_telemetry(cache: CacheService) -> None:
    """Drain buffered cache events and hit touches so metrics and cleanup see fresh state."""
    batcher = getattr(cache, "_telemetry", None)
    if isinstance(batcher, _Flushable):
        await batcher.flush()


async def load_system_cache_policy(
    repository: SQLiteRepository, principal: UserPrincipal
) -> cm.EffectiveCachePolicy:
    """Authorize ``SYSTEM_SETTINGS_READ`` and resolve installation effective cache policy."""
    svc = ss.SettingsService(repository)
    if hasattr(svc, "get_system_cache_policy"):
        return await svc.get_system_cache_policy(principal)
    system_doc = await svc.get_system_settings(principal)
    return ss.resolve_effective_cache_policy(system=system_doc, project=ProjectSettingsDocument())


async def query_cache_metrics(
    cache: CacheService,
    *,
    policy: cm.EffectiveCachePolicy,
    window_hours: int = 24,
    window: um.UsageWindow | None = None,
    scope: str | None = None,
) -> cm.CacheMetricsSnapshot:
    """Flush pending telemetry and return a policy-enriched cache metrics snapshot."""
    store = resolve_metrics_store(cache)
    await flush_cache_telemetry(cache)
    if window is not None:
        resolved_hours = um.usage_window_hours(window)
        window_s = None if resolved_hours is None else resolved_hours * _HOUR_S
        bucket_s = _HOUR_S if window is um.UsageWindow.H24 else _DAY_S
        resolved_window: um.UsageWindow | None = window
    else:
        window_s = window_hours * _HOUR_S
        bucket_s = _HOUR_S if window_hours <= _HOURLY_BUCKET_MAX_HOURS else _DAY_S
        resolved_window = um.usage_window_for_hours(window_hours)
    snapshot = await store.get_metrics_snapshot(
        scope=scope,
        window_seconds=window_s,
        bucket_seconds=bucket_s,
        now=datetime.now(UTC),
    )
    return snapshot.model_copy(
        update={
            "window": resolved_window,
            "max_cache_bytes": policy.max_cache_bytes,
            "max_entries": policy.max_entries,
            "active_backend": policy.backend,
            "active_retrieval_mode": policy.retrieval_mode,
            "active_scope": policy.cache_scope,
            "embedding_fingerprint": effective_cache_fingerprint(policy),
        }
    )


async def run_cache_cleanup(
    cache: CacheService,
    *,
    policy: cm.EffectiveCachePolicy,
    scope: str | None = None,
) -> cm.CacheCleanupResult:
    """Flush telemetry touches and execute one bounded expiry/LRU cache sweep."""
    await flush_cache_telemetry(cache)
    result = await cache.sweep_now(policy, scope=scope, now=datetime.now(UTC))
    if result is None:
        raise HTTPException(status_code=_503, detail="cache cleanup is unavailable")
    return result


def resolve_reload_callback(cache: CacheService | None) -> cache_admin.ConfigUpdatedCallback | None:
    if cache is None:
        return None
    if isinstance(cache, _ConfigReloadable):
        return cache.reload_config
    semantic = cache.semantic_engine
    if isinstance(semantic, _RuntimeInvalidatable):
        return lambda _doc: semantic.invalidate_runtime()
    return None


_reload_callback = resolve_reload_callback


async def _invalidate_aux(cache: CacheService | None) -> None:
    semantic = None if cache is None else cache.semantic_engine
    if isinstance(semantic, _AuxInvalidatable):
        try:
            res = semantic.invalidate_aux_runtimes()
            if res is not None:
                await res
        except Exception:
            _LOGGER.warning("cache_router.invalidate_aux_failed; continuing", exc_info=True)


def resolve_cache_db_path(cache: CacheService | None, repository: SQLiteRepository) -> Path | None:
    store_path = getattr(getattr(cache, "_store", None), "database_path", None)
    if isinstance(store_path, Path):
        return store_path
    repo_path = getattr(repository, "database_path", None)
    if repo_path is None:
        return None
    return resolve_cache_database_path(repo_path, explicit_cache_database=get_settings().cache_db)


_resolve_cache_db_path = resolve_cache_db_path


def resolve_cache_http_client(request: Request) -> httpx.AsyncClient | None:
    client = getattr(request.app.state, "cache_http_client", None)
    return client if isinstance(client, httpx.AsyncClient) else None


_resolve_cache_http_client = resolve_cache_http_client


system_cache_router = APIRouter(
    prefix="/api/v1/system/cache", tags=["cache"], route_class=SecretSafeRoute
)


@system_cache_router.get("/config", response_model=ca.CacheSystemConfigResponse)
async def get_system_cache_config_route(
    request: Request, principal: CachePrincipal
) -> ca.CacheSystemConfigResponse:
    """Return system cache infrastructure configuration and encrypted vault slot presence."""
    repo = resolve_cache_repository(request)
    return await cache_admin.get_system_cache_config(
        repo,
        resolve_secret_store(request),
        principal,
        allow_private_endpoints=resolve_allow_private_endpoints(request),
    )


@system_cache_router.put("/config", response_model=ca.CacheSystemConfigResponse)
async def put_system_cache_config_route(
    request: Request, principal: CachePrincipal, body: ca.CacheSystemConfigUpdate
) -> ca.CacheSystemConfigResponse:
    """Atomically update system cache infrastructure configuration and revisioned vault slots."""
    repo, cache = resolve_cache_repository(request), resolve_cache_service(request)
    try:
        return await cache_admin.update_system_cache_config(
            repo,
            resolve_secret_store(request),
            principal,
            body,
            allow_private_endpoints=resolve_allow_private_endpoints(request),
            on_config_updated=_reload_callback(cache),
        )
    except ValueError as exc:
        if type(exc) is not ValueError:
            raise
        detail = cache_admin.sanitize_detail(
            str(exc), secrets=_inline_api_keys(body), fallback="invalid cache configuration"
        )
        raise HTTPException(status_code=422, detail=detail) from None


@system_cache_router.post("/test-connection", response_model=ca.CacheConnectionTestResponse)
async def test_system_cache_connection_route(
    request: Request, principal: CachePrincipal, body: ca.CacheConnectionTestRequest
) -> ca.CacheConnectionTestResponse:
    """Validate reachability, auth, latency, and dimensions for one cache subsystem."""
    repo, cache = resolve_cache_repository(request), resolve_cache_service(request)
    return await cache_admin_probes.test_connection(
        repo,
        resolve_secret_store(request),
        principal,
        body,
        allow_private_endpoints=resolve_allow_private_endpoints(request),
        cache_db_path=_resolve_cache_db_path(cache, repo),
        http_client=_resolve_cache_http_client(request),
    )


@system_cache_router.post("/systemone/classify", response_model=ca.CacheClassifyResponse)
async def classify_system_cache_query_route(
    request: Request, principal: CachePrincipal, body: ca.CacheClassifyRequest
) -> ca.CacheClassifyResponse:
    """Classify one query with the configured heuristic or external HTTP volatility model."""
    repo = resolve_cache_repository(request)
    return await cache_admin_probes.classify_query(
        repo,
        resolve_secret_store(request),
        principal,
        body,
        allow_private_endpoints=resolve_allow_private_endpoints(request),
        http_client=_resolve_cache_http_client(request),
    )


@system_cache_router.get("/metrics", response_model=cm.CacheMetricsSnapshot)
async def get_system_cache_metrics_route(
    request: Request,
    principal: CachePrincipal,
    window_hours: MetricsWindowHours = 24,
    window: um.UsageWindow | None = None,
) -> cm.CacheMetricsSnapshot:
    """Return installation-wide cache metrics after flushing buffered telemetry."""
    repo = resolve_cache_repository(request)
    policy = await load_system_cache_policy(repo, principal)
    cache = require_cache_service(request)
    return await query_cache_metrics(
        cache, policy=policy, window_hours=window_hours, window=window, scope=None
    )


@system_cache_router.post("/cleanup", response_model=cm.CacheCleanupResult)
async def cleanup_system_cache_route(
    request: Request, principal: CachePrincipal
) -> cm.CacheCleanupResult:
    """Run one installation-wide expired and LRU/capacity cache cleanup sweep."""
    repo = resolve_cache_repository(request)
    await cache_admin.require_system_write(repo, principal)
    policy = await load_system_cache_policy(repo, principal)
    cache = require_cache_service(request)
    return await run_cache_cleanup(cache, policy=policy, scope=None)


project_cache_models_router = APIRouter(
    prefix="/api/v1/projects/{project_id}/cache/models",
    tags=["cache"],
    route_class=_SecretSafeRoute,
)


@project_cache_models_router.get("", response_model=ca.ProjectCacheModelsResponse)
async def get_project_cache_models_route(
    request: Request, principal: CachePrincipal, project_id: UUID
) -> ca.ProjectCacheModelsResponse:
    r, s = resolve_cache_repository(request), resolve_secret_store(request)
    return await cache_admin.get_project_cache_models(r, s, principal, project_id)


@project_cache_models_router.put("", response_model=ca.ProjectCacheModelsResponse)
async def put_project_cache_models_route(
    request: Request, principal: CachePrincipal, project_id: UUID, body: ca.ProjectCacheModelsUpdate
) -> ca.ProjectCacheModelsResponse:
    r, s = resolve_cache_repository(request), resolve_secret_store(request)
    cache = resolve_cache_service(request)
    priv = resolve_allow_private_endpoints(request)
    try:
        res = await cache_admin.update_project_cache_models(
            r, s, principal, project_id, body, allow_private_endpoints=priv
        )
    except ValueError as exc:
        if type(exc) is not ValueError:
            raise
        secs = (
            cache_admin.clean_secret(body.rerank_api_key),
            cache_admin.clean_secret(body.classifier_api_key),
        )
        detail = cache_admin.sanitize_detail(
            str(exc), secrets=secs, fallback="invalid cache config"
        )
        raise HTTPException(status_code=422, detail=detail) from None
    await _invalidate_aux(cache)
    return res


@project_cache_models_router.post("/test-connection", response_model=ca.CacheConnectionTestResponse)
async def test_project_cache_model_connection_route(
    request: Request,
    principal: CachePrincipal,
    project_id: UUID,
    body: ca.ProjectCacheModelProbeRequest,
) -> ca.CacheConnectionTestResponse:
    r, s = resolve_cache_repository(request), resolve_secret_store(request)
    priv, hc = resolve_allow_private_endpoints(request), _resolve_cache_http_client(request)
    return await cache_admin_probes.test_project_cache_model_connection(
        r, s, principal, project_id, body, allow_private_endpoints=priv, http_client=hc
    )


def register_cache_routes(app: FastAPI) -> None:
    """Register system cache administration HTTP routes on ``app``."""
    app.include_router(system_cache_router)
    app.include_router(project_cache_models_router)


__all__ = [
    "CachePrincipal",
    "MetricsWindowHours",
    "SecretSafeRoute",
    "_SecretSafeRoute",
    "flush_cache_telemetry",
    "load_system_cache_policy",
    "project_cache_models_router",
    "query_cache_metrics",
    "register_cache_routes",
    "require_cache_service",
    "resolve_allow_private_endpoints",
    "resolve_cache_db_path",
    "resolve_cache_http_client",
    "resolve_cache_repository",
    "resolve_cache_service",
    "resolve_metrics_store",
    "resolve_reload_callback",
    "resolve_secret_store",
    "run_cache_cleanup",
    "system_cache_router",
]
