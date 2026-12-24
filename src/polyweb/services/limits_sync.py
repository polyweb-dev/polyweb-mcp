"""Scheduled vendor usage sync with a cross-process lease.

One ``asyncio`` task per active runtime generation polls the providers whose
stored next-sync instant has arrived. The task reads the current adapter
registry on each tick and coordinates ownership through a database lease, so an
API process and an MCP process never poll the same provider twice at once.

One provider failure stays independent of the other providers: the last known
balance survives, the pool records a safe error code and a stale state, and the
next attempt uses bounded backoff.

Provider keys live in DB-stored credentials, so the installation-wide service
usually holds no provider-name adapter. A manual sync for such a provider is
delegated to ``credential_sync``, which polls each active system credential
under its own observation scope.
"""

import asyncio
import contextlib
import logging
import os
from collections.abc import Awaitable, Callable, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import select

from polyweb.adapters.base import ProviderAdapter
from polyweb.infrastructure.singleflight import SingleFlightCoalescer
from polyweb.models.contracts import QuotaSnapshot, QuotaSource
from polyweb.models.credentials import CredentialAuthMode
from polyweb.models.provider_limits import (
    AuthMode,
    Confidence,
    LimitOperation,
    NativePool,
    NativeUsageSnapshot,
    ProviderObservationScope,
    SyncClaim,
    SyncResult,
    UsageSyncRequest,
    VaultKeyUsage,
)
from polyweb.models.schema_enums import OAuthGrantStatus
from polyweb.persistence.credentials import ProviderCredentialRow
from polyweb.persistence.limit_repository import LimitRepository
from polyweb.persistence.oauth_grants import CredentialOAuthGrantRow
from polyweb.persistence.pools import UpstreamPoolRepository
from polyweb.persistence.storage import SQLiteRepository
from polyweb.services.provider_limits import ProviderLimitsService
from polyweb.services.vault_team_lookup import (
    order_team_sync_materials,
    owned_team_sibling_ids,
)

logger = logging.getLogger(__name__)

DEFAULT_SYNC_INTERVAL_SECONDS = 60
# The default claim lease stays valid beyond a 30-second outer usage timeout.
DEFAULT_LEASE_SECONDS = 30
TAVILY_MIN_SECONDS = 60
# Tavily's lease also stays valid beyond the 30-second outer usage timeout.
TAVILY_LEASE_SECONDS = 90
MAX_BACKOFF_SECONDS = 600
# Tavily's usage endpoint is capped at ten requests per ten minutes.
_THROTTLED_PROVIDERS: dict[str, int] = {"tavily": TAVILY_MIN_SECONDS}
# Credential-scoped failures where trying a sibling key on the same team can recover.
_CREDENTIAL_FALLBACK_ERRORS: frozenset[str] = frozenset(
    {"invalid_api_key", "api_key_credit_limit_exceeded", "adapter_unavailable", "forbidden"}
)


@dataclass(frozen=True, slots=True)
class ScopedSyncMember:
    """One active credential candidate eligible to poll a shared or private pool."""

    credential_id: UUID
    credential_generation: int
    auth_mode: AuthMode
    lease_adapter: Callable[[], Awaitable[Any]]


def make_scoped_sync_member(
    credential: Any, lease_adapter: Callable[[], Awaitable[Any]]
) -> ScopedSyncMember:
    """Build one ``ScopedSyncMember`` from a resolved credential and lease factory."""

    mode = (
        AuthMode.KEYLESS
        if getattr(credential, "auth_mode", None) == CredentialAuthMode.KEYLESS.value
        else AuthMode.KEYED
    )
    return ScopedSyncMember(
        credential_id=credential.credential_id,
        credential_generation=credential.generation,
        auth_mode=mode,
        lease_adapter=lease_adapter,
    )


def make_scoped_sync_members(
    credentials: Sequence[Any], lease_for: Callable[[Any], Awaitable[Any]]
) -> list[ScopedSyncMember]:
    """Build ``ScopedSyncMember`` entries binding each credential to ``lease_for``."""

    return [make_scoped_sync_member(c, lambda c=c: lease_for(c)) for c in credentials]


def combined_sync_result(results: Sequence[SyncResult]) -> SyncResult:
    """Fold per-credential syncs into the provider result: synced wins, then failed."""

    for status in ("synced", "failed"):
        matching = [result for result in results if result.status == status]
        if matching:
            return matching[0].model_copy(
                update={"changed": any(result.changed for result in matching)}
            )
    return results[0]


