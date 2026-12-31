#!/usr/bin/env python3
"""Generate Grafana CI Intelligence dashboards backed by ClickHouse ci_intel views."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

DS = {"type": "grafana-clickhouse-datasource", "uid": "clickhouse-ci-intel"}


def ch_target(sql: str, *, fmt: int = 1, ref_id: str = "A") -> dict[str, Any]:
    return {
        "refId": ref_id,
        "datasource": DS,
        "queryType": "sql",
        "rawSql": sql.strip(),
        "format": fmt,
        "editorType": "sql",
    }


def stat_panel(
    pid: int,
    title: str,
    sql: str,
    x: int,
    y: int,
    w: int = 4,
    h: int = 4,
    *,
    unit: str = "short",
    decimals: int | None = None,
    color_mode: str = "value",
    thresholds: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    defaults: dict[str, Any] = {
        "unit": unit,
        "thresholds": {
            "mode": "absolute",
            "steps": thresholds or [{"color": "blue", "value": None}],
        },
    }
    if decimals is not None:
        defaults["decimals"] = decimals
    return {
        "id": pid,
        "type": "stat",
        "title": title,
        "datasource": DS,
        "gridPos": {"x": x, "y": y, "w": w, "h": h},
        "targets": [ch_target(sql, fmt=1)],
        "fieldConfig": {"defaults": defaults, "overrides": []},
        "options": {
            "reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False},
            "colorMode": color_mode,
            "graphMode": "none",
            "textMode": "auto",
        },
    }


def ts_panel(
    pid: int,
    title: str,
    sql: str,
    x: int,
    y: int,
    w: int = 12,
    h: int = 8,
    *,
    unit: str = "short",
    draw_style: str = "bars",
    stacking: str = "normal",
    decimals: int | None = None,
) -> dict[str, Any]:
    defaults: dict[str, Any] = {
        "unit": unit,
        "custom": {
            "drawStyle": draw_style,
            "fillOpacity": 70 if draw_style == "bars" else 15,
            "lineWidth": 2,
            "stacking": {"mode": stacking, "group": "A"},
        },
    }
    if decimals is not None:
        defaults["decimals"] = decimals
    return {
        "id": pid,
        "type": "timeseries",
        "title": title,
        "datasource": DS,
        "gridPos": {"x": x, "y": y, "w": w, "h": h},
        "targets": [ch_target(sql, fmt=0)],
        "fieldConfig": {"defaults": defaults, "overrides": []},
        "options": {
            "legend": {"displayMode": "table", "placement": "bottom", "calcs": ["sum", "mean"]},
            "tooltip": {"mode": "multi", "sort": "desc"},
        },
    }


def table_panel(
    pid: int,
    title: str,
    sql: str,
    x: int,
    y: int,
    w: int = 24,
    h: int = 9,
    *,
    overrides: list[dict[str, Any]] | None = None,
    description: str = "",
) -> dict[str, Any]:
    return {
        "id": pid,
        "type": "table",
        "title": title,
        "description": description,
        "datasource": DS,
        "gridPos": {"x": x, "y": y, "w": w, "h": h},
        "targets": [ch_target(sql, fmt=1)],
        "fieldConfig": {"defaults": {}, "overrides": overrides or []},
        "options": {
            "showHeader": True,
            "cellHeight": "sm",
            "footer": {"show": False},
        },
    }


def barchart_panel(
    pid: int,
    title: str,
    sql: str,
    x: int,
    y: int,
    w: int = 12,
    h: int = 10,
    *,
    unit: str = "s",
    decimals: int | None = 1,
    orientation: str = "vertical",
    x_tick_rotation: int = -35,
    description: str = "",
    overrides: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    defaults: dict[str, Any] = {
        "unit": unit,
        "custom": {
            "fillOpacity": 85,
            "gradientMode": "none",
            "lineWidth": 1,
            "axisBorderShow": False,
        },
    }
    if decimals is not None:
        defaults["decimals"] = decimals
    return {
        "id": pid,
        "type": "barchart",
        "title": title,
        "description": description,
        "datasource": DS,
        "gridPos": {"x": x, "y": y, "w": w, "h": h},
        "targets": [ch_target(sql, fmt=1)],
        "fieldConfig": {"defaults": defaults, "overrides": overrides or []},
        "options": {
            "orientation": orientation,
            "xTickLabelRotation": x_tick_rotation,
            "xTickLabelSpacing": 0,
            "showValue": "never",
            "stacking": "none",
            "groupWidth": 0.78,
            "barWidth": 0.9,
            "barRadius": 0.1,
            "legend": {"displayMode": "list", "placement": "bottom", "showLegend": True},
            "tooltip": {"mode": "multi", "sort": "none"},
        },
    }


def col_override(
    col: str,
    *,
    unit: str | None = None,
    decimals: int | None = None,
    color: str | None = None,
) -> dict[str, Any]:
    props: list[dict[str, Any]] = []
    if unit is not None:
        props.append({"id": "unit", "value": unit})
    if decimals is not None:
        props.append({"id": "decimals", "value": decimals})
    if color is not None:
        props.append({"id": "color", "value": {"mode": "fixed", "fixedColor": color}})
    return {"matcher": {"id": "byName", "options": col}, "properties": props}


def query_var(name: str, label: str, sql: str) -> dict[str, Any]:
    return {
        "name": name,
        "label": label,
        "type": "query",
        "datasource": DS,
        "query": sql,
        "includeAll": True,
        "multi": True,
        "allValue": ".*",
        "refresh": 1,
        "sort": 1,
        "current": {"selected": True, "text": ["All"], "value": ["$__all"]},
    }


def build_cost_and_usage_dashboard() -> dict[str, Any]:
    repo_flt = "match(repo_full_name, '^(${repo:regex})$')"
    wf_flt = "match(workflow_name, '^(${workflow:regex})$')"
    prof_flt = "match(profile, '^(${profile:regex})$')"

    panels = [
        stat_panel(
            1,
            "Estimated CI Spend (USD)",
            f"SELECT round(sum(estimated_total_cost_usd), 2) AS usd "
            f"FROM ci_intel.v_vm_instances "
            f"WHERE $__timeFilter(created_at) AND {prof_flt}",
            0,
            0,
            unit="currencyUSD",
            decimals=2,
            thresholds=[{"color": "green", "value": None}, {"color": "yellow", "value": 25}, {"color": "red", "value": 100}],
        ),
        stat_panel(
            2,
            "VMs Provisioned",
            f"SELECT count() AS vms "
            f"FROM ci_intel.v_vm_instances "
            f"WHERE $__timeFilter(created_at) AND {prof_flt}",
            4,
            0,
            unit="short",
        ),
        stat_panel(
            3,
            "Workflow Runs",
            f"SELECT count() AS runs "
            f"FROM ci_intel.v_workflow_runs "
            f"WHERE $__timeFilter(created_at) AND {repo_flt} AND {wf_flt}",
            8,
            0,
            unit="short",
        ),
        stat_panel(
            4,
            "Workflow Success Rate",
            f"SELECT round(100.0 * countIf(status = 'success') / nullIf(count(), 0), 1) AS pct "
            f"FROM ci_intel.v_workflow_runs "
            f"WHERE $__timeFilter(created_at) AND {repo_flt} AND {wf_flt}",
            12,
            0,
            unit="percent",
            decimals=1,
            thresholds=[{"color": "red", "value": None}, {"color": "yellow", "value": 70}, {"color": "green", "value": 85}],
        ),
        stat_panel(
            5,
            "Spot Preemption Rate",
            f"SELECT round(100.0 * countIf(preempted = 1) / nullIf(count(), 0), 2) AS pct "
            f"FROM ci_intel.v_vm_instances "
            f"WHERE $__timeFilter(created_at) AND {prof_flt}",
            16,
            0,
            unit="percent",
            decimals=2,
            thresholds=[{"color": "green", "value": None}, {"color": "yellow", "value": 5}, {"color": "red", "value": 15}],
        ),
        stat_panel(
            6,
            "VM Idle / Boot Overhead",
            f"SELECT round(100.0 * sum(idle_seconds) / nullIf(sum(billed_seconds), 0), 1) AS pct "
            f"FROM ci_intel.v_vm_instances "
            f"WHERE $__timeFilter(created_at) AND {prof_flt}",
            20,
            0,
            unit="percent",
            decimals=1,
            thresholds=[{"color": "green", "value": None}, {"color": "yellow", "value": 35}, {"color": "orange", "value": 60}],
        ),
        ts_panel(
            7,
            "Daily Estimated CI Cost by Profile (USD)",
            f"SELECT toStartOfDay(created_at) AS time, profile, round(sum(estimated_total_cost_usd), 4) AS cost_usd "
            f"FROM ci_intel.v_vm_instances "
            f"WHERE $__timeFilter(created_at) AND {prof_flt} "
            f"GROUP BY time, profile ORDER BY time",
            0,
            4,
            w=12,
            h=8,
            unit="currencyUSD",
            decimals=3,
        ),
        ts_panel(
            8,
            "Daily Workflow Runs by Outcome",
            f"SELECT toStartOfDay(created_at) AS time, status, count() AS runs "
            f"FROM ci_intel.v_workflow_runs "
            f"WHERE $__timeFilter(created_at) AND {repo_flt} AND {wf_flt} "
            f"GROUP BY time, status ORDER BY time",
            12,
            4,
            w=12,
            h=8,
            unit="short",
        ),
        table_panel(
            9,
            "Cost, Runtime & Reliability by Testing Workflow",
            f"""
