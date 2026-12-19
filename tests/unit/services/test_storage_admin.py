"""Unit tests for enterprise storage admin service, DSN parsing, vault CAS, and probes."""

from __future__ import annotations

import asyncio
import sqlite3
import ssl
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, closing
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from uuid import uuid4

import httpx
import pytest
from pydantic import SecretStr, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from polyweb.infrastructure.encrypted_store import SecretSlotConflict
from polyweb.infrastructure.secrets import AsyncSecretStore
from polyweb.models import cache as cm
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
from polyweb.services import storage_admin_probes as sap
from polyweb.services.authorization import AuthorizationDenied
from polyweb.services.cache_policy import resolve_qdrant_collection_name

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
        writes, tombs, _ = cast(tuple[dict[str, str], set[str], dict[str, StoredSettings]], session)
        if name in tombs or name in self.tombstones:
            return None
        return writes.get(name, self.slots.get(name))

    async def create_slot_in_session(self, session: AsyncSession, name: str, value: str) -> None:
        if self.fail_slot is not None and self.fail_slot[0] == name:
            raise self.fail_slot[1]
        writes, _, _ = cast(tuple[dict[str, str], set[str], dict[str, StoredSettings]], session)
        writes[name] = value

    async def tombstone_in_session(self, session: AsyncSession, name: str) -> None:
        writes, tombs, _ = cast(tuple[dict[str, str], set[str], dict[str, StoredSettings]], session)
        writes.pop(name, None)
        tombs.add(name)

    def commit(self, tx: tuple[dict[str, str], set[str], dict[str, StoredSettings]]) -> None:
        writes, tombs, _ = tx
        self.tombstones.update(tombs)
        self.slots = {k: v for k, v in self.slots.items() if k not in tombs} | writes


