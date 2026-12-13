"""Execution boundary: resolve a verified principal's project scope (P04, A1).

``resolve_execution_boundary`` is the first step of every provider-executing
operation (REST ``/search`` and ``/fetch``, MCP ``search`` and ``fetch``). It
turns a transport-verified principal plus the request's ``project_id`` into a
live :class:`ProjectContext` and the project's immutable trace policy, or into
one typed failure before any routing, admission, or provider I/O happens. There
is no anonymous execution: a missing principal always fails.

* A human principal must name its project; live membership and project roles
  decide the action.
* A project API key principal is bound to its own project. A supplied
  ``project_id`` that differs is the inaccessible-project failure. The stored
  key is re-read, so a key revoked or expired since verification fails, and the
  context permissions are exactly the key's stored execution scopes, never the
  creator's roles. A rejected use of a known key queues a throttled system
  security event, written off the request path in its own transaction.

``execution_attribution`` projects the context onto the trusted
:class:`ExecutionAttribution` that owns every usage row and trace span the
execution writes.
"""

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Final
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from polyweb.models.cache import EffectiveCachePolicy
from polyweb.models.observability import ExecutionAttribution
from polyweb.models.projects import (
    DEFAULT_INSTALLATION_ACCOUNT_ID,
    ApiKeyStatus,
    HumanPrincipal,
    PermissionAction,
    ProjectApiKeyPrincipal,
    ProjectContext,
    ProjectStatus,
    ProjectTracePolicy,
    TraceDetailPolicy,
)
from polyweb.models.settings import SETTINGS_NAMESPACE, SerperIntentRoutingPolicy
from polyweb.persistence.api_keys import ProjectApiKeyRepository, StoredApiKey
from polyweb.persistence.fast_reads import (
    FastBoundaryRead,
    read_api_key_boundary_sync,
    read_execution_boundary_sync,
)
from polyweb.persistence.scoped import ProjectScopedRepository, ScopedProjectSettings
from polyweb.persistence.settings import StoredSettings, SystemSettingsRepository
from polyweb.persistence.sqlite_fast import is_unpatched_class_method, is_unpatched_method
from polyweb.persistence.storage import SQLiteRepository
from polyweb.persistence.transactions import begin_read_snapshot
from polyweb.services.api_keys import (
    API_KEY_AUTHENTICATION_DENIED,
    API_KEY_AUTHORIZATION_DENIED,
    DEFAULT_USE_RECORDER,
    api_key_status,
    principal_for,
)
from polyweb.services.authorization import ScopedAuthorizationService
from polyweb.services.settings import (
    project_cache_policy_from_stored,
    project_serper_intent_policy_from_stored,
    project_trace_policy_from_stored,
    project_trace_policy_in_session,
)

logger = logging.getLogger(__name__)

#: Fail-closed payload capture when durable trace settings cannot be read.
UNRESOLVED_TRACE_POLICY: Final[ProjectTracePolicy] = ProjectTracePolicy(
    detail=TraceDetailPolicy.METADATA,
)
#: Fail-closed cache policy when durable cache settings cannot be read.
UNRESOLVED_CACHE_POLICY: Final[EffectiveCachePolicy] = EffectiveCachePolicy(cache_enabled=False)
#: Fail-open intent routing policy when durable settings cannot be read (disabled).
UNRESOLVED_SERPER_INTENT_POLICY: Final[SerperIntentRoutingPolicy] = SerperIntentRoutingPolicy(
    enabled=False
)


class ExecutionScopeError(Exception):
    """Base class for execution-boundary failures mapped by transports."""


class ExecutionUnauthenticated(ExecutionScopeError):
    """No verified, live principal reached the execution boundary (REST 401)."""


class ExecutionProjectRequired(ExecutionScopeError):
    """A human request did not name its project (REST 422)."""


class ExecutionProjectUnavailable(ExecutionScopeError):
    """Unknown, foreign, or inaccessible project (REST 404)."""


class ExecutionForbidden(ExecutionScopeError):
    """The principal lacks the requested action (REST 403)."""


