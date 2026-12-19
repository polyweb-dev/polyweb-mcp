#!/usr/bin/env python3
"""CI Intelligence Collector (Phase 1): GCP Audit Logs + Woodpecker + Gitea -> ClickHouse.

Out-of-band, zero external dependencies (Python 3.11+ stdlib only), idempotent via
ClickHouse ReplacingMergeTree(updated_at). Never touches or blocks CI execution.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import fcntl
import io
import json
import logging
import os
import shlex
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import clickhouse_client
import parsers
import pricing

SCRIPT_DIR = Path(__file__).resolve().parent
SCHEMA_FILE = SCRIPT_DIR / "schema.sql"

logging.basicConfig(
    level=logging.INFO,
    format="[%(asctime)s] [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("ci-intel")


def parse_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.removeprefix("export ").split("=", 1)
        parts = shlex.split(val, comments=True)
        values[key.strip()] = parts[0] if parts else ""
    return values


def load_config(env_path: Path | None = None) -> dict[str, str]:
    cfg: dict[str, str] = {}
    # Fallback chain: existing local tool .env files -> ci-intel/.env -> process env
    for candidate in (
        Path("/home/administrator/Programs/gcp-ci-worker/.env"),
        Path("/home/administrator/Projects/polyweb-mcp/.env"),
        SCRIPT_DIR / ".env",
        env_path,
    ):
        if candidate is not None and candidate.is_file():
            cfg.update({k: v for k, v in parse_env_file(candidate).items() if v})

    # Also support reading writer password from private/clickhouse-writer-password
    priv_pw = SCRIPT_DIR / "private" / "clickhouse-writer-password"
    if not cfg.get("CLICKHOUSE_WRITER_PASSWORD") and priv_pw.is_file():
        cfg["CLICKHOUSE_WRITER_PASSWORD"] = priv_pw.read_text(encoding="utf-8").strip()

    for key in (
        "CLICKHOUSE_URL",
        "CLICKHOUSE_USER",
        "CLICKHOUSE_WRITER_PASSWORD",
        "CLICKHOUSE_DATABASE",
        "WOODPECKER_URL",
        "WOODPECKER_API_TOKEN",
        "GITEA_BASE_URL",
        "GITEA_DOWNLOAD_TOKEN",
        "GITEA_OWNER",
        "GCP_PROJECT_ID",
    ):
        if os.environ.get(key):
            cfg[key] = os.environ[key]

    cfg.setdefault("CLICKHOUSE_URL", "http://127.0.0.1:18123")
    cfg.setdefault("CLICKHOUSE_USER", "ci_intel_writer")
    cfg.setdefault("CLICKHOUSE_DATABASE", "ci_intel")
    cfg.setdefault("WOODPECKER_URL", "http://127.0.0.1:8000")
    cfg.setdefault("GITEA_LOCAL_URL", "http://127.0.0.1:3040")
    cfg.setdefault("GITEA_OWNER", "polyweb")
    cfg.setdefault("GCP_PROJECT_ID", "polyweb-513423")
    return cfg


def http_json(url: str, headers: dict[str, str], timeout: float = 20.0) -> Any:
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
    return json.loads(raw.decode("utf-8")) if raw.strip() else None


class HttpRangeReader(io.RawIOBase):
    """Seekable HTTP Range reader so zipfile reads only central dir + small JSON/XML entries."""

    def __init__(self, url: str, headers: dict[str, str], timeout: float = 30.0) -> None:
        self._url = url
        self._headers = headers
        self._timeout = timeout
        self._pos = 0
        # Probe size via HEAD
        req = urllib.request.Request(url, headers=headers, method="HEAD")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            cl = resp.headers.get("Content-Length")
            if not cl:
                raise ValueError("Server did not return Content-Length")
            self._size = int(cl)
        # Pre-fetch tail (last 64 KiB) so zipfile central directory lookup takes 1 HTTP call
        tail_size = min(self._size, 65536)
        self._tail_start = self._size - tail_size
        self._tail_buf = self._fetch_range(self._tail_start, self._size - 1) if tail_size > 0 else b""

    def _fetch_range(self, start: int, end: int) -> bytes:
        hdrs = {**self._headers, "Range": f"bytes={start}-{end}"}
        req = urllib.request.Request(self._url, headers=hdrs)
        with urllib.request.urlopen(req, timeout=self._timeout) as resp:
            if resp.status not in (200, 206):
                raise RuntimeError(f"Unexpected HTTP {resp.status}")
            return resp.read()

    def seekable(self) -> bool:
        return True

    def readable(self) -> bool:
        return True

    def tell(self) -> int:
        return self._pos

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        if whence == io.SEEK_SET:
            self._pos = max(0, min(self._size, offset))
        elif whence == io.SEEK_CUR:
            self._pos = max(0, min(self._size, self._pos + offset))
        elif whence == io.SEEK_END:
            self._pos = max(0, min(self._size, self._size + offset))
        return self._pos

    def read(self, size: int = -1) -> bytes:
        if self._pos >= self._size:
            return b""
        if size is None or size < 0:
            end = self._size - 1
        else:
            if size == 0:
                return b""
            end = min(self._size - 1, self._pos + size - 1)
        if self._pos >= self._tail_start:
            rel = self._pos - self._tail_start
            chunk = self._tail_buf[rel : rel + (end - self._pos + 1)]
        else:
            chunk = self._fetch_range(self._pos, end)
        self._pos += len(chunk)
        return chunk


def fetch_gcp_audit_logs(
    project_id: str, since_iso: str, freshness: str = "120d"
) -> list[dict[str, Any]]:
    """Fetch Compute Engine VM lifecycle audit logs since ISO8601 UTC timestamp."""
    flt = (
        'resource.type="gce_instance" '
        'AND (protoPayload.methodName="v1.compute.instances.insert" '
        'OR protoPayload.methodName="v1.compute.instances.delete" '
        'OR protoPayload.methodName:"preempted" '
        'OR protoPayload.methodName:"guestTerminate" '
        'OR protoPayload.methodName:"hostError") '
        f'AND timestamp>="{since_iso}"'
    )
    cmd = [
        "gcloud",
        "logging",
        "read",
        f"--project={project_id}",
        flt,
        f"--freshness={freshness}",
        "--format=json",
    ]
    logger.info("Querying GCP audit logs since %s (project=%s)...", since_iso, project_id)
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=600)
    except subprocess.CalledProcessError as exc:
        logger.error("gcloud logging read failed: %s", (exc.stderr or "").strip())
        raise
    data = json.loads(proc.stdout) if proc.stdout.strip() else []
    logger.info("Fetched %d GCP audit log entries.", len(data))
    return data if isinstance(data, list) else []


def fetch_woodpecker_data(
    server_url: str,
    token: str,
    min_created_ts: float,
    max_pages_per_repo: int = 40,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[int, str]]:
    """Fetch active repos' pipelines, workflows, steps, and live agents from Woodpecker."""
    base = server_url.rstrip("/")
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}

    agents_raw = http_json(f"{base}/api/agents?page=1&perPage=100", headers) or []
    agent_id_to_name: dict[int, str] = {
        int(a["id"]): str(a.get("name") or "")
        for a in agents_raw
        if a.get("id") and a.get("name")
    }

    repos = http_json(f"{base}/api/user/repos", headers) or []
    active_repos = [r for r in repos if r.get("active", True)]
    logger.info(
        "Found %d active Woodpecker repos (%d live agents).",
        len(active_repos),
        len(agent_id_to_name),
    )

    workflow_rows: list[dict[str, Any]] = []
    step_rows: list[dict[str, Any]] = []

    for repo in active_repos:
        repo_id = int(repo["id"])
        repo_name = str(repo.get("full_name") or f"repo-{repo_id}")
        pipeline_numbers: list[int] = []
        for page in range(1, max_pages_per_repo + 1):
            batch = (
                http_json(
                    f"{base}/api/repos/{repo_id}/pipelines?page={page}&perPage=50",
                    headers,
                )
                or []
            )
            if not batch:
                break
            stop = False
            for summary in batch:
                created = float(summary.get("created") or 0)
                if created and created < min_created_ts:
                    stop = True
                    continue
                pipeline_numbers.append(int(summary["number"]))
            if stop or len(batch) < 50:
                break

        logger.info("Fetching %d pipelines for %s...", len(pipeline_numbers), repo_name)

        def fetch_detail(num: int) -> dict[str, Any] | None:
            try:
                return http_json(f"{base}/api/repos/{repo_id}/pipelines/{num}", headers)
            except Exception as exc:
                logger.warning("Failed to fetch %s pipeline #%d: %s", repo_name, num, exc)
                return None

        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            details = list(pool.map(fetch_detail, pipeline_numbers))

        for p in details:
            if not p:
                continue
            p_num = int(p.get("number") or 0)
            p_id = int(p.get("id") or 0)
            p_created = float(p.get("created") or p.get("started") or 0)
            branch = str(p.get("branch") or "")
            commit_sha = str(p.get("commit") or "")
            event = str(p.get("event") or "")
            author = str(p.get("author") or p.get("sender") or "")
            reruns = int(p.get("rerun_count") or 0)

            for wf in p.get("workflows") or []:
                wf_id = int(wf.get("id") or 0)
                wf_pid = int(wf.get("pid") or 0)
                wf_name = str(wf.get("name") or "")
                environ = wf.get("environ") or {}
                shard = str(environ.get("SHARD") or "") if isinstance(environ, dict) else ""
                state = str(wf.get("state") or p.get("status") or "")
                started_ts = float(wf.get("started") or 0) or None
                finished_ts = float(wf.get("finished") or 0) or None
                queue_wait = (
                    max(0.0, started_ts - p_created)
                    if started_ts and p_created
                    else 0.0
                )
                duration_s = (
                    max(0.0, finished_ts - started_ts)
                    if started_ts and finished_ts and finished_ts >= started_ts
                    else 0.0
                )
                agent_id = int(wf.get("agent_id") or 0)
                steps = wf.get("children") or []
                timed_out = int(any(int(s.get("exit_code") or 0) == 124 for s in steps))

                workflow_rows.append(
                    {
                        "repo_id": repo_id,
                        "repo_full_name": repo_name,
                        "pipeline_id": p_id,
                        "pipeline_number": p_num,
                        "workflow_id": wf_id,
                        "workflow_pid": wf_pid,
                        "workflow_name": wf_name,
                        "shard": shard,
                        "branch": branch,
                        "commit_sha": commit_sha,
                        "event": event,
                        "author": author,
                        "reruns": reruns,
                        "status": state,
                        "created_ts": p_created,
                        "started_ts": started_ts,
                        "finished_ts": finished_ts,
                        "queue_wait_s": round(queue_wait, 3),
                        "duration_s": round(duration_s, 3),
                        "agent_id": agent_id,
                        "vm_name": "",
                        "vm_match_method": "unmatched",
                        "profile": parsers.infer_workflow_profile(wf_name),
                        "machine_type": "",
                        "vcpus": 0,
                        "region": "",
                        "zone": "",
                        "preempted": 0,
                        "timed_out": timed_out,
                        "tests_total": 0,
                        "tests_failed": 0,
                        "tests_skipped": 0,
                        "direct_cost_usd": 0.0,
                        "amortized_cost_usd": 0.0,
                    }
                )

                for s in steps:
                    s_started = float(s.get("started") or 0) or started_ts or p_created
                    s_finished = float(s.get("finished") or 0) or None
                    s_dur = (
                        max(0.0, s_finished - s_started)
                        if s_finished and s_started and s_finished >= s_started
                        else 0.0
                    )
                    exit_code = int(s.get("exit_code") or 0)
                    step_rows.append(
                        {
                            "repo_id": repo_id,
                            "repo_full_name": repo_name,
                            "pipeline_number": p_num,
                            "workflow_id": wf_id,
                            "workflow_name": wf_name,
                            "shard": shard,
                            "step_id": int(s.get("id") or 0),
                            "step_name": str(s.get("name") or ""),
                            "step_type": str(s.get("type") or ""),
                            "state": str(s.get("state") or ""),
                            "exit_code": exit_code,
                            "started_ts": s_started,
                            "finished_ts": s_finished,
                            "duration_s": round(s_dur, 3),
                            "vm_name": "",
                            "machine_type": "",
                            "cpu_model": "",
                            "cpus": 0,
                            "wall_ms": int(s_dur * 1000),
                            "cpu_ms": 0,
                            "cpu_user_ms": 0,
                            "cpu_system_ms": 0,
                            "cpu_util_pct": 0.0,
                            "cpu_throttled_ms": 0,
                            "memory_peak_mb": 0.0,
                            "oom_kills": 0,
                            "io_read_mb": 0.0,
                            "io_write_mb": 0.0,
                            "cpu_stall_ms": 0,
                            "memory_stall_ms": 0,
                            "io_stall_ms": 0,
                            "timed_out": 1 if exit_code == 124 else 0,
                            "has_cgroup_metrics": 0,
                        }
                    )

    logger.info(
        "Fetched %d workflow runs and %d steps from Woodpecker.",
        len(workflow_rows),
        len(step_rows),
    )
    return workflow_rows, step_rows, agent_id_to_name


