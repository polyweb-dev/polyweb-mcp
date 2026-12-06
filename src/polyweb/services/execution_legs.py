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
from collections.abc import Callable, Coroutine, Sequence
from contextlib import suppress
from dataclasses import dataclass
from typing import Any, Protocol, cast
from uuid import UUID

from polyweb.adapters.base import ProviderAdapter
from polyweb.configuration.provider_config import ProviderConfig
from polyweb.infrastructure.resilience import ProviderOperationError
from polyweb.models.contracts import (
    FetchRequest,
    ProviderHealth,
    ProviderTraceItem,
    RoutingMode,
    SearchRequest,
    SearchResponse,
    UsageOperation,
)
from polyweb.models.credentials import CredentialOperation
from polyweb.models.execution_failures import (
    ExecutionBindingMissing,
    ExecutionNotPermitted,
    missing_pool_detail,
    unusable_credential_detail,
)
from polyweb.models.projects import ProjectContext
from polyweb.persistence.bindings import StoredBinding
from polyweb.persistence.pools import StoredAllocation, StoredPool
from polyweb.services.credentials import ResolvedCredential
from polyweb.services.execution_capacity import _AllocationScope
from polyweb.services.monitoring import _terminal_quota_402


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
    ) -> _Leg | None: ...

    def _leg_allows(
        self, leg: _Leg, request: SearchRequest | FetchRequest, operation: UsageOperation
    ) -> bool: ...

    async def _candidate_blocked(self, leg: _Leg, health: ProviderHealth | None) -> bool: ...


_DEFAULT_ADAPTER_CACHE_SIZE = 32


#: Adapter cache identity: provider, credential, credential generation,
#: OAuth token generation (0 for API keys), and transport config.
_AdapterKey = tuple[str, UUID, int, int, str]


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
    ) -> None:
        self._service = service
        self._candidates = list(candidates)
        self._next_index = 0
        self._request = request
        self._operation = operation
        self._context = context
        self._project_max_concurrency = project_max_concurrency
        self._legs: list[_Leg] = []
        self._prefetch: asyncio.Task[_Leg | None] | None = None
        self.resolved = 0
        self.capable = 0
        self.pinned_capable = 0

    @property
    def exhausted(self) -> bool:
        return self._next_index >= len(self._candidates)

    async def next(self) -> _Leg | None:
        """Return the next qualifying leg in rank order, or ``None``."""

        service = self._service
        pinned = self._request.routing.binding_id
        while not self.exhausted:
            candidate = self._candidates[self._next_index]
            self._next_index += 1
            leg = await service._resolve_leg(
                self._context,
                candidate.binding,
                _operation_code(self._operation),
                project_max_concurrency=self._project_max_concurrency,
                expected_generation=candidate.credential_generation,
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
            if await service._candidate_blocked(leg, candidate.health):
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

    def missing_error(self) -> ExecutionBindingMissing:
        """Rebuild the original planner's refusal once every candidate failed."""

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

    __slots__ = ("_cache", "_entry", "_key", "_released", "adapter")

    def __init__(
        self,
        cache: CredentialAdapterCache,
        key: _AdapterKey,
        entry: _CacheEntry,
    ) -> None:
        self._cache = cache
        self._key = key
        self._entry = entry
        self.adapter = entry.adapter
        self._released = False

    def release(self) -> None:
        if self._released:
            return
        self._released = True
        self._cache.release(self._key, self._entry)


class _CacheEntry:
    __slots__ = ("active", "adapter", "ready", "retired")

    def __init__(self, adapter: ProviderAdapter) -> None:
        self.adapter = adapter
        self.active = 0
        self.retired = False
        self.ready: asyncio.Task[None] | None = None

    def preparation_failed(self) -> bool:
        """Return whether this entry's preparation ended with an error."""

        ready = self.ready
        return (
            ready is not None
            and ready.done()
            and not ready.cancelled()
            and ready.exception() is not None
        )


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

    def __init__(self, max_entries: int = _DEFAULT_ADAPTER_CACHE_SIZE) -> None:
        self._lock = asyncio.Lock()
        self._max_entries = max(1, max_entries)
        self._entries: dict[_AdapterKey, _CacheEntry] = {}
        self._order: list[_AdapterKey] = []
        self._closing: set[asyncio.Task[None]] = set()
        self._draining: list[_CacheEntry] = []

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
        the request: the entry is retired, so the next lease builds and
        prepares a new adapter. A retired entry is never leased again.
        """

        async with self._lock:
            entry = self._entries.get(key)
            if entry is not None and entry.preparation_failed():
                self._retire_entry(key, entry)
            if entry is None or entry.retired:
                entry = _CacheEntry(builder())
                if prepare is not None:
                    entry.ready = asyncio.get_running_loop().create_task(prepare(entry.adapter))
                self._entries[key] = entry
            with suppress(ValueError):
                self._order.remove(key)
            self._order.append(key)
            entry.active += 1
            self._trim_locked()
            lease = _AdapterLease(self, key, entry)
            ready = entry.ready
        if ready is not None and not ready.done():
            try:
                await asyncio.shield(ready)
            except Exception:
                self._retire_entry(key, entry)
            except BaseException:
                lease.release()
                raise
        return lease

    def serves(self, key: _AdapterKey, adapter: ProviderAdapter) -> bool:
        """Return whether ``adapter`` is the live, not retired adapter of ``key``."""

        entry = self._entries.get(key)
        return entry is not None and entry.adapter is adapter and not entry.retired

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

    def retire_other_configs(
        self, provider: str, credential_id: UUID, generation: int, keep: _AdapterKey
    ) -> None:
        """Retire adapter entries of one credential/generation with another config."""

        for key in list(self._entries):
            if key == keep or key[:3] != (provider, credential_id, generation):
                continue
            self._retire_entry(key)

    def retire_other_generations(
        self, credential_id: UUID, generation: int, keep: _AdapterKey
    ) -> None:
        """Retire every older generation adapter of one credential."""

        for key in list(self._entries):
            if key == keep or key[1] != credential_id or key[2] == generation:
                continue
            self._retire_entry(key)

    def retire_other_tokens(
        self, credential_id: UUID, token_generation: int, keep: _AdapterKey
    ) -> None:
        """Retire adapters built for an older OAuth token generation."""

        for key in list(self._entries):
            if key == keep or key[1] != credential_id or key[3] == token_generation:
                continue
            self._retire_entry(key)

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
            entries = [*self._entries.values(), *self._draining]
            self._entries, self._order, self._draining = {}, [], []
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
    if getattr(getattr(exc, "error", None), "status_code", None) == 429:
        status = "rate_limited"
    return (provider, None, elapsed_ms, status, 0, str(exc))


def _fanout_waterfall(
    outcomes: Sequence[tuple[str, SearchResponse | None, int, str, int, str | None]],
) -> tuple[list[ProviderTraceItem], list[tuple[str, SearchResponse]], list[str]]:
    """Split handled fanout outcome tuples into the fusion waterfall inputs."""

    waterfall: list[ProviderTraceItem] = []
    successful_results: list[tuple[str, SearchResponse]] = []
    errors: list[str] = []
    for provider, response, elapsed, status, count, error in outcomes:
        waterfall.append(
            ProviderTraceItem(
                provider=provider,
                latency_ms=elapsed,
                status=status,
                results_count=count,
                cost_credits=0.0,
                error=error,
            )
        )
        if response is not None:
            successful_results.append((provider, response))
        elif error is not None:
            errors.append(error)
    return waterfall, successful_results, errors


async def _fanout_outcomes[T](tasks: list[asyncio.Task[T]]) -> list[T]:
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
