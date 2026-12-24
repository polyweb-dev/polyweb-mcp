"""Explicit team pool mapping for ScrapeCreators vault keys.

ScrapeCreators API keys can belong to a shared team whose prepaid credits live
on one account-scoped upstream pool. Team membership is never inferred from
balances: system administrators explicitly create a team pool and link or
unlink keys they own, guarded by live ``system.pools.manage``.
"""

from __future__ import annotations

import re
from uuid import UUID, uuid4

from sqlalchemy.ext.asyncio import AsyncSession

from polyweb.infrastructure.encrypted_store import EncryptedDbSecretStore
from polyweb.models.credentials import CredentialOperation
from polyweb.models.projects import DEFAULT_INSTALLATION_ACCOUNT_ID, PermissionAction
from polyweb.models.schema_enums import UpstreamScope
from polyweb.models.users import UserPrincipal
from polyweb.models.vault import VaultKeyDetails, VaultTeamCreate, VaultTeamRead
from polyweb.persistence.credentials import CredentialRepository
from polyweb.persistence.key_pools import KeyPoolRepository
from polyweb.persistence.pools import UpstreamPoolRepository
from polyweb.persistence.storage import SQLiteRepository
from polyweb.services.audit_events import record_system_event
from polyweb.services.authorization import ScopedAuthorizationService
from polyweb.services.control_access import (
    require_system_permission,
    run_control_read,
    run_control_write,
)
from polyweb.services.control_errors import ResourceConflict, ResourceInvalid
from polyweb.services.pool_materializer import materialize_pools
from polyweb.services.pools import (
    POOL_CONFLICT,
    POOL_CREATED,
    POOL_LINK_DELETED,
    PROVIDER_TYPE_MISMATCH,
    PoolService,
)
from polyweb.services.vault_keys import VaultKeyService, _owned
from polyweb.services.vault_team_lookup import (
    GENERATED_POOL_PREFIX as _GENERATED_POOL_PREFIX,
)
from polyweb.services.vault_team_lookup import explicit_team_for_credentials

_TEAM_POOL_KEY_PREFIX = "sc-team:"
_SLUG_RE = re.compile(r"[^a-z0-9]+")


def _derive_team_pool_key(label: str, explicit_key: str | None) -> str:
    """Return an explicit non-generated pool key for one ScrapeCreators team."""

    if explicit_key is not None:
        cleaned = explicit_key.strip()
        if cleaned.startswith(_GENERATED_POOL_PREFIX):
            raise ResourceInvalid("INVALID_POOL_KEY", "team pool key uses a reserved prefix")
        return cleaned
    slug = _SLUG_RE.sub("-", label.strip().lower()).strip("-")[:48] or "team"
    return f"{_TEAM_POOL_KEY_PREFIX}{slug}-{uuid4().hex[:8]}"


