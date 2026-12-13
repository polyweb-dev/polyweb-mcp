"""Pure parsers and joiners for GCP Audit Logs, Woodpecker, and Gitea CI reports.

Zero external dependencies (Python 3.11+ stdlib only).
"""

from __future__ import annotations

import csv
import io
import json
import math
import re
import xml.etree.ElementTree as ET
import zipfile
from collections import defaultdict
from datetime import UTC, datetime
from typing import Any

import pricing

TOP_SLOWEST_PER_SUITE = 20
_VM_PROFILE_RE = re.compile(r"^gcp-spot-([a-z0-9_]+)-\d+$")
_GITEA_VERSION_RE = re.compile(
    r"^pipeline-(\d+)-r(\d+)(?:-([a-z][a-z0-9-]{0,39}))?-(\d+)$"
)


def parse_iso_ts(value: str | None) -> float | None:
    if not value:
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(text).timestamp()
    except ValueError:
        return None


def fmt_dt(ts: float | None) -> str | None:
    if ts is None or ts <= 0:
        return None
    return datetime.fromtimestamp(ts, tz=UTC).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]


def fmt_date(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=UTC).strftime("%Y-%m-%d")


def parse_profile_from_vm_name(vm_name: str) -> str:
    match = _VM_PROFILE_RE.match(vm_name)
    if match:
        return match.group(1)
    if vm_name.startswith("gcp-worker-"):
        return "manual"
    if "image-builder" in vm_name or "builder" in vm_name:
        return "image-builder"
    return "other"


def parse_gitea_version(version: str) -> tuple[int, int, str] | None:
    """Return (pipeline_number, reruns, variant) from a Gitea package version string."""
    match = _GITEA_VERSION_RE.match(version.strip())
    if not match:
        return None
    return int(match.group(1)), int(match.group(2)), match.group(3) or ""


