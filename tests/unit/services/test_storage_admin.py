"""Unit tests for enterprise storage admin service, DSN parsing, vault CAS, and probes."""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from uuid import uuid4

import httpx
import pytest
from pydantic import SecretStr, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from polyweb.configuration.config import Settings
from polyweb.infrastructure.encrypted_store import SecretSlotConflict
from polyweb.infrastructure.observability import build_span_processors
from polyweb.infrastructure.secrets import AsyncSecretStore
from polyweb.models import cache_admin as ca
from polyweb.models import projects as pm
from polyweb.models import settings as sm
from polyweb.models import storage_admin as sa
from polyweb.models.users import UserPrincipal
from polyweb.persistence import database_migrations as dm
from polyweb.persistence.settings import StoredSettings
from polyweb.persistence.storage import SQLiteRepository
from polyweb.services import cache_admin as cs
from polyweb.services import cache_admin_probes as cap
from polyweb.services import settings as ss
from polyweb.services import storage_admin as svc
from polyweb.services.authorization import AuthorizationDenied

_NOW = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
_UID = uuid4()
_ADMIN = UserPrincipal(id=_UID, email="a@x.io", session_id=_UID, is_active=True, is_verified=True)
_VIEWER = _ADMIN.model_copy(update={"id": uuid4(), "email": "v@x.io"})
_DENIED = AuthorizationDenied(
    pm.AuthorizationDecision(
        allowed=False,
        required_permission=pm.PermissionAction.SYSTEM_SETTINGS_WRITE,
        scope_type=pm.ScopeType.SYSTEM,
    )
)


class _SessionVault:
    def __init__(self, initial: dict[str, str] | None = None) -> None:
        self.slots: dict[str, str] = dict(initial or {})
        self.tombstones: set[str] = set()
        self.fail_slot: tuple[str, Exception] | None = None

    async def get(self, name: str) -> str | None:
        return None if name in self.tombstones else self.slots.get(name)

    async def set(self, name: str, value: str) -> None:
        self.tombstones.discard(name)
        self.slots[name] = value

    async def delete(self, name: str) -> None:
        self.slots.pop(name, None)
        self.tombstones.add(name)

    async def get_in_session(self, session: AsyncSession, name: str) -> str | None:
        writes, tombs = cast(tuple[dict[str, str], set[str]], session)
        if name in tombs or name in self.tombstones:
            return None
        return writes.get(name, self.slots.get(name))

    async def create_slot_in_session(self, session: AsyncSession, name: str, value: str) -> None:
        if self.fail_slot is not None and self.fail_slot[0] == name:
            raise self.fail_slot[1]
        writes, _ = cast(tuple[dict[str, str], set[str]], session)
        writes[name] = value

    async def tombstone_in_session(self, session: AsyncSession, name: str) -> None:
        writes, tombs = cast(tuple[dict[str, str], set[str]], session)
        writes.pop(name, None)
        tombs.add(name)

    def commit(self, tx: tuple[dict[str, str], set[str]]) -> None:
        writes, tombs = tx
        self.tombstones.update(tombs)
        self.slots = {k: v for k, v in self.slots.items() if k not in tombs} | writes


