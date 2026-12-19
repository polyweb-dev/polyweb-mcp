"""Unit tests for enterprise storage probe drivers and OTLP/SQLite/Vector probe helpers."""

from __future__ import annotations

import sqlite3
import ssl
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

import httpx
import pytest
from pydantic import SecretStr

from polyweb.infrastructure.secrets import AsyncSecretStore
from polyweb.models import cache as cm
from polyweb.models import cache_admin as ca
from polyweb.models import settings as sm
from polyweb.models import storage_admin as sa
from polyweb.models.users import UserPrincipal
from polyweb.persistence.storage import SQLiteRepository
from polyweb.services import storage_admin_probes as sap

_UID = uuid4()
_ADMIN = UserPrincipal(id=_UID, email="a@x.io", session_id=_UID, is_active=True, is_verified=True)
_NOW = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)


def test_scrub_storage_error_redacts_dsns_and_secrets() -> None:
    raw = "connect failed for postgresql://u:pw1@db.internal:5432/prod token=secret-tok"
    cleaned = sap.scrub_storage_error(raw, secrets=("secret-tok", None))
    assert "[DSN]" in cleaned
    assert "pw1" not in cleaned
    assert "secret-tok" not in cleaned


@pytest.mark.asyncio
async def test_default_sql_probe_driver_mysql_ssl_timeout_cap_and_sqlite_hardening(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Verify PG/MySQL ssl_mode mapping, 10s timeout cap, and hardened SQLite probing."""
    seen: list[dict[str, Any]] = []
    disposed = 0

    class _FakeResult:
        def __init__(self, scalar: str | None = None, row: tuple[str] | None = None) -> None:
            self._scalar = scalar
            self._row = row

        def scalar_one_or_none(self) -> str | None:
            return self._scalar

        def first(self) -> tuple[str] | None:
            return self._row

    class _FakeConn:
        def __enter__(self) -> _FakeConn:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def execute(self, stmt: Any) -> _FakeResult:
            if "alembic_version" in str(stmt):
                return _FakeResult(row=("0021_head",))
            return _FakeResult(scalar="MySQL 8.0")

    class _FakeEngine:
        def connect(self) -> _FakeConn:
            return _FakeConn()

        def dispose(self) -> None:
            nonlocal disposed
            disposed += 1

    def _create_ok(url: Any, *, connect_args: dict[str, Any], pool_pre_ping: bool) -> _FakeEngine:
        seen.append({"url": str(url), "connect_args": connect_args, "ping": pool_pre_ping})
        return _FakeEngine()

    monkeypatch.setattr(sap, "create_engine", _create_ok)
    driver = sap.DefaultSqlProbeDriver()

    mysql_full = sa.SqlStorageConfig(
        engine="mysql",
        deployment_mode="cloud",
        host="mysql.example.com",
        database="polyweb",
        username="pw",
        ssl_mode="verify-full",
        connect_timeout_seconds=120,
    )
    res_full = await driver.probe(mysql_full, password="secret", expected_head="0021_head")
    assert res_full.reachable is True and disposed == 1
    assert seen[-1]["connect_args"]["connect_timeout"] == 10
    assert seen[-1]["connect_args"]["read_timeout"] == 10
    assert seen[-1]["connect_args"]["write_timeout"] == 10
    ctx_full = seen[-1]["connect_args"]["ssl"]
    assert isinstance(ctx_full, ssl.SSLContext)
    assert ctx_full.check_hostname is True
    assert ctx_full.verify_mode == ssl.CERT_REQUIRED

    await driver.probe(
        mysql_full.model_copy(update={"ssl_mode": "verify-ca"}), password=None, expected_head="h"
    )
    ctx_ca = seen[-1]["connect_args"]["ssl"]
    assert isinstance(ctx_ca, ssl.SSLContext) and ctx_ca.check_hostname is False
    assert ctx_ca.verify_mode == ssl.CERT_REQUIRED

    for mode in ("prefer", "require"):
        await driver.probe(
            mysql_full.model_copy(update={"ssl_mode": mode}), password=None, expected_head="h"
        )
        ctx_req = seen[-1]["connect_args"]["ssl"]
        assert isinstance(ctx_req, ssl.SSLContext) and ctx_req.verify_mode == ssl.CERT_NONE

    await driver.probe(
        mysql_full.model_copy(update={"ssl_mode": "disable"}), password=None, expected_head="h"
    )
    assert "ssl" not in seen[-1]["connect_args"]

    pg_cfg = sa.SqlStorageConfig(
        engine="postgresql",
        deployment_mode="cloud",
        host="pg.example.com",
        database="polyweb",
        username="pw",
        ssl_mode="verify-full",
        connect_timeout_seconds=90,
    )
    pg_res = await driver.probe(pg_cfg, password="secret", expected_head="0021_head")
    assert pg_res.reachable is True
    assert seen[-1]["connect_args"] == {
        "connect_timeout": 10,
        "sslmode": "verify-full",
        "options": "-c statement_timeout=10000",
    }

    # SSRF / missing-host / libpq multi-host rejection before create_engine is called.
    before = len(seen)
    for bad_host in (
        None,
        "",
        "127.0.0.1",
        "169.254.169.254",
        "metadata.google.internal",
        "169.254.169.254,a",
        ",169.254.169.254",
        "pg.example.com,",
        "pg.example.com,127.0.0.1",
        "pg.example.com;sslmode=disable",
        "pg.example.com 127.0.0.1",
        "[127.0.0.1]",
        "[not-an-ip]",
        "fe80::1%eth0",
        "a..b.example.com",
        "-bad.example.com",
        "pg.example.com\n",
    ):
        blocked = await driver.probe(
            pg_cfg.model_copy(update={"host": bad_host}), password="pw-secret", expected_head="h"
        )
        assert blocked.reachable is False and "pw-secret" not in (blocked.error or "")
    assert len(seen) == before

    priv_driver = sap.DefaultSqlProbeDriver(allow_private=True)
    priv_blocked = await priv_driver.probe(
        pg_cfg.model_copy(update={"host": "169.254.169.254,a"}),
        password="pw-secret",
        expected_head="h",
    )
    assert priv_blocked.reachable is False and "pw-secret" not in (priv_blocked.error or "")
    assert len(seen) == before

    priv_ok = await priv_driver.probe(
        pg_cfg.model_copy(update={"host": "127.0.0.1"}), password=None, expected_head="h"
    )
    assert priv_ok.reachable is True
    priv_v6 = await priv_driver.probe(
        pg_cfg.model_copy(update={"host": "[::1]"}), password=None, expected_head="h"
    )
    assert priv_v6.reachable is True

    class _FailEngine(_FakeEngine):
        def connect(self) -> _FakeConn:
            raise RuntimeError("connect postgresql://pw:pw-secret@pg.example.com/db pw-secret")

    monkeypatch.setattr(sap, "create_engine", lambda *_a, **_kw: _FailEngine())
    fail_res = await driver.probe(pg_cfg, password="pw-secret", expected_head="0021_head")
    assert fail_res.reachable is False and fail_res.error is not None
    assert "[DSN]" in fail_res.error and "pw-secret" not in fail_res.error

    def _missing(*_a: object, **_kw: object) -> None:
        raise ImportError("libpq missing")

    monkeypatch.setattr(sap, "create_engine", _missing)
    miss = await driver.probe(mysql_full, password=None, expected_head="0021_head")
    assert miss.reachable is False and "mysql+pymysql" in (miss.error or "")

    def _bad_engine(*_a: object, **_kw: object) -> None:
        raise ValueError("bad engine arg pw-secret")

    monkeypatch.setattr(sap, "create_engine", _bad_engine)
    bad_eng = await driver.probe(mysql_full, password="pw-secret", expected_head="0021_head")
    assert bad_eng.reachable is False and "pw-secret" not in (bad_eng.error or "")

    for bad_path in (
        ":memory:",
        "file:evil.db?mode=rwc",
        str(tmp_path / "poly.db-wal"),
        str(tmp_path / "poly.db-shm"),
        str(tmp_path),
        str(tmp_path / "missing.db"),
    ):
        bad_res = sap.probe_sqlite_file(bad_path)
        assert bad_res.reachable is False
        assert bad_res.error == "SQLite database file is unavailable"
        assert str(tmp_path) not in bad_res.error

    corrupt_db = tmp_path / "corrupt.db"
    corrupt_db.write_bytes(b"not a valid sqlite file")
    assert sap.probe_sqlite_file(corrupt_db).reachable is False

    real_db = tmp_path / "probe.db"
    with closing(sqlite3.connect(real_db)) as conn:
        conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
        conn.execute("INSERT INTO alembic_version (version_num) VALUES ('0021_head')")
        conn.commit()
    ok_sqlite = sap.probe_sqlite_file(real_db)
    assert ok_sqlite.reachable is True
    assert ok_sqlite.permissions_ok is True
    assert ok_sqlite.alembic_revision == "0021_head"

    sqlite_driver = sap.DefaultSqlProbeDriver(active_sqlite_path=real_db)
    via_default = await sqlite_driver.probe(
        sa.SqlStorageConfig(engine="sqlite", database="polyweb.db"),
        password=None,
        expected_head="0021_head",
    )
    assert via_default.reachable is True and via_default.alembic_revision == "0021_head"


@pytest.mark.asyncio
async def test_probe_otlp_http_no_redirect_and_grpc_tls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen_urls: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        if "redir" in str(request.url):
            return httpx.Response(302, headers={"Location": "http://169.254.169.254/latest"})
        if "fail" in str(request.url):
            raise httpx.ConnectError("refused")
        return httpx.Response(200)

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as cli:
        ok, status_ok, err_ok, mode_ok = await sap.probe_otlp(
            "https://otlp.example.com", "otlp_http", {"X-API-Key": "k"}, cli
        )
        assert (ok, status_ok, err_ok, mode_ok) == (True, 200, None, None)
        assert seen_urls[-1] == "https://otlp.example.com/v1/traces"

        ok_sl, status_sl, err_sl, _ = await sap.probe_otlp(
            "https://otlp.example.com/v1/traces/", "otlp_http", {}, cli
        )
        assert (ok_sl, status_sl, err_sl) == (True, 200, None)
        assert seen_urls[-1] == "https://otlp.example.com/v1/traces"

        ok_r, status_r, err_r, _ = await sap.probe_otlp(
            "https://redir.example.com/v1/traces", "otlp_http", {}, cli
        )
        assert ok_r is False and status_r == 302 and err_r == "OTLP HTTP returned status 302"

        ok_e, status_e, err_e, _ = await sap.probe_otlp(
            "https://fail.example.com", "otlp_http", {}, cli
        )
        assert ok_e is False and status_e is None and "ConnectError" in (err_e or "")

        for bad_http in (
            "http://169.254.169.254/latest/meta-data",
            "http://127.0.0.1:4318",
            "ftp://otlp.example.com",
            "https://otlp.example.com:99999",
        ):
            ok_b, st_b, err_b, _ = await sap.probe_otlp(
                bad_http, "otlp_http", {}, cli, allow_private=False
            )
            assert ok_b is False and st_b is None and err_b is not None

    # Exercise http_client=None branch cleanly with a patched AsyncClient.
    orig_async_client = sap.httpx.AsyncClient
    monkeypatch.setattr(
        sap.httpx,
        "AsyncClient",
        lambda **kw: orig_async_client(transport=httpx.MockTransport(_handler), **kw),
    )
    ok_none, st_none, err_none = await sap.probe_otlp_http(
        "https://otlp.example.com/v1/logs/", {}, None
    )
    assert (ok_none, st_none, err_none) == (True, 200, None)
    assert seen_urls[-1] == "https://otlp.example.com/v1/logs"

    grpc_calls: list[dict[str, Any]] = []

    class _FakeWriter:
        def __init__(self, *, hang_close: bool = False) -> None:
            self.closed = False
            self._hang = hang_close

        def close(self) -> None:
            self.closed = True

        async def wait_closed(self) -> None:
            if self._hang:
                raise TimeoutError("close stalled")

    async def _fake_open_conn(
        host: str, port: int, *, ssl: Any = None, server_hostname: str | None = None
    ) -> tuple[object, _FakeWriter]:
        grpc_calls.append({"host": host, "port": port, "ssl": ssl, "sni": server_hostname})
        if host == "down.example.com":
            raise OSError("unreachable")
        return object(), _FakeWriter(hang_close=host == "hang.example.com")

    monkeypatch.setattr(sap.asyncio, "open_connection", _fake_open_conn)
    for bad_grpc in (
        "http://169.254.169.254:4317",
        "http://127.0.0.1:4317",
        "file:///etc/passwd",
        "ftp://grpc.example.com:4317",
        "http://:4317",
        "http://grpc.example.com:0",
        "http://grpc.example.com:99999",
    ):
        ok_bg, _, err_bg, _ = await sap.probe_otlp_grpc(bad_grpc, allow_private=False)
        assert ok_bg is False and err_bg is not None
    assert grpc_calls == []

    ok_tls, _, err_tls, mode_tls = await sap.probe_otlp(
        "https://grpc.example.com:4317", "otlp_grpc", {}, None
    )
    assert ok_tls is True and err_tls is None and mode_tls == "tls_connect"
    assert isinstance(grpc_calls[-1]["ssl"], ssl.SSLContext)
    assert grpc_calls[-1]["sni"] == "grpc.example.com"

    ok_hang, _, err_hang, _ = await sap.probe_otlp_grpc("https://hang.example.com:4317")
    assert ok_hang is True and err_hang is None

    ok_tcp, _, err_tcp, mode_tcp = await sap.probe_otlp(
        "http://127.0.0.1:4317", "otlp_grpc", {}, None, allow_private=True
    )
    assert ok_tcp is True and err_tcp is None and mode_tcp == "tcp_connect"
    assert grpc_calls[-1]["ssl"] is None and grpc_calls[-1]["sni"] is None

    ok_down, _, err_down, mode_down = await sap.probe_otlp(
        "https://down.example.com", "otlp_grpc", {}, None
    )
    assert ok_down is False and "OSError" in (err_down or "") and mode_down == "tls_connect"


@pytest.mark.asyncio
async def test_probe_vector_store_draft_clear_key_and_catalog_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    saved_cache = ca.CacheSystemConfigResponse(
        revision=1,
        config=sm.SystemCacheDefaults(
            backend=cm.CacheBackendKind.QDRANT,
            qdrant_url="https://qdrant.example.com",
            qdrant_collection="col_main",
        ),
        embedding_fingerprint="0123456789abcdef",
    )
    seen_probe_args: list[tuple[AsyncSecretStore | None, ca.CacheConnectionTestRequest]] = []
    probe_ok = True

    async def _get_cfg(*_a: object) -> ca.CacheSystemConfigResponse:
        return saved_cache

    async def _fake_probe(
        _repo: object,
        store: AsyncSecretStore | None,
        _principal: object,
        req: ca.CacheConnectionTestRequest,
        **_kw: object,
    ) -> ca.CacheConnectionTestResponse:
        seen_probe_args.append((store, req))
        return ca.CacheConnectionTestResponse(
            target=ca.CacheTestTarget.VECTOR_STORE,
            ok=probe_ok,
            latency_ms=1.2,
            detail="qdrant ok" if probe_ok else "qdrant down",
            tested_at=_NOW,
        )

    monkeypatch.setattr(sap.cs, "get_system_cache_config", _get_cfg)
    monkeypatch.setattr(sap.cap, "test_connection", _fake_probe)

    repo = cast(SQLiteRepository, object())
    store = cast(AsyncSecretStore, object())
    saved_vec = sa.VectorStorageConfig(engine="qdrant", endpoint_url="https://qdrant.example.com")

    ok_unsup, det_unsup, err_unsup = await sap.probe_vector_store(
        repo,
        store,
        _ADMIN,
        saved_vec,
        sa.VectorStorageUpdate(engine="pgvector"),
        allow_private=True,
        cache_db_path=None,
        http_client=None,
    )
    assert ok_unsup is False and det_unsup["status"] == "adapter_ready" and err_unsup is not None

    ok_no_url, _, err_no_url = await sap.probe_vector_store(
        repo,
        store,
        _ADMIN,
        saved_vec,
        sa.VectorStorageUpdate(engine="qdrant", endpoint_url=None),
        allow_private=True,
        cache_db_path=None,
        http_client=None,
    )
    assert ok_no_url is False and err_no_url == "Qdrant endpoint_url is required"

    ok_clr, det_clr, err_clr = await sap.probe_vector_store(
        repo,
        store,
        _ADMIN,
        saved_vec,
        sa.VectorStorageUpdate(clear_api_key=True, tls_verify=False, timeout_seconds=9.0),
        allow_private=True,
        cache_db_path=None,
        http_client=None,
    )
    assert ok_clr is True and err_clr is None
    assert det_clr["tls_verify"] is False and det_clr["timeout_seconds"] == 9.0
    assert det_clr["effective_collection_name"] == "col_main_0123456789abcdef"
    assert seen_probe_args[-1][0] is None and seen_probe_args[-1][1].qdrant_api_key is None

    ok_key, _, _ = await sap.probe_vector_store(
        repo,
        store,
        _ADMIN,
        saved_vec,
        sa.VectorStorageUpdate(api_key=SecretStr("sk-inline")),
        allow_private=True,
        cache_db_path=None,
        http_client=None,
    )
    assert ok_key is True and seen_probe_args[-1][0] is store
    assert seen_probe_args[-1][1].qdrant_api_key is not None

    ok_sqlite, det_sqlite, err_sqlite = await sap.probe_vector_store(
        repo,
        store,
        _ADMIN,
        saved_vec,
        sa.VectorStorageUpdate(engine="sqlite"),
        allow_private=True,
        cache_db_path=None,
        http_client=None,
    )
    assert ok_sqlite is True and err_sqlite is None
    assert det_sqlite["effective_collection_name"] is None

    probe_ok = False
    ok_fail, _, err_fail = await sap.probe_vector_store(
        repo,
        store,
        _ADMIN,
        saved_vec,
        None,
        allow_private=True,
        cache_db_path=None,
        http_client=None,
    )
    assert ok_fail is False and err_fail == "qdrant down"
