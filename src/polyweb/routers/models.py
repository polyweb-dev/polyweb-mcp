"""System and project Model & Intelligence Registry HTTP routes.

Thin transport layer over :mod:`polyweb.services.model_registry`,
:mod:`polyweb.services.model_discovery`, and :mod:`polyweb.services.model_probes`.
Every route uses :class:`~polyweb.routers.cache._SecretSafeRoute` so 422 validation
errors and domain errors never echo ``api_key`` secrets or raw internal URLs.
"""

from __future__ import annotations

from uuid import UUID

import httpx
from fastapi import APIRouter, FastAPI, HTTPException, Request

from polyweb.models import model_discovery as md
from polyweb.models import model_registry as mr
from polyweb.routers import cache as cr
from polyweb.services import cache_admin as ca
from polyweb.services import model_discovery, model_probes, model_registry

system_models_router = APIRouter(
    prefix="/api/v1/system/models", tags=["models"], route_class=cr._SecretSafeRoute
)
project_models_router = APIRouter(
    prefix="/api/v1/projects/{project_id}/models", tags=["models"], route_class=cr._SecretSafeRoute
)


def _resolve_models_http_client(request: Request) -> httpx.AsyncClient | None:
    client = getattr(request.app.state, "models_http_client", None)
    if isinstance(client, httpx.AsyncClient):
        return client
    return cr._resolve_cache_http_client(request)


def _registry(request: Request) -> model_registry.ModelRegistryService:
    return model_registry.ModelRegistryService(
        cr.resolve_cache_repository(request),
        cr.resolve_secret_store(request),
        allow_private_endpoints=cr.resolve_allow_private_endpoints(request),
    )


def _inline_update_secrets(body: mr.ProjectModelsOverrideUpdate) -> tuple[str | None, ...]:
    secrets: list[str | None] = []
    for slot in mr.CAPABILITY_SLOTS:
        binding = getattr(body, slot)
        if binding is not None:
            secrets.append(ca.clean_secret(binding.api_key))
    return tuple(secrets)


def _to_system_response(cfg: mr.SystemModelsConfig) -> md.SystemModelsConfigResponse:
    return md.SystemModelsConfigResponse(
        **cfg.model_dump(), presets=list(mr.MODEL_PROVIDER_PRESETS)
    )


@system_models_router.get("/config", response_model=md.SystemModelsConfigResponse)
async def get_system_models_config_route(
    request: Request, principal: cr.CachePrincipal
) -> md.SystemModelsConfigResponse:
    """Return system-wide model capability bindings together with dynamic provider presets."""
    cfg = await _registry(request).get_system_models(principal)
    return _to_system_response(cfg)


@system_models_router.put("/config", response_model=md.SystemModelsConfigResponse)
async def put_system_models_config_route(
    request: Request, principal: cr.CachePrincipal, body: mr.SystemModelsConfigUpdate
) -> md.SystemModelsConfigResponse:
    """Atomically update system capability bindings, vault CAS slots, and legacy cache config."""
    cache = cr.resolve_cache_service(request)
    try:
        saved = await _registry(request).update_system_models(
            principal,
            body,
            allow_private_endpoints=cr.resolve_allow_private_endpoints(request),
            on_config_updated=cr._reload_callback(cache),
        )
    except ValueError as exc:
        if type(exc) is not ValueError:
            raise
        detail = model_registry.sanitize_model_error(
            str(exc), secrets=_inline_update_secrets(body), fallback="invalid model configuration"
        )
        raise HTTPException(status_code=422, detail=detail) from None
    return _to_system_response(saved)


@system_models_router.post("/discover", response_model=md.ModelDiscoveryResponse)
async def discover_system_models_route(
    request: Request, principal: cr.CachePrincipal, body: md.ModelDiscoveryRequest
) -> md.ModelDiscoveryResponse:
    """Dynamically query a cloud, local, or custom provider's live model catalog."""
    return await model_discovery.discover_models(
        cr.resolve_cache_repository(request),
        cr.resolve_secret_store(request),
        principal,
        body,
        allow_private_endpoints=cr.resolve_allow_private_endpoints(request),
        http_client=_resolve_models_http_client(request),
    )


@system_models_router.post("/test-connection", response_model=md.ModelConnectionTestResponse)
async def test_system_model_connection_route(
    request: Request, principal: cr.CachePrincipal, body: md.ModelConnectionTestRequest
) -> md.ModelConnectionTestResponse:
    """Run a capability-aware live connection probe for a saved or draft model binding."""
    return await model_probes.test_model_connection(
        cr.resolve_cache_repository(request),
        cr.resolve_secret_store(request),
        principal,
        body,
        allow_private_endpoints=cr.resolve_allow_private_endpoints(request),
        http_client=_resolve_models_http_client(request),
    )


@project_models_router.get("/config", response_model=mr.ProjectModelsOverrideConfig)
async def get_project_models_config_route(
    request: Request, principal: cr.CachePrincipal, project_id: UUID
) -> mr.ProjectModelsOverrideConfig:
    """Return project-level capability overrides, vault presence hints, and system defaults."""
    return await _registry(request).get_project_models(principal, project_id)


@project_models_router.put("/config", response_model=mr.ProjectModelsOverrideConfig)
async def put_project_models_config_route(
    request: Request,
    principal: cr.CachePrincipal,
    project_id: UUID,
    body: mr.ProjectModelsOverrideUpdate,
) -> mr.ProjectModelsOverrideConfig:
    """Atomically update project capability overrides and scoped vault CAS slots."""
    cache = cr.resolve_cache_service(request)
    try:
        res = await _registry(request).update_project_models(
            principal,
            project_id,
            body,
            allow_private_endpoints=cr.resolve_allow_private_endpoints(request),
        )
    except ValueError as exc:
        if type(exc) is not ValueError:
            raise
        detail = model_registry.sanitize_model_error(
            str(exc), secrets=_inline_update_secrets(body), fallback="invalid model configuration"
        )
        raise HTTPException(status_code=422, detail=detail) from None
    await cr._invalidate_aux(cache)
    return res


def register_models_routes(app: FastAPI) -> None:
    """Register system and project Model & Intelligence Registry HTTP routes on ``app``."""
    app.include_router(system_models_router)
    app.include_router(project_models_router)


__all__ = [
    "project_models_router",
    "register_models_routes",
    "system_models_router",
]
