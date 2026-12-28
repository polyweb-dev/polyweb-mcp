import json
from typing import Any
from uuid import uuid4

import httpx
import pytest
from pydantic import SecretStr

from polyweb.infrastructure.observability import error_reason_of, error_type_of
from polyweb.infrastructure.observability_asgi import trusted_trace_parent
from polyweb.mcp.tool_errors import McpToolError, tool_error
from polyweb.models.contracts import SearchRequest
from polyweb.models.projects import ProjectApiKeyPrincipal
from polyweb.models.provider_limits import LimitOperation, local_funds_denial
from polyweb.routers.api import limit_denial_response
from polyweb.services.execution_forward import ExecutionForwarder, ExecutionForwardError


def test_forwarded_trace_uses_verified_project_with_omitted_body_project() -> None:
    project_id = uuid4()
    trace_id, span_id = "1" * 32, "2" * 16
    headers, _ = ExecutionForwarder._forward_request_headers(
        "/search",
        {"query": "example"},
        credential=SecretStr("secret"),
        project_id=project_id,
        trace_id=trace_id,
        parent_span_id=span_id,
        deadline_ms=None,
    )
    principal = ProjectApiKeyPrincipal(
        api_key_id=uuid4(), project_id=project_id, scopes=frozenset({"search.execute"})
    )
    scope: dict[str, Any] = {
        "type": "http",
        "method": "POST",
        "path": "/search",
        "headers": [(key.lower().encode(), value.encode()) for key, value in headers.items()],
        "state": {"user": principal, "forwarding_credential": "secret"},
    }
    assert trusted_trace_parent(scope) == (trace_id, span_id)
    scope["state"]["user"] = principal.model_copy(update={"project_id": uuid4()})
    assert trusted_trace_parent(scope) is None


@pytest.mark.asyncio
async def test_forwarded_429_quota_exhausted_maps_to_non_retryable_spend_exhausted() -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(
            429,
            headers={"Retry-After": "60"},
            json={
                "detail": "daily free allowance exhausted",
                "provider": "tinyfish",
                "code": "quota_exhausted",
                "status_code": 429,
            },
        )

    async with httpx.AsyncClient(
        base_url="http://authority.local", transport=httpx.MockTransport(handler)
    ) as client:
        forwarder = ExecutionForwarder("http://authority.local", client=client)
        with pytest.raises(ExecutionForwardError) as raised:
            await forwarder.search(
                SearchRequest(query="quota"),
                credential=SecretStr("pw_test_key"),
            )

    err = raised.value
    assert err.category == "spend_exhausted"
    assert err.provider == "tinyfish"
    assert err.retry_after_seconds is None
    assert str(err) == "provider spend is exhausted"

    mcp_err = tool_error(err)
    assert isinstance(mcp_err, McpToolError)
    assert json.loads(str(mcp_err)) == {
        "code": "spend_exhausted",
        "detail": "provider spend is exhausted",
        "provider": "tinyfish",
        "retryable": False,
        "retry_after_s": None,
        "billed": False,
        "request_id": None,
    }


@pytest.mark.asyncio
async def test_forwarded_ordinary_429_stays_retryable_rate_limited() -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(
            429,
            headers={"Retry-After": "7"},
            json={
                "detail": "rate limit exceeded",
                "provider": "tinyfish",
                "code": "rate_limited",
                "status_code": 429,
            },
        )

    async with httpx.AsyncClient(
        base_url="http://authority.local", transport=httpx.MockTransport(handler)
    ) as client:
        forwarder = ExecutionForwarder("http://authority.local", client=client)
        with pytest.raises(ExecutionForwardError) as raised:
            await forwarder.search(
                SearchRequest(query="rate"),
                credential=SecretStr("pw_test_key"),
            )

    err = raised.value
    assert err.category == "rate_limited"
    assert err.retry_after_seconds == 7

    mcp_err = tool_error(err)
    assert isinstance(mcp_err, McpToolError)
    payload = json.loads(str(mcp_err))
    assert payload["code"] == "rate_limited"
    assert payload["retryable"] is True
    assert payload["retry_after_s"] == 7


