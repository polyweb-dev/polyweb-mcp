"""Enterprise storage probe drivers and IP-pinned HTTP/SQLite/PostgreSQL/gRPC/Vector probes."""

from __future__ import annotations

import asyncio
import ipaddress
import re
import sqlite3
import ssl
from collections.abc import Sequence
from contextlib import AsyncExitStack, closing, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, Protocol, cast

import httpx
from sqlalchemy import URL, create_engine, text

from polyweb.configuration.database import normalize_real_database_path
from polyweb.infrastructure.secrets import AsyncSecretStore
from polyweb.infrastructure.ssrf_network import (
    build_pinned_http_client,
    resolve_and_validate_ips_sync,
    resolve_pinned_grpc_target,
)
from polyweb.models import cache as cm
from polyweb.models import cache_admin as ca
from polyweb.models import storage_admin as sa
from polyweb.models.users import UserPrincipal
from polyweb.persistence.storage import SQLiteRepository
from polyweb.services import cache_admin as cs
from polyweb.services import cache_admin_probes as cap
from polyweb.services.cache_policy import resolve_qdrant_collection_name

_DSN_RE: Final = re.compile(r"(?i)\b(?:postgres(?:ql)?|sqlite)(?:\+[a-z0-9_]+)?://\S+")
_SQL_HOST_RE: Final = re.compile(
    r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*$"
)
_SQL_HOST_ERR: Final = "SQL host must be a valid single hostname or IP address"
_MAX_SQL_TIMEOUT: Final = 10
_OTLP_TIMEOUT: Final = 5.0
_SQLITE_ERR: Final = "SQLite database file is unavailable"


@dataclass(frozen=True, slots=True)
class SqlProbeOutcome:
    reachable: bool
    permissions_ok: bool = False
    alembic_revision: str | None = None
    server_version: str | None = None
    error: str | None = None


class SqlProbeDriver(Protocol):
    async def probe(
        self, config: sa.SqlStorageConfig, *, password: str | None, expected_head: str
    ) -> SqlProbeOutcome: ...


def scrub_storage_error(
    raw: str, *, secrets: Sequence[str | None] = (), fallback: str = "Storage probe failed"
) -> str:
    return cs.sanitize_detail(_DSN_RE.sub("[DSN]", raw), secrets=secrets, fallback=fallback)


def probe_sqlite_file(path: Path | str) -> SqlProbeOutcome:
    norm = normalize_real_database_path(path)
    if norm is None or not (resolved := norm.resolve(strict=False)).is_file():
        return SqlProbeOutcome(False, error=_SQLITE_ERR)
    try:
        with closing(sqlite3.connect(f"{resolved.as_uri()}?mode=ro", uri=True, timeout=2.0)) as cn:
            cn.execute("PRAGMA query_only = ON")
            ver = str(cn.execute("SELECT sqlite_version()").fetchone()[0])
            cn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchall()
            rev: str | None = None
            with suppress(sqlite3.Error):
                q = "SELECT version_num FROM alembic_version"
                rows = [str(r[0]) for r in cn.execute(q).fetchall() if r and r[0]]
                rev = ",".join(sorted(rows)) if rows else None
        return SqlProbeOutcome(True, True, rev, ver)
    except (sqlite3.Error, OSError):
        return SqlProbeOutcome(False, error=_SQLITE_ERR)


def _validate_single_sql_host(raw_host: str | None) -> str:
    if raw_host is None or any(
        ord(c) < 0x20 or 0x7F <= ord(c) <= 0x9F or c in "\u2028\u2029" for c in raw_host
    ):
        raise ValueError(_SQL_HOST_ERR)
    if not (raw := raw_host.strip()) or any(c.isspace() for c in raw):
        raise ValueError(_SQL_HOST_ERR)
    br = raw.startswith("[") and raw.endswith("]")
    cand = raw[1:-1] if br else raw
    if "%" in cand:
        raise ValueError(_SQL_HOST_ERR)
    with suppress(ValueError):
        addr = ipaddress.ip_address(cand)
        if br and addr.version != 6:
            raise ValueError(_SQL_HOST_ERR)
        return cand
    if br:
        raise ValueError(_SQL_HOST_ERR)
    try:
        host = raw.removesuffix(".").encode("idna").decode("ascii")
    except UnicodeError as exc:
        raise ValueError(_SQL_HOST_ERR) from exc
    if len(host) > 253 or not _SQL_HOST_RE.fullmatch(host):
        raise ValueError(_SQL_HOST_ERR)
    return host


