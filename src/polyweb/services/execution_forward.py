"""MCP-to-authority forwarding (TASK-000045).

A standalone MCP server must not run a second fair scheduler for a borrowed
pool. It forwards the original request to the API process that hosts the one
fenced execution authority, carrying the verified project credential it
received, the logical request's absolute deadline, and the current trace id.
The authority re-verifies the credential against live state and performs the
only provider dispatch.

The forwarder never exposes provider payloads or credentials in its errors: a
transport status becomes one safe category, and a queue or rate refusal stays
distinct from an authority outage.
"""

from __future__ import annotations

import re
import time
from typing import Any, Final, Literal
from uuid import UUID

import httpx
from pydantic import SecretStr, ValidationError

from polyweb.infrastructure.observability import (
    _ALLOWLISTED_ERROR_CATEGORIES,
    _scrub_inline_tokens,
    error_reason_of,
    suppress_payload_capture,
)
from polyweb.infrastructure.observability_asgi import (
    FORWARD_SIGNATURE_HEADER,
    FORWARD_TIMESTAMP_HEADER,
    METADATA_ONLY_HEADER,
    PARENT_SPAN_HEADER,
    REQUEST_ID_HEADER,
    TRACE_HEADER,
    sign_forwarded_trace,
)
from polyweb.models import budget_period as _bp
from polyweb.models.cache import CacheMode
from polyweb.models.contracts import FetchRequest, FetchResponse, SearchRequest, SearchResponse
from polyweb.models.result_replay import ReplayView, ResultReplayResponse, is_valid_request_id

DEADLINE_HEADER = "x-polyweb-deadline-ms"

#: The only wire details forwarded to the tool surface. Anything else stays a
#: generic safe category so provider payloads or internal text never leak.
_SAFE_WIRE_DETAILS = (
    "the execution queue count bound is full",
    "the execution queue byte bound is full",
    "the execution queue wait bound expired before dispatch",
    "the execution request deadline expired before dispatch",
    "the execution request deadline expired before the provider call",
    "the execution request deadline expired during the provider call",
    "the execution admission count bound is full",
)
_BILL_UNSET: object = object()
_REPLAY_ERR: Final[dict[int, tuple[str, str]]] = {
    400: ("request_rejected", "invalid request_id"),
    401: ("authentication_required", "not authenticated"),
    403: ("not_permitted", "result read is not permitted"),
    404: ("not_found", "result not found"),
}


def _rerr(
    msg: str, cat: str, code: int | None = None, retry: bool = False
) -> ExecutionForwardError:
    return ExecutionForwardError(msg, category=cat, status_code=code, retryable=retry, billed=False)


class ExecutionForwardError(RuntimeError):
    """One safe forwarding failure category, never carrying response content.

    ``category`` names the allowlisted refusal shape and
    ``retry_after_seconds`` preserves a wire Retry-After for the tool surface.
    """

    def __init__(
        self,
        message: str,
        *,
        category: str = "execution_unavailable",
        retry_after_seconds: int | None = None,
        provider: str | None = None,
        error_code: str | None = None,
        status_code: int | None = None,
        cache_hit_tier: Literal["miss", "bypass"] | None = None,
        reason: str | None = None,
        cache_mode: CacheMode | None = None,
        retryable: bool | None = None,
        billed: Any = _BILL_UNSET,
        request_id: str | None = None,
        budget: dict[str, str] | None = None,
        metadata_only: bool = False,
    ) -> None:
        super().__init__(message)
        self.category = category
        self.retry_after_seconds = retry_after_seconds
        self.provider = provider
        self.error_code = error_code
        self.status_code = status_code
        self.cache_hit_tier: Literal["miss", "bypass"] | None = cache_hit_tier
        self.reason: str | None = reason
        self.cache_mode: CacheMode | None = cache_mode
        self.retryable, self.request_id, self.budget = retryable, request_id, budget
        self.has_wire_billed = billed is not _BILL_UNSET
        self.billed: bool | None = billed if isinstance(billed, bool) else None
        self.metadata_only = metadata_only


