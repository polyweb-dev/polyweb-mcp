"""Behavioral tests for execution boundary cache policy, usability gate, and cache seam."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from decimal import Decimal
from functools import partial
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from pydantic import AnyHttpUrl, SecretStr, TypeAdapter
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from polyweb.adapters.base import ProviderAdapter
from polyweb.configuration.config import Settings
from polyweb.configuration.provider_config import ProviderConfig
from polyweb.models import cache, contracts, execution_failures, projects, settings
from polyweb.models.credentials import CredentialOperation as _CO
from polyweb.persistence import api_keys, bindings, fast_reads, storage, users
from polyweb.persistence import projects as pp
from polyweb.persistence import settings as ps
from polyweb.services import cache_runtime, execution_cache, execution_legs, execution_scope
from polyweb.services.credentials import ResolvedCredential

cm, ct, ef, pm, ms = cache, contracts, execution_failures, projects, settings
cr, ec, el, es = cache_runtime, execution_cache, execution_legs, execution_scope

_T0, _U = datetime(2026, 12, 12, 12, 0, tzinfo=UTC), TypeAdapter(AnyHttpUrl).validate_python
_ACC, _PA_S = pm.DEFAULT_INSTALLATION_ACCOUNT_ID, pm.PermissionAction.SEARCH_EXECUTE
_U1, _U2 = _U("https://docs.example.com/guide"), _U("https://docs.example.com/cold")
_POL = cm.EffectiveCachePolicy(cache_scope=cm.CacheScope.PROJECT)
_DIS, _OK = _POL.model_copy(update={"cache_enabled": False}), Settings(cache_enabled=True)
_RQ, _FQ, _RP = ct.SearchRequest, ct.FetchRequest, ct.RoutingPreference
_RM, _UO, _CM, _HT = ct.RoutingMode, ct.UsageOperation, cm.CacheMode, cm.CacheHitTier
_OPS, _SC = frozenset({_CO.SEARCH, _CO.FETCH}), frozenset({"search.execute"})
_EBM, _NS = ef.ExecutionBindingMissing, ms.SETTINGS_NAMESPACE
_SK = {"namespace": _NS, "schema_version": ms.SETTINGS_SCHEMA_VERSION, "expected_revision": 0}


class _StubAdapter(ProviderAdapter):
    name, capabilities = "stub", ct.ProviderCapabilities(search=True, fetch=True)

    async def search(self, request: _RQ) -> ct.SearchResponse:
        raise NotImplementedError(request.query)

    async def fetch(self, request: _FQ) -> ct.FetchResponse:
        raise NotImplementedError(str(request.url))

    async def estimate_cost(self, request: _RQ | _FQ) -> ct.CostEstimate:
        raise NotImplementedError(type(request).__name__)


class _FakeHost:
    account_id = _ACC

    def __init__(self, cands, *, res=None, allow=None, pe=None, ae=None):
        self.cands, self.res, self.allow = tuple(cands), res or {}, allow or {}
        self.p_err, self.a_err, self.cache = pe, ae, el.CredentialAdapterCache()

    async def plan_execution(self, _req, _op, ctx: pm.ProjectContext, **_: bool):
        if self.p_err:
            raise self.p_err
        return el.ExecutionPlan(ct.RoutingConfigResponse(), ctx, 4, self.cands)

    async def resolve_candidate_leg(self, ctx, c: el._Candidate, _op, *, project_max_concurrency=0):
        if not self.res.get(c.binding.id, True):
            return None
        key = (c.provider, c.credential_id, c.credential_generation, 0, "d")
        lease = await self.cache.lease(key, _StubAdapter)
        cred = ResolvedCredential(c.credential_id, c.provider, 1, _OPS, SecretStr("k"))
        return el._Leg(c.binding, cred, None, None, c.config, lease, ctx, project_max_concurrency)

    def leg_allows(self, leg: el._Leg, _req, _op) -> bool:
        if self.a_err:
            raise self.a_err
        return self.allow.get(leg.provider, True)


class _NullRepo:
    database_path: Path | None = None
    session = staticmethod(lambda: (_ for _ in ()).throw(RuntimeError("unused")))

    async def record_usage_batch(self, _entries) -> int:
        return 0


def _ctx(pid: UUID | None = None):
    perms = frozenset({_PA_S, pm.PermissionAction.FETCH_EXECUTE})
    pr = pm.HumanPrincipal(user_id=uuid4(), session_id=uuid4())
    kw = dict(account_id=_ACC, project_id=pid or uuid4(), principal=pr, effective_permissions=perms)
    return (c := pm.ProjectContext(**kw)), es.execution_attribution(c)


def _cand(pid: UUID, prov: str) -> el._Candidate:
    bid, cid, sc = uuid4(), uuid4(), pm.CredentialOwnerScope.PROJECT
    b = bindings.StoredBinding(bid, pid, cid, sc, prov, _OPS, 1, {}, uuid4(), _T0, _T0, 1)
    return el._Candidate(b, prov, cid, 1, ProviderConfig(), None)


async def _up(log, resp, p):
    return log.append(p) or resp


async def _open_repo(db: Path, *, fast: bool = True) -> storage.SQLiteRepository:
    eng = create_async_engine(f"sqlite+aiosqlite:///{db}")
    sf = None if fast else async_sessionmaker(eng, expire_on_commit=False)
    repo = storage.SQLiteRepository(eng) if sf is None else storage.SQLiteRepository(eng, sf)
    async with eng.begin() as conn:
        await conn.run_sync(storage.Base.metadata.create_all)
    return repo


async def _seed(repo: storage.SQLiteRepository, *, v4: bool = False) -> tuple[UUID, UUID, UUID]:
    async with repo.session() as s:
        ud = {"email": "a@e.io", "hashed_password": "h", "is_active": True}
        u = await users.UserDatabase(s, users.UserRow).create(ud)
        await pp.bootstrap_fresh_installation(s, u.id)
        pc = pm.ProjectCreate(name="P", initial_admin_user_id=u.id)
        pkw = dict(account_id=_ACC, created_by=u.id, project_create=pc)
        proj, _, _ = await pp.ProjectRepository(s).create_project_with_admin(**pkw)
        kw = dict(project_id=proj.id, label="k", prefix="pw_k", verifier_digest="d" * 64)
        akr = api_keys.ProjectApiKeyRepository(s)
        key = await akr.create(**kw, scopes=_SC, created_by=u.id, expires_at=None)
        if v4:
            sd = {"execution": {"cache_ttl_seconds": 420}}
            ov = {"execution": {"cache_scope": "project", "cache_ttl_seconds": 150}}
            await ps.SystemSettingsRepository(s).compare_and_set(**_SK, document=sd)
            pr_r = ps.ProjectSettingsRepository(s)
            await pr_r.compare_and_set(**_SK, project_id=proj.id, overrides=ov)
        await s.commit()
    return u.id, proj.id, key.id


async def test_execution_scope_cache_policy_and_fail_closed(tmp_path: Path, monkeypatch) -> None:
    rf, rs = await _open_repo(db := tmp_path / "scope.db"), await _open_repo(db, fast=False)
    try:
        uid, pid, kid = await _seed(rf, v4=True)
        h_pr = pm.HumanPrincipal(user_id=uid, session_id=uuid4())
        k_pr = pm.ProjectApiKeyPrincipal(api_key_id=kid, project_id=pid, scopes=_SC)
        for repo, pr in ((r, p) for r in (rf, rs) for p in (h_pr, k_pr)):
            b = await es.resolve_execution_boundary(repo, pr, project_id=pid, action=_PA_S)
            p = b.cache_policy
            assert p.cache_enabled and p.cache_scope is cm.CacheScope.PROJECT
            assert p.cache_ttl_seconds == 150
        ctx, _ = _ctx(pid)
        assert es.ExecutionBoundary(ctx, pm.ProjectTracePolicy()).cache_policy.cache_enabled
        act, fb, bad = pm.ProjectStatus.ACTIVE, fast_reads.FastBoundaryRead, ps.StoredSettings
        s1, s2 = fb(ctx, act, None, None, None, True), fb(ctx, act, None, bad(_NS, 99, {}, 1), None)
        assert all(
            es._cache_policy_from_boundary(x) == es.UNRESOLVED_CACHE_POLICY for x in (s1, s2)
        )

        async def _boom(*_: object, **__: object) -> cm.EffectiveCachePolicy:
            raise RuntimeError("settings read failed")

        monkeypatch.setattr(es, "project_cache_policy_in_session", _boom)
        async with rs.session() as s:
            assert await es._cache_policy_in_session(s, ctx) == es.UNRESOLVED_CACHE_POLICY
    finally:
        await rs.close(), await rf.close()


async def test_pre_admission_usability_verification_and_errors() -> None:
    ctx, _ = _ctx()
    c1, c2 = _cand(ctx.project_id, "exa"), _cand(ctx.project_id, "brave")
    c3, q = _cand(ctx.project_id, "tavily"), _RQ(query="q")
    req_f, is_f = el.normalize_plan_request(_RQ(query="q", fanout=True))
    assert is_f and req_f.routing.mode is _RM.FANOUT and not el.normalize_plan_request(q)[1]
    assert not el.normalize_plan_request(_FQ(url=_U1))[1]
    mkp = partial(el.ExecutionPlan, ct.RoutingConfigResponse(), ctx, 4)

    vf = el.verify_pre_admission_usability
    h1 = _FakeHost([c1, c2, c3], res={c1.binding.id: False}, allow={"brave": False})
    h2 = _FakeHost([c3, c1, _cand(ctx.project_id, "exa")])
    p0, p1, p2 = mkp(()), mkp((c1,)), mkp(h2.cands)
    assert await vf(h1, mkp((c1, c2, c3)), q, _UO.SEARCH, is_fanout=False) == "tavily"
    assert await vf(h2, p2, req_f, _UO.SEARCH, is_fanout=True) == "fanout:exa,tavily"
    pin_ok = _RQ(query="q", routing=_RP(binding_id=c3.binding.id))
    assert await vf(h2, p2, pin_ok, _UO.SEARCH, is_fanout=False) == "tavily"
    r_ex = _RQ(query="q", routing=_RP(mode=_RM.REQUIRE, providers=["exa"]))
    r_pa = _RQ(query="q", routing=_RP(mode=_RM.REQUIRE, providers=["parallel"]))
    hu, hd = _FakeHost([c1], res={c1.binding.id: False}), _FakeHost([c1], allow={"exa": False})
    for h, pl, req, op, fan, msg in (
        (h2, p0, q, _UO.SEARCH, False, "no provider is configured"),
        (h2, p0, r_ex, _UO.SEARCH, False, "exa"),
        (h2, p0, req_f, _UO.SEARCH, True, "no eligible provider"),
        (h2, p2, r_pa, _UO.SEARCH, False, "parallel"),
        (h2, p2, _RQ(query="q", routing=_RP(binding_id=uuid4())), _UO.SEARCH, False, "pinned"),
        (hu, p1, q, _UO.SEARCH, False, "reconnect"),
        (hu, p1, q, _UO.SEARCH, True, "no eligible provider"),
        (hd, p1, _FQ(url=_U1), _UO.FETCH, False, "no eligible provider is available for fetch"),
        (hd, p1, r_ex, _UO.SEARCH, False, "no required provider is eligible: exa"),
    ):
        with pytest.raises(_EBM, match=msg):
            await vf(h, pl, req, op, is_fanout=fan)
    he = _FakeHost([c1], ae=ef.ExecutionError("bad"))
    with pytest.raises(ef.ExecutionError, match="bad"):
        await vf(he, p1, q, _UO.SEARCH, is_fanout=False)
    assert sum(e.active for h in (h1, h2, hd, he) for e in h.cache._entries.values()) == 0
    for h in (h1, h2, hd, he):
        await h.cache.aclose()


async def test_build_execution_cache_guards_and_sibling_lifecycle(tmp_path: Path, monkeypatch):
    (cwd := tmp_path / "cwd").mkdir()
    monkeypatch.chdir(cwd)
    monkeypatch.delenv("POLYWEB_CACHE_DB", raising=False)
    em = create_async_engine("sqlite+aiosqlite:///:memory:")
    ee = create_async_engine("sqlite+aiosqlite://")
    rf, bc = await _open_repo(tmp_path / "polyweb.db"), ec.build_execution_cache
    try:
        assert isinstance(rf, ec.CacheRepository) and bc(None) is None
        assert bc(rf, settings=Settings(cache_enabled=False)) is None
        for bad in (storage.SQLiteRepository(em), storage.SQLiteRepository(ee), _NullRepo()):
            assert bc(bad, settings=_OK) is None
        (bad_dir := tmp_path / "as_dir").mkdir()
        (corrupt := tmp_path / "corrupt.db").write_bytes(b"not sqlite")
        for opt in (":memory:", str(bad_dir), str(corrupt)):
            assert bc(rf, settings=Settings(cache_enabled=True, cache_db=opt)) is None
        async with rf.session() as s:
            doc = {"cache": {"max_entries": 1234}}
            await ps.SystemSettingsRepository(s).compare_and_set(**_SK, document=doc)
            await s.commit()
        svc = bc(rf)
        assert svc is not None and (tmp_path / "polyweb-cache.db").exists()
        assert not (cwd / "polyweb-cache.db").exists()
        assert (await ec._resolve_sweep_policy(rf, _OK)).max_entries == 1234
        await svc.aclose()
    finally:
        await em.dispose(), await ee.dispose(), await rf.close()


async def test_run_cached_search_fetch_usability_and_cache_modes(tmp_path: Path) -> None:
    repo = await _open_repo(tmp_path / "exec.db")
    _, pid, _ = await _seed(repo)
    ctx, attr = _ctx(pid)
    c1, c2 = _cand(pid, "exa"), _cand(pid, "fc")
    host = _FakeHost([c1, c2])
    svc = ec.build_execution_cache(repo, settings=_OK, sweep_interval_seconds=0.0)
    assert isinstance(host, ec.ExecutionCacheHost) and svc is not None
    sc, fc = [], []
    us = ct.UsageEvent(provider="exa", operation=_UO.SEARCH, units=Decimal("0.01"), observed_at=_T0)
    uf = ct.UsageEvent(provider="fc", operation=_UO.FETCH, units=Decimal("0.02"), observed_at=_T0)
    rs_ = [ct.SearchResult(title="D", url=_U1, snippet="G")]
    sr = ct.SearchResponse(query="q", results=rs_, provider="exa", usage=us)
    doc = ct.FetchedDocument(url=_U1, title="G", content="Cached body.", fetched_at=_T0)
    fr_ = ct.FetchResponse(provider="fc", document=doc, usage=uf)
    bkw = dict(attribution=attr, context=ctx, cache_policy=_POL, now=_T0)
    gs = partial(ec.run_cached_search, host, upstream=partial(_up, sc, sr), **bkw)
    gf = partial(ec.run_cached_fetch, host, upstream=partial(_up, fc, fr_), **bkw)
    try:
        r1 = await gs(svc, _RQ(query="Python Caching?"))
        r2 = await gs(svc, _RQ(query="python caching"))
        qf = _RQ(query="fanout q", fanout=True)
        rf1, rf2 = await gs(svc, qf), await gs(svc, qf)
        d1, d2 = await gf(svc, _FQ(url=_U1)), await gf(svc, _FQ(url=_U1))
        assert len(sc) == 2 and sc[0] is not None and not r1.cache.cached and r2.cache.cached
        assert r2.cache.tier is _HT.EXACT and not rf1.cache.cached and rf2.cache.cached
        assert len(fc) == 1 and fc[0] and not d1.cache.cached and d2.cache.tier is _HT.URL
        for _ in range(2):
            ls = await gs(svc, _RQ(query="live", cache_mode=_CM.LIVE))
            lf = await gf(svc, _FQ(url=_U1, cache_mode=_CM.LIVE))
            assert ls.cache.tier is _HT.BYPASS and lf.cache.tier is _HT.BYPASS
        assert sc[-2:] == [None, None] and fc[-2:] == [None, None]
        assert (await gs(None, _RQ(query="auto"))).provider == "exa"
        assert (await gf(None, _FQ(url=_U1))).provider == "fc"
        ds = await gs(svc, _RQ(query="dis"), cache_policy=_DIS)
        assert ds.cache.tier is _HT.BYPASS and ds.cache.bypass_reason == "cache_disabled"
        ns, nf = len(sc), len(fc)
        qc, fq = _RQ(query="cold", cache_mode=_CM.CACHED), _FQ(url=_U2, cache_mode=_CM.CACHED)
        m1 = ((svc, _POL, "cache_miss"), (svc, _DIS, "cache_disabled"))
        m2 = ((None, _POL, "cache_unavailable"), (None, _DIS, "cache_disabled"))
        for tgt, pol, reason in (*m1, *m2):
            for coro in (gs(tgt, qc, cache_policy=pol), gf(tgt, fq, cache_policy=pol)):
                with pytest.raises(cr.CacheOnlyMissError) as err:
                    await coro
                assert err.value.reason == reason
        host.res = {c1.binding.id: False, c2.binding.id: False}
        for coro in (gs(svc, _RQ(query="python caching")), gf(svc, _FQ(url=_U1)), gs(None, qc)):
            with pytest.raises(_EBM):
                await coro
        host.p_err = ef.ExecutionNotPermitted("revoked")
        with pytest.raises(ef.ExecutionNotPermitted):
            await gs(svc, _RQ(query="python caching", cache_mode=_CM.CACHED))
        assert (len(sc), len(fc)) == (ns, nf)
        await svc.aclose()
        with sqlite3.connect(tmp_path / "exec.db") as conn:
            q_cnt = "SELECT COUNT(*) FROM usage_events WHERE unit_kind='FREE' AND units='0'"
            assert conn.execute(q_cnt).fetchone()[0] == 3
    finally:
        await host.cache.aclose(), await repo.close()
