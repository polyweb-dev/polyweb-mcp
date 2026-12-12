"""End-to-end behavioral tests for ExecutionService, REST, and MCP cache wiring."""

from __future__ import annotations

import json
import logging
import sqlite3
from datetime import UTC, datetime
from decimal import Decimal
from functools import partial
from pathlib import Path
from typing import cast
from uuid import UUID

import httpx
import pytest
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from pydantic import SecretStr

from polyweb.configuration.config import Settings
from polyweb.infrastructure.observability import OtelObservability, use_observability
from polyweb.mcp.server import create_server, shutdown_injected_observability
from polyweb.mcp.tool_errors import McpToolError, tool_error
from polyweb.models import cache as cm
from polyweb.models import contracts as ct
from polyweb.models import observability as om
from polyweb.persistence.sqlite_fast import active_fast_executor
from polyweb.persistence.storage import SQLiteRepository
from polyweb.routers.api import create_app
from polyweb.services.cache_runtime import CacheOnlyMissError
from polyweb.services.execution import ExecutionService
from polyweb.services.execution_cache import ExecutionCacheHost
from polyweb.services.execution_forward import ExecutionForwarder, ExecutionForwardError
from tests.fixtures import a2_execution as a2
from tests.fixtures import auth as ah
from tests.fixtures import execution as ex

_FIN = "SELECT COUNT(*) FROM provider_limit_admissions WHERE state = 'finalized'"


def _priced() -> a2.RecordingAdapter:
    adp, t, d = a2.RecordingAdapter("exa"), datetime.now(UTC), Decimal
    res = [ct.SearchResult(title="G", url="https://a.test/g", snippet="x")]
    op_s, uk = ct.UsageOperation.SEARCH, ct.UnitKind.USD
    su = ct.UsageEvent(provider="exa", operation=op_s, units=d("0.01"), unit_kind=uk, observed_at=t)
    fu = su.model_copy(update={"operation": ct.UsageOperation.FETCH, "units": d("0.02")})

    async def _s(_s: a2.RecordingAdapter, req: ct.SearchRequest) -> ct.SearchResponse:
        return ct.SearchResponse(query=req.query, provider="exa", results=res, usage=su)

    async def _f(_s: a2.RecordingAdapter, req: ct.FetchRequest) -> ct.FetchResponse:
        doc = ct.FetchedDocument(url=req.url, content="Body.", fetched_at=t)
        return ct.FetchResponse(provider="exa", document=doc, usage=fu)

    adp.search_handler, adp.fetch_handler = _s, _f
    return adp


def _cnt(db: Path, sql: str) -> int:
    with sqlite3.connect(db) as conn:
        return int(conn.execute(sql).fetchone()[0])


async def _tool(srv: FastMCP, op: str, req: dict[str, object]) -> dict[str, dict[str, object]]:
    res = await srv.call_tool(op, {"request": req})
    assert isinstance(res, tuple)
    return cast(dict[str, dict[str, object]], res[1])


async def test_execution_service_l1_l3_cache_budget_span_and_shutdown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = await a2.build_execution_world(tmp_path, monkeypatch, provider="exa", limits=True)
    adp, pr = next(iter(w.adapters.values())), _priced()
    adp.search_handler, adp.fetch_handler = pr.search_handler, pr.fetch_handler
    svc, pol, db = w.service, cm.EffectiveCachePolicy(), w.repository.database_path
    assert db is not None
    cdb, ht, md = db.with_name(f"{db.stem}-cache.db"), cm.CacheHitTier, cm.CacheMode
    exp, tp = InMemorySpanExporter(), TracerProvider()
    tp.add_span_processor(SimpleSpanProcessor(exp))
    sr, fr = partial(a2.search_request, w), partial(a2.fetch_request, w)
    run_s = partial(svc.search, attribution=w.project, context=w.context, cache_policy=pol)
    run_f = partial(svc.fetch, attribution=w.project, context=w.context, cache_policy=pol)
    try:
        assert isinstance(svc, ExecutionCacheHost) and svc.cache_service is not None
        svc.start()
        with use_observability(OtelObservability(tp.get_tracer("t"), tp)):
            s1, s2 = await run_s(sr(query="Py?")), await run_s(sr(query="py"))
            assert s1.cache and not s1.cache.cached and s1.cache.tier is ht.MISS
            assert s2.cache and s2.cache.cached and s2.cache.tier is ht.EXACT
            assert s2.cache.estimated_savings_usd and s2.cache.estimated_savings_usd > 0
            assert s2.usage and s2.usage.unit_kind is ct.UnitKind.FREE and s2.usage.units == 0
            assert adp.search_calls == 1 and _cnt(db, _FIN) == 1
            lu = [s for s in exp.get_finished_spans() if s.name == om.TraceSpanName.CACHE_LOOKUP]
            assert (lu[-1].attributes or {})[om.TraceAttribute.CACHE_HIT_TIER] == "exact"
            u = "https://a.test/a"
            f1, f2 = await run_f(fr(url=u)), await run_f(fr(url=u))
            assert f1.cache and not f1.cache.cached and f2.cache and f2.cache.tier is ht.URL
            assert adp.fetch_calls == 1 and _cnt(db, _FIN) == 2
            lv = await run_s(sr(query="py", cache_mode=md.LIVE))
            assert lv.cache and lv.cache.tier is ht.BYPASS
            assert lv.cache.bypass_reason == "cache_mode_live"
            wm = await run_s(sr(query="py", cache_mode=md.CACHED))
            assert wm.cache and wm.cache.cached and adp.search_calls == 2 and _cnt(db, _FIN) == 3
            with pytest.raises(CacheOnlyMissError) as e1:
                await run_s(sr(query="cold", cache_mode=md.CACHED))
            assert e1.value.reason == "cache_miss" and _cnt(db, _FIN) == 3
            with pytest.raises(CacheOnlyMissError) as e2:
                q = sr(query="py", cache_mode=md.CACHED)
                await svc.search(q, attribution=w.project, context=w.context)
            assert e2.value.reason == "cache_disabled"
        off = ExecutionService(repository=w.repository, secret_store=w.store, enable_cache=False)
        assert off.cache_service is None
        await off.aclose()
        await svc.aclose()
        assert active_fast_executor(cdb) is None
        assert _cnt(cdb, "SELECT COUNT(*) FROM cache_events") >= 5
        assert _cnt(db, "SELECT COUNT(*) FROM usage_events WHERE unit_kind = 'FREE'") >= 3
    finally:
        await w.aclose()


