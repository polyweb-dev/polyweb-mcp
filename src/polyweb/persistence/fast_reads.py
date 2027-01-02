"""Single-hop synchronous SQLite read queries for latency-critical paths.

Each function accepts an already-open ``sqlite3.Connection`` (running inside
:meth:`~polyweb.persistence.sqlite_fast.SQLiteFastExecutor.read`) and executes
only live, uncached SQL reads using the canonical schema and indexes. Running
a logical snapshot in one thread handoff eliminates dozens of per-statement
``aiosqlite`` queue round-trips while keeping 100% live database truth on
every request.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from functools import lru_cache
from typing import Any
from uuid import UUID

from polyweb.models.contracts import HealthStatus, ProviderHealth, QuotaSnapshot, QuotaSource
from polyweb.models.credentials import (
    CredentialAuthMode,
    CredentialOperation,
)
from polyweb.models.model_registry import MODELS_NAMESPACE
from polyweb.models.project_permissions import effective_project_permissions
from polyweb.models.projects import (
    API_KEY_ACTIONS,
    API_KEY_SCOPES,
    CredentialInstanceRead,
    CredentialOwnerScope,
    HumanPrincipal,
    PermissionAction,
    ProjectApiKeyPrincipal,
    ProjectContext,
    ProjectStatus,
)
from polyweb.models.schema_enums import OAuthGrantStatus, PoolStatus, UpstreamScope
from polyweb.models.users import UserPrincipal
from polyweb.persistence.api_keys import StoredApiKey
from polyweb.persistence.bindings import StoredBinding
from polyweb.persistence.oauth_grants import oauth_secret_slot
from polyweb.persistence.pools import StoredAllocation, StoredPool, StoredPoolLink
from polyweb.persistence.settings import StoredSettings
from polyweb.persistence.timestamps import parse_optional_timestamp, parse_timestamp

_ENCRYPTED_SECRET_PREFIX = "secret.enc:"
_TOMBSTONE_PREFIX = "secret.deleted:"


def _decode_json_dict(raw: str | None) -> dict[str, Any]:
    if not raw or raw == "{}":
        return {}
    try:
        value = json.loads(raw)
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


@lru_cache(maxsize=256)
def _decode_json_list_str(raw: str | None) -> frozenset[str]:
    if not raw or raw == "[]":
        return frozenset()
    try:
        value = json.loads(raw)
    except ValueError:
        return frozenset()
    if not isinstance(value, list):
        return frozenset()
    return frozenset(str(item) for item in value)


@lru_cache(maxsize=256)
def _decode_operations(raw: str | None) -> frozenset[CredentialOperation]:
    operations: set[CredentialOperation] = set()
    for item in _decode_json_list_str(raw):
        try:
            operations.add(CredentialOperation(item))
        except ValueError:
            continue
    return frozenset(operations)


def _decode_constraints(raw: str) -> tuple[list[dict[str, Any]], bool]:
    if raw == "[]":
        return [], True
    try:
        value = json.loads(raw)
    except ValueError:
        return [], False
    if not isinstance(value, list):
        return [], False
    entries: list[dict[str, Any]] = []
    for item in value:
        if not isinstance(item, dict):
            return [], False
        entries.append(item)
    return entries, True


def _row_to_binding(row: sqlite3.Row) -> StoredBinding:
    return StoredBinding(
        id=UUID(row["id"]),
        project_id=UUID(row["project_id"]),
        credential_id=UUID(row["credential_id"]),
        credential_scope=CredentialOwnerScope(row["credential_scope"]),
        route_label=row["route_label"],
        enabled_operations=_decode_operations(row["enabled_operations"]),
        priority=int(row["priority"]),
        overrides=_decode_json_dict(row["overrides"]),
        created_by=UUID(row["created_by"]),
        created_at=parse_timestamp(row["created_at"]),
        updated_at=parse_timestamp(row["updated_at"]),
        version=int(row["version"]),
    )


def _row_to_credential(row: sqlite3.Row) -> CredentialInstanceRead:
    owner_project = row["owner_project_id"]
    return CredentialInstanceRead.model_construct(
        id=UUID(row["id"]),
        provider_type=row["provider_type"],
        owner_scope=CredentialOwnerScope(row["owner_scope"]),
        owner_project_id=UUID(owner_project) if owner_project else None,
        label=row["label"],
        auth_mode=row["auth_mode"],
        generation=int(row["generation"]),
        status=row["status"],
    )


def _api_key_permissions(
    principal: ProjectApiKeyPrincipal, project_id: UUID
) -> frozenset[PermissionAction]:
    if principal.project_id != project_id:
        return frozenset()
    actions: set[PermissionAction] = set()
    for scope in principal.scopes:
        try:
            action = PermissionAction(scope)
        except ValueError:
            continue
        if action in API_KEY_ACTIONS:
            actions.add(action)
    return frozenset(actions)


# ------------------------------------------------------------------ auth reads


def read_jwt_principal_sync(
    conn: sqlite3.Connection,
    *,
    family_id: UUID,
    user_id: UUID,
    now: datetime,
) -> UserPrincipal | None:
    """Verify one JWT session family and active user in a single joined query."""

    row = conn.execute(
        """
        SELECT u.id, u.email, u.is_active, u.is_verified,
               s.expires_at, s.revoked_at
        FROM auth_sessions s
        JOIN user u ON u.id = s.user_id
        WHERE s.id = ? AND s.user_id = ?
        """,
        (str(family_id), str(user_id)),
    ).fetchone()
    if row is None or row["revoked_at"] is not None or not row["is_active"]:
        return None
    if parse_timestamp(row["expires_at"]) <= now:
        return None
    return UserPrincipal.model_construct(
        id=UUID(row["id"]),
        email=row["email"],
        session_id=family_id,
        is_active=bool(row["is_active"]),
        is_verified=bool(row["is_verified"]),
    )


def _row_to_stored_api_key(row: sqlite3.Row) -> StoredApiKey:
    return StoredApiKey(
        id=UUID(row["id"]),
        project_id=UUID(row["project_id"]),
        label=row["label"],
        prefix=row["prefix"],
        verifier_digest=row["verifier_digest"],
        scopes=_decode_json_list_str(row["scopes"]),
        created_by=UUID(row["created_by"]),
        created_at=parse_timestamp(row["created_at"]),
        expires_at=parse_optional_timestamp(row["expires_at"]),
        revoked_at=parse_optional_timestamp(row["revoked_at"]),
        last_used_at=parse_optional_timestamp(row["last_used_at"]),
        rotated_from_id=UUID(row["rotated_from_id"]) if row["rotated_from_id"] else None,
        version=int(row["version"]),
    )


def read_api_key_auth_sync(
    conn: sqlite3.Connection,
    *,
    prefix: str,
    account_id: UUID,
) -> tuple[StoredApiKey | None, bool]:
    """Fetch one project API key and its installation reachability in one query."""

    row = conn.execute(
        """
        SELECT k.id, k.project_id, k.label, k.prefix, k.verifier_digest, k.scopes,
               k.created_by, k.created_at, k.expires_at, k.revoked_at,
               k.last_used_at, k.rotated_from_id, k.version,
               CASE WHEN p.id IS NOT NULL AND a.status = 'active' THEN 1 ELSE 0 END AS reachable
        FROM project_api_keys k
        LEFT JOIN projects p ON p.id = k.project_id AND p.account_id = ?
        LEFT JOIN accounts a ON a.id = p.account_id
        WHERE k.prefix = ?
        """,
        (str(account_id), prefix),
    ).fetchone()
    if row is None:
        return None, False
    return _row_to_stored_api_key(row), bool(row["reachable"])


def read_api_key_by_id_sync(
    conn: sqlite3.Connection,
    *,
    project_id: UUID,
    api_key_id: UUID,
) -> StoredApiKey | None:
    """Fetch one stored project API key by ``(project_id, api_key_id)``."""

    row = conn.execute(
        """
        SELECT id, project_id, label, prefix, verifier_digest, scopes,
               created_by, created_at, expires_at, revoked_at,
               last_used_at, rotated_from_id, version
        FROM project_api_keys
        WHERE id = ? AND project_id = ?
        """,
        (str(api_key_id), str(project_id)),
    ).fetchone()
    return None if row is None else _row_to_stored_api_key(row)


# ----------------------------------------------------------- context & boundary


def read_project_context_sync(
    conn: sqlite3.Connection,
    *,
    account_id: UUID,
    project_id: UUID,
    principal: HumanPrincipal | ProjectApiKeyPrincipal,
    reverify_api_key: bool = False,
    now: datetime | None = None,
) -> tuple[ProjectContext | None, ProjectStatus | None]:
    """Resolve live project context and status in one or two indexed queries."""

    if isinstance(principal, ProjectApiKeyPrincipal):
        if principal.project_id != project_id:
            return None, None
        if reverify_api_key:
            row = conn.execute(
                """
                SELECT k.scopes, k.revoked_at, k.expires_at,
                       a.status AS account_status, p.status AS project_status
                FROM project_api_keys k
                JOIN projects p ON p.id = k.project_id AND p.account_id = ?
                JOIN accounts a ON a.id = p.account_id
                WHERE k.id = ? AND k.project_id = ?
                """,
                (str(account_id), str(principal.api_key_id), str(project_id)),
            ).fetchone()
            if row is None or row["account_status"] != "active" or row["revoked_at"] is not None:
                return None, None
            expires_at = parse_optional_timestamp(row["expires_at"])
            if expires_at is not None and expires_at <= (now or datetime.now(UTC)):
                return None, None
            principal = ProjectApiKeyPrincipal.model_construct(
                api_key_id=principal.api_key_id,
                project_id=project_id,
                scopes=_decode_json_list_str(row["scopes"]) & API_KEY_SCOPES,
            )
            project_status = row["project_status"]
        else:
            row = conn.execute(
                """
                SELECT a.status AS account_status, p.status AS project_status
                FROM accounts a
                JOIN projects p ON p.account_id = a.id
                WHERE a.id = ? AND p.id = ?
                """,
                (str(account_id), str(project_id)),
            ).fetchone()
            if row is None or row["account_status"] != "active":
                return None, None
            project_status = row["project_status"]
        context = ProjectContext.model_construct(
            account_id=account_id,
            project_id=project_id,
            principal=principal,
            effective_permissions=_api_key_permissions(principal, project_id),
            policy_revision=1,
        )
        return context, ProjectStatus(project_status)

    row = conn.execute(
        """
        SELECT a.status AS account_status,
               p.status AS project_status,
               u.is_active AS user_active,
               m.status AS member_status,
               m.version AS member_version,
               m.permissions AS member_permissions
        FROM accounts a
        JOIN projects p ON p.account_id = a.id
        JOIN user u ON u.id = ?
        JOIN project_memberships m ON m.project_id = p.id AND m.user_id = u.id
        WHERE a.id = ? AND p.id = ?
        """,
        (str(principal.user_id), str(account_id), str(project_id)),
    ).fetchone()
    if (
        row is None
        or row["account_status"] != "active"
        or not row["user_active"]
        or row["member_status"] != "active"
    ):
        return None, None
    role_rows = conn.execute(
        """
        SELECT role_key, version
        FROM project_role_assignments
        WHERE project_id = ? AND user_id = ?
        """,
        (str(project_id), str(principal.user_id)),
    ).fetchall()
    permissions = frozenset(
        PermissionAction(action)
        for action in effective_project_permissions(
            (str(item["role_key"]) for item in role_rows),
            int(row["member_permissions"] or 0),
        )
    )
    policy_revision = max([int(row["member_version"]), *(int(r["version"]) for r in role_rows), 1])
    context = ProjectContext.model_construct(
        account_id=account_id,
        project_id=project_id,
        principal=principal,
        effective_permissions=permissions,
        policy_revision=policy_revision,
    )
    return context, ProjectStatus(row["project_status"])


def _decode_strict_settings_dict(raw: str) -> dict[str, Any]:
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError("stored settings document must be a JSON object")
    return value


def _read_trace_settings_sync(
    conn: sqlite3.Connection, *, project_id: UUID, namespace: str
) -> tuple[
    StoredSettings | None,
    StoredSettings | None,
    StoredSettings | None,
    StoredSettings | None,
    bool,
]:
    """Read raw project/system ``settings`` and ``models`` rows in one query; mark errors."""

    try:
        rows = conn.execute(
            """
            SELECT 'project' AS scope, namespace, schema_version, overrides AS doc, revision
            FROM project_settings
            WHERE project_id = ? AND namespace IN (?, ?)
            UNION ALL
            SELECT 'system' AS scope, namespace, schema_version, document AS doc, revision
            FROM system_settings
            WHERE namespace IN (?, ?)
            """,
            (str(project_id), namespace, MODELS_NAMESPACE, namespace, MODELS_NAMESPACE),
        ).fetchall()
        by_key: dict[tuple[str, str], StoredSettings] = {}
        for row in rows:
            ns = str(row["namespace"])
            by_key[(str(row["scope"]), ns)] = StoredSettings(
                namespace=ns,
                schema_version=int(row["schema_version"]),
                document=_decode_strict_settings_dict(str(row["doc"])),
                revision=int(row["revision"]),
            )
        return (
            by_key.get(("project", namespace)),
            by_key.get(("system", namespace)),
            by_key.get(("project", MODELS_NAMESPACE)),
            by_key.get(("system", MODELS_NAMESPACE)),
            False,
        )
    except Exception:
        return None, None, None, None, True


@dataclass(frozen=True, slots=True)
class FastBoundaryRead:
    """Single-hop execution boundary snapshot for human or API-key principals."""

    context: ProjectContext | None
    project_status: ProjectStatus | None
    stored_api_key: StoredApiKey | None
    project_settings: StoredSettings | None
    system_settings: StoredSettings | None
    settings_failed: bool = False
    project_models_settings: StoredSettings | None = None
    system_models_settings: StoredSettings | None = None


def read_execution_boundary_sync(
    conn: sqlite3.Connection,
    *,
    account_id: UUID,
    project_id: UUID,
    principal: HumanPrincipal,
    with_policy: bool,
    settings_namespace: str,
) -> FastBoundaryRead:
    """Resolve live human project context, status, and optional trace settings in one hop."""

    context, status = read_project_context_sync(
        conn, account_id=account_id, project_id=project_id, principal=principal
    )
    if context is None or not with_policy or status is ProjectStatus.ARCHIVED:
        return FastBoundaryRead(context, status, None, None, None)
    proj_stored, sys_stored, proj_models, sys_models, failed = _read_trace_settings_sync(
        conn, project_id=project_id, namespace=settings_namespace
    )
    return FastBoundaryRead(
        context, status, None, proj_stored, sys_stored, failed, proj_models, sys_models
    )


def read_api_key_boundary_sync(
    conn: sqlite3.Connection,
    *,
    account_id: UUID,
    principal: ProjectApiKeyPrincipal,
    requested_project_id: UUID | None,
    with_policy: bool,
    settings_namespace: str,
    now: datetime,
) -> FastBoundaryRead:
    """Resolve live API-key row, project context, status, and trace settings in one hop."""

    row = conn.execute(
        """
        SELECT k.id, k.project_id, k.label, k.prefix, k.verifier_digest, k.scopes,
               k.created_by, k.created_at, k.expires_at, k.revoked_at,
               k.last_used_at, k.rotated_from_id, k.version,
               p.status AS project_status, a.status AS account_status
        FROM project_api_keys k
        LEFT JOIN projects p ON p.id = k.project_id AND p.account_id = ?
        LEFT JOIN accounts a ON a.id = p.account_id
        WHERE k.id = ? AND k.project_id = ?
        """,
        (str(account_id), str(principal.api_key_id), str(principal.project_id)),
    ).fetchone()
    if row is None:
        return FastBoundaryRead(None, None, None, None, None)
    stored = _row_to_stored_api_key(row)
    if stored.revoked_at is not None or (
        stored.expires_at is not None and stored.expires_at <= now
    ):
        return FastBoundaryRead(None, None, stored, None, None)
    if requested_project_id is not None and requested_project_id != stored.project_id:
        return FastBoundaryRead(None, None, stored, None, None)
    if row["project_status"] is None or row["account_status"] != "active":
        return FastBoundaryRead(None, None, stored, None, None)
    live_principal = ProjectApiKeyPrincipal.model_construct(
        api_key_id=stored.id,
        project_id=stored.project_id,
        scopes=stored.scopes & API_KEY_SCOPES,
    )
    context = ProjectContext.model_construct(
        account_id=account_id,
        project_id=stored.project_id,
        principal=live_principal,
        effective_permissions=_api_key_permissions(live_principal, stored.project_id),
        policy_revision=1,
    )
    status = ProjectStatus(row["project_status"])
    if not with_policy or status is ProjectStatus.ARCHIVED:
        return FastBoundaryRead(context, status, stored, None, None)
    proj_stored, sys_stored, proj_models, sys_models, failed = _read_trace_settings_sync(
        conn, project_id=stored.project_id, namespace=settings_namespace
    )
    return FastBoundaryRead(
        context, status, stored, proj_stored, sys_stored, failed, proj_models, sys_models
    )


# --------------------------------------------------- runtime settings & health


def read_runtime_settings_sync(conn: sqlite3.Connection, keys: Sequence[str]) -> dict[str, str]:
    """Read raw JSON strings for ``keys`` from ``runtime_settings`` in one query."""

    unique = list(dict.fromkeys(keys))
    if not unique:
        return {}
    placeholders = ",".join("?" for _ in unique)
    rows = conn.execute(
        f"SELECT key, value_json FROM runtime_settings WHERE key IN ({placeholders})",
        unique,
    ).fetchall()
    return {str(row["key"]): str(row["value_json"]) for row in rows}


def _health_from_row(row: sqlite3.Row) -> ProviderHealth:
    return ProviderHealth.model_construct(
        provider=str(row["provider"]),
        status=HealthStatus(str(row["status"])),
        checked_at=datetime.fromisoformat(str(row["checked_at"])),
        message=row["message"],
    )


def _newer_health(
    first: tuple[str, int, ProviderHealth] | None,
    second: tuple[str, int, ProviderHealth] | None,
) -> ProviderHealth | None:
    if first is None:
        return second[2] if second is not None else None
    if second is None:
        return first[2]
    return first[2] if (first[0], first[1]) >= (second[0], second[1]) else second[2]


def read_health_batch_sync(
    conn: sqlite3.Connection,
    entries: Sequence[tuple[UUID, str, UUID]],
) -> dict[UUID, ProviderHealth]:
    """Read newest credential-or-shared health per binding using the composite index."""

    if not entries:
        return {}
    if len(entries) == 1:
        binding_id, provider, credential_id = entries[0]
        row = conn.execute(
            """
            SELECT id, provider, status, checked_at, message FROM (
                SELECT id, provider, status, checked_at, message
                FROM provider_health
                WHERE provider = ? AND credential_id = ?
                ORDER BY checked_at DESC, id DESC
                LIMIT 1
            )
            UNION ALL
            SELECT id, provider, status, checked_at, message FROM (
                SELECT id, provider, status, checked_at, message
                FROM provider_health
                WHERE provider = ? AND credential_id IS NULL
                ORDER BY checked_at DESC, id DESC
                LIMIT 1
            )
            ORDER BY checked_at DESC, id DESC
            LIMIT 1
            """,
            (provider, str(credential_id), provider),
        ).fetchone()
        return {binding_id: _health_from_row(row)} if row is not None else {}
    shared: dict[str, tuple[str, int, ProviderHealth]] = {}
    for provider in sorted({prov for _, prov, _ in entries}):
        row = conn.execute(
            """
            SELECT id, provider, status, checked_at, message
            FROM provider_health
            WHERE provider = ? AND credential_id IS NULL
            ORDER BY checked_at DESC, id DESC
            LIMIT 1
            """,
            (provider,),
        ).fetchone()
        if row is not None:
            shared[provider] = (str(row["checked_at"]), int(row["id"]), _health_from_row(row))

    result: dict[UUID, ProviderHealth] = {}
    seen_creds: dict[tuple[str, str], tuple[str, int, ProviderHealth] | None] = {}
    for binding_id, provider, credential_id in entries:
        ckey = (provider, str(credential_id))
        if ckey not in seen_creds:
            row = conn.execute(
                """
                SELECT id, provider, status, checked_at, message
                FROM provider_health
                WHERE provider = ? AND credential_id = ?
                ORDER BY checked_at DESC, id DESC
                LIMIT 1
                """,
                ckey,
            ).fetchone()
            seen_creds[ckey] = (
                (str(row["checked_at"]), int(row["id"]), _health_from_row(row))
                if row is not None
                else None
            )
        chosen = _newer_health(seen_creds[ckey], shared.get(provider))
        if chosen is not None:
            result[binding_id] = chosen
    return result


# -------------------------------------------------------- execution plan read


@dataclass(frozen=True, slots=True)
class FastPlanSnapshot:
    """Complete single-hop snapshot for candidate ranking and routing policy."""

    context: ProjectContext | None
    project_status: ProjectStatus | None
    bindings: list[StoredBinding]
    project_max_concurrency: int | None
    usable_credentials: dict[UUID, CredentialInstanceRead]
    order_overrides: dict[str, Any]
    keyless_providers: set[str]
    runtime_settings: dict[str, str]
    health: dict[UUID, ProviderHealth]
    prefetched_leg: FastLegSnapshot | None = None
    prefetched_legs: dict[UUID, FastLegSnapshot] | None = None
    inactive_pool_credentials: frozenset[UUID] = frozenset()


def _prefetch_single_leg_sync(
    conn: sqlite3.Connection,
    *,
    context: ProjectContext,
    status: ProjectStatus | None,
    account_id: UUID,
    project_id: UUID,
    binding: StoredBinding,
    credential: CredentialInstanceRead,
    permitted: frozenset[CredentialOperation],
    operation: CredentialOperation,
    runtime_settings: dict[str, str],
    slot_info: tuple[str | None, int | None, bool],
) -> FastLegSnapshot:
    """Complete leg snapshot for a single matched binding on the open read connection."""

    link, pool, allocation = _read_pool_placement_sync(
        conn,
        account_id=account_id,
        project_id=project_id,
        credential_id=credential.id,
        operation=operation,
    )
    slot_name, token_gen, oauth_ok = slot_info
    quota = _latest_quota_sync(
        conn,
        provider=credential.provider_type,
        pool_id=pool.id if pool is not None else None,
        credential_id=credential.id,
        credential_generation=credential.generation,
    )
    return FastLegSnapshot(
        context=context,
        project_status=status,
        binding=binding,
        credential=credential,
        permitted_operations=permitted,
        pool_link=link,
        pool=pool,
        allocation=allocation,
        oauth_token_generation=token_gen,
        oauth_connected=oauth_ok,
        secret_slot_name=slot_name,
        runtime_settings=runtime_settings,
        quota=quota,
    )


def _prefetch_plan_legs_sync(
    conn: sqlite3.Connection,
    *,
    targets: Sequence[StoredBinding],
    context: ProjectContext,
    status: ProjectStatus | None,
    account_id: UUID,
    project_id: UUID,
    usable: dict[UUID, CredentialInstanceRead],
    permitted_map: dict[UUID, frozenset[CredentialOperation]],
    operation: CredentialOperation,
    runtime_settings: dict[str, str],
    slot_infos: dict[UUID, tuple[str | None, int | None, bool]],
) -> dict[UUID, FastLegSnapshot] | None:
    if not targets:
        return None
    result: dict[UUID, FastLegSnapshot] = {}
    for target in targets:
        cred = usable[target.credential_id]
        result[target.id] = _prefetch_single_leg_sync(
            conn,
            context=context,
            status=status,
            account_id=account_id,
            project_id=project_id,
            binding=target,
            credential=cred,
            permitted=permitted_map[cred.id],
            operation=operation,
            runtime_settings=runtime_settings,
            slot_info=slot_infos[target.id],
        )
    return result


def _extract_usable_from_joined_rows(
    rows: Sequence[sqlite3.Row],
    *,
    account_str: str,
    project_str: str,
    operation: CredentialOperation,
) -> tuple[
    list[StoredBinding],
    dict[UUID, CredentialInstanceRead],
    dict[UUID, frozenset[CredentialOperation]],
]:
    bindings: list[StoredBinding] = []
    usable: dict[UUID, CredentialInstanceRead] = {}
    permitted_map: dict[UUID, frozenset[CredentialOperation]] = {}
    for row in rows:
        binding = _row_to_binding(row)
        bindings.append(binding)
        if operation not in binding.enabled_operations:
            continue
        if row["c_id"] is None or row["c_account_id"] != account_str or row["c_status"] != "active":
            continue
        scope = row["c_owner_scope"]
        if scope == CredentialOwnerScope.PROJECT.value:
            if row["c_owner_project_id"] != project_str:
                continue
            permitted: frozenset[CredentialOperation] = frozenset(CredentialOperation)
        elif scope == CredentialOwnerScope.SYSTEM.value:
            if row["grant_ops"] is None:
                continue
            permitted = _decode_operations(row["grant_ops"])
            if operation not in permitted:
                continue
        else:
            continue
        owner_project = row["c_owner_project_id"]
        cred = CredentialInstanceRead.model_construct(
            id=UUID(row["c_id"]),
            provider_type=row["c_provider_type"],
            owner_scope=CredentialOwnerScope(scope),
            owner_project_id=UUID(owner_project) if owner_project else None,
            label=row["c_label"],
            auth_mode=row["c_auth_mode"],
            generation=int(row["c_generation"]),
            status=row["c_status"],
        )
        usable[cred.id] = cred
        permitted_map[cred.id] = permitted
    return bindings, usable, permitted_map


def _inactive_pool_credentials(
    rows: Sequence[sqlite3.Row], usable: Mapping[UUID, CredentialInstanceRead]
) -> frozenset[UUID]:
    """Return usable credential IDs linked to a missing or inactive upstream pool."""
    return frozenset(
        cid
        for row in rows
        if row["c_id"] is not None
        and (cid := UUID(row["c_id"])) in usable
        and row["l_pool_id"] is not None
        and row["p_status"] != PoolStatus.ACTIVE.value
    )


def read_execution_plan_sync(
    conn: sqlite3.Connection,
    *,
    account_id: UUID,
    project_id: UUID,
    principal: HumanPrincipal | ProjectApiKeyPrincipal,
    operation: CredentialOperation,
    provider_filter: frozenset[str] | None,
    order_namespace: str,
    prefetch_single_leg: bool = False,
    prefetch_all_legs: bool = False,
) -> FastPlanSnapshot:
    """Load live context, bindings, project cap, credentials, order, settings, and health."""

    now = datetime.now(UTC)
    context, status = read_project_context_sync(
        conn,
        account_id=account_id,
        project_id=project_id,
        principal=principal,
        reverify_api_key=True,
        now=now,
    )
    if context is None or status is ProjectStatus.ARCHIVED:
        return FastPlanSnapshot(context, status, [], None, {}, {}, set(), {}, {})

    pid = str(project_id)
    acct = str(account_id)
    if provider_filter is not None:
        provs = sorted(provider_filter)
        if not provs:
            return FastPlanSnapshot(context, status, [], None, {}, {}, set(), {}, {})
        p_ph = ",".join("?" for _ in provs)
        binding_rows = conn.execute(
            f"""
            SELECT b.id, b.project_id, b.credential_id, b.credential_scope, b.route_label,
                   b.enabled_operations, b.priority, b.overrides, b.created_by,
                   b.created_at, b.updated_at, b.version,
                   c.id AS c_id, c.account_id AS c_account_id, c.provider_type AS c_provider_type,
                   c.owner_scope AS c_owner_scope, c.owner_project_id AS c_owner_project_id,
                   c.label AS c_label, c.auth_mode AS c_auth_mode,
                   c.generation AS c_generation, c.status AS c_status,
                   g.permitted_operations AS grant_ops,
                   l.pool_id AS l_pool_id, p.status AS p_status
            FROM project_provider_bindings b
            JOIN provider_credentials c ON c.id = b.credential_id
            LEFT JOIN credential_project_grants g
                   ON g.credential_id = c.id AND g.project_id = b.project_id
            LEFT JOIN credential_pool_links l
                   ON l.credential_id = c.id AND l.operation_scope = ?
            LEFT JOIN upstream_quota_pools p
                   ON p.id = l.pool_id AND p.account_id = ?
            WHERE b.project_id = ? AND c.provider_type IN ({p_ph})
            ORDER BY b.priority, b.route_label, b.id
            """,
            (operation.value, acct, pid, *provs),
        ).fetchall()
    else:
        binding_rows = conn.execute(
            """
            SELECT b.id, b.project_id, b.credential_id, b.credential_scope, b.route_label,
                   b.enabled_operations, b.priority, b.overrides, b.created_by,
                   b.created_at, b.updated_at, b.version,
                   c.id AS c_id, c.account_id AS c_account_id, c.provider_type AS c_provider_type,
                   c.owner_scope AS c_owner_scope, c.owner_project_id AS c_owner_project_id,
                   c.label AS c_label, c.auth_mode AS c_auth_mode,
                   c.generation AS c_generation, c.status AS c_status,
                   g.permitted_operations AS grant_ops,
                   l.pool_id AS l_pool_id, p.status AS p_status
            FROM project_provider_bindings b
            LEFT JOIN provider_credentials c ON c.id = b.credential_id
            LEFT JOIN credential_project_grants g
                   ON g.credential_id = c.id AND g.project_id = b.project_id
            LEFT JOIN credential_pool_links l
                   ON l.credential_id = c.id AND l.operation_scope = ?
            LEFT JOIN upstream_quota_pools p
                   ON p.id = l.pool_id AND p.account_id = ?
            WHERE b.project_id = ?
            ORDER BY b.priority, b.route_label, b.id
            """,
            (operation.value, acct, pid),
        ).fetchall()

    bindings, usable, permitted_map = _extract_usable_from_joined_rows(
        binding_rows,
        account_str=acct,
        project_str=pid,
        operation=operation,
    )
    inactive_pools = _inactive_pool_credentials(binding_rows, usable)

    cap_row = conn.execute(
        """
        SELECT MIN(max_concurrency)
        FROM project_pool_allocations
        WHERE project_id = ? AND max_concurrency IS NOT NULL
        """,
        (pid,),
    ).fetchone()
    project_cap = int(cap_row[0]) if cap_row is not None and cap_row[0] is not None else None

    matched_bindings = [
        b for b in bindings if operation in b.enabled_operations and b.credential_id in usable
    ]
    distinct_providers = {usable[b.credential_id].provider_type for b in matched_bindings}
    if len(distinct_providers) > 1:
        order_row = conn.execute(
            "SELECT overrides FROM project_settings WHERE project_id = ? AND namespace = ?",
            (pid, order_namespace),
        ).fetchone()
        order_overrides = _decode_json_dict(order_row["overrides"]) if order_row is not None else {}

        keyless_rows = conn.execute(
            """
            SELECT c.provider_type
            FROM provider_credentials c
            JOIN project_provider_bindings b ON b.credential_id = c.id
            WHERE b.project_id = ? AND c.auth_mode = 'keyless' AND c.status = 'active'
            """,
            (pid,),
        ).fetchall()
        keyless_providers = {str(r["provider_type"]) for r in keyless_rows}
    else:
        order_overrides = {}
        keyless_providers = set()
    matched_entries = [
        (b.id, usable[b.credential_id].provider_type, b.credential_id) for b in matched_bindings
    ]
    setting_keys = ["routing", *(f"provider.{prov}" for _, prov, _ in matched_entries)]
    prefetch_targets = (
        matched_bindings
        if prefetch_all_legs or (prefetch_single_leg and len(matched_bindings) == 1)
        else []
    )
    slot_infos: dict[UUID, tuple[str | None, int | None, bool]] = {}
    for target in prefetch_targets:
        info = _read_credential_slot_info(conn, usable[target.credential_id], now=now)
        slot_infos[target.id] = info
        if info[0] is not None:
            setting_keys.extend((_TOMBSTONE_PREFIX + info[0], _ENCRYPTED_SECRET_PREFIX + info[0]))
    runtime_settings = read_runtime_settings_sync(conn, setting_keys)
    health = read_health_batch_sync(conn, matched_entries)

    prefetched_legs = _prefetch_plan_legs_sync(
        conn,
        targets=prefetch_targets,
        context=context,
        status=status,
        account_id=account_id,
        project_id=project_id,
        usable=usable,
        permitted_map=permitted_map,
        operation=operation,
        runtime_settings=runtime_settings,
        slot_infos=slot_infos,
    )
    prefetched_leg = (
        next(iter(prefetched_legs.values()))
        if prefetched_legs is not None and len(prefetched_legs) == 1
        else None
    )

    return FastPlanSnapshot(
        context=context,
        project_status=status,
        bindings=bindings,
        project_max_concurrency=project_cap,
        usable_credentials=usable,
        order_overrides=order_overrides,
        keyless_providers=keyless_providers,
        runtime_settings=runtime_settings,
        health=health,
        prefetched_leg=prefetched_leg,
        prefetched_legs=prefetched_legs,
        inactive_pool_credentials=inactive_pools,
    )


# ----------------------------------------------------------- leg resolution read


@dataclass(frozen=True, slots=True)
class FastLegSnapshot:
    """Complete single-hop snapshot for resolving one execution leg + quota."""

    context: ProjectContext | None
    project_status: ProjectStatus | None
    binding: StoredBinding | None
    credential: CredentialInstanceRead | None
    permitted_operations: frozenset[CredentialOperation]
    pool_link: StoredPoolLink | None
    pool: StoredPool | None
    allocation: StoredAllocation | None
    oauth_token_generation: int | None
    oauth_connected: bool
    secret_slot_name: str | None
    runtime_settings: dict[str, str]
    quota: QuotaSnapshot | None


def _row_to_quota_snapshot(row: sqlite3.Row) -> QuotaSnapshot:
    return QuotaSnapshot.model_construct(
        provider=str(row["provider"]),
        source=QuotaSource(str(row["source"])),
        remaining=Decimal(row["remaining"]) if row["remaining"] is not None else None,
        limit=Decimal(row["limit_units"]) if row["limit_units"] is not None else None,
        reset_at=parse_optional_timestamp(row["reset_at"]),
        observed_at=parse_timestamp(row["observed_at"]),
        unit_kind=row["unit_kind"],
        display_unit=row["display_unit"],
        metadata=_decode_json_dict(row["metadata"]),
    )


def is_active_scrapecreators_key_exhaustion(
    snapshot: QuotaSnapshot, credential_generation: int | None
) -> bool:
    """Return True when ``snapshot`` is an active per-key 402 lockout for this generation."""

    meta = snapshot.metadata
    if (
        snapshot.remaining != Decimal("0")
        or meta.get("scope") != "key"
        or meta.get("exhaustion") is not True
    ):
        return False
    stored_gen = meta.get("credential_generation")
    return not (
        credential_generation is not None
        and isinstance(stored_gen, int)
        and not isinstance(stored_gen, bool)
        and stored_gen != credential_generation
    )


def _latest_quota_sync(
    conn: sqlite3.Connection,
    *,
    provider: str,
    pool_id: UUID | None,
    credential_id: UUID | None,
    credential_generation: int | None = None,
) -> QuotaSnapshot | None:
    if provider == "scrapecreators" and credential_id is not None and pool_id is not None:
        key_row = conn.execute(
            """
            SELECT provider, source, remaining, limit_units, reset_at,
                   observed_at, unit_kind, display_unit, metadata
            FROM quota_snapshots
            WHERE provider = ? AND credential_id = ? AND pool_id IS NULL
            ORDER BY observed_at DESC, id DESC
            LIMIT 1
            """,
            (provider, str(credential_id)),
        ).fetchone()
        if key_row is not None:
            key_snap = _row_to_quota_snapshot(key_row)
            if is_active_scrapecreators_key_exhaustion(key_snap, credential_generation):
                return key_snap
    if pool_id is not None:
        row = conn.execute(
            """
            SELECT provider, source, remaining, limit_units, reset_at,
                   observed_at, unit_kind, display_unit, metadata
            FROM quota_snapshots
            WHERE provider = ? AND pool_id = ?
            ORDER BY observed_at DESC, id DESC
            LIMIT 1
            """,
            (provider, str(pool_id)),
        ).fetchone()
    elif credential_id is not None:
        row = conn.execute(
            """
            SELECT provider, source, remaining, limit_units, reset_at,
                   observed_at, unit_kind, display_unit, metadata
            FROM quota_snapshots
            WHERE provider = ? AND credential_id = ? AND pool_id IS NULL
            ORDER BY observed_at DESC, id DESC
            LIMIT 1
            """,
            (provider, str(credential_id)),
        ).fetchone()
    else:
        row = conn.execute(
            """
            SELECT provider, source, remaining, limit_units, reset_at,
                   observed_at, unit_kind, display_unit, metadata
            FROM quota_snapshots
            WHERE provider = ? AND credential_id IS NULL AND pool_id IS NULL
            ORDER BY observed_at DESC, id DESC
            LIMIT 1
            """,
            (provider,),
        ).fetchone()
    if row is None:
        return None
    snap = _row_to_quota_snapshot(row)
    if (
        provider == "scrapecreators"
        and pool_id is None
        and snap.metadata.get("scope") == "key"
        and not is_active_scrapecreators_key_exhaustion(snap, credential_generation)
    ):
        return None
    return snap


def _decode_joined_placement(
    row: sqlite3.Row,
) -> tuple[StoredPoolLink | None, StoredPool | None, StoredAllocation | None]:
    if row["l_pool_id"] is None:
        return None, None, None
    link = StoredPoolLink(
        credential_id=UUID(row["l_credential_id"]),
        operation=CredentialOperation(row["l_operation_scope"]),
        pool_id=UUID(row["l_pool_id"]),
        provider_type=row["l_provider_type"],
        version=int(row["l_version"]),
    )
    pool: StoredPool | None = None
    if row["p_id"] is not None:
        constraints, valid = _decode_constraints(row["p_constraints"])
        pool = StoredPool(
            id=UUID(row["p_id"]),
            account_id=UUID(row["p_account_id"]),
            provider_type=row["p_provider_type"],
            upstream_scope=UpstreamScope(row["p_upstream_scope"]),
            pool_key=row["p_pool_key"],
            label=row["p_label"],
            constraints=constraints,
            max_concurrency=row["p_max_concurrency"],
            max_queued_requests=row["p_max_queued_requests"],
            native_pool_id=row["p_native_pool_id"],
            status=PoolStatus(row["p_status"]),
            version=int(row["p_version"]),
            constraints_valid=valid,
        )
    allocation: StoredAllocation | None = None
    if row["a_project_id"] is not None:
        key_pool_id = row["a_key_pool_id"]
        allocation = StoredAllocation(
            project_id=UUID(row["a_project_id"]),
            pool_id=UUID(row["a_pool_id"]),
            operation=CredentialOperation(row["a_operation_scope"]),
            base_rate=row["a_base_rate"],
            rate_window_seconds=int(row["a_rate_window_seconds"]),
            borrow_enabled=bool(row["a_borrow_enabled"]),
            max_rate=row["a_max_rate"],
            weight=int(row["a_weight"]),
            best_effort=bool(row["a_best_effort"]),
            max_concurrency=row["a_max_concurrency"],
            max_queued_requests=row["a_max_queued_requests"],
            max_queued_bytes=row["a_max_queued_bytes"],
            max_queue_wait_ms=row["a_max_queue_wait_ms"],
            granted_by=UUID(row["a_granted_by"]),
            version=int(row["a_version"]),
            key_pool_id=UUID(key_pool_id) if key_pool_id is not None else None,
            limit_scope=row["a_limit_scope"],
        )
    return link, pool, allocation


_PLACEMENT_SELECT_COLS = """
    l.credential_id AS l_credential_id, l.operation_scope AS l_operation_scope,
    l.pool_id AS l_pool_id, l.provider_type AS l_provider_type, l.version AS l_version,
    p.id AS p_id, p.account_id AS p_account_id, p.provider_type AS p_provider_type,
    p.upstream_scope AS p_upstream_scope, p.pool_key AS p_pool_key, p.label AS p_label,
    p.constraints AS p_constraints, p.max_concurrency AS p_max_concurrency,
    p.max_queued_requests AS p_max_queued_requests, p.native_pool_id AS p_native_pool_id,
    p.status AS p_status, p.version AS p_version,
    a.project_id AS a_project_id, a.pool_id AS a_pool_id,
    a.operation_scope AS a_operation_scope, a.base_rate AS a_base_rate,
    a.rate_window_seconds AS a_rate_window_seconds, a.borrow_enabled AS a_borrow_enabled,
    a.max_rate AS a_max_rate, a.weight AS a_weight, a.best_effort AS a_best_effort,
    a.max_concurrency AS a_max_concurrency, a.max_queued_requests AS a_max_queued_requests,
    a.max_queued_bytes AS a_max_queued_bytes, a.max_queue_wait_ms AS a_max_queue_wait_ms,
    a.granted_by AS a_granted_by, a.version AS a_version,
    a.key_pool_id AS a_key_pool_id, a.limit_scope AS a_limit_scope