def fetch_gitea_artifacts(
    base_url: str,
    token: str,
    owner: str,
    min_pipeline_number: int,
    already_seen_versions: set[str],
    max_workers: int = 8,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], list[str]]:
    """Fetch and parse new Gitea generic CI report bundles in memory."""
    base = base_url.rstrip("/")
    headers = {"Authorization": f"token {token}", "Accept": "application/json"}
    owner_q = urllib.parse.quote(owner, safe="")

    packages_to_fetch: list[tuple[str, str, float]] = []
    page = 1
    while page <= 60:
        url = f"{base}/api/v1/packages/{owner_q}?type=generic&limit=50&page={page}"
        batch = http_json(url, headers) or []
        if not batch:
            break
        for item in batch:
            name = str(item.get("name") or "")
            ver = str(item.get("version") or "")
            if not name.startswith("polyweb-") or not ver:
                continue
            if ver in already_seen_versions:
                continue
            parsed = parsers.parse_gitea_version(ver)
            if parsed and parsed[0] < min_pipeline_number:
                continue
            created_ts = parsers.parse_iso_ts(item.get("created_at")) or time.time()
            packages_to_fetch.append((name, ver, created_ts))
        if len(batch) < 50:
            break
        page += 1

    logger.info("Fetching %d new Gitea report bundles...", len(packages_to_fetch))

    all_step_metrics: list[dict[str, Any]] = []
    all_snapshots: list[dict[str, Any]] = []
    all_highlights: list[dict[str, Any]] = []
    processed_versions: list[str] = []

    def process_one(entry: tuple[str, str, float]) -> tuple[str, dict[str, Any] | None, float]:
        pkg_name, ver, created_ts = entry
        dl_url = (
            f"{base}/api/packages/{owner_q}/generic/"
            f"{urllib.parse.quote(pkg_name, safe='')}/"
            f"{urllib.parse.quote(ver, safe='')}/reports.zip"
        )
        try:
            reader = HttpRangeReader(
                dl_url,
                {"Authorization": f"token {token}", "Accept": "application/octet-stream"},
                timeout=30.0,
            )
            return ver, parsers.parse_gitea_report_zip(reader, pkg_name, ver), created_ts
        except Exception as exc:
            logger.debug("Skipping Gitea %s/%s: %s", pkg_name, ver, exc)
            return ver, None, created_ts

    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
        for idx, (ver, parsed_zip, created_ts) in enumerate(
            pool.map(process_one, packages_to_fetch), start=1
        ):
            if idx % 200 == 0 or idx == len(packages_to_fetch):
                logger.info("Gitea artifact progress: %d/%d", idx, len(packages_to_fetch))
            if parsed_zip is None:
                continue
            processed_versions.append(ver)
            all_step_metrics.extend(parsed_zip["step_metrics"])
            for snap in parsed_zip["quality_snapshots"]:
                snap["recorded_ts"] = created_ts
                all_snapshots.append(snap)
            for hl in parsed_zip["test_highlights"]:
                hl["recorded_ts"] = created_ts
                all_highlights.append(hl)

    logger.info(
        "Parsed %d Gitea bundles -> %d step metric files, %d quality snapshots, %d test highlights.",
        len(processed_versions),
        len(all_step_metrics),
        len(all_snapshots),
        len(all_highlights),
    )
    return all_step_metrics, all_snapshots, all_highlights, processed_versions


