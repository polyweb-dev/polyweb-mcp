"""Safety policy, annotations, structured errors, and schema normalization for Admin MCP."""

import inspect
import json
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Self
from weakref import WeakKeyDictionary

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.utilities.func_metadata import FuncMetadata
from mcp.types import TextContent, ToolAnnotations
from pydantic import BaseModel, SecretStr, ValidationError
from pydantic_core import to_jsonable_python

from polyweb.infrastructure.client_credentials import CredentialStoreError
from polyweb.infrastructure.schema_compact import (
    compact_json_schema as compact_json_schema,
)
from polyweb.infrastructure.schema_compact import (
    inline_schema_refs as inline_schema_refs,
)
from polyweb.models.client import ClientErrorCode as _E
from polyweb.services.api_client import PolywebClientError, redact_secrets


class AdminToolset(StrEnum):
    AUTH, PROJECTS, MEMBERS, API_KEYS = "auth", "projects", "members", "api_keys"
    VAULT, POOLS, BINDINGS, PROVIDERS = "vault", "pools", "bindings", "providers"
    ROUTING, LIMITS, SETTINGS, CACHE = "routing", "limits", "settings", "cache"
    MODELS = "models"
    OBSERVABILITY, RETENTION, SYSTEM = "observability", "retention", "system"


class ToolSafety(StrEnum):
    READ, WRITE, DESTRUCTIVE, SECRET_WRITE = "read", "write", "destructive", "secret_write"


class AdminToolMode(StrEnum):
    PROGRESSIVE, DIRECT = "progressive", "direct"


type _ToolMeta = tuple[AdminToolset, tuple[ToolSafety, ...]]
_SERVER_TOOL_META: WeakKeyDictionary[FastMCP, dict[str, _ToolMeta]] = WeakKeyDictionary()


def server_tool_meta(server: FastMCP) -> dict[str, _ToolMeta]:
    """Return registered ``(toolset, safety_classes)`` metadata keyed by tool name."""
    return _SERVER_TOOL_META.get(server, {})


def parse_tool_mode(raw: str | None) -> AdminToolMode:
    if raw is None:
        return AdminToolMode.PROGRESSIVE
    tok = raw.strip().casefold()
    if tok not in AdminToolMode:
        raise ValueError("mode must be 'progressive' or 'direct'")
    return AdminToolMode(tok)


@dataclass(frozen=True, slots=True)
class AdminMcpPolicy:
    read_only: bool = False
    toolsets: frozenset[AdminToolset] | None = None
    allow_destructive: bool = True
    allow_secret_writes: bool = False

    def allows(self, toolset: AdminToolset, safety: ToolSafety) -> bool:
        if not isinstance(toolset, AdminToolset) or not isinstance(safety, ToolSafety):
            return False
        ok = self.toolsets is None or toolset in self.toolsets
        ok = ok and (not self.read_only or safety == ToolSafety.READ)
        ok = ok and (safety != ToolSafety.DESTRUCTIVE or self.allow_destructive)
        return ok and (safety != ToolSafety.SECRET_WRITE or self.allow_secret_writes)


def parse_toolsets(raw: str | None) -> frozenset[AdminToolset] | None:
    if raw is None:
        return None
    if "" in (tokens := [p.strip().casefold() for p in raw.split(",")]):
        raise ValueError("toolsets must not contain empty toolset names")
    if bad := [t for t in tokens if t not in AdminToolset]:
        raise ValueError(f"unknown toolset(s): {', '.join(bad)}")
    return frozenset(AdminToolset(t) for t in tokens)


def tool_annotations(
    title: str, safety: ToolSafety, *, idempotent: bool | None = None, open_world: bool = False
) -> ToolAnnotations:
    rd, dest = safety is ToolSafety.READ, safety is ToolSafety.DESTRUCTIVE
    kw = {"title": title, "readOnlyHint": rd, "destructiveHint": dest, "openWorldHint": open_world}
    return ToolAnnotations(**kw, idempotentHint=rd if idempotent is None else idempotent)


def register_admin_tool[F: Callable[..., Any]](
    server: FastMCP,
    policy: AdminMcpPolicy,
    *,
    name: str,
    title: str,
    toolset: AdminToolset,
    safety: ToolSafety,
    description: str,
    extra_safety: ToolSafety | None = None,
    idempotent: bool | None = None,
    open_world: bool = False,
) -> Callable[[F], F]:
    def _dec(fn: F) -> F:
        ss = (safety,) if extra_safety is None else (safety, extra_safety)
        if all(policy.allows(toolset, s) for s in ss):
            non_r = ToolSafety.DESTRUCTIVE if ToolSafety.DESTRUCTIVE in ss else ToolSafety.WRITE
            s_ann = ToolSafety.READ if all(s is ToolSafety.READ for s in ss) else non_r
            ann = tool_annotations(title, s_ann, idempotent=idempotent, open_world=open_world)
            server.add_tool(fn, name=name, description=description, annotations=ann)
            _SERVER_TOOL_META.setdefault(server, {})[name] = (toolset, ss)
        return fn

    return _dec