class ExecutionForwarder:
    """Forward Search and Fetch calls to the API-hosted execution authority."""

    def __init__(
        self,
        base_url: str,
        *,
        client: httpx.AsyncClient | None = None,
        timeout_seconds: float = 30.0,
    ) -> None:
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(
            base_url=base_url,
            timeout=httpx.Timeout(timeout_seconds),
            limits=httpx.Limits(max_connections=200, max_keepalive_connections=100),
        )

    async def search(
        self,
        request: SearchRequest,
        *,
        credential: SecretStr,
        project_id: UUID | None = None,
        trace_id: str | None = None,
        parent_span_id: str | None = None,
        deadline_ms: int | None = None,
    ) -> SearchResponse:
        body = await self._post(
            "/search",
            request.model_dump(mode="json", by_alias=True),
            credential=credential,
            project_id=project_id,
            trace_id=trace_id,
            parent_span_id=parent_span_id,
            deadline_ms=deadline_ms,
        )
        return SearchResponse.model_validate(body)

    async def fetch(
        self,
        request: FetchRequest,
        *,
        credential: SecretStr,
        project_id: UUID | None = None,
        trace_id: str | None = None,
        parent_span_id: str | None = None,
        deadline_ms: int | None = None,
    ) -> FetchResponse:
        body = await self._post(
            "/fetch",
            request.model_dump(mode="json", by_alias=True),
            credential=credential,
            project_id=project_id,
            trace_id=trace_id,
            parent_span_id=parent_span_id,
            deadline_ms=deadline_ms,
        )
        return FetchResponse.model_validate(body)

    async def get_result(
        self,
        request_id: str,
        *,
        view: ReplayView = "summary",
        credential: SecretStr,
        deadline_ms: int | None = None,
    ) -> ResultReplayResponse:
        if not is_valid_request_id(request_id):
            raise _rerr("invalid request_id", "request_rejected", 400)
        path = f"/results/{request_id}"
        h, to = self._forward_request_headers(
            path,
            {},
            credential=credential,
            project_id=None,
            trace_id=None,
            parent_span_id=None,
            deadline_ms=deadline_ms,
        )
        kw: dict[str, Any] = {"params": {"view": view}, "headers": h}
        if to is not None:
            kw["timeout"] = to
        try:
            resp = await self._client.get(path, **kw)
        except httpx.HTTPError as err:
            msg = "execution is temporarily unavailable"
            raise _rerr(msg, "authority_unavailable", retry=True) from err
        if (code := resp.status_code) >= 400:
            srv = ("authority_unavailable", "execution is temporarily unavailable")
            fb = srv if code >= 500 else ("request_rejected", "execution request was rejected")
            cat, msg = _REPLAY_ERR.get(code, fb)
            raise _rerr(msg, cat, code, code >= 500)
        try:
            return ResultReplayResponse.model_validate(resp.json())
        except (ValueError, ValidationError) as err:
            raise _rerr("execution returned an invalid response", "invalid_response") from err

    async def _post(
        self,
        path: str,
        payload: dict[str, Any],
        *,
        credential: SecretStr,
        project_id: UUID | None,
        trace_id: str | None,
        parent_span_id: str | None,
        deadline_ms: int | None,
    ) -> dict[str, Any]:
        headers, timeout = self._forward_request_headers(
            path,
            payload,
            credential=credential,
            project_id=project_id,
            trace_id=trace_id,
            parent_span_id=parent_span_id,
            deadline_ms=deadline_ms,
        )
        try:
            if timeout is None:
                response = await self._client.post(path, json=payload, headers=headers)
            else:
                response = await self._client.post(
                    path,
                    json=payload,
                    headers=headers,
                    timeout=timeout,
                )
        except httpx.HTTPError as error:
            raise ExecutionForwardError(
                "execution is temporarily unavailable", category="authority_unavailable"
            ) from error
        if response.headers.get(METADATA_ONLY_HEADER) == "1":
            suppress_payload_capture()
        self._raise_wire_refusal(response)
        body = response.json()
        if not isinstance(body, dict):
            raise ExecutionForwardError(
                "execution returned an invalid response", category="invalid_response"
            )
        return body

    @staticmethod
    def _forward_request_headers(
        path: str,
        payload: dict[str, Any],
        *,
        credential: SecretStr,
        project_id: UUID | None,
        trace_id: str | None,
        parent_span_id: str | None,
        deadline_ms: int | None,
    ) -> tuple[dict[str, str], float | None]:
        """Build the signed headers and remaining per-request timeout."""

        secret = credential.get_secret_value()
        headers = {
            "Authorization": f"Bearer {secret}",
            "Accept": "application/json",
        }
        if trace_id and parent_span_id:
            timestamp = int(time.time())
            resolved_project_id = (
                str(project_id) if project_id is not None else str(payload.get("project_id") or "")
            )
            headers[TRACE_HEADER] = trace_id
            headers[PARENT_SPAN_HEADER] = parent_span_id
            headers[FORWARD_TIMESTAMP_HEADER] = str(timestamp)
            headers[FORWARD_SIGNATURE_HEADER] = sign_forwarded_trace(
                secret,
                trace_id=trace_id,
                parent_span_id=parent_span_id,
                project_id=resolved_project_id,
                timestamp=timestamp,
                method="POST",
                path=path,
            )
        timeout: float | None = None
        if deadline_ms is not None:
            headers[DEADLINE_HEADER] = str(deadline_ms)
            remaining = (deadline_ms - int(time.time() * 1000)) / 1000.0
            if remaining <= 0:
                raise ExecutionForwardError(
                    "the execution request deadline expired before forwarding",
                    category="queue_expired",
                )
            timeout = remaining
        return headers, timeout

    @staticmethod
    def _raise_wire_refusal(response: httpx.Response) -> None:
        """Raise the safe category for one non-success wire status."""

        if response.status_code in (401, 403):
            _raise_auth_refusal(response)
        if response.status_code == 402:
            _raise_spend(response)
        if response.status_code == 429:
            body = _wire_json(response)
            if _safe_wire_provider(body, "code") == "quota_exhausted":
                _raise_spend(response, body)
            retry_after = _retry_after_seconds(response, body)
            category, detail = _capacity_category(response, body=body)
            message = "execution capacity is rate limited or its queue is full"
            if detail is not None:
                message = f"{message}: {detail}"
            if retry_after is not None:
                message = f"{message}; retry after {retry_after} seconds"
            raise ExecutionForwardError(
                message,
                category=category,
                retry_after_seconds=retry_after,
                **_wm(response, category, body),
            )
        if response.status_code >= 500:
            _raise_server_refusal(response)
        if response.status_code >= 400:
            body = _wire_json(response)
            m = _wm(response, "request_rejected", body)
            msg = _safe_rejected_detail(body) if m["error_code"] == "request_rejected" else None
            if msg is None and m["provider"]:
                err = ExecutionForwardError("", category="request_rejected", **m)
                msg = error_reason_of(err, provider=m["provider"])
            raise ExecutionForwardError(
                msg or "execution request was rejected", category="request_rejected", **m
            )

    async def aclose(self) -> None:
        """Close a client this forwarder created; injected clients stay owned."""

        if self._owns_client:
            await self._client.aclose()


