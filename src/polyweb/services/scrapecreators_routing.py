"""Pure ScrapeCreators routing eligibility, deadline budgets, and failover policy.

Filters incompatible routes before ranking or cache lookup, preserves explicit
resource and cursor semantics across fallback, prevents automatic selection of
paid credit multipliers, derives per-route outer deadline budgets without ever
extending caller deadlines, and classifies failover safety by failure scope and
send certainty. Performs zero I/O.
"""

from __future__ import annotations

from typing import Final, Literal

from polyweb.adapters._scrapecreators_boundary import scrapecreators_validation_error
from polyweb.adapters._scrapecreators_fetch_dispatch import build_scrapecreators_fetch_request
from polyweb.adapters._scrapecreators_search_dispatch import build_scrapecreators_search_request
from polyweb.adapters._scrapecreators_support import ScrapeCreatorsWireRequest
from polyweb.configuration.config import DEFAULT_EXECUTION_FORWARD_TIMEOUT_SECONDS, Settings
from polyweb.infrastructure.resilience import ProviderOperationError
from polyweb.infrastructure.trace_payloads import (
    _request_could_route_to_scrapecreators,
    _request_targets_scrapecreators,
)
from polyweb.models.contracts import (
    FetchRequest,
    RoutingMode,
    SearchRequest,
    UsageOperation,
)
from polyweb.models.execution_failures import ExecutionRequestInvalid
from polyweb.models.provider_limits import LimitDeniedError
from polyweb.models.provider_names import ProviderName
from polyweb.models.scrapecreators.descriptor import DeadlineSpec
from polyweb.models.scrapecreators.options import (
    ScrapeCreatorsFetchOptions,
    ScrapeCreatorsSearchOptions,
)

SCRAPECREATORS_PROVIDER: Final[str] = ProviderName.SCRAPECREATORS.value

FailoverAction = Literal["allow", "stop", "skip_provider", "skip_pool", "skip_credential"]

_FETCH_SEMANTIC_FIELDS: Final[tuple[str, ...]] = tuple(
    name for name in ScrapeCreatorsFetchOptions.model_fields if name != "cache_max_age"
)
_SEARCH_EXTRA_FIELDS: Final[tuple[str, ...]] = tuple(
    name
    for name in ScrapeCreatorsSearchOptions.model_fields
    if name not in {"platform", "resource"}
)


def scrapecreators_locks_provider(request: SearchRequest | FetchRequest) -> bool:
    """Return True when explicit ScrapeCreators semantics cannot fall back to other providers.

    Explicit ScrapeCreators Fetch resources/platforms/cursors/options and
    non-generic Search platforms/resources/cursors/filters must never silently
    reroute or fan out to unrelated providers (nor mix cursors across providers).
    """

    opts = request.provider_options.scrapecreators if request.provider_options is not None else None
    if opts is None:
        return False
    if isinstance(request, FetchRequest):
        return any(getattr(opts, name) is not None for name in _FETCH_SEMANTIC_FIELDS)
    if opts.platform != "google" or opts.resource not in (None, "search"):
        return True
    return any(getattr(opts, name) is not None for name in _SEARCH_EXTRA_FIELDS)


def scrapecreators_wire_for_request(
    request: SearchRequest | FetchRequest,
) -> tuple[ScrapeCreatorsWireRequest | None, str | None]:
    """Resolve the ScrapeCreators wire request purely, returning ``(wire, error)``."""

    try:
        wire = (
            build_scrapecreators_search_request(request)
            if isinstance(request, SearchRequest)
            else build_scrapecreators_fetch_request(request)
        )
    except ValueError as exc:
        return None, scrapecreators_validation_error(exc).error.message
    return wire, None


def scrapecreators_route_compatible(
    request: SearchRequest | FetchRequest,
) -> tuple[bool, str | None]:
    """Return ``(compatible, reason)`` for ScrapeCreators without performing I/O.

    Incompatible URLs, unsupported Search/Fetch flags, deferred routes, and
    unrequested paid multipliers (> 1 credit without explicit caller options)
    are excluded before ranking or cache lookup.
    """

    wire, reason = scrapecreators_wire_for_request(request)
    if wire is None:
        return False, reason
    sc_opts = (
        request.provider_options.scrapecreators if request.provider_options is not None else None
    )
    if sc_opts is None and wire.max_credits > 1:
        return False, "auto routing does not select paid ScrapeCreators multipliers"
    return True, None


def provider_eligible_for_request(provider: str, request: SearchRequest | FetchRequest) -> bool:
    """Return whether ``provider`` is route-compatible with ``request``."""

    if provider == SCRAPECREATORS_PROVIDER:
        compatible, _ = scrapecreators_route_compatible(request)
        return compatible
    return not scrapecreators_locks_provider(request)


