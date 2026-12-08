"""Unit tests for vault pool validation and money conversion."""

from decimal import Decimal
from typing import cast

import pytest
from pydantic import ValidationError

from polyweb.models.credentials import CredentialOperation
from polyweb.models.vault import (
    KeyPoolCreate,
    KeyPoolRead,
    OperationLimit,
    OperationRate,
    PoolBudget,
    PoolRate,
)
from polyweb.services.control_errors import ResourceInvalid
from polyweb.services.key_pools import pool_budget, pool_rate, pool_values, validate_operations

_BOTH = frozenset({CredentialOperation.SEARCH, CredentialOperation.FETCH})


def test_operations_default_to_supported_capabilities() -> None:
    assert validate_operations("example", None, supported=_BOTH) == frozenset({"search", "fetch"})


def test_operations_use_provider_capability_when_supported_is_omitted() -> None:
    assert validate_operations("exa", None) == frozenset({"search", "fetch"})
    assert validate_operations("brave", None) == frozenset({"search"})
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
