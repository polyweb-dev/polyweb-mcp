"""Pure client contracts shared by Polyweb CLIs, Admin MCP, and HTTP clients."""

from enum import StrEnum
from typing import Final, Literal
from uuid import UUID

from pydantic import AwareDatetime, ConfigDict, Field, SecretStr

from polyweb.models.contracts import ContractModel
from polyweb.models.projects import SystemAccessRead
from polyweb.models.users import UserAccount

PROFILE_NAME_PATTERN: Final[str] = r"^[a-z0-9][a-z0-9._-]{0,63}$"
AuthSource = Literal["env_token", "env_api_key", "profile_session", "profile_api_key", "none"]


class _Frozen(ContractModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class ClientErrorCode(StrEnum):
    UNAUTHENTICATED = "unauthenticated"
    FORBIDDEN = "forbidden"
    NOT_FOUND = "not_found"
    CONFLICT = "conflict"
    VALIDATION_ERROR = "validation_error"
    PAYMENT_REQUIRED = "payment_required"
    RATE_LIMITED = "rate_limited"
    UPSTREAM_UNAVAILABLE = "upstream_unavailable"
    SERVICE_UNAVAILABLE = "service_unavailable"
    TRANSPORT_ERROR = "transport_error"
    INVALID_RESPONSE = "invalid_response"
    CONFIRMATION_REQUIRED = "confirmation_required"
    POLICY_DENIED = "policy_denied"
    SERVER_ERROR = "server_error"


class ClientErrorPayload(_Frozen):
    code: ClientErrorCode
    detail: str
    status_code: int | None = None
    provider: str | None = None
    server_code: str | None = None
    retryable: bool = False
    retry_after_s: int | None = None
    trace_id: str | None = None


class TokenPair(_Frozen):
    access_token: SecretStr = Field(min_length=1, repr=False)
    refresh_token: SecretStr = Field(min_length=1, repr=False)
    token_type: Literal["bearer"] = "bearer"
    expires_in: int = Field(gt=0)
    refresh_expires_in: int = Field(gt=0)


class ProfileConfig(_Frozen):
    name: str = Field(pattern=PROFILE_NAME_PATTERN)
    api_url: str = Field(min_length=1)
    default_project_id: UUID | None = None
    allow_insecure_http: bool = False


class StoredSession(_Frozen):
    access_token: SecretStr | None = Field(default=None, min_length=1, repr=False)
    refresh_token: SecretStr | None = Field(default=None, min_length=1, repr=False)
    access_expires_at: AwareDatetime | None = None
    refresh_expires_at: AwareDatetime | None = None
    api_key: SecretStr | None = Field(default=None, min_length=1, repr=False)
    user_email: str | None = None
    updated_at: AwareDatetime | None = None


class AuthStatusSummary(_Frozen):
    profile: str
    api_url: str
    authenticated: bool
    auth_source: AuthSource
    has_refresh_token: bool
    has_api_key: bool
    user: UserAccount | None = None
    system_access: SystemAccessRead | None = None