SELECT
    repo_full_name AS repo,
    workflow_name AS workflow,
    count() AS runs,
    round(100.0 * countIf(status = 'success') / nullIf(count(), 0), 1) AS success_pct,
    countIf(status = 'failure') AS failures,
    countIf(status = 'killed') AS killed,
    countIf(preempted = 1) AS preempted,
    round(avgIf(duration_s, duration_s > 0), 1) AS avg_dur_s,
    round(quantileIf(0.95)(duration_s, duration_s > 0), 1) AS p95_dur_s,
    round(avgIf(queue_wait_s, queue_wait_s > 0), 1) AS avg_queue_s,
    round(avgIf(direct_cost_usd, direct_cost_usd > 0), 4) AS avg_direct_usd,
    round(avgIf(amortized_cost_usd, amortized_cost_usd > 0), 4) AS avg_loaded_usd,
    round(sum(amortized_cost_usd), 3) AS total_loaded_usd
FROM ci_intel.v_workflow_runs
WHERE $__timeFilter(created_at) AND {repo_flt} AND {wf_flt}
GROUP BY repo_full_name, workflow_name
ORDER BY total_loaded_usd DESC, runs DESC
""",
            0,
            12,
            w=24,
            h=10,
            description="Direct cost = workflow runtime x VM $/sec; Loaded cost = includes amortized VM boot & idle time.",
            overrides=[
                col_override("success_pct", unit="percent", decimals=1),
                col_override("avg_dur_s", unit="s", decimals=1),
                col_override("p95_dur_s", unit="s", decimals=1),
                col_override("avg_queue_s", unit="s", decimals=1),
                col_override("avg_direct_usd", unit="currencyUSD", decimals=4),
                col_override("avg_loaded_usd", unit="currencyUSD", decimals=4),
                col_override("total_loaded_usd", unit="currencyUSD", decimals=3),
            ],
        ),
        table_panel(
            10,
            "GCP VM Specs, Regions & Preemptions",
            f"""
