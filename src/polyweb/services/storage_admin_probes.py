"""Enterprise storage probe drivers and HTTP/SQLite/gRPC/Vector connection helpers."""

from __future__ import annotations

import asyncio
import ipaddress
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
from polyweb.persistence.storage import SQLiteRepository
from polyweb.services import cache_admin as cs
from polyweb.services import cache_admin_probes as cap
from polyweb.services.cache_policy import resolve_qdrant_collection_name

_DSN_RE: Final[re.Pattern[str]] = re.compile(
    r"(?i)\b(?:postgres(?:ql)?|mysql|mariadb|sqlite)(?:\+[a-z0-9_]+)?://\S+"
)
_SQL_HOST_RE: Final[re.Pattern[str]] = re.compile(
    r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*$"
)
_SQL_HOST_ERR: Final[str] = "SQL host must be a valid single hostname or IP address"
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
            rev: str | None = None
            with suppress(sqlite3.Error):
                rows = [
                    str(r[0])
                    for r in conn.execute("SELECT version_num FROM alembic_version").fetchall()
                    if r and r[0]
                ]
                rev = ",".join(sorted(rows)) if rows else None
        return SqlProbeOutcome(
            reachable=True,
            permissions_ok=True,
            alembic_revision=rev,
            server_version=ver,
        )
    except (sqlite3.Error, OSError):
        return SqlProbeOutcome(reachable=False, error=_SQLITE_UNAVAILABLE_ERR)


def _external_connect_args(cfg: sa.SqlStorageConfig) -> dict[str, Any]:
    timeout_s = min(cfg.connect_timeout_seconds, _MAX_SQL_PROBE_TIMEOUT_SECONDS)
    connect_args: dict[str, Any] = {"connect_timeout": timeout_s}
    if cfg.engine == "postgresql":
        connect_args["sslmode"] = cfg.ssl_mode
        connect_args["options"] = f"-c statement_timeout={timeout_s * 1000}"
    else:
        connect_args["read_timeout"] = timeout_s
        connect_args["write_timeout"] = timeout_s
        if (ssl_ctx := _build_mysql_ssl_context(cfg.ssl_mode)) is not None:
            connect_args["ssl"] = ssl_ctx
    return connect_args


def _parse_sql_ip(raw: str) -> str | None:
    bracketed = raw.startswith("[") and raw.endswith("]")
    candidate = raw[1:-1] if bracketed else raw
    if "%" in candidate:
        raise ValueError(_SQL_HOST_ERR)
    try:
        addr = ipaddress.ip_address(candidate)
    except ValueError:
        if bracketed:
            raise ValueError(_SQL_HOST_ERR) from None
        return None
    if bracketed and addr.version != 6:
        raise ValueError(_SQL_HOST_ERR)
    return candidate


def _validate_single_sql_host(raw_host: str | None) -> str:
    if raw_host is None:
        raise ValueError(_SQL_HOST_ERR)
    if any(ord(ch) < 0x20 or 0x7F <= ord(ch) <= 0x9F or ch in "\u2028\u2029" for ch in raw_host):
        raise ValueError(_SQL_HOST_ERR)
    raw = raw_host.strip()
    if not raw or any(ch.isspace() for ch in raw):
        raise ValueError(_SQL_HOST_ERR)
    if (ip_host := _parse_sql_ip(raw)) is not None:
        return ip_host
    candidate = raw.removesuffix(".")
    try:
        ascii_host = candidate.encode("idna").decode("ascii")
    except UnicodeError as exc:
        raise ValueError(_SQL_HOST_ERR) from exc
    if len(ascii_host) > 253 or not _SQL_HOST_RE.fullmatch(ascii_host):
        raise ValueError(_SQL_HOST_ERR)
    return ascii_host


def _validate_sql_probe_target(cfg: sa.SqlStorageConfig, *, allow_private: bool) -> tuple[str, int]:
    host = _validate_single_sql_host(cfg.host)
    port = cfg.port or sa.DEFAULT_SQL_PORTS.get(cfg.engine)
    if port is None or not (1 <= port <= 65535):
        raise ValueError("SQL port must be between 1 and 65535")
    host_fmt = f"[{host}]" if ":" in host else host
    cm.validate_cache_endpoint_url(f"http://{host_fmt}:{port}", allow_private=allow_private)
    return host, port


class DefaultSqlProbeDriver:
    """Default SQL reachability, permission, and Alembic revision probe driver."""

    def __init__(
        self, active_sqlite_path: Path | None = None, *, allow_private: bool = False
    ) -> None:
        self._active = active_sqlite_path
        self._allow_private = cs.require_bool(allow_private, "allow_private")

    def _probe_external(self, cfg: sa.SqlStorageConfig, password: str | None) -> SqlProbeOutcome:
        driver = "postgresql+psycopg" if cfg.engine == "postgresql" else "mysql+pymysql"
        try:
            host, port = _validate_sql_probe_target(cfg, allow_private=self._allow_private)
        except ValueError as exc:
            err = scrub_storage_error(str(exc), secrets=(password,), fallback="Invalid SQL target")
            return SqlProbeOutcome(reachable=False, error=err)
        url = URL.create(driver, cfg.username, password, host, port, cfg.database)
        connect_args = _external_connect_args(cfg)
        try:
            engine = create_engine(url, connect_args=connect_args, pool_pre_ping=True)
        except ImportError:
            msg = f"Database driver '{driver}' not installed"
            return SqlProbeOutcome(reachable=False, error=msg)
        except Exception as exc:
            err = scrub_storage_error(f"SQL probe failed: {exc}", secrets=(password,))
            return SqlProbeOutcome(reachable=False, error=err)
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
            err = scrub_storage_error(f"SQL probe failed: {exc}", secrets=(password,))
            return SqlProbeOutcome(reachable=False, error=err)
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


