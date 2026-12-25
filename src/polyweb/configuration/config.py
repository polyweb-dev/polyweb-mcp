"""Application configuration loaded from environment variables and ``.env``."""

import json
import os
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Any, Final, Literal
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, ValidationInfo, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from polyweb.configuration.database import is_memory_database_spec, is_real_database_path
from polyweb.configuration.origins import normalize_origin
from polyweb.models.projects import ProjectRolloutState

_MCP_BEARER_TOKEN_ENVIRONMENT_VARIABLE = "POLYWEB_MCP_BEARER_TOKEN"

#: Master-key file used when neither ``POLYWEB_ENCRYPTION_KEY`` nor
#: ``Settings.encryption_key_file`` names one.
DEFAULT_KEY_FILE = Path.home() / ".local" / "share" / "polyweb" / ".secret_key"

#: Host names that count as local development for the HTTPS override rule.
_LOOPBACK_HOSTS: Final[frozenset[str]] = frozenset({"localhost", "::1"})


def _is_loopback_host(host: str | None) -> bool:
    """Return whether a URL host names the local machine."""

    if not host:
        return False
    normalized = host.strip("[]").lower()
    if normalized in _LOOPBACK_HOSTS:
        return True
    return normalized.startswith("127.")


#: Minimum secret material accepted for the access-token signing key.
AUTH_JWT_SECRET_MIN_BYTES = 32

#: Default MCP forwarding timeout (unchanged for non-ScrapeCreators providers).
DEFAULT_EXECUTION_FORWARD_TIMEOUT_SECONDS: Final[float] = 30.0

#: ScrapeCreators provider-wide authority concurrency defaults and ceiling (vendor soft limit 500).
SCRAPECREATORS_DEFAULT_MAX_CONCURRENCY: Final[int] = 16
SCRAPECREATORS_MAX_CONCURRENCY_CEILING: Final[int] = 499


def _parse_browser_origins(value: Any) -> list[str]:
    """Normalize the browser origin allowlist, or reject an invalid entry.

    A settings file can supply a JSON array or a comma-separated list. Every
    entry must be an exact origin: scheme, host, and optional port only. No
    wildcard, userinfo, path, query, or fragment is accepted, and HTTPS is
    mandatory outside loopback development.
    """

    if isinstance(value, str):
        text = value.strip()
        if not text:
            return []
        if text.startswith("["):
            try:
                value = json.loads(text)
            except json.JSONDecodeError as invalid:
                raise ValueError("browser origins must be a list of exact origins") from invalid
        else:
            value = text.split(",")
    if not isinstance(value, (list, tuple, set, frozenset)):
        raise ValueError("browser origins must be a list of exact origins")
    origins: list[str] = []
    for item in value:
        if not isinstance(item, str):
            raise ValueError("browser origins must be exact origin strings")
        normalized = normalize_origin(item)
        if normalized is None:
            raise ValueError("browser origins must be exact http or https origins")
        if normalized not in origins:
            origins.append(normalized)
    return origins


