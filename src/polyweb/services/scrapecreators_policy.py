"""Pure ScrapeCreators project cost-control policy, route plan, and team-mapping guards.

Evaluates project-admin ScrapeCreators ceilings (``max_credits_per_call``,
``multi_credit_enabled``, ``paid_transcript_enabled``), route overcharge
suspensions, paid-AI transcript duration bounds, URL query smuggling attempts,
and explicit ``UpstreamScope.ACCOUNT`` team-pool mapping for shared
configurations. Every guard fails closed before vendor I/O.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final
from urllib.parse import parse_qsl, urlsplit
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from polyweb.adapters._scrapecreators_fetch_dispatch import build_scrapecreators_fetch_request
from polyweb.adapters._scrapecreators_search_dispatch import build_scrapecreators_search_request
from polyweb.models.contracts import FetchRequest, ProviderError, SearchRequest
from polyweb.models.provider_limits import (
    LimitDeniedError,
    LimitOperation,
    unpriced_ceiling_error,
)
from polyweb.models.schema_enums import PoolStatus, UpstreamScope
from polyweb.models.scrapecreators.descriptor import estimate_paid_ai_transcript_credits
from polyweb.models.settlement import (
    ScrapeCreatorsProjectPolicy,
    ScrapeCreatorsRoutePlan,
    SuspendedRouteRecord,
)
from polyweb.persistence.settlement import (
    get_active_route_suspension,
    get_active_route_suspension_sync,
    read_scrapecreators_policy,
    read_scrapecreators_policy_sync,
)

SCRAPECREATORS_PROVIDER: Final[str] = "scrapecreators"
_GENERATED_VAULT_POOL_PREFIX: Final[str] = "vault-key:"
_FORBIDDEN_URL_MULTIPLIER_PARAMS: Final[frozenset[str]] = frozenset(
    {"download_media", "include_replies", "get_ad_details", "allow_long_transcription"}
)
_TRUTHY_QUERY_VALUES: Final[frozenset[str]] = frozenset({"1", "true", "yes", "on"})


def _policy_denied(
    *,
    code: str,
    message: str,
    status_code: int,
    reasons: list[str],
    route_id: str | None = None,
    extra: dict[str, object] | None = None,
) -> LimitDeniedError:
    details: dict[str, object] = {"origin": "local", "reasons": reasons}
    if route_id is not None:
        details["route_id"] = route_id
    if extra:
        details.update(extra)
    return LimitDeniedError(
        ProviderError(
            provider=SCRAPECREATORS_PROVIDER,
            code=code,
            message=message,
            retryable=False,
            status_code=status_code,
            details=details,
        ),
        refusal="funds",
        reasons=reasons,
    )


def _smuggled_url_multipliers(request: SearchRequest | FetchRequest) -> list[str]:
    """Detect caller attempts to smuggle vendor multiplier flags via a Fetch target URL."""

    if not isinstance(request, FetchRequest):
        return []
    found: list[str] = []
    for raw_key, raw_val in parse_qsl(urlsplit(str(request.url)).query, keep_blank_values=True):
        key = raw_key.strip().lower()
        if key in _FORBIDDEN_URL_MULTIPLIER_PARAMS and raw_val.strip().lower() in (
            _TRUTHY_QUERY_VALUES
        ):
            found.append(key)
    return sorted(set(found))


def _raw_allow_long_transcription(request: SearchRequest | FetchRequest) -> bool:
    if not isinstance(request, FetchRequest) or request.provider_options is None:
        return False
    opts = request.provider_options.scrapecreators
    return bool(opts is not None and getattr(opts, "allow_long_transcription", False) is True)


def scrapecreators_route_plan(request: SearchRequest | FetchRequest) -> ScrapeCreatorsRoutePlan:
    """Resolve exact ScrapeCreators route_id and worst-case credit ceiling without I/O."""

    if _raw_allow_long_transcription(request):
        opts = request.provider_options.scrapecreators if request.provider_options else None
        platform = getattr(opts, "platform", None) or "scrapecreators"
        resource = getattr(opts, "resource", None) or "transcript"
        return ScrapeCreatorsRoutePlan(
            route_id=f"{platform}.{resource}",
            max_credits=None,
            allow_long_transcription=True,
            ai_mode="long_paid",
            unpriced_reason="unbounded_paid_transcript",
        )
    try:
        wire = (
            build_scrapecreators_search_request(request)
            if isinstance(request, SearchRequest)
            else build_scrapecreators_fetch_request(request)
        )
    except ValueError as exc:
        return ScrapeCreatorsRoutePlan(
            route_id="scrapecreators.unknown",
            max_credits=None,
            allow_long_transcription="allow_long_transcription" in str(exc),
            unpriced_reason=str(exc),
        )
    return ScrapeCreatorsRoutePlan(
        route_id=wire.descriptor.route_id,
        max_credits=wire.max_credits,
        allow_long_transcription=False,
        ai_mode=wire.descriptor.pricing.ai_mode,
    )


def enforce_scrapecreators_policy(
    request: SearchRequest | FetchRequest,
    plan: ScrapeCreatorsRoutePlan,
    policy: ScrapeCreatorsProjectPolicy,
    *,
    operation: LimitOperation,
) -> None:
    """Enforce project-admin ScrapeCreators cost controls fail-closed before vendor I/O."""

    smuggled = _smuggled_url_multipliers(request)
    if smuggled:
        raise _policy_denied(
            code="policy_denied",
            message=(
                "ScrapeCreators cost-multiplier parameters cannot be supplied inside target URLs"
            ),
            status_code=403,
            reasons=["url_multiplier_bypass_denied"],
            route_id=plan.route_id,
            extra={"smuggled_params": smuggled},
        )
    if plan.allow_long_transcription:
        if not policy.paid_transcript_enabled:
            raise _policy_denied(
                code="policy_denied",
                message="paid AI transcription is disabled by project policy",
                status_code=403,
                reasons=["paid_transcript_disabled"],
                route_id=plan.route_id,
            )
        raise _policy_denied(
            code="budget_price_unknown",
            message=(
                "paid AI transcription has no enforceable upstream duration cap "
                "and cannot be dispatched"
            ),
            status_code=422,
            reasons=["unbounded_paid_transcript"],
            route_id=plan.route_id,
        )
    if plan.max_credits is None:
        raise unpriced_ceiling_error(SCRAPECREATORS_PROVIDER, operation)
    if plan.max_credits > 1 and not policy.multi_credit_enabled:
        raise _policy_denied(
            code="policy_denied",
            message=(
                f"ScrapeCreators multi-credit route {plan.route_id!r} ({plan.max_credits} credits) "
                "requires multi-credit execution to be enabled by a project admin"
            ),
            status_code=403,
            reasons=["multi_credit_disabled"],
            route_id=plan.route_id,
            extra={
                "required_credits": plan.max_credits,
                "max_credits_per_call": policy.max_credits_per_call,
            },
        )
    if plan.max_credits > policy.max_credits_per_call:
        raise _policy_denied(
            code="policy_denied",
            message=(
                f"ScrapeCreators route {plan.route_id!r} requires up to {plan.max_credits} "
                f"credits, exceeding project ceiling max_credits_per_call="
                f"{policy.max_credits_per_call}"
            ),
            status_code=403,
            reasons=["max_credits_per_call_exceeded"],
            route_id=plan.route_id,
            extra={
                "required_credits": plan.max_credits,
                "max_credits_per_call": policy.max_credits_per_call,
            },
        )


def check_paid_ai_transcript_budget(
    policy: ScrapeCreatorsProjectPolicy,
    *,
    duration_seconds: int | None,
    upstream_duration_enforced: bool = False,
) -> int:
    """Validate paid AI transcript budget; rejects unbounded calls without upstream duration cap."""

    if not policy.paid_transcript_enabled:
        raise _policy_denied(
            code="policy_denied",
            message="paid AI transcription is disabled by project policy",
            status_code=403,
            reasons=["paid_transcript_disabled"],
        )
    if not upstream_duration_enforced or duration_seconds is None:
        raise _policy_denied(
            code="budget_price_unknown",
            message=(
                "paid AI transcription requires an enforceable upstream duration cap; "
                "caller-supplied duration alone is not trusted"
            ),
            status_code=422,
            reasons=["unbounded_paid_transcript"],
        )
    credits = estimate_paid_ai_transcript_credits(duration_seconds)
    if not policy.multi_credit_enabled:
        raise _policy_denied(
            code="policy_denied",
            message="paid AI transcription requires multi-credit execution to be enabled",
            status_code=403,
            reasons=["multi_credit_disabled"],
            extra={"required_credits": credits},
        )
    if credits > policy.max_credits_per_call:
        raise _policy_denied(
            code="policy_denied",
            message=(
                f"paid AI transcription requires {credits} credits, exceeding project ceiling "
                f"max_credits_per_call={policy.max_credits_per_call}"
            ),
            status_code=403,
            reasons=["max_credits_per_call_exceeded"],
            extra={
                "required_credits": credits,
                "max_credits_per_call": policy.max_credits_per_call,
            },
        )
    return credits


def enforce_route_not_suspended(
    suspension: SuspendedRouteRecord | None, *, operation: LimitOperation
) -> None:
    """Fail closed before vendor I/O when a route is suspended after an observed overcharge."""

    del operation
    if suspension is None or not suspension.active:
        return
    raise _policy_denied(
        code="route_suspended",
        message=(
            f"ScrapeCreators route {suspension.route_id!r} is suspended after observed overcharge"
        ),
        status_code=503,
        reasons=["route_suspended"],
        route_id=suspension.route_id,
        extra={"attempt_id": suspension.attempt_id},
    )


# ----------------------------------------------------------- shared team-pool mapping validation


@dataclass(frozen=True, slots=True)
class _LinkRowInfo:
    operation_scope: str
    pool_id: str
    upstream_scope: str | None
    pool_key: str | None
    status: str | None
    linked_credentials: int


def _validate_team_mapping(
    *,
    project_sc_credentials: int,
    credential_active_projects: int,
    links: Sequence[_LinkRowInfo],
) -> str | None:
    """Return a denial reason if shared ScrapeCreators config lacks explicit team mapping."""

    if links:
        pool_ids = {item.pool_id for item in links}
        if len(pool_ids) > 1:
            return "mismatched_operation_pool_links"
        if any(
            item.linked_credentials > 1 and item.upstream_scope != UpstreamScope.ACCOUNT.value
            for item in links
        ):
            return "shared_pool_requires_account_scope"
        has_explicit = any(
            item.pool_key is not None and not item.pool_key.startswith(_GENERATED_VAULT_POOL_PREFIX)
            for item in links
        )
        ops = {item.operation_scope for item in links}
        if has_explicit and ops != {"search", "fetch"}:
            return "incomplete_team_pool_link"

    is_shared = project_sc_credentials >= 2 or credential_active_projects >= 2
    if not is_shared:
        return None

    ops = {item.operation_scope for item in links}
    if ops != {"search", "fetch"}:
        return "explicit_team_pool_required"
    first = links[0]
    if (
        first.status != PoolStatus.ACTIVE.value
        or first.upstream_scope != UpstreamScope.ACCOUNT.value
        or first.pool_key is None
        or first.pool_key.startswith(_GENERATED_VAULT_POOL_PREFIX)
    ):
        return "explicit_team_pool_required"
    return None


def _raise_team_mapping_error(reason: str) -> None:
    raise _policy_denied(
        code="team_pool_mapping_required",
        message=(
            "shared ScrapeCreators credentials require explicit account-scoped team pool "
            "mapping covering both search and fetch"
        ),
        status_code=422,
        reasons=[reason],
    )


def verify_scrapecreators_team_mapping_sync(
    conn: sqlite3.Connection,
    *,
    account_id: UUID,
    project_id: UUID,
    credential_id: UUID,
) -> None:
    """Enforce explicit team-pool mapping for shared ScrapeCreators configs (sync path)."""

    proj_row = conn.execute(
        """
        SELECT COUNT(DISTINCT b.credential_id)
        FROM project_provider_bindings b
        JOIN provider_credentials c ON c.id = b.credential_id
        WHERE b.project_id = ? AND c.provider_type = ? AND c.status = 'active'
        """,
        (str(project_id), SCRAPECREATORS_PROVIDER),
    ).fetchone()
    cred_row = conn.execute(
        """
        SELECT COUNT(DISTINCT b.project_id)
        FROM project_provider_bindings b
        JOIN projects p ON p.id = b.project_id
        WHERE b.credential_id = ? AND p.status = 'active'
        """,
        (str(credential_id),),
    ).fetchone()
    link_rows = conn.execute(
        """
        SELECT l.operation_scope, l.pool_id, p.upstream_scope, p.pool_key, p.status,
               (SELECT COUNT(DISTINCT l2.credential_id)
                FROM credential_pool_links l2
                WHERE l2.pool_id = l.pool_id) AS linked_credentials
        FROM credential_pool_links l
        LEFT JOIN upstream_quota_pools p ON p.id = l.pool_id AND p.account_id = ?
        WHERE l.credential_id = ?
        """,
        (str(account_id), str(credential_id)),
    ).fetchall()
    links = [
        _LinkRowInfo(
            operation_scope=str(row["operation_scope"]),
            pool_id=str(row["pool_id"]),
            upstream_scope=row["upstream_scope"],
            pool_key=row["pool_key"],
            status=row["status"],
            linked_credentials=int(row["linked_credentials"] or 0),
        )
        for row in link_rows
    ]
    reason = _validate_team_mapping(
        project_sc_credentials=int(proj_row[0]) if proj_row is not None else 0,
        credential_active_projects=int(cred_row[0]) if cred_row is not None else 0,
        links=links,
    )
    if reason is not None:
        _raise_team_mapping_error(reason)


async def verify_scrapecreators_team_mapping(
    session: AsyncSession,
    *,
    account_id: UUID,
    project_id: UUID,
    credential_id: UUID,
) -> None:
    """Enforce explicit team-pool mapping for shared ScrapeCreators configs (async path)."""

    proj_count = (
        await session.execute(
            text(
                "SELECT COUNT(DISTINCT b.credential_id) "
                "FROM project_provider_bindings b "
                "JOIN provider_credentials c ON c.id = b.credential_id "
                "WHERE b.project_id = :pid AND c.provider_type = :prov AND c.status = 'active'"
            ),
            {"pid": str(project_id), "prov": SCRAPECREATORS_PROVIDER},
        )
    ).scalar_one()
    cred_count = (
        await session.execute(
            text(
                "SELECT COUNT(DISTINCT b.project_id) "
                "FROM project_provider_bindings b "
                "JOIN projects p ON p.id = b.project_id "
                "WHERE b.credential_id = :cid AND p.status = 'active'"
            ),
            {"cid": str(credential_id)},
        )
    ).scalar_one()
    rows = (
        await session.execute(
            text(
                "SELECT l.operation_scope, l.pool_id, p.upstream_scope, p.pool_key, p.status, "
                "(SELECT COUNT(DISTINCT l2.credential_id) "
                "FROM credential_pool_links l2 WHERE l2.pool_id = l.pool_id) "
                "AS linked_credentials "
                "FROM credential_pool_links l "
                "LEFT JOIN upstream_quota_pools p ON p.id = l.pool_id AND p.account_id = :acct "
                "WHERE l.credential_id = :cid"
            ),
            {"acct": str(account_id), "cid": str(credential_id)},
        )
    ).mappings()
    links = [
        _LinkRowInfo(
            operation_scope=str(row["operation_scope"]),
            pool_id=str(row["pool_id"]),
            upstream_scope=row["upstream_scope"],
            pool_key=row["pool_key"],
            status=row["status"],
            linked_credentials=int(row["linked_credentials"] or 0),
        )
        for row in rows
    ]
    reason = _validate_team_mapping(
        project_sc_credentials=int(proj_count or 0),
        credential_active_projects=int(cred_count or 0),
        links=links,
    )
    if reason is not None:
        _raise_team_mapping_error(reason)


def enforce_scrapecreators_dispatch_sync(
    conn: sqlite3.Connection,
    *,
    account_id: UUID,
    project_id: UUID,
    credential_id: UUID,
    request: SearchRequest | FetchRequest,
    plan: ScrapeCreatorsRoutePlan,
    operation: LimitOperation,
) -> None:
    """Single live gate run inside ``BEGIN IMMEDIATE`` before any ScrapeCreators reservation."""

    verify_scrapecreators_team_mapping_sync(
        conn, account_id=account_id, project_id=project_id, credential_id=credential_id
    )
    policy = read_scrapecreators_policy_sync(conn, project_id)
    enforce_scrapecreators_policy(request, plan, policy, operation=operation)
    suspension = get_active_route_suspension_sync(conn, SCRAPECREATORS_PROVIDER, plan.route_id)
    enforce_route_not_suspended(suspension, operation=operation)


async def enforce_scrapecreators_dispatch(
    session: AsyncSession,
    *,
    account_id: UUID,
    project_id: UUID,
    credential_id: UUID,
    request: SearchRequest | FetchRequest,
    plan: ScrapeCreatorsRoutePlan,
    operation: LimitOperation,
) -> None:
    """Single live gate run inside an async snapshot before slow-path ScrapeCreators dispatch."""

    await verify_scrapecreators_team_mapping(
        session, account_id=account_id, project_id=project_id, credential_id=credential_id
    )
    policy = await read_scrapecreators_policy(session, project_id)
    enforce_scrapecreators_policy(request, plan, policy, operation=operation)
    suspension = await get_active_route_suspension(session, SCRAPECREATORS_PROVIDER, plan.route_id)
    enforce_route_not_suspended(suspension, operation=operation)


__all__ = [
    "SCRAPECREATORS_PROVIDER",
    "check_paid_ai_transcript_budget",
    "enforce_route_not_suspended",
    "enforce_scrapecreators_dispatch",
    "enforce_scrapecreators_dispatch_sync",
    "enforce_scrapecreators_policy",
    "scrapecreators_route_plan",
    "verify_scrapecreators_team_mapping",
    "verify_scrapecreators_team_mapping_sync",
]
