"""System Cache toolset for Polyweb Admin MCP."""

from typing import Annotated, Any, Literal

from mcp.server.fastmcp import FastMCP
from pydantic import BaseModel, ConfigDict, Field, SecretStr, StrictBool, StrictInt

from polyweb.mcp.admin_auth import AdminMcpRuntime, McpContext, ToolGroup
from polyweb.mcp.admin_policy import AdminMcpPolicy, AdminToolset, ToolSafety
from polyweb.models import cache as cm
from polyweb.models import cache_admin as ca
from polyweb.models.client import ClientErrorCode, ClientErrorPayload
from polyweb.models.projects import ProjectCacheModelOverrides
from polyweb.models.settings import SystemCacheDefaults
from polyweb.models.usage import UsageWindow
from polyweb.services.admin_client import AdminApiClient
from polyweb.services.api_client import PolywebClientError

_R, _W, _D, _SW = ToolSafety.READ, ToolSafety.WRITE, ToolSafety.DESTRUCTIVE, ToolSafety.SECRET_WRITE
_Out = dict[str, Any]
type CacheSecretSlot = Literal["qdrant", "embedding", "rerank", "classifier"]
type ProjectCacheSecretSlot = Literal["rerank", "classifier"]
type NonNegRevision = Annotated[StrictInt, Field(ge=0)]
_STRICT_CFG = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)


class CacheConfigUpdateInput(BaseModel):
    """Non-secret system cache configuration update payload for Admin MCP."""

    model_config = _STRICT_CFG
    expected_revision: NonNegRevision
    config: SystemCacheDefaults
    clear_qdrant_api_key: StrictBool = False
    clear_embedding_api_key: StrictBool = False
    clear_rerank_api_key: StrictBool = False
    clear_classifier_api_key: StrictBool = False


class CacheConnectionTestInput(BaseModel):
    """Non-secret cache connection probe payload (uses saved same-origin vault secrets)."""

    model_config = _STRICT_CFG
    target: ca.CacheTestTarget
    backend: cm.CacheBackendKind | None = None
    qdrant_url: str | None = None
    qdrant_collection: str | None = None
    embedding_backend: cm.EmbeddingBackendKind | None = None
    embedding_base_url: str | None = None
    embedding_model: str | None = None
    embedding_dimensions: StrictInt | None = Field(default=None, ge=64, le=4096)
    rerank_backend: cm.RerankBackendKind | None = None
    rerank_base_url: str | None = None
    rerank_model: str | None = None
    classifier_backend: cm.ClassifierBackendKind | None = None
    classifier_base_url: str | None = None
    classifier_model: str | None = None


class ProjectCacheModelsUpdateInput(BaseModel):
    model_config = _STRICT_CFG
    expected_revision: NonNegRevision
    config: ProjectCacheModelOverrides
    clear_rerank_api_key: StrictBool = False
    clear_classifier_api_key: StrictBool = False


class ProjectCacheModelProbeInput(ProjectCacheModelOverrides):
    model_config = _STRICT_CFG
    target: ProjectCacheSecretSlot


async def _write_cache_secret(
    a: AdminApiClient,
    rev: int,
    slot: CacheSecretSlot,
    key: SecretStr,
    cfg: SystemCacheDefaults | ProjectCacheModelOverrides | None,
    *,
    project_id: str | None = None,
) -> ca.CacheSystemConfigResponse | ca.ProjectCacheModelsResponse:
    if not key.get_secret_value().strip():
        raise ValueError("api_key must not be blank")
    if cfg is None:
        cur = (
            await a.system.get_project_cache_models(project_id)
            if project_id is not None
            else await a.system.get_system_cache_config()
        )
        if cur.revision != rev:
            msg = f"expected_revision {rev} does not match current revision {cur.revision}"
            raise PolywebClientError(
                ClientErrorPayload(code=ClientErrorCode.CONFLICT, detail=msg, status_code=409)
            )
        cfg = cur.config
    data = {"expected_revision": rev, "config": cfg, f"{slot}_api_key": key}
    if project_id is not None:
        return await a.system.put_project_cache_models(
            project_id, ca.ProjectCacheModelsUpdate.model_validate(data)
        )
    return await a.system.put_system_cache_config(ca.CacheSystemConfigUpdate.model_validate(data))


