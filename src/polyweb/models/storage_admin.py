"""Pydantic contracts, DSN parser, and vector catalog for enterprise storage admin."""

from __future__ import annotations

import json
import re
from typing import Annotated, Any, Final, Literal, cast
from urllib.parse import SplitResult, parse_qs, quote, unquote, urlsplit

import pydantic as pd

from polyweb.models.cache import validate_cache_endpoint_url
from polyweb.models.cache_admin import MAX_API_KEY_CHARS, _coerce_finite_float
from polyweb.models.projects import TraceDetailPolicy

STORAGE_SETTINGS_NAMESPACE: Final = "storage"
STORAGE_SCHEMA_VERSION: Final = 1
MAX_SECRET_CHARS: Final = MAX_API_KEY_CHARS
MAX_AUTH_HEADERS_CHARS: Final = 16_384

_HDR_RE = re.compile(r"^[A-Za-z0-9-]{1,128}\Z")
_COLLECTION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")
_HOST_DELIMITERS: Final = "/@?#\\"
_BLOCKED_AUTH_HEADERS: Final[frozenset[str]] = frozenset(
    {"host", "content-length", "transfer-encoding", "connection", "content-type"}
    | {"te", "upgrade", "keep-alive", "trailer", "content-encoding", "proxy-connection"}
)
_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
_SSL_MODES = frozenset({"disable", "prefer", "require", "verify-ca", "verify-full"})
_PG_SCHEMES = frozenset(
    {"postgresql", "postgres", "postgresql+psycopg", "postgresql+psycopg2", "postgresql+asyncpg"}
)

type SqlEngine = Literal["sqlite", "postgresql"]
type SqlSslMode = Literal["disable", "prefer", "require", "verify-ca", "verify-full"]
type VectorEngine = Literal["sqlite", "qdrant", "pgvector", "pinecone", "weaviate", "milvus"]
type VectorEngineStatus = Literal["supported", "adapter_ready"]
type OtelExportMode = Literal["local", "otlp", "dual", "none"]
type OtelProtocol = Literal["otlp_http", "otlp_grpc"]
type DeploymentMode = Literal["local", "cloud"]
type StoragePillar = Literal["sql", "vector", "otel"]

SUPPORTED_VECTOR_ENGINES: Final[frozenset[VectorEngine]] = frozenset({"sqlite", "qdrant"})
DEFAULT_SQL_PORTS: Final[dict[SqlEngine, int]] = {"postgresql": 5432}


def _clean_opt(value: object) -> object:
    if isinstance(value, str):
        if _CTRL_RE.search(value):
            raise ValueError("field must not contain control characters")
        return value.strip() or None
    return value


def _validate_collection_name(value: str) -> str:
    if not _COLLECTION_RE.fullmatch(value) or ".." in value:
        raise ValueError(
            "collection_name must match ^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$ without '..'"
        )
    return value


def _reject_set_and_clear(secret: pd.SecretStr | None, cleared: bool, field_name: str) -> None:
    if cleared and secret is not None and secret.get_secret_value().strip():
        raise ValueError(f"cannot both set and clear {field_name}")


def _is_printable_ascii(value: str) -> bool:
    return all(0x20 <= ord(ch) < 0x7F for ch in value)


def _bound_secret(value: pd.SecretStr | None, limit: int, name: str) -> str | None:
    if value is None:
        return None
    raw = value.get_secret_value()
    if len(raw) > limit:
        raise ValueError(f"{name} must be at most {limit} characters")
    return raw


def _validate_api_key(value: pd.SecretStr | None) -> pd.SecretStr | None:
    raw = _bound_secret(value, MAX_SECRET_CHARS, "API key")
    if raw is None:
        return None
    if not _is_printable_ascii(raw):
        raise ValueError("API key must contain only printable ASCII characters")
    cleaned = raw.strip()
    if any(ch.isspace() for ch in cleaned):
        raise ValueError("API key must not contain internal whitespace")
    return pd.SecretStr(cleaned) if cleaned else None


