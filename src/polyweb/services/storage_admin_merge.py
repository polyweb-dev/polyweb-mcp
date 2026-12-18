"""Pure config-merge, origin identity, restart detection, and validation helpers for storage."""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from dataclasses import dataclass, field
from ipaddress import ip_address
from pathlib import Path
from typing import Final

from polyweb.models import cache as cm
from polyweb.models import settings as sm
from polyweb.models import storage_admin as sa
from polyweb.persistence.storage import SQLiteRepository
from polyweb.services import cache_admin as cs
from polyweb.services import settings as ss

_LOGGER = logging.getLogger(__name__)
STORAGE_VAULT_SLOTS: Final = ("sql_password", "otel_api_key", "otel_auth_headers")
_BAD_SQL_HOST_CHARS: Final = frozenset("/@%?#\\[]")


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


def active_sqlite_path(repo: SQLiteRepository) -> Path | None:
    """Return the active filesystem SQLite path for ``repo``, or ``None`` for memory/non-SQLite."""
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
        active_path = active_sqlite_path(repo)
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


def validate_endpoint(
    url: str | None, *, allow_private: bool, required_msg: str | None = None
) -> str | None:
    """Validate and normalize an optional storage endpoint URL under SSRF policy."""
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


def normalize_sql_host(raw_host: str) -> str:
    """Normalize a SQL hostname or IPv6 literal, rejecting host-smuggling characters."""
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


def validate_sql_endpoint(host: str, port: int, *, allow_private: bool) -> None:
    """Apply endpoint SSRF validation to a normalized SQL host and port."""
    host_part = f"[{host}]" if ":" in host else host
    validate_endpoint(f"http://{host_part}:{port}", allow_private=allow_private)


def parse_update_dsn(
    upd: sa.SqlStorageUpdate,
) -> tuple[sa.SqlStorageConfig | None, str | None, bool]:
    """Parse an inline DSN from a SQL update, checking scheme consistency."""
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


def resolve_sql_engine(
    current: sa.SqlStorageConfig,
    update: sa.SqlStorageUpdate,
    parsed_cfg: sa.SqlStorageConfig | None,
) -> sa.SqlEngine:
    """Resolve the target SQL engine from explicit fields, parsed DSN, or current config."""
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
    parsed_cfg, parsed_pw, explicit_ssl = parse_update_dsn(update)
    engine = resolve_sql_engine(current, update, parsed_cfg)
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
    host = normalize_sql_host(str(base["host"]))
    base["host"] = host
    validate_sql_endpoint(host, int(base["port"]), allow_private=allow_private)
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


def merge_vector_update(
    cur_vector: sa.VectorStorageConfig,
    update_vector: sa.VectorStorageUpdate,
    live_cache: sm.SystemCacheDefaults | None,
) -> sa.VectorStorageConfig:
    """Merge a partial vector update against persisted storage and live cache defaults."""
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


def merge_otel_update(
    cur_otel: sa.OtelStorageConfig, update_otel: sa.OtelStorageUpdate
) -> sa.OtelStorageConfig:
    """Merge a partial OTel update against the current persisted OTel config."""
    base = cur_otel.model_dump()
    allowed = update_otel.model_fields_set & set(sa.OtelStorageConfig.model_fields)
    base.update(update_otel.model_dump(include=allowed))
    return sa.OtelStorageConfig.model_validate(base)


def validate_merged_vector(vec: sa.VectorStorageConfig, *, allow_private: bool) -> None:
    """Validate that a merged vector config uses an active engine and safe endpoint."""
    if vec.engine not in sa.SUPPORTED_VECTOR_ENGINES:
        raise ss.SettingsValidationError(
            f"vector engine '{vec.engine}' is adapter-ready only and not active yet"
        )
    req = "endpoint_url is required for Qdrant" if vec.engine == "qdrant" else None
    validate_endpoint(vec.endpoint_url, allow_private=allow_private, required_msg=req)


def validate_merged_otel(
    otel: sa.OtelStorageConfig,
    update_otel: sa.OtelStorageUpdate,
    *,
    allow_private: bool,
) -> tuple[str | None, str | None]:
    """Validate merged OTel settings and normalize inline API key and auth headers."""
    req = "endpoint_url is required for OTLP export" if otel.mode in ("otlp", "dual") else None
    validate_endpoint(otel.endpoint_url, allow_private=allow_private, required_msg=req)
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


def validate_merged_update(
    draft_doc: sa.StorageDocument,
    update: sa.StorageConfigUpdate,
    *,
    allow_private: bool,
) -> tuple[str | None, str | None]:
    """Validate merged vector/OTel sections and return normalized inline OTel secrets."""
    if update.vector is not None:
        validate_merged_vector(draft_doc.vector, allow_private=allow_private)
    if update.otel is None:
        return None, None
    return validate_merged_otel(draft_doc.otel, update.otel, allow_private=allow_private)


def parse_stored_otel_headers(raw_headers: str | None) -> dict[str, str]:
    """Parse stored OTel auth headers from the vault, ignoring corrupt entries safely."""
    if not raw_headers:
        return {}
    try:
        return sa.parse_auth_headers(raw_headers)
    except ValueError:
        _LOGGER.warning("storage_admin.otel_auth_headers_invalid; ignoring stored headers")
        return {}


__all__ = [
    "STORAGE_VAULT_SLOTS",
    "OtelRuntimeConfig",
    "active_sql_engine",
    "active_sqlite_path",
    "extract_inline_secrets",
    "merge_otel_update",
    "merge_sql_update",
    "merge_vector_update",
    "normalize_sql_host",
    "parse_stored_otel_headers",
    "parse_update_dsn",
    "resolve_sql_engine",
    "sql_origin",
    "sql_restart_required",
    "storage_vault_slot_name",
    "validate_endpoint",
    "validate_merged_otel",
    "validate_merged_update",
    "validate_merged_vector",
    "validate_sql_endpoint",
]
