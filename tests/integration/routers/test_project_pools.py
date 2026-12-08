"""Project pool projection and vault pool update/assign behavior against SQLite."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text

from polyweb.configuration.config import get_settings
from polyweb.models.project_permissions import PROVIDER_OWNER_BIT
from polyweb.models.projects import BuiltinRole, ProjectMemberAdd
from polyweb.persistence.audit import SystemAuditEventRow
from polyweb.persistence.storage import SQLiteRepository
from polyweb.persistence.users import UserRow
from polyweb.routers.api import create_app
from polyweb.services.control_errors import ControlStorageUnavailable
from polyweb.services.key_pools import KeyPoolService
from polyweb.services.pool_budget import reserve
from polyweb.services.projects import ProjectService
from tests.fixtures.auth import (
    TEMP_PASSWORD,
    account_id_from_pair,
    grant_system_admin,
    raw_auth_headers,
    register_and_login,
    register_system_admin_login,
    temp_email,
    temp_principal,
)
from tests.fixtures.execution import seed_execution_project, suspend_execution_member

VAULT_BASE = "/api/v1/account/vault"


@asynccontextmanager
async def _async_client(
    tmp_path, monkeypatch
) -> AsyncIterator[tuple[SQLiteRepository, httpx.AsyncClient]]:
    monkeypatch.setenv("POLYWEB_ENCRYPTION_KEY", "project-pool-test-key")
    monkeypatch.setenv("POLYWEB_ENCRYPTION_KEY_FILE", str(tmp_path / "vault-key"))
    get_settings.cache_clear()
    repository = await SQLiteRepository.open(tmp_path / "project-pools-async.db")
    try:
        app = create_app([], repository=repository)
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                yield repository, client
    finally:
        await repository.close()
        get_settings.cache_clear()


async def _register_async(
    client: httpx.AsyncClient,
    repository: SQLiteRepository,
    prefix: str,
    *,
    system_admin: bool = False,
) -> tuple[UUID, dict[str, str]]:
    email = temp_email(prefix)
    username = f"{prefix}-{uuid4().hex[:6]}"
    registered = await client.post(
        "/auth/register",
        json={
            "email": email,
            "password": TEMP_PASSWORD,
            "username": username,
            "first_name": "Test",
            "last_name": "User",
        },
    )
    assert registered.status_code == 201, registered.text
    user_id = UUID(registered.json()["id"])
    if system_admin:
        await grant_system_admin(repository, user_id)
    logged_in = await client.post(
        "/auth/jwt/login", data={"username": email, "password": TEMP_PASSWORD}
    )
    assert logged_in.status_code == 200, logged_in.text
    return user_id, raw_auth_headers(logged_in.json()["access_token"])


@pytest.mark.asyncio
@pytest.mark.parametrize("budgeted", [True, False], ids=["budgeted", "unlimited"])
async def test_project_pools_member_access_and_secret_isolation(
    tmp_path, monkeypatch, auth_secret, budgeted
):
    monkeypatch.setenv("POLYWEB_ENCRYPTION_KEY", "project-pool-test-key")
    monkeypatch.setenv("POLYWEB_ENCRYPTION_KEY_FILE", str(tmp_path / "vault-key"))
    get_settings.cache_clear()
    repository = await SQLiteRepository.open(tmp_path / "project-pools.db")
    try:
        with TestClient(create_app([], repository=repository)) as client:
            owner_email = temp_email("pool-owner")
            owner = await register_system_admin_login(client, repository, owner_email)
            member = register_and_login(client, temp_email("pool-member"))
            outsider = register_and_login(client, temp_email("pool-outsider"))
            owner_id = account_id_from_pair(owner)
            member_id = account_id_from_pair(member)
            project = await seed_execution_project(repository, user_id=owner_id)
            async with repository.session() as session:
                user = await session.get(UserRow, owner_id)
                assert user is not None
                user.username = "pool-owner"
                user.first_name = "Pool"
                user.last_name = "Owner"
                actor = temp_principal(user)
                await session.commit()
            await ProjectService(repository).add_member(
                actor, project.project_id, ProjectMemberAdd(user_id=member_id, permissions=0)
            )
            owner_headers = raw_auth_headers(owner["access_token"])
            member_headers = raw_auth_headers(member["access_token"])
            outsider_headers = raw_auth_headers(outsider["access_token"])
            path = f"/api/v1/projects/{project.project_id}/pools"
            assert client.get(path, headers=member_headers).json() == []

            secret = "project-pool-secret-never-exposed"
            key = client.post(
                "/api/v1/account/vault/keys",
                headers=owner_headers,
                json={
                    "provider_type": "exa",
                    "label": "Source key",
                    "secret": secret,
                    "overcommit": False,
                },
            )
            assert key.status_code == 201, key.text
            body = {
                "label": "Project pool",
                "project_id": str(project.project_id),
                "rate": {"limit": None if budgeted else 42, "window_seconds": 120},
                "budget": {"limit": 12.345678, "period": "week"} if budgeted else None,
                "operations": ["search"],
            }
            created = client.post(
                f"/api/v1/account/vault/keys/{key.json()['id']}/pools",
                headers=owner_headers,
                json=body,
            )
            assert created.status_code == 201, created.text
            if budgeted:
                async with repository.session() as session:
                    assert await reserve(session, UUID(created.json()["id"]), 1234567)
                    await session.commit()
            response = client.get(path, headers=member_headers)
            assert response.status_code == 200, response.text
            assert response.json() == [
                {
                    "pool_id": created.json()["id"],
                    "label": "Project pool",
                    "provider_type": "exa",
                    "key_label": "Source key",
                    "owner": {
                        "user_id": str(owner_id),
                        "username": "pool-owner",
                        "first_name": "Pool",
                        "last_name": "Owner",
                    },
                    "rate": body["rate"],
                    "budget": body["budget"],
                    "budget_used": 1.234567 if budgeted else 0,
                    "operations": ["search"],
                    "operation_limits": None,
                    "overcommit": False,
                }
            ]
            assert secret not in response.text
            assert key.json()["id"] not in response.text
            async with repository.session() as session:
                legacy = await session.get(UserRow, owner_id)
                assert legacy is not None
                legacy.username = None
                legacy.first_name = None
                legacy.last_name = None
                await session.commit()
            legacy_response = client.get(path, headers=member_headers)
            assert legacy_response.status_code == 200, legacy_response.text
            assert legacy_response.json() == [
                {
                    "pool_id": created.json()["id"],
                    "label": "Project pool",
                    "provider_type": "exa",
                    "key_label": "Source key",
                    "owner": {
                        "user_id": str(owner_id),
                        "username": None,
                        "first_name": None,
                        "last_name": None,
                    },
                    "rate": body["rate"],
                    "budget": body["budget"],
                    "budget_used": 1.234567 if budgeted else 0,
                    "operations": ["search"],
                    "operation_limits": None,
                    "overcommit": False,
                }
            ]
            assert client.get(path, headers=outsider_headers).status_code == 404
            assert (
                client.get(f"/api/v1/projects/{uuid4()}/pools", headers=member_headers).status_code
                == 404
            )
            await suspend_execution_member(
                repository, project_id=project.project_id, user_id=member_id
            )
            assert client.get(path, headers=member_headers).status_code == 404
    finally:
        await repository.close()
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_project_pools_missing_owner_and_credential_return_503(
    tmp_path, monkeypatch, auth_secret
) -> None:
    async with _async_client(tmp_path, monkeypatch) as (repository, client):
        owner_id, owner_headers = await _register_async(
            client, repository, "pp-owner", system_admin=True
        )
        member_id, member_headers = await _register_async(client, repository, "pp-member")
        _, outsider_headers = await _register_async(client, repository, "pp-outsider")
        project = await seed_execution_project(repository, user_id=owner_id)
        async with repository.session() as session:
            owner_row = await session.get(UserRow, owner_id)
            member_row = await session.get(UserRow, member_id)
            assert owner_row is not None and member_row is not None
            owner_row.username = "owner-u"
            owner_row.first_name = "Ada"
            owner_row.last_name = "Lovelace"
            actor = temp_principal(owner_row)
            member_actor = temp_principal(member_row)
            await session.commit()
        await ProjectService(repository).add_member(
            actor,
            project.project_id,
            ProjectMemberAdd(user_id=member_id, initial_role=BuiltinRole.PROJECT_ADMIN),
        )
        path = f"/api/v1/projects/{project.project_id}/pools"

        empty = await client.get(path, headers=member_headers)
        assert empty.status_code == 200
        assert empty.json() == []
        assert (await client.get(path, headers=outsider_headers)).status_code == 404

        exa_key = await client.post(
            f"{VAULT_BASE}/keys",
            headers=owner_headers,
            json={"provider_type": "exa", "label": "Primary Exa", "secret": "s3cr3t"},
        )
        assert exa_key.status_code == 201, exa_key.text
        exa_created = await client.post(
            f"{VAULT_BASE}/keys/{exa_key.json()['id']}/pools",
            headers=owner_headers,
            json={
                "label": "Prod Exa",
                "project_id": str(project.project_id),
                "rate": {"limit": 30, "window_seconds": 60},
                "budget": {"limit": 5.5, "period": "day"},
                "operations": ["search", "fetch"],
                "operation_limits": {"search": 10},
            },
        )
        assert exa_created.status_code == 201, exa_created.text
        exa_pool_id = UUID(exa_created.json()["id"])

        brave_key = await client.post(
            f"{VAULT_BASE}/keys",
            headers=owner_headers,
            json={
                "provider_type": "brave",
                "label": "Secondary Brave",
                "secret": "brave-s3cr3t",
                "overcommit": False,
            },
        )
        assert brave_key.status_code == 201, brave_key.text
        brave_created = await client.post(
            f"{VAULT_BASE}/keys/{brave_key.json()['id']}/pools",
            headers=owner_headers,
            json={
                "label": "Prod Brave",
                "project_id": str(project.project_id),
                "rate": {"limit": 15, "window_seconds": 60},
                "operations": ["search"],
            },
        )
        assert brave_created.status_code == 201, brave_created.text
        brave_pool_id = UUID(brave_created.json()["id"])

        async with repository.session() as session:
            assert await reserve(session, exa_pool_id, 250_000)
            await session.commit()

        populated = await client.get(path, headers=member_headers)
        assert populated.status_code == 200, populated.text
        items = populated.json()
        expected_owner = {
            "user_id": str(owner_id),
            "username": "owner-u",
            "first_name": "Ada",
            "last_name": "Lovelace",
        }
        assert [item["pool_id"] for item in items] == sorted([str(exa_pool_id), str(brave_pool_id)])
        by_id = {item["pool_id"]: item for item in items}
        exa_item = by_id[str(exa_pool_id)]
        assert set(exa_item.pop("operations")) == {"search", "fetch"}
        assert exa_item == {
            "pool_id": str(exa_pool_id),
            "label": "Prod Exa",
            "provider_type": "exa",
            "key_label": "Primary Exa",
            "owner": expected_owner,
            "rate": {"limit": 30, "window_seconds": 60},
            "budget": {"limit": 5.5, "period": "day"},
            "budget_used": 0.25,
            "operation_limits": {"search": 10},
            "overcommit": True,
        }
        assert by_id[str(brave_pool_id)] == {
            "pool_id": str(brave_pool_id),
            "label": "Prod Brave",
            "provider_type": "brave",
            "key_label": "Secondary Brave",
            "owner": expected_owner,
            "rate": {"limit": 15, "window_seconds": 60},
            "budget": None,
            "budget_used": 0.0,
            "operations": ["search"],
            "operation_limits": None,
            "overcommit": False,
        }

        # Corrupt ownership bit so the project has a pool but no provider owner -> 503.
        async with repository.session() as session:
            await session.execute(
                text(
                    "UPDATE project_memberships SET permissions = permissions & ~:bit "
                    "WHERE project_id = :pid"
                ),
                {"bit": PROVIDER_OWNER_BIT, "pid": str(project.project_id)},
            )
            await session.commit()
        no_owner = await client.get(path, headers=member_headers)
        assert no_owner.status_code == 503
        assert no_owner.text == ""
        with pytest.raises(ControlStorageUnavailable, match="pool owner is unavailable"):
            await KeyPoolService(repository).list_for_project(member_actor, project.project_id)

        # Point provider ownership to member who does not own the pool's credential -> 503.
        async with repository.session() as session:
            await session.execute(
                text(
                    "UPDATE project_memberships SET permissions = permissions | :bit "
                    "WHERE project_id = :pid AND user_id = :uid"
                ),
                {
                    "bit": PROVIDER_OWNER_BIT,
                    "pid": str(project.project_id),
                    "uid": str(member_id),
                },
            )
            await session.commit()
        missing_cred = await client.get(path, headers=member_headers)
        assert missing_cred.status_code == 503
        assert missing_cred.text == ""
        with pytest.raises(ControlStorageUnavailable, match="pool credential is unavailable"):
            await KeyPoolService(repository).list_for_project(member_actor, project.project_id)


@pytest.mark.asyncio
async def test_vault_pool_patch_update_and_owner_enforcement(
    tmp_path, monkeypatch, auth_secret
) -> None:
    async with _async_client(tmp_path, monkeypatch) as (repository, client):
        owner_id, owner_headers = await _register_async(
            client, repository, "upd-owner", system_admin=True
        )
        other_id, other_headers = await _register_async(
            client, repository, "upd-other", system_admin=True
        )
        project = await seed_execution_project(repository, user_id=owner_id)
        async with repository.session() as session:
            owner_row = await session.get(UserRow, owner_id)
            assert owner_row is not None
            actor = temp_principal(owner_row)
        await ProjectService(repository).add_member(
            actor,
            project.project_id,
            ProjectMemberAdd(user_id=other_id, initial_role=BuiltinRole.PROJECT_ADMIN),
        )
        key = await client.post(
            f"{VAULT_BASE}/keys",
            headers=owner_headers,
            json={"provider_type": "exa", "label": "Upd Key", "secret": "upd-secret"},
        )
        assert key.status_code == 201, key.text
        created = await client.post(
            f"{VAULT_BASE}/keys/{key.json()['id']}/pools",
            headers=owner_headers,
            json={
                "label": "Initial",
                "rate": {"limit": 50, "window_seconds": 60},
                "budget": {"limit": 10.25, "period": "week"},
                "operations": ["search", "fetch"],
                "operation_limits": {"search": 10, "fetch": 20},
            },
        )
        assert created.status_code == 201, created.text
        pool_id = created.json()["id"]
        patch_url = f"{VAULT_BASE}/pools/{pool_id}"

        # Explicit null label or rate is rejected with 422 INVALID_POOL.
        for bad_payload in ({"label": None}, {"rate": None}):
            rejected = await client.patch(patch_url, headers=owner_headers, json=bad_payload)
            assert rejected.status_code == 422
            assert rejected.json()["detail"]["code"] == "INVALID_POOL"

        # Non-owner of the pool's credential gets 404.
        assert (
            await client.patch(patch_url, headers=other_headers, json={"label": "Hijack"})
        ).status_code == 404

        # Partial label-only update preserves rate, budget, operations, and operation_limits.
        renamed = await client.patch(patch_url, headers=owner_headers, json={"label": "Renamed"})
        assert renamed.status_code == 200, renamed.text
        renamed_body = renamed.json()
        assert renamed_body["label"] == "Renamed"
        assert renamed_body["rate"] == {"limit": 50, "window_seconds": 60}
        assert renamed_body["budget"] == {"limit": 10.25, "period": "week"}
        assert set(renamed_body["operations"]) == {"search", "fetch"}
        assert renamed_body["operation_limits"] == {"search": 10, "fetch": 20}

        # Updating operations while old operation_limits still references dropped op fails 422.
        mismatch = await client.patch(
            patch_url, headers=owner_headers, json={"operations": ["search"]}
        )
        assert mismatch.status_code == 422
        assert mismatch.json()["detail"]["code"] == "OPERATION_NOT_SUPPORTED"

        # Explicit null clears budget and operation_limits; explicit operations narrows set.
        cleared = await client.patch(
            patch_url,
            headers=owner_headers,
            json={
                "rate": {"limit": 12, "window_seconds": 30},
                "budget": None,
                "operations": ["search"],
                "operation_limits": None,
            },
        )
        assert cleared.status_code == 200, cleared.text
        cleared_body = cleared.json()
        assert cleared_body["label"] == "Renamed"
        assert cleared_body["rate"] == {"limit": 12, "window_seconds": 30}
        assert cleared_body["budget"] is None
        assert cleared_body["operations"] == ["search"]
        assert cleared_body["operation_limits"] is None

        # Explicit null operations resets to full provider capability.
        reset_ops = await client.patch(patch_url, headers=owner_headers, json={"operations": None})
        assert reset_ops.status_code == 200, reset_ops.text
        assert set(reset_ops.json()["operations"]) == {"search", "fetch"}

        # Assign pool to project and verify owner can still patch assigned pool.
        assigned = await client.post(
            f"{patch_url}/assign",
            headers=owner_headers,
            json={"project_id": str(project.project_id)},
        )
        assert assigned.status_code == 200, assigned.text
        assigned_patch = await client.patch(
            patch_url,
            headers=owner_headers,
            json={"budget": {"limit": 2.5, "period": "day"}, "operations": ["search"]},
        )
        assert assigned_patch.status_code == 200, assigned_patch.text
        assert assigned_patch.json()["budget"] == {"limit": 2.5, "period": "day"}
        assert assigned_patch.json()["operations"] == ["search"]

        # If provider ownership of the assigned project is stripped, PATCH is denied with 403.
        async with repository.session() as session:
            await session.execute(
                text(
                    "UPDATE project_memberships SET permissions = permissions & ~:bit "
                    "WHERE project_id = :pid AND user_id = :uid"
                ),
                {
                    "bit": PROVIDER_OWNER_BIT,
                    "pid": str(project.project_id),
                    "uid": str(owner_id),
                },
            )
            await session.commit()
        denied = await client.patch(patch_url, headers=owner_headers, json={"label": "Blocked"})
        assert denied.status_code == 403

        async with repository.session() as session:
            events = (
                await session.scalars(
                    select(SystemAuditEventRow).where(
                        SystemAuditEventRow.target_id == pool_id,
                        SystemAuditEventRow.action == "vault.pool_updated",
                    )
                )
            ).all()
            assert len(events) == 4


@pytest.mark.asyncio
async def test_vault_pool_assign_unassign_and_conflict_rules(
    tmp_path, monkeypatch, auth_secret
) -> None:
    async with _async_client(tmp_path, monkeypatch) as (repository, client):
        owner_id, owner_headers = await _register_async(
            client, repository, "asgn-owner", system_admin=True
        )
        other_id, other_headers = await _register_async(
            client, repository, "asgn-other", system_admin=True
        )
        first = await seed_execution_project(repository, user_id=owner_id)
        second = await seed_execution_project(repository, user_id=owner_id)
        foreign = await seed_execution_project(repository, user_id=other_id)
        key = await client.post(
            f"{VAULT_BASE}/keys",
            headers=owner_headers,
            json={"provider_type": "exa", "label": "Assign Key", "secret": "asgn-secret"},
        )
        assert key.status_code == 201, key.text
        created = await client.post(
            f"{VAULT_BASE}/keys/{key.json()['id']}/pools",
            headers=owner_headers,
            json={"label": "Assignable"},
        )
        assert created.status_code == 201, created.text
        pool_url = f"{VAULT_BASE}/pools/{created.json()['id']}"

        # Non-owner of pool gets 404.
        assert (
            await client.post(
                f"{pool_url}/assign",
                headers=other_headers,
                json={"project_id": str(foreign.project_id)},
            )
        ).status_code == 404

        # Assigning to an unowned project is denied with 403.
        assert (
            await client.post(
                f"{pool_url}/assign",
                headers=owner_headers,
                json={"project_id": str(foreign.project_id)},
            )
        ).status_code == 403

        # Unassigning an already-unassigned pool is idempotent.
        unassigned_noop = await client.post(f"{pool_url}/unassign", headers=owner_headers)
        assert unassigned_noop.status_code == 200
        assert unassigned_noop.json()["project_id"] is None

        # Assign to first project, then re-assigning to the same project succeeds idempotently.
        assigned = await client.post(
            f"{pool_url}/assign",
            headers=owner_headers,
            json={"project_id": str(first.project_id)},
        )
        assert assigned.status_code == 200
        assert assigned.json()["project_id"] == str(first.project_id)
        same_again = await client.post(
            f"{pool_url}/assign",
            headers=owner_headers,
            json={"project_id": str(first.project_id)},
        )
        assert same_again.status_code == 200
        assert same_again.json()["project_id"] == str(first.project_id)

        # Assigning an already-assigned pool to a different owned project conflicts with 409.
        conflict = await client.post(
            f"{pool_url}/assign",
            headers=owner_headers,
            json={"project_id": str(second.project_id)},
        )
        assert conflict.status_code == 409
        assert conflict.json()["detail"]["code"] == "POOL_ASSIGNED"

        # Unassign and assign to the second project succeeds.
        unassigned = await client.post(f"{pool_url}/unassign", headers=owner_headers)
        assert unassigned.status_code == 200
        assert unassigned.json()["project_id"] is None
        moved = await client.post(
            f"{pool_url}/assign",
            headers=owner_headers,
            json={"project_id": str(second.project_id)},
        )
        assert moved.status_code == 200
        assert moved.json()["project_id"] == str(second.project_id)

        # Losing provider ownership on the currently assigned project blocks unassign with 403.
        async with repository.session() as session:
            await session.execute(
                text(
                    "UPDATE project_memberships SET permissions = permissions & ~:bit "
                    "WHERE project_id = :pid AND user_id = :uid"
                ),
                {
                    "bit": PROVIDER_OWNER_BIT,
                    "pid": str(second.project_id),
                    "uid": str(owner_id),
                },
            )
            await session.commit()
        assert (await client.post(f"{pool_url}/unassign", headers=owner_headers)).status_code == 403

        async with repository.session() as session:
            actions = (
                await session.scalars(
                    select(SystemAuditEventRow.action)
                    .where(SystemAuditEventRow.target_id == created.json()["id"])
                    .order_by(SystemAuditEventRow.occurred_at, text("rowid"))
                )
            ).all()
            assert list(actions) == [
                "vault.pool_created",
                "vault.pool_unassigned",
                "vault.pool_assigned",
                "vault.pool_assigned",
                "vault.pool_unassigned",
                "vault.pool_assigned",
            ]
