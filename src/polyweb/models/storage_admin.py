"""Pydantic contracts, DSN parser, and vector catalog for enterprise storage admin."""

from __future__ import annotations

import json
import re
from typing import Annotated, Any, Final, Literal, cast
from urllib.parse import parse_qs, unquote, urlsplit

import pydantic as pd

from polyweb.models.cache import validate_cache_endpoint_url
from polyweb.models.projects import TraceDetailPolicy

STORAGE_SETTINGS_NAMESPACE: Final = "storage"
STORAGE_SCHEMA_VERSION: Final = 1

_HDR_RE = re.compile(r"^[A-Za-z0-9-]{1,128}\Z")
_COLLECTION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")
_BLOCKED_AUTH_HEADERS: Final[frozenset[str]] = frozenset(
    {"host", "content-length", "transfer-encoding", "connection", "content-type"}
)
_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
_SSL_MODES = frozenset({"disable", "prefer", "require", "verify-ca", "verify-full"})
_PG_SCHEMES = frozenset(
    {"postgresql", "postgres", "postgresql+psycopg", "postgresql+psycopg2", "postgresql+asyncpg"}
)
_MYSQL_SCHEMES = frozenset(
    {"mysql", "mysql+pymysql", "mysql+aiomysql", "mariadb", "mariadb+pymysql"}
)

type SqlEngine = Literal["sqlite", "postgresql", "mysql"]
type SqlSslMode = Literal["disable", "prefer", "require", "verify-ca", "verify-full"]
type VectorEngine = Literal["sqlite", "qdrant", "pgvector", "pinecone", "weaviate", "milvus"]
type VectorEngineStatus = Literal["supported", "adapter_ready"]
type OtelExportMode = Literal["local", "otlp", "dual", "none"]
type OtelProtocol = Literal["otlp_http", "otlp_grpc"]
type DeploymentMode = Literal["local", "cloud"]
type StoragePillar = Literal["sql", "vector", "otel"]

SUPPORTED_VECTOR_ENGINES: Final[frozenset[VectorEngine]] = frozenset({"sqlite", "qdrant"})
DEFAULT_SQL_PORTS: Final[dict[SqlEngine, int]] = {"postgresql": 5432, "mysql": 3306}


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


type _OptUrl = Annotated[str | None, pd.AfterValidator(validate_cache_endpoint_url)]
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


VECTOR_ENGINE_CATALOG: Final[tuple[VectorEngineCatalogEntry, ...]] = (
    VectorEngineCatalogEntry(
        engine="sqlite",
        label="Embedded SQLite",
        status="supported",
        supports_local=True,
        supports_cloud=False,
        requires_endpoint=False,
        description="Local SQLite vectors.",
    ),
    VectorEngineCatalogEntry(
        engine="qdrant",
        label="Qdrant",
        status="supported",
        supports_local=True,
        supports_cloud=True,
        requires_endpoint=True,
        description="Local HTTP or Qdrant Cloud HTTPS.",
    ),
    VectorEngineCatalogEntry(
        engine="pgvector",
        label="pgvector",
        status="adapter_ready",
        supports_local=True,
        supports_cloud=True,
        requires_endpoint=True,
        description="PostgreSQL pgvector slot.",
    ),
    VectorEngineCatalogEntry(
        engine="pinecone",
        label="Pinecone",
        status="adapter_ready",
        supports_local=False,
        supports_cloud=True,
        requires_endpoint=True,
        description="Managed Pinecone slot.",
    ),
    VectorEngineCatalogEntry(
        engine="weaviate",
        label="Weaviate",
        status="adapter_ready",
        supports_local=True,
        supports_cloud=True,
        requires_endpoint=True,
        description="Local/Cloud Weaviate slot.",
    ),
    VectorEngineCatalogEntry(
        engine="milvus",
        label="Milvus",
        status="adapter_ready",
        supports_local=True,
        supports_cloud=True,
        requires_endpoint=True,
        description="Local/Cloud Milvus slot.",
    ),
)


def _catalog_copy() -> list[VectorEngineCatalogEntry]:
    return list(VECTOR_ENGINE_CATALOG)


def format_redacted_dsn(cfg: SqlStorageConfig, *, has_password: bool) -> str:
    """Format a password-scrubbed DSN preview from structured SQL settings."""
    if cfg.engine == "sqlite":
        return f"sqlite:///{cfg.database}"
    user_part = ""
    if cfg.username:
        user_part = f"{cfg.username}:***@" if has_password else f"{cfg.username}@"
    host = f"[{cfg.host}]" if cfg.host and ":" in cfg.host else (cfg.host or "")
    port = cfg.port or DEFAULT_SQL_PORTS.get(cfg.engine)
    port_part = f":{port}" if port else ""
    return f"{cfg.engine}://{user_part}{host}{port_part}/{cfg.database}?sslmode={cfg.ssl_mode}"


def parse_sql_dsn(raw: str) -> tuple[SqlStorageConfig, pd.SecretStr | None, str, bool]:
    """Parse and normalize a SQLite, PostgreSQL, or MySQL/MariaDB DSN."""
    text = raw.strip() if isinstance(raw, str) else ""
    if not text or _CTRL_RE.search(raw) or "://" not in text or any(c.isspace() for c in text):
        raise ValueError("DSN must be a valid single-line connection URL without whitespace")
    parsed = urlsplit(text)
    scheme = parsed.scheme.lower()
    if scheme in ("sqlite", "sqlite+aiosqlite"):
        db = parsed.path[1:] if parsed.path.startswith("//") else parsed.path.lstrip("/")
        if not db:
            raise ValueError("SQLite DSN must specify a database path")
        cfg = SqlStorageConfig(engine="sqlite", database=db, ssl_mode="disable")
        return cfg, None, f"sqlite:///{db}", False
    engine: SqlEngine | None = (
        "postgresql" if scheme in _PG_SCHEMES else ("mysql" if scheme in _MYSQL_SCHEMES else None)
    )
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
    password = pd.SecretStr(unquote(parsed.password)) if parsed.password is not None else None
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
    for line in cleaned.splitlines():
        if item := line.strip():
            if ":" not in item:
                raise ValueError("each auth_headers line must use 'Header-Name: value'")
            k, v = item.split(":", 1)
            pairs.append((k, v))
    return pairs


