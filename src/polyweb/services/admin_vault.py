"""Typed admin client for account vault keys, OAuth, pools, and project provider views."""

from __future__ import annotations

from uuid import UUID

from polyweb.models.credentials import (
    CredentialOAuthDeviceRead,
    CredentialOAuthStatusRead,
    CredentialRotate,
    ProjectCredentialRead,
)
from polyweb.models.project_routing import (
    OperationOrderUpdate,
    ProjectOrderResponse,
    RoutingOperation,
)
from polyweb.models.projects import ProjectBindingRead
from polyweb.models.providers import ProjectProvidersRead
from polyweb.models.vault import (
    KeyPoolCreate,
    KeyPoolRead,
    KeyPoolUpdate,
    PoolAssignment,
    ProjectPoolRead,
    VaultKeyCreate,
    VaultKeyDeleteResult,
    VaultKeyDetails,
    VaultKeyUpdate,
    VaultProject,
    VaultTeamCreate,
    VaultTeamLink,
    VaultTeamRead,
)
from polyweb.services.admin_client import AdminResource, slug_segment, uuid_segment


def _vkey(key_id: UUID | str, suffix: str = "") -> str:
    return f"/api/v1/account/vault/keys/{uuid_segment(key_id, label='key_id')}{suffix}"


def _vpool(pool_id: UUID | str, suffix: str = "") -> str:
    return f"/api/v1/account/vault/pools/{uuid_segment(pool_id, label='pool_id')}{suffix}"


def _proj(project_id: UUID | str, suffix: str) -> str:
    return f"/api/v1/projects/{uuid_segment(project_id, label='project_id')}{suffix}"


