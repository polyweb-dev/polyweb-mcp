"""Execution plan legs: resolved bindings, the leg chain, adapter leases, and fanout outcomes.

A leg is one dispatchable project binding bound to a usable credential, its
pool/allocation snapshot, the effective provider configuration, and a lease on
the credential's cached adapter. :class:`_LegChain` resolves ranked candidates
into legs one at a time, :class:`CredentialAdapterCache` owns the per-credential
adapters those legs borrow, and the fanout helpers fold per-leg outcomes into
the fusion waterfall. Nothing here reads policy or reserves capacity; the
execution service supplies resolution through :class:`_LegResolver`.
"""

from __future__ import annotations

import asyncio
import hashlib
import time
from collections.abc import Callable, Coroutine, Mapping, Sequence
from contextlib import suppress
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any, Protocol, cast, runtime_checkable
from uuid import UUID

from pydantic import SecretStr

from polyweb.adapters.base import ProviderAdapter
from polyweb.configuration.provider_config import ProviderConfig, system_support_mask
from polyweb.infrastructure import observability as _obs
from polyweb.infrastructure.encrypted_store import EncryptedDbSecretStore
from polyweb.infrastructure.observability import (
    ObservabilityRuntime,
    _payload_capture_allowed,
    current_observability,
)
from polyweb.infrastructure.resilience import ProviderOperationError
from polyweb.infrastructure.trace_payloads import (
    _aggregate_failure_billing,
    _annotate_root,
    _annotate_root_error,
    _failure_billing,
    _operation_name,
    _request_attributes,
    _request_is_zdr,
)
from polyweb.models.budget_period import budget_denial_detail
from polyweb.models.contracts import (
    AGGREGATED_PROVIDER,
    CostSource,
    FetchRequest,
    FetchResponse,
    HealthStatus,
    ProviderHealth,
    ProviderTraceItem,
    QuotaSnapshot,
    RoutingConfigResponse,
    RoutingMode,
    RoutingPreference,
    SearchRequest,
    SearchResponse,
    SearchResult,
    UnitKind,
    UsageCost,
    UsageEvent,
    UsageOperation,
    UsageStatus,
)
from polyweb.models.credentials import CredentialOperation
from polyweb.models.execution_failures import (
    ExecutionBindingMissing,
    ExecutionError,
    ExecutionNotPermitted,
    ExecutionQueueExpired,
    ExecutionRequestInvalid,
    missing_pool_detail,
    provider_disabled_error,
    unusable_credential_detail,
)
from polyweb.models.observability import TraceAttribute, TraceSpanName
from polyweb.models.projects import (
    CredentialInstanceRead,
    PermissionAction,
    ProjectContext,
    ProjectStatus,
)
from polyweb.models.provider_access import ALL_BITS, is_operation_enabled
from polyweb.models.provider_limits import (
    AuthMode,
    LimitDeniedError,
    LimitOperation,
    SyncResult,
    local_funds_denial,
)
from polyweb.models.provider_names import ProviderName
from polyweb.models.schema_enums import PoolStatus
from polyweb.persistence.bindings import StoredBinding
from polyweb.persistence.fast_reads import FastLegSnapshot
from polyweb.persistence.pools import StoredAllocation, StoredPool
from polyweb.services.authorization import ScopedAuthorizationService
from polyweb.services.credentials import ResolvedCredential
from polyweb.services.execution_authority import AdmissionReservation
from polyweb.services.execution_capacity import (
    _allocation_scope,
    _AllocationScope,
    _PoolPlacement,
)
from polyweb.services.execution_scope import execution_attribution
from polyweb.services.monitoring import (
    ProviderTiming,
    _adapter_auth_mode,
    _terminal_quota_402,
    failed_attempt_cost,
    is_observed_402_exhaustion,
    resolve_response_usage,
)
from polyweb.services.scrapecreators_routing import (
    scrapecreators_failover_action,
    validate_scrapecreators_routing,
)


class _LegResolver(Protocol):
    """The execution-service resolution steps a :class:`_LegChain` drives."""

    async def _resolve_leg(
        self,
        context: ProjectContext,
        binding: StoredBinding,
        operation: CredentialOperation,
        *,
        project_max_concurrency: int | None,
        expected_generation: int,
        prefetched_leg: FastLegSnapshot | None = None,
    ) -> _Leg | None: ...

    def _leg_allows(
        self, leg: _Leg, request: SearchRequest | FetchRequest, operation: UsageOperation
    ) -> bool: ...

    async def _candidate_blocked(self, leg: _Leg, health: ProviderHealth | None) -> bool: ...


_DEFAULT_ADAPTER_CACHE_SIZE = 32
_DEFAULT_PREPARE_BACKOFF_BASE_SECONDS = 1.0
_DEFAULT_PREPARE_BACKOFF_MAX_SECONDS = 60.0
_DEFAULT_PREPARE_BACKOFF_AFTER = 2


#: Adapter cache identity: provider, credential, credential generation,
#: OAuth token generation (0 for API keys), and transport config.
_AdapterKey = tuple[str, UUID, int, int, str]
type _Req = SearchRequest | FetchRequest
type _Item = _Leg | _FanoutLegOutcome


def _terminal_out_of_credits(exc: BaseException) -> ProviderOperationError | None:
    """Return the terminal vendor out-of-credits error, else ``None``.

    The vendor 402 normalizes to ``quota_exhausted`` with ``status_code=402``
    and ``retryable=False``; only that exact shape is a terminal transport,
    never classified as rate limiting or a generic failure.
    """

    if not _terminal_quota_402(exc):
        return None
    return cast(ProviderOperationError, exc)


def _escapes_fanout(exc: BaseException) -> bool:
    """Return whether one fanout leg failure must abort the whole request.

    A terminal vendor out-of-Credits 402 keeps its pre-binding contract, and a
    revoked actor authority applies to every leg of the request, so neither is
    folded into a handled per-leg outcome.
    """

    return isinstance(exc, ExecutionNotPermitted) or _terminal_out_of_credits(exc) is not None


def _operation_code(operation: UsageOperation) -> CredentialOperation:
    """Return the credential-operation name of a usage operation."""

    return CredentialOperation(operation.value)


@dataclass
class _AdmissionGate:
    """Per-project admission order gate released when the queue admits work."""

    lock: asyncio.Lock
    started_at: float
    released: bool = False
    on_release: Callable[[], None] | None = None
    admission_key: tuple[str, UUID, UUID] | None = None
    payload_bytes: int | None = None

    def release(self) -> None:
        if not self.released:
            self.released = True
            if self.on_release is not None:
                self.on_release()
            self.lock.release()


_ADMISSION_GATE: ContextVar[_AdmissionGate | None] = ContextVar(
    "polyweb_admission_gate", default=None
)
_RETRY_NOT_BEFORE: ContextVar[float | None] = ContextVar("polyweb_retry_not_before", default=None)


def _release_admission_reservation(reservation: AdmissionReservation | None) -> None:
    """Release an optional authority admission reservation."""

    if reservation is not None:
        reservation.release()


async def _acquire_admission_lock(
    lock: asyncio.Lock,
    timeout: float,
    reservation: AdmissionReservation | None,
) -> None:
    """Acquire ``lock`` within ``timeout``, releasing ``reservation`` on failure."""

    try:
        await asyncio.wait_for(lock.acquire(), timeout=timeout)
    except TimeoutError as error:
        _release_admission_reservation(reservation)
        raise ExecutionQueueExpired(
            "the execution admission wait bound expired before dispatch"
        ) from error
    except BaseException:
        _release_admission_reservation(reservation)
        raise


def _execute_action(operation: UsageOperation | CredentialOperation) -> PermissionAction:
    """Return the project permission that authorizes one execution operation."""

    if operation.value == UsageOperation.SEARCH.value:
        return PermissionAction.SEARCH_EXECUTE
    return PermissionAction.FETCH_EXECUTE


def _apply_keenable_rail(
    limits: Any, credential: ResolvedCredential, adapter: ProviderAdapter
) -> None:
    """Record one Keenable credential's auth-mode rail on the limits service."""

    if limits is None or credential.provider_type != ProviderName.KEENABLE.value:
        return
    limits.apply_keenable_auth_mode(
        _adapter_auth_mode(adapter), credential_id=credential.credential_id
    )


def _clear_keenable_rail(limits: Any, provider: str, credential_id: UUID) -> None:
    """Forget one Keenable credential's recorded rail on the limits service."""

    if limits is None or provider != ProviderName.KEENABLE.value:
        return
    clear = getattr(limits, "clear_keenable_auth_mode", None)
    if callable(clear):
        clear(credential_id)