class _Harness:
    def __init__(
        self,
        vault: _SessionVault | None = None,
        *,
        dialect: str = "sqlite",
        db_path: Path | None = None,
    ) -> None:
        self.vault = vault or _SessionVault()
        self.engine = SimpleNamespace(dialect=SimpleNamespace(name=dialect))
        self.database_path = db_path
        self.stored: dict[str, StoredSettings] = {}
        self.events: list[dict[str, Any]] = []
        self.cache_updates: list[ca.CacheSystemConfigUpdate] = []
        self.cache_resp = ca.CacheSystemConfigResponse(
            revision=2,
            config=sm.SystemCacheDefaults(),
            secrets=ca.CacheSecretSlotsStatus(),
            embedding_fingerprint="fp-abc123",
            effective_qdrant_collection="polyweb_semantic_cache__fp-abc123",
        )
        self.vector_probe_resp = ca.CacheConnectionTestResponse(
            target=ca.CacheTestTarget.VECTOR_STORE,
            ok=True,
            latency_ms=4.2,
            detail="qdrant ok",
            tested_at=_NOW,
        )

    @asynccontextmanager
    async def session(self) -> AsyncIterator[AsyncSession]:
        yield cast(AsyncSession, ({}, set()))

    async def _run_serialized(
        self,
        _repo: SQLiteRepository,
        op: Callable[[AsyncSession], Awaitable[Any]],
    ) -> Any:
        tx: tuple[dict[str, str], set[str]] = ({}, set())
        result = await op(cast(AsyncSession, tx))
        self.vault.commit(tx)
        return result

    async def _require_perm(self, *args: object, **_kw: object) -> None:
        actor = cast(UserPrincipal, args[2])
        if actor.id != _ADMIN.id:
            raise _DENIED

    async def _require_write(self, _repo: object, actor: UserPrincipal) -> None:
        if actor.id != _ADMIN.id:
            raise _DENIED

    async def _record_event(self, _session: object, **kw: object) -> None:
        self.events.append(dict(kw))

    async def _get_cache(self, *_args: object) -> ca.CacheSystemConfigResponse:
        return self.cache_resp

    async def _update_cache(
        self,
        _repo: object,
        _store: object,
        _principal: UserPrincipal,
        upd: ca.CacheSystemConfigUpdate,
        **_kw: object,
    ) -> ca.CacheSystemConfigResponse:
        self.cache_updates.append(upd)
        q_conf = bool(upd.qdrant_api_key) and not upd.clear_qdrant_api_key
        eff = f"{upd.config.qdrant_collection}__{self.cache_resp.embedding_fingerprint}"
        self.cache_resp = ca.CacheSystemConfigResponse(
            revision=self.cache_resp.revision + 1,
            config=upd.config,
            secrets=ca.CacheSecretSlotsStatus(qdrant_configured=q_conf),
            embedding_fingerprint=self.cache_resp.embedding_fingerprint,
            effective_qdrant_collection=eff,
        )
        return self.cache_resp

    async def _probe_vector(self, *_args: object, **_kw: object) -> ca.CacheConnectionTestResponse:
        return self.vector_probe_resp

    def _settings_repo(self, _session: AsyncSession) -> Any:
        harness = self

        class _Repo:
            async def get(self, namespace: str) -> StoredSettings | None:
                return harness.stored.get(namespace)

            async def compare_and_set(
                self,
                *,
                namespace: str,
                schema_version: int,
                document: dict[str, Any],
                expected_revision: int,
            ) -> bool:
                cur = harness.stored.get(namespace)
                cur_rev = 0 if cur is None else cur.revision
                if cur_rev != expected_revision:
                    return False
                harness.stored[namespace] = StoredSettings(
                    namespace=namespace,
                    schema_version=schema_version,
                    document=dict(document),
                    revision=cur_rev + 1,
                )
                return True

        return _Repo()

    def install(self, mp: pytest.MonkeyPatch) -> svc.StorageAdminService:
        mp.setattr(svc, "SystemSettingsRepository", self._settings_repo)
        mp.setattr(svc, "run_serialized", self._run_serialized)
        mp.setattr(svc, "require_system_permission", self._require_perm)
        mp.setattr(svc, "record_system_event", self._record_event)
        mp.setattr(cs, "get_system_cache_config", self._get_cache)
        mp.setattr(cs, "update_system_cache_config", self._update_cache)
        mp.setattr(cs, "require_system_write", self._require_write)
        mp.setattr(cap, "test_connection", self._probe_vector)
        mp.setattr(dm, "migration_head", lambda: "rev_head_001")
        return svc.StorageAdminService(
            cast(SQLiteRepository, self), cast(AsyncSecretStore, self.vault)
        )


class _FakeSqlDriver:
    def __init__(self, outcome: svc.SqlProbeOutcome) -> None:
        self.outcome = outcome
        self.calls: list[tuple[sa.SqlStorageConfig, str | None, str]] = []

    async def probe(
        self, config: sa.SqlStorageConfig, *, password: str | None, expected_head: str
    ) -> svc.SqlProbeOutcome:
        self.calls.append((config, password, expected_head))
        return self.outcome


