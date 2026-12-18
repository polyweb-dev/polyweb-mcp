"""Account-scoped and project-scoped cache management, metrics, and entry routes.

Thin transport layer reusing :class:`~polyweb.routers.cache._SecretSafeRoute` and
shared cache-transport helpers from :mod:`polyweb.routers.cache`. Every project
route verifies live scoped permissions via :mod:`polyweb.services.control_access`,
passes ``account_id=ctx.account_id`` when resolving project cache policy, and
derives tenant-isolated ``project:<account_id>:<project_id>`` scopes via
:func:`polyweb.services.cache_policy.resolve_scope_keys` (fixing ``RB-BUG-2``).
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime
from typing import Annotated, Final, Protocol, runtime_checkable
from urllib.parse import urlsplit, urlunsplit
from uuid import UUID

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request, status
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from polyweb.models import cache as cm
from polyweb.models import cache_admin as ca
from polyweb.models.projects import (
    DEFAULT_INSTALLATION_ACCOUNT_ID,
    PermissionAction,
    ProjectContext,
)
from polyweb.models.usage import UsageWindow
from polyweb.models.users import UserPrincipal
from polyweb.persistence.cache import protocols as cp
from polyweb.persistence.cache.sqlite_maintenance import MAX_LIKE_PATTERN_BYTES
from polyweb.persistence.storage import SQLiteRepository
from polyweb.persistence.transactions import begin_read_snapshot
from polyweb.routers import cache as cr
from polyweb.services import cache_admin
from polyweb.services import control_access as ctl
from polyweb.services import control_errors as ce
from polyweb.services.authorization import ScopedAuthorizationService
from polyweb.services.cache_policy import resolve_scope_keys
from polyweb.services.cache_service import CacheService
from polyweb.services.settings import project_cache_policy_in_session

type _EntryPageFetcher = Callable[[int, int], Awaitable[tuple[list[cm.CacheEntrySummary], int]]]

_LOGGER = logging.getLogger(__name__)
_404: Final[int] = status.HTTP_404_NOT_FOUND
_503: Final[int] = status.HTTP_503_SERVICE_UNAVAILABLE
_SCAN_PAGE_SIZE: Final[int] = 200
_SEARCH_PURGE_TIERS: Final[frozenset[ca.CachePurgeTier]] = frozenset(
    {ca.CachePurgeTier.SEARCH, ca.CachePurgeTier.EXACT, ca.CachePurgeTier.SEMANTIC}
)
_FETCH_PURGE_TIERS: Final[frozenset[ca.CachePurgeTier]] = frozenset(
    {ca.CachePurgeTier.FETCH, ca.CachePurgeTier.URL}
)
_EXACT_ENTRY_KINDS: Final[frozenset[str]] = frozenset({"exact", "search"})
_DEFAULT_ENTRY_KINDS: Final[tuple[cp.EntryKind, ...]] = ("exact", "document")
_MAX_OFFSET: Final[int] = (1 << 63) - 1

EntriesLimit = Annotated[int, Query(ge=1, le=200)]
EntriesOffset = Annotated[int, Query(ge=0, le=_MAX_OFFSET)]


@runtime_checkable
class _ScopeInvalidatable(Protocol):
    async def invalidate_scope(
        self, *, scope: str, include_pinned: bool = False
    ) -> tuple[int, int, list[str]]: ...


def _purge_filters(
    category: cm.CacheVolatilityTier | None = None,
    tier: ca.CachePurgeTier | None = None,
    url_prefix: str | None = None,
    include_pinned: bool = False,
    expired_only: bool = False,
) -> ca.CacheInvalidateRequest:
    try:
        return ca.CacheInvalidateRequest(
            category=category,
            tier=tier,
            url_prefix=url_prefix,
            include_pinned=include_pinned,
            expired_only=expired_only,
        )
    except ValidationError as exc:
        raise ce.ResourceInvalid("invalid_cache_filter", str(exc.errors()[0]["msg"])) from None


PurgeFilters = Annotated[ca.CacheInvalidateRequest, Depends(_purge_filters)]


def _project_scope(ctx: ProjectContext) -> str:
    return resolve_scope_keys(
        scope=cm.CacheScope.PROJECT, account_id=ctx.account_id, project_id=ctx.project_id
    )[1]


def _account_scope(account_id: UUID = DEFAULT_INSTALLATION_ACCOUNT_ID) -> str:
    return resolve_scope_keys(
        scope=cm.CacheScope.ACCOUNT, account_id=account_id, project_id=account_id
    )[1]


def _resolve_maintenance_store(cache: CacheService) -> cp.CacheMaintenanceStore:
    """Return the ``CacheMaintenanceStore`` backing ``cache``, or HTTP 503 when absent."""
    for candidate in (getattr(cache, "_maintenance", None), getattr(cache, "_store", None)):
        if isinstance(candidate, cp.CacheMaintenanceStore):
            return candidate
    raise HTTPException(status_code=_503, detail="cache maintenance store is not configured")


def _resolve_invalidation_store(cache: CacheService) -> _ScopeInvalidatable:
    """Return the scope-invalidatable store backing ``cache``, or HTTP 503 when absent."""
    store = getattr(cache, "_store", None)
    if isinstance(store, _ScopeInvalidatable):
        return store
    raise HTTPException(status_code=_503, detail="cache invalidation store is not configured")


def _require_entry_id(entry_id: str) -> str:
    if not entry_id.strip():
        raise ce.ResourceInvalid("invalid_entry_id", "entry_id must be a non-empty string")
    return entry_id


def _validate_query_filter(query_filter: str | None) -> str | None:
    if query_filter is None:
        return None
    if "\x00" in query_filter:
        raise ce.ResourceInvalid("invalid_query_filter", "query_filter must not contain NUL bytes")
    cleaned = query_filter.strip().lower()
    escaped = cleaned.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    if len(f"%{escaped}%".encode()) > MAX_LIKE_PATTERN_BYTES:
        raise ce.ResourceInvalid(
            "invalid_query_filter",
            f"query_filter exceeds {MAX_LIKE_PATTERN_BYTES}-byte LIKE pattern limit",
        )
    return query_filter


def _schedule_semantic_invalidation(
    cache: CacheService, keys: Sequence[str], policy: cm.EffectiveCachePolicy
) -> None:
    if not keys or (semantic := cache.semantic_engine) is None:
        return
    try:
        semantic.schedule_invalidate(keys, policy)
    except Exception:
        _LOGGER.warning("cache.semantic_invalidate_failed; failing open", exc_info=True)


async def _authorize_project(
    repo: SQLiteRepository, principal: UserPrincipal, project_id: UUID, action: PermissionAction
) -> ProjectContext:
    async def _op(session: AsyncSession) -> ProjectContext:
        return await ctl.require_project_permission(
            session, ScopedAuthorizationService(repo), principal, project_id, action
        )

    return await ctl.run_control_read(repo, _op)


async def _authorize_project_policy(
    repo: SQLiteRepository, principal: UserPrincipal, project_id: UUID, action: PermissionAction
) -> tuple[ProjectContext, cm.EffectiveCachePolicy]:
    async def _op(session: AsyncSession) -> tuple[ProjectContext, cm.EffectiveCachePolicy]:
        await begin_read_snapshot(session)
        ctx = await ctl.require_project_permission(
            session, ScopedAuthorizationService(repo), principal, project_id, action
        )
        policy = await project_cache_policy_in_session(session, ctx, account_id=ctx.account_id)
        return ctx, policy

    return await ctl.run_control_read(repo, _op)


async def _project_cache_context(
    request: Request, principal: UserPrincipal, project_id: UUID, action: PermissionAction
) -> tuple[CacheService, str, cm.EffectiveCachePolicy]:
    """Authorize project access, load its account-bound policy, and resolve ``CacheService``."""
    repo = cr.resolve_cache_repository(request)
    ctx, policy = await _authorize_project_policy(repo, principal, project_id, action)
    return cr.require_cache_service(request), _project_scope(ctx), policy


async def _project_maintenance_context(
    request: Request, principal: UserPrincipal, project_id: UUID, action: PermissionAction
) -> tuple[CacheService, cp.CacheMaintenanceStore, str]:
    """Authorize project access and resolve ``CacheService`` plus its maintenance store."""
    repo = cr.resolve_cache_repository(request)
    ctx = await _authorize_project(repo, principal, project_id, action)
    cache = cr.require_cache_service(request)
    return cache, _resolve_maintenance_store(cache), _project_scope(ctx)


async def _scan_pages(fetch: _EntryPageFetcher) -> list[cm.CacheEntrySummary]:
    """Collect all entries from ``fetch`` across bounded snapshot pages."""
    collected: list[cm.CacheEntrySummary] = []
    offset = 0
    while True:
        page, total = await fetch(_SCAN_PAGE_SIZE, offset)
        if not page:
            break
        collected.extend(page)
        offset += len(page)
        if offset >= total:
            break
    return collected


def _is_unfiltered_purge(filters: ca.CacheInvalidateRequest) -> bool:
    return not any((filters.category, filters.tier, filters.url_prefix, filters.expired_only))


def _filtered_purge_kind(filters: ca.CacheInvalidateRequest) -> cp.EntryFilterKind | None:
    if filters.url_prefix is not None:
        return None if filters.tier in _SEARCH_PURGE_TIERS else "document"
    if filters.tier in _SEARCH_PURGE_TIERS:
        return "exact"
    return "document" if filters.tier in _FETCH_PURGE_TIERS else "all"


def _matches_url_prefix(entry: cm.CacheEntrySummary, prefix: str | None) -> bool:
    if prefix is None:
        return True
    parts = urlsplit(prefix)
    normalized = urlunsplit(
        (parts.scheme.lower(), parts.netloc.lower(), parts.path, parts.query, "")
    )
    return entry.label.startswith(normalized)


def _entry_matches_purge(
    entry: cm.CacheEntrySummary, filters: ca.CacheInvalidateRequest, now: datetime
) -> bool:
    if entry.pinned and not filters.include_pinned:
        return False
    if filters.expired_only and entry.expires_at > now:
        return False
    return filters.category in (None, entry.category) and _matches_url_prefix(
        entry, filters.url_prefix
    )


async def _delete_filtered_entries(
    store: cp.CacheMaintenanceStore,
    *,
    scope: str,
    entries: Sequence[cm.CacheEntrySummary],
    filters: ca.CacheInvalidateRequest,
    now: datetime,
) -> tuple[int, int, list[str]]:
    purged = freed_bytes = 0
    exact_keys: list[str] = []
    for entry in entries:
        if not _entry_matches_purge(entry, filters, now):
            continue
        entry_kind: cp.EntryKind = "exact" if entry.kind in _EXACT_ENTRY_KINDS else "document"
        if not await store.delete_entry(scope=scope, kind=entry_kind, cache_key=entry.entry_id):
            continue
        purged += 1
        freed_bytes += entry.payload_bytes
        if entry_kind == "exact":
            exact_keys.append(entry.entry_id)
    return purged, freed_bytes, exact_keys


async def _purge_scoped_cache(
    cache: CacheService,
    *,
    scope: str,
    filters: ca.CacheInvalidateRequest,
    policy: cm.EffectiveCachePolicy,
) -> cm.CacheCleanupResult:
    """Flush buffered telemetry and purge one scope wholesale or by entry filters."""
    await cr.flush_cache_telemetry(cache)
    now = datetime.now(UTC)
    if _is_unfiltered_purge(filters):
        store = _resolve_invalidation_store(cache)
        exact_del, doc_del, exact_keys = await store.invalidate_scope(
            scope=scope, include_pinned=filters.include_pinned
        )
        _schedule_semantic_invalidation(cache, exact_keys, policy)
        return cm.CacheCleanupResult(purged_removed=exact_del + doc_del, ran_at=now)
    maint = _resolve_maintenance_store(cache)
    if (scan_kind := _filtered_purge_kind(filters)) is None:
        return cm.CacheCleanupResult(ran_at=now)
    entries = await _scan_pages(
        lambda lim, off: maint.list_entries(
            scope=scope, kind=scan_kind, include_expired=True, limit=lim, offset=off, now=now
        )
    )
    purged, freed_bytes, exact_keys = await _delete_filtered_entries(
        maint, scope=scope, entries=entries, filters=filters, now=now
    )
    _schedule_semantic_invalidation(cache, exact_keys, policy)
    return cm.CacheCleanupResult(purged_removed=purged, freed_bytes=freed_bytes, ran_at=now)


async def _match_entry_kind(
    kind: cp.EntryKind | None, predicate: Callable[[cp.EntryKind], Awaitable[bool]]
) -> cp.EntryKind | None:
    for entry_kind in (kind,) if kind is not None else _DEFAULT_ENTRY_KINDS:
        if await predicate(entry_kind):
            return entry_kind
    return None


account_cache_router = APIRouter(
    prefix="/api/v1/account/cache", tags=["cache"], route_class=cr._SecretSafeRoute
)
project_cache_router = APIRouter(
    prefix="/api/v1/projects/{project_id}/cache", tags=["cache"], route_class=cr._SecretSafeRoute
)


@account_cache_router.delete("", response_model=cm.CacheCleanupResult)
async def purge_account_cache_route(
    request: Request, principal: cr.CachePrincipal, filters: PurgeFilters
) -> cm.CacheCleanupResult:
    """Purge account-shared cache entries across the installation account (system admin only)."""
    repo = cr.resolve_cache_repository(request)
    await cache_admin.require_system_write(repo, principal)
    policy = await cr.load_system_cache_policy(repo, principal)
    cache = cr.require_cache_service(request)
    return await _purge_scoped_cache(cache, scope=_account_scope(), filters=filters, policy=policy)


@project_cache_router.delete("", response_model=cm.CacheCleanupResult)
async def purge_project_cache_route(
    request: Request, principal: cr.CachePrincipal, project_id: UUID, filters: PurgeFilters
) -> cm.CacheCleanupResult:
    """Purge cached search and/or fetch entries scoped to one authorized project."""
    cache, scope, policy = await _project_cache_context(
        request, principal, project_id, PermissionAction.SETTINGS_WRITE
    )
    return await _purge_scoped_cache(cache, scope=scope, filters=filters, policy=policy)


@project_cache_router.post("/cleanup", response_model=cm.CacheCleanupResult)
async def cleanup_project_cache_route(
    request: Request, principal: cr.CachePrincipal, project_id: UUID
) -> cm.CacheCleanupResult:
    """Run one bounded expired and LRU/capacity cache cleanup sweep for one project."""
    cache, scope, policy = await _project_cache_context(
        request, principal, project_id, PermissionAction.SETTINGS_WRITE
    )
    return await cr.run_cache_cleanup(cache, policy=policy, scope=scope)


@project_cache_router.get("/metrics", response_model=cm.CacheMetricsSnapshot)
async def get_project_cache_metrics_route(
    request: Request,
    principal: cr.CachePrincipal,
    project_id: UUID,
    window_hours: cr.MetricsWindowHours = 24,
    window: UsageWindow | None = None,
) -> cm.CacheMetricsSnapshot:
    """Return project-scoped cache metrics after flushing buffered telemetry."""
    cache, scope, policy = await _project_cache_context(
        request, principal, project_id, PermissionAction.SETTINGS_READ
    )
    return await cr.query_cache_metrics(
        cache, policy=policy, window_hours=window_hours, window=window, scope=scope
    )


@project_cache_router.get("/entries", response_model=ca.CacheEntryListResponse)
async def list_project_cache_entries_route(
    request: Request,
    principal: cr.CachePrincipal,
    project_id: UUID,
    category: cm.CacheVolatilityTier | None = None,
    kind: cp.EntryFilterKind | None = None,
    query_filter: str | None = None,
    pinned_only: bool = False,
    include_expired: bool = False,
    limit: EntriesLimit = 50,
    offset: EntriesOffset = 0,
) -> ca.CacheEntryListResponse:
    """List cached entries scoped to one authorized project for inspection and pinning."""
    cache, store, scope = await _project_maintenance_context(
        request, principal, project_id, PermissionAction.SETTINGS_READ
    )
    clean_filter = _validate_query_filter(query_filter)
    await cr.flush_cache_telemetry(cache)
    now = datetime.now(UTC)

    def _fetch(
        page_limit: int, page_offset: int
    ) -> Awaitable[tuple[list[cm.CacheEntrySummary], int]]:
        return store.list_entries(
            scope=scope,
            kind=kind or "all",
            query_filter=clean_filter,
            pinned_only=pinned_only,
            include_expired=include_expired,
            limit=page_limit,
            offset=page_offset,
            now=now,
        )

    if category is None:
        items, total = await _fetch(limit, offset)
        return ca.CacheEntryListResponse(items=items, total=total)
    matched = [item for item in await _scan_pages(_fetch) if item.category is category]
    return ca.CacheEntryListResponse(items=matched[offset : offset + limit], total=len(matched))


@project_cache_router.patch("/entries/{entry_id}")
async def pin_project_cache_entry_route(
    request: Request,
    principal: cr.CachePrincipal,
    project_id: UUID,
    entry_id: str,
    body: ca.CachePinRequest,
    kind: cp.EntryKind | None = None,
) -> dict[str, str | bool]:
    """Pin or unpin one project-scoped cache entry to protect it from capacity eviction."""
    _cache, store, scope = await _project_maintenance_context(
        request, principal, project_id, PermissionAction.SETTINGS_WRITE
    )
    key = _require_entry_id(entry_id)
    matched = await _match_entry_kind(
        kind,
        lambda k: store.set_entry_pinned(scope=scope, kind=k, cache_key=key, pinned=body.pinned),
    )
    if matched is None:
        raise HTTPException(status_code=_404, detail="cache entry not found")
    return {"entry_id": key, "pinned": body.pinned}


@project_cache_router.delete("/entries/{entry_id}")
async def delete_project_cache_entry_route(
    request: Request,
    principal: cr.CachePrincipal,
    project_id: UUID,
    entry_id: str,
    kind: cp.EntryKind | None = None,
) -> dict[str, str | bool]:
    """Delete one project-scoped cache entry and schedule L2 vector invalidation."""
    cache, scope, policy = await _project_cache_context(
        request, principal, project_id, PermissionAction.SETTINGS_WRITE
    )
    key = _require_entry_id(entry_id)
    store = _resolve_maintenance_store(cache)
    deleted_kind = await _match_entry_kind(
        kind, lambda k: store.delete_entry(scope=scope, kind=k, cache_key=key)
    )
    if deleted_kind is None:
        raise HTTPException(status_code=_404, detail="cache entry not found")
    if deleted_kind in _EXACT_ENTRY_KINDS:
        _schedule_semantic_invalidation(cache, (key,), policy)
    return {"entry_id": key, "deleted": True}


def register_project_cache_routes(app: FastAPI) -> None:
    """Register account-scoped and project-scoped cache HTTP routes on ``app``."""
    app.include_router(account_cache_router)
    app.include_router(project_cache_router)


__all__ = [
    "account_cache_router",
    "project_cache_router",
    "register_project_cache_routes",
]
