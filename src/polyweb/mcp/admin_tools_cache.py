"""System Cache toolset for Polyweb Admin MCP."""

from typing import Annotated, Any, Literal

from mcp.server.fastmcp import FastMCP
from pydantic import BaseModel, ConfigDict, Field, SecretStr, StrictBool, StrictInt

from polyweb.mcp.admin_auth import AdminMcpRuntime, McpContext, ToolGroup
from polyweb.mcp.admin_policy import AdminMcpPolicy, AdminToolset, ToolSafety
from polyweb.models import cache as cm
from polyweb.models import cache_admin as ca
from polyweb.models.client import ClientErrorCode, ClientErrorPayload
from polyweb.models.settings import SystemCacheDefaults
from polyweb.services.admin_client import AdminApiClient
from polyweb.services.api_client import PolywebClientError

_R, _W, _SW = ToolSafety.READ, ToolSafety.WRITE, ToolSafety.SECRET_WRITE
_Out = dict[str, Any]
type CacheSecretSlot = Literal["qdrant", "embedding", "rerank", "classifier"]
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


async def _write_cache_secret(
    a: AdminApiClient,
    rev: int,
    slot: CacheSecretSlot,
    key: SecretStr,
    cfg: SystemCacheDefaults | None,
) -> ca.CacheSystemConfigResponse:
    if not key.get_secret_value().strip():
        raise ValueError("api_key must not be blank")
    if cfg is None:
        cur = await a.system.get_system_cache_config()
        if cur.revision != rev:
            msg = f"expected_revision {rev} does not match current revision {cur.revision}"
            raise PolywebClientError(
                ClientErrorPayload(code=ClientErrorCode.CONFLICT, detail=msg, status_code=409)
            )
        cfg = cur.config
    upd = ca.CacheSystemConfigUpdate.model_validate(
        {"expected_revision": rev, "config": cfg, f"{slot}_api_key": key}
    )
    return await a.system.put_system_cache_config(upd)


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
