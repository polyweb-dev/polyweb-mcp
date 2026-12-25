"""REST API for the Polyweb providers: FastAPI app with OpenAPI docs.

Thin HTTP layer over the shared project execution service: every search and
fetch resolves the verified project scope first, then runs the one
transport-independent execution path (bindings, strict caps, telemetry)
through :class:`polyweb.services.execution.ExecutionService`. Responses are
the provider-neutral contract models, so the OpenAPI schema at ``/docs``
documents them directly.

Every search/fetch call records usage, health, and quota telemetry through
:mod:`polyweb.services.monitoring`, the loopback monitoring reads
(``/stats``, ``/dashboard``) expose that telemetry, and the control plane
(:mod:`polyweb.routers.control`) serves the ``/api/v1`` provider
configuration and routing-policy endpoints. Credential mutations use the
credential-instance endpoints. Execution runs strictly through the project's
enabled credentials.
"""

import asyncio
import logging
import sqlite3
import time
from collections.abc import AsyncGenerator, Callable, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager, suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any

import httpx
from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse, Response

from polyweb.adapters.base import ProviderAdapter
from polyweb.adapters.parallel import PARALLEL_INSUFFICIENT_BALANCE
from polyweb.adapters.registry import close_adapters
from polyweb.configuration.config import get_settings, require_transport_port
from polyweb.configuration.version import (
    current_package_version,
    db_auto_upgrade_enabled,
    load_build_info,
)
from polyweb.infrastructure import trace_payloads as _tp
from polyweb.infrastructure.auth_asgi import (
    API_KEY_ROUTE_PATTERNS,
    API_KEY_ROUTES,
    BearerAuthMiddleware,
    current_verified_principal,
)
from polyweb.infrastructure.encrypted_store import (
    EncryptedDbSecretStore,
    load_secret_codec,
)
from polyweb.infrastructure.http import create_async_client
from polyweb.infrastructure.observability import (
    NO_OP_OBSERVABILITY,
    ObservabilityRuntime,
    _payload_capture_allowed,
    bind_execution_attribution,
    bind_trace_capture,
    build_observability,
    current_observability,
)
from polyweb.infrastructure.observability_asgi import (
    INGRESS_MONOTONIC_STATE_KEY,
    IngressDeadlineMiddleware,
    ProviderTraceMiddleware,
)
from polyweb.infrastructure.resilience import ProviderOperationError
from polyweb.infrastructure.runtime_gc import freeze_startup_gc
from polyweb.infrastructure.secrets import AsyncSecretStore
from polyweb.infrastructure.trace_payloads import _annotate_cache_miss_root
from polyweb.models.cache import EffectiveCachePolicy
from polyweb.models.contracts import (
    FetchRequest,
    FetchResponse,
    SearchRequest,
    SearchResponse,
)
from polyweb.models.execution_failures import (
    ExecutionAuthorityUnavailable,
    ExecutionQueueExpired,
    ExecutionQueueSaturated,
)
from polyweb.models.observability import ExecutionAttribution, TraceRootSpan
from polyweb.models.projects import PermissionAction, ProjectApiKeyPrincipal, ProjectContext
from polyweb.models.provider_limits import (
    LimitDeniedError,
    LimitStoreUnavailable,
    SyncResult,
)
from polyweb.models.quota_api import USDProviderLimits
from polyweb.models.release import BuildInfo
from polyweb.models.users import UserPrincipal
from polyweb.persistence.database_migrations import (
    DatabaseMigrationError,
    DatabaseResetRequired,
    exit_if_database_reset_required,
    migration_head,
    read_database_revision,
    upgrade_database,
)
from polyweb.persistence.storage import SQLiteRepository
from polyweb.persistence.trace_policy import METADATA_ONLY_POLICY as _ZDR_POLICY
from polyweb.routers.api_keys import register_api_key_routes
from polyweb.routers.auth import register_auth_routes, require_control_reader
from polyweb.routers.bindings import register_binding_routes
from polyweb.routers.cache import register_cache_routes
from polyweb.routers.cache_projects import register_project_cache_routes
from polyweb.routers.caller_status import register_caller_status_routes
from polyweb.routers.control import register_control_routes
from polyweb.routers.credential_oauth import OAUTH_HTTP_CLIENT_STATE
from polyweb.routers.credentials import register_project_credential_read_routes
from polyweb.routers.limits import err_meta, limit_denial_response, register_limit_routes
from polyweb.routers.models import register_models_routes
from polyweb.routers.observability import register_observability_routes
from polyweb.routers.project_pools import router as project_pools_router
from polyweb.routers.project_routing import register_project_routing_routes
from polyweb.routers.projects import register_project_routes
from polyweb.routers.retention import register_retention_routes
from polyweb.routers.settings import register_settings_routes
from polyweb.routers.storage import register_storage_routes
from polyweb.routers.system_updates import register_system_update_routes
from polyweb.routers.vault_keys import router as vault_keys_router
from polyweb.routers.vault_pools import router as vault_pools_router
from polyweb.routers.vault_teams import router as vault_teams_router
from polyweb.services import result_replay as _rr
from polyweb.services.api_keys import DEFAULT_USE_RECORDER, ApiKeyVerifier
from polyweb.services.authorization import human_principal
from polyweb.services.cache_runtime import CacheOnlyMissError
from polyweb.services.execution import (
    ExecutionAllFailed,
    ExecutionError,
    ExecutionNotPermitted,
    ExecutionRequestInvalid,
    ExecutionService,
    _terminal_out_of_credits,
)
from polyweb.services.execution_scope import (
    ExecutionForbidden,
    ExecutionProjectArchived,
    ExecutionProjectRequired,
    ExecutionScopeError,
    ExecutionStorageUnavailable,
    ExecutionUnauthenticated,
    execution_attribution,
    resolve_execution_boundary,
)
from polyweb.services.limits_sync import LimitSyncService
from polyweb.services.monitoring import (
    DEFAULT_RECENT_LIMIT,
    DashboardResponse,
    StatsResponse,
    clamp_recent_limit,
    clear_quota_poll_cache,
    collect_stats,
    resolve_database_path,
)
from polyweb.services.provider_runtime import (
    clear_config_cache,
    initialize_provider_configs,
    suppress_capture_if_scrapecreators_eligible,
)
from polyweb.services.rate_attempt_purge import RateAttemptPurgeService
from polyweb.services.search_size_caps import cap_search_response
from polyweb.services.users import AuthService