def _validate_password(value: pd.SecretStr | None) -> pd.SecretStr | None:
    raw = _bound_secret(value, MAX_SECRET_CHARS, "password")
    if raw is None:
        return None
    if _CTRL_RE.search(raw):
        raise ValueError("password must not contain control characters")
    return pd.SecretStr(cleaned) if (cleaned := raw.strip()) else None


def _validate_dsn(value: pd.SecretStr | None) -> pd.SecretStr | None:
    raw = _bound_secret(value, MAX_SECRET_CHARS, "DSN")
    if raw is None or not (cleaned := raw.strip()):
        return None
    parse_sql_dsn(cleaned)
    return pd.SecretStr(cleaned)


def _validate_auth_headers(value: pd.SecretStr | None) -> pd.SecretStr | None:
    raw = _bound_secret(value, MAX_AUTH_HEADERS_CHARS, "auth_headers")
    if raw is None or not raw.strip(" \t\r\n"):
        return None
    parse_auth_headers(raw)
    return value


type _OptUrl = Annotated[str | None, pd.AfterValidator(validate_cache_endpoint_url)]
type _FiniteFloat = Annotated[float, pd.BeforeValidator(_coerce_finite_float)]
type _ApiKeySecret = Annotated[pd.SecretStr | None, pd.AfterValidator(_validate_api_key)]
type _PasswordSecret = Annotated[pd.SecretStr | None, pd.AfterValidator(_validate_password)]
type _DsnSecret = Annotated[pd.SecretStr | None, pd.AfterValidator(_validate_dsn)]
type _AuthHeadersSecret = Annotated[pd.SecretStr | None, pd.AfterValidator(_validate_auth_headers)]
type _CollectionName = Annotated[
    str,
    pd.Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$"),
    pd.AfterValidator(_validate_collection_name),
]


class _StorageModel(pd.BaseModel):
    model_config = pd.ConfigDict(
        frozen=True, extra="forbid", allow_inf_nan=False, hide_input_in_errors=True
    )


class VectorEngineCatalogEntry(_StorageModel):
    """Typed catalog descriptor for one enterprise vector storage engine."""

    engine: VectorEngine
    label: str
    status: VectorEngineStatus
    supports_local: pd.StrictBool
    supports_cloud: pd.StrictBool
    requires_endpoint: pd.StrictBool
    description: str


def _vec(
    engine: VectorEngine,
    label: str,
    status: VectorEngineStatus,
    flags: tuple[bool, bool, bool],
    description: str,
) -> VectorEngineCatalogEntry:
    local, cloud, endpoint = flags
    return VectorEngineCatalogEntry(
        engine=engine,
        label=label,
        status=status,
        supports_local=local,
        supports_cloud=cloud,
        requires_endpoint=endpoint,
        description=description,
    )


VECTOR_ENGINE_CATALOG: Final[tuple[VectorEngineCatalogEntry, ...]] = (
    _vec("sqlite", "Embedded SQLite", "supported", (True, False, False), "Local SQLite vectors."),
    _vec("qdrant", "Qdrant", "supported", (True, True, True), "Local HTTP or Qdrant Cloud HTTPS."),
    _vec("pgvector", "pgvector", "adapter_ready", (True, True, True), "PostgreSQL pgvector slot."),
    _vec("pinecone", "Pinecone", "adapter_ready", (False, True, True), "Managed Pinecone slot."),
    _vec("weaviate", "Weaviate", "adapter_ready", (True, True, True), "Local/Cloud Weaviate slot."),
    _vec("milvus", "Milvus", "adapter_ready", (True, True, True), "Local/Cloud Milvus slot."),
)


def _catalog_copy() -> list[VectorEngineCatalogEntry]:
    return list(VECTOR_ENGINE_CATALOG)


