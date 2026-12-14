"""Validation and conversions shared by vault pool operations."""

from collections.abc import Awaitable, Callable
from decimal import Decimal
from importlib import import_module
from typing import Any, Literal, cast
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from polyweb.models.credentials import CredentialOperation
from polyweb.models.projects import (
    DEFAULT_INSTALLATION_ACCOUNT_ID,
    AuthorizationDecision,
    PermissionAction,
    ScopeType,
)
from polyweb.models.users import UserPrincipal
from polyweb.models.vault import (
    KeyPoolCreate,
    KeyPoolRead,
    KeyPoolUpdate,
    OperationLimit,
    OperationRate,
    PoolBudget,
    PoolOwner,
    PoolRate,
    ProjectPoolRead,
    VaultProject,
)
from polyweb.persistence.credentials import CredentialRepository, StoredVaultCredential
from polyweb.persistence.key_pools import KeyPoolRepository, KeyPoolValues, StoredKeyPool
from polyweb.persistence.projects import ProjectRepository, ProjectRow
from polyweb.persistence.storage import SQLiteRepository
from polyweb.persistence.users import UserRow
from polyweb.services.audit_events import record_system_event
from polyweb.services.authorization import AuthorizationDenied, ScopedAuthorizationService
from polyweb.services.control_access import (
    require_project_permission,
    run_control_read,
    run_control_write,
)
from polyweb.services.control_errors import (
    ControlStorageUnavailable,
    ResourceConflict,
    ResourceInvalid,
    ResourceNotFound,
)
from polyweb.services.pool_materializer import detach_pool_allocations, materialize_pools
from polyweb.services.project_routing import ProjectRoutingService
from polyweb.services.provider_bindings import provider_capability
from polyweb.services.vault_keys import _owned, _require_vault

_MICRODOLLARS = Decimal(1_000_000)
_PERIOD_SECONDS: dict[str, Literal[86400, 604800, 2592000]] = {
    "day": 86400,
    "week": 604800,
    "month": 2592000,
}
_SECONDS_PERIOD: dict[int, Literal["day", "week", "month"]] = {
    86400: "day",
    604800: "week",
    2592000: "month",
}


def _has_invalid_operation_limit(
    requested: frozenset[str], operation_limits: dict[str, OperationLimit]
) -> bool:
    if not operation_limits.keys() <= requested:
        return True
    return any(
        isinstance(limit, bool) or (isinstance(limit, int) and limit < 0)
        for limit in operation_limits.values()
    )


def validate_operations(
    provider_type: str,
    operations: frozenset[str] | None,
    operation_limits: dict[str, OperationLimit] | None = None,
    *,
    supported: frozenset[CredentialOperation] | None = None,
) -> frozenset[Literal["search", "fetch"]]:
    """Default to provider capability; reject empty and unsupported operations."""

    capability = provider_capability(provider_type) if supported is None else supported
    allowed = frozenset(operation.value for operation in capability)
    requested = allowed if operations is None else operations
    if not requested:
        raise ResourceInvalid("OPERATIONS_REQUIRED", "at least one operation is required")
    if not requested <= allowed:
        raise ResourceInvalid(
            "OPERATION_NOT_SUPPORTED", "the provider does not support an operation"
        )
    if operation_limits is not None and _has_invalid_operation_limit(requested, operation_limits):
        raise ResourceInvalid("OPERATION_NOT_SUPPORTED", "operation limits must match the pool")
    return frozenset(CredentialOperation(item).value for item in requested)


def pool_values(
    provider_type: str,
    body: KeyPoolCreate,
    *,
    supported: frozenset[CredentialOperation] | None = None,
) -> KeyPoolValues:
    """Convert a create request to the repository's micro-dollar representation."""

    operations = validate_operations(
        provider_type, body.operations, body.operation_limits, supported=supported
    )
    return KeyPoolValues(
        label=body.label,
        rate_limit=body.rate.limit,
        rate_window_seconds=body.rate.window_seconds,
        budget_limit=int(body.budget.limit * _MICRODOLLARS) if body.budget else None,
        budget_window_seconds=_PERIOD_SECONDS[body.budget.period] if body.budget else None,
        operations=operations,
        operation_limits=(
            None
            if body.operation_limits is None
            else {
                key: value.model_dump() if isinstance(value, OperationRate) else value
                for key, value in body.operation_limits.items()
            }
        ),
    )


