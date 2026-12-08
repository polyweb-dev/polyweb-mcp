"""Read-only project view of assigned vault pools."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Request

from polyweb.models.users import UserPrincipal
from polyweb.models.vault import PoolOwner as PoolOwner
from polyweb.models.vault import ProjectPoolRead as ProjectPoolRead
from polyweb.routers.auth import current_principal
from polyweb.routers.control_errors import control_repository
from polyweb.services.key_pools import KeyPoolService

router = APIRouter(prefix="/api/v1/projects", tags=["project pools"])
Principal = Annotated[UserPrincipal, Depends(current_principal)]


@router.get("/{project_id}/pools", response_model=list[ProjectPoolRead])
async def list_project_pools(
    request: Request, actor: Principal, project_id: UUID
) -> list[ProjectPoolRead]:
    return await KeyPoolService(control_repository(request)).list_for_project(actor, project_id)