def visible_scoped_pool(
    pool: NativePool | None,
    scope: ProviderObservationScope,
    identities: dict[str, tuple[str, set[int]]],
) -> NativePool | None:
    """Return ``pool`` iff its recorded generation belongs to an active key of ``scope``."""

    if pool is None:
        return None
    scope_key = (
        f"pool:{scope.upstream_pool_id}"
        if scope.upstream_pool_id is not None
        else f"cred:{scope.credential_id}"
    )
    active_gens = identities.get(scope_key, ("", {scope.credential_generation}))[1]
    return pool if pool.credential_generation in active_gens else None


async def group_credentials_by_pool[CredT](
    credentials: Sequence[CredT],
    *,
    resolve_pool_id: Callable[[CredT], Awaitable[UUID | None]],
    credential_id_of: Callable[[CredT], Any],
) -> list[tuple[UUID | None, list[CredT]]]:
    """Group credentials by explicit team pool, keeping unpooled credentials isolated."""

    groups: dict[tuple[str, str], tuple[UUID | None, list[CredT]]] = {}
    for item in credentials:
        pool_id = await resolve_pool_id(item)
        key = (
            ("pool", str(pool_id)) if pool_id is not None else ("cred", str(credential_id_of(item)))
        )
        entry = groups.get(key)
        if entry is None:
            groups[key] = (pool_id, [item])
        else:
            entry[1].append(item)
    return list(groups.values())


async def sync_credentials_coalesced[CredT](
    credentials: Sequence[CredT],
    *,
    resolve_pool_id: Callable[[CredT], Awaitable[Any]],
    credential_id_of: Callable[[CredT], Any],
    sync_one: Callable[[CredT], Awaitable[SyncResult]],
) -> list[SyncResult]:
    """Run at most one authoritative refresh per explicit team pool.

    Credentials explicitly linked to the same upstream team pool share one
    balance, so a system-wide refresh polls one active representative per team
    (falling back to a sibling key only on a credential-scoped failure).
    Unpooled credentials keep independent keys and are never grouped by balance.
    """

    grouped = await group_credentials_by_pool(
        credentials, resolve_pool_id=resolve_pool_id, credential_id_of=credential_id_of
    )
    results: list[SyncResult] = []
    for _, members in grouped:
        last: SyncResult | None = None
        for member in members:
            last = await sync_one(member)
            if last.status != "failed" or last.error_code not in _CREDENTIAL_FALLBACK_ERRORS:
                break
        if last is not None:
            results.append(last)
    return results


async def retire_team_siblings(
    repository: SQLiteRepository | None,
    retire: Callable[[set[UUID]], None] | None,
    *,
    upstream_pool_id: UUID | None,
    exclude_credential_id: UUID,
) -> None:
    """Retire cached adapters for sibling credentials linked to ``upstream_pool_id``."""

    if repository is None or retire is None or upstream_pool_id is None:
        return
    async with repository.session() as session:
        links = await UpstreamPoolRepository(session).links_for_pool(pool_id=upstream_pool_id)
    siblings = {link.credential_id for link in links if link.credential_id != exclude_credential_id}
    if siblings:
        retire(siblings)


async def sync_scoped_group(
    *,
    repository: LimitRepository,
    limits: ProviderLimitsService,
    provider: str,
    members: Sequence[ScopedSyncMember],
    upstream_pool_id: UUID | None,
    now: datetime,
    coalescer: SingleFlightCoalescer,
    quota_repository: SQLiteRepository | None = None,
    retire_adapters: Callable[[set[UUID]], None] | None = None,
    interval_seconds: int | None = None,
    owner: str | None = None,
    acquire_slot: Callable[[], AbstractAsyncContextManager[Any]] | None = None,
    load_members: Callable[[], Awaitable[Sequence[ScopedSyncMember] | SyncResult]] | None = None,
) -> SyncResult:
    """Coalesce and execute one claimed sync across a team's eligible sibling keys.

    Concurrent callers targeting the same explicit team pool (or unpooled key)
    join one ``SingleFlightCoalescer`` flight. Adapter leases are acquired and
    released strictly inside the flight task, the durable DB claim is acquired
    once per flight, and credential-scoped failures fall back to team siblings
    before ``complete_sync`` stamps ``next_sync_at``.
    """

    flight_key = (
        f"{provider}:pool:{upstream_pool_id}"
        if upstream_pool_id is not None
        else f"{provider}:cred:{members[0].credential_id}"
    )

    async def _run_flight() -> SyncResult:
        active_members: Sequence[ScopedSyncMember] = members
        if load_members is not None:
            loaded = await load_members()
            if isinstance(loaded, SyncResult):
                return loaded
            if not loaded:
                return _skipped(provider, now, "no_credential")
            active_members = loaded
        return await _execute_scoped_group_flight(
            repository=repository,
            limits=limits,
            provider=provider,
            members=active_members,
            upstream_pool_id=upstream_pool_id,
            now=now,
            quota_repository=quota_repository,
            retire_adapters=retire_adapters,
            interval_seconds=interval_seconds,
            owner=owner,
            acquire_slot=acquire_slot,
        )

    result, _ = await coalescer.do(flight_key, _run_flight)
    return result


