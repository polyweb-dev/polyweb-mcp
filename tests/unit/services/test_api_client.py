"""Unit tests for PolywebApiClient: auth modes, locked refresh CAS, and error mapping."""

import asyncio
import json
import os
import traceback
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs
from uuid import uuid4

import httpx
import pytest
from pydantic import SecretStr

from polyweb.infrastructure import client_credentials as creds
from polyweb.models.client import ClientErrorCode as E
from polyweb.models.client import StoredSession
from polyweb.models.contracts import FetchRequest, SearchRequest
from polyweb.models.provider_options import ExaSearchOptions, SearchProviderOptions
from polyweb.services.api_client import PolywebApiClient, PolywebClientError, redact_secrets

try:
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None

_R = httpx.Response
_NOW = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)
_USER = {"id": str(uuid4()), "email": "admin@example.com", "is_active": True, "is_verified": True}


def _tok(a: str, r: str) -> dict[str, Any]:
    return {"access_token": a, "refresh_token": r, "expires_in": 900, "refresh_expires_in": 3600}


def _sess(
    a: str | None = None, r: str | None = None, exp_s: int = 600, key: str | None = None
) -> StoredSession:
    exp = _NOW + timedelta(seconds=exp_s) if a else None
    raw = {"access_token": a, "refresh_token": r, "access_expires_at": exp, "api_key": key}
    return StoredSession.model_validate(raw)


def _mk(h: Callable[[httpx.Request], Any], **kw: Any) -> PolywebApiClient:
    kw.setdefault("clock", lambda: _NOW)
    return PolywebApiClient("https://api.example.com", transport=httpx.MockTransport(h), **kw)


_B401 = {"detail": "bad Bearer eyJsec and eyJaaa.bbb.ccc"}
_B402 = {"detail": {"code": "cap", "message": "hit", "provider": "exa"}}
_B409 = {"detail": {"code": "dup", "message": "exists"}}
_B422 = {"detail": [{"loc": ["body", "q"], "msg": "req", "input": "sec"}, {"loc": [], "msg": "r"}]}
_B429 = {"detail": "slow xfs_live_abc"}


@pytest.mark.parametrize(
    ("st", "body", "hdrs", "code", "retry", "extra"),
    [
        (400, {"detail": "BAD_CRED"}, {}, E.VALIDATION_ERROR, False, {}),
        (401, _B401, {"x-trace-id": "t1"}, E.UNAUTHENTICATED, False, {"trace_id": "t1"}),
        (402, _B402, {}, E.PAYMENT_REQUIRED, False, {"server_code": "cap", "provider": "exa"}),
        (403, {"detail": "forbidden"}, {}, E.FORBIDDEN, False, {}),
        (404, None, {}, E.NOT_FOUND, False, {}),
        (409, _B409, {}, E.CONFLICT, False, {"server_code": "dup"}),
        (413, {"detail": "too big"}, {}, E.VALIDATION_ERROR, False, {}),
        (422, _B422, {}, E.VALIDATION_ERROR, False, {"detail": "body.q: req; r"}),
        (429, _B429, {"retry-after": "12"}, E.RATE_LIMITED, True, {"retry_after_s": 12}),
        (500, {"detail": "boom"}, {}, E.SERVER_ERROR, True, {}),
        (502, {"detail": "upstream"}, {}, E.UPSTREAM_UNAVAILABLE, True, {}),
        (503, {"status": "degraded"}, {}, E.SERVICE_UNAVAILABLE, True, {"detail": "degraded"}),
        (302, None, {"location": "https://evil.test/s"}, E.TRANSPORT_ERROR, False, {}),
    ],
)
async def test_error_mapping_and_redaction(
    st: int, body: Any, hdrs: dict[str, str], code: E, retry: bool, extra: dict[str, Any]
) -> None:
    def h(_req: httpx.Request) -> httpx.Response:
        return _R(st, headers=hdrs, **({} if body is None else {"json": body}))

    async with _mk(h, bearer_token=SecretStr("jwt-ok")) as c:
        with pytest.raises(PolywebClientError) as ei:
            await c.request_json("GET", "/err")
        p = ei.value.payload
        assert (p.code, p.status_code, p.retryable) == (code, st, retry)
        assert all(getattr(p, k) == v for k, v in extra.items())
        bad_s = ("eyJsec", "eyJaaa", "fs_live_abc", "evil.test", "sec")
        assert not any(s in p.detail for s in bad_s)


