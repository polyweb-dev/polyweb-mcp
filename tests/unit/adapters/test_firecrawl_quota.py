"""Firecrawl credit-usage polling: ``quota()``, its snapshot, and ``quota_after_error``.

``quota()`` reads ``GET /v2/team/credit-usage`` (shape recorded live in
``polyweb-provider-mock/tests/contract/recordings/firecrawl/credit_usage__*.json``)
through the adapter's runner and returns an authoritative credit snapshot.
Errors are classified for the caller: 402 is terminal ``quota_exhausted``,
429/5xx are retryable ``http_error``, other statuses are terminal, and a body
that is not a JSON object is ``invalid_response``.
"""

import json
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, cast

import httpx
import pytest
from pydantic import SecretStr

from polyweb.adapters import FirecrawlAdapter
from polyweb.infrastructure.resilience import ProviderOperationError, ResilientRunner
from polyweb.models.contracts import QuotaSource, UnitKind
from polyweb.models.provider_limits import AuthMode, UsageSyncRequest

_URL = "https://api.firecrawl.dev/v2/team/credit-usage"
_KEY = SecretStr("fc-test")
_RECORDED = {
    "success": True,
    "data": {
        "remainingCredits": 1294,
        "planCredits": 1000,
        "billingPeriodStart": "2026-10-21T12:18:58.225Z",
        "billingPeriodEnd": "2026-11-21T12:18:58.225Z",
    },
}


class _PassThroughRunner:
    """Runs the operation once and records the provider name it was run for."""

    def __init__(self) -> None:
        self.entries: list[str] = []

    async def run(self, provider: str, operation: Callable[[], Awaitable[Any]]) -> Any:
        self.entries.append(provider)
        return await operation()


class _Vendor:
    """A credit-usage endpoint that answers every request with one response."""

    def __init__(self, status: int = 200, **body: Any) -> None:
        self.status = status
        self.body = body
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return httpx.Response(self.status, **self.body)


def _adapter(
    vendor: _Vendor,
    *,
    api_key: SecretStr | None = _KEY,
    runner: Any = None,
    sdk: object | None = None,
) -> FirecrawlAdapter:
    client = httpx.AsyncClient(transport=httpx.MockTransport(vendor))
    return FirecrawlAdapter(
        client,
        runner=cast(Any, runner or _PassThroughRunner()),
        sdk_client=cast(Any, object() if sdk is None else sdk),
        api_key=api_key,
    )


async def _quota_error(vendor: _Vendor, **kwargs: Any) -> ProviderOperationError:
    with pytest.raises(ProviderOperationError) as excinfo:
        await _adapter(vendor, **kwargs).quota()
    return excinfo.value


# --- happy path ----------------------------------------------------------------


async def test_quota_reads_the_recorded_credit_usage_as_an_authoritative_snapshot() -> None:
    vendor = _Vendor(json=_RECORDED)
    runner = _PassThroughRunner()
    before = datetime.now(UTC)

    snapshot = await _adapter(vendor, runner=runner).quota()

    assert snapshot is not None
    assert snapshot.provider == "firecrawl"
    assert snapshot.source is QuotaSource.AUTHORITATIVE
    assert snapshot.remaining == Decimal("1294")
    assert snapshot.limit == Decimal("1000")
    assert snapshot.reset_at == datetime(2026, 11, 21, 12, 18, 58, 225000, tzinfo=UTC)
    assert snapshot.unit_kind is UnitKind.CREDIT
    assert snapshot.display_unit == "credits"
    assert snapshot.metadata == {"window": "monthly"}
    assert before <= snapshot.observed_at <= datetime.now(UTC)
    assert runner.entries == ["firecrawl"]
    [request] = vendor.requests
    assert request.method == "GET"
    assert str(request.url) == _URL
    assert request.headers["Authorization"] == "Bearer fc-test"


