"""Composition root of the MCP server: the shared contracts over MCP surfaces.

Exposes the two provider-neutral tools (``search``,
``fetch``) over MCP (streamable HTTP or stdio). Every tool call resolves its
verified project scope first and then runs the one transport-independent
execution path (bindings, strict caps, telemetry) through
:class:`polyweb.services.execution.ExecutionService`, mirroring the REST
path exactly. Telemetry writes (usage and health observations) go through
:mod:`polyweb.services.monitoring`, so the tool reads the same project
attribution the REST transport stamps.
"""

import asyncio
import inspect
import json
import logging
import sys
import time
import weakref
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping, Sequence
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Any, Literal, TypedDict, cast

import httpx
from mcp.server.fastmcp import Context, FastMCP
from mcp.server.fastmcp.utilities.func_metadata import FuncMetadata
from pydantic import SecretStr, ValidationError

from polyweb.adapters.base import ProviderAdapter
from polyweb.adapters.registry import (
    _ADAPTERS as _ADAPTERS,
)
from polyweb.adapters.registry import (
    adapter_factory as adapter_factory,
)
from polyweb.adapters.registry import (
    close_adapters,
)
from polyweb.configuration.config import Settings, get_settings
from polyweb.configuration.version import current_package_version
from polyweb.infrastructure.encrypted_store import (
    EncryptedDbSecretStore,
    load_secret_codec,
)
from polyweb.infrastructure.http import create_async_client
from polyweb.infrastructure.observability import (
    DEFAULT_FLUSH_TIMEOUT_MILLIS,
    NO_OP_OBSERVABILITY,
    ObservabilityRuntime,
    SpanKindName,
    _payload_capture_allowed,
    bind_execution_attribution,
    bind_trace_capture,
    build_observability,
    suppress_payload_capture,
    use_observability,
)
from polyweb.infrastructure.observability_asgi import flush_traces
from polyweb.infrastructure.resilience import ProviderOperationError
from polyweb.infrastructure.runtime_gc import freeze_startup_gc
from polyweb.infrastructure.schema_compact import compact_json_schema
from polyweb.infrastructure.secrets import AsyncSecretStore, ProviderName
from polyweb.infrastructure.trace_payloads import (
    _annotate_cache_miss_root,
    _annotate_root,
    _annotate_root_error,
    _request_attributes,
    _request_could_route_to_scrapecreators,
    _request_disables_content_capture,
    _request_targets_scrapecreators,
)
from polyweb.mcp import tool_errors as te
from polyweb.mcp.auth import (
    MCP_AUTH_ERROR,
    McpAuthenticationError,
    resolve_tool_principal,
    run_http_server,
    run_stdio_server,
    tool_credential,
)
from polyweb.mcp.tool_errors import deadline_expired_error, tool_error, unavailable_error
from polyweb.models import result_replay as rr_m
from polyweb.models.cache import EffectiveCachePolicy
from polyweb.models.contracts import (
    FetchRequest,
    FetchResponse,
    SearchRequest,
    SearchResponse,
    UsageOperation,
)
from polyweb.models.observability import (
    TRACE_SCHEMA_VERSION,
    ExecutionAttribution,
    TraceAttribute,
    TraceRootSpan,
)
from polyweb.models.projects import PermissionAction, ProjectContext, ProjectTracePolicy
from polyweb.models.provider_limits import LimitDeniedError
from polyweb.persistence.database_migrations import exit_if_database_reset_required
from polyweb.persistence.storage import SQLiteRepository
from polyweb.persistence.trace_policy import METADATA_ONLY_POLICY as _ZDR
from polyweb.services import provider_options_catalog as po_catalog
from polyweb.services import provider_options_hints as po_hints
from polyweb.services import result_replay as rr_s
from polyweb.services.api_keys import DEFAULT_USE_RECORDER
from polyweb.services.cache_runtime import CacheOnlyMissError
from polyweb.services.execution import (
    ExecutionError,
    ExecutionService,
)
from polyweb.services.execution_forward import (
    ExecutionForwarder,
    ExecutionForwardError,
    deadline_from_timeout,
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
from polyweb.services.monitoring import clear_quota_poll_cache, resolve_database_path
from polyweb.services.provider_limits import ProviderLimitsService
from polyweb.services.provider_runtime import (
    clear_config_cache,
    effective_provider_config,
    initialize_provider_configs,
    suppress_capture_if_scrapecreators_eligible,
)
from polyweb.services.rate_attempt_purge import RateAttemptPurgeService
from polyweb.services.scrapecreators_routing import scrapecreators_mcp_timeout_seconds
from polyweb.services.search_size_caps import cap_search_response
from polyweb.services.users import AuthService

# Canonical definitions live in :mod:`polyweb.adapters.registry`; the names
# above are re-exported here so ``polyweb.mcp.server.*`` lookup and patch
# paths (e.g. ``build_adapters``/``close_adapters`` in lifecycle tests) keep
# working. ``adapter_factory`` is consumed by ``routers/control.py``.

logger = logging.getLogger(__name__)


class _ServerState(TypedDict):
    """Tool-visible shared cells: the active repository and owned generation."""

    repository: SQLiteRepository | None
    client: httpx.AsyncClient | None
    routes: list[ProviderAdapter] | None
    secret_store: AsyncSecretStore | None
    limits: "ProviderLimitsService | None"
    limits_sync: "LimitSyncService | None"
    limits_task: "asyncio.Task[None] | None"
    limits_stop: asyncio.Event | None
    execution: "ExecutionService | None"
    forwarder: "ExecutionForwarder | None"
    result_replay: "rr_s.ResultReplayStore | None"
    observability: ObservabilityRuntime


type _RetiringGeneration = tuple[
    httpx.AsyncClient | None,
    list[ProviderAdapter] | None,
    SQLiteRepository | None,
    "ExecutionService | None",
    ObservabilityRuntime,
    asyncio.Event | None,
    "asyncio.Task[None] | None",
]


async def _start_limits_generation(state: _ServerState, routes: Sequence[ProviderAdapter]) -> None:
    """Seed the limit catalog and build this generation's limit and sync services.

    No polling task starts; the services are per generation, never per MCP
    session. A server without a repository has no limit store, so nothing is
    built.
    """

    repository = state["repository"]
    if not isinstance(repository, SQLiteRepository):
        return
    limits = ProviderLimitsService(repository.limits)
    await limits.initialize()
    stop = asyncio.Event()

    @asynccontextmanager
    async def _noop_slot() -> AsyncGenerator[None, None]:
        yield

    def _acquire_sync_slot(provider: str) -> Any:
        execution = state["execution"]
        if execution is None:
            return _noop_slot()
        return execution.provider_concurrency_slot(provider)

    sync = LimitSyncService(
        repository.limits,
        limits,
        lambda: state["routes"] or [],
        acquire_slot=_acquire_sync_slot,
    )
    purger = RateAttemptPurgeService(repository.limits)
    state["limits"] = limits
    state["limits_sync"] = sync
    state["limits_stop"] = stop
    state["limits_task"] = asyncio.create_task(purger.run(stop), name="polyweb-rate-attempt-purge")


async def _start_injected_limits(state: _ServerState, routes: Sequence[ProviderAdapter]) -> None:
    """Start the limit service of an injected composition, mirroring REST.

    ``create_app`` with injected adapters and a repository seeds the catalog
    and builds the limit and on-demand sync services in its lifespan, with no
    polling task; an injected MCP server does the same on its first session
    enter and hands the limit service to its execution service. Without a
    repository there is no limit store, so nothing starts.
    """

    # Same order as the REST lifespan and the owned MCP generation: start the
    # limit service, then hand it to the execution service. No quota state is
    # restored here; the execution service restores saved quota settings and
    # recorded usage once per adapter it builds (ExecutionService._lease_adapter).
    await _start_limits_generation(state, routes)
    # Every execution attempt takes the rails, so an eager (injected) or a
    # freshly built (owned) execution service adopts the started rails.
    if state["execution"] is None:
        repository, store = state["repository"], state["secret_store"]
        if isinstance(repository, SQLiteRepository) and isinstance(store, EncryptedDbSecretStore):
            state["execution"] = ExecutionService(
                repository=repository, secret_store=store, limits=state["limits"]
            )
    elif state["execution"] is not None:
        state["execution"].set_limits(state["limits"])


def _take_limit_cells(
    state: _ServerState,
) -> tuple[asyncio.Event | None, "asyncio.Task[None] | None"]:
    """Detach the limit cells: return the stop event and task, set all to None."""

    stop = state["limits_stop"]
    task = state["limits_task"]
    state["limits"] = None
    state["limits_sync"] = None
    state["limits_task"] = None
    state["limits_stop"] = None
    return stop, task


async def _stop_limits_task(stop: asyncio.Event | None, task: "asyncio.Task[None] | None") -> None:
    """Signal the limit stop event and cancel/await the generation's rate-attempt purge task."""

    if stop is not None:
        stop.set()
    if task is not None:
        task.cancel()
        with suppress(Exception, asyncio.CancelledError):
            await task


async def _stop_limits_generation(state: _ServerState) -> None:
    """Stop this generation's limit services before the repository and adapters close."""

    stop, task = _take_limit_cells(state)
    await _stop_limits_task(stop, task)


def _trace_database(
    repository: SQLiteRepository | None, database: str | Path | None
) -> Path | None:
    """Return the database that owns this server's traces, else ``None``.

    An open repository is authoritative. Otherwise an explicitly supplied
    database is used; with neither, tracing stays a no-op instead of silently
    writing into a developer's default database.
    """

    if isinstance(repository, SQLiteRepository):
        return repository.database_path
    if database is None:
        return None
    return resolve_database_path(database)


def _mcp_root_attributes(request: SearchRequest | FetchRequest) -> dict[str, object]:
    """Root attributes for one MCP tool call.

    The verified project and API key identity are stamped by the bound
    execution attribution. The schema version and operation are still present
    when a provider call fails.
    """

    attributes: dict[str, object] = {TraceAttribute.SCHEMA_VERSION: TRACE_SCHEMA_VERSION}
    attributes.update(_request_attributes(request))
    return attributes


def _annotate_tool_error(
    observability: ObservabilityRuntime,
    request: SearchRequest | FetchRequest | None,
    error: BaseException,
) -> None:
    """Annotate the MCP root span on failure (adding input and cache tier on cache-only misses)."""

    if request is not None:
        if isinstance(error, CacheOnlyMissError):
            _annotate_cache_miss_root(
                observability, request, error, cache_hit_tier=error.tier.value
            )
            return
        if isinstance(error, ExecutionForwardError) and error.category == "cache_only_miss":
            _annotate_cache_miss_root(
                observability, request, error, cache_hit_tier=error.cache_hit_tier or "miss"
            )
            return
    _annotate_root_error(observability, error, request=request)


@asynccontextmanager
async def _tool_root(
    observability: ObservabilityRuntime,
    name: str,
    attributes: Mapping[str, object],
    *,
    attribution: ExecutionAttribution,
    trace_policy: ProjectTracePolicy,
    request: SearchRequest | FetchRequest | None = None,
    repository: SQLiteRepository | None = None,
) -> AsyncGenerator[None, None]:
    """Open one SERVER root around a tool body.

    The runtime is bound for the call, and the verified execution attribution
    and the project trace policy resolved at the boundary are bound before the
    root span starts, so the attribution processor stamps ownership and the
    immutable capture/sampling decision on the root and every child. A failure
    annotates the root before it propagates, and one bounded flush runs after
    the root closes — the same contract the API trace middleware applies to a
    traced request.
    """

    with use_observability(observability):
        bind_execution_attribution(attribution)
        no_capture = request is not None and _request_disables_content_capture(request)
        bind_trace_capture(_ZDR if no_capture else trace_policy)
        try:
            with observability.span(name, kind=SpanKindName.SERVER, attributes=attributes):
                try:
                    yield
                except BaseException as error:
                    if getattr(error, "metadata_only", False):
                        suppress_payload_capture()
                    if request is not None:
                        await suppress_capture_if_scrapecreators_eligible(repository, request)
                    _annotate_tool_error(observability, request, error)
                    raise
        finally:
            await flush_traces(observability)


def _execution_tool_error(error: ExecutionScopeError) -> Exception:
    """Map one scope failure onto a generic tool error without its reason."""

    if isinstance(error, ExecutionUnauthenticated):
        return McpAuthenticationError(MCP_AUTH_ERROR)
    if isinstance(error, ExecutionStorageUnavailable):
        logger.error("MCP execution storage unavailable: %s", type(error).__name__)
        return RuntimeError("execution is temporarily unavailable")
    if isinstance(error, ExecutionProjectRequired):
        return RuntimeError("project_id is required")
    if isinstance(error, ExecutionProjectArchived):
        return RuntimeError("project is archived")
    if isinstance(error, ExecutionForbidden):
        return RuntimeError("execution is not permitted")
    return RuntimeError("project is unavailable")


def _encrypted_store(repository: SQLiteRepository) -> EncryptedDbSecretStore:
    """Build the local encrypted store used by OAuth balance polling."""

    return EncryptedDbSecretStore(
        repository,
        load_secret_codec(get_settings()),
    )


def _hosts_standalone_execution(settings: Settings, database: str | Path | None) -> bool:
    """Whether an owned generation hosts the execution authority in process.

    A configured authority URL always forwards. Without one, only an explicit
    standalone deployment or an explicitly supplied database hosts locally.
    """

    if settings.execution_authority_url is not None:
        return False
    return settings.execution_mcp_standalone or database is not None


async def _open_generation(
    state: _ServerState,
    client: httpx.AsyncClient,
    *,
    database: str | Path | None,
    owns_repository: bool,
) -> None:
    """Open the repository, limit services, execution and trace runtime into ``state``."""

    if owns_repository:
        state["repository"] = await SQLiteRepository.open(resolve_database_path(database))
    repository = state["repository"]
    if isinstance(repository, SQLiteRepository):
        state["secret_store"] = _encrypted_store(repository)
        await initialize_provider_configs(repository)
    store = state["secret_store"]
    await _start_limits_generation(state, [])
    settings = get_settings()
    if (
        isinstance(repository, SQLiteRepository)
        and isinstance(store, EncryptedDbSecretStore)
        and _hosts_standalone_execution(settings, database)
    ):
        from polyweb.services.settlement import SettlementService

        try:
            await SettlementService(repository).recover_on_restart()
        except Exception:
            logger.warning(
                "failed to recover open dispatch settlements on standalone MCP startup",
                exc_info=True,
            )
        state["execution"] = ExecutionService(
            repository=repository,
            secret_store=store,
            client=client,
            limits=state["limits"],
        )
    # The trace runtime belongs to this generation, so it is built only after
    # the repository that owns the trace table is open and migrated.
    state["observability"] = build_observability(
        settings, database=_trace_database(state["repository"], database)
    )


async def _discard_failed_generation(
    state: _ServerState,
    client: httpx.AsyncClient,
    owned_routes: list[ProviderAdapter],
    *,
    owns_repository: bool,
) -> None:
    """Release everything a failed build opened, so no partial generation leaks.

    A failed enter never increments: the execution and limit services stop,
    the freshly built client and adapters close, and a repository this build
    opened is closed so the next enter opens a fresh one. A borrowed
    repository stays open for its owner.
    """

    execution = state["execution"]
    state["execution"] = None
    if execution is not None:
        await execution.aclose()
    await _stop_limits_generation(state)
    await close_adapters(owned_routes, client)
    owned_repo = state["repository"] if owns_repository else None
    if isinstance(owned_repo, SQLiteRepository):
        state["repository"] = None
        state["secret_store"] = None
        clear_config_cache(owned_repo)
        await owned_repo.close()


async def _build_generation(
    state: _ServerState,
    *,
    database: str | Path | None,
    owns_repository: bool,
) -> None:
    """Create one owned generation (client, adapters, repository) and publish it.

    Adapters resolve their keys from the encrypted vault via the shared
    runtime seam; providers without a vault key are skipped (Keenable's and
    Tavily's keyless public tiers excepted). The generation also owns the
    execution service, so its per-credential adapters close with it.
    """

    client = create_async_client()
    owned_routes: list[ProviderAdapter] = []
    try:
        await _open_generation(state, client, database=database, owns_repository=owns_repository)
    except BaseException:
        await _discard_failed_generation(
            state, client, owned_routes, owns_repository=owns_repository
        )
        raise
    state["client"] = client
    state["routes"] = owned_routes


async def _close_traces(state: _ServerState) -> None:
    """Flush and close the generation's trace runtime.

    The flush and the shutdown both complete before the caller closes the
    repository that owns the ``trace_spans`` table, so no batch is lost and no
    exporter writes into a closed database.
    """

    runtime = state["observability"]
    state["observability"] = NO_OP_OBSERVABILITY
    if runtime is NO_OP_OBSERVABILITY:
        return
    await asyncio.to_thread(runtime.force_flush, DEFAULT_FLUSH_TIMEOUT_MILLIS)
    await asyncio.to_thread(runtime.shutdown)


async def _close_injected(state: _ServerState) -> None:
    await _close_traces(state)
    if (replay := state.get("result_replay")) is not None:
        replay.clear()
    if (execution := state["execution"]) is not None:
        state["execution"] = None
        await execution.aclose()


#: Trace closers of injected compositions, keyed by their server. An injected
#: runtime lives as long as its owner's repository, so only the owner closes it.
_INJECTED_TRACE_CLOSERS: weakref.WeakKeyDictionary[FastMCP, Callable[[], Awaitable[None]]] = (
    weakref.WeakKeyDictionary()
)


async def shutdown_injected_observability(server: FastMCP) -> None:
    """Flush and shut down an injected composition's trace runtime.

    This is the embedder/test teardown seam for injected compositions
    (``create_server`` called with adapters and a caller-owned repository).
    Such a server builds one trace runtime that each session exit only
    flushes, because the caller owns the repository; the caller invokes this
    once, after its last session and before closing that repository, to stop
    the span exporter. A server that owns its generations closes its runtime
    itself, so this is a no-op for it; repeated calls are no-ops too.
    """

    closer = _INJECTED_TRACE_CLOSERS.pop(server, None)
    if closer is not None:
        await closer()


def _take_generation(state: _ServerState, *, owns_repository: bool) -> _RetiringGeneration:
    """Synchronously detach every owned generation cell from ``state``."""
    stop, task = _take_limit_cells(state)
    repo = state["repository"] if owns_repository else None
    detached: _RetiringGeneration = (
        state["client"],
        state["routes"],
        repo,
        state["execution"],
        state["observability"],
        stop,
        task,
    )
    state["client"] = state["routes"] = state["secret_store"] = state["execution"] = None
    state["observability"] = NO_OP_OBSERVABILITY
    if owns_repository:
        state["repository"] = None
    return detached


async def _detach_generation(
    state: _ServerState, *, owns_repository: bool, detached: _RetiringGeneration | None = None
) -> None:
    """Detach the active generation from the state cells, then close it."""

    client, owned_routes, owned_repo, execution, runtime, limit_stop, limit_task = (
        detached
        if detached is not None
        else _take_generation(state, owns_repository=owns_repository)
    )
    await _stop_limits_task(limit_stop, limit_task)
    if runtime is not NO_OP_OBSERVABILITY:
        await asyncio.to_thread(runtime.force_flush, DEFAULT_FLUSH_TIMEOUT_MILLIS)
        await asyncio.to_thread(runtime.shutdown)
    if execution is not None:
        await execution.aclose()
    # Queued API key bookkeeping finishes before any repository can close.
    await DEFAULT_USE_RECORDER.drain()
    if owned_repo is not None:
        clear_quota_poll_cache(owned_repo, owned_routes or [])
        clear_config_cache(owned_repo)
        await owned_repo.close()
    await close_adapters(owned_routes or [], client)


def _monotonic_deadline(deadline_ms: int | None) -> float | None:
    """Convert an epoch-millisecond deadline to a monotonic one, keeping a 1 ms floor."""

    if deadline_ms is None:
        return None
    remaining = max(0.001, (deadline_ms - int(time.time() * 1000)) / 1000.0)
    return time.monotonic() + remaining


async def _tool_timeout_seconds(
    request: SearchRequest | FetchRequest,
    operation: Literal["search", "fetch"],
    *,
    repository: SQLiteRepository | None = None,
) -> float:
    """Resolve the outer MCP timeout for ``request`` without extending caller overrides."""

    settings = get_settings()
    sc_enabled = False
    if (
        repository is not None
        and not _request_targets_scrapecreators(request)
        and _request_could_route_to_scrapecreators(request)
    ):
        with suppress(Exception):
            cfg = await effective_provider_config(repository, ProviderName.SCRAPECREATORS)
            sc_enabled = cfg.allows(UsageOperation(operation))
    return scrapecreators_mcp_timeout_seconds(request, settings, scrapecreators_enabled=sc_enabled)


async def _forward_call(
    forwarder: ExecutionForwarder,
    request: SearchRequest | FetchRequest,
    *,
    operation: Literal["search", "fetch"],
    credential: SecretStr | None,
    context: ProjectContext,
    observability: ObservabilityRuntime,
    deadline_ms: int | None,
) -> SearchResponse | FetchResponse:
    """Send one call to the API-hosted authority with the caller's own credential."""

    if credential is None:
        raise McpAuthenticationError(MCP_AUTH_ERROR)
    if deadline_ms is None:
        deadline_ms = deadline_from_timeout(
            scrapecreators_mcp_timeout_seconds(request, get_settings())
        )
    forwarded: dict[str, Any] = {
        "credential": credential,
        "project_id": context.project_id,
        "trace_id": observability.current_trace_id(),
        "parent_span_id": observability.current_span_id(),
        "deadline_ms": deadline_ms,
    }
    if operation == "search":
        return await forwarder.search(cast(SearchRequest, request), **forwarded)
    return await forwarder.fetch(cast(FetchRequest, request), **forwarded)


async def _local_call(
    execution: ExecutionService,
    request: SearchRequest | FetchRequest,
    *,
    operation: Literal["search", "fetch"],
    attribution: ExecutionAttribution,
    context: ProjectContext,
    deadline_ms: int | None,
    cache_policy: EffectiveCachePolicy | None = None,
) -> SearchResponse | FetchResponse:
    """Run one call on the in-process execution authority."""

    deadline = _monotonic_deadline(deadline_ms)
    if operation == "search":
        search = cast(SearchRequest, request)
        response = await execution.search(
            search,
            attribution=attribution,
            context=context,
            deadline=deadline,
            cache_policy=cache_policy,
        )
        # The forwarded path is capped by the API's /search; this is the local one.
        return cap_search_response(response, search, ceiling=get_settings().search_max_chars_total)
    return await execution.fetch(
        cast(FetchRequest, request),
        attribution=attribution,
        context=context,
        deadline=deadline,
        cache_policy=cache_policy,
    )


def _log_forward_failure(error: ExecutionForwardError) -> None:
    """Log unexpected forward failures at WARNING; expected misses at DEBUG."""

    log = logger.debug if error.category in ("cache_only_miss", "not_found") else logger.warning
    log(
        "MCP execution forward failed: category=%s cause=%s",
        error.category,
        type(error.__cause__).__name__ if error.__cause__ else None,
    )


async def _tool_body(
    state: _ServerState,
    request: SearchRequest | FetchRequest,
    *,
    root_name: str,
    attribution: ExecutionAttribution,
    trace_policy: ProjectTracePolicy,
    context: ProjectContext,
    operation: Literal["search", "fetch"],
    credential: SecretStr | None,
    deadline_ms: int | None = None,
    cache_policy: EffectiveCachePolicy | None = None,
) -> dict[str, Any]:
    """Run one tool body around its root span over the shared execution path.

    ``context`` carries the verified principal resolved by the boundary (over
    HTTP the guard's principal of this request, over stdio a fresh per-call
    verification); the execution service authorizes against live state from it.
    When a forwarding target is configured, the call goes to the API-hosted
    authority with the original credential, the admission deadline established
    before scope resolution, and the trace id of this tool call; this process
    never opens a provider call for it. An execution failure reaches the client
    as one structured, caller-safe tool error (:mod:`polyweb.mcp.tool_errors`).
    """

    forwarder = state["forwarder"]
    execution = state["execution"]
    if forwarder is None and execution is None:
        logger.error("MCP execution unavailable: no forwarder or local execution backend")
        raise unavailable_error()
    observability = state["observability"]
    response: SearchResponse | FetchResponse
    trace_id: str | None = None
    try:
        # The root span records the original failure (a provider failure keeps
        # its provider code as error.type); the client gets its projection.
        async with _tool_root(
            observability,
            root_name,
            _mcp_root_attributes(request),
            attribution=attribution,
            trace_policy=trace_policy,
            request=request,
            repository=state.get("repository"),
        ):
            trace_id = observability.current_trace_id()
            if forwarder is not None:
                response = await _forward_call(
                    forwarder,
                    request,
                    operation=operation,
                    credential=credential,
                    context=context,
                    observability=observability,
                    deadline_ms=deadline_ms,
                )
            else:
                if state.get("limits") is not None:
                    cast(ExecutionService, execution).start()
                response = await _local_call(
                    cast(ExecutionService, execution),
                    request,
                    operation=operation,
                    attribution=attribution,
                    context=context,
                    deadline_ms=deadline_ms,
                    cache_policy=cache_policy,
                )
            if response.usage is not None and trace_id and response.usage.request_id is None:
                u = response.usage.with_request_context(trace_id, vendor=False)
                response = response.model_copy(update={"usage": u})
            if forwarder is None and (st := state.get("result_replay")) is not None:
                st.record_eligible(
                    request,
                    response,
                    context.project_id,
                    policy=trace_policy,
                    capture=_payload_capture_allowed(),
                    fallback_id=trace_id,
                )
            _annotate_root(observability, request, response)
    except ExecutionForwardError as error:
        _log_forward_failure(error)
        raise tool_error(error, request_id=trace_id) from error
    except (ExecutionError, LimitDeniedError, ProviderOperationError, CacheOnlyMissError) as error:
        raise tool_error(error, request_id=trace_id) from error
    return response.model_dump(mode="json")


async def _get_result_body(
    state: _ServerState,
    rid: str,
    view: rr_m.ReplayView,
    ctx: ProjectContext,
    cred: SecretStr | None,
    dl: int | None = None,
) -> dict[str, Any]:
    fwd = state["forwarder"]
    if fwd is None and state["execution"] is None:
        logger.error("MCP execution unavailable: no forwarder or local execution backend")
        raise unavailable_error()
    if not rr_m.is_valid_request_id(rid):
        f = te.ToolFailure("request_rejected", "invalid request_id", False, billed=False)
        raise te.McpToolError(f)
    if fwd is not None:
        if cred is None:
            raise McpAuthenticationError(MCP_AUTH_ERROR)
        dl = dl or deadline_from_timeout(get_settings().execution_forward_timeout_seconds)
        try:
            res = await fwd.get_result(rid, view=view, credential=cred, deadline_ms=dl)
        except ExecutionForwardError as err:
            _log_forward_failure(err)
            raise tool_error(err) from err
        return res.model_dump(mode="json")
    st, ops = state.get("result_replay"), rr_s.allowed_replay_operations(ctx)
    found = st.get(ctx.project_id, rid, view=view, allowed_operations=ops) if st else None
    if found is None:
        raise te.McpToolError(te.ToolFailure("not_found", "result not found", False, billed=False))
    return found.model_dump(mode="json")


def _parse_discovery_operation(operation: str) -> po_catalog.Operation:
    if operation not in ("search", "fetch"):
        raise ValueError(f"Unsupported operation {operation!r}; choose 'search' or 'fetch'.")
    return cast(po_catalog.Operation, operation)


def _register_discovery_tools(
    server: FastMCP, *, state: _ServerState, stdio_key: SecretStr | None
) -> None:
    """Register progressive-discovery tool and resources for providerOptions."""

    async def _verify_discovery_access(
        ctx: Context[Any, Any, Any] | None, *, operation: po_catalog.Operation
    ) -> None:
        dl = deadline_from_timeout(get_settings().execution_forward_timeout_seconds)
        act = (
            PermissionAction.SEARCH_EXECUTE
            if operation == "search"
            else PermissionAction.FETCH_EXECUTE
        )
        try:
            async with asyncio.timeout(max(0.001, (dl - int(time.time() * 1000)) / 1000.0)):
                repo = state["repository"]
                pr = await resolve_tool_principal(ctx, stdio_key=stdio_key, repository=repo)
                if repo is None:
                    raise RuntimeError("execution is temporarily unavailable")
                await resolve_execution_boundary(repo, pr, project_id=None, action=act)
        except ExecutionScopeError as err:
            raise _execution_tool_error(err) from err
        except TimeoutError as err:
            raise deadline_expired_error() from err

    @server.tool()
    async def describe_provider_options(
        ctx: Context[Any, Any, Any],
        operation: po_catalog.Operation,
        provider: str | None = None,
        query: str | None = None,
    ) -> dict[str, Any]:
        """Inspect valid providerOptions schemas on demand before calling search or fetch.

        Pass provider for one provider's strict snake_case schema; add query='<keyword>' to
        filter large providers or route catalogs (e.g. 'actions', 'tiktok ad') in one call;
        omit provider to list all providers and option names.
        """
        op = _parse_discovery_operation(operation)
        await _verify_discovery_access(ctx, operation=op)
        try:
            return po_catalog.describe_provider_options(
                op, provider=provider, query=query, surface="mcp"
            )
        except ValueError as err:
            failure = te.ToolFailure("request_rejected", str(err), False, billed=False)
            raise te.McpToolError(failure) from err

    @server.resource(
        "polyweb://provider-options/{operation}",
        mime_type="application/json",
    )
    async def provider_options_overview_resource(operation: str) -> str:
        """Compact overview of all providers and providerOptions keys for an operation."""
        op = _parse_discovery_operation(operation)
        await _verify_discovery_access(server.get_context(), operation=op)
        payload = po_catalog.describe_provider_options(op, surface="mcp")
        return json.dumps(payload, separators=(",", ":"))

    @server.resource(
        "polyweb://provider-options/{operation}/{provider}",
        mime_type="application/json",
    )
    async def provider_options_detail_resource(operation: str, provider: str) -> str:
        """Compacted providerOptions schema for one provider and operation."""
        op = _parse_discovery_operation(operation)
        await _verify_discovery_access(server.get_context(), operation=op)
        payload = po_catalog.describe_provider_options(op, provider=provider, surface="mcp")
        return json.dumps(payload, separators=(",", ":"))


class _ActionableFuncMetadata(FuncMetadata):
    """Wrap FastMCP arg validation to emit concise, actionable, secret-safe error hints."""

    operation: po_catalog.Operation

    async def call_fn_with_arg_validation(
        self,
        fn: Callable[..., Any | Awaitable[Any]],
        fn_is_async: bool,
        arguments_to_validate: dict[str, Any],
        arguments_to_pass_directly: dict[str, Any] | None,
    ) -> Any:
        try:
            return await super().call_fn_with_arg_validation(
                fn, fn_is_async, arguments_to_validate, arguments_to_pass_directly
            )
        except ValidationError as exc:
            msg = po_hints.format_request_validation_error(
                exc, operation=self.operation, surface="mcp"
            )
            raise ValueError(msg) from None


def _finalize_tool_schemas(server: FastMCP) -> None:
    """Compact advertised tool schemas and install actionable validation error hints."""
    for tool in server._tool_manager.list_tools():
        if tool.name in ("search", "fetch"):
            op = cast(po_catalog.Operation, tool.name)
            tool.parameters = po_catalog.build_compact_tool_schema(
                op,
                tool.parameters,
                discovery_hint=(
                    f"Call describe_provider_options(operation={op!r}, provider='<id>') "
                    "for valid keys."
                ),
            )
            meta = tool.fn_metadata
            tool.fn_metadata = _ActionableFuncMetadata(
                arg_model=meta.arg_model,
                output_schema=meta.output_schema,
                output_model=meta.output_model,
                wrap_output=meta.wrap_output,
                operation=op,
            )
        else:
            tool.parameters = compact_json_schema(tool.parameters, drop_object_defaults=True)
        # Omit vacuous dict[str, Any] outputSchema from tools/list while keeping
        # fn_metadata.output_schema intact for call_tool structured output parity.
        tool.output_schema = None
        if tool.description:
            tool.description = inspect.cleandoc(tool.description)


def _register_replay_tool(
    server: FastMCP, *, state: _ServerState, stdio_key: SecretStr | None
) -> None:
    @server.tool()
    async def get_result(
        ctx: Context[Any, Any, Any], request_id: str, view: rr_m.ReplayView = "summary"
    ) -> dict[str, Any]:
        """Retrieve a stored search/fetch result by request_id (default view="summary", or "full").

        Never reruns a provider call or bills; expires after TTL and excludes ZDR,
        metadata-only, and ScrapeCreators requests.
        Example arguments: {"request_id": "4bf92f3577b34da6a3ce929d0e0e4736", "view": "summary"}
        """
        dl = deadline_from_timeout(get_settings().execution_forward_timeout_seconds)
        try:
            async with asyncio.timeout(max(0.001, (dl - int(time.time() * 1000)) / 1000.0)):
                repo = state["repository"]
                pr = await resolve_tool_principal(ctx, stdio_key=stdio_key, repository=repo)
                if repo is None:
                    raise RuntimeError("execution is temporarily unavailable")
                act = PermissionAction(next(iter(pr.scopes), "search.execute"))
                b = await resolve_execution_boundary(repo, pr, project_id=None, action=act)
        except ExecutionScopeError as err:
            raise _execution_tool_error(err) from err
        except TimeoutError as err:
            raise deadline_expired_error() from err
        cred = tool_credential(ctx, stdio_key=stdio_key)
        return await _get_result_body(state, request_id, view, b.context, cred, dl)


def _register_tools(
    server: FastMCP,
    *,
    state: _ServerState,
    owns_client: bool,
    routes: list[ProviderAdapter] | None,
    stdio_key: SecretStr | None,
) -> None:
    """Register the key-authenticated, traced Search and Fetch tools on ``server``."""

    del owns_client, routes

    async def _resolve_scope(
        request: SearchRequest | FetchRequest,
        action: PermissionAction,
        ctx: Context | None,  # ty: ignore[missing-type-argument]
    ) -> tuple[ExecutionAttribution, ProjectTracePolicy, ProjectContext, EffectiveCachePolicy]:
        """Take this call's verified key principal and resolve its scope before routing.

        Runs on every tool call, so a persistent session is rechecked each time:
        over HTTP from the guard's verification of the call's own request, over
        stdio by verifying the process key again. The project trace policy is
        resolved here, once, so the provider call's spans share one immutable
        capture and sampling decision.
        """

        repository = state["repository"]
        principal = await resolve_tool_principal(ctx, stdio_key=stdio_key, repository=repository)
        if repository is None:
            logger.error("MCP tool call rejected: no repository is configured")
            raise RuntimeError("execution is temporarily unavailable")
        try:
            boundary = await resolve_execution_boundary(
                repository, principal, project_id=request.project_id, action=action
            )
        except ExecutionScopeError as error:
            raise _execution_tool_error(error) from error
        pc = boundary.context
        return execution_attribution(pc), boundary.trace_policy, pc, boundary.cache_policy

    @server.tool()
    async def search(
        request: SearchRequest,
        ctx: Context,  # ty: ignore[missing-type-argument]
    ) -> dict[str, Any]:
        """Search the web. Route with routing:
        {"mode": "require" | "prefer", "providers": ["keenable"]}.

        Common filters: limit, mode, domains, language, country_code, max_chars_per_result,
        max_chars_total, cache_mode ("auto" | "live" | "cached"). Provider-native options
        (e.g. recency: {"tavily": {"time_range": "week"}} or {"tinyfish": {"recency_minutes": 60}})
        belong under providerOptions (strict snake_case): always call describe_provider_options
        first before setting providerOptions keys. Unknown fields are rejected.
        Example: {"request": {"query": "weather"}}
        ScrapeCreators supports social/ad/commerce discovery with platform, resource and cursor
        under providerOptions.scrapecreators, e.g. {"platform": "linkedin", "resource": "jobs"}.
        Discover valid filters before execution.
        """
        deadline_ms = deadline_from_timeout(
            await _tool_timeout_seconds(request, "search", repository=state.get("repository"))
        )
        try:
            async with asyncio.timeout(
                max(0.001, (deadline_ms - int(time.time() * 1000)) / 1000.0)
            ):
                attribution, trace_policy, context, cache_policy = await _resolve_scope(
                    request, PermissionAction.SEARCH_EXECUTE, ctx
                )
        except TimeoutError as error:
            raise deadline_expired_error() from error
        return await _tool_body(
            state,
            request,
            root_name=TraceRootSpan.MCP_SEARCH.value,
            attribution=attribution,
            trace_policy=trace_policy,
            context=context,
            operation="search",
            credential=tool_credential(ctx, stdio_key=stdio_key),
            deadline_ms=deadline_ms,
            cache_policy=cache_policy,
        )

    @server.tool()
    async def fetch(
        request: FetchRequest,
        ctx: Context,  # ty: ignore[missing-type-argument]
    ) -> dict[str, Any]:
        """Fetch a URL. Route with routing:
        {"mode": "require" | "prefer", "providers": ["keenable"]}.

        Common flags: max_chars, pdf_pages, json_extract, enhanced, zero_data_retention,
        cache_mode ("auto" | "live" | "cached"). Provider-native options (formats, actions,
        selectors, highlights) belong under providerOptions (strict snake_case): always call
        describe_provider_options first before setting providerOptions keys. Unknown fields are
        rejected. Example: {"request": {"url": "https://example.com"}}
        ScrapeCreators retrieves supported social URLs with resource sub-views and cursor
        under providerOptions.scrapecreators, e.g. {"resource": "profile"}.
        Discover valid options before execution.
        """
        deadline_ms = deadline_from_timeout(
            await _tool_timeout_seconds(request, "fetch", repository=state.get("repository"))
        )
        try:
            async with asyncio.timeout(
                max(0.001, (deadline_ms - int(time.time() * 1000)) / 1000.0)
            ):
                attribution, trace_policy, context, cache_policy = await _resolve_scope(
                    request, PermissionAction.FETCH_EXECUTE, ctx
                )
        except TimeoutError as error:
            raise deadline_expired_error() from error
        return await _tool_body(
            state,
            request,
            root_name=TraceRootSpan.MCP_FETCH.value,
            attribution=attribution,
            trace_policy=trace_policy,
            context=context,
            operation="fetch",
            credential=tool_credential(ctx, stdio_key=stdio_key),
            deadline_ms=deadline_ms,
            cache_policy=cache_policy,
        )

    _register_replay_tool(server, state=state, stdio_key=stdio_key)
    _register_discovery_tools(server, state=state, stdio_key=stdio_key)
    _finalize_tool_schemas(server)


def _local_execution(
    repository: SQLiteRepository | None,
    encrypted_store: AsyncSecretStore | None,
    *,
    host_locally: bool,
) -> ExecutionService | None:
    """The in-process execution authority, when this server hosts one.

    The encrypted runtime store is built eagerly, so a store-backed execution
    service can also be eager: session-enter only builds the limit services
    (no polling task) and the trace runtime.
    """
    if (
        isinstance(repository, SQLiteRepository)
        and isinstance(encrypted_store, EncryptedDbSecretStore)
        and host_locally
    ):
        return ExecutionService(
            repository=repository,
            secret_store=encrypted_store,
            host_authority=True,
        )
    return None


def _execution_forwarder(
    authority_url: str | None, settings: Settings
) -> ExecutionForwarder | None:
    """A forwarder to the API-hosted execution authority, when one is configured."""
    if not authority_url:
        return None
    return ExecutionForwarder(
        authority_url,
        timeout_seconds=settings.execution_forward_timeout_seconds,
    )


class _SessionLifecycle:
    """Refcounted per-session lifespan for one MCP server's shared resources.

    The tools read shared resources through the state cells. A server that
    owns its adapters starts with none: every refcount 0→1 transition builds a
    fresh generation (HTTP client, adapters, repository) into the cells and
    every 1→0 transition detaches exactly that generation for teardown, so
    sequential sessions — and sessions entering during a still-running
    teardown — never inherit closed or stale resources.

    Streamable-HTTP MCP runs one lifespan per concurrent session, so the
    owned resources are refcounted (serialized by a lock): the first enter
    builds the generation and the last exit tears it down. An injected
    composition refcounts its limit service the same way: like the REST app
    with injected adapters and a repository, the first enter seeds the limit
    catalog and builds the limit and on-demand sync services, with no polling
    task, and the last exit stops them. Quota state is restored per adapter
    when the execution service builds it (ExecutionService._lease_adapter).
    """

    def __init__(
        self,
        state: _ServerState,
        *,
        owns_client: bool,
        owns_repository: bool,
        repository: SQLiteRepository | None,
        routes: list[ProviderAdapter] | None,
        database: str | Path | None,
    ) -> None:
        self._state = state
        self._owns_client = owns_client
        self._owns_repository = owns_repository
        self._repository = repository
        self._routes = routes
        self._database = database
        self._lock = asyncio.Lock()
        self._refcount = 0

    @asynccontextmanager
    async def lifespan(self, server: FastMCP) -> AsyncGenerator[None, None]:
        del server
        await self._enter()
        try:
            yield
        finally:
            await self._exit()

    async def _enter(self) -> None:
        # Concurrent enters serialize here; a failed build propagates without
        # incrementing, so the cells stay empty.
        async with self._lock:
            if self._refcount == 0:
                await self._build()
            self._refcount += 1

    async def _build(self) -> None:
        state = self._state
        if self._owns_client:
            await _build_generation(
                state, database=self._database, owns_repository=self._owns_repository
            )
        else:
            await _start_injected_limits(state, self._routes or [])
        if state["forwarder"] is None:
            settings = get_settings()
            state["forwarder"] = _execution_forwarder(settings.execution_authority_url, settings)

    async def _exit(self) -> None:
        state = self._state
        retiring_generation: _RetiringGeneration | None = None
        limit_stop: asyncio.Event | None = None
        limit_task: asyncio.Task[None] | None = None
        retiring_execution: ExecutionService | None = None
        retiring_forwarder: ExecutionForwarder | None = None
        async with self._lock:
            self._refcount -= 1
            last_exit = self._refcount == 0
            if last_exit and not self._owns_client:
                # Detach the limit cells under the lock, so a session that
                # enters while the old task is still stopping starts a
                # fresh limit generation the old stop cannot wipe.
                limit_stop, limit_task = _take_limit_cells(state)
                retiring_execution = state["execution"]
                state["execution"] = None
            elif last_exit:
                retiring_generation = _take_generation(state, owns_repository=self._owns_repository)
            if last_exit:
                retiring_forwarder = state["forwarder"]
                state["forwarder"] = None
        if self._owns_client:
            # Teardown happens outside the lock, exactly once, on the
            # last exit: intermediate exits keep everything usable, and
            # detaching under the lock lets a session that enters during
            # a delayed teardown build its own fresh generation.
            if retiring_generation is not None:
                await _detach_generation(
                    state, owns_repository=self._owns_repository, detached=retiring_generation
                )
        else:
            if last_exit:
                await self._stop_injected(limit_stop, limit_task, retiring_execution)
            # The injected repository stays open for its owner, so the
            # runtime is flushed (never closed) and queued API key
            # bookkeeping is drained at each session exit.
            await flush_traces(state["observability"])
            await DEFAULT_USE_RECORDER.drain()
        if retiring_forwarder is not None:
            await retiring_forwarder.aclose()

    async def _stop_injected(
        self,
        limit_stop: asyncio.Event | None,
        limit_task: asyncio.Task[None] | None,
        retiring_execution: ExecutionService | None,
    ) -> None:
        # Mirrors the REST shutdown: the limit services stop, the caches
        # clear, then the adapters close.
        await _stop_limits_task(limit_stop, limit_task)
        if retiring_execution is not None:
            await retiring_execution.aclose()
        if self._state["execution"] is None:
            routes = self._routes or []
            clear_quota_poll_cache(self._repository, routes)
            clear_config_cache(self._repository)
            await close_adapters(routes, None)


def create_server(
    adapters: Sequence[ProviderAdapter] | None = None,
    repository: SQLiteRepository | None = None,
    *,
    database: str | Path | None = None,
    stateless_http: bool = False,
    auth_service: AuthService | None = None,
    stdio_token: SecretStr | None = None,
) -> FastMCP:
    """Create project-API-key Search/Fetch tools over a configured adapter set.

    Every tool call verifies its project API key and resolves the key's project
    scope before routing: over HTTP the key comes from that call's own
    ``Authorization`` header, over stdio from ``stdio_token`` (the process
    credential channel). ``auth_service`` only supplies the account store's
    lifecycle to the HTTP transport. A call without a valid key is rejected as
    a tool error before any provider access.
    """

    freeze_startup_gc()
    owns_client = adapters is None
    routes = list(adapters) if adapters is not None else None
    # Same ownership rule as the REST app: only a fully self-constructed server
    # owns (opens and closes) its telemetry repository.
    owns_repository = repository is None and adapters is None
    # The tools read shared resources through the state cells; see
    # _SessionLifecycle for how sessions build and retire them.
    encrypted_store: AsyncSecretStore | None = (
        _encrypted_store(repository) if isinstance(repository, SQLiteRepository) else None
    )
    settings = get_settings()
    authority_url = settings.execution_authority_url
    # Topology is explicit: a forwarded deployment uses the API-hosted
    # authority and never builds a local one. Local hosting is reserved for an
    # explicit exclusive deployment (the setting) or for an in-process
    # embedding that explicitly supplied its own repository/database, which is
    # never the production MCP launch path.
    standalone_authority = (
        bool(settings.execution_mcp_standalone)
        or not owns_client
        or repository is not None
        or database is not None
    )
    execution = _local_execution(
        repository,
        encrypted_store,
        host_locally=authority_url is None and standalone_authority,
    )
    forwarder = _execution_forwarder(authority_url, settings)
    state: _ServerState = {
        "repository": repository,
        "client": None,
        "routes": routes,
        "secret_store": encrypted_store,
        "limits": None,
        "limits_sync": None,
        "limits_task": None,
        "limits_stop": None,
        "execution": execution,
        "forwarder": forwarder,
        "result_replay": rr_s.ResultReplayStore.from_settings(settings),
        # An injected composition has no generation lifecycle, so its trace
        # runtime is built here and lives as long as the injected repository.
        # The owned path builds a fresh runtime per generation instead.
        "observability": NO_OP_OBSERVABILITY
        if owns_client
        else build_observability(get_settings(), database=_trace_database(repository, database)),
    }
    lifecycle = _SessionLifecycle(
        state,
        owns_client=owns_client,
        owns_repository=owns_repository,
        repository=repository,
        routes=routes,
        database=database,
    )

    server = FastMCP(
        "polyweb",
        lifespan=lifecycle.lifespan,
        stateless_http=stateless_http,
    )
    server._mcp_server.version = current_package_version()

    del auth_service  # The transports own the account-store lifecycle.
    _register_tools(
        server,
        state=state,
        owns_client=owns_client,
        routes=routes,
        stdio_key=stdio_token,
    )
    if not owns_client:
        _INJECTED_TRACE_CLOSERS[server] = lambda: _close_injected(state)

    return server


def main(argv: Sequence[str] | None = None) -> None:
    """Run the MCP server over stdio or HTTP; every tool call needs a project API key."""
    import argparse
    import asyncio
    import os

    default_transport = os.getenv("POLYWEB_MCP_TRANSPORT", "streamable-http")
    default_stateless = os.getenv("POLYWEB_MCP_STATELESS", "").lower() in ("1", "true", "yes")

    parser = argparse.ArgumentParser(description="Polyweb MCP Server")
    parser.add_argument(
        "--transport",
        choices=["stdio", "streamable-http"],
        default=default_transport,
        help="MCP transport protocol (default: streamable-http, env: POLYWEB_MCP_TRANSPORT)",
    )
    parser.add_argument(
        "--stateless",
        action="store_true",
        default=default_stateless,
        help="Enable stateless mode for HTTP transport (env: POLYWEB_MCP_STATELESS)",
    )
    parser.add_argument(
        "--host",
        default=None,
        help="HTTP host override (env: POLYWEB_MCP_HOST)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="HTTP port override (env: POLYWEB_MCP_PORT)",
    )
    args = parser.parse_args(argv)

    # One settings object serves the session-family store, the advertised SDK
    # auth metadata, and the HTTP bind. An explicit command-line value wins over
    # the environment file, and no numeric fallback port exists.
    settings = get_settings()
    overrides: dict[str, Any] = {}
    if args.host:
        overrides["mcp_host"] = args.host
    if args.port is not None:
        overrides["mcp_port"] = args.port
    effective = settings.model_copy(update=overrides) if overrides else settings
    exit_if_database_reset_required(resolve_database_path(None))
    if not effective.execution_authority_url and not effective.execution_mcp_standalone:
        # Without a forwarder or a local authority every tool call would fail, so
        # refuse to start instead of serving a healthy-looking, unusable server.
        sys.stderr.write(
            "MCP execution is not configured: set POLYWEB_EXECUTION_AUTHORITY_URL "
            "to the API (for example http://api:8001) or enable "
            "POLYWEB_EXECUTION_MCP_STANDALONE.\n"
        )
        raise SystemExit(1)

    auth_service = AuthService(effective)
    # Only stdio reads the process credential channel; an HTTP server never
    # holds a process key, so no HTTP call can fall back to one.
    stdio = args.transport == "stdio"
    server = create_server(
        stateless_http=args.stateless,
        auth_service=auth_service,
        stdio_token=effective.mcp_bearer_token if stdio else None,
    )
    freeze_startup_gc(force=True)
    if args.transport == "stdio":
        asyncio.run(run_stdio_server(server, auth_service=auth_service, settings=effective))
    else:
        asyncio.run(run_http_server(server, auth_service=auth_service, settings=effective))


if __name__ == "__main__":
    main()
