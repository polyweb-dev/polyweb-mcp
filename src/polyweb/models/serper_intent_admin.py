"""Pure Pydantic wire contracts and vault-slot helpers for Serper intent-routing admin."""

from __future__ import annotations

import re
from collections.abc import Mapping
from ipaddress import ip_address
from typing import Annotated, Final
from urllib.parse import SplitResult, urlsplit
from uuid import UUID

from pydantic import (
    AwareDatetime,
    ConfigDict,
    Field,
    SecretStr,
    StrictBool,
    StrictInt,
    ValidationError,
    ValidatorFunctionWrapHandler,
    WrapValidator,
    field_validator,
    model_validator,
)

from polyweb.models.cache import validate_cache_endpoint_url
from polyweb.models.cache_admin import MAX_API_KEY_CHARS, MAX_DETAIL_CHARS
from polyweb.models.contracts import ContractModel
from polyweb.models.provider_options import SerperSearchType

DEFAULT_SERPER_INTENT_BASE_URL: Final[str] = "https://openrouter.ai"
DEFAULT_TEST_QUERY: Final[str] = "latest AI research papers on arxiv"
MAX_TEST_QUERY_CHARS: Final[int] = 512

_BAD_ORIGIN_CHAR_RE: Final[re.Pattern[str]] = re.compile(r"[\s?#\\\x00-\x1f\x7f-\x9f\u2028\u2029]")
_SECRET_FIELDS: Final[frozenset[str]] = frozenset({"api_key"})

type NormalizedOrigin = tuple[str, str, int]


def _redacted_error(message: str, *, loc: tuple[str, ...] = ()) -> ValidationError:
    return ValidationError.from_exception_data(
        "serper_intent_admin",
        [
            {
                "type": "value_error",
                "loc": loc,
                "ctx": {"error": ValueError(message)},
                "input": "**********",
            }
        ],
        hide_input=True,
    )


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 0x20 or 0x7F <= ord(ch) <= 0x9F or ch in "\u2028\u2029" for ch in value)


def _validate_secret_api_key(
    value: object, _handler: ValidatorFunctionWrapHandler
) -> SecretStr | None:
    if value is None:
        return None
    if not isinstance(value, SecretStr):
        raise _redacted_error("API key must be a string")
    raw = value.get_secret_value()
    if any(not (0x20 <= ord(ch) < 0x7F) for ch in raw):
        raise _redacted_error("API key must contain only printable ASCII characters")
    cleaned = raw.strip()
    if not cleaned:
        return None
    if len(cleaned) > MAX_API_KEY_CHARS:
        raise _redacted_error(f"API key must be at most {MAX_API_KEY_CHARS} characters")
    if any(ch.isspace() for ch in cleaned):
        raise _redacted_error("API key must not contain internal whitespace")
    return SecretStr(cleaned)


def _wrap_raw_secret_fields(data: object) -> object:
    """Wrap raw ``api_key`` strings in ``SecretStr`` before Pydantic builds error inputs."""
    if not isinstance(data, Mapping):
        return data
    out = dict(data)
    for field in _SECRET_FIELDS:
        if field in out and isinstance(raw := out[field], str):
            out[field] = SecretStr(raw)
    return out


def _validate_optional_model(value: object) -> object:
    if not isinstance(value, str):
        return value
    if _has_control_chars(value):
        raise ValueError("model must not contain control characters")
    cleaned = value.strip()
    if not cleaned:
        raise ValueError("model must not be blank")
    return cleaned


def _validate_optional_base_url(value: object) -> object:
    if not isinstance(value, str):
        return value
    return validate_cache_endpoint_url(value)


def _validate_optional_confidence(value: object) -> object:
    if isinstance(value, bool):
        raise ValueError("min_confidence must be a number, not a boolean")
    return value


def _normalize_origin_host(raw: str) -> str | None:
    host = raw.strip().strip("[]")
    if not host:
        return None
    if not host.isascii():
        try:
            host = host.encode("idna").decode("ascii")
        except UnicodeError:
            return None
    cleaned = host.rstrip(".").lower()
    if not cleaned:
        return None
    try:
        return str(ip_address(cleaned))
    except ValueError:
        return cleaned


def _parse_origin_port(parsed: SplitResult, scheme: str) -> int | None:
    if "@" in parsed.netloc or "%" in parsed.netloc or parsed.netloc.endswith(":"):
        return None
    try:
        port = parsed.port
    except ValueError:
        return None
    if port == 0:
        return None
    if port is not None:
        return port
    return 443 if scheme == "https" else 80