logger = logging.getLogger(__name__)

# Route templates that receive a root server span. Extending provider-querying
# coverage means adding one entry here (plus its operation shape) — the
# middleware, exporter, storage, and UI need no change.
_TRACED_ROUTES: dict[tuple[str, str], str] = {
    ("POST", "/search"): TraceRootSpan.SEARCH.value,
    ("POST", "/fetch"): TraceRootSpan.FETCH.value,
}


def _install_default_secret_store(app: FastAPI, repo: SQLiteRepository | None) -> None:
    """Install the encrypted runtime-settings store for an owned repository.

    An injected secret store stays untouched, so offline compositions keep their
    seam.
    """

    if not isinstance(repo, SQLiteRepository) or not app.state._uses_default_secret_store:
        return
    app.state.secret_store = EncryptedDbSecretStore(
        repo,
        load_secret_codec(get_settings()),
    )


async def _verify_access_token(app: FastAPI, token: str) -> UserPrincipal | None:
    """Verify one access JWT through the app's auth service."""

    service: AuthService | None = app.state.auth_service
    if service is None:
        return None
    return await service.verify_token(token)


async def _verify_refresh_token(app: FastAPI, token: str) -> UserPrincipal | None:
    """Verify one opaque refresh credential for the protected refresh route."""

    service: AuthService | None = app.state.auth_service
    if service is None:
        return None
    return await service.verify_refresh_token(token)


def _execution_repository(app: FastAPI) -> SQLiteRepository | None:
    """Return the repository that owns projects, keys and execution scope."""

    repository: SQLiteRepository | None = app.state.repository
    return repository


async def _verify_api_key(app: FastAPI, token: str) -> ProjectApiKeyPrincipal | None:
    """Verify one project API key on an execution route; nothing is cached."""

    repository = _execution_repository(app)
    if repository is None:
        return None
    return await ApiKeyVerifier(repository).verify(token)


async def _reserve_registration(app: FastAPI, peer_address: str) -> int | None:
    """Reserve public-registration capacity before the endpoint runs."""

    service: AuthService | None = app.state.auth_service
    if service is None:
        raise RuntimeError("account authentication is not configured")
    return await service.reserve_registration(peer_address=peer_address)


async def _open_accounts(
    auth: AuthService,
    *,
    repo: SQLiteRepository | None,
    database: str | Path | None,
    owns_auth_service: bool,
) -> None:
    """Attach the app's repository to a composed auth service, then open it.

    An injected service always opens. A composed service opens when it has a real
    database: the app's repository, an explicit database argument, or the database
    it owns. A composition with only injected adapters keeps no account store, so
    it creates no stray database file.
    """

    if owns_auth_service and isinstance(repo, SQLiteRepository):
        auth.attach_repository(repo)
    if not owns_auth_service or auth.repository is not None or database is not None:
        await auth.open()


async def _teardown_app_lifespan(
    app: FastAPI,
    repo: SQLiteRepository | None,
    routes: list[ProviderAdapter],
    stop_limits: asyncio.Event,
    auth: AuthService,
    owns_repository: bool,
    repository: SQLiteRepository | None,
    owns_client: bool,
    client: httpx.AsyncClient | None,
) -> None:
    """Flush traces, stop the limit services, then close owned composition resources."""

    # Traces are force-flushed and shut down before the repository and
    # adapters close, so the last batch cannot race a closing database.
    runtime: ObservabilityRuntime = app.state.observability
    app.state.observability = NO_OP_OBSERVABILITY
    await asyncio.to_thread(runtime.shutdown)
    # The per-credential adapters close with their cache first, so no poll can
    # race a closing database.
    execution = app.state.execution
    app.state.execution = None
    app.state.cache = None
    if (replay := getattr(app.state, "result_replay", None)) is not None:
        replay.clear()
    if execution is not None:
        await execution.aclose()
    # Queued API key bookkeeping (use stamps, denial events) finishes before
    # any repository closes, injected or owned.
    await DEFAULT_USE_RECORDER.drain()
    # The limit services stop before the repository and adapters close. No
    # limit polling task runs (TASK-000070).
    await _stop_limits(app, stop_limits)
    if owns_repository and repo is not None:
        clear_quota_poll_cache(repo, routes)
        clear_config_cache(repo)
        app.state.repository = None
        await repo.close()
    else:
        clear_quota_poll_cache(repository, routes)
        clear_config_cache(repository)
    await auth.close()
    await close_adapters(routes, client if owns_client else None)