def register_cache_tools(server: FastMCP, runtime: AdminMcpRuntime, policy: AdminMcpPolicy) -> None:
    """Register system cache Admin MCP tools under ``AdminToolset.CACHE``."""
    g = ToolGroup(server, runtime, policy, AdminToolset.CACHE)

    @g.tool(_R)
    async def get_system_cache_config(ctx: McpContext) -> _Out:
        """Return system cache infrastructure configuration and vault slot presence flags."""
        return await g.call(ctx, lambda a: a.system.get_system_cache_config())

    @g.tool(_W, idempotent=True)
    async def update_system_cache_config(ctx: McpContext, body: CacheConfigUpdateInput) -> _Out:
        """Update non-secret system cache configuration or clear vault slots atomically."""
        return await g.call(
            ctx,
            lambda a: a.system.put_system_cache_config(
                ca.CacheSystemConfigUpdate(**body.model_dump())
            ),
        )

    @g.tool(_SW)
    async def set_system_cache_secret(
        ctx: McpContext,
        expected_revision: NonNegRevision,
        slot: CacheSecretSlot,
        api_key: SecretStr,
        config: SystemCacheDefaults | None = None,
    ) -> _Out:
        """Write one encrypted cache vault API key slot atomically (never returns secrets).

        Omit ``config`` to preserve current server cache settings; supplying ``config``
        replaces the full ``SystemCacheDefaults`` document atomically alongside the secret.
        """
        return await g.call(
            ctx, lambda a: _write_cache_secret(a, expected_revision, slot, api_key, config)
        )

    @g.tool(_W, open_world=True)
    async def test_system_cache_connection(ctx: McpContext, body: CacheConnectionTestInput) -> _Out:
        """Probe one cache subsystem using non-secret overrides and saved vault secrets."""
        return await g.call(
            ctx,
            lambda a: a.system.test_system_cache_connection(
                ca.CacheConnectionTestRequest.model_validate(body.model_dump(exclude_unset=True))
            ),
        )

    @g.tool(_R, open_world=True)
    async def classify_system_cache_query(ctx: McpContext, body: ca.CacheClassifyRequest) -> _Out:
        """Classify one query with the configured heuristic or SystemOne HTTP classifier."""
        return await g.call(ctx, lambda a: a.system.classify_system_cache_query(body))

    @g.tool(_R)
    async def get_project_cache_models(ctx: McpContext, project_id: str) -> _Out:
        """Return project reranker/classifier overrides, inherited defaults, and vault flags."""
        return await g.call(ctx, lambda a: a.system.get_project_cache_models(project_id))

    @g.tool(_W, idempotent=True)
    async def update_project_cache_models(
        ctx: McpContext, project_id: str, body: ProjectCacheModelsUpdateInput
    ) -> _Out:
        """Replace project reranker/classifier overrides or clear vault slots (full PUT).

        Supply the complete ``config`` snapshot (omitted fields reset that slot to inherit).
        """
        return await g.call(
            ctx,
            lambda a: a.system.put_project_cache_models(
                project_id, ca.ProjectCacheModelsUpdate(**body.model_dump())
            ),
        )

    @g.tool(_SW)
    async def set_project_cache_model_secret(
        ctx: McpContext,
        project_id: str,
        expected_revision: NonNegRevision,
        slot: ProjectCacheSecretSlot,
        api_key: SecretStr,
        config: ProjectCacheModelOverrides | None = None,
    ) -> _Out:
        """Write one project reranker/classifier vault API key atomically.

        Omit ``config`` to preserve current project overrides; supplying ``config``
        replaces the full ``ProjectCacheModelOverrides`` document atomically.
        """
        r, s, k, c = expected_revision, slot, api_key, config
        return await g.call(
            ctx, lambda a: _write_cache_secret(a, r, s, k, c, project_id=project_id)
        )

    @g.tool(_W, open_world=True)
    async def test_project_cache_model_connection(
        ctx: McpContext, project_id: str, body: ProjectCacheModelProbeInput
    ) -> _Out:
        """Probe a project's reranker or SystemOne classifier without inline secrets."""
        return await g.call(
            ctx,
            lambda a: a.system.test_project_cache_model_connection(
                project_id,
                ca.ProjectCacheModelProbeRequest.model_validate(
                    body.model_dump(exclude_unset=True)
                ),
            ),
        )

    _register_cache_ops(g)


class CacheEntriesQueryInput(BaseModel):
    model_config = _STRICT_CFG
    category: cm.CacheVolatilityTier | None = None
    kind: Literal["exact", "document", "all"] | None = None
    query_filter: str | None = None
    pinned_only: StrictBool = False
    include_expired: StrictBool = False
    limit: StrictInt = Field(50, ge=1, le=200)
    offset: StrictInt = Field(0, ge=0)


def _register_cache_ops(g: ToolGroup) -> None:
    @g.tool(_R)
    async def get_cache_metrics(
        ctx: McpContext,
        project_id: str | None = None,
        window_hours: StrictInt = 24,
        window: UsageWindow | None = None,
    ) -> _Out:
        """Return system or project cache metrics."""
        p, w = project_id, window_hours
        return await g.call(ctx, lambda a: a.cache.metrics(p, window_hours=w, window=window))

    @g.tool(_R)
    async def list_project_cache_entries(
        ctx: McpContext, project_id: str, filters: CacheEntriesQueryInput | None = None
    ) -> _Out:
        """List cached entries for one project."""
        kw = filters.model_dump(exclude_none=True) if filters else {}
        return await g.call(ctx, lambda a: a.cache.list_project_entries(project_id, **kw))

    @g.tool(_D)
    async def purge_cache(
        ctx: McpContext,
        project_id: str | None = None,
        filters: ca.CacheInvalidateRequest | None = None,
        confirm: StrictBool = False,
    ) -> _Out:
        """Purge account or project cache entries (requires confirm=true)."""
        sc, p, f = "this project cache" if project_id else "the account cache", project_id, filters
        return await g.confirm(ctx, confirm, f"purge {sc}", lambda a: a.cache.purge(p, filters=f))