async def test_transport_path_header_injected_client_and_cause_guards() -> None:
    seen: list[tuple[str, list[str], str | None]] = []

    def h(req: httpx.Request) -> httpx.Response:
        seen.append(
            (str(req.url), req.headers.get_list("authorization"), req.headers.get("accept"))
        )
        p = req.url.path
        if p == "/to":
            raise httpx.ReadTimeout("timed out", request=req)
        if p == "/net":
            raise httpx.ConnectError("Bearer leaked123", request=req)
        m = {"/bad": _R(200, text="Bearer secret_in_bad_json"), "/ok": _R(200, json={"ok": 1})}
        m["/users/me"] = _R(200, json={"email": "bad_schema_secret"})
        return m.get(p, _R(307, headers={"Location": "https://x.test"}))

    for bad_tok in ("", "  ", "a b", "tok\n"):
        with pytest.raises(ValueError):
            PolywebApiClient("https://a.test", bearer_token=SecretStr(bad_tok))
    with pytest.raises(ValueError):
        PolywebApiClient("http://remote.example.com")
    ext = httpx.AsyncClient(base_url="https://wrong.test", transport=httpx.MockTransport(h))
    c = PolywebApiClient("https://right.test", client=ext, bearer_token=SecretStr("jwt-1"))
    async with ext, c:
        res = await c.request_json("GET", "/ok", headers={"authorization": "Bearer spoof"})
        assert res == {"ok": 1}
        assert seen[0] == ("https://right.test/ok", ["Bearer jwt-1"], "application/json")
        for fn, exp_code in (
            (lambda: c.request_json("GET", "/redir"), E.TRANSPORT_ERROR),
            (lambda: c.request_json("GET", "/bad"), E.INVALID_RESPONSE),
            (lambda: c.request_json("GET", "/to"), E.TRANSPORT_ERROR),
            (lambda: c.request_json("GET", "/net"), E.TRANSPORT_ERROR),
            (c.whoami, E.INVALID_RESPONSE),
        ):
            with pytest.raises(PolywebClientError) as e2:
                await fn()
            tb = "".join(traceback.format_exception(e2.value))
            leaks = ("leaked123", "secret_in_bad_json", "bad_schema_secret", "jwt-1")
            assert e2.value.payload.code is exp_code and e2.value.__cause__ is None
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
    red = redact_secrets("xfs_live_k1 eyJaaa.bbb.ccc Bearer z")
    assert red == "x[REDACTED] [REDACTED] Bearer [REDACTED]"


async def test_fs_live_admin_fence_and_direct_bearer_isolation(tmp_path: Path) -> None:
    calls: list[str] = []

    def h(req: httpx.Request) -> httpx.Response:
        calls.append(req.url.path)
        return _R(401, json={"detail": "unauth"})

    store = creds.FileCredentialStore(tmp_path / "cfg")
    store.save_session("default", _sess("jwt", "ref", key="fs_live_prof"))
    for kw in (
        {"bearer_token": SecretStr("  fs_live_direct  ")},
        {"environ": {creds.ENV_ADMIN_TOKEN: "fs_live_env_admin"}},
        {"prefer_api_key": True, "environ": {creds.ENV_API_KEY: "fs_live_env_key"}},
        {"prefer_api_key": True, "credential_store": store, "environ": {}},
    ):
        async with _mk(h, **kw) as c:
            with pytest.raises(PolywebClientError, match="project API keys") as err:
                await c.whoami()
            assert err.value.payload.code is E.UNAUTHENTICATED and calls == []
    async with _mk(h, bearer_token=SecretStr("human-jwt"), credential_store=store) as direct:
        with pytest.raises(PolywebClientError) as err:
            await direct.whoami()
        assert err.value.payload.status_code == 401 and calls == ["/users/me"]
        with pytest.raises(PolywebClientError):
            await direct.refresh()


async def test_health_login_whoami_system_access_and_logout(tmp_path: Path) -> None:
    seen: list[tuple[str, str | None]] = []
    state = {"mode": "ok"}
    sys_acc = {"rollout_state": "strict", "permissions": ["system.settings.read"]}
    routes = {"/health": {"status": "ok"}, "/health/ready": {"status": "ready"}, "/users/me": _USER}
    routes["/api/v1/system/access"] = sys_acc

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
        assert (await c.system_access()).permissions == ["system.settings.read"]
        for m in ("ok", "refresh_ok", "refresh_401"):
            state["mode"] = m
            await c.login("a@b.test", "pw")
            await c.logout()
            s = store.load_session("default")
            assert s and s.access_token is None and s.api_key == SecretStr("fs_live_keep")
        await c.login("a@b.test", "pw")
    state["mode"] = "ok"
    async with _mk(h, credential_store=store, environ={creds.ENV_ADMIN_TOKEN: "env-jwt"}) as env_c:
        await env_c.logout()
        assert (s := store.load_session("default")) and s.access_token == SecretStr("acc-1")
    assert [auth for _, auth in seen[:3]] == [None, None, None]


