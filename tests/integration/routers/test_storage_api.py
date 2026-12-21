"""Integration tests for enterprise storage admin against real SQLite + EncryptedDbSecretStore."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession

from polyweb.infrastructure.cryptography import MasterKey, SecretCodec
from polyweb.infrastructure.encrypted_store import (
    EncryptedDbSecretStore,
    PreEncryptedSecretSlot,
    SecretSlotConflict,
)
from polyweb.routers.auth import current_principal
from polyweb.routers.cache import register_cache_routes
from polyweb.routers.storage import register_storage_routes
from polyweb.services import cache_admin as cs
from tests.fixtures.alpha_fixtures import bootstrap_fresh_alpha
from tests.fixtures.auth import temp_principal

_STORAGE_BASE = "/api/v1/system/storage"
_CACHE_BASE = "/api/v1/system/cache"


def _make_app(
    repository: Any,
    vault: EncryptedDbSecretStore | None,
    principal: Any,
    *,
    allow_private: bool = True,
    http_client: httpx.AsyncClient | None = None,
) -> FastAPI:
    app = FastAPI()
    app.state.repository = repository
    app.state.secret_store = vault
    app.state.cache_allow_private_endpoints = allow_private
    app.state.cache_http_client = http_client
    app.dependency_overrides[current_principal] = lambda: principal
    register_cache_routes(app)
    register_storage_routes(app)
    return app


def _client(app: FastAPI) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


@pytest.mark.asyncio
async def test_storage_api_real_db_vault_cas_and_atomic_cache_sync(tmp_path: Path) -> None:
    boot = await bootstrap_fresh_alpha(tmp_path / "storage-api.db")
    vault = EncryptedDbSecretStore(boot.repository, SecretCodec(MasterKey(b"s" * 32)))
    admin = temp_principal(boot.admin_user)
    app = _make_app(boot.repository, vault, admin, allow_private=True)

    async with _client(app) as cli:
        # Initial GET reports active SQLite DB without restart_required.
        r0 = await cli.get(f"{_STORAGE_BASE}/config")
        assert r0.status_code == 200
        d0 = r0.json()
        assert d0["revision"] == 0
        assert d0["cache_revision"] == 0
        assert d0["allow_private_endpoints"] is True
        assert d0["sql"]["active_engine"] == "sqlite"
        assert d0["sql"]["restart_required"] is False

        # Modify /api/v1/system/cache/config first so we prove storage vector sync preserves it
        # and dual-revision CAS rejects a stale expected_cache_revision=0 with 409 Conflict.
        c0 = await cli.get(f"{_CACHE_BASE}/config")
        assert c0.status_code == 200
        cache_cfg = dict(c0.json()["config"])
        cache_cfg["embedding_model"] = "custom-embed-v2"
        c_put = await cli.put(
            f"{_CACHE_BASE}/config",
            json={"expected_revision": c0.json()["revision"], "config": cache_cfg},
        )
        assert c_put.status_code == 200
        stale_vec = await cli.put(
            f"{_STORAGE_BASE}/config",
            json={
                "expected_revision": 0,
                "expected_cache_revision": 0,
                "vector": {
                    "engine": "qdrant",
                    "endpoint_url": "https://qdrant.example.com",
                    "collection_name": "stale_col",
                },
            },
        )
        assert stale_vec.status_code == 409
        assert stale_vec.json()["detail"]["code"] == "SETTINGS_REVISION_CONFLICT"

        # PUT storage config updating all three pillars + vault slots atomically.
        r1 = await cli.put(
            f"{_STORAGE_BASE}/config",
            json={
                "expected_revision": 0,
                "expected_cache_revision": 1,
                "sql": {
                    "dsn": "postgresql://admin:pg-real-pw@pg.example.com:5432/prod?sslmode=require",
                    "pool_size": 24,
                },
                "vector": {
                    "engine": "qdrant",
                    "deployment_mode": "cloud",
                    "endpoint_url": "https://qdrant.example.com",
                    "collection_name": "enterprise_vec",
                    "api_key": "qd-real-key",
                },
                "otel": {
                    "mode": "dual",
                    "deployment_mode": "cloud",
                    "endpoint_url": "https://otlp.example.com",
                    "protocol": "otlp_http",
                    "api_key": "otel-real-key",
                    "auth_headers": "X-Tenant: acme-real",
                },
            },
        )
        assert r1.status_code == 200
        d1 = r1.json()
        assert d1["revision"] == 1
        assert d1["sql"]["password_configured"] is True
        assert d1["sql"]["restart_required"] is True
        assert "pg-real-pw" not in r1.text
        assert d1["vector"]["engine"] == "qdrant"
        assert d1["vector"]["api_key_configured"] is True
        assert d1["otel"]["api_key_configured"] is True
        assert d1["otel"]["auth_headers_configured"] is True

        # Verify encrypted vault slots exist and cache_admin preserved embedding_model.
        assert await vault.get("storage.sql_password.r1") == "pg-real-pw"
        assert await vault.get("storage.otel_api_key.r1") == "otel-real-key"
        c1 = await cli.get(f"{_CACHE_BASE}/config")
        assert c1.status_code == 200
        assert c1.json()["config"]["backend"] == "qdrant"
        assert c1.json()["config"]["qdrant_collection"] == "enterprise_vec"
        assert c1.json()["config"]["embedding_model"] == "custom-embed-v2"
        assert c1.json()["secrets"]["qdrant_configured"] is True

        # Partial OTel update preserves endpoint_url and vault secrets.
        r2 = await cli.put(
            f"{_STORAGE_BASE}/config",
            json={"expected_revision": 1, "otel": {"retention_days": 14}},
        )
        assert r2.status_code == 200
        d2 = r2.json()
        assert d2["otel"]["mode"] == "dual"
        assert d2["otel"]["endpoint_url"] == "https://otlp.example.com"
        assert d2["otel"]["retention_days"] == 14
        assert d2["otel"]["api_key_configured"] is True

        # Changing Qdrant endpoint origin without a new key tombstones the old vault slot.
        r3 = await cli.put(
            f"{_STORAGE_BASE}/config",
            json={
                "expected_revision": 2,
                "expected_cache_revision": 2,
                "vector": {
                    "engine": "qdrant",
                    "endpoint_url": "https://qdrant-next.example.com",
                },
            },
        )
        assert r3.status_code == 200
        assert r3.json()["vector"]["api_key_configured"] is False
        c3 = await cli.get(f"{_CACHE_BASE}/config")
        assert c3.status_code == 200
        assert c3.json()["secrets"]["qdrant_configured"] is False
        assert await vault.get(cs.vault_slot_name("qdrant", 2)) is None

        # Invalid Qdrant API key maps to 422 (never 500) and scrubs the secret.
        bad_vec = await cli.put(
            f"{_STORAGE_BASE}/config",
            json={
                "expected_revision": 3,
                "expected_cache_revision": 3,
                "vector": {
                    "engine": "qdrant",
                    "endpoint_url": "https://qdrant-next.example.com",
                    "api_key": "bad key\nwith newline",
                },
            },
        )
        assert bad_vec.status_code == 422
        assert "bad key" not in bad_vec.text

        # Real SQLite probe succeeds against the live migrated SQLite file.
        p_sql = await cli.post(
            f"{_STORAGE_BASE}/test-connection",
            json={
                "pillar": "sql",
                "sql": {"engine": "sqlite", "database": str(boot.database_path)},
            },
        )
        assert p_sql.status_code == 200
        assert p_sql.json()["ok"] is True
        assert p_sql.json()["details"]["schema_compatible"] is True

    await boot.repository.close()


@pytest.mark.asyncio
async def test_storage_api_atomic_rollback_on_vector_vault_conflict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    boot = await bootstrap_fresh_alpha(tmp_path / "storage-rollback.db")
    vault = EncryptedDbSecretStore(boot.repository, SecretCodec(MasterKey(b"r" * 32)))
    admin = temp_principal(boot.admin_user)
    app = _make_app(boot.repository, vault, admin, allow_private=True)

    orig_write = vault.write_preencrypted_slot_in_session

    async def _fail_qdrant(session: AsyncSession, slot: PreEncryptedSecretSlot) -> None:
        if slot.name.startswith("cache.qdrant."):
            raise SecretSlotConflict("simulated qdrant slot conflict")
        await orig_write(session, slot)

    monkeypatch.setattr(vault, "write_preencrypted_slot_in_session", _fail_qdrant)

    async with _client(app) as cli:
        resp = await cli.put(
            f"{_STORAGE_BASE}/config",
            json={
                "expected_revision": 0,
                "expected_cache_revision": 0,
                "sql": {
                    "engine": "postgresql",
                    "host": "pg.example.com",
                    "database": "prod",
                    "password": "must-rollback-pw",
                },
                "vector": {
                    "engine": "qdrant",
                    "endpoint_url": "https://qdrant.example.com",
                    "api_key": "must-rollback-qd",
                },
            },
        )
        assert resp.status_code == 409

        # Neither storage nor cache nor vault slots committed (zero split-brain!).
        st = await cli.get(f"{_STORAGE_BASE}/config")
        ca_res = await cli.get(f"{_CACHE_BASE}/config")
        assert st.json()["revision"] == 0
        assert st.json()["sql"]["engine"] == "sqlite"
        assert ca_res.json()["revision"] == 0
        assert ca_res.json()["config"]["backend"] == "sqlite"
        assert await vault.get("storage.sql_password.r1") is None
        assert await vault.get(cs.vault_slot_name("qdrant", 1)) is None

    await boot.repository.close()


@pytest.mark.asyncio
async def test_storage_api_no_secret_store_ssrf_and_422_scrubbing(tmp_path: Path) -> None:
    boot = await bootstrap_fresh_alpha(tmp_path / "storage-nostore.db")
    admin = temp_principal(boot.admin_user)
    app = _make_app(boot.repository, None, admin, allow_private=False)

    async with _client(app) as cli:
        r_cfg = await cli.get(f"{_STORAGE_BASE}/config")
        assert r_cfg.status_code == 200 and r_cfg.json()["allow_private_endpoints"] is False
        # Blocker 2: non-secret Vector & OTel updates on SQLite succeed with secret_store=None.
        ok_put = await cli.put(
            f"{_STORAGE_BASE}/config",
            json={
                "expected_revision": 0,
                "expected_cache_revision": 0,
                "vector": {
                    "engine": "qdrant",
                    "endpoint_url": "https://qdrant.example.com",
                    "collection_name": "no_vault_col",
                },
                "otel": {"mode": "local", "retention_days": 21},
            },
        )
        assert ok_put.status_code == 200
        assert ok_put.json()["revision"] == 1
        assert ok_put.json()["vector"]["engine"] == "qdrant"
        assert ok_put.json()["otel"]["retention_days"] == 21

        # Blocker 3: host path smuggling returns 422 and scrubs secrets.
        smug = await cli.put(
            f"{_STORAGE_BASE}/config",
            json={
                "expected_revision": 1,
                "sql": {
                    "engine": "postgresql",
                    "host": "db.example.com/evil",
                    "database": "prod",
                    "password": "smug-secret-value",
                },
            },
        )
        assert smug.status_code == 422
        assert "smug-secret-value" not in smug.text

        # Blocker 6/9: SSRF enforcement with allow_private=False blocks private SQL & OTLP targets.
        ssrf_sql = await cli.post(
            f"{_STORAGE_BASE}/test-connection",
            json={
                "pillar": "sql",
                "sql": {
                    "engine": "postgresql",
                    "host": "::1",
                    "database": "prod",
                    "password": "ssrf-sql-secret",
                },
            },
        )
        assert ssrf_sql.status_code == 200
        assert ssrf_sql.json()["ok"] is False
        assert "ssrf-sql-secret" not in ssrf_sql.text
        assert "for cache endpoints" not in ssrf_sql.text

        ssrf_vec = await cli.post(
            f"{_STORAGE_BASE}/test-connection",
            json={
                "pillar": "vector",
                "vector": {"engine": "qdrant", "endpoint_url": "http://127.0.0.1:6333"},
            },
        )
        assert ssrf_vec.status_code == 200 and ssrf_vec.json()["ok"] is False
        assert "for cache endpoints" not in ssrf_vec.text

        ssrf_otel = await cli.post(
            f"{_STORAGE_BASE}/test-connection",
            json={
                "pillar": "otel",
                "otel": {
                    "mode": "otlp",
                    "endpoint_url": "http://127.0.0.1:4318",
                    "api_key": "ssrf-otel-secret",
                },
            },
        )
        assert ssrf_otel.status_code == 200
        assert ssrf_otel.json()["ok"] is False
        assert "ssrf-otel-secret" not in ssrf_otel.text
        assert "for cache endpoints" not in ssrf_otel.text

    await boot.repository.close()


@pytest.mark.asyncio
async def test_storage_api_fail_closed_503_when_vault_unavailable_with_existing_secrets(
    tmp_path: Path,
) -> None:
    """Origin change or clear_* with vault=None fails 503 when ciphertext exists."""
    boot = await bootstrap_fresh_alpha(tmp_path / "storage-failclosed.db")
    vault = EncryptedDbSecretStore(boot.repository, SecretCodec(MasterKey(b"f" * 32)))
    admin = temp_principal(boot.admin_user)
    app_with_vault = _make_app(boot.repository, vault, admin, allow_private=True)
    app_no_vault = _make_app(boot.repository, None, admin, allow_private=True)

    async with _client(app_with_vault) as cli:
        seed = await cli.put(
            f"{_STORAGE_BASE}/config",
            json={
                "expected_revision": 0,
                "expected_cache_revision": 0,
                "sql": {
                    "engine": "postgresql",
                    "host": "pg-a.example.com",
                    "database": "prod",
                    "password": "pg-a-secret",
                },
                "vector": {
                    "engine": "qdrant",
                    "endpoint_url": "https://qd-a.example.com",
                    "api_key": "qd-a-secret",
                },
            },
        )
        assert seed.status_code == 200

    async with _client(app_no_vault) as cli:
        for payload in (
            {"expected_revision": 1, "sql": {"host": "pg-b.example.com"}},
            {"expected_revision": 1, "sql": {"clear_password": True}},
            {
                "expected_revision": 1,
                "expected_cache_revision": 1,
                "vector": {"engine": "qdrant", "endpoint_url": "https://qd-b.example.com"},
            },
            {
                "expected_revision": 1,
                "expected_cache_revision": 1,
                "vector": {"clear_api_key": True},
            },
        ):
            blocked = await cli.put(f"{_STORAGE_BASE}/config", json=payload)
            assert blocked.status_code == 503

        # Zero mutation occurred on any 503 failure.
        cur = await cli.get(f"{_STORAGE_BASE}/config")
        assert cur.status_code == 200
        assert cur.json()["revision"] == 1
        assert cur.json()["sql"]["host"] == "pg-a.example.com"
        assert cur.json()["vector"]["endpoint_url"] == "https://qd-a.example.com"

        # Non-secret OTel update (no stored OTel ciphertext) still succeeds 200.
        otel_ok = await cli.put(
            f"{_STORAGE_BASE}/config",
            json={"expected_revision": 1, "otel": {"retention_days": 14}},
        )
        assert otel_ok.status_code == 200
        assert otel_ok.json()["revision"] == 2

    await boot.repository.close()