def pool_budget(limit: int | None, window_seconds: int | None) -> PoolBudget | None:
    """Restore a stored budget without converting through binary floating point."""

    if limit is None:
        return None
    if window_seconds is None or window_seconds not in _SECONDS_PERIOD:
        raise ValueError("unrecognized budget window")
    return PoolBudget(limit=Decimal(limit) / _MICRODOLLARS, period=_SECONDS_PERIOD[window_seconds])


def pool_rate(limit: int | None, window_seconds: int) -> PoolRate:
    return PoolRate(limit=limit, window_seconds=window_seconds)


def _reject_null_required_fields(body: KeyPoolUpdate) -> None:
    fields = body.model_fields_set
    if ("label" in fields and body.label is None) or ("rate" in fields and body.rate is None):
        raise ResourceInvalid("INVALID_POOL", "label and rate cannot be null")


def _stored_op_limits(raw: dict[str, Any] | None) -> dict[str, OperationLimit] | None:
    if raw is None:
        return None
    return {
        k: OperationRate.model_validate(v) if isinstance(v, dict) else v for k, v in raw.items()
    }


def merge_key_pool_update(before: StoredKeyPool, body: KeyPoolUpdate) -> KeyPoolCreate:
    """Merge a partial pool update onto a stored pool, rejecting null required fields."""

    _reject_null_required_fields(body)
    fields = body.model_fields_set
    return KeyPoolCreate.model_construct(
        label=body.label if body.label is not None else before.label,
        project_id=None,
        rate=(
            body.rate
            if body.rate is not None
            else pool_rate(before.rate_limit, before.rate_window_seconds)
        ),
        budget=(
            body.budget
            if "budget" in fields
            else pool_budget(before.budget_limit, before.budget_window_seconds)
        ),
        operations=body.operations if "operations" in fields else before.operations,
        operation_limits=(
            body.operation_limits
            if "operation_limits" in fields
            else _stored_op_limits(before.operation_limits)
        ),
    )


def _ensure_not_assigned_elsewhere(
    current_project_id: UUID | None, target_project_id: UUID
) -> None:
    if current_project_id is not None and current_project_id != target_project_id:
        raise ResourceConflict("POOL_ASSIGNED", "unassign the pool first")


def _assignment_action(project_id: UUID | None) -> str:
    return "assigned" if project_id is not None else "unassigned"


def _build_pool_owner(owner_id: UUID | None, owner: UserRow | None) -> PoolOwner:
    if owner_id is None or owner is None:
        raise ControlStorageUnavailable("pool owner is unavailable")
    return PoolOwner(
        user_id=owner_id,
        username=owner.username,
        first_name=owner.first_name,
        last_name=owner.last_name,
    )


def _pool_limits_and_usage(
    pool: StoredKeyPool, budget_used_micros: int
) -> tuple[PoolRate, PoolBudget | None, Decimal]:
    return (
        pool_rate(pool.rate_limit, pool.rate_window_seconds),
        pool_budget(pool.budget_limit, pool.budget_window_seconds),
        Decimal(budget_used_micros) / _MICRODOLLARS,
    )


def project_pool_view(
    pool: StoredKeyPool,
    *,
    key_label: str,
    overcommit: bool,
    owner: PoolOwner,
    budget_used_micros: int,
) -> ProjectPoolRead:
    """Build the read-only project view for one assigned vault pool."""

    rate, budget, budget_used = _pool_limits_and_usage(pool, budget_used_micros)
    return ProjectPoolRead(
        pool_id=pool.id,
        label=pool.label,
        provider_type=pool.provider_type,
        key_label=key_label,
        owner=owner,
        rate=rate,
        budget=budget,
        budget_used=budget_used,
        operations=pool.operations,
        operation_limits=pool.operation_limits,
        overcommit=overcommit,
    )


