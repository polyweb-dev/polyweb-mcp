"""Shared manual native-anchor read and pure response builder.

The existing manual-quota feature already stores one native allowance, its
current use, a billing window, and an update time per provider in
``runtime_settings``. This module owns that read and its response projection so
both the control routes and the provider-limits service can reuse it without
importing router code.

The anchor is an operator estimate, not vendor funds. Its projected capacity
stays ``estimated`` and its source stays ``Manual entry``.

A record can also name one key or one shared pool (TASK-000070). Such a
record replaces that balance owner's stored denial, becomes the newest routing
observation of the owner, and retires the cached adapters of its keys, so the
rebuilt adapters restore their state from the record instead of a 402.
"""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from pydantic import ValidationError

from polyweb.infrastructure.dates import reset_day_from_billing_period
from polyweb.infrastructure.secrets import ProviderName
from polyweb.models.contracts import (
    ManualQuota,
    ManualQuotaResponse,
    ManualQuotaUpdate,
    QuotaSnapshot,
    QuotaSource,
    manual_quota_remaining,
    manual_quota_remaining_percent,
)
from polyweb.models.credentials import CredentialOperation
from polyweb.models.projects import DEFAULT_INSTALLATION_ACCOUNT_ID, CredentialInstanceRead
from polyweb.models.provider_limits import ManualAnchorRejectedError, ProviderObservationScope
from polyweb.persistence.credentials import CredentialRepository
from polyweb.persistence.pools import UpstreamPoolRepository
from polyweb.persistence.storage import SQLiteRepository

MANUAL_QUOTA_PREFIX = "manual_quota:"
MANUAL_ANCHOR_SOURCE = "manual_anchor"


class ManualQuotaScopeError(ValueError):
    """The requested key or pool scope does not belong to the provider."""


@dataclass(frozen=True)
class ManualQuotaScope:
    """The balance owner one manual record applies to: one key or one shared pool."""

    observation: ProviderObservationScope
    credential_ids: frozenset[UUID]

    @property
    def credential_id(self) -> UUID | None:
        """The named key, or ``None`` for a shared pool."""

        return None if self.observation.upstream_pool_id else self.observation.credential_id

    @property
    def pool_id(self) -> UUID | None:
        """The named shared pool, or ``None`` for one key."""

        return self.observation.upstream_pool_id

    def suffix(self) -> str:
        """Return the scope part of the settings key, matching the native pool id."""

        return self.observation.native_pool_id("").lstrip("#")


def manual_quota_key(provider: ProviderName, scope: ManualQuotaScope | None = None) -> str:
    """Return the runtime-settings key for a provider or key-scoped billing anchor."""

    base = f"{MANUAL_QUOTA_PREFIX}{provider.value}"
    return base if scope is None else f"{base}#{scope.suffix()}"


def manual_quota_response(
    provider: ProviderName,
    quota: ManualQuota,
    updated_at: datetime,
    scope: ManualQuotaScope | None = None,
) -> ManualQuotaResponse:
    """Build the ESTIMATED capacity view with Decimal-exact derived fields."""

    return ManualQuotaResponse(
        provider=provider.value,
        billing_start=quota.billing_start,
        billing_end=quota.billing_end,
        allowance=quota.allowance,
        current_usage=quota.current_usage,
        remaining=manual_quota_remaining(quota.allowance, quota.current_usage),
        remaining_percent=manual_quota_remaining_percent(quota.allowance, quota.current_usage),
        source=QuotaSource.ESTIMATED,
        updated_at=updated_at,
        note=quota.note,
        credential_id=scope.credential_id if scope is not None else None,
        pool_id=scope.pool_id if scope is not None else None,
    )


async def load_manual_quota(
    repository: SQLiteRepository | None,
    provider: ProviderName,
    scope: ManualQuotaScope | None = None,
    *,
    only_owner: bool = False,
) -> ManualQuotaResponse | None:
    """Return the stored billing anchor view, or ``None`` when absent or corrupt.

    A record of one key or pool lives under that balance owner's settings
    key, whether the request named the owner or the route inferred it. A
    provider-level record saved before scopes existed still applies to the
    owner it names, or to the provider's only balance owner
    (``only_owner``).
    """

    if scope is not None:
        payload = await _safe_runtime_setting(repository, manual_quota_key(provider, scope))
        if isinstance(payload, dict):
            return _anchor_from_payload(provider, payload)
    payload = await _safe_runtime_setting(repository, manual_quota_key(provider))
    if not isinstance(payload, dict):
        return None
    if scope is not None and not _provider_record_applies(payload, scope, only_owner):
        return None
    return _anchor_from_payload(provider, payload)


