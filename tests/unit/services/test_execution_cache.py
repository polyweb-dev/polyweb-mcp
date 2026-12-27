"""Behavioral tests for execution boundary cache policy, usability gate, and cache seam."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from decimal import Decimal
from functools import partial
from pathlib import Path
from typing import cast
from uuid import UUID, uuid4

import pytest
from pydantic import AnyHttpUrl, SecretStr, TypeAdapter
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlalchemy.ext.asyncio import create_async_engine as _cae

from polyweb.configuration import config, provider_config
from polyweb.models import (
    cache,
    contracts,
    execution_failures,
    projects,
    provider_options,
    settings,
)
from polyweb.models.credentials import CredentialOperation as _CO
from polyweb.persistence import api_keys, bindings, fast_reads, scoped, sqlite_fast, storage, users
from polyweb.persistence import projects as pp
from polyweb.persistence import settings as ps
from polyweb.services import (
    cache_runtime,
    cache_semantic,
    execution_cache,
    execution_legs,
    execution_scope,
)
from polyweb.services.credentials import ResolvedCredential
from tests.fixtures.a2_execution import RecordingAdapter

cm, ct, ef, pm, ms = cache, contracts, execution_failures, projects, settings
cr, ec, el, es = cache_runtime, execution_cache, execution_legs, execution_scope
_T0, _U = datetime(2026, 12, 12, 12, 0, tzinfo=UTC), TypeAdapter(AnyHttpUrl).validate_python
_ACC, _PA_S = pm.DEFAULT_INSTALLATION_ACCOUNT_ID, pm.PermissionAction.SEARCH_EXECUTE
_U1, _U2 = _U("https://docs.example.com/guide"), _U("https://docs.example.com/cold")
_POL = cm.EffectiveCachePolicy(cache_scope=cm.CacheScope.PROJECT)
_OK, _DIS = config.Settings(cache_db=None), _POL.model_copy(update={"cache_enabled": False})
_EBM, _NS = ef.ExecutionBindingMissing, ms.SETTINGS_NAMESPACE
_RQ, _FQ, _RP = ct.SearchRequest, ct.FetchRequest, ct.RoutingPreference
_RM, _UO, _CM, _HT = ct.RoutingMode, ct.UsageOperation, cm.CacheMode, cm.CacheHitTier
_HS, _OPS, _SC = ct.HealthStatus, frozenset({_CO.SEARCH, _CO.FETCH}), frozenset({"search.execute"})
_SK = {"namespace": _NS, "schema_version": ms.SETTINGS_SCHEMA_VERSION, "expected_revision": 0}


class _FakeHost:
    account_id = _ACC

    def __init__(self, cands, *, res=None, allow=None, blk=None, pe=None, ae=None):
        self.cands, self.res, self.allow, self.blk = tuple(cands), res or {}, allow or {}, blk or {}
        self.p_err, self.a_err, self.cache = pe, ae, el.CredentialAdapterCache()

    async def plan_execution(self, _req, _op, ctx: pm.ProjectContext, **_: bool):
        if self.p_err:
            raise self.p_err
        return el.ExecutionPlan(ct.RoutingConfigResponse(), ctx, 4, self.cands)

    async def resolve_candidate_leg(self, ctx, c: el._Candidate, _op, *, project_max_concurrency=0):
        if not c.pool_active or not self.res.get(c.binding.id, True):
            return None
        key = (c.provider, c.credential_id, 1, 0, "d")
        lease = await self.cache.lease(key, partial(RecordingAdapter, c.provider))
        cred = ResolvedCredential(c.credential_id, c.provider, 1, _OPS, SecretStr("k"))
        return el._Leg(c.binding, cred, None, None, c.config, lease, ctx, project_max_concurrency)

    def leg_allows(self, leg: el._Leg, _req, _op) -> bool:
        if self.a_err:
            raise self.a_err
        return leg.config.allows(_op) and self.allow.get(leg.provider, True)

    async def candidate_blocked(self, leg: el._Leg, h: ct.ProviderHealth | None) -> bool:
        return (h is not None and h.status is _HS.UNAVAILABLE) or self.blk.get(leg.provider, False)

    @staticmethod
    async def up(log: list[object], resp, plan):
        return log.append(plan) or resp


def _boom(exc: Exception):
    return lambda *_, **__: (_ for _ in ()).throw(exc)


def _spy(fn, box: list[int], idx: int):
    return lambda *a, **k: (box.__setitem__(idx, box[idx] + 1), fn(*a, **k))[1]


def _ctx(pid: UUID | None = None):
    perms = frozenset({_PA_S, pm.PermissionAction.FETCH_EXECUTE})
    pr = pm.HumanPrincipal(user_id=uuid4(), session_id=uuid4())
    kw = dict(account_id=_ACC, project_id=pid or uuid4(), principal=pr, effective_permissions=perms)
    return (c := pm.ProjectContext(**kw)), es.execution_attribution(c)


def _cand(pid: UUID, prov: str, st: ct.HealthStatus | None = None) -> el._Candidate:
    bid, cid, sc = uuid4(), uuid4(), pm.CredentialOwnerScope.PROJECT
    b = bindings.StoredBinding(bid, pid, cid, sc, prov, _OPS, 1, {}, uuid4(), _T0, _T0, 1)
    h = ct.ProviderHealth(provider=prov, status=st, checked_at=_T0) if st is not None else None
    return el._Candidate(b, prov, cid, 1, provider_config.ProviderConfig(), h)


async def _open_repo(db: Path, *, fast: bool = True) -> storage.SQLiteRepository:
    eng = _cae(f"sqlite+aiosqlite:///{db}")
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
        kkw = kw | dict(scopes=_SC, created_by=u.id, expires_at=None)
        key = await api_keys.ProjectApiKeyRepository(s).create(**kkw)
        if v4:
            sd = {"execution": {"cache_ttl_seconds": 420}}
            ov = {"execution": {"cache_scope": "project", "cache_ttl_seconds": 150}}
            await ps.SystemSettingsRepository(s).compare_and_set(**_SK, document=sd)
            okw = _SK | {"project_id": proj.id, "overrides": ov}
            await ps.ProjectSettingsRepository(s).compare_and_set(**okw)
        await s.commit()
    return u.id, proj.id, key.id


async def test_execution_scope_cache_policy_and_fail_closed(tmp_path: Path, monkeypatch) -> None:
    rf, rs = await _open_repo(db := tmp_path / "scope.db"), await _open_repo(db, fast=False)
    try:
        uid, pid, kid = await _seed(rf, v4=True)
        h_pr = pm.HumanPrincipal(user_id=uid, session_id=uuid4())
        k_pr = pm.ProjectApiKeyPrincipal(api_key_id=kid, project_id=pid, scopes=_SC)
        res = es.resolve_execution_boundary
        ut, uc = es.UNRESOLVED_TRACE_POLICY, es.UNRESOLVED_CACHE_POLICY
        for repo, pr in ((r, p) for r in (rf, rs) for p in (h_pr, k_pr)):
            p = (await res(repo, pr, project_id=pid, action=_PA_S)).cache_policy
            assert p.cache_enabled and p.cache_ttl_seconds == 150 and p.cache_scope == "project"
        ctx, _ = _ctx(pid)
        assert es.ExecutionBoundary(ctx, pm.ProjectTracePolicy()).cache_policy == uc
        act, fb, bad = pm.ProjectStatus.ACTIVE, fast_reads.FastBoundaryRead, ps.StoredSettings
        s1, s2 = fb(ctx, act, None, None, None, True), fb(ctx, act, None, bad(_NS, 99, {}, 1), None)
        assert es._cache_policy_from_boundary(s1) == es._cache_policy_from_boundary(s2) == uc
        cnt, r0, g0 = [0, 0], scoped.ScopedProjectSettings.read, ps.SystemSettingsRepository.get
        with monkeypatch.context() as mp:
            mp.setattr(scoped.ScopedProjectSettings, "read", _spy(r0, cnt, 0))
            mp.setattr(ps.SystemSettingsRepository, "get", _spy(g0, cnt, 1))
            await res(rs, h_pr, project_id=pid, action=_PA_S)
        assert cnt == [2, 2] and not uc.cache_enabled
        async with rs.session() as s:
            for obj, attr, exc, et, ec_ in (
                (es, "project_trace_policy_from_stored", ValueError("t"), True, False),
                (es, "project_cache_policy_from_stored", ValueError("c"), False, True),
                (ps.SystemSettingsRepository, "get", RuntimeError("db"), True, True),
            ):
                with monkeypatch.context() as mp:
                    mp.setattr(obj, attr, _boom(exc))
                    tp, cp = await es._policies_in_session(s, ctx)
                assert ((tp == ut) is et) and ((cp == uc) is ec_)
    finally:
        await rs.close(), await rf.close()


async def test_pre_admission_usability_verification_and_errors() -> None:
    ctx, _ = _ctx()
    pid, rq, np = ctx.project_id, partial(_RQ, query="q"), el.normalize_plan_request
    c1, c2, c3 = _cand(pid, "exa"), _cand(pid, "brave"), _cand(pid, "tavily")
    cu, ch, q = _cand(pid, "exa", _HS.UNAVAILABLE), _cand(pid, "tavily", _HS.HEALTHY), rq()
    req_f, is_f = np(rq(fanout=True))
    assert is_f and req_f.routing.mode is _RM.FANOUT and not np(q)[1] and not np(_FQ(url=_U1))[1]
    mkp = partial(el.ExecutionPlan, ct.RoutingConfigResponse(), ctx, 4)
    vf = el.verify_pre_admission_usability
    s0 = partial(vf, operation=_UO.SEARCH, is_fanout=False)
    h1 = _FakeHost([c1, c2, c3], res={c1.binding.id: False}, allow={"brave": False})
    h2, hq = _FakeHost([c3, c1, _cand(pid, "exa")]), _FakeHost([c1, c3], blk={"exa": True})
    p0, p1, p2, pb = mkp(()), mkp((c1,)), mkp(h2.cands), mkp((c2,))
    assert await s0(h1, mkp((c1, c2, c3)), q) == "auto:brave,exa,tavily"
    assert await s0(hq, mkp((c1, c3)), q) == "auto:exa,tavily"
    c_off = el._Candidate(
        c1.binding, "exa", c1.credential_id, 1, provider_config.ProviderConfig(enable_mask=0), None
    )
    assert await s0(h2, mkp((c_off, c3)), q) == "auto:tavily"
    assert await vf(h2, p2, req_f, _UO.SEARCH, is_fanout=True) == "fanout:exa,tavily"
    assert await vf(h2, mkp((cu, ch)), req_f, _UO.SEARCH, is_fanout=True) == "fanout:tavily"
    assert await s0(h2, p2, rq(routing=_RP(binding_id=c3.binding.id))) == "tavily"
    r_req1 = rq(routing=_RP(mode=_RM.REQUIRE, providers=["tavily"]))
    r_req2 = rq(routing=_RP(mode=_RM.REQUIRE, providers=["tavily", "exa"]))
    r_pref = rq(routing=_RP(mode=_RM.PREFER, providers=["exa"]))
    assert await s0(h2, p2, r_req1) == "tavily"
    assert await s0(h2, p2, r_req2) == await s0(hq, mkp((c1, c3)), r_req2) == "require:exa,tavily"
    assert await s0(h2, mkp((c_off, c3)), r_req2) == "tavily"
    assert await s0(h2, mkp((c1, c3)), r_pref) == "exa"
    assert await s0(hq, mkp((c1, c3)), r_pref) == "tavily"
    r_br = rq(routing=_RP(mode=_RM.REQUIRE, providers=["brave"]))
    r_pa = rq(routing=_RP(mode=_RM.REQUIRE, providers=["parallel"]))
    for h, pl, req, op, fan, msg in (
        (h2, p0, q, _UO.SEARCH, False, "no provider is configured"),
        (h2, p0, r_br, _UO.SEARCH, False, "brave"),
        (h2, p0, req_f, _UO.SEARCH, True, "no eligible provider"),
        (h2, p2, r_pa, _UO.SEARCH, False, "parallel"),
        (h2, p2, rq(routing=_RP(binding_id=uuid4())), _UO.SEARCH, False, "pinned"),
        (h1, p1, q, _UO.SEARCH, False, "reconnect"),
        (h1, p1, q, _UO.SEARCH, True, "no eligible provider"),
        (h1, pb, _FQ(url=_U1), _UO.FETCH, False, "no eligible provider is available for fetch"),
        (h1, pb, r_br, _UO.SEARCH, False, "no required provider is eligible: brave"),
        (h1, pb, rq(routing=_RP(binding_id=c2.binding.id)), _UO.SEARCH, False, "pinned binding"),
        (hq, p1, rq(routing=_RP(binding_id=c1.binding.id)), _UO.SEARCH, False, "pinned binding"),
        (h2, mkp((cu,)), q, _UO.SEARCH, False, "no eligible provider is available for search"),
    ):
        with pytest.raises(_EBM, match=msg):
            await vf(h, pl, req, op, is_fanout=fan)
    with pytest.raises(ef.ExecutionError, match="bad"):
        await s0(he := _FakeHost([c1], ae=ef.ExecutionError("bad")), p1, q)
    c_sc = _cand(pid, "scrapecreators")
    c_dis = el._Candidate(
        c_sc.binding,
        "scrapecreators",
        c_sc.credential_id,
        1,
        provider_config.ProviderConfig(enable_mask=0),
        None,
    )
    h_dis = _FakeHost([c_dis], allow={"scrapecreators": False})
    with pytest.raises(
        ef.ExecutionProviderDisabled,
        match="ScrapeCreators is disabled globally in System Providers",
    ):
        await s0(h_dis, mkp((c_dis,)), q)
    for h in (h1, h2, hq, he, h_dis):
        assert all(e.active == 0 for e in h.cache._entries.values())
        await h.cache.aclose()


class _VaultStub:
    async def get(self, name: str) -> str | None:
        return None

    async def set(self, name: str, value: str) -> None: ...

    async def delete(self, name: str) -> None: ...


async def test_build_execution_cache_guards_and_sibling_lifecycle(tmp_path: Path, monkeypatch):
    ((cwd := tmp_path / "cwd").mkdir(), monkeypatch.chdir(cwd))
    monkeypatch.delenv("POLYWEB_CACHE_DB", raising=False)
    em, ee = _cae("sqlite+aiosqlite:///:memory:"), _cae("sqlite+aiosqlite://")
    rf, bc = await _open_repo(tmp_path / "polyweb.db"), ec.build_execution_cache
    sib = tmp_path / "polyweb-cache.db"
    null_r = cast(ec.CacheRepository, type("_NR", (), {"database_path": None})())
    try:
        assert isinstance(rf, ec.CacheRepository) and bc(None) is None
        assert bc(rf, settings=config.Settings(cache_enabled=False)) is None
        for bad in (storage.SQLiteRepository(em), storage.SQLiteRepository(ee), null_r):
            assert bc(bad, settings=_OK) is None
        ivs = ((True, TypeError), ("x", TypeError), (-1.0, ValueError), (float("nan"), ValueError))
        for iv, err in ivs:
            with pytest.raises(err):
                bc(rf, settings=_OK, sweep_interval_seconds=cast(float, iv))
        no_sink = cast(ec.CacheRepository, type("_NS", (), {"database_path": tmp_path / "ns.db"})())
        with pytest.raises(TypeError, match="UsageBatchSink"):
            bc(no_sink, settings=_OK)
        assert not sib.exists() and not (tmp_path / "ns-cache.db").exists()
        ((bad_dir := tmp_path / "d").mkdir(), (corrupt := tmp_path / "c.db").write_bytes(b"bad"))
        for opt in (":memory:", str(bad_dir), str(corrupt)):
            assert bc(rf, settings=config.Settings(cache_enabled=True, cache_db=opt)) is None
        async with rf.session() as s:
            doc = {"cache": {"max_entries": 1234}}
            await ps.SystemSettingsRepository(s).compare_and_set(**_SK, document=doc)
            await s.commit()
        svc = bc(rf)
        assert svc is not None and sib.exists() and not (cwd / sib.name).exists()
        assert isinstance(sem := svc.semantic_engine, cache_semantic.SemanticCacheEngine)
        assert sem._secret_store is None and sem._allow_private is False
        assert sem._policy_loader is not None and (await sem._policy_loader()).max_entries == 1234
        assert (await ec._resolve_sweep_policy(rf, _OK)).max_entries == 1234
        await svc.aclose()
        assert sem._closed is True and sqlite_fast.active_fast_executor(sib) is None
        monkeypatch.setenv("POLYWEB_CACHE_DB", str(env_db := tmp_path / "env-only.db"))
        vault = _VaultStub()
        priv_cfg = config.Settings(cache_db=None, cache_allow_private_endpoints=True)
        svc_ov = bc(rf, secret_store=vault, settings=priv_cfg)
        assert svc_ov is not None and not env_db.exists()
        assert isinstance(sem_ov := svc_ov.semantic_engine, cache_semantic.SemanticCacheEngine)
        assert sem_ov._secret_store is vault and sem_ov._allow_private is True
        await svc_ov.aclose()
        assert sem_ov._closed is True
        for target in ("SemanticCacheEngine", "CacheService"):
            with monkeypatch.context() as mp:
                mp.setattr(ec, target, _boom(RuntimeError("boom")))
                with pytest.raises(RuntimeError, match="boom"):
                    bc(rf, settings=_OK)
            assert sqlite_fast.active_fast_executor(sib) is None
    finally:
        await em.dispose(), await ee.dispose(), await rf.close()


async def test_run_cached_search_fetch_usability_and_cache_modes(tmp_path: Path) -> None:
    _, pid, _ = await _seed(repo := await _open_repo(tmp_path / "exec.db"))
    (ctx, attr), host = _ctx(pid), _FakeHost([c1 := _cand(pid, "exa"), c2 := _cand(pid, "fc")])
    svc = ec.build_execution_cache(repo, settings=_OK, sweep_interval_seconds=0.0)
    assert isinstance(host, ec.ExecutionCacheHost) and svc is not None
    sc, fc, ue = [], [], partial(ct.UsageEvent, units=Decimal("0.01"), observed_at=_T0)
    us, uf = ue(provider="exa", operation=_UO.SEARCH), ue(provider="fc", operation=_UO.FETCH)
    rs_ = [ct.SearchResult(title="D", url=_U1, snippet="G")]
    sr = ct.SearchResponse(query="q", results=rs_, provider="exa", usage=us)
    doc = ct.FetchedDocument(url=_U1, title="G", content="Cached body.", fetched_at=_T0)
    fr_ = ct.FetchResponse(provider="fc", document=doc, usage=uf)
    bkw = dict(attribution=attr, context=ctx, cache_policy=_POL, now=_T0)
    gs = partial(ec.run_cached_search, host, upstream=partial(_FakeHost.up, sc, sr), **bkw)
    gf = partial(ec.run_cached_fetch, host, upstream=partial(_FakeHost.up, fc, fr_), **bkw)
    try:
        r1, r2 = await gs(svc, _RQ(query="Py?")), await gs(svc, _RQ(query="py"))
        rf1, rf2 = await gs(svc, qf := _RQ(query="fq", fanout=True)), await gs(svc, qf)
        d1, d2 = await gf(svc, f1 := _FQ(url=_U1)), await gf(svc, f1)
        assert [x.cache.cached for x in (r1, r2, rf1, rf2, d1, d2)] == [0, 1, 0, 1, 0, 1]
        assert (len(sc), len(fc), r2.cache.tier, d2.cache.tier) == (2, 1, _HT.EXACT, _HT.URL)
        with pytest.raises(ef.ExecutionRequestInvalid, match="exactly one URL"):
            await gf(svc, _FQ(url=_U1, url_count=2))
        lq, lf_ = _RQ(query="live", cache_mode=_CM.LIVE), _FQ(url=_U1, cache_mode=_CM.LIVE)
        for _ in (0, 1):
            assert (await gs(svc, lq)).cache.tier is (await gf(svc, lf_)).cache.tier is _HT.BYPASS
        assert sc[-2:] == [None, None] and fc[-2:] == [None, None] and sc[0] and fc[0]
        assert (await gs(None, _RQ(query="a"))).provider == "exa"
        assert (await gf(None, f1)).provider == "fc"
        ds = await gs(svc, _RQ(query="dis"), cache_policy=_DIS)
        assert ds.cache.tier is _HT.BYPASS and ds.cache.bypass_reason == "cache_disabled"
        qc, fq = _RQ(query="cold", cache_mode=_CM.CACHED), _FQ(url=_U2, cache_mode=_CM.CACHED)
        m1 = ((svc, _POL, "cache_miss"), (svc, _DIS, "cache_disabled"))
        m2 = ((None, _POL, "cache_unavailable"), (None, _DIS, "cache_disabled"))
        for tgt, pol, reason in (*m1, *m2):
            for coro in (gs(tgt, qc, cache_policy=pol), gf(tgt, fq, cache_policy=pol)):
                with pytest.raises(cr.CacheOnlyMissError) as err:
                    await coro
                assert err.value.reason == reason
        host.res = {c1.binding.id: False, c2.binding.id: False}
        for coro in (gs(svc, _RQ(query="py")), gf(svc, f1), gs(None, qc)):
            with pytest.raises(_EBM):
                await coro
        host.p_err = ef.ExecutionNotPermitted("revoked")
        with pytest.raises(ef.ExecutionNotPermitted):
            await gs(svc, _RQ(query="py", cache_mode=_CM.CACHED))
        assert (len(sc), len(fc)) == (6, 4)
        await svc.aclose()
        with sqlite3.connect(tmp_path / "exec.db") as conn:
            q_cnt = "SELECT COUNT(*) FROM usage_events WHERE unit_kind='FREE' AND units='0'"
            assert conn.execute(q_cnt).fetchone()[0] == 3
    finally:
        await host.cache.aclose(), await repo.close()


async def test_auto_and_multi_require_cache_survive_ranking_shift_and_isolate_providers(
    tmp_path: Path,
) -> None:
    _, pid, _ = await _seed(repo := await _open_repo(tmp_path / "rank.db"))
    (ctx, attr), po = _ctx(pid), provider_options
    c_fc, c_exa, c_tav = _cand(pid, "firecrawl"), _cand(pid, "exa"), _cand(pid, "tavily")
    host = _FakeHost([c_fc, c_exa, c_tav])
    svc = ec.build_execution_cache(repo, settings=_OK, sweep_interval_seconds=0.0)
    assert svc is not None
    sc, fc, ue = [], [], partial(ct.UsageEvent, units=Decimal("0.01"), observed_at=_T0)
    us, uf = ue(provider="firecrawl", operation=_UO.SEARCH), ue(provider="fc", operation=_UO.FETCH)
    sr = ct.SearchResponse(
        query="q",
        results=[ct.SearchResult(title="D", url=_U1, snippet="G")],
        provider="fc",
        usage=us,
    )
    fr = ct.FetchResponse(
        provider="firecrawl",
        document=ct.FetchedDocument(url=_U1, title="G", content="Body", fetched_at=_T0),
        usage=uf,
    )
    bkw = dict(attribution=attr, context=ctx, cache_policy=_POL, now=_T0)
    gs = partial(ec.run_cached_search, host, svc, upstream=partial(_FakeHost.up, sc, sr), **bkw)
    gf = partial(ec.run_cached_fetch, host, svc, upstream=partial(_FakeHost.up, fc, fr), **bkw)
    try:
        # 1. mode="auto" warm search & fetch survive firecrawl -> exa ranking flip
        assert not (await gf(_FQ(url=_U1))).cache.cached
        assert not (await gs(_RQ(query="pathlib"))).cache.cached
        host.cands = (c_exa, c_fc, c_tav)
        assert (await gf(_FQ(url=_U1, cache_mode=_CM.CACHED))).cache.tier is _HT.URL
        assert (await gs(_RQ(query="pathlib", cache_mode=_CM.CACHED))).cache.tier is _HT.EXACT
        assert (len(sc), len(fc)) == (1, 1)
        # 2. mode="require"(["exa"]) never collides with mode="auto" or ["tavily"]
        r_exa = _RP(mode=_RM.REQUIRE, providers=["exa"])
        r_tav = _RP(mode=_RM.REQUIRE, providers=["tavily"])
        for rp in (r_exa, r_tav):
            with pytest.raises(cr.CacheOnlyMissError):
                await gs(_RQ(query="pathlib", routing=rp, cache_mode=_CM.CACHED))
        assert not (await gs(_RQ(query="pathlib", routing=r_exa))).cache.cached
        with pytest.raises(cr.CacheOnlyMissError):
            await gs(_RQ(query="pathlib", routing=r_tav, cache_mode=_CM.CACHED))
        # 3. mode="require"(["exa", "tavily"]) survives ranking flip between exa and tavily
        r_pair = _RP(mode=_RM.REQUIRE, providers=["exa", "tavily"])
        assert not (await gs(_RQ(query="pair", routing=r_pair))).cache.cached
        host.cands = (c_tav, c_exa, c_fc)
        assert (await gs(_RQ(query="pair", routing=r_pair, cache_mode=_CM.CACHED))).cache.cached
        # 4. mode="auto" + explicit provider options still bypass / isolate cleanly
        opt_exa = po.SearchProviderOptions(exa=po.ExaSearchOptions(type="deep"))
        opt_nc = po.SearchProviderOptions(brave=po.BraveSearchOptions(no_cache=True))
        with pytest.raises(cr.CacheOnlyMissError):
            await gs(_RQ(query="pathlib", provider_options=opt_exa, cache_mode=_CM.CACHED))
        nc_resp = await gs(_RQ(query="pathlib", provider_options=opt_nc))
        assert nc_resp.cache.tier is _HT.BYPASS and nc_resp.cache.bypass_reason == "caller:no_cache"
        # 5. operator access-mask or disabled pool on firecrawl invalidates auto key immediately
        c_fc_off = el._Candidate(
            c_fc.binding,
            "firecrawl",
            c_fc.credential_id,
            1,
            provider_config.ProviderConfig(enable_mask=0),
            None,
        )
        c_fc_pool_off = el._Candidate(
            c_fc.binding, "firecrawl", c_fc.credential_id, 1, c_fc.config, None, pool_active=False
        )
        for cand in (c_fc_off, c_fc_pool_off):
            host.cands = (cand, c_exa, c_tav)
            with pytest.raises(cr.CacheOnlyMissError):
                await gs(_RQ(query="pathlib", cache_mode=_CM.CACHED))
        # 6. mode="auto" with all providers UNAVAILABLE still refuses before cache lookup
        host.cands = (_cand(pid, "exa", _HS.UNAVAILABLE), _cand(pid, "firecrawl", _HS.UNAVAILABLE))
        with pytest.raises(_EBM):
            await gf(_FQ(url=_U1, cache_mode=_CM.CACHED))
    finally:
        await svc.aclose(), await host.cache.aclose(), await repo.close()