def _finalize_adapter_lease(
    cache: CredentialAdapterCache,
    limits: Any,
    credential: ResolvedCredential,
    token_generation: int,
    key: _AdapterKey,
    lease: _AdapterLease,
) -> _AdapterLease:
    """Retire superseded entries after preparation and record active provider rails."""

    if lease.prepared:
        cache.retire_other_configs(
            credential.provider_type, credential.credential_id, credential.generation, key
        )
        cache.retire_other_generations(credential.credential_id, credential.generation, key)
        cache.retire_other_tokens(credential.credential_id, token_generation, key)
    _apply_keenable_rail(limits, credential, lease.adapter)
    return lease


def _observation_pool_base(limits: Any, provider: str, auth_mode: str) -> str | None:
    """Return the catalog native pool ID matching one credential's auth mode."""

    rail = AuthMode.KEYLESS if auth_mode == "keyless" else AuthMode.KEYED
    return cast(str | None, limits.observation_pool_id(provider, rail))


def _sync_skipped(provider: str, now: datetime, reason: str) -> SyncResult:
    """Return one skipped usage sync with a stable, user-mappable reason."""

    return SyncResult(provider=provider, status="skipped", observed_at=now, reason=reason)


def _config_fingerprint(config: ProviderConfig | None) -> str:
    """Return a stable identity of the transport-relevant provider config."""

    if config is None:
        return "default"
    return hashlib.sha256(config.model_dump_json().encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class _Leg:
    """One dispatchable plan leg: project binding to a usable credential."""

    binding: StoredBinding
    credential: ResolvedCredential
    pool: StoredPool | None
    allocation: StoredAllocation | None
    config: ProviderConfig
    lease: _AdapterLease
    context: ProjectContext
    #: Strictest project concurrency across every pool/operation allocation.
    project_max_concurrency: int | None = None
    allocation_scope: _AllocationScope | None = None
    prefetched_quota: QuotaSnapshot | None = None
    quota_prefetched: bool = False
    #: Raw ``provider.<name>`` value_json captured when ``config`` was resolved.
    config_raw: str | None = None

    @property
    def adapter(self) -> ProviderAdapter:
        return self.lease.adapter

    @property
    def provider(self) -> str:
        """Return the provider type the leg calls (the adapter's registry key)."""

        return self.credential.provider_type

    @property
    def binding_id(self) -> UUID:
        return self.binding.id

    @property
    def supports_search(self) -> bool:
        return self.adapter.capabilities.search

    @property
    def supports_fetch(self) -> bool:
        return self.adapter.capabilities.fetch


@dataclass(frozen=True)
class _Candidate:
    """One enabled, usable binding ranked before its credential material loads."""

    binding: StoredBinding
    provider: str
    credential_id: UUID
    credential_generation: int
    config: ProviderConfig
    health: ProviderHealth | None
    prefetched_leg: FastLegSnapshot | None = None
    pool_active: bool = True


class _LegChain:
    """Resolve ranked candidates into dispatchable legs one at a time.

    The chain is a daisy chain: while one attempt runs, :meth:`prefetch`
    resolves the next qualifying candidate, so a fallback is ready the moment
    the attempt fails. Only one resolution runs at a time. Candidates that do
    not qualify are released immediately; the counters keep the facts the
    original all-legs planner used to choose its refusal message.
    """

    def __init__(
        self,
        service: _LegResolver,
        candidates: Sequence[_Candidate],
        request: SearchRequest | FetchRequest,
        operation: UsageOperation,
        context: ProjectContext,
        project_max_concurrency: int | None,
        verified_blocked: dict[UUID, bool] | None = None,
        verified_denials: dict[UUID, LimitDeniedError] | None = None,
    ) -> None:
        self._service = service
        self._candidates = list(candidates)
        self._next_index = 0
        self._request = request
        self._operation = operation
        self._context = context
        self.failed: list[BaseException] = []
        self.attempts: list[_FanoutLegOutcome] = []
        self._project_max_concurrency = project_max_concurrency
        self._verified_blocked: dict[UUID, bool] = (
            verified_blocked if verified_blocked is not None else {}
        )
        self._verified_denials: dict[UUID, LimitDeniedError] = (
            verified_denials if verified_denials is not None else {}
        )
        self._first_denial: LimitDeniedError | None = None
        self._non_402_blocked = False
        self._legs: list[_Leg] = []
        self._prefetch: asyncio.Task[_Leg | None] | None = None
        self.skip_upstream_pools: set[UUID] = set()
        self.skip_providers: set[str] = set()
        self.skip_credentials: set[UUID] = set()
        self.resolved = 0
        self.capable = 0
        self.pinned_capable = 0

    @property
    def exhausted(self) -> bool:
        return self._next_index >= len(self._candidates)

    def leg_skipped(self, leg: _Leg) -> bool:
        """Return whether ``leg`` belongs to a provider, credential, or pool skipped on failover."""

        if leg.provider in self.skip_providers:
            return True
        if self.skip_credentials:
            cred = getattr(leg, "credential", None)
            if cred is not None and cred.credential_id in self.skip_credentials:
                return True
        return (
            leg.provider == ProviderName.SCRAPECREATORS.value
            and leg.pool is not None
            and leg.pool.id in self.skip_upstream_pools
        )

    async def next(self) -> _Leg | None:
        """Return the next qualifying leg in rank order, or ``None``."""

        service = self._service
        pinned = self._request.routing.binding_id
        while not self.exhausted:
            candidate = self._candidates[self._next_index]
            self._next_index += 1
            if (
                candidate.provider in self.skip_providers
                or candidate.credential_id in self.skip_credentials
            ):
                continue
            leg = await service._resolve_leg(
                self._context,
                candidate.binding,
                _operation_code(self._operation),
                project_max_concurrency=self._project_max_concurrency,
                expected_generation=candidate.credential_generation,
                prefetched_leg=candidate.prefetched_leg,
            )
            if leg is None:
                continue
            self.resolved += 1
            if not service._leg_allows(leg, self._request, self._operation):
                leg.lease.release()
                continue
            self.capable += 1
            if pinned is not None and leg.binding.id != pinned:
                leg.lease.release()
                continue
            self.pinned_capable += 1
            if self.leg_skipped(leg):
                leg.lease.release()
                continue
            blocked, denial = await _check_block_state(
                self._verified_blocked,
                self._verified_denials,
                service,
                leg,
                candidate.health,
                self._operation,
            )
            if blocked:
                if denial is not None:
                    if self._first_denial is None:
                        self._first_denial = denial
                else:
                    self._non_402_blocked = True
                leg.lease.release()
                continue
            self._legs.append(leg)
            return leg
        return None

    def prefetch(self) -> None:
        """Start resolving the next qualifying leg in the background."""

        if self._prefetch is None and not self.exhausted:
            self._prefetch = asyncio.create_task(self.next())

    async def following(self) -> _Leg | None:
        """Return the prefetched leg, or ``None`` when no prefetch was started."""

        task, self._prefetch = self._prefetch, None
        return None if task is None else await task

    def missing_error(self) -> ExecutionBindingMissing | LimitDeniedError:
        """Rebuild the original planner's refusal once every candidate failed."""

        if self._first_denial is not None and not self._non_402_blocked:
            return self._first_denial
        preference = self._request.routing
        required = preference.mode is RoutingMode.REQUIRE and bool(preference.providers)
        if self.resolved == 0:
            if self._candidates:
                # Ranked candidates existed but none resolved to a leg: the
                # project holds bindings whose credentials cannot load
                # (e.g. an OAuth grant disconnected or expired), so pool
                # guidance would mislead — name the credential instead.
                providers = [candidate.provider for candidate in self._candidates]
                return ExecutionBindingMissing(unusable_credential_detail(providers))
            return ExecutionBindingMissing(
                missing_pool_detail(preference.providers if required else ())
            )
        if preference.binding_id is not None and self.capable and not self.pinned_capable:
            return ExecutionBindingMissing(
                "the pinned binding is not enabled and usable for this project"
            )
        if (
            self.capable == 0
            and self._candidates
            and all(not c.config.enabled for c in self._candidates)
        ):
            return provider_disabled_error([c.provider for c in self._candidates])
        return ExecutionBindingMissing(
            "no required provider is eligible: " + ", ".join(sorted(preference.providers))
            if required
            else f"no eligible provider is available for {self._operation.value}"
        )

    async def aclose(self) -> None:
        """Finish any prefetch, then return every resolved adapter lease."""

        task, self._prefetch = self._prefetch, None
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)
        _release_legs(self._legs)


class _AdapterLease:
    """One request's borrow of a cached adapter.

    Releasing the last lease of a retired entry closes the adapter, so a
    config rewrite or credential generation change can stop new requests from
    using an obsolete adapter without closing one that is still in flight.
    """

    __slots__ = ("_cache", "_entry", "_key", "_released", "adapter", "prepared")

    def __init__(
        self,
        cache: CredentialAdapterCache,
        key: _AdapterKey,
        entry: _CacheEntry,
        *,
        prepared: bool = False,
    ) -> None:
        self._cache = cache
        self._key = key
        self._entry = entry
        self.adapter = entry.adapter
        self.prepared = prepared
        self._released = False

    def release(self) -> None:
        if self._released:
            return
        self._released = True
        self._cache.release(self._key, self._entry)


