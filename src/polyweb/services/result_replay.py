"""Bounded, tenant-scoped TTL response replay store (POLYWEBMCP-83b)."""

from __future__ import annotations

import re
import threading
from collections import OrderedDict
from collections.abc import Callable
from collections.abc import Set as AbstractSet
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Final
from uuid import UUID

from pydantic import TypeAdapter

from polyweb.configuration.config import Settings
from polyweb.infrastructure.trace_payloads import (
    _request_disables_content_capture,
    _response_targets_scrapecreators,
)
from polyweb.models import contracts as ct
from polyweb.models import result_replay as rr
from polyweb.models.projects import PermissionAction, ProjectContext, ProjectTracePolicy

_SUMMARY: Final[TypeAdapter[rr.ResultSummary]] = TypeAdapter(rr.ResultSummary)
_NON_WS: Final[re.Pattern[str]] = re.compile(r"\S")
type _Entry = tuple[rr.ReplayOperation, datetime, datetime, bytes, bytes]


def _cut(text: str, n: int) -> str:
    if (m := _NON_WS.search(text)) is None:
        return ""
    end = m.start() + max(n * 4, n + 1)
    s = " ".join(text[m.start() : end].split())
    truncated = len(s) > n or (end < len(text) and _NON_WS.search(text, end) is not None)
    return s[: n - 1].rstrip() + "…" if truncated else s


def _cost_and_latency(r: ct.SearchResponse | ct.FetchResponse) -> tuple[Decimal | None, int | None]:
    u, wf = r.usage, r.waterfall
    if r.cache and r.cache.cached:
        cost: Decimal | None = Decimal("0")
    elif wf:
        billable = [w for w in wf if w.is_billable_attempt]
        cs = [w.cost_usd for w in billable if w.cost_usd is not None]
        if cs:
            total = sum(cs, Decimal("0"))
            cost = None if total == 0 and len(cs) < len(billable) else total
        elif (
            len(billable) == 1
            and billable[0].status == "success"
            and billable[0].usage is None
            and u
            and u.cost_usd is not None
        ):
            cost = u.cost_usd
        else:
            cost = None
    elif u and u.cost_usd is not None:
        cost = u.cost_usd
    else:
        cost = None
    wf_lat = sum(w.latency_ms for w in wf) if wf else None
    return cost, (u.latency_ms if u and u.latency_ms is not None else wf_lat)


def build_result_summary(r: ct.SearchResponse | ct.FetchResponse, total: int) -> rr.ResultSummary:
    p, (cost, lat), c = r.provider, _cost_and_latency(r), bool(r.cache and r.cache.cached)
    base = {"provider": p, "cost_usd": cost, "latency_ms": lat, "cached": c, "total_bytes": total}
    if isinstance(r, ct.SearchResponse):
        items = [
            {"title": _cut(x.title, 200), "url": x.url, "snippet_preview": _cut(x.snippet, 200)}
            for x in r.results[:5]
        ]
        ex = {"query": r.query, "result_count": len(r.results), "items": items}
        return rr.SearchResultSummary.model_validate(base | ex)
    d, meta = r.document, {**(r.provider_metadata or {}), **r.document.metadata}
    v = meta["status_code"] if "status_code" in meta else meta.get("statusCode")
    st = v if type(v) is int and 100 <= v <= 599 else None
    t, prev = (_cut(d.title, 200) if d.title else None), _cut(d.content, 400)
    ex = {"url": d.url, "title": t, "status_code": st, "content_chars": len(d.content)}
    return rr.FetchResultSummary.model_validate(base | ex | {"content_preview": prev})


def should_suppress_replay(
    req: ct.SearchRequest | ct.FetchRequest,
    *,
    policy: ProjectTracePolicy | None = None,
    capture: bool = True,
) -> bool:
    if (
        not capture
        or _request_disables_content_capture(req)
        or (policy is not None and not policy.captures_payload)
    ):
        return True
    if isinstance(req, ct.SearchRequest):
        e = req.provider_options.exa if req.provider_options else None
        return bool(e and "hipaa" in (e.compliance, e.contents.compliance if e.contents else None))
    ef = req.provider_options.exa if req.provider_options else None
    return bool(ef and ef.compliance == "hipaa")


def allowed_replay_operations(ctx: ProjectContext) -> frozenset[rr.ReplayOperation]:
    tr = ctx.allows(PermissionAction.TRACES_READ)
    p = (("search", PermissionAction.SEARCH_EXECUTE), ("fetch", PermissionAction.FETCH_EXECUTE))
    return frozenset(op for op, act in p if tr or ctx.allows(act))