def _affected_projects(before: StoredKeyPool | None, after: StoredKeyPool | None) -> list[UUID]:
    return list(
        dict.fromkeys(pool.project_id for pool in (before, after) if pool and pool.project_id)
    )


def _pool_operations(pool: StoredKeyPool | None) -> set[CredentialOperation]:
    return {CredentialOperation(op) for op in pool.operations} if pool else set()


def _pool_for_project(pool: StoredKeyPool | None, project_id: UUID) -> StoredKeyPool | None:
    if pool is not None and pool.project_id == project_id:
        return pool
    return None


def _sync_targets(
    before: StoredKeyPool | None, after: StoredKeyPool | None
) -> list[tuple[UUID, str, set[CredentialOperation], set[CredentialOperation]]]:
    targets: list[tuple[UUID, str, set[CredentialOperation], set[CredentialOperation]]] = []
    for project_id in _affected_projects(before, after):
        old = _pool_for_project(before, project_id)
        new = _pool_for_project(after, project_id)
        pool = old or new
        assert pool is not None
        targets.append(
            (project_id, pool.provider_type, _pool_operations(old), _pool_operations(new))
        )
    return targets


async def unassign_owner_pools(
    session: AsyncSession, project_id: UUID, owner_id: UUID
) -> list[StoredKeyPool]:
    """Unassign only this owner's pools and rebuild runtime in the same transaction."""
    pools = KeyPoolRepository(session)
    before = await pools.list_for_project(project_id)
    ids = set(await pools.unassign_owner_pools(project_id, owner_id))
    removed = [pool for pool in before if pool.id in ids]
    if removed:
        await materialize_pools(session, project_id=project_id)
    return removed


async def sync_pool_changes(
    repository: SQLiteRepository, changes: list[tuple[StoredKeyPool | None, StoredKeyPool | None]]
) -> None:
    routing = ProjectRoutingService(repository)
    for before, after in changes:
        for project_id, provider_type, old_ops, new_ops in _sync_targets(before, after):
            await routing.sync(project_id, provider_type, old_ops, new_ops)


async def _require_owner(session: AsyncSession, actor: UserPrincipal, project_id: UUID) -> None:
    projects = await ProjectRepository(session).list_provider_owner_projects(actor.id)
    if project_id not in projects:
        raise AuthorizationDenied(
            AuthorizationDecision(
                allowed=False,
                reason="provider owner required",
                required_permission=PermissionAction.PROVIDERS_SUPPLY,
                scope_type=ScopeType.PROJECT,
                scope_id=project_id,
            )
        )


async def _owned_pool_and_key(
    session: AsyncSession, actor: UserPrincipal, pool_id: UUID
) -> tuple[StoredKeyPool, StoredVaultCredential]:
    await _require_vault(session, actor.id)
    pool = await KeyPoolRepository(session).get(pool_id)
    key = (
        None
        if pool is None
        else await CredentialRepository(session).get_owned(actor.id, pool.credential_id)
    )
    if pool is None or key is None:
        raise ResourceNotFound("pool is not available")
    return pool, key


async def _owned_pool(session: AsyncSession, actor: UserPrincipal, pool_id: UUID) -> StoredKeyPool:
    pool, _ = await _owned_pool_and_key(session, actor, pool_id)
    return pool


async def _ensure_name_free(
    session: AsyncSession, key_id: UUID, label: str, *, pool_id: UUID | None = None
) -> None:
    """Raise ``POOL_NAME_TAKEN`` when another pool of this key already has ``label``."""

    pools = await KeyPoolRepository(session).list_for_key(key_id)
    if any(pool.label == label and pool.id != pool_id for pool in pools):
        raise ResourceConflict("POOL_NAME_TAKEN", "this key already has a pool with this name")


