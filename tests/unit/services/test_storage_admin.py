"""Unit tests for enterprise storage admin service, DSN parsing, vault CAS, and probes."""

from __future__ import annotations

import asyncio
import ssl
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from uuid import uuid4

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncSession

from polyweb.infrastructure.encrypted_store import PreEncryptedSecretSlot, SecretSlotConflict
from polyweb.infrastructure.secrets import AsyncSecretStore
from polyweb.infrastructure.ssrf_network import PinnedGrpcTarget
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


class _PreEncryptVault(_SessionVault):
    def __init__(self, initial: dict[str, str] | None = None) -> None:
        super().__init__(initial)
        self.pre_encrypted: list[str] = []
        self.pre_written: list[str] = []
        self.tx_active = False

    def encrypt_slot(self, name: str, value: str) -> PreEncryptedSecretSlot:
        assert not self.tx_active, "pre-encryption must happen BEFORE BEGIN IMMEDIATE"
        self.pre_encrypted.append(name)
        return PreEncryptedSecretSlot(name=name, payload_json=f"enc:{value}")

    async def has_active_slot_in_session(self, session: AsyncSession, name: str) -> bool:
        return await self.get_in_session(session, name) is not None

    async def write_preencrypted_slot_in_session(
        self, session: AsyncSession, slot: PreEncryptedSecretSlot
    ) -> None:
        if self.fail_slot is not None and self.fail_slot[0] == slot.name:
            raise self.fail_slot[1]
        self.pre_written.append(slot.name)
        writes, _, _ = cast(tuple[dict[str, str], set[str], dict[str, StoredSettings]], session)
        writes[slot.name] = slot.payload_json.removeprefix("enc:")


