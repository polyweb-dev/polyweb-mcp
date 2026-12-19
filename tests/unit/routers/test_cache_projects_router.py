"""Unit tests for account-scoped and project-scoped cache HTTP routes."""

from __future__ import annotations

import json
from collections.abc import Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import cast
from uuid import UUID, uuid4

import httpx
from fastapi import FastAPI, Request
from pytest import MonkeyPatch, mark

from polyweb.models import cache, projects, settings, users
from polyweb.persistence.cache import protocols as cp
from polyweb.persistence.storage import SQLiteRepository
from polyweb.routers import api, cache_projects
from polyweb.services import authorization, cache_runtime, cache_service, cache_telemetry
from polyweb.services import cache_admin as sa
from polyweb.services import control_access as ctl
from polyweb.services import control_errors as ce
from polyweb.services import settings as ss

cm, pm, sm, cpr = cache, projects, settings, cache_projects
_NOW, _NS, _VT = datetime.now(UTC), SimpleNamespace, cm.CacheVolatilityTier
_AA, _AB, _PID_A, _PID_B, _PID_X = uuid4(), uuid4(), uuid4(), uuid4(), uuid4()
_SC_A, _SC_B = f"project:{_AA}:{_PID_A}", f"project:{_AB}:{_PID_B}"
_SC_AC, _AC = f"account:{pm.DEFAULT_INSTALLATION_ACCOUNT_ID}", "/api/v1/account/cache"
_PT, _PB = "/api/v1/projects/{project_id}/cache", f"/api/v1/projects/{_PID_A}/cache"
_PX, _PW = f"/api/v1/projects/{_PID_X}/cache", pm.PermissionAction.SETTINGS_WRITE
_UP, _AD = users.UserPrincipal, pm.AuthorizationDecision
_SYS = _UP(id=uuid4(), email="s@x", session_id=uuid4(), is_active=True, is_verified=True)
_PA, _MEM, _OUT = (_SYS.model_copy(update={"id": uuid4(), "email": e}) for e in ("p", "m", "o"))
_DEC = _AD(allowed=False, required_permission=_PW, scope_type=pm.ScopeType.PROJECT)
_DEN, _BK = authorization.AuthorizationDenied(_DEC), cm.CacheBackendKind.QDRANT
_POL = cm.EffectiveCachePolicy(backend=_BK, cache_scope=cm.CacheScope.PROJECT, max_entries=12_345)
_DOC = sm.SystemSettingsDocument(revision=2, cache=sm.SystemCacheDefaults(backend=_BK))
_CLN = cm.CacheCleanupResult(expired_removed=3, evicted_removed=1, freed_bytes=256, ran_at=_NOW)
_PS = (("DELETE", ""), ("POST", "/cleanup"), ("GET", "/metrics"), ("GET", "/entries"))
_PE = (("PATCH", "/entries/{entry_id}", {"pinned": True}), ("DELETE", "/entries/{entry_id}", None))
_S1 = (("DELETE", _AC, None), *((m, f"{_PT}{s}", None) for m, s in _PS))
_SPECS = (*_S1, *((m, f"{_PT}{s}", b) for m, s, b in _PE))
_ROUTES = tuple((m, p.format(project_id=_PID_A, entry_id="e-1"), b) for m, p, b in _SPECS)


class _Repo(SQLiteRepository):
    def __init__(self) -> None:
        self.sql: list[str] = []

    @asynccontextmanager
    async def session(self):
        yield _NS(execute=lambda s: _ret(self.sql.append(str(s))))


async def _ret[T](v: T) -> T:
    return v


async def _raise(exc: Exception) -> object:
    raise exc