class _Harness:
    def __init__(
        self,
        vault: _SessionVault | None = None,
        *,
        no_store: bool = False,
        dialect: str = "sqlite",
        db_path: Path | None = None,
        engine_url: object = None,
    ) -> None:
        self.vault: _SessionVault | None = None if no_store else (vault or _SessionVault())
        self.engine = SimpleNamespace(dialect=SimpleNamespace(name=dialect), url=engine_url)
        self.database_path = db_path
        self.stored: dict[str, StoredSettings] = {}
        self.events: list[dict[str, Any]] = []
        self.cache_sync_calls: list[dict[str, Any]] = []
        self.vector_probe_calls: list[dict[str, Any]] = []
        self.fail_vector_sync: Exception | None = None
        self.sys_doc = sm.SystemSettingsDocument(revision=2)
        self.qdrant_configured = False
        self.embedding_fingerprint: str | None = "fp-abc123"
        self.vector_probe_resp = ca.CacheConnectionTestResponse(
            target=ca.CacheTestTarget.VECTOR_STORE,
            ok=True,
            latency_ms=4.2,
            detail="qdrant ok",
            tested_at=_NOW,
        )

    @asynccontextmanager
    async def session(self) -> AsyncIterator[AsyncSession]:
        yield cast(AsyncSession, ({}, set(), dict(self.stored)))

    async def _run_serialized(
        self,
        _repo: SQLiteRepository,
        op: Callable[[AsyncSession], Awaitable[Any]],
    ) -> Any:
        tx: tuple[dict[str, str], set[str], dict[str, StoredSettings]] = (
            {},
            set(),
            dict(self.stored),
        )
        result = await op(cast(AsyncSession, tx))
        if self.vault is not None:
            self.vault.commit(tx)
        self.stored = tx[2]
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

    def _make_cache_resp(self, doc: sm.SystemSettingsDocument) -> ca.CacheSystemConfigResponse:
        eff = (
            f"{doc.cache.qdrant_collection}__{self.embedding_fingerprint}"
            if doc.cache.backend is cm.CacheBackendKind.QDRANT
            else None
        )
        return ca.CacheSystemConfigResponse(
            revision=doc.revision,
            config=doc.cache,
            secrets=ca.CacheSecretSlotsStatus(qdrant_configured=self.qdrant_configured),
            embedding_fingerprint=self.embedding_fingerprint,
            effective_qdrant_collection=eff,
        )

    async def _get_cache(self, *_args: object) -> ca.CacheSystemConfigResponse:
        return self._make_cache_resp(self.sys_doc)

    async def _build_cache_resp(
        self, doc: sm.SystemSettingsDocument, _store: object, **_kw: object
    ) -> ca.CacheSystemConfigResponse:
        return self._make_cache_resp(doc)

    async def _read_cache_in_session(
        self, _repo: object, _session: AsyncSession
    ) -> sm.SystemCacheDefaults:
        return self.sys_doc.cache

    async def _sync_vector_in_session(
        self,
        _repo: object,
        _session: AsyncSession,
        _store: object,
        _principal: UserPrincipal,
        **kw: Any,
    ) -> sm.SystemSettingsDocument:
        self.cache_sync_calls.append(dict(kw))
        if self.fail_vector_sync is not None:
            raise self.fail_vector_sync
        new_cache = self.sys_doc.cache.model_copy(
            update={
                "backend": kw["backend"],
                "qdrant_url": kw["qdrant_url"],
                "qdrant_collection": kw["qdrant_collection"],
            }
        )
        if kw.get("qdrant_api_key") is not None:
            self.qdrant_configured = True
        elif kw.get("clear_qdrant_api_key"):
            self.qdrant_configured = False
        self.sys_doc = self.sys_doc.model_copy(
            update={"revision": self.sys_doc.revision + 1, "cache": new_cache}
        )
        return self.sys_doc

    async def _probe_vector(
        self,
        _repo: object,
        store: object,
        _principal: object,
        req: ca.CacheConnectionTestRequest,
        **kw: object,
    ) -> ca.CacheConnectionTestResponse:
        self.vector_probe_calls.append({"store": store, "req": req, **kw})
        return self.vector_probe_resp

    def _settings_repo(self, session: AsyncSession) -> Any:
        _, _, staged = cast(tuple[dict[str, str], set[str], dict[str, StoredSettings]], session)

        class _Repo:
            async def get(self, namespace: str) -> StoredSettings | None:
                return staged.get(namespace)

            async def compare_and_set(
                self,
                *,
                namespace: str,
                schema_version: int,
                document: dict[str, Any],
                expected_revision: int,
            ) -> bool:
                cur = staged.get(namespace)
                cur_rev = 0 if cur is None else cur.revision
                if cur_rev != expected_revision:
                    return False
                staged[namespace] = StoredSettings(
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
        mp.setattr(cs, "build_cache_config_response", self._build_cache_resp)
        mp.setattr(cs, "read_system_cache_in_session", self._read_cache_in_session)
        mp.setattr(cs, "sync_system_cache_vector_in_session", self._sync_vector_in_session)
        mp.setattr(cs, "require_system_write", self._require_write)
        mp.setattr(cap, "test_connection", self._probe_vector)
        mp.setattr(dm, "migration_head", lambda: "rev_head_001")
        return svc.StorageAdminService(
            cast(SQLiteRepository, self),
            cast(AsyncSecretStore | None, self.vault),
        )


class _FakeSqlDriver:
    def __init__(
        self,
        outcome: svc.SqlProbeOutcome | None = None,
        *,
        err: Exception | None = None,
    ) -> None:
        self.outcome = outcome or svc.SqlProbeOutcome(reachable=True, permissions_ok=True)
        self.err = err
        self.calls: list[tuple[sa.SqlStorageConfig, str | None, str]] = []

    async def probe(
        self, config: sa.SqlStorageConfig, *, password: str | None, expected_head: str
    ) -> svc.SqlProbeOutcome:
        self.calls.append((config, password, expected_head))
        if self.err is not None:
            raise self.err
        return self.outcome


@pytest.mark.parametrize(
    ("raw", "engine", "host", "port", "db", "user", "pw", "ssl_mode", "dep"),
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
    ssl_mode: str,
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
    assert (cfg.ssl_mode, cfg.deployment_mode) == (ssl_mode, dep)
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


def test_parse_auth_headers_and_model_validators() -> None:
    assert sa.parse_auth_headers('{"X-API-Key": "tok1", "X-Org": "acme"}') == {
        "X-API-Key": "tok1",
        "X-Org": "acme",
    }
    assert sa.parse_auth_headers("Authorization: Bearer abc\nX-Tenant: t1\n") == {
        "Authorization": "Bearer abc",
        "X-Tenant": "t1",
    }
    assert sa.parse_auth_headers("   ") == {}
    for bad in (
        "{bad-json",
        '["list"]',
        '{"Bad Key": "v"}',
        "no-colon",
        "X-A: val\x00",
        "Host: evil.com",
        "Content-Length: 99",
        "Transfer-Encoding: chunked",
        "Connection: close",
        "Content-Type: text/plain",
    ):
        with pytest.raises(ValueError):
            sa.parse_auth_headers(bad)

    for bad_col in ("bad..col", "valid_name\n"):
        with pytest.raises(ValidationError):
            sa.VectorStorageConfig(collection_name=bad_col)

    view = sa.VectorStorageView()
    assert all(isinstance(entry, sa.VectorEngineCatalogEntry) for entry in view.available_engines)


def test_merge_sql_update_ipv6_smuggling_and_dsn_reset() -> None:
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

    # Blocker 8: pasting a same-engine DSN without username clears old username & ssl_mode.
    replaced, pw2 = svc.merge_sql_update(
        merged,
        sa.SqlStorageUpdate(dsn=SecretStr("postgresql://new.example.com/fresh")),
        allow_private=False,
    )
    assert replaced.host == "new.example.com"
    assert replaced.database == "fresh"
    assert replaced.username is None
    assert replaced.ssl_mode == "prefer"
    assert pw2 is None

    # Blocker 3: IPv6 hosts allowed when allow_private=True, rejected when allow_private=False.
    v6_local, _ = svc.merge_sql_update(
        base,
        sa.SqlStorageUpdate(engine="postgresql", host="[::1]", database="app"),
        allow_private=True,
    )
    assert v6_local.host == "::1"
    with pytest.raises(ss.SettingsValidationError, match="private"):
        svc.merge_sql_update(
            base,
            sa.SqlStorageUpdate(engine="postgresql", host="::1", database="app"),
            allow_private=False,
        )
    v6_pub, _ = svc.merge_sql_update(
        base,
        sa.SqlStorageUpdate(engine="postgresql", host="2001:4860:4860::8888", database="app"),
        allow_private=False,
    )
    assert v6_pub.host == "2001:4860:4860::8888"

    # Blocker 3: host smuggling characters rejected cleanly.
    for bad_host in (
        "db.example.com/evil",
        "user@db.example.com",
        "db.example.com?q=1",
        "db.example.com#frag",
        "db.example.com%2f",
        "db.example.com\\evil",
        "db.example.com:5432",
    ):
        with pytest.raises(ss.SettingsValidationError, match="invalid characters"):
            svc.merge_sql_update(
                base,
                sa.SqlStorageUpdate(engine="postgresql", host=bad_host, database="app"),
                allow_private=True,
            )

    with pytest.raises(ss.SettingsValidationError, match="does not match"):
        svc.merge_sql_update(
            base,
            sa.SqlStorageUpdate(engine="mysql", dsn=SecretStr("postgresql://u:p@db.io/app")),
            allow_private=True,
        )
    with pytest.raises(ValidationError):
        sa.SqlStorageUpdate(password=SecretStr("pw"), clear_password=True)


def test_sql_restart_required_full_connection_identity() -> None:
    sqlite_repo = cast(SQLiteRepository, _Harness(db_path=Path("/tmp/active.db")))
    same_sqlite = sa.SqlStorageConfig(engine="sqlite", database="/tmp/active.db")
    other_sqlite = sa.SqlStorageConfig(engine="sqlite", database="/tmp/other.db")
    assert svc.sql_restart_required(sqlite_repo, same_sqlite) is False
    assert svc.sql_restart_required(sqlite_repo, other_sqlite) is True

    pg_url = SimpleNamespace(
        host="pg.example.com",
        port=5432,
        database="poly",
        username="admin",
        query={"sslmode": "require"},
    )
    pg_repo = cast(SQLiteRepository, _Harness(dialect="postgresql", engine_url=pg_url))
    matching = sa.SqlStorageConfig(
        engine="postgresql",
        host="pg.example.com",
        port=5432,
        database="poly",
        username="admin",
        ssl_mode="require",
    )
    diff_host = matching.model_copy(update={"host": "pg2.example.com"})
    diff_port = matching.model_copy(update={"port": 5433})
    diff_ssl = matching.model_copy(update={"ssl_mode": "verify-full"})
    assert svc.sql_restart_required(pg_repo, matching) is False
    assert svc.sql_restart_required(pg_repo, diff_host) is True
    assert svc.sql_restart_required(pg_repo, diff_port) is True
    assert svc.sql_restart_required(pg_repo, diff_ssl) is True


@pytest.mark.asyncio
async def test_sqlite_non_secret_updates_work_without_secret_store(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Blocker 2: non-secret Vector & OTel updates on SQLite MUST succeed with secret_store=None.
    h = _Harness(no_store=True)
    service = h.install(monkeypatch)

    res = await service.update_config(
        _ADMIN,
        sa.StorageConfigUpdate(
            expected_revision=0,
            vector=sa.VectorStorageUpdate(
                engine="qdrant",
                endpoint_url="https://qdrant.example.com",
                collection_name="docs_v1",
            ),
            otel=sa.OtelStorageUpdate(mode="local", retention_days=14),
        ),
    )
    assert res.revision == 1
    assert h.stored["storage"].document["vault_revision"] == 0
    assert res.vector.engine == "qdrant"
    assert res.otel.retention_days == 14


@pytest.mark.asyncio
async def test_sql_config_vault_cas_cutover_tombstoning_and_corrupt_schema(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    h = _Harness()
    service = h.install(monkeypatch)
    assert h.vault is not None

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
                engine="postgresql", host="other.cloud.io", database="prod", username="pguser"
            ),
        ),
    )
    assert res2.revision == 2
    assert res2.sql.password_configured is False
    assert "storage.sql_password.r1" in h.vault.tombstones
    assert "storage.sql_password.r2" in h.vault.tombstones

    # Blocker 2: changing host again when NO password is stored must NOT bump vault_revision.
    res3 = await service.update_config(
        _ADMIN,
        sa.StorageConfigUpdate(
            expected_revision=2,
            sql=sa.SqlStorageUpdate(engine="sqlite", database="polyweb.db"),
        ),
    )
    assert res3.revision == 3
    assert h.stored["storage"].document["vault_revision"] == 2

    # CAS mismatch, unauthorized viewer, and vault conflict.
    with pytest.raises(ss.SettingsRevisionConflict):
        await service.update_config(
            _ADMIN, sa.StorageConfigUpdate(expected_revision=1, sql=sa.SqlStorageUpdate())
        )
    with pytest.raises(AuthorizationDenied):
        await service.update_config(
            _VIEWER, sa.StorageConfigUpdate(expected_revision=3, sql=sa.SqlStorageUpdate())
        )
    h.vault.fail_slot = ("storage.sql_password.r3", SecretSlotConflict("conflict"))
    with pytest.raises(ss.SettingsConflict):
        await service.update_config(
            _ADMIN,
            sa.StorageConfigUpdate(
                expected_revision=3,
                sql=sa.SqlStorageUpdate(
                    engine="postgresql",
                    host="other.cloud.io",
                    database="prod",
                    password=SecretStr("new-pw"),
                ),
            ),
        )

    # Nit 5: unsupported schema_version and corrupt stored document raise SettingsCorrupt.
    h.stored["storage"] = StoredSettings(
        namespace="storage", schema_version=99, document={}, revision=3
    )
    with pytest.raises(ss.SettingsCorrupt, match="unsupported schema"):
        await service.get_config(_ADMIN)
    h.stored["storage"] = StoredSettings(
        namespace="storage", schema_version=1, document={"sql": {"engine": "oracle"}}, revision=3
    )
    with pytest.raises(ss.SettingsCorrupt, match="invalid"):
        await service.get_config(_ADMIN)


@pytest.mark.asyncio
async def test_vector_atomic_rollback_partial_updates_and_otel_runtime(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    h = _Harness()
    service = h.install(monkeypatch)

    # Adapter-ready vector engines are rejected cleanly.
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

    # Blocker 8: setting OTel credentials when endpoint_url is None is rejected.
    with pytest.raises(ss.SettingsValidationError, match="endpoint_url"):
        await service.update_config(
            _ADMIN,
            sa.StorageConfigUpdate(
                expected_revision=0,
                otel=sa.OtelStorageUpdate(mode="local", api_key=SecretStr("orphan-key")),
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
                retention_days=30,
                batch_export_interval_ms=2500,
            ),
        ),
    )
    assert len(h.cache_sync_calls) == 1
    assert res.vector.effective_collection_name == "custom_vectors__fp-abc123"
    assert res.otel.api_key_configured is True

    # Blocker 8: partial OTel update preserves mode, endpoint_url, protocol, and vault secrets.
    partial_res = await service.update_config(
        _ADMIN,
        sa.StorageConfigUpdate(
            expected_revision=1,
            otel=sa.OtelStorageUpdate(retention_days=14),
            vector=sa.VectorStorageUpdate(timeout_seconds=18.0),
        ),
    )
    assert partial_res.otel.mode == "dual"
    assert partial_res.otel.endpoint_url == "https://otlp.example.com"
    assert partial_res.otel.retention_days == 14
    assert partial_res.otel.api_key_configured is True
    assert partial_res.otel.auth_headers_configured is True
    assert partial_res.vector.engine == "qdrant"
    assert partial_res.vector.endpoint_url == "https://qdrant.example.com"
    assert partial_res.vector.timeout_seconds == 18.0

    # Blocker 7: load_otel_runtime returns credentials and hides them from repr.
    rt = await service.load_otel_runtime()
    assert rt.config.mode == "dual"
    assert rt.api_key == "otel-secret-1"
    assert rt.auth_headers == {"X-Org": "acme-secret"}
    assert "otel-secret-1" not in repr(rt)
    assert "acme-secret" not in repr(rt)

    # Blocker 4: failure during in-session vector sync rolls back storage + vault atomically.
    h.fail_vector_sync = SecretSlotConflict("qdrant slot conflict")
    with pytest.raises(ss.SettingsConflict):
        await service.update_config(
            _ADMIN,
            sa.StorageConfigUpdate(
                expected_revision=2,
                sql=sa.SqlStorageUpdate(
                    engine="postgresql",
                    host="pg.example.com",
                    database="prod",
                    password=SecretStr("should-rollback"),
                ),
                vector=sa.VectorStorageUpdate(collection_name="rolled_back_col"),
            ),
        )
    assert h.stored["storage"].revision == 2
    assert h.vault is not None and "storage.sql_password.r2" not in h.vault.slots


@pytest.mark.asyncio
async def test_sql_probe_driver_origin_and_vault_exception_scrubbing(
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

    # Blocker 6: vault-loaded secret MUST be scrubbed even when sql_driver raises!
    boom_drv = _FakeSqlDriver(err=RuntimeError("driver exploded with vault-pw-999"))
    boom_res = await service.test_connection(
        _ADMIN, sa.StorageTestConnectionRequest(pillar="sql"), sql_driver=boom_drv
    )
    assert boom_res.ok is False
    assert boom_res.error is not None
    assert "vault-pw-999" not in boom_res.error

    # Alembic revision mismatch fails pre-flight clearly.
    bad_rev = _FakeSqlDriver(
        svc.SqlProbeOutcome(reachable=True, permissions_ok=True, alembic_revision="old_rev_000")
    )
    rev_res = await service.test_connection(
        _ADMIN, sa.StorageTestConnectionRequest(pillar="sql"), sql_driver=bad_rev
    )
    assert rev_res.ok is False
    assert rev_res.error is not None and "Alembic schema mismatch" in rev_res.error


@pytest.mark.asyncio
async def test_otel_toctou_redirect_grpc_tls_and_vector_clear_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    h = _Harness()
    service = h.install(monkeypatch)
    assert h.vault is not None
    await service.update_config(
        _ADMIN,
        sa.StorageConfigUpdate(
            expected_revision=0,
            otel=sa.OtelStorageUpdate(
                mode="otlp",
                endpoint_url="https://origin-a.example.com",
                protocol="otlp_http",
                api_key=SecretStr("tok-origin-a"),
                auth_headers=SecretStr("X-Env: hdr-origin-a"),
            ),
        ),
    )

    # Blocker 1: concurrent vault rotation to Origin B during probe MUST NOT leak Origin B secrets.
    orig_load = service._load_doc
    rotated = False

    async def _racing_load(session: AsyncSession | None = None) -> tuple[sa.StorageDocument, int]:
        nonlocal rotated
        doc, rev = await orig_load(session)
        if not rotated and session is None:
            rotated = True
            h.vault.slots["storage.otel_api_key.r2"] = "tok-origin-b-LEAK"
            h.vault.slots["storage.otel_auth_headers.r2"] = '{"X-Env": "hdr-origin-b-LEAK"}'
            h.stored["storage"] = StoredSettings(
                namespace="storage",
                schema_version=1,
                document={
                    **h.stored["storage"].document,
                    "vault_revision": 2,
                    "otel": {
                        **h.stored["storage"].document["otel"],
                        "endpoint_url": "https://origin-b.example.com",
                    },
                },
                revision=2,
            )
        return doc, rev

    monkeypatch.setattr(service, "_load_doc", _racing_load)
    seen_calls: list[dict[str, Any]] = []

    class _SpyHttpClient(httpx.AsyncClient):
        async def post(self, url: Any, **kwargs: Any) -> httpx.Response:
            seen_calls.append({"url": str(url), **kwargs})
            return httpx.Response(200, json={})

    async with _SpyHttpClient() as client:
        res = await service.test_connection(
            _ADMIN, sa.StorageTestConnectionRequest(pillar="otel"), http_client=client
        )
    assert res.ok is True
    assert seen_calls[0]["follow_redirects"] is False
    assert seen_calls[0]["timeout"] == 5.0
    assert seen_calls[0]["headers"]["Authorization"] == "Bearer tok-origin-a"
    assert seen_calls[0]["headers"]["X-Env"] == "hdr-origin-a"
    assert "tok-origin-b-LEAK" not in str(seen_calls[0])
    assert "hdr-origin-b-LEAK" not in str(seen_calls[0])

    # Blocker 6: vault OTel secret scrubbed when injected client raises unexpectedly.
    class _RaisingClient(httpx.AsyncClient):
        async def post(self, url: Any, **kwargs: Any) -> httpx.Response:
            raise RuntimeError("transport failed with tok-origin-b-LEAK and hdr-origin-b-LEAK")

    async with _RaisingClient() as client:
        fail_res = await service.test_connection(
            _ADMIN, sa.StorageTestConnectionRequest(pillar="otel"), http_client=client
        )
    assert fail_res.ok is False
    assert fail_res.error is not None
    assert "tok-origin-b-LEAK" not in fail_res.error
    assert "hdr-origin-b-LEAK" not in fail_res.error

    # Blocker 6: vector probe with clear_api_key=True passes secret_store=None + Nit 5 eff_col.
    v_res = await service.test_connection(
        _ADMIN,
        sa.StorageTestConnectionRequest(
            pillar="vector",
            vector=sa.VectorStorageUpdate(
                engine="qdrant",
                endpoint_url="https://qdrant.example.com",
                collection_name="draft_col",
                clear_api_key=True,
            ),
        ),
    )
    assert v_res.ok is True
    assert h.vector_probe_calls[-1]["store"] is None
    assert h.vector_probe_calls[-1]["req"].qdrant_api_key is None
    assert v_res.details["effective_collection_name"] == resolve_qdrant_collection_name(
        "draft_col", "fp-abc123"
    )

    # Nit 5: OTLP gRPC probe uses TLS for https:// and TCP for http://.
    grpc_calls: list[dict[str, Any]] = []

    class _FakeWriter:
        def close(self) -> None:
            return None

        async def wait_closed(self) -> None:
            return None

    async def _fake_open(host: str, port: int, **kwargs: Any) -> tuple[object, _FakeWriter]:
        grpc_calls.append({"host": host, "port": port, **kwargs})
        return object(), _FakeWriter()

    monkeypatch.setattr(asyncio, "open_connection", _fake_open)
    tls_res = await service.test_connection(
        _ADMIN,
        sa.StorageTestConnectionRequest(
            pillar="otel",
            otel=sa.OtelStorageUpdate(
                mode="otlp", endpoint_url="https://grpc.example.com", protocol="otlp_grpc"
            ),
        ),
    )
    assert tls_res.ok is True
    assert tls_res.details["probe_mode"] == "tls_connect"
    assert isinstance(grpc_calls[-1]["ssl"], ssl.SSLContext)
    assert grpc_calls[-1]["server_hostname"] == "grpc.example.com"

    tcp_res = await service.test_connection(
        _ADMIN,
        sa.StorageTestConnectionRequest(
            pillar="otel",
            otel=sa.OtelStorageUpdate(
                mode="otlp", endpoint_url="http://grpc.example.com:4317", protocol="otlp_grpc"
            ),
        ),
    )
    assert tcp_res.ok is True
    assert tcp_res.details["probe_mode"] == "tcp_connect"
    assert grpc_calls[-1]["ssl"] is None

    # OTel none, local, cross-origin, HTTP 302/401, and adapter-ready vector engine paths.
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

    redir_resp = httpx.Response(302, headers={"Location": "https://x"})
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _r: redir_resp)) as client:
        redir = await service.test_connection(
            _ADMIN,
            sa.StorageTestConnectionRequest(
                pillar="otel",
                otel=sa.OtelStorageUpdate(mode="otlp", endpoint_url="https://other.example.com"),
            ),
            http_client=client,
        )
    assert redir.ok is False and redir.details["http_status"] == 302

    v_unsup = await service.test_connection(
        _ADMIN,
        sa.StorageTestConnectionRequest(
            pillar="vector",
            vector=sa.VectorStorageUpdate(
                engine="pinecone", endpoint_url="https://idx.pinecone.io"
            ),
        ),
    )
    assert v_unsup.ok is False and v_unsup.details["status"] == "adapter_ready"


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

    # Blocker 5: MySQL verify-full creates verified SSLContext and caps timeout at 10s.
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
    ctx_full = seen[-1]["connect_args"]["ssl"]
    assert isinstance(ctx_full, ssl.SSLContext)
    assert ctx_full.check_hostname is True
    assert ctx_full.verify_mode == ssl.CERT_REQUIRED

    # MySQL verify-ca, require, disable mappings.
    await driver.probe(
        mysql_full.model_copy(update={"ssl_mode": "verify-ca"}), password=None, expected_head="h"
    )
    ctx_ca = seen[-1]["connect_args"]["ssl"]
    assert isinstance(ctx_ca, ssl.SSLContext) and ctx_ca.check_hostname is False
    assert ctx_ca.verify_mode == ssl.CERT_REQUIRED

    await driver.probe(
        mysql_full.model_copy(update={"ssl_mode": "require"}), password=None, expected_head="h"
    )
    ctx_req = seen[-1]["connect_args"]["ssl"]
    assert isinstance(ctx_req, ssl.SSLContext) and ctx_req.verify_mode == ssl.CERT_NONE

    await driver.probe(
        mysql_full.model_copy(update={"ssl_mode": "disable"}), password=None, expected_head="h"
    )
    assert "ssl" not in seen[-1]["connect_args"]

    # PostgreSQL sslmode and timeout cap + generic driver failure handling.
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
    assert seen[-1]["connect_args"] == {"connect_timeout": 10, "sslmode": "verify-full"}

    class _FailEngine(_FakeEngine):
        def connect(self) -> _FakeConn:
            raise RuntimeError("connection refused")

    monkeypatch.setattr(sap, "create_engine", lambda *_a, **_kw: _FailEngine())
    fail_res = await driver.probe(pg_cfg, password=None, expected_head="0021_head")
    assert fail_res.reachable is False and "connection refused" in (fail_res.error or "")

    # Missing driver handled cleanly.
    def _missing(*_a: object, **_kw: object) -> None:
        raise ModuleNotFoundError("pymysql")

    monkeypatch.setattr(sap, "create_engine", _missing)
    miss = await driver.probe(mysql_full, password=None, expected_head="0021_head")
    assert miss.reachable is False and "mysql+pymysql" in (miss.error or "")

    # Blocker 6: SQLite probe rejects special specs, directories, and missing files non-oracularly.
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

    # Valid SQLite file succeeds in read-only mode.
    real_db = tmp_path / "probe.db"
    with closing(sqlite3.connect(real_db)) as conn:
        conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
        conn.execute("INSERT INTO alembic_version (version_num) VALUES ('0021_head')")
        conn.commit()
    ok_sqlite = sap.probe_sqlite_file(real_db)
    assert ok_sqlite.reachable is True
    assert ok_sqlite.permissions_ok is True
    assert ok_sqlite.alembic_revision == "0021_head"
