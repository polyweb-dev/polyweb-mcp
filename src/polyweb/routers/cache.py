"""Project-scoped and system-scoped cache management, config, entries, and metrics routes.

Thin transport layer only: authorization delegates to
:class:`~polyweb.services.authorization.ScopedAuthorizationService` via
:mod:`polyweb.services.control_access`, and all cache mutations run through
:class:`~polyweb.services.cache_service.CacheService` and
:mod:`polyweb.services.cache_admin`.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated, Literal, cast
from uuid import UUID

from fastapi import Depends, FastAPI, HTTPException, Query, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from polyweb.infrastructure.secrets import AsyncSecretStore
from polyweb.models.cache import (
    CacheCleanupResult,
    CacheMetricsSnapshot,
    CacheVolatilityTier,
    ClassificationResult,
    EffectiveCachePolicy,
)
from polyweb.models.cache_admin import (
    CacheConnectionTestRequest,
    CacheConnectionTestResult,
    CacheEntriesResponse,
    CacheEntryPinUpdate,
    CacheSystemConfigResponse,
    CacheSystemConfigUpdate,
    SystemOneClassifyRequest,
)
from polyweb.models.projects import (
    DEFAULT_INSTALLATION_ACCOUNT_ID,
    PermissionAction,
    ProjectSettingsDocument,
)
from polyweb.models.users import UserPrincipal
from polyweb.persistence.settings import SystemSettingsRepository
from polyweb.persistence.storage import SQLiteRepository
from polyweb.routers.auth import current_principal
from polyweb.services.authorization import ScopedAuthorizationService, system_query
from polyweb.services.cache_admin import (
    CacheClassifierError,
    classify_query_interactive,
    get_system_cache_config,
    test_cache_connection,
    update_system_cache_config,
)
from polyweb.services.cache_semantic import effective_cache_fingerprint
from polyweb.services.cache_service import CacheService
from polyweb.services.control_access import require_project_permission, run_control_read
from polyweb.services.settings import (
    _system_document,
    project_cache_policy_in_session,
    resolve_cache_policy,
)

_Principal = Annotated[UserPrincipal, Depends(current_principal)]
_PurgeTier = Literal["search", "exact", "semantic", "fetch", "url"]


def _cache_and_repo(request: Request) -> tuple[CacheService, SQLiteRepository]:
    repo = getattr(request.app.state, "repository", None)
    execution = getattr(request.app.state, "execution", None)
    cache = getattr(request.app.state, "cache", None)
    if cache is None and execution is not None:
        cache = execution.cache
    if not isinstance(repo, SQLiteRepository) or not isinstance(cache, CacheService):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="cache service is not configured",
        )
    return cache, repo


def _secret_store(request: Request) -> AsyncSecretStore | None:
    store = getattr(request.app.state, "secret_store", None)
    if store is not None and callable(getattr(store, "get", None)):
        return cast(AsyncSecretStore, store)
    return None


async def _require_project_access(
    repo: SQLiteRepository,
    actor: UserPrincipal,
    project_id: UUID,
    action: PermissionAction,
) -> None:
    async def op(session: AsyncSession) -> None:
        await require_project_permission(
            session,
            ScopedAuthorizationService(repo),
            actor,
            project_id,
            action,
        )

    await run_control_read(repo, op)


async def _require_system_access(
    repo: SQLiteRepository,
    actor: UserPrincipal,
    action: PermissionAction,
) -> None:
    async def op(session: AsyncSession) -> None:
        await ScopedAuthorizationService(repo).require_in_session(
            session,
            system_query(actor, action, account_id=DEFAULT_INSTALLATION_ACCOUNT_ID),
        )

    await run_control_read(repo, op)


async def _system_effective_policy(repo: SQLiteRepository) -> EffectiveCachePolicy:
    async def op(session: AsyncSession) -> EffectiveCachePolicy:
        stored = await SystemSettingsRepository(session).get("projects")
        system_doc, _ = _system_document(stored)
        return resolve_cache_policy(system=system_doc, project=ProjectSettingsDocument())

    return await run_control_read(repo, op)


def _register_project_cache_routes(app: FastAPI) -> None:
    @app.delete("/api/v1/projects/{project_id}/cache", response_model=CacheCleanupResult)
    async def purge_project_cache(
        request: Request,
        principal: _Principal,
        project_id: UUID,
        category: CacheVolatilityTier | None = None,
        tier: _PurgeTier | None = None,
        url_prefix: str | None = None,
        include_pinned: bool = False,
        expired_only: bool = False,
    ) -> CacheCleanupResult:
        """Purge cached search and/or fetch entries for one project."""

        cache, repo = _cache_and_repo(request)
        await _require_project_access(repo, principal, project_id, PermissionAction.SETTINGS_WRITE)
        policy = await _system_effective_policy(repo)
        return await cache.purge(
            project_id=project_id,
            category=category,
            tier=tier,
            url_prefix=url_prefix,
            include_pinned=include_pinned,
            expired_only=expired_only,
            policy=policy,
        )

    @app.post("/api/v1/projects/{project_id}/cache/cleanup", response_model=CacheCleanupResult)
    async def cleanup_project_cache(
        request: Request,
        principal: _Principal,
        project_id: UUID,
    ) -> CacheCleanupResult:
        """Run one bounded expired + value-aware capacity eviction sweep."""

        cache, repo = _cache_and_repo(request)

        async def _load_policy(session: AsyncSession) -> tuple[EffectiveCachePolicy, UUID]:
            ctx = await require_project_permission(
                session,
                ScopedAuthorizationService(repo),
                principal,
                project_id,
                PermissionAction.SETTINGS_WRITE,
            )
            return await project_cache_policy_in_session(session, ctx), ctx.account_id

        policy, account_id = await run_control_read(repo, _load_policy)
        return await cache.run_cleanup(
            policy=policy,
            project_id=project_id,
            account_id=account_id,
        )

    @app.get("/api/v1/projects/{project_id}/cache/metrics", response_model=CacheMetricsSnapshot)
    async def get_project_cache_metrics(
        request: Request,
        principal: _Principal,
        project_id: UUID,
        window_hours: Annotated[int, Query(ge=1, le=720)] = 24,
    ) -> CacheMetricsSnapshot:
        """Return hit-rate, savings, latency, category, and hot-query cache metrics."""

        cache, repo = _cache_and_repo(request)

        async def _load_policy(session: AsyncSession) -> tuple[EffectiveCachePolicy, UUID]:
            ctx = await require_project_permission(
                session,
                ScopedAuthorizationService(repo),
                principal,
                project_id,
                PermissionAction.SETTINGS_READ,
            )
            policy = await project_cache_policy_in_session(session, ctx)
            return policy, ctx.account_id

        policy, account_id = await run_control_read(repo, _load_policy)
        await cache.flush_touches()
        fp = effective_cache_fingerprint(policy)
        return await cache.bundle.store.get_metrics(
            project_id=project_id,
            account_id=account_id,
            window_hours=window_hours,
            max_cache_bytes=policy.max_cache_bytes,
            max_entries=policy.max_entries,
            active_backend=policy.backend,
            active_retrieval_mode=policy.retrieval_mode,
            embedding_fingerprint=fp,
            now=datetime.now(UTC),
        )


def _register_project_cache_entry_routes(app: FastAPI) -> None:
    @app.get("/api/v1/projects/{project_id}/cache/entries", response_model=CacheEntriesResponse)
    async def list_project_cache_entries(
        request: Request,
        principal: _Principal,
        project_id: UUID,
        category: CacheVolatilityTier | None = None,
        kind: str | None = None,
        pinned_only: bool = False,
        limit: Annotated[int, Query(ge=1, le=200)] = 50,
    ) -> CacheEntriesResponse:
        """List active cached entries for inspection and pinning."""

        cache, repo = _cache_and_repo(request)
        await _require_project_access(repo, principal, project_id, PermissionAction.SETTINGS_READ)
        await cache.flush_touches()
        items = await cache.bundle.store.list_entries(
            project_id=project_id,
            account_id=DEFAULT_INSTALLATION_ACCOUNT_ID,
            category=category,
            kind=kind,
            pinned_only=pinned_only,
            limit=limit,
            now=datetime.now(UTC),
        )
        return CacheEntriesResponse(items=items, total=len(items))

    @app.patch("/api/v1/projects/{project_id}/cache/entries/{entry_id}")
    async def pin_project_cache_entry(
        request: Request,
        principal: _Principal,
        project_id: UUID,
        entry_id: str,
        body: CacheEntryPinUpdate,
    ) -> dict[str, object]:
        """Pin or unpin one cached entry to protect it from capacity eviction."""

        cache, repo = _cache_and_repo(request)
        await _require_project_access(repo, principal, project_id, PermissionAction.SETTINGS_WRITE)
        updated = await cache.bundle.store.set_entry_pinned(
            entry_id=entry_id,
            project_id=project_id,
            account_id=DEFAULT_INSTALLATION_ACCOUNT_ID,
            pinned=body.pinned,
        )
        if not updated:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="cache entry not found"
            )
        return {"entry_id": entry_id, "pinned": body.pinned}

    @app.delete("/api/v1/projects/{project_id}/cache/entries/{entry_id}")
    async def delete_project_cache_entry(
        request: Request,
        principal: _Principal,
        project_id: UUID,
        entry_id: str,
    ) -> dict[str, object]:
        """Delete one cached entry and its vector pointer."""

        cache, repo = _cache_and_repo(request)
        await _require_project_access(repo, principal, project_id, PermissionAction.SETTINGS_WRITE)
        policy = await _system_effective_policy(repo)
        removed = await cache.delete_entry(
            entry_id=entry_id,
            project_id=project_id,
            account_id=DEFAULT_INSTALLATION_ACCOUNT_ID,
            policy=policy,
        )
        if not removed:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="cache entry not found"
            )
        return {"entry_id": entry_id, "deleted": True}


def _register_system_cache_routes(app: FastAPI) -> None:
    @app.delete("/api/v1/account/cache", response_model=CacheCleanupResult)
    async def purge_account_cache(
        request: Request,
        principal: _Principal,
        category: CacheVolatilityTier | None = None,
        tier: _PurgeTier | None = None,
        url_prefix: str | None = None,
        include_pinned: bool = False,
        expired_only: bool = False,
    ) -> CacheCleanupResult:
        """Purge cached entries across the installation account (system admin only)."""

        cache, repo = _cache_and_repo(request)
        await _require_system_access(repo, principal, PermissionAction.SYSTEM_SETTINGS_WRITE)
        policy = await _system_effective_policy(repo)
        return await cache.purge(
            account_id=DEFAULT_INSTALLATION_ACCOUNT_ID,
            category=category,
            tier=tier,
            url_prefix=url_prefix,
            include_pinned=include_pinned,
            expired_only=expired_only,
            policy=policy,
        )

    @app.get("/api/v1/system/cache/config", response_model=CacheSystemConfigResponse)
    async def get_system_cache_configuration(
        request: Request,
        principal: _Principal,
    ) -> CacheSystemConfigResponse:
        """Return system cache storage/model/classifier settings and vault key slot presence."""

        _cache, repo = _cache_and_repo(request)
        return await get_system_cache_config(repo, _secret_store(request), principal)

    @app.put("/api/v1/system/cache/config", response_model=CacheSystemConfigResponse)
    async def put_system_cache_configuration(
        request: Request,
        principal: _Principal,
        body: CacheSystemConfigUpdate,
    ) -> CacheSystemConfigResponse:
        """Update system cache storage/model/classifier settings and encrypted vault keys."""

        _cache, repo = _cache_and_repo(request)
        return await update_system_cache_config(repo, _secret_store(request), principal, body)

    @app.post("/api/v1/system/cache/test-connection", response_model=CacheConnectionTestResult)
    async def test_system_cache_connection(
        request: Request,
        principal: _Principal,
        body: CacheConnectionTestRequest,
    ) -> CacheConnectionTestResult:
        """Validate reachability, auth, latency, and dimensions for a cache subsystem."""

        cache, repo = _cache_and_repo(request)
        await _require_system_access(repo, principal, PermissionAction.SYSTEM_SETTINGS_WRITE)
        return await test_cache_connection(repo, cache, _secret_store(request), principal, body)

    @app.post("/api/v1/system/cache/systemone/classify", response_model=ClassificationResult)
    async def classify_with_systemone(
        request: Request,
        principal: _Principal,
        body: SystemOneClassifyRequest,
    ) -> ClassificationResult:
        """Run the SystemOne mock or configured volatility classifier on a sample query."""

        _cache, repo = _cache_and_repo(request)
        try:
            return await classify_query_interactive(
                repo,
                _secret_store(request),
                principal,
                query=body.query,
                backend_override=body.backend,
            )
        except CacheClassifierError as exc:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=str(exc),
            ) from exc

    @app.get("/api/v1/system/cache/metrics", response_model=CacheMetricsSnapshot)
    async def get_system_cache_metrics(
        request: Request,
        principal: _Principal,
        window_hours: Annotated[int, Query(ge=1, le=720)] = 24,
    ) -> CacheMetricsSnapshot:
        """Return installation-wide cache metrics across all projects (system admin only)."""

        cache, repo = _cache_and_repo(request)
        await _require_system_access(repo, principal, PermissionAction.SYSTEM_SETTINGS_READ)
        policy = await _system_effective_policy(repo)
        await cache.flush_touches()
        fp = effective_cache_fingerprint(policy)
        return await cache.bundle.store.get_metrics(
            project_id=None,
            account_id=DEFAULT_INSTALLATION_ACCOUNT_ID,
            window_hours=window_hours,
            max_cache_bytes=policy.max_cache_bytes,
            max_entries=policy.max_entries,
            active_backend=policy.backend,
            active_retrieval_mode=policy.retrieval_mode,
            embedding_fingerprint=fp,
            now=datetime.now(UTC),
        )

    @app.post("/api/v1/system/cache/cleanup", response_model=CacheCleanupResult)
    async def cleanup_system_cache(
        request: Request,
        principal: _Principal,
    ) -> CacheCleanupResult:
        """Run one installation-wide expired + value-aware cleanup sweep (system admin only)."""

        cache, repo = _cache_and_repo(request)
        await _require_system_access(repo, principal, PermissionAction.SYSTEM_SETTINGS_WRITE)
        policy = await _system_effective_policy(repo)
        return await cache.run_cleanup(policy=policy)


def register_cache_routes(app: FastAPI) -> None:
    """Register project-scoped and system-scoped cache HTTP routes on ``app``."""

    _register_project_cache_routes(app)
    _register_project_cache_entry_routes(app)
    _register_system_cache_routes(app)


__all__ = ["register_cache_routes"]
