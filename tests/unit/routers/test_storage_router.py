"""Unit tests for the system storage HTTP router and SecretSafeRoute scrubbing."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI, Request

from polyweb.models import projects as pm
from polyweb.models import storage_admin as sa
from polyweb.models.users import UserPrincipal
from polyweb.persistence.storage import SQLiteRepository
from polyweb.routers import api
from polyweb.routers import storage as sr
from polyweb.services import settings as ss
from polyweb.services import storage_admin as svc
from polyweb.services.authorization import AuthorizationDenied

_NOW = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
_BASE = "/api/v1/system/storage"
_ADMIN = UserPrincipal(
    id=uuid4(), email="admin@x.io", session_id=uuid4(), is_active=True, is_verified=True
)
_DENIED = AuthorizationDenied(
    pm.AuthorizationDecision(
        allowed=False,
        required_permission=pm.PermissionAction.SYSTEM_SETTINGS_WRITE,
        scope_type=pm.ScopeType.SYSTEM,
    )
)
_CFG_RESP = sa.StorageConfigResponse(
    revision=1,
    sql=sa.SqlStorageView(),
    vector=sa.VectorStorageView(),
    otel=sa.OtelStorageView(),
)
_PROBE_RESP = sa.StorageTestConnectionResponse(
    ok=True,
    pillar="sql",
    latency_ms=3.5,
    details={"engine": "sqlite", "reachable": True},
    error=None,
    tested_at=_NOW,
)


class _StubRepo(SQLiteRepository):
    def __init__(self, *, raise_db_path: bool = False) -> None:
        self._p = None
        self._raise_db_path = raise_db_path

    @property
    def database_path(self) -> Any:
        if self._raise_db_path:
            raise ValueError("SQLiteRepository requires a file-backed database")
        return self._p


def _app(actor: object = _ADMIN) -> FastAPI:
    app = FastAPI()
    app.state.repository = _StubRepo()
    app.state.secret_store = None
    app.state.cache = None

    @app.middleware("http")
    async def _mw(req: Request, nxt: Any) -> Any:
        if actor is not None:
            req.state.user = actor
        return await nxt(req)

    sr.register_storage_routes(app)
    return app


def _client(app: FastAPI) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


@pytest.mark.asyncio
async def test_storage_routes_mounted_and_auth_enforced() -> None:
    schema = api.create_app([]).openapi()
    assert f"{_BASE}/config" in schema["paths"]
    assert f"{_BASE}/test-connection" in schema["paths"]

    async with _client(_app(actor=None)) as cli:
        assert (await cli.get(f"{_BASE}/config")).status_code == 401
        assert (
            await cli.put(f"{_BASE}/config", json={"expected_revision": 0, "sql": {}})
        ).status_code == 401
        assert (
            await cli.post(f"{_BASE}/test-connection", json={"pillar": "sql"})
        ).status_code == 401


@pytest.mark.asyncio
async def test_storage_routes_crud_probe_and_error_mapping(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _StubService:
        def __init__(self, _repo: object, _store: object) -> None:
            pass

        async def get_config(
            self, _p: UserPrincipal, *, allow_private: bool = False
        ) -> sa.StorageConfigResponse:
            return _CFG_RESP.model_copy(update={"allow_private_endpoints": allow_private})

        async def update_config(
            self, _p: UserPrincipal, body: sa.StorageConfigUpdate, **_kw: object
        ) -> sa.StorageConfigResponse:
            if body.expected_revision == 99:
                raise ss.SettingsRevisionConflict()
            if body.expected_revision == 77:
                raise ValueError("bad postgresql://u:raw-secret-77@db.io/app raw-secret-77")
            if body.expected_revision == 88:
                raise ss.SettingsValidationError(
                    "bad postgresql://u:raw-secret-88@db.io/app raw-secret-88"
                )
            return _CFG_RESP.model_copy(update={"revision": body.expected_revision + 1})

        async def test_connection(
            self, _p: UserPrincipal, _body: sa.StorageTestConnectionRequest, **kw: object
        ) -> sa.StorageTestConnectionResponse:
            seen_probe_kw.append(kw)
            return _PROBE_RESP

    seen_probe_kw: list[dict[str, object]] = []
    monkeypatch.setattr(svc, "StorageAdminService", _StubService)
    app = _app()
    storage_client = httpx.AsyncClient()
    cache_client = httpx.AsyncClient()
    fake_driver = object()
    app.state.storage_http_client = storage_client
    app.state.cache_http_client = cache_client
    app.state.storage_sql_probe_driver = fake_driver
    try:
        async with _client(app) as cli:
            r_get = await cli.get(f"{_BASE}/config")
            assert r_get.status_code == 200 and r_get.json()["revision"] == 1
            r_put = await cli.put(f"{_BASE}/config", json={"expected_revision": 1, "sql": {}})
            assert r_put.status_code == 200 and r_put.json()["revision"] == 2
            r_conflict = await cli.put(f"{_BASE}/config", json={"expected_revision": 99, "sql": {}})
            assert r_conflict.status_code == 409
            for rev, secret_tok in ((77, "raw-secret-77"), (88, "raw-secret-88")):
                r_val = await cli.put(
                    f"{_BASE}/config",
                    json={
                        "expected_revision": rev,
                        "expected_cache_revision": 0,
                        "sql": {"password": secret_tok},
                        "vector": {"api_key": "vec-secret-77"},
                        "otel": {"api_key": "otel-secret-77", "auth_headers": "X-Tok: hdr-77"},
                    },
                )
                assert r_val.status_code == 422
                assert secret_tok not in r_val.text
                assert "[DSN]" in r_val.text
            r_probe = await cli.post(f"{_BASE}/test-connection", json={"pillar": "sql"})
            assert r_probe.status_code == 200 and r_probe.json()["ok"] is True
            assert seen_probe_kw[-1]["http_client"] is storage_client
            assert seen_probe_kw[-1]["sql_driver"] is fake_driver
            assert seen_probe_kw[-1]["cache_db_path"] is None

            # Repo whose database_path raises ValueError must never crash /test-connection.
            app.state.repository = _StubRepo(raise_db_path=True)
            for pillar in ("sql", "otel", "vector"):
                r_mem = await cli.post(f"{_BASE}/test-connection", json={"pillar": pillar})
                assert r_mem.status_code == 200
                assert seen_probe_kw[-1]["cache_db_path"] is None

            # Missing repository returns 503.
            app.state.repository = None
            assert (await cli.get(f"{_BASE}/config")).status_code == 503
    finally:
        await storage_client.aclose()
        await cache_client.aclose()

    class _DeniedService(_StubService):
        async def get_config(
            self, _p: UserPrincipal, *, allow_private: bool = False
        ) -> sa.StorageConfigResponse:
            del allow_private
            raise _DENIED

    monkeypatch.setattr(svc, "StorageAdminService", _DeniedService)
    async with _client(_app()) as cli:
        assert (await cli.get(f"{_BASE}/config")).status_code == 403

    class _CorruptService(_StubService):
        async def get_config(
            self, _p: UserPrincipal, *, allow_private: bool = False
        ) -> sa.StorageConfigResponse:
            del allow_private
            raise ss.SettingsCorrupt("corrupt storage settings")

    monkeypatch.setattr(svc, "StorageAdminService", _CorruptService)
    async with _client(_app()) as cli:
        r_corrupt = await cli.get(f"{_BASE}/config")
        assert r_corrupt.status_code == 500
        assert "corrupt" in r_corrupt.text


@pytest.mark.asyncio
async def test_secret_safe_route_scrubs_storage_secrets_on_422() -> None:
    payload = {
        "expected_revision": "not-an-int",
        "sql": {
            "dsn": "postgresql://u:super-dsn-secret@db.io/app",
            "password": "super-sql-password",
        },
        "vector": {"api_key": "super-vec-apikey"},
        "otel": {"api_key": "super-otel-apikey", "auth_headers": "Authorization: Bearer tok-hdr"},
    }
    async with _client(_app()) as cli:
        resp = await cli.put(f"{_BASE}/config", json=payload)
        probe_resp = await cli.post(
            f"{_BASE}/test-connection",
            json={"pillar": "bad-pillar", "sql": payload["sql"], "otel": payload["otel"]},
        )
    for r in (resp, probe_resp):
        assert r.status_code == 422
        raw_body = r.text
        for secret in (
            "super-dsn-secret",
            "super-sql-password",
            "super-vec-apikey",
            "super-otel-apikey",
            "tok-hdr",
        ):
            assert secret not in raw_body
