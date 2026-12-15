#!/usr/bin/env python3
"""Build the CI machine price catalog from worker policy and workflow labels."""

from __future__ import annotations

import argparse
import json
import re
import tomllib
from pathlib import Path
from typing import Any

import build_dashboards as dashboards
import pricing

ROOT = Path(__file__).resolve().parents[2]
WORKERS_CONFIG = ROOT / "scripts/gcp-ci-worker/workers.toml"
WORKFLOWS_DIR = ROOT / ".woodpecker"


def machine_candidates(config_path: Path, workflows_dir: Path) -> list[dict[str, Any]]:
    """Read configured candidates in allocation order and their requesting jobs."""
    config = tomllib.loads(config_path.read_text(encoding="utf-8"))
    jobs: dict[str, list[str]] = {}
    for path in sorted(workflows_dir.glob("*.yaml")):
        # Workflow headers use a flat block of scalar scheduling labels.
        block = re.search(r"(?m)^labels:\s*\n((?:[ \t]+[^\n]*\n)+)", path.read_text())
        if block is None:
            raise ValueError(f"Missing scheduling labels in {path}")
        labels = dict(re.findall(r"(?m)^  (\w+):\s*([\w*-]+)\s*$", block[1]))
        if labels.get("provider") == "gcp":
            jobs.setdefault(labels["size"], []).append(path.stem)

    rows = []
    for order, (name, profile) in enumerate(config["profiles"].items(), 1):
        label = profile["size_label"]
        for priority, candidate in enumerate(profile["candidates"], 1):
            machine, region = candidate.split("@")
            spec = pricing.parse_machine_spec(machine)
            rows.append(
                {
                    "profile_order": order,
                    "profile": name,
                    "size_label": label,
                    "jobs": ", ".join(jobs.get(label, []))
                    if label != "*"
                    else "Manual only (any job)",
                    "priority": priority,
                    "machine_type": machine,
                    "machine_family": spec.machine_family,
                    "region": region,
                    "vcpus": spec.vcpus,
                    "memory_gib": spec.memory_gb,
                    "disk_gib": int(config["gcp"]["boot_disk_size"].removesuffix("GB")),
                }
            )
    return rows


def candidate_sql(rows: list[dict[str, Any]]) -> str:
    """A small SQL table containing only explicitly allowed policy candidates."""
    types = (
        "profile_order UInt8, profile String, size_label String, jobs String, "
        "priority UInt16, machine_type String, machine_family String, region String, "
        "vcpus UInt16, memory_gib Float64, disk_gib UInt16"
    )

    def literal(value: object) -> str:
        if isinstance(value, str):
            return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"
        return str(value)

    values = ",\n".join("(" + ", ".join(map(literal, row.values())) + ")" for row in rows)
    return f"SELECT * FROM values('{types}',\n{values})"


def pricing_sql(candidates: str) -> str:
    """Keep unpriced candidates visible; never substitute another region/family."""
    return f"""
WITH candidates AS ({candidates}),
rates AS (
    SELECT region, machine_family,
        argMax(tuple(vcpu_usd_per_hour, ram_gib_usd_per_hour,
                     pd_balanced_gib_usd_per_month, external_ip_usd_per_hour,
                     updated_at, notes), tuple(effective_from, updated_at)) AS rate,
        1 AS has_price
    FROM ci_intel.v_gcp_pricing
    WHERE provisioning_model = 'SPOT' AND effective_from <= today()
    GROUP BY region, machine_family
)
SELECT c.*,
    if(r.has_price = 1, c.vcpus * r.rate.1 + c.memory_gib * r.rate.2, NULL) AS compute_hourly,
    if(r.has_price = 1, c.disk_gib * r.rate.3 / {pricing.HOURS_PER_MONTH}, NULL) AS disk_hourly,
    if(r.has_price = 1, r.rate.4, NULL) AS ip_hourly,
    compute_hourly + disk_hourly + ip_hourly AS total_hourly,
    if(r.has_price = 1, r.rate.5, NULL) AS price_checked,
    if(r.has_price = 1, r.rate.6, 'Missing regional price') AS price_source
FROM candidates AS c
LEFT JOIN rates AS r ON c.region = r.region AND c.machine_family = r.machine_family
WHERE match(c.profile, '^(${{profile:regex}})$')
  AND match(c.region, '^(${{region:regex}})$')
"""


def region_name_sql(column: str) -> str:
    """Short geographic labels for charts; tables keep the exact region IDs."""
    return (
        f"transform({column}, ['northamerica-northeast2', 'us-west4', 'asia-south2', "
        "'europe-west8', 'us-central1', 'us-south1'], "
        f"['Toronto', 'Las Vegas', 'Delhi', 'Milan', 'Iowa', 'Dallas'], {column})"
    )


