"""Vault, OAuth, Key Pools, Bindings, and Project Routing toolsets for Polyweb Admin MCP."""

from typing import Any

from mcp.server.fastmcp import FastMCP
from pydantic import StrictBool as _Bool

from polyweb.mcp.admin_auth import AdminMcpRuntime, McpContext, ToolGroup
from polyweb.mcp.admin_policy import AdminMcpPolicy, AdminToolset, ToolSafety
from polyweb.models import vault as mv
from polyweb.models.credentials import CredentialRotate
from polyweb.models.project_routing import OperationOrderUpdate, RoutingOperation
from polyweb.services.admin_client import uuid_segment as _u

_R, _W, _D, _SW = ToolSafety.READ, ToolSafety.WRITE, ToolSafety.DESTRUCTIVE, ToolSafety.SECRET_WRITE
_Out = dict[str, Any]


def _require_pair(
    body: mv.VaultKeyUpdate | mv.KeyPoolUpdate, field: str, a: str, b: str, *, nullable: bool = True
) -> None:
    if field in body.model_fields_set:
        if (sub := getattr(body, field)) is None:
            if not nullable:
                raise ValueError(f"{field} cannot be null")
        elif not ({a, b} <= sub.model_fields_set):
            raise ValueError(f"{field} update must specify both {a} and {b}")


def _check_pool_update(body: mv.KeyPoolUpdate) -> None:
    if "label" in body.model_fields_set and body.label is None:
        raise ValueError("pool label cannot be null")
    _require_pair(body, "rate", "limit", "window_seconds", nullable=False)
    _require_pair(body, "budget", "limit", "period")


def _register_vault(g: ToolGroup) -> None:
    g.read_list("list_vault_keys", lambda a: a.vault.list_keys())

    @g.tool(_SW)
    async def create_vault_key(ctx: McpContext, body: mv.VaultKeyCreate) -> _Out:
        """Create a provider credential in the caller's vault."""
        return await g.call(ctx, lambda a: a.vault.create_key(body))

    @g.tool(_W, idempotent=True)
    async def update_vault_key(ctx: McpContext, key_id: str, body: mv.VaultKeyUpdate) -> _Out:
        """Update vault key metadata or capacity (capacity requires limit and window_seconds)."""
        return await g.call(
            ctx,
            lambda a: a.vault.update_key(key_id, body),
            check=lambda: _require_pair(body, "capacity", "limit", "window_seconds"),
        )

    @g.tool(_SW, extra_safety=_D)
    async def rotate_vault_key(
        ctx: McpContext, key_id: str, body: CredentialRotate, confirm: _Bool = False
    ) -> _Out:
        """Rotate a vault key's secret material (requires confirm=true)."""
        act = "rotate this vault key"
        return await g.confirm(ctx, confirm, act, lambda a: a.vault.rotate_key(key_id, body))

    @g.tool(_D)
    async def delete_vault_key(ctx: McpContext, key_id: str, confirm: _Bool = False) -> _Out:
        """Delete a vault key and its pools (requires confirm=true)."""
        act = "delete this vault key"
        return await g.confirm(ctx, confirm, act, lambda a: a.vault.delete_key(key_id))

    g.by_key("start_vault_key_oauth", _W, lambda a, k: a.vault.start_oauth(k), open_world=True)
    g.by_key("poll_vault_key_oauth", _W, lambda a, k: a.vault.poll_oauth(k), open_world=True)
    g.by_key("get_vault_key_oauth_status", _R, lambda a, k: a.vault.oauth_status(k))

    @g.tool(_D, open_world=True)
    async def disconnect_vault_key_oauth(
        ctx: McpContext, key_id: str, confirm: _Bool = False
    ) -> _Out:
        """Disconnect OAuth grant for a vault key (requires confirm=true)."""
        return await g.confirm(
            ctx,
            confirm,
            "disconnect OAuth for this vault key",
            lambda a: a.vault.disconnect_oauth(key_id),
            post=lambda _: {"disconnected": True, "key_id": _u(key_id)},
        )

    g.read_list("list_vault_projects", lambda a: a.vault.list_vault_projects())

    @g.tool(_R)
    async def list_vault_teams(ctx: McpContext, provider_type: str = "scrapecreators") -> _Out:
        """List explicit account-scoped vault team pools."""
        p = provider_type
        return await g.call(ctx, lambda a: a.vault.list_vault_teams(provider_type=p), wrap="items")

    @g.tool(_W)
    async def create_vault_team(ctx: McpContext, body: mv.VaultTeamCreate) -> _Out:
        """Create an explicit account-scoped vault team pool."""
        return await g.call(ctx, lambda a: a.vault.create_vault_team(body))

    @g.tool(_W, idempotent=True)
    async def assign_vault_key_team(ctx: McpContext, key_id: str, team_pool_id: str) -> _Out:
        """Link a vault key to an explicit account-scoped team pool."""
        return await g.call(ctx, lambda a: a.vault.assign_vault_key_team(key_id, team_pool_id))

    g.by_key(
        "clear_vault_key_team", _W, lambda a, k: a.vault.clear_vault_key_team(k), idempotent=True
    )


