"""Admin CLI commands for system cache config, connection probes, and query classification."""

from __future__ import annotations

from typing import Any, Final

from polyweb.cli import _admin_secrets as sec
from polyweb.cli import _io
from polyweb.cli import admin as cli
from polyweb.models import cache as cm
from polyweb.models import cache_admin as ca
from polyweb.models.usage import UsageWindow
from polyweb.services.admin_client import uuid_segment

_SLOTS: Final = ("qdrant", "embedding", "rerank", "classifier")
_PROJ_SLOTS: Final = ("rerank", "classifier")
_SECRET_FIELDS: Final = frozenset(f"{s}_api_key" for s in _SLOTS)
_TARGETS: Final = tuple(t.value for t in ca.CacheTestTarget)
_EK = ("category", "kind", "query_filter", "pinned_only", "include_expired", "limit", "offset")
_FK = ("category", "tier", "url_prefix", "include_pinned", "expired_only")
_BODY_SEC_ERR: Final = "do not pass *_api_key in --body; use --secret-stdin/--secret-env"


def _parse_cache_body(raw: str, *, secret_stdin: bool) -> dict[str, Any]:
    return sec.parse_secret_free_body(
        raw,
        secret_stdin=secret_stdin,
        has_secret=lambda d: any(k in _SECRET_FIELDS for k in d),
        error_msg=_BODY_SEC_ERR,
    )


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
    ns = ctx.ns
    pid = uuid_segment(ns.project_id, label="project_id") if project else ""
    slot, clears = sec.validate_secret_slot_flags(ns, clear_label=lambda s: f"{s}_api_key")
    payload = _parse_cache_body(str(ns.body), secret_stdin=bool(ns.secret_stdin))
    for c_slot in clears:
        payload[f"clear_{c_slot}_api_key"] = True
    (ca.ProjectCacheModelsUpdate if project else ca.CacheSystemConfigUpdate).model_validate(payload)
    if slot is not None:
        payload[f"{slot}_api_key"] = sec.resolve_secret_after_precheck(
            ctx, ns, slot, allow_prompt=True
        )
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
        {}
        if ns.body is None
        else _parse_cache_body(str(ns.body), secret_stdin=bool(ns.secret_stdin))
    )
    if "target" in payload and payload["target"] != ns.target:
        raise _io.CliUsageError("target in --body must match --target")
    payload["target"] = ns.target
    cls_t = ca.ProjectCacheModelProbeRequest if project else ca.CacheConnectionTestRequest
    cls_t.model_validate(payload)
    if ns.secret_stdin or ns.secret_env is not None:
        slot = "qdrant" if ns.target == "vector_store" else str(ns.target)
        payload[f"{slot}_api_key"] = sec.resolve_secret_after_precheck(
            ctx, ns, slot, allow_prompt=False
        )
    if project:
        pb = ca.ProjectCacheModelProbeRequest.model_validate(payload)
        res = await ctx.call(lambda a: a.system.test_project_cache_model_connection(pid, pb))
    else:
        body = ca.CacheConnectionTestRequest.model_validate(payload)
        res = await ctx.call(lambda a: a.system.test_system_cache_connection(body))
    return ctx.emit(res, _probe_text(res))