def format_redacted_dsn(cfg: SqlStorageConfig, *, has_password: bool) -> str:
    """Format a password-scrubbed DSN preview from structured SQL settings."""
    if cfg.engine == "sqlite":
        return f"sqlite:///{cfg.database}"
    user_part = ""
    if cfg.username:
        enc_user = quote(cfg.username, safe="")
        user_part = f"{enc_user}:***@" if has_password else f"{enc_user}@"
    elif has_password:
        user_part = ":***@"
    host = f"[{cfg.host}]" if cfg.host and ":" in cfg.host else (cfg.host or "")
    port = cfg.port or DEFAULT_SQL_PORTS.get(cfg.engine)
    port_part = f":{port}" if port else ""
    enc_db = quote(cfg.database, safe="")
    return f"{cfg.engine}://{user_part}{host}{port_part}/{enc_db}?sslmode={cfg.ssl_mode}"


def _parse_sqlite_dsn(parsed: SplitResult) -> tuple[SqlStorageConfig, None, str, bool]:
    if parsed.netloc:
        raise ValueError("SQLite DSN must not specify a host")
    db = parsed.path[1:] if parsed.path.startswith("//") else parsed.path.lstrip("/")
    if not db:
        raise ValueError("SQLite DSN must specify a database path")
    cfg = SqlStorageConfig(engine="sqlite", database=db, ssl_mode="disable")
    return cfg, None, f"sqlite:///{db}", False


def parse_sql_dsn(raw: str) -> tuple[SqlStorageConfig, pd.SecretStr | None, str, bool]:
    """Parse and normalize a SQLite or PostgreSQL DSN."""
    text = raw.strip() if isinstance(raw, str) else ""
    if not text or _CTRL_RE.search(raw) or "://" not in text or any(c.isspace() for c in text):
        raise ValueError("DSN must be a valid single-line connection URL without whitespace")
    parsed = urlsplit(text)
    scheme = parsed.scheme.lower()
    if scheme in ("sqlite", "sqlite+aiosqlite"):
        return _parse_sqlite_dsn(parsed)
    engine: SqlEngine | None = "postgresql" if scheme in _PG_SCHEMES else None
    if engine is None:
        raise ValueError("unsupported SQL DSN scheme")
    try:
        port = DEFAULT_SQL_PORTS[engine] if parsed.port is None else parsed.port
    except ValueError as exc:
        raise ValueError("DSN port must be between 1 and 65535") from exc
    host = (parsed.hostname or "").strip().lower()
    db = unquote(parsed.path.lstrip("/")).strip()
    if not host or not db or not (1 <= port <= 65535):
        raise ValueError("SQL DSN must include valid host, port, and database name")
    query = parse_qs(parsed.query, keep_blank_values=False)
    ssl_raw = (query.get("sslmode") or query.get("ssl_mode") or [None])[0]
    if ssl_raw is not None and ssl_raw.strip().lower() not in _SSL_MODES:
        raise ValueError("unsupported ssl_mode in DSN")
    ssl_mode = cast(SqlSslMode, ssl_raw.strip().lower() if ssl_raw is not None else "prefer")
    username = (unquote(parsed.username) if parsed.username is not None else None) or None
    raw_pw = unquote(parsed.password) if parsed.password is not None else ""
    password = pd.SecretStr(raw_pw) if raw_pw else None
    deployment: DeploymentMode = "local" if host in _LOCAL_HOSTS else "cloud"
    cfg = SqlStorageConfig(
        engine=engine,
        deployment_mode=deployment,
        host=host,
        port=port,
        database=db,
        username=username,
        ssl_mode=ssl_mode,
    )
    redacted = format_redacted_dsn(cfg, has_password=password is not None)
    return cfg, password, redacted, ssl_raw is not None


def _extract_header_pairs(cleaned: str) -> list[tuple[object, object]]:
    if cleaned.startswith("{"):
        try:
            obj = json.loads(cleaned)
        except json.JSONDecodeError as exc:
            raise ValueError("auth_headers must be JSON object or 'Key: Value' lines") from exc
        if not isinstance(obj, dict):
            raise ValueError("auth_headers JSON must be an object")
        return list(obj.items())
    pairs: list[tuple[object, object]] = []
    for raw_line in cleaned.split("\n"):
        if item := raw_line.rstrip("\r").strip(" \t"):
            if ":" not in item:
                raise ValueError("each auth_headers line must use 'Header-Name: value'")
            k, v = item.split(":", 1)
            pairs.append((k, v))
    return pairs


