"""Unit tests for PolywebApiClient: auth modes, locked refresh CAS, and error mapping."""

import asyncio
import json
import os
import threading
import traceback
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs
from uuid import uuid4

import httpx
import pytest
from pydantic import SecretStr as S

from polyweb.infrastructure import client_credentials as creds
from polyweb.models import client as mc
from polyweb.models import provider_options as po
from polyweb.models.contracts import FetchRequest, SearchRequest
from polyweb.services import api_client as mod

_R, _NOW, _FCNTL = httpx.Response, datetime(2026, 12, 12, 12, 0, tzinfo=UTC), creds.fcntl
_USER = {"id": str(uuid4()), "email": "admin@example.com", "is_active": True, "is_verified": True}
_AT, _AK, E, _C = creds.ENV_ADMIN_TOKEN, creds.ENV_API_KEY, mc.ClientErrorCode, mod.PolywebApiClient


def _tok(a: str, r: str) -> dict[str, Any]:
    return {"access_token": a, "refresh_token": r, "expires_in": 900, "refresh_expires_in": 3600}


def _sess(a=None, r=None, exp_s=600, key=None) -> mc.StoredSession:
    exp = _NOW + timedelta(seconds=exp_s) if a else None
    raw = {"access_token": a, "refresh_token": r, "access_expires_at": exp, "api_key": key}
    return mc.StoredSession.model_validate(raw)


def _mk(h: Any, **kw: Any) -> mod.PolywebApiClient:
    return _C("https://api.example.com", transport=httpx.MockTransport(h), clock=lambda: _NOW, **kw)


async def _err(coro: Any, *, match: str | None = None) -> mod.PolywebClientError:
    with pytest.raises(mod.PolywebClientError, match=match) as ei:
        await coro
    return ei.value


def _lock_free(store: creds.FileCredentialStore) -> None:
    if os.name == "posix" and _FCNTL is not None:
        with os.fdopen(os.open(store.lock_path, os.O_RDWR), "rb") as pf:
            _FCNTL.flock(pf.fileno(), _FCNTL.LOCK_EX | _FCNTL.LOCK_NB)


async def test_error_mapping_and_redaction() -> None:
    b1, b29 = {"detail": "bad Bearer eyJsec eyJaaa.bbb.ccc"}, {"detail": "xfs_live_abc"}
    b2, b9 = {"detail": {"code": "c", "provider": "exa"}}, {"detail": {"code": "dup"}}
    b22 = {"detail": [{"loc": ["b", "q"], "msg": "req", "input": "sec"}, {"loc": [], "msg": "r"}]}
    cases = (
        (400, {"detail": "BAD"}, {}, E.VALIDATION_ERROR, False, {}),
        (401, b1, {"x-trace-id": "t1"}, E.UNAUTHENTICATED, False, {"trace_id": "t1"}),
        (402, b2, {}, E.PAYMENT_REQUIRED, False, {"server_code": "c", "provider": "exa"}),
        (403, {"detail": "no"}, {}, E.FORBIDDEN, False, {}),
        (404, None, {}, E.NOT_FOUND, False, {}),
        (409, b9, {}, E.CONFLICT, False, {"server_code": "dup"}),
        (413, {"detail": "big"}, {}, E.VALIDATION_ERROR, False, {}),
        (422, b22, {}, E.VALIDATION_ERROR, False, {"detail": "b.q: req; r"}),
        (429, b29, {"retry-after": "12"}, E.RATE_LIMITED, True, {"retry_after_s": 12}),
        (
            429,
            {
                "detail": "daily free allowance exhausted",
                "provider": "tinyfish",
                "code": "quota_exhausted",
            },
            {"retry-after": "60"},
            E.PAYMENT_REQUIRED,
            False,
            {"provider": "tinyfish", "server_code": "quota_exhausted", "retry_after_s": None},
        ),
        (500, {"detail": "boom"}, {}, E.SERVER_ERROR, True, {}),
        (502, {"detail": "up"}, {}, E.UPSTREAM_UNAVAILABLE, True, {}),
        (502, {"detail": "missing", "code": "not_found"}, {}, E.UPSTREAM_UNAVAILABLE, False, {}),
        (503, {"status": "degraded"}, {}, E.SERVICE_UNAVAILABLE, True, {"detail": "degraded"}),
        (
            503,
            {"detail": "no pool", "code": "provider_not_configured"},
            {},
            E.SERVICE_UNAVAILABLE,
            False,
            {},
        ),
        (503, {"detail": "off", "code": "provider_disabled"}, {}, E.SERVICE_UNAVAILABLE, False, {}),
        (504, {"detail": "miss", "code": "cache_only_miss"}, {}, E.SERVER_ERROR, False, {}),
        (302, None, {"location": "https://evil.test/s"}, E.TRANSPORT_ERROR, False, {}),
    )
    bad = ("eyJsec", "eyJaaa", "fs_live_abc", "evil.test", "sec")
    for st, body, hdrs, code, retry, extra in cases:
        resp = _R(st, headers=hdrs, **({} if body is None else {"json": body}))
        async with _mk(lambda _r, r=resp: r, bearer_token=S("j")) as c:
            p = (await _err(c.request_json("GET", "/err"))).payload
            assert (p.code, p.status_code, p.retryable) == (code, st, retry)
            assert all(getattr(p, k) == v for k, v in extra.items())
            assert not any(x in p.detail for x in bad)