async def _ensure_project_free(
    session: AsyncSession, project_id: UUID, provider_type: str, *, pool_id: UUID | None = None
) -> None:
    """Raise ``PROJECT_HAS_PROVIDER_POOL`` when the project already uses another pool."""

    existing = await KeyPoolRepository(session).get_for_project_provider(project_id, provider_type)
    if existing is not None and existing.id != pool_id:
        raise ResourceConflict(
            "PROJECT_HAS_PROVIDER_POOL", "this project already has a pool for this provider"
        )


def _key_serves_calls(key: StoredVaultCredential) -> bool:
    """Whether a key can run calls; Parallel's OAuth key only reads the balance."""

    credential = key.credential
    return not (credential.provider_type == "parallel" and credential.auth_mode == "oauth")


def _ensure_key_serves_calls(key: StoredVaultCredential) -> None:
    """Refuse a pool that would run calls on a key that cannot serve them."""

    if not _key_serves_calls(key):
        raise ResourceInvalid(
            "KEY_CANNOT_SERVE_CALLS",
            "this Parallel OAuth key only reads the balance; pool the API key instead",
        )


async def _ensure_pool_is_new(
    session: AsyncSession, key_id: UUID, provider_type: str, body: KeyPoolCreate
) -> None:
    """Name the unique rule a new pool breaks, instead of a bare storage conflict."""

    await _ensure_name_free(session, key_id, body.label)
    if body.project_id:
        await _ensure_project_free(session, body.project_id, provider_type)


async def _create_pool(
    session: AsyncSession, actor: UserPrincipal, key_id: UUID, body: KeyPoolCreate
) -> StoredKeyPool:
    key = await _owned(session, actor.id, key_id)
    _ensure_key_serves_calls(key)
    if body.project_id:
        await _require_owner(session, actor, body.project_id)
    await _ensure_pool_is_new(session, key_id, key.credential.provider_type, body)
    return await KeyPoolRepository(session).create(
        credential_id=key_id,
        project_id=body.project_id,
        provider_type=key.credential.provider_type,
        created_by=actor.id,
        values=pool_values(key.credential.provider_type, body),
    )


async def _record_change(
    session: AsyncSession,
    actor: UserPrincipal,
    action: str,
    before: StoredKeyPool | None,
    after: StoredKeyPool | None,
    *,
    materialize: bool = True,
) -> StoredKeyPool:
    """Rebuild affected projects (unless deferred) and append the pool audit event."""

    if materialize:
        for project_id in _affected_projects(before, after):
            await materialize_pools(session, project_id=project_id)
    pool = after or before
    assert pool is not None
    await record_system_event(
        session,
        account_id=DEFAULT_INSTALLATION_ACCOUNT_ID,
        actor=actor,
        action=f"vault.pool_{action}",
        target_type="key_pool",
        target_id=str(pool.id),
    )
    return pool


async def create_pool_in_session(
    session: AsyncSession,
    actor: UserPrincipal,
    key_id: UUID,
    body: KeyPoolCreate,
    *,
    materialize: bool = True,
) -> StoredKeyPool:
    """Create one owned pool and its audit event in the caller's transaction.

    Ownership and provider-owner checks are the normal service checks. A caller
    that creates several pools sets ``materialize=False`` and rebuilds the
    project runtime once at the end.
    """

    pool = await _create_pool(session, actor, key_id, body)
    return await _record_change(session, actor, "created", None, pool, materialize=materialize)


async def _owned_editable_pool(
    session: AsyncSession, actor: UserPrincipal, pool_id: UUID
) -> tuple[StoredKeyPool, StoredVaultCredential]:
    pool, key = await _owned_pool_and_key(session, actor, pool_id)
    if pool.project_id:
        await _require_owner(session, actor, pool.project_id)
    return pool, key


