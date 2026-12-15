"""Project Serper search-intent admin service: atomic vault+settings CAS and SSRF-safe probes.

Applies the Design 3B ``CacheAdminVaultCAS`` invariants to per-project Serper
search-intent routing:

* Immutable revision-scoped project vault slots
  ``intent.project.<project_id>.serper.r<vault_revision>`` (plus optional
  system default slot ``intent.system.serper.r<vault_revision>``).
* Atomic ``BEGIN IMMEDIATE`` vault + settings CAS via
  ``SettingsService.update_project_settings(..., before_commit=...)``.
* Automatic origin-change tombstoning: changing ``serper_intent_base_url`` to a
  different origin without providing a new key atomically tombstones both the
  previous and new project vault slots.
* Strict RBAC: ``SETTINGS_READ`` for reads, ``SETTINGS_WRITE`` for non-secret
  writes and saved-config probes, and ``CREDENTIALS_MANAGE_PRIVATE`` whenever
  an API key is set, cleared, or passed inline to a probe.
* Same-origin secret resolution for both runtime routing and live probes.
"""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Literal, Protocol, runtime_checkable
from uuid import UUID

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from polyweb.adapters.search_intent_classifier import SearchIntentClassifier
from polyweb.infrastructure.encrypted_store import SecretSlotConflict
from polyweb.infrastructure.secrets import AsyncSecretStore
from polyweb.models import cache as cm
from polyweb.models import serper_intent_admin as sia
from polyweb.models import settings as sm
from polyweb.models.projects import (
    DEFAULT_INSTALLATION_ACCOUNT_ID,
    ExecutionSettings,
    PermissionAction,
    ProjectRolloutState,
    ProjectSettingsDocument,
)
from polyweb.models.users import UserPrincipal
from polyweb.persistence.storage import SQLiteRepository
from polyweb.persistence.transactions import begin_read_snapshot
from polyweb.services import cache_admin
from polyweb.services.audit_events import record_project_event
from polyweb.services.authorization import (
    ScopedAuthorizationService,
    human_principal,
    project_query,
)
from polyweb.services.settings import (
    SettingsConflict,
    SettingsNotFound,
    SettingsRevisionConflict,
    SettingsService,
    SettingsStorageUnavailable,
)

type _BeforeCommitHook = Callable[
    [AsyncSession, ProjectSettingsDocument, ProjectSettingsDocument, sm.SystemSettingsDocument],
    Awaitable[None],
]

_MAX_MODEL_CHARS = 256


@runtime_checkable
class _SessionSecretStore(Protocol):
    """Session-scoped encrypted secret store matching ``EncryptedDbSecretStore``."""

    async def get_in_session(self, session: AsyncSession, name: str) -> str | None: ...
    async def create_slot_in_session(
        self, session: AsyncSession, name: str, value: str
    ) -> None: ...
    async def tombstone_in_session(self, session: AsyncSession, name: str) -> None: ...


def _strip_or_none(value: str | None) -> str | None:
    return value.strip() or None if value is not None else None


def _require_session_secret_store(secret_store: AsyncSecretStore | None) -> _SessionSecretStore:
    if secret_store is None:
        raise SettingsStorageUnavailable("encrypted secret store is not configured")
    if not isinstance(secret_store, _SessionSecretStore):
        raise SettingsStorageUnavailable(
            "transactional secret store is required for atomic serper-intent vault updates"
        )
    return secret_store


async def _require_project_permissions(
    repository: SQLiteRepository,
    principal: UserPrincipal,
    project_id: UUID,
    actions: tuple[PermissionAction, ...],
    *,
    account_id: UUID = DEFAULT_INSTALLATION_ACCOUNT_ID,
) -> None:
    authz = ScopedAuthorizationService(repository, account_id=account_id)
    async with repository.session() as session:
        await begin_read_snapshot(session)
        ctx = await authz.resolve_project_context_in_session(
            session, human_principal(principal), project_id
        )
        if ctx is None:
            raise SettingsNotFound("project settings are not available")
        for action in actions:
            await authz.require_in_session(
                session, project_query(principal, action, project_id=project_id)
            )


def _project_origin_matches(
    vault_origin: str | None,
    effective_url: str,
) -> bool:
    if vault_origin is None:
        return True
    return vault_origin == sia.canonical_intent_origin_key(effective_url)


async def _slot_has_secret(store: AsyncSecretStore | None, slot: str) -> bool:
    if store is None:
        return False
    return _strip_or_none(await store.get(slot)) is not None