async def test_transport_path_header_injected_client_and_cause_guards() -> None:
    seen: list[tuple[str, list[str], list[str]]] = []

    def h(req: httpx.Request) -> httpx.Response:
        a, ac = req.headers.get_list("authorization"), req.headers.get_list("accept")
        seen.append((str(req.url), a, ac))
        p = req.url.path
        if p == "/to":
            raise httpx.ReadTimeout("timed out", request=req)
        if p == "/net":
            raise httpx.ConnectError("Bearer leaked123", request=req)
        m = {"/bad": _R(200, text="Bearer bad_json_sec"), "/ok": _R(200, json={"ok": 1})}
        m["/users/me"] = _R(200, json={"email": "bad_schema_secret"})
        return m.get(p, _R(307, headers={"Location": "https://x.test"}))

    ts = ("", "  ", "a b", "tok\n", "tok\u00e9")
    for url, tok in (("http://r.test", None), *(("https://a.test", S(t)) for t in ts)):
        with pytest.raises(ValueError):
            _C(url, bearer_token=tok)
    ext = httpx.AsyncClient(base_url="https://wrong.test", transport=httpx.MockTransport(h))
    c = _C("https://right.test", client=ext, bearer_token=S("jwt-1"))
    async with ext, c:
        res = await c.request_json("GET", "/ok", headers={"authorization": "Bearer x"})
        assert res == {"ok": 1}
        assert seen[0] == ("https://right.test/ok", ["Bearer jwt-1"], ["application/json"])
        await c.request_json("GET", "/ok", headers={"accept": "text/plain"})
        assert seen[1][2] == ["text/plain"]
        te, ir = E.TRANSPORT_ERROR, E.INVALID_RESPONSE
        leaks = ("leaked123", "bad_json_sec", "bad_schema_secret", "jwt-1")
        for pth, exp in (("/redir", te), ("/bad", ir), ("/to", te), ("/net", te), (None, ir)):
            e2 = await _err(c.request_json("GET", pth) if pth else c.whoami())
            tb = "".join(traceback.format_exception(e2))
            assert e2.payload.code is exp and e2.__cause__ is None
            assert not any(s in tb for s in leaks)
        with pytest.raises(ValueError):
            await c.request_json("POST", "/ok", json_body={}, form_body={"a": "1"})
        bad_g = (
            ("https://evil.test/x", "//evil.test/x", "/a\nb", "/a?q=1", "/a#f", "/a\\b"),
            ("/a b", "/a/../b", "/./a", "/a/%2e%2e/b", "/a/%2Fb", "/a/%5cb"),
        )
        for bad_path in (p for g in bad_g for p in g):
            with pytest.raises(ValueError):
                await c.request_json("GET", bad_path)
    red = mod.redact_secrets("xfs_live_k1 eyJaaa.bbb.ccc Bearer z")
    assert red == "x[REDACTED] [REDACTED] Bearer [REDACTED]"