async def sync_vault_key_with_siblings(
    repository: SQLiteRepository,
    account_id: UUID,
    provider: str,
    credential_id: UUID,
    now: datetime,
    *,
    load_materials: Callable[..., Awaitable[Sequence[Any] | SyncResult]],
    lease_for_sync: Callable[[Any], Awaitable[Any]],
    sync_single: Callable[[Any, datetime], Awaitable[SyncResult]],
    sync_team: Callable[
        [UUID, Callable[[], Awaitable[Sequence[ScopedSyncMember] | SyncResult]]],
        Awaitable[SyncResult],
    ],
) -> SyncResult:
    """Sync one vault key; explicit team keys join single-flight before decrypting siblings."""

    async with repository.session() as session:
        pool_id, ids = await owned_team_sibling_ids(
            session, account_id=account_id, provider=provider, credential_id=credential_id
        )
    if pool_id is None:
        materials = await load_materials(provider, now, credential_ids={credential_id})
        if isinstance(materials, SyncResult):
            return materials
        return await sync_single(materials[0], now)

    async def _load_team() -> Sequence[ScopedSyncMember] | SyncResult:
        materials = await load_materials(provider, now, credential_ids=frozenset(ids))
        if isinstance(materials, SyncResult):
            return materials
        ordered = order_team_sync_materials(
            materials, ids, credential_id_of=lambda item: item.credential_id
        )
        return make_scoped_sync_members(ordered, lease_for_sync)

    return await sync_team(pool_id, _load_team)


async def _prepare_group_pool_id(
    repository: LimitRepository,
    limits: ProviderLimitsService,
    provider: str,
    first: ScopedSyncMember,
    upstream_pool_id: UUID | None,
) -> str | None:
    base_id = limits.observation_pool_id(provider, first.auth_mode)
    base = await repository.get_pool(base_id) if base_id is not None else None
    if base is None:
        return None
    scope = ProviderObservationScope(
        credential_id=first.credential_id,
        upstream_pool_id=upstream_pool_id,
        credential_generation=first.credential_generation,
    )
    pool_id = scope.native_pool_id(base.pool_id)
    await repository.ensure_pool(
        NativePool(
            pool_id=pool_id,
            provider=provider,
            auth_mode=base.auth_mode,
            native_unit=base.native_unit,
            credential_generation=first.credential_generation,
        )
    )
    return pool_id


async def _finish_group_sync(
    repository: LimitRepository,
    *,
    provider: str,
    pool_id: str,
    status: str,
    now: datetime,
    interval: int,
    error_code: str | None = None,
    reason: str | None = None,
    backoff_seconds: int | None = None,
    changed: bool = False,
    stale: bool | None = None,
) -> SyncResult:
    delay = _cadence_delay(provider, interval, backoff_seconds)
    result = SyncResult(
        provider=provider,
        status=status,  # ty: ignore[invalid-argument-type]
        observed_at=now,
        next_sync_at=now + timedelta(seconds=delay),
        error_code=error_code,
        stale=(status == "failed") if stale is None else stale,
        changed=changed,
        reason=reason,
    )
    await repository.complete_sync(result, pool_id=pool_id)
    return result


async def _try_member_snapshot(
    member: ScopedSyncMember,
    *,
    provider: str,
    now: datetime,
    acquire_slot: Callable[[], AbstractAsyncContextManager[Any]] | None = None,
) -> tuple[str, NativeUsageSnapshot | None, ProviderAdapter | None, Exception | None, Any]:
    """Lease one candidate adapter and read its usage snapshot without completing the claim."""

    try:
        lease = await member.lease_adapter()
    except Exception as exc:
        logger.warning("limit sync could not build a credential adapter")
        return ("lease_error", None, None, exc, None)
    handed_off = False
    try:
        adapter: ProviderAdapter = lease.adapter
        snapshot_reader = getattr(adapter, "usage_snapshot", None)
        if not callable(snapshot_reader):
            return ("no_endpoint", None, None, None, None)
        request = UsageSyncRequest(
            provider=provider,
            auth_mode=_adapter_auth_mode(adapter),
            operations=(LimitOperation.SEARCH, LimitOperation.FETCH),
            observed_at=now,
            credential_generation=member.credential_generation,
        )
        try:
            if acquire_slot is not None:
                async with acquire_slot():
                    snapshot = await snapshot_reader(request)
            else:
                snapshot = await snapshot_reader(request)
        except Exception as exc:
            return ("poll_error", None, None, exc, None)
        if snapshot is None:
            return ("no_endpoint", None, None, None, None)
        handed_off = True
        return ("ok", snapshot, adapter, None, lease)
    finally:
        if not handed_off:
            lease.release()


