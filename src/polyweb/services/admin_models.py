"""Typed control-plane client for system and project Model & Intelligence Registry APIs."""

from __future__ import annotations

from typing import Any
from uuid import UUID

from pydantic import BaseModel, SecretStr

from polyweb.models import model_discovery as md
from polyweb.models import model_registry as mr
from polyweb.services.admin_client import AdminResource, scrub_client_error, uuid_segment
from polyweb.services.api_client import PolywebClientError

type _SecretBody = (
    mr.SystemModelsConfigUpdate
    | mr.ProjectModelsOverrideUpdate
    | md.ModelDiscoveryRequest
    | md.ModelConnectionTestRequest
)


def _iter_inline_secrets(body: _SecretBody) -> list[str]:
    found: list[str] = []
    top_key = getattr(body, "api_key", None)
    if isinstance(top_key, SecretStr) and (raw := top_key.get_secret_value().strip()):
        found.append(raw)
    for slot in mr.CAPABILITY_SLOTS:
        binding = getattr(body, slot, None)
        sec = getattr(binding, "api_key", None)
        if isinstance(sec, SecretStr) and (raw := sec.get_secret_value().strip()):
            found.append(raw)
    return found


class AdminModelsClient(AdminResource):
    """Control-plane client for system/project model registry, discovery, and probes."""

    async def _secret_call[T: BaseModel](
        self,
        method: str,
        path: str,
        model: type[T],
        body: _SecretBody,
        **kw: Any,
    ) -> T:
        scrubbed: PolywebClientError | None = None
        try:
            return await self._model(
                method, path, model, body=body, exclude_unset=True, reveal_secrets=True, **kw
            )
        except PolywebClientError as exc:
            scrubbed = scrub_client_error(exc, _iter_inline_secrets(body))
        raise scrubbed

    async def get_system_models_config(self) -> md.SystemModelsConfigResponse:
        return await self._model(
            "GET", "/api/v1/system/models/config", md.SystemModelsConfigResponse
        )

    async def put_system_models_config(
        self, body: mr.SystemModelsConfigUpdate
    ) -> md.SystemModelsConfigResponse:
        return await self._secret_call(
            "PUT", "/api/v1/system/models/config", md.SystemModelsConfigResponse, body
        )

    async def discover_models(self, body: md.ModelDiscoveryRequest) -> md.ModelDiscoveryResponse:
        return await self._secret_call(
            "POST", "/api/v1/system/models/discover", md.ModelDiscoveryResponse, body
        )

    async def test_model_connection(
        self, body: md.ModelConnectionTestRequest
    ) -> md.ModelConnectionTestResponse:
        return await self._secret_call(
            "POST", "/api/v1/system/models/test-connection", md.ModelConnectionTestResponse, body
        )

    async def get_project_models_config(
        self, project_id: UUID | str
    ) -> mr.ProjectModelsOverrideConfig:
        pid = uuid_segment(project_id, label="project_id")
        return await self._model(
            "GET", f"/api/v1/projects/{pid}/models/config", mr.ProjectModelsOverrideConfig
        )

    async def put_project_models_config(
        self, project_id: UUID | str, body: mr.ProjectModelsOverrideUpdate
    ) -> mr.ProjectModelsOverrideConfig:
        pid = uuid_segment(project_id, label="project_id")
        return await self._secret_call(
            "PUT", f"/api/v1/projects/{pid}/models/config", mr.ProjectModelsOverrideConfig, body
        )


__all__ = ["AdminModelsClient"]