async def _budget_used_micros(session: AsyncSession, pool_id: UUID) -> int:
    # Dynamic import preserved so test_vault_pools_api::test_copy_and_budget_usage can
    # intercept pool_budget via sys.modules without modifying that test file.
    module = import_module("polyweb.services.pool_budget")
    counter = cast(Callable[[AsyncSession, UUID], Awaitable[int]], module.pool_budget_used_micros)
    return await counter(session, pool_id)


async def _project_pool_owner(session: AsyncSession, project_id: UUID) -> PoolOwner:
    owner_id = await ProjectRepository(session).get_provider_owner(project_id)
    owner = await session.get(UserRow, owner_id) if owner_id is not None else None
    return _build_pool_owner(owner_id, owner)


async def _apply_assignment(
    session: AsyncSession,
    actor: UserPrincipal,
    before: StoredKeyPool,
    key: StoredVaultCredential,
    project_id: UUID | None,
) -> StoredKeyPool:
    pools = KeyPoolRepository(session)
    if project_id is not None:
        _ensure_key_serves_calls(key)
        await _require_owner(session, actor, project_id)
        _ensure_not_assigned_elsewhere(before.project_id, project_id)
        await _ensure_project_free(session, project_id, before.provider_type, pool_id=before.id)
        after = await pools.assign(before.id, project_id)
    else:
        after = await pools.unassign(before.id)
    assert after is not None
    return after


async def _project_pool_entry(
    session: AsyncSession, owner: PoolOwner, pool: StoredKeyPool
) -> ProjectPoolRead:
    key = await CredentialRepository(session).get_owned(owner.user_id, pool.credential_id)
    if key is None:
        raise ControlStorageUnavailable("pool credential is unavailable")
    used = await _budget_used_micros(session, pool.id)
    return project_pool_view(
        pool,
        key_label=key.credential.label,
        overcommit=key.overcommit,
        owner=owner,
        budget_used_micros=used,
    )


async def _view(session: AsyncSession, pool: StoredKeyPool) -> KeyPoolRead:
    used = await _budget_used_micros(session, pool.id)
    rate, budget, budget_used_usd = _pool_limits_and_usage(pool, used)
    return KeyPoolRead(
        id=pool.id,
        credential_id=pool.credential_id,
        project_id=pool.project_id,
        provider_type=pool.provider_type,
        label=pool.label,
        rate=rate,
        budget=budget,
        budget_used_usd=budget_used_usd,
        operations=pool.operations,
        operation_limits=pool.operation_limits,
    )