@pytest.mark.parametrize(
    ("raw", "engine", "host", "port", "db", "user", "pw", "ssl", "dep"),
    [
        (
            "sqlite:///polyweb.db",
            "sqlite",
            None,
            None,
            "polyweb.db",
            None,
            None,
            "disable",
            "local",
        ),
        (
            "sqlite+aiosqlite:////var/lib/pw.db",
            "sqlite",
            None,
            None,
            "/var/lib/pw.db",
            None,
            None,
            "disable",
            "local",
        ),
        (
            "postgres://admin:s%40cret@db.neon.tech/prod?sslmode=require",
            "postgresql",
            "db.neon.tech",
            5432,
            "prod",
            "admin",
            "s@cret",
            "require",
            "cloud",
        ),
        (
            "postgresql+psycopg://u:secretpw9@localhost:5433/app",
            "postgresql",
            "localhost",
            5433,
            "app",
            "u",
            "secretpw9",
            "prefer",
            "local",
        ),
        (
            "mysql+pymysql://root:pw@10.0.0.5/poly?ssl_mode=verify-full",
            "mysql",
            "10.0.0.5",
            3306,
            "poly",
            "root",
            "pw",
            "verify-full",
            "cloud",
        ),
        (
            "mariadb://u:secretpw9@[::1]:3307/mdb",
            "mysql",
            "::1",
            3307,
            "mdb",
            "u",
            "secretpw9",
            "prefer",
            "local",
        ),
    ],
)
def test_parse_sql_dsn_variants_and_redaction(
    raw: str,
    engine: str,
    host: str | None,
    port: int | None,
    db: str,
    user: str | None,
    pw: str | None,
    ssl: str,
    dep: str,
) -> None:
    cfg, secret, redacted, _ = sa.parse_sql_dsn(raw)
    assert (cfg.engine, cfg.host, cfg.port, cfg.database, cfg.username) == (
        engine,
        host,
        port,
        db,
        user,
    )
    assert (cfg.ssl_mode, cfg.deployment_mode) == (ssl, dep)
    assert (secret.get_secret_value() if secret else None) == pw
    if pw:
        assert pw not in redacted
        assert "***@" in redacted


@pytest.mark.parametrize(
    "bad_dsn",
    [
        "",
        "not-a-url",
        "postgresql://user:pw@host/db with spaces",
        "oracle://u:p@host/db",
        "sqlite:///",
        "postgresql://u:p@host:0/db",
        "postgresql://u:p@host:99999/db",
        "postgresql://u:p@host/",
        "postgresql://u:p@host/db?sslmode=bogus",
    ],
)
def test_parse_sql_dsn_rejects_invalid_inputs(bad_dsn: str) -> None:
    with pytest.raises(ValueError):
        sa.parse_sql_dsn(bad_dsn)


def test_parse_auth_headers_json_and_lines() -> None:
    assert sa.parse_auth_headers('{"X-API-Key": "tok1", "X-Org": "acme"}') == {
        "X-API-Key": "tok1",
        "X-Org": "acme",
    }
    assert sa.parse_auth_headers("Authorization: Bearer abc\nX-Tenant: t1\n") == {
        "Authorization": "Bearer abc",
        "X-Tenant": "t1",
    }
    assert sa.parse_auth_headers("   ") == {}
    for bad in ("{bad-json", '["list"]', '{"Bad Key": "v"}', "no-colon", "X-A: val\x00"):
        with pytest.raises(ValueError):
            sa.parse_auth_headers(bad)


