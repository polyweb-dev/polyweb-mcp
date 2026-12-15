"""Providers, Routing, Limits, Settings, Observability, Retention, and System Admin MCP tools."""

from collections.abc import Awaitable, Callable
from typing import Any

from mcp.server.fastmcp import FastMCP
from pydantic import StrictBool as _Bool

from polyweb.configuration.provider_config import ProviderConfigUpdate
from polyweb.mcp.admin_auth import AdminMcpRuntime, McpContext, ToolGroup
from polyweb.mcp.admin_policy import AdminMcpPolicy, AdminToolset, ToolSafety
from polyweb.models import contracts as mc
from polyweb.models import observability as mo
from polyweb.models import provider_limits as ml
from polyweb.models import quota_api as mq
from polyweb.models import release as mr
from polyweb.models import retention as mt
from polyweb.models import serper_intent_admin as msia
from polyweb.models import settings as ms
from polyweb.services.admin_client import AdminApiClient

_R, _W, _D, _SW = ToolSafety.READ, ToolSafety.WRITE, ToolSafety.DESTRUCTIVE, ToolSafety.SECRET_WRITE
_Out = dict[str, Any]
type _Call = Callable[[AdminApiClient], Awaitable[Any]]
type _IdCall = Callable[[AdminApiClient, str], Awaitable[Any]]
type _LimCall = Callable[[AdminApiClient, int], Awaitable[Any]]
type _ProjLimCall = Callable[[AdminApiClient, str, int], Awaitable[Any]]


def _reject_priority(body: ProviderConfigUpdate) -> None:
    if "priority" in body.model_fields_set:
        raise ValueError("provider priority is no longer supported")


def _safe_update(res: mr.StartUpdateResponse) -> _Out:
    data = res.model_dump(mode="json", exclude={"progress_token"}, exclude_none=True)
    return data | {"has_progress_token": res.progress_token is not None}


def _read(g: ToolGroup, name: str, fn: _Call) -> None:
    @g.tool(_R, name)
    async def _t(ctx: McpContext) -> _Out:
        return await g.call(ctx, fn)


def _by_prov(
    g: ToolGroup, name: str, sf: ToolSafety, fn: _IdCall, *, wrap: str | None = None, **kw: Any
) -> None:
    @g.tool(sf, name, **kw)
    async def _t(ctx: McpContext, provider_id: str) -> _Out:
        return await g.call(ctx, lambda a: fn(a, provider_id), wrap=wrap)


def _by_limit(g: ToolGroup, name: str, fn: _LimCall) -> None:
    @g.tool(_R, name)
    async def _t(ctx: McpContext, limit: int = 20) -> _Out:
        return await g.call(ctx, lambda a: fn(a, limit))


def _by_proj_lim(g: ToolGroup, name: str, fn: _ProjLimCall) -> None:
    @g.tool(_R, name)
    async def _t(ctx: McpContext, project_id: str, limit: int = 20) -> _Out:
        return await g.call(ctx, lambda a: fn(a, project_id, limit))


def _register_providers(g: ToolGroup) -> None:
    g.read_list("list_provider_prices", lambda a: a.system.list_provider_prices())
    g.read_list("list_providers", lambda a: a.system.list_providers())
    _by_prov(g, "get_provider", _R, lambda a, p: a.system.get_provider(p))

    @g.tool(_W, idempotent=True)
    async def update_provider(
        ctx: McpContext, provider_id: str, body: ProviderConfigUpdate
    ) -> _Out:
        """Update non-secret provider configuration (priority is rejected)."""
        return await g.call(
            ctx,
            lambda a: a.system.patch_provider(provider_id, body),
            check=lambda: _reject_priority(body),
        )

    _by_prov(g, "test_provider", _W, lambda a, p: a.system.test_provider(p), open_world=True)

    @g.tool(_D)
    async def reset_provider_circuit_breaker(
        ctx: McpContext, provider_id: str, confirm: _Bool = False
    ) -> _Out:
        """Reset a provider circuit breaker to closed (requires confirm=true)."""
        act = "reset this provider circuit breaker"
        return await g.confirm(
            ctx, confirm, act, lambda a: a.system.reset_circuit_breaker(provider_id)
        )


