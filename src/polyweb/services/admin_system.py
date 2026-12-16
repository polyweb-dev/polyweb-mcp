"""Typed admin client for providers, limits, settings, observability, retention, and updates."""

from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from typing import Any, Final
from urllib.parse import quote
from uuid import UUID

from polyweb.configuration.provider_config import ProviderConfigUpdate
from polyweb.models import cache_admin as ca
from polyweb.models.contracts import (
    CircuitBreakerStatusResponse,
    ManualQuotaResponse,
    ManualQuotaUpdate,
    ProviderPriceRead,
    ProviderStatusResponse,
    ProviderTestResponse,
    RoutingConfigResponse,
    RoutingConfigUpdate,
)
from polyweb.models.observability import (
    TraceDetail,
    TraceListResponse,
    TraceOperation,
    TraceOutcome,
)
from polyweb.models.projects import SettingsResolution
from polyweb.models.provider_limits import (
    DEFAULT_HISTORY_PAGE_SIZE,
    MAX_HISTORY_PAGE_SIZE,
    AuthMode,
    LimitOperation,
    LimitRecordUpdate,
    SyncResult,
)
from polyweb.models.quota_api import (
    USDBudgetPayload,
    USDHistoryPage,
    USDProviderLimits,
    USDVaultKeyUsage,
)
from polyweb.models.release import (
    SEMVER_PATTERN,
    BuildInfo,
    PublishedChannel,
    StartUpdateRequest,
    StartUpdateResponse,
    SystemUpdatePlanResponse,
)
from polyweb.models.retention import RetentionRunRead, RetentionRunRequest
from polyweb.models.settings import (
    ProjectSettingsUpdate,
    SettingsCopyPreview,
    SettingsCopyRequest,
    SettingsCopyResult,
    SystemSettingsDocument,
    SystemSettingsUpdate,
)
from polyweb.persistence.storage import MAX_TRACE_LIMIT, MIN_TRACE_LIMIT
from polyweb.services.admin_client import (
    AdminResource,
    parse_model,
    slug_segment,
    trace_id_segment,
    uuid_segment,
)
from polyweb.services.api_client import PolywebClientError
from polyweb.services.monitoring import (
    DEFAULT_RECENT_LIMIT,
    MAX_RECENT_LIMIT,
    DashboardResponse,
    ProjectUsageResponse,
    StatsResponse,
)
from polyweb.services.observability import DEFAULT_TRACE_LIMIT

_PUBLISHED_CHANNELS: Final[frozenset[str]] = frozenset({"stable", "beta", "nightly"})
_CTRL_RE: Final[re.Pattern[str]] = re.compile(r"[\x00-\x1f\x7f\x85\u2028\u2029]")
_CACHE_SLOTS: Final[tuple[str, ...]] = ("qdrant", "embedding", "rerank", "classifier")
_PCT_HEX_RE: Final[re.Pattern[str]] = re.compile(r"%[0-9A-F]{2}")
_ERROR_TEXT_FIELDS: Final[tuple[str, ...]] = ("detail", "provider", "server_code", "trace_id")


def _cache_secret_pattern(
    body: ca.CacheSystemConfigUpdate
    | ca.CacheConnectionTestRequest
    | ca.ProjectCacheModelsUpdate
    | ca.ProjectCacheModelProbeRequest,
) -> re.Pattern[str] | None:
    patterns: dict[str, int] = {}
    for slot in _CACHE_SLOTS:
        sec = getattr(body, f"{slot}_api_key", None)
        if sec is None or not (raw := sec.get_secret_value().strip()):
            continue
        patterns[re.escape(raw)] = len(raw)
        for safe in ("", "/"):
            if (quoted := quote(raw, safe=safe)) != raw:
                encoded = _PCT_HEX_RE.sub(lambda m: f"(?i:{m.group(0)})", re.escape(quoted))
                patterns[encoded] = len(quoted)
    if not patterns:
        return None
    return re.compile("|".join(sorted(patterns, key=lambda p: (patterns[p], p), reverse=True)))