def parse_auth_headers(raw: str) -> dict[str, str]:
    """Parse OTLP auth headers from a JSON object or newline-separated 'Key: Value' lines."""
    if not (cleaned := raw.strip()):
        return {}
    headers: dict[str, str] = {}
    for key, val in _extract_header_pairs(cleaned):
        if not isinstance(key, str) or not isinstance(val, str):
            raise ValueError("auth_headers keys and values must be strings")
        k, v = key.strip(), val.strip()
        if not _HDR_RE.fullmatch(k) or not v or _CTRL_RE.search(v):
            raise ValueError("auth_headers contains an invalid header name or value")
        if k.lower() in _BLOCKED_AUTH_HEADERS:
            raise ValueError(f"auth_headers must not override reserved header '{k}'")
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


class SqlStorageView(SqlStorageConfig):
    password_configured: pd.StrictBool = False
    active_engine: SqlEngine = "sqlite"
    configured_engine: SqlEngine = "sqlite"
    restart_required: pd.StrictBool = False
    redacted_dsn: str = "sqlite:///polyweb.db"


class SqlStorageUpdate(SqlStorageConfig):
    dsn: pd.SecretStr | None = None
    password: pd.SecretStr | None = None
    clear_password: pd.StrictBool = False

    @pd.model_validator(mode="after")
    def _check_secret_clear(self) -> SqlStorageUpdate:
        _reject_set_and_clear(self.password, self.clear_password, "password")
        return self


class VectorStorageConfig(_StorageModel):
    """Vector backend settings; ``engine``/``endpoint_url``/``collection_name`` sync live to cache.

    ``tls_verify`` and ``timeout_seconds`` are persisted and surfaced in connection probes today;
    runtime Qdrant client transport wiring for those two knobs is tracked in a follow-up task.
    """

    engine: VectorEngine = "sqlite"
    deployment_mode: DeploymentMode = "local"
    endpoint_url: _OptUrl = None
    collection_name: _CollectionName = "polyweb_semantic_cache"
    tls_verify: pd.StrictBool = True
    timeout_seconds: float = pd.Field(default=5.0, ge=0.5, le=120.0)


class VectorStorageView(VectorStorageConfig):
    embedding_fingerprint: str | None = None
    effective_collection_name: str | None = None
    api_key_configured: pd.StrictBool = False
    available_engines: list[VectorEngineCatalogEntry] = pd.Field(default_factory=_catalog_copy)


class VectorStorageUpdate(VectorStorageConfig):
    api_key: pd.SecretStr | None = None
    clear_api_key: pd.StrictBool = False

    @pd.model_validator(mode="after")
    def _check_secret_clear(self) -> VectorStorageUpdate:
        _reject_set_and_clear(self.api_key, self.clear_api_key, "api_key")
        return self


class OtelStorageConfig(_StorageModel):
    """Persisted OpenTelemetry export settings and probe configuration.

    All fields are persisted via CAS and readable through ``StorageAdminService.load_otel_runtime``
    and probed via ``/api/v1/system/storage/test-connection``. Live OTLP span-exporter runtime
    wiring into ``observability.py`` is tracked separately in a follow-up task.
    """

    mode: OtelExportMode = "local"
    deployment_mode: DeploymentMode = "local"
    endpoint_url: _OptUrl = None
    protocol: OtelProtocol = "otlp_http"
    sampling_ratio: float = pd.Field(default=1.0, ge=0.0, le=1.0)
    default_trace_capture: TraceDetailPolicy = TraceDetailPolicy.FULL
    retention_days: pd.StrictInt = pd.Field(default=30, ge=1, le=365)
    batch_export_interval_ms: pd.StrictInt = pd.Field(default=5000, ge=100, le=60000)


class OtelStorageView(OtelStorageConfig):
    api_key_configured: pd.StrictBool = False
    auth_headers_configured: pd.StrictBool = False


class OtelStorageUpdate(OtelStorageConfig):
    api_key: pd.SecretStr | None = None
    clear_api_key: pd.StrictBool = False
    auth_headers: pd.SecretStr | None = None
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
    sql: SqlStorageView
    vector: VectorStorageView
    otel: OtelStorageView


class StorageConfigUpdate(_StorageModel):
    expected_revision: pd.StrictInt = pd.Field(ge=0)
    sql: SqlStorageUpdate | None = None
    vector: VectorStorageUpdate | None = None
    otel: OtelStorageUpdate | None = None

    @pd.model_validator(mode="after")
    def _require_any_pillar(self) -> StorageConfigUpdate:
        if self.sql is None and self.vector is None and self.otel is None:
            raise ValueError("storage update must specify at least one pillar")
        return self


class StorageTestConnectionRequest(_StorageModel):
    pillar: StoragePillar
    sql: SqlStorageUpdate | None = None
    vector: VectorStorageUpdate | None = None
    otel: OtelStorageUpdate | None = None


class StorageTestConnectionResponse(_StorageModel):
    ok: pd.StrictBool
    pillar: StoragePillar
    latency_ms: float = pd.Field(ge=0.0)
    details: dict[str, Any] = pd.Field(default_factory=dict)
    error: str | None = None
    tested_at: pd.AwareDatetime
