"""Enterprise storage probe drivers and HTTP/SQLite/gRPC/Vector connection helpers."""

from __future__ import annotations

import asyncio
import re
import sqlite3
import ssl
from collections.abc import Sequence
from contextlib import closing, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, Protocol, cast
from urllib.parse import urlsplit

import httpx
from sqlalchemy import URL, create_engine, text

from polyweb.configuration.database import normalize_real_database_path
from polyweb.infrastructure.secrets import AsyncSecretStore
from polyweb.models import cache as cm
from polyweb.models import cache_admin as ca
from polyweb.models import storage_admin as sa
from polyweb.models.users import UserPrincipal
from polyweb.persistence import database_migrations as dm
from polyweb.persistence.storage import SQLiteRepository
from polyweb.services import cache_admin as cs
from polyweb.services import cache_admin_probes as cap
from polyweb.services.cache_policy import resolve_qdrant_collection_name

_DSN_RE: Final[re.Pattern[str]] = re.compile(
    r"(?i)\b(?:postgres(?:ql)?|mysql|mariadb|sqlite)(?:\+[a-z0-9_]+)?://\S+"
)
_MAX_SQL_PROBE_TIMEOUT_SECONDS: Final[int] = 10
_OTLP_PROBE_TIMEOUT_SECONDS: Final[float] = 5.0
_SQLITE_UNAVAILABLE_ERR: Final[str] = "SQLite database file is unavailable"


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


def scrub_storage_error(
    raw: str, *, secrets: Sequence[str | None] = (), fallback: str = "Storage probe failed"
) -> str:
    """Scrub DSNs and secret values from probe error messages."""
    redacted = _DSN_RE.sub("[DSN]", raw)
    return cs.sanitize_detail(redacted, secrets=secrets, fallback=fallback)


def _build_mysql_ssl_context(ssl_mode: sa.SqlSslMode) -> ssl.SSLContext | None:
    if ssl_mode == "disable":
        return None
    if ssl_mode in ("prefer", "require"):
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        return ctx
    ctx = ssl.create_default_context()
    if ssl_mode == "verify-ca":
        ctx.check_hostname = False
        return ctx
    ctx.check_hostname = True
    ctx.verify_mode = ssl.CERT_REQUIRED
    return ctx


def probe_sqlite_file(path: Path | str) -> SqlProbeOutcome:
    """Safely probe a real SQLite file in strict read-only mode without leaking paths."""
    normalized = normalize_real_database_path(path)
    if normalized is None:
        return SqlProbeOutcome(reachable=False, error=_SQLITE_UNAVAILABLE_ERR)
    resolved = normalized.resolve(strict=False)
    if not resolved.is_file():
        return SqlProbeOutcome(reachable=False, error=_SQLITE_UNAVAILABLE_ERR)
    try:
        uri = f"{resolved.as_uri()}?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=2.0)) as conn:
            conn.execute("PRAGMA query_only = ON")
            ver = str(conn.execute("SELECT sqlite_version()").fetchone()[0])
            conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchall()
        return SqlProbeOutcome(
            reachable=True,
            permissions_ok=True,
            alembic_revision=dm.read_database_revision(resolved),
            server_version=ver,
        )
    except (dm.DatabaseMigrationError, sqlite3.Error, OSError):
        return SqlProbeOutcome(reachable=False, error=_SQLITE_UNAVAILABLE_ERR)


def _external_connect_args(cfg: sa.SqlStorageConfig) -> dict[str, Any]:
    timeout_s = min(cfg.connect_timeout_seconds, _MAX_SQL_PROBE_TIMEOUT_SECONDS)
    connect_args: dict[str, Any] = {"connect_timeout": timeout_s}
    if cfg.engine == "postgresql":
        connect_args["sslmode"] = cfg.ssl_mode
    elif (ssl_ctx := _build_mysql_ssl_context(cfg.ssl_mode)) is not None:
        connect_args["ssl"] = ssl_ctx
    return connect_args


class DefaultSqlProbeDriver:
    """Default SQL reachability, permission, and Alembic revision probe driver."""

    def __init__(self, active_sqlite_path: Path | None = None) -> None:
        self._active = active_sqlite_path

    @staticmethod
    def _probe_external(cfg: sa.SqlStorageConfig, password: str | None) -> SqlProbeOutcome:
        driver = "postgresql+psycopg" if cfg.engine == "postgresql" else "mysql+pymysql"
        port = cfg.port or sa.DEFAULT_SQL_PORTS.get(cfg.engine)
        url = URL.create(driver, cfg.username, password, cfg.host, port, cfg.database)
        connect_args = _external_connect_args(cfg)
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
            target: Path | str = self._active if use_active and self._active else config.database
            return await asyncio.to_thread(probe_sqlite_file, target)
        return await asyncio.to_thread(self._probe_external, config, password)


async def probe_otlp_grpc(url: str) -> tuple[bool, int | None, str | None, str]:
    """Probe an OTLP gRPC endpoint using TCP or TLS handshake for ``https://`` targets."""
    parsed = urlsplit(url)
    use_tls = parsed.scheme.lower() == "https"
    probe_mode = "tls_connect" if use_tls else "tcp_connect"
    port = parsed.port or (443 if use_tls else 4317)
    host = parsed.hostname or ""
    ssl_ctx = ssl.create_default_context() if use_tls else None
    try:
        _, writer = await asyncio.wait_for(
            asyncio.open_connection(
                host,
                port,
                ssl=ssl_ctx,
                server_hostname=host if use_tls else None,
            ),
            timeout=_OTLP_PROBE_TIMEOUT_SECONDS,
        )
        writer.close()
        await writer.wait_closed()
        return True, None, None, probe_mode
    except (OSError, TimeoutError) as exc:
        return False, None, f"OTLP gRPC endpoint unreachable ({type(exc).__name__})", probe_mode