class VaultTeamService:
    """System-admin management of explicit ScrapeCreators team pools in the vault."""

    def __init__(
        self,
        repository: SQLiteRepository,
        secret_store: EncryptedDbSecretStore,
        *,
        account_id: UUID = DEFAULT_INSTALLATION_ACCOUNT_ID,
    ) -> None:
        self._repository = repository
        self._account_id = account_id
        self._pools = PoolService(repository, account_id=account_id)
        self._keys = VaultKeyService(repository, secret_store)
        self._authorization = ScopedAuthorizationService(repository, account_id=account_id)

    async def list_teams(
        self, actor: UserPrincipal, *, provider_type: str = "scrapecreators"
    ) -> list[VaultTeamRead]:
        """List explicit account-scoped team pools for ``provider_type``."""

        async def operation(session: AsyncSession) -> list[VaultTeamRead]:
            await require_system_permission(
                session,
                self._authorization,
                actor,
                PermissionAction.SYSTEM_POOLS_MANAGE,
                account_id=self._account_id,
            )
            pools_repo = UpstreamPoolRepository(session)
            owned_ids = {
                entry.credential.id
                for entry in await CredentialRepository(session).list_for_owner(actor.id)
            }
            all_pools = await pools_repo.list_pools(account_id=self._account_id)
            teams: list[VaultTeamRead] = []
            for pool in all_pools:
                if (
                    pool.provider_type != provider_type
                    or pool.upstream_scope is not UpstreamScope.ACCOUNT
                    or pool.pool_key.startswith(_GENERATED_POOL_PREFIX)
                ):
                    continue
                links = await pools_repo.links_for_pool(pool_id=pool.id)
                cred_ids = sorted(
                    {link.credential_id for link in links if link.credential_id in owned_ids},
                    key=str,
                )
                teams.append(
                    VaultTeamRead(
                        id=pool.id,
                        provider_type=pool.provider_type,
                        pool_key=pool.pool_key,
                        label=pool.label,
                        credential_ids=cred_ids,
                    )
                )
            return sorted(teams, key=lambda item: item.label.lower())

        return await run_control_read(self._repository, operation)

    async def create_team(self, actor: UserPrincipal, body: VaultTeamCreate) -> VaultTeamRead:
        """Create one account-scoped ScrapeCreators team pool."""

        label = body.label.strip()
        pool_key = _derive_team_pool_key(label, body.pool_key)

        async def operation(session: AsyncSession) -> VaultTeamRead:
            await require_system_permission(
                session,
                self._authorization,
                actor,
                PermissionAction.SYSTEM_POOLS_MANAGE,
                account_id=self._account_id,
            )
            pools_repo = UpstreamPoolRepository(session)
            existing = await pools_repo.list_pools(account_id=self._account_id)
            normalized = label.lower()
            for pool in existing:
                if (
                    pool.provider_type == body.provider_type
                    and pool.upstream_scope is UpstreamScope.ACCOUNT
                    and not pool.pool_key.startswith(_GENERATED_POOL_PREFIX)
                    and pool.label.strip().lower() == normalized
                ):
                    raise ResourceConflict(POOL_CONFLICT, "a team with this name already exists")
            created = await pools_repo.create_pool(
                account_id=self._account_id,
                provider_type=body.provider_type,
                upstream_scope=UpstreamScope.ACCOUNT,
                pool_key=pool_key,
                label=label,
                constraints=[],
                max_concurrency=None,
                max_queued_requests=None,
            )
            await record_system_event(
                session,
                account_id=self._account_id,
                actor=actor,
                action=POOL_CREATED,
                target_type="pool",
                target_id=str(created.id),
                detail={
                    "provider_type": created.provider_type,
                    "upstream_scope": created.upstream_scope.value,
                    "label": created.label,
                    "status": created.status.value,
                    "constraint_count": len(created.constraints),
                },
            )
            return VaultTeamRead(
                id=created.id,
                provider_type=created.provider_type,
                pool_key=created.pool_key,
                label=created.label,
                credential_ids=[],
            )

        return await run_control_write(self._repository, operation, conflict_code=POOL_CONFLICT)

    async def link_key(
        self, actor: UserPrincipal, key_id: UUID, team_pool_id: UUID
    ) -> VaultKeyDetails:
        """Link an owned ScrapeCreators key to an explicit team pool."""

        async def verify_owned(session: AsyncSession) -> None:
            await require_system_permission(
                session,
                self._authorization,
                actor,
                PermissionAction.SYSTEM_POOLS_MANAGE,
                account_id=self._account_id,
            )
            key = await _owned(session, actor.id, key_id)
            if key.credential.provider_type != "scrapecreators":
                raise ResourceInvalid(
                    PROVIDER_TYPE_MISMATCH,
                    "team mapping only applies to scrapecreators keys",
                )

        await run_control_read(self._repository, verify_owned)
        await self._pools.link_scrapecreators_team_credential(actor, team_pool_id, key_id)
        return await self._read_key_details(actor, key_id)

    async def unlink_key(self, actor: UserPrincipal, key_id: UUID) -> VaultKeyDetails:
        """Remove explicit team links from an owned ScrapeCreators key and rematerialize."""

        async def operation(session: AsyncSession) -> None:
            await require_system_permission(
                session,
                self._authorization,
                actor,
                PermissionAction.SYSTEM_POOLS_MANAGE,
                account_id=self._account_id,
            )
            key = await _owned(session, actor.id, key_id)
            if key.credential.provider_type != "scrapecreators":
                raise ResourceInvalid(
                    PROVIDER_TYPE_MISMATCH,
                    "team mapping only applies to scrapecreators keys",
                )
            explicit = await explicit_team_for_credentials(session, [key_id])
            if key_id not in explicit:
                return
            team_id, _ = explicit[key_id]
            pools_repo = UpstreamPoolRepository(session)
            for op in (CredentialOperation.SEARCH, CredentialOperation.FETCH):
                link = await pools_repo.pool_for_credential(credential_id=key_id, operation=op)
                if link is not None and link.pool_id == team_id:
                    await pools_repo.unlink_credential(
                        credential_id=key_id, operation=op, pool_id=team_id
                    )
                    await record_system_event(
                        session,
                        account_id=self._account_id,
                        actor=actor,
                        action=POOL_LINK_DELETED,
                        target_type="pool_link",
                        target_id=f"{link.pool_id}:{link.credential_id}:{link.operation.value}",
                        detail={
                            "provider_type": link.provider_type,
                            "operation_scope": link.operation.value,
                        },
                    )
            for kp in await KeyPoolRepository(session).list_for_key(key_id):
                if kp.project_id is not None:
                    await materialize_pools(session, project_id=kp.project_id)

        await run_control_write(self._repository, operation, conflict_code="VAULT_CONFLICT")
        return await self._read_key_details(actor, key_id)

    async def _read_key_details(self, actor: UserPrincipal, key_id: UUID) -> VaultKeyDetails:
        async def operation(session: AsyncSession) -> VaultKeyDetails:
            key = await _owned(session, actor.id, key_id)
            return await self._keys._view(session, key)

        return await run_control_read(self._repository, operation)
