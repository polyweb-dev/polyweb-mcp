"""Unit tests for pure PoolService update field resolution."""

from __future__ import annotations

from uuid import uuid4

from polyweb.models.providers import PoolUpdate, RateConstraint
from polyweb.models.schema_enums import PoolStatus, UpstreamScope
from polyweb.persistence.pools import StoredPool
from polyweb.services.pools import ResolvedPoolUpdate, resolve_pool_update_fields


def _stored_pool(
    *,
    upstream_scope: UpstreamScope = UpstreamScope.ACCOUNT,
    pool_key: str = "acct-default",
    label: str = "Primary Pool",
    constraints: list[dict[str, object]] | None = None,
    max_concurrency: int | None = 8,
    max_queued_requests: int | None = 32,
    status: PoolStatus = PoolStatus.ACTIVE,
) -> StoredPool:
    return StoredPool(
        id=uuid4(),
        account_id=uuid4(),
        provider_type="tavily",
        upstream_scope=upstream_scope,
        pool_key=pool_key,
        label=label,
        constraints=(
            [{"algorithm": "fixed_window", "window_seconds": 60, "limit": 100}]
            if constraints is None
            else constraints
        ),
        max_concurrency=max_concurrency,
        max_queued_requests=max_queued_requests,
        native_pool_id=None,
        status=status,
        version=3,
    )


def test_empty_update_preserves_every_current_field_and_decodes_valid_constraints() -> None:
    current = _stored_pool(
        constraints=[
            {"algorithm": "fixed_window", "window_seconds": 60, "limit": 100},
            {"algorithm": "invalid_algo", "window_seconds": 10, "limit": 5},
            {"algorithm": "rolling_window", "window_seconds": 1, "limit": 4},
        ]
    )

    resolved = resolve_pool_update_fields(current, PoolUpdate())

    assert resolved == ResolvedPoolUpdate(
        upstream_scope=UpstreamScope.ACCOUNT,
        pool_key="acct-default",
        label="Primary Pool",
        constraints=[
            RateConstraint(algorithm="fixed_window", window_seconds=60, limit=100),
            RateConstraint(algorithm="rolling_window", window_seconds=1, limit=4),
        ],
        max_concurrency=8,
        max_queued_requests=32,
        status=PoolStatus.ACTIVE,
    )


def test_explicit_none_clears_only_the_specified_limit() -> None:
    current = _stored_pool(max_concurrency=8, max_queued_requests=32)

    cleared_concurrency = resolve_pool_update_fields(current, PoolUpdate(max_concurrency=None))
    assert cleared_concurrency.max_concurrency is None
    assert cleared_concurrency.max_queued_requests == 32

    cleared_queue = resolve_pool_update_fields(current, PoolUpdate(max_queued_requests=None))
    assert cleared_queue.max_concurrency == 8
    assert cleared_queue.max_queued_requests is None


def test_explicit_numeric_limits_including_zero_replace_current_values() -> None:
    current = _stored_pool(max_concurrency=8, max_queued_requests=32)

    resolved = resolve_pool_update_fields(
        current, PoolUpdate(max_concurrency=1, max_queued_requests=0)
    )
    assert resolved.max_concurrency == 1
    assert resolved.max_queued_requests == 0

    from_none = _stored_pool(max_concurrency=None, max_queued_requests=None)
    populated = resolve_pool_update_fields(
        from_none, PoolUpdate(max_concurrency=4, max_queued_requests=12)
    )
    assert populated.max_concurrency == 4
    assert populated.max_queued_requests == 12


def test_explicit_constraints_including_empty_list_replace_stored_constraints() -> None:
    current = _stored_pool()
    replacement = [RateConstraint(algorithm="token_bucket", window_seconds=10, limit=25)]

    replaced = resolve_pool_update_fields(current, PoolUpdate(constraints=replacement))
    assert replaced.constraints == replacement

    cleared = resolve_pool_update_fields(current, PoolUpdate(constraints=[]))
    assert cleared.constraints == []


def test_required_fields_update_individually_without_mutating_siblings() -> None:
    current = _stored_pool()

    assert (
        resolve_pool_update_fields(
            current, PoolUpdate(upstream_scope=UpstreamScope.CREDENTIAL)
        ).upstream_scope
        is UpstreamScope.CREDENTIAL
    )
    assert resolve_pool_update_fields(current, PoolUpdate(pool_key="new-key")).pool_key == "new-key"
    assert resolve_pool_update_fields(current, PoolUpdate(label="New Label")).label == "New Label"
    assert (
        resolve_pool_update_fields(current, PoolUpdate(status=PoolStatus.DISABLED)).status
        is PoolStatus.DISABLED
    )


def test_legacy_over_30d_pool_constraint_preserved_on_read_and_label_update() -> None:
    from polyweb.models.provider_limits import MAX_RATE_WINDOW_SECONDS
    from polyweb.services.pools import _pool_read, _stored_constraints

    legacy_win = MAX_RATE_WINDOW_SECONDS + 86_400
    current = _stored_pool(
        constraints=[{"algorithm": "rolling_window", "window_seconds": legacy_win, "limit": 500}]
    )
    expected = [RateConstraint(algorithm="rolling_window", window_seconds=legacy_win, limit=500)]
    assert _stored_constraints(current) == expected
    assert _pool_read(current).constraints == expected
    resolved = resolve_pool_update_fields(current, PoolUpdate(label="Renamed"))
    assert resolved.label == "Renamed" and resolved.constraints == expected