def manual_quota_payload(
    quota: ManualQuota, updated_at: datetime, scope: ManualQuotaScope | None = None
) -> dict[str, str | None]:
    """Return the stored runtime-settings payload for one anchor."""

    payload: dict[str, str | None] = {
        "billing_start": quota.billing_start.isoformat(),
        "billing_end": quota.billing_end.isoformat(),
        "allowance": str(quota.allowance),
        "current_usage": str(quota.current_usage),
        "note": quota.note,
        "updated_at": updated_at.isoformat(),
    }
    if scope is not None and scope.credential_id is not None:
        payload["credential_id"] = str(scope.credential_id)
    if scope is not None and scope.pool_id is not None:
        payload["pool_id"] = str(scope.pool_id)
    return payload


def manual_quota_record(
    provider: ProviderName,
    update: ManualQuotaUpdate,
    now: datetime,
    scope: ManualQuotaScope | None = None,
) -> ManualQuotaResponse:
    """Return the ESTIMATED capacity view of one record before it is stored."""

    quota = ManualQuota.model_validate(update.model_dump(mode="json"))
    return manual_quota_response(provider, quota, now, scope)


async def persist_manual_quota(
    repository: SQLiteRepository | None,
    provider: ProviderName,
    update: ManualQuotaUpdate,
    now: datetime,
    scope: ManualQuotaScope | None = None,
    *,
    only_owner: bool = False,
) -> ManualQuotaResponse:
    """Persist the billing anchor and return its ESTIMATED capacity view.

    A record of one key or pool is stored under that balance owner's
    settings key, the same key for a named and an inferred scope, so GET,
    PUT and DELETE always meet the same record. It replaces a provider-level
    record saved before scopes existed for the same owner. A record without
    a balance owner keeps the provider key.
    """

    quota = ManualQuota.model_validate(update.model_dump(mode="json"))
    if repository is not None:
        await repository.set_runtime_setting(
            manual_quota_key(provider, scope), manual_quota_payload(quota, now, scope)
        )
        await _clear_provider_record(repository, provider, scope, only_owner)
    return manual_quota_response(provider, quota, now, scope)


async def clear_manual_quota(
    repository: SQLiteRepository | None,
    provider: ProviderName,
    scope: ManualQuotaScope | None = None,
    *,
    only_owner: bool = False,
) -> None:
    """Clear the billing anchor idempotently; unknown providers never reach here.

    A scoped delete also clears a provider-level record saved before scopes
    existed when that record applies to the same owner.
    """

    if repository is None:
        return
    await repository.set_runtime_setting(manual_quota_key(provider, scope), None)
    await _clear_provider_record(repository, provider, scope, only_owner)


async def _clear_provider_record(
    repository: SQLiteRepository,
    provider: ProviderName,
    scope: ManualQuotaScope | None,
    only_owner: bool,
) -> None:
    """Remove the provider-level record when it describes one scoped owner."""

    if scope is None:
        return
    key = manual_quota_key(provider)
    payload = await _safe_runtime_setting(repository, key)
    if isinstance(payload, dict) and _provider_record_applies(payload, scope, only_owner):
        await repository.set_runtime_setting(key, None)


def _provider_record_applies(
    payload: dict[object, object], scope: ManualQuotaScope, only_owner: bool
) -> bool:
    """Return whether a provider-level record describes one balance owner.

    A record that names a key or pool applies to that owner. A record that
    names none applies only when the owner is the provider's only one.
    """

    try:
        pool_id = _uuid(payload.get("pool_id"))
        credential_id = _uuid(payload.get("credential_id"))
    except ValueError:
        return False
    if pool_id is not None:
        return pool_id == scope.pool_id
    if credential_id is not None:
        return scope.pool_id is None and credential_id in scope.credential_ids
    return only_owner


