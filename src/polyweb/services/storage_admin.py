"""Enterprise storage admin service, vault CAS, OTel runtime reader, and probes."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import sqlite3
import time
from collections.abc import Sequence
from contextlib import closing, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final, Protocol, cast
from urllib.parse import urlsplit

import httpx
from sqlalchemy import URL, create_engine, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from polyweb.infrastructure.encrypted_store import SecretSlotConflict
from polyweb.infrastructure.secrets import AsyncSecretStore
from polyweb.models import cache as cm
from polyweb.models import cache_admin as ca
from polyweb.models import projects as pm
from polyweb.models import storage_admin as sa
from polyweb.models.users import UserPrincipal
from polyweb.persistence import database_migrations as dm
from polyweb.persistence.settings import SystemSettingsRepository
from polyweb.persistence.storage import SQLiteRepository
from polyweb.persistence.transactions import run_serialized
from polyweb.services import cache_admin as cs
from polyweb.services import cache_admin_probes as cap
from polyweb.services import settings as ss
from polyweb.services.audit_events import record_system_event
from polyweb.services.authorization import ScopedAuthorizationService
from polyweb.services.control_access import require_system_permission

_LOGGER = logging.getLogger(__name__)
STORAGE_VAULT_SLOTS: Final = ("sql_password", "otel_api_key", "otel_auth_headers")
_DSN_RE = re.compile(r"(?i)\b(?:postgres(?:ql)?|mysql|mariadb|sqlite)(?:\+[a-z0-9_]+)?://\S+")
_DSN_KEYS = frozenset({"deployment_mode", "host", "port", "database", "username"})
_VECTOR_SECRET_FIELDS = frozenset({"api_key", "clear_api_key"})
_OTEL_SECRET_FIELDS = frozenset({"api_key", "clear_api_key", "auth_headers", "clear_auth_headers"})
type _ProbeResult = tuple[bool, dict[str, Any], str | None, tuple[str | None, ...]]


@dataclass(frozen=True, slots=True)
class OtelRuntimeConfig:
    """Resolved runtime OTel configuration with vault-backed credentials hidden from repr."""

    config: sa.OtelStorageConfig
    api_key: str | None = field(default=None, repr=False)
    auth_headers: dict[str, str] = field(default_factory=dict, repr=False)


@dataclass(frozen=True, slots=True)
class SqlProbeOutcome:
    """Structured outcome returned by a SQL probe driver."""

    reachable: bool
    permissions_ok: bool = False
    alembic_revision: str | None = None
    server_version: str | None = None
    error: str | None = None


class SqlProbeDriver(Protocol):
    """Injectable pre-flight probe seam for SQLite, PostgreSQL, and MySQL."""

    async def probe(
        self, config: sa.SqlStorageConfig, *, password: str | None, expected_head: str
    ) -> SqlProbeOutcome: ...


def storage_vault_slot_name(slot: str, vault_revision: int = 0) -> str:
    """Return the canonical immutable vault slot name ``storage.<slot>.r<vault_revision>``."""
    if slot not in STORAGE_VAULT_SLOTS or vault_revision < 0:
        raise ValueError(f"invalid storage vault slot: {slot!r}")
    return f"storage.{slot}.r{vault_revision}"


def scrub_storage_error(
    raw: str, *, secrets: Sequence[str | None] = (), fallback: str = "Storage probe failed"
) -> str:
    """Scrub DSNs and secret values from probe error messages."""
    redacted = _DSN_RE.sub("[DSN]", raw)
    return cs.sanitize_detail(redacted, secrets=secrets, fallback=fallback)


def sql_origin(cfg: sa.SqlStorageConfig) -> tuple[str, str | None, int | None]:
    """Return the credential-binding origin tuple for SQL vault slot protection."""
    if cfg.engine == "sqlite":
        return ("sqlite", None, None)
    host = (cfg.host or "").lower() or None
    port = cfg.port or sa.DEFAULT_SQL_PORTS.get(cfg.engine)
    return (cfg.engine, host, port)


def active_sql_engine(repo: SQLiteRepository) -> sa.SqlEngine:
    """Inspect the active SQLAlchemy dialect name to report the live primary DB engine."""
    dialect = str(getattr(getattr(getattr(repo, "engine", None), "dialect", None), "name", ""))
    if dialect.startswith("postgres"):
        return "postgresql"
    return "mysql" if dialect.startswith(("mysql", "mariadb")) else "sqlite"


def _validate_endpoint(
    url: str | None, *, allow_private: bool, required_msg: str | None = None
) -> str | None:
    if url is None:
        if required_msg:
            raise ss.SettingsValidationError(required_msg)
        return None
    try:
        cleaned = cm.validate_cache_endpoint_url(url, allow_private=allow_private)
    except ValueError as exc:
        raise ss.SettingsValidationError(str(exc)) from None
    if not cleaned and required_msg:
        raise ss.SettingsValidationError(required_msg)
    return cleaned


def _parse_update_dsn(
    upd: sa.SqlStorageUpdate,
) -> tuple[sa.SqlStorageConfig | None, str | None, bool]:
    raw_dsn = cs.clean_secret(upd.dsn)
    if raw_dsn is None:
        return None, None, False
    try:
        parsed_cfg, parsed_pw, _, explicit_ssl = sa.parse_sql_dsn(raw_dsn)
    except ValueError as exc:
        raise ss.SettingsValidationError(str(exc)) from None
    if "engine" in upd.model_fields_set and upd.engine != parsed_cfg.engine:
        raise ss.SettingsValidationError("SQL engine does not match DSN scheme")
    return parsed_cfg, cs.clean_secret(parsed_pw), explicit_ssl


def merge_sql_update(
    current: sa.SqlStorageConfig,
    update: sa.SqlStorageUpdate,
    *,
    allow_private: bool,
) -> tuple[sa.SqlStorageConfig, str | None]:
    """Merge DSN and structured SQL fields, returning the normalized config and raw password."""
    explicit = update.model_fields_set
    parsed_cfg, parsed_pw, explicit_ssl = _parse_update_dsn(update)
    if "engine" in explicit:
        engine: sa.SqlEngine = update.engine
    elif parsed_cfg is not None:
        engine = parsed_cfg.engine
    else:
        engine = current.engine

    password = cs.clean_secret(update.password) or parsed_pw
    if update.clear_password and password is not None:
        raise ss.SettingsValidationError("cannot both set and clear SQL password")

    base = current.model_dump() if current.engine == engine else sa.SqlStorageConfig().model_dump()
    if parsed_cfg is not None:
        base.update(parsed_cfg.model_dump(include=set(_DSN_KEYS), exclude_none=True))
        if explicit_ssl:
            base["ssl_mode"] = parsed_cfg.ssl_mode
    base.update(update.model_dump(include=explicit & set(sa.SqlStorageConfig.model_fields)))
    base["engine"] = engine

    if engine == "sqlite":
        base.update(
            deployment_mode="local", host=None, port=None, username=None, ssl_mode="disable"
        )
        return sa.SqlStorageConfig.model_validate(base), None

    base["port"] = base.get("port") or sa.DEFAULT_SQL_PORTS.get(engine)
    if not base.get("host") or not base.get("database"):
        raise ss.SettingsValidationError(f"{engine} configuration requires host and database")
    _validate_endpoint(f"http://{base['host']}:{base['port']}", allow_private=allow_private)
    return sa.SqlStorageConfig.model_validate(base), password


def _probe_sqlite_file(path: Path) -> SqlProbeOutcome:
    resolved = path.expanduser().resolve(strict=False)
    if not resolved.exists():
        return SqlProbeOutcome(reachable=False, error="SQLite database file does not exist")
    try:
        uri = f"{resolved.as_uri()}?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=2.0)) as conn:
            ver = str(conn.execute("SELECT sqlite_version()").fetchone()[0])
            conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchall()
        return SqlProbeOutcome(
            reachable=True,
            permissions_ok=True,
            alembic_revision=dm.read_database_revision(resolved),
            server_version=ver,
        )
    except (dm.DatabaseMigrationError, sqlite3.Error, OSError) as exc:
        return SqlProbeOutcome(reachable=False, error=f"SQLite probe failed: {type(exc).__name__}")


class DefaultSqlProbeDriver:
    """Default SQL reachability, permission, and Alembic revision probe driver."""

    def __init__(self, active_sqlite_path: Path | None = None) -> None:
        self._active = active_sqlite_path

    @staticmethod
    def _probe_external(cfg: sa.SqlStorageConfig, password: str | None) -> SqlProbeOutcome:
        driver = "postgresql+psycopg" if cfg.engine == "postgresql" else "mysql+pymysql"
        port = cfg.port or sa.DEFAULT_SQL_PORTS.get(cfg.engine)
        url = URL.create(driver, cfg.username, password, cfg.host, port, cfg.database)
        connect_args: dict[str, Any] = {"connect_timeout": cfg.connect_timeout_seconds}
        if cfg.engine == "postgresql":
            connect_args["sslmode"] = cfg.ssl_mode
        try:
            engine = create_engine(url, connect_args=connect_args, pool_pre_ping=True)
        except ModuleNotFoundError:
            msg = f"Database driver '{driver}' not installed"
            return SqlProbeOutcome(reachable=False, error=msg)
        try:
            with engine.connect() as conn:
                ver = str(conn.execute(text("SELECT version()")).scalar_one_or_none() or "")
                row = None
                with suppress(Exception):
                    stmt = text("SELECT version_num FROM alembic_version LIMIT 1")
                    row = conn.execute(stmt).first()
            return SqlProbeOutcome(
                reachable=True,
                permissions_ok=True,
                alembic_revision=str(row[0]) if row else None,
                server_version=ver or None,
            )
        except Exception as exc:
            return SqlProbeOutcome(reachable=False, error=f"SQL probe failed: {exc}")
        finally:
            engine.dispose()

    async def probe(
        self, config: sa.SqlStorageConfig, *, password: str | None, expected_head: str
    ) -> SqlProbeOutcome:
        del expected_head
        if config.engine == "sqlite":
            use_active = self._active is not None and config.database == "polyweb.db"
            target = self._active if use_active and self._active else Path(config.database)
            return await asyncio.to_thread(_probe_sqlite_file, target)
        return await asyncio.to_thread(self._probe_external, config, password)


def _draft_secrets(request: sa.StorageTestConnectionRequest) -> tuple[str | None, ...]:
    found: list[str | None] = []
    for draft in (request.sql, request.vector, request.otel):
        if draft is not None:
            for key in ("dsn", "password", "api_key", "auth_headers"):
                found.append(cs.clean_secret(getattr(draft, key, None)))
    return tuple(found)


class StorageAdminService:
    """Enterprise storage configuration, vault CAS, OTel runtime reader, and probes."""

    def __init__(self, repo: SQLiteRepository, store: AsyncSecretStore | None = None) -> None:
        self._repo = repo
        self._store = store

    async def _load_doc(
        self, session: AsyncSession | None = None
    ) -> tuple[sa.StorageDocument, int]:
        if session is not None:
            stored = await SystemSettingsRepository(session).get(sa.STORAGE_SETTINGS_NAMESPACE)
            if stored is None:
                return sa.StorageDocument(), 0
            return sa.StorageDocument.model_validate(stored.document), stored.revision
        try:
            async with self._repo.session() as ses:
                return await self._load_doc(ses)
        except OperationalError as exc:
            raise ss.SettingsStorageUnavailable("storage settings store is unavailable") from exc

    async def _read_slot(self, slot: str, vault_revision: int) -> str | None:
        if self._store is None:
            return None
        raw = await self._store.get(storage_vault_slot_name(slot, vault_revision))
        return raw.strip() or None if raw else None

    async def _build_response(
        self,
        doc: sa.StorageDocument,
        revision: int,
        cache_resp: ca.CacheSystemConfigResponse,
    ) -> sa.StorageConfigResponse:
        vrev = doc.vault_revision
        live_engine = active_sql_engine(self._repo)
        pw_ok = await self._read_slot("sql_password", vrev) is not None
        otel_key_ok = await self._read_slot("otel_api_key", vrev) is not None
        otel_hdr_ok = await self._read_slot("otel_auth_headers", vrev) is not None

        sql_view = sa.SqlStorageView.model_validate(
            {
                **doc.sql.model_dump(),
                "password_configured": pw_ok,
                "active_engine": live_engine,
                "configured_engine": doc.sql.engine,
                "restart_required": doc.sql.engine != live_engine,
                "redacted_dsn": sa.format_redacted_dsn(doc.sql, has_password=pw_ok),
            }
        )
        vector_view = sa.VectorStorageView.model_validate(
            {
                **doc.vector.model_dump(),
                "engine": cache_resp.config.backend.value,
                "endpoint_url": cache_resp.config.qdrant_url,
                "collection_name": cache_resp.config.qdrant_collection,
                "api_key_configured": cache_resp.secrets.qdrant_configured,
                "embedding_fingerprint": cache_resp.embedding_fingerprint,
                "effective_collection_name": cache_resp.effective_qdrant_collection,
            }
        )
        otel_view = sa.OtelStorageView.model_validate(
            {
                **doc.otel.model_dump(),
                "api_key_configured": otel_key_ok,
                "auth_headers_configured": otel_hdr_ok,
            }
        )
        return sa.StorageConfigResponse(
            revision=revision, sql=sql_view, vector=vector_view, otel=otel_view
        )

    async def _sync_vault_slots(
        self,
        session: AsyncSession,
        current: sa.StorageDocument,
        nxt: sa.StorageDocument,
        update: sa.StorageConfigUpdate,
        secrets: tuple[str | None, str | None, str | None],
    ) -> int:
        pw, otel_key, otel_hdr = secrets
        sql_changed = sql_origin(current.sql) != sql_origin(nxt.sql) or nxt.sql.engine == "sqlite"
        cur_otel_origin = cm.cache_endpoint_origin(current.otel.endpoint_url)
        otel_changed = cur_otel_origin != cm.cache_endpoint_origin(nxt.otel.endpoint_url)
        clear_pw = bool(update.sql and update.sql.clear_password)
        clear_key = bool(update.otel and update.otel.clear_api_key)
        clear_hdr = bool(update.otel and update.otel.clear_auth_headers)
        plan = (
            ("sql_password", pw, clear_pw or (sql_changed and pw is None)),
            ("otel_api_key", otel_key, clear_key or (otel_changed and otel_key is None)),
            ("otel_auth_headers", otel_hdr, clear_hdr or (otel_changed and otel_hdr is None)),
        )
        if not any(val is not None or tomb for _, val, tomb in plan):
            return current.vault_revision
        prev_rev, next_rev = current.vault_revision, current.vault_revision + 1
        tx_store = cs._require_session_secret_store(self._store)
        for slot, val, tomb in plan:
            old_slot = storage_vault_slot_name(slot, prev_rev)
            new_slot = storage_vault_slot_name(slot, next_rev)
            if tomb:
                await tx_store.tombstone_in_session(session, old_slot)
                await tx_store.tombstone_in_session(session, new_slot)
            elif val is not None:
                await tx_store.create_slot_in_session(session, new_slot, val)
            else:
                existing = await tx_store.get_in_session(session, old_slot)
                if existing and existing.strip():
                    await tx_store.create_slot_in_session(session, new_slot, existing.strip())
        return next_rev

    async def get_config(self, principal: UserPrincipal) -> sa.StorageConfigResponse:
        cache_resp = await cs.get_system_cache_config(self._repo, self._store, principal)
        doc, rev = await self._load_doc()
        return await self._build_response(doc, rev, cache_resp)

    @staticmethod
    def _validate_update(
        update: sa.StorageConfigUpdate, *, allow_private: bool
    ) -> tuple[str | None, str | None]:
        if (vec := update.vector) is not None:
            if vec.engine not in sa.SUPPORTED_VECTOR_ENGINES:
                raise ss.SettingsValidationError(
                    f"vector engine '{vec.engine}' is adapter-ready only and not active yet"
                )
            req = "endpoint_url is required for Qdrant" if vec.engine == "qdrant" else None
            _validate_endpoint(vec.endpoint_url, allow_private=allow_private, required_msg=req)
        if (otel := update.otel) is None:
            return None, None
        req = "endpoint_url is required for OTLP export" if otel.mode in ("otlp", "dual") else None
        _validate_endpoint(otel.endpoint_url, allow_private=allow_private, required_msg=req)
        api_key = cs.clean_secret(otel.api_key)
        raw_headers = cs.clean_secret(otel.auth_headers)
        if raw_headers is None:
            return api_key, None
        try:
            parsed = sa.parse_auth_headers(raw_headers)
        except ValueError as exc:
            raise ss.SettingsValidationError(str(exc)) from None
        serialized = json.dumps(parsed, separators=(",", ":"), sort_keys=True) if parsed else None
        return api_key, serialized

    @staticmethod
    def _merge_pillars(
        cur: sa.StorageDocument,
        update: sa.StorageConfigUpdate,
        *,
        allow_private: bool,
    ) -> tuple[sa.StorageDocument, str | None]:
        next_sql, sql_pw = cur.sql, None
        if update.sql is not None:
            next_sql, sql_pw = merge_sql_update(cur.sql, update.sql, allow_private=allow_private)
        next_vec = cur.vector
        if update.vector is not None:
            vec_data = update.vector.model_dump(exclude=set(_VECTOR_SECRET_FIELDS))
            next_vec = sa.VectorStorageConfig(**vec_data)
        next_otel = cur.otel
        if update.otel is not None:
            otel_data = update.otel.model_dump(exclude=set(_OTEL_SECRET_FIELDS))
            next_otel = sa.OtelStorageConfig(**otel_data)
        draft_doc = sa.StorageDocument(
            sql=next_sql, vector=next_vec, otel=next_otel, vault_revision=cur.vault_revision
        )
        return draft_doc, sql_pw

    async def update_config(
        self,
        principal: UserPrincipal,
        update: sa.StorageConfigUpdate,
        *,
        allow_private: bool = True,
        on_cache_updated: cs.ConfigUpdatedCallback | None = None,
    ) -> sa.StorageConfigResponse:
        priv = cs.require_bool(allow_private, "allow_private_endpoints")
        otel_key, otel_hdr = self._validate_update(update, allow_private=priv)
        authz = ScopedAuthorizationService(self._repo)
        pillars = [p for p in ("sql", "vector", "otel") if getattr(update, p) is not None]
        acct = pm.DEFAULT_INSTALLATION_ACCOUNT_ID
        perm = pm.PermissionAction.SYSTEM_SETTINGS_WRITE

        async def _tx(session: AsyncSession) -> tuple[sa.StorageDocument, int]:
            await require_system_permission(session, authz, principal, perm, account_id=acct)
            cur, rev = await self._load_doc(session)
            if rev != update.expected_revision:
                raise ss.SettingsRevisionConflict()
            draft_doc, sql_pw = self._merge_pillars(cur, update, allow_private=priv)
            vrev = await self._sync_vault_slots(
                session, cur, draft_doc, update, (sql_pw, otel_key, otel_hdr)
            )
            final_doc = draft_doc.model_copy(update={"vault_revision": vrev})
            committed = await SystemSettingsRepository(session).compare_and_set(
                namespace=sa.STORAGE_SETTINGS_NAMESPACE,
                schema_version=sa.STORAGE_SCHEMA_VERSION,
                document=final_doc.model_dump(mode="json"),
                expected_revision=rev,
            )
            if not committed:
                raise ss.SettingsRevisionConflict()
            await record_system_event(
                session,
                account_id=acct,
                actor=principal,
                action="storage.edit",
                target_type="system_settings",
                target_id=sa.STORAGE_SETTINGS_NAMESPACE,
                detail={"revision": rev + 1, "pillars": pillars},
            )
            return final_doc, rev + 1

        try:
            doc, new_rev = await run_serialized(self._repo, _tx)
        except SecretSlotConflict as exc:
            raise ss.SettingsConflict("SETTINGS_CONFLICT", "storage vault slot conflict") from exc
        except OperationalError as exc:
            raise ss.SettingsStorageUnavailable("storage settings store is unavailable") from exc

        cache_resp = await cs.get_system_cache_config(self._repo, self._store, principal)
        if (vec := update.vector) is not None:
            cache_cfg = cache_resp.config.model_copy(
                update={
                    "backend": cm.CacheBackendKind(vec.engine),
                    "qdrant_url": vec.endpoint_url,
                    "qdrant_collection": vec.collection_name,
                }
            )
            cache_upd = ca.CacheSystemConfigUpdate.model_validate(
                {
                    "expected_revision": cache_resp.revision,
                    "config": cache_cfg,
                    "qdrant_api_key": vec.api_key,
                    "clear_qdrant_api_key": vec.clear_api_key,
                }
            )
            cache_resp = await cs.update_system_cache_config(
                self._repo,
                self._store,
                principal,
                cache_upd,
                allow_private_endpoints=priv,
                on_config_updated=on_cache_updated,
            )
        return await self._build_response(doc, new_rev, cache_resp)

    async def load_otel_runtime(self) -> OtelRuntimeConfig:
        """Load persisted OTel storage settings and vault-backed credentials for runtime use."""
        doc, _ = await self._load_doc()
        api_key = await self._read_slot("otel_api_key", doc.vault_revision)
        raw_headers = await self._read_slot("otel_auth_headers", doc.vault_revision)
        headers: dict[str, str] = {}
        if raw_headers:
            try:
                headers = sa.parse_auth_headers(raw_headers)
            except ValueError:
                _LOGGER.warning("storage_admin.otel_auth_headers_invalid; ignoring stored headers")
        return OtelRuntimeConfig(config=doc.otel, api_key=api_key, auth_headers=headers)

    async def _probe_sql(
        self,
        saved: sa.StorageDocument,
        draft: sa.SqlStorageUpdate | None,
        *,
        allow_private: bool,
        sql_driver: SqlProbeDriver | None,
    ) -> _ProbeResult:
        live_engine = active_sql_engine(self._repo)
        target, inline_pw = saved.sql, None
        if draft is not None:
            target, inline_pw = merge_sql_update(saved.sql, draft, allow_private=allow_private)
        same_origin = sql_origin(target) == sql_origin(saved.sql)
        skip_stored = inline_pw is not None or bool(draft and draft.clear_password)
        stored_pw: str | None = None
        if same_origin and not skip_stored:
            stored_pw = await self._read_slot("sql_password", saved.vault_revision)
        password = inline_pw if skip_stored else stored_pw
        head = await asyncio.to_thread(dm.migration_head)
        driver = sql_driver or DefaultSqlProbeDriver(getattr(self._repo, "database_path", None))
        outcome = await driver.probe(target, password=password, expected_head=head)
        schema_ok = outcome.alembic_revision == head
        err = outcome.error
        if outcome.reachable and not err and not outcome.permissions_ok:
            err = "Database account lacks required schema permissions"
        elif outcome.reachable and not err and not schema_ok:
            err = f"Alembic schema mismatch: {outcome.alembic_revision or 'unversioned'} != {head}"
        details: dict[str, Any] = {
            "engine": target.engine,
            "active_engine": live_engine,
            "reachable": outcome.reachable,
            "permissions_ok": outcome.permissions_ok,
            "alembic_revision": outcome.alembic_revision,
            "alembic_head": head,
            "schema_compatible": schema_ok,
            "server_version": outcome.server_version,
            "ssl_mode": target.ssl_mode,
            "restart_required": target.engine != live_engine,
        }
        ok = outcome.reachable and outcome.permissions_ok and schema_ok
        return ok, details, err, (inline_pw, password)

    async def _probe_vector(
        self,
        principal: UserPrincipal,
        saved: sa.StorageDocument,
        draft: sa.VectorStorageUpdate | None,
        *,
        allow_private: bool,
        cache_db_path: Path | str | None,
        http_client: httpx.AsyncClient | None,
    ) -> _ProbeResult:
        cur = await cs.get_system_cache_config(self._repo, None, principal)
        engine: sa.VectorEngine = cast(sa.VectorEngine, cur.config.backend.value)
        if draft is not None:
            engine = draft.engine
        if engine not in sa.SUPPORTED_VECTOR_ENGINES:
            err = f"Vector engine '{engine}' is adapter-ready only"
            return False, {"engine": engine, "status": "adapter_ready"}, err, ()
        qdrant_url = draft.endpoint_url if draft is not None else cur.config.qdrant_url
        qdrant_col = draft.collection_name if draft is not None else cur.config.qdrant_collection
        req = ca.CacheConnectionTestRequest.model_validate(
            {
                "target": ca.CacheTestTarget.VECTOR_STORE,
                "backend": cm.CacheBackendKind(engine),
                "qdrant_url": qdrant_url,
                "qdrant_collection": qdrant_col,
                "qdrant_api_key": draft.api_key if draft is not None else None,
            }
        )
        res = await cap.test_connection(
            self._repo,
            self._store,
            principal,
            req,
            allow_private_endpoints=allow_private,
            cache_db_path=cache_db_path,
            http_client=http_client,
        )
        tls_verify = draft.tls_verify if draft is not None else saved.vector.tls_verify
        timeout_s = draft.timeout_seconds if draft is not None else saved.vector.timeout_seconds
        details: dict[str, Any] = {
            "engine": engine,
            "embedding_fingerprint": cur.embedding_fingerprint,
            "effective_collection_name": cur.effective_qdrant_collection,
            "detail": res.detail,
            "tls_verify": tls_verify,
            "timeout_seconds": timeout_s,
        }
        return res.ok, details, None if res.ok else res.detail, ()

    async def _resolve_otel_headers(
        self,
        saved: sa.StorageDocument,
        draft: sa.OtelStorageUpdate | None,
        url: str,
    ) -> tuple[dict[str, str], tuple[str | None, ...]]:
        saved_origin = cm.cache_endpoint_origin(saved.otel.endpoint_url)
        same_origin = cm.cache_endpoint_origin(url) == saved_origin
        rt = await self.load_otel_runtime() if same_origin else OtelRuntimeConfig(saved.otel)
        inline_key = cs.clean_secret(draft.api_key) if draft is not None else None
        inline_hdr = cs.clean_secret(draft.auth_headers) if draft is not None else None
        clear_key = bool(draft and draft.clear_api_key)
        clear_hdr = bool(draft and draft.clear_auth_headers)
        key = inline_key if (inline_key is not None or clear_key) else rt.api_key
        if inline_hdr is not None:
            headers = sa.parse_auth_headers(inline_hdr)
        else:
            headers = {} if clear_hdr else dict(rt.auth_headers)
        if key and not any(k.lower() == "authorization" for k in headers):
            headers["Authorization"] = f"Bearer {key}"
        return headers, (inline_key, key, *headers.values())

    async def _probe_otel(
        self,
        saved: sa.StorageDocument,
        draft: sa.OtelStorageUpdate | None,
        *,
        allow_private: bool,
        http_client: httpx.AsyncClient | None,
    ) -> _ProbeResult:
        target = saved.otel
        if draft is not None:
            target = sa.OtelStorageConfig(**draft.model_dump(exclude=set(_OTEL_SECRET_FIELDS)))
        if target.mode == "none":
            return True, {"mode": "none", "detail": "OTel trace export is disabled"}, None, ()
        db_path = getattr(self._repo, "database_path", None)
        local_ok = True
        if target.mode in ("local", "dual") and isinstance(db_path, Path):
            local_ok = (await asyncio.to_thread(_probe_sqlite_file, db_path)).reachable
        if target.mode == "local":
            err = None if local_ok else "Local trace store unreachable"
            return local_ok, {"mode": "local", "local_store_ok": local_ok}, err, ()
        url = _validate_endpoint(
            target.endpoint_url,
            allow_private=allow_private,
            required_msg="OTLP endpoint_url is required",
        )
        if not url:
            return False, {"mode": target.mode}, "OTLP endpoint_url is required", ()
        headers, secrets = await self._resolve_otel_headers(saved, draft, url)
        otlp_ok, status_code, err = await self._send_otlp(
            url, target.protocol, headers, http_client
        )
        if otlp_ok and not local_ok:
            err = "Local SQLite trace store is unreachable in dual mode"
        details: dict[str, Any] = {
            "mode": target.mode,
            "protocol": target.protocol,
            "local_store_ok": local_ok,
            "otlp_reachable": otlp_ok,
            "http_status": status_code,
        }
        return otlp_ok and local_ok, details, err, secrets

    @staticmethod
    async def _send_otlp(
        url: str,
        protocol: sa.OtelProtocol,
        headers: dict[str, str],
        http_client: httpx.AsyncClient | None,
    ) -> tuple[bool, int | None, str | None]:
        if protocol == "otlp_grpc":
            parsed = urlsplit(url)
            port = parsed.port or (443 if parsed.scheme == "https" else 4317)
            try:
                _, writer = await asyncio.wait_for(
                    asyncio.open_connection(parsed.hostname or "", port), timeout=5.0
                )
                writer.close()
                await writer.wait_closed()
                return True, None, None
            except (OSError, TimeoutError) as exc:
                return False, None, f"OTLP gRPC endpoint unreachable ({type(exc).__name__})"
        suffix = "" if url.endswith(("/v1/traces", "/v1/logs")) else "/v1/traces"
        target = f"{url.rstrip('/')}{suffix}"
        req_headers = {"Content-Type": "application/json", **headers}
        try:
            if http_client is not None:
                resp = await http_client.post(
                    target, json={"resourceSpans": []}, headers=req_headers
                )
            else:
                async with httpx.AsyncClient(timeout=5.0, follow_redirects=False) as client:
                    resp = await client.post(
                        target, json={"resourceSpans": []}, headers=req_headers
                    )
        except httpx.HTTPError as exc:
            return False, None, f"OTLP HTTP request failed ({type(exc).__name__})"
        ok = 200 <= resp.status_code < 300
        return ok, resp.status_code, None if ok else f"OTLP HTTP returned status {resp.status_code}"

    async def test_connection(
        self,
        principal: UserPrincipal,
        request: sa.StorageTestConnectionRequest,
        *,
        allow_private: bool = True,
        cache_db_path: Path | str | None = None,
        http_client: httpx.AsyncClient | None = None,
        sql_driver: SqlProbeDriver | None = None,
    ) -> sa.StorageTestConnectionResponse:
        priv = cs.require_bool(allow_private, "allow_private_endpoints")
        await cs.require_system_write(self._repo, principal)
        saved, _ = await self._load_doc()
        started = time.perf_counter()
        secrets = _draft_secrets(request)
        details: dict[str, Any] = {}
        try:
            if request.pillar == "sql":
                ok, details, err, extra = await self._probe_sql(
                    saved, request.sql, allow_private=priv, sql_driver=sql_driver
                )
            elif request.pillar == "vector":
                ok, details, err, extra = await self._probe_vector(
                    principal,
                    saved,
                    request.vector,
                    allow_private=priv,
                    cache_db_path=cache_db_path,
                    http_client=http_client,
                )
            else:
                ok, details, err, extra = await self._probe_otel(
                    saved, request.otel, allow_private=priv, http_client=http_client
                )
            secrets = (*secrets, *extra)
        except Exception as exc:
            ok, err = False, str(exc)
        latency_ms = round(max(0.0, (time.perf_counter() - started) * 1000.0), 2)
        safe_err = scrub_storage_error(err, secrets=secrets) if err else None
        return sa.StorageTestConnectionResponse(
            ok=ok,
            pillar=request.pillar,
            latency_ms=latency_ms,
            details=details,
            error=safe_err,
            tested_at=datetime.now(UTC),
        )