class _TxSession:
    def __init__(
        self, writes: dict[str, str], tombs: set[str], staged: dict[str, StoredSettings]
    ) -> None:
        self.writes, self.tombs, self.staged = writes, tombs, staged

    def __iter__(self) -> Any:
        return iter((self.writes, self.tombs, self.staged))

    def __getitem__(self, idx: int) -> Any:
        return (self.writes, self.tombs, self.staged)[idx]

    async def get(self, _model: object, _key: str) -> None:
        return None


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
        yield cast(AsyncSession, _TxSession({}, set(), dict(self.stored)))

    async def _run_system_tx(
        self,
        actor: UserPrincipal,
        op: Callable[[AsyncSession], Awaitable[Any]],
        *,
        expected_revisions: dict[str, int] | None = None,
        **_kw: object,
    ) -> Any:
        if actor.id != _ADMIN.id:
            raise _DENIED
        tx = _TxSession({}, set(), dict(self.stored))
        if isinstance(self.vault, _PreEncryptVault):
            self.vault.tx_active = True
        try:
            if expected_revisions:
                for ns, exp in expected_revisions.items():
                    if ns == sm.SETTINGS_NAMESPACE:
                        if self.sys_doc.revision != exp:
                            raise ss.SettingsRevisionConflict()
                    else:
                        cur = tx.staged.get(ns)
                        if (0 if cur is None else cur.revision) != exp:
                            raise ss.SettingsRevisionConflict()
            result = await op(cast(AsyncSession, tx))
        except SecretSlotConflict as exc:
            raise ss.SettingsConflict("SETTINGS_CONFLICT", "storage vault slot conflict") from exc
        finally:
            if isinstance(self.vault, _PreEncryptVault):
                self.vault.tx_active = False
        if self.vault is not None:
            self.vault.commit((tx.writes, tx.tombs, tx.staged))
        self.stored = tx.staged
        return result

    async def _cas_namespace_in_session(
        self,
        session: AsyncSession,
        *,
        namespace: str,
        schema_version: int,
        document: dict[str, Any],
        expected_revision: int,
    ) -> StoredSettings:
        _, _, staged = cast(tuple[dict[str, str], set[str], dict[str, StoredSettings]], session)
        cur = staged.get(namespace)
        cur_rev = 0 if cur is None else cur.revision
        if cur_rev != expected_revision:
            raise ss.SettingsRevisionConflict()
        saved = StoredSettings(
            namespace=namespace,
            schema_version=schema_version,
            document=dict(document),
            revision=cur_rev + 1,
        )
        staged[namespace] = saved
        return saved

    async def _get_system_settings(self, actor: UserPrincipal) -> sm.SystemSettingsDocument:
        if actor.id != _ADMIN.id:
            raise _DENIED
        return self.sys_doc

    async def _require_write(self, _repo: object, actor: UserPrincipal) -> None:
        if actor.id != _ADMIN.id:
            raise _DENIED

    async def _record_event(self, _session: object, **kw: object) -> None:
        self.events.append(dict(kw))

    def _make_cache_resp(
        self, doc: sm.SystemSettingsDocument, *, allow_private_endpoints: bool = False
    ) -> ca.CacheSystemConfigResponse:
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
            allow_private_endpoints=allow_private_endpoints,
        )

    async def _get_cache(self, *_args: object, **kw: Any) -> ca.CacheSystemConfigResponse:
        return self._make_cache_resp(
            self.sys_doc, allow_private_endpoints=bool(kw.get("allow_private_endpoints", False))
        )

    async def _build_cache_resp(
        self, doc: sm.SystemSettingsDocument, _store: object, **kw: Any
    ) -> ca.CacheSystemConfigResponse:
        return self._make_cache_resp(
            doc, allow_private_endpoints=bool(kw.get("allow_private_endpoints", False))
        )

    async def _read_cache_in_session(
        self, _repo: object, _session: AsyncSession, *_args: object, **_kw: object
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
        if kw["expected_revision"] != self.sys_doc.revision:
            raise ss.SettingsRevisionConflict()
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
        settings_stub = SimpleNamespace(
            run_system_transaction=self._run_system_tx,
            cas_namespace_in_session=self._cas_namespace_in_session,
            get_system_settings=self._get_system_settings,
        )
        mp.setattr(svc, "SystemSettingsRepository", self._settings_repo)
        mp.setattr(ss, "SettingsService", lambda _repo: settings_stub)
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
            expected_cache_revision=2,
            vector=sa.VectorStorageUpdate(
                engine="qdrant",
                endpoint_url="https://qdrant.example.com",
                collection_name="docs_v1",
            ),
            otel=sa.OtelStorageUpdate(mode="local", retention_days=14),
        ),
    )
    assert res.revision == 1 and res.cache_revision == 3 and res.allow_private_endpoints is False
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
                    expected_cache_revision=2,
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
            expected_cache_revision=2,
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
    assert res.cache_revision == 3
    assert res.vector.effective_collection_name == "custom_vectors__fp-abc123"
    assert res.otel.api_key_configured is True

    # Blocker 8: partial OTel update preserves mode, endpoint_url, protocol, and vault secrets.
    partial_res = await service.update_config(
        _ADMIN,
        sa.StorageConfigUpdate(
            expected_revision=1,
            expected_cache_revision=3,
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

    # Dual-revision CAS: intervening Cache-only edit rejects stale Storage vector save with 409.
    h.sys_doc = h.sys_doc.model_copy(update={"revision": h.sys_doc.revision + 1})
    with pytest.raises(ss.SettingsRevisionConflict):
        await service.update_config(
            _ADMIN,
            sa.StorageConfigUpdate(
                expected_revision=2,
                expected_cache_revision=4,
                vector=sa.VectorStorageUpdate(collection_name="stale_col"),
            ),
        )
    assert h.stored["storage"].revision == 2

    # Blocker 4: failure during in-session vector sync rolls back storage + vault atomically.
    h.fail_vector_sync = SecretSlotConflict("qdrant slot conflict")
    with pytest.raises(ss.SettingsConflict):
        await service.update_config(
            _ADMIN,
            sa.StorageConfigUpdate(
                expected_revision=2,
                expected_cache_revision=5,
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
async def test_pre_encryption_runs_before_begin_immediate_and_sql_only_ignores_cache_bump(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    vault = _PreEncryptVault()
    h = _Harness(vault=vault)
    service = h.install(monkeypatch)
    # Intervening cache edit bumps settings rev 2 -> 9; SQL-only save still succeeds.
    h.sys_doc = h.sys_doc.model_copy(update={"revision": 9})
    res = await service.update_config(
        _ADMIN,
        sa.StorageConfigUpdate(
            expected_revision=0,
            sql=sa.SqlStorageUpdate(
                engine="postgresql",
                host="pg.example.com",
                database="prod",
                password=SecretStr("pre-enc-pw"),
            ),
        ),
        allow_private=True,
    )
    assert res.revision == 1 and res.cache_revision == 9 and res.allow_private_endpoints is True
    assert vault.pre_encrypted == ["storage.sql_password.r1"]
    assert vault.pre_written == ["storage.sql_password.r1"]
    assert vault.slots["storage.sql_password.r1"] == "pre-enc-pw"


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
                engine="postgresql", host="evil.example.com", port=5432, database="other"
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
        @asynccontextmanager
        async def stream(
            self, method: str, url: Any, **kwargs: Any
        ) -> AsyncIterator[httpx.Response]:
            seen_calls.append({"method": method, "url": str(url), **kwargs})
            yield httpx.Response(200, json={})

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
        @asynccontextmanager
        async def stream(
            self, method: str, url: Any, **kwargs: Any
        ) -> AsyncIterator[httpx.Response]:
            raise RuntimeError("transport failed with tok-origin-b-LEAK and hdr-origin-b-LEAK")
            yield httpx.Response(500)

    async with _RaisingClient() as client:
        fail_res = await service.test_connection(
            _ADMIN, sa.StorageTestConnectionRequest(pillar="otel"), http_client=client
        )
    assert fail_res.ok is False
    assert fail_res.error == "Storage probe failed (RuntimeError)"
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

    async def _fake_grpc_target(url: str, *, allow_private: bool) -> PinnedGrpcTarget:
        del allow_private
        parsed = httpx.URL(url)
        use_tls = parsed.scheme == "https"
        return PinnedGrpcTarget(
            host=parsed.host,
            ips=("93.184.216.34",),
            port=parsed.port or (443 if use_tls else 4317),
            use_tls=use_tls,
            ssl_target_name_override=parsed.host,
        )

    monkeypatch.setattr(asyncio, "open_connection", _fake_open)
    monkeypatch.setattr(sap, "resolve_pinned_grpc_target", _fake_grpc_target)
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
async def test_postgres_default_doc_and_vector_probe_domain_error_propagation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pg_url = SimpleNamespace(
        host="pg.prod.example.com",
        port=5432,
        database="polyweb_prod",
        username="app",
        query={"sslmode": ("require",)},
    )
    h = _Harness(dialect="postgresql", engine_url=pg_url)
    service = h.install(monkeypatch)

    initial = await service.get_config(_ADMIN)
    assert initial.sql.active_engine == "postgresql"
    assert initial.sql.configured_engine == "postgresql"
    assert initial.sql.host == "pg.prod.example.com"
    assert initial.sql.database == "polyweb_prod"
    assert initial.sql.ssl_mode == "require"
    assert initial.sql.restart_required is False

    updated = await service.update_config(
        _ADMIN,
        sa.StorageConfigUpdate(expected_revision=0, otel=sa.OtelStorageUpdate(retention_days=14)),
    )
    assert updated.sql.engine == "postgresql"
    assert updated.sql.host == "pg.prod.example.com"
    assert updated.sql.restart_required is False

    # Missing host on saved external SQL config returns a clean probe error.
    no_host_h = _Harness(dialect="postgresql", engine_url=None)
    no_host_svc = no_host_h.install(monkeypatch)
    no_host_res = await no_host_svc.test_connection(
        _ADMIN, sa.StorageTestConnectionRequest(pillar="sql")
    )
    assert no_host_res.ok is False and "requires host" in (no_host_res.error or "")

    # Permissions denied on reachable SQL probe sets a clear permission error.
    no_perm = _FakeSqlDriver(
        svc.SqlProbeOutcome(reachable=True, permissions_ok=False, alembic_revision="rev_head_001")
    )
    perm_res = await service.test_connection(
        _ADMIN, sa.StorageTestConnectionRequest(pillar="sql"), sql_driver=no_perm
    )
    assert perm_res.ok is False and "permissions" in (perm_res.error or "")

    for exc in (
        ss.SettingsCorrupt("corrupt system cache"),
        _DENIED,
        ss.SettingsStorageUnavailable("db down"),
    ):

        async def _boom(*_a: object, _e: Exception = exc, **_k: object) -> Any:
            raise _e

        monkeypatch.setattr(cs, "get_system_cache_config", _boom)
        with pytest.raises(type(exc)):
            await service.test_connection(_ADMIN, sa.StorageTestConnectionRequest(pillar="vector"))