class _CacheEntry:
    __slots__ = ("active", "adapter", "ready", "retired", "retry_at", "settled")

    def __init__(self, adapter: ProviderAdapter) -> None:
        self.adapter = adapter
        self.active = 0
        self.retired = False
        self.ready: asyncio.Task[None] | None = None
        self.retry_at: float | None = None
        self.settled = False

    def preparation_failed(self) -> bool:
        """Return whether this entry's preparation ended with an error."""

        ready = self.ready
        return (
            ready is not None
            and ready.done()
            and not ready.cancelled()
            and ready.exception() is not None
        )

    def needs_retry(self, now: float) -> bool:
        """Return whether a failed preparation is due to be retried."""

        if not self.preparation_failed():
            return False
        return self.retry_at is None or now >= self.retry_at


class CredentialAdapterCache:
    """Per-credential adapter cache keyed by provider, credential, generation, config.

    Circuit breakers, cooldowns, and quota caches live on the adapter
    instance, so keying the cache by credential identity and generation
    isolates one credential's failures from an unrelated credential and picks
    up its rotation without a restart. The effective transport configuration
    is part of the key, so a dev-to-prod Tavily rail or a changed PAYGO mode
    builds a fresh adapter instead of serving the old one. Retired entries
    stay open until their last lease releases, preserving in-flight
    correctness; the bounded LRU only retires idle adapters early.
    """

    def __init__(
        self,
        max_entries: int = _DEFAULT_ADAPTER_CACHE_SIZE,
        *,
        prepare_backoff_base: float = _DEFAULT_PREPARE_BACKOFF_BASE_SECONDS,
        prepare_backoff_max: float = _DEFAULT_PREPARE_BACKOFF_MAX_SECONDS,
        prepare_backoff_after: int = _DEFAULT_PREPARE_BACKOFF_AFTER,
        clock: Callable[[], float] = time.monotonic,
        on_evict: Callable[[str, UUID], None] | None = None,
    ) -> None:
        self._lock = asyncio.Lock()
        self._max_entries = max(1, max_entries)
        self._prepare_backoff_base = max(0.0, float(prepare_backoff_base))
        self._prepare_backoff_max = max(0.0, float(prepare_backoff_max))
        self._prepare_backoff_after = max(1, prepare_backoff_after)
        self._clock = clock
        self._on_evict = on_evict
        self._entries: dict[_AdapterKey, _CacheEntry] = {}
        self._order: list[_AdapterKey] = []
        self._closing: set[asyncio.Task[None]] = set()
        self._draining: list[_CacheEntry] = []
        self._prepare_failures: dict[_AdapterKey, int] = {}

    async def lease(
        self,
        key: _AdapterKey,
        builder: Callable[[], ProviderAdapter],
        prepare: Callable[[ProviderAdapter], Coroutine[Any, Any, None]] | None = None,
    ) -> _AdapterLease:
        """Lease the entry of ``key``, building and preparing it once when absent.

        ``prepare`` runs once per built adapter, outside the cache lock. Every
        lease of that entry waits for it, so no request uses an adapter before
        its saved quota state is restored. A failed preparation does not fail
        the request: the first failure retires the entry so the next lease
        retries immediately; repeated failures keep the unprepared adapter
        cached until a bounded exponential backoff expires, spacing retries
        while requests proceed. A retired entry is never leased again.
        """

        fast = self._try_fast_lease(key)
        if fast is not None:
            return fast
        async with self._lock:
            lease, entry, ready = self._acquire_locked(key, builder, prepare)
        if ready is not None and not ready.done():
            try:
                await asyncio.shield(ready)
            except Exception:
                self._settle_preparation(key, entry)
            except BaseException:
                lease.release()
                raise
            else:
                self._settle_preparation(key, entry)
        return lease

    def _try_fast_lease(self, key: _AdapterKey) -> _AdapterLease | None:
        if self._lock.locked():
            return None
        entry = self._entries.get(key)
        if entry is None:
            return None
        self._settle_preparation(key, entry)
        if (
            entry.retired
            or (entry.ready is not None and not entry.ready.done())
            or entry.needs_retry(self._clock())
        ):
            return None
        if self._order and self._order[-1] != key:
            with suppress(ValueError):
                self._order.remove(key)
            self._order.append(key)
        entry.active += 1
        return _AdapterLease(self, key, entry, prepared=False)

    def _acquire_locked(
        self,
        key: _AdapterKey,
        builder: Callable[[], ProviderAdapter],
        prepare: Callable[[ProviderAdapter], Coroutine[Any, Any, None]] | None,
    ) -> tuple[_AdapterLease, _CacheEntry, asyncio.Task[None] | None]:
        entry = self._entries.get(key)
        if entry is not None:
            self._settle_preparation(key, entry)
            if not entry.retired and entry.needs_retry(self._clock()):
                self._retire_entry(key, entry)
        created = entry is None or entry.retired
        if created:
            entry = _CacheEntry(builder())
            if prepare is not None:
                ready_task = asyncio.get_running_loop().create_task(prepare(entry.adapter))
                entry.ready = ready_task
                ready_task.add_done_callback(
                    lambda _task, _key=key, _entry=entry: self._settle_preparation(_key, _entry)
                )
            self._entries[key] = entry
        assert entry is not None
        with suppress(ValueError):
            self._order.remove(key)
        self._order.append(key)
        entry.active += 1
        self._trim_locked()
        ready = entry.ready
        prepared = created or (ready is not None and not ready.done())
        return _AdapterLease(self, key, entry, prepared=prepared), entry, ready

    def _settle_preparation(self, key: _AdapterKey, entry: _CacheEntry) -> None:
        """Record one completed preparation outcome idempotently."""

        ready = entry.ready
        if entry.settled or ready is None or not ready.done():
            return
        entry.settled = True
        if ready.cancelled():
            return
        exc = ready.exception()
        if entry.retired or self._entries.get(key) is not entry:
            return
        if exc is None:
            self._prepare_failures.pop(key, None)
            entry.retry_at = None
            return
        failures = self._record_prepare_failure(key)
        delay = self._prepare_retry_delay(failures)
        if delay <= 0.0:
            self._retire_entry(key, entry)
        else:
            entry.retry_at = self._clock() + delay

    def _record_prepare_failure(self, key: _AdapterKey) -> int:
        failures = self._prepare_failures.pop(key, 0) + 1
        self._prepare_failures[key] = failures
        if len(self._prepare_failures) > self._max_entries:
            for stale_key in list(self._prepare_failures):
                if len(self._prepare_failures) <= self._max_entries:
                    break
                if stale_key != key and stale_key not in self._entries:
                    self._prepare_failures.pop(stale_key, None)
        return failures

    def _prepare_retry_delay(self, failures: int) -> float:
        if failures < self._prepare_backoff_after:
            return 0.0
        if self._prepare_backoff_base <= 0.0 or self._prepare_backoff_max <= 0.0:
            return 0.0
        if self._prepare_backoff_base >= self._prepare_backoff_max:
            return self._prepare_backoff_max
        exponent = failures - self._prepare_backoff_after
        if exponent >= 60:
            return self._prepare_backoff_max
        return min(self._prepare_backoff_max, self._prepare_backoff_base * float(1 << exponent))

    def _forget_failures(self, predicate: Callable[[_AdapterKey], bool]) -> None:
        for key in list(self._prepare_failures):
            if predicate(key):
                self._prepare_failures.pop(key, None)

    def serves(self, key: _AdapterKey, adapter: ProviderAdapter) -> bool:
        """Return whether ``adapter`` is the live, not retired adapter of ``key``."""

        entry = self._entries.get(key)
        return entry is not None and entry.adapter is adapter and not entry.retired

    def live_adapters(self, credential_ids: set[UUID]) -> list[tuple[UUID, int, ProviderAdapter]]:
        return [
            (k[1], k[2], e.adapter)
            for k, e in list(self._entries.items())
            if not e.retired and k[1] in credential_ids
        ]

    def release(self, key: _AdapterKey, entry: _CacheEntry) -> None:
        entry.active = max(0, entry.active - 1)
        if entry.retired and entry.active == 0:
            self._drop(key, entry)
        self._trim_locked()

    def retire_credentials(self, credential_ids: set[UUID]) -> None:
        """Retire every adapter of these credentials, so the next lease rebuilds it.

        A rebuilt adapter restores its quota state from the database, which
        clears an in-memory block that a newer stored record replaced.
        """

        for key in list(self._entries):
            if key[1] in credential_ids:
                self._retire_entry(key)
        self._forget_failures(lambda key: key[1] in credential_ids)

    def retire_other_configs(
        self, provider: str, credential_id: UUID, generation: int, keep: _AdapterKey
    ) -> None:
        """Retire adapter entries of one credential/generation with another config."""

        for key in list(self._entries):
            if key == keep or key[:3] != (provider, credential_id, generation):
                continue
            self._retire_entry(key)
        self._forget_failures(
            lambda key: key != keep and key[:3] == (provider, credential_id, generation)
        )

    def retire_other_generations(
        self, credential_id: UUID, generation: int, keep: _AdapterKey
    ) -> None:
        """Retire every older generation adapter of one credential."""

        for key in list(self._entries):
            if key == keep or key[1] != credential_id or key[2] == generation:
                continue
            self._retire_entry(key)
        self._forget_failures(
            lambda key: key != keep and key[1] == credential_id and key[2] != generation
        )

    def retire_other_tokens(
        self, credential_id: UUID, token_generation: int, keep: _AdapterKey
    ) -> None:
        """Retire adapters built for an older OAuth token generation."""

        for key in list(self._entries):
            if key == keep or key[1] != credential_id or key[3] == token_generation:
                continue
            self._retire_entry(key)
        self._forget_failures(
            lambda key: key != keep and key[1] == credential_id and key[3] != token_generation
        )

    def _retire_entry(self, key: _AdapterKey, entry: _CacheEntry | None = None) -> None:
        entry = entry if entry is not None else self._entries.get(key)
        if entry is None or entry.retired:
            return
        entry.retired = True
        if entry.active == 0:
            self._drop(key, entry)
        else:
            self._draining.append(entry)

    def _drop(self, key: _AdapterKey, entry: _CacheEntry) -> None:
        """Forget one retired, idle entry and close its adapter in the background."""

        if self._entries.get(key) is entry:
            self._entries.pop(key, None)
            with suppress(ValueError):
                self._order.remove(key)
        with suppress(ValueError):
            self._draining.remove(entry)
        self._retire(entry)
        self._notify_evict(key[0], key[1])

    def _notify_evict(self, provider: str, credential_id: UUID) -> None:
        """Notify ``on_evict`` once no live entry for ``(provider, credential_id)`` remains."""

        if self._on_evict is None:
            return
        if any(
            entry_key[0] == provider and entry_key[1] == credential_id and not entry.retired
            for entry_key, entry in self._entries.items()
        ):
            return
        self._on_evict(provider, credential_id)

    def _trim_locked(self) -> None:
        while len(self._order) > self._max_entries:
            calm = next(
                (
                    key
                    for key in self._order
                    if self._entries.get(key) is not None and self._entries[key].active == 0
                ),
                None,
            )
            if calm is None:
                return
            self._prepare_failures.pop(calm, None)
            self._retire_entry(calm)

    def _retire(self, entry: _CacheEntry) -> None:
        """Cancel an unfinished preparation and close the adapter in the background.

        The close task waits for the cancelled preparation, so it can never
        record quota state for a retired key, and ``aclose`` awaits the task.
        """

        ready = entry.ready
        if ready is not None and not ready.done():
            ready.cancel()
        try:
            task = asyncio.get_running_loop().create_task(self._close(entry))
        except RuntimeError:
            return
        self._closing.add(task)
        task.add_done_callback(self._closing.discard)

    @staticmethod
    async def _close(entry: _CacheEntry) -> None:
        if entry.ready is not None:
            await asyncio.gather(entry.ready, return_exceptions=True)
        with suppress(Exception):
            await entry.adapter.aclose()

    async def aclose(self) -> None:
        """Close every cached adapter; safe to call repeatedly."""

        async with self._lock:
            evicted = {(key[0], key[1]) for key in self._entries}
            entries = [*self._entries.values(), *self._draining]
            self._entries, self._order, self._draining = {}, [], []
            self._prepare_failures.clear()
        for provider, credential_id in evicted:
            self._notify_evict(provider, credential_id)
        preparing = [entry.ready for entry in entries if entry.ready is not None]
        for task in preparing:
            task.cancel()
        await asyncio.gather(*preparing, return_exceptions=True)
        for entry in entries:
            with suppress(Exception):
                await entry.adapter.aclose()
        pending, self._closing = list(self._closing), set()
        for task in pending:
            with suppress(Exception, asyncio.CancelledError):
                await task