async def test_fence_env_validation_corrupt_store_and_search_fetch(tmp_path: Path) -> None:
    calls: list[tuple[str, str | None, str | None, Any]] = []

    def h(req: httpx.Request) -> httpx.Response:
        b = json.loads(req.content.decode()) if req.content else None
        dl, auth = req.headers.get("x-polyweb-deadline-ms"), req.headers.get("authorization")
        calls.append((req.url.path, auth, dl, b))
        if req.url.path == "/users/me" and auth == "Bearer env-ok":
            return _R(200, json=_USER)
        if req.url.path == "/search":
            return _R(200, json={"query": b["query"], "results": [], "provider": "exa"})
        if req.url.path == "/fetch":
            doc = {"url": b["url"], "content": "hello", "fetched_at": _NOW.isoformat()}
            return _R(200, json={"provider": "firecrawl", "document": doc})
        return _R(401, json={"detail": "unauth"})

    store, bads = creds.FileCredentialStore(tmp_path / "cfg"), ("tok\u00e9", "tok\n", "a b")
    store.save_session("default", _sess("jwt", "ref", key="fs_live_prof"))
    pk = "project API keys"
    cfgs = (
        ({"bearer_token": S("  fs_live_direct  ")}, pk),
        ({"environ": {_AT: "fs_live_env_admin"}}, pk),
        ({"prefer_api_key": True, "environ": {_AK: "fs_live_env_key"}}, pk),
        ({"prefer_api_key": True, "credential_store": store, "environ": {}}, pk),
        *(({"environ": {_AT: b}}, None) for b in bads),
        *(({"prefer_api_key": True, "environ": {_AK: b}}, None) for b in bads),
    )
    for kw, msg in cfgs:
        async with _mk(h, **kw) as c:
            e = await _err(c.whoami() if msg else c.request_json("GET", "/users/me"), match=msg)
            assert e.payload.code is E.UNAUTHENTICATED and calls == []
    opt = po.SearchProviderOptions(exa=po.ExaSearchOptions(type="fast"))
    sreq = SearchRequest(query="pw", provider_options=opt)
    base = {"credential_store": store, "profile_name": "default"}
    c_prof = _mk(h, **base, prefer_api_key=True, environ={})
    c_dir = _mk(h, **base, bearer_token=S("human-jwt"))
    async with c_prof, c_dir:
        freq = FetchRequest.model_validate({"url": "https://a.test/p"})
        assert (await c_prof.fetch(freq)).document.content == "hello"
        assert calls[-1][:3] == ("/fetch", "Bearer fs_live_prof", None)
        assert (await _err(c_dir.whoami())).payload.status_code == 401
        await _err(c_dir.refresh())
    store.profiles_path.write_bytes(b"{bad")
    store.credentials_path.write_bytes(b"{bad")
    ea = _mk(h, **base, environ={_AT: "env-ok"})
    ea_exec = _mk(h, **base, prefer_api_key=True, environ={_AT: "env-ok"})
    ee = _mk(h, **base, prefer_api_key=True, environ={_AK: "fs_live_env"})
    async with ea, ea_exec, ee:
        assert (await ea.whoami()).email == "admin@example.com"
        assert (await ea_exec.search(sreq)).provider == "exa"
        assert calls[-1][:2] == ("/search", "Bearer env-ok")
        assert (await ee.search(sreq, deadline_ms=1700000000123)).provider == "exa"
        assert calls[-1][:3] == ("/search", "Bearer fs_live_env", "1700000000123")
        assert "providerOptions" in calls[-1][3] and "language" not in calls[-1][3]
        for bad_dl in (0, -1, True):
            with pytest.raises(ValueError):
                await ee.search(sreq, deadline_ms=bad_dl)


async def test_health_login_whoami_system_access_and_logout(tmp_path: Path) -> None:
    seen, state = [], {"mode": "ok"}
    routes = {"/health": {"status": "ok"}, "/health/ready": {"status": "ready"}, "/users/me": _USER}
    routes["/api/v1/system/access"] = {"rollout_state": "strict", "permissions": ["sys.read"]}

    def h(req: httpx.Request) -> httpx.Response:
        p, auth, m = req.url.path, req.headers.get("authorization"), state["mode"]
        seen.append((p, auth))
        if p in routes:
            return _R(200, json=routes[p])
        if p == "/auth/jwt/login":
            assert parse_qs(req.content.decode()) == {"username": ["a@b.test"], "password": ["pw"]}
            return _R(200, json=_tok("acc-1", "ref-1"))
        if p == "/auth/jwt/refresh":
            return _R(200, json=_tok("acc-2", "ref-2")) if m == "refresh_ok" else _R(401)
        ok = m == "ok" or (m == "refresh_ok" and auth == "Bearer acc-2")
        return _R(204 if ok else 401) if p == "/auth/jwt/logout" else _R(404)

    store = creds.FileCredentialStore(tmp_path / "cfg")
    store.save_session("default", _sess(key="fs_live_keep"))
    async with _mk(h, credential_store=store, environ={}) as c:
        assert await c.health() == {"status": "ok"} and await c.ready() == {"status": "ready"}
        assert (await c.login("a@b.test", "pw")).access_token.get_secret_value() == "acc-1"
        assert (await c.whoami()).email == "admin@example.com"
        assert (await c.system_access()).permissions == ["sys.read"]
        for m in ("ok", "refresh_ok", "refresh_401"):
            state["mode"] = m
            await c.logout()
            s = store.load_session("default")
            assert s and s.access_token is None and s.api_key == S("fs_live_keep")
            await c.login("a@b.test", "pw")
    state["mode"] = "ok"
    for kw in ({"environ": {_AT: "env-jwt"}}, {"bearer_token": S("direct-jwt")}):
        async with _mk(h, credential_store=store, **kw) as alt_c:
            await alt_c.logout()
            assert (s := store.load_session("default")) and s.access_token == S("acc-1")
    assert [auth for _, auth in seen[:3]] == [None, None, None]


