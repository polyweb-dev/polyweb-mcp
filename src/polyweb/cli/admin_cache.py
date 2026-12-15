"""Admin CLI commands for system cache config, connection probes, and query classification."""

from __future__ import annotations

import argparse
import os
from typing import Any, Final

from pydantic import SecretStr

from polyweb.cli import _io
from polyweb.cli import admin as cli
from polyweb.models import cache_admin as ca
from polyweb.services.admin_client import uuid_segment

_SLOTS: Final = ("qdrant", "embedding", "rerank", "classifier")
_PROJ_SLOTS: Final = ("rerank", "classifier")
_SECRET_FIELDS: Final = frozenset(f"{s}_api_key" for s in _SLOTS)
_TARGETS: Final = tuple(t.value for t in ca.CacheTestTarget)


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
    if any(k in _SECRET_FIELDS for k in data):
        raise _io.CliUsageError("do not pass *_api_key in --body; use --secret-stdin/--secret-env")
    return data


def _read_secret(ns: argparse.Namespace, slot: str, *, allow_prompt: bool) -> SecretStr:
    ev, st = _secret_env(ns), bool(ns.secret_stdin)
    raw = _io.read_secret_input(
        label=f"{slot} API key", from_stdin=st, env_var=ev, allow_prompt=allow_prompt and ev is None
    )
    return SecretStr(raw)


def _config_text(r: ca.CacheSystemConfigResponse) -> str:
    c, s = r.config, r.secrets
    rows = [
        f"revision: {r.revision}  backend={c.backend.value}  retrieval={c.retrieval_mode.value}",
        f"embedding: {c.embedding_backend.value}  model={c.embedding_model or '-'}"
        f"  dims={c.embedding_dimensions}",
        f"rerank: {c.rerank_backend.value}  model={c.rerank_model or '-'}",
        f"classifier: {c.classifier_backend.value}  model={c.classifier_model or '-'}"
        f"  url={c.classifier_base_url or '-'}",
        f"secrets: qdrant={s.qdrant_configured}  embedding={s.embedding_configured}"
        f"  rerank={s.rerank_configured}  classifier={s.classifier_configured}",
    ]
    if r.embedding_fingerprint:
        rows.append(f"embedding_fingerprint: {r.embedding_fingerprint}")
    if r.effective_qdrant_collection:
        rows.append(f"effective_qdrant_collection: {r.effective_qdrant_collection}")
    if r.namespace_reset_notice:
        rows.append("namespace_reset_notice: True")
    return "\n".join(rows)


def _proj_models_text(r: ca.ProjectCacheModelsResponse) -> str:
    c, d, s = r.config, r.system_defaults, r.secrets
    rb = c.rerank_backend.value if c.rerank_backend else f"inherit({d.rerank_backend.value})"
    cb_v = c.classifier_backend
    cb = cb_v.value if cb_v else f"inherit({d.classifier_backend.value})"
    r_l = f"rerank: {rb}  model={c.rerank_model or '-'}  secret={s.rerank_configured}"
    c_l = f"classifier: {cb}  model={c.classifier_model or '-'}  secret={s.classifier_configured}"
    return f"project: {r.project_id}  revision={r.revision}\n{r_l}\n{c_l}"


def _probe_text(r: ca.CacheConnectionTestResponse) -> str:
    st = "ok" if r.ok else "failed"
    dims = ""
    if r.detected_dimensions is not None or r.configured_dimensions is not None:
        m = " [mismatch]" if r.dimension_mismatch else ""
        dims = f"  dims={r.detected_dimensions}/{r.configured_dimensions}{m}"
    return f"{r.target.value}: {st}  latency={r.latency_ms}ms{dims}  detail={r.detail}"


def _classify_text(r: ca.CacheClassifyResponse) -> str:
    sub = f"/{r.sub_category}" if r.sub_category else ""
    mdl = f"  model={r.model}" if r.model else ""
    ms = f"  inference={r.inference_ms}ms" if r.inference_ms is not None else ""
    a = f"{r.category.value}{sub}  cacheable={r.cacheable}  ttl={r.recommended_ttl_seconds}s"
    return f"{a}  confidence={r.confidence}  source={r.source.value}{mdl}{ms}\n{r.reason}"


async def _cmd_config_set(ctx: cli.AdminCliContext, *, project: bool = False) -> int:
    ns, slot, clears = ctx.ns, ctx.ns.secret_slot, list(ctx.ns.clear_secret or ())
    pid = uuid_segment(ns.project_id, label="project_id") if project else ""
    if (ns.secret_stdin or ns.secret_env is not None) and slot is None:
        raise _io.CliUsageError("--secret-stdin and --secret-env require --secret-slot")
    if slot is not None and slot in clears:
        raise _io.CliUsageError(f"cannot both set and clear {slot}_api_key")
    payload = _parse_body(str(ns.body), secret_stdin=bool(ns.secret_stdin))
    for c_slot in clears:
        payload[f"clear_{c_slot}_api_key"] = True
    (ca.ProjectCacheModelsUpdate if project else ca.CacheSystemConfigUpdate).model_validate(payload)
    if slot is not None:
        _secret_env(ns)
        ctx.require_target()
        payload[f"{slot}_api_key"] = _read_secret(ns, slot, allow_prompt=True)
    if project:
        pb = ca.ProjectCacheModelsUpdate.model_validate(payload)
        pr = await ctx.call(lambda a: a.system.put_project_cache_models(pid, pb))
        return ctx.emit(pr, _proj_models_text(pr))
    body = ca.CacheSystemConfigUpdate.model_validate(payload)
    res = await ctx.call(lambda a: a.system.put_system_cache_config(body))
    return ctx.emit(res, _config_text(res))


