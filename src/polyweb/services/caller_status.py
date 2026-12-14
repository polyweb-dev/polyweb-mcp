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
from polyweb.models import caller_status as cs
from polyweb.models import contracts as c
from polyweb.models import provider_limits as pl
from polyweb.models.budget_period import BudgetPeriod, window_bounds
from polyweb.models.credentials import ALL_CREDENTIAL_OPERATIONS, CredentialOperation
from polyweb.models.projects import DEFAULT_INSTALLATION_ACCOUNT_ID, ProjectContext
from polyweb.models.provider_names import ProviderName
from polyweb.persistence import bindings, credentials, key_pools, pools
from polyweb.persistence.storage import ProviderHealthRow, SQLiteRepository
from polyweb.persistence.transactions import begin_read_snapshot
from polyweb.services.key_pools import pool_budget
from polyweb.services.pool_budget import pool_budget_used_micros
from polyweb.services.provider_bindings import supported_operations
from polyweb.services.provider_limits import ProviderLimitsService
from polyweb.services.provider_runtime import effective_config_for_name
from polyweb.services.routing_order import catalog_call_costs

_MICROS = Decimal(1_000_000)
_PROVIDERS = frozenset(p.value for p in ProviderName)
_RANK = {"healthy": 0, "unknown": 1, "degraded": 2, "rate_limited": 3, "exhausted": 4}
_E = cs.CallerProviderHealthEntry
_Q = cs.ProviderQuotaBalance
_Row = tuple[cs.ProviderBudgetEntry, _E | None]
_B, _H = c.BreakerState, c.HealthStatus
_Out = tuple[cs.CallerProviderStatus, bool, str | None, int | None, datetime | None]


def window_reset_at(now: datetime, period: BudgetPeriod) -> datetime:
    nd = date.fromisoformat(window_bounds(now, period)[1]) + timedelta(days=1)
    return datetime(nd.year, nd.month, nd.day, tzinfo=UTC)


@dataclass(frozen=True)
class HealthSignals:
    now: datetime
    system_enabled: bool = True
    budget_exhausted: bool = False
    breaker: BreakerSnapshot | None = None
    rate: tuple[int | None, datetime | None] = (None, None)
    health: tuple[c.ProviderHealth | None, datetime | None, datetime | None] = (None, None, None)


def _blocked(e: cs.ProviderBudgetEntry, sig: HealthSignals, cb: c.BreakerState) -> _Out | None:
    if not sig.system_enabled or not e.operations:
        return "unavailable", False, "provider_disabled", None, None
    if sig.budget_exhausted or e.provider_quota.exhausted or e.exhausted:
        bud = sig.budget_exhausted or not e.provider_quota.exhausted
        rst = e.reset_at if bud else e.provider_quota.reset_at
        d = (rst - sig.now).total_seconds() if rst else 0.0
        w = max(1, math.ceil(d)) if d > 0 else None
        return "exhausted", False, ("budget_exhausted" if bud else "quota_exhausted"), w, rst
    if cb is _B.OPEN:
        w = sig.breaker.retry_after_seconds if sig.breaker else None
        until = sig.now + timedelta(seconds=w) if w else None
        return "unavailable", False, "circuit_open", w, until
    rl_w = sig.breaker.rate_limited_retry_after_seconds if sig.breaker else None
    rw = max((w for w in (rl_w, sig.rate[0]) if w and w > 0), default=0)
    if rw > 0:
        until = sig.rate[1] or (sig.now + timedelta(seconds=rw))
        return "rate_limited", False, "rate_limited", rw, until
    if sig.health[0] and sig.health[0].status is _H.UNAVAILABLE:
        return "unavailable", False, "provider_unavailable", None, None
    return None


