"""Admin CLI commands for the shared Model & Intelligence Registry."""

from __future__ import annotations

import argparse
import os
from collections.abc import Mapping
from typing import Any, Final

from pydantic import SecretStr

from polyweb.cli import _io
from polyweb.cli import admin as cli
from polyweb.models import model_discovery as md
from polyweb.models import model_registry as mr
from polyweb.services.admin_client import uuid_segment

_SLOTS: Final = mr.CAPABILITY_SLOTS
_PRESETS: Final = tuple(p.id for p in mr.MODEL_PROVIDER_PRESETS)
_MODES: Final = ("cloud", "local", "self_hosted", "custom")


def _contains_api_key(node: object) -> bool:
    if isinstance(node, Mapping):
        for k, v in node.items():
            if k == "api_key" or _contains_api_key(v):
                return True
    elif isinstance(node, list):
        return any(_contains_api_key(item) for item in node)
    return False


def _secret_env(ns: argparse.Namespace) -> str | None:
    if ns.secret_stdin and ns.secret_env is not None:
        raise _io.CliUsageError("cannot combine --secret-stdin and --secret-env")
    if ns.secret_env is None:
        return None
    if not (ev := str(ns.secret_env).strip()) or ev not in os.environ:
        raise _io.CliUsageError("secret environment variable is missing or unset")
    return ev


def _parse_body(raw: str, *, secret_stdin: bool) -> dict[str, Any]:
    if secret_stdin and raw.strip() == "@-":
        raise _io.CliUsageError("cannot combine --body @- with --secret-stdin")
    data = _io.parse_json_arg(raw, flag="--body")
    if _contains_api_key(data):
        raise _io.CliUsageError("do not pass api_key in --body; use --secret-stdin/--secret-env")
    return data


def _read_secret(ns: argparse.Namespace, label: str, *, allow_prompt: bool) -> SecretStr:
    ev, st = _secret_env(ns), bool(ns.secret_stdin)
    raw = _io.read_secret_input(
        label=f"{label} API key",
        from_stdin=st,
        env_var=ev,
        allow_prompt=allow_prompt and ev is None,
    )
    return SecretStr(raw)


def _binding_line(slot: str, b: mr.CapabilityBinding | None, *, inherit: str | None = None) -> str:
    if b is None:
        return f"{slot}: inherit({inherit or 'none'})"
    key = b.api_key_hint if b.api_key_configured else "none"
    dims = f"  dims={b.dimensions}" if b.dimensions is not None else ""
    url = f"  url={b.base_url}" if b.base_url else ""
    return (
        f"{slot}: enabled={b.enabled}  preset={b.provider_preset}  mode={b.deployment_mode}"
        f"  backend={b.backend}  model={b.model or '-'}{dims}{url}  key={key}"
    )


def _system_text(r: md.SystemModelsConfigResponse) -> str:
    rows = [
        f"revision: {r.revision}  vault_revision={r.vault_revision}"
        f"  allow_private={r.allow_private_endpoints}  presets={len(r.presets)}",
        *(_binding_line(slot, r.binding_for(slot)) for slot in _SLOTS),
    ]
    if r.embedding_fingerprint:
        rows.append(f"embedding_fingerprint: {r.embedding_fingerprint}")
    return "\n".join(rows)


def _project_text(r: mr.ProjectModelsOverrideConfig) -> str:
    rows = [f"project: {r.project_id}  revision={r.revision}  vault_revision={r.vault_revision}"]
    for slot in _SLOTS:
        sys_b = r.system_defaults.binding_for(slot) if r.system_defaults else None
        inh = f"{sys_b.provider_preset}/{sys_b.backend}" if sys_b else "none"
        rows.append(_binding_line(slot, r.binding_for(slot), inherit=inh))
    return "\n".join(rows)