def _register_routing(g: ToolGroup) -> None:
    _read(g, "get_routing_config", lambda a: a.system.get_routing_config())

    @g.tool(_W, idempotent=True)
    async def update_routing_config(ctx: McpContext, body: mc.RoutingConfigUpdate) -> _Out:
        """Update global routing configuration."""
        return await g.call(ctx, lambda a: a.system.put_routing_config(body))


def _register_limits(g: ToolGroup) -> None:
    @g.tool(_R)
    async def get_manual_quota(
        ctx: McpContext,
        provider_id: str,
        credential_id: str | None = None,
        pool_id: str | None = None,
    ) -> _Out:
        """Return manual quota anchor for a provider, credential, or pool."""
        return await g.call(
            ctx,
            lambda a: a.system.get_manual_quota(
                provider_id, credential_id=credential_id, pool_id=pool_id
            ),
            wrap="manual_quota",
        )

    @g.tool(_W, idempotent=True)
    async def set_manual_quota(
        ctx: McpContext,
        provider_id: str,
        body: mc.ManualQuotaUpdate,
        credential_id: str | None = None,
        pool_id: str | None = None,
    ) -> _Out:
        """Create or update a manual quota anchor for a provider, credential, or pool."""
        return await g.call(
            ctx,
            lambda a: a.system.put_manual_quota(
                provider_id, body, credential_id=credential_id, pool_id=pool_id
            ),
        )

    @g.tool(_D)
    async def delete_manual_quota(
        ctx: McpContext,
        provider_id: str,
        credential_id: str | None = None,
        pool_id: str | None = None,
        confirm: _Bool = False,
    ) -> _Out:
        """Delete a manual quota anchor (requires confirm=true)."""
        return await g.confirm(
            ctx,
            confirm,
            "delete this manual quota",
            lambda a: a.system.delete_manual_quota(
                provider_id, credential_id=credential_id, pool_id=pool_id
            ),
            post=lambda _: {"deleted": True, "provider_id": provider_id},
        )

    _by_prov(g, "get_provider_limits", _R, lambda a, p: a.system.get_provider_limits(p))

    @g.tool(_W, idempotent=True)
    async def update_provider_limit(
        ctx: McpContext,
        provider_id: str,
        auth_mode: ml.AuthMode,
        operation: ml.LimitOperation,
        body: ml.LimitRecordUpdate,
    ) -> _Out:
        """Update one provider/auth_mode/operation catalog limit record."""
        return await g.call(
            ctx, lambda a: a.system.patch_provider_limit(provider_id, auth_mode, operation, body)
        )

    @g.tool(_W, idempotent=True)
    async def set_provider_usd_budget(
        ctx: McpContext, provider_id: str, auth_mode: ml.AuthMode, body: mq.USDBudgetPayload
    ) -> _Out:
        """Set provider-wide search and fetch USD budgets for an auth mode."""
        return await g.call(ctx, lambda a: a.system.put_usd_budget(provider_id, auth_mode, body))

    @g.tool(_R)
    async def get_provider_limit_history(
        ctx: McpContext,
        provider_id: str,
        auth_mode: ml.AuthMode | None = None,
        limit: int = 50,
        cursor: str | None = None,
    ) -> _Out:
        """Return paginated provider limit audit history."""
        return await g.call(
            ctx,
            lambda a: a.system.get_limit_history(
                provider_id, auth_mode=auth_mode, limit=limit, cursor=cursor
            ),
        )

    _by_prov(
        g,
        "sync_provider_limits",
        _W,
        lambda a, p: a.system.sync_provider_limits(p),
        open_world=True,
    )
    _by_prov(
        g,
        "list_provider_vault_key_usage",
        _R,
        lambda a, p: a.system.list_vault_key_usage(p),
        wrap="items",
    )

    @g.tool(_W, open_world=True)
    async def sync_provider_vault_key_limits(
        ctx: McpContext, provider_id: str, key_id: str
    ) -> _Out:
        """Trigger a live upstream usage sync for one vault key."""
        return await g.call(ctx, lambda a: a.system.sync_vault_key_limits(provider_id, key_id))


