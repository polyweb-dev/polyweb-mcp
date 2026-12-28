"""Structured MCP tool errors: one caller-safe shape for every execution failure."""

from __future__ import annotations

import json
from typing import Any

import pytest

from polyweb.infrastructure.resilience import ProviderOperationError
from polyweb.mcp.tool_errors import McpToolError, ToolFailure, tool_error
from polyweb.models.contracts import ProviderError
from polyweb.models.execution_failures import (
    ExecutionAllFailed,
    ExecutionAuthorityUnavailable,
    ExecutionBindingMissing,
    ExecutionNotPermitted,
    ExecutionQueueExpired,
    ExecutionQueueSaturated,
    ExecutionRequestInvalid,
    ExecutionStorageUnavailable,
)
from polyweb.models.provider_limits import LimitDeniedError, local_funds_denial, local_rate_denial
from polyweb.services.execution_forward import ExecutionForwardError


def _payload(error: Exception) -> dict[str, Any]:
    assert isinstance(error, McpToolError)
    payload = json.loads(str(error))
    # The shape is stable: every core key is present on every failure.
    assert set(payload) == {
        "code",
        "detail",
        "provider",
        "retryable",
        "retry_after_s",
        "billed",
        "request_id",
    }
    return payload


@pytest.mark.parametrize(
    ("category", "message", "retry_after", "retryable", "expected_billed"),
    [
        ("spend_exhausted", "provider spend is exhausted", None, False, False),
        (
            "rate_limited",
            "execution capacity is rate limited; retry after 9 seconds",
            9,
            True,
            False,
        ),
        (
            "queue_saturated",
            "execution capacity is rate limited or its queue is full",
            3,
            True,
            False,
        ),
        (
            "queue_expired",
            "the execution request deadline expired before forwarding",
            None,
            True,
            False,
        ),
        ("authority_unavailable", "execution is temporarily unavailable", None, True, False),
        ("execution_unavailable", "execution is temporarily unavailable", None, True, False),
        ("authentication_required", "not authenticated", None, False, False),
        ("not_permitted", "execution is not permitted", None, False, False),
        ("request_rejected", "execution request was rejected", None, False, False),
        ("invalid_response", "execution returned an invalid response", None, False, None),
    ],
)
def test_forwarded_failure_keeps_its_category_and_retry_hint(
    category: str,
    message: str,
    retry_after: int | None,
    retryable: bool,
    expected_billed: bool | None,
) -> None:
    error = ExecutionForwardError(message, category=category, retry_after_seconds=retry_after)

    assert _payload(tool_error(error)) == {
        "code": category,
        "detail": message,
        "provider": None,
        "retryable": retryable,
        "retry_after_s": retry_after,
        "billed": expected_billed,
        "request_id": None,
    }


@pytest.mark.parametrize(
    ("error", "code", "retryable", "retry_after", "expected_billed"),
    [
        (ExecutionQueueSaturated("the execution queue count bound is full", retry_after_seconds=4),
         "queue_saturated", True, 4, False),
        (ExecutionQueueExpired("the execution queue wait bound expired before dispatch"),
         "queue_expired", True, 1, False),
        (ExecutionAuthorityUnavailable("the execution authority is recovering"),
         "authority_unavailable", True, None, False),
        (ExecutionStorageUnavailable("the credential store is unavailable"),
         "execution_unavailable", True, None, False),
        (ExecutionNotPermitted("execution is not permitted"), "not_permitted", False, None, False),
        (ExecutionRequestInvalid("fanout needs two providers"),
         "request_rejected", False, None, False),
        (ExecutionBindingMissing("no provider is configured for this project"),
         "provider_not_configured", False, None, False),
        (ExecutionAllFailed("every provider failed"), "all_providers_failed", False, None, None),
    ],
    ids=lambda value: type(value).__name__ if isinstance(value, Exception) else None,
)  # fmt: skip
def test_local_execution_failure_keeps_its_safe_detail_and_retry_hint(
    error: Exception,
    code: str,
    retryable: bool,
    retry_after: int | None,
    expected_billed: bool | None,
) -> None:
    assert _payload(tool_error(error)) == {
        "code": code,
        "detail": str(error),
        "provider": None,
        "retryable": retryable,
        "retry_after_s": retry_after,
        "billed": expected_billed,
        "request_id": None,
    }


def test_local_rate_denial_names_its_provider_and_retry_after() -> None:
    denial = local_rate_denial("brave", retry_after_seconds=12)

    payload = _payload(tool_error(denial))

    assert payload["code"] == "rate_limited"
    assert payload["provider"] == "brave"
    assert payload["retry_after_s"] == 12
    assert payload["retryable"] is True
    assert "local rate window has no capacity" in payload["detail"]


def test_local_funds_denial_is_spend_exhausted_and_not_retryable() -> None:
    payload = _payload(tool_error(local_funds_denial("firecrawl")))

    assert payload["code"] == "spend_exhausted"
    assert payload["provider"] == "firecrawl"
    assert payload["retryable"] is False
    assert payload["retry_after_s"] is None
    assert "local budget is exhausted" in payload["detail"]


