"""Caller-authorized REST routes for budget, provider health, and result replay."""

from uuid import UUID

from fastapi import FastAPI, HTTPException, Response

from polyweb.infrastructure.auth_asgi import current_verified_principal
from polyweb.models import caller_status as cs
from polyweb.models import result_replay as rr
from polyweb.models.projects import PermissionAction, ProjectApiKeyPrincipal, ProjectContext
from polyweb.models.users import UserPrincipal
from polyweb.persistence.storage import SQLiteRepository
from polyweb.services import caller_status as svc
from polyweb.services import execution_scope as es
from polyweb.services import result_replay as replay_svc
from polyweb.services.authorization import human_principal

_NO_STORE = {"Cache-Control": "no-store"}
_ERR = {
    es.ExecutionUnauthenticated: (401, "not authenticated"),
    es.ExecutionStorageUnavailable: (503, "status is temporarily unavailable"),
    es.ExecutionProjectRequired: (422, "project_id is required"),
    es.ExecutionProjectArchived: (409, "project is archived"),
    es.ExecutionForbidden: (403, "status read is not permitted"),
}


async def _ctx(app: FastAPI, pid: UUID | None) -> tuple[SQLiteRepository, ProjectContext]:
    v = current_verified_principal()
    p = human_principal(v) if isinstance(v, UserPrincipal) else v
    act = PermissionAction.PROVIDERS_READ
    if isinstance(p, ProjectApiKeyPrincipal):
        act = PermissionAction(next(iter(p.scopes), "search.execute"))
    repo: SQLiteRepository | None = app.state.repository
    try:
        b = await es.resolve_execution_boundary(repo, p, project_id=pid, action=act)
    except es.ExecutionScopeError as err:
        code, msg = _ERR.get(type(err), (404, "project is unavailable"))
        hdrs = {"WWW-Authenticate": "Bearer"} if code == 401 else None
        raise HTTPException(code, msg, hdrs) from err
    assert repo is not None
    return repo, b.context


def register_caller_status_routes(app: FastAPI) -> None:
    @app.get("/budget", response_model=cs.CallerBudgetResponse)
    async def budget(project_id: UUID | None = None) -> cs.CallerBudgetResponse:
        repo, ctx = await _ctx(app, project_id)
        return await svc.project_budget(repo, ctx, app.state.limits)

    @app.get("/providers/health", response_model=cs.CallerProviderHealthResponse)
    async def health(project_id: UUID | None = None) -> cs.CallerProviderHealthResponse:
        repo, ctx = await _ctx(app, project_id)
        return await svc.provider_health(repo, ctx, app.state.limits, app.state.execution)

    @app.get("/results/{request_id}", response_model=rr.ResultReplayResponse)
    async def get_result(
        request_id: str,
        response: Response,
        view: rr.ReplayView = "full",
        project_id: UUID | None = None,
    ) -> rr.ResultReplayResponse:
        response.headers["Cache-Control"] = "no-store"
        _, ctx = await _ctx(app, project_id)
        if not (ops := replay_svc.allowed_replay_operations(ctx)):
            raise HTTPException(403, "result read is not permitted", _NO_STORE)
        if not rr.is_valid_request_id(request_id):
            raise HTTPException(400, "invalid request_id", _NO_STORE)
        st: replay_svc.ResultReplayStore | None = getattr(app.state, "result_replay", None)
        found = (
            st.get(ctx.project_id, request_id, view=view, allowed_operations=ops) if st else None
        )
        if found is None:
            raise HTTPException(404, "result not found", _NO_STORE)
        return found
