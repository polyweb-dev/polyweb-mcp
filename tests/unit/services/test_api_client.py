"""Unit tests for PolywebApiClient: auth modes, locked refresh CAS, and error mapping."""

import asyncio
import json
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
from polyweb.services.api_client import PolywebApiClient, PolywebClientError, redact_secrets

_NOW = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)
_USER = {"id": str(uuid4()), "email": "admin@example.com", "is_active": True, "is_verified": True}


def _tok(a: str, r: str) -> dict[str, Any]:
    return {"access_token": a, "refresh_token": r, "expires_in": 900, "refresh_expires_in": 3600}


def _sess(
    a: str | None = None, r: str | None = None, *, exp_s: int = 600, key: str | None = None
) -> StoredSession:
    return StoredSession(
        access_token=SecretStr(a) if a else None,
        refresh_token=SecretStr(r) if r else None,
        access_expires_at=_NOW + timedelta(seconds=exp_s) if a else None,
        api_key=SecretStr(key) if key else None,
    )


def _mk(
    h: Callable[[httpx.Request], Any], *, url: str = "https://api.example.com", **kw: Any
) -> PolywebApiClient:
    kw.setdefault("clock", lambda: _NOW)
    return PolywebApiClient(url, transport=httpx.MockTransport(h), **kw)