def test_merge_sql_update_dsn_structured_and_guards() -> None:
    base = sa.SqlStorageConfig()
    upd = sa.SqlStorageUpdate(
        dsn=SecretStr("postgresql://u:pw1@db.example.com:5432/poly?sslmode=require"),
        pool_size=25,
        connect_timeout_seconds=15,
    )
    merged, pw = svc.merge_sql_update(base, upd, allow_private=False)
    assert (merged.engine, merged.host, merged.port, merged.database, merged.ssl_mode) == (
        "postgresql",
        "db.example.com",
        5432,
        "poly",
        "require",
    )
    assert (merged.pool_size, merged.connect_timeout_seconds, pw) == (25, 15, "pw1")

    with pytest.raises(ss.SettingsValidationError, match="does not match"):
        svc.merge_sql_update(
            base,
            sa.SqlStorageUpdate(engine="mysql", dsn=SecretStr("postgresql://u:p@db.io/app")),
            allow_private=True,
        )
    with pytest.raises(ss.SettingsValidationError, match="private"):
        svc.merge_sql_update(
            base,
            sa.SqlStorageUpdate(engine="postgresql", host="127.0.0.1", database="app"),
            allow_private=False,
        )
    with pytest.raises(ValidationError):
        sa.SqlStorageUpdate(password=SecretStr("pw"), clear_password=True)


@pytest.mark.asyncio
async def test_sql_config_vault_cas_cutover_and_tombstoning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    h = _Harness()
    service = h.install(monkeypatch)

    initial = await service.get_config(_ADMIN)
    assert initial.revision == 0
    assert initial.sql.active_engine == "sqlite"
    assert initial.sql.restart_required is False
    assert len(initial.vector.available_engines) == 6

    res1 = await service.update_config(
        _ADMIN,
        sa.StorageConfigUpdate(
            expected_revision=0,
            sql=sa.SqlStorageUpdate(
                dsn=SecretStr("postgresql://pguser:s3cr3t!@pg.cloud.io:5432/prod?sslmode=require"),
                pool_size=32,
                connect_timeout_seconds=20,
            ),
        ),
    )
    assert res1.revision == 1
    assert res1.sql.engine == "postgresql"
    assert res1.sql.active_engine == "sqlite"
    assert res1.sql.configured_engine == "postgresql"
    assert res1.sql.restart_required is True
    assert res1.sql.password_configured is True
    assert "s3cr3t!" not in res1.sql.redacted_dsn
    assert h.vault.slots["storage.sql_password.r1"] == "s3cr3t!"

    # Changing host without supplying a new password tombstones old credentials.
    res2 = await service.update_config(
        _ADMIN,
        sa.StorageConfigUpdate(
            expected_revision=1,
            sql=sa.SqlStorageUpdate(
                engine="postgresql",
                host="other.cloud.io",
                database="prod",
                username="pguser",
            ),
        ),
    )
    assert res2.revision == 2
    assert res2.sql.password_configured is False
    assert "storage.sql_password.r1" in h.vault.tombstones
    assert "storage.sql_password.r2" in h.vault.tombstones

    # CAS mismatch raises SettingsRevisionConflict, non-admin raises AuthorizationDenied.
    with pytest.raises(ss.SettingsRevisionConflict):
        await service.update_config(
            _ADMIN, sa.StorageConfigUpdate(expected_revision=1, sql=sa.SqlStorageUpdate())
        )
    with pytest.raises(AuthorizationDenied):
        await service.update_config(
            _VIEWER, sa.StorageConfigUpdate(expected_revision=2, sql=sa.SqlStorageUpdate())
        )

    # Vault slot conflict surfaces as SettingsConflict.
    h.vault.fail_slot = ("storage.sql_password.r3", SecretSlotConflict("conflict"))
    with pytest.raises(ss.SettingsConflict):
        await service.update_config(
            _ADMIN,
            sa.StorageConfigUpdate(
                expected_revision=2,
                sql=sa.SqlStorageUpdate(
                    engine="postgresql",
                    host="other.cloud.io",
                    database="prod",
                    password=SecretStr("new-pw"),
                ),
            ),
        )