class ResultReplayStore:
    """Thread-safe, memory-bounded LRU + TTL store keyed by ``(project_id, request_id)``."""

    def __init__(
        self,
        *,
        ttl_seconds: int = 900,
        max_entries: int = 500,
        max_total_bytes: int = 33_554_432,
        max_entry_bytes: int = 4_194_304,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        if ttl_seconds < 0 or min(max_entries, max_total_bytes, max_entry_bytes) < 1:
            raise ValueError("invalid replay store bounds")
        self._ttl, self._max_entries = ttl_seconds, max_entries
        self._max_total, self._max_entry = max_total_bytes, max_entry_bytes
        self._clock, self._lock = clock or (lambda: datetime.now(UTC)), threading.Lock()
        self._entries: OrderedDict[tuple[UUID, str], _Entry] = OrderedDict()
        self._total_bytes = 0

    @classmethod
    def from_settings(cls, s: Settings) -> ResultReplayStore:
        ttl, me = s.result_replay_ttl_seconds, s.result_replay_max_entries
        mt, mx = s.result_replay_max_total_bytes, s.result_replay_max_entry_bytes
        return cls(ttl_seconds=ttl, max_entries=me, max_total_bytes=mt, max_entry_bytes=mx)

    @property
    def entry_count(self) -> int:
        with self._lock:
            return len(self._entries)

    @property
    def total_bytes(self) -> int:
        with self._lock:
            return self._total_bytes

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self._total_bytes = 0

    def _now(self) -> datetime:
        dt = self._clock()
        return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)

    def _purge_locked(self, now: datetime) -> None:
        for k in [k for k, e in self._entries.items() if now >= e[2]]:
            self._total_bytes -= len(self._entries.pop(k)[4])

    def record(
        self, *, project_id: UUID, request_id: str, response: ct.SearchResponse | ct.FetchResponse
    ) -> bool:
        if self._ttl <= 0 or not rr.is_valid_request_id(request_id):
            return False
        payload = response.model_dump_json().encode("utf-8")
        if (sz := len(payload)) > self._max_entry or sz > self._max_total:
            return False
        op: rr.ReplayOperation = "search" if isinstance(response, ct.SearchResponse) else "fetch"
        sm = build_result_summary(response, sz).model_dump_json().encode("utf-8")
        key = (project_id, request_id)
        with self._lock:
            now = self._now()
            self._purge_locked(now)
            if (old := self._entries.pop(key, None)) is not None:
                self._total_bytes -= len(old[4])
            while self._entries and (
                len(self._entries) >= self._max_entries or self._total_bytes + sz > self._max_total
            ):
                self._total_bytes -= len(self._entries.popitem(last=False)[1][4])
            self._entries[key] = (op, now, now + timedelta(seconds=self._ttl), sm, payload)
            self._total_bytes += sz
        return True

    def record_eligible(
        self,
        req: ct.SearchRequest | ct.FetchRequest,
        resp: ct.SearchResponse | ct.FetchResponse,
        pid: UUID,
        *,
        policy: ProjectTracePolicy | None = None,
        capture: bool = True,
        fallback_id: str | None = None,
    ) -> bool:
        if should_suppress_replay(req, policy=policy, capture=capture):
            return False
        if _response_targets_scrapecreators(resp):
            return False
        rid = (resp.usage.request_id if resp.usage else None) or fallback_id
        return bool(rid) and self.record(project_id=pid, request_id=rid, response=resp)

    def get(
        self,
        project_id: UUID,
        request_id: str,
        *,
        view: rr.ReplayView = "full",
        allowed_operations: AbstractSet[rr.ReplayOperation] | None = None,
    ) -> rr.ResultReplayResponse | None:
        if not rr.is_valid_request_id(request_id):
            return None
        key = (project_id, request_id)
        with self._lock:
            self._purge_locked(self._now())
            e = self._entries.get(key)
            if e is None or (allowed_operations is not None and e[0] not in allowed_operations):
                return None
            self._entries.move_to_end(key)
        op, st, ex, sm_b, pl_b = e
        cls = ct.SearchResponse if op == "search" else ct.FetchResponse
        res = cls.model_validate_json(pl_b) if view == "full" else None
        sm = _SUMMARY.validate_json(sm_b)
        d = {"request_id": request_id, "operation": op, "stored_at": st, "expires_at": ex}
        return rr.ResultReplayResponse.model_validate(d | {"summary": sm, "result": res})