async def _commit_group_snapshot(
    *,
    repository: LimitRepository,
    quota_repository: SQLiteRepository | None,
    adapter: ProviderAdapter,
    member: ScopedSyncMember,
    upstream_pool_id: UUID | None,
    snapshot: NativeUsageSnapshot,
    retire_adapters: Callable[[set[UUID]], None] | None,
) -> tuple[NativeUsageSnapshot, bool]:
    scope = ProviderObservationScope(
        credential_id=member.credential_id,
        upstream_pool_id=upstream_pool_id,
        credential_generation=member.credential_generation,
    )
    scoped = snapshot.model_copy(
        update={
            "pool_id": scope.native_pool_id(snapshot.pool_id),
            "credential_generation": scope.credential_generation,
            "credential_id": scope.credential_id,
            "upstream_pool_id": scope.upstream_pool_id,
        }
    )
    changed = await repository.apply_snapshot(scoped)
    await _confirm_stored_for(repository, adapter, scoped)
    await retire_team_siblings(
        quota_repository,
        retire_adapters,
        upstream_pool_id=upstream_pool_id,
        exclude_credential_id=member.credential_id,
    )
    await _record_scoped_quota_for(repository, quota_repository, scope, scoped.pool_id)
    return scoped, changed


async def _execute_scoped_group_flight(
    *,
    repository: LimitRepository,
    limits: ProviderLimitsService,
    provider: str,
    members: Sequence[ScopedSyncMember],
    upstream_pool_id: UUID | None,
    now: datetime,
    quota_repository: SQLiteRepository | None,
    retire_adapters: Callable[[set[UUID]], None] | None,
    interval_seconds: int | None,
    owner: str | None,
    acquire_slot: Callable[[], AbstractAsyncContextManager[Any]] | None = None,
) -> SyncResult:
    interval = interval_seconds or _sync_interval_seconds()
    lease_floor = (
        TAVILY_LEASE_SECONDS if provider in _THROTTLED_PROVIDERS else DEFAULT_LEASE_SECONDS
    )
    pool_id = await _prepare_group_pool_id(
        repository, limits, provider, members[0], upstream_pool_id
    )
    if pool_id is None:
        return _skipped(provider, now, "no_native_pool")
    sync_owner = owner or f"sync-{os.getpid()}"
    claim = SyncClaim(
        pool_id=pool_id,
        provider=provider,
        owner=sync_owner,
        now=now,
        lease_seconds=max(lease_floor, interval),
        credential_generation=members[0].credential_generation,
    )
    if not await repository.claim_sync(claim):
        return _skipped(provider, now, "lease_held")
    try:
        return await _poll_claimed_members(
            repository=repository,
            quota_repository=quota_repository,
            provider=provider,
            pool_id=pool_id,
            members=members,
            upstream_pool_id=upstream_pool_id,
            now=now,
            interval=interval,
            retire_adapters=retire_adapters,
            acquire_slot=acquire_slot,
        )
    except asyncio.CancelledError:
        with contextlib.suppress(Exception):
            await asyncio.shield(
                repository.release_sync_claim(provider, sync_owner, pool_id=pool_id)
            )
        raise


async def _finish_member_failure(
    repository: LimitRepository,
    *,
    provider: str,
    pool_id: str,
    code: str,
    error: Exception | None,
    now: datetime,
    interval: int,
) -> SyncResult:
    retry_after = _retry_after(error) if error is not None else None
    delay = _cadence_delay(provider, interval, _backoff_seconds(1, retry_after))
    logger.warning("limit sync failed for a provider")
    return await _finish_group_sync(
        repository,
        provider=provider,
        pool_id=pool_id,
        status="failed",
        now=now,
        interval=interval,
        error_code=code,
        backoff_seconds=delay,
    )