class AdminMcpError(RuntimeError):
    def __init__(self, code: _E | str, detail: str, **meta: Any) -> None:
        c = code.value if isinstance(code, _E) else str(code)
        d = {k: meta.get(k) for k in ("status_code", "provider", "retry_after_s", "trace_id")}
        d |= {"code": c, "detail": " ".join(redact_secrets(detail).splitlines()).strip() or c}
        self.payload: dict[str, Any] = d | {"retryable": bool(meta.get("retryable", False))}
        super().__init__(json.dumps(self.payload, ensure_ascii=False))

    @classmethod
    def from_client_error(cls, exc: PolywebClientError) -> Self:
        return cls(**exc.payload.model_dump(exclude={"server_code"}))

    @classmethod
    def validation(cls, detail: str) -> Self:
        return cls(_E.VALIDATION_ERROR, detail)

    @classmethod
    def unauthenticated(cls, detail: str = "authentication is required") -> Self:
        return cls(_E.UNAUTHENTICATED, detail, status_code=401)

    @classmethod
    def confirmation_required(cls, action: str) -> Self:
        return cls(_E.CONFIRMATION_REQUIRED, f"confirm=true is required to {action}")

    @classmethod
    def policy_denied(cls, detail: str) -> Self:
        return cls(_E.POLICY_DENIED, detail, status_code=403)


def require_confirm(confirm: bool, action: str) -> None:
    if confirm is not True:
        raise AdminMcpError.confirmation_required(action)


class _SafeFuncMetadata(FuncMetadata):
    async def call_fn_with_arg_validation(
        self,
        fn: Callable[..., Any | Awaitable[Any]],
        fn_is_async: bool,
        arguments_to_validate: dict[str, Any],
        arguments_to_pass_directly: dict[str, Any] | None,
    ) -> Any:
        if set(arguments_to_validate) - set(self.arg_model.model_fields):
            raise AdminMcpError.validation("invalid input parameters")
        parsed = None
        with suppress(ValueError, ArithmeticError, TypeError, RecursionError):
            parsed = self.arg_model.model_validate(self.pre_parse_json(arguments_to_validate))
        if parsed is None:
            raise AdminMcpError.validation("invalid input parameters")
        args = parsed.model_dump_one_level() | (arguments_to_pass_directly or {})
        return await fn(**args) if fn_is_async else fn(**args)

    def convert_result(self, result: Any) -> Any:
        if isinstance(result, dict):
            safe = to_jsonable_python(serialize_result(result), fallback=str)
            txt = json.dumps(safe, separators=(",", ":"), ensure_ascii=False)
            return ([TextContent(type="text", text=txt)], safe)
        return super().convert_result(result)


def normalize_server_tools(server: FastMCP) -> None:
    for tool in server._tool_manager.list_tools():
        tool.parameters = compact_json_schema(tool.parameters, inline_refs=True)
        tool.description = inspect.cleandoc(d) if (d := tool.description) else d
        m = tool.fn_metadata
        if not isinstance(m, _SafeFuncMetadata) or m.output_schema is not None:
            tool.fn_metadata = _SafeFuncMetadata(
                arg_model=m.arg_model, output_schema=None, output_model=None, wrap_output=False
            )
            tool.__dict__.pop("output_schema", None)


def serialize_result(value: Any) -> Any:
    if isinstance(value, (SecretStr, BaseModel)):
        return "[REDACTED]" if isinstance(value, SecretStr) else value.model_dump(mode="json")
    if isinstance(value, Mapping):
        return {k: serialize_result(v) for k, v in value.items()}
    seq = isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray))
    return [serialize_result(i) for i in value] if seq else value


async def translate_admin_call[T](fn: Callable[[], Awaitable[T]]) -> T:
    err: AdminMcpError | None = None
    try:
        return await fn()
    except PolywebClientError as exc:
        err = AdminMcpError.from_client_error(exc)
    except CredentialStoreError as exc:
        err = AdminMcpError.unauthenticated(str(exc))
    except (ValidationError, ValueError) as exc:
        msg = "invalid input parameters" if isinstance(exc, ValidationError) else str(exc)
        err = AdminMcpError.validation(msg)
    raise err
