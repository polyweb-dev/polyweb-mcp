"""Model & Intelligence Registry toolset for Polyweb Admin MCP."""

from typing import Annotated, Any
from uuid import UUID

from mcp.server.fastmcp import FastMCP
from pydantic import BaseModel, ConfigDict, Field, SecretStr, StrictBool, StrictInt

from polyweb.mcp.admin_auth import AdminMcpRuntime, McpContext, ToolGroup
from polyweb.mcp.admin_policy import AdminMcpPolicy, AdminToolset, ToolSafety
from polyweb.models import model_discovery as md
from polyweb.models import model_registry as mr
from polyweb.models.client import ClientErrorCode, ClientErrorPayload
from polyweb.services.admin_client import AdminApiClient
from polyweb.services.api_client import PolywebClientError

_R, _W, _SW = ToolSafety.READ, ToolSafety.WRITE, ToolSafety.SECRET_WRITE
_Out = dict[str, Any]
type NonNegRevision = Annotated[StrictInt, Field(ge=0)]
_STRICT_CFG = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)
_READ_ONLY_BINDING_FIELDS = frozenset(
    {"api_key_configured", "api_key_hint", "vault_slot", "vault_origin"}
)


class ModelBindingUpdateInput(BaseModel):
    """Non-secret capability binding update input for Admin MCP."""

    model_config = _STRICT_CFG
    enabled: StrictBool = False
    deployment_mode: mr.DeploymentMode = "custom"
    provider_preset: mr.ProviderPresetId = "custom"
    backend: mr.ModelProtocol = "none"
    base_url: str | None = None
    model: str | None = None
    dimensions: StrictInt | None = Field(default=None, ge=64, le=4096)
    timeout_ms: StrictInt = Field(default=5000, ge=100, le=60000)
    clear_api_key: StrictBool = False


class SystemModelsUpdateInput(BaseModel):
    """Non-secret system model registry update payload for Admin MCP."""

    model_config = _STRICT_CFG
    expected_revision: NonNegRevision
    embedding: ModelBindingUpdateInput | None = None
    rerank: ModelBindingUpdateInput | None = None
    decisions: ModelBindingUpdateInput | None = None
    llm: ModelBindingUpdateInput | None = None
    allow_private_endpoints: StrictBool | None = None


class ProjectModelsUpdateInput(BaseModel):
    """Non-secret project model capability override payload for Admin MCP."""

    model_config = _STRICT_CFG
    expected_revision: NonNegRevision
    embedding: ModelBindingUpdateInput | None = None
    rerank: ModelBindingUpdateInput | None = None
    decisions: ModelBindingUpdateInput | None = None
    llm: ModelBindingUpdateInput | None = None


class ModelDiscoveryInput(BaseModel):
    """Non-secret live provider model catalog discovery payload for Admin MCP."""

    model_config = _STRICT_CFG
    capability: mr.CapabilitySlot
    provider_preset: mr.ProviderPresetId = "custom"
    deployment_mode: mr.DeploymentMode | None = None
    base_url: str | None = None
    refresh: StrictBool = False
    project_id: UUID | None = None


class ModelConnectionTestInput(BaseModel):
    """Non-secret draft-capable live connection probe payload for Admin MCP."""

    model_config = _STRICT_CFG
    capability: mr.CapabilitySlot
    provider_preset: mr.ProviderPresetId | None = None
    deployment_mode: mr.DeploymentMode | None = None
    backend: mr.ModelProtocol | None = None
    base_url: str | None = None
    model: str | None = None
    dimensions: StrictInt | None = Field(default=None, ge=64, le=4096)
    timeout_ms: StrictInt | None = Field(default=None, ge=100, le=60000)
    project_id: UUID | None = None
    query: str | None = None
    documents: list[str] | None = Field(default=None, max_length=16)
    choices: list[str] | None = Field(default=None, max_length=16)