async def _poll_claimed_members(
    *,
    repository: LimitRepository,
    quota_repository: SQLiteRepository | None,
    provider: str,
    pool_id: str,
    members: Sequence[ScopedSyncMember],
    upstream_pool_id: UUID | None,
    now: datetime,
    interval: int,
    retire_adapters: Callable[[set[UUID]], None] | None,
    acquire_slot: Callable[[], AbstractAsyncContextManager[Any]] | None = None,
) -> SyncResult:
    for idx, member in enumerate(members):
        kind, snapshot, adapter, error, lease = await _try_member_snapshot(
            member, provider=provider, now=now, acquire_slot=acquire_slot
        )
        if kind == "ok":
            assert snapshot is not None and adapter is not None and lease is not None
            try:
                scoped, changed = await _commit_group_snapshot(
                    repository=repository,
                    quota_repository=quota_repository,
                    adapter=adapter,
                    member=member,
                    upstream_pool_id=upstream_pool_id,
                    snapshot=snapshot,
                    retire_adapters=retire_adapters,
                )
            finally:
                lease.release()
            status = "synced" if scoped.error_code is None else "failed"
            return await _finish_group_sync(
                repository,
                provider=provider,
                pool_id=pool_id,
                status=status,
                now=now,
                interval=interval,
                error_code=scoped.error_code,
                changed=changed,
                stale=scoped.stale,
            )
        if kind == "no_endpoint":
            return await _finish_group_sync(
                repository,
                provider=provider,
                pool_id=pool_id,
                status="skipped",
                now=now,
                interval=interval,
                reason="no_usage_endpoint",
            )
        code = (
            "adapter_unavailable" if kind == "lease_error" else _error_code(error or RuntimeError())
        )
        if idx + 1 < len(members) and code in _CREDENTIAL_FALLBACK_ERRORS:
            continue
        return await _finish_member_failure(
            repository,
            provider=provider,
            pool_id=pool_id,
            code=code,
            error=error,
            now=now,
            interval=interval,
        )
    return _skipped(provider, now, "no_credential")


async def add_vault_key_auth_status(
    repository: SQLiteRepository, keys: list[VaultKeyUsage]
) -> list[VaultKeyUsage]:
    """Add secret-free authentication state to the admin's key observations."""

    if not keys:
        return []
    async with repository.session() as session:
        rows = await session.execute(
            select(
                ProviderCredentialRow.id,
                ProviderCredentialRow.auth_mode,
                CredentialOAuthGrantRow.status,
            )
            .outerjoin(
                CredentialOAuthGrantRow,
                CredentialOAuthGrantRow.credential_id == ProviderCredentialRow.id,
            )
            .where(ProviderCredentialRow.id.in_([str(key.key_id) for key in keys]))
        )
        states = {key_id: (CredentialAuthMode(mode), status) for key_id, mode, status in rows}
    result = []
    for key in keys:
        state = states.get(str(key.key_id))
        if state is None:
            continue
        mode, status = state
        result.append(
            key.model_copy(
                update={
                    "auth_mode": mode,
                    "oauth_connected": (
                        status == OAuthGrantStatus.CONNECTED.value
                        if mode is CredentialAuthMode.OAUTH
                        else None
                    ),
                }
            )
        )
    return result


def _sync_interval_seconds() -> int:
    raw = os.environ.get("POLYWEB_LIMIT_SYNC_SECONDS")
    try:
        configured = int(raw) if raw is not None else DEFAULT_SYNC_INTERVAL_SECONDS
    except ValueError:
        configured = DEFAULT_SYNC_INTERVAL_SECONDS
    return max(5, min(3600, configured))


def _utc_now() -> datetime:
    return datetime.now(UTC)


#: Delegate for a provider without a provider-name adapter: sync its active
#: credentials, or return ``None`` when the composition cannot resolve any.
CredentialSync = Callable[[str, datetime], Awaitable[SyncResult | None]]