async def resolve_manual_quota_scope(
    repository: SQLiteRepository | None,
    provider: ProviderName,
    *,
    credential_id: UUID | None = None,
    pool_id: UUID | None = None,
) -> ManualQuotaScope | None:
    """Return the balance owner a manual record applies to, or ``None`` for the provider.

    The eligible keys are the provider's active API-key credentials. Keyless
    credentials have no balance, and an OAuth credential (Parallel) reports its
    own vendor balance outside the keyed pool (TASK-000077), so a manual record
    never targets either. Each distinct upstream pool linked by eligible keys is
    its own balance owner, so a key linked to different search and fetch pools
    contributes both pools. A named key resolves to its single balance owner
    (or raises when linked to multiple pools), a named pool must hold an
    eligible key, and without a name the provider's only balance owner applies.
    With several owners and no name the record stays provider-level, because
    the caller did not say which balance it describes.
    """

    if credential_id is not None and pool_id is not None:
        raise ManualQuotaScopeError("name either a key or a pool, not both")
    if repository is None:
        if credential_id is not None or pool_id is not None:
            raise ManualQuotaScopeError("no credential store is available")
        return None
    async with repository.session() as session:
        credentials = [
            credential
            for credential in await CredentialRepository(session).list_active_for_provider(
                account_id=DEFAULT_INSTALLATION_ACCOUNT_ID, provider_type=provider.value
            )
            if credential.auth_mode == "api_key"
        ]
        links = await UpstreamPoolRepository(session).links_for_credentials(
            credential_ids={credential.id for credential in credentials}
        )
    return _resolve_owner_scope(credentials, links, credential_id=credential_id, pool_id=pool_id)


async def project_manual_record(
    repository: SQLiteRepository | None,
    limits: Any,
    provider: ProviderName,
    anchor: ManualQuotaResponse | None,
    scope: ManualQuotaScope | None,
    *,
    retire: Callable[[set[UUID]], None] | None = None,
) -> None:
    """Apply one manual record, or its deletion, to the limit store and adapters.

    The native anchor goes to the provider's pool, or to the scoped pool of a
    key or shared pool, where it replaces a stored 402 or zero. A scoped record
    is also stored as the owner's newest routing observation, so routing and
    rebuilt adapters read it instead of the older denial, and the owner's
    cached adapters are retired so their in-memory blocks are dropped.

    A deletion that finds no manual record at the owner's pool changes
    nothing: a vendor 402 and the adapters that hold it stay as they are.

    A record the limit store rejects (a newer vendor fact holds the pool or
    the scoped key's generation changed) or whose routing write is refused
    raises :class:`ManualAnchorRejectedError` before any adapter is retired
    or the runtime setting is changed, so no zero routing snapshot is stored
    as if it were the record and no refused write reports success. The routing
    snapshot is stamped no earlier than the owner's newest snapshot, so a
    stale adapter hydration written just before it cannot outrank it.
    """

    if limits is None:
        return
    pool = await limits.apply_manual_anchor(
        provider.value, anchor, scope.observation if scope is not None else None
    )
    if scope is None or (anchor is None and pool is None):
        return
    if repository is not None and pool is not None:
        recorded = await repository.record_quota(
            QuotaSnapshot(
                provider=provider.value,
                source=QuotaSource.ESTIMATED,
                remaining=pool.remaining,
                limit=pool.allowance,
                unit_kind=pool.native_unit,
                observed_at=pool.observed_at or datetime.now(UTC),
                reset_at=pool.reset_at,
                metadata={"manual_anchor": anchor is not None, "window": "monthly"},
            ),
            credential_id=scope.observation.credential_id,
            pool_id=scope.pool_id,
            credential_generation=scope.observation.credential_generation,
            newest=True,
        )
        if not recorded:
            raise ManualAnchorRejectedError(pool.pool_id)
    if retire is not None:
        retire(set(scope.credential_ids))