SELECT
    region,
    zone,
    machine_type,
    profile,
    provisioning_model AS model,
    boot_disk_gb,
    count() AS vms,
    countIf(preempted = 1) AS preemptions,
    round(100.0 * countIf(preempted = 1) / nullIf(count(), 0), 2) AS preempt_pct,
    round(avg(billed_seconds) / 60.0, 1) AS avg_billed_min,
    round(100.0 * sum(active_seconds) / nullIf(sum(billed_seconds), 0), 1) AS active_pct,
    round(sum(estimated_total_cost_usd), 3) AS total_usd,
    round(avg(estimated_total_cost_usd), 4) AS avg_usd_per_vm
FROM ci_intel.v_vm_instances
WHERE $__timeFilter(created_at) AND {prof_flt}
GROUP BY region, zone, machine_type, profile, provisioning_model, boot_disk_gb
ORDER BY total_usd DESC
""",
            0,
            22,
            w=14,
            h=9,
            overrides=[
                col_override("preempt_pct", unit="percent", decimals=2),
                col_override("active_pct", unit="percent", decimals=1),
                col_override("total_usd", unit="currencyUSD", decimals=3),
                col_override("avg_usd_per_vm", unit="currencyUSD", decimals=4),
            ],
        ),
        table_panel(
            11,
            "VM Utilization & Waste by Profile",
            f"""