async def test_quota_reads_a_top_level_body_when_there_is_no_data_envelope() -> None:
    vendor = _Vendor(json={"remainingCredits": "12.5", "planCredits": 5000})

    snapshot = await _adapter(vendor).quota()

    assert snapshot is not None
    assert snapshot.remaining == Decimal("12.5")
    assert snapshot.limit == Decimal("5000")
    assert snapshot.reset_at is None


async def test_quota_ignores_a_non_object_data_field_and_reads_the_top_level_body() -> None:
    vendor = _Vendor(json={"data": [1, 2], "remainingCredits": 7, "planCredits": 1000})

    snapshot = await _adapter(vendor).quota()

    assert snapshot is not None
    assert snapshot.remaining == Decimal("7")
    assert snapshot.limit == Decimal("1000")


@pytest.mark.parametrize(
    "value",
    [None, "lots", True, float("nan"), float("inf"), float("-inf"), [5], {"credits": 5}],
)
async def test_quota_reports_an_unparseable_balance_as_unknown_not_zero(value: object) -> None:
    body = {"remainingCredits": value, "planCredits": value}
    vendor = _Vendor(content=_json_with_non_finite(body), headers=_JSON)

    snapshot = await _adapter(vendor).quota()

    assert snapshot is not None
    assert snapshot.remaining is None
    assert snapshot.limit is None
    assert snapshot.remaining_percent is None


async def test_quota_keeps_a_zero_balance_as_exhausted() -> None:
    vendor = _Vendor(json={"data": {"remainingCredits": 0, "planCredits": 1000}})

    snapshot = await _adapter(vendor).quota()

    assert snapshot is not None
    assert snapshot.remaining == Decimal("0")
    assert snapshot.remaining_percent == Decimal("0")


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        # A naive timestamp is read as UTC.
        ("2026-04-01T00:00:00", datetime(2026, 4, 1, tzinfo=UTC)),
        # An offset timestamp is converted to UTC, not relabelled.
        ("2026-04-01T02:30:00+02:30", datetime(2026, 4, 1, tzinfo=UTC)),
        ("2026-04-01T00:00:00Z", datetime(2026, 4, 1, tzinfo=UTC)),
    ],
)
async def test_quota_normalizes_the_billing_period_end_to_utc(raw: str, expected: datetime) -> None:
    vendor = _Vendor(json={"data": {"remainingCredits": 1, "billingPeriodEnd": raw}})

    snapshot = await _adapter(vendor).quota()

    assert snapshot is not None
    assert snapshot.reset_at == expected
    assert snapshot.reset_at is not None
    assert snapshot.reset_at.utcoffset() == timedelta(0)


@pytest.mark.parametrize("raw", ["next month", "", 1_775_001_600, None])
async def test_quota_reports_an_unreadable_billing_period_end_as_unknown(raw: object) -> None:
    vendor = _Vendor(json={"data": {"remainingCredits": 1, "billingPeriodEnd": raw}})

    snapshot = await _adapter(vendor).quota()

    assert snapshot is not None
    assert snapshot.reset_at is None
    assert snapshot.remaining == Decimal("1")


@pytest.mark.parametrize("raw", [-25, -0.5])
async def test_quota_reports_an_overdrawn_balance_as_exhausted_not_unknown(raw: object) -> None:
    vendor = _Vendor(json={"data": {"remainingCredits": raw, "planCredits": 1000}})

    snapshot = await _adapter(vendor).quota()

    assert snapshot is not None
    assert snapshot.remaining == Decimal("0")
    assert snapshot.remaining_percent == Decimal("0")


async def test_quota_keeps_the_balance_when_the_billing_period_end_is_out_of_range() -> None:
    # Valid ISO text whose UTC conversion falls before datetime.min.
    raw = "0001-01-01T00:00:00+01:00"
    vendor = _Vendor(json={"data": {"remainingCredits": 40, "billingPeriodEnd": raw}})

    snapshot = await _adapter(vendor).quota()

    assert snapshot is not None
    assert snapshot.remaining == Decimal("40")
    assert snapshot.reset_at is None