async def resolve_runtime_serper_intent_secret(
    secret_store: AsyncSecretStore | None,
    *,
    project_id: UUID,
    policy: sm.SerperIntentRoutingPolicy,
) -> str | None:
    """Resolve the active vault API key for runtime Serper intent routing (same-origin only)."""
    if secret_store is None:
        return None
    effective_url = sia.effective_serper_intent_base_url(policy.base_url, policy.system_base_url)
    if _project_origin_matches(policy.project_vault_origin, effective_url):
        project_slot = sia.project_serper_intent_vault_slot(
            project_id, policy.project_vault_revision
        )
        if (project_key := _strip_or_none(await secret_store.get(project_slot))) is not None:
            return project_key
    system_url = sia.effective_serper_intent_base_url(None, policy.system_base_url)
    if sia.normalized_intent_origin(effective_url) == sia.normalized_intent_origin(system_url):
        system_slot = sia.system_serper_intent_vault_slot(policy.system_vault_revision)
        return _strip_or_none(await secret_store.get(system_slot))
    return None


async def resolve_probe_serper_intent_secret(
    inline: str | None,
    secret_store: AsyncSecretStore | None,
    *,
    project_id: UUID,
    project_doc: ProjectSettingsDocument,
    system_doc: sm.SystemSettingsDocument,
    target_url: str,
) -> str | None:
    """Resolve an inline probe key or load a stored vault secret ONLY on exact same-origin match."""
    if inline is not None:
        return inline
    if secret_store is None:
        return None
    target_origin = sia.normalized_intent_origin(target_url)
    if target_origin is None:
        return None
    saved_project_url = sia.effective_serper_intent_base_url(
        project_doc.execution.serper_intent_base_url,
        system_doc.execution.serper_intent_base_url,
    )
    if target_origin == sia.normalized_intent_origin(saved_project_url) and _project_origin_matches(
        project_doc.serper_intent_vault_origin, target_url
    ):
        project_slot = sia.project_serper_intent_vault_slot(
            project_id, project_doc.serper_intent_vault_revision
        )
        if (project_key := _strip_or_none(await secret_store.get(project_slot))) is not None:
            return project_key
    saved_system_url = sia.effective_serper_intent_base_url(
        None, system_doc.execution.serper_intent_base_url
    )
    if target_origin == sia.normalized_intent_origin(saved_system_url):
        system_slot = sia.system_serper_intent_vault_slot(
            system_doc.execution.serper_intent_vault_revision
        )
        return _strip_or_none(await secret_store.get(system_slot))
    return None


async def _build_config_response(
    *,
    project_id: UUID,
    project_doc: ProjectSettingsDocument,
    project_revision: int,
    system_doc: sm.SystemSettingsDocument,
    system_revision: int,
    secret_store: AsyncSecretStore | None,
) -> sia.SerperIntentConfigResponse:
    policy = sm.resolve_serper_intent_policy(system=system_doc, project=project_doc)
    effective_url = sia.effective_serper_intent_base_url(
        project_doc.execution.serper_intent_base_url,
        system_doc.execution.serper_intent_base_url,
    )
    project_key_configured = False
    if _project_origin_matches(project_doc.serper_intent_vault_origin, effective_url):
        project_slot = sia.project_serper_intent_vault_slot(
            project_id, project_doc.serper_intent_vault_revision
        )
        project_key_configured = await _slot_has_secret(secret_store, project_slot)
    system_slot = sia.system_serper_intent_vault_slot(
        system_doc.execution.serper_intent_vault_revision
    )
    system_key_configured = await _slot_has_secret(secret_store, system_slot)
    syse, prje = system_doc.execution, project_doc.execution
    return sia.SerperIntentConfigResponse(
        project_id=project_id,
        revision=project_revision,
        system_revision=system_revision,
        enabled=policy.enabled,
        base_url=policy.base_url,
        effective_base_url=effective_url,
        model=policy.model,
        min_confidence=policy.min_confidence,
        timeout_ms=policy.timeout_ms,
        enabled_override=prje.serper_intent_routing_enabled,
        base_url_override=prje.serper_intent_base_url,
        model_override=prje.serper_intent_model,
        min_confidence_override=prje.serper_intent_min_confidence,
        timeout_ms_override=prje.serper_intent_timeout_ms,
        system_enabled=syse.serper_intent_routing_enabled,
        system_base_url=syse.serper_intent_base_url,
        system_model=syse.serper_intent_model,
        system_min_confidence=syse.serper_intent_min_confidence,
        system_timeout_ms=syse.serper_intent_timeout_ms,
        api_key_configured=project_key_configured,
        system_api_key_configured=system_key_configured,
    )