@pytest.mark.parametrize(
    ("status", "code", "details", "expected_code", "retryable", "retry_after"),
    [
        (402, "quota_exhausted", {}, "spend_exhausted", False, None),
        (402, "quota_exhausted", {"retry_after_seconds": 30}, "spend_exhausted", False, None),
        (
            429,
            "quota_exhausted",
            {"reason": "free_allowance_exhausted"},
            "spend_exhausted",
            False,
            None,
        ),
        (429, "rate_limited", {"retry_after_seconds": 30}, "rate_limited", True, 30),
        (None, "rate_limited", {"retry_after_seconds": 2.9}, "rate_limited", True, 2),
        (429, "rate_limited", {"retry_after_seconds": True}, "rate_limited", True, None),
        (429, "rate_limited", {"retry_after_seconds": 0}, "rate_limited", True, None),
        (403, "bot_blocked", {}, "provider_error", False, None),
    ],
)
def test_provider_failure_names_provider_and_maps_status(
    status: int | None,
    code: str,
    details: dict[str, Any],
    expected_code: str,
    retryable: bool,
    retry_after: int | None,
) -> None:
    error = ProviderOperationError(
        ProviderError(
            provider="tavily",
            code=code,
            message="Tavily is out of Credits. Wait until reset or upgrade.",
            retryable=expected_code == "rate_limited" or bool(details.get("retry_after_seconds")),
            status_code=status,
            details=details,
        )
    )

    payload = _payload(tool_error(error))

    assert payload["code"] == expected_code
    assert payload["provider"] == "tavily"
    assert payload["retryable"] is retryable
    assert payload["retry_after_s"] == retry_after
    assert (
        payload["detail"]
        == f"tavily: {code}: Tavily is out of Credits. Wait until reset or upgrade."
    )


def test_local_spend_exhausted_clamps_retryable_and_retry_after() -> None:
    denial = LimitDeniedError(
        ProviderError(
            provider="tavily",
            code="budget_exhausted",
            message="local budget is exhausted",
            status_code=402,
            retryable=True,
        ),
        refusal="funds",
        retry_after_seconds=45,
    )
    payload = _payload(tool_error(denial))
    assert (payload["code"], payload["retryable"], payload["retry_after_s"]) == (
        "spend_exhausted",
        False,
        None,
    )


@pytest.mark.parametrize(
    ("status_code", "error_code", "expected_mcp_code"),
    [
        (403, "policy_denied", "not_permitted"),
        (422, "team_pool_mapping_required", "request_rejected"),
        (422, "budget_price_unknown", "request_rejected"),
        (503, "route_suspended", "provider_error"),
    ],
)
def test_local_non_spend_limit_denials_preserve_status_and_mcp_parity(
    status_code: int,
    error_code: str,
    expected_mcp_code: str,
) -> None:
    denial = LimitDeniedError(
        ProviderError(
            provider="scrapecreators",
            code=error_code,
            message="blocked locally",
            retryable=False,
            status_code=status_code,
            details={"origin": "local", "reasons": [error_code]},
        ),
        refusal="funds",
        reasons=[error_code],
    )
    assert denial.status_code == status_code
    payload = _payload(tool_error(denial))
    assert payload["code"] == expected_mcp_code
    assert payload["code"] != "spend_exhausted"
    assert payload["provider"] == "scrapecreators"
    assert payload["retryable"] is False
    assert payload["billed"] is False


def test_local_provider_disabled_maps_distinct_code_and_display_name() -> None:
    from polyweb.models.execution_failures import provider_disabled_error

    payload = _payload(tool_error(provider_disabled_error(["scrapecreators"])))
    assert payload["code"] == "provider_disabled"
    assert payload["provider"] == "scrapecreators"
    assert payload["retryable"] is False
    assert payload["detail"] == "ScrapeCreators is disabled globally in System Providers"


def test_provider_detail_stays_redacted() -> None:
    secret = "sk-live-0123456789abcdef0123456789abcdef"
    error = ProviderOperationError(
        ProviderError(
            provider="exa",
            code="unauthorized",
            message=f"rejected api_key={secret} (Authorization: Bearer {secret})",
            status_code=401,
            details={"api_key": secret},
        )
    )

    text = str(tool_error(error))

    assert secret not in text
    assert json.loads(text)["provider"] == "exa"


def test_unrelated_errors_pass_through_unchanged() -> None:
    error = KeyError("not an execution failure")

    assert tool_error(error) is error


def test_tool_failure_serializes_as_one_json_object() -> None:
    error = McpToolError(ToolFailure(code="queue_expired", detail="délai", retryable=True))

    assert error.failure.code == "queue_expired"
    # Non-ASCII detail stays readable for clients that only show the text.
    assert str(error) == (
        '{"code": "queue_expired", "detail": "délai", "provider": null, '
        '"retryable": true, "retry_after_s": null, "billed": null, "request_id": null}'
    )