def parse_auth_headers(raw: str) -> dict[str, str]:
    """Parse OTLP auth headers from a JSON object or newline-separated 'Key: Value' lines."""
    if not (cleaned := raw.strip(" \t\r\n")):
        return {}
    headers: dict[str, str] = {}
    seen_lower: set[str] = set()
    for key, val in _extract_header_pairs(cleaned):
        if not isinstance(key, str) or not isinstance(val, str):
            raise ValueError("auth_headers keys and values must be strings")
        k, v = key.strip(" \t"), val.strip(" \t")
        if not _HDR_RE.fullmatch(k) or not v or not _is_printable_ascii(v):
            raise ValueError("auth_headers contains an invalid header name or value")
        low = k.lower()
        if low in _BLOCKED_AUTH_HEADERS:
            raise ValueError(f"auth_headers must not override reserved header '{k}'")
        if low in seen_lower:
            raise ValueError(f"auth_headers contains duplicate header '{k}'")
        seen_lower.add(low)
        headers[k] = v
    return headers


class SqlStorageConfig(_StorageModel):
    engine: SqlEngine = "sqlite"
    deployment_mode: DeploymentMode = "local"
    host: str | None = pd.Field(default=None, max_length=255)
    port: pd.StrictInt | None = pd.Field(default=None, ge=1, le=65535)
    database: str = pd.Field(default="polyweb.db", min_length=1, max_length=512)
    username: str | None = pd.Field(default=None, max_length=256)
    ssl_mode: SqlSslMode = "prefer"
    pool_size: pd.StrictInt = pd.Field(default=10, ge=1, le=200)
    connect_timeout_seconds: pd.StrictInt = pd.Field(default=10, ge=1, le=120)

    @pd.field_validator("host", "username", "database", mode="before")
    @classmethod
    def _clean_sql_strings(cls, value: object) -> object:
        return _clean_opt(value)

    @pd.field_validator("host", mode="after")
    @classmethod
    def _validate_host(cls, value: str | None) -> str | None:
        if value is not None and any(ch.isspace() or ch in _HOST_DELIMITERS for ch in value):
            raise ValueError("host must not contain whitespace or URL delimiters")
        return value


class SqlStorageView(SqlStorageConfig):
    password_configured: pd.StrictBool = False
    active_engine: SqlEngine = "sqlite"
    configured_engine: SqlEngine = "sqlite"
    restart_required: pd.StrictBool = False
    redacted_dsn: str = "sqlite:///polyweb.db"


class SqlStorageUpdate(SqlStorageConfig):
    dsn: _DsnSecret = None
    password: _PasswordSecret = None
    clear_password: pd.StrictBool = False

    @pd.model_validator(mode="after")
    def _check_secret_clear(self) -> SqlStorageUpdate:
        _reject_set_and_clear(self.password, self.clear_password, "password")
        if self.dsn is not None:
            _, dsn_pw, _, _ = parse_sql_dsn(self.dsn.get_secret_value())
            _reject_set_and_clear(dsn_pw, self.clear_password, "password")
            if dsn_pw is not None and self.password is not None:
                raise ValueError("cannot specify both password and a DSN with an embedded password")
        return self


class VectorStorageConfig(_StorageModel):
    """Vector backend settings synced live to cache (tls_verify/timeout runtime deferred)."""

    engine: VectorEngine = "sqlite"
    deployment_mode: DeploymentMode = "local"
    endpoint_url: _OptUrl = None
    collection_name: _CollectionName = "polyweb_semantic_cache"
    tls_verify: pd.StrictBool = True
    timeout_seconds: _FiniteFloat = pd.Field(default=5.0, ge=0.5, le=120.0)