@pytest.mark.asyncio
async def test_vector_bridge_and_otel_runtime_modes(monkeypatch: pytest.MonkeyPatch) -> None:
    h = _Harness()
    service = h.install(monkeypatch)

    # Adapter-ready vector engines are rejected cleanly without faking runtime stores.
    for engine in ("pgvector", "pinecone", "weaviate", "milvus"):
        with pytest.raises(ss.SettingsValidationError, match="adapter-ready"):
            await service.update_config(
                _ADMIN,
                sa.StorageConfigUpdate(
                    expected_revision=0,
                    vector=sa.VectorStorageUpdate(
                        engine=cast(sa.VectorEngine, engine),
                        endpoint_url="https://vec.example.com",
                    ),
                ),
            )

    res = await service.update_config(
        _ADMIN,
        sa.StorageConfigUpdate(
            expected_revision=0,
            vector=sa.VectorStorageUpdate(
                engine="qdrant",
                deployment_mode="cloud",
                endpoint_url="https://qdrant.example.com",
                collection_name="custom_vectors",
                api_key=SecretStr("qd-secret-key"),
                tls_verify=True,
                timeout_seconds=12.5,
            ),
            otel=sa.OtelStorageUpdate(
                mode="dual",
                deployment_mode="cloud",
                endpoint_url="https://otlp.example.com",
                protocol="otlp_http",
                api_key=SecretStr("otel-secret-1"),
                auth_headers=SecretStr("X-Org: acme-secret"),
                sampling_ratio=0.5,
                retention_days=14,
                batch_export_interval_ms=2500,
            ),
        ),
    )
    assert len(h.cache_updates) == 1
    assert res.vector.engine == "qdrant"
    assert res.vector.api_key_configured is True
    assert res.vector.embedding_fingerprint == "fp-abc123"
    assert res.vector.effective_collection_name == "custom_vectors__fp-abc123"
    assert res.otel.mode == "dual"
    assert res.otel.api_key_configured is True
    assert res.otel.auth_headers_configured is True

    rt = await service.load_otel_runtime()
    assert rt.config.mode == "dual"
    assert rt.api_key == "otel-secret-1"
    assert rt.auth_headers == {"X-Org": "acme-secret"}
    assert "otel-secret-1" not in repr(rt)
    assert "acme-secret" not in repr(rt)

    # Observability span processor builder respects OTel export mode.
    cfg_none = sa.OtelStorageConfig(mode="none")
    cfg_otlp = sa.OtelStorageConfig(mode="otlp", endpoint_url="https://otlp.example.com")
    assert build_span_processors(Settings(), Path("polyweb.db"), otel_config=cfg_none) == []
    assert build_span_processors(Settings(), Path("polyweb.db"), otel_config=cfg_otlp) == []


@pytest.mark.asyncio
async def test_sql_probe_driver_alembic_origin_and_scrubbing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    h = _Harness()
    service = h.install(monkeypatch)
    await service.update_config(
        _ADMIN,
        sa.StorageConfigUpdate(
            expected_revision=0,
            sql=sa.SqlStorageUpdate(
                engine="postgresql",
                host="pg.example.com",
                port=5432,
                database="polyweb",
                username="pw",
                password=SecretStr("vault-pw-999"),
                ssl_mode="require",
            ),
        ),
    )

    # Happy path reuses same-origin vault password and checks Alembic head.
    ok_drv = _FakeSqlDriver(
        svc.SqlProbeOutcome(
            reachable=True,
            permissions_ok=True,
            alembic_revision="rev_head_001",
            server_version="PostgreSQL 16.4",
        )
    )
    ok_res = await service.test_connection(
        _ADMIN, sa.StorageTestConnectionRequest(pillar="sql"), sql_driver=ok_drv
    )
    assert ok_res.ok is True
    assert ok_res.details["schema_compatible"] is True
    assert ok_res.details["restart_required"] is True
    assert ok_drv.calls[0][1] == "vault-pw-999"

    # Cross-origin draft MUST NOT receive stored vault password.
    cross_drv = _FakeSqlDriver(
        svc.SqlProbeOutcome(reachable=True, permissions_ok=True, alembic_revision="rev_head_001")
    )
    await service.test_connection(
        _ADMIN,
        sa.StorageTestConnectionRequest(
            pillar="sql",
            sql=sa.SqlStorageUpdate(
                engine="mysql", host="evil.example.com", port=3306, database="other"
            ),
        ),
        sql_driver=cross_drv,
    )
    assert cross_drv.calls[0][1] is None

    # Alembic revision mismatch fails pre-flight clearly.
    bad_rev = _FakeSqlDriver(
        svc.SqlProbeOutcome(reachable=True, permissions_ok=True, alembic_revision="old_rev_000")
    )
    rev_res = await service.test_connection(
        _ADMIN, sa.StorageTestConnectionRequest(pillar="sql"), sql_driver=bad_rev
    )
    assert rev_res.ok is False
    assert rev_res.error is not None and "Alembic schema mismatch" in rev_res.error

    # Driver failure containing raw DSN and password MUST be scrubbed.
    leak_drv = _FakeSqlDriver(
        svc.SqlProbeOutcome(
            reachable=False,
            error="failed connecting to postgresql://pw:vault-pw-999@pg.example.com/polyweb",
        )
    )
    leak_res = await service.test_connection(
        _ADMIN, sa.StorageTestConnectionRequest(pillar="sql"), sql_driver=leak_drv
    )
    assert leak_res.ok is False
    assert leak_res.error is not None
    assert "vault-pw-999" not in leak_res.error
    assert "[DSN]" in leak_res.error


