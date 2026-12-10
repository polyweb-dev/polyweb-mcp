"""Execution-service cache seam: binding-verified pre-admission search & fetch caching.

Keeps :mod:`polyweb.services.execution` focused on routing and capacity while
running tiered caching strictly after AuthN/AuthZ and project/binding
verification and *before* ``ExecutionAuthority`` queueing or ``LimitRepository``
budget debits.
"""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from polyweb.configuration.config import get_settings
from polyweb.configuration.database import resolve_cache_database_path
from polyweb.models.cache import EffectiveCachePolicy
from polyweb.models.contracts import (
    FetchRequest,
    FetchResponse,
    RoutingMode,
    SearchRequest,
    SearchResponse,
    UsageOperation,
)
from polyweb.models.observability import ExecutionAttribution
from polyweb.models.projects import ProjectContext
from polyweb.persistence.cache.factory import open_sqlite_cache_bundle
from polyweb.persistence.storage import SQLiteRepository
from polyweb.services.cache_service import CacheService

logger = logging.getLogger(__name__)


def build_execution_cache(repository: SQLiteRepository | None) -> CacheService | None:
    """Create a ``polyweb-cache.db``-backed ``CacheService`` when caching is enabled."""

    if repository is None:
        return None
    settings = get_settings()
    if not settings.cache_enabled:
        return None
    db_path = getattr(repository, "database_path", None)
    if not isinstance(db_path, (str, Path)):
        return None
    cache_path = resolve_cache_database_path(
        db_path,
        explicit_cache_database=settings.cache_db,
    )
    try:
        bundle = open_sqlite_cache_bundle(cache_path)
    except (OSError, sqlite3.Error) as exc:
        logger.warning("cache.open.failed_open path=%s error=%s", cache_path, exc)
        return None
    return CacheService(bundle, repository=repository)


async def _verified_provider_key(
    execution: Any,
    request: SearchRequest | FetchRequest,
    operation: UsageOperation,
    context: ProjectContext,
) -> str:
    """Verify live project authorization + usable bindings and return provider scope key."""

    if execution._can_fast_read_plan():
        _policy, _ctx, _cap, candidates = await execution._ranked_candidates_fast(
            context, request, operation
        )
    else:
        from polyweb.services.provider_runtime import routing_policy

        policy = await routing_policy(execution._repository)
        _ctx, _cap, candidates = await execution._ranked_candidates(
            context, request, operation, policy
        )
    if not candidates:
        from polyweb.services.execution_legs import _no_candidates_error

        raise _no_candidates_error(request)
    is_fanout = isinstance(request, SearchRequest) and (
        request.fanout or request.routing.mode is RoutingMode.FANOUT
    )
    if is_fanout:
        providers = ",".join(sorted({candidate.provider for candidate in candidates}))
        return f"fanout:{providers}"
    return str(candidates[0].provider)


async def run_cached_search(
    execution: Any,
    cache: CacheService,
    request: SearchRequest,
    *,
    attribution: ExecutionAttribution,
    context: ProjectContext,
    cache_policy: EffectiveCachePolicy,
    upstream: Callable[[], Awaitable[SearchResponse]],
) -> SearchResponse:
    """Execute one search through L1/L2 cache after verifying live project bindings."""

    provider_key = await _verified_provider_key(execution, request, UsageOperation.SEARCH, context)
    return await cache.execute_search(
        request,
        policy=cache_policy,
        account_id=execution._account_id,
        attribution=attribution,
        provider_key=provider_key,
        upstream=upstream,
    )


async def run_cached_fetch(
    execution: Any,
    cache: CacheService,
    request: FetchRequest,
    *,
    attribution: ExecutionAttribution,
    context: ProjectContext,
    cache_policy: EffectiveCachePolicy,
    upstream: Callable[[], Awaitable[FetchResponse]],
) -> FetchResponse:
    """Execute one fetch through L3 URL cache after verifying live project bindings."""

    provider_key = await _verified_provider_key(execution, request, UsageOperation.FETCH, context)
    return await cache.execute_fetch(
        request,
        policy=cache_policy,
        account_id=execution._account_id,
        attribution=attribution,
        provider_key=provider_key,
        upstream=upstream,
    )


__all__ = ["build_execution_cache", "run_cached_fetch", "run_cached_search"]
