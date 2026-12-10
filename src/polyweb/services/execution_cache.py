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


async def _verified_plan(
    execution: Any,
    request: SearchRequest | FetchRequest,
    operation: UsageOperation,
    context: ProjectContext,
) -> tuple[str | None, Any]:
    """Verify live authorization + usable, enabled bindings once and return ``(key, plan)``.

    Returns ``(None, plan)`` when no bound provider currently allows ``operation``
    so the caller falls straight through to ``ExecutionService``'s canonical error
    path. Returning ``plan`` avoids repeating the route-plan / health read on a
    cache miss.
    """

    is_fanout = isinstance(request, SearchRequest) and (
        request.fanout or request.routing.mode is RoutingMode.FANOUT
    )
    if execution._can_fast_read_plan():
        plan = await execution._ranked_candidates_fast(
            context, request, operation, prefetch_all=is_fanout
        )
        candidates = plan[3]
    else:
        from polyweb.services.provider_runtime import routing_policy

        policy = await routing_policy(execution._repository)
        live, cap, candidates = await execution._ranked_candidates(
            context, request, operation, policy
        )
        plan = (policy, live, cap, candidates)
    eligible = [candidate for candidate in candidates if candidate.config.allows(operation)]
    if not eligible:
        return None, plan
    if is_fanout:
        providers = ",".join(sorted({candidate.provider for candidate in eligible}))
        return f"fanout:{providers}", plan
    return str(eligible[0].provider), plan


async def run_cached_search(
    execution: Any,
    cache: CacheService,
    request: SearchRequest,
    *,
    attribution: ExecutionAttribution,
    context: ProjectContext,
    cache_policy: EffectiveCachePolicy,
    upstream: Callable[[Any], Awaitable[SearchResponse]],
) -> SearchResponse:
    """Execute one search through L1/L2 cache after verifying live project bindings."""

    provider_key, plan = await _verified_plan(execution, request, UsageOperation.SEARCH, context)
    if provider_key is None:
        return await upstream(plan)
    return await cache.execute_search(
        request,
        policy=cache_policy,
        account_id=execution._account_id,
        attribution=attribution,
        provider_key=provider_key,
        upstream=lambda: upstream(plan),
    )


async def run_cached_fetch(
    execution: Any,
    cache: CacheService,
    request: FetchRequest,
    *,
    attribution: ExecutionAttribution,
    context: ProjectContext,
    cache_policy: EffectiveCachePolicy,
    upstream: Callable[[Any], Awaitable[FetchResponse]],
) -> FetchResponse:
    """Execute one fetch through L3 URL cache after verifying live project bindings."""

    provider_key, plan = await _verified_plan(execution, request, UsageOperation.FETCH, context)
    if provider_key is None:
        return await upstream(plan)
    return await cache.execute_fetch(
        request,
        policy=cache_policy,
        account_id=execution._account_id,
        attribution=attribution,
        provider_key=provider_key,
        upstream=lambda: upstream(plan),
    )


__all__ = ["build_execution_cache", "run_cached_fetch", "run_cached_search"]