class LimitSyncService:
    """Run the scheduled usage sync for one runtime generation."""

    def __init__(
        self,
        repository: LimitRepository | None,
        limits: ProviderLimitsService,
        adapters: Callable[[], Sequence[ProviderAdapter]],
        *,
        clock: Callable[[], datetime] | None = None,
        interval_seconds: int | None = None,
        owner: str | None = None,
        enabled: bool = True,
        scope: ProviderObservationScope | None = None,
        quota_repository: SQLiteRepository | None = None,
        credential_sync: CredentialSync | None = None,
        acquire_slot: Callable[[str], AbstractAsyncContextManager[Any]] | None = None,
    ) -> None:
        self._repository = repository
        self._limits = limits
        self._adapters = adapters
        self._credential_sync = credential_sync
        self._acquire_slot = acquire_slot
        self._clock = clock or _utc_now
        self._interval = interval_seconds or _sync_interval_seconds()
        self._owner = owner or f"sync-{os.getpid()}"
        self._enabled = enabled
        self._scope = scope
        self._quota_repository = quota_repository
        self._claim_pool_id: str | None = None
        self._failures: dict[str, int] = {}
        self._throttle_until: dict[str, datetime] = {}

    @property
    def interval_seconds(self) -> int:
        """Return the configured tick interval."""

        return self._interval

    async def run(self, stop: asyncio.Event) -> None:
        """Poll due providers until ``stop`` is set, honouring the cadence."""

        if not self._enabled or self._repository is None:
            return
        while not stop.is_set():
            await self._run_tick()
            await self._wait_for_next_tick(stop)

    async def _run_tick(self) -> None:
        """Run one due-provider sync tick, keeping loop failures isolated."""

        try:
            await self.sync_due(self._clock())
        except Exception:
            logger.warning("limit sync tick failed")

    async def _wait_for_next_tick(self, stop: asyncio.Event) -> None:
        """Wait for either the stop event or the polling interval to elapse."""

        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), timeout=self._interval)

    async def sync_due(self, now: datetime) -> list[SyncResult]:
        """Sync every provider whose next attempt instant has arrived."""

        if self._repository is None:
            return []
        due = await self._repository.next_sync_due(now)
        results: list[SyncResult] = []
        for provider in due:
            results.append(await self.sync_provider(provider, now))
        return results

    async def sync_provider(self, provider: str, now: datetime) -> SyncResult:
        """Sync one provider under the database lease.

        The Tavily usage endpoint keeps its documented minimum interval, and
        ``force`` cannot bypass it. For Tavily the repository enforces that
        durable cadence inside the atomic claim anchored on the canonical
        keyed Credits pool row, so a held claim reports ``False`` and this
        service treats it as ``lease_held``.
        """

        if self._repository is None:
            return _skipped(provider, now, "no_repository")
        throttle = self._throttle_until.get(provider)
        if throttle is not None and now < throttle:
            return _skipped(provider, now, "cadence")
        delegated = await self._delegate(provider, now)
        if delegated is not None and not (
            delegated.status == "skipped" and delegated.reason == "no_credential"
        ):
            return delegated
        adapter = self._adapter_for(provider)
        if adapter is None:
            return delegated if delegated is not None else _skipped(provider, now, "no_adapter")
        # The claim lease must outlive the 30-second outer usage timeout the
        # adapter applies to its usage request, so throttled providers keep a
        # lease floor higher than the request timeout.
        lease_floor = (
            TAVILY_LEASE_SECONDS if provider in _THROTTLED_PROVIDERS else DEFAULT_LEASE_SECONDS
        )
        if self._scope is not None:
            self._claim_pool_id = await self._prepare_scoped_pool(provider, adapter)
            if self._claim_pool_id is None:
                return _skipped(provider, now, "no_native_pool")
        return await self._claim_and_sync(provider, adapter, now, lease_floor)

    async def _claim_and_sync(
        self, provider: str, adapter: ProviderAdapter, now: datetime, lease_floor: int
    ) -> SyncResult:
        """Acquire the durable claim lease for one pool and execute its usage poll."""

        assert self._repository is not None
        claim = SyncClaim(
            pool_id=self._claim_pool_id,
            provider=provider,
            owner=self._owner,
            now=now,
            lease_seconds=max(lease_floor, self._interval),
            credential_generation=await self._credential_generation(provider),
        )
        if not await self._repository.claim_sync(claim):
            return _skipped(provider, now, "lease_held")
        try:
            return await self._sync_claimed(provider, adapter, now)
        except asyncio.CancelledError:
            with contextlib.suppress(Exception):
                await asyncio.shield(
                    self._repository.release_sync_claim(
                        provider, self._owner, pool_id=self._claim_pool_id
                    )
                )
            raise

    async def _sync_claimed(
        self, provider: str, adapter: ProviderAdapter, now: datetime
    ) -> SyncResult:
        """Read one provider's usage and store it, keeping failures independent.

        One usage attempt per scheduled poll: this service never retries a
        failed, timed-out, or ``None`` usage request inside the same poll; the
        next attempt waits for the recorded cadence - for Tavily the later of
        the 60-second vendor cadence and Retry-After.
        """

        request = UsageSyncRequest(
            provider=provider,
            auth_mode=_adapter_auth_mode(adapter),
            operations=(LimitOperation.SEARCH, LimitOperation.FETCH),
            observed_at=now,
            credential_generation=await self._credential_generation(provider),
        )
        snapshot_reader = getattr(adapter, "usage_snapshot", None)
        if not callable(snapshot_reader):
            await self._complete(provider, "skipped", now, reason="no_usage_endpoint")
            return SyncResult(
                provider=provider,
                status="skipped",
                observed_at=now,
                next_sync_at=now + timedelta(seconds=self._interval),
                reason="no_usage_endpoint",
            )
        try:
            if self._acquire_slot is not None:
                async with self._acquire_slot(provider):
                    snapshot = await snapshot_reader(request)
            else:
                snapshot = await snapshot_reader(request)
        except Exception as error:
            return await self._record_failure(provider, now, error)
        if snapshot is None:
            await self._complete(provider, "skipped", now, reason="no_usage_endpoint")
            self._failures.pop(provider, None)
            return SyncResult(
                provider=provider,
                status="skipped",
                observed_at=now,
                next_sync_at=now + timedelta(seconds=self._interval),
                reason="no_usage_endpoint",
            )
        if self._scope is not None:
            snapshot = snapshot.model_copy(
                update={
                    "pool_id": self._scope.native_pool_id(snapshot.pool_id),
                    "credential_generation": self._scope.credential_generation,
                    "credential_id": self._scope.credential_id,
                    "upstream_pool_id": self._scope.upstream_pool_id,
                }
            )
        changed = await self._repository.apply_snapshot(snapshot) if self._repository else False
        await self._confirm_stored(adapter, snapshot)
        await self._record_scoped_quota(snapshot.pool_id)
        await self._complete(provider, "synced", now, error_code=snapshot.error_code)
        self._failures.pop(provider, None)
        return SyncResult(
            provider=provider,
            status="synced" if snapshot.error_code is None else "failed",
            observed_at=now,
            next_sync_at=now + timedelta(seconds=self._interval),
            error_code=snapshot.error_code,
            stale=snapshot.stale,
            changed=changed,
        )

    async def _record_failure(self, provider: str, now: datetime, error: Exception) -> SyncResult:
        """Record one failed sync with a safe error code and bounded backoff.

        No immediate usage retry follows a 429 or a transport error: for
        Tavily the next poll waits the later of the 60-second vendor cadence
        and the parsed Retry-After delay after ``now``, and a Retry-After
        larger than 600 seconds caps at 600 for the ``next_sync_at``
        computation.
        """

        failures = self._failures.get(provider, 0) + 1
        self._failures[provider] = failures
        delay = _cadence_delay(
            provider, self._interval, _backoff_seconds(failures, _retry_after(error))
        )
        await self._complete(
            provider, "failed", now, error_code=_error_code(error), backoff_seconds=delay
        )
        logger.warning("limit sync failed for a provider")
        return SyncResult(
            provider=provider,
            status="failed",
            observed_at=now,
            next_sync_at=now + timedelta(seconds=delay),
            error_code=_error_code(error),
            stale=True,
        )

    async def _complete(
        self,
        provider: str,
        status: str,
        now: datetime,
        *,
        error_code: str | None = None,
        reason: str | None = None,
        backoff_seconds: int | None = None,
    ) -> None:
        """Stamp the lease release, error state, and next attempt instant.

        The stored ``next_sync_at`` never schedules an immediate usage retry
        after a failure: for Tavily it never undercuts the vendor's 60-second
        minimum cadence, even when ``interval_seconds`` is configured lower,
        and it honours the failure delay passed in ``backoff_seconds``.
        """

        if self._repository is None:
            return
        delay = _cadence_delay(provider, self._interval, backoff_seconds)
        await self._repository.complete_sync(
            SyncResult(
                provider=provider,
                status=status,  # ty: ignore[invalid-argument-type]
                observed_at=now,
                next_sync_at=now + timedelta(seconds=delay),
                error_code=error_code,
                stale=status == "failed",
                reason=reason,
            ),
            pool_id=self._claim_pool_id,
        )
        if provider in _THROTTLED_PROVIDERS:
            self._throttle_until[provider] = now + timedelta(seconds=delay)

    async def _prepare_scoped_pool(self, provider: str, adapter: ProviderAdapter) -> str | None:
        """Anchor the cross-process polling lease on the resolved funds identity."""
        assert self._repository is not None and self._scope is not None
        base_id = self._limits.observation_pool_id(provider, _adapter_auth_mode(adapter))
        base = await self._repository.get_pool(base_id) if base_id is not None else None
        if base is None:
            return None
        pool_id = self._scope.native_pool_id(base.pool_id)
        await self._repository.ensure_pool(
            NativePool(
                pool_id=pool_id,
                provider=provider,
                auth_mode=base.auth_mode,
                native_unit=base.native_unit,
                credential_generation=self._scope.credential_generation,
            )
        )
        return pool_id

    async def _confirm_stored(
        self, adapter: ProviderAdapter, snapshot: NativeUsageSnapshot
    ) -> None:
        if self._repository is None:
            return
        await _confirm_stored_for(self._repository, adapter, snapshot)

    async def _record_scoped_quota(self, pool_id: str) -> None:
        if self._scope is None or self._repository is None:
            return
        await _record_scoped_quota_for(
            self._repository, self._quota_repository, self._scope, pool_id
        )

    async def _delegate(self, provider: str, now: datetime) -> SyncResult | None:
        """Sync a provider without a provider-name adapter through its credentials.

        Only the installation-wide service delegates; a credential-scoped
        service already holds the one adapter it was built for.
        """
        if self._scope is not None or self._credential_sync is None:
            return None
        return await self._credential_sync(provider, now)

    def _adapter_for(self, provider: str) -> ProviderAdapter | None:
        for adapter in self._adapters():
            if adapter.name == provider:
                return adapter
        return None

    async def _credential_generation(self, provider: str) -> int:
        """Return the stored credential generation used to reject stale results."""

        if self._scope is not None:
            return self._scope.credential_generation
        if self._repository is None:
            return 0
        pools = await self._repository.list_pools(provider)
        return max(
            (pool.credential_generation for pool in pools if "#" not in pool.pool_id), default=0
        )