def _register_settings(g: ToolGroup) -> None:
    _read(g, "get_system_settings", lambda a: a.system.get_system_settings())

    @g.tool(_W, idempotent=True)
    async def update_system_settings(ctx: McpContext, body: ms.SystemSettingsUpdate) -> _Out:
        """Replace system settings with optimistic revision check."""
        return await g.call(ctx, lambda a: a.system.put_system_settings(body))

    g.read_project("get_project_settings", lambda a, p: a.system.get_project_settings(p))

    @g.tool(_W, idempotent=True)
    async def update_project_settings(
        ctx: McpContext, project_id: str, body: ms.ProjectSettingsUpdate
    ) -> _Out:
        """Update project settings overrides with optimistic revision check."""
        return await g.call(ctx, lambda a: a.system.put_project_settings(project_id, body))

    @g.tool(_R, idempotent=True)
    async def preview_project_settings_copy(
        ctx: McpContext, project_id: str, body: ms.SettingsCopyRequest
    ) -> _Out:
        """Preview copying settings and optional bindings from another project (non-mutating)."""
        return await g.call(ctx, lambda a: a.system.preview_settings_copy(project_id, body))

    @g.tool(_D)
    async def apply_project_settings_copy(
        ctx: McpContext, project_id: str, body: ms.SettingsCopyRequest, confirm: _Bool = False
    ) -> _Out:
        """Apply a previewed settings copy plan to a project (requires confirm=true)."""
        act = "apply project settings copy"
        return await g.confirm(
            ctx, confirm, act, lambda a: a.system.apply_settings_copy(project_id, body)
        )

    g.read_project(
        "get_project_serper_intent_config",
        lambda a, p: a.system.get_project_serper_intent_config(p),
    )

    @g.tool(_W, idempotent=True)
    async def update_project_serper_intent_config(
        ctx: McpContext, project_id: str, body: msia.SerperIntentConfigNonSecretUpdate
    ) -> _Out:
        """Update non-secret Serper search-intent settings for a project via optimistic CAS."""
        upd = msia.SerperIntentConfigUpdate.model_validate(body.model_dump(exclude_unset=True))
        return await g.call(
            ctx, lambda a: a.system.put_project_serper_intent_config(project_id, upd)
        )

    @g.tool(_SW)
    async def set_project_serper_intent_api_key(
        ctx: McpContext, project_id: str, body: msia.SerperIntentSecretUpdate
    ) -> _Out:
        """Set or clear a project's encrypted Serper search-intent classifier API key."""
        raw = body.model_dump(mode="python", exclude_unset=True)
        upd = msia.SerperIntentConfigUpdate.model_validate(raw)
        return await g.call(
            ctx, lambda a: a.system.put_project_serper_intent_config(project_id, upd)
        )

    @g.tool(_W, open_world=True)
    async def test_project_serper_intent_connection(
        ctx: McpContext,
        project_id: str,
        base_url: str | None = None,
        model: str | None = None,
        min_confidence: float | None = None,
        timeout_ms: int | None = None,
        query: str | None = None,
    ) -> _Out:
        """Run an ephemeral SSRF-safe live probe of a project's Serper intent classifier."""
        payload = {
            k: v
            for k, v in {
                "base_url": base_url,
                "model": model,
                "min_confidence": min_confidence,
                "timeout_ms": timeout_ms,
                "query": query,
            }.items()
            if v is not None
        }
        req: msia.SerperIntentTestRequest | None = None

        def _validate_probe() -> None:
            nonlocal req
            req = msia.SerperIntentTestRequest.model_validate(payload)

        return await g.call(
            ctx,
            lambda a: a.system.test_project_serper_intent_connection(project_id, req),
            check=_validate_probe,
        )