def validate_scrapecreators_routing(
    request: SearchRequest | FetchRequest, operation: UsageOperation
) -> None:
    """Fail fast on contradictory or incompatible explicit ScrapeCreators routing."""

    routing = request.routing
    is_fanout = routing.mode is RoutingMode.FANOUT or bool(getattr(request, "fanout", False))
    if scrapecreators_locks_provider(request):
        if routing.mode is RoutingMode.REQUIRE and SCRAPECREATORS_PROVIDER not in routing.providers:
            raise ExecutionRequestInvalid(
                "providerOptions.scrapecreators requires routing to include 'scrapecreators'"
            )
        if is_fanout and routing.providers and SCRAPECREATORS_PROVIDER not in routing.providers:
            raise ExecutionRequestInvalid(
                "providerOptions.scrapecreators requires routing to include 'scrapecreators'"
            )
    if routing.mode is RoutingMode.REQUIRE and set(routing.providers) == {SCRAPECREATORS_PROVIDER}:
        compatible, reason = scrapecreators_route_compatible(request)
        if not compatible:
            detail = reason or f"incompatible {operation.value} request for 'scrapecreators'"
            raise ExecutionRequestInvalid(detail)


def scrapecreators_deadline_spec(request: SearchRequest | FetchRequest) -> DeadlineSpec | None:
    """Return the ScrapeCreators timeout/outer-budget profile for ``request``, if compatible."""

    wire, _ = scrapecreators_wire_for_request(request)
    return wire.descriptor.deadline if wire is not None else None


def scrapecreators_leg_deadline(
    request: SearchRequest | FetchRequest,
    caller_deadline: float | None,
    started_at: float,
) -> float | None:
    """Clamp ``caller_deadline`` to the route's outer budget; never extend caller deadlines."""

    spec = scrapecreators_deadline_spec(request)
    if spec is None or spec.outer_budget_seconds <= 0:
        return caller_deadline
    outer_deadline = started_at + float(spec.outer_budget_seconds)
    return outer_deadline if caller_deadline is None else min(caller_deadline, outer_deadline)


def scrapecreators_mcp_timeout_seconds(
    request: SearchRequest | FetchRequest,
    settings: Settings,
    *,
    scrapecreators_enabled: bool = False,
) -> float:
    """Return the MCP deadline timeout for ``request`` without extending caller overrides.

    Non-ScrapeCreators requests and explicitly overridden
    ``execution_forward_timeout_seconds`` keep their exact configured value.
    Standard ScrapeCreators routes receive 45 s outer headroom and approved
    transcripts receive 100 s headroom when the server ceiling permits.
    """

    configured = settings.execution_forward_timeout_seconds
    if (
        "execution_forward_timeout_seconds" in settings.model_fields_set
        or configured != DEFAULT_EXECUTION_FORWARD_TIMEOUT_SECONDS
    ):
        return configured
    spec = scrapecreators_deadline_spec(request)
    if spec is None or spec.outer_budget_seconds <= 0:
        return configured
    targets = _request_targets_scrapecreators(request)
    auto_eligible = scrapecreators_enabled and _request_could_route_to_scrapecreators(request)
    if not (targets or auto_eligible):
        return configured
    return min(settings.execution_request_timeout_seconds, float(spec.outer_budget_seconds))


def _limit_denial_action(error: LimitDeniedError) -> FailoverAction:
    if error.error.provider != SCRAPECREATORS_PROVIDER:
        return "allow"
    if "funds_exhausted" in error.reasons:
        return "skip_pool"
    if "budget_exhausted" in error.reasons:
        return "skip_credential"
    return "stop"


def _provider_error_blocks_failover(
    status: int | None, details: dict[str, object], scope: object
) -> bool:
    if details.get("dispatch_phase") == "post_send":
        return True
    if bool(details.get("charged_document")):
        return True
    if details.get("billing_gap") in {"missing", "malformed"}:
        return True
    if status is not None and (200 <= status < 300 or status in {408, 504}):
        return True
    return scope in {"resource", "request"} or details.get("invalid_request") is True


def scrapecreators_failover_action(error: Exception) -> FailoverAction:
    """Classify ScrapeCreators failover eligibility by failure scope and send certainty."""

    if isinstance(error, LimitDeniedError):
        return _limit_denial_action(error)
    if not isinstance(error, ProviderOperationError):
        return "allow"
    pe = error.error
    if pe.provider != SCRAPECREATORS_PROVIDER:
        return "allow"
    details = pe.details if isinstance(pe.details, dict) else {}
    scope = details.get("scope")
    status = pe.status_code
    if _provider_error_blocks_failover(status, details, scope):
        return "stop"
    if (
        (status == 402 and scope == "key")
        or status in {401, 403}
        or scope
        in {
            "credential",
            "access",
        }
    ):
        return "skip_credential"
    if status in {402, 429} or scope == "rate_limit":
        return "skip_pool"
    if (
        details.get("dispatch_phase") == "pre_send"
        or pe.code == "redirect_rejected"
        or (status is not None and (300 <= status < 400 or 500 <= status < 600))
        or scope == "upstream"
    ):
        return "skip_provider"
    return "stop"


__all__ = [
    "SCRAPECREATORS_PROVIDER",
    "FailoverAction",
    "provider_eligible_for_request",
    "scrapecreators_deadline_spec",
    "scrapecreators_failover_action",
    "scrapecreators_leg_deadline",
    "scrapecreators_locks_provider",
    "scrapecreators_mcp_timeout_seconds",
    "scrapecreators_route_compatible",
    "scrapecreators_wire_for_request",
    "validate_scrapecreators_routing",
]