def _release_legs(legs: Sequence[_Leg]) -> None:
    """Return every resolved adapter lease; retired entries close when idle."""

    for leg in legs:
        leg.lease.release()


def _handled_outcome(
    provider: str,
    exc: Exception,
    elapsed_ms: int,
    *,
    provider_span: Any | None = None,
) -> tuple[str, SearchResponse | None, int, str, int, str | None]:
    """Return the handled-failure outcome tuple for one fanout leg.

    A vendor 429 keeps its distinctive outcome status; every other handled
    failure stays ``failed``. A provider span in scope records the failure
    observably first, without ever failing the outcome path.
    """

    with suppress(Exception):
        if provider_span is not None:
            provider_span.record_exception(exc)
    status = "failed"
    error = getattr(exc, "error", None)
    if (
        getattr(error, "status_code", None) == 429
        and getattr(error, "code", None) != "quota_exhausted"
    ):
        status = "rate_limited"
    return (provider, None, elapsed_ms, status, 0, str(exc))


_LegacyFanoutOutcome = tuple[str, SearchResponse | None, int, str, int, str | None]


@dataclass(frozen=True, slots=True)
class _FanoutLegOutcome:
    """Resolved execution, timing, and billing outcome of one fan-out leg."""

    provider: str
    response: SearchResponse | None
    latency_ms: int
    status: str
    results_count: int
    error: str | None = None
    provider_latency_ms: int | None = None
    usage: UsageEvent | None = None
    cost: UsageCost | None = None
    billed: bool | None = None
    cost_usd: str | None = None


def _record_failed_attempt(
    chain: _LegChain,
    leg: _Leg,
    exc: Exception,
    started_ns: int,
    timing: ProviderTiming,
    operation: UsageOperation = UsageOperation.SEARCH,
) -> None:
    ms, p_ms, auth = (
        _fanout_elapsed_ms(None, started_ns),
        timing.measured_latency_ms,
        _adapter_auth_mode(leg.adapter),
    )
    out = _failed_fanout_outcome(
        leg.provider, exc, ms, provider_latency_ms=p_ms, operation=operation, auth_mode=auth
    )
    chain.attempts.append(out)


def _attach_fallback_waterfall[ResponseT: SearchResponse | FetchResponse](
    response: ResponseT,
    leg: _Leg,
    req: SearchRequest | FetchRequest,
    attempts: Sequence[_FanoutLegOutcome],
    started_ns: int,
    timing: ProviderTiming,
    limits: Any = None,
) -> ResponseT:
    if not attempts:
        return response
    ms, p_ms = _fanout_elapsed_ms(None, started_ns), timing.measured_latency_ms
    auth = _adapter_auth_mode(leg.adapter)
    if isinstance(response, SearchResponse) and isinstance(req, SearchRequest):
        win = _succeeded_fanout_outcome(
            response.provider,
            response,
            ms,
            provider_latency_ms=p_ms,
            auth_mode=auth,
            request=req,
            limits=limits,
        )
    else:
        u, c = resolve_response_usage(
            response, auth_mode=auth, request=req, latency_ms=p_ms, limits=limits
        )
        win = _FanoutLegOutcome(response.provider, None, ms, "success", 1, None, p_ms, u, c)
    return response.model_copy(update={"waterfall": _fanout_waterfall([*attempts, win])[0]})


async def _route_single_leg(
    svc: Any, req: _Req, op: UsageOperation, ctx: ProjectContext, plan: ExecutionPlan | None
) -> tuple[_LegChain, int, _Leg]:
    with current_observability().span(TraceSpanName.ROUTE, attributes=_request_attributes(req)):
        pl = plan or await svc.plan_execution(req, op, ctx)
        if not pl.candidates:
            raise _missing_plan_error(req, is_fanout=False)
        hop_limit: int = svc._hop_limit(req, pl.policy, len(pl.candidates))
        chain = _LegChain(
            svc,
            pl.candidates,
            req,
            op,
            pl.context,
            pl.project_max_concurrency,
            pl.verified_blocked,
            pl.verified_denials,
        )
        try:
            if (leg := await chain.next()) is None:
                raise chain.missing_error()
        except BaseException:
            await chain.aclose()
            raise
    return chain, hop_limit, leg


def _fanout_elapsed_ms(leg_ms: int | None, started_ns: int) -> int:
    return (
        leg_ms if leg_ms is not None else round((time.perf_counter_ns() - started_ns) / 1_000_000)
    )