def create_app(
    adapters: Sequence[ProviderAdapter] | None = None,
    repository: SQLiteRepository | None = None,
    *,
    database: str | Path | None = None,
    secret_store: AsyncSecretStore | None = None,
    auth_service: AuthService | None = None,
) -> FastAPI:
    """Create the FastAPI app routing every operation to a configured adapter.

    After the repository opens, the default store is encrypted runtime settings
    backed by the local master key; injected ``secret_store`` values remain
    offline seams. On-demand adapter construction receives the resolved
    app-scoped vault key.

    Account authentication reuses this app's operational repository without
    taking ownership of it. Only an injected ``auth_service`` keeps its own
    database and lifecycle.
    """

    freeze_startup_gc()
    owns_client = adapters is None
    client = create_async_client() if owns_client else None
    routes = list(adapters) if adapters is not None else []
    # The repository is owned only when neither adapters nor a repository was
    # injected: the composition root then opens (and closes) its own database.
    owns_repository = repository is None and adapters is None
    owns_auth_service = auth_service is None
    accounts = auth_service or AuthService(get_settings(), repository=repository, database=database)

    lifespan = _app_lifespan(
        adapters=adapters,
        repository=repository,
        client=client,
        routes=routes,
        database=database,
        owns_client=owns_client,
        owns_repository=owns_repository,
        owns_auth_service=owns_auth_service,
    )

    # The browser origin allowlist reaches the guard, the middleware, and the auth
    # router through this composition only. An empty allowlist keeps the
    # programmatic JSON pair and Bearer refresh contract for every client.
    browser_origins = frozenset(get_settings().auth_browser_origins)
    app = FastAPI(title="Polyweb", version=current_package_version(), lifespan=lifespan)
    app.state.ready = False
    app.state.alembic_head = None
    app.state.build_info = None
    app.state.repository = repository
    app.state._routes = routes
    app.state._client = client
    app.state.secret_store = secret_store
    app.state._uses_default_secret_store = secret_store is None
    app.state._control_lock = asyncio.Lock()
    app.state.limits = None
    app.state.limits_sync = None
    app.state._limits_task = None
    app.state.execution = None
    app.state.cache = None
    app.state.result_replay = _rr.ResultReplayStore.from_settings(get_settings())
    app.state.auth_service = accounts
    app.state._owns_auth_service = owns_auth_service
    app.state.auth_browser_origins = browser_origins
    # Tracing starts disabled and is enabled by the lifespan once the trace
    # database is known, so tests that never enter the lifespan stay no-op.
    app.state.observability = NO_OP_OBSERVABILITY
    _add_middleware(app, browser_origins)
    _register_exception_handlers(app)
    # Register hot execution paths (/search, /fetch) first so Starlette matches
    # them immediately without scanning dozens of control-plane routes.
    _register_operation_routes(app)
    register_caller_status_routes(app)
    register_auth_routes(app)
    register_project_routes(app)
    register_project_routing_routes(app)
    register_api_key_routes(app)
    register_settings_routes(app)
    register_storage_routes(app)
    register_cache_routes(app)
    register_project_cache_routes(app)
    register_models_routes(app)
    register_retention_routes(app)
    register_system_update_routes(app)
    register_project_credential_read_routes(app)
    app.include_router(vault_keys_router)
    app.include_router(vault_pools_router)
    app.include_router(vault_teams_router)
    app.include_router(project_pools_router)
    register_binding_routes(app)
    register_control_routes(app)
    register_limit_routes(app)
    register_observability_routes(app)
    _register_monitoring_routes(app, routes)
    return app


def _app_lifespan(
    *,
    adapters: Sequence[ProviderAdapter] | None,
    repository: SQLiteRepository | None,
    client: httpx.AsyncClient | None,
    routes: list[ProviderAdapter],
    database: str | Path | None,
    owns_client: bool,
    owns_repository: bool,
    owns_auth_service: bool,
) -> Callable[[FastAPI], AbstractAsyncContextManager[None]]:
    """Build the app lifespan: open owned resources, compose, then tear down."""

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
        repo: SQLiteRepository | None = app.state.repository
        stop_limits = asyncio.Event()
        auth: AuthService = app.state.auth_service
        app.state.ready = False
        try:
            if owns_repository:
                repo = await SQLiteRepository.open(resolve_database_path(database))
                app.state.repository = repo
            _install_default_secret_store(app, repo)
            # Account access is available before the first request: an owned
            # database is migrated by ``open`` and validated by ``upgrade``.
            await _open_accounts(
                auth, repo=repo, database=database, owns_auth_service=owns_auth_service
            )
            await _compose_runtime_generation(
                app,
                repo,
                routes=routes,
                owns_adapters=adapters is None,
                adapter_source=adapters,
                owns_client=owns_client,
                database=database,
                stop_limits=stop_limits,
            )
            head = await asyncio.to_thread(migration_head)
            app.state.alembic_head = head
            app.state.build_info = await asyncio.to_thread(load_build_info, alembic_head=head)
            if owns_repository:
                freeze_startup_gc(force=True)
            app.state.ready = True
            yield
        finally:
            app.state.ready = False
            await _teardown_app_lifespan(
                app,
                repo,
                routes,
                stop_limits,
                auth,
                owns_repository,
                repository,
                owns_client,
                client,
            )

    return lifespan


def _add_middleware(app: FastAPI, browser_origins: frozenset[str]) -> None:
    """Install the trace, auth guard, and ingress-deadline middleware in order."""

    app.add_middleware(
        ProviderTraceMiddleware,
        runtime_getter=lambda: app.state.observability,
        traced_routes=_TRACED_ROUTES,
    )
    # Added last, so the guard sits outside the trace middleware: a rejected
    # request can neither reach an endpoint nor open a provider trace root.
    app.add_middleware(
        BearerAuthMiddleware,
        browser_origins=browser_origins,
        verify_token=lambda token: _verify_access_token(app, token),
        verify_refresh_token=lambda token: _verify_refresh_token(app, token),
        verify_api_key=lambda token: _verify_api_key(app, token),
        api_key_routes=API_KEY_ROUTES,
        api_key_route_patterns=API_KEY_ROUTE_PATTERNS,
        registration_limit=lambda peer: _reserve_registration(app, peer),
    )
    # Added last, so arrival time is stamped before authentication and body
    # processing as well as before the handler's own deadline logic.
    app.add_middleware(IngressDeadlineMiddleware)