SELECT
    profile,
    count() AS vms,
    countIf(workflows_run = 0) AS zero_job_vms,
    round(avg(workflows_run), 2) AS avg_jobs_per_vm,
    round(sum(billed_seconds) / 3600.0, 2) AS billed_hrs,
    round(sum(active_seconds) / 3600.0, 2) AS active_hrs,
    round(sum(idle_seconds) / 3600.0, 2) AS idle_hrs,
    round(sum(estimated_compute_cost_usd), 3) AS compute_usd,
    round(sum(estimated_disk_cost_usd), 3) AS disk_usd,
    round(sum(estimated_ip_cost_usd), 3) AS ip_usd,
    round(sum(estimated_total_cost_usd), 3) AS total_usd
FROM ci_intel.v_vm_instances
WHERE $__timeFilter(created_at) AND {prof_flt}
GROUP BY profile
ORDER BY total_usd DESC
""",
            14,
            22,
            w=10,
            h=9,
            overrides=[
                col_override("compute_usd", unit="currencyUSD", decimals=3),
                col_override("disk_usd", unit="currencyUSD", decimals=3),
                col_override("ip_usd", unit="currencyUSD", decimals=3),
                col_override("total_usd", unit="currencyUSD", decimals=3),
            ],
        ),
        table_panel(
            12,
            "Top Branches by CI Spend",
            f"""
SELECT
    repo_full_name AS repo,
    branch,
    count() AS runs,
    round(100.0 * countIf(status = 'success') / nullIf(count(), 0), 1) AS success_pct,
    round(sum(duration_s) / 60.0, 1) AS total_min,
    round(sum(amortized_cost_usd), 3) AS total_usd
FROM ci_intel.v_workflow_runs
WHERE $__timeFilter(created_at) AND {repo_flt} AND {wf_flt}
GROUP BY repo_full_name, branch
ORDER BY total_usd DESC
LIMIT 25
""",
            0,
            31,
            w=11,
            h=9,
            overrides=[
                col_override("success_pct", unit="percent", decimals=1),
                col_override("total_usd", unit="currencyUSD", decimals=3),
            ],
        ),
        table_panel(
            13,
            "Recent Provisioned VMs",
            f"""
SELECT
    created_at,
    vm_name,
    profile,
    machine_type,
    zone,
    boot_disk_gb,
    round(billed_seconds, 0) AS billed_s,
    workflows_run AS jobs,
    termination_reason AS reason,
    round(estimated_total_cost_usd, 4) AS cost_usd
FROM ci_intel.v_vm_instances
WHERE $__timeFilter(created_at) AND {prof_flt}
ORDER BY created_at DESC
LIMIT 50
""",
            11,
            31,
            w=13,
            h=9,
            overrides=[
                col_override("billed_s", unit="s", decimals=0),
                col_override("cost_usd", unit="currencyUSD", decimals=4),
            ],
        ),
        table_panel(
            14,
            "GCP Actual Invoiced Billing by SKU (BigQuery Export)",
            """
SELECT
    invoice_month,
    service_description AS service,
    sku_description AS sku,
    region,
    currency,
    round(sum(usage_amount), 2) AS usage_amt,
    any(usage_unit) AS unit,
    round(sum(gross_cost), 4) AS gross_cost,
    round(sum(credits), 4) AS credits,
    round(sum(net_cost), 4) AS net_cost
FROM ci_intel.v_gcp_billing_actuals
WHERE $__timeFilter(toDateTime(usage_date))
GROUP BY invoice_month, service_description, sku_description, region, currency
ORDER BY invoice_month DESC, gross_cost DESC
LIMIT 50
""",
            0,
            40,
            w=24,
            h=8,
            description="Auto-populated from BigQuery polyweb-513423.billing_export once Standard Usage Cost export is enabled in GCP Billing Console.",
        ),
    ]

    return {
        "uid": "ci-cost-and-usage",
        "title": "CI Cost, Usage & VM Economics",
        "tags": ["ci-intel", "cost", "gcp"],
        "timezone": "browser",
        "schemaVersion": 40,
        "version": 1,
        "refresh": "5m",
        "time": {"from": "now-60d", "to": "now"},
        "templating": {
            "list": [
                query_var("repo", "Repository", "SELECT DISTINCT repo_full_name FROM ci_intel.v_workflow_runs ORDER BY 1"),
                query_var("workflow", "Workflow", "SELECT DISTINCT workflow_name FROM ci_intel.v_workflow_runs ORDER BY 1"),
                query_var("profile", "VM Profile", "SELECT DISTINCT profile FROM ci_intel.v_vm_instances ORDER BY 1"),
            ]
        },
        "panels": panels,
    }


def build_perf_and_quality_dashboard() -> dict[str, Any]:
    repo_flt = "match(repo_full_name, '^(${repo:regex})$')"
    wf_flt = "match(workflow_name, '^(${workflow:regex})$')"
    status_flt = "match(status, '^(${status:regex})$')"

    panels = [
        barchart_panel(
            8,
            "Job Runtime: Avg, Last 5 Avg & p95",
            f"""