def classify_binding_health(entry: cs.ProviderBudgetEntry, sig: HealthSignals) -> _E:
    cb = _B(sig.breaker.state) if sig.breaker else _B.CLOSED
    latest, ok_at, err_at = sig.health
    out = _blocked(entry, sig, cb)
    if out is None:
        br_bad = sig.breaker is not None and sig.breaker.consecutive_failures > 0
        if cb is _B.HALF_OPEN:
            out = ("degraded", True, "circuit_half_open", None, None)
        elif (latest and latest.status is _H.DEGRADED) or br_bad:
            out = ("degraded", True, "recent_failures", None, None)
        else:
            ok = latest is not None and latest.status is _H.HEALTHY
            out = ("healthy" if ok else "unknown", True, None, None, None)
    st, routable, rsn, retry, rst = out
    return _E(
        provider=entry.provider,
        configured=True,
        search_enabled=CredentialOperation.SEARCH in entry.operations,
        fetch_enabled=CredentialOperation.FETCH in entry.operations,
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
    if not entries:
        return _E(provider=provider, reason="unconfigured")
    if len(entries) == 1:
        return entries[0]
    ok = [e for e in entries if e.routable]
    if ok:
        best = min(ok, key=lambda e: _RANK.get(e.status, 5))
    else:
        best = min(
            entries, key=lambda e: (e.retry_after_seconds is None, e.retry_after_seconds or 0)
        )
    part = bool(ok) and len(ok) < len(entries)
    upd = {
        "search_enabled": any(e.search_enabled for e in entries),
        "fetch_enabled": any(e.fetch_enabled for e in entries),
        "status": "degraded" if part and best.status in ("healthy", "unknown") else best.status,
        "reason": "partial_degradation" if part and not best.reason else best.reason,
        "last_success_at": max((x for e in entries if (x := e.last_success_at)), default=None),
        "last_error_at": max((x for e in entries if (x := e.last_error_at)), default=None),
    }
    return best.model_copy(update=upd)


async def project_budget(
    repo: SQLiteRepository,
    ctx: ProjectContext,
    limits: ProviderLimitsService | None = None,
    now: datetime | None = None,
) -> cs.CallerBudgetResponse:
    ts, pid = now or datetime.now(UTC), ctx.project_id
    rows = [b for b, _ in await _Reader(repo, limits, None, ts).load(pid, False)]
    rows.sort(key=lambda e: (e.provider, e.route_label, str(e.binding_id)))
    return cs.CallerBudgetResponse(project_id=pid, generated_at=ts, providers=tuple(rows))


async def provider_health(
    repo: SQLiteRepository,
    ctx: ProjectContext,
    limits: ProviderLimitsService | None = None,
    execution: Any | None = None,
    now: datetime | None = None,
) -> cs.CallerProviderHealthResponse:
    ts, pid = now or datetime.now(UTC), ctx.project_id
    grp: dict[str, list[_E]] = {}
    for _, h in await _Reader(repo, limits, execution, ts).load(pid, True):
        if h is not None:
            grp.setdefault(h.provider, []).append(h)
    names = sorted(_PROVIDERS | set(grp))
    out = tuple(aggregate_provider_health(n, grp.get(n, ())) for n in names)
    return cs.CallerProviderHealthResponse(project_id=pid, generated_at=ts, providers=out)


class _Reader:
    def __init__(
        self, repo: SQLiteRepository, lim: ProviderLimitsService | None, ex: Any, now: datetime
    ) -> None:
        self.repo, self.lim, self.ex, self.now = repo, lim, ex, now

    async def load(self, pid: UUID, with_health: bool) -> list[_Row]:
        aid, raw = DEFAULT_INSTALLATION_ACCOUNT_ID, []
        async with self.repo.session() as s:
            await begin_read_snapshot(s)
            b_list = await bindings.ProjectBindingRepository(s).list_for_project(project_id=pid)
            cr_repo = credentials.CredentialRepository(s)
            priv = await cr_repo.list_private_credentials(account_id=aid, project_id=pid)
            avail = {cr.id: (cr, ALL_CREDENTIAL_OPERATIONS) for cr in priv}
            for cr, ops in await cr_repo.list_granted_credentials(account_id=aid, project_id=pid):
                avail.setdefault(cr.id, (cr, ops))
            kp_list = await key_pools.KeyPoolRepository(s).list_for_project(pid)
            kps, up_map = {p.credential_id: p for p in kp_list}, {}
            if avail:
                lnk = pools.CredentialPoolLinkRow
                cids = [str(k) for k in avail]
                q = select(lnk.credential_id, lnk.pool_id).where(lnk.credential_id.in_(cids))
                rows = (await s.execute(q.order_by(lnk.operation_scope.desc()))).all()
                up_map = {UUID(a): UUID(b) for a, b in rows}
            for b in b_list:
                if (pair := avail.get(b.credential_id)) is None:
                    continue
                cr, granted = pair
                kp = kps.get(cr.id)
                used = 0
                if kp and kp.budget_limit is not None:
                    used = await pool_budget_used_micros(s, kp.id, now=self.now)
                hb = (None, None)
                if with_health:
                    hb = await _health_bounds(s, cr.provider_type, cr.id)
                raw.append((b, cr, granted, kp, used, up_map.get(cr.id), hb))
        cbs = self._breakers({r[1].id for r in raw}) if with_health else {}
        return [await self._row(r, cbs, with_health) for r in raw]

    async def _row(
        self, raw: tuple[Any, ...], cbs: dict[tuple[UUID, int], BreakerSnapshot], with_health: bool
    ) -> _Row:
        b, cr, granted, kp, used, up_id, (ok_at, err_at) = raw
        prov = cr.provider_type
        cfg = ProviderConfig()
        if prov in _PROVIDERS:
            cfg = await effective_config_for_name(self.repo, prov)
        auth = pl.AuthMode.KEYLESS if cr.auth_mode == "keyless" else pl.AuthMode.KEYED
        sup = supported_operations(cr) or b.enabled_operations
        sys_ops = {op for op in CredentialOperation if cfg.allows(c.UsageOperation(op.value))}
        ops = (b.enabled_operations & granted & sup & sys_ops) if cfg.enabled else frozenset()
        cap, spent, rem, win, p_rst, p_ex = self._pool_cap(kp, used, auth, ops)
        quota = await self._quota(cr, up_id, auth)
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
        rate = await self._rate_wait(cr, auth, entry.operations, up_id)
        latest = await self.repo.latest_health(prov, credential_id=cr.id)
        br = cbs.get((cr.id, cr.generation))
        sig = HealthSignals(self.now, cfg.enabled, p_ex, br, rate, (latest, ok_at, err_at))
        return entry, classify_binding_health(entry, sig)

    def _pool_cap(
        self, kp: Any, used: int, auth: pl.AuthMode, ops: frozenset[CredentialOperation]
    ) -> tuple[Any, ...]:
        b = pool_budget(kp.budget_limit, kp.budget_window_seconds) if kp else None
        if not b or not kp:
            return None, None, None, None, None, False
        spent = Decimal(used) / _MICROS
        rem = max(Decimal(0), b.limit - spent)
        costs = catalog_call_costs(kp.provider_type, keyless=auth is pl.AuthMode.KEYLESS)
        rel = [costs[u] for op in ops if (u := c.UsageOperation(op.value)) in costs]
        ex = rem <= 0 or (bool(rel) and min(rel) > 0 and rem < min(rel))
        return b.limit, spent, rem, b.period, window_reset_at(self.now, b.period), ex

    def _breakers(self, cids: set[UUID]) -> dict[tuple[UUID, int], BreakerSnapshot]:
        fn = getattr(getattr(self.ex, "_adapter_cache", None), "live_adapters", None)
        if not callable(fn) or not cids:
            return {}
        return {
            (cid, gen): snap
            for cid, gen, adp in fn(cids)
            if isinstance(r := getattr(adp, "dispatch_runner", None), ResilientRunner)
            and (snap := r.breaker_snapshot(adp.name))
        }

    async def _rate_wait(
        self, cr: Any, auth: pl.AuthMode, ops: Sequence[CredentialOperation], up_id: UUID | None
    ) -> tuple[int | None, datetime | None]:
        if not self.lim or not ops:
            return None, None
        waits: list[int] = []
        resets: list[datetime] = []
        for op in ops:
            ctx = pl.LimitCallContext(
                provider=cr.provider_type,
                operation=pl.LimitOperation(op.value),
                auth_mode=auth,
                attempt_id="status",
                requested_at=self.now,
                credential_id=cr.id,
                upstream_pool_id=up_id,
            )
            adm = await self.lim.rate_limits.admit(ctx)
            if adm.admitted:
                return None, None
            waits.append(adm.retry_after_seconds or 1)
            resets.extend(d.reset_at for d in adm.denials if d.reset_at)
        return (min(waits) if waits else None), (min(resets) if resets else None)

    async def _native(self, cr: Any, up_id: UUID | None, auth: pl.AuthMode) -> pl.NativePool | None:
        if not self.lim or not (base := self.lim.observation_pool_id(cr.provider_type, auth)):
            return None
        sc = pl.ProviderObservationScope(
            credential_id=cr.id, upstream_pool_id=up_id, credential_generation=cr.generation
        )
        pool = await self.repo.limits.get_pool(sc.native_pool_id(base))
        if pool is None and up_id is not None:
            pool = await self.repo.limits.get_pool(f"{base}#cred:{cr.id}")
        return pool if pool and pool.credential_generation in (0, cr.generation) else None

    async def _quota(self, cr: Any, up_id: UUID | None, auth: pl.AuthMode) -> _Q:
        prov, all_r = cr.provider_type, (self.lim.records if self.lim else ())
        rec = next((r for r in all_r if r.provider == prov and r.auth_mode is auth), None)
        du = rec.native_unit if rec else None
        dw = rec.budget.allowance_period if rec and rec.budget else None
        nat = await self._native(cr, up_id, auth)
        snap = await self.repo.latest_quota(prov, pool_id=up_id) if up_id else None
        snap = snap or await self.repo.latest_quota(prov, credential_id=cr.id)
        nat_v = nat and (nat.remaining is not None or nat.allowance is not None)
        has_nat = bool(nat_v or (nat and nat.source == "vendor_402"))
        nat_obs = nat.observed_at if nat else None
        if snap and (not has_nat or nat_obs is None or snap.observed_at > nat_obs):
            u, a, r = snap.unit_kind or du, snap.limit, snap.remaining
            rst, conf = snap.reset_at, pl.Confidence(snap.source.value)
            soft = c.is_soft_quota_zero(prov, snap)
            ex = bool(r is not None and r <= 0 and not soft and (not rst or rst > self.now))
        elif has_nat and nat is not None:
            rst, exp = nat.reset_at, nat.reset_at is not None and nat.reset_at <= self.now
            u, a = nat.native_unit or du, nat.allowance
            r = None if (nat.source == "vendor_402" and exp) else nat.remaining
            conf = nat.confidence
            est = conf is pl.Confidence.ESTIMATED
            soft = est and (prov == "parallel" or (prov == "exa" and not nat.manual_anchor))
            ex = not exp and (nat.source == "vendor_402" or (r is not None and r <= 0 and not soft))
        else:
            return _Q(unit=du, window=dw)
        return _Q(
            unit=u, allowance=a, remaining=r, window=dw, reset_at=rst, confidence=conf, exhausted=ex
        )


async def _health_bounds(
    s: AsyncSession, prov: str, cid: UUID
) -> tuple[datetime | None, datetime | None]:
    row = ProviderHealthRow
    scope = or_(row.credential_id == str(cid), row.credential_id.is_(None))
    stmt = select(row.status, func.max(row.checked_at)).where(row.provider == prov, scope)
    rows = (await s.execute(stmt.group_by(row.status))).all()
    by_st = {st: datetime.fromisoformat(str(ts)) for st, ts in rows if ts}
    err = max((by_st[k] for k in ("degraded", "unavailable") if k in by_st), default=None)
    return by_st.get("healthy"), err
