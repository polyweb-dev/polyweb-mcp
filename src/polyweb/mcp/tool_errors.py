"""Structured, caller-safe MCP tool errors (POLYWEBMCP-83).

A failed execution reaches the MCP client as a tool error whose text holds one
JSON object with the same keys on the forwarded and the local execution path::

    {"code": str, "detail": str, "provider": str | null,
     "retryable": bool, "retry_after_s": int | null}

``code`` is the transport-stable category (the forwarder's refusal categories,
which the local path reuses for the same condition). ``detail`` is only text
the REST transport already returns to the same caller: the forwarder's
allowlisted messages, an execution failure's caller-safe ``detail``, or a
provider error's redacted ``provider: code: message``. Credentials and raw
provider payloads never enter it. Access failures from scope resolution are
not projected here; they keep their plain message.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass

from polyweb.infrastructure import observability as _obs
from polyweb.infrastructure.resilience import ProviderOperationError
from polyweb.infrastructure.trace_payloads import resolve_failure_billed
from polyweb.models import budget_period as _bp
from polyweb.models.contracts import ProviderError
from polyweb.models.execution_failures import (
    ExecutionAllFailed,
    ExecutionAuthorityUnavailable,
    ExecutionBindingMissing,
    ExecutionError,
    ExecutionNotPermitted,
    ExecutionProviderDisabled,
    ExecutionQueueExpired,
    ExecutionQueueSaturated,
    ExecutionRequestInvalid,
    ExecutionStorageUnavailable,
)
from polyweb.models.provider_limits import LimitDeniedError
from polyweb.services.cache_runtime import CacheOnlyMissError
from polyweb.services.execution_forward import ExecutionForwardError

#: Codes a caller may retry unchanged (after any retry_after_s), on either path.
_RETRYABLE_CATEGORIES = frozenset(
    {
        "rate_limited",
        "queue_saturated",
        "queue_expired",
        "authority_unavailable",
        "execution_unavailable",
    }
)

#: Local execution failures named with the forwarder's category for the same condition.
_EXECUTION_CODES: tuple[tuple[type[ExecutionError], str], ...] = (
    (ExecutionStorageUnavailable, "execution_unavailable"),
    (ExecutionQueueSaturated, "queue_saturated"),
    (ExecutionQueueExpired, "queue_expired"),
    (ExecutionAuthorityUnavailable, "authority_unavailable"),
    (ExecutionNotPermitted, "not_permitted"),
    (ExecutionProviderDisabled, "provider_disabled"),
    (ExecutionBindingMissing, "provider_not_configured"),
    (ExecutionAllFailed, "all_providers_failed"),
    (ExecutionRequestInvalid, "request_rejected"),
)


@dataclass(frozen=True, slots=True)
class ToolFailure:
    """One failed tool call as the client sees it."""

    code: str
    detail: str
    retryable: bool
    provider: str | None = None
    retry_after_s: int | None = None
    billed: bool | None = None
    request_id: str | None = None
    budget: Mapping[str, str] | None = None


class McpToolError(RuntimeError):
    """A tool failure whose message is the JSON form of its :class:`ToolFailure`."""

    def __init__(self, failure: ToolFailure) -> None:
        payload: dict[str, object] = {
            "code": failure.code,
            "detail": failure.detail,
            "provider": failure.provider,
            "retryable": failure.retryable,
            "retry_after_s": failure.retry_after_s,
            "billed": failure.billed,
            "request_id": failure.request_id,
            **(failure.budget or {}),
        }
        super().__init__(json.dumps(payload, ensure_ascii=False))
        self.failure = failure


def unavailable_error() -> McpToolError:
    """The retryable failure for a server with no execution backend."""

    return McpToolError(
        ToolFailure(
            code="execution_unavailable",
            detail="execution is temporarily unavailable",
            retryable=True,
            billed=False,
            request_id=_obs.current_observability().current_trace_id(),
        )
    )


def deadline_expired_error() -> McpToolError:
    """The retryable failure for a call whose deadline expired before dispatch."""

    return McpToolError(
        ToolFailure(
            code="queue_expired",
            detail="the execution request deadline expired before dispatch",
            retryable=True,
            billed=False,
            request_id=_obs.current_observability().current_trace_id(),
        )
    )


def tool_error(error: Exception, *, request_id: str | None = None) -> Exception:
    """Project one execution failure onto its structured tool error.

    Anything that is not an execution, forwarding, admission or provider
    failure is returned unchanged.
    """

    base = _project_error(error)
    if not isinstance(base, McpToolError):
        return base
    f, pe = base.failure, getattr(error, "error", None)
    rid = getattr(error, "request_id", None) or request_id
    rid = rid or _obs.current_observability().current_trace_id()
    bgt = getattr(error, "budget", None) or _bp.extract_budget_context(getattr(pe, "details", None))
    ret, ra = f.retryable, f.retry_after_s
    if isinstance(error, ExecutionForwardError):
        ret = error.retryable if isinstance(error.retryable, bool) else bool(ret or ra)
    if f.code == "spend_exhausted":
        ret, ra = False, None
    detail = f"{f.detail}{_bp.format_budget_summary(bgt)}" if pe is not None and bgt else f.detail
    billed = False if isinstance(error, CacheOnlyMissError) else resolve_failure_billed(error)
    prov = f.provider or _obs.provider_of_error(error)
    return McpToolError(ToolFailure(f.code, detail, ret, prov, ra, billed, rid, bgt or None))


def _project_error(error: Exception) -> Exception:
    if isinstance(error, ExecutionForwardError):
        return McpToolError(
            ToolFailure(
                code=error.category,
                detail=str(error),
                retryable=error.category in _RETRYABLE_CATEGORIES,
                provider=error.provider,
                retry_after_s=error.retry_after_seconds,
            )
        )
    if isinstance(error, ExecutionError):
        code = _execution_code(error)
        retry_after = getattr(error, "retry_after_seconds", None)
        return McpToolError(
            ToolFailure(
                code=code,
                detail=error.detail,
                retryable=code in _RETRYABLE_CATEGORIES,
                retry_after_s=retry_after,
            )
        )
    if isinstance(error, CacheOnlyMissError):
        return McpToolError(ToolFailure(code="cache_only_miss", detail=str(error), retryable=False))
    if isinstance(error, LimitDeniedError):
        return _provider_failure(
            error, error.error, _limit_denial_code(error), error.retry_after_seconds
        )
    if isinstance(error, ProviderOperationError):
        return _provider_failure(
            error, error.error, _provider_code(error.error), _retry_after(error.error)
        )
    return error


def _execution_code(error: ExecutionError) -> str:
    for kind, code in _EXECUTION_CODES:
        if isinstance(error, kind):
            return code
    return "execution_failed"


def _provider_failure(
    error: Exception, provider_error: ProviderError, code: str, retry_after: int | None
) -> McpToolError:
    return McpToolError(
        ToolFailure(
            code=code,
            detail=str(error),
            retryable=provider_error.retryable or retry_after is not None,
            provider=provider_error.provider,
            retry_after_s=retry_after,
        )
    )


def _limit_denial_code(error: LimitDeniedError) -> str:
    """Map one local admission denial to the transport-stable MCP category."""

    if error.refusal == "rate":
        return "rate_limited"
    status = error.status_code
    if status == 403:
        return "not_permitted"
    if status == 401:
        return "authentication_required"
    if status >= 500:
        return "provider_error"
    if 400 <= status < 500 and status != 402:
        return "request_rejected"
    return "spend_exhausted"


def _provider_code(error: ProviderError) -> str:
    if error.code == "quota_exhausted" or error.status_code == 402:
        return "spend_exhausted"
    if error.status_code == 429 or error.code == "rate_limited":
        return "rate_limited"
    if error.code == "bad_request" or error.status_code in (400, 422):
        return "request_rejected"
    return "provider_error"


def _retry_after(error: ProviderError) -> int | None:
    """A positive whole-second provider Retry-After, else ``None``."""

    raw = error.details.get("retry_after_seconds")
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    value = int(raw)
    return value if value >= 1 else None