def _register_exception_handlers(app: FastAPI) -> None:
    """Map admission, queue, and authority refusals to their HTTP responses."""

    @app.exception_handler(LimitDeniedError)
    async def _limit_denied(_: Any, exc: LimitDeniedError) -> JSONResponse:
        """Transport one local admission denial as 402 or 429 with Retry-After."""

        return limit_denial_response(exc)

    @app.exception_handler(LimitStoreUnavailable)
    async def _limit_store(_: Any, exc: LimitStoreUnavailable) -> JSONResponse:
        """Return a safe 503 before a metered vendor call when the store fails."""

        return JSONResponse(status_code=503, content={"detail": str(exc), **err_meta(exc)})

    @app.exception_handler(ExecutionQueueSaturated)
    async def _queue_saturated(_: Any, exc: ExecutionQueueSaturated) -> JSONResponse:
        """Queue saturation is its own bounded-capacity refusal."""

        return JSONResponse(
            status_code=429,
            content={"detail": exc.detail, **err_meta(exc)},
            headers={"Retry-After": str(exc.retry_after_seconds)},
        )

    @app.exception_handler(ExecutionQueueExpired)
    async def _queue_expired(_: Any, exc: ExecutionQueueExpired) -> JSONResponse:
        """An expired queue wait is retriable and distinct from rate denial."""

        return JSONResponse(
            status_code=429,
            content={"detail": exc.detail, **err_meta(exc)},
            headers={"Retry-After": str(exc.retry_after_seconds)},
        )

    @app.exception_handler(ExecutionAuthorityUnavailable)
    async def _authority_unavailable(_: Any, exc: ExecutionAuthorityUnavailable) -> JSONResponse:
        """No authority may dispatch a borrowed pool: fail closed, no bypass."""

        return JSONResponse(status_code=503, content={"detail": exc.detail, **err_meta(exc)})

    @app.exception_handler(CacheOnlyMissError)
    async def _cache_only_miss(_: Request, exc: CacheOnlyMissError) -> JSONResponse:
        """Map cache_mode='cached' misses to RFC 9111 §5.2.1.7 HTTP 504."""

        return JSONResponse(
            status_code=504,
            content={
                "detail": str(exc),
                "code": "cache_only_miss",
                **err_meta(exc),
                "operation": exc.operation,
                "cache_mode": exc.cache_mode.value,
                "bypass_reason": exc.reason,
            },
        )

    # Module-level handler: a terminal Tavily out-of-Credits error is a 402;
    # every other ProviderOperationError re-raises into the standard 500 flow.
    app.add_exception_handler(ProviderOperationError, _provider_operation_error)


def _register_operation_routes(app: FastAPI) -> None:
    """Register the project-scoped ``/search`` and ``/fetch`` operations."""

    async def search(
        request: SearchRequest, http_request: Request
    ) -> SearchResponse | JSONResponse:
        """Search through the project's best available provider or all concurrently."""

        deadline = _request_deadline(http_request)
        try:
            async with asyncio.timeout(max(0.001, deadline - time.monotonic())):
                attribution, context, cache_policy = await _resolve_execution(
                    app, request, PermissionAction.SEARCH_EXECUTE
                )
                return await _search_route(
                    app,
                    request,
                    attribution=attribution,
                    context=context,
                    deadline=deadline,
                    cache_policy=cache_policy,
                )
        except TimeoutError as error:
            await suppress_capture_if_scrapecreators_eligible(_execution_repository(app), request)
            raise _deadline_expired(request) from error

    async def fetch(request: FetchRequest, http_request: Request) -> FetchResponse | JSONResponse:
        """Fetch a URL's content through the project's best available provider."""

        deadline = _request_deadline(http_request)
        try:
            async with asyncio.timeout(max(0.001, deadline - time.monotonic())):
                attribution, context, cache_policy = await _resolve_execution(
                    app, request, PermissionAction.FETCH_EXECUTE
                )
                return await _fetch_route(
                    app,
                    request,
                    attribution=attribution,
                    context=context,
                    deadline=deadline,
                    cache_policy=cache_policy,
                )
        except TimeoutError as error:
            await suppress_capture_if_scrapecreators_eligible(_execution_repository(app), request)
            raise _deadline_expired(request) from error

    app.post("/search", response_model=SearchResponse)(search)
    app.post("/fetch", response_model=FetchResponse)(fetch)


def _ready_json(
    status: str, info: BuildInfo, revision: str | None, *, status_code: int
) -> JSONResponse:
    """Serialize one ``/health/ready`` JSON response."""

    return JSONResponse(
        content={
            "status": status,
            "version": info.version,
            "git_sha": info.git_sha,
            "channel": info.channel,
            "alembic_revision": revision or "unversioned",
        },
        status_code=status_code,
    )


async def _health_ready_response(app: FastAPI) -> JSONResponse:
    """Check lifespan readiness and lightweight read-only Alembic revision off-thread."""

    info: BuildInfo | None = getattr(app.state, "build_info", None)
    if info is None:
        info = await asyncio.to_thread(load_build_info)
    repo = getattr(app.state, "repository", None)
    db_path = getattr(repo, "database_path", None) if repo is not None else None
    if not getattr(app.state, "ready", False) or db_path is None:
        return _ready_json("not_ready", info, None, status_code=503)
    head: str | None = getattr(app.state, "alembic_head", None)
    if head is None:
        head = await asyncio.to_thread(migration_head)
        app.state.alembic_head = head
    try:
        db_revision = await asyncio.to_thread(read_database_revision, db_path)
    except (DatabaseMigrationError, sqlite3.Error, OSError):
        return _ready_json("degraded", info, None, status_code=503)
    is_ready = db_revision == head
    return _ready_json(
        "ready" if is_ready else "degraded",
        info,
        db_revision,
        status_code=200 if is_ready else 503,
    )