def _failed_fanout_outcome(
    provider: str,
    exc: Exception,
    elapsed_ms: int,
    *,
    provider_latency_ms: int | None = None,
    operation: UsageOperation = UsageOperation.SEARCH,
    auth_mode: AuthMode = AuthMode.KEYED,
) -> _FanoutLegOutcome:
    raw = _handled_outcome(provider, exc, elapsed_ms)
    billed, cost = failed_attempt_cost(exc, operation=operation, auth_mode=auth_mode)
    cost_str = str(cost.usd) if cost is not None else ("0" if billed is False else None)
    return _FanoutLegOutcome(*raw, provider_latency_ms, None, cost, billed, cost_str)


def _succeeded_fanout_outcome(
    provider: str,
    response: SearchResponse,
    elapsed_ms: int,
    *,
    provider_latency_ms: int | None = None,
    auth_mode: AuthMode = AuthMode.KEYED,
    request: SearchRequest | None = None,
    limits: Any = None,
) -> _FanoutLegOutcome:
    usage, cost = resolve_response_usage(
        response,
        auth_mode=auth_mode,
        request=request,
        latency_ms=provider_latency_ms,
        limits=limits,
    )
    return _FanoutLegOutcome(
        provider,
        response,
        elapsed_ms,
        "success",
        len(response.results),
        None,
        provider_latency_ms,
        usage,
        cost,
    )


def _waterfall_cost_credits(usage: UsageEvent | None, cost: UsageCost | None) -> float | None:
    if (cost is not None and cost.usd == 0) or (
        usage is not None and usage.unit_kind is UnitKind.FREE
    ):
        return 0.0
    if usage is None or (usage.units == 0 and cost is None):
        return None
    return float(usage.units)


def _coerce_fanout_outcome(raw: _FanoutLegOutcome | _LegacyFanoutOutcome) -> _FanoutLegOutcome:
    if isinstance(raw, _FanoutLegOutcome):
        return raw
    provider, response, elapsed, status, count, error = raw
    usage, cost = resolve_response_usage(response, latency_ms=elapsed) if response else (None, None)
    return _FanoutLegOutcome(
        provider,
        response,
        elapsed,
        status,
        count,
        error,
        elapsed if response else None,
        usage,
        cost,
    )


def _fanout_waterfall(
    outcomes: Sequence[_FanoutLegOutcome | _LegacyFanoutOutcome],
) -> tuple[list[ProviderTraceItem], list[tuple[str, SearchResponse]], list[str]]:
    """Split handled fanout outcomes into waterfall rows, successes, and errors."""

    waterfall: list[ProviderTraceItem] = []
    successful_results: list[tuple[str, SearchResponse]] = []
    errors: list[str] = []
    for raw in outcomes:
        item = _coerce_fanout_outcome(raw)
        waterfall.append(
            ProviderTraceItem(
                provider=item.provider,
                latency_ms=item.latency_ms,
                provider_latency_ms=item.provider_latency_ms,
                status=item.status,
                results_count=item.results_count,
                cost_credits=_waterfall_cost_credits(item.usage, item.cost),
                usage=item.usage,
                cost_usd=None if item.cost is None else item.cost.usd,
                cost_source=None if item.cost is None else item.cost.source,
                error=item.error,
                billed=item.billed,
            )
        )
        if item.response is not None:
            successful_results.append((item.provider, item.response))
        elif item.error is not None:
            errors.append(item.error)
    return waterfall, successful_results, errors


def _aggregate_fanout_usage(
    waterfall: Sequence[ProviderTraceItem],
    *,
    participating: list[str],
    fused_count: int,
    total_elapsed_ms: int,
    observed_at: datetime,
    request_id: str | None = None,
) -> UsageEvent | None:
    """Build in-memory response ``UsageEvent`` (never persisted as priced DB row)."""

    succeeded = [item for item in waterfall if item.status == "success"]
    if not succeeded:
        return None
    billed_failed = [i for i in waterfall if i.status != "success" and i.is_billable_attempt]
    rid = _obs.current_observability().current_trace_id() if request_id is None else request_id
    if len(succeeded) == 1 and not billed_failed:
        u = succeeded[0].usage
        return u.with_request_context(rid, total_elapsed_ms) if u is not None else None
    billable = [*succeeded, *billed_failed]
    priced = [item for item in billable if item.cost_usd is not None]
    unpriced = [item.provider for item in billable if item.cost_usd is None]
    total_usd = sum((item.cost_usd for item in priced if item.cost_usd is not None), Decimal("0"))
    if not priced or (total_usd == 0 and unpriced):
        return None
    complete = not unpriced
    is_est = not complete or any(item.cost_source is not CostSource.REPORTED for item in priced)
    failed = [item.provider for item in waterfall if item.status != "success"]
    is_free = total_usd == 0 and complete
    resolved_source = CostSource.ESTIMATED if is_est else CostSource.REPORTED
    resolved_usd = Decimal("0") if is_free else total_usd
    return UsageEvent(
        provider=AGGREGATED_PROVIDER,
        operation=UsageOperation.SEARCH,
        units=resolved_usd,
        unit_kind=UnitKind.FREE if is_free else UnitKind.USD,
        display_unit="free" if is_free else "USD",
        cost_usd=resolved_usd,
        cost_source=resolved_source,
        observed_at=observed_at,
        request_id=rid,
        latency_ms=max(0, total_elapsed_ms),
        status=UsageStatus.SUCCESS,
        metadata={
            "participating_providers": list(participating),
            "fused_count": fused_count,
            "priced_providers": [item.provider for item in priced],
            "unpriced_providers": unpriced,
            "cost_complete": complete,
            "cost_source": resolved_source.value,
            "estimated": is_est,
            **({"failed_providers": failed} if failed else {}),
        },
    )


def _fanout_bookkeeping_event(
    participating: list[str], fused_count: int, total_elapsed_ms: int, observed_at: datetime
) -> UsageEvent:
    return UsageEvent(
        provider=AGGREGATED_PROVIDER,
        operation=UsageOperation.SEARCH,
        units=Decimal("0"),
        observed_at=observed_at,
        latency_ms=total_elapsed_ms,
        status=UsageStatus.SUCCESS,
        metadata={"participating_providers": participating, "fused_count": fused_count},
    )


def _build_fanout_response(
    request: SearchRequest,
    *,
    fused_results: list[SearchResult],
    participating: list[str],
    waterfall: list[ProviderTraceItem],
    total_elapsed_ms: int,
    observed_at: datetime,
) -> SearchResponse:
    usage = _aggregate_fanout_usage(
        waterfall,
        participating=participating,
        fused_count=len(fused_results),
        total_elapsed_ms=total_elapsed_ms,
        observed_at=observed_at,
    )
    return SearchResponse(
        query=request.query,
        results=fused_results,
        provider=AGGREGATED_PROVIDER if len(participating) > 1 else participating[0],
        total_results=len(fused_results),
        usage=usage,
        participating_providers=participating,
        waterfall=waterfall,
    )


async def _fanout_outcomes[T](
    tasks: list[asyncio.Task[T]], req: SearchRequest | None = None, cands: Sequence[_Item] = ()
) -> list[T]:
    """Await fanout tasks in candidate order, honoring a terminal 402.

    Tasks either complete with an outcome tuple or raise the terminal
    out-of-Credits 402 (the leg callable returns the tuple form for every
    other failure, so local admission denials keep the gather semantics). The
    first exception therefore is the terminal error: its re-raise cancels the
    pending tasks and awaits their settlement before propagation, so no
    provider call races the closing request. A parent cancellation follows the
    same rule for every child, including ones already running, so the caller's
    ``finally`` never releases an adapter lease under a live child.
    """

    if not tasks:
        return []
    try:
        return await _collect_fanout_outcomes(tasks)
    except asyncio.CancelledError:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.shield(asyncio.gather(*tasks, return_exceptions=True))
        raise
    except Exception as exc:
        if req is not None:
            pre = [c for c in cands if isinstance(c, _FanoutLegOutcome)]
            _annotate_leg_failure(req, cands, [*pre, *tasks], exc)
        raise


async def _collect_fanout_outcomes[T](tasks: list[asyncio.Task[T]]) -> list[T]:
    """Collect ordered fanout outcomes and clean up after a terminal error."""

    task_index = {task: index for index, task in enumerate(tasks)}
    outcomes_by_index: dict[int, T] = {}
    pending: set[asyncio.Task[T]] = set(tasks)
    terminal: BaseException | None = None
    while pending and terminal is None:
        done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_EXCEPTION)
        for task in done:
            if task.cancelled():
                continue
            error = task.exception()
            if error is None:
                outcomes_by_index[task_index[task]] = task.result()
            elif terminal is None:
                terminal = error
    if terminal is not None:
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        raise terminal
    return [outcomes_by_index[index] for index in range(len(tasks))]


