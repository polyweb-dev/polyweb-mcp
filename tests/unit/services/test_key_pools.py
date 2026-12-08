"""Unit tests for vault pool validation and money conversion."""

from decimal import Decimal
from typing import Any, Literal, cast
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError

from polyweb.models.credentials import CredentialOperation
from polyweb.models.vault import (
    KeyPoolCreate,
    KeyPoolRead,
    KeyPoolUpdate,
    OperationLimit,
    OperationRate,
    PoolBudget,
    PoolOwner,
    PoolRate,
)
from polyweb.persistence.key_pools import StoredKeyPool
from polyweb.persistence.users import UserRow
from polyweb.services.control_errors import (
    ControlStorageUnavailable,
    ResourceConflict,
    ResourceInvalid,
)
from polyweb.services.key_pools import (
    _assignment_action,
    _build_pool_owner,
    _ensure_not_assigned_elsewhere,
    _sync_targets,
    merge_key_pool_update,
    pool_budget,
    pool_rate,
    pool_values,
    project_pool_view,
    validate_operations,
)

_BOTH = frozenset({CredentialOperation.SEARCH, CredentialOperation.FETCH})


def test_operations_default_to_supported_capabilities() -> None:
    assert validate_operations("example", None, supported=_BOTH) == frozenset({"search", "fetch"})


def test_operations_use_provider_capability_when_supported_is_omitted() -> None:
    assert validate_operations("exa", None) == frozenset({"search", "fetch"})
    assert validate_operations("brave", None) == frozenset({"search"})
    with pytest.raises(ResourceInvalid) as unknown:
        validate_operations("unknown-provider", None)
    assert unknown.value.code == "OPERATIONS_REQUIRED"
    with pytest.raises(ResourceInvalid) as error:
        validate_operations("brave", frozenset({"fetch"}))
    assert error.value.code == "OPERATION_NOT_SUPPORTED"


@pytest.mark.parametrize(
    ("operations", "code"),
    [
        (frozenset(), "OPERATIONS_REQUIRED"),
        (frozenset({"other"}), "OPERATION_NOT_SUPPORTED"),
        (frozenset({"search", "other"}), "OPERATION_NOT_SUPPORTED"),
    ],
)
def test_invalid_operations_have_stable_codes(operations: frozenset[str], code: str) -> None:
    with pytest.raises(ResourceInvalid) as error:
        validate_operations("example", operations, supported=_BOTH)
    assert error.value.code == code


def test_validate_operations_accepts_subset_and_valid_operation_limits() -> None:
    assert validate_operations(
        "example",
        frozenset({"search"}),
        {"search": 0},
        supported=_BOTH,
    ) == frozenset({"search"})
    assert validate_operations(
        "example",
        frozenset({"search", "fetch"}),
        {
            "search": None,
            "fetch": OperationRate(rate_limit=5, rate_window_seconds=30),
        },
        supported=_BOTH,
    ) == frozenset({"search", "fetch"})


@pytest.mark.parametrize(
    ("operations", "operation_limits"),
    [
        (frozenset({"search"}), {"fetch": 1}),
        (frozenset({"search"}), {"search": True}),
        (frozenset({"search"}), {"search": False}),
        (frozenset({"search"}), {"search": -1}),
    ],
)
def test_operation_limits_must_match_allowed_operations_and_nonnegative_ints(
    operations: frozenset[str], operation_limits: dict[str, object]
) -> None:
    with pytest.raises(ResourceInvalid) as error:
        validate_operations(
            "example",
            operations,
            cast(dict[str, OperationLimit], operation_limits),
            supported=_BOTH,
        )
    assert error.value.code == "OPERATION_NOT_SUPPORTED"