def _register_monitoring_routes(app: FastAPI, routes: list[ProviderAdapter]) -> None:
    """Register the public health probe and the control-reader snapshots."""

    @app.get("/health")
    async def health() -> dict[str, str]:
        """Return a public liveness status without account or provider data."""

        return {"status": "ok"}

    @app.get("/health/ready")
    async def health_ready() -> JSONResponse:
        """Return public readiness, build identity, and verified Alembic revision."""

        return await _health_ready_response(app)

    @app.get("/stats", response_model=StatsResponse)
    async def stats(
        _principal: Annotated[UserPrincipal, Depends(require_control_reader)],
        limit: int = Query(default=DEFAULT_RECENT_LIMIT, ge=1),
    ) -> StatsResponse:
        """Return the read-only, local-observed monitoring snapshot."""
        return await collect_stats(
            app.state.repository,
            adapter_names=[adapter.name for adapter in routes],
            recent_limit=clamp_recent_limit(limit),
            limits=app.state.limits,
        )

    @app.get("/dashboard", response_model=DashboardResponse)
    async def dashboard(
        _principal: Annotated[UserPrincipal, Depends(require_control_reader)],
        limit: int = Query(default=DEFAULT_RECENT_LIMIT, ge=1),
    ) -> DashboardResponse:
        """Return the JSON snapshot the future React dashboard consumes."""
        snapshot = await collect_stats(
            app.state.repository,
            adapter_names=[adapter.name for adapter in routes],
            recent_limit=clamp_recent_limit(limit),
            limits=app.state.limits,
        )
        return DashboardResponse(
            notice=snapshot.notice,
            usage_totals=snapshot.usage_totals,
            recent_usage=snapshot.recent_usage,
            latest_quota=snapshot.latest_quota,
            latest_health=snapshot.latest_health,
            spend_totals=snapshot.spend_totals,
            provider_limits=[
                USDProviderLimits.model_validate(row)
                for row in await _provider_limits(app.state.limits)
            ],
            generated_at=datetime.now(UTC),
        )


@asynccontextmanager
async def _trace_route_errors(
    app: FastAPI, request: SearchRequest | FetchRequest
) -> AsyncGenerator[None, None]:
    try:
        yield
    except (ExecutionError, LimitDeniedError, LimitStoreUnavailable, ProviderOperationError) as e:
        await suppress_capture_if_scrapecreators_eligible(_execution_repository(app), request)
        _tp._annotate_root_error(None, e, request=request)
        raise


async def _search_route(
    app: FastAPI,
    request: SearchRequest,
    *,
    attribution: ExecutionAttribution,
    context: ProjectContext,
    deadline: float | None = None,
    cache_policy: EffectiveCachePolicy | None = None,
) -> SearchResponse | JSONResponse:
    """REST search body: the shared execution service with one mapping layer."""

    execution: ExecutionService | None = app.state.execution
    if execution is None:
        # A composition without the execution service cannot execute safely:
        # fail closed before any binding or provider read happens.
        await suppress_capture_if_scrapecreators_eligible(_execution_repository(app), request)
        e = ExecutionStorageUnavailable("execution is temporarily unavailable")
        _tp._annotate_root_error(None, e, request=request)
        return _err_resp(503, str(e), e, request)
    try:
        async with _trace_route_errors(app, request):
            response = await execution.search(
                request,
                attribution=attribution,
                context=context,
                deadline=deadline,
                cache_policy=cache_policy,
            )
            response = cap_search_response(
                response, request, ceiling=get_settings().search_max_chars_total
            )
            _rec_replay(app, request, response, context.project_id)
            return response
    except CacheOnlyMissError as error:
        await suppress_capture_if_scrapecreators_eligible(_execution_repository(app), request)
        _annotate_cache_miss_root(
            current_observability(), request, error, cache_hit_tier=error.tier.value
        )
        raise
    except ExecutionAllFailed as error:
        return _err_resp(500, error.detail, error, request, fallback="aggregated")
    except ExecutionRequestInvalid as error:
        return _err_resp(422, error.detail, error, request)
    except ExecutionNotPermitted as error:
        # Live authority was revoked after the boundary admitted the request.
        return _err_resp(403, "execution is not permitted", error)
    except ExecutionError as error:
        if isinstance(error, (ExecutionQueueSaturated, ExecutionQueueExpired)):
            raise
        return _err_resp(503, error.detail, error, request)
    except ProviderOperationError as exc:
        return _search_provider_error_response(exc)


async def _fetch_route(
    app: FastAPI,
    request: FetchRequest,
    *,
    attribution: ExecutionAttribution,
    context: ProjectContext,
    deadline: float | None = None,
    cache_policy: EffectiveCachePolicy | None = None,
) -> FetchResponse | JSONResponse:
    """REST fetch body: the shared execution service with one mapping layer."""

    execution: ExecutionService | None = app.state.execution
    if execution is None:
        e = ExecutionStorageUnavailable("execution is temporarily unavailable")
        _tp._annotate_root_error(None, e, request=request)
        return _err_resp(503, str(e), e, request)
    try:
        async with _trace_route_errors(app, request):
            response = await execution.fetch(
                request,
                attribution=attribution,
                context=context,
                deadline=deadline,
                cache_policy=cache_policy,
            )
            _rec_replay(app, request, response, context.project_id)
            return response
    except CacheOnlyMissError as error:
        await suppress_capture_if_scrapecreators_eligible(_execution_repository(app), request)
        _annotate_cache_miss_root(
            current_observability(), request, error, cache_hit_tier=error.tier.value
        )
        raise
    except ExecutionRequestInvalid as error:
        return _err_resp(422, error.detail, error, request)
    except ExecutionNotPermitted as error:
        # Live authority was revoked after the boundary admitted the request.
        return _err_resp(403, "execution is not permitted", error)
    except ExecutionError as error:
        if isinstance(error, (ExecutionQueueSaturated, ExecutionQueueExpired)):
            raise
        return _err_resp(503, error.detail, error, request)
    except ProviderOperationError as exc:
        return _fetch_provider_error_response(exc)