def _row(eid, sc=_SC_A, kd="search", lbl="q", cat=_VT.SEMI_STATIC, pin=False, exp=False, nb=128):
    t0, te = _NOW - timedelta(minutes=2), _NOW + timedelta(hours=-1 if exp else 1)
    a = {"entry_id": eid, "kind": kd, "scope": sc, "label": lbl, "category": cat, "pinned": pin}
    b = {"provider": "exa" if kd == "search" else "fc", "hit_count": 2, "payload_bytes": nb}
    t = {"created_at": t0, "expires_at": te, "last_accessed_at": t0, "age_seconds": 120}
    return cm.CacheEntrySummary.model_validate(a | b | t)


class _Store:
    record_events_batch = lookup_semantic = aclose = staticmethod(lambda *_a, **_k: _ret(None))
    schedule_index = staticmethod(lambda *_a, **_k: None)

    def __init__(self, entries: Sequence[cm.CacheEntrySummary] = (), cap=200, skip=()) -> None:
        self.rows = {self._k(e.scope, e.kind, e.entry_id): e for e in entries}
        self.ev, self.cap, self.sem_fail, self.skip = list[str](), int(cap), False, set[str](skip)
        self.m, self.c, self.i, self.s, self.qf = [], [], [], [], []

    def _k(self, sc: object, kd: object, key: str) -> tuple[str, str, str]:
        return (str(sc or ""), "exact" if kd in ("exact", "search") else "document", key)

    async def flush(self) -> None:
        self.ev.append("flush")

    def schedule_invalidate(self, keys: Sequence[str], policy: object = None) -> None:
        if self.sem_fail:
            raise RuntimeError("qdrant down")
        self.s.append((tuple(keys), policy))

    async def get_metrics_snapshot(self, **kw: object) -> cm.CacheMetricsSnapshot:
        self.ev.append("snapshot") or self.m.append(dict(kw))
        return cm.CacheMetricsSnapshot(total_lookups=8, total_hits=6, generated_at=_NOW)

    async def cleanup_expired_and_enforce_limits(self, **kw: object) -> cm.CacheCleanupResult:
        self.ev.append("cleanup") or self.c.append(dict(kw))
        return _CLN

    async def invalidate_scope(self, *, scope: str, include_pinned: bool = False):
        self.ev.append("invalidate") or self.i.append((scope, include_pinned))
        ip = include_pinned
        rm = [k for k, r in self.rows.items() if r.scope == scope and (ip or not r.pinned)]
        ex = [self.rows.pop(k).entry_id for k in rm if k[1] == "exact"]
        return len(ex), sum(self.rows.pop(k) is not None for k in rm if k[1] != "exact"), ex

    async def list_entries(self, **kw: object) -> tuple[list[cm.CacheEntrySummary], int]:
        self.ev.append("list") or self.qf.append(kw.get("query_filter"))
        sc, kd = kw.get("scope"), str(kw.get("kind", "all"))
        po, ie = bool(kw.get("pinned_only")), bool(kw.get("include_expired"))
        ts = cast(datetime | None, kw.get("now")) or _NOW
        lim, off = cast(int, kw.get("limit", 50)), cast(int, kw.get("offset", 0))
        w = None if kd == "all" else self._k("", kd, "")[1]
        cur = [r for (s, k, _), r in self.rows.items() if sc in (None, s) and w in (None, k)]
        cur = [r for r in cur if (not po or r.pinned) and (ie or r.expires_at > ts)]
        return cur[off : off + min(lim, self.cap)], len(cur)

    async def set_entry_pinned(self, *, scope, kind, cache_key: str, pinned: bool) -> bool:
        if (row := self.rows.get(k := self._k(scope, kind, cache_key))) is None:
            return False
        self.rows[k] = row.model_copy(update={"pinned": pinned})
        return True

    async def delete_entry(self, *, scope, kind, cache_key: str) -> bool:
        k = self._k(scope, kind, cache_key)
        return cache_key not in self.skip and self.rows.pop(k, None) is not None


def _svc(st: _Store, *, via_store: bool = False) -> cache_service.CacheService:
    ed, tel = cast(cp.ExactDocumentCacheStore, st), cast(cache_telemetry.CacheTelemetryBatcher, st)
    sem, m = cast(cache_runtime.SemanticEngineHook, st), None if via_store else st
    return cache_service.CacheService(ed, telemetry=tel, maintenance=m, semantic=sem)