@pytest.mark.parametrize(
    ("period", "expected_window"),
    [("day", 86400), ("week", 604800), ("month", 2592000)],
)
def test_decimal_budget_round_trip(period: str, expected_window: int) -> None:
    body = KeyPoolCreate.model_validate(
        {
            "label": "pool-a",
            "rate": {"limit": 15, "window_seconds": 120},
            "budget": {"limit": "12.345678", "period": period},
            "operations": ["search"],
        }
    )
    values = pool_values("example", body, supported=_BOTH)
    assert values.label == "pool-a"
    assert values.rate_limit == 15
    assert values.rate_window_seconds == 120
    assert values.budget_limit == 12_345_678
    assert values.budget_window_seconds == expected_window
    assert values.operations == frozenset({"search"})
    assert values.operation_limits is None
    budget = pool_budget(values.budget_limit, values.budget_window_seconds)
    assert budget is not None
    assert budget.limit == Decimal("12.345678")
    assert budget.period == period


def test_pool_values_handles_no_budget_zero_budget_and_scalar_operation_limits() -> None:
    unlimited = pool_values(
        "example",
        KeyPoolCreate.model_validate(
            {
                "label": "unlimited",
                "operations": ["search", "fetch"],
                "operation_limits": {"search": 10, "fetch": None},
            }
        ),
        supported=_BOTH,
    )
    assert unlimited.budget_limit is None
    assert unlimited.budget_window_seconds is None
    assert unlimited.operation_limits == {"search": 10, "fetch": None}

    zero_budget = pool_values(
        "example",
        KeyPoolCreate.model_validate({"label": "zero", "budget": {"limit": "0", "period": "day"}}),
        supported=_BOTH,
    )
    assert zero_budget.budget_limit == 0
    assert zero_budget.budget_window_seconds == 86400
    assert pool_budget(0, 86400) == PoolBudget(limit=Decimal("0"), period="day")


def test_pool_budget_none_and_unrecognized_window() -> None:
    assert pool_budget(None, None) is None
    assert pool_budget(None, 999) is None
    with pytest.raises(ValueError, match="unrecognized budget window"):
        pool_budget(100, None)
    with pytest.raises(ValueError, match="unrecognized budget window"):
        pool_budget(100, 3600)


def test_pool_rate_builds_contract() -> None:
    assert pool_rate(None, 60) == PoolRate(limit=None, window_seconds=60)
    assert pool_rate(0, 10) == PoolRate(limit=0, window_seconds=10)
    assert pool_rate(42, 300) == PoolRate(limit=42, window_seconds=300)


def test_budget_defaults_to_month_and_rejects_sub_microdollars() -> None:
    assert PoolBudget(limit=Decimal("1")).period == "month"
    with pytest.raises(ValidationError):
        PoolBudget(limit=Decimal("0.0000001"))


def test_migrated_operation_limits_round_trip() -> None:
    from uuid import uuid4

    limits = {
        "search": {"rate_limit": 20, "rate_window_seconds": 60},
        "fetch": {"rate_limit": None, "rate_window_seconds": 3600},
    }
    body = KeyPoolCreate.model_validate(
        {"label": "legacy", "operations": ["search", "fetch"], "operation_limits": limits}
    )
    values = pool_values("example", body, supported=_BOTH)
    assert values.operation_limits == limits
    view = KeyPoolRead.model_validate(
        {
            "id": uuid4(),
            "credential_id": uuid4(),
            "project_id": None,
            "provider_type": "example",
            "label": "legacy",
            "rate": {"limit": 20, "window_seconds": 60},
            "budget": None,
            "budget_used_usd": 0,
            "operations": ["search", "fetch"],
            "operation_limits": values.operation_limits,
        }
    )
    assert view.model_dump(mode="json")["operation_limits"] == limits


def _stored_pool(
    *,
    project_id: UUID | None = None,
    provider_type: str = "exa",
    label: str = "Original",
    rate_limit: int | None = 50,
    rate_window_seconds: int = 60,
    budget_limit: int | None = 10_250_000,
    budget_window_seconds: Literal[86400, 604800, 2592000] | None = 604800,
    operations: frozenset[Literal["search", "fetch"]] = frozenset({"search", "fetch"}),
    operation_limits: dict[str, Any] | None = None,
) -> StoredKeyPool:
    return StoredKeyPool(
        id=uuid4(),
        credential_id=uuid4(),
        project_id=project_id,
        provider_type=provider_type,
        label=label,
        rate_limit=rate_limit,
        rate_window_seconds=rate_window_seconds,
        budget_limit=budget_limit,
        budget_window_seconds=budget_window_seconds,
        operations=operations,
        operation_limits=operation_limits,
        created_by=uuid4(),
        created_at="2026-01-01T00:00:00+00:00",
        updated_at="2026-01-01T00:00:00+00:00",
        version=1,
    )