def _validate_fast_leg_context(
    snap: FastLegSnapshot,
    *,
    authorization: ScopedAuthorizationService,
    context: ProjectContext,
    binding: StoredBinding,
    operation: CredentialOperation,
    action: Any,
    expected_generation: int | None,
) -> ProjectContext | None:
    """Verify live actor authority and binding state from a fast leg snapshot."""

    if expected_generation is None:
        return context if snap.context is not None else None
    live = snap.context
    if (
        live is None
        or snap.project_status is not ProjectStatus.ACTIVE
        or not authorization.decide_in_context(live, action=action).allowed
        or execution_attribution(live) != execution_attribution(context)
    ):
        raise ExecutionNotPermitted("execution is no longer permitted")
    current = snap.binding
    if (
        current is None
        or current.credential_id != binding.credential_id
        or current.version != binding.version
        or operation not in current.enabled_operations
    ):
        raise ExecutionBindingMissing("the binding is no longer enabled and usable")
    return live


def _material_from_fast_leg(
    snap: FastLegSnapshot,
    *,
    secret_store: EncryptedDbSecretStore,
    providers: frozenset[str] | None,
    expected_generation: int | None,
    usable_selected: Callable[[CredentialInstanceRead, frozenset[str] | None, int | None], bool],
) -> ResolvedCredential | None:
    """Validate credential liveness and decrypt its secret slot from a fast snapshot."""

    usable = snap.credential
    if usable is None:
        if expected_generation is not None:
            raise ExecutionBindingMissing("the credential is no longer usable")
        return None
    if not usable_selected(usable, providers, expected_generation):
        return None
    if usable.auth_mode == "keyless":
        plaintext: str | None = ""
        token_gen: int | None = None
    else:
        if not snap.oauth_connected or snap.secret_slot_name is None:
            return None
        plaintext = secret_store.decrypt_slot_values(snap.secret_slot_name, snap.runtime_settings)
        token_gen = snap.oauth_token_generation
    if plaintext is None:
        return None
    return ResolvedCredential(
        credential_id=usable.id,
        provider_type=usable.provider_type,
        generation=usable.generation,
        permitted_operations=snap.permitted_operations,
        secret=SecretStr(plaintext),
        auth_mode=usable.auth_mode,
        token_generation=token_gen,
    )


def _placement_from_fast_leg(snap: FastLegSnapshot) -> _PoolPlacement | None:
    """Validate pool placement from a fast leg snapshot, failing closed on bad constraints."""

    if snap.pool_link is None:
        return _PoolPlacement()
    pool = snap.pool
    if pool is None or pool.status is not PoolStatus.ACTIVE:
        return None
    if not pool.constraints_valid:
        raise ExecutionError("the upstream pool declares unreadable constraints")
    allocation = snap.allocation
    return _PoolPlacement(
        pool=pool,
        allocation=allocation,
        allocation_scope=None if allocation is None else _allocation_scope(allocation),
    )


def _fast_usable_bindings(
    bindings: Sequence[StoredBinding],
    usable_credentials: dict[UUID, CredentialInstanceRead],
    *,
    code: CredentialOperation,
    providers: frozenset[str] | None,
    adapter_lookup: Callable[[str], Any],
) -> list[tuple[StoredBinding, str, UUID, int]]:
    """Filter live bindings against usable credentials and registered adapter factories."""

    return [
        (binding, cred.provider_type, cred.id, cred.generation)
        for binding in bindings
        if code in binding.enabled_operations
        and (cred := usable_credentials.get(binding.credential_id)) is not None
        and (providers is None or cred.provider_type in providers)
        and adapter_lookup(cred.provider_type) is not None
    ]


def _apply_scrapecreators_failover_skip(
    chain: _LegChain, action: str, failed_leg: _Leg | None
) -> None:
    """Record provider, pool, or credential skips derived from failure scope."""

    if failed_leg is None or failed_leg.provider != ProviderName.SCRAPECREATORS.value:
        return
    if action == "skip_provider":
        chain.skip_providers.add(failed_leg.provider)
    elif action == "skip_pool":
        chain.skip_credentials.add(failed_leg.credential.credential_id)
        if failed_leg.pool is not None:
            chain.skip_upstream_pools.add(failed_leg.pool.id)
    elif action == "skip_credential":
        chain.skip_credentials.add(failed_leg.credential.credential_id)


async def _failover_leg(
    chain: _LegChain, error: Exception, *, failed_leg: _Leg | None = None
) -> _Leg | None:
    """Return the next eligible leg after one failed attempt, or ``None`` to re-raise.

    Failover respects failure scope and send certainty: ambiguous/post-send
    failures, 2xx billing-gap/charged/invalid payloads, 400/404/408/504, and
    policy/suspension/mapping denials stop immediately with zero extra sends.
    Per-key 402 and 401/403 skip only the failing credential; team/unknown 402
    and 429 skip sibling keys on the same upstream pool while permitting
    independently funded teams or allowed providers; confirmed-free 500/502/503
    and pre-send failures skip ScrapeCreators without blind replay.
    """

    chain.failed.append(error)
    action = scrapecreators_failover_action(error)
    if action == "stop":
        return None
    _apply_scrapecreators_failover_skip(chain, action, failed_leg)
    if isinstance(error, LimitDeniedError):
        sc_fallback = (
            failed_leg is not None
            and failed_leg.provider == ProviderName.SCRAPECREATORS.value
            and action in {"skip_pool", "skip_credential"}
        )
        if "budget_exhausted" not in error.reasons and not sc_fallback:
            return None
    candidate = await chain.following()
    while candidate is not None:
        if chain.leg_skipped(candidate):
            candidate.lease.release()
            candidate = await chain.next()
            continue
        return candidate
    return None


def _annotate_results(
    observable: ObservabilityRuntime,
    request: SearchRequest | FetchRequest,
    response: SearchResponse | FetchResponse,
) -> None:
    """Record the results span and project the response onto the root span."""

    with observable.span(
        TraceSpanName.RESULTS,
        attributes={
            TraceAttribute.OPERATION: _operation_name(request).value,
            TraceAttribute.RESPONSE_RESULT_COUNT: (
                len(response.results) if isinstance(response, SearchResponse) else 1
            ),
        },
    ):
        _annotate_root(observable, request, response)


def _outcome_billing(o: object) -> tuple[bool | None, str | None]:
    if isinstance(o, asyncio.Task):
        o = None if not o.done() or o.cancelled() else (o.exception() or o.result())
    if isinstance(o, BaseException):
        return _failure_billing(o)
    if isinstance(o, _FanoutLegOutcome):
        c = o.cost
        return ((True, str(c.usd)) if c.usd > 0 else (False, "0")) if c else (o.billed, o.cost_usd)
    return (None, None)


def _annotate_leg_failure(
    req: _Req, pr: str | Sequence[_Item], items: Sequence[object], err: BaseException
) -> None:
    p = pr if isinstance(pr, str) else pr[0].provider if len(pr) == 1 else AGGREGATED_PROVIDER
    bill = _aggregate_failure_billing([_outcome_billing(o) for o in items])
    _annotate_root_error(None, err, request=req, provider=p, billing=bill)


def _provider_request_event(request: SearchRequest | FetchRequest) -> dict[str, Any]:
    """Outbound provider input event: content yes, credentials/headers never."""

    if isinstance(request, SearchRequest):
        return {
            "query": request.query,
            "limit": request.limit,
            "mode": request.mode,
            "language": request.language,
            "country_code": request.country_code,
            "domains": list(request.domains),
        }
    return {
        "url": str(request.url),
        "max_chars": request.max_chars,
        "pdf_pages": request.pdf_pages,
        "json_extract": request.json_extract,
        "enhanced": request.enhanced,
    }


def _provider_response_event(response: SearchResponse | FetchResponse) -> dict[str, Any]:
    """Normalized provider response event (bounded; the root holds full output)."""

    if isinstance(response, SearchResponse):
        return {
            "result_count": len(response.results),
            "results": [
                {
                    "title": item.title,
                    "url": str(item.url),
                    "snippet": item.snippet,
                    "source": item.source,
                    "score": item.score,
                }
                for item in response.results
            ],
        }
    document = response.document
    return {
        "result_count": 1,
        "url": str(document.url),
        "title": document.title,
        "content_length": len(document.content),
        "content_preview": document.content[:1000],
        "content_truncated": len(document.content) > 1000,
    }


def _provider_request_event_for_span(request: SearchRequest | FetchRequest) -> dict[str, Any]:
    """Skip content keys before building the event when payload capture is off."""

    if _payload_capture_allowed() and not _request_is_zdr(request):
        return _provider_request_event(request)
    if isinstance(request, SearchRequest):
        return {
            "limit": request.limit,
            "mode": request.mode,
            "language": request.language,
            "country_code": request.country_code,
        }
    return {
        "max_chars": request.max_chars,
        "pdf_pages": request.pdf_pages,
        "json_extract": request.json_extract,
        "enhanced": request.enhanced,
    }