def _app(actor: object = _PA, repo: object = None, svc: object = None) -> FastAPI:
    app = FastAPI()
    app.state.repository, app.state.cache = repo, svc

    @app.middleware("http")
    async def _mw(req: Request, nxt):
        if actor is not None:
            req.state.user = actor
        return await nxt(req)

    cpr.register_project_cache_routes(app)
    return app


def _cli(app: FastAPI) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


def _stub_auth(mp: MonkeyPatch) -> list[UUID]:
    accts: list[UUID] = []

    async def _req(_s, _az, a: users.UserPrincipal, pid: UUID, act: pm.PermissionAction):
        if pid != _PID_A or a is _OUT:
            raise ce.ResourceNotFound("project is not available")
        if a is _MEM and act is _PW:
            raise _DEN
        hp, ps, pc = authorization.human_principal(a), frozenset({act}), pm.ProjectContext
        return pc(account_id=_AA, project_id=pid, principal=hp, effective_permissions=ps)

    async def _pol(_s, _c, *, account_id: UUID):
        return accts.append(account_id) or _POL

    mp.setattr(ctl, "require_project_permission", _req)
    mp.setattr(cpr, "project_cache_policy_in_session", _pol)
    mp.setattr(sa, "require_system_write", lambda _, a: _ret(0) if a is _SYS else _raise(_DEN))
    mp.setattr(ss, "SettingsService", lambda _: _NS(get_system_settings=lambda _: _ret(_DOC)))
    return accts


@mark.asyncio
async def test_openapi_mount_and_rbac_boundaries(monkeypatch: MonkeyPatch) -> None:
    schema = api.create_app([]).openapi()
    paths, dumped = schema["paths"], json.dumps(schema).lower()
    ops = [s["operationId"] for p in paths.values() for s in p.values() if isinstance(s, dict)]
    assert len(ops) == len(set(ops)) and "crd" not in dumped and "normalized_credit" not in dumped
    assert all("security" not in paths[p][m.lower()] for m, p, _ in _SPECS)
    async with _cli(_app(actor=None, repo=_Repo())) as cli:
        for m, u, b in _ROUTES:
            r = await cli.request(m, u, json=b)
            assert r.status_code == 401 and r.headers["www-authenticate"] == "Bearer"
    _stub_auth(monkeypatch)
    svc, m403 = _svc(_Store([_row("e-1")])), (*_ROUTES[:3], *_ROUTES[5:])
    for actor, checks in (
        (_OUT, [(m, u, b, 404) for m, u, b in _ROUTES[1:]]),
        (_PA, [("GET", f"{_PX}/metrics", None, 404), ("DELETE", _AC, None, 403)]),
        (_MEM, [(*r, 200) for r in _ROUTES[3:5]] + [(*r, 403) for r in m403]),
    ):
        async with _cli(_app(actor=actor, repo=_Repo(), svc=svc)) as cli:
            for m, u, b, code in checks:
                assert (await cli.request(m, u, json=b)).status_code == code