def _register_pools(g: ToolGroup) -> None:
    g.by_key("list_key_pools", _R, lambda a, k: a.vault.list_pools(k), wrap="items")

    @g.tool(_W)
    async def create_key_pool(ctx: McpContext, key_id: str, body: mv.KeyPoolCreate) -> _Out:
        """Create a quota pool on a vault key."""
        return await g.call(ctx, lambda a: a.vault.create_pool(key_id, body))

    @g.tool(_R)
    async def get_key_pool(ctx: McpContext, pool_id: str) -> _Out:
        """Return details for one vault key pool."""
        return await g.call(ctx, lambda a: a.vault.get_pool(pool_id))

    @g.tool(_W, idempotent=True)
    async def update_key_pool(ctx: McpContext, pool_id: str, body: mv.KeyPoolUpdate) -> _Out:
        """Update a key pool (rate and budget updates require complete field pairs)."""
        return await g.call(
            ctx,
            lambda a: a.vault.update_pool(pool_id, body),
            check=lambda: _check_pool_update(body),
        )

    @g.tool(_D)
    async def delete_key_pool(ctx: McpContext, pool_id: str, confirm: _Bool = False) -> _Out:
        """Delete a key pool permanently (requires confirm=true)."""
        return await g.confirm(
            ctx,
            confirm,
            "delete this key pool",
            lambda a: a.vault.delete_pool(pool_id),
            post=lambda _: {"deleted": True, "pool_id": _u(pool_id)},
        )

    @g.tool(_W, idempotent=True)
    async def assign_key_pool(ctx: McpContext, pool_id: str, project_id: str) -> _Out:
        """Assign a key pool to a project."""
        return await g.call(ctx, lambda a: a.vault.assign_pool(pool_id, project_id))

    @g.tool(_D)
    async def unassign_key_pool(ctx: McpContext, pool_id: str, confirm: _Bool = False) -> _Out:
        """Unassign a key pool from its project (requires confirm=true)."""
        act = "unassign this key pool from its project"
        return await g.confirm(ctx, confirm, act, lambda a: a.vault.unassign_pool(pool_id))

    @g.tool(_W)
    async def copy_key_pool(
        ctx: McpContext, pool_id: str, project_id: str, label: str | None = None
    ) -> _Out:
        """Copy a key pool into another project."""
        return await g.call(ctx, lambda a: a.vault.copy_pool(pool_id, project_id, label=label))


def _register_bindings_routing(gb: ToolGroup, gr: ToolGroup) -> None:
    gb.read_project("list_project_pools", lambda a, p: a.vault.list_project_pools(p), wrap="items")
    gb.read_project(
        "list_project_credentials", lambda a, p: a.vault.list_project_credentials(p), wrap="items"
    )
    gb.read_project("get_project_providers", lambda a, p: a.vault.get_project_providers(p))
    gb.read_project(
        "list_project_bindings", lambda a, p: a.vault.list_project_bindings(p), wrap="items"
    )
    gr.read_project("get_project_routing_order", lambda a, p: a.vault.get_project_routing_order(p))

    @gr.tool(_W, idempotent=True)
    async def set_project_routing_order(
        ctx: McpContext, project_id: str, operation: RoutingOperation, body: OperationOrderUpdate
    ) -> _Out:
        """Set a project's provider routing strategy and optional custom order."""
        return await gr.call(
            ctx, lambda a: a.vault.set_project_routing_order(project_id, operation, body)
        )


def register_vault_tools(server: FastMCP, runtime: AdminMcpRuntime, policy: AdminMcpPolicy) -> None:
    """Register Vault, Pools, Bindings, and Project Routing Admin MCP toolsets."""
    _register_vault(ToolGroup(server, runtime, policy, AdminToolset.VAULT))
    _register_pools(ToolGroup(server, runtime, policy, AdminToolset.POOLS))
    _register_bindings_routing(
        ToolGroup(server, runtime, policy, AdminToolset.BINDINGS),
        ToolGroup(server, runtime, policy, AdminToolset.ROUTING),
    )