def _provider_response_event_for_span(
    response: SearchResponse | FetchResponse, request: SearchRequest | FetchRequest | None = None
) -> dict[str, Any]:
    """Skip serializing search result models when payload capture is off."""

    if _payload_capture_allowed() and not (request is not None and _request_is_zdr(request)):
        return _provider_response_event(response)
    if isinstance(response, SearchResponse):
        return {"result_count": len(response.results)}
    content_length = len(response.document.content)
    return {
        "result_count": 1,
        "content_length": content_length,
        "content_truncated": content_length > 1000,
    }


_FANOUT_NO_PROVIDER_DETAIL = (
    "no eligible provider: no provider is configured for this project; "
    "create a pool for the selected provider and assign it to this project, then retry"
)
_PINNED_BINDING_DETAIL = "the pinned binding is not enabled and usable for this project"


@dataclass(frozen=True, slots=True)
class ExecutionPlan:
    """Ranked, live-authorized candidates shared across cache and dispatch."""

    policy: RoutingConfigResponse
    context: ProjectContext
    project_max_concurrency: int | None
    candidates: tuple[_Candidate, ...]
    verified_blocked: dict[UUID, bool] = field(default_factory=dict)
    verified_denials: dict[UUID, LimitDeniedError] = field(default_factory=dict)


@runtime_checkable
class _BlockOutcomeResolver(Protocol):
    """Optional resolver seam returning both block status and observed-402 local denial."""

    async def _candidate_block_outcome(
        self,
        leg: _Leg,
        health: ProviderHealth | None,
        operation: UsageOperation | None = None,
    ) -> tuple[bool, LimitDeniedError | None]: ...


def _local_402_denial(
    provider: str, operation: UsageOperation | None, *, quota: QuotaSnapshot | None = None
) -> LimitDeniedError:
    """Build the local 402 funds denial for an active observed-402 leg."""

    limit_op = (
        LimitOperation(operation.value)
        if operation in (UsageOperation.SEARCH, UsageOperation.FETCH)
        else None
    )
    reason = "credits_exhausted" if provider == "tavily" else "funds_exhausted"
    u = quota is not None and quota.unit_kind is UnitKind.USD
    lim, rem = (quota.limit, quota.remaining) if u and quota else (None, None)
    d = budget_denial_detail(lim, rem, quota.window, quota.reset_at) if quota else None
    return local_funds_denial(provider, operation=limit_op, reasons=[reason], detail=d or None)


async def _check_block_state(
    verified_blocked: dict[UUID, bool],
    verified_denials: dict[UUID, LimitDeniedError],
    resolver: _LegResolver | LegUsabilityResolver,
    leg: _Leg,
    health: ProviderHealth | None,
    operation: UsageOperation,
) -> tuple[bool, LimitDeniedError | None]:
    """Return ``(blocked, local_402_denial)`` using cached verification when present."""

    cached = verified_blocked.get(leg.binding_id)
    if cached is not None:
        return cached, verified_denials.get(leg.binding_id)
    if isinstance(resolver, _BlockOutcomeResolver):
        blocked, denial = await resolver._candidate_block_outcome(leg, health, operation)
    elif isinstance(resolver, LegUsabilityResolver):
        blocked, denial = await resolver.candidate_blocked(leg, health), None
    else:
        blocked, denial = await resolver._candidate_blocked(leg, health), None
    verified_blocked[leg.binding_id] = blocked
    if denial is not None:
        verified_denials[leg.binding_id] = denial
    return blocked, denial


def _no_live_fanout_error(
    fanout_request: SearchRequest,
    *,
    first_denial: LimitDeniedError | None,
    non_402_blocked: bool,
) -> ExecutionBindingMissing | LimitDeniedError:
    if first_denial is not None and not non_402_blocked:
        return first_denial
    if fanout_request.routing.binding_id is not None:
        return ExecutionBindingMissing(_PINNED_BINDING_DETAIL)
    return _no_eligible_provider(fanout_request.routing, UsageOperation.SEARCH)


async def _classify_fanout_candidate(
    resolver: LegUsabilityResolver,
    fanout_request: SearchRequest,
    resolved: ExecutionPlan,
    item: _Candidate,
    all_legs: list[_Leg],
) -> tuple[_Leg | _FanoutLegOutcome | None, LimitDeniedError | None, bool]:
    leg = await resolver.resolve_candidate_leg(
        resolved.context,
        item,
        CredentialOperation.SEARCH,
        project_max_concurrency=resolved.project_max_concurrency,
    )
    if leg is None:
        return None, None, False
    all_legs.append(leg)
    pinned = fanout_request.routing.binding_id
    if not resolver.leg_allows(leg, fanout_request, UsageOperation.SEARCH) or (
        pinned is not None and leg.binding.id != pinned
    ):
        return None, None, False
    blocked, denial = await _check_block_state(
        resolved.verified_blocked,
        resolved.verified_denials,
        resolver,
        leg,
        item.health,
        UsageOperation.SEARCH,
    )
    if not blocked:
        return leg, None, False
    if denial is not None:
        return _failed_fanout_outcome(leg.provider, denial, 0), denial, False
    return None, None, True


async def _prepare_fanout_fast(
    resolver: LegUsabilityResolver,
    fanout_request: SearchRequest,
    resolved: ExecutionPlan,
) -> tuple[list[_Leg], list[_Leg | _FanoutLegOutcome]]:
    """Resolve and filter all fanout legs in one SQLite read hop."""

    all_legs: list[_Leg] = []
    fanout_items: list[_Leg | _FanoutLegOutcome] = []
    first_denial: LimitDeniedError | None = None
    non_402_blocked = False
    try:
        for item in resolved.candidates:
            entry, denial, other_blocked = await _classify_fanout_candidate(
                resolver, fanout_request, resolved, item, all_legs
            )
            if entry is not None:
                fanout_items.append(entry)
            first_denial = first_denial or denial
            non_402_blocked = non_402_blocked or other_blocked
    except BaseException:
        _release_legs(all_legs)
        raise
    if not all_legs:
        raise ExecutionBindingMissing(_FANOUT_NO_PROVIDER_DETAIL)
    if all(isinstance(entry, _FanoutLegOutcome) for entry in fanout_items):
        disabled = [leg.provider for leg in all_legs if not leg.config.enabled]
        _release_legs(all_legs)
        if not fanout_items and len(disabled) == len(all_legs):
            raise provider_disabled_error(disabled)
        raise _no_live_fanout_error(
            fanout_request, first_denial=first_denial, non_402_blocked=non_402_blocked
        )
    return all_legs, fanout_items


def _partition_plan_legs(
    candidates: Sequence[_Leg],
    health: Mapping[UUID, ProviderHealth],
    quotas: Mapping[UUID, QuotaSnapshot],
    operation: UsageOperation,
    preference: RoutingPreference,
    *,
    is_blocked: Callable[[_Leg, Mapping[UUID, ProviderHealth], Mapping[UUID, QuotaSnapshot]], bool],
) -> tuple[list[_Leg], dict[UUID, LimitDeniedError]]:
    """Split capable legs into live candidates and observed-402 denials, or raise."""

    usable: list[_Leg] = []
    denied_map: dict[UUID, LimitDeniedError] = {}
    other_blocked = False
    for leg in candidates:
        obs = health.get(leg.binding_id)
        quota = quotas.get(leg.binding_id)
        if (
            (obs is None or obs.status is not HealthStatus.UNAVAILABLE)
            and quota is not None
            and is_observed_402_exhaustion(leg.provider, quota)
        ):
            denied_map[leg.binding_id] = _local_402_denial(leg.provider, operation, quota=quota)
        elif is_blocked(leg, health, quotas):
            other_blocked = True
        else:
            usable.append(leg)
    if not usable:
        if denied_map and not other_blocked:
            raise next(iter(denied_map.values()))
        raise _no_eligible_provider(preference, operation)
    return usable, denied_map


@runtime_checkable
class LegUsabilityResolver(Protocol):
    """Public binding-to-leg seam for pre-admission usability verification."""

    async def resolve_candidate_leg(
        self,
        context: ProjectContext,
        candidate: _Candidate,
        operation: CredentialOperation,
        *,
        project_max_concurrency: int | None,
    ) -> _Leg | None: ...

    def leg_allows(
        self, leg: _Leg, request: SearchRequest | FetchRequest, operation: UsageOperation
    ) -> bool: ...

    async def candidate_blocked(self, leg: _Leg, health: ProviderHealth | None) -> bool: ...