async def test_usage_snapshot_reads_the_same_overdraft_and_reset_rules_as_quota() -> None:
    raw = "0001-01-01T00:00:00+01:00"
    vendor = _Vendor(json={"data": {"remainingCredits": -3, "billingPeriodEnd": raw}})
    sync = UsageSyncRequest(
        provider="firecrawl",
        auth_mode=AuthMode.KEYED,
        observed_at=datetime(2026, 3, 10, tzinfo=UTC),
    )

    snapshot = await _adapter(vendor).usage_snapshot(sync)

    assert snapshot is not None
    assert snapshot.remaining == Decimal("0")
    assert snapshot.reset_at is None


# --- failure classification -----------------------------------------------------


async def test_quota_without_an_api_key_fails_closed_before_any_request() -> None:
    vendor = _Vendor(json=_RECORDED)
    runner = _PassThroughRunner()

    error = await _quota_error(vendor, api_key=None, runner=runner)

    assert error.error.provider == "firecrawl"
    assert error.error.code == "configuration_error"
    assert error.error.retryable is False
    assert vendor.requests == []
    assert runner.entries == []


async def test_quota_402_is_terminal_quota_exhaustion() -> None:
    error = await _quota_error(_Vendor(402, json={"success": False, "error": "Payment Required"}))

    assert error.error.provider == "firecrawl"
    assert error.error.code == "quota_exhausted"
    assert error.error.retryable is False
    assert error.error.status_code == 402
    assert "out of credits" in error.error.message


@pytest.mark.parametrize("status", [429, 500, 502, 503, 504])
async def test_quota_rate_limit_and_server_errors_are_retryable(status: int) -> None:
    error = await _quota_error(_Vendor(status, json={"success": False}))

    assert error.error.code == "http_error"
    assert error.error.retryable is True
    assert error.error.status_code == status
    assert error.error.message == f"HTTP {status}"


@pytest.mark.parametrize("status", [400, 401, 403, 404, 408, 501])
async def test_quota_other_http_errors_are_terminal(status: int) -> None:
    error = await _quota_error(_Vendor(status, json={"success": False, "error": "nope"}))

    assert error.error.code == "http_error"
    assert error.error.retryable is False
    assert error.error.status_code == status
    assert error.error.message == f"HTTP {status}"


async def test_quota_retries_a_503_through_the_shared_runner_then_reports_it_retryable() -> None:
    vendor = _Vendor(503, json={"success": False})

    async def no_sleep(_delay: float) -> None:
        return None

    client = httpx.AsyncClient(transport=httpx.MockTransport(vendor))
    runner = ResilientRunner(client, max_attempts=2, sleeper=no_sleep)
    adapter = FirecrawlAdapter(client, runner=runner, sdk_client=cast(Any, object()), api_key=_KEY)

    with pytest.raises(ProviderOperationError) as excinfo:
        await adapter.quota()

    assert len(vendor.requests) == 2
    assert excinfo.value.error.retryable is True
    assert excinfo.value.error.status_code == 503


@pytest.mark.parametrize(
    "response",
    [
        {"content": b"not json", "headers": {"content-type": "application/json"}},
        {"json": [{"remainingCredits": 5}]},
        {"json": "credits"},
        {"json": None},
    ],
)
async def test_quota_body_that_is_not_a_json_object_is_invalid_response(
    response: dict[str, Any],
) -> None:
    error = await _quota_error(_Vendor(200, **response))

    assert error.error.provider == "firecrawl"
    assert error.error.code == "invalid_response"
    assert error.error.retryable is False
    assert error.error.status_code is None


async def test_quota_error_messages_never_carry_the_api_key_or_the_vendor_body() -> None:
    vendor = _Vendor(401, json={"success": False, "error": "Unauthorized: Invalid token fc-test"})

    error = await _quota_error(vendor)

    assert "fc-test" not in error.error.message
    assert "Unauthorized" not in error.error.message


# --- quota_after_error ------------------------------------------------------------