def seed_pricing(
    ch: clickhouse_client.ClickHouseClient,
    now_str: str,
    rates: tuple[pricing.PricingRate, ...] = pricing.DEFAULT_PRICING_RATES,
) -> int:
    rows = [
        {
            "region": r.region,
            "machine_family": r.machine_family,
            "provisioning_model": r.provisioning_model,
            "effective_from": r.effective_from,
            "vcpu_usd_per_hour": r.vcpu_usd_per_hour,
            "ram_gib_usd_per_hour": r.ram_gib_usd_per_hour,
            "pd_balanced_gib_usd_per_month": r.pd_balanced_gib_usd_per_month,
            "pd_standard_gib_usd_per_month": r.pd_standard_gib_usd_per_month,
            "pd_ssd_gib_usd_per_month": r.pd_ssd_gib_usd_per_month,
            "external_ip_usd_per_hour": r.external_ip_usd_per_hour,
            "notes": r.notes,
            "updated_at": now_str,
        }
        for r in rates
    ]
    return ch.insert_json_rows("ci_intel.gcp_pricing", rows)


def recompute_all_costs(
    ch: clickhouse_client.ClickHouseClient,
    now_str: str,
    rates: tuple[pricing.PricingRate, ...],
) -> tuple[int, int]:
    """Recalculate VM & workflow cost columns in ClickHouse using the provided rates."""
    vm_rows = ch.query_json_rows("SELECT * FROM ci_intel.v_vm_instances")
    wf_rows = ch.query_json_rows("SELECT * FROM ci_intel.v_workflow_runs")

    vm_by_name: dict[str, dict[str, Any]] = {}
    updated_vms: list[dict[str, Any]] = []
    for v in vm_rows:
        billed_s = float(v.get("billed_seconds") or 0.0)
        cost = pricing.estimate_vm_cost(
            duration_seconds=billed_s,
            vcpus=int(v.get("vcpus") or 0),
            memory_gb=float(v.get("memory_gb") or 0.0),
            boot_disk_gb=int(v.get("boot_disk_gb") or 20),
            boot_disk_type=str(v.get("boot_disk_type") or "pd-balanced"),
            region=str(v.get("region") or ""),
            machine_family=str(v.get("machine_family") or ""),
            provisioning_model=str(v.get("provisioning_model") or "SPOT"),
            rates=rates,
        )
        v["estimated_compute_cost_usd"] = cost.compute_usd
        v["estimated_disk_cost_usd"] = cost.disk_usd
        v["estimated_ip_cost_usd"] = cost.ip_usd
        v["estimated_total_cost_usd"] = round(cost.total_usd, 6)
        v["updated_at"] = now_str
        vm_by_name[str(v["vm_name"])] = v
        updated_vms.append(v)

    wfs_by_vm: dict[str, list[dict[str, Any]]] = {}
    for w in wf_rows:
        vm_name = str(w.get("vm_name") or "")
        if vm_name in vm_by_name:
            wfs_by_vm.setdefault(vm_name, []).append(w)

    updated_wfs: list[dict[str, Any]] = []
    for vm_name, group in wfs_by_vm.items():
        vm = vm_by_name[vm_name]
        billed_s = float(vm.get("billed_seconds") or 0.0)
        vm_total = float(vm.get("estimated_total_cost_usd") or 0.0)
        usd_per_sec = vm_total / billed_s if billed_s > 0 else 0.0
        total_dur = sum(max(0.0, float(w.get("duration_s") or 0.0)) for w in group)
        for w in group:
            dur = max(0.0, float(w.get("duration_s") or 0.0))
            w["direct_cost_usd"] = round(dur * usd_per_sec, 6)
            if total_dur > 0:
                w["amortized_cost_usd"] = round(vm_total * (dur / total_dur), 6)
            else:
                w["amortized_cost_usd"] = round(vm_total / len(group), 6)
            w["updated_at"] = now_str
            updated_wfs.append(w)

    n_vm = ch.insert_json_rows("ci_intel.vm_instances", updated_vms)
    n_wf = ch.insert_json_rows("ci_intel.workflow_runs", updated_wfs)
    return n_vm, n_wf


