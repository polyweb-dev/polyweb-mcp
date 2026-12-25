"""Shared read lookup for explicit account-scoped team pool mappings."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

GENERATED_POOL_PREFIX = "vault-key:"


async def explicit_team_for_credentials(
    session: AsyncSession, credential_ids: Sequence[UUID]
) -> dict[UUID, tuple[UUID, str]]:
    """Return ``{credential_id: (pool_id, label)}`` for explicit account-scoped team links."""

    if not credential_ids:
        return {}
    placeholders = ", ".join(f":c{i}" for i in range(len(credential_ids)))
    params: dict[str, object] = {f"c{i}": str(cid) for i, cid in enumerate(credential_ids)}
    params["prefix"] = f"{GENERATED_POOL_PREFIX}%"
    rows = (
        await session.execute(
            text(
                "SELECT l.credential_id, p.id, p.label "
                "FROM credential_pool_links l "
                "JOIN upstream_quota_pools p ON p.id = l.pool_id "
                f"WHERE l.credential_id IN ({placeholders}) "
                "AND p.upstream_scope = 'account' "
                "AND p.pool_key NOT LIKE :prefix "
                "ORDER BY l.operation_scope"
            ),
            params,
        )
    ).all()
    mapping: dict[UUID, tuple[UUID, str]] = {}
    for cred_id, pool_id, label in rows:
        cid = UUID(str(cred_id))
        if cid not in mapping:
            mapping[cid] = (UUID(str(pool_id)), str(label))
    return mapping


async def owned_team_sibling_ids(
    session: AsyncSession,
    *,
    account_id: UUID,
    provider: str,
    credential_id: UUID,
) -> tuple[UUID | None, list[UUID]]:
    """Return ``(team_pool_id, [credential_id, *owned_active_siblings])`` on explicit teams."""

    team = (await explicit_team_for_credentials(session, [credential_id])).get(credential_id)
    if team is None:
        return None, [credential_id]
    team_pool_id = team[0]
    rows = (
        await session.execute(
            text(
                "SELECT DISTINCT c.id "
                "FROM provider_credentials target "
                "JOIN provider_credentials c "
                "  ON c.owner_user_id = target.owner_user_id "
                "  AND c.account_id = :account_id "
                "  AND c.provider_type = :provider "
                "  AND c.status = 'active' "
                "JOIN credential_pool_links l ON l.credential_id = c.id "
                "WHERE target.id = :target_id "
                "  AND l.pool_id = :pool_id "
                "ORDER BY CASE WHEN c.id = :target_id THEN 0 ELSE 1 END, c.created_at, c.id"
            ),
            {
                "account_id": str(account_id),
                "provider": provider,
                "target_id": str(credential_id),
                "pool_id": str(team_pool_id),
            },
        )
    ).all()
    ordered = [UUID(str(row[0])) for row in rows]
    if credential_id not in ordered:
        ordered.insert(0, credential_id)
    return team_pool_id, ordered


def order_team_sync_materials[CredT](
    materials: Sequence[CredT],
    ordered_ids: Sequence[UUID],
    *,
    credential_id_of: Callable[[CredT], UUID],
) -> list[CredT]:
    """Filter loaded materials to ``ordered_ids``, keeping requested key first."""

    by_id = {credential_id_of(item): item for item in materials}
    return [by_id[cid] for cid in ordered_ids if cid in by_id]