def _validate_otlp_url(url: str, *, allow_private: bool) -> str:
    allow_priv = cs.require_bool(allow_private, "allow_private")
    cleaned = cm.validate_cache_endpoint_url(url, allow_private=allow_priv)
    if not cleaned:
        raise ValueError("OTLP endpoint_url is required")
    return cleaned


async def probe_otlp_grpc(
    url: str, *, allow_private: bool = False
) -> tuple[bool, int | None, str | None, str]:
    """Probe an OTLP gRPC endpoint using TCP or TLS handshake for ``https://`` targets."""
    try:
        cleaned = _validate_otlp_url(url, allow_private=allow_private)
    except ValueError as exc:
        err = scrub_storage_error(str(exc), fallback="Invalid OTLP gRPC endpoint")
        return False, None, err, "tcp_connect"
    parsed = urlsplit(cleaned)
    use_tls = parsed.scheme.lower() == "https"
    probe_mode = "tls_connect" if use_tls else "tcp_connect"
    port = parsed.port if parsed.port is not None else (443 if use_tls else 4317)
    host = parsed.hostname or ""
    ssl_ctx = ssl.create_default_context() if use_tls else None
    writer: asyncio.StreamWriter | None = None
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
        return True, None, None, probe_mode
    except (OSError, TimeoutError) as exc:
        return False, None, f"OTLP gRPC endpoint unreachable ({type(exc).__name__})", probe_mode
    finally:
        if writer is not None:
            writer.close()
            with suppress(OSError, TimeoutError):
                await asyncio.wait_for(writer.wait_closed(), timeout=1.0)


async def _post_otlp_status(
    client: httpx.AsyncClient, target: str, req_headers: dict[str, str]
) -> int:
    async with client.stream(
        "POST",
        target,
        json={"resourceSpans": []},
        headers=req_headers,
        follow_redirects=False,
        timeout=_OTLP_PROBE_TIMEOUT_SECONDS,
    ) as resp:
        return resp.status_code


async def probe_otlp_http(
    url: str,
    headers: dict[str, str],
    http_client: httpx.AsyncClient | None,
    *,
    allow_private: bool = False,
) -> tuple[bool, int | None, str | None]:
    """Send a minimal empty OTLP/HTTP trace probe without following redirects or buffering body."""
    try:
        cleaned = _validate_otlp_url(url, allow_private=allow_private)
    except ValueError as exc:
        return False, None, scrub_storage_error(str(exc), fallback="Invalid OTLP HTTP endpoint")
    target = cleaned if cleaned.endswith(("/v1/traces", "/v1/logs")) else f"{cleaned}/v1/traces"
    req_headers = {"Content-Type": "application/json", **headers}
    try:
        if http_client is not None:
            status_code = await _post_otlp_status(http_client, target, req_headers)
        else:
            async with httpx.AsyncClient(
                timeout=_OTLP_PROBE_TIMEOUT_SECONDS, follow_redirects=False
            ) as client:
                status_code = await _post_otlp_status(client, target, req_headers)
    except httpx.HTTPError as exc:
        return False, None, f"OTLP HTTP request failed ({type(exc).__name__})"
    ok = 200 <= status_code < 300
    return ok, status_code, None if ok else f"OTLP HTTP returned status {status_code}"


async def probe_otlp(
    url: str,
    protocol: sa.OtelProtocol,
    headers: dict[str, str],
    http_client: httpx.AsyncClient | None,
    *,
    allow_private: bool = False,
) -> tuple[bool, int | None, str | None, str | None]:
    """Dispatch an OTLP probe over HTTP/JSON or gRPC TCP/TLS."""
    if protocol == "otlp_grpc":
        return await probe_otlp_grpc(url, allow_private=allow_private)
    ok, status_code, err = await probe_otlp_http(
        url, headers, http_client, allow_private=allow_private
    )
    return ok, status_code, err, None


def _pick_draft[T](draft: sa.VectorStorageUpdate | None, field: str, default: T) -> T:
    if draft is not None and field in draft.model_fields_set:
        return cast(T, getattr(draft, field))
    return default


def _resolve_vector_draft(
    cur: ca.CacheSystemConfigResponse,
    saved_vector: sa.VectorStorageConfig,
    draft: sa.VectorStorageUpdate | None,
) -> tuple[sa.VectorEngine, str | None, str, bool, float]:
    return (
        _pick_draft(draft, "engine", cast(sa.VectorEngine, cur.config.backend.value)),
        _pick_draft(draft, "endpoint_url", cur.config.qdrant_url),
        _pick_draft(draft, "collection_name", cur.config.qdrant_collection),
        _pick_draft(draft, "tls_verify", saved_vector.tls_verify),
        _pick_draft(draft, "timeout_seconds", saved_vector.timeout_seconds),
    )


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
    if engine == "qdrant" and not qdrant_url:
        return False, {"engine": engine}, "Qdrant endpoint_url is required"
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