class ExecutionProjectArchived(ExecutionScopeError):
    """The project is archived and cannot execute (REST 409)."""


class ExecutionStorageUnavailable(ExecutionScopeError):
    """No repository is bound to this composition (REST 503)."""


def _utc_now() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True)
class ExecutionBoundary:
    """One request's live project context and its immutable trace, cache & intent policies."""

    context: ProjectContext
    trace_policy: ProjectTracePolicy
    cache_policy: EffectiveCachePolicy = UNRESOLVED_CACHE_POLICY
    serper_intent_policy: SerperIntentRoutingPolicy = UNRESOLVED_SERPER_INTENT_POLICY


async def resolve_execution_boundary(
    repository: SQLiteRepository | None,
    principal: HumanPrincipal | ProjectApiKeyPrincipal | None,
    *,
    project_id: UUID | None,
    action: PermissionAction,
    clock: Callable[[], datetime] | None = None,
) -> ExecutionBoundary:
    """Resolve the context and trace policy in one live transaction.

    This is the provider-executing transports' single boundary read. The
    context resolution already re-reads the account, user/membership, project,
    and role rows for the request, so the action decision reuses that live
    snapshot instead of issuing the same reads again, and the trace policy
    joins the same transaction instead of opening a second one.

    Human order: unauthenticated, storage, missing project, project resolution
    (unknown, foreign, missing or suspended membership), archived status, then
    the live action decision. API key order: unauthenticated, storage, live key
    (revoked or expired since verification), conflicting project, project
    resolution, archived status, then the key's scopes. Every check re-reads
    durable state, so a revocation or an archive takes effect on the next call.
    A trace-policy read failure is not a request failure, but it fails closed
    (sampled out, metadata-only) so optional capture never becomes permissive.
    """

    context, policy, cache_policy, intent_policy = await _resolve_execution(
        repository,
        principal,
        project_id=project_id,
        action=action,
        clock=clock,
        with_policy=True,
    )
    assert policy is not None
    assert cache_policy is not None
    assert intent_policy is not None
    return ExecutionBoundary(
        context=context,
        trace_policy=policy,
        cache_policy=cache_policy,
        serper_intent_policy=intent_policy,
    )


def _can_fast_scope(repository: SQLiteRepository) -> bool:
    """Return whether single-hop fast boundary reads can run without bypassing spies."""

    return (
        repository.fast is not None
        and is_unpatched_method(repository, "session", SQLiteRepository)
        and is_unpatched_class_method(ScopedProjectSettings, "read")
    )


async def _resolve_execution(
    repository: SQLiteRepository | None,
    principal: HumanPrincipal | ProjectApiKeyPrincipal | None,
    *,
    project_id: UUID | None,
    action: PermissionAction,
    clock: Callable[[], datetime] | None,
    with_policy: bool,
) -> tuple[
    ProjectContext,
    ProjectTracePolicy | None,
    EffectiveCachePolicy | None,
    SerperIntentRoutingPolicy | None,
]:
    """Resolve one request's context and (optionally) trace, cache, and intent policies."""

    if principal is None:
        raise ExecutionUnauthenticated("authentication is required")
    if repository is None:
        raise ExecutionStorageUnavailable("execution storage is unavailable")
    if isinstance(principal, ProjectApiKeyPrincipal):
        return await _resolve_api_key_scope(
            repository,
            principal,
            project_id=project_id,
            action=action,
            now=(clock or _utc_now)(),
            with_policy=with_policy,
        )
    if project_id is None:
        raise ExecutionProjectRequired("project_id is required")
    authorization = ScopedAuthorizationService(repository)
    if _can_fast_scope(repository):
        return await _resolve_human_scope_fast(
            repository,
            authorization,
            principal,
            project_id=project_id,
            action=action,
            with_policy=with_policy,
        )
    policy: ProjectTracePolicy | None = None
    cache_policy: EffectiveCachePolicy | None = None
    intent_policy: SerperIntentRoutingPolicy | None = None
    async with repository.session() as session:
        await begin_read_snapshot(session)
        context = await authorization.resolve_project_context_in_session(
            session, principal, project_id
        )
        if context is None:
            raise ExecutionProjectUnavailable("project is unavailable")
        project = await ProjectScopedRepository(session, context=context).require_project()
        if project.status is ProjectStatus.ARCHIVED:
            raise ExecutionProjectArchived("project is archived")
        decision = authorization.decide_in_context(context, action=action)
        if not decision.allowed:
            raise ExecutionForbidden("execution is not permitted")
        if with_policy:
            policy, cache_policy, intent_policy = await _policies_in_session(session, context)
    return context, policy, cache_policy, intent_policy