def _retry_after_seconds(
    response: httpx.Response, body: dict[str, Any] | None = None
) -> int | None:
    """Return a positive wire Retry-After delay, or ``None`` when malformed."""

    raw = response.headers.get("retry-after")
    if raw is None and isinstance(body, dict) and type(v := body.get("retry_after_s")) is int:
        raw = str(v)
    if raw is None:
        return None
    try:
        value = int(raw.strip())
    except (TypeError, ValueError, OverflowError):
        return None
    return value if value >= 1 else None


_CACHE_REASON_RE = re.compile(r"[a-z0-9_]+(?::[a-z0-9_]+)?")
_PROVIDER_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
_TID_RE = re.compile(r"[0-9a-f]{32}")
_CACHE_MODES: Final[dict[str, CacheMode]] = {mode.value: mode for mode in CacheMode}


def _wire_json(response: httpx.Response) -> dict[str, Any] | None:
    try:
        body = response.json()
    except ValueError:
        return None
    return body if isinstance(body, dict) else None


def _safe_wire_provider(body: dict[str, Any] | None, key: str = "provider") -> str | None:
    if body is None:
        return None
    raw = body.get(key) or (d.get(key) if isinstance(d := body.get("detail"), dict) else None)
    if isinstance(raw, str) and _PROVIDER_RE.fullmatch(raw):
        return raw
    return None


