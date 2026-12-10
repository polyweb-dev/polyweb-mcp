"""Transport-independent project execution (TASK-000042).

One service executes every provider search and fetch for the REST API and the
MCP server: it resolves the project's enabled bindings to usable credentials
(private or explicitly granted system ones), builds per-credential adapters,
plans pin/fallback/fanout exactly as the pre-binding routing contract did, and
reserves strict pool/project capacity plus the provider rails before any
vendor call. Attribution (verified project, actor, binding, credential, pool)
stamps every usage row, health observation, quota snapshot, admission, rate
attempt, and trace span on the way.

Fail-closed rules: a missing enabled binding, an unusable credential, an
unknown provider adapter factory, an unreadable pool, a capacity-store
failure, or a terminal reservation replay rejects the execution before any
provider I/O; a project with no bindings never falls back to a global key.
The service never imports a transport module, so every projection (HTTP
statuses, MCP tool errors) stays with the caller.

The service reads ``upstream_quota_pools.constraints`` as the documented JSON
list of canonical ``RateConstraint`` entries (``rolling_window``,
``window_seconds``, ``limit``), or explicit operation/unit rate entries shaped
``{"kind": "rate", "algorithm": "trailing_window", "window": <"1s"|"1m"|"1h"|"1d"|seconds>,
"limit": <number>, "unit": "requests"|"urls", "operations": ["search", ...]?}``.
An optional ``operations`` list scopes an entry to independent operation
allowances; an entry without it is one shared allowance. Any unreadable or
unknown shape is refused instead of silently dropping a ceiling. One atomic
admission covers the native funds/rate obligation and the strict pool/project
windows with one attempt identity, so the capacity tables carry project,
credential, binding, pool, request, and the verified actor on every row.
"""

from __future__ import annotations

import asyncio
import logging
import random
import sqlite3
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import suppress
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, ClassVar, cast
from uuid import UUID, uuid4

from sqlalchemy.exc import OperationalError

from polyweb.adapters.base import ProviderAdapter
from polyweb.adapters.registry import adapter_factory
from polyweb.configuration.config import get_settings
from polyweb.configuration.provider_config import ProviderConfig, ProviderConfigError
from polyweb.configuration.provider_limits import provider_limit_defaults
from polyweb.infrastructure.encrypted_store import EncryptedDbSecretStore
from polyweb.infrastructure.http import create_async_client
from polyweb.infrastructure.observability import (
    NO_OP_OBSERVABILITY,
    ObservabilityRuntime,
    SpanKindName,
    current_observability,
)
from polyweb.infrastructure.resilience import (
    ProviderOperationError,
    RetryBudget,
    consume_retry_budget,
    reset_retry_budget,
    set_retry_budget,
)
from polyweb.infrastructure.secrets import ProviderName
from polyweb.infrastructure.trace_payloads import (
    _annotate_root,
    _annotate_root_error,
    _operation_name,
    _request_attributes,
)
from polyweb.models.cache import EffectiveCachePolicy
from polyweb.models.contracts import (
    AGGREGATED_PROVIDER,
    FallbackPolicy,
    FetchRequest,
    FetchResponse,
    HealthStatus,
    ProviderHealth,
    QuotaSnapshot,
    RoutingConfigResponse,
    RoutingMode,
    SearchRequest,
    SearchResponse,
    UsageEvent,
    UsageOperation,
    UsageStatus,
    is_soft_quota_zero,
)
from polyweb.models.credentials import CredentialOperation
from polyweb.models.execution_failures import (
    ExecutionAllFailed,
    ExecutionAuthorityUnavailable,
    ExecutionBindingMissing,
    ExecutionError,
    ExecutionNotPermitted,
    ExecutionQueueExpired,
    ExecutionRequestInvalid,
    ExecutionStorageUnavailable,
)
from polyweb.models.observability import (
    TRACE_EVENT_PROVIDER_REQUEST,
    TRACE_EVENT_PROVIDER_RESPONSE,
    AttemptBinding,
    ExecutionAttribution,
    TraceAttribute,
    TraceOperation,
    TraceSpanName,
)
from polyweb.models.project_routing import RoutingOperation
from polyweb.models.projects import (
    DEFAULT_INSTALLATION_ACCOUNT_ID,
    ApiKeyStatus,
    CredentialInstanceRead,
    ProjectApiKeyPrincipal,
    ProjectContext,
    ProjectRolloutState,
    ProjectStatus,
)
from polyweb.models.provider_limits import (
    DEFAULT_ATTEMPT_LEASE_SECONDS,
    AuthMode,
    LimitCallContext,
    LimitDeniedError,
    LimitStoreUnavailable,
    ProviderObservationScope,
    SyncResult,
    VaultKeyUsage,
    local_funds_denial,
)
from polyweb.models.schema_enums import PoolStatus
from polyweb.persistence.api_keys import ProjectApiKeyRepository
from polyweb.persistence.bindings import ProjectBindingRepository, StoredBinding
from polyweb.persistence.credentials import CredentialRepository, UsagePollingCredential
from polyweb.persistence.fast_capacity import UsageWriteSpec, _insert_usage_savepoint_sync
from polyweb.persistence.fast_reads import (
    FastLegSnapshot,
    read_execution_plan_sync,
    read_leg_snapshot_sync,
)
from polyweb.persistence.limit_repository import (
    StrictAttemptSpec,
    StrictWindowSpec,
)
from polyweb.persistence.pools import (
    PoolAllocationRepository,
    UpstreamPoolRepository,
)
from polyweb.persistence.projects import ProjectRepository
from polyweb.persistence.sqlite_fast import is_unpatched_method
from polyweb.persistence.storage import SQLiteRepository
from polyweb.persistence.transactions import begin_read_snapshot
from polyweb.services.aggregation import reciprocal_rank_fusion
from polyweb.services.api_keys import api_key_status, principal_for
from polyweb.services.authorization import ScopedAuthorizationService
from polyweb.services.cache_service import CacheService
from polyweb.services.credentials import (
    CredentialService,
    CredentialStorageUnavailable,
    ResolvedCredential,
)
from polyweb.services.execution_authority import (
    DEFAULT_MAX_CONCURRENCY,
    AdmissionReservation,
    DispatchGrant,
    ExecutionAuthority,
    QueuePolicy,
)
from polyweb.services.execution_cache import run_cached_fetch, run_cached_search
from polyweb.services.execution_capacity import (
    _allocation_scope,
    _attempt_id,
    _AttemptCapacity,
    _BudgetReservation,
    _check_allocation_scope,
    _GrantedReservation,
    _noop_settle,
    _pool_rate_windows,
    _PoolPlacement,
    _release_capacity,
    can_fast_dispatch,
    try_fast_dispatch,
)
from polyweb.services.execution_capacity import _AllocationScope as _AllocationScope
from polyweb.services.execution_legs import (
    _ADMISSION_GATE,
    _DEFAULT_ADAPTER_CACHE_SIZE,
    _RETRY_NOT_BEFORE,
    CredentialAdapterCache,
    _acquire_admission_lock,
    _AdapterLease,
    _AdmissionGate,
    _annotate_attempt_identity,
    _annotate_results,
    _Candidate,
    _combined_sync_result,
    _config_fingerprint,
    _escapes_fanout,
    _execute_action,
    _failover_leg,
    _fanout_outcomes,
    _fanout_waterfall,
    _fast_usable_bindings,
    _filter_pinned_binding,
    _filter_required_providers,
    _handled_outcome,
    _is_active_pool,
    _Leg,
    _LegChain,
    _limit_operation,
    _material_from_fast_leg,
    _no_candidates_error,
    _no_eligible_provider,
    _operation_code,
    _placement_from_fast_leg,
    _provider_request_event_for_span,
    _provider_response_event_for_span,
    _release_admission_reservation,
    _release_legs,
    _require_live_binding,
    _sync_skipped,
    _terminal_out_of_credits,
    _validate_fast_leg_context,
)
from polyweb.services.execution_legs import (
    _provider_response_event as _provider_response_event,
)
from polyweb.services.execution_scope import execution_attribution
from polyweb.services.limits_sync import LimitSyncService
from polyweb.services.monitoring import (
    ProviderTiming,
    _adapter_auth_mode,
    add_queue_wait,
    is_quota_refresh_due,
    normalize_degenerate_quota,
    tracked_call,
)
from polyweb.services.parallel_oauth_adapter import ParallelOAuthAdapter
from polyweb.services.pool_budget import (
    price_micros,
    request_price,
    reserve_with_window,
)
from polyweb.services.pool_budget import release as release_pool_budget
from polyweb.services.project_routing import (
    NAMESPACE as _ORDER_NAMESPACE,
)
from polyweb.services.project_routing import (
    effective_order,
    effective_order_from_snapshot,
)
from polyweb.services.projects import ProjectStorageUnavailable
from polyweb.services.provider_runtime import (
    build_adapter_with_secret,
    effective_config_for_name,
    effective_config_from_raw,
    effective_config_from_raw_with_stamp,
    prepare_adapter_quota,
    routing_policy,
    routing_policy_from_raw,
    schedule_quota_refresh,
)

logger = logging.getLogger(__name__)
_DEFAULT_EFFECTIVE_CONFIG_FOR_NAME = effective_config_for_name