async def _write_model_secret(
    a: AdminApiClient,
    rev: int,
    slot: mr.CapabilitySlot,
    key: SecretStr,
    binding: ModelBindingUpdateInput | None,
    *,
    project_id: str | None = None,
) -> md.SystemModelsConfigResponse | mr.ProjectModelsOverrideConfig:
    if not key.get_secret_value().strip():
        raise ValueError("api_key must not be blank")
    if binding is None:
        cur = (
            await a.models.get_project_models_config(project_id)
            if project_id is not None
            else await a.models.get_system_models_config()
        )
        if cur.revision != rev:
            msg = f"expected_revision {rev} does not match current revision {cur.revision}"
            raise PolywebClientError(
                ClientErrorPayload(code=ClientErrorCode.CONFLICT, detail=msg, status_code=409)
            )
        existing = cur.binding_for(slot)
        if existing is None:
            raise ValueError(f"{slot} binding is not configured; provide binding fields")
        slot_data = existing.model_dump(exclude=set(_READ_ONLY_BINDING_FIELDS))
    else:
        if binding.clear_api_key:
            raise ValueError("cannot set api_key when clear_api_key=True")
        slot_data = binding.model_dump(exclude_unset=True, exclude={"clear_api_key"})
    slot_data["api_key"] = key
    payload = {"expected_revision": rev, slot: slot_data}
    if project_id is not None:
        return await a.models.put_project_models_config(
            project_id, mr.ProjectModelsOverrideUpdate.model_validate(payload)
        )
    return await a.models.put_system_models_config(
        mr.SystemModelsConfigUpdate.model_validate(payload)
    )


def register_models_tools(
    server: FastMCP, runtime: AdminMcpRuntime, policy: AdminMcpPolicy
) -> None:
    """Register Model & Intelligence Registry Admin MCP tools under ``AdminToolset.MODELS``."""
    g = ToolGroup(server, runtime, policy, AdminToolset.MODELS)

    @g.tool(_R)
    async def get_system_models_config(ctx: McpContext) -> _Out:
        """Return system-wide model capability bindings and dynamic provider presets."""
        return await g.call(ctx, lambda a: a.models.get_system_models_config())

    @g.tool(_W, idempotent=True)
    async def update_system_models_config(ctx: McpContext, body: SystemModelsUpdateInput) -> _Out:
        """Update non-secret system model capability bindings or clear vault keys atomically."""
        return await g.call(
            ctx,
            lambda a: a.models.put_system_models_config(
                mr.SystemModelsConfigUpdate.model_validate(body.model_dump(exclude_unset=True))
            ),
        )

    @g.tool(_SW)
    async def set_system_model_secret(
        ctx: McpContext,
        expected_revision: NonNegRevision,
        slot: mr.CapabilitySlot,
        api_key: SecretStr,
        binding: ModelBindingUpdateInput | None = None,
    ) -> _Out:
        """Write one encrypted system model capability vault API key atomically."""
        return await g.call(
            ctx, lambda a: _write_model_secret(a, expected_revision, slot, api_key, binding)
        )

    @g.tool(_W, open_world=True)
    async def discover_models(ctx: McpContext, body: ModelDiscoveryInput) -> _Out:
        """Dynamically discover models from a provider catalog without inline secrets."""
        return await g.call(
            ctx,
            lambda a: a.models.discover_models(
                md.ModelDiscoveryRequest.model_validate(body.model_dump(exclude_unset=True))
            ),
        )

    @g.tool(_W, open_world=True)
    async def test_model_connection(ctx: McpContext, body: ModelConnectionTestInput) -> _Out:
        """Probe a saved or draft model capability binding without inline secrets."""
        return await g.call(
            ctx,
            lambda a: a.models.test_model_connection(
                md.ModelConnectionTestRequest.model_validate(body.model_dump(exclude_unset=True))
            ),
        )

    @g.tool(_R)
    async def get_project_models_config(ctx: McpContext, project_id: str) -> _Out:
        """Return project model capability overrides, vault status, and system defaults."""
        return await g.call(ctx, lambda a: a.models.get_project_models_config(project_id))

    @g.tool(_W, idempotent=True)
    async def update_project_models_config(
        ctx: McpContext, project_id: str, body: ProjectModelsUpdateInput
    ) -> _Out:
        """Update non-secret project model capability overrides or reset slots to inherit."""
        return await g.call(
            ctx,
            lambda a: a.models.put_project_models_config(
                project_id,
                mr.ProjectModelsOverrideUpdate.model_validate(body.model_dump(exclude_unset=True)),
            ),
        )

    @g.tool(_SW)
    async def set_project_model_secret(
        ctx: McpContext,
        project_id: str,
        expected_revision: NonNegRevision,
        slot: mr.CapabilitySlot,
        api_key: SecretStr,
        binding: ModelBindingUpdateInput | None = None,
    ) -> _Out:
        """Write one encrypted project model capability vault API key atomically."""
        r, s, k, b = expected_revision, slot, api_key, binding
        return await g.call(
            ctx, lambda a: _write_model_secret(a, r, s, k, b, project_id=project_id)
        )


__all__ = ["register_models_tools"]
