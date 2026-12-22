"""Unit tests for ScrapeCreators project cost controls, policy enforcement, and evidence rules."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest
from pydantic import AnyHttpUrl, ValidationError

from polyweb.adapters._scrapecreators_support import canonicalize_public_url
from polyweb.configuration.provider_config import ProviderName, get_provider_configs
from polyweb.models.contracts import FetchRequest, SearchRequest
from polyweb.models.projects import ExecutionSettings
from polyweb.models.provider_limits import LimitDeniedError, LimitOperation
from polyweb.models.provider_options import (
    FetchProviderOptions,
    ScrapeCreatorsFetchOptions,
    ScrapeCreatorsSearchOptions,
    SearchProviderOptions,
)
from polyweb.models.settings import SystemExecutionDefaults
from polyweb.models.settlement import (
    ReconciliationEvidenceKind,
    ScrapeCreatorsProjectPolicy,
    SuspendedRouteRecord,
)
from polyweb.persistence.settlement import resolve_scrapecreators_policy_from_docs
from polyweb.services.scrapecreators_policy import (
    check_paid_ai_transcript_budget,
    enforce_route_not_suspended,
    enforce_scrapecreators_policy,
    scrapecreators_route_plan,
)
from polyweb.services.settlement import UntrustworthyEvidenceError, validate_reconciliation_evidence

FIXED_AT = datetime(2026, 6, 15, 12, 0, 0, tzinfo=UTC)


def test_scrapecreators_remains_disabled_by_default() -> None:
    cfg = get_provider_configs()[ProviderName.SCRAPECREATORS]
    assert cfg.enabled is False
    assert cfg.enable_mask == 6


def test_execution_settings_validate_scrapecreators_controls() -> None:
    defaults = SystemExecutionDefaults()
    assert defaults.scrapecreators_max_credits_per_call == 1
    assert defaults.scrapecreators_multi_credit_enabled is False
    assert defaults.scrapecreators_paid_transcript_enabled is False

    # Valid combinations
    ExecutionSettings(
        scrapecreators_max_credits_per_call=10,
        scrapecreators_multi_credit_enabled=True,
        scrapecreators_paid_transcript_enabled=False,
    )
    ExecutionSettings(
        scrapecreators_max_credits_per_call=30,
        scrapecreators_multi_credit_enabled=True,
        scrapecreators_paid_transcript_enabled=True,
    )

    # Invalid types / bounds / cross-field combos
    invalid_payloads: list[dict[str, object]] = [
        {"scrapecreators_max_credits_per_call": 0},
        {"scrapecreators_max_credits_per_call": -5},
        {"scrapecreators_max_credits_per_call": 101},
        {"scrapecreators_max_credits_per_call": True},
        {"scrapecreators_max_credits_per_call": "10"},
        {"scrapecreators_multi_credit_enabled": 1},
        {"scrapecreators_multi_credit_enabled": "true"},
        {"scrapecreators_paid_transcript_enabled": 0},
        {
            "scrapecreators_max_credits_per_call": 1,
            "scrapecreators_multi_credit_enabled": True,
        },
        {
            "scrapecreators_max_credits_per_call": 10,
            "scrapecreators_multi_credit_enabled": False,
            "scrapecreators_paid_transcript_enabled": True,
        },
        {
            "scrapecreators_max_credits_per_call": 9,
            "scrapecreators_multi_credit_enabled": True,
            "scrapecreators_paid_transcript_enabled": True,
        },
    ]
    for payload in invalid_payloads:
        with pytest.raises(ValidationError):
            ExecutionSettings.model_validate(payload)


def test_corrupt_settings_documents_fail_closed_to_default_policy() -> None:
    policy = resolve_scrapecreators_policy_from_docs(
        {"execution": {"scrapecreators_max_credits_per_call": 999}},
        {"execution": {"scrapecreators_multi_credit_enabled": "yes"}},
    )
    assert policy == ScrapeCreatorsProjectPolicy(
        max_credits_per_call=1,
        multi_credit_enabled=False,
        paid_transcript_enabled=False,
    )


@pytest.mark.parametrize(
    ("request_obj", "operation", "required_credits"),
    [
        (
            FetchRequest(
                url=AnyHttpUrl("https://www.instagram.com/p/SYNTH1/"),
                provider_options=FetchProviderOptions(
                    scrapecreators=ScrapeCreatorsFetchOptions(download_media=True)
                ),
            ),
            LimitOperation.FETCH,
            10,
        ),
        (
            FetchRequest(
                url=AnyHttpUrl("https://www.tiktok.com/@synth/video/123456"),
                provider_options=FetchProviderOptions(
                    scrapecreators=ScrapeCreatorsFetchOptions(download_media=True)
                ),
            ),
            LimitOperation.FETCH,
            10,
        ),
        (
            FetchRequest(
                url=AnyHttpUrl("https://truthsocial.com/@synth/posts/999"),
                provider_options=FetchProviderOptions(
                    scrapecreators=ScrapeCreatorsFetchOptions(download_media=True)
                ),
            ),
            LimitOperation.FETCH,
            10,
        ),
        (
            FetchRequest(
                url=AnyHttpUrl("https://www.instagram.com/p/SYNTH1/"),
                provider_options=FetchProviderOptions(
                    scrapecreators=ScrapeCreatorsFetchOptions(
                        resource="comments", include_replies=True
                    )
                ),
            ),
            LimitOperation.FETCH,
            15,
        ),
        (
            SearchRequest(
                query="acme",
                provider_options=SearchProviderOptions(
                    scrapecreators=ScrapeCreatorsSearchOptions(
                        platform="google",
                        resource="company_ads",
                        domain="example.com",
                        get_ad_details=True,
                    )
                ),
            ),
            LimitOperation.SEARCH,
            25,
        ),
        (
            FetchRequest(
                url=AnyHttpUrl("https://www.tiktok.com/@synth"),
                provider_options=FetchProviderOptions(
                    scrapecreators=ScrapeCreatorsFetchOptions(resource="audience")
                ),
            ),
            LimitOperation.FETCH,
            26,
        ),
    ],
)
def test_multi_credit_routes_respect_toggle_and_ceiling(
    request_obj: SearchRequest | FetchRequest,
    operation: LimitOperation,
    required_credits: int,
) -> None:
    plan = scrapecreators_route_plan(request_obj)
    assert plan.max_credits == required_credits

    # Default (1, False, False) blocks with 403 multi_credit_disabled
    with pytest.raises(LimitDeniedError) as exc_default:
        enforce_scrapecreators_policy(
            request_obj, plan, ScrapeCreatorsProjectPolicy(), operation=operation
        )
    assert exc_default.value.error.status_code == 403
    assert "multi_credit_disabled" in exc_default.value.reasons

    # Toggle enabled but ceiling below route cost -> 403 max_credits_per_call_exceeded
    low_policy = ScrapeCreatorsProjectPolicy(
        max_credits_per_call=required_credits - 1,
        multi_credit_enabled=True,
    )
    with pytest.raises(LimitDeniedError) as exc_low:
        enforce_scrapecreators_policy(request_obj, plan, low_policy, operation=operation)
    assert exc_low.value.error.status_code == 403
    assert "max_credits_per_call_exceeded" in exc_low.value.reasons

    # Toggle enabled and ceiling >= required -> permitted
    ok_policy = ScrapeCreatorsProjectPolicy(
        max_credits_per_call=required_credits,
        multi_credit_enabled=True,
    )
    enforce_scrapecreators_policy(request_obj, plan, ok_policy, operation=operation)


def test_url_multiplier_smuggling_is_blocked_and_stripped() -> None:
    smuggled_url = "https://www.instagram.com/p/SYNTH1/?download_media=true&foo=bar"
    assert canonicalize_public_url(smuggled_url) == "https://www.instagram.com/p/SYNTH1/?foo=bar"

    req = FetchRequest(url=AnyHttpUrl(smuggled_url))
    plan = scrapecreators_route_plan(req)
    with pytest.raises(LimitDeniedError) as exc_info:
        enforce_scrapecreators_policy(
            req,
            plan,
            ScrapeCreatorsProjectPolicy(max_credits_per_call=25, multi_credit_enabled=True),
            operation=LimitOperation.FETCH,
        )
    assert exc_info.value.error.status_code == 403
    assert "url_multiplier_bypass_denied" in exc_info.value.reasons


def test_paid_ai_transcription_pricing_and_unbounded_rejection() -> None:
    off_policy = ScrapeCreatorsProjectPolicy(
        max_credits_per_call=30,
        multi_credit_enabled=True,
        paid_transcript_enabled=False,
    )
    on_policy = ScrapeCreatorsProjectPolicy(
        max_credits_per_call=30,
        multi_credit_enabled=True,
        paid_transcript_enabled=True,
    )

    # Exact formula when upstream duration cap IS enforced: 60s=10, 177s=30
    assert (
        check_paid_ai_transcript_budget(
            on_policy, duration_seconds=60, upstream_duration_enforced=True
        )
        == 10
    )
    assert (
        check_paid_ai_transcript_budget(
            on_policy, duration_seconds=177, upstream_duration_enforced=True
        )
        == 30
    )

    # Caller-supplied duration alone (upstream_duration_enforced=False) MUST fail closed (422)
    with pytest.raises(LimitDeniedError) as exc_unbounded:
        check_paid_ai_transcript_budget(
            on_policy, duration_seconds=60, upstream_duration_enforced=False
        )
    assert exc_unbounded.value.error.status_code == 422
    assert "unbounded_paid_transcript" in exc_unbounded.value.reasons

    # Exceeding ceiling rejects 403 even when bounded
    tight_policy = ScrapeCreatorsProjectPolicy(
        max_credits_per_call=20,
        multi_credit_enabled=True,
        paid_transcript_enabled=True,
    )
    with pytest.raises(LimitDeniedError) as exc_cap:
        check_paid_ai_transcript_budget(
            tight_policy, duration_seconds=177, upstream_duration_enforced=True
        )
    assert exc_cap.value.error.status_code == 403

    # Request carrying allow_long_transcription=True: 403 if toggle off, 422 if toggle on
    req = FetchRequest.model_construct(
        url=AnyHttpUrl("https://www.instagram.com/p/SYNTH1/"),
        provider_options=FetchProviderOptions.model_construct(
            scrapecreators=ScrapeCreatorsFetchOptions.model_construct(
                resource="transcript", allow_long_transcription=True
            )
        ),
    )
    plan = scrapecreators_route_plan(req)
    with pytest.raises(LimitDeniedError) as exc_off:
        enforce_scrapecreators_policy(req, plan, off_policy, operation=LimitOperation.FETCH)
    assert exc_off.value.error.status_code == 403
    assert "paid_transcript_disabled" in exc_off.value.reasons

    with pytest.raises(LimitDeniedError) as exc_on:
        enforce_scrapecreators_policy(req, plan, on_policy, operation=LimitOperation.FETCH)
    assert exc_on.value.error.status_code == 422
    assert "unbounded_paid_transcript" in exc_on.value.reasons


def test_route_suspension_guard_blocks_active_and_allows_cleared() -> None:
    active = SuspendedRouteRecord(
        provider="scrapecreators",
        route_id="instagram.post",
        reason="overcharge_detected",
        attempt_id="att-1",
        reserved_native=Decimal("1"),
        actual_native=Decimal("5"),
        suspended_at=FIXED_AT,
    )
    with pytest.raises(LimitDeniedError) as exc_info:
        enforce_route_not_suspended(active, operation=LimitOperation.FETCH)
    assert exc_info.value.error.status_code == 503
    assert exc_info.value.error.code == "route_suspended"

    cleared = active.model_copy(update={"cleared_at": FIXED_AT})
    enforce_route_not_suspended(cleared, operation=LimitOperation.FETCH)
    enforce_route_not_suspended(None, operation=LimitOperation.FETCH)


def test_reconciliation_evidence_accepts_trustworthy_and_rejects_heuristics() -> None:
    receipt = validate_reconciliation_evidence(
        {"kind": "vendor_receipt", "actual_credits": 1, "verification_ref": "rcpt-1"}
    )
    assert receipt.kind is ReconciliationEvidenceKind.VENDOR_RECEIPT
    assert receipt.actual_credits == 1

    refund = validate_reconciliation_evidence({"kind": "vendor_refund_confirmed"})
    assert refund.kind is ReconciliationEvidenceKind.VENDOR_REFUND_CONFIRMED

    operator = validate_reconciliation_evidence(
        {"kind": "operator_verified", "actual_credits": 2, "verification_ref": "TICKET-101"}
    )
    assert operator.actual_credits == 2

    for bad in (
        {"kind": "result_count", "actual_credits": 1},
        {"kind": "balance_snapshot", "actual_credits": 1},
        {"kind": "current_balance", "actual_credits": 1},
        {"kind": "balance_delta", "actual_credits": 1},
        {"kind": "vendor_receipt", "actual_credits": True},
        {"kind": "vendor_receipt", "actual_credits": -1},
        {"kind": "vendor_receipt"},
        {"kind": "vendor_refund_confirmed", "actual_credits": 1},
        {"kind": "operator_verified", "actual_credits": 1},
        {"kind": "operator_verified", "actual_credits": 1, "verification_ref": "   "},
    ):
        with pytest.raises(UntrustworthyEvidenceError):
            validate_reconciliation_evidence(bad)
