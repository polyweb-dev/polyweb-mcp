"""Pool writes name the rule they break, and Parallel's OAuth key never runs calls.

Parallel's OAuth grant only reads the account balance (POLYWEBMCP-21), so no
pool may put that key on a project. Pools made before this rule stay
editable and removable, but cannot be copied or re-assigned to a project.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from pydantic import SecretStr

from polyweb.infrastructure.cryptography import MasterKey, SecretCodec
from polyweb.infrastructure.encrypted_store import EncryptedDbSecretStore
from polyweb.models.credentials import CredentialAuthMode
from polyweb.models.projects import ProjectCreate
from polyweb.models.users import UserPrincipal
from polyweb.models.vault import KeyPoolCreate, KeyPoolUpdate, VaultKeyCreate, VaultKeyDetails
from polyweb.persistence.key_pools import KeyPoolRepository
from polyweb.persistence.storage import SQLiteRepository
from polyweb.services.control_errors import ResourceConflict, ResourceInvalid
from polyweb.services.key_pools import KeyPoolService, pool_values
from polyweb.services.projects import ProjectService
from polyweb.services.vault_keys import VaultKeyService
from tests.fixtures.alpha_fixtures import bootstrap_fresh_alpha
from tests.fixtures.auth import temp_principal


@dataclass
class _World:
    repository: SQLiteRepository
    admin: UserPrincipal
    vault: VaultKeyService
    pools: KeyPoolService

    async def project(self) -> UUID:
        created = await ProjectService(self.repository).create_project(
            self.admin, ProjectCreate(name="Proj", slug=f"proj-{uuid4().hex[:8]}")
        )
        return created.id

    async def key(self, label: str, *, oauth: bool = False) -> VaultKeyDetails:
        mode = CredentialAuthMode.OAUTH if oauth else CredentialAuthMode.API_KEY
        secret = None if oauth else SecretStr(f"secret-{label}")
        return await self.vault.create(
            self.admin,
            VaultKeyCreate(provider_type="parallel", label=label, auth_mode=mode, secret=secret),
        )

    async def legacy_pool(self, key: VaultKeyDetails, label: str) -> UUID:
        """Store an unassigned pool directly, as one made before the OAuth rule."""

        async with self.repository.session() as session:
            pool = await KeyPoolRepository(session).create(
                credential_id=key.id,
                project_id=None,
                provider_type="parallel",
                created_by=self.admin.id,
                values=pool_values("parallel", KeyPoolCreate(label=label)),
            )
            await session.commit()
        return pool.id


@pytest.fixture
async def world(tmp_path: Path) -> AsyncIterator[_World]:
    boot = await bootstrap_fresh_alpha(tmp_path / "pool-guards.db")
    store = EncryptedDbSecretStore(boot.repository, SecretCodec(MasterKey(b"0" * 32)))
    try:
        yield _World(
            repository=boot.repository,
            admin=temp_principal(boot.admin_user),
            vault=VaultKeyService(boot.repository, store),
            pools=KeyPoolService(boot.repository),
        )
    finally:
        await boot.repository.close()


async def _available(world: _World, project_id: UUID) -> frozenset[str]:
    views = await world.pools.projects(world.admin)
    return frozenset(next(view for view in views if view.id == project_id).available_providers)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("with_api_key", "delete_api_key", "offered"),
    [(False, False, False), (True, False, True), (True, True, False)],
    ids=["oauth-only", "oauth-and-api-key", "api-key-deleted"],
)
async def test_projects_offer_parallel_only_for_a_key_that_runs_calls(
    world: _World, with_api_key: bool, delete_api_key: bool, offered: bool
) -> None:
    project_id = await world.project()
    await world.key("balance", oauth=True)
    if with_api_key:
        api_key = await world.key("api")
        if delete_api_key:
            await world.vault.delete(world.admin, api_key.id)

    assert ("parallel" in await _available(world, project_id)) is offered


@pytest.mark.asyncio
async def test_pool_writes_name_the_rule_they_break(world: _World) -> None:
    project_id, other_id = await world.project(), await world.project()
    first, second = await world.key("first"), await world.key("second")
    live = await world.pools.create(
        world.admin, first.id, KeyPoolCreate(label="Live", project_id=project_id)
    )
    spare = await world.pools.create(world.admin, first.id, KeyPoolCreate(label="Spare"))
    waiting = await world.pools.create(world.admin, second.id, KeyPoolCreate(label="Waiting"))

    writes = {
        "create name": lambda: world.pools.create(
            world.admin, first.id, KeyPoolCreate(label="Spare")
        ),
        "create project": lambda: world.pools.create(
            world.admin, second.id, KeyPoolCreate(label="Other", project_id=project_id)
        ),
        "update name": lambda: world.pools.update(
            world.admin, spare.id, KeyPoolUpdate(label="Live")
        ),
        "copy name": lambda: world.pools.copy(world.admin, live.id, other_id, "Spare"),
        "copy project": lambda: world.pools.copy(world.admin, spare.id, project_id, "Fresh"),
        "assign project": lambda: world.pools.assign(world.admin, waiting.id, project_id),
    }
    codes = {}
    for name, write in writes.items():
        with pytest.raises(ResourceConflict) as refused:
            await write()
        codes[name] = refused.value.code

    assert codes == {
        "create name": "POOL_NAME_TAKEN",
        "create project": "PROJECT_HAS_PROVIDER_POOL",
        "update name": "POOL_NAME_TAKEN",
        "copy name": "POOL_NAME_TAKEN",
        "copy project": "PROJECT_HAS_PROVIDER_POOL",
        "assign project": "PROJECT_HAS_PROVIDER_POOL",
    }


@pytest.mark.asyncio
async def test_balance_only_key_never_gets_a_pool_that_runs_calls(world: _World) -> None:
    project_id = await world.project()
    oauth_key = await world.key("balance", oauth=True)
    legacy = await world.legacy_pool(oauth_key, "Legacy")

    writes = {
        "create": lambda: world.pools.create(world.admin, oauth_key.id, KeyPoolCreate(label="New")),
        "create on project": lambda: world.pools.create(
            world.admin, oauth_key.id, KeyPoolCreate(label="New", project_id=project_id)
        ),
        "copy": lambda: world.pools.copy(world.admin, legacy, project_id, None),
        "assign": lambda: world.pools.assign(world.admin, legacy, project_id),
    }
    for name, write in writes.items():
        with pytest.raises(ResourceInvalid) as refused:
            await write()
        assert refused.value.code == "KEY_CANNOT_SERVE_CALLS", name

    # Owners can still tidy up a pool made before the rule.
    await world.pools.assign(world.admin, legacy, None)
    renamed = await world.pools.update(world.admin, legacy, KeyPoolUpdate(label="Old"))
    assert renamed.label == "Old"
    await world.pools.delete(world.admin, legacy)
