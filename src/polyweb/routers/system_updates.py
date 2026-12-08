"""System version identity and admin-gated host update routes."""

from __future__ import annotations

from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException

from polyweb.configuration.config import get_settings
from polyweb.configuration.version import load_build_info
from polyweb.infrastructure.updater_client import UpdaterClient, UpdaterClientError
from polyweb.models.release import (
    BuildInfo,
    PublishedChannel,
    StartUpdateRequest,
    StartUpdateResponse,
    SystemUpdatePlanResponse,
)
from polyweb.models.users import UserPrincipal
from polyweb.persistence.database_migrations import migration_head
from polyweb.routers.auth import current_principal, require_admin

_AdminPrincipal = Annotated[UserPrincipal, Depends(require_admin)]
_SignedInPrincipal = Annotated[UserPrincipal, Depends(current_principal)]


def _updater_client() -> UpdaterClient | None:
    settings = get_settings()
    if not settings.updater_url or settings.updater_hmac_secret is None:
        return None
    secret = settings.updater_hmac_secret.get_secret_value()
    if not secret:
        return None
    return UpdaterClient(settings.updater_url, secret)


def register_system_update_routes(app: FastAPI) -> None:
    """Register build-identity and system-admin update routes under ``/api/v1/system``."""

    @app.get("/api/v1/system/version", response_model=BuildInfo)
    async def system_version(_principal: _SignedInPrincipal) -> BuildInfo:
        """Return non-sensitive build identity and docs URLs for the signed-in dashboard."""

        return load_build_info(alembic_head=migration_head())

    @app.get("/api/v1/system/updates/plan", response_model=SystemUpdatePlanResponse)
    async def system_update_plan(
        principal: _AdminPrincipal,
        channel: PublishedChannel | None = None,
        target_version: str | None = None,
    ) -> SystemUpdatePlanResponse:
        """Return the resolved upgrade plan from the host updater (system_admin only)."""

        settings = get_settings()
        installed = load_build_info(alembic_head=migration_head())
        effective_channel: PublishedChannel = channel or settings.release_channel
        client = _updater_client()
        if client is None:
            return SystemUpdatePlanResponse(
                installed=installed,
                channel=effective_channel,
                updater_configured=False,
                status_message=(
                    "Host updater is not configured (set POLYWEB_UPDATER_URL and "
                    "POLYWEB_UPDATER_HMAC_SECRET on the host)."
                ),
            )
        try:
            available, plan, active_job = await client.fetch_plan(
                actor=str(principal.id),
                channel=effective_channel,
                target_version=target_version,
            )
        except UpdaterClientError as error:
            return SystemUpdatePlanResponse(
                installed=installed,
                channel=effective_channel,
                updater_configured=True,
                status_message=str(error),
            )
        return SystemUpdatePlanResponse(
            installed=installed,
            channel=effective_channel,
            updater_configured=True,
            available_version=available,
            plan=plan,
            active_job=active_job,
        )

    @app.post(
        "/api/v1/system/updates",
        response_model=StartUpdateResponse,
        status_code=202,
    )
    async def start_system_update(
        request: StartUpdateRequest,
        principal: _AdminPrincipal,
    ) -> StartUpdateResponse:
        """Request the host updater to run an ordered upgrade (system_admin only)."""

        client = _updater_client()
        if client is None:
            raise HTTPException(
                status_code=503,
                detail="host updater is not configured on this installation",
            )
        try:
            return await client.start_update(request, actor=str(principal.id))
        except UpdaterClientError as error:
            raise HTTPException(status_code=error.status_code, detail=str(error)) from error


__all__ = ["register_system_update_routes"]