def _validate_sql_target(cfg: sa.SqlStorageConfig, *, allow_private: bool) -> tuple[str, int]:
    host = _validate_single_sql_host(cfg.host)
    port = cfg.port or sa.DEFAULT_SQL_PORTS.get(cfg.engine)
    if port is None or not (1 <= port <= 65535):
        raise ValueError("SQL port must be between 1 and 65535")
    host_fmt = f"[{host}]" if ":" in host else host
    cm.validate_cache_endpoint_url(f"http://{host_fmt}:{port}", allow_private=allow_private)
    return host, port


class DefaultSqlProbeDriver:
    def __init__(
        self, active_sqlite_path: Path | None = None, *, allow_private: bool = False
    ) -> None:
        self._active = active_sqlite_path
        self._allow_private = cs.require_bool(allow_private, "allow_private")

    def _probe_external(self, cfg: sa.SqlStorageConfig, pw: str | None) -> SqlProbeOutcome:
        drv = "postgresql+psycopg"
        try:
            host, port = _validate_sql_target(cfg, allow_private=self._allow_private)
            ips = resolve_and_validate_ips_sync(host, port, allow_private=self._allow_private)
        except (ValueError, OSError) as exc:
            err = scrub_storage_error(str(exc), secrets=(pw,), fallback="Invalid SQL target")
            return SqlProbeOutcome(False, error=err)
        url = URL.create(drv, cfg.username, pw, host, port, cfg.database)
        t_s = min(cfg.connect_timeout_seconds, _MAX_SQL_TIMEOUT)
        base_args = {
            "connect_timeout": t_s,
            "sslmode": cfg.ssl_mode,
            "options": f"-c statement_timeout={t_s * 1000}",
        }
        last_err: str | None = None
        for ip in ips:
            try:
                eng = create_engine(
                    url, connect_args={**base_args, "hostaddr": ip}, pool_pre_ping=True
                )
            except ImportError:
                return SqlProbeOutcome(False, error=f"Database driver '{drv}' not installed")
            except Exception as exc:
                err = scrub_storage_error(f"SQL probe failed: {exc}", secrets=(pw,))
                return SqlProbeOutcome(False, error=err)
            try:
                with eng.connect() as conn:
                    ver = str(conn.execute(text("SELECT version()")).scalar_one_or_none() or "")
                    row = None
                    with suppress(Exception):
                        q = text("SELECT version_num FROM alembic_version LIMIT 1")
                        row = conn.execute(q).first()
                return SqlProbeOutcome(True, True, str(row[0]) if row else None, ver or None)
            except Exception as exc:
                last_err = scrub_storage_error(f"SQL probe failed: {exc}", secrets=(pw,))
            finally:
                eng.dispose()
        return SqlProbeOutcome(False, error=last_err or "SQL probe failed")

    async def probe(
        self, config: sa.SqlStorageConfig, *, password: str | None, expected_head: str
    ) -> SqlProbeOutcome:
        del expected_head
        if config.engine == "sqlite":
            target: Path | str = (
                self._active
                if self._active is not None and config.database == "polyweb.db"
                else config.database
            )
            return await asyncio.to_thread(probe_sqlite_file, target)
        return await asyncio.to_thread(self._probe_external, config, password)


def _validate_otlp_url(url: str, *, allow_private: bool) -> str:
    cleaned = cm.validate_cache_endpoint_url(
        url, allow_private=cs.require_bool(allow_private, "allow_private")
    )
    if not cleaned:
        raise ValueError("OTLP endpoint_url is required")
    return cleaned


async def probe_otlp_grpc(
    url: str, *, allow_private: bool = False
) -> tuple[bool, int | None, str | None, str]:
    try:
        cleaned = _validate_otlp_url(url, allow_private=allow_private)
        target = await resolve_pinned_grpc_target(cleaned, allow_private=allow_private)
    except (ValueError, OSError) as exc:
        return (
            False,
            None,
            scrub_storage_error(str(exc), fallback="Invalid OTLP gRPC endpoint"),
            "tcp_connect",
        )
    mode, ssl_ctx = (
        ("tls_connect", ssl.create_default_context()) if target.use_tls else ("tcp_connect", None)
    )
    sni, last = (target.ssl_target_name_override if target.use_tls else None), None
    for ip in target.ips:
        writer: asyncio.StreamWriter | None = None
        try:
            _, writer = await asyncio.wait_for(
                asyncio.open_connection(ip, target.port, ssl=ssl_ctx, server_hostname=sni),
                timeout=_OTLP_TIMEOUT,
            )
            return True, None, None, mode
        except (OSError, TimeoutError) as exc:
            last = exc
        finally:
            if writer is not None:
                writer.close()
                with suppress(OSError, TimeoutError):
                    await asyncio.wait_for(writer.wait_closed(), timeout=1.0)
    err_name = type(last).__name__ if last else "OSError"
    return False, None, f"OTLP gRPC endpoint unreachable ({err_name})", mode