def sync_bigquery_billing_actuals(
    ch: clickhouse_client.ClickHouseClient,
    project_id: str,
    dataset: str,
    now_str: str,
    lookback_days: int = 90,
) -> int:
    """Pull actual invoiced daily SKU costs from GCP BigQuery Billing Export if configured."""
    try:
        token = subprocess.check_output(
            ["gcloud", "auth", "print-access-token"], text=True, timeout=20
        ).strip()
    except Exception as exc:
        logger.debug("Skipping BigQuery billing sync (gcloud auth unavailable): %s", exc)
        return 0

    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    tables_url = (
        f"https://bigquery.googleapis.com/bigquery/v2/projects/{project_id}"
        f"/datasets/{dataset}/tables?maxResults=20"
    )
    try:
        listing = http_json(tables_url, headers, timeout=15.0) or {}
    except Exception as exc:
        logger.debug("BigQuery dataset %s.%s not readable yet: %s", project_id, dataset, exc)
        return 0

    export_tables = [
        t["tableReference"]["tableId"]
        for t in listing.get("tables") or []
        if str(t.get("tableReference", {}).get("tableId", "")).startswith("gcp_billing_export_v1_")
    ]
    if not export_tables:
        logger.info(
            "BigQuery dataset %s.%s has no gcp_billing_export_v1_* table yet "
            "(enable Billing Export in GCP Console to populate actuals).",
            project_id,
            dataset,
        )
        return 0

    table_id = sorted(export_tables)[-1]
    query_sql = f"""
SELECT
  FORMAT_DATE('%Y-%m-%d', DATE(usage_start_time)) AS usage_date,
  IFNULL(invoice.month, FORMAT_DATE('%Y%m', DATE(usage_start_time))) AS invoice_month,
  IFNULL(project.id, '') AS project_id,
  IFNULL(service.description, '') AS service_description,
  IFNULL(sku.id, '') AS sku_id,
  IFNULL(sku.description, '') AS sku_description,
  IFNULL(location.region, 'global') AS region,
  IFNULL(currency, 'USD') AS currency,
  SUM(usage.amount) AS usage_amount,
  ANY_VALUE(IFNULL(usage.unit, '')) AS usage_unit,
  SUM(cost) AS gross_cost,
  SUM(IFNULL((SELECT SUM(c.amount) FROM UNNEST(credits) c), 0)) AS credits,
  SUM(cost) + SUM(IFNULL((SELECT SUM(c.amount) FROM UNNEST(credits) c), 0)) AS net_cost
FROM `{project_id}.{dataset}.{table_id}`
WHERE DATE(usage_start_time) >= DATE_SUB(CURRENT_DATE(), INTERVAL {int(lookback_days)} DAY)
GROUP BY usage_date, invoice_month, project_id, service_description, sku_id, sku_description, region, currency
"""
    q_url = f"https://bigquery.googleapis.com/bigquery/v2/projects/{project_id}/queries"
    req = urllib.request.Request(
        q_url,
        data=json.dumps({"query": query_sql, "useLegacySql": False, "maxResults": 10000}).encode(),
        headers=headers,
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        res = json.loads(resp.read())

    fields = [f["name"] for f in (res.get("schema") or {}).get("fields", [])]
    rows: list[dict[str, Any]] = []
    for raw_row in res.get("rows") or []:
        vals = [cell.get("v") for cell in raw_row.get("f") or []]
        rec = dict(zip(fields, vals, strict=False))
        rows.append(
            {
                "usage_date": str(rec.get("usage_date") or ""),
                "invoice_month": str(rec.get("invoice_month") or ""),
                "project_id": str(rec.get("project_id") or ""),
                "service_description": str(rec.get("service_description") or ""),
                "sku_id": str(rec.get("sku_id") or ""),
                "sku_description": str(rec.get("sku_description") or ""),
                "region": str(rec.get("region") or "global"),
                "currency": str(rec.get("currency") or "USD"),
                "usage_amount": float(rec.get("usage_amount") or 0.0),
                "usage_unit": str(rec.get("usage_unit") or ""),
                "gross_cost": round(float(rec.get("gross_cost") or 0.0), 6),
                "credits": round(float(rec.get("credits") or 0.0), 6),
                "net_cost": round(float(rec.get("net_cost") or 0.0), 6),
                "updated_at": now_str,
            }
        )
    if not rows:
        return 0
    inserted = ch.insert_json_rows("ci_intel.gcp_billing_actuals", rows)
    logger.info("Synced %d daily SKU billing rows from BigQuery (%s).", inserted, table_id)
    return inserted


def enrich_workflows_and_steps(
    workflows: list[dict[str, Any]],
    steps: list[dict[str, Any]],
    gitea_step_metrics: list[dict[str, Any]],
    quality_snapshots: list[dict[str, Any]],
) -> None:
    """Attach Gitea cgroup step metrics and JUnit test totals onto Woodpecker records."""
    # Index workflows by (repo, pipeline_number, workflow_name, shard)
    wf_index: dict[tuple[str, int, str, str], dict[str, Any]] = {}
    for wf in workflows:
        key = (wf["repo_full_name"], wf["pipeline_number"], wf["workflow_name"], wf["shard"])
        wf_index[key] = wf

    # Index steps by (repo, pipeline_number, workflow_name, shard, step_name)
    step_index: dict[tuple[str, int, str, str, str], dict[str, Any]] = {}
    for st in steps:
        key = (
            st["repo_full_name"],
            st["pipeline_number"],
            st["workflow_name"],
            st["shard"],
            st["step_name"],
        )
        step_index[key] = st

    # Apply Gitea cgroup step metrics
    for m in gitea_step_metrics:
        repo = str(m.get("repo_full_name") or "polyweb-dev/polyweb-mcp")
        p_num = int(m.get("pipeline_number") or 0)
        wf_name = str(m.get("workflow_name") or "")
        shard = str(m.get("shard") or "")
        step_name = str(m.get("step") or "")
        machine = str(m.get("machine") or "")
        machine_type = str(m.get("machine_type") or "")

        wf = wf_index.get((repo, p_num, wf_name, shard)) or wf_index.get(
            (repo, p_num, wf_name, "")
        )
        if wf and machine:
            wf["vm_name"] = machine
        if wf and machine_type and not wf.get("machine_type"):
            wf["machine_type"] = machine_type

        st = step_index.get((repo, p_num, wf_name, shard, step_name)) or step_index.get(
            (repo, p_num, wf_name, "", step_name)
        )
        if st is None and wf_name == "code-quality-crap" and step_name == "code-quality-crap":
            st = step_index.get((repo, p_num, wf_name, shard, "crap-report")) or step_index.get(
                (repo, p_num, wf_name, "", "crap-report")
            )
        if st is None and wf is not None:
            # Match main non-clone/non-upload step of that workflow if log basename differs
            candidates = [
                s
                for s in steps
                if s["workflow_id"] == wf["workflow_id"]
                and s["step_type"] != "clone"
                and "upload" not in s["step_name"]
            ]
            if len(candidates) == 1:
                st = candidates[0]

        if st is not None:
            wall_ms = int(m.get("wall_ms") or st["wall_ms"] or 0)
            cpu_ms = int(m.get("cpu_ms") or 0)
            cpus = int(m.get("cpus") or 0)
            util = round(100.0 * cpu_ms / (wall_ms * cpus), 2) if wall_ms > 0 and cpus > 0 else 0.0
            st.update(
                {
                    "vm_name": machine or st["vm_name"],
                    "machine_type": machine_type or st["machine_type"],
                    "cpu_model": str(m.get("cpu_model") or ""),
                    "cpus": cpus,
                    "wall_ms": wall_ms,
                    "cpu_ms": cpu_ms,
                    "cpu_user_ms": int(m.get("cpu_user_ms") or 0),
                    "cpu_system_ms": int(m.get("cpu_system_ms") or 0),
                    "cpu_util_pct": util,
                    "cpu_throttled_ms": int(m.get("cpu_throttled_ms") or 0),
                    "memory_peak_mb": round(float(m.get("memory_peak_bytes") or 0) / 1048576.0, 2),
                    "oom_kills": int(m.get("oom_kills") or 0),
                    "io_read_mb": round(float(m.get("io_read_bytes") or 0) / 1048576.0, 2),
                    "io_write_mb": round(float(m.get("io_write_bytes") or 0) / 1048576.0, 2),
                    "cpu_stall_ms": int(m.get("cpu_stall_ms") or 0),
                    "memory_stall_ms": int(m.get("memory_stall_ms") or 0),
                    "io_stall_ms": int(m.get("io_stall_ms") or 0),
                    "timed_out": 1 if m.get("timed_out") else st["timed_out"],
                    "has_cgroup_metrics": 1,
                }
            )

    # Roll up JUnit test counts into workflow_runs
    for snap in quality_snapshots:
        if snap["tests_total"] <= 0:
            continue
        wf = wf_index.get(
            (
                snap["repo_full_name"],
                snap["pipeline_number"],
                snap["workflow_name"],
                snap["shard"],
            )
        ) or wf_index.get(
            (snap["repo_full_name"], snap["pipeline_number"], snap["workflow_name"], "")
        )
        if wf:
            wf["tests_total"] += int(snap["tests_total"])
            wf["tests_failed"] += int(snap["tests_failed"]) + int(snap["tests_errors"])
            wf["tests_skipped"] += int(snap["tests_skipped"])


def run_sync(args: argparse.Namespace) -> int:
    cfg = load_config(Path(args.env_file) if args.env_file else None)
    now_ts = time.time()
    now_str = parsers.fmt_dt(now_ts)
    assert now_str is not None

    ch = clickhouse_client.ClickHouseClient(
        url=cfg["CLICKHOUSE_URL"],
        user=cfg["CLICKHOUSE_USER"],
        password=cfg.get("CLICKHOUSE_WRITER_PASSWORD", ""),
        database=cfg["CLICKHOUSE_DATABASE"],
    )

    if args.init_schema:
        logger.info("Applying ClickHouse schema from %s...", SCHEMA_FILE)
        ch.execute_script(SCHEMA_FILE.read_text(encoding="utf-8"))
        seeded = seed_pricing(ch, now_str)
        logger.info("Schema applied and %d pricing rates seeded.", seeded)
        if (
            not args.backfill
            and not args.incremental
            and not args.refresh_pricing
            and not args.recompute_costs
        ):
            return 0

    live_rates = pricing.DEFAULT_PRICING_RATES
    if args.refresh_pricing:
        logger.info("Fetching live GCP Compute Engine SKU prices from Cloud Billing Catalog API...")
        live_rates = pricing.fetch_live_gcp_pricing(cfg["GCP_PROJECT_ID"])
        seeded = seed_pricing(ch, now_str, rates=live_rates)
        logger.info("Updated %d live GCP pricing rates in ci_intel.gcp_pricing.", seeded)

    if args.recompute_costs:
        n_vm, n_wf = recompute_all_costs(ch, now_str, live_rates)
        logger.info("Recomputed costs for %d VMs and %d workflow runs.", n_vm, n_wf)
        if not args.backfill and not args.incremental:
            sync_bigquery_billing_actuals(
                ch, cfg["GCP_PROJECT_ID"], cfg.get("GCP_BILLING_BQ_DATASET", "billing_export"), now_str
            )
            return 0

    if not args.backfill and not args.incremental:
        return 0

    # Determine sync window
    seen_versions: set[str] = set()
    if args.backfill:
        since_dt = datetime.now(tz=UTC) - timedelta(days=args.days)
        min_pipeline_num = 1
    else:
        # Incremental: look back 24h by default (safe overlap for ReplacingMergeTree + long VMs)
        since_dt = datetime.now(tz=UTC) - timedelta(hours=args.hours)
        min_pipeline_num = 1
        try:
            rows = ch.query_json_rows(
                "SELECT DISTINCT artifact_version FROM ci_intel.quality_snapshots "
                "WHERE artifact_version != ''"
            )
            seen_versions = {str(r["artifact_version"]) for r in rows}
            p_rows = ch.query_json_rows(
                "SELECT max(pipeline_number) AS max_p FROM ci_intel.workflow_runs "
                "WHERE repo_id = 1"
            )
            max_p = int(p_rows[0]["max_p"] or 0) if p_rows else 0
            min_pipeline_num = max(1, max_p - 40)
        except Exception as exc:
            logger.warning("Could not load existing watermarks (first run?): %s", exc)

    since_iso = since_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    min_created_ts = since_dt.timestamp()

    # 1. Fetch GCP Audit Logs
    freshness = f"{args.days + 1}d" if args.backfill else f"{max(2, args.hours + 1)}h"
    gcp_entries = fetch_gcp_audit_logs(cfg["GCP_PROJECT_ID"], since_iso, freshness=freshness)
    vms = parsers.aggregate_gcp_audit_logs(gcp_entries)
    logger.info("Aggregated %d GCP VM lifecycle records.", len(vms))

    # 2. Fetch Woodpecker pipelines, workflows, steps, live agents
    wp_token = cfg.get("WOODPECKER_API_TOKEN", "")
    if not wp_token:
        logger.error("WOODPECKER_API_TOKEN is missing.")
        return 1
    workflows, steps, agent_id_to_name = fetch_woodpecker_data(
        cfg["WOODPECKER_URL"],
        wp_token,
        min_created_ts=min_created_ts,
        max_pages_per_repo=40 if args.backfill else 5,
    )

    # 3. Fetch Gitea artifacts (existing compact reports.zip, zero CI expansion)
    gitea_step_metrics: list[dict[str, Any]] = []
    quality_snapshots: list[dict[str, Any]] = []
    test_highlights: list[dict[str, Any]] = []
    gitea_url = cfg.get("GITEA_LOCAL_URL") or cfg.get("GITEA_BASE_URL", "")
    if not args.backfill:
        repo1_nums = [w["pipeline_number"] for w in workflows if w["repo_id"] == 1]
        if repo1_nums:
            min_pipeline_num = max(min_pipeline_num, min(repo1_nums))
    if not args.skip_gitea and gitea_url and cfg.get("GITEA_DOWNLOAD_TOKEN"):
        gitea_step_metrics, quality_snapshots, test_highlights, _ = fetch_gitea_artifacts(
            gitea_url,
            cfg["GITEA_DOWNLOAD_TOKEN"],
            cfg["GITEA_OWNER"],
            min_pipeline_number=min_pipeline_num,
            already_seen_versions=seen_versions,
            max_workers=args.workers,
        )

    # 4. Enrich workflows & steps, match to VMs, and attribute costs
    enrich_workflows_and_steps(workflows, steps, gitea_step_metrics, quality_snapshots)
    parsers.match_workflows_to_vms_and_attribute_costs(vms, workflows, agent_id_to_name, now_ts)

    # Propagate matched vm_name & machine_type onto steps missing them
    wf_by_id = {w["workflow_id"]: w for w in workflows}
    for st in steps:
        wf = wf_by_id.get(st["workflow_id"])
        if wf:
            if not st["vm_name"] and wf.get("vm_name"):
                st["vm_name"] = wf["vm_name"]
            if not st["machine_type"] and wf.get("machine_type"):
                st["machine_type"] = wf["machine_type"]
            if not st["cpus"] and wf.get("vcpus"):
                st["cpus"] = wf["vcpus"]

    # Match stats
    matched_count = sum(1 for w in workflows if w["vm_match_method"] != "unmatched")
    total_vm_cost = sum(v["estimated_total_cost_usd"] for v in vms.values())
    logger.info(
        "Summary: %d VMs ($%.2f est.), %d/%d workflows matched to VMs, %d steps, "
        "%d quality snapshots, %d test highlights.",
        len(vms),
        total_vm_cost,
        matched_count,
        len(workflows),
        len(steps),
        len(quality_snapshots),
        len(test_highlights),
    )

    if args.dry_run:
        return 0

    # 5. Format and insert into ClickHouse
    vm_rows = [
        {
            "vm_name": v["vm_name"],
            "gcp_instance_id": v["gcp_instance_id"],
            "profile": v["profile"],
            "machine_type": v["machine_type"],
            "machine_family": v["machine_family"],
            "vcpus": v["vcpus"],
            "memory_gb": v["memory_gb"],
            "boot_disk_gb": v["boot_disk_gb"],
            "boot_disk_type": v["boot_disk_type"],
            "image_family": v["image_family"],
            "region": v["region"],
            "zone": v["zone"],
            "provisioning_model": v["provisioning_model"],
            "max_run_duration_s": v["max_run_duration_s"],
            "created_at": parsers.fmt_dt(v["created_at"]),
            "deleted_at": parsers.fmt_dt(v["deleted_at"]),
            "billed_seconds": v["billed_seconds"],
            "active_seconds": v["active_seconds"],
            "idle_seconds": v["idle_seconds"],
            "workflows_run": v["workflows_run"],
            "preempted": v["preempted"],
            "termination_reason": v["termination_reason"],
            "estimated_compute_cost_usd": v["estimated_compute_cost_usd"],
            "estimated_disk_cost_usd": v["estimated_disk_cost_usd"],
            "estimated_ip_cost_usd": v["estimated_ip_cost_usd"],
            "estimated_total_cost_usd": v["estimated_total_cost_usd"],
            "updated_at": now_str,
        }
        for v in vms.values()
    ]

    wf_rows = [
        {
            "repo_id": w["repo_id"],
            "repo_full_name": w["repo_full_name"],
            "pipeline_id": w["pipeline_id"],
            "pipeline_number": w["pipeline_number"],
            "workflow_id": w["workflow_id"],
            "workflow_pid": w["workflow_pid"],
            "workflow_name": w["workflow_name"],
            "shard": w["shard"],
            "branch": w["branch"],
            "commit_sha": w["commit_sha"],
            "event": w["event"],
            "author": w["author"],
            "reruns": w["reruns"],
            "status": w["status"],
            "created_at": parsers.fmt_dt(w["created_ts"] or now_ts),
            "started_at": parsers.fmt_dt(w["started_ts"]),
            "finished_at": parsers.fmt_dt(w["finished_ts"]),
            "queue_wait_s": w["queue_wait_s"],
            "duration_s": w["duration_s"],
            "agent_id": w["agent_id"],
            "vm_name": w["vm_name"],
            "vm_match_method": w["vm_match_method"],
            "profile": w["profile"],
            "machine_type": w["machine_type"],
            "vcpus": w["vcpus"],
            "region": w["region"],
            "zone": w["zone"],
            "preempted": w["preempted"],
            "timed_out": w["timed_out"],
            "tests_total": w["tests_total"],
            "tests_failed": w["tests_failed"],
            "tests_skipped": w["tests_skipped"],
            "direct_cost_usd": w["direct_cost_usd"],
            "amortized_cost_usd": w["amortized_cost_usd"],
            "updated_at": now_str,
        }
        for w in workflows
    ]

    st_rows = [
        {
            "repo_id": s["repo_id"],
            "repo_full_name": s["repo_full_name"],
            "pipeline_number": s["pipeline_number"],
            "workflow_id": s["workflow_id"],
            "workflow_name": s["workflow_name"],
            "shard": s["shard"],
            "step_id": s["step_id"],
            "step_name": s["step_name"],
            "step_type": s["step_type"],
            "state": s["state"],
            "exit_code": s["exit_code"],
            "started_at": parsers.fmt_dt(s["started_ts"] or now_ts),
            "finished_at": parsers.fmt_dt(s["finished_ts"]),
            "duration_s": s["duration_s"],
            "vm_name": s["vm_name"],
            "machine_type": s["machine_type"],
            "cpu_model": s["cpu_model"],
            "cpus": s["cpus"],
            "wall_ms": s["wall_ms"],
            "cpu_ms": s["cpu_ms"],
            "cpu_user_ms": s["cpu_user_ms"],
            "cpu_system_ms": s["cpu_system_ms"],
            "cpu_util_pct": s["cpu_util_pct"],
            "cpu_throttled_ms": s["cpu_throttled_ms"],
            "memory_peak_mb": s["memory_peak_mb"],
            "oom_kills": s["oom_kills"],
            "io_read_mb": s["io_read_mb"],
            "io_write_mb": s["io_write_mb"],
            "cpu_stall_ms": s["cpu_stall_ms"],
            "memory_stall_ms": s["memory_stall_ms"],
            "io_stall_ms": s["io_stall_ms"],
            "timed_out": s["timed_out"],
            "has_cgroup_metrics": s["has_cgroup_metrics"],
            "updated_at": now_str,
        }
        for s in steps
    ]

    qs_rows = [
        {
            **{k: v for k, v in q.items() if k != "recorded_ts"},
            "recorded_at": parsers.fmt_dt(q.get("recorded_ts") or now_ts),
            "updated_at": now_str,
        }
        for q in quality_snapshots
    ]

    hl_rows = [
        {
            **{k: v for k, v in h.items() if k != "recorded_ts"},
            "run_date": parsers.fmt_date(h.get("recorded_ts") or now_ts),
            "recorded_at": parsers.fmt_dt(h.get("recorded_ts") or now_ts),
            "updated_at": now_str,
        }
        for h in test_highlights
    ]

    n_vm = ch.insert_json_rows("ci_intel.vm_instances", vm_rows)
    n_wf = ch.insert_json_rows("ci_intel.workflow_runs", wf_rows)
    n_st = ch.insert_json_rows("ci_intel.step_metrics", st_rows)
    n_qs = ch.insert_json_rows("ci_intel.quality_snapshots", qs_rows)
    n_hl = ch.insert_json_rows("ci_intel.test_case_highlights", hl_rows)
    n_bq = sync_bigquery_billing_actuals(
        ch,
        cfg["GCP_PROJECT_ID"],
        cfg.get("GCP_BILLING_BQ_DATASET", "billing_export"),
        now_str,
        lookback_days=args.days if args.backfill else 14,
    )
    ch.insert_json_rows(
        "ci_intel.sync_state",
        [
            {
                "source_key": "last_sync",
                "watermark": now_str,
                "items_processed": n_vm + n_wf + n_st + n_qs + n_hl + n_bq,
                "updated_at": now_str,
            }
        ],
    )
    logger.info(
        "Inserted into ClickHouse: vm_instances=%d, workflow_runs=%d, step_metrics=%d, "
        "quality_snapshots=%d, test_case_highlights=%d.",
        n_vm,
        n_wf,
        n_st,
        n_qs,
        n_hl,
    )
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="CI Intelligence ClickHouse collector")
    parser.add_argument("--env-file", help="Optional path to .env file")
    parser.add_argument("--init-schema", action="store_true", help="Apply schema.sql & seed pricing")
    parser.add_argument(
        "--refresh-pricing",
        action="store_true",
        help="Fetch live Compute Engine SKU rates from GCP Cloud Billing Catalog API",
    )
    parser.add_argument(
        "--recompute-costs",
        action="store_true",
        help="Recalculate stored VM and workflow costs using current pricing rates",
    )
    parser.add_argument("--backfill", action="store_true", help="Run full historical backfill")
    parser.add_argument(
        "--incremental",
        action="store_true",
        help="Run incremental sync (default when no other mode flag is set)",
    )
    parser.add_argument("--days", type=int, default=90, help="Lookback days for --backfill")
    parser.add_argument("--hours", type=int, default=24, help="Lookback hours for --incremental")
    parser.add_argument("--workers", type=int, default=8, help="Concurrent Gitea fetch workers")
    parser.add_argument("--skip-gitea", action="store_true", help="Skip Gitea artifact parsing")
    parser.add_argument("--dry-run", action="store_true", help="Collect and join without inserting")
    args = parser.parse_args()
    if not (
        args.init_schema
        or args.backfill
        or args.incremental
        or args.refresh_pricing
        or args.recompute_costs
    ):
        args.incremental = True
    lock_path = SCRIPT_DIR / ".sync.lock"
    with lock_path.open("w", encoding="utf-8") as lock_file:
        try:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            logger.info("Another ci-intel sync is already running; exiting cleanly.")
            return 0
        try:
            return run_sync(args)
        except clickhouse_client.ClickHouseError as exc:
            # Fail cleanly and loudly in logs, never affecting any CI service
            logger.error("ClickHouse unavailable (%s); skipping sync.", exc)
            return 2


if __name__ == "__main__":
    sys.exit(main())
