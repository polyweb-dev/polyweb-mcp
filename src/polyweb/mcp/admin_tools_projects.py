"""Projects, Members, and API Keys toolsets for Polyweb Admin MCP."""

from typing import Any

from mcp.server.fastmcp import FastMCP
from pydantic import StrictBool as _Bool

from polyweb.mcp.admin_auth import AdminMcpRuntime, McpContext, ToolGroup
from polyweb.mcp.admin_policy import AdminMcpPolicy, AdminToolset, ToolSafety
from polyweb.models import projects as mp
from polyweb.services.admin_client import uuid_segment as _u

_KEY_WARN = "One-time API key secret; store securely now."
_R, _W, _D, _SW = ToolSafety.READ, ToolSafety.WRITE, ToolSafety.DESTRUCTIVE, ToolSafety.SECRET_WRITE
type _Out = dict[str, Any]


def _issued(k: mp.ProjectApiKeyIssued) -> _Out:
    return k.model_dump(mode="json") | {"key": k.key.get_secret_value(), "warning": _KEY_WARN}


def _register_projects(g: ToolGroup) -> None:
    def _add_list(name: str, desc: str, *, system: bool) -> None:
        @g.tool(_R, name, desc)
        async def _t(ctx: McpContext, include_archived: bool = True) -> _Out:
            return await g.call(
                ctx,
                lambda a: (
                    a.projects.list_system_projects(include_archived=include_archived)
                    if system
                    else a.projects.list_projects(include_archived=include_archived)
                ),
                wrap="items",
            )

    _add_list("list_projects", "List projects visible to the caller.", system=False)
    _add_list("list_system_projects", "List all installation projects (system admin).", system=True)

    @g.tool(_W)
    async def create_project(ctx: McpContext, body: mp.ProjectCreate) -> _Out:
        """Create a project and assign its initial administrator."""
        return await g.call(ctx, lambda a: a.projects.create_project(body))

    @g.tool(_D)
    async def archive_project(ctx: McpContext, project_id: str, confirm: _Bool = False) -> _Out:
        """Archive a project (requires confirm=true)."""
        act = "archive this project"
        return await g.confirm(ctx, confirm, act, lambda a: a.projects.archive_project(project_id))

    g.read_project("get_project_access", lambda a, p: a.projects.get_access(p))
    g.read_project(
        "get_project_provider_owner",
        lambda a, p: a.projects.get_provider_owner(p),
        wrap="provider_owner",
    )

    @g.tool(_D)
    async def transfer_project_provider_owner(
        ctx: McpContext, project_id: str, body: mp.ProviderOwnerChange, confirm: _Bool = False
    ) -> _Out:
        """Transfer a project's provider ownership (requires confirm=true)."""
        act = "transfer project provider ownership"
        return await g.confirm(
            ctx, confirm, act, lambda a: a.projects.transfer_provider_owner(project_id, body)
        )


def _register_members(g: ToolGroup) -> None:
    g.read_project("list_project_members", lambda a, p: a.projects.list_members(p), wrap="items")

    @g.tool(_W)
    async def add_project_member(
        ctx: McpContext, project_id: str, body: mp.ProjectMemberAdd
    ) -> _Out:
        """Add a user to a project with an initial role."""
        return await g.call(ctx, lambda a: a.projects.add_member(project_id, body))

    @g.tool(_W, idempotent=True)
    async def update_project_member(
        ctx: McpContext, project_id: str, user_id: str, body: mp.ProjectMemberUpdate
    ) -> _Out:
        """Update a project member's status, role, or permissions."""
        return await g.call(ctx, lambda a: a.projects.update_member(project_id, user_id, body))

    @g.tool(_W, idempotent=True)
    async def bulk_update_project_members(
        ctx: McpContext, project_id: str, body: mp.ProjectMembersBulkUpdate
    ) -> _Out:
        """Atomically update multiple project memberships."""
        return await g.call(
            ctx, lambda a: a.projects.bulk_update_members(project_id, body), wrap="items"
        )

    @g.tool(_D)
    async def remove_project_member(
        ctx: McpContext, project_id: str, user_id: str, confirm: _Bool = False
    ) -> _Out:
        """Remove a member from a project (requires confirm=true)."""
        return await g.confirm(
            ctx,
            confirm,
            "remove this project member",
            lambda a: a.projects.remove_member(project_id, user_id),
            post=lambda _: {"removed": True, "project_id": _u(project_id), "user_id": _u(user_id)},
        )


def _register_api_keys(g: ToolGroup) -> None:
    g.read_project("list_project_api_keys", lambda a, p: a.projects.list_api_keys(p), wrap="items")

    @g.tool(_SW)
    async def issue_project_api_key(
        ctx: McpContext, project_id: str, body: mp.ProjectApiKeyCreate
    ) -> _Out:
        """Issue a one-time project API key (returns secret once)."""
        return await g.call(ctx, lambda a: a.projects.issue_api_key(project_id, body), post=_issued)

    @g.tool(_SW, extra_safety=_D)
    async def rotate_project_api_key(
        ctx: McpContext,
        project_id: str,
        key_id: str,
        body: mp.ProjectApiKeyRotate | None = None,
        confirm: _Bool = False,
    ) -> _Out:
        """Rotate a project API key and return the new one-time key (requires confirm=true)."""
        return await g.confirm(
            ctx,
            confirm,
            "rotate this project API key",
            lambda a: a.projects.rotate_api_key(project_id, key_id, body),
            post=_issued,
        )

    @g.tool(_D)
    async def revoke_project_api_key(
        ctx: McpContext, project_id: str, key_id: str, confirm: _Bool = False
    ) -> _Out:
        """Revoke a project API key immediately (requires confirm=true)."""
        return await g.confirm(
            ctx,
            confirm,
            "revoke this project API key",
            lambda a: a.projects.revoke_api_key(project_id, key_id),
            post=lambda _: {"revoked": True, "project_id": _u(project_id), "key_id": _u(key_id)},
        )


def register_project_tools(
    server: FastMCP, runtime: AdminMcpRuntime, policy: AdminMcpPolicy
) -> None:
    """Register Projects, Members, and API Keys Admin MCP toolsets."""
    _register_projects(ToolGroup(server, runtime, policy, AdminToolset.PROJECTS))
    _register_members(ToolGroup(server, runtime, policy, AdminToolset.MEMBERS))
    _register_api_keys(ToolGroup(server, runtime, policy, AdminToolset.API_KEYS))
