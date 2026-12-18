"""Admin CLI commands for the shared Model & Intelligence Registry."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Final

from polyweb.cli import _admin_secrets as sec
from polyweb.cli import _io
from polyweb.cli import admin as cli
from polyweb.models import model_discovery as md
from polyweb.models import model_registry as mr
from polyweb.services.admin_client import uuid_segment

_SLOTS: Final = mr.CAPABILITY_SLOTS
_PRESETS: Final = tuple(p.id for p in mr.MODEL_PROVIDER_PRESETS)
_MODES: Final = ("cloud", "local", "self_hosted", "custom")
_BODY_SEC_ERR: Final = "do not pass api_key in --body; use --secret-stdin/--secret-env"


def _contains_api_key(node: object) -> bool:
    if isinstance(node, Mapping):
        for k, v in node.items():
            if k == "api_key" or _contains_api_key(v):
                return True
    elif isinstance(node, list):
        return any(_contains_api_key(item) for item in node)
    return False


def _parse_models_body(raw: str, *, secret_stdin: bool) -> dict[str, Any]:
    return sec.parse_secret_free_body(
        raw, secret_stdin=secret_stdin, has_secret=_contains_api_key, error_msg=_BODY_SEC_ERR
    )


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
    ns = ctx.ns
    pid = uuid_segment(ns.project_id, label="project_id") if project else ""
    slot, clears = sec.validate_secret_slot_flags(ns, clear_label=lambda s: f"api_key for {s}")
    payload = _parse_models_body(str(ns.body), secret_stdin=bool(ns.secret_stdin))
    for c_slot in clears:
        _ensure_slot_dict(payload, c_slot, "--clear-secret")["clear_api_key"] = True
    if slot is not None:
        _ensure_slot_dict(payload, slot, "--secret-slot")
    cls_t = mr.ProjectModelsOverrideUpdate if project else mr.SystemModelsConfigUpdate
    cls_t.model_validate(payload)
    if slot is not None:
        payload[slot]["api_key"] = sec.resolve_secret_after_precheck(
            ctx, ns, slot, allow_prompt=True
        )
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
        payload["api_key"] = sec.resolve_secret_after_precheck(
            ctx, ns, str(ns.preset), allow_prompt=False
        )
    req = md.ModelDiscoveryRequest.model_validate(payload)
    res = await ctx.call(lambda a: a.models.discover_models(req))
    return ctx.emit(res, _discover_text(res))


async def _cmd_test(ctx: cli.AdminCliContext) -> int:
    ns = ctx.ns
    payload: dict[str, Any] = (
        {}
        if ns.body is None
        else _parse_models_body(str(ns.body), secret_stdin=bool(ns.secret_stdin))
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
        payload["api_key"] = sec.resolve_secret_after_precheck(
            ctx, ns, str(ns.capability), allow_prompt=False
        )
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


def _register_discovery_and_test(ms: Any) -> tuple[Any, Any]:
    disc_specs: tuple[tuple[str, dict[str, Any]], ...] = (
        ("--capability", {"required": True, "choices": _SLOTS}),
        ("--preset", {"choices": _PRESETS, "default": "custom"}),
        ("--deployment-mode", {"choices": _MODES, "default": None}),
        ("--base-url", {"default": None}),
        ("--project-id", {"default": None}),
        ("--refresh", {"action": "store_true"}),
    )
    p_disc = cli.add_cmd(ms, "discover", help="Dynamically discover models from a provider")
    for flag, kw in disc_specs:
        p_disc.add_argument(flag, **kw)
    test_specs: tuple[tuple[str, dict[str, Any]], ...] = (
        ("--capability", {"required": True, "choices": _SLOTS}),
        ("--body", {"default": None, "help": "Optional draft binding JSON overrides"}),
        ("--project-id", {"default": None}),
        ("--query", {"default": None}),
    )
    p_test = cli.add_cmd(ms, "test", help="Run a capability-aware live connection probe")
    for flag, kw in test_specs:
        p_test.add_argument(flag, **kw)
    return p_disc, p_test


def register(sub: Any) -> None:
    ms = cli.add_group(sub, "models", fn=_cmd_models, help="Manage Model & Intelligence Registry")
    cli.add_cmd(ms, "show", help="Show system model capability bindings and provider presets")
    p_set = cli.add_cmd(ms, "set", help="Update system model capability bindings (CAS PUT)")
    sec.add_body_secret_slot_flags(
        p_set, slots=_SLOTS, body_help="JSON body {expected_revision, ...}"
    )
    p_disc, p_test = _register_discovery_and_test(ms)
    cli.add_cmd(ms, "project-show", "project_id", help="Show project model capability overrides")
    pm_set = cli.add_cmd(
        ms, "project-set", "project_id", help="Update project model capability overrides (CAS PUT)"
    )
    sec.add_body_secret_slot_flags(
        pm_set, slots=_SLOTS, body_help="JSON body {expected_revision, ...}"
    )
    sec.add_secret_input_flags((p_set, p_disc, p_test, pm_set))