async def test_refresh_cas_shielded_save_and_cancel(tmp_path: Path, monkeypatch: Any) -> None:
    seen_ref, rok, ev = [], True, threading.Event
    store = creds.FileCredentialStore(tmp_path / "cfg")

    def put(*a: Any, **k: Any) -> None:
        store.save_session("default", _sess(*a, **k, key="fs_live_ok"))

    async def h(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/auth/jwt/refresh":
            assert "origin" not in req.headers and "cookie" not in req.headers
            seen_ref.append(req.headers["authorization"])
            await asyncio.sleep(0.01)
            n = len(seen_ref)
            return _R(200, json=_tok(f"a-{n}", f"r-{n}")) if rok else _R(401)
        auth = req.headers.get("authorization")
        if auth == "Bearer stale-trig":
            put("e", "r-disk-exp", exp_s=-5)
            return _R(401)
        return (
            _R(200, json=_USER) if auth in {"Bearer a-1", "Bearer a-2", "Bearer a-3"} else _R(401)
        )

    put("exp", "r0", exp_s=10)
    me, base = "admin@example.com", {"credential_store": store, "environ": {}}
    async with _mk(h, **base) as c1, _mk(h, **base) as c2:
        assert (await c1.whoami()).email == me and seen_ref == ["Bearer r0"]
        put("stale", "r-1")
        u1, u2 = await asyncio.gather(c1.whoami(), c2.whoami())
        assert u1.email == u2.email == me and len(seen_ref) == 2
        put("stale-trig", "r-old")
        assert (await c1.whoami()).email == me and seen_ref[-1] == "Bearer r-disk-exp"
        rok = False
        put("dead", "revoked")
        assert (await _err(c1.whoami())).payload.code is E.UNAUTHENTICATED
        assert (s := store.load_session("default")) and s.access_token is None
        rok = True
        put("ok", "r-sh")
        i_e, g_e, r_d = ev(), ev(), ev()
        o_s, o_a, o_r = store.save_session, store.acquire_lock, store.release_lock
        o_tt = mod.asyncio.to_thread

        async def cancel_mid(hold: bool) -> None:
            t = asyncio.create_task(c1.refresh())
            await o_tt(i_e.wait, 2)
            t.cancel()
            if hold:
                await asyncio.sleep(0.01)
                assert not t.done()
                g_e.set()
            with pytest.raises(asyncio.CancelledError):
                await t
            g_e.set()

        async def race_tt(fn: Any, *a: Any, **kw: Any) -> Any:
            await o_tt(fn, *a, **kw)
            raise asyncio.CancelledError

        with monkeypatch.context() as mp:
            mp.setattr(store, "save_session", lambda n, x: (i_e.set(), g_e.wait(2), o_s(n, x))[2])
            await cancel_mid(True)
        assert (s2 := store.load_session("default")) and s2.access_token == S("a-5")
        i_e, g_e = ev(), ev()
        with monkeypatch.context() as mp:
            mp.setattr(store, "acquire_lock", lambda p=None: (o_a(p), i_e.set(), g_e.wait(2))[0])
            mp.setattr(store, "release_lock", lambda x: (o_r(x), r_d.set())[0])
            await cancel_mid(False)
            await o_tt(r_d.wait, 2)
        _lock_free(store)
        with monkeypatch.context() as mp:
            mp.setattr(mod.asyncio, "to_thread", race_tt)
            with pytest.raises(asyncio.CancelledError):
                await c1.refresh()
        _lock_free(store)
