"""HTTP endpoints for explicit ScrapeCreators team mapping in the vault."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, status

from polyweb.models.users import UserPrincipal
from polyweb.models.vault import VaultKeyDetails, VaultTeamCreate, VaultTeamLink, VaultTeamRead
from polyweb.routers.auth import current_principal
from polyweb.routers.control_errors import control_repository, control_secret_store
from polyweb.services.vault_teams import VaultTeamService

router = APIRouter(prefix="/api/v1/account/vault", tags=["vault"])
Principal = Annotated[UserPrincipal, Depends(current_principal)]


def _service(request: Request) -> VaultTeamService:
    return VaultTeamService(control_repository(request), control_secret_store(request))


def _retire_key_adapter(request: Request, key_id: UUID) -> None:
    execution = getattr(request.app.state, "execution", None)
    retire = getattr(execution, "retire_credential_adapters", None)
    if callable(retire):
        retire({key_id})


@router.get("/teams", response_model=list[VaultTeamRead])
async def list_teams(
    request: Request,
    actor: Principal,
    provider_type: str = Query(default="scrapecreators"),
) -> list[VaultTeamRead]:
    return await _service(request).list_teams(actor, provider_type=provider_type)


@router.post("/teams", response_model=VaultTeamRead, status_code=status.HTTP_201_CREATED)
async def create_team(request: Request, actor: Principal, body: VaultTeamCreate) -> VaultTeamRead:
    return await _service(request).create_team(actor, body)


@router.put("/keys/{key_id}/team", response_model=VaultKeyDetails)
async def link_key_team(
    request: Request, actor: Principal, key_id: UUID, body: VaultTeamLink
) -> VaultKeyDetails:
    details = await _service(request).link_key(actor, key_id, body.team_pool_id)
    _retire_key_adapter(request, key_id)
    return details


@router.delete("/keys/{key_id}/team", response_model=VaultKeyDetails)
async def unlink_key_team(request: Request, actor: Principal, key_id: UUID) -> VaultKeyDetails:
    details = await _service(request).unlink_key(actor, key_id)
    _retire_key_adapter(request, key_id)
    return details