WITH ranked AS (
    SELECT
        workflow_name,
        duration_s,
        row_number() OVER (PARTITION BY workflow_name ORDER BY created_at DESC, workflow_id DESC) AS rn
    FROM ci_intel.v_workflow_runs
    WHERE duration_s > 0 AND $__timeFilter(created_at) AND {repo_flt} AND {wf_flt} AND {status_flt}
)
SELECT
    workflow_name AS job,
    round(avg(duration_s), 1) AS Avg,
    round(avgOrNullIf(duration_s, rn <= 5), 1) AS "Last 5 Avg",
    round(quantile(0.95)(duration_s), 1) AS p95
FROM ranked
GROUP BY workflow_name
ORDER BY Avg DESC
""",
            0,
            0,
            w=12,
            h=10,
            unit="s",
            decimals=1,
            description="Overall average, average of the 5 most recent runs, and p95 runtime per job (sorted by overall average).",
            overrides=[
                col_override("Avg", color="blue"),
                col_override("Last 5 Avg", color="green"),
                col_override("p95", color="orange"),
            ],
        ),
        barchart_panel(
            9,
            "Last 5 Runs Duration by Job (Oldest -> Latest)",
            f"""
WITH ranked AS (
    SELECT
        workflow_name,
        duration_s,
        row_number() OVER (PARTITION BY workflow_name ORDER BY created_at DESC, workflow_id DESC) AS rn
    FROM ci_intel.v_workflow_runs
    WHERE duration_s > 0 AND $__timeFilter(created_at) AND {repo_flt} AND {wf_flt} AND {status_flt}
)
SELECT
    workflow_name AS job,
    round(avgOrNullIf(duration_s, rn = 5), 1) AS "Run -5",
    round(avgOrNullIf(duration_s, rn = 4), 1) AS "Run -4",
    round(avgOrNullIf(duration_s, rn = 3), 1) AS "Run -3",
    round(avgOrNullIf(duration_s, rn = 2), 1) AS "Run -2",
    round(avgOrNullIf(duration_s, rn = 1), 1) AS Latest
FROM ranked
GROUP BY workflow_name
ORDER BY avg(duration_s) DESC
""",
            12,
            0,
            w=12,
            h=10,
            unit="s",
            decimals=1,
            description="Duration of each of the 5 most recent runs per job (left-to-right chronological, same job order as the summary chart).",
            overrides=[
                col_override("Run -5", color="#64748b"),
                col_override("Run -4", color="#93c5fd"),
                col_override("Run -3", color="#60a5fa"),
                col_override("Run -2", color="#3b82f6"),
                col_override("Latest", color="#22c55e"),
            ],
        ),
        table_panel(
            1,
            "VM Right-Sizing: Cgroup CPU, Memory & I/O by Workflow Step",
            f"""
SELECT
    workflow_name AS workflow,
    step_name AS step,
    machine_type,
    cpus,
    count() AS samples,
    round(avg(wall_ms) / 1000.0, 1) AS avg_wall_s,
    round(quantile(0.95)(wall_ms) / 1000.0, 1) AS p95_wall_s,
    round(avg(cpu_util_pct), 1) AS avg_cpu_pct,
    round(quantile(0.95)(cpu_util_pct), 1) AS p95_cpu_pct,
    round(avg(memory_peak_mb), 0) AS avg_mem_mb,
    round(max(memory_peak_mb), 0) AS max_mem_mb,
    sum(oom_kills) AS oom_kills,
    round(avg(cpu_throttled_ms), 0) AS avg_throttle_ms,
    round(avg(io_write_mb), 0) AS avg_io_write_mb
