"""Wire contracts for vault keys and their project pools."""

import unicodedata
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    field_serializer,
    field_validator,
)

from polyweb.models.credentials import CredentialCreate
from polyweb.models.provider_limits import MAX_RATE_WINDOW_SECONDS

BudgetPeriod = Literal["day", "week", "month"]
ContentionMode = Literal["equal", "ratio"]


class VaultModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class PoolRate(VaultModel):
    limit: int | None = Field(default=None, ge=0)
    window_seconds: int = Field(default=60, gt=0)


class OperationRate(VaultModel):
    rate_limit: int | None = Field(ge=0)
    rate_window_seconds: int = Field(gt=0)


OperationLimit = int | None | OperationRate


def _bound_pool_rate(v: PoolRate) -> PoolRate:
    if v.window_seconds > MAX_RATE_WINDOW_SECONDS:
        raise ValueError(f"window_seconds must be <= {MAX_RATE_WINDOW_SECONDS}")
    return v


def _bound_op_limits(v: dict[str, OperationLimit]) -> dict[str, OperationLimit]:
    for item in v.values():
        if isinstance(item, OperationRate) and item.rate_window_seconds > MAX_RATE_WINDOW_SECONDS:
            raise ValueError(f"rate_window_seconds must be <= {MAX_RATE_WINDOW_SECONDS}")
    return v


_WritePoolRate = Annotated[PoolRate, AfterValidator(_bound_pool_rate)]
_WriteOpLimits = Annotated[dict[str, OperationLimit], AfterValidator(_bound_op_limits)]


class PoolBudget(VaultModel):
    limit: Decimal = Field(
        ge=0,
        le=Decimal("9223372036854.775807"),
        decimal_places=6,
        allow_inf_nan=False,
    )
    period: BudgetPeriod = "month"

    @field_serializer("limit", when_used="json")
    def serialize_limit(self, value: Decimal) -> float:
        return float(value)


class VaultKeyCreate(CredentialCreate):
    capacity: _WritePoolRate | None = None
    overcommit: bool = True
    contention_mode: ContentionMode = "equal"


class VaultKeyUpdate(VaultModel):
    label: str | None = Field(default=None, min_length=1, max_length=100)
    capacity: _WritePoolRate | None = None
    overcommit: bool | None = None
    contention_mode: ContentionMode | None = None


class VaultKeyRead(VaultModel):
    id: UUID
    provider_type: str
    label: str
    auth_mode: str
    status: str
    generation: int
    created_at: str
    capacity: PoolRate | None
    overcommit: bool
    contention_mode: ContentionMode
    pool_count: int


class KeyPoolCreate(VaultModel):
    label: str = Field(min_length=1, max_length=100)
    project_id: UUID | None = None
    rate: _WritePoolRate = Field(default_factory=PoolRate)
    budget: PoolBudget | None = None
    operations: frozenset[str] | None = None
    operation_limits: _WriteOpLimits | None = None


class KeyPoolUpdate(VaultModel):
    label: str | None = Field(default=None, min_length=1, max_length=100)
    rate: _WritePoolRate | None = None
    budget: PoolBudget | None = None
    operations: frozenset[str] | None = None
    operation_limits: _WriteOpLimits | None = None


class KeyPoolRead(VaultModel):
    id: UUID
    credential_id: UUID
    project_id: UUID | None
    provider_type: str
    label: str
    rate: PoolRate
    budget: PoolBudget | None
    budget_used_usd: Decimal
    operations: frozenset[str]
    operation_limits: dict[str, OperationLimit] | None

    @field_serializer("budget_used_usd", when_used="json")
    def serialize_used(self, value: Decimal) -> float:
        return float(value)


class PoolAssignment(VaultModel):
    project_id: UUID
    label: str | None = Field(default=None, min_length=1, max_length=100)


class VaultProject(VaultModel):
    id: UUID
    name: str
    available_providers: list[str]


class VaultKeyDetails(VaultKeyRead):
    rotated_at: str | None = None
    health: str | None = None
    team_pool_id: UUID | None = None
    team_pool_label: str | None = None


_RESERVED_TEAM_POOL_PREFIX = "vault-key:"


def _validate_team_text(value: str, field_name: str, *, max_length: int) -> str:
    if any(unicodedata.category(character).startswith("C") for character in value):
        raise ValueError(f"{field_name} must not contain control characters")
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"{field_name} must not be blank")
    if len(cleaned) > max_length:
        raise ValueError(f"{field_name} must be at most {max_length} characters")
    return cleaned


class VaultTeamCreate(VaultModel):
    provider_type: Literal["scrapecreators"] = "scrapecreators"
    label: str = Field(min_length=1, max_length=100)
    pool_key: str | None = Field(default=None, min_length=1, max_length=160)

    @field_validator("label")
    @classmethod
    def _validate_label(cls, value: str) -> str:
        return _validate_team_text(value, "label", max_length=100)

    @field_validator("pool_key")
    @classmethod
    def _validate_pool_key(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = _validate_team_text(value, "pool_key", max_length=160)
        if cleaned.startswith(_RESERVED_TEAM_POOL_PREFIX):
            raise ValueError("pool_key uses a reserved prefix")
        return cleaned


class VaultTeamLink(VaultModel):
    team_pool_id: UUID


class VaultTeamRead(VaultModel):
    id: UUID
    provider_type: str
    pool_key: str
    label: str
    credential_ids: list[UUID] = Field(default_factory=list)


class DeletedVaultPool(VaultModel):
    id: UUID
    project_id: UUID | None


class VaultKeyDeleteResult(VaultModel):
    deleted_pools: list[DeletedVaultPool]


class PoolOwner(BaseModel):
    user_id: UUID
    username: str | None = None
    first_name: str | None = None
    last_name: str | None = None


class ProjectPoolRead(BaseModel):
    pool_id: UUID
    label: str
    provider_type: str
    key_label: str
    owner: PoolOwner
    rate: PoolRate
    budget: PoolBudget | None
    budget_used: Decimal
    operations: frozenset[str]
    operation_limits: dict[str, OperationLimit] | None
    overcommit: bool

    @field_serializer("budget_used", when_used="json")
    def serialize_used(self, value: Decimal) -> float:
        return float(value)