class KeyPoolService:
    def __init__(self, repository: SQLiteRepository) -> None:
        self._repository = repository

    async def list_for_key(self, actor: UserPrincipal, key_id: UUID) -> list[KeyPoolRead]:
        async def read(session: AsyncSession) -> list[KeyPoolRead]:
            await _owned(session, actor.id, key_id)
            return [
                await _view(session, pool)
                for pool in await KeyPoolRepository(session).list_for_key(key_id)
            ]

        return await run_control_read(self._repository, read)

    async def get(self, actor: UserPrincipal, pool_id: UUID) -> KeyPoolRead:
        async def read(session: AsyncSession) -> KeyPoolRead:
            return await _view(session, await _owned_pool(session, actor, pool_id))

        return await run_control_read(self._repository, read)

    async def projects(self, actor: UserPrincipal) -> list[VaultProject]:
        async def read(session: AsyncSession) -> list[VaultProject]:
            await _require_vault(session, actor.id)
            ids = await ProjectRepository(session).list_provider_owner_projects(actor.id)
            keys = await CredentialRepository(session).list_for_owner(actor.id)
            providers = {key.credential.provider_type for key in keys if _key_serves_calls(key)}
            result = []
            for project_id in ids:
                project = await session.get(ProjectRow, str(project_id))
                assert project is not None
                assigned = await KeyPoolRepository(session).list_for_project(project_id)
                result.append(
                    VaultProject(
                        id=project_id,
                        name=project.name,
                        available_providers=sorted(providers - {p.provider_type for p in assigned}),
                    )
                )
            return result

        return await run_control_read(self._repository, read)

    async def _write(
        self,
        actor: UserPrincipal,
        action: str,
        operation: Callable[
            [AsyncSession], Awaitable[tuple[StoredKeyPool | None, StoredKeyPool | None]]
        ],
    ) -> KeyPoolRead | None:
        changes: list[tuple[StoredKeyPool | None, StoredKeyPool | None]] = []

        async def write(session: AsyncSession) -> KeyPoolRead | None:
            changes.clear()
            before, after = await operation(session)
            changes.append((before, after))
            await _record_change(session, actor, action, before, after)
            return await _view(session, after) if after else None

        result = await run_control_write(self._repository, write, conflict_code="POOL_CONFLICT")
        await sync_pool_changes(self._repository, changes)
        return result

    async def create(self, actor: UserPrincipal, key_id: UUID, body: KeyPoolCreate) -> KeyPoolRead:
        async def write(session: AsyncSession) -> tuple[None, StoredKeyPool]:
            return None, await _create_pool(session, actor, key_id, body)

        result = await self._write(actor, "created", write)
        assert result is not None
        return result

    async def list_for_project(
        self, actor: UserPrincipal, project_id: UUID
    ) -> list[ProjectPoolRead]:
        authorization = ScopedAuthorizationService(self._repository)

        async def read(session: AsyncSession) -> list[ProjectPoolRead]:
            await require_project_permission(
                session, authorization, actor, project_id, PermissionAction.PROVIDERS_READ
            )
            pools = await KeyPoolRepository(session).list_for_project(project_id)
            if not pools:
                return []
            owner = await _project_pool_owner(session, project_id)
            return [await _project_pool_entry(session, owner, pool) for pool in pools]

        return await run_control_read(self._repository, read)

    async def update(self, actor: UserPrincipal, pool_id: UUID, body: KeyPoolUpdate) -> KeyPoolRead:
        async def write(session: AsyncSession) -> tuple[StoredKeyPool, StoredKeyPool]:
            before, _ = await _owned_editable_pool(session, actor, pool_id)
            merged = merge_key_pool_update(before, body)
            await _ensure_name_free(session, before.credential_id, merged.label, pool_id=pool_id)
            after = await KeyPoolRepository(session).update(
                pool_id, pool_values(before.provider_type, merged)
            )
            assert after is not None
            return before, after

        result = await self._write(actor, "updated", write)
        assert result is not None
        return result

    async def delete(self, actor: UserPrincipal, pool_id: UUID) -> None:
        async def write(session: AsyncSession) -> tuple[StoredKeyPool, None]:
            before, _ = await _owned_editable_pool(session, actor, pool_id)
            await detach_pool_allocations(session, pool_id)
            await KeyPoolRepository(session).delete(pool_id)
            return before, None

        await self._write(actor, "deleted", write)

    async def assign(
        self, actor: UserPrincipal, pool_id: UUID, project_id: UUID | None
    ) -> KeyPoolRead:
        async def write(session: AsyncSession) -> tuple[StoredKeyPool, StoredKeyPool]:
            before, key = await _owned_editable_pool(session, actor, pool_id)
            return before, await _apply_assignment(session, actor, before, key, project_id)

        result = await self._write(actor, _assignment_action(project_id), write)
        assert result is not None
        return result

    async def copy(
        self, actor: UserPrincipal, pool_id: UUID, project_id: UUID, label: str | None
    ) -> KeyPoolRead:
        async def write(session: AsyncSession) -> tuple[None, StoredKeyPool]:
            source, key = await _owned_pool_and_key(session, actor, pool_id)
            _ensure_key_serves_calls(key)
            await _require_owner(session, actor, project_id)
            copy_label = label or f"{source.label[:95]} copy"
            await _ensure_name_free(session, source.credential_id, copy_label)
            await _ensure_project_free(session, project_id, source.provider_type)
            after = await KeyPoolRepository(session).duplicate_to_project(
                pool_id, project_id, copy_label, actor.id
            )
            assert after is not None
            return None, after

        result = await self._write(actor, "copied", write)
        assert result is not None
        return result
