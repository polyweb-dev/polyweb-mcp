"""System enterprise storage administration HTTP router."""

from __future__ import annotations

from contextlib import suppress
from pathlib import Path

import httpx
from fastapi import APIRouter, FastAPI, HTTPException, Request

from polyweb.models import storage_admin as sa
from polyweb.persistence.storage import SQLiteRepository
from polyweb.routers import cache as cr
from polyweb.services import settings as ss
from polyweb.services import storage_admin as svc

system_storage_router = APIRouter(
    prefix="/api/v1/system/storage",
    tags=["storage"],
    route_class=cr.SecretSafeRoute,
)


@system_storage_router.get("/config", response_model=sa.StorageConfigResponse)
async def get_storage_config(
    request: Request, principal: cr.CachePrincipal
) -> sa.StorageConfigResponse:
    repo = cr.resolve_cache_repository(request)
    store = cr.resolve_secret_store(request)
    allow_private = cr.resolve_allow_private_endpoints(request)
    return await svc.StorageAdminService(repo, store).get_config(
        principal, allow_private=allow_private
    )


@system_storage_router.put("/config", response_model=sa.StorageConfigResponse)
async def put_storage_config(
    request: Request, principal: cr.CachePrincipal, body: sa.StorageConfigUpdate
) -> sa.StorageConfigResponse:
    repo = cr.resolve_cache_repository(request)
    store = cr.resolve_secret_store(request)
    on_cache_updated = cr.resolve_reload_callback(cr.resolve_cache_service(request))
    allow_private = cr.resolve_allow_private_endpoints(request)
    try:
        return await svc.StorageAdminService(repo, store).update_config(
            principal, body, allow_private=allow_private, on_cache_updated=on_cache_updated
        )
    except (ValueError, ss.SettingsValidationError) as exc:
        if not isinstance(exc, ss.SettingsValidationError) and type(exc) is not ValueError:
            raise
        detail = svc.scrub_storage_error(
            str(exc),
            secrets=svc.extract_inline_secrets(body),
            fallback="invalid storage configuration",
        )
        raise HTTPException(status_code=422, detail=detail) from None


def _resolve_vector_cache_db_path(request: Request, repo: SQLiteRepository) -> Path | None:
    cache = cr.resolve_cache_service(request)
    store_path = getattr(getattr(cache, "_store", None), "database_path", None)
    if isinstance(store_path, Path):
        return store_path
    if svc.active_sql_engine(repo) != "sqlite":
        return None
    with suppress(ValueError):
        return cr.resolve_cache_db_path(cache, repo)
    return None


@system_storage_router.post("/test-connection", response_model=sa.StorageTestConnectionResponse)
async def test_storage_connection(
    request: Request, principal: cr.CachePrincipal, body: sa.StorageTestConnectionRequest
) -> sa.StorageTestConnectionResponse:
    repo = cr.resolve_cache_repository(request)
    store = cr.resolve_secret_store(request)
    cache_db_path = (
        _resolve_vector_cache_db_path(request, repo) if body.pillar == "vector" else None
    )
    state = request.app.state
    raw_client = getattr(state, "storage_http_client", None)
    http_client = (
        raw_client
        if isinstance(raw_client, httpx.AsyncClient)
        else cr.resolve_cache_http_client(request)
    )
    sql_driver = getattr(state, "storage_sql_probe_driver", None)
    allow_private = cr.resolve_allow_private_endpoints(request)
    return await svc.StorageAdminService(repo, store).test_connection(
        principal,
        body,
        allow_private=allow_private,
        cache_db_path=cache_db_path,
        http_client=http_client,
        sql_driver=sql_driver,
    )


def register_storage_routes(app: FastAPI) -> None:
    app.include_router(system_storage_router)
