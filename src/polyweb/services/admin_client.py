"""Shared typed Control-Plane API client facade, validators, and helpers."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import TYPE_CHECKING, Any, Final, Self
from urllib.parse import quote
from uuid import UUID

from pydantic import BaseModel, SecretStr, ValidationError

from polyweb.models.client import ClientErrorCode, ClientErrorPayload
from polyweb.services.api_client import PolywebApiClient, PolywebClientError

if TYPE_CHECKING:
    from polyweb.services.admin_models import AdminModelsClient
    from polyweb.services.admin_projects import AdminProjectsClient
    from polyweb.services.admin_system import AdminSystemClient
    from polyweb.services.admin_vault import AdminVaultClient

_UUID_RE: Final[re.Pattern[str]] = re.compile(
    r"^(?:[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
    r"|[0-9a-fA-F]{32})\Z"
)
_SLUG_RE: Final[re.Pattern[str]] = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}\Z")
_TRACE_ID_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{32}\Z")
_PCT_HEX_RE: Final[re.Pattern[str]] = re.compile(r"%[0-9A-F]{2}")
_ERROR_TEXT_FIELDS: Final[tuple[str, ...]] = ("detail", "provider", "server_code", "trace_id")


def _secret_pattern(secrets: Iterable[str | None]) -> re.Pattern[str] | None:
    patterns: dict[str, int] = {}
    for item in secrets:
        if item is None or not (raw := item.strip()):
            continue
        patterns[re.escape(raw)] = len(raw)
        for safe in ("", "/"):
            if (quoted := quote(raw, safe=safe)) != raw:
                encoded = _PCT_HEX_RE.sub(lambda m: f"(?i:{m.group(0)})", re.escape(quoted))
                patterns[encoded] = len(quoted)
    if not patterns:
        return None
    return re.compile("|".join(sorted(patterns, key=lambda p: (patterns[p], p), reverse=True)))


def scrub_client_error(
    exc: PolywebClientError, secrets: Iterable[str | None]
) -> PolywebClientError:
    """Return ``exc`` with literal and URL-encoded secrets redacted from error payload fields."""
    if (pattern := _secret_pattern(secrets)) is None:
        return exc
    updates = {
        field: red
        for field in _ERROR_TEXT_FIELDS
        if isinstance(val := getattr(exc.payload, field), str)
        and (red := pattern.sub("[REDACTED]", val)) != val
    }
    return PolywebClientError(exc.payload.model_copy(update=updates)) if updates else exc


def uuid_segment(value: UUID | str, *, label: str = "id") -> str:
    """Validate and canonicalize a UUID path segment."""
    if isinstance(value, UUID):
        return str(value)
    if not isinstance(value, str) or not _UUID_RE.fullmatch(value):
        raise ValueError(f"{label} must be a valid UUID")
    return str(UUID(value))


def slug_segment(value: str, *, label: str = "slug") -> str:
    """Validate a lowercase slug path segment (provider ID, auth mode, routing op)."""
    if not isinstance(value, str) or not _SLUG_RE.fullmatch(value):
        raise ValueError(f"{label} must be a lowercase slug (1-64 chars from [a-z0-9_-])")
    return value


def trace_id_segment(value: str) -> str:
    """Validate a 32-character lowercase hex OpenTelemetry trace ID segment."""
    if not isinstance(value, str) or not _TRACE_ID_RE.fullmatch(value):
        raise ValueError("trace_id must be a 32-character lowercase hex string")
    return value


def _invalid(detail: str) -> PolywebClientError:
    return PolywebClientError(
        ClientErrorPayload(code=ClientErrorCode.INVALID_RESPONSE, detail=detail)
    )


def parse_model[T: BaseModel](model: type[T], raw: Any) -> T:
    """Validate an API JSON object against ``model`` without leaking raw payload on failure."""
    try:
        return model.model_validate(raw)
    except ValidationError:
        pass
    raise _invalid(f"API returned invalid {model.__name__} payload")


def parse_list[T: BaseModel](model: type[T], raw: Any) -> list[T]:
    """Validate an API JSON array of ``model`` items without leaking raw payload on failure."""
    if not isinstance(raw, list):
        raise _invalid(f"API returned non-list {model.__name__} payload")
    try:
        return [model.model_validate(item) for item in raw]
    except ValidationError:
        pass
    raise _invalid(f"API returned invalid {model.__name__} list payload")


def parse_dict(raw: Any, *, label: str = "response") -> dict[str, Any]:
    """Validate that an API JSON response is an object."""
    if not isinstance(raw, dict):
        raise _invalid(f"API returned non-object {label} payload")
    return raw


def _unwrap_secrets(py_val: Any, json_val: Any) -> Any:
    if isinstance(py_val, SecretStr):
        return py_val.get_secret_value()
    if isinstance(py_val, dict) and isinstance(json_val, dict):
        str_map = {str(pk): pv for pk, pv in py_val.items()}
        return {k: _unwrap_secrets(py_val.get(k, str_map.get(k)), v) for k, v in json_val.items()}
    is_seq = isinstance(py_val, (list, tuple)) and isinstance(json_val, list)
    if is_seq and len(py_val) == len(json_val):
        return [_unwrap_secrets(p, j) for p, j in zip(py_val, json_val, strict=True)]
    return json_val


def dump_payload(
    body: BaseModel, *, exclude_unset: bool = False, reveal_secrets: bool = False
) -> dict[str, Any]:
    """Serialize a request model to wire JSON; unwrap ``SecretStr`` only when explicitly asked."""
    data = body.model_dump(mode="json", by_alias=True, exclude_unset=exclude_unset)
    if not reveal_secrets:
        return data
    raw_py = body.model_dump(mode="python", by_alias=True, exclude_unset=exclude_unset)
    return {k: _unwrap_secrets(raw_py.get(k), v) for k, v in data.items()}


class AdminResource:
    """Shared base for human-authenticated admin domain clients."""

    def __init__(self, api: PolywebApiClient) -> None:
        self._api = api

    async def _raw(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        body: BaseModel | None = None,
        exclude_unset: bool = False,
        reveal_secrets: bool = False,
        allow_empty: bool = False,
    ) -> Any:
        jb = (
            dump_payload(body, exclude_unset=exclude_unset, reveal_secrets=reveal_secrets)
            if body is not None
            else None
        )
        return await self._api.request_json(
            method,
            path,
            params=params,
            json_body=jb,
            require_human_auth=True,
            allow_empty=allow_empty,
        )

    async def _model[T: BaseModel](self, method: str, path: str, model: type[T], **kw: Any) -> T:
        return parse_model(model, await self._raw(method, path, **kw))

    async def _list[T: BaseModel](
        self, method: str, path: str, model: type[T], **kw: Any
    ) -> list[T]:
        return parse_list(model, await self._raw(method, path, **kw))

    async def _empty(self, method: str, path: str) -> None:
        await self._raw(method, path, allow_empty=True)


class AdminApiClient:
    """Typed Control-Plane API client facade for admin CLI and Admin MCP."""

    def __init__(self, api: PolywebApiClient) -> None:
        from polyweb.services.admin_projects import AdminProjectsClient
        from polyweb.services.admin_vault import AdminVaultClient

        self.api: PolywebApiClient = api
        self.projects: AdminProjectsClient = AdminProjectsClient(api)
        self.vault: AdminVaultClient = AdminVaultClient(api)
        self._system: AdminSystemClient | None = None
        self._models: AdminModelsClient | None = None

    @property
    def system(self) -> AdminSystemClient:
        if self._system is None:
            from polyweb.services.admin_system import AdminSystemClient

            self._system = AdminSystemClient(self.api)
        return self._system

    @property
    def models(self) -> AdminModelsClient:
        if self._models is None:
            from polyweb.services.admin_models import AdminModelsClient

            self._models = AdminModelsClient(self.api)
        return self._models

    async def __aenter__(self) -> Self:
        await self.api.__aenter__()
        return self

    async def __aexit__(self, *args: object) -> None:
        await self.api.__aexit__(*args)

    async def aclose(self) -> None:
        await self.api.aclose()
