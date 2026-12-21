"""Unit tests for the system cache HTTP router and _SecretSafeRoute."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from uuid import uuid4

import httpx
from fastapi import APIRouter, FastAPI, Request
from pydantic import BaseModel, field_validator
from pytest import MonkeyPatch, mark, raises

from polyweb.configuration import config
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
    cache_semantic,
    cache_service,
    cache_telemetry,
    control_errors,
)
from polyweb.services import cache_admin as sa
from polyweb.services import settings as ss

cm, ca, pm, sm, ce, U = cache, cache_admin, projects, settings, control_errors, uuid4
cp = cache_admin_probes
_NOW, _BASE, _NS = datetime(2026, 6, 1, 12, 0, tzinfo=UTC), "/api/v1/system/cache", SimpleNamespace
_CFG, _PRB, _CLF = f"{_BASE}/config", f"{_BASE}/test-connection", f"{_BASE}/systemone/classify"
_MET, _CLN, _PUT = f"{_BASE}/metrics", f"{_BASE}/cleanup", {"expected_revision": 3, "config": {}}
_ADM = users.UserPrincipal(id=U(), email="a@x.io", session_id=U(), is_active=True, is_verified=True)
_RO, _MEM = (_ADM.model_copy(update={"id": U(), "email": e}) for e in ("r@x.io", "m@x.io"))
_PW, _SS = pm.PermissionAction.SYSTEM_SETTINGS_WRITE, pm.ScopeType.SYSTEM
_DEN = authorization.AuthorizationDenied(
    pm.AuthorizationDecision(allowed=False, required_permission=_PW, scope_type=_SS)
)
_BK, _EK = cm.CacheBackendKind, cm.EmbeddingBackendKind
_CDEF = sm.SystemCacheDefaults(backend=_BK.QDRANT, embedding_backend=_EK.TEI)
_DOC = sm.SystemSettingsDocument(
    revision=3,
    cache=_CDEF,
    execution=sm.SystemExecutionDefaults(cache_scope=cm.CacheScope.PROJECT),
)
_SSTAT = ca.CacheSecretSlotsStatus(qdrant_configured=True)
_CFG_R = ca.CacheSystemConfigResponse(revision=3, config=_CDEF, secrets=_SSTAT)
_PRB_R = ca.CacheConnectionTestResponse(
    target=ca.CacheTestTarget.VECTOR_STORE, ok=True, latency_ms=1.5, detail="ok", tested_at=_NOW
)
_CK = {"category": "evergreen", "recommended_ttl_seconds": 3600, "confidence": 0.9}
_CLF_R = ca.CacheClassifyResponse.model_validate(
    {**_CK, "source": "heuristic", "reason": "ok", "cacheable": True}
)
_CLN_R = cm.CacheCleanupResult(expired_removed=2, evicted_removed=1, freed_bytes=512, ran_at=_NOW)
_R1 = (("GET", _CFG, None), ("PUT", _CFG, _PUT), ("POST", _PRB, {"target": "vector_store"}))
_ROUTES = (*_R1, ("POST", _CLF, {"query": "q"}), ("GET", _MET, None), ("POST", _CLN, None))


async def _ret(val: object = None) -> object:
    return val


async def _raise(exc: Exception) -> object:
    raise exc


class _Repo(SQLiteRepository):
    def __init__(self, db_path: Path | None = None) -> None:
        self._p = db_path

    database_path = property(lambda self: self._p)


class _Vault(EncryptedDbSecretStore):
    get = staticmethod(lambda *_a, **_k: _ret())

    def __init__(self) -> None:
        pass


class _Store:
    record_events_batch = lookup_semantic = aclose = staticmethod(lambda *_a, **_k: _ret())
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


def _svc(db_path: Path | None = None) -> tuple[_Store, cache_service.CacheService]:
    st = _Store(db_path)
    ed, tel = cast(ExactDocumentCacheStore, st), cast(cache_telemetry.CacheTelemetryBatcher, st)
    return st, cache_service.CacheService(ed, telemetry=tel, maintenance=st)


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
    svc = _NS(
        get_system_settings=lambda a: _raise(_DEN) if a.id == _MEM.id else _ret(_DOC),
        update_system_settings=lambda *_a, **_k: _ret(_DOC),
    )
    for mod in (ss, sa, cp):
        mp.setattr(mod, "SettingsService", lambda _r, _s=svc: _s)
    mp.setattr(sa, "require_system_write", lambda _, a: _ret() if a.id == _ADM.id else _raise(_DEN))


def _cli(app: FastAPI) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


@mark.asyncio
async def test_openapi_mount_and_auth_boundaries(monkeypatch: MonkeyPatch) -> None:
    schema = api.create_app([]).openapi()
    paths, raw = schema["paths"], json.dumps(schema).lower()
    ops = [s["operationId"] for p in paths.values() for s in p.values() if isinstance(s, dict)]
    assert len(ops) == len(set(ops)) and "crd" not in raw and "normalized_credit" not in raw
    assert all("security" not in paths[p][m.lower()] for m, p, _ in _ROUTES)
    async with _cli(_app(actor=None, repo=_Repo())) as cli:
        for m, u, b in _ROUTES:
            r = await cli.request(m, u, json=b)
            assert r.status_code == 401 and r.headers["www-authenticate"] == "Bearer"
    _stub_auth(monkeypatch)
    st, svc = _svc()
    async with _cli(_app(actor=_MEM, repo=_Repo(), svc=svc)) as cli:
        for m, u, b in _ROUTES:
            r = await cli.request(m, u, json=b)
            assert r.status_code == 403 and r.json() == {"detail": "forbidden"}
    assert st.ev == []
    async with _cli(_app(actor=_RO, repo=_Repo(), svc=svc)) as cli:
        for u, b in ((_CLN, None), (_CLF, {"query": "q", "backend": "systemone_http"})):
            assert (await cli.post(u, json=b)).status_code == 403
        rh = await cli.post(_CLF, json={"query": "q", "backend": "heuristic"})
        assert st.ev == [] and rh.status_code == 200 and (await cli.get(_MET)).status_code == 200


@mark.asyncio
async def test_config_probes_and_reload_hooks(monkeypatch: MonkeyPatch, tmp_path: Path) -> None:
    seen, vault = list[dict[str, object]](), _Vault()
    live_db, main_db, mp = tmp_path / "live.db", tmp_path / "app.db", monkeypatch

    async def _rec(ret: object, s: object, kw: dict[str, object]) -> object:
        seen.append({"s": s, **kw})
        cb = kw.get("on_config_updated")
        if callable(cb) and hasattr(res := cb(_DOC), "__await__"):
            await res
        return ret

    h1 = ((sa, "get_system_cache_config", _CFG_R), (sa, "update_system_cache_config", _CFG_R))
    for mod, fn, ret in (*h1, (cp, "test_connection", _PRB_R), (cp, "classify_query", _CLF_R)):
        mp.setattr(mod, fn, lambda *a, _v=ret, **k: _rec(_v, a[1], k))
    app, st = _app(repo=_Repo(main_db), vault=vault), _Store(live_db)
    ed = cast(ExactDocumentCacheStore, st)
    plain = cache_service.CacheService(ed, semantic=cast(cache_runtime.SemanticEngineHook, st))
    rel, s_def, s_real = _ReloadCache(ed), _NS(cache_db=None), config.Settings(_env_file=None)
    s_on = s_real.model_copy(update={"cache_allow_private_endpoints": True})
    assert s_real.allow_private_endpoints is False and s_real.cache_allow_private_endpoints is False
    assert config.Settings(
        _env_file=None, allow_private_endpoints=True
    ).cache_allow_private_endpoints
    assert config.Settings(
        _env_file=None, cache_allow_private_endpoints=True
    ).allow_private_endpoints
    assert not config.Settings(
        _env_file=None, allow_private_endpoints=False, cache_allow_private_endpoints=True
    ).allow_private_endpoints
    async with httpx.AsyncClient() as a_cli, httpx.AsyncClient() as p_cli, _cli(app) as cli:
        assert (await cli.get(_CFG)).json()["revision"] == 3 and seen[-1]["s"] is vault
        for ov, cfg_s, v_s, c_s, exp_p, exp_cb in (
            (True, s_real, vault, None, True, False),
            (False, s_on, vault, None, False, False),
            (None, s_on, None, rel, True, True),
            ("true", s_def, vault, None, False, False),
            (None, s_real, vault, plain, False, True),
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
        real_sem = cache_semantic.SemanticCacheEngine(ed, secret_store=vault)
        async with real_sem._runtime_lease(cm.EffectiveCachePolicy()) as leased:
            assert leased is not None
        assert real_sem._core_runtime is leased.core
        plain.set_semantic_engine(real_sem)
        assert (await cli.put(_CFG, json=_PUT)).status_code == 200
        assert real_sem._core_runtime is None and leased.core.retired is True
        await real_sem.aclose()
        plain.set_semantic_engine(None)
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
        assert (await cli.post(_CLF, json={"query": "tcp"})).json()["category"] == "evergreen"
        assert seen[-1]["http_client"] is p_cli


@mark.asyncio
async def test_metrics_cleanup_redaction_and_domain_errors(monkeypatch: MonkeyPatch) -> None:
    _stub_auth(monkeypatch)
    st, svc = _svc()
    app = _app(repo=_Repo())
    app.state.execution = _NS(cache_service=svc)
    async with _cli(app) as cli:
        b = (await cli.get(_MET)).json()
        assert st.ev == ["flush", "snapshot"] and b["embedding_fingerprint"] is not None
        assert b["max_entries"] == 50_000 and b["active_backend"] == "qdrant"
        assert b["active_retrieval_mode"] == "hybrid" and b["active_scope"] == "project"
        assert st.m_calls[-1]["scope"] is None and st.m_calls[-1]["bucket_seconds"] == 3_600
        assert b["window"] == "24h"
        r168 = await cli.get(_MET, params={"window_hours": 168})
        assert r168.status_code == 200 and r168.json()["window"] == "7d"
        assert st.m_calls[-1]["bucket_seconds"] == 86_400
        r12 = await cli.get(_MET, params={"window_hours": 12})
        assert r12.status_code == 200 and r12.json()["window"] is None
        assert (st.m_calls[-1]["window_seconds"], st.m_calls[-1]["bucket_seconds"]) == (
            12 * 3_600,
            3_600,
        )
        for win, exp_sec, exp_bkt in (
            ("24h", 86_400, 3_600),
            ("7d", 604_800, 86_400),
            ("30d", 2_592_000, 86_400),
            ("90d", 7_776_000, 86_400),
            ("all", None, 86_400),
        ):
            rw = await cli.get(_MET, params={"window": win})
            assert rw.status_code == 200 and rw.json()["window"] == win
            assert (st.m_calls[-1]["window_seconds"], st.m_calls[-1]["bucket_seconds"]) == (
                exp_sec,
                exp_bkt,
            )
        assert (await cli.get(_MET, params={"window_hours": 2160})).status_code == 200
        assert (await cli.get(_MET, params={"window": "bogus"})).status_code == 422
        st.ev.clear()
        rc = await cli.post(_CLN)
        assert rc.status_code == 200 and st.ev == ["flush", "cleanup"]
        assert rc.json()["expired_removed"] == 2 and st.c_calls[-1]["scope"] is None
        svc._telemetry = None
        assert (await cli.get(_MET)).status_code == 200
        p1 = b'{"expected_revision":0,"config":{},"qdrant_api_key":"sk-b 6"}'
        p2 = b'{"expected_revision":"x","config":{"x_api_key":"sk-n"},"qdrant_api_key":1}'
        p3 = (
            b'{"password":"pw-secret","dsn":"postgresql://u:p@h/d",'
            b'"api_key":"ak-9","auth_headers":"X-A: h-9"}'
        )
        for m, u, body, secrets in (
            ("PUT", _CFG, b'{"qdrant_api_key":"sk-mal-9",bad', ("sk-mal-9",)),
            ("PUT", _CFG, b'"sk-raw-8"', ("sk-raw-8",)),
            ("POST", _PRB, b'["sk-lst-7",{"qdrant_api_key":"sk-a"}]', ("sk-lst-7", "sk-a")),
            ("PUT", _CFG, p1, ("sk-b 6",)),
            ("PUT", _CFG, p2, ("sk-n",)),
            ("POST", _PRB, b'{"target":"vector_store","extra_api_key":"sk-4"}', ("sk-4",)),
            ("PUT", _CFG, p3, ("pw-secret", "postgresql://u:p@h/d", "ak-9", "X-A: h-9")),
        ):
            r = await cli.request(m, u, content=body, headers={"content-type": "application/json"})
            assert r.status_code == 422 and all(s not in r.text for s in secrets)
            assert all(set(it) == {"loc", "msg", "type"} for it in r.json()["detail"])
        rq = await cli.get(_MET, params={"window_hours": 0})
        assert rq.status_code == 422 and rq.json()["detail"][0]["loc"] == ["query", "window_hours"]
        app.state.repository = app.state.execution = None
        assert (await cli.get(_CFG)).status_code == 503
        app.state.auth_service, app.state.secret_store = _NS(repository=_Repo()), _Vault()
        monkeypatch.setattr(cr, "get_settings", lambda: config.Settings(_env_file=None))
        ssrf = {"expected_revision": 3, "config": {"qdrant_url": "http://127.0.0.1:6333"}}
        rs = await cli.put(_CFG, json=ssrf)
        assert rs.status_code == 422 and "private" in rs.text and "127.0.0.1" not in rs.text
        app.state.cache_allow_private_endpoints = True
        assert (await cli.put(_CFG, json=ssrf)).status_code == 200
        for c in (None, cache_service.CacheService(cast(ExactDocumentCacheStore, object()))):
            app.state.cache = c
            assert (await cli.get(_MET)).status_code == 503
            assert (await cli.post(_CLN)).status_code == 503
        up, put_sk = "update_system_cache_config", {**_PUT, "qdrant_api_key": "sk-val-9"}
        for exc, code, tok in (
            (ss.SettingsRevisionConflict(), 409, "SETTINGS_REVISION_CONFLICT"),
            (ce.ResourceConflict("CACHE_CONFLICT", "dup"), 409, "CACHE_CONFLICT"),
            (ss.SettingsCorrupt("corrupt row"), 500, "corrupt"),
            (ss.SettingsStorageUnavailable("down http://10.0.0.1"), 503, "[URL]"),
            (ce.ControlStorageUnavailable("locked"), 503, "locked"),
            (ss.SettingsNotFound("missing"), 404, "not found"),
            (ce.ResourceNotFound("missing"), 404, "not found"),
            (ss.SettingsValidationError("bad http://10.0.0.1"), 422, "[URL]"),
            (ce.ResourceInvalid("BAD", "bad http://10.0.0.1"), 422, "[URL]"),
            (ValueError("blocked http://127.0.0.1:6333 sk-val-9"), 422, "[REDACTED]"),
        ):
            monkeypatch.setattr(sa, up, lambda *_a, _e=exc, **_k: _raise(_e))
            r = await cli.put(_CFG, json=put_sk)
            assert r.status_code == code and tok in r.text
            assert "sk-val-9" not in r.text and "127.0.0.1" not in r.text
        ud, g = UnicodeDecodeError("utf-8", b"\xff", 0, 1, "bad"), "get_system_cache_config"
        bad = (KeyError("k"), ud, ValueError("v"))
        for fn, m, exc in ((up, "PUT", ud), *((g, "GET", e) for e in bad)):
            monkeypatch.setattr(sa, fn, lambda *_a, _e=exc, **_k: _raise(_e))
            with raises(type(exc)):
                await cli.request(m, _CFG, json=_PUT if m == "PUT" else None)


class _EchoSecretPayload(BaseModel):
    password: str | None = None
    dsn: str | None = None
    api_key: str | None = None
    auth_headers: object = None

    @field_validator("password", "dsn", "api_key", "auth_headers")
    @classmethod
    def _echo(cls, v: object) -> object:
        if v is not None:
            raise ValueError(f"rejected value {v}")
        return v


@mark.asyncio
async def test_secret_safe_route_scrubs_echoed_storage_secret_keys() -> None:
    """SecretSafeRoute scrubs echoed password/dsn/api_key/auth_headers (including nested leaves)."""
    app = FastAPI()
    router = APIRouter(route_class=cr.SecretSafeRoute)

    @router.post("/echo")
    async def _endpoint(body: _EchoSecretPayload) -> dict[str, object]:
        return body.model_dump()

    app.include_router(router)
    payload = {
        "password": "pw-echo-secret",
        "dsn": "postgresql://u:dsn-echo-secret@db.io/app",
        "api_key": "ak-echo-secret",
        "auth_headers": {"X-Custom-Auth": "hdr-nested-secret"},
    }
    async with _cli(app) as cli:
        resp = await cli.post("/echo", json=payload)
    assert resp.status_code == 422
    for leaked in ("pw-echo-secret", "dsn-echo-secret", "ak-echo-secret", "hdr-nested-secret"):
        assert leaked not in resp.text
    assert "[REDACTED]" in resp.text