async def get_project_serper_intent_config(
    repository: SQLiteRepository,
    secret_store: AsyncSecretStore | None,
    principal: UserPrincipal,
    project_id: UUID,
    *,
    account_id: UUID = DEFAULT_INSTALLATION_ACCOUNT_ID,
    rollout_state: ProjectRolloutState = ProjectRolloutState.PROJECTS_PREVIEW,
) -> sia.SerperIntentConfigResponse:
    """Return a project's Serper search-intent config and secret presence flags (no raw keys)."""
    svc = SettingsService(
        repository, account_id=account_id, rollout_state=rollout_state, secret_store=secret_store
    )
    project_doc, project_rev, system_doc, system_rev = await svc.get_project_settings_documents(
        principal, project_id
    )
    return await _build_config_response(
        project_id=project_id,
        project_doc=project_doc,
        project_revision=project_rev,
        system_doc=system_doc,
        system_revision=system_rev,
        secret_store=secret_store,
    )


def _build_execution_patch(update: sia.SerperIntentConfigUpdate) -> ExecutionSettings:
    patch: dict[str, object] = {}
    if "enabled" in update.model_fields_set:
        patch["serper_intent_routing_enabled"] = update.enabled
    if "base_url" in update.model_fields_set:
        patch["serper_intent_base_url"] = update.base_url
    if "model" in update.model_fields_set:
        patch["serper_intent_model"] = update.model
    if "min_confidence" in update.model_fields_set:
        patch["serper_intent_min_confidence"] = update.min_confidence
    if "timeout_ms" in update.model_fields_set:
        patch["serper_intent_timeout_ms"] = update.timeout_ms
    return ExecutionSettings.model_validate(patch)


def _resolve_origin_action(
    *, tombstone: bool, has_new_key: bool
) -> Literal["preserve", "pin_effective", "clear"]:
    if tombstone:
        return "clear"
    return "pin_effective" if has_new_key else "preserve"


def _make_before_commit(
    *,
    project_id: UUID,
    principal: UserPrincipal,
    session_store: _SessionSecretStore | None,
    new_key: str | None,
    clear_api_key: bool,
) -> _BeforeCommitHook:
    async def _before_commit(
        session: AsyncSession,
        saved_doc: ProjectSettingsDocument,
        prev_doc: ProjectSettingsDocument,
        live_system: sm.SystemSettingsDocument,
    ) -> None:
        live_prev_url = sia.effective_serper_intent_base_url(
            prev_doc.execution.serper_intent_base_url, live_system.execution.serper_intent_base_url
        )
        live_next_url = sia.effective_serper_intent_base_url(
            saved_doc.execution.serper_intent_base_url, live_system.execution.serper_intent_base_url
        )
        live_origin_changed = sia.normalized_intent_origin(
            live_prev_url
        ) != sia.normalized_intent_origin(live_next_url)
        live_tombstone = clear_api_key or (live_origin_changed and new_key is None)
        old_slot = sia.project_serper_intent_vault_slot(
            project_id, prev_doc.serper_intent_vault_revision
        )
        new_slot = sia.project_serper_intent_vault_slot(
            project_id, saved_doc.serper_intent_vault_revision
        )
        if live_tombstone:
            if session_store is not None:
                await session_store.tombstone_in_session(session, old_slot)
                await session_store.tombstone_in_session(session, new_slot)
            audit_action = (
                "serper_intent.secret.clear" if clear_api_key else "serper_intent.secret.tombstone"
            )
        elif new_key is not None:
            assert session_store is not None
            await session_store.create_slot_in_session(session, new_slot, new_key)
            audit_action = "serper_intent.secret.set"
        else:
            return
        await record_project_event(
            session,
            project_id=project_id,
            actor=principal,
            action=audit_action,
            target_type="project_settings",
            target_id=str(project_id),
            detail={
                "vault_revision": saved_doc.serper_intent_vault_revision,
                "origin_changed": live_origin_changed,
            },
        )

    return _before_commit


