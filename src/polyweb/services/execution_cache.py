"""Execution-service cache seam: typed pre-admission search and fetch caching."""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from datetime import datetime
from pathlib import Path
from typing import Protocol, runtime_checkable
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from polyweb.configuration.config import Settings, get_settings
from polyweb.configuration.database import resolve_cache_database_path
from polyweb.models.cache import CacheMode, EffectiveCachePolicy
from polyweb.models.contracts import (
    FetchRequest,
    FetchResponse,
    SearchRequest,
    SearchResponse,
    UsageOperation,
)
from polyweb.models.observability import ExecutionAttribution
from polyweb.models.projects import ProjectContext
from polyweb.models.settings import SETTINGS_NAMESPACE
from polyweb.persistence.cache.sqlite_store import SQLiteCacheStore
from polyweb.persistence.settings import SystemSettingsRepository
from polyweb.persistence.transactions import begin_read_snapshot
from polyweb.services.cache_runtime import CacheOnlyMissError
from polyweb.services.cache_service import CacheService
from polyweb.services.cache_telemetry import CacheTelemetryBatcher, UsageBatchSink
from polyweb.services.execution_legs import (
    ExecutionPlan,
    LegUsabilityResolver,
    normalize_plan_request,
    verify_pre_admission_usability,
)
from polyweb.services.settings import project_cache_policy_from_stored

type SearchUpstream = Callable[[ExecutionPlan | None], Awaitable[SearchResponse]]
type FetchUpstream = Callable[[ExecutionPlan | None], Awaitable[FetchResponse]]

logger = logging.getLogger(__name__)


@runtime_checkable
class CacheRepository(UsageBatchSink, Protocol):
    """Typed repository seam needed to open, flush usage to, and sweep the cache."""

    @property
    def database_path(self) -> Path | str | None: ...

    def session(self) -> AbstractAsyncContextManager[AsyncSession]: ...


@runtime_checkable
class ExecutionCacheHost(LegUsabilityResolver, Protocol):
    """Typed host contract implemented by ``ExecutionService`` for cached dispatch."""

    @property
    def account_id(self) -> UUID: ...

    async def plan_execution(
        self,
        request: SearchRequest | FetchRequest,
        operation: UsageOperation,
        context: ProjectContext,
        *,
        prefetch_all: bool = False,
    ) -> ExecutionPlan: ...


def _repository_cache_path(
    repository: CacheRepository, *, explicit_cache_database: str | None
) -> Path | None:
    try:
        primary = repository.database_path
    except (AttributeError, TypeError, ValueError):
        return None
    if primary is None:
        return None
    return resolve_cache_database_path(primary, explicit_cache_database=explicit_cache_database)


async def _resolve_sweep_policy(
    repository: CacheRepository, runtime_settings: Settings
) -> EffectiveCachePolicy:
    async with repository.session() as session:
        await begin_read_snapshot(session)
        system_stored = await SystemSettingsRepository(session).get(SETTINGS_NAMESPACE)
    return project_cache_policy_from_stored(None, system_stored, runtime_settings=runtime_settings)


def build_execution_cache(
    repository: CacheRepository | None,
    *,
    settings: Settings | None = None,
    sweep_interval_seconds: float | None = None,
) -> CacheService | None:
    """Open a sibling ``polyweb-cache.db`` ``CacheService``, failing open without CWD fallback."""
    if repository is None:
        return None
    cfg = get_settings() if settings is None else settings
    if not cfg.cache_enabled:
        return None
    cache_path = _repository_cache_path(repository, explicit_cache_database=cfg.cache_db)
    if cache_path is None:
        return None
    try:
        store = SQLiteCacheStore(cache_path)
    except (OSError, sqlite3.Error, ValueError) as exc:
        logger.warning("cache.open.failed_open path=%s error=%s", cache_path, exc)
        return None
    telemetry = CacheTelemetryBatcher(event_sink=store, usage_sink=repository, touch_sink=store)
    interval = (
        float(EffectiveCachePolicy().cleanup_interval_seconds)
        if sweep_interval_seconds is None
        else sweep_interval_seconds
    )
    return CacheService(
        store,
        telemetry=telemetry,
        maintenance=store,
        sweep_interval_seconds=interval,
        sweep_policy=lambda: _resolve_sweep_policy(repository, cfg),
    )


def _cache_only_miss_error(
    operation: UsageOperation, cache_policy: EffectiveCachePolicy
) -> CacheOnlyMissError:
    op_name = "search" if operation is UsageOperation.SEARCH else "fetch"
    reason = "cache_disabled" if not cache_policy.cache_enabled else "cache_unavailable"
    return CacheOnlyMissError(op_name, reason, cache_mode=CacheMode.CACHED)


async def _prepare_cache_dispatch(
    host: ExecutionCacheHost,
    cache: CacheService | None,
    request: SearchRequest | FetchRequest,
    operation: UsageOperation,
    context: ProjectContext,
    cache_policy: EffectiveCachePolicy,
) -> tuple[CacheService, str, ExecutionPlan | None] | None:
    """Verify live usability before cache lookup; ``CacheMode.CACHED`` never falls through."""
    mode = request.cache_mode
    if mode is not CacheMode.CACHED:
        if cache is None:
            return None
        if mode is CacheMode.LIVE or not cache_policy.cache_enabled:
            return cache, "", None
    plan_request, is_fanout = normalize_plan_request(request)
    plan = await host.plan_execution(plan_request, operation, context, prefetch_all=is_fanout)
    provider_key = await verify_pre_admission_usability(
        host, plan, plan_request, operation, is_fanout=is_fanout
    )
    if cache is None:
        raise _cache_only_miss_error(operation, cache_policy)
    return cache, provider_key, plan


async def run_cached_search(
    host: ExecutionCacheHost,
    cache: CacheService | None,
    request: SearchRequest,
    *,
    attribution: ExecutionAttribution,
    context: ProjectContext,
    cache_policy: EffectiveCachePolicy,
    upstream: SearchUpstream,
    now: datetime | None = None,
) -> SearchResponse:
    """Execute one search through L1/L2 cache after verifying live project bindings."""
    prepared = await _prepare_cache_dispatch(
        host, cache, request, UsageOperation.SEARCH, context, cache_policy
    )
    if prepared is None:
        return await upstream(None)
    active_cache, provider_key, plan = prepared
    return await active_cache.execute_search(
        request,
        policy=cache_policy,
        account_id=host.account_id,
        attribution=attribution,
        provider_key=provider_key,
        upstream=lambda: upstream(plan),
        now=now,
    )


async def run_cached_fetch(
    host: ExecutionCacheHost,
    cache: CacheService | None,
    request: FetchRequest,
    *,
    attribution: ExecutionAttribution,
    context: ProjectContext,
    cache_policy: EffectiveCachePolicy,
    upstream: FetchUpstream,
    now: datetime | None = None,
) -> FetchResponse:
    """Execute one fetch through L3 URL cache after verifying live project bindings."""
    prepared = await _prepare_cache_dispatch(
        host, cache, request, UsageOperation.FETCH, context, cache_policy
    )
    if prepared is None:
        return await upstream(None)
    active_cache, provider_key, plan = prepared
    return await active_cache.execute_fetch(
        request,
        policy=cache_policy,
        account_id=host.account_id,
        attribution=attribution,
        provider_key=provider_key,
        upstream=lambda: upstream(plan),
        now=now,
    )


__all__ = [
    "CacheRepository",
    "ExecutionCacheHost",
    "FetchUpstream",
    "SearchUpstream",
    "build_execution_cache",
    "run_cached_fetch",
    "run_cached_search",
]