def _discover_text(r: md.ModelDiscoveryResponse) -> str:
    st = "ok" if r.ok else "failed"
    hdr = (
        f"{r.provider_preset}/{r.capability}: {st}  models={len(r.models)}"
        f"  cached={r.cached}  manual_entry={r.manual_entry_allowed}"
    )
    rows = [hdr]
    if r.error:
        rows.append(f"note: {r.error}")
    for m in r.models:
        ctx = f"  ctx={m.context_length}" if m.context_length else ""
        dims = f"  dims={m.dimensions}" if m.dimensions else ""
        rows.append(f"  - {m.id} ({m.name}){ctx}{dims}")
    return "\n".join(rows)


def _probe_text(r: md.ModelConnectionTestResponse) -> str:
    st = "ok" if r.ok else "failed"
    parts = [f"{r.capability}: {st}", f"latency={r.latency_ms}ms"]
    if r.dimensions is not None:
        m = " [mismatch]" if r.dimension_mismatch else ""
        parts.append(f"dims={r.dimensions}{m}")
    if r.score is not None:
        parts.append(f"score={r.score}")
    msg = r.details if r.ok else r.error
    if msg:
        parts.append(f"detail={msg}")
    return "  ".join(parts)


def _ensure_slot_dict(payload: dict[str, Any], slot: str, flag: str) -> dict[str, Any]:
    val = payload.get(slot)
    if not isinstance(val, dict):
        raise _io.CliUsageError(f"{flag} {slot} requires a {slot} object in --body")
    return val


async def _cmd_set(ctx: cli.AdminCliContext, *, project: bool) -> int:
    ns, slot, clears = ctx.ns, ctx.ns.secret_slot, list(ctx.ns.clear_secret or ())
    pid = uuid_segment(ns.project_id, label="project_id") if project else ""
    if (ns.secret_stdin or ns.secret_env is not None) and slot is None:
        raise _io.CliUsageError("--secret-stdin and --secret-env require --secret-slot")
    if slot is not None and slot in clears:
        raise _io.CliUsageError(f"cannot both set and clear api_key for {slot}")
    payload = _parse_body(str(ns.body), secret_stdin=bool(ns.secret_stdin))
    for c_slot in clears:
        _ensure_slot_dict(payload, c_slot, "--clear-secret")["clear_api_key"] = True
    if slot is not None:
        _ensure_slot_dict(payload, slot, "--secret-slot")
    cls_t = mr.ProjectModelsOverrideUpdate if project else mr.SystemModelsConfigUpdate
    cls_t.model_validate(payload)
    if slot is not None:
        _secret_env(ns)
        ctx.require_target()
        payload[slot]["api_key"] = _read_secret(ns, slot, allow_prompt=True)
    if project:
        pb = mr.ProjectModelsOverrideUpdate.model_validate(payload)
        pr = await ctx.call(lambda a: a.models.put_project_models_config(pid, pb))
        return ctx.emit(pr, _project_text(pr))
    sb = mr.SystemModelsConfigUpdate.model_validate(payload)
    sr = await ctx.call(lambda a: a.models.put_system_models_config(sb))
    return ctx.emit(sr, _system_text(sr))


async def _cmd_discover(ctx: cli.AdminCliContext) -> int:
    ns = ctx.ns
    payload: dict[str, Any] = {
        "capability": ns.capability,
        "provider_preset": ns.preset,
        "refresh": bool(ns.refresh),
    }
    if ns.deployment_mode is not None:
        payload["deployment_mode"] = ns.deployment_mode
    if ns.base_url is not None:
        payload["base_url"] = ns.base_url
    if ns.project_id is not None:
        payload["project_id"] = uuid_segment(ns.project_id, label="project_id")
    md.ModelDiscoveryRequest.model_validate(payload)
    if ns.secret_stdin or ns.secret_env is not None:
        _secret_env(ns)
        ctx.require_target()
        payload["api_key"] = _read_secret(ns, str(ns.preset), allow_prompt=False)
    req = md.ModelDiscoveryRequest.model_validate(payload)
    res = await ctx.call(lambda a: a.models.discover_models(req))
    return ctx.emit(res, _discover_text(res))