def style_comparison_chart(panel: dict[str, Any], *, cost: bool = False) -> dict[str, Any]:
    """Keep labels level, show values, and give the plot the available panel space."""
    panel["options"].update(
        xTickLabelRotation=0,
        showValue="always",
        groupWidth=0.65,
        barWidth=0.75,
        barRadius=0.15,
        legend={"showLegend": False},
        tooltip={"mode": "single", "sort": "none"},
    )
    defaults = panel["fieldConfig"]["defaults"]
    defaults.update(min=0, color={"mode": "fixed", "fixedColor": "blue" if cost else "purple"})
    defaults["custom"].update(
        axisLabel="USD / hour" if cost else "Executions",
        axisBorderShow=False,
        axisColorMode="text",
        fillOpacity=90,
        lineWidth=0,
    )
    return panel


def build_machine_pricing_dashboard(
    config_path: Path = WORKERS_CONFIG,
    workflows_dir: Path = WORKFLOWS_DIR,
) -> dict[str, Any]:
    rows = machine_candidates(config_path, workflows_dir)
    candidates = candidate_sql(rows)
    prices = pricing_sql(candidates)
    placements = """
SELECT *, if(empty(region), 'Unknown', region) AS placement_region,
    if(empty(machine_type), 'Unknown', machine_type) AS placement_machine,
    if(empty(zone), 'Unknown', zone) AS placement_zone
FROM ci_intel.v_workflow_runs
WHERE $__timeFilter(started_at)
  AND match(profile, '^(${profile:regex})$')
  AND match(if(empty(region), 'Unknown', region), '^(${region:regex})$')
  AND match(workflow_name, '^(${job:regex})$')
"""

    def money(name: str) -> dict[str, Any]:
        return dashboards.col_override(name, unit="currencyUSD", decimals=4)

    catalog = dashboards.table_panel(
        2,
        "Allowed machines — CI preference order",
        f"""
SELECT profile, size_label AS label, jobs, priority,
    machine_type AS machine, region, vcpus, memory_gib, disk_gib,
    compute_hourly AS compute_usd_h, disk_hourly AS disk_usd_h, ip_hourly AS ipv4_usd_h,
    total_hourly AS total_usd_h, total_hourly / 6 AS estimated_10_min_usd,
    price_checked, price_source
FROM ({prices}) ORDER BY profile_order, priority
""",
        0,
        4,
        h=13,
        overrides=[
            money(name)
            for name in (
                "compute_usd_h",
                "disk_usd_h",
                "ipv4_usd_h",
                "total_usd_h",
                "estimated_10_min_usd",
            )
        ],
        description=(
            "Priority 1 is tried first within each profile, then every zone in that region "
            "before the next candidate. Blank prices mean a regional rate is missing. "
            "Jobs come from workflow scheduling labels."
        ),
    )
    profiles = {row["profile_order"]: row for row in rows}
    cost_charts = []
    for index, (order, profile) in enumerate(profiles.items()):
        title = (
            f"{profile['profile'].title()} · {profile['vcpus']} vCPUs · USD / hour"
            if profile["size_label"] != "*"
            else f"Manual (combined) · {profile['vcpus']} vCPUs · USD / hour"
        )
        chart = dashboards.barchart_panel(
            3 if index == 0 else 10 + index,
            title,
            f"""
SELECT concat('#', toString(priority), ' ', {region_name_sql("region")},
              ' · ', upper(machine_family)) AS candidate,
    total_hourly AS hourly_cost
FROM ({prices}) WHERE profile_order = {order} ORDER BY priority
""",
            (index % 2) * 12,
            17 + (index // 2) * 8,
            w=12,
            h=8,
            unit="currencyUSD",
            decimals=4,
            description=(
                f"Jobs: {profile['jobs']}. Priority #1 is tried first. "
                "Total hourly Spot compute + boot disk + IPv4; "
                "the table above breaks down each component. "
                "Each profile has its own price axis."
            ),
        )
        chart["options"]["xField"] = "candidate"
        cost_charts.append(style_comparison_chart(chart, cost=True))
    placement_slot = len(profiles)
    placement_y = 17 + (placement_slot // 2) * 8
    details_y = placement_y + 8
    panels = [
        {
            "id": 1,
            "type": "text",
            "title": "How to read this dashboard",
            "gridPos": {"x": 0, "y": 0, "w": 24, "h": 4},
            "options": {
                "mode": "markdown",
                "content": (
                    "**Configured policy:** priority 1 → 2 → 3 within each profile; "
                    "all zones in a region are tried first. `combined` is manual only. "
                    "The table lists every allowed machine/region, even if it has never run.\n\n"
                    "**Costs:** USD list estimates for Spot compute + boot disk + external IPv4; "
                    "network egress, taxes and credits are excluded. Prices refresh daily; "
                    "check `price_checked`. Ten minutes assumes the same uptime "
                    "for all three components.\n\n"
                    "**Actual placements below:** one execution per job/shard, including failed "
                    "and running jobs, in the selected time range. Profile and Region filter "
                    "both sections; Job filters actual runs. Unknown placements remain visible. "
                    "Historical machines may differ from today's policy."
                ),
            },
        },
        catalog,
        *cost_charts,
        {
            "id": 4,
            "type": "bargauge",
            "title": "Where jobs actually ran — executions by region and machine",
            "description": (
                "Counts workflow executions, including separate mutation shards; queued jobs "
                "that never started are excluded. Unknown means the collector could not "
                "attribute a placement."
            ),
            "datasource": dashboards.DS,
            "gridPos": {"x": (placement_slot % 2) * 12, "y": placement_y, "w": 12, "h": 8},
            "targets": [
                dashboards.ch_target(f"""
SELECT concat({region_name_sql("placement_region")}, ' · ', placement_machine) AS placement,
    count() AS executions
FROM ({placements}) GROUP BY placement ORDER BY executions DESC, placement
""")
            ],
            "fieldConfig": {
                "defaults": {
                    "unit": "locale",
                    "decimals": 0,
                    "min": 0,
                    "color": {"mode": "fixed", "fixedColor": "purple"},
                },
                "overrides": [],
            },
            "options": {
                "orientation": "horizontal",
                "displayMode": "basic",
                "showUnfilled": False,
                "namePlacement": "left",
                "valueMode": "text",
                "sizing": "manual",
                "minVizHeight": 16,
                "maxVizHeight": 45,
                "reduceOptions": {"values": True, "fields": "/^executions$/", "calcs": []},
            },
        },
        dashboards.table_panel(
            5,
            "Actual job placement split",
            f"""
SELECT workflow_name AS job, shard, profile,
    placement_region AS region, placement_zone AS zone, placement_machine AS machine,
    count() AS executions,
    round(100.0 * count() / sum(count()) OVER
        (PARTITION BY workflow_name, shard), 1) AS job_share_pct,
    countIf(status = 'success') AS succeeded, countIf(status = 'failure') AS failed,
    countIf(status NOT IN ('success', 'failure')) AS other,
    round(avg(duration_s), 1) AS avg_runtime_s,
    round(sum(amortized_cost_usd), 4) AS estimated_spend_usd, max(started_at) AS last_run
FROM ({placements})
GROUP BY job, shard, profile, region, zone, machine
ORDER BY job, shard, executions DESC, region, zone, machine
""",
            0,
            details_y,
            h=12,
            overrides=[
                money("estimated_spend_usd"),
                dashboards.col_override("job_share_pct", unit="percent", decimals=1),
                dashboards.col_override("avg_runtime_s", unit="s", decimals=1),
            ],
            description=(
                "Share is within each job/shard after filters. Spend is attributed VM cost, "
                "including its share of idle time; it is an estimate, not an invoice."
            ),
        ),
        dashboards.table_panel(
            6,
            "Recent executions — exact worker and placement",
            f"""
SELECT started_at, repo_full_name AS repository, pipeline_number AS pipeline,
    workflow_name AS job, shard, status, profile, vm_name AS worker,
    placement_region AS region, placement_zone AS zone, placement_machine AS machine,
    vm_match_method AS attribution, round(duration_s, 1) AS runtime_s,
    round(amortized_cost_usd, 4) AS estimated_spend_usd
FROM ({placements}) ORDER BY started_at DESC, workflow_id DESC LIMIT 200
""",
            0,
            details_y + 12,
            h=11,
            overrides=[
                money("estimated_spend_usd"),
                dashboards.col_override("runtime_s", unit="s", decimals=1),
            ],
            description=(
                "Latest 200 started job executions, including mutation shards and attribution "
                "method. Catalog rows above always describe the current configuration."
            ),
        ),
    ]
    return {
        "uid": "ci-machine-pricing",
        "title": "CI Machine Pricing & Job Placements",
        "tags": ["ci-intel", "pricing", "gcp", "placement"],
        "timezone": "browser",
        "schemaVersion": 40,
        "version": 1,
        "refresh": "5m",
        "time": {"from": "now-30d", "to": "now"},
        "templating": {
            "list": [
                dashboards.query_var(
                    "profile",
                    "Profile",
                    f"SELECT DISTINCT profile FROM ({candidates}) ORDER BY profile",
                ),
                dashboards.query_var(
                    "region",
                    "Region",
                    f"SELECT DISTINCT region FROM ({candidates}) UNION DISTINCT "
                    "SELECT if(empty(region), 'Unknown', region) AS region "
                    "FROM ci_intel.v_workflow_runs ORDER BY region",
                ),
                dashboards.query_var(
                    "job",
                    "Job (actual runs)",
                    "SELECT DISTINCT workflow_name FROM ci_intel.v_workflow_runs "
                    "ORDER BY workflow_name",
                ),
            ]
        },
        "panels": panels,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workers-config", type=Path, default=WORKERS_CONFIG)
    parser.add_argument("--workflows-dir", type=Path, default=WORKFLOWS_DIR)
    args = parser.parse_args()
    dashboard = build_machine_pricing_dashboard(args.workers_config, args.workflows_dir)
    for directory in (
        Path(__file__).resolve().parent / "dashboards",
        Path("/home/administrator/Programs/grafana/dashboards"),
    ):
        if not directory.parent.is_dir():
            continue
        directory.mkdir(exist_ok=True)
        target = directory / "ci-machine-pricing.json"
        temporary = target.with_suffix(".tmp")
        temporary.write_text(json.dumps(dashboard, indent=2) + "\n", encoding="utf-8")
        temporary.replace(target)
        print(f"Wrote {target}")


if __name__ == "__main__":
    main()
