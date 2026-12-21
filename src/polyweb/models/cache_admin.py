"""Pure Pydantic wire contracts for cache admin config, probes, classification, and entries."""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from enum import StrEnum
from typing import Annotated, Final, Literal
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    BeforeValidator,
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

from polyweb.models.cache import (
    CacheBackendKind,
    CacheEntrySummary,
    CacheVolatilityTier,
    ClassifierBackendKind,
    EmbeddingBackendKind,
    RerankBackendKind,
    validate_cache_endpoint_url,
    validate_model_endpoint_url,
)
from polyweb.models.projects import ProjectCacheModelOverrides
from polyweb.models.settings import SystemCacheDefaults

MAX_API_KEY_CHARS: Final[int] = 4_096
MAX_CLASSIFY_QUERY_CHARS: Final[int] = 8_192
MAX_DETAIL_CHARS: Final[int] = 2_048
MAX_MODEL_ID_CHARS: Final[int] = 256
MAX_URL_PREFIX_CHARS: Final[int] = 2_048

_CTRL_RE: Final[re.Pattern[str]] = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]+")
_COLLECTION_NAME_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
_SECRET_SLOTS: Final[tuple[str, ...]] = ("qdrant", "embedding", "rerank", "classifier")
_SECRET_FIELDS: Final[frozenset[str]] = frozenset(f"{slot}_api_key" for slot in _SECRET_SLOTS)


def redacted_error(
    message: str,
    *,
    loc: tuple[str, ...] = (),
    input_value: object = "**********",
    title: str = "cache_admin",
) -> ValidationError:
    return ValidationError.from_exception_data(
        title,
        [
            {
                "type": "value_error",
                "loc": loc,
                "ctx": {"error": ValueError(message)},
                "input": input_value,
            }
        ],
        hide_input=True,
    )


def has_control_chars(value: str, *, allow_multiline: bool = False) -> bool:
    allowed = "\t\n" if allow_multiline else ""
    return any(
        ch not in allowed and (ord(ch) < 0x20 or 0x7F <= ord(ch) <= 0x9F or ch in "\u2028\u2029")
        for ch in value
    )


def strip_control_chars(value: str) -> str:
    """Replace control characters with spaces for safe downstream text normalization."""

    return _CTRL_RE.sub(" ", value)


_has_control_chars = has_control_chars


def _validate_clean_text(value: str, *, allow_multiline: bool = False) -> str:
    if _has_control_chars(value, allow_multiline=allow_multiline):
        raise ValueError("text field must not contain control characters")
    cleaned = value.strip()
    if not cleaned:
        raise ValueError("text field must not be blank")
    return cleaned


def _validate_query_text(value: str) -> str:
    return _validate_clean_text(value, allow_multiline=True)


def _validate_optional_model_id(value: str | None) -> str | None:
    if value is None:
        return None
    if _has_control_chars(value):
        raise ValueError("text field must not contain control characters")
    return value.strip() or None


def _validate_secret_api_key(
    value: object, _handler: ValidatorFunctionWrapHandler
) -> SecretStr | None:
    if value is None:
        return None
    if not isinstance(value, SecretStr):
        raise redacted_error("API key must be a string")
    raw = value.get_secret_value()
    if any(not (0x20 <= ord(ch) < 0x7F) for ch in raw):
        raise redacted_error("API key must contain only printable ASCII characters")
    cleaned = raw.strip()
    if not cleaned:
        return None
    if len(cleaned) > MAX_API_KEY_CHARS:
        raise redacted_error(f"API key must be at most {MAX_API_KEY_CHARS} characters")
    if any(ch.isspace() for ch in cleaned):
        raise redacted_error("API key must not contain internal whitespace")
    return SecretStr(cleaned)


def _validate_qdrant_collection(value: str) -> str:
    cleaned = value.strip(" ")
    if not _COLLECTION_NAME_RE.fullmatch(cleaned) or ".." in cleaned:
        raise ValueError(
            "qdrant_collection must match ^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$ without '..'"
        )
    return cleaned


def _validate_url_prefix(value: str) -> str:
    cleaned = _validate_clean_text(value)
    if any(ch.isspace() for ch in cleaned) or "#" in cleaned:
        raise ValueError("url_prefix must not contain whitespace or fragments")
    parsed = urlsplit(cleaned)
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("url_prefix must have a valid port") from exc
    if (
        parsed.scheme.lower() not in ("http", "https")
        or not parsed.hostname
        or port == 0
        or parsed.netloc.endswith(":")
        or "@" in parsed.netloc
    ):
        raise ValueError("url_prefix must be an http or https URL prefix")
    return cleaned