async def update_project_serper_intent_config(
    repository: SQLiteRepository,
    secret_store: AsyncSecretStore | None,
    principal: UserPrincipal,
    project_id: UUID,
    update: sia.SerperIntentConfigUpdate,
    *,
    allow_private_endpoints: bool = True,
    account_id: UUID = DEFAULT_INSTALLATION_ACCOUNT_ID,
    rollout_state: ProjectRolloutState = ProjectRolloutState.PROJECTS_PREVIEW,
) -> sia.SerperIntentConfigResponse:
    """Atomically update project Serper intent settings and encrypted vault slot via CAS."""
    allow_priv = cache_admin.require_bool(allow_private_endpoints, "allow_private_endpoints")
    new_key = cache_admin.clean_secret(update.api_key)
    secret_mutation = new_key is not None or update.clear_api_key
    required_perms: tuple[PermissionAction, ...] = (
        (PermissionAction.SETTINGS_WRITE, PermissionAction.CREDENTIALS_MANAGE_PRIVATE)
        if secret_mutation
        else (PermissionAction.SETTINGS_WRITE,)
    )
    await _require_project_permissions(
        repository, principal, project_id, required_perms, account_id=account_id
    )
    if "base_url" in update.model_fields_set and update.base_url is not None:
        cm.validate_cache_endpoint_url(update.base_url, allow_private=allow_priv)

    svc = SettingsService(
        repository, account_id=account_id, rollout_state=rollout_state, secret_store=secret_store
    )
    current_doc, current_rev, system_doc, _sys_rev = await svc.get_project_settings_documents(
        principal, project_id
    )
    if current_rev != update.expected_revision:
        raise SettingsRevisionConflict()

    next_base_override = (
        update.base_url
        if "base_url" in update.model_fields_set
        else current_doc.execution.serper_intent_base_url
    )
    prev_url = sia.effective_serper_intent_base_url(
        current_doc.execution.serper_intent_base_url, system_doc.execution.serper_intent_base_url
    )
    next_url = sia.effective_serper_intent_base_url(
        next_base_override, system_doc.execution.serper_intent_base_url
    )
    origin_changed = sia.normalized_intent_origin(prev_url) != sia.normalized_intent_origin(
        next_url
    )
    tombstone = update.clear_api_key or (origin_changed and new_key is None)
    needs_bump = new_key is not None or tombstone
    needs_store = secret_mutation or (tombstone and secret_store is not None)
    session_store = _require_session_secret_store(secret_store) if needs_store else None
    hook = (
        _make_before_commit(
            project_id=project_id,
            principal=principal,
            session_store=session_store,
            new_key=new_key,
            clear_api_key=update.clear_api_key,
        )
        if needs_bump
        else None
    )
    extra_perms: tuple[PermissionAction, ...] = (
        (PermissionAction.CREDENTIALS_MANAGE_PRIVATE,) if secret_mutation else ()
    )
    try:
        await svc.update_project_settings(
            principal,
            project_id,
            sm.ProjectSettingsUpdate(
                expected_revision=update.expected_revision,
                execution=_build_execution_patch(update),
            ),
            bump_serper_intent_vault_revision=needs_bump,
            serper_intent_vault_origin_action=_resolve_origin_action(
                tombstone=tombstone, has_new_key=new_key is not None
            ),
            extra_permissions=extra_perms,
            before_commit=hook,
        )
    except SecretSlotConflict as error:
        raise SettingsConflict(
            "SETTINGS_CONFLICT",
            "the settings operation conflicts with existing data",
        ) from error

    saved_doc, saved_rev, saved_system, saved_sys_rev = await svc.get_project_settings_documents(
        principal, project_id
    )
    return await _build_config_response(
        project_id=project_id,
        project_doc=saved_doc,
        project_revision=saved_rev,
        system_doc=saved_system,
        system_revision=saved_sys_rev,
        secret_store=secret_store,
    )


def _sanitize_model(raw: str | None, *, secrets: tuple[str | None, ...], fallback: str) -> str:
    if not raw:
        return fallback
    cleaned = cache_admin.sanitize_detail(raw, secrets=secrets, fallback=fallback)
    return cleaned[:_MAX_MODEL_CHARS].rstrip() if cleaned == raw else fallback