async def _confirm_stored_for(
    repository: LimitRepository, adapter: ProviderAdapter, snapshot: NativeUsageSnapshot
) -> None:
    """Tell the adapter that the store now holds its observation, when it asks."""

    stored_hook = getattr(adapter, "usage_snapshot_stored", None)
    if not callable(stored_hook):
        return
    pool = await repository.get_pool(snapshot.pool_id)
    if (
        pool is not None
        and pool.source == snapshot.source
        and pool.observed_at == snapshot.observed_at
    ):
        stored_hook(snapshot)


async def _record_scoped_quota_for(
    repository: LimitRepository,
    quota_repository: SQLiteRepository | None,
    scope: ProviderObservationScope,
    pool_id: str,
) -> None:
    """Project accepted native truth onto the same scoped routing snapshot."""

    if quota_repository is None:
        return
    pool = await repository.get_pool(pool_id)
    if pool is None or pool.stale or pool.observed_at is None:
        return
    source, metadata = _scoped_quota_projection(pool)
    await quota_repository.record_quota(
        QuotaSnapshot(
            provider=pool.provider,
            source=source,
            remaining=pool.remaining,
            limit=pool.allowance,
            reset_at=pool.reset_at,
            observed_at=pool.observed_at,
            unit_kind=pool.native_unit,
            metadata=metadata,
        ),
        credential_id=scope.credential_id,
        pool_id=scope.upstream_pool_id,
        credential_generation=scope.credential_generation,
    )