def _coerce_finite_float(value: object) -> object:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("value must be a finite int or float")
    try:
        num = float(value)
    except OverflowError as exc:
        raise ValueError("value overflows float") from exc
    if not math.isfinite(num):
        raise ValueError("value must be finite")
    return 0.0 if num == 0.0 else num


type ApiKeySecret = Annotated[SecretStr | None, WrapValidator(_validate_secret_api_key)]
type EndpointUrl = Annotated[str | None, AfterValidator(validate_cache_endpoint_url)]
type ModelEndpointUrl = Annotated[str | None, AfterValidator(validate_model_endpoint_url)]
type _QdrantCollection = Annotated[str, AfterValidator(_validate_qdrant_collection)]
type _UrlPrefix = Annotated[
    str, Field(min_length=1, max_length=MAX_URL_PREFIX_CHARS), AfterValidator(_validate_url_prefix)
]
type ShortText = Annotated[
    str, Field(min_length=1, max_length=128), AfterValidator(_validate_clean_text)
]
type _ShortText = ShortText
type ModelId = Annotated[
    str, Field(min_length=1, max_length=MAX_MODEL_ID_CHARS), AfterValidator(_validate_clean_text)
]
type _ModelId = ModelId
type OptionalModelId = Annotated[
    Annotated[str, Field(max_length=MAX_MODEL_ID_CHARS)] | None,
    AfterValidator(_validate_optional_model_id),
]
type _DetailText = Annotated[
    str, Field(min_length=1, max_length=MAX_DETAIL_CHARS), AfterValidator(_validate_clean_text)
]
type QueryText = Annotated[
    str,
    Field(min_length=1, max_length=MAX_CLASSIFY_QUERY_CHARS),
    AfterValidator(_validate_query_text),
]
type _QueryText = QueryText
type NonNegFloat = Annotated[float, BeforeValidator(_coerce_finite_float), Field(ge=0.0)]
type _NonNegFloat = NonNegFloat
type UnitFloat = Annotated[float, BeforeValidator(_coerce_finite_float), Field(ge=0.0, le=1.0)]
type _UnitFloat = UnitFloat


class AdminBaseModel(BaseModel):
    """Shared frozen Pydantic base for cache admin wire contracts."""

    model_config = ConfigDict(
        frozen=True,
        extra="forbid",
        allow_inf_nan=False,
        hide_input_in_errors=True,
    )


def mask_secret_value(value: object) -> object:
    if value is None or isinstance(value, SecretStr):
        return value
    return SecretStr(value) if isinstance(value, str) else "**********"


class _SecretApiKeysMixin(AdminBaseModel):
    """Shared validated vault API key inputs (never echoed in errors or repr)."""

    qdrant_api_key: ApiKeySecret = None
    embedding_api_key: ApiKeySecret = None
    rerank_api_key: ApiKeySecret = None
    classifier_api_key: ApiKeySecret = None

    @model_validator(mode="before")
    @classmethod
    def _mask_secret_inputs(cls, data: object) -> object:
        if not isinstance(data, Mapping):
            raise redacted_error("input must be a valid dictionary")
        return {
            key: mask_secret_value(val) if key in _SECRET_FIELDS else val
            for key, val in data.items()
        }


class CacheTestTarget(StrEnum):
    """Subsystem validated by ``POST /api/v1/system/cache/test-connection``."""

    EMBEDDING = "embedding"
    RERANK = "rerank"
    VECTOR_STORE = "vector_store"
    CLASSIFIER = "classifier"


class CachePurgeTier(StrEnum):
    """Cache tier filter accepted by scoped cache invalidation and purge endpoints."""

    SEARCH = "search"
    EXACT = "exact"
    SEMANTIC = "semantic"
    FETCH = "fetch"
    URL = "url"


class CacheSecretSlotsStatus(AdminBaseModel):
    """Presence flags for encrypted vault API keys (never returns raw secrets)."""

    qdrant_configured: StrictBool = False
    embedding_configured: StrictBool = False
    rerank_configured: StrictBool = False
    classifier_configured: StrictBool = False