def normalized_intent_origin(url: str | None) -> NormalizedOrigin | None:
    """Return canonical ``(scheme, host, port)`` for a validated HTTP(S) URL, else ``None``."""
    cleaned = url.strip() if url else ""
    if not cleaned or _BAD_ORIGIN_CHAR_RE.search(cleaned):
        return None
    try:
        parsed = urlsplit(cleaned)
    except ValueError:
        return None
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        return None
    port = _parse_origin_port(parsed, scheme)
    host = _normalize_origin_host(parsed.hostname or "")
    return (scheme, host, port) if port is not None and host is not None else None


def canonical_intent_origin_key(url: str | None) -> str | None:
    """Return stable string ``scheme://host:port`` for origin-pinning vault secrets."""
    origin = normalized_intent_origin(url)
    if origin is None:
        return None
    scheme, host, port = origin
    formatted_host = f"[{host}]" if ":" in host else host
    return f"{scheme}://{formatted_host}:{port}"


def effective_serper_intent_base_url(
    project_base_url: str | None, system_base_url: str | None
) -> str:
    """Return the effective SystemOne endpoint URL (project -> system -> OpenRouter default)."""
    return project_base_url or system_base_url or DEFAULT_SERPER_INTENT_BASE_URL


def project_serper_intent_vault_slot(project_id: UUID, vault_revision: int = 0) -> str:
    """Return immutable project vault slot ``intent.project.<project_id>.serper.r<rev>``."""
    if not isinstance(project_id, UUID):
        raise TypeError("project_id must be a UUID")
    if isinstance(vault_revision, bool) or not isinstance(vault_revision, int):
        raise TypeError("vault_revision must be an integer")
    if vault_revision < 0:
        raise ValueError("vault_revision must be >= 0")
    return f"intent.project.{project_id}.serper.r{vault_revision}"


def system_serper_intent_vault_slot(vault_revision: int = 0) -> str:
    """Return immutable system default vault slot ``intent.system.serper.r<rev>``."""
    if isinstance(vault_revision, bool) or not isinstance(vault_revision, int):
        raise TypeError("vault_revision must be an integer")
    if vault_revision < 0:
        raise ValueError("vault_revision must be >= 0")
    return f"intent.system.serper.r{vault_revision}"


type OptionalSecretApiKey = Annotated[SecretStr | None, WrapValidator(_validate_secret_api_key)]


class SerperIntentConfigResponse(ContractModel):
    """Secret-safe view of a project's Serper search-intent routing configuration."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    project_id: UUID
    revision: int = Field(ge=0)
    system_revision: int = Field(ge=0)
    enabled: bool
    base_url: str | None = None
    effective_base_url: str
    model: str
    min_confidence: float = Field(ge=0.0, le=1.0, allow_inf_nan=False)
    timeout_ms: int = Field(ge=100, le=5000)
    enabled_override: bool | None = None
    base_url_override: str | None = None
    model_override: str | None = None
    min_confidence_override: float | None = Field(default=None, ge=0.0, le=1.0, allow_inf_nan=False)
    timeout_ms_override: int | None = Field(default=None, ge=100, le=5000)
    system_enabled: bool = False
    system_base_url: str | None = None
    system_model: str = "typesafe/jev-1.14"
    system_min_confidence: float = Field(default=0.70, ge=0.0, le=1.0, allow_inf_nan=False)
    system_timeout_ms: int = Field(default=800, ge=100, le=5000)
    api_key_configured: bool = False
    system_api_key_configured: bool = False


class SerperIntentConfigNonSecretUpdate(ContractModel):
    """Non-secret project Serper intent-routing update (safe for non-secret MCP tools)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    expected_revision: StrictInt = Field(ge=0)
    enabled: StrictBool | None = None
    base_url: str | None = None
    model: str | None = Field(default=None, min_length=1, max_length=128)
    min_confidence: float | None = Field(default=None, ge=0.0, le=1.0, allow_inf_nan=False)
    timeout_ms: StrictInt | None = Field(default=None, ge=100, le=5000)

    @field_validator("base_url", mode="before")
    @classmethod
    def _check_base_url(cls, value: object) -> object:
        return _validate_optional_base_url(value)

    @field_validator("model", mode="before")
    @classmethod
    def _check_model(cls, value: object) -> object:
        return _validate_optional_model(value)

    @field_validator("min_confidence", mode="before")
    @classmethod
    def _check_confidence(cls, value: object) -> object:
        return _validate_optional_confidence(value)


