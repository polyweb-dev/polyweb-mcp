"""Caller-authorized project budget and actionable provider-health reads (POLYWEBMCP-85b)."""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from polyweb.configuration.provider_config import ProviderConfig
from polyweb.infrastructure.resilience import BreakerSnapshot, ResilientRunner
from polyweb.models import budget_period, projects, provider_names
from polyweb.models import caller_status as cs
from polyweb.models import contracts as c
from polyweb.models import provider_limits as pl
from polyweb.models.credentials import ALL_CREDENTIAL_OPERATIONS, CredentialOperation
from polyweb.persistence import bindings, credentials, key_pools, limit_ledger, pools, storage
from polyweb.persistence.transactions import begin_read_snapshot
from polyweb.services import monitoring, pool_budget, provider_bindings, provider_runtime
from polyweb.services.key_pools import pool_budget as resolve_pool_budget
from polyweb.services.provider_limits import ProviderLimitsService, _tavily_key_cap_zero
from polyweb.services.routing_order import catalog_call_costs

_ZERO, _MICROS, _B, _H = Decimal(0), Decimal(1_000_000), c.BreakerState, c.HealthStatus
_PROVIDERS = frozenset(p.value for p in provider_names.ProviderName)
_RANK = {"healthy": 0, "unknown": 1, "degraded": 2, "rate_limited": 3, "exhausted": 4}
_E = cs.CallerProviderHealthEntry
_Q = cs.ProviderQuotaBalance
_Repo = storage.SQLiteRepository
_Ctx = projects.ProjectContext
_Lim = ProviderLimitsService | None
_Dt = datetime | None
_Uid = UUID | None
_Uk = c.UnitKind | None
_Auth = pl.AuthMode
_Op = CredentialOperation
_Rate = tuple[int | None, _Dt]
_RateOut = tuple[_Rate, bool]
_Cbs = dict[tuple[UUID, int], BreakerSnapshot]
_Row = tuple[cs.ProviderBudgetEntry, _E | None]
_Out = tuple[cs.CallerProviderStatus, bool, str | None, int | None, _Dt]


def window_reset_at(now: datetime, period: budget_period.BudgetPeriod) -> datetime:
    nd = date.fromisoformat(budget_period.window_bounds(now, period)[1]) + timedelta(days=1)
    return datetime(nd.year, nd.month, nd.day, tzinfo=UTC)


@dataclass(frozen=True)
class HealthSignals:
    now: datetime
    system_enabled: bool = True
    budget_exhausted: bool = False
    breaker: BreakerSnapshot | None = None
    rate: _Rate = (None, None)
    health: tuple[c.ProviderHealth | None, _Dt, _Dt] = (None, None, None)
    rate_partial: bool = False


def _rate_deadline(now: datetime, rl_w: int | None, rate: _Rate) -> tuple[int, datetime] | None:
    ds = [now + timedelta(seconds=w) for w in (rl_w, rate[0]) if w and w > 0]
    if rate[1] and rate[1] > now:
        ds.append(rate[1])
    return (max(1, math.ceil(((u := max(ds)) - now).total_seconds())), u) if ds else None


def _blocked(e: cs.ProviderBudgetEntry, sig: HealthSignals, cb: c.BreakerState) -> _Out | None:
    if not sig.system_enabled or not e.operations:
        return "unavailable", False, "provider_disabled", None, None
    if sig.budget_exhausted or e.provider_quota.exhausted or e.exhausted:
        bud = sig.budget_exhausted or not e.provider_quota.exhausted
        rst = e.reset_at if bud else e.provider_quota.reset_at
        dl = _rate_deadline(sig.now, None, (None, rst))
        w, rsn = dl[0] if dl else None, "budget_exhausted" if bud else "quota_exhausted"
        return "exhausted", False, rsn, w, rst
    if cb is _B.OPEN:
        w = sig.breaker.retry_after_seconds if sig.breaker else None
        until = sig.now + timedelta(seconds=w) if w else None
        return "unavailable", False, "circuit_open", w, until
    rl_w = sig.breaker.rate_limited_retry_after_seconds if sig.breaker else None
    if dl := _rate_deadline(sig.now, rl_w, (None, None) if sig.rate_partial else sig.rate):
        return "rate_limited", False, "rate_limited", dl[0], dl[1]
    if sig.health[0] and sig.health[0].status is _H.UNAVAILABLE:
        return "unavailable", False, "provider_unavailable", None, None
    return None