class ExecutionService:
    """The one execution path shared by REST and MCP."""

    def __init__(
        self,
        *,
        repository: SQLiteRepository,
        secret_store: EncryptedDbSecretStore,
        client: Any = None,
        limits: Any = None,
        account_id: UUID = DEFAULT_INSTALLATION_ACCOUNT_ID,
        observability: ObservabilityRuntime = NO_OP_OBSERVABILITY,
        max_cache_adapters: int = _DEFAULT_ADAPTER_CACHE_SIZE,
        rollout_state: ProjectRolloutState | None = None,
        authority: ExecutionAuthority | None = None,
        host_authority: bool = True,
        retry_backoff: Callable[[], float] | None = None,
        retry_sleep: Callable[[float], Awaitable[None]] | None = None,
        cache: CacheService | None = None,
    ) -> None:
        self._repository = repository
        self._secret_store = secret_store
        self._limits = limits
        self._account_id = account_id
        # One authority per database. A standalone transport that must forward
        # instead of hosting passes ``host_authority=False``; a borrowed pool
        # then fails closed rather than starting a second fair queue.
        self._authority = (
            authority
            if authority is not None
            else ExecutionAuthority(
                repository,
                limits=limits,
                default_max_wait_ms=get_settings().execution_queue_max_wait_ms,
                default_max_requests=get_settings().execution_queue_max_requests,
                default_max_bytes=get_settings().execution_queue_max_bytes,
                default_max_concurrency=get_settings().execution_queue_max_concurrency,
                default_project_max_concurrency=(get_settings().execution_project_max_concurrency),
                lease_seconds=get_settings().execution_authority_lease_seconds,
                recovery_seconds=get_settings().execution_authority_recovery_seconds,
            )
            if host_authority
            else None
        )
        self._retry_backoff = retry_backoff or (lambda: random.uniform(0.01, 0.05))
        self._retry_sleep = retry_sleep or asyncio.sleep
        # The credential seam enforces the configured projects rollout gate on
        # every resolution; an unknown rollout state fails execution closed.
        self._credentials = CredentialService(
            repository,
            secret_store,
            account_id=account_id,
            rollout_state=(
                rollout_state
                if rollout_state is not None
                else get_settings().projects_rollout_state
            ),
        )
        self._authorization = ScopedAuthorizationService(repository, account_id=account_id)
        self._adapter_cache = CredentialAdapterCache(max_entries=max_cache_adapters)
        self._client = client
        self._admission_locks: dict[UUID, asyncio.Lock] = {}
        self._quota_tasks: set[asyncio.Task[Any]] = set()
        self._quota_inflight: set[tuple[UUID, int]] = set()
        self._owns_client = client is None
        self._cache = cache
        self._closed = False
        # The observability argument exists for compositions that pre-build a
        # runtime; every span call resolves the active runtime per request, so
        # a root span bound to a request is never replaced.
        del observability

    # ------------------------------------------------------------ lifecycle

    async def aclose(self) -> None:
        """Close cached credential adapters and any owned HTTP client."""

        self._closed = True
        tasks = list(self._quota_tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        # Drain in-flight cache singleflight/background tasks BEFORE closing
        # authority, adapters, and HTTP client so cancelled upstream dispatches
        # can complete shielded capacity release cleanly.
        cache = self._cache
        self._cache = None
        if cache is not None:
            with suppress(Exception):
                await cache.aclose()
        authority = self._authority
        self._authority = None
        if authority is not None:
            await authority.aclose()
        await self._adapter_cache.aclose()
        client = self._client
        self._client = None
        if self._owns_client and client is not None:
            with suppress(Exception):
                await client.aclose()

    @property
    def cache(self) -> CacheService | None:
        """Tiered search/fetch cache service, if attached."""

        return self._cache

    @property
    def credentials(self) -> CredentialService:
        """Trusted credential resolution owned by this service."""

        return self._credentials

    @property
    def repository(self) -> SQLiteRepository:
        """The operational repository the service resolves scope and capacity on."""

        return self._repository

    @property
    def limits(self) -> Any:
        """The provider-rails limit service (may be unset in a lean composition)."""

        return self._limits

    def set_limits(self, limits: Any) -> None:
        """Attach the rails after a generation that starts them lazily."""

        self._limits = limits

    def retire_credential_adapters(self, credential_ids: set[UUID]) -> None:
        """Drop the cached adapters of these keys; the next lease rebuilds and restores them."""

        self._adapter_cache.retire_credentials(credential_ids)

    async def sync_system_limits(self, provider: str, now: datetime) -> SyncResult:
        """Refresh one provider's native usage through active vault credentials.

        Each credential syncs under its own observation scope with the cached
        adapter its executions lease, so local ledgers and vendor-header
        counters carry over. The installation-wide card projects those scoped
        observations. ``no_credential`` names a provider without an active
        vault credential whose secret material loads.
        """

        if self._closed or self._limits is None:
            return _sync_skipped(provider, now, "no_limit_service")
        try:
            credentials = await self._credentials.system_materials(provider)
        except (CredentialStorageUnavailable, ProjectStorageUnavailable):
            return _sync_skipped(provider, now, "credential_store_unavailable")
        if not credentials:
            return _sync_skipped(provider, now, "no_credential")
        results = [await self._sync_credential_limits(item, now) for item in credentials]
        return _combined_sync_result(results)

    async def _sync_credential_limits(
        self, credential: ResolvedCredential, now: datetime
    ) -> SyncResult:
        """Run one scoped usage sync with the credential's leased adapter."""

        try:
            config = await effective_config_for_name(
                self._repository, credential.provider_type, strict=True
            )
            lease = await self._lease_adapter(credential, config)
        except Exception:
            logger.warning("limit sync could not build a credential adapter")
            return SyncResult(
                provider=credential.provider_type,
                status="failed",
                observed_at=now,
                error_code="adapter_unavailable",
            )
        try:
            adapter = lease.adapter
            scope = ProviderObservationScope(
                credential_id=credential.credential_id,
                upstream_pool_id=await self._observation_upstream_pool(credential.credential_id),
                credential_generation=credential.generation,
            )
            sync = LimitSyncService(
                self._repository.limits,
                self._limits,
                lambda: [adapter],
                scope=scope,
                quota_repository=self._repository,
            )
            return await sync.sync_provider(credential.provider_type, now)
        finally:
            lease.release()

    async def sync_vault_key_limits(
        self, provider: str, credential_id: UUID, now: datetime
    ) -> SyncResult:
        """Poll one previously authorized vault key without changing it."""

        if self._closed or self._limits is None:
            return _sync_skipped(provider, now, "no_limit_service")
        try:
            credentials = await self._credentials.system_materials(
                provider, credential_id=credential_id
            )
        except (CredentialStorageUnavailable, ProjectStorageUnavailable):
            return _sync_skipped(provider, now, "credential_store_unavailable")
        if not credentials:
            return _sync_skipped(provider, now, "no_credential")
        return await self._sync_credential_limits(credentials[0], now)

    async def _vault_usage_credentials(self, provider: str) -> list[UsagePollingCredential]:
        async with self._repository.session() as session:
            return await CredentialRepository(session).list_vault_credentials_for_usage_polling(
                account_id=self._account_id, provider=provider
            )

    async def vault_key_usage_owner(self, provider: str, credential_id: UUID) -> UUID | None:
        """Return an active key's owner for quota-refresh authorization."""

        return next(
            (
                item.owner_user_id
                for item in await self._vault_usage_credentials(provider)
                if item.credential.id == credential_id
            ),
            None,
        )

    async def vault_key_usage(self, provider: str, owner_id: UUID) -> list[VaultKeyUsage]:
        """Return sanitized observations for the owner's keys."""

        credentials = [
            item
            for item in await self._vault_usage_credentials(provider)
            if item.owner_user_id == owner_id
        ]
        base = self._limits.observation_pool_id(provider, AuthMode.KEYED)
        results = []
        for item in credentials:
            credential = item.credential
            scope = ProviderObservationScope(
                credential_id=credential.id,
                upstream_pool_id=await self._observation_upstream_pool(credential.id),
                credential_generation=credential.generation,
            )
            pool = (
                await self._repository.limits.get_pool(scope.native_pool_id(base))
                if base is not None
                else None
            )
            if pool is not None and pool.credential_generation != credential.generation:
                pool = None
            results.append(
                VaultKeyUsage(
                    key_id=credential.id,
                    label=credential.label,
                    balance=pool,
                )
            )
        return results

    async def _observation_upstream_pool(self, credential_id: UUID) -> UUID | None:
        """Return the shared upstream pool a credential's funds belong to, if linked."""

        async with self._repository.session() as session:
            pools = UpstreamPoolRepository(session)
            for operation in (CredentialOperation.SEARCH, CredentialOperation.FETCH):
                link = await pools.pool_for_credential(
                    credential_id=credential_id, operation=operation
                )
                if link is not None:
                    return link.pool_id
        return None

    # -------------------------------------------------------------- public

    async def search(
        self,
        request: SearchRequest,
        *,
        attribution: ExecutionAttribution,
        context: ProjectContext,
        deadline: float | None = None,
        cache_policy: EffectiveCachePolicy | None = None,
    ) -> SearchResponse:
        """Execute one search request inside the verified ``context``.

        ``deadline`` is one monotonic end-to-end instant shared by queue wait,
        every retry, and every fallback leg of this logical request.
        """

        deadline = self._logical_deadline(deadline)
        budget_token = set_retry_budget(RetryBudget(1))

        async def run(precomputed_plan: Any = None) -> SearchResponse:
            observability = current_observability()
            with observability.span(TraceSpanName.BACKEND, attributes=_request_attributes(request)):
                if request.fanout or request.routing.mode is RoutingMode.FANOUT:
                    return await self._fanout_search(
                        request,
                        attribution=attribution,
                        context=context,
                        deadline=deadline,
                        precomputed_plan=precomputed_plan,
                    )
                return cast(
                    SearchResponse,
                    await self._single(
                        request,
                        UsageOperation.SEARCH,
                        attribution=attribution,
                        context=context,
                        deadline=deadline,
                        precomputed_plan=precomputed_plan,
                    ),
                )

        async def admitted_upstream(precomputed_plan: Any = None) -> SearchResponse:
            return await self._admitted(
                context.project_id,
                lambda: run(precomputed_plan),
                deadline=deadline,
                payload_bytes=len(request.model_dump_json().encode("utf-8")),
            )

        try:
            if self._cache is not None and cache_policy is not None:
                return await run_cached_search(
                    self,
                    self._cache,
                    request,
                    attribution=attribution,
                    context=context,
                    cache_policy=cache_policy,
                    upstream=admitted_upstream,
                )
            return await admitted_upstream()
        finally:
            reset_retry_budget(budget_token)

    async def fetch(
        self,
        request: FetchRequest,
        *,
        attribution: ExecutionAttribution,
        context: ProjectContext,
        deadline: float | None = None,
        cache_policy: EffectiveCachePolicy | None = None,
    ) -> FetchResponse:
        """Execute one fetch request inside the verified ``context``."""

        if request.url_count != 1:
            raise ExecutionRequestInvalid("this release executes exactly one URL per fetch request")
        deadline = self._logical_deadline(deadline)
        budget_token = set_retry_budget(RetryBudget(1))

        async def run(precomputed_plan: Any = None) -> FetchResponse:
            observability = current_observability()
            with observability.span(TraceSpanName.BACKEND, attributes=_request_attributes(request)):
                return cast(
                    FetchResponse,
                    await self._single(
                        request,
                        UsageOperation.FETCH,
                        attribution=attribution,
                        context=context,
                        deadline=deadline,
                        precomputed_plan=precomputed_plan,
                    ),
                )

        async def admitted_upstream(precomputed_plan: Any = None) -> FetchResponse:
            return await self._admitted(
                context.project_id,
                lambda: run(precomputed_plan),
                deadline=deadline,
                payload_bytes=len(request.model_dump_json().encode("utf-8")),
            )

        try:
            if self._cache is not None and cache_policy is not None:
                return await run_cached_fetch(
                    self,
                    self._cache,
                    request,
                    attribution=attribution,
                    context=context,
                    cache_policy=cache_policy,
                    upstream=admitted_upstream,
                )
            return await admitted_upstream()
        finally:
            reset_retry_budget(budget_token)

    async def _admitted[ResultT](
        self,
        project_id: UUID,
        operation: Callable[[], Awaitable[ResultT]],
        *,
        deadline: float,
        payload_bytes: int,
    ) -> ResultT:
        """Serialize one project's admission through its first queue entry.

        Resolution is slower than enqueueing, so without this gate a later
        request could reach the bounded queue before an earlier one and steal
        its slot. The gate orders admission, not dispatch: it is released the
        moment the first queue entry is appended, and all provider work stays
        concurrent. A genuine admission waiter is counted in the same
        authority-wide count/byte budget as queued work and is bounded by the
        logical request deadline and the configured queue wait; the count
        transfers to the queue entry rather than being released in a gap.
        """

        lock = self._admission_locks.get(project_id)
        if lock is None:
            lock = asyncio.Lock()
            self._admission_locks[project_id] = lock
        reservation = self._reserve_admission_wait(project_id, lock, payload_bytes)
        gate = self._build_admission_gate(lock, reservation, payload_bytes=payload_bytes)
        await _acquire_admission_lock(lock, self._admission_wait_timeout(deadline), reservation)
        token = _ADMISSION_GATE.set(gate)
        try:
            return await operation()
        finally:
            _ADMISSION_GATE.reset(token)
            _release_admission_reservation(reservation)
            gate.release()

    def _reserve_admission_wait(
        self, project_id: UUID, lock: asyncio.Lock, payload_bytes: int
    ) -> AdmissionReservation | None:
        """Reserve authority admission budget when waiting behind a locked project gate."""

        if self._authority is None or not lock.locked():
            return None
        return self._authority.reserve_admission(
            project_id=project_id,
            payload_bytes=payload_bytes,
        )

    def _admission_wait_timeout(self, deadline: float) -> float:
        """Return the bounded wait timeout for acquiring the project admission lock."""

        wait_seconds = (
            self._authority.default_max_wait_seconds
            if self._authority is not None
            else get_settings().execution_queue_max_wait_ms / 1000.0
        )
        remaining = self._remaining_before_deadline(deadline)
        return wait_seconds if remaining is None else max(0.0, min(wait_seconds, remaining))

    def _build_admission_gate(
        self,
        lock: asyncio.Lock,
        reservation: AdmissionReservation | None,
        *,
        payload_bytes: int | None = None,
    ) -> _AdmissionGate:
        """Build the per-attempt admission gate carrying any waiter reservation."""

        started_at = self._authority.now() if self._authority is not None else time.monotonic()
        if reservation is None:
            return _AdmissionGate(lock=lock, started_at=started_at, payload_bytes=payload_bytes)
        return _AdmissionGate(
            lock=lock,
            started_at=started_at,
            on_release=reservation.release,
            admission_key=reservation.key,
            payload_bytes=payload_bytes,
        )

    def _logical_deadline(self, deadline: float | None) -> float:
        """Return one server-bounded deadline for the whole logical request."""

        now = self._authority.now() if self._authority is not None else time.monotonic()
        server = now + max(0.001, get_settings().execution_request_timeout_seconds)
        return server if deadline is None else min(deadline, server)

    def _remaining_before_deadline(self, deadline: float | None) -> float | None:
        """Return remaining seconds until ``deadline``, or ``None`` when absent."""

        if deadline is None:
            return None
        now = self._authority.now() if self._authority is not None else time.monotonic()
        return deadline - now

    # ---------------------------------------------------------- resolution

    @staticmethod
    def _retry_allowed(error: ProviderOperationError) -> bool:
        """Return whether this logical request may retry one provider attempt."""

        return bool(error.error.retryable) and not _terminal_out_of_credits(error)

    @staticmethod
    def _retry_after_seconds(error: ProviderOperationError) -> float | None:
        """Return the provider's declared Retry-After delay, or ``None``."""

        details = error.error.details if isinstance(error.error.details, dict) else {}
        retry_after = details.get("retry_after_seconds")
        if isinstance(retry_after, bool) or not isinstance(retry_after, (int, float)):
            return None
        return max(0.0, float(retry_after))

    def _retry_delay(self, error: ProviderOperationError) -> tuple[float, bool]:
        """Return ``(delay, announced)`` for one retry.

        ``announced`` is true when the vendor supplied Retry-After, so the
        delay is exact and must never be shortened or jittered; otherwise the
        delay is the bounded injectable backoff. A missing header uses real
        time, leaving the virtual queue clock untouched.
        """

        retry_after = self._retry_after_seconds(error)
        if retry_after is not None:
            return retry_after, True
        return max(0.0, self._retry_backoff()), False

    def _deadline_passed(self, deadline: float | None) -> bool:
        remaining = self._remaining_before_deadline(deadline)
        return remaining is not None and remaining <= 0

    async def _defer_retry(self, leg: _Leg, delay: float, announced: bool) -> None:
        """Defer one retry on the queue clock or a bounded real backoff.

        A pooled leg requeues on the authority's injected monotonic clock, so
        the delay is observable to the scheduler. An unpooled leg has no
        scheduler, so an announced Retry-After waits in real time; a missing
        header always uses the bounded injectable backoff and never moves the
        virtual clock.
        """

        if announced and leg.pool is not None and self._authority is not None:
            _RETRY_NOT_BEFORE.set(self._authority.now() + delay)
            return
        await self._retry_sleep(delay)

    @staticmethod
    def _provider_subset(request: SearchRequest | FetchRequest) -> frozenset[str] | None:
        """Return the required provider subset read before any provider config.

        Only REQUIRE (and FANOUT with providers) excludes other providers.
        AUTO/PREFER still inspect every eligible provider, so their malformed
        configuration remains a visible failure instead of a silent reroute.
        """

        preference = request.routing
        if preference.providers and preference.mode in (RoutingMode.REQUIRE, RoutingMode.FANOUT):
            return frozenset(preference.providers)
        return None

    async def _usable_legs(
        self,
        context: ProjectContext,
        operation: CredentialOperation,
        *,
        providers: frozenset[str] | None = None,
    ) -> list[_Leg]:
        """Resolve the enabled bindings of this project to dispatchable legs.

        One session reads the bindings, the usable credential of each, its
        upstream pool link, pool row, and project allocation; secret
        resolution then runs the trusted grant-aware service seam. A binding
        whose credential is unusable, factory unknown, pool missing/disabled,
        or secret unreadable is skipped, never guessed: an empty result fails
        closed and the caller answers a missing binding. ``providers`` is the
        required routing subset: an unrelated provider's configuration and
        adapter are never read or validated for a request that cannot select
        it.
        """

        legs: list[_Leg] = []
        try:
            legs = await self._resolve_legs(context, operation, providers=providers)
        except (CredentialStorageUnavailable, ProjectStorageUnavailable, OperationalError) as error:
            # A failed credential or authorization store (or a rollout state
            # that disables the credential seam) is a store failure:
            # constrained execution cannot proceed, so the transports answer 503.
            raise ExecutionStorageUnavailable("the credential store is unavailable") from error
        return legs

    def _claim_quota_refresh_legs(
        self, legs: Sequence[_Leg]
    ) -> tuple[list[_Leg], list[tuple[UUID, int]]]:
        """Claim quota-capable legs not already refreshing in the background."""

        pending: list[_Leg] = []
        keys: list[tuple[UUID, int]] = []
        for leg in legs:
            if not leg.adapter.capabilities.quota:
                continue
            key = (leg.credential.credential_id, leg.credential.generation)
            if key in self._quota_inflight or not is_quota_refresh_due(
                self._repository, key[0], key[1]
            ):
                continue
            self._quota_inflight.add(key)
            keys.append(key)
            pending.append(leg)
        return pending, keys

    async def _schedule_quotas(self, legs: Sequence[_Leg]) -> None:
        """Keep adapters leased for the entire scoped background refresh."""
        if self._closed:
            return
        pending, keys = self._claim_quota_refresh_legs(legs)
        if not pending:
            return
        leases: list[_AdapterLease] = []
        task: asyncio.Task[Any] | None = None
        try:
            leases = [await self._lease_adapter(leg.credential, leg.config) for leg in pending]
            scopes = {
                id(leg.adapter): ProviderObservationScope(
                    credential_id=leg.credential.credential_id,
                    upstream_pool_id=leg.pool.id if leg.pool is not None else None,
                    credential_generation=leg.credential.generation,
                )
                for leg in pending
            }
            task = schedule_quota_refresh(
                self._repository,
                [leg.adapter for leg in pending],
                scopes=scopes,
                limits=self._limits,
            )
            if task is None:
                return
            self._quota_tasks.add(task)

            def finished(done: asyncio.Task[Any]) -> None:
                self._quota_tasks.discard(done)
                self._quota_inflight.difference_update(keys)
                for lease in leases:
                    lease.release()

            task.add_done_callback(finished)
        finally:
            if task is None:
                self._quota_inflight.difference_update(keys)
                for lease in leases:
                    lease.release()

    async def _resolve_legs(
        self,
        context: ProjectContext,
        operation: CredentialOperation,
        *,
        providers: frozenset[str] | None = None,
    ) -> list[_Leg]:
        """Read one project's enabled bindings and map each onto a leg.

        The live actor authorization runs first, in the same read snapshot as
        the binding rows, so no credential material is resolved for an actor
        whose authority was revoked after the boundary admitted the request.
        """

        legs: list[_Leg] = []
        try:
            async with self._repository.session() as session:
                await begin_read_snapshot(session)
                context = await self._live_context_in_session(session, context, operation)
                bindings = await ProjectBindingRepository(session).list_for_project(
                    project_id=context.project_id
                )
                allocations = await PoolAllocationRepository(session).list_for_project(
                    project_id=context.project_id
                )
            caps = [
                allocation.max_concurrency
                for allocation in allocations
                if allocation.max_concurrency is not None
            ]
            project_cap = min(caps) if caps else None
            for binding in bindings:
                leg = await self._resolve_binding(
                    context,
                    binding,
                    operation,
                    providers=providers,
                    project_max_concurrency=project_cap,
                )
                if leg is not None:
                    legs.append(leg)
        except BaseException:
            _release_legs(legs)
            raise
        return legs

    async def _resolution_context(
        self,
        session: Any,
        context: ProjectContext,
        binding: StoredBinding,
        operation: CredentialOperation,
        expected_generation: int | None,
    ) -> ProjectContext:
        if expected_generation is None:
            return context
        context = await self._live_context_in_session(session, context, operation)
        current = await ProjectBindingRepository(session).get(
            project_id=context.project_id, binding_id=binding.id
        )
        if (
            current is None
            or current.credential_id != binding.credential_id
            or current.version != binding.version
            or operation not in current.enabled_operations
        ):
            raise ExecutionBindingMissing("the binding is no longer enabled and usable")
        return context

    def _can_fast_read_plan(self) -> bool:
        """Return whether single-hop fast reads can serve planning without bypassing spies."""

        return (
            self._repository.fast is not None
            and is_unpatched_method(self._repository, "session", SQLiteRepository)
            and is_unpatched_method(self._repository, "latest_health", SQLiteRepository)
            and is_unpatched_method(self._repository, "latest_health_batch", SQLiteRepository)
            and is_unpatched_method(self, "_health_snapshots", ExecutionService)
        )

    def _can_fast_read_leg(self) -> bool:
        """Return whether single-hop fast reads can resolve a leg without bypassing spies."""

        return (
            self._repository.fast is not None
            and is_unpatched_method(self._repository, "session", SQLiteRepository)
            and is_unpatched_method(self._secret_store, "get_in_session", EncryptedDbSecretStore)
            and effective_config_for_name is _DEFAULT_EFFECTIVE_CONFIG_FOR_NAME
        )

    async def _resolve_binding_fast(
        self,
        context: ProjectContext,
        binding: StoredBinding,
        operation: CredentialOperation,
        *,
        providers: frozenset[str] | None,
        project_max_concurrency: int | None,
        expected_generation: int | None,
        prefetched_leg: FastLegSnapshot | None = None,
    ) -> _Leg | None:
        """Resolve one enabled binding in one SQLite read hop (or from prefetch)."""

        assert self._repository.fast is not None
        self._credentials.require_rollout_management()
        if context.account_id != self._account_id:
            raise ValueError("project context account does not match the installation account")
        snap = prefetched_leg or await self._repository.fast.read(
            lambda conn: read_leg_snapshot_sync(
                conn,
                account_id=self._account_id,
                project_id=context.project_id,
                principal=context.principal,
                binding_id=binding.id,
                operation=operation,
                expected_generation=expected_generation,
                provider_filter=providers,
                load_secret_slot=True,
            ),
            snapshot=True,
            priority=True,
        )
        live_context = _validate_fast_leg_context(
            snap,
            authorization=self._authorization,
            context=context,
            binding=binding,
            operation=operation,
            action=_execute_action(operation),
            expected_generation=expected_generation,
        )
        if live_context is None:
            return None
        credential = _material_from_fast_leg(
            snap,
            secret_store=self._secret_store,
            providers=providers,
            expected_generation=expected_generation,
            usable_selected=_usable_selected,
        )
        if credential is None:
            return None
        placement = _placement_from_fast_leg(snap)
        if placement is None:
            return None
        try:
            config, config_raw = await effective_config_from_raw_with_stamp(
                self._repository,
                credential.provider_type,
                snap.runtime_settings.get(f"provider.{credential.provider_type}"),
                strict=True,
            )
        except ProviderConfigError as error:
            raise ExecutionError(str(error)) from error
        lease = await self._lease_adapter(credential, config)
        quota_fast = (
            not lease.prepared
            and is_unpatched_method(self._repository, "latest_quota", SQLiteRepository)
            and is_unpatched_method(self._repository, "latest_quota_batch", SQLiteRepository)
            and is_unpatched_method(self, "_leg_quota", ExecutionService)
        )
        prefetched_quota = (
            normalize_degenerate_quota(snap.quota)
            if quota_fast and snap.quota is not None
            else None
        )
        return _Leg(
            binding=binding,
            credential=credential,
            pool=placement.pool,
            allocation=placement.allocation,
            config=config,
            lease=lease,
            context=live_context,
            project_max_concurrency=project_max_concurrency,
            allocation_scope=placement.allocation_scope,
            prefetched_quota=prefetched_quota,
            quota_prefetched=quota_fast,
            config_raw=config_raw,
        )

    async def _resolve_binding(
        self,
        context: ProjectContext,
        binding: StoredBinding,
        operation: CredentialOperation,
        *,
        providers: frozenset[str] | None,
        project_max_concurrency: int | None = None,
        expected_generation: int | None = None,
        prefetched_leg: FastLegSnapshot | None = None,
    ) -> _Leg | None:
        """Resolve one enabled binding, or return ``None`` when it is unusable."""

        if operation not in binding.enabled_operations:
            return None
        if self._can_fast_read_leg():
            return await self._resolve_binding_fast(
                context,
                binding,
                operation,
                providers=providers,
                project_max_concurrency=project_max_concurrency,
                expected_generation=expected_generation,
                prefetched_leg=prefetched_leg,
            )
        # One short session resolves the credential, its pool link and the
        # project allocation. The provider configuration lookup runs after it
        # closes: it opens its own settings sessions, and nesting that lookup
        # under this one could exhaust a bounded SQLite pool at high
        # concurrency.
        async with self._repository.session() as session:
            await begin_read_snapshot(session)
            context = await self._resolution_context(
                session, context, binding, operation, expected_generation
            )
            usable = await self._credentials.usable_credential_in_session(
                session,
                project_id=context.project_id,
                credential_id=binding.credential_id,
                operation=operation,
                project_verified_in_session=expected_generation is not None,
            )
            if usable is None:
                if expected_generation is not None:
                    raise ExecutionBindingMissing("the credential is no longer usable")
                return None
            if not _usable_selected(usable, providers, expected_generation):
                return None
            placement = await self._pool_placement(session, context, usable.id, operation)
            if placement is None:
                return None
            credential = await self._credentials.resolve_material_in_session(
                session,
                context,
                usable.id,
                operation=operation,
                expected_generation=usable.generation,
                usable=usable,
            )
        if credential is None:
            return None
        try:
            config = await effective_config_for_name(
                self._repository, credential.provider_type, strict=True
            )
        except ProviderConfigError as error:
            raise ExecutionError(str(error)) from error
        return _Leg(
            binding=binding,
            credential=credential,
            pool=placement.pool,
            allocation=placement.allocation,
            config=config,
            lease=await self._lease_adapter(credential, config),
            context=context,
            project_max_concurrency=project_max_concurrency,
            allocation_scope=placement.allocation_scope,
        )

    async def _pool_placement(
        self,
        session: Any,
        context: ProjectContext,
        credential_id: UUID,
        operation: CredentialOperation,
    ) -> _PoolPlacement | None:
        """Read the credential's active pool and project allocation in ``session``.

        Returns an empty placement for an unpooled credential and ``None`` when
        the linked pool is missing or inactive (the binding is unusable); an
        unreadable pool constraint fails closed.
        """

        pools = UpstreamPoolRepository(session)
        link = await pools.pool_for_credential(credential_id=credential_id, operation=operation)
        if link is None:
            return _PoolPlacement()
        try:
            pool = await pools.get_pool(account_id=self._account_id, pool_id=link.pool_id)
        except ValueError as error:
            raise ExecutionError("the upstream pool declares unreadable constraints") from error
        if not _is_active_pool(pool):
            return None
        allocation = await PoolAllocationRepository(session).get(
            project_id=context.project_id,
            pool_id=pool.id,
            operation=operation,
        )
        return _PoolPlacement(
            pool=pool,
            allocation=allocation,
            allocation_scope=None if allocation is None else _allocation_scope(allocation),
        )

    async def _lease_adapter(
        self, credential: ResolvedCredential, config: ProviderConfig | None = None
    ) -> _AdapterLease:
        """Lease the cached adapter of one credential and configuration."""

        if self._closed:
            raise ExecutionAuthorityUnavailable("the execution authority is stopped")
        fingerprint = _config_fingerprint(config)
        token_generation = credential.token_generation or 0
        key = (
            credential.provider_type,
            credential.credential_id,
            credential.generation,
            token_generation,
            fingerprint,
        )

        def build() -> ProviderAdapter:
            factory = adapter_factory(credential.provider_type)
            if factory is None:
                raise ExecutionError(
                    f"no provider adapter is available for {credential.provider_type}"
                )
            client = self._client if self._client is not None else self._own_client()
            if (
                credential.provider_type == ProviderName.PARALLEL.value
                and credential.auth_mode == "oauth"
            ):
                return ParallelOAuthAdapter(client, credential.secret)
            tavily_config = (
                config if credential.provider_type == ProviderName.TAVILY.value else None
            )
            return build_adapter_with_secret(
                factory,
                client,
                None if credential.auth_mode == "keyless" else credential.secret.get_secret_value(),
                config=tavily_config,
            )

        async def prepare(adapter: ProviderAdapter) -> None:
            if self._limits is not None and credential.provider_type == ProviderName.KEENABLE.value:
                self._limits.apply_keenable_auth_mode(_adapter_auth_mode(adapter))
            # Best effort, as a failed read must not fail the request: the
            # adapter then starts from its constructor state.
            try:
                scope = ProviderObservationScope(
                    credential_id=credential.credential_id,
                    upstream_pool_id=await self._observation_upstream_pool(
                        credential.credential_id
                    ),
                    credential_generation=credential.generation,
                )
                await prepare_adapter_quota(
                    adapter,
                    self._repository,
                    config,
                    auth_mode=credential.auth_mode,
                    scope=scope,
                    still_current=lambda: self._adapter_cache.serves(key, adapter),
                )
            except Exception:
                logger.warning("adapter quota state could not be restored", exc_info=True)
                raise

        lease = await self._adapter_cache.lease(key, build, prepare)
        if lease.prepared:
            self._adapter_cache.retire_other_configs(
                credential.provider_type, credential.credential_id, credential.generation, key
            )
            self._adapter_cache.retire_other_generations(
                credential.credential_id, credential.generation, key
            )
            self._adapter_cache.retire_other_tokens(
                credential.credential_id,
                token_generation,
                key,
            )
        return lease

    def _own_client(self) -> Any:
        """Build and remember the process-owned HTTP client for adapters.

        A composition that supplied a client keeps ownership; the service
        without one builds its own and closes it with the service.
        """

        if not self._owns_client:
            raise ExecutionError("the adapter composition supplied no HTTP client")
        self._client = create_async_client()
        return self._client

    # ------------------------------------------------------------ planning

    async def _plan(
        self,
        request: SearchRequest | FetchRequest,
        operation: UsageOperation,
        legs: Sequence[_Leg],
    ) -> list[tuple[_Leg, ProviderAdapter]]:
        """Order eligible legs by health, request preference and project order."""

        preference = request.routing
        candidates = self._preferred_legs(request, operation, legs)
        policy = await routing_policy(self._repository)
        health, quotas = await self._health_and_quota(candidates)
        usable = [leg for leg in candidates if not self._leg_blocked(leg, health, quotas)]
        if not usable:
            # A hard quota zero and an unavailable credential share one refusal.
            raise _no_eligible_provider(preference, operation)
        async with self._repository.session() as session:
            await begin_read_snapshot(session)
            project_order = await effective_order(
                session,
                usable[0].context.project_id,
                RoutingOperation(operation.value),
                {leg.provider for leg in usable},
            )
        order_index = {provider: index for index, provider in enumerate(project_order)}
        ordered = self._rank(usable, preference.providers, order_index, health)
        if preference.mode is RoutingMode.FANOUT:
            return [(leg, leg.adapter) for leg in ordered]
        if not preference.allow_fallback or (policy.fallback_policy is FallbackPolicy.FIRST_ONLY):
            ordered = ordered[:1]
        return [(leg, leg.adapter) for leg in ordered]

    def _preferred_legs(
        self,
        request: SearchRequest | FetchRequest,
        operation: UsageOperation,
        legs: Sequence[_Leg],
    ) -> list[_Leg]:
        """Narrow capable legs to the request's pinned binding and required providers."""

        preference = request.routing
        candidates = [leg for leg in legs if self._leg_allows(leg, request, operation)]
        if not candidates:
            raise _no_eligible_provider(preference, operation)
        if preference.binding_id is not None:
            candidates = _filter_pinned_binding(candidates, preference.binding_id)
        if preference.providers and preference.mode in (RoutingMode.REQUIRE, RoutingMode.FANOUT):
            candidates = _filter_required_providers(candidates, preference)
        return candidates

    def _leg_allows(
        self, leg: _Leg, request: SearchRequest | FetchRequest, operation: UsageOperation
    ) -> bool:
        """Return whether one leg supports the operation (mask and capability)."""

        supports = leg.supports_search if isinstance(request, SearchRequest) else leg.supports_fetch
        return bool(supports and leg.config.allows(operation))

    async def _health_and_quota(
        self, legs: Sequence[_Leg]
    ) -> tuple[dict[UUID, ProviderHealth], dict[UUID, QuotaSnapshot]]:
        """Read per-credential health and quota observations for the plan.

        Provider-wide outage facts (unattributed rows) apply to every
        credential through the union read, while a credential's own degraded
        observation never blocks its siblings; reads degrade to no snapshot.
        """

        health = await self._health_snapshots(
            [(leg.binding_id, leg.provider, leg.credential.credential_id) for leg in legs]
        )
        quotas: dict[UUID, QuotaSnapshot] = {}
        for leg in legs:
            quota = await self._leg_quota(leg)
            if quota is not None:
                quotas[leg.binding_id] = quota
        return health, quotas

    async def _health_snapshots(
        self, entries: Sequence[tuple[UUID, str, UUID]]
    ) -> dict[UUID, ProviderHealth]:
        """Read health per ``(binding_id, provider, credential_id)``; reads degrade."""

        health: dict[UUID, ProviderHealth] = {}
        providers = sorted({provider for _binding_id, provider, _credential_id in entries})
        shared_health: dict[str, ProviderHealth] = {}
        if providers:
            try:
                health_batch = getattr(self._repository, "latest_health_batch", None)
                if callable(health_batch):
                    shared_health = await health_batch(providers)
            except Exception:
                shared_health = {}
        for binding_id, provider, credential_id in entries:
            try:
                observation = await self._repository.latest_health(
                    provider, credential_id=credential_id
                )
                if observation is None:
                    observation = shared_health.get(provider)
                if observation is not None:
                    health[binding_id] = observation
            except Exception:
                pass
        return health

    async def _leg_quota(self, leg: _Leg) -> QuotaSnapshot | None:
        """Read one leg's credential- or pool-scoped quota; reads degrade to None."""

        try:
            latest_quota = await self._repository.latest_quota(
                leg.provider,
                credential_id=leg.credential.credential_id,
                pool_id=leg.pool.id if leg.pool is not None else None,
            )
        except Exception:
            return None
        return None if latest_quota is None else normalize_degenerate_quota(latest_quota)

    @staticmethod
    def _leg_blocked(
        leg: _Leg, health: Mapping[UUID, ProviderHealth], quotas: Mapping[UUID, QuotaSnapshot]
    ) -> bool:
        """Exclude a leg that is credential-unavailable or hard-exhausted."""

        observation = health.get(leg.binding_id)
        if observation is not None and observation.status is HealthStatus.UNAVAILABLE:
            return True
        return ExecutionService._leg_quota_blocked(leg, quotas)

    @staticmethod
    def _leg_quota_blocked(leg: _Leg, quotas: Mapping[UUID, QuotaSnapshot]) -> bool:
        """Return whether a hard funds/quota zero blocks one leg."""

        quota = quotas.get(leg.binding_id)
        if quota is None:
            return False
        return (
            quota.remaining == Decimal("0")
            and quota.limit is not None
            and quota.limit > Decimal("0")
            and not is_soft_quota_zero(leg.provider, quota)
        )

    @staticmethod
    def _rank(
        all_legs: Sequence[_Leg],
        preference: tuple[str, ...],
        order_index: Mapping[str, int],
        health: Mapping[UUID, ProviderHealth],
    ) -> list[_Leg]:
        """Rank legs by health, request preference, then project provider order."""
        return sorted(
            all_legs,
            key=lambda leg: ExecutionService._rank_key(
                health.get(leg.binding_id),
                leg.provider,
                order_index.get(leg.provider, len(order_index)),
                leg.binding,
                preference,
            ),
        )

    @staticmethod
    def _rank_key(
        observation: ProviderHealth | None,
        provider: str,
        order_index: int,
        binding: StoredBinding,
        preference: tuple[str, ...],
    ) -> tuple[int, int, int, int, str, str]:
        """Return the deterministic rank key shared by planning and the leg chain."""

        status = HealthStatus.UNKNOWN if observation is None else observation.status
        health_order = (HealthStatus.HEALTHY, HealthStatus.DEGRADED, HealthStatus.UNKNOWN)
        return (
            health_order.index(status) if status in health_order else len(health_order),
            0 if provider in preference else 1,
            order_index,
            binding.priority,
            binding.route_label,
            str(binding.id),
        )

    # ------------------------------------------------------------ attempts

    def _binding_of(self, leg: _Leg) -> AttemptBinding:
        """Return the telemetry binding trio of one attempt."""
        return AttemptBinding(
            binding_id=leg.binding.id,
            credential_id=leg.credential.credential_id,
            pool_id=leg.pool.id if leg.pool is not None else None,
        )

    def _rails_context(
        self,
        leg: _Leg,
        request: SearchRequest | FetchRequest,
        operation: UsageOperation,
        attribution: ExecutionAttribution,
        *,
        attempt_id: str | None = None,
    ) -> LimitCallContext:
        """Build the rails admission context of one dispatch attempt.

        The rails admission and the strict reservation share this one attempt
        id; there is no second strict identity to double count concurrency.
        The trusted identity rides both: the admission writes
        project/credential/binding/pool attribution and the actor reaches the
        durable capacity rows.
        """

        trace_id = current_observability().current_trace_id()
        return LimitCallContext(
            provider=leg.provider,
            operation=_limit_operation(operation),
            auth_mode=_adapter_auth_mode(leg.adapter),
            attempt_id=attempt_id or uuid4().hex,
            request=request,
            requested_at=datetime.now(UTC),
            credential_generation=leg.credential.generation,
            project_id=attribution.project_id,
            credential_id=leg.credential.credential_id,
            binding_id=leg.binding.id,
            upstream_pool_id=leg.pool.id if leg.pool is not None else None,
            request_id=trace_id,
            actor_type=attribution.actor_type,
            actor_id=attribution.actor_id,
        )

    def _strict_spec(
        self,
        leg: _Leg,
        request: SearchRequest | FetchRequest,
        operation: UsageOperation,
        attribution: ExecutionAttribution,
    ) -> StrictAttemptSpec | None:
        """Build the strict pool/project reservation of one attempt, or ``None``.

        Windows come from the project allocation (its effective ceiling) plus
        the pool's declared rate constraints (the strictest declared limit per
        window wins); concurrency caps come from the pool row and the
        allocation, with finite defaults when the configuration declares none.
        Without any window or cap the leg is unconstrained at strict scope and
        the provider rails still apply.

        With loans enabled the allocation's base rate is a contention
        entitlement, not a service bucket: every actual attempt debits ONE
        durable absolute-ceiling window whose limit is ``max_rate``. Base and
        loan grants alike are bounded by it, so an authority replacement
        cannot partition the ceiling. Strict mode uses the base rate, which is
        also its effective ceiling, on the same single bucket.
        """

        windows: list[StrictWindowSpec] = []
        pool_id = leg.pool.id if leg.pool is not None else None
        allocation = leg.allocation
        if allocation is not None and allocation.base_rate is not None and pool_id is not None:
            # One stable absolute-ceiling identity for both loans modes. The
            # ceiling value may change with the policy, but the bucket cannot:
            # toggling loans must not hide the current window's earlier
            # attempts from the new policy's accounting.
            scope = leg.allocation_scope
            if scope is not None and scope.key_pool_id is not None:
                bucket = f"key-pool:{scope.key_pool_id}"
                if scope.limit_scope == "operation":
                    bucket += f":{operation.value}"
            else:
                bucket = f"project:{allocation.project_id}:{pool_id}:{operation.value}"
            ceiling = allocation.effective_max_rate
            assert ceiling is not None
            windows.append(
                StrictWindowSpec(
                    bucket_id=f"{bucket}:ceiling",
                    window_seconds=allocation.rate_window_seconds,
                    limit_units=ceiling,
                )
            )
        if pool_id is not None and leg.pool is not None:
            for declared in _pool_rate_windows(leg.pool, operation):
                windows.append(
                    StrictWindowSpec(
                        bucket_id=declared.bucket_id,
                        window_seconds=declared.window_seconds,
                        limit_units=declared.limit_units,
                    )
                )
        if not windows and leg.pool is None:
            return None
        trace_id = current_observability().current_trace_id()
        return StrictAttemptSpec(
            project_id=attribution.project_id,
            credential_id=leg.credential.credential_id,
            binding_id=leg.binding.id,
            pool_id=pool_id,
            request_id=trace_id,
            windows=tuple(windows),
            pool_max_concurrency=(
                DEFAULT_MAX_CONCURRENCY if leg.pool is None else leg.pool.max_concurrency
            )
            or DEFAULT_MAX_CONCURRENCY,
            project_max_concurrency=(
                DEFAULT_MAX_CONCURRENCY
                if leg.allocation is None or leg.allocation.max_concurrency is None
                else leg.allocation.max_concurrency
            ),
            units_per_attempt=Decimal("1"),
            lease_seconds=DEFAULT_ATTEMPT_LEASE_SECONDS,
            actor_type=attribution.actor_type,
            actor_id=attribution.actor_id,
        )

    async def _live_context_in_session(
        self,
        session: Any,
        context: ProjectContext,
        operation: UsageOperation | CredentialOperation,
    ) -> ProjectContext:
        """Re-authorize the verified actor against current durable state.

        ``context.effective_permissions`` is a request snapshot and is never
        the authority here. A human needs an active account and user, an
        active membership, and a current project role granting the execute
        permission. A project API key is re-read: it must exist, be neither
        revoked nor expired, belong to this project, and hold the execute
        scope. Either way the project must exist in this account and be
        active, and the live identity must be the one the request was
        attributed to. Every read joins the caller's session, so binding
        resolution shares the snapshot instead of opening another connection.
        """

        principal = context.principal
        if isinstance(principal, ProjectApiKeyPrincipal):
            stored = await ProjectApiKeyRepository(session).get(
                project_id=principal.project_id, api_key_id=principal.api_key_id
            )
            if (
                stored is None
                or stored.project_id != context.project_id
                or api_key_status(stored, datetime.now(UTC)) is not ApiKeyStatus.ACTIVE
            ):
                raise ExecutionNotPermitted("execution is no longer permitted")
            principal = principal_for(stored)
        live = await self._authorization.resolve_project_context_in_session(
            session, principal, context.project_id
        )
        if live is None:
            raise ExecutionNotPermitted("execution is no longer permitted")
        project = await ProjectRepository(session).get_project(
            project_id=context.project_id, account_id=self._account_id
        )
        if project is None or project.status is not ProjectStatus.ACTIVE:
            raise ExecutionNotPermitted("execution is no longer permitted")
        decision = self._authorization.decide_in_context(live, action=_execute_action(operation))
        if not decision.allowed or execution_attribution(live) != execution_attribution(context):
            raise ExecutionNotPermitted("execution is no longer permitted")
        return live

    def _capacity_hooks(
        self,
        leg: _Leg,
        request: SearchRequest | FetchRequest,
        operation: UsageOperation,
        attribution: ExecutionAttribution,
        deadline: float | None = None,
    ) -> tuple[
        LimitCallContext,
        Callable[[], Awaitable[Any]],
        Callable[[str], Awaitable[None]],
        Callable[[Any], Awaitable[None]],
        Callable[[str, str], Awaitable[None]],
    ]:
        """Return the attempt seam: fair grant, then one atomic reservation."""

        return _AttemptSeam(self, leg, request, operation, attribution, deadline=deadline).hooks()

    def _queue_policy(
        self,
        leg: _Leg,
        request: SearchRequest | FetchRequest,
        operation: UsageOperation,
        attribution: ExecutionAttribution,
        *,
        deadline: float | None,
    ) -> QueuePolicy:
        """Describe one attempt's queue bounds and fairness entitlement."""

        allocation = leg.allocation
        gate = _ADMISSION_GATE.get()
        payload_bytes = (
            gate.payload_bytes
            if gate is not None and gate.payload_bytes is not None
            else len(request.model_dump_json().encode("utf-8"))
        )
        not_before = _RETRY_NOT_BEFORE.get()
        _RETRY_NOT_BEFORE.set(None)
        return QueuePolicy(
            provider=leg.provider,
            project_id=attribution.project_id,
            operation=_operation_code(operation),
            weight=1 if allocation is None else max(1, allocation.weight),
            base_rate=0 if allocation is None else max(0, allocation.base_rate or 0),
            rate_window_seconds=3600 if allocation is None else allocation.rate_window_seconds,
            max_rate=None if allocation is None else allocation.max_rate,
            borrow_enabled=False if allocation is None else allocation.borrow_enabled,
            best_effort=False if allocation is None else allocation.best_effort,
            max_concurrency=None if allocation is None else allocation.max_concurrency,
            max_queued_requests=None if allocation is None else allocation.max_queued_requests,
            max_queued_bytes=None if allocation is None else allocation.max_queued_bytes,
            max_queue_wait_ms=None if allocation is None else allocation.max_queue_wait_ms,
            pool_max_concurrency=None if leg.pool is None else leg.pool.max_concurrency,
            pool_max_queued_requests=None if leg.pool is None else leg.pool.max_queued_requests,
            project_max_concurrency=leg.project_max_concurrency,
            payload_bytes=payload_bytes,
            deadline=deadline,
            admitted_at=None if gate is None else gate.started_at,
            not_before=not_before,
            on_admitted=(None if gate is None or gate.released else gate.release),
            admission_key=None if gate is None else gate.admission_key,
        )

    async def _single(
        self,
        request: SearchRequest | FetchRequest,
        operation: UsageOperation,
        *,
        attribution: ExecutionAttribution,
        context: ProjectContext,
        deadline: float | None = None,
        precomputed_plan: tuple[RoutingConfigResponse, ProjectContext, int | None, list[_Candidate]]
        | None = None,
    ) -> SearchResponse | FetchResponse:
        """Run one dispatched attempt chain over the project's bindings.

        The enabled, usable bindings are ranked first without loading any
        credential material. Legs are then resolved in rank order as a daisy
        chain: the first qualifying leg is dispatched while the next one is
        prepared, and at most the routing hop limit (``max_attempts``) of legs
        are attempted. Each leg reserves its own strict capacity and passes
        through the shared telemetry wrapper. Per-attempt failure shapes mirror
        the pre-binding transport: a ProviderOperationError on the last leg
        re-raises unchanged after failure telemetry.
        """

        if precomputed_plan is not None:
            policy, context, project_cap, candidates = precomputed_plan
        elif self._can_fast_read_plan():
            policy, context, project_cap, candidates = await self._ranked_candidates_fast(
                context, request, operation
            )
        else:
            policy = await routing_policy(self._repository)
            context, project_cap, candidates = await self._ranked_candidates(
                context, request, operation, policy
            )
        if not candidates:
            raise _no_candidates_error(request)
        hop_limit = self._hop_limit(request, policy, len(candidates))
        chain = _LegChain(self, candidates, request, operation, context, project_cap)
        try:
            observable = current_observability()
            with observable.span(TraceSpanName.ROUTE, attributes=_request_attributes(request)):
                leg = await chain.next()
            if leg is None:
                raise chain.missing_error()
            hops = 1
            while True:
                if hops < hop_limit:
                    chain.prefetch()
                try:
                    response = await self._attempt_leg(
                        leg,
                        request,
                        operation,
                        attribution=attribution,
                        candidates=hop_limit,
                        deadline=deadline,
                        observable=observable,
                    )
                except (ProviderOperationError, LimitDeniedError) as error:
                    following = await _failover_leg(chain, error)
                    if following is None:
                        if isinstance(error, ProviderOperationError):
                            _annotate_root_error(observable, error)
                            _annotate_attempt_identity(
                                observable, request, leg, _operation_name(request).value
                            )
                        raise
                    leg = following
                    hops += 1
                    continue
                _annotate_results(observable, request, response)
                return response
        finally:
            await chain.aclose()

    async def _attempt_leg(
        self,
        leg: _Leg,
        request: SearchRequest | FetchRequest,
        operation: UsageOperation,
        *,
        attribution: ExecutionAttribution,
        candidates: int,
        deadline: float | None,
        observable: ObservabilityRuntime,
    ) -> SearchResponse | FetchResponse:
        """Run one leg with at most one retry; raise its final provider error."""

        # One logical retry budget is shared by service retries, adapter
        # runners, fallback legs, and fanout siblings. A request that has
        # already retried once never gets another free retry downstream.
        retried = False
        while True:
            try:
                return await self._invoke_attempt(
                    leg,
                    request,
                    operation,
                    attribution=attribution,
                    candidates=candidates,
                    deadline=deadline,
                )
            except ProviderOperationError as error:
                if retried or not self._retry_allowed(error) or self._deadline_passed(deadline):
                    raise
                delay, announced = self._retry_delay(error)
                remaining = self._remaining_before_deadline(deadline)
                if announced and remaining is not None and delay >= remaining:
                    # The vendor's own delay would outlive the
                    # logical request: refuse the retry instead of
                    # shortening Retry-After.
                    raise
                if not consume_retry_budget():
                    raise
                retried = True
                await self._defer_retry(leg, delay, announced)
            except Exception as error:
                # Only a normalized provider failure is a routing candidate
                # for the next binding. An unexpected crash (for example a
                # local programming error) propagates immediately: silently
                # treating it as a failed leg could turn a broken primary
                # into a successful fallback answer.
                _annotate_root_error(observable, error)
                _annotate_attempt_identity(observable, request, leg, _operation_name(request).value)
                raise

    @staticmethod
    def _hop_limit(
        request: SearchRequest | FetchRequest, policy: RoutingConfigResponse, candidates: int
    ) -> int:
        """Return how many legs one logical request may attempt.

        ``allow_fallback=False`` and the first-only policy attempt one leg; a
        chained policy attempts at most ``max_attempts`` distinct legs.
        """

        if request.routing.mode is RoutingMode.FANOUT:
            return max(1, candidates)
        if not request.routing.allow_fallback or (
            policy.fallback_policy is FallbackPolicy.FIRST_ONLY
        ):
            return 1
        return max(1, min(policy.max_attempts, candidates))

    async def _ranked_candidates_fast(
        self,
        context: ProjectContext,
        request: SearchRequest | FetchRequest,
        operation: UsageOperation,
        *,
        prefetch_all: bool = False,
    ) -> tuple[RoutingConfigResponse, ProjectContext, int | None, list[_Candidate]]:
        """Rank enabled, usable bindings plus routing policy in one SQLite read hop."""

        assert self._repository.fast is not None
        code = _operation_code(operation)
        providers = self._provider_subset(request)
        try:
            self._credentials.require_rollout_management()
            prefetch = self._can_fast_read_leg()
            snap = await self._repository.fast.read(
                lambda conn: read_execution_plan_sync(
                    conn,
                    account_id=self._account_id,
                    project_id=context.project_id,
                    principal=context.principal,
                    operation=code,
                    provider_filter=providers,
                    order_namespace=_ORDER_NAMESPACE,
                    prefetch_single_leg=prefetch,
                    prefetch_all_legs=prefetch and prefetch_all,
                ),
                snapshot=True,
                priority=True,
            )
        except (
            CredentialStorageUnavailable,
            ProjectStorageUnavailable,
            OperationalError,
            sqlite3.Error,
        ) as error:
            raise ExecutionStorageUnavailable("the credential store is unavailable") from error
        live = snap.context
        if (
            live is None
            or snap.project_status is not ProjectStatus.ACTIVE
            or not self._authorization.decide_in_context(live, action=_execute_action(code)).allowed
            or execution_attribution(live) != execution_attribution(context)
        ):
            raise ExecutionNotPermitted("execution is no longer permitted")
        policy = await routing_policy_from_raw(
            self._repository, snap.runtime_settings.get("routing")
        )
        usable = _fast_usable_bindings(
            snap.bindings,
            snap.usable_credentials,
            code=code,
            providers=providers,
            adapter_lookup=adapter_factory,
        )
        project_order = effective_order_from_snapshot(
            snap.order_overrides,
            RoutingOperation(operation.value),
            {provider for _, provider, _, _ in usable},
            snap.keyless_providers,
        )
        configs: dict[str, ProviderConfig] = {}
        for _binding, provider, _credential_id, _generation in usable:
            if provider in configs:
                continue
            try:
                configs[provider] = await effective_config_from_raw(
                    self._repository,
                    provider,
                    snap.runtime_settings.get(f"provider.{provider}"),
                    strict=True,
                )
            except ProviderConfigError as error:
                raise ExecutionError(str(error)) from error
        prefetched_map = snap.prefetched_legs or {}
        candidates = [
            _Candidate(
                binding=binding,
                provider=provider,
                credential_id=credential_id,
                credential_generation=generation,
                config=configs[provider],
                health=snap.health.get(binding.id),
                prefetched_leg=prefetched_map.get(binding.id),
            )
            for binding, provider, credential_id, generation in usable
        ]
        order_index = {provider: index for index, provider in enumerate(project_order)}
        candidates.sort(
            key=lambda candidate: self._rank_key(
                candidate.health,
                candidate.provider,
                order_index.get(candidate.provider, len(order_index)),
                candidate.binding,
                request.routing.providers,
            )
        )
        return policy, live, snap.project_max_concurrency, candidates

    async def _ranked_candidates(
        self,
        context: ProjectContext,
        request: SearchRequest | FetchRequest,
        operation: UsageOperation,
        policy: RoutingConfigResponse,
    ) -> tuple[ProjectContext, int | None, list[_Candidate]]:
        """Rank the enabled, usable bindings without loading credential material.

        One read snapshot re-authorizes the actor, then reads the bindings,
        the project allocations, and each binding's usable credential. Ranking
        needs only the provider, its configuration, the binding order, and the
        credential health, so secrets, pool links, and adapters are left to
        per-leg resolution.
        """

        code = _operation_code(operation)
        providers = self._provider_subset(request)
        usable: list[tuple[StoredBinding, str, UUID, int]] = []
        try:
            async with self._repository.session() as session:
                await begin_read_snapshot(session)
                context = await self._live_context_in_session(session, context, code)
                bindings = await ProjectBindingRepository(session).list_for_project(
                    project_id=context.project_id
                )
                allocations = await PoolAllocationRepository(session).list_for_project(
                    project_id=context.project_id
                )
                for binding in bindings:
                    if code not in binding.enabled_operations:
                        continue
                    credential = await self._credentials.usable_credential_in_session(
                        session,
                        project_id=context.project_id,
                        credential_id=binding.credential_id,
                        operation=code,
                        project_verified_in_session=True,
                    )
                    if credential is None:
                        continue
                    if providers is not None and credential.provider_type not in providers:
                        continue
                    if adapter_factory(credential.provider_type) is None:
                        continue
                    usable.append(
                        (binding, credential.provider_type, credential.id, credential.generation)
                    )
                project_order = await effective_order(
                    session,
                    context.project_id,
                    RoutingOperation(operation.value),
                    {provider for _, provider, _, _ in usable},
                )
        except (CredentialStorageUnavailable, ProjectStorageUnavailable, OperationalError) as error:
            raise ExecutionStorageUnavailable("the credential store is unavailable") from error
        caps = [
            allocation.max_concurrency
            for allocation in allocations
            if allocation.max_concurrency is not None
        ]
        configs: dict[str, ProviderConfig] = {}
        for _binding, provider, _credential_id, _generation in usable:
            if provider in configs:
                continue
            try:
                configs[provider] = await effective_config_for_name(
                    self._repository, provider, strict=True
                )
            except ProviderConfigError as error:
                raise ExecutionError(str(error)) from error
        health = await self._health_snapshots(
            [
                (binding.id, provider, credential_id)
                for binding, provider, credential_id, _generation in usable
            ]
        )
        candidates = [
            _Candidate(
                binding=binding,
                provider=provider,
                credential_id=credential_id,
                credential_generation=generation,
                config=configs[provider],
                health=health.get(binding.id),
            )
            for binding, provider, credential_id, generation in usable
        ]
        order_index = {provider: index for index, provider in enumerate(project_order)}
        candidates.sort(
            key=lambda candidate: self._rank_key(
                candidate.health,
                candidate.provider,
                order_index.get(candidate.provider, len(order_index)),
                candidate.binding,
                request.routing.providers,
            )
        )
        return context, (min(caps) if caps else None), candidates

    async def _resolve_leg(
        self,
        context: ProjectContext,
        binding: StoredBinding,
        operation: CredentialOperation,
        *,
        project_max_concurrency: int | None,
        expected_generation: int,
        prefetched_leg: FastLegSnapshot | None = None,
    ) -> _Leg | None:
        """Resolve one ranked binding; store failures answer 503 like planning."""

        try:
            return await self._resolve_binding(
                context,
                binding,
                operation,
                providers=None,
                project_max_concurrency=project_max_concurrency,
                expected_generation=expected_generation,
                prefetched_leg=prefetched_leg,
            )
        except (
            CredentialStorageUnavailable,
            ProjectStorageUnavailable,
            OperationalError,
            sqlite3.Error,
        ) as error:
            raise ExecutionStorageUnavailable("the credential store is unavailable") from error

    async def _candidate_blocked(self, leg: _Leg, health: ProviderHealth | None) -> bool:
        """Return whether credential health or a hard quota zero blocks one leg."""

        if health is not None and health.status is HealthStatus.UNAVAILABLE:
            return True
        quota = leg.prefetched_quota if leg.quota_prefetched else await self._leg_quota(leg)
        return quota is not None and self._leg_quota_blocked(leg, {leg.binding_id: quota})

    # ------------------------------------------------------ fanout semantics

    async def _fanout_plan(
        self,
        fanout_request: SearchRequest,
        context: ProjectContext,
        precomputed_plan: tuple[RoutingConfigResponse, ProjectContext, int | None, list[_Candidate]]
        | None,
    ) -> tuple[RoutingConfigResponse, ProjectContext, int | None, list[_Candidate]]:
        if precomputed_plan is not None:
            return precomputed_plan
        return await self._ranked_candidates_fast(
            context, fanout_request, UsageOperation.SEARCH, prefetch_all=True
        )

    async def _prepare_fanout_fast(
        self,
        fanout_request: SearchRequest,
        context: ProjectContext,
        precomputed_plan: tuple[RoutingConfigResponse, ProjectContext, int | None, list[_Candidate]]
        | None = None,
    ) -> tuple[list[_Leg], list[_Leg]]:
        """Resolve and filter all fanout legs in one SQLite read hop."""

        _policy, live, project_cap, ranked = await self._fanout_plan(
            fanout_request, context, precomputed_plan
        )
        all_legs: list[_Leg] = []
        candidates: list[_Leg] = []
        pinned = fanout_request.routing.binding_id
        try:
            for item in ranked:
                leg = await self._resolve_leg(
                    live,
                    item.binding,
                    CredentialOperation.SEARCH,
                    project_max_concurrency=project_cap,
                    expected_generation=item.credential_generation,
                    prefetched_leg=item.prefetched_leg,
                )
                if leg is None:
                    continue
                all_legs.append(leg)
                if not self._leg_allows(leg, fanout_request, UsageOperation.SEARCH):
                    continue
                if pinned is not None and leg.binding.id != pinned:
                    continue
                if await self._candidate_blocked(leg, item.health):
                    continue
                candidates.append(leg)
        except BaseException:
            _release_legs(all_legs)
            raise
        if not all_legs:
            raise ExecutionBindingMissing(
                "no eligible provider: no provider is configured for this project; "
                "create a pool for the selected provider and assign it to this "
                "project, then retry"
            )
        if not candidates:
            _release_legs(all_legs)
            if pinned is not None:
                raise ExecutionBindingMissing(
                    "the pinned binding is not enabled and usable for this project"
                )
            raise _no_eligible_provider(fanout_request.routing, UsageOperation.SEARCH)
        return all_legs, candidates

    async def _record_fanout_usage(
        self,
        event: UsageEvent,
        *,
        attribution: ExecutionAttribution,
        trace_id: str | None,
    ) -> None:
        fast = self._repository.fast
        if fast is not None and is_unpatched_method(
            self._repository, "record_usage", SQLiteRepository
        ):
            spec = UsageWriteSpec(
                event=event, attribution=attribution, trace_id=trace_id, binding=None, cost=None
            )
            await fast.write_tx(lambda conn: _insert_usage_savepoint_sync(conn, spec))
            return
        await self._repository.record_usage(event, attribution=attribution, trace_id=trace_id)

    async def _fanout_search(
        self,
        request: SearchRequest,
        *,
        attribution: ExecutionAttribution,
        context: ProjectContext,
        deadline: float | None = None,
        precomputed_plan: Any = None,
    ) -> SearchResponse:
        """Execute concurrent search across every eligible leg and fuse results.

        Trace shape: one root with a ``polyweb.route`` planning span, one
        concurrent ``polyweb.provider`` client span per leg, and a single
        ``polyweb.results`` span around the reciprocal-rank-fusion
        assembly. A handled provider failure marks that child ERROR and the
        root ``partial``; a terminal vendor out-of-Credits 402 propagates even
        when another leg succeeds, after the pending tasks are cancelled and
        awaited — the pre-binding fanout contract, now with one attempt per
        binding leg and identical behavior over REST and MCP.
        """

        observable = current_observability()
        fanout_request = request.model_copy(
            update={"routing": request.routing.model_copy(update={"mode": RoutingMode.FANOUT})}
        )
        if self._can_fast_read_plan() and self._can_fast_read_leg():
            with observable.span(TraceSpanName.ROUTE, attributes=_request_attributes(request)):
                legs, candidates = await self._prepare_fanout_fast(
                    fanout_request, context, precomputed_plan
                )
        else:
            legs = await self._usable_legs(
                context, CredentialOperation.SEARCH, providers=self._provider_subset(request)
            )
            if not legs:
                raise ExecutionBindingMissing(
                    "no eligible provider: no provider is configured for this project; "
                    "create a pool for the selected provider and assign it to this "
                    "project, then retry"
                )
            try:
                with observable.span(TraceSpanName.ROUTE, attributes=_request_attributes(request)):
                    chain = await self._plan(fanout_request, UsageOperation.SEARCH, legs)
                    candidates = [leg for leg, _adapter in chain]
            except BaseException:
                _release_legs(legs)
                raise
        try:
            overall_start = time.perf_counter()
            tasks = [
                asyncio.ensure_future(
                    self._fanout_leg_call(
                        leg,
                        request,
                        attribution=attribution,
                        candidates_count=len(candidates),
                        deadline=deadline,
                    )
                )
                for leg in candidates
            ]
            outcomes = await _fanout_outcomes(tasks)
            waterfall, successful_results, errors = _fanout_waterfall(outcomes)
            if not successful_results:
                first_err = errors[0] if errors else "all providers failed"
                failure = ExecutionAllFailed(f"all search providers failed: {first_err}")
                _annotate_root_error(observable, failure)
                raise failure
            with observable.span(
                TraceSpanName.RESULTS,
                attributes={
                    TraceAttribute.OPERATION: TraceOperation.SEARCH.value,
                    TraceAttribute.ROUTING_CANDIDATE_COUNT: len(candidates),
                },
            ) as results_span:
                fused_results = reciprocal_rank_fusion(
                    successful_results,
                    limit=request.limit,
                )
                participating = [name for name, _ in successful_results]
                total_elapsed_ms = int((time.perf_counter() - overall_start) * 1000)
                with suppress(Exception):
                    await self._record_fanout_usage(
                        UsageEvent(
                            provider=AGGREGATED_PROVIDER,
                            operation=UsageOperation.SEARCH,
                            units=Decimal("0"),
                            observed_at=datetime.now(UTC),
                            latency_ms=total_elapsed_ms,
                            status=UsageStatus.SUCCESS,
                            metadata={
                                "participating_providers": participating,
                                "fused_count": len(fused_results),
                            },
                        ),
                        attribution=attribution,
                        trace_id=observable.current_trace_id(),
                    )
                response = SearchResponse(
                    query=request.query,
                    results=fused_results,
                    provider=(
                        AGGREGATED_PROVIDER
                        if len(successful_results) > 1
                        else successful_results[0][0]
                    ),
                    total_results=len(fused_results),
                    participating_providers=participating,
                    waterfall=waterfall,
                )
                results_span.set_attributes(
                    {TraceAttribute.RESPONSE_RESULT_COUNT: len(fused_results)}
                )
                _annotate_root(observable, request, response)
            return response
        finally:
            _release_legs(legs)

    async def _fanout_leg_call(
        self,
        leg: _Leg,
        request: SearchRequest,
        *,
        attribution: ExecutionAttribution,
        candidates_count: int,
        deadline: float | None = None,
    ) -> tuple[str, SearchResponse | None, int, str, int, str | None]:
        """Run one fanout leg, converting handled failures to the outcome tuple.

        Only the terminal vendor 402 escapes: the surrounding outcome collector
        cancels the pending legs and re-raises it, mirroring the pre-binding
        fanout contract.
        """

        timing = ProviderTiming()
        attributes = {
            TraceAttribute.OPERATION: TraceOperation.SEARCH.value,
            TraceAttribute.PROVIDER: leg.provider,
            TraceAttribute.ROUTING_MODE: RoutingMode.FANOUT.value,
            TraceAttribute.ROUTING_CANDIDATE_COUNT: candidates_count,
        }

        async def call(target: ProviderAdapter) -> SearchResponse:
            observable = current_observability()
            with observable.span(
                TraceSpanName.PROVIDER,
                kind=SpanKindName.CLIENT,
                attributes=attributes,
            ) as span:
                span.add_event(
                    TRACE_EVENT_PROVIDER_REQUEST,
                    attributes=_provider_request_event_for_span(request),
                )
                response = await target.search(request)
                span.add_event(
                    TRACE_EVENT_PROVIDER_RESPONSE,
                    attributes=_provider_response_event_for_span(response),
                )
                return response

        try:
            response = await self._tracked_attempt(
                leg,
                request,
                UsageOperation.SEARCH,
                call,
                attribution=attribution,
                deadline=deadline,
                timing=timing,
            )
        except Exception as exc:
            elapsed = timing.latency_ms
            if _escapes_fanout(exc):
                raise
            return _handled_outcome(leg.provider, exc, elapsed)
        elapsed = timing.latency_ms
        return (
            leg.provider,
            response,
            elapsed,
            "success",
            len(response.results),
            None,
        )

    async def _tracked_attempt[ResponseT: SearchResponse | FetchResponse](
        self,
        leg: _Leg,
        request: SearchRequest | FetchRequest,
        operation: UsageOperation,
        call: Callable[[ProviderAdapter], Awaitable[ResponseT]],
        *,
        attribution: ExecutionAttribution,
        deadline: float | None = None,
        timing: ProviderTiming | None = None,
    ) -> ResponseT:
        """Run one attempt around the shared telemetry-and-capacity wrapper."""

        rails_context, reserve, settle, release, resolve_dispatch = self._capacity_hooks(
            leg, request, operation, attribution, deadline=deadline
        )

        def require_deadline() -> None:
            if self._deadline_passed(deadline):
                raise ExecutionQueueExpired(
                    "the execution request deadline expired before the provider call"
                )

        async def bounded_call(target: ProviderAdapter) -> ResponseT:
            remaining = self._remaining_before_deadline(deadline)
            if remaining is None:
                return await call(target)
            try:
                return await asyncio.wait_for(call(target), timeout=remaining)
            except TimeoutError as error:
                raise ExecutionQueueExpired(
                    "the execution request deadline expired during the provider call"
                ) from error

        try:
            response = await tracked_call(
                self._repository,
                leg.adapter,
                bounded_call,
                operation=operation,
                attribution=attribution,
                request=request,
                limits=self._limits,
                binding=self._binding_of(leg),
                reserve=reserve,
                settle=settle,
                release=release,
                context=rails_context,
                resolve_dispatch=resolve_dispatch,
                timing=timing,
                pre_send=require_deadline,
                fast_resolve_dispatch=(
                    self._authority is None
                    or is_unpatched_method(self._authority, "resolve_dispatch", ExecutionAuthority)
                ),
            )
            # A request-triggered observer runs only after a dispatched,
            # admitted leg succeeded. Denied scopes/plans/capacity never poll.
            await self._schedule_quotas([leg])
            return response
        except LimitStoreUnavailable as error:
            # The telemetry wrapper reports every pre-send refusal as a store
            # failure, which also keeps it out of provider health. A revoked
            # actor or binding found by revalidation keeps its domain type,
            # so transports preserve the actual refusal reason.
            if isinstance(error.__cause__, ExecutionError):
                raise error.__cause__ from None
            raise

    async def _invoke_attempt(
        self,
        leg: _Leg,
        request: SearchRequest | FetchRequest,
        operation: UsageOperation,
        *,
        attribution: ExecutionAttribution,
        candidates: int,
        deadline: float | None = None,
    ) -> SearchResponse | FetchResponse:
        """Run one attempt under its provider client span with request/response events.

        The provider span opens inside the send closure, after queue wait and
        admission, so its duration measures the actual provider operation. The
        span always records the failure before it propagates, so a
        per-credential child stays observable whichever error shape arrives.
        """

        attributes = {
            TraceAttribute.OPERATION: _operation_name(request).value,
            TraceAttribute.PROVIDER: leg.provider,
            TraceAttribute.ROUTING_MODE: request.routing.mode.value,
            TraceAttribute.ROUTING_CANDIDATE_COUNT: candidates,
        }

        async def span_call(target: ProviderAdapter) -> SearchResponse | FetchResponse:
            observable = current_observability()
            with observable.span(
                TraceSpanName.PROVIDER,
                kind=SpanKindName.CLIENT,
                attributes=attributes,
            ) as provider_span:
                provider_span.add_event(
                    TRACE_EVENT_PROVIDER_REQUEST,
                    attributes=_provider_request_event_for_span(request),
                )
                return await self._span_provider_call(provider_span, target, request)

        return await self._tracked_attempt(
            leg,
            request,
            operation,
            span_call,
            attribution=attribution,
            deadline=deadline,
        )

    @staticmethod
    async def _span_provider_call[ResultT](
        provider_span: Any, target: ProviderAdapter, request: SearchRequest | FetchRequest
    ) -> ResultT:
        """Run the provider operation and annotate its span without queue time."""

        response: SearchResponse | FetchResponse
        try:
            if isinstance(request, SearchRequest):
                response = await target.search(request)
            else:
                response = await target.fetch(request)
        except Exception as error:
            provider_span.record_exception(error)
            raise
        provider_span.add_event(
            TRACE_EVENT_PROVIDER_RESPONSE,
            attributes=_provider_response_event_for_span(response),
        )
        return cast(ResultT, response)

    _FAST_PATH_ORIGINALS: ClassVar[dict[str, object]] = {
        "_health_snapshots": _health_snapshots,
        "_leg_quota": _leg_quota,
    }


class _AttemptSeam:
    """One leg's fair-queue and atomic-capacity seam for a single send."""

    def __init__(
        self,
        service: ExecutionService,
        leg: _Leg,
        request: SearchRequest | FetchRequest,
        operation: UsageOperation,
        attribution: ExecutionAttribution,
        *,
        deadline: float | None,
    ) -> None:
        self._service = service
        self._leg = leg
        self._request = request
        self._operation = operation
        self._attribution = attribution
        self._deadline = deadline
        self._rails_context = service._rails_context(leg, request, operation, attribution)
        self._limits = service._limits
        self._auth_mode = self._rails_context.auth_mode
        self._supports_native = self._limits is not None and self._limits.supports(
            leg.provider, self._rails_context.operation, self._auth_mode
        )
        self._repository_limits = service._repository.limits
        self._authority = service._authority
        self._pool_id = leg.pool.id if leg.pool is not None else None

    def hooks(
        self,
    ) -> tuple[
        LimitCallContext,
        Callable[[], Awaitable[Any]],
        Callable[[str], Awaitable[None]],
        Callable[[Any], Awaitable[None]],
        Callable[[str, str], Awaitable[None]],
    ]:
        return (
            self._rails_context,
            self.reserve,
            _noop_settle,
            self.release,
            self.resolve_dispatch,
        )

    async def reserve(self) -> Any:
        """Enter the fair queue, reserve capacity, and recheck live authority."""

        service = self._service
        if service._closed:
            raise ExecutionAuthorityUnavailable("the execution authority is stopped")
        if self._pool_id is None:
            gate = _ADMISSION_GATE.get()
            if gate is not None:
                gate.release()
        reservation: Any = None
        try:
            reservation = await self._granted(self._leg)
            return reservation
        except LimitStoreUnavailable as error:
            raise ExecutionAuthorityUnavailable(
                "the execution authority capacity store is unavailable"
            ) from error
        except BaseException:
            if reservation is not None:
                await asyncio.shield(
                    _release_capacity(reservation, self._repository_limits, self._limits)
                )
            raise

    async def _granted(self, current: _Leg) -> Any:
        if self._pool_id is not None and self._authority is not None:
            policy = self._service._queue_policy(
                current,
                self._request,
                self._operation,
                self._attribution,
                deadline=self._deadline,
            )
            return await self._authority.dispatch(
                pool_id=self._pool_id,
                operation=_operation_code(self._operation),
                policy=policy,
                attempt=lambda grant: self._dispatch_current(current, grant),
            )
        if self._pool_id is not None:
            # Pool capacity must never be dispatched without the one fenced
            # authority; a composition without it fails closed.
            raise ExecutionAuthorityUnavailable(
                "the execution authority is not hosted by this process"
            )
        return await self._dispatch_current(current, None)

    async def _live_leg_check(self, leg: _Leg) -> None:
        """Recheck the complete dispatch-relevant snapshot before one send.

        This is the single final pre-send gate (there is no second, partial
        revalidation path). It re-reads live actor authority, the binding's
        revision and enabled operations, the credential identity/generation,
        the credential's pool link, the pool's status/revision/limits, the
        project allocation revision/limits, and the effective provider
        configuration. A queued call whose policy changed while it waited
        therefore fails closed instead of dispatching a stale plan.
        """

        service = self._service
        operation = _operation_code(self._operation)
        try:
            async with service._repository.session() as session:
                await begin_read_snapshot(session)
                context = await service._live_context_in_session(
                    session, leg.context, self._operation
                )
                if execution_attribution(context) != self._attribution:
                    raise ExecutionNotPermitted("execution is no longer permitted")
                binding = await ProjectBindingRepository(session).get(
                    project_id=context.project_id, binding_id=leg.binding.id
                )
                _require_live_binding(binding, leg, operation)
                credential_id = await self._live_credential(session, context, leg, operation)
                await self._refresh_project_cap(session, context)
                await self._live_pool_check(session, context, leg, operation, credential_id)
        except (
            CredentialStorageUnavailable,
            ProjectStorageUnavailable,
            OperationalError,
        ) as error:
            raise ExecutionStorageUnavailable("the credential store is unavailable") from error
        try:
            config = await effective_config_for_name(service._repository, leg.provider, strict=True)
        except ProviderConfigError as error:
            raise ExecutionError(str(error)) from error
        if config != leg.config or not service._leg_allows(leg, self._request, self._operation):
            raise ExecutionBindingMissing("the provider configuration changed before dispatch")

    async def _live_credential(
        self,
        session: Any,
        context: ProjectContext,
        leg: _Leg,
        operation: CredentialOperation,
    ) -> UUID:
        """Recheck the leg's credential identity, generation, and material; return its id."""

        credentials = self._service._credentials
        usable = await credentials.usable_credential_in_session(
            session,
            project_id=context.project_id,
            credential_id=leg.credential.credential_id,
            operation=operation,
            project_verified_in_session=True,
        )
        if usable is None or usable.generation != leg.credential.generation:
            raise ExecutionBindingMissing("the credential is no longer usable for this attempt")
        material = await credentials.resolve_material_in_session(
            session,
            context,
            usable.id,
            operation=operation,
            expected_generation=usable.generation,
            usable=usable,
        )
        if (
            material is None
            or material.generation != leg.credential.generation
            or material.token_generation != leg.credential.token_generation
            or material.secret.get_secret_value() != leg.credential.secret.get_secret_value()
        ):
            raise ExecutionBindingMissing("the credential material changed before dispatch")
        return usable.id

    async def _refresh_project_cap(self, session: Any, context: ProjectContext) -> None:
        """Push the project's current strictest concurrency cap to the authority."""

        project_allocations = await PoolAllocationRepository(session).list_for_project(
            project_id=context.project_id
        )
        caps = [
            allocation.max_concurrency
            for allocation in project_allocations
            if allocation.max_concurrency is not None
        ]
        authority = self._service._authority
        if authority is not None:
            authority.update_project_cap(context.project_id, min(caps) if caps else None)

    async def _live_pool_check(
        self,
        session: Any,
        context: ProjectContext,
        leg: _Leg,
        operation: CredentialOperation,
        credential_id: UUID,
    ) -> None:
        """Recheck the credential's pool link, the pool row, and the project allocation."""

        pools = UpstreamPoolRepository(session)
        link = await pools.pool_for_credential(credential_id=credential_id, operation=operation)
        if leg.pool is None:
            if link is not None:
                raise ExecutionBindingMissing("the provider configuration changed before dispatch")
            return
        if link is None or link.pool_id != leg.pool.id:
            raise ExecutionBindingMissing("the provider configuration changed before dispatch")
        pool = await pools.get_pool(account_id=self._service._account_id, pool_id=leg.pool.id)
        if pool is None or pool.status is not PoolStatus.ACTIVE or pool != leg.pool:
            raise ExecutionBindingMissing("the provider configuration changed before dispatch")
        allocation = await PoolAllocationRepository(session).get(
            project_id=context.project_id,
            pool_id=leg.pool.id,
            operation=operation,
        )
        if allocation != leg.allocation:
            raise ExecutionBindingMissing("the provider configuration changed before dispatch")
        _check_allocation_scope(allocation, leg.allocation_scope)

    async def _dispatch_slow(self, current: _Leg, grant: DispatchGrant | None) -> Any:
        reservation: Any = None
        try:
            await self._live_leg_check(current)
            self._require_deadline()
            reservation = await self._reserve_current(current, grant)
            reservation = await self._reserve_budget(current, reservation)
            if self._service._deadline_passed(self._deadline):
                await self.release(reservation)
                raise ExecutionQueueExpired(
                    "the execution queue wait bound expired before dispatch"
                )
            await self._record_dispatch(current, _attempt_id(reservation), reservation)
            if self._service._deadline_passed(self._deadline):
                await self.release(reservation)
                await self.resolve_dispatch(_attempt_id(reservation), "failed")
                raise ExecutionQueueExpired(
                    "the execution request deadline expired before the provider call"
                )
            if grant is not None and reservation is not None:
                return _GrantedReservation(
                    reservation,
                    grant,
                    dispatch_project_id=(
                        self._attribution.project_id if self._pool_id is not None else None
                    ),
                )
            if grant is not None:
                grant.finish()
            return reservation
        except BaseException:
            if reservation is not None:
                await asyncio.shield(self.release(reservation))
            raise

    async def _dispatch_current(self, current: _Leg, grant: DispatchGrant | None) -> Any:
        completed = False
        try:
            if self._service._closed:
                raise ExecutionAuthorityUnavailable("the execution authority is stopped")
            if can_fast_dispatch(self):
                handled, fast_res = await try_fast_dispatch(
                    self,
                    current,
                    grant,
                    action=_execute_action(self._operation),
                    price_lookup=request_price,
                )
                if handled:
                    completed = True
                    return fast_res
            result = await self._dispatch_slow(current, grant)
            completed = True
            return result
        finally:
            if grant is not None:
                grant.started.set()
                if not completed:
                    grant.finish()

    def _require_deadline(self) -> None:
        """Refuse dispatch when the logical request deadline already passed."""

        if self._service._deadline_passed(self._deadline):
            raise ExecutionQueueExpired("the execution request deadline expired before dispatch")

    async def _reserve_current(self, current: _Leg, grant: DispatchGrant | None) -> Any:
        if grant is not None:
            add_queue_wait(grant.queue_wait_ms)
        self._require_deadline()
        spec = self._service._strict_spec(
            current, self._request, self._operation, self._attribution
        )
        attempt_id = uuid4().hex
        attempt_context = self._service._rails_context(
            current,
            self._request,
            self._operation,
            self._attribution,
            attempt_id=attempt_id,
        )
        reservation = await self._admit(current, attempt_context, spec, attempt_id)
        return reservation

    async def _reserve_budget(self, current: _Leg, reservation: Any) -> Any:
        scope = current.allocation_scope
        if scope is None or scope.key_pool_id is None:
            return reservation
        records = self._limits.records if self._limits is not None else provider_limit_defaults()
        record = next(
            (
                item
                for item in records
                if item.provider == current.provider
                and item.operation == self._rails_context.operation
                and item.auth_mode == self._auth_mode
            ),
            None,
        )
        price = None if record is None else request_price(record, self._request)
        if price is None or price == 0:
            return reservation
        cost = price_micros(price)
        task = asyncio.create_task(self._commit_budget(scope.key_pool_id, cost))
        try:
            allowed, window = await asyncio.shield(task)
        except asyncio.CancelledError:
            # Commit must finish before deciding whether an unsent debit exists.
            try:
                allowed, window = await task
                if allowed and window is not None:
                    await asyncio.shield(
                        self._refund_budget(
                            _BudgetReservation(reservation, scope.key_pool_id, cost, window)
                        )
                    )
            except Exception:
                logger.exception("Could not refund a cancelled budget reservation")
            raise
        if not allowed:
            raise local_funds_denial(
                current.provider,
                operation=_limit_operation(self._operation),
                reasons=["budget_exhausted"],
            )
        if window is None:
            return reservation
        return _BudgetReservation(
            reservation,
            scope.key_pool_id,
            cost,
            window,
            record=record,
            repository=self._service._repository,
        )

    async def _commit_budget(self, pool_id: UUID, cost: int) -> tuple[bool, str | None]:
        async with self._service._repository.session() as session:
            result = await reserve_with_window(session, pool_id, cost)
            await session.commit()
        return result

    async def _admit(
        self,
        current: _Leg,
        attempt_context: LimitCallContext,
        spec: StrictAttemptSpec | None,
        attempt_id: str,
    ) -> Any:
        limits = self._limits
        if self._supports_native:
            assert limits is not None
            return await limits.admit_attempt(attempt_context, spec)
        if spec is None:
            return None
        strict = await self._repository_limits.reserve_strict(
            attempt_id=attempt_id,
            provider=self._leg.provider,
            operation=_limit_operation(self._operation),
            auth_mode=self._auth_mode,
            spec=spec,
        )
        if strict.state != "reserved":
            raise ExecutionError(
                "the capacity reservation replayed as settled; a fresh attempt is required"
            )
        return _AttemptCapacity(
            attempt_id=attempt_id,
            admission=None,
            strict=strict,
            repository_limits=self._repository_limits,
        )

    async def _record_dispatch(self, current: _Leg, attempt_id: str, reservation: Any) -> None:
        if self._pool_id is None or self._authority is None or reservation is None:
            return
        await self._authority.record_dispatch(
            attempt_id=attempt_id,
            request_id=(
                current_observability().current_trace_id() or self._attribution.project_id.hex
            ),
            project_id=self._attribution.project_id,
            pool_id=self._pool_id,
            operation=_operation_code(self._operation),
            actor_type=self._attribution.actor_type,
            actor_id=self._attribution.actor_id,
            credential_id=current.credential.credential_id,
            binding_id=current.binding.id,
        )

    async def release(self, reservation: Any) -> None:
        """Undo a reservation proven never to reach the vendor."""

        budget = reservation.inner if isinstance(reservation, _GrantedReservation) else reservation
        try:
            if isinstance(budget, _BudgetReservation) and not budget.refunded:
                await self._refund_budget(budget)
        finally:
            await _release_capacity(reservation, self._repository_limits, self._limits)

    async def _refund_budget(self, budget: _BudgetReservation) -> None:
        async with self._service._repository.session() as session:
            await release_pool_budget(
                session, budget.pool_id, budget.cost, window_start=budget.window
            )
            await session.commit()
        budget.refunded = True

    async def resolve_dispatch(self, attempt_id: str, outcome: str) -> None:
        """Resolve the authority recovery record after the attempt settles."""

        if self._pool_id is not None and self._authority is not None:
            await self._authority.resolve_dispatch(
                project_id=self._attribution.project_id,
                attempt_id=attempt_id,
                outcome=outcome,
            )

    _FAST_PATH_ORIGINALS: ClassVar[dict[str, object]] = {
        "_commit_budget": _commit_budget,
        "_record_dispatch": _record_dispatch,
    }


def _usable_selected(
    usable: CredentialInstanceRead,
    providers: frozenset[str] | None,
    expected_generation: int | None,
) -> bool:
    """Return whether a usable credential serves this resolution.

    A resolution pinned to a ranked generation fails closed when the
    credential rotated; a provider outside the request subset or without a
    registered adapter factory is skipped.
    """

    if expected_generation is not None and usable.generation != expected_generation:
        raise ExecutionBindingMissing("the credential changed before dispatch")
    if providers is not None and usable.provider_type not in providers:
        return False
    return adapter_factory(usable.provider_type) is not None


__all__ = [
    "ExecutionAllFailed",
    "ExecutionAuthorityUnavailable",
    "ExecutionBindingMissing",
    "ExecutionError",
    "ExecutionNotPermitted",
    "ExecutionRequestInvalid",
    "ExecutionService",
    "ExecutionStorageUnavailable",
]