async def _cmd_cache_ops(ctx: cli.AdminCliContext) -> int:
    cmd, ns = ctx.ns.subcmd, ctx.ns
    pid = uuid_segment(ns.project, label="project_id") if getattr(ns, "project", None) else None
    if cmd == "metrics":
        wh, win = ns.window_hours, ns.window
        m = await ctx.call(lambda a: a.cache.metrics(pid, window_hours=wh, window=win))
        a = f"lookups={m.total_lookups}  hits={m.total_hits} ({m.hit_rate * 100:.1f}%)"
        b = f"entries={m.storage_entries}  bytes={m.storage_bytes}  save=${m.estimated_savings_usd}"
        return ctx.emit(m, f"{a}  misses={m.total_misses}  bypasses={m.total_bypasses}\n{b}")
    if cmd == "entries":
        epid = uuid_segment(ns.project_id, label="project_id")
        kw = {k: getattr(ns, k) for k in _EK}
        r = await ctx.call(lambda a: a.cache.list_project_entries(epid, **kw))
        it = [
            f"{e.entry_id}  {e.kind}  {e.category.value}  hits={e.hit_count}  {e.label}"
            for e in r.items
        ]
        return ctx.emit(r, "\n".join([f"total: {r.total}", *it]) if it else "no entries")
    raw = {k: v for k in _FK if (v := getattr(ns, k)) is not None}
    flt = ca.CacheInvalidateRequest.model_validate(raw)
    ctx.confirm(f"Purge cache for {'project ' + pid if pid else 'account'}?")
    r = await ctx.call(lambda a: a.cache.purge(pid, filters=flt))
    a = f"purged={r.purged_removed}  expired={r.expired_removed}  evicted={r.evicted_removed}"
    return ctx.emit(r, f"{a}  freed_bytes={r.freed_bytes}  remaining={r.remaining_entries}")


async def _cmd_cache(ctx: cli.AdminCliContext) -> int:
    cmd, ns = ctx.ns.subcmd, ctx.ns
    if cmd in ("metrics", "entries", "purge"):
        return await _cmd_cache_ops(ctx)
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
    sec.add_body_secret_slot_flags(
        p_set,
        slots=_SLOTS,
        body_help="Full JSON body {expected_revision, config} (omitted fields reset to defaults)",
    )
    p_tc = cli.add_cmd(cs, "test-connection", help="Probe one cache subsystem")
    p_tc.add_argument("--target", required=True, choices=_TARGETS)
    p_tc.add_argument("--body", default=None)
    cli.add_cmd(cs, "project-models-get", "project_id", help="Get project cache model overrides")
    pm_set = cli.add_cmd(
        cs, "project-models-set", "project_id", help="Replace project cache model overrides (PUT)"
    )
    sec.add_body_secret_slot_flags(
        pm_set,
        slots=_PROJ_SLOTS,
        body_help="Full JSON {expected_revision, config}; omitted slots reset to inherit/clear",
    )
    pm_tc = cli.add_cmd(cs, "project-models-test", "project_id", help="Probe project cache model")
    pm_tc.add_argument("--target", required=True, choices=_PROJ_SLOTS)
    pm_tc.add_argument("--body", default=None)
    sec.add_secret_input_flags((p_set, p_tc, pm_set, pm_tc))
    p_cl = cli.add_cmd(cs, "classify", "query", help="Classify query volatility and cacheability")
    p_cl.add_argument("--backend", choices=("heuristic", "systemone_http", "gemini"), default=None)
    p_cl.add_argument("--operation", choices=("search", "fetch"), default="search")
    cats = tuple(c.value for c in cm.CacheVolatilityTier)
    pm = cli.add_cmd(cs, "metrics", help="Show cache metrics")
    pm.add_argument("--window-hours", type=_io.positive_int, default=24)
    pm.add_argument("--window", choices=tuple(w.value for w in UsageWindow))
    pe = cli.add_cmd(cs, "entries", "project_id", help="List project cache entries")
    pe.add_argument("--kind", choices=("exact", "document", "all"))
    pe.add_argument("--query-filter")
    pe.add_argument("--limit", type=_io.positive_int, default=50)
    pe.add_argument("--offset", type=int, default=0)
    pp = cli.add_cmd(cs, "purge", help="Purge cache entries")
    pp.add_argument("--tier", choices=tuple(t.value for t in ca.CachePurgeTier))
    pp.add_argument("--url-prefix")
    for p in (pm, pp):
        p.add_argument("--project")
    for p in (pe, pp):
        p.add_argument("--category", choices=cats)
    for f in ("--pinned-only", "--include-expired"):
        pe.add_argument(f, action="store_true")
    for f in ("--include-pinned", "--expired-only"):
        pp.add_argument(f, action="store_true")