@pytest.mark.asyncio
async def test_vector_and_otel_probes(monkeypatch: pytest.MonkeyPatch) -> None:
    h = _Harness()
    service = h.install(monkeypatch)
    await service.update_config(
        _ADMIN,
        sa.StorageConfigUpdate(
            expected_revision=0,
            otel=sa.OtelStorageUpdate(
                mode="otlp",
                endpoint_url="https://otlp.example.com",
                protocol="otlp_http",
                api_key=SecretStr("tok-secret-xyz"),
                auth_headers=SecretStr("X-Env: prod"),
            ),
        ),
    )

    # Vector probe delegates to cache_admin_probes and rejects adapter_ready engines.
    v_ok = await service.test_connection(
        _ADMIN,
        sa.StorageTestConnectionRequest(
            pillar="vector",
            vector=sa.VectorStorageUpdate(
                engine="qdrant", endpoint_url="https://qdrant.example.com"
            ),
        ),
    )
    assert v_ok.ok is True
    assert v_ok.details["embedding_fingerprint"] == "fp-abc123"

    v_unsupported = await service.test_connection(
        _ADMIN,
        sa.StorageTestConnectionRequest(
            pillar="vector",
            vector=sa.VectorStorageUpdate(
                engine="pinecone", endpoint_url="https://idx.pinecone.io"
            ),
        ),
    )
    assert v_unsupported.ok is False
    assert v_unsupported.details["status"] == "adapter_ready"

    # OTel none & local modes.
    none_res = await service.test_connection(
        _ADMIN,
        sa.StorageTestConnectionRequest(pillar="otel", otel=sa.OtelStorageUpdate(mode="none")),
    )
    assert none_res.ok is True and none_res.details["mode"] == "none"

    local_res = await service.test_connection(
        _ADMIN,
        sa.StorageTestConnectionRequest(pillar="otel", otel=sa.OtelStorageUpdate(mode="local")),
    )
    assert local_res.ok is True and local_res.details["local_store_ok"] is True

    # OTel OTLP HTTP export probe sends Bearer + custom headers to /v1/traces.
    seen_req: list[httpx.Request] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        seen_req.append(request)
        return httpx.Response(200, json={})

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as client:
        otlp_ok = await service.test_connection(
            _ADMIN, sa.StorageTestConnectionRequest(pillar="otel"), http_client=client
        )
    assert otlp_ok.ok is True
    assert otlp_ok.details["http_status"] == 200
    assert str(seen_req[0].url) == "https://otlp.example.com/v1/traces"
    assert seen_req[0].headers["authorization"] == "Bearer tok-secret-xyz"
    assert seen_req[0].headers["x-env"] == "prod"

    # Cross-origin OTel draft MUST NOT send stored vault credentials.
    seen_req.clear()
    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as client:
        await service.test_connection(
            _ADMIN,
            sa.StorageTestConnectionRequest(
                pillar="otel",
                otel=sa.OtelStorageUpdate(mode="otlp", endpoint_url="https://other.example.com"),
            ),
            http_client=client,
        )
    assert "authorization" not in seen_req[0].headers
    assert "x-env" not in seen_req[0].headers

    # OTel HTTP 401 failure surfaces cleanly.
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _r: httpx.Response(401))
    ) as client:
        otlp_fail = await service.test_connection(
            _ADMIN, sa.StorageTestConnectionRequest(pillar="otel"), http_client=client
        )
    assert otlp_fail.ok is False
    assert otlp_fail.error == "OTLP HTTP returned status 401"