def _parse_cache_mode(raw: object) -> CacheMode:
    return _CACHE_MODES.get(raw, CacheMode.CACHED) if isinstance(raw, str) else CacheMode.CACHED


def _valid_cache_reason(raw: object) -> str | None:
    if isinstance(raw, str) and len(raw) <= 64 and _CACHE_REASON_RE.fullmatch(raw):
        return raw
    return None


def _cache_only_miss_detail(
    response: httpx.Response,
) -> tuple[str, Literal["miss", "bypass"], str | None, CacheMode] | None:
    """Reconstruct a caller-safe cache-only miss message, tier, reason, and mode."""
    try:
        body = response.json()
    except ValueError:
        return None
    if not isinstance(body, dict) or body.get("code") != "cache_only_miss":
        return None
    mode = _parse_cache_mode(body.get("cache_mode"))
    op, reason = body.get("operation"), _valid_cache_reason(body.get("bypass_reason"))
    if op in ("search", "fetch") and reason is not None:
        tier: Literal["miss", "bypass"] = "miss" if reason == "cache_miss" else "bypass"
        return f"Cache-only {op} miss ({mode.value}: {reason})", tier, reason, mode
    return f"Cache-only miss ({mode.value})", "miss", None, mode


def _wm(r: httpx.Response, d: str | None = None, b: dict[str, Any] | None = None) -> dict[str, Any]:
    b = _wire_json(r) if b is None else b
    bd = b if isinstance(b, dict) else {}
    raw = bd.get("request_id") or r.headers.get(REQUEST_ID_HEADER) or r.headers.get(TRACE_HEADER)
    rid = raw.strip() if isinstance(raw, str) and _TID_RE.fullmatch(raw.strip()) else None
    code, prov = _safe_wire_provider(b, "code") or d, _safe_wire_provider(b)
    st = bst if type(bst := bd.get("status_code")) is int and 100 <= bst < 600 else r.status_code
    m: dict[str, Any] = {"provider": prov, "error_code": code, "status_code": st}
    m["request_id"], m["budget"] = rid, _bp.extract_budget_context(b) or None
    if isinstance(bd.get("retryable"), bool):
        m["retryable"] = bd["retryable"]
    if "billed" in bd and (bd["billed"] is None or isinstance(bd["billed"], bool)):
        m["billed"] = bd["billed"]
    elif r.status_code >= 500:
        m["billed"] = None
    if r.headers.get(METADATA_ONLY_HEADER) == "1":
        m["metadata_only"] = True
    return m


def _raise_auth_refusal(response: httpx.Response) -> None:
    """Raise safe 401/403 wire categories, preserving provider policy refusals."""

    if response.status_code == 401:
        raise ExecutionForwardError(
            "not authenticated",
            category="authentication_required",
            request_id=_wm(response)["request_id"],
        )
    m = _wm(response, "not_permitted")
    if m["provider"] is not None:
        err = ExecutionForwardError("", category="not_permitted", **m)
        msg = error_reason_of(err, provider=m["provider"]) or "execution is not permitted"
        raise ExecutionForwardError(msg, category="not_permitted", **m)
    raise ExecutionForwardError(
        "execution is not permitted", category="not_permitted", request_id=m["request_id"]
    )