FROM ci_intel.v_step_metrics
WHERE has_cgroup_metrics = 1 AND $__timeFilter(started_at) AND {repo_flt} AND {wf_flt}
GROUP BY workflow_name, step_name, machine_type, cpus
ORDER BY samples DESC, avg_wall_s DESC
""",
            0,
            10,
            w=24,
            h=9,
            description="From existing test_reports/ci-metrics/*.json. Low avg_cpu_pct + low max_mem_mb = downsize candidate.",
            overrides=[
                col_override("avg_wall_s", unit="s", decimals=1),
                col_override("p95_wall_s", unit="s", decimals=1),
                col_override("avg_cpu_pct", unit="percent", decimals=1),
                col_override("p95_cpu_pct", unit="percent", decimals=1),
                col_override("avg_mem_mb", unit="decmbytes", decimals=0),
                col_override("max_mem_mb", unit="decmbytes", decimals=0),
            ],
        ),
        ts_panel(
            2,
            "Daily Avg Workflow Duration by Suite (seconds)",
            f"SELECT toStartOfDay(created_at) AS time, workflow_name, round(avg(duration_s), 1) AS avg_s "
            f"FROM ci_intel.v_workflow_runs "
            f"WHERE duration_s > 0 AND $__timeFilter(created_at) AND {repo_flt} AND {wf_flt} AND {status_flt} "
            f"GROUP BY time, workflow_name ORDER BY time",
            0,
            19,
            w=12,
            h=8,
            unit="s",
            draw_style="line",
            stacking="none",
        ),
        ts_panel(
            3,
            "Backend Coverage Trend (%)",
            f"SELECT toStartOfDay(recorded_at) AS time, suite_scope, round(avg(line_coverage_pct), 2) AS line_cov_pct "
            f"FROM ci_intel.v_quality_snapshots "
            f"WHERE line_coverage_pct IS NOT NULL AND $__timeFilter(recorded_at) AND {repo_flt} "
            f"GROUP BY time, suite_scope ORDER BY time",
            12,
            19,
            w=12,
            h=8,
            unit="percent",
            draw_style="line",
            stacking="none",
            decimals=2,
        ),
        ts_panel(
            4,
            "Routing Latency Percentiles (Offline, ms)",
            f"""
SELECT
    recorded_at AS time,
    latency_p50_ms AS p50_ms,
    latency_p90_ms AS p90_ms,
    latency_p95_ms AS p95_ms,
    latency_p99_ms AS p99_ms
FROM ci_intel.v_quality_snapshots
WHERE suite_scope = 'routing-latency-offline' AND latency_p50_ms IS NOT NULL AND $__timeFilter(recorded_at) AND {repo_flt}
ORDER BY time
""",
            0,
            27,
            w=12,
            h=8,
            unit="ms",
            draw_style="line",
            stacking="none",
            decimals=1,
        ),
        table_panel(
            5,
            "Recent Mutation & CRAP Snapshots",
            f"""
SELECT
    recorded_at,
    pipeline_number AS pipeline,
    branch,
    suite_scope AS suite,
    mutants_total,
    mutants_killed,
    mutants_survived,
    mutation_score_pct AS mut_score_pct,
    crap_functions_total AS crap_funcs,
    crap_above_threshold AS crap_over_30
FROM ci_intel.v_quality_snapshots
WHERE (mutants_total > 0 OR crap_functions_total > 0) AND $__timeFilter(recorded_at) AND {repo_flt}
ORDER BY recorded_at DESC
LIMIT 40
""",
            12,
            27,
            w=12,
            h=8,
            overrides=[col_override("mut_score_pct", unit="percent", decimals=2)],
        ),
        table_panel(
            6,
            "Most Frequently Failing Tests (Flake Tracker)",
            f"""
SELECT
    workflow_name AS workflow,
    suite_scope AS suite,
    classname,
    test_name,
    count() AS failures,
    round(avg(wall_s), 2) AS avg_s,
    max(recorded_at) AS last_failed
FROM ci_intel.v_test_case_highlights
WHERE outcome IN ('failed', 'error') AND $__timeFilter(recorded_at) AND {repo_flt} AND {wf_flt}
GROUP BY workflow_name, suite_scope, classname, test_name
ORDER BY failures DESC, last_failed DESC
LIMIT 30
""",
            0,
            35,
            w=12,
            h=9,
            overrides=[col_override("avg_s", unit="s", decimals=2)],
        ),
        table_panel(
            7,
            "Slowest Tests (Top Wall Time & CPU Ratio)",
            f"""
SELECT
    workflow_name AS workflow,
    classname,
    test_name,
    count() AS appearances,
    round(avg(wall_s), 2) AS avg_wall_s,
    round(max(wall_s), 2) AS max_wall_s,
    round(avg(cpu_ratio), 2) AS avg_cpu_ratio,
    round(avg(rss_mib), 0) AS avg_rss_mib