def _scrub_cache_error(
    exc: PolywebClientError,
    body: ca.CacheSystemConfigUpdate
    | ca.CacheConnectionTestRequest
    | ca.ProjectCacheModelsUpdate
    | ca.ProjectCacheModelProbeRequest,
) -> PolywebClientError:
    if (pattern := _cache_secret_pattern(body)) is None:
        return exc
    updates = {
        field: red
        for field in _ERROR_TEXT_FIELDS
        if isinstance(val := getattr(exc.payload, field), str)
        and (red := pattern.sub("[REDACTED]", val)) != val
    }
    return PolywebClientError(exc.payload.model_copy(update=updates)) if updates else exc


def _prov(provider_id: str, suffix: str = "") -> str:
    return f"/api/v1/providers/{slug_segment(provider_id, label='provider_id')}{suffix}"


def _proj(project_id: UUID | str, suffix: str) -> str:
    return f"/api/v1/projects/{uuid_segment(project_id, label='project_id')}{suffix}"


def _enum_segment[E: StrEnum](value: E | str, enum_cls: type[E], *, label: str) -> str:
    if isinstance(value, enum_cls):
        return value.value
    slug = slug_segment(value, label=label)
    try:
        return enum_cls(slug).value
    except ValueError:
        allowed = ", ".join(member.value for member in enum_cls)
        raise ValueError(f"{label} must be one of: {allowed}") from None