def test_merge_key_pool_update_preserves_omitted_fields() -> None:
    limits: dict[str, Any] = {"search": {"rate_limit": 20, "rate_window_seconds": 60}}
    before = _stored_pool(operation_limits=limits)
    merged = merge_key_pool_update(before, KeyPoolUpdate())
    assert merged.label == "Original"
    assert merged.project_id is None
    assert merged.rate == PoolRate(limit=50, window_seconds=60)
    assert merged.budget == PoolBudget(limit=Decimal("10.25"), period="week")
    assert merged.operations == frozenset({"search", "fetch"})
    assert merged.operation_limits == {
        "search": OperationRate(rate_limit=20, rate_window_seconds=60)
    }

    unbudgeted = _stored_pool(budget_limit=None, budget_window_seconds=None, operation_limits=None)
    merged_unbudgeted = merge_key_pool_update(unbudgeted, KeyPoolUpdate())
    assert merged_unbudgeted.budget is None
    assert merged_unbudgeted.operation_limits is None


@pytest.mark.parametrize(
    "payload",
    [
        {"label": None},
        {"rate": None},
        {"label": None, "rate": {"limit": 5, "window_seconds": 60}},
        {"label": "ok", "rate": None},
    ],
)
def test_merge_key_pool_update_rejects_explicit_null_label_or_rate(
    payload: dict[str, object],
) -> None:
    before = _stored_pool()
    body = KeyPoolUpdate.model_validate(payload)
    with pytest.raises(ResourceInvalid) as error:
        merge_key_pool_update(before, body)
    assert error.value.code == "INVALID_POOL"


def test_merge_key_pool_update_applies_explicit_values_and_null_clears() -> None:
    before = _stored_pool(operation_limits={"search": 10, "fetch": 20})

    cleared = merge_key_pool_update(
        before,
        KeyPoolUpdate.model_validate(
            {"budget": None, "operations": None, "operation_limits": None}
        ),
    )
    assert cleared.label == "Original"
    assert cleared.rate == PoolRate(limit=50, window_seconds=60)
    assert cleared.budget is None
    assert cleared.operations is None
    assert cleared.operation_limits is None

    replaced = merge_key_pool_update(
        before,
        KeyPoolUpdate.model_validate(
            {
                "label": "Updated",
                "rate": {"limit": 0, "window_seconds": 15},
                "budget": {"limit": "3.5", "period": "day"},
                "operations": ["search"],
                "operation_limits": {"search": 7},
            }
        ),
    )
    assert replaced.label == "Updated"
    assert replaced.rate == PoolRate(limit=0, window_seconds=15)
    assert replaced.budget == PoolBudget(limit=Decimal("3.5"), period="day")
    assert replaced.operations == frozenset({"search"})
    assert replaced.operation_limits == {"search": 7}


def test_ensure_not_assigned_elsewhere_allows_unassigned_or_same_project() -> None:
    first, second = uuid4(), uuid4()
    _ensure_not_assigned_elsewhere(None, first)
    _ensure_not_assigned_elsewhere(first, first)
    with pytest.raises(ResourceConflict) as error:
        _ensure_not_assigned_elsewhere(first, second)
    assert error.value.code == "POOL_ASSIGNED"
    assert _assignment_action(first) == "assigned"
    assert _assignment_action(None) == "unassigned"


