"""Execution-service cache seam: binding-verified pre-admission search & fetch caching.

Keeps :mod:`polyweb.services.execution` focused on routing and capacity while
running tiered caching strictly after AuthN/AuthZ and live project/binding/pool/
credential/adapter usability verification and *before* ``ExecutionAuthority``
queueing or ``LimitRepository`` budget debits.
"""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from polyweb.configuration.config import get_settings
from polyweb.configuration.database import resolve_cache_database_path
from polyweb.infrastructure.secrets import AsyncSecretStore
from polyweb.models.cache import EffectiveCachePolicy
from polyweb.models.contracts import (
    FetchRequest,
    FetchResponse,
    RoutingMode,
    SearchRequest,
    SearchResponse,
    UsageOperation,
)
from polyweb.models.credentials import CredentialOperation
from polyweb.models.execution_failures import ExecutionError
from polyweb.models.observability import ExecutionAttribution
from polyweb.models.projects import ProjectContext, ProjectSettingsDocument
from polyweb.persistence.cache.factory import open_sqlite_cache_bundle
from polyweb.persistence.settings import SystemSettingsRepository
from polyweb.persistence.storage import SQLiteRepository
from polyweb.services.cache_semantic import SemanticCacheEngine
from polyweb.services.cache_service import CacheService
from polyweb.services.settings import _system_document, resolve_cache_policy

logger = logging.getLogger(__name__)


def build_execution_cache(
    repository: SQLiteRepository | None,
    *,
    secret_store: AsyncSecretStore | None = None,
) -> CacheService | None:
    """Create a ``polyweb-cache.db``-backed ``CacheService`` with semantic/SystemOne hook."""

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
    if str(cache_path) == ":memory:":
        return None
    try:
        bundle = open_sqlite_cache_bundle(cache_path)
    except (OSError, sqlite3.Error, ValueError) as exc:
        logger.warning("cache.open.failed_open path=%s error=%s", cache_path, exc)
        return None

    async def _load_system_policy() -> EffectiveCachePolicy:
        async with repository.session() as session:
            stored = await SystemSettingsRepository(session).get("projects")
        system_doc, _ = _system_document(stored)
        return resolve_cache_policy(system=system_doc, project=ProjectSettingsDocument())

    semantic = SemanticCacheEngine(
        bundle,
        secret_store=secret_store,
        policy_loader=_load_system_policy,
    )
    return CacheService(bundle, repository=repository, semantic_engine=semantic)


async def _candidate_is_usable(
    execution: Any,
    *,
    live: ProjectContext,
    project_cap: int | None,
    candidate: Any,
    plan_request: SearchRequest | FetchRequest,
    operation: UsageOperation,
) -> bool:
    """Confirm pool ACTIVE + constraints_valid, secret/OAuth liveness, and adapter support."""

    cred_op = CredentialOperation(operation.value)
    leg = None
    try:
        leg = await execution._resolve_leg(
            live,
            candidate.binding,
            cred_op,
            project_max_concurrency=project_cap,
            expected_generation=candidate.credential_generation,
            prefetched_leg=getattr(candidate, "prefetched_leg", None),
        )
        if leg is None:
            return False
        return bool(execution._leg_allows(leg, plan_request, operation))
    finally:
        if leg is not None:
            leg.lease.release()


async def _usable_provider_key(
    execution: Any,
    *,
    eligible: list[Any],
    live: ProjectContext,
    project_cap: int | None,
    plan_request: SearchRequest | FetchRequest,
    operation: UsageOperation,
    is_fanout: bool,
) -> str | None:
    if is_fanout:
        usable_providers = [
            str(candidate.provider)
            for candidate in eligible
            if await _candidate_is_usable(
                execution,
                live=live,
                project_cap=project_cap,
                candidate=candidate,
                plan_request=plan_request,
                operation=operation,
            )
        ]
        if not usable_providers:
            return None
        return f"fanout:{','.join(sorted(set(usable_providers)))}"

    for candidate in eligible:
        if await _candidate_is_usable(
            execution,
            live=live,
            project_cap=project_cap,
            candidate=candidate,
            plan_request=plan_request,
            operation=operation,
        ):
            return str(candidate.provider)
    return None


async def _verified_plan(
    execution: Any,
    request: SearchRequest | FetchRequest,
    operation: UsageOperation,
    context: ProjectContext,
) -> tuple[str | None, Any]:
    """Verify live authorization + usable, enabled bindings once and return ``(key, plan)``.

    Returns ``(None, plan)`` whenever no qualifying bound provider is currently
    usable (active pool, valid constraints, live secret/OAuth, matching pinned
    ``binding_id``, and adapter operation support), so the caller falls straight
    through to ``ExecutionService``'s canonical error path.
    """

    is_fanout = isinstance(request, SearchRequest) and (
        request.fanout or request.routing.mode is RoutingMode.FANOUT
    )
    plan_request: SearchRequest | FetchRequest = request
    if is_fanout and request.routing.mode is not RoutingMode.FANOUT:
        plan_request = request.model_copy(
            update={"routing": request.routing.model_copy(update={"mode": RoutingMode.FANOUT})}
        )

    if execution._can_fast_read_plan():
        plan = await execution._ranked_candidates_fast(
            context, plan_request, operation, prefetch_all=is_fanout
        )
        _policy, live, project_cap, candidates = plan
    else:
        from polyweb.services.provider_runtime import routing_policy

        policy = await routing_policy(execution._repository)
        live, project_cap, candidates = await execution._ranked_candidates(
            context, plan_request, operation, policy
        )
        plan = (policy, live, project_cap, candidates)

    eligible = [candidate for candidate in candidates if candidate.config.allows(operation)]
    pinned_binding = plan_request.routing.binding_id
    if pinned_binding is not None:
        eligible = [candidate for candidate in eligible if candidate.binding.id == pinned_binding]
    if not eligible:
        return None, plan

    try:
        provider_key = await _usable_provider_key(
            execution,
            eligible=eligible,
            live=live,
            project_cap=project_cap,
            plan_request=plan_request,
            operation=operation,
            is_fanout=is_fanout,
        )
    except ExecutionError:
        return None, plan
    return provider_key, plan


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
