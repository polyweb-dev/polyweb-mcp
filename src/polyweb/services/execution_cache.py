"""Execution-service cache seam: typed pre-admission search and fetch caching."""

from __future__ import annotations

import logging
import math
import sqlite3
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, runtime_checkable
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from polyweb.adapters._scrapecreators_fetch_dispatch import override_scrapecreators_cache_max_age
from polyweb.configuration import database as db_config
from polyweb.configuration.config import Settings, get_settings
from polyweb.infrastructure.secrets import AsyncSecretStore
from polyweb.models import contracts as ct
from polyweb.models.cache import CacheMode, EffectiveCachePolicy
from polyweb.models.execution_failures import ExecutionRequestInvalid
from polyweb.models.model_registry import MODELS_NAMESPACE
from polyweb.models.observability import ExecutionAttribution
from polyweb.models.projects import ProjectContext
from polyweb.models.settings import SETTINGS_NAMESPACE
from polyweb.persistence.cache.sqlite_store import SQLiteCacheStore
from polyweb.persistence.settings import SystemSettingsRepository
from polyweb.persistence.transactions import begin_read_snapshot
from polyweb.services import execution_legs as legs
from polyweb.services.cache_runtime import CacheOnlyMissError
from polyweb.services.cache_semantic import SemanticCacheEngine
from polyweb.services.cache_service import CacheService
from polyweb.services.cache_telemetry import CacheTelemetryBatcher, UsageBatchSink
from polyweb.services.settings import project_cache_policy_from_stored

if TYPE_CHECKING:
    from polyweb.models.provider_limits import AuthMode, CRDPriceProfile, LimitOperation
    from polyweb.services.provider_limits import ProviderLimitsService

type SearchUpstream = Callable[[legs.ExecutionPlan | None], Awaitable[ct.SearchResponse]]
type FetchUpstream = Callable[[legs.ExecutionPlan | None], Awaitable[ct.FetchResponse]]

logger = logging.getLogger(__name__)


@runtime_checkable
class CacheRepository(UsageBatchSink, Protocol):
    """Typed repository seam needed to open, flush usage to, and sweep the cache."""

    @property
    def database_path(self) -> Path | str | None: ...

    def session(self) -> AbstractAsyncContextManager[AsyncSession]: ...


@runtime_checkable
class ExecutionCacheHost(legs.LegUsabilityResolver, Protocol):
    """Typed host contract implemented by ``ExecutionService`` for cached dispatch."""

    @property
    def account_id(self) -> UUID: ...

    async def plan_execution(
        self,
        request: ct.SearchRequest | ct.FetchRequest,
        operation: ct.UsageOperation,
        context: ProjectContext,
        *,
        prefetch_all: bool = False,
    ) -> legs.ExecutionPlan: ...


def _repository_cache_path(
    repository: CacheRepository,
    *,
    explicit_cache_database: str | None,
    use_env_fallback: bool,
) -> Path | None:
    try:
        primary = repository.database_path
    except (AttributeError, TypeError, ValueError):
        return None
    if primary is None:
        return None
    if not use_env_fallback and explicit_cache_database is None:
        resolved = db_config.normalize_real_database_path(primary)
        return None if resolved is None else resolved.with_name(f"{resolved.stem}-cache.db")
    return db_config.resolve_cache_database_path(
        primary, explicit_cache_database=explicit_cache_database
    )


def _validate_cache_build(
    repository: CacheRepository, sweep_interval_seconds: float | None
) -> float:
    if not isinstance(repository, UsageBatchSink):
        raise TypeError("usage_sink must implement UsageBatchSink")
    if sweep_interval_seconds is None:
        return float(EffectiveCachePolicy().cleanup_interval_seconds)
    iv = sweep_interval_seconds
    if isinstance(iv, bool) or not isinstance(iv, (int, float)):
        raise TypeError("sweep_interval_seconds must be a non-negative finite number")
    if not math.isfinite(interval := float(iv)) or interval < 0.0:
        raise ValueError("sweep_interval_seconds must be a non-negative finite number")
    return interval


async def _resolve_sweep_policy(
    repository: CacheRepository, runtime_settings: Settings
) -> EffectiveCachePolicy:
    async with repository.session() as session:
        await begin_read_snapshot(session)
        sys_repo = SystemSettingsRepository(session)
        system_stored = await sys_repo.get(SETTINGS_NAMESPACE)
        system_models = await sys_repo.get(MODELS_NAMESPACE)
    return project_cache_policy_from_stored(
        None,
        system_stored,
        runtime_settings=runtime_settings,
        system_models_stored=system_models,
    )


