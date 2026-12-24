"""Shared read lookup for explicit account-scoped team pool mappings."""

from __future__ import annotations

from collections.abc import Sequence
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