async def _compose_runtime_generation(
    app: FastAPI,
    repo: SQLiteRepository | None,
    *,
    routes: list[ProviderAdapter],
    owns_adapters: bool,
    adapter_source: Sequence[ProviderAdapter] | None,
    owns_client: bool,
    database: str | Path | None,
    stop_limits: asyncio.Event,
) -> None:
    """Build one runtime generation: provider configs, limit rails, execution, tracing.

    The compose step belongs to the lifespan: the provider configuration
    records materialize, the limit service seeds its catalog (no polling
    schedule starts), and the shared execution service (repository, encrypted
    credential slots, and limit rails) comes up before requests. Adapters are
    not built here: the execution service builds one per credential on first
    use and then restores its saved quota settings and recorded usage.
    """

    del adapter_source
    if isinstance(repo, SQLiteRepository):
        await initialize_provider_configs(repo)
        from polyweb.services.settlement import SettlementService

        try:
            await SettlementService(repo).recover_on_restart()
        except Exception:
            logger.warning(
                "failed to recover open dispatch settlements on API startup", exc_info=True
            )
    await _start_limits(app, repo, routes, stop_limits)
    # The execution service is the one path shared with MCP; it needs the
    # repository, the encrypted store (credential slots), and the limit rails,
    # so it starts after them and closes in teardown.
    if isinstance(repo, SQLiteRepository) and isinstance(
        app.state.secret_store, EncryptedDbSecretStore
    ):
        execution = ExecutionService(
            repository=repo,
            secret_store=app.state.secret_store,
            client=app.state._client if owns_client else None,
            limits=app.state.limits,
            # An injected-adapter app supplies its own OAuth client; never fall
            # back to a live one that would refresh against the real vendor.
            oauth_http_client=getattr(app.state, OAUTH_HTTP_CLIENT_STATE, None),
        )
        app.state.execution = execution
        app.state.cache = execution.cache_service
        execution.start()
    trace_database = _trace_database(repo, database)
    if trace_database is not None and not isinstance(repo, SQLiteRepository):
        # An injected-adapters composition can still point at a trace database;
        # adopt it (upgrade + validate) before the exporter starts writing. A
        # failure here is not fatal: the exporter reports a failed batch
        # instead of failing user requests.
        with suppress(Exception):
            await _prepare_trace_database(trace_database)
    app.state.observability = build_observability(get_settings(), database=trace_database)


async def _start_limits(
    app: FastAPI,
    repo: SQLiteRepository | None,
    routes: Sequence[ProviderAdapter],
    stop: asyncio.Event,
) -> None:
    """Seed the limit catalog and build this generation's limit and sync services.

    No polling task starts: usage syncs run on demand, after admitted
    executions and through the admin refresh, which polls the active vault
    credentials. A composition without a repository (injected adapters) has
    no limit store, so neither service is built.
    """

    if not isinstance(repo, SQLiteRepository):
        return
    from polyweb.services.provider_limits import ProviderLimitsService

    limits = ProviderLimitsService(repo.limits)
    await limits.initialize()
    app.state.limits = limits

    async def sync_system_credentials(provider: str, now: datetime) -> SyncResult | None:
        # The execution service starts after the limit rails, so the manual
        # refresh resolves it per call; without one there is nothing to poll.
        execution = getattr(app.state, "execution", None)
        if execution is None:
            return None
        result: SyncResult = await execution.sync_system_limits(provider, now)
        return result

    @asynccontextmanager
    async def _noop_slot() -> AsyncGenerator[None, None]:
        yield

    def _acquire_sync_slot(provider: str) -> Any:
        execution = getattr(app.state, "execution", None)
        if execution is None:
            return _noop_slot()
        return execution.provider_concurrency_slot(provider)

    app.state.limits_sync = LimitSyncService(
        repo.limits,
        limits,
        lambda: routes,
        credential_sync=sync_system_credentials,
        acquire_slot=_acquire_sync_slot,
    )
    purger = RateAttemptPurgeService(repo.limits)
    app.state._limits_task = asyncio.create_task(
        purger.run(stop), name="polyweb-rate-attempt-purge"
    )


async def _stop_limits(app: FastAPI, stop: asyncio.Event) -> None:
    """Stop the rate-attempt purge task and limit services before repository/adapters close."""

    stop.set()
    task = getattr(app.state, "_limits_task", None)
    if task is not None:
        task.cancel()
        with suppress(Exception, asyncio.CancelledError):
            await task
    app.state._limits_task = None
    app.state.limits = None
    app.state.limits_sync = None


async def _provider_limits(limits: Any) -> list[Any]:
    """Read every provider card payload best effort; a failure yields none."""

    if limits is None:
        return []
    try:
        cards = await limits.dashboard_views()
    except Exception:
        return []
    return list(cards)


async def _prepare_trace_database(trace_database: Path) -> None:
    """Upgrade the trace database, logging the reset instructions when it is refused."""

    try:
        await asyncio.to_thread(
            upgrade_database, trace_database, auto_upgrade=db_auto_upgrade_enabled()
        )
    except DatabaseResetRequired as error:
        logger.warning("trace database refused: %s", error)
        raise


def _trace_database(repo: SQLiteRepository | None, database: str | Path | None) -> Path | None:
    """Return the database that owns this app's traces, else ``None``.

    An open repository is authoritative (the real server, and any injected
    per-test database). Otherwise an explicitly supplied ``database`` is used;
    with neither, tracing stays a no-op — an injected-adapters composition must
    not silently write into a developer's default database.
    """

    if isinstance(repo, SQLiteRepository):
        return repo.database_path
    if database is None:
        return None
    return resolve_database_path(database)


_DEADLINE_HEADER = "x-polyweb-deadline-ms"


def _err_resp(
    status: int, detail: str, err: BaseException, req: Any = None, fallback: str | None = None
) -> JSONResponse:
    provs = req.routing.providers if req is not None else ()
    meta = err_meta(err, prov=provs[0] if len(provs) == 1 else fallback)
    return JSONResponse(status_code=status, content={"detail": detail, **meta})


def _deadline_expired(request: SearchRequest | FetchRequest | None = None) -> ExecutionQueueExpired:
    """Return the retriable REST refusal for an elapsed logical deadline."""

    phase = "during the provider call" if _tp._started() else "before dispatch"
    exc = ExecutionQueueExpired(f"the execution request deadline expired {phase}")
    if request is not None:
        _tp._annotate_root_error(None, exc, request=request)
    return exc


