"""Safety policy, annotations, structured errors, and schema normalization for Admin MCP."""

import inspect
import json
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Self

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.utilities.func_metadata import FuncMetadata
from mcp.types import ToolAnnotations
from pydantic import BaseModel, SecretStr, ValidationError

from polyweb.infrastructure.client_credentials import CredentialStoreError
from polyweb.models.client import ClientErrorCode as _E
from polyweb.services.admin_client import format_validation_error
from polyweb.services.api_client import PolywebClientError, redact_secrets


class AdminToolset(StrEnum):
    AUTH, PROJECTS, MEMBERS, API_KEYS = "auth", "projects", "members", "api_keys"
    VAULT, POOLS, BINDINGS, PROVIDERS = "vault", "pools", "bindings", "providers"
    ROUTING, LIMITS, SETTINGS, CACHE = "routing", "limits", "settings", "cache"
    MODELS = "models"
    OBSERVABILITY, RETENTION, SYSTEM = "observability", "retention", "system"


class ToolSafety(StrEnum):
    READ, WRITE, DESTRUCTIVE, SECRET_WRITE = "read", "write", "destructive", "secret_write"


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
            server.add_tool(fn, name=name, title=title, description=description, annotations=ann)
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


def require_confirm(confirm: bool, action: str) -> None:
    if confirm is not True:
        raise AdminMcpError.confirmation_required(action)


def inline_schema_refs(schema: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(defs := schema.get("$defs", {}), dict):
        raise ValueError("tool schema $defs must be a JSON object")

    def _walk(node: Any, seen: frozenset[str]) -> Any:
        if not isinstance(node, dict):
            return [_walk(i, seen) for i in node] if isinstance(node, list) else node
        if "$ref" not in node:
            return {k: _walk(v, seen) for k, v in node.items() if k != "$defs"}
        ref = node["$ref"]
        name = ref[8:] if isinstance(ref, str) and ref.startswith("#/$defs/") else ""
        if not name or name in seen or name not in defs:
            raise ValueError(f"invalid or recursive tool schema reference: {ref!r}")
        if not isinstance(target := _walk(defs[name], seen | {name}), dict):
            raise ValueError(f"tool schema reference {ref} must resolve to an object")
        return target | {k: _walk(v, seen) for k, v in node.items() if k not in {"$ref", "$defs"}}

    return dict(_walk(schema, frozenset()))


def _validation_msg(exc: ValidationError) -> str:
    s = format_validation_error(exc)
    return f"invalid input parameters: {s}" if s else "invalid input parameters"


class _SafeFuncMetadata(FuncMetadata):
    async def call_fn_with_arg_validation(
        self,
        fn: Callable[..., Any | Awaitable[Any]],
        fn_is_async: bool,
        arguments_to_validate: dict[str, Any],
        arguments_to_pass_directly: dict[str, Any] | None,
    ) -> Any:
        if extra := sorted(set(arguments_to_validate) - set(self.arg_model.model_fields)):
            xs = [k if k.isidentifier() and len(k) <= 64 else "<invalid>" for k in extra[:5]]
            msg = f"invalid input parameters: unexpected argument(s): {', '.join(xs)}"
            raise AdminMcpError.validation(msg)
        parsed, err_msg = None, "invalid input parameters"
        try:
            parsed = self.arg_model.model_validate(self.pre_parse_json(arguments_to_validate))
        except ValidationError as exc:
            err_msg = _validation_msg(exc)
        except (ValueError, ArithmeticError, TypeError, RecursionError):
            pass
        if parsed is None:
            raise AdminMcpError.validation(err_msg)
        args = parsed.model_dump_one_level() | (arguments_to_pass_directly or {})
        return await fn(**args) if fn_is_async else fn(**args)


def normalize_server_tools(server: FastMCP) -> None:
    for tool in server._tool_manager.list_tools():
        tool.parameters = inline_schema_refs(tool.parameters)
        tool.parameters["title"] = f"{tool.name}Arguments"
        tool.description = inspect.cleandoc(d) if (d := tool.description) else d
        m = tool.fn_metadata
        out_s = inline_schema_refs(m.output_schema) if m.output_schema is not None else None
        if out_s is not None:
            out_s["title"] = f"{tool.name}Output"
        if not isinstance(m, _SafeFuncMetadata) or out_s != m.output_schema:
            o, w = m.output_model, m.wrap_output
            tool.fn_metadata = _SafeFuncMetadata(
                arg_model=m.arg_model, output_schema=out_s, output_model=o, wrap_output=w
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
        msg = _validation_msg(exc) if isinstance(exc, ValidationError) else str(exc)
        err = AdminMcpError.validation(msg)
    raise err