async def _resolve_api_key_scope(
    repository: SQLiteRepository,
    principal: ProjectApiKeyPrincipal,
    *,
    project_id: UUID | None,
    action: PermissionAction,
    now: datetime,
    with_policy: bool,
) -> tuple[
    ProjectContext,
    ProjectTracePolicy | None,
    EffectiveCachePolicy | None,
    SerperIntentRoutingPolicy | None,
]:
    """Resolve one key's own project context; the stored key is authoritative."""

    authorization = ScopedAuthorizationService(repository)
    if _can_fast_scope(repository):
        return await _resolve_api_key_scope_fast(
            repository,
            authorization,
            principal,
            project_id=project_id,
            action=action,
            now=now,
            with_policy=with_policy,
        )
    failure: tuple[ExecutionScopeError, str, str] | None = None
    stored: StoredApiKey | None = None
    context: ProjectContext | None = None
    policy: ProjectTracePolicy | None = None
    cache_policy: EffectiveCachePolicy | None = None
    intent_policy: SerperIntentRoutingPolicy | None = None
    async with repository.session() as session:
        await begin_read_snapshot(session)
        stored = await ProjectApiKeyRepository(session).get(
            project_id=principal.project_id, api_key_id=principal.api_key_id
        )
        if stored is None:
            raise ExecutionUnauthenticated("authentication is required")
        status = api_key_status(stored, now)
        if status is not ApiKeyStatus.ACTIVE:
            failure = (
                ExecutionUnauthenticated("authentication is required"),
                API_KEY_AUTHENTICATION_DENIED,
                status.value,
            )
        elif project_id is not None and project_id != stored.project_id:
            failure = (
                ExecutionProjectUnavailable("project is unavailable"),
                API_KEY_AUTHORIZATION_DENIED,
                "wrong_project",
            )
        else:
            live = principal_for(stored)
            context = await authorization.resolve_project_context_in_session(
                session, live, stored.project_id
            )
            if context is None:
                raise ExecutionProjectUnavailable("project is unavailable")
            project = await ProjectScopedRepository(session, context=context).require_project()
            if project.status is ProjectStatus.ARCHIVED:
                failure = (
                    ExecutionProjectArchived("project is archived"),
                    API_KEY_AUTHORIZATION_DENIED,
                    "project_archived",
                )
            else:
                decision = authorization.decide_in_context(context, action=action)
                if not decision.allowed:
                    failure = (
                        ExecutionForbidden("execution is not permitted"),
                        API_KEY_AUTHORIZATION_DENIED,
                        "wrong_scope",
                    )
                elif with_policy:
                    policy, cache_policy, intent_policy = await _policies_in_session(
                        session, context
                    )
    if failure is not None:
        error, event, reason = failure
        DEFAULT_USE_RECORDER.schedule_denial(repository, stored, action=event, reason=reason)
        raise error
    assert context is not None
    return context, policy, cache_policy, intent_policy


