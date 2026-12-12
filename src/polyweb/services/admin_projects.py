"""Typed admin client for projects, memberships, provider ownership, and API keys."""

from __future__ import annotations

from typing import Any
from uuid import UUID

from polyweb.models.projects import (
    ProjectAccessRead,
    ProjectApiKeyCreate,
    ProjectApiKeyIssued,
    ProjectApiKeyRead,
    ProjectApiKeyRotate,
    ProjectCreate,
    ProjectMemberAdd,
    ProjectMemberRead,
    ProjectMembersBulkUpdate,
    ProjectMemberUpdate,
    ProjectRead,
    ProviderOwnerChange,
    ProviderOwnerRead,
    ProviderOwnerTransferRead,
)
from polyweb.services.admin_client import AdminResource, parse_dict, parse_model, uuid_segment


def _proj(project_id: UUID | str, suffix: str = "") -> str:
    return f"/api/v1/projects/{uuid_segment(project_id, label='project_id')}{suffix}"


def _member(project_id: UUID | str, user_id: UUID | str) -> str:
    return f"{_proj(project_id, '/members')}/{uuid_segment(user_id, label='user_id')}"


def _api_key(project_id: UUID | str, key_id: UUID | str, suffix: str = "") -> str:
    return f"{_proj(project_id, '/api-keys')}/{uuid_segment(key_id, label='key_id')}{suffix}"


class AdminProjectsClient(AdminResource):
    """Control-plane client for project lifecycle, members, ownership, and API keys."""

    async def list_projects(self, *, include_archived: bool = True) -> list[ProjectRead]:
        params = {"include_archived": include_archived}
        return await self._list("GET", "/api/v1/projects", ProjectRead, params=params)

    async def list_system_projects(self, *, include_archived: bool = True) -> list[ProjectRead]:
        params = {"include_archived": include_archived}
        return await self._list("GET", "/api/v1/system/projects", ProjectRead, params=params)

    async def create_project(self, body: ProjectCreate) -> ProjectRead:
        return await self._model("POST", "/api/v1/projects", ProjectRead, body=body)

    async def archive_project(self, project_id: UUID | str) -> ProjectRead:
        return await self._model("POST", _proj(project_id, "/archive"), ProjectRead)

    async def get_access(self, project_id: UUID | str) -> ProjectAccessRead:
        return await self._model("GET", _proj(project_id, "/access"), ProjectAccessRead)

    async def list_members(self, project_id: UUID | str) -> list[ProjectMemberRead]:
        return await self._list("GET", _proj(project_id, "/members"), ProjectMemberRead)

    async def add_member(self, project_id: UUID | str, body: ProjectMemberAdd) -> ProjectMemberRead:
        return await self._model(
            "POST", _proj(project_id, "/members"), ProjectMemberRead, body=body
        )

    async def update_member(
        self, project_id: UUID | str, user_id: UUID | str, body: ProjectMemberUpdate
    ) -> ProjectMemberRead:
        path = _member(project_id, user_id)
        return await self._model("PATCH", path, ProjectMemberRead, body=body, exclude_unset=True)

    async def bulk_update_members(
        self, project_id: UUID | str, body: ProjectMembersBulkUpdate
    ) -> list[ProjectMemberRead]:
        path = _proj(project_id, "/members/bulk")
        return await self._list("PATCH", path, ProjectMemberRead, body=body, exclude_unset=True)

    async def remove_member(self, project_id: UUID | str, user_id: UUID | str) -> None:
        await self._empty("DELETE", _member(project_id, user_id))

    async def permission_catalog(self) -> dict[str, Any]:
        raw = await self._raw("GET", "/api/v1/permissions/project-catalog")
        return parse_dict(raw, label="project permission catalog")

    async def get_provider_owner(self, project_id: UUID | str) -> ProviderOwnerRead | None:
        raw = await self._raw("GET", _proj(project_id, "/provider-owner"))
        return None if raw is None else parse_model(ProviderOwnerRead, raw)

    async def transfer_provider_owner(
        self, project_id: UUID | str, body: ProviderOwnerChange
    ) -> ProviderOwnerTransferRead:
        path = _proj(project_id, "/provider-owner")
        return await self._model("POST", path, ProviderOwnerTransferRead, body=body)

    async def list_api_keys(self, project_id: UUID | str) -> list[ProjectApiKeyRead]:
        return await self._list("GET", _proj(project_id, "/api-keys"), ProjectApiKeyRead)

    async def issue_api_key(
        self, project_id: UUID | str, body: ProjectApiKeyCreate
    ) -> ProjectApiKeyIssued:
        path = _proj(project_id, "/api-keys")
        return await self._model("POST", path, ProjectApiKeyIssued, body=body)

    async def rotate_api_key(
        self,
        project_id: UUID | str,
        key_id: UUID | str,
        body: ProjectApiKeyRotate | None = None,
    ) -> ProjectApiKeyIssued:
        path = _api_key(project_id, key_id, "/rotate")
        return await self._model("POST", path, ProjectApiKeyIssued, body=body)

    async def revoke_api_key(self, project_id: UUID | str, key_id: UUID | str) -> None:
        await self._empty("DELETE", _api_key(project_id, key_id))