def _request_deadline(request: Request) -> float:
    """Translate the ingress instant and forwarded deadline to monotonic time.

    The server's configured logical request timeout is the outer bound and it
    starts at arrival, before authentication and body processing. A client
    deadline can only shorten it. An absent, malformed, non-positive, or
    oversized header therefore falls back to the server bound instead of
    extending the request or raising ``OverflowError``. A deadline already in
    the past maps to "now", so queued work expires before any provider attempt.
    """

    settings = get_settings()
    server_ms = max(1, int(settings.execution_request_timeout_seconds * 1000))
    ingress = getattr(request.state, INGRESS_MONOTONIC_STATE_KEY, None)
    elapsed_ms = (
        0 if not isinstance(ingress, (int, float)) else int((time.monotonic() - ingress) * 1000)
    )
    remaining_ms = max(0, server_ms - elapsed_ms)
    raw = request.headers.get(_DEADLINE_HEADER)
    if raw is not None and len(raw) <= 32:
        try:
            deadline_ms = int(raw)
        except (TypeError, ValueError):
            deadline_ms = 0
        if deadline_ms > 0:
            remaining_ms = min(remaining_ms, deadline_ms - int(time.time() * 1000))
    return time.monotonic() + max(0.0, remaining_ms / 1000.0)


def _execution_scope_http_error(error: ExecutionScopeError) -> HTTPException:
    """Map one scope failure onto its generic REST status without the reason."""

    if isinstance(error, ExecutionUnauthenticated):
        return HTTPException(
            status_code=401,
            detail="not authenticated",
            headers={"WWW-Authenticate": "Bearer"},
        )
    if isinstance(error, ExecutionStorageUnavailable):
        return HTTPException(status_code=503, detail="execution is temporarily unavailable")
    if isinstance(error, ExecutionProjectRequired):
        return HTTPException(status_code=422, detail="project_id is required")
    if isinstance(error, ExecutionProjectArchived):
        return HTTPException(status_code=409, detail="project is archived")
    if isinstance(error, ExecutionForbidden):
        return HTTPException(status_code=403, detail="execution is not permitted")
    return HTTPException(status_code=404, detail="project is unavailable")


def _rec_replay(
    app: FastAPI, req: SearchRequest | FetchRequest, resp: SearchResponse | FetchResponse, pid: Any
) -> None:
    if (st := getattr(app.state, "result_replay", None)) is not None:
        tid = current_observability().current_trace_id()
        st.record_eligible(req, resp, pid, capture=_payload_capture_allowed(), fallback_id=tid)


async def _resolve_execution(
    app: FastAPI, request: SearchRequest | FetchRequest, action: PermissionAction
) -> tuple[ExecutionAttribution, ProjectContext, EffectiveCachePolicy]:
    """Resolve the request's execution scope and bind its trusted telemetry.

    This is the first step of every provider-executing route — before route
    planning, admission, or provider I/O — so a rejected request leaves no
    usage rows and no attributed trace spans. A human session executes through
    its live project membership; a project API key executes only in its own
    project with its own scopes. The project trace policy is resolved here too,
    once, so every span of the request carries the same immutable capture and
    sampling decision. The resolved context (with the guard-verified
    principal) flows to the execution service, which re-authorizes it against
    live state before any credential is resolved.
    """

    verified = current_verified_principal()
    principal = human_principal(verified) if isinstance(verified, UserPrincipal) else verified
    repository = _execution_repository(app)
    try:
        boundary = await resolve_execution_boundary(
            repository,
            principal,
            project_id=request.project_id,
            action=action,
        )
    except ExecutionScopeError as error:
        raise _execution_scope_http_error(error) from error
    attribution = execution_attribution(boundary.context)
    bind_execution_attribution(attribution)
    bind_trace_capture(
        _ZDR_POLICY if _tp._request_disables_content_capture(request) else boundary.trace_policy
    )
    return attribution, boundary.context, boundary.cache_policy


def _provider_operation_error(request: Request, exc: Exception) -> Response:
    """Transport one :class:`ProviderOperationError` through its REST contract.

    A terminal provider out-of-credits error (e.g. Tavily, Firecrawl) is an HTTP
    402, and a normalized upstream rate error is a 429 carrying its parsed
    Retry-After delay. Every other provider error re-raises into the standard
    500 flow.
    """

    del request
    if isinstance(exc, ProviderOperationError):
        rate = _provider_rate_response(exc)
        if rate is not None:
            return rate
    return _provider_operation_error_response(exc)


def _provider_operation_error_response(exc: Exception) -> JSONResponse:
    """Return the response for one :class:`ProviderOperationError`.

    A terminal provider out-of-credits error (e.g. Tavily, Firecrawl) is an HTTP 402
    with the safe message and named provider. Every other error re-raises, so
    FastAPI's standard 500 flow stays untouched for all providers.
    """

    terminal = _terminal_out_of_credits(exc)
    if terminal is not None:
        return JSONResponse(
            status_code=402,
            content={"detail": terminal.error.message, **err_meta(terminal)},
        )
    if _parallel_insufficient_balance(exc):
        return _parallel_balance_response(exc)
    if (
        isinstance(exc, ProviderOperationError)
        and exc.error.provider == "scrapecreators"
        and exc.error.status_code == 402
    ):
        return _structured_provider_error_response(exc, status_code=402)
    raise exc


def _parallel_insufficient_balance(exc: Exception) -> bool:
    """Return whether one failure is Parallel's 402 (a soft signal, not a terminal lockout).

    It stays out of the terminal out-of-credits rule so a fused search keeps the other
    providers' results; a single-provider call answers 402 instead of a bare 500.
    """

    return (
        isinstance(exc, ProviderOperationError)
        and exc.error.provider == "parallel"
        and exc.error.status_code == 402
    )


def _parallel_balance_response(exc: Exception) -> JSONResponse:
    """Answer Parallel's insufficient balance as a structured 402 that names Parallel."""

    return JSONResponse(
        status_code=402,
        content={"detail": PARALLEL_INSUFFICIENT_BALANCE, **err_meta(exc)},
    )