@pytest.mark.asyncio
async def test_default_sql_probe_driver_external_paths(monkeypatch: pytest.MonkeyPatch) -> None:
    """DefaultSqlProbeDriver._probe_external covers PG success, missing driver, and errors."""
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
        def __init__(self, *, fail_alembic: bool = False) -> None:
            self._fail_alembic = fail_alembic

        def __enter__(self) -> _FakeConn:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def execute(self, stmt: Any) -> _FakeResult:
            sql_text = str(stmt)
            if "alembic_version" in sql_text:
                if self._fail_alembic:
                    raise RuntimeError("no alembic_version table")
                return _FakeResult(row=("0021_head",))
            return _FakeResult(scalar="PostgreSQL 16.4")

    class _FakeEngine:
        def __init__(self, *, fail_connect: bool = False, fail_alembic: bool = False) -> None:
            self._fail_connect = fail_connect
            self._fail_alembic = fail_alembic

        def connect(self) -> _FakeConn:
            if self._fail_connect:
                raise RuntimeError("connection refused")
            return _FakeConn(fail_alembic=self._fail_alembic)

        def dispose(self) -> None:
            nonlocal disposed
            disposed += 1

    driver = svc.DefaultSqlProbeDriver()
    pg_cfg = sa.SqlStorageConfig(
        engine="postgresql",
        deployment_mode="cloud",
        host="db.example.com",
        port=5432,
        database="polyweb",
        username="pw",
        ssl_mode="require",
    )

    def _create_ok(url: Any, *, connect_args: dict[str, Any], pool_pre_ping: bool) -> _FakeEngine:
        seen.append({"url": str(url), "connect_args": connect_args, "ping": pool_pre_ping})
        return _FakeEngine()

    monkeypatch.setattr(svc, "create_engine", _create_ok)
    ok_res = await driver.probe(pg_cfg, password="secret", expected_head="0021_head")
    assert ok_res.reachable is True
    assert ok_res.permissions_ok is True
    assert ok_res.alembic_revision == "0021_head"
    assert ok_res.server_version == "PostgreSQL 16.4"
    assert seen[0]["connect_args"]["sslmode"] == "require"
    assert disposed == 1

    monkeypatch.setattr(svc, "create_engine", lambda *_a, **_kw: _FakeEngine(fail_alembic=True))
    no_alembic = await driver.probe(pg_cfg, password=None, expected_head="0021_head")
    assert no_alembic.reachable is True
    assert no_alembic.alembic_revision is None
    assert disposed == 2

    monkeypatch.setattr(svc, "create_engine", lambda *_a, **_kw: _FakeEngine(fail_connect=True))
    err_res = await driver.probe(pg_cfg, password=None, expected_head="0021_head")
    assert err_res.reachable is False
    assert "connection refused" in (err_res.error or "")
    assert disposed == 3

    def _missing_driver(*_a: object, **_kw: object) -> None:
        raise ModuleNotFoundError("pymysql")

    mysql_cfg = sa.SqlStorageConfig(
        engine="mysql",
        deployment_mode="cloud",
        host="mysql.example.com",
        database="polyweb",
        username="pw",
    )
    monkeypatch.setattr(svc, "create_engine", _missing_driver)
    miss_res = await driver.probe(mysql_cfg, password=None, expected_head="0021_head")
    assert miss_res.reachable is False
    assert "mysql+pymysql" in (miss_res.error or "")