async def test_rest_and_mcp_cache_modes_504_and_shutdown(
    tmp_path: Path, auth_secret: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = await SQLiteRepository.open(tmp_path / "rm.db")
    cdb, adp = tmp_path / "rm-cache.db", _priced()
    try:
        app = create_app([adp], repository=repo)
        async with app.router.lifespan_context(app):
            assert app.state.cache is app.state.execution.cache_service and app.state.cache
            svc, tok, pid = await ex.bound_mcp_credentials(repo, [adp], "rest-mcp", monkeypatch)
            tr = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=tr, base_url="http://t") as c:
                post = partial(c.post, headers=ah.auth_headers(tok))
                sb = {"project_id": pid, "query": "FastAPI"}
                fb = {"project_id": pid, "url": "https://a.test/r"}
                r1, r2 = await post("/search", json=sb), await post("/search", json=sb)
                lv = await post("/search", json={**sb, "cache_mode": "live"})
                wm = await post("/search", json={**sb, "cache_mode": "cached"})
                ms = await post("/search", json={**sb, "query": "cold", "cache_mode": "cached"})
                assert not r1.json()["cache"]["cached"] and r2.json()["cache"]["tier"] == "exact"
                assert lv.json()["cache"]["tier"] == "bypass" and wm.json()["cache"]["cached"]
                mb = ms.json()
                assert ms.status_code == 504 and mb["code"] == "cache_only_miss"
                assert (mb["operation"], mb["cache_mode"]) == ("search", "cached")
                assert mb["bypass_reason"] == "cache_miss"
                f1, f2 = await post("/fetch", json=fb), await post("/fetch", json=fb)
                cf = {**fb, "url": "https://a.test/c", "cache_mode": "cached"}
                fm = await post("/fetch", json=cf)
                assert not f1.json()["cache"]["cached"] and f2.json()["cache"]["tier"] == "url"
                assert fm.status_code == 504 and fm.json()["code"] == "cache_only_miss"
                assert fm.json()["operation"] == "fetch"
                assert adp.search_calls == 2 and adp.fetch_calls == 1
        assert app.state.cache is None and active_fast_executor(cdb) is None
        srv = create_server([adp], repository=repo, auth_service=svc, stdio_token=tok)
        tools = {t.name: t.inputSchema["properties"]["request"] for t in await srv.list_tools()}
        for op in ("search", "fetch"):
            assert tools[op]["properties"]["cache_mode"]["enum"] == ["auto", "live", "cached"]
        async with srv._mcp_server.lifespan(srv._mcp_server):
            sq = {"project_id": pid, "query": "MCP"}
            fq = {"project_id": pid, "url": "https://a.test/m"}
            s1, s2 = await _tool(srv, "search", sq), await _tool(srv, "search", sq)
            sl = await _tool(srv, "search", {**sq, "cache_mode": "live"})
            sw = await _tool(srv, "search", {**sq, "cache_mode": "cached"})
            assert not s1["cache"]["cached"] and s2["cache"]["cached"]
            assert sl["cache"]["tier"] == "bypass" and sw["cache"]["cached"]
            with pytest.raises(ToolError) as err:
                await _tool(srv, "search", {**sq, "query": "cold2", "cache_mode": "cached"})
            body = json.loads(str(err.value).split("Error executing tool search: ", 1)[-1])
            assert body["code"] == "cache_only_miss" and body["retryable"] is False
            f1, f2 = await _tool(srv, "fetch", fq), await _tool(srv, "fetch", fq)
            assert not f1["cache"]["cached"] and f2["cache"]["tier"] == "url"
            assert adp.search_calls == 4 and adp.fetch_calls == 2
        assert active_fast_executor(cdb) is None
        await shutdown_injected_observability(srv)
        com, rq = "cache_only_miss", ct.SearchRequest(query="x", cache_mode=cm.CacheMode.CACHED)
        h1 = {"code": com, "operation": "search", "bypass_reason": "cache_miss"}
        h2 = {"code": com, "operation": "fetch", "bypass_reason": "compliance:zdr"}
        for pl, code, retry, want, tier in (
            (h1, com, False, "Cache-only search miss (cached: cache_miss)", "miss"),
            (h2, com, False, "Cache-only fetch miss (cached: compliance:zdr)", "bypass"),
            ({"code": com}, com, False, "Cache-only miss (cached)", "miss"),
            ({"detail": "gw"}, "authority_unavailable", True, "temporarily unavailable", None),
        ):
            tr = httpx.MockTransport(lambda _r, b=pl: httpx.Response(504, json=b))
            async with httpx.AsyncClient(transport=tr, base_url="http://a") as cl:
                fwd = ExecutionForwarder("http://a", client=cl)
                with pytest.raises(ExecutionForwardError) as e:
                    await fwd.search(rq, credential=SecretStr("pw_k"))
            assert isinstance(m := tool_error(e.value), McpToolError) and want in m.failure.detail
            assert (m.failure.code, m.failure.retryable, e.value.cache_hit_tier) == (
                code,
                retry,
                tier,
            )
    finally:
        await repo.close()