def build_execution_cache(
    repository: CacheRepository | None,
    *,
    secret_store: AsyncSecretStore | None = None,
    settings: Settings | None = None,
    sweep_interval_seconds: float | None = None,
    limits_provider: Callable[[], ProviderLimitsService | None] | None = None,
) -> CacheService | None:
    """Open a sibling ``polyweb-cache.db`` ``CacheService``, failing open without CWD fallback."""
    if repository is None:
        return None
    cfg = get_settings() if settings is None else settings
    if not cfg.cache_enabled:
        return None
    cache_path = _repository_cache_path(
        repository, explicit_cache_database=cfg.cache_db, use_env_fallback=settings is None
    )
    if cache_path is None:
        return None
    interval = _validate_cache_build(repository, sweep_interval_seconds)
    try:
        store = SQLiteCacheStore(cache_path)
    except (OSError, sqlite3.Error, ValueError) as exc:
        logger.warning("cache.open.failed_open path=%s error=%s", cache_path, exc)
        return None
    try:
        load_policy = partial(_resolve_sweep_policy, repository, cfg)
        telemetry = CacheTelemetryBatcher(event_sink=store, usage_sink=repository, touch_sink=store)
        semantic = SemanticCacheEngine(
            store,
            secret_store=secret_store,
            policy_loader=load_policy,
            allow_private_endpoints=(
                cfg.allow_private_endpoints or cfg.cache_allow_private_endpoints
            ),
        )

        def _pricing(p: str, o: LimitOperation, m: AuthMode) -> CRDPriceProfile | None:
            lim = limits_provider() if limits_provider is not None else None
            return lim.pricing_profile(p, o, m) if lim and hasattr(lim, "pricing_profile") else None

        return CacheService(
            store,
            telemetry=telemetry,
            maintenance=store,
            semantic=semantic,
            sweep_interval_seconds=interval,
            sweep_policy=load_policy,
            pricing_profile=_pricing if limits_provider is not None else None,
        )
    except BaseException:
        store.executor.close()
        raise


def _cache_only_miss_error(
    operation: ct.UsageOperation, cache_policy: EffectiveCachePolicy
) -> CacheOnlyMissError:
    op_name = "search" if operation is ct.UsageOperation.SEARCH else "fetch"
    reason = "cache_disabled" if not cache_policy.cache_enabled else "cache_unavailable"
    return CacheOnlyMissError(op_name, reason, cache_mode=CacheMode.CACHED)


type _KeyPrep = Callable[[], Awaitable[str]] | None
type _PlanBox = list[legs.ExecutionPlan | None]


async def _prepare_cache_dispatch(
    host: ExecutionCacheHost,
    cache: CacheService | None,
    request: ct.SearchRequest | ct.FetchRequest,
    operation: ct.UsageOperation,
    context: ProjectContext,
    cache_policy: EffectiveCachePolicy | None,
) -> tuple[CacheService, _KeyPrep, _PlanBox, EffectiveCachePolicy] | None:
    """Verify live usability before cache lookup; ``CacheMode.CACHED`` never falls through."""
    mode = request.cache_mode
    if cache_policy is None:
        if mode is not CacheMode.CACHED:
            return None
        cache_policy = EffectiveCachePolicy(cache_enabled=False)
    state: list[legs.ExecutionPlan | None] = [None]
    if mode is not CacheMode.CACHED:
        if cache is None:
            return None
        if mode is CacheMode.LIVE or not cache_policy.cache_enabled:
            return cache, None, state, cache_policy

    async def prepare() -> str:
        plan_request, is_fanout = legs.normalize_plan_request(request)
        plan = await host.plan_execution(plan_request, operation, context, prefetch_all=is_fanout)
        key = await legs.verify_pre_admission_usability(
            host, plan, plan_request, operation, is_fanout=is_fanout
        )
        state[0] = plan
        return key

    if cache is None:
        await prepare()
        raise _cache_only_miss_error(operation, cache_policy)
    return cache, prepare, state, cache_policy


async def run_cached_search(
    host: ExecutionCacheHost,
    cache: CacheService | None,
    request: ct.SearchRequest,
    *,
    attribution: ExecutionAttribution,
    context: ProjectContext,
    cache_policy: EffectiveCachePolicy | None,
    upstream: SearchUpstream,
    now: datetime | None = None,
) -> ct.SearchResponse:
    """Execute one search through L1/L2 cache after verifying live project bindings."""
    prepared = await _prepare_cache_dispatch(
        host, cache, request, ct.UsageOperation.SEARCH, context, cache_policy
    )
    if prepared is None:
        return await upstream(None)
    active_cache, prepare_key, state, effective_policy = prepared
    return await active_cache.execute_search(
        request,
        policy=effective_policy,
        account_id=host.account_id,
        attribution=attribution,
        provider_key="",
        prepare_provider_key=prepare_key,
        upstream=lambda: upstream(state[0]),
        now=now,
    )


async def run_cached_fetch(
    host: ExecutionCacheHost,
    cache: CacheService | None,
    request: ct.FetchRequest,
    *,
    attribution: ExecutionAttribution,
    context: ProjectContext,
    cache_policy: EffectiveCachePolicy | None,
    upstream: FetchUpstream,
    now: datetime | None = None,
) -> ct.FetchResponse:
    """Execute one fetch through L3 URL cache after verifying live project bindings."""
    if request.url_count != 1:
        raise ExecutionRequestInvalid("this release executes exactly one URL per fetch request")
    prepared = await _prepare_cache_dispatch(
        host, cache, request, ct.UsageOperation.FETCH, context, cache_policy
    )
    if prepared is None:
        with override_scrapecreators_cache_max_age(None):
            return await upstream(None)
    active_cache, prepare_key, state, effective_policy = prepared
    return await active_cache.execute_fetch(
        request,
        policy=effective_policy,
        account_id=host.account_id,
        attribution=attribution,
        provider_key="",
        prepare_provider_key=prepare_key,
        upstream=lambda: upstream(state[0]),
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