@pytest.mark.asyncio
async def test_forwarded_402_nested_detail_extracts_provider_and_budget_code() -> None:
    denial = local_funds_denial(
        "firecrawl", operation=LimitOperation.SEARCH, reasons=["budget_exhausted"]
    )
    wire = limit_denial_response(denial)

    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(
            wire.status_code, content=wire.body, headers={"content-type": "application/json"}
        )

    async with httpx.AsyncClient(
        base_url="http://authority.local", transport=httpx.MockTransport(handler)
    ) as client:
        forwarder = ExecutionForwarder("http://authority.local", client=client)
        with pytest.raises(ExecutionForwardError) as raised:
            await forwarder.search(SearchRequest(query="budget"), credential=SecretStr("pw_test"))

    err = raised.value
    assert (err.provider, err.error_code, err.status_code) == ("firecrawl", "budget_exhausted", 402)
    assert error_type_of(err) == "budget_exhausted"
    assert error_reason_of(err) == "Firecrawl budget exhausted; vendor call skipped"
    mcp_payload = json.loads(str(tool_error(err)))
    assert mcp_payload["provider"] == "firecrawl"
    assert mcp_payload["code"] == "spend_exhausted"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "body", "exp_cat", "exp_prov", "exp_billed", "exp_retry", "exp_substr"),
    [
        (
            402,
            {
                "code": "budget_exhausted",
                "provider": "exa",
                "billed": False,
                "retryable": False,
                "request_id": "a" * 32,
                "cap_usd": "5",
                "remaining_usd": "0",
                "window": "month",
                "reset_at": "2026-05-01T00:00:00+00:00",
            },
            "spend_exhausted",
            "exa",
            False,
            False,
            "cap=$5, remaining=$0, window=month",
        ),
        (
            502,
            {
                "code": "bot_blocked",
                "provider": "firecrawl",
                "status_code": 403,
                "billed": False,
                "retryable": False,
                "request_id": "b" * 32,
                "detail": "raw secret=sk-secret-1234567890",
            },
            "provider_error",
            "firecrawl",
            False,
            False,
            "Firecrawl target blocked automated access (HTTP 403)",
        ),
        (
            502,
            {
                "code": "bot_blocked",
                "provider": "firecrawl",
                "status_code": 403,
                "retryable": False,
                "request_id": "1" * 32,
            },
            "provider_error",
            "firecrawl",
            None,
            False,
            "Firecrawl target blocked automated access (HTTP 403)",
        ),
        (
            503,
            {
                "code": "execution_unavailable",
                "provider": "brave",
                "billed": False,
                "retryable": True,
                "request_id": "2" * 32,
            },
            "execution_unavailable",
            "brave",
            False,
            True,
            "Execution backend or store is temporarily unavailable",
        ),
        (
            503,
            {
                "code": "authority_unavailable",
                "provider": "brave",
                "billed": False,
                "retryable": True,
                "request_id": "3" * 32,
            },
            "authority_unavailable",
            "brave",
            False,
            True,
            "Execution authority is temporarily unavailable",
        ),
        (
            502,
            {
                "code": "provider_error",
                "provider": "firecrawl",
                "billed": True,
                "retryable": False,
                "request_id": "c" * 32,
            },
            "provider_error",
            "firecrawl",
            True,
            False,
            "Firecrawl request failed",
        ),
        (
            503,
            {
                "code": "provider_not_configured",
                "provider": "brave",
                "billed": False,
                "retryable": False,
                "request_id": "d" * 32,
            },
            "provider_not_configured",
            "brave",
            False,
            False,
            "No eligible Brave Search pool is configured",
        ),
        (
            500,
            {
                "code": "all_providers_failed",
                "provider": "aggregated",
                "billed": None,
                "retryable": False,
                "request_id": "e" * 32,
            },
            "all_providers_failed",
            "aggregated",
            None,
            False,
            "All candidate providers failed",
        ),
        (
            422,
            {
                "code": "bad_request",
                "provider": "exa",
                "billed": False,
                "retryable": False,
                "request_id": "f" * 32,
            },
            "request_rejected",
            "exa",
            False,
            False,
            "Exa rejected the request options",
        ),
    ],
)
async def test_forwarded_structured_errors_unmasked_with_billing_id_and_budget(
    status: int,
    body: dict[str, Any],
    exp_cat: str,
    exp_prov: str,
    exp_billed: bool | None,
    exp_retry: bool,
    exp_substr: str,
) -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json=body)

    async with httpx.AsyncClient(
        base_url="http://authority.local", transport=httpx.MockTransport(handler)
    ) as client:
        fwd = ExecutionForwarder("http://authority.local", client=client)
        with pytest.raises(ExecutionForwardError) as raised:
            await fwd.search(SearchRequest(query="probe"), credential=SecretStr("pw_test"))

    payload = json.loads(str(tool_error(raised.value)))
    assert (payload["code"], payload["provider"], payload["billed"], payload["retryable"]) == (
        exp_cat,
        exp_prov,
        exp_billed,
        exp_retry,
    )
    assert payload["request_id"] == body["request_id"]
    assert exp_substr in payload["detail"]
    assert "sk-secret" not in payload["detail"]
    if status == 402:
        assert (payload["cap_usd"], payload["remaining_usd"], payload["window"]) == (
            "5",
            "0",
            "month",
        )
        assert payload["reset_at"] == "2026-05-01T00:00:00+00:00"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "body", "headers", "exp_code", "exp_rid"),
    [
        (401, {"detail": "nope"}, {"x-request-id": "4" * 32}, "authentication_required", "4" * 32),
        (403, {"detail": "denied", "request_id": "5" * 32}, {}, "not_permitted", "5" * 32),
        (
            504,
            {
                "code": "cache_only_miss",
                "operation": "search",
                "cache_mode": "cache_only",
                "bypass_reason": "cache_miss",
                "request_id": "6" * 32,
            },
            {},
            "cache_only_miss",
            "6" * 32,
        ),
    ],
)
async def test_forwarded_auth_and_cache_miss_preserve_wire_request_id(
    status: int, body: dict[str, Any], headers: dict[str, str], exp_code: str, exp_rid: str
) -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json=body, headers=headers)

    async with httpx.AsyncClient(
        base_url="http://authority.local", transport=httpx.MockTransport(handler)
    ) as client:
        fwd = ExecutionForwarder("http://authority.local", client=client)
        with pytest.raises(ExecutionForwardError) as raised:
            await fwd.search(SearchRequest(query="probe"), credential=SecretStr("pw_test"))

    payload = json.loads(str(tool_error(raised.value)))
    assert (payload["code"], payload["request_id"], payload["billed"]) == (exp_code, exp_rid, False)
    if status == 403:
        assert payload["provider"] is None
        assert payload["detail"] == "execution is not permitted"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("code", "reasons", "status_code", "exp_mcp_code", "exp_detail"),
    [
        (
            "policy_denied",
            (),
            403,
            "not_permitted",
            "ScrapeCreators request blocked by project cost policy",
        ),
        (
            "policy_denied",
            ("url_multiplier_bypass_denied",),
            403,
            "not_permitted",
            "ScrapeCreators rejected cost-multiplier parameters inside target URL",
        ),
        (
            "policy_denied",
            ("multi_credit_disabled",),
            403,
            "not_permitted",
            "ScrapeCreators multi-credit operations are disabled by project policy",
        ),
        (
            "team_pool_mapping_required",
            (),
            422,
            "request_rejected",
            "ScrapeCreators shared credentials require an explicit team pool",
        ),
        (
            "budget_price_unknown",
            (),
            422,
            "request_rejected",
            "ScrapeCreators request has no known price under a finite budget",
        ),
        (
            "route_suspended",
            (),
            503,
            "provider_error",
            "ScrapeCreators route is suspended after an observed overcharge",
        ),
    ],
)
async def test_forwarded_scrapecreators_refusals_match_local_mcp_parity(
    code: str, reasons: tuple[str, ...], status_code: int, exp_mcp_code: str, exp_detail: str
) -> None:
    from polyweb.models.contracts import ProviderError
    from polyweb.models.provider_limits import LimitDeniedError

    denial = LimitDeniedError(
        ProviderError(
            provider="scrapecreators",
            code=code,
            message=f"local {code} refusal",
            retryable=False,
            status_code=status_code,
            details={"origin": "local", "reason": code, "reasons": list(reasons)},
        ),
        refusal="funds",
        reasons=list(reasons),
    )
    wire = limit_denial_response(denial)
    local_payload = json.loads(str(tool_error(denial)))

    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(
            wire.status_code,
            content=wire.body,
            headers={"content-type": "application/json", "x-request-id": "7" * 32},
        )

    async with httpx.AsyncClient(
        base_url="http://authority.local", transport=httpx.MockTransport(handler)
    ) as client:
        fwd = ExecutionForwarder("http://authority.local", client=client)
        with pytest.raises(ExecutionForwardError) as raised:
            await fwd.search(SearchRequest(query="probe"), credential=SecretStr("pw_test"))

    fwd_payload = json.loads(str(tool_error(raised.value)))
    for key in ("code", "provider", "retryable", "billed"):
        assert fwd_payload[key] == local_payload[key]
    assert (
        fwd_payload["code"],
        fwd_payload["provider"],
        fwd_payload["retryable"],
        fwd_payload["billed"],
        fwd_payload["request_id"],
        fwd_payload["detail"],
    ) == (exp_mcp_code, "scrapecreators", False, False, "7" * 32, exp_detail)