def _raise_spend(r: httpx.Response, b: dict[str, Any] | None = None) -> None:
    m = _wm(r, "quota_exhausted", b)
    m["retryable"] = False
    msg = f"provider spend is exhausted{_bp.format_budget_summary(m.get('budget'))}"
    raise ExecutionForwardError(msg, category="spend_exhausted", **m)


_K = ("provider_not_configured", "rate_limited", "request_rejected", "all_providers_failed")
_KEEP = (*_K, "provider_disabled", "execution_unavailable", "authority_unavailable")
_WIRE_SECRET_RE = re.compile(
    r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]+|\bfs_live_[A-Za-z0-9_-]+|\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\b"
)


def _safe_rejected_detail(body: dict[str, Any] | None) -> str | None:
    raw = body.get("detail") if isinstance(body, dict) else None
    if isinstance(raw, list):
        raw = "; ".join(str(x["msg"]) for x in raw[:5] if isinstance(x, dict) and x.get("msg"))
    if not isinstance(raw, str):
        return None
    s = _scrub_inline_tokens(_WIRE_SECRET_RE.sub("[REDACTED]", raw))
    return " ".join(s.splitlines()).strip()[:300] or None


def _raise_server_refusal(response: httpx.Response) -> None:
    """Raise a safe category for 5xx responses, preserving cache-only 504 misses."""
    if response.status_code == 504 and (parsed := _cache_only_miss_detail(response)) is not None:
        detail, tier, reason, mode = parsed
        raise ExecutionForwardError(
            detail,
            category="cache_only_miss",
            cache_hit_tier=tier,
            reason=reason,
            cache_mode=mode,
            request_id=_wm(response)["request_id"],
        )
    body = _wire_json(response)
    m = _wm(response, b=body)
    code, prov = m["error_code"], m["provider"]
    if code in _ALLOWLISTED_ERROR_CATEGORIES or prov is not None:
        spend = code in ("quota_exhausted", "budget_exhausted")
        cat = "provider_error" if prov and code not in _KEEP else (code or "provider_error")
        cat = "spend_exhausted" if spend else cat
        ra = _retry_after_seconds(response, body)
        err = ExecutionForwardError("", category=cat, retry_after_seconds=ra, **m)
        msg = error_reason_of(err, provider=prov) or "execution is temporarily unavailable"
        msg = f"{msg}{_bp.format_budget_summary(m.get('budget'))}" if spend else msg
        raise ExecutionForwardError(msg, category=cat, retry_after_seconds=ra, **m)
    raise ExecutionForwardError(
        "execution is temporarily unavailable", category="authority_unavailable", **m
    )


def _capacity_category(
    response: httpx.Response, *, body: dict[str, Any] | None = None
) -> tuple[str, str | None]:
    """Map a capacity refusal to one allowlisted category and safe detail."""

    parsed = body if body is not None else _wire_json(response)
    detail = parsed.get("detail") if isinstance(parsed, dict) else None
    if isinstance(detail, str) and detail in _SAFE_WIRE_DETAILS:
        if "count bound" in detail or "admission count" in detail:
            return ("queue_saturated", detail)
        if "wait bound" in detail or "deadline expired" in detail:
            return ("queue_expired", detail)
        if "byte bound" in detail:
            return ("queue_saturated", detail)
        return ("rate_limited", detail)
    return ("rate_limited", None)


def deadline_from_timeout(timeout_seconds: float) -> int:
    """Return an absolute epoch-millisecond deadline at the configured timeout.

    A short configured timeout stays short: the forwarding deadline is the
    caller's whole budget, so it is never extended to an unrelated one-second
    floor.
    """

    return int(time.time() * 1000) + max(1, round(timeout_seconds * 1000))


__all__ = [
    "DEADLINE_HEADER",
    "TRACE_HEADER",
    "ExecutionForwardError",
    "ExecutionForwarder",
    "deadline_from_timeout",
]