def _scoped_quota_projection(pool: NativePool) -> tuple[QuotaSource, dict[str, Any]]:
    """Derive routing snapshot source and metadata from the stored native pool."""

    metadata: dict[str, Any] = {"native_sync": True, "native_source": pool.source}
    if pool.source == "local_ledger" and pool.confidence is Confidence.ESTIMATED:
        return QuotaSource.ESTIMATED, metadata
    if pool.source == "vendor_402":
        metadata["exhaustion"] = True
        metadata["exhaustion_status"] = 402
        return QuotaSource.OBSERVED, metadata
    return QuotaSource.AUTHORITATIVE, metadata


def _adapter_auth_mode(adapter: ProviderAdapter) -> AuthMode:
    """Return an adapter's limit rail, defaulting to the keyed rail."""

    mode = getattr(adapter, "limit_auth_mode", None)
    return mode if isinstance(mode, AuthMode) else AuthMode.KEYED


def _cadence_delay(provider: str, interval: int, backoff: int | None) -> int:
    """Return the next-poll delay in seconds for one provider.

    Throttled providers wait at least the later of their vendor cadence and
    the configured interval, plus any failure backoff they are given. The
    resulting delay is bounded by ``MAX_BACKOFF_SECONDS``: a Retry-After
    delay larger than 600 seconds caps at 600 for the ``next_sync_at``
    computation, while non-throttled providers keep their plain interval.
    """

    minimum = _THROTTLED_PROVIDERS.get(provider)
    if minimum is None:
        return interval
    delay = max(interval, minimum)
    if backoff is not None:
        delay = max(delay, backoff)
    return min(delay, MAX_BACKOFF_SECONDS)


def _backoff_seconds(failures: int, retry_after: float | None) -> int:
    """Return the bounded delay before the next attempt.

    A parsed Retry-After delay wins over exponential growth, and a delay
    larger than 600 seconds caps at 600.
    """

    if retry_after is not None:
        return int(max(1, min(MAX_BACKOFF_SECONDS, retry_after)))
    return min(MAX_BACKOFF_SECONDS, 60 * (1 << min(failures - 1, 4)))


def _retry_after(error: Exception) -> float | None:
    """Return the vendor Retry-After delay in seconds when it is a real number.

    ``details["retry_after_seconds"]`` wins over the legacy
    ``details["retry_after"]`` key. Only a real (non-bool) int or float
    greater than or equal to zero is accepted; anything else yields ``None``.
    """

    details = getattr(getattr(error, "error", None), "details", None)
    if not isinstance(details, dict):
        return None
    for key in ("retry_after_seconds", "retry_after"):
        value = details.get(key)
        if isinstance(value, bool):
            continue
        if not isinstance(value, (int, float)):
            continue
        if value >= 0:
            return value
    return None


def _error_code(error: Exception) -> str:
    code = getattr(getattr(error, "error", None), "code", None)
    if isinstance(code, str):
        return code
    return type(error).__name__


def _skipped(provider: str, now: datetime, reason: str) -> SyncResult:
    return SyncResult(
        provider=provider,
        status="skipped",
        observed_at=now,
        next_sync_at=now + timedelta(seconds=DEFAULT_SYNC_INTERVAL_SECONDS),
        reason=reason,
    )
