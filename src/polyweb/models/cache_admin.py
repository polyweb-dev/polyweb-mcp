"""Typed request/response models for cache admin config, connection tests, and entries."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator

from polyweb.models.cache import (
    CacheBackendKind,
    CacheEntrySummary,
    ClassifierBackendKind,
    EmbeddingBackendKind,
    RerankBackendKind,
    validate_cache_endpoint_url,
)
from polyweb.models.settings import SystemCacheDefaults


class _AdminBaseModel(BaseModel):
    """Shared frozen Pydantic base for cache admin wire contracts."""

    model_config = ConfigDict(frozen=True, extra="forbid")


class CacheTestTarget(StrEnum):
    """Subsystem validated by ``POST /api/v1/system/cache/test-connection``."""

    EMBEDDING = "embedding"
    RERANK = "rerank"
    VECTOR_STORE = "vector_store"
    CLASSIFIER = "classifier"


class CacheSecretSlotsStatus(_AdminBaseModel):
    """Presence flags for encrypted vault API keys (never returns raw secrets)."""

    qdrant_configured: bool = False
    embedding_configured: bool = False
    rerank_configured: bool = False
    classifier_configured: bool = False


class CacheSystemConfigResponse(_AdminBaseModel):
    """Current system cache infrastructure configuration and vault slot state."""

    revision: int = Field(ge=0)
    config: SystemCacheDefaults
    embedding_fingerprint: str | None = None
    secrets: CacheSecretSlotsStatus = Field(default_factory=CacheSecretSlotsStatus)
    namespace_reset_notice: bool = False


class CacheSystemConfigUpdate(_AdminBaseModel):
    """Atomic update to system cache infrastructure settings and optional vault API keys."""

    expected_revision: int = Field(ge=0)
    config: SystemCacheDefaults
    qdrant_api_key: SecretStr | None = None
    clear_qdrant_api_key: bool = False
    embedding_api_key: SecretStr | None = None
    clear_embedding_api_key: bool = False
    rerank_api_key: SecretStr | None = None
    clear_rerank_api_key: bool = False
    classifier_api_key: SecretStr | None = None
    clear_classifier_api_key: bool = False


class CacheConnectionTestRequest(_AdminBaseModel):
    """Probe request to validate live embedding, rerank, vector DB, or classifier connectivity."""

    target: CacheTestTarget
    backend: CacheBackendKind | None = None
    qdrant_url: str | None = None
    qdrant_collection: str | None = Field(
        default=None,
        min_length=1,
        max_length=128,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$",
    )
    qdrant_api_key: SecretStr | None = None
    embedding_backend: EmbeddingBackendKind | None = None
    embedding_base_url: str | None = None
    embedding_model: str | None = None
    embedding_dimensions: int | None = Field(default=None, ge=64, le=4096)
    embedding_api_key: SecretStr | None = None
    rerank_backend: RerankBackendKind | None = None
    rerank_base_url: str | None = None
    rerank_model: str | None = None
    rerank_api_key: SecretStr | None = None
    classifier_backend: ClassifierBackendKind | None = None
    classifier_base_url: str | None = None
    classifier_model: str | None = None
    classifier_api_key: SecretStr | None = None

    @field_validator(
        "qdrant_url",
        "embedding_base_url",
        "rerank_base_url",
        "classifier_base_url",
        mode="after",
    )
    @classmethod
    def _validate_endpoint_urls(cls, value: str | None) -> str | None:
        return validate_cache_endpoint_url(value)


class CacheConnectionTestResult(_AdminBaseModel):
    """Result of probing a cache backend, embedding server, reranker, or classifier."""

    target: CacheTestTarget
    ok: bool
    latency_ms: float = Field(ge=0.0)
    detail: str
    detected_dimensions: int | None = Field(default=None, ge=1)
    configured_dimensions: int | None = Field(default=None, ge=1)
    dimension_mismatch: bool = False
    tested_at: datetime


class SystemOneClassifyRequest(_AdminBaseModel):
    """Input to the built-in SystemOne mock or configured volatility classifier."""

    query: str = Field(min_length=1, max_length=2000)
    backend: ClassifierBackendKind | None = None


class CacheEntriesResponse(_AdminBaseModel):
    """List of active cached entries for inspection and pinning in the UI."""

    items: list[CacheEntrySummary] = Field(default_factory=list)
    total: int = Field(default=0, ge=0)


class CacheEntryPinUpdate(_AdminBaseModel):
    """Pin or unpin one cached entry to protect it from capacity eviction."""

    pinned: bool


__all__ = [
    "CacheConnectionTestRequest",
    "CacheConnectionTestResult",
    "CacheEntriesResponse",
    "CacheEntryPinUpdate",
    "CacheSecretSlotsStatus",
    "CacheSystemConfigResponse",
    "CacheSystemConfigUpdate",
    "CacheTestTarget",
    "SystemOneClassifyRequest",
]