def classify_binding_health(entry: cs.ProviderBudgetEntry, sig: HealthSignals) -> _E:
    cb = _B(sig.breaker.state) if sig.breaker else _B.CLOSED
    latest, ok_at, err_at = sig.health
    if (out := _blocked(entry, sig, cb)) is None:
        br_bad = sig.breaker is not None and sig.breaker.consecutive_failures > 0
        if cb is _B.HALF_OPEN:
            out = ("degraded", True, "circuit_half_open", None, None)
        elif sig.rate_partial:
            w, rst = _rate_deadline(sig.now, None, sig.rate) or (None, None)
            out = ("degraded", True, "partial_rate_limited", w, rst)
        elif (latest and latest.status is _H.DEGRADED) or br_bad:
            out = ("degraded", True, "recent_failures", None, None)
        else:
            ok = latest is not None and latest.status is _H.HEALTHY
            out = ("healthy" if ok else "unknown", True, None, None, None)
    st, routable, rsn, retry, rst = out
    return _E(
        provider=entry.provider,
        configured=True,
        search_enabled=_Op.SEARCH in entry.operations,
        fetch_enabled=_Op.FETCH in entry.operations,
        status=st,
        routable=routable,
        reason=rsn,
        circuit_state=cb,
        retry_after_seconds=retry,
        reset_at=rst,
        last_success_at=ok_at,
        last_error_at=err_at,
    )


def aggregate_provider_health(provider: str, entries: Sequence[_E]) -> _E:
    if len(entries) <= 1:
        return entries[0] if entries else _E(provider=provider, reason="unconfigured")
    ok = [e for e in entries if e.routable]
    best = (
        min(ok, key=lambda e: _RANK.get(e.status, 5))
        if ok
        else min(entries, key=lambda e: (e.retry_after_seconds is None, e.retry_after_seconds or 0))
    )
    part = bool(ok) and len(ok) < len(entries)
    return best.model_copy(
        update={
            "search_enabled": any(e.search_enabled for e in entries),
            "fetch_enabled": any(e.fetch_enabled for e in entries),
            "status": "degraded" if part and best.status in ("healthy", "unknown") else best.status,
            "reason": "partial_degradation" if part and not best.reason else best.reason,
            "last_success_at": max((x for e in entries if (x := e.last_success_at)), default=None),
            "last_error_at": max((x for e in entries if (x := e.last_error_at)), default=None),
        }
    )


async def project_budget(
    repo: _Repo, ctx: _Ctx, limits: _Lim = None, now: _Dt = None
) -> cs.CallerBudgetResponse:
    ts, pid = now or datetime.now(UTC), ctx.project_id
    rows = [b for b, _ in await _Reader(repo, limits, None, ts).load(pid, False)]
    rows.sort(key=lambda e: (e.provider, e.route_label, str(e.binding_id)))
    return cs.CallerBudgetResponse(project_id=pid, generated_at=ts, providers=tuple(rows))


async def provider_health(
    repo: _Repo, ctx: _Ctx, limits: _Lim = None, execution: Any = None, now: _Dt = None
) -> cs.CallerProviderHealthResponse:
    ts, pid = now or datetime.now(UTC), ctx.project_id
    grp: dict[str, list[_E]] = {}
    for _, h in await _Reader(repo, limits, execution, ts).load(pid, True):
        if h is not None:
            grp.setdefault(h.provider, []).append(h)
    out = tuple(aggregate_provider_health(n, grp.get(n, ())) for n in sorted(_PROVIDERS | set(grp)))
    return cs.CallerProviderHealthResponse(project_id=pid, generated_at=ts, providers=out)