FROM ci_intel.v_test_case_highlights
WHERE $__timeFilter(recorded_at) AND {repo_flt} AND {wf_flt}
GROUP BY workflow_name, classname, test_name
ORDER BY avg_wall_s DESC
LIMIT 30
""",
            12,
            35,
            w=12,
            h=9,
            overrides=[
                col_override("avg_wall_s", unit="s", decimals=2),
                col_override("max_wall_s", unit="s", decimals=2),
            ],
        ),
    ]

    return {
        "uid": "ci-perf-and-quality",
        "title": "CI Performance, Right-Sizing & Quality",
        "tags": ["ci-intel", "performance", "quality"],
        "timezone": "browser",
        "schemaVersion": 40,
        "version": 1,
        "refresh": "5m",
        "time": {"from": "now-60d", "to": "now"},
        "templating": {
            "list": [
                query_var("repo", "Repository", "SELECT DISTINCT repo_full_name FROM ci_intel.v_workflow_runs ORDER BY 1"),
                query_var("workflow", "Workflow", "SELECT DISTINCT workflow_name FROM ci_intel.v_workflow_runs ORDER BY 1"),
                query_var("status", "Status", "SELECT DISTINCT status FROM ci_intel.v_workflow_runs WHERE duration_s > 0 ORDER BY 1"),
            ]
        },
        "panels": panels,
    }


def build_live_fleet_dashboard() -> dict[str, Any]:
    panels = [
        stat_panel(
            1,
            "Active Workers Now",
            "SELECT argMax(active_workers, snapshot_ts) AS v FROM ci_intel.fleet_snapshots",
            0,
            0,
            w=3,
            unit="short",
        ),
        stat_panel(
            2,
            "Live vCPUs / Configured Budget",
            """
WITH argMax(tuple(used_vcpus, max_vcpus), snapshot_ts) AS latest
SELECT if(count() = 0, NULL,
          concat(toString(latest.1), ' / ', toString(latest.2))) AS capacity
FROM ci_intel.fleet_snapshots
""",
            3,
            0,
            w=5,
            unit="short",
        ),
        stat_panel(
            12,
            "vCPU Budget Used",
            """
WITH argMax(tuple(used_vcpus, max_vcpus), snapshot_ts) AS latest
SELECT round(100.0 * latest.1 / nullIf(latest.2, 0), 1) AS utilization_pct
FROM ci_intel.fleet_snapshots
""",
            8,
            0,
            unit="percent",
            decimals=1,
            thresholds=[
                {"color": "green", "value": None},
                {"color": "yellow", "value": 75},
                {"color": "red", "value": 100},
            ],
        ),
        stat_panel(
            3,
            "Pending Queue Now",
            "SELECT argMax(pending_total, snapshot_ts) AS v FROM ci_intel.fleet_snapshots",
            12,
            0,
            w=3,
            unit="short",
            thresholds=[{"color": "green", "value": None}, {"color": "yellow", "value": 2}, {"color": "orange", "value": 6}],
        ),
        stat_panel(
            4,
            "Quota-Blocked Snapshots",
            "SELECT countIf(quota_blocked = 1) AS v FROM ci_intel.fleet_snapshots WHERE $__timeFilter(snapshot_ts)",
            15,
            0,
            w=3,
            unit="short",
            thresholds=[{"color": "green", "value": None}, {"color": "yellow", "value": 1}, {"color": "red", "value": 10}],
        ),
        stat_panel(
            5,
            "Avg Provision Time (s)",
            "SELECT round(avg(duration_s), 1) AS v FROM ci_intel.provisioner_events WHERE event_type = 'spawn_ok' AND $__timeFilter(event_ts)",
            18,
            0,
            w=3,
            unit="s",
            decimals=1,
        ),
        stat_panel(
            6,
            "Avg Boot-to-First-Job (s)",
            "SELECT round(avg(duration_s), 1) AS v FROM ci_intel.provisioner_events WHERE event_type = 'worker_busy' AND $__timeFilter(event_ts)",
            21,
            0,
            w=3,
            unit="s",
            decimals=1,
        ),
        ts_panel(
            7,
            "Live vCPUs vs Configured Budget",
            """
SELECT
    snapshot_ts AS time,
    used_vcpus,
    max_vcpus
FROM ci_intel.fleet_snapshots
WHERE $__timeFilter(snapshot_ts)
ORDER BY time
""",
            0,
            4,
            w=12,
            h=8,
            unit="short",
            draw_style="line",
            stacking="none",
        ),
        ts_panel(
            8,
            "Live Workers & Pending Queue Over Time",
            """
