#!/usr/bin/env python3
"""Parallel load-test runner against a rootless Docker Polyweb + provider-mock stack.

Sends hundreds of requests in parallel across multiple projects (alpha and beta),
users, project API keys, routing modes (require, auto, fanout), operations
(search, fetch), and transports (REST and MCP Streamable HTTP), using unique
randomized queries and URLs on every request so results cannot overfit to
repeated mock inputs.

Measures end-to-end wall latency, provider latency (hydrated from persisted
``trace_spans`` by ``X-Trace-Id`` and ``usage.latency_ms``), Polyweb added
latency (``wall_ms - provider_ms`` and ``server_ms - provider_ms``),
throughput, HTTP status distributions, DB-growth invariance, and container
resource utilization.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import subprocess
import sys
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client


def percentile(sorted_values: Sequence[float], pct: float) -> float:
    """Linear-interpolation percentile matching tests.fixtures.latency."""

    if not sorted_values:
        return 0.0
    if len(sorted_values) == 1:
        return float(sorted_values[0])
    rank = (len(sorted_values) - 1) * (pct / 100.0)
    low = int(rank)
    high = min(low + 1, len(sorted_values) - 1)
    frac = rank - low
    return float(sorted_values[low] + (sorted_values[high] - sorted_values[low]) * frac)


@dataclass(frozen=True)
class Sample:
    ok: bool
    status: str
    wall_ms: float
    provider_ms: float | None
    added_ms: float | None
    server_added_ms: float | None = None
    trace_id: str | None = None
    provider: str | None = None
    error: str = ""


@dataclass(frozen=True)
class ScenarioResult:
    name: str
    total: int
    concurrency: int
    elapsed_s: float
    ok_count: int
    status_counts: dict[str, int]
    wall_stats: dict[str, float]
    provider_stats: dict[str, float]
    added_stats: dict[str, float]
    server_added_stats: dict[str, float]
    rps: float
    sample_errors: list[str]
    samples: tuple[Sample, ...] = ()
    mcp_window: tuple[str, str] | None = None


def _stats(values: Sequence[float]) -> dict[str, float]:
    ordered = sorted(values)
    if not ordered:
        return {"mean": 0.0, "p50": 0.0, "p90": 0.0, "p95": 0.0, "p99": 0.0, "max": 0.0}
    return {
        "mean": round(sum(ordered) / len(ordered), 2),
        "p50": round(percentile(ordered, 50.0), 2),
        "p90": round(percentile(ordered, 90.0), 2),
        "p95": round(percentile(ordered, 95.0), 2),
        "p99": round(percentile(ordered, 99.0), 2),
        "max": round(ordered[-1], 2),
    }


def _summarize(
    name: str,
    *,
    total: int,
    concurrency: int,
    elapsed: float,
    samples: Sequence[Sample],
) -> ScenarioResult:
    ok_samples = [s for s in samples if s.ok]
    counts = Counter(s.status for s in samples)
    walls = [s.wall_ms for s in ok_samples]
    provs = [s.provider_ms for s in ok_samples if s.provider_ms is not None]
    added = [s.added_ms for s in ok_samples if s.added_ms is not None]
    srv_added = [s.server_added_ms for s in ok_samples if s.server_added_ms is not None]
    errors = [s.error for s in samples if not s.ok and s.error][:5]
    return ScenarioResult(
        name=name,
        total=total,
        concurrency=concurrency,
        elapsed_s=round(elapsed, 3),
        ok_count=len(ok_samples),
        status_counts=dict(counts),
        wall_stats=_stats(walls),
        provider_stats=_stats(provs),
        added_stats=_stats(added),
        server_added_stats=_stats(srv_added),
        rps=round(len(ok_samples) / elapsed, 1),
        sample_errors=errors,
        samples=tuple(samples),
    )


async def run_wave(
    name: str,
    *,
    total: int,
    concurrency: int,
    make_call: Callable[[int], Awaitable[Sample]],
    warmup: int = 5,
    ramp_ms: float = 0.0,
) -> ScenarioResult:
    """Execute ``warmup`` priming requests, then ``total`` at ``concurrency``."""

    for idx in range(warmup):
        await make_call(-idx - 1)

    samples: list[Sample] = []
    if ramp_ms > 0 and concurrency > 1:
        next_idx = 0
        step_s = (ramp_ms / 1000.0) / concurrency

        async def _ramped_worker(slot: int) -> None:
            nonlocal next_idx
            await asyncio.sleep(slot * step_s)
            while True:
                if next_idx >= total:
                    return
                idx = next_idx
                next_idx += 1
                samples.append(await make_call(idx))

        t0 = time.perf_counter()
        await asyncio.gather(*(_ramped_worker(slot) for slot in range(concurrency)))
        elapsed = max(time.perf_counter() - t0, 1e-6)
        return _summarize(
            name, total=total, concurrency=concurrency, elapsed=elapsed, samples=samples
        )

    sem = asyncio.Semaphore(concurrency)

    async def _worker(idx: int) -> None:
        async with sem:
            samples.append(await make_call(idx))

    t0 = time.perf_counter()
    await asyncio.gather(*(_worker(i) for i in range(total)))
    elapsed = max(time.perf_counter() - t0, 1e-6)
    return _summarize(name, total=total, concurrency=concurrency, elapsed=elapsed, samples=samples)


def _extract_provider_ms(body: dict[str, Any]) -> float | None:
    usage = body.get("usage")
    if isinstance(usage, dict) and isinstance(usage.get("latency_ms"), (int, float)):
        return float(usage["latency_ms"])
    waterfall = body.get("waterfall")
    if isinstance(waterfall, list) and waterfall:
        latencies = [
            float(item["latency_ms"])
            for item in waterfall
            if isinstance(item, dict) and isinstance(item.get("latency_ms"), (int, float))
        ]
        if latencies:
            # Fanout legs execute concurrently; max leg latency is the upstream critical path.
            return max(latencies)
    return None


async def _direct_mock_call(
    client: httpx.AsyncClient,
    *,
    tavily_key: str,
    idx: int,
) -> Sample:
    t0 = time.perf_counter()
    try:
        resp = await client.post(
            "/search",
            headers={
                "Host": "api.tavily.com",
                "Authorization": f"Bearer {tavily_key}",
            },
            json={"query": f"direct mock benchmark query {idx} {uuid4().hex[:10]}"},
        )
        wall_ms = (time.perf_counter() - t0) * 1000.0
        ok = resp.status_code == 200
        return Sample(
            ok=ok,
            status=str(resp.status_code),
            wall_ms=wall_ms,
            provider_ms=wall_ms if ok else None,
            added_ms=0.0 if ok else None,
            server_added_ms=0.0 if ok else None,
            provider="tavily",
            error="" if ok else resp.text[:200],
        )
    except Exception as exc:
        return Sample(
            ok=False,
            status=type(exc).__name__,
            wall_ms=(time.perf_counter() - t0) * 1000.0,
            provider_ms=None,
            added_ms=None,
            error=str(exc)[:200],
        )


async def _rest_call(
    client: httpx.AsyncClient,
    *,
    path: str,
    headers: dict[str, str],
    payload: dict[str, Any],
) -> Sample:
    t0 = time.perf_counter()
    try:
        resp = await client.post(path, headers=headers, json=payload)
        wall_ms = (time.perf_counter() - t0) * 1000.0
        trace_id = resp.headers.get("x-trace-id")
        if resp.status_code == 200:
            body = resp.json()
            prov_ms = _extract_provider_ms(body)
            added_ms = max(0.0, wall_ms - prov_ms) if prov_ms is not None else None
            return Sample(
                ok=True,
                status="200",
                wall_ms=wall_ms,
                provider_ms=prov_ms,
                added_ms=added_ms,
                trace_id=trace_id,
                provider=body.get("provider"),
            )
        return Sample(
            ok=False,
            status=str(resp.status_code),
            wall_ms=wall_ms,
            provider_ms=None,
            added_ms=None,
            trace_id=trace_id,
            error=resp.text[:240],
        )
    except Exception as exc:
        return Sample(
            ok=False,
            status=type(exc).__name__,
            wall_ms=(time.perf_counter() - t0) * 1000.0,
            provider_ms=None,
            added_ms=None,
            error=str(exc)[:240],
        )


async def _run_mcp_wave(
    name: str,
    *,
    mcp_url: str,
    api_keys: Sequence[str],
    project_id: str,
    providers: Sequence[str],
    total: int,
    concurrency: int,
    sessions: int = 8,
) -> ScenarioResult:
    """Drive concurrent MCP tool calls over Streamable HTTP sessions."""

    session_count = min(sessions, max(1, concurrency))
    limits = httpx.Limits(max_connections=max(200, concurrency * 2), max_keepalive_connections=100)
    sem = asyncio.Semaphore(concurrency)
    samples: list[Sample] = []

    async def _run_session_slice(slot: int, indices: Sequence[int]) -> None:
        key = api_keys[slot % len(api_keys)]
        async with (
            httpx.AsyncClient(
                headers={"Authorization": f"Bearer {key}"},
                limits=limits,
                timeout=httpx.Timeout(30.0),
            ) as http_client,
            streamable_http_client(mcp_url, http_client=http_client) as (
                read_stream,
                write_stream,
                _get_session_id,
            ),
            ClientSession(read_stream, write_stream) as session,
        ):
            await session.initialize()
            await session.call_tool(
                "search",
                {
                    "request": {
                        "project_id": project_id,
                        "query": f"mcp warmup {slot} {uuid4().hex[:8]}",
                        "routing": {"mode": "require", "providers": [providers[0]]},
                    }
                },
            )

            async def _one(idx: int) -> None:
                prov = providers[idx % len(providers)]
                req = {
                    "project_id": project_id,
                    "query": f"mcp parallel load query {idx} {uuid4().hex[:10]}",
                    "routing": {"mode": "require", "providers": [prov]},
                }
                async with sem:
                    t0 = time.perf_counter()
                    try:
                        result = await session.call_tool("search", {"request": req})
                        wall_ms = (time.perf_counter() - t0) * 1000.0
                        if result.isError:
                            samples.append(
                                Sample(
                                    ok=False,
                                    status="mcp_error",
                                    wall_ms=wall_ms,
                                    provider_ms=None,
                                    added_ms=None,
                                    error=str(result.content)[:200],
                                )
                            )
                        else:
                            prov_ms = None
                            if result.structuredContent and isinstance(
                                result.structuredContent, dict
                            ):
                                prov_ms = _extract_provider_ms(result.structuredContent)
                            elif result.content:
                                first = getattr(result.content[0], "text", None)
                                if isinstance(first, str):
                                    try:
                                        prov_ms = _extract_provider_ms(json.loads(first))
                                    except Exception:
                                        prov_ms = None
                            added_ms = max(0.0, wall_ms - prov_ms) if prov_ms is not None else None
                            samples.append(
                                Sample(
                                    ok=True,
                                    status="200",
                                    wall_ms=wall_ms,
                                    provider_ms=prov_ms,
                                    added_ms=added_ms,
                                    provider=prov,
                                )
                            )
                    except Exception as exc:
                        samples.append(
                            Sample(
                                ok=False,
                                status=type(exc).__name__,
                                wall_ms=(time.perf_counter() - t0) * 1000.0,
                                provider_ms=None,
                                added_ms=None,
                                error=str(exc)[:200],
                            )
                        )

            await asyncio.gather(*(_one(i) for i in indices))

    buckets: list[list[int]] = [[] for _ in range(session_count)]
    for i in range(total):
        buckets[i % session_count].append(i)

    wave_start_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%f+00:00")
    t0 = time.perf_counter()
    await asyncio.gather(*(_run_session_slice(slot, idxs) for slot, idxs in enumerate(buckets)))
    elapsed = max(time.perf_counter() - t0, 1e-6)
    wave_end_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%f+00:00")
    res = _summarize(name, total=total, concurrency=concurrency, elapsed=elapsed, samples=samples)
    return replace(res, mcp_window=(wave_start_iso, wave_end_iso))


def _hydrate_trace_timings(
    stack_script: Path, results: Sequence[ScenarioResult]
) -> tuple[list[ScenarioResult], dict[str, int]]:
    """Query container SQLite ``trace_spans`` for exact server & provider durations."""

    trace_ids = sorted(
        {s.trace_id for r in results for s in r.samples if s.ok and s.trace_id is not None}
    )
    mcp_windows = {r.name: list(r.mcp_window) for r in results if r.mcp_window is not None}
    if not stack_script.exists():
        return list(results), {}

    py_code = """