class _Reader:
    def __init__(self, repo: _Repo, lim: _Lim, ex: Any, now: datetime) -> None:
        self.repo, self.lim, self.ex, self.now = repo, lim, ex, now

    async def load(self, pid: UUID, with_health: bool) -> list[_Row]:
        aid, raw = projects.DEFAULT_INSTALLATION_ACCOUNT_ID, []
        async with self.repo.session() as s:
            await begin_read_snapshot(s)
            b_list = await bindings.ProjectBindingRepository(s).list_for_project(project_id=pid)
            cr_repo = credentials.CredentialRepository(s)
            pr = await cr_repo.list_private_credentials(account_id=aid, project_id=pid)
            avail = {cr.id: (cr, ALL_CREDENTIAL_OPERATIONS) for cr in pr}
            for cr, ops in await cr_repo.list_granted_credentials(account_id=aid, project_id=pid):
                avail.setdefault(cr.id, (cr, ops))
            kp_list = await key_pools.KeyPoolRepository(s).list_for_project(pid)
            kps, up_map = {p.credential_id: p for p in kp_list}, {}
            if avail:
                lnk, cids = pools.CredentialPoolLinkRow, [str(k) for k in avail]
                q = select(lnk.credential_id, lnk.pool_id).where(lnk.credential_id.in_(cids))
                rows = (await s.execute(q.order_by(lnk.operation_scope.desc()))).all()
                up_map = {UUID(a): UUID(b) for a, b in rows}
            for b in b_list:
                if pair := avail.get(b.credential_id):
                    cr, granted = pair
                    kp, used, hb = kps.get(cr.id), 0, (None, None)
                    if kp and kp.budget_limit is not None:
                        used = await pool_budget.pool_budget_used_micros(s, kp.id, now=self.now)
                    if with_health:
                        hb = await _health_bounds(s, cr.provider_type, cr.id)
                    raw.append((b, cr, granted, kp, used, up_map.get(cr.id), hb))
        cbs = self._breakers({r[1].id for r in raw}) if with_health else {}
        return [await self._row(r, cbs, with_health) for r in raw]

    async def _row(self, raw: tuple[Any, ...], cbs: _Cbs, with_health: bool) -> _Row:
        b, cr, granted, kp, used, up_id, (ok_at, err_at) = raw
        prov, cfg = cr.provider_type, ProviderConfig()
        if prov in _PROVIDERS:
            cfg = await provider_runtime.effective_config_for_name(self.repo, prov)
        auth = _Auth.KEYLESS if cr.auth_mode == "keyless" else _Auth.KEYED
        sup = provider_bindings.supported_operations(cr) or b.enabled_operations
        sys_ops = {op for op in _Op if cfg.allows(c.UsageOperation(op.value))}
        ops = (b.enabled_operations & granted & sup & sys_ops) if cfg.enabled else frozenset()
        cap, spent, rem, win, p_rst, p_ex = self._pool_cap(kp, used, auth, ops)
        quota = await self._quota(cr, up_id, auth, cfg)
        entry = cs.ProviderBudgetEntry(
            provider=prov,
            binding_id=b.id,
            route_label=b.route_label,
            pool_id=kp.id if kp else None,
            pool_label=kp.label if kp else None,
            operations=tuple(sorted(ops, key=lambda o: o.value)),
            cap_usd=cap,
            spent_usd=spent,
            remaining_usd=rem,
            window=win,
            reset_at=p_rst,
            exhausted=p_ex or quota.exhausted,
            provider_quota=quota,
        )
        if not with_health:
            return entry, None
        rate, partial = await self._rate_wait(cr, auth, entry.operations, up_id)
        latest = await self.repo.latest_health(prov, credential_id=cr.id)
        br = cbs.get((cr.id, cr.generation))
        sig = HealthSignals(self.now, cfg.enabled, p_ex, br, rate, (latest, ok_at, err_at), partial)
        return entry, classify_binding_health(entry, sig)

    def _pool_cap(self, kp: Any, used: int, auth: _Auth, ops: frozenset[_Op]) -> tuple[Any, ...]:
        b = resolve_pool_budget(kp.budget_limit, kp.budget_window_seconds) if kp else None
        if not b or not kp:
            return None, None, None, None, None, False
        spent, rem = (u := Decimal(used) / _MICROS), max(_ZERO, b.limit - u)
        costs = catalog_call_costs(kp.provider_type, keyless=auth is _Auth.KEYLESS)
        rel = [costs[u] for op in ops if (u := c.UsageOperation(op.value)) in costs]
        ex = rem <= 0 or (bool(rel) and min(rel) > 0 and rem < min(rel))
        return b.limit, spent, rem, b.period, window_reset_at(self.now, b.period), ex

    def _breakers(self, cids: set[UUID]) -> _Cbs:
        fn = getattr(getattr(self.ex, "_adapter_cache", None), "live_adapters", None)
        if not callable(fn) or not cids:
            return {}
        return {
            (cid, gen): snap
            for cid, gen, adp in fn(cids)
            if isinstance(r := getattr(adp, "dispatch_runner", None), ResilientRunner)
            and (snap := r.breaker_snapshot(adp.name))
        }

    async def _rate_wait(self, cr: Any, auth: _Auth, ops: Sequence[_Op], up: _Uid) -> _RateOut:
        if not self.lim or not ops:
            return (None, None), False
        admitted, denied = False, list[tuple[datetime, int]]()
        for op in ops:
            ctx = pl.LimitCallContext(
                provider=cr.provider_type,
                operation=pl.LimitOperation(op.value),
                auth_mode=auth,
                attempt_id="status",
                requested_at=self.now,
                credential_id=cr.id,
                upstream_pool_id=up,
            )
            adm = await self.lim.rate_limits.admit(ctx)
            if adm.admitted:
                admitted = True
                continue
            rst = max((d.reset_at for d in adm.denials if d.reset_at), default=None)
            if dl := _rate_deadline(self.now, None, (adm.retry_after_seconds or 1, rst)):
                denied.append((dl[1], dl[0]))
        best = min(denied) if denied else None
        return ((best[1], best[0]), admitted) if best else ((None, None), False)

    async def _native(self, cr: Any, up: _Uid, auth: _Auth) -> pl.NativePool | None:
        if not self.lim or not (base := self.lim.observation_pool_id(cr.provider_type, auth)):
            return None
        sc = pl.ProviderObservationScope(
            credential_id=cr.id, upstream_pool_id=up, credential_generation=cr.generation
        )
        pool = await self.repo.limits.get_pool(sc.native_pool_id(base))
        if pool is None and up is not None:
            pool = await self.repo.limits.get_pool(f"{base}#cred:{cr.id}")
        return pool if pool and pool.credential_generation in (0, cr.generation) else None

    def _native_quota(self, n: pl.NativePool, cfg: ProviderConfig, du: _Uk, dw: str | None) -> _Q:
        k_exp = limit_ledger.is_expired_keenable_402(
            provider=n.provider,
            auth_mode=n.auth_mode,
            source=n.source,
            reset_at=n.reset_at,
            observed_at=n.observed_at,
            now=self.now,
        )
        exp = k_exp or (n.reset_at is not None and n.reset_at <= self.now)
        u, a, rst, conf = n.native_unit or du, n.allowance, n.reset_at, n.confidence
        v402, est = n.source == "vendor_402", conf is pl.Confidence.ESTIMATED
        r = None if exp and (v402 or n.remaining == _ZERO) else n.remaining
        t_ok = cfg.tavily_paygo_enabled or bool(self.lim and self.lim._tavily_paygo_confirmed(n))
        is_tav = n.provider == "tavily" and n.auth_mode is _Auth.KEYED
        paygo = is_tav and t_ok and not _tavily_key_cap_zero(n)
        soft = est and (n.provider == "parallel" or (n.provider == "exa" and not n.manual_anchor))
        ex = not exp and not paygo and (v402 or (r is not None and r <= _ZERO and not soft))
        return _Q(
            unit=u, allowance=a, remaining=r, window=dw, reset_at=rst, confidence=conf, exhausted=ex
        )

    async def _quota(self, cr: Any, up: _Uid, auth: _Auth, cfg: ProviderConfig) -> _Q:
        prov, all_r = cr.provider_type, (self.lim.records if self.lim else ())
        rec = next((r for r in all_r if r.provider == prov and r.auth_mode is auth), None)
        du = rec.native_unit if rec else None
        dw = rec.budget.allowance_period if rec and rec.budget else None
        nat = await self._native(cr, up, auth)
        if nat and nat.remaining is None and nat.allowance is None and nat.source != "vendor_402":
            nat = None
        snap = await self.repo.latest_quota(prov, pool_id=up) if up else None
        snap = snap or await self.repo.latest_quota(prov, credential_id=cr.id)
        if not snap or (nat and nat.observed_at and snap.observed_at <= nat.observed_at):
            return self._native_quota(nat, cfg, du, dw) if nat else _Q(unit=du, window=dw)
        s = monitoring.normalize_degenerate_quota(snap)
        u, a, rst = s.unit_kind or du, s.limit, s.reset_at
        conf, exp = pl.Confidence(s.source.value), rst is not None and rst <= self.now
        r = None if exp and s.remaining == _ZERO else s.remaining
        ex = not exp and monitoring.is_hard_quota_exhausted(prov, s, now=self.now)
        return _Q(
            unit=u, allowance=a, remaining=r, window=dw, reset_at=rst, confidence=conf, exhausted=ex
        )


async def _health_bounds(s: AsyncSession, prov: str, cid: UUID) -> tuple[_Dt, _Dt]:
    row = storage.ProviderHealthRow
    scope = or_(row.credential_id == str(cid), row.credential_id.is_(None))
    stmt = select(row.status, func.max(row.checked_at)).where(row.provider == prov, scope)
    rows = (await s.execute(stmt.group_by(row.status))).all()
    by_st = {st: datetime.fromisoformat(str(ts)) for st, ts in rows if ts}
    err = max((by_st[k] for k in ("degraded", "unavailable") if k in by_st), default=None)
    return by_st.get("healthy"), err