async def test_refresh_proactive_reactive_cas_stale_and_cancel(tmp_path: Path) -> None:
    seen_ref: list[str] = []
    rok = True

    async def h(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/auth/jwt/refresh":
            assert "origin" not in req.headers and "cookie" not in req.headers
            seen_ref.append(req.headers["authorization"])
            if not rok:
                return _R(401)
            await asyncio.sleep(0.02)
            i = len(seen_ref)
            return _R(200, json=_tok(f"a-{i}", f"r-{i}"))
        if req.url.path == "/users/me":
            auth = req.headers.get("authorization")
            if auth == "Bearer stale-trig":
                store.save_session("default", _sess("e", "r-disk-exp", exp_s=-5, key="fs_live_ok"))
                return _R(401)
            ok = auth in {"Bearer a-1", "Bearer a-2", "Bearer a-3"}
            return _R(200, json=_USER) if ok else _R(401)
        return _R(404)

    store = creds.FileCredentialStore(tmp_path / "cfg")
    store.save_session("default", _sess("exp", "r0", exp_s=10, key="fs_live_ok"))
    c1, c2 = _mk(h, credential_store=store, environ={}), _mk(h, credential_store=store, environ={})
    async with c1, c2:
        assert (await c1.whoami()).email == "admin@example.com" and seen_ref == ["Bearer r0"]
        store.save_session("default", _sess("stale", "r-1", key="fs_live_ok"))
        u1, u2 = await asyncio.gather(c1.whoami(), c2.whoami())
        assert u1.email == u2.email == "admin@example.com"
        assert seen_ref == ["Bearer r0", "Bearer r-1"]
        store.save_session("default", _sess("stale-trig", "r-old", key="fs_live_ok"))
        assert (await c1.whoami()).email == "admin@example.com"
        assert seen_ref == ["Bearer r0", "Bearer r-1", "Bearer r-disk-exp"]
        rok = False
        store.save_session("default", _sess("dead", "revoked", key="fs_live_ok"))
        with pytest.raises(PolywebClientError) as err:
            await c1.whoami()
        assert err.value.payload.code is E.UNAUTHENTICATED
        s = store.load_session("default")
        assert s and s.access_token is None and s.api_key == SecretStr("fs_live_ok")
        if os.name == "posix" and fcntl is not None:
            fd = os.open(store.lock_path, os.O_RDWR | os.O_CREAT, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                task = asyncio.create_task(c1.refresh())
                await asyncio.sleep(0.03)
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            finally:
                os.close(fd)
            await asyncio.sleep(0.05)
            with os.fdopen(os.open(store.lock_path, os.O_RDWR), "rb") as pf:
                fcntl.flock(pf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


async def test_search_fetch_execution_mode_deadline_and_aliases(tmp_path: Path) -> None:
    seen: list[tuple[str, str, str | None, dict[str, Any]]] = []

    def h(req: httpx.Request) -> httpx.Response:
        b = json.loads(req.content.decode())
        dl = req.headers.get("x-polyweb-deadline-ms")
        seen.append((req.url.path, req.headers["authorization"], dl, b))
        if req.url.path == "/search":
            return _R(200, json={"query": b["query"], "results": [], "provider": "exa"})
        doc = {"url": b["url"], "content": "hello", "fetched_at": _NOW.isoformat()}
        return _R(200, json={"provider": "firecrawl", "document": doc})

    store = creds.FileCredentialStore(tmp_path / "cfg")
    store.save_session("default", _sess("jwt", key="fs_live_prof"))
    po = SearchProviderOptions(exa=ExaSearchOptions(type="fast"))
    sreq = SearchRequest(query="pw", provider_options=po)
    env = {creds.ENV_API_KEY: "fs_live_env"}
    async with _mk(h, credential_store=store, prefer_api_key=True, environ=env) as c:
        assert (await c.search(sreq, deadline_ms=1700000000123)).provider == "exa"
        for bad_dl in (0, -1, True):
            with pytest.raises(ValueError):
                await c.search(sreq, deadline_ms=bad_dl)
    async with _mk(h, credential_store=store, prefer_api_key=True, environ={}) as c:
        freq = FetchRequest.model_validate({"url": "https://a.test/p"})
        assert (await c.fetch(freq)).document.content == "hello"
    assert seen[0][:3] == ("/search", "Bearer fs_live_env", "1700000000123")
    assert "providerOptions" in seen[0][3] and "language" not in seen[0][3]
    assert seen[1][:3] == ("/fetch", "Bearer fs_live_prof", None)