async def test_cache_only_miss_traces_and_mcp_forward_log_level(
    tmp_path: Path, auth_secret: str, monkeypatch: pytest.MonkeyPatch, caplog
) -> None:
    repo = await SQLiteRepository.open(tmp_path / "trace-504.db")
    adp, err = _priced(), om.TraceError(type="cache_only_miss", message="cache_only_miss")
    try:
        await ex.allow_full_trace_capture(repo)
        app = create_app([adp], repository=repo)
        async with app.router.lifespan_context(app):
            svc, tok, pid = await ex.bound_mcp_credentials(repo, [adp], "tr504", monkeypatch)
            uid, tr = UUID(pid), httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=tr, base_url="http://t") as c:
                post = partial(c.post, headers=ah.auth_headers(tok))
                rs_b = {"project_id": pid, "query": "cold-q", "cache_mode": "cached"}
                rf_b = {"project_id": pid, "url": "https://a.test/zdr", "cache_mode": "cached"}
                r_s, r_f = (
                    await post("/search", json=rs_b),
                    await post("/fetch", json={**rf_b, "zero_data_retention": True}),
                )
                assert r_s.status_code == 504 and r_f.status_code == 504
                ts = await repo.get_project_trace(r_s.headers["x-trace-id"], project_id=uid)
                tf = await repo.get_project_trace(r_f.headers["x-trace-id"], project_id=uid)
                assert ts and (ts.outcome, ts.error, ts.input, ts.cache_hit_tier) == (
                    om.TraceOutcome.ERROR,
                    err,
                    "cold-q",
                    "miss",
                )
                assert tf and (tf.outcome, tf.error, tf.input, tf.cache_hit_tier) == (
                    om.TraceOutcome.ERROR,
                    err,
                    "https://a.test/zdr",
                    "bypass",
                )
                cfg = Settings(execution_authority_url="http://t")
                monkeypatch.setattr("polyweb.mcp.server.get_settings", lambda: cfg)
                fwd = ExecutionForwarder("http://t", client=c)
                monkeypatch.setattr("polyweb.mcp.server._execution_forwarder", lambda *_: fwd)
                fsrv = create_server([adp], repository=repo, auth_service=svc, stdio_token=tok)
                ms_b = {**rs_b, "query": "mcp-cold"}
                mf_b = {**rf_b, "url": "https://a.test/mzdr", "zero_data_retention": True}
                async with fsrv._mcp_server.lifespan(fsrv._mcp_server):
                    with caplog.at_level(logging.DEBUG, logger="polyweb.mcp.server"):
                        for op, payload in (("search", ms_b), ("fetch", mf_b)):
                            with pytest.raises(ToolError):
                                await _tool(fsrv, op, payload)
                await shutdown_injected_observability(fsrv)
        assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
        assert "category=cache_only_miss" in caplog.text
        sums = await repo.list_project_trace_summaries(project_id=uid, limit=10)
        by_op = {
            s.operation: await repo.get_project_trace(s.trace_id, project_id=uid) for s in sums[:2]
        }
        for op, cname, inp, tier in (
            (om.TraceOperation.SEARCH, "POST /search", "mcp-cold", "miss"),
            (om.TraceOperation.FETCH, "POST /fetch", "https://a.test/mzdr", "bypass"),
        ):
            td = by_op[op]
            assert td and (td.outcome, td.error, td.input, td.cache_hit_tier) == (
                om.TraceOutcome.ERROR,
                err,
                inp,
                tier,
            )
            child = next(sp for sp in td.spans if sp.name == cname)
            assert child.outcome is om.TraceOutcome.ERROR and child.error == err
    finally:
        await repo.close()