_B401 = {"detail": "bad Bearer eyJsec"}
_B402 = {"detail": {"code": "cap", "message": "hit", "provider": "exa"}}
_B409 = {"detail": {"code": "dup", "message": "exists"}}
_B422 = {"detail": [{"loc": ["body", "q"], "msg": "req", "input": "sec"}]}
_B429 = {"detail": "slow fs_live_abc"}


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
        (422, _B422, {}, E.VALIDATION_ERROR, False, {}),
        (429, _B429, {"retry-after": "12"}, E.RATE_LIMITED, True, {"retry_after_s": 12}),
        (500, {"detail": "boom"}, {}, E.SERVER_ERROR, True, {}),
        (502, {"detail": "upstream"}, {}, E.UPSTREAM_UNAVAILABLE, True, {}),
        (503, {"detail": "down"}, {}, E.SERVICE_UNAVAILABLE, True, {}),
        (302, None, {"location": "https://evil.test/s"}, E.TRANSPORT_ERROR, False, {}),
    ],
)
async def test_error_mapping_and_redaction(
    st: int, body: Any, hdrs: dict[str, str], code: E, retry: bool, extra: dict[str, Any]
) -> None:
    def h(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(st, headers=hdrs, **({} if body is None else {"json": body}))

    async with _mk(h, bearer_token=SecretStr("jwt-ok")) as c:
        with pytest.raises(PolywebClientError) as ei:
            await c.request_json("GET", "/err")
        p = ei.value.payload
        assert (p.code, p.status_code, p.retryable) == (code, st, retry)
        for k, v in extra.items():
            assert getattr(p, k) == v
        for sec in ("eyJsec", "fs_live_abc", "evil.test", "sec"):
            assert sec not in p.detail
        if st == 422:
            assert "body.q: req" in p.detail


async def test_transport_guards_redirects_and_https() -> None:
    calls = 0

    def h(req: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if req.url.path == "/bad":
            return httpx.Response(200, text="not-json")
        if req.url.path == "/to":
            raise httpx.ReadTimeout("timed out", request=req)
        if req.url.path == "/net":
            raise httpx.ConnectError("Bearer leaked123", request=req)
        return httpx.Response(307, headers={"Location": "https://attacker.test/steal"})

    with pytest.raises(ValueError):
        PolywebApiClient("http://remote.example.com")
    opts = {"url": "http://r.test", "allow_insecure_http": True, "bearer_token": SecretStr("j")}
    async with _mk(h, **opts) as c:
        for path, exp_code in [
            ("/redir", E.TRANSPORT_ERROR),
            ("/bad", E.INVALID_RESPONSE),
            ("/to", E.TRANSPORT_ERROR),
            ("/net", E.TRANSPORT_ERROR),
        ]:
            with pytest.raises(PolywebClientError) as e2:
                await c.request_json("GET", path)
            assert e2.value.payload.code is exp_code and "leaked123" not in e2.value.payload.detail
        assert calls == 4
        for bad_path in ("https://evil.test/x", "//evil.test/x", "/a\nb"):
            with pytest.raises(ValueError):
                await c.request_json("GET", bad_path)
    assert redact_secrets("Bearer tok1 fs_live_k123") == "Bearer [REDACTED] [REDACTED]"


async def test_fs_live_admin_fence_and_direct_bearer_isolation(tmp_path: Path) -> None:
    calls: list[str] = []

    def h(req: httpx.Request) -> httpx.Response:
        calls.append(req.url.path)
        return httpx.Response(401, json={"detail": "unauth"})

    store = creds.FileCredentialStore(tmp_path / "cfg")
    store.save_session("default", _sess("jwt", "ref", key="fs_live_prof"))
    for kw in [
        {"bearer_token": SecretStr("fs_live_direct")},
        {"environ": {creds.ENV_ADMIN_TOKEN: "fs_live_env_admin"}},
        {"prefer_api_key": True, "environ": {creds.ENV_API_KEY: "fs_live_env_key"}},
        {"prefer_api_key": True, "credential_store": store, "environ": {}},
    ]:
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
    logout_st = 204

    def h(req: httpx.Request) -> httpx.Response:
        seen.append((req.url.path, req.headers.get("authorization")))
        routes = {
            "/health": {"status": "ok"},
            "/health/ready": {"status": "ready"},
            "/users/me": _USER,
            "/api/v1/system/access": {
                "rollout_state": "strict",
                "permissions": ["system.settings.read"],
            },
        }
        if req.url.path in routes:
            return httpx.Response(200, json=routes[req.url.path])
        if req.url.path == "/auth/jwt/login":
            assert parse_qs(req.content.decode()) == {"username": ["a@b.test"], "password": ["pw"]}
            return httpx.Response(200, json=_tok("acc-1", "ref-1"))
        return httpx.Response(logout_st if req.url.path == "/auth/jwt/logout" else 404)

    store = creds.FileCredentialStore(tmp_path / "cfg")
    store.save_session("default", _sess(key="fs_live_keep"))
    async with _mk(h, credential_store=store, environ={}) as c:
        assert await c.health() == {"status": "ok"} and await c.ready() == {"status": "ready"}
        assert (await c.login("a@b.test", "pw")).access_token.get_secret_value() == "acc-1"
        assert (await c.whoami()).email == "admin@example.com"
        assert (await c.system_access()).permissions == ["system.settings.read"]
        await c.logout()
        s = store.load_session("default")
        assert s and s.access_token is None and s.api_key == SecretStr("fs_live_keep")
        await c.login("a@b.test", "pw")
        logout_st = 401
        await c.logout()
        assert (s2 := store.load_session("default")) and s2.access_token is None
    assert [auth for _, auth in seen[:3]] == [None, None, None]


async def test_proactive_reactive_refresh_and_revoked_cleanup(tmp_path: Path) -> None:
    rc, mc, rok = 0, 0, True

    def h(req: httpx.Request) -> httpx.Response:
        nonlocal rc, mc
        if req.url.path == "/auth/jwt/refresh":
            rc += 1
            return (
                httpx.Response(200, json=_tok(f"a-{rc}", f"r-{rc}")) if rok else httpx.Response(401)
            )
        if req.url.path == "/users/me":
            mc += 1
            ok = req.headers.get("authorization") in {"Bearer a-1", "Bearer a-2"}
            return httpx.Response(200, json=_USER) if ok else httpx.Response(401)
        return httpx.Response(404)

    store = creds.FileCredentialStore(tmp_path / "cfg")
    store.save_session("default", _sess("exp", "r0", exp_s=10, key="fs_live_ok"))
    async with _mk(h, credential_store=store, environ={}) as c:
        assert (await c.whoami()).email == "admin@example.com" and (rc, mc) == (1, 1)
        store.save_session("default", _sess("stale", "r-1", key="fs_live_ok"))
        assert (await c.whoami()).email == "admin@example.com" and (rc, mc) == (2, 3)
        rok = False
        store.save_session("default", _sess("dead", "revoked", key="fs_live_ok"))
        with pytest.raises(PolywebClientError) as err:
            await c.whoami()
        assert err.value.payload.code is E.UNAUTHENTICATED
        cleaned = store.load_session("default")
        assert (
            cleaned and cleaned.access_token is None and cleaned.api_key == SecretStr("fs_live_ok")
        )


async def test_concurrent_refresh_cas_and_explicit_refresh(tmp_path: Path) -> None:
    seen_refresh: list[str] = []

    async def h(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/auth/jwt/refresh":
            seen_refresh.append(req.headers["authorization"])
            await asyncio.sleep(0.02)
            idx = len(seen_refresh)
            return httpx.Response(200, json=_tok(f"acc-new-{idx}", f"ref-new-{idx}"))
        if req.url.path == "/users/me":
            ok = req.headers.get("authorization") == "Bearer acc-new-1"
            return httpx.Response(200, json=_USER) if ok else httpx.Response(401)
        return httpx.Response(404)

    store = creds.FileCredentialStore(tmp_path / "cfg")
    store.save_session("default", _sess("acc-0", "ref-0"))
    async with (
        _mk(h, credential_store=store, environ={}) as c1,
        _mk(h, credential_store=store, environ={}) as c2,
    ):
        u1, u2 = await asyncio.gather(c1.whoami(), c2.whoami())
        assert u1.email == u2.email == "admin@example.com" and seen_refresh == ["Bearer ref-0"]
        assert (await c1.refresh()).refresh_token.get_secret_value() == "ref-new-2"
        assert seen_refresh == ["Bearer ref-0", "Bearer ref-new-1"]


async def test_search_fetch_execution_mode_and_deadline(tmp_path: Path) -> None:
    seen: list[tuple[str, str, str | None]] = []

    def h(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode())
        dl = req.headers.get("x-polyweb-deadline-ms")
        seen.append((req.url.path, req.headers["authorization"], dl))
        if req.url.path == "/search":
            return httpx.Response(
                200, json={"query": body["query"], "results": [], "provider": "exa"}
            )
        doc = {"url": body["url"], "content": "hello", "fetched_at": _NOW.isoformat()}
        return httpx.Response(200, json={"provider": "firecrawl", "document": doc})

    store = creds.FileCredentialStore(tmp_path / "cfg")
    store.save_session("default", _sess("jwt", key="fs_live_prof"))
    env_k = {creds.ENV_API_KEY: "fs_live_env"}
    async with _mk(h, credential_store=store, prefer_api_key=True, environ=env_k) as c:
        assert (
            await c.search(SearchRequest(query="pw"), deadline_ms=1700000000123)
        ).provider == "exa"
    async with _mk(h, credential_store=store, prefer_api_key=True, environ={}) as c:
        req = FetchRequest.model_validate({"url": "https://example.com/p"})
        assert (await c.fetch(req)).document.content == "hello"
    assert seen == [
        ("/search", "Bearer fs_live_env", "1700000000123"),
        ("/fetch", "Bearer fs_live_prof", None),
    ]