async def _cmd_test(ctx: cli.AdminCliContext) -> int:
    ns = ctx.ns
    payload: dict[str, Any] = (
        {} if ns.body is None else _parse_body(str(ns.body), secret_stdin=bool(ns.secret_stdin))
    )
    if "capability" in payload and payload["capability"] != ns.capability:
        raise _io.CliUsageError("capability in --body must match --capability")
    payload["capability"] = ns.capability
    if ns.project_id is not None:
        payload["project_id"] = uuid_segment(ns.project_id, label="project_id")
    if ns.query is not None:
        payload["query"] = ns.query
    md.ModelConnectionTestRequest.model_validate(payload)
    if ns.secret_stdin or ns.secret_env is not None:
        _secret_env(ns)
        ctx.require_target()
        payload["api_key"] = _read_secret(ns, str(ns.capability), allow_prompt=False)
    req = md.ModelConnectionTestRequest.model_validate(payload)
    res = await ctx.call(lambda a: a.models.test_model_connection(req))
    return ctx.emit(res, _probe_text(res))


async def _cmd_models(ctx: cli.AdminCliContext) -> int:
    cmd = ctx.ns.subcmd
    if cmd == "show":
        r = await ctx.call(lambda a: a.models.get_system_models_config())
        return ctx.emit(r, _system_text(r))
    if cmd in ("set", "project-set"):
        return await _cmd_set(ctx, project=cmd == "project-set")
    if cmd == "discover":
        return await _cmd_discover(ctx)
    if cmd == "test":
        return await _cmd_test(ctx)
    pid = uuid_segment(ctx.ns.project_id, label="project_id")
    pr = await ctx.call(lambda a: a.models.get_project_models_config(pid))
    return ctx.emit(pr, _project_text(pr))


def register(sub: Any) -> None:
    ms = cli.add_group(sub, "models", fn=_cmd_models, help="Manage Model & Intelligence Registry")
    cli.add_cmd(ms, "show", help="Show system model capability bindings and provider presets")

    p_set = cli.add_cmd(ms, "set", help="Update system model capability bindings (CAS PUT)")
    p_set.add_argument("--body", required=True, help="JSON body {expected_revision, ...}")
    p_set.add_argument("--secret-slot", choices=_SLOTS, default=None)
    p_set.add_argument("--clear-secret", action="append", choices=_SLOTS, default=None)

    p_disc = cli.add_cmd(ms, "discover", help="Dynamically discover models from a provider")
    p_disc.add_argument("--capability", required=True, choices=_SLOTS)
    p_disc.add_argument("--preset", choices=_PRESETS, default="custom")
    p_disc.add_argument("--deployment-mode", choices=_MODES, default=None)
    p_disc.add_argument("--base-url", default=None)
    p_disc.add_argument("--project-id", default=None)
    p_disc.add_argument("--refresh", action="store_true")

    p_test = cli.add_cmd(ms, "test", help="Run a capability-aware live connection probe")
    p_test.add_argument("--capability", required=True, choices=_SLOTS)
    p_test.add_argument("--body", default=None, help="Optional draft binding JSON overrides")
    p_test.add_argument("--project-id", default=None)
    p_test.add_argument("--query", default=None)

    cli.add_cmd(ms, "project-show", "project_id", help="Show project model capability overrides")
    pm_set = cli.add_cmd(
        ms, "project-set", "project_id", help="Update project model capability overrides (CAS PUT)"
    )
    pm_set.add_argument("--body", required=True, help="JSON body {expected_revision, ...}")
    pm_set.add_argument("--secret-slot", choices=_SLOTS, default=None)
    pm_set.add_argument("--clear-secret", action="append", choices=_SLOTS, default=None)

    for p in (p_set, p_disc, p_test, pm_set):
        p.add_argument("--secret-stdin", action="store_true")
        p.add_argument("--secret-env", default=None)