def test_build_pool_owner_maps_fields_and_rejects_missing_row() -> None:
    owner_id = uuid4()
    with pytest.raises(ControlStorageUnavailable, match="pool owner is unavailable"):
        _build_pool_owner(owner_id, None)
    row = UserRow(
        id=owner_id,
        email="owner@example.com",
        hashed_password="hash",
        username="ada",
        first_name="Ada",
        last_name="Lovelace",
    )
    assert _build_pool_owner(owner_id, row) == PoolOwner(
        user_id=owner_id, username="ada", first_name="Ada", last_name="Lovelace"
    )
    sparse = UserRow(
        id=owner_id,
        email="sparse@example.com",
        hashed_password="hash",
        username=None,
        first_name=None,
        last_name=None,
    )
    assert _build_pool_owner(owner_id, sparse) == PoolOwner(
        user_id=owner_id, username=None, first_name=None, last_name=None
    )


def test_project_pool_view_converts_budget_used_micros_and_fields() -> None:
    owner = PoolOwner(user_id=uuid4(), username="ada", first_name="Ada", last_name="Lovelace")
    pool = _stored_pool(
        project_id=uuid4(),
        label="Assigned Pool",
        rate_limit=None,
        rate_window_seconds=120,
        budget_limit=12_345_678,
        budget_window_seconds=86400,
        operations=frozenset({"search"}),
        operation_limits={"search": 5},
    )
    view = project_pool_view(
        pool,
        key_label="Key A",
        overcommit=False,
        owner=owner,
        budget_used_micros=1_234_567,
    )
    assert view.pool_id == pool.id
    assert view.label == "Assigned Pool"
    assert view.provider_type == "exa"
    assert view.key_label == "Key A"
    assert view.owner == owner
    assert view.rate == PoolRate(limit=None, window_seconds=120)
    assert view.budget == PoolBudget(limit=Decimal("12.345678"), period="day")
    assert view.budget_used == Decimal("1.234567")
    assert view.operations == frozenset({"search"})
    assert view.operation_limits == {"search": 5}
    assert view.overcommit is False
    assert view.model_dump(mode="json")["budget_used"] == 1.234567

    unbudgeted = _stored_pool(budget_limit=None, budget_window_seconds=None, operation_limits=None)
    unbudgeted_view = project_pool_view(
        unbudgeted,
        key_label="Key B",
        overcommit=True,
        owner=PoolOwner(user_id=owner.user_id),
        budget_used_micros=0,
    )
    assert unbudgeted_view.budget is None
    assert unbudgeted_view.budget_used == Decimal("0")
    assert unbudgeted_view.operation_limits is None
    assert unbudgeted_view.overcommit is True
    assert unbudgeted_view.model_dump(mode="json")["budget_used"] == 0.0


def test_sync_targets_maps_lifecycle_transitions() -> None:
    first, second = uuid4(), uuid4()
    unassigned = _stored_pool(project_id=None, operations=frozenset({"search"}))
    assigned_first = _stored_pool(project_id=first, operations=frozenset({"search", "fetch"}))
    narrowed_first = _stored_pool(project_id=first, operations=frozenset({"search"}))
    assigned_second = _stored_pool(project_id=second, operations=frozenset({"fetch"}))

    assert _sync_targets(None, None) == []
    assert _sync_targets(unassigned, unassigned) == []
    assert _sync_targets(None, assigned_first) == [
        (first, "exa", set(), {CredentialOperation.SEARCH, CredentialOperation.FETCH})
    ]
    assert _sync_targets(assigned_first, None) == [
        (first, "exa", {CredentialOperation.SEARCH, CredentialOperation.FETCH}, set())
    ]
    assert _sync_targets(unassigned, narrowed_first) == [
        (first, "exa", set(), {CredentialOperation.SEARCH})
    ]
    assert _sync_targets(narrowed_first, unassigned) == [
        (first, "exa", {CredentialOperation.SEARCH}, set())
    ]
    assert _sync_targets(assigned_first, narrowed_first) == [
        (
            first,
            "exa",
            {CredentialOperation.SEARCH, CredentialOperation.FETCH},
            {CredentialOperation.SEARCH},
        )
    ]
    assert _sync_targets(narrowed_first, assigned_second) == [
        (first, "exa", {CredentialOperation.SEARCH}, set()),
        (second, "exa", set(), {CredentialOperation.FETCH}),
    ]