def _common_provider_error_response(exc: ProviderOperationError) -> JSONResponse | None:
    """Return the shared 402/429 REST response for a provider error, else ``None``.

    Parallel's insufficient balance answers 402 on search and fetch alike.
    """

    terminal = _terminal_out_of_credits(exc)
    if terminal is not None:
        return JSONResponse(
            status_code=402,
            content={"detail": terminal.error.message, **err_meta(terminal)},
        )
    if _parallel_insufficient_balance(exc):
        return _parallel_balance_response(exc)
    if exc.error.provider == "scrapecreators" and exc.error.status_code == 402:
        return _structured_provider_error_response(exc, status_code=402)
    return _provider_rate_response(exc)


def _structured_provider_error_response(
    exc: ProviderOperationError, *, status_code: int
) -> JSONResponse:
    """Serialize one provider failure with its structured REST diagnostics."""

    return JSONResponse(
        status_code=status_code,
        content={
            "detail": exc.error.message,
            "provider": exc.error.provider,
            "code": exc.error.code,
            "status_code": exc.error.status_code,
            **err_meta(exc, ra=_provider_retry_after_seconds(exc)),
        },
    )


def _search_provider_error_status(exc: ProviderOperationError) -> int:
    """Map a non-402/429 search provider error onto its REST HTTP status.

    Invalid caller options (``bad_request`` or upstream 400/422) map to 422 so
    caller input failures stay distinct from upstream failures. Upstream
    unavailability (HTTP 503 or open circuit) maps to 503, upstream timeouts
    (HTTP 408/504 or ``timeout_error``) map to 504, and all other upstream
    provider failures map to 502 Bad Gateway.
    """

    error = exc.error
    if error.code == "bad_request" or error.status_code in (400, 422):
        return 422
    if error.status_code == 503 or error.code == "circuit_open":
        return 503
    if error.status_code in (408, 504) or error.code == "timeout_error":
        return 504
    return 502


def _search_provider_error_response(exc: ProviderOperationError) -> JSONResponse:
    """Return the structured HTTP response for a search ProviderOperationError."""

    common = _common_provider_error_response(exc)
    if common is not None:
        return common
    return _structured_provider_error_response(exc, status_code=_search_provider_error_status(exc))


def _fetch_provider_error_response(exc: ProviderOperationError) -> JSONResponse:
    """Return the structured HTTP response for a fetch ProviderOperationError.

    Terminal out-of-credits errors map to HTTP 402 with detail and provider name.
    Upstream rate limits map to HTTP 429. ScrapeCreators shares Search's exact
    422/503/504/502 status mapping; all other upstream provider rejections
    (target site blocked, bot_blocked, fetch_failed, upstream 403/500) map to
    HTTP 502 Bad Gateway with structured diagnostics.
    """

    common = _common_provider_error_response(exc)
    if common is not None:
        return common
    status_code = (
        _search_provider_error_status(exc) if exc.error.provider == "scrapecreators" else 502
    )
    return _structured_provider_error_response(exc, status_code=status_code)


def _provider_rate_response(exc: ProviderOperationError) -> JSONResponse | None:
    """Project one normalized upstream rate error into a safe HTTP 429.

    The delay comes only from the adapter's parsed numeric Retry-After detail;
    an absent or malformed value keeps the response retriable without inventing
    a delay. Terminal ``quota_exhausted`` 429s suppress ``Retry-After`` so
    callers do not treat an exhausted allowance as a short retryable throttle.
    Provider message content is not reflected beyond the normalized error
    object already used for local denials.
    """

    if exc.error.status_code != 429 and exc.error.code != "rate_limited":
        return None
    retry_after = (
        None if exc.error.code == "quota_exhausted" else _provider_retry_after_seconds(exc)
    )
    headers = None if retry_after is None else {"Retry-After": str(retry_after)}
    return JSONResponse(
        status_code=429,
        content={
            "detail": exc.error.message,
            "provider": exc.error.provider,
            "code": exc.error.code,
            "status_code": 429,
            **err_meta(exc, ra=retry_after),
        },
        headers=headers,
    )


def _provider_retry_after_seconds(exc: ProviderOperationError) -> int | None:
    """Return a positive whole-second upstream Retry-After delay, else ``None``."""

    details = exc.error.details if isinstance(exc.error.details, dict) else {}
    raw = details.get("retry_after_seconds")
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    value = int(raw)
    return value if value >= 1 else None


def main(argv: Sequence[str] | None = None) -> None:
    """Serve the API with uvicorn (Swagger at /docs).

    The default store encrypts provider and OAuth secrets in local SQLite.
    Injected stores remain available for offline tests.

    The bind address is loopback by default for local development; containers
    override it with ``--host 0.0.0.0`` (or ``POLYWEB_API_HOST``). The port
    comes from ``POLYWEB_API_PORT`` or from an explicit ``--port`` value, and
    no numeric fallback exists, so a missing port stops the launch.
    """
    import argparse

    import uvicorn

    parser = argparse.ArgumentParser(description="Polyweb REST API")
    parser.add_argument(
        "--host",
        default=None,
        help="HTTP host override (env: POLYWEB_API_HOST)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="HTTP port override (env: POLYWEB_API_PORT)",
    )
    args = parser.parse_args(argv)

    settings = get_settings()
    overrides: dict[str, Any] = {}
    if args.host:
        overrides["api_host"] = args.host
    if args.port is not None:
        overrides["api_port"] = args.port
    effective = settings.model_copy(update=overrides) if overrides else settings
    exit_if_database_reset_required(resolve_database_path(None))

    uvicorn.run(
        create_app(),
        host=effective.api_host,
        port=require_transport_port(effective, transport="api"),
        timeout_keep_alive=30,
        access_log=effective.log_level.upper() in ("DEBUG", "INFO"),
    )


if __name__ == "__main__":
    main()