"""


def _read_pool_placement_sync(
    conn: sqlite3.Connection,
    *,
    account_id: UUID,
    project_id: UUID,
    credential_id: UUID,
    operation: CredentialOperation,
) -> tuple[StoredPoolLink | None, StoredPool | None, StoredAllocation | None]:
    row = conn.execute(
        f"""
        SELECT {_PLACEMENT_SELECT_COLS}
        FROM credential_pool_links l
        LEFT JOIN upstream_quota_pools p ON p.id = l.pool_id AND p.account_id = ?
        LEFT JOIN project_pool_allocations a
               ON a.project_id = ? AND a.pool_id = l.pool_id AND a.operation_scope = ?
        WHERE l.credential_id = ? AND l.operation_scope = ?
        """,
        (str(account_id), str(project_id), operation.value, str(credential_id), operation.value),
    ).fetchone()
    if row is None:
        return None, None, None
    return _decode_joined_placement(row)


def _read_pool_placement_and_cap_sync(
    conn: sqlite3.Connection,
    *,
    account_id: UUID,
    project_id: UUID,
    credential_id: UUID,
    operation: CredentialOperation,
) -> tuple[int | None, StoredPoolLink | None, StoredPool | None, StoredAllocation | None]:
    """Read project concurrency cap and credential pool placement in one SQL query."""

    pid = str(project_id)
    row = conn.execute(
        f"""
        SELECT (
            SELECT MIN(max_concurrency)
            FROM project_pool_allocations
            WHERE project_id = ? AND max_concurrency IS NOT NULL
        ) AS project_cap,
        {_PLACEMENT_SELECT_COLS}
        FROM (SELECT 1) AS _one
        LEFT JOIN credential_pool_links l
               ON l.credential_id = ? AND l.operation_scope = ?
        LEFT JOIN upstream_quota_pools p
               ON p.id = l.pool_id AND p.account_id = ?
        LEFT JOIN project_pool_allocations a
               ON a.project_id = ? AND a.pool_id = l.pool_id AND a.operation_scope = ?
        """,
        (pid, str(credential_id), operation.value, str(account_id), pid, operation.value),
    ).fetchone()
    if row is None:
        return None, None, None, None
    cap = int(row["project_cap"]) if row["project_cap"] is not None else None
    link, pool, allocation = _decode_joined_placement(row)
    return cap, link, pool, allocation


def _read_credential_slot_info(
    conn: sqlite3.Connection,
    credential: CredentialInstanceRead,
    *,
    now: datetime,
) -> tuple[str | None, int | None, bool]:
    """Return ``(secret_slot_name, oauth_token_generation, oauth_connected)``."""

    if credential.auth_mode == "keyless":
        return None, None, True
    if credential.auth_mode != CredentialAuthMode.OAUTH.value:
        return f"credential.{credential.id}.g{credential.generation}", None, True
    row = conn.execute(
        """
        SELECT status, token_generation, access_expires_at
        FROM credential_oauth_grants
        WHERE credential_id = ?
        """,
        (str(credential.id),),
    ).fetchone()
    if row is None or row["status"] != OAuthGrantStatus.CONNECTED.value:
        return None, None, False
    expires_at = parse_optional_timestamp(row["access_expires_at"])
    if expires_at is not None and expires_at <= now:
        return None, None, False
    token_gen = int(row["token_generation"])
    return oauth_secret_slot(credential.id, "access", token_gen), token_gen, True


def _empty_leg_snapshot(
    context: ProjectContext | None,
    status: ProjectStatus | None,
    binding: StoredBinding | None = None,
    credential: CredentialInstanceRead | None = None,
    permitted: frozenset[CredentialOperation] = frozenset(),
) -> FastLegSnapshot:
    return FastLegSnapshot(
        context,
        status,
        binding,
        credential,
        permitted,
        None,
        None,
        None,
        None,
        False,
        None,
        {},
        None,
    )


def _read_leg_credential_sync(
    conn: sqlite3.Connection,
    *,
    account_id: UUID,
    project_id: UUID,
    credential_id: UUID,
    operation: CredentialOperation,
) -> tuple[CredentialInstanceRead | None, frozenset[CredentialOperation]]:
    """Read one active credential usable by ``project_id`` for ``operation``."""

    row = conn.execute(
        """
        SELECT c.id, c.provider_type, c.owner_scope, c.owner_project_id,
               c.label, c.auth_mode, c.generation, c.status,
               g.permitted_operations AS grant_ops
        FROM provider_credentials c
        LEFT JOIN credential_project_grants g
               ON g.credential_id = c.id AND g.project_id = ?
        WHERE c.id = ? AND c.account_id = ? AND c.status = 'active'
        """,
        (str(project_id), str(credential_id), str(account_id)),
    ).fetchone()
    if row is None:
        return None, frozenset()
    scope = row["owner_scope"]
    if scope == CredentialOwnerScope.PROJECT.value:
        if row["owner_project_id"] != str(project_id):
            return None, frozenset()
        return _row_to_credential(row), frozenset(CredentialOperation)
    if scope == CredentialOwnerScope.SYSTEM.value:
        permitted = _decode_operations(row["grant_ops"])
        if operation not in permitted:
            return None, frozenset()
        return _row_to_credential(row), permitted
    return None, frozenset()


def read_leg_snapshot_sync(
    conn: sqlite3.Connection,
    *,
    account_id: UUID,
    project_id: UUID,
    principal: HumanPrincipal | ProjectApiKeyPrincipal,
    binding_id: UUID,
    operation: CredentialOperation,
    expected_generation: int | None,
    provider_filter: frozenset[str] | None,
    load_secret_slot: bool,
    now: datetime | None = None,
) -> FastLegSnapshot:
    """Resolve live binding, credential, pool placement, config, secret slot, and quota."""

    instant = now or datetime.now(UTC)
    context, status = read_project_context_sync(
        conn,
        account_id=account_id,
        project_id=project_id,
        principal=principal,
        reverify_api_key=True,
        now=instant,
    )
    if context is None or status is ProjectStatus.ARCHIVED:
        return _empty_leg_snapshot(context, status)

    b_row = conn.execute(
        """
        SELECT id, project_id, credential_id, credential_scope, route_label,
               enabled_operations, priority, overrides, created_by,
               created_at, updated_at, version
        FROM project_provider_bindings
        WHERE id = ? AND project_id = ?
        """,
        (str(binding_id), str(project_id)),
    ).fetchone()
    binding = _row_to_binding(b_row) if b_row is not None else None
    if binding is None or operation not in binding.enabled_operations:
        return _empty_leg_snapshot(context, status, binding)

    credential, permitted = _read_leg_credential_sync(
        conn,
        account_id=account_id,
        project_id=project_id,
        credential_id=binding.credential_id,
        operation=operation,
    )
    if credential is None:
        return _empty_leg_snapshot(context, status, binding)
    if provider_filter is not None and credential.provider_type not in provider_filter:
        return _empty_leg_snapshot(context, status, binding, credential, permitted)
    if expected_generation is not None and credential.generation != expected_generation:
        return _empty_leg_snapshot(context, status, binding, credential, permitted)

    link, pool, allocation = _read_pool_placement_sync(
        conn,
        account_id=account_id,
        project_id=project_id,
        credential_id=credential.id,
        operation=operation,
    )
    slot_name, token_gen, oauth_ok = _read_credential_slot_info(conn, credential, now=instant)
    setting_keys = [f"provider.{credential.provider_type}"]
    if load_secret_slot and slot_name is not None:
        setting_keys.extend((_TOMBSTONE_PREFIX + slot_name, _ENCRYPTED_SECRET_PREFIX + slot_name))
    runtime_settings = read_runtime_settings_sync(conn, setting_keys)
    quota = _latest_quota_sync(
        conn,
        provider=credential.provider_type,
        pool_id=pool.id if pool is not None else None,
        credential_id=credential.id,
        credential_generation=credential.generation,
    )
    return FastLegSnapshot(
        context=context,
        project_status=status,
        binding=binding,
        credential=credential,
        permitted_operations=permitted,
        pool_link=link,
        pool=pool,
        allocation=allocation,
        oauth_token_generation=token_gen,
        oauth_connected=oauth_ok,
        secret_slot_name=slot_name,
        runtime_settings=runtime_settings,
        quota=quota,
    )


__all__ = [
    "FastBoundaryRead",
    "FastLegSnapshot",
    "FastPlanSnapshot",
    "is_active_scrapecreators_key_exhaustion",
    "read_api_key_auth_sync",
    "read_api_key_boundary_sync",
    "read_api_key_by_id_sync",
    "read_execution_boundary_sync",
    "read_execution_plan_sync",
    "read_health_batch_sync",
    "read_jwt_principal_sync",
    "read_leg_snapshot_sync",
    "read_project_context_sync",
    "read_runtime_settings_sync",
]