async def _resolve_human_scope_fast(
    repository: SQLiteRepository,
    authorization: ScopedAuthorizationService,
    principal: HumanPrincipal,
    *,
    project_id: UUID,
    action: PermissionAction,
    with_policy: bool,
) -> tuple[
    ProjectContext,
    ProjectTracePolicy | None,
    EffectiveCachePolicy | None,
    SerperIntentRoutingPolicy | None,
]:
    """Single-hop live human boundary check with identical failure semantics."""

    assert repository.fast is not None
    boundary = await repository.fast.read(
        lambda conn: read_execution_boundary_sync(
            conn,
            account_id=DEFAULT_INSTALLATION_ACCOUNT_ID,
            project_id=project_id,
            principal=principal,
            with_policy=with_policy,
            settings_namespace=SETTINGS_NAMESPACE,
        ),
        snapshot=True,
    )
    context = boundary.context
    if context is None:
        raise ExecutionProjectUnavailable("project is unavailable")
    if boundary.project_status is ProjectStatus.ARCHIVED:
        raise ExecutionProjectArchived("project is archived")
    if not authorization.decide_in_context(context, action=action).allowed:
        raise ExecutionForbidden("execution is not permitted")
    policy = _policy_from_boundary(boundary) if with_policy else None
    cache_policy = _cache_policy_from_boundary(boundary) if with_policy else None
    intent_policy = _intent_policy_from_boundary(boundary) if with_policy else None
    return context, policy, cache_policy, intent_policy


async def _resolve_api_key_scope_fast(
    repository: SQLiteRepository,
    authorization: ScopedAuthorizationService,
    principal: ProjectApiKeyPrincipal,
    *,
    project_id: UUID | None,
    action: PermissionAction,
    now: datetime,
    with_policy: bool,
) -> tuple[
    ProjectContext,
    ProjectTracePolicy | None,
    EffectiveCachePolicy | None,
    SerperIntentRoutingPolicy | None,
]:
    """Single-hop live API-key boundary check with identical failure semantics."""

    assert repository.fast is not None
    boundary = await repository.fast.read(
        lambda conn: read_api_key_boundary_sync(
            conn,
            account_id=DEFAULT_INSTALLATION_ACCOUNT_ID,
            principal=principal,
            requested_project_id=project_id,
            with_policy=with_policy,
            settings_namespace=SETTINGS_NAMESPACE,
            now=now,
        ),
        snapshot=True,
    )
    stored = boundary.stored_api_key
    if stored is None:
        raise ExecutionUnauthenticated("authentication is required")
    status = api_key_status(stored, now)
    if status is not ApiKeyStatus.ACTIVE:
        DEFAULT_USE_RECORDER.schedule_denial(
            repository, stored, action=API_KEY_AUTHENTICATION_DENIED, reason=status.value
        )
        raise ExecutionUnauthenticated("authentication is required")
    if project_id is not None and project_id != stored.project_id:
        DEFAULT_USE_RECORDER.schedule_denial(
            repository, stored, action=API_KEY_AUTHORIZATION_DENIED, reason="wrong_project"
        )
        raise ExecutionProjectUnavailable("project is unavailable")
    context = boundary.context
    if context is None:
        raise ExecutionProjectUnavailable("project is unavailable")
    if boundary.project_status is ProjectStatus.ARCHIVED:
        DEFAULT_USE_RECORDER.schedule_denial(
            repository, stored, action=API_KEY_AUTHORIZATION_DENIED, reason="project_archived"
        )
        raise ExecutionProjectArchived("project is archived")
    if not authorization.decide_in_context(context, action=action).allowed:
        DEFAULT_USE_RECORDER.schedule_denial(
            repository, stored, action=API_KEY_AUTHORIZATION_DENIED, reason="wrong_scope"
        )
        raise ExecutionForbidden("execution is not permitted")
    policy = _policy_from_boundary(boundary) if with_policy else None
    cache_policy = _cache_policy_from_boundary(boundary) if with_policy else None
    intent_policy = _intent_policy_from_boundary(boundary) if with_policy else None
    return context, policy, cache_policy, intent_policy


def _policy_from_boundary(boundary: FastBoundaryRead) -> ProjectTracePolicy:
    """Decode a single-hop boundary trace policy, failing closed on any error."""

    if boundary.settings_failed:
        logger.warning("trace policy could not be read; payload capture is suppressed")
        return UNRESOLVED_TRACE_POLICY
    try:
        return project_trace_policy_from_stored(boundary.project_settings, boundary.system_settings)
    except Exception:
        logger.warning("trace policy could not be read; payload capture is suppressed")
        return UNRESOLVED_TRACE_POLICY