@mark.asyncio
async def test_metrics_cleanup_entries_and_cross_tenant_isolation(monkeypatch: MonkeyPatch) -> None:
    accts, dyn, evg = _stub_auth(monkeypatch), _VT.DYNAMIC, _VT.EVERGREEN
    r = [_row("e1", cat=dyn), _row("e2", cat=evg, pin=True), _row("e3", cat=dyn)]
    st, repo = _Store([*r, _row("eb", _SC_B, cat=dyn), _row("ea", _SC_AC, cat=dyn)], 1), _Repo()
    async with _cli(_app(actor=_PA, repo=repo, svc=_svc(st))) as cli:
        rm = await cli.get(f"{_PB}/metrics")
        assert st.ev == ["flush", "snapshot"] and st.m[-1]["scope"] == _SC_A
        assert st.m[-1]["bucket_seconds"] == 3_600 and rm.json()["max_entries"] == 12_345
        assert rm.json()["active_scope"] == "project"
        assert (await cli.get(f"{_PB}/metrics", params={"window_hours": 168})).status_code == 200
        assert st.m[-1]["bucket_seconds"] == 86_400
        for win, exp_sec, exp_bkt in (("90d", 7_776_000, 86_400), ("all", None, 86_400)):
            rw = await cli.get(f"{_PB}/metrics", params={"window": win})
            assert rw.status_code == 200 and rw.json()["window"] == win
            assert (st.m[-1]["window_seconds"], st.m[-1]["bucket_seconds"]) == (exp_sec, exp_bkt)
        assert (await cli.get(f"{_PB}/metrics", params={"window": "bad"})).status_code == 422
        assert (await cli.get(f"{_PB}/metrics", params={"window_hours": 0})).status_code == 422
        rc = await cli.post(f"{_PB}/cleanup")
        assert st.ev[-2:] == ["flush", "cleanup"] and st.c[-1]["scope"] == _SC_A
        assert rc.status_code == 200 and rc.json()["expired_removed"] == 3
        re1 = await cli.get(f"{_PB}/entries", params={"kind": "search", "pinned_only": "true"})
        assert st.ev[-2:] == ["flush", "list"] and st.qf[-1] is None
        assert [i["entry_id"] for i in re1.json()["items"]] == ["e2"]
        p2 = {"category": "dynamic", "limit": 1, "offset": 1, "query_filter": "py"}
        re2 = (await cli.get(f"{_PB}/entries", params=p2)).json()
        assert (re2["total"], [i["entry_id"] for i in re2["items"]], st.qf[-1]) == (2, ["e3"], "py")
        st.rows.clear()
        p3 = {"category": "dynamic", "offset": (1 << 63) - 1}
        assert (await cli.get(f"{_PB}/entries", params=p3)).json() == {"items": [], "total": 0}
    assert accts == [_AA] * 5 and repo.sql == ["BEGIN"] * 5