async def resolve_manual_reset_day(
    repository: SQLiteRepository | None,
    provider: ProviderName,
    *,
    credential_id: UUID | None = None,
    pool_id: UUID | None = None,
) -> int | None:
    """Return the monthly reset day inferred from a matching manual quota record."""
    if repository is None:
        return None
    anchor = await _load_direct_scoped_anchor(repository, provider, credential_id, pool_id)
    if anchor is None:
        anchor = await _resolve_scoped_or_provider_anchor(
            repository, provider, credential_id, pool_id
        )
    if anchor is None:
        return None
    return reset_day_from_billing_period(anchor.billing_start, anchor.billing_end)


async def _load_anchor_at_key(
    repository: SQLiteRepository, provider: ProviderName, key: str
) -> ManualQuotaResponse | None:
    """Read and decode a manual quota anchor stored under ``key``."""
    payload = await _safe_runtime_setting(repository, key)
    return _anchor_from_payload(provider, payload) if isinstance(payload, dict) else None


async def _load_direct_scoped_anchor(
    repository: SQLiteRepository,
    provider: ProviderName,
    credential_id: UUID | None,
    pool_id: UUID | None,
) -> ManualQuotaResponse | None:
    """Read the direct pool- or key-scoped manual quota record without querying credentials."""
    if pool_id is not None:
        suffix = f"pool:{pool_id}"
    elif credential_id is not None:
        suffix = f"cred:{credential_id}"
    else:
        return None
    return await _load_anchor_at_key(
        repository, provider, f"{MANUAL_QUOTA_PREFIX}{provider.value}#{suffix}"
    )


async def _safe_inferred_scope(
    repository: SQLiteRepository, provider: ProviderName
) -> ManualQuotaScope | None:
    """Resolve the provider's single balance owner, degrading repository errors to ``None``."""
    try:
        return await resolve_manual_quota_scope(repository, provider)
    except Exception:
        return None


async def _load_legacy_scoped_anchor(
    repository: SQLiteRepository,
    provider: ProviderName,
    *,
    credential_id: UUID | None,
    pool_id: UUID | None,
) -> ManualQuotaResponse | None:
    """Fallback to the legacy provider-level key when explicit scope resolution fails."""
    anchor = await _load_anchor_at_key(repository, provider, manual_quota_key(provider))
    if anchor is None:
        return None
    matches = (
        anchor.pool_id == pool_id
        if pool_id is not None
        else anchor.pool_id is None and anchor.credential_id == credential_id
    )
    return anchor if matches else None


async def _resolve_explicit_anchor(
    repository: SQLiteRepository,
    provider: ProviderName,
    inferred: ManualQuotaScope | None,
    *,
    credential_id: UUID | None,
    pool_id: UUID | None,
) -> ManualQuotaResponse | None:
    """Resolve a manual quota anchor for an explicit pool or credential scope."""
    target_credential_id = None if pool_id is not None else credential_id
    try:
        explicit = await resolve_manual_quota_scope(
            repository, provider, credential_id=target_credential_id, pool_id=pool_id
        )
    except ManualQuotaScopeError:
        return await _load_legacy_scoped_anchor(
            repository, provider, credential_id=credential_id, pool_id=pool_id
        )
    except Exception:
        return None
    only_owner = inferred is not None and explicit == inferred
    return await load_manual_quota(repository, provider, explicit, only_owner=only_owner)


async def _resolve_scoped_or_provider_anchor(
    repository: SQLiteRepository,
    provider: ProviderName,
    credential_id: UUID | None,
    pool_id: UUID | None,
) -> ManualQuotaResponse | None:
    inferred = await _safe_inferred_scope(repository, provider)
    if credential_id is None and pool_id is None:
        return await load_manual_quota(
            repository, provider, inferred, only_owner=inferred is not None
        )
    return await _resolve_explicit_anchor(
        repository, provider, inferred, credential_id=credential_id, pool_id=pool_id
    )


def _balance_pools(links: list[Any]) -> dict[UUID, tuple[UUID, ...]]:
    """Map each linked credential to its distinct shared pools in operation order."""

    pools: dict[UUID, list[UUID]] = {}
    for operation in (CredentialOperation.SEARCH, CredentialOperation.FETCH):
        for link in links:
            if link.operation is operation:
                linked = pools.setdefault(link.credential_id, [])
                if link.pool_id not in linked:
                    linked.append(link.pool_id)
    return {credential_id: tuple(pool_ids) for credential_id, pool_ids in pools.items()}


