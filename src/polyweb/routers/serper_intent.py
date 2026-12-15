"""Project-scoped Serper search-intent configuration and live-probe HTTP router.

Thin transport layer over :mod:`polyweb.services.serper_intent_admin`, reusing
:class:`~polyweb.routers.cache._SecretSafeRoute` so 422 validation errors and
domain errors never leak ``api_key`` values or stack traces.
"""

from __future__ import annotations

from uuid import UUID

import httpx
from fastapi import APIRouter, FastAPI, HTTPException, Request

from polyweb.configuration.config import get_settings
from polyweb.models import serper_intent_admin as sia
from polyweb.models.projects import ProjectRolloutState
from polyweb.routers import cache as cr
from polyweb.services import cache_admin
from polyweb.services import serper_intent_admin as svc


def _resolve_rollout_state(request: Request) -> ProjectRolloutState:
    auth_service = getattr(request.app.state, "auth_service", None)
    state = getattr(getattr(auth_service, "settings", None), "projects_rollout_state", None)
    if isinstance(state, ProjectRolloutState):
        return state
    return get_settings().projects_rollout_state


def _resolve_probe_http_client(request: Request) -> httpx.AsyncClient | None:
    for attr in ("serper_intent_http_client", "cache_http_client"):
        client = getattr(request.app.state, attr, None)
        if isinstance(client, httpx.AsyncClient):
            return client
    return None


project_serper_intent_router = APIRouter(
    prefix="/api/v1/projects/{project_id}/serper-intent",
    tags=["serper-intent"],
    route_class=cr._SecretSafeRoute,
)


@project_serper_intent_router.get("/config", response_model=sia.SerperIntentConfigResponse)
async def get_project_serper_intent_config_route(
    project_id: UUID, request: Request, principal: cr.CachePrincipal
) -> sia.SerperIntentConfigResponse:
    """Return a project's Serper search-intent configuration and vault key status."""
    repo = cr.resolve_cache_repository(request)
    return await svc.get_project_serper_intent_config(
        repo,
        cr.resolve_secret_store(request),
        principal,
        project_id,
        rollout_state=_resolve_rollout_state(request),
    )


@project_serper_intent_router.put("/config", response_model=sia.SerperIntentConfigResponse)
async def put_project_serper_intent_config_route(
    project_id: UUID,
    request: Request,
    principal: cr.CachePrincipal,
    body: sia.SerperIntentConfigUpdate,
) -> sia.SerperIntentConfigResponse:
    """Atomically update project Serper search-intent settings and encrypted vault slot."""
    repo = cr.resolve_cache_repository(request)
    try:
        return await svc.update_project_serper_intent_config(
            repo,
            cr.resolve_secret_store(request),
            principal,
            project_id,
            body,
            allow_private_endpoints=cr.resolve_allow_private_endpoints(request),
            rollout_state=_resolve_rollout_state(request),
        )
    except ValueError as exc:
        if type(exc) is not ValueError:
            raise
        detail = cache_admin.sanitize_detail(
            str(exc),
            secrets=(cache_admin.clean_secret(body.api_key),),
            fallback="invalid serper intent configuration",
        )
        raise HTTPException(status_code=422, detail=detail) from None


@project_serper_intent_router.post("/test-connection", response_model=sia.SerperIntentTestResponse)
async def test_project_serper_intent_connection_route(
    project_id: UUID,
    request: Request,
    principal: cr.CachePrincipal,
    body: sia.SerperIntentTestRequest,
) -> sia.SerperIntentTestResponse:
    """Run an ephemeral SSRF-safe live probe of the project's Serper intent classifier."""
    repo = cr.resolve_cache_repository(request)
    return await svc.test_project_serper_intent_connection(
        repo,
        cr.resolve_secret_store(request),
        principal,
        project_id,
        body,
        allow_private_endpoints=cr.resolve_allow_private_endpoints(request),
        http_client=_resolve_probe_http_client(request),
        rollout_state=_resolve_rollout_state(request),
    )


def register_serper_intent_routes(app: FastAPI) -> None:
    """Register project-scoped Serper search-intent administration routes on ``app``."""
    app.include_router(project_serper_intent_router)


__all__ = [
    "project_serper_intent_router",
    "register_serper_intent_routes",
]