def normalize_plan_request(
    request: SearchRequest | FetchRequest,
) -> tuple[SearchRequest | FetchRequest, bool]:
    """Return ``(normalized_request, is_fanout)`` with fanout routing aligned."""
    is_fanout = isinstance(request, SearchRequest) and (
        request.fanout or request.routing.mode is RoutingMode.FANOUT
    )
    if is_fanout and request.routing.mode is not RoutingMode.FANOUT:
        routing = request.routing.model_copy(update={"mode": RoutingMode.FANOUT})
        return request.model_copy(update={"routing": routing}), True
    return request, is_fanout


def validate_requested_providers(
    request: SearchRequest | FetchRequest,
    operation: UsageOperation,
    adapter_lookup: Callable[[str], object | None],
) -> None:
    """Reject unknown or operation-unsupported routing providers with a 422."""

    for provider in request.routing.providers:
        try:
            canonical = ProviderName(provider)
        except ValueError:
            canonical = None
        if canonical is not None:
            if not is_operation_enabled(ALL_BITS, system_support_mask(canonical), operation.value):
                raise ExecutionRequestInvalid(
                    f"provider {provider!r} does not support {operation.value!r}"
                )
            continue
        if adapter_lookup(provider) is None:
            raise ExecutionRequestInvalid(
                f"unsupported provider {provider!r} for {operation.value!r}"
            )
    validate_scrapecreators_routing(request, operation)


def _missing_plan_error(
    request: SearchRequest | FetchRequest, *, is_fanout: bool
) -> ExecutionBindingMissing:
    if is_fanout:
        return ExecutionBindingMissing(_FANOUT_NO_PROVIDER_DETAIL)
    rt = request.routing
    req = rt.providers if rt.mode is RoutingMode.REQUIRE and rt.providers else ()
    return ExecutionBindingMissing(missing_pool_detail(req))


def _filter_pre_admission_candidates(
    candidates: Sequence[_Candidate], request: SearchRequest | FetchRequest, *, is_fanout: bool
) -> list[_Candidate]:
    rt, filtered = request.routing, list(candidates)
    if rt.providers and rt.mode in (RoutingMode.REQUIRE, RoutingMode.FANOUT):
        allowed = frozenset(rt.providers)
        filtered = [item for item in filtered if item.provider in allowed]
    if not filtered:
        raise _missing_plan_error(request, is_fanout=is_fanout)
    if rt.binding_id is not None:
        filtered = [item for item in filtered if item.binding.id == rt.binding_id]
        if not filtered:
            raise ExecutionBindingMissing(_PINNED_BINDING_DETAIL)
    return filtered


def _missing_usable_leg_error(
    request: SearchRequest | FetchRequest,
    operation: UsageOperation,
    candidates: Sequence[_Candidate],
    *,
    resolved: int,
    is_fanout: bool,
) -> ExecutionBindingMissing:
    if resolved == 0:
        detail = (
            _FANOUT_NO_PROVIDER_DETAIL
            if is_fanout
            else unusable_credential_detail([item.provider for item in candidates])
        )
        return ExecutionBindingMissing(detail)
    rt = request.routing
    if rt.binding_id is not None:
        return ExecutionBindingMissing(_PINNED_BINDING_DETAIL)
    if rt.mode is RoutingMode.REQUIRE and rt.providers:
        return ExecutionBindingMissing(
            "no required provider is eligible: " + ", ".join(sorted(rt.providers))
        )
    return ExecutionBindingMissing(f"no eligible provider is available for {operation.value}")


async def _check_candidate_usability(
    resolver: LegUsabilityResolver,
    plan: ExecutionPlan,
    candidate: _Candidate,
    request: SearchRequest | FetchRequest,
    operation: UsageOperation,
) -> tuple[bool, str | None, UUID | None, LimitDeniedError | None, bool]:
    leg = await resolver.resolve_candidate_leg(
        plan.context,
        candidate,
        _operation_code(operation),
        project_max_concurrency=plan.project_max_concurrency,
    )
    if leg is None:
        return False, None, None, None, False
    try:
        if not resolver.leg_allows(leg, request, operation):
            return True, None, None, None, False
        verify_policy = getattr(resolver, "verify_candidate_policy", None)
        if callable(verify_policy):
            try:
                await verify_policy(plan.context, leg, request, operation)
            except LimitDeniedError as denial:
                return True, None, None, denial, False
        blocked, denial = await _check_block_state(
            plan.verified_blocked,
            plan.verified_denials,
            resolver,
            leg,
            candidate.health,
            operation,
        )
        return (
            True,
            (None if blocked else leg.provider),
            (None if blocked else leg.binding.id),
            denial,
            (blocked and denial is None),
        )
    finally:
        leg.lease.release()


def _require_live_binding(
    binding: StoredBinding | None, leg: _Leg, operation: CredentialOperation
) -> None:
    """Refuse a binding that changed revision, credential, or operations since planning."""
    if (
        binding is None
        or operation not in binding.enabled_operations
        or binding.version != leg.binding.version
        or binding.credential_id != leg.credential.credential_id
    ):
        raise ExecutionBindingMissing("the binding is no longer enabled and usable")


def _filter_pinned_binding(candidates: list[_Leg], binding_id: UUID) -> list[_Leg]:
    filtered = [leg for leg in candidates if leg.binding.id == binding_id]
    if not filtered:
        raise ExecutionBindingMissing(_PINNED_BINDING_DETAIL)
    return filtered


def _filter_required_providers(candidates: list[_Leg], preference: RoutingPreference) -> list[_Leg]:
    required = set(preference.providers)
    filtered = [leg for leg in candidates if leg.provider in required]
    if not filtered:
        raise ExecutionBindingMissing(
            "no required provider is eligible: " + ", ".join(sorted(required))
            if preference.mode is RoutingMode.REQUIRE
            else "no eligible provider is available for fanout"
        )
    return filtered


def _no_eligible_provider(
    preference: RoutingPreference, operation: UsageOperation
) -> ExecutionBindingMissing:
    """Build the planner refusal when no candidate leg survives the filters."""
    return ExecutionBindingMissing(
        "no required provider is eligible: " + ", ".join(sorted(preference.providers))
        if preference.mode is RoutingMode.REQUIRE and preference.providers
        else f"no eligible provider is available for {operation.value}"
    )


def _provider_cache_token(provider: str, binding_id: UUID | None) -> str:
    if provider == ProviderName.SCRAPECREATORS.value and binding_id is not None:
        return f"{provider}:{binding_id}"
    return provider


def _cache_provider_key(
    routing: RoutingPreference,
    provider: str,
    candidates: Sequence[_Candidate],
    operation: UsageOperation,
    *,
    binding_id: UUID | None = None,
) -> str:
    """Return the stable cache ``provider_key`` for one non-fanout usable leg."""
    token = _provider_cache_token(provider, binding_id)
    if routing.binding_id is not None or routing.mode not in (
        RoutingMode.AUTO,
        RoutingMode.REQUIRE,
    ):
        return token
    allowed = sorted(
        {
            token,
            *(
                _provider_cache_token(c.provider, c.binding.id)
                for c in candidates
                if c.pool_active and c.config.allows(operation)
            ),
        }
    )
    if routing.mode is RoutingMode.AUTO or not routing.providers:
        return f"auto:{','.join(allowed)}"
    return f"require:{','.join(allowed)}" if len(allowed) > 1 else token


async def verify_pre_admission_usability(
    resolver: LegUsabilityResolver,
    plan: ExecutionPlan,
    request: SearchRequest | FetchRequest,
    operation: UsageOperation,
    *,
    is_fanout: bool,
) -> str:
    """Verify at least one qualifying binding is usable before any cache lookup."""
    candidates = _filter_pre_admission_candidates(plan.candidates, request, is_fanout=is_fanout)
    resolved, usable, non_402_blocked = 0, [], False
    first_denial: LimitDeniedError | None = None
    for candidate in candidates:
        did_resolve, provider, binding_id, denial, blocked_other = await _check_candidate_usability(
            resolver, plan, candidate, request, operation
        )
        if did_resolve:
            resolved += 1
        if denial is not None and first_denial is None:
            first_denial = denial
        if blocked_other:
            non_402_blocked = True
        if provider is not None:
            if not is_fanout:
                return _cache_provider_key(
                    request.routing, provider, candidates, operation, binding_id=binding_id
                )
            usable.append(_provider_cache_token(provider, binding_id))
    if usable:
        return f"fanout:{','.join(sorted(set(usable)))}"
    if first_denial is not None and not non_402_blocked:
        raise first_denial
    if resolved > 0 and candidates and all(not c.config.enabled for c in candidates):
        raise provider_disabled_error([c.provider for c in candidates])
    raise _missing_usable_leg_error(
        request, operation, candidates, resolved=resolved, is_fanout=is_fanout
    )