async def probe_otlp_http(
    url: str,
    headers: dict[str, str],
    http_client: httpx.AsyncClient | None,
) -> tuple[bool, int | None, str | None]:
    """Send a minimal empty OTLP/HTTP trace probe without following redirects."""
    suffix = "" if url.endswith(("/v1/traces", "/v1/logs")) else "/v1/traces"
    target = f"{url.rstrip('/')}{suffix}"
    req_headers = {"Content-Type": "application/json", **headers}
    try:
        if http_client is not None:
            resp = await http_client.post(
                target,
                json={"resourceSpans": []},
                headers=req_headers,
                follow_redirects=False,
                timeout=_OTLP_PROBE_TIMEOUT_SECONDS,
            )
        else:
            async with httpx.AsyncClient(
                timeout=_OTLP_PROBE_TIMEOUT_SECONDS, follow_redirects=False
            ) as client:
                resp = await client.post(
                    target,
                    json={"resourceSpans": []},
                    headers=req_headers,
                    follow_redirects=False,
                    timeout=_OTLP_PROBE_TIMEOUT_SECONDS,
                )
    except httpx.HTTPError as exc:
        return False, None, f"OTLP HTTP request failed ({type(exc).__name__})"
    ok = 200 <= resp.status_code < 300
    return ok, resp.status_code, None if ok else f"OTLP HTTP returned status {resp.status_code}"


async def probe_otlp(
    url: str,
    protocol: sa.OtelProtocol,
    headers: dict[str, str],
    http_client: httpx.AsyncClient | None,
) -> tuple[bool, int | None, str | None, str | None]:
    """Dispatch an OTLP probe over HTTP/JSON or gRPC TCP/TLS."""
    if protocol == "otlp_grpc":
        return await probe_otlp_grpc(url)
    ok, status_code, err = await probe_otlp_http(url, headers, http_client)
    return ok, status_code, err, None


def _resolve_vector_draft(
    cur: ca.CacheSystemConfigResponse,
    saved_vector: sa.VectorStorageConfig,
    draft: sa.VectorStorageUpdate | None,
) -> tuple[sa.VectorEngine, str | None, str, bool, float]:
    fields = draft.model_fields_set if draft is not None else set[str]()
    engine = (
        draft.engine
        if draft is not None and "engine" in fields
        else cast(sa.VectorEngine, cur.config.backend.value)
    )
    qdrant_url = (
        draft.endpoint_url
        if draft is not None and "endpoint_url" in fields
        else cur.config.qdrant_url
    )
    qdrant_col = (
        draft.collection_name
        if draft is not None and "collection_name" in fields
        else cur.config.qdrant_collection
    )
    tls_verify = (
        draft.tls_verify
        if draft is not None and "tls_verify" in fields
        else saved_vector.tls_verify
    )
    timeout_s = (
        draft.timeout_seconds
        if draft is not None and "timeout_seconds" in fields
        else saved_vector.timeout_seconds
    )
    return engine, qdrant_url, qdrant_col, tls_verify, timeout_s


async def probe_vector_store(
    repo: SQLiteRepository,
    store: AsyncSecretStore | None,
    principal: UserPrincipal,
    saved_vector: sa.VectorStorageConfig,
    draft: sa.VectorStorageUpdate | None,
    *,
    allow_private: bool,
    cache_db_path: Path | str | None,
    http_client: httpx.AsyncClient | None,
) -> tuple[bool, dict[str, Any], str | None]:
    """Probe the configured or draft vector engine via ``cache_admin_probes``."""
    cur = await cs.get_system_cache_config(repo, None, principal)
    engine, qdrant_url, qdrant_col, tls_verify, timeout_s = _resolve_vector_draft(
        cur, saved_vector, draft
    )
    if engine not in sa.SUPPORTED_VECTOR_ENGINES:
        err = f"Vector engine '{engine}' is adapter-ready only"
        return False, {"engine": engine, "status": "adapter_ready"}, err
    clear_key = bool(draft is not None and draft.clear_api_key)
    probe_store = None if clear_key else store
    inline_key = None if (draft is None or clear_key) else draft.api_key
    req = ca.CacheConnectionTestRequest.model_validate(
        {
            "target": ca.CacheTestTarget.VECTOR_STORE,
            "backend": cm.CacheBackendKind(engine),
            "qdrant_url": qdrant_url,
            "qdrant_collection": qdrant_col,
            "qdrant_api_key": inline_key,
        }
    )
    res = await cap.test_connection(
        repo,
        probe_store,
        principal,
        req,
        allow_private_endpoints=allow_private,
        cache_db_path=cache_db_path,
        http_client=http_client,
    )
    eff_col = (
        resolve_qdrant_collection_name(qdrant_col, cur.embedding_fingerprint)
        if engine == "qdrant"
        else None
    )
    details: dict[str, Any] = {
        "engine": engine,
        "embedding_fingerprint": cur.embedding_fingerprint,
        "effective_collection_name": eff_col,
        "detail": res.detail,
        "tls_verify": tls_verify,
        "timeout_seconds": timeout_s,
    }
    return res.ok, details, None if res.ok else res.detail


__all__ = [
    "DefaultSqlProbeDriver",
    "SqlProbeDriver",
    "SqlProbeOutcome",
    "probe_otlp",
    "probe_otlp_grpc",
    "probe_otlp_http",
    "probe_sqlite_file",
    "probe_vector_store",
    "scrub_storage_error",
]