def _decode_cache_policy(
    project_stored: StoredSettings | None, system_stored: StoredSettings | None
) -> EffectiveCachePolicy:
    try:
        return project_cache_policy_from_stored(project_stored, system_stored)
    except Exception:
        logger.warning("cache policy could not be read; caching disabled for request")
        return UNRESOLVED_CACHE_POLICY


def _cache_policy_from_boundary(boundary: FastBoundaryRead) -> EffectiveCachePolicy:
    """Decode a single-hop boundary cache policy, failing closed on any error."""

    if boundary.settings_failed:
        logger.warning("cache policy could not be read; caching disabled for request")
        return UNRESOLVED_CACHE_POLICY
    return _decode_cache_policy(boundary.project_settings, boundary.system_settings)


async def _policy_in_session(session: AsyncSession, context: ProjectContext) -> ProjectTracePolicy:
    """Read the trace policy in the live boundary transaction, failing closed."""

    try:
        return await project_trace_policy_in_session(session, context)
    except Exception:
        logger.warning("trace policy could not be read; payload capture is suppressed")
        return UNRESOLVED_TRACE_POLICY


def _decode_intent_policy(
    project_stored: StoredSettings | None, system_stored: StoredSettings | None
) -> SerperIntentRoutingPolicy:
    try:
        return project_serper_intent_policy_from_stored(project_stored, system_stored)
    except Exception:
        logger.warning("serper intent routing policy could not be read; disabled for request")
        return UNRESOLVED_SERPER_INTENT_POLICY


def _intent_policy_from_boundary(boundary: FastBoundaryRead) -> SerperIntentRoutingPolicy:
    """Decode a single-hop boundary Serper intent policy, failing open to disabled."""

    if boundary.settings_failed:
        return UNRESOLVED_SERPER_INTENT_POLICY
    return _decode_intent_policy(boundary.project_settings, boundary.system_settings)


async def _policies_in_session(
    session: AsyncSession, context: ProjectContext
) -> tuple[ProjectTracePolicy, EffectiveCachePolicy, SerperIntentRoutingPolicy]:
    """Read trace, cache, and intent policies once in the live boundary transaction."""

    try:
        scoped = ProjectScopedRepository(session, context=context)
        project_stored = await scoped.settings(SETTINGS_NAMESPACE).read()
        system_stored = await SystemSettingsRepository(session).get(SETTINGS_NAMESPACE)
    except Exception:
        logger.warning("trace and cache policies could not be read; failing closed")
        return (
            UNRESOLVED_TRACE_POLICY,
            UNRESOLVED_CACHE_POLICY,
            UNRESOLVED_SERPER_INTENT_POLICY,
        )
    try:
        trace_policy = project_trace_policy_from_stored(project_stored, system_stored)
    except Exception:
        logger.warning("trace policy could not be read; payload capture is suppressed")
        trace_policy = UNRESOLVED_TRACE_POLICY
    return (
        trace_policy,
        _decode_cache_policy(project_stored, system_stored),
        _decode_intent_policy(project_stored, system_stored),
    )


def execution_attribution(context: ProjectContext) -> ExecutionAttribution:
    """Project a resolved context onto its telemetry ownership record."""

    return ExecutionAttribution.model_construct(
        project_id=context.project_id,
        actor_type=context.principal.actor_type,
        actor_id=context.principal.actor_id,
    )


__all__ = [
    "UNRESOLVED_CACHE_POLICY",
    "UNRESOLVED_SERPER_INTENT_POLICY",
    "UNRESOLVED_TRACE_POLICY",
    "ExecutionBoundary",
    "ExecutionForbidden",
    "ExecutionProjectArchived",
    "ExecutionProjectRequired",
    "ExecutionProjectUnavailable",
    "ExecutionScopeError",
    "ExecutionStorageUnavailable",
    "ExecutionUnauthenticated",
    "execution_attribution",
    "resolve_execution_boundary",
]
