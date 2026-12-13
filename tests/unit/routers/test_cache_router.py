"""Unit tests for the system cache HTTP router and _SecretSafeRoute."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from uuid import uuid4

import httpx
from fastapi import FastAPI, Request
from pytest import MonkeyPatch, mark

from polyweb.infrastructure.encrypted_store import EncryptedDbSecretStore
from polyweb.models import cache, cache_admin, projects, settings, users
from polyweb.persistence.cache.protocols import ExactDocumentCacheStore
from polyweb.persistence.storage import SQLiteRepository
from polyweb.routers import api
from polyweb.routers import cache as cr
from polyweb.services import (
    authorization,
    cache_admin_probes,
    cache_runtime,
    cache_service,
    cache_telemetry,
    control_errors,
)
from polyweb.services import cache_admin as sa
from polyweb.services import settings as ss

cm, ca, pm, sm = cache, cache_admin, projects, settings
_NOW, _BASE, _NS = datetime(2026, 6, 1, 12, 0, tzinfo=UTC), "/api/v1/system/cache", SimpleNamespace
_CFG, _PRB, _CLF = f"{_BASE}/config", f"{_BASE}/test-connection", f"{_BASE}/systemone/classify"
_MET, _CLN, _PUT = f"{_BASE}/metrics", f"{_BASE}/cleanup", {"expected_revision": 3, "config": {}}
_ADM = users.UserPrincipal(
    id=uuid4(), email="a@x.io", session_id=uuid4(), is_active=True, is_verified=True
)
_RO, _MEM = (_ADM.model_copy(update={"id": uuid4(), "email": e}) for e in ("r@x.io", "m@x.io"))
_PW, _SS = pm.PermissionAction.SYSTEM_SETTINGS_WRITE, pm.ScopeType.SYSTEM
_DEC = pm.AuthorizationDecision(allowed=False, required_permission=_PW, scope_type=_SS)
_DEN = authorization.AuthorizationDenied(_DEC)
_CDEF = sm.SystemCacheDefaults(
    backend=cm.CacheBackendKind.QDRANT, embedding_backend=cm.EmbeddingBackendKind.TEI
)
_DOC = sm.SystemSettingsDocument(revision=3, cache=_CDEF)
_CFG_R = ca.CacheSystemConfigResponse(
    revision=3, config=_CDEF, secrets=ca.CacheSecretSlotsStatus(qdrant_configured=True)
)
_PRB_R = ca.CacheConnectionTestResponse(
    target=ca.CacheTestTarget.VECTOR_STORE, ok=True, latency_ms=1.5, detail="ok", tested_at=_NOW
)
_CLF_K = {"category": "evergreen", "recommended_ttl_seconds": 3600, "confidence": 0.9}
_CLF_R = ca.CacheClassifyResponse.model_validate(
    {**_CLF_K, "source": "heuristic", "reason": "ok", "cacheable": True}
)
_CLN_R = cm.CacheCleanupResult(expired_removed=2, evicted_removed=1, freed_bytes=512, ran_at=_NOW)
_ROUTES = (
    ("GET", _CFG, None),
    ("PUT", _CFG, _PUT),
    ("POST", _PRB, {"target": "vector_store"}),
    ("POST", _CLF, {"query": "python docs"}),
    ("GET", _MET, None),
    ("POST", _CLN, None),
)


class _Repo(SQLiteRepository):
    def __init__(self, db_path: Path | None = None) -> None:
        self._p = db_path

    database_path = property(lambda self: self._p)


class _Vault(EncryptedDbSecretStore):
    def __init__(self) -> None:
        pass


async def _noop(*_a: object, **_k: object) -> None:
    return None


async def _raise(exc: Exception) -> object:
    raise exc


class _Store:
    record_events_batch = lookup_semantic = aclose = staticmethod(_noop)
    schedule_index = schedule_invalidate = staticmethod(lambda *_a, **_k: None)

    def __init__(self, db_path: Path | None = None) -> None:
        self.ev, self.database_path = list[str](), db_path
        self.m_calls, self.c_calls = list[dict[str, object]](), list[dict[str, object]]()

    async def flush(self) -> None:
        self.ev.append("flush")

    async def invalidate_runtime(self) -> None:
        self.ev.append("invalidate_runtime")

    async def get_metrics_snapshot(self, **kw: object) -> cm.CacheMetricsSnapshot:
        self.ev.append("snapshot")
        self.m_calls.append(dict(kw))
        return cm.CacheMetricsSnapshot(total_lookups=5, total_hits=4, generated_at=_NOW)

    async def cleanup_expired_and_enforce_limits(self, **kw: object) -> cm.CacheCleanupResult:
        self.ev.append("cleanup")
        self.c_calls.append(dict(kw))
        return _CLN_R


class _ReloadCache(cache_service.CacheService):
    async def reload_config(self, doc: sm.SystemSettingsDocument) -> None:
        cast(_Store, self._store).ev.append(f"reload:{doc.revision}")


def _app(
    actor: object = _ADM, repo: object = None, vault: object = None, svc: object = None
) -> FastAPI:
    app = FastAPI()
    app.state.repository, app.state.secret_store, app.state.cache = repo, vault, svc

    @app.middleware("http")
    async def _mw(req: Request, nxt):
        if actor is not None:
            req.state.user = actor
        return await nxt(req)

    cr.register_cache_routes(app)
    return app


def _stub_auth(mp: MonkeyPatch) -> None:
    async def _g(a: users.UserPrincipal) -> sm.SystemSettingsDocument:
        return await _raise(_DEN) if a.id == _MEM.id else _DOC

    async def _w(_r: SQLiteRepository, a: users.UserPrincipal) -> None:
        if a.id != _ADM.id:
            raise _DEN

    mp.setattr(ss, "SettingsService", lambda _r: _NS(get_system_settings=_g))
    mp.setattr(sa, "require_system_write", _w)


def _cli(app: FastAPI) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


@mark.asyncio
async def test_openapi_mount_and_auth_boundaries(monkeypatch: MonkeyPatch) -> None:
    schema = api.create_app([]).openapi()
    paths = schema["paths"]
    ops = [s["operationId"] for p in paths.values() for s in p.values() if isinstance(s, dict)]
    assert len(ops) == len(set(ops)) and "crd" not in json.dumps(schema).lower()
    assert "normalized_credit" not in json.dumps(schema).lower()
    assert all("security" not in paths[p][m.lower()] for m, p, _ in _ROUTES)
    async with _cli(_app(actor=None, repo=_Repo())) as cli:
        for m, u, b in _ROUTES:
            r = await cli.request(m, u, json=b)
            assert r.status_code == 401 and r.headers["www-authenticate"] == "Bearer"
    _stub_auth(monkeypatch)
    st = _Store()
    svc = cache_service.CacheService(cast(ExactDocumentCacheStore, st), maintenance=st)
    for mod, fn in (
        (sa, "get_system_cache_config"),
        (sa, "update_system_cache_config"),
        (cache_admin_probes, "test_connection"),
        (cache_admin_probes, "classify_query"),
    ):
        monkeypatch.setattr(mod, fn, lambda *_a, **_k: _raise(_DEN))
    async with _cli(_app(actor=_MEM, repo=_Repo(), svc=svc)) as cli:
        for m, u, b in _ROUTES:
            r = await cli.request(m, u, json=b)
            assert r.status_code == 403 and r.json() == {"detail": "forbidden"}
    async with _cli(_app(actor=_RO, repo=_Repo(), svc=svc)) as cli:
        assert [(await cli.post(_CLN)).status_code, (await cli.get(_MET)).status_code] == [403, 200]


@mark.asyncio
async def test_config_probes_classify_and_reload_hooks(
    monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    seen, vault = list[dict[str, object]](), _Vault()
    live_db, main_db, mp = tmp_path / "live.db", tmp_path / "app.db", monkeypatch

    async def _rec(op: str, ret: object, s: object, kw: dict[str, object]) -> object:
        seen.append({"op": op, "s": s, **kw})
        cb = kw.get("on_config_updated")
        if callable(cb) and hasattr(res := cb(_DOC), "__await__"):
            await res
        return ret

    for mod, fn, op, ret in (
        (sa, "get_system_cache_config", "g", _CFG_R),
        (sa, "update_system_cache_config", "p", _CFG_R),
        (cache_admin_probes, "test_connection", "t", _PRB_R),
        (cache_admin_probes, "classify_query", "c", _CLF_R),
    ):
        mp.setattr(mod, fn, lambda *a, _o=op, _v=ret, **k: _rec(_o, _v, a[1], k))
    app, st = _app(repo=_Repo(main_db), vault=vault), _Store(live_db)
    ed = cast(ExactDocumentCacheStore, st)
    plain = cache_service.CacheService(ed, semantic=cast(cache_runtime.SemanticEngineHook, st))
    rel = _ReloadCache(ed)
    s_off, s_def = _NS(cache_allow_private_endpoints=False), _NS(cache_db=None)
    async with httpx.AsyncClient() as a_cli, httpx.AsyncClient() as p_cli, _cli(app) as cli:
        assert (await cli.get(_CFG)).json()["revision"] == 3 and seen[-1]["s"] is vault
        for ov, cfg_s, v_s, c_s, exp_p, exp_cb in (
            (False, s_def, vault, None, False, False),
            (None, s_off, vault, None, False, False),
            (None, s_def, None, rel, True, True),
            (None, s_def, vault, plain, True, True),
        ):
            app.state.cache_allow_private_endpoints, app.state.secret_store = ov, v_s
            app.state.cache = c_s
            mp.setattr(cr, "get_settings", lambda _s=cfg_s: _s)
            assert (await cli.put(_CFG, json=_PUT)).status_code == 200
            assert seen[-1]["allow_private_endpoints"] is exp_p and seen[-1]["s"] is v_s
            assert bool(seen[-1]["on_config_updated"]) is exp_cb
        plain.set_semantic_engine(None)
        assert (await cli.put(_CFG, json=_PUT)).status_code == 200
        assert seen[-1]["on_config_updated"] is None and st.ev == ["reload:3", "invalidate_runtime"]
        app.state._client = a_cli
        for c_s, r_db, hc, tgt, exp_db in (
            (plain, main_db, None, "vector_store", live_db),
            (None, main_db, p_cli, "embedding", tmp_path / "app-cache.db"),
            (None, None, p_cli, "classifier", None),
        ):
            app.state.cache, app.state.repository = c_s, _Repo(r_db)
            app.state.cache_http_client = hc
            assert (await cli.post(_PRB, json={"target": tgt})).status_code == 200
            assert (seen[-1]["cache_db_path"], seen[-1]["http_client"]) == (exp_db, hc)
        r = await cli.post(_CLF, json={"query": "what is tcp"})
        assert r.status_code == 200 and r.json()["category"] == "evergreen"
        assert seen[-1]["http_client"] is p_cli


@mark.asyncio
async def test_metrics_cleanup_redaction_and_domain_errors(monkeypatch: MonkeyPatch) -> None:
    _stub_auth(monkeypatch)
    st = _Store()
    ed, tel = cast(ExactDocumentCacheStore, st), cast(cache_telemetry.CacheTelemetryBatcher, st)
    svc = cache_service.CacheService(ed, telemetry=tel, maintenance=st)
    app = _app(repo=_Repo())
    app.state.execution = _NS(cache_service=svc)
    async with _cli(app) as cli:
        b = (await cli.get(_MET)).json()
        assert st.ev == ["flush", "snapshot"] and b["embedding_fingerprint"] is not None
        assert b["max_entries"] == 50_000 and b["active_backend"] == "qdrant"
        assert b["active_retrieval_mode"] == "hybrid" and st.m_calls[-1]["bucket_seconds"] == 3_600
        assert (await cli.get(_MET, params={"window_hours": 168})).status_code == 200
        assert st.m_calls[-1]["bucket_seconds"] == 86_400
        st.ev.clear()
        rc = await cli.post(_CLN)
        assert rc.status_code == 200 and st.ev == ["flush", "cleanup"]
        assert rc.json()["expired_removed"] == 2 and st.c_calls[-1]["scope"] is None
        svc._telemetry = None
        assert (await cli.get(_MET)).status_code == 200
        p1 = b'{"expected_revision":0,"config":{},"qdrant_api_key":"sk-b 6"}'
        p2 = b'{"expected_revision":"x","config":{},"embedding_api_key":"sk-5","qdrant_api_key":1}'
        for m, u, body, secret in (
            ("PUT", _CFG, b'{"qdrant_api_key":"sk-mal-9",bad', "sk-mal-9"),
            ("PUT", _CFG, b'"sk-raw-8"', "sk-raw-8"),
            ("POST", _PRB, b'["sk-lst-7"]', "sk-lst-7"),
            ("PUT", _CFG, p1, "sk-b 6"),
            ("PUT", _CFG, p2, "sk-5"),
            ("POST", _PRB, b'{"target":"vector_store","extra_api_key":"sk-4"}', "sk-4"),
        ):
            r = await cli.request(m, u, content=body, headers={"content-type": "application/json"})
            assert r.status_code == 422 and secret not in r.text
            assert all(set(it) == {"loc", "msg", "type"} for it in r.json()["detail"])
        rq = await cli.get(_MET, params={"window_hours": 0})
        assert rq.status_code == 422 and rq.json()["detail"][0]["loc"] == ["query", "window_hours"]
        app.state.repository = app.state.execution = None
        assert (await cli.get(_CFG)).status_code == 503
        app.state.auth_service = _NS(repository=_Repo())
        for c in (None, cache_service.CacheService(cast(ExactDocumentCacheStore, object()))):
            app.state.cache = c
            assert (await cli.get(_MET)).status_code == 503
            assert (await cli.post(_CLN)).status_code == 503
        up = "update_system_cache_config"
        for exc, code, tok in (
            (ss.SettingsRevisionConflict(), 409, "SETTINGS_REVISION_CONFLICT"),
            (control_errors.ResourceConflict("CACHE_CONFLICT", "dup"), 409, "CACHE_CONFLICT"),
            (ss.SettingsStorageUnavailable("down http://10.0.0.1"), 503, "[URL]"),
            (control_errors.ControlStorageUnavailable("locked"), 503, "locked"),
            (KeyError("missing"), 404, "not found"),
            (ValueError("blocked http://127.0.0.1:6333"), 422, "[URL]"),
        ):
            monkeypatch.setattr(sa, up, lambda *_a, _e=exc, **_k: _raise(_e))
            r = await cli.put(_CFG, json=_PUT)
            assert r.status_code == code and tok in r.text and "127.0.0.1" not in r.text