def aggregate_gcp_audit_logs(entries: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Collapse GCP Compute Engine audit log entries into per-VM lifecycle records.

    Handles `instances.insert`, `instances.delete`, `preempted`, and `guestTerminate`
    across `operation.first` / `operation.last` pairs, and excludes failed `insert`
    operations (e.g. ZONE_RESOURCE_POOL_EXHAUSTED stockouts that never created a VM).
    """
    # Identify failed insert operation IDs first (status.code != 0 or severity == ERROR)
    failed_insert_ops: set[str] = set()
    for entry in entries:
        proto = entry.get("protoPayload") or {}
        method = str(proto.get("methodName") or "")
        if not method.endswith("compute.instances.insert"):
            continue
        status = proto.get("status") or {}
        op_id = str((entry.get("operation") or {}).get("id") or "")
        if status.get("code") not in (None, 0) or str(entry.get("severity") or "") == "ERROR":
            if op_id:
                failed_insert_ops.add(op_id)

    vms: dict[str, dict[str, Any]] = {}

    for entry in entries:
        proto = entry.get("protoPayload") or {}
        method = str(proto.get("methodName") or "")
        resource_name = str(proto.get("resourceName") or "")
        if "/instances/" not in resource_name:
            continue
        vm_name = resource_name.rsplit("/instances/", 1)[-1]
        if not vm_name:
            continue

        op = entry.get("operation") or {}
        op_id = str(op.get("id") or "")
        if method.endswith("compute.instances.insert"):
            status = proto.get("status") or {}
            if (
                (op_id and op_id in failed_insert_ops)
                or status.get("code") not in (None, 0)
                or str(entry.get("severity") or "") == "ERROR"
            ):
                continue

        ts = parse_iso_ts(entry.get("timestamp"))
        if ts is None:
            continue
        labels = (entry.get("resource") or {}).get("labels") or {}
        zone = str(labels.get("zone") or "")
        if not zone and "/zones/" in resource_name:
            zone = resource_name.split("/zones/", 1)[1].split("/", 1)[0]
        region = zone.rsplit("-", 1)[0] if "-" in zone else zone
        instance_id = str(labels.get("instance_id") or "")

        rec = vms.setdefault(
            vm_name,
            {
                "vm_name": vm_name,
                "gcp_instance_id": instance_id,
                "profile": parse_profile_from_vm_name(vm_name),
                "machine_type": "",
                "machine_family": "",
                "vcpus": 0,
                "memory_gb": 0.0,
                "boot_disk_gb": 20,
                "boot_disk_type": "pd-balanced",
                "image_family": "",
                "region": region,
                "zone": zone,
                "provisioning_model": "SPOT",
                "max_run_duration_s": 3600,
                "created_at": None,
                "deleted_at": None,
                "preempted": 0,
                "termination_reason": "unknown",
            },
        )
        if instance_id and not rec["gcp_instance_id"]:
            rec["gcp_instance_id"] = instance_id
        if zone and not rec["zone"]:
            rec["zone"] = zone
            rec["region"] = region

        is_first = bool(op.get("first"))
        is_last = bool(op.get("last"))

        if method.endswith("compute.instances.insert"):
            # Use operation.last (VM running/ready) or earliest timestamp as created_at.
            if rec["created_at"] is None or (is_first and ts < rec["created_at"]):
                rec["created_at"] = ts
            if zone:
                rec["zone"] = zone
                rec["region"] = region
            req = proto.get("request") or {}
            if mt := str(req.get("machineType") or ""):
                spec = pricing.parse_machine_spec(mt)
                rec["machine_type"] = spec.machine_type
                rec["machine_family"] = spec.machine_family
                rec["vcpus"] = spec.vcpus
                rec["memory_gb"] = spec.memory_gb
            sched = req.get("scheduling") or {}
            if pm := sched.get("provisioningModel"):
                rec["provisioning_model"] = str(pm).upper()
            elif sched.get("preemptible") is True:
                rec["provisioning_model"] = "SPOT"
            elif req and "scheduling" in req:
                rec["provisioning_model"] = "STANDARD"
            max_dur = (sched.get("maxRunDuration") or {}).get("seconds")
            if max_dur is not None:
                try:
                    rec["max_run_duration_s"] = int(max_dur)
                except (TypeError, ValueError):
                    pass
            disks = req.get("disks") or []
            if disks and isinstance(disks[0], dict):
                init = disks[0].get("initializeParams") or {}
                if sz := init.get("diskSizeGb"):
                    try:
                        rec["boot_disk_gb"] = int(sz)
                    except (TypeError, ValueError):
                        pass
                if dt := init.get("diskType"):
                    rec["boot_disk_type"] = str(dt).rsplit("/", 1)[-1]
                if src := init.get("sourceImage"):
                    rec["image_family"] = str(src).rsplit("/", 1)[-1]
            # Check labels for image builder role
            req_labels = req.get("labels") or []
            if isinstance(req_labels, list):
                for item in req_labels:
                    if item.get("key") == "role" and item.get("value") == "ci-image-builder":
                        rec["profile"] = "image-builder"
            elif isinstance(req_labels, dict):
                if req_labels.get("role") == "ci-image-builder":
                    rec["profile"] = "image-builder"

        elif "preempted" in method:
            rec["preempted"] = 1
            rec["termination_reason"] = "preempted"
            if rec["deleted_at"] is None or ts < rec["deleted_at"]:
                rec["deleted_at"] = ts

        elif "guestTerminate" in method or "hostError" in method:
            if rec["termination_reason"] not in {"preempted"}:
                rec["termination_reason"] = (
                    "guest_terminate" if "guestTerminate" in method else "host_error"
                )
            if rec["deleted_at"] is None or ts < rec["deleted_at"]:
                rec["deleted_at"] = ts

        elif method.endswith("compute.instances.delete"):
            if rec["termination_reason"] in {"unknown", ""}:
                rec["termination_reason"] = "deleted"
            # Prefer operation.last or latest delete timestamp if not preempted earlier
            if rec["preempted"] == 0:
                if rec["deleted_at"] is None or (is_last and ts > rec["deleted_at"]):
                    rec["deleted_at"] = ts

    # Filter out orphan deletes without inserts (e.g., before lookback window)
    cleaned: dict[str, dict[str, Any]] = {}
    for vm_name, rec in vms.items():
        if rec["created_at"] is None:
            continue
        cleaned[vm_name] = rec
    return cleaned


def _safe_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        num = float(value)
        return None if math.isnan(num) or math.isinf(num) else num
    except (TypeError, ValueError):
        return None


def _percentile(sorted_vals: list[float], pct: float) -> float | None:
    if not sorted_vals:
        return None
    idx = (len(sorted_vals) - 1) * (pct / 100.0)
    lo = math.floor(idx)
    hi = math.ceil(idx)
    if lo == hi:
        return round(sorted_vals[lo], 3)
    return round(sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (idx - lo), 3)


def parse_junit_xml(
    xml_bytes: bytes,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Parse JUnit XML into (suite_summary, highlight_test_cases)."""
    root = ET.fromstring(xml_bytes)
    suites = [root] if root.tag == "testsuite" else list(root.findall(".//testsuite"))
    if not suites and root.tag == "testsuites":
        suites = list(root)

    total = failed = errors = skipped = 0
    duration_s = 0.0
    all_cases: list[dict[str, Any]] = []

    for suite in suites:
        cases = list(suite.findall("testcase"))
        if cases:
            for tc in cases:
                total += 1
                wall_s = _safe_float(tc.attrib.get("time")) or 0.0
                duration_s += wall_s
                outcome = "passed"
                reason = ""
                if tc.find("failure") is not None:
                    failed += 1
                    outcome = "failed"
                    reason = (tc.find("failure").attrib.get("type") or "failure")[:120]  # type: ignore[union-attr]
                elif tc.find("error") is not None:
                    errors += 1
                    outcome = "error"
                    reason = (tc.find("error").attrib.get("type") or "error")[:120]  # type: ignore[union-attr]
                elif tc.find("skipped") is not None:
                    skipped += 1
                    outcome = "skipped"
                    reason = (tc.find("skipped").attrib.get("type") or "skipped")[:120]  # type: ignore[union-attr]

                props = {
                    p.attrib.get("name", ""): p.attrib.get("value", "")
                    for p in tc.findall("./properties/property")
                }
                all_cases.append(
                    {
                        "classname": (tc.attrib.get("classname") or "")[:240],
                        "test_name": (tc.attrib.get("name") or "")[:240],
                        "outcome": outcome,
                        "reason": reason,
                        "wall_s": round(
                            _safe_float(props.get("metric.wall_s")) or wall_s, 4
                        ),
                        "cpu_s": _safe_float(props.get("metric.cpu_s")),
                        "cpu_ratio": _safe_float(props.get("metric.cpu_ratio")),
                        "rss_mib": _safe_float(props.get("metric.rss_mib")),
                        "disk_read_mib": _safe_float(props.get("metric.disk_read_mib")),
                        "disk_write_mib": _safe_float(props.get("metric.disk_write_mib")),
                    }
                )
        else:
            total += int(suite.attrib.get("tests") or 0)
            failed += int(suite.attrib.get("failures") or 0)
            errors += int(suite.attrib.get("errors") or 0)
            skipped += int(suite.attrib.get("skipped") or 0)
            duration_s += _safe_float(suite.attrib.get("time")) or 0.0

    passed = max(0, total - failed - errors - skipped)
    summary = {
        "tests_total": total,
        "tests_passed": passed,
        "tests_failed": failed,
        "tests_errors": errors,
        "tests_skipped": skipped,
        "tests_duration_s": round(duration_s, 3),
    }

    # Keep all non-passing tests + top N slowest passing tests
    non_passing = [c for c in all_cases if c["outcome"] != "passed"]
    passing = sorted(
        (c for c in all_cases if c["outcome"] == "passed"),
        key=lambda c: c["wall_s"],
        reverse=True,
    )[:TOP_SLOWEST_PER_SUITE]
    for c in passing:
        c["reason"] = "slowest"
    return summary, non_passing + passing


def parse_gitea_report_zip(
    zip_source: bytes | Any,
    package_name: str,
    version: str,
) -> dict[str, Any]:
    """Extract compact structured telemetry from a Gitea reports.zip archive.

    Accepts raw bytes or any seekable file-like object (e.g. an HTTP Range reader)
    so only the central directory and small JSON/XML/CSV entries are fetched.
    """
    result: dict[str, Any] = {
        "metadata": {},
        "step_metrics": [],
        "quality_snapshots": [],
        "test_highlights": [],
    }
    parsed_ver = parse_gitea_version(version)
    default_pipeline = parsed_ver[0] if parsed_ver else 0
    default_shard = parsed_ver[2] if parsed_ver else ""
    default_workflow = package_name.removeprefix("polyweb-")

    file_obj = io.BytesIO(zip_source) if isinstance(zip_source, (bytes, bytearray)) else zip_source
    with zipfile.ZipFile(file_obj) as zf:
        names = set(zf.namelist())
        if "ci-metadata.json" in names:
            try:
                result["metadata"] = json.loads(zf.read("ci-metadata.json"))
            except (ValueError, KeyError):
                pass

        meta = result["metadata"]
        repo = str(meta.get("CI_REPO") or "polyweb-dev/polyweb-mcp")
        pipeline_num = int(meta.get("CI_PIPELINE_NUMBER") or default_pipeline or 0)
        workflow = str(meta.get("workflow") or default_workflow)
        branch = str(meta.get("CI_COMMIT_BRANCH") or "")
        commit_sha = str(meta.get("CI_COMMIT_SHA") or "")
        shard = default_shard

        # 1. Layer 3 step resource metrics: test_reports/ci-metrics/*.json
        for name in sorted(names):
            if name.startswith("test_reports/ci-metrics/") and name.endswith(".json"):
                try:
                    data = json.loads(zf.read(name))
                    if isinstance(data, dict) and data.get("step"):
                        result["step_metrics"].append(
                            {
                                "repo_full_name": repo,
                                "pipeline_number": pipeline_num,
                                "workflow_name": workflow,
                                "shard": shard,
                                **data,
                            }
                        )
                except (ValueError, KeyError):
                    continue

        # Accumulate quality snapshots keyed by suite_scope
        snapshots: dict[str, dict[str, Any]] = {}

        def get_snap(scope: str) -> dict[str, Any]:
            return snapshots.setdefault(
                scope,
                {
                    "repo_full_name": repo,
                    "pipeline_number": pipeline_num,
                    "workflow_name": workflow,
                    "shard": shard,
                    "suite_scope": scope,
                    "branch": branch,
                    "commit_sha": commit_sha,
                    "tests_total": 0,
                    "tests_passed": 0,
                    "tests_failed": 0,
                    "tests_errors": 0,
                    "tests_skipped": 0,
                    "tests_duration_s": 0.0,
                    "line_coverage_pct": None,
                    "branch_coverage_pct": None,
                    "statements_total": 0,
                    "statements_covered": 0,
                    "mutants_total": 0,
                    "mutants_killed": 0,
                    "mutants_survived": 0,
                    "mutants_timeout": 0,
                    "mutants_no_coverage": 0,
                    "mutation_score_pct": None,
                    "covered_mutation_score_pct": None,
                    "crap_functions_total": 0,
                    "crap_above_threshold": 0,
                    "crap_unscored": 0,
                    "crap_threshold": 0.0,
                    "latency_p50_ms": None,
                    "latency_p90_ms": None,
                    "latency_p95_ms": None,
                    "latency_p99_ms": None,
                    "latency_samples": 0,
                    "artifact_version": version,
                },
            )

        # 2. JUnit XML reports
        for name in sorted(names):
            if name.startswith("test_reports/junit/") and name.endswith(".xml"):
                scope = name.rsplit("/", 1)[-1].removesuffix(".xml")
                try:
                    summary, highlights = parse_junit_xml(zf.read(name))
                    snap = get_snap(scope)
                    snap.update(summary)
                    for item in highlights:
                        result["test_highlights"].append(
                            {
                                "repo_full_name": repo,
                                "pipeline_number": pipeline_num,
                                "workflow_name": workflow,
                                "shard": shard,
                                "suite_scope": scope,
                                "branch": branch,
                                **item,
                            }
                        )
                except ET.ParseError:
                    continue

        # 3. Backend coverage JSON
        for name in sorted(names):
            if name.startswith("coverage/backend/") and name.endswith("/coverage.json"):
                scope = "coverage-" + name.split("/")[2]
                try:
                    cov = json.loads(zf.read(name))
                    totals = cov.get("totals") or {}
                    snap = get_snap(scope)
                    snap["line_coverage_pct"] = _safe_float(
                        totals.get("percent_statements_covered")
                        or totals.get("percent_covered")
                    )
                    snap["branch_coverage_pct"] = _safe_float(
                        totals.get("percent_branches_covered")
                    )
                    snap["statements_total"] = int(totals.get("num_statements") or 0)
                    snap["statements_covered"] = int(totals.get("covered_lines") or 0)
                except (ValueError, KeyError, IndexError):
                    continue

        # 4. Mutmut summary JSON
        if "test_reports/mutation/summary.json" in names:
            try:
                mut = json.loads(zf.read("test_reports/mutation/summary.json"))
                counts = mut.get("counts") or {}
                snap = get_snap("mutmut")
                snap["mutants_total"] = int(mut.get("mutants") or 0)
                snap["mutants_killed"] = int(counts.get("killed") or 0)
                snap["mutants_survived"] = int(counts.get("survived") or 0)
                snap["mutants_timeout"] = int(counts.get("timeout") or 0)
                snap["mutants_no_coverage"] = int(
                    (counts.get("no tests") or 0) + (counts.get("not checked") or 0)
                )
                score = _safe_float(mut.get("score"))
                cov_score = _safe_float(mut.get("covered_score"))
                snap["mutation_score_pct"] = (
                    round(score * 100.0, 2) if score is not None and score <= 1.0 else score
                )
                snap["covered_mutation_score_pct"] = (
                    round(cov_score * 100.0, 2)
                    if cov_score is not None and cov_score <= 1.0
                    else cov_score
                )
            except (ValueError, KeyError):
                pass

        # 5. Stryker mutation JSON
        for name in sorted(names):
            if name.startswith("polyweb-ui/coverage/stryker/") and name.endswith("/mutation.json"):
                shard_dir = name.split("/")[3]
                try:
                    stryker = json.loads(zf.read(name))
                    killed = survived = timeout_c = no_cov = total_m = 0
                    for file_info in (stryker.get("files") or {}).values():
                        for m in file_info.get("mutants") or []:
                            status = str(m.get("status") or "")
                            if status in {"Ignored", "CompileError"}:
                                continue
                            total_m += 1
                            if status == "Killed":
                                killed += 1
                            elif status == "Survived":
                                survived += 1
                            elif status == "Timeout":
                                timeout_c += 1
                            elif status == "NoCoverage":
                                no_cov += 1
                    snap = get_snap(f"stryker-{shard_dir}")
                    snap["mutants_total"] = total_m
                    snap["mutants_killed"] = killed
                    snap["mutants_survived"] = survived
                    snap["mutants_timeout"] = timeout_c
                    snap["mutants_no_coverage"] = no_cov
                    detected = killed + timeout_c
                    if total_m > 0:
                        snap["mutation_score_pct"] = round(100.0 * detected / total_m, 2)
                    covered = total_m - no_cov
                    if covered > 0:
                        snap["covered_mutation_score_pct"] = round(100.0 * detected / covered, 2)
                except (ValueError, KeyError, IndexError):
                    continue

        # 6. CRAP JSON reports
        for name in sorted(names):
            if name.startswith("test_reports/crap/") and name.endswith("-crap.json"):
                scope = name.rsplit("/", 1)[-1].removesuffix(".json")
                try:
                    crap = json.loads(zf.read(name))
                    snap = get_snap(scope)
                    snap["crap_functions_total"] = int(crap.get("functions") or 0)
                    snap["crap_above_threshold"] = int(crap.get("above_threshold_count") or 0)
                    snap["crap_unscored"] = int(crap.get("unscored_count") or 0)
                    snap["crap_threshold"] = float(crap.get("threshold") or 30.0)
                except (ValueError, KeyError):
                    continue

        # 7. Routing latency CSV
        if "test_reports/routing_latency_offline.csv" in names:
            try:
                text = zf.read("test_reports/routing_latency_offline.csv").decode(
                    "utf-8", errors="replace"
                )
                added_vals: list[float] = []
                for row in csv.DictReader(io.StringIO(text)):
                    if (row.get("status") or "").strip().lower() != "ok":
                        continue
                    if (row.get("phase") or "").strip().lower() == "warmup":
                        continue
                    val = _safe_float(row.get("added_ms"))
                    if val is not None:
                        added_vals.append(val)
                if added_vals:
                    added_vals.sort()
                    snap = get_snap("routing-latency-offline")
                    snap["latency_p50_ms"] = _percentile(added_vals, 50)
                    snap["latency_p90_ms"] = _percentile(added_vals, 90)
                    snap["latency_p95_ms"] = _percentile(added_vals, 95)
                    snap["latency_p99_ms"] = _percentile(added_vals, 99)
                    snap["latency_samples"] = len(added_vals)
            except (ValueError, KeyError):
                pass

        result["quality_snapshots"] = list(snapshots.values())
    return result


def infer_workflow_profile(workflow_name: str) -> str:
    """Best-effort profile inference for legacy workflows without metrics/agent names."""
    if workflow_name in {"api-mutation", "ui-mutation"}:
        return "mutation"
    if workflow_name in {"api-bdd", "api-live"}:
        return "small"
    if workflow_name in {"provider-mock", "ui-bombadil", "formal-tla"}:
        return "medium"
    return "standard"


def merge_intervals_seconds(intervals: list[tuple[float, float]]) -> float:
    """Return total duration covered by the union of [start, end] intervals."""
    clean = sorted((s, e) for s, e in intervals if e > s)
    if not clean:
        return 0.0
    total = 0.0
    cur_s, cur_e = clean[0]
    for s, e in clean[1:]:
        if s <= cur_e:
            cur_e = max(cur_e, e)
        else:
            total += cur_e - cur_s
            cur_s, cur_e = s, e
    total += cur_e - cur_s
    return total


def match_workflows_to_vms_and_attribute_costs(
    vms: dict[str, dict[str, Any]],
    workflows: list[dict[str, Any]],
    agent_id_to_name: dict[int, str],
    now_ts: float,
) -> None:
    """Attach vm_name, VM metadata, and direct/amortized costs to workflows and VMs in place."""
    # First pass: direct matches from ci-metrics or live Woodpecker agent table
    inferred_agent_vm: dict[int, str] = {}
    for wf in workflows:
        aid = int(wf.get("agent_id") or 0)
        if wf.get("vm_name"):
            wf["vm_match_method"] = "exact_metrics"
            if aid > 0:
                inferred_agent_vm[aid] = wf["vm_name"]
        elif aid > 0 and aid in agent_id_to_name:
            name = agent_id_to_name[aid]
            if name in vms or name.startswith("gcp-"):
                wf["vm_name"] = name
                wf["vm_match_method"] = "exact_agent"
                inferred_agent_vm[aid] = name

    # Second pass: propagate VM name across sibling workflows sharing the same agent_id
    for wf in workflows:
        if wf.get("vm_name"):
            continue
        aid = int(wf.get("agent_id") or 0)
        if aid > 0 and aid in inferred_agent_vm:
            wf["vm_name"] = inferred_agent_vm[aid]
            wf["vm_match_method"] = "agent_id_group"

    # Third pass: timestamp + profile fallback for older runs whose Woodpecker agent was pruned
    vm_list = sorted(vms.values(), key=lambda v: v["created_at"])
    # Group remaining unmatched workflows by agent_id so all workflows on one agent pick one VM
    unmatched_by_agent: dict[int, list[dict[str, Any]]] = defaultdict(list)
    unmatched_solo: list[dict[str, Any]] = []
    for wf in workflows:
        if wf.get("vm_name"):
            continue
        aid = int(wf.get("agent_id") or 0)
        if aid > 0:
            unmatched_by_agent[aid].append(wf)
        else:
            unmatched_solo.append(wf)

    def pick_vm(min_start: float, max_end: float, expected_profile: str) -> str | None:
        candidates = []
        for vm in vm_list:
            v_start = vm["created_at"]
            v_end = vm["deleted_at"] or (v_start + vm.get("max_run_duration_s", 3600))
            if v_start - 60 <= min_start and max_end <= v_end + 120:
                profile_match = 0 if vm["profile"] == expected_profile else 1
                # Prefer profile match, then smallest startup gap before workflow started
                gap = max(0.0, min_start - v_start)
                candidates.append((profile_match, gap, vm["vm_name"]))
        if not candidates:
            return None
        candidates.sort()
        return candidates[0][2]

    for aid, group in unmatched_by_agent.items():
        starts = [w["started_ts"] for w in group if w.get("started_ts")]
        ends = [w["finished_ts"] or w["started_ts"] for w in group if w.get("started_ts")]
        if not starts:
            continue
        expected = infer_workflow_profile(group[0]["workflow_name"])
        matched = pick_vm(min(starts), max(ends), expected)
        if matched:
            for w in group:
                w["vm_name"] = matched
                w["vm_match_method"] = "timestamp_profile"

    for w in unmatched_solo:
        if not w.get("started_ts"):
            continue
        matched = pick_vm(
            w["started_ts"],
            w["finished_ts"] or w["started_ts"],
            infer_workflow_profile(w["workflow_name"]),
        )
        if matched:
            w["vm_name"] = matched
            w["vm_match_method"] = "timestamp_profile"

    # Compute VM costs and workflow attribution
    workflows_by_vm: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for wf in workflows:
        if wf.get("vm_name") in vms:
            workflows_by_vm[wf["vm_name"]].append(wf)

    for vm_name, vm in vms.items():
        created = vm["created_at"]
        deleted = vm["deleted_at"]
        if deleted is not None:
            raw_duration = max(0.0, deleted - created)
        else:
            # Still running or missing delete event — cap at max_run_duration_s
            raw_duration = min(max(0.0, now_ts - created), float(vm["max_run_duration_s"]))
            if now_ts - created > vm["max_run_duration_s"] + 300:
                vm["termination_reason"] = "expired_no_delete_log"
            else:
                vm["termination_reason"] = "running"

        cost = pricing.estimate_vm_cost(
            duration_seconds=raw_duration,
            vcpus=vm["vcpus"],
            memory_gb=vm["memory_gb"],
            boot_disk_gb=vm["boot_disk_gb"],
            boot_disk_type=vm["boot_disk_type"],
            region=vm["region"],
            machine_family=vm["machine_family"],
            provisioning_model=vm["provisioning_model"],
        )
        vm["billed_seconds"] = cost.billed_seconds
        vm["estimated_compute_cost_usd"] = cost.compute_usd
        vm["estimated_disk_cost_usd"] = cost.disk_usd
        vm["estimated_ip_cost_usd"] = cost.ip_usd
        vm["estimated_total_cost_usd"] = round(cost.total_usd, 6)

        vm_wfs = workflows_by_vm.get(vm_name, [])
        vm["workflows_run"] = len(vm_wfs)
        intervals = [
            (w["started_ts"], w["finished_ts"])
            for w in vm_wfs
            if w.get("started_ts") and w.get("finished_ts") and w["finished_ts"] > w["started_ts"]
        ]
        active_s = merge_intervals_seconds(intervals)
        vm["active_seconds"] = round(active_s, 3)
        vm["idle_seconds"] = round(max(0.0, cost.billed_seconds - active_s), 3)

        usd_per_sec = cost.total_usd / cost.billed_seconds if cost.billed_seconds > 0 else 0.0
        total_wf_dur = sum(max(0.0, float(w.get("duration_s") or 0.0)) for w in vm_wfs)

        for w in vm_wfs:
            w["profile"] = vm["profile"]
            w["machine_type"] = vm["machine_type"]
            w["vcpus"] = vm["vcpus"]
            w["region"] = vm["region"]
            w["zone"] = vm["zone"]
            if vm["preempted"]:
                w["preempted"] = 1
            dur = max(0.0, float(w.get("duration_s") or 0.0))
            w["direct_cost_usd"] = round(dur * usd_per_sec, 6)
            if total_wf_dur > 0:
                w["amortized_cost_usd"] = round(cost.total_usd * (dur / total_wf_dur), 6)
            elif len(vm_wfs) > 0:
                w["amortized_cost_usd"] = round(cost.total_usd / len(vm_wfs), 6)