@pytest.mark.asyncio
async def test_forwarded_provider_disabled_and_local_422_detail_redacted() -> None:
    for status, body, exp_code, exp_detail in (
        (
            503,
            {
                "detail": "ScrapeCreators is disabled globally in System Providers",
                "code": "provider_disabled",
                "provider": "scrapecreators",
                "retryable": False,
            },
            "provider_disabled",
            "ScrapeCreators is disabled globally in System Providers",
        ),
        (
            422,
            {
                "detail": "unsupported host 'example.com' for sc_live_secretvalue999",
                "code": "request_rejected",
                "provider": "scrapecreators",
                "retryable": False,
            },
            "request_rejected",
            "unsupported host 'example.com' for [REDACTED]",
        ),
    ):
        async with httpx.AsyncClient(
            base_url="http://authority.local",
            transport=httpx.MockTransport(lambda _, s=status, b=body: httpx.Response(s, json=b)),
        ) as client:
            fwd = ExecutionForwarder("http://authority.local", client=client)
            with pytest.raises(ExecutionForwardError) as raised:
                await fwd.search(SearchRequest(query="probe"), credential=SecretStr("pw_test"))
        p = json.loads(str(tool_error(raised.value)))
        assert (p["code"], p["provider"], p["retryable"], p["detail"]) == (
            exp_code,
            "scrapecreators",
            False,
            exp_detail,
        )
        assert "sc_live_secretvalue999" not in p["detail"]