@pytest.mark.parametrize("status", [402, 429])
async def test_quota_after_an_exhaustion_or_rate_signal_polls_credit_usage(status: int) -> None:
    vendor = _Vendor(json=_RECORDED)

    snapshot = await _adapter(vendor).quota_after_error(status)

    assert snapshot is not None
    assert snapshot.remaining == Decimal("1294")
    assert len(vendor.requests) == 1


@pytest.mark.parametrize("status", [None, 400, 401, 403, 404, 408, 500, 503])
async def test_quota_after_other_errors_does_not_poll(status: int | None) -> None:
    vendor = _Vendor(json=_RECORDED)

    assert await _adapter(vendor).quota_after_error(status) is None
    assert vendor.requests == []


async def test_quota_after_error_does_not_poll_on_the_legacy_sdk_surface() -> None:
    class _LegacySDK:
        async def search(self, **_kwargs: object) -> object:
            return {}

    vendor = _Vendor(json=_RECORDED)

    assert await _adapter(vendor, sdk=_LegacySDK()).quota_after_error(402) is None
    assert vendor.requests == []


_JSON = {"content-type": "application/json"}


def _json_with_non_finite(body: dict[str, object]) -> bytes:
    """Encode ``body`` the way a lenient vendor would, NaN/Infinity included."""

    return json.dumps(body).encode()


# --- usage_snapshot: the limits-sync reader of the same endpoint ------------------


def _sync() -> UsageSyncRequest:
    return UsageSyncRequest(
        provider="firecrawl",
        auth_mode=AuthMode.KEYED,
        observed_at=datetime(2026, 3, 10, tzinfo=UTC),
    )


@pytest.mark.parametrize(
    ("plan", "name"),
    [
        (1000, "Free plan (1,000 monthly credits)"),
        (5000, "Hobby plan (5,000 monthly credits)"),
        (100000, "Standard plan (100,000 monthly credits)"),
        (777, "Documented plan (777 monthly credits)"),
        (None, "Free plan (1,000 monthly credits)"),
    ],
)
async def test_usage_snapshot_names_the_plan_from_its_credit_allowance(
    plan: int | None, name: str
) -> None:
    vendor = _Vendor(json={"data": {"remainingCredits": 10, "planCredits": plan}})

    snapshot = await _adapter(vendor).usage_snapshot(_sync())

    assert snapshot is not None
    assert snapshot.plan_name == name
    assert snapshot.allowance == (None if plan is None else Decimal(plan))


@pytest.mark.parametrize(("status", "retryable"), [(503, True), (429, True), (404, False)])
async def test_usage_snapshot_http_errors_are_vendor_errors_classified_by_status(
    status: int, retryable: bool
) -> None:
    with pytest.raises(ProviderOperationError) as excinfo:
        await _adapter(_Vendor(status, json={})).usage_snapshot(_sync())

    assert excinfo.value.error.code == "vendor_error"
    assert excinfo.value.error.retryable is retryable
    assert excinfo.value.error.status_code == status


async def test_usage_snapshot_unexpected_request_failure_is_a_terminal_vendor_error() -> None:
    def broken(_request: httpx.Request) -> httpx.Response:
        raise RuntimeError("boom")

    adapter = FirecrawlAdapter(
        httpx.AsyncClient(transport=httpx.MockTransport(broken)),
        sdk_client=cast(Any, object()),
        api_key=_KEY,
    )

    with pytest.raises(ProviderOperationError) as excinfo:
        await adapter.usage_snapshot(_sync())

    assert excinfo.value.error.code == "vendor_error"
    assert excinfo.value.error.retryable is False


@pytest.mark.parametrize(
    "response",
    [{"content": b"{", "headers": {"content-type": "application/json"}}, {"json": [1]}],
)
async def test_usage_snapshot_malformed_body_is_a_terminal_invalid_response(
    response: dict[str, Any],
) -> None:
    with pytest.raises(ProviderOperationError) as excinfo:
        await _adapter(_Vendor(200, **response)).usage_snapshot(_sync())

    assert excinfo.value.error.code == "invalid_response"
    assert excinfo.value.error.retryable is False