class VectorStorageView(VectorStorageConfig):
    embedding_fingerprint: str | None = None
    effective_collection_name: str | None = None
    api_key_configured: pd.StrictBool = False
    available_engines: list[VectorEngineCatalogEntry] = pd.Field(default_factory=_catalog_copy)


class VectorStorageUpdate(VectorStorageConfig):
    api_key: _ApiKeySecret = None
    clear_api_key: pd.StrictBool = False

    @pd.model_validator(mode="after")
    def _check_secret_clear(self) -> VectorStorageUpdate:
        _reject_set_and_clear(self.api_key, self.clear_api_key, "api_key")
        return self


class OtelStorageConfig(_StorageModel):
    """Persisted OpenTelemetry export settings and probe config (exporter wiring deferred)."""

    mode: OtelExportMode = "local"
    deployment_mode: DeploymentMode = "local"
    endpoint_url: _OptUrl = None
    protocol: OtelProtocol = "otlp_http"
    sampling_ratio: _FiniteFloat = pd.Field(default=1.0, ge=0.0, le=1.0)
    default_trace_capture: TraceDetailPolicy = TraceDetailPolicy.FULL
    retention_days: pd.StrictInt = pd.Field(default=30, ge=1, le=365)
    batch_export_interval_ms: pd.StrictInt = pd.Field(default=5000, ge=100, le=60000)


class OtelStorageView(OtelStorageConfig):
    api_key_configured: pd.StrictBool = False
    auth_headers_configured: pd.StrictBool = False


class OtelStorageUpdate(OtelStorageConfig):
    api_key: _ApiKeySecret = None
    clear_api_key: pd.StrictBool = False
    auth_headers: _AuthHeadersSecret = None
    clear_auth_headers: pd.StrictBool = False

    @pd.model_validator(mode="after")
    def _check_secret_clear(self) -> OtelStorageUpdate:
        _reject_set_and_clear(self.api_key, self.clear_api_key, "api_key")
        _reject_set_and_clear(self.auth_headers, self.clear_auth_headers, "auth_headers")
        return self


class StorageDocument(_StorageModel):
    sql: SqlStorageConfig = pd.Field(default_factory=SqlStorageConfig)
    vector: VectorStorageConfig = pd.Field(default_factory=VectorStorageConfig)
    otel: OtelStorageConfig = pd.Field(default_factory=OtelStorageConfig)
    vault_revision: pd.StrictInt = pd.Field(default=0, ge=0)


class StorageConfigResponse(_StorageModel):
    revision: pd.StrictInt = pd.Field(ge=0)
    cache_revision: pd.StrictInt = pd.Field(default=0, ge=0)
    allow_private_endpoints: pd.StrictBool = False
    sql: SqlStorageView
    vector: VectorStorageView
    otel: OtelStorageView


class StorageConfigUpdate(_StorageModel):
    expected_revision: pd.StrictInt = pd.Field(ge=0)
    expected_cache_revision: pd.StrictInt | None = pd.Field(default=None, ge=0)
    sql: SqlStorageUpdate | None = None
    vector: VectorStorageUpdate | None = None
    otel: OtelStorageUpdate | None = None

    @pd.model_validator(mode="after")
    def _require_any_pillar(self) -> StorageConfigUpdate:
        if self.sql is None and self.vector is None and self.otel is None:
            raise ValueError("storage update must specify at least one pillar")
        if self.vector is not None and self.expected_cache_revision is None:
            raise ValueError("vector updates require expected_cache_revision")
        return self


class StorageTestConnectionRequest(_StorageModel):
    pillar: StoragePillar
    sql: SqlStorageUpdate | None = None
    vector: VectorStorageUpdate | None = None
    otel: OtelStorageUpdate | None = None


class StorageTestConnectionResponse(_StorageModel):
    ok: pd.StrictBool
    pillar: StoragePillar
    latency_ms: _FiniteFloat = pd.Field(ge=0.0)
    details: dict[str, Any] = pd.Field(default_factory=dict)
    error: str | None = None
    tested_at: pd.AwareDatetime