async def probe_otlp_http(
    url: str,
    headers: dict[str, str],
    http_client: httpx.AsyncClient | None,
    *,
    allow_private: bool = False,
) -> tuple[bool, int | None, str | None]:
    try:
        cleaned = _validate_otlp_url(url, allow_private=allow_private)
    except ValueError as exc:
        return False, None, scrub_storage_error(str(exc), fallback="Invalid OTLP HTTP endpoint")
    target = cleaned if cleaned.endswith(("/v1/traces", "/v1/logs")) else f"{cleaned}/v1/traces"
    try:
        async with AsyncExitStack() as stack:
            cli = http_client or await stack.enter_async_context(
                build_pinned_http_client(allow_private=allow_private, timeout=_OTLP_TIMEOUT)
            )
            async with cli.stream(
                "POST",
                target,
                json={"resourceSpans": []},
                headers={"Content-Type": "application/json", **headers},
                follow_redirects=False,
                timeout=_OTLP_TIMEOUT,
            ) as resp:
                code = resp.status_code
    except httpx.HTTPError as exc:
        return False, None, f"OTLP HTTP request failed ({type(exc).__name__})"
    ok = 200 <= code < 300
    return ok, code, None if ok else f"OTLP HTTP returned status {code}"


async def probe_otlp(
    url: str,
    protocol: sa.OtelProtocol,
    headers: dict[str, str],
    http_client: httpx.AsyncClient | None,
    *,
    allow_private: bool = False,
) -> tuple[bool, int | None, str | None, str | None]:
    if protocol == "otlp_grpc":
        return await probe_otlp_grpc(url, allow_private=allow_private)
    ok, code, err = await probe_otlp_http(url, headers, http_client, allow_private=allow_private)
    return ok, code, err, None


def _pick[T](draft: sa.VectorStorageUpdate | None, field: str, default: T) -> T:
    return cast(T, getattr(draft, field)) if draft and field in draft.model_fields_set else default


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
    cur = await cs.get_system_cache_config(repo, None, principal)
    eng = _pick(draft, "engine", cast(sa.VectorEngine, cur.config.backend.value))
    q_url = _pick(draft, "endpoint_url", cur.config.qdrant_url)
    q_col = _pick(draft, "collection_name", cur.config.qdrant_collection)
    tls = _pick(draft, "tls_verify", saved_vector.tls_verify)
    t_s = _pick(draft, "timeout_seconds", saved_vector.timeout_seconds)
    if eng not in sa.SUPPORTED_VECTOR_ENGINES:
        msg = f"Vector engine '{eng}' is adapter-ready only"
        return False, {"engine": eng, "status": "adapter_ready"}, msg
    if eng == "qdrant" and not q_url:
        return False, {"engine": eng}, "Qdrant endpoint_url is required"
    clr = bool(draft and draft.clear_api_key)
    key = None if (draft is None or clr) else draft.api_key
    req = ca.CacheConnectionTestRequest(
        target=ca.CacheTestTarget.VECTOR_STORE,
        backend=cm.CacheBackendKind(eng),
        qdrant_url=q_url,
        qdrant_collection=q_col,
        qdrant_api_key=key,
    )
    async with AsyncExitStack() as stack:
        cli = http_client
        if eng == "qdrant" and cli is None:
            cli = await stack.enter_async_context(
                build_pinned_http_client(allow_private=allow_private, timeout=t_s, verify=tls)
            )
        st = None if clr else store
        res = await cap.test_connection(
            repo,
            st,
            principal,
            req,
            allow_private_endpoints=allow_private,
            cache_db_path=cache_db_path,
            http_client=cli,
        )
    fp = cur.embedding_fingerprint
    eff = resolve_qdrant_collection_name(q_col, fp) if eng == "qdrant" else None
    det = dict(
        engine=eng,
        embedding_fingerprint=fp,
        effective_collection_name=eff,
        detail=res.detail,
        tls_verify=tls,
        timeout_seconds=t_s,
    )
    return res.ok, det, None if res.ok else res.detail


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