import json, sqlite3, sys
req = json.loads(sys.stdin.read())
ids = req['trace_ids']
mcp_windows = req['mcp_windows']
conn = sqlite3.connect('/data/polyweb.mock-dev.db', timeout=15.0)
timings = {}
chunk = 500
for idx in range(0, len(ids), chunk):
    part = ids[idx:idx + chunk]
    ph = ','.join('?' for _ in part)
    rows = conn.execute(
        f'''
        SELECT trace_id,
               MAX(CASE WHEN parent_span_id IS NULL THEN duration_ms END) AS root_ms,
               MAX(CASE WHEN name = 'polyweb.provider' THEN duration_ms END) AS max_prov_ms,
               SUM(CASE WHEN name = 'polyweb.provider' THEN duration_ms END) AS sum_prov_ms,
               COUNT(CASE WHEN name = 'polyweb.provider' THEN 1 END) AS prov_count
        FROM trace_spans
        WHERE trace_id IN ({ph})
        GROUP BY trace_id
        ''',
        part,
    ).fetchall()
    for tid, root_ms, max_p, sum_p, cnt in rows:
        prov_ms = max_p if (cnt or 0) > 1 else sum_p
        timings[tid] = [root_ms, prov_ms]
mcp_timings = {}
for name, (start_iso, end_iso) in mcp_windows.items():
    rows = conn.execute(
        '''
        SELECT r.duration_ms,
               MAX(CASE WHEN c.name = 'polyweb.provider' THEN c.duration_ms END) AS prov_ms
        FROM trace_spans r
        JOIN trace_spans c ON c.trace_id = r.trace_id
        WHERE r.parent_span_id IS NULL
          AND r.name = 'mcp search'
          AND r.started_at >= ?
          AND r.started_at <= ?
        GROUP BY r.trace_id
        ''',
        (start_iso, end_iso),
    ).fetchall()
    mcp_timings[name] = [[root_ms, prov_ms] for root_ms, prov_ms in rows if prov_ms is not None]