async def test_project_serper_intent_connection(
    repository: SQLiteRepository,
    secret_store: AsyncSecretStore | None,
    principal: UserPrincipal,
    project_id: UUID,
    request: sia.SerperIntentTestRequest,
    *,
    allow_private_endpoints: bool = True,
    http_client: httpx.AsyncClient | None = None,
    account_id: UUID = DEFAULT_INSTALLATION_ACCOUNT_ID,
    rollout_state: ProjectRolloutState = ProjectRolloutState.PROJECTS_PREVIEW,
) -> sia.SerperIntentTestResponse:
    """Run an ephemeral SSRF-safe live probe of the project's Serper intent classifier."""
    allow_priv = cache_admin.require_bool(allow_private_endpoints, "allow_private_endpoints")
    inline_key = cache_admin.clean_secret(request.api_key)
    required_perms: tuple[PermissionAction, ...] = (
        (PermissionAction.SETTINGS_WRITE, PermissionAction.CREDENTIALS_MANAGE_PRIVATE)
        if inline_key is not None
        else (PermissionAction.SETTINGS_WRITE,)
    )
    await _require_project_permissions(
        repository, principal, project_id, required_perms, account_id=account_id
    )

    svc = SettingsService(
        repository, account_id=account_id, rollout_state=rollout_state, secret_store=secret_store
    )
    project_doc, _proj_rev, system_doc, _sys_rev = await svc.get_project_settings_documents(
        principal, project_id
    )
    effective_policy = sm.resolve_serper_intent_policy(system=system_doc, project=project_doc)
    raw_url = (
        request.base_url
        if request.base_url is not None
        else sia.effective_serper_intent_base_url(
            project_doc.execution.serper_intent_base_url,
            system_doc.execution.serper_intent_base_url,
        )
    )
    model = request.model if request.model is not None else effective_policy.model
    min_confidence = (
        request.min_confidence
        if request.min_confidence is not None
        else effective_policy.min_confidence
    )
    timeout_ms = (
        request.timeout_ms if request.timeout_ms is not None else effective_policy.timeout_ms
    )

    t0 = time.perf_counter()
    resolved_key: str | None = None
    try:
        valid_url = cm.validate_cache_endpoint_url(raw_url, allow_private=allow_priv)
    except ValueError as exc:
        elapsed = round(max(0.0, (time.perf_counter() - t0) * 1000.0), 2)
        return sia.SerperIntentTestResponse(
            ok=False,
            latency_ms=elapsed,
            detail=cache_admin.sanitize_detail(
                str(exc), secrets=(inline_key,), fallback="Invalid classifier endpoint URL"
            ),
            selected_search_type=None,
            confidence=None,
            model=_sanitize_model(model, secrets=(inline_key,), fallback=effective_policy.model),
            tested_at=datetime.now(UTC),
        )
    if valid_url is None:
        elapsed = round(max(0.0, (time.perf_counter() - t0) * 1000.0), 2)
        return sia.SerperIntentTestResponse(
            ok=False,
            latency_ms=elapsed,
            detail="Classifier base URL is required",
            selected_search_type=None,
            confidence=None,
            model=_sanitize_model(model, secrets=(inline_key,), fallback=effective_policy.model),
            tested_at=datetime.now(UTC),
        )

    resolved_key = await resolve_probe_serper_intent_secret(
        inline_key,
        secret_store,
        project_id=project_id,
        project_doc=project_doc,
        system_doc=system_doc,
        target_url=valid_url,
    )
    classifier = SearchIntentClassifier(
        base_url=valid_url,
        api_key=resolved_key,
        client=http_client,
        allow_private_endpoints=allow_priv,
    )
    try:
        decision = await classifier.classify(
            query=request.query,
            model=model,
            min_confidence=min_confidence,
            timeout_ms=timeout_ms,
        )
    finally:
        await classifier.aclose()

    elapsed = round(max(0.0, (time.perf_counter() - t0) * 1000.0), 2)
    secrets = (inline_key, resolved_key)
    if decision.fallback_reason is None:
        ok = True
        raw_detail = (
            f"Classifier ready (selected {decision.search_type}, "
            f"confidence {decision.confidence:.2f})"
        )
    elif decision.fallback_reason == "low_confidence":
        ok = True
        raw_detail = (
            f"Classifier reachable (fallback to search: confidence "
            f"{decision.confidence:.2f} below {min_confidence:.2f})"
        )
    else:
        ok = False
        raw_detail = f"Classifier probe failed ({decision.fallback_reason})"

    return sia.SerperIntentTestResponse(
        ok=ok,
        latency_ms=elapsed,
        detail=cache_admin.sanitize_detail(
            raw_detail,
            secrets=secrets,
            fallback="Classifier probe succeeded" if ok else "Classifier probe failed",
        ),
        selected_search_type=decision.search_type if ok else None,
        confidence=decision.confidence if ok else None,
        model=_sanitize_model(decision.model, secrets=secrets, fallback=model),
        tested_at=datetime.now(UTC),
    )


__all__ = [
    "get_project_serper_intent_config",
    "resolve_probe_serper_intent_secret",
    "resolve_runtime_serper_intent_secret",
    "test_project_serper_intent_connection",
    "update_project_serper_intent_config",
]
