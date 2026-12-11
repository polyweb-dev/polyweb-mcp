"""Project-scoped and account-scoped cache purge, cleanup, and metrics HTTP routes.

Thin transport layer only: authorization delegates to
:class:`~polyweb.services.authorization.ScopedAuthorizationService` via
:mod:`polyweb.services.control_access`, and all cache mutations run through the
shared :class:`~polyweb.services.cache_service.CacheService`.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import Depends, FastAPI, HTTPException, Query, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from polyweb.models.cache import (
    CacheCleanupResult,
    CacheMetricsSnapshot,
    CacheVolatilityTier,
    EffectiveCachePolicy,
)
from polyweb.models.projects import DEFAULT_INSTALLATION_ACCOUNT_ID, PermissionAction
from polyweb.models.users import UserPrincipal
from polyweb.persistence.storage import SQLiteRepository
from polyweb.routers.auth import current_principal
from polyweb.services.authorization import ScopedAuthorizationService, system_query
from polyweb.services.cache_policy import embedding_fingerprint
from polyweb.services.cache_service import CacheService
from polyweb.services.control_access import require_project_permission, run_control_read
from polyweb.services.settings import project_cache_policy_in_session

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


def register_cache_routes(app: FastAPI) -> None:
    """Register cache purge, cleanup, and metrics routes on ``app``."""

    @app.delete(
        "/api/v1/projects/{project_id}/cache",
        response_model=CacheCleanupResult,
    )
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
        return await cache.purge(
            project_id=project_id,
            category=category,
            tier=tier,
            url_prefix=url_prefix,
            include_pinned=include_pinned,
            expired_only=expired_only,
        )

    @app.delete(
        "/api/v1/account/cache",
        response_model=CacheCleanupResult,
    )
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
        return await cache.purge(
            account_id=DEFAULT_INSTALLATION_ACCOUNT_ID,
            category=category,
            tier=tier,
            url_prefix=url_prefix,
            include_pinned=include_pinned,
            expired_only=expired_only,
        )

    @app.post(
        "/api/v1/projects/{project_id}/cache/cleanup",
        response_model=CacheCleanupResult,
    )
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

    @app.get(
        "/api/v1/projects/{project_id}/cache/metrics",
        response_model=CacheMetricsSnapshot,
    )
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
        fp = embedding_fingerprint(
            model_id=policy.embedding_model,
            dimensions=policy.embedding_dimensions,
        )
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


__all__ = ["register_cache_routes"]