def _balance_owners(
    credentials: list[CredentialInstanceRead], links: list[Any]
) -> tuple[
    dict[UUID, tuple[UUID, ...]],
    dict[UUID, list[CredentialInstanceRead]],
    dict[UUID, CredentialInstanceRead],
]:
    """Partition active keys into shared-pool member lists and unpooled keys."""

    credential_pools = _balance_pools(links)
    pool_members: dict[UUID, list[CredentialInstanceRead]] = {}
    unpooled: dict[UUID, CredentialInstanceRead] = {}
    for credential in credentials:
        linked = credential_pools.get(credential.id, ())
        if linked:
            for linked_pool in linked:
                pool_members.setdefault(linked_pool, []).append(credential)
        else:
            unpooled[credential.id] = credential
    return credential_pools, pool_members, unpooled


def _resolve_owner_scope(
    credentials: list[CredentialInstanceRead],
    links: list[Any],
    *,
    credential_id: UUID | None,
    pool_id: UUID | None,
) -> ManualQuotaScope | None:
    """Resolve one explicit or inferred balance owner from active keys and pool links."""

    credential_pools, pool_members, unpooled = _balance_owners(credentials, links)
    if credential_id is not None:
        return _resolve_credential_scope(credentials, credential_pools, pool_members, credential_id)
    if pool_id is not None:
        members = pool_members.get(pool_id)
        if not members:
            raise ManualQuotaScopeError("the pool holds no active key of this provider")
        return _scope(members, pool_id)
    if len(pool_members) + len(unpooled) != 1:
        return None
    if pool_members:
        only_pool, members = next(iter(pool_members.items()))
        return _scope(members, only_pool)
    return _scope([next(iter(unpooled.values()))], None)


def _resolve_credential_scope(
    credentials: list[CredentialInstanceRead],
    credential_pools: dict[UUID, tuple[UUID, ...]],
    pool_members: dict[UUID, list[CredentialInstanceRead]],
    credential_id: UUID,
) -> ManualQuotaScope:
    """Resolve a named key to its single pool or unpooled balance owner."""

    match = next((item for item in credentials if item.id == credential_id), None)
    if match is None:
        raise ManualQuotaScopeError("the key is not an active key of this provider")
    linked = credential_pools.get(match.id, ())
    if len(linked) > 1:
        raise ManualQuotaScopeError("the key is linked to multiple pools; name a pool instead")
    if linked:
        return _scope(pool_members[linked[0]], linked[0])
    return _scope([match], None)


def _scope(members: list[CredentialInstanceRead], pool_id: UUID | None) -> ManualQuotaScope:
    first = members[0]
    return ManualQuotaScope(
        observation=ProviderObservationScope(
            credential_id=first.id,
            upstream_pool_id=pool_id,
            credential_generation=first.generation,
        ),
        credential_ids=frozenset(member.id for member in members),
    )


def _anchor_from_payload(
    provider: ProviderName, payload: dict[object, object]
) -> ManualQuotaResponse | None:
    """Decode one stored anchor payload into its response view."""

    raw_updated_at = payload.get("updated_at")
    quota_payload = {
        key: payload.get(key)
        for key in ("billing_start", "billing_end", "allowance", "current_usage", "note")
    }
    try:
        quota = ManualQuota.model_validate(quota_payload)
        updated_at = (
            datetime.fromisoformat(str(raw_updated_at)) if isinstance(raw_updated_at, str) else None
        )
        credential_id = _uuid(payload.get("credential_id"))
        pool_id = _uuid(payload.get("pool_id"))
    except (ValidationError, ValueError):
        return None
    if updated_at is None:
        return None
    return manual_quota_response(provider, quota, updated_at).model_copy(
        update={"credential_id": credential_id, "pool_id": pool_id}
    )


def _uuid(value: object) -> UUID | None:
    return UUID(value) if isinstance(value, str) else None


async def _safe_runtime_setting(repository: SQLiteRepository | None, key: str) -> object:
    """Read a runtime setting, degrading repository failures to ``None``."""

    if repository is None:
        return None
    try:
        return await repository.get_runtime_setting(key)
    except Exception:
        return None