async def _cmd_test_connection(ctx: cli.AdminCliContext, *, project: bool = False) -> int:
    ns, pid = ctx.ns, uuid_segment(ctx.ns.project_id, label="project_id") if project else ""
    payload: dict[str, Any] = (
        {} if ns.body is None else _parse_body(str(ns.body), secret_stdin=bool(ns.secret_stdin))
    )
    if "target" in payload and payload["target"] != ns.target:
        raise _io.CliUsageError("target in --body must match --target")
    payload["target"] = ns.target
    cls_t = ca.ProjectCacheModelProbeRequest if project else ca.CacheConnectionTestRequest
    cls_t.model_validate(payload)
    if ns.secret_stdin or ns.secret_env is not None:
        _secret_env(ns)
        ctx.require_target()
        slot = "qdrant" if ns.target == "vector_store" else str(ns.target)
        payload[f"{slot}_api_key"] = _read_secret(ns, slot, allow_prompt=False)
    if project:
        pb = ca.ProjectCacheModelProbeRequest.model_validate(payload)
        res = await ctx.call(lambda a: a.system.test_project_cache_model_connection(pid, pb))
    else:
        body = ca.CacheConnectionTestRequest.model_validate(payload)
        res = await ctx.call(lambda a: a.system.test_system_cache_connection(body))
    return ctx.emit(res, _probe_text(res))


async def _cmd_cache(ctx: cli.AdminCliContext) -> int:
    cmd, ns = ctx.ns.subcmd, ctx.ns
    if cmd == "config-get":
        return ctx.emit(
            r := await ctx.call(lambda a: a.system.get_system_cache_config()), _config_text(r)
        )
    if cmd == "project-models-get":
        pid = uuid_segment(ns.project_id, label="project_id")
        pr = await ctx.call(lambda a: a.system.get_project_cache_models(pid))
        return ctx.emit(pr, _proj_models_text(pr))
    if cmd in ("config-set", "project-models-set"):
        return await _cmd_config_set(ctx, project=cmd == "project-models-set")
    if cmd in ("test-connection", "project-models-test"):
        return await _cmd_test_connection(ctx, project=cmd == "project-models-test")
    req = ca.CacheClassifyRequest.model_validate(
        {"query": ns.query, "backend": ns.backend, "operation": ns.operation}
    )
    out = await ctx.call(lambda a: a.system.classify_system_cache_query(req))
    return ctx.emit(out, _classify_text(out))


def register(sub: Any) -> None:
    cs = cli.add_group(sub, "cache", fn=_cmd_cache, help="Manage system cache configuration")
    cli.add_cmd(cs, "config-get", help="Get system cache configuration and vault slot flags")
    p_set = cli.add_cmd(cs, "config-set", help="Replace system cache configuration (full PUT)")
    p_set.add_argument(
        "--body",
        required=True,
        help="Full JSON body {expected_revision, config} (omitted fields reset to defaults)",
    )
    p_set.add_argument("--secret-slot", choices=_SLOTS, default=None)
    p_set.add_argument("--clear-secret", action="append", choices=_SLOTS, default=None)
    p_tc = cli.add_cmd(cs, "test-connection", help="Probe one cache subsystem")
    p_tc.add_argument("--target", required=True, choices=_TARGETS)
    p_tc.add_argument("--body", default=None)
    cli.add_cmd(cs, "project-models-get", "project_id", help="Get project cache model overrides")
    pm_set = cli.add_cmd(
        cs, "project-models-set", "project_id", help="Replace project cache model overrides (PUT)"
    )
    pm_set.add_argument(
        "--body",
        required=True,
        help="Full JSON body {expected_revision, config}; omitted slots reset to inherit/clear",
    )
    pm_set.add_argument("--secret-slot", choices=_PROJ_SLOTS, default=None)
    pm_set.add_argument("--clear-secret", action="append", choices=_PROJ_SLOTS, default=None)
    pm_tc = cli.add_cmd(cs, "project-models-test", "project_id", help="Probe project cache model")
    pm_tc.add_argument("--target", required=True, choices=_PROJ_SLOTS)
    pm_tc.add_argument("--body", default=None)
    for p in (p_set, p_tc, pm_set, pm_tc):
        p.add_argument("--secret-stdin", action="store_true")
        p.add_argument("--secret-env", default=None)
    p_cl = cli.add_cmd(cs, "classify", "query", help="Classify query volatility and cacheability")
    p_cl.add_argument("--backend", choices=("heuristic", "systemone_http"), default=None)
    p_cl.add_argument("--operation", choices=("search", "fetch"), default="search")