class CacheSystemConfigResponse(AdminBaseModel):
    """Current system cache infrastructure configuration and vault slot state."""

    revision: StrictInt = Field(ge=0)
    config: SystemCacheDefaults
    embedding_fingerprint: _ShortText | None = None
    effective_qdrant_collection: _QdrantCollection | None = None
    secrets: CacheSecretSlotsStatus = Field(default_factory=CacheSecretSlotsStatus)
    namespace_reset_notice: StrictBool = False
    allow_private_endpoints: StrictBool = False


class CacheSystemConfigUpdate(_SecretApiKeysMixin):
    """Atomic update to system cache infrastructure settings and optional vault API keys."""

    expected_revision: StrictInt = Field(ge=0)
    config: SystemCacheDefaults
    clear_qdrant_api_key: StrictBool = False
    clear_embedding_api_key: StrictBool = False
    clear_rerank_api_key: StrictBool = False
    clear_classifier_api_key: StrictBool = False

    @field_validator("config")
    @classmethod
    def _validate_config_collection(cls, value: SystemCacheDefaults) -> SystemCacheDefaults:
        _validate_qdrant_collection(value.qdrant_collection)
        return value

    @model_validator(mode="after")
    def _validate_update(self) -> CacheSystemConfigUpdate:
        for slot in _SECRET_SLOTS:
            if (
                getattr(self, f"clear_{slot}_api_key")
                and getattr(self, f"{slot}_api_key") is not None
            ):
                raise redacted_error(
                    f"cannot both set and clear {slot}_api_key",
                    loc=(f"clear_{slot}_api_key",),
                    input_value=True,
                )
        return self


class CacheConnectionTestRequest(_SecretApiKeysMixin):
    """Probe request to validate live embedding, rerank, vector DB, or classifier connectivity."""

    target: CacheTestTarget
    backend: CacheBackendKind | None = None
    qdrant_url: EndpointUrl = None
    qdrant_collection: _QdrantCollection | None = None
    embedding_backend: EmbeddingBackendKind | None = None
    embedding_base_url: EndpointUrl = None
    embedding_model: OptionalModelId = None
    embedding_dimensions: StrictInt | None = Field(default=None, ge=64, le=4096)
    rerank_backend: RerankBackendKind | None = None
    rerank_base_url: EndpointUrl = None
    rerank_model: OptionalModelId = None
    classifier_backend: ClassifierBackendKind | None = None
    classifier_base_url: EndpointUrl = None
    classifier_model: OptionalModelId = None


class CacheConnectionTestResponse(AdminBaseModel):
    """Result of probing a cache backend, embedding server, reranker, or classifier."""

    target: CacheTestTarget
    ok: StrictBool
    latency_ms: _NonNegFloat
    detail: _DetailText
    detected_dimensions: StrictInt | None = Field(default=None, ge=1)
    configured_dimensions: StrictInt | None = Field(default=None, ge=1)
    dimension_mismatch: StrictBool = False
    tested_at: AwareDatetime


class CacheClassifyRequest(AdminBaseModel):
    """Input to the configured heuristic or external HTTP volatility classifier."""

    query: _QueryText
    backend: ClassifierBackendKind | None = None
    operation: Literal["search", "fetch"] = "search"


class CacheClassifyResponse(AdminBaseModel):
    """Volatility and cacheability decision returned by the interactive classifier endpoint."""

    category: CacheVolatilityTier
    sub_category: _ShortText | None = None
    recommended_ttl_seconds: StrictInt = Field(ge=0)
    confidence: _UnitFloat
    source: ClassifierBackendKind
    reason: _DetailText
    cacheable: StrictBool
    inference_ms: _NonNegFloat | None = None
    cacheable_score: _UnitFloat | None = None
    model: _ModelId | None = None

    @model_validator(mode="after")
    def _validate_volatility_invariants(self) -> CacheClassifyResponse:
        if self.category is CacheVolatilityTier.REALTIME and (
            self.recommended_ttl_seconds != 0 or self.cacheable
        ):
            raise ValueError(
                "realtime classification must have recommended_ttl_seconds=0 and cacheable=False"
            )
        if self.cacheable != (self.recommended_ttl_seconds > 0):
            raise ValueError("cacheable must be True if and only if recommended_ttl_seconds > 0")
        return self


class CacheEntryListResponse(AdminBaseModel):
    """Paginated list of cached entries for inspection and pinning."""

    items: list[CacheEntrySummary] = Field(default_factory=list)
    total: StrictInt = Field(default=0, ge=0)

    @model_validator(mode="after")
    def _validate_total(self) -> CacheEntryListResponse:
        if self.total < len(self.items):
            raise ValueError("total must be >= len(items)")
        return self


