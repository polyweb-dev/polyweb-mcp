"""Enrich owner-scoped vault key usage with team identity, per-key status, and allocations."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from polyweb.models.provider_limits import (
    VaultKeyAllocation,
    VaultKeyStatus,
    VaultKeyUsage,
)
from polyweb.persistence.credentials import ProviderCredentialRow
from polyweb.persistence.key_pools import KeyPoolRepository, StoredKeyPool
from polyweb.persistence.projects import ProjectRow
from polyweb.persistence.storage import ProviderHealthRow, QuotaSnapshotRow, SQLiteRepository
from polyweb.services.key_pools import pool_budget
from polyweb.services.pool_budget import pool_budget_used_micros
from polyweb.services.vault_team_lookup import explicit_team_for_credentials

_MICRODOLLARS = Decimal(1_000_000)
_AUTH_ERROR_TOKENS = ("401", "403", "unauthorized", "invalid api key", "forbidden")


def _parse_metadata(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _is_key_cap_exhausted(
    remaining: str | None, metadata: Mapping[str, Any], *, credential_generation: int
) -> bool:
    """Return whether a credential-scoped snapshot marks per-key 402 exhaustion."""

    if remaining is None or metadata.get("scope") != "key":
        return False
    try:
        if Decimal(remaining) != Decimal("0"):
            return False
    except Exception:
        return False
    is_402 = (
        metadata.get("vendor_402") is True
        or metadata.get("exhaustion") is True
        or metadata.get("exhaustion_status") == 402
        or metadata.get("reason") == "api_key_credit_limit_exceeded"
    )
    if not is_402:
        return False
    recorded_gen = metadata.get("credential_generation")
    if isinstance(recorded_gen, int) and not isinstance(recorded_gen, bool):
        return recorded_gen == credential_generation
    return True


def resolve_vault_key_status(
    *,
    credential_status: str,
    credential_generation: int,
    latest_key_quota: tuple[str | None, Mapping[str, Any]] | None,
    latest_health_status: str | None,
    latest_health_message: str | None,
) -> VaultKeyStatus:
    """Resolve one vault key's individual status independently of shared team balance."""

    if credential_status != "active":
        return "inactive"
    if latest_key_quota is not None and _is_key_cap_exhausted(
        latest_key_quota[0], latest_key_quota[1], credential_generation=credential_generation
    ):
        return "key_limit_exceeded"
    if latest_health_status == "unavailable" and latest_health_message:
        low = latest_health_message.lower()
        if any(token in low for token in _AUTH_ERROR_TOKENS):
            return "auth_error"
    return "active"


async def _latest_key_quotas(
    session: AsyncSession, provider_id: str, key_ids: Sequence[UUID]
) -> dict[UUID, tuple[str | None, dict[str, Any]]]:
    if not key_ids:
        return {}
    rows = (
        await session.execute(
            select(
                QuotaSnapshotRow.credential_id,
                QuotaSnapshotRow.remaining,
                QuotaSnapshotRow.metadata_json,
            )
            .where(
                QuotaSnapshotRow.provider == provider_id,
                QuotaSnapshotRow.credential_id.in_([str(kid) for kid in key_ids]),
                QuotaSnapshotRow.pool_id.is_(None),
            )
            .order_by(QuotaSnapshotRow.observed_at.desc(), QuotaSnapshotRow.id.desc())
        )
    ).all()
    latest: dict[UUID, tuple[str | None, dict[str, Any]]] = {}
    for cred_id, remaining, metadata_json in rows:
        if cred_id is None:
            continue
        cid = UUID(str(cred_id))
        if cid not in latest:
            latest[cid] = (remaining, _parse_metadata(metadata_json))
    return latest


async def _latest_key_health(
    session: AsyncSession, key_ids: Sequence[UUID]
) -> dict[UUID, tuple[str | None, str | None]]:
    if not key_ids:
        return {}
    rows = (
        await session.execute(
            select(
                ProviderHealthRow.credential_id,
                ProviderHealthRow.status,
                ProviderHealthRow.message,
            )
            .where(ProviderHealthRow.credential_id.in_([str(kid) for kid in key_ids]))
            .order_by(ProviderHealthRow.checked_at.desc(), ProviderHealthRow.id.desc())
        )
    ).all()
    latest: dict[UUID, tuple[str | None, str | None]] = {}
    for cred_id, status_str, message in rows:
        if cred_id is None:
            continue
        cid = UUID(str(cred_id))
        if cid not in latest:
            latest[cid] = (status_str, message)
    return latest


