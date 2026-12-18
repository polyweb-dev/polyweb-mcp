"""Enterprise storage admin service, atomic vault CAS, and OTel runtime reader."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from ipaddress import ip_address
from pathlib import Path
from typing import Any, Final

import httpx
from sqlalchemy.exc import OperationalError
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
from polyweb.persistence.settings import SystemSettingsRepository
from polyweb.persistence.storage import SQLiteRepository
from polyweb.persistence.transactions import run_serialized
from polyweb.services import cache_admin as cs
from polyweb.services import settings as ss
from polyweb.services import storage_admin_probes as sap
from polyweb.services.audit_events import record_system_event
from polyweb.services.authorization import ScopedAuthorizationService
from polyweb.services.control_access import require_system_permission
from polyweb.services.storage_admin_probes import (
    DefaultSqlProbeDriver,
    SqlProbeDriver,
    SqlProbeOutcome,
    scrub_storage_error,
)

_LOGGER = logging.getLogger(__name__)
STORAGE_VAULT_SLOTS: Final = ("sql_password", "otel_api_key", "otel_auth_headers")
_BAD_SQL_HOST_CHARS: Final = frozenset("/@%?#\\[]")
type _ProbeResult = tuple[bool, dict[str, Any], str | None]


@dataclass(frozen=True, slots=True)
class OtelRuntimeConfig:
    """Resolved runtime OTel configuration with vault-backed credentials hidden from repr."""

    config: sa.OtelStorageConfig
    api_key: str | None = field(default=None, repr=False)
    auth_headers: dict[str, str] = field(default_factory=dict, repr=False)


def storage_vault_slot_name(slot: str, vault_revision: int = 0) -> str:
    """Return the canonical immutable vault slot name ``storage.<slot>.r<vault_revision>``."""
    if slot not in STORAGE_VAULT_SLOTS or vault_revision < 0:
        raise ValueError(f"invalid storage vault slot: {slot!r}")
    return f"storage.{slot}.r{vault_revision}"


def sql_origin(cfg: sa.SqlStorageConfig) -> tuple[str, str | None, int | None]:
    """Return the credential-binding origin tuple for SQL vault slot protection."""
    if cfg.engine == "sqlite":
        return ("sqlite", None, None)
    host = (cfg.host or "").lower() or None
    port = cfg.port or sa.DEFAULT_SQL_PORTS.get(cfg.engine)
    return (cfg.engine, host, port)


def _repo_engine(repo: SQLiteRepository) -> object:
    return getattr(repo, "engine", None) or getattr(repo, "_engine", None)


def active_sql_engine(repo: SQLiteRepository) -> sa.SqlEngine:
    """Inspect the active SQLAlchemy dialect name to report the live primary DB engine."""
    dialect = str(getattr(getattr(_repo_engine(repo), "dialect", None), "name", ""))
    if dialect.startswith("postgres"):
        return "postgresql"
    return "mysql" if dialect.startswith(("mysql", "mariadb")) else "sqlite"


def _active_sqlite_path(repo: SQLiteRepository) -> Path | None:
    try:
        db_path = getattr(repo, "database_path", None)
    except ValueError:
        db_path = None
    if isinstance(db_path, Path):
        return db_path
    raw_db = getattr(getattr(_repo_engine(repo), "url", None), "database", None)
    return Path(raw_db) if isinstance(raw_db, str) and raw_db and raw_db != ":memory:" else None


def _url_ssl_mode(url: object) -> str:
    query: object = getattr(url, "query", None)
    if not isinstance(query, Mapping):
        return "prefer"
    raw_ssl: object = query.get("sslmode") or query.get("ssl_mode")
    if isinstance(raw_ssl, tuple):
        raw_ssl = raw_ssl[0] if raw_ssl else None
    if isinstance(raw_ssl, str):
        cleaned = raw_ssl.strip().lower()
        if cleaned:
            return cleaned
    return "prefer"


def sql_restart_required(repo: SQLiteRepository, configured: sa.SqlStorageConfig) -> bool:
    """Return whether ``configured`` differs from the live SQL engine or connection identity."""
    live_engine = active_sql_engine(repo)
    if configured.engine != live_engine:
        return True
    if live_engine == "sqlite":
        active_path = _active_sqlite_path(repo)
        if active_path is None:
            return configured.database != "polyweb.db"
        cfg_path = Path(configured.database).expanduser().resolve(strict=False)
        return cfg_path != active_path.expanduser().resolve(strict=False)
    url = getattr(_repo_engine(repo), "url", None)
    if url is None:
        return False
    live_host = (getattr(url, "host", None) or "").strip().lower() or None
    live_port = getattr(url, "port", None) or sa.DEFAULT_SQL_PORTS.get(live_engine)
    live_db = (getattr(url, "database", None) or "").strip() or None
    live_user = getattr(url, "username", None) or None
    live_id = (live_host, live_port, live_db, live_user, _url_ssl_mode(url))
    cfg_host = (configured.host or "").lower() or None
    cfg_port = configured.port or sa.DEFAULT_SQL_PORTS.get(configured.engine)
    cfg_id = (cfg_host, cfg_port, configured.database, configured.username, configured.ssl_mode)
    return live_id != cfg_id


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


def _normalize_sql_host(raw_host: str) -> str:
    host = raw_host.strip()
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1].strip()
    if not host or any(ch.isspace() or ch in _BAD_SQL_HOST_CHARS for ch in host):
        raise ss.SettingsValidationError("SQL host contains invalid characters")
    if ":" in host:
        try:
            addr = ip_address(host)
        except ValueError as exc:
            raise ss.SettingsValidationError("SQL host contains invalid characters") from exc
        return str(addr)
    return host.lower()


def _validate_sql_endpoint(host: str, port: int, *, allow_private: bool) -> None:
    host_part = f"[{host}]" if ":" in host else host
    _validate_endpoint(f"http://{host_part}:{port}", allow_private=allow_private)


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


def _resolve_sql_engine(
    current: sa.SqlStorageConfig,
    update: sa.SqlStorageUpdate,
    parsed_cfg: sa.SqlStorageConfig | None,
) -> sa.SqlEngine:
    if "engine" in update.model_fields_set:
        return update.engine
    if parsed_cfg is not None:
        return parsed_cfg.engine
    return current.engine


def merge_sql_update(
    current: sa.SqlStorageConfig,
    update: sa.SqlStorageUpdate,
    *,
    allow_private: bool,
) -> tuple[sa.SqlStorageConfig, str | None]:
    """Merge DSN and structured SQL fields, returning the normalized config and raw password."""
    explicit = update.model_fields_set
    parsed_cfg, parsed_pw, explicit_ssl = _parse_update_dsn(update)
    engine = _resolve_sql_engine(current, update, parsed_cfg)
    password = cs.clean_secret(update.password) or parsed_pw
    if update.clear_password and password is not None:
        raise ss.SettingsValidationError("cannot both set and clear SQL password")

    base = current.model_dump() if current.engine == engine else sa.SqlStorageConfig().model_dump()
    if parsed_cfg is not None:
        base.update(
            deployment_mode=parsed_cfg.deployment_mode,
            host=parsed_cfg.host,
            port=parsed_cfg.port,
            database=parsed_cfg.database,
            username=parsed_cfg.username,
            ssl_mode=parsed_cfg.ssl_mode if explicit_ssl else sa.SqlStorageConfig().ssl_mode,
        )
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
    host = _normalize_sql_host(str(base["host"]))
    base["host"] = host
    _validate_sql_endpoint(host, int(base["port"]), allow_private=allow_private)
    return sa.SqlStorageConfig.model_validate(base), password


def extract_inline_secrets(
    payload: sa.StorageConfigUpdate | sa.StorageTestConnectionRequest,
) -> list[str | None]:
    """Extract inline write-only secret values from a storage update or probe payload."""
    found: list[str | None] = []
    if payload.sql is not None:
        found.extend((cs.clean_secret(payload.sql.dsn), cs.clean_secret(payload.sql.password)))
    if payload.vector is not None:
        found.append(cs.clean_secret(payload.vector.api_key))
    if payload.otel is not None:
        found.extend(
            (cs.clean_secret(payload.otel.api_key), cs.clean_secret(payload.otel.auth_headers))
        )
    return found


def _merge_vector_update(
    cur_vector: sa.VectorStorageConfig,
    update_vector: sa.VectorStorageUpdate,
    live_cache: sm.SystemCacheDefaults | None,
) -> sa.VectorStorageConfig:
    base = cur_vector.model_dump()
    if live_cache is not None:
        base.update(
            engine=live_cache.backend.value,
            endpoint_url=live_cache.qdrant_url,
            collection_name=live_cache.qdrant_collection,
        )
    allowed = update_vector.model_fields_set & set(sa.VectorStorageConfig.model_fields)
    base.update(update_vector.model_dump(include=allowed))
    return sa.VectorStorageConfig.model_validate(base)


def _merge_otel_update(
    cur_otel: sa.OtelStorageConfig, update_otel: sa.OtelStorageUpdate
) -> sa.OtelStorageConfig:
    base = cur_otel.model_dump()
    allowed = update_otel.model_fields_set & set(sa.OtelStorageConfig.model_fields)
    base.update(update_otel.model_dump(include=allowed))
    return sa.OtelStorageConfig.model_validate(base)


def _validate_merged_vector(vec: sa.VectorStorageConfig, *, allow_private: bool) -> None:
    if vec.engine not in sa.SUPPORTED_VECTOR_ENGINES:
        raise ss.SettingsValidationError(
            f"vector engine '{vec.engine}' is adapter-ready only and not active yet"
        )
    req = "endpoint_url is required for Qdrant" if vec.engine == "qdrant" else None
    _validate_endpoint(vec.endpoint_url, allow_private=allow_private, required_msg=req)


def _validate_merged_otel(
    otel: sa.OtelStorageConfig,
    update_otel: sa.OtelStorageUpdate,
    *,
    allow_private: bool,
) -> tuple[str | None, str | None]:
    req = "endpoint_url is required for OTLP export" if otel.mode in ("otlp", "dual") else None
    _validate_endpoint(otel.endpoint_url, allow_private=allow_private, required_msg=req)
    api_key = cs.clean_secret(update_otel.api_key)
    raw_headers = cs.clean_secret(update_otel.auth_headers)
    serialized: str | None = None
    if raw_headers is not None:
        try:
            parsed = sa.parse_auth_headers(raw_headers)
        except ValueError as exc:
            raise ss.SettingsValidationError(str(exc)) from None
        serialized = json.dumps(parsed, separators=(",", ":"), sort_keys=True) if parsed else None
    if (api_key is not None or serialized is not None) and otel.endpoint_url is None:
        raise ss.SettingsValidationError("OTel credentials require an endpoint_url")
    return api_key, serialized


def _validate_merged_update(
    draft_doc: sa.StorageDocument,
    update: sa.StorageConfigUpdate,
    *,
    allow_private: bool,
) -> tuple[str | None, str | None]:
    if update.vector is not None:
        _validate_merged_vector(draft_doc.vector, allow_private=allow_private)
    if update.otel is None:
        return None, None
    return _validate_merged_otel(draft_doc.otel, update.otel, allow_private=allow_private)


def _parse_stored_otel_headers(raw_headers: str | None) -> dict[str, str]:
    if not raw_headers:
        return {}
    try:
        return sa.parse_auth_headers(raw_headers)
    except ValueError:
        _LOGGER.warning("storage_admin.otel_auth_headers_invalid; ignoring stored headers")
        return {}


class StorageAdminService:
    """Enterprise storage configuration, vault CAS, OTel runtime reader, and probes."""

    def __init__(self, repo: SQLiteRepository, store: AsyncSecretStore | None = None) -> None:
        self._repo = repo
        self._store = store

    def _default_doc(self) -> sa.StorageDocument:
        if active_sql_engine(self._repo) == "sqlite":
            active_path = _active_sqlite_path(self._repo)
            if active_path is not None and len(str(active_path)) <= 512:
                return sa.StorageDocument(
                    sql=sa.SqlStorageConfig(database=str(active_path), ssl_mode="disable")
                )
        return sa.StorageDocument()

    async def _load_doc(
        self, session: AsyncSession | None = None
    ) -> tuple[sa.StorageDocument, int]:
        if session is not None:
            stored = await SystemSettingsRepository(session).get(sa.STORAGE_SETTINGS_NAMESPACE)
            if stored is None:
                return self._default_doc(), 0
            if stored.schema_version != sa.STORAGE_SCHEMA_VERSION:
                raise ss.SettingsCorrupt("stored storage settings use an unsupported schema")
            try:
                return sa.StorageDocument.model_validate(stored.document), stored.revision
            except (ValueError, TypeError) as exc:
                raise ss.SettingsCorrupt("stored storage settings are invalid") from exc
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
                "restart_required": sql_restart_required(self._repo, doc.sql),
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
        sql_changed = sql_origin(current.sql) != sql_origin(nxt.sql)
        cur_otel_origin = cm.cache_endpoint_origin(current.otel.endpoint_url)
        otel_changed = cur_otel_origin != cm.cache_endpoint_origin(nxt.otel.endpoint_url)
        clear_pw = bool(update.sql and update.sql.clear_password)
        clear_key = bool(update.otel and update.otel.clear_api_key)
        clear_hdr = bool(update.otel and update.otel.clear_auth_headers)
        raw_plan = (
            ("sql_password", pw, clear_pw or (sql_changed and pw is None)),
            ("otel_api_key", otel_key, clear_key or (otel_changed and otel_key is None)),
            ("otel_auth_headers", otel_hdr, clear_hdr or (otel_changed and otel_hdr is None)),
        )
        prev_rev = current.vault_revision
        effective, needs_bump = await cs.resolve_vault_plan_in_session(
            session, self._store, raw_plan, prev_rev=prev_rev, slot_fn=storage_vault_slot_name
        )
        if not needs_bump:
            return prev_rev
        next_rev = prev_rev + 1
        tx_store = cs.require_session_secret_store(self._store)
        await cs.apply_vault_plan(
            session,
            tx_store,
            effective,
            prev_rev=prev_rev,
            next_rev=next_rev,
            slots=STORAGE_VAULT_SLOTS,
            slot_fn=storage_vault_slot_name,
        )
        return next_rev

    async def get_config(self, principal: UserPrincipal) -> sa.StorageConfigResponse:
        cache_resp = await cs.get_system_cache_config(self._repo, self._store, principal)
        doc, rev = await self._load_doc()
        return await self._build_response(doc, rev, cache_resp)

    @staticmethod
    def _merge_pillars(
        cur: sa.StorageDocument,
        update: sa.StorageConfigUpdate,
        *,
        allow_private: bool,
        live_cache: sm.SystemCacheDefaults | None = None,
    ) -> tuple[sa.StorageDocument, str | None]:
        next_sql, sql_pw = cur.sql, None
        if update.sql is not None:
            next_sql, sql_pw = merge_sql_update(cur.sql, update.sql, allow_private=allow_private)
        next_vec = (
            _merge_vector_update(cur.vector, update.vector, live_cache)
            if update.vector is not None
            else cur.vector
        )
        next_otel = (
            _merge_otel_update(cur.otel, update.otel) if update.otel is not None else cur.otel
        )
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
        authz = ScopedAuthorizationService(self._repo)
        pillars = [p for p in ("sql", "vector", "otel") if getattr(update, p) is not None]
        acct = pm.DEFAULT_INSTALLATION_ACCOUNT_ID
        perm = pm.PermissionAction.SYSTEM_SETTINGS_WRITE

        async def _tx(
            session: AsyncSession,
        ) -> tuple[sa.StorageDocument, int, sm.SystemSettingsDocument | None]:
            await require_system_permission(session, authz, principal, perm, account_id=acct)
            cur, rev = await self._load_doc(session)
            if rev != update.expected_revision:
                raise ss.SettingsRevisionConflict()
            live_cache = (
                await cs.read_system_cache_in_session(self._repo, session)
                if update.vector is not None
                else None
            )
            draft_doc, sql_pw = self._merge_pillars(
                cur, update, allow_private=priv, live_cache=live_cache
            )
            otel_key, otel_hdr = _validate_merged_update(draft_doc, update, allow_private=priv)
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
            saved_sys: sm.SystemSettingsDocument | None = None
            if (vec_upd := update.vector) is not None:
                saved_sys = await cs.sync_system_cache_vector_in_session(
                    self._repo,
                    session,
                    self._store,
                    principal,
                    backend=cm.CacheBackendKind(final_doc.vector.engine),
                    qdrant_url=final_doc.vector.endpoint_url,
                    qdrant_collection=final_doc.vector.collection_name,
                    qdrant_api_key=vec_upd.api_key,
                    clear_qdrant_api_key=vec_upd.clear_api_key,
                    allow_private_endpoints=priv,
                )
            return final_doc, rev + 1, saved_sys

        try:
            doc, new_rev, saved_sys = await run_serialized(self._repo, _tx)
        except SecretSlotConflict as exc:
            raise ss.SettingsConflict("SETTINGS_CONFLICT", "storage vault slot conflict") from exc
        except OperationalError as exc:
            raise ss.SettingsStorageUnavailable("storage settings store is unavailable") from exc

        if saved_sys is not None:
            ss.clear_resolution_cache()
            await cs.notify_config_updated(on_cache_updated, saved_sys)
            cache_resp = await cs.build_cache_config_response(saved_sys, self._store)
        else:
            cache_resp = await cs.get_system_cache_config(self._repo, self._store, principal)
        return await self._build_response(doc, new_rev, cache_resp)

    async def load_otel_runtime(self) -> OtelRuntimeConfig:
        """Load persisted OTel storage settings and vault-backed credentials for runtime use."""
        doc, _ = await self._load_doc()
        api_key = await self._read_slot("otel_api_key", doc.vault_revision)
        raw_headers = await self._read_slot("otel_auth_headers", doc.vault_revision)
        return OtelRuntimeConfig(
            config=doc.otel,
            api_key=api_key,
            auth_headers=_parse_stored_otel_headers(raw_headers),
        )

    async def _probe_sql(
        self,
        saved: sa.StorageDocument,
        draft: sa.SqlStorageUpdate | None,
        *,
        allow_private: bool,
        sql_driver: SqlProbeDriver | None,
        collected_secrets: list[str | None],
    ) -> _ProbeResult:
        live_engine = active_sql_engine(self._repo)
        target, inline_pw = saved.sql, None
        if draft is not None:
            target, inline_pw = merge_sql_update(saved.sql, draft, allow_private=allow_private)
        elif target.engine != "sqlite" and target.host:
            port = target.port or sa.DEFAULT_SQL_PORTS.get(target.engine) or 5432
            host = _normalize_sql_host(target.host)
            _validate_sql_endpoint(host, port, allow_private=allow_private)
        same_origin = sql_origin(target) == sql_origin(saved.sql)
        skip_stored = inline_pw is not None or bool(draft and draft.clear_password)
        stored_pw: str | None = None
        if same_origin and not skip_stored:
            stored_pw = await self._read_slot("sql_password", saved.vault_revision)
        password = inline_pw if skip_stored else stored_pw
        collected_secrets.extend((inline_pw, stored_pw))
        head = await asyncio.to_thread(dm.migration_head)
        use_active = draft is None or "database" not in draft.model_fields_set
        active_db = _active_sqlite_path(self._repo) if use_active else None
        driver = sql_driver or DefaultSqlProbeDriver(active_db)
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
            "restart_required": sql_restart_required(self._repo, target),
        }
        return outcome.reachable and outcome.permissions_ok and schema_ok, details, err

    async def _resolve_otel_headers(
        self,
        saved: sa.StorageDocument,
        draft: sa.OtelStorageUpdate | None,
        url: str,
        collected_secrets: list[str | None],
    ) -> dict[str, str]:
        saved_origin = cm.cache_endpoint_origin(saved.otel.endpoint_url)
        same_origin = saved_origin is not None and cm.cache_endpoint_origin(url) == saved_origin
        inline_key = cs.clean_secret(draft.api_key) if draft is not None else None
        inline_hdr = cs.clean_secret(draft.auth_headers) if draft is not None else None
        clear_key = bool(draft and draft.clear_api_key)
        clear_hdr = bool(draft and draft.clear_auth_headers)

        key = inline_key
        if inline_key is None and not clear_key and same_origin:
            key = await self._read_slot("otel_api_key", saved.vault_revision)
        collected_secrets.extend((inline_key, key))

        headers: dict[str, str] = {}
        if inline_hdr is not None:
            collected_secrets.append(inline_hdr)
            headers = sa.parse_auth_headers(inline_hdr)
        elif not clear_hdr and same_origin:
            raw_hdr = await self._read_slot("otel_auth_headers", saved.vault_revision)
            collected_secrets.append(raw_hdr)
            headers = _parse_stored_otel_headers(raw_hdr)
        collected_secrets.extend(headers.values())
        if key and not any(k.lower() == "authorization" for k in headers):
            headers["Authorization"] = f"Bearer {key}"
        return headers

    async def _probe_otel(
        self,
        saved: sa.StorageDocument,
        draft: sa.OtelStorageUpdate | None,
        *,
        allow_private: bool,
        http_client: httpx.AsyncClient | None,
        collected_secrets: list[str | None],
    ) -> _ProbeResult:
        target = _merge_otel_update(saved.otel, draft) if draft is not None else saved.otel
        if target.mode == "none":
            return True, {"mode": "none", "detail": "OTel trace export is disabled"}, None
        db_path = _active_sqlite_path(self._repo)
        local_ok = True
        if target.mode in ("local", "dual") and db_path is not None:
            local_ok = (await asyncio.to_thread(sap.probe_sqlite_file, db_path)).reachable
        if target.mode == "local":
            err = None if local_ok else "Local trace store unreachable"
            return local_ok, {"mode": "local", "local_store_ok": local_ok}, err
        url = _validate_endpoint(
            target.endpoint_url,
            allow_private=allow_private,
            required_msg="OTLP endpoint_url is required",
        )
        if not url:
            return False, {"mode": target.mode}, "OTLP endpoint_url is required"
        headers = await self._resolve_otel_headers(saved, draft, url, collected_secrets)
        otlp_ok, status_code, err, probe_mode = await sap.probe_otlp(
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
        if probe_mode is not None:
            details["probe_mode"] = probe_mode
        return otlp_ok and local_ok, details, err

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
        collected_secrets = extract_inline_secrets(request)
        details: dict[str, Any] = {}
        try:
            if request.pillar == "sql":
                ok, details, err = await self._probe_sql(
                    saved,
                    request.sql,
                    allow_private=priv,
                    sql_driver=sql_driver,
                    collected_secrets=collected_secrets,
                )
            elif request.pillar == "vector":
                ok, details, err = await sap.probe_vector_store(
                    self._repo,
                    self._store,
                    principal,
                    saved.vector,
                    request.vector,
                    allow_private=priv,
                    cache_db_path=cache_db_path,
                    http_client=http_client,
                )
            else:
                ok, details, err = await self._probe_otel(
                    saved,
                    request.otel,
                    allow_private=priv,
                    http_client=http_client,
                    collected_secrets=collected_secrets,
                )
        except Exception as exc:
            ok, err = False, str(exc)
        latency_ms = round(max(0.0, (time.perf_counter() - started) * 1000.0), 2)
        safe_err = scrub_storage_error(err, secrets=collected_secrets) if err else None
        return sa.StorageTestConnectionResponse(
            ok=ok,
            pillar=request.pillar,
            latency_ms=latency_ms,
            details=details,
            error=safe_err,
            tested_at=datetime.now(UTC),
        )


__all__ = [
    "STORAGE_VAULT_SLOTS",
    "DefaultSqlProbeDriver",
    "OtelRuntimeConfig",
    "SqlProbeDriver",
    "SqlProbeOutcome",
    "StorageAdminService",
    "active_sql_engine",
    "extract_inline_secrets",
    "merge_sql_update",
    "scrub_storage_error",
    "sql_origin",
    "sql_restart_required",
    "storage_vault_slot_name",
]