class AdminVaultClient(AdminResource):
    """Control-plane client for account vault keys, OAuth, pools, and project routing."""

    async def list_keys(self) -> list[VaultKeyDetails]:
        return await self._list("GET", "/api/v1/account/vault/keys", VaultKeyDetails)

    async def create_key(self, body: VaultKeyCreate) -> VaultKeyDetails:
        p = "/api/v1/account/vault/keys"
        return await self._model("POST", p, VaultKeyDetails, body=body, reveal_secrets=True)

    async def update_key(self, key_id: UUID | str, body: VaultKeyUpdate) -> VaultKeyDetails:
        p = _vkey(key_id)
        return await self._model("PATCH", p, VaultKeyDetails, body=body, exclude_unset=True)

    async def rotate_key(self, key_id: UUID | str, body: CredentialRotate) -> VaultKeyDetails:
        p = _vkey(key_id, "/rotate")
        return await self._model("POST", p, VaultKeyDetails, body=body, reveal_secrets=True)

    async def delete_key(self, key_id: UUID | str) -> VaultKeyDeleteResult:
        return await self._model("DELETE", _vkey(key_id), VaultKeyDeleteResult)

    async def start_oauth(self, key_id: UUID | str) -> CredentialOAuthDeviceRead:
        return await self._model("POST", _vkey(key_id, "/oauth/device"), CredentialOAuthDeviceRead)

    async def poll_oauth(self, key_id: UUID | str) -> CredentialOAuthStatusRead:
        return await self._model("POST", _vkey(key_id, "/oauth/poll"), CredentialOAuthStatusRead)

    async def oauth_status(self, key_id: UUID | str) -> CredentialOAuthStatusRead:
        return await self._model("GET", _vkey(key_id, "/oauth"), CredentialOAuthStatusRead)

    async def disconnect_oauth(self, key_id: UUID | str) -> None:
        await self._empty("DELETE", _vkey(key_id, "/oauth"))

    async def list_vault_projects(self) -> list[VaultProject]:
        return await self._list("GET", "/api/v1/account/vault/projects", VaultProject)

    async def list_vault_teams(
        self, *, provider_type: str = "scrapecreators"
    ) -> list[VaultTeamRead]:
        p = {"provider_type": slug_segment(provider_type, label="provider_type")}
        return await self._list("GET", "/api/v1/account/vault/teams", VaultTeamRead, params=p)

    async def create_vault_team(self, body: VaultTeamCreate) -> VaultTeamRead:
        u = "/api/v1/account/vault/teams"
        return await self._model("POST", u, VaultTeamRead, body=body, exclude_unset=True)

    async def assign_vault_key_team(self, kid: UUID | str, tid: UUID | str) -> VaultKeyDetails:
        body = VaultTeamLink(team_pool_id=UUID(uuid_segment(tid, label="team_pool_id")))
        return await self._model("PUT", _vkey(kid, "/team"), VaultKeyDetails, body=body)

    async def clear_vault_key_team(self, key_id: UUID | str) -> VaultKeyDetails:
        return await self._model("DELETE", _vkey(key_id, "/team"), VaultKeyDetails)

    async def list_pools(self, key_id: UUID | str) -> list[KeyPoolRead]:
        return await self._list("GET", _vkey(key_id, "/pools"), KeyPoolRead)

    async def create_pool(self, key_id: UUID | str, body: KeyPoolCreate) -> KeyPoolRead:
        return await self._model("POST", _vkey(key_id, "/pools"), KeyPoolRead, body=body)

    async def get_pool(self, pool_id: UUID | str) -> KeyPoolRead:
        return await self._model("GET", _vpool(pool_id), KeyPoolRead)

    async def update_pool(self, pool_id: UUID | str, body: KeyPoolUpdate) -> KeyPoolRead:
        p = _vpool(pool_id)
        return await self._model("PATCH", p, KeyPoolRead, body=body, exclude_unset=True)

    async def delete_pool(self, pool_id: UUID | str) -> None:
        await self._empty("DELETE", _vpool(pool_id))

    async def assign_pool(self, pool_id: UUID | str, project_id: UUID | str) -> KeyPoolRead:
        p = _vpool(pool_id, "/assign")
        body = PoolAssignment(project_id=UUID(uuid_segment(project_id, label="project_id")))
        return await self._model("POST", p, KeyPoolRead, body=body, exclude_unset=True)

    async def unassign_pool(self, pool_id: UUID | str) -> KeyPoolRead:
        return await self._model("POST", _vpool(pool_id, "/unassign"), KeyPoolRead)

    async def copy_pool(
        self, pool_id: UUID | str, project_id: UUID | str, *, label: str | None = None
    ) -> KeyPoolRead:
        proj = UUID(uuid_segment(project_id, label="project_id"))
        body = (
            PoolAssignment(project_id=proj)
            if label is None
            else PoolAssignment(project_id=proj, label=label)
        )
        p = _vpool(pool_id, "/copy")
        return await self._model("POST", p, KeyPoolRead, body=body, exclude_unset=True)

    async def list_project_pools(self, project_id: UUID | str) -> list[ProjectPoolRead]:
        return await self._list("GET", _proj(project_id, "/pools"), ProjectPoolRead)

    async def list_project_credentials(self, project_id: UUID | str) -> list[ProjectCredentialRead]:
        return await self._list("GET", _proj(project_id, "/credentials"), ProjectCredentialRead)

    async def get_project_providers(self, project_id: UUID | str) -> ProjectProvidersRead:
        return await self._model("GET", _proj(project_id, "/providers"), ProjectProvidersRead)

    async def list_project_bindings(self, project_id: UUID | str) -> list[ProjectBindingRead]:
        return await self._list("GET", _proj(project_id, "/bindings"), ProjectBindingRead)

    async def get_project_routing_order(self, project_id: UUID | str) -> ProjectOrderResponse:
        return await self._model("GET", _proj(project_id, "/routing/order"), ProjectOrderResponse)

    async def set_project_routing_order(
        self, project_id: UUID | str, operation: RoutingOperation | str, body: OperationOrderUpdate
    ) -> ProjectOrderResponse:
        if not isinstance(operation, str):
            raise ValueError("operation must be 'search' or 'fetch'")
        try:
            op = RoutingOperation(operation).value
        except ValueError:
            raise ValueError("operation must be 'search' or 'fetch'") from None
        p = _proj(project_id, f"/routing/order/{op}")
        return await self._model("PUT", p, ProjectOrderResponse, body=body, exclude_unset=True)