async def _key_allocations(
    session: AsyncSession, key_ids: Sequence[UUID]
) -> dict[UUID, list[VaultKeyAllocation]]:
    if not key_ids:
        return {}
    pools_repo = KeyPoolRepository(session)
    by_key: dict[UUID, list[StoredKeyPool]] = {}
    project_ids: set[str] = set()
    for kid in key_ids:
        assigned = [
            pool for pool in await pools_repo.list_for_key(kid) if pool.project_id is not None
        ]
        by_key[kid] = assigned
        for pool in assigned:
            assert pool.project_id is not None
            project_ids.add(str(pool.project_id))
    project_names: dict[str, str] = {}
    if project_ids:
        rows = (
            await session.execute(
                select(ProjectRow.id, ProjectRow.name).where(ProjectRow.id.in_(project_ids))
            )
        ).all()
        project_names = {str(pid): str(name) for pid, name in rows}

    allocations: dict[UUID, list[VaultKeyAllocation]] = {}
    for kid, assigned in by_key.items():
        entries: list[VaultKeyAllocation] = []
        for pool in assigned:
            assert pool.project_id is not None
            budget = pool_budget(pool.budget_limit, pool.budget_window_seconds)
            used_micros = await pool_budget_used_micros(session, pool.id)
            used_usd = Decimal(used_micros) / _MICRODOLLARS
            limit_usd = budget.limit if budget is not None else None
            remaining_usd = (
                max(Decimal("0"), limit_usd - used_usd) if limit_usd is not None else None
            )
            entries.append(
                VaultKeyAllocation(
                    project_id=pool.project_id,
                    project_name=project_names.get(str(pool.project_id), str(pool.project_id)),
                    pool_label=pool.label,
                    budget_limit_usd=limit_usd,
                    budget_used_usd=used_usd,
                    budget_remaining_usd=remaining_usd,
                    budget_period=budget.period if budget is not None else None,
                    rate_limit=pool.rate_limit,
                    rate_window_seconds=pool.rate_window_seconds,
                )
            )
        entries.sort(key=lambda item: item.project_name.lower())
        allocations[kid] = entries
    return allocations


async def enrich_vault_key_usage(
    repository: SQLiteRepository, provider_id: str, keys: list[VaultKeyUsage]
) -> list[VaultKeyUsage]:
    """Attach explicit team mapping, per-key status, and project allocations to key usage."""

    if not keys:
        return []
    key_ids = [key.key_id for key in keys]
    async with repository.session() as session:
        cred_rows = (
            await session.execute(
                select(
                    ProviderCredentialRow.id,
                    ProviderCredentialRow.status,
                    ProviderCredentialRow.generation,
                ).where(ProviderCredentialRow.id.in_([str(kid) for kid in key_ids]))
            )
        ).all()
        cred_info = {UUID(str(cid)): (str(status), int(gen)) for cid, status, gen in cred_rows}
        teams = await explicit_team_for_credentials(session, key_ids)
        quotas = await _latest_key_quotas(session, provider_id, key_ids)
        health = await _latest_key_health(session, key_ids)
        allocations = await _key_allocations(session, key_ids)

    enriched: list[VaultKeyUsage] = []
    for key in keys:
        status_str, gen = cred_info.get(key.key_id, ("active", 1))
        team = teams.get(key.key_id)
        health_status, health_message = health.get(key.key_id, (None, None))
        key_status = resolve_vault_key_status(
            credential_status=status_str,
            credential_generation=gen,
            latest_key_quota=quotas.get(key.key_id),
            latest_health_status=health_status,
            latest_health_message=health_message,
        )
        enriched.append(
            key.model_copy(
                update={
                    "team_pool_id": team[0] if team is not None else None,
                    "team_pool_label": team[1] if team is not None else None,
                    "key_status": key_status,
                    "allocations": allocations.get(key.key_id, []),
                }
            )
        )
    return enriched