class CachePinRequest(AdminBaseModel):
    """Pin or unpin one cached entry to protect it from capacity eviction."""

    pinned: StrictBool


class CacheInvalidateRequest(AdminBaseModel):
    """Filter payload for scoped cache invalidation and purge operations."""

    category: CacheVolatilityTier | None = None
    tier: CachePurgeTier | None = None
    url_prefix: _UrlPrefix | None = None
    include_pinned: StrictBool = False
    expired_only: StrictBool = False


class CacheInvalidateResponse(AdminBaseModel):
    """Outcome of a scoped cache invalidation or filtered purge operation."""

    exact_removed: StrictInt = Field(default=0, ge=0)
    document_removed: StrictInt = Field(default=0, ge=0)
    vector_removed: StrictInt = Field(default=0, ge=0)
    freed_bytes: StrictInt = Field(default=0, ge=0)
    ran_at: AwareDatetime


class _ProjectSecretKeys(AdminBaseModel):
    rerank_api_key: ApiKeySecret = None
    classifier_api_key: ApiKeySecret = None
    _mask = model_validator(mode="before")(_SecretApiKeysMixin._mask_secret_inputs.__func__)


class ProjectCacheModelsSecretsStatus(AdminBaseModel):
    rerank_configured: StrictBool = False
    classifier_configured: StrictBool = False


class ProjectCacheModelsSystemSummary(AdminBaseModel):
    rerank_backend: RerankBackendKind = RerankBackendKind.NONE
    rerank_base_url: EndpointUrl = None
    rerank_model: OptionalModelId = None
    classifier_backend: ClassifierBackendKind = ClassifierBackendKind.HEURISTIC
    classifier_base_url: EndpointUrl = None
    classifier_model: OptionalModelId = None


class ProjectCacheModelsResponse(AdminBaseModel):
    project_id: UUID
    revision: StrictInt = Field(ge=0)
    config: ProjectCacheModelOverrides = ProjectCacheModelOverrides()
    system_defaults: ProjectCacheModelsSystemSummary = ProjectCacheModelsSystemSummary()
    secrets: ProjectCacheModelsSecretsStatus = ProjectCacheModelsSecretsStatus()


class ProjectCacheModelsUpdate(_ProjectSecretKeys):
    expected_revision: StrictInt = Field(ge=0)
    config: ProjectCacheModelOverrides
    clear_rerank_api_key: StrictBool = False
    clear_classifier_api_key: StrictBool = False

    @model_validator(mode="after")
    def _validate_update(self) -> ProjectCacheModelsUpdate:
        for s in ("rerank", "classifier"):
            if getattr(self, f"clear_{s}_api_key") and getattr(self, f"{s}_api_key") is not None:
                msg = f"cannot both set and clear {s}_api_key"
                raise redacted_error(msg, loc=(f"clear_{s}_api_key",), input_value=True)
        return self


class ProjectCacheModelProbeRequest(_ProjectSecretKeys, ProjectCacheModelOverrides):
    model_config = AdminBaseModel.model_config
    target: Literal["rerank", "classifier"]


__all__ = [
    "MAX_API_KEY_CHARS",
    "MAX_CLASSIFY_QUERY_CHARS",
    "MAX_DETAIL_CHARS",
    "MAX_MODEL_ID_CHARS",
    "MAX_URL_PREFIX_CHARS",
    "AdminBaseModel",
    "ApiKeySecret",
    "CacheClassifyRequest",
    "CacheClassifyResponse",
    "CacheConnectionTestRequest",
    "CacheConnectionTestResponse",
    "CacheEntryListResponse",
    "CacheInvalidateRequest",
    "CacheInvalidateResponse",
    "CachePinRequest",
    "CachePurgeTier",
    "CacheSecretSlotsStatus",
    "CacheSystemConfigResponse",
    "CacheSystemConfigUpdate",
    "CacheTestTarget",
    "EndpointUrl",
    "ModelEndpointUrl",
    "ModelId",
    "NonNegFloat",
    "OptionalModelId",
    "ProjectCacheModelProbeRequest",
    "ProjectCacheModelsResponse",
    "ProjectCacheModelsSecretsStatus",
    "ProjectCacheModelsSystemSummary",
    "ProjectCacheModelsUpdate",
    "QueryText",
    "ShortText",
    "UnitFloat",
    "has_control_chars",
    "mask_secret_value",
    "redacted_error",
    "strip_control_chars",
]