counts = {}
for table in (
    'trace_spans', 'usage_events', 'provider_limit_admissions',
    'provider_rate_attempts', 'execution_dispatches', 'provider_health',
):
    counts[table] = int(conn.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0])
conn.close()
print(json.dumps({'timings': timings, 'mcp_timings': mcp_timings, 'counts': counts}))
"""
    proc = subprocess.run(
        ["bash", str(stack_script), "exec-api", "uv", "run", "--no-sync", "python", "-c", py_code],
        input=json.dumps({"trace_ids": trace_ids, "mcp_windows": mcp_windows}),
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        return list(results), {}
    payload = json.loads(proc.stdout.strip().splitlines()[-1])
    timings: dict[str, list[float | None]] = payload.get("timings", {})
    mcp_timings: dict[str, list[list[float]]] = payload.get("mcp_timings", {})
    table_counts: dict[str, int] = payload.get("counts", {})

    hydrated: list[ScenarioResult] = []
    for res in results:
        if res.mcp_window is not None and res.name in mcp_timings and mcp_timings[res.name]:
            pairs = mcp_timings[res.name]
            provs = [float(p) for _, p in pairs]
            srv_adds = [max(0.0, float(r_ms) - float(p)) for r_ms, p in pairs]
            # Approximate client added latency using median provider duration for MCP wave.
            med_prov = percentile(sorted(provs), 50.0)
            added = [max(0.0, s.wall_ms - med_prov) for s in res.samples if s.ok]
            hydrated.append(
                replace(
                    res,
                    provider_stats=_stats(provs),
                    added_stats=_stats(added),
                    server_added_stats=_stats(srv_adds),
                )
            )
            continue
        if not any(s.trace_id for s in res.samples):
            hydrated.append(res)
            continue
        updated_samples: list[Sample] = []
        for s in res.samples:
            if s.ok and s.trace_id and s.trace_id in timings:
                root_ms, prov_ms = timings[s.trace_id]
                eff_prov = float(prov_ms) if prov_ms is not None else s.provider_ms
                eff_added = max(0.0, s.wall_ms - eff_prov) if eff_prov is not None else s.added_ms
                srv_added = (
                    max(0.0, float(root_ms) - eff_prov)
                    if root_ms is not None and eff_prov is not None
                    else None
                )
                updated_samples.append(
                    replace(
                        s,
                        provider_ms=eff_prov,
                        added_ms=eff_added,
                        server_added_ms=srv_added,
                    )
                )
            else:
                updated_samples.append(s)
        hydrated.append(
            _summarize(
                res.name,
                total=res.total,
                concurrency=res.concurrency,
                elapsed=res.elapsed_s,
                samples=updated_samples,
            )
        )
    return hydrated, table_counts


def _capture_docker_stats(stack_script: Path) -> str:
    if not stack_script.exists():
        return ""
    out: list[str] = []
    for cmd in ("verify-limits", "stats"):
        proc = subprocess.run(
            ["bash", str(stack_script), cmd],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.stdout.strip():
            out.append(proc.stdout.strip())
    return "\n\n".join(out)


def _format_markdown(
    results: Sequence[ScenarioResult],
    *,
    label: str,
    docker_info: str,
    table_counts: dict[str, int],
) -> str:
    header = (
        "| scenario | total | conc | ok | rps | wall p50 | wall p95 "
        "| wall p99 | prov p95 | added p50 | added p95 | srv-add p95 | statuses |"
    )
    lines = [
        f"# Load test report ({label})",
        "",
        header,
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|",
    ]
    for r in results:
        statuses = ", ".join(f"{k}:{v}" for k, v in sorted(r.status_counts.items()))
        lines.append(
            f"| {r.name} | {r.total} | {r.concurrency} | {r.ok_count}/{r.total} | "
            f"{r.rps:.1f} | {r.wall_stats['p50']:.2f} | {r.wall_stats['p95']:.2f} | "
            f"{r.wall_stats['p99']:.2f} | {r.provider_stats['p95']:.2f} | "
            f"{r.added_stats['p50']:.2f} | {r.added_stats['p95']:.2f} | "
            f"{r.server_added_stats['p95']:.2f} | {statuses} |"
        )
    if any(r.sample_errors for r in results):
        lines += ["", "## Sample errors"]
        for r in results:
            if r.sample_errors:
                lines.append(f"- **{r.name}**: `{r.sample_errors[0]}`")
    if table_counts:
        lines += ["", "## Final SQLite row counts (DB-growth verification)"]
        for table, count in sorted(table_counts.items()):
            lines.append(f"- `{table}`: **{count:,}** rows")
    if docker_info:
        lines += ["", "## Container limits and resource usage", "```text", docker_info, "```"]
    return "\n".join(lines) + "\n"


async def _set_mock_latency(mock: httpx.AsyncClient, ms: float, jitter_ms: float = 0.0) -> None:
    if ms <= 0:
        resp = await mock.delete("/_mock/faults", params={"kind": "latency"})
        resp.raise_for_status()
        return
    resp = await mock.put(
        "/_mock/latency",
        json={"provider": "*", "ms": ms, "jitter_ms": jitter_ms, "operation": "*"},
    )
    resp.raise_for_status()


async def _run_parallel_zero_delay_waves(
    api: httpx.AsyncClient,
    *,
    alpha_pid: str,
    jwt_headers: Sequence[dict[str, str]],
    alpha_keys: Sequence[dict[str, str]],
    providers: Sequence[str],
    fetch_providers: Sequence[str],
    concurrencies: Sequence[int],
    requests_per_wave: int,
    mixed_search: Callable[[int, str], Awaitable[Sample]],
) -> list[ScenarioResult]:
    out: list[ScenarioResult] = []
    for conc in concurrencies:
        total = max(requests_per_wave, conc * 2)
        out.append(
            await run_wave(
                f"rest-mixed search require c={conc}",
                total=total,
                concurrency=conc,
                make_call=lambda i, _c=conc: mixed_search(i, f"req-c{_c}"),
            )
        )
        if conc > 50:
            continue
        out.append(
            await run_wave(
                f"rest-mixed search auto c={conc}",
                total=total,
                concurrency=conc,
                make_call=lambda i, _c=conc: _rest_call(
                    api,
                    path="/search",
                    headers=(
                        jwt_headers[i % len(jwt_headers)]
                        if i % 2 == 0
                        else alpha_keys[i % len(alpha_keys)]
                    ),
                    payload={
                        "project_id": alpha_pid,
                        "query": f"parallel auto c{_c} req{i} {uuid4().hex[:10]}",
                    },
                ),
            )
        )
        out.append(
            await run_wave(
                f"rest-mixed fetch require c={conc}",
                total=total,
                concurrency=conc,
                make_call=lambda i, _c=conc: _rest_call(
                    api,
                    path="/fetch",
                    headers=alpha_keys[i % len(alpha_keys)],
                    payload={
                        "project_id": alpha_pid,
                        "url": f"https://fetch-c{_c}-{i}-{uuid4().hex[:8]}.example.org/p/{i}",
                        "routing": {
                            "mode": "require",
                            "providers": [fetch_providers[i % len(fetch_providers)]],
                        },
                    },
                ),
            )
        )
        if len(providers) >= 2:
            pair = list(providers[:2])
            out.append(
                await run_wave(
                    f"rest-jwt search fanout c={conc}",
                    total=max(100, conc * 2),
                    concurrency=conc,
                    make_call=lambda i, _c=conc, _pair=pair: _rest_call(
                        api,
                        path="/search",
                        headers=jwt_headers[i % len(jwt_headers)],
                        payload={
                            "project_id": alpha_pid,
                            "query": f"parallel fanout c{_c} req{i} {uuid4().hex[:10]}",
                            "fanout": True,
                            "routing": {"mode": "fanout", "providers": _pair},
                        },
                    ),
                )
            )
    return out


async def _run_delayed_and_mcp_waves(
    mock: httpx.AsyncClient,
    *,
    manifest: dict[str, Any],
    providers: Sequence[str],
    max_conc: int,
    upstream_delay_ms: float,
    include_mcp: bool,
    mixed_search: Callable[[int, str], Awaitable[Sample]],
) -> list[ScenarioResult]:
    out: list[ScenarioResult] = []
    if upstream_delay_ms > 0:
        try:
            for conc in (100, 200):
                if conc > max_conc:
                    continue
                # Match realistic web-search latency scaled so steady-state arrival
                # stays at ~40 RPS while holding 100 or 200 concurrent requests in flight.
                wave_delay_ms = max(upstream_delay_ms, conc * 25.0)
                await _set_mock_latency(mock, wave_delay_ms, jitter_ms=25.0)
                out.append(
                    await run_wave(
                        f"rest-mixed upstream-{int(wave_delay_ms)}ms search c={conc}",
                        total=conc * 2,
                        concurrency=conc,
                        warmup=4,
                        ramp_ms=wave_delay_ms,
                        make_call=lambda i, _c=conc: mixed_search(i, f"delayed-c{_c}"),
                    )
                )
        finally:
            await _set_mock_latency(mock, 0.0)

    if include_mcp:
        out.append(
            await _run_mcp_wave(
                "mcp-http search require serial",
                mcp_url=manifest["mcp_url"],
                api_keys=manifest["alpha_api_keys"],
                project_id=manifest["alpha_project_id"],
                providers=providers,
                total=30,
                concurrency=1,
                sessions=1,
            )
        )
        for conc in (25, 50):
            if conc <= max_conc:
                out.append(
                    await _run_mcp_wave(
                        f"mcp-http search require c={conc}",
                        mcp_url=manifest["mcp_url"],
                        api_keys=manifest["alpha_api_keys"],
                        project_id=manifest["alpha_project_id"],
                        providers=providers,
                        total=max(100, conc * 2),
                        concurrency=conc,
                    )
                )
    return out


async def run_suite(
    manifest: dict[str, Any],
    *,
    providers: Sequence[str],
    fetch_providers: Sequence[str],
    concurrencies: Sequence[int],
    requests_per_wave: int,
    include_mcp: bool,
    upstream_delay_ms: float,
) -> list[ScenarioResult]:
    api_url = manifest["api_url"]
    mock_url = manifest["mock_url"]
    alpha_pid = manifest["alpha_project_id"]
    beta_pid = manifest.get("beta_project_id")
    jwt_headers = [
        {"Authorization": f"Bearer {u['access_token']}"} for u in manifest["user_tokens"]
    ]
    alpha_keys = [{"Authorization": f"Bearer {k}"} for k in manifest["alpha_api_keys"]]
    beta_keys = [{"Authorization": f"Bearer {k}"} for k in manifest.get("beta_api_keys", ())]
    beta_jwts = jwt_headers[1:] if len(jwt_headers) >= 2 else jwt_headers
    tavily_key = manifest["mock_keys"].get("POLYWEB_TAVILY_API_KEY", "")

    max_conc = max(concurrencies, default=200)
    limits = httpx.Limits(
        max_connections=max(500, max_conc * 2),
        max_keepalive_connections=max(250, max_conc),
    )

    results: list[ScenarioResult] = []
    async with (
        httpx.AsyncClient(base_url=mock_url, limits=limits, timeout=httpx.Timeout(30.0)) as mock,
        httpx.AsyncClient(base_url=api_url, limits=limits, timeout=httpx.Timeout(30.0)) as api,
    ):

        def _mixed_search_call(idx: int, tag: str) -> Awaitable[Sample]:
            use_beta = beta_pid is not None and bool(beta_keys) and (idx % 4 == 3)
            if use_beta:
                # Keep keyless keenable under its real 10 req/s per-IP public limit.
                beta_prov = "keenable" if (idx // 4) % 4 == 0 else "tavily"
                hdr = (
                    beta_jwts[idx % len(beta_jwts)]
                    if (idx // 4) % 2 == 0
                    else beta_keys[idx % len(beta_keys)]
                )
                pid, prov = beta_pid, beta_prov
            else:
                hdr = (
                    jwt_headers[idx % len(jwt_headers)]
                    if idx % 2 == 0
                    else alpha_keys[idx % len(alpha_keys)]
                )
                pid, prov = alpha_pid, providers[idx % len(providers)]
            return _rest_call(
                api,
                path="/search",
                headers=hdr,
                payload={
                    "project_id": pid,
                    "query": f"parallel {tag} req{idx} {uuid4().hex[:10]}",
                    "routing": {"mode": "require", "providers": [prov]},
                },
            )

        await _set_mock_latency(mock, 0.0)
        if tavily_key:
            results.append(
                await run_wave(
                    "direct-mock tavily search serial",
                    total=40,
                    concurrency=1,
                    make_call=lambda i: _direct_mock_call(mock, tavily_key=tavily_key, idx=i),
                )
            )
            results.append(
                await run_wave(
                    f"direct-mock tavily search c={min(50, max_conc)}",
                    total=min(200, requests_per_wave),
                    concurrency=min(50, max_conc),
                    make_call=lambda i: _direct_mock_call(mock, tavily_key=tavily_key, idx=i),
                )
            )

        results.append(
            await run_wave(
                "rest-jwt search require serial",
                total=40,
                concurrency=1,
                make_call=lambda i: _rest_call(
                    api,
                    path="/search",
                    headers=jwt_headers[i % len(jwt_headers)],
                    payload={
                        "project_id": alpha_pid,
                        "query": f"serial jwt search {i} {uuid4().hex[:10]}",
                        "routing": {
                            "mode": "require",
                            "providers": [providers[i % len(providers)]],
                        },
                    },
                ),
            )
        )
        results.append(
            await run_wave(
                "rest-apikey search require serial",
                total=40,
                concurrency=1,
                make_call=lambda i: _rest_call(
                    api,
                    path="/search",
                    headers=alpha_keys[i % len(alpha_keys)],
                    payload={
                        "project_id": alpha_pid,
                        "query": f"serial apikey search {i} {uuid4().hex[:10]}",
                        "routing": {
                            "mode": "require",
                            "providers": [providers[i % len(providers)]],
                        },
                    },
                ),
            )
        )
        results.append(
            await run_wave(
                "rest-jwt search auto serial",
                total=40,
                concurrency=1,
                make_call=lambda i: _rest_call(
                    api,
                    path="/search",
                    headers=jwt_headers[i % len(jwt_headers)],
                    payload={
                        "project_id": alpha_pid,
                        "query": f"serial auto search {i} {uuid4().hex[:10]}",
                    },
                ),
            )
        )
        results.append(
            await run_wave(
                "rest-apikey fetch require serial",
                total=30,
                concurrency=1,
                make_call=lambda i: _rest_call(
                    api,
                    path="/fetch",
                    headers=alpha_keys[i % len(alpha_keys)],
                    payload={
                        "project_id": alpha_pid,
                        "url": f"https://loadtest-{i}-{uuid4().hex[:8]}.example.org/doc/{i}",
                        "routing": {
                            "mode": "require",
                            "providers": [fetch_providers[i % len(fetch_providers)]],
                        },
                    },
                ),
            )
        )

        results.extend(
            await _run_parallel_zero_delay_waves(
                api,
                alpha_pid=alpha_pid,
                jwt_headers=jwt_headers,
                alpha_keys=alpha_keys,
                providers=providers,
                fetch_providers=fetch_providers,
                concurrencies=concurrencies,
                requests_per_wave=requests_per_wave,
                mixed_search=_mixed_search_call,
            )
        )
        results.extend(
            await _run_delayed_and_mcp_waves(
                mock,
                manifest=manifest,
                providers=providers,
                max_conc=max_conc,
                upstream_delay_ms=upstream_delay_ms,
                include_mcp=include_mcp,
                mixed_search=_mixed_search_call,
            )
        )
        results.append(
            await run_wave(
                "rest-apikey search require serial (post-load)",
                total=40,
                concurrency=1,
                make_call=lambda i: _rest_call(
                    api,
                    path="/search",
                    headers=alpha_keys[i % len(alpha_keys)],
                    payload={
                        "project_id": alpha_pid,
                        "query": f"postload serial apikey search {i} {uuid4().hex[:10]}",
                        "routing": {
                            "mode": "require",
                            "providers": [providers[i % len(providers)]],
                        },
                    },
                ),
            )
        )

    return results


_CACHE_PARAPHRASE_QUERIES: tuple[str, ...] = (
    "how does reciprocal rank fusion merge search rankings",
    "reciprocal rank fusion scoring formula explanation",
    "explain reciprocal rank fusion in hybrid retrieval",
    "how rrf combines dense and sparse search results",
    "reciprocal rank fusion algorithm overview",
    "what is the reciprocal rank fusion formula for ranking",
    "how does rrf combine multiple ranked retrieval lists",
    "hybrid search ranking fusion with reciprocal rank fusion",
    "guide to reciprocal rank fusion in information retrieval",
    "how reciprocal rank fusion ranks documents across retrievers",
    "reciprocal rank fusion method for combining search scores",
    "understanding reciprocal rank fusion in hybrid search",
    "reciprocal rank fusion score calculation walkthrough",
    "why use reciprocal rank fusion for hybrid retrieval",
    "reciprocal rank fusion ranking mechanics summary",
    "combining bm25 and vector results using reciprocal rank fusion",
)


async def _mock_log_entries(mock: httpx.AsyncClient, *, limit: int = 1000) -> list[dict[str, Any]]:
    resp = await mock.get("/_mock/log", params={"limit": limit})
    resp.raise_for_status()
    data = resp.json()
    entries = data.get("entries") if isinstance(data, dict) else data
    if not isinstance(entries, list):
        raise RuntimeError(f"Unexpected /_mock/log payload shape: {type(entries).__name__}")
    return [item for item in entries if isinstance(item, dict)]


async def _mock_log_max_id(mock: httpx.AsyncClient) -> int:
    entries = await _mock_log_entries(mock)
    return max((int(item.get("id") or 0) for item in entries), default=0)


async def _mock_log_count_since(
    mock: httpx.AsyncClient, *, after_id: int, path: str | None = None
) -> int:
    entries = await _mock_log_entries(mock)
    return sum(
        1
        for item in entries
        if int(item.get("id") or 0) > after_id and (path is None or item.get("path") == path)
    )


async def _cache_rest_call(
    client: httpx.AsyncClient,
    *,
    path: str,
    headers: dict[str, str],
    payload: dict[str, Any],
    require_cached: bool = True,
) -> Sample:
    t0 = time.perf_counter()
    try:
        resp = await client.post(path, headers=headers, json=payload)
        wall_ms = (time.perf_counter() - t0) * 1000.0
        trace_id = resp.headers.get("x-trace-id")
        if resp.status_code != 200:
            return Sample(
                ok=False,
                status=str(resp.status_code),
                wall_ms=wall_ms,
                provider_ms=None,
                added_ms=None,
                trace_id=trace_id,
                error=resp.text[:240],
            )
        body = resp.json()
        cache_info = body.get("cache") or {}
        is_cached = bool(cache_info.get("cached"))
        infer_ms = float(cache_info.get("model_inference_ms") or 0.0)
        tier = str(cache_info.get("tier") or "unknown")
        ok = (not require_cached) or is_cached
        return Sample(
            ok=ok,
            status=f"200:{tier}",
            wall_ms=wall_ms,
            provider_ms=infer_ms,
            added_ms=max(0.0, wall_ms - infer_ms),
            trace_id=trace_id,
            provider=body.get("provider"),
            error="" if ok else f"expected cache hit, got tier={tier}",
        )
    except Exception as exc:
        return Sample(
            ok=False,
            status=type(exc).__name__,
            wall_ms=(time.perf_counter() - t0) * 1000.0,
            provider_ms=None,
            added_ms=None,
            error=str(exc)[:240],
        )


def _orig_execution_overrides(proj_doc: dict[str, Any]) -> dict[str, Any] | None:
    raw = proj_doc.get("overrides")
    if not isinstance(raw, dict):
        return None
    out = {
        key.removeprefix("execution."): value
        for key, value in raw.items()
        if isinstance(key, str) and key.startswith("execution.")
    }
    return out or None


async def _restore_cache_configs(
    api: httpx.AsyncClient,
    *,
    admin_hdr: dict[str, str],
    alpha_pid: str,
    orig_sys_cfg: dict[str, Any],
    orig_proj_settings: dict[str, Any],
) -> None:
    cur_sys = await api.get("/api/v1/system/cache/config", headers=admin_hdr)
    cur_sys.raise_for_status()
    rev = cur_sys.json()["revision"]
    sys_put = await api.put(
        "/api/v1/system/cache/config",
        headers=admin_hdr,
        json={"expected_revision": rev, "config": orig_sys_cfg},
    )
    sys_put.raise_for_status()

    cur_proj = await api.get(f"/api/v1/projects/{alpha_pid}/settings", headers=admin_hdr)
    cur_proj.raise_for_status()
    proj_rev = cur_proj.json()["project_revision"]
    reset_put = await api.put(
        f"/api/v1/projects/{alpha_pid}/settings",
        headers=admin_hdr,
        json={"expected_revision": proj_rev, "execution": None},
    )
    reset_put.raise_for_status()
    orig_overrides = _orig_execution_overrides(orig_proj_settings)
    if orig_overrides:
        next_rev = reset_put.json()["project_revision"]
        reapply_put = await api.put(
            f"/api/v1/projects/{alpha_pid}/settings",
            headers=admin_hdr,
            json={"expected_revision": next_rev, "execution": orig_overrides},
        )
        reapply_put.raise_for_status()

    del_resp = await api.delete(
        f"/api/v1/projects/{alpha_pid}/cache",
        headers=admin_hdr,
        params={"include_pinned": "true"},
    )
    del_resp.raise_for_status()


async def run_cache_suite(
    manifest: dict[str, Any],
    *,
    concurrencies: Sequence[int],
    requests_per_wave: int,
    qdrant_url: str | None,
    embed_url: str | None,
    rerank_url: str | None,
    embed_dims: int,
) -> list[ScenarioResult]:
    """Run tiered caching load waves with mock-routing verification and config restoration."""

    api_url = manifest["api_url"]
    mock_url = manifest["mock_url"]
    alpha_pid = manifest["alpha_project_id"]
    admin_hdr = {"Authorization": f"Bearer {manifest['user_tokens'][0]['access_token']}"}
    alpha_keys = [{"Authorization": f"Bearer {k}"} for k in manifest["alpha_api_keys"]]
    limits = httpx.Limits(max_connections=300, max_keepalive_connections=150)

    results: list[ScenarioResult] = []
    async with (
        httpx.AsyncClient(base_url=mock_url, limits=limits, timeout=httpx.Timeout(30.0)) as mock,
        httpx.AsyncClient(base_url=api_url, limits=limits, timeout=httpx.Timeout(30.0)) as api,
    ):
        await _set_mock_latency(mock, 0.0)
        # Safety check: verify API actually routes upstream search calls to provider-mock.
        before_mock_id = await _mock_log_max_id(mock)
        probe = await api.post(
            "/search",
            headers=alpha_keys[0],
            json={
                "project_id": alpha_pid,
                "query": f"cache mock routing probe {uuid4().hex[:10]}",
                "routing": {"mode": "require", "providers": ["tavily"]},
            },
        )
        probe.raise_for_status()
        if await _mock_log_count_since(mock, after_id=before_mock_id, path="/search") <= 0:
            raise RuntimeError(
                "Seed search did not hit provider-mock /_mock/log; "
                "aborting to protect live providers."
            )

        sys_resp = await api.get("/api/v1/system/cache/config", headers=admin_hdr)
        sys_resp.raise_for_status()
        orig_sys_doc = sys_resp.json()
        orig_sys_cfg = dict(orig_sys_doc["config"])
        proj_resp = await api.get(f"/api/v1/projects/{alpha_pid}/settings", headers=admin_hdr)
        proj_resp.raise_for_status()
        orig_proj_settings = proj_resp.json()

        try:
            sys_cfg = dict(orig_sys_cfg)
            sys_cfg.update(
                {
                    "backend": "qdrant" if qdrant_url else "sqlite",
                    "qdrant_url": qdrant_url,
                    "retrieval_mode": "hybrid" if embed_url else "exact_only",
                    "embedding_backend": "tei" if embed_url else "none",
                    "embedding_base_url": embed_url,
                    "embedding_dimensions": embed_dims,
                    "rerank_backend": "tei" if rerank_url else "none",
                    "rerank_base_url": rerank_url,
                    "classifier_backend": "systemone_mock",
                    "lookup_timeout_ms": 2500 if embed_url else 500,
                }
            )
            upd_sys = await api.put(
                "/api/v1/system/cache/config",
                headers=admin_hdr,
                json={"expected_revision": orig_sys_doc["revision"], "config": sys_cfg},
            )
            upd_sys.raise_for_status()

            upd_proj = await api.put(
                f"/api/v1/projects/{alpha_pid}/settings",
                headers=admin_hdr,
                json={
                    "expected_revision": orig_proj_settings["project_revision"],
                    "execution": {
                        "cache_enabled": True,
                        "cache_semantic_enabled": bool(embed_url),
                        "cache_similarity_threshold": 0.75,
                        "cache_fast_accept_threshold": 0.94,
                        "cache_rerank_verify": bool(rerank_url),
                        "cache_rerank_threshold": 0.50,
                        "cache_ttl_seconds": 3600,
                    },
                },
            )
            upd_proj.raise_for_status()

            # Seed L1 search and L3 fetch entries.
            l1_query = f"what is reciprocal rank fusion algorithm {uuid4().hex[:8]}"
            l3_url = f"https://docs.example.com/cache-loadtest-{uuid4().hex[:8]}"
            seed_s = await api.post(
                "/search",
                headers=alpha_keys[0],
                json={
                    "project_id": alpha_pid,
                    "query": l1_query,
                    "routing": {"mode": "require", "providers": ["tavily"]},
                },
            )
            seed_s.raise_for_status()
            seed_f = await api.post(
                "/fetch",
                headers=alpha_keys[0],
                json={
                    "project_id": alpha_pid,
                    "url": l3_url,
                    "routing": {"mode": "require", "providers": ["tavily"]},
                },
            )
            seed_f.raise_for_status()

            cache_concs = [c for c in concurrencies if c <= 100] or [1, 25, 50]
            if 1 not in cache_concs:
                cache_concs = [1, *cache_concs]
            for conc in cache_concs:
                total = 40 if conc == 1 else max(requests_per_wave, conc * 2)
                results.append(
                    await run_wave(
                        f"cache L1 exact search c={conc}",
                        total=total,
                        concurrency=conc,
                        make_call=lambda i, _q=l1_query: _cache_rest_call(
                            api,
                            path="/search",
                            headers=alpha_keys[i % len(alpha_keys)],
                            payload={
                                "project_id": alpha_pid,
                                "query": _q,
                                "routing": {"mode": "require", "providers": ["tavily"]},
                            },
                        ),
                    )
                )
                results.append(
                    await run_wave(
                        f"cache L3 URL fetch c={conc}",
                        total=total,
                        concurrency=conc,
                        make_call=lambda i, _u=l3_url: _cache_rest_call(
                            api,
                            path="/fetch",
                            headers=alpha_keys[i % len(alpha_keys)],
                            payload={
                                "project_id": alpha_pid,
                                "url": _u,
                                "routing": {"mode": "require", "providers": ["tavily"]},
                            },
                        ),
                    )
                )

            # 50-way singleflight stampede burst on one cold query -> exactly 1 upstream mock call.
            await _set_mock_latency(mock, 80.0)
            sf_before_id = await _mock_log_max_id(mock)
            sf_query = f"singleflight stampede burst {uuid4().hex[:10]}"
            results.append(
                await run_wave(
                    "cache singleflight 50-way burst",
                    total=50,
                    concurrency=50,
                    warmup=0,
                    make_call=lambda i, _q=sf_query: _cache_rest_call(
                        api,
                        path="/search",
                        headers=alpha_keys[i % len(alpha_keys)],
                        payload={
                            "project_id": alpha_pid,
                            "query": _q,
                            "routing": {"mode": "require", "providers": ["tavily"]},
                        },
                        require_cached=False,
                    ),
                )
            )
            await _set_mock_latency(mock, 0.0)
            sf_upstream = await _mock_log_count_since(mock, after_id=sf_before_id, path="/search")
            if sf_upstream != 1:
                raise RuntimeError(
                    f"Singleflight burst expected 1 upstream mock call, observed {sf_upstream}"
                )

            if embed_url:
                anchor = "what is reciprocal rank fusion algorithm in hybrid search"
                seed_sem = await api.post(
                    "/search",
                    headers=alpha_keys[0],
                    json={
                        "project_id": alpha_pid,
                        "query": anchor,
                        "routing": {"mode": "require", "providers": ["tavily"]},
                    },
                )
                seed_sem.raise_for_status()
                await asyncio.sleep(0.5)
                for conc in (1, 10, 25):
                    total = len(_CACHE_PARAPHRASE_QUERIES) if conc == 1 else max(60, conc * 3)
                    results.append(
                        await run_wave(
                            f"cache L2 semantic/hybrid diverse c={conc}",
                            total=total,
                            concurrency=conc,
                            warmup=2,
                            make_call=lambda i: _cache_rest_call(
                                api,
                                path="/search",
                                headers=alpha_keys[i % len(alpha_keys)],
                                payload={
                                    "project_id": alpha_pid,
                                    "query": _CACHE_PARAPHRASE_QUERIES[
                                        i % len(_CACHE_PARAPHRASE_QUERIES)
                                    ],
                                    "routing": {"mode": "require", "providers": ["tavily"]},
                                },
                                require_cached=False,
                            ),
                        )
                    )
        finally:
            await _set_mock_latency(mock, 0.0)
            await _restore_cache_configs(
                api,
                admin_hdr=admin_hdr,
                alpha_pid=alpha_pid,
                orig_sys_cfg=orig_sys_cfg,
                orig_proj_settings=orig_proj_settings,
            )

    return results


def _serializable_result(result: ScenarioResult) -> dict[str, Any]:
    return {
        "name": result.name,
        "total": result.total,
        "concurrency": result.concurrency,
        "elapsed_s": result.elapsed_s,
        "ok_count": result.ok_count,
        "status_counts": result.status_counts,
        "wall_stats": result.wall_stats,
        "provider_stats": result.provider_stats,
        "added_stats": result.added_stats,
        "server_added_stats": result.server_added_stats,
        "rps": result.rps,
        "sample_errors": result.sample_errors,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env", type=Path, default=Path("test_reports/loadtest/env.json"))
    parser.add_argument("--label", default="baseline")
    parser.add_argument(
        "--providers",
        default="tavily,exa,parallel,tinyfish,firecrawl,you",
        help="comma-separated search providers to spread parallel load across",
    )
    parser.add_argument(
        "--fetch-providers",
        default="tavily,exa,parallel,tinyfish,firecrawl",
        help="comma-separated fetch providers",
    )
    parser.add_argument(
        "--concurrencies",
        default="10,50,100,200",
        help="comma-separated parallel concurrency levels",
    )
    parser.add_argument("--requests", type=int, default=200, help="min requests per parallel wave")
    parser.add_argument(
        "--upstream-delay-ms",
        type=float,
        default=2500.0,
        help="base simulated upstream latency (ms) for realistic parallel waves (0 disables)",
    )
    parser.add_argument("--skip-mcp", action="store_true")
    parser.add_argument(
        "--cache",
        action="store_true",
        help="run tiered caching load waves (L1, L3, singleflight, optional L2 semantic/hybrid)",
    )
    parser.add_argument(
        "--qdrant-url",
        default=None,
        help="optional Qdrant HTTP URL for --cache mode (e.g. http://127.0.0.1:6333)",
    )
    parser.add_argument(
        "--embed-url",
        default=None,
        help="optional TEI embedding HTTP URL for --cache mode (e.g. http://127.0.0.1:8081)",
    )
    parser.add_argument(
        "--rerank-url",
        default=None,
        help="optional TEI reranker HTTP URL for --cache mode (e.g. http://127.0.0.1:8082)",
    )
    parser.add_argument(
        "--embed-dims",
        type=int,
        default=384,
        help="embedding vector dimensions for --cache mode",
    )
    parser.add_argument(
        "--max-added-p95-ms",
        type=float,
        default=None,
        help="optional pass/fail ceiling on Polyweb added p95 latency (ms)",
    )
    parser.add_argument(
        "--max-wall-p95-ms",
        type=float,
        default=None,
        help="optional pass/fail ceiling on end-to-end wall p95 latency (ms)",
    )
    args = parser.parse_args()

    manifest = json.loads(args.env.read_text(encoding="utf-8"))
    providers = [p.strip() for p in args.providers.split(",") if p.strip()]
    fetch_providers = [p.strip() for p in args.fetch_providers.split(",") if p.strip()]
    concurrencies = [int(c.strip()) for c in args.concurrencies.split(",") if c.strip()]

    if args.cache:
        results = asyncio.run(
            run_cache_suite(
                manifest,
                concurrencies=concurrencies,
                requests_per_wave=args.requests,
                qdrant_url=args.qdrant_url,
                embed_url=args.embed_url,
                rerank_url=args.rerank_url,
                embed_dims=args.embed_dims,
            )
        )
    else:
        results = asyncio.run(
            run_suite(
                manifest,
                providers=providers,
                fetch_providers=fetch_providers,
                concurrencies=concurrencies,
                requests_per_wave=args.requests,
                include_mcp=not args.skip_mcp,
                upstream_delay_ms=args.upstream_delay_ms,
            )
        )

    stack_script = Path(__file__).resolve().parent / "stack_loadtest.sh"
    results, table_counts = _hydrate_trace_timings(stack_script, results)
    docker_info = _capture_docker_stats(stack_script)
    md = _format_markdown(
        results, label=args.label, docker_info=docker_info, table_counts=table_counts
    )
    out_dir = Path("test_reports/loadtest")
    out_dir.mkdir(parents=True, exist_ok=True)
    md_path = out_dir / f"loadtest_{args.label}.md"
    json_path = out_dir / f"loadtest_{args.label}.json"
    md_path.write_text(md, encoding="utf-8")
    json_path.write_text(
        json.dumps(
            {
                "label": args.label,
                "table_counts": table_counts,
                "results": [_serializable_result(r) for r in results],
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    print(md)
    print(f"Reports saved to {md_path} and {json_path}")

    failures: list[str] = []
    for r in results:
        if r.name.startswith("direct-mock"):
            continue
        if r.ok_count < r.total:
            failures.append(f"{r.name}: {r.ok_count}/{r.total} succeeded ({r.status_counts})")
        if args.max_added_p95_ms is not None and r.added_stats["p95"] > args.max_added_p95_ms:
            failures.append(
                f"{r.name}: added p95 {r.added_stats['p95']:.2f}ms > {args.max_added_p95_ms:.2f}ms"
            )
        if args.max_wall_p95_ms is not None and r.wall_stats["p95"] > args.max_wall_p95_ms:
            failures.append(
                f"{r.name}: wall p95 {r.wall_stats['p95']:.2f}ms > {args.max_wall_p95_ms:.2f}ms"
            )

    if failures:
        print("\nGATE FAILURES:", file=sys.stderr)
        for item in failures:
            print(f"  - {item}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