def _register_observability(g: ToolGroup) -> None:
    @g.tool(_R)
    async def list_project_traces(
        ctx: McpContext,
        project_id: str,
        limit: int = 50,
        operation: mo.TraceOperation | None = None,
        outcome: mo.TraceOutcome | None = None,
        cursor: str | None = None,
    ) -> _Out:
        """List paginated execution trace summaries for a project."""
        return await g.call(
            ctx,
            lambda a: a.system.list_project_traces(
                project_id, limit=limit, operation=operation, outcome=outcome, cursor=cursor
            ),
        )

    @g.tool(_R)
    async def get_project_trace(ctx: McpContext, project_id: str, trace_id: str) -> _Out:
        """Return full span timeline and detail for one project trace."""
        return await g.call(ctx, lambda a: a.system.get_project_trace(project_id, trace_id))

    _by_proj_lim(g, "get_project_usage", lambda a, p, n: a.system.get_project_usage(p, limit=n))
    _by_proj_lim(
        g, "get_project_dashboard", lambda a, p, n: a.system.get_project_dashboard(p, limit=n)
    )
    _by_limit(g, "get_system_stats", lambda a, n: a.system.get_system_stats(limit=n))
    _by_limit(g, "get_system_dashboard", lambda a, n: a.system.get_system_dashboard(limit=n))


def _register_retention_system(g_ret: ToolGroup, g_sys: ToolGroup) -> None:
    @g_ret.tool(_D)
    async def run_project_retention(
        ctx: McpContext, project_id: str, body: mt.RetentionRunRequest, confirm: _Bool = False
    ) -> _Out:
        """Run a project retention purge for one data class (requires confirm=true)."""
        act = "run project retention cleanup"
        return await g_ret.confirm(
            ctx, confirm, act, lambda a: a.system.run_project_retention(project_id, body)
        )

    _read(g_sys, "get_system_version", lambda a: a.system.get_system_version())

    @g_sys.tool(_R, open_world=True)
    async def get_system_update_plan(
        ctx: McpContext,
        channel: mr.PublishedChannel | None = None,
        target_version: str | None = None,
    ) -> _Out:
        """Return upgrade plan and updater status for the installation."""
        return await g_sys.call(
            ctx,
            lambda a: a.system.get_system_update_plan(
                channel=channel, target_version=target_version
            ),
        )

    @g_sys.tool(_D, open_world=True)
    async def start_system_update(
        ctx: McpContext, body: mr.StartUpdateRequest, confirm: _Bool = False
    ) -> _Out:
        """Start an installation upgrade job (requires confirm=true; strips progress_token)."""
        return await g_sys.confirm(
            ctx,
            confirm,
            "start a system update",
            lambda a: a.system.start_system_update(body),
            post=_safe_update,
        )


def register_ops_tools(server: FastMCP, runtime: AdminMcpRuntime, policy: AdminMcpPolicy) -> None:
    """Register Providers, Routing, Limits, Settings, Observability, Retention, and System tools."""
    _register_providers(ToolGroup(server, runtime, policy, AdminToolset.PROVIDERS))
    _register_routing(ToolGroup(server, runtime, policy, AdminToolset.ROUTING))
    _register_limits(ToolGroup(server, runtime, policy, AdminToolset.LIMITS))
    _register_settings(ToolGroup(server, runtime, policy, AdminToolset.SETTINGS))
    _register_observability(ToolGroup(server, runtime, policy, AdminToolset.OBSERVABILITY))
    _register_retention_system(
        ToolGroup(server, runtime, policy, AdminToolset.RETENTION),
        ToolGroup(server, runtime, policy, AdminToolset.SYSTEM),
    )