class Settings(BaseSettings):
    """Provider-neutral runtime settings.

    Environment variables use the ``POLYWEB_`` prefix. Provider credentials
    are resolved by :mod:`polyweb.secrets`, so they do not get copied into
    settings reprs, logs, or ordinary configuration dumps."""

    model_config = SettingsConfigDict(
        env_prefix="POLYWEB_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        hide_input_in_errors=True,
    )

    environment: Literal["development", "test", "production"] = "development"
    log_level: str = "INFO"
    http_timeout_seconds: float = Field(default=20.0, gt=0)
    http_connect_timeout_seconds: float = Field(default=5.0, gt=0)
    http_max_connections: int = Field(default=200, gt=0)
    http_max_keepalive_connections: int = Field(default=100, gt=0)
    user_agent: str = "Polyweb/0.1"
    # Ceiling on search result text per response (snippets plus metadata text);
    # a request's max_chars_total can only lower it (POLYWEBMCP-84).
    search_max_chars_total: int = Field(default=200_000, ge=1)
    encryption_key: SecretStr | None = Field(default=None, repr=False)
    encryption_key_file: Path = DEFAULT_KEY_FILE
    encryption_retired_key_files: list[Path] = Field(default_factory=list)
    encryption_retired_keys: list[SecretStr] = Field(default_factory=list, repr=False)

    # Account and token settings. ``auth_jwt_secret`` is required at auth
    # composition, not at settings construction, so unrelated reads (monitoring,
    # trace export) keep working in a composition without accounts.
    auth_jwt_secret: SecretStr | None = Field(default=None, repr=False)
    auth_jwt_lifetime_seconds: int = Field(default=900, gt=0)
    auth_refresh_lifetime_seconds: int = Field(default=604800, gt=0)
    auth_issuer_url: str | None = None
    mcp_resource_url: str | None = None
    # Exact browser origins allowed to use cookie transport. An empty list is the
    # default and keeps the programmatic JSON pair plus Bearer refresh contract.
    auth_browser_origins: Annotated[list[str], NoDecode] = Field(default_factory=list)
    # The stdio credential is read from the process environment only: the local
    # environment file must never supply an account credential.
    mcp_bearer_token: SecretStr | None = Field(default=None, repr=False)

    # Transport binds. A port is required when its transport starts; no numeric
    # fallback exists, so the worktree ``.env`` stays authoritative.
    api_host: str = "127.0.0.1"
    api_port: int | None = Field(default=None, ge=1, le=65535)
    mcp_host: str = "127.0.0.1"
    mcp_port: int | None = Field(default=None, ge=1, le=65535)

    # Development-only provider mock origin (TASK-000097). When set, the HTTPX
    # transports reroute every request for a known provider API host to this
    # origin (``polyweb.infrastructure.provider_mock``). Blank means off, and a
    # production environment refuses to start with it.
    provider_mock_url: str | None = None

    @model_validator(mode="before")
    @classmethod
    def _process_environment_only(cls, data: Any) -> Any:
        """Read the stdio credential from the process environment only.

        The value is overwritten after the environment file is loaded, so a
        local ``.env`` entry can never become an account credential.
        """

        if isinstance(data, dict):
            raw = os.environ.get(_MCP_BEARER_TOKEN_ENVIRONMENT_VARIABLE)
            data["mcp_bearer_token"] = raw or None
        return data

    @model_validator(mode="after")
    def _refresh_outlives_access(self) -> "Settings":
        """Reject a refresh lifetime that cannot outlive one access token."""

        if self.auth_refresh_lifetime_seconds <= self.auth_jwt_lifetime_seconds:
            raise ValueError("auth refresh lifetime must exceed the access lifetime")
        return self

    @model_validator(mode="after")
    def _provider_mock_outside_production(self) -> "Settings":
        """Refuse a provider mock origin in a production environment."""

        if self.provider_mock_url is not None and self.environment == "production":
            raise ValueError("POLYWEB_PROVIDER_MOCK_URL must not be set in production")
        return self

    @field_validator("provider_mock_url")
    @classmethod
    def _provider_mock_origin(cls, value: str | None) -> str | None:
        """Accept a blank value (off) or an exact http/https origin."""

        if value is None or not value.strip():
            return None
        parsed = urlsplit(value.strip())
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username is not None
            or parsed.path not in {"", "/"}
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("POLYWEB_PROVIDER_MOCK_URL must be an http or https origin")
        return f"{parsed.scheme}://{parsed.netloc}"

    @field_validator("auth_issuer_url", "mcp_resource_url", "execution_authority_url")
    @classmethod
    def _http_url(cls, value: str | None, info: ValidationInfo) -> str | None:
        """Accept only absolute HTTP or HTTPS override URLs.

        Advertised issuer and resource URLs require HTTPS outside loopback.
        The execution authority can use HTTP on a trusted internal network."""

        if value is None:
            return None
        stripped = value.strip()
        if not stripped:
            return None
        parsed = urlsplit(stripped)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ValueError("override URLs must use the http or https scheme")
        if (
            info.field_name != "execution_authority_url"
            and parsed.scheme == "http"
            and not _is_loopback_host(parsed.hostname)
        ):
            raise ValueError("override URLs must use https outside loopback development")
        return stripped.rstrip("/")

    @field_validator("auth_browser_origins", mode="before")
    @classmethod
    def _exact_browser_origins(cls, value: Any) -> list[str]:
        """Accept only an exact origin allowlist.

        A wildcard, a path, userinfo, a fragment, the opaque origin ``null``, or
        a cleartext non-loopback origin raises ``ValueError``, so a misconfigured
        allowlist stops startup instead of widening cookie trust.
        """

        return _parse_browser_origins(value)

    def require_auth_secret(self) -> SecretStr:
        """Return the access-token signing key, or reject production startup.

        Section 7 requires at least 32 random bytes of secret material. The check
        lives here rather than in the model so settings construction stays usable
        for compositions that never authenticate a request.
        """

        secret = self.auth_jwt_secret
        if secret is None or not secret.get_secret_value():
            raise ValueError("POLYWEB_AUTH_JWT_SECRET is required for account authentication")
        material = secret.get_secret_value().encode("utf-8")
        if len(material) < AUTH_JWT_SECRET_MIN_BYTES:
            raise ValueError(
                f"POLYWEB_AUTH_JWT_SECRET must hold at least "
                f"{AUTH_JWT_SECRET_MIN_BYTES} bytes of secret material"
            )
        return secret

    # Trace persistence seam. ``database`` keeps spans in the local SQLite
    # ``trace_spans`` table; ``none`` disables tracing entirely (a no-op
    # runtime). Future exporters (OTLP, Langfuse, LangSmith) plug into
    # ``polyweb.infrastructure.observability.build_span_processors``
    # without touching any route, service, or adapter call site.
    otel_processor: Literal["database", "none"] = "database"
    otel_service_name: str = "polyweb"

    # Projects architecture rollout gate. Defaults to preview mode.
    projects_rollout_state: ProjectRolloutState = ProjectRolloutState.PROJECTS_PREVIEW

    # Execution authority (TASK-000045). The API hosts the one fair scheduler
    # for shared pools; a standalone MCP server forwards to it with the
    # original verified credential, deadline, and trace context. Empty means
    # no forwarding target is configured: the production MCP launch then fails
    # closed unless ``execution_mcp_standalone`` explicitly opts into the
    # exclusive single-runtime (local authority) deployment.
    execution_authority_url: str | None = None
    execution_forward_timeout_seconds: float = Field(
        default=DEFAULT_EXECUTION_FORWARD_TIMEOUT_SECONDS, gt=0
    )
    execution_request_timeout_seconds: float = Field(default=300.0, gt=0)
    execution_mcp_standalone: bool = False
    execution_queue_max_wait_ms: int = Field(default=5000, ge=0)
    execution_queue_max_requests: int = Field(default=100, ge=0)
    execution_queue_max_bytes: int = Field(default=1_000_000, ge=0)
    execution_queue_max_concurrency: int = Field(default=100, ge=1)
    execution_project_max_concurrency: int = Field(default=100, ge=1)
    scrapecreators_max_concurrency: int = Field(
        default=SCRAPECREATORS_DEFAULT_MAX_CONCURRENCY,
        ge=1,
        le=SCRAPECREATORS_MAX_CONCURRENCY_CEILING,
    )
    execution_authority_lease_seconds: float = Field(default=30.0, gt=0)
    execution_authority_recovery_seconds: float = Field(default=5.0, ge=0)

    # Release, upgrade, and host-updater integration (POLYWEBMCP-102).
    db_auto_upgrade: bool = True
    release_channel: Literal["stable", "beta", "nightly"] = "beta"
    release_manifest_url: str | None = None
    updater_url: str | None = None
    updater_hmac_secret: SecretStr | None = Field(default=None, repr=False)
    updater_progress_base_url: str = "/_updater"

    # Unified private/loopback endpoint SSRF opt-in (cache, storage, models).
    # Canonical: POLYWEB_ALLOW_PRIVATE_ENDPOINTS; legacy alias:
    # POLYWEB_CACHE_ALLOW_PRIVATE_ENDPOINTS. Default is fail-closed (False).
    allow_private_endpoints: bool = False

    # Tiered search & fetch caching runtime controls (POLYWEBMCP-104).
    cache_enabled: bool = True
    cache_db: str | None = None
    cache_allow_private_endpoints: bool = False

    # Scoped, time-limited response replay store (POLYWEBMCP-83b).
    result_replay_ttl_seconds: int = Field(default=900, ge=0)
    result_replay_max_entries: int = Field(default=500, ge=1)
    result_replay_max_total_bytes: int = Field(default=32 * 1024 * 1024, ge=1024)
    result_replay_max_entry_bytes: int = Field(default=4 * 1024 * 1024, ge=1024)

    @field_validator("cache_db", mode="before")
    @classmethod
    def _normalize_cache_db(cls, value: Any) -> str | None:
        """Normalize blank values to unset and validate cache DB path syntax."""
        if value is None:
            return None
        if not issubclass(type(value), (str, Path)):
            raise ValueError("POLYWEB_CACHE_DB must be a path string")
        stripped = str(value).strip()
        if not stripped:
            return None
        if is_memory_database_spec(stripped) or is_real_database_path(stripped):
            return stripped
        raise ValueError(f"POLYWEB_CACHE_DB must be a valid database file path, got {value!r}")

    @model_validator(mode="after")
    def _sync_allow_private_endpoints(self) -> "Settings":
        """Sync canonical ``allow_private_endpoints`` and legacy cache alias."""
        if "allow_private_endpoints" in self.model_fields_set:
            self.cache_allow_private_endpoints = self.allow_private_endpoints
        elif "cache_allow_private_endpoints" in self.model_fields_set:
            self.allow_private_endpoints = self.cache_allow_private_endpoints
        return self


def require_transport_port(settings: Settings, *, transport: str) -> int:
    """Return a configured transport port, or reject a start without one.

    Section 7 removes the numeric fallback ports from the launch paths: the
    worktree ``.env`` (or an explicit CLI override) must supply the value.
    """

    port = settings.api_port if transport == "api" else settings.mcp_port
    if port is None:
        raise ValueError(
            f"POLYWEB_{transport.upper()}_PORT is required to start the {transport} transport"
        )
    return port


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return the process-wide cached settings instance."""

    return Settings()