class SerperIntentConfigUpdate(SerperIntentConfigNonSecretUpdate):
    """Atomic CAS update for project Serper search-intent settings and encrypted vault slot."""

    api_key: OptionalSecretApiKey = None
    clear_api_key: StrictBool = False

    @model_validator(mode="before")
    @classmethod
    def _wrap_secrets(cls, data: object) -> object:
        return _wrap_raw_secret_fields(data)

    @model_validator(mode="after")
    def _check_secret_conflict(self) -> SerperIntentConfigUpdate:
        if self.api_key is not None and self.clear_api_key:
            raise _redacted_error(
                "cannot specify both api_key and clear_api_key=true", loc=("api_key",)
            )
        return self


class SerperIntentSecretUpdate(ContractModel):
    """Secret-only CAS update for setting or clearing a project's Serper intent API key."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    expected_revision: StrictInt = Field(ge=0)
    api_key: OptionalSecretApiKey = None
    clear_api_key: StrictBool = False

    @model_validator(mode="before")
    @classmethod
    def _wrap_secrets(cls, data: object) -> object:
        return _wrap_raw_secret_fields(data)

    @model_validator(mode="after")
    def _check_secret_action(self) -> SerperIntentSecretUpdate:
        if self.api_key is not None and self.clear_api_key:
            raise _redacted_error(
                "cannot specify both api_key and clear_api_key=true", loc=("api_key",)
            )
        if self.api_key is None and not self.clear_api_key:
            raise _redacted_error("must specify either api_key or clear_api_key=true")
        return self


class SerperIntentTestRequest(ContractModel):
    """Ephemeral SSRF-safe live probe request for a project's Serper intent classifier."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    base_url: str | None = None
    model: str | None = Field(default=None, min_length=1, max_length=128)
    min_confidence: float | None = Field(default=None, ge=0.0, le=1.0, allow_inf_nan=False)
    timeout_ms: StrictInt | None = Field(default=None, ge=100, le=5000)
    query: str = Field(default=DEFAULT_TEST_QUERY, min_length=1, max_length=MAX_TEST_QUERY_CHARS)
    api_key: OptionalSecretApiKey = None

    @model_validator(mode="before")
    @classmethod
    def _wrap_secrets(cls, data: object) -> object:
        return _wrap_raw_secret_fields(data)

    @field_validator("base_url", mode="before")
    @classmethod
    def _check_base_url(cls, value: object) -> object:
        return _validate_optional_base_url(value)

    @field_validator("model", mode="before")
    @classmethod
    def _check_model(cls, value: object) -> object:
        return _validate_optional_model(value)

    @field_validator("min_confidence", mode="before")
    @classmethod
    def _check_confidence(cls, value: object) -> object:
        return _validate_optional_confidence(value)

    @field_validator("query", mode="before")
    @classmethod
    def _check_query(cls, value: object) -> object:
        if not isinstance(value, str):
            return value
        if _has_control_chars(value):
            raise ValueError("query must not contain control characters")
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("query must not be blank")
        return cleaned


class SerperIntentTestResponse(ContractModel):
    """Sanitized live probe outcome for a project's Serper intent classifier."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    ok: bool
    latency_ms: float = Field(ge=0.0, allow_inf_nan=False)
    detail: str = Field(max_length=MAX_DETAIL_CHARS)
    selected_search_type: SerperSearchType | None = None
    confidence: float | None = Field(default=None, ge=0.0, le=1.0, allow_inf_nan=False)
    model: str | None = Field(default=None, max_length=256)
    tested_at: AwareDatetime


__all__ = [
    "DEFAULT_SERPER_INTENT_BASE_URL",
    "DEFAULT_TEST_QUERY",
    "MAX_TEST_QUERY_CHARS",
    "NormalizedOrigin",
    "OptionalSecretApiKey",
    "SerperIntentConfigNonSecretUpdate",
    "SerperIntentConfigResponse",
    "SerperIntentConfigUpdate",
    "SerperIntentSecretUpdate",
    "SerperIntentTestRequest",
    "SerperIntentTestResponse",
    "canonical_intent_origin_key",
    "effective_serper_intent_base_url",
    "normalized_intent_origin",
    "project_serper_intent_vault_slot",
    "system_serper_intent_vault_slot",
]