@mark.asyncio
async def test_purge_pin_delete_errors_and_state_fallbacks(monkeypatch: MonkeyPatch) -> None:
    _stub_auth(monkeypatch)
    d, e, u1, u2 = _VT.DYNAMIC, _VT.EVERGREEN, "https://docs.python.org/3/Lib", "https://ex.test/x"
    r1 = [_row("ac1", _SC_AC), _row("acp", _SC_AC, pin=True), _row("bk", _SC_B, cat=d)]
    r2 = [_row("pe", cat=d, exp=True, nb=100), _row("pl", cat=d, nb=200)]
    r3 = [_row("pp", cat=d, pin=True, nb=50), _row("pv", cat=e, nb=75), _row("pr", cat=e)]
    r4 = [_row("d1", kd="fetch", lbl=u1, nb=300), _row("d2", kd="fetch", lbl=u2, nb=90)]
    svc = _svc(st := _Store([*r1, *r2, *r3, *r4], skip=("pr",)))
    async with _cli(_app(actor=_SYS, repo=_Repo(), svc=svc)) as scli:
        for fail, prm in ((True, None), (False, {"include_pinned": "true"})):
            st.sem_fail = fail
            assert (await scli.delete(_AC, params=prm)).json()["purged_removed"] == 1
        assert st.i == [(_SC_AC, False), (_SC_AC, True)] and st.s[-1][0] == ("acp",)
    app, ep = _app(actor=_PA, repo=_Repo(), svc=svc), f"{_PB}/entries"
    async with _cli(app) as cli:
        for prm, exp in (
            ({"tier": "search", "url_prefix": "https://a.test/"}, (0, 0)),
            ({"url_prefix": "HTTPS://DOCS.PYTHON.ORG/3/lib"}, (0, 0)),
            ({"url_prefix": "HTTPS://DOCS.PYTHON.ORG/3/Lib"}, (1, 300)),
            ({"expired_only": "true"}, (1, 100)),
            ({"category": "dynamic", "tier": "semantic"}, (1, 200)),
            ({"category": "dynamic", "include_pinned": "true"}, (1, 50)),
            ({"category": "evergreen"}, (1, 75)),
            ({"tier": "fetch"}, (1, 90)),
            ({"tier": "fetch"}, (0, 0)),
        ):
            b = (await cli.delete(_PB, params=prm)).json()
            assert (b["purged_removed"], b["freed_bytes"]) == exp
        svc.set_semantic_engine(None)
        assert (await cli.delete(_PB)).json()["purged_removed"] == 1
        assert (_SC_B, "exact", "bk") in st.rows
        r5 = [_row("ex1"), _row("f1", kd="fetch"), _row("f2", kd="fetch")]
        st2 = _Store([*r5, _row("o1", _SC_B), _row("s1", _SC_AC)])
        app.state.cache = _svc(st2, via_store=True)
        for bad, prm in (("o1", None), ("s1", None), ("miss", None), ("miss", {"kind": "fetch"})):
            rp = await cli.patch(f"{ep}/{bad}", params=prm, json={"pinned": True})
            rd = await cli.delete(f"{ep}/{bad}", params=prm)
            assert (rp.status_code, rd.status_code) == (404, 404)
        assert not st2.rows[(_SC_B, "exact", "o1")].pinned and (_SC_AC, "exact", "s1") in st2.rows
        pc = (("ex1", None, True), ("f1", None, True), ("f1", {"kind": "fetch"}, False))
        for eid, prm, val in pc:
            r = await cli.patch(f"{ep}/{eid}", params=prm, json={"pinned": val})
            assert r.status_code == 200 and r.json() == {"entry_id": eid, "pinned": val}
        for eid, prm in (("ex1", None), ("f1", None), ("f2", {"kind": "fetch"})):
            assert (await cli.delete(f"{ep}/{eid}", params=prm)).json()["deleted"] is True
        assert st2.s == [(("ex1",), _POL)]
        n_ev, bad_u = len(st2.ev), f"{_PB}?url_prefix=ftp://10.0.0.9/a?token=sk-sec"
        b4 = (("PATCH", f"{ep}/%20%20", {"pinned": True}), ("DELETE", f"{ep}/%20%20", None))
        bq = ({"offset": 1 << 63}, {"query_filter": "sk-sec\x00x"}, {"query_filter": "%" * 2048})
        for m, url, body, prm in (
            *((*x, None) for x in (*b4, ("DELETE", bad_u, None))),
            *(("GET", ep, None, q) for q in (*bq, {"query_filter": "sk-sec" + "a" * 4089})),
        ):
            r422 = await cli.request(m, url, params=prm, json=body)
            assert r422.status_code == 422 and "sk-sec" not in r422.text
        assert len(st2.ev) == n_ev
        raw = b'{"pinned":"true","qdrant_api_key":"sk-9"}'
        rb = await cli.patch(f"{ep}/f1", content=raw, headers={"content-type": "application/json"})
        assert rb.status_code == 422 and "sk-9" not in rb.text
        assert all(set(i) == {"loc", "msg", "type"} for i in rb.json()["detail"])
        bare = cache_service.CacheService(cast(cp.ExactDocumentCacheStore, object()))
        c1 = ((_Repo(), bare, "DELETE", _PB), (_Repo(), bare, "GET", ep))
        c2 = ((_Repo(), None, "GET", f"{_PB}/metrics"), (None, bare, "GET", ep))
        for rv, cv, m, url in (*c1, *c2):
            app.state.repository, app.state.cache = rv, cv
            assert (await cli.request(m, url)).status_code == 503
        app.state.repository, err = _Repo(), ce.ControlStorageUnavailable("locked")
        monkeypatch.setattr(ctl, "run_control_read", lambda *_a, **_k: _raise(err))
        assert "locked" in (await cli.get(ep)).text