def _bounded_int(value: int, *, label: str, minimum: int = 1, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not (minimum <= value <= maximum):
        raise ValueError(f"{label} must be an integer between {minimum} and {maximum}")
    return value


def _cursor_param(value: str) -> str:
    if not isinstance(value, str) or not value.strip() or _CTRL_RE.search(value):
        raise ValueError("cursor must be a non-empty string without control characters")
    return value


def _channel_param(value: PublishedChannel | str) -> str:
    if not isinstance(value, str) or value not in _PUBLISHED_CHANNELS:
        raise ValueError("channel must be one of: stable, beta, nightly")
    return value


def _semver_param(value: str) -> str:
    bad = not isinstance(value, str) or not value.isascii() or _CTRL_RE.search(value)
    if bad or not SEMVER_PATTERN.fullmatch(value.removeprefix("v")):
        raise ValueError("target_version must be a valid semantic version")
    return value


def _quota_scope_params(
    credential_id: UUID | str | None, pool_id: UUID | str | None
) -> dict[str, str] | None:
    if credential_id is not None and pool_id is not None:
        raise ValueError("specify at most one of credential_id or pool_id")
    if credential_id is not None:
        return {"credential_id": uuid_segment(credential_id, label="credential_id")}
    if pool_id is not None:
        return {"pool_id": uuid_segment(pool_id, label="pool_id")}
    return None


def _valid_remaining_percent(val: Any) -> bool:
    if val is None:
        return True
    if isinstance(val, bool) or not isinstance(val, (int, float, str, Decimal)):
        return False
    try:
        return Decimal(str(val)).is_finite()
    except InvalidOperation:
        return False


def _clean_quota_snapshot(item: Any) -> Any:
    if not isinstance(item, dict):
        return item
    window = item.get("window")
    if (window is not None and not isinstance(window, str)) or not _valid_remaining_percent(
        item.get("remaining_percent")
    ):
        return item
    cleaned = {k: v for k, v in item.items() if k not in ("remaining_percent", "window")}
    if window is not None:
        meta = cleaned.get("metadata")
        if meta is None:
            cleaned["metadata"] = {"window": window}
        elif isinstance(meta, dict) and "window" not in meta:
            cleaned["metadata"] = {**meta, "window": window}
    return cleaned


def _normalize_monitoring_payload(raw: Any) -> Any:
    if not isinstance(raw, dict) or not isinstance(raw.get("latest_quota"), list):
        return raw
    return {**raw, "latest_quota": [_clean_quota_snapshot(item) for item in raw["latest_quota"]]}


class AdminSystemClient(AdminResource):
    """Control-plane client for providers, limits, settings, observability, retention, updates."""

    async def list_provider_prices(self) -> list[ProviderPriceRead]:
        return await self._list("GET", "/api/v1/provider-prices", ProviderPriceRead)

    async def list_providers(self) -> list[ProviderStatusResponse]:
        return await self._list("GET", "/api/v1/providers", ProviderStatusResponse)

    async def get_provider(self, provider_id: str) -> ProviderStatusResponse:
        return await self._model("GET", _prov(provider_id), ProviderStatusResponse)

    async def patch_provider(
        self, provider_id: str, body: ProviderConfigUpdate
    ) -> ProviderStatusResponse:
        if "priority" in body.model_fields_set:
            raise ValueError("provider priority is no longer supported")
        p = _prov(provider_id)
        return await self._model("PATCH", p, ProviderStatusResponse, body=body, exclude_unset=True)

    async def test_provider(self, provider_id: str) -> ProviderTestResponse:
        return await self._model("POST", _prov(provider_id, "/test"), ProviderTestResponse)

    async def reset_circuit_breaker(self, provider_id: str) -> CircuitBreakerStatusResponse:
        p = _prov(provider_id, "/circuit-breaker/reset")
        return await self._model("POST", p, CircuitBreakerStatusResponse)

    async def get_routing_config(self) -> RoutingConfigResponse:
        return await self._model("GET", "/api/v1/routing/config", RoutingConfigResponse)

    async def put_routing_config(self, body: RoutingConfigUpdate) -> RoutingConfigResponse:
        p = "/api/v1/routing/config"
        return await self._model("PUT", p, RoutingConfigResponse, body=body, exclude_unset=True)

    async def get_manual_quota(
        self,
        provider_id: str,
        *,
        credential_id: UUID | str | None = None,
        pool_id: UUID | str | None = None,
    ) -> ManualQuotaResponse | None:
        params = _quota_scope_params(credential_id, pool_id)
        raw = await self._raw("GET", _prov(provider_id, "/manual-quota"), params=params)
        return None if raw is None else parse_model(ManualQuotaResponse, raw)

    async def put_manual_quota(
        self,
        provider_id: str,
        body: ManualQuotaUpdate,
        *,
        credential_id: UUID | str | None = None,
        pool_id: UUID | str | None = None,
    ) -> ManualQuotaResponse:
        params = _quota_scope_params(credential_id, pool_id)
        p = _prov(provider_id, "/manual-quota")
        return await self._model("PUT", p, ManualQuotaResponse, params=params, body=body)

    async def delete_manual_quota(
        self,
        provider_id: str,
        *,
        credential_id: UUID | str | None = None,
        pool_id: UUID | str | None = None,
    ) -> None:
        params = _quota_scope_params(credential_id, pool_id)
        p = _prov(provider_id, "/manual-quota")
        await self._raw("DELETE", p, params=params, allow_empty=True)

    async def get_provider_limits(self, provider_id: str) -> USDProviderLimits:
        return await self._model("GET", _prov(provider_id, "/limits"), USDProviderLimits)

    async def patch_provider_limit(
        self,
        provider_id: str,
        auth_mode: AuthMode | str,
        operation: LimitOperation | str,
        body: LimitRecordUpdate,
    ) -> USDProviderLimits:
        prov = slug_segment(provider_id, label="provider_id")
        mode = _enum_segment(auth_mode, AuthMode, label="auth_mode")
        op = _enum_segment(operation, LimitOperation, label="operation")
        if body.provider != prov or body.auth_mode.value != mode or body.operation.value != op:
            raise ValueError("limit update body must match path provider_id, auth_mode, operation")
        p = f"/api/v1/providers/{prov}/limits/{mode}/{op}"
        return await self._model("PATCH", p, USDProviderLimits, body=body, exclude_unset=True)

    async def put_usd_budget(
        self, provider_id: str, auth_mode: AuthMode | str, body: USDBudgetPayload
    ) -> USDProviderLimits:
        mode = _enum_segment(auth_mode, AuthMode, label="auth_mode")
        return await self._model(
            "PUT", _prov(provider_id, f"/budgets/{mode}"), USDProviderLimits, body=body
        )

    async def get_limit_history(
        self,
        provider_id: str,
        *,
        auth_mode: AuthMode | str | None = None,
        limit: int = DEFAULT_HISTORY_PAGE_SIZE,
        cursor: str | None = None,
    ) -> USDHistoryPage:
        lim = _bounded_int(limit, label="limit", maximum=MAX_HISTORY_PAGE_SIZE)
        params: dict[str, Any] = {"limit": lim}
        if auth_mode is not None:
            params["auth_mode"] = _enum_segment(auth_mode, AuthMode, label="auth_mode")
        if cursor is not None:
            params["cursor"] = _cursor_param(cursor)
        p = _prov(provider_id, "/limits/history")
        return await self._model("GET", p, USDHistoryPage, params=params)

    async def sync_provider_limits(self, provider_id: str) -> SyncResult:
        return await self._model("POST", _prov(provider_id, "/limits/sync"), SyncResult)

    async def list_vault_key_usage(self, provider_id: str) -> list[USDVaultKeyUsage]:
        return await self._list("GET", _prov(provider_id, "/limits/keys"), USDVaultKeyUsage)

    async def sync_vault_key_limits(self, provider_id: str, key_id: UUID | str) -> SyncResult:
        kid = uuid_segment(key_id, label="key_id")
        return await self._model("POST", _prov(provider_id, f"/limits/keys/{kid}/sync"), SyncResult)

    async def get_system_settings(self) -> SystemSettingsDocument:
        return await self._model("GET", "/api/v1/system/settings", SystemSettingsDocument)

    async def put_system_settings(self, body: SystemSettingsUpdate) -> SystemSettingsDocument:
        p = "/api/v1/system/settings"
        return await self._model("PUT", p, SystemSettingsDocument, body=body, exclude_unset=True)

    async def get_project_settings(self, project_id: UUID | str) -> SettingsResolution:
        return await self._model("GET", _proj(project_id, "/settings"), SettingsResolution)

    async def put_project_settings(
        self, project_id: UUID | str, body: ProjectSettingsUpdate
    ) -> SettingsResolution:
        p = _proj(project_id, "/settings")
        return await self._model("PUT", p, SettingsResolution, body=body, exclude_unset=True)

    async def preview_settings_copy(
        self, project_id: UUID | str, body: SettingsCopyRequest
    ) -> SettingsCopyPreview:
        p = _proj(project_id, "/settings/copy/preview")
        return await self._model("POST", p, SettingsCopyPreview, body=body)

    async def apply_settings_copy(
        self, project_id: UUID | str, body: SettingsCopyRequest
    ) -> SettingsCopyResult:
        return await self._model(
            "POST", _proj(project_id, "/settings/copy"), SettingsCopyResult, body=body
        )

    async def list_project_traces(
        self,
        project_id: UUID | str,
        *,
        limit: int = DEFAULT_TRACE_LIMIT,
        operation: TraceOperation | str | None = None,
        outcome: TraceOutcome | str | None = None,
        cursor: str | None = None,
    ) -> TraceListResponse:
        lim = _bounded_int(limit, label="limit", minimum=MIN_TRACE_LIMIT, maximum=MAX_TRACE_LIMIT)
        params: dict[str, Any] = {"limit": lim}
        if operation is not None:
            params["operation"] = _enum_segment(operation, TraceOperation, label="operation")
        if outcome is not None:
            params["outcome"] = _enum_segment(outcome, TraceOutcome, label="outcome")
        if cursor is not None:
            params["cursor"] = _cursor_param(cursor)
        return await self._model(
            "GET", _proj(project_id, "/traces"), TraceListResponse, params=params
        )

    async def get_project_trace(self, project_id: UUID | str, trace_id: str) -> TraceDetail:
        tid = trace_id_segment(trace_id)
        return await self._model("GET", _proj(project_id, f"/traces/{tid}"), TraceDetail)

    async def get_project_usage(
        self, project_id: UUID | str, *, limit: int = DEFAULT_RECENT_LIMIT
    ) -> ProjectUsageResponse:
        params = {"limit": _bounded_int(limit, label="limit", maximum=MAX_RECENT_LIMIT)}
        p = _proj(project_id, "/usage")
        return await self._model("GET", p, ProjectUsageResponse, params=params)

    async def get_project_dashboard(
        self, project_id: UUID | str, *, limit: int = DEFAULT_RECENT_LIMIT
    ) -> ProjectUsageResponse:
        params = {"limit": _bounded_int(limit, label="limit", maximum=MAX_RECENT_LIMIT)}
        p = _proj(project_id, "/dashboard")
        return await self._model("GET", p, ProjectUsageResponse, params=params)

    async def get_system_stats(self, *, limit: int = DEFAULT_RECENT_LIMIT) -> StatsResponse:
        params = {"limit": _bounded_int(limit, label="limit", maximum=MAX_RECENT_LIMIT)}
        raw = await self._raw("GET", "/stats", params=params)
        return parse_model(StatsResponse, _normalize_monitoring_payload(raw))

    async def get_system_dashboard(self, *, limit: int = DEFAULT_RECENT_LIMIT) -> DashboardResponse:
        params = {"limit": _bounded_int(limit, label="limit", maximum=MAX_RECENT_LIMIT)}
        raw = await self._raw("GET", "/dashboard", params=params)
        return parse_model(DashboardResponse, _normalize_monitoring_payload(raw))

    async def run_project_retention(
        self, project_id: UUID | str, body: RetentionRunRequest
    ) -> RetentionRunRead:
        p = _proj(project_id, "/retention/runs")
        return await self._model("POST", p, RetentionRunRead, body=body)

    async def get_system_version(self) -> BuildInfo:
        return await self._model("GET", "/api/v1/system/version", BuildInfo)

    async def get_system_update_plan(
        self,
        *,
        channel: PublishedChannel | str | None = None,
        target_version: str | None = None,
    ) -> SystemUpdatePlanResponse:
        params: dict[str, str] = {}
        if channel is not None:
            params["channel"] = _channel_param(channel)
        if target_version is not None:
            params["target_version"] = _semver_param(target_version)
        p = "/api/v1/system/updates/plan"
        return await self._model("GET", p, SystemUpdatePlanResponse, params=params or None)

    async def start_system_update(self, body: StartUpdateRequest) -> StartUpdateResponse:
        _semver_param(body.target_version)
        return await self._model("POST", "/api/v1/system/updates", StartUpdateResponse, body=body)

    async def _cache_secret_call[
        T: (
            ca.CacheSystemConfigResponse,
            ca.CacheConnectionTestResponse,
            ca.ProjectCacheModelsResponse,
        )
    ](
        self,
        method: str,
        path: str,
        model: type[T],
        body: ca.CacheSystemConfigUpdate
        | ca.CacheConnectionTestRequest
        | ca.ProjectCacheModelsUpdate
        | ca.ProjectCacheModelProbeRequest,
        **kw: Any,
    ) -> T:
        scrubbed: PolywebClientError | None = None
        try:
            return await self._model(method, path, model, body=body, reveal_secrets=True, **kw)
        except PolywebClientError as exc:
            scrubbed = _scrub_cache_error(exc, body)
        raise scrubbed

    async def get_system_cache_config(self) -> ca.CacheSystemConfigResponse:
        return await self._model("GET", "/api/v1/system/cache/config", ca.CacheSystemConfigResponse)

    async def put_system_cache_config(
        self, body: ca.CacheSystemConfigUpdate
    ) -> ca.CacheSystemConfigResponse:
        p = "/api/v1/system/cache/config"
        return await self._cache_secret_call("PUT", p, ca.CacheSystemConfigResponse, body)

    async def test_system_cache_connection(
        self, body: ca.CacheConnectionTestRequest
    ) -> ca.CacheConnectionTestResponse:
        p = "/api/v1/system/cache/test-connection"
        return await self._cache_secret_call(
            "POST", p, ca.CacheConnectionTestResponse, body, exclude_unset=True
        )

    async def classify_system_cache_query(
        self, body: ca.CacheClassifyRequest
    ) -> ca.CacheClassifyResponse:
        p = "/api/v1/system/cache/systemone/classify"
        return await self._model("POST", p, ca.CacheClassifyResponse, body=body)

    async def get_project_cache_models(
        self, project_id: UUID | str
    ) -> ca.ProjectCacheModelsResponse:
        return await self._model(
            "GET", _proj(project_id, "/cache/models"), ca.ProjectCacheModelsResponse
        )

    async def put_project_cache_models(
        self, project_id: UUID | str, body: ca.ProjectCacheModelsUpdate
    ) -> ca.ProjectCacheModelsResponse:
        p = _proj(project_id, "/cache/models")
        return await self._cache_secret_call("PUT", p, ca.ProjectCacheModelsResponse, body)

    async def test_project_cache_model_connection(
        self, project_id: UUID | str, body: ca.ProjectCacheModelProbeRequest
    ) -> ca.CacheConnectionTestResponse:
        p = _proj(project_id, "/cache/models/test-connection")
        return await self._cache_secret_call(
            "POST", p, ca.CacheConnectionTestResponse, body, exclude_unset=True
        )