SELECT
    snapshot_ts AS time,
    busy_workers,
    idle_workers,
    pending_total
FROM ci_intel.fleet_snapshots
WHERE $__timeFilter(snapshot_ts)
ORDER BY time
""",
            12,
            4,
            w=12,
            h=8,
            unit="short",
            draw_style="line",
            stacking="none",
        ),
        table_panel(
            9,
            "Worker Retirement & Loss Reasons",
            """
SELECT
    profile,
    event_type,
    reason,
    count() AS count,
    round(avg(duration_s), 1) AS avg_age_s,
    round(max(duration_s), 1) AS max_age_s
FROM ci_intel.provisioner_events
WHERE event_type IN ('worker_retired', 'worker_lost', 'workflow_orphaned', 'pipeline_reaped')
  AND $__timeFilter(event_ts)
GROUP BY profile, event_type, reason
ORDER BY count DESC
""",
            0,
            12,
            w=12,
            h=8,
            overrides=[
                col_override("avg_age_s", unit="s", decimals=1),
                col_override("max_age_s", unit="s", decimals=1),
            ],
        ),
        table_panel(
            10,
            "Provisioning Latency & Fallbacks by Profile / Zone",
            """
SELECT
    profile,
    machine_type,
    zone,
    countIf(event_type = 'spawn_ok') AS spawns_ok,
    countIf(event_type = 'spawn_fallback') AS fallbacks,
    countIf(event_type = 'spawn_failed') AS failures,
    round(avgIf(duration_s, event_type = 'spawn_ok'), 1) AS avg_provision_s,
    round(quantileIf(0.95)(duration_s, event_type = 'spawn_ok'), 1) AS p95_provision_s
FROM ci_intel.provisioner_events
WHERE event_type IN ('spawn_ok', 'spawn_fallback', 'spawn_failed')
  AND $__timeFilter(event_ts)
GROUP BY profile, machine_type, zone
ORDER BY spawns_ok DESC, fallbacks DESC
""",
            12,
            12,
            w=12,
            h=8,
            overrides=[
                col_override("avg_provision_s", unit="s", decimals=1),
                col_override("p95_provision_s", unit="s", decimals=1),
            ],
        ),
        table_panel(
            11,
            "Recent Provisioner Lifecycle Events",
            """
SELECT
    event_ts,
    event_type,
    vm_name,
    profile,
    machine_type,
    zone,
    reason,
    round(duration_s, 1) AS duration_s,
    fallback_attempts AS fallbacks,
    pipeline_number AS pipeline,
    workflow_name AS workflow,
    detail
FROM ci_intel.provisioner_events
WHERE $__timeFilter(event_ts)
ORDER BY event_ts DESC
LIMIT 100
""",
            0,
            20,
            w=24,
            h=10,
            overrides=[col_override("duration_s", unit="s", decimals=1)],
        ),
    ]

    # Grafana defaults to numeric fields; the capacity stat displays a text ratio.
    panels[1]["options"]["reduceOptions"]["fields"] = "/.*/"

    return {
        "uid": "ci-live-fleet",
        "title": "CI Live Fleet & Provisioner Ops",
        "tags": ["ci-intel", "live", "autoscaler"],
        "timezone": "browser",
        "schemaVersion": 40,
        "version": 1,
        "refresh": "15s",
        "time": {"from": "now-6h", "to": "now"},
        "templating": {"list": []},
        "panels": panels,
    }


def main() -> None:
    from build_machine_pricing import build_machine_pricing_dashboard

    repo_out = Path(__file__).resolve().parent / "dashboards"
    grafana_out = Path("/home/administrator/Programs/grafana/dashboards")
    dashboards = {
        "ci-cost-and-usage.json": build_cost_and_usage_dashboard(),
        "ci-perf-and-quality.json": build_perf_and_quality_dashboard(),
        "ci-live-fleet.json": build_live_fleet_dashboard(),
        "ci-machine-pricing.json": build_machine_pricing_dashboard(),
    }
    for out_dir in (repo_out, grafana_out):
        if out_dir == grafana_out and not out_dir.parent.is_dir():
            continue
        out_dir.mkdir(parents=True, exist_ok=True)
        for filename, payload in dashboards.items():
            (out_dir / filename).write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
            print(f"Wrote {out_dir / filename}")


if __name__ == "__main__":
    main()
